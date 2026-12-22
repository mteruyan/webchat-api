"""
asignacion.py — motor de asignación de conversaciones a asesores.

Reglas:
- Un asesor "conectado" es el que tiene una fila abierta en asesor_sesiones
  (desconectado_en IS NULL) — la marca main.py al abrir/cerrar el WebSocket de /ws/asesor.
- Un asesor solo recibe conversaciones de campañas en su perfil (asesor_campanas).
- Se respeta asesores.max_conversaciones_simultaneas (parametrizable, default 5).
- Entre los candidatos válidos, se asigna al que tenga MENOS conversaciones sin primera respuesta (clientes
  esperando que le escriban); luego al que tenga menos en su bandeja principal, menos activas, menos asignadas
  en el día (Lima) y, si persiste, al que lleve más tiempo sin recibir una.
- Tope de espera por asesora (configuración tope_sin_respuesta, 3 por defecto, 0 = sin tope): quien ya tiene
  tantos clientes sin primera respuesta no recibe más; el cliente espera en la cola y lo toma la primera asesora
  que se libere (así una asesora atrasada no acumula clientes mientras otra está libre).
- La cola (conversaciones en estado='en_cola') se atiende en orden FIFO por
  entrada_cola dentro de cada campaña.
- Además de asignarse al derivar y cuando la asesora se conecta, sale de pausa o cierra, main.py llama a
  reintentar_cola() cada 30 s como red de seguridad.
- Asesor ausente: si el cliente escribe en una conversación asignada y su asesor está desconectado (hace más de
  GRACIA_DESCONEXION_SEG) o en pausa, se le avisa y puede esperarlo o pedir que lo atienda otra persona de la misma
  campaña (revisar_asesor_ausente / reasignar_por_ausencia). El aviso no se repite antes de REPETIR_AVISO_AUSENTE_MIN.

`manager` es la instancia de ConnectionManager de main.py — se pasa como parámetro
para evitar import circular (asignacion.py no importa main.py).
"""

import asyncio
import json
import logging
from datetime import datetime, timezone, timedelta
from db import get_connection, release_connection
import supervisor
import respaldo

LIMA_TZ = timezone(timedelta(hours=-5))
logger = logging.getLogger(__name__)


def _reacciones_de(metadata) -> dict:
    """{emoji: cantidad} desde la metadata del mensaje (dict o JSON en texto)."""
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except Exception:
            metadata = {}
    resumen = {}
    for emoji in ((metadata or {}).get("reacciones") or {}).values():
        resumen[emoji] = resumen.get(emoji, 0) + 1
    return resumen


def _historial(cur, conversacion_id: int) -> list:
    cur.execute(
        """SELECT id, emisor_tipo, tipo_contenido, contenido, enviado_en, leido_en, metadata FROM mensajes
           WHERE conversacion_id = %s ORDER BY enviado_en ASC""",
        (conversacion_id,),
    )
    return [
        {"id": mid, "emisor_tipo": e, "tipo_contenido": tc, "texto": c, "enviado_en": t.isoformat(),
         "leido": leido is not None, "reacciones": _reacciones_de(meta)}
        for mid, e, tc, c, t, leido, meta in cur.fetchall()
    ]


TOPE_SIN_RESPUESTA_DEFECTO = 3

_SIN_PRIMERA_RESPUESTA = """c.estado = 'asignada' AND c.pausada_en IS NULL AND c.asignado_en IS NOT NULL
               AND NOT EXISTS (SELECT 1 FROM mensajes m WHERE m.conversacion_id = c.id
                               AND m.emisor_tipo IN ('asesor', 'supervisor') AND m.enviado_en >= c.asignado_en)"""


def _tope_sin_respuesta(cur) -> int:
    """Máximo de clientes sin primera respuesta por asesora (0 = sin tope). Se lee con el mismo cursor."""
    try:
        cur.execute("SELECT valor FROM configuracion_global WHERE clave = 'tope_sin_respuesta'")
        fila = cur.fetchone()
        return max(0, min(50, int(str(fila[0]).strip()))) if fila and str(fila[0]).strip() else TOPE_SIN_RESPUESTA_DEFECTO
    except Exception:  # noqa: BLE001 — valor inválido: se usa el defecto
        return TOPE_SIN_RESPUESTA_DEFECTO


