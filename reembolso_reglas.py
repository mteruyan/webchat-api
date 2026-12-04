"""reembolso_reglas.py — Checklists por tipo de reembolso y reglas de negocio (Manual de Reembolso de Sanitas).

Fuente: "Guía de Reembolso Sanitas": págs. 4-7 (checklists por tipo) y pág. 9 (reglas de negocio).
Módulo puro (sin base de datos ni red): lo usan siniestralidad.py (servidor) y la página del cliente
(static/siniestralidad.html, a través de catalogo_publico()).

Tipos de reembolso (se pueden combinar en una misma solicitud):
  AMBULATORIO, MEDICAMENTOS, EXAMENES, REHABILITACION, HOSPITALIZACION, DOBLE_SEGURO,
  MONTURAS_CRISTALES (solicitud firmada por un oftalmólogo + orden médica + factura) y
  PLANTILLA_ORTOPEDICA (solo la solicitud y la factura)
Excepción: ODONTOLOGICO tiene otro formato (la hoja 2 la llena un odontólogo y lleva odontograma), por eso se presenta
SOLO, sin combinarse con los demás tipos. Según los tratamientos que el cliente declara se piden las placas
(radiografías) que indica el formato: obturación proximal, endodoncia, pulpectomía, radiografía facturada.

Dos clases de reglas, según lo acordado:
  1. BLOQUEOS (normalizar_declaracion): se validan con datos que declara el cliente (fechas, preguntas). Si fallan, la
     solicitud no se puede enviar:
       - plazo máximo de 90 días calendario desde la fecha de la atención;
       - receta u orden médica: vigencia de 7 días desde su emisión para su realización;
       - orden de terapia emitida por un terapista o tecnólogo médico: no es válida;
       - doble seguro: no se cubren atenciones mixtas (crédito y particular);
       - documentos obligatorios del checklist (faltantes()).
  2. OBSERVACIONES (evaluar_lecturas): lo que la IA lee de las fotos (factura a nombre de Sanitas, boleta, recibo
     de honorarios, firma y sello, CMP, CIE10, nombre del paciente, fechas...). No bloquean: quedan para el asesor.
"""

import re
import unicodedata
from datetime import date

RUC_SANITAS = "20523470761"
PLAZO_PRESENTACION_DIAS = 90
VIGENCIA_ORDEN_DIAS = 7
PAGO_DIAS_UTILES = 6
DESCUENTO_BOLETA_IGV = 18

# Condiciones de un documento dentro del checklist de un tipo
SI = True                  # obligatorio
NO = False                 # opcional
OBLIG_SI_CIRUGIA = "cirugia"          # se muestra siempre; obligatorio solo si hubo intervención quirúrgica
SOLO_SI_CIRUGIA = "solo_cirugia"      # solo se pide (y es obligatorio) si hubo intervención quirúrgica

TIPOS = {
    "AMBULATORIO": {"titulo": "Servicios médicos ambulatorios",
                    "ayuda": "Consulta médica ambulatoria."},
    "MEDICAMENTOS": {"titulo": "Medicamentos",
                     "ayuda": "Medicamentos recetados por tu médico."},
    "EXAMENES": {"titulo": "Procedimientos o exámenes auxiliares ambulatorios",
                 "ayuda": "Laboratorio, imágenes y otros procedimientos ordenados por tu médico."},
    "REHABILITACION": {"titulo": "Medicina física o rehabilitación",
                       "ayuda": "Terapias ordenadas por tu médico."},
    "HOSPITALIZACION": {"titulo": "Hospitalización",
                        "ayuda": "Estancia hospitalaria, con o sin cirugía."},
    "DOBLE_SEGURO": {"titulo": "Doble seguro",
                     "ayuda": "Tuviste cobertura de otra aseguradora o EPS por la misma atención."},
    "MONTURAS_CRISTALES": {"titulo": "Monturas y cristales",
                           "ayuda": "Lentes indicados por un médico oftalmólogo: se pide su hoja firmada, la orden "
                                    "médica y la factura."},
    "PLANTILLA_ORTOPEDICA": {"titulo": "Plantilla ortopédica",
                             "ayuda": "Solo necesitas la factura de la plantilla."},
    "ODONTOLOGICO": {"titulo": "Reembolso odontológico",
                     "ayuda": "Atención con tu odontólogo. Se presenta aparte de los demás tipos, y el beneficio "
                              "depende de tu plan de salud."},
}

# Tratamientos que el cliente declara en el reembolso odontológico. `docs`: lo que se pide por cada uno (las placas
# repetidas entre tratamientos se piden una sola vez). Fuente: formato "Solicitud de reembolso odontológico", pág. 2.
TRATAMIENTOS_ODONTO = {
    "RADIOGRAFIA": {"titulo": "Radiografía facturada",
                    "ayuda": "Si te cobraron una radiografía, adjuntaremos su factura original.",
                    "docs": [("factura_radiografia", True)]},
    "SELLANTES": {"titulo": "Sellantes",
                  "ayuda": "Por cada pieza tratada se paga el deducible de tu plan. Incluye profilaxis y/o flúor.",
                  "docs": []},
    "OBTURACION_PROXIMAL": {"titulo": "Obturaciones proximales (entre diente y diente)",
                            "ayuda": "Se pide la radiografía de antes del tratamiento.",
                            "docs": [("rx_antes", True)]},
    "ENDODONCIA": {"titulo": "Endodoncia",
                   "ayuda": "Se piden 3 placas: diagnóstico, conductometría y control.",
                   "docs": [("rx_diagnostico", True), ("rx_conductometria", True), ("rx_control", True)]},
    "PULPECTOMIA": {"titulo": "Pulpectomía",
                    "ayuda": "Se piden 2 placas: una de diagnóstico y otra de control.",
                    "docs": [("rx_diagnostico", True), ("rx_control", True)]},
    "PROFILAXIS": {"titulo": "Profilaxis y/o flúor",
                   "ayuda": "No se reembolsa por separado si también presentas sellantes.", "docs": []},
    "OTRO": {"titulo": "Otro tratamiento odontológico",
             "ayuda": "Consulta, restauración, extracción u otro.", "docs": []},
}

