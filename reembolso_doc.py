"""
reembolso_doc.py — módulo «Documentación de reembolsos».

Para que el asesor vea TODO lo que el cliente subió (no solo el formato firmado) y para que los médicos auditores
revisen los reembolsos que lo requieren. Las tablas están en migracion_reembolso_doc.sql.

Quién ve qué:
  - Asesor / editor: los reembolsos que él envió o de conversaciones que él atiende, y cualquier reembolso firmado de
    un cliente que busque con el correo, celular o DNI exactos (igual que «Formatos firmados»).
  - Supervisor: todos.
  - Médico auditor (cuenta marcada con asesores.auditor_medico): los reembolsos que le enviaron a Auditoría Médica
    (más los suyos, si también envía). No ve la forma de pago completa.
Cada vez que alguien abre el detalle o un archivo queda registrado en reembolso_accesos (datos de salud, Ley 29733).
El pago se muestra enmascarado para todos: la cuenta completa sigue estando solo en el PDF firmado.
"""
import json
import logging
import re

from db import get_connection, release_connection
import reembolso_reglas as reglas
import siniestralidad as sini

logger = logging.getLogger(__name__)

# Monto (en soles) desde el cual el módulo SUGIERE auditoría médica. Es solo una sugerencia visible: el asesor decide.
UMBRAL_SUGERIR_PEN = 3000.0
MAX_LISTA = 100

ESTADOS = {
    "pendiente": "Pendiente de auditoría", "en_revision": "En revisión", "observado": "Observado (falta información)",
    "conforme": "Conforme", "no_conforme": "No conforme",
}
ESTADOS_DICTAMEN = ("observado", "conforme", "no_conforme")
_MIGRACION = {"ok": False, "motivo": "Falta ejecutar migracion_reembolso_doc.sql en la base de datos."}

_FROM = """FROM solicitudes_siniestralidad s
           LEFT JOIN reembolso_revision r ON r.solicitud_id = s.id
           LEFT JOIN conversaciones c ON c.id = s.conversacion_id
           LEFT JOIN usuarios_webchat u ON u.id = c.usuario_id
           LEFT JOIN asesores a ON a.id = s.asesor_id
           LEFT JOIN asesores au ON au.id = r.auditor_id"""
_BASE = "s.formato = 'REEMBOLSO' AND s.estado = 'firmado'"
_COLUMNAS = """s.id, s.nombre, s.n_documento, s.correo, s.firmado_en, s.datos, s.adjuntos, s.asesor_id,
               a.nombre_display, r.estado, r.auditor_id, au.nombre_display, s.conversacion_id,
               to_jsonb(s)->>'celular', u.telefono, s.ruta_pdf, s.ruta_dni_anverso, s.ruta_dni_reverso"""


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------
def _dict(v) -> dict:
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError:
            return {}
    return v if isinstance(v, dict) else {}


def _lista(v) -> list:
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError:
            return []
    return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []


def _falta_migracion(e: Exception) -> bool:
    t = str(e)
    return ("reembolso_revision" in t or "reembolso_historial" in t or "reembolso_accesos" in t) and "does not exist" in t


def _solo_digitos9(v) -> str:
    return re.sub(r"\D", "", str(v or ""))[-9:]


def _contexto(cur, asesor_id: int) -> dict | None:
    """Rol y marca de auditor de la cuenta (se lee de la base en cada llamada, como el resto de las consolas)."""
    try:
        cur.execute("SELECT rol, COALESCE(auditor_medico, FALSE) FROM asesores WHERE id = %s AND activo = TRUE",
                    (asesor_id,))
    except Exception as e:  # noqa: BLE001 — columna aún sin migrar: nadie es auditor
        if "auditor_medico" not in str(e):
            raise
        cur.connection.rollback()
        cur.execute("SELECT rol, FALSE FROM asesores WHERE id = %s AND activo = TRUE", (asesor_id,))
    f = cur.fetchone()
    if not f:
        return None
    return {"id": asesor_id, "rol": f[0], "auditor": bool(f[1]), "ve_todo": f[0] == "supervisor"}


