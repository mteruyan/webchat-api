"""
lp_grupos.py — Línea Preferente con GRUPOS (dic-2026): reemplaza a los grupos de WhatsApp con call center/postventa.

Modelo
  - Grupo: uno por broker. Miembros por invitación (por celular): el broker y su gente, y las de Postventa
    (contactos de tipo 'postventa'; una de Postventa está en muchos grupos). Los contactos son los de
    linea_preferente_contactos (ver linea_preferente.py).
  - Tema: cada requerimiento (emergencia, autorización/carta de garantía, traslado, consulta) es un tema del grupo,
    con su propio chat. Todos los miembros del grupo lo ven y pueden escribir.
  - Cada tema es por dentro una conversación de Sofi Desk (campaña linea_preferente, 24x7, con prioridad): entra a
    la cola, la toma el asesor de turno y ahí se responde. El asesor lo cierra (= tema resuelto). Si alguien vuelve
    a escribir en un tema resuelto, se reabre con una conversación nueva (queda todo en el mismo tema).
  - Los asesores NO están en el grupo como personas: responde "el equipo de turno" (quien tome la conversación).

Por dentro
  - Los mensajes van en la tabla `mensajes` de siempre, en las conversaciones del tema (lp_tema_conversaciones).
    Los de miembros: emisor_tipo='usuario', con el autor al inicio del texto (para que el asesor sepa quién
    escribe) y metadata.lp = {contacto_id, nombre, rol, texto}.
  - El estado del tema sale de su conversación actual: en_cola = abierto, asignada = en atención, cerrada = resuelto.
  - Ingreso a la PWA: celular + código SMS -> token propio (claim "lp_contacto", nunca sirve como token de staff).
  - Tiempo real: HUB guarda los WebSockets de la PWA por contacto; main.py le entrega los eventos de los temas
    (ver manager.enviar_a_widget) y, con varias instancias, se reparten por el bus (tipo "lpg").

Tablas: migracion_lp_grupos.sql. La parte asíncrona (avisar al asesor, asignar, difundir) está en main.py.
"""
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from datetime import datetime, timedelta, timezone

import jwt

import linea_preferente
from db import get_connection, release_connection

logger = logging.getLogger(__name__)
LIMA_TZ = timezone(timedelta(hours=-5))

TIPOS_TEMA = {
    "emergencia": "🚨 Emergencia",
    "autorizacion": "📄 Autorización / Carta de garantía",
    "traslado": "🚑 Traslado en ambulancia",
    "consulta": "💬 Consulta",
}
ESTADOS = {"en_cola": "abierto", "asignada": "en_atencion", "cerrada": "resuelto"}
TOKEN_DIAS = 365                  # la verificación del celular "no vence" (igual que en el webchat)
OTP_MINUTOS = 10
OTP_MAX_INTENTOS = 5
OTP_MAX_POR_HORA = 5
MAX_TEXTO = 4000


def _ahora():
    return datetime.now(LIMA_TZ)


def _iso(t):
    return t.isoformat() if t else None


def _rol(tipo: str) -> str:
    return {"broker": "Broker", "rrhh": "RR.HH.", "postventa": "Postventa", "otro": "Invitado"}.get(tipo, "Invitado")


def es_postventa(contacto: dict | None) -> bool:
    return bool(contacto) and contacto.get("tipo") == "postventa"


# ---------------------------------------------------------------------------
# Token de la PWA
# ---------------------------------------------------------------------------
def crear_token(contacto_id: int, version: int) -> str:
    payload = {"lp_contacto": contacto_id, "v": version,
               "exp": datetime.now(timezone.utc) + timedelta(days=TOKEN_DIAS)}
    return jwt.encode(payload, os.environ["SECRET_KEY"], algorithm="HS256")


