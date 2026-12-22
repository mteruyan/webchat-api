"""
bot_engine.py — Motor de recorrido del árbol de bot_menus para webchat-api.

Convenciones (iguales a sofi-apis / procesar-receta):
- psycopg2 con placeholders %s
- get_connection() ya existente en tu proyecto (aquí solo se referencia)
- LIMA_TZ para timestamps

Flujo de uso desde el handler de WebSocket:

    # Cuando el usuario abre el widget:
    mensajes = iniciar_conversacion(conversacion_id, nodo_inicial="consultas_pide_pregunta")

    # Cuando el usuario escribe texto libre:
    mensajes = recibir_entrada_usuario(conversacion_id, texto="tengo una consulta sobre...")

    # Cuando el usuario hace click en un botón de menú:
    mensajes = recibir_entrada_usuario(conversacion_id, opcion_id="69052a09bb692909a75b7bb8")

`mensajes` es una lista de eventos listos para mandar por WebSocket al widget,
p.ej. [{"type": "mensaje_bot", "payload": {...}}, {"type": "en_cola", "payload": {}}]
"""

import os
import re
import unicodedata
import json
import logging
from datetime import datetime, timezone, timedelta

from db import get_connection, release_connection
import supervisor
import archivos_cliente
import planes
import cartas_tarifas
import linea_preferente
import respaldo
from api_handlers import (
    validar_horario_consultas, consulta_doi, listar_distritos, update_doi_distrito,
    seleccionar_direccion, registrar_direccion, crear_doi_nuevo, procesar_receta, trae_escoge,
    consulta_ruc, buscar_actividad_sctr, graba_bd_leads_sctr, lead_pases,
    crear_solicitud_mad, estado_solicitud_mad, validar_programada_mad, resumen_programada_mad,
    resumen_ubicacion_mad, validar_distrito_mad,
    api_sctr_nuevo, api_sctr_continuidad, api_eps_nuevo,
    detalle_planilla_sctr, generar_excel_sctr, borrar_trabajador_sctr,
    enviar_sms_otp, validar_sms_otp, acciones_otp,
    consulta_doi_potestativo, consulta_doi_potestativo_carta,
    consulta_carta_rechazada, update_cg_rechazados, alta_usuario_programa,
    afiliacion_iniciar, afiliacion_consulta_ruc, afiliacion_registrar_titular,
    afiliacion_registrar_dependiente, lead_consultas, consulta_agente_ia, sofi_filtro,
    sofi_sabe_responder, formato_autoservicio,
)

LIMA_TZ = timezone(timedelta(hours=-5))


# ---------------------------------------------------------------------------
# Registro de APIs invocables desde nodos tipo 'accion_api'
# Cada handler recibe (parametros_resueltos, variables_sesion) y devuelve
# un dict {"status": int, "response": {...}} — así {{VAR.status}} y
# {{VAR.response.campo}} funcionan igual que en Chattigo.
# ---------------------------------------------------------------------------
API_HANDLERS = {
    "validar_horario_consultas": validar_horario_consultas,
    "consulta_doi": consulta_doi,
    "listar_distritos": listar_distritos,
    "update_doi_distrito": update_doi_distrito,
    "seleccionar_direccion": seleccionar_direccion,
    "registrar_direccion": registrar_direccion,
    "crear_doi_nuevo": crear_doi_nuevo,
    "procesar_receta": procesar_receta,
    "trae_escoge": trae_escoge,
    "consulta_ruc": consulta_ruc,
    "buscar_actividad_sctr": buscar_actividad_sctr,
    "graba_bd_leads_sctr": graba_bd_leads_sctr,
    "lead_pases": lead_pases,
    "crear_solicitud_mad": crear_solicitud_mad,
    "estado_solicitud_mad": estado_solicitud_mad,
    "validar_programada_mad": validar_programada_mad,
    "resumen_programada_mad": resumen_programada_mad,
    "resumen_ubicacion_mad": resumen_ubicacion_mad,
    "validar_distrito_mad": validar_distrito_mad,
    "api_sctr_nuevo": api_sctr_nuevo,
    "api_sctr_continuidad": api_sctr_continuidad,
    "api_eps_nuevo": api_eps_nuevo,
    "detalle_planilla_sctr": detalle_planilla_sctr,
    "generar_excel_sctr": generar_excel_sctr,
    "borrar_trabajador_sctr": borrar_trabajador_sctr,
    "enviar_sms_otp": enviar_sms_otp,
    "validar_sms_otp": validar_sms_otp,
    "consulta_doi_potestativo": consulta_doi_potestativo,
    "consulta_doi_potestativo_carta": consulta_doi_potestativo_carta,
    "consulta_carta_rechazada": consulta_carta_rechazada,
    "update_cg_rechazados": update_cg_rechazados,
    "alta_usuario_programa": alta_usuario_programa,
    "afiliacion_iniciar": afiliacion_iniciar,
    "afiliacion_consulta_ruc": afiliacion_consulta_ruc,
    "afiliacion_registrar_titular": afiliacion_registrar_titular,
    "afiliacion_registrar_dependiente": afiliacion_registrar_dependiente,
    "lead_consultas": lead_consultas,
    "consulta_agente_ia": consulta_agente_ia,
    "sofi_filtro": sofi_filtro,
    "formato_autoservicio": formato_autoservicio,
}


# ---------------------------------------------------------------------------
# Resolución de variables: {{DOI}}, {{CONSULTA_DOI.response.doi}}, etc.
# ---------------------------------------------------------------------------
_VAR_PATTERN = re.compile(r"\{\{([\w.]+)\}\}")


def _resolver_valor(path: str, variables: dict):
    """Navega variables['CONSULTA_DOI']['response']['doi'] a partir de 'CONSULTA_DOI.response.doi'."""
    partes = path.split(".")
    valor = variables
    for parte in partes:
        if isinstance(valor, dict):
            valor = valor.get(parte)
        else:
            return None
    return valor


def _construir_opciones_direcciones(variables: dict, siguiente_codigo: str) -> list:
    """Genera un botón por cada dirección guardada del paciente (CONSULTA_DOI.response.direccionN/distritoN,
    N=1..3), más un botón fijo para agregar una nueva. La cantidad de botones varía según cuántas
    direcciones tenga el paciente. Cada botón guarda su número en DIRECCION_NRO al hacer clic."""
    doi = (variables.get("CONSULTA_DOI") or {}).get("response") or {}
    opciones = []
    for i in range(1, 4):
        direccion = doi.get(f"direccion{i}")
        if not direccion:
            continue
        distrito = doi.get(f"distrito{i}")
        label = f"{i}️⃣ {direccion}" + (f" - {distrito}" if distrito else "")
        opciones.append({
            "id": str(i), "label": label, "next_codigo": siguiente_codigo,
            "guardar_variable": {"nombre": "DIRECCION_NRO", "valor": str(i)},
        })
    # El primer casillero (1-3) que esté vacío es donde debe guardarse la
    # dirección nueva si el usuario elige "Agregar" — update_doi_direccion
    # exige ese número explícito, no acepta crear "la siguiente que sea".
    casillero_libre = next((str(i) for i in range(1, 4) if not doi.get(f"direccion{i}")), "3")
    opciones.append({
        "id": "0", "label": "➕ Agregar dirección nueva", "next_codigo": siguiente_codigo,
        "guardar_variable": [
            {"nombre": "DIRECCION_NRO", "valor": "0"},
            {"nombre": "DIRECCION_NRO_NUEVA", "valor": casillero_libre},
        ],
    })
    return opciones


def _calcular_siguiente_direccion_nro(variables: dict) -> str:
    """El paciente tiene hasta 3 casilleros de dirección (direccion1/2/3 en
    CONSULTA_DOI.response). Devuelve el primer casillero vacío, o "3" como
    último recurso si los tres ya están ocupados (sobrescribe el último)."""
    doi = (variables.get("CONSULTA_DOI") or {}).get("response") or {}
    for i in range(1, 4):
        if not doi.get(f"direccion{i}"):
            return str(i)
    return "3"


AVISO_DATOS_POR_DEFECTO = (
    "🔒 Usaremos este dato solo para atender tu consulta, conforme a la Ley 29733 de "
    "Protección de Datos Personales. Más información: https://www.sanitasperu.com/terminos-y-condiciones"
)


AVISO_DATOS_FORMULARIO_POR_DEFECTO = (
    "🔒 Los datos de este formulario se usarán solo para gestionar este trámite, conforme a la Ley 29733 de "
    "Protección de Datos Personales. Más información: https://www.sanitasperu.com/terminos-y-condiciones"
)


def _enmascarar_documento(valor) -> str:
    """'45678912' -> '•••••912': deja solo los últimos 3 caracteres a la vista."""
    v = str(valor or "").strip()
    if len(v) <= 3:
        return v
    return "•" * (len(v) - 3) + v[-3:]


def _con_derivadas(variables: dict) -> dict:
    """Agrega {{DNI_MASK}} y {{DOI_MASK}} (documento enmascarado)
    para poder mostrar 'el documento que usaste antes' sin exponerlo completo.
    Se calculan al vuelo, así nunca quedan desactualizados."""
    derivadas = None
    for base in ("DNI", "DOI"):
        valor = variables.get(base)
        if valor:
            if derivadas is None:
                derivadas = dict(variables)
            derivadas[base + "_MASK"] = _enmascarar_documento(valor)
    return derivadas or variables


def _ejecutar_seguro(cur, sql: str, params: tuple):
    """Ejecuta un UPDATE auxiliar dentro de un SAVEPOINT: si falla (p. ej. aún
    no existe una columna nueva), se deshace solo eso y el flujo del bot sigue."""
    try:
        cur.execute("SAVEPOINT sp_aux")
        cur.execute(sql, params)
        cur.execute("RELEASE SAVEPOINT sp_aux")
    except Exception:
        cur.execute("ROLLBACK TO SAVEPOINT sp_aux")


def _hito(cur, conversacion_id: int, hito: str, nodo: str = None):
    """Registra (una sola vez por conversación) un hito del embudo: abrió, vio el
    menú, eligió, se identificó... Alimenta el embudo del dashboard. Si la tabla
    aún no existe, no pasa nada."""
    _ejecutar_seguro(
        cur,
        "INSERT INTO conversacion_hitos (conversacion_id, hito, nodo) VALUES (%s, %s, %s) "
        "ON CONFLICT (conversacion_id, hito) DO NOTHING",
        (conversacion_id, hito, nodo),
    )


_NODOS_MENU_INICIAL = ("webchat_bienvenida", "webchat_menu_principal")


def _hito_por_nodo(cur, conversacion_id: int, nodo: dict):
    """Hito que corresponde a haber llegado a este nodo (si lo hay)."""
    codigo, tipo = nodo["codigo"], nodo["tipo"]
    if codigo in _NODOS_MENU_INICIAL:
        _hito(cur, conversacion_id, "vio_menu", codigo)
    elif codigo == "webchat_pide_celular":
        _hito(cur, conversacion_id, "pidio_celular", codigo)
    elif codigo == "webchat_valida_pide_codigo":
        _hito(cur, conversacion_id, "pidio_codigo", codigo)
    elif tipo == "derivar_asesor":
        _hito(cur, conversacion_id, "asesor", codigo)
    elif tipo == "cierre":
        _hito(cur, conversacion_id, "cierre_bot", codigo)
    elif tipo == "conversacion_ia":
        # Modo experimental oculto: no debe contar en el embudo del dashboard. La carta de tarifas sí es un flujo.
        if (nodo.get("accion_config") or {}).get("fuente") == "carta":
            _hito(cur, conversacion_id, "entro_flujo", codigo)
    elif not codigo.startswith("webchat_"):
        _hito(cur, conversacion_id, "entro_flujo", codigo)


_DOC_VALIDO = re.compile(r"[A-Za-z0-9]{6,15}")


def sustituir_variables(texto: str, variables: dict) -> str:
    """Reemplaza todos los {{...}} de un texto con el valor resuelto de variables_sesion."""
    if not texto:
        return texto
    variables = _con_derivadas(variables)

    def _reemplazo(match):
        valor = _resolver_valor(match.group(1), variables)
        return "" if valor is None else str(valor)

    return _VAR_PATTERN.sub(_reemplazo, texto)


def resolver_parametros(accion_config: dict, variables: dict) -> dict:
    """Resuelve los {{...}} dentro de los parámetros de un accion_api antes de llamarlo."""
    parametros = accion_config.get("parametros", {}) or {}
    return {k: sustituir_variables(str(v), variables) for k, v in parametros.items()}


# ---------------------------------------------------------------------------
# Evaluación de condiciones (nodo tipo 'condicion')
# ---------------------------------------------------------------------------
_OPERADORES = {
    # .lower() es crítico: Python convierte True/False a "True"/"False" (mayúscula
    # inicial), pero los valores en bot_menus.condiciones vienen en minúscula
    # ("true"/"false", igual que Chattigo) — sin el .lower(), CUALQUIER condición
    # que compare un booleano (outOfTime, etc.) siempre cae por el default.
    "==": lambda a, b: str(a).lower() == str(b).lower(),
    "!=": lambda a, b: str(a).lower() != str(b).lower(),
    ">": lambda a, b: float(a) > float(b),
    "<": lambda a, b: float(a) < float(b),
    ">=": lambda a, b: float(a) >= float(b),
    "<=": lambda a, b: float(a) <= float(b),
}


def evaluar_condiciones(condiciones: list, variables: dict) -> str:
    """Recorre la lista de condiciones en orden y devuelve el next_codigo de la primera que matchea.
    La condición con "default": true actúa como fallback si ninguna otra matchea."""
    default_codigo = None
    for cond in condiciones:
        if cond.get("default"):
            default_codigo = cond["next_codigo"]
            continue
        valor_actual = _resolver_valor(cond["campo"], variables)
        operador = _OPERADORES.get(cond["operador"])
        if operador and valor_actual is not None and operador(valor_actual, cond["valor"]):
            return cond["next_codigo"]
    return default_codigo