def _cond_busqueda(tipo: str, valor: str) -> tuple[str, tuple]:
    if tipo == "correo":
        return "(lower(s.correo) = %s OR lower(s.datos->>'correo') = %s)", (valor, valor)
    if tipo == "documento":
        return "(s.n_documento = %s OR upper(s.datos->>'n_documento') = %s OR u.dni = %s)", (valor, valor, valor)
    return ("(to_jsonb(s)->>'celular' = %s OR right(regexp_replace(COALESCE(u.telefono, ''), '\\D', '', 'g'), 9) = %s)",
            (valor, valor))


def _visibilidad(ctx: dict) -> tuple[str, tuple]:
    """Qué reembolsos puede ver esta cuenta sin buscar por un dato exacto del cliente."""
    if ctx["ve_todo"]:
        return "TRUE", ()
    propio = "(s.asesor_id = %s OR c.asesor_id = %s)"
    if ctx["auditor"]:
        return f"(r.solicitud_id IS NOT NULL OR {propio})", (ctx["id"], ctx["id"])
    return propio, (ctx["id"], ctx["id"])


def _condicion_acceso(ctx: dict, q: str) -> tuple[str, tuple]:
    """Visibilidad propia, o (solo asesores/editores) que coincida con la búsqueda exacta que hizo."""
    cond, params = _visibilidad(ctx)
    if not ctx["auditor"] and not ctx["ve_todo"]:
        tipo, valor = sini.clasificar_busqueda(q)
        if tipo:
            extra, p2 = _cond_busqueda(tipo, valor)
            return f"({cond} OR {extra})", params + p2
    return cond, params


def motivos_sugeridos(datos: dict) -> list:
    """Por qué el módulo sugiere auditoría médica (solo orientativo)."""
    r = _dict(datos).get("reembolso") or {}
    res = _dict(datos).get("resumen_gastos") or {}
    tipos = r.get("tipos") or []
    motivos = []
    if "HOSPITALIZACION" in tipos:
        motivos.append("Hospitalización con cirugía" if (r.get("hospitalizacion") or {}).get("cirugia")
                       else "Hospitalización")
    if "DOBLE_SEGURO" in tipos:
        motivos.append("Doble seguro")
    pen = (res.get("totales") or {}).get("PEN")
    if isinstance(pen, (int, float)) and pen >= UMBRAL_SUGERIR_PEN:
        motivos.append(f"Monto alto (desde S/ {UMBRAL_SUGERIR_PEN:,.0f})")
    if any(c.get("cuadra") is False for c in (res.get("comprobantes") or []) if isinstance(c, dict)):
        motivos.append("Un comprobante no cuadra con el detalle de ítems")
    if len(_dict(datos).get("observaciones") or []) >= 3:
        motivos.append("Varias observaciones de la lectura automática")
    return motivos


def _tipos_titulos(datos: dict) -> list:
    return [reglas.TIPOS[t]["titulo"] for t in (_dict(datos).get("reembolso") or {}).get("tipos", []) if t in reglas.TIPOS]


def _fila_resumen(f) -> dict:
    (sid, nombre, ndoc, correo, firmado, datos, adjuntos, asesor_id, asesor_nombre, est_rev, auditor_id, auditor_nombre,
     conv, celular, telefono, ruta_pdf, dni_a, dni_r) = f
    d = _dict(datos)
    totales = (d.get("resumen_gastos") or {}).get("totales") or {}
    return {
        "id": sid, "nombre": d.get("nombre") or nombre or "", "n_documento": d.get("n_documento") or ndoc or "",
        "correo": d.get("correo") or correo or "", "firmado": sini._fecha_hora(firmado),
        "tipos": _tipos_titulos(d), "total": reglas.texto_totales(totales) if totales else "",
        "archivos": len(_lista(adjuntos)), "observaciones": len(d.get("observaciones") or []),
        "enviado_por": asesor_nombre or "", "conversacion_id": conv,
        "auditoria": est_rev or "", "auditoria_texto": ESTADOS.get(est_rev or "", "Sin auditoría"),
        "auditor": auditor_nombre or "", "sugerida": bool(motivos_sugeridos(d)) and not est_rev,
    }


