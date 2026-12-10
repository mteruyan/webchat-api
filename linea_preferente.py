"""
linea_preferente.py — Línea Preferente: canal exclusivo para brokers, encargados de RR.HH. y Postventa de Sanitas.

Reemplaza a los grupos de WhatsApp con call center/postventa. Cómo funciona:
  - Los contactos entran por una PWA propia (/preferente). El widget se conecta con ?canal=preferente.
  - Siempre se valida el celular con el código SMS (la aprobación es por número: sin código no hay acceso).
  - Con el celular validado se busca en la lista de contactos aprobados (tabla linea_preferente_contactos, la
    mantienen los supervisores de la campaña desde Sofi Desk). Aprobado -> menú preferente -> campaña
    linea_preferente (24x7, la atiende el equipo de emergencias). No aprobado -> mensaje y cierre.
  - Alerta: si una conversación de la campaña sigue en cola o sin primera respuesta del asesor pasados N minutos
    (configuración alerta_linea_preferente_min), se avisa a los supervisores que tienen la campaña. Se repite
    cada N minutos mientras nadie la atienda.

Tablas y nodos del bot: migracion_linea_preferente.sql. No importa main.py.
"""
import logging
import re
from datetime import datetime, timedelta, timezone

from db import get_connection, release_connection

logger = logging.getLogger(__name__)
LIMA_TZ = timezone(timedelta(hours=-5))

CAMPANA_CODIGO = "linea_preferente"
NODO_INICIO = "pref_inicio"                # saludo + pide el celular (flujo normal de validación)
NODO_VERIFICADO = "pref_verificado"        # celular ya validado: busca el contacto en la lista
NODO_SIN_VERIFICAR = "pref_sin_verificar"  # "No me llega el código": sin código no se entra
VARIABLE_CANAL = "LINEA_PREFERENTE"

TIPOS = {
    "broker": "Broker / Corredor",
    "rrhh": "RR.HH. empresa cliente",
    "postventa": "Postventa Sanitas",
    "otro": "Otro",
}
ALERTA_MIN_DEFECTO = 3


def celular_9(valor) -> str | None:
    """Los 9 dígitos de un celular peruano (acepta 51 / +51 delante), o None si no es válido."""
    digitos = re.sub(r"\D", "", str(valor or ""))
    if len(digitos) == 11 and digitos.startswith("51"):
        digitos = digitos[2:]
    return digitos if re.fullmatch(r"9\d{8}", digitos) else None


# ---------------------------------------------------------------------------
# Acción del bot (accion_api "lp_buscar_contacto", nodo pref_verificado; la llama bot_engine con su cursor)
# ---------------------------------------------------------------------------
def accion_buscar_contacto(cur, parametros: dict, variables: dict) -> dict:
    """Busca el celular validado en la lista de contactos aprobados. Si está activo, deja sus datos en las
    variables de sesión (LP_NOMBRE, LP_TIPO, LP_EMPRESA, LP_CARGO) para los textos del bot y la ficha que ve el
    asesor, y guarda el nombre en usuarios_webchat (así la bandeja del asesor muestra quién escribe).
    Usa el MISMO cursor del turno del bot: el bot ya tiene bloqueada la fila de usuarios_webchat (acaba de guardar
    el celular validado); con otra conexión, el UPDATE se quedaría esperando a esa transacción."""
    cel = celular_9(parametros.get("celular") or (variables or {}).get("CELULAR"))
    if not cel:
        return {"status": 200, "response": {"aprobado": False}}
    try:
        cur.execute("SAVEPOINT sp_lp")
        cur.execute("""SELECT id, nombre, tipo, COALESCE(empresa, ''), COALESCE(cargo, '')
                       FROM linea_preferente_contactos WHERE celular = %s AND activo = TRUE""", (cel,))
        fila = cur.fetchone()
        if fila:
            cur.execute("UPDATE linea_preferente_contactos SET ultimo_uso_en = NOW() WHERE id = %s", (fila[0],))
            conv = (variables or {}).get("CONVERSACION_ID")
            if conv and str(conv).isdigit():
                cur.execute("""UPDATE usuarios_webchat SET nombre = %s
                               WHERE id = (SELECT usuario_id FROM conversaciones WHERE id = %s)""",
                            (fila[1][:150], int(conv)))
        cur.execute("RELEASE SAVEPOINT sp_lp")
    except Exception:  # noqa: BLE001
        cur.execute("ROLLBACK TO SAVEPOINT sp_lp")
        logger.exception("Línea Preferente: no se pudo buscar el contacto (¿falta migracion_linea_preferente.sql?)")
        return {"status": 500, "response": {"aprobado": False}}
    if not fila:
        logger.info("Línea Preferente: el celular %s no está aprobado", cel)
        return {"status": 200, "response": {"aprobado": False}}
    _cid, nombre, tipo, empresa, cargo = fila
    if isinstance(variables, dict):
        variables.update({
            "LP_NOMBRE": nombre, "LP_TIPO": TIPOS.get(tipo, tipo), "LP_EMPRESA": empresa or "-",
            "LP_CARGO": cargo or "-", "NOMBRE_USUARIO": nombre,
        })
    return {"status": 200, "response": {"aprobado": True, "nombre": nombre}}