# ---------------------------------------------------------------------------
# Acceso a datos
# ---------------------------------------------------------------------------
def _obtener_nodo(cur, codigo: str) -> dict:
    cur.execute(
        """SELECT codigo, campana_id, tipo, texto, siguiente_codigo, opciones,
                  validacion, accion_config, condiciones, destino_campana_id,
                  subflujo_codigo, variables_a_limpiar, campos, imagen_url
           FROM bot_menus WHERE codigo = %s AND activo = TRUE""",
        (codigo,),
    )
    row = cur.fetchone()
    if row is None:
        return None
    cols = ["codigo", "campana_id", "tipo", "texto", "siguiente_codigo", "opciones",
            "validacion", "accion_config", "condiciones", "destino_campana_id",
            "subflujo_codigo", "variables_a_limpiar", "campos", "imagen_url"]
    return dict(zip(cols, row))


def _obtener_conversacion(cur, conversacion_id: int) -> dict:
    cur.execute(
        "SELECT nodo_actual, variables_sesion FROM conversaciones WHERE id = %s",
        (conversacion_id,),
    )
    nodo_actual, variables_sesion = cur.fetchone()
    return {"nodo_actual": nodo_actual, "variables_sesion": variables_sesion or {}}


def _guardar_estado(cur, conversacion_id: int, nodo_actual: str, variables_sesion: dict):
    cur.execute(
        "UPDATE conversaciones SET nodo_actual = %s, variables_sesion = %s WHERE id = %s",
        (nodo_actual, json.dumps(variables_sesion), conversacion_id),
    )


def _guardar_mensaje(cur, conversacion_id: int, emisor_tipo: str, tipo_contenido: str, contenido: str):
    cur.execute(
        """INSERT INTO mensajes (conversacion_id, emisor_tipo, tipo_contenido, contenido, enviado_en)
           VALUES (%s, %s, %s, %s, %s)""",
        (conversacion_id, emisor_tipo, tipo_contenido, contenido, datetime.now(LIMA_TZ)),
    )


# ---------------------------------------------------------------------------
# Motor principal
# ---------------------------------------------------------------------------
# --- Nodo "captura_ubicacion" -------------------------------------------------------------------
# accion_config (todo opcional): {"variable_lat": "UBICACION_LAT", "variable_lng": "UBICACION_LNG",
#   "variable_precision": "UBICACION_PRECISION", "boton": "📍 Compartir mi ubicación",
#   "cancelar_codigo": "webchat_menu_principal", "solo_peru": true}
# siguiente_codigo = nodo al que se pasa cuando la ubicación es válida.
_PERU_LAT = (-18.5, 0.5)
_PERU_LNG = (-81.6, -68.4)
_MENSAJES_UBICACION = {
    "denegado": ("No pude acceder a tu ubicación porque el permiso está bloqueado 😕\n"
                 "Permite el acceso a la ubicación en tu navegador (ícono 🔒 junto a la dirección web → "
                 "Ubicación → Permitir) y toca el botón de nuevo."),
    "no_disponible": ("No pude obtener tu ubicación 😕 Revisa que el GPS o los servicios de ubicación de tu "
                      "dispositivo estén activados e inténtalo de nuevo."),
    "timeout": ("Tardó demasiado en obtener tu ubicación ⏱️ Activa el GPS o muévete a un lugar con mejor "
                "señal e inténtalo de nuevo."),
    "no_soportado": ("Tu navegador no permite compartir la ubicación desde aquí 😕 Prueba abriendo el chat "
                     "en otro navegador, o escribe *menu* para volver al menú principal."),
    "fuera_de_peru": ("Tu ubicación parece estar fuera de Perú 🌎 Este servicio solo funciona dentro del país. "
                      "Si crees que es un error, revisa el GPS de tu dispositivo e inténtalo de nuevo."),
    "texto": ("Para continuar necesito tu ubicación 📍 Toca el botón *Compartir mi ubicación* "
              "(o escribe *menu* para volver al menú principal)."),
}


def _botones_pedir_ubicacion(nodo: dict) -> list:
    cfg = nodo.get("accion_config") or {}
    # modo "mapa": en vez del GPS, el botón abre el mapa con un pin movible (widget.js: abrirMapa).
    if cfg.get("modo") == "mapa":
        return [{"id": "ubicacion_mapa", "label": cfg.get("boton") or "🗺️ Elegir en el mapa", "accion": "mapa"},
                {"id": "ubic_cancelar", "label": cfg.get("cancelar_label") or "🏠 Menú principal"}]
    return [{"id": "ubicacion", "label": cfg.get("boton") or "📍 Compartir mi ubicación", "accion": "ubicacion"},
            {"id": "ubic_cancelar", "label": cfg.get("cancelar_label") or "🏠 Menú principal"}]


def _validar_ubicacion(ubicacion, solo_peru: bool):
    """(lat, lng, precision_m, error). `error` es una clave de _MENSAJES_UBICACION o None."""
    try:
        lat = float((ubicacion or {}).get("lat"))
        lng = float((ubicacion or {}).get("lng"))
    except (TypeError, ValueError):
        return None, None, None, "no_disponible"
    if not (-90 <= lat <= 90 and -180 <= lng <= 180) or lat != lat or lng != lng:
        return None, None, None, "no_disponible"
    if solo_peru and not (_PERU_LAT[0] <= lat <= _PERU_LAT[1] and _PERU_LNG[0] <= lng <= _PERU_LNG[1]):
        return lat, lng, None, "fuera_de_peru"
    try:
        precision = max(0, int(round(float((ubicacion or {}).get("precision")))))
    except (TypeError, ValueError):
        precision = None
    return lat, lng, precision, None


def _ultimos9(valor) -> str:
    digitos = "".join(ch for ch in str(valor or "") if ch.isdigit())
    return digitos[-9:] if len(digitos) >= 9 else ""


def _interruptor_activo(cur, conversacion_id: int, variables: dict, nombre: str) -> bool:
    """Opción "oculta" mientras se prueba: visible si en el Editor <nombre>_activo = si, o si el celular de
    la conversación está en <nombre>_testers (celulares separados por comas)."""
    if (supervisor.obtener_configuracion(f"{nombre}_activo") or "no").strip().lower() in ("si", "sí", "s", "1", "true", "on"):
        return True
    testers = {_ultimos9(t) for t in (supervisor.obtener_configuracion(f"{nombre}_testers") or "").split(",")}
    testers.discard("")
    if not testers:
        return False
    celular = _ultimos9((variables or {}).get("CELULAR"))
    if not celular:
        cur.execute("""SELECT u.telefono FROM conversaciones c JOIN usuarios_webchat u ON u.id = c.usuario_id
                       WHERE c.id = %s""", (conversacion_id,))
        fila = cur.fetchone()
        celular = _ultimos9(fila[0] if fila else None)
    return celular in testers


def _opciones_visibles(cur, conversacion_id: int, opciones, variables: dict = None):
    """Filtra las opciones de un menú:
    - "interruptor": "<nombre>" -> oculta mientras se prueba (ver _interruptor_activo).
    - "solo_en_horario": "<codigo de campaña>" -> solo en el horario de esa campaña (p. ej. "Mi plan de salud",
      que depende del backoffice). Con "visible_si_tiene_plan": true se muestra igual fuera de horario a quien
      ya tiene su plan cargado (preguntarle a la IA no depende del backoffice).
    - "solo_con_carta": <año> -> solo si un documento de la conversación tiene carta de tarifas de ese año
      (p. ej. "Tarifas 2027", ver cartas_tarifas.py)."""
    if not opciones or not any(isinstance(o, dict) and (o.get("solo_en_horario") or o.get("interruptor")
                                                        or o.get("solo_con_carta"))
                               for o in opciones):
        return opciones
    en_horario, interruptores, tiene_plan, visibles = {}, {}, None, []
    con_carta = {}
    for o in opciones:
        if not isinstance(o, dict):
            visibles.append(o)
            continue
        if o.get("solo_con_carta"):
            anio = cartas_tarifas.anio_de(o["solo_con_carta"])
            if anio not in con_carta:
                con_carta[anio] = cartas_tarifas.documento_con_carta(cur, conversacion_id, variables, anio) is not None
            if not con_carta[anio]:
                continue
        interruptor = o.get("interruptor")
        if interruptor:
            if interruptor not in interruptores:
                interruptores[interruptor] = _interruptor_activo(cur, conversacion_id, variables, interruptor)
            if not interruptores[interruptor]:
                continue
        campana = o.get("solo_en_horario")
        if campana:
            if campana not in en_horario:
                r = (validar_horario_consultas({"campana_codigo": campana}, {}) or {}).get("response") or {}
                en_horario[campana] = not r.get("outOfTime", True)
            ok = en_horario[campana]
            if not ok and o.get("visible_si_tiene_plan"):
                if tiene_plan is None:
                    tiene_plan = planes.usuario_tiene_plan(cur, conversacion_id)
                ok = tiene_plan
            if not ok:
                continue
        visibles.append({k: v for k, v in o.items()
                         if k not in ("solo_en_horario", "visible_si_tiene_plan", "interruptor", "solo_con_carta")})
    return visibles


logger = logging.getLogger(__name__)

# A dónde vuelve quien termina un flujo cuando la campaña de destino ya cerró (un nodo derivar_asesor puede
# indicar otro en accion_config.fuera_horario_codigo).
NODO_MENU_FUERA_HORARIO = "webchat_menu_principal"


def _fuera_de_horario_campana(cur, campana_id) -> str | None:
    """Mensaje de fuera de horario si la campaña está cerrada ahora; None si está abierta o no se pudo saber
    (ante la duda se deriva como siempre)."""
    if not campana_id:
        return None
    try:
        cur.execute("SELECT codigo FROM campanas WHERE id = %s", (campana_id,))
        fila = cur.fetchone()
        if not fila or not fila[0]:
            return None
        r = validar_horario_consultas({"campana_codigo": fila[0]}, {}) or {}
        resp = r.get("response") or {}
        if r.get("status") == 200 and resp.get("outOfTime"):
            return resp.get("messageOutOfTime") or "En este momento estamos fuera de horario de atención."
    except Exception:
        logger.exception("No se pudo validar el horario de la campaña %s al derivar", campana_id)
    return None