def _registrar_acceso(cur, ctx: dict, sid: int, accion: str, archivo: str | None = None) -> None:
    cur.execute("INSERT INTO reembolso_accesos (solicitud_id, asesor_id, accion, archivo) VALUES (%s, %s, %s, %s)",
                (sid, ctx["id"], accion, archivo))


# ---------------------------------------------------------------------------
# Lista
# ---------------------------------------------------------------------------
def listar(asesor_id: int, estado: str = "", q: str = "", desde: str = "", hasta: str = "") -> dict:
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            ctx = _contexto(cur, asesor_id)
            if not ctx:
                conn.rollback()
                return {"ok": False, "motivo": "Cuenta inactiva."}
            q = (q or "").strip()
            tipo, valor = sini.clasificar_busqueda(q) if q else ("", "")
            cond, params = _condicion_acceso(ctx, q if tipo else "")
            filtros, p = [], []
            if q and tipo:
                extra, p2 = _cond_busqueda(tipo, valor)
                filtros.append(extra)
                p += list(p2)
            elif q:
                if len(q) < 3:
                    conn.rollback()
                    return {"ok": False, "motivo": "Escribe al menos 3 letras del nombre, o un DNI, correo o celular."}
                filtros.append("(s.nombre ILIKE %s OR s.datos->>'nombre' ILIKE %s)")
                p += [f"%{q}%", f"%{q}%"]
            if estado == "sin_auditoria":
                filtros.append("r.solicitud_id IS NULL")
            elif estado in ESTADOS:
                filtros.append("r.estado = %s")
                p.append(estado)
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", desde or ""):
                filtros.append("s.firmado_en >= %s::date")
                p.append(desde)
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", hasta or ""):
                filtros.append("s.firmado_en < (%s::date + 1)")
                p.append(hasta)
            donde = " AND ".join([_BASE, cond] + filtros)
            cur.execute(f"SELECT {_COLUMNAS} {_FROM} WHERE {donde} ORDER BY s.firmado_en DESC LIMIT {MAX_LISTA}",
                        tuple(params) + tuple(p))
            filas = cur.fetchall()
        conn.rollback()
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        if _falta_migracion(e):
            return dict(_MIGRACION)
        logger.exception("reembolso_doc: no se pudo listar")
        return {"ok": False, "motivo": "No se pudo cargar la lista. Intenta de nuevo."}
    finally:
        release_connection(conn)
    resultados = [_fila_resumen(f) for f in filas]
    return {"ok": True, "resultados": resultados, "tope": len(resultados) >= MAX_LISTA,
            "es_auditor": ctx["auditor"], "es_supervisor": ctx["ve_todo"], "estados": ESTADOS}


# ---------------------------------------------------------------------------
# Detalle
# ---------------------------------------------------------------------------
def _campos_lectura(doc: str, L) -> tuple[str, list]:
    """(estado de la lectura, [[etiqueta, valor], ...]) de lo que la IA leyó del archivo."""
    lectura = (reglas.DOCUMENTOS.get(doc) or {}).get("lectura")
    if not lectura:
        return "no_aplica", []
    if not isinstance(L, dict):
        return "pendiente", []
    if L.get("lectura") == "fallida":
        return "fallida", []
    campos = []
    if lectura == "comprobante":
        if not L.get("es_comprobante"):
            return "no_es", []
        num = "-".join(x for x in (str(L.get("serie") or ""), str(L.get("numero") or "")) if x)
        campos = [["Tipo", L.get("tipo")], ["N°", num], ["Fecha", L.get("fecha")], ["RUC emisor", L.get("ruc_emisor")],
                  ["Total", reglas.texto_monto(L.get("monto_total"), str(L.get("moneda") or "PEN"))
                   if L.get("monto_total") is not None else None]]
    else:
        campos = [["Paciente", L.get("paciente_nombre")], ["Fecha", L.get("fecha")], ["Diagnóstico", L.get("diagnostico")],
                  ["CMP", L.get("cmp")], ["CIE10", L.get("cie10")],
                  ["Firma y sello", None if L.get("tiene_firma_y_sello") is None
                   else ("Sí" if L.get("tiene_firma_y_sello") else "No se ve")]]
    return ("legible" if L.get("legible") is not False else "ilegible"), [[k, str(v)] for k, v in campos if v]