# ---------------------------------------------------------------------------
# Mantenimiento (supervisores de la campaña, desde Sofi Desk)
# ---------------------------------------------------------------------------
def puede_administrar(alcance) -> bool:
    """alcance de supervisor.obtener_alcance: None = supervisor máximo (ve todo)."""
    return alcance is None or CAMPANA_CODIGO in (alcance.get("codigos") or [])


def listar() -> list[dict]:
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT lp.id, lp.celular, lp.nombre, lp.tipo, COALESCE(lp.empresa, ''), COALESCE(lp.cargo, ''),
                                  COALESCE(lp.notas, ''), lp.activo, lp.creado_en, lp.actualizado_en, lp.ultimo_uso_en,
                                  COALESCE(a.nombre_display, a.nombre, '')
                           FROM linea_preferente_contactos lp
                           LEFT JOIN asesores a ON a.id = COALESCE(lp.actualizado_por, lp.creado_por)
                           ORDER BY lp.activo DESC, lp.nombre""")
            filas = cur.fetchall()
        conn.rollback()
    finally:
        release_connection(conn)

    def iso(t):
        return t.isoformat() if t else None
    return [{"id": i, "celular": cel, "nombre": n, "tipo": t, "tipo_nombre": TIPOS.get(t, t), "empresa": e,
             "cargo": c, "notas": no, "activo": bool(ac), "creado_en": iso(cr), "actualizado_en": iso(ae),
             "ultimo_uso_en": iso(uu), "actualizado_por": por}
            for i, cel, n, t, e, c, no, ac, cr, ae, uu, por in filas]


def guardar(datos: dict, supervisor_id: int) -> dict:
    """Crea o actualiza (por id, o por celular si ya existe). Devuelve {"ok", "id"} o {"ok": False, "motivo"}."""
    cel = celular_9(datos.get("celular"))
    if not cel:
        return {"ok": False, "motivo": "El celular debe tener 9 dígitos y empezar con 9."}
    nombre = re.sub(r"\s+", " ", str(datos.get("nombre") or "")).strip()[:150]
    if len(nombre) < 3:
        return {"ok": False, "motivo": "Escribe el nombre del contacto."}
    tipo = str(datos.get("tipo") or "").strip()
    if tipo not in TIPOS:
        return {"ok": False, "motivo": "Elige el tipo de contacto."}
    empresa = str(datos.get("empresa") or "").strip()[:150]
    cargo = str(datos.get("cargo") or "").strip()[:100]
    notas = str(datos.get("notas") or "").strip()[:1000]
    activo = bool(datos.get("activo", True))
    try:
        cid = int(datos.get("id")) if datos.get("id") not in (None, "", 0) else None
    except (TypeError, ValueError):
        cid = None
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM linea_preferente_contactos WHERE celular = %s", (cel,))
            otro = cur.fetchone()
            if otro and cid and otro[0] != cid:
                conn.rollback()
                return {"ok": False, "motivo": "Ese celular ya está registrado en otro contacto."}
            if cid is None and otro:
                cid = otro[0]
            if cid:
                cur.execute("""UPDATE linea_preferente_contactos
                               SET celular = %s, nombre = %s, tipo = %s, empresa = %s, cargo = %s, notas = %s,
                                   activo = %s, actualizado_por = %s, actualizado_en = NOW()
                               WHERE id = %s RETURNING id""",
                            (cel, nombre, tipo, empresa or None, cargo or None, notas or None, activo, supervisor_id, cid))
                fila = cur.fetchone()
                if not fila:
                    conn.rollback()
                    return {"ok": False, "motivo": "El contacto ya no existe."}
            else:
                cur.execute("""INSERT INTO linea_preferente_contactos
                                 (celular, nombre, tipo, empresa, cargo, notas, activo, creado_por, actualizado_por)
                               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
                            (cel, nombre, tipo, empresa or None, cargo or None, notas or None, activo,
                             supervisor_id, supervisor_id))
                fila = cur.fetchone()
        conn.commit()
        logger.info("Línea Preferente: contacto %s (%s) guardado por el supervisor %s", fila[0], cel, supervisor_id)
        return {"ok": True, "id": fila[0]}
    except Exception:  # noqa: BLE001
        conn.rollback()
        logger.exception("Línea Preferente: no se pudo guardar el contacto")
        return {"ok": False, "motivo": "No se pudo guardar. ¿Ya se ejecutó migracion_linea_preferente.sql?"}
    finally:
        release_connection(conn)