def _avanzar(cur, conversacion_id: int, nodo_actual: str, variables: dict) -> list:
    """Ejecuta nodos en cadena hasta toparse con uno que requiera input del usuario
    (captura_dato, menu) o uno terminal (cierre, derivar_asesor). Devuelve la lista
    de eventos WebSocket a enviar al widget, en orden."""
    eventos = []
    # Siempre disponible como {{CONVERSACION_ID}} — útil para APIs que piden un
    # identificador equivalente al chat_id que usaba Chattigo.
    variables.setdefault("CONVERSACION_ID", str(conversacion_id))

    while True:
        nodo = _obtener_nodo(cur, nodo_actual)
        if nodo is None:
            eventos.append({"type": "mensaje_bot", "payload": {
                "texto": "Ocurrió un error. Escribe 'menu' para reiniciar."}})
            break

        tipo = nodo["tipo"]
        _hito_por_nodo(cur, conversacion_id, nodo)

        if tipo == "mensaje":
            texto = sustituir_variables(nodo["texto"], variables)
            payload_msg = {"texto": texto, "imagen_url": sustituir_variables(nodo["imagen_url"], variables)}
            # accion_config.widget: tarjeta especial del widget debajo del texto (p. ej. "ayuda_archivos", la guía
            # para adjuntar archivos). En SCTR, si hay código de planilla, la tarjeta ofrece generar el Excel.
            widget = (nodo["accion_config"] or {}).get("widget")
            if widget:
                payload_msg["widget"] = widget
                cr = variables.get("CONSULTA_RUC")
                if isinstance(cr, dict) and (cr.get("response") or {}).get("codigo"):
                    payload_msg["plantilla"] = True
            eventos.append({"type": "mensaje_bot", "payload": payload_msg})
            _guardar_mensaje(cur, conversacion_id, "bot", "texto", texto)
            nodo_actual = nodo["siguiente_codigo"]

        elif tipo == "menu":
            texto = sustituir_variables(nodo["texto"], variables)
            if (nodo["accion_config"] or {}).get("opciones_dinamicas") == "direcciones_doi":
                opciones_a_mostrar = _construir_opciones_direcciones(variables, nodo["siguiente_codigo"])
            else:
                opciones_a_mostrar = _opciones_visibles(cur, conversacion_id, nodo["opciones"], variables)
            eventos.append({"type": "mensaje_bot", "payload": {
                "texto": texto, "opciones": opciones_a_mostrar, "imagen_url": sustituir_variables(nodo["imagen_url"], variables)}})
            # El texto del menú también se guarda (antes solo se guardaban las
            # opciones): así, si el widget se reconecta, el historial puede
            # volver a mostrar la pregunta junto con sus botones.
            if texto:
                _guardar_mensaje(cur, conversacion_id, "bot", "texto", texto)
            _guardar_mensaje(cur, conversacion_id, "bot", "opciones", json.dumps(opciones_a_mostrar))
            _guardar_estado(cur, conversacion_id, nodo["codigo"], variables)
            break  # espera el click del usuario

        elif tipo == "captura_dato":
            texto = sustituir_variables(nodo["texto"], variables)
            # Aviso de tratamiento de datos: se muestra cada vez que se pide un
            # dato personal (celular, DNI/RUC...). Los nodos se marcan con
            # validacion.aviso_datos = true; el texto se edita en la
            # configuración "aviso_datos_personales" (o usa el de por defecto).
            if (nodo["validacion"] or {}).get("aviso_datos"):
                aviso = supervisor.obtener_configuracion("aviso_datos_personales") or AVISO_DATOS_POR_DEFECTO
                texto = f"{texto}\n\n{aviso}"
            # "codigo_nodo" se manda siempre (no solo para el OTP) -- lo usa el
            # widget para reconocer en qué captura_dato puntual está parado y
            # decidir si debe mostrar acciones extra, como los botones de
            # "Reenviar código"/"Verificar con WhatsApp" durante webchat_valida_pide_codigo
            # (ver main.py: _reenviar_codigo_otp / _pedir_validacion_manual).
            payload_msg = {"texto": texto, "imagen_url": sustituir_variables(nodo["imagen_url"], variables),
                           "codigo_nodo": nodo["codigo"]}
            if nodo["codigo"] == "webchat_valida_pide_codigo":
                payload_msg.update(acciones_otp(variables))   # celular enmascarado, reenvíos, ayuda
            eventos.append({"type": "mensaje_bot", "payload": payload_msg})
            _guardar_mensaje(cur, conversacion_id, "bot", "texto", texto)
            val = nodo["validacion"] or {}
            if val.get("tipo") == "imagen" and val.get("multiple") and val.get("variable"):
                # Varias imágenes (ej. receta en 2+ fotos): se empieza una lista nueva cada vez que se pide.
                for sufijo in ("_LISTA", "_RUTAS"):
                    variables.pop(val["variable"] + sufijo, None)
            _guardar_estado(cur, conversacion_id, nodo["codigo"], variables)
            break  # espera el texto/adjunto del usuario

        elif tipo == "captura_ubicacion":
            # Pide la ubicación del cliente: el widget muestra el botón "📍 Compartir mi ubicación"
            # (navigator.geolocation) y devuelve lat/lng/precisión. Ver _recibir_entrada_usuario_arbol.
            texto = sustituir_variables(nodo["texto"] or "", variables)
            botones = _botones_pedir_ubicacion(nodo)
            eventos.append({"type": "mensaje_bot", "payload": {
                "texto": texto, "opciones": botones, "imagen_url": sustituir_variables(nodo["imagen_url"], variables)}})
            if texto:
                _guardar_mensaje(cur, conversacion_id, "bot", "texto", texto)
            _guardar_mensaje(cur, conversacion_id, "bot", "opciones", json.dumps(botones))
            _guardar_estado(cur, conversacion_id, nodo["codigo"], variables)
            break  # espera que la persona comparta su ubicación

        elif tipo == "conversacion_ia":
            # Conversación libre con el agente de IA: muestra la bienvenida y se queda
            # esperando texto. Es un BUCLE: cada mensaje del usuario se responde en
            # recibir_entrada_usuario (_turno_ia) SIN avanzar de nodo; se sale con "menu"
            # (lo intercepta main.py en cualquier punto del bot).
            if (nodo["accion_config"] or {}).get("fuente") == "carta":
                # Carta de tarifas (cartas_tarifas.py): su PDF + bienvenida + preguntas sugeridas.
                eventos.extend(_bienvenida_carta(cur, conversacion_id, nodo, variables))
                _guardar_estado(cur, conversacion_id, nodo["codigo"], variables)
                break
            es_plan = (nodo["accion_config"] or {}).get("fuente") == "plan"
            if variables.pop("IA_SIN_BIENVENIDA", None) == "si":
                # Llega desde el filtro de "Hablar c/ asesor" cuando Sofi le hizo una pregunta: la conversación
                # sigue con Sofi sin repetir la bienvenida (el cliente solo contesta lo que ella le preguntó).
                _guardar_estado(cur, conversacion_id, nodo["codigo"], variables)
                break
            if es_plan:
                vigentes, elegido = _plan_elegido(cur, variables)
                if elegido is None and len(vigentes) > 1:
                    # Varios planes: primero elige sobre cuál quiere preguntar.
                    variables.pop("PLAN_ID", None)
                    eventos.extend(_eventos_elegir_plan(cur, conversacion_id, vigentes))
                    _guardar_estado(cur, conversacion_id, nodo["codigo"], variables)
                    break
                if elegido:
                    eventos.extend(_bienvenida_plan(cur, conversacion_id, nodo, variables, elegido))
                    _guardar_estado(cur, conversacion_id, nodo["codigo"], variables)
                    break
            texto = sustituir_variables(nodo["texto"] or "", variables)
            botones = _botones_temas_ia(_temas_ia(nodo), con_plan=not es_plan and nodo["codigo"] == NODO_SOFI)
            if es_plan:
                # Su plan en PDF, para que lo revise cuando quiera (se ve y descarga desde el chat).
                eventos.extend(_eventos_pdf_plan(cur, conversacion_id, variables))
            if texto or botones:
                payload = {"texto": texto, "imagen_url": sustituir_variables(nodo["imagen_url"], variables)}
                if botones:
                    payload["opciones"] = botones
                eventos.append({"type": "mensaje_bot", "payload": payload})
                if texto:
                    _guardar_mensaje(cur, conversacion_id, "bot", "texto", texto)
                if botones:
                    _guardar_mensaje(cur, conversacion_id, "bot", "opciones", json.dumps(botones))
            _guardar_estado(cur, conversacion_id, nodo["codigo"], variables)
            break  # espera el texto (o el clic en un tema) del usuario

        elif tipo == "formulario":
            texto = sustituir_variables(nodo["texto"], variables) if nodo["texto"] else None
            # Aviso de tratamiento de datos en formularios que piden datos personales
            # (accion_config.aviso_datos = true). Texto editable en la configuración
            # "aviso_datos_formulario".
            if (nodo["accion_config"] or {}).get("aviso_datos"):
                aviso = supervisor.obtener_configuracion("aviso_datos_formulario") or AVISO_DATOS_FORMULARIO_POR_DEFECTO
                texto = f"{texto}\n\n{aviso}" if texto else aviso
            eventos.append({"type": "mostrar_formulario", "payload": {
                "texto": texto, "campos": nodo["campos"]}})
            _guardar_mensaje(cur, conversacion_id, "bot", "formulario", json.dumps(nodo["campos"]))
            _guardar_estado(cur, conversacion_id, nodo["codigo"], variables)
            break  # espera que el usuario complete y envíe el formulario

        elif tipo == "accion_api":
            accion_config = nodo["accion_config"] or {}
            if accion_config.get("calcular_siguiente_direccion_nro"):
                variables["DIRECCION_NRO_NUEVA"] = _calcular_siguiente_direccion_nro(variables)
            handler = API_HANDLERS.get(accion_config.get("api"))
            parametros = resolver_parametros(accion_config, variables)
            if accion_config.get("api") == "sctr_archivo_previo":
                # Archivos de la última solicitud de esta empresa (ver archivos_cliente.py): necesita la base.
                resultado = archivos_cliente.accion_archivo_previo(cur, conversacion_id, variables)
            elif accion_config.get("api") == "sofi_filtro":
                resultado = _sofi_filtro(cur, conversacion_id, variables, parametros)
            elif accion_config.get("api") == "lp_buscar_contacto":
                # Línea Preferente: ¿el celular validado está en la lista de aprobados? (usa el cursor del turno)
                resultado = linea_preferente.accion_buscar_contacto(cur, parametros, variables)
            elif accion_config.get("api") == "plan_buscar":
                resultado = planes.accion_buscar(cur, conversacion_id, variables)
            elif accion_config.get("api") == "plan_solicitar":
                resultado, eventos_plan = planes.accion_solicitar(cur, conversacion_id, variables)
                eventos.extend(eventos_plan)   # internos ("_plan_solicitud"): main.py asigna la tarea al backoffice
            elif accion_config.get("api") == "sctr_reusar_archivo":
                resultado, eventos_archivo = archivos_cliente.accion_reusar(
                    cur, conversacion_id, variables, datetime.now(LIMA_TZ))
                eventos.extend(eventos_archivo)
            else:
                resultado = handler(parametros, variables) if handler else {"status": 500, "response": {}}
                if accion_config.get("api") == "formato_autoservicio" and (resultado.get("response") or {}).get("ok"):
                    # Trámite pedido por el cliente: main.py lo asigna al backoffice (mismo aviso que el plan de salud).
                    eventos.append({"type": "_plan_solicitud", "payload": {}})
            variables[accion_config["variable_respuesta"]] = resultado
            if (accion_config.get("api") == "validar_sms_otp" and resultado.get("status") == 200
                    and variables.get("OTP_METODO") == "sin_verificar"):
                # "No me llega el código" (nov-2026, "acto de fe"): sigue el flujo como si hubiera validado, pero el
                # celular NO queda verificado: no se marca verificado_en, no se une a otra conversación abierta ni
                # se muestra el historial de otros navegadores (eso exige haber recibido el código).
                _hito(cur, conversacion_id, "metodo_sin_verificar", nodo["codigo"])
                variables["CELULAR_SIN_VERIFICAR"] = True
            elif accion_config.get("api") == "validar_sms_otp" and resultado.get("status") == 200:
                # Código SMS correcto: este celular queda verificado para este navegador.
                _hito(cur, conversacion_id, "verificado", nodo["codigo"])
                # Cómo obtuvo el código: whatsapp > llamada > sms reenviado > sms directo.
                if variables.get("OTP_METODO") in ("whatsapp", "supervisor"):
                    _metodo = variables["OTP_METODO"]   # "supervisor": lo aprobó un supervisor sin código
                elif int(variables.get("OTP_LLAMADAS") or 0) > 0:
                    _metodo = "llamada"
                elif int(variables.get("OTP_REENVIOS") or 0) > 0:
                    _metodo = "sms_reenviado"
                else:
                    _metodo = "sms"
                _hito(cur, conversacion_id, "metodo_" + _metodo, nodo["codigo"])
                _ejecutar_seguro(
                    cur,
                    "UPDATE usuarios_webchat SET verificado_en = NOW() "
                    "WHERE id = (SELECT usuario_id FROM conversaciones WHERE id = %s)",
                    (conversacion_id,),
                )
                # Aviso INTERNO para main.py (no llega al widget): si este celular ya tiene otra conversación
                # abierta (abrió el chat desde otro navegador o volvió a tocar el SMS), se le une a esa.
                eventos.append({"type": "_celular_verificado", "payload": {"celular": variables.get("CELULAR")}})
            nodo_actual = nodo["siguiente_codigo"]
            if (accion_config.get("api") == "validar_sms_otp" and resultado.get("status") == 200
                    and variables.get(linea_preferente.VARIABLE_CANAL) == "si"):
                # Línea Preferente (PWA /preferente): tras validar el celular no sigue al menú general, va a buscar
                # el número en la lista de aprobados. Sin código ("No me llega el código") no se entra.
                nodo_actual = (linea_preferente.NODO_SIN_VERIFICAR if variables.get("OTP_METODO") == "sin_verificar"
                               else linea_preferente.NODO_VERIFICADO)

        elif tipo == "condicion":
            nodo_actual = evaluar_condiciones(nodo["condiciones"] or [], variables)

        elif tipo == "limpiar_variables":
            for var in (nodo["variables_a_limpiar"] or []):
                variables.pop(var, None)
            nodo_actual = nodo["siguiente_codigo"]

        elif tipo == "asignar_variables":
            # Nodo "silencioso" (no manda mensaje al widget): copia/deriva
            # valores hacia variables_sesion. Usado, por ejemplo, para reusar
            # el celular/correo que el paciente ya tiene registrado en vez de
            # volver a pedirlo. accion_config: {"asignaciones":[{"variable":"X","valor":"{{...}}"}]}
            for asignacion in (nodo["accion_config"] or {}).get("asignaciones", []):
                valor_crudo = asignacion.get("valor")
                if isinstance(valor_crudo, str):
                    variables[asignacion["variable"]] = sustituir_variables(valor_crudo, variables)
                else:
                    variables[asignacion["variable"]] = valor_crudo
            nodo_actual = nodo["siguiente_codigo"]

        elif tipo == "subflujo":
            nodo_actual = nodo["subflujo_codigo"]

        elif tipo == "derivar_asesor":
            # Campaña de respaldo (ej. Medicamentos Express -> Entrega de medicamentos): si la campaña destino está
            # fuera de horario o no tiene ninguna asesora disponible (conectada y sin pausa), la conversación va
            # directo a la campaña de respaldo, sin mensaje de fuera de horario.
            destino_id = nodo["destino_campana_id"]
            desviada = False
            try:
                respaldo_id, motivo_respaldo = respaldo.motivo_para_respaldo(cur, destino_id)
            except Exception:  # noqa: BLE001 — ante la duda, se deriva a la campaña original
                logger.exception("Conversación %s: no se pudo evaluar la campaña de respaldo", conversacion_id)
                respaldo_id, motivo_respaldo = None, None
            if respaldo_id:
                logger.info("Conversación %s: campaña %s -> respaldo %s (%s)",
                            conversacion_id, destino_id, respaldo_id, motivo_respaldo)
                destino_id, desviada = respaldo_id, True

            # El horario se revisa al inicio de cada flujo, pero el cliente puede terminarlo horas después (p. ej.
            # empezó la receta a las 5 pm y la subió a las 10 pm). Si la campaña ya cerró, NO se deja en cola:
            # recibe el mensaje de fuera de horario de la campaña y vuelve al menú principal.
            texto_fuera = _fuera_de_horario_campana(cur, destino_id)
            if texto_fuera:
                eventos.append({"type": "mensaje_bot", "payload": {"texto": texto_fuera}})
                _guardar_mensaje(cur, conversacion_id, "bot", "texto", texto_fuera)
                logger.info("Conversación %s: campaña %s fuera de horario al derivar; vuelve al menú",
                            conversacion_id, destino_id)
                # Si ya se desvió al respaldo y este también cerró, vuelve al menú (el fuera_horario_codigo del
                # nodo original apunta justamente al respaldo: seguirlo repetiría el mensaje).
                nodo_actual = NODO_MENU_FUERA_HORARIO if desviada else (
                    (nodo["accion_config"] or {}).get("fuera_horario_codigo") or NODO_MENU_FUERA_HORARIO)
                continue
            texto = sustituir_variables(nodo["texto"], variables)
            eventos.append({"type": "mensaje_bot", "payload": {"texto": texto, "imagen_url": sustituir_variables(nodo["imagen_url"], variables)}})
            _guardar_mensaje(cur, conversacion_id, "bot", "texto", texto)
            cur.execute(
                """UPDATE conversaciones
                   SET estado = 'en_cola', campana_id = %s, nodo_actual = NULL, entrada_cola = %s
                   WHERE id = %s""",
                (destino_id, datetime.now(LIMA_TZ), conversacion_id),
            )
            eventos.append({"type": "en_cola", "payload": {}})
            break  # deja de ser responsabilidad del bot; el motor de asignación toma desde acá

        elif tipo == "cierre":
            texto = sustituir_variables(nodo["texto"], variables)
            eventos.append({"type": "mensaje_bot", "payload": {"texto": texto, "imagen_url": sustituir_variables(nodo["imagen_url"], variables)}})
            eventos.append({"type": "conversacion_cerrada", "payload": {"motivo": "bot"}})
            _guardar_mensaje(cur, conversacion_id, "bot", "texto", texto)
            cur.execute(
                "UPDATE conversaciones SET estado = 'cerrada', cerrado_en = %s, cerrado_por = 'sistema', nodo_actual = NULL WHERE id = %s",
                (datetime.now(LIMA_TZ), conversacion_id),
            )
            break

        else:
            raise ValueError(f"Tipo de nodo desconocido: {tipo}")

        if nodo_actual is None:
            # nodo lineal sin siguiente_codigo configurado: error de datos, no de código
            eventos.append({"type": "mensaje_bot", "payload": {
                "texto": "Ocurrió un error. Escribe 'menu' para reiniciar."}})
            break

    # Persistimos variables_sesion actualizadas siempre, incluso si el nodo final
    # no llamó a _guardar_estado explícitamente (derivar_asesor / cierre)
    cur.execute(
        "UPDATE conversaciones SET variables_sesion = %s WHERE id = %s",
        (json.dumps(variables), conversacion_id),
    )
    return eventos