def _pago_enmascarado(datos: dict) -> dict:
    if datos.get("cuenta_registrada"):
        return {"texto": "Cuenta ya registrada en Sanitas"}
    p = _dict(datos.get("pago"))
    cuenta = re.sub(r"\D", "", str(p.get("n_cuenta") or ""))
    banco = p.get("banco_otro") if p.get("banco") == "OTRO" else p.get("banco")
    partes = [str(p.get("forma") or "").title(), str(banco or "").title(), str(p.get("tipo_cuenta") or "").title(),
              f"cuenta ****{cuenta[-4:]}" if cuenta else ""]
    return {"texto": " · ".join(x for x in partes if x)}


def _persona(p: dict) -> dict:
    p = _dict(p)
    nombre = " ".join(x for x in (p.get("nombres"), p.get("paterno"), p.get("materno")) if x)
    return {"nombre": nombre, "documento": f"{p.get('tipo_documento') or ''} {p.get('n_documento') or ''}".strip(),
            "edad": p.get("edad") or "", "sexo": p.get("sexo") or "", "parentesco": p.get("parentesco") or ""}


def detalle(asesor_id: int, sid, q: str = "") -> dict:
    try:
        sid = int(sid)
    except (TypeError, ValueError):
        return {"ok": False, "status": 404, "motivo": "No existe ese reembolso."}
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            ctx = _contexto(cur, asesor_id)
            if not ctx:
                conn.rollback()
                return {"ok": False, "status": 403, "motivo": "Cuenta inactiva."}
            cond, params = _condicion_acceso(ctx, q)
            cur.execute(f"SELECT {_COLUMNAS}, r.motivo_envio, r.dictamen, r.enviado_en, r.actualizado_en {_FROM} "
                        f"WHERE {_BASE} AND s.id = %s AND {cond}", (sid,) + tuple(params))
            f = cur.fetchone()
            if not f:
                conn.rollback()
                return {"ok": False, "status": 404, "motivo": "No existe ese reembolso o no tienes acceso a él."}
            _registrar_acceso(cur, ctx, sid, "detalle")
            cur.execute("""SELECT h.accion, h.estado, h.comentario, h.en, x.nombre_display
                           FROM reembolso_historial h LEFT JOIN asesores x ON x.id = h.asesor_id
                           WHERE h.solicitud_id = %s ORDER BY h.en""", (sid,))
            historial = cur.fetchall()
        conn.commit()
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        if _falta_migracion(e):
            return dict(_MIGRACION)
        logger.exception("reembolso_doc: no se pudo cargar el detalle %s", sid)
        return {"ok": False, "status": 500, "motivo": "No se pudo cargar el reembolso. Intenta de nuevo."}
    finally:
        release_connection(conn)

    base = _fila_resumen(f[:18])
    motivo_envio, dictamen, enviado_en, actualizado_en = f[18:]
    datos = _dict(f[5])
    adjuntos = _lista(f[6])
    lecturas = sini._cargar_lecturas(sid, [a.get("id") for a in adjuntos if a.get("id")])
    decl = _dict(datos.get("reembolso"))

    por_doc: dict = {}
    for a in adjuntos:
        por_doc.setdefault(reglas.doc_de(a), []).append(a)

    def archivo(a: dict) -> dict:
        doc = reglas.doc_de(a)
        estado_lectura, campos = _campos_lectura(doc, lecturas.get(a.get("id")))
        return {"id": a.get("id"), "nombre": a.get("nombre") or "archivo", "pdf": a.get("tipo") == "application/pdf",
                "lectura": estado_lectura, "campos": campos}

    documentos = []
    try:
        requeridos = reglas.documentos_requeridos(decl) if decl else []
    except Exception:  # noqa: BLE001
        requeridos = []
    for d in requeridos:
        documentos.append({"clave": d["clave"], "etiqueta": d["etiqueta"], "obligatorio": d["obligatorio"],
                           "archivos": [archivo(a) for a in por_doc.pop(d["clave"], [])]})
    for clave, lista in por_doc.items():
        documentos.append({"clave": clave, "etiqueta": (reglas.DOCUMENTOS.get(clave) or {}).get("etiqueta") or clave,
                           "obligatorio": False, "archivos": [archivo(a) for a in lista]})

    es_aud = ctx["auditor"]
    rev = base["auditoria"]
    puede_ver_enviar = not es_aud or ctx["ve_todo"]
    permisos = {
        "enviar": puede_ver_enviar and rev in ("", "observado"),
        "tomar": es_aud and rev == "pendiente",
        "dictaminar": es_aud and rev in ("pendiente", "en_revision") and f[10] in (None, asesor_id),
        "liberar": es_aud and rev == "en_revision" and f[10] == asesor_id,
    }
    return {
        "ok": True, "resumen": base, "permisos": permisos, "estados": ESTADOS,
        "titular": _persona(datos.get("titular")), "paciente": _persona(datos.get("paciente")),
        "paciente_es_titular": bool(datos.get("paciente_es_titular")), "pago": _pago_enmascarado(datos),
        "declaracion": {"tipos": _tipos_titulos(datos), "fecha_atencion": decl.get("fecha_atencion") or "",
                        "hospitalizacion": decl.get("hospitalizacion") or None,
                        "odontologico": [reglas.TRATAMIENTOS_ODONTO[x]["titulo"] for x in
                                         (decl.get("odontologico") or {}).get("tratamientos", [])
                                         if x in reglas.TRATAMIENTOS_ODONTO]},
        "documentos": documentos,
        "base": {"pdf": bool(f[15]), "dni_anverso": bool(f[16]), "dni_reverso": bool(f[17])},
        "gastos": datos.get("resumen_gastos") or None, "observaciones": datos.get("observaciones") or [],
        "sugerencia": motivos_sugeridos(datos),
        "revision": {"estado": rev, "texto": base["auditoria_texto"], "auditor": base["auditor"],
                     "motivo_envio": motivo_envio or "", "dictamen": dictamen or "",
                     "enviado": sini._fecha_hora(enviado_en) if enviado_en else "",
                     "actualizado": sini._fecha_hora(actualizado_en) if actualizado_en else ""},
        "historial": [{"accion": h[0], "estado": ESTADOS.get(h[1] or "", ""), "comentario": h[2] or "",
                       "en": sini._fecha_hora(h[3]), "quien": h[4] or ""} for h in historial],
    }