def leer_token(token: str | None) -> dict | None:
    """Contacto activo dueño del token, o None. Se revisa en la base en cada uso: al desactivar a alguien (o al
    subir su sesion_version) su token deja de servir al instante."""
    if not token:
        return None
    try:
        datos = jwt.decode(token, os.environ["SECRET_KEY"], algorithms=["HS256"])
        cid, version = int(datos["lp_contacto"]), int(datos.get("v", 1))
    except (jwt.PyJWTError, KeyError, TypeError, ValueError):
        return None
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT id, celular, nombre, tipo, COALESCE(empresa, ''), COALESCE(cargo, ''), sesion_version
                           FROM linea_preferente_contactos WHERE id = %s AND activo = TRUE""", (cid,))
            f = cur.fetchone()
        conn.rollback()
    finally:
        release_connection(conn)
    if not f or f[6] != version:
        return None
    return {"id": f[0], "celular": f[1], "nombre": f[2], "tipo": f[3], "rol": _rol(f[3]), "empresa": f[4],
            "cargo": f[5]}


# ---------------------------------------------------------------------------
# Ingreso con código SMS
# ---------------------------------------------------------------------------
def _hash_codigo(celular: str, codigo: str) -> str:
    return hmac.new(os.environ["SECRET_KEY"].encode(), f"{celular}:{codigo}".encode(), hashlib.sha256).hexdigest()


def pedir_codigo(celular_txt: str, enviar_sms) -> dict:
    """enviar_sms(celular_51, texto, texto_registro) -> bool (api_handlers.enviar_sms_danaconnect envuelto)."""
    cel = linea_preferente.celular_9(celular_txt)
    if not cel:
        return {"ok": False, "motivo": "Escribe tu celular de 9 dígitos."}
    codigo = f"{secrets.randbelow(1000000):06d}"
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM linea_preferente_contactos WHERE celular = %s AND activo = TRUE", (cel,))
            if not cur.fetchone():
                conn.rollback()
                return {"ok": False, "motivo": "Este número no está habilitado en la Línea Preferente. "
                                               "Pide acceso a tu ejecutivo de Postventa de Sanitas."}
            cur.execute("SELECT enviados, ventana_desde FROM lp_otp WHERE celular = %s FOR UPDATE", (cel,))
            f = cur.fetchone()
            enviados = 0
            if f and f[1] and _ahora() - f[1] < timedelta(hours=1):
                enviados = f[0] or 0
            if enviados >= OTP_MAX_POR_HORA:
                conn.rollback()
                return {"ok": False, "motivo": "Pediste muchos códigos. Espera unos minutos e inténtalo de nuevo."}
            cur.execute(
                """INSERT INTO lp_otp (celular, codigo_hash, expira_en, intentos, enviados, ventana_desde)
                   VALUES (%s, %s, %s, 0, 1, NOW())
                   ON CONFLICT (celular) DO UPDATE SET codigo_hash = EXCLUDED.codigo_hash, expira_en = EXCLUDED.expira_en,
                       intentos = 0,
                       enviados = CASE WHEN lp_otp.ventana_desde > NOW() - INTERVAL '1 hour' THEN lp_otp.enviados + 1 ELSE 1 END,
                       ventana_desde = CASE WHEN lp_otp.ventana_desde > NOW() - INTERVAL '1 hour' THEN lp_otp.ventana_desde ELSE NOW() END""",
                (cel, _hash_codigo(cel, codigo), _ahora() + timedelta(minutes=OTP_MINUTOS)))
        conn.commit()
    except Exception:  # noqa: BLE001
        conn.rollback()
        logger.exception("Línea Preferente: no se pudo generar el código")
        return {"ok": False, "motivo": "No pudimos generar el código. ¿Ya se ejecutó migracion_lp_grupos.sql?"}
    finally:
        release_connection(conn)
    texto = f"Sanitas Linea Preferente: tu codigo es {codigo}. Vence en {OTP_MINUTOS} minutos. No lo compartas."
    if not enviar_sms("51" + cel, texto, texto.replace(codigo, "******")):
        return {"ok": False, "motivo": "No pudimos enviar el SMS. Inténtalo de nuevo en un momento."}
    return {"ok": True, "celular": cel}


def validar_codigo(celular_txt: str, codigo: str) -> dict:
    cel = linea_preferente.celular_9(celular_txt)
    codigo = re.sub(r"\D", "", str(codigo or ""))
    if not cel or len(codigo) != 6:
        return {"ok": False, "motivo": "Escribe el código de 6 dígitos."}
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT codigo_hash, expira_en, intentos FROM lp_otp WHERE celular = %s FOR UPDATE", (cel,))
            f = cur.fetchone()
            if not f or not f[0] or f[1] < _ahora():
                conn.rollback()
                return {"ok": False, "motivo": "El código venció o ya se usó. Pide uno nuevo."}
            if f[2] >= OTP_MAX_INTENTOS:
                conn.rollback()
                return {"ok": False, "motivo": "Demasiados intentos. Pide un código nuevo."}
            if not hmac.compare_digest(f[0], _hash_codigo(cel, codigo)):
                cur.execute("UPDATE lp_otp SET intentos = intentos + 1 WHERE celular = %s", (cel,))
                conn.commit()
                return {"ok": False, "motivo": "El código no es correcto."}
            cur.execute("UPDATE lp_otp SET codigo_hash = NULL WHERE celular = %s", (cel,))
            cur.execute("""SELECT id, sesion_version, nombre FROM linea_preferente_contactos
                           WHERE celular = %s AND activo = TRUE""", (cel,))
            c = cur.fetchone()
            if c:
                cur.execute("UPDATE linea_preferente_contactos SET ultimo_uso_en = NOW() WHERE id = %s", (c[0],))
        conn.commit()
    finally:
        release_connection(conn)
    if not c:
        return {"ok": False, "motivo": "Este número ya no está habilitado."}
    return {"ok": True, "token": crear_token(c[0], c[1]), "nombre": c[2]}


# ---------------------------------------------------------------------------
# Usuarios internos (usuarios_webchat) — con token aleatorio: nunca se puede abrir un widget con ellos
# ---------------------------------------------------------------------------
def _usuario_interno(cur, tabla: str, fila_id: int) -> int:
    """usuarios_webchat del grupo (dueño de las conversaciones de sus temas) o del contacto (sus avisos push)."""
    cur.execute(f"SELECT usuario_id FROM {tabla} WHERE id = %s FOR UPDATE", (fila_id,))
    f = cur.fetchone()
    if f and f[0]:
        return f[0]
    token = f"lp{tabla[:3]}-{fila_id}-{secrets.token_urlsafe(24)}"
    cur.execute("INSERT INTO usuarios_webchat (sesion_token, creado_en, ultima_actividad) VALUES (%s, NOW(), NOW()) "
                "RETURNING id", (token,))
    uid = cur.fetchone()[0]
    cur.execute(f"UPDATE {tabla} SET usuario_id = %s WHERE id = %s", (uid, fila_id))
    return uid


def sesion_push_de(contacto_id: int) -> str:
    """sesion_token interno del contacto, para registrar su suscripción push (push.guardar_suscripcion)."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            uid = _usuario_interno(cur, "linea_preferente_contactos", contacto_id)
            cur.execute("SELECT sesion_token FROM usuarios_webchat WHERE id = %s", (uid,))
            token = cur.fetchone()[0]
        conn.commit()
        return token
    finally:
        release_connection(conn)


# ---------------------------------------------------------------------------
# Lecturas
# ---------------------------------------------------------------------------
def _es_miembro(cur, contacto_id: int, grupo_id: int) -> bool:
    cur.execute("""SELECT 1 FROM lp_grupo_miembros m JOIN lp_grupos g ON g.id = m.grupo_id AND g.activo
                   WHERE m.grupo_id = %s AND m.contacto_id = %s""", (grupo_id, contacto_id))
    return cur.fetchone() is not None


_SQL_NO_LEIDOS = """
    SELECT count(*) FROM mensajes m
    JOIN lp_tema_conversaciones tc ON tc.conversacion_id = m.conversacion_id
    WHERE tc.tema_id = t.id
      AND m.id > COALESCE((SELECT l.ultimo_mensaje_id FROM lp_lecturas l
                           WHERE l.tema_id = t.id AND l.contacto_id = %(yo)s), 0)
      AND m.emisor_tipo IN ('usuario', 'asesor', 'supervisor')
      AND COALESCE(m.metadata->'lp'->>'contacto_id', '') <> %(yo_txt)s
"""

_SQL_ULTIMO = """
    SELECT m.id, m.emisor_tipo, m.tipo_contenido, m.contenido, m.metadata, m.enviado_en,
           COALESCE(a.nombre_display, a.nombre)
    FROM mensajes m
    JOIN lp_tema_conversaciones tc ON tc.conversacion_id = m.conversacion_id
    LEFT JOIN asesores a ON a.id = m.emisor_id AND m.emisor_tipo IN ('asesor', 'supervisor')
    WHERE tc.tema_id = t.id AND m.emisor_tipo IN ('usuario', 'asesor', 'supervisor')
    ORDER BY m.id DESC LIMIT 1
"""