VARIABLES_DE_NAVEGADOR = ("OTP_DOMINIO",)


def iniciar_conversacion(conversacion_id: int, nodo_inicial: str, variables_iniciales: dict = None) -> list:
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            if (variables_iniciales or {}).get("CELULAR"):
                # Entró un visitante ya reconocido (celular verificado en este navegador).
                _hito(cur, conversacion_id, "reconocido", nodo_inicial)
            variables = dict(variables_iniciales or {})
            # Datos de la sesión del navegador (no del trámite) que sobreviven al reinicio del árbol: p. ej. el
            # dominio de la página para el SMS del código (ver api_handlers.texto_sms_otp).
            cur.execute("SELECT variables_sesion FROM conversaciones WHERE id = %s", (conversacion_id,))
            fila = cur.fetchone()
            for clave in VARIABLES_DE_NAVEGADOR:
                if clave not in variables and fila and (fila[0] or {}).get(clave):
                    variables[clave] = fila[0][clave]
            eventos = _avanzar(cur, conversacion_id, nodo_inicial, variables)
        conn.commit()
        return eventos
    finally:
        release_connection(conn)


class _TurnoIA:
    """Marca interna: el nodo actual es 'conversacion_ia' y el turno se atiende fuera del árbol.
    fuente: None = agente de sofi-apis; "plan" = IA con el plan de salud del DNI (planes.py)."""
    def __init__(self, nodo_codigo: str, variables: dict, temas: list = None, fuente: str = None,
                 config: dict = None):
        self.nodo_codigo = nodo_codigo
        self.variables = variables
        self.temas = temas or []
        self.fuente = fuente
        self.config = config or {}     # accion_config del nodo (la carta usa "anio" y "preguntas")


# ---- Captura de VARIAS imágenes (validacion.multiple = true, p. ej. la receta en 2 o más fotos) ----
# Cada imagen se agrega a <VARIABLE>_LISTA (URL firmada, para procesarla ya) y <VARIABLE>_RUTAS (ruta en el bucket);
# <VARIABLE> queda con la primera, como antes. Después de cada una se pregunta si hay más; con "No, ya envié todas"
# (o al llegar a validacion.max, 5 por defecto) sigue al siguiente paso. Si manda otra imagen sin tocar el botón,
# también se agrega.
ID_IMG_MAS = "img_mas"
ID_IMG_LISTO = "img_listo"
_TEXTOS_LISTO = {"no", "listo", "ya", "ya esta", "eso es todo", "es todo", "ninguna", "no tengo mas", "no hay mas",
                 "termine", "fin", "nada mas", "ya envie todas", "ya las envie"}
_TEXTOS_MAS = {"si", "si tengo", "tengo mas", "otra", "una mas", "hay mas", "falta", "me falta"}


def _captura_varias_imagenes(cur, conversacion_id: int, nodo: dict, validacion: dict, variables: dict,
                             texto, opcion_id, archivo_url, archivo_ruta):
    """None = ya terminó (seguir al siguiente paso); lista de eventos = sigue en este paso."""
    var = validacion["variable"]
    lista = list(variables.get(var + "_LISTA") or [])
    rutas = list(variables.get(var + "_RUTAS") or [])
    maximo = max(1, min(int(validacion.get("max") or 5), 10))
    t = unicodedata.normalize("NFD", (texto or "").strip().lower())
    t = re.sub(r"[^\w\s]", "", "".join(c for c in t if unicodedata.category(c) != "Mn")).strip()

    def preguntar(intro: str):
        botones = [{"id": ID_IMG_MAS, "label": validacion.get("boton_mas") or "➕ Sí, enviar otra"},
                   {"id": ID_IMG_LISTO, "label": validacion.get("boton_listo") or "✅ No, ya envié todas"}]
        pregunta = validacion.get("pregunta_mas") or "¿Tu receta tiene *más imágenes o páginas*?"
        texto_bot = f"{intro} {pregunta}".strip()
        _guardar_mensaje(cur, conversacion_id, "bot", "texto", texto_bot)
        _guardar_mensaje(cur, conversacion_id, "bot", "opciones", json.dumps(botones))
        return [{"type": "mensaje_bot", "payload": {"texto": texto_bot, "opciones": botones,
                                                     "codigo_nodo": nodo["codigo"]}}]

    if archivo_url:
        _guardar_mensaje(cur, conversacion_id, "usuario", "archivo", archivo_ruta or archivo_url)
        lista.append(archivo_url)
        rutas.append(archivo_ruta or "")
        variables[var + "_LISTA"] = lista
        variables[var + "_RUTAS"] = rutas
        variables[var] = lista[0]
        if len(lista) >= maximo:
            return None
        n = len(lista)
        return preguntar(f"✅ Recibí {n} {'imagen' if n == 1 else 'imágenes'}.")
    if not lista:
        return [{"type": "mensaje_bot", "payload": {
            "texto": validacion.get("mensaje_falta") or "📎 Envíame una *imagen o PDF* de tu receta para continuar.",
            "codigo_nodo": nodo["codigo"]}}]
    if opcion_id == ID_IMG_LISTO or (not opcion_id and t in _TEXTOS_LISTO):
        _guardar_mensaje(cur, conversacion_id, "usuario", "boton_click" if opcion_id else "texto",
                         validacion.get("boton_listo") or "✅ No, ya envié todas")
        return None
    if opcion_id == ID_IMG_MAS or (not opcion_id and t in _TEXTOS_MAS):
        _guardar_mensaje(cur, conversacion_id, "usuario", "boton_click" if opcion_id else "texto",
                         validacion.get("boton_mas") or "➕ Sí, enviar otra")
        msg = validacion.get("mensaje_siguiente") or "📸 Perfecto, envíame la siguiente imagen."
        _guardar_mensaje(cur, conversacion_id, "bot", "texto", msg)
        return [{"type": "mensaje_bot", "payload": {"texto": msg, "codigo_nodo": nodo["codigo"]}}]
    n = len(lista)
    return preguntar(f"Ya tengo {n} {'imagen' if n == 1 else 'imágenes'} de tu receta.")


# Texto libre que pide un pase de atención (p. ej. "PASE DE ATENCION PARA ... POR UN SCTR"): en vez de caer en
# consultas generales, va directo a la opción "Pase de atención" del menú.
_PASE_ATENCION_RE = re.compile(r"\bpase\s+de\s+atencion\b")
_NODOS_DONDE_SE_DERIVA_PASE = ("webchat_menu_principal", "webchat_bienvenida")


def _sin_tildes_minusculas(texto) -> str:
    t = unicodedata.normalize("NFKD", str(texto or "").lower())
    return "".join(ch for ch in t if not unicodedata.combining(ch))


def _derivar_si_pase_de_atencion(conversacion_id: int, texto: str):
    """Si el cliente escribe que quiere un pase de atención, lo lleva a esa opción del menú y devuelve sus eventos.
    None = no aplica (no escribió el pase, no está en el menú ni en consultas, o la opción no está disponible
    ahora): sigue el flujo normal."""
    if not _PASE_ATENCION_RE.search(_sin_tildes_minusculas(texto)):
        return None
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT nodo_actual FROM conversaciones WHERE id = %s AND estado = 'bot'", (conversacion_id,))
            fila = cur.fetchone()
            nodo = fila[0] if fila else None
            if not nodo or not (nodo in _NODOS_DONDE_SE_DERIVA_PASE or nodo.startswith("consultas_")
                                or nodo == NODO_SOFI):
                conn.rollback()
                return None
            cur.execute("SELECT codigo, opciones FROM bot_menus WHERE activo = TRUE AND opciones::text ILIKE '%pase de atenci%' "
                        "ORDER BY (codigo = 'webchat_menu_principal') DESC")
            menus = cur.fetchall()
            variables = dict(_obtener_conversacion(cur, conversacion_id)["variables_sesion"])
            destino = None
            for _codigo, opciones in menus:
                for o in opciones or []:
                    if (isinstance(o, dict) and o.get("next_codigo")
                            and _PASE_ATENCION_RE.search(_sin_tildes_minusculas(o.get("label")))
                            and _opciones_visibles(cur, conversacion_id, [o], variables)):
                        destino = o["next_codigo"]
                        break
                if destino:
                    break
            conn.rollback()
    finally:
        release_connection(conn)
    if not destino:
        return None
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            _guardar_mensaje(cur, conversacion_id, "usuario", "texto", texto)
        conn.commit()
    finally:
        release_connection(conn)
    return entrar_a_nodo(conversacion_id, destino)   # None si el nodo no existe: sigue el flujo normal


def recibir_entrada_usuario(conversacion_id: int, texto: str = None,
                             opcion_id: str = None, archivo_url: str = None,
                             archivo_ruta: str = None, valores: dict = None,
                             ubicacion: dict = None, ubicacion_error: str = None) -> list:
    """Punto de entrada cuando llega mensaje_usuario, click_opcion o formulario_completado desde el widget."""
    if texto and not opcion_id and not archivo_url:
        derivado = _derivar_si_pase_de_atencion(conversacion_id, texto)
        if derivado is not None:
            return derivado
    resultado = _recibir_entrada_usuario_arbol(
        conversacion_id, texto, opcion_id, archivo_url, archivo_ruta, valores, ubicacion, ubicacion_error)
    if isinstance(resultado, _TurnoIA):
        # Nodo de IA: la conexión a la BD del árbol ya se liberó (la llamada al agente puede
        # tardar hasta 45 s y no debe tener una conexión del pool tomada todo ese tiempo).
        return _turno_ia(conversacion_id, resultado, texto, opcion_id, archivo_url, valores)
    return resultado


def conversacion_en_ia(conversacion_id: int) -> bool:
    """¿La conversación está parada ahora mismo en un nodo 'conversacion_ia'?"""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT 1 FROM conversaciones c JOIN bot_menus b ON b.codigo = c.nodo_actual
                   WHERE c.id = %s AND b.tipo = 'conversacion_ia' AND b.activo = TRUE""",
                (conversacion_id,),
            )
            return cur.fetchone() is not None
    finally:
        release_connection(conn)


# ---------------------------------------------------------------------------
# "Enviar a una opción del menú": el asesor (o el supervisor) devuelve al bot una conversación que no le
# corresponde, directo a la opción correcta (Pase de atención, Programas de salud, Medicamentos, SCTR, EPS...).
# Las opciones salen de los mismos menús que ve el cliente, así que si se agrega o renombra una opción en el
# Editor, aparece sola. Se excluyen las que vuelven a un asesor, piden datos de nuevo o despiden.
# ---------------------------------------------------------------------------
MENUS_PARA_DEVOLVER = ("webchat_menu_principal", "consultas_menu_todos", "consultas_menu_potestativos")
NODOS_NO_DEVOLVER = {"consultas_asesor_dni__chk", "consultas_despedida_hola", "consultas_datos",
                     "webchat_menu_principal", "webchat_bienvenida", "webchat_gate"}
TIPOS_NO_DEVOLVER = {"derivar_asesor", "cierre"}
NODO_MENU_PRINCIPAL = "webchat_menu_principal"


def opciones_para_devolver(conversacion_id: int) -> list:
    """[{codigo, label, variables}] en el orden de los menús; la última es "Menú principal"."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT variables_sesion FROM conversaciones WHERE id = %s", (conversacion_id,))
            fila = cur.fetchone()
            if fila is None:
                return []
            variables = fila[0] or {}
            cur.execute("SELECT codigo, opciones FROM bot_menus WHERE codigo = ANY(%s) AND activo",
                        (list(MENUS_PARA_DEVOLVER),))
            por_menu = {codigo: opciones for codigo, opciones in cur.fetchall()}
            candidatas = []
            for menu in MENUS_PARA_DEVOLVER:
                opciones = por_menu.get(menu)
                if isinstance(opciones, str):
                    try:
                        opciones = json.loads(opciones)
                    except ValueError:
                        opciones = []
                opciones = _opciones_visibles(cur, conversacion_id, opciones or [], variables) or []
                candidatas += [o for o in opciones if isinstance(o, dict) and o.get("next_codigo")]
            destinos = list({o["next_codigo"] for o in candidatas} | {NODO_MENU_PRINCIPAL})
            cur.execute("SELECT codigo, tipo FROM bot_menus WHERE codigo = ANY(%s) AND activo", (destinos,))
            tipos = dict(cur.fetchall())
        conn.rollback()
    finally:
        release_connection(conn)

    resultado, vistos = [], set()
    for o in candidatas:
        codigo = o["next_codigo"]
        if codigo in vistos or codigo in NODOS_NO_DEVOLVER or codigo not in tipos or tipos[codigo] in TIPOS_NO_DEVOLVER:
            continue
        vistos.add(codigo)
        extra = {}
        guardar = o.get("guardar_variable")
        for g in (guardar if isinstance(guardar, list) else [guardar] if guardar else []):
            if isinstance(g, dict) and g.get("nombre"):
                extra[g["nombre"]] = g.get("valor")
        resultado.append({"codigo": codigo, "label": str(o.get("label") or codigo), "variables": extra})
    if NODO_MENU_PRINCIPAL in tipos:
        resultado.append({"codigo": NODO_MENU_PRINCIPAL, "label": "🏠 Menú principal", "variables": {}})
    return resultado