def _buscar_mejor_asesor(cur, campana_id: int):
    """Devuelve (asesor_id, nombre_display) del mejor candidato conectado, con
    cupo, que NO esté en pausa y que no haya llegado al tope de clientes sin primera respuesta, o None."""
    tope = _tope_sin_respuesta(cur)
    cur.execute(
        f"""
        SELECT a.id, a.nombre_display, a.max_conversaciones_simultaneas,
               COUNT(c.id) FILTER (WHERE c.estado = 'asignada' AND c.pausada_en IS NULL) AS en_principal,
               COUNT(c.id) FILTER (WHERE c.estado = 'asignada') AS activas,
               COALESCE(sr.n, 0) AS sin_respuesta,
               COUNT(c.id) FILTER (WHERE c.asignado_en >= date_trunc('day', NOW() AT TIME ZONE 'America/Lima')
                                                          AT TIME ZONE 'America/Lima') AS asignadas_hoy,
               MAX(c.asignado_en) AS ultima_asignacion
        FROM asesores a
        JOIN asesor_campanas ac ON ac.asesor_id = a.id AND ac.campana_id = %s
        JOIN asesor_sesiones s ON s.asesor_id = a.id AND s.desconectado_en IS NULL
        LEFT JOIN conversaciones c ON c.asesor_id = a.id
        LEFT JOIN (SELECT c.asesor_id, COUNT(*) AS n FROM conversaciones c
                   WHERE {_SIN_PRIMERA_RESPUESTA} GROUP BY c.asesor_id) sr ON sr.asesor_id = a.id
        WHERE a.activo = TRUE AND a.en_pausa = FALSE
        GROUP BY a.id, a.nombre_display, a.max_conversaciones_simultaneas, sr.n
        HAVING COUNT(c.id) FILTER (WHERE c.estado = 'asignada') < a.max_conversaciones_simultaneas
           AND (%s = 0 OR COALESCE(sr.n, 0) < %s)
        -- 0) menos clientes sin primera respuesta (los que esperan que la asesora les escriba);
        -- 1) menos conversaciones en la bandeja PRINCIPAL (las pausadas no cuentan: el asesor no las está
        --    trabajando); 2) empate: menos activas en total (principal + pausados); 3) empate: menos asignadas
        --    hoy; 4) empate: quien lleva más tiempo sin recibir una (NULLS FIRST = nunca recibió); 5) id.
        -- El cupo (HAVING) sigue contando principal + pausados.
        ORDER BY sin_respuesta ASC, en_principal ASC, activas ASC, asignadas_hoy ASC, ultima_asignacion ASC NULLS FIRST, a.id ASC
        LIMIT 1
        """,
        (campana_id, tope, tope),
    )
    row = cur.fetchone()
    return (row[0], row[1]) if row else None


def _asignar(cur, conversacion_id: int, asesor_id: int):
    cur.execute(
        "UPDATE conversaciones SET estado = 'asignada', asesor_id = %s, asignado_en = %s WHERE id = %s",
        (asesor_id, datetime.now(LIMA_TZ), conversacion_id),
    )


async def transferir_conversacion(conversacion_id: int, asesor_destino_id: int, manager,
                                   asesor_solicitante_id: int = None, por_ausencia: bool = False) -> dict:
    """Pasa una conversación YA asignada de un asesor a otro que esté conectado
    y con cupo libre. Se usa tanto desde la consola de asesor (transfiere una
    de las suyas — asesor_solicitante_id valida que sea dueño) como desde la
    de supervisor (puede transferir cualquiera, sin esa validación).
    por_ausencia=True (el cliente pidió otro asesor porque el suyo no estaba): además se le manda el saludo de
    bienvenida de la nueva asesora y se reinicia el aviso de asesor ausente.
    Devuelve {"ok": True, ...} o {"ok": False, "motivo": "..."}."""
    texto_bienvenida = None
    if not conversacion_id or not asesor_destino_id:
        return {"ok": False, "motivo": "Faltan datos para transferir."}

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT asesor_id, estado, campana_id FROM conversaciones WHERE id = %s",
                (conversacion_id,),
            )
            row = cur.fetchone()
            if row is None:
                return {"ok": False, "motivo": "La conversación no existe."}
            asesor_origen_id, estado, campana_id = row
            if estado != "asignada":
                return {"ok": False, "motivo": "La conversación ya no está asignada a un asesor."}
            if asesor_solicitante_id is not None and asesor_origen_id != asesor_solicitante_id:
                return {"ok": False, "motivo": "Esta conversación ya no está a tu cargo."}
            if asesor_destino_id == asesor_origen_id:
                return {"ok": False, "motivo": "Ya está asignada a ese asesor."}

            cur.execute(
                """SELECT a.nombre_display, a.max_conversaciones_simultaneas, a.en_pausa,
                          (s.asesor_id IS NOT NULL) AS conectado,
                          COUNT(c.id) FILTER (WHERE c.estado = 'asignada') AS activas
                   FROM asesores a
                   LEFT JOIN asesor_sesiones s ON s.asesor_id = a.id AND s.desconectado_en IS NULL
                   LEFT JOIN conversaciones c ON c.asesor_id = a.id
                   WHERE a.id = %s AND a.activo = TRUE
                   GROUP BY a.id, a.nombre_display, a.max_conversaciones_simultaneas, a.en_pausa, s.asesor_id""",
                (asesor_destino_id,),
            )
            destino = cur.fetchone()
            if destino is None:
                return {"ok": False, "motivo": "El asesor destino no existe o está inactivo."}
            nombre_destino, cupo_max, en_pausa_destino, conectado_destino, activas_destino = destino
            if not conectado_destino:
                return {"ok": False, "motivo": f"{nombre_destino} no está conectado en este momento."}
            if en_pausa_destino:
                return {"ok": False, "motivo": f"{nombre_destino} está en pausa."}
            if activas_destino >= cupo_max:
                return {"ok": False, "motivo": f"{nombre_destino} no tiene cupo disponible."}

            nombre_origen = None
            if asesor_origen_id:
                cur.execute("SELECT nombre_display FROM asesores WHERE id = %s", (asesor_origen_id,))
                r = cur.fetchone()
                nombre_origen = r[0] if r else None

            _asignar(cur, conversacion_id, asesor_destino_id)

            texto_sistema = (
                f"🔀 Conversación transferida de {nombre_origen} a {_fin(nombre_destino)}"
                if nombre_origen else f"🔀 Conversación transferida a {_fin(nombre_destino)}"
            )
            if por_ausencia:
                texto_sistema += " (el cliente lo pidió porque su asesor no estaba disponible)"
            cur.execute(
                """INSERT INTO mensajes (conversacion_id, emisor_tipo, tipo_contenido, contenido, enviado_en)
                   VALUES (%s, 'bot', 'texto', %s, %s)""",
                (conversacion_id, texto_sistema, datetime.now(LIMA_TZ)),
            )
            if por_ausencia:
                cur.execute("UPDATE conversaciones SET aviso_ausente_en = NULL WHERE id = %s", (conversacion_id,))
                texto_bienvenida = supervisor.obtener_configuracion("mensaje_bienvenida_asesor")
                if texto_bienvenida:
                    texto_bienvenida = texto_bienvenida.replace("{{ASESOR_NOMBRE}}", nombre_destino)
                    cur.execute(
                        """INSERT INTO mensajes (conversacion_id, emisor_tipo, tipo_contenido, contenido, enviado_en)
                           VALUES (%s, 'bot', 'texto', %s, %s)""",
                        (conversacion_id, texto_bienvenida, datetime.now(LIMA_TZ)),
                    )

            cur.execute(
                """SELECT COALESCE(NULLIF(u.nombre,''), c.variables_sesion->>'NOMBRE_USUARIO') AS nombre, COALESCE(NULLIF(u.telefono,''), c.variables_sesion->>'CELULAR') AS telefono, COALESCE(NULLIF(u.dni,''), c.variables_sesion->>'DNI') AS dni, c.entrada_cola, c.asignado_en, c.bandera, c.aviso_inactividad_activo FROM conversaciones c
                   JOIN usuarios_webchat u ON u.id = c.usuario_id WHERE c.id = %s""",
                (conversacion_id,),
            )
            usuario_nombre, usuario_telefono, usuario_dni, entrada_cola, asignado_en, bandera, aviso_inactividad_activo = cur.fetchone()
            historial = _historial(cur, conversacion_id)
        conn.commit()
    finally:
        release_connection(conn)

    if asesor_origen_id:
        await manager.enviar_a_asesor(asesor_origen_id, {
            "type": "conversacion_removida",
            "payload": {"conversacion_id": conversacion_id, "motivo": "transferida", "nombre_destino": nombre_destino},
        })
    await manager.enviar_a_asesor(asesor_destino_id, {
        "type": "nueva_asignacion",
        "payload": {"conversacion_id": conversacion_id, "resumen_usuario": usuario_nombre,
                    "telefono": usuario_telefono, "dni": usuario_dni, "campana": campana_id, "historial": historial,
                    "entrada_cola": entrada_cola.isoformat() if entrada_cola else None,
                    "asignado_en": asignado_en.isoformat() if asignado_en else None,
                    "bandera": bandera, "aviso_inactividad_activo": aviso_inactividad_activo},
    })
    await manager.enviar_a_widget(conversacion_id, {
        "type": "asignado", "payload": {"asesor_nombre": nombre_destino},
    })
    if texto_bienvenida:
        await manager.enviar_a_widget(conversacion_id, {"type": "mensaje_bot", "payload": {"texto": texto_bienvenida}})
    await manager.notificar_escuchas(conversacion_id, {
        "type": "mensaje_conversacion",
        "payload": {"conversacion_id": conversacion_id, "emisor_tipo": "bot", "texto": texto_sistema},
    })
    if asesor_origen_id:
        await supervisor.notificar_cambio_asesor(asesor_origen_id, manager)
    await supervisor.notificar_cambio_asesor(asesor_destino_id, manager)

    return {"ok": True, "asesor_origen_id": asesor_origen_id, "asesor_destino_id": asesor_destino_id,
            "nombre_destino": nombre_destino}