VARIANTES_DOBLE = {
    "AMB_CREDITO": "Atención ambulatoria por crédito de otra aseguradora",
    "HOSP_CREDITO": "Hospitalización por crédito de otra aseguradora",
    "OTRA_EPS": "Reembolso ya solicitado en otra EPS u otra aseguradora",
}
VARIANTES_CON_MIXTA = ("AMB_CREDITO", "HOSP_CREDITO")      # ahí se pregunta si la atención fue mixta

# Tipos que NO llevan la hoja del médico tratante (cada uno trae sus propios documentos).
SIN_HOJA_MEDICO = ("ODONTOLOGICO", "MONTURAS_CRISTALES", "PLANTILLA_ORTOPEDICA")

_RUC = f"Sanitas Perú S.A. (RUC {RUC_SANITAS})"
_FIRMA = "la firma y sello del médico con CMP"

# clave -> definición. El orden de este diccionario es el orden en que se piden y se arman en el PDF.
#   grupo:   'medico' | 'sustento' (se guarda en reembolso_comprobantes.categoria, que ya existe)
#   lectura: None | 'comprobante' | 'medico'  (qué lee la IA del archivo)
#   aceptados: tipos de comprobante esperados (solo lectura='comprobante')
DOCUMENTOS = {
    "medico": {"etiqueta": "Hoja del médico tratante", "grupo": "medico", "lectura": "medico", "maximo": 4,
               "ayuda": "La página 2 de la solicitud, llenada por tu médico: nombre del paciente, tiempo de enfermedad, "
                        "síntomas y diagnóstico, tratamiento e impresión diagnóstica, fecha de consulta, indicaciones, "
                        f"y {_FIRMA}."},
    "factura_consulta": {"etiqueta": "Factura o recibo de la consulta médica", "grupo": "sustento",
                         "lectura": "comprobante", "maximo": 6, "aceptados": ("FACTURA", "RECIBO"),
                         "ayuda": f"Factura original a nombre de {_RUC} o recibo por honorarios a nombre del paciente. "
                                  "Si tu médico realizó un procedimiento, debe detallar sus honorarios y el procedimiento "
                                  "de manera individual."},
    "receta": {"etiqueta": "Receta médica original", "grupo": "medico", "lectura": "medico", "maximo": 4,
               "ayuda": "Con los nombres de los medicamentos, la fecha de la consulta, los datos del paciente, "
                        f"el diagnóstico con CIE10, y {_FIRMA}."},
    "factura_medicamentos": {"etiqueta": "Factura de los medicamentos", "grupo": "sustento", "lectura": "comprobante",
                             "maximo": 10, "aceptados": ("FACTURA",),
                             "ayuda": f"Factura original a nombre de {_RUC}. No se aceptan recibos por honorarios, "
                                      "automedicación ni boletas de venta por medicamentos."},
    "orden_examenes": {"etiqueta": "Orden de exámenes auxiliares o procedimientos", "grupo": "medico",
                       "lectura": "medico", "maximo": 4,
                       "ayuda": "Con la fecha de la consulta, los datos del paciente, el diagnóstico con CIE10, "
                                f"y {_FIRMA}."},
    "resultados_examenes": {"etiqueta": "Resultados de los exámenes o procedimientos", "grupo": "sustento",
                            "lectura": None, "maximo": 15,
                            "ayuda": "En original o copia (imágenes, laboratorio, anatomía patológica, etc.)."},
    "factura_examenes": {"etiqueta": "Factura de los exámenes o procedimientos", "grupo": "sustento",
                         "lectura": "comprobante", "maximo": 10, "aceptados": ("FACTURA",),
                         "ayuda": f"Factura original a nombre de {_RUC}. El comprobante debe especificar el valor "
                                  "monetario de cada examen o procedimiento."},
    "orden_terapia": {"etiqueta": "Orden de terapia física o rehabilitación", "grupo": "medico",
                      "lectura": "medico", "maximo": 4,
                      "ayuda": "Con la fecha de la consulta, los datos del paciente, el diagnóstico con CIE10, "
                               f"y {_FIRMA}. No es válida si la ordena un terapista o tecnólogo médico."},
    "informe_terapia": {"etiqueta": "Informe médico final de terapias", "grupo": "medico", "lectura": "medico",
                        "maximo": 4,
                        "ayuda": "Debe indicar el tipo de terapia recibida y el cronograma de sesiones con las fechas "
                                 "de atención. No es válido si lo emite un terapista o tecnólogo médico."},
    "factura_terapia": {"etiqueta": "Factura de las terapias", "grupo": "sustento", "lectura": "comprobante",
                        "maximo": 10, "aceptados": ("FACTURA",),
                        "ayuda": f"Factura original a nombre de {_RUC}."},
    "epicrisis": {"etiqueta": "Epicrisis", "grupo": "medico", "lectura": None, "maximo": 4,
                  "ayuda": "Copia del documento emitido por la clínica que resume los datos médicos de ingreso, "
                           "evolución y alta del paciente."},
    "reporte_operatorio": {"etiqueta": "Reporte operatorio", "grupo": "medico", "lectura": None, "maximo": 4,
                           "ayuda": "Solo en caso de intervención quirúrgica."},
    "historia_clinica": {"etiqueta": "Historia clínica de la estancia hospitalaria", "grupo": "medico",
                         "lectura": None, "maximo": 10,
                         "ayuda": "Debe incluir los estudios realizados, la epicrisis, las interconsultas, etc."},
    "liquidacion_clinica": {"etiqueta": "Liquidación de la clínica", "grupo": "sustento", "lectura": None,
                            "maximo": 5, "ayuda": "Con el detalle por cada concepto y/o honorario."},
    "recibo_honorarios": {"etiqueta": "Recibos por honorarios", "grupo": "sustento", "lectura": "comprobante",
                          "maximo": 10, "aceptados": ("RECIBO",),
                          "ayuda": "A nombre del afiliado y detallados por cada médico, enfermera o especialista que "
                                   "intervino en el proceso operatorio."},
    "facturas_hospitalizacion": {"etiqueta": "Facturas de los gastos finales de la hospitalización",
                                 "grupo": "sustento", "lectura": "comprobante", "maximo": 15,
                                 "aceptados": ("FACTURA",),
                                 "ayuda": f"Facturas originales a nombre de {_RUC}."},
    "facturas_doble": {"etiqueta": "Facturas originales (doble seguro)", "grupo": "sustento",
                       "lectura": "comprobante", "maximo": 10, "aceptados": ("FACTURA",),
                       "ayuda": f"A nombre de {_RUC}. Deben precisar el tipo de pago realizado: si corresponde a "
                                "deducible y/o coaseguro, o el concepto respectivo."},
    "detalle_doble": {"etiqueta": "Detalle de medicamentos, exámenes y/o procedimientos", "grupo": "sustento",
                      "lectura": None, "maximo": 10, "ayuda": "El detalle que sustenta la factura."},
    "doc_primera_atencion": {"etiqueta": "Documento de la primera atención por la otra aseguradora",
                             "grupo": "sustento", "lectura": None, "maximo": 4,
                             "ayuda": "Un documento que indique que la primera atención fue registrada por la compañía "
                                      "de seguros (por ejemplo, la hoja de admisión de la clínica)."},
    "liquidacion_otra": {"etiqueta": "Liquidación del reembolso de la otra EPS o aseguradora", "grupo": "sustento",
                         "lectura": None, "maximo": 4, "ayuda": "La liquidación del reembolso que ya solicitaste."},
    "expediente_otra": {"etiqueta": "Copia del expediente completo", "grupo": "sustento", "lectura": None,
                        "maximo": 20,
                        "ayuda": "Copia de los recibos por honorarios, facturas, recetas y/u órdenes médicas. Si es "
                                 "necesario, te pediremos también la copia de la póliza de la otra compañía."},
    # --- Monturas y cristales / plantilla ortopédica ---
    "hoja_oftalmologo": {"etiqueta": "Solicitud de reembolso firmada por el médico oftalmólogo", "grupo": "medico",
                         "lectura": "medico", "maximo": 4,
                         "ayuda": "La página 2 de la solicitud, llenada por tu médico oftalmólogo: nombre del paciente, "
                                  f"diagnóstico, fecha de consulta, y {_FIRMA}."},
    "orden_lentes": {"etiqueta": "Orden médica de las monturas y cristales", "grupo": "medico", "lectura": "medico",
                     "maximo": 4,
                     "ayuda": "La orden del médico oftalmólogo con los datos del paciente, la medida o prescripción de "
                              f"los lentes, y {_FIRMA}."},
    "factura_lentes": {"etiqueta": "Factura de las monturas y cristales", "grupo": "sustento",
                       "lectura": "comprobante", "maximo": 6, "aceptados": ("FACTURA",),
                       "ayuda": f"Factura original a nombre de {_RUC}."},
    "factura_plantilla": {"etiqueta": "Factura de la plantilla ortopédica", "grupo": "sustento",
                          "lectura": "comprobante", "maximo": 6, "aceptados": ("FACTURA",),
                          "ayuda": f"Factura original a nombre de {_RUC}."},
    # --- Reembolso odontológico ---
    "hoja_odontologica": {"etiqueta": "Hoja del odontólogo tratante (hoja 2)", "grupo": "medico", "lectura": "medico",
                          "maximo": 4,
                          "ayuda": "La página 2 de la solicitud odontológica, llenada por tu odontólogo: fecha de "
                                   "consulta, motivo, signos y síntomas, el odontograma con el tratamiento y el costo "
                                   "de cada pieza, diagnóstico, tratamiento ejecutado, costos, y su nombre, firma y sello."},
    "factura_odonto": {"etiqueta": "Factura o recibo de la atención odontológica", "grupo": "sustento",
                       "lectura": "comprobante", "maximo": 10, "aceptados": ("FACTURA", "RECIBO"),
                       "sello_cancelado": True,
                       "ayuda": f"Factura original a nombre de {_RUC} con el sello de «CANCELADO», o recibo por "
                                "honorarios a nombre del paciente."},
    "factura_radiografia": {"etiqueta": "Factura de la radiografía", "grupo": "sustento", "lectura": "comprobante",
                            "maximo": 4, "aceptados": ("FACTURA",), "sello_cancelado": True,
                            "ayuda": f"Factura original a nombre de {_RUC} con el sello de «CANCELADO». Si la "
                                     "radiografía está en la misma factura del tratamiento, súbela también aquí."},
    "rx_antes": {"etiqueta": "Radiografía antes del tratamiento", "grupo": "sustento", "lectura": None, "maximo": 6,
                 "ayuda": "La radiografía de antes de la obturación proximal."},
    "rx_diagnostico": {"etiqueta": "Radiografía de diagnóstico", "grupo": "sustento", "lectura": None, "maximo": 6,
                       "ayuda": "La placa de diagnóstico del tratamiento."},
    "rx_conductometria": {"etiqueta": "Radiografía de conductometría", "grupo": "sustento", "lectura": None,
                          "maximo": 6, "ayuda": "La placa de conductometría de la endodoncia."},
    "rx_control": {"etiqueta": "Radiografía de control", "grupo": "sustento", "lectura": None, "maximo": 6,
                   "ayuda": "La placa de control, al terminar el tratamiento."},
}

