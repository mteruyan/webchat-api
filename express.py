"""
express.py — Campaña Medicamentos Express (recetas sencillas atendidas por Call Center).

procesar-receta devuelve, dentro de la respuesta que el bot guarda en variables_sesion, un bloque
"clasificacion" (motor de reglas). Si la receta es sencilla, el bot la deriva a la campaña
medicamentos_express. Aquí vive lo que necesita la consola del asesor:

- obtener_panel(): clasificación de la receta de una conversación + verificaciones manuales hechas.
- registrar_verificacion(): la asesora marca SITEDS / tipo de plan (revisados en Splora) como CUMPLE o NO_CUMPLE.
- registrar_devolucion(): deja constancia cuando la asesora devuelve el caso a Entrega de medicamentos.

Las verificaciones se guardan en la base webchat (tabla receta_verificaciones_manuales).
Configuración (configuracion_global):
- express_campana_codigo:       código de la campaña Express (por defecto medicamentos_express)
- express_campana_devolucion:   código de la campaña a la que se devuelven los casos (Entrega de medicamentos)
- express_mensaje_devolucion:   texto que ve el cliente cuando su caso pasa a Entrega de medicamentos
"""

import json
import logging

from db import get_connection, release_connection
import supervisor

logger = logging.getLogger(__name__)

CAMPANA_EXPRESS_DEFECTO = "medicamentos_express"
MENSAJE_DEVOLUCION_DEFECTO = (
    "Para atender tu receta te derivamos con un asesor especialista de Entrega de medicamentos. "
    "Conservas tu lugar en la fila 🙌"
)
RESULTADOS_VALIDOS = ("CUMPLE", "NO_CUMPLE")


def campana_express() -> str:
    return (supervisor.obtener_configuracion("express_campana_codigo") or CAMPANA_EXPRESS_DEFECTO).strip()


def campana_devolucion() -> str:
    return (supervisor.obtener_configuracion("express_campana_devolucion") or "").strip()


def mensaje_devolucion() -> str:
    return (supervisor.obtener_configuracion("express_mensaje_devolucion") or MENSAJE_DEVOLUCION_DEFECTO).strip()


def _como_dict(valor):
    if isinstance(valor, dict):
        return valor
    if isinstance(valor, str):
        try:
            v = json.loads(valor)
            return v if isinstance(v, dict) else {}
        except ValueError:
            return {}
    return {}


def clasificacion_de_variables(variables) -> tuple:
    """(clasificacion, receta_id) de la última receta procesada en la conversación, o (None, None).
    Busca en variables_sesion la respuesta de procesar_receta (la que trae response.clasificacion), sin
    depender del nombre de la variable configurada en el nodo del bot."""
    mejor, receta_id = None, None
    for valor in _como_dict(variables).values():
        if not isinstance(valor, dict):
            continue
        respuesta = valor.get("response")
        if not isinstance(respuesta, dict):
            continue
        clasif = respuesta.get("clasificacion")
        if not isinstance(clasif, dict):
            continue
        if mejor is None or str(clasif.get("evaluado_en") or "") > str(mejor.get("evaluado_en") or ""):
            mejor, receta_id = clasif, respuesta.get("receta_id")
    return mejor, receta_id


def _leer_conversacion(cur, conversacion_id: int):
    cur.execute(
        """SELECT c.variables_sesion, c.asesor_id, c.estado, ca.codigo
           FROM conversaciones c LEFT JOIN campanas ca ON ca.id = c.campana_id
           WHERE c.id = %s""",
        (conversacion_id,),
    )
    return cur.fetchone()


def obtener_panel(conversacion_id, asesor_id: int) -> dict:
    """Payload del evento 'clasificacion_receta' para la consola del asesor."""
    try:
        conversacion_id = int(conversacion_id)
    except (TypeError, ValueError):
        return {"conversacion_id": conversacion_id, "clasificacion": None}
    codigo_express = campana_express()
    codigo_devolucion = campana_devolucion()
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            fila = _leer_conversacion(cur, conversacion_id)
            if fila is None:
                conn.rollback()
                return {"conversacion_id": conversacion_id, "clasificacion": None}
            variables, asesor_conv, estado, codigo_campana = fila
            clasif, receta_id = clasificacion_de_variables(variables)
            verificaciones = {}
            if clasif and clasif.get("evaluacion_id"):
                cur.execute(
                    """SELECT codigo, resultado, observacion FROM receta_verificaciones_manuales
                       WHERE conversacion_id = %s AND evaluacion_id = %s""",
                    (conversacion_id, str(clasif["evaluacion_id"])),
                )
                verificaciones = {c: {"resultado": r, "observacion": o or ""} for c, r, o in cur.fetchall()}
            nombre_devolucion = None
            if codigo_devolucion:
                cur.execute("SELECT nombre FROM campanas WHERE codigo = %s", (codigo_devolucion,))
                r = cur.fetchone()
                nombre_devolucion = r[0] if r else None
        conn.rollback()
    finally:
        release_connection(conn)

    es_express = bool(codigo_campana) and codigo_campana == codigo_express
    return {
        "conversacion_id": conversacion_id,
        "receta_id": receta_id,
        "clasificacion": clasif,
        "es_express": es_express,
        "puede_editar": es_express and estado == "asignada" and asesor_conv == asesor_id,
        "verificaciones": verificaciones,
        "campana_devolucion": nombre_devolucion,
        "devolucion_configurada": bool(nombre_devolucion),
    }