# ---------------------------------------------------------------------------------------------------------------
# Asesor ausente: el cliente escribe y su asesor ya no está (pausa de almuerzo, fin de turno, se desconectó)
# ---------------------------------------------------------------------------------------------------------------
GRACIA_DESCONEXION_SEG = 60        # una recarga de página o un corte breve no cuenta como "desconectado"
REPETIR_AVISO_AUSENTE_MIN = 30     # si eligió esperar y sigue escribiendo, no se le vuelve a preguntar antes


def _fin(nombre: str) -> str:
    """Nombre seguido de punto final sin duplicarlo ("Virginia C." no queda "Virginia C..")."""
    return nombre if nombre.endswith(".") else nombre + "."


def _estado_asesor(cur, asesor_id: int):
    """(nombre_display, motivo) con motivo 'desconectado' | 'pausa' | None (disponible)."""
    cur.execute(
        """SELECT a.nombre_display, a.en_pausa,
                  EXISTS (SELECT 1 FROM asesor_sesiones s WHERE s.asesor_id = a.id AND s.desconectado_en IS NULL),
                  (SELECT MAX(s.desconectado_en) FROM asesor_sesiones s WHERE s.asesor_id = a.id)
                     > NOW() - make_interval(secs => %s)
           FROM asesores a WHERE a.id = %s""",
        (GRACIA_DESCONEXION_SEG, asesor_id),
    )
    fila = cur.fetchone()
    if fila is None:
        return None, "desconectado"
    nombre, en_pausa, conectado, recien_desconectado = fila
    if not conectado:
        return nombre, (None if recien_desconectado else "desconectado")
    return nombre, ("pausa" if en_pausa else None)


def _hay_reemplazo(cur, campana_id: int, asesor_id: int) -> bool:
    """¿Hay otra persona de la campaña conectada, sin pausa y con cupo? (mismas reglas que la asignación)."""
    if not campana_id:
        return False
    candidato = _buscar_mejor_asesor(cur, campana_id)
    return candidato is not None and candidato[0] != asesor_id