# ---------------------------------------------------------------------------
# Archivos
# ---------------------------------------------------------------------------
def ruta_archivo(asesor_id: int, sid, archivo: str, q: str = "") -> dict:
    """Autoriza y registra la apertura de un archivo; devuelve su ruta en el bucket (main.py firma la URL)."""
    try:
        sid = int(sid)
    except (TypeError, ValueError):
        return {"ok": False, "status": 404, "motivo": "No existe ese archivo."}
    archivo = str(archivo or "")
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            ctx = _contexto(cur, asesor_id)
            if not ctx:
                conn.rollback()
                return {"ok": False, "status": 403, "motivo": "Cuenta inactiva."}
            cond, params = _condicion_acceso(ctx, q)
            cur.execute(f"SELECT {_COLUMNAS} {_FROM} WHERE {_BASE} AND s.id = %s AND {cond}", (sid,) + tuple(params))
            f = cur.fetchone()
            if not f:
                conn.rollback()
                return {"ok": False, "status": 404, "motivo": "No existe ese archivo o no tienes acceso."}
            ruta = {"pdf": f[15], "dni_anverso": f[16], "dni_reverso": f[17]}.get(archivo)
            nombre = {"pdf": "reembolso_firmado.pdf", "dni_anverso": "documento_anverso",
                      "dni_reverso": "documento_reverso"}.get(archivo, "")
            if archivo not in ("pdf", "dni_anverso", "dni_reverso"):
                for a in _lista(f[6]):
                    if a.get("id") == archivo:
                        ruta, nombre = a.get("ruta"), a.get("nombre") or "archivo"
            if not ruta or ".." in ruta or not ruta.startswith("webchat/"):
                conn.rollback()
                return {"ok": False, "status": 404, "motivo": "No existe ese archivo."}
            _registrar_acceso(cur, ctx, sid, "archivo", archivo[:40])
        conn.commit()
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        if _falta_migracion(e):
            return dict(_MIGRACION, status=500)
        logger.exception("reembolso_doc: no se pudo abrir el archivo")
        return {"ok": False, "status": 500, "motivo": "No se pudo abrir el archivo."}
    finally:
        release_connection(conn)
    return {"ok": True, "ruta": ruta, "nombre": nombre}