def entrar_a_nodo(conversacion_id: int, codigo_nodo: str, variables_extra: dict = None):
    """Salta directo a un nodo (sin pasar por ningún menú), conservando las variables de la
    sesión y sumando `variables_extra`. Devuelve la lista de eventos, o None si el nodo no
    existe o está inactivo (así quien llama puede seguir como si nada hubiera pasado)."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            if _obtener_nodo(cur, codigo_nodo) is None:
                return None
            estado = _obtener_conversacion(cur, conversacion_id)
            variables = dict(estado["variables_sesion"])
            variables.update(variables_extra or {})
            eventos = _avanzar(cur, conversacion_id, codigo_nodo, variables)
        conn.commit()
        return eventos
    finally:
        release_connection(conn)


# Botones del modo IA. Los temas y preguntas viven en bot_menus.accion_config del nodo:
#   {"temas": [{"label": "🩺 Coberturas", "preguntas": [{"label": "...", "pregunta": "..."}]}]}
# ids de botón: ia_t:<n> (tema), ia_q:<n>:<m> (pregunta), ia_temas (volver a los temas), ia_menu (menú principal).
ID_IA_TEMAS = "ia_temas"
ID_IA_MENU = "ia_menu"
ID_IA_ASESOR = "ia_asesor"
# Nodo al que lleva "Hablar c/ asesor" en el menú de consultas (el mismo que usan consultas_menu_todos /
# consultas_menu_potestativos). Se puede cambiar con la variable de entorno IA_NODO_ASESOR.
NODO_ASESOR_IA = os.environ.get("IA_NODO_ASESOR", "consultas_asesor_dni__chk")
# Tope de consultas al agente por conversación (protege el costo si el nodo está abierto a todos).
MAX_CONSULTAS_IA = 20
VENTANA_CONSULTAS_IA = 600   # segundos
_consultas_ia: dict = {}      # conversacion_id -> [instantes]; por instancia, suficiente como freno básico


def _temas_ia(nodo: dict) -> list:
    """Temas del nodo. Un tema tiene preguntas (van al agente) o un "nodo" (lleva a ese paso del bot, p. ej. los
    canales de atención o los requisitos de reembolso; al terminar, vuelve a Sofi)."""
    temas = (nodo.get("accion_config") or {}).get("temas") or []
    return [t for t in temas if isinstance(t, dict) and t.get("label") and (t.get("preguntas") or t.get("nodo"))]


def _botones_temas_ia(temas: list, con_plan: bool = False) -> list:
    """Botones de los temas + "🏠 Menú principal" al mismo nivel (para salir sin tener que escribir *menu*).
    En Sofi general (con_plan) el primer tema es "📋 Mi plan: copagos y coberturas", que lleva al plan de salud."""
    botones = [{"id": f"ia_t:{i}", "label": t["label"]} for i, t in enumerate(temas)]
    if con_plan:
        botones = [{"id": ID_IA_PLAN, "label": "📋 Mi plan: copagos y coberturas"}] + botones
    return botones + [{"id": ID_IA_MENU, "label": "🏠 Menú principal"}] if botones else []


# ---- "Pregúntale a Sofi" absorbe "Mi plan": Sofi general responde todo; si la pregunta es de su plan (copago,
# cobertura, deducible...) y ya conocemos un DNI con plan cargado, responde con SU plan; si no, responde lo general
# y ofrece "📋 Responder con mi plan" (flujo del plan: pide el DNI, lo busca o lo solicita). ----
ID_IA_PLAN = "ia_plan"
ID_IA_SOFI = "ia_sofi"
NODO_SOFI = os.environ.get("IA_NODO_SOFI", "ia_conversacion")
NODO_PLAN_INICIO = os.environ.get("IA_NODO_PLAN", "plan_root")
NODO_PLAN_BUSCA = os.environ.get("IA_NODO_PLAN_BUSCA", "plan_busca")
_RE_PREGUNTA_PLAN = re.compile(
    r"copago|deducible|coaseguro|cobertur|\bcubre|\bcubren|cubiert|cubierto|mi plan|\bel plan\b|mi seguro|"
    r"\btope\b|beneficio|cuanto (me )?(pago|cuesta|cobran|sale)|porcentaje|carta de garantia|clinica|"
    r"maternidad|oncolog|preexist|carencia|latencia|atender|atiend|atencion|\bred\b|centro (medico|de salud)|"
    r"hospital|especialista|odontolog|dental|oftalm|psicolog|chequeo|ambulatori|hospitalizac|emergencia")


def _plan_para_pregunta(cur, conversacion_id: int, variables: dict, pregunta: str):
    """(dni, plan) con el que responder una pregunta de plan, o None (no es del plan, no hay DNI con plan, o tiene
    varios y no eligió)."""
    if not _es_pregunta_de_plan(pregunta):
        return None
    dni, vig = _dni_con_plan(cur, conversacion_id, variables)
    if not dni:
        return None
    pid = str(variables.get("PLAN_ID") or "") if variables.get("PLAN_DNI") == dni else ""
    elegido = next((p for p in vig if str(p[0]) == pid), None) or (vig[0] if len(vig) == 1 else None)
    return (dni, elegido) if elegido else None


def _respuesta_con_plan(conversacion_id: int, dni_plan, pregunta: str) -> str | None:
    """Responde con el plan (Gemini, sin tener una conexión a la base tomada). None si el plan no lo dice:
    entonces responde Sofi general."""
    if not dni_plan:
        return None
    dni, elegido = dni_plan
    texto = planes.responder(conversacion_id, dni, pregunta, elegido[0])
    if not texto or texto == planes.RESPUESTA_RESPALDO or not sofi_sabe_responder(texto):
        return None
    nombre = (elegido[1] or "").strip()
    titulo = (f"tu {nombre}" if nombre.lower().startswith("plan") else
              f"tu plan {nombre}" if nombre else "tu plan de salud")
    return f"📋 *Según {titulo}:*\n\n{texto}"


def _sofi_filtro(cur, conversacion_id: int, variables: dict, parametros: dict) -> dict:
    """Filtro antes del asesor: primero con su plan (si la pregunta es del plan y lo tenemos), si no Sofi general."""
    pregunta = str(parametros.get("pregunta") or "")
    try:
        con_plan = _respuesta_con_plan(conversacion_id, _plan_para_pregunta(cur, conversacion_id, variables, pregunta),
                                       pregunta)
    except Exception:
        con_plan = None
    if con_plan:
        return {"status": 200, "response": {"sabe": "true", "respuesta": con_plan, "fuente": "plan"}}
    return sofi_filtro(parametros, variables)


def _es_pregunta_de_plan(texto: str) -> bool:
    t = unicodedata.normalize("NFD", (texto or "").lower())
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")
    return bool(_RE_PREGUNTA_PLAN.search(t))


def _dni_con_plan(cur, conversacion_id: int, variables: dict) -> tuple:
    """(dni, planes vigentes) del primer DNI conocido que tenga plan cargado: el que ya usó en "Mi plan"
    (PLAN_DNI), el que dio en la conversación (DNI / DOI) o el de su ficha. (None, []) si ninguno."""
    candidatos = [(variables or {}).get(k) for k in ("PLAN_DNI", "DNI", "DOI")]
    cur.execute("""SELECT u.dni FROM conversaciones c JOIN usuarios_webchat u ON u.id = c.usuario_id
                   WHERE c.id = %s""", (conversacion_id,))
    fila = cur.fetchone()
    candidatos.append(fila[0] if fila else None)
    vistos = set()
    for crudo in candidatos:
        dni = planes.normalizar_dni(crudo)
        if not dni or dni in vistos:
            continue
        vistos.add(dni)
        vigentes = planes.planes_vigentes(cur, dni)
        if vigentes:
            return dni, vigentes
    return None, []


ID_PLAN_PDF = "plan_pdf"


ID_PLAN_ELEGIR = "plan_sel:"      # plan_sel:<plan_id>
ID_PLAN_CAMBIAR = "plan_cambiar"


def _plan_elegido(cur, variables: dict) -> tuple:
    """(planes vigentes [(id, nombre)], plan elegido (id, nombre) o None). Un DNI puede tener varios planes: el
    elegido se guarda en PLAN_ID; con un solo plan vigente, ese es el elegido."""
    vigentes = planes.planes_vigentes(cur, (variables or {}).get("PLAN_DNI"))
    pid = str((variables or {}).get("PLAN_ID") or "")
    elegido = next((p for p in vigentes if str(p[0]) == pid), None)
    if elegido is None and len(vigentes) == 1:
        elegido = vigentes[0]
    return vigentes, elegido


def _botones_elegir_plan(vigentes: list) -> list:
    botones, vistos = [], {}
    for pid, nombre in vigentes:
        etiqueta = (nombre or "Plan de salud")[:45]
        vistos[etiqueta] = vistos.get(etiqueta, 0) + 1
        if vistos[etiqueta] > 1:     # dos planes con el mismo nombre: se numeran
            etiqueta = f"{etiqueta} ({vistos[etiqueta]})"
        botones.append({"id": f"{ID_PLAN_ELEGIR}{pid}", "label": "📋 " + etiqueta})
    return botones + [{"id": ID_IA_MENU, "label": "🏠 Menú principal"}]


def _eventos_elegir_plan(cur, conversacion_id: int, vigentes: list, texto: str = None) -> list:
    texto = texto or f"Tienes *{len(vigentes)} planes de salud* 📋 ¿Sobre cuál quieres consultar? Elige uno 👇"
    botones = _botones_elegir_plan(vigentes)
    _guardar_mensaje(cur, conversacion_id, "bot", "texto", texto)
    _guardar_mensaje(cur, conversacion_id, "bot", "opciones", json.dumps(botones))
    return [{"type": "mensaje_bot", "payload": {"texto": texto, "opciones": botones}}]


def _bienvenida_plan(cur, conversacion_id: int, nodo: dict, variables: dict, elegido: tuple) -> list:
    """Plan elegido: su PDF + la bienvenida del nodo (con el nombre de ESE plan) + los temas."""
    variables["PLAN_ID"] = elegido[0]
    anterior = variables.get("PLAN") if isinstance(variables.get("PLAN"), dict) else {}
    respuesta = dict(anterior.get("response") or {}) if isinstance(anterior.get("response"), dict) else {}
    respuesta.update({"nombre": elegido[1], "plan_id": elegido[0]})
    variables["PLAN"] = {**anterior, "response": respuesta}   # {{PLAN.response.nombre}} del texto del nodo
    eventos = _eventos_pdf_plan(cur, conversacion_id, variables)
    texto = sustituir_variables(nodo["texto"] or "", variables)
    botones = _botones_temas_ia(_temas_ia(nodo))
    if botones:   # antes de "🏠 Menú principal": volver a Sofi para consultas que no son del plan
        botones.insert(-1, {"id": ID_IA_SOFI, "label": "🤖 Otras consultas a Sofi"})
    if texto or botones:
        payload = {"texto": texto, "imagen_url": sustituir_variables(nodo.get("imagen_url"), variables)}
        if botones:
            payload["opciones"] = botones
        eventos.append({"type": "mensaje_bot", "payload": payload})
        if texto:
            _guardar_mensaje(cur, conversacion_id, "bot", "texto", texto)
        if botones:
            _guardar_mensaje(cur, conversacion_id, "bot", "opciones", json.dumps(botones))
    return eventos


def _eventos_pdf_plan(cur, conversacion_id: int, variables: dict) -> list:
    """El PDF del plan del DNI (el elegido, si tiene varios) como archivo del chat (mismo evento que un archivo
    enviado por un asesor)."""
    ruta = planes.ruta_pdf(cur, (variables or {}).get("PLAN_DNI"), (variables or {}).get("PLAN_ID"))
    if not ruta:
        return []
    texto = "📄 Aquí tienes tu plan completo. Ábrelo cuando quieras para revisarlo con calma:"
    _guardar_mensaje(cur, conversacion_id, "bot", "texto", texto)
    cur.execute("""INSERT INTO mensajes (conversacion_id, emisor_tipo, tipo_contenido, contenido, enviado_en)
                   VALUES (%s, 'bot', 'archivo', %s, %s) RETURNING id""",
                (conversacion_id, ruta, datetime.now(LIMA_TZ)))
    mensaje_id = cur.fetchone()[0]
    return [{"type": "mensaje_bot", "payload": {"texto": texto}},
            {"type": "archivo_asesor", "payload": {"ruta": ruta, "mensaje_id": mensaje_id}}]


def _botones_seguimiento_ia(temas: list) -> list:
    """Botones que acompañan cada respuesta del agente (solo si el nodo tiene temas configurados)."""
    if not temas:
        return []
    return [{"id": ID_IA_TEMAS, "label": "📚 Ver temas"},
            {"id": ID_IA_ASESOR, "label": "👩‍💼 Hablar con un asesor"},
            {"id": ID_IA_MENU, "label": "🏠 Menú principal"}]


def _celular_para_agente(conversacion_id: int, variables: dict) -> str:
    """Celular 51XXXXXXXXX de la sesión (variable CELULAR o, si falta, el guardado del usuario)."""
    crudo = (variables or {}).get("CELULAR")
    if not crudo:
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT u.telefono FROM conversaciones c JOIN usuarios_webchat u ON u.id = c.usuario_id
                       WHERE c.id = %s""", (conversacion_id,))
                fila = cur.fetchone()
                crudo = fila[0] if fila else None
        finally:
            release_connection(conn)
    digitos = "".join(ch for ch in str(crudo or "") if ch.isdigit())
    if len(digitos) == 9:
        digitos = "51" + digitos
    return digitos if len(digitos) >= 11 else ""