def _resumen_mensaje(emisor, tipo_cont, contenido, metadata, asesor_nombre) -> tuple[str, str]:
    """(autor, texto corto) para listas."""
    md = metadata if isinstance(metadata, dict) else (json.loads(metadata) if metadata else {})
    lp = md.get("lp") or {}
    if md.get("eliminado_en"):
        texto = "🚫 Mensaje eliminado"
    elif tipo_cont != "texto":
        texto = "📎 Archivo"
    else:
        texto = lp.get("texto") if emisor == "usuario" and lp else (contenido or "")
    if emisor == "usuario":
        autor = lp.get("nombre") or "Miembro"
    else:
        autor = (asesor_nombre or "Equipo de turno") + " · Sanitas"
    return autor, re.sub(r"\s+", " ", texto or "")[:120]


# ---------------------------------------------------------------------------
# Consultas de la PWA
# ---------------------------------------------------------------------------
def grupos_de(contacto: dict) -> list[dict]:
    yo = contacto["id"]
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT g.id, g.nombre, COALESCE(g.descripcion, ''),
                                  (SELECT count(*) FROM lp_grupo_miembros x WHERE x.grupo_id = g.id)
                           FROM lp_grupos g JOIN lp_grupo_miembros m ON m.grupo_id = g.id AND m.contacto_id = %s
                           WHERE g.activo ORDER BY g.nombre""", (yo,))
            grupos = cur.fetchall()
            res = []
            for gid, nombre, desc, n_miembros in grupos:
                cur.execute(f"""SELECT t.id, ({_SQL_NO_LEIDOS}) AS nl,
                                       c.estado
                                FROM lp_temas t LEFT JOIN conversaciones c ON c.id = t.conversacion_id
                                WHERE t.grupo_id = %(g)s""", {"yo": yo, "yo_txt": str(yo), "g": gid})
                temas = cur.fetchall()
                no_leidos = sum(int(r[1] or 0) for r in temas)
                abiertos = sum(1 for r in temas if r[2] in ("en_cola", "asignada"))
                cur.execute(f"""SELECT t.id, t.titulo, u.* FROM lp_temas t, LATERAL ({_SQL_ULTIMO}) u
                                WHERE t.grupo_id = %s ORDER BY u.id DESC LIMIT 1""", (gid,))
                u = cur.fetchone()
                ultimo = None
                if u:
                    autor, texto = _resumen_mensaje(u[3], u[4], u[5], u[6], u[8])
                    ultimo = {"tema": u[1], "autor": autor, "texto": texto, "hora": _iso(u[7])}
                res.append({"id": gid, "nombre": nombre, "descripcion": desc, "miembros": n_miembros,
                            "no_leidos": no_leidos, "abiertos": abiertos, "ultimo": ultimo})
        conn.rollback()
    finally:
        release_connection(conn)
    res.sort(key=lambda g: (g["ultimo"] or {}).get("hora") or "", reverse=True)
    return res


def grupo_detalle(contacto: dict, grupo_id: int) -> dict | None:
    yo = contacto["id"]
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            if not _es_miembro(cur, yo, grupo_id):
                conn.rollback()
                return None
            cur.execute("SELECT id, nombre, COALESCE(descripcion, '') FROM lp_grupos WHERE id = %s", (grupo_id,))
            g = cur.fetchone()
            cur.execute("""SELECT c.id, c.nombre, c.tipo, COALESCE(c.empresa, ''), COALESCE(c.cargo, ''), c.celular
                           FROM lp_grupo_miembros m JOIN linea_preferente_contactos c ON c.id = m.contacto_id
                           WHERE m.grupo_id = %s AND c.activo
                           ORDER BY (c.tipo = 'postventa') DESC, c.nombre""", (grupo_id,))
            ver_cel = es_postventa(contacto)
            miembros = [{"id": i, "nombre": n, "tipo": t, "rol": _rol(t), "empresa": e, "cargo": ca,
                         "celular": cel if ver_cel else None, "yo": i == yo}
                        for i, n, t, e, ca, cel in cur.fetchall()]
            cur.execute(f"""SELECT t.id, t.tipo, t.titulo, COALESCE(t.dni_paciente, ''), t.creado_en,
                                   c.estado, COALESCE(a.nombre_display, a.nombre), cr.nombre,
                                   ({_SQL_NO_LEIDOS}) AS nl,
                                   (SELECT count(*) FROM lp_tema_participantes p WHERE p.tema_id = t.id AND p.contacto_id = %(yo)s)
                            FROM lp_temas t
                            LEFT JOIN conversaciones c ON c.id = t.conversacion_id
                            LEFT JOIN asesores a ON a.id = c.asesor_id
                            LEFT JOIN linea_preferente_contactos cr ON cr.id = t.creado_por_contacto
                            WHERE t.grupo_id = %(g)s
                            ORDER BY t.id DESC LIMIT 300""", {"yo": yo, "yo_txt": str(yo), "g": grupo_id})
            filas = cur.fetchall()
            temas = []
            for tid, tipo, titulo, dni, creado, estado, asesor, creador, nl, participo in filas:
                cur.execute(f"SELECT u.* FROM (SELECT %s AS id) t, LATERAL ({_SQL_ULTIMO}) u", (tid,))
                u = cur.fetchone()
                ultimo = None
                if u:
                    autor, texto = _resumen_mensaje(u[1], u[2], u[3], u[4], u[6])
                    ultimo = {"autor": autor, "texto": texto, "hora": _iso(u[5])}
                temas.append({"id": tid, "tipo": tipo, "tipo_nombre": TIPOS_TEMA.get(tipo, tipo), "titulo": titulo,
                              "dni_paciente": dni, "creado_en": _iso(creado), "creado_por": creador,
                              "estado": ESTADOS.get(estado, "abierto"),
                              "asesor": asesor if estado == "asignada" else None,
                              "no_leidos": int(nl or 0), "participo": bool(participo), "ultimo": ultimo})
            # Abiertos primero; dentro de cada bloque, lo más reciente arriba.
            temas.sort(key=lambda t: (t["ultimo"] or {}).get("hora") or t["creado_en"] or "", reverse=True)
            temas.sort(key=lambda t: t["estado"] == "resuelto")
        conn.rollback()
    finally:
        release_connection(conn)
    return {"id": g[0], "nombre": g[1], "descripcion": g[2], "miembros": miembros, "temas": temas,
            "puede_administrar": es_postventa(contacto)}


def _tema_y_grupo(cur, contacto_id: int, tema_id: int):
    cur.execute("""SELECT t.id, t.grupo_id, t.conversacion_id, t.tipo, t.titulo, COALESCE(t.dni_paciente, ''), g.nombre
                   FROM lp_temas t JOIN lp_grupos g ON g.id = t.grupo_id AND g.activo
                   JOIN lp_grupo_miembros m ON m.grupo_id = t.grupo_id AND m.contacto_id = %s
                   WHERE t.id = %s""", (contacto_id, tema_id))
    return cur.fetchone()


def mensajes_tema(contacto: dict, tema_id: int, despues_de: int = 0) -> dict | None:
    yo = contacto["id"]
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            t = _tema_y_grupo(cur, yo, tema_id)
            if not t:
                conn.rollback()
                return None
            cur.execute("""SELECT m.id, m.emisor_tipo, m.tipo_contenido, m.contenido, m.metadata, m.enviado_en,
                                  COALESCE(a.nombre_display, a.nombre)
                           FROM mensajes m
                           JOIN lp_tema_conversaciones tc ON tc.conversacion_id = m.conversacion_id
                           LEFT JOIN asesores a ON a.id = m.emisor_id AND m.emisor_tipo IN ('asesor', 'supervisor')
                           WHERE tc.tema_id = %s AND m.id > %s
                           ORDER BY m.id LIMIT 800""", (tema_id, int(despues_de or 0)))
            filas = cur.fetchall()
            mensajes = []
            for mid, emisor, tipo_cont, contenido, metadata, enviado, asesor in filas:
                md = metadata if isinstance(metadata, dict) else (json.loads(metadata) if metadata else {})
                if md.get("lp_ficha"):
                    # La ficha es para el asesor; al grupo solo se le muestra que el tema se reabrió.
                    if (contenido or "").startswith("🔄"):
                        mensajes.append({"id": mid, "hora": _iso(enviado), "clase": "sistema", "autor": "", "rol": "",
                                         "propio": False, "archivo": False, "ruta": None,
                                         "texto": "🔄 Tema reabierto: lo verá el equipo de turno"})
                    continue
                lp = md.get("lp") or {}
                es_archivo = tipo_cont != "texto" and isinstance(contenido, str) and contenido.startswith("webchat/")
                item = {"id": mid, "hora": _iso(enviado), "archivo": es_archivo,
                        "ruta": contenido if es_archivo else None, "nombre_archivo": lp.get("archivo_nombre")}
                if md.get("eliminado_en"):
                    item.update(texto="🚫 Mensaje eliminado", archivo=False, ruta=None)
                elif not es_archivo:
                    item["texto"] = lp.get("texto") if emisor == "usuario" and lp else (contenido or "")
                if emisor == "usuario":
                    item.update(clase="miembro", autor=lp.get("nombre") or "Miembro", rol=lp.get("rol") or "",
                                propio=str(lp.get("contacto_id")) == str(yo))
                elif emisor in ("asesor", "supervisor"):
                    item.update(clase="sanitas", autor=asesor or "Equipo de turno", rol="Equipo de turno",
                                propio=False)
                else:   # bot / sistema: bienvenida, transferencias, reapertura, cierre
                    item.update(clase="sistema", autor="", rol="", propio=False)
                mensajes.append(item)
            if filas:
                cur.execute("""INSERT INTO lp_lecturas (contacto_id, tema_id, ultimo_mensaje_id, leido_en)
                               VALUES (%s, %s, %s, NOW())
                               ON CONFLICT (contacto_id, tema_id) DO UPDATE
                               SET ultimo_mensaje_id = GREATEST(lp_lecturas.ultimo_mensaje_id, EXCLUDED.ultimo_mensaje_id),
                                   leido_en = NOW()""", (yo, tema_id, filas[-1][0]))
            cur.execute("""SELECT c.id, c.nombre, l.ultimo_mensaje_id FROM lp_lecturas l
                           JOIN linea_preferente_contactos c ON c.id = l.contacto_id
                           WHERE l.tema_id = %s AND l.contacto_id <> %s""", (tema_id, yo))
            vistos = [{"contacto_id": i, "nombre": n, "ultimo_mensaje_id": u} for i, n, u in cur.fetchall()]
            cur.execute("""SELECT c.estado, COALESCE(a.nombre_display, a.nombre) FROM conversaciones c
                           LEFT JOIN asesores a ON a.id = c.asesor_id WHERE c.id = %s""", (t[2],))
            est = cur.fetchone() or (None, None)
        conn.commit()
    finally:
        release_connection(conn)
    return {"tema": {"id": t[0], "grupo_id": t[1], "conversacion_id": t[2], "grupo": t[6], "tipo": t[3], "tipo_nombre": TIPOS_TEMA.get(t[3], t[3]),
                     "titulo": t[4], "dni_paciente": t[5], "estado": ESTADOS.get(est[0], "abierto"),
                     "asesor": est[1] if est[0] == "asignada" else None},
            "mensajes": mensajes, "vistos": vistos}


# ---------------------------------------------------------------------------
# Crear tema / escribir (la parte de base; main.py avisa al asesor y difunde)
# ---------------------------------------------------------------------------
def _ficha(grupo: str, tipo: str, titulo: str, dni: str, autor: dict, miembros: list, reabierto: bool) -> str:
    otros = ", ".join(f"{n} ({_rol(t)})" for n, t in miembros if n != autor["nombre"])[:600]
    lineas = [f"{'🔄 TEMA REABIERTO · ' if reabierto else ''}⭐ LÍNEA PREFERENTE · Grupo {grupo}",
              f"{TIPOS_TEMA.get(tipo, tipo)}" + (f": {titulo}" if titulo else ""),
              f"🪪 Paciente: {dni or 'por confirmar'}",
              f"👤 {'Escribe' if reabierto else 'Abierto por'}: {autor['nombre']} ({autor['rol']})"
              + (f" · {autor['empresa']}" if autor.get("empresa") else ""),
              f"👥 También en el grupo: {otros or '—'}",
              "Todo lo que escribas aquí lo ve el grupo completo."]
    return "\n".join(lineas)


def _texto_para_asesor(autor: dict, texto: str) -> str:
    return f"{autor['nombre']} ({autor['rol']}):\n{texto}"


def _nueva_conversacion(cur, tema_id: int, grupo_id: int, grupo: str, tipo: str, titulo: str, dni: str,
                        autor: dict, reabierto: bool) -> int:
    usuario_id = _usuario_interno(cur, "lp_grupos", grupo_id)
    cur.execute("SELECT id FROM campanas WHERE codigo = %s", (linea_preferente.CAMPANA_CODIGO,))
    camp = cur.fetchone()
    if not camp:
        raise RuntimeError("Falta la campaña linea_preferente (migracion_linea_preferente.sql)")
    variables = {
        "NOMBRE_USUARIO": f"⭐ {grupo} · {TIPOS_TEMA.get(tipo, tipo).split(' ', 1)[-1]}",
        "LP_NOMBRE": autor["nombre"], "LP_EMPRESA": grupo, "LP_SOLICITUD": TIPOS_TEMA.get(tipo, tipo),
        "LP_TEMA_ID": tema_id, "LP_GRUPO_ID": grupo_id, "LINEA_PREFERENTE": "grupo",
    }
    ahora = _ahora()
    cur.execute("""INSERT INTO conversaciones (usuario_id, estado, campana_id, entrada_cola, iniciado_en,
                                               variables_sesion, aviso_inactividad_activo)
                   VALUES (%s, 'en_cola', %s, %s, %s, %s, FALSE) RETURNING id""",
                (usuario_id, camp[0], ahora, ahora, json.dumps(variables, ensure_ascii=False)))
    conv_id = cur.fetchone()[0]
    cur.execute("INSERT INTO lp_tema_conversaciones (tema_id, conversacion_id) VALUES (%s, %s)", (tema_id, conv_id))
    cur.execute("UPDATE lp_temas SET conversacion_id = %s, actualizado_en = NOW() WHERE id = %s", (conv_id, tema_id))
    cur.execute("""SELECT c.nombre, c.tipo FROM lp_grupo_miembros m JOIN linea_preferente_contactos c ON c.id = m.contacto_id
                   WHERE m.grupo_id = %s AND c.activo ORDER BY c.nombre""", (grupo_id,))
    ficha = _ficha(grupo, tipo, titulo, dni, autor, cur.fetchall(), reabierto)
    cur.execute("""INSERT INTO mensajes (conversacion_id, emisor_tipo, tipo_contenido, contenido, metadata, enviado_en)
                   VALUES (%s, 'bot', 'texto', %s, %s, %s)""",
                (conv_id, ficha, json.dumps({"lp_ficha": True}), ahora))
    _CACHE_CONV[conv_id] = (tema_id, grupo_id)
    return conv_id


def _insertar_mensaje_miembro(cur, conv_id: int, autor: dict, texto: str | None, ruta: str | None,
                              nombre_archivo: str | None) -> int:
    lp = {"contacto_id": autor["id"], "nombre": autor["nombre"], "rol": autor["rol"]}
    if ruta:
        lp["archivo_nombre"] = (nombre_archivo or "")[:150]
        cur.execute("""INSERT INTO mensajes (conversacion_id, emisor_tipo, tipo_contenido, contenido, metadata, enviado_en)
                       VALUES (%s, 'usuario', 'archivo', %s, %s, %s) RETURNING id""",
                    (conv_id, ruta, json.dumps({"lp": lp}, ensure_ascii=False), _ahora()))
    else:
        lp["texto"] = texto
        cur.execute("""INSERT INTO mensajes (conversacion_id, emisor_tipo, tipo_contenido, contenido, metadata, enviado_en)
                       VALUES (%s, 'usuario', 'texto', %s, %s, %s) RETURNING id""",
                    (conv_id, _texto_para_asesor(autor, texto), json.dumps({"lp": lp}, ensure_ascii=False), _ahora()))
    return cur.fetchone()[0]


def crear_tema(contacto: dict, grupo_id: int, tipo: str, titulo: str, dni: str, detalle: str) -> dict:
    tipo = tipo if tipo in TIPOS_TEMA else "consulta"
    titulo = re.sub(r"\s+", " ", str(titulo or "")).strip()[:160]
    dni = re.sub(r"[^0-9A-Za-z]", "", str(dni or ""))[:20]
    detalle = str(detalle or "").strip()[:MAX_TEXTO]
    if not detalle:
        detalle = TIPOS_TEMA[tipo] + (f" — {titulo}" if titulo else "")
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            if not _es_miembro(cur, contacto["id"], grupo_id):
                conn.rollback()
                return {"ok": False, "motivo": "Ya no perteneces a este grupo."}
            cur.execute("SELECT nombre FROM lp_grupos WHERE id = %s", (grupo_id,))
            grupo = cur.fetchone()[0]
            cur.execute("""INSERT INTO lp_temas (grupo_id, tipo, titulo, dni_paciente, creado_por_contacto)
                           VALUES (%s, %s, %s, %s, %s) RETURNING id""",
                        (grupo_id, tipo, titulo or None, dni or None, contacto["id"]))
            tema_id = cur.fetchone()[0]
            conv_id = _nueva_conversacion(cur, tema_id, grupo_id, grupo, tipo, titulo, dni, contacto, False)
            mensaje_id = _insertar_mensaje_miembro(cur, conv_id, contacto, detalle, None, None)
            cur.execute("""INSERT INTO lp_tema_participantes (tema_id, contacto_id) VALUES (%s, %s)
                           ON CONFLICT DO NOTHING""", (tema_id, contacto["id"]))
            cur.execute("""INSERT INTO lp_lecturas (contacto_id, tema_id, ultimo_mensaje_id, leido_en)
                           VALUES (%s, %s, %s, NOW()) ON CONFLICT (contacto_id, tema_id) DO UPDATE
                           SET ultimo_mensaje_id = EXCLUDED.ultimo_mensaje_id""", (contacto["id"], tema_id, mensaje_id))
        conn.commit()
    except Exception:  # noqa: BLE001
        conn.rollback()
        logger.exception("Línea Preferente: no se pudo crear el tema")
        return {"ok": False, "motivo": "No se pudo crear el tema. Inténtalo de nuevo."}
    finally:
        release_connection(conn)
    return {"ok": True, "tema_id": tema_id, "grupo_id": grupo_id, "conversacion_id": conv_id,
            "mensaje_id": mensaje_id, "texto_asesor": _texto_para_asesor(contacto, detalle), "nueva": True,
            "asesor_id": None}


def publicar_mensaje(contacto: dict, tema_id: int, texto: str | None = None, ruta: str | None = None,
                     nombre_archivo: str | None = None) -> dict:
    """Guarda el mensaje de un miembro en la conversación actual del tema. Si el tema estaba resuelto (o la
    conversación ya no está en cola ni asignada), lo reabre con una conversación nueva que entra a la cola."""
    texto = (str(texto or "").strip())[:MAX_TEXTO] or None
    if ruta and (".." in ruta or not ruta.startswith("webchat/")):
        return {"ok": False, "motivo": "Archivo inválido."}
    if not texto and not ruta:
        return {"ok": False, "motivo": "Mensaje vacío."}
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            t = _tema_y_grupo(cur, contacto["id"], tema_id)
            if not t:
                conn.rollback()
                return {"ok": False, "motivo": "Ya no tienes acceso a este tema."}
            _, grupo_id, conv_id, tipo, titulo, dni, grupo = t
            cur.execute("SELECT id FROM lp_temas WHERE id = %s FOR UPDATE", (tema_id,))
            cur.execute("SELECT estado, asesor_id FROM conversaciones WHERE id = %s", (conv_id,))
            est = cur.fetchone()
            nueva = not est or est[0] not in ("en_cola", "asignada")
            if nueva:
                conv_id = _nueva_conversacion(cur, tema_id, grupo_id, grupo, tipo, titulo, dni, contacto, True)
                estado, asesor_id = "en_cola", None
            else:
                estado, asesor_id = est
            mensaje_id = _insertar_mensaje_miembro(cur, conv_id, contacto, texto, ruta, nombre_archivo)
            cur.execute("""INSERT INTO lp_tema_participantes (tema_id, contacto_id) VALUES (%s, %s)
                           ON CONFLICT DO NOTHING""", (tema_id, contacto["id"]))
            cur.execute("""INSERT INTO lp_lecturas (contacto_id, tema_id, ultimo_mensaje_id, leido_en)
                           VALUES (%s, %s, %s, NOW()) ON CONFLICT (contacto_id, tema_id) DO UPDATE
                           SET ultimo_mensaje_id = GREATEST(lp_lecturas.ultimo_mensaje_id, EXCLUDED.ultimo_mensaje_id)""",
                        (contacto["id"], tema_id, mensaje_id))
            cur.execute("UPDATE lp_temas SET actualizado_en = NOW() WHERE id = %s", (tema_id,))
        conn.commit()
    except Exception:  # noqa: BLE001
        conn.rollback()
        logger.exception("Línea Preferente: no se pudo guardar el mensaje del tema %s", tema_id)
        return {"ok": False, "motivo": "No se pudo enviar. Inténtalo de nuevo."}
    finally:
        release_connection(conn)
    return {"ok": True, "tema_id": tema_id, "grupo_id": grupo_id, "conversacion_id": conv_id,
            "mensaje_id": mensaje_id, "nueva": nueva, "estado": estado, "asesor_id": asesor_id,
            "texto_asesor": _texto_para_asesor(contacto, texto) if texto else None, "ruta": ruta}


def registrar_cierre(conversacion_id: int) -> None:
    """Deja en el tema un aviso "✓ Tema resuelto" cuando el asesor (o un supervisor) cierra la conversación."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT COALESCE(a.nombre_display, a.nombre), c.cerrado_por FROM conversaciones c
                           LEFT JOIN asesores a ON a.id = c.asesor_id WHERE c.id = %s AND c.estado = 'cerrada'""",
                        (conversacion_id,))
            f = cur.fetchone()
            if f:
                quien = f" por {f[0]}" if f[0] and f[1] in ("asesor", None) else ""
                cur.execute("""INSERT INTO mensajes (conversacion_id, emisor_tipo, tipo_contenido, contenido, enviado_en)
                               VALUES (%s, 'sistema', 'texto', %s, %s)""",
                            (conversacion_id, f"✓ Tema resuelto{quien}. Si necesitas algo más, escribe aquí y se reabre.",
                             _ahora()))
        conn.commit()
    except Exception:  # noqa: BLE001
        conn.rollback()
        logger.warning("Línea Preferente: no se pudo registrar el cierre de %s", conversacion_id, exc_info=True)
    finally:
        release_connection(conn)


def archivo_permitido(contacto: dict, ruta: str) -> bool:
    """¿Ese archivo está en un tema de un grupo del contacto? (para firmarle la URL)."""
    if not ruta or ".." in ruta or not ruta.startswith("webchat/"):
        return False
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT 1 FROM mensajes m
                           JOIN lp_tema_conversaciones tc ON tc.conversacion_id = m.conversacion_id
                           JOIN lp_temas t ON t.id = tc.tema_id
                           JOIN lp_grupo_miembros g ON g.grupo_id = t.grupo_id AND g.contacto_id = %s
                           WHERE m.contenido = %s AND m.tipo_contenido <> 'texto' LIMIT 1""", (contacto["id"], ruta))
            ok = cur.fetchone() is not None
        conn.rollback()
        return ok
    finally:
        release_connection(conn)


