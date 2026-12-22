"""
respaldo.py — Campaña de respaldo (ej. Medicamentos Express -> Entrega de medicamentos).

Una campaña puede tener una campaña de respaldo (campanas.campana_respaldo_id). La conversación va al respaldo
en vez de a su campaña cuando:
  - la campaña está fuera de horario (incluye feriados), o
  - no hay ninguna asesora de la campaña disponible: activa, conectada y SIN pausa.
Una asesora disponible con el cupo lleno SÍ cuenta: el cliente espera en la cola de su campaña.

Se usa en dos momentos:
  1) Al derivar (bot_engine, nodo derivar_asesor): elige la campaña final antes de dejar la conversación en cola.
  2) Cada 30 s (asignacion.reintentar_cola): si una campaña con respaldo se quedó sin asesoras disponibles o cerró,
     sus conversaciones EN COLA pasan al respaldo conservando su entrada_cola (no pierden su lugar).

Solo se sigue un salto de respaldo (sin cadenas): si el respaldo también está cerrado, aplica su propio
mensaje de fuera de horario como cualquier derivación.
"""

import logging

from api_handlers import validar_horario_consultas

logger = logging.getLogger(__name__)


def _codigo_y_respaldo(cur, campana_id):
    cur.execute("SELECT codigo, campana_respaldo_id FROM campanas WHERE id = %s", (campana_id,))
    return cur.fetchone()


def _fuera_de_horario(codigo: str) -> bool:
    """True si la campaña está cerrada ahora. Ante un error de validación, False (no se desvía por la duda)."""
    try:
        r = validar_horario_consultas({"campana_codigo": codigo}, {}) or {}
        return r.get("status") == 200 and bool((r.get("response") or {}).get("outOfTime"))
    except Exception:  # noqa: BLE001
        logger.exception("Respaldo: no se pudo validar el horario de la campaña %s", codigo)
        return False


def hay_asesora_disponible(cur, campana_id: int) -> bool:
    """Alguna asesora de la campaña activa, conectada y sin pausa (el cupo no importa)."""
    cur.execute(
        """SELECT EXISTS (
               SELECT 1 FROM asesor_campanas ac
               JOIN asesores a ON a.id = ac.asesor_id AND a.activo AND NOT a.en_pausa
               JOIN asesor_sesiones s ON s.asesor_id = a.id AND s.desconectado_en IS NULL
               WHERE ac.campana_id = %s)""",
        (campana_id,),
    )
    return bool(cur.fetchone()[0])


def motivo_para_respaldo(cur, campana_id):
    """(campana_respaldo_id, motivo) si corresponde desviar a la campaña de respaldo; (None, None) si no.
    motivo: 'fuera_de_horario' o 'sin_asesoras'."""
    if not campana_id:
        return None, None
    fila = _codigo_y_respaldo(cur, campana_id)
    if not fila or not fila[1] or fila[1] == campana_id:
        return None, None
    codigo, respaldo_id = fila
    if _fuera_de_horario(codigo):
        return respaldo_id, "fuera_de_horario"
    if not hay_asesora_disponible(cur, campana_id):
        return respaldo_id, "sin_asesoras"
    return None, None


def campanas_con_respaldo(cur) -> list:
    """[(campana_id, codigo, respaldo_id)] de las campañas activas que tienen respaldo configurado."""
    cur.execute(
        """SELECT id, codigo, campana_respaldo_id FROM campanas
           WHERE activo = TRUE AND campana_respaldo_id IS NOT NULL AND campana_respaldo_id <> id""")
    return cur.fetchall()


def mover_cola_a_respaldo(cur, campana_id: int, respaldo_id: int) -> list:
    """Pasa al respaldo las conversaciones EN COLA de la campaña (conservan entrada_cola). Devuelve sus ids."""
    cur.execute(
        """UPDATE conversaciones SET campana_id = %s
           WHERE estado = 'en_cola' AND campana_id = %s
           RETURNING id""",
        (respaldo_id, campana_id),
    )
    return [r[0] for r in cur.fetchall()]
