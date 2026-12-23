"""
conexiones.py — horas de conexión por asesor y por día (vista «Conexión» del dashboard y su Excel).

Fuente: asesor_sesiones (cada conexión a la consola /asesor) y asesor_pausas (cada pausa, con su motivo). No necesita
tablas nuevas: muestra también el historial ya registrado.

Cómo se calcula (todo en hora de Lima; un turno que cruza la medianoche se reparte entre los dos días):
  - Conectado:    tiempo con la consola abierta. Incluye las pausas.
  - En pausa:     pausas dentro del tiempo conectado, por motivo.
  - Disponible:   conectado menos pausas.
  - Desconectado: huecos entre dos conexiones del mismo turno.
      · Hueco menor a CORTE_MINIMO_SEG: es una recarga de página, un despliegue o un corte breve de red. No cuenta
        como desconexión (el tramo se considera continuo).
      · Hueco de TURNO_NUEVO_SEG o más: es otro turno (p. ej. la madrugada y la noche del equipo de emergencias). Tampoco
        cuenta como desconexión.
  - Alerta: conexión continua de ALERTA_CONTINUA_SEG o más; casi siempre es una consola que quedó abierta.
«Conectado» solo dice que la consola estaba abierta, no que la persona estuviera trabajando.
"""

import io
from datetime import date, datetime, timedelta, timezone

from db import get_connection, release_connection

LIMA_TZ = timezone(timedelta(hours=-5))

CORTE_MINIMO_SEG = 120
TURNO_NUEVO_SEG = 4 * 3600
ALERTA_CONTINUA_SEG = 14 * 3600
MAX_DIAS = 92

MOTIVOS = {"almuerzo": "Almuerzo", "bano": "Baño", "reunion": "Reunión", "otro": "Otro", "sin_motivo": "Sin motivo"}


def _lima(v: datetime) -> datetime:
    return v.replace(tzinfo=LIMA_TZ) if v.tzinfo is None else v.astimezone(LIMA_TZ)


def _unir(intervalos: list, tolerancia_seg: int = 0) -> list:
    """Une los intervalos que se cruzan o que están separados por menos de tolerancia_seg."""
    unidos = []
    for ini, fin in sorted(intervalos):
        if fin <= ini:
            continue
        if unidos and (ini <= unidos[-1][1] or (ini - unidos[-1][1]).total_seconds() < tolerancia_seg):
            unidos[-1][1] = max(unidos[-1][1], fin)
        else:
            unidos.append([ini, fin])
    return unidos


def _por_dia(ini: datetime, fin: datetime):
    """Reparte un intervalo entre los días que toca: (día, segundo inicial, segundo final) desde la medianoche."""
    while ini < fin:
        medianoche = ini.replace(hour=0, minute=0, second=0, microsecond=0)
        corte = min(fin, medianoche + timedelta(days=1))
        yield ini.date(), int((ini - medianoche).total_seconds()), int((corte - medianoche).total_seconds())
        ini = corte


def _dia_vacio() -> dict:
    return {"tramos": [], "pausas": [], "huecos": [], "cortes": 0, "cerradas": 0, "alerta": False, "en_linea": False}