def registrar_verificacion(conversacion_id, asesor_id: int, codigo: str, resultado: str,
                           observacion: str = "") -> dict:
    """Guarda (o corrige) el resultado de una verificación manual. Solo la asesora a cargo, en Express."""
    try:
        conversacion_id = int(conversacion_id)
    except (TypeError, ValueError):
        return {"ok": False, "motivo": "Falta la conversación."}
    codigo = str(codigo or "").strip().upper()
    resultado = str(resultado or "").strip().upper()
    observacion = str(observacion or "").strip()[:500]
    if resultado not in RESULTADOS_VALIDOS:
        return {"ok": False, "motivo": "Resultado inválido."}

    codigo_express = campana_express()
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            fila = _leer_conversacion(cur, conversacion_id)
            if fila is None:
                conn.rollback()
                return {"ok": False, "motivo": "La conversación no existe."}
            variables, asesor_conv, estado, codigo_campana = fila
            if codigo_campana != codigo_express:
                conn.rollback()
                return {"ok": False, "motivo": "La conversación no está en Medicamentos Express."}
            if estado != "asignada" or asesor_conv != asesor_id:
                conn.rollback()
                return {"ok": False, "motivo": "Esta conversación ya no está a tu cargo."}
            clasif, receta_id = clasificacion_de_variables(variables)
            if not clasif or not clasif.get("evaluacion_id"):
                conn.rollback()
                return {"ok": False, "motivo": "La conversación no tiene una receta clasificada."}
            codigos = {str(v.get("codigo")) for v in clasif.get("verificaciones_manuales") or []}
            if codigo not in codigos:
                conn.rollback()
                return {"ok": False, "motivo": f"{codigo} no es una verificación pendiente de esta receta."}
            cur.execute(
                """INSERT INTO receta_verificaciones_manuales
                       (conversacion_id, receta_id, evaluacion_id, codigo, resultado, observacion, asesor_id)
                   VALUES (%s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (conversacion_id, evaluacion_id, codigo) DO UPDATE
                   SET resultado = EXCLUDED.resultado, observacion = EXCLUDED.observacion,
                       asesor_id = EXCLUDED.asesor_id, actualizado_en = now()""",
                (conversacion_id, receta_id, str(clasif["evaluacion_id"]), codigo, resultado,
                 observacion or None, asesor_id),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        release_connection(conn)
    return {"ok": True}


def registrar_devolucion(conversacion_id, asesor_id: int, campana_codigo_destino: str, motivo: str) -> None:
    """Constancia de la devolución (para medir cuántos casos de Express no eran sencillos y por qué).
    Se llama ANTES de mover la conversación, mientras la clasificación sigue a mano. Un fallo solo se registra."""
    try:
        conversacion_id = int(conversacion_id)
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                fila = _leer_conversacion(cur, conversacion_id)
                clasif, receta_id = clasificacion_de_variables(fila[0] if fila else None)
                cur.execute(
                    """INSERT INTO express_devoluciones
                           (conversacion_id, receta_id, evaluacion_id, asesor_id, campana_destino, motivo)
                       VALUES (%s, %s, %s, %s, %s, %s)""",
                    (conversacion_id, receta_id, str((clasif or {}).get("evaluacion_id") or "") or None,
                     asesor_id, campana_codigo_destino, (motivo or "")[:500] or None),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            release_connection(conn)
    except Exception:
        logger.exception("No se pudo registrar la devolución de Express (conversación %s)", conversacion_id)


def motivo_desde_verificaciones(conversacion_id, asesor_id: int, observacion: str = "") -> str:
    """Arma el motivo de la devolución con las verificaciones que no cumplen + la observación de la asesora."""
    panel = obtener_panel(conversacion_id, asesor_id)
    fallidas = [c for c, v in (panel.get("verificaciones") or {}).items() if v.get("resultado") == "NO_CUMPLE"]
    partes = []
    if fallidas:
        partes.append("No cumple: " + ", ".join(fallidas))
    if observacion:
        partes.append(str(observacion).strip()[:300])
    return " · ".join(partes)