# Checklist de cada tipo (páginas 4-7 del manual). La hoja del médico ("medico") se pide siempre, aparte.
REQUISITOS = {
    "AMBULATORIO": [("factura_consulta", SI)],
    "MEDICAMENTOS": [("factura_consulta", SI), ("receta", SI), ("factura_medicamentos", SI)],
    "EXAMENES": [("factura_consulta", SI), ("orden_examenes", SI), ("resultados_examenes", SI),
                 ("factura_examenes", SI)],
    "REHABILITACION": [("factura_consulta", SI), ("orden_terapia", SI), ("informe_terapia", SI),
                       ("factura_terapia", SI)],
    "HOSPITALIZACION": [("epicrisis", SI), ("reporte_operatorio", SOLO_SI_CIRUGIA), ("historia_clinica", SI),
                        ("liquidacion_clinica", SI), ("resultados_examenes", SI),
                        ("recibo_honorarios", OBLIG_SI_CIRUGIA), ("facturas_hospitalizacion", SI)],
    # Odontológico: la hoja del odontólogo reemplaza a la hoja del médico; las placas dependen de los tratamientos.
    "ODONTOLOGICO": [("hoja_odontologica", SI), ("factura_odonto", SI)],
    # Monturas y cristales: la solicitud (hoja) firmada por el oftalmólogo, la orden médica y la factura.
    "MONTURAS_CRISTALES": [("hoja_oftalmologo", SI), ("orden_lentes", SI), ("factura_lentes", SI)],
    # Plantilla ortopédica: la solicitud (la que firma el cliente en el webchat) y la factura.
    "PLANTILLA_ORTOPEDICA": [("factura_plantilla", SI)],
}
REQUISITOS_DOBLE = {
    "AMB_CREDITO": [("facturas_doble", SI), ("detalle_doble", SI), ("doc_primera_atencion", SI)],
    "HOSP_CREDITO": [("facturas_doble", SI), ("epicrisis", SI), ("detalle_doble", SI)],
    "OTRA_EPS": [("liquidacion_otra", SI), ("expediente_otra", SI)],
}