# ---------------------------------------------------------------------------
# Auditoría médica
# ---------------------------------------------------------------------------
def _texto(v, maximo=1000) -> str:
    return re.sub(r"[ \t]+", " ", str(v or "")).strip()[:maximo]


def accion(asesor_id: int, sid, datos: dict) -> dict:
    """enviar (asesor/supervisor) | tomar | liberar | dictamen (médico auditor)."""
    try:
        sid = int(sid)
    except (TypeError, ValueError):
        return {"ok": False, "status": 404, "motivo": "No existe ese reembolso."}
    datos = datos if isinstance(datos, dict) else {}
    cual = str(datos.get("accion") or "")
    comentario = _texto(datos.get("comentario"))
    q = str(datos.get("q") or "")
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            ctx = _contexto(cur, asesor_id)
            if not ctx:
                conn.rollback()
                return {"ok": False, "status": 403, "motivo": "Cuenta inactiva."}
            cond, params = _condicion_acceso(ctx, q)
            cur.execute(f"SELECT s.id {_FROM} WHERE {_BASE} AND s.id = %s AND {cond}", (sid,) + tuple(params))
            if not cur.fetchone():
                conn.rollback()
                return {"ok": False, "status": 404, "motivo": "No existe ese reembolso o no tienes acceso a él."}
            cur.execute("SELECT estado, auditor_id FROM reembolso_revision WHERE solicitud_id = %s FOR UPDATE", (sid,))
            rev = cur.fetchone()
            estado, auditor_id = (rev if rev else (None, None))

            def error(motivo, status=409):
                conn.rollback()
                return {"ok": False, "status": status, "motivo": motivo}

            if cual == "enviar":
                if ctx["auditor"] and not ctx["ve_todo"]:
                    return error("Los médicos auditores no envían reembolsos a auditoría.", 403)
                if len(comentario) < 5:
                    return error("Cuenta brevemente por qué debe auditarlo un médico (mínimo 5 letras).", 400)
                if estado not in (None, "observado"):
                    return error(f"Este reembolso ya está en auditoría médica ({ESTADOS.get(estado, estado)}).")
                cur.execute("""INSERT INTO reembolso_revision (solicitud_id, estado, motivo_envio, enviado_por)
                               VALUES (%s, 'pendiente', %s, %s)
                               ON CONFLICT (solicitud_id) DO UPDATE SET estado = 'pendiente', motivo_envio = EXCLUDED.motivo_envio,
                                 enviado_por = EXCLUDED.enviado_por, enviado_en = now(), auditor_id = NULL,
                                 actualizado_en = now()""", (sid, comentario, asesor_id))
                nuevo = "pendiente"
            else:
                if not ctx["auditor"]:
                    return error("Solo un médico auditor puede hacer esto.", 403)
                if estado is None:
                    return error("Este reembolso no fue enviado a auditoría médica.")
                if cual == "tomar":
                    if estado != "pendiente":
                        return error("Este reembolso ya no está pendiente.")
                    cur.execute("UPDATE reembolso_revision SET estado = 'en_revision', auditor_id = %s, "
                                "actualizado_en = now() WHERE solicitud_id = %s", (asesor_id, sid))
                    nuevo = "en_revision"
                elif cual == "liberar":
                    if estado != "en_revision" or auditor_id != asesor_id:
                        return error("Solo puedes liberar un reembolso que tienes en revisión.")
                    cur.execute("UPDATE reembolso_revision SET estado = 'pendiente', auditor_id = NULL, "
                                "actualizado_en = now() WHERE solicitud_id = %s", (sid,))
                    nuevo = "pendiente"
                elif cual == "dictamen":
                    resultado = str(datos.get("estado") or "")
                    if resultado not in ESTADOS_DICTAMEN:
                        return error("Elige el resultado de la auditoría.", 400)
                    if estado not in ("pendiente", "en_revision") or auditor_id not in (None, asesor_id):
                        return error("Este reembolso ya no está disponible para dictamen.")
                    if resultado != "conforme" and len(comentario) < 10:
                        return error("Explica el motivo (mínimo 10 letras): lo verá el asesor.", 400)
                    cur.execute("UPDATE reembolso_revision SET estado = %s, auditor_id = %s, dictamen = %s, "
                                "actualizado_en = now() WHERE solicitud_id = %s", (resultado, asesor_id, comentario, sid))
                    nuevo = resultado
                else:
                    return error("Acción inválida.", 400)
            cur.execute("INSERT INTO reembolso_historial (solicitud_id, asesor_id, accion, estado, comentario) "
                        "VALUES (%s, %s, %s, %s, %s)", (sid, asesor_id, cual, nuevo, comentario or None))
        conn.commit()
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        if _falta_migracion(e):
            return dict(_MIGRACION, status=500)
        logger.exception("reembolso_doc: no se pudo registrar la acción %s", cual)
        return {"ok": False, "status": 500, "motivo": "No se pudo guardar. Intenta de nuevo."}
    finally:
        release_connection(conn)
    logger.info("reembolso_doc: solicitud %s -> %s (por la cuenta %s, acción %s)", sid, nuevo, asesor_id, cual)
    return {"ok": True, "estado": nuevo}