def _excede_tope_ia(conversacion_id: int) -> bool:
    ahora = datetime.now().timestamp()
    recientes = [t for t in _consultas_ia.get(conversacion_id, []) if ahora - t < VENTANA_CONSULTAS_IA]
    if len(recientes) >= MAX_CONSULTAS_IA:
        _consultas_ia[conversacion_id] = recientes
        return True
    recientes.append(ahora)
    _consultas_ia[conversacion_id] = recientes
    if len(_consultas_ia) > 5000:   # limpieza sencilla para no crecer sin límite
        for k in [k for k, v in _consultas_ia.items() if not v or ahora - v[-1] > VENTANA_CONSULTAS_IA]:
            _consultas_ia.pop(k, None)
    return False


def _pregunta_de_boton_ia(temas: list, opcion_id: str):
    """(label, pregunta) si opcion_id es ia_q:<n>:<m> válido; si no, None."""
    m = re.fullmatch(r"ia_q:(\d+):(\d+)", opcion_id or "")
    if not m:
        return None
    try:
        p = temas[int(m.group(1))]["preguntas"][int(m.group(2))]
        return p["label"], (p.get("pregunta") or p["label"])
    except (IndexError, KeyError, TypeError):
        return None


def _turno_ia(conversacion_id: int, turno: "_TurnoIA", texto, opcion_id, archivo_url, valores) -> list:
    """Un turno del bucle con el agente de IA: guarda lo que escribió la persona (o la pregunta del
    botón que tocó), le pregunta al agente y muestra su respuesta. NO cambia de nodo (se sale con
    "menu" o con el botón de menú)."""
    temas = turno.temas
    texto = (texto or "").strip()

    # --- Carta de tarifas: preguntas sugeridas, ver la carta y preguntas libres (cartas_tarifas.py) ------------
    if turno.fuente == "carta":
        eventos_carta = _turno_carta(conversacion_id, turno, texto, opcion_id, archivo_url)
        if eventos_carta is not None:
            return eventos_carta
        # None: "Hablar con un asesor" (lo atiende el código de abajo, igual que en Sofi)

    # --- Plan de salud con varios planes: elegir / cambiar de plan (no llama a la IA) ---------------
    if turno.fuente == "plan" and not texto and opcion_id and (
            opcion_id.startswith(ID_PLAN_ELEGIR) or opcion_id == ID_PLAN_CAMBIAR):
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                variables = dict(turno.variables)
                vigentes, _actual = _plan_elegido(cur, variables)
                elegido = next((p for p in vigentes if f"{ID_PLAN_ELEGIR}{p[0]}" == opcion_id), None)
                if elegido:
                    _guardar_mensaje(cur, conversacion_id, "usuario", "texto", "📋 " + elegido[1])
                    eventos = _bienvenida_plan(cur, conversacion_id, _obtener_nodo(cur, turno.nodo_codigo),
                                               variables, elegido)
                else:
                    _guardar_mensaje(cur, conversacion_id, "usuario", "texto", "🔀 Cambiar de plan")
                    variables.pop("PLAN_ID", None)
                    eventos = (_eventos_elegir_plan(cur, conversacion_id, vigentes) if len(vigentes) > 1 else
                               [{"type": "mensaje_bot", "payload": {
                                   "texto": "Ahora tienes un solo plan cargado. Pregúntame lo que necesites 😊"}}])
                    if len(vigentes) == 1:
                        variables["PLAN_ID"] = vigentes[0][0]
                _guardar_estado(cur, conversacion_id, turno.nodo_codigo, variables)
            conn.commit()
        finally:
            release_connection(conn)
        return eventos

    # --- Plan de salud: "📄 Ver mi plan" manda el PDF (no llama a la IA) ----------------------------
    if turno.fuente == "plan" and not texto and opcion_id == ID_PLAN_PDF:
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                _guardar_mensaje(cur, conversacion_id, "usuario", "texto", "📄 Ver mi plan")
                eventos = _eventos_pdf_plan(cur, conversacion_id, turno.variables)
            conn.commit()
        finally:
            release_connection(conn)
        return eventos or [{"type": "mensaje_bot", "payload": {"texto": "No encontré el PDF de tu plan 😕"}}]

    # --- Botones de temas: no llaman al agente ---------------------------------------------------
    if not texto and opcion_id:
        if opcion_id == ID_IA_TEMAS:
            return _responder_con_botones_ia(conversacion_id, "📚 Ver temas", "¿Sobre qué tema quieres saber? 👇",
                                             _botones_temas_ia(temas, con_plan=turno.fuente != "plan"
                                                               and turno.nodo_codigo == NODO_SOFI))
        if opcion_id in (ID_IA_PLAN, ID_IA_SOFI):
            # 📋 Mi plan (desde Sofi): si ya consultó un plan en esta conversación, directo a ese plan; si no,
            # el flujo del plan pide el DNI del afiliado (puede ser de un familiar).
            # 🤖 Otras consultas a Sofi (desde el plan): vuelve a Sofi general.
            etiqueta = "📋 Mi plan: copagos y coberturas" if opcion_id == ID_IA_PLAN else "🤖 Otras consultas a Sofi"
            conn = get_connection()
            try:
                with conn.cursor() as cur:
                    _guardar_mensaje(cur, conversacion_id, "usuario", "texto", etiqueta)
                conn.commit()
            finally:
                release_connection(conn)
            if opcion_id == ID_IA_SOFI:
                eventos = entrar_a_nodo(conversacion_id, NODO_SOFI)
            elif planes.normalizar_dni(turno.variables.get("PLAN_DNI")):
                eventos = entrar_a_nodo(conversacion_id, NODO_PLAN_BUSCA)
            else:
                eventos = entrar_a_nodo(conversacion_id, NODO_PLAN_INICIO)
            return eventos or [{"type": "mensaje_bot", "payload": {
                "texto": "Esa opción no está disponible en este momento 😕 Escribe *menu* para volver al menú principal."}}]
        if opcion_id == ID_IA_ASESOR:
            conn = get_connection()
            try:
                with conn.cursor() as cur:
                    _guardar_mensaje(cur, conversacion_id, "usuario", "texto", "👩‍💼 Hablar con un asesor")
                conn.commit()
            finally:
                release_connection(conn)
            # Ya conversó con Sofi: el flujo de asesor no vuelve a pasar su consulta por Sofi (SOFI_YA_INTENTO).
            eventos = entrar_a_nodo(conversacion_id, NODO_ASESOR_IA, {"SOFI_YA_INTENTO": "si"})
            if eventos is None:   # el nodo no existe en esta base: se orienta a la persona
                return _responder_con_botones_ia(
                    conversacion_id, None,
                    "Para hablar con un asesor escribe *menu* y elige *Hablar c/ asesor* 😊", [])
            return eventos
        m = re.fullmatch(r"ia_t:(\d+)", opcion_id)
        if m and int(m.group(1)) < len(temas) and temas[int(m.group(1))].get("nodo"):
            tema = temas[int(m.group(1))]
            conn = get_connection()
            try:
                with conn.cursor() as cur:
                    _guardar_mensaje(cur, conversacion_id, "usuario", "texto", tema["label"])
                conn.commit()
            finally:
                release_connection(conn)
            # VOLVER_A_SOFI: al terminar ese paso (consultas_info_fin) vuelve a Sofi en vez de despedirse.
            eventos = entrar_a_nodo(conversacion_id, tema["nodo"],
                                    {"VOLVER_A_SOFI": "si"} if turno.nodo_codigo == NODO_SOFI else None)
            return eventos or [{"type": "mensaje_bot", "payload": {
                "texto": "Esa opción no está disponible en este momento 😕 Escribe *menu* para volver al menú principal."}}]
        if m and int(m.group(1)) < len(temas):
            tema = temas[int(m.group(1))]
            botones = [{"id": f"ia_q:{m.group(1)}:{j}", "label": p["label"]} for j, p in enumerate(tema["preguntas"])]
            botones.append({"id": ID_IA_TEMAS, "label": "← Temas"})
            return _responder_con_botones_ia(conversacion_id, tema["label"],
                                             "Elige una pregunta, o escribe la tuya 👇", botones)
        elegida = _pregunta_de_boton_ia(temas, opcion_id)
        if elegida:
            texto = elegida[1]      # la pregunta completa va al agente
        else:
            return []               # botón viejo o desconocido: se ignora

    if not texto:
        if archivo_url:
            return [{"type": "mensaje_bot", "payload": {
                "texto": "Por ahora solo puedo leer mensajes de texto. Cuéntame tu consulta "
                         "escribiéndola, o escribe *menu* para volver al menú principal."}}]
        return []   # formulario viejo en pantalla: se ignora
    es_plan = turno.fuente == "plan"
    vigentes, elegido = [], None
    if es_plan:
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                vigentes, elegido = _plan_elegido(cur, turno.variables)
            conn.commit()
        finally:
            release_connection(conn)
        if elegido is None and len(vigentes) > 1:
            # Varios planes y todavía no eligió: primero que elija (su pregunta queda guardada en el chat).
            return _responder_con_botones_ia(
                conversacion_id, texto, "Para responderte bien, primero elige sobre cuál de tus planes es tu "
                "pregunta 👇 (luego vuelve a escribirla)", _botones_elegir_plan(vigentes))
    # Sofi general: ¿es una pregunta de su plan y conocemos un DNI con plan cargado? Se responde con su plan; si el
    # plan no lo dice, responde Sofi general (con "📋 Responder con mi plan" si la pregunta era del plan).
    plan_auto, sugerir_plan = None, False
    if not es_plan and turno.nodo_codigo == NODO_SOFI and _es_pregunta_de_plan(texto):
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                dni_plan = _plan_para_pregunta(cur, conversacion_id, turno.variables, texto)
            conn.commit()
        finally:
            release_connection(conn)
        plan_auto = _respuesta_con_plan(conversacion_id, dni_plan, texto)
        sugerir_plan = not plan_auto
    celular = "" if (es_plan or plan_auto) else _celular_para_agente(conversacion_id, turno.variables)
    if not es_plan and not plan_auto and not celular:
        return [{"type": "mensaje_bot", "payload": {
            "texto": "Necesito tu número de celular para ayudarte. Escribe *menu* para volver al menú principal."}}]

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            _guardar_mensaje(cur, conversacion_id, "usuario", "texto", texto)
        conn.commit()
    finally:
        release_connection(conn)

    if _excede_tope_ia(conversacion_id):
        aviso = ("Estás enviando muchas consultas seguidas 😅 Dame un momento y vuelve a intentarlo, "
                 "o toca *Hablar con un asesor* para que te atienda una persona.")
        botones = _botones_seguimiento_ia(temas)
        return [{"type": "mensaje_bot", "payload": {"texto": aviso, **({"opciones": botones} if botones else {})}}]

    if es_plan:
        # IA con el plan de salud del DNI (Gemini). Responde solo con lo que dice el plan.
        respuesta = planes.responder(conversacion_id, turno.variables.get("PLAN_DNI"), texto,
                                     elegido[0] if elegido else None)
    elif plan_auto:
        respuesta = plan_auto
    else:
        resultado = API_HANDLERS["consulta_agente_ia"]({"pregunta": texto, "celular": celular}, turno.variables)
        respuesta = ((resultado or {}).get("response") or {}).get("respuesta") or ""
    if not respuesta:
        from api_handlers import MENSAJE_RESPALDO_IA
        respuesta = MENSAJE_RESPALDO_IA

    botones = _botones_seguimiento_ia(temas)
    if es_plan and botones:
        botones = ([{"id": ID_PLAN_PDF, "label": "📄 Ver mi plan"}]
                   + ([{"id": ID_PLAN_CAMBIAR, "label": "🔀 Cambiar de plan"}] if len(vigentes) > 1 else [])
                   + [{"id": ID_IA_SOFI, "label": "🤖 Otras consultas a Sofi"}]
                   + botones)
    elif plan_auto and botones:
        botones = [{"id": ID_IA_PLAN, "label": "📋 Seguir con mi plan"}] + botones
    elif sugerir_plan and botones:
        botones = [{"id": ID_IA_PLAN, "label": "📋 Responder con mi plan"}] + botones
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            _guardar_mensaje(cur, conversacion_id, "bot", "texto", respuesta)
            if botones:
                _guardar_mensaje(cur, conversacion_id, "bot", "opciones", json.dumps(botones))
        conn.commit()
    finally:
        release_connection(conn)
    payload = {"texto": respuesta}
    if botones:
        payload["opciones"] = botones
    return [{"type": "mensaje_bot", "payload": payload}]


# ---------------------------------------------------------------------------
# Carta de tarifas ("Tarifas 2027"): nodo conversacion_ia con accion_config
#   {"fuente": "carta", "anio": 2027, "preguntas": [{"label": "📝 Resumen de mi carta", "pregunta": "..."}]}
# Botones: carta_q:<n> (pregunta sugerida), carta_pdf (ver la carta), ia_asesor, ia_menu.
# ---------------------------------------------------------------------------
ID_CARTA_PDF = "carta_pdf"
_PREGUNTAS_CARTA_POR_DEFECTO = [
    {"label": "📝 Resumen de mi carta", "pregunta": "Hazme un resumen sencillo de mi carta."},
    {"label": "📈 Explícame mi incremento",
     "pregunta": "Explícame mi incremento: cuánto pagaba, cuánto pagaré, la diferencia y el porcentaje."},
    {"label": "🔄 ¿Qué cambió?", "pregunta": "¿Qué cambió en mi plan o en mis condiciones según la carta?"},
]


def _preguntas_carta(config: dict) -> list:
    preguntas = (config or {}).get("preguntas")
    if not isinstance(preguntas, list):
        return _PREGUNTAS_CARTA_POR_DEFECTO
    return [p for p in preguntas if isinstance(p, dict) and p.get("label")]