def revisar_asesor_ausente(conversacion_id: int, asesor_id: int) -> dict | None:
    """Se llama cuando el cliente escribe en una conversación asignada. Si su asesor está desconectado o en
    pausa (y no se le avisó hace poco), deja constancia en la conversación y devuelve los datos del aviso:
    {"asesor_nombre", "motivo", "puede_reasignar", "texto"}. Si el asesor está disponible devuelve None."""
    if not conversacion_id or not asesor_id:
        return None
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT estado, asesor_id, campana_id,
                          COALESCE(aviso_ausente_en, '-infinity') > NOW() - make_interval(mins => %s)
                   FROM conversaciones WHERE id = %s FOR UPDATE""",
                (REPETIR_AVISO_AUSENTE_MIN, conversacion_id),
            )
            fila = cur.fetchone()
            if fila is None or fila[0] != "asignada" or fila[1] != asesor_id or fila[3]:
                conn.rollback()
                return None
            campana_id = fila[2]
            nombre, motivo = _estado_asesor(cur, asesor_id)
            if motivo is None:
                conn.rollback()
                return None
            puede_reasignar = _hay_reemplazo(cur, campana_id, asesor_id)
            nombre = nombre or "Tu asesor"
            texto = (f"⏸️ {nombre} está en una pausa en este momento." if motivo == "pausa"
                     else f"🔌 {nombre} no está conectado(a) en este momento.")
            texto += (" Puedes esperarle (verá tus mensajes cuando vuelva) o pedir que te atienda otro asesor."
                      if puede_reasignar else
                      " Por ahora no hay otro asesor disponible: verá tus mensajes en cuanto vuelva.")
            cur.execute("UPDATE conversaciones SET aviso_ausente_en = NOW() WHERE id = %s", (conversacion_id,))
            cur.execute(
                """INSERT INTO mensajes (conversacion_id, emisor_tipo, tipo_contenido, contenido, enviado_en)
                   VALUES (%s, 'bot', 'texto', %s, %s)""",
                (conversacion_id, texto, datetime.now(LIMA_TZ)),
            )
        conn.commit()
        return {"asesor_nombre": nombre, "motivo": motivo, "puede_reasignar": puede_reasignar, "texto": texto}
    except Exception:  # noqa: BLE001 — el aviso es un extra: nunca debe frenar la entrega del mensaje
        conn.rollback()
        logger.exception("revisar_asesor_ausente falló (conversacion %s)", conversacion_id)
        return None
    finally:
        release_connection(conn)


def _registrar_texto_bot(conversacion_id: int, texto: str):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO mensajes (conversacion_id, emisor_tipo, tipo_contenido, contenido, enviado_en)
                   VALUES (%s, 'bot', 'texto', %s, %s)""",
                (conversacion_id, texto, datetime.now(LIMA_TZ)),
            )
        conn.commit()
    finally:
        release_connection(conn)