# Tipos que se sustentan con una receta u orden médica con vigencia de 7 días: clave del bloque, documento, textos
ORDENES = {
    "MEDICAMENTOS": {"bloque": "medicamentos", "doc": "receta", "la_orden": "la receta",
                     "accion": "compraste los medicamentos"},
    "EXAMENES": {"bloque": "examenes", "doc": "orden_examenes", "la_orden": "la orden de exámenes",
                 "accion": "te hiciste los exámenes o procedimientos"},
    "REHABILITACION": {"bloque": "rehabilitacion", "doc": "orden_terapia", "la_orden": "la orden de terapia",
                       "accion": "empezaste las terapias"},
}

NOTAS = [
    "Los gastos de clínica, honorarios médicos, procedimientos, laboratorio, ecografía, radiología, resonancia, "
    "tomografía o gammagrafía se evalúan con base en el tarifario de Sanitas.",
    "El reembolso se paga en la misma moneda convenida en tu plan de salud.",
    "Todos los documentos deben estar escaneados o fotografiados de forma nítida, sin enmendaduras ni borrones.",
    "No se reembolsan procedimientos, medicamentos o exámenes que no guarden relación con el diagnóstico indicado "
    "en la solicitud.",
    f"Las recetas y órdenes médicas tienen {VIGENCIA_ORDEN_DIAS} días de vigencia para su realización, contados desde "
    "la fecha de emisión.",
    f"El plazo máximo para presentar el reembolso es de {PLAZO_PRESENTACION_DIAS} días calendario desde la fecha de "
    "la atención.",
    f"Las boletas se aceptan afectas al descuento del {DESCUENTO_BOLETA_IGV}% del IGV. Si presentas una factura "
    "manual, debes enviar el documento físico a la plataforma de Sanitas.",
    "Doble seguro: se reembolsan los deducibles y copagos al 100% y solo los gastos no cubiertos por la otra "
    "aseguradora, siempre que Sanitas tenga esas coberturas en tu plan y según el tarifario de reembolsos. No se "
    "cubren atenciones mixtas (crédito y particular).",
    f"Una vez que Sanitas recibe tus documentos completos, el plazo de pago es de {PAGO_DIAS_UTILES} días útiles "
    "(no aplica sábados, domingos ni feriados). Puede extenderse según la complejidad del requerimiento, y "
    "Auditoría Médica podría pedirte más información.",
    "Los documentos observados por Auditoría Médica se pueden reingresar con el informe del médico tratante y los "
    "documentos que sustenten el tratamiento, dentro de los plazos establecidos.",
    "Reembolso odontológico: el beneficio se realiza siempre que lo indique tu plan de salud contratado. Todas las "
    "facturas deben presentarse con el sello de «CANCELADO».",
    "Monturas y cristales: la solicitud debe estar firmada por un médico oftalmólogo, y debes adjuntar la orden médica "
    "y la factura. Plantilla ortopédica: la solicitud y la factura.",
    "El pago se hace únicamente por abono en la cuenta bancaria que ingreses en este formulario "
    "(no tiene ninguna comisión). Revisa bien tu número de cuenta y tu CCI.",
]


# ---------------------------------------------------------------------------
# Catálogo para la página del cliente
# ---------------------------------------------------------------------------
def catalogo_publico() -> dict:
    """Lo que necesita la página para armar el paso «Tipo de reembolso» y la lista de documentos."""
    return {
        "tipos": [{"clave": k, "titulo": v["titulo"], "ayuda": v["ayuda"]} for k, v in TIPOS.items()],
        "variantes": VARIANTES_DOBLE,
        "variantes_con_mixta": list(VARIANTES_CON_MIXTA),
        "documentos": {k: {"etiqueta": v["etiqueta"], "ayuda": v["ayuda"], "maximo": v["maximo"]}
                       for k, v in DOCUMENTOS.items()},
        "requisitos": {k: [[d, o] for d, o in v] for k, v in REQUISITOS.items()},
        "sin_hoja_medico": list(SIN_HOJA_MEDICO),
        "requisitos_doble": {k: [[d, o] for d, o in v] for k, v in REQUISITOS_DOBLE.items()},
        "tratamientos_odonto": {k: {"titulo": v["titulo"], "ayuda": v["ayuda"], "docs": [[d, o] for d, o in v["docs"]]}
                                for k, v in TRATAMIENTOS_ODONTO.items()},
        "ordenes": {k: {"bloque": v["bloque"], "la_orden": v["la_orden"], "accion": v["accion"]}
                    for k, v in ORDENES.items()},
        "plazo_dias": PLAZO_PRESENTACION_DIAS, "vigencia_orden_dias": VIGENCIA_ORDEN_DIAS,
        "pago_dias_utiles": PAGO_DIAS_UTILES, "ruc": RUC_SANITAS, "notas": NOTAS,
    }