def _botones_carta(config: dict) -> list:
    botones = [{"id": f"carta_q:{i}", "label": p["label"]} for i, p in enumerate(_preguntas_carta(config))]
    return botones + [{"id": ID_CARTA_PDF, "label": "📄 Ver mi carta"},
                      {"id": ID_IA_ASESOR, "label": "👩‍💼 Hablar con un asesor"},
                      {"id": ID_IA_MENU, "label": "🏠 Menú principal"}]


MAX_INTENTOS_DOC_CARTA = 3     # documentos que se pueden probar por conversación (evita recorrer DNI ajenos)


def _botones_sin_carta() -> list:
    return [{"id": ID_IA_ASESOR, "label": "👩‍💼 Hablar con un asesor"},
            {"id": ID_IA_MENU, "label": "🏠 Menú principal"}]


def _pedir_doc_carta(cur, conversacion_id: int, variables: dict, anio: int, texto: str = None) -> list:
    """Sin documento con carta: se le pide el DNI/CE del titular (como en Tarifas 2026)."""
    variables["CARTA_PIDE_DOC"] = "si"
    texto = texto or (f"📄 *Tarifas {anio}*\n\nPara mostrarte tu carta, escríbeme el *DNI o CE del titular* del "
                      "contrato 👇")
    botones = _botones_sin_carta()
    _guardar_mensaje(cur, conversacion_id, "bot", "texto", texto)
    _guardar_mensaje(cur, conversacion_id, "bot", "opciones", json.dumps(botones))
    return [{"type": "mensaje_bot", "payload": {"texto": texto, "opciones": botones}}]


def _texto_sin_carta(anio: int) -> str:
    return (f"No encontré una carta de *Tarifas {anio}* para el documento que nos indicaste 😕 "
            "Si crees que es un error, toca *👩‍💼 Hablar con un asesor*.")


def _eventos_pdf_carta(cur, conversacion_id: int, documento: str, anio: int) -> list:
    """La(s) carta(s) del documento como archivo del chat (mismo evento que un archivo enviado por un asesor)."""
    cartas = cartas_tarifas.cartas_de(cur, documento, anio)
    if not cartas:
        return []
    texto = (f"📄 Aquí tienes tu carta de *Tarifas {anio}*. Ábrela cuando quieras para revisarla con calma:"
             if len(cartas) == 1 else
             f"📄 Aquí tienes tus {len(cartas)} cartas de *Tarifas {anio}*. Ábrelas cuando quieras:")
    _guardar_mensaje(cur, conversacion_id, "bot", "texto", texto)
    eventos = [{"type": "mensaje_bot", "payload": {"texto": texto}}]
    for _cid, ruta, _archivo in cartas:
        cur.execute("""INSERT INTO mensajes (conversacion_id, emisor_tipo, tipo_contenido, contenido, enviado_en)
                       VALUES (%s, 'bot', 'archivo', %s, %s) RETURNING id""",
                    (conversacion_id, ruta, datetime.now(LIMA_TZ)))
        eventos.append({"type": "archivo_asesor", "payload": {"ruta": ruta, "mensaje_id": cur.fetchone()[0]}})
    return eventos


def _bienvenida_carta(cur, conversacion_id: int, nodo: dict, variables: dict) -> list:
    config = nodo["accion_config"] or {}
    anio = cartas_tarifas.anio_de(config.get("anio"))
    documento = cartas_tarifas.documento_con_carta(cur, conversacion_id, variables, anio)
    if not documento:
        if int(variables.get("CARTA_INTENTOS") or 0) >= MAX_INTENTOS_DOC_CARTA:
            texto = _texto_sin_carta(anio)
            _guardar_mensaje(cur, conversacion_id, "bot", "texto", texto)
            _guardar_mensaje(cur, conversacion_id, "bot", "opciones", json.dumps(_botones_sin_carta()))
            return [{"type": "mensaje_bot", "payload": {"texto": texto, "opciones": _botones_sin_carta()}}]
        return _pedir_doc_carta(cur, conversacion_id, variables, anio)
    variables.pop("CARTA_PIDE_DOC", None)
    variables["CARTA_DOC"] = documento
    variables["CARTA_ANIO"] = anio
    cartas_tarifas.preparar_en_segundo_plano(documento, anio)   # la IA lee la carta mientras tanto
    eventos = _eventos_pdf_carta(cur, conversacion_id, documento, anio)
    texto = sustituir_variables(nodo["texto"] or "", variables) or (
        f"Puedo ayudarte a entender tu carta de *Tarifas {anio}* 😊 Elige una opción o escríbeme tu pregunta 👇")
    botones = _botones_carta(config)
    _guardar_mensaje(cur, conversacion_id, "bot", "texto", texto)
    _guardar_mensaje(cur, conversacion_id, "bot", "opciones", json.dumps(botones))
    eventos.append({"type": "mensaje_bot", "payload": {
        "texto": texto, "opciones": botones, "imagen_url": sustituir_variables(nodo.get("imagen_url"), variables)}})
    return eventos


def _recibir_doc_carta(conversacion_id: int, turno: "_TurnoIA", texto: str, anio: int) -> list:
    """El cliente escribió el DNI/CE: si tiene carta, se la muestra; si no, puede probar otro (hasta
    MAX_INTENTOS_DOC_CARTA por conversación)."""
    variables = turno.variables
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            _guardar_mensaje(cur, conversacion_id, "usuario", "texto", texto)
            documento = cartas_tarifas.normalizar_doc(texto)
            if not documento or not re.fullmatch(r"[\s\d.\-A-Za-z]{6,20}", texto.strip()):
                eventos = _pedir_doc_carta(cur, conversacion_id, variables, anio,
                                           "Ese documento no parece válido 🤔 Escríbelo solo con números "
                                           "(DNI de 8 dígitos o tu CE), por favor 👇")
            elif cartas_tarifas.cartas_de(cur, documento, anio):
                variables["CARTA_DOC"] = documento
                eventos = _bienvenida_carta(cur, conversacion_id, _obtener_nodo(cur, turno.nodo_codigo), variables)
            else:
                intentos = int(variables.get("CARTA_INTENTOS") or 0) + 1
                variables["CARTA_INTENTOS"] = intentos
                if intentos >= MAX_INTENTOS_DOC_CARTA:
                    variables.pop("CARTA_PIDE_DOC", None)
                    texto_bot = _texto_sin_carta(anio)
                    _guardar_mensaje(cur, conversacion_id, "bot", "texto", texto_bot)
                    _guardar_mensaje(cur, conversacion_id, "bot", "opciones", json.dumps(_botones_sin_carta()))
                    eventos = [{"type": "mensaje_bot", "payload": {"texto": texto_bot,
                                                                   "opciones": _botones_sin_carta()}}]
                else:
                    eventos = _pedir_doc_carta(
                        cur, conversacion_id, variables, anio,
                        f"No encontré una carta de *Tarifas {anio}* para el documento *{documento}* 😕 Revisa que "
                        "sea el DNI o CE del *titular* del contrato y escríbelo de nuevo, o toca *👩‍💼 Hablar con "
                        "un asesor*.")
            _guardar_estado(cur, conversacion_id, turno.nodo_codigo, variables)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        release_connection(conn)
    return eventos


def _turno_carta(conversacion_id: int, turno: "_TurnoIA", texto: str, opcion_id, archivo_url):
    """Un turno en la carta de tarifas. None = lo atiende el código general (Hablar con un asesor)."""
    config = turno.config
    anio = cartas_tarifas.anio_de(config.get("anio") or turno.variables.get("CARTA_ANIO"))
    documento = cartas_tarifas.normalizar_doc(turno.variables.get("CARTA_DOC"))
    botones = _botones_carta(config)

    # Esperando el DNI/CE del titular (no había un documento con carta en la conversación)
    if turno.variables.get("CARTA_PIDE_DOC") == "si" and texto:
        return _recibir_doc_carta(conversacion_id, turno, texto, anio)

    if not texto and opcion_id:
        if opcion_id == ID_IA_ASESOR:
            return None
        if opcion_id == ID_CARTA_PDF:
            conn = get_connection()
            try:
                with conn.cursor() as cur:
                    _guardar_mensaje(cur, conversacion_id, "usuario", "boton_click", "📄 Ver mi carta")
                    eventos = _eventos_pdf_carta(cur, conversacion_id, documento, anio) if documento else []
                conn.commit()
            finally:
                release_connection(conn)
            return eventos or [{"type": "mensaje_bot", "payload": {"texto": _texto_sin_carta(anio)}}]
        m = re.fullmatch(r"carta_q:(\d+)", opcion_id)
        preguntas = _preguntas_carta(config)
        if not m or int(m.group(1)) >= len(preguntas):
            return []               # botón viejo o desconocido: se ignora
        p = preguntas[int(m.group(1))]
        texto = (p.get("pregunta") or p["label"]).strip()
        etiqueta_boton = p["label"]     # se guarda como clic (dashboard: "Opciones del menú más tocadas")
    else:
        etiqueta_boton = None

    if not texto:
        if archivo_url:
            return [{"type": "mensaje_bot", "payload": {
                "texto": "Por ahora solo puedo leer mensajes de texto. Escríbeme tu pregunta sobre tu carta 😊",
                "opciones": botones}}]
        return []
    if not documento:
        return _responder_con_botones_ia(conversacion_id, texto, _texto_sin_carta(anio), [
            {"id": ID_IA_ASESOR, "label": "👩‍💼 Hablar con un asesor"},
            {"id": ID_IA_MENU, "label": "🏠 Menú principal"}])

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            _guardar_mensaje(cur, conversacion_id, "usuario", "boton_click" if etiqueta_boton else "texto",
                             etiqueta_boton or texto)
        conn.commit()
    finally:
        release_connection(conn)

    if _excede_tope_ia(conversacion_id):
        respuesta = ("Estás enviando muchas consultas seguidas 😅 Dame un momento y vuelve a intentarlo, "
                     "o toca *Hablar con un asesor* para que te atienda una persona.")
    else:
        # Gemini (puede tardar unos segundos): sin una conexión del pool tomada.
        respuesta = cartas_tarifas.responder(conversacion_id, documento, anio, texto)

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            _guardar_mensaje(cur, conversacion_id, "bot", "texto", respuesta)
            _guardar_mensaje(cur, conversacion_id, "bot", "opciones", json.dumps(botones))
        conn.commit()
    finally:
        release_connection(conn)
    return [{"type": "mensaje_bot", "payload": {"texto": respuesta, "opciones": botones}}]