def conversacion_de_miembro(contacto: dict, conversacion_id: int) -> bool:
    """¿La conversación es de un tema de un grupo del contacto? (para autorizar /upload)."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT 1 FROM lp_tema_conversaciones tc JOIN lp_temas t ON t.id = tc.tema_id
                           JOIN lp_grupo_miembros m ON m.grupo_id = t.grupo_id AND m.contacto_id = %s
                           JOIN lp_grupos g ON g.id = t.grupo_id AND g.activo
                           WHERE tc.conversacion_id = %s""", (contacto["id"], conversacion_id))
            ok = cur.fetchone() is not None
        conn.rollback()
        return ok
    finally:
        release_connection(conn)


def puede_subir_a(contacto: dict, tema_id: int) -> int | None:
    """Conversación actual del tema si el contacto es miembro (para validar /upload)."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            t = _tema_y_grupo(cur, contacto["id"], tema_id)
        conn.rollback()
        return t[2] if t else None
    finally:
        release_connection(conn)


def participantes_push(tema_id: int, excluir_contacto: int | None) -> list[tuple[int, int]]:
    """(contacto_id, usuario_id interno) de quienes participan en el tema (lo abrieron o escribieron) y tienen
    avisos push registrados (usuario interno creado)."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT c.id, c.usuario_id FROM lp_tema_participantes p
                           JOIN linea_preferente_contactos c ON c.id = p.contacto_id AND c.activo
                           WHERE p.tema_id = %s AND c.usuario_id IS NOT NULL AND c.id <> COALESCE(%s, -1)""",
                        (tema_id, excluir_contacto))
            ids = [(r[0], r[1]) for r in cur.fetchall()]
        conn.rollback()
        return ids
    finally:
        release_connection(conn)


# ---------------------------------------------------------------------------
# Grupos y miembros (Postventa desde la PWA; supervisores desde Sofi Desk)
# ---------------------------------------------------------------------------
def crear_grupo(nombre: str, descripcion: str = "", asesor_id: int | None = None,
                contacto_id: int | None = None) -> dict:
    nombre = re.sub(r"\s+", " ", str(nombre or "")).strip()[:120]
    if len(nombre) < 3:
        return {"ok": False, "motivo": "Escribe el nombre del grupo (por ejemplo, el del broker)."}
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM lp_grupos WHERE lower(nombre) = lower(%s) AND activo", (nombre,))
            if cur.fetchone():
                conn.rollback()
                return {"ok": False, "motivo": "Ya existe un grupo con ese nombre."}
            cur.execute("""INSERT INTO lp_grupos (nombre, descripcion, creado_por_asesor, creado_por_contacto)
                           VALUES (%s, %s, %s, %s) RETURNING id""",
                        (nombre, (descripcion or "").strip()[:500] or None, asesor_id, contacto_id))
            gid = cur.fetchone()[0]
            if contacto_id:
                cur.execute("""INSERT INTO lp_grupo_miembros (grupo_id, contacto_id, agregado_por_contacto)
                               VALUES (%s, %s, %s) ON CONFLICT DO NOTHING""", (gid, contacto_id, contacto_id))
        conn.commit()
        _MIEMBROS_CACHE.pop(gid, None)
        return {"ok": True, "id": gid, "nombre": nombre}
    finally:
        release_connection(conn)


def editar_grupo(grupo_id: int, nombre: str | None, activo: bool | None) -> dict:
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            if nombre is not None:
                nombre = re.sub(r"\s+", " ", str(nombre)).strip()[:120]
                if len(nombre) < 3:
                    conn.rollback()
                    return {"ok": False, "motivo": "Nombre muy corto."}
                cur.execute("UPDATE lp_grupos SET nombre = %s, actualizado_en = NOW() WHERE id = %s", (nombre, grupo_id))
            if activo is not None:
                cur.execute("UPDATE lp_grupos SET activo = %s, actualizado_en = NOW() WHERE id = %s", (activo, grupo_id))
            ok = cur.rowcount > 0
        conn.commit()
        _MIEMBROS_CACHE.pop(grupo_id, None)
        return {"ok": ok} if ok else {"ok": False, "motivo": "El grupo no existe."}
    finally:
        release_connection(conn)


def puede_administrar_grupo(contacto: dict, grupo_id: int) -> bool:
    if not es_postventa(contacto):
        return False
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            ok = _es_miembro(cur, contacto["id"], grupo_id)
        conn.rollback()
        return ok
    finally:
        release_connection(conn)


def agregar_miembro(grupo_id: int, datos: dict, asesor_id: int | None = None,
                    contacto_id: int | None = None) -> dict:
    """Agrega al grupo un contacto existente (contacto_existente_id) o uno nuevo por celular (lo crea o lo
    reactiva). Devuelve también si hay que mandarle la invitación por SMS."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT nombre FROM lp_grupos WHERE id = %s AND activo", (grupo_id,))
            g = cur.fetchone()
            if not g:
                conn.rollback()
                return {"ok": False, "motivo": "El grupo no existe o está desactivado."}
            existente = datos.get("contacto_existente_id")
            if existente:
                cur.execute("SELECT id, celular, nombre, activo FROM linea_preferente_contactos WHERE id = %s",
                            (int(existente),))
                c = cur.fetchone()
                if not c:
                    conn.rollback()
                    return {"ok": False, "motivo": "El contacto no existe."}
                if not c[3]:
                    cur.execute("UPDATE linea_preferente_contactos SET activo = TRUE WHERE id = %s", (c[0],))
                cid, cel, nombre = c[0], c[1], c[2]
            else:
                cel = linea_preferente.celular_9(datos.get("celular"))
                if not cel:
                    conn.rollback()
                    return {"ok": False, "motivo": "El celular debe tener 9 dígitos y empezar con 9."}
                cur.execute("SELECT id, nombre FROM linea_preferente_contactos WHERE celular = %s", (cel,))
                c = cur.fetchone()
                if c:
                    cid, nombre = c
                    cur.execute("UPDATE linea_preferente_contactos SET activo = TRUE WHERE id = %s", (cid,))
                else:
                    nombre = re.sub(r"\s+", " ", str(datos.get("nombre") or "")).strip()[:150]
                    tipo = datos.get("tipo") if datos.get("tipo") in linea_preferente.TIPOS else "broker"
                    if len(nombre) < 3:
                        conn.rollback()
                        return {"ok": False, "motivo": "Escribe el nombre de la persona."}
                    cur.execute("""INSERT INTO linea_preferente_contactos
                                     (celular, nombre, tipo, empresa, cargo, activo, creado_por, actualizado_por)
                                   VALUES (%s, %s, %s, %s, %s, TRUE, %s, %s) RETURNING id""",
                                (cel, nombre, tipo, (datos.get("empresa") or "").strip()[:150] or None,
                                 (datos.get("cargo") or "").strip()[:100] or None, asesor_id, asesor_id))
                    cid = cur.fetchone()[0]
            cur.execute("""INSERT INTO lp_grupo_miembros (grupo_id, contacto_id, agregado_por_asesor, agregado_por_contacto)
                           VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING""", (grupo_id, cid, asesor_id, contacto_id))
            nuevo_en_grupo = cur.rowcount > 0
        conn.commit()
        _MIEMBROS_CACHE.pop(grupo_id, None)
        return {"ok": True, "contacto_id": cid, "celular": cel, "nombre": nombre, "grupo": g[0],
                "nuevo_en_grupo": nuevo_en_grupo}
    except Exception:  # noqa: BLE001
        conn.rollback()
        logger.exception("Línea Preferente: no se pudo agregar el miembro")
        return {"ok": False, "motivo": "No se pudo agregar a la persona."}
    finally:
        release_connection(conn)