def calcular(sesiones: list, pausas: list, d_desde: date, d_hasta: date, ahora: datetime) -> dict:
    """Función pura. sesiones: [(inicio, fin|None)]; pausas: [(inicio, fin|None, motivo, detalle)] de UN asesor.
    Devuelve {fecha: {...}} solo con los días del rango en los que hubo conexión."""
    abierta = any(fin is None for _, fin in sesiones)
    tramos = _unir([(_lima(i), min(_lima(f), ahora) if f else ahora) for i, f in sesiones], CORTE_MINIMO_SEG)
    dias: dict = {}

    for ini, fin in tramos:
        larga = (fin - ini).total_seconds() >= ALERTA_CONTINUA_SEG
        for dia, a, b in _por_dia(ini, fin):
            d = dias.setdefault(dia, _dia_vacio())
            d["tramos"].append([a, b])
            d["alerta"] = d["alerta"] or larga

    for (_, fin_previo), (ini_sig, _) in zip(tramos, tramos[1:]):
        if (ini_sig - fin_previo).total_seconds() >= TURNO_NUEVO_SEG:
            continue
        for n, (dia, a, b) in enumerate(_por_dia(fin_previo, ini_sig)):
            d = dias.setdefault(dia, _dia_vacio())
            d["huecos"].append([a, b])
            d["cortes"] += 1 if n == 0 else 0

    # Pausas: solo la parte conectada, y sin contar dos veces si dos registros se cruzan.
    contado_hasta = None
    for ini, fin, motivo, detalle in sorted(pausas, key=lambda p: _lima(p[0])):
        ini, fin = _lima(ini), min(_lima(fin), ahora) if fin else ahora
        if contado_hasta and ini < contado_hasta:
            ini = contado_hasta
        if fin <= ini:
            continue
        contado_hasta = fin
        clave = motivo if motivo in MOTIVOS else "sin_motivo"
        for t_ini, t_fin in tramos:
            for dia, a, b in _por_dia(max(ini, t_ini), min(fin, t_fin)):
                dias.setdefault(dia, _dia_vacio())["pausas"].append([a, b, clave, detalle or ""])

    if abierta and ahora.date() in dias:
        dias[ahora.date()]["en_linea"] = True

    resultado = {}
    for dia, d in dias.items():
        if not (d_desde <= dia <= d_hasta) or not d["tramos"]:
            continue
        d["conectado"] = sum(b - a for a, b in d["tramos"])
        d["desconectado"] = sum(b - a for a, b in d["huecos"])
        d["pausas_motivo"] = {}
        for a, b, clave, _ in d["pausas"]:
            d["pausas_motivo"][clave] = d["pausas_motivo"].get(clave, 0) + (b - a)
        d["pausado"] = sum(d["pausas_motivo"].values())
        d["disponible"] = max(0, d["conectado"] - d["pausado"])
        d["entrada"], d["salida"] = d["tramos"][0][0], d["tramos"][-1][1]
        resultado[dia] = d
    return resultado


def datos(d_desde: date, d_hasta: date, campana_ids=None) -> dict:
    """campana_ids: None = todos los asesores; lista = los que atienden alguna de esas campañas."""
    ahora = datetime.now(LIMA_TZ)
    hasta = min(d_hasta, ahora.date())
    f_desde = datetime.combine(d_desde, datetime.min.time()).replace(tzinfo=LIMA_TZ)
    f_hasta = datetime.combine(d_hasta, datetime.min.time()).replace(tzinfo=LIMA_TZ) + timedelta(days=1)
    # Margen a cada lado: para medir bien los huecos que cruzan la medianoche del primer y del último día.
    q_desde, q_hasta = f_desde - timedelta(seconds=TURNO_NUEVO_SEG), f_hasta + timedelta(seconds=TURNO_NUEVO_SEG)

    filtro, p_filtro = "", []
    if campana_ids is not None:
        filtro = " AND EXISTS (SELECT 1 FROM asesor_campanas ac WHERE ac.asesor_id = a.id AND ac.campana_id = ANY(%s))"
        p_filtro = [list(campana_ids)]

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT a.id, a.nombre_display, a.nombre, a.rol, a.activo FROM asesores a WHERE TRUE{filtro}",
                        p_filtro)
            asesores = cur.fetchall()
            ids = [a[0] for a in asesores]
            cur.execute(
                """SELECT asesor_id, conectado_en, desconectado_en FROM asesor_sesiones
                   WHERE asesor_id = ANY(%s) AND conectado_en < %s
                     AND (desconectado_en IS NULL OR desconectado_en > %s)""", (ids, q_hasta, q_desde))
            sesiones: dict = {}
            for aid, ini, fin in cur.fetchall():
                sesiones.setdefault(aid, []).append((ini, fin))
            condicion = "WHERE asesor_id = ANY(%s) AND inicio < %s AND (fin IS NULL OR fin > %s)"
            cur.execute("SAVEPOINT sp_motivo")
            try:
                cur.execute(f"SELECT asesor_id, inicio, fin, motivo, motivo_detalle FROM asesor_pausas {condicion}",
                            (ids, q_hasta, q_desde))
            except Exception:  # noqa: BLE001 — sin las columnas del motivo (migracion_motivo_pausa.sql)
                cur.execute("ROLLBACK TO SAVEPOINT sp_motivo")
                cur.execute(f"SELECT asesor_id, inicio, fin, NULL, NULL FROM asesor_pausas {condicion}",
                            (ids, q_hasta, q_desde))
            pausas: dict = {}
            for aid, ini, fin, motivo, detalle in cur.fetchall():
                pausas.setdefault(aid, []).append((ini, fin, motivo, detalle))
            extra, p_extra = ("", []) if campana_ids is None else (" AND campana_id = ANY(%s)", [list(campana_ids)])
            cur.execute(
                f"""SELECT asesor_id, (cerrado_en AT TIME ZONE 'America/Lima')::date, COUNT(*) FROM conversaciones
                    WHERE estado = 'cerrada' AND asesor_id = ANY(%s) AND cerrado_en >= %s AND cerrado_en < %s{extra}
                    GROUP BY 1, 2""", [ids, f_desde, f_hasta] + p_extra)
            cerradas = {(aid, dia): n for aid, dia, n in cur.fetchall()}
        conn.rollback()
    finally:
        release_connection(conn)

    lista = []
    for aid, display, nombre, rol, activo in asesores:
        dias = calcular(sesiones.get(aid, []), pausas.get(aid, []), d_desde, hasta, ahora)
        if not dias and not (activo and rol == "asesor"):
            continue
        for dia, d in dias.items():
            d["cerradas"] = cerradas.get((aid, dia), 0)
        lista.append({"id": aid, "nombre": display or nombre or f"Asesor {aid}", "activo": bool(activo),
                      "en_linea": any(f is None for _, f in sesiones.get(aid, [])),
                      "dias": {dia.isoformat(): d for dia, d in sorted(dias.items())}})
    lista.sort(key=lambda a: a["nombre"].lower())
    total = max(0, (hasta - d_desde).days + 1)
    return {"dias": [(d_desde + timedelta(days=i)).isoformat() for i in range(total)], "asesores": lista,
            "motivos": MOTIVOS}