def _preparar_reasignacion(conversacion_id: int):
    """Vuelve a comprobar todo justo al pedirlo: (estado_resultado, datos)."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT estado, asesor_id, campana_id FROM conversaciones WHERE id = %s",
                        (conversacion_id,))
            fila = cur.fetchone()
            if fila is None or fila[0] != "asignada" or not fila[1]:
                return "no_asignada", None
            _, asesor_id, campana_id = fila
            nombre, motivo = _estado_asesor(cur, asesor_id)
            if motivo is None:
                return "volvio", {"asesor_nombre": nombre}
            candidato = _buscar_mejor_asesor(cur, campana_id) if campana_id else None
            if candidato is None or candidato[0] == asesor_id:
                return "sin_reemplazo", {"asesor_nombre": nombre}
            return "ok", {"asesor_origen_id": asesor_id, "asesor_nombre": nombre,
                          "destino_id": candidato[0], "destino_nombre": candidato[1]}
    finally:
        release_connection(conn)


async def elegir_ante_ausencia(conversacion_id: int, accion: str, manager) -> dict:
    """Respuesta del cliente al aviso de asesor ausente. accion: 'esperar' | 'reasignar'.
    Devuelve {"ok": bool, "texto": str para el widget}."""
    if accion == "esperar":
        estado, datos = await asyncio.to_thread(_preparar_reasignacion, conversacion_id)
        nombre = (datos or {}).get("asesor_nombre") or "tu asesor"
        texto = f"⏳ Listo, esperaremos a {_fin(nombre)} Verá tus mensajes en cuanto vuelva."
        await asyncio.to_thread(_registrar_texto_bot, conversacion_id, "⏳ El cliente eligió esperar a su asesor.")
        await manager.notificar_escuchas(conversacion_id, {
            "type": "mensaje_conversacion",
            "payload": {"conversacion_id": conversacion_id, "emisor_tipo": "bot",
                        "texto": "⏳ El cliente eligió esperar a su asesor."},
        })
        return {"ok": True, "texto": texto}

    if accion != "reasignar":
        return {"ok": False, "texto": ""}

    estado, datos = await asyncio.to_thread(_preparar_reasignacion, conversacion_id)
    if estado == "no_asignada":
        return {"ok": False, "texto": "ℹ️ Esta conversación ya no está con un asesor."}
    if estado == "volvio":
        return {"ok": False, "texto": f"✅ {datos['asesor_nombre']} ya está disponible y continuará atendiéndote."}
    if estado == "sin_reemplazo":
        return {"ok": False, "texto": "😕 En este momento no hay otro asesor disponible. "
                                      f"{datos['asesor_nombre']} verá tus mensajes en cuanto vuelva."}

    resultado = await transferir_conversacion(conversacion_id, datos["destino_id"], manager, por_ausencia=True)
    if not resultado.get("ok"):
        return {"ok": False, "texto": "😕 No pudimos pasar tu conversación a otro asesor. "
                                      f"{datos['asesor_nombre']} verá tus mensajes en cuanto vuelva."}
    logger.info("Conversacion %s reasignada por ausencia: asesor %s -> %s", conversacion_id,
                datos["asesor_origen_id"], datos["destino_id"])
    return {"ok": True, "texto": ""}


async def intentar_asignar_conversacion(conversacion_id: int, manager, silencioso: bool = False) -> dict | None:
    """Se llama justo después de que el bot deriva una conversación (evento 'en_cola').
    Si hay asesor disponible, la asigna de inmediato y notifica por WS a ambos lados.
    Devuelve {"asesor_id":..., "nombre_display":...} si asignó, o None si quedó en cola."""
    # La conexión se devuelve ANTES de cualquier await: retenerla mientras se notifica a los supervisores
    # (que a su vez piden conexiones) podía agotar el pool y frenar todo el servidor.
    sin_asesor = False
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            # FOR UPDATE + estado: el reintento periódico (reintentar_cola) y la derivación pueden coincidir;
            # así nunca se asigna dos veces ni se "re-asigna" una que ya tomó otra asesora o se cerró.
            cur.execute("SELECT campana_id, estado FROM conversaciones WHERE id = %s FOR UPDATE", (conversacion_id,))
            fila = cur.fetchone()
            if fila is None or fila[1] != "en_cola":
                conn.rollback()
                return None
            campana_id = fila[0]

            asesor = _buscar_mejor_asesor(cur, campana_id)
            if asesor is None:
                sin_asesor = True
            else:
                asesor_id, nombre_display = asesor
                _asignar(cur, conversacion_id, asesor_id)

                texto_bienvenida = supervisor.obtener_configuracion("mensaje_bienvenida_asesor")
                if texto_bienvenida:
                    texto_bienvenida = texto_bienvenida.replace("{{ASESOR_NOMBRE}}", nombre_display)
                    cur.execute(
                        """INSERT INTO mensajes (conversacion_id, emisor_tipo, tipo_contenido, contenido, enviado_en)
                           VALUES (%s, 'bot', 'texto', %s, %s)""",
                        (conversacion_id, texto_bienvenida, datetime.now(LIMA_TZ)),
                    )

                cur.execute(
                    """SELECT COALESCE(NULLIF(u.nombre,''), c.variables_sesion->>'NOMBRE_USUARIO') AS nombre, COALESCE(NULLIF(u.telefono,''), c.variables_sesion->>'CELULAR') AS telefono, COALESCE(NULLIF(u.dni,''), c.variables_sesion->>'DNI') AS dni, c.entrada_cola, c.asignado_en, c.bandera, c.aviso_inactividad_activo FROM conversaciones c
                       JOIN usuarios_webchat u ON u.id = c.usuario_id WHERE c.id = %s""",
                    (conversacion_id,),
                )
                usuario_nombre, usuario_telefono, usuario_dni, entrada_cola, asignado_en, bandera, aviso_inactividad_activo = cur.fetchone()
                historial = _historial(cur, conversacion_id)
        conn.commit()
    finally:
        release_connection(conn)

    if sin_asesor:
        # Desde el reintento periódico (silencioso) la cola no cambió: no se re-notifica a los supervisores cada
        # 30 s (armar el estado global para todos es costoso).
        if not silencioso:
            await supervisor.notificar_estado_global_a_todos(manager)  # entró a la cola, sin nadie disponible
        return None

    await manager.enviar_a_widget(conversacion_id, {
        "type": "asignado", "payload": {"asesor_nombre": nombre_display},
    })
    if texto_bienvenida:
        await manager.enviar_a_widget(conversacion_id, {
            "type": "mensaje_bot", "payload": {"texto": texto_bienvenida},
        })
    await manager.enviar_a_asesor(asesor_id, {
        "type": "nueva_asignacion",
        "payload": {"conversacion_id": conversacion_id, "resumen_usuario": usuario_nombre,
                    "telefono": usuario_telefono, "dni": usuario_dni, "campana": campana_id, "historial": historial,
                    "entrada_cola": entrada_cola.isoformat() if entrada_cola else None,
                    "asignado_en": asignado_en.isoformat() if asignado_en else None,
                    "bandera": bandera, "aviso_inactividad_activo": aviso_inactividad_activo},
    })
    await supervisor.notificar_cambio_asesor(asesor_id, manager)
    await supervisor.notificar_estado_global_a_todos(manager)  # salió de la cola
    return {"asesor_id": asesor_id, "nombre_display": nombre_display}


def _mover_colas_a_respaldo() -> list:
    """Campañas con respaldo (ej. Medicamentos Express) que cerraron o se quedaron sin asesoras disponibles
    (conectadas y sin pausa): sus conversaciones EN COLA pasan de inmediato a la campaña de respaldo,
    conservando su entrada_cola. Devuelve [(conversacion_id, campana_origen, respaldo, motivo)]."""
    movidas = []
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            for campana_id, codigo, _respaldo in respaldo.campanas_con_respaldo(cur):
                cur.execute("SELECT 1 FROM conversaciones WHERE estado = 'en_cola' AND campana_id = %s LIMIT 1",
                            (campana_id,))
                if cur.fetchone() is None:
                    continue    # cola vacía: ni siquiera se valida el horario
                respaldo_id, motivo = respaldo.motivo_para_respaldo(cur, campana_id)
                if not respaldo_id:
                    continue
                for cid in respaldo.mover_cola_a_respaldo(cur, campana_id, respaldo_id):
                    movidas.append((cid, codigo, respaldo_id, motivo))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        release_connection(conn)
    for cid, codigo, respaldo_id, motivo in movidas:
        logger.info("Conversación %s en cola de %s pasó a la campaña de respaldo %s (%s)",
                    cid, codigo, respaldo_id, motivo)
    return movidas


async def reintentar_cola(manager) -> int:
    """Red de seguridad (cada 30 s, desde main._revisar_colas): asigna las conversaciones en cola si alguna asesora
    de su campaña puede recibir. Cubre los casos en que la asignación inmediata no llegó a correr (el cliente cerró
    o perdió la conexión justo al derivarse) y los cupos que se liberan sin que la asesora cierre (cierre o
    transferencia del supervisor, transferencia, envío al bot, cambio de cupo o de campañas). Devuelve cuántas asignó.
    Antes, las colas de campañas con respaldo que cerraron o se quedaron sin asesoras pasan a su respaldo."""
    try:
        movidas = await asyncio.to_thread(_mover_colas_a_respaldo)
        if movidas:
            await supervisor.notificar_estado_global_a_todos(manager)
    except Exception:  # noqa: BLE001 — si falla, la cola sigue como estaba
        logger.exception("No se pudieron mover las colas a su campaña de respaldo")
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            # Solo campañas con alguna asesora que hoy puede recibir: si no hay ninguna, no se intenta nada.
            cur.execute(
                """SELECT c.id FROM conversaciones c
                   WHERE c.estado = 'en_cola'
                     AND EXISTS (
                       SELECT 1 FROM asesor_campanas ac
                       JOIN asesores a ON a.id = ac.asesor_id AND a.activo AND NOT a.en_pausa
                       JOIN asesor_sesiones s ON s.asesor_id = a.id AND s.desconectado_en IS NULL
                       WHERE ac.campana_id = c.campana_id
                         AND (SELECT count(*) FROM conversaciones x
                              WHERE x.asesor_id = a.id AND x.estado = 'asignada') < a.max_conversaciones_simultaneas)
                   -- La Línea Preferente (brokers, RR.HH., Postventa) se atiende antes que el resto de la cola.
                   ORDER BY (c.campana_id = (SELECT id FROM campanas WHERE codigo = 'linea_preferente')) DESC NULLS LAST, c.entrada_cola ASC
                   LIMIT 50""")
            ids = [r[0] for r in cur.fetchall()]
        conn.rollback()
    finally:
        release_connection(conn)
    asignadas = 0
    for conversacion_id in ids:
        try:
            if await intentar_asignar_conversacion(conversacion_id, manager, silencioso=True):
                asignadas += 1
                logger.info("Conversación %s asignada por el reintento de cola", conversacion_id)
        except Exception:  # noqa: BLE001
            logger.exception("Reintento de cola: no se pudo asignar la conversación %s", conversacion_id)
    return asignadas


async def asignar_manual(conversacion_id: int, asesor_id: int, manager) -> dict:
    """El supervisor elige a mano un asesor para una conversación que está
    'en_cola' (nadie de esa campaña estaba conectado cuando el bot la derivó).
    Reutiliza las mismas validaciones de cupo/pausa/conexión que transferir_conversacion.
    Devuelve {"ok": True} o {"ok": False, "motivo": "..."}."""
    if not conversacion_id or not asesor_id:
        return {"ok": False, "motivo": "Faltan datos para asignar."}

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT estado, campana_id FROM conversaciones WHERE id = %s", (conversacion_id,))
            row = cur.fetchone()
            if row is None:
                return {"ok": False, "motivo": "La conversación no existe."}
            estado, campana_id = row
            if estado != "en_cola":
                return {"ok": False, "motivo": "Esta conversación ya no está esperando en cola."}

            cur.execute(
                """SELECT a.nombre_display, a.max_conversaciones_simultaneas, a.en_pausa,
                          (s.asesor_id IS NOT NULL) AS conectado,
                          COUNT(c.id) FILTER (WHERE c.estado = 'asignada') AS activas
                   FROM asesores a
                   LEFT JOIN asesor_sesiones s ON s.asesor_id = a.id AND s.desconectado_en IS NULL
                   LEFT JOIN conversaciones c ON c.asesor_id = a.id
                   WHERE a.id = %s AND a.activo = TRUE
                   GROUP BY a.id, a.nombre_display, a.max_conversaciones_simultaneas, a.en_pausa, s.asesor_id""",
                (asesor_id,),
            )
            destino = cur.fetchone()
            if destino is None:
                return {"ok": False, "motivo": "El asesor no existe o está inactivo."}
            nombre_display, cupo_max, en_pausa, conectado, activas = destino
            if not conectado:
                return {"ok": False, "motivo": f"{nombre_display} no está conectado en este momento."}
            if en_pausa:
                return {"ok": False, "motivo": f"{nombre_display} está en pausa."}
            if activas >= cupo_max:
                return {"ok": False, "motivo": f"{nombre_display} no tiene cupo disponible."}

            _asignar(cur, conversacion_id, asesor_id)

            texto_bienvenida = supervisor.obtener_configuracion("mensaje_bienvenida_asesor")
            if texto_bienvenida:
                texto_bienvenida = texto_bienvenida.replace("{{ASESOR_NOMBRE}}", nombre_display)
                cur.execute(
                    """INSERT INTO mensajes (conversacion_id, emisor_tipo, tipo_contenido, contenido, enviado_en)
                       VALUES (%s, 'bot', 'texto', %s, %s)""",
                    (conversacion_id, texto_bienvenida, datetime.now(LIMA_TZ)),
                )

            cur.execute(
                """SELECT COALESCE(NULLIF(u.nombre,''), c.variables_sesion->>'NOMBRE_USUARIO') AS nombre, COALESCE(NULLIF(u.telefono,''), c.variables_sesion->>'CELULAR') AS telefono, COALESCE(NULLIF(u.dni,''), c.variables_sesion->>'DNI') AS dni, c.entrada_cola, c.asignado_en, c.bandera, c.aviso_inactividad_activo FROM conversaciones c
                   JOIN usuarios_webchat u ON u.id = c.usuario_id WHERE c.id = %s""",
                (conversacion_id,),
            )
            usuario_nombre, usuario_telefono, usuario_dni, entrada_cola, asignado_en, bandera, aviso_inactividad_activo = cur.fetchone()
            historial = _historial(cur, conversacion_id)
        conn.commit()
    finally:
        release_connection(conn)

    await manager.enviar_a_widget(conversacion_id, {
        "type": "asignado", "payload": {"asesor_nombre": nombre_display},
    })
    if texto_bienvenida:
        await manager.enviar_a_widget(conversacion_id, {
            "type": "mensaje_bot", "payload": {"texto": texto_bienvenida},
        })
    await manager.enviar_a_asesor(asesor_id, {
        "type": "nueva_asignacion",
        "payload": {"conversacion_id": conversacion_id, "resumen_usuario": usuario_nombre,
                    "telefono": usuario_telefono, "dni": usuario_dni, "campana": campana_id, "historial": historial,
                    "entrada_cola": entrada_cola.isoformat() if entrada_cola else None,
                    "asignado_en": asignado_en.isoformat() if asignado_en else None,
                    "bandera": bandera, "aviso_inactividad_activo": aviso_inactividad_activo},
    })
    await supervisor.notificar_cambio_asesor(asesor_id, manager)
    await supervisor.notificar_estado_global_a_todos(manager)  # salió de la cola
    return {"ok": True}


async def asignar_desde_cola_para_asesor(asesor_id: int, manager):
    """Se llama cuando un asesor se conecta o libera cupo (cierra una conversación).
    Va tomando de la cola, en FIFO por campaña, hasta llenar su cupo o vaciar la cola.
    No toma nada si el asesor está en pausa."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT max_conversaciones_simultaneas, nombre_display, en_pausa FROM asesores WHERE id = %s",
                (asesor_id,),
            )
            cupo_max, nombre_display, en_pausa = cur.fetchone()
            if en_pausa:
                return

            cur.execute(
                "SELECT COUNT(*) FROM conversaciones WHERE asesor_id = %s AND estado = 'asignada'",
                (asesor_id,),
            )
            activas = cur.fetchone()[0]
            cupo_libre = cupo_max - activas
            tope = _tope_sin_respuesta(cur)
            if tope:
                cur.execute(f"SELECT COUNT(*) FROM conversaciones c WHERE c.asesor_id = %s AND {_SIN_PRIMERA_RESPUESTA}",
                            (asesor_id,))
                cupo_libre = min(cupo_libre, tope - cur.fetchone()[0])
            if cupo_libre <= 0:
                return

            cur.execute(
                """SELECT c.id, c.campana_id FROM conversaciones c
                   JOIN asesor_campanas ac ON ac.campana_id = c.campana_id AND ac.asesor_id = %s
                   WHERE c.estado = 'en_cola'
                   -- La Línea Preferente primero; dentro de cada grupo, FIFO.
                   ORDER BY (c.campana_id = (SELECT id FROM campanas WHERE codigo = 'linea_preferente')) DESC NULLS LAST, c.entrada_cola ASC
                   LIMIT %s""",
                (asesor_id, cupo_libre),
            )
            candidatas = cur.fetchall()

            texto_bienvenida = supervisor.obtener_configuracion("mensaje_bienvenida_asesor")
            if texto_bienvenida:
                texto_bienvenida = texto_bienvenida.replace("{{ASESOR_NOMBRE}}", nombre_display)

            asignadas = []
            for conversacion_id, campana_id in candidatas:
                _asignar(cur, conversacion_id, asesor_id)
                if texto_bienvenida:
                    cur.execute(
                        """INSERT INTO mensajes (conversacion_id, emisor_tipo, tipo_contenido, contenido, enviado_en)
                           VALUES (%s, 'bot', 'texto', %s, %s)""",
                        (conversacion_id, texto_bienvenida, datetime.now(LIMA_TZ)),
                    )
                cur.execute(
                    """SELECT COALESCE(NULLIF(u.nombre,''), c.variables_sesion->>'NOMBRE_USUARIO') AS nombre, COALESCE(NULLIF(u.telefono,''), c.variables_sesion->>'CELULAR') AS telefono, COALESCE(NULLIF(u.dni,''), c.variables_sesion->>'DNI') AS dni, c.entrada_cola, c.asignado_en, c.bandera, c.aviso_inactividad_activo FROM conversaciones c
                       JOIN usuarios_webchat u ON u.id = c.usuario_id WHERE c.id = %s""",
                    (conversacion_id,),
                )
                usuario_nombre, usuario_telefono, usuario_dni, entrada_cola, asignado_en, bandera, aviso_inactividad_activo = cur.fetchone()
                historial = _historial(cur, conversacion_id)
                asignadas.append((conversacion_id, campana_id, usuario_nombre, usuario_telefono,
                                   usuario_dni, entrada_cola, asignado_en, bandera, aviso_inactividad_activo, historial))
        conn.commit()
    finally:
        release_connection(conn)

    for (conversacion_id, campana_id, usuario_nombre, usuario_telefono,
         usuario_dni, entrada_cola, asignado_en, bandera, aviso_inactividad_activo, historial) in asignadas:
        await manager.enviar_a_widget(conversacion_id, {
            "type": "asignado", "payload": {"asesor_nombre": nombre_display},
        })
        if texto_bienvenida:
            await manager.enviar_a_widget(conversacion_id, {
                "type": "mensaje_bot", "payload": {"texto": texto_bienvenida},
            })
        await manager.enviar_a_asesor(asesor_id, {
            "type": "nueva_asignacion",
            "payload": {"conversacion_id": conversacion_id, "resumen_usuario": usuario_nombre,
                        "telefono": usuario_telefono, "dni": usuario_dni, "campana": campana_id, "historial": historial,
                        "entrada_cola": entrada_cola.isoformat() if entrada_cola else None,
                        "asignado_en": asignado_en.isoformat() if asignado_en else None,
                        "bandera": bandera, "aviso_inactividad_activo": aviso_inactividad_activo},
        })
    if asignadas:
        await supervisor.notificar_cambio_asesor(asesor_id, manager)
        await supervisor.notificar_estado_global_a_todos(manager)  # se vació total o parcialmente la cola


