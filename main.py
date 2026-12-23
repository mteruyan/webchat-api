"""
webchat-api — servicio Cloud Run del webchat de Sanitas.

Endpoints:
  GET  /health         — healthcheck
  POST /login           — autentica asesor/supervisor (usuario/password) y devuelve un JWT
  WS   /ws/widget       — usuario final (widget embebible)
  WS   /ws/asesor       — consola de asesor (requiere ?token=<jwt> de /login)
  WS   /ws/supervisor   — consola de supervisor (requiere ?token=<jwt> de un usuario con rol='supervisor')
"""

import os
import io
import re
import uuid
import secrets
import functools
import json
import html as html_lib
import asyncio
import contextlib
import time
import hashlib
import threading
from concurrent.futures import ThreadPoolExecutor
import logging
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException, UploadFile, File, Header, Form, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel
from datetime import datetime, timezone, timedelta
import google.auth
import google.auth.transport.requests
from google.cloud import storage
from reportlab.lib.pagesizes import letter
from reportlab.lib.units import cm
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.enums import TA_RIGHT, TA_LEFT
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("main")

from db import get_connection, release_connection, estado_pools as db_estado_pools
from bot_engine import iniciar_conversacion, recibir_entrada_usuario, conversacion_en_ia, entrar_a_nodo
import api_handlers
import bot_engine
from api_handlers import enviar_sms_danaconnect, _generar_codigo_otp, validar_horario_consultas
import asignacion
import bus
import enlaces_directos
import auth
import reportes
import supervisor
import usuarios_sofi
import petitorio
import totp
import recordatorios
import push
import espera_cola
import promo_datos
import temas_consulta
import verificacion_whatsapp
import monitoreo
import encuesta
import archivos_cliente
import conexiones
import seguimiento
import avisos_cliente
import planes
import siniestralidad
import reembolso_doc
import express
import linea_preferente
import lp_grupos

LIMA_TZ = timezone(timedelta(hours=-5))

app = FastAPI(title="webchat-api")

# Solo el sitio real de Sanitas puede llamar a esta API desde un navegador.
# Las consolas propias (/asesor, /supervisor, /editor, /dashboard) no necesitan
# estar en esta lista: las sirve este mismo servicio, así que sus llamadas a
# la API son same-origin y el navegador no les aplica CORS.
# ALLOWED_ORIGINS permite agregar dominios sin tocar código (coma-separados);
# por defecto solo el dominio confirmado por Sanitas para el widget.
_origenes_default = "https://www.sanitasperu.com,https://sanitasperu.com"
allowed_origins = [
    o.strip() for o in os.environ.get("ALLOWED_ORIGINS", _origenes_default).split(",") if o.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_methods=["*"],
    allow_headers=["*"],
)
# Cuenta peticiones, errores 5xx y demoras para la vista «Rendimiento» del dashboard (monitoreo.py).
app.add_middleware(monitoreo.MedidorPeticiones)


@app.get("/vivo")
async def vivo():
    """Prueba de vida (liveness probe de Cloud Run, ver deploy.sh). Corre en el event loop y NO toca la base:
    si responde, el servidor está atendiendo. Si deja de responder varias veces seguidas (loop congelado,
    servidor sin aceptar conexiones), Cloud Run reinicia el contenedor solo. Que la base falle no reinicia
    nada: eso no se arregla reiniciando y cortaría todos los WebSockets.
    Devuelve el id de esta instancia: _vigilar_drenaje lo usa para saber si Cloud Run le sigue mandando tráfico."""
    # revision: nombre de la revisión de Cloud Run (la pone la plataforma). Sirve para distinguir una instancia
    # de la misma revisión (reparto normal) de una revisión vieja que ya no recibe tráfico tras un despliegue.
    return {"status": "ok", "instancia": monitoreo.INSTANCIA, "revision": os.environ.get("K_REVISION", "")}


@app.get("/health")
def health():
    """Usado por Cloud Run para healthchecks; también sirve para probar la conexión a BD a mano.
    Es pública: solo dice "ok"/"error" (el detalle del error queda en los logs, no se le muestra a nadie).
    Responde 200 aunque la base falle a propósito: reiniciar la instancia no arregla la base y cortaría
    todos los WebSockets."""
    conn = None
    try:
        conn = get_connection()
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
            cur.fetchone()
        return {"status": "ok", "db": "ok"}
    except Exception:
        logger.warning("Healthcheck: la base de datos no respondió", exc_info=True)
        return {"status": "ok", "db": "error"}
    finally:
        if conn is not None:
            release_connection(conn)


@app.get("/prueba-teaser")
def pagina_prueba_teaser():
    """Página de prueba del teaser de Sofi: un portal simulado con el widget REAL (ver static/prueba_teaser.html).
    Las conversaciones que se abran desde aquí son reales (quedan con la página /prueba-teaser como origen)."""
    return FileResponse("static/prueba_teaser.html", media_type="text/html",
                        headers={"Cache-Control": "no-cache"})


@app.get("/widget.js")
def widget_js():
    """
    Sirve el script embebible. En el sitio de Sanitas:
      <script src="https://.../widget.js" data-api-base="https://.../" defer></script>
    """
    return FileResponse(
        "static/widget.js", media_type="application/javascript",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


# ---------------------------------------------------------------------------
# Agente de IA OCULTO (modo experimental). Nadie lo ve en ningún menú: se entra solo escribiendo
# una palabra clave secreta (IA_PALABRA_CLAVE) Y desde un celular de la lista blanca (IA_TESTERS,
# "51XXXXXXXXX" separados por comas) que ya pasó la verificación por código. Si falta cualquiera
# de las dos variables, o el celular no está en la lista, el mensaje se trata como texto normal,
# sin ninguna pista de que existe algo. Nodo del bot: "ia_conversacion" (tipo conversacion_ia).
# ---------------------------------------------------------------------------
NODO_IA = "ia_conversacion"


def _normalizar_celular_ia(valor) -> str:
    d = "".join(ch for ch in str(valor or "") if ch.isdigit())
    return "51" + d if len(d) == 9 else d


def _ia_testers(variable: str = "IA_TESTERS") -> set:
    return {n for n in (_normalizar_celular_ia(x) for x in (os.environ.get(variable) or "").split(",")) if n}


def _es_palabra_clave_ia(texto, variable: str = "IA_PALABRA_CLAVE") -> bool:
    clave = (os.environ.get(variable) or "").strip().lower()
    return bool(clave) and (texto or "").strip().lower() == clave


# Médico a domicilio / Ambulancia OCULTO (prueba): mismo doble candado que el agente de IA pero con su
# propia palabra clave (MAD_PALABRA_CLAVE) y su propia lista blanca (MAD_TESTERS), a propósito
# separada de IA_TESTERS: este flujo despacha profesionales de verdad y manda SMS reales.
# Nodo del bot: "mad_inicio" (no está enlazado desde ningún menú).
NODO_MAD = "mad_inicio"


def _celular_tester_de_sesion(sesion_token: str, variable: str = "IA_TESTERS"):
    """Celular (51XXXXXXXXX) si esta sesión tiene un celular YA VERIFICADO con código y está en
    la lista blanca; si no, None. Se valida contra el celular guardado en el servidor, nunca
    contra lo que mande el navegador."""
    testers = _ia_testers(variable)
    if not testers:
        return None
    try:
        datos = _obtener_datos_usuario(sesion_token)
    except Exception:  # noqa: BLE001
        return None
    celular = _normalizar_celular_ia(datos.get("telefono")) if datos else ""
    if datos and datos.get("verificado") and celular in testers:
        return celular
    return None


# ---------------------------------------------------------------------------
# Avisos push (PWA y widget del sitio). Ver push.py y migracion_push_avisos.sql.
# ---------------------------------------------------------------------------
_tareas_push: set = set()


def _push_y_registrar(conversacion_id: int, tipo: str = "respuesta", ctx: dict | None = None,
                      motivo: str = "inmediato") -> int:
    """Manda el push y, si llegó a algún dispositivo, lo deja registrado (ver avisos_cliente.py)."""
    r = push.avisar_conversacion(conversacion_id, tipo, ctx) or {}
    if r.get("enviados"):
        avisos_cliente.registrar(conversacion_id, "push", motivo)
    return r.get("enviados") or 0


AVISO_CIERRE_ESPERA_SEG = 20   # da tiempo a que el widget marque como leído lo que el cliente sí vio


def _aviso_al_cerrar(conversacion_id: int):
    """Conversación recién cerrada con una respuesta importante sin leer (p. ej. la farmacia confirmó la receta):
    push y, si no llegó a ningún dispositivo, SMS con el texto. Ver avisos_cliente.pendiente_al_cerrar."""
    time.sleep(AVISO_CIERRE_ESPERA_SEG)
    marcador = supervisor.obtener_configuracion("aviso_cierre_marcador")
    if marcador is None:
        marcador = MENSAJES_AUTOMATICOS["aviso_cierre_marcador"]["default"]
    marcador = marcador.strip()
    a = avisos_cliente.pendiente_al_cerrar(conversacion_id, marcador)
    if a is None:
        return
    _avisar_por_fuera(conversacion_id, a["texto"], a, "cierre")


def _avisar_por_fuera(conversacion_id: int, texto_mensaje: str, contacto: dict | None, motivo: str):
    """Cliente que no está en el chat (conversación cerrada): push y, si no le llegó a ningún dispositivo, SMS con
    el texto del mensaje (de 7:00 a 21:59). Usado por el aviso al cerrar y por el estado de la solicitud."""
    contacto = contacto or avisos_cliente.contacto(conversacion_id) or {}
    if _push_y_registrar(conversacion_id, "respuesta", {"asesor": contacto.get("asesor")}, motivo):
        return
    if not (7 <= datetime.now(LIMA_TZ).hour < 22):
        return
    widget_url = (supervisor.obtener_configuracion("widget_url") or "").strip()
    texto = avisos_cliente.texto_para_sms(texto_mensaje)
    if not (widget_url and contacto.get("telefono") and contacto.get("sesion_token") and texto):
        return
    link = _enlace_sms(f"wcs={contacto['sesion_token']}", widget_url)
    plantilla = (supervisor.obtener_configuracion("mensaje_sms_aviso_cierre")
                 or MENSAJES_AUTOMATICOS["mensaje_sms_aviso_cierre"]["default"])
    mensaje = plantilla.replace("{{MENSAJE}}", texto).replace("{{LINK}}", link)
    if "{{LINK}}" not in plantilla:
        mensaje = f"{mensaje} {link}"
    ok = bool(enviar_sms_danaconnect(contacto["telefono"], mensaje, "aviso_cierre", conversacion_id))
    avisos_cliente.registrar(conversacion_id, "sms", motivo, ok)
    logger.info("Aviso por SMS (%s, conversación %s): %s", motivo, conversacion_id, "enviado" if ok else "falló")


def _lanzar_aviso_cierre(conversacion_id: int):
    async def _correr():
        try:
            await asyncio.to_thread(_aviso_al_cerrar, conversacion_id)
        except Exception:  # noqa: BLE001
            logger.warning("No se pudo avisar al cerrar la conversación %s", conversacion_id, exc_info=True)
    try:
        t = asyncio.get_running_loop().create_task(_correr())
    except RuntimeError:
        return
    _tareas_push.add(t)
    t.add_done_callback(_tareas_push.discard)


def _lanzar_aviso_push(conversacion_id: int, tipo: str = "respuesta", ctx: dict | None = None):
    """Dispara el aviso sin frenar al asesor (la red del servicio push puede tardar)."""
    try:
        t = asyncio.get_running_loop().create_task(asyncio.to_thread(_push_y_registrar, conversacion_id, tipo, ctx))
    except RuntimeError:
        return
    _tareas_push.add(t)
    t.add_done_callback(_tareas_push.discard)


_golpes_push: dict = {}


def _limitar_push(request: Request, ruta: str, maximo: int = 30, ventana: int = 60):
    """Freno simple por IP: estos endpoints son públicos (el cliente no tiene login)."""
    ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "?")).split(",")[0].strip()
    clave = f"{ip}|{ruta}"          # un contador por IP y por endpoint
    ahora = time.time()
    marcas = [t for t in _golpes_push.get(clave, []) if ahora - t < ventana]
    if len(marcas) >= maximo:
        raise HTTPException(status_code=429, detail="Demasiadas solicitudes")
    marcas.append(ahora)
    _golpes_push[clave] = marcas
    if len(_golpes_push) > 5000:
        for k in [k for k, v in _golpes_push.items() if not v or ahora - v[-1] > ventana]:
            _golpes_push.pop(k, None)


_UUID_RE = re.compile(r"^[0-9a-fA-F-]{16,64}$")


def _url_abrir_segura(url: str | None) -> str | None:
    """Solo rutas del propio servicio o páginas de los orígenes permitidos (el aviso abre esa dirección)."""
    if not url:
        return None
    if url.startswith("/") and not url.startswith("//"):
        return url[:300]
    for o in allowed_origins:
        if url == o or url.startswith(o.rstrip("/") + "/") or url.startswith(o.rstrip("/") + "?"):
            return url[:300]
    return None


class PushVisita(BaseModel):
    dispositivo_id: str
    sesion_token: str | None = None
    modo: str = "navegador"
    permiso: str | None = None
    url_abrir: str | None = None
    origen: str | None = None      # promoción del teaser por la que llegó (teaser_qr / teaser_boton / teaser_pc)


class PromoApp(BaseModel):
    evento: str
    origen: str


class PushSuscripcion(BaseModel):
    dispositivo_id: str
    sesion_token: str | None = None
    modo: str = "navegador"
    suscripcion: dict
    url_abrir: str | None = None


class PushCancelar(BaseModel):
    dispositivo_id: str


def _validar_disp(dispositivo_id: str):
    if not _UUID_RE.match(dispositivo_id or ""):
        raise HTTPException(status_code=400, detail="dispositivo_id inválido")


def _push_no_disponible():
    return HTTPException(status_code=503, detail="Los avisos todavía no están habilitados en el servidor")


@app.get("/push/clave")
def push_clave():
    try:
        return {"clave": push.clave_publica_b64u()}
    except push.PushNoConfigurado:
        raise _push_no_disponible()


@app.post("/push/visita")
def push_visita(datos: PushVisita, request: Request):
    """El app/widget avisa que se abrió (modo 'app' = instalada) y en qué estado está el permiso."""
    _limitar_push(request, "visita")
    _validar_disp(datos.dispositivo_id)
    try:
        push.registrar_visita(datos.dispositivo_id, datos.sesion_token, datos.modo, datos.permiso,
                              request.headers.get("user-agent", ""), _url_abrir_segura(datos.url_abrir),
                              datos.origen)
    except Exception as e:  # noqa: BLE001
        if "app_dispositivos" in str(e):
            raise _push_no_disponible()
        raise
    return {"ok": True}


_QR_APP: dict = {}   # base -> SVG (se genera una vez por dirección)


def _svg_qr(texto: str) -> str:
    """QR en SVG compacto (azul Sanitas sobre blanco), con el codificador de reportlab (ya instalado)."""
    from reportlab.graphics.barcode import qrencoder
    qr = qrencoder.QRCode(None, qrencoder.QRErrorCorrectLevel.M)
    qr.addData(texto)
    qr.make()
    n, b = qr.getModuleCount(), 2
    t = n + 2 * b
    d = "".join(f"M{c + b} {f + b}h1v1h-1z" for f in range(n) for c in range(n) if qr.isDark(f, c))
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {t} {t}" width="148" height="148" '
            f'shape-rendering="crispEdges"><rect width="{t}" height="{t}" fill="#fff"/>'
            f'<path fill="#0B2A8A" d="{d}"/></svg>')


@app.get("/widget/qr-app.svg")
def widget_qr_app(request: Request):
    """QR del pie del teaser (computadora): lleva a instalar el app en el celular. Apunta a la MISMA dirección del
    servidor que usa el widget (data-api-base), con origen=teaser_qr para medir cuántos llegaron por el QR."""
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip().lower()
    nombre = host.split(":")[0]
    if nombre == "sanitasperu.com" or nombre.endswith((".sanitasperu.com", ".run.app")):
        base = f"https://{host}"
    elif nombre in ("localhost", "127.0.0.1"):
        base = f"{request.url.scheme}://{host}"
    else:
        base = "https://api.sanitasperu.com"   # dirección desconocida: no se arma un QR hacia ella
    if base not in _QR_APP:
        _QR_APP[base] = _svg_qr(f"{base}/app?instalar=1&origen=teaser_qr")
    return Response(_QR_APP[base], media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=86400"})


@app.post("/widget/promo-app")
def widget_promo_app(datos: PromoApp, request: Request):
    """Contador de la promoción del app en el teaser (vieron / tocaron / llegaron). Público y sin datos personales;
    si falta migracion_promo_app.sql responde ok igual (el widget no debe mostrar errores por esto)."""
    _limitar_push(request, "promo_app", maximo=20)
    try:
        if not push.contar_promo(datos.evento, datos.origen):
            raise HTTPException(status_code=400, detail="Evento u origen no válido")
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        if "app_promo_eventos" not in str(e):
            logger.warning("Promoción del app: no se pudo contar %s/%s: %s", datos.evento, datos.origen, str(e)[:200])
    return {"ok": True}


@app.post("/push/suscribir")
def push_suscribir(datos: PushSuscripcion, request: Request):
    _limitar_push(request, "suscribir", maximo=10)
    _validar_disp(datos.dispositivo_id)
    try:
        push.clave_publica_b64u()
        push.guardar_suscripcion(datos.dispositivo_id, datos.sesion_token, datos.suscripcion, datos.modo,
                                 request.headers.get("user-agent", ""), _url_abrir_segura(datos.url_abrir))
    except push.PushNoConfigurado:
        raise _push_no_disponible()
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:  # noqa: BLE001
        if "app_dispositivos" in str(e):
            raise _push_no_disponible()
        raise
    return {"ok": True}


@app.post("/push/cancelar")
def push_cancelar(datos: PushCancelar, request: Request):
    _limitar_push(request, "cancelar")
    _validar_disp(datos.dispositivo_id)
    push.cancelar_suscripcion(datos.dispositivo_id)
    return {"ok": True}


@app.post("/push/prueba")
async def push_prueba(datos: PushCancelar, request: Request):
    """Manda un aviso de prueba SOLO al dispositivo que lo pide (botón 'Probar' del app)."""
    _limitar_push(request, "prueba", maximo=5)
    _validar_disp(datos.dispositivo_id)
    r = await asyncio.to_thread(push.avisar_dispositivo, datos.dispositivo_id, "prueba")
    return r


# ---------------------------------------------------------------------------
# PWA experimental ("app" de Sofi): misma conversación del widget, instalable en
# el celular. La pantalla vive en /app; el service worker se sirve desde la raíz
# (/app-sw.js) para poder controlar el alcance /app.
# ---------------------------------------------------------------------------
_ARCHIVOS_APP = {
    "manifest.webmanifest": "application/manifest+json",
    "icon-192.png": "image/png", "icon-512.png": "image/png",
    "icon-maskable-512.png": "image/png", "apple-touch-icon.png": "image/png",
    "icon-notif-192.png": "image/png", "badge-96.png": "image/png",
    "og-sanitas.jpg": "image/jpeg",
}

# Vista previa del enlace (Open Graph) en WhatsApp, Mensajes de Android/iPhone, Facebook, etc.: título, descripción e
# imagen de Sanitas en vez de un enlace "desnudo". Se usa en /app/i (enlaces de los SMS) y en /app.
_URL_PUBLICA = (os.environ.get("URL_APP_ENLACES", "https://api.sanitasperu.com/app/i").split("/app", 1)[0]
                or "https://api.sanitasperu.com")
OG_TITULO = "Sofi — Chat oficial de Sanitas Perú"
OG_DESCRIPCION = ("Escríbenos por el chat oficial de Sanitas: tu plan de salud, medicamentos y más, "
                  "con un asesor cuando lo necesites.")


def _meta_og(url: str) -> str:
    img = f"{_URL_PUBLICA}/app/og-sanitas.jpg"
    e = html_lib.escape
    return f"""<meta name="description" content="{e(OG_DESCRIPCION)}">
<meta property="og:type" content="website">
<meta property="og:site_name" content="Sanitas Perú">
<meta property="og:locale" content="es_PE">
<meta property="og:title" content="{e(OG_TITULO)}">
<meta property="og:description" content="{e(OG_DESCRIPCION)}">
<meta property="og:url" content="{e(url)}">
<meta property="og:image" content="{e(img)}">
<meta property="og:image:secure_url" content="{e(img)}">
<meta property="og:image:type" content="image/jpeg">
<meta property="og:image:width" content="1200">
<meta property="og:image:height" content="630">
<meta property="og:image:alt" content="Sofi, la agente virtual de Sanitas Perú">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:title" content="{e(OG_TITULO)}">
<meta name="twitter:description" content="{e(OG_DESCRIPCION)}">
<meta name="twitter:image" content="{e(img)}">"""


@app.get("/app")
def pwa_pantalla():
    return FileResponse("static/app.html", media_type="text/html",
                        headers={"Cache-Control": "no-cache"})


@app.get("/app-sw.js")
def pwa_service_worker():
    return FileResponse("static/app/sw.js", media_type="application/javascript",
                        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/app"})


@app.get("/app/i")
def pwa_abrir_enlace():
    """Puerta de los enlaces de los SMS. Si se abrió dentro del app (Android la abre sola cuando está instalada) o
    el navegador sabe que el app está instalada, sigue al app (/app) con los mismos parámetros; si no, a la página
    web del widget, como siempre. Los parámetros (wcs, ad, af, ac, es) los lee el widget en cualquiera de los dos."""
    web = (supervisor.obtener_configuracion("widget_url") or "").strip() or SMS_INVITACION_LINK.split("?")[0]
    html = """<!doctype html><html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Sofi — Chat oficial de Sanitas Perú</title>
__OG__
<link rel="manifest" href="/app/manifest.webmanifest"><meta name="theme-color" content="#0A4C8C">
<link rel="icon" href="/app/icon-192.png"><link rel="apple-touch-icon" href="/app/apple-touch-icon.png">
<style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0A4C8C;color:#fff;
font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;font-size:15px}</style></head>
<body><div>Abriendo el chat de Sanitas…</div><script>
(async function () {
  var WEB = __WEB__;
  var q = location.search.replace(/^[?]/, "");
  var enApp = window.matchMedia("(display-mode: standalone)").matches || navigator.standalone === true;
  if (!enApp && navigator.getInstalledRelatedApps) {
    try {
      var apps = await Promise.race([navigator.getInstalledRelatedApps(),
        new Promise(function (ok) { setTimeout(function () { ok([]); }, 600); })]);
      enApp = !!(apps && apps.length);
    } catch (e) { /* sigue a la web */ }
  }
  location.replace(enApp ? "/app" + (q ? "?" + q : "") : WEB + (q ? (WEB.indexOf("?") >= 0 ? "&" : "?") + q : ""));
})();
</script></body></html>""".replace("__WEB__", json.dumps(web).replace("<", "\\u003c")).replace(
        "__OG__", _meta_og(f"{_URL_PUBLICA}/app"))
    return Response(html, media_type="text/html", headers={"Cache-Control": "no-store"})


# ---- Línea Preferente: PWA propia (brokers, RR.HH., Postventa) — ver linea_preferente.py ----
@app.get("/preferente")
def pwa_preferente():
    return FileResponse("static/preferente.html", media_type="text/html", headers={"Cache-Control": "no-cache"})


_ARCHIVOS_PREFERENTE = {
    "manifest.webmanifest": "application/manifest+json",
    "icon-192.png": "image/png", "icon-512.png": "image/png", "icon-maskable-512.png": "image/png",
    "apple-touch-icon.png": "image/png", "favicon-64.png": "image/png",
}


@app.get("/preferente/{archivo}")
def pwa_preferente_archivo(archivo: str):
    """Manifest e íconos de la PWA de la Línea Preferente (isotipo de Sanitas + estrella dorada)."""
    tipo = _ARCHIVOS_PREFERENTE.get(archivo)
    if not tipo:
        raise HTTPException(status_code=404, detail="No encontrado")
    cache = "no-cache" if archivo.endswith(".webmanifest") else "public, max-age=86400"
    return FileResponse(os.path.join("static/preferente", archivo), media_type=tipo, headers={"Cache-Control": cache})


@app.get("/preferente-sw.js")
def pwa_preferente_service_worker():
    # Mismo service worker del app de Sofi (avisos push); aquí solo cambia el alcance.
    return FileResponse("static/app/sw.js", media_type="application/javascript",
                        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/preferente"})


@app.get("/app/{archivo}")
def pwa_archivo(archivo: str):
    tipo = _ARCHIVOS_APP.get(archivo)
    if not tipo:
        raise HTTPException(status_code=404, detail="No encontrado")
    return FileResponse(os.path.join("static/app", archivo), media_type=tipo,
                        headers={"Cache-Control": "public, max-age=3600"})


# Segunda capa de defensa contra XSS (además del escapeHtml() del lado del
# cliente) para las 4 consolas internas: aunque algo se cuele sin escapar,
# el navegador se niega a ejecutar código venido de otro origen, a incrustar
# la página dentro de un iframe ajeno (anti-clickjacking), o a cargar objetos
# insertados dinámicamente (plugins, <object>). 'unsafe-inline' en script/
# style sigue siendo necesario porque estas consolas usan <script> y estilos
# inline — no reemplaza el escapado de datos, es una capa adicional.
_CSP_CONSOLA = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: https://storage.googleapis.com; "
    "media-src 'self' https://storage.googleapis.com; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)
_HEADERS_CONSOLA = {
    # Siempre revalidar: así, tras un deploy, las consolas cargan la versión nueva sin Ctrl+F5.
    "Cache-Control": "no-cache",
    "Content-Security-Policy": _CSP_CONSOLA,
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
}


# ---------------------------------------------------------------------------
# Versión: tras un deploy, las consolas siguen conectadas en vivo a la versión anterior (Cloud Run no corta esas
# conexiones) y los clientes nuevos entran por la nueva, así que sus mensajes llegan tarde a la asesora. Cada
# consola compara cada minuto esta versión con la de su conexión: si cambió, se reconecta sola; si además cambió
# su pantalla (asesor.html / supervisor.html), muestra "Hay una versión nueva · Actualizar".
# ---------------------------------------------------------------------------
VERSION_SERVIDOR = os.environ.get("K_REVISION") or f"local-{int(time.time())}"
_ARCHIVOS_PANTALLA = {"asesor": ("static/asesor.html", "static/formatos_menu.js", "static/reembolsos_doc.js"),
                      "supervisor": ("static/supervisor.html", "static/supervisor_resumen.js", "static/formatos_menu.js",
                                     "static/reembolsos_doc.js", "static/linea_preferente.js")}
_hash_pantallas: dict = {}


def _version_consolas() -> dict:
    if not _hash_pantallas:
        for nombre, archivos in _ARCHIVOS_PANTALLA.items():
            h = hashlib.sha1()
            for a in archivos:
                try:
                    with open(a, "rb") as f:
                        h.update(f.read())
                except OSError:
                    pass
            _hash_pantallas[nombre] = h.hexdigest()[:12]
    return {"servidor": VERSION_SERVIDOR, "pantallas": dict(_hash_pantallas)}


@app.get("/consola/version")
def consola_version():
    return JSONResponse(_version_consolas(), headers={"Cache-Control": "no-store"})


@app.get("/asesor")
def consola_asesor():
    """Consola de asesor — URL fija que cada asesor guarda en favoritos."""
    return FileResponse("static/asesor.html", media_type="text/html", headers=_HEADERS_CONSOLA)


@app.get("/static/supervisor_resumen.js")
def supervisor_resumen_js():
    """Tabla resumen de asesores de la consola de supervisor (se carga desde supervisor.html)."""
    return FileResponse("static/supervisor_resumen.js", media_type="application/javascript", headers=_HEADERS_CONSOLA)


@app.get("/static/formatos_menu.js")
def formatos_menu_js():
    """Menú «Formatos» (envío por correo y búsqueda de firmados) de las consolas de asesor y supervisor."""
    return FileResponse("static/formatos_menu.js", media_type="application/javascript", headers=_HEADERS_CONSOLA)


@app.get("/static/reembolsos_doc.js")
def reembolsos_doc_js():
    """Módulo «Documentación de reembolsos» (asesores, supervisores y médicos auditores). Lo carga formatos_menu.js."""
    return FileResponse("static/reembolsos_doc.js", media_type="application/javascript", headers=_HEADERS_CONSOLA)


@app.get("/static/formatos_seguimiento.js")
def formatos_seguimiento_js():
    """Vista «Seguimiento de formatos» (+ resumen del supervisor). Lo carga formatos_menu.js al abrirla."""
    return FileResponse("static/formatos_seguimiento.js", media_type="application/javascript", headers=_HEADERS_CONSOLA)


@app.get("/static/linea_preferente.js")
def linea_preferente_js():
    """Módulo «Línea Preferente» de la consola de supervisor (contactos aprobados + alerta). Lo carga supervisor.html."""
    return FileResponse("static/linea_preferente.js", media_type="application/javascript", headers=_HEADERS_CONSOLA)


@app.get("/supervisor")
def consola_supervisor():
    """Consola de supervisor — URL fija."""
    return FileResponse("static/supervisor.html", media_type="text/html", headers=_HEADERS_CONSOLA)


@app.get("/editor")
def consola_editor():
    """Editor de textos y orden de botones del bot — URL fija."""
    return FileResponse("static/editor.html", media_type="text/html", headers=_HEADERS_CONSOLA)


@app.get("/dashboard")
def consola_dashboard():
    """Dashboard de estadísticas de conversaciones — URL fija."""
    return FileResponse("static/dashboard.html", media_type="text/html", headers=_HEADERS_CONSOLA)


@app.post("/editor/subir-imagen")
async def subir_imagen_editor(file: UploadFile = File(...), authorization: str | None = Header(None)):
    """
    Sube contenido del bot (imágenes de menús/bienvenida, o un PDF adjunto —
    p.ej. los formatos de Reembolsos o la carta de tarifas) a un bucket
    DISTINTO al de las recetas — este es de lectura pública y permanente,
    porque es contenido de marca/formularios, no datos de salud de un paciente.
    Necesita la variable de entorno GCS_CONTENIDO_BUCKET.

    El mismo campo "imagen_url" del nodo se usa para ambos casos — el widget
    ya sabe mostrar un <img> si es imagen, o un botón de descarga si es PDF.
    """
    await asyncio.to_thread(_verificar_editor, authorization)

    content_type = file.content_type or ""
    es_pdf = content_type == "application/pdf"
    if not content_type.startswith("image/") and not es_pdf:
        raise HTTPException(status_code=400, detail="Solo se permiten imágenes o PDF")

    contenido = await file.read()
    if len(contenido) > 10 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Archivo muy grande (máximo 10 MB)")

    extension = (file.filename or "").split(".")[-1] if "." in (file.filename or "") else ("pdf" if es_pdf else "jpg")
    nombre_archivo = f"bot-content/{uuid.uuid4()}.{extension}"

    bucket_nombre = os.environ.get("GCS_CONTENIDO_BUCKET", "sanitas-webchat-contenido")
    await asyncio.to_thread(_subir_a_bucket, bucket_nombre, nombre_archivo, contenido, file.content_type)

    return {"url": f"https://storage.googleapis.com/{bucket_nombre}/{nombre_archivo}"}


# Cliente de Storage y credenciales compartidos. Antes, CADA imagen que se abría creaba un cliente nuevo y
# refrescaba el token (2 llamadas de red extra) además de la firma con la API de IAM, y todo eso dentro del
# hilo principal: una consola cargando una conversación con varias fotos congelaba el servidor completo.
_gcs_lock = threading.Lock()
_gcs_cliente_firmas = None
_gcs_credenciales = None
# URLs firmadas recientes: (ruta, minutos, descargar_como) -> (url, vence_monotonic). Una URL firmada por
# 15 min se reutiliza mientras le queden al menos 5 min (abrir la misma foto otra vez no vuelve a firmar).
_firmas_cache: dict = {}
_FIRMA_MARGEN_SEG = 300
_FIRMAS_CACHE_MAX = 5000


# Cartas de tarifas (cartas_tarifas.py): van en un bucket PRIVADO aparte (GCS_CARTAS_BUCKET), con su nombre original
# (lleva el nombre y el documento del cliente). Por eso NO usan el prefijo "webchat/": ningún enlace que acepte
# rutas de "webchat/" (p. ej. /receta-correo, sin login) puede pedirlas. Solo las abren el staff con sesión
# (/archivo-receta) y el cliente de la conversación a la que se le envió (/widget/archivo, ver ahí).
PREFIJO_CARTAS = "cartas-tarifas/"


def _bucket_para(ruta: str | None) -> str:
    """Nombre del bucket donde está ese objeto."""
    if (ruta or "").startswith(PREFIJO_CARTAS) and os.environ.get("GCS_CARTAS_BUCKET"):
        return os.environ["GCS_CARTAS_BUCKET"]
    return os.environ["GCS_BUCKET"]


def _gcs_bucket_y_credenciales(ruta: str | None = None):
    global _gcs_cliente_firmas, _gcs_credenciales
    with _gcs_lock:
        if _gcs_cliente_firmas is None:
            _gcs_cliente_firmas = storage.Client()
        if _gcs_credenciales is None:
            _gcs_credenciales, _ = google.auth.default()
        # Solo se refresca cuando el token venció o está por vencer (dura ~1 hora).
        if not _gcs_credenciales.valid or not getattr(_gcs_credenciales, "token", None):
            _gcs_credenciales.refresh(google.auth.transport.requests.Request())
        return _gcs_cliente_firmas.bucket(_bucket_para(ruta)), _gcs_credenciales


def _generar_url_firmada(nombre_archivo: str, minutos: int = 60, descargar_como: str | None = None) -> str:
    """Firma una URL de corta duración para un objeto del bucket privado de
    recetas. Se llama al vuelo cada vez que alguien necesita VER el archivo —
    nunca se persiste una URL firmada en la base de datos, porque expira
    (acá está el bug que reportó Miguel: una firmada guardada permanentemente
    se vuelve inaccesible en cuanto pasa su expiración).
    Hace llamadas de red (API de IAM): NO llamarla directo desde una función async; usar asyncio.to_thread
    o un endpoint def."""
    clave = (nombre_archivo, minutos, descargar_como)
    ahora = time.monotonic()
    guardada = _firmas_cache.get(clave)
    if guardada and guardada[1] - ahora > _FIRMA_MARGEN_SEG:
        return guardada[0]

    bucket, credentials = _gcs_bucket_y_credenciales(nombre_archivo)
    blob = bucket.blob(nombre_archivo)

    # Cloud Run no tiene una llave privada local para firmar — hay que pasarle
    # explícitamente el email + access_token para que use la IAM Credentials API
    # (requiere el rol roles/iam.serviceAccountTokenCreator sobre sí mismo).
    url = blob.generate_signed_url(
        version="v4",
        expiration=timedelta(minutes=minutos),
        method="GET",
        service_account_email=credentials.service_account_email,
        access_token=credentials.token,
        # Con esto el navegador DESCARGA el archivo en vez de mostrarlo (sin
        # necesitar CORS en el bucket). Solo se usa cuando el asesor/supervisor
        # pulsa "Descargar" en el visor de imágenes.
        **({"response_disposition": f'attachment; filename="{descargar_como}"'} if descargar_como else {}),
    )
    if len(_firmas_cache) >= _FIRMAS_CACHE_MAX:
        for k in [k for k, v in list(_firmas_cache.items()) if v[1] - ahora <= _FIRMA_MARGEN_SEG]:
            _firmas_cache.pop(k, None)
        if len(_firmas_cache) >= _FIRMAS_CACHE_MAX:
            _firmas_cache.clear()
    _firmas_cache[clave] = (url, ahora + minutos * 60)
    return url



api_handlers.FIRMAR_URL = _generar_url_firmada   # receta en varias imágenes: firmarlas de nuevo al procesar

def _subir_a_bucket(bucket_nombre: str, nombre_archivo: str, contenido: bytes, content_type: str | None):
    """Sube un objeto a Cloud Storage (llamada de red: usar con asyncio.to_thread)."""
    with _gcs_lock:
        global _gcs_cliente_firmas
        if _gcs_cliente_firmas is None:
            _gcs_cliente_firmas = storage.Client()
        cliente = _gcs_cliente_firmas
    cliente.bucket(bucket_nombre).blob(nombre_archivo).upload_from_string(contenido, content_type=content_type)


def _descargar_de_bucket(nombre_archivo: str) -> bytes:
    """Descarga un objeto del bucket del webchat (llamada de red: usar fuera del hilo principal)."""
    with _gcs_lock:
        global _gcs_cliente_firmas
        if _gcs_cliente_firmas is None:
            _gcs_cliente_firmas = storage.Client()
        cliente = _gcs_cliente_firmas
    return cliente.bucket(_bucket_para(nombre_archivo)).blob(nombre_archivo).download_as_bytes()


# Autorización de siniestralidad (siniestralidad.py): guarda y lee sus archivos en el mismo bucket.
siniestralidad.SUBIR = lambda ruta, contenido, tipo: _subir_a_bucket(os.environ["GCS_BUCKET"], ruta, contenido, tipo)
siniestralidad.DESCARGAR = _descargar_de_bucket
siniestralidad.URL_PUBLICA = _URL_PUBLICA


# Documentos de oficina permitidos en /upload: extensión -> content-type
# canónico. No se incluyen formatos con macros (.xlsm, .docm).
_DOCUMENTOS_OFIMATICA = {
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "xls": "application/vnd.ms-excel",
    "csv": "text/csv",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "doc": "application/msword",
}


def _firma_documento_valida(extension: str, contenido: bytes) -> bool:
    """xlsx/docx son ZIP ('PK\\x03\\x04'); xls/doc son OLE2 (D0 CF 11 E0); csv es
    texto plano (sin bytes nulos). Evita que un ejecutable renombrado a .xlsx
    quede guardado y se sirva como si fuera un documento."""
    if extension in ("xlsx", "docx"):
        return contenido.startswith(b"PK\x03\x04")
    if extension in ("xls", "doc"):
        return contenido.startswith(b"\xd0\xcf\x11\xe0")
    if extension == "csv":
        return b"\x00" not in contenido[:4096]
    return False


_EXT_IMAGEN_POR_TIPO = {"image/jpeg": "jpg", "image/jpg": "jpg", "image/pjpeg": "jpg", "image/png": "png",
                        "image/gif": "gif", "image/webp": "webp", "image/bmp": "bmp"}
# Tamaño máximo de lo que sube el cliente. 20 MB: un PDF escaneado de varias páginas pasa fácil los 10 MB
# (se rechazaban recetas de ~12 MB). Las fotos se reducen en el servidor (_normalizar_imagen). El widget usa el mismo
# límite para avisar ANTES de subir (MAX_SUBIDA_BYTES en widget.js).
_MAX_SUBIDA_BYTES = 20 * 1024 * 1024
_MAX_SUBIDA_AUDIO_BYTES = 5 * 1024 * 1024

_EXT_IMAGEN_NOMBRE = {"jpg", "jpeg", "jpe", "jfif", "png", "gif", "webp", "bmp", "heic", "heif", "heics", "avif", "tif", "tiff"}


def _tipo_imagen_real(contenido: bytes) -> str | None:
    """Deduce el formato por la FIRMA del archivo (no por el nombre ni el content-type, que los celulares mandan
    mal): devuelve jpg|png|gif|webp|bmp|heic|avif|tiff, o None si no parece una imagen."""
    c = contenido[:16]
    if c[:3] == b"\xff\xd8\xff":
        return "jpg"
    if c[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if c[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if c[:4] == b"RIFF" and c[8:12] == b"WEBP":
        return "webp"
    if c[:2] == b"BM":
        return "bmp"
    if c[:4] in (b"II*\x00", b"MM\x00*"):
        return "tiff"
    if c[4:8] == b"ftyp":
        marca = c[8:12]
        if marca in (b"avif", b"avis"):
            return "avif"
        if marca in (b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1", b"heif"):
            return "heic"
    return None


# Conversión de HEIC/AVIF/TIFF a JPG: tope de tamaño y de conversiones simultáneas, para que una o varias
# imágenes enormes no agoten la memoria de la única instancia. 50 MP deja pasar las fotos de 48 MP de los
# iPhone recientes (~150 MB al decodificar); 2 a la vez como máximo.
_MAX_PIXELES_CONVERSION = 50_000_000
_conversiones_imagen = threading.BoundedSemaphore(2)


def _normalizar_imagen(contenido: bytes, content_type: str, nombre: str) -> tuple[bytes, str, str] | None:
    """Para imágenes: (contenido, extension, content_type) ya normalizados, o None si NO es una imagen.
    - La extensión sale del formato real, no del nombre (un 'Captura 10.44.12' ya no queda como archivo '.12').
    - HEIC/HEIF (iPhone), AVIF y TIFF se convierten a JPEG para que se vean en Windows y en el navegador.
    - Se aplica la orientación EXIF para que la foto no salga girada."""
    real = _tipo_imagen_real(contenido)
    ext_nombre = nombre.rsplit(".", 1)[-1].lower() if "." in nombre else ""
    if real is None:
        # Firma desconocida: si dice ser imagen se deja pasar como estaba (no se rompe lo que ya funcionaba).
        if (content_type or "").startswith("image/") and (content_type or "") in _EXT_IMAGEN_POR_TIPO:
            return contenido, _EXT_IMAGEN_POR_TIPO[content_type], content_type
        return None
    if real in ("jpg", "png", "gif", "webp", "bmp"):
        tipo = {"jpg": "image/jpeg", "png": "image/png", "gif": "image/gif", "webp": "image/webp", "bmp": "image/bmp"}[real]
        return contenido, real, tipo
    try:
        from PIL import Image, ImageOps
        Image.MAX_IMAGE_PIXELS = _MAX_PIXELES_CONVERSION
        if real in ("heic", "avif"):
            import pillow_heif
            pillow_heif.register_heif_opener()
        with _conversiones_imagen:
            img = Image.open(io.BytesIO(contenido))   # solo lee la cabecera: aquí todavía no se decodifica
            ancho, alto = img.size
            if ancho * alto > _MAX_PIXELES_CONVERSION:
                # Una imagen chica en bytes puede pedir GB de memoria al decodificarla (y hay UNA sola
                # instancia: si se queda sin memoria se caen todas las conversaciones). Se guarda tal cual.
                logging.getLogger(__name__).warning(
                    "Imagen %s de %sx%s px supera el límite de conversión; se guarda sin convertir", real, ancho, alto)
                return contenido, real if real != "heic" else (ext_nombre or "heic"), content_type or "application/octet-stream"
            img = ImageOps.exif_transpose(img)
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            salida = io.BytesIO()
            img.save(salida, format="JPEG", quality=92, optimize=True)
            return salida.getvalue(), "jpg", "image/jpeg"
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).exception("No se pudo convertir la imagen %s a JPEG; se guarda tal cual", real)
        return contenido, real if real != "heic" else (ext_nombre or "heic"), content_type or "application/octet-stream"


def _autorizar_subida(authorization: str | None, conversacion_id: int | None, sesion_token: str | None):
    """Staff con JWT, o el widget dueño de la conversación. Lanza HTTPException si no corresponde."""
    if authorization and authorization.startswith("Bearer "):
        staff_id = auth.decodificar_token(authorization[len("Bearer "):])
        if staff_id is not None and _obtener_rol(staff_id) is not None:
            return
        # Línea Preferente: un miembro del grupo sube un archivo a un tema (conversacion_id de ese tema).
        contacto = lp_grupos.leer_token(authorization[len("Bearer "):])
        if contacto is not None:
            if conversacion_id and lp_grupos.conversacion_de_miembro(contacto, conversacion_id):
                return
            raise HTTPException(status_code=403, detail="No autorizado")
    if not conversacion_id or not sesion_token:
        raise HTTPException(status_code=401, detail="No autorizado")
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT 1 FROM conversaciones c
                   JOIN usuarios_webchat u ON u.id = c.usuario_id
                   WHERE c.id = %s AND u.sesion_token = %s""",
                (conversacion_id, sesion_token),
            )
            if cur.fetchone() is None:
                raise HTTPException(status_code=403, detail="No autorizado")
    finally:
        release_connection(conn)


@app.post("/upload")
async def upload(
    file: UploadFile = File(...),
    conversacion_id: int | None = Form(None),
    sesion_token: str | None = Form(None),
    authorization: str | None = Header(None),
):
    """
    Recibe un archivo (imagen o PDF de receta) y lo sube a Cloud Storage.
    Necesita la variable de entorno GCS_BUCKET con el nombre del bucket
    (privado — sin acceso público, ver notas de deploy).

    Antes estaba completamente abierto (sin login, sin tamaño ni tipo de
    archivo validados) — cualquiera en internet podía subir lo que quisiera
    al bucket privado. Ahora lo usan dos tipos de llamante, cada uno con su
    propia forma de probar que tiene derecho a subir:
      - El WIDGET (paciente, sin login) manda conversacion_id + sesion_token,
        igual que /widget/archivo — solo puede si esa sesión es dueña de esa
        conversación.
      - Las consolas de asesor/supervisor (pegar una imagen con Ctrl+V para
        mandarla al paciente) mandan su propio JWT de staff en Authorization.
    Si no viene ninguna de las dos formas, o no valida, se rechaza. Además
    se aplican los mismos límites de tipo/tamaño que /editor/subir-imagen.

    Devuelve DOS cosas:
    - "url": una URL FIRMADA de 1 hora, para que el flujo del bot (p.ej.
      procesar-receta, que la descarga casi de inmediato) la use ya mismo.
    - "ruta": el nombre del objeto dentro del bucket (sin firmar). Es lo que
      se debe GUARDAR en la base de datos para referencia futura — una URL
      firmada nunca se persiste, porque expira; en su lugar, cuando un asesor
      o supervisor necesite VER el archivo más tarde, se pide una firmada
      NUEVA a /archivo-receta (autenticado) con esta ruta.
    """
    # Validación de permisos y subida a Storage en un hilo de trabajo: son llamadas a la base y a la red, y
    # un archivo de 20 MB tarda segundos en subir; en el hilo principal eso congelaba a todos los usuarios.
    await asyncio.to_thread(_autorizar_subida, authorization, conversacion_id, sesion_token)

    content_type = file.content_type or ""
    es_audio = content_type.startswith("audio/")

    # Excel/Word/CSV: se valida por EXTENSIÓN del nombre (no por content-type)
    # porque los navegadores/Windows mandan cualquier cosa para estos
    # (p.ej. un .csv llega como application/vnd.ms-excel, o un .xlsx como
    # application/octet-stream). Por eso se deduce el content-type canónico de
    # la extensión y se verifica la firma real del archivo más abajo.
    extension_original = (file.filename or "").rsplit(".", 1)[-1].lower() if "." in (file.filename or "") else ""
    tipo_documento = _DOCUMENTOS_OFIMATICA.get(extension_original)
    es_documento = tipo_documento is not None

    nombre_original = file.filename or ""
    contenido = await file.read()
    # PDF: muchos celulares (sobre todo al elegirlo desde WhatsApp, Drive o el gestor de archivos) lo mandan como
    # application/octet-stream o sin tipo. Se reconoce por el tipo, por la extensión o por su contenido (%PDF-),
    # y SIEMPRE se verifica que el contenido sea realmente un PDF.
    firma_pdf = b"%PDF-" in contenido[:1024]
    es_pdf = (content_type == "application/pdf" or extension_original == "pdf"
              or (firma_pdf and content_type in ("", "application/octet-stream", "binary/octet-stream")))
    # Algunos celulares/navegadores mandan la foto como application/octet-stream o con otro tipo: se deja pasar
    # si el NOMBRE parece de imagen y luego se verifica la firma real del archivo.
    parece_imagen = not es_pdf and (content_type.startswith("image/") or extension_original in _EXT_IMAGEN_NOMBRE)
    if not parece_imagen and not es_pdf and not es_audio and not es_documento:
        raise HTTPException(status_code=400, detail="Solo se permiten imágenes, PDF, audios, Excel, CSV o Word")

    limite = _MAX_SUBIDA_AUDIO_BYTES if es_audio else _MAX_SUBIDA_BYTES
    if len(contenido) > limite:
        raise HTTPException(status_code=400, detail="Archivo muy grande")
    if es_pdf and not firma_pdf:
        raise HTTPException(status_code=400, detail="El archivo no es un PDF válido")
    if es_documento and not _firma_documento_valida(extension_original, contenido):
        raise HTTPException(status_code=400, detail="El archivo no es un documento válido")

    # Los navegadores graban audio como webm/opus (Chrome/Edge/Firefox) u
    # ogg/mp4 (Safari) — el nombre real del archivo que manda MediaRecorder
    # casi nunca trae extensión útil, así que se deduce del content-type.
    _EXTENSIONES_AUDIO = {
        "audio/webm": "webm", "audio/ogg": "ogg", "audio/mp4": "m4a",
        "audio/mpeg": "mp3", "audio/wav": "wav", "audio/x-wav": "wav",
    }
    if es_audio:
        extension = _EXTENSIONES_AUDIO.get(content_type.split(";")[0].strip(), "webm")
    elif es_documento:
        extension = extension_original
    else:
        extension = "pdf" if es_pdf else ((file.filename or "").split(".")[-1] if "." in (file.filename or "") else "jpg")
    tipo_subida = tipo_documento if es_documento else ("application/pdf" if es_pdf else file.content_type)
    if parece_imagen and not es_pdf and not es_audio and not es_documento:
        norm = await asyncio.to_thread(_normalizar_imagen, contenido, content_type, nombre_original)
        if norm is None:
            raise HTTPException(status_code=400, detail="El archivo no es una imagen válida")
        contenido, extension, tipo_subida = norm
    nombre_archivo = f"webchat/{uuid.uuid4()}.{extension}"

    await asyncio.to_thread(_subir_a_bucket, os.environ["GCS_BUCKET"], nombre_archivo, contenido, tipo_subida)

    await asyncio.to_thread(_guardar_nombre_archivo, nombre_archivo, nombre_original, conversacion_id)
    url = await asyncio.to_thread(_generar_url_firmada, nombre_archivo, 60)
    return {"url": url, "ruta": nombre_archivo}


# Nombre original de cada archivo subido (en el bucket se guarda como webchat/<uuid>.<ext>): para mostrar
# "receta_octubre.pdf" en vez de "Documento PDF". Tabla: migracion_nombres_archivos.sql. Si aún no existe, no se
# guarda ni se muestra el nombre, sin errores.
_NOMBRES_GENERICOS = {"blob", "image", "imagen", "file", "archivo", "audio", "recording", "grabacion"}


def _limpiar_nombre_archivo(nombre) -> str | None:
    base = re.split(r"[\\/]", str(nombre or ""))[-1]
    base = "".join(c for c in base if c.isprintable()).strip()[:150]
    if not base or base.rsplit(".", 1)[0].lower() in _NOMBRES_GENERICOS:
        return None
    return base


def _guardar_nombre_archivo(ruta: str, nombre_original, conversacion_id=None):
    nombre = _limpiar_nombre_archivo(nombre_original)
    if not nombre:
        return
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""INSERT INTO archivos_nombres (ruta, nombre, conversacion_id, creado_en)
                           VALUES (%s, %s, %s, %s) ON CONFLICT (ruta) DO NOTHING""",
                        (ruta, nombre, int(conversacion_id) if str(conversacion_id or "").isdigit() else None,
                         datetime.now(LIMA_TZ)))
        conn.commit()
    except Exception as e:  # noqa: BLE001 — un nombre que no se guarda no debe impedir el envío del archivo
        conn.rollback()
        logger.warning("No se guardó el nombre del archivo %s: %s", ruta, str(e)[:150])
    finally:
        release_connection(conn)


def _nombres_de_archivos(cur, rutas) -> dict:
    """{ruta: nombre original} de las rutas dadas ({} si la tabla aún no existe)."""
    rutas = [r for r in set(rutas) if r]
    if not rutas:
        return {}
    try:
        cur.execute("SAVEPOINT nombres_archivos")
        cur.execute("SELECT ruta, nombre FROM archivos_nombres WHERE ruta = ANY(%s)", (rutas,))
        nombres = dict(cur.fetchall())
        cur.execute("RELEASE SAVEPOINT nombres_archivos")
        return nombres
    except Exception:  # noqa: BLE001
        cur.execute("ROLLBACK TO SAVEPOINT nombres_archivos")
        return {}


def _verificar_staff_por_query(token: str | None) -> int:
    """Para endpoints que se abren desde un <a href> o <img src> directo
    (no se le puede poner un header Authorization a un click), así que el
    token viaja como query param — mismo patrón que ya usan /ws/asesor y
    /ws/supervisor. Cualquier asesor/supervisor/editor activo con sesión
    vigente puede pedir la URL firmada; no hace falta un rol específico,
    ya es información que ese archivo ya le llegó a alguno de ellos por chat."""
    if not token:
        raise HTTPException(status_code=401, detail="Falta el token")
    asesor_id = auth.decodificar_token(token)
    if asesor_id is None:
        raise HTTPException(status_code=401, detail="Token inválido o expirado")
    rol = _obtener_rol(asesor_id)
    if rol is None:
        raise HTTPException(status_code=403, detail="Cuenta inactiva")
    return asesor_id


@app.get("/archivo-receta")
def ver_archivo_receta(ruta: str, token: str | None = None, descargar: bool = False):
    """
    Genera una URL firmada NUEVA (corta duración) para que un asesor o
    supervisor autenticado pueda ver un archivo que el paciente subió
    (receta, foto, etc.), sin exponer el bucket como público y sin guardar
    nunca una URL firmada permanente en la base de datos.

    Uso: <a href="{urlBase}/archivo-receta?ruta=webchat/xxx.jpg&token={jwt}">
    Redirige (302) a la URL firmada — el navegador la sigue automáticamente,
    tanto en un click de <a> como en un <img src>.
    """
    _verificar_staff_por_query(token)

    # La ruta SIEMPRE debe quedar dentro de "webchat/" (carpeta de archivos
    # subidos por pacientes) — nunca se debe poder pedir un objeto arbitrario
    # del bucket ni salir de esa carpeta con "..". Excepción: las cartas de tarifas (bucket privado aparte).
    if not ruta or ".." in ruta or not (ruta.startswith("webchat/") or ruta.startswith(PREFIJO_CARTAS)):
        raise HTTPException(status_code=400, detail="Ruta inválida")

    nombre_descarga = None
    if descargar:
        # Nombre seguro (solo el último tramo de la ruta, sin comillas ni
        # saltos de línea que rompan el header Content-Disposition).
        base = os.path.basename(ruta)
        nombre_descarga = re.sub(r"[^A-Za-z0-9._\-]", "_", base)[:120] or "imagen"
    url = _generar_url_firmada(ruta, minutos=15, descargar_como=nombre_descarga)
    return RedirectResponse(url)


# Archivos cuya ruta quedó publicada en un log (rendimiento.zip) del repositorio de GitHub: /receta-correo no los abre
# (sí se ven en Sofi Desk). Se guarda solo la huella SHA-256 de cada ruta, para no volver a publicarlas.
# Para quitar este bloqueo basta con dejarlo así: _RECETAS_EXPUESTAS = frozenset()
_RECETAS_EXPUESTAS = frozenset("""
00a0bfa3ed3da219 06de78fe5b627e19 08b8452869e20ce3 0f61711121ddaae4 104cd2f81cfe5c4b 13c1901f580d46c0 17965d6677261ae0
18d270234cbf4a14 194b4fea8d6e970b 1a3e16ba5604fd1a 1aa1e86503a25803 1bffedd56e485d21 1d82b8438898e97b 1e03597a08550f37
1f40e35600f6e256 20a90b70d3f5dbb0 286f0cf8fcce5b88 290925632cd746cd 2b0b15a89af0b963 2dfad916fe3328a5 2e434ca528c1eda8
2f11652eb7c68172 2fbc5fa44f74f047 34417b154f447bfd 348d28d2cc321e81 3b090644a70fe19c 3d7759bab4d1a7e7 41fd9ef2dceb6aa9
42477cb3366a0391 46f0bf7931b4b03e 4ba4d3ec15ae7e11 4c4651d5838ed004 4cd5d7908be5b1a6 5321df068d191ac3 54e0ec90afb86d13
555bc5b96e7ef4ba 56f69244c69a51ef 5c6849b58f68343c 5cf86608340d540e 5eb6b6dbb60d335d 5ecc8ee513046cc9 60772626224666c6
6304606ed2d462b6 63aaed7a2ded2714 64484046ec881165 658467f776b7ebda 6ba3a19c78a0ef70 6f2816cdbcf1f3af 6f8e40a90dd25960
7158fb3a2259a1fd 716a25a1a84452b2 72db225ab0940ed8 76652868d393df11 773375b05c7a0d3e 7c50cc9dc8183efd 7d7a641752f4885c
800bf7506c040475 8030aac6323f5f62 82754caed8055219 82c47846b41d16ec 83ec25f9b40d866d 8b6e8bf46260555c 8ebb4dda5208253c
918b5e83deabb057 97871fc129787521 9c3b68e94e583c52 9c76ab4acefbcc4d 9c7d7fe433c9b339 a1baeae50d9a578d a316f232ea5fcb3a
a60253e3063b019d acc158478ab0e36f ad98bed0df218f09 ae6848c0f81c6e73 aea1baa484cd234b aeb630e18ca53d96 b0436db33c6bdb99
b0b1e1eba132ca81 b1fe5d0c01331eb4 b26e36c49dc9f330 b62ceaed8c530fed b6751e3589805996 b6c3bbc32bdecb28 bd1d920dd9dec5a4
bfb06c87b120743d c028ad845d3e6ca9 c13ed54605f26f56 ca329c6c944235e1 ccd96bbec204ce17 cd7f95ed1b6fe85c cd8527a68c253212
cfb544a27ff9f6f9 d105ccdf5dae6984 d1fbc3bfc6e6b8bb db74bbddd73138ce dd6a2b91a682f516 dfd20c45ce7df9d3 e0dcfa63413b7ac9
e10518b4804a6e0c e29c079d0b4a10a8 e3395bcd7a075f57 e417989b38cf23c6 e60c8aaa7c0e1e59 e956ba40aeffaf9f eb06f7072658b9eb
ecb5b1a0e1b8d588 ee18675cee17b6f5 ee55aba043d87cf1 f02dd1408f9acdb7 f2cac1e69c17db3c f405bd896a83653b f4fbabf9de8499f0
f7079e313c6cf8cd f7cd559372e97964 f9c86db7b904401a fcd8e626cf8f0dca
""".split())


@app.get("/receta-correo")
def ver_receta_correo(ruta: str):
    """
    Variante de /archivo-receta SIN login de staff — es el link que se manda
    por correo a las asesoras cuando llega una receta nueva (ver
    api_handlers._enviar_correo_receta_asesoras). Ese correo va a un buzón
    compartido (sofimedicamentos@sanitasperu.com), no a la sesión de un
    asesor puntual, así que no hay un JWT que pedirle antes de redirigir.

    El nombre de objeto es un UUID (no adivinable ni listable) y queda
    restringido a la carpeta "webchat/", igual que /archivo-receta — el nivel
    de exposición es menor al que tenía el bucket público que usaba este
    mismo flujo en WhatsApp (ahí todo el bucket era público; acá solo se
    puede pedir, uno por uno, un archivo puntual ya conocido).
    """
    # Receta en varias imágenes: "ruta" trae todas separadas por coma -> página con todas (cada una abre la suya).
    rutas = [r.strip() for r in (ruta or "").split(",") if r.strip()][:10]
    if not rutas or any(".." in r or not r.startswith("webchat/") for r in rutas):
        raise HTTPException(status_code=400, detail="Ruta inválida")
    if any(hashlib.sha256(r.encode()).hexdigest()[:16] in _RECETAS_EXPUESTAS for r in rutas):
        return HTMLResponse("<meta charset='utf-8'><p style='font:16px system-ui;padding:24px'>Este enlace fue desactivado "
                            "por seguridad. Pide la receta a tu contacto de Sanitas.</p>", status_code=403,
                            headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex"})
    if len(rutas) == 1:
        return RedirectResponse(_generar_url_firmada(rutas[0], minutos=15))

    tarjetas = []
    for i, r in enumerate(rutas, 1):
        url = html_lib.escape(_generar_url_firmada(r, minutos=60))
        es_pdf = r.lower().endswith(".pdf")
        vista = ('<div class="pdf">📄 PDF</div>' if es_pdf
                 else f'<img src="{url}" alt="Imagen {i} de la receta" loading="lazy">')
        tarjetas.append(f'<a class="img" href="{url}" target="_blank" rel="noopener">{vista}'
                        f'<span>Imagen {i} de {len(rutas)} · abrir</span></a>')
    pagina = f"""<!doctype html><html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Receta ({len(rutas)} imágenes)</title>
<style>body{{margin:0;font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;background:#F4F7FB;color:#10233A}}
h1{{font-size:18px;margin:18px 16px 4px}} p{{margin:0 16px 14px;color:#4A5B70;font-size:13px}}
.g{{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:12px;padding:0 16px 24px}}
.img{{display:block;background:#fff;border:1px solid #DCE5EF;border-radius:12px;overflow:hidden;text-decoration:none;color:#0A4C8C}}
.img img{{width:100%;height:360px;object-fit:contain;background:#EEF2F7;display:block}}
.pdf{{height:360px;display:grid;place-items:center;font-size:28px;background:#EEF2F7}}
.img span{{display:block;padding:9px 12px;font-size:13px;font-weight:600}}</style></head>
<body><h1>📄 Receta en {len(rutas)} imágenes</h1><p>Enlaces válidos por 60 minutos. Si vencen, vuelve a abrir el enlace del correo.</p>
<div class="g">{"".join(tarjetas)}</div></body></html>"""
    return HTMLResponse(pagina, headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex"})


@app.get("/receta-correo/{vence}/{firma}")
def ver_receta_correo_firmada(vence: str, firma: str, ruta: str):
    """Formato con firma y vencimiento que se usó por poco tiempo: los correos que ya salieron así siguen abriendo."""
    return ver_receta_correo(ruta)


# Orígenes externos permitidos para /widget/redirigir — un enlace generado
# por OTRO servicio (ej. "Generar Excel" de sofi-apis) y que el bot manda
# como texto plano dentro de un mensaje. Solo se permite redirigir a
# destinos que empiecen exactamente con uno de estos prefijos, para que
# este endpoint no se vuelva un "open redirect" que cualquiera pueda usar
# para reenviar a un sitio arbitrario con el dominio de Sanitas por delante.
_DESTINOS_REDIRIGIR_PERMITIDOS = (
    "https://storage.googleapis.com/sanitas-recetas-archivos/",
)


@app.get("/widget/redirigir")
async def redirigir_descarga(u: str):
    """
    Oculta, en el texto visible del chat, la URL real de un archivo que
    genera OTRO servicio (ej. el Excel de "Generar Excel", generado por
    sofi-apis) — en vez de mostrar esa URL tal cual en el mensaje del bot,
    el widget la reemplaza por un link corto a este mismo dominio con una
    etiqueta genérica ("⬇️ Descargar archivo"); recién al hacer clic, este
    endpoint decodifica el destino real y redirige (302).

    "u" viaje en base64 URL-safe (sin relleno "=") de la URL destino —
    codificado del lado del widget, ver base64UrlEncode() en widget.js.

    Como el destino final SÍ queda visible en la barra de direcciones del
    navegador una vez que la descarga arranca (es inevitable, ahí es donde
    vive el archivo de verdad), esto no lo oculta del todo — solo evita que
    se vea escrita en el mensaje del chat, que era el pedido concreto.
    """
    import base64
    relleno = "=" * (-len(u) % 4)
    try:
        destino = base64.urlsafe_b64decode((u + relleno).encode()).decode()
    except Exception:
        raise HTTPException(status_code=400, detail="Link inválido")

    if not destino.startswith(_DESTINOS_REDIRIGIR_PERMITIDOS):
        raise HTTPException(status_code=400, detail="Destino no permitido")

    return RedirectResponse(destino)


@app.get("/widget/archivo")
def ver_archivo_widget(conversacion_id: int, ruta: str, sesion_token: str):
    """
    Igual que /archivo-receta pero para el WIDGET (sin login de staff) — la
    persona nunca se autentica, así que en su lugar se valida que el
    sesion_token que trae sea justo el dueño de esa conversacion_id. Así solo
    puede pedir imágenes de SU PROPIA conversación, nunca de otra.

    Uso: <img src="{urlBase}/widget/archivo?conversacion_id=123&ruta=webchat/xxx.jpg&sesion_token=...">

    Cartas de tarifas (PREFIJO_CARTAS): además, tienen que haberse enviado en ESA conversación (su nombre se
    puede adivinar, a diferencia de los archivos de "webchat/", que llevan un UUID).
    """
    es_carta = (ruta or "").startswith(PREFIJO_CARTAS)
    if not ruta or ".." in ruta or not (ruta.startswith("webchat/") or es_carta):
        raise HTTPException(status_code=400, detail="Ruta inválida")
    if not sesion_token:
        raise HTTPException(status_code=401, detail="Falta la sesión")

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT 1 FROM conversaciones c
                   JOIN usuarios_webchat u ON u.id = c.usuario_id
                   WHERE c.id = %s AND u.sesion_token = %s""",
                (conversacion_id, sesion_token),
            )
            if cur.fetchone() is None:
                # Historial portable: una conversación de otro equipo con el mismo celular verificado (mismas reglas
                # que lo que el widget le muestra: _alcance_busqueda).
                alcance = _alcance_busqueda(cur, sesion_token, 0)
                permitido = False
                if alcance and alcance[1]:
                    cur.execute(
                        """SELECT 1 FROM conversaciones c
                           JOIN unnest(%s::bigint[], %s::timestamptz[]) AS d(uid, desde) ON d.uid = c.usuario_id
                           WHERE c.id = %s AND COALESCE(c.cerrado_en, now()) >= d.desde""",
                        (alcance[2], alcance[3], conversacion_id))
                    permitido = cur.fetchone() is not None
                if not permitido:
                    raise HTTPException(status_code=403, detail="No autorizado")
            if es_carta:
                cur.execute("""SELECT 1 FROM mensajes WHERE conversacion_id = %s AND tipo_contenido = 'archivo'
                                 AND contenido = %s LIMIT 1""", (conversacion_id, ruta))
                if cur.fetchone() is None:
                    raise HTTPException(status_code=403, detail="No autorizado")
    finally:
        release_connection(conn)

    url = _generar_url_firmada(ruta, minutos=15)
    return RedirectResponse(url)


def _staff_bearer(authorization: str | None) -> int:
    """Asesor, supervisor o editor con sesión vigente (Authorization: Bearer <jwt>)."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Falta el token")
    staff_id = auth.decodificar_token(authorization[len("Bearer "):])
    if staff_id is None or _obtener_rol(staff_id) is None:
        raise HTTPException(status_code=401, detail="Sesión no válida")
    return staff_id


@app.get("/asesor/archivos-cliente")
def archivos_de_la_empresa(conversacion_id: int, ruc: str | None = None, authorization: str | None = Header(None)):
    """📁 Archivos de la empresa (por RUC) para la consola: los que envió el cliente y los que guardó el asesor."""
    _staff_bearer(authorization)
    return archivos_cliente.para_asesor(conversacion_id, ruc)


class ArchivoEmpresa(BaseModel):
    conversacion_id: int
    ruc: str
    ruta: str
    nombre: str | None = None


@app.post("/asesor/archivos-cliente")
def guardar_archivo_empresa(datos: ArchivoEmpresa, authorization: str | None = Header(None)):
    """El asesor guarda un archivo (Excel, CSV o PDF, ya subido con /upload) en el perfil de la empresa."""
    staff_id = _staff_bearer(authorization)
    return archivos_cliente.registrar_desde_asesor(datos.conversacion_id, datos.ruc, datos.ruta[:300],
                                                   datos.nombre, staff_id)


@app.get("/conversacion-pdf")
def descargar_conversacion_pdf(conversacion_id: int, token: str | None = None):
    """
    Genera y devuelve un PDF con el historial completo de una conversación
    (cabecera con datos del paciente + burbujas de mensajes), para que un
    asesor o supervisor pueda descargarla y archivarla fuera del sistema.

    Uso: <a href="{urlBase}/conversacion-pdf?conversacion_id=123&token={jwt}">
    """
    staff_id = _verificar_staff_por_query(token)
    # Un supervisor de campaña solo descarga conversaciones de sus campañas.
    if not supervisor.conversacion_en_alcance(conversacion_id, supervisor.obtener_alcance(staff_id)):
        raise HTTPException(status_code=403, detail="Esa conversación es de una campaña que no tienes asignada")

    info = _obtener_info_conversacion(conversacion_id)
    if info is None:
        raise HTTPException(status_code=404, detail="Conversación no encontrada")
    historial = _obtener_historial(conversacion_id)
    pdf_bytes = _generar_pdf_conversacion(conversacion_id, info, historial)

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="conversacion_{conversacion_id}.pdf"'},
    )


# ---------------------------------------------------------------------------
# Manejo de conexiones WebSocket activas (en memoria del proceso — con
# --workers 1 y min-instances=1 esto es seguro para el volumen actual;
# ver nota de Redis pub/sub en el documento de diseño si se necesita
# escalar a más de una instancia más adelante).
# ---------------------------------------------------------------------------
class ConnectionManager:
    def __init__(self):
        self.widget_connections: dict[int, WebSocket] = {}       # conversacion_id -> ws
        # ¿El cliente está mirando el chat? (pestaña visible y panel abierto; lo informa el widget).
        # Si no, el aviso push sale al instante aunque la conexión siga abierta en segundo plano.
        self.widget_visible: dict[int, bool] = {}
        self.asesor_connections: dict[int, WebSocket] = {}       # asesor_id -> ws
        self.supervisor_connections: dict[int, WebSocket] = {}   # supervisor_id -> ws
        # Alcance de cada supervisor (None = máximo, ve todo; si no, las campañas que puede ver).
        self.supervisor_alcance: dict[int, dict | None] = {}
        self.escuchas: dict[int, set] = {}                       # conversacion_id -> {supervisor_id, ...}
        # Asesores que están "ayudando en el bot" a una conversación que todavía
        # no llega a un asesor (mismo concepto que `escuchas`, pero para asesores).
        self.escuchas_asesor: dict[int, set] = {}                # conversacion_id -> {asesor_id, ...}

    # --- Varias instancias (bus.py): presencia compartida y entrega en las otras instancias -----------------
    def widget_conectado(self, conversacion_id: int) -> bool:
        return conversacion_id in self.widget_connections or str(conversacion_id) in bus.remotos("widget")

    def widgets_conectados(self) -> list:
        ids = set(self.widget_connections)
        for k in bus.remotos("widget"):
            with contextlib.suppress(ValueError):
                ids.add(int(k))
        return list(ids)

    def asesor_conectado(self, asesor_id: int) -> bool:
        return asesor_id in self.asesor_connections or str(asesor_id) in bus.remotos("asesor")

    def asesores_conectados(self) -> list:
        ids = set(self.asesor_connections)
        for k in bus.remotos("asesor"):
            with contextlib.suppress(ValueError):
                ids.add(int(k))
        return list(ids)

    def supervisores_conectados(self) -> list:
        ids = set(self.supervisor_connections)
        for k in bus.remotos("supervisor"):
            with contextlib.suppress(ValueError):
                ids.add(int(k))
        return list(ids)

    def hay_escuchas(self, conversacion_id: int) -> bool:
        if self.escuchas.get(conversacion_id) or self.escuchas_asesor.get(conversacion_id):
            return True
        prefijo = f"{conversacion_id}:"
        return any(k.startswith(prefijo) for k in bus.remotos("escucha_sup")) or \
            any(k.startswith(prefijo) for k in bus.remotos("escucha_ase"))

    def marcar_visible(self, conversacion_id: int, visible: bool):
        self.widget_visible[conversacion_id] = visible
        bus.presencia("widget", conversacion_id, True, visible)

    async def _cerrar_local(self, tipo: str, clave: int):
        """Otra instancia abrió la misma sesión (otro dispositivo/pestaña): se cierra la de aquí avisándole."""
        if tipo == "widget":
            ws = self.widget_connections.pop(clave, None)
            self.widget_visible.pop(clave, None)
            aviso = "sesion_en_otro_dispositivo"
        elif tipo == "asesor":
            ws = self.asesor_connections.pop(clave, None)
            self.quitar_todas_escuchas_asesor(clave)
            aviso = "sesion_en_otra_pestana"
        elif tipo == "supervisor":
            ws = self.supervisor_connections.pop(clave, None)
            self.supervisor_alcance.pop(clave, None)
            for conversacion_id, escuchando in self.escuchas.items():
                if clave in escuchando:
                    escuchando.discard(clave)
                    bus.presencia("escucha_sup", f"{conversacion_id}:{clave}", False)
            aviso = "sesion_en_otra_pestana"
        else:
            return
        if ws is not None:
            bus.presencia(tipo, clave, False)
        if ws is not None:
            try:
                await ws.send_json({"type": aviso, "payload": {}})
                await ws.close(code=4000)
            except Exception:
                pass

    async def recibir_del_bus(self, msg: dict):
        """Mensaje de otra instancia: se entrega solo a las conexiones de esta."""
        t, d, e = msg.get("t"), msg.get("d"), msg.get("e") or {}
        if t == "w":
            ws = self.widget_connections.get(d)
            if ws:
                with contextlib.suppress(Exception):
                    await ws.send_json(e)
        elif t == "a":
            ws = self.asesor_connections.get(d)
            if ws:
                with contextlib.suppress(Exception):
                    await ws.send_json(e)
        elif t == "s":
            await self._enviar_supervisor_local(d, e)
        elif t == "S":
            await self._enviar_todos_supervisores_local(e)
        elif t == "A":
            await self._enviar_todos_asesores_local(e)
        elif t == "esc":
            await self._notificar_escuchas_local(d, e)
        elif t == "cerrar":
            await self._cerrar_local((msg.get("x") or {}).get("quien"), d)
        elif t == "lpg":   # Línea Preferente: evento para los miembros de un grupo conectados aquí
            await lp_grupos.HUB.a_grupo_local(d, e, (msg.get("x") or {}).get("excluir"))

    async def connect_widget(self, conversacion_id: int, ws: WebSocket):
        await ws.accept()
        anterior = self.widget_connections.get(conversacion_id)
        self.widget_connections[conversacion_id] = ws
        self.widget_visible[conversacion_id] = True
        bus.publicar("cerrar", conversacion_id, quien="widget")
        bus.presencia("widget", conversacion_id, True, True)
        if anterior is not None and anterior is not ws:
            # La misma conversación se abrió en otro dispositivo o pestaña (p. ej. tras
            # escanear el QR): la conexión vieja se cierra avisándole, para que no
            # compitan por la conversación ni se reconecten una a la otra sin fin.
            try:
                await anterior.send_json({"type": "sesion_en_otro_dispositivo", "payload": {}})
                await anterior.close(code=4000)
            except Exception:
                pass

    def reasignar_widget(self, conversacion_id: int, ws: WebSocket):
        """Igual que connect_widget pero SIN aceptar de nuevo — para cuando se
        reusa la misma conexión ya aceptada bajo un conversacion_id nuevo
        (iniciar_nueva_conversacion / reiniciar_datos)."""
        self.widget_connections[conversacion_id] = ws
        self.widget_visible[conversacion_id] = True
        bus.presencia("widget", conversacion_id, True, True)

    def disconnect_widget(self, conversacion_id: int, ws: WebSocket = None):
        """Con `ws`, solo quita el registro si esa sigue siendo LA conexión vigente
        (una conexión desplazada por otro dispositivo no debe borrar a la nueva)."""
        if ws is not None and self.widget_connections.get(conversacion_id) is not ws:
            return
        if self.widget_connections.pop(conversacion_id, None) is not None:
            bus.presencia("widget", conversacion_id, False)
        self.widget_visible.pop(conversacion_id, None)

    def cliente_mirando(self, conversacion_id: int) -> bool:
        if conversacion_id in self.widget_connections:
            return self.widget_visible.get(conversacion_id, True)
        return bus.remotos("widget").get(str(conversacion_id), False)

    async def connect_asesor(self, asesor_id: int, ws: WebSocket):
        await ws.accept()
        anterior = self.asesor_connections.get(asesor_id)
        self.asesor_connections[asesor_id] = ws
        bus.publicar("cerrar", asesor_id, quien="asesor")
        bus.presencia("asesor", asesor_id, True)
        await self._cerrar_conexion_anterior(anterior, ws)

    @staticmethod
    async def _cerrar_conexion_anterior(anterior, nueva):
        """La consola se abrió en otra pestaña o equipo: la conexión vieja se cierra AVISÁNDOLE. Antes seguía
        abierta mostrando "En línea" sin recibir nada, y si luego se cerraba la nueva, el asesor quedaba como
        desconectado mientras seguía trabajando en la vieja (el supervisor no podía transferirle)."""
        if anterior is None or anterior is nueva:
            return
        try:
            await anterior.send_json({"type": "sesion_en_otra_pestana", "payload": {}})
            await anterior.close(code=4000)
        except Exception:
            pass

    def es_conexion_vigente_asesor(self, asesor_id: int, ws: WebSocket) -> bool:
        """True si `ws` sigue siendo LA conexión registrada de ese asesor. Al
        reconectar, el socket viejo puede enterarse de que se cayó DESPUÉS de
        que el nuevo ya conectó; en ese caso no debe marcar al asesor como
        desconectado (cerraría la sesión y la pausa del socket nuevo)."""
        return self.asesor_connections.get(asesor_id) is ws

    def disconnect_asesor(self, asesor_id: int):
        self.asesor_connections.pop(asesor_id, None)
        bus.presencia("asesor", asesor_id, False)
        self.quitar_todas_escuchas_asesor(asesor_id)

    def registrar_escucha_asesor(self, asesor_id: int, conversacion_id: int):
        self.escuchas_asesor.setdefault(conversacion_id, set()).add(asesor_id)
        bus.presencia("escucha_ase", f"{conversacion_id}:{asesor_id}", True)

    def quitar_escucha_asesor(self, asesor_id: int, conversacion_id: int):
        self.escuchas_asesor.get(conversacion_id, set()).discard(asesor_id)
        bus.presencia("escucha_ase", f"{conversacion_id}:{asesor_id}", False)

    def quitar_todas_escuchas_asesor(self, asesor_id: int):
        for conversacion_id, ayudando in self.escuchas_asesor.items():
            if asesor_id in ayudando:
                ayudando.discard(asesor_id)
                bus.presencia("escucha_ase", f"{conversacion_id}:{asesor_id}", False)

    async def connect_supervisor(self, supervisor_id: int, ws: WebSocket, alcance: dict | None = None):
        await ws.accept()
        anterior = self.supervisor_connections.get(supervisor_id)
        self.supervisor_connections[supervisor_id] = ws
        self.supervisor_alcance[supervisor_id] = alcance
        bus.publicar("cerrar", supervisor_id, quien="supervisor")
        bus.presencia("supervisor", supervisor_id, True)
        await self._cerrar_conexion_anterior(anterior, ws)

    def es_conexion_vigente_supervisor(self, supervisor_id: int, ws: WebSocket) -> bool:
        """True si `ws` sigue siendo LA conexión registrada de ese supervisor (el socket
        viejo puede enterarse de su caída después de que el nuevo ya conectó)."""
        return self.supervisor_connections.get(supervisor_id) is ws

    def disconnect_supervisor(self, supervisor_id: int):
        self.supervisor_connections.pop(supervisor_id, None)
        self.supervisor_alcance.pop(supervisor_id, None)
        bus.presencia("supervisor", supervisor_id, False)
        for conversacion_id, escuchando in self.escuchas.items():
            if supervisor_id in escuchando:
                escuchando.discard(supervisor_id)
                bus.presencia("escucha_sup", f"{conversacion_id}:{supervisor_id}", False)

    def registrar_escucha(self, supervisor_id: int, conversacion_id: int):
        self.escuchas.setdefault(conversacion_id, set()).add(supervisor_id)
        bus.presencia("escucha_sup", f"{conversacion_id}:{supervisor_id}", True)

    def quitar_escucha(self, supervisor_id: int, conversacion_id: int):
        self.escuchas.get(conversacion_id, set()).discard(supervisor_id)
        bus.presencia("escucha_sup", f"{conversacion_id}:{supervisor_id}", False)

    async def enviar_a_widget(self, conversacion_id: int, evento: dict):
        # Línea Preferente (grupos): la conversación es un tema; no hay widget, lo ve el grupo en la PWA.
        en_cache, tg = lp_grupos.en_cache(conversacion_id)
        if not en_cache:
            tg = await asyncio.to_thread(lp_grupos.tema_de_conversacion, conversacion_id)
        if tg:
            await _lp_evento_de_conversacion(tg, conversacion_id, evento)
            return
        ws = self.widget_connections.get(conversacion_id)
        remoto = None
        if ws:
            try:
                await ws.send_json(evento)
            except Exception:
                ws = None   # conexión muerta (celular en segundo plano): que igual le llegue el aviso
        else:
            # ¿Conectado en otra instancia? Se le manda por el bus; el aviso push depende de si allá está mirando.
            remoto = bus.remotos("widget").get(str(conversacion_id))
            if remoto is not None:
                bus.publicar("w", conversacion_id, evento)
        mirando = (ws and self.widget_visible.get(conversacion_id, True)) or bool(remoto)
        if evento.get("type") in ("mensaje_asesor", "archivo_asesor") and not mirando:
            # El cliente cerró la ventana/app o no está mirando el chat: le llega un aviso push (si activó avisos).
            _lanzar_aviso_push(conversacion_id,
                               "archivo" if evento.get("type") == "archivo_asesor" else "respuesta",
                               {"asesor": (evento.get("payload") or {}).get("asesor_nombre")})

    async def enviar_a_asesor(self, asesor_id: int, evento: dict):
        ws = self.asesor_connections.get(asesor_id)
        if ws:
            await ws.send_json(evento)
        elif str(asesor_id) in bus.remotos("asesor"):
            bus.publicar("a", asesor_id, evento)

    async def _enviar_supervisor_local(self, supervisor_id: int, evento: dict) -> bool:
        ws = self.supervisor_connections.get(supervisor_id)
        if not ws:
            return False
        # Un supervisor de campaña solo recibe lo de sus campañas (ver supervisor.filtrar_evento).
        evento = supervisor.filtrar_evento(evento, self.supervisor_alcance.get(supervisor_id))
        if evento is not None:
            await ws.send_json(evento)
        return True

    async def enviar_a_supervisor(self, supervisor_id: int, evento: dict):
        if not await self._enviar_supervisor_local(supervisor_id, evento) and \
                str(supervisor_id) in bus.remotos("supervisor"):
            bus.publicar("s", supervisor_id, evento)

    async def _enviar_todos_supervisores_local(self, evento: dict):
        for supervisor_id, ws in list(self.supervisor_connections.items()):
            e = supervisor.filtrar_evento(evento, self.supervisor_alcance.get(supervisor_id))
            if e is not None:
                with contextlib.suppress(Exception):
                    await ws.send_json(e)

    async def enviar_a_todos_supervisores(self, evento: dict):
        await self._enviar_todos_supervisores_local(evento)
        if bus.remotos("supervisor"):
            bus.publicar("S", None, evento)

    async def _enviar_todos_asesores_local(self, evento: dict):
        for ws in list(self.asesor_connections.values()):
            with contextlib.suppress(Exception):
                await ws.send_json(evento)

    async def enviar_a_todos_asesores(self, evento: dict):
        await self._enviar_todos_asesores_local(evento)
        if bus.remotos("asesor"):
            bus.publicar("A", None, evento)

    async def notificar_escuchas(self, conversacion_id: int, evento: dict):
        await self._notificar_escuchas_local(conversacion_id, evento)
        prefijo = f"{conversacion_id}:"
        if any(k.startswith(prefijo) for k in bus.remotos("escucha_sup")) or \
                any(k.startswith(prefijo) for k in bus.remotos("escucha_ase")):
            bus.publicar("esc", conversacion_id, evento)

    async def _notificar_escuchas_local(self, conversacion_id: int, evento: dict):
        for supervisor_id in list(self.escuchas.get(conversacion_id, set())):
            with contextlib.suppress(Exception):
                await self._enviar_supervisor_local(supervisor_id, evento)
        # Asesores que están ayudando en el bot a esta conversación: reciben el
        # mismo evento envuelto, para que la consola de asesor no lo confunda
        # con los eventos de sus propias conversaciones asignadas.
        for asesor_id in list(self.escuchas_asesor.get(conversacion_id, set())):
            ws = self.asesor_connections.get(asesor_id)
            if ws is None:
                continue
            try:
                await ws.send_json({
                    "type": "ayuda_bot_evento",
                    "payload": {"evento": evento.get("type"), **(evento.get("payload") or {})},
                })
            except Exception:
                pass  # un asesor con la conexión caída no debe frenar al resto


manager = ConnectionManager()


def _crear_o_reanudar_conversacion(sesion_token: str):
    """Crea (o recupera) el usuario_webchat por sesion_token. Si ya tiene una
    conversación sin cerrar (bot/en_cola/asignada), la reanuda en vez de crear
    una nueva — crítico para que la reconexión automática no pierda el
    progreso ni una asignación con asesor ya en curso.
    Devuelve (conversacion_id, estado, es_nueva)."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM usuarios_webchat WHERE sesion_token = %s", (sesion_token,)
            )
            row = cur.fetchone()
            if row:
                usuario_id = row[0]
                cur.execute(
                    "UPDATE usuarios_webchat SET ultima_actividad = %s WHERE id = %s",
                    (datetime.now(LIMA_TZ), usuario_id),
                )
            else:
                cur.execute(
                    "INSERT INTO usuarios_webchat (sesion_token, creado_en, ultima_actividad) "
                    "VALUES (%s, %s, %s) RETURNING id",
                    (sesion_token, datetime.now(LIMA_TZ), datetime.now(LIMA_TZ)),
                )
                usuario_id = cur.fetchone()[0]

            cur.execute(
                "SELECT id, estado FROM conversaciones WHERE usuario_id = %s AND estado != 'cerrada' "
                "ORDER BY iniciado_en DESC LIMIT 1",
                (usuario_id,),
            )
            row = cur.fetchone()
            if row:
                conn.commit()
                return row[0], row[1], False  # reanudada, no es nueva

            cur.execute(
                "INSERT INTO conversaciones (usuario_id, estado, iniciado_en) "
                "VALUES (%s, 'bot', %s) RETURNING id",
                (usuario_id, datetime.now(LIMA_TZ)),
            )
            conversacion_id = cur.fetchone()[0]
        conn.commit()
        return conversacion_id, "bot", True  # es nueva
    finally:
        release_connection(conn)


_ORIGENES_VALIDOS = {"burbuja", "invitacion_sms", "enlace_sms", "enlace_directo", "nueva_conversacion", "traspaso_qr",
                     "teaser", "menu_portal", "enlace_intencion", "boton_whatsapp", "linea_preferente"}


def _registrar_origen(conversacion_id: int, origen, pagina=None):
    """Guarda de dónde abrió el chat la persona (solo si todavía no tiene
    origen: el primero que llega es el bueno). Es una métrica: si falla (por
    ejemplo, falta la migración de la columna) NO debe afectar al chat."""
    origen = origen if origen in _ORIGENES_VALIDOS else "otro"
    ruta = ""
    if isinstance(pagina, str):
        ruta = pagina.split("?")[0].split("#")[0].strip()
        ruta = "".join(ch for ch in ruta if ch.isprintable())[:120]
        if not ruta.startswith("/"):
            ruta = ""
    conn = None
    try:
        conn = get_connection()
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE conversaciones SET origen = %s, pagina_origen = %s "
                "WHERE id = %s AND origen IS NULL",
                (origen, ruta or None, conversacion_id),
            )
        conn.commit()
    except Exception as e:
        logger.warning("No se pudo registrar el origen de la conversación %s: %s", conversacion_id, e)
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
    finally:
        if conn:
            release_connection(conn)


def _hay_escuchas(conversacion_id: int) -> bool:
    """True si algún supervisor está escuchando o algún asesor está ayudando
    en el bot a esta conversación."""
    return manager.hay_escuchas(conversacion_id)


def _ultimo_mensaje_id(conversacion_id: int) -> int:
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT COALESCE(MAX(id), 0) FROM mensajes WHERE conversacion_id = %s", (conversacion_id,))
            return cur.fetchone()[0]
    finally:
        release_connection(conn)


async def _notificar_escuchas_mensajes_nuevos(conversacion_id: int, desde_id: int):
    """Reenvía a quienes escuchan/ayudan los mensajes guardados DESPUÉS de
    `desde_id` (lo que escribió el cliente y lo que respondió el bot en un
    turno del flujo del bot, que no pasa por ningún otro aviso en vivo)."""
    def _leer():
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT id, emisor_tipo, tipo_contenido, contenido FROM mensajes
                       WHERE conversacion_id = %s AND id > %s ORDER BY id ASC""",
                    (conversacion_id, desde_id),
                )
                return cur.fetchall()
        finally:
            release_connection(conn)
    filas = await asyncio.to_thread(_leer)

    for mid, emisor, tipo_contenido, contenido in filas:
        payload = {"conversacion_id": conversacion_id, "emisor_tipo": emisor, "mensaje_id": mid}
        if tipo_contenido == "archivo":
            payload.update({"texto": "📎 Archivo enviado", "ruta": contenido})
        elif tipo_contenido == "opciones":
            payload.update({"texto": "", "tipo_contenido": "opciones", "contenido": contenido})
        elif tipo_contenido == "formulario":
            payload["texto"] = "📋 Formulario enviado" if emisor == "usuario" else "📋 Formulario del bot"
        else:
            payload["texto"] = contenido or ""
        await manager.notificar_escuchas(conversacion_id, {"type": "mensaje_conversacion", "payload": payload})


async def _procesar_eventos_bot(conversacion_id: int, websocket: WebSocket, eventos: list):
    """Manda los eventos del bot al widget y, si alguno es 'en_cola', dispara
    el intento de asignación inmediata."""
    verifico = any(e.get("type") == "_celular_verificado" for e in eventos or [])
    if verifico:
        # Al final de este turno: invitación a actualizar celular/correo en la landing de Sanitas.
        _lanzar_tarea(_invitar_actualizacion(conversacion_id, "celular", websocket, espera_seg=1.5))
    # Si el widget se desconecta a mitad (cerró la pestaña, el celular pasó a segundo plano), igual se sigue: lo
    # importante es que la asignación de un "en_cola" corra. Antes el error del envío cortaba aquí y la conversación
    # quedaba "Sin asignar" aunque hubiera asesoras libres. El cliente verá todo en el historial al volver.
    widget_vivo = True

    async def _enviar(ev):
        nonlocal widget_vivo
        if not widget_vivo:
            return
        try:
            await websocket.send_json(ev)
        except Exception:  # noqa: BLE001
            widget_vivo = False
            logger.info("Widget de la conversación %s desconectado mientras el bot respondía", conversacion_id)

    for evento in eventos:
        if evento.get("type") == "_plan_solicitud":
            _lanzar_tarea(_plan_asignar_y_avisar())   # solicitud de plan nueva: al backoffice
            continue
        if str(evento.get("type") or "").startswith("_"):
            continue  # evento interno del motor (p. ej. "_celular_verificado"): no es para el widget
        await _enviar(evento)
        if evento.get("type") == "en_cola":
            asignado = await asignacion.intentar_asignar_conversacion(conversacion_id, manager)
            if asignado is None:
                # Nadie disponible: queda esperando. Se le tranquiliza sobre cerrar la ventana.
                texto = (await asyncio.to_thread(supervisor.obtener_configuracion, "mensaje_en_cola_guardado")
                         or MENSAJES_AUTOMATICOS["mensaje_en_cola_guardado"]["default"])
                await _enviar({"type": "aviso_cola", "payload": {"texto": texto}})
            if widget_vivo:
                try:
                    await _enviar_espera(conversacion_id, websocket)   # en cola o ya en la bandeja de la asesora
                except Exception:  # noqa: BLE001
                    widget_vivo = False
    if verifico:
        # Historial portable: recién verificado, el widget trae enseguida sus conversaciones anteriores (también
        # las de otros equipos con el mismo celular) y las muestra arriba de la actual.
        await _enviar({"type": "celular_verificado", "payload": {}})


def _obtener_historial(conversacion_id: int) -> list:
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT id, emisor_tipo, emisor_id, tipo_contenido, contenido, metadata,
                          enviado_en, leido_en
                   FROM mensajes WHERE conversacion_id = %s ORDER BY enviado_en ASC, id ASC""",
                (conversacion_id,),
            )
            filas = cur.fetchall()
    finally:
        release_connection(conn)

    # Para resolver la "cita" de un "responder a" sin una consulta aparte por
    # cada mensaje: como siempre se cita un mensaje de la MISMA conversación,
    # ya viene en esta misma tanda — se arma un diccionario id -> mensaje.
    por_id = {fila[0]: fila for fila in filas}

    def _preview(mensaje_id):
        fila = por_id.get(mensaje_id)
        if not fila:
            return None
        _, e_tipo, _, t_c, c, meta, *_ = fila
        meta = _parsear_metadata(meta)
        if meta.get("eliminado_en"):
            texto = "Este mensaje se eliminó"
        elif t_c == "archivo":
            texto = "📎 Archivo"
        elif t_c == "boton_click":
            texto = c or "Opción seleccionada"
        else:
            texto = c or ""
        return {"mensaje_id": mensaje_id, "emisor_tipo": e_tipo, "texto": texto[:160]}

    resultado = []
    for mid, e, emisor_id, t, c, meta, ts, leido in filas:
        meta = _parsear_metadata(meta)
        resultado.append({
            "id": mid, "emisor_tipo": e, "emisor_id": emisor_id, "tipo_contenido": t,
            "contenido": c, "enviado_en": ts.isoformat(), "leido": leido is not None,
            "editado_en": meta.get("editado_en"),
            "eliminado_en": meta.get("eliminado_en"),
            "eliminado_por": meta.get("eliminado_por"),
            "reacciones": _resumen_reacciones(meta),
            "respondido_a": _preview(meta.get("respondido_a_id")),
        })
    return resultado


# --- Historial de conversaciones pasadas en el widget -----------------------
HISTORIAL_PREVIO_DIAS = 90
HISTORIAL_PREVIO_BLOQUE = 30
_gcs_cliente = None


def _archivo_existe(ruta: str) -> bool:
    """True si el archivo todavía está en el bucket (puede haberse borrado por antigüedad)."""
    global _gcs_cliente
    if not ruta or ".." in ruta or not (ruta.startswith("webchat/") or ruta.startswith(PREFIJO_CARTAS)):
        return False
    try:
        if _gcs_cliente is None:
            _gcs_cliente = storage.Client()
        return _gcs_cliente.bucket(_bucket_para(ruta)).blob(ruta).exists()
    except Exception:
        logger.warning("No se pudo comprobar si existe %s", ruta, exc_info=True)
        return False


# ---------------------------------------------------------------------------
# Búsqueda en las conversaciones del cliente (lupa del widget). Mismas reglas que _historial_previo: con el celular
# verificado, en todas sus conversaciones de los últimos HISTORIAL_PREVIO_DIAS días (respetando 'historial_desde');
# sin verificar, solo en la conversación actual. Sin distinguir tildes ni mayúsculas.
# ---------------------------------------------------------------------------
BUSQUEDA_MAX_RESULTADOS = 40
_SIN_TILDES_SQL = "translate(lower({}), 'áéíóúüñàèìòù', 'aeiouunaeiou')"


def _sin_tildes(texto: str) -> str:
    return (texto or "").lower().translate(str.maketrans("áéíóúüñàèìòù", "aeiouunaeiou"))


def _alcance_busqueda(cur, sesion_token: str, conversacion_actual: int):
    """(usuario_id, verificado, ids, desdes) del dueño de la sesión, o None.

    El historial es PORTABLE entre equipos, como en WhatsApp: con el celular verificado en este navegador, incluye
    las conversaciones de TODOS los navegadores donde se verificó ese mismo celular (últimos HISTORIAL_PREVIO_DIAS
    días). Cada navegador respeta su propia fecha de corte 'historial_desde' (lo anterior a un "No soy yo" era de
    otra persona). Sin verificar: solo la conversación actual. ids/desdes van juntos (mismo orden) para usarlos en
    SQL con unnest(%s::bigint[], %s::timestamptz[]) AS d(uid, desde)."""
    cur.execute("SELECT id, verificado_en IS NOT NULL AND telefono IS NOT NULL, historial_desde, telefono "
                "FROM usuarios_webchat WHERE sesion_token = %s", (sesion_token,))
    fila = cur.fetchone()
    if not fila:
        return None
    usuario_id, verificado, corte, telefono = fila
    tope = datetime.now(LIMA_TZ) - timedelta(days=HISTORIAL_PREVIO_DIAS)
    ids, desdes = [usuario_id], [max(tope, corte) if corte else tope]
    nueve = re.sub(r"\D", "", str(telefono or ""))[-9:]
    if verificado and len(nueve) == 9:
        cur.execute(
            """SELECT id, historial_desde FROM usuarios_webchat
               WHERE id <> %s AND verificado_en IS NOT NULL AND telefono IS NOT NULL
                 AND right(regexp_replace(telefono, '[^0-9]', '', 'g'), 9) = %s
               ORDER BY verificado_en DESC LIMIT 30""", (usuario_id, nueve))
        for uid, c in cur.fetchall():
            ids.append(uid)
            desdes.append(max(tope, c) if c else tope)
    return usuario_id, bool(verificado), ids, desdes


def _buscar_en_historial(sesion_token: str, conversacion_actual: int, consulta) -> dict:
    """Mensajes de texto del cliente que contienen la palabra buscada, del más reciente al más antiguo."""
    q = " ".join(str(consulta or "").split())[:60]
    r = {"q": q, "resultados": [], "alcance": "actual"}
    if len(q) < 2:
        return r
    patron = "%" + _sin_tildes(q).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            alcance = _alcance_busqueda(cur, sesion_token, conversacion_actual)
            if not alcance:
                conn.rollback()
                return r
            usuario_id, verificado, ids, desdes = alcance
            r["alcance"] = "todo" if verificado else "actual"
            cur.execute(
                f"""SELECT m.id, m.conversacion_id, m.emisor_tipo, m.contenido, m.metadata, m.enviado_en, cam.nombre
                    FROM mensajes m
                    JOIN conversaciones c ON c.id = m.conversacion_id
                    JOIN unnest(%s::bigint[], %s::timestamptz[]) AS d(uid, desde) ON d.uid = c.usuario_id
                    LEFT JOIN campanas cam ON cam.id = c.campana_id
                    WHERE (c.id = %s OR (%s AND m.enviado_en >= d.desde))
                      AND m.tipo_contenido = 'texto' AND m.emisor_tipo IN ('usuario', 'asesor', 'bot')
                      AND {_SIN_TILDES_SQL.format('m.contenido')} LIKE %s ESCAPE '\\'
                    ORDER BY m.id DESC LIMIT %s""",
                (ids, desdes, conversacion_actual, verificado, patron, BUSQUEDA_MAX_RESULTADOS + 10))
            filas = cur.fetchall()
        conn.rollback()
    except Exception:
        conn.rollback()
        logger.exception("No se pudo buscar en el historial del widget")
        return r
    finally:
        release_connection(conn)
    clave = _sin_tildes(q)
    for mid, conv, emisor, contenido, meta, ts, campana in filas:
        if _parsear_metadata(meta).get("eliminado_en") or not contenido:
            continue
        # Fragmento alrededor de la coincidencia (la misma posición sirve: quitar tildes no cambia el largo).
        pos = max(_sin_tildes(contenido).find(clave), 0)
        ini, fin = max(pos - 50, 0), min(pos + len(q) + 70, len(contenido))
        fragmento = ("…" if ini else "") + contenido[ini:fin].replace("\n", " ") + ("…" if fin < len(contenido) else "")
        r["resultados"].append({"id": mid, "conversacion_id": conv, "emisor_tipo": emisor, "fragmento": fragmento,
                                "enviado_en": ts.isoformat(), "campana": campana,
                                "es_actual": conv == conversacion_actual})
        if len(r["resultados"]) >= BUSQUEDA_MAX_RESULTADOS:
            break
    return r


ARCHIVOS_MAX = 150


def _archivos_del_historial(sesion_token: str, conversacion_actual: int) -> dict:
    """Archivos intercambiados (fotos, documentos, notas de voz) de las conversaciones del cliente, del más reciente
    al más antiguo, con quién lo envió. Mismo alcance que la búsqueda: verificado, sus conversaciones de los últimos
    HISTORIAL_PREVIO_DIAS días; sin verificar, solo la actual."""
    r = {"archivos": [], "alcance": "actual"}
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            alcance = _alcance_busqueda(cur, sesion_token, conversacion_actual)
            if not alcance:
                conn.rollback()
                return r
            usuario_id, verificado, ids, desdes = alcance
            r["alcance"] = "todo" if verificado else "actual"
            cur.execute(
                """SELECT m.id, m.conversacion_id, m.emisor_tipo, m.contenido, m.metadata, m.enviado_en, cam.nombre,
                          a.nombre_display
                   FROM mensajes m
                   JOIN conversaciones c ON c.id = m.conversacion_id
                   JOIN unnest(%s::bigint[], %s::timestamptz[]) AS d(uid, desde) ON d.uid = c.usuario_id
                   LEFT JOIN campanas cam ON cam.id = c.campana_id
                   LEFT JOIN asesores a ON a.id = m.emisor_id AND m.emisor_tipo IN ('asesor', 'supervisor')
                   WHERE (c.id = %s OR (%s AND m.enviado_en >= d.desde))
                     AND m.tipo_contenido = 'archivo' AND m.contenido LIKE 'webchat/%%'
                   ORDER BY m.id DESC LIMIT %s""",
                (ids, desdes, conversacion_actual, verificado, ARCHIVOS_MAX + 20))
            filas = cur.fetchall()
            nombres = _nombres_de_archivos(cur, [f[3] for f in filas])
        conn.rollback()
    except Exception:
        conn.rollback()
        logger.exception("No se pudo listar los archivos del widget")
        return r
    finally:
        release_connection(conn)
    for mid, conv, emisor, ruta, meta, ts, campana, asesor in filas:
        if _parsear_metadata(meta).get("eliminado_en"):
            continue
        r["archivos"].append({"id": mid, "conversacion_id": conv, "emisor_tipo": emisor, "ruta": ruta,
                              "nombre": nombres.get(ruta),
                              "asesor": (asesor or "").split()[0] if asesor else None,
                              "enviado_en": ts.isoformat(), "campana": campana,
                              "es_actual": conv == conversacion_actual})
        if len(r["archivos"]) >= ARCHIVOS_MAX:
            break
    return r


def _contexto_de_mensaje(sesion_token: str, conversacion_actual: int, mensaje_id) -> dict:
    """La conversación de un resultado de búsqueda, alrededor del mensaje encontrado (para leerlo en contexto)."""
    try:
        mid = int(mensaje_id)
    except (TypeError, ValueError):
        return {"ok": False}
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            alcance = _alcance_busqueda(cur, sesion_token, conversacion_actual)
            if not alcance:
                conn.rollback()
                return {"ok": False}
            usuario_id, verificado, ids, desdes = alcance
            cur.execute("""SELECT c.id, c.iniciado_en, cam.nombre FROM mensajes m
                           JOIN conversaciones c ON c.id = m.conversacion_id
                           JOIN unnest(%s::bigint[], %s::timestamptz[]) AS d(uid, desde) ON d.uid = c.usuario_id
                           LEFT JOIN campanas cam ON cam.id = c.campana_id
                           WHERE m.id = %s AND (c.id = %s OR (%s AND m.enviado_en >= d.desde))""",
                        (ids, desdes, mid, conversacion_actual, verificado))
            conv = cur.fetchone()
            if not conv:
                conn.rollback()
                return {"ok": False}
            cur.execute("""(SELECT id, emisor_tipo, tipo_contenido, contenido, metadata, enviado_en FROM mensajes
                            WHERE conversacion_id = %s AND id <= %s AND tipo_contenido IN ('texto', 'archivo', 'boton_click')
                            ORDER BY id DESC LIMIT 16)
                           UNION ALL
                           (SELECT id, emisor_tipo, tipo_contenido, contenido, metadata, enviado_en FROM mensajes
                            WHERE conversacion_id = %s AND id > %s AND tipo_contenido IN ('texto', 'archivo', 'boton_click')
                            ORDER BY id LIMIT 15)""", (conv[0], mid, conv[0], mid))
            filas = sorted(cur.fetchall(), key=lambda f: f[0])
            nombres = _nombres_de_archivos(cur, [f[3] for f in filas if f[2] == "archivo"])
        conn.rollback()
    except Exception:
        conn.rollback()
        logger.exception("No se pudo leer el contexto del mensaje %s", mensaje_id)
        return {"ok": False}
    finally:
        release_connection(conn)
    mensajes = []
    for i, emisor, tipo, contenido, meta, ts in filas:
        if _parsear_metadata(meta).get("eliminado_en"):
            contenido = ""
        if tipo == "archivo":
            contenido = "📎 " + (nombres.get(contenido) or str(contenido or "").rsplit("/", 1)[-1] or "Archivo")
        mensajes.append({"id": i, "emisor_tipo": emisor, "tipo_contenido": tipo, "contenido": contenido or "",
                         "enviado_en": ts.isoformat()})
    return {"ok": True, "objetivo": mid, "conversacion_id": conv[0], "es_actual": conv[0] == conversacion_actual,
            "iniciado_en": conv[1].isoformat() if conv[1] else None, "campana": conv[2], "mensajes": mensajes}


def _historial_previo(sesion_token: str, conversacion_actual: int, antes_de_id) -> dict:
    """Mensajes de conversaciones ANTERIORES de este celular (hasta 90 días, en bloques), del más reciente hacia
    atrás: de este navegador y de los otros equipos donde se verificó el mismo número (ver _alcance_busqueda).
    Solo si el celular está verificado; respeta la fecha de corte 'historial_desde' de cada navegador."""
    vacio = {"disponible": False, "mensajes": [], "conversaciones": {}, "hay_mas": False}
    try:
        antes = int(antes_de_id) if antes_de_id not in (None, "", 0) else None
    except (TypeError, ValueError):
        antes = None
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            alcance = _alcance_busqueda(cur, sesion_token, conversacion_actual)
            if not alcance or not alcance[1]:
                conn.rollback()
                return vacio
            _, _, ids, desdes = alcance
            cur.execute(
                """SELECT m.id, m.conversacion_id, m.emisor_tipo, m.tipo_contenido, m.contenido,
                          m.metadata, m.enviado_en, c.iniciado_en, c.cerrado_en, cam.nombre
                   FROM mensajes m
                   JOIN conversaciones c ON c.id = m.conversacion_id
                   JOIN unnest(%s::bigint[], %s::timestamptz[]) AS d(uid, desde) ON d.uid = c.usuario_id
                   LEFT JOIN campanas cam ON cam.id = c.campana_id
                   WHERE c.id <> %s
                     AND (%s::bigint IS NULL OR m.id < %s::bigint)
                     AND m.enviado_en >= d.desde
                     AND m.tipo_contenido IN ('texto', 'archivo', 'boton_click')
                   ORDER BY m.id DESC LIMIT %s""",
                (ids, desdes, conversacion_actual, antes, antes, HISTORIAL_PREVIO_BLOQUE + 1),
            )
            filas = cur.fetchall()
        conn.rollback()
    except Exception:
        conn.rollback()
        logger.exception("No se pudo leer el historial previo (¿falta migracion_historial_previo.sql?)")
        return vacio
    finally:
        release_connection(conn)

    hay_mas = len(filas) > HISTORIAL_PREVIO_BLOQUE
    filas = list(reversed(filas[:HISTORIAL_PREVIO_BLOQUE]))  # de más antiguo a más reciente
    mensajes, conversaciones = [], {}
    for mid, conv_id, emisor, tipo, contenido, meta, ts, ini, cer, campana in filas:
        meta = _parsear_metadata(meta)
        eliminado = bool(meta.get("eliminado_en"))
        item = {
            "id": mid, "conversacion_id": conv_id, "emisor_tipo": emisor, "tipo_contenido": tipo,
            "contenido": "" if eliminado else contenido, "enviado_en": ts.isoformat(),
            "editado_en": meta.get("editado_en"), "eliminado_en": meta.get("eliminado_en"),
        }
        if tipo == "archivo" and not eliminado:
            item["archivo_disponible"] = _archivo_existe(contenido)
        mensajes.append(item)
        conversaciones[str(conv_id)] = {
            "iniciado_en": ini.isoformat() if ini else None,
            "cerrado_en": cer.isoformat() if cer else None, "campana": campana,
        }
    return {"disponible": True, "mensajes": mensajes, "conversaciones": conversaciones, "hay_mas": hay_mas}


def _obtener_info_conversacion(conversacion_id: int) -> dict | None:
    """Datos del paciente y de la conversación en sí (para el encabezado del
    PDF de descarga) — no confundir con _obtener_historial, que es solo los
    mensajes."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""SELECT {_U_NOMBRE}, {_U_TELEFONO}, {_U_DNI}, c.estado, cam.nombre,
                          c.iniciado_en, c.cerrado_en, a.nombre_display, et.nombre
                   FROM conversaciones c
                   JOIN usuarios_webchat u ON u.id = c.usuario_id
                   LEFT JOIN campanas cam ON cam.id = c.campana_id
                   LEFT JOIN asesores a ON a.id = c.asesor_id
                   LEFT JOIN etiquetas_cierre et ON et.id = c.etiqueta_cierre_id
                   WHERE c.id = %s""",
                (conversacion_id,),
            )
            row = cur.fetchone()
            if not row:
                return None
            (nombre, telefono, dni, estado, campana, iniciado_en, cerrado_en,
             asesor_nombre, etiqueta) = row
            return {
                "nombre": nombre, "telefono": telefono, "dni": dni, "estado": estado,
                "campana": campana, "iniciado_en": iniciado_en, "cerrado_en": cerrado_en,
                "asesor_nombre": asesor_nombre, "etiqueta": etiqueta,
            }
    finally:
        release_connection(conn)


def _en_lima(valor, formato: str) -> str:
    """Fecha/hora en hora de Lima, como se ve en las consolas. La base devuelve las horas en UTC (con zona), y
    strftime directo las mostraba 5 horas adelantadas en el PDF."""
    if not valor:
        return "—"
    try:
        dt = datetime.fromisoformat(valor) if isinstance(valor, str) else valor
        if dt.tzinfo is not None:
            dt = dt.astimezone(LIMA_TZ)
        return dt.strftime(formato)
    except Exception:
        return "—"


def _generar_pdf_conversacion(conversacion_id: int, info: dict, historial: list) -> bytes:
    """Arma un PDF legible de la conversación completa — cabecera con datos
    del paciente y burbujas de texto (cliente a la izquierda, bot/asesor a
    la derecha), calcado del estilo de las dos consolas."""
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=letter,
        leftMargin=2 * cm, rightMargin=2 * cm, topMargin=1.5 * cm, bottomMargin=1.5 * cm,
    )
    estilos = getSampleStyleSheet()
    estilo_titulo = ParagraphStyle("Titulo", parent=estilos["Heading1"], fontSize=15, spaceAfter=4)
    estilo_meta = ParagraphStyle("Meta", parent=estilos["Normal"], fontSize=9.5, textColor=colors.HexColor("#555555"))
    estilo_cliente = ParagraphStyle(
        "Cliente", parent=estilos["Normal"], fontSize=10, alignment=TA_LEFT,
        backColor=colors.HexColor("#F0F3F6"), borderPadding=6, spaceAfter=6,
    )
    estilo_staff = ParagraphStyle(
        "Staff", parent=estilos["Normal"], fontSize=10, alignment=TA_RIGHT,
        backColor=colors.HexColor("#EAF1F9"), borderPadding=6, spaceAfter=6,
    )
    estilo_bot = ParagraphStyle(
        "Bot", parent=estilos["Normal"], fontSize=9.5, alignment=TA_LEFT,
        textColor=colors.HexColor("#777777"), spaceAfter=6,
    )

    elementos = []
    elementos.append(Paragraph(f"Conversación #{conversacion_id} — {info['nombre'] or 'Usuario'}", estilo_titulo))
    datos_paciente = [
        ("Teléfono", info.get("telefono") or "—"),
        ("DNI", info.get("dni") or "—"),
        ("Campaña", info.get("campana") or "—"),
        ("Iniciado", _en_lima(info.get("iniciado_en"), "%d/%m/%Y %H:%M")),
        ("Cerrado", _en_lima(info.get("cerrado_en"), "%d/%m/%Y %H:%M")),
        ("Asesor", info.get("asesor_nombre") or "—"),
        ("Etiqueta de cierre", info.get("etiqueta") or "—"),
    ]
    tabla = Table([[k, v] for k, v in datos_paciente], colWidths=[4 * cm, 11 * cm])
    tabla.setStyle(TableStyle([
        ("FONTSIZE", (0, 0), (-1, -1), 9.5),
        ("TEXTCOLOR", (0, 0), (0, -1), colors.HexColor("#555555")),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
        ("TOPPADDING", (0, 0), (-1, -1), 2),
    ]))
    elementos.append(tabla)
    elementos.append(Spacer(1, 14))

    for m in historial:
        hora = _en_lima(m.get("enviado_en"), "%d/%m %H:%M")
        if hora == "—":
            hora = ""
        emisor = m["emisor_tipo"]
        tipo_contenido = m.get("tipo_contenido")
        contenido = m.get("contenido") or ""

        if tipo_contenido == "opciones":
            opciones = None
            try:
                opciones = json.loads(contenido)
            except Exception:
                pass
            if opciones:
                texto = "🤖 " + " · ".join(o.get("label") or o.get("texto") or "" for o in opciones)
            else:
                texto = contenido
        elif tipo_contenido == "archivo":
            texto = "📎 Archivo enviado"
        else:
            texto = contenido

        texto_escapado = (texto or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        etiqueta_emisor = {"usuario": "Cliente", "asesor": "Asesor", "bot": "Bot", "supervisor": "Supervisor"}.get(emisor, emisor)
        linea = f"<b>{etiqueta_emisor}</b> · {hora}<br/>{texto_escapado}"

        if emisor == "usuario":
            elementos.append(Paragraph(linea, estilo_cliente))
        elif emisor == "bot":
            elementos.append(Paragraph(linea, estilo_bot))
        else:
            elementos.append(Paragraph(linea, estilo_staff))

    doc.build(elementos)
    return buffer.getvalue()


def _nombre_asesor_de_conversacion(conversacion_id: int):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT a.nombre_display FROM conversaciones c
                   JOIN asesores a ON a.id = c.asesor_id WHERE c.id = %s""",
                (conversacion_id,),
            )
            row = cur.fetchone()
            return row[0] if row else None
    finally:
        release_connection(conn)


def _obtener_datos_usuario(sesion_token: str) -> dict:
    """Datos recordados de este navegador. 'verificado' = el celular ya pasó el
    código SMS alguna vez (sin vencimiento). Si la columna verificado_en aún no
    existe (migración sin correr), se usa el criterio anterior: nombre + celular."""
    conn = get_connection()
    try:
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT nombre, telefono, dni, verificado_en IS NOT NULL, ruc "
                    "FROM usuarios_webchat WHERE sesion_token = %s",
                    (sesion_token,),
                )
                row = cur.fetchone()
                return ({"nombre": row[0], "telefono": row[1], "dni": row[2], "verificado": bool(row[3]),
                         "ruc": row[4]} if row else {})
        except Exception:
            conn.rollback()
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT nombre, telefono, dni FROM usuarios_webchat WHERE sesion_token = %s",
                    (sesion_token,),
                )
                row = cur.fetchone()
                return ({"nombre": row[0], "telefono": row[1], "dni": row[2],
                         "verificado": bool(row[0] and row[1])} if row else {})
    finally:
        release_connection(conn)


def _nombre_reconocido(sesion_token: str):
    """Nombre a mostrar en 'No soy yo' (None si el visitante no está reconocido)."""
    try:
        datos = _obtener_datos_usuario(sesion_token)
    except Exception:
        return None
    if datos and datos.get("telefono") and datos.get("verificado") and datos.get("nombre"):
        return datos["nombre"]
    return None


def _nodo_inicio_visitante() -> str:
    """Nodo donde arranca un visitante que todavía no conocemos.
    Si existe y está activo "webchat_bienvenida" (saludo + menú, SIN pedir el
    celular todavía), se usa ese. Si no existe o se desactiva, vuelve al flujo
    anterior (pedir el celular primero) -- esto sirve de respaldo y de
    "interruptor": basta con UPDATE bot_menus SET activo = FALSE WHERE
    codigo = 'webchat_bienvenida' para revertir sin desplegar."""
    try:
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM bot_menus WHERE codigo = 'webchat_bienvenida' AND activo = TRUE")
                if cur.fetchone():
                    return "webchat_bienvenida"
        finally:
            release_connection(conn)
    except Exception:
        pass
    return "webchat_pide_celular"


def _campana_de_conversacion(conversacion_id):
    """campana_id de la conversación (None si todavía no eligió campaña)."""
    try:
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT campana_id FROM conversaciones WHERE id = %s", (conversacion_id,))
                row = cur.fetchone()
                return row[0] if row else None
        finally:
            release_connection(conn)
    except Exception:
        return None


def _limpiar_datos_usuario(sesion_token: str):
    """'No soy yo' / 'Cambiar mis datos': olvida nombre, celular, DNI, RUC y verificación.
    Si alguna columna nueva aún no existe, prueba con menos columnas."""
    intentos = (
        # historial_desde: lo anterior a este momento ya no se muestra como "conversaciones pasadas".
        "nombre = NULL, telefono = NULL, dni = NULL, verificado_en = NULL, ruc = NULL, historial_desde = NOW()",
        "nombre = NULL, telefono = NULL, dni = NULL, verificado_en = NULL, ruc = NULL",
        "nombre = NULL, telefono = NULL, dni = NULL, verificado_en = NULL, historial_desde = NOW()",
        "nombre = NULL, telefono = NULL, dni = NULL, verificado_en = NULL",
        "nombre = NULL, telefono = NULL, dni = NULL",
    )
    conn = get_connection()
    try:
        for i, sets in enumerate(intentos):
            try:
                with conn.cursor() as cur:
                    cur.execute(f"UPDATE usuarios_webchat SET {sets} WHERE sesion_token = %s", (sesion_token,))
                conn.commit()
                break
            except Exception:
                conn.rollback()
                if i == len(intentos) - 1:
                    raise
    finally:
        release_connection(conn)


def _marcar_leidos_por_usuario(conversacion_id: int):
    """El usuario vio la conversación (abrió el panel): marca como leídos los
    mensajes que no son suyos (bot/asesor/supervisor)."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE mensajes SET leido_en = %s
                   WHERE conversacion_id = %s AND emisor_tipo != 'usuario' AND leido_en IS NULL""",
                (datetime.now(LIMA_TZ), conversacion_id),
            )
        conn.commit()
    finally:
        release_connection(conn)


def _marcar_leidos_por_asesor(conversacion_id: int):
    """El asesor vio la conversación (la seleccionó): marca como leídos los
    mensajes del usuario."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE mensajes SET leido_en = %s
                   WHERE conversacion_id = %s AND emisor_tipo = 'usuario' AND leido_en IS NULL""",
                (datetime.now(LIMA_TZ), conversacion_id),
            )
        conn.commit()
    finally:
        release_connection(conn)


async def _cerrar_y_notificar(conversacion_id: int, etiqueta_cierre_id, cerrado_por: str):
    """Cierra la conversación, manda el mensaje de despedida configurado (si hay)
    y el evento de cierre al widget. Compartido entre el cierre desde la
    consola de asesor y desde la de supervisor."""
    _cerrar_conversacion(conversacion_id, etiqueta_cierre_id, cerrado_por)

    mensaje_cierre = supervisor.obtener_configuracion("mensaje_cierre_conversacion")
    if mensaje_cierre:
        _guardar_mensaje_sistema(conversacion_id, mensaje_cierre)
        await manager.enviar_a_widget(conversacion_id, {
            "type": "mensaje_bot", "payload": {"texto": mensaje_cierre},
        })

    await manager.enviar_a_widget(conversacion_id, {
        "type": "conversacion_cerrada", "payload": {"motivo": cerrado_por},
    })
    if cerrado_por in ("asesor", "supervisor"):
        _lanzar_aviso_cierre(conversacion_id)

    # Encuesta de satisfacción (solo campañas con la encuesta activada y si hubo un asesor; ver encuesta.py).
    # Si el cliente no tiene el chat abierto, queda pendiente y se le muestra al volver (dentro de 24 h).
    datos_encuesta = None
    try:
        excluir = supervisor.obtener_configuracion("encuesta_excluir_etiquetas")
        if excluir is None:
            excluir = MENSAJES_AUTOMATICOS["encuesta_excluir_etiquetas"]["default"]
        datos_encuesta = await asyncio.to_thread(encuesta.crear_si_corresponde, conversacion_id,
                                                 [e for e in excluir.split(",") if e.strip()])
        if datos_encuesta and manager.widget_conectado(conversacion_id):
            await manager.enviar_a_widget(conversacion_id, {"type": "encuesta_satisfaccion", "payload": datos_encuesta})
            # Solo cuenta como vista si tenía el chat a la vista; si no, puede recibirla por SMS (encuesta_sms_activo).
            if manager.cliente_mirando(conversacion_id):
                await asyncio.to_thread(encuesta.marcar_entregada, datos_encuesta["encuesta_id"])
    except Exception:
        logger.warning("No se pudo enviar la encuesta de la conversación %s", conversacion_id, exc_info=True)
    # (Nov-2026: se retiró la invitación a actualizar datos al cerrar: se cruzaba con la encuesta. Queda al
    #  validar el celular ("celular") y durante la espera ("espera").)

    # El conteo "Atendidas hoy" de la cabecera del asesor sube con cada cierre.
    asesor_de_la_conversacion = _obtener_asesor_actual(conversacion_id)

    # Quien esté ESCUCHANDO esta conversación (supervisor, o asesor que ayuda) debe enterarse del cierre:
    # si no, la pantalla se queda quieta y parece que algo falló.
    try:
        if cerrado_por == "asesor":
            quien = "el asesor"
            if asesor_de_la_conversacion:
                quien = f"el asesor {await asyncio.to_thread(_nombre_display, asesor_de_la_conversacion)}"
        elif cerrado_por == "supervisor":
            quien = "un supervisor"
        else:
            quien = "el sistema"
        aviso = f"🔒 Esta conversación fue cerrada por {quien}. Ya no recibirá más mensajes."
        await manager.notificar_escuchas(conversacion_id, {
            "type": "mensaje_conversacion",
            "payload": {"conversacion_id": conversacion_id, "emisor_tipo": "sistema", "texto": aviso},
        })
        await manager.notificar_escuchas(conversacion_id, {
            "type": "conversacion_cerrada",
            "payload": {"conversacion_id": conversacion_id, "cerrado_por": cerrado_por, "texto": aviso},
        })
    except Exception:
        logger.warning("No se pudo avisar el cierre a quienes escuchaban la conversación %s", conversacion_id, exc_info=True)
    if asesor_de_la_conversacion:
        if cerrado_por != "asesor":
            # Cerrada por un supervisor: se la quita de la consola del asesor y del tablero.
            try:
                await manager.enviar_a_asesor(asesor_de_la_conversacion, {
                    "type": "conversacion_removida",
                    "payload": {"conversacion_id": conversacion_id, "motivo": "cerrada", "cerrado_por": cerrado_por},
                })
                await supervisor.notificar_cambio_asesor(asesor_de_la_conversacion, manager)
            except Exception:
                logger.warning("No se pudo avisar el cierre al asesor", exc_info=True)
        try:
            await supervisor.enviar_mis_estadisticas(asesor_de_la_conversacion, manager)
        except Exception:
            pass  # solo es un contador: no debe romper el cierre


# Celular (últimos 9 dígitos) y DNI de una conversación: los del usuario o, si no los tiene, los que se
# capturaron en esa conversación (variables_sesion).
_SQL_TEL_CONV = r"right(regexp_replace(COALESCE(NULLIF(u.telefono, ''), c.variables_sesion->>'CELULAR', ''), '\D', '', 'g'), 9)"
_SQL_DNI_CONV = r"regexp_replace(COALESCE(NULLIF(u.dni, ''), c.variables_sesion->>'DNI', ''), '\D', '', 'g')"
# Nombre / celular / DNI para MOSTRAR: la ficha del usuario y, si está vacía (p. ej. borró sus datos con "No soy
# yo"), lo que capturó el bot en ESA conversación. Requieren los alias u (usuarios_webchat) y c (conversaciones).
_U_NOMBRE = "COALESCE(NULLIF(u.nombre, ''), c.variables_sesion->>'NOMBRE_USUARIO')"
_U_TELEFONO = "COALESCE(NULLIF(u.telefono, ''), c.variables_sesion->>'CELULAR')"
_U_DNI = "COALESCE(NULLIF(u.dni, ''), c.variables_sesion->>'DNI')"


# Conversación SALIENTE = la abrió un SMS que le mandamos (invitación, enlace directo, enlace de sesión o archivo);
# las demás son ENTRANTES (el cliente nos buscó: burbuja, teaser, menú del portal, WhatsApp, etc.).
_ORIGENES_SALIENTES = {"invitacion_sms", "enlace_directo", "enlace_sms"}
_VIA_ORIGEN = {"invitacion_sms": "SMS de invitación", "enlace_directo": "SMS con enlace directo",
               "enlace_sms": "SMS con enlace a su conversación"}
_TIPOS_CONTACTO = {"invitacion": "SMS de invitación", "enlace_directo": "SMS con enlace directo",
                   "archivo": "SMS con archivo"}


def _historial_cliente(conversacion_id_actual: int) -> dict:
    """Historial para el botón 🕘 de la consola: {"conversaciones": [...], "contactos": [...]}.
    - conversaciones: las anteriores del mismo cliente (ver _obtener_historial_usuario), cada una con
      `direccion` (entrante/saliente) y, si fue saliente, `via` (qué SMS la abrió y quién lo mandó).
    - contactos: cada SMS con el que lo contactamos (aunque nunca lo haya abierto), con quién lo envió y si lo
      abrió. None si falta migracion_contactos_salientes.sql."""
    conversaciones = _obtener_historial_usuario(conversacion_id_actual)
    contactos = None
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(f"""SELECT {_SQL_TEL_CONV}, c.iniciado_en, c.origen FROM conversaciones c
                            JOIN usuarios_webchat u ON u.id = c.usuario_id WHERE c.id = %s""", (conversacion_id_actual,))
            tel, inicio_actual, origen_actual = cur.fetchone() or (None, None, None)
            if tel and re.fullmatch(r"9\d{8}", tel):
                cur.execute("SAVEPOINT sp_contactos")
                try:
                    cur.execute("""
                        SELECT cs.enviado_en, cs.tipo, COALESCE(a.nombre_display, a.nombre), cs.rol_emisor, cs.detalle,
                               COALESCE(ed.canjeado_en, ea.canjeado_en), COALESCE(ed.conversacion_id, ea.conversacion_id)
                        FROM contactos_salientes cs
                        LEFT JOIN asesores a ON a.id = cs.enviado_por
                        LEFT JOIN enlaces_directos ed ON ed.id = cs.enlace_id
                        LEFT JOIN envios_archivo ea ON ea.id = cs.envio_archivo_id
                        WHERE right(cs.celular, 9) = %s ORDER BY cs.enviado_en DESC LIMIT 100""", (tel,))
                    filas = cur.fetchall()
                    cur.execute("RELEASE SAVEPOINT sp_contactos")
                except Exception:  # noqa: BLE001
                    cur.execute("ROLLBACK TO SAVEPOINT sp_contactos")
                    filas = None
                if filas is not None:
                    # Conversaciones de este cliente que abrió un SMS de invitación (el enlace simple no lleva
                    # token: se asocia por celular y fecha, dentro de los 3 días siguientes al envío).
                    por_invitacion = [(datetime.fromisoformat(c["iniciado_en"]), c["conversacion_id"])
                                      for c in conversaciones if c.get("origen") == "invitacion_sms" and c["iniciado_en"]]
                    if origen_actual == "invitacion_sms" and inicio_actual:
                        por_invitacion.append((inicio_actual, conversacion_id_actual))
                    contactos = []
                    for enviado, tipo, remitente, rol, detalle, abierto_en, conv in filas:
                        if tipo == "invitacion" and abierto_en is None:
                            despues = sorted(x for x in por_invitacion if enviado <= x[0] <= enviado + timedelta(days=3))
                            if despues:
                                abierto_en, conv = despues[0]
                        contactos.append({
                            "enviado_en": enviado.isoformat(), "tipo": tipo, "tipo_texto": _TIPOS_CONTACTO.get(tipo, tipo),
                            "enviado_por": remitente or "", "rol": rol or "", "detalle": detalle or "",
                            "abierto_en": abierto_en.isoformat() if abierto_en else None, "conversacion_id": conv,
                            "es_actual": conv == conversacion_id_actual})
        conn.rollback()
    finally:
        release_connection(conn)
    # Qué SMS abrió cada conversación saliente: el contacto que la generó o, si no se sabe, el último enviado a ese
    # celular en los 7 días anteriores.
    for c in conversaciones:
        c["direccion"] = "saliente" if c.get("origen") in _ORIGENES_SALIENTES else "entrante"
        if c["direccion"] != "saliente" or not contactos or not c["iniciado_en"]:
            continue
        inicio = datetime.fromisoformat(c["iniciado_en"])
        propio = next((k for k in contactos if k["conversacion_id"] == c["conversacion_id"]), None)
        previo = propio or next((k for k in contactos if datetime.fromisoformat(k["enviado_en"]) <= inicio
                                 <= datetime.fromisoformat(k["enviado_en"]) + timedelta(days=7)), None)
        if previo:
            c["via"] = previo["tipo_texto"] + (f" de {previo['enviado_por']}" if previo["enviado_por"] else "")
    return {"conversaciones": conversaciones, "contactos": contactos}


def _obtener_historial_usuario(conversacion_id_actual: int) -> list:
    """Conversaciones anteriores del mismo cliente, sin incluir la actual — para el botón de historial en la
    consola de asesor. Antes se buscaba solo por usuario_id (el mismo navegador): si el cliente escribía desde
    otro celular u otro navegador, o tocaba "Cambiar mis datos", la asesora no veía sus conversaciones
    pasadas. Ahora también por el mismo celular o el mismo DNI, y con ellas las demás conversaciones de esos
    mismos navegadores. `coincide` dice por qué se encontró."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""WITH a AS (
                       SELECT c.usuario_id, {_SQL_TEL_CONV} AS tel, {_SQL_DNI_CONV} AS dni
                       FROM conversaciones c JOIN usuarios_webchat u ON u.id = c.usuario_id
                       WHERE c.id = %s
                   ), x AS (
                       SELECT c.id, c.iniciado_en, c.estado, c.campana_id, c.etiqueta_cierre_id, c.usuario_id, c.origen,
                              {_SQL_ASESORES_CONV} AS atendieron,
                              {_SQL_TEL_CONV} AS tel, {_SQL_DNI_CONV} AS dni
                       FROM conversaciones c JOIN usuarios_webchat u ON u.id = c.usuario_id
                       WHERE c.id <> %s
                   ), m AS (   -- las que coinciden directo
                       SELECT x.*, x.usuario_id = a.usuario_id AS mismo_navegador,
                              (a.tel ~ '^9[0-9]{{8}}$' AND x.tel = a.tel) AS mismo_celular,
                              (length(a.dni) >= 8 AND x.dni = a.dni) AS mismo_dni
                       FROM x CROSS JOIN a
                       WHERE x.usuario_id = a.usuario_id
                          OR (a.tel ~ '^9[0-9]{{8}}$' AND x.tel = a.tel)
                          OR (length(a.dni) >= 8 AND x.dni = a.dni)
                   ), todas AS (   -- y además las otras de esos mismos navegadores
                       SELECT id, iniciado_en, estado, campana_id, etiqueta_cierre_id, origen, atendieron,
                              mismo_navegador, mismo_celular, mismo_dni FROM m
                       UNION ALL
                       SELECT x.id, x.iniciado_en, x.estado, x.campana_id, x.etiqueta_cierre_id, x.origen, x.atendieron,
                              TRUE, FALSE, FALSE
                       FROM x WHERE x.usuario_id IN (SELECT usuario_id FROM m) AND x.id NOT IN (SELECT id FROM m)
                   )
                   SELECT x.id, x.iniciado_en, x.estado, cam.nombre, et.nombre,
                          x.mismo_navegador, x.mismo_celular, x.mismo_dni, x.origen, x.atendieron
                   FROM todas x
                   LEFT JOIN campanas cam ON cam.id = x.campana_id
                   LEFT JOIN etiquetas_cierre et ON et.id = x.etiqueta_cierre_id
                   ORDER BY x.iniciado_en DESC
                   LIMIT 100""",
                (conversacion_id_actual, conversacion_id_actual),
            )
            resultado = []
            for cid, ts, estado, campana, etiqueta, mismo_nav, mismo_cel, mismo_dni, origen, atendieron in cur.fetchall():
                coincide = [t for t, ok in (("celular", mismo_cel), ("dni", mismo_dni)) if ok]
                if mismo_nav and not coincide:
                    coincide = ["navegador"]
                resultado.append({"conversacion_id": cid, "iniciado_en": ts.isoformat() if ts else None,
                                  "estado": estado, "campana": campana, "etiqueta": etiqueta, "coincide": coincide,
                                  "origen": origen, "atendieron": atendieron})
            return resultado
    finally:
        release_connection(conn)


def _obtener_estado_conversacion(conversacion_id: int):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT estado, asesor_id FROM conversaciones WHERE id = %s", (conversacion_id,)
            )
            return cur.fetchone()
    finally:
        release_connection(conn)


# --- Reenvío de SMS / llamada con el token OTP, durante la verificación de
# celular (nodo bot_menus "webchat_valida_pide_codigo") ---------------------
#
# Esto NO se maneja como un nodo más de bot_menus a propósito: ese nodo es
# "captura_dato" (espera que la persona escriba el código de 6 dígitos como
# texto libre), y bot_engine.recibir_entrada_usuario() no permite que un
# mismo nodo acepte a la vez texto libre Y un click de botón/menú -- un nodo
# "menu" solo avanza con un id/label exacto, lo que rompería la captura del
# código. Por eso el botón de reenvío se maneja directo acá, al margen del
# árbol de bot_menus, leyendo y escribiendo variables_sesion a mano.
# (El "token por llamada" se retiró: el proveedor nunca logró que funcionara.)


def _obtener_nodo_y_variables(conversacion_id: int):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT nodo_actual, variables_sesion FROM conversaciones WHERE id = %s",
                (conversacion_id,),
            )
            nodo_actual, variables_sesion = cur.fetchone()
            return nodo_actual, (variables_sesion or {})
    finally:
        release_connection(conn)


def _guardar_variables_sesion(conversacion_id: int, variables: dict):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE conversaciones SET variables_sesion = %s WHERE id = %s",
                (json.dumps(variables), conversacion_id),
            )
        conn.commit()
    finally:
        release_connection(conn)


def _reenviar_codigo_otp(conversacion_id: int) -> dict:
    """Genera un código nuevo y lo reenvía por SMS -- botón "Reenviar código" del widget. Solo funciona
    mientras la conversación sigue parada en webchat_valida_pide_codigo. Los códigos anteriores siguen
    valiendo 10 minutos (api_handlers.registrar_codigo_otp): si el primer SMS llega tarde, igual sirve.
    Lleva la cuenta en OTP_REENVIOS (tras api_handlers.OTP_REENVIOS_PARA_AYUDA se ofrece pedir ayuda)."""
    nodo_actual, variables = _obtener_nodo_y_variables(conversacion_id)
    if nodo_actual != "webchat_valida_pide_codigo":
        return {"ok": False, "motivo": "fuera_de_flujo"}

    celular = (variables.get("CELULAR") or "").strip()
    if not celular:
        return {"ok": False, "motivo": "sin_celular"}

    reenvios = int(variables.get("OTP_REENVIOS") or 0) + 1
    codigo = _generar_codigo_otp()
    texto_otp = api_handlers.texto_sms_otp(codigo, variables)
    if not enviar_sms_danaconnect(celular, texto_otp, "otp_reenvio", conversacion_id,
                                  texto_registro=texto_otp.replace(codigo, "••••••")):
        return {"ok": False, "motivo": "error_envio"}

    variables["OTP_REENVIOS"] = reenvios
    api_handlers.registrar_codigo_otp(variables, celular, codigo)
    # Mismo shape que deja el nodo accion_api "enviar_sms_otp" -- así
    # {{ENVIO_SMS.response.codigo}} sigue funcionando igual en
    # webchat_valida_evalua_codigo cuando la persona escriba el código nuevo.
    variables["ENVIO_SMS"] = {"status": 200, "response": {"enviado": True, "codigo": codigo}}
    _guardar_variables_sesion(conversacion_id, variables)
    return {"ok": True, **api_handlers.acciones_otp(variables)}


def _fijar_dominio_otp(conversacion_id: int, host) -> None:
    """Dominio de la página donde está abierto el chat, para la línea "@dominio #código" del SMS (WebOTP)."""
    dominio = api_handlers.dominio_otp_valido(host)
    if not dominio or not conversacion_id:
        return
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE conversaciones
                   SET variables_sesion = COALESCE(variables_sesion::jsonb, '{}'::jsonb) || jsonb_build_object('OTP_DOMINIO', %s::text)
                   WHERE id = %s AND estado = 'bot'
                     AND COALESCE(variables_sesion::jsonb ->> 'OTP_DOMINIO', '') <> %s""",
                (dominio, conversacion_id, dominio))
        conn.commit()
    except Exception:  # noqa: BLE001 — es una ayuda, no debe afectar al chat
        conn.rollback()
        logger.warning("No se pudo guardar el dominio del chat de %s", conversacion_id, exc_info=True)
    finally:
        release_connection(conn)


# ---------------------------------------------------------------------------
# "No me llega el código": el cliente pide que un supervisor valide su celular. Los supervisores ven la lista
# "📱 Validaciones" y abren la conversación; ahí ya está el botón "Validar sin código" (con llamada de control).
# ---------------------------------------------------------------------------
VALIDACION_AYUDA_HORAS = 3   # pedidos más antiguos ya no se muestran


def _pedir_validacion_manual(conversacion_id: int) -> dict:
    nodo_actual, variables = _obtener_nodo_y_variables(conversacion_id)
    if nodo_actual != _NODO_PIDE_CODIGO:
        return {"ok": False, "motivo": "fuera_de_flujo"}
    if int(variables.get("OTP_REENVIOS") or 0) < api_handlers.OTP_REENVIOS_PARA_AYUDA:
        return {"ok": False, "motivo": "muy_pronto"}
    ya = bool(variables.get("OTP_AYUDA_PEDIDA"))
    if not ya:
        variables["OTP_AYUDA_PEDIDA"] = datetime.now(LIMA_TZ).isoformat()
        _guardar_variables_sesion(conversacion_id, variables)
    return {"ok": True, "repetido": ya, **api_handlers.acciones_otp(variables)}


def _validaciones_pendientes() -> list:
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT c.id, c.variables_sesion::jsonb ->> 'CELULAR',
                          COALESCE(NULLIF(u.nombre, ''), c.variables_sesion::jsonb ->> 'NOMBRE_USUARIO'),
                          COALESCE(NULLIF(u.dni, ''), c.variables_sesion::jsonb ->> 'DNI'),
                          c.variables_sesion::jsonb ->> 'OTP_AYUDA_PEDIDA', c.entrada_cola
                   FROM conversaciones c JOIN usuarios_webchat u ON u.id = c.usuario_id
                   WHERE c.estado = 'bot' AND c.nodo_actual = %s
                     AND c.variables_sesion::jsonb ? 'OTP_AYUDA_PEDIDA'
                     AND c.iniciado_en >= now() - make_interval(hours => %s)
                   ORDER BY c.variables_sesion::jsonb ->> 'OTP_AYUDA_PEDIDA'""",
                (_NODO_PIDE_CODIGO, VALIDACION_AYUDA_HORAS + 24))
            filas = cur.fetchall()
        conn.rollback()
    finally:
        release_connection(conn)
    limite = datetime.now(LIMA_TZ) - timedelta(hours=VALIDACION_AYUDA_HORAS)
    lista = []
    for cid, celular, nombre, dni, pedido, entrada_cola in filas:
        try:
            pedido_dt = datetime.fromisoformat(pedido)
        except (TypeError, ValueError):
            continue
        if pedido_dt < limite:
            continue
        lista.append({"conversacion_id": cid, "celular": celular or "", "nombre": nombre or "Cliente",
                      "dni": dni or "", "pedido_en": pedido_dt.isoformat(),
                      "en_linea": manager.widget_conectado(cid),
                      "entrada_cola": entrada_cola.isoformat() if entrada_cola else None})
    return lista


async def _notificar_validaciones(supervisor_id: int | None = None):
    try:
        lista = await asyncio.to_thread(_validaciones_pendientes)
    except Exception:
        logger.warning("No se pudo armar la lista de validaciones pendientes", exc_info=True)
        return
    evento = {"type": "validaciones_pendientes", "payload": {"lista": lista}}
    if supervisor_id is None:
        await manager.enviar_a_todos_supervisores(evento)
    else:
        await manager.enviar_a_supervisor(supervisor_id, evento)


async def _avisar_si_asesor_ausente(conversacion_id, estado, asesor_id, websocket):
    """El cliente acaba de escribir en una conversación asignada: si su asesor está desconectado o en pausa, se le
    avisa con la opción de esperarle u (si hay alguien disponible en la campaña) pedir otro asesor."""
    if estado != "asignada" or not asesor_id:
        return
    aviso = await asyncio.to_thread(asignacion.revisar_asesor_ausente, conversacion_id, asesor_id)
    if not aviso:
        return
    await websocket.send_json({"type": "asesor_ausente", "payload": aviso})
    await manager.notificar_escuchas(conversacion_id, {
        "type": "mensaje_conversacion",
        "payload": {"conversacion_id": conversacion_id, "emisor_tipo": "bot", "texto": aviso["texto"]},
    })


def _guardar_mensaje_usuario(conversacion_id: int, texto: str, respondido_a_id: int | None = None) -> int:
    metadata = {"respondido_a_id": respondido_a_id} if respondido_a_id else None
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO mensajes (conversacion_id, emisor_tipo, tipo_contenido, contenido, metadata, enviado_en)
                   VALUES (%s, 'usuario', 'texto', %s, %s, %s) RETURNING id""",
                (conversacion_id, texto, json.dumps(metadata) if metadata else None, datetime.now(LIMA_TZ)),
            )
            mensaje_id = cur.fetchone()[0]
        conn.commit()
        return mensaje_id
    finally:
        release_connection(conn)


def _guardar_mensaje_usuario_archivo(conversacion_id: int, ruta: str, respondido_a_id: int | None = None) -> int:
    """OJO: 'ruta' debe ser el nombre del objeto en el bucket (p.ej.
    'webchat/uuid.jpg'), NUNCA una URL firmada — una firmada guardada acá
    queda permanentemente inaccesible en cuanto expira. Para ver el archivo
    más tarde, se pide una firmada nueva a GET /archivo-receta."""
    metadata = {"respondido_a_id": respondido_a_id} if respondido_a_id else None
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO mensajes (conversacion_id, emisor_tipo, tipo_contenido, contenido, metadata, enviado_en)
                   VALUES (%s, 'usuario', 'archivo', %s, %s, %s) RETURNING id""",
                (conversacion_id, ruta, json.dumps(metadata) if metadata else None, datetime.now(LIMA_TZ)),
            )
            mensaje_id = cur.fetchone()[0]
        conn.commit()
        return mensaje_id
    finally:
        release_connection(conn)


def _guardar_mensaje_sistema(conversacion_id: int, texto: str):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO mensajes (conversacion_id, emisor_tipo, tipo_contenido, contenido, enviado_en)
                   VALUES (%s, 'sistema', 'texto', %s, %s)""",
                (conversacion_id, texto, datetime.now(LIMA_TZ)),
            )
        conn.commit()
    finally:
        release_connection(conn)


# ---------------------------------------------------------------------------
# Editar / responder-citando / eliminar mensajes (widget, asesor y
# supervisor) — igual que WhatsApp: cada quien solo sobre SUS propios
# mensajes, "editar" con ventana de 2 minutos y solo para texto, "eliminar"
# sin límite de tiempo pero dejando una "huella" (queda el mensaje, vacío,
# con metadata.eliminado_en/eliminado_por) en vez de desaparecer de la fila.
# "Responder" es aparte: no modifica nada, solo guarda metadata.respondido_a_id
# al CREAR un mensaje nuevo (ver _guardar_mensaje_usuario y similares).
# ---------------------------------------------------------------------------
VENTANA_EDICION_MINUTOS = 2


def _parsear_metadata(valor) -> dict:
    if not valor:
        return {}
    if isinstance(valor, dict):
        return valor
    try:
        return json.loads(valor)
    except Exception:
        return {}


def _obtener_mensaje(mensaje_id: int) -> dict | None:
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT id, conversacion_id, emisor_tipo, emisor_id, tipo_contenido,
                          contenido, metadata, enviado_en
                   FROM mensajes WHERE id = %s""",
                (mensaje_id,),
            )
            row = cur.fetchone()
            if not row:
                return None
            mid, conv_id, emisor_tipo, emisor_id, tipo_c, contenido, metadata, enviado_en = row
            return {
                "id": mid, "conversacion_id": conv_id, "emisor_tipo": emisor_tipo,
                "emisor_id": emisor_id, "tipo_contenido": tipo_c, "contenido": contenido,
                "metadata": _parsear_metadata(metadata), "enviado_en": enviado_en,
            }
    finally:
        release_connection(conn)


def _obtener_preview_mensaje(mensaje_id: int | None) -> dict | None:
    """Resumen corto de un mensaje para mostrar como 'cita' arriba de la
    respuesta (igual que el recuadro gris de WhatsApp) — se resuelve en el
    servidor así ninguna de las 3 vistas necesita buscarlo por su cuenta."""
    if not mensaje_id:
        return None
    m = _obtener_mensaje(mensaje_id)
    if not m:
        return None
    if m["metadata"].get("eliminado_en"):
        texto = "Este mensaje se eliminó"
    elif m["tipo_contenido"] == "archivo":
        texto = "📎 Archivo"
    elif m["tipo_contenido"] == "boton_click":
        texto = m["contenido"] or "Opción seleccionada"
    else:
        texto = m["contenido"] or ""
    return {"mensaje_id": mensaje_id, "emisor_tipo": m["emisor_tipo"], "texto": texto[:160]}


def _editar_mensaje(mensaje_id: int, conversacion_id: int, emisor_tipo_esperado: str,
                     emisor_id_esperado: int | None, nuevo_texto: str) -> dict | None:
    """None si no se pudo editar (mensaje ajeno, de otra conversación, ya
    eliminado, no es de texto, o ya pasó la ventana de 2 minutos)."""
    nuevo_texto = (nuevo_texto or "").strip()
    if not nuevo_texto:
        return None
    m = _obtener_mensaje(mensaje_id)
    if not m or m["conversacion_id"] != conversacion_id or m["emisor_tipo"] != emisor_tipo_esperado:
        return None
    if emisor_id_esperado is not None and m["emisor_id"] != emisor_id_esperado:
        return None
    if m["tipo_contenido"] != "texto" or m["metadata"].get("eliminado_en"):
        return None
    if datetime.now(LIMA_TZ) - m["enviado_en"] > timedelta(minutes=VENTANA_EDICION_MINUTOS):
        return None

    ahora = datetime.now(LIMA_TZ)
    nueva_metadata = {**m["metadata"], "editado_en": ahora.isoformat()}
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE mensajes SET contenido = %s, metadata = %s WHERE id = %s",
                (nuevo_texto, json.dumps(nueva_metadata), mensaje_id),
            )
        conn.commit()
    finally:
        release_connection(conn)
    return {"conversacion_id": conversacion_id, "mensaje_id": mensaje_id, "texto": nuevo_texto,
            "editado_en": ahora.isoformat()}


def _eliminar_mensaje(mensaje_id: int, conversacion_id: int, emisor_tipo_esperado: str,
                       emisor_id_esperado: int | None, eliminado_por: str) -> dict | None:
    """None si no se pudo eliminar (mensaje ajeno, de otra conversación, o ya
    estaba eliminado). No borra la fila — deja la 'huella' en metadata."""
    m = _obtener_mensaje(mensaje_id)
    if not m or m["conversacion_id"] != conversacion_id or m["emisor_tipo"] != emisor_tipo_esperado:
        return None
    if emisor_id_esperado is not None and m["emisor_id"] != emisor_id_esperado:
        return None
    if m["metadata"].get("eliminado_en"):
        return None

    ahora = datetime.now(LIMA_TZ)
    nueva_metadata = {**m["metadata"], "eliminado_en": ahora.isoformat(), "eliminado_por": eliminado_por}
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE mensajes SET metadata = %s WHERE id = %s",
                (json.dumps(nueva_metadata), mensaje_id),
            )
        conn.commit()
    finally:
        release_connection(conn)
    return {"conversacion_id": conversacion_id, "mensaje_id": mensaje_id,
            "eliminado_en": ahora.isoformat(), "eliminado_por": eliminado_por}


def _resumen_reacciones(metadata) -> dict:
    """{emoji: cantidad} a partir de metadata['reacciones'] ({actor: emoji})."""
    resumen = {}
    for emoji in ((metadata or {}).get("reacciones") or {}).values():
        resumen[emoji] = resumen.get(emoji, 0) + 1
    return resumen


def _reaccionar_mensaje(mensaje_id, conversacion_id, actor_key: str, emoji) -> dict | None:
    """Pone (o quita, si es el mismo emoji) la reacción de `actor_key`
    ('usuario', 'asesor:7', 'supervisor:2') a un mensaje — una reacción por
    persona, como WhatsApp. Se guarda en metadata['reacciones'] del mensaje.
    None si no aplica (emoji inválido, mensaje ajeno a la conversación o
    eliminado)."""
    emoji = (emoji or "").strip() if isinstance(emoji, str) else ""
    if not emoji or len(emoji) > 16 or any(c.isalnum() or c.isspace() for c in emoji):
        return None
    try:
        mensaje_id = int(mensaje_id)
    except (TypeError, ValueError):
        return None
    m = _obtener_mensaje(mensaje_id)
    if not m or m["conversacion_id"] != conversacion_id or m["metadata"].get("eliminado_en"):
        return None
    if m["emisor_tipo"] == "sistema":
        return None

    reacciones = dict(m["metadata"].get("reacciones") or {})
    if reacciones.get(actor_key) == emoji:
        del reacciones[actor_key]
    else:
        reacciones[actor_key] = emoji
    nueva_metadata = {**m["metadata"], "reacciones": reacciones}
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE mensajes SET metadata = %s WHERE id = %s",
                        (json.dumps(nueva_metadata), mensaje_id))
        conn.commit()
    finally:
        release_connection(conn)
    return {"conversacion_id": conversacion_id, "mensaje_id": mensaje_id,
            "reacciones": _resumen_reacciones(nueva_metadata)}


_BANDERAS_VALIDAS = ("rojo", "azul", "amarillo", "verde")


def _cambiar_bandera(conversacion_id: int, bandera: str | None, asesor_id_esperado: int | None) -> dict | None:
    """Marca (o quita) la bandera de color de una conversación VIVA (estado
    'asignada') — es solo una ayuda visual interna para que asesor/supervisor
    identifiquen el proceso en el que va cada caso, nunca la ve el paciente.
    bandera=None equivale a la bandera blanca/transparente (sin marca).

    Si asesor_id_esperado viene dado (lo llama la consola de asesor), solo
    puede marcar SUS PROPIAS conversaciones — si viene None (lo llama la
    consola de supervisor), puede marcar cualquiera que siga asignada.
    Devuelve {"conversacion_id", "bandera", "asesor_id"} o None si no aplicó
    (conversación inexistente/cerrada, o ajena)."""
    if bandera is not None and bandera not in _BANDERAS_VALIDAS:
        return None
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT asesor_id, estado FROM conversaciones WHERE id = %s",
                (conversacion_id,),
            )
            row = cur.fetchone()
            if row is None:
                return None
            asesor_id_dueno, estado = row
            if estado != "asignada":
                return None
            if asesor_id_esperado is not None and asesor_id_dueno != asesor_id_esperado:
                return None
            cur.execute(
                "UPDATE conversaciones SET bandera = %s WHERE id = %s",
                (bandera, conversacion_id),
            )
        conn.commit()
    finally:
        release_connection(conn)
    return {"conversacion_id": conversacion_id, "bandera": bandera, "asesor_id": asesor_id_dueno}


async def _difundir_bandera_cambiada(conversacion_id: int, bandera: str | None, asesor_id: int | None):
    """Avisa al asesor dueño y a los supervisores escuchando — nunca al
    widget, porque la bandera es una marca interna, no algo que vea el
    paciente. También refresca el tablero de supervisor (el punto de color
    en la mini-lista de conversaciones de cada asesor)."""
    payload = {"conversacion_id": conversacion_id, "bandera": bandera}
    if asesor_id:
        await manager.enviar_a_asesor(asesor_id, {"type": "bandera_cambiada", "payload": payload})
    await manager.notificar_escuchas(conversacion_id, {"type": "bandera_cambiada", "payload": payload})
    if asesor_id:
        await supervisor.notificar_cambio_asesor(asesor_id, manager)


async def _difundir_mensaje_modificado(evento_type: str, conversacion_id: int, payload: dict):
    """Avisa a TODOS los que puedan estar viendo esta conversación (el
    widget del paciente, el asesor asignado, y cualquier supervisor
    escuchando) de que un mensaje se editó o se eliminó, para que las 3
    vistas se actualicen al toque — incluye de vuelta al que hizo la
    acción, así ninguna de las 3 vistas necesita actualizar su propio
    pantalla de forma optimista (más simple, y siempre coincide con lo que
    de verdad quedó guardado)."""
    await manager.enviar_a_widget(conversacion_id, {"type": evento_type, "payload": payload})
    estado = await asyncio.to_thread(_obtener_estado_conversacion, conversacion_id)
    if estado:
        _, asesor_id_actual = estado
        if asesor_id_actual:
            await manager.enviar_a_asesor(asesor_id_actual, {"type": evento_type, "payload": payload})
    await manager.notificar_escuchas(conversacion_id, {"type": evento_type, "payload": payload})



# ---------------------------------------------------------------------------
# Traspaso de la conversación a otro dispositivo (laptop -> celular) por QR.
# El QR NO lleva la llave de la sesión: lleva un código de un solo uso que vence
# a los 5 minutos y que el celular canjea por la llave. Si alguien fotografía el
# QR después de usado o vencido, no sirve.
# ---------------------------------------------------------------------------
TRASPASO_VIGENCIA_SEG = 300
TRASPASO_PC_VIGENCIA_SEG = 1800


def _crear_traspaso(sesion_token: str, url_cliente, vigencia_seg: int = None) -> dict:
    vigencia_seg = vigencia_seg or TRASPASO_VIGENCIA_SEG
    widget_url = (supervisor.obtener_configuracion("widget_url") or "").strip()
    if not widget_url and isinstance(url_cliente, str) and url_cliente.startswith(("https://", "http://")):
        widget_url = url_cliente.strip()[:500]
    if not widget_url:
        return {"ok": False, "motivo": "No se pudo determinar la página del chat."}
    try:
        import segno
    except ImportError:
        logger.exception("Falta la librería segno para generar el QR")
        return {"ok": False, "motivo": "No se pudo generar el código QR por ahora."}

    codigo = secrets.token_urlsafe(24)
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM usuarios_webchat WHERE sesion_token = %s", (sesion_token,))
            fila = cur.fetchone()
            if not fila:
                return {"ok": False, "motivo": "Sesión no encontrada."}
            # Solo el último código sirve: los anteriores sin usar se invalidan.
            cur.execute("DELETE FROM traspasos_sesion WHERE usuario_id = %s AND usado_en IS NULL", (fila[0],))
            cur.execute(
                "INSERT INTO traspasos_sesion (codigo, usuario_id, creado_en, expira_en) VALUES (%s, %s, %s, %s)",
                (codigo, fila[0], datetime.now(LIMA_TZ),
                 datetime.now(LIMA_TZ) + timedelta(seconds=vigencia_seg)),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        logger.exception("No se pudo crear el traspaso (¿falta migracion_traspaso_qr.sql?)")
        return {"ok": False, "motivo": "No se pudo generar el código QR por ahora."}
    finally:
        release_connection(conn)

    separador = "&" if "?" in widget_url else "?"
    enlace = f"{widget_url}{separador}wct={codigo}"
    qr = segno.make(enlace, error="m")
    return {"ok": True, "qr": qr.svg_data_uri(scale=6, border=2, dark="#0A2540"),
            "expira_seg": vigencia_seg, "enlace": enlace}


# --- Verificación inversa por WhatsApp (respaldo del SMS) -------------------
WHATSAPP_VERIFICACION_NUMERO_DEFECTO = "51955973936"


def _numero_whatsapp_verificacion() -> str:
    try:
        valor = (supervisor.obtener_configuracion("whatsapp_verificacion_numero") or "").strip()
    except Exception:
        valor = ""
    digitos = "".join(c for c in valor if c.isdigit())
    return digitos or WHATSAPP_VERIFICACION_NUMERO_DEFECTO


class VerificacionWhatsapp(BaseModel):
    celular: str
    mensaje: str


_MENSAJES_VERIFICACION = {
    "ok": "✅ Listo, tu celular quedó verificado. Vuelve a la pestaña del chat de Sanitas.",
    "ya_verificado": "✅ Tu celular ya está verificado. Vuelve a la pestaña del chat de Sanitas.",
    "formato": "No pudimos leer el código. Envía el mensaje tal como aparece en el chat de Sanitas (VERIFICAR-123456).",
    "no_existe": "Ese código no es válido. Genera uno nuevo desde el chat de Sanitas.",
    "vencido": "Ese código venció. Genera uno nuevo desde el chat de Sanitas.",
    "celular_distinto": "Debes enviar el código desde el mismo celular que registraste en el chat.",
    "ya_usado": "Ese código ya fue utilizado. Genera uno nuevo desde el chat de Sanitas.",
    "bloqueado": "Demasiados intentos. Espera unos minutos y vuelve a intentarlo desde el chat de Sanitas.",
    "error": "No pudimos verificar en este momento. Inténtalo de nuevo desde el chat de Sanitas.",
}


@app.post("/verificacion/whatsapp")
async def verificacion_whatsapp_endpoint(datos: VerificacionWhatsapp, authorization: str = Header(None)):
    """Lo llama el bot de Chattigo (nodo CONNECTOR_SERVICE) con el número REAL del remitente
    (USER_IDENTIFIER) y el texto que escribió. Siempre responde 200 con {verificado, motivo, mensaje}
    para que el bot pueda mostrar el mensaje adecuado; solo la ApiKey inválida da 401."""
    esperado = os.environ.get("SOFI_APIS_KEY") or ""
    recibido = (authorization or "").strip()
    if recibido.lower().startswith("apikey "):
        recibido = recibido[7:].strip()
    if not esperado or not secrets.compare_digest(recibido.encode(), esperado.encode()):
        raise HTTPException(status_code=401, detail="No autorizado")

    resultado = await asyncio.to_thread(
        verificacion_whatsapp.confirmar, datos.celular[:30], datos.mensaje[:200])
    if resultado.get("verificado") and resultado.get("conversacion_id"):
        try:  # Si el widget está en esta misma instancia, se entera al instante (si no, lo consulta él).
            await manager.enviar_a_widget(resultado["conversacion_id"],
                                          {"type": "verificacion_whatsapp_ok", "payload": {}})
        except Exception:
            pass
    motivo = resultado.get("motivo") or "error"
    return {"verificado": bool(resultado.get("verificado")), "motivo": motivo,
            "mensaje": _MENSAJES_VERIFICACION.get(motivo, _MENSAJES_VERIFICACION["error"])}


async def _aplicar_verificacion_whatsapp(conversacion_id: int, websocket: WebSocket, codigo: str):
    """El código de WhatsApp ya está verificado en la base: se hace avanzar el bot exactamente
    como si la persona hubiera escrito el código del SMS (un solo uso)."""
    nodo_actual, variables = await asyncio.to_thread(_obtener_nodo_y_variables, conversacion_id)
    if nodo_actual != "webchat_valida_pide_codigo":
        return
    if not await asyncio.to_thread(verificacion_whatsapp.consumir, conversacion_id, codigo):
        return
    variables["ENVIO_SMS"] = {"status": 200, "response": {"enviado": True, "codigo": codigo}}
    variables["OTP_METODO"] = "whatsapp"
    await asyncio.to_thread(_guardar_variables_sesion, conversacion_id, variables)
    desde_mensaje_id = (await asyncio.to_thread(_ultimo_mensaje_id, conversacion_id)
                        if _hay_escuchas(conversacion_id) else None)
    eventos = await asyncio.to_thread(recibir_entrada_usuario, conversacion_id, texto=codigo)
    await websocket.send_json({"type": "verificacion_whatsapp_completada", "payload": {}})
    celular_verificado = _celular_verificado_en(eventos)
    if celular_verificado is not None:
        union = await asyncio.to_thread(_unir_a_conversacion_abierta, conversacion_id, celular_verificado)
        if union:
            await _avisar_union(websocket, union)
            return
    await _procesar_eventos_bot(conversacion_id, websocket, eventos)
    if desde_mensaje_id is not None:
        await _notificar_escuchas_mensajes_nuevos(conversacion_id, desde_mensaje_id)


class CanjearTraspaso(BaseModel):
    codigo: str


@app.post("/widget/traspaso/canjear")
def canjear_traspaso(datos: CanjearTraspaso):
    """El celular entrega el código del QR y recibe la llave de la sesión. Un solo uso."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE traspasos_sesion SET usado_en = %s
                   WHERE codigo = %s AND usado_en IS NULL AND expira_en > %s
                   RETURNING usuario_id""",
                (datetime.now(LIMA_TZ), datos.codigo[:100], datetime.now(LIMA_TZ)),
            )
            fila = cur.fetchone()
            if not fila:
                conn.commit()
                raise HTTPException(status_code=410, detail="El código venció o ya se usó")
            cur.execute("SELECT sesion_token FROM usuarios_webchat WHERE id = %s", (fila[0],))
            token = cur.fetchone()[0]
        conn.commit()
        return {"sesion_token": token}
    except HTTPException:
        raise
    except Exception:
        conn.rollback()
        logger.exception("Error canjeando el traspaso")
        raise HTTPException(status_code=500, detail="No se pudo continuar la conversación")
    finally:
        release_connection(conn)


_TIPOS_FIABLES = {"mensaje_usuario", "click_opcion", "archivo_subido", "formulario_completado"}
_TIPOS_FIABLES_STAFF = {"mensaje_asesor", "mensaje_asesor_archivo", "responder_directo", "responder_directo_archivo"}
_cids_widget: dict = {}


async def _registrar_cid(token: str, cid: str) -> bool:
    """Como _registrar_cid_widget, pero también mira las otras instancias (widget_cids): tras un reinicio o un
    cambio de instancia el widget reenvía lo que no tenía confirmado y no se debe procesar dos veces."""
    if cid in _cids_widget.get(token, []):
        return False
    nuevo = await asyncio.to_thread(bus.cid_nuevo, token, cid)
    if nuevo is False:
        return False
    return _registrar_cid_widget(token, cid)


def _registrar_cid_widget(token: str, cid: str) -> bool:
    """True si el cid es nuevo (hay que procesarlo); False si ya se procesó (reenvío tras un corte de red)."""
    vistos = _cids_widget.setdefault(token, [])
    if cid in vistos:
        return False
    vistos.append(cid)
    if len(vistos) > 200:
        del vistos[:100]
    if len(_cids_widget) > 5000:
        for k in list(_cids_widget)[:2500]:
            _cids_widget.pop(k, None)
    return True


class _Candados:
    """Candados asyncio por clave (token o conversación), que se borran solos al quedar libres.
    Las llamadas a la base del widget corren en hilos (asyncio.to_thread) para no congelar el servidor;
    estos candados mantienen el orden que antes daba el event loop: dos pestañas con el mismo token no
    crean dos conversaciones, y los mensajes de una misma conversación se procesan de a uno."""
    def __init__(self):
        self._d: dict = {}

    @contextlib.asynccontextmanager
    async def __call__(self, clave):
        ent = self._d.get(clave)
        if ent is None:
            ent = self._d[clave] = [asyncio.Lock(), 0]
        ent[1] += 1
        try:
            async with ent[0]:
                yield
        finally:
            ent[1] -= 1
            if ent[1] == 0 and self._d.get(clave) is ent:
                del self._d[clave]


_candado_widget = _Candados()


async def _crear_o_reanudar_async(sesion_token: str):
    async with _candado_widget(("token", sesion_token)):
        return await asyncio.to_thread(_crear_o_reanudar_conversacion, sesion_token)


# Intención inicial (teaser de Sofi, enlaces del portal o ?intent=): se ejecuta como si el cliente hubiera tocado
# ese botón del menú inicial, así se reutiliza el flujo de siempre (validación de celular incluida).
INTENCIONES = {
    "entrega_medicamentos": "med",
    "compra_sctr": "sctr",
    "consultas_generales": "con",
    "contratar_eps": "eps",
}
_NODOS_MENU_INTENCION = ("webchat_bienvenida", "webchat_menu_principal")


def _opcion_para_intencion(conversacion_id: int, intencion: str) -> str | None:
    """El id del botón a "tocar" si la conversación está en el menú inicial y ese botón existe; si no, None
    (conversación en curso, en cola o con asesor, o la opción todavía no está activada)."""
    opcion = INTENCIONES.get(intencion or "")
    if not opcion:
        return None
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT b.opciones FROM conversaciones c JOIN bot_menus b ON b.codigo = c.nodo_actual
                   WHERE c.id = %s AND c.estado = 'bot' AND c.nodo_actual = ANY(%s) AND b.activo""",
                (conversacion_id, list(_NODOS_MENU_INTENCION)))
            fila = cur.fetchone()
            if fila and any(isinstance(o, dict) and o.get("id") == opcion for o in (fila[0] or [])):
                try:
                    cur.execute("SAVEPOINT sp_hito")
                    cur.execute("""INSERT INTO conversacion_hitos (conversacion_id, hito, nodo) VALUES (%s, 'intencion', %s)
                                   ON CONFLICT (conversacion_id, hito) DO NOTHING""", (conversacion_id, intencion))
                    cur.execute("RELEASE SAVEPOINT sp_hito")
                except Exception:
                    cur.execute("ROLLBACK TO SAVEPOINT sp_hito")
                conn.commit()
                return opcion
        conn.rollback()
        return None
    finally:
        release_connection(conn)


TEXTO_UNION_CLIENTE = "✅ Te reconocimos: seguimos en tu conversación anterior."
_TEXTO_UNION_NUEVA = "Continuó en su conversación anterior #{id} (abrió el chat desde otro navegador o enlace)."
_TEXTO_UNION_ANTERIOR = ("ℹ️ El cliente volvió a entrar desde otro navegador o enlace "
                         "y continúa en esta misma conversación.")


def _unir_a_conversacion_abierta(conversacion_nueva: int, celular) -> dict | None:
    """Evita conversaciones duplicadas de una misma persona. Si el celular (recién verificado con el código,
    o ya reconocido en este navegador) tiene OTRA conversación abierta en cola o con un asesor, creada desde
    otra llave de navegador, se cierra la nueva y se devuelve la llave de la abierta para que el widget
    continúe ahí. Pasa sobre todo al tocar dos veces el enlace del SMS de invitación: muchas apps de mensajes
    lo abren en un navegador interno con almacenamiento propio, y cada vez llega sin la llave anterior.
    Solo une si la nueva sigue con el bot o en cola (nunca si ya la tomó un asesor).
    Devuelve {"conversacion_id", "sesion_token"} o None."""
    digitos = re.sub(r"\D", "", str(celular or ""))[-9:]
    if len(digitos) != 9 or not conversacion_nueva:
        return None
    ahora = datetime.now(LIMA_TZ)
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT c.id, u.sesion_token
                   FROM conversaciones c JOIN usuarios_webchat u ON u.id = c.usuario_id
                   WHERE c.estado IN ('en_cola', 'asignada') AND c.id <> %s
                     AND c.usuario_id <> (SELECT usuario_id FROM conversaciones WHERE id = %s)
                     AND c.iniciado_en > %s
                     AND right(regexp_replace(COALESCE(NULLIF(u.telefono, ''), c.variables_sesion->>'CELULAR', ''),
                                              '[^0-9]', '', 'g'), 9) = %s
                   ORDER BY (c.estado = 'asignada') DESC, c.iniciado_en DESC
                   LIMIT 1""",
                (conversacion_nueva, conversacion_nueva, ahora - timedelta(hours=24), digitos),
            )
            fila = cur.fetchone()
            if not fila or not fila[1]:
                conn.rollback()
                return None
            anterior_id, token_anterior = fila
            cur.execute(
                """UPDATE conversaciones SET estado = 'cerrada', cerrado_en = %s, cerrado_por = 'sistema', nodo_actual = NULL
                   WHERE id = %s AND estado IN ('bot', 'en_cola') AND asesor_id IS NULL
                   RETURNING id""",
                (ahora, conversacion_nueva),
            )
            if cur.fetchone() is None:
                conn.rollback()
                return None
            cur.execute(
                """INSERT INTO mensajes (conversacion_id, emisor_tipo, tipo_contenido, contenido, enviado_en)
                   VALUES (%s, 'bot', 'texto', %s, %s), (%s, 'sistema', 'texto', %s, %s)""",
                (conversacion_nueva, _TEXTO_UNION_NUEVA.format(id=anterior_id), ahora,
                 anterior_id, _TEXTO_UNION_ANTERIOR, ahora),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        logger.warning("No se pudo unir la conversación %s a una abierta", conversacion_nueva, exc_info=True)
        return None
    finally:
        release_connection(conn)
    logger.info("Conversación %s unida a la abierta %s (mismo celular ***%s, otra llave de navegador)",
                conversacion_nueva, anterior_id, digitos[-3:])
    return {"conversacion_id": anterior_id, "sesion_token": token_anterior}


async def _avisar_union(websocket: WebSocket, union: dict):
    """El widget guarda la llave de la conversación abierta y se reconecta con ella (vuelve el historial)."""
    await websocket.send_json({"type": "cambiar_sesion", "payload": {
        "sesion_token": union["sesion_token"], "aviso": TEXTO_UNION_CLIENTE}})


# ---- Validar el celular sin código (lo aprueba un supervisor) ----------------------------------------
# Para clientes a los que no les llega el SMS ni pueden usar WhatsApp y llaman al call center: el supervisor
# abre la conversación ("Ayudar en el bot" / escuchar), confirma por teléfono que la persona es la titular de
# ese celular y aprueba. El bot avanza exactamente como si hubiera escrito el código (mismo camino que la
# validación por WhatsApp) y queda registrado quién lo aprobó.
_NODO_PIDE_CODIGO = "webchat_valida_pide_codigo"


def _validacion_pendiente(conversacion_id) -> dict | None:
    """{"celular": "..."} si la conversación está esperando el código SMS; si no, None."""
    try:
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT estado, nodo_actual, variables_sesion FROM conversaciones WHERE id = %s",
                            (int(conversacion_id),))
                fila = cur.fetchone()
            conn.rollback()
        finally:
            release_connection(conn)
    except Exception:
        return None
    if not fila or fila[0] != "bot" or fila[1] != _NODO_PIDE_CODIGO:
        return None
    return {"celular": str((fila[2] or {}).get("CELULAR") or "")}


async def _validar_celular_manual(conversacion_id, supervisor_id: int) -> dict:
    try:
        conversacion_id = int(conversacion_id)
    except (TypeError, ValueError):
        return {"ok": False, "motivo": "Conversación no válida."}
    pendiente = await asyncio.to_thread(_validacion_pendiente, conversacion_id)
    if not pendiente:
        return {"ok": False, "motivo": "Esta conversación ya no está esperando el código de validación."}
    # Conectado aquí o en otra instancia (entonces se le habla por el bus, ver _WidgetPorManager).
    ws_cliente = manager.widget_connections.get(conversacion_id) or (
        _WidgetPorManager(conversacion_id) if manager.widget_conectado(conversacion_id) else None)
    if ws_cliente is None:
        return {"ok": False, "motivo": "El cliente no tiene el chat abierto en este momento. Pídele que lo abra "
                                       "(sin cerrar la página) y vuelve a intentarlo."}
    nodo_actual, variables = await asyncio.to_thread(_obtener_nodo_y_variables, conversacion_id)
    if nodo_actual != _NODO_PIDE_CODIGO:
        return {"ok": False, "motivo": "Esta conversación ya no está esperando el código de validación."}
    codigo = _generar_codigo_otp()
    variables["ENVIO_SMS"] = {"status": 200, "response": {"enviado": True, "codigo": codigo}}
    variables["OTP_METODO"] = "supervisor"
    variables["OTP_VALIDADO_POR"] = supervisor_id
    await asyncio.to_thread(_guardar_variables_sesion, conversacion_id, variables)
    desde_mensaje_id = await asyncio.to_thread(_ultimo_mensaje_id, conversacion_id)
    eventos = await asyncio.to_thread(recibir_entrada_usuario, conversacion_id, texto=codigo)
    if _celular_verificado_en(eventos) is None:
        return {"ok": False, "motivo": "No se pudo validar. Revisa la conversación e inténtalo de nuevo."}
    nombre = _nombre_display(supervisor_id) or "un supervisor"
    texto = "✅ Validamos tu celular con ayuda de nuestro equipo. ¡Gracias por tu paciencia! Continuemos."

    def _registrar():
        # El "código" que el bot guardó como mensaje del cliente se reemplaza por el aviso (el cliente nunca lo
        # escribió) y queda constancia de quién aprobó la validación.
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """UPDATE mensajes SET emisor_tipo = 'bot', contenido = %s, metadata = %s
                       WHERE id = (SELECT MIN(id) FROM mensajes WHERE conversacion_id = %s AND id > %s
                                     AND emisor_tipo = 'usuario' AND contenido = %s)""",
                    (texto, json.dumps({"validacion_manual": True, "validado_por": supervisor_id,
                                        "validado_por_nombre": nombre}),
                     conversacion_id, desde_mensaje_id, codigo))
            conn.commit()
        except Exception:
            conn.rollback()
            logger.warning("No se pudo registrar la validación manual de la conversación %s", conversacion_id,
                           exc_info=True)
        finally:
            release_connection(conn)

    await asyncio.to_thread(_registrar)
    logger.info("Celular %s validado manualmente por el supervisor %s (conversación %s)",
                pendiente["celular"], supervisor_id, conversacion_id)
    try:
        await ws_cliente.send_json({"type": "mensaje_bot", "payload": {"texto": texto}})
        await ws_cliente.send_json({"type": "verificacion_whatsapp_completada", "payload": {}})
        union = await asyncio.to_thread(_unir_a_conversacion_abierta, conversacion_id, _celular_verificado_en(eventos))
        if union:
            await _avisar_union(ws_cliente, union)
        else:
            await _procesar_eventos_bot(conversacion_id, ws_cliente, eventos)
    except Exception:
        logger.warning("La validación manual se guardó, pero no se pudo avisar al widget (conversación %s)",
                       conversacion_id, exc_info=True)
    await _notificar_escuchas_mensajes_nuevos(conversacion_id, desde_mensaje_id)
    return {"ok": True, "celular": pendiente["celular"]}


async def _continuar_sin_verificar(conversacion_id: int, websocket) -> bool:
    """"No me llega el código": el cliente sigue con el menú como si hubiera validado, pero sin verificar su celular
    (bot_engine: OTP_METODO = "sin_verificar" -> hito metodo_sin_verificar, sin verificado_en). Mismo mecanismo que
    la validación de un supervisor: se le pasa al bot un código vigente en nombre del cliente."""
    nodo_actual, variables = await asyncio.to_thread(_obtener_nodo_y_variables, conversacion_id)
    if nodo_actual != _NODO_PIDE_CODIGO:
        return False
    codigo = _generar_codigo_otp()
    variables["ENVIO_SMS"] = {"status": 200, "response": {"enviado": True, "codigo": codigo}}
    variables["OTP_METODO"] = "sin_verificar"
    await asyncio.to_thread(_guardar_variables_sesion, conversacion_id, variables)
    desde_mensaje_id = await asyncio.to_thread(_ultimo_mensaje_id, conversacion_id)
    eventos = await asyncio.to_thread(recibir_entrada_usuario, conversacion_id, texto=codigo)
    nodo_despues, _ = await asyncio.to_thread(_obtener_nodo_y_variables, conversacion_id)
    if nodo_despues == _NODO_PIDE_CODIGO:
        logger.warning("Conversación %s: no se pudo continuar sin verificar", conversacion_id)
        return False
    texto = ("👍 Continuemos sin el código. Como no pudimos validar tu celular, si necesitas información de tu "
             "póliza un asesor podría pedirte algunos datos para confirmar tu identidad.")

    def _registrar():
        # El "código" que se le pasó al bot no lo escribió el cliente: se reemplaza por el aviso (el asesor lo ve
        # en el historial y sabe que el celular NO está verificado).
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """UPDATE mensajes SET emisor_tipo = 'bot', contenido = %s, metadata = %s
                       WHERE id = (SELECT MIN(id) FROM mensajes WHERE conversacion_id = %s AND id > %s
                                     AND emisor_tipo = 'usuario' AND contenido = %s)""",
                    ("⚠️ Celular SIN verificar (no le llegó el código). " + texto,
                     json.dumps({"sin_verificar": True}), conversacion_id, desde_mensaje_id, codigo))
            conn.commit()
        except Exception:  # noqa: BLE001
            conn.rollback()
            logger.warning("No se pudo registrar el ingreso sin verificar de %s", conversacion_id, exc_info=True)
        finally:
            release_connection(conn)

    await asyncio.to_thread(_registrar)
    logger.info("Conversación %s sigue SIN verificar el celular (no le llegó el código)", conversacion_id)
    try:
        await websocket.send_json({"type": "mensaje_bot", "payload": {"texto": texto}})
        await websocket.send_json({"type": "otp_sin_verificar", "payload": {}})
        await _procesar_eventos_bot(conversacion_id, websocket, eventos)
    except Exception:  # noqa: BLE001
        logger.warning("Se continuó sin verificar, pero no se pudo avisar al widget (%s)", conversacion_id, exc_info=True)
    await _notificar_escuchas_mensajes_nuevos(conversacion_id, desde_mensaje_id)
    return True


async def _arrancar_linea_preferente(conv_id: int, sesion_token: str, websocket: WebSocket,
                                     forzar_pedir_datos: bool = False):
    """Arranque de una conversación nueva en la PWA de la Línea Preferente. Con el celular ya validado en este
    navegador se va directo a buscarlo en la lista de aprobados; si no, saludo + validación normal del celular
    (código SMS) y, al validar, bot_engine lo lleva a esa misma búsqueda (variable LINEA_PREFERENTE)."""
    await asyncio.to_thread(_registrar_origen, conv_id, "linea_preferente")
    datos = None if forzar_pedir_datos else await asyncio.to_thread(_obtener_datos_usuario, sesion_token)
    variables = {linea_preferente.VARIABLE_CANAL: "si"}
    if datos and datos.get("telefono") and datos.get("verificado"):
        union = await asyncio.to_thread(_unir_a_conversacion_abierta, conv_id, datos["telefono"])
        if union:
            await _avisar_union(websocket, union)
            return
        variables["CELULAR"] = datos["telefono"]
        nodo = linea_preferente.NODO_VERIFICADO
    else:
        nodo = linea_preferente.NODO_INICIO
    eventos = await asyncio.to_thread(iniciar_conversacion, conv_id, nodo_inicial=nodo, variables_iniciales=variables)
    await _procesar_eventos_bot(conv_id, websocket, eventos)


def _celular_verificado_en(eventos) -> str | None:
    for e in eventos or []:
        if e.get("type") == "_celular_verificado":
            return (e.get("payload") or {}).get("celular") or ""
    return None


@app.websocket("/ws/widget")
async def ws_widget(websocket: WebSocket, sesion_token: str | None = None, canal: str | None = None):
    """
    El widget se conecta a wss://.../ws/widget?sesion_token=<uuid o vacío>.
    Si no manda sesion_token (primera visita), se genera uno nuevo y se le
    devuelve en el evento 'sesion_iniciada' para que el widget lo guarde.
    Si ya tiene una conversación sin cerrar, la reanuda (no crea una nueva) —
    esto es lo que permite que la reconexión automática funcione bien.
    """
    nuevo_token = sesion_token or str(uuid.uuid4())
    # Línea Preferente: el widget de la PWA /preferente se conecta con ?canal=preferente (ver linea_preferente.py).
    es_preferente = (canal or "").strip().lower() == "preferente"
    conversacion_id, estado_actual, es_nueva = await _crear_o_reanudar_async(nuevo_token)
    await manager.connect_widget(conversacion_id, websocket)

    host_widget = [None]   # dominio de la página (llega en "registrar_origen"), para el SMS del código

    async def arrancar(conv_id: int, es_nueva_flag: bool, estado: str, forzar_pedir_datos: bool = False):
        if es_nueva_flag and host_widget[0]:
            # Conversación nueva en la misma conexión (reiniciar, "nueva conversación"): que conserve el dominio.
            await asyncio.to_thread(_fijar_dominio_otp, conv_id, host_widget[0])
        if es_nueva_flag and es_preferente:
            await _arrancar_linea_preferente(conv_id, nuevo_token, websocket, forzar_pedir_datos)
            return
        if es_nueva_flag:
            datos = None if forzar_pedir_datos else await asyncio.to_thread(_obtener_datos_usuario, nuevo_token)
            if datos and datos.get("telefono") and datos.get("verificado"):
                union = await asyncio.to_thread(_unir_a_conversacion_abierta, conv_id, datos["telefono"])
                if union:
                    await _avisar_union(websocket, union)
                    return
            nodo_visitante = await asyncio.to_thread(_nodo_inicio_visitante)
            if datos and datos.get("telefono") and datos.get("verificado"):
                # Celular ya verificado en este navegador (no vence): no se
                # vuelve a pedir ni a mandar SMS. También se recuerda el DNI.
                variables_iniciales = {"CELULAR": datos["telefono"]}
                if datos.get("dni"):
                    variables_iniciales["DNI"] = datos["dni"]
                    variables_iniciales["DOI"] = datos["dni"]
                if datos.get("ruc"):
                    variables_iniciales["RUC_RECORDADO"] = datos["ruc"]
                if datos.get("nombre"):
                    variables_iniciales["NOMBRE_USUARIO"] = datos["nombre"]
                    nodo_ini = "webchat_menu_principal"
                else:
                    # Falta solo el nombre: sigue desde ahí, sin repetir celular/SMS.
                    nodo_ini = ("webchat_bienvenida" if nodo_visitante == "webchat_bienvenida"
                                else "webchat_pide_nombre")
                eventos = await asyncio.to_thread(iniciar_conversacion, conv_id, nodo_inicial=nodo_ini,
                                                  variables_iniciales=variables_iniciales)
            else:
                eventos = await asyncio.to_thread(iniciar_conversacion, conv_id, nodo_inicial=nodo_visitante)
            await _procesar_eventos_bot(conv_id, websocket, eventos)
            if datos and datos.get("telefono") and datos.get("verificado"):
                await _ofrecer_retomar(conv_id, websocket)
        else:
            # Reanudando: manda el historial para reconstruir la pantalla,
            # y el estado actual (en cola / asignado) si corresponde.
            historial = await asyncio.to_thread(_obtener_historial, conv_id)
            await websocket.send_json({"type": "historial", "payload": {"mensajes": historial}})
            if estado == "asignada":
                nombre = await asyncio.to_thread(_nombre_asesor_de_conversacion, conv_id)
                if nombre:
                    await websocket.send_json({"type": "asignado", "payload": {"asesor_nombre": nombre}})
                    await _enviar_espera(conv_id, websocket)   # si la asesora aún no le escribe
            elif estado == "en_cola":
                await websocket.send_json({"type": "en_cola", "payload": {}})
                await _enviar_espera(conv_id, websocket)
            elif estado == "bot":
                # Si se había quedado esperando el código SMS, los botones de
                # "Reenviar código"/WhatsApp no forman parte del historial:
                # se vuelven a mandar para que no desaparezcan al reconectar.
                nodo_actual, variables = await asyncio.to_thread(_obtener_nodo_y_variables, conv_id)
                if nodo_actual == "webchat_valida_pide_codigo":
                    await websocket.send_json({"type": "otp_acciones",
                                               "payload": api_handlers.acciones_otp(variables)})

    try:
        await websocket.send_json({
            "type": "sesion_iniciada",
            "payload": {"sesion_token": nuevo_token, "conversacion_id": conversacion_id,
                        "reconocido": await asyncio.to_thread(_nombre_reconocido, nuevo_token)},
        })
        try:
            try:
                modo_directo, datos_directo = await _decidir_enlace_directo(conversacion_id, estado_actual, es_nueva, websocket)
            except Exception:
                logger.exception("Error evaluando el enlace directo de la conversación %s", conversacion_id)
                modo_directo, datos_directo = None, None
            if modo_directo == "directo" and es_nueva:
                pass  # no arranca el bot: la deriva _derivar_enlace_directo
            else:
                await arrancar(conversacion_id, es_nueva, estado_actual)
            if modo_directo == "directo":
                await _derivar_enlace_directo(conversacion_id, datos_directo, es_nueva, websocket)
        except Exception:
            logger.exception("Error en el arranque inicial de la conversación %s", conversacion_id)
            await websocket.send_json({
                "type": "mensaje_bot",
                "payload": {"texto": "⚠️ Ocurrió un error inesperado."},
            })
            await websocket.send_json({"type": "conversacion_cerrada", "payload": {"motivo": "error"}})

        try:
            await _entregar_archivos_pendientes(conversacion_id, websocket)
        except Exception:
            logger.exception("Error entregando archivos pendientes de la conversación %s", conversacion_id)

        # Encuesta de una atención anterior que quedó sin responder (cerró el chat antes, o recargó la página).
        # Solo si ahora está con el bot: no se interrumpe una conversación en cola o con un asesor.
        if estado_actual == "bot":
            # Primero el aviso de seguimiento ("ya corregimos lo que nos contaste", ver seguimiento.py).
            try:
                for texto in await asyncio.to_thread(seguimiento.entregar_pendientes, conversacion_id, None, nuevo_token):
                    await websocket.send_json({"type": "mensaje_bot", "payload": {"texto": texto}})
            except Exception:
                logger.warning("No se pudo entregar el aviso de seguimiento", exc_info=True)
            try:
                pendiente = await asyncio.to_thread(encuesta.pendiente_para_token, nuevo_token)
                if pendiente:
                    await websocket.send_json({"type": "encuesta_satisfaccion", "payload": pendiente})
            except Exception:
                logger.warning("No se pudo revisar la encuesta pendiente", exc_info=True)

        while True:
            data = await websocket.receive_json()
            tipo = data.get("type")
            payload = data.get("payload", {}) or {}

            # Envío fiable: el widget guarda lo que escribe sin red y lo reenvía al volver, con un
            # identificador (cid). Si ya lo habíamos procesado, solo se confirma (no se duplica).
            cid_actual = None
            if tipo in _TIPOS_FIABLES and payload.get("cid"):
                cid_actual = str(payload.get("cid"))[:64]
                if not await _registrar_cid(nuevo_token, cid_actual):
                    await websocket.send_json({"type": "mensaje_recibido_servidor",
                                               "payload": {"cid": cid_actual, "dup": True}})
                    continue

            try:
                async with _candado_widget(("conv", conversacion_id)):
                    if tipo == "iniciar_nueva_conversacion":
                        # La anterior ya está cerrada (o no existía) — crea/reanuda y arranca de nuevo
                        # sobre la MISMA conexión, sin pedir de nuevo celular/nombre si ya se conocen.
                        manager.disconnect_widget(conversacion_id)
                        conversacion_id, estado_actual, es_nueva = await _crear_o_reanudar_async(nuevo_token)
                        manager.reasignar_widget(conversacion_id, websocket)
                        if es_nueva:
                            await asyncio.to_thread(_registrar_origen, conversacion_id, "nueva_conversacion")
                        await websocket.send_json({
                            "type": "sesion_iniciada",
                            "payload": {"sesion_token": nuevo_token, "conversacion_id": conversacion_id,
                            "reconocido": await asyncio.to_thread(_nombre_reconocido, nuevo_token)},
                        })
                        await arrancar(conversacion_id, es_nueva, estado_actual)
                        # Si dejó sin responder la encuesta de la atención que acaba de terminar, se le vuelve a ofrecer.
                        if estado_actual == "bot":
                            try:
                                pendiente = await asyncio.to_thread(encuesta.pendiente_para_token, nuevo_token)
                                if pendiente:
                                    await websocket.send_json({"type": "encuesta_satisfaccion", "payload": pendiente})
                            except Exception:
                                logger.warning("No se pudo revisar la encuesta pendiente", exc_info=True)
                        continue

                    if tipo == "visibilidad":
                        manager.marcar_visible(conversacion_id, bool(payload.get("visible")))
                        continue

                    if tipo == "retomar_conversacion":
                        await _retomar_conversacion(conversacion_id, payload.get("anterior_id"), websocket)
                        continue

                    if tipo == "ping":
                        continue  # latido del widget: mantiene viva la conexión, no hace nada más

                    if tipo == "generar_traspaso":
                        # para="pc": enlace para seguir en la computadora (p. ej. enviárselo por WhatsApp Web y subir
                        # desde ahí el Excel). Dura 30 minutos en vez de 5, porque se abre en otro equipo.
                        para_pc = payload.get("para") == "pc"
                        resultado = await asyncio.to_thread(_crear_traspaso, nuevo_token, payload.get("url"),
                                                            TRASPASO_PC_VIGENCIA_SEG if para_pc else None)
                        if resultado.get("ok"):
                            if para_pc:
                                resultado = {**resultado, "para": "pc"}
                            await websocket.send_json({"type": "traspaso_listo", "payload": resultado})
                        else:
                            await websocket.send_json({"type": "traspaso_error",
                                                       "payload": {"motivo": resultado.get("motivo")}})
                        continue

                    if tipo == "buscar_historial":
                        resultado = await asyncio.to_thread(_buscar_en_historial, nuevo_token, conversacion_id,
                                                            payload.get("q"))
                        await websocket.send_json({"type": "resultado_busqueda", "payload": resultado})
                        continue

                    if tipo == "elegir_ante_ausencia":
                        # Respuesta al aviso "tu asesor no está": esperarle o que lo atienda otro de la campaña
                        resultado = await asignacion.elegir_ante_ausencia(
                            conversacion_id, str(payload.get("accion") or ""), manager)
                        if resultado.get("texto"):
                            await websocket.send_json({"type": "mensaje_bot", "payload": {"texto": resultado["texto"]}})
                        continue

                    if tipo == "aviso_turno":
                        await asyncio.to_thread(espera_cola.pedir_aviso, conversacion_id, bool(payload.get("pedir", True)))
                        await _enviar_espera(conversacion_id, websocket)
                        continue

                    if tipo == "listar_archivos":
                        resultado = await asyncio.to_thread(_archivos_del_historial, nuevo_token, conversacion_id)
                        await websocket.send_json({"type": "archivos_historial", "payload": resultado})
                        continue

                    if tipo == "contexto_mensaje":
                        resultado = await asyncio.to_thread(_contexto_de_mensaje, nuevo_token, conversacion_id,
                                                            payload.get("id"))
                        await websocket.send_json({"type": "contexto_mensaje", "payload": resultado})
                        continue

                    if tipo == "cargar_historial_previo":
                        resultado = await asyncio.to_thread(
                            _historial_previo, nuevo_token, conversacion_id, payload.get("antes_de"))
                        await websocket.send_json({"type": "historial_previo", "payload": resultado})
                        continue

                    if tipo == "registrar_origen":
                        await asyncio.to_thread(
                            _registrar_origen, conversacion_id, payload.get("origen"), payload.get("pagina"))
                        if payload.get("host"):
                            host_widget[0] = payload.get("host")
                            await asyncio.to_thread(_fijar_dominio_otp, conversacion_id, host_widget[0])
                        continue

                    if tipo == "iniciar_intencion":
                        intencion = str(payload.get("intent") or "")[:40]
                        opcion = await asyncio.to_thread(_opcion_para_intencion, conversacion_id, intencion)
                        if opcion:
                            # Primero el "eco" (el widget muestra la opción como si la hubiera tocado), luego el bot.
                            await websocket.send_json({"type": "intencion_aplicada", "payload": {"intent": intencion}})
                            eventos = await asyncio.to_thread(recibir_entrada_usuario, conversacion_id, opcion_id=opcion)
                            await _procesar_eventos_bot(conversacion_id, websocket, eventos)
                        else:
                            await websocket.send_json({"type": "intencion_ignorada", "payload": {"intent": intencion}})
                        continue

                    if tipo == "generar_plantilla_sctr":
                        # Botón "📥 Generar mi plantilla Excel" de la guía para adjuntar (SCTR): el mismo Excel del flujo
                        # (generar_excel_sctr), aunque la conversación ya esté esperando al asesor.
                        if conversacion_id:
                            await _enviar_plantilla_sctr(conversacion_id, websocket)
                        continue

                    if tipo == "archivo_rechazado":
                        # El widget no pudo enviar un archivo (muy pesado, tipo no permitido o dañado). Se le explica al
                        # cliente y queda en la conversación, para que el asesor sepa qué pasó y no le pida "adjúntalo".
                        if conversacion_id:
                            await _avisar_archivo_rechazado(conversacion_id, payload)
                        continue

                    if tipo == "responder_encuesta":
                        # Solo el mismo visitante puede responder su encuesta (se valida con su sesion_token).
                        r = await asyncio.to_thread(encuesta.guardar_respuesta, payload.get("encuesta_id"),
                                                    nuevo_token, payload.get("respuestas") or {})
                        await websocket.send_json({"type": "encuesta_resultado",
                                                   "payload": {**r, "encuesta_id": payload.get("encuesta_id")}})
                        if r.get("ok"):
                            _tarea_de_fondo(_despues_de_encuesta(int(payload.get("encuesta_id"))))
                        continue

                    if tipo == "omitir_encuesta":
                        await asyncio.to_thread(encuesta.omitir, payload.get("encuesta_id"), nuevo_token)
                        continue

                    if tipo == "actualizacion_datos_evento":
                        if conversacion_id:
                            usuario_id = await asyncio.to_thread(_usuario_de_conversacion, conversacion_id)
                            await asyncio.to_thread(promo_datos.registrar, usuario_id, conversacion_id,
                                                    str(payload.get("lugar") or ""), str(payload.get("evento") or ""))
                        continue

                    if tipo == "reiniciar_datos":
                        # Con un asesor atendiendo (o en cola) NO se borran los datos: la ficha quedaría vacía y la
                        # conversación seguiría abierta sin nombre/celular (caso conv. #35285). Se le explica al
                        # cliente y se le redibuja la pantalla (un widget antiguo la limpia antes de pedir el borrado).
                        fila_estado = await asyncio.to_thread(_obtener_estado_conversacion, conversacion_id) \
                            if conversacion_id else None
                        if fila_estado and fila_estado[0] in ("en_cola", "asignada"):
                            logger.info("reiniciar_datos ignorado: conversacion %s en estado %s",
                                        conversacion_id, fila_estado[0])
                            await arrancar(conversacion_id, False, fila_estado[0])
                            await websocket.send_json({"type": "mensaje_bot", "payload": {
                                "texto": "ℹ️ No puedes cambiar tus datos mientras un asesor te atiende. "
                                         "Podrás hacerlo cuando termine la conversación."}})
                            continue
                        await asyncio.to_thread(_limpiar_datos_usuario, nuevo_token)
                        manager.disconnect_widget(conversacion_id)
                        conversacion_id, estado_actual, es_nueva = await _crear_o_reanudar_async(nuevo_token)
                        manager.reasignar_widget(conversacion_id, websocket)
                        await websocket.send_json({
                            "type": "sesion_iniciada",
                            "payload": {"sesion_token": nuevo_token, "conversacion_id": conversacion_id,
                            "reconocido": await asyncio.to_thread(_nombre_reconocido, nuevo_token)},
                        })
                        await arrancar(conversacion_id, es_nueva, estado_actual, forzar_pedir_datos=True)
                        continue

                    estado, asesor_id = await asyncio.to_thread(_obtener_estado_conversacion, conversacion_id)

                    if estado == "bot" and tipo == "reenviar_otp":
                        resultado = await asyncio.to_thread(_reenviar_codigo_otp, conversacion_id)
                        if resultado["ok"]:
                            texto = "📲 Te reenviamos un código nuevo por SMS. El anterior también sigue valiendo."
                            if resultado["otp_puede_ayuda"]:
                                texto += (" Si sigue sin llegarte, verifica con WhatsApp o toca "
                                          "«🙋 No me llega el código, continuar».")
                            payload_r = {k: v for k, v in resultado.items() if k.startswith("otp_")}
                            await websocket.send_json({"type": "mensaje_bot", "payload": {"texto": texto, **payload_r}})
                        else:
                            motivo = resultado.get("motivo")
                            texto = ("⚠️ No pudimos reenviar el código en este momento. Inténtalo de nuevo en unos segundos."
                                      if motivo == "error_envio" else
                                      "⚠️ Ocurrió un error. Escribe 'menu' para reiniciar.")
                            await websocket.send_json({"type": "mensaje_bot", "payload": {"texto": texto}})
                        continue

                    if estado == "bot" and tipo == "modificar_celular":
                        # Disponible desde el primer intento de código (no hace
                        # falta haber fallado ni haber reenviado) -- si la
                        # persona se dio cuenta de que escribió mal su celular,
                        # la manda de vuelta a webchat_pide_celular borrando todo
                        # lo que ya se había guardado del intento anterior
                        # (CELULAR, ENVIO_SMS, OTP_REENVIOS, etc.), igual que un
                        # inicio de conversación nuevo.
                        nodo_actual, _ = await asyncio.to_thread(_obtener_nodo_y_variables, conversacion_id)
                        if nodo_actual == "webchat_valida_pide_codigo":
                            eventos = await asyncio.to_thread(iniciar_conversacion, conversacion_id,
                                                              nodo_inicial="webchat_pide_celular")
                            await _procesar_eventos_bot(conversacion_id, websocket, eventos)
                        else:
                            await websocket.send_json({"type": "mensaje_bot", "payload": {
                                "texto": "⚠️ Ocurrió un error. Escribe 'menu' para reiniciar."}})
                        continue

                    if estado == "bot" and tipo == "iniciar_verificacion_whatsapp":
                        nodo_actual, variables = await asyncio.to_thread(_obtener_nodo_y_variables, conversacion_id)
                        celular = (variables.get("CELULAR") or "").strip()
                        if nodo_actual != "webchat_valida_pide_codigo" or not celular:
                            await websocket.send_json({"type": "verificacion_whatsapp_error",
                                                       "payload": {"motivo": "fuera_de_flujo"}})
                            continue
                        res = await asyncio.to_thread(verificacion_whatsapp.iniciar, conversacion_id, celular)
                        if not res.get("ok"):
                            await websocket.send_json({"type": "verificacion_whatsapp_error",
                                                       "payload": {"motivo": res.get("motivo")}})
                            continue
                        texto_wa = f"VERIFICAR-{res['codigo']}"
                        numero = await asyncio.to_thread(_numero_whatsapp_verificacion)
                        enlace_wa = f"https://wa.me/{numero}?text={texto_wa}"
                        qr_wa = None
                        if payload.get("con_qr"):  # en computador la persona necesita escanearlo con su teléfono
                            try:
                                import segno
                                qr_wa = segno.make(enlace_wa, error="m").svg_data_uri(
                                    scale=6, border=2, dark="#0A2540")
                            except Exception:
                                logger.exception("No se pudo generar el QR de WhatsApp")
                        await websocket.send_json({"type": "verificacion_whatsapp_lista", "payload": {
                            "codigo": res["codigo"], "texto": texto_wa, "numero": numero,
                            "enlace": enlace_wa, "qr": qr_wa, "expira_seg": res["expira_seg"]}})
                        continue

                    if estado == "bot" and tipo == "consultar_verificacion_whatsapp":
                        codigo_wa = "".join(c for c in str(payload.get("codigo") or "") if c.isdigit())[:6]
                        est = await asyncio.to_thread(verificacion_whatsapp.estado, conversacion_id, codigo_wa)
                        if est == "verificado":
                            await _aplicar_verificacion_whatsapp(conversacion_id, websocket, codigo_wa)
                        elif est in ("vencido", "desconocido"):
                            await websocket.send_json({"type": "verificacion_whatsapp_error",
                                                       "payload": {"motivo": "vencido"}})
                        continue

                    if estado == "bot" and tipo == "pedir_validacion_manual":
                        # "🙋 No me llega el código" (tras 2 reenvíos): desde nov-2026 sigue SIN validar el celular
                        # ("acto de fe"), en vez de esperar a que un supervisor lo valide (nadie lo veía a tiempo).
                        resultado = await asyncio.to_thread(_pedir_validacion_manual, conversacion_id)
                        if not resultado["ok"]:
                            texto = ("Primero reenvía el código: a veces el SMS tarda un poco."
                                     if resultado.get("motivo") == "muy_pronto" else
                                     "⚠️ Ocurrió un error. Escribe 'menu' para reiniciar.")
                            await websocket.send_json({"type": "mensaje_bot", "payload": {"texto": texto}})
                            continue
                        if not await _continuar_sin_verificar(conversacion_id, websocket):
                            await websocket.send_json({"type": "mensaje_bot", "payload": {
                                "texto": "⚠️ No pudimos continuar en este momento. Escribe el código si te llega "
                                         "o inténtalo de nuevo en unos segundos."}})
                        continue

                    # --- Agente de IA oculto: entrada (palabra clave + lista blanca) -----------------
                    en_ia = False
                    if tipo == "mensaje_usuario" and estado == "bot":
                        if _es_palabra_clave_ia(payload.get("texto"), "MAD_PALABRA_CLAVE"):
                            celular_mad = await asyncio.to_thread(_celular_tester_de_sesion, nuevo_token, "MAD_TESTERS")
                            if celular_mad:
                                eventos_mad = await asyncio.to_thread(
                                    entrar_a_nodo, conversacion_id, NODO_MAD, {"CELULAR": celular_mad})
                                if eventos_mad is not None:   # None = el nodo no existe: sigue como texto normal
                                    await websocket.send_json({"type": "mensaje_recibido_servidor", "payload": {"cid": cid_actual}})
                                    await _procesar_eventos_bot(conversacion_id, websocket, eventos_mad)
                                    continue
                        if _es_palabra_clave_ia(payload.get("texto")):
                            celular_tester = await asyncio.to_thread(_celular_tester_de_sesion, nuevo_token)
                            if celular_tester:
                                eventos_ia = await asyncio.to_thread(
                                    entrar_a_nodo, conversacion_id, NODO_IA, {"CELULAR": celular_tester})
                                if eventos_ia is not None:   # None = el nodo no existe: sigue como texto normal
                                    await websocket.send_json({"type": "mensaje_recibido_servidor", "payload": {"cid": cid_actual}})
                                    await _procesar_eventos_bot(conversacion_id, websocket, eventos_ia)
                                    continue
                        en_ia = await asyncio.to_thread(conversacion_en_ia, conversacion_id)
                    elif tipo == "click_opcion" and estado == "bot":
                        en_ia = await asyncio.to_thread(conversacion_en_ia, conversacion_id)
                        if en_ia and payload.get("opcion_codigo") == "ia_menu":
                            # Botón "Menú principal" del modo IA = escribir "menu"
                            tipo = "mensaje_usuario"
                            payload = {**payload, "texto": "menu"}

                    texto_comando = (payload.get("texto") or "").strip().lower()
                    if en_ia:
                        # Dentro del modo IA el agente le sugiere "Escribe *menu*": se aceptan los
                        # asteriscos y signos de puntuación alrededor. Fuera de IA no cambia nada.
                        texto_comando = texto_comando.strip(" *_.,;:!¡¿?\"'")

                    if (tipo == "mensaje_usuario" and estado in ("cerrada", "bot")
                            and texto_comando in ("hola", "inicio", "menu", "menú")):
                        # Mismo mecanismo que el botón "Iniciar nueva conversación" —
                        # esta es la palabra clave que en WhatsApp manejaba Chattigo.
                        # Funciona en cualquier punto del bot (no solo cerrada), pero
                        # NO interrumpe una conversación ya en cola o con un asesor real.
                        if estado == "cerrada":
                            manager.disconnect_widget(conversacion_id)
                            conversacion_id, estado_actual, es_nueva = await _crear_o_reanudar_async(nuevo_token)
                            manager.reasignar_widget(conversacion_id, websocket)
                            await websocket.send_json({
                                "type": "sesion_iniciada",
                                "payload": {"sesion_token": nuevo_token, "conversacion_id": conversacion_id,
                            "reconocido": await asyncio.to_thread(_nombre_reconocido, nuevo_token)},
                            })
                            await arrancar(conversacion_id, es_nueva, estado_actual)
                        else:
                            # Sigue en 'bot' (en cualquier punto del árbol) — reinicia
                            # la MISMA conversación desde el principio, sin crear una
                            # fila nueva (_crear_o_reanudar_conversacion la encontraría
                            # como "abierta" y solo la reanudaría tal cual estaba).
                            await arrancar(conversacion_id, True, estado)
                        continue

                    if tipo == "marcar_leido":
                        await asyncio.to_thread(_marcar_leidos_por_usuario, conversacion_id)
                        if asesor_id:
                            await manager.enviar_a_asesor(asesor_id, {
                                "type": "mensajes_leidos", "payload": {"conversacion_id": conversacion_id},
                            })
                        # Supervisores que están viendo la conversación: el cliente leyó (✓✓).
                        await manager.notificar_escuchas(conversacion_id, {
                            "type": "mensajes_leidos",
                            "payload": {"conversacion_id": conversacion_id, "lector": "usuario"},
                        })
                        continue

                    if estado == "bot":
                        # Todavía navegando el árbol de bot_menus
                        # Si alguien (asesor/supervisor) está "ayudando en el bot" a
                        # esta conversación, hay que reenviarle lo que pase en este
                        # turno (lo que escribe el cliente y lo que responde el bot).
                        # Se marca el último mensaje ANTES de procesar para saber
                        # cuáles son nuevos después.
                        desde_mensaje_id = (await asyncio.to_thread(_ultimo_mensaje_id, conversacion_id)
                                            if _hay_escuchas(conversacion_id) else None)
                        ya_confirmado = False
                        if en_ia and (tipo == "mensaje_usuario"
                                      or (tipo == "click_opcion"
                                          and str(payload.get("opcion_codigo") or "").startswith(("ia_q:", "carta_q:")))):
                            # Turno con el agente de IA: tarda 5-15 s (hasta 45). Se confirma la recepción,
                            # se muestra "escribiendo…" y la llamada corre en un hilo aparte para no
                            # congelar el servidor (el resto de clientes y asesores siguen normales).
                            await websocket.send_json({"type": "mensaje_recibido_servidor", "payload": {"cid": cid_actual}})
                            await websocket.send_json({"type": "escribiendo", "payload": {}})
                            ya_confirmado = True
                            eventos = await asyncio.to_thread(
                                recibir_entrada_usuario, conversacion_id, texto=payload.get("texto"),
                                opcion_id=payload.get("opcion_codigo") if tipo == "click_opcion" else None)
                        # El motor del bot consulta la base y servicios externos (SOFI, SMS, procesar receta):
                        # siempre en un hilo aparte para no congelar al resto de clientes y asesores.
                        elif tipo == "mensaje_usuario":
                            eventos = await asyncio.to_thread(recibir_entrada_usuario, conversacion_id,
                                                              texto=payload.get("texto"))
                        elif tipo == "click_opcion":
                            eventos = await asyncio.to_thread(recibir_entrada_usuario, conversacion_id,
                                                              opcion_id=payload.get("opcion_codigo"))
                        elif tipo == "ubicacion_compartida":
                            # Solo se pasan los 3 campos esperados (lat, lng, precisión), nada más del navegador.
                            eventos = await asyncio.to_thread(recibir_entrada_usuario, conversacion_id, ubicacion={
                                "lat": payload.get("lat"), "lng": payload.get("lng"), "precision": payload.get("precision"),
                                "origen": "mapa" if payload.get("origen") == "mapa" else None})
                        elif tipo == "ubicacion_error":
                            eventos = await asyncio.to_thread(recibir_entrada_usuario, conversacion_id,
                                                              ubicacion_error=str(payload.get("motivo") or "")[:40])
                        elif tipo == "archivo_subido":
                            eventos = await asyncio.to_thread(recibir_entrada_usuario, conversacion_id,
                                                              archivo_url=payload.get("url"), archivo_ruta=payload.get("ruta"))
                        elif tipo == "formulario_completado":
                            eventos = await asyncio.to_thread(recibir_entrada_usuario, conversacion_id,
                                                              valores=payload.get("valores"))
                        else:
                            eventos = []
                        celular_verificado = _celular_verificado_en(eventos)
                        if celular_verificado is not None:
                            union = await asyncio.to_thread(_unir_a_conversacion_abierta, conversacion_id, celular_verificado)
                            if union:
                                if not ya_confirmado:
                                    await websocket.send_json({"type": "mensaje_recibido_servidor", "payload": {"cid": cid_actual}})
                                await _avisar_union(websocket, union)
                                continue
                        if (not ya_confirmado
                                and tipo in ("mensaje_usuario", "click_opcion", "archivo_subido", "formulario_completado",
                                     "ubicacion_compartida", "ubicacion_error")):
                            await websocket.send_json({"type": "mensaje_recibido_servidor", "payload": {"cid": cid_actual}})
                        await _procesar_eventos_bot(conversacion_id, websocket, eventos)
                        if desde_mensaje_id is not None:
                            await _notificar_escuchas_mensajes_nuevos(conversacion_id, desde_mensaje_id)

                    elif tipo == "mensaje_usuario":
                        # Ya derivado (en_cola o asignada): el mensaje va directo al asesor, no al bot
                        texto = payload.get("texto")
                        respondido_a_id = payload.get("respondido_a_id")
                        mensaje_id = await asyncio.to_thread(_guardar_mensaje_usuario, conversacion_id, texto, respondido_a_id)
                        respondido_a = await asyncio.to_thread(_obtener_preview_mensaje, respondido_a_id)
                        if asesor_id:
                            # Si la conversación estaba pausada (bandeja "Pausados" del
                            # asesor), el cliente acaba de escribir — se reactiva sola
                            # y vuelve a la bandeja principal antes de entregarle el
                            # mensaje, para que le llegue ya en su lugar normal.
                            if await asyncio.to_thread(_limpiar_pausa, conversacion_id):
                                await manager.enviar_a_asesor(asesor_id, {
                                    "type": "conversacion_reactivada",
                                    "payload": {"conversacion_id": conversacion_id},
                                })
                            await manager.enviar_a_asesor(asesor_id, {
                                "type": "mensaje_usuario",
                                "payload": {"conversacion_id": conversacion_id, "texto": texto,
                                            "mensaje_id": mensaje_id, "respondido_a": respondido_a},
                            })
                        # "Recibido" real (✓✓ gris) solo cuando de verdad llegó a un asesor
                        # conectado — si sigue en cola, se queda en un solo ✓. En los dos
                        # casos se manda igual el mensaje_id, para que el widget pueda
                        # después editar/eliminar/responder este mismo mensaje.
                        await websocket.send_json({
                            "type": "mensaje_recibido_servidor",
                            "payload": {"mensaje_id": mensaje_id, "recibido": bool(asesor_id), "cid": cid_actual},
                        })
                        await manager.notificar_escuchas(conversacion_id, {
                            "type": "mensaje_conversacion",
                            "payload": {"conversacion_id": conversacion_id, "emisor_tipo": "usuario", "texto": texto,
                                        "mensaje_id": mensaje_id, "respondido_a": respondido_a},
                        })
                        await _avisar_si_asesor_ausente(conversacion_id, estado, asesor_id, websocket)

                    elif tipo == "archivo_subido":
                        # Igual que mensaje_usuario pero para un archivo: al asesor le llega
                        # como link clicable (se abre en pestaña aparte), no como texto plano.
                        # Se guarda la RUTA cruda (no la URL firmada, que expira en 1 hora y
                        # quedaría inútil para siempre) — el asesor/supervisor piden una
                        # firmada nueva al vuelo vía GET /archivo-receta cuando la abren.
                        ruta = payload.get("ruta")
                        respondido_a_id = payload.get("respondido_a_id")
                        mensaje_id = await asyncio.to_thread(_guardar_mensaje_usuario_archivo, conversacion_id, ruta, respondido_a_id)
                        # SCTR: queda como archivo de la empresa (RUC + celular validado) para la próxima renovación.
                        await asyncio.to_thread(archivos_cliente.registrar_desde_cliente, conversacion_id, ruta,
                                                payload.get("nombre"))
                        respondido_a = await asyncio.to_thread(_obtener_preview_mensaje, respondido_a_id)
                        if asesor_id:
                            if await asyncio.to_thread(_limpiar_pausa, conversacion_id):
                                await manager.enviar_a_asesor(asesor_id, {
                                    "type": "conversacion_reactivada",
                                    "payload": {"conversacion_id": conversacion_id},
                                })
                            await manager.enviar_a_asesor(asesor_id, {
                                "type": "archivo_usuario",
                                "payload": {"conversacion_id": conversacion_id, "ruta": ruta,
                                            "mensaje_id": mensaje_id, "respondido_a": respondido_a},
                            })
                        await websocket.send_json({
                            "type": "mensaje_recibido_servidor",
                            "payload": {"mensaje_id": mensaje_id, "recibido": bool(asesor_id), "cid": cid_actual},
                        })
                        await manager.notificar_escuchas(conversacion_id, {
                            "type": "mensaje_conversacion",
                            "payload": {"conversacion_id": conversacion_id, "emisor_tipo": "usuario",
                                        "texto": "📎 Archivo enviado", "ruta": ruta,
                                        "mensaje_id": mensaje_id, "respondido_a": respondido_a},
                        })
                        await _avisar_si_asesor_ausente(conversacion_id, estado, asesor_id, websocket)
                        # Si sigue en_cola (sin asesor_id todavía), el mensaje queda guardado
                        # en el historial y el asesor lo verá al asignarse — no se pierde,
                        # pero no hay entrega en vivo hasta que haya asignación.

                    elif tipo == "editar_mensaje":
                        resultado = await asyncio.to_thread(_editar_mensaje, payload.get("mensaje_id"), conversacion_id,
                                                            "usuario", None, payload.get("texto"))
                        if resultado:
                            await _difundir_mensaje_modificado("mensaje_editado", conversacion_id, resultado)

                    elif tipo == "eliminar_mensaje":
                        resultado = await asyncio.to_thread(_eliminar_mensaje, payload.get("mensaje_id"), conversacion_id,
                                                            "usuario", None, "Paciente")
                        if resultado:
                            await _difundir_mensaje_modificado("mensaje_eliminado", conversacion_id, resultado)

                    elif tipo == "reaccionar_mensaje":
                        resultado = await asyncio.to_thread(_reaccionar_mensaje, payload.get("mensaje_id"), conversacion_id,
                                                            "usuario", payload.get("emoji"))
                        if resultado:
                            await _difundir_mensaje_modificado("mensaje_reaccion", conversacion_id, resultado)

            except WebSocketDisconnect:
                raise
            except Exception:
                # Que un error puntual no deje al usuario con la pantalla en blanco
                # para siempre — se avisa y se le devuelven botones para reintentar.
                logger.exception("Error procesando mensaje del widget (tipo=%s, conversacion_id=%s)",
                                  tipo, conversacion_id)
                # Si el cliente ya cerró la conexión, no hay a quién avisar: no se intenta enviar.
                try:
                    await websocket.send_json({
                        "type": "mensaje_bot",
                        "payload": {"texto": "⚠️ Ocurrió un error inesperado."},
                    })
                    await websocket.send_json({"type": "conversacion_cerrada", "payload": {"motivo": "error"}})
                except Exception:  # noqa: BLE001
                    logger.info("Widget ya desconectado; no se pudo avisar del error (conversacion_id=%s)",
                                conversacion_id)

    except WebSocketDisconnect:
        manager.disconnect_widget(conversacion_id, websocket)


def _marcar_conectado(asesor_id: int) -> int | None:
    """Abre la sesión del asesor (marcada con esta instancia) y devuelve su id."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            # Si quedó una sesión abierta de antes (la instancia se reinició en
            # un deploy sin avisar, o el socket viejo todavía no se enteró de
            # que se cayó), se cierra primero: así no se cuenta doble el tiempo
            # conectado ni queda una sesión "fantasma" abierta.
            cur.execute(
                """UPDATE asesor_sesiones SET desconectado_en = %s
                   WHERE asesor_id = %s AND desconectado_en IS NULL""",
                (datetime.now(LIMA_TZ), asesor_id),
            )
            try:
                cur.execute("SAVEPOINT sp_sesion")
                cur.execute(
                    "INSERT INTO asesor_sesiones (asesor_id, conectado_en, instancia) VALUES (%s, %s, %s) RETURNING id",
                    (asesor_id, datetime.now(LIMA_TZ), monitoreo.INSTANCIA),
                )
                sesion_id = cur.fetchone()[0]
            except Exception:  # noqa: BLE001  (aún sin la columna "instancia": migracion_dos_instancias.sql)
                cur.execute("ROLLBACK TO SAVEPOINT sp_sesion")
                cur.execute(
                    "INSERT INTO asesor_sesiones (asesor_id, conectado_en) VALUES (%s, %s) RETURNING id",
                    (asesor_id, datetime.now(LIMA_TZ)),
                )
                sesion_id = cur.fetchone()[0]
        conn.commit()
        return sesion_id
    finally:
        release_connection(conn)


def _marcar_desconectado(asesor_id: int, sesion_id: int | None = None):
    """Con sesion_id cierra solo ESA sesión: si el asesor ya se reconectó (quizá en otra instancia), su sesión
    nueva y su pausa no se tocan."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            if sesion_id is not None:
                cur.execute("UPDATE asesor_sesiones SET desconectado_en = %s WHERE id = %s AND desconectado_en IS NULL",
                            (datetime.now(LIMA_TZ), sesion_id))
                cur.execute("SELECT 1 FROM asesor_sesiones WHERE asesor_id = %s AND desconectado_en IS NULL",
                            (asesor_id,))
                if cur.fetchone() is not None:
                    conn.commit()
                    return
            cur.execute(
                """UPDATE asesor_sesiones SET desconectado_en = %s
                   WHERE asesor_id = %s AND desconectado_en IS NULL""",
                (datetime.now(LIMA_TZ), asesor_id),
            )
            # Si se desconecta estando en pausa, cierra también la pausa abierta
            # (para no dejar tiempo de pausa corriendo indefinidamente).
            cur.execute(
                """UPDATE asesor_pausas SET fin = %s
                   WHERE asesor_id = %s AND fin IS NULL""",
                (datetime.now(LIMA_TZ), asesor_id),
            )
            cur.execute("UPDATE asesores SET en_pausa = FALSE WHERE id = %s", (asesor_id,))
        conn.commit()
    finally:
        release_connection(conn)


MOTIVOS_PAUSA = {"reunion", "bano", "almuerzo", "otro"}


def _cambiar_pausa_asesor(asesor_id: int, pausado: bool, motivo=None, detalle=None):
    """Pausa/reanuda al asesor. Al pausar se guarda el motivo (reunion, bano,
    almuerzo, otro + un detalle opcional para "otro"). Si no viene motivo (el
    asesor se reconectó estando en pausa) se reutiliza el de la pausa que se
    cerró hace pocos minutos por la caída de conexión."""
    motivo = motivo if motivo in MOTIVOS_PAUSA else None
    detalle = " ".join(str(detalle or "").split())[:80] or None
    if motivo != "otro":
        detalle = None
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE asesores SET en_pausa = %s WHERE id = %s", (pausado, asesor_id))
            if pausado:
                # Idempotente: si ya hay una pausa abierta (p. ej. el socket
                # viejo no alcanzó a cerrarla) no se abre una segunda.
                # Los SAVEPOINT hacen que, si todavía no se corrió la migración
                # de las columnas del motivo, la pausa igual se registre (sin motivo).
                try:
                    cur.execute("SAVEPOINT sp_motivo")
                    if motivo is None:
                        cur.execute(
                            """SELECT motivo, motivo_detalle FROM asesor_pausas
                               WHERE asesor_id = %s AND fin IS NOT NULL AND motivo IS NOT NULL
                                 AND fin >= %s
                               ORDER BY inicio DESC LIMIT 1""",
                            (asesor_id, datetime.now(LIMA_TZ) - timedelta(minutes=10)),
                        )
                        previo = cur.fetchone()
                        if previo:
                            motivo, detalle = previo
                    cur.execute(
                        """INSERT INTO asesor_pausas (asesor_id, inicio, motivo, motivo_detalle)
                           SELECT %s, %s, %s, %s
                           WHERE NOT EXISTS (
                               SELECT 1 FROM asesor_pausas WHERE asesor_id = %s AND fin IS NULL
                           )""",
                        (asesor_id, datetime.now(LIMA_TZ), motivo, detalle, asesor_id),
                    )
                except Exception as e:
                    logger.warning("Pausa sin motivo (¿falta migracion_motivo_pausa.sql?): %s", e)
                    cur.execute("ROLLBACK TO SAVEPOINT sp_motivo")
                    cur.execute(
                        """INSERT INTO asesor_pausas (asesor_id, inicio)
                           SELECT %s, %s
                           WHERE NOT EXISTS (
                               SELECT 1 FROM asesor_pausas WHERE asesor_id = %s AND fin IS NULL
                           )""",
                        (asesor_id, datetime.now(LIMA_TZ), asesor_id),
                    )
            else:
                cur.execute(
                    """UPDATE asesor_pausas SET fin = %s
                       WHERE asesor_id = %s AND fin IS NULL""",
                    (datetime.now(LIMA_TZ), asesor_id),
                )
        conn.commit()
    finally:
        release_connection(conn)


INACTIVIDAD_MINUTOS_DEFAULT = 5


def _obtener_inactividad_minutos() -> int:
    """Minutos de silencio antes de disparar el aviso automático — editable
    desde la consola de supervisor (guardado en configuracion_global junto
    con los demás mensajes automáticos). Si no se ha configurado nunca, o el
    valor guardado no es un número válido, usa el default de 5."""
    valor = supervisor.obtener_configuracion("inactividad_minutos")
    try:
        minutos = int(valor)
        return minutos if minutos > 0 else INACTIVIDAD_MINUTOS_DEFAULT
    except (TypeError, ValueError):
        return INACTIVIDAD_MINUTOS_DEFAULT


def _revisar_inactividad_sync():
    """Parte bloqueante (DB) de la revisión de inactividad. Se ejecuta SIEMPRE
    en un hilo aparte (asyncio.to_thread) — nunca directamente en el event
    loop — porque psycopg2 es síncrono y una conexión lenta a Cloud SQL no
    debe congelar el servidor (WebSockets, health checks, etc.).

    Se repite cada N minutos MIENTRAS siga el silencio (no una sola vez por
    tramo) — si la última interacción real fue a las 4:00pm y son las
    4:30pm con N=5, ya debió sonar 6 veces (4:05, 4:10, ..., 4:30). En
    cuanto haya un mensaje real nuevo de usuario/asesor, el conteo se
    reinicia solo (se compara contra ESE mensaje, no contra el último aviso
    enviado)."""
    texto = (
        supervisor.obtener_configuracion("mensaje_inactividad_5min")
        or MENSAJES_AUTOMATICOS["mensaje_inactividad_5min"]["default"]
    )
    limite = datetime.now(LIMA_TZ) - timedelta(minutes=_obtener_inactividad_minutos())
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT c.id, c.estado, cam.codigo
                FROM conversaciones c
                LEFT JOIN campanas cam ON cam.id = c.campana_id
                LEFT JOIN LATERAL (
                    SELECT MAX(enviado_en) AS ultimo FROM mensajes m
                    WHERE m.conversacion_id = c.id AND m.emisor_tipo IN ('usuario', 'asesor')
                ) um ON TRUE
                WHERE c.estado IN ('asignada', 'en_cola')
                  AND c.aviso_inactividad_activo = TRUE
                  -- Una conversación ya asignada cuyo asesor todavía no ha
                  -- respondido tiene su propio aviso (ver _revisar_espera_asesor_sync).
                  AND NOT (c.estado = 'asignada' AND c.asignado_en IS NOT NULL AND c.pausada_en IS NULL
                           AND NOT EXISTS (
                               SELECT 1 FROM mensajes m2
                               WHERE m2.conversacion_id = c.id AND m2.emisor_tipo IN ('asesor', 'supervisor')
                                 AND m2.enviado_en >= c.asignado_en))
                  AND COALESCE(um.ultimo, c.iniciado_en) <= %s
                  AND (c.aviso_inactividad_en IS NULL OR c.aviso_inactividad_en <= %s)
                """,
                (limite, limite),
            )
            # En cola con la campaña cerrada no se insiste (antes le llegaba el aviso toda la noche): se reanuda
            # sola cuando la campaña vuelve a abrir.
            abierta = {}
            conversacion_ids = []
            for conv_id, estado, codigo in cur.fetchall():
                if estado == "en_cola" and codigo:
                    if codigo not in abierta:
                        try:
                            r = (validar_horario_consultas({"campana_codigo": codigo}, {}) or {})
                            abierta[codigo] = not (r.get("status") == 200 and (r.get("response") or {}).get("outOfTime"))
                        except Exception:
                            abierta[codigo] = True
                    if not abierta[codigo]:
                        continue
                conversacion_ids.append(conv_id)
            for conversacion_id in conversacion_ids:
                cur.execute(
                    """INSERT INTO mensajes (conversacion_id, emisor_tipo, tipo_contenido, contenido, enviado_en)
                       VALUES (%s, 'bot', 'texto', %s, %s)""",
                    (conversacion_id, texto, datetime.now(LIMA_TZ)),
                )
                cur.execute(
                    "UPDATE conversaciones SET aviso_inactividad_en = %s WHERE id = %s",
                    (datetime.now(LIMA_TZ), conversacion_id),
                )
        conn.commit()
    finally:
        release_connection(conn)

    return texto, conversacion_ids


async def _revisar_inactividad():
    texto, conversacion_ids = await asyncio.to_thread(_revisar_inactividad_sync)
    for conversacion_id in conversacion_ids:
        await manager.enviar_a_widget(conversacion_id, {
            "type": "mensaje_bot", "payload": {"texto": texto},
        })
        await manager.notificar_escuchas(conversacion_id, {
            "type": "mensaje_conversacion",
            "payload": {"conversacion_id": conversacion_id, "emisor_tipo": "bot", "texto": texto},
        })


# Aviso "Gracias por tu paciencia..." — cuando una conversación YA está asignada
# a un asesor pero este todavía no ha respondido: se manda a los 30 segundos de
# la asignación y luego cada 5 minutos, hasta que el asesor (o un supervisor)
# escriba. Texto editable en el Editor ("mensaje_espera_asesor"); {{nombre_del_asesor}}
# se reemplaza por el nombre del asesor que tiene la conversación.
ESPERA_ASESOR_PRIMER_AVISO_SEG = 30
ESPERA_ASESOR_REPETIR_MIN = 5
ESPERA_ASESOR_MAX_HORAS = 3  # no se insiste con conversaciones abandonadas hace horas

_RE_NOMBRE_ASESOR = re.compile(r"\{\{\s*nombre_del_asesor\s*\}\}", re.IGNORECASE)


def _revisar_espera_asesor_sync():
    """Devuelve [(conversacion_id, texto)] de los avisos que toca mandar ahora
    (ya registrados en la base)."""
    plantilla = (
        supervisor.obtener_configuracion("mensaje_espera_asesor")
        or MENSAJES_AUTOMATICOS["mensaje_espera_asesor"]["default"]
    )
    ahora = datetime.now(LIMA_TZ)
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT c.id, a.nombre_display, a.id
                FROM conversaciones c
                JOIN asesores a ON a.id = c.asesor_id
                WHERE c.estado = 'asignada' AND c.asignado_en IS NOT NULL
                  AND c.pausada_en IS NULL
                  AND c.aviso_inactividad_activo = TRUE
                  AND c.asignado_en >= %(desde)s
                  AND NOT EXISTS (
                      SELECT 1 FROM mensajes m
                      WHERE m.conversacion_id = c.id AND m.emisor_tipo IN ('asesor', 'supervisor')
                        AND m.enviado_en >= c.asignado_en)
                  AND (
                      (COALESCE(c.aviso_espera_asesor_en, '-infinity') < c.asignado_en
                           AND c.asignado_en <= %(primer)s)
                      OR (c.aviso_espera_asesor_en >= c.asignado_en
                           AND c.aviso_espera_asesor_en <= %(repetir)s)
                  )
                """,
                {
                    "desde": ahora - timedelta(hours=ESPERA_ASESOR_MAX_HORAS),
                    "primer": ahora - timedelta(seconds=ESPERA_ASESOR_PRIMER_AVISO_SEG),
                    "repetir": ahora - timedelta(minutes=ESPERA_ASESOR_REPETIR_MIN),
                },
            )
            avisos = []
            for conversacion_id, nombre_asesor, asesor_id in cur.fetchall():
                texto = _RE_NOMBRE_ASESOR.sub(nombre_asesor or "tu asesor", plantilla)
                cur.execute(
                    """INSERT INTO mensajes (conversacion_id, emisor_tipo, tipo_contenido, contenido, enviado_en)
                       VALUES (%s, 'bot', 'texto', %s, %s)""",
                    (conversacion_id, texto, datetime.now(LIMA_TZ)),
                )
                cur.execute(
                    "UPDATE conversaciones SET aviso_espera_asesor_en = %s WHERE id = %s",
                    (datetime.now(LIMA_TZ), conversacion_id),
                )
                avisos.append((conversacion_id, texto, asesor_id))
        conn.commit()
        return avisos
    except Exception:
        conn.rollback()
        raise
    finally:
        release_connection(conn)


TEXTO_GUIA_ARCHIVOS = "📎 Te dejamos una guía para enviarnos tu archivo 👇"
_RE_PIDE_ARCHIVO = re.compile(r"\b(archivo|excel|planilla|adjunt|documento|pdf)")
CAMPANAS_GUIA_AUTOMATICA = ("venta_sctr",)


def _sin_tildes_min(t: str) -> str:
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFD", t) if unicodedata.category(c) != "Mn").lower()


async def _enviar_guia_archivos(conversacion_id: int, asesor_id: int | None):
    _, variables = await asyncio.to_thread(_obtener_nodo_y_variables, conversacion_id)
    cr = variables.get("CONSULTA_RUC") if isinstance(variables.get("CONSULTA_RUC"), dict) else {}
    await asyncio.to_thread(_guardar_mensaje_bot_texto, conversacion_id, TEXTO_GUIA_ARCHIVOS)
    await manager.enviar_a_widget(conversacion_id, {"type": "mensaje_bot", "payload": {
        "texto": TEXTO_GUIA_ARCHIVOS, "widget": "ayuda_archivos",
        "plantilla": bool((cr.get("response") or {}).get("codigo"))}})
    if asesor_id:
        await manager.enviar_a_asesor(asesor_id, {"type": "aviso_automatico_cliente",
                                                  "payload": {"conversacion_id": conversacion_id, "texto": TEXTO_GUIA_ARCHIVOS}})
    await manager.notificar_escuchas(conversacion_id, {
        "type": "mensaje_conversacion",
        "payload": {"conversacion_id": conversacion_id, "emisor_tipo": "bot", "texto": TEXTO_GUIA_ARCHIVOS}})


def _guia_ya_enviada_o_no_aplica(conversacion_id: int) -> bool:
    """True si no corresponde la guía automática: no es SCTR, ya se mostró, o el cliente ya envió archivos."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT cam.codigo,
                                  EXISTS (SELECT 1 FROM mensajes m WHERE m.conversacion_id = c.id
                                          AND ((m.emisor_tipo = 'bot' AND m.contenido = %s)
                                               OR (m.emisor_tipo = 'usuario' AND m.tipo_contenido = 'archivo')))
                           FROM conversaciones c LEFT JOIN campanas cam ON cam.id = c.campana_id WHERE c.id = %s""",
                        (TEXTO_GUIA_ARCHIVOS, conversacion_id))
            fila = cur.fetchone()
        conn.rollback()
    finally:
        release_connection(conn)
    return not fila or fila[0] not in CAMPANAS_GUIA_AUTOMATICA or bool(fila[1])


async def _guia_automatica_si_corresponde(conversacion_id, asesor_id: int):
    try:
        conversacion_id = int(conversacion_id)
        if await asyncio.to_thread(_guia_ya_enviada_o_no_aplica, conversacion_id):
            return
        await asyncio.sleep(1.5)   # que se lea primero el mensaje del asesor
        await _enviar_guia_archivos(conversacion_id, asesor_id)
    except Exception:
        logger.warning("No se pudo mostrar la guía automática (conversación %s)", conversacion_id, exc_info=True)


_ultima_plantilla: dict = {}


# ---------------------------------------------------------------------------
# Botón "📋 Plantilla" del asesor (SCTR): manda al cliente el enlace de Plantilla Express, para registrar a sus
# trabajadores desde el celular en vez de llenar un Excel. Es el mismo enlace que da el bot en "Generar plantilla
# Excel" (sofi-apis consulta_ruc2 -> response.link). Lo envía Sofi dentro de la conversación; el asesor no sale de ella.
# ---------------------------------------------------------------------------
def _ruc_y_celular_de_conversacion(conversacion_id: int) -> tuple:
    """(RUC sugerido, celular): el que usó en el bot (CONSULTA_RUC / RUC / ruc_empresa), el recordado o el de su ficha."""
    _, variables = _obtener_nodo_y_variables(conversacion_id)
    cr = variables.get("CONSULTA_RUC") if isinstance(variables.get("CONSULTA_RUC"), dict) else {}
    candidatos = [(cr.get("response") or {}).get("ruc"), variables.get("RUC"), variables.get("ruc_empresa"),
                  variables.get("ruc"), variables.get("RUC_RECORDADO")]
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT u.ruc, COALESCE(NULLIF(u.telefono, ''), c.variables_sesion->>'CELULAR')
                           FROM conversaciones c JOIN usuarios_webchat u ON u.id = c.usuario_id WHERE c.id = %s""",
                        (conversacion_id,))
            fila = cur.fetchone()
        conn.rollback()
    finally:
        release_connection(conn)
    if fila:
        candidatos.append(fila[0])
    ruc = next((str(r).strip() for r in candidatos if r and re.fullmatch(r"\d{11}", str(r).strip())), "")
    celular = "".join(ch for ch in str((fila or [None, None])[1] or variables.get("CELULAR") or "") if ch.isdigit())
    return ruc, celular


def _texto_plantilla_express(ruc: str, razon_social: str, link: str) -> str:
    empresa = f"🏢 *{razon_social}* (RUC {ruc})\n\n" if razon_social else f"🏢 RUC {ruc}\n\n"
    return ("📋 *Plantilla Express SCTR*\n" + empresa +
            "Registra a tus trabajadores *desde tu celular*, sin llenar un Excel 👇\n" + link + "\n\n"
            "También puedes compartir este enlace con quien tenga los datos. Cuando termines, avísanos por aquí ✅")


async def _enviar_plantilla_express(conversacion_id: int, asesor_id: int, ruc: str) -> dict:
    ruc = "".join(ch for ch in str(ruc or "") if ch.isdigit())
    if not re.fullmatch(r"\d{11}", ruc):
        return {"ok": False, "motivo": "El RUC debe tener 11 dígitos."}
    _, celular = await asyncio.to_thread(_ruc_y_celular_de_conversacion, conversacion_id)
    from api_handlers import consulta_ruc
    try:
        r = await asyncio.to_thread(consulta_ruc, {"ruc": ruc, "celular": celular}, {})
    except Exception:
        logger.exception("Plantilla Express: falló consulta_ruc (conversación %s)", conversacion_id)
        return {"ok": False, "motivo": "No se pudo generar la plantilla en este momento. Intenta de nuevo."}
    resp = (r or {}).get("response") or {}
    link = str(resp.get("link") or "").strip()
    if not link.startswith("http"):
        motivo = resp.get("mensaje") or resp.get("message") or resp.get("error") or "No se pudo generar la plantilla para ese RUC."
        logger.info("Plantilla Express sin enlace (conversación %s, RUC %s): %s", conversacion_id, ruc, str(r)[:200])
        return {"ok": False, "motivo": str(motivo)[:200]}
    texto = _texto_plantilla_express(ruc, str(resp.get("razon_social") or "").strip(), link)
    await asyncio.to_thread(_guardar_mensaje_bot_texto, conversacion_id, texto)
    await manager.enviar_a_widget(conversacion_id, {"type": "mensaje_bot", "payload": {"texto": texto}})
    await manager.enviar_a_asesor(asesor_id, {"type": "aviso_automatico_cliente",
                                              "payload": {"conversacion_id": conversacion_id,
                                                          "texto": f"Plantilla Express para el RUC {ruc}"}})
    await manager.notificar_escuchas(conversacion_id, {
        "type": "mensaje_conversacion",
        "payload": {"conversacion_id": conversacion_id, "emisor_tipo": "bot", "texto": texto}})
    logger.info("Plantilla Express enviada (conversación %s, RUC %s, asesor %s)", conversacion_id, ruc, asesor_id)
    return {"ok": True, "ruc": ruc}


async def _enviar_plantilla_sctr(conversacion_id: int, websocket: WebSocket):
    ahora = time.time()
    if ahora - _ultima_plantilla.get(conversacion_id, 0) < 20:
        return
    _ultima_plantilla[conversacion_id] = ahora
    _, variables = await asyncio.to_thread(_obtener_nodo_y_variables, conversacion_id)
    cr = variables.get("CONSULTA_RUC") if isinstance(variables.get("CONSULTA_RUC"), dict) else {}
    codigo = (cr.get("response") or {}).get("codigo")
    url = None
    if codigo:
        from api_handlers import generar_excel_sctr
        try:
            r = await asyncio.to_thread(generar_excel_sctr, {"codigo": codigo}, variables)
            url = ((r or {}).get("response") or {}).get("url_excel")
        except Exception:
            logger.warning("No se pudo generar la plantilla SCTR (conversación %s)", conversacion_id, exc_info=True)
    texto = (f"📥 Aquí tienes tu plantilla Excel de SCTR. Descárgala, complétala y envíanosla con 📎:\n{url}" if url else
             "⚠️ No pudimos generar tu plantilla en este momento. Tu asesor te la puede enviar.")
    await asyncio.to_thread(_guardar_mensaje_bot_texto, conversacion_id, texto)
    await websocket.send_json({"type": "mensaje_bot", "payload": {"texto": texto}})
    await manager.notificar_escuchas(conversacion_id, {
        "type": "mensaje_conversacion",
        "payload": {"conversacion_id": conversacion_id, "emisor_tipo": "bot", "texto": texto}})
    asesor_id = await asyncio.to_thread(_obtener_asesor_actual, conversacion_id)
    if asesor_id:
        await manager.enviar_a_asesor(asesor_id, {"type": "aviso_automatico_cliente",
                                                  "payload": {"conversacion_id": conversacion_id, "texto": texto}})


_ultimo_aviso_rechazo: dict = {}   # conversacion_id -> time.time() del último aviso (freno contra repeticiones)


def _texto_archivo_rechazado(payload: dict) -> str | None:
    motivo = payload.get("motivo")
    nombre = re.sub(r"[\x00-\x1f\x7f<>]", "", str(payload.get("nombre") or "")).strip()[:60] or "tu archivo"
    try:
        mb = max(0.0, float(payload.get("tamano") or 0)) / (1024 * 1024)
    except (TypeError, ValueError):
        mb = 0.0
    maximo = _MAX_SUBIDA_BYTES // (1024 * 1024)
    if motivo == "grande":
        peso = f" porque pesa {mb:.1f} MB".replace(".", ",") if mb else " porque pesa demasiado"
        return (f"⚠️ No pudimos recibir «{nombre}»{peso} y el máximo es {maximo} MB. "
                f"Puedes enviarnos una foto de tu receta 📷 o un PDF más liviano.")
    if motivo == "tipo":
        return f"⚠️ No pudimos recibir «{nombre}»: ese tipo de archivo no se puede enviar. Envíanos una foto (JPG o PNG) o un PDF."
    if motivo == "invalido":
        return (f"⚠️ No pudimos abrir «{nombre}»: parece dañado o no es el formato que indica. "
                f"Intenta enviarnos una foto de tu receta 📷 o guardar el PDF de nuevo.")
    return None


async def _avisar_archivo_rechazado(conversacion_id: int, payload: dict):
    texto = _texto_archivo_rechazado(payload or {})
    if not texto:
        return
    ahora = time.time()
    if ahora - _ultimo_aviso_rechazo.get(conversacion_id, 0) < 5:
        return
    _ultimo_aviso_rechazo[conversacion_id] = ahora
    if len(_ultimo_aviso_rechazo) > 5000:
        _ultimo_aviso_rechazo.clear()

    def guardar():
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute("""INSERT INTO mensajes (conversacion_id, emisor_tipo, tipo_contenido, contenido, enviado_en)
                               VALUES (%s, 'bot', 'texto', %s, %s)""", (conversacion_id, texto, datetime.now(LIMA_TZ)))
            conn.commit()
        except Exception:
            conn.rollback()
            logger.warning("No se pudo guardar el aviso de archivo rechazado (conversación %s)", conversacion_id, exc_info=True)
        finally:
            release_connection(conn)

    await asyncio.to_thread(guardar)
    logger.info("Archivo rechazado en la conversación %s: %s (%s bytes)", conversacion_id,
                (payload or {}).get("motivo"), (payload or {}).get("tamano"))
    await manager.enviar_a_widget(conversacion_id, {"type": "mensaje_bot", "payload": {"texto": texto}})
    asesor_id = await asyncio.to_thread(_obtener_asesor_actual, conversacion_id)
    if asesor_id:
        await manager.enviar_a_asesor(asesor_id, {
            "type": "aviso_automatico_cliente", "payload": {"conversacion_id": conversacion_id, "texto": texto},
        })
    await manager.notificar_escuchas(conversacion_id, {
        "type": "mensaje_conversacion",
        "payload": {"conversacion_id": conversacion_id, "emisor_tipo": "bot", "texto": texto},
    })


async def _revisar_espera_asesor():
    avisos = await asyncio.to_thread(_revisar_espera_asesor_sync)
    for conversacion_id, texto, asesor_id in avisos:
        await manager.enviar_a_widget(conversacion_id, {
            "type": "mensaje_bot", "payload": {"texto": texto},
        })
        # El asesor también ve que se le mandó este aviso al cliente.
        await manager.enviar_a_asesor(asesor_id, {
            "type": "aviso_automatico_cliente",
            "payload": {"conversacion_id": conversacion_id, "texto": texto},
        })
        await manager.notificar_escuchas(conversacion_id, {
            "type": "mensaje_conversacion",
            "payload": {"conversacion_id": conversacion_id, "emisor_tipo": "bot", "texto": texto},
        })


_push_intentado: dict = {}   # conversacion_id -> respuestas ya avisadas por push "a los 30 s" (aunque no llegara)


def _enviar_sms_respuesta(accion: dict) -> bool:
    """SMS "tu asesor te respondió" con el enlace que vuelve a SU conversación (mismo enlace que el SMS manual)."""
    widget_url = (supervisor.obtener_configuracion("widget_url") or "").strip()
    if not widget_url or not accion.get("telefono") or not accion.get("sesion_token"):
        return False
    link = _enlace_sms(f"wcs={accion['sesion_token']}", widget_url)
    plantilla = (supervisor.obtener_configuracion("mensaje_sms_respuesta_asesor")
                 or MENSAJES_AUTOMATICOS["mensaje_sms_respuesta_asesor"]["default"])
    asesor = (accion.get("asesor") or "").split()[0] if accion.get("asesor") else ""
    mensaje = plantilla.replace("{{ASESOR}}", asesor or "Tu asesor").replace("{{LINK}}", link)
    if "{{LINK}}" not in plantilla:
        mensaje = f"{mensaje} {link}"
    return bool(enviar_sms_danaconnect(accion["telefono"], mensaje, accion.get("tipo_sms") or "aviso_respuesta",
                                       accion.get("conversacion_id")))


# ---------------------------------------------------------------------------
# Espera en cola: posición, tiempo estimado y "Avísame cuando me toque" (ver espera_cola.py).
# ---------------------------------------------------------------------------
_espera_enviada: dict = {}   # conversacion_id -> último payload mandado al widget (solo se reenvía si cambia)


def _espera_activa() -> bool:
    """Tarjeta de espera (posición, tiempo estimado y "Avísame") en el widget. Retirada en nov-2026 porque la
    estimación no reflejaba la realidad; se reactiva con la configuración espera_cola_activa = si."""
    return (supervisor.obtener_configuracion("espera_cola_activa") or "no").strip().lower() in ("si", "sí")


def _umbral_aviso_cola() -> int:
    return _cfg_entero("cola_aviso_minutos", 1, 240, espera_cola.UMBRAL_DEFECTO)


async def _enviar_espera(conversacion_id: int, websocket=None):
    """Manda al widget su posición y espera estimada (al entrar a la cola, al reconectar y al pedir el aviso)."""
    try:
        lista = await asyncio.to_thread(espera_cola.estado_colas, _umbral_aviso_cola(), conversacion_id)
    except Exception:
        logger.warning("No se pudo estimar la espera de %s", conversacion_id, exc_info=True)
        return
    if not lista:
        return
    if not _espera_activa():
        # Retirada: no se muestra posición ni tiempo (y se limpia una tarjeta que haya quedado de antes).
        evento = {"type": "espera_cola", "payload": {}}
        if websocket is not None:
            try:
                await websocket.send_json(evento)
            except Exception:
                pass
        else:
            await manager.enviar_a_widget(conversacion_id, evento)
        await _invitar_actualizacion(conversacion_id, "espera", websocket)
        return
    payload = espera_cola.para_widget(lista[0])
    _espera_enviada[conversacion_id] = payload
    evento = {"type": "espera_cola", "payload": payload}
    if websocket is not None:
        try:
            await websocket.send_json(evento)
        except Exception:
            pass
    else:
        await manager.enviar_a_widget(conversacion_id, evento)
    await _invitar_actualizacion(conversacion_id, "espera", websocket)


# ---------------------------------------------------------------------------
# "Enviar a una opción del menú": el asesor (o el supervisor) devuelve al bot una conversación que no le
# corresponde, directo a la opción correcta. Las opciones las arma bot_engine.opciones_para_devolver.
# ---------------------------------------------------------------------------
class _WidgetPorManager:
    """Hace de "websocket" del widget para _procesar_eventos_bot cuando el disparo no viene del propio
    cliente (lo manda por manager.enviar_a_widget; si el cliente no está conectado, lo verá en el historial)."""

    def __init__(self, conversacion_id: int):
        self.conversacion_id = conversacion_id

    async def send_json(self, evento: dict):
        await manager.enviar_a_widget(self.conversacion_id, evento)


def _pasar_conversacion_al_bot(conversacion_id: int, codigo: str, label: str, asesor_id: int | None,
                               supervisor_id: int | None) -> dict:
    """Valida y deja la conversación en estado 'bot' (sin asesor ni campaña). Devuelve
    {"ok": True, "asesor_origen_id", "texto", "estado_previo"} o {"ok": False, "motivo"}."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT asesor_id, estado FROM conversaciones WHERE id = %s FOR UPDATE", (conversacion_id,))
            fila = cur.fetchone()
            if fila is None:
                conn.rollback()
                return {"ok": False, "motivo": "La conversación no existe."}
            asesor_origen_id, estado = fila
            permitidos = ("asignada",) if supervisor_id is None else ("asignada", "en_cola")
            if estado not in permitidos:
                conn.rollback()
                return {"ok": False, "motivo": "La conversación ya no está con un asesor ni en cola."
                        if supervisor_id is not None else "La conversación ya no está asignada a un asesor."}
            if supervisor_id is None and asesor_origen_id != asesor_id:
                conn.rollback()
                return {"ok": False, "motivo": "Esta conversación ya no está a tu cargo."}
            quien_id = asesor_id if supervisor_id is None else supervisor_id
            cur.execute("SELECT nombre_display FROM asesores WHERE id = %s", (quien_id,))
            r = cur.fetchone()
            quien = (r[0] if r else None) or ("Un supervisor" if supervisor_id is not None else "Tu asesor")
            cur.execute(
                """UPDATE conversaciones
                   SET estado = 'bot', asesor_id = NULL, campana_id = NULL, entrada_cola = NULL,
                       asignado_en = NULL, pausada_en = NULL, nodo_actual = NULL
                   WHERE id = %s""",
                (conversacion_id,))
            texto = f"↩️ {quien} te derivó a la opción «{label}»."
            cur.execute(
                """INSERT INTO mensajes (conversacion_id, emisor_tipo, tipo_contenido, contenido, enviado_en)
                   VALUES (%s, 'bot', 'texto', %s, %s)""",
                (conversacion_id, texto, datetime.now(LIMA_TZ)))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        release_connection(conn)
    return {"ok": True, "asesor_origen_id": asesor_origen_id, "texto": texto, "estado_previo": estado}


async def _devolver_a_opcion(conversacion_id: int, codigo: str, asesor_id: int | None = None,
                             supervisor_id: int | None = None) -> dict:
    try:
        conversacion_id = int(conversacion_id)
    except (TypeError, ValueError):
        return {"ok": False, "motivo": "Falta la conversación."}
    opciones = await asyncio.to_thread(bot_engine.opciones_para_devolver, conversacion_id)
    opcion = next((o for o in opciones if o["codigo"] == codigo), None)
    if opcion is None:
        return {"ok": False, "motivo": "Esa opción del menú ya no está disponible."}
    r = await asyncio.to_thread(_pasar_conversacion_al_bot, conversacion_id, codigo, opcion["label"],
                                asesor_id, supervisor_id)
    if not r.get("ok"):
        return r
    _espera_enviada.pop(conversacion_id, None)
    origen = r["asesor_origen_id"]
    logger.info("Conversación %s devuelta al bot (%s) por %s", conversacion_id, codigo,
                f"asesor {asesor_id}" if supervisor_id is None else f"supervisor {supervisor_id}")
    if origen:
        await manager.enviar_a_asesor(origen, {
            "type": "conversacion_removida",
            "payload": {"conversacion_id": conversacion_id, "motivo": "a_opcion", "nombre_destino": opcion["label"]},
        })
    await manager.enviar_a_widget(conversacion_id, {"type": "devuelto_al_bot", "payload": {"texto": r["texto"]}})
    await manager.notificar_escuchas(conversacion_id, {
        "type": "mensaje_conversacion",
        "payload": {"conversacion_id": conversacion_id, "emisor_tipo": "bot", "texto": r["texto"]},
    })
    try:
        eventos = await asyncio.to_thread(entrar_a_nodo, conversacion_id, codigo, opcion["variables"])
        if eventos:
            await _procesar_eventos_bot(conversacion_id, _WidgetPorManager(conversacion_id), eventos)
    except Exception:
        logger.exception("No se pudo arrancar la opción %s en la conversación %s", codigo, conversacion_id)
    if origen:
        await supervisor.notificar_cambio_asesor(origen, manager)
    if r["estado_previo"] == "en_cola":
        await supervisor.notificar_estado_global_a_todos(manager)   # salió de la cola
    return {"ok": True, "label": opcion["label"]}


# ---------------------------------------------------------------------------
# Invitación a actualizar celular y correo en la landing oficial (ver promo_datos.py).
# ---------------------------------------------------------------------------
def _usuario_de_conversacion(conversacion_id: int) -> int | None:
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT usuario_id FROM conversaciones WHERE id = %s", (conversacion_id,))
            f = cur.fetchone()
        conn.rollback()
        return f[0] if f else None
    finally:
        release_connection(conn)


async def _invitar_actualizacion(conversacion_id: int, lugar: str, websocket=None, espera_seg: float = 0):
    try:
        url = (supervisor.obtener_configuracion("actualizacion_datos_url") or "").strip()
        if url.lower() in ("no", "0", "-"):
            return
        url = url or promo_datos.URL_DEFECTO
        if espera_seg:
            await asyncio.sleep(espera_seg)
        usuario_id = await asyncio.to_thread(_usuario_de_conversacion, conversacion_id)
        dias = _cfg_entero("actualizacion_datos_dias", 7, 730, promo_datos.DIAS_SILENCIO_DEFECTO)
        datos = await asyncio.to_thread(promo_datos.decidir, usuario_id, conversacion_id, lugar, url, dias)
        if not datos:
            return
        evento = {"type": "actualizacion_datos", "payload": datos}
        if websocket is not None:
            await websocket.send_json(evento)
        else:
            await manager.enviar_a_widget(conversacion_id, evento)
    except Exception:
        logger.warning("No se pudo invitar a actualizar datos (%s, %s)", conversacion_id, lugar, exc_info=True)


def _avisar_turno(e: dict) -> str:
    """Push + SMS "ya casi es tu turno" con el enlace a su conversación. Devuelve los canales que salieron."""
    cid = e["conversacion_id"]
    canales = []
    if e.get("respondio"):
        # La asesora ya le escribió: el push de "te respondió" sale solo; aquí va el SMS de inmediato.
        ok = _enviar_sms_respuesta({"telefono": e.get("celular"), "sesion_token": e.get("sesion_token"),
                                    "asesor": e.get("asesor"), "conversacion_id": cid,
                                    "tipo_sms": "turno"}) if e.get("celular") else False
        avisos_cliente.registrar(cid, "sms", "turno_respondio", ok)
        resultado = "sms" if ok else "ninguno"
        espera_cola.marcar_enviado(cid, resultado)
        logger.info("Aviso (ya le respondieron) a la conversación %s: %s", cid, resultado)
        return resultado
    try:
        r = push.avisar_usuario(e.get("usuario_id"), "turno", cid, respetar_pausa=False) or {}
        if r.get("enviados"):
            canales.append("push")
            avisos_cliente.registrar(cid, "push", "turno")
    except push.PushNoConfigurado:
        pass
    except Exception:
        logger.warning("No se pudo mandar el push de turno a %s", cid, exc_info=True)
    if e.get("celular") and e.get("sesion_token"):
        plantilla = (supervisor.obtener_configuracion("mensaje_sms_turno")
                     or MENSAJES_AUTOMATICOS["mensaje_sms_turno"]["default"])
        link = _enlace_sms(f"wcs={e['sesion_token']}")
        mensaje = plantilla.replace("{{LINK}}", link) if "{{LINK}}" in plantilla else f"{plantilla} {link}"
        ok = bool(enviar_sms_danaconnect(e["celular"], mensaje, "turno", cid))
        avisos_cliente.registrar(cid, "sms", "turno", ok)
        if ok:
            canales.append("sms")
    resultado = ",".join(canales) or "ninguno"
    espera_cola.marcar_enviado(cid, resultado)
    logger.info("Aviso de turno a la conversación %s: %s", cid, resultado)
    return resultado


async def _revisar_colas():
    """Cada 30 s: actualiza la posición y espera estimada en el widget de quienes esperan (en cola o en la bandeja de
    su asesora sin primera respuesta; solo si cambió) y avisa a quienes pidieron "Avísame" cuando les queda 1
    persona antes (o de inmediato si la asesora ya les respondió). Antes, la red de seguridad de la asignación:
    si quedó alguna en cola con una asesora de su campaña libre, se le asigna (asignacion.reintentar_cola)."""
    try:
        await asignacion.reintentar_cola(manager)
    except Exception:  # noqa: BLE001
        logger.exception("Falló el reintento de asignación de la cola")
    if not _espera_activa():
        return   # tarjeta de espera retirada; la reasignación de arriba sí sigue corriendo
    lista = await asyncio.to_thread(espera_cola.estado_colas, _umbral_aviso_cola())
    vigentes = set()
    for e in lista:
        cid = e["conversacion_id"]
        vigentes.add(cid)
        if manager.widget_conectado(cid):
            payload = espera_cola.para_widget(e)
            if _espera_enviada.get(cid) != payload:
                _espera_enviada[cid] = payload
                await manager.enviar_a_widget(cid, {"type": "espera_cola", "payload": payload})
        if e["aviso_pedido"] and not e["aviso_enviado"] and e["personas_antes"] <= espera_cola.AVISAR_CON_PERSONAS_ANTES:
            if manager.cliente_mirando(cid):
                await asyncio.to_thread(espera_cola.marcar_enviado, cid, "en_pantalla")
            else:
                await asyncio.to_thread(_avisar_turno, e)
    for a in await asyncio.to_thread(espera_cola.respondidas_con_aviso_pendiente):
        if manager.cliente_mirando(a["conversacion_id"]):
            await asyncio.to_thread(espera_cola.marcar_enviado, a["conversacion_id"], "en_pantalla")
        else:
            await asyncio.to_thread(_avisar_turno, a)
    # Ya no espera (la asesora le respondió, se cerró, etc.): se quita la tarjeta del widget.
    for cid in [c for c in _espera_enviada if c not in vigentes]:
        _espera_enviada.pop(cid, None)
        if manager.widget_conectado(cid):
            await manager.enviar_a_widget(cid, {"type": "espera_cola", "payload": {}})


async def _revisar_avisos_no_leidos():
    """Push a los 30 s y SMS a los 3 min si el cliente no leyó la respuesta del asesor (ver avisos_cliente.py)."""
    acciones = await asyncio.to_thread(avisos_cliente.pendientes)
    acciones.sort(key=lambda x: x["canal"] != "push")   # primero los push: si llega uno, ese cliente no recibe SMS
    con_push = set()
    for a in acciones:
        cid = a["conversacion_id"]
        if manager.cliente_mirando(cid):
            continue   # lo está viendo ahora: se marcará como leído
        try:
            if a["canal"] == "push":
                if _push_intentado.get(cid) == a.get("sin_push_desde"):
                    continue   # ya se intentó para estas mismas respuestas (no tiene avisos activos)
                _push_intentado[cid] = a.get("sin_push_desde")
                if await asyncio.to_thread(_push_y_registrar, cid, "respuesta", {"asesor": a.get("asesor")}, "sin_leer_30s"):
                    con_push.add(cid)
            elif a["canal"] == "sms" and cid not in con_push:
                ok = await asyncio.to_thread(_enviar_sms_respuesta, a)
                await asyncio.to_thread(avisos_cliente.registrar, cid, "sms", "sin_leer_3min", ok)
                logger.info("Aviso por SMS al cliente de la conversación %s: %s", cid, "enviado" if ok else "falló")
        except Exception:
            logger.warning("No se pudo avisar al cliente de la conversación %s", cid, exc_info=True)
    if len(_push_intentado) > 5000:
        _push_intentado.clear()


# ---------------------------------------------------------------------------
# Alerta de primera respuesta: conversación asignada hace N minutos sin ningún mensaje del asesor (la bienvenida
# automática no cuenta). Aviso al asesor y a los supervisores de esa campaña. Una vez por asignación.
# ---------------------------------------------------------------------------
_primera_respuesta_alertadas: dict = {}   # conversacion_id -> asignado_en ya alertado


def _sin_primera_respuesta(minutos: int) -> list:
    ahora = datetime.now(LIMA_TZ)
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT c.id, c.asesor_id, COALESCE(a.nombre_display, ''), c.campana_id, c.asignado_en,
                          COALESCE(NULLIF(u.nombre, ''), c.variables_sesion->>'NOMBRE_USUARIO', '')
                   FROM conversaciones c
                   JOIN usuarios_webchat u ON u.id = c.usuario_id
                   LEFT JOIN asesores a ON a.id = c.asesor_id
                   WHERE c.estado = 'asignada' AND c.pausada_en IS NULL
                     AND c.asignado_en < %s AND c.asignado_en > %s
                     AND NOT EXISTS (SELECT 1 FROM mensajes m WHERE m.conversacion_id = c.id
                                       AND m.emisor_tipo IN ('asesor', 'supervisor') AND m.enviado_en >= c.asignado_en)
                   ORDER BY c.asignado_en""",
                (ahora - timedelta(minutes=minutos), ahora - timedelta(hours=2)))
            filas = cur.fetchall()
        conn.rollback()
    finally:
        release_connection(conn)
    return [{"conversacion_id": cid, "asesor_id": aid, "asesor": an, "campana_id": camp,
             "asignado_en": asig, "minutos": int((ahora - asig).total_seconds() // 60), "cliente": cli}
            for cid, aid, an, camp, asig, cli in filas]


async def _revisar_primera_respuesta():
    minutos = _cfg_entero("alerta_primera_respuesta_min", 0, 60, 3)
    if minutos <= 0:
        return
    nuevas = []
    for c in await asyncio.to_thread(_sin_primera_respuesta, minutos):
        if _primera_respuesta_alertadas.get(c["conversacion_id"]) == c["asignado_en"]:
            continue
        _primera_respuesta_alertadas[c["conversacion_id"]] = c["asignado_en"]
        nuevas.append(c)
        if c["asesor_id"]:
            await manager.enviar_a_asesor(c["asesor_id"], {"type": "alerta_primera_respuesta", "payload": {
                "conversacion_id": c["conversacion_id"], "cliente": c["cliente"], "minutos": c["minutos"]}})
    if nuevas:
        items = [{"conversacion_id": c["conversacion_id"], "asesor": c["asesor"], "cliente": c["cliente"],
                  "minutos": c["minutos"], "campana_id": c["campana_id"]} for c in nuevas]
        await manager.enviar_a_todos_supervisores({"type": "alerta_primera_respuesta", "payload": {"items": items}})
    if len(_primera_respuesta_alertadas) > 3000:
        _primera_respuesta_alertadas.clear()


# ---------------------------------------------------------------------------
# Línea Preferente: alerta a los supervisores de la campaña cuando una conversación sigue en cola o sin primera
# respuesta del asesor pasados N minutos. Se repite cada N minutos mientras siga sin atención.
# ---------------------------------------------------------------------------
_preferente_alertadas: dict = {}   # (conversacion_id, estado, desde) -> último múltiplo de N minutos ya alertado


async def _revisar_linea_preferente():
    minutos = _cfg_entero("alerta_linea_preferente_min", 0, 60, linea_preferente.ALERTA_MIN_DEFECTO)
    if minutos <= 0:
        return
    items = []
    for c in await asyncio.to_thread(linea_preferente.sin_atender, minutos):
        clave = (c["conversacion_id"], c["estado"], c["desde"])
        tramo = c["minutos"] // minutos
        if _preferente_alertadas.get(clave, 0) >= tramo:
            continue
        _preferente_alertadas[clave] = tramo
        items.append(c)
    if items:
        await manager.enviar_a_todos_supervisores({"type": "alerta_preferente", "payload": {"items": items}})
    if len(_preferente_alertadas) > 2000:
        _preferente_alertadas.clear()


def _cfg_entero(clave: str, minimo: int, maximo: int, defecto: int) -> int:
    try:
        v = int(str(supervisor.obtener_configuracion(clave) or "").strip())
    except (TypeError, ValueError):
        return defecto
    return max(minimo, min(maximo, v))


def _enviar_encuestas_sms():
    """SMS con la encuesta a quien no la vio en el chat (ver encuesta.pendientes_sms). Corre cada minuto."""
    if (supervisor.obtener_configuracion("encuesta_sms_activo") or "no").strip().lower() not in ("si", "sí"):
        return
    ahora = datetime.now(LIMA_TZ)
    if not (8 <= ahora.hour < 21):
        return
    plantilla = (supervisor.obtener_configuracion("mensaje_sms_encuesta")
                 or MENSAJES_AUTOMATICOS["mensaje_sms_encuesta"]["default"])
    widget_url = (supervisor.obtener_configuracion("widget_url") or "").strip() or "https://sanitasperu.com/"
    campanas = [c.strip() for c in (supervisor.obtener_configuracion("encuesta_sms_campanas") or "").split(",") if c.strip()]
    pendientes = encuesta.pendientes_sms(
        _cfg_entero("encuesta_sms_espera_minutos", 5, 240, 10), campanas or None,
        _cfg_entero("encuesta_sms_tope_diario", 0, 5000, 100), ahora)
    for p in pendientes:
        link = _enlace_sms(f"es={p['codigo']}", widget_url)
        mensaje = plantilla.replace("{{LINK}}", link) if "{{LINK}}" in plantilla else f"{plantilla} {link}"
        ok = bool(enviar_sms_danaconnect(p["telefono"], mensaje, "encuesta", p.get("conversacion_id")))
        encuesta.resultado_sms(p["encuesta_id"], ok)
        logger.info("Encuesta por SMS %s: %s", p["encuesta_id"], "enviada" if ok else "falló")


async def _loop_inactividad():
    # Deja que uvicorn termine de arrancar y pase el health check de Cloud Run
    # antes de tocar la base de datos por primera vez.
    await asyncio.sleep(20)
    vuelta = 0
    while True:
        # Con varias instancias, estas tareas las corre SOLO la líder (bus.py): si no, cada aviso, encuesta o
        # asignación saldría dos veces.
        if not bus.es_lider:
            vuelta += 1
            await asyncio.sleep(10)
            continue
        if vuelta % 3 == 2:   # cada 30 s: presencia y sesiones de asesor de instancias caídas
            try:
                for asesor_id in await asyncio.to_thread(bus.limpiar_instancias_muertas):
                    await supervisor.notificar_cambio_asesor(asesor_id, manager)
            except Exception:
                logger.exception("Error limpiando instancias caídas")
        # El aviso de espera del asesor se revisa cada 10 s (para que el primer
        # aviso salga cerca de los 30 s); la inactividad general, cada 30 s.
        try:
            await _revisar_espera_asesor()
        except Exception:
            logger.exception("Error revisando el aviso de espera del asesor")
        if vuelta % 3 == 0:
            try:
                await _revisar_inactividad()
            except Exception:
                logger.exception("Error revisando inactividad de conversaciones")
        if vuelta % 6 == 2:   # cada minuto: tareas de plan de salud atascadas o sin asignar
            try:
                for asesor_id in await asyncio.to_thread(planes.liberar_atascadas):
                    await _enviar_tareas(asesor_id)
                await _plan_asignar_y_avisar()
            except Exception:
                logger.exception("Error revisando las tareas de plan de salud")
        if vuelta % 6 == 5:   # cada minuto: encuestas por SMS a quien no vio la encuesta en el chat
            try:
                await asyncio.to_thread(_enviar_encuestas_sms)
            except Exception:
                logger.exception("Error enviando encuestas por SMS")
        if vuelta % 3 == 1:   # cada 30 s: posición y espera estimada de quienes están en cola; aviso de turno
            try:
                await _revisar_colas()
            except Exception:
                logger.exception("Error revisando la espera en cola")
        if vuelta % 3 == 0:   # cada 30 s: asignadas sin primera respuesta del asesor
            try:
                await _revisar_primera_respuesta()
            except Exception:
                logger.exception("Error revisando la primera respuesta de los asesores")
        if vuelta % 3 == 1:   # cada 30 s: Línea Preferente sin atender (alerta a sus supervisores)
            try:
                await _revisar_linea_preferente()
            except Exception:
                logger.exception("Error revisando la alerta de la Línea Preferente")
        if vuelta % 2 == 1:   # cada 20 s: respuestas del asesor que el cliente no ha leído
            try:
                await _revisar_avisos_no_leidos()
            except Exception:
                logger.exception("Error revisando avisos al cliente")
        vuelta += 1
        await asyncio.sleep(10)


# Hilos para asyncio.to_thread (base de datos, SMS, SOFI, agente de IA). Por defecto Python usa
# cpu_count + 4 = 5 hilos en Cloud Run (1 vCPU): unas pocas consultas al agente de IA (5-45 s cada una)
# bastaban para que todo lo demás que corre en hilos quedara en fila. Las conexiones a la base las sigue
# limitando el pool de db.py (un hilo que espera conexión no frena al servidor).
_HILOS_TRABAJO = 32


@app.on_event("startup")
async def _iniciar_watcher_inactividad():
    asyncio.get_running_loop().set_default_executor(
        ThreadPoolExecutor(max_workers=_HILOS_TRABAJO, thread_name_prefix="trabajo"))
    bus.iniciar(asyncio.get_running_loop(), monitoreo.INSTANCIA, manager.recibir_del_bus)
    asyncio.create_task(_loop_inactividad())
    _iniciar_vigia()
    # Cada arranque queda registrado: el primero de una revisión es un deploy; otro de la misma, un reinicio.
    _lanzar_tarea(asyncio.to_thread(monitoreo.registrar_evento, "arranque"))


# ---------------------------------------------------------------------------
# Vigía del servidor. El 30/10 (16:04 a 16:30) el servicio quedó congelado: 0 respuestas exitosas, CPU en 0 %
# y Cloud Run respondiendo "Rate exceeded." hasta que un deploy reinició la instancia. Este vigía:
#   1) deja en el log cada vez que el hilo principal (WebSockets y peticiones async) se demora más de
#      _VIGIA_AVISO_SEG, con el punto exacto del código donde estaba detenido (para encontrar al culpable);
#   2) avisa si los hilos de trabajo (base de datos, SMS, archivos estáticos) dejan de responder;
#   3) si el bloqueo dura más de _VIGIA_REINICIO_SEG (hilo principal) o _VIGIA_HILOS_REINICIO_SEG (hilos),
#      termina el proceso para que Cloud Run levante una instancia nueva en segundos (los widgets y las
#      consolas se reconectan solos), en vez de quedar colgado hasta que alguien lo note;
#   4) cada 5 minutos deja un resumen (demora máxima, conexiones de BD y WebSockets abiertos) y lo guarda en la
#      base (monitoreo.py) junto con la memoria, la CPU y las peticiones: es la vista «Rendimiento» del dashboard.
# Corre en un hilo propio (no en el event loop), así que funciona aunque el loop esté bloqueado.
# Busca en Cloud Logging: "Vigía".
# ---------------------------------------------------------------------------
_VIGIA_AVISO_SEG = 1.0
_VIGIA_REINICIO_SEG = 60.0          # mayor que statement_timeout (30 s): solo salta con un cuelgue real
_VIGIA_HILOS_AVISO_SEG = 10.0
_VIGIA_HILOS_REINICIO_SEG = 120.0
_VIGIA_RESUMEN_SEG = 300.0
_latido = {"loop": time.monotonic(), "hilos_pedido": None, "hilo_principal": None}


async def _latir_loop():
    while True:
        _latido["loop"] = time.monotonic()
        await asyncio.sleep(0.25)


def _nada():
    return None


async def _latir_hilos():
    """Comprueba que haya hilos libres: el de asyncio.to_thread (BD, SMS) y el de los endpoints def y los
    archivos estáticos (anyio)."""
    import anyio.to_thread
    while True:
        _latido["hilos_pedido"] = time.monotonic()
        try:
            await asyncio.to_thread(_nada)
            await anyio.to_thread.run_sync(_nada)
        except Exception:  # noqa: BLE001
            logger.exception("Vigía: no se pudo comprobar los hilos de trabajo")
        _latido["hilos_pedido"] = None
        await asyncio.sleep(5)


def _pila_del_hilo(ident, lineas: int = 14) -> str:
    import sys
    import traceback
    marco = sys._current_frames().get(ident) if ident else None
    if marco is None:
        return "(sin pila)"
    return "".join(traceback.format_stack(marco)[-lineas:])


def _resumen_conexiones() -> str:
    try:
        return (f"BD {db_estado_pools()}; WS widget {len(manager.widget_connections)}, "
                f"asesores {len(manager.asesor_connections)}, supervisores {len(manager.supervisor_connections)}")
    except Exception:  # noqa: BLE001
        return "(sin datos)"


def _hilos_ocupados() -> str:
    nombres: dict = {}
    for h in threading.enumerate():
        base = h.name.rsplit("_", 1)[0]
        nombres[base] = nombres.get(base, 0) + 1
    return ", ".join(f"{k} {v}" for k, v in sorted(nombres.items()))


def _bd_en_uso() -> int:
    try:
        import db
        return len(getattr(db._pool, "_used", {}) or {}) if db._pool else 0
    except Exception:  # noqa: BLE001
        return 0


def _ws_abiertos() -> tuple:
    try:
        return (len(manager.widget_connections), len(manager.asesor_connections),
                len(manager.supervisor_connections))
    except Exception:  # noqa: BLE001
        return 0, 0, 0


# Autoprueba HTTP: el vigía mira el event loop y los hilos, pero no si el servidor sigue ACEPTANDO conexiones HTTP.
# Este hilo se llama a sí mismo por HTTP, como lo haría Cloud Run: si /vivo no responde AUTOPRUEBA_FALLAS veces
# seguidas, termina el proceso y Cloud Run levanta otro. Complementa la liveness probe de deploy.sh. (No cubre el
# caso del 13/11, en que el servidor estaba sano y Cloud Run lo retiró: eso lo cubre _vigilar_drenaje.)
AUTOPRUEBA_CADA_SEG = 20
AUTOPRUEBA_TIMEOUT_SEG = 8
AUTOPRUEBA_FALLAS = 4          # ~80-110 s sin responder
AUTOPRUEBA_ESPERA_INICIAL_SEG = 90


def _autoprueba_http():
    import urllib.request
    url = f"http://127.0.0.1:{os.environ.get('PORT', '8080')}/vivo"
    time.sleep(AUTOPRUEBA_ESPERA_INICIAL_SEG)
    fallas = 0
    while True:
        inicio = time.monotonic()
        try:
            with urllib.request.urlopen(url, timeout=AUTOPRUEBA_TIMEOUT_SEG) as r:
                r.read()
            if fallas:
                logger.warning("Autoprueba HTTP: /vivo responde otra vez (tras %d fallas)", fallas)
            fallas = 0
            demora = time.monotonic() - inicio
            if demora > 3:
                logger.warning("Autoprueba HTTP: /vivo tardó %.1f s. %s", demora, _resumen_conexiones())
        except Exception as e:  # noqa: BLE001
            fallas += 1
            logger.warning("Autoprueba HTTP: /vivo no respondió (%d/%d): %s. %s. Hilos: %s",
                           fallas, AUTOPRUEBA_FALLAS, e, _resumen_conexiones(), _hilos_ocupados())
            if fallas >= AUTOPRUEBA_FALLAS:
                logger.critical("Autoprueba HTTP: el servidor no atiende peticiones; se termina el proceso para que "
                                "Cloud Run lo reinicie. %s", _resumen_conexiones())
                for h in logging.getLogger().handlers:
                    with contextlib.suppress(Exception):
                        h.flush()
                with contextlib.suppress(Exception):
                    monitoreo.registrar_evento_rapido("reinicio_autoprueba", f"{fallas} fallas seguidas de /vivo")
                os._exit(1)
        time.sleep(AUTOPRUEBA_CADA_SEG)


# Drenaje (causa de la caída del 13/11, 13:17-14:03): Cloud Run decidió retirar la instancia (mantenimiento de su
# infraestructura; el servidor estaba sano: CPU 2 %, memoria 357 MB, base libre). Dejó de mandarle peticiones nuevas
# pero no la apaga hasta que terminen las que tiene abiertas, y los WebSockets duran hasta 1 hora (--timeout=3600).
# Con --max-instances=1 no puede levantar el reemplazo mientras tanto: todo lo nuevo recibió 429 "waiting too long for
# an available instance". (El reemplazo de esa revisión arrancó a las 14:17:27, justo cuando el último WebSocket de
# las 13:17:26 cumplió 3601 s.) Como la instancia está sana, ni el vigía ni /vivo lo notan.
# Señal: hay consolas conectadas (piden /consola/version cada 60 s) pero no llega NINGUNA petición de afuera en
# DRENAJE_SIN_PETICIONES_SEG. Entonces se termina el proceso: los clientes se reconectan y Cloud Run levanta la
# instancia nueva al instante. También aplica a la revisión vieja tras un deploy.
DRENAJE_SIN_PETICIONES_SEG = 180
# 20/11 15:33-15:37: Cloud Run perdió la conexión con la instancia y todo recibió 429 durante ~4 min (3 de ellos
# esperando los 180 s). Con varias consolas abiertas (horario de atención) 60 s sin NINGUNA petición ya es anormal:
# se confirma antes (la confirmación por la dirección pública evita reinicios en falso).
DRENAJE_RAPIDO_SEG = 60
DRENAJE_RAPIDO_MIN_CONSOLAS = 3
DRENAJE_REVISAR_CADA_SEG = 10
DRENAJE_ARRANQUE_MIN_SEG = 300
DRENAJE_CONFIRMAR_INTENTOS = 3
DRENAJE_INTENTOS_CON_OTRA = 8      # con 2 instancias: 8 respuestas seguidas de la otra = a esta ya no le llega nada
DRENAJE_CONFIRMAR_TIMEOUT_SEG = 20


def _confirmar_drenaje(intentos: int = DRENAJE_CONFIRMAR_INTENTOS) -> tuple:
    """Pregunta a /vivo por la dirección PÚBLICA (pasa por Cloud Run, como un cliente). Con una sola instancia la
    respuesta debe venir de esta misma. (True, motivo) si Cloud Run ya no nos manda tráfico: responde otra instancia,
    o rechaza / no responde (429, 5xx, timeout) en todos los intentos. (False, motivo) si llegó a esta instancia,
    o si no se pudo comprobar por un problema de red propio (ante la duda, no se reinicia)."""
    import urllib.error
    import urllib.request
    fallas = []
    otras = set()
    # Con 2 instancias sanas, Cloud Run reparte: que /vivo lo conteste la otra NO prueba que a esta la retiraron.
    # Se insiste hasta DRENAJE_INTENTOS_CON_OTRA veces: si alguna llega aquí, esta instancia sigue en servicio.
    intento = 0
    while intento < (DRENAJE_INTENTOS_CON_OTRA if otras else intentos):
        intento += 1
        url = f"{_URL_PUBLICA}/vivo?d={uuid.uuid4().hex[:8]}"
        try:
            with urllib.request.urlopen(url, timeout=DRENAJE_CONFIRMAR_TIMEOUT_SEG) as r:
                datos = json.loads(r.read().decode("utf-8") or "{}")
            otra = datos.get("instancia")
            if otra == monitoreo.INSTANCIA:
                return False, "Cloud Run sigue enviando tráfico a esta instancia"
            if otra:
                # Otra instancia de la MISMA revisión: es el reparto normal entre instancias sanas, no un drenaje.
                # Solo cuenta como drenaje si responde una revisión distinta (revisión vieja tras un despliegue).
                # Sin revisión en la respuesta (instancia con la versión anterior de este cambio): no se reinicia.
                rev_otra = datos.get("revision") or ""
                if not rev_otra or rev_otra == os.environ.get("K_REVISION", ""):
                    return False, "otra instancia de la misma revisión (reparto normal)"
                otras.add(otra)
                time.sleep(1)
                continue
            fallas.append("respuesta sin instancia")
        except urllib.error.HTTPError as e:
            fallas.append(f"HTTP {e.code}")
        except (TimeoutError, OSError) as e:
            # Timeout = Cloud Run no consigue instancia; error de DNS/conexión = problema de red propio (no cuenta).
            if "timed out" in str(e).lower() or isinstance(e, TimeoutError):
                fallas.append("sin respuesta")
            else:
                return False, f"no se pudo comprobar ({e})"
        time.sleep(3)
    if otras:
        return True, f"Cloud Run envía el tráfico a otra instancia ({', '.join(sorted(otras))})"
    return True, "Cloud Run no la atiende: " + ", ".join(fallas)


def _vigilar_drenaje():
    inicio = time.monotonic()
    proxima_confirmacion = 0.0
    while True:
        time.sleep(DRENAJE_REVISAR_CADA_SEG)
        try:
            ahora = time.monotonic()
            if ahora - inicio < DRENAJE_ARRANQUE_MIN_SEG or ahora < proxima_confirmacion:
                continue
            _, asesores, supervisores = _ws_abiertos()
            silencio = ahora - monitoreo.ULTIMA_PETICION_EXTERNA[0]
            consolas = asesores + supervisores
            rapido = consolas >= DRENAJE_RAPIDO_MIN_CONSOLAS
            umbral = DRENAJE_RAPIDO_SEG if rapido else DRENAJE_SIN_PETICIONES_SEG
            if consolas == 0 or silencio <= umbral:
                continue
            # 14/11 08:56: el silencio solo NO basta: con pocas consolas y todas en segundo plano (pestaña oculta,
            # celular bloqueado) el navegador deja de pedir /consola/version y se reinició sin motivo. Se confirma
            # preguntándole a Cloud Run por la dirección pública.
            drenada, motivo = _confirmar_drenaje(2 if rapido else DRENAJE_CONFIRMAR_INTENTOS)
            if not drenada:
                logger.info("Drenaje: %.0f s sin peticiones con %d consolas, pero no es drenaje (%s). Sigue normal.",
                            silencio, consolas, motivo)
                proxima_confirmacion = time.monotonic() + umbral
                continue
            logger.critical("Drenaje: hace %.0f s que Cloud Run no manda peticiones a esta instancia (%s). Se termina "
                            "el proceso para que los clientes se reconecten a la instancia nueva. %s",
                            silencio, motivo, _resumen_conexiones())
            for h in logging.getLogger().handlers:
                with contextlib.suppress(Exception):
                    h.flush()
            with contextlib.suppress(Exception):
                monitoreo.registrar_evento_rapido("reinicio_drenaje", f"{silencio:.0f} s sin peticiones; {motivo}")
            os._exit(0)
        except Exception:  # noqa: BLE001
            logger.exception("Drenaje: no se pudo revisar")


def _pilas_hilos_trabajo(lineas: int = 6) -> str:
    """Últimas líneas de la pila de cada hilo del pool de trabajo: muestra en qué se quedó cada uno."""
    partes = []
    for h in threading.enumerate():
        if h.name.startswith("trabajo_"):
            partes.append(f"[{h.name}]\n{_pila_del_hilo(h.ident, lineas)}")
    return "\n".join(partes) or "(sin hilos de trabajo)"


def _vigia():
    episodio_inicio = None
    episodio_hilos = None
    max_loop = 0.0
    episodios = 0
    episodios_hilos = 0
    ultimo_resumen = time.monotonic()
    ultima_muestra = 0.0
    while True:
        time.sleep(0.25)
        ahora = time.monotonic()
        atraso = ahora - _latido["loop"]
        if ahora - ultima_muestra >= 5:
            ultima_muestra = ahora
            with contextlib.suppress(Exception):
                monitoreo.muestrear(_bd_en_uso())

        # 1) Hilo principal
        if atraso > _VIGIA_AVISO_SEG and episodio_inicio is None:
            episodio_inicio = _latido["loop"]
            episodios += 1
            logger.warning("Vigía: hilo principal bloqueado hace %.1f s. %s\nDetenido en:\n%s",
                           atraso, _resumen_conexiones(), _pila_del_hilo(_latido["hilo_principal"]))
        elif episodio_inicio is not None and atraso < _VIGIA_AVISO_SEG:
            duracion = _latido["loop"] - episodio_inicio
            max_loop = max(max_loop, duracion)
            logger.warning("Vigía: hilo principal liberado tras %.1f s", duracion)
            episodio_inicio = None
        if episodio_inicio is not None:
            max_loop = max(max_loop, atraso)

        # 2) Hilos de trabajo (solo si el loop está vivo: si no, el pedido no avanza por culpa del loop)
        pedido = _latido["hilos_pedido"]
        atraso_hilos = (ahora - pedido) if (pedido and episodio_inicio is None) else 0.0
        if atraso_hilos > _VIGIA_HILOS_AVISO_SEG and episodio_hilos is None:
            episodio_hilos = pedido
            episodios_hilos += 1
            logger.warning("Vigía: no hay hilos de trabajo libres hace %.0f s. %s. Hilos: %s\nPilas de hilos de "
                           "trabajo:\n%s",
                           atraso_hilos, _resumen_conexiones(), _hilos_ocupados(), _pilas_hilos_trabajo())
        elif episodio_hilos is not None and not atraso_hilos:
            logger.warning("Vigía: hilos de trabajo disponibles otra vez")
            episodio_hilos = None

        # 3) Cuelgue largo: reiniciar
        if atraso > _VIGIA_REINICIO_SEG or atraso_hilos > _VIGIA_HILOS_REINICIO_SEG:
            logger.critical("Vigía: servidor colgado (hilo principal %.0f s, hilos de trabajo %.0f s). "
                            "Se termina el proceso para que Cloud Run lo reinicie. %s\nHilo principal en:\n%s",
                            atraso, atraso_hilos, _resumen_conexiones(), _pila_del_hilo(_latido["hilo_principal"]))
            for h in logging.getLogger().handlers:
                with contextlib.suppress(Exception):
                    h.flush()
            monitoreo.registrar_evento_rapido(
                "reinicio_vigia", f"hilo principal {atraso:.0f} s, hilos de trabajo {atraso_hilos:.0f} s")
            os._exit(1)

        # 4) Resumen periódico
        if ahora - ultimo_resumen >= _VIGIA_RESUMEN_SEG:
            logger.info("Vigía resumen 5 min: bloqueos del hilo principal %d (máx %.1f s). %s",
                        episodios, max_loop, _resumen_conexiones())
            # Se guarda en otro hilo: si la base tarda, el vigía no deja de vigilar.
            threading.Thread(target=monitoreo.guardar_resumen,
                             args=(episodios, max_loop, episodios_hilos, *_ws_abiertos()),
                             name="vigia-guardar", daemon=True).start()
            ultimo_resumen, max_loop, episodios, episodios_hilos = ahora, 0.0, 0, 0


def _iniciar_vigia():
    _latido["hilo_principal"] = threading.get_ident()
    _latido["loop"] = time.monotonic()
    asyncio.create_task(_latir_loop())
    asyncio.create_task(_latir_hilos())
    threading.Thread(target=_vigia, name="vigia", daemon=True).start()
    threading.Thread(target=_autoprueba_http, name="autoprueba", daemon=True).start()
    threading.Thread(target=_vigilar_drenaje, name="drenaje", daemon=True).start()


def _cerrar_conversacion(conversacion_id: int, etiqueta_cierre_id, cerrado_por: str = "asesor"):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE conversaciones
                   SET estado = 'cerrada', cerrado_en = %s, cerrado_por = %s,
                       etiqueta_cierre_id = %s, bandera = NULL
                   WHERE id = %s""",
                (datetime.now(LIMA_TZ), cerrado_por, etiqueta_cierre_id, conversacion_id),
            )
        conn.commit()
    finally:
        release_connection(conn)


def _guardar_mensaje_asesor(conversacion_id: int, texto: str, emisor_tipo: str = "asesor",
                             emisor_id: int | None = None, respondido_a_id: int | None = None) -> int:
    metadata = {"respondido_a_id": respondido_a_id} if respondido_a_id else None
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO mensajes (conversacion_id, emisor_tipo, emisor_id, tipo_contenido, contenido, metadata, enviado_en)
                   VALUES (%s, %s, %s, 'texto', %s, %s, %s) RETURNING id""",
                (conversacion_id, emisor_tipo, emisor_id, texto,
                 json.dumps(metadata) if metadata else None, datetime.now(LIMA_TZ)),
            )
            mensaje_id = cur.fetchone()[0]
        conn.commit()
        return mensaje_id
    finally:
        release_connection(conn)


def _guardar_mensaje_staff_archivo(conversacion_id: int, ruta: str, emisor_tipo: str,
                                    emisor_id: int | None = None, respondido_a_id: int | None = None) -> int:
    """Igual que _guardar_mensaje_usuario_archivo pero para una imagen que el
    ASESOR o SUPERVISOR pega/adjunta y envía al cliente — 'ruta' es siempre
    el nombre del objeto en el bucket (nunca una URL firmada, por la misma
    razón que el resto de archivos de este sistema: una firmada guardada
    queda inútil en cuanto expira)."""
    metadata = {"respondido_a_id": respondido_a_id} if respondido_a_id else None
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO mensajes (conversacion_id, emisor_tipo, emisor_id, tipo_contenido, contenido, metadata, enviado_en)
                   VALUES (%s, %s, %s, 'archivo', %s, %s, %s) RETURNING id""",
                (conversacion_id, emisor_tipo, emisor_id, ruta,
                 json.dumps(metadata) if metadata else None, datetime.now(LIMA_TZ)),
            )
            mensaje_id = cur.fetchone()[0]
        conn.commit()
        return mensaje_id
    finally:
        release_connection(conn)


def _set_pausa_conversacion(conversacion_id: int, asesor_id: int, pausar: bool) -> bool:
    """Pausa/reanuda MANUALMENTE una conversación — solo el asesor dueño de
    esa conversación puede tocarla. No cambia estado ni asesor_id, es
    puramente una bandeja paralela dentro de su propia consola: no libera
    cupo ni afecta la asignación. Devuelve True si de verdad cambió algo."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            if pausar:
                cur.execute(
                    """UPDATE conversaciones SET pausada_en = %s
                       WHERE id = %s AND asesor_id = %s AND pausada_en IS NULL""",
                    (datetime.now(LIMA_TZ), conversacion_id, asesor_id),
                )
            else:
                cur.execute(
                    """UPDATE conversaciones SET pausada_en = NULL
                       WHERE id = %s AND asesor_id = %s AND pausada_en IS NOT NULL""",
                    (conversacion_id, asesor_id),
                )
            cambio = cur.rowcount > 0
        conn.commit()
        return cambio
    finally:
        release_connection(conn)


def _set_aviso_inactividad_conversacion(conversacion_id: int, activo: bool,
                                          asesor_id_esperado: int | None) -> bool:
    """Prende/apaga el aviso automático de inactividad para UNA conversación
    puntual. Toda conversación nace con esto en TRUE (ver columna
    aviso_inactividad_activo, default TRUE); este botón es para apagarlo
    cuando se sabe que el cliente va a demorar en responder (coordinando algo,
    por ejemplo) y no se quiere que el bot le mande igual el aviso de
    "¿sigues ahí?".

    Si asesor_id_esperado viene dado (lo llama la consola de asesor), solo
    puede tocar SUS PROPIAS conversaciones -- si viene None (lo llama la
    consola de supervisor), puede tocar cualquiera. Devuelve True si de
    verdad cambió algo."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            if asesor_id_esperado is not None:
                cur.execute(
                    """UPDATE conversaciones SET aviso_inactividad_activo = %s
                       WHERE id = %s AND asesor_id = %s AND aviso_inactividad_activo != %s""",
                    (activo, conversacion_id, asesor_id_esperado, activo),
                )
            else:
                cur.execute(
                    """UPDATE conversaciones SET aviso_inactividad_activo = %s
                       WHERE id = %s AND aviso_inactividad_activo != %s""",
                    (activo, conversacion_id, activo),
                )
            cambio = cur.rowcount > 0
        conn.commit()
        return cambio
    finally:
        release_connection(conn)


def _limpiar_pausa(conversacion_id: int) -> bool:
    """Si la conversación estaba pausada, la reactiva AUTOMÁTICAMENTE (vuelve
    a la bandeja principal) porque el cliente acaba de escribir algo — se
    llama desde cada punto donde llega un mensaje/archivo del cliente para
    una conversación ya derivada (en_cola o asignada). Devuelve True si de
    verdad estaba pausada, para avisarle al asesor en vivo."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE conversaciones SET pausada_en = NULL WHERE id = %s AND pausada_en IS NOT NULL",
                (conversacion_id,),
            )
            cambio = cur.rowcount > 0
        conn.commit()
        return cambio
    finally:
        release_connection(conn)


# Enlace fijo que lleva el SMS de invitación (página de Sanitas desde donde se
# abre el chat). Es distinto al SMS de una conversación ya iniciada, que lleva
# el enlace directo a esa conversación.
SMS_INVITACION_LINK = "https://sanitasperu.com/?ac=1"

# Enlaces de los SMS que abren el chat (invitación, enlace directo, archivo, respuesta del asesor, encuesta...):
# apuntan a /app/i, dentro del alcance del app. En Android, si el cliente tiene instalada el app, el celular abre
# el enlace directamente en el app; si no la tiene (o es iPhone, que no lo permite), /app/i lo manda a la página
# web de siempre (widget_url) con los mismos parámetros. Se desactiva en el Editor con sms_abrir_en_app = no.
URL_APP_ENLACES = os.environ.get("URL_APP_ENLACES", "https://api.sanitasperu.com/app/i")


def _sms_abre_app() -> bool:
    valor = (supervisor.obtener_configuracion("sms_abrir_en_app") or "si").strip().lower()
    return valor not in ("no", "0", "false", "off")


def _base_enlaces_sms(widget_url: str | None = None) -> str:
    """Base de los enlaces de los SMS: /app/i (abre el app si está instalada) o la página web del widget."""
    if _sms_abre_app():
        return URL_APP_ENLACES
    return ((widget_url if widget_url is not None else (supervisor.obtener_configuracion("widget_url") or "")).strip()
            or SMS_INVITACION_LINK.split("?")[0])


def _enlace_sms(parametro: str, widget_url: str | None = None) -> str:
    """Enlace para un SMS con un parámetro del widget (p. ej. 'wcs=<sesión>', 'ad=<token>', 'ac=1')."""
    base = _base_enlaces_sms(widget_url)
    return f"{base}{'&' if '?' in base else '?'}{parametro}"

# Límites del SMS de invitación (en memoria, por instancia): evitan que un
# clic repetido o un error de digitación dispare muchos SMS al mismo número,
# y que una sola cuenta mande SMS en masa.
_SMS_INVITACION_MISMO_NUMERO_SEG = 10 * 60
_SMS_INVITACION_MAX_POR_HORA = 20
_sms_invitacion_por_numero: dict[str, float] = {}
_sms_invitacion_por_remitente: dict[int, list] = {}


def _normalizar_celular_pe(crudo) -> str | None:
    """Deja solo dígitos y devuelve el celular con código de país ('51' +
    9 dígitos que empiezan con 9), igual que el celular que guarda el bot.
    None si no es un celular peruano válido."""
    digitos = "".join(c for c in str(crudo or "") if c.isdigit())
    if len(digitos) == 9 and digitos.startswith("9"):
        return "51" + digitos
    if len(digitos) == 11 and digitos.startswith("519"):
        return digitos
    return None


SMS_INVITACION_MAX_CARACTERES = 160


def _texto_sms_invitacion() -> str:
    """Texto que se propone en el SMS de invitación (plantilla configurable
    con el enlace fijo ya puesto)."""
    plantilla = (
        supervisor.obtener_configuracion("mensaje_sms_invitacion")
        or MENSAJES_AUTOMATICOS["mensaje_sms_invitacion"]["default"]
    )
    return plantilla.replace("{{LINK}}", SMS_INVITACION_LINK)


def _registrar_contacto_saliente(celular: str, tipo: str, remitente_id: int, rol: str | None = None,
                                 campana_id=None, asesor_destino_id=None, detalle: str | None = None,
                                 token_enlace: str | None = None, envio_archivo_id: int | None = None):
    """Deja constancia de cada SMS con el que contactamos a un cliente (invitación, enlace directo o archivo), para
    verlo en su historial aunque nunca lo abra. Si falla (p. ej. falta migracion_contactos_salientes.sql), el SMS
    ya salió igual: solo se avisa en el log."""
    def _entero(v):
        try:
            return int(v) if v not in (None, "", 0, "0") else None
        except (TypeError, ValueError):
            return None
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO contactos_salientes (celular, tipo, enviado_por, rol_emisor, campana_id, asesor_destino_id,
                                                   detalle, enlace_id, envio_archivo_id)
                   VALUES (%s, %s, %s, %s, %s, %s, %s,
                           (SELECT id FROM enlaces_directos WHERE token = %s), %s)""",
                (celular, tipo, remitente_id, rol or _obtener_rol(remitente_id), _entero(campana_id),
                 _entero(asesor_destino_id), (detalle or "")[:200] or None, token_enlace, envio_archivo_id))
        conn.commit()
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        logger.warning("No se pudo registrar el contacto saliente (%s): %s", tipo, str(e)[:200])
    finally:
        release_connection(conn)


# ---------------------------------------------------------------------------
# "Buscar SMS": todos los SMS enviados a un celular (sms_enviados) y, de antes de que existiera ese registro, los que
# quedaron anotados en otras tablas (invitaciones/enlaces/archivos, avisos al cliente, SMS manual y encuestas).
# ---------------------------------------------------------------------------
_TIPOS_AVISO_CLIENTE = {"turno": "turno", "turno_respondio": "turno", "sin_leer_3min": "aviso_respuesta",
                        "cierre": "aviso_cierre", "estado_solicitud": "aviso_cierre"}


def _buscar_sms(celular_crudo) -> dict:
    celular = _normalizar_celular_pe(celular_crudo)
    if not celular:
        return {"ok": False, "motivo": "Escribe un celular válido: 9 dígitos que empiecen con 9 (ej. 987654321).",
                "sms": []}
    nueve = celular[-9:]
    sms, desde_registro = [], None
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            def _consulta(sql, params):
                cur.execute("SAVEPOINT sp_sms")
                try:
                    cur.execute(sql, params)
                    filas = cur.fetchall()
                    cur.execute("RELEASE SAVEPOINT sp_sms")
                    return filas
                except Exception:  # noqa: BLE001 — falta esa tabla o columna: se sigue con las demás
                    cur.execute("ROLLBACK TO SAVEPOINT sp_sms")
                    return None

            filas = _consulta(
                """SELECT s.enviado_en, s.tipo, s.texto, s.ok, s.error, s.conversacion_id,
                          COALESCE(a.nombre_display, a.nombre), a.rol
                   FROM sms_enviados s LEFT JOIN asesores a ON a.id = s.enviado_por
                   WHERE s.celular9 = %s ORDER BY s.enviado_en DESC LIMIT 200""", (nueve,))
            inicio = _consulta("SELECT min(enviado_en) FROM sms_enviados", ())
            desde_registro = inicio[0][0] if inicio and inicio[0][0] else None
            for enviado, tipo, texto, ok, error, conv, quien, rol in filas or []:
                sms.append({"enviado_en": enviado, "tipo": tipo, "texto": texto or "", "ok": ok,
                            "error": "No se pudo enviar" if not ok else "", "conversacion_id": conv,
                            "enviado_por": quien or "", "rol": rol or "", "anterior": False})

            # Lo de antes del registro (o todo, si aún no se corrió migracion_sms_enviados.sql): sin el texto.
            limite = desde_registro or datetime.now(LIMA_TZ) + timedelta(days=1)
            anteriores = []
            for enviado, tipo, detalle, quien, rol in _consulta(
                    """SELECT cs.enviado_en, cs.tipo, cs.detalle, COALESCE(a.nombre_display, a.nombre), cs.rol_emisor
                       FROM contactos_salientes cs LEFT JOIN asesores a ON a.id = cs.enviado_por
                       WHERE right(cs.celular, 9) = %s AND cs.enviado_en < %s""", (nueve, limite)) or []:
                anteriores.append({"enviado_en": enviado, "tipo": tipo, "texto": detalle or "", "ok": True,
                                   "conversacion_id": None, "enviado_por": quien or "", "rol": rol or ""})
            for enviado, motivo, ok, conv in _consulta(
                    f"""SELECT av.enviado_en, av.motivo, av.ok, av.conversacion_id
                        FROM avisos_cliente av JOIN conversaciones c ON c.id = av.conversacion_id
                        JOIN usuarios_webchat u ON u.id = c.usuario_id
                        WHERE av.canal = 'sms' AND {_SQL_TEL_CONV} = %s AND av.enviado_en < %s""", (nueve, limite)) or []:
                anteriores.append({"enviado_en": enviado, "tipo": _TIPOS_AVISO_CLIENTE.get(motivo, "aviso_respuesta"),
                                   "texto": "", "ok": bool(ok), "conversacion_id": conv, "enviado_por": "", "rol": ""})
            for enviado, conv, quien, rol in _consulta(
                    f"""SELECT si.creado_en, si.conversacion_id, COALESCE(a.nombre_display, a.nombre), a.rol
                        FROM supervisor_intervenciones si JOIN conversaciones c ON c.id = si.conversacion_id
                        JOIN usuarios_webchat u ON u.id = c.usuario_id LEFT JOIN asesores a ON a.id = si.supervisor_id
                        WHERE si.tipo = 'sms_saliente' AND {_SQL_TEL_CONV} = %s AND si.creado_en < %s""",
                    (nueve, limite)) or []:
                anteriores.append({"enviado_en": enviado, "tipo": "aviso_manual", "texto": "", "ok": True,
                                   "conversacion_id": conv, "enviado_por": quien or "", "rol": rol or ""})
            for enviado, conv in _consulta(
                    """SELECT e.sms_enviado_en, e.conversacion_id FROM encuestas_satisfaccion e
                       WHERE right(regexp_replace(COALESCE(e.sms_telefono, ''), '\\D', '', 'g'), 9) = %s
                         AND e.sms_enviado_en IS NOT NULL AND e.sms_enviado_en < %s""", (nueve, limite)) or []:
                anteriores.append({"enviado_en": enviado, "tipo": "encuesta", "texto": "", "ok": True,
                                   "conversacion_id": conv, "enviado_por": "", "rol": ""})
            for x in anteriores:
                x.update(error="", anterior=True)
            sms += anteriores
        conn.rollback()
    finally:
        release_connection(conn)
    sms.sort(key=lambda x: x["enviado_en"], reverse=True)
    for x in sms[:300]:
        x["enviado_en"] = x["enviado_en"].isoformat() if x["enviado_en"] else None
        # Los enlaces del SMS no se muestran: el de aviso lleva la sesión del cliente y abrirlo desde la consola
        # le quitaría la conversación de su navegador.
        x["texto"] = re.sub(r"https?://\S+", "🔗 [enlace]", x["texto"] or "")
        x["tipo_texto"] = api_handlers.TIPOS_SMS.get(x["tipo"], x["tipo"])
        if x["tipo"] in ("enlace_directo", "archivo") and x["anterior"] and x["texto"]:
            x["texto"] = ("Hacia: " if x["tipo"] == "enlace_directo" else "Archivo: ") + x["texto"]
    return {"ok": True, "celular": nueve, "sms": sms[:300],
            "desde_registro": desde_registro.isoformat() if desde_registro else None}


def _campanas_permitidas_para_sms(usuario_id: int):
    """Campañas que puede elegir al mandar un enlace directo: un asesor, las suyas; un supervisor, las de su
    alcance (None = todas)."""
    if _obtener_rol(usuario_id) == "supervisor":
        alcance = supervisor.obtener_alcance(usuario_id)
        return None if alcance is None else set(alcance["ids"])
    return set(enlaces_directos.campanas_del_asesor(usuario_id))


def _destinos_sms_directo(usuario_id: int) -> dict:
    return {"campanas": enlaces_directos.destinos(_campanas_permitidas_para_sms(usuario_id))}


def _enviar_sms_invitacion(celular_crudo, remitente_id: int, texto=None, campana_id=None, asesor_id=None) -> dict:
    """Manda un SMS que INVITA a un número nuevo a escribirnos por el webchat
    (a diferencia de _enviar_sms_saliente, que es para un cliente que ya tiene
    una conversación). El enlace es la URL pública del widget, sin sesión: al
    abrirlo el cliente empieza desde cero. Lo puede disparar un asesor o un
    supervisor. Devuelve {"ok": bool, "motivo": str | None}."""
    celular = _normalizar_celular_pe(celular_crudo)
    if not celular:
        return {"ok": False, "motivo": "Celular no válido. Escribe 9 dígitos que empiecen con 9 (ejemplo: 987654321)."}

    ahora = time.time()
    ultimo = _sms_invitacion_por_numero.get(celular)
    if ultimo and ahora - ultimo < _SMS_INVITACION_MISMO_NUMERO_SEG:
        faltan = int((_SMS_INVITACION_MISMO_NUMERO_SEG - (ahora - ultimo)) // 60) + 1
        return {"ok": False, "motivo": f"A ese número ya se le envió una invitación hace poco. Intenta de nuevo en ~{faltan} min."}
    recientes = [t for t in _sms_invitacion_por_remitente.get(remitente_id, []) if ahora - t < 3600]
    if len(recientes) >= _SMS_INVITACION_MAX_POR_HORA:
        return {"ok": False, "motivo": f"Llegaste al máximo de {_SMS_INVITACION_MAX_POR_HORA} invitaciones por hora."}

    # El texto puede venir editado desde la pantalla; si no, se usa la plantilla.
    mensaje = " ".join(str(texto).split()) if texto and str(texto).strip() else _texto_sms_invitacion()
    if len(mensaje) > SMS_INVITACION_MAX_CARACTERES:
        return {"ok": False, "motivo": f"El mensaje tiene {len(mensaje)} caracteres; el máximo es {SMS_INVITACION_MAX_CARACTERES}."}
    if SMS_INVITACION_LINK not in mensaje:
        return {"ok": False, "motivo": f"El mensaje debe incluir el enlace {SMS_INVITACION_LINK}."}

    token_directo, destino_nombre = None, None
    if campana_id not in (None, "", 0, "0"):
        # Enlace DIRECTO: lleva a la campaña (y al asesor, si se eligió). Solo de las campañas del que envía.
        token_directo, destino_nombre = enlaces_directos.crear_enlace(
            celular, campana_id, asesor_id, remitente_id, _obtener_rol(remitente_id) or "asesor",
            _campanas_permitidas_para_sms(remitente_id))
        if token_directo is None:
            return {"ok": False, "motivo": destino_nombre}
    # El texto lleva el enlace fijo de la plantilla; aquí se cambia por el real (que abre el app si está instalada).
    mensaje = mensaje.replace(SMS_INVITACION_LINK, _enlace_sms(f"ad={token_directo}" if token_directo else "ac=1"))
    if len(mensaje) > SMS_INVITACION_MAX_CARACTERES:
        if token_directo:
            enlaces_directos.borrar_enlace(token_directo)
        return {"ok": False, "motivo": f"Con el enlace el mensaje tiene {len(mensaje)} caracteres; el máximo es {SMS_INVITACION_MAX_CARACTERES}. Acórtalo un poco."}

    if not enviar_sms_danaconnect(celular, mensaje, "enlace_directo" if token_directo else "invitacion",
                                  enviado_por=remitente_id):
        if token_directo:
            enlaces_directos.borrar_enlace(token_directo)
        return {"ok": False, "motivo": "Danaconnect no pudo enviar el SMS. Intenta de nuevo en un momento."}

    _sms_invitacion_por_numero[celular] = ahora
    _sms_invitacion_por_remitente[remitente_id] = recientes + [ahora]
    _registrar_contacto_saliente(celular, "enlace_directo" if token_directo else "invitacion", remitente_id,
                                 campana_id=campana_id if token_directo else None,
                                 asesor_destino_id=asesor_id if token_directo else None,
                                 detalle=destino_nombre, token_enlace=token_directo)
    # Auditoría en el log (la tabla de intervenciones exige una conversación).
    logger.info("SMS de invitación enviado por usuario %s a ***%s%s", remitente_id, celular[-3:],
                f" (enlace directo a {destino_nombre})" if token_directo else "")
    return {"ok": True, "motivo": None, "destino": destino_nombre}


# ---------------------------------------------------------------------
# Enviar un archivo (PDF/imagen) al cliente por SMS: el asesor o supervisor lo sube y al
# cliente le llega un enlace ÚNICO (un solo uso, vence a los 7 días) que abre el webchat ya
# con el archivo dentro de la conversación.
# ---------------------------------------------------------------------
_ARCHIVO_SMS_VIGENCIA_DIAS = 7
_ARCHIVO_SMS_MISMO_NUMERO_SEG = 60
_ARCHIVO_SMS_MAX_POR_HORA = 30
_archivo_sms_por_numero: dict[str, float] = {}
_archivo_sms_por_remitente: dict[int, list] = {}
_EXTENSIONES_ARCHIVO_SMS = {"pdf", "jpg", "jpeg", "png", "webp", "gif", "heic"}
TEXTO_SMS_ARCHIVO = "Sanitas: te enviamos un archivo. Ábrelo aquí y te atendemos: {{LINK}}"


def _enviar_archivo_sms(celular_crudo, remitente_id: int, rol: str, ruta, nombre_archivo=None) -> dict:
    """Crea el enlace único del archivo y lo manda por SMS. 'ruta' es el objeto ya subido al
    bucket (POST /upload con el login del asesor/supervisor). Devuelve {"ok": bool, "motivo": str|None}."""
    celular = _normalizar_celular_pe(celular_crudo)
    if not celular:
        return {"ok": False, "motivo": "Celular no válido. Escribe 9 dígitos que empiecen con 9 (ejemplo: 987654321)."}
    ruta = str(ruta or "")
    extension = ruta.rsplit(".", 1)[-1].lower() if "." in ruta else ""
    if not ruta.startswith("webchat/") or ".." in ruta or extension not in _EXTENSIONES_ARCHIVO_SMS:
        return {"ok": False, "motivo": "Solo se puede enviar un PDF o una imagen."}

    ahora = time.time()
    ultimo = _archivo_sms_por_numero.get(celular)
    if ultimo and ahora - ultimo < _ARCHIVO_SMS_MISMO_NUMERO_SEG:
        return {"ok": False, "motivo": "A ese número se le acaba de enviar un archivo. Espera un minuto."}
    recientes = [x for x in _archivo_sms_por_remitente.get(remitente_id, []) if ahora - x < 3600]
    if len(recientes) >= _ARCHIVO_SMS_MAX_POR_HORA:
        return {"ok": False, "motivo": f"Llegaste al máximo de {_ARCHIVO_SMS_MAX_POR_HORA} archivos por hora."}

    token = secrets.token_urlsafe(16)
    link = _enlace_sms(f"af={token}")
    mensaje = TEXTO_SMS_ARCHIVO.replace("{{LINK}}", link)

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO envios_archivo (token, celular, ruta, nombre_archivo, enviado_por, rol_emisor, expira_en)
                   VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id""",
                (token, celular, ruta, (nombre_archivo or "")[:200] or None, remitente_id,
                 "supervisor" if rol == "supervisor" else "asesor",
                 datetime.now(LIMA_TZ) + timedelta(days=_ARCHIVO_SMS_VIGENCIA_DIAS)),
            )
            envio_id = cur.fetchone()[0]
        conn.commit()
    except Exception:
        conn.rollback()
        logger.exception("No se pudo registrar el envío de archivo (¿falta migracion_envio_archivo_sms.sql?)")
        return {"ok": False, "motivo": "No se pudo preparar el envío. Avisa al administrador (falta la migración de envío de archivos)."}
    finally:
        release_connection(conn)

    if not enviar_sms_danaconnect(celular, mensaje, "archivo", enviado_por=remitente_id):
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM envios_archivo WHERE id = %s", (envio_id,))
            conn.commit()
        finally:
            release_connection(conn)
        return {"ok": False, "motivo": "Danaconnect no pudo enviar el SMS. Intenta de nuevo en un momento."}

    _archivo_sms_por_numero[celular] = ahora
    _archivo_sms_por_remitente[remitente_id] = recientes + [ahora]
    _registrar_contacto_saliente(celular, "archivo", remitente_id, rol=rol, detalle=nombre_archivo or "archivo",
                                 envio_archivo_id=envio_id)
    logger.info("Archivo por SMS enviado por usuario %s a ***%s (envío %s)", remitente_id, celular[-3:], envio_id)
    return {"ok": True, "motivo": None}


_SQL_TEL_9 = r"right(regexp_replace(COALESCE({}, ''), '\D', '', 'g'), 9)"


def _sesion_de_celular(cur, celular: str, sesion_navegador: str | None) -> tuple:
    """(usuario_id, sesion_token) para quien abre un enlace que le enviamos por SMS a `celular` (enlace directo o
    archivo). Abrirlo prueba que tiene ese celular, así que:
      1) si este navegador ya tiene la sesión de ESE celular, se usa esa;
      2) si no, la sesión más reciente de ese celular: la de un cliente con ese número en su ficha o que lo dio en
         alguna conversación (aunque antes haya escrito desde otro dispositivo). Una sesión del navegador SIN
         celular (cualquiera que abrió la web tiene una, aunque nunca escribió) no gana a la de su número;
      3) si ese celular nunca nos escribió: la sesión sin celular del navegador, o una nueva.
    Después se completan en la ficha el nombre y el DNI de la última vez que escribió con ese celular, para que la
    asesora lo vea con sus datos y no como "Usuario N"."""
    nueve = celular[-9:]
    del_navegador = None
    if sesion_navegador:
        cur.execute("SELECT id, telefono, sesion_token FROM usuarios_webchat WHERE sesion_token = %s",
                    (sesion_navegador[:100],))
        u = cur.fetchone()
        if u and u[1] and _normalizar_celular_pe(u[1]) == celular:
            _completar_datos_de_celular(cur, u[0], nueve)
            return u[0], u[2]
        if u and not u[1]:
            del_navegador = (u[0], u[2])
    cur.execute(
        f"""SELECT u.id, u.sesion_token FROM usuarios_webchat u
            WHERE u.sesion_token IS NOT NULL
              AND ({_SQL_TEL_9.format('u.telefono')} = %s
                   OR u.id IN (SELECT c.usuario_id FROM conversaciones c
                               WHERE {_SQL_TEL_9.format("c.variables_sesion->>'CELULAR'")} = %s))
            ORDER BY u.ultima_actividad DESC NULLS LAST, u.id DESC LIMIT 1""", (nueve, nueve))
    elegido = cur.fetchone() or del_navegador
    if elegido is None:
        sesion = str(uuid.uuid4())
        cur.execute("INSERT INTO usuarios_webchat (sesion_token, creado_en, ultima_actividad) VALUES (%s, %s, %s) RETURNING id",
                    (sesion, datetime.now(LIMA_TZ), datetime.now(LIMA_TZ)))
        elegido = (cur.fetchone()[0], sesion)
    _completar_datos_de_celular(cur, elegido[0], nueve)
    return elegido[0], elegido[1]


def _completar_datos_de_celular(cur, usuario_id: int, nueve: str):
    """Si la ficha no tiene nombre o DNI, los toma de la última conversación con ese celular (de la ficha o de lo que
    capturó el bot en la conversación). No pisa datos que ya tenga."""
    tel = _SQL_TEL_9.format("COALESCE(NULLIF(u.telefono, ''), c.variables_sesion->>'CELULAR')")
    nombre = "COALESCE(NULLIF(u.nombre, ''), c.variables_sesion->>'NOMBRE_USUARIO', '')"
    dni = r"regexp_replace(COALESCE(NULLIF(u.dni, ''), c.variables_sesion->>'DNI', ''), '\D', '', 'g')"
    cur.execute(
        f"""SELECT NULLIF({nombre}, ''), NULLIF({dni}, '')
            FROM conversaciones c JOIN usuarios_webchat u ON u.id = c.usuario_id
            WHERE {tel} = %s AND ({nombre} <> '' OR {dni} <> '')
            ORDER BY c.iniciado_en DESC NULLS LAST LIMIT 1""", (nueve,))
    fila = cur.fetchone()
    if fila:
        cur.execute("""UPDATE usuarios_webchat SET nombre = COALESCE(NULLIF(nombre, ''), %s),
                                                   dni = COALESCE(NULLIF(dni, ''), %s)
                       WHERE id = %s""", (fila[0], fila[1], usuario_id))


class CanjearArchivoSms(BaseModel):
    token: str
    sesion_token: str | None = None


@app.post("/widget/archivo-enlace/canjear")
def canjear_archivo_sms(datos: CanjearArchivoSms):
    """El cliente abre el enlace del SMS: se canjea el token (un solo uso) y se le entrega la sesión
    del webchat de ESE celular. El archivo se muestra al conectarse el chat (ver _entregar_archivos_pendientes)."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE envios_archivo SET canjeado_en = %s
                   WHERE token = %s AND canjeado_en IS NULL AND expira_en > %s
                   RETURNING id, celular""",
                (datetime.now(LIMA_TZ), (datos.token or "")[:64], datetime.now(LIMA_TZ)),
            )
            fila = cur.fetchone()
            if not fila:
                conn.commit()
                raise HTTPException(status_code=410, detail="El enlace venció o ya se usó")
            envio_id, celular = fila

            usuario_id, sesion = _sesion_de_celular(cur, celular, datos.sesion_token)
            # Recibió el SMS en este celular = celular comprobado.
            cur.execute("UPDATE usuarios_webchat SET telefono = %s WHERE id = %s AND COALESCE(telefono, '') = ''",
                        (celular, usuario_id))
            try:
                cur.execute("SAVEPOINT sp_verif")
                cur.execute("UPDATE usuarios_webchat SET verificado_en = %s WHERE id = %s AND verificado_en IS NULL",
                            (datetime.now(LIMA_TZ), usuario_id))
            except Exception:
                cur.execute("ROLLBACK TO SAVEPOINT sp_verif")
            cur.execute("UPDATE envios_archivo SET usuario_id = %s WHERE id = %s", (usuario_id, envio_id))
        conn.commit()
        return {"sesion_token": sesion}
    except HTTPException:
        raise
    except Exception:
        conn.rollback()
        logger.exception("Error canjeando el enlace de archivo")
        raise HTTPException(status_code=500, detail="No se pudo abrir el archivo")
    finally:
        release_connection(conn)


class CanjearEnlaceDirecto(BaseModel):
    token: str
    sesion_token: str | None = None


@app.post("/widget/enlace-directo/canjear")
def canjear_enlace_directo(datos: CanjearEnlaceDirecto):
    """El cliente abre el SMS con enlace directo (?ad=): se canjea el token (un solo uso) y se le entrega la
    sesión del webchat de ESE celular. Al conectarse el chat, ws_widget lo deriva a la campaña/asesor elegido."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE enlaces_directos SET canjeado_en = %s
                   WHERE token = %s AND canjeado_en IS NULL AND expira_en > %s
                   RETURNING id, celular""",
                (datetime.now(LIMA_TZ), (datos.token or "")[:64], datetime.now(LIMA_TZ)),
            )
            fila = cur.fetchone()
            if not fila:
                conn.commit()
                raise HTTPException(status_code=410, detail="El enlace venció o ya se usó")
            envio_id, celular = fila

            usuario_id, sesion = _sesion_de_celular(cur, celular, datos.sesion_token)
            cur.execute("UPDATE usuarios_webchat SET telefono = %s WHERE id = %s AND COALESCE(telefono, '') = ''",
                        (celular, usuario_id))
            try:
                cur.execute("SAVEPOINT sp_verif")
                cur.execute("UPDATE usuarios_webchat SET verificado_en = %s WHERE id = %s AND verificado_en IS NULL",
                            (datetime.now(LIMA_TZ), usuario_id))
            except Exception:
                cur.execute("ROLLBACK TO SAVEPOINT sp_verif")
            cur.execute("UPDATE enlaces_directos SET usuario_id = %s WHERE id = %s", (usuario_id, envio_id))
        conn.commit()
        return {"sesion_token": sesion}
    except HTTPException:
        raise
    except Exception:
        conn.rollback()
        logger.exception("Error canjeando el enlace directo")
        raise HTTPException(status_code=500, detail="No se pudo abrir el enlace")
    finally:
        release_connection(conn)


TEXTO_ENLACE_DIRECTO_CONECTANDO = "Te estamos comunicando con un asesor de *{campana}*. Un momento, por favor 🙌"


def _guardar_mensaje_bot_texto(conversacion_id: int, texto: str):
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


def _poner_en_cola_directo(conversacion_id: int, campana_id: int) -> bool:
    """Deja la conversación en la cola de la campaña elegida (si aún no la atiende un asesor)."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE conversaciones SET estado = 'en_cola', campana_id = %s, nodo_actual = NULL, entrada_cola = %s
                   WHERE id = %s AND estado IN ('bot', 'en_cola')""",
                (campana_id, datetime.now(LIMA_TZ), conversacion_id),
            )
            ok = cur.rowcount > 0
        conn.commit()
        return ok
    finally:
        release_connection(conn)


async def _decidir_enlace_directo(conversacion_id: int, estado_actual: str, es_nueva: bool, websocket: WebSocket):
    """Revisa si el cliente llegó por un SMS con enlace directo. Devuelve (modo, datos):
    (None, None) -> flujo normal; ("fuera", d) -> fuera de horario; ("directo", d) -> derivar a la campaña/asesor.
    El mensaje de fuera de horario se guarda aquí (y se muestra en vivo si la conversación es nueva)."""
    d = await asyncio.to_thread(enlaces_directos.tomar_pendiente, conversacion_id)
    if not d:
        return None, None
    if estado_actual == "asignada":
        await asyncio.to_thread(enlaces_directos.registrar_resultado, d["id"], "ya_atendido")
        return None, None
    try:
        hor = await asyncio.to_thread(validar_horario_consultas, {"campana_codigo": d["campana_codigo"]}, {})
        resp = hor.get("response") or {}
        fuera = bool(resp.get("outOfTime"))
        texto_fuera = resp.get("messageOutOfTime") or "En este momento estamos fuera de horario de atención."
    except Exception:
        logger.exception("No se pudo validar el horario de la campaña %s", d["campana_codigo"])
        fuera, texto_fuera = False, ""
    if fuera:
        await asyncio.to_thread(_guardar_mensaje_bot_texto, conversacion_id, texto_fuera)
        if es_nueva:
            await websocket.send_json({"type": "mensaje_bot", "payload": {"texto": texto_fuera}})
        await asyncio.to_thread(enlaces_directos.registrar_resultado, d["id"], "fuera_horario")
        return "fuera", d
    return "directo", d


async def _derivar_enlace_directo(conversacion_id: int, d: dict, es_nueva: bool, websocket: WebSocket):
    """Pone la conversación en la campaña elegida y la asigna: primero al asesor elegido (si está disponible),
    luego a otro de la MISMA campaña, y si nadie está disponible queda en cola con el aviso habitual."""
    if es_nueva:
        texto = TEXTO_ENLACE_DIRECTO_CONECTANDO.replace("{campana}", d["campana_nombre"])
        await asyncio.to_thread(_guardar_mensaje_bot_texto, conversacion_id, texto)
        await websocket.send_json({"type": "mensaje_bot", "payload": {"texto": texto}})
    if not await asyncio.to_thread(_poner_en_cola_directo, conversacion_id, d["campana_id"]):
        return
    await websocket.send_json({"type": "en_cola", "payload": {}})
    resultado = "en_cola"
    if d.get("asesor_id"):
        r = await asignacion.asignar_manual(conversacion_id, d["asesor_id"], manager)
        if r.get("ok"):
            resultado = "asignado_directo"
    if resultado == "en_cola":
        asignado = await asignacion.intentar_asignar_conversacion(conversacion_id, manager)
        if asignado is not None:
            resultado = "asignado_otro" if d.get("asesor_id") else "asignado_directo"
        else:
            texto = (await asyncio.to_thread(supervisor.obtener_configuracion, "mensaje_en_cola_guardado")
                     or MENSAJES_AUTOMATICOS["mensaje_en_cola_guardado"]["default"])
            await websocket.send_json({"type": "aviso_cola", "payload": {"texto": texto}})
    await asyncio.to_thread(enlaces_directos.registrar_resultado, d["id"], resultado)


# ---------------------------------------------------------------------------
# Estado de la solicitud (botón "📦 Estado" del asesor): avisos de avance al cliente, también después de cerrar
# la conversación (despachado, entregado...). Quedan en solicitud_estados (migracion_mejoras_satisfaccion.sql).
# ---------------------------------------------------------------------------
ESTADOS_SOLICITUD = [  # (código, etiqueta del botón)
    ("coordinacion", "💊 En coordinación"), ("contacto", "📞 La farmacia te contactará"),
    ("despachado", "🚚 Despachado"), ("entregado", "✅ Entregado"),
]
_ETIQUETA_ESTADO = dict(ESTADOS_SOLICITUD)
ESTADO_BANDEJA_DIAS = 7


def _texto_estado_solicitud(codigo: str) -> str:
    clave = f"estado_solicitud_{codigo}"
    return ((supervisor.obtener_configuracion(clave) or "").strip()
            or MENSAJES_AUTOMATICOS[clave]["default"])


def _conversacion_del_asesor(conversacion_id, asesor_id: int) -> str | None:
    """Estado de la conversación si la atiende o la atendió este asesor; None si no es suya."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT estado FROM conversaciones WHERE id = %s AND asesor_id = %s",
                        (int(conversacion_id), asesor_id))
            fila = cur.fetchone()
        conn.rollback()
    finally:
        release_connection(conn)
    return fila[0] if fila else None


def _registrar_estado_solicitud(conversacion_id: int, codigo: str, asesor_id: int, mensaje_id: int):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""INSERT INTO solicitud_estados (conversacion_id, estado, asesor_id, mensaje_id, creado_en)
                           VALUES (%s, %s, %s, %s, %s)""",
                        (conversacion_id, codigo, asesor_id, mensaje_id, datetime.now(LIMA_TZ)))
        conn.commit()
    except Exception:  # noqa: BLE001
        conn.rollback()
        logger.warning("No se pudo registrar el estado de la solicitud (¿falta migracion_mejoras_satisfaccion.sql?)",
                       exc_info=True)
    finally:
        release_connection(conn)


def _bandeja_estados(asesor_id: int) -> list:
    """Solicitudes del asesor con estado enviado en los últimos días que aún no llegan a "entregado"."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            try:
                cur.execute(
                    """SELECT * FROM (
                         SELECT DISTINCT ON (s.conversacion_id) s.conversacion_id, s.estado AS estado_sol, s.creado_en,
                                c.estado AS estado_conv,
                                COALESCE(NULLIF(u.nombre, ''), c.variables_sesion->>'NOMBRE_USUARIO', '') AS cliente
                         FROM solicitud_estados s
                         JOIN conversaciones c ON c.id = s.conversacion_id
                         JOIN usuarios_webchat u ON u.id = c.usuario_id
                         WHERE s.asesor_id = %s AND s.creado_en > %s
                         ORDER BY s.conversacion_id, s.creado_en DESC) x
                       WHERE x.estado_sol <> 'entregado' ORDER BY x.creado_en DESC LIMIT 60""",
                    (asesor_id, datetime.now(LIMA_TZ) - timedelta(days=ESTADO_BANDEJA_DIAS)))
                filas = cur.fetchall()
            except Exception:  # noqa: BLE001
                logger.warning("No se pudo leer la bandeja de estados de solicitud", exc_info=True)
                filas = []
        conn.rollback()
    finally:
        release_connection(conn)
    return [{"conversacion_id": cid, "estado": e, "etiqueta": _ETIQUETA_ESTADO.get(e, e),
             "fecha": f.astimezone(LIMA_TZ).strftime("%d/%m %H:%M"), "abierta": ce == "asignada", "cliente": n}
            for cid, e, f, ce, n in filas]


async def _estado_solicitud_asesor(tipo: str, payload: dict, asesor_id: int) -> dict:
    estados = [{"codigo": c, "etiqueta": e, "texto": _texto_estado_solicitud(c)} for c, e in ESTADOS_SOLICITUD]
    if tipo == "estado_solicitud_enviar":
        codigo = payload.get("estado")
        cid = payload.get("conversacion_id")
        if codigo not in _ETIQUETA_ESTADO or not str(cid or "").isdigit():
            return {"ok": False, "motivo": "Datos incompletos.", "estados": estados}
        cid = int(cid)
        estado_conv = await asyncio.to_thread(_conversacion_del_asesor, cid, asesor_id)
        if estado_conv is None:
            return {"ok": False, "motivo": "Solo puedes enviar el estado de conversaciones que atendiste.",
                    "estados": estados, "bandeja": await asyncio.to_thread(_bandeja_estados, asesor_id)}
        texto = _texto_estado_solicitud(codigo)
        mensaje_id = await asyncio.to_thread(_guardar_mensaje_asesor, cid, texto, "asesor", asesor_id)
        await asyncio.to_thread(_registrar_estado_solicitud, cid, codigo, asesor_id, mensaje_id)
        if estado_conv == "asignada":
            # Abierta: como cualquier respuesta del asesor (push al instante y SMS a los 3 min si no la lee).
            await manager.enviar_a_widget(cid, {"type": "mensaje_asesor", "payload": {
                "texto": texto, "asesor_nombre": await asyncio.to_thread(_nombre_display, asesor_id),
                "mensaje_id": mensaje_id, "respondido_a": None}})
            await manager.notificar_escuchas(cid, {"type": "mensaje_conversacion", "payload": {
                "conversacion_id": cid, "emisor_tipo": "asesor", "texto": texto, "mensaje_id": mensaje_id}})
        else:
            # Cerrada: el cliente ya no está en esa conversación; se le avisa por push o SMS con el texto.
            _tarea_de_fondo(asyncio.to_thread(_avisar_por_fuera, cid, texto, None, "estado_solicitud"))
        return {"ok": True, "conversacion_id": cid, "texto": texto, "mensaje_id": mensaje_id,
                "abierta": estado_conv == "asignada", "estados": estados,
                "bandeja": await asyncio.to_thread(_bandeja_estados, asesor_id)}
    return {"ok": True, "estados": estados, "bandeja": await asyncio.to_thread(_bandeja_estados, asesor_id)}


# ---------------------------------------------------------------------------
# Retomar la consulta anterior: si el cliente vuelve dentro de las 24 h del cierre (con un asesor), se le ofrece
# continuar: salta el menú, entra a la cola de la MISMA campaña y se asigna al mismo asesor si está disponible.
# ---------------------------------------------------------------------------
RETOMAR_HORAS = 24


def _retomable(conversacion_id: int) -> dict | None:
    """Última conversación del mismo cliente (mismo navegador o mismo celular verificado) cerrada por un asesor o
    supervisor en las últimas RETOMAR_HORAS, si la actual sigue en el bot. No se ofrece si esa conversación fue un
    "Pase de atención" (campaña con código que empieza por pases_)."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT c2.id, c2.campana_id, cam.codigo, cam.nombre, c2.asesor_id, COALESCE(a.nombre_display, ''),
                          c2.cerrado_en
                   FROM conversaciones c
                   JOIN usuarios_webchat u ON u.id = c.usuario_id
                   JOIN conversaciones c2 ON c2.id <> c.id
                   JOIN usuarios_webchat u2 ON u2.id = c2.usuario_id
                   JOIN campanas cam ON cam.id = c2.campana_id
                   LEFT JOIN asesores a ON a.id = c2.asesor_id
                   WHERE c.id = %s AND c.estado = 'bot'
                     AND (c2.usuario_id = c.usuario_id
                          OR (NULLIF(u.telefono, '') IS NOT NULL AND u2.telefono = u.telefono))
                     AND c2.estado = 'cerrada' AND c2.cerrado_por IN ('asesor', 'supervisor')
                     AND c2.asesor_id IS NOT NULL AND c2.cerrado_en > %s
                     AND LEFT(cam.codigo, 7) <> 'pases_'
                   ORDER BY c2.cerrado_en DESC LIMIT 1""",
                (conversacion_id, datetime.now(LIMA_TZ) - timedelta(hours=RETOMAR_HORAS)))
            fila = cur.fetchone()
        conn.rollback()
    finally:
        release_connection(conn)
    if not fila:
        return None
    return {"anterior_id": fila[0], "campana_id": fila[1], "campana_codigo": fila[2], "campana_nombre": fila[3],
            "asesor_id": fila[4], "asesor": (fila[5] or "").split()[0] if fila[5] else "", "cerrado_en": fila[6]}


def _marcar_retomada(conversacion_id: int, anterior_id: int):
    """Métrica: de qué conversación viene (migracion_mejoras_satisfaccion.sql). Si falta la columna, no pasa nada."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE conversaciones SET retomada_de = %s WHERE id = %s", (anterior_id, conversacion_id))
        conn.commit()
    except Exception:  # noqa: BLE001
        conn.rollback()
    finally:
        release_connection(conn)


async def _ofrecer_retomar(conversacion_id: int, websocket: WebSocket):
    try:
        r = await asyncio.to_thread(_retomable, conversacion_id)
    except Exception:  # noqa: BLE001
        logger.warning("No se pudo revisar si la conversación %s puede retomarse", conversacion_id, exc_info=True)
        return
    if not r:
        return
    minutos = max(1, int((datetime.now(LIMA_TZ) - r["cerrado_en"]).total_seconds() // 60))
    await websocket.send_json({"type": "retomar_disponible", "payload": {
        "anterior_id": r["anterior_id"], "campana": r["campana_nombre"], "asesor": r["asesor"], "hace_min": minutos}})


async def _retomar_conversacion(conversacion_id: int, anterior_id, websocket: WebSocket):
    r = await asyncio.to_thread(_retomable, conversacion_id)
    if not r or str(r["anterior_id"]) != str(anterior_id):
        texto = "Esa consulta ya no se puede retomar desde aquí. Elige una opción del menú y te ayudamos 🙌"
        await websocket.send_json({"type": "mensaje_bot", "payload": {"texto": texto}})
        return
    try:
        hor = await asyncio.to_thread(validar_horario_consultas, {"campana_codigo": r["campana_codigo"]}, {})
        resp = hor.get("response") or {}
        if resp.get("outOfTime"):
            texto = resp.get("messageOutOfTime") or "En este momento estamos fuera de horario de atención."
            await asyncio.to_thread(_guardar_mensaje_bot_texto, conversacion_id, texto)
            await websocket.send_json({"type": "mensaje_bot", "payload": {"texto": texto}})
            return
    except Exception:
        logger.exception("No se pudo validar el horario de la campaña %s", r["campana_codigo"])
    texto = f"↩️ Retomamos tu consulta anterior de *{r['campana_nombre']}* (conversación #{r['anterior_id']}). " \
            + (f"Te conectamos con {r['asesor']} si está disponible. Un momento, por favor 🙌" if r["asesor"]
               else "Un momento, por favor 🙌")
    await asyncio.to_thread(_guardar_mensaje_bot_texto, conversacion_id, texto)
    await websocket.send_json({"type": "mensaje_bot", "payload": {"texto": texto}})
    if not await asyncio.to_thread(_poner_en_cola_directo, conversacion_id, r["campana_id"]):
        return
    await asyncio.to_thread(_marcar_retomada, conversacion_id, r["anterior_id"])
    await websocket.send_json({"type": "en_cola", "payload": {}})
    asignado = (await asignacion.asignar_manual(conversacion_id, r["asesor_id"], manager)).get("ok")
    if not asignado:
        asignado = await asignacion.intentar_asignar_conversacion(conversacion_id, manager) is not None
    if not asignado:
        texto = (await asyncio.to_thread(supervisor.obtener_configuracion, "mensaje_en_cola_guardado")
                 or MENSAJES_AUTOMATICOS["mensaje_en_cola_guardado"]["default"])
        await websocket.send_json({"type": "aviso_cola", "payload": {"texto": texto}})
        await _enviar_espera(conversacion_id, websocket)
    logger.info("Conversación %s retoma la %s (%s)", conversacion_id, r["anterior_id"],
                "asignada" if asignado else "en cola")


async def _entregar_archivos_pendientes(conversacion_id: int, websocket: WebSocket):
    """Pone en la conversación (y en el widget) los archivos que el staff le envió por SMS a este
    cliente y que ya abrió desde su enlace. Se llama al conectarse el widget."""
    def _tomar():
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT e.id, e.ruta, e.enviado_por, e.rol_emisor
                       FROM envios_archivo e JOIN conversaciones c ON c.usuario_id = e.usuario_id
                       WHERE c.id = %s AND e.canjeado_en IS NOT NULL AND e.entregado_en IS NULL
                       ORDER BY e.id FOR UPDATE OF e SKIP LOCKED""",
                    (conversacion_id,),
                )
                filas = cur.fetchall()
                if filas:
                    cur.execute("UPDATE envios_archivo SET entregado_en = %s, conversacion_id = %s WHERE id = ANY(%s)",
                                (datetime.now(LIMA_TZ), conversacion_id, [f[0] for f in filas]))
            conn.commit()
            return filas
        except Exception:
            conn.rollback()
            logger.warning("No se pudieron consultar los archivos pendientes", exc_info=True)
            return []
        finally:
            release_connection(conn)

    for _, ruta, enviado_por, rol_emisor in await asyncio.to_thread(_tomar):
        texto = "📎 Aquí tienes el archivo que te enviamos:"
        await asyncio.to_thread(_guardar_mensaje_sistema, conversacion_id, texto)
        mensaje_id = await asyncio.to_thread(_guardar_mensaje_staff_archivo, conversacion_id, ruta, rol_emisor, enviado_por)
        await websocket.send_json({"type": "mensaje_bot", "payload": {"texto": texto}})
        await websocket.send_json({"type": "archivo_asesor", "payload": {"ruta": ruta, "asesor_nombre": "Sanitas", "mensaje_id": mensaje_id}})
        try:
            await manager.notificar_escuchas(conversacion_id, {
                "type": "mensaje_conversacion",
                "payload": {"conversacion_id": conversacion_id, "emisor_tipo": rol_emisor,
                            "texto": "📎 Archivo enviado por SMS", "ruta": ruta, "mensaje_id": mensaje_id}})
        except Exception:
            pass


def _enviar_sms_saliente(conversacion_id: int, remitente_id: int) -> dict:
    """Manda el SMS de "tienes un mensaje nuevo" al cliente de una
    conversación, con un enlace que lo lleva directo de vuelta a ESA
    conversación en el widget (retoma su sesión vía sesion_token en la URL,
    sin volver a pedirle celular/nombre) — es el reemplazo de los mensajes
    salientes de WhatsApp: un webchat no tiene push nativo, así que este SMS
    es lo que "toca" al cliente aunque haya cerrado la pestaña o el navegador
    entero. Lo puede disparar tanto un asesor como un supervisor.

    Queda registrado en supervisor_intervenciones (auditoría interna) — NO
    se guarda como un mensaje de la conversación, porque no tiene sentido
    mostrarle al cliente, dentro de su propio chat, un aviso sobre el SMS
    que le acaban de mandar a su propio celular.

    Devuelve {"ok": bool, "motivo": str | None}."""
    widget_url = (supervisor.obtener_configuracion("widget_url") or "").strip()
    if not widget_url:
        return {
            "ok": False,
            "motivo": 'Falta configurar la "URL pública donde vive el widget" en el Editor antes de poder mandar SMS salientes.',
        }

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT u.telefono, u.sesion_token
                   FROM conversaciones c JOIN usuarios_webchat u ON u.id = c.usuario_id
                   WHERE c.id = %s""",
                (conversacion_id,),
            )
            row = cur.fetchone()
    finally:
        release_connection(conn)

    if row is None:
        return {"ok": False, "motivo": "Conversación no encontrada."}
    telefono, sesion_token = row
    if not telefono:
        return {"ok": False, "motivo": "Este cliente no tiene un celular registrado."}

    link = _enlace_sms(f"wcs={sesion_token}", widget_url)
    plantilla = (
        supervisor.obtener_configuracion("mensaje_sms_saliente")
        or MENSAJES_AUTOMATICOS["mensaje_sms_saliente"]["default"]
    )
    mensaje = plantilla.replace("{{LINK}}", link)

    if not enviar_sms_danaconnect(telefono, mensaje, "aviso_manual", conversacion_id, remitente_id):
        return {"ok": False, "motivo": "Danaconnect no pudo enviar el SMS. Intenta de nuevo en un momento."}

    # El SMS ya salió: si el registro falla (20/11: la restricción de "tipo" no aceptaba 'sms_saliente', ver
    # migracion_sms_saliente.sql), igual se responde OK; si no, el asesor reintenta y el cliente recibe dos SMS.
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO supervisor_intervenciones (conversacion_id, supervisor_id, tipo, creado_en)
                   VALUES (%s, %s, 'sms_saliente', %s)""",
                (conversacion_id, remitente_id, datetime.now(LIMA_TZ)),
            )
        conn.commit()
    except Exception:  # noqa: BLE001
        conn.rollback()
        logger.exception("SMS saliente enviado (conversación %s) pero no se pudo registrar", conversacion_id)
    finally:
        release_connection(conn)

    return {"ok": True, "motivo": None}


def _nombre_display(asesor_id: int) -> str:
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT nombre_display FROM asesores WHERE id = %s", (asesor_id,))
            return cur.fetchone()[0]
    finally:
        release_connection(conn)


class LoginRequest(BaseModel):
    usuario: str
    password: str
    activar_2fa: bool = False   # la persona pidió configurar su verificación en dos pasos


@app.post("/login")
def login(datos: LoginRequest):
    espera = auth.segundos_bloqueo_restante(datos.usuario)
    if espera > 0:
        raise HTTPException(
            status_code=429,
            detail=f"Demasiados intentos fallidos. Intenta de nuevo en {max(1, espera // 60)} minuto(s).",
        )

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, password_hash, nombre_display, rol FROM asesores WHERE usuario = %s AND activo = TRUE",
                (datos.usuario,),
            )
            row = cur.fetchone()
    finally:
        release_connection(conn)

    # Si el usuario no existe, igual se corre bcrypt contra un hash cualquiera
    # (auth.HASH_DUMMY) — así la respuesta tarda aproximadamente lo mismo que
    # cuando el usuario sí existe pero la contraseña es incorrecta, y no se
    # puede usar el tiempo de respuesta para adivinar qué usuarios existen.
    hash_a_comparar = row[1] if row else auth.HASH_DUMMY
    password_ok = auth.verify_password(datos.password, hash_a_comparar)

    if row is None or not password_ok:
        auth.registrar_intento_fallido(datos.usuario)
        raise HTTPException(status_code=401, detail="Usuario o contraseña incorrectos")

    asesor_id, _, nombre_display, rol = row

    # Verificación en dos pasos. Mientras falte el segundo paso NO se borran los
    # fallos acumulados (si no, quien conoce la contraseña podría probar códigos sin límite).
    estado_2fa = totp.obtener_estado(asesor_id)
    if estado_2fa["disponible"]:
        if estado_2fa["activo"]:
            return {"requiere_2fa": True, "pre_token": auth.crear_token_pre2fa(asesor_id, "verificar")}
        if datos.activar_2fa or _dosfa_obligatorio_para(rol):
            return {"requiere_enrolar": True, "pre_token": auth.crear_token_pre2fa(asesor_id, "enrolar"),
                    "obligatorio": _dosfa_obligatorio_para(rol)}

    return _sesion_completa(datos.usuario, asesor_id, nombre_display, rol)


def _sesion_completa(usuario: str, asesor_id: int, nombre_display: str, rol: str) -> dict:
    auth.registrar_login_exitoso(usuario)
    return {"token": auth.crear_token(asesor_id), "asesor_id": asesor_id,
            "nombre_display": nombre_display, "rol": rol}


def _dosfa_obligatorio_para(rol: str) -> bool:
    """Política en configuracion_global['dosfa_obligatorio']: 'no' | 'supervisor' | 'todos'."""
    try:
        politica = (supervisor.obtener_configuracion("dosfa_obligatorio") or "no").strip().lower()
    except Exception:
        return False
    if politica == "todos":
        return True
    return politica == "supervisor" and rol in ("supervisor", "editor")


# ---------------------------------------------------------------- 2FA (TOTP)
class Dosfa(BaseModel):
    pre_token: str
    codigo: str = ""


def _dosfa_contexto(pre_token: str, fase_esperada: str):
    """Valida el token intermedio y el bloqueo; devuelve (asesor_id, usuario, nombre, rol)."""
    dec = auth.decodificar_pre2fa(pre_token)
    if dec is None or dec[1] != fase_esperada:
        raise HTTPException(status_code=401, detail="La sesión de verificación venció. Ingresa de nuevo.")
    asesor_id = dec[0]
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT usuario, nombre_display, rol FROM asesores WHERE id = %s AND activo = TRUE",
                        (asesor_id,))
            fila = cur.fetchone()
    finally:
        release_connection(conn)
    if not fila:
        raise HTTPException(status_code=401, detail="La sesión de verificación venció. Ingresa de nuevo.")
    espera = auth.segundos_bloqueo_restante(fila[0])
    if espera > 0:
        raise HTTPException(status_code=429, detail=f"Demasiados intentos fallidos. Intenta de nuevo en {max(1, espera // 60)} minuto(s).")
    return asesor_id, fila[0], fila[1], fila[2]


@app.post("/auth/2fa/verificar")
def dosfa_verificar(datos: Dosfa):
    asesor_id, usuario, nombre, rol = _dosfa_contexto(datos.pre_token, "verificar")
    estado = totp.obtener_estado(asesor_id)
    codigo = (datos.codigo or "").strip()
    ok = False
    if estado["activo"]:
        paso = totp.verificar_codigo(estado["secreto"], codigo, estado["ultimo_paso"])
        if paso is not None:
            ok = totp.marcar_paso(asesor_id, paso)
        elif len(codigo.replace("-", "").replace(" ", "")) == 10:
            ok = totp.consumir_respaldo(asesor_id, codigo)
    if not ok:
        auth.registrar_intento_fallido(usuario)
        raise HTTPException(status_code=401, detail="Código incorrecto o ya usado")
    return _sesion_completa(usuario, asesor_id, nombre, rol)


@app.post("/auth/2fa/iniciar")
def dosfa_iniciar(datos: Dosfa):
    """Genera el secreto y el QR para vincular la app autenticadora (aún sin activar)."""
    asesor_id, usuario, _, _ = _dosfa_contexto(datos.pre_token, "enrolar")
    secreto = totp.generar_secreto()
    totp.guardar_pendiente(asesor_id, secreto)
    uri = totp.uri_otpauth(secreto, usuario)
    return {"secreto": secreto, "uri": uri, "qr": totp.qr_data_uri(uri)}


@app.post("/auth/2fa/activar")
def dosfa_activar(datos: Dosfa):
    asesor_id, usuario, nombre, rol = _dosfa_contexto(datos.pre_token, "enrolar")
    estado = totp.obtener_estado(asesor_id)
    if not estado["secreto"] or estado["activo"]:
        raise HTTPException(status_code=409, detail="Primero genera el código QR")
    paso = totp.verificar_codigo(estado["secreto"], datos.codigo)
    if paso is None:
        auth.registrar_intento_fallido(usuario)
        raise HTTPException(status_code=401, detail="Código incorrecto. Revisa la hora de tu celular.")
    codigos = totp.activar(asesor_id, paso)
    sesion = _sesion_completa(usuario, asesor_id, nombre, rol)
    sesion["codigos_respaldo"] = codigos
    return sesion


@app.get("/staff/token-archivo")
def token_archivo_staff(authorization: str | None = Header(None)):
    """
    Para las consolas de asesor/supervisor: entrega un token de solo 5 minutos
    para armar los links de /archivo-receta y /conversacion-pdf (que van en
    una URL, a diferencia del token de sesión de 12h que va en el header
    Authorization). Cualquier cuenta de staff activa puede pedirlo — es el
    mismo criterio que ya usan esos dos endpoints al recibir el token.
    """
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Falta el token")
    asesor_id = auth.decodificar_token(authorization[len("Bearer "):])
    if asesor_id is None or _obtener_rol(asesor_id) is None:
        raise HTTPException(status_code=401, detail="Token inválido o expirado")
    return {"token": auth.crear_token_archivo(asesor_id)}


def _obtener_rol(asesor_id: int) -> str | None:
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT rol FROM asesores WHERE id = %s AND activo = TRUE", (asesor_id,))
            row = cur.fetchone()
            return row[0] if row else None
    finally:
        release_connection(conn)


def _verificar_editor(authorization: str | None) -> int:
    """Valida 'Authorization: Bearer <token>' y exige rol 'editor' o 'supervisor'
    (los supervisores también pueden editar contenido). Consulta el rol actual
    en la base en cada llamada — así un cambio de rol aplica al instante."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Falta el token")
    token = authorization[len("Bearer "):]
    asesor_id = auth.decodificar_token(token)
    if asesor_id is None:
        raise HTTPException(status_code=401, detail="Token inválido o expirado")
    rol = _obtener_rol(asesor_id)
    if rol not in ("editor", "supervisor"):
        raise HTTPException(status_code=403, detail="No tienes permiso para editar contenido")
    return asesor_id


def _verificar_supervisor_maximo(authorization: str | None) -> int:
    """Solo el supervisor máximo (sin "Ver como"): seguimiento de la encuesta, que manda SMS a clientes."""
    asesor_id = _verificar_supervisor(authorization)
    if supervisor.obtener_alcance(asesor_id, True) is not None:
        raise HTTPException(status_code=403, detail="Solo el supervisor máximo puede usar el seguimiento de la encuesta")
    return asesor_id


def _verificar_supervisor(authorization: str | None) -> int:
    """Como _verificar_editor, pero SOLO rol 'supervisor' (el reporte incluye datos de clientes)."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Falta el token")
    asesor_id = auth.decodificar_token(authorization[len("Bearer "):])
    if asesor_id is None:
        raise HTTPException(status_code=401, detail="Token inválido o expirado")
    if _obtener_rol(asesor_id) != "supervisor":
        raise HTTPException(status_code=403, detail="Solo un supervisor puede descargar este reporte")
    return asesor_id


@app.get("/supervisor/reporte-opciones")
def opciones_reporte_conversaciones(authorization: str | None = Header(None)):
    """Asesores y campañas para los filtros del reporte de conversaciones."""
    alcance = supervisor.obtener_alcance(_verificar_supervisor(authorization))
    asesores = [{"id": a["asesor_id"], "nombre": a["nombre_display"] or a["nombre"], "activo": a["activo"],
                 "campana_ids": a["campana_ids"]}
                for a in supervisor.listar_asesores_admin() if a["rol"] != "editor"]
    campanas = supervisor.obtener_campanas()
    if alcance is not None:
        asesores = [a for a in asesores if set(a["campana_ids"]) & set(alcance["ids"])]
        campanas = [c for c in campanas if c["id"] in alcance["ids"]]
    for a in asesores:
        a.pop("campana_ids", None)
    return {"asesores": asesores, "campanas": campanas}


@app.get("/supervisor/reporte-conversaciones")
def reporte_conversaciones(rango: str = "hoy", desde: str | None = None, hasta: str | None = None,
                           asesor_id: int | None = None, campana_id: int | None = None,
                           incluir_bot: bool = False, transcripcion: bool = True,
                           authorization: str | None = Header(None)):
    """Excel de conversaciones por asesor para auditoría de calidad (ver reportes.py)."""
    supervisor_id = _verificar_supervisor(authorization)
    alcance = supervisor.obtener_alcance(supervisor_id)
    campanas_reporte = supervisor.campanas_efectivas(alcance, campana_id)
    if alcance is not None and asesor_id and not supervisor.asesor_en_alcance(asesor_id, alcance):
        raise HTTPException(status_code=403, detail="Ese asesor no atiende ninguna de tus campañas")
    try:
        d1, d2, etiqueta = reportes.resolver_rango(rango, desde, hasta)
        contenido = reportes.generar_reporte(
            d1, d2, etiqueta, _nombre_display(supervisor_id), asesor_id=asesor_id, campana_id=campana_id,
            incluir_solo_bot=incluir_bot, incluir_transcripcion=transcripcion,
            campana_ids=campanas_reporte if alcance is not None else None)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    nombre = f"reporte_conversaciones_{d1.isoformat()}_a_{d2.isoformat()}.xlsx"
    return Response(
        content=contenido,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{nombre}"', "Cache-Control": "no-store"},
    )


# ---------------------------------------------------------------------------
# Línea Preferente: contactos aprobados (supervisores con la campaña linea_preferente, o el máximo)
# ---------------------------------------------------------------------------
class ContactoPreferente(BaseModel):
    id: int | None = None
    celular: str
    nombre: str
    tipo: str
    empresa: str | None = None
    cargo: str | None = None
    notas: str | None = None
    activo: bool = True


def _verificar_admin_preferente(authorization: str | None) -> int:
    supervisor_id = _verificar_supervisor(authorization)
    if not linea_preferente.puede_administrar(supervisor.obtener_alcance(supervisor_id)):
        raise HTTPException(status_code=403, detail="La Línea Preferente no está entre tus campañas")
    return supervisor_id


@app.get("/supervisor/linea-preferente")
def lp_listar(authorization: str | None = Header(None)):
    _verificar_admin_preferente(authorization)
    try:
        contactos = linea_preferente.listar()
    except Exception:  # noqa: BLE001
        logger.exception("Línea Preferente: no se pudo listar")
        raise HTTPException(status_code=503, detail="Falta ejecutar migracion_linea_preferente.sql en la base de datos.")
    return {"contactos": contactos, "tipos": linea_preferente.TIPOS, "url_app": f"{_URL_PUBLICA}/preferente"}


@app.post("/supervisor/linea-preferente")
def lp_guardar(datos: ContactoPreferente, authorization: str | None = Header(None)):
    supervisor_id = _verificar_admin_preferente(authorization)
    r = linea_preferente.guardar(datos.model_dump() if hasattr(datos, "model_dump") else datos.dict(), supervisor_id)
    if not r.get("ok"):
        raise HTTPException(status_code=400, detail=r.get("motivo") or "No se pudo guardar.")
    return r


@app.delete("/supervisor/linea-preferente/{contacto_id}")
def lp_eliminar(contacto_id: int, authorization: str | None = Header(None)):
    _verificar_admin_preferente(authorization)
    if not linea_preferente.eliminar(contacto_id):
        raise HTTPException(status_code=404, detail="El contacto ya no existe.")
    return {"ok": True}


@app.post("/supervisor/linea-preferente/{contacto_id}/sms")
def lp_enviar_sms(contacto_id: int, authorization: str | None = Header(None)):
    """SMS al contacto con el enlace para instalar la PWA de la Línea Preferente."""
    supervisor_id = _verificar_admin_preferente(authorization)
    c = linea_preferente.obtener(contacto_id)
    if not c:
        raise HTTPException(status_code=404, detail="El contacto ya no existe.")
    if not c["activo"]:
        raise HTTPException(status_code=400, detail="El contacto está desactivado.")
    plantilla = (supervisor.obtener_configuracion("mensaje_sms_linea_preferente")
                 or MENSAJES_AUTOMATICOS["mensaje_sms_linea_preferente"]["default"])
    link = f"{_URL_PUBLICA}/preferente"
    texto = plantilla.replace("{{LINK}}", link) if "{{LINK}}" in plantilla else f"{plantilla} {link}"
    if not enviar_sms_danaconnect("51" + c["celular"], texto, "linea_preferente", None, enviado_por=supervisor_id):
        raise HTTPException(status_code=502, detail="No se pudo enviar el SMS. Inténtalo de nuevo en un momento.")
    return {"ok": True}


# ===========================================================================
# Línea Preferente con GRUPOS (PWA /preferente tipo WhatsApp) — ver lp_grupos.py
# Brokers, RR.HH. y Postventa escriben en temas de su grupo; cada tema es una conversación de Sofi Desk.
# ===========================================================================
def _lp_contacto(authorization: str | None) -> dict:
    token = authorization[len("Bearer "):] if authorization and authorization.startswith("Bearer ") else None
    contacto = lp_grupos.leer_token(token)
    if not contacto:
        raise HTTPException(status_code=401, detail="Tu sesión venció. Vuelve a ingresar con tu celular.")
    return contacto


def _lp_sms(celular_51: str, texto: str, texto_registro: str | None = None) -> bool:
    return enviar_sms_danaconnect(celular_51, texto, "otp", None, texto_registro=texto_registro)


def _sin_tildes_sms(texto: str) -> str:
    """Los SMS sin tildes ni emojis admiten 160 caracteres (alfabeto GSM)."""
    import unicodedata
    t = unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", t).strip()


def _lp_sms_invitacion(celular_9: str, grupo: str, quien: str | None, asesor_id: int | None = None) -> bool:
    link = f"{_URL_PUBLICA}/preferente"
    de = f"{_sin_tildes_sms(quien)} te agrego" if quien else "Te agregaron"
    texto = f"Sanitas: {de} al grupo {_sin_tildes_sms(grupo)[:40]} de la Linea Preferente. Ingresa e instala el app: {link}"
    return enviar_sms_danaconnect("51" + celular_9, texto, "linea_preferente", None, enviado_por=asesor_id)


async def _lp_difundir(grupo_id: int, evento: dict, excluir: int | None = None):
    """A los miembros del grupo conectados a la PWA, en esta instancia y (por el bus) en las demás."""
    await lp_grupos.HUB.a_grupo_local(grupo_id, evento, excluir)
    bus.publicar("lpg", grupo_id, evento, excluir=excluir)


def _lp_push_sync(tema_id: int, autor: str, excluir_contacto: int | None):
    try:
        for contacto_id, usuario_id in lp_grupos.participantes_push(tema_id, excluir_contacto):
            if lp_grupos.HUB.conectado(contacto_id):
                continue   # tiene la PWA abierta en esta instancia: ya lo ve en vivo
            push.avisar_usuario(usuario_id, "lp_mensaje", ctx={"asesor": autor})
    except Exception:  # noqa: BLE001
        logger.warning("Línea Preferente: no se pudo mandar el aviso push del tema %s", tema_id, exc_info=True)


def _lp_push(tema_id: int, autor: str, excluir_contacto: int | None = None):
    _tarea_de_fondo(asyncio.to_thread(_lp_push_sync, tema_id, autor, excluir_contacto))


async def _lp_evento_de_conversacion(tg: tuple, conversacion_id: int, evento: dict):
    """Lo que Sofi Desk le manda "al widget" de una conversación de tema (respuesta del asesor, asignación,
    cierre...) se convierte en un aviso al grupo: la PWA vuelve a pedir lo nuevo de ese tema."""
    tema_id, grupo_id = tg
    tipo = evento.get("type")
    if tipo == "conversacion_cerrada":
        await asyncio.to_thread(lp_grupos.registrar_cierre, conversacion_id)
    await _lp_difundir(grupo_id, {"type": "lp_tema", "payload": {"grupo_id": grupo_id, "tema_id": tema_id,
                                                                  "motivo": tipo}})
    if tipo in ("mensaje_asesor", "archivo_asesor"):
        _lp_push(tema_id, (evento.get("payload") or {}).get("asesor_nombre") or "El equipo de turno")


async def _lp_entregar(r: dict, contacto: dict):
    """Tras guardar un mensaje (o un tema nuevo) de un miembro: al asesor, a quien escucha y al grupo.
    El mensaje ya quedó guardado: si algo de la entrega falla, se registra y la PWA igual recibe "ok" (si no,
    el miembro reintentaría y duplicaría el tema o el mensaje)."""
    try:
        await _lp_entregar_sin_errores(r, contacto)
    except Exception:  # noqa: BLE001
        logger.exception("Línea Preferente: falló la entrega en vivo del tema %s (el mensaje sí se guardó)",
                         r.get("tema_id"))


async def _lp_entregar_sin_errores(r: dict, contacto: dict):
    conv = r["conversacion_id"]
    if r["nueva"]:
        await asyncio.to_thread(_registrar_origen, conv, "linea_preferente")
        try:
            await asignacion.intentar_asignar_conversacion(conv, manager)
        except Exception:  # noqa: BLE001 — queda en cola; el reintento periódico la asigna
            logger.exception("Línea Preferente: no se pudo asignar al instante la conversación %s", conv)
    else:
        asesor_id = r.get("asesor_id")
        if asesor_id and r.get("estado") == "asignada":
            if await asyncio.to_thread(_limpiar_pausa, conv):
                await manager.enviar_a_asesor(asesor_id, {"type": "conversacion_reactivada",
                                                          "payload": {"conversacion_id": conv}})
            if r.get("ruta"):
                await manager.enviar_a_asesor(asesor_id, {"type": "archivo_usuario", "payload": {
                    "conversacion_id": conv, "ruta": r["ruta"], "mensaje_id": r["mensaje_id"], "respondido_a": None}})
            else:
                await manager.enviar_a_asesor(asesor_id, {"type": "mensaje_usuario", "payload": {
                    "conversacion_id": conv, "texto": r["texto_asesor"], "mensaje_id": r["mensaje_id"],
                    "respondido_a": None}})
    await manager.notificar_escuchas(conv, {"type": "mensaje_conversacion", "payload": {
        "conversacion_id": conv, "emisor_tipo": "usuario", "mensaje_id": r["mensaje_id"],
        "texto": r.get("texto_asesor") or f"📎 Archivo de {contacto['nombre']}", "ruta": r.get("ruta")}})
    await _lp_difundir(r["grupo_id"], {"type": "lp_tema", "payload": {
        "grupo_id": r["grupo_id"], "tema_id": r["tema_id"], "motivo": "mensaje_miembro",
        "nuevo_tema": r.get("nuevo_tema", False)}})
    _lp_push(r["tema_id"], contacto["nombre"], excluir_contacto=contacto["id"])


class LpCodigo(BaseModel):
    celular: str


class LpValidar(BaseModel):
    celular: str
    codigo: str


class LpTemaNuevo(BaseModel):
    tipo: str
    titulo: str | None = None
    dni_paciente: str | None = None
    detalle: str | None = None


class LpMensaje(BaseModel):
    texto: str | None = None
    ruta: str | None = None
    nombre_archivo: str | None = None


class LpGrupoNuevo(BaseModel):
    nombre: str
    descripcion: str | None = None


class LpMiembro(BaseModel):
    contacto_existente_id: int | None = None
    celular: str | None = None
    nombre: str | None = None
    tipo: str | None = None
    empresa: str | None = None
    cargo: str | None = None
    enviar_sms: bool = True


class LpPush(BaseModel):
    dispositivo_id: str
    suscripcion: dict | None = None


@app.post("/lp/auth/codigo")
async def lp_auth_codigo(datos: LpCodigo):
    r = await asyncio.to_thread(lp_grupos.pedir_codigo, datos.celular, _lp_sms)
    if not r.get("ok"):
        raise HTTPException(status_code=400, detail=r.get("motivo"))
    return r


@app.post("/lp/auth/validar")
async def lp_auth_validar(datos: LpValidar):
    r = await asyncio.to_thread(lp_grupos.validar_codigo, datos.celular, datos.codigo)
    if not r.get("ok"):
        raise HTTPException(status_code=400, detail=r.get("motivo"))
    return r


@app.get("/lp/yo")
async def lp_yo(authorization: str | None = Header(None)):
    contacto = await asyncio.to_thread(_lp_contacto, authorization)
    grupos = await asyncio.to_thread(lp_grupos.grupos_de, contacto)
    return {"contacto": contacto, "grupos": grupos, "es_postventa": lp_grupos.es_postventa(contacto),
            "tipos_tema": lp_grupos.TIPOS_TEMA, "tipos_contacto": linea_preferente.TIPOS}


@app.get("/lp/grupos/{grupo_id}")
async def lp_grupo(grupo_id: int, authorization: str | None = Header(None)):
    contacto = await asyncio.to_thread(_lp_contacto, authorization)
    g = await asyncio.to_thread(lp_grupos.grupo_detalle, contacto, grupo_id)
    if not g:
        raise HTTPException(status_code=404, detail="Ya no perteneces a este grupo.")
    return g


@app.post("/lp/grupos")
async def lp_grupo_crear(datos: LpGrupoNuevo, authorization: str | None = Header(None)):
    contacto = await asyncio.to_thread(_lp_contacto, authorization)
    if not lp_grupos.es_postventa(contacto):
        raise HTTPException(status_code=403, detail="Solo Postventa puede crear grupos.")
    r = await asyncio.to_thread(lp_grupos.crear_grupo, datos.nombre, datos.descripcion or "", None, contacto["id"])
    if not r.get("ok"):
        raise HTTPException(status_code=400, detail=r.get("motivo"))
    return r


@app.post("/lp/grupos/{grupo_id}/miembros")
async def lp_miembro_agregar(grupo_id: int, datos: LpMiembro, authorization: str | None = Header(None)):
    contacto = await asyncio.to_thread(_lp_contacto, authorization)
    if not await asyncio.to_thread(lp_grupos.puede_administrar_grupo, contacto, grupo_id):
        raise HTTPException(status_code=403, detail="Solo Postventa del grupo puede agregar personas.")
    d = datos.model_dump() if hasattr(datos, "model_dump") else datos.dict()
    d.pop("contacto_existente_id", None)   # desde la PWA solo por celular (no se listan todos los contactos)
    r = await asyncio.to_thread(lp_grupos.agregar_miembro, grupo_id, d, None, contacto["id"])
    if not r.get("ok"):
        raise HTTPException(status_code=400, detail=r.get("motivo"))
    if r["nuevo_en_grupo"] and datos.enviar_sms:
        r["sms"] = await asyncio.to_thread(_lp_sms_invitacion, r["celular"], r["grupo"], contacto["nombre"])
    await _lp_difundir(grupo_id, {"type": "lp_grupo", "payload": {"grupo_id": grupo_id}})
    await lp_grupos.HUB.a_contacto(r["contacto_id"], {"type": "lp_grupos", "payload": {}})
    return r


@app.delete("/lp/grupos/{grupo_id}/miembros/{contacto_id}")
async def lp_miembro_quitar(grupo_id: int, contacto_id: int, authorization: str | None = Header(None)):
    contacto = await asyncio.to_thread(_lp_contacto, authorization)
    if not await asyncio.to_thread(lp_grupos.puede_administrar_grupo, contacto, grupo_id):
        raise HTTPException(status_code=403, detail="Solo Postventa del grupo puede quitar personas.")
    if not await asyncio.to_thread(lp_grupos.quitar_miembro, grupo_id, contacto_id):
        raise HTTPException(status_code=404, detail="Esa persona ya no estaba en el grupo.")
    await _lp_difundir(grupo_id, {"type": "lp_grupo", "payload": {"grupo_id": grupo_id}})
    await lp_grupos.HUB.a_contacto(contacto_id, {"type": "lp_grupos", "payload": {}})
    return {"ok": True}


@app.post("/lp/grupos/{grupo_id}/temas")
async def lp_tema_crear(grupo_id: int, datos: LpTemaNuevo, authorization: str | None = Header(None)):
    contacto = await asyncio.to_thread(_lp_contacto, authorization)
    r = await asyncio.to_thread(lp_grupos.crear_tema, contacto, grupo_id, datos.tipo, datos.titulo or "",
                                datos.dni_paciente or "", datos.detalle or "")
    if not r.get("ok"):
        raise HTTPException(status_code=400, detail=r.get("motivo"))
    r["nuevo_tema"] = True
    await _lp_entregar(r, contacto)
    return {"ok": True, "tema_id": r["tema_id"]}


@app.get("/lp/temas/{tema_id}/mensajes")
async def lp_tema_mensajes(tema_id: int, despues_de: int = 0, authorization: str | None = Header(None)):
    contacto = await asyncio.to_thread(_lp_contacto, authorization)
    r = await asyncio.to_thread(lp_grupos.mensajes_tema, contacto, tema_id, despues_de)
    if r is None:
        raise HTTPException(status_code=404, detail="Ya no tienes acceso a este tema.")
    if r["mensajes"]:
        # "Visto por": los demás miembros que tengan este tema abierto actualizan sus checks.
        await _lp_difundir(r["tema"]["grupo_id"], {"type": "lp_visto", "payload": {
            "tema_id": tema_id, "contacto_id": contacto["id"], "nombre": contacto["nombre"],
            "ultimo_mensaje_id": r["mensajes"][-1]["id"]}}, excluir=contacto["id"])
    return r


@app.post("/lp/temas/{tema_id}/mensajes")
async def lp_tema_escribir(tema_id: int, datos: LpMensaje, authorization: str | None = Header(None)):
    contacto = await asyncio.to_thread(_lp_contacto, authorization)
    r = await asyncio.to_thread(lp_grupos.publicar_mensaje, contacto, tema_id, datos.texto, datos.ruta,
                                datos.nombre_archivo)
    if not r.get("ok"):
        raise HTTPException(status_code=400, detail=r.get("motivo"))
    await _lp_entregar(r, contacto)
    return {"ok": True, "mensaje_id": r["mensaje_id"], "reabierto": r["nueva"]}


@app.get("/lp/archivo")
async def lp_archivo(ruta: str, authorization: str | None = Header(None)):
    """URL firmada (15 min) de un archivo de un tema del grupo. Se pide con el token en la cabecera (no en la
    URL, que queda en los registros) y la PWA usa la URL firmada que recibe."""
    contacto = await asyncio.to_thread(_lp_contacto, authorization)
    if not await asyncio.to_thread(lp_grupos.archivo_permitido, contacto, ruta):
        raise HTTPException(status_code=404, detail="Archivo no disponible.")
    return {"url": await asyncio.to_thread(_generar_url_firmada, ruta, 15)}


@app.post("/lp/push/suscribir")
async def lp_push_suscribir(datos: LpPush, request: Request, authorization: str | None = Header(None)):
    contacto = await asyncio.to_thread(_lp_contacto, authorization)
    disp = _validar_disp(datos.dispositivo_id)
    sesion = await asyncio.to_thread(lp_grupos.sesion_push_de, contacto["id"])
    try:
        await asyncio.to_thread(push.guardar_suscripcion, disp, sesion, datos.suscripcion or {}, "app",
                                request.headers.get("user-agent", ""), f"{_URL_PUBLICA}/preferente")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True}


@app.post("/lp/push/cancelar")
async def lp_push_cancelar(datos: LpPush, authorization: str | None = Header(None)):
    await asyncio.to_thread(_lp_contacto, authorization)
    await asyncio.to_thread(push.cancelar_suscripcion, _validar_disp(datos.dispositivo_id))
    return {"ok": True}


# ---- Sofi Desk: grupos (supervisores con la campaña linea_preferente, o el máximo) ----
class LpGrupoEditar(BaseModel):
    nombre: str | None = None
    activo: bool | None = None


@app.get("/supervisor/linea-preferente/grupos")
def lp_sup_grupos(authorization: str | None = Header(None)):
    _verificar_admin_preferente(authorization)
    try:
        return {"grupos": lp_grupos.listar_grupos_admin(), "contactos": linea_preferente.listar(),
                "tipos": linea_preferente.TIPOS}
    except Exception:  # noqa: BLE001
        logger.exception("Línea Preferente: no se pudo listar los grupos")
        raise HTTPException(status_code=503, detail="Falta ejecutar migracion_lp_grupos.sql en la base de datos.")


@app.post("/supervisor/linea-preferente/grupos")
def lp_sup_grupo_crear(datos: LpGrupoNuevo, authorization: str | None = Header(None)):
    supervisor_id = _verificar_admin_preferente(authorization)
    r = lp_grupos.crear_grupo(datos.nombre, datos.descripcion or "", supervisor_id, None)
    if not r.get("ok"):
        raise HTTPException(status_code=400, detail=r.get("motivo"))
    return r


@app.post("/supervisor/linea-preferente/grupos/{grupo_id}")
async def lp_sup_grupo_editar(grupo_id: int, datos: LpGrupoEditar, authorization: str | None = Header(None)):
    await asyncio.to_thread(_verificar_admin_preferente, authorization)
    r = await asyncio.to_thread(lp_grupos.editar_grupo, grupo_id, datos.nombre, datos.activo)
    if not r.get("ok"):
        raise HTTPException(status_code=400, detail=r.get("motivo"))
    for cid in await asyncio.to_thread(lp_grupos.miembros_de, grupo_id):
        await lp_grupos.HUB.a_contacto(cid, {"type": "lp_grupos", "payload": {}})
    bus.publicar("lpg", grupo_id, {"type": "lp_grupos", "payload": {}})
    return r


@app.post("/supervisor/linea-preferente/grupos/{grupo_id}/miembros")
async def lp_sup_miembro_agregar(grupo_id: int, datos: LpMiembro, authorization: str | None = Header(None)):
    supervisor_id = await asyncio.to_thread(_verificar_admin_preferente, authorization)
    d = datos.model_dump() if hasattr(datos, "model_dump") else datos.dict()
    r = await asyncio.to_thread(lp_grupos.agregar_miembro, grupo_id, d, supervisor_id, None)
    if not r.get("ok"):
        raise HTTPException(status_code=400, detail=r.get("motivo"))
    if r["nuevo_en_grupo"] and datos.enviar_sms:
        r["sms"] = await asyncio.to_thread(_lp_sms_invitacion, r["celular"], r["grupo"], None, supervisor_id)
    await _lp_difundir(grupo_id, {"type": "lp_grupo", "payload": {"grupo_id": grupo_id}})
    await lp_grupos.HUB.a_contacto(r["contacto_id"], {"type": "lp_grupos", "payload": {}})
    return r


@app.delete("/supervisor/linea-preferente/grupos/{grupo_id}/miembros/{contacto_id}")
async def lp_sup_miembro_quitar(grupo_id: int, contacto_id: int, authorization: str | None = Header(None)):
    await asyncio.to_thread(_verificar_admin_preferente, authorization)
    if not await asyncio.to_thread(lp_grupos.quitar_miembro, grupo_id, contacto_id):
        raise HTTPException(status_code=404, detail="Esa persona ya no estaba en el grupo.")
    await _lp_difundir(grupo_id, {"type": "lp_grupo", "payload": {"grupo_id": grupo_id}})
    await lp_grupos.HUB.a_contacto(contacto_id, {"type": "lp_grupos", "payload": {}})
    return {"ok": True}


class NodoUpdate(BaseModel):
    texto: str | None = None
    opciones: list | None = None
    imagen_url: str | None = None
    campos: list | None = None


@app.get("/editor/nodos")
def listar_nodos_editor(authorization: str | None = Header(None)):
    """Todos los nodos de bot_menus que tienen texto y/o opciones editables,
    para la consola /editor."""
    _verificar_editor(authorization)
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT bm.codigo, bm.tipo, bm.texto, bm.opciones, camp.nombre, bm.imagen_url, bm.campos
                   FROM bot_menus bm
                   LEFT JOIN campanas camp ON camp.id = bm.campana_id
                   WHERE bm.texto IS NOT NULL OR bm.campos IS NOT NULL
                   ORDER BY camp.nombre NULLS FIRST, bm.codigo"""
            )
            columnas = ["codigo", "tipo", "texto", "opciones", "campana", "imagen_url", "campos"]
            return [dict(zip(columnas, row)) for row in cur.fetchall()]
    finally:
        release_connection(conn)


@app.put("/editor/nodos/{codigo}")
def actualizar_nodo_editor(codigo: str, cambios: NodoUpdate, authorization: str | None = Header(None)):
    _verificar_editor(authorization)
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM bot_menus WHERE codigo = %s", (codigo,))
            if cur.fetchone() is None:
                raise HTTPException(status_code=404, detail="Nodo no encontrado")
            if cambios.texto is not None:
                cur.execute("UPDATE bot_menus SET texto = %s WHERE codigo = %s", (cambios.texto, codigo))
            if cambios.opciones is not None:
                cur.execute(
                    "UPDATE bot_menus SET opciones = %s WHERE codigo = %s",
                    (json.dumps(cambios.opciones), codigo),
                )
            if cambios.imagen_url is not None:
                # "" (vacío) es la forma de quitar la imagen, no de dejarla igual
                nuevo_valor = cambios.imagen_url or None
                cur.execute("UPDATE bot_menus SET imagen_url = %s WHERE codigo = %s", (nuevo_valor, codigo))
            if cambios.campos is not None:
                cur.execute(
                    "UPDATE bot_menus SET campos = %s WHERE codigo = %s",
                    (json.dumps(cambios.campos), codigo),
                )
        conn.commit()
        return {"ok": True}
    finally:
        release_connection(conn)


@app.get("/editor/campanas")
def listar_campanas_editor(authorization: str | None = Header(None)):
    """Campañas activas, para el selector de 'crear menú nuevo' del editor."""
    _verificar_editor(authorization)
    return supervisor.obtener_campanas()


class NodoNuevo(BaseModel):
    codigo: str
    texto: str
    campana_codigo: str | None = None


@app.post("/editor/nodos")
def crear_nodo_editor(nodo: NodoNuevo, authorization: str | None = Header(None)):
    """Crea un nodo tipo 'menu' desde cero, con una lista de botones vacía —
    para armar un menú nuevo desde /editor en vez de depender de un SQL a
    mano. Los botones se agregan después con PUT /editor/nodos/{codigo},
    igual que a cualquier otro menú (ver editor.html, sección 'opciones')."""
    _verificar_editor(authorization)
    codigo = (nodo.codigo or "").strip()
    texto = (nodo.texto or "").strip()
    if not re.match(r"^[a-z0-9_]+$", codigo):
        raise HTTPException(
            status_code=400,
            detail="El código solo puede tener minúsculas, números y guion bajo (ej: mi_menu_nuevo)",
        )
    if not texto:
        raise HTTPException(status_code=400, detail="Falta el texto del menú")

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM bot_menus WHERE codigo = %s", (codigo,))
            if cur.fetchone() is not None:
                raise HTTPException(status_code=400, detail="Ya existe un nodo con ese código")

            campana_id = None
            if nodo.campana_codigo:
                cur.execute("SELECT id FROM campanas WHERE codigo = %s", (nodo.campana_codigo,))
                fila = cur.fetchone()
                if fila is None:
                    raise HTTPException(status_code=400, detail="La campaña indicada no existe")
                campana_id = fila[0]

            cur.execute(
                """INSERT INTO bot_menus (codigo, campana_id, tipo, texto, opciones)
                   VALUES (%s, %s, 'menu', %s, %s)""",
                (codigo, campana_id, texto, json.dumps([])),
            )
        conn.commit()
        return {"ok": True}
    finally:
        release_connection(conn)


# ---------------------------------------------------------------------------
# Notas internas de cliente, vinculadas a su DNI/RUC (tabla notas_cliente,
# ver migracion_notas_cliente.sql) -- 100% interno: el paciente nunca las ve.
# Pensadas como orientación para asesor/supervisor cuando el mismo cliente
# vuelve a escribir en el futuro, sin importar en qué conversación puntual
# se haya detectado el documento la primera vez.
# ---------------------------------------------------------------------------

# Cuando el DNI del paciente ya quedó guardado en usuarios_webchat.dni (lo
# hace el propio flujo de bot_menus vía 'guardar_en_usuario' -- ver
# bot_engine.py) se usa ese. Si no, se busca un RUC/DOI entre las variables
# de sesión de la conversación puntual -- flujos como SCTR piden el RUC de
# la EMPRESA en vez del DNI del paciente, y ese no se persiste en
# usuarios_webchat (esa columna es para el DNI del paciente).
VARIABLES_DOCUMENTO_FALLBACK = ("ruc_empresa", "RUC", "ruc", "DOI", "doi")


def _documento_cliente(conversacion_id: int) -> str | None:
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT u.dni, c.variables_sesion
                   FROM conversaciones c JOIN usuarios_webchat u ON u.id = c.usuario_id
                   WHERE c.id = %s""",
                (conversacion_id,),
            )
            row = cur.fetchone()
    finally:
        release_connection(conn)

    if not row:
        return None
    dni, variables_sesion = row
    if dni:
        return dni
    for clave in VARIABLES_DOCUMENTO_FALLBACK:
        valor = (variables_sesion or {}).get(clave)
        if valor:
            return str(valor)
    return None


def _verificar_staff(authorization: str | None) -> int:
    """Autentica cualquier rol de staff (asesor, supervisor, editor) -- la
    nota de cliente la puede ver/editar cualquiera que atienda conversaciones,
    igual de permisivo que el token de archivo (ver /staff/token-archivo)."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Falta el token")
    asesor_id = auth.decodificar_token(authorization[len("Bearer "):])
    if asesor_id is None or _obtener_rol(asesor_id) is None:
        raise HTTPException(status_code=401, detail="Token inválido o expirado")
    return asesor_id


# ---------------------------------------------------------------------------
# Recordatorios SMS para recetas extendidas (ver recordatorios.py)
# ---------------------------------------------------------------------------

class RecordatoriosCrear(BaseModel):
    celular: str
    dias_receta: int
    fechas: list[str]            # 'YYYY-MM-DD', una por cada entrega posterior a la primera
    mensaje: str | None = None   # admite {{NOMBRE}}, {{ENTREGA}}, {{TOTAL}}


def _recordatorios_503():
    return HTTPException(status_code=503, detail="Falta ejecutar migracion_recordatorios_receta.sql en la base de datos.")


@app.get("/recordatorios-receta/{conversacion_id}")
def listar_recordatorios_receta(conversacion_id: int, authorization: str | None = Header(None)):
    _verificar_staff(authorization)
    ctx = recordatorios.contexto_conversacion(conversacion_id)
    if not ctx:
        raise HTTPException(status_code=404, detail="Conversación no encontrada")
    try:
        items = recordatorios.listar(ctx["usuario_id"])
    except recordatorios.TablaNoExiste:
        raise _recordatorios_503()
    return {"nombre": ctx["nombre"], "celular": _normalizar_celular_pe(ctx["telefono"]),
            "documento": ctx["dni"], "hoy": recordatorios.hoy_lima().isoformat(),
            "mensaje_defecto": recordatorios.MENSAJE_DEFECTO, "max_recordatorios": recordatorios.MAX_RECORDATORIOS,
            "items": items}


@app.post("/recordatorios-receta/{conversacion_id}")
def crear_recordatorios_receta(conversacion_id: int, body: RecordatoriosCrear,
                                authorization: str | None = Header(None)):
    asesor_id = _verificar_staff(authorization)
    ctx = recordatorios.contexto_conversacion(conversacion_id)
    if not ctx:
        raise HTTPException(status_code=404, detail="Conversación no encontrada")
    celular = _normalizar_celular_pe(body.celular)
    if not celular:
        raise HTTPException(status_code=400, detail="El celular no es válido (9 dígitos, empieza con 9).")
    if not 1 <= len(body.fechas) <= recordatorios.MAX_RECORDATORIOS:
        raise HTTPException(status_code=400, detail=f"Programa entre 1 y {recordatorios.MAX_RECORDATORIOS} recordatorios.")
    hoy = recordatorios.hoy_lima()
    fechas = []
    for f in body.fechas:
        try:
            d = datetime.strptime(f.strip(), "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(status_code=400, detail=f"Fecha inválida: {f}")
        if d <= hoy:
            raise HTTPException(status_code=400, detail="Las fechas deben ser posteriores a hoy.")
        if (d - hoy).days > recordatorios.MAX_DIAS_ADELANTE:
            raise HTTPException(status_code=400, detail="Una fecha está demasiado lejos (máximo 200 días).")
        fechas.append(d)
    if len(set(fechas)) != len(fechas):
        raise HTTPException(status_code=400, detail="Hay fechas repetidas.")
    fechas.sort()
    plantilla = (body.mensaje or "").strip() or recordatorios.MENSAJE_DEFECTO
    if len(recordatorios.armar_mensaje(plantilla, ctx["nombre"], 9, 9)) > recordatorios.MAX_CARACTERES_SMS:
        raise HTTPException(status_code=400, detail=f"El mensaje es muy largo (máximo {recordatorios.MAX_CARACTERES_SMS} caracteres).")
    if not 1 <= body.dias_receta <= 400:
        raise HTTPException(status_code=400, detail="Días de receta inválidos.")
    try:
        ids = recordatorios.crear(conversacion_id, ctx["usuario_id"], ctx["dni"], ctx["nombre"], celular,
                                  body.dias_receta, fechas, plantilla, asesor_id)
    except recordatorios.TablaNoExiste:
        raise _recordatorios_503()
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "creados": len(ids)}


@app.delete("/recordatorios-receta/{recordatorio_id}")
def cancelar_recordatorio_receta(recordatorio_id: int, authorization: str | None = Header(None)):
    asesor_id = _verificar_staff(authorization)
    try:
        ok = recordatorios.cancelar(recordatorio_id, asesor_id)
    except recordatorios.TablaNoExiste:
        raise _recordatorios_503()
    if not ok:
        raise HTTPException(status_code=404, detail="El recordatorio no existe o ya no se puede cancelar.")
    return {"ok": True}


def _push_entrega(usuario_id, info: dict | None = None):
    """Además del SMS, aviso push (gratis) a quien tenga el app con avisos activos.
    `info`: nombre del paciente y número de entrega, para personalizar el texto."""
    info = info or {}
    try:
        push.avisar_usuario(usuario_id, "entrega", respetar_pausa=False,
                            ctx={"nombre": info.get("nombre"), "n": info.get("entrega_n"), "total": info.get("entregas_total")})
    except Exception:  # noqa: BLE001
        pass


@app.post("/internal/recordatorios/procesar")
async def procesar_recordatorios_receta(authorization: str = Header(None)):
    """Lo llama Cloud Scheduler (cada hora, de 9 a 17 h Lima) con 'Authorization: ApiKey <SOFI_APIS_KEY>'."""
    esperado = os.environ.get("SOFI_APIS_KEY") or ""
    recibido = (authorization or "").strip()
    if recibido.lower().startswith("apikey "):
        recibido = recibido[7:].strip()
    if not esperado or not secrets.compare_digest(recibido.encode(), esperado.encode()):
        raise HTTPException(status_code=401, detail="No autorizado")
    try:
        return await asyncio.to_thread(recordatorios.procesar_pendientes,
                                     functools.partial(enviar_sms_danaconnect, tipo="recordatorio_receta"), _push_entrega)
    except recordatorios.TablaNoExiste:
        raise _recordatorios_503()


class NotaClienteUpdate(BaseModel):
    nota: str
    documento: str | None = None  # para forzar el documento a mano (ej. RUC que no se detectó solo)


@app.get("/notas-cliente/{conversacion_id}")
def obtener_nota_cliente(conversacion_id: int, authorization: str | None = Header(None)):
    _verificar_staff(authorization)
    documento = _documento_cliente(conversacion_id)
    if not documento:
        return {"documento": None, "nota": None}
    return _leer_nota_cliente(documento)


def _leer_nota_cliente(documento: str) -> dict:
    """Nota interna vigente de un DNI/RUC (la misma que ve el asesor en la conversación)."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT n.nota, n.actualizado_en, a.nombre_display
                   FROM notas_cliente n LEFT JOIN asesores a ON a.id = n.actualizado_por
                   WHERE n.documento = %s""",
                (documento,),
            )
            row = cur.fetchone()
    finally:
        release_connection(conn)

    if not row:
        return {"documento": documento, "nota": None}
    nota, actualizado_en, nombre_asesor = row
    return {
        "documento": documento,
        "nota": nota,
        "actualizado_en": actualizado_en.isoformat() if actualizado_en else None,
        "actualizado_por": nombre_asesor,
    }


def _escribir_nota_cliente(documento: str, nota: str, asesor_id: int):
    """Guarda (reemplaza) la nota del documento; vacía la borra."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            if nota:
                cur.execute(
                    """INSERT INTO notas_cliente (documento, nota, actualizado_por, actualizado_en)
                       VALUES (%s, %s, %s, %s)
                       ON CONFLICT (documento) DO UPDATE
                       SET nota = EXCLUDED.nota, actualizado_por = EXCLUDED.actualizado_por,
                           actualizado_en = EXCLUDED.actualizado_en""",
                    (documento, nota, asesor_id, datetime.now(LIMA_TZ)),
                )
            else:
                cur.execute("DELETE FROM notas_cliente WHERE documento = %s", (documento,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        release_connection(conn)


def _documento_nota(valor) -> str:
    return "".join(str(valor or "").split())[:20]


@app.put("/notas-cliente/{conversacion_id}")
def guardar_nota_cliente(conversacion_id: int, body: NotaClienteUpdate,
                          authorization: str | None = Header(None)):
    """Una sola nota vigente por documento -- cada edición la reemplaza por
    completo (no es un historial de notas). Guardar una nota vacía la borra."""
    asesor_id = _verificar_staff(authorization)
    documento = (body.documento or "").strip() or _documento_cliente(conversacion_id)
    if not documento:
        raise HTTPException(
            status_code=400,
            detail="No se pudo identificar el DNI/RUC de este cliente todavía "
                   "-- indícalo manualmente para poder guardar la nota.",
        )

    nota = (body.nota or "").strip()
    _escribir_nota_cliente(documento, nota, asesor_id)
    return {"documento": documento, "nota": nota or None}


# ---------------------------------------------------------------------------
# Mensajes automáticos parametrizables (configuracion_global) — editables
# desde la consola /editor, no solo desde el panel de supervisor.
# ---------------------------------------------------------------------------

MENSAJES_AUTOMATICOS = {
    "banner_login": {
        "etiqueta": "Aviso en la barra superior de la pantalla de login de las consolas (asesor, supervisor, editor y dashboard). Déjalo vacío para no mostrar ningún aviso. Quien lo ve puede cerrarlo con la ✕",
        "default": "",
    },
    "mensaje_feriado": {
        "etiqueta": "Mensaje por defecto cuando una campaña no atiende por feriado (se usa si el feriado no trae mensaje propio). Puedes usar {{FECHA}} (ej. jueves 8 de octubre) y {{FERIADO}} (nombre del feriado)",
        "default": "Hoy {{FECHA}} es feriado ({{FERIADO}}) y en este momento no estamos atendiendo por este canal. Retomaremos la atención en nuestro próximo día hábil. ¡Gracias por tu comprensión!",
    },
    "actualizacion_datos_url": {
        "etiqueta": "Página oficial para que el cliente actualice su celular y correo. El chat lo invita mientras espera al asesor, al terminar la conversación y al validar su celular (como máximo una vez por conversación). Escribe no para no invitar",
        "default": "https://actualizaciondatos.sanitasperu.com/",
    },
    "actualizacion_datos_dias": {
        "etiqueta": "Invitación a actualizar datos: días sin volver a mostrarla a un cliente que ya hizo clic o eligió \"Ahora no\". Solo el número, p. ej. 90",
        "default": "90",
    },
    "alerta_encuesta_asesor": {
        "etiqueta": "Encuesta con nota 1 o 2: escribe si para que el asesor que atendió también reciba la alerta (la misma que el supervisor; si no está conectado, le llega al entrar), o no para que solo la reciba el supervisor",
        "default": "si",
    },
    "tope_sin_respuesta": {
        "etiqueta": "Tope de clientes sin primera respuesta por asesora: quien ya tiene tantos clientes esperando que le escriban no recibe más, y el cliente espera en la cola hasta que una asesora se libere. 0 = sin tope",
        "default": "3",
    },
    "espera_cola_activa": {
        "etiqueta": "Tarjeta de espera en el chat (posición, tiempo estimado y \"Avísame cuando me toque\"). Retirada porque la estimación no era confiable. Escribe si para volver a mostrarla o no para ocultarla",
        "default": "no",
    },
    "cola_aviso_minutos": {
        "etiqueta": "Clientes que esperan asesor (en cola o en la bandeja de su asesora sin primera respuesta): desde cuántos minutos de espera estimada se les ofrece \"Avísame cuando me toque\" (push y SMS cuando quede 1 persona antes que ellos). Solo el número, p. ej. 15",
        "default": "15",
    },
    "mensaje_sms_turno": {
        "etiqueta": "SMS al cliente que pidió \"Avísame cuando me toque\", cuando le queda 1 persona antes (en la cola o en la bandeja de su asesora). Usa {{LINK}} para el enlace a su conversación. Sin tildes ni emojis el SMS admite 160 caracteres; con tildes, solo 70",
        "default": "Sanitas: ya casi es tu turno en el chat. Vuelve aqui para que un asesor te atienda: {{LINK}}",
    },
    "mensaje_en_cola_guardado": {
        "etiqueta": "Aviso al cliente cuando queda en cola esperando un asesor (le explica que su conversación queda guardada si cierra la ventana)",
        "default": "💾 Tu conversación queda guardada. Si prefieres, puedes cerrar esta ventana y volver más tarde: al abrir el chat en este mismo navegador retomarás donde quedaste.",
    },
    "mensaje_subiendo_archivo": {
        "etiqueta": "Mensaje mientras se sube un archivo",
        "default": "Espere un momento por favor !!!",
    },
    "mensaje_inactividad_5min": {
        "etiqueta": "Mensaje automático tras 5 minutos sin actividad en una conversación",
        "default": "Gracias por la espera, disculpe la demora, estamos trabajando, espere unos momentos",
    },
    "mensaje_espera_asesor": {
        "etiqueta": "Aviso al cliente cuando su conversación ya está con un asesor pero este todavía no responde (se manda a los 30 segundos y luego cada 5 minutos hasta que el asesor escriba). Usa {{nombre_del_asesor}} para el nombre del asesor",
        "default": "¡Gracias por tu paciencia! 😊 En este momento estamos atendiendo varias consultas, pero {{nombre_del_asesor}} ya tiene tu conversación y te responderá en unos instantes.",
    },
    "mensaje_bienvenida_asesor": {
        "etiqueta": "Mensaje de bienvenida al asignar un asesor",
        "default": "",
    },
    "mensaje_cierre_conversacion": {
        "etiqueta": "Mensaje al cerrar una conversación",
        "default": "",
    },
    "widget_url": {
        "etiqueta": "URL pública donde vive el widget (la página del sitio de Sanitas que tiene el script del webchat) — se usa para armar el enlace del SMS saliente",
        "default": "",
    },
    "sms_abrir_en_app": {
        "etiqueta": "Enlaces de los SMS (invitación, enlace directo, archivo, respuesta del asesor, encuesta): escribe si para que abran el app Sofi cuando el cliente la tiene instalada en Android (si no la tiene, van a la página web de siempre), o no para que vayan siempre a la página web",
        "default": "si",
    },
    "tarifas_2027_activo": {
        "etiqueta": "Tarifas 2027 (carta + IA): escribe si para mostrar la opción en Consultas a todos los clientes que tienen carta, o no para mantenerla oculta (solo la ven los celulares de tarifas_2027_testers). Aplica al instante, sin desplegar",
        "default": "no",
    },
    "tarifas_2027_testers": {
        "etiqueta": "Tarifas 2027: celulares que ven la opción aunque esté oculta (para probar), separados por comas. Igual solo aparece si el DNI de la conversación tiene carta",
        "default": "",
    },
    "tarifas_2027_contexto": {
        "etiqueta": "Tarifas 2027: información general que la IA puede usar al explicar las cartas (lo mismo para todos, p. ej. por qué se reajustan las tarifas este año, desde cuándo rige, cómo pagar). Déjalo vacío si la IA debe usar solo lo que dice cada carta",
        "default": "",
    },
    "plan_salud_activo": {
        "etiqueta": "Mi plan de salud: escribe si para mostrar la opción a todos los clientes, o no para mantenerla oculta (solo la ven los celulares de plan_salud_testers). Aplica al instante, sin desplegar",
        "default": "no",
    },
    "plan_salud_testers": {
        "etiqueta": "Mi plan de salud: celulares que la ven aunque esté oculta (para probar), separados por comas. Ej. 975448483, 997855645",
        "default": "",
    },
    "mensaje_sms_plan_listo": {
        "etiqueta": "Plan de salud: SMS cuando el backoffice ya cargó el plan del cliente. Usa {{LINK}} (obligatorio); sin tildes para que sea 1 solo SMS",
        "default": "Sanitas: tu plan de salud ya esta listo. Preguntale a Sofi lo que necesites: {{LINK}}",
    },
    "mensaje_sms_plan_rechazado": {
        "etiqueta": "Plan de salud: SMS cuando el backoffice no pudo obtener el plan. Usa {{LINK}} (obligatorio); sin tildes",
        "default": "Sanitas: no pudimos obtener tu plan de salud. Revisa el detalle en el chat: {{LINK}}",
    },
    "mensaje_sms_saliente": {
        "etiqueta": 'SMS que se manda al cliente para avisarle que le escriban de vuelta en el webchat. Usa {{LINK}} para el enlace directo a su conversación (obligatorio en el texto)',
        "default": "Sanitas: tienes un mensaje nuevo de tu asesor. Ingresa aquí para verlo: {{LINK}}",
    },
    "mensaje_sms_respuesta_asesor": {
        "etiqueta": "SMS automático cuando el asesor respondió y el cliente no lo leyó en 3 minutos (máximo 1 cada 30 minutos por conversación; no se envía si le llegó una notificación push). Usa {{ASESOR}} para el nombre del asesor y {{LINK}} para el enlace a su conversación. Sin tildes ni emojis el SMS admite 160 caracteres; con tildes, solo 70",
        "default": "Sanitas: {{ASESOR}} te respondio en el chat. Ingresa aqui para ver su respuesta: {{LINK}}",
    },
    "aviso_cierre_marcador": {
        "etiqueta": "Aviso al cerrar: si el asesor cierra la conversación y el cliente no leyó una respuesta que contiene este texto (por defecto 💊, el de coordinación de recetas), se le manda una notificación push y, si no le llega, un SMS con ese mensaje. Vacío = apagado",
        "default": "💊",
    },
    "estado_solicitud_coordinacion": {
        "etiqueta": "Botón 📦 Estado del asesor — «En coordinación»: mensaje al cliente (si la conversación ya está cerrada, le llega por notificación o SMS)",
        "default": "💊 Estamos coordinando tu receta con la farmacia. Te avisaremos por aquí cuando haya novedades.",
    },
    "estado_solicitud_contacto": {
        "etiqueta": "Botón 📦 Estado del asesor — «La farmacia te contactará»",
        "default": "💊 La farmacia te contactará en las próximas horas para coordinar la entrega de tus medicamentos.",
    },
    "estado_solicitud_despachado": {
        "etiqueta": "Botón 📦 Estado del asesor — «Despachado»",
        "default": "🚚 Tus medicamentos fueron despachados y están en camino.",
    },
    "estado_solicitud_entregado": {
        "etiqueta": "Botón 📦 Estado del asesor — «Entregado»",
        "default": "✅ Tu pedido figura como entregado. Si falta algo, escríbenos por este chat.",
    },
    "mensaje_sms_aviso_cierre": {
        "etiqueta": "SMS del aviso al cerrar (ver aviso_cierre_marcador). Usa {{MENSAJE}} para la primera línea del mensaje del asesor (sin emojis ni tildes) y {{LINK}} para el enlace a su conversación. Solo de 7:00 a 21:59",
        "default": "Sanitas: {{MENSAJE}} Ver detalle: {{LINK}}",
    },
    "mensaje_sms_invitacion": {
        "etiqueta": 'SMS que se manda a un número NUEVO (que todavía no ha iniciado conversación) para invitarlo a escribirnos por el webchat. Usa {{LINK}} para el enlace al chat, que es siempre https://sanitasperu.com/?ac=1 (obligatorio en el texto)',
        "default": "Sanitas: te invitamos a escribirnos por nuestro chat. Ingresa aquí y te atendemos: {{LINK}}",
    },
    "alerta_linea_preferente_min": {
        "etiqueta": "Línea Preferente: minutos que una conversación puede seguir en cola o sin primera respuesta del asesor antes de alertar a los supervisores de la campaña (se repite cada tantos minutos mientras nadie la atienda). 0 = apagada",
        "default": "3",
    },
    "mensaje_sms_linea_preferente": {
        "etiqueta": "Línea Preferente: SMS con el enlace para instalar la app (botón 📲 del mantenimiento de contactos). Usa {{LINK}} para el enlace. Sin tildes ni emojis el SMS admite 160 caracteres",
        "default": "Sanitas: ya tienes acceso a la Linea Preferente. Ingresa aqui e instala el app en tu celular: {{LINK}}",
    },
    "alerta_primera_respuesta_min": {
        "etiqueta": "Alerta de primera respuesta: minutos desde la asignación sin que el asesor escriba (la bienvenida automática no cuenta) para avisarle a él y a los supervisores. 0 = apagada",
        "default": "3",
    },
    "encuesta_excluir_etiquetas": {
        "etiqueta": "Encuesta de satisfacción: etiquetas de cierre que NO reciben encuesta (no hubo atención), separadas por comas. Tampoco se encuesta si se cerró sin etiqueta",
        "default": "NO atendido sin respuesta, Fuera del horario, NO atendido otro canal",
    },
    "encuesta_sms_activo": {
        "etiqueta": "Encuesta de satisfacción por SMS a quien NO llegó a verla en el chat (salió antes del cierre): escribe si para activarla o no para apagarla. Requiere migracion_encuesta_sms.sql. Máximo 1 SMS de encuesta por celular cada 7 días y solo de 8:00 a 20:59",
        "default": "no",
    },
    "encuesta_sms_espera_minutos": {
        "etiqueta": "Encuesta por SMS: minutos después del cierre en que se envía el SMS si el cliente no vio la encuesta (de 5 a 240)",
        "default": "10",
    },
    "encuesta_sms_campanas": {
        "etiqueta": "Encuesta por SMS: códigos de las campañas a las que se les manda, separados por coma (por ejemplo medicamentos_entrega,venta_sctr). Vacío = todas las campañas con encuesta activa",
        "default": "",
    },
    "encuesta_sms_tope_diario": {
        "etiqueta": "Encuesta por SMS: máximo de SMS de encuesta por día (control de costo)",
        "default": "100",
    },
    "agradecimiento_encuesta_activo": {
        "etiqueta": "Agradecimiento por chat a quien deja un comentario positivo en la encuesta (nota 4 o 5): Sofi se lo muestra la próxima vez que abra el chat, desde 2 horas después de responder. Sin SMS. Escribe si para activarlo o no para apagarlo. Requiere migracion_seguimiento_fase2.sql",
        "default": "no",
    },
    "mensaje_agradecimiento_encuesta": {
        "etiqueta": "Texto del agradecimiento por chat a los comentarios positivos de la encuesta. Usa {{NOMBRE}} para el nombre de pila (si no lo tenemos, se omite)",
        "default": seguimiento.AGRADECIMIENTO_DEFAULT,
    },
    "mensaje_sms_encuesta": {
        "etiqueta": "Texto del SMS de la encuesta. Usa {{LINK}} para el enlace (obligatorio). Sin tildes ni emojis el SMS admite 160 caracteres; con tildes, solo 70",
        "default": "Sanitas: gracias por escribirnos. Cuentanos en 1 minuto como te fue en el chat: {{LINK}}",
    },
    "sonido_notificacion_widget": {
        "etiqueta": "URL del sonido que se reproduce en el widget del paciente cuando llega un mensaje nuevo y la pestaña no está en primer plano. Para usar un archivo propio: súbelo a static/sonidos/ (en el código) y pon aquí \"/static/sonidos/<nombre-del-archivo>\" (ej. /static/sonidos/notificacion.mp3). También puede ser una URL externa (https://...). Vacío = usar el sonido genérico (dos tonos) en vez de una voz/audio.",
        "default": "/static/sonidos/notificacion.mp3",
    },
    "mensaje_opcion_invalida": {
        "etiqueta": "Mensaje cuando el paciente elige una opción de un menú que no existe (por ejemplo, si escribe en vez de tocar un botón)",
        "default": "No entendí esa opción, por favor elige una de la lista.",
    },
    "titulo_widget": {
        "etiqueta": "Título que aparece en el encabezado del widget (arriba de los mensajes)",
        "default": "Sofi, tu asistente virtual",
    },
    "teaser_activo": {
        "etiqueta": "Mensaje de Sofi sobre la burbuja (teaser) con accesos rápidos: escribe si para mostrarlo o no para apagarlo (aplica al instante, sin desplegar)",
        "default": "no",
    },
    "teaser_mensaje": {
        "etiqueta": "Teaser de Sofi: texto del mensaje",
        "default": "Hola, soy Sofi. ¿En qué te ayudo hoy?",
    },
    "teaser_opciones": {
        "etiqueta": "Teaser de Sofi: botones, uno por línea con el formato «Texto del botón | intención», en el orden en que se muestran. Intenciones válidas: entrega_medicamentos, compra_sctr, consultas_generales, contratar_eps",
        "default": "Entrega de medicamentos | entrega_medicamentos\nCompra de SCTR | compra_sctr\nConsultas generales | consultas_generales\nContratar una EPS | contratar_eps",
    },
    "teaser_retraso_segundos": {
        "etiqueta": "Teaser de Sofi: segundos que espera después de cargar la página antes de aparecer",
        "default": "6",
    },
    "teaser_dias_sin_mostrar": {
        "etiqueta": "Teaser de Sofi: si la persona lo cierra, cuántos días no se le vuelve a mostrar en ese navegador (0 = solo durante esa visita)",
        "default": "0",
    },
    "teaser_rutas_excluidas": {
        "etiqueta": "Teaser de Sofi: páginas del sitio donde NO se muestra, separadas por coma (empiezan con /, ej. /pagos, /checkout). Se excluye la página y todo lo que esté debajo",
        "default": "",
    },
    "teaser_no_tapar": {
        "etiqueta": "Teaser de Sofi: elementos del portal que NUNCA debe tapar (por ejemplo el botón principal del banner), como selectores CSS separados por coma (ej. .banner .btn-principal, #cotizar). Mientras los taparía, el teaser espera y aparece cuando la persona hace scroll",
        "default": "",
    },
    "whatsapp_a_webchat_activo": {
        "etiqueta": "Botones de WhatsApp del sitio que abren el webchat: escribe si para activarlo o no para que todos los botones vuelvan a ir a WhatsApp (aplica al instante, sin desplegar). Los números se configuran en whatsapp_a_webchat",
        "default": "no",
    },
    "whatsapp_a_webchat": {
        "etiqueta": "Botones de WhatsApp del sitio que abren el webchat en vez de WhatsApp: un número por línea (con 51; basta el inicio, ej. 5197544847). Abre el menú principal; si quieres que entre directo a una opción, agrega « | intención» (entrega_medicamentos, compra_sctr, consultas_generales o contratar_eps). Se prende y apaga con whatsapp_a_webchat_activo",
        "default": "5197544847",
    },
    "teaser_en_celular": {
        "etiqueta": "Teaser de Sofi: escribe si para mostrarlo también en celulares o no para mostrarlo solo en computadoras",
        "default": "si",
    },
    "teaser_promo_app": {
        "etiqueta": "Teaser de Sofi: escribe si para invitar a instalar el app al pie del mensaje (QR en computadora, botón en celular) o no para quitarlo",
        "default": "si",
    },
}


def _opciones_menu_inicial() -> set | None:
    """Ids de los botones del menú de bienvenida (los que puede "tocar" una intención). None si no se pudo leer."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT opciones FROM bot_menus WHERE codigo = 'webchat_bienvenida' AND activo")
            fila = cur.fetchone()
        conn.rollback()
        return {o.get("id") for o in (fila[0] or []) if isinstance(o, dict)} if fila else None
    except Exception:
        conn.rollback()
        return None
    finally:
        release_connection(conn)


def _config_whatsapp_a_webchat() -> list:
    """[{"prefijo": "5197544847", "intencion": None}, ...] para el widget (None = menú principal)."""
    activo = (supervisor.obtener_configuracion("whatsapp_a_webchat_activo")
              or MENSAJES_AUTOMATICOS["whatsapp_a_webchat_activo"]["default"]).strip().lower()
    if activo not in ("si", "sí", "s", "1", "true", "on"):
        return []
    clave = "whatsapp_a_webchat"
    valor = supervisor.obtener_configuracion(clave)
    if valor is None:
        valor = MENSAJES_AUTOMATICOS[clave]["default"]
    reglas = []
    for linea in str(valor).splitlines():
        numero, _, intencion = (linea + "|").partition("|")
        intencion = intencion.rstrip("|").strip()
        digitos = "".join(ch for ch in numero if ch.isdigit())
        if len(digitos) < 9:
            continue
        # Sin intención (o una que no existe): abre el chat en el menú principal.
        reglas.append({"prefijo": digitos, "intencion": intencion if intencion in INTENCIONES else None})
    return reglas[:10]


def _config_teaser() -> dict:
    """Configuración pública del teaser (la lee el widget al cargar, junto con sus textos)."""
    def cfg(clave):
        return (supervisor.obtener_configuracion(clave) or MENSAJES_AUTOMATICOS[clave]["default"]).strip()
    def si(clave):
        return cfg(clave).lower() in ("si", "sí", "s", "1", "true", "on")
    def entero(clave, minimo, maximo):
        try:
            return max(minimo, min(maximo, int(float(cfg(clave)))))
        except ValueError:
            return int(MENSAJES_AUTOMATICOS[clave]["default"])
    opciones = []
    for linea in cfg("teaser_opciones").splitlines():
        if "|" not in linea:
            continue
        texto, intencion = (x.strip() for x in linea.rsplit("|", 1))
        if texto and intencion in INTENCIONES and all(o["intent"] != intencion for o in opciones):
            opciones.append({"label": texto[:60], "intent": intencion})
    # Solo los botones cuya opción existe hoy en el menú del bot (p. ej. EPS aparece recién al activarla).
    disponibles = _opciones_menu_inicial()
    if disponibles is not None:
        opciones = [o for o in opciones if INTENCIONES[o["intent"]] in disponibles]
    rutas = [r.strip() for r in cfg("teaser_rutas_excluidas").split(",") if r.strip().startswith("/")]
    no_tapar = [x.strip()[:200] for x in cfg("teaser_no_tapar").split(",") if x.strip()]
    return {
        "activo": si("teaser_activo") and bool(opciones),
        "mensaje": cfg("teaser_mensaje")[:200],
        "opciones": opciones,
        "retraso_ms": entero("teaser_retraso_segundos", 0, 120) * 1000,
        "dias_sin_mostrar": entero("teaser_dias_sin_mostrar", 0, 365),
        "rutas_excluidas": rutas[:50],
        "en_celular": si("teaser_en_celular"),
        "no_tapar": no_tapar[:20],
        "promo_app": si("teaser_promo_app"),
    }


@app.get("/editor/configuracion")
def listar_configuracion_editor(authorization: str | None = Header(None)):
    """Mensajes automáticos parametrizables — para la sección de "Mensajes
    automáticos" de la consola /editor."""
    _verificar_editor(authorization)
    return [
        {
            "clave": clave,
            "etiqueta": meta["etiqueta"],
            "valor": supervisor.obtener_configuracion(clave) or meta["default"],
        }
        for clave, meta in MENSAJES_AUTOMATICOS.items()
    ]


class ConfiguracionUpdate(BaseModel):
    valor: str


@app.put("/editor/configuracion/{clave}")
def actualizar_configuracion_editor(clave: str, cambios: ConfiguracionUpdate, authorization: str | None = Header(None)):
    _verificar_editor(authorization)
    if clave not in MENSAJES_AUTOMATICOS:
        raise HTTPException(status_code=404, detail="Clave de configuración no reconocida")
    supervisor.guardar_configuracion(clave, cambios.valor)
    return {"ok": True}


# --- Detalle del dashboard: qué hay detrás de "Sin cerrar" y "Sin opción" ---
# nodo del bot donde quedó la conversación -> etiqueta legible
_PASOS_BOT = {
    "webchat_bienvenida": "Vio el saludo y no eligió una opción",
    "webchat_gate": "Eligió una opción y no avanzó",
    "webchat_pide_celular": "No ingresó el celular",
    "webchat_pide_nombre": "Se quedó en la validación (token)",
    "webchat_valida_pide_codigo": "Se quedó en la validación (token)",
    "webchat_menu_principal": "Llegó al menú principal y no eligió",
}
_FLUJOS_BOT = (
    ("consultas_", "Consultas generales"),
    ("sctr_", "Venta de SCTR"),
    ("eps_", "Venta de EPS"),
    ("pases_", "Pase de atención"),
    ("tarifas2027_", "Tarifas 2027"),
    ("mad_", "Médico a domicilio / Ambulancia"),
    ("med_", "Medicamentos"),
    ("medicamentos_", "Medicamentos"),
)
# Por qué cerró el bot (según su último mensaje) -> (patrón SQL ILIKE, etiqueta)
_MOTIVOS_CIERRE_BOT = (
    ("%es feriado%", "Feriado (sin atención)"),
    ("%fuera de nue%", "Fuera de horario"),
    ("%no estamos disponibles%", "Fuera de horario"),
    ("%no eres cliente%", "No es cliente de Sanitas"),
    ("%no acepto%", "No aceptó la política de datos"),
    ("%completado y firmado los documentos%", "Trámite SCTR completado"),
    ("%Lamentamos no pod%", "No se pudo atender (medicamentos)"),
    ("Continuó en su conversación anterior%", "Duplicada: continuó en su conversación anterior"),
)
# "Escribe "hola" para comenzar" (nodo consultas_despedida_hola) se separa en
# _sql_motivo_cierre_bot según lo último que hizo el cliente.


def _sql_motivo_cierre_bot() -> str:
    casos = " ".join(
        "WHEN m.contenido ILIKE '%s' THEN '%s'" % (
            # %% porque la consulta se ejecuta con parámetros (psycopg2)
            patron.replace("'", "''").replace("%", "%%"), etiqueta.replace("'", "''"))
        for patron, etiqueta in _MOTIVOS_CIERRE_BOT
    )
    despedida = (
        "WHEN m.contenido ILIKE '%%Escribe \"hola\" para comenzar%%' THEN "
        "CASE WHEN LENGTH(COALESCE(u.contenido, '')) <= 4 "
        "THEN 'Consulta general completada' "
        "ELSE 'Cerró tras texto escrito por el cliente' END"
    )
    return f"CASE {despedida} {casos} ELSE 'Otro cierre del bot' END"


def _categoria_conversacion(estado, cerrado_por, nodo, motivo, sin_escribir=False, eligio_opcion=False):
    """Devuelve (grupo, categoría) para una conversación sin etiqueta/campaña."""
    if estado == "bot" and nodo == "webchat_pide_celular" and eligio_opcion:
        # Flujo nuevo: ya vio el saludo y eligió una opción; el celular se le pidió después.
        return "Abandonó", "Eligió una opción pero no ingresó el celular"
    if estado == "bot" and nodo == "webchat_pide_celular":
        return "Abandonó", ("Abrió el chat y no escribió nada" if sin_escribir
                            else "Escribió algo y no completó el celular")
    if estado == "asignada":
        return "En curso", "En curso con un asesor"
    if estado == "en_cola":
        return "En curso", "En cola esperando asesor"
    if estado == "bot":
        if nodo in _PASOS_BOT:
            return "Abandonó", _PASOS_BOT[nodo]
        for prefijo, flujo in _FLUJOS_BOT:
            if (nodo or "").startswith(prefijo):
                return "Abandonó", f"Abandonó dentro de «{flujo}»"
        return "Abandonó", "Abandonó dentro de otro flujo"
    if cerrado_por == "sistema":
        return "El bot cerró", motivo or "Otro cierre del bot"
    return "Cerrada", f"Cerrada por {cerrado_por} sin etiqueta"


# Validación del celular (pantalla del código): cuántos pidieron el código, cuántos validaron, cuántos NO
# ingresaron (y en qué quedaron: sin reenviar, reenviando, pidiendo ayuda), cuántos entraron sin código porque
# su navegador ya estaba validado, cuánto tardan en validar y la evolución por día (para ver el efecto de las
# mejoras del token del 11/11/2026). Una conversación todavía en la pantalla del código (< 30 min) va aparte.
_VERIF_EN_CURSO_MIN = 30


def _estadisticas_verificacion(cur, fecha_desde, fecha_hasta) -> dict | None:
    base = """
        WITH base AS (
          SELECT c.id, c.iniciado_en, c.estado, c.nodo_actual, c.variables_sesion::jsonb AS v,
                 bool_or(h.hito = 'pidio_codigo') AS pidio,
                 bool_or(h.hito IN ('verificado', 'metodo_sin_verificar')) AS verif,   -- pasó la pantalla del código
                 bool_or(h.hito = 'reconocido') AS recon,
                 min(h.creado_en) FILTER (WHERE h.hito = 'pidio_codigo') AS t_pidio,
                 min(h.creado_en) FILTER (WHERE h.hito = 'verificado') AS t_verif
          FROM conversaciones c JOIN conversacion_hitos h ON h.conversacion_id = c.id
          WHERE c.iniciado_en >= %(desde)s AND c.iniciado_en < %(hasta)s
            AND h.hito IN ('pidio_codigo', 'verificado', 'metodo_sin_verificar', 'reconocido')
          GROUP BY c.id),
        b AS (
          SELECT *, (pidio AND NOT verif AND estado = 'bot' AND nodo_actual = 'webchat_valida_pide_codigo'
                     AND t_pidio > now() - make_interval(mins => %(en_curso)s)) AS en_curso,
                    CASE WHEN v ->> 'OTP_REENVIOS' ~ '^[0-9]{1,4}$' THEN (v ->> 'OTP_REENVIOS')::int ELSE 0 END AS reenvios,
                    (v ? 'OTP_AYUDA_PEDIDA') AS ayuda
          FROM base)
    """
    params = {"desde": fecha_desde, "hasta": fecha_hasta, "en_curso": _VERIF_EN_CURSO_MIN}
    try:
        cur.execute("SAVEPOINT sp_verif")
        cur.execute(base + """
            SELECT count(*) FILTER (WHERE pidio),
                   count(*) FILTER (WHERE pidio AND verif),
                   count(*) FILTER (WHERE pidio AND NOT verif AND NOT en_curso),
                   count(*) FILTER (WHERE en_curso),
                   count(*) FILTER (WHERE recon AND NOT pidio),
                   count(*) FILTER (WHERE pidio AND NOT verif AND NOT en_curso AND NOT ayuda AND reenvios = 0),
                   count(*) FILTER (WHERE pidio AND NOT verif AND NOT en_curso AND NOT ayuda AND reenvios = 1),
                   count(*) FILTER (WHERE pidio AND NOT verif AND NOT en_curso AND NOT ayuda AND reenvios >= 2),
                   count(*) FILTER (WHERE pidio AND NOT verif AND NOT en_curso AND ayuda),
                   count(*) FILTER (WHERE pidio AND verif AND ayuda),
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM t_verif - t_pidio))
                     FILTER (WHERE pidio AND verif AND t_verif >= t_pidio),
                   percentile_cont(0.9) WITHIN GROUP (ORDER BY extract(epoch FROM t_verif - t_pidio))
                     FILTER (WHERE pidio AND verif AND t_verif >= t_pidio)
            FROM b""", params)
        (pidieron, validaron, no_ingresaron, en_curso, sin_codigo, nr0, nr1, nr2, n_ayuda, v_ayuda,
         mediana, p90) = cur.fetchone()
        semanal = (fecha_hasta - fecha_desde).days > 62
        cur.execute(base + f"""
            SELECT date_trunc('{"week" if semanal else "day"}', iniciado_en AT TIME ZONE 'America/Lima')::date AS dia,
                   count(*) FILTER (WHERE pidio),
                   count(*) FILTER (WHERE pidio AND verif),
                   count(*) FILTER (WHERE pidio AND NOT verif AND NOT en_curso),
                   count(*) FILTER (WHERE recon AND NOT pidio)
            FROM b GROUP BY 1 ORDER BY 1""", params)
        por_dia = [{"fecha": d.isoformat(), "pidieron": p, "validaron": vv, "no_ingresaron": n, "sin_codigo": sc}
                   for d, p, vv, n, sc in cur.fetchall()]
        cur.execute("RELEASE SAVEPOINT sp_verif")
    except Exception:  # noqa: BLE001 — falta la tabla de hitos
        cur.execute("ROLLBACK TO SAVEPOINT sp_verif")
        logger.warning("Dashboard: no se pudo calcular la validación del celular", exc_info=True)
        return None
    return {
        "pidieron": pidieron, "validaron": validaron, "no_ingresaron": no_ingresaron, "en_curso": en_curso,
        "sin_codigo": sin_codigo,
        "no_ingresaron_detalle": [
            {"motivo": "Se fue sin reenviar el código", "cantidad": nr0},
            {"motivo": "Reenvió 1 vez y se fue", "cantidad": nr1},
            {"motivo": "Reenvió 2 o más veces y se fue", "cantidad": nr2},
            {"motivo": "Pidió ayuda («No me llega el código») y no lo validaron", "cantidad": n_ayuda},
        ],
        "ayuda_validados": v_ayuda,
        "mediana_seg": round(mediana) if mediana is not None else None,
        "p90_seg": round(p90) if p90 is not None else None,
        "por_dia": por_dia, "semanal": semanal,
    }


def _detalle_conversaciones(cur, desde, hasta, condicion: str):
    """Agrupa las conversaciones que cumplen `condicion` (SQL fijo, no viene
    del usuario) por categoría legible, y por paso exacto del bot."""
    cur.execute(
        f"""SELECT c.estado, COALESCE(c.cerrado_por, '-'), COALESCE(c.nodo_actual, ''),
                   {_sql_motivo_cierre_bot()} AS motivo,
                   (c.estado = 'bot' AND c.nodo_actual = 'webchat_pide_celular'
                    AND NOT EXISTS (SELECT 1 FROM mensajes mu
                                    WHERE mu.conversacion_id = c.id AND mu.emisor_tipo = 'usuario')) AS sin_escribir,
                   (c.variables_sesion->>'DESTINO' IS NOT NULL) AS eligio_opcion,
                   COUNT(*)
            FROM conversaciones c
            LEFT JOIN LATERAL (
                SELECT contenido FROM mensajes
                WHERE conversacion_id = c.id AND emisor_tipo = 'bot'
                ORDER BY id DESC LIMIT 1
            ) m ON c.estado = 'cerrada' AND c.cerrado_por = 'sistema'
            LEFT JOIN LATERAL (
                SELECT contenido FROM mensajes
                WHERE conversacion_id = c.id AND emisor_tipo = 'usuario'
                ORDER BY id DESC LIMIT 1
            ) u ON c.estado = 'cerrada' AND c.cerrado_por = 'sistema'
            WHERE c.iniciado_en >= %s AND c.iniciado_en < %s AND {condicion}
            GROUP BY 1, 2, 3, 4, 5, 6""",
        (desde, hasta),
    )
    categorias: dict = {}
    pasos: dict = {}
    for estado, cerrado_por, nodo, motivo, sin_escribir, eligio_opcion, cantidad in cur.fetchall():
        grupo, categoria = _categoria_conversacion(estado, cerrado_por, nodo, motivo, sin_escribir, eligio_opcion)
        clave = (grupo, categoria)
        categorias[clave] = categorias.get(clave, 0) + cantidad
        if estado == "bot" and nodo:
            pasos[nodo] = pasos.get(nodo, 0) + cantidad
    detalle = [
        {"grupo": g, "categoria": c, "cantidad": n}
        for (g, c), n in sorted(categorias.items(), key=lambda kv: -kv[1])
    ]
    por_nodo = [{"nodo": n, "cantidad": q} for n, q in sorted(pasos.items(), key=lambda kv: -kv[1])]
    return detalle, por_nodo


_ETIQUETAS_ORIGEN = {
    "burbuja": "Clic en la burbuja del sitio",
    "invitacion_sms": "SMS de invitación (?ac=1)",
    "enlace_sms": "SMS para volver a su conversación",
    "enlace_directo": "SMS con enlace directo a campaña/asesor",
    "nueva_conversacion": "Volvió a empezar tras cerrar",
    "teaser": "Mensaje de Sofi sobre la burbuja (teaser)",
    "menu_portal": "Enlace del portal (menú u otro botón)",
    "enlace_intencion": "Enlace con opción preseleccionada (?intent=)",
    "boton_whatsapp": "Botón de WhatsApp del sitio redirigido al webchat",
    "traspaso_qr": "Pasó la conversación al celular (QR)",
    "otro": "Otro",
}


_ETIQUETAS_INTENCION = {
    "entrega_medicamentos": "Entrega de medicamentos",
    "compra_sctr": "Compra de SCTR",
    "consultas_generales": "Consultas generales",
    "contratar_eps": "Contratar una EPS",
}


def _estadisticas_origen(conn, cur, desde, hasta):
    """Por origen y por página: cuántas conversaciones, cuántas no escribieron
    nada, cuántas llegaron a un asesor. Si la columna aún no existe (falta
    correr migracion_origen_conversaciones.sql) devuelve listas vacías sin
    romper el resto del dashboard."""
    base = """COUNT(*) AS total,
              COUNT(*) FILTER (WHERE NOT EXISTS (
                  SELECT 1 FROM mensajes mu WHERE mu.conversacion_id = c.id AND mu.emisor_tipo = 'usuario')) AS sin_escribir,
              COUNT(*) FILTER (WHERE c.campana_id IS NOT NULL) AS con_asesor"""
    try:
        cur.execute(
            f"""SELECT c.origen, {base} FROM conversaciones c
                WHERE c.iniciado_en >= %s AND c.iniciado_en < %s
                GROUP BY c.origen ORDER BY total DESC""",
            (desde, hasta),
        )
        por_origen = [
            {"origen": _ETIQUETAS_ORIGEN.get(o, "Sin dato (antes del registro de origen)" if o is None else o),
             "total": t, "sin_escribir": se, "con_asesor": ca}
            for o, t, se, ca in cur.fetchall()
        ]
        cur.execute(
            f"""SELECT c.pagina_origen, {base} FROM conversaciones c
                WHERE c.iniciado_en >= %s AND c.iniciado_en < %s AND c.pagina_origen IS NOT NULL
                GROUP BY c.pagina_origen ORDER BY total DESC LIMIT 15""",
            (desde, hasta),
        )
        por_pagina = [
            {"pagina": pg, "total": t, "sin_escribir": se, "con_asesor": ca}
            for pg, t, se, ca in cur.fetchall()
        ]
        try:   # opción elegida en el teaser / enlaces con intención (hito "intencion")
            cur.execute("SAVEPOINT sp_intencion")
            cur.execute(
                f"""SELECT h.nodo, {base} FROM conversaciones c
                    JOIN conversacion_hitos h ON h.conversacion_id = c.id AND h.hito = 'intencion'
                    WHERE c.iniciado_en >= %s AND c.iniciado_en < %s
                    GROUP BY h.nodo ORDER BY total DESC""",
                (desde, hasta),
            )
            por_intencion = [
                {"intencion": _ETIQUETAS_INTENCION.get(i, i), "total": t, "sin_escribir": se, "con_asesor": ca}
                for i, t, se, ca in cur.fetchall()
            ]
            cur.execute("RELEASE SAVEPOINT sp_intencion")
        except Exception:
            cur.execute("ROLLBACK TO SAVEPOINT sp_intencion")
            por_intencion = []
        return por_origen, por_pagina, por_intencion
    except Exception as e:
        logger.warning("Estadísticas de origen no disponibles: %s", e)
        conn.rollback()
        return [], [], []


@app.get("/dashboard/app")
def estadisticas_app(authorization: str | None = Header(None)):
    """Cuántos clientes instalaron el app y cuántos aceptaron los avisos."""
    _verificar_editor(authorization)
    r = push.estadisticas()
    try:
        r["actualizacion_datos"] = promo_datos.estadisticas()
    except Exception:
        logger.warning("No se pudo leer la invitación a actualizar datos", exc_info=True)
    return r


class _CursorFiltroCampana:
    """Envuelve un cursor y agrega `AND c.campana_id IN (...)` a toda consulta del
    dashboard que filtre por fecha de inicio (`c.iniciado_en < %s`). Los ids son
    ints ya validados, nunca texto del usuario. Así el filtro por campaña (y el
    alcance de un supervisor de campaña) se aplica igual a todos los gráficos sin
    tocar cada consulta. Lista vacía = ninguna campaña = cero filas."""

    _FECHA = "c.iniciado_en < %s"

    def __init__(self, cur, campana_ids):
        self._cur = cur
        self._extra = " AND " + _sql_campanas(campana_ids)

    def execute(self, sql, params=None):
        if self._FECHA in sql:
            sql = sql.replace(self._FECHA, self._FECHA + self._extra)
        return self._cur.execute(sql, params)

    def __getattr__(self, nombre):
        return getattr(self._cur, nombre)


def _sql_campanas(campana_ids) -> str:
    ids = [int(i) for i in campana_ids]
    return "c.campana_id IN (" + ",".join(str(i) for i in ids) + ")" if ids else "FALSE"


@app.get("/dashboard/campanas")
def campanas_dashboard(authorization: str | None = Header(None)):
    """Campañas para el filtro del dashboard (opciones del menú principal)."""
    alcance = supervisor.obtener_alcance(_verificar_editor(authorization))
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id, nombre FROM campanas ORDER BY nombre")
            filas = [{"id": i, "nombre": n} for i, n in cur.fetchall()
                     if alcance is None or i in alcance["ids"]]
        conn.rollback()
    finally:
        release_connection(conn)
    return filas


@app.get("/dashboard/estadisticas")
def estadisticas_dashboard(desde: str, hasta: str, campana_id: int | None = None, authorization: str | None = Header(None)):
    """Estadísticas de conversaciones para el dashboard: por día, por asesor,
    por etiqueta de cierre (clasificación: atendido/error/fuera de horario/
    pruebas, según lo que haya configurado en "Etiquetas de cierre") y por
    campaña (la opción del menú principal por la que entró cada usuario:
    "Estado de pedido", "Coord. de receta", etc.).

    `desde`/`hasta` son fechas YYYY-MM-DD (inclusive), interpretadas en hora
    de Lima. Filtran sobre c.iniciado_en — el día en que arrancó cada
    conversación — así que una conversación que sigue abierta también cuenta
    en el día que empezó, aunque todavía no tenga etiqueta de cierre (esas
    caen en el grupo "Sin cerrar")."""
    alcance = supervisor.obtener_alcance(_verificar_editor(authorization))
    campanas_filtro = supervisor.campanas_efectivas(alcance, campana_id)
    try:
        fecha_desde = datetime.strptime(desde, "%Y-%m-%d").replace(tzinfo=LIMA_TZ)
        fecha_hasta = datetime.strptime(hasta, "%Y-%m-%d").replace(tzinfo=LIMA_TZ) + timedelta(days=1)
    except ValueError:
        raise HTTPException(status_code=400, detail="Fechas inválidas (usar YYYY-MM-DD)")
    if fecha_hasta <= fecha_desde:
        raise HTTPException(status_code=400, detail="'hasta' debe ser igual o posterior a 'desde'")

    conn = get_connection()
    try:
        with conn.cursor() as _cur_real:
            cur = _CursorFiltroCampana(_cur_real, campanas_filtro) if campanas_filtro is not None else _cur_real
            cur.execute(
                """SELECT (c.iniciado_en AT TIME ZONE 'America/Lima')::date AS dia, COUNT(*)
                   FROM conversaciones c
                   WHERE c.iniciado_en >= %s AND c.iniciado_en < %s
                   GROUP BY dia ORDER BY dia""",
                (fecha_desde, fecha_hasta),
            )
            por_dia = [{"fecha": dia.isoformat(), "cantidad": cantidad} for dia, cantidad in cur.fetchall()]

            # Celulares únicos (personas distintas, por número de celular; las conversaciones sin
            # celular no cuentan). Por día, por mes y el total del período — se respeta el filtro de campaña.
            _cel = "regexp_replace(COALESCE(u.telefono, ''), '[^0-9]', '', 'g')"
            cur.execute(
                f"""SELECT (c.iniciado_en AT TIME ZONE 'America/Lima')::date AS dia, COUNT(DISTINCT {_cel})
                   FROM conversaciones c JOIN usuarios_webchat u ON u.id = c.usuario_id
                   WHERE c.iniciado_en >= %s AND c.iniciado_en < %s AND {_cel} <> ''
                   GROUP BY dia ORDER BY dia""",
                (fecha_desde, fecha_hasta),
            )
            celulares_por_dia = [{"fecha": d.isoformat(), "cantidad": n} for d, n in cur.fetchall()]
            cur.execute(
                f"""SELECT to_char(c.iniciado_en AT TIME ZONE 'America/Lima', 'YYYY-MM') AS mes, COUNT(DISTINCT {_cel})
                   FROM conversaciones c JOIN usuarios_webchat u ON u.id = c.usuario_id
                   WHERE c.iniciado_en >= %s AND c.iniciado_en < %s AND {_cel} <> ''
                   GROUP BY mes ORDER BY mes""",
                (fecha_desde, fecha_hasta),
            )
            celulares_por_mes = [{"mes": mes, "cantidad": n} for mes, n in cur.fetchall()]
            cur.execute(
                f"""SELECT COUNT(DISTINCT {_cel})
                   FROM conversaciones c JOIN usuarios_webchat u ON u.id = c.usuario_id
                   WHERE c.iniciado_en >= %s AND c.iniciado_en < %s AND {_cel} <> ''""",
                (fecha_desde, fecha_hasta),
            )
            celulares_unicos_total = cur.fetchone()[0]

            cur.execute(
                """SELECT COALESCE(a.nombre_display, 'Sin asignar'), COUNT(*)
                   FROM conversaciones c
                   LEFT JOIN asesores a ON a.id = c.asesor_id
                   WHERE c.iniciado_en >= %s AND c.iniciado_en < %s AND c.asesor_id IS NOT NULL
                   GROUP BY a.nombre_display ORDER BY COUNT(*) DESC""",
                (fecha_desde, fecha_hasta),
            )
            por_asesor = [{"asesor": nombre, "cantidad": cantidad} for nombre, cantidad in cur.fetchall()]

            cur.execute(
                """SELECT COALESCE(et.nombre, 'Sin cerrar'), COUNT(*)
                   FROM conversaciones c
                   LEFT JOIN etiquetas_cierre et ON et.id = c.etiqueta_cierre_id
                   WHERE c.iniciado_en >= %s AND c.iniciado_en < %s
                   GROUP BY et.nombre ORDER BY COUNT(*) DESC""",
                (fecha_desde, fecha_hasta),
            )
            por_etiqueta = [{"etiqueta": nombre, "cantidad": cantidad} for nombre, cantidad in cur.fetchall()]

            cur.execute(
                """SELECT COALESCE(cam.nombre, 'Sin opción'), COUNT(*)
                   FROM conversaciones c
                   LEFT JOIN campanas cam ON cam.id = c.campana_id
                   WHERE c.iniciado_en >= %s AND c.iniciado_en < %s
                   GROUP BY cam.nombre ORDER BY COUNT(*) DESC""",
                (fecha_desde, fecha_hasta),
            )
            por_campana = [{"campana": nombre, "cantidad": cantidad} for nombre, cantidad in cur.fetchall()]

            cur.execute(
                """SELECT COUNT(*), COUNT(*) FILTER (WHERE c.asesor_id IS NOT NULL)
                   FROM conversaciones c
                   WHERE c.iniciado_en >= %s AND c.iniciado_en < %s""",
                (fecha_desde, fecha_hasta),
            )
            total, total_atendidas = cur.fetchone()

            # Detalle por hora del día (hora de Lima): total y atendidas por un asesor.
            cur.execute(
                """SELECT EXTRACT(HOUR FROM c.iniciado_en AT TIME ZONE 'America/Lima')::int AS hora,
                          COUNT(*), COUNT(*) FILTER (WHERE c.asesor_id IS NOT NULL)
                   FROM conversaciones c
                   WHERE c.iniciado_en >= %s AND c.iniciado_en < %s
                   GROUP BY hora""",
                (fecha_desde, fecha_hasta),
            )
            _h = {hora: (t, a) for hora, t, a in cur.fetchall()}
            por_hora = [{"hora": h, "cantidad": _h.get(h, (0, 0))[0], "atendidas": _h.get(h, (0, 0))[1]}
                        for h in range(24)]

            # Mapa día × hora (solo si el período es de hasta 31 días, para que se pueda leer).
            por_dia_hora = []
            if (fecha_hasta - fecha_desde).days <= 31:
                cur.execute(
                    """SELECT (c.iniciado_en AT TIME ZONE 'America/Lima')::date AS dia,
                              EXTRACT(HOUR FROM c.iniciado_en AT TIME ZONE 'America/Lima')::int AS hora,
                              COUNT(*)
                       FROM conversaciones c
                       WHERE c.iniciado_en >= %s AND c.iniciado_en < %s
                       GROUP BY dia, hora ORDER BY dia, hora""",
                    (fecha_desde, fecha_hasta),
                )
                por_dia_hora = [{"fecha": d.isoformat(), "hora": h, "cantidad": n} for d, h, n in cur.fetchall()]

            por_origen, por_pagina, por_intencion = _estadisticas_origen(conn, cur, fecha_desde, fecha_hasta)

            por_metodo_token = []
            try:
                cur.execute("SAVEPOINT sp_metodo")
                cur.execute(
                    """SELECT h.hito, COUNT(*) FROM conversacion_hitos h
                       JOIN conversaciones c ON c.id = h.conversacion_id
                       WHERE h.hito IN ('metodo_sms', 'metodo_sms_reenviado', 'metodo_llamada', 'metodo_whatsapp',
                                        'metodo_supervisor', 'metodo_sin_verificar')
                         AND c.iniciado_en >= %s AND c.iniciado_en < %s
                       GROUP BY h.hito""",
                    (fecha_desde, fecha_hasta),
                )
                cuentas = {h[len("metodo_"):]: n for h, n in cur.fetchall()}
                cur.execute("RELEASE SAVEPOINT sp_metodo")
                por_metodo_token = [
                    {"metodo": etiqueta, "cantidad": cuentas.get(clave, 0)}
                    for clave, etiqueta in (("sms", "SMS (primer envío)"), ("sms_reenviado", "SMS reenviado"),
                                            ("llamada", "Llamada"), ("whatsapp", "WhatsApp"),
                                            ("supervisor", "Validado por supervisor"),
                                            ("sin_verificar", "Sin código («No me llega», entró sin validar)"))
                ]
            except Exception:
                cur.execute("ROLLBACK TO SAVEPOINT sp_metodo")

            verificacion = _estadisticas_verificacion(cur, fecha_desde, fecha_hasta)

            sin_cerrar_detalle, sin_cerrar_pasos = _detalle_conversaciones(
                cur, fecha_desde, fecha_hasta, "c.etiqueta_cierre_id IS NULL")
            sin_opcion_detalle, sin_opcion_pasos = _detalle_conversaciones(
                cur, fecha_desde, fecha_hasta, "c.campana_id IS NULL")

            # Embudo. Si existe la tabla de hitos (migracion_hitos_embudo.sql) se
            # calcula con lo que realmente ocurrió en cada conversación, desde la
            # fecha en que se empezó a registrar. Si no, se usa la aproximación
            # por el nodo donde quedó parada cada conversación.
            embudo = None
            embudo_desde = None
            try:
                cur.execute("SAVEPOINT sp_embudo")
                cur.execute("SELECT MIN(creado_en) FROM conversacion_hitos")
                primero = cur.fetchone()[0]
                if primero is not None:
                    desde_e = max(fecha_desde, primero)
                    cur.execute(
                        """SELECT COUNT(*),
                                  COUNT(*) FILTER (WHERE h.vio_menu),
                                  COUNT(*) FILTER (WHERE h.eligio_opcion),
                                  COUNT(*) FILTER (WHERE h.verificado OR h.reconocido),
                                  COUNT(*) FILTER (WHERE h.verificado),
                                  COUNT(*) FILTER (WHERE h.reconocido),
                                  COUNT(*) FILTER (WHERE h.pidio_codigo),
                                  COUNT(*) FILTER (WHERE h.entro_flujo),
                                  COUNT(*) FILTER (WHERE h.asesor),
                                  COUNT(*) FILTER (WHERE h.cierre_bot),
                                  COUNT(*) FILTER (WHERE NOT EXISTS (
                                      SELECT 1 FROM mensajes mu
                                      WHERE mu.conversacion_id = c.id AND mu.emisor_tipo = 'usuario')
                                      AND NOT h.eligio_opcion)
                           FROM conversaciones c
                           LEFT JOIN LATERAL (
                               SELECT bool_or(hito = 'vio_menu') AS vio_menu,
                                      bool_or(hito = 'eligio_opcion') AS eligio_opcion,
                                      bool_or(hito = 'verificado') AS verificado,
                                      bool_or(hito = 'reconocido') AS reconocido,
                                      bool_or(hito = 'pidio_codigo') AS pidio_codigo,
                                      bool_or(hito = 'entro_flujo') AS entro_flujo,
                                      bool_or(hito = 'asesor') AS asesor,
                                      bool_or(hito = 'cierre_bot') AS cierre_bot
                               FROM conversacion_hitos x WHERE x.conversacion_id = c.id
                           ) h0 ON TRUE
                           CROSS JOIN LATERAL (SELECT COALESCE(h0.vio_menu, FALSE) AS vio_menu,
                                      COALESCE(h0.eligio_opcion, FALSE) AS eligio_opcion,
                                      COALESCE(h0.verificado, FALSE) AS verificado,
                                      COALESCE(h0.reconocido, FALSE) AS reconocido,
                                      COALESCE(h0.pidio_codigo, FALSE) AS pidio_codigo,
                                      COALESCE(h0.entro_flujo, FALSE) AS entro_flujo,
                                      COALESCE(h0.asesor, FALSE) AS asesor,
                                      COALESCE(h0.cierre_bot, FALSE) AS cierre_bot) h
                           WHERE c.iniciado_en >= %s AND c.iniciado_en < %s""",
                        (desde_e, fecha_hasta),
                    )
                    (e_total, e_menu, e_eligio, e_ident, e_sms, e_recon, e_pidio_cod,
                     e_flujo, e_asesor, e_cierre, e_sin_hacer) = cur.fetchone()
                    embudo_desde = desde_e.date().isoformat() if hasattr(desde_e, "date") else str(desde_e)
                    embudo = [
                        {"paso": "Abrió el chat", "cantidad": e_total,
                         "nota": f"{e_sin_hacer} no hicieron nada"},
                        {"paso": "Vio el saludo / menú", "cantidad": e_menu},
                        {"paso": "Eligió una opción", "cantidad": e_eligio},
                        {"paso": "Quedó identificado", "cantidad": e_ident,
                         "nota": f"{e_sms} con código SMS · {e_recon} ya reconocidos (sin pedir datos)"},
                        {"paso": "Entró a un flujo", "cantidad": e_flujo},
                        {"paso": "Llegó a un asesor", "cantidad": e_asesor, "sin_caida": True},
                        {"paso": "Terminó dentro del bot", "cantidad": e_cierre, "sin_caida": True,
                         "nota": f"{e_pidio_cod} conversaciones recibieron SMS"},
                    ]
                cur.execute("RELEASE SAVEPOINT sp_embudo")
            except Exception:
                cur.execute("ROLLBACK TO SAVEPOINT sp_embudo")
                embudo = None

            if embudo is None:
                cur.execute(
                    """SELECT COUNT(*),
                              COUNT(*) FILTER (WHERE c.estado = 'bot' AND c.nodo_actual = 'webchat_pide_celular'),
                              COUNT(*) FILTER (WHERE c.estado = 'bot'
                                               AND c.nodo_actual IN ('webchat_pide_nombre', 'webchat_valida_pide_codigo')),
                              COUNT(*) FILTER (WHERE c.estado = 'bot' AND c.nodo_actual = 'webchat_menu_principal'),
                              COUNT(*) FILTER (WHERE c.campana_id IS NOT NULL),
                              COUNT(*) FILTER (WHERE NOT EXISTS (
                                  SELECT 1 FROM mensajes mu
                                  WHERE mu.conversacion_id = c.id AND mu.emisor_tipo = 'usuario')),
                              COUNT(*) FILTER (WHERE c.estado = 'bot'
                                               AND c.nodo_actual IN ('webchat_bienvenida', 'webchat_gate'))
                       FROM conversaciones c
                       WHERE c.iniciado_en >= %s AND c.iniciado_en < %s""",
                    (fecha_desde, fecha_hasta),
                )
                (f_total, f_celular, f_token, f_menu, f_derivadas,
                 f_sin_escribir, f_bienvenida) = cur.fetchone()
                # Flujo nuevo: saludo con menú -> (al elegir una opción) celular +
                # código -> flujo elegido. Flujo anterior: celular -> código -> menú.
                # Los pasos son acumulativos, así que sirven para los dos (y para
                # periodos que mezclan ambos); "Vio el saludo y eligió" solo resta
                # a quienes se quedaron en la bienvenida.
                paso1b = f_total - f_bienvenida
                paso2 = paso1b - f_celular
                paso3 = paso2 - f_token
                paso4 = paso3 - f_menu
                embudo = [
                    {"paso": "Abrió el chat", "cantidad": f_total, "nota": f"{f_sin_escribir} no hicieron nada"},
                    {"paso": "Eligió una opción del saludo", "cantidad": paso1b,
                     "nota": "solo aplica desde que se activó el saludo con menú"},
                    {"paso": "Ingresó su celular", "cantidad": paso2},
                    {"paso": "Superó la validación (token)", "cantidad": paso3},
                    {"paso": "Entró a un flujo / eligió del menú", "cantidad": paso4},
                    {"paso": "Llegó a un asesor", "cantidad": f_derivadas},
                ]

            # Tiempo promedio de respuesta por asesor y por campaña.
            #
            # mensajes NO guarda qué asesor específico mandó cada mensaje
            # (solo emisor_tipo = 'usuario'/'asesor'/'bot'/'supervisor'), así
            # que cada mensaje 'asesor' se atribuye al asesor ASIGNADO a esa
            # conversación (c.asesor_id) — si hubo una transferencia, los
            # mensajes de antes y después quedan a nombre del asesor actual;
            # es una aproximación razonable dado el esquema.
            #
            # Se mide el tiempo entre cada mensaje del usuario y la siguiente
            # respuesta del asesor (pares consecutivos usuario→asesor), y solo
            # se cuentan los que ocurrieron DESPUÉS de que la conversación ya
            # estaba asignada (mensaje_usuario.enviado_en >= c.asignado_en) —
            # así no se le carga al asesor el tiempo que la conversación
            # esperó en cola antes de que alguien la tomara.
            filtro_campana = ("AND " + _sql_campanas(campanas_filtro)) if campanas_filtro is not None else ""
            cur.execute(
                f"""
                WITH pares AS (
                    SELECT
                        m.conversacion_id,
                        m.enviado_en AS respuesta_en,
                        LAG(m.emisor_tipo) OVER w AS anterior_tipo,
                        LAG(m.enviado_en) OVER w AS anterior_en
                    FROM mensajes m
                    WHERE m.emisor_tipo IN ('usuario', 'asesor')
                    WINDOW w AS (PARTITION BY m.conversacion_id ORDER BY m.enviado_en)
                )
                SELECT
                    COALESCE(a.nombre_display, 'Sin asignar') AS asesor,
                    COALESCE(cam.nombre, 'Sin campaña') AS campana,
                    AVG(EXTRACT(EPOCH FROM (p.respuesta_en - p.anterior_en))) AS promedio_segundos,
                    COUNT(*) AS cantidad
                FROM pares p
                JOIN conversaciones c ON c.id = p.conversacion_id
                LEFT JOIN asesores a ON a.id = c.asesor_id
                LEFT JOIN campanas cam ON cam.id = c.campana_id
                WHERE p.anterior_tipo = 'usuario'
                  AND c.asesor_id IS NOT NULL
                  AND c.asignado_en IS NOT NULL
                  AND p.anterior_en >= c.asignado_en
                  AND p.respuesta_en >= %s AND p.respuesta_en < %s
                  {filtro_campana}
                GROUP BY a.nombre_display, cam.nombre
                ORDER BY promedio_segundos DESC
                """,
                (fecha_desde, fecha_hasta),
            )
            tiempos_respuesta = [
                {
                    "asesor": asesor, "campana": campana,
                    "promedio_segundos": round(float(promedio_segundos), 1),
                    "cantidad": cantidad,
                }
                for asesor, campana, promedio_segundos, cantidad in cur.fetchall()
            ]
    finally:
        release_connection(conn)

    # Campaña backoffice (tareas de plan de salud): una campaña más. Sus tareas no son conversaciones, así que no
    # cambian los totales; aparecen en "Por campaña", en "Por asesor" y con su propio bloque de indicadores.
    backoffice = None
    bo_id = _id_campana_backoffice()
    if bo_id is not None and (campanas_filtro is None or bo_id in campanas_filtro):
        backoffice = planes.estadisticas(fecha_desde, fecha_hasta)
    if backoffice and backoffice["solicitudes"]:
        por_campana = sorted(por_campana + [{"campana": "backoffice (tareas de plan de salud)",
                                             "cantidad": backoffice["solicitudes"]}],
                             key=lambda r: -r["cantidad"])
        por_asesor = sorted(por_asesor + [{"asesor": f'{a["asesor"]} · tareas backoffice',
                                           "cantidad": a["atendidas"] + a["rechazadas"] + a["en_curso"]}
                                          for a in backoffice["por_asesor"]],
                            key=lambda r: -r["cantidad"])

    return {
        "backoffice": backoffice,
        "total": total,
        "total_atendidas": total_atendidas,
        "por_dia": por_dia,
        "celulares_por_dia": celulares_por_dia,
        "celulares_por_mes": celulares_por_mes,
        "celulares_unicos_total": celulares_unicos_total,
        "por_hora": por_hora,
        "por_dia_hora": por_dia_hora,
        "por_asesor": por_asesor,
        "por_etiqueta": por_etiqueta,
        "por_campana": por_campana,
        "tiempos_respuesta": tiempos_respuesta,
        "sin_cerrar_detalle": sin_cerrar_detalle,
        "sin_cerrar_pasos": sin_cerrar_pasos,
        "sin_opcion_detalle": sin_opcion_detalle,
        "sin_opcion_pasos": sin_opcion_pasos,
        "embudo": embudo,
        "embudo_desde": embudo_desde,
        "por_origen": por_origen,
        "por_intencion": por_intencion,
        "por_metodo_token": por_metodo_token,
        "verificacion": verificacion,
        "por_pagina": por_pagina,
    }


def _id_campana_backoffice():
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM campanas WHERE codigo = %s", (planes.CAMPANA_BACKOFFICE,))
            fila = cur.fetchone()
        conn.rollback()
        return fila[0] if fila else None
    finally:
        release_connection(conn)


def _rango_dashboard(desde: str, hasta: str):
    try:
        d_desde = datetime.strptime(desde, "%Y-%m-%d").date()
        d_hasta = datetime.strptime(hasta, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="Fechas inválidas (usar YYYY-MM-DD)")
    if d_hasta < d_desde:
        raise HTTPException(status_code=400, detail="'hasta' debe ser igual o posterior a 'desde'")
    return (d_desde, d_hasta,
            datetime.combine(d_desde, datetime.min.time()).replace(tzinfo=LIMA_TZ),
            datetime.combine(d_hasta, datetime.min.time()).replace(tzinfo=LIMA_TZ) + timedelta(days=1))


# Encuesta abierta desde el enlace del SMS (?es=<código>): el widget la muestra sin iniciar una conversación.
@app.get("/widget/encuesta-sms/{codigo}")
def encuesta_sms_abrir(codigo: str, request: Request):
    _limitar_push(request, "encuesta_sms", 20, 60)
    return encuesta.abrir_por_sms(codigo)


@app.post("/widget/encuesta-sms/{codigo}/responder")
async def encuesta_sms_responder(codigo: str, request: Request):
    _limitar_push(request, "encuesta_sms_resp", 10, 60)
    try:
        cuerpo = await request.json()
    except Exception:
        cuerpo = {}
    respuestas = cuerpo.get("respuestas") if isinstance(cuerpo, dict) else None
    r = await asyncio.to_thread(encuesta.responder_por_sms, codigo, respuestas if isinstance(respuestas, dict) else {})
    eid = r.pop("encuesta_id", None)
    if r.get("ok") and eid:
        _tarea_de_fondo(_despues_de_encuesta(eid))
    return r


@app.post("/widget/encuesta-sms/{codigo}/omitir")
def encuesta_sms_omitir(codigo: str, request: Request):
    _limitar_push(request, "encuesta_sms_resp", 10, 60)
    return encuesta.omitir_por_sms(codigo)


# ---------------------------------------------------------------------------
# Autorización de entrega de reporte de siniestralidad (siniestralidad.py): página pública del cliente
# (enlace único que envía el asesor), foto del documento, datos y firma.
# ---------------------------------------------------------------------------
_MAX_FOTO_DOCUMENTO = 15 * 1024 * 1024
_MAX_FIRMA = 2 * 1024 * 1024


def _headers_siniestralidad() -> dict:
    return {
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
        "X-Robots-Tag": "noindex, nofollow",
        "Referrer-Policy": "no-referrer",          # el token va en la URL: que no salga a otros sitios
        "Content-Security-Policy": (
            "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: blob:; font-src 'self'; connect-src 'self'; object-src 'none'; "
            "base-uri 'self'; form-action 'self'; frame-ancestors 'none'"),
    }


def _ip_de(request: Request) -> str:
    return (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "")).split(",")[0].strip()


@app.get("/siniestralidad/{token}")
def siniestralidad_pagina(token: str, request: Request):
    _limitar_push(request, "sin_pagina", 30, 60)
    return FileResponse("static/siniestralidad.html", media_type="text/html; charset=utf-8",
                        headers=_headers_siniestralidad())


@app.get("/siniestralidad/{token}/datos")
async def siniestralidad_datos(token: str, request: Request):
    _limitar_push(request, "sin_datos", 30, 60)
    r = await asyncio.to_thread(siniestralidad.datos_cliente, token)
    return JSONResponse(r["body"], status_code=r["status"], headers={"Cache-Control": "no-store"})


@app.post("/siniestralidad/{token}/documento")
async def siniestralidad_documento(token: str, request: Request, lado: str = Form(...),
                                   file: UploadFile = File(...)):
    _limitar_push(request, "sin_documento", 12, 60)
    contenido = await file.read()
    if not contenido or len(contenido) > _MAX_FOTO_DOCUMENTO:
        return JSONResponse({"ok": False, "motivo": "La foto pesa demasiado (máximo 15 MB)."}, status_code=400)
    norm = await asyncio.to_thread(_normalizar_imagen, contenido, file.content_type or "", file.filename or "")
    if norm is None:
        return JSONResponse({"ok": False, "motivo": "El archivo no es una foto. Sube una imagen de tu documento."},
                            status_code=400)
    contenido, extension, tipo = norm
    if extension not in ("jpg", "jpeg", "png", "webp"):
        return JSONResponse({"ok": False, "motivo": "Formato de imagen no admitido. Toma la foto de nuevo."},
                            status_code=400)
    r = await asyncio.to_thread(siniestralidad.guardar_documento, token, lado, contenido, extension, tipo)
    return JSONResponse(r["body"], status_code=r["status"])


@app.post("/siniestralidad/{token}/adjunto")
async def siniestralidad_adjunto(token: str, request: Request, categoria: str = Form(...),
                                 file: UploadFile = File(...)):
    """Solicitud de reembolso: hoja del médico o comprobante (foto o PDF)."""
    _limitar_push(request, "sin_adjunto", 20, 60)
    contenido = await file.read(_MAX_FOTO_DOCUMENTO + 1)
    if not contenido or len(contenido) > _MAX_FOTO_DOCUMENTO:
        return JSONResponse({"ok": False, "motivo": "El archivo pesa demasiado (máximo 15 MB)."}, status_code=400)
    if contenido[:5] == b"%PDF-":
        extension, tipo = "pdf", "application/pdf"
    else:
        norm = await asyncio.to_thread(_normalizar_imagen, contenido, file.content_type or "", file.filename or "")
        if norm is None or norm[1] not in ("jpg", "jpeg", "png", "webp"):
            return JSONResponse({"ok": False, "motivo": "Sube una foto o un PDF."}, status_code=400)
        contenido, extension, tipo = norm
    r = await asyncio.to_thread(siniestralidad.guardar_adjunto, token, categoria, contenido, extension, tipo,
                                file.filename or "")
    return JSONResponse(r["body"], status_code=r["status"])


@app.post("/siniestralidad/{token}/adjunto/borrar")
async def siniestralidad_adjunto_borrar(token: str, request: Request, id: str = Form(...)):
    _limitar_push(request, "sin_adjunto_borrar", 30, 60)
    r = await asyncio.to_thread(siniestralidad.borrar_adjunto, token, id)
    return JSONResponse(r["body"], status_code=r["status"])


@app.post("/siniestralidad/{token}/leer")
async def siniestralidad_leer(token: str, request: Request):
    _limitar_push(request, "sin_leer", 12, 60)
    r = await asyncio.to_thread(siniestralidad.leer_guardado, token)
    return JSONResponse(r["body"], status_code=r["status"])


@app.post("/siniestralidad/{token}/firmar")
async def siniestralidad_firmar(token: str, request: Request, datos: str = Form(...),
                                firma: UploadFile = File(...)):
    _limitar_push(request, "sin_firmar", 6, 60)
    try:
        formulario = json.loads(datos)
    except (TypeError, ValueError):
        return JSONResponse({"ok": False, "motivo": "Datos inválidos."}, status_code=400)
    firma_png = await firma.read(_MAX_FIRMA + 1)
    if len(firma_png) > _MAX_FIRMA:
        return JSONResponse({"ok": False, "motivo": "La firma es demasiado grande."}, status_code=400)
    r = await asyncio.to_thread(siniestralidad.firmar, token, formulario, firma_png, _ip_de(request),
                                request.headers.get("user-agent") or "")
    if r.get("entrega"):
        try:
            await _entregar_siniestralidad(r["entrega"])
        except Exception:  # noqa: BLE001 — ya quedó firmado y guardado; el aviso en vivo es lo de menos
            logger.warning("siniestralidad: no se pudo avisar la firma en vivo", exc_info=True)
    return JSONResponse(r["body"], status_code=r["status"])


async def _entregar_siniestralidad(e: dict):
    """El PDF firmado llega a la consola: como archivo del cliente en la conversación (si sigue abierta) y como
    aviso al asesor que lo pidió (y al que la tiene ahora, si es otro)."""
    conv = e.get("conversacion_id")
    if e.get("mensaje_id") and conv:
        actual = e.get("asesor_actual")
        if actual and e.get("estado_conv") == "asignada":
            await manager.enviar_a_asesor(actual, {
                "type": "archivo_usuario",
                "payload": {"conversacion_id": conv, "ruta": e["ruta_pdf"], "mensaje_id": e["mensaje_id"],
                            "respondido_a": None}})
        await manager.notificar_escuchas(conv, {
            "type": "mensaje_conversacion",
            "payload": {"conversacion_id": conv, "emisor_tipo": "usuario",
                        "texto": e.get("titulo_mensaje") or "📎 Autorización de siniestralidad firmada",
                        "ruta": e["ruta_pdf"], "mensaje_id": e["mensaje_id"]}})
        if e.get("texto_cliente"):
            await manager.enviar_a_widget(conv, {"type": "mensaje_bot", "payload": {"texto": e["texto_cliente"]}})
    aviso = {k: e.get(k) for k in ("solicitud_id", "conversacion_id", "ruta_pdf", "nombre_pdf", "nombre", "contrato",
                                   "n_documento", "dependientes", "firmado", "alerta", "estado_conv", "formato",
                                   "texto_asesor")}
    aviso["en_conversacion"] = bool(e.get("mensaje_id")) and e.get("estado_conv") == "asignada"
    if (not e.get("asesor_id") or e.get("formato") in siniestralidad.FORMATOS_SIEMPRE_BACKOFFICE) and e.get("solicitud_id"):
        # Trámite de autoservicio (o constancia de afiliación/desafiliación): el cliente firmó -> pasa a «por atender» en la pestaña Tareas del backoffice.
        with contextlib.suppress(Exception):
            await _plan_asignar_y_avisar()   # por si nadie lo tenía asignado todavía
            bo = await asyncio.to_thread(siniestralidad.asesor_backoffice_de, e["solicitud_id"])
            if bo:
                await _enviar_tareas(bo)
                await manager.enviar_a_asesor(bo, {"type": "tramite_firmado", "payload": {
                    "texto": f"✅ {e.get('nombre') or 'Un cliente'} firmó su trámite: ya lo puedes atender."}})
    for asesor in {e.get("asesor_id"), e.get("asesor_actual") if e.get("estado_conv") == "asignada" else None} - {None}:
        with contextlib.suppress(Exception):
            await manager.enviar_a_asesor(asesor, {"type": "siniestralidad_firmada", "payload": aviso})


async def _siniestralidad_asesor(tipo: str, payload: dict, asesor_id: int) -> dict:
    """Acciones del botón "📄 Formatos" de la consola del asesor (siniestralidad, latencia, reembolso)."""
    if tipo == "siniestralidad_abrir":
        bandeja = await asyncio.to_thread(siniestralidad.bandeja_asesor, asesor_id)
        return {"accion": "abrir", "ok": True, "correo_configurado": siniestralidad.correo_configurado(),
                "conversacion_id": payload.get("conversacion_id"), "bandeja": bandeja,
                "vigencia_horas": siniestralidad.VIGENCIA_HORAS,
                "formatos": {k: {"titulo": v["titulo"], "vigencia_horas": v["vigencia_horas"]}
                             for k, v in siniestralidad.FORMATOS.items()}}
    if tipo == "siniestralidad_anular":
        ok = await asyncio.to_thread(siniestralidad.anular, asesor_id, payload.get("id"))
        bandeja = await asyncio.to_thread(siniestralidad.bandeja_asesor, asesor_id)
        return {"accion": "anular", "ok": ok, "bandeja": bandeja,
                "motivo": "" if ok else "Ese enlace ya no se puede anular."}
    # siniestralidad_enviar
    conv = payload.get("conversacion_id")
    try:
        conv = int(conv)
    except (TypeError, ValueError):
        return {"accion": "enviar", "ok": False, "motivo": "Abre la conversación del cliente."}
    if await asyncio.to_thread(_obtener_asesor_actual, conv) != asesor_id:
        return {"accion": "enviar", "ok": False, "motivo": "Esta conversación ya no está a tu cargo."}
    r = await asyncio.to_thread(siniestralidad.crear_solicitud, conv, asesor_id, payload)
    if r.get("ok") and r.get("por_chat"):
        texto = siniestralidad.texto_chat(r["url"], r["vence"], r.get("formato"))
        await asyncio.to_thread(_guardar_mensaje_bot_texto, conv, texto)
        await manager.enviar_a_widget(conv, {"type": "mensaje_bot", "payload": {"texto": texto}})
        await manager.notificar_escuchas(conv, {
            "type": "mensaje_conversacion",
            "payload": {"conversacion_id": conv, "emisor_tipo": "bot", "texto": texto}})
        await manager.enviar_a_asesor(asesor_id, {"type": "aviso_automatico_cliente",
                                                  "payload": {"conversacion_id": conv,
                                                              "texto": "Enlace: " + siniestralidad.FORMATOS[
                                                                  siniestralidad.formato_de(r.get("formato"))]["titulo"]}})
    if r.get("ok"):
        r["bandeja"] = await asyncio.to_thread(siniestralidad.bandeja_asesor, asesor_id)
        if siniestralidad.formato_de(payload.get("formato")) in siniestralidad.FORMATOS_SIEMPRE_BACKOFFICE:
            await _plan_asignar_y_avisar()   # las constancias (afiliación/desafiliación) le llegan como tarea al backoffice
    return dict(r, accion="enviar", conversacion_id=conv)


# ---- Menú «Formatos» (asesor y supervisor): envío por correo sin conversación y búsqueda de firmados ----
@app.get("/formatos/opciones")
async def formatos_opciones(authorization: str | None = Header(None)):
    asesor_id = await asyncio.to_thread(_verificar_staff, authorization)
    return {"ok": True, "correo_configurado": siniestralidad.correo_configurado(),
            "formatos": {k: {"titulo": v["titulo"], "vigencia_horas": v["vigencia_horas"]}
                         for k, v in siniestralidad.FORMATOS.items()},
            "enviados": await asyncio.to_thread(siniestralidad.bandeja_asesor, asesor_id, 15, True)}


@app.post("/formatos/enviar")
async def formatos_enviar(request: Request, authorization: str | None = Header(None)):
    asesor_id = await asyncio.to_thread(_verificar_staff, authorization)
    try:
        datos = await request.json()
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="Solicitud inválida")
    r = await asyncio.to_thread(siniestralidad.enviar_por_correo, asesor_id, datos if isinstance(datos, dict) else {})
    if r.get("ok"):
        r["enviados"] = await asyncio.to_thread(siniestralidad.bandeja_asesor, asesor_id, 15, True)
        if siniestralidad.formato_de((datos if isinstance(datos, dict) else {}).get("formato")) in siniestralidad.FORMATOS_SIEMPRE_BACKOFFICE:
            await _plan_asignar_y_avisar()   # las constancias (afiliación/desafiliación) le llegan como tarea al backoffice
    return r


@app.post("/formatos/anular")
async def formatos_anular(request: Request, authorization: str | None = Header(None)):
    asesor_id = await asyncio.to_thread(_verificar_staff, authorization)
    try:
        datos = await request.json()
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="Solicitud inválida")
    ok = await asyncio.to_thread(siniestralidad.anular, asesor_id, (datos or {}).get("id"))
    return {"ok": ok, "motivo": "" if ok else "Ese enlace ya no se puede anular.",
            "enviados": await asyncio.to_thread(siniestralidad.bandeja_asesor, asesor_id, 15, True)}


@app.get("/formatos/firmados")
async def formatos_firmados(q: str = "", authorization: str | None = Header(None)):
    """Formatos firmados de un cliente, por correo, celular o documento (búsqueda exacta)."""
    await asyncio.to_thread(_verificar_staff, authorization)
    return await asyncio.to_thread(siniestralidad.buscar_firmados, q)


@app.get("/formatos/seguimiento")
async def formatos_seguimiento(estado: str = "", formato: str = "", origen: str = "", q: str = "", dias: int = 30,
                               authorization: str | None = Header(None)):
    """Últimos formatos enviados (por asesor o por autoservicio del cliente) con su estado: pendiente por firmar,
    abierto, firmado, atendido, vencido o anulado. Lo ve todo el personal (asesores y supervisores)."""
    await asyncio.to_thread(_verificar_staff, authorization)
    return await asyncio.to_thread(siniestralidad.listar_seguimiento, estado, formato, origen, q, dias)


@app.get("/formatos/resumen")
async def formatos_resumen(dias: int = 7, origen: str = "cliente", authorization: str | None = Header(None)):
    """Resumen para el supervisor: trámites por atender, atendidos, sin asignar, tiempos y carga por asesor."""
    await asyncio.to_thread(_verificar_supervisor, authorization)
    return await asyncio.to_thread(siniestralidad.resumen_tramites, dias, origen)


@app.post("/formatos/atendido")
async def formatos_atendido(request: Request, authorization: str | None = Header(None)):
    staff_id = await asyncio.to_thread(_verificar_staff, authorization)
    try:
        datos = await request.json()
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="Solicitud inválida")
    datos = datos if isinstance(datos, dict) else {}
    return await asyncio.to_thread(siniestralidad.marcar_atendido, staff_id, datos.get("id"),
                                   bool(datos.get("atendido", True)))


# ---- Módulo «Documentación de reembolsos» (reembolso_doc.py): archivos del cliente + auditoría médica ----
def _respuesta_doc(r: dict):
    """Los errores de reembolso_doc llevan su propio código HTTP."""
    if r.get("ok"):
        return r
    return JSONResponse(status_code=int(r.get("status") or 400), content={"ok": False, "motivo": r.get("motivo", "")})


@app.get("/reembolsos/lista")
async def reembolsos_lista(estado: str = "", q: str = "", desde: str = "", hasta: str = "",
                           authorization: str | None = Header(None)):
    asesor_id = await asyncio.to_thread(_verificar_staff, authorization)
    return _respuesta_doc(await asyncio.to_thread(reembolso_doc.listar, asesor_id, estado, q, desde, hasta))


@app.get("/ia/uso")
async def ia_uso(dias: int = 7, authorization: str | None = Header(None)):
    """Tokens y costo estimado de la IA (Vertex AI) por tarea y modelo. Solo supervisor."""
    await asyncio.to_thread(_verificar_supervisor, authorization)
    return await asyncio.to_thread(planes.resumen_uso, dias)


@app.get("/reembolsos/auditores")
async def reembolsos_auditores(authorization: str | None = Header(None)):
    await asyncio.to_thread(_verificar_supervisor, authorization)
    return _respuesta_doc(await asyncio.to_thread(reembolso_doc.listar_auditores))


@app.post("/reembolsos/auditores")
async def reembolsos_marcar_auditor(request: Request, authorization: str | None = Header(None)):
    await asyncio.to_thread(_verificar_supervisor, authorization)
    try:
        datos = await request.json()
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="Solicitud inválida")
    datos = datos if isinstance(datos, dict) else {}
    return _respuesta_doc(await asyncio.to_thread(reembolso_doc.marcar_auditor, datos.get("asesor_id"),
                                                  bool(datos.get("auditor"))))


@app.get("/reembolsos/{sid:int}")
async def reembolsos_detalle(sid: int, q: str = "", authorization: str | None = Header(None)):
    asesor_id = await asyncio.to_thread(_verificar_staff, authorization)
    return _respuesta_doc(await asyncio.to_thread(reembolso_doc.detalle, asesor_id, sid, q))


@app.post("/reembolsos/{sid:int}/auditoria")
async def reembolsos_auditoria(sid: int, request: Request, authorization: str | None = Header(None)):
    asesor_id = await asyncio.to_thread(_verificar_staff, authorization)
    try:
        datos = await request.json()
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="Solicitud inválida")
    return _respuesta_doc(await asyncio.to_thread(reembolso_doc.accion, asesor_id, sid, datos))


@app.get("/reembolsos/{sid:int}/archivo")
def reembolsos_archivo(sid: int, archivo: str, token: str | None = None, q: str = ""):
    """Abre un archivo del reembolso (se llama desde un <a> o <img>, por eso el token de 5 min va en la URL, igual que
    /archivo-receta). A diferencia de /archivo-receta, aquí se comprueba que la cuenta pueda ver ESE reembolso y se
    registra el acceso."""
    asesor_id = _verificar_staff_por_query(token)
    r = reembolso_doc.ruta_archivo(asesor_id, sid, archivo, q)
    if not r.get("ok"):
        raise HTTPException(status_code=int(r.get("status") or 404), detail=r.get("motivo") or "No disponible")
    return RedirectResponse(_generar_url_firmada(r["ruta"], minutos=10), headers={"Cache-Control": "no-store"})


@app.get("/dashboard/rendimiento")
def rendimiento_dashboard(desde: str, hasta: str, authorization: str | None = Header(None)):
    """Vista «Rendimiento» del dashboard (solo supervisor máximo): memoria, CPU, peticiones, bloqueos, reinicios,
    base de datos e IA del plan de salud. Ver monitoreo.py."""
    _verificar_supervisor_maximo(authorization)
    _, _, f_desde, f_hasta = _rango_dashboard(desde, hasta)
    widget, asesores, supervisores = _ws_abiertos()
    return monitoreo.datos(f_desde, f_hasta, {
        "ws_widget": widget, "ws_asesores": asesores, "ws_supervisores": supervisores,
        "bd_en_uso": _bd_en_uso(), "bd_max": _db_max_conexiones(), "hilos": threading.active_count()})


def _filtro_conexiones(desde: str, hasta: str, campana_id: int | None, authorization: str | None):
    """Solo supervisores: el supervisor máximo ve a todos; el de campaña, a los asesores de sus campañas."""
    alcance = supervisor.obtener_alcance(_verificar_supervisor(authorization))
    d_desde, d_hasta, _, _ = _rango_dashboard(desde, hasta)
    if (d_hasta - d_desde).days >= conexiones.MAX_DIAS:
        raise HTTPException(status_code=400, detail=f"Elige un rango de hasta {conexiones.MAX_DIAS} días")
    return d_desde, d_hasta, supervisor.campanas_efectivas(alcance, campana_id)


@app.get("/dashboard/conexiones")
def conexiones_dashboard(desde: str, hasta: str, campana_id: int | None = None, authorization: str | None = Header(None)):
    """Vista «Conexión»: horas conectadas, pausas y desconexiones por asesor y por día. Ver conexiones.py."""
    return conexiones.datos(*_filtro_conexiones(desde, hasta, campana_id, authorization))


@app.get("/dashboard/conexiones.xlsx")
def conexiones_excel(desde: str, hasta: str, campana_id: int | None = None, authorization: str | None = Header(None)):
    d1, d2, campanas_filtro = _filtro_conexiones(desde, hasta, campana_id, authorization)
    return Response(
        content=conexiones.exportar_xlsx(d1, d2, campanas_filtro),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="conexion_asesores_{d1.isoformat()}_a_{d2.isoformat()}.xlsx"',
                 "Cache-Control": "no-store"},
    )


def _db_max_conexiones() -> int:
    import db
    return getattr(db, "_MAX_WEBCHAT", 20)


@app.get("/dashboard/encuesta")
def encuesta_dashboard(desde: str, hasta: str, campana_id: int | None = None, authorization: str | None = Header(None)):
    """Resultados de la encuesta de satisfacción (encuestas ENVIADAS en el período). Ver encuesta.py."""
    alcance = supervisor.obtener_alcance(_verificar_editor(authorization))
    campanas_filtro = supervisor.campanas_efectivas(alcance, campana_id)
    _, _, f_desde, f_hasta = _rango_dashboard(desde, hasta)
    return encuesta.estadisticas(f_desde, f_hasta, campanas_filtro)


# ---- Seguimiento de la encuesta: avisar a los clientes que su pedido ya se atendió (ver seguimiento.py) ----
_tareas_fondo: set = set()


def _tarea_de_fondo(coro):
    t = asyncio.create_task(coro)
    _tareas_fondo.add(t)
    t.add_done_callback(_tareas_fondo.discard)


def _plantilla_agradecimiento() -> str | None:
    """Texto del agradecimiento si está activo en el Editor; None si está apagado."""
    if (supervisor.obtener_configuracion("agradecimiento_encuesta_activo") or "no").strip().lower() not in ("si", "sí"):
        return None
    return ((supervisor.obtener_configuracion("mensaje_agradecimiento_encuesta") or "").strip()
            or seguimiento.AGRADECIMIENTO_DEFAULT)


def _alerta_encuesta_a_asesor_activa() -> bool:
    return (supervisor.obtener_configuracion("alerta_encuesta_asesor") or "si").strip().lower() not in ("no", "0", "false")


async def _enviar_alerta_encuesta_asesor(asesor_id: int, caso: dict):
    await manager.enviar_a_asesor(asesor_id, {"type": "alerta_encuesta", "payload": {
        "texto": seguimiento.texto_alerta(caso), "tipo": caso["tipo"], "caso_id": caso["id"],
        "conversacion_id": caso["conversacion_id"], "respondida_en": caso.get("respondida_en")}})
    await asyncio.to_thread(seguimiento.marcar_alerta_asesor, caso["id"])


async def _despues_de_encuesta(encuesta_id: int):
    """Encuesta recién respondida: agradecimiento (si corresponde) y, si es un caso para revisar, alerta en la
    consola del supervisor máximo."""
    try:
        caso = await asyncio.to_thread(seguimiento.al_responder, encuesta_id, await asyncio.to_thread(_plantilla_agradecimiento))
        if not caso:
            return
        texto = seguimiento.texto_alerta(caso)
        for sid in manager.supervisores_conectados():
            if await asyncio.to_thread(supervisor.obtener_alcance, sid, True) is None:
                await manager.enviar_a_supervisor(sid, {"type": "alerta_encuesta", "payload": {
                    "texto": texto, "tipo": caso["tipo"], "caso_id": caso["id"], "conversacion_id": caso["conversacion_id"]}})
        # El mismo mensaje al asesor que lo atendió (nota 1 o 2); si no está conectado, lo verá al volver a entrar.
        if _alerta_encuesta_a_asesor_activa():
            asesor_id = await asyncio.to_thread(seguimiento.asesor_del_caso, caso["id"])
            if asesor_id and manager.asesor_conectado(asesor_id):
                await _enviar_alerta_encuesta_asesor(asesor_id, caso)
    except Exception:
        logger.warning("No se pudo revisar la encuesta %s después de responderla", encuesta_id, exc_info=True)


@app.get("/seguimiento/casos")
def seguimiento_casos(vista: str = "pendientes", authorization: str | None = Header(None)):
    _verificar_supervisor_maximo(authorization)
    r = seguimiento.listar_casos(vista != "atendidos")
    r["agradecimiento_activo"] = _plantilla_agradecimiento() is not None
    return r


@app.post("/seguimiento/casos/{caso_id}")
async def seguimiento_atender_caso(caso_id: int, request: Request, authorization: str | None = Header(None)):
    asesor_id = _verificar_supervisor_maximo(authorization)
    cuerpo = await request.json()
    cuerpo = cuerpo if isinstance(cuerpo, dict) else {}
    return await asyncio.to_thread(seguimiento.atender_caso, caso_id, str(cuerpo.get("estado") or ""),
                                   cuerpo.get("nota"), asesor_id)


@app.post("/seguimiento/agradecer-anteriores")
def seguimiento_agradecer_anteriores(authorization: str | None = Header(None)):
    _verificar_supervisor_maximo(authorization)
    plantilla = ((supervisor.obtener_configuracion("mensaje_agradecimiento_encuesta") or "").strip()
                 or seguimiento.AGRADECIMIENTO_DEFAULT)
    return seguimiento.agradecer_anteriores(plantilla)

@app.get("/seguimiento/mejoras")
def seguimiento_mejoras(authorization: str | None = Header(None)):
    _verificar_supervisor_maximo(authorization)
    try:
        mejoras = seguimiento.listar_mejoras()
    except seguimiento.FaltaMigracion:
        return {"disponible": False, **seguimiento.opciones_formulario()}
    return {"disponible": True, "registradas": mejoras, **seguimiento.opciones_formulario()}


@app.post("/seguimiento/mejoras")
async def seguimiento_crear_mejora(request: Request, authorization: str | None = Header(None)):
    asesor_id = _verificar_supervisor_maximo(authorization)
    datos = await request.json()
    return await asyncio.to_thread(seguimiento.guardar_mejora, datos if isinstance(datos, dict) else {}, asesor_id)


@app.put("/seguimiento/mejoras/{mejora_id}")
async def seguimiento_editar_mejora(mejora_id: int, request: Request, authorization: str | None = Header(None)):
    asesor_id = _verificar_supervisor_maximo(authorization)
    datos = await request.json()
    return await asyncio.to_thread(seguimiento.guardar_mejora, datos if isinstance(datos, dict) else {}, asesor_id, mejora_id)


@app.get("/seguimiento/mejoras/{mejora_id}/candidatos")
def seguimiento_candidatos(mejora_id: int, authorization: str | None = Header(None)):
    _verificar_supervisor_maximo(authorization)
    return seguimiento.candidatos(mejora_id)


@app.post("/seguimiento/mejoras/{mejora_id}/enviar")
async def seguimiento_enviar(mejora_id: int, request: Request, authorization: str | None = Header(None)):
    asesor_id = _verificar_supervisor_maximo(authorization)
    cuerpo = await request.json()
    claves = cuerpo.get("claves") if isinstance(cuerpo, dict) else None
    widget_url = (supervisor.obtener_configuracion("widget_url") or "").strip() or "https://sanitasperu.com/"
    r = await asyncio.to_thread(seguimiento.enviar, mejora_id, claves if isinstance(claves, list) else [],
                                asesor_id, _base_enlaces_sms(widget_url),
                                functools.partial(enviar_sms_danaconnect, tipo="seguimiento", enviado_por=asesor_id))
    # Quien está ahora mismo en el chat con el bot lo ve al instante.
    if r.get("ok") and r.get("usuarios"):
        try:
            for conv_id, usuario_id in await asyncio.to_thread(
                    seguimiento.conversaciones_con_bot, r["usuarios"], manager.widgets_conectados()):
                for texto in await asyncio.to_thread(seguimiento.entregar_pendientes, conv_id, usuario_id):
                    await manager.enviar_a_widget(conv_id, {"type": "mensaje_bot", "payload": {"texto": texto}})
        except Exception:
            logger.warning("No se pudo entregar al instante el aviso de seguimiento", exc_info=True)
    r.pop("usuarios", None)
    return r


@app.get("/dashboard/avisos")
def avisos_dashboard(desde: str, hasta: str, campana_id: int | None = None, authorization: str | None = Header(None)):
    """Qué tan rápido leen los clientes las respuestas del asesor y qué avisos (push / SMS) se les enviaron."""
    alcance = supervisor.obtener_alcance(_verificar_editor(authorization))
    campanas_filtro = supervisor.campanas_efectivas(alcance, campana_id)
    _, _, f_desde, f_hasta = _rango_dashboard(desde, hasta)
    return avisos_cliente.estadisticas(f_desde, f_hasta, campanas_filtro)


@app.get("/dashboard/encuesta.xlsx")
def encuesta_excel(desde: str, hasta: str, campana_id: int | None = None, authorization: str | None = Header(None)):
    """Excel con cada respuesta (incluye comentarios). Solo supervisores, como el reporte de conversaciones."""
    supervisor_id = _verificar_supervisor(authorization)
    campanas_filtro = supervisor.campanas_efectivas(supervisor.obtener_alcance(supervisor_id), campana_id)
    d1, d2, f_desde, f_hasta = _rango_dashboard(desde, hasta)
    contenido = encuesta.exportar_xlsx(f_desde, f_hasta, campanas_filtro,
                                       f"{d1.strftime('%d/%m/%Y')} al {d2.strftime('%d/%m/%Y')}")
    return Response(
        content=contenido,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="encuesta_satisfaccion_{d1.isoformat()}_a_{d2.isoformat()}.xlsx"',
                 "Cache-Control": "no-store"},
    )


@app.get("/dashboard/consultas")
def consultas_dashboard(desde: str, hasta: str, campana_id: int | None = None, authorization: str | None = Header(None)):
    """Qué es lo que más consultan: (1) botones del menú más tocados, (2) último botón
    que tocaron las conversaciones que NO llegaron a un asesor ("Sin opción") y
    (3) temas de lo que escriben, clasificados por palabras clave (temas_consulta.py).
    Va aparte de /dashboard/estadisticas para que, si falla o tarda, no afecte al resto."""
    alcance = supervisor.obtener_alcance(_verificar_editor(authorization))
    campanas_filtro = supervisor.campanas_efectivas(alcance, campana_id)
    try:
        d_desde = datetime.strptime(desde, "%Y-%m-%d").date()
        d_hasta = datetime.strptime(hasta, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="Fechas inválidas (usar YYYY-MM-DD)")
    if d_hasta < d_desde:
        raise HTTPException(status_code=400, detail="'hasta' debe ser igual o posterior a 'desde'")
    f_desde = datetime.combine(d_desde, datetime.min.time()).replace(tzinfo=LIMA_TZ)
    f_hasta = datetime.combine(d_hasta, datetime.min.time()).replace(tzinfo=LIMA_TZ) + timedelta(days=1)

    conn = get_connection()
    try:
        with conn.cursor() as _cur_real:
            cur = _CursorFiltroCampana(_cur_real, campanas_filtro) if campanas_filtro is not None else _cur_real
            # (1)+(2) Clics en botones. Cada clic se guarda con el ID de la opción; se traduce al
            # texto del botón con la lista de opciones que el bot mostró justo antes.
            cur.execute(
                """SELECT m.conversacion_id, m.contenido, prev.contenido, (c.campana_id IS NULL)
                   FROM mensajes m
                   JOIN conversaciones c ON c.id = m.conversacion_id
                   LEFT JOIN LATERAL (
                       SELECT contenido FROM mensajes
                       WHERE conversacion_id = m.conversacion_id AND id < m.id
                         AND emisor_tipo = 'bot' AND tipo_contenido = 'opciones'
                       ORDER BY id DESC LIMIT 1) prev ON TRUE
                   WHERE m.tipo_contenido = 'boton_click' AND m.contenido <> ''
                     AND c.iniciado_en >= %s AND c.iniciado_en < %s
                   ORDER BY m.conversacion_id, m.id
                   LIMIT 80000""",
                (f_desde, f_hasta),
            )
            filas_clics = cur.fetchall()
            cur.execute(
                """SELECT COUNT(*) FROM conversaciones c
                   WHERE c.iniciado_en >= %s AND c.iniciado_en < %s AND c.campana_id IS NULL
                     AND NOT EXISTS (SELECT 1 FROM mensajes m WHERE m.conversacion_id = c.id
                                     AND m.tipo_contenido = 'boton_click' AND m.contenido <> '')""",
                (f_desde, f_hasta),
            )
            sin_clic = cur.fetchone()[0]

            # (3) Lo que escriben (solo texto libre; se descartan números/códigos en temas_consulta)
            cur.execute(
                """SELECT m.conversacion_id, m.contenido, (m.enviado_en AT TIME ZONE 'America/Lima')::date
                   FROM mensajes m JOIN conversaciones c ON c.id = m.conversacion_id
                   WHERE m.emisor_tipo = 'usuario' AND m.tipo_contenido = 'texto'
                     AND c.iniciado_en >= %s AND c.iniciado_en < %s
                   ORDER BY m.id LIMIT 60000""",
                (f_desde, f_hasta),
            )
            filas = cur.fetchall()
        conn.rollback()
    finally:
        release_connection(conn)

    resultado = temas_consulta.clasificar(filas, d_desde, d_hasta)
    resultado.update(temas_consulta.resumir_botones(filas_clics, sin_clic))
    resultado["truncado"] = len(filas) >= 60000
    return resultado


@app.get("/consola/aviso")
def aviso_consola():
    """Público (se consulta antes de iniciar sesión): texto del aviso superior del login
    (la ruta NO empieza con /login a propósito: Cloud Armor limita /login a 5 peticiones/min por IP)
    de las consolas, editable desde /editor (clave banner_login). Vacío = sin aviso."""
    try:
        texto = (supervisor.obtener_configuracion("banner_login") or "").strip()
    except Exception:
        texto = ""
    return JSONResponse({"texto": texto[:600]}, headers={"Cache-Control": "no-store"})


@app.get("/widget/textos")
def textos_publicos_widget():
    """Endpoint público (el widget no está autenticado) con textos de UI
    parametrizables desde /editor que el widget necesita ANTES de cualquier
    respuesta del bot."""
    return {
        "mensaje_subiendo_archivo": supervisor.obtener_configuracion("mensaje_subiendo_archivo")
        or MENSAJES_AUTOMATICOS["mensaje_subiendo_archivo"]["default"],
        "sonido_notificacion_widget": supervisor.obtener_configuracion("sonido_notificacion_widget")
        or MENSAJES_AUTOMATICOS["sonido_notificacion_widget"]["default"],
        "titulo_widget": supervisor.obtener_configuracion("titulo_widget")
        or MENSAJES_AUTOMATICOS["titulo_widget"]["default"],
        "teaser": _config_teaser(),
        "whatsapp_a_webchat": _config_whatsapp_a_webchat(),
    }


_DIR_SONIDOS = "static/sonidos"
_TIPOS_SONIDO = {".mp3": "audio/mpeg", ".wav": "audio/wav", ".ogg": "audio/ogg"}


@app.get("/static/sonidos/{archivo}")
def sonido_widget_por_archivo(archivo: str):
    """Sirve cualquier audio subido a static/sonidos/ (ej. notificacion.mp3).
    Así, para cambiar el sonido del widget solo hay que subir el archivo
    nuevo a esa carpeta y poner "/static/sonidos/<archivo>" en /editor ->
    "Mensajes automáticos" -> sonido_notificacion_widget — sin tocar código
    ni agregar un endpoint por cada sonido."""
    nombre = os.path.basename(archivo)
    if nombre != archivo or nombre in ("", ".", ".."):
        raise HTTPException(status_code=400, detail="Nombre de archivo inválido")
    _, ext = os.path.splitext(nombre.lower())
    if ext not in _TIPOS_SONIDO:
        raise HTTPException(status_code=400, detail="Tipo de archivo no permitido")
    ruta = os.path.join(_DIR_SONIDOS, nombre)
    if not os.path.isfile(ruta):
        raise HTTPException(status_code=404, detail="Sonido no encontrado")
    return FileResponse(
        ruta,
        media_type=_TIPOS_SONIDO[ext],
        headers={"Cache-Control": "public, max-age=86400"},
    )


# --- Selector de lugar en el mapa (SERVICIO PROGRAMADO de Médico a domicilio / Ambulancia) -----------------
# /mapa/mapa.html es una página con Leaflet (copia local en static/mapa/) + mosaicos de OpenStreetMap. El widget la abre
# en un iframe y recibe lat/lng por postMessage. Solo se sirven estos archivos (nada de rutas libres).
_DIR_MAPA = "static/mapa"
_ARCHIVOS_MAPA = {"mapa.html": "text/html; charset=utf-8", "leaflet.js": "application/javascript",
                  "leaflet.css": "text/css"}
_IMG_MAPA = {"layers.png", "layers-2x.png", "marker-icon.png", "marker-icon-2x.png", "marker-shadow.png"}


def _headers_mapa() -> dict:
    # Solo las páginas de ALLOWED_ORIGINS (el sitio donde vive el widget) pueden incrustarla.
    ancestros = " ".join(allowed_origins) or "'none'"
    return {
        "Cache-Control": "public, max-age=3600",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "strict-origin-when-cross-origin",
        "Content-Security-Policy": (
            "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: https://tile.openstreetmap.org; connect-src 'self'; object-src 'none'; "
            f"base-uri 'self'; frame-ancestors {ancestros}"),
    }


@app.get("/mapa/img/{archivo}")
def mapa_imagen(archivo: str):
    if archivo not in _IMG_MAPA:
        raise HTTPException(status_code=404, detail="No encontrado")
    return FileResponse(os.path.join(_DIR_MAPA, "img", archivo), media_type="image/png",
                        headers={"Cache-Control": "public, max-age=86400"})


@app.get("/mapa/{archivo}")
def mapa_archivo(archivo: str):
    tipo = _ARCHIVOS_MAPA.get(archivo)
    if tipo is None:
        raise HTTPException(status_code=404, detail="No encontrado")
    return FileResponse(os.path.join(_DIR_MAPA, archivo), media_type=tipo, headers=_headers_mapa())


_DIR_IMAGENES = "static/imagenes"
_TIPOS_IMAGEN = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                  ".svg": "image/svg+xml", ".webp": "image/webp", ".woff2": "font/woff2"}


@app.get("/static/imagenes/{archivo}")
def imagen_widget_por_archivo(archivo: str):
    """Mismo mecanismo que /static/sonidos/{archivo} pero para imágenes --
    ej. el ícono de "Sofi" que reemplazó al isotipo de WhatsApp en la
    burbuja del widget (ver widget.js, botón .burbuja)."""
    nombre = os.path.basename(archivo)
    if nombre != archivo or nombre in ("", ".", ".."):
        raise HTTPException(status_code=400, detail="Nombre de archivo inválido")
    _, ext = os.path.splitext(nombre.lower())
    if ext not in _TIPOS_IMAGEN:
        raise HTTPException(status_code=400, detail="Tipo de archivo no permitido")
    ruta = os.path.join(_DIR_IMAGENES, nombre)
    if not os.path.isfile(ruta):
        raise HTTPException(status_code=404, detail="Imagen no encontrada")
    return FileResponse(
        ruta,
        media_type=_TIPOS_IMAGEN[ext],
        headers={"Cache-Control": "public, max-age=86400"},
    )


def _reenviar_asignaciones_activas(asesor_id: int) -> list:
    """Conversaciones ya asignadas a este asesor (útil al reconectar, para que
    la consola reconstruya su lista sin perder de vista lo que ya atendía).
    Usa el mismo formato de historial que asignacion.py, no el de _obtener_historial
    (que es para el widget) — para que la consola de asesor los procese igual."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT c.id, c.campana_id, COALESCE(NULLIF(u.nombre,''), c.variables_sesion->>'NOMBRE_USUARIO') AS nombre, COALESCE(NULLIF(u.telefono,''), c.variables_sesion->>'CELULAR') AS telefono, COALESCE(NULLIF(u.dni,''), c.variables_sesion->>'DNI') AS dni, c.entrada_cola, c.asignado_en,
                          c.pausada_en, c.bandera, c.aviso_inactividad_activo
                   FROM conversaciones c
                   JOIN usuarios_webchat u ON u.id = c.usuario_id
                   WHERE c.asesor_id = %s AND c.estado = 'asignada'""",
                (asesor_id,),
            )
            filas = cur.fetchall()
            resultado = []
            for (conversacion_id, campana_id, usuario_nombre, usuario_telefono, usuario_dni,
                 entrada_cola, asignado_en, pausada_en, bandera, aviso_inactividad_activo) in filas:
                resultado.append({
                    "conversacion_id": conversacion_id,
                    "campana": campana_id,
                    "resumen_usuario": usuario_nombre,
                    "telefono": usuario_telefono,
                    "dni": usuario_dni,
                    "entrada_cola": entrada_cola.isoformat() if entrada_cola else None,
                    "asignado_en": asignado_en.isoformat() if asignado_en else None,
                    "pausada": pausada_en is not None,
                    "bandera": bandera,
                    "aviso_inactividad_activo": aviso_inactividad_activo,
                    "historial": asignacion._historial(cur, conversacion_id),
                })
            return resultado
    finally:
        release_connection(conn)


# ---------------------------------------------------------------------------
# Plan de salud (ver planes.py): tareas del backoffice y aviso al cliente
# ---------------------------------------------------------------------------
_tareas_fondo: set = set()


def _lanzar_tarea(coro):
    """Corre una corutina en segundo plano sin perderla (se guarda la referencia hasta que termina)."""
    t = asyncio.get_running_loop().create_task(coro)
    _tareas_fondo.add(t)
    t.add_done_callback(_tareas_fondo.discard)


async def _enviar_tareas(asesor_id: int):
    datos = await asyncio.to_thread(planes.tareas_de_asesor, asesor_id)
    # Trámites que el cliente pidió solo desde el widget (Trámites Administrativos): van en la misma pestaña «Tareas».
    datos["tramites"] = await asyncio.to_thread(siniestralidad.tramites_de_asesor, asesor_id)
    await manager.enviar_a_asesor(asesor_id, {"type": "tareas_backoffice", "payload": datos})
    try:   # el tablero del supervisor muestra las tareas pendientes/atendidas de cada asesor de backoffice
        await supervisor.notificar_cambio_asesor(asesor_id, manager)
    except Exception:  # noqa: BLE001
        logger.exception("no se pudo avisar al supervisor del cambio en las tareas de %s", asesor_id)


async def _plan_asignar_y_avisar():
    try:
        asesores = set(await asyncio.to_thread(planes.asignar_pendientes))
        asesores |= set(await asyncio.to_thread(siniestralidad.asignar_tramites_pendientes))
        for asesor_id in asesores:
            await _enviar_tareas(asesor_id)
    except Exception:  # noqa: BLE001
        logger.exception("Plan de salud: no se pudieron asignar las solicitudes")


def _lista_plan(valor) -> list:
    """Lista de textos (rutas o nombres de archivo) desde el mensaje de la consola: acepta un valor o una lista."""
    if not valor:
        return []
    valores = valor if isinstance(valor, list) else [valor]
    return [str(v).strip()[:300] for v in valores[:planes.MAX_PDFS + 1] if v and str(v).strip()]


async def _procesar_plan(sid: int, asesor_id: int, rutas: list, codigo, nombre, archivos=None):
    """Gemini digitaliza los PDF (1 a 3 minutos cada uno, en un hilo aparte) y luego se avisa al asesor y al cliente."""
    try:
        r = await asyncio.to_thread(planes.digitalizar_y_cerrar, sid, asesor_id, rutas, codigo, nombre, archivos)
    except Exception:  # noqa: BLE001
        logger.exception("Plan de salud: falló la digitalización de la solicitud %s", sid)
        r = {"ok": False, "motivo": "No se pudo digitalizar el plan."}
    await manager.enviar_a_asesor(asesor_id, {"type": "plan_resultado",
                                              "payload": {"solicitud_id": sid, "digitalizado": True, **r}})
    await _enviar_tareas(asesor_id)
    if r.get("ok"):
        await _avisar_cliente_plan(sid)


async def _cargar_plan_directo(asesor_id: int, ref: str, payload: dict):
    """Carga directa desde la consola: digitaliza (o reutiliza) el plan, lo asigna a los DNI escritos y avisa a los
    clientes que ya lo habían pedido."""
    try:
        rutas = _lista_plan(payload.get("rutas")) or _lista_plan(payload.get("ruta"))
        archivos = _lista_plan(payload.get("archivo_nombres")) or _lista_plan(payload.get("archivo_nombre"))
        r = await asyncio.to_thread(planes.cargar_directo, asesor_id, rutas, payload.get("codigo_plan"),
                                    payload.get("nombre_plan"), archivos, payload.get("dnis"),
                                    bool(payload.get("reemplazar")))
    except Exception:  # noqa: BLE001
        logger.exception("Plan de salud: falló la carga directa")
        r = {"ok": False, "motivo": "No se pudo cargar el plan."}
    avisar = r.pop("avisar", []) or []
    r["avisados"] = len(avisar)
    await manager.enviar_a_asesor(asesor_id, {"type": "plan_carga_resultado", "payload": {"ref": ref, **r}})
    for sid, _asesor in avisar:
        try:
            await _avisar_cliente_plan(sid)
        except Exception:  # noqa: BLE001
            logger.exception("Plan de salud: no se pudo avisar la solicitud %s", sid)
    for otro in {a for _s, a in avisar if a} | {asesor_id}:
        await _enviar_tareas(otro)


def _link_widget(sesion_token: str | None) -> str | None:
    widget_url = (supervisor.obtener_configuracion("widget_url") or "").strip()
    if not widget_url:
        return None
    return _enlace_sms(f"wcs={sesion_token}" if sesion_token else "ac=1", widget_url)


async def _avisar_cliente_plan(sid: int):
    """Plan listo (o rechazado): si el cliente sigue en esa conversación del bot, Sofi se lo dice en el chat (y
    entra a las preguntas); si no está mirando el chat, además le llega un SMS con el enlace."""
    datos = await asyncio.to_thread(planes.datos_para_aviso, sid)
    if not datos or datos["estado"] not in ("atendida", "rechazada"):
        return
    listo = datos["estado"] == "atendida"
    conv = datos["conversacion_id"]
    en_bot = datos["estado_conversacion"] == "bot"
    visto = False
    if conv and en_bot:
        nodo = "plan_listo" if listo else "plan_rechazado"
        eventos = await asyncio.to_thread(entrar_a_nodo, conv, nodo,
                                          {"PLAN_DNI": datos["dni"], "PLAN_MOTIVO": datos["motivo"] or ""})
        ws_cliente = manager.widget_connections.get(conv) or (
            _WidgetPorManager(conv) if manager.widget_conectado(conv) else None)
        if eventos and ws_cliente is not None:
            try:
                await _procesar_eventos_bot(conv, ws_cliente, eventos)
                visto = manager.cliente_mirando(conv)
            except Exception:  # noqa: BLE001
                logger.warning("Plan de salud: no se pudo avisar en el chat (conversación %s)", conv, exc_info=True)
    if visto or not datos["celular"]:
        return
    link = _link_widget(datos["sesion_token"] if en_bot else None)
    if not link:
        return
    clave = "mensaje_sms_plan_listo" if listo else "mensaje_sms_plan_rechazado"
    plantilla = await asyncio.to_thread(supervisor.obtener_configuracion, clave) or MENSAJES_AUTOMATICOS[clave]["default"]
    mensaje = plantilla.replace("{{LINK}}", link) if "{{LINK}}" in plantilla else f"{plantilla} {link}"
    ok = await asyncio.to_thread(enviar_sms_danaconnect, datos["celular"], mensaje, "plan", conv)
    logger.info("Plan de salud: SMS de %s a la solicitud %s: %s", "plan listo" if listo else "rechazo", sid,
                "enviado" if ok else "falló")


@app.websocket("/ws/asesor")
async def ws_asesor(websocket: WebSocket, token: str, pausado: int = 0):
    """
    wss://.../ws/asesor?token=<jwt obtenido en POST /login>[&pausado=1]
    Al conectar (primera vez o reconexión): reenvía lo que ya tenía asignado,
    marca presencia, y le asigna de inmediato lo que haya en cola para sus
    campañas, hasta llenar su cupo.

    `pausado=1` lo manda la consola cuando RECONECTA estando en pausa (por una
    caída de red o un deploy): al desconectarse el servidor cierra la pausa,
    así que sin este dato el asesor volvería "activo" por detrás mientras su
    pantalla sigue diciendo "En pausa", y le entrarían conversaciones.
    """
    asesor_id = auth.decodificar_token(token)
    if asesor_id is None:
        await _rechazar_ws(websocket, 4401)  # token inválido o expirado
        return

    await manager.connect_asesor(asesor_id, websocket)
    try:
        await websocket.send_json({"type": "version_servidor", "payload": _version_consolas()})
    except Exception:
        pass
    sesion_id = _marcar_conectado(asesor_id)
    # La pausa se restablece ANTES de enviar nada ni de asignar de la cola.
    _cambiar_pausa_asesor(asesor_id, bool(pausado))
    await supervisor.notificar_cambio_asesor(asesor_id, manager)
    await supervisor.enviar_mis_estadisticas(asesor_id, manager)
    try:
        await supervisor.enviar_etiquetas(asesor_id, manager, a_asesor=True)
        await supervisor.enviar_respuestas_rapidas(asesor_id, manager, a_asesor=True)
        activas_conexion = _reenviar_asignaciones_activas(asesor_id)
        for asignacion_activa in activas_conexion:
            await manager.enviar_a_asesor(asesor_id, {
                "type": "nueva_asignacion", "payload": asignacion_activa,
            })
        await manager.enviar_a_asesor(asesor_id, {
            "type": "conversaciones_vigentes",
            "payload": {"ids": [a["conversacion_id"] for a in activas_conexion]},
        })
        await asignacion.asignar_desde_cola_para_asesor(asesor_id, manager)
        if _alerta_encuesta_a_asesor_activa():   # encuestas con nota 1 o 2 que llegaron mientras no estaba
            for caso in await asyncio.to_thread(seguimiento.alertas_pendientes_asesor, asesor_id):
                await _enviar_alerta_encuesta_asesor(asesor_id, caso)
        es_backoffice = await asyncio.to_thread(planes.es_backoffice, asesor_id)
        if es_backoffice:
            await _plan_asignar_y_avisar()
            await _enviar_tareas(asesor_id)

        while True:
            data = await websocket.receive_json()
            tipo = data.get("type")
            payload = data.get("payload", {}) or {}

            # Envío fiable de la consola: lo escrito sin red se reenvía al reconectar con el mismo cid;
            # si ya lo procesamos solo se confirma (no se duplica).
            if tipo in _TIPOS_FIABLES_STAFF and payload.get("cid"):
                if not await _registrar_cid(f"asesor:{asesor_id}", str(payload["cid"])[:64]):
                    await websocket.send_json({"type": "mensaje_propio_guardado", "payload": {
                        "conversacion_id": payload.get("conversacion_id"), "cid": payload.get("cid"), "dup": True}})
                    continue

            if tipo == "mensaje_asesor":
                conversacion_id = payload.get("conversacion_id")
                texto = payload.get("texto")
                respondido_a_id = payload.get("respondido_a_id")
                mensaje_id = _guardar_mensaje_asesor(conversacion_id, texto, "asesor", asesor_id, respondido_a_id)
                respondido_a = _obtener_preview_mensaje(respondido_a_id)
                await manager.enviar_a_widget(conversacion_id, {
                    "type": "mensaje_asesor",
                    "payload": {"texto": texto, "asesor_nombre": _nombre_display(asesor_id),
                                "mensaje_id": mensaje_id, "respondido_a": respondido_a},
                })
                await websocket.send_json({
                    "type": "mensaje_propio_guardado",
                    "payload": {"conversacion_id": conversacion_id, "mensaje_id": mensaje_id, "cid": payload.get("cid")},
                })
                await manager.notificar_escuchas(conversacion_id, {
                    "type": "mensaje_conversacion",
                    "payload": {"conversacion_id": conversacion_id, "emisor_tipo": "asesor", "texto": texto,
                                "mensaje_id": mensaje_id, "respondido_a": respondido_a},
                })
                # SCTR: la primera vez que el asesor le pide el archivo ("envíame tu planilla en Excel"), Sofi le
                # muestra al cliente, justo debajo, la guía con las formas de enviarlo.
                if _RE_PIDE_ARCHIVO.search(_sin_tildes_min(texto or "")):
                    _tarea_de_fondo(_guia_automatica_si_corresponde(conversacion_id, asesor_id))

            elif tipo == "mensaje_asesor_archivo":
                # Imagen pegada (Ctrl+V) o adjuntada por el asesor — ya subida
                # a /upload antes de mandar este mensaje; acá solo se persiste
                # la ruta y se avisa al widget/supervisores escuchando.
                conversacion_id = payload.get("conversacion_id")
                ruta = payload.get("ruta")
                mensaje_id = _guardar_mensaje_staff_archivo(conversacion_id, ruta, "asesor", asesor_id)
                await manager.enviar_a_widget(conversacion_id, {
                    "type": "archivo_asesor",
                    "payload": {"ruta": ruta, "asesor_nombre": _nombre_display(asesor_id), "mensaje_id": mensaje_id},
                })
                await websocket.send_json({
                    "type": "mensaje_propio_guardado",
                    "payload": {"conversacion_id": conversacion_id, "mensaje_id": mensaje_id, "cid": payload.get("cid")},
                })
                await manager.notificar_escuchas(conversacion_id, {
                    "type": "mensaje_conversacion",
                    "payload": {"conversacion_id": conversacion_id, "emisor_tipo": "asesor",
                                "texto": "📎 Imagen enviada", "ruta": ruta, "mensaje_id": mensaje_id},
                })

            elif tipo == "editar_mensaje":
                conversacion_id = payload.get("conversacion_id")
                resultado = _editar_mensaje(payload.get("mensaje_id"), conversacion_id,
                                             "asesor", asesor_id, payload.get("texto"))
                if resultado:
                    await _difundir_mensaje_modificado("mensaje_editado", conversacion_id, resultado)

            elif tipo == "eliminar_mensaje":
                conversacion_id = payload.get("conversacion_id")
                resultado = _eliminar_mensaje(payload.get("mensaje_id"), conversacion_id,
                                               "asesor", asesor_id, _nombre_display(asesor_id))
                if resultado:
                    await _difundir_mensaje_modificado("mensaje_eliminado", conversacion_id, resultado)

            elif tipo == "reaccionar_mensaje":
                conversacion_id = payload.get("conversacion_id")
                estado_conv = _obtener_estado_conversacion(conversacion_id) if isinstance(conversacion_id, int) else None
                # Solo en conversaciones que este asesor tiene a su cargo.
                if estado_conv and estado_conv[1] == asesor_id:
                    resultado = _reaccionar_mensaje(payload.get("mensaje_id"), conversacion_id,
                                                     f"asesor:{asesor_id}", payload.get("emoji"))
                    if resultado:
                        await _difundir_mensaje_modificado("mensaje_reaccion", conversacion_id, resultado)

            elif tipo == "cambiar_bandera":
                conversacion_id = payload.get("conversacion_id")
                resultado = _cambiar_bandera(conversacion_id, payload.get("bandera"), asesor_id_esperado=asesor_id)
                if resultado:
                    await _difundir_bandera_cambiada(conversacion_id, resultado["bandera"], resultado["asesor_id"])

            elif tipo == "enviar_sms_saliente":
                conversacion_id = payload.get("conversacion_id")
                resultado = await asyncio.to_thread(_enviar_sms_saliente, conversacion_id, asesor_id)
                await manager.enviar_a_asesor(asesor_id, {
                    "type": "resultado_sms_saliente",
                    "payload": {"conversacion_id": conversacion_id, **resultado},
                })

            elif tipo == "enviar_sms_invitacion":
                resultado = await asyncio.to_thread(_enviar_sms_invitacion, payload.get("celular"), asesor_id, payload.get("texto"),
                                                    payload.get("campana_id"), payload.get("asesor_destino_id"))
                await manager.enviar_a_asesor(asesor_id, {"type": "resultado_sms_invitacion", "payload": resultado})

            elif tipo == "enviar_archivo_sms":
                resultado = await asyncio.to_thread(_enviar_archivo_sms, payload.get("celular"), asesor_id, "asesor",
                                                    payload.get("ruta"), payload.get("nombre"))
                await manager.enviar_a_asesor(asesor_id, {"type": "resultado_archivo_sms", "payload": resultado})

            elif tipo == "destinos_sms_directo":
                await manager.enviar_a_asesor(asesor_id, {"type": "destinos_sms_directo",
                                                          "payload": await asyncio.to_thread(_destinos_sms_directo, asesor_id)})

            elif tipo == "texto_sms_invitacion":
                texto = await asyncio.to_thread(_texto_sms_invitacion)
                await manager.enviar_a_asesor(asesor_id, {"type": "texto_sms_invitacion", "payload": {"texto": texto, "max": SMS_INVITACION_MAX_CARACTERES}})

            elif tipo == "pausar_conversacion":
                conversacion_id = payload.get("conversacion_id")
                cambio = _set_pausa_conversacion(conversacion_id, asesor_id, True)
                await manager.enviar_a_asesor(asesor_id, {
                    "type": "conversacion_pausada",
                    "payload": {"conversacion_id": conversacion_id, "ok": cambio},
                })

            elif tipo == "reanudar_conversacion":
                conversacion_id = payload.get("conversacion_id")
                cambio = _set_pausa_conversacion(conversacion_id, asesor_id, False)
                await manager.enviar_a_asesor(asesor_id, {
                    "type": "conversacion_reactivada",
                    "payload": {"conversacion_id": conversacion_id, "ok": cambio},
                })

            elif tipo == "cambiar_aviso_inactividad":
                conversacion_id = payload.get("conversacion_id")
                activo = bool(payload.get("activo"))
                _set_aviso_inactividad_conversacion(conversacion_id, activo, asesor_id_esperado=asesor_id)
                await manager.enviar_a_asesor(asesor_id, {
                    "type": "aviso_inactividad_cambiado",
                    "payload": {"conversacion_id": conversacion_id, "activo": activo},
                })

            elif tipo == "cerrar_conversacion":
                conversacion_id = payload.get("conversacion_id")
                etiqueta_cierre_id = payload.get("etiqueta_cierre_id")
                await _cerrar_y_notificar(conversacion_id, etiqueta_cierre_id, "asesor")
                # liberó cupo: intenta tomar la siguiente de la cola
                await asignacion.asignar_desde_cola_para_asesor(asesor_id, manager)
                await supervisor.notificar_cambio_asesor(asesor_id, manager)

            elif tipo == "cambiar_disponibilidad":
                pausado = bool(payload.get("pausado"))
                _cambiar_pausa_asesor(asesor_id, pausado, payload.get("motivo"), payload.get("detalle"))
                await supervisor.notificar_cambio_asesor(asesor_id, manager)
                await supervisor.enviar_mis_estadisticas(asesor_id, manager)
                if not pausado:
                    # al reanudar, intenta tomar de la cola de inmediato
                    await asignacion.asignar_desde_cola_para_asesor(asesor_id, manager)
                    if es_backoffice:
                        await _plan_asignar_y_avisar()

            elif tipo == "obtener_tareas":
                await _enviar_tareas(asesor_id)

            elif tipo == "tramite_atender":
                # Backoffice: marca como atendido un trámite de autoservicio ya firmado por el cliente.
                if not es_backoffice:
                    r = {"ok": False, "motivo": "Solo el equipo de backoffice atiende trámites."}
                else:
                    r = await asyncio.to_thread(siniestralidad.marcar_atendido, asesor_id, payload.get("id"), True)
                await manager.enviar_a_asesor(asesor_id, {"type": "tramite_resultado", "payload": {
                    "id": payload.get("id"), **r}})
                await _enviar_tareas(asesor_id)

            elif tipo == "tramite_enviar_reporte":
                # Backoffice: envía al cliente el reporte de siniestralidad (archivo subido) por Danaconnect 622182.
                if not es_backoffice:
                    r = {"ok": False, "motivo": "Solo el equipo de backoffice atiende trámites."}
                else:
                    r = await asyncio.to_thread(siniestralidad.enviar_reporte, asesor_id, payload.get("id"),
                                                str(payload.get("ruta") or ""), str(payload.get("archivo_nombre") or ""))
                await manager.enviar_a_asesor(asesor_id, {"type": "tramite_resultado", "payload": {
                    "id": payload.get("id"), "enviado": True, **r}})
                await _enviar_tareas(asesor_id)

            elif tipo == "tramite_no_atender":
                # Backoffice: el trámite firmado no se pudo atender (p. ej. no existe la constancia): carta PDF con el
                # motivo al cliente por Danaconnect 622182 y el trámite se cierra como «no atendido».
                if not es_backoffice:
                    r = {"ok": False, "motivo": "Solo el equipo de backoffice atiende trámites."}
                else:
                    r = await asyncio.to_thread(siniestralidad.no_atender, asesor_id, payload.get("id"),
                                                str(payload.get("codigo") or ""), str(payload.get("detalle") or ""))
                await manager.enviar_a_asesor(asesor_id, {"type": "tramite_resultado", "payload": {
                    "id": payload.get("id"), "no_atendido": True, **r}})
                await _enviar_tareas(asesor_id)

            elif tipo == "plan_atender":
                # Backoffice: sube el PDF del plan (o elige el código de un plan ya cargado).
                try:
                    sid = int(payload.get("solicitud_id"))
                except (TypeError, ValueError):
                    sid = 0
                # Uno o varios PDF (un DNI puede tener varios planes). "ruta" suelta: consola de antes del cambio.
                rutas = _lista_plan(payload.get("rutas")) or _lista_plan(payload.get("ruta"))
                archivos = _lista_plan(payload.get("archivo_nombres")) or _lista_plan(payload.get("archivo_nombre"))
                codigo = (payload.get("codigo_plan") or "").strip() or None
                r = await asyncio.to_thread(planes.preparar_atencion, sid, asesor_id, rutas, codigo, archivos)
                await manager.enviar_a_asesor(asesor_id, {"type": "plan_resultado", "payload": {"solicitud_id": sid, **r}})
                if r.get("procesar"):
                    _lanzar_tarea(_procesar_plan(sid, asesor_id, rutas, codigo, payload.get("nombre_plan"), archivos))
                elif r.get("listo"):
                    await _avisar_cliente_plan(sid)
                await _enviar_tareas(asesor_id)

            elif tipo == "plan_cargar":
                # Backoffice: carga directa de un plan (sin esperar a que el cliente lo pida).
                ref = str(payload.get("ref") or "")[:40]
                if not await asyncio.to_thread(planes.es_backoffice, asesor_id):
                    r = {"ok": False, "motivo": "Solo el equipo de backoffice puede cargar planes."}
                else:
                    r = planes.validar_carga(_lista_plan(payload.get("rutas")) or _lista_plan(payload.get("ruta")),
                                             payload.get("codigo_plan"), payload.get("dnis"))
                if r:
                    await manager.enviar_a_asesor(asesor_id, {"type": "plan_carga_resultado", "payload": {"ref": ref, **r}})
                else:
                    await manager.enviar_a_asesor(asesor_id, {"type": "plan_carga_resultado",
                                                              "payload": {"ref": ref, "ok": True, "procesando": True}})
                    _lanzar_tarea(_cargar_plan_directo(asesor_id, ref, payload))

            elif tipo == "plan_rechazar":
                try:
                    sid = int(payload.get("solicitud_id"))
                except (TypeError, ValueError):
                    sid = 0
                r = await asyncio.to_thread(planes.rechazar, sid, asesor_id, payload.get("motivo"))
                await manager.enviar_a_asesor(asesor_id, {"type": "plan_resultado", "payload": {"solicitud_id": sid, **r}})
                if r.get("ok"):
                    await _avisar_cliente_plan(sid)
                await _enviar_tareas(asesor_id)

            elif tipo == "marcar_leido":
                conversacion_id = payload.get("conversacion_id")
                _marcar_leidos_por_asesor(conversacion_id)
                await manager.enviar_a_widget(conversacion_id, {
                    "type": "mensajes_leidos", "payload": {"conversacion_id": conversacion_id},
                })
                # Supervisores que están viendo la conversación: el asesor leyó (✓✓).
                await manager.notificar_escuchas(conversacion_id, {
                    "type": "mensajes_leidos",
                    "payload": {"conversacion_id": conversacion_id, "lector": "asesor"},
                })

            elif tipo == "refrescar_conversaciones":
                # Vuelve a mandar el estado autoritativo de todas las conversaciones
                # asignadas — por si el asesor siente que algo no cargó bien.
                activas = _reenviar_asignaciones_activas(asesor_id)
                for asignacion_activa in activas:
                    await manager.enviar_a_asesor(asesor_id, {
                        "type": "nueva_asignacion", "payload": asignacion_activa,
                    })
                # Lista autoritativa: la consola quita las que ya no están asignadas a este asesor
                # (cerradas por un supervisor, transferidas, etc.).
                await manager.enviar_a_asesor(asesor_id, {
                    "type": "conversaciones_vigentes",
                    "payload": {"ids": [a["conversacion_id"] for a in activas]},
                })

            elif tipo == "obtener_historial_usuario":
                conversacion_id_actual = payload.get("conversacion_id")
                historial = await asyncio.to_thread(_historial_cliente, conversacion_id_actual)
                await manager.enviar_a_asesor(asesor_id, {
                    "type": "historial_usuario",
                    "payload": {"conversacion_id": conversacion_id_actual, **historial},
                })

            elif tipo == "obtener_mensajes_conversacion_pasada":
                conv_id = payload.get("conversacion_id")
                await manager.enviar_a_asesor(asesor_id, {
                    "type": "mensajes_conversacion_pasada",
                    "payload": {"conversacion_id": conv_id, "mensajes": _obtener_historial(conv_id)},
                })

            elif tipo == "buscar_sms":
                r = await asyncio.to_thread(_buscar_sms, payload.get("celular"))
                await manager.enviar_a_asesor(asesor_id, {"type": "resultados_sms", "payload": r})

            elif tipo == "buscar_conversaciones":
                # Mismo buscador que tiene el supervisor (celular, DNI, nombre o código
                # de conversación, de cualquier estado). Se exige un mínimo de 3 caracteres
                # para no devolver medio historial con una sola letra (salvo un código: "#12").
                consulta = (payload.get("query") or "").strip()
                es_codigo = re.fullmatch(r"#?\s*\d{1,9}", consulta) is not None
                resultados = (await asyncio.to_thread(_buscar_conversaciones, consulta)
                              if (len(consulta) >= 3 or es_codigo) else [])
                await manager.enviar_a_asesor(asesor_id, {
                    "type": "resultados_busqueda",
                    "payload": {"query": consulta, "resultados": resultados},
                })

            elif tipo == "buscar_conversaciones_bot":
                telefono = (payload.get("telefono") or "").strip()
                resultados = _buscar_conversaciones_bot(telefono) if len(telefono) >= 3 else []
                await manager.enviar_a_asesor(asesor_id, {
                    "type": "resultados_busqueda_bot",
                    "payload": {"telefono": telefono, "resultados": resultados},
                })

            elif tipo == "ayuda_bot_abrir":
                # "Ayudar en el bot": el asesor abre una conversación que todavía
                # está en el chatbot (o en cola) para escribirle a la persona en
                # vivo — igual que el supervisor, pero solo mientras NO tenga
                # asesor asignado (si ya tiene uno, ese asesor es quien la atiende).
                conversacion_id = payload.get("conversacion_id")
                info = _obtener_conversacion_ayuda_bot(conversacion_id)
                if not info:
                    await manager.enviar_a_asesor(asesor_id, {
                        "type": "ayuda_bot_error",
                        "payload": {"conversacion_id": conversacion_id,
                                    "motivo": "Esa conversación ya no está en el bot ni en cola."},
                    })
                else:
                    manager.registrar_escucha_asesor(asesor_id, conversacion_id)
                    await manager.enviar_a_asesor(asesor_id, {
                        "type": "ayuda_bot_historial",
                        "payload": {**info, "historial": _obtener_historial(conversacion_id)},
                    })

            elif tipo == "ayuda_bot_cerrar":
                manager.quitar_escucha_asesor(asesor_id, payload.get("conversacion_id"))

            elif tipo == "ayuda_bot_enviar":
                conversacion_id = payload.get("conversacion_id")
                texto = (payload.get("texto") or "").strip()
                if texto:
                    if not _obtener_conversacion_ayuda_bot(conversacion_id):
                        # Entre tanto la conversación pasó a otro asesor o se cerró.
                        manager.quitar_escucha_asesor(asesor_id, conversacion_id)
                        await manager.enviar_a_asesor(asesor_id, {
                            "type": "ayuda_bot_error",
                            "payload": {"conversacion_id": conversacion_id,
                                        "motivo": "La conversación ya no está en el bot ni en cola; no se envió el mensaje."},
                        })
                    else:
                        mensaje_id = _guardar_mensaje_asesor(conversacion_id, texto, "asesor", asesor_id)
                        await manager.enviar_a_widget(conversacion_id, {
                            "type": "mensaje_asesor",
                            "payload": {"texto": texto, "asesor_nombre": _nombre_display(asesor_id),
                                        "mensaje_id": mensaje_id, "respondido_a": None},
                        })
                        # Llega de vuelta al propio asesor (y a supervisores que
                        # estén escuchando) como evento de la conversación.
                        await manager.notificar_escuchas(conversacion_id, {
                            "type": "mensaje_conversacion",
                            "payload": {"conversacion_id": conversacion_id, "emisor_tipo": "asesor",
                                        "texto": texto, "mensaje_id": mensaje_id, "respondido_a": None},
                        })

            elif tipo in ("plantilla_express_ruc", "enviar_plantilla_express"):
                conv_pe = payload.get("conversacion_id")
                if not conv_pe or await asyncio.to_thread(_obtener_asesor_actual, conv_pe) != asesor_id:
                    resultado = {"ok": False, "motivo": "Esta conversación ya no está a tu cargo."}
                elif tipo == "plantilla_express_ruc":
                    ruc_sugerido, _ = await asyncio.to_thread(_ruc_y_celular_de_conversacion, int(conv_pe))
                    resultado = {"ok": True, "solo_ruc": True, "ruc": ruc_sugerido}
                else:
                    resultado = await _enviar_plantilla_express(int(conv_pe), asesor_id, payload.get("ruc"))
                await manager.enviar_a_asesor(asesor_id, {"type": "plantilla_express",
                                                          "payload": {"conversacion_id": conv_pe, **resultado}})

            elif tipo in ("siniestralidad_abrir", "siniestralidad_enviar", "siniestralidad_anular"):
                resultado = await _siniestralidad_asesor(tipo, payload if isinstance(payload, dict) else {}, asesor_id)
                await manager.enviar_a_asesor(asesor_id, {"type": "siniestralidad", "payload": resultado})

            elif tipo in ("estado_solicitud_listar", "estado_solicitud_enviar"):
                resultado = await _estado_solicitud_asesor(tipo, payload if isinstance(payload, dict) else {}, asesor_id)
                await manager.enviar_a_asesor(asesor_id, {"type": "estado_solicitud", "payload": resultado})

            elif tipo == "enviar_ayuda_archivos":
                # Botón "📎 Guía" del asesor: le manda al cliente la tarjeta con las formas de adjuntar su archivo.
                conv_guia = payload.get("conversacion_id")
                if conv_guia and await asyncio.to_thread(_obtener_asesor_actual, conv_guia) == asesor_id:
                    await _enviar_guia_archivos(int(conv_guia), asesor_id)

            elif tipo == "listar_asesores":
                # Para el selector de "Transferir a..." — otros asesores conectados,
                # con su carga actual, para elegir a quién pasarle la conversación.
                await supervisor.enviar_lista_asesores(asesor_id, manager, a_asesor=True, excluir_id=asesor_id)

            elif tipo == "transferir_conversacion":
                conversacion_id = payload.get("conversacion_id")
                asesor_destino_id = payload.get("asesor_destino_id")
                resultado = await asignacion.transferir_conversacion(
                    conversacion_id, asesor_destino_id, manager, asesor_solicitante_id=asesor_id,
                )
                if not resultado.get("ok"):
                    await manager.enviar_a_asesor(asesor_id, {
                        "type": "error_transferencia",
                        "payload": {"conversacion_id": conversacion_id, "motivo": resultado.get("motivo")},
                    })

            elif tipo == "obtener_clasificacion_receta":
                # Medicamentos Express: validaciones automáticas de la receta + verificaciones manuales (Splora).
                datos = await asyncio.to_thread(express.obtener_panel, payload.get("conversacion_id"), asesor_id)
                await manager.enviar_a_asesor(asesor_id, {"type": "clasificacion_receta", "payload": datos})

            elif tipo == "verificacion_manual_receta":
                conversacion_id = payload.get("conversacion_id")
                r = await asyncio.to_thread(
                    express.registrar_verificacion, conversacion_id, asesor_id,
                    payload.get("codigo"), payload.get("resultado"), payload.get("observacion") or "",
                )
                if not r.get("ok"):
                    await manager.enviar_a_asesor(asesor_id, {
                        "type": "error_transferencia",
                        "payload": {"conversacion_id": conversacion_id, "motivo": r.get("motivo")},
                    })
                datos = await asyncio.to_thread(express.obtener_panel, conversacion_id, asesor_id)
                await manager.enviar_a_asesor(asesor_id, {"type": "clasificacion_receta", "payload": datos})

            elif tipo == "devolver_a_entrega":
                # Medicamentos Express -> Entrega de medicamentos, conservando el lugar en la cola.
                conversacion_id = payload.get("conversacion_id")
                destino = await asyncio.to_thread(express.campana_devolucion)
                motivo = await asyncio.to_thread(
                    express.motivo_desde_verificaciones, conversacion_id, asesor_id, payload.get("observacion") or "")
                await asyncio.to_thread(express.registrar_devolucion, conversacion_id, asesor_id, destino, motivo)
                texto_cliente = await asyncio.to_thread(express.mensaje_devolucion)
                resultado = await asignacion.devolver_a_campana(
                    conversacion_id, asesor_id, destino, manager, texto_cliente=texto_cliente, motivo=motivo,
                )
                if not resultado.get("ok"):
                    await manager.enviar_a_asesor(asesor_id, {
                        "type": "error_transferencia",
                        "payload": {"conversacion_id": conversacion_id, "motivo": resultado.get("motivo")},
                    })
                else:
                    _espera_enviada.pop(int(conversacion_id), None)
                    await supervisor.notificar_estado_global_a_todos(manager)

            elif tipo == "listar_opciones_menu":
                # Opciones del menú a las que se puede devolver la conversación (modal "Transferir").
                conversacion_id = payload.get("conversacion_id")
                opciones = await asyncio.to_thread(bot_engine.opciones_para_devolver, int(conversacion_id or 0))
                await manager.enviar_a_asesor(asesor_id, {
                    "type": "opciones_menu",
                    "payload": {"conversacion_id": conversacion_id,
                                "opciones": [{"codigo": o["codigo"], "label": o["label"]} for o in opciones]},
                })

            elif tipo == "devolver_a_opcion":
                conversacion_id = payload.get("conversacion_id")
                resultado = await _devolver_a_opcion(conversacion_id, str(payload.get("codigo") or ""), asesor_id=asesor_id)
                if not resultado.get("ok"):
                    await manager.enviar_a_asesor(asesor_id, {
                        "type": "error_transferencia",
                        "payload": {"conversacion_id": conversacion_id, "motivo": resultado.get("motivo")},
                    })

    except WebSocketDisconnect:
        # Solo si este socket sigue siendo el vigente: si el asesor ya
        # reconectó (socket nuevo), este es el viejo enterándose tarde y no
        # debe desconectar ni "des-pausar" al nuevo.
        if manager.es_conexion_vigente_asesor(asesor_id, websocket):
            manager.disconnect_asesor(asesor_id)
            _marcar_desconectado(asesor_id, sesion_id)
            await supervisor.notificar_cambio_asesor(asesor_id, manager)


def _cambiar_cupo_asesor(asesor_id: int, nuevo_cupo: int):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE asesores SET max_conversaciones_simultaneas = %s WHERE id = %s",
                (nuevo_cupo, asesor_id),
            )
        conn.commit()
    finally:
        release_connection(conn)


def _obtener_asesor_actual(conversacion_id: int):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT asesor_id FROM conversaciones WHERE id = %s", (conversacion_id,))
            row = cur.fetchone()
            return row[0] if row else None
    finally:
        release_connection(conn)


def _obtener_bandera(conversacion_id: int) -> str | None:
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT bandera FROM conversaciones WHERE id = %s", (conversacion_id,))
            row = cur.fetchone()
            return row[0] if row else None
    finally:
        release_connection(conn)


def _obtener_aviso_inactividad_activo(conversacion_id: int) -> bool:
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT aviso_inactividad_activo FROM conversaciones WHERE id = %s", (conversacion_id,))
            row = cur.fetchone()
            return row[0] if row else True
    finally:
        release_connection(conn)


def _guardar_susurro(conversacion_id: int, supervisor_id: int, texto: str):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO susurros (conversacion_id, supervisor_id, mensaje, enviado_en) VALUES (%s, %s, %s, %s)",
                (conversacion_id, supervisor_id, texto, datetime.now(LIMA_TZ)),
            )
            cur.execute(
                """INSERT INTO supervisor_intervenciones (conversacion_id, supervisor_id, tipo, creado_en)
                   VALUES (%s, %s, 'susurro', %s)""",
                (conversacion_id, supervisor_id, datetime.now(LIMA_TZ)),
            )
        conn.commit()
    finally:
        release_connection(conn)


def _tomar_control(conversacion_id: int, supervisor_id: int):
    """Reasigna la conversación al supervisor (que en la tabla asesores es simplemente
    un registro con rol='supervisor') y devuelve quién la atendía antes, para avisarle."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT asesor_id FROM conversaciones WHERE id = %s", (conversacion_id,))
            asesor_anterior = cur.fetchone()[0]
            cur.execute(
                "UPDATE conversaciones SET asesor_id = %s WHERE id = %s",
                (supervisor_id, conversacion_id),
            )
            cur.execute(
                """INSERT INTO supervisor_intervenciones (conversacion_id, supervisor_id, tipo, creado_en)
                   VALUES (%s, %s, 'toma_control', %s)""",
                (conversacion_id, supervisor_id, datetime.now(LIMA_TZ)),
            )
        conn.commit()
        return asesor_anterior
    finally:
        release_connection(conn)


def _guardar_respuesta_directa(conversacion_id: int, supervisor_id: int, texto: str,
                                respondido_a_id: int | None = None) -> int:
    metadata = {"respondido_a_id": respondido_a_id} if respondido_a_id else None
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO mensajes (conversacion_id, emisor_tipo, emisor_id, tipo_contenido, contenido, metadata, enviado_en)
                   VALUES (%s, 'supervisor', %s, 'texto', %s, %s, %s) RETURNING id""",
                (conversacion_id, supervisor_id, texto,
                 json.dumps(metadata) if metadata else None, datetime.now(LIMA_TZ)),
            )
            mensaje_id = cur.fetchone()[0]
            cur.execute(
                """INSERT INTO supervisor_intervenciones (conversacion_id, supervisor_id, tipo, creado_en)
                   VALUES (%s, %s, 'respuesta_directa', %s)""",
                (conversacion_id, supervisor_id, datetime.now(LIMA_TZ)),
            )
        conn.commit()
        return mensaje_id
    finally:
        release_connection(conn)


def _registrar_escucha_db(conversacion_id: int, supervisor_id: int, tipo: str):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO supervisor_intervenciones (conversacion_id, supervisor_id, tipo, creado_en)
                   VALUES (%s, %s, %s, %s)""",
                (conversacion_id, supervisor_id, tipo, datetime.now(LIMA_TZ)),
            )
        conn.commit()
    finally:
        release_connection(conn)


# Asesores que atendieron una conversación (los que escribieron, en orden; si nadie escribió aún, el asignado).
# Para mostrarlo en la lista de resultados / historial sin abrir el detalle. Usa el alias `c` de conversaciones.
_SQL_ASESORES_CONV = """COALESCE(
    (SELECT string_agg(a2.nombre_display, ', ' ORDER BY mm.primero)
     FROM (SELECT emisor_id, min(id) AS primero FROM mensajes
           WHERE conversacion_id = c.id AND emisor_tipo = 'asesor' AND emisor_id IS NOT NULL
           GROUP BY emisor_id) mm
     JOIN asesores a2 ON a2.id = mm.emisor_id),
    (SELECT a3.nombre_display FROM asesores a3 WHERE a3.id = c.asesor_id))"""


_COLUMNAS_BUSQUEDA = f"""c.id, {_U_NOMBRE}, {_U_TELEFONO}, {_U_DNI}, c.estado, cam.nombre,
                       c.iniciado_en, c.cerrado_en, c.entrada_cola, c.asignado_en,
                       a.nombre_display, et.nombre, """


def _resultado_busqueda(filas) -> list:
    """Filas de la búsqueda (mismas columnas que _buscar_conversaciones) -> lista de dicts para las consolas."""
    resultado = []
    for (conv_id, nombre, telefono, dni, estado, campana, iniciado_en, cerrado_en,
         entrada_cola, asignado_en, asesor_nombre, etiqueta, atendieron, origen, dentro) in filas:
        resultado.append({
            "coincide_dentro": bool(dentro),
            "direccion": "saliente" if origen in _ORIGENES_SALIENTES else "entrante",
            "via": _VIA_ORIGEN.get(origen),
            "conversacion_id": conv_id,
            "usuario_nombre": nombre or f"Usuario {conv_id}",
            "telefono": telefono,
            "dni": dni,
            "estado": estado,
            "campana": campana,
            "iniciado_en": iniciado_en.isoformat() if iniciado_en else None,
            "cerrado_en": cerrado_en.isoformat() if cerrado_en else None,
            "entrada_cola": entrada_cola.isoformat() if entrada_cola else None,
            "asignado_en": asignado_en.isoformat() if asignado_en else None,
            "asesor_nombre": asesor_nombre,
            "atendieron": atendieron,
            "etiqueta": etiqueta,
        })
    return resultado


def _buscar_conversaciones_rapida(query: str, campana_ids: list | None = None) -> list | None:
    """Búsqueda con prefijo, sin recorrer mensajes ni variables (usa los índices de usuarios_webchat):
       C997855645 -> celular exacto · D40401071 -> documento exacto.
    None = la consulta no lleva prefijo: sigue la búsqueda de siempre (nombre, #código, "contiene", etc.).
    Un nombre como "Carlos" o "Diana" NO se confunde: tras la letra solo se aceptan dígitos."""
    m_cel = re.fullmatch(r"[cC]\s*\+?([\d\s-]{9,16})", query)
    m_doc = re.fullmatch(r"[dD]\s*(\d{7,12})", query)
    if not m_cel and not m_doc:
        return None
    if m_cel:
        digitos = re.sub(r"\D", "", m_cel.group(1))
        nueve = digitos[-9:] if digitos.startswith("51") and len(digitos) == 11 else digitos
        variantes = list({nueve, "51" + nueve, "+51" + nueve, digitos})
        columna, exacto = "u.telefono", variantes
        sufijo = nueve if len(nueve) == 9 else None
    else:
        digitos = m_doc.group(1)
        columna, exacto, sufijo = "u.dni", list({digitos, digitos.lstrip("0") or digitos, digitos.zfill(8)}), None

    def _consulta(cur, condicion: str, parametros: tuple) -> list:
        cur.execute(
            f"""SELECT {_COLUMNAS_BUSQUEDA}{_SQL_ASESORES_CONV}, c.origen, FALSE AS dentro
                FROM usuarios_webchat u
                JOIN conversaciones c ON c.usuario_id = u.id
                LEFT JOIN campanas cam ON cam.id = c.campana_id
                LEFT JOIN asesores a ON a.id = c.asesor_id
                LEFT JOIN etiquetas_cierre et ON et.id = c.etiqueta_cierre_id
                WHERE {condicion} AND (%s::int[] IS NULL OR c.campana_id = ANY(%s::int[]))
                ORDER BY c.iniciado_en DESC LIMIT 50""", parametros + (campana_ids, campana_ids))
        return cur.fetchall()

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            filas = _consulta(cur, f"{columna} = ANY(%s)", (exacto,))
            if not filas and sufijo:
                # Número guardado con otro formato (espacios, guiones): se compara por los últimos 9 dígitos.
                filas = _consulta(cur, "RIGHT(regexp_replace(u.telefono, '[^0-9]', '', 'g'), 9) = %s", (sufijo,))
            if not filas and sufijo:
                # Ficha sin celular (p. ej. borró sus datos con "No soy yo"): el que capturó el bot en la conversación.
                filas = _consulta(cur, "NULLIF(u.telefono, '') IS NULL AND RIGHT(regexp_replace("
                                       "c.variables_sesion->>'CELULAR', '[^0-9]', '', 'g'), 9) = %s", (sufijo,))
    finally:
        release_connection(conn)
    if not filas and m_doc:
        # Sin titular con ese documento: puede ser el PACIENTE de un "Pase de atención" (va dentro de la
        # conversación). Esa búsqueda es más lenta, por eso solo se hace si la rápida no encontró nada.
        return None
    return _resultado_busqueda(filas)


def _buscar_conversaciones(query: str, campana_ids: list | None = None) -> list:
    """Busca conversaciones (de cualquier estado: bot, en_cola, asignada o
    cerrada) por celular, DNI o nombre del cliente — usa ILIKE (contiene, sin
    importar mayúsculas) para no obligar a escribir el dato exacto completo.
    También por CÓDIGO de conversación: "6888" o "#6888" (ese resultado sale primero)."""
    query = (query or "").strip()
    rapida = _buscar_conversaciones_rapida(query, campana_ids)
    if rapida is not None:
        return rapida
    m_prefijo_doc = re.fullmatch(r"[dD]\s*(\d{7,12})", query)
    if m_prefijo_doc:       # "D40401071" sin titular: se busca el número "dentro" de las conversaciones (paciente de un pase)
        query = m_prefijo_doc.group(1)
    m_id = re.fullmatch(r"#?\s*(\d{1,9})", query)
    conv_id_buscado = int(m_id.group(1)) if m_id else None
    solo_codigo = query.startswith("#") or (conv_id_buscado is not None and len(query) < 3)
    # Documento (DNI 8 dígitos, CE hasta 12): además del titular de la conversación, se busca DENTRO de ella
    # (variables del bot y lo que escribió el cliente). Así se encuentra al PACIENTE de un "Pase de atención",
    # donde el usuario de la conversación es el admisionista de la clínica y no el paciente.
    busca_dentro = not solo_codigo and re.fullmatch(r"\d{7,12}", query) is not None
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            comodin = f"%{query}%" if not solo_codigo else None
            comodin_dentro = comodin if busca_dentro else None
            cur.execute(
                """
                SELECT c.id, """ + _U_NOMBRE + """, """ + _U_TELEFONO + """, """ + _U_DNI + """, c.estado, cam.nombre,
                       c.iniciado_en, c.cerrado_en, c.entrada_cola, c.asignado_en,
                       a.nombre_display, et.nombre, """ + _SQL_ASESORES_CONV + """, c.origen,
                       (%s::text IS NOT NULL AND c.id <> COALESCE(%s, 0)
                        AND COALESCE(""" + _U_NOMBRE + """, '') NOT ILIKE %s
                        AND COALESCE(""" + _U_TELEFONO + """, '') NOT ILIKE %s
                        AND COALESCE(""" + _U_DNI + """, '') NOT ILIKE %s) AS dentro
                FROM conversaciones c
                JOIN usuarios_webchat u ON u.id = c.usuario_id
                LEFT JOIN campanas cam ON cam.id = c.campana_id
                LEFT JOIN asesores a ON a.id = c.asesor_id
                LEFT JOIN etiquetas_cierre et ON et.id = c.etiqueta_cierre_id
                WHERE (u.nombre ILIKE %s OR u.telefono ILIKE %s OR u.dni ILIKE %s OR c.id = %s
                       OR (%s::text IS NOT NULL AND (NULLIF(u.nombre, '') IS NULL OR NULLIF(u.telefono, '') IS NULL)
                           AND (c.variables_sesion->>'NOMBRE_USUARIO' ILIKE %s OR c.variables_sesion->>'CELULAR' ILIKE %s))
                       OR (%s::text IS NOT NULL AND (
                             c.variables_sesion::text ILIKE %s
                             OR c.id IN (SELECT m.conversacion_id FROM mensajes m
                                         WHERE m.emisor_tipo = 'usuario' AND m.contenido ILIKE %s))))
                  AND (%s::int[] IS NULL OR c.campana_id = ANY(%s::int[]))
                ORDER BY (c.id = %s) DESC, c.iniciado_en DESC
                LIMIT 50
                """,
                (comodin_dentro, conv_id_buscado, comodin, comodin, comodin,
                 comodin, comodin, comodin, conv_id_buscado,
                 comodin, comodin, comodin,
                 comodin_dentro, comodin_dentro, comodin_dentro,
                 campana_ids, campana_ids, conv_id_buscado),
            )
            resultado = []
            for (conv_id, nombre, telefono, dni, estado, campana, iniciado_en, cerrado_en,
                 entrada_cola, asignado_en, asesor_nombre, etiqueta, atendieron, origen, dentro) in cur.fetchall():
                resultado.append({
                    # True = el dato NO es del titular: está dentro de la conversación (p. ej. paciente de un pase).
                    "coincide_dentro": bool(dentro),
                    # Igual que en el historial: 📤 saliente = la abrió un SMS que le mandamos; 📥 entrante = nos buscó.
                    "direccion": "saliente" if origen in _ORIGENES_SALIENTES else "entrante",
                    "via": _VIA_ORIGEN.get(origen),
                    "conversacion_id": conv_id,
                    "usuario_nombre": nombre or f"Usuario {conv_id}",
                    "telefono": telefono,
                    "dni": dni,
                    "estado": estado,
                    "campana": campana,
                    "iniciado_en": iniciado_en.isoformat() if iniciado_en else None,
                    "cerrado_en": cerrado_en.isoformat() if cerrado_en else None,
                    "entrada_cola": entrada_cola.isoformat() if entrada_cola else None,
                    "asignado_en": asignado_en.isoformat() if asignado_en else None,
                    "asesor_nombre": asesor_nombre,
                    "atendieron": atendieron,
                    "etiqueta": etiqueta,
                })
            return resultado
    finally:
        release_connection(conn)


def _buscar_conversaciones_bot(telefono: str, campana_ids: list | None = None) -> list:
    """Busca, SOLO por celular, conversaciones que TODAVÍA no llegan a un
    asesor (siguen en el flujo del bot o esperando en cola) — para que un
    supervisor pueda encontrar a alguien que está atorado navegando el
    chatbot y ayudarlo en vivo, sin esperar a que la conversación derive a
    un asesor."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            comodin = f"%{telefono}%"
            cur.execute(
                """
                SELECT c.id, """ + _U_NOMBRE + """, """ + _U_TELEFONO + """, """ + _U_DNI + """,
                       c.estado, c.iniciado_en, c.entrada_cola
                FROM conversaciones c
                JOIN usuarios_webchat u ON u.id = c.usuario_id
                WHERE c.estado IN ('bot', 'en_cola') AND """ + _U_TELEFONO + """ ILIKE %s
                  -- Supervisor de campaña: las de sus campañas y, además, las que siguen en el bot SIN campaña
                  -- (todavía no eligieron o no llegan a una), para poder ayudarlas (p. ej. validar el celular).
                  AND (%s::int[] IS NULL OR c.campana_id = ANY(%s::int[])
                       OR (c.campana_id IS NULL AND c.estado = 'bot'))
                ORDER BY c.iniciado_en DESC
                LIMIT 50
                """,
                (comodin, campana_ids, campana_ids),
            )
            resultado = []
            for conv_id, nombre, telefono_u, dni, estado, iniciado_en, entrada_cola in cur.fetchall():
                resultado.append({
                    "conversacion_id": conv_id,
                    "usuario_nombre": nombre or f"Usuario {conv_id}",
                    "telefono": telefono_u,
                    "dni": dni,
                    "estado": estado,
                    "iniciado_en": iniciado_en.isoformat() if iniciado_en else None,
                    "entrada_cola": entrada_cola.isoformat() if entrada_cola else None,
                })
            return resultado
    finally:
        release_connection(conn)


def _obtener_conversacion_ayuda_bot(conversacion_id) -> dict | None:
    """Datos básicos de una conversación SOLO si todavía está en el bot o en
    cola (o sea, sin asesor asignado) — es la condición para que un asesor
    pueda "ayudar en el bot". None si no existe o ya está asignada/cerrada."""
    try:
        conversacion_id = int(conversacion_id)
    except (TypeError, ValueError):
        return None
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT c.estado, COALESCE(NULLIF(u.nombre,''), c.variables_sesion->>'NOMBRE_USUARIO'), COALESCE(NULLIF(u.telefono,''), c.variables_sesion->>'CELULAR'), COALESCE(NULLIF(u.dni,''), c.variables_sesion->>'DNI')
                   FROM conversaciones c JOIN usuarios_webchat u ON u.id = c.usuario_id
                   WHERE c.id = %s""",
                (conversacion_id,),
            )
            row = cur.fetchone()
    finally:
        release_connection(conn)
    if not row or row[0] not in ("bot", "en_cola"):
        return None
    estado, nombre, telefono, dni = row
    return {"conversacion_id": conversacion_id, "estado": estado,
            "usuario_nombre": nombre or f"Usuario {conversacion_id}",
            "telefono": telefono, "dni": dni}


async def _payload_permisos_supervisor(supervisor_id: int, alcance) -> dict:
    """Permisos que ve la consola. Si es máximo real, también el catálogo para «Ver como»."""
    real = await asyncio.to_thread(supervisor.obtener_alcance, supervisor_id, True)
    p = {"maximo": alcance is None,
         "campanas": [] if alcance is None else alcance["nombres"]}
    if real is None:
        p["puede_ver_como"] = True
        p["campanas_todas"] = await asyncio.to_thread(supervisor.obtener_campanas)
        p["ver_como"] = [] if alcance is None else list(alcance["ids"])
    return {"type": "permisos_supervisor", "payload": p}


async def _rechazar_ws(websocket: WebSocket, codigo: int):
    """Acepta y cierra con el código: cerrar ANTES de aceptar se convierte en un 403 del handshake y el navegador
    solo ve "1006", así que la consola no sabía que su sesión expiró y reintentaba para siempre (13/11: una consola
    con el token vencido reconectaba ~20 veces por minuto). Con 4401/4403 la consola deja de reintentar."""
    with contextlib.suppress(Exception):
        await websocket.accept()
        await websocket.close(code=codigo)


@app.websocket("/ws/lp")
async def ws_linea_preferente(websocket: WebSocket, token: str | None = None):
    """Tiempo real de la PWA de la Línea Preferente: el servidor avisa qué grupo/tema cambió y la PWA pide lo
    nuevo por REST. Del lado del miembro solo llegan "ping" y "escribiendo"."""
    contacto = await asyncio.to_thread(lp_grupos.leer_token, token)
    await websocket.accept()
    if not contacto:
        await websocket.send_json({"type": "lp_sesion_vencida", "payload": {}})
        await websocket.close(code=4001)
        return
    lp_grupos.HUB.registrar(contacto["id"], websocket)
    try:
        await websocket.send_json({"type": "lp_conectado", "payload": {"contacto_id": contacto["id"]}})
        while True:
            data = await websocket.receive_json()
            tipo = (data or {}).get("type")
            payload = (data or {}).get("payload") or {}
            if tipo == "ping":
                await websocket.send_json({"type": "pong", "payload": {}})
            elif tipo == "escribiendo":
                try:
                    grupo_id, tema_id = int(payload.get("grupo_id")), int(payload.get("tema_id"))
                except (TypeError, ValueError):
                    continue
                if contacto["id"] in await asyncio.to_thread(lp_grupos.miembros_de, grupo_id):
                    await _lp_difundir(grupo_id, {"type": "lp_escribiendo", "payload": {
                        "grupo_id": grupo_id, "tema_id": tema_id, "contacto_id": contacto["id"],
                        "nombre": contacto["nombre"]}}, excluir=contacto["id"])
    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001
        logger.warning("Línea Preferente: WebSocket de la PWA cerrado con error", exc_info=True)
    finally:
        lp_grupos.HUB.quitar(contacto["id"], websocket)


@app.websocket("/ws/supervisor")
async def ws_supervisor(websocket: WebSocket, token: str):
    """wss://.../ws/supervisor?token=<jwt de un usuario con rol='supervisor'>"""
    supervisor_id = auth.decodificar_token(token)
    if supervisor_id is None:
        await _rechazar_ws(websocket, 4401)
        return

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT rol FROM asesores WHERE id = %s", (supervisor_id,))
            row = cur.fetchone()
    finally:
        release_connection(conn)

    if row is None or row[0] != "supervisor":
        await _rechazar_ws(websocket, 4403)  # autenticado, pero no es supervisor
        return

    alcance = supervisor.obtener_alcance(supervisor_id)
    await manager.connect_supervisor(supervisor_id, websocket, alcance)
    try:
        await websocket.send_json({"type": "version_servidor", "payload": _version_consolas()})
        await manager.enviar_a_supervisor(supervisor_id, await _payload_permisos_supervisor(supervisor_id, alcance))
        await supervisor.enviar_estado_global(supervisor_id, manager)
        await supervisor.enviar_etiquetas(supervisor_id, manager, a_asesor=False)
        await supervisor.enviar_configuracion(supervisor_id, manager)
        await supervisor.enviar_respuestas_rapidas(supervisor_id, manager, a_asesor=False)
        await _notificar_validaciones(supervisor_id)

        while True:
            data = await websocket.receive_json()
            tipo = data.get("type")
            payload = data.get("payload", {}) or {}
            conversacion_id = payload.get("conversacion_id")

            # El alcance se vuelve a leer en cada acción: si el supervisor máximo le cambia las
            # campañas a alguien, vale desde su siguiente clic (sin esperar a que reconecte).
            alcance = await asyncio.to_thread(supervisor.obtener_alcance, supervisor_id)
            manager.supervisor_alcance[supervisor_id] = alcance

            if tipo == "ver_como":
                # Solo el supervisor máximo REAL puede simular el alcance de un supervisor de campaña.
                real = await asyncio.to_thread(supervisor.obtener_alcance, supervisor_id, True)
                if real is not None:
                    await websocket.send_json({"type": "error_permiso", "payload": {
                        "motivo": "Solo el supervisor máximo puede usar «Ver como».", "accion": tipo}})
                    continue
                ids = [i for i in (payload.get("campana_ids") or []) if isinstance(i, int)]
                supervisor.fijar_ver_como(supervisor_id, ids)
                alcance = await asyncio.to_thread(supervisor.obtener_alcance, supervisor_id)
                manager.supervisor_alcance[supervisor_id] = alcance
                await manager.enviar_a_supervisor(supervisor_id, await _payload_permisos_supervisor(supervisor_id, alcance))
                await supervisor.enviar_estado_global(supervisor_id, manager)
                await supervisor.enviar_etiquetas(supervisor_id, manager, a_asesor=False)
                await supervisor.enviar_configuracion(supervisor_id, manager)
                await supervisor.enviar_respuestas_rapidas(supervisor_id, manager, a_asesor=False)
                continue

            if tipo == "consultar_validacion_pendiente":
                await websocket.send_json({"type": "validacion_pendiente", "payload": {
                    "conversacion_id": conversacion_id,
                    "validacion_pendiente": await asyncio.to_thread(_validacion_pendiente, conversacion_id)}})
                continue

            # Validar el celular sin código: cualquier supervisor (la conversación aún está en el bot, sin campaña).
            if tipo == "validar_celular_manual":
                r = await _validar_celular_manual(conversacion_id, supervisor_id)
                await websocket.send_json({"type": "validacion_manual_resultado",
                                           "payload": {**r, "conversacion_id": conversacion_id}})
                if r.get("ok"):
                    await _notificar_validaciones()
                continue

            # Clientes que tocaron "No me llega el código" (cualquier supervisor: aún no tienen campaña).
            if tipo == "listar_validaciones_pendientes":
                await _notificar_validaciones(supervisor_id)
                continue

            if alcance is not None:
                motivo = await asyncio.to_thread(supervisor.motivo_denegado, tipo, payload, alcance)
                if motivo:
                    await websocket.send_json({"type": "error_permiso",
                                               "payload": {"motivo": motivo, "accion": tipo,
                                                           "conversacion_id": conversacion_id}})
                    continue

            if tipo in _TIPOS_FIABLES_STAFF and payload.get("cid"):
                if not await _registrar_cid(f"supervisor:{supervisor_id}", str(payload["cid"])[:64]):
                    await websocket.send_json({"type": "mensaje_propio_guardado", "payload": {
                        "conversacion_id": conversacion_id, "cid": payload.get("cid"), "dup": True}})
                    continue

            if tipo == "escuchar_conversacion":
                manager.registrar_escucha(supervisor_id, conversacion_id)
                if not payload.get("reconexion"):  # re-enganche tras caída: no es una escucha nueva
                    _registrar_escucha_db(conversacion_id, supervisor_id, "escucha_inicio")
                await manager.enviar_a_supervisor(supervisor_id, {
                    "type": "historial_conversacion",
                    "payload": {"conversacion_id": conversacion_id, "historial": _obtener_historial(conversacion_id),
                                "campana_id": _campana_de_conversacion(conversacion_id),
                                "bandera": _obtener_bandera(conversacion_id),
                                "aviso_inactividad_activo": _obtener_aviso_inactividad_activo(conversacion_id),
                                "validacion_pendiente": await asyncio.to_thread(_validacion_pendiente, conversacion_id)},
                })

            elif tipo == "dejar_de_escuchar":
                manager.quitar_escucha(supervisor_id, conversacion_id)
                _registrar_escucha_db(conversacion_id, supervisor_id, "escucha_fin")

            elif tipo == "enviar_susurro":
                texto = payload.get("texto")
                asesor_actual = _obtener_asesor_actual(conversacion_id)
                _guardar_susurro(conversacion_id, supervisor_id, texto)
                if asesor_actual:
                    await manager.enviar_a_asesor(asesor_actual, {
                        "type": "susurro_recibido",
                        "payload": {"conversacion_id": conversacion_id, "texto": texto,
                                    "supervisor_nombre": _nombre_display(supervisor_id)},
                    })

            elif tipo == "tomar_control":
                asesor_anterior = _tomar_control(conversacion_id, supervisor_id)
                if asesor_anterior:
                    await manager.enviar_a_asesor(asesor_anterior, {
                        "type": "supervisor_tomo_control",
                        "payload": {"conversacion_id": conversacion_id},
                    })
                    await supervisor.notificar_cambio_asesor(asesor_anterior, manager)

            elif tipo == "responder_directo":
                texto = payload.get("texto")
                respondido_a_id = payload.get("respondido_a_id")
                mensaje_id = _guardar_respuesta_directa(conversacion_id, supervisor_id, texto, respondido_a_id)
                respondido_a = _obtener_preview_mensaje(respondido_a_id)
                await manager.enviar_a_widget(conversacion_id, {
                    "type": "mensaje_asesor",
                    "payload": {"texto": texto,
                                # Sin nombre si el supervisor apagó "Nombre visible": el widget no pone prefijo.
                                "asesor_nombre": _nombre_display(supervisor_id) if payload.get("mostrar_nombre", True) else "",
                                "mensaje_id": mensaje_id, "respondido_a": respondido_a},
                })
                await websocket.send_json({
                    "type": "mensaje_propio_guardado",
                    "payload": {"conversacion_id": conversacion_id, "mensaje_id": mensaje_id, "cid": payload.get("cid")},
                })
                await manager.notificar_escuchas(conversacion_id, {
                    "type": "mensaje_conversacion",
                    "payload": {"conversacion_id": conversacion_id, "emisor_tipo": "supervisor", "texto": texto,
                                "mensaje_id": mensaje_id, "respondido_a": respondido_a},
                })
                # Si la conversación sigue asignada a un asesor (no se le quitó el
                # control), que también vea en su consola lo que el supervisor
                # le contestó al usuario en su nombre — si no, su vista queda
                # desactualizada respecto a lo que el usuario ya recibió.
                asesor_actual = _obtener_asesor_actual(conversacion_id)
                if asesor_actual:
                    await manager.enviar_a_asesor(asesor_actual, {
                        "type": "mensaje_supervisor_directo",
                        "payload": {"conversacion_id": conversacion_id, "texto": texto,
                                    "supervisor_nombre": _nombre_display(supervisor_id), "mensaje_id": mensaje_id},
                    })

            elif tipo == "responder_directo_archivo":
                ruta = payload.get("ruta")
                mensaje_id = _guardar_mensaje_staff_archivo(conversacion_id, ruta, "supervisor", supervisor_id)
                await manager.enviar_a_widget(conversacion_id, {
                    "type": "archivo_asesor",
                    "payload": {"ruta": ruta, "asesor_nombre": _nombre_display(supervisor_id), "mensaje_id": mensaje_id},
                })
                await websocket.send_json({
                    "type": "mensaje_propio_guardado",
                    "payload": {"conversacion_id": conversacion_id, "mensaje_id": mensaje_id, "cid": payload.get("cid")},
                })
                await manager.notificar_escuchas(conversacion_id, {
                    "type": "mensaje_conversacion",
                    "payload": {"conversacion_id": conversacion_id, "emisor_tipo": "supervisor",
                                "texto": "📎 Imagen enviada", "ruta": ruta, "mensaje_id": mensaje_id},
                })
                asesor_actual = _obtener_asesor_actual(conversacion_id)
                if asesor_actual:
                    await manager.enviar_a_asesor(asesor_actual, {
                        "type": "archivo_supervisor_directo",
                        "payload": {"conversacion_id": conversacion_id, "ruta": ruta,
                                    "supervisor_nombre": _nombre_display(supervisor_id)},
                    })

            elif tipo == "editar_mensaje":
                resultado = _editar_mensaje(payload.get("mensaje_id"), conversacion_id,
                                             "supervisor", supervisor_id, payload.get("texto"))
                if resultado:
                    await _difundir_mensaje_modificado("mensaje_editado", conversacion_id, resultado)

            elif tipo == "eliminar_mensaje":
                resultado = _eliminar_mensaje(payload.get("mensaje_id"), conversacion_id,
                                               "supervisor", supervisor_id, _nombre_display(supervisor_id))
                if resultado:
                    await _difundir_mensaje_modificado("mensaje_eliminado", conversacion_id, resultado)

            elif tipo == "reaccionar_mensaje":
                resultado = _reaccionar_mensaje(payload.get("mensaje_id"), conversacion_id,
                                                 f"supervisor:{supervisor_id}", payload.get("emoji"))
                if resultado:
                    await _difundir_mensaje_modificado("mensaje_reaccion", conversacion_id, resultado)

            elif tipo == "cambiar_bandera":
                resultado = _cambiar_bandera(conversacion_id, payload.get("bandera"), asesor_id_esperado=None)
                if resultado:
                    await _difundir_bandera_cambiada(conversacion_id, resultado["bandera"], resultado["asesor_id"])

            elif tipo == "cambiar_aviso_inactividad":
                activo = bool(payload.get("activo"))
                _set_aviso_inactividad_conversacion(conversacion_id, activo, asesor_id_esperado=None)
                await manager.enviar_a_supervisor(supervisor_id, {
                    "type": "aviso_inactividad_cambiado",
                    "payload": {"conversacion_id": conversacion_id, "activo": activo},
                })
                asesor_dueno = _obtener_asesor_actual(conversacion_id)
                if asesor_dueno:
                    await manager.enviar_a_asesor(asesor_dueno, {
                        "type": "aviso_inactividad_cambiado",
                        "payload": {"conversacion_id": conversacion_id, "activo": activo},
                    })

            elif tipo == "cambiar_cupo":
                asesor_id_objetivo = payload.get("asesor_id")
                nuevo_cupo = payload.get("nuevo_cupo")
                _cambiar_cupo_asesor(asesor_id_objetivo, nuevo_cupo)
                await supervisor.notificar_cambio_asesor(asesor_id_objetivo, manager)

            elif tipo == "cambiar_pausa_asesor":
                # El supervisor pausa o reanuda a un asesor conectado. Usa la misma pausa que el
                # asesor (queda registrada en asesor_pausas con motivo "otro" y el detalle indicado).
                try:
                    asesor_id_objetivo = int(payload.get("asesor_id"))
                except (TypeError, ValueError):
                    continue
                pausar = bool(payload.get("pausado"))
                if not manager.asesor_conectado(asesor_id_objetivo):
                    await manager.enviar_a_supervisor(supervisor_id, {
                        "type": "error_pausa_asesor",
                        "payload": {"asesor_id": asesor_id_objetivo,
                                    "motivo": "El asesor no está conectado."},
                    })
                    continue
                _cambiar_pausa_asesor(
                    asesor_id_objetivo, pausar, "otro" if pausar else None,
                    "Pausado por supervisor" if pausar else None,
                )
                await manager.enviar_a_asesor(asesor_id_objetivo, {
                    "type": "pausa_por_supervisor",
                    "payload": {"pausado": pausar},
                })
                if not pausar:
                    # al reanudar, intenta tomar de la cola de inmediato (igual que el asesor)
                    await asignacion.asignar_desde_cola_para_asesor(asesor_id_objetivo, manager)
                await supervisor.notificar_cambio_asesor(asesor_id_objetivo, manager)

            elif tipo == "crear_etiqueta":
                supervisor.crear_etiqueta(payload.get("nombre"), campana_ids=payload.get("campana_ids"))
                await supervisor.notificar_etiquetas_a_todos(manager)

            elif tipo == "editar_etiqueta":
                supervisor.editar_etiqueta(payload.get("id"), nombre=payload.get("nombre"),
                                            activo=payload.get("activo"), campana_ids=payload.get("campana_ids"))
                await supervisor.notificar_etiquetas_a_todos(manager)

            elif tipo == "eliminar_etiqueta":
                supervisor.eliminar_etiqueta(payload.get("id"))
                await supervisor.notificar_etiquetas_a_todos(manager)

            elif tipo == "crear_respuesta_rapida":
                titulo = (payload.get("titulo") or "").strip()
                cuerpo = (payload.get("cuerpo") or "").strip()
                campana_id = payload.get("campana_id")
                if not titulo or not cuerpo or not campana_id:
                    await manager.enviar_a_supervisor(supervisor_id, {
                        "type": "error_configuracion",
                        "payload": {"motivo": "Falta título, cuerpo o campaña para la respuesta rápida."},
                    })
                else:
                    supervisor.crear_respuesta_rapida(titulo, cuerpo, campana_id)
                    await supervisor.notificar_respuestas_rapidas_a_todos(manager)

            elif tipo == "editar_respuesta_rapida":
                supervisor.editar_respuesta_rapida(
                    payload.get("id"), titulo=payload.get("titulo"), cuerpo=payload.get("cuerpo"),
                    campana_id=payload.get("campana_id"), activo=payload.get("activo"),
                )
                await supervisor.notificar_respuestas_rapidas_a_todos(manager)

            elif tipo == "eliminar_respuesta_rapida":
                supervisor.eliminar_respuesta_rapida(payload.get("id"))
                await supervisor.notificar_respuestas_rapidas_a_todos(manager)

            elif tipo == "guardar_mensaje_cierre":
                supervisor.guardar_configuracion("mensaje_cierre_conversacion", payload.get("texto", ""))

            elif tipo == "guardar_mensaje_bienvenida":
                supervisor.guardar_configuracion("mensaje_bienvenida_asesor", payload.get("texto", ""))

            elif tipo == "guardar_inactividad_minutos":
                try:
                    minutos = int(payload.get("minutos"))
                    if minutos < 1:
                        raise ValueError
                except (TypeError, ValueError):
                    await manager.enviar_a_supervisor(supervisor_id, {
                        "type": "error_configuracion",
                        "payload": {"motivo": "Ingresa un número de minutos válido (mayor a 0)."},
                    })
                else:
                    supervisor.guardar_configuracion("inactividad_minutos", str(minutos))
                    await supervisor.enviar_configuracion(supervisor_id, manager)

            elif tipo == "refrescar_estado":
                await supervisor.enviar_estado_global(supervisor_id, manager)

            elif tipo == "obtener_asesores_admin":
                await manager.enviar_a_supervisor(supervisor_id, {
                    "type": "asesores_admin",
                    "payload": {"asesores": supervisor.listar_asesores_admin(),
                                "campanas": supervisor.obtener_campanas()},
                })

            elif tipo == "crear_asesor":
                supervisor.crear_asesor(
                    payload.get("usuario"), payload.get("nombre"), payload.get("nombre_display"),
                    payload.get("password"), payload.get("rol", "asesor"), payload.get("campana_ids", []),
                )
                await supervisor.notificar_asesores_admin_a_todos(manager)
                await supervisor.notificar_estado_global_a_todos(manager)

            elif tipo == "editar_asesor":
                supervisor.editar_asesor(
                    payload.get("asesor_id"), nombre_display=payload.get("nombre_display"),
                    rol=payload.get("rol"), activo=payload.get("activo"), cupo=payload.get("cupo"),
                    campana_ids=payload.get("campana_ids"),
                )
                await supervisor.notificar_asesores_admin_a_todos(manager)
                await supervisor.notificar_estado_global_a_todos(manager)

            elif tipo == "editar_campanas_asesor":
                # Supervisor de campaña (o máximo): agrega/quita campañas a un asesor. No crea usuarios ni toca
                # otros datos. Los permisos ya se revisaron arriba (supervisor.motivo_denegado).
                resultado = await asyncio.to_thread(supervisor.editar_campanas_asesor, payload.get("asesor_id"),
                                                    payload.get("campana_ids") or [], alcance)
                await manager.enviar_a_supervisor(supervisor_id, {"type": "resultado_campanas_asesor", "payload": resultado})
                if resultado.get("ok"):
                    logger.info("Supervisor %s cambió las campañas del asesor %s a %s", supervisor_id,
                                payload.get("asesor_id"), payload.get("campana_ids"))
                    await supervisor.notificar_asesores_admin_a_todos(manager)
                    await supervisor.notificar_estado_global_a_todos(manager)

            elif tipo == "quitar_2fa_asesor":
                totp.desactivar(payload.get("asesor_id"))
                await supervisor.notificar_asesores_admin_a_todos(manager)

            elif tipo == "resetear_password_asesor":
                supervisor.resetear_password_asesor(payload.get("asesor_id"), payload.get("password"))

            elif tipo == "cerrar_conversacion":
                etiqueta_cierre_id = payload.get("etiqueta_cierre_id")
                await _cerrar_y_notificar(conversacion_id, etiqueta_cierre_id, "supervisor")
                manager.quitar_escucha(supervisor_id, conversacion_id)

            elif tipo == "buscar_conversaciones":
                consulta = (payload.get("query") or "").strip()
                await manager.enviar_a_supervisor(supervisor_id, {
                    "type": "resultados_busqueda",
                    "payload": {"query": consulta, "resultados": _buscar_conversaciones(
                        consulta, None if alcance is None else alcance["ids"]) if consulta else []},
                })

            elif tipo == "buscar_conversaciones_bot":
                telefono = (payload.get("telefono") or "").strip()
                await manager.enviar_a_supervisor(supervisor_id, {
                    "type": "resultados_busqueda_bot",
                    "payload": {
                        "telefono": telefono,
                        "resultados": _buscar_conversaciones_bot(
                            telefono, None if alcance is None else alcance["ids"]) if telefono else [],
                    },
                })

            elif tipo == "obtener_historial_usuario":
                # 🕘 Historial del cliente desde el panel de escucha (mismo que ve el asesor).
                historial = await asyncio.to_thread(_historial_cliente, conversacion_id)
                await manager.enviar_a_supervisor(supervisor_id, {
                    "type": "historial_usuario", "payload": {"conversacion_id": conversacion_id, **historial}})

            elif tipo == "buscar_sms":
                r = await asyncio.to_thread(_buscar_sms, payload.get("celular"))
                await manager.enviar_a_supervisor(supervisor_id, {"type": "resultados_sms", "payload": r})

            elif tipo == "ver_conversacion":
                # Vista de solo lectura para una conversación encontrada en el
                # buscador que YA está cerrada (o en bot/en_cola) — no usa el
                # flujo de "escuchar" porque esas no tienen susurro/control/cierre.
                conv_id = payload.get("conversacion_id")
                await manager.enviar_a_supervisor(supervisor_id, {
                    "type": "detalle_conversacion",
                    "payload": {"conversacion_id": conv_id, "historial": _obtener_historial(conv_id)},
                })

            elif tipo == "listar_asesores":
                # Para el selector de "Transferir a..." desde el panel de escucha.
                await supervisor.enviar_lista_asesores(supervisor_id, manager, a_asesor=False)

            elif tipo in ("listar_campanas_admin", "crear_campana", "editar_campana"):
                # Solo el supervisor máximo (el resto ya fue rechazado arriba).
                resultado = {"ok": True}
                if tipo == "crear_campana":
                    resultado = await asyncio.to_thread(
                        supervisor.crear_campana, payload.get("nombre"),
                        payload.get("mensaje_fuera_horario"), payload.get("dias"))
                elif tipo == "editar_campana":
                    resultado = await asyncio.to_thread(
                        supervisor.editar_campana, payload.get("id"),
                        payload.get("nombre"), payload.get("activo"), payload.get("encuesta"))
                if not resultado.get("ok"):
                    await manager.enviar_a_supervisor(supervisor_id, {
                        "type": "error_campanas", "payload": {"motivo": resultado.get("motivo")}})
                else:
                    await manager.enviar_a_supervisor(supervisor_id, {
                        "type": "campanas_admin",
                        "payload": {"campanas": await asyncio.to_thread(supervisor.listar_campanas_admin),
                                    "creada": resultado.get("codigo")}})
                    if tipo != "listar_campanas_admin":
                        # Que el resto de pantallas (asesores, horarios, feriados, reporte) vean la campaña ya.
                        await supervisor.notificar_asesores_admin_a_todos(manager)
                        await manager.enviar_a_todos_supervisores({
                            "type": "horarios_actuales",
                            "payload": {"campanas": await asyncio.to_thread(supervisor.listar_horarios)}})
                        await supervisor.notificar_estado_global_a_todos(manager)

            elif tipo == "listar_horarios":
                await manager.enviar_a_supervisor(supervisor_id, {
                    "type": "horarios_actuales",
                    "payload": {"campanas": supervisor.listar_horarios()},
                })

            elif tipo in ("listar_feriados", "crear_feriado", "eliminar_feriados"):
                if tipo == "crear_feriado":
                    resultado = supervisor.crear_feriado(
                        payload.get("fecha"), payload.get("descripcion"), payload.get("mensaje"),
                        payload.get("campana_ids") or [], supervisor_id)
                elif tipo == "eliminar_feriados":
                    resultado = supervisor.eliminar_feriados(payload.get("ids") or [])
                else:
                    resultado = {"ok": True}
                if resultado.get("ok"):
                    await manager.enviar_a_supervisor(supervisor_id, {
                        "type": "feriados_actuales",
                        "payload": {"feriados": supervisor.listar_feriados(),
                                    "campanas": supervisor.obtener_campanas()},
                    })
                else:
                    await manager.enviar_a_supervisor(supervisor_id, {
                        "type": "error_feriados", "payload": {"motivo": resultado.get("motivo")}})

            elif tipo == "guardar_horarios":
                resultado = supervisor.guardar_horarios(
                    payload.get("campana_codigo"),
                    payload.get("mensaje_fuera_horario"),
                    payload.get("dias") or [],
                )
                if resultado.get("ok"):
                    await manager.enviar_a_supervisor(supervisor_id, {
                        "type": "horarios_actuales",
                        "payload": {"campanas": supervisor.listar_horarios()},
                    })
                else:
                    await manager.enviar_a_supervisor(supervisor_id, {
                        "type": "error_horarios",
                        "payload": {"motivo": resultado.get("motivo")},
                    })

            elif tipo == "transferir_conversacion":
                asesor_destino_id = payload.get("asesor_destino_id")
                resultado = await asignacion.transferir_conversacion(conversacion_id, asesor_destino_id, manager)
                if not resultado.get("ok"):
                    await manager.enviar_a_supervisor(supervisor_id, {
                        "type": "error_transferencia",
                        "payload": {"conversacion_id": conversacion_id, "motivo": resultado.get("motivo")},
                    })

            elif tipo == "listar_opciones_menu":
                opciones = await asyncio.to_thread(bot_engine.opciones_para_devolver, int(conversacion_id or 0))
                await manager.enviar_a_supervisor(supervisor_id, {
                    "type": "opciones_menu",
                    "payload": {"conversacion_id": conversacion_id,
                                "opciones": [{"codigo": o["codigo"], "label": o["label"]} for o in opciones]},
                })

            elif tipo == "devolver_a_opcion":
                resultado = await _devolver_a_opcion(conversacion_id, str(payload.get("codigo") or ""),
                                                     supervisor_id=supervisor_id)
                if not resultado.get("ok"):
                    await manager.enviar_a_supervisor(supervisor_id, {
                        "type": "error_transferencia",
                        "payload": {"conversacion_id": conversacion_id, "motivo": resultado.get("motivo")},
                    })

            elif tipo in ("pausar_conversacion", "reanudar_conversacion"):
                # El supervisor pasa la conversación a la bandeja "Pausados" del asesor que la
                # atiende (o la devuelve). No cambia estado ni asesor, igual que la pausa del asesor.
                pausar = tipo == "pausar_conversacion"
                dueno = _obtener_asesor_actual(conversacion_id)
                cambio = _set_pausa_conversacion(conversacion_id, dueno, pausar) if dueno else False
                if cambio:
                    await manager.enviar_a_asesor(dueno, {
                        "type": "conversacion_pausada" if pausar else "conversacion_reactivada",
                        "payload": {"conversacion_id": conversacion_id, "ok": True},
                    })
                    await supervisor.notificar_cambio_asesor(dueno, manager)

            elif tipo == "asignar_conversacion_manual":
                # Desde el panel de "Sin asignar" — conversaciones en_cola que
                # ningún asesor había tomado (por ejemplo, porque nadie de esa
                # campaña estaba conectado cuando el bot las derivó).
                asesor_destino_id = payload.get("asesor_destino_id")
                resultado = await asignacion.asignar_manual(conversacion_id, asesor_destino_id, manager)
                if not resultado.get("ok"):
                    await manager.enviar_a_supervisor(supervisor_id, {
                        "type": "error_asignacion_manual",
                        "payload": {"conversacion_id": conversacion_id, "motivo": resultado.get("motivo")},
                    })

            elif tipo == "petitorio_listar":
                # Mantenimiento Petitorio (sofi_petitorio, base "recetas"): cualquier supervisor.
                try:
                    r = await asyncio.to_thread(petitorio.listar, payload.get("query"), payload.get("filtro"))
                except Exception:
                    logger.exception("Petitorio: no se pudo listar")
                    r = {"ok": False, "motivo": "No se pudo leer el petitorio. Intenta de nuevo en un momento."}
                await manager.enviar_a_supervisor(supervisor_id, {"type": "petitorio_lista", "payload": r})

            elif tipo == "petitorio_guardar":
                r = await asyncio.to_thread(petitorio.guardar, payload, supervisor_id)
                await manager.enviar_a_supervisor(supervisor_id, {"type": "petitorio_guardado", "payload": r})

            elif tipo == "petitorio_historial":
                r = await asyncio.to_thread(petitorio.historial, payload.get("id"))
                await manager.enviar_a_supervisor(supervisor_id, {"type": "petitorio_historial", "payload": r})

            elif tipo == "buscar_usuarios_sofi":
                # Mantenimiento de pacientes (sofi_usuarios): solo supervisor.
                resultado = await asyncio.to_thread(usuarios_sofi.buscar, payload.get("query"))
                await manager.enviar_a_supervisor(supervisor_id, {"type": "resultados_usuarios_sofi", "payload": resultado})

            elif tipo == "guardar_usuario_sofi":
                resultado = await asyncio.to_thread(
                    usuarios_sofi.guardar, payload.get("doi"), payload.get("cambios"), supervisor_id)
                await manager.enviar_a_supervisor(supervisor_id, {"type": "resultado_guardar_usuario_sofi", "payload": resultado})

            elif tipo in ("obtener_nota_doi", "guardar_nota_doi"):
                # Nota interna del paciente (notas_cliente, por DNI/RUC) desde Mantenimiento de usuarios: la misma
                # que ve y edita el asesor en la conversación.
                doi = _documento_nota(payload.get("doi"))
                if not doi:
                    resultado = {"ok": False, "motivo": "Falta el DOI."}
                else:
                    try:
                        if tipo == "guardar_nota_doi":
                            nota = str(payload.get("nota") or "").strip()[:4000]
                            await asyncio.to_thread(_escribir_nota_cliente, doi, nota, supervisor_id)
                            logger.info("Nota del documento %s %s por el supervisor %s", doi,
                                        "guardada" if nota else "borrada", supervisor_id)
                        resultado = {"ok": True, "guardado": tipo == "guardar_nota_doi",
                                     **await asyncio.to_thread(_leer_nota_cliente, doi)}
                    except Exception:
                        logger.exception("No se pudo leer/guardar la nota del documento %s", doi)
                        resultado = {"ok": False, "documento": doi, "motivo": "No se pudo acceder a la nota. Intenta de nuevo."}
                await manager.enviar_a_supervisor(supervisor_id, {"type": "nota_doi", "payload": resultado})

            elif tipo == "enviar_sms_invitacion":
                resultado = await asyncio.to_thread(_enviar_sms_invitacion, payload.get("celular"), supervisor_id, payload.get("texto"),
                                                    payload.get("campana_id"), payload.get("asesor_destino_id"))
                await manager.enviar_a_supervisor(supervisor_id, {"type": "resultado_sms_invitacion", "payload": resultado})

            elif tipo == "enviar_archivo_sms":
                resultado = await asyncio.to_thread(_enviar_archivo_sms, payload.get("celular"), supervisor_id, "supervisor",
                                                    payload.get("ruta"), payload.get("nombre"))
                await manager.enviar_a_supervisor(supervisor_id, {"type": "resultado_archivo_sms", "payload": resultado})

            elif tipo == "destinos_sms_directo":
                await manager.enviar_a_supervisor(supervisor_id, {"type": "destinos_sms_directo",
                                                                  "payload": await asyncio.to_thread(_destinos_sms_directo, supervisor_id)})

            elif tipo == "texto_sms_invitacion":
                texto = await asyncio.to_thread(_texto_sms_invitacion)
                await manager.enviar_a_supervisor(supervisor_id, {"type": "texto_sms_invitacion", "payload": {"texto": texto, "max": SMS_INVITACION_MAX_CARACTERES}})

            elif tipo == "enviar_sms_saliente":
                resultado = await asyncio.to_thread(_enviar_sms_saliente, conversacion_id, supervisor_id)
                await manager.enviar_a_supervisor(supervisor_id, {
                    "type": "resultado_sms_saliente",
                    "payload": {"conversacion_id": conversacion_id, **resultado},
                })

    except WebSocketDisconnect:
        # Solo si este socket sigue vigente: si el supervisor ya reconectó, el viejo
        # no debe borrar la conexión ni las escuchas del nuevo.
        if manager.es_conexion_vigente_supervisor(supervisor_id, websocket):
            manager.disconnect_supervisor(supervisor_id)
            supervisor.fijar_ver_como(supervisor_id, None)  # "Ver como" no sobrevive a la sesión