def exportar_xlsx(d_desde: date, d_hasta: date, campana_ids=None) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    r = datos(d_desde, d_hasta, campana_ids)
    cab, relleno = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="0A4C8C")
    horas = lambda seg: seg / 86400  # noqa: E731 — Excel guarda las horas como fracción de día (se pueden sumar)
    texto = lambda t: "'" + t if t[:1] in "=+-@" else t  # noqa: E731

    wb = Workbook()
    ws = wb.active
    ws.title = "Horas por día"
    fechas = [date.fromisoformat(d) for d in r["dias"]]
    ws.append(["Asesor", "Días conectado", "Total", "Promedio por día"] + fechas)
    for a in r["asesores"]:
        total, n = sum(d["conectado"] for d in a["dias"].values()), len(a["dias"])
        ws.append([texto(a["nombre"]), n, horas(total), horas(total / n) if n else None]
                  + [horas(a["dias"][d]["conectado"]) if d in a["dias"] else None for d in r["dias"]])
    for fila in ws.iter_rows(min_row=2, min_col=3):
        for c in fila:
            c.number_format = "[h]:mm"
    for c in ws[1][4:]:
        c.number_format = "dd/mm"
    ws.freeze_panes = "E2"
    ws.column_dimensions["A"].width = 26
    for i in range(2, 5):
        ws.column_dimensions[get_column_letter(i)].width = 17

    ws2 = wb.create_sheet("Detalle")
    motivos = list(MOTIVOS)
    ws2.append(["Asesor", "Fecha", "Entrada", "Salida", "Conectado", "Disponible", "En pausa"]
               + [f"Pausa: {MOTIVOS[m]}" for m in motivos]
               + ["Desconectado", "Veces que se desconectó", "Conversaciones cerradas", "Observación"])
    for a in r["asesores"]:
        for dia, d in a["dias"].items():
            obs = []
            if d["entrada"] == 0:
                obs.append("Ya estaba conectado a medianoche")
            if d["en_linea"]:
                obs.append("Sigue en línea")
            elif d["salida"] == 86400:
                obs.append("Siguió conectado después de medianoche")
            if d["alerta"]:
                obs.append("Conexión continua de 14 h o más: revisar")
            ws2.append([texto(a["nombre"]), date.fromisoformat(dia), horas(d["entrada"]),
                        None if d["en_linea"] else horas(d["salida"]), horas(d["conectado"]), horas(d["disponible"]),
                        horas(d["pausado"])] + [horas(d["pausas_motivo"].get(m, 0)) for m in motivos]
                       + [horas(d["desconectado"]), d["cortes"], d["cerradas"], ". ".join(obs)])
    ultima_hora = 8 + len(motivos)
    for fila in ws2.iter_rows(min_row=2):
        fila[1].number_format = "dd/mm/yyyy"
        for c in fila[2:ultima_hora]:
            c.number_format = "[h]:mm"
    for i in range(1, ws2.max_column + 1):
        ws2.column_dimensions[get_column_letter(i)].width = {1: 26, ws2.max_column: 60}.get(i, 16)
    ws2.freeze_panes = "C2"
    ws2.auto_filter.ref = ws2.dimensions
    for hoja in (ws, ws2):
        for c in hoja[1]:
            c.font, c.fill = cab, relleno

    salida = io.BytesIO()
    wb.save(salida)
    return salida.getvalue()