async def devolver_a_campana(conversacion_id: int, asesor_id: int, campana_codigo_destino: str, manager,
                             texto_cliente: str = None, motivo: str = None) -> dict:
    """Medicamentos Express: la asesora devuelve una conversación suya a la cola de otra campaña (Entrega de
    medicamentos) cuando una verificación manual no cumple. La conversación queda 'en_cola' en la campaña destino
    CONSERVANDO su entrada_cola original: como la cola es FIFO por entrada_cola, el cliente no pierde su lugar.
    Devuelve {"ok": True, "campana_destino_id", "campana_destino_nombre"} o {"ok": False, "motivo": "..."}."""
    try:
        conversacion_id = int(conversacion_id)
    except (TypeError, ValueError):
        return {"ok": False, "motivo": "Falta la conversación."}
    if not campana_codigo_destino:
        return {"ok": False, "motivo": "No está configurada la campaña de devolución."}

    ahora = datetime.now(LIMA_TZ)
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT asesor_id, estado, campana_id, entrada_cola FROM conversaciones WHERE id = %s FOR UPDATE",
                (conversacion_id,),
            )
            fila = cur.fetchone()
            if fila is None:
                conn.rollback()
                return {"ok": False, "motivo": "La conversación no existe."}
            asesor_origen_id, estado, campana_origen_id, entrada_cola = fila
            if estado != "asignada":
                conn.rollback()
                return {"ok": False, "motivo": "La conversación ya no está asignada a un asesor."}
            if asesor_origen_id != asesor_id:
                conn.rollback()
                return {"ok": False, "motivo": "Esta conversación ya no está a tu cargo."}

            cur.execute("SELECT id, nombre FROM campanas WHERE codigo = %s AND activo = TRUE",
                        (campana_codigo_destino,))
            destino = cur.fetchone()
            if destino is None:
                conn.rollback()
                return {"ok": False, "motivo": f"La campaña {campana_codigo_destino} no existe o está inactiva."}
            campana_destino_id, campana_destino_nombre = destino
            if campana_destino_id == campana_origen_id:
                conn.rollback()
                return {"ok": False, "motivo": "La conversación ya está en esa campaña."}

            cur.execute(
                """UPDATE conversaciones
                   SET estado = 'en_cola', asesor_id = NULL, asignado_en = NULL, pausada_en = NULL,
                       campana_id = %s, entrada_cola = COALESCE(entrada_cola, %s)
                   WHERE id = %s""",
                (campana_destino_id, ahora, conversacion_id),
            )
            cur.execute("SELECT nombre_display FROM asesores WHERE id = %s", (asesor_id,))
            r = cur.fetchone()
            nombre_asesor = (r[0] if r else None) or "Tu asesor"
            # El motivo NO va en el mensaje (el cliente ve el historial): queda en express_devoluciones y en el log.
            texto_sistema = f"↩️ {nombre_asesor} derivó la conversación a {campana_destino_nombre}."
            cur.execute(
                """INSERT INTO mensajes (conversacion_id, emisor_tipo, tipo_contenido, contenido, enviado_en)
                   VALUES (%s, 'bot', 'texto', %s, %s)""",
                (conversacion_id, texto_sistema, ahora),
            )
            if texto_cliente:
                cur.execute(
                    """INSERT INTO mensajes (conversacion_id, emisor_tipo, tipo_contenido, contenido, enviado_en)
                       VALUES (%s, 'bot', 'texto', %s, %s)""",
                    (conversacion_id, texto_cliente, ahora),
                )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        release_connection(conn)

    logger.info("Conversación %s devuelta por asesor %s a la campaña %s (entrada_cola original %s). Motivo: %s",
                conversacion_id, asesor_id, campana_codigo_destino, entrada_cola, motivo)
    await manager.enviar_a_asesor(asesor_id, {
        "type": "conversacion_removida",
        "payload": {"conversacion_id": conversacion_id, "motivo": "devuelta",
                    "nombre_destino": campana_destino_nombre},
    })
    if texto_cliente:
        await manager.enviar_a_widget(conversacion_id, {"type": "mensaje_bot", "payload": {"texto": texto_cliente}})
    await manager.enviar_a_widget(conversacion_id, {"type": "en_cola", "payload": {}})
    await manager.notificar_escuchas(conversacion_id, {
        "type": "mensaje_conversacion",
        "payload": {"conversacion_id": conversacion_id, "emisor_tipo": "bot", "texto": texto_sistema},
    })
    await supervisor.notificar_cambio_asesor(asesor_id, manager)
    # Intenta asignarla ya mismo en la campaña destino; si no hay nadie, queda en cola (y el reintento
    # periódico de la cola la toma apenas alguien se libere).
    await intentar_asignar_conversacion(conversacion_id, manager)
    return {"ok": True, "campana_destino_id": campana_destino_id, "campana_destino_nombre": campana_destino_nombre}