def eliminar(contacto_id: int) -> bool:
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM linea_preferente_contactos WHERE id = %s", (contacto_id,))
            ok = cur.rowcount > 0
        conn.commit()
        return ok
    except Exception:  # noqa: BLE001
        conn.rollback()
        logger.exception("Línea Preferente: no se pudo eliminar el contacto %s", contacto_id)
        return False
    finally:
        release_connection(conn)


def obtener(contacto_id: int) -> dict | None:
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id, celular, nombre, activo FROM linea_preferente_contactos WHERE id = %s",
                        (contacto_id,))
            f = cur.fetchone()
        conn.rollback()
    finally:
        release_connection(conn)
    return {"id": f[0], "celular": f[1], "nombre": f[2], "activo": bool(f[3])} if f else None


# ---------------------------------------------------------------------------
# Alerta a supervisores: conversación de la campaña que nadie atiende
# ---------------------------------------------------------------------------
def sin_atender(minutos: int) -> list[dict]:
    """Conversaciones de la campaña que llevan al menos `minutos` en cola, o asignadas sin que el asesor haya
    escrito todavía (la bienvenida automática no cuenta). Solo las de las últimas 12 horas."""
    ahora = datetime.now(LIMA_TZ)
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT c.id, c.campana_id, c.estado,
                          CASE WHEN c.estado = 'en_cola' THEN c.entrada_cola ELSE c.asignado_en END AS desde,
                          COALESCE(NULLIF(u.nombre, ''), c.variables_sesion->>'LP_NOMBRE', ''),
                          COALESCE(c.variables_sesion->>'LP_EMPRESA', ''),
                          COALESCE(c.variables_sesion->>'LP_SOLICITUD', ''),
                          COALESCE(a.nombre_display, a.nombre, '')
                   FROM conversaciones c
                   JOIN campanas cam ON cam.id = c.campana_id AND cam.codigo = %s
                   JOIN usuarios_webchat u ON u.id = c.usuario_id
                   LEFT JOIN asesores a ON a.id = c.asesor_id
                   WHERE (c.estado = 'en_cola' AND c.entrada_cola < %s AND c.entrada_cola > %s)
                      OR (c.estado = 'asignada' AND c.pausada_en IS NULL
                          AND c.asignado_en < %s AND c.asignado_en > %s
                          AND NOT EXISTS (SELECT 1 FROM mensajes m WHERE m.conversacion_id = c.id
                                            AND m.emisor_tipo IN ('asesor', 'supervisor')
                                            AND m.enviado_en >= c.asignado_en))
                   ORDER BY desde""",
                (CAMPANA_CODIGO, ahora - timedelta(minutes=minutos), ahora - timedelta(hours=12),
                 ahora - timedelta(minutes=minutos), ahora - timedelta(hours=12)))
            filas = cur.fetchall()
        conn.rollback()
    except Exception:  # noqa: BLE001
        conn.rollback()
        logger.warning("Línea Preferente: no se pudo revisar la alerta", exc_info=True)
        filas = []
    finally:
        release_connection(conn)
    return [{"conversacion_id": cid, "campana_id": camp, "estado": est, "desde": desde.isoformat(),
             "minutos": int((ahora - desde).total_seconds() // 60), "cliente": cli, "empresa": emp,
             "solicitud": sol, "asesor": ase}
            for cid, camp, est, desde, cli, emp, sol, ase in filas if desde]