def _responder_con_botones_ia(conversacion_id: int, etiqueta_usuario: str, texto: str, botones: list) -> list:
    """Respuesta fija con botones (sin agente). Guarda el clic de la persona y el mensaje del bot."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            if etiqueta_usuario:
                _guardar_mensaje(cur, conversacion_id, "usuario", "texto", etiqueta_usuario)
            _guardar_mensaje(cur, conversacion_id, "bot", "texto", texto)
            if botones:
                _guardar_mensaje(cur, conversacion_id, "bot", "opciones", json.dumps(botones))
        conn.commit()
    finally:
        release_connection(conn)
    payload = {"texto": texto}
    if botones:
        payload["opciones"] = botones
    return [{"type": "mensaje_bot", "payload": payload}]


def _recibir_entrada_usuario_arbol(conversacion_id: int, texto: str = None,
                                    opcion_id: str = None, archivo_url: str = None,
                                    archivo_ruta: str = None, valores: dict = None,
                                    ubicacion: dict = None, ubicacion_error: str = None):
    """Procesa la entrada contra el árbol de bot_menus (todo lo que no es el nodo de IA)."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            estado = _obtener_conversacion(cur, conversacion_id)
            nodo = _obtener_nodo(cur, estado["nodo_actual"])
            variables = estado["variables_sesion"]

            if nodo is None:
                return [{"type": "mensaje_bot", "payload": {
                    "texto": "Escribe 'menu' para iniciar."}}]

            if nodo["tipo"] == "conversacion_ia":
                return _TurnoIA(nodo["codigo"], variables, _temas_ia(nodo),
                                (nodo["accion_config"] or {}).get("fuente"), nodo["accion_config"] or {})

            if nodo["tipo"] == "captura_dato":
                validacion = nodo["validacion"] or {}
                variable_nombre = validacion.get("variable")
                tipo_campo = validacion.get("tipo")
                if nodo["codigo"] == "webchat_pide_celular":
                    tipo_campo = "telefono_pe"      # este nodo SIEMPRE valida como celular peruano
                valor = archivo_url if tipo_campo in ("imagen", "ubicacion") else texto

                if tipo_campo == "imagen" and validacion.get("multiple") and variable_nombre:
                    respuesta_multiple = _captura_varias_imagenes(cur, conversacion_id, nodo, validacion, variables,
                                                                  texto, opcion_id, archivo_url, archivo_ruta)
                    if respuesta_multiple is not None:      # sigue esperando más imágenes (o una respuesta)
                        _guardar_estado(cur, conversacion_id, nodo["codigo"], variables)
                        conn.commit()
                        return respuesta_multiple
                    eventos = _avanzar(cur, conversacion_id, nodo["siguiente_codigo"], variables)
                    conn.commit()
                    return eventos

                # Números (celular u otro): deja solo dígitos — borra espacios,
                # guiones, paréntesis, "+", etc. antes de guardar. Exige mínimo
                # 6 dígitos porque está pensado para celulares/teléfonos.
                if tipo_campo in ("numero", "telefono") and valor:
                    valor = "".join(c for c in valor if c.isdigit())
                    if len(valor) < 6:
                        return [{"type": "mensaje_bot", "payload": {
                            "texto": "Ese número no parece válido. Escríbelo solo con dígitos, "
                                     "sin letras (ejemplo: 987654321)."}}]

                # Celular peruano (ej. webchat_pide_celular): a diferencia de
                # "numero"/"telefono" de arriba, acá NO se limpian espacios,
                # letras, guiones ni símbolos -- se rechaza directo si no
                # viene como puros dígitos, mínimo 9 (lo normal es 9, pero se
                # acepta más por si alguien ya escribe con código de país).
                # Evita que pasen números mal escritos que después fallen en
                # Danaconnect o sofi-apis.
                if tipo_campo == "telefono_pe" and valor:
                    valor_recortado = valor.strip()
                    # El mensaje del bot dice "con o sin +51": se acepta un "+"
                    # al inicio (se descarta); cualquier otro símbolo se sigue rechazando.
                    if valor_recortado.startswith("+"):
                        valor_recortado = valor_recortado[1:]
                    # Dic-2026: un cliente escribió 10 dígitos, se guardó tal cual y el SMS nunca llegó. Un celular
                    # peruano tiene 9 dígitos y empieza con 9 (con código de país: 51 + esos 9 = 11 dígitos).
                    if not (re.fullmatch(r"9\d{8}", valor_recortado) or re.fullmatch(r"519\d{8}", valor_recortado)):
                        return [{"type": "mensaje_bot", "payload": {
                            "texto": "Ese celular no parece válido 📱 Los celulares de Perú tienen 9 dígitos y "
                                     "empiezan con 9. Escríbelo solo con números, sin espacios ni guiones "
                                     "(ejemplo: 987654321)."}}]
                    # Sin código de país (9 dígitos) se le agrega "51", igual que hacía el flujo de WhatsApp.
                    valor = "51" + valor_recortado if len(valor_recortado) == 9 else valor_recortado

                # Código de contrato OPCIONAL (Trámites Administrativos > Reporte de Siniestralidad): si la persona no
                # lo recuerda escribe "omitir" (o "no", "no recuerdo"...) y sigue sin él.
                if tipo_campo == "contrato_opcional":
                    valor = (valor or "").strip()
                    if re.fullmatch(r"(?i)(omitir|omito|no|no lo s[eé]|no s[eé]|no recuerdo|no lo recuerdo|"
                                    r"no me acuerdo|ninguno|saltar|-)\.?", valor):
                        valor = ""
                    elif not re.fullmatch(r"[A-Za-z0-9 /\-.]{1,30}", valor):
                        return [{"type": "mensaje_bot", "payload": {
                            "texto": "Ese código no parece válido. Usa solo letras, números, guiones o barras "
                                     "(máximo 30 caracteres). Si no lo recuerdas, escribe *omitir*."}}]
                    else:
                        valor = valor.upper()

                # Número corto (ej. el número de un registro de una lista,
                # como "3" o "12" — NO un celular): también deja solo dígitos,
                # pero solo exige que no esté vacío, sin mínimo de 6.
                if tipo_campo == "numero_corto" and valor:
                    valor = "".join(c for c in valor if c.isdigit())
                    if len(valor) < 1:
                        return [{"type": "mensaje_bot", "payload": {
                            "texto": "Ese no es un número válido. Escribe solo el número "
                                     "correspondiente (ejemplo: 3)."}}]

                # Correo: valida formato básico con una expresión regular
                # antes de aceptarlo — si no calza, pide que lo reescriba.
                if tipo_campo == "correo" and valor:
                    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", valor.strip()):
                        return [{"type": "mensaje_bot", "payload": {
                            "texto": "Ese correo no parece válido. Escríbelo de nuevo "
                                     "(ejemplo: nombre@correo.com)."}}]
                    valor = valor.strip()

                # Nombres/apellidos: solo letras (con tildes/ñ), espacios,
                # apóstrofes y guiones — nada de dígitos ni otros símbolos.
                if tipo_campo in ("nombre", "apellido") and valor:
                    valor = valor.strip()
                    if not re.match(r"^[A-Za-zÁÉÍÓÚÑÜáéíóúñü'´\-\s]+$", valor):
                        return [{"type": "mensaje_bot", "payload": {
                            "texto": "Ese dato solo puede tener letras (sin números ni símbolos). "
                                     "Por favor, escríbelo de nuevo."}}]

                # Código de verificación SMS: solo dígitos, exactamente 6 —
                # si no calza, se pide de nuevo antes de siquiera comparar
                # contra el código enviado (eso lo hace el nodo accion_api
                # validar_sms_otp más adelante en el flujo).
                if tipo_campo == "codigo_sms" and valor:
                    valor = "".join(c for c in valor if c.isdigit())
                    if len(valor) != 6:
                        return [{"type": "mensaje_bot", "payload": {
                            "texto": "Ese código debe tener 6 dígitos. Ingresa el código que te llegó por SMS."}}]

                # Distrito: solo letras — nada de números. La validación de que
                # el distrito EXISTA en la base de datos ocurre más adelante
                # (nodo médico de resolución de distrito), que vuelve a pedirlo
                # si no encuentra coincidencias.
                if tipo_campo == "distrito" and valor:
                    valor = valor.strip()
                    if not re.match(r"^[A-Za-zÁÉÍÓÚÑÜáéíóúñü'´\-\s]+$", valor):
                        return [{"type": "mensaje_bot", "payload": {
                            "texto": "El distrito solo puede tener letras (sin números). "
                                     "Por favor, escríbelo de nuevo."}}]

                # Los archivos (imagen/ubicación) se guardan como tipo_contenido
                # 'archivo', NUNCA como 'texto' — si no, la ruta cruda del storage
                # queda guardada como si fuera un mensaje de texto normal y se
                # filtra al cliente cuando el widget reconstruye el historial
                # (el enmascarado de "📎 Archivo enviado" solo aplica a tipo 'archivo').
                #
                # Lo que se PERSISTE es la ruta cruda del objeto (archivo_ruta),
                # NUNCA la URL firmada (archivo_url) — una firmada guardada para
                # siempre queda inútil en cuanto expira (1 hora). archivo_url
                # sigue siendo el valor de la VARIABLE de sesión, porque el
                # próximo paso (accion_api → procesar_receta) sí necesita
                # descargar el archivo YA, con una firmada que todavía sirva.
                es_archivo = bool(archivo_url) and tipo_campo in ("imagen", "ubicacion")
                tipo_contenido_guardar = "archivo" if es_archivo else "texto"
                contenido_a_guardar = (archivo_ruta or archivo_url) if es_archivo else (texto or "")
                _guardar_mensaje(cur, conversacion_id, "usuario", tipo_contenido_guardar, contenido_a_guardar)
                variables[variable_nombre] = valor

                # Columnas seguras que un captura_dato puede pedir persistir en
                # usuarios_webchat (no cualquier nombre, por seguridad — whitelist).
                columna = validacion.get("guardar_en_usuario")
                if variable_nombre in ("DNI", "DOI") and valor and _DOC_VALIDO.fullmatch(str(valor).strip()):
                    # Documento de identidad: DNI y DOI son el mismo dato en
                    # distintos flujos -> se mantienen iguales, y se recuerda
                    # para la próxima vez que esta persona vuelva.
                    valor = str(valor).strip()
                    variables["DNI"] = valor
                    variables["DOI"] = valor
                    columna = "dni"
                if columna == "ruc" and valor and re.fullmatch(r"\d{11}", str(valor).strip()):
                    # Último RUC usado: se recuerda para ofrecerlo la próxima vez
                    # (nodos marcados con validacion.guardar_en_usuario = "ruc").
                    variables["RUC_RECORDADO"] = str(valor).strip()
                    _ejecutar_seguro(
                        cur,
                        "UPDATE usuarios_webchat SET ruc = %s "
                        "WHERE id = (SELECT usuario_id FROM conversaciones WHERE id = %s)",
                        (str(valor).strip(), conversacion_id),
                    )
                elif columna in ("nombre", "telefono", "dni"):
                    # 20/11: un texto de más de 150 caracteres en un nodo que guarda el nombre rompía el turno del
                    # bot (varchar(150)) y el cliente se quedaba sin respuesta: se recorta y, si igual falla, sigue.
                    _ejecutar_seguro(
                        cur,
                        f"UPDATE usuarios_webchat SET {columna} = %s "
                        "WHERE id = (SELECT usuario_id FROM conversaciones WHERE id = %s)",
                        (str(valor)[:150 if columna == "nombre" else 20], conversacion_id),
                    )
                    if columna == "telefono":
                        _hito(cur, conversacion_id, "celular_ingresado", nodo["codigo"])
                        # Número nuevo = todavía sin verificar (hasta que valide el código SMS).
                        _ejecutar_seguro(
                            cur,
                            "UPDATE usuarios_webchat SET verificado_en = NULL "
                            "WHERE id = (SELECT usuario_id FROM conversaciones WHERE id = %s)",
                            (conversacion_id,),
                        )

                nodo_siguiente = nodo["siguiente_codigo"]

            elif nodo["tipo"] == "captura_ubicacion":
                cfg = nodo["accion_config"] or {}
                if opcion_id == "ubic_cancelar":
                    _guardar_mensaje(cur, conversacion_id, "usuario", "boton_click", "🏠 Menú principal")
                    nodo_siguiente = cfg.get("cancelar_codigo") or "webchat_menu_principal"
                else:
                    clave_error = None
                    if ubicacion is not None:
                        lat, lng, precision, clave_error = _validar_ubicacion(ubicacion, cfg.get("solo_peru", True))
                        if clave_error is None:
                            # Las coordenadas son datos personales: viven en variables_sesion, no en el historial.
                            _guardar_mensaje(cur, conversacion_id, "usuario", "texto",
                                             "🗺️ Lugar elegido en el mapa" if (ubicacion or {}).get("origen") == "mapa"
                                             else "📍 Ubicación compartida")
                            variables[cfg.get("variable_lat") or "UBICACION_LAT"] = f"{lat:.6f}"
                            variables[cfg.get("variable_lng") or "UBICACION_LNG"] = f"{lng:.6f}"
                            variables[cfg.get("variable_precision") or "UBICACION_PRECISION"] = (
                                str(precision) if precision is not None else "")
                            if cfg.get("variable_origen"):   # "mapa" (pin movible) o "gps": la confirmación lo muestra
                                variables[cfg["variable_origen"]] = "mapa" if (ubicacion or {}).get("origen") == "mapa" else "gps"
                            nodo_siguiente = nodo["siguiente_codigo"]
                    elif ubicacion_error is not None:
                        clave_error = ubicacion_error if ubicacion_error in _MENSAJES_UBICACION else "no_disponible"
                    else:
                        clave_error = "texto"
                    if clave_error is not None:
                        # Mensaje claro + el botón de nuevo (reintento). Se guarda para que, si el widget
                        # se reconecta, el botón siga disponible.
                        botones = _botones_pedir_ubicacion(nodo)
                        mensaje = _MENSAJES_UBICACION[clave_error]
                        if clave_error == "texto" and cfg.get("modo") == "mapa":
                            mensaje = ("Para continuar necesito que marques el lugar 🗺️ Toca el botón *Elegir en el "
                                       "mapa* y confirma el pin.")
                        if clave_error == "texto" and texto:
                            _guardar_mensaje(cur, conversacion_id, "usuario", "texto", texto)
                        _guardar_mensaje(cur, conversacion_id, "bot", "texto", mensaje)
                        _guardar_mensaje(cur, conversacion_id, "bot", "opciones", json.dumps(botones))
                        conn.commit()
                        return [{"type": "mensaje_bot", "payload": {"texto": mensaje, "opciones": botones}}]

            elif nodo["tipo"] == "menu":
                if (nodo["accion_config"] or {}).get("opciones_dinamicas") == "direcciones_doi":
                    opciones = _construir_opciones_direcciones(variables, nodo["siguiente_codigo"])
                else:
                    opciones = nodo["opciones"] or []
                opcion = next((o for o in opciones if o.get("id") == opcion_id
                               or o.get("label") == texto), None)
                _guardar_mensaje(cur, conversacion_id, "usuario", "boton_click", texto or opcion_id or "")
                if opcion is None:
                    texto_opcion_invalida = (
                        supervisor.obtener_configuracion("mensaje_opcion_invalida")
                        or "No entendí esa opción, por favor elige una de la lista."
                    )
                    return [{"type": "mensaje_bot", "payload": {"texto": texto_opcion_invalida}}]
                guardar = opcion.get("guardar_variable")
                if guardar:
                    for g in (guardar if isinstance(guardar, list) else [guardar]):
                        variables[g["nombre"]] = g["valor"]
                if nodo["codigo"] in _NODOS_MENU_INICIAL:
                    _hito(cur, conversacion_id, "eligio_opcion", nodo["codigo"])
                nodo_siguiente = opcion["next_codigo"]

            elif nodo["tipo"] == "formulario":
                campos_formulario = nodo["campos"] or []
                # "valores" solo llega poblado cuando el widget manda
                # "formulario_completado" (el submit real del <form>). Si en
                # cambio llega texto suelto, un clic, etc. (por ejemplo porque
                # el formulario desapareció de pantalla tras una reconexión y
                # la persona escribió en la caja de texto normal), NO hay que
                # tratarlo como un envío válido — antes esto avanzaba el flujo
                # con todos los campos vacíos, sin validar nada.
                if valores is None:
                    return [{"type": "mostrar_formulario", "payload": {
                        "texto": "Por favor completa el formulario de arriba para continuar.",
                        "campos": campos_formulario}}]

                faltantes = [c.get("label") or c.get("variable") for c in campos_formulario
                             if c.get("obligatorio") and not str(valores.get(c.get("variable"), "")).strip()]
                if faltantes:
                    return [{"type": "mostrar_formulario", "payload": {
                        "texto": "Faltan completar campos obligatorios: " + ", ".join(faltantes),
                        "campos": campos_formulario}}]

                _guardar_mensaje(cur, conversacion_id, "usuario", "formulario", json.dumps(valores))
                variables.update(valores)
                nodo_siguiente = nodo["siguiente_codigo"]

            else:
                # el usuario escribió algo mientras el bot no esperaba input
                # (ej. mensaje suelto durante un accion_api en curso) — se ignora
                return []

            eventos = _avanzar(cur, conversacion_id, nodo_siguiente, variables)
        conn.commit()
        return eventos
    finally:
        release_connection(conn)