def quitar_miembro(grupo_id: int, contacto_id: int) -> bool:
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM lp_grupo_miembros WHERE grupo_id = %s AND contacto_id = %s", (grupo_id, contacto_id))
            ok = cur.rowcount > 0
        conn.commit()
        _MIEMBROS_CACHE.pop(grupo_id, None)
        return ok
    finally:
        release_connection(conn)


def listar_grupos_admin() -> list[dict]:
    """Para Sofi Desk: todos los grupos con sus miembros."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT g.id, g.nombre, COALESCE(g.descripcion, ''), g.activo, g.creado_en,
                                  (SELECT count(*) FROM lp_temas t WHERE t.grupo_id = g.id),
                                  (SELECT count(*) FROM lp_temas t JOIN conversaciones c ON c.id = t.conversacion_id
                                    WHERE t.grupo_id = g.id AND c.estado IN ('en_cola', 'asignada'))
                           FROM lp_grupos g ORDER BY g.activo DESC, g.nombre""")
            grupos = [{"id": i, "nombre": n, "descripcion": d, "activo": bool(a), "creado_en": _iso(cr),
                       "temas": int(nt or 0), "abiertos": int(na or 0), "miembros": []}
                      for i, n, d, a, cr, nt, na in cur.fetchall()]
            cur.execute("""SELECT m.grupo_id, c.id, c.nombre, c.tipo, c.celular, c.activo
                           FROM lp_grupo_miembros m JOIN linea_preferente_contactos c ON c.id = m.contacto_id
                           ORDER BY (c.tipo = 'postventa') DESC, c.nombre""")
            por_grupo = {}
            for gid, cid, n, t, cel, act in cur.fetchall():
                por_grupo.setdefault(gid, []).append({"id": cid, "nombre": n, "tipo": t, "rol": _rol(t),
                                                      "celular": cel, "activo": bool(act)})
        conn.rollback()
    finally:
        release_connection(conn)
    for g in grupos:
        g["miembros"] = por_grupo.get(g["id"], [])
    return grupos