# ---------------------------------------------------------------------------
# Médicos auditores (lo administra el supervisor)
# ---------------------------------------------------------------------------
def listar_auditores() -> dict:
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT a.id, a.usuario, COALESCE(NULLIF(a.nombre_display, ''), a.nombre), a.auditor_medico,
                                  (SELECT count(*) FROM asesor_campanas ac WHERE ac.asesor_id = a.id)
                           FROM asesores a WHERE a.rol = 'asesor' AND a.activo = TRUE
                           ORDER BY a.auditor_medico DESC, 3""")
            filas = cur.fetchall()
        conn.rollback()
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        if "auditor_medico" in str(e):
            return dict(_MIGRACION)
        logger.exception("reembolso_doc: no se pudo listar a los auditores")
        return {"ok": False, "motivo": "No se pudo cargar la lista."}
    finally:
        release_connection(conn)
    return {"ok": True, "cuentas": [{"id": i, "usuario": u, "nombre": n, "auditor": bool(a), "campanas": c}
                                    for i, u, n, a, c in filas]}


def marcar_auditor(asesor_id, activo) -> dict:
    try:
        asesor_id = int(asesor_id)
    except (TypeError, ValueError):
        return {"ok": False, "motivo": "Cuenta inválida."}
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE asesores SET auditor_medico = %s WHERE id = %s AND rol = 'asesor' AND activo = TRUE",
                        (bool(activo), asesor_id))
            n = cur.rowcount
        conn.commit()
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        if "auditor_medico" in str(e):
            return dict(_MIGRACION)
        logger.exception("reembolso_doc: no se pudo marcar al auditor")
        return {"ok": False, "motivo": "No se pudo guardar."}
    finally:
        release_connection(conn)
    if not n:
        return {"ok": False, "motivo": "Esa cuenta no existe o no es de asesor."}
    logger.info("reembolso_doc: cuenta %s %s como médico auditor", asesor_id, "marcada" if activo else "desmarcada")
    return {"ok": True}