def maximo_documento(doc: str) -> int:
    return DOCUMENTOS[doc]["maximo"] if doc in DOCUMENTOS else 0


def grupo_documento(doc: str) -> str:
    return DOCUMENTOS[doc]["grupo"] if doc in DOCUMENTOS else "sustento"


# ---------------------------------------------------------------------------
# Bloqueos: declaración del cliente
# ---------------------------------------------------------------------------
def _fecha(valor) -> date | None:
    v = str(valor or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
        return None
    try:
        return date.fromisoformat(v)
    except ValueError:
        return None


def normalizar_declaracion(f, hoy: date) -> tuple[dict | None, str]:
    """Valida lo que el cliente declara en el paso «Tipo de reembolso». Devuelve (declaración limpia, "") o
    (None, motivo). Todos los motivos son bloqueos: el cliente no puede enviar la solicitud."""
    if not isinstance(f, dict):
        return None, "Esta solicitud se actualizó. Recarga la página para continuar."
    entrada = f.get("tipos")
    if not isinstance(entrada, list) or not entrada:
        return None, "Elige al menos un tipo de reembolso."
    pedidos = set()
    for t in entrada:
        clave = str(t or "").upper()
        if clave not in TIPOS:
            return None, "Hay un tipo de reembolso que no es válido."
        pedidos.add(clave)
    tipos = [t for t in TIPOS if t in pedidos]
    if "ODONTOLOGICO" in pedidos and len(pedidos) > 1:
        return None, ("El reembolso odontológico se presenta aparte, con su propio formato. Envía una solicitud para "
                      "el reembolso odontológico y otra para los demás tipos.")

    atencion = _fecha(f.get("fecha_atencion"))
    if not atencion:
        return None, "Indica la fecha de la atención."
    if atencion > hoy:
        return None, "La fecha de la atención no puede ser futura."
    dias = (hoy - atencion).days
    if dias > PLAZO_PRESENTACION_DIAS:
        return None, (f"Pasaron {dias} días desde la atención y el plazo máximo para presentar un reembolso es de "
                      f"{PLAZO_PRESENTACION_DIAS} días calendario. Escríbele a tu asesor por el webchat.")
    decl = {"tipos": tipos, "fecha_atencion": atencion.isoformat()}

    for tipo in tipos:
        cfg = ORDENES.get(tipo)
        if not cfg:
            continue
        b = f.get(cfg["bloque"])
        b = b if isinstance(b, dict) else {}
        emision, realizacion = _fecha(b.get("fecha_emision")), _fecha(b.get("fecha_realizacion"))
        titulo = TIPOS[tipo]["titulo"].lower()
        if not emision:
            return None, f"En «{titulo}», indica la fecha de emisión de {cfg['la_orden']}."
        if not realizacion:
            return None, f"En «{titulo}», indica la fecha en que {cfg['accion']}."
        if emision > hoy or realizacion > hoy:
            return None, f"En «{titulo}», las fechas no pueden ser futuras."
        if realizacion < emision:
            return None, f"En «{titulo}», la fecha en que {cfg['accion']} no puede ser anterior a la emisión de {cfg['la_orden']}."
        if (realizacion - emision).days > VIGENCIA_ORDEN_DIAS:
            return None, (f"En «{titulo}», {cfg['la_orden']} tiene {VIGENCIA_ORDEN_DIAS} días de vigencia desde su "
                          f"emisión para su realización, y pasaron {(realizacion - emision).days} días.")
        decl[cfg["bloque"]] = {"fecha_emision": emision.isoformat(), "fecha_realizacion": realizacion.isoformat()}
        if tipo == "REHABILITACION":
            if b.get("orden_medico") is False:
                return None, ("Las órdenes de terapia emitidas por terapistas o tecnólogos médicos no son válidas "
                              "para el reembolso.")
            if b.get("orden_medico") is not True:
                return None, "Indica si la orden de terapia la emitió un médico."
            decl[cfg["bloque"]]["orden_medico"] = True

    if "HOSPITALIZACION" in tipos:
        h = f.get("hospitalizacion")
        h = h if isinstance(h, dict) else {}
        if not isinstance(h.get("cirugia"), bool):
            return None, "En «hospitalización», indica si hubo intervención quirúrgica."
        decl["hospitalizacion"] = {"cirugia": h["cirugia"]}

    if "DOBLE_SEGURO" in tipos:
        d = f.get("doble_seguro")
        d = d if isinstance(d, dict) else {}
        variante = str(d.get("variante") or "").upper()
        if variante not in VARIANTES_DOBLE:
            return None, "En «doble seguro», elige cuál es tu caso."
        mixta = None
        if variante in VARIANTES_CON_MIXTA:
            if not isinstance(d.get("mixta"), bool):
                return None, "En «doble seguro», indica si la atención fue mixta (parte por crédito y parte particular)."
            if d["mixta"]:
                return None, "No se cubren reembolsos por atenciones mixtas (crédito y particular)."
            mixta = False
        decl["doble_seguro"] = {"variante": variante, "mixta": mixta}

    if "ODONTOLOGICO" in tipos:
        o = f.get("odontologico")
        o = o if isinstance(o, dict) else {}
        marcados = o.get("tratamientos")
        marcados = marcados if isinstance(marcados, list) else []
        claves = {str(x or "").upper() for x in marcados}
        if not claves:
            return None, "En «reembolso odontológico», marca al menos un tratamiento."
        if not claves <= set(TRATAMIENTOS_ODONTO):
            return None, "Hay un tratamiento odontológico que no es válido."
        if "SELLANTES" in claves and "PROFILAXIS" in claves:
            return None, ("Los sellantes incluyen la profilaxis y/o el flúor, por lo que no se puede presentar un "
                          "reembolso por profilaxis separado a ese tratamiento.")
        decl["odontologico"] = {"tratamientos": [t for t in TRATAMIENTOS_ODONTO if t in claves]}
    return decl, ""


# ---------------------------------------------------------------------------
# Documentos que corresponden a la declaración
# ---------------------------------------------------------------------------
def documentos_requeridos(decl: dict) -> list:
    """Checklist de la solicitud (unión de los tipos elegidos, sin repetir documentos), en el orden del catálogo:
    [{"clave", "etiqueta", "ayuda", "maximo", "obligatorio", "tipos": [...]}]."""
    cirugia = bool((decl.get("hospitalizacion") or {}).get("cirugia"))
    # La hoja del médico se pide siempre, salvo cuando TODOS los tipos elegidos traen su propia hoja o ninguna
    # (odontológico, monturas y cristales, plantilla ortopédica).
    con_hoja = [t for t in (decl.get("tipos") or []) if t not in SIN_HOJA_MEDICO]
    visto: dict[str, dict] = {"medico": {"obligatorio": True, "tipos": []}} if con_hoja else {}
    for tipo in decl.get("tipos") or []:
        if tipo == "DOBLE_SEGURO":
            lista = REQUISITOS_DOBLE.get((decl.get("doble_seguro") or {}).get("variante"), [])
        else:
            lista = list(REQUISITOS.get(tipo, []))
        if tipo == "ODONTOLOGICO":
            for trat in (decl.get("odontologico") or {}).get("tratamientos") or []:
                lista += TRATAMIENTOS_ODONTO.get(trat, {}).get("docs", [])
        for doc, cond in lista:
            if cond == SOLO_SI_CIRUGIA:
                if not cirugia:
                    continue
                oblig = True
            elif cond == OBLIG_SI_CIRUGIA:
                oblig = cirugia
            else:
                oblig = bool(cond)
            actual = visto.setdefault(doc, {"obligatorio": False, "tipos": []})
            actual["obligatorio"] = actual["obligatorio"] or oblig
            if tipo not in actual["tipos"]:
                actual["tipos"].append(tipo)
        if "medico" in visto and tipo not in SIN_HOJA_MEDICO and tipo not in visto["medico"]["tipos"]:
            visto["medico"]["tipos"].append(tipo)
    salida = []
    for clave, d in DOCUMENTOS.items():
        if clave in visto:
            salida.append({"clave": clave, "etiqueta": d["etiqueta"], "ayuda": d["ayuda"], "maximo": d["maximo"],
                           "obligatorio": visto[clave]["obligatorio"], "tipos": visto[clave]["tipos"]})
    return salida


def doc_de(adjunto: dict) -> str:
    """Documento del checklist al que corresponde un adjunto (los antiguos solo tenían `categoria`)."""
    return str((adjunto or {}).get("doc") or (adjunto or {}).get("categoria") or "")


def faltantes(decl: dict, adjuntos: list) -> list:
    """Etiquetas de los documentos obligatorios que todavía no tienen ningún archivo."""
    presentes = {doc_de(a) for a in adjuntos if isinstance(a, dict)}
    return [d["etiqueta"] for d in documentos_requeridos(decl) if d["obligatorio"] and d["clave"] not in presentes]


# ---------------------------------------------------------------------------
# Observaciones: lo que la IA lee de las fotos (no bloquean)
# ---------------------------------------------------------------------------
def _tokens(texto) -> list:
    s = unicodedata.normalize("NFKD", str(texto or "")).encode("ascii", "ignore").decode().upper()
    return [t for t in re.split(r"[^A-Z]+", s) if len(t) >= 3]


def _nombre_coincide(leido, *referencias) -> bool | None:
    """None si no se pudo leer ningún nombre; True si coincide con alguna referencia (al menos 2 palabras)."""
    tl = set(_tokens(leido))
    if not tl:
        return None
    for ref in referencias:
        tr = set(_tokens(ref))
        if tr and len(tl & tr) >= min(2, len(tr)):
            return True
    return False


def _fecha_texto(d: date) -> str:
    return d.strftime("%d/%m/%Y")


def cfg_doc_sello(doc: str) -> bool:
    """¿Este documento debe traer el sello de «CANCELADO»? (facturas del reembolso odontológico)"""
    return bool(DOCUMENTOS.get(doc, {}).get("sello_cancelado"))


def _obs_comprobante(doc: str, L: dict, ctx: dict) -> list:
    if not L.get("es_comprobante"):
        return ["no parece un comprobante de pago"]
    out = []
    if L.get("legible") is False:
        out.append("se ve ilegible o con enmendaduras")
    tipo = str(L.get("tipo") or "OTRO").upper()
    aceptados = DOCUMENTOS[doc].get("aceptados") or ()
    if doc == "factura_medicamentos" and tipo in ("BOLETA", "RECIBO"):
        out.append("es una boleta o un recibo por honorarios: por medicamentos solo se acepta factura a nombre de Sanitas")
    elif tipo == "BOLETA":
        out.append(f"es una boleta: su aceptación está afecta al descuento del {DESCUENTO_BOLETA_IGV}% del IGV")
    elif tipo == "RECIBO" and "RECIBO" not in aceptados:
        out.append("es un recibo por honorarios y aquí se espera una factura a nombre de Sanitas")
    elif tipo == "FACTURA" and "FACTURA" not in aceptados:
        out.append("es una factura y aquí se espera un recibo por honorarios")
    if tipo == "FACTURA":
        ruc = re.sub(r"\D", "", str(L.get("ruc_receptor") or ""))
        if not ruc:
            out.append(f"no se pudo leer a nombre de quién está emitida; verificar que sea Sanitas Perú S.A. (RUC {RUC_SANITAS})")
        elif ruc != RUC_SANITAS:
            out.append(f"no está a nombre de Sanitas Perú S.A. (RUC {RUC_SANITAS}): el RUC del receptor es {ruc}")
    if tipo == "RECIBO":
        receptor = L.get("receptor_nombre")
        if doc in ("factura_consulta", "factura_odonto"):
            ok = _nombre_coincide(receptor, ctx.get("paciente"))
            if ok is False:
                out.append(f"el recibo por honorarios debe estar a nombre del paciente y figura a nombre de {receptor}")
        elif doc == "recibo_honorarios":
            ok = _nombre_coincide(receptor, ctx.get("titular"), ctx.get("paciente"))
            if ok is False:
                out.append(f"el recibo por honorarios debe estar a nombre del afiliado y figura a nombre de {receptor}")
    if cfg_doc_sello(doc) and tipo == "FACTURA" and not L.get("sello_cancelado"):
        out.append("no se ve el sello de «CANCELADO» que exige el reembolso odontológico")
    if L.get("es_manual"):
        out.append("parece un comprobante manual: el cliente debe enviar el documento físico a la plataforma de Sanitas")
    fecha = _fecha(L.get("fecha"))
    if fecha:
        if fecha > ctx["hoy"]:
            out.append(f"tiene fecha futura ({_fecha_texto(fecha)})")
        elif (ctx["hoy"] - fecha).days > PLAZO_PRESENTACION_DIAS:
            out.append(f"se emitió el {_fecha_texto(fecha)}, hace más de {PLAZO_PRESENTACION_DIAS} días")
    return out


def _obs_medico(doc: str, L: dict, ctx: dict) -> list:
    if not L.get("es_documento_medico"):
        return ["no parece un documento médico (hoja, receta, orden o informe)"]
    out = []
    if L.get("legible") is False:
        out.append("se ve ilegible o con enmendaduras")
    if not L.get("tiene_firma_y_sello"):
        out.append("no se ve la firma y el sello del médico")
    if doc in ("hoja_oftalmologo", "orden_lentes"):
        esp = "".join(_tokens(L.get("especialidad")))
        if not esp:
            out.append("no se pudo confirmar que el médico sea oftalmólogo (no se ve su especialidad)")
        elif "OFTALMO" not in esp:
            out.append(f"el médico no parece oftalmólogo (especialidad: {L.get('especialidad')})")
    # El odontólogo tiene COP, no CMP: en la hoja odontológica solo se revisan firma y sello.
    if doc != "hoja_odontologica" and not re.sub(r"\D", "", str(L.get("cmp") or "")):
        out.append("no se ve el CMP del médico")
    if doc in ("receta", "orden_examenes", "orden_terapia") and not str(L.get("cie10") or "").strip():
        out.append("no se ve el diagnóstico con CIE10")
    if doc in ("medico", "hoja_odontologica", "hoja_oftalmologo") and not str(L.get("diagnostico") or "").strip():
        out.append("no se ve el diagnóstico")
    cargo = str(L.get("cargo_emisor") or "").upper()
    if doc in ("orden_terapia", "informe_terapia") and cargo in ("TERAPISTA", "TECNOLOGO"):
        out.append("parece emitido por un terapista o tecnólogo médico, y no es válido")
    ok = _nombre_coincide(L.get("paciente_nombre"), ctx.get("paciente"))
    if ok is False:
        out.append(f"el nombre del paciente ({L.get('paciente_nombre')}) no coincide con el paciente de la solicitud")
    fecha = _fecha(L.get("fecha"))
    decl = ctx["decl"]
    if fecha:
        if doc in ("medico", "hoja_odontologica", "hoja_oftalmologo"):
            declarada = _fecha(decl.get("fecha_atencion"))
            if declarada and fecha != declarada:
                out.append(f"la fecha ({_fecha_texto(fecha)}) no coincide con la fecha de atención declarada "
                           f"({_fecha_texto(declarada)})")
        else:
            for cfg in ORDENES.values():
                if cfg["doc"] != doc or cfg["bloque"] not in decl:
                    continue
                b = decl[cfg["bloque"]]
                emision, realizacion = _fecha(b.get("fecha_emision")), _fecha(b.get("fecha_realizacion"))
                if emision and fecha != emision:
                    out.append(f"la fecha leída ({_fecha_texto(fecha)}) no coincide con la fecha de emisión declarada "
                               f"({_fecha_texto(emision)})")
                if realizacion and (realizacion - fecha).days > VIGENCIA_ORDEN_DIAS:
                    out.append(f"con la fecha leída ({_fecha_texto(fecha)}) pasaron más de {VIGENCIA_ORDEN_DIAS} días "
                               "hasta su realización")
    return out


def evaluar_lecturas(decl: dict, adjuntos: list, lecturas: dict, titular: str, paciente: str, hoy: date) -> list:
    """Observaciones para el asesor. `lecturas`: {id_adjunto: lectura de la IA}. Una lectura ausente o fallida también
    se anota, para que el asesor revise ese archivo a mano."""
    ctx = {"decl": decl, "titular": titular, "paciente": paciente, "hoy": hoy}
    salida = []
    for a in adjuntos:
        if not isinstance(a, dict):
            continue
        doc = doc_de(a)
        cfg = DOCUMENTOS.get(doc)
        if not cfg or not cfg["lectura"]:
            continue
        nombre = a.get("nombre") or "archivo"
        L = lecturas.get(a.get("id"))
        if not isinstance(L, dict) or L.get("lectura") == "fallida":
            mensajes = ["no se pudo leer automáticamente; revisarlo a mano"]
        elif cfg["lectura"] == "comprobante":
            mensajes = _obs_comprobante(doc, L, ctx)
        else:
            mensajes = _obs_medico(doc, L, ctx)
        salida += [f"{cfg['etiqueta']} ({nombre}): {m}" for m in mensajes]
    return salida


def resumen_alerta(observaciones: list, maximo: int = 4) -> str:
    """Texto corto para el aviso al asesor (el detalle va en la hoja de control del PDF)."""
    if not observaciones:
        return ""
    n = len(observaciones)
    texto = f"Reembolso con {n} observación(es) para revisar: " + " · ".join(observaciones[:maximo])
    if n > maximo:
        texto += f" · y {n - maximo} más (ver la hoja de control del PDF)."
    return texto


# ---------------------------------------------------------------------------
# Resumen de gastos: lo que sustentan los comprobantes leídos por la IA (todos los tipos de reembolso)
# ---------------------------------------------------------------------------
SIMBOLO_MONEDA = {"PEN": "S/", "USD": "US$"}
MAX_ITEMS_POR_COMPROBANTE = 40


def texto_monto(valor, moneda: str = "PEN") -> str:
    """12.5 -> 'S/ 12.50'. Sin valor: '—'."""
    if valor is None:
        return "—"
    return f"{SIMBOLO_MONEDA.get(moneda, '')} {float(valor):,.2f}".strip()


def texto_totales(totales: dict) -> str:
    """{'PEN': 350.0, 'USD': 20} -> 'S/ 350.00 + US$ 20.00'."""
    return " + ".join(texto_monto(v, m) for m, v in (totales or {}).items())


def _num(valor):
    try:
        return None if valor is None or str(valor).strip() == "" else float(valor)
    except (TypeError, ValueError):
        return None


def _items_limpios(lista) -> list:
    salida = []
    for it in (lista if isinstance(lista, list) else [])[:MAX_ITEMS_POR_COMPROBANTE]:
        if not isinstance(it, dict):
            continue
        desc = re.sub(r"\s+", " ", str(it.get("descripcion") or "")).strip()[:120]
        importe = _num(it.get("importe"))
        if not desc and importe is None:
            continue
        salida.append({"descripcion": desc or "(sin descripción)", "cantidad": _num(it.get("cantidad")),
                       "precio_unitario": _num(it.get("precio_unitario")), "importe": importe})
    return salida


def resumir_gastos(adjuntos: list, lecturas: dict) -> dict:
    """Consolida los comprobantes leídos (facturas, boletas y recibos por honorarios de cualquier tipo de reembolso).

    - Un mismo comprobante subido dos veces (mismo RUC emisor, serie y número) se cuenta una sola vez.
    - Se compara la suma de los ítems con el total (o con el subtotal, si los precios van sin IGV).
    - Los totales se suman por moneda; nunca se mezclan soles y dólares.
    Devuelve {"comprobantes": [...], "totales": {moneda: total}, "por_documento": {etiqueta: {moneda: total}},
              "observaciones": [...], "sin_leer": [...]}. Las observaciones no bloquean: son para el asesor."""
    candidatos, sin_leer, orden = {}, [], []
    for a in adjuntos:
        if not isinstance(a, dict):
            continue
        doc = doc_de(a)
        cfg = DOCUMENTOS.get(doc)
        if not cfg or cfg["lectura"] != "comprobante":
            continue
        nombre = a.get("nombre") or "archivo"
        L = lecturas.get(a.get("id"))
        if not isinstance(L, dict) or L.get("lectura") == "fallida" or not L.get("es_comprobante"):
            sin_leer.append(f"{cfg['etiqueta']} ({nombre})")
            continue
        serie, numero = str(L.get("serie") or ""), str(L.get("numero") or "")
        clave = ("c", str(L.get("ruc_emisor") or ""), serie, numero) if serie and numero else ("a", a.get("id"))
        if clave not in candidatos:
            candidatos[clave] = []
            orden.append(clave)
        candidatos[clave].append((a, doc, cfg, nombre, L))

    observaciones, comprobantes = [], []
    totales: dict = {}
    por_documento: dict = {}
    for clave in orden:
        grupo = candidatos[clave]
        # Si está repetido, se queda con la lectura de mayor total (puede ser una foto más completa).
        a, doc, cfg, nombre, L = max(grupo, key=lambda g: _num(g[4].get("monto_total")) or -1)
        etiqueta = cfg["etiqueta"]
        if len(grupo) > 1:
            observaciones.append(f"{etiqueta} ({nombre}): el comprobante {clave[2]}-{clave[3]} aparece {len(grupo)} veces; "
                                 "se cuenta una sola vez (si son páginas distintas del mismo comprobante, revisar el total)")
        moneda = str(L.get("moneda") or "OTRO").upper()
        moneda = moneda if moneda in SIMBOLO_MONEDA else "OTRO"
        total, subtotal, igv = _num(L.get("monto_total")), _num(L.get("subtotal")), _num(L.get("igv"))
        items = _items_limpios(L.get("items"))
        con_importe = [i["importe"] for i in items if i["importe"] is not None]
        suma = round(sum(con_importe), 2) if con_importe else None
        cuadra = None
        referencias = [x for x in (total, subtotal) if x is not None]
        if suma is not None and referencias:
            # Los precios pueden venir con o sin IGV: cuadra si coincide con el total o con el subtotal.
            cuadra = any(abs(suma - x) <= max(0.10, 0.005 * abs(x)) for x in referencias)
        if total is None:
            observaciones.append(f"{etiqueta} ({nombre}): no se pudo leer el monto total del comprobante")
        else:
            totales[moneda] = round(totales.get(moneda, 0) + total, 2)
            por_documento.setdefault(etiqueta, {})
            por_documento[etiqueta][moneda] = round(por_documento[etiqueta].get(moneda, 0) + total, 2)
        if not items:
            observaciones.append(f"{etiqueta} ({nombre}): no se pudo leer el detalle de ítems; revisar el comprobante")
        elif cuadra is False:
            ref = total if total is not None else subtotal
            observaciones.append(f"{etiqueta} ({nombre}): la suma de los ítems ({texto_monto(suma, moneda)}) no coincide "
                                 f"con el total del comprobante ({texto_monto(ref, moneda)})")
        if moneda == "OTRO":
            observaciones.append(f"{etiqueta} ({nombre}): no se reconoció la moneda del comprobante")
        comprobantes.append({"documento": etiqueta, "archivo": nombre, "tipo": str(L.get("tipo") or "OTRO"),
                             "ruc_emisor": str(L.get("ruc_emisor") or ""), "serie": str(L.get("serie") or ""), "numero": str(L.get("numero") or ""),
                             "fecha": str(L.get("fecha") or ""), "moneda": moneda, "items": items,
                             "subtotal": subtotal, "igv": igv, "total": total, "suma_items": suma, "cuadra": cuadra})
    if sin_leer:
        observaciones.append(f"El total de gastos está incompleto: no se pudo leer {len(sin_leer)} comprobante(s) "
                             f"({', '.join(sin_leer)})")
    if len(totales) > 1:
        observaciones.append("Hay comprobantes en más de una moneda (" + ", ".join(totales) + "): se suman por separado")
    return {"comprobantes": comprobantes, "totales": totales, "por_documento": por_documento,
            "observaciones": observaciones, "sin_leer": sin_leer}