# ---------------------------------------------------------------------------
# ¿Es una conversación de un tema? (lo pregunta manager.enviar_a_widget en cada evento: con caché)
# ---------------------------------------------------------------------------
_CACHE_CONV: dict[int, tuple | None] = {}


def en_cache(conversacion_id) -> tuple[bool, tuple | None]:
    """(¿está en caché?, valor) — para no tocar la base desde el hilo principal si ya se sabe."""
    if conversacion_id in _CACHE_CONV:
        return True, _CACHE_CONV[conversacion_id]
    return False, None


def tema_de_conversacion(conversacion_id) -> tuple | None:
    """(tema_id, grupo_id) o None. Una conversación nace siendo de un tema (o no) y no cambia: se cachea siempre."""
    if not isinstance(conversacion_id, int):
        return None
    if conversacion_id in _CACHE_CONV:
        return _CACHE_CONV[conversacion_id]
    try:
        conn = get_connection()
    except Exception:  # noqa: BLE001
        return None
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT tc.tema_id, t.grupo_id FROM lp_tema_conversaciones tc
                           JOIN lp_temas t ON t.id = tc.tema_id WHERE tc.conversacion_id = %s""", (conversacion_id,))
            f = cur.fetchone()
        conn.rollback()
    except Exception:  # noqa: BLE001  (p. ej. migración aún no ejecutada: se cachea como "no es tema")
        conn.rollback()
        f = None
    finally:
        release_connection(conn)
    if len(_CACHE_CONV) > 50000:
        _CACHE_CONV.clear()
    _CACHE_CONV[conversacion_id] = tuple(f) if f else None
    return _CACHE_CONV[conversacion_id]


# ---------------------------------------------------------------------------
# Tiempo real: WebSockets de la PWA (por contacto) en ESTA instancia
# ---------------------------------------------------------------------------
_MIEMBROS_CACHE: dict[int, tuple[float, set]] = {}


def miembros_de(grupo_id: int) -> set:
    ahora = time.monotonic()
    c = _MIEMBROS_CACHE.get(grupo_id)
    if c and ahora - c[0] < 20:
        return c[1]
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT contacto_id FROM lp_grupo_miembros WHERE grupo_id = %s", (grupo_id,))
            ids = {r[0] for r in cur.fetchall()}
        conn.rollback()
    finally:
        release_connection(conn)
    _MIEMBROS_CACHE[grupo_id] = (ahora, ids)
    return ids


class Hub:
    def __init__(self):
        self.conexiones: dict[int, set] = {}     # contacto_id -> {ws, ...}  (puede tener varios dispositivos)

    def registrar(self, contacto_id: int, ws):
        self.conexiones.setdefault(contacto_id, set()).add(ws)

    def quitar(self, contacto_id: int, ws):
        s = self.conexiones.get(contacto_id)
        if s:
            s.discard(ws)
            if not s:
                self.conexiones.pop(contacto_id, None)

    def conectado(self, contacto_id: int) -> bool:
        return bool(self.conexiones.get(contacto_id))

    async def a_contacto(self, contacto_id: int, evento: dict):
        for ws in list(self.conexiones.get(contacto_id, ())):
            try:
                await ws.send_json(evento)
            except Exception:  # noqa: BLE001
                self.quitar(contacto_id, ws)

    async def a_grupo_local(self, grupo_id: int, evento: dict, excluir: int | None = None):
        if not self.conexiones:
            return
        import asyncio
        ids = await asyncio.to_thread(miembros_de, grupo_id)
        for cid in ids:
            if cid != excluir and cid in self.conexiones:
                await self.a_contacto(cid, evento)


HUB = Hub()
