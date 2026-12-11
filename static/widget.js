/**
 * widget.js — Webchat Sanitas, embebible en cualquier sitio.
 *
 * Uso en el sitio de Sanitas:
 *   <script src="https://TU-DOMINIO/widget.js"
 *           data-api-base="https://webchat-api-249513164794.us-central1.run.app"
 *           data-logo="https://.../logo-sanitas.svg"
 *           defer></script>
 *
 * Todo el CSS vive dentro de un Shadow DOM para no chocar con los estilos
 * del sitio donde se embeba (WordPress de Sanitas u otro). No usa ninguna
 * variable/función global del sitio anfitrión.
 */
(function () {
  "use strict";

  const script = document.currentScript;
  const API_BASE = (script && script.dataset.apiBase) || "";
  const LOGO_URL = (script && script.dataset.logo) || "";
  // Línea Preferente (PWA /preferente): data-canal="preferente". Usa su propia llave de sesión, para no mezclarse
  // con una conversación del chat general abierta en el mismo navegador.
  const CANAL = ((script && script.dataset.canal) || "").toLowerCase() === "preferente" ? "preferente" : "";
  const CLAVE_SESION = CANAL ? "sanitas_webchat_sesion_preferente" : "sanitas_webchat_sesion";
  const WS_BASE = API_BASE.replace(/^https/, "wss").replace(/^http/, "ws");

  if (!API_BASE) {
    console.error("[webchat] Falta data-api-base en el <script> del widget.");
    return;
  }

  // ---------------------------------------------------------------------
  // Tokens de marca — un solo lugar para ajustar cuando Miguel confirme
  // el hex exacto y el logo definitivo.
  // ---------------------------------------------------------------------
  const TOKENS = CANAL ? {
    // Línea Preferente: azul noche + dorado (más sobrio y exclusivo que el chat general).
    azul: "#0B2A4F",
    azulOscuro: "#06162C",
    verde: "#D4AF5A",
    fondo: "#F6F4EF",
    texto: "#14223A",
    textoSuave: "#5E6878",
    burbujaUsuario: "#EFE6D1",
    burbujaBot: "#FFFFFF",
    borde: "#E4DFD3",
    checkLeido: "#2F7FD8",
  } : {
    azul: "#0A4C8C",
    azulOscuro: "#073A6B",
    verde: "#2FB88B",
    fondo: "#F7F9FB",
    texto: "#1A2B3C",
    textoSuave: "#5B6B7C",
    burbujaUsuario: "#D9FDD3",
    burbujaBot: "#EEF3F8",
    borde: "#E1E8EF",
    checkLeido: "#53BDEB",
  };

  // ---------------------------------------------------------------------
  // Shadow DOM host
  // ---------------------------------------------------------------------
  const host = document.createElement("div");
  host.id = "sanitas-webchat-host";
  document.body.appendChild(host);
  const root = host.attachShadow({ mode: "open" });

  // Detección de celular y factor de corrección (--k) para páginas sin meta viewport.
  let ajustarMovil = function () {
    const w = window.innerWidth, sw = (window.screen && window.screen.width) || w;
    const tactil = window.matchMedia && window.matchMedia("(pointer: coarse)").matches;
    const movil = w <= 480 || (tactil && Math.min(sw, (window.screen && window.screen.height) || sw) <= 820);
    host.classList.toggle("movil", !!movil);
    let k = 1;
    if (movil && sw > 0 && w > sw * 1.2) k = Math.min(w / sw, 3.5);
    host.style.setProperty("--k", String(k));
  };
  // Tamaño del texto (solo celular): 3 niveles. El normal ya es más grande que en la computadora (mensajes de 16 px
  // en vez de 14: se leían muy chicos en el celular) y los otros dos suben desde ahí. Con 16 px en la caja de texto,
  // además, el iPhone no hace zoom al tocarla.
  const FS_NIVELES_PX = [2, 3.5, 5];
  const CLAVE_FUENTE = "sanitas_webchat_fuente";
  let fsNivel = 0;
  try { const g = parseInt(localStorage.getItem(CLAVE_FUENTE), 10); if (g >= 0 && g < FS_NIVELES_PX.length) fsNivel = g; } catch (e) { /* sin almacenamiento */ }
  function aplicarFuente() {
    host.style.setProperty("--fs", (host.classList.contains("movil") ? FS_NIVELES_PX[fsNivel] : 0) + "px");
    root.querySelectorAll(".tam-op").forEach((b) => b.classList.toggle("activo", Number(b.dataset.nivel) === fsNivel));
  }
  const _ajustarMovilBase = ajustarMovil;
  ajustarMovil = function () { _ajustarMovilBase(); aplicarFuente(); };
  ajustarMovil();
  window.addEventListener("resize", ajustarMovil);
  window.addEventListener("orientationchange", ajustarMovil);
  // Algunos sitios cambian el ancho de la página después de cargar (imágenes, menús,
  // scripts): se vuelve a medir unos segundos después y cuando la ventana visible cambia.
  [300, 1000, 2500, 5000].forEach(function (ms) { setTimeout(ajustarMovil, ms); });
  window.addEventListener("load", ajustarMovil);
  if (window.visualViewport) window.visualViewport.addEventListener("resize", ajustarMovil);
  // Diagnóstico: abrir la página con ?sofidebug=1 muestra las medidas en pantalla.
  if (/[?&]sofidebug=1/.test(location.search)) {
    const dbg = document.createElement("div");
    dbg.style.cssText = "position:fixed;left:0;top:0;z-index:2147483647;background:#000;color:#0f0;font:11px monospace;padding:4px;white-space:pre;pointer-events:none;transform-origin:top left;";
    document.body.appendChild(dbg);
    const pintar = function () {
      const b = host.shadowRoot && host.shadowRoot.querySelector(".burbuja");
      const r = b ? b.getBoundingClientRect() : { width: 0 };
      const vv = window.visualViewport || {};
      const k = parseFloat(host.style.getPropertyValue("--k")) || 1;
      dbg.style.transform = "scale(" + k + ")";
      dbg.textContent = "inner=" + window.innerWidth + " client=" + document.documentElement.clientWidth +
        " screen=" + (window.screen && window.screen.width) + "\nvv=" + Math.round(vv.width || 0) + " scale=" + (vv.scale || "-") +
        " k=" + k.toFixed(2) + " movil=" + host.classList.contains("movil") + "\nburbuja=" + Math.round(r.width) + "px css";
    };
    setInterval(pintar, 500);
  }

  const style = document.createElement("style");
  style.textContent = `
    :host, * { box-sizing: border-box; }
    .burbuja {
      /* Imagen circular de Sofi ("Chatea con Sofi, tu asistente virtual"): el
         propio botón es un círculo del mismo tamaño que la imagen, con una
         sombra suave para despegarlo de la página, separado 20px de los bordes
         de la ventana. En celular se reduce un poco (ver @media al final). */
      position: fixed; bottom: 20px; right: 20px; width: 190px; height: 190px;
      border-radius: 50%; background: transparent; color: white; border: none;
      padding: 0; cursor: pointer; box-shadow: 0 8px 24px rgba(10,30,50,.28);
      display: flex; align-items: center; justify-content: center;
      z-index: 999999; transition: transform .15s ease, box-shadow .15s ease; overflow: visible;
    }
    .burbuja img { width: 100%; height: 100%; display: block; border-radius: 50%; object-fit: cover; }
    /* ---- Teaser de Sofi: mensaje con accesos rápidos sobre la burbuja (no toca la burbuja) ---- */
    .sofi-teaser {
      position: fixed; top: 0; left: 0; z-index: 999998; /* sobre la página, debajo de la ventana del chat */
      width: min(320px, calc(100vw / var(--k, 1) - 32px));
      background: #fff; color: #1A2B3C; border-radius: 18px; padding: 14px 14px 14px 16px;
      box-shadow: 0 12px 32px rgba(11, 42, 138, .18), 0 2px 8px rgba(11, 42, 138, .10);
      font-family: var(--sofi-fuente, inherit); font-size: 14px; line-height: 1.4; text-align: left;
      transform-origin: top left; transform: translateY(8px) scale(var(--k, 1)); opacity: 0;
      transition: opacity .22s ease-out, transform .22s ease-out; cursor: pointer; visibility: hidden;
    }
    .sofi-teaser.visible { opacity: 1; transform: translateY(0) scale(var(--k, 1)); visibility: visible; }
    .sofi-teaser.midiendo { visibility: hidden; transition: none; }
    .sofi-teaser::after {
      content: ""; position: absolute; bottom: -7px; left: var(--cola-x, 260px); width: 14px; height: 14px;
      background: #fff; transform: rotate(45deg); border-radius: 0 0 3px 0;
      box-shadow: 4px 4px 8px rgba(11, 42, 138, .08);
    }
    .sofi-teaser .st-cab { display: flex; align-items: center; gap: 10px; padding-right: 30px; }
    .sofi-teaser .st-cab img { width: 36px; height: 36px; border-radius: 50%; object-fit: cover; flex-shrink: 0; background: #E9EEF8; }
    .sofi-teaser .st-nombre { font-weight: 700; font-size: 15px; color: #0B2A8A; line-height: 1.2; }
    .sofi-teaser .st-sub { font-size: 12.5px; color: #4A5868; display: flex; align-items: center; gap: 5px; line-height: 1.3; }
    .sofi-teaser .st-punto { width: 8px; height: 8px; border-radius: 50%; background: #1F9D55; flex-shrink: 0; }
    .sofi-teaser .st-msg { margin: 10px 0 12px; font-size: 14.5px; color: #1A2B3C; }
    .sofi-teaser .st-chips { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
    .sofi-teaser .st-chip {
      min-height: 44px; padding: 8px 10px; border: 1.5px solid #0B2A8A; border-radius: 12px; background: #fff;
      color: #0B2A8A; font: inherit; font-size: 13.5px; font-weight: 600; line-height: 1.2; cursor: pointer;
      display: flex; align-items: center; justify-content: center; text-align: center;
      transition: background-color .15s ease, color .15s ease;
    }
    @media (hover: hover) { .sofi-teaser .st-chip:hover { background: #0B2A8A; color: #fff; } }
    .sofi-teaser .st-chip:active { background: #0B2A8A; color: #fff; }
    .sofi-teaser .st-chip:focus-visible, .sofi-teaser .st-cerrar:focus-visible {
      outline: 3px solid rgba(11, 42, 138, .45); outline-offset: 2px;
    }
    .sofi-teaser .st-cerrar {
      position: absolute; top: 8px; right: 8px; width: 36px; height: 36px; border: none; border-radius: 50%;
      background: transparent; color: #4A5868; font-size: 20px; line-height: 1; cursor: pointer; font-family: inherit;
      display: flex; align-items: center; justify-content: center;
    }
    .sofi-teaser .st-cerrar:hover { background: #EEF2F8; color: #1A2B3C; }
    /* Pie del teaser: invitación a instalar el app (QR en computadora, botón en celular). */
    .sofi-teaser .st-app { margin-top: 12px; padding-top: 10px; border-top: 1px solid #E3E8F2; display: flex; gap: 10px;
      align-items: center; font-size: 12.5px; line-height: 1.35; color: #4A5868; cursor: default; }
    .sofi-teaser .st-app[hidden] { display: none; }
    .sofi-teaser .st-app img { width: 72px; height: 72px; flex-shrink: 0; display: block; }
    .sofi-teaser .st-app b { display: block; color: #0B2A8A; font-size: 13px; margin-bottom: 2px; }
    .sofi-teaser .st-app-pc {
      margin-top: 7px; padding: 5px 10px; border: 1.5px solid #0B2A8A; border-radius: 999px; background: #fff; color: #0B2A8A;
      font: inherit; font-size: 12.5px; font-weight: 700; cursor: pointer; display: inline-flex; align-items: center; gap: 4px;
    }
    .sofi-teaser .st-app-pc:hover { background: #F3F6FD; }
    .sofi-teaser .st-app-pc:focus-visible { outline: 3px solid rgba(11, 42, 138, .4); outline-offset: 2px; }
    .sofi-teaser .st-app-btn {
      width: 100%; min-height: 40px; padding: 6px 10px; border: none; border-radius: 12px; background: #E7F5EE; color: #17663F;
      font: inherit; font-size: 13.5px; font-weight: 700; cursor: pointer; display: flex; align-items: center; justify-content: center;
    }
    .sofi-teaser .st-app-btn:active { background: #CFEBDD; }
    .sofi-teaser .st-app-btn:focus-visible { outline: 3px solid rgba(23, 102, 63, .45); outline-offset: 2px; }
    @media (max-width: 599px) { .sofi-teaser .st-chips { grid-template-columns: 1fr; } }
    :host(.movil) .sofi-teaser .st-chips { grid-template-columns: 1fr; }
    /* Celular: versión compacta (~20 % menos alto) para no tapar tanto la página. Misma información y botones. */
    :host(.movil) .sofi-teaser { padding: 10px 10px 10px 13px; border-radius: 16px; }
    :host(.movil) .sofi-teaser .st-cab { gap: 8px; }
    :host(.movil) .sofi-teaser .st-cab img { width: 30px; height: 30px; }
    :host(.movil) .sofi-teaser .st-nombre { font-size: 14px; }
    :host(.movil) .sofi-teaser .st-sub { font-size: 11.5px; }
    :host(.movil) .sofi-teaser .st-msg { margin: 7px 0 8px; font-size: 13.5px; }
    :host(.movil) .sofi-teaser .st-chips { gap: 5px; }
    :host(.movil) .sofi-teaser .st-chip { min-height: 36px; padding: 6px 10px; font-size: 13px; border-radius: 10px; }
    :host(.movil) .sofi-teaser .st-cerrar { top: 4px; right: 4px; width: 32px; height: 32px; font-size: 18px; }
    :host(.movil) .sofi-teaser .st-app { margin-top: 5px; padding-top: 0; border-top: none; }
    :host(.movil) .sofi-teaser .st-app-btn { min-height: 36px; border-radius: 10px; font-size: 13px; }
    @media (prefers-reduced-motion: reduce) {
      .sofi-teaser, .sofi-teaser.visible { transition: none; transform: scale(var(--k, 1)); }
    }
    .burbuja.oculta { display: none; }
    .burbuja:hover { transform: scale(1.05); box-shadow: 0 12px 30px rgba(10,30,50,.34); }
    .burbuja .badge {
      position: absolute; top: 6px; right: 6px; background: #E0483E;
      color: white; border-radius: 999px; font-size: 13px; font-weight: 700;
      line-height: 1; min-width: 24px; height: 24px; box-sizing: border-box;
      display: flex; align-items: center; justify-content: center;
      padding: 0 6px; border: 2px solid white; white-space: nowrap;
      box-shadow: 0 1px 3px rgba(0,0,0,.25);
    }
    .panel {
      /* La burbuja se oculta (.burbuja.oculta) apenas el panel abre, así
         que no hace falta dejarle un hueco debajo -- el panel se abre
         directo sobre/encima de donde estaba la imagen, igual que antes de
         agrandarla a 170px, en vez de flotar más arriba con un espacio
         vacío entre los dos. */
      position: fixed; bottom: 20px; right: 24px; width: 380px; max-width: calc(100vw - 32px);
      height: 560px; max-height: calc(100vh - 140px); background: white;
      border-radius: 16px; box-shadow: 0 12px 40px rgba(10,30,50,.22);
      display: none; flex-direction: column; overflow: hidden; z-index: 999999;
      font-family: -apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
      color: ${TOKENS.texto};
    }
    .panel.abierto { display: flex; }
    /* Selector de lugar en el mapa (SERVICIO PROGRAMADO): una página aparte dentro de un iframe, que cubre el panel. */
    .mapa-overlay { position: absolute; inset: 0; z-index: 50; background: #fff; display: flex; flex-direction: column; }
    .mapa-overlay iframe { flex: 1; width: 100%; border: 0; }
    /* Aviso flotante de "mensaje nuevo": aparece cuando llega un mensaje del
       bot/asesor/supervisor mientras la persona está revisando mensajes
       viejos más arriba (no pegada al final) — así se entera sin que la
       bajemos de un jalón y le hagamos perder el lugar en el que estaba
       leyendo. */
    /* Botón "ir al final" como en WhatsApp: aparece siempre que no se está viendo lo último, con la cantidad de
       mensajes nuevos que llegaron mientras tanto. */
    .nuevo-mensaje {
      display: none; position: absolute; right: 14px; bottom: 78px; width: 42px; height: 42px; padding: 0;
      background: white; color: ${TOKENS.azul}; border: 1px solid ${TOKENS.borde}; border-radius: 50%;
      font-family: inherit; cursor: pointer; align-items: center; justify-content: center;
      box-shadow: 0 3px 12px rgba(10,30,50,.22); opacity: 0; transform: translateY(6px);
      transition: opacity .15s ease, transform .15s ease; z-index: 5;
    }
    .nuevo-mensaje svg { width: 22px; height: 22px; }
    .nuevo-mensaje.visible { display: flex; opacity: 1; transform: translateY(0); }
    .nuevo-mensaje .nm-cuenta {
      position: absolute; top: -6px; right: -4px; min-width: 20px; height: 20px; padding: 0 5px; box-sizing: border-box;
      background: ${TOKENS.azul}; color: white; border-radius: 999px; font-size: 11px; font-weight: 700;
      display: none; align-items: center; justify-content: center;
    }
    .nuevo-mensaje .nm-cuenta.con { display: flex; }
    .cabecera {
      background: linear-gradient(135deg, ${TOKENS.azul}, ${TOKENS.azulOscuro});
      color: white; padding: 16px; display: flex; align-items: center; gap: 10px;
      flex-shrink: 0;
    }
    .cabecera img { height: 26px; }
    .cabecera .info { flex: 1; min-width: 0; }
    .cabecera .titulo { font-weight: 600; font-size: 15px; }
    .cabecera .estado { font-size: 12px; opacity: .85; display: flex; align-items: center; gap: 5px; }
    .cabecera .dot { width: 7px; height: 7px; border-radius: 50%; background: ${TOKENS.verde}; }
    .cabecera .cerrar {
      background: none; border: none; color: white; font-size: 20px; cursor: pointer;
      opacity: .85; padding: 4px;
    }
    .cabecera .cerrar:hover { opacity: 1; }
    .cabecera .info-guardada {
      display: none; align-items: center; justify-content: center; flex-shrink: 0;
      width: 24px; height: 24px; padding: 0; border-radius: 50%; cursor: pointer;
      background: none; border: 1.5px solid rgba(255,255,255,.75); color: white;
      font-size: 14px; font-weight: 700; font-family: inherit; line-height: 1; opacity: .9;
    }
    .cabecera .info-guardada.visible { display: inline-flex; }
    .cabecera .info-guardada:hover, .cabecera .info-guardada.activo { opacity: 1; background: rgba(255,255,255,.2); }
    .cabecera .tam-fuente {
      display: none; align-items: center; justify-content: center; flex-shrink: 0;
      height: 24px; padding: 0 8px; border-radius: 999px; cursor: pointer;
      background: none; border: 1.5px solid rgba(255,255,255,.75); color: white;
      font-size: 12px; font-weight: 700; font-family: inherit; line-height: 1; opacity: .9; letter-spacing: .2px;
    }
    :host(.movil) .cabecera .tam-fuente { display: inline-flex; }
    .cabecera .tam-fuente:hover, .cabecera .tam-fuente.activo { opacity: 1; background: rgba(255,255,255,.2); }
    /* Maximizar: solo en laptop/tablet (en celular el panel ya es pantalla completa). */
    .cabecera .maximizar {
      display: none; align-items: center; justify-content: center; flex-shrink: 0;
      width: 28px; height: 28px; padding: 0; border: none; border-radius: 6px; cursor: pointer;
      background: none; color: white; opacity: .85;
    }
    .cabecera .maximizar svg { width: 16px; height: 16px; display: block; }
    .cabecera .maximizar .ico-restaurar { display: none; }
    :host(:not(.movil)) .cabecera .maximizar { display: inline-flex; }
    .cabecera .maximizar:hover { opacity: 1; background: rgba(255,255,255,.2); }
    :host(:not(.movil)) .panel.maximizado {
      width: min(960px, calc(100vw - 48px)); max-width: none;
      height: calc(100vh - 48px); max-height: none;
      bottom: 24px; right: 24px;
    }
    :host(:not(.movil)) .panel.maximizado .maximizar .ico-maximizar { display: none; }
    :host(:not(.movil)) .panel.maximizado .maximizar .ico-restaurar { display: block; }
    :host(:not(.movil)) .panel.maximizado .msg { max-width: 70%; }
    /* Lupa: buscar una palabra en las conversaciones del cliente (reemplaza al chat mientras está abierta). */
    .cabecera .buscar {
      display: inline-flex; align-items: center; justify-content: center; flex-shrink: 0;
      width: 28px; height: 28px; padding: 0; border: none; border-radius: 6px; cursor: pointer;
      background: none; color: white; opacity: .85;
    }
    .cabecera .buscar svg { width: 17px; height: 17px; display: block; }
    .cabecera .buscar:hover, .cabecera .buscar[aria-expanded="true"] { opacity: 1; background: rgba(255,255,255,.2); }
    /* Archivos (📎): fotos, documentos y notas de voz que se intercambiaron, como en WhatsApp. Usa el mismo panel
       que la lupa; la barra de búsqueda se oculta y se ven las pestañas. */
    .bq-archivos-cab { display: none; align-items: center; gap: 8px; padding: 10px 12px; background: white; border-bottom: 1px solid ${TOKENS.borde}; }
    .panel.viendo-archivos .bq-barra { display: none; }
    .panel.viendo-archivos .bq-archivos-cab { display: flex; }
    .bq-archivos-cab b { flex: 1; font-size: 15px; color: ${TOKENS.texto}; }
    .ar-tabs { display: none; gap: 6px; padding: 8px 12px 0; }
    .panel.viendo-archivos .ar-tabs { display: flex; }
    .ar-tab { flex: 1; border: 1px solid ${TOKENS.borde}; background: white; color: ${TOKENS.texto}; font: inherit; font-size: 13px; font-weight: 600; border-radius: 999px; padding: 7px 8px; cursor: pointer; }
    .ar-tab[aria-selected="true"] { background: ${TOKENS.azul}; border-color: ${TOKENS.azul}; color: white; }
    .ar-grupo { font-size: 11.5px; font-weight: 700; color: ${TOKENS.textoSuave}; text-transform: uppercase; letter-spacing: .03em; margin: 10px 2px 6px; }
    .ar-fotos { display: grid; grid-template-columns: repeat(3, 1fr); gap: 4px; }
    .ar-foto { position: relative; aspect-ratio: 1; border: none; padding: 0; border-radius: 8px; overflow: hidden; cursor: pointer; background: #E6ECF3; }
    .ar-foto img { width: 100%; height: 100%; object-fit: cover; display: block; }
    .ar-foto .ar-quien { position: absolute; left: 4px; bottom: 4px; font-size: 10px; color: white; background: rgba(10,30,50,.62); border-radius: 6px; padding: 1px 5px; }
    .ar-doc { display: flex; align-items: center; gap: 10px; background: white; border: 1px solid ${TOKENS.borde}; border-radius: 12px; padding: 9px 11px; margin-bottom: 7px; }
    .ar-doc .ar-ico { width: 38px; height: 38px; border-radius: 9px; display: grid; place-items: center; font-size: 11px; font-weight: 800; color: white; flex-shrink: 0; background: #5B6B7C; }
    .ar-doc .ar-ico.pdf { background: #D9453B; } .ar-doc .ar-ico.xls { background: #1E7A47; } .ar-doc .ar-ico.doc { background: #2B5FB8; } .ar-doc .ar-ico.voz { background: ${TOKENS.azul}; font-size: 17px; }
    .ar-doc .ar-txt { flex: 1; min-width: 0; }
    .ar-doc .ar-nom { font-size: 13.5px; font-weight: 600; color: ${TOKENS.texto}; overflow-wrap: anywhere; }
    .ar-doc .ar-meta { font-size: 11.5px; color: ${TOKENS.textoSuave}; margin-top: 2px; }
    .ar-doc a, .ar-doc button { font: inherit; font-size: 12.5px; font-weight: 700; color: ${TOKENS.azul}; background: none; border: none; cursor: pointer; text-decoration: none; padding: 4px 2px; }
    .ar-doc audio { width: 100%; height: 34px; margin-top: 4px; }
    .busqueda { display: none; flex: 1; min-height: 0; flex-direction: column; background: ${TOKENS.fondo}; }
    .panel.buscando .busqueda { display: flex; }
    .panel.buscando .cuerpo, .panel.buscando .pie, .panel.buscando .responder-banner,
    .panel.buscando .nuevo-mensaje, .panel.buscando .guardada { display: none !important; }
    .bq-barra { display: flex; align-items: center; gap: 8px; padding: 10px 12px; background: white; border-bottom: 1px solid ${TOKENS.borde}; }
    .bq-lupa { width: 18px; height: 18px; color: ${TOKENS.textoSuave}; flex-shrink: 0; }
    .bq-input { flex: 1; min-width: 0; border: none; outline: none; font: inherit; font-size: 15px; color: ${TOKENS.texto}; background: none; padding: 6px 0; }
    .bq-input::-webkit-search-cancel-button { display: none; }
    .bq-cerrar { border: none; background: #EEF2F8; color: ${TOKENS.texto}; width: 30px; height: 30px; border-radius: 50%; font-size: 15px; cursor: pointer; flex-shrink: 0; }
    .bq-estado { font-size: 12.5px; color: ${TOKENS.textoSuave}; padding: 8px 14px 4px; }
    .bq-lista { flex: 1; overflow-y: auto; padding: 4px 10px 12px; }
    .bq-item { display: block; width: 100%; text-align: left; background: white; border: 1px solid ${TOKENS.borde}; border-radius: 12px; padding: 9px 11px; margin-bottom: 7px; cursor: pointer; font: inherit; color: ${TOKENS.texto}; }
    .bq-item:hover, .bq-item:focus-visible { border-color: ${TOKENS.azul}; outline: none; }
    .bq-meta { font-size: 11.5px; color: ${TOKENS.textoSuave}; margin-bottom: 3px; }
    .bq-frag { font-size: 13.5px; line-height: 1.4; word-break: break-word; }
    .bq-frag mark, .bq-msg mark { background: #FFE58A; color: inherit; border-radius: 3px; padding: 0 1px; }
    .bq-contexto { flex: 1; overflow-y: auto; padding: 0 12px 14px; }
    .bq-contexto[hidden] { display: none; }
    .bq-ctx-cab { position: sticky; top: 0; background: ${TOKENS.fondo}; padding: 8px 0; display: flex; align-items: center; gap: 8px; font-size: 12.5px; color: ${TOKENS.textoSuave}; z-index: 1; }
    .bq-volver { border: none; background: none; color: ${TOKENS.azul}; font: inherit; font-weight: 700; font-size: 13px; cursor: pointer; padding: 4px 0; }
    .bq-msg { max-width: 82%; padding: 8px 11px; border-radius: 14px; margin: 5px 0; font-size: 13.5px; line-height: 1.4; background: white; border: 1px solid ${TOKENS.borde}; word-break: break-word; }
    .bq-msg.usuario { margin-left: auto; background: ${TOKENS.azul}; color: white; border-color: transparent; }
    .bq-msg.usuario mark { color: #1A2B3C; }
    .bq-msg.objetivo { box-shadow: 0 0 0 3px rgba(255, 196, 0, .7); }
    .bq-msg .bq-hora { display: block; font-size: 10.5px; opacity: .7; margin-top: 3px; }
    .tam-panel {
      display: none; position: absolute; top: 62px; right: 12px; z-index: 25; background: white;
      border-radius: 14px; padding: 10px 12px 12px; box-shadow: 0 10px 28px rgba(10,30,50,.22);
      border: 1px solid ${TOKENS.borde}; flex-direction: column; gap: 8px; align-items: center;
    }
    .tam-panel.visible { display: flex; }
    .tam-panel::before {
      content: ""; position: absolute; top: -6px; right: 26px; width: 10px; height: 10px; background: white;
      border-left: 1px solid ${TOKENS.borde}; border-top: 1px solid ${TOKENS.borde}; transform: rotate(45deg);
    }
    .tam-titulo { font-size: 11px; letter-spacing: .4px; text-transform: uppercase; color: ${TOKENS.textoSuave}; font-weight: 600; }
    .tam-opciones { display: flex; gap: 6px; align-items: center; background: ${TOKENS.burbujaBot}; padding: 4px; border-radius: 999px; }
    .tam-op {
      width: 38px; height: 34px; border: 0; border-radius: 999px; background: transparent; cursor: pointer;
      color: ${TOKENS.textoSuave}; font-family: inherit; font-weight: 600; display: inline-flex; align-items: center; justify-content: center;
      transition: background .15s, color .15s, box-shadow .15s;
    }
    .tam-op.n0 { font-size: 14px; } .tam-op.n1 { font-size: 16px; } .tam-op.n2 { font-size: 18px; }
    .tam-op.activo { background: white; color: ${TOKENS.azul}; box-shadow: 0 1px 4px rgba(10,30,50,.18); }
    .sep-hist, .sep-actual, .sep-fin { display: flex; align-items: center; gap: 10px; margin: 16px 0 10px; color: ${TOKENS.textoSuave}; font-size: 11.5px; letter-spacing: .2px; }
    .sep-hist::before, .sep-hist::after, .sep-actual::before, .sep-actual::after { content: ""; flex: 1; height: 1px; background: ${TOKENS.borde}; }
    .sep-hist span, .sep-actual span { text-align: center; line-height: 1.3; }
    .sep-actual { color: ${TOKENS.azul}; font-weight: 600; }
    .sep-actual::before, .sep-actual::after { background: ${TOKENS.azul}; opacity: .35; }
    .sep-fin { justify-content: center; font-style: italic; opacity: .85; margin-top: 4px; }
    /* Guía para adjuntar archivos (SCTR y botón "📎 Guía" del asesor) */
    .ayuda-arch { background: white; border: 1px solid ${TOKENS.borde}; border-radius: 14px; padding: 12px; margin: 6px 0 10px;
      box-shadow: 0 1px 3px rgba(10,30,50,.06); max-width: 340px; }
    .ayuda-arch .aa-tit { font-weight: 700; color: ${TOKENS.azul}; font-size: calc(14px + var(--fs, 0px)); margin: 2px 2px 10px; }
    .ayuda-arch .aa-op { display: flex; gap: 10px; align-items: flex-start; width: 100%; text-align: left; background: ${TOKENS.fondo};
      border: 1px solid ${TOKENS.borde}; border-radius: 10px; padding: 9px 10px; margin-bottom: 7px; cursor: pointer;
      font-family: inherit; color: ${TOKENS.texto}; }
    .ayuda-arch .aa-op:hover { border-color: ${TOKENS.azul}; }
    .ayuda-arch .aa-op:disabled { opacity: .6; cursor: default; }
    .ayuda-arch .aa-ic { font-size: 20px; line-height: 1.1; flex-shrink: 0; }
    .ayuda-arch .aa-op b { display: block; font-size: calc(13.5px + var(--fs, 0px)); }
    .ayuda-arch .aa-op small { display: block; font-size: calc(12px + var(--fs, 0px)); color: ${TOKENS.textoSuave}; margin-top: 1px; line-height: 1.35; }
    .ayuda-arch .aa-det { background: #F3F7FB; border-radius: 10px; padding: 9px 11px; margin: -3px 0 8px; font-size: calc(12.5px + var(--fs, 0px)); line-height: 1.45; }
    .ayuda-arch .aa-det ol { margin: 0; padding-left: 18px; }
    .ayuda-arch .aa-enlace { width: 100%; box-sizing: border-box; font-size: 12px; padding: 7px 8px; border: 1px solid ${TOKENS.borde};
      border-radius: 8px; background: white; color: ${TOKENS.texto}; margin: 6px 0; font-family: inherit; }
    .ayuda-arch .aa-bts { display: flex; gap: 6px; flex-wrap: wrap; }
    .ayuda-arch .aa-bts button, .ayuda-arch .aa-bts a { flex: 1; min-width: 120px; text-align: center; border-radius: 8px; padding: 8px;
      font-size: calc(12.5px + var(--fs, 0px)); font-weight: 600; cursor: pointer; font-family: inherit; text-decoration: none; border: 0; }
    .ayuda-arch .aa-copiar { background: white; color: ${TOKENS.azul}; border: 1px solid ${TOKENS.azul} !important; }
    .ayuda-arch .aa-wa { background: #25D366; color: white; }
    .ayuda-arch .aa-nota { font-size: calc(11.5px + var(--fs, 0px)); color: ${TOKENS.textoSuave}; margin: 4px 2px 0; }
    /* Fechas como en WhatsApp: separador por día ("Hoy", "Ayer", "Lunes", "12 de octubre") y la fecha
       flotante arriba mientras se hace scroll */
    .sep-dia { display: flex; justify-content: center; margin: 12px 0 8px; pointer-events: none; }
    .sep-dia span, .fecha-flotante {
      background: #E8EEF5; color: #3E5065; font-size: calc(11.5px + var(--fs, 0px)); font-weight: 600;
      padding: 4px 12px; border-radius: 8px; box-shadow: 0 1px 1px rgba(10,30,50,.08); letter-spacing: .2px;
    }
    .fecha-flotante {
      position: absolute; left: 50%; transform: translate(-50%, -6px); z-index: 4; opacity: 0;
      transition: opacity .2s, transform .2s; pointer-events: none; white-space: nowrap;
    }
    .fecha-flotante.visible { opacity: 1; transform: translate(-50%, 0); }
    .cargando-previo { text-align: center; color: ${TOKENS.textoSuave}; font-size: 12px; padding: 6px 0 10px; }
    .msg.previo .archivo-no-disponible { display: block; font-style: italic; color: ${TOKENS.textoSuave}; opacity: .9; }
    .cuerpo { flex: 1; overflow-y: auto; padding: 16px; background: ${TOKENS.fondo}; scroll-behavior: smooth; }
    .cuerpo.arrastrando { outline: 2px dashed ${TOKENS.azul}; outline-offset: -6px; }
    .msg {
      position: relative; max-width: 82%; margin: 6px 0; padding: 10px 13px; border-radius: 14px;
      font-size: calc(14px + var(--fs, 0px)); line-height: 1.45; white-space: pre-wrap; word-wrap: break-word;
    }
    .msg.bot { background: ${TOKENS.burbujaBot}; color: ${TOKENS.texto}; margin-right: auto; border-bottom-left-radius: 4px; }
    .msg.escribiendo { display: flex; align-items: center; gap: 5px; width: fit-content; padding: 13px 15px; }
    .msg.escribiendo .punto { width: 7px; height: 7px; border-radius: 50%; background: #8A9BB0; animation: sofi-punto 1.2s infinite ease-in-out; }
    .msg.escribiendo .punto:nth-child(2) { animation-delay: .18s; }
    .msg.escribiendo .punto:nth-child(3) { animation-delay: .36s; }
    @keyframes sofi-punto { 0%, 60%, 100% { transform: translateY(0); opacity: .45; } 30% { transform: translateY(-4px); opacity: 1; } }
    @media (prefers-reduced-motion: reduce) { .msg.escribiendo .punto { animation: none; opacity: .7; } }
    .msg.usuario { background: ${TOKENS.burbujaUsuario}; color: ${TOKENS.texto}; margin-left: auto; border-bottom-right-radius: 4px; text-align: right; }
    .msg.sistema { background: transparent; color: ${TOKENS.textoSuave}; font-size: 12px; text-align: center; margin: 10px auto; max-width: 100%; }
    /* Espera en cola: posición, tiempo estimado y "Avísame cuando me toque". Se actualiza en su lugar. */
    .espera-cola { background: #EEF4FB; border: 1px solid #D3E2F3; border-radius: 14px; padding: 11px 13px; margin: 8px 4px 10px; color: ${TOKENS.texto}; font-size: 13.5px; line-height: 1.4; }
    .espera-cola .ec-pos { font-weight: 700; }
    .espera-cola .ec-tiempo { color: ${TOKENS.texto}; margin-top: 2px; }
    .espera-cola .ec-oferta { margin-top: 9px; padding-top: 9px; border-top: 1px dashed #C7D8EC; font-size: 12.8px; color: ${TOKENS.textoSuave}; }
    .espera-cola .ec-btn { display: block; width: 100%; margin-top: 8px; border: none; border-radius: 999px; background: ${TOKENS.azul}; color: white; font: inherit; font-weight: 700; font-size: 14px; padding: 10px 12px; cursor: pointer; }
    .espera-cola .ec-btn:disabled { opacity: .6; cursor: default; }
    .espera-cola .ec-ok { margin-top: 9px; padding-top: 9px; border-top: 1px dashed #C7D8EC; font-size: 13px; }
    /* Invitación a actualizar celular y correo en la página oficial de Sanitas (espera, cierre, celular validado). */
    .act-datos { background: #F2FAF6; border: 1px solid #CDEBDD; border-radius: 14px; padding: 11px 13px; margin: 8px 4px 10px; color: ${TOKENS.texto}; font-size: 13.2px; line-height: 1.4; }
    .act-datos .ad-tit { font-weight: 700; }
    .act-datos .ad-txt { color: ${TOKENS.textoSuave}; margin-top: 2px; }
    .act-datos .ad-acc { display: flex; align-items: center; gap: 12px; margin-top: 9px; flex-wrap: wrap; }
    .act-datos .ad-btn { display: inline-flex; align-items: center; gap: 6px; background: #1E8A5A; color: white; text-decoration: none; font-weight: 700; font-size: 13.5px; border-radius: 999px; padding: 8px 14px; }
    .act-datos .ad-btn:hover { background: #177049; }
    .act-datos .ad-no { font: inherit; font-size: 12.5px; color: ${TOKENS.textoSuave}; background: none; border: none; cursor: pointer; text-decoration: underline; padding: 4px 0; }
    .act-datos .ad-oficial { font-size: 11.5px; color: ${TOKENS.textoSuave}; margin-top: 6px; }
    .act-datos.ad-gracias { background: transparent; border: none; padding: 2px 4px; text-align: center; font-size: 12px; color: ${TOKENS.textoSuave}; }
    .espera-cola .ec-cancelar { font: inherit; font-size: 12.5px; color: ${TOKENS.azul}; background: none; border: none; padding: 4px 0 0; cursor: pointer; text-decoration: underline; }
    .msg .hora { display: block; font-size: 10.5px; margin-top: 3px; font-weight: 400; }
    .msg .editado-tag { font-size: 10.5px; opacity: .65; font-style: italic; margin-left: 4px; }
    .msg.eliminado { font-style: italic; opacity: .65; }
    .msg-acciones {
      position: absolute; top: -10px; background: white; border: 1px solid #B8C4D0;
      border-radius: 999px; width: 22px; height: 22px; font-size: 13px; line-height: 1;
      cursor: pointer; opacity: .6; display: flex; align-items: center; justify-content: center;
      color: ${TOKENS.textoSuave}; box-shadow: 0 1px 3px rgba(10,20,30,.18);
    }
    .msg.usuario .msg-acciones { left: -8px; }
    .msg.bot .msg-acciones, .msg.asesor .msg-acciones { right: -8px; }
    .msg-acciones:hover, .msg-acciones.abierto { opacity: 1; }
    .msg-menu {
      display: none; position: absolute; top: 14px; z-index: 20; background: white;
      border-radius: 10px; box-shadow: 0 4px 16px rgba(10,30,50,.2); padding: 4px; min-width: 140px;
    }
    .msg.usuario .msg-menu { left: -8px; }
    .msg.bot .msg-menu, .msg.asesor .msg-menu { right: -8px; }
    .msg-menu.abierto { display: block; }
    .msg-menu button {
      display: block; width: 100%; text-align: left; background: none; border: none;
      padding: 8px 10px; font-size: 13px; font-family: inherit; color: ${TOKENS.texto};
      cursor: pointer; border-radius: 6px; white-space: nowrap;
    }
    .msg-menu button:hover { background: ${TOKENS.fondo}; }
    .msg-reacciones-barra { display: flex; gap: 2px; padding: 2px 2px 6px; border-bottom: 1px solid ${TOKENS.borde}; margin-bottom: 4px; }
    .msg-menu .msg-reacciones-barra button { display: inline-block; width: auto; padding: 3px 5px; font-size: 19px; border-radius: 8px; }
    .reacciones { display: flex; flex-wrap: wrap; gap: 4px; margin-top: 5px; }
    .msg.usuario .reacciones { justify-content: flex-end; }
    .reaccion-chip {
      background: white; color: ${TOKENS.texto}; border: 1px solid ${TOKENS.borde}; border-radius: 999px;
      padding: 0 7px; font-size: 12.5px; line-height: 20px; box-shadow: 0 1px 2px rgba(10,20,30,.1);
    }
    .msg-cita {
      display: block; border-left: 3px solid rgba(0,0,0,.2); background: rgba(0,0,0,.05);
      border-radius: 6px; padding: 5px 8px; margin-bottom: 6px; font-size: 12.5px;
      opacity: .85; text-align: left; white-space: normal;
    }
    .responder-banner {
      display: none; align-items: center; gap: 8px; background: ${TOKENS.fondo};
      border-top: 1px solid ${TOKENS.borde}; padding: 8px 14px; font-size: 12.5px;
    }
    .responder-banner.abierto { display: flex; }
    .responder-banner .texto-cita { flex: 1; border-left: 3px solid ${TOKENS.azul}; padding-left: 8px; opacity: .85; }
    .responder-banner button { background: none; border: none; font-size: 15px; cursor: pointer; color: ${TOKENS.textoSuave}; }
    .msg .msg-imagen { display: block; width: 100%; max-width: 260px; border-radius: 10px; margin-bottom: 6px; cursor: pointer; }
    .msg.subiendo .msg-imagen { opacity: .55; }
    .msg .msg-imagen.sin-previa { min-height: 140px; background: rgba(0,0,0,.08); }
    .msg .estado-subida { font-size: 12px; opacity: .8; }
    .msg .msg-archivo-link { display: inline-flex; align-items: center; gap: 6px; background: rgba(0,0,0,.06); border-radius: 8px; padding: 8px 12px; margin-bottom: 6px; text-decoration: none; color: inherit; font-weight: 600; font-size: 13.5px; }
    .msg.bot .msg-archivo-link { background: #EAF1F9; color: var(--azul, #1a73e8); }
    .lightbox-overlay {
      position: fixed; inset: 0; background: rgba(10,20,30,.85); z-index: 1000000;
      display: none; align-items: center; justify-content: center; padding: 24px;
    }
    .lightbox-overlay.abierto { display: flex; }
    .lightbox-overlay img { max-width: 100%; max-height: 100%; border-radius: 8px; box-shadow: 0 8px 32px rgba(0,0,0,.4); transform-origin: center center; user-select: none; -webkit-user-select: none; -webkit-user-drag: none; touch-action: none; cursor: zoom-in; }
    .lightbox-overlay img.zoom { cursor: grab; }
    .lightbox-overlay img.arrastrando { cursor: grabbing; }
    .lightbox-overlay .lb-barra { position: absolute; bottom: 18px; left: 50%; transform: translateX(-50%); display: flex; align-items: center; gap: 4px; background: rgba(20,30,45,.88); border-radius: 999px; padding: 6px 10px; box-shadow: 0 4px 16px rgba(0,0,0,.4); }
    .lightbox-overlay .lb-barra button { background: none; border: none; color: white; font-size: 20px; line-height: 1; min-width: 38px; height: 38px; border-radius: 999px; cursor: pointer; font-family: inherit; padding: 0; }
    .lightbox-overlay .lb-barra button:hover { background: rgba(255,255,255,.18); }
    .lightbox-overlay .lb-barra .lb-pct { color: white; font-size: 13px; min-width: 48px; text-align: center; }
    .lightbox-cerrar {
      position: absolute; top: 16px; right: 20px; color: white; font-size: 30px; line-height: 1;
      cursor: pointer; background: none; border: none; opacity: .85;
    }
    .lightbox-cerrar:hover { opacity: 1; }
    .msg.bot .hora { color: rgba(26,43,60,.4); }
    .msg.usuario .hora { color: rgba(26,43,60,.55); }
    .msg.usuario .check.leido { color: ${TOKENS.checkLeido}; }
    .opciones { display: flex; flex-wrap: wrap; gap: 6px; margin: 6px 0 10px; }
    .opciones button {
      background: white; color: ${TOKENS.azul}; border: 1.5px solid ${TOKENS.azul};
      border-radius: 999px; padding: 7px 14px; font-size: calc(13px + var(--fs, 0px)); cursor: pointer;
      transition: background .12s;
    }
    .opciones button:hover { background: ${TOKENS.burbujaBot}; }
    .otp-ayuda { flex-basis: 100%; font-size: calc(12.5px + var(--fs, 0px)); color: ${TOKENS.textoSuave}; line-height: 1.45; margin: 0 2px 2px; }
    .otp-ayuda b { color: ${TOKENS.texto}; }
    .otp-ayuda.pedida { background: #EEF4FB; border: 1px solid #D3E2F3; border-radius: 12px; padding: 8px 10px; color: ${TOKENS.texto}; }
    .opciones button.otp-wa { background: #25D366; border-color: #25D366; color: white; font-weight: 700; }
    .opciones button.otp-wa:hover { background: #1EBE5B; }
    .opciones button.otp-sin-codigo { flex-basis: 100%; background: #E8730C; border-color: #E8730C; color: white; font-weight: 700; padding: 9px 14px; }
    .opciones button.otp-sin-codigo:hover { background: #C9620A; }
    .opciones button.otp-sin-codigo:disabled { opacity: .7; cursor: default; }
    .no-soy-yo {
      display: flex; align-items: center; justify-content: center; gap: 6px; flex-wrap: wrap;
      padding: 5px 12px; font-size: 12px; color: ${TOKENS.textoSuave};
      background: white; border-bottom: 1px solid ${TOKENS.borde};
    }
    .no-soy-yo button {
      background: none; border: 0; padding: 0; font-size: 12px; cursor: pointer;
      color: ${TOKENS.azul}; text-decoration: underline;
    }
    /* Aviso "tu conversación queda guardada": tarjeta suave sobre el fondo del chat */
    .guardada { display: none; flex-shrink: 0; background: ${TOKENS.fondo}; padding: 10px 12px 2px; }
    .guardada.visible { display: block; }
    .guardada-card {
      position: relative; display: flex; align-items: flex-start; gap: 11px;
      background: #fff; border: 1px solid #DCE7F2; border-radius: 14px;
      padding: 11px 34px 11px 12px; box-shadow: 0 4px 16px rgba(10,76,140,.10);
      animation: guardada-entra .28s ease both;
    }
    @keyframes guardada-entra { from { opacity: 0; transform: translateY(-6px); } to { opacity: 1; transform: none; } }
    .guardada .g-icono {
      flex-shrink: 0; width: 30px; height: 30px; border-radius: 50%;
      background: #E4F6EF; color: ${TOKENS.verde}; display: flex; align-items: center; justify-content: center;
    }
    .guardada .g-texto { min-width: 0; display: flex; flex-direction: column; gap: 2px; }
    .guardada .g-titulo { font-size: 13px; font-weight: 600; color: ${TOKENS.texto}; line-height: 1.3; }
    .guardada .g-detalle { font-size: 12px; color: ${TOKENS.textoSuave}; line-height: 1.4; }
    .guardada .abrir-qr {
      align-self: flex-start; margin-top: 6px; background: ${TOKENS.burbujaBot}; color: ${TOKENS.azul};
      border: 0; border-radius: 999px; padding: 5px 12px; font-size: 12px; font-weight: 600;
      font-family: inherit; cursor: pointer; transition: background .15s;
    }
    .guardada .abrir-qr:hover { background: #DCE7F2; }
    .guardada .activar-avisos {
      align-self: flex-start; margin-top: 6px; background: ${TOKENS.burbujaBot}; color: ${TOKENS.azul};
      border: 0; border-radius: 999px; padding: 5px 12px; font-size: 12px; font-weight: 600;
      font-family: inherit; cursor: pointer; transition: background .15s;
    }
    .guardada .activar-avisos:hover { background: #DCE7F2; }
    .guardada .ocultar-guardada {
      position: absolute; top: 6px; right: 6px; width: 30px; height: 30px; padding: 0;
      background: #E6ECF2; border: 0; border-radius: 50%; color: #3E5065; font-size: 16px; font-weight: 700; line-height: 1;
      cursor: pointer; display: flex; align-items: center; justify-content: center; transition: background .15s, color .15s;
    }
    .guardada .ocultar-guardada:hover, .guardada .ocultar-guardada:focus-visible { background: #D3DDE8; color: ${TOKENS.texto}; outline: none; }
    .qr-panel {
      display: none; position: absolute; inset: 0; z-index: 20; background: rgba(255,255,255,.98);
      flex-direction: column; align-items: center; justify-content: center; gap: 12px;
      padding: 24px; text-align: center; color: ${TOKENS.texto};
    }
    .qr-panel.visible { display: flex; }
    .qr-panel h3 { margin: 0; font-size: 16px; }
    .qr-panel p { margin: 0; font-size: 13px; color: ${TOKENS.textoSuave}; line-height: 1.45; max-width: 280px; }
    .qr-panel img { width: 200px; height: 200px; border: 1px solid ${TOKENS.borde}; border-radius: 12px; padding: 6px; background: #fff; }
    .qr-panel button {
      background: white; color: ${TOKENS.azul}; border: 1.5px solid ${TOKENS.azul};
      border-radius: 999px; padding: 8px 18px; font-size: 13px; cursor: pointer; font-family: inherit;
    }
    .wa-card {
      margin: 10px 0; padding: 14px; border-radius: 14px; background: white;
      border: 1.5px solid ${TOKENS.verde}; box-shadow: 0 2px 10px rgba(10,30,50,.08);
      display: flex; flex-direction: column; align-items: center; gap: 10px; text-align: center;
    }
    .wa-card h4 { margin: 0; font-size: 14px; color: ${TOKENS.texto}; }
    .wa-card p { margin: 0; font-size: calc(12.5px + var(--fs, 0px)); line-height: 1.45; color: ${TOKENS.textoSuave}; }
    .wa-card img { width: 170px; height: 170px; border: 1px solid ${TOKENS.borde}; border-radius: 12px; padding: 6px; background: #fff; }
    .wa-card .wa-abrir {
      display: inline-block; background: #25D366; color: white; text-decoration: none; font-weight: 600;
      border-radius: 999px; padding: 10px 20px; font-size: 14px;
    }
    .wa-card .wa-codigo { font-family: ui-monospace, Menlo, Consolas, monospace; font-size: 13px; background: ${TOKENS.burbujaBot}; border-radius: 8px; padding: 4px 10px; color: ${TOKENS.texto}; }
    .wa-card .wa-estado { font-size: 12.5px; color: ${TOKENS.azul}; font-weight: 600; }
    .wa-card .wa-estado.ok { color: ${TOKENS.verde}; }
    .wa-card .wa-nuevo {
      background: white; color: ${TOKENS.azul}; border: 1.5px solid ${TOKENS.azul};
      border-radius: 999px; padding: 6px 14px; font-size: 12.5px; cursor: pointer; font-family: inherit;
    }
    /* Encuesta de satisfacción (al cerrar una atención con asesor) */
    .encuesta {
      background: white; border: 1px solid ${TOKENS.borde}; border-radius: 14px; padding: 16px 14px 14px;
      margin: 10px 0; box-shadow: 0 1px 4px rgba(10,30,50,.06); color: ${TOKENS.texto};
    }
    .encuesta .enc-antes { font-size: calc(11px + var(--fs, 0px)); color: ${TOKENS.textoSuave}; font-weight: 600; text-transform: uppercase; letter-spacing: .03em; margin-bottom: 4px; }
    .encuesta h4 { margin: 0; font-size: calc(16px + var(--fs, 0px)); color: ${TOKENS.azul}; }
    .encuesta .enc-sub { font-size: calc(12px + var(--fs, 0px)); color: ${TOKENS.textoSuave}; margin: 2px 0 8px; }
    .encuesta .enc-intro { font-size: calc(13px + var(--fs, 0px)); line-height: 1.45; margin: 0 0 6px; }
    .encuesta .enc-preg { margin-top: 16px; }
    .encuesta .enc-preg > p { margin: 0 0 8px; font-size: calc(13.5px + var(--fs, 0px)); font-weight: 600; line-height: 1.35; }
    .encuesta .enc-ayuda { display: block; font-weight: 400; color: ${TOKENS.textoSuave}; font-size: calc(12px + var(--fs, 0px)); margin-top: 2px; }
    .encuesta .enc-caras { display: flex; gap: 6px; }
    .encuesta .enc-cara {
      flex: 1; display: flex; flex-direction: column; align-items: center; gap: 2px; padding: 8px 0 6px;
      border: 1.5px solid ${TOKENS.borde}; border-radius: 10px; background: white; cursor: pointer; font-family: inherit;
      color: ${TOKENS.textoSuave}; font-size: calc(12px + var(--fs, 0px)); transition: transform .1s, border-color .1s;
    }
    .encuesta .enc-cara span { font-size: 24px; line-height: 1; filter: grayscale(.35); }
    .encuesta .enc-cara[aria-pressed="true"] { border-color: ${TOKENS.azul}; background: #EEF5FC; color: ${TOKENS.azul}; font-weight: 700; transform: scale(1.04); }
    .encuesta .enc-cara[aria-pressed="true"] span { filter: none; }
    .encuesta .enc-extremos { display: flex; justify-content: space-between; font-size: calc(11px + var(--fs, 0px)); color: ${TOKENS.textoSuave}; margin-top: 4px; }
    .encuesta .enc-opciones { display: flex; flex-direction: column; gap: 6px; }
    .encuesta .enc-op {
      display: flex; align-items: center; gap: 9px; text-align: left; width: 100%; padding: 9px 11px;
      border: 1.5px solid ${TOKENS.borde}; border-radius: 10px; background: white; cursor: pointer;
      font-family: inherit; font-size: calc(13.5px + var(--fs, 0px)); color: ${TOKENS.texto};
    }
    .encuesta .enc-op::before {
      content: ""; flex-shrink: 0; width: 16px; height: 16px; border: 1.5px solid #9AA8B6; border-radius: 50%; box-sizing: border-box;
    }
    .encuesta .enc-op.multi::before { border-radius: 4px; }
    .encuesta .enc-op.sel { border-color: ${TOKENS.azul}; background: #EEF5FC; }
    .encuesta .enc-op.sel::before { border-color: ${TOKENS.azul}; background: ${TOKENS.azul}; box-shadow: inset 0 0 0 3px white; }
    .encuesta .enc-op.multi.sel::before { box-shadow: inset 0 0 0 2.5px white; }
    .encuesta input.enc-otra, .encuesta textarea {
      width: 100%; box-sizing: border-box; padding: 8px 10px; border: 1px solid ${TOKENS.borde}; border-radius: 8px;
      font-size: calc(14px + var(--fs, 0px)); font-family: inherit; color: ${TOKENS.texto}; margin-top: 6px;
    }
    .encuesta textarea { resize: vertical; min-height: 64px; margin-top: 0; }
    .encuesta input.enc-otra:focus, .encuesta textarea:focus { outline: none; border-color: ${TOKENS.azul}; box-shadow: 0 0 0 3px rgba(10,76,140,.15); }
    .encuesta button:focus-visible { outline: 2px solid ${TOKENS.azul}; outline-offset: 2px; }
    .encuesta .enc-contador { text-align: right; font-size: calc(11px + var(--fs, 0px)); color: ${TOKENS.textoSuave}; margin-top: 2px; }
    .encuesta .enc-error { color: #C0392B; font-size: calc(12.5px + var(--fs, 0px)); margin-top: 10px; min-height: 1em; }
    .encuesta .enc-enviar {
      margin-top: 10px; width: 100%; background: ${TOKENS.azul}; color: white; border: none; border-radius: 10px;
      padding: 11px; font-size: calc(14px + var(--fs, 0px)); font-weight: 600; cursor: pointer; font-family: inherit;
    }
    .encuesta .enc-enviar:disabled { opacity: .5; cursor: default; }
    .encuesta .enc-omitir {
      display: block; margin: 8px auto 0; background: none; border: none; color: ${TOKENS.textoSuave};
      font-size: calc(12.5px + var(--fs, 0px)); cursor: pointer; text-decoration: underline; font-family: inherit;
    }
    .encuesta.enc-gracias { text-align: center; padding: 18px 14px; }
    .encuesta.enc-gracias .enc-icono { font-size: 30px; }
    .encuesta.enc-gracias p { margin: 6px 0 0; font-size: calc(13.5px + var(--fs, 0px)); }
    .encuesta .enc-chat {
      display: inline-block; margin-top: 14px; background: ${TOKENS.azul}; color: white; border: none; border-radius: 10px;
      padding: 10px 16px; font-size: calc(13.5px + var(--fs, 0px)); font-family: inherit; cursor: pointer;
    }
    /* "Para volver a escribirnos": se muestra una vez, al terminar la conversación */
    .volver {
      background: #F2F7FD; border: 1px solid #CFE0F3; border-radius: 14px; padding: 14px; margin: 10px 0;
      color: ${TOKENS.texto}; font-size: calc(13.5px + var(--fs, 0px)); line-height: 1.45;
    }
    .volver h4 { margin: 0 0 6px; font-size: calc(15px + var(--fs, 0px)); color: ${TOKENS.azul}; }
    .volver p { margin: 0 0 8px; }
    .volver ol { margin: 0 0 8px; padding-left: 20px; }
    .volver ol li { margin: 3px 0; }
    .volver .vo-instalar {
      display: block; width: 100%; margin: 4px 0 10px; background: ${TOKENS.azul}; color: white; border: none; border-radius: 10px;
      padding: 11px; font-size: calc(14px + var(--fs, 0px)); font-weight: 600; cursor: pointer; font-family: inherit;
    }
    .volver .vo-burbuja { font-size: calc(12.5px + var(--fs, 0px)); color: ${TOKENS.textoSuave}; margin: 0; }
    .volver .vo-cerrar {
      display: block; margin: 8px auto 0; background: none; border: none; color: ${TOKENS.textoSuave};
      font-size: calc(12.5px + var(--fs, 0px)); cursor: pointer; text-decoration: underline; font-family: inherit;
    }
    .volver button:focus-visible { outline: 2px solid ${TOKENS.azul}; outline-offset: 2px; }
    /* Encuesta abierta desde el SMS: solo la encuesta, sin caja de texto hasta que elija escribirnos */
    .panel.modo-encuesta .pie, .panel.modo-encuesta .pie-extra { display: none; }
    /* Imágenes pegadas (Ctrl+V): vista previa antes de enviarlas */
    .pegado-overlay {
      position: absolute; inset: 0; z-index: 50; background: rgba(255,255,255,.97); display: flex; flex-direction: column;
      padding: 16px; gap: 12px; font-family: inherit;
    }
    .pegado-overlay h5 { margin: 0; font-size: calc(15px + var(--fs, 0px)); color: ${TOKENS.azul}; }
    .pegado-overlay .peg-fotos { flex: 1; min-height: 0; overflow: auto; display: flex; flex-wrap: wrap; gap: 8px; align-content: flex-start; justify-content: center; }
    .pegado-overlay .peg-fotos img { max-width: 100%; max-height: 260px; border-radius: 10px; border: 1px solid ${TOKENS.borde}; object-fit: contain; background: #F4F6F8; }
    .pegado-overlay .peg-fotos.varias img { max-width: calc(50% - 4px); max-height: 160px; }
    .pegado-overlay .peg-botones { display: flex; gap: 8px; }
    .pegado-overlay .peg-botones button { flex: 1; border-radius: 10px; padding: 11px; font-size: calc(14px + var(--fs, 0px)); font-family: inherit; cursor: pointer; }
    .pegado-overlay .peg-cancelar { background: white; color: ${TOKENS.azul}; border: 1.5px solid ${TOKENS.azul}; }
    .pegado-overlay .peg-enviar { background: ${TOKENS.azul}; color: white; border: none; font-weight: 700; }
    .acciones-cierre, .acciones-ausente { display: flex; flex-direction: column; gap: 6px; margin: 10px 0; }
    .acciones-cierre button, .acciones-ausente button {
      background: white; color: ${TOKENS.azul}; border: 1.5px solid ${TOKENS.azul};
      border-radius: 10px; padding: 9px 14px; font-size: 13.5px; cursor: pointer;
    }
    .acciones-cierre button.secundario, .acciones-ausente button.secundario { color: ${TOKENS.textoSuave}; border-color: ${TOKENS.borde}; font-size: 12.5px; }
    .retomar { background: #F1F7FD; border: 1.5px solid ${TOKENS.azul}; border-radius: 12px; padding: 12px 14px; margin: 10px 0; }
    .retomar p { margin: 0 0 8px; font-size: calc(13.5px + var(--fs, 0px)); line-height: 1.45; color: ${TOKENS.texto}; }
    .retomar button { display: block; width: 100%; background: ${TOKENS.azul}; color: white; border: none; border-radius: 10px;
      padding: 10px 14px; font-size: calc(14px + var(--fs, 0px)); font-weight: 700; font-family: inherit; cursor: pointer; }
    .retomar .ret-acciones { display: flex; gap: 8px; }
    .retomar .ret-acciones button { flex: 1; width: auto; min-width: 0; padding: 10px 8px; }
    .retomar button.ret-no { background: #FFFFFF; color: ${TOKENS.azul}; border: 1px solid ${TOKENS.azul}; font-weight: 700; font-size: calc(14px + var(--fs, 0px)); }
    .formulario {
      background: white; border: 1px solid ${TOKENS.borde}; border-radius: 12px;
      padding: 14px; margin: 8px 0;
    }
    .formulario label { display: block; font-size: calc(12.5px + var(--fs, 0px)); margin-top: 10px; color: ${TOKENS.textoSuave}; font-weight: 600; }
    .formulario input, .formulario select, .formulario textarea {
      width: 100%; padding: 8px 10px; border: 1px solid ${TOKENS.borde}; border-radius: 8px;
      margin-top: 4px; font-size: calc(14px + var(--fs, 0px)); font-family: inherit; color: ${TOKENS.texto};
    }
    .formulario button[type="submit"] {
      margin-top: 14px; width: 100%; background: ${TOKENS.azul}; color: white; border: none;
      border-radius: 8px; padding: 10px; font-size: 14px; font-weight: 600; cursor: pointer;
    }
    .pie { border-top: 1px solid ${TOKENS.borde}; padding: 10px; display: flex; align-items: flex-end; gap: 8px; flex-shrink: 0; background: white; position: relative; }
    .pie .emoji-btn { background: ${TOKENS.burbujaBot}; color: ${TOKENS.azul}; font-size: 19px; }
    .emoji-panel {
      display: none; position: absolute; bottom: 58px; left: 10px; right: 10px; max-height: 210px; overflow-y: auto;
      background: white; border-radius: 12px; box-shadow: 0 4px 20px rgba(10,30,50,.2); padding: 8px; z-index: 12;
      grid-template-columns: repeat(8, 1fr); gap: 2px;
    }
    .emoji-panel.abierto { display: grid; }
    .pie .emoji-panel button {
      background: none; border-radius: 6px; width: auto; height: auto; padding: 4px 0; font-size: 21px; line-height: 1.2;
    }
    .pie .emoji-panel button:hover { background: ${TOKENS.fondo}; }
    .pie.grabando .emoji-btn { display: none; }
    /* 🏠 Volver al menú principal: con el bot ocupa el lugar de 😊 (emojis no sirven con el bot y así la caja de
       texto no se achica); con un asesor vuelve 😊 y la casita se oculta ("menú" no corta la atención). */
    .pie .ir-menu { display: none; background: ${TOKENS.burbujaBot}; color: ${TOKENS.azul}; font-size: 18px; }
    .pie.modo-bot .ir-menu { display: flex; }
    .pie.modo-bot .emoji-btn, .pie.modo-bot .emoji-panel { display: none; }
    .pie.grabando .ir-menu { display: none; }
    .pie.modo-bot textarea.texto-input { padding-left: 13px; padding-right: 13px; }
    .pie textarea.texto-input {
      flex: 1; border: 1px solid ${TOKENS.borde}; border-radius: 20px; padding: 10px 16px;
      font-size: calc(14px + var(--fs, 0px)); font-family: inherit; outline: none;
      resize: none; overflow-y: hidden; line-height: 1.4; min-height: 40px; max-height: 120px;
      height: 40px; display: block;
    }
    .pie textarea.texto-input:focus { border-color: ${TOKENS.azul}; }
    .pie button {
      background: ${TOKENS.azul}; color: white; border: none; border-radius: 50%;
      width: 40px; height: 40px; flex-shrink: 0; cursor: pointer; font-size: 17px;
      display: flex; align-items: center; justify-content: center;
    }
    .pie button:disabled { background: #B7C4D1; cursor: not-allowed; }
    .pie .adjuntar { background: ${TOKENS.burbujaBot}; color: ${TOKENS.azul}; }
    .pie .enviar.grabando { background: #E0483E; }
    .pie .texto-input, .pie .grabacion-indicador { flex: 1; min-width: 0; }
    .grabacion-indicador {
      display: none; align-items: center; gap: 8px; border: 1px solid ${TOKENS.borde};
      border-radius: 999px; padding: 0 6px 0 4px; height: 40px; background: ${TOKENS.fondo};
    }
    .pie.grabando .texto-input, .pie.grabando .adjuntar-wrap { display: none; }
    .pie.grabando .grabacion-indicador { display: flex; }
    .grabacion-cancelar {
      width: 26px; height: 26px; border-radius: 50%; background: white; color: ${TOKENS.textoSuave};
      border: 1px solid ${TOKENS.borde}; font-size: 13px; flex-shrink: 0;
    }
    .grabacion-punto {
      width: 9px; height: 9px; border-radius: 50%; background: #E0483E; flex-shrink: 0;
      animation: sanitasPuntoGrabando 1.1s ease-in-out infinite;
    }
    @keyframes sanitasPuntoGrabando { 0%, 100% { opacity: 1; } 50% { opacity: .25; } }
    .grabacion-tiempo { font-size: 13px; font-variant-numeric: tabular-nums; color: ${TOKENS.texto}; flex-shrink: 0; }
    .grabacion-ayuda { font-size: 12.5px; color: ${TOKENS.textoSuave}; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .adjuntar-wrap { position: relative; flex-shrink: 0; }
    .adjuntar-menu {
      display: none; position: absolute; bottom: 50px; left: 0;
      background: white; border-radius: 12px; box-shadow: 0 4px 20px rgba(10,30,50,.18);
      padding: 6px; min-width: 160px; z-index: 10;
    }
    .adjuntar-menu.abierto { display: block; }
    .adjuntar-menu button {
      display: flex; align-items: center; justify-content: flex-start; gap: 10px; width: 100%; background: none;
      border: none; color: ${TOKENS.texto}; font-size: 14px; padding: 10px 12px;
      border-radius: 8px; cursor: pointer; text-align: left; font-family: inherit;
    }
    .adjuntar-menu button:hover { background: ${TOKENS.fondo}; }
    /* Cámara a pantalla completa, al estilo WhatsApp: la vista ocupa toda la pantalla y se ve COMPLETA
       (object-fit: contain = exactamente lo que saldrá en la foto, sin recortes). */
    .camara-overlay {
      position: fixed; inset: 0; background: #000; z-index: 1000000; overflow: hidden;
      font-family: inherit; color: white; touch-action: none; user-select: none; -webkit-user-select: none;
    }
    .camara-overlay .cam-vista { position: absolute; inset: 0; }
    .camara-overlay .cam-vista video, .camara-overlay .cam-vista .cam-revision {
      position: absolute; inset: 0; width: 100%; height: 100%; object-fit: contain; background: #000;
    }
    .camara-overlay.espejo .cam-vista video { transform: scaleX(-1); }
    .camara-overlay .cam-destello { position: absolute; inset: 0; background: white; opacity: 0; pointer-events: none; transition: opacity .25s ease-out; }
    .camara-overlay .cam-destello.activo { opacity: .85; transition: none; }
    .camara-overlay .cam-arriba {
      position: absolute; top: 0; left: 0; right: 0; display: flex; justify-content: space-between; align-items: center;
      padding: max(14px, env(safe-area-inset-top)) 16px 28px; background: linear-gradient(rgba(0,0,0,.55), transparent);
    }
    .camara-overlay .cam-abajo {
      position: absolute; left: 0; right: 0; bottom: 0; display: flex; justify-content: space-around; align-items: center;
      padding: 34px 20px max(22px, env(safe-area-inset-bottom)); background: linear-gradient(transparent, rgba(0,0,0,.6));
    }
    .camara-overlay .cam-btn {
      width: 48px; height: 48px; border-radius: 50%; border: none; background: rgba(0,0,0,.4); color: white;
      font-size: 22px; line-height: 1; cursor: pointer; display: inline-flex; align-items: center; justify-content: center;
      font-family: inherit; padding: 0;
    }
    .camara-overlay .cam-btn:hover { background: rgba(255,255,255,.2); }
    .camara-overlay .cam-btn.encendido { background: #FFD54F; color: #000; }
    .camara-overlay .cam-btn.oculto { visibility: hidden; }
    .camara-overlay .cam-disparo {
      width: 76px; height: 76px; border-radius: 50%; border: 5px solid white; background: rgba(255,255,255,.25);
      cursor: pointer; padding: 0; position: relative; transition: transform .1s;
    }
    .camara-overlay .cam-disparo::after { content: ""; position: absolute; inset: 5px; border-radius: 50%; background: white; }
    .camara-overlay .cam-disparo:active { transform: scale(.92); }
    .camara-overlay .cam-disparo:disabled { opacity: .5; cursor: default; }
    .camara-overlay .cam-zoom {
      position: absolute; left: 50%; bottom: calc(max(22px, env(safe-area-inset-bottom)) + 108px); transform: translateX(-50%);
      background: rgba(0,0,0,.5); border-radius: 999px; padding: 5px 12px; font-size: 13px; font-weight: 600; display: none;
    }
    .camara-overlay .cam-zoom.visible { display: block; }
    .camara-overlay .cam-revision-botones { justify-content: space-between; gap: 12px; }
    .camara-overlay .cam-revision-botones button {
      flex: 1; max-width: 200px; padding: 14px; border-radius: 999px; border: none; font-size: 15px; font-weight: 600;
      cursor: pointer; font-family: inherit;
    }
    .camara-overlay .cam-repetir { background: rgba(255,255,255,.18); color: white; }
    .camara-overlay .cam-enviar { background: ${TOKENS.verde}; color: white; }
    .camara-overlay .cam-oculto { display: none !important; }
    /* Celular: la clase "movil" y la variable --k las pone el JS (ver ajustarMovil).
       --k compensa páginas sin <meta viewport>, donde el navegador móvil dibuja la
       página a ~980px y encoge todo (burbuja y panel se ven diminutos). */
    :host(.movil) .panel {
      bottom: 0; right: 0; width: calc(100vw / var(--k, 1)); max-width: none;
      height: calc(100vh / var(--k, 1)); height: calc(100dvh / var(--k, 1));
      max-height: none; border-radius: 0;
      transform: scale(var(--k, 1)); transform-origin: bottom right;
    }
    :host(.movil) .camara-overlay {
      inset: auto; top: 0; left: 0; width: calc(100vw / var(--k, 1));
      height: calc(100vh / var(--k, 1)); height: calc(100dvh / var(--k, 1));
      transform: scale(var(--k, 1)); transform-origin: top left;
    }
    :host(.movil) .cabecera { padding-top: max(16px, env(safe-area-inset-top)); }
    :host(.movil) .pie { padding-bottom: max(10px, env(safe-area-inset-bottom)); }
    :host(.movil) .burbuja {
      width: min(calc(170px * var(--k, 1)), 46vw); height: min(calc(170px * var(--k, 1)), 46vw);
      bottom: calc(12px * var(--k, 1)); right: calc(12px * var(--k, 1));
    }
  `;
  if (CANAL) {
    // Línea Preferente: acabado premium sobre el mismo chat (tipografía, filete dorado, burbujas con relieve suave).
    style.textContent += `
      .panel { font-family: "Plus Jakarta Sans", -apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif; }
      .cabecera { background: linear-gradient(150deg, #10335E 0%, #0B2A4F 45%, #06162C 100%);
        border-bottom: 1px solid rgba(212,175,90,.55); box-shadow: 0 6px 18px rgba(6,22,44,.25); padding-top: 14px; padding-bottom: 14px; }
      .cabecera .lp-marca { width: 36px; height: 36px; flex-shrink: 0; border-radius: 10px; display: block;
        box-shadow: 0 0 0 1px rgba(212,175,90,.6), 0 2px 8px rgba(0,0,0,.25); }
      .cabecera .titulo { font-family: "Iowan Old Style", "Palatino Linotype", Palatino, Georgia, "Noto Serif", serif;
        font-weight: 600; font-size: 17px; letter-spacing: .3px; }
      .cabecera .titulo .lp-sub { display: block; font-family: "Plus Jakarta Sans", -apple-system, "Segoe UI", Roboto, sans-serif;
        font-size: 10px; font-weight: 600; letter-spacing: 1.6px; text-transform: uppercase; color: #D4AF5A; margin-top: 1px;
        white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
      .pie button:disabled { background: #D8D2C4; }
      .cabecera .titulo { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
      :host(.movil) .cabecera .titulo { font-size: 16px; }
      :host(.movil) .cabecera .titulo .lp-sub { display: none; }
      .sep-dia span, .fecha-flotante { background: #FFFFFF; color: #5E6878; border: 1px solid #E4DFD3; }
      .cabecera .estado { font-size: 11.5px; opacity: .8; }
      .cuerpo { background: linear-gradient(180deg, #F6F4EF 0%, #F3F1EB 100%); }
      .msg { border-radius: 16px; }
      .msg.bot { border: 1px solid #ECE7DB; box-shadow: 0 1px 2px rgba(20,34,58,.06); }
      .msg.usuario { box-shadow: 0 1px 2px rgba(20,34,58,.08); }
      .opciones button { border: 1px solid #D4AF5A; color: #0B2A4F; background: #FFFFFF; font-weight: 600;
        box-shadow: 0 1px 2px rgba(20,34,58,.06); }
      .opciones button:hover, .opciones button:focus-visible { background: #FBF6EA; border-color: #B8923A; }
      .pie { border-top-color: #E4DFD3; }
      .pie textarea.texto-input:focus { border-color: #D4AF5A; box-shadow: 0 0 0 3px rgba(212,175,90,.18); }
      .pie button.enviar:not(:disabled):not(.grabando) { background: linear-gradient(150deg, #10335E, #06162C); }
    `;
  }
  root.appendChild(style);

  root.innerHTML += `
    <button class="burbuja" aria-label="Abrir chat"><img src="${API_BASE}/static/imagenes/sofiwebchat.png" alt="Sofi" /><span class="badge" style="display:none;"></span></button>
    <div class="sofi-teaser" role="dialog" aria-label="Mensaje de Sofi" hidden>
      <button type="button" class="st-cerrar" aria-label="Cerrar mensaje de Sofi">✕</button>
      <div class="st-cab">
        <img src="${API_BASE}/static/imagenes/sofi-cara-chica.png" alt="" />
        <div><div class="st-nombre">Sofi</div><div class="st-sub"><span class="st-punto" aria-hidden="true"></span>Asistente virtual · En línea</div></div>
      </div>
      <p class="st-msg"></p>
      <div class="st-chips"></div>
      <div class="st-app" hidden></div>
    </div>
    <div class="panel">
      <div class="cabecera">
        ${LOGO_URL ? `<img src="${LOGO_URL}" alt="Sanitas" />` : ""}
        ${CANAL ? `<img class="lp-marca" src="${API_BASE}/preferente/icon-192.png" alt="" />` : ""}
        <div class="info">
          <div class="titulo">${CANAL ? 'Línea Preferente<span class="lp-sub">Sanitas · 24 horas</span>' : "Sofi, tu asistente virtual"}</div>
          <div class="estado"><span class="dot"></span><span class="estado-texto">Conectando...</span></div>
        </div>
        <button class="maximizar" type="button" aria-label="Maximizar ventana" title="Maximizar ventana" aria-pressed="false">
          <svg class="ico-maximizar" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M9.5 2H14v4.5M6.5 14H2V9.5M14 2L9 7M2 14l5-5"/></svg>
          <svg class="ico-restaurar" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M14 6.5H9.5V2M2 9.5h4.5V14M9.5 6.5L14 2M6.5 9.5L2 14"/></svg>
        </button>
        <button class="buscar" type="button" aria-label="Buscar en mis conversaciones" title="Buscar en mis conversaciones" aria-expanded="false">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>
        </button>
        <button class="buscar archivos" type="button" aria-label="Archivos de mis conversaciones" title="Fotos y archivos" aria-expanded="false">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"><path d="m21 11.5-8.6 8.6a5.5 5.5 0 0 1-7.8-7.8l8.6-8.6a3.7 3.7 0 0 1 5.2 5.2l-8.6 8.6a1.8 1.8 0 0 1-2.6-2.6l7.9-7.9"/></svg>
        </button>
        <button class="tam-fuente" type="button" aria-label="Tamaño del texto" title="Tamaño del texto" aria-haspopup="true" aria-expanded="false">Aa</button>
        <button class="info-guardada" type="button" aria-label="¿Se pierde mi conversación?" title="¿Se pierde mi conversación?">i</button>
        <button class="cerrar" aria-label="Cerrar chat">✕</button>
      </div>
      <div class="tam-panel" role="group" aria-label="Tamaño del texto">
        <span class="tam-titulo">Tamaño del texto</span>
        <div class="tam-opciones">
          <button type="button" data-nivel="0" class="tam-op n0" aria-label="Normal">A</button>
          <button type="button" data-nivel="1" class="tam-op n1" aria-label="Grande">A</button>
          <button type="button" data-nivel="2" class="tam-op n2" aria-label="Más grande">A</button>
        </div>
      </div>
      <div class="guardada">
        <div class="guardada-card">
          <span class="g-icono" aria-hidden="true">
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M17.5 19a4.5 4.5 0 1 0-1.4-8.78A6 6 0 1 0 6 18.5"/><path d="m9 14.5 2.2 2.2L15.5 12"/></svg>
          </span>
          <div class="g-texto">
            <span class="g-titulo">Tu conversación queda guardada</span>
            <span class="g-detalle">Aunque cierres esta ventana, podrás retomarla cuando quieras.</span>
            <button type="button" class="abrir-qr" style="display:none;">📱 Seguir en mi celular</button>
            <button type="button" class="activar-avisos" style="display:none;">🔔 Avisarme cuando me respondan</button>
          </div>
          <button type="button" class="ocultar-guardada" aria-label="Ocultar aviso">✕</button>
        </div>
      </div>
      <div class="cuerpo"></div>
      <div class="busqueda" role="search">
        <div class="bq-barra">
          <svg class="bq-lupa" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>
          <input class="bq-input" type="search" maxlength="60" placeholder="Buscar una palabra en tus conversaciones" aria-label="Palabra a buscar" autocomplete="off" />
          <button class="bq-cerrar" type="button" aria-label="Cerrar búsqueda" title="Volver al chat">✕</button>
        </div>
        <div class="bq-archivos-cab">
          <b>📎 Fotos y archivos</b>
          <button class="bq-cerrar ar-cerrar" type="button" aria-label="Cerrar archivos" title="Volver al chat">✕</button>
        </div>
        <div class="ar-tabs" role="tablist">
          <button class="ar-tab" type="button" role="tab" data-tab="fotos" aria-selected="true">Fotos</button>
          <button class="ar-tab" type="button" role="tab" data-tab="docs" aria-selected="false">Documentos</button>
        </div>
        <div class="bq-estado" aria-live="polite"></div>
        <div class="bq-lista"></div>
        <div class="bq-contexto" hidden></div>
      </div>
      <div class="qr-panel">
        <h3>📱 Continúa en tu celular</h3>
        <p class="qr-texto">Abre la cámara de tu celular y escanea este código. Tu conversación seguirá allí.</p>
        <img class="qr-img" alt="Código QR para continuar en el celular" style="display:none;" />
        <p class="qr-estado"></p>
        <button type="button" class="qr-regenerar" style="display:none;">Generar otro código</button>
        <button type="button" class="qr-cerrar">Cerrar</button>
      </div>
      <button class="nuevo-mensaje" type="button" aria-label="Ir al último mensaje" title="Ir al último mensaje"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="6 9 12 15 18 9"></polyline></svg><span class="nm-cuenta"></span></button>
      <div class="responder-banner">
        <span class="texto-cita"></span>
        <button class="cancelar-responder" type="button" aria-label="Cancelar respuesta">✕</button>
      </div>
      <div class="pie">
        <input type="file" class="archivo-input-documento" accept=".pdf,.doc,.docx,.xls,.xlsx,.csv,application/pdf" style="display:none" />
        <input type="file" class="archivo-input-fotos" accept="image/*,.heic,.heif" style="display:none" />
        <input type="file" class="archivo-input-camara" accept="image/*" capture="environment" style="display:none" />
        <div class="adjuntar-wrap">
          <div class="adjuntar-menu">
            <button type="button" data-tipo="fotos">🖼️ <span>Fotos</span></button>
            <button type="button" data-tipo="documento">📄 <span>Documento</span></button>
            <button type="button" data-tipo="camara">📷 <span>Cámara</span></button>
          </div>
          <button class="adjuntar" title="Adjuntar archivo">
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
              <path d="M21.44 11.05l-9.19 9.19a6 6 0 0 1-8.49-8.49l9.19-9.19a4 4 0 0 1 5.66 5.66l-9.2 9.19a2 2 0 0 1-2.83-2.83l8.49-8.48"/>
            </svg>
          </button>
        </div>
        <button class="ir-menu" type="button" aria-label="Volver al menú principal" title="Volver al menú principal">🏠</button>
        <button class="emoji-btn" type="button" aria-label="Emojis" title="Emojis">😊</button>
        <div class="emoji-panel"></div>
        <textarea class="texto-input" rows="1" placeholder="Escribe un mensaje..." disabled></textarea>
        <div class="grabacion-indicador">
          <button class="grabacion-cancelar" type="button" aria-label="Cancelar audio">✕</button>
          <span class="grabacion-punto"></span>
          <span class="grabacion-tiempo">0:00</span>
          <span class="grabacion-ayuda">Grabando audio...</span>
        </div>
        <button class="enviar" disabled>➤</button>
      </div>
    </div>
    <div class="lightbox-overlay">
      <button class="lightbox-cerrar" aria-label="Cerrar">✕</button>
      <img src="" alt="" />
      <div class="lb-barra">
        <button type="button" class="lb-menos" title="Alejar" aria-label="Alejar">&minus;</button>
        <span class="lb-pct">100%</span>
        <button type="button" class="lb-mas" title="Acercar" aria-label="Acercar">+</button>
        <button type="button" class="lb-reset" title="Tamaño original" aria-label="Restablecer zoom" style="font-size:13px;">100%</button>
      </div>
    </div>
  `;

  const $burbuja = root.querySelector(".burbuja");
  const $badge = root.querySelector(".badge");
  const $panel = root.querySelector(".panel");
  const $cerrar = root.querySelector(".cerrar");
  const $cuerpo = root.querySelector(".cuerpo");
  const $nuevoMensaje = root.querySelector(".nuevo-mensaje");
  const $responderBanner = root.querySelector(".responder-banner");
  const $responderTexto = root.querySelector(".texto-cita");
  const $cancelarResponder = root.querySelector(".cancelar-responder");
  const $estadoTexto = root.querySelector(".estado-texto");
  const $guardada = root.querySelector(".guardada");
  const $abrirQr = root.querySelector(".abrir-qr");
  const $qrPanel = root.querySelector(".qr-panel");
  const $qrImg = root.querySelector(".qr-img");
  const $qrEstado = root.querySelector(".qr-estado");
  const $qrRegenerar = root.querySelector(".qr-regenerar");
  let temporizadorQr = null;
  let movidoAOtroDispositivo = false;

  // Maximizar ventana (solo laptop/tablet: el botón y el estilo se anulan con la clase "movil").
  const CLAVE_MAX = "sofi_panel_maximizado";
  const $maxBtn = root.querySelector(".maximizar");
  function aplicarMaximizado(on, guardar) {
    $panel.classList.toggle("maximizado", on);
    $maxBtn.setAttribute("aria-pressed", String(on));
    $maxBtn.setAttribute("aria-label", on ? "Restaurar tamaño" : "Maximizar ventana");
    $maxBtn.title = on ? "Restaurar tamaño" : "Maximizar ventana";
    if (guardar) { try { localStorage.setItem(CLAVE_MAX, on ? "1" : "0"); } catch (err) { /* no crítico */ } }
    if (typeof $cuerpo !== "undefined" && $cuerpo) setTimeout(() => { try { $cuerpo.scrollTop = $cuerpo.scrollHeight; } catch (err) {} }, 0);
  }
  $maxBtn.addEventListener("click", (e) => { e.stopPropagation(); aplicarMaximizado(!$panel.classList.contains("maximizado"), true); });
  let maxGuardado = false;
  try { maxGuardado = localStorage.getItem(CLAVE_MAX) === "1"; } catch (err) { /* no crítico */ }
  aplicarMaximizado(maxGuardado, false);
  // El botón del QR solo tiene sentido en computador (en un celular no se puede escanear a sí mismo).
  const esComputador = window.matchMedia && window.matchMedia("(hover: hover) and (pointer: fine)").matches
    && window.innerWidth > 700;
  if (esComputador) $abrirQr.style.display = "";
  // Aviso "tu conversación queda guardada": se muestra la primera vez que se abre el chat,
  // se oculta solo a los 30 segundos (o antes con la ✕) y se puede volver a ver con el botón "i".
  // Control del tamaño del texto (solo se ve en celular): botón "Aa" -> panel con 3 niveles.
  const $tamBtn = root.querySelector(".tam-fuente");
  const $tamPanel = root.querySelector(".tam-panel");
  function cerrarTamPanel() {
    $tamPanel.classList.remove("visible");
    $tamBtn.classList.remove("activo");
    $tamBtn.setAttribute("aria-expanded", "false");
  }
  $tamBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    const abrir = !$tamPanel.classList.contains("visible");
    $tamPanel.classList.toggle("visible", abrir);
    $tamBtn.classList.toggle("activo", abrir);
    $tamBtn.setAttribute("aria-expanded", String(abrir));
  });
  root.querySelectorAll(".tam-op").forEach((b) => b.addEventListener("click", (e) => {
    e.stopPropagation();
    fsNivel = Number(b.dataset.nivel) || 0;
    try { localStorage.setItem(CLAVE_FUENTE, String(fsNivel)); } catch (err) { /* no crítico */ }
    aplicarFuente();
    setTimeout(cerrarTamPanel, 250);
  }));
  root.addEventListener("click", (e) => {
    if ($tamPanel.classList.contains("visible") && !e.target.closest(".tam-panel")) cerrarTamPanel();
  });
  aplicarFuente();

  // ---------------------------------------------------------------------
  // Lupa: buscar una palabra en las conversaciones del cliente. Con el celular verificado busca en todas sus
  // conversaciones de los últimos 3 meses; sin verificar, solo en la actual (el servidor decide). Al tocar un
  // resultado se ve esa conversación alrededor del mensaje encontrado (solo lectura).
  // ---------------------------------------------------------------------
  const $panelChat = root.querySelector(".panel");
  const $buscarBtn = root.querySelector(".cabecera .buscar");
  const $busq = root.querySelector(".busqueda");
  const $bqInput = $busq.querySelector(".bq-input");
  const $bqEstado = $busq.querySelector(".bq-estado");
  const $bqLista = $busq.querySelector(".bq-lista");
  const $bqCtx = $busq.querySelector(".bq-contexto");
  let bqTimer = null, bqUltima = "", bqUsada = false;
  const BQ_QUIEN = { usuario: "Tú", bot: "Sofi", asesor: "Asesor" };
  const BQ_TILDES = { "á": "a", "é": "e", "í": "i", "ó": "o", "ú": "u", "ü": "u", "ñ": "n", "à": "a", "è": "e", "ì": "i", "ò": "o", "ù": "u" };
  function bqNormal(t) { return String(t || "").toLowerCase().replace(/[áéíóúüñàèìòù]/g, (c) => BQ_TILDES[c]); }
  function bqEsc(t) { return String(t).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])); }
  // Resalta la palabra sin importar tildes ni mayúsculas (quitar tildes no cambia el largo del texto).
  function bqResaltar(texto, q) {
    const t = String(texto || ""), n = bqNormal(t), k = bqNormal(q);
    if (!k) return bqEsc(t);
    let html = "", i = 0, pos;
    while ((pos = n.indexOf(k, i)) !== -1) {
      html += bqEsc(t.slice(i, pos)) + "<mark>" + bqEsc(t.slice(pos, pos + k.length)) + "</mark>";
      i = pos + k.length;
    }
    return html + bqEsc(t.slice(i));
  }
  function bqFecha(iso) {
    const d = new Date(iso);
    return d.toLocaleDateString("es-PE", { day: "2-digit", month: "2-digit", year: "numeric" }) + " " +
      d.toLocaleTimeString("es-PE", { hour: "2-digit", minute: "2-digit" });
  }
  function abrirBusqueda() {
    salirDeArchivos();
    $panelChat.classList.add("buscando");
    $buscarBtn.setAttribute("aria-expanded", "true");
    verResultados();
    if (!$bqInput.value) $bqEstado.textContent = "Escribe una palabra, por ejemplo «receta» o «copago».";
    setTimeout(() => $bqInput.focus(), 60);
    if (!bqUsada) { bqUsada = true; medir("sofi_busqueda_abierta", {}); }
  }
  function cerrarBusqueda() {
    $panelChat.classList.remove("buscando");
    $buscarBtn.setAttribute("aria-expanded", "false");
    salirDeArchivos();
  }
  function verResultados() { $bqCtx.hidden = true; $bqLista.hidden = false; $bqEstado.hidden = false; }

  // ---- 📎 Fotos y archivos: lo que se intercambió con Sofi y los asesores (mismo alcance que la lupa). Tocar una
  // foto la amplía; un documento se abre; "Ver en el chat" muestra la conversación alrededor de ese archivo. ----
  const $archivosBtn = root.querySelector(".cabecera .archivos");
  let arDatos = null, arTab = "fotos", arUsada = false;
  const AR_EXT = { pdf: ["PDF", "pdf"], xls: ["XLS", "xls"], xlsx: ["XLS", "xls"], csv: ["CSV", "xls"], doc: ["DOC", "doc"], docx: ["DOC", "doc"] };
  function arQuien(a) {
    if (a.emisor_tipo === "usuario") return "Tú";
    if (a.emisor_tipo === "bot") return "Sofi";
    return a.asesor || "Asesor";
  }
  function salirDeArchivos() {
    $panelChat.classList.remove("viendo-archivos");
    $archivosBtn.setAttribute("aria-expanded", "false");
  }
  function abrirArchivos() {
    $panelChat.classList.add("buscando", "viendo-archivos");
    $buscarBtn.setAttribute("aria-expanded", "false");
    $archivosBtn.setAttribute("aria-expanded", "true");
    verResultados();
    $bqLista.innerHTML = "";
    if (!ws || ws.readyState !== WebSocket.OPEN) { $bqEstado.textContent = "Sin conexión en este momento. Intenta en unos segundos."; return; }
    $bqEstado.textContent = "Cargando tus archivos…";
    enviar({ type: "listar_archivos", payload: {} });
    if (!arUsada) { arUsada = true; medir("sofi_archivos_abiertos", {}); }
  }
  function mostrarArchivos(p) {
    if (!$panelChat.classList.contains("viendo-archivos")) return;
    arDatos = p || { archivos: [] };
    pintarArchivos();
  }
  function pintarArchivos() {
    if (!arDatos) return;
    verResultados();
    const todos = arDatos.archivos || [];
    const fotos = todos.filter((a) => esImagen(a.ruta));
    const docs = todos.filter((a) => !esImagen(a.ruta));
    $busq.querySelectorAll(".ar-tab").forEach((t) => {
      const n = t.dataset.tab === "fotos" ? fotos.length : docs.length;
      t.textContent = (t.dataset.tab === "fotos" ? "Fotos" : "Documentos") + (n ? ` (${n})` : "");
      t.setAttribute("aria-selected", String(t.dataset.tab === arTab));
    });
    const lista = arTab === "fotos" ? fotos : docs;
    const soloActual = arDatos.alcance === "actual" ? " Solo de esta conversación: verifica tu celular para ver también los de tus conversaciones anteriores." : "";
    $bqEstado.textContent = lista.length ? soloActual.trim()
      : `${arTab === "fotos" ? "Todavía no hay fotos" : "Todavía no hay documentos"} en tus conversaciones.${soloActual}`;
    $bqLista.innerHTML = "";
    // Agrupadas por mes, como en WhatsApp.
    let mesActual = "", contenedor = null;
    lista.forEach((a) => {
      const d = new Date(a.enviado_en);
      const mes = d.toLocaleDateString("es-PE", { month: "long", year: "numeric" });
      if (mes !== mesActual) {
        mesActual = mes;
        const g = document.createElement("div"); g.className = "ar-grupo"; g.textContent = mes;
        $bqLista.appendChild(g);
        contenedor = document.createElement("div");
        if (arTab === "fotos") contenedor.className = "ar-fotos";
        $bqLista.appendChild(contenedor);
      }
      const url = urlArchivoWidget(a.ruta, a.conversacion_id);
      const meta = `${bqEsc(arQuien(a))} · ${bqEsc(bqFecha(a.enviado_en))}${a.es_actual ? "" : a.campana ? " · " + bqEsc(a.campana) : ""}`;
      if (arTab === "fotos") {
        const b = document.createElement("button");
        b.type = "button"; b.className = "ar-foto"; b.title = `${a.nombre ? a.nombre + " · " : ""}${arQuien(a)} · ${bqFecha(a.enviado_en)}`;
        b.innerHTML = `<img loading="lazy" alt="Foto" src="${bqEsc(url)}"><span class="ar-quien">${bqEsc(arQuien(a))}</span>`;
        b.addEventListener("click", () => abrirLightbox(url));
        contenedor.appendChild(b);
        return;
      }
      const ext = (a.ruta.split(".").pop() || "").toLowerCase();
      const voz = esAudio(a.ruta);
      const [sigla, clase] = voz ? ["🎤", "voz"] : (AR_EXT[ext] || [ext.slice(0, 4).toUpperCase() || "ARCH", ""]);
      const fila = document.createElement("div");
      fila.className = "ar-doc";
      fila.innerHTML = `<div class="ar-ico ${clase}">${bqEsc(sigla)}</div>
        <div class="ar-txt"><div class="ar-nom">${voz ? "Nota de voz" : a.nombre ? bqEsc(a.nombre) : `Documento ${bqEsc(sigla)}`}</div>
          <div class="ar-meta">${meta}</div>${voz ? `<audio controls preload="none" src="${bqEsc(url)}"></audio>` : ""}</div>
        ${voz ? "" : `<a href="${bqEsc(url)}" target="_blank" rel="noopener">Abrir</a>`}
        <button type="button" class="ar-ver">Ver en el chat</button>`;
      fila.querySelector(".ar-ver").addEventListener("click", () => {
        $bqLista.hidden = true; $bqEstado.hidden = true; $bqCtx.hidden = false;
        $bqCtx.innerHTML = '<div class="bq-ctx-cab">Cargando la conversación…</div>';
        enviar({ type: "contexto_mensaje", payload: { id: a.id } });
      });
      contenedor.appendChild(fila);
    });
  }
  $busq.querySelectorAll(".ar-tab").forEach((t) => t.addEventListener("click", () => { arTab = t.dataset.tab; pintarArchivos(); }));
  $archivosBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    if ($panelChat.classList.contains("viendo-archivos")) cerrarBusqueda(); else abrirArchivos();
  });
  $busq.querySelector(".ar-cerrar").addEventListener("click", cerrarBusqueda);
  function bqBuscar() {
    const q = $bqInput.value.trim();
    if (q.length < 2) { bqUltima = ""; $bqLista.innerHTML = ""; $bqEstado.textContent = q ? "Escribe al menos 2 letras." : ""; return; }
    if (!ws || ws.readyState !== WebSocket.OPEN) { $bqEstado.textContent = "Sin conexión en este momento. Intenta en unos segundos."; return; }
    bqUltima = q;
    $bqEstado.textContent = "Buscando…";
    enviar({ type: "buscar_historial", payload: { q } });
  }
  function mostrarResultadosBusqueda(p) {
    if (!p || p.q !== bqUltima) return;   // llegó tarde: ya se escribió otra cosa
    verResultados();
    const lista = p.resultados || [];
    const soloActual = p.alcance === "actual" ? " Solo busqué en esta conversación: verifica tu celular para buscar también en las anteriores." : "";
    $bqEstado.textContent = lista.length
      ? `${lista.length}${lista.length >= 40 ? "+" : ""} ${lista.length === 1 ? "mensaje" : "mensajes"} con «${p.q}».${soloActual}`
      : `No encontré «${p.q}» en tus conversaciones.${soloActual}`;
    $bqLista.innerHTML = "";
    lista.forEach((r) => {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "bq-item";
      b.innerHTML = `<div class="bq-meta">${bqEsc(bqFecha(r.enviado_en))} · ${BQ_QUIEN[r.emisor_tipo] || ""}${r.es_actual ? " · esta conversación" : r.campana ? " · " + bqEsc(r.campana) : ""}</div>
        <div class="bq-frag">${bqResaltar(r.fragmento, p.q)}</div>`;
      b.addEventListener("click", () => {
        $bqLista.hidden = true; $bqEstado.hidden = true; $bqCtx.hidden = false;
        $bqCtx.innerHTML = '<div class="bq-ctx-cab">Cargando la conversación…</div>';
        enviar({ type: "contexto_mensaje", payload: { id: r.id } });
      });
      $bqLista.appendChild(b);
    });
  }
  function mostrarContextoBusqueda(p) {
    if ($bqCtx.hidden) return;
    if (!p || !p.ok) { $bqCtx.innerHTML = '<div class="bq-ctx-cab"><button type="button" class="bq-volver">← Resultados</button> No se pudo abrir ese mensaje.</div>'; }
    else {
      const titulo = p.es_actual ? "Esta conversación" : `Conversación del ${bqEsc(bqFecha(p.iniciado_en || p.mensajes[0]?.enviado_en || new Date()).split(" ")[0])}${p.campana ? " · " + bqEsc(p.campana) : ""}`;
      $bqCtx.innerHTML = `<div class="bq-ctx-cab"><button type="button" class="bq-volver">← Resultados</button><span>${titulo}</span></div>` +
        p.mensajes.map((m) => `<div class="bq-msg ${m.emisor_tipo === "usuario" ? "usuario" : ""}${m.id === p.objetivo ? " objetivo" : ""}" data-id="${m.id}">${
          m.contenido ? bqResaltar(m.contenido, $panelChat.classList.contains("viendo-archivos") ? "" : bqUltima) : "<i>Mensaje eliminado</i>"}<span class="bq-hora">${BQ_QUIEN[m.emisor_tipo] || ""} · ${bqEsc(bqFecha(m.enviado_en))}</span></div>`).join("");
      const obj = $bqCtx.querySelector(".bq-msg.objetivo");
      if (obj) setTimeout(() => obj.scrollIntoView({ block: "center" }), 30);
    }
    const volver = $bqCtx.querySelector(".bq-volver");
    if (volver) {
      if ($panelChat.classList.contains("viendo-archivos")) volver.textContent = "← Archivos";
      volver.addEventListener("click", () => {
        if ($panelChat.classList.contains("viendo-archivos")) { pintarArchivos(); return; }
        verResultados(); $bqInput.focus();
      });
    }
  }
  $buscarBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    if ($panelChat.classList.contains("buscando") && !$panelChat.classList.contains("viendo-archivos")) cerrarBusqueda();
    else abrirBusqueda();
  });
  $busq.querySelector(".bq-cerrar").addEventListener("click", cerrarBusqueda);
  $bqInput.addEventListener("input", () => { clearTimeout(bqTimer); bqTimer = setTimeout(bqBuscar, 350); });
  $bqInput.addEventListener("keydown", (e) => { if (e.key === "Enter") { clearTimeout(bqTimer); bqBuscar(); } });
  $busq.addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    e.stopPropagation();
    if (!$bqCtx.hidden) {
      if ($panelChat.classList.contains("viendo-archivos")) pintarArchivos(); else { verResultados(); $bqInput.focus(); }
    } else cerrarBusqueda();
  });

  const $infoGuardada = root.querySelector(".info-guardada");
  const GUARDADA_SEGUNDOS = 30;
  let temporizadorGuardada = null;
  let guardadaMostradaAlAbrir = false;
  function mostrarGuardada() {
    $guardada.classList.add("visible");
    $infoGuardada.classList.add("activo");
    clearTimeout(temporizadorGuardada);
    temporizadorGuardada = setTimeout(ocultarGuardada, GUARDADA_SEGUNDOS * 1000);
  }
  function ocultarGuardada() {
    clearTimeout(temporizadorGuardada);
    $guardada.classList.remove("visible");
    $infoGuardada.classList.remove("activo");
  }
  root.querySelector(".ocultar-guardada").onclick = ocultarGuardada;
  $infoGuardada.onclick = () => ($guardada.classList.contains("visible") ? ocultarGuardada() : mostrarGuardada());
  // Mientras el cliente tiene el cursor encima (p. ej. para tocar "Seguir en mi celular") no se oculta solo.
  $guardada.addEventListener("mouseenter", () => clearTimeout(temporizadorGuardada));

  function pedirQr() {
    $qrImg.style.display = "none";
    $qrRegenerar.style.display = "none";
    $qrEstado.textContent = "Generando código...";
    clearTimeout(temporizadorQr);
    enviar({ type: "generar_traspaso", payload: { url: window.location.origin + window.location.pathname } });
  }
  $abrirQr.onclick = () => { $qrPanel.classList.add("visible"); pedirQr(); };
  $qrRegenerar.onclick = pedirQr;

  // -----------------------------------------------------------------------
  // Avisos push en el sitio web (OPCIONAL). Solo se activa si el <script> del widget trae
  // data-push-sw="/sanitas-push-sw.js" y ese archivo está publicado en la raíz del sitio
  // (un service worker solo puede vivir en el mismo dominio que la página). Sin ese atributo
  // el widget se comporta exactamente igual que antes.
  // -----------------------------------------------------------------------
  const PUSH_SW = (script && script.dataset.pushSw) || "";
  const $activarAvisos = root.querySelector(".activar-avisos");
  (function avisosPush() {
    if (!PUSH_SW || !("serviceWorker" in navigator) || !("PushManager" in window) || !("Notification" in window)) return;
    let dispId = null;
    try { dispId = localStorage.getItem("sofi_dispositivo_id"); } catch (e) { return; }
    if (!dispId) {
      dispId = (crypto.randomUUID ? crypto.randomUUID() : "d" + Date.now().toString(36) + Math.random().toString(36).slice(2, 12));
      try { localStorage.setItem("sofi_dispositivo_id", dispId); } catch (e) { return; }
    }
    const token = () => { try { return localStorage.getItem(CLAVE_SESION) || null; } catch (e) { return null; } };
    const urlAbrir = () => window.location.origin + window.location.pathname + "?ac=1";
    const post = (ruta, cuerpo) => fetch(API_BASE + ruta, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(cuerpo) });
    const b64aU8 = (b64) => {
      const raw = atob((b64 + "=".repeat((4 - (b64.length % 4)) % 4)).replace(/-/g, "+").replace(/_/g, "/"));
      return Uint8Array.from([...raw].map((c) => c.charCodeAt(0)));
    };
    async function registro() {
      // El service worker del sitio recibe la dirección de la API (?api=) para mostrar el logo de Sanitas en el aviso.
      const swUrl = PUSH_SW + (PUSH_SW.includes("?") ? "&" : "?") + "api=" + encodeURIComponent(API_BASE);
      return (await navigator.serviceWorker.getRegistration(PUSH_SW)) || (await navigator.serviceWorker.register(swUrl));
    }
    async function suscribir() {
      const reg = await registro();
      await navigator.serviceWorker.ready;
      let sub = await reg.pushManager.getSubscription();
      if (!sub) {
        const k = await (await fetch(API_BASE + "/push/clave")).json();
        sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: b64aU8(k.clave) });
      }
      const r = await post("/push/suscribir", { dispositivo_id: dispId, sesion_token: token(), modo: "widget", suscripcion: sub.toJSON(), url_abrir: urlAbrir() });
      if (!r.ok) throw new Error("servidor");
    }
    async function revisar() {
      // Muestra el botón solo si el servidor ya tiene avisos habilitados y el cliente aún no los activó/bloqueó.
      if (Notification.permission === "denied") return;
      try {
        // Si el archivo del service worker aún no está publicado en el sitio, el botón no se muestra.
        const sw = await fetch(PUSH_SW, { method: "HEAD", cache: "no-store" });
        if (!sw.ok || !/javascript/i.test(sw.headers.get("content-type") || "")) return;
        if ((await fetch(API_BASE + "/push/clave")).ok === false) return;
        if (Notification.permission === "granted") {
          const reg = await navigator.serviceWorker.getRegistration(PUSH_SW);
          const sub = reg && (await reg.pushManager.getSubscription());
          if (sub) { suscribir().catch(() => {}); return; }   // ya activo: solo renueva y enlaza con la sesión
        }
        $activarAvisos.style.display = "";
      } catch (e) { /* sin red o sin avisos: el widget sigue normal */ }
    }
    $activarAvisos.onclick = async () => {
      $activarAvisos.disabled = true;
      try {
        const p = await Notification.requestPermission();
        if (p !== "granted") { post("/push/visita", { dispositivo_id: dispId, sesion_token: token(), modo: "widget", permiso: p }).catch(() => {}); $activarAvisos.style.display = "none"; return; }
        await suscribir();
        $activarAvisos.textContent = "🔔 Avisos activados ✓";
        setTimeout(() => { $activarAvisos.style.display = "none"; }, 2500);
      } catch (e) {
        $activarAvisos.textContent = "No se pudo activar";
        $activarAvisos.disabled = false;
      }
    };
    revisar();
  })();
  root.querySelector(".qr-cerrar").onclick = () => {
    $qrPanel.classList.remove("visible");
    clearTimeout(temporizadorQr);
  };
  const $textoInput = root.querySelector(".texto-input");
  const $enviarBtn = root.querySelector(".enviar");
  const $adjuntarBtn = root.querySelector(".adjuntar");
  const $adjuntarMenu = root.querySelector(".adjuntar-menu");
  const $archivoInputDocumento = root.querySelector(".archivo-input-documento");
  const $archivoInputFotos = root.querySelector(".archivo-input-fotos");
  const $archivoInputCamara = root.querySelector(".archivo-input-camara");
  const $pie = root.querySelector(".pie");
  const $grabacionIndicador = root.querySelector(".grabacion-indicador");
  const $grabacionCancelar = root.querySelector(".grabacion-cancelar");
  const $grabacionTiempo = root.querySelector(".grabacion-tiempo");
  const $lightboxOverlay = root.querySelector(".lightbox-overlay");
  const $lightboxImg = $lightboxOverlay.querySelector("img");
  const $lightboxCerrar = $lightboxOverlay.querySelector(".lightbox-cerrar");

  // ---- Emojis: selector en la caja de texto + reacciones rápidas por mensaje ----
  const EMOJIS_REACCION = ["👍", "❤️", "😂", "😮", "😢", "🙏"];
  const EMOJIS_COMUNES = ["😀","😃","😄","😁","😆","😅","😂","🤣","😊","🙂","😉","😍","🥰","😘","😋","😎",
    "🤗","🤔","😐","😮","😯","😢","😭","😔","😞","😟","😕","🙁","😣","😖","😩","😤",
    "😡","🙏","👍","👎","👌","✌️","🤝","👏","🙌","💪","👋","🤞","❤️","💙","💚","💛",
    "🧡","💜","🖤","💔","💯","✅","❌","⚠️","❗","❓","⭐","✨","🎉","🎂","🎁","🔔",
    "📞","📱","📧","📄","📎","📅","⏰","🕐","🏥","💊","🩺","🌡️","😷","🤒","🤕","🚑",
    "🩹","💉","🏠","🚗","☀️","🌙","🙋","🤷","🙇","😴","🤩","🥳"];
  const $emojiBtn = root.querySelector(".emoji-btn");
  const $emojiPanel = root.querySelector(".emoji-panel");
  EMOJIS_COMUNES.forEach((em) => {
    const b = document.createElement("button");
    b.type = "button";
    b.textContent = em;
    b.addEventListener("click", (e) => {
      e.stopPropagation();
      const ini = $textoInput.selectionStart != null ? $textoInput.selectionStart : $textoInput.value.length;
      const fin = $textoInput.selectionEnd != null ? $textoInput.selectionEnd : $textoInput.value.length;
      $textoInput.value = $textoInput.value.slice(0, ini) + em + $textoInput.value.slice(fin);
      const pos = ini + em.length;
      $textoInput.focus();
      $textoInput.setSelectionRange(pos, pos);
      // Para que el botón de enviar pase de micrófono a ➤ (escucha "input").
      $textoInput.dispatchEvent(new Event("input", { bubbles: true }));
    });
    $emojiPanel.appendChild(b);
  });
  $emojiBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    $emojiPanel.classList.toggle("abierto");
  });
  document.addEventListener("click", (e) => {
    if (!e.composedPath().includes($emojiPanel) && !e.composedPath().includes($emojiBtn)) {
      $emojiPanel.classList.remove("abierto");
    }
  });

  // Chips de reacciones debajo de la burbuja (reemplaza los que hubiera).
  function pintarReacciones(div, reacciones) {
    const previo = div.querySelector(".reacciones");
    if (previo) previo.remove();
    const usados = Object.entries(reacciones || {});
    if (!usados.length) return;
    const fila = document.createElement("div");
    fila.className = "reacciones";
    usados.forEach(([emoji, cantidad]) => {
      const chip = document.createElement("span");
      chip.className = "reaccion-chip";
      chip.textContent = cantidad > 1 ? `${emoji} ${cantidad}` : emoji;
      fila.appendChild(chip);
    });
    div.appendChild(fila);
    // El ⋯ y su menú siguen siendo lo último de la burbuja.
    const btn = div.querySelector(":scope > .msg-acciones");
    const menu = div.querySelector(":scope > .msg-menu");
    if (btn) div.appendChild(btn);
    if (menu) div.appendChild(menu);
  }

  function abrirLightbox(url) {
    lbReset();
    $lightboxImg.src = url;
    $lightboxOverlay.classList.add("abierto");
  }
  function cerrarLightbox() {
    $lightboxOverlay.classList.remove("abierto");
    $lightboxImg.src = "";
    lbReset();
  }

  // ---- Zoom de la imagen ampliada (igual que en la consola del asesor/supervisor) ----
  // Botones −/+ y 100%, rueda del mouse, pellizco con dos dedos, doble toque/clic, y arrastrar
  // para moverla cuando está ampliada.
  const LB_MIN = 0.5, LB_MAX = 6;
  let lbEsc = 1, lbX = 0, lbY = 0, lbMovio = false;
  const $lbPct = $lightboxOverlay.querySelector(".lb-pct");
  function lbAplicar() {
    $lightboxImg.style.transform = `translate(${lbX}px,${lbY}px) scale(${lbEsc})`;
    $lightboxImg.classList.toggle("zoom", lbEsc > 1);
    $lbPct.textContent = Math.round(lbEsc * 100) + "%";
  }
  function lbReset() { lbEsc = 1; lbX = 0; lbY = 0; lbAplicar(); }
  function lbZoom(nuevo) {
    lbEsc = Math.min(LB_MAX, Math.max(LB_MIN, nuevo));
    if (lbEsc <= 1) { lbX = 0; lbY = 0; }
    lbAplicar();
  }
  $lightboxOverlay.querySelector(".lb-mas").addEventListener("click", (e) => { e.stopPropagation(); lbZoom(lbEsc * 1.25); });
  $lightboxOverlay.querySelector(".lb-menos").addEventListener("click", (e) => { e.stopPropagation(); lbZoom(lbEsc / 1.25); });
  $lightboxOverlay.querySelector(".lb-reset").addEventListener("click", (e) => { e.stopPropagation(); lbReset(); });
  $lightboxOverlay.addEventListener("wheel", (e) => {
    if (!$lightboxOverlay.classList.contains("abierto")) return;
    e.preventDefault();
    lbZoom(lbEsc * (e.deltaY < 0 ? 1.15 : 1 / 1.15));
  }, { passive: false });
  (function () {
    const punt = new Map();
    let ini = null, distIni = 0, escIni = 1, ultimoToque = 0;
    $lightboxImg.addEventListener("pointerdown", (e) => {
      e.preventDefault();
      punt.set(e.pointerId, { x: e.clientX, y: e.clientY });
      lbMovio = false;
      try { $lightboxImg.setPointerCapture(e.pointerId); } catch (_) { /* nada */ }
      if (punt.size === 2) {
        const [a, b] = [...punt.values()];
        distIni = Math.hypot(a.x - b.x, a.y - b.y); escIni = lbEsc; ini = null;
      } else {
        ini = { x: e.clientX, y: e.clientY, bx: lbX, by: lbY };
      }
      if (lbEsc > 1) $lightboxImg.classList.add("arrastrando");
    });
    $lightboxImg.addEventListener("pointermove", (e) => {
      if (!punt.has(e.pointerId)) return;
      punt.set(e.pointerId, { x: e.clientX, y: e.clientY });
      if (punt.size === 2 && distIni) {
        const [a, b] = [...punt.values()];
        lbMovio = true;
        lbZoom(escIni * Math.hypot(a.x - b.x, a.y - b.y) / distIni);
      } else if (ini && lbEsc > 1) {
        const dx = e.clientX - ini.x, dy = e.clientY - ini.y;
        if (Math.abs(dx) + Math.abs(dy) > 3) lbMovio = true;
        lbX = ini.bx + dx; lbY = ini.by + dy; lbAplicar();
      }
    });
    const fin = (e) => {
      const eraUnSoloDedo = punt.size === 1;
      punt.delete(e.pointerId);
      $lightboxImg.classList.remove("arrastrando");
      if (punt.size < 2) distIni = 0;
      if (punt.size === 0) ini = null;
      // Doble toque / doble clic: amplía al 250% o vuelve al 100% (hecho a mano: en iPhone el
      // evento dblclick no llega con touch-action: none).
      if (e.type === "pointerup" && eraUnSoloDedo && !lbMovio) {
        const ahora = Date.now();
        if (ahora - ultimoToque < 300) { ultimoToque = 0; if (lbEsc > 1) lbReset(); else lbZoom(2.5); }
        else ultimoToque = ahora;
      }
      setTimeout(() => { lbMovio = false; }, 0);
    };
    $lightboxImg.addEventListener("pointerup", fin);
    $lightboxImg.addEventListener("pointercancel", fin);
  })();
  document.addEventListener("keydown", (e) => {
    if (!$lightboxOverlay.classList.contains("abierto")) return;
    if (e.key === "Escape") cerrarLightbox();
    else if (e.key === "+" || e.key === "=") lbZoom(lbEsc * 1.25);
    else if (e.key === "-" || e.key === "_") lbZoom(lbEsc / 1.25);
    else if (e.key === "0") lbReset();
  });
  $lightboxCerrar.addEventListener("click", cerrarLightbox);
  $lightboxOverlay.addEventListener("click", (e) => { if (e.target === $lightboxOverlay && !lbMovio) cerrarLightbox(); });

  let ws = null;
  let noLeidos = 0;
  let panelAbierto = false;
  let sesionTokenActual = "";
  let avisoUnion = "";   // texto a mostrar cuando se une a la conversación abierta (ver "cambiar_sesion")
  let conversacionIdActual = null;
  // El bot no puede procesar notas de voz (solo texto), así que el botón de
  // micrófono únicamente se habilita cuando la conversación ya está siendo
  // atendida por un asesor humano -- ver "asignado"/"en_cola"/"mensaje_bot"
  // /"conversacion_cerrada" en el switch del WebSocket, y actualizarIconoEnviar().
  let atendidoPorAsesor = false;
  let esperandoAsesor = false;     // en cola: al volver del reposo también se reconecta (para ver cuando lo asignan)

  function urlArchivoWidget(ruta, convId) {
    return `${API_BASE}/widget/archivo?conversacion_id=${encodeURIComponent(convId || conversacionIdActual)}`
      + `&ruta=${encodeURIComponent(ruta)}&sesion_token=${encodeURIComponent(sesionTokenActual)}`;
  }
  function esImagen(ruta) {
    return /\.(jpe?g|png|gif|webp|bmp)$/i.test(ruta || "");
  }
  function esAudio(ruta) {
    return /\.(webm|ogg|m4a|mp3|wav)$/i.test(ruta || "");
  }
  let intentosReconexion = 0;
  let reconectando = false;
  let cerradoManualmente = false;
  // ---------------------------------------------------------------------
  // Reposo: la conexión se suelta cuando el chat no se está usando (cerrado 5 min, o la pestaña en segundo plano
  // 3 min) y se vuelve a abrir sola al regresar. El servidor tiene un tope de conexiones simultáneas (Cloud Run,
  // una instancia): así no lo ocupan las pestañas olvidadas. Mientras tanto, si el asesor responde, al cliente le
  // llega el aviso push o el SMS, como cuando cierra la página. Al volver se recupera todo con el historial.
  // ---------------------------------------------------------------------
  const REPOSO_CERRADO_MS = 5 * 60 * 1000;
  const REPOSO_OCULTO_MS = 3 * 60 * 1000;
  let enReposo = false;
  let ultimoIdAntesDeReposo = 0;
  let timerReposo = null;
  function ultimoIdMensaje() {
    let max = 0;
    $cuerpo.querySelectorAll(".msg[data-id]").forEach((el) => { const n = Number(el.dataset.id) || 0; if (n > max) max = n; });
    return max;
  }
  function programarReposo() {
    clearTimeout(timerReposo);
    const oculta = document.visibilityState === "hidden";
    if (panelAbierto && !oculta) return;            // lo está usando
    timerReposo = setTimeout(soltarConexion, oculta ? REPOSO_OCULTO_MS : REPOSO_CERRADO_MS);
  }
  function soltarConexion() {
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    if (panelAbierto && document.visibilityState !== "hidden") return;
    // Nada a medias: mensajes sin confirmar, una subida o una nota de voz. Se reintenta más tarde.
    if (outbox.length || grabandoAudio || $adjuntarBtn.disabled) { programarReposo(); return; }
    enReposo = true;
    ultimoIdAntesDeReposo = ultimoIdMensaje();
    const viejo = ws;
    ws = null;
    conexionLista = false;
    try { viejo.close(1000, "reposo"); } catch (e) { /* ya cerrada */ }
  }
  let volviendoDeReposo = false;   // al reconectar no se repiten los avisos "En cola" / "Te está atendiendo…"
  function salirDeReposo() {
    clearTimeout(timerReposo);
    if (!enReposo) return;
    enReposo = false;
    volviendoDeReposo = true;
    intentosReconexion = 0;
    if (!ws && !cerradoManualmente && !movidoAOtroDispositivo) conectar();
  }

  // Textos/sonido parametrizables desde /editor (configuracion_global) — se
  // usa un valor por defecto mientras llega la respuesta, o si el fetch falla.
  let textoEsperaSubida = "Espere un momento por favor !!!";
  let audioNotificacion = null; // se crea solo si hay una URL configurada
  fetch(`${API_BASE}/widget/textos`)
    .then((r) => (r.ok ? r.json() : null))
    .then((data) => {
      if (!data) { console.warn("[webchat] /widget/textos no respondió OK"); return; }
      if (data.mensaje_subiendo_archivo) textoEsperaSubida = data.mensaje_subiendo_archivo;
      if (data.teaser) setTimeout(() => iniciarTeaser(data.teaser), 0);
      if (Array.isArray(data.whatsapp_a_webchat)) desviosWhatsapp = data.whatsapp_a_webchat;
      if (data.titulo_widget) {
        const $titulo = root.querySelector(".titulo");
        if ($titulo) $titulo.textContent = data.titulo_widget;
      }
      if (data.sonido_notificacion_widget) {
        const url = /^https?:\/\//i.test(data.sonido_notificacion_widget)
          ? data.sonido_notificacion_widget
          : `${API_BASE}${data.sonido_notificacion_widget}`;
        console.debug("[webchat] cargando sonido de notificación:", url);
        const audio = new Audio(url);
        audio.preload = "auto";
        // Si la URL configurada no carga (borrada, mal escrita, etc.), no
        // rompe nada — simplemente se sigue usando el tono sintetizado.
        audio.addEventListener("error", () => {
          console.warn("[webchat] no se pudo cargar el sonido configurado, usando el tono genérico:", url, audio.error);
          audioNotificacion = null;
        }, { once: true });
        audio.addEventListener("canplaythrough", () => console.debug("[webchat] sonido de notificación listo:", url), { once: true });
        audioNotificacion = audio;
      } else {
        console.debug("[webchat] sin sonido_notificacion_widget configurado, se usará el tono genérico");
      }
    })
    .catch((e) => console.warn("[webchat] fallo al pedir /widget/textos:", e));

  function siguienteEsperaReconexion() {
    // 1s, 2s, 4s, 8s, ... con tope de 20s
    return Math.min(1000 * Math.pow(2, intentosReconexion), 20000);
  }

  // ---------------------------------------------------------------------
  // Aviso de mensaje nuevo cuando la persona no está mirando la pestaña
  // (cambió de pantalla, minimizó, o está en otra pestaña): sonido +
  // parpadeo del título de la página, igual que WhatsApp Web.
  // ---------------------------------------------------------------------
  const tituloOriginalPagina = document.title;
  let intervaloParpadeoTitulo = null;
  let audioCtxWidget = null;
  let audioWidgetHabilitado = false;

  function inicializarAudioWidget() {
    try {
      if (!audioCtxWidget) audioCtxWidget = new (window.AudioContext || window.webkitAudioContext)();
      if (audioCtxWidget.state === "suspended") audioCtxWidget.resume();
      audioWidgetHabilitado = true;
    } catch (e) { /* navegador sin soporte de Web Audio — sin aviso sonoro */ }
  }
  // El navegador exige un gesto real del usuario para permitir sonido — se
  // engancha al primer clic en la burbuja o al primer envío de mensaje.
  $burbuja.addEventListener("click", inicializarAudioWidget, { once: true });
  $enviarBtn.addEventListener("click", inicializarAudioWidget, { once: true });

  function reproducirAvisoMensajeNuevo() {
    if (!audioWidgetHabilitado) return;

    // Si hay un audio configurado en /editor (ej. el "Sánitas" con voz), se
    // usa ese en vez del tono sintetizado.
    if (audioNotificacion) {
      try {
        audioNotificacion.currentTime = 0;
        audioNotificacion.play().catch((e) => console.warn("[webchat] play() del sonido configurado fue bloqueado/falló:", e));
        return;
      } catch (e) { console.warn("[webchat] error reproduciendo el sonido configurado, usando tono genérico:", e); }
    }

    if (!audioCtxWidget) return;
    try {
      if (audioCtxWidget.state === "suspended") audioCtxWidget.resume();
      const ahora = audioCtxWidget.currentTime;
      // Patrón "ding-dong" repetido dos veces, más fuerte y con un timbre
      // (triangle) más presente que el tono anterior (sine), para que no
      // pase desapercibido incluso con el volumen del sistema bajo.
      const notas = [
        [988, ahora],
        [740, ahora + 0.17],
        [988, ahora + 0.5],
        [740, ahora + 0.67],
      ];
      notas.forEach(([frecuencia, inicio]) => {
        const osc = audioCtxWidget.createOscillator();
        const gain = audioCtxWidget.createGain();
        osc.type = "triangle";
        osc.frequency.value = frecuencia;
        gain.gain.setValueAtTime(0, inicio);
        gain.gain.linearRampToValueAtTime(0.4, inicio + 0.02);
        gain.gain.exponentialRampToValueAtTime(0.001, inicio + 0.32);
        osc.connect(gain).connect(audioCtxWidget.destination);
        osc.start(inicio);
        osc.stop(inicio + 0.34);
      });
    } catch (e) { /* si algo falla, no interrumpe el flujo normal */ }
  }

  function pestanaEnPrimerPlano() {
    return document.visibilityState === "visible" && document.hasFocus();
  }

  // ¿La persona está viendo el chat? (pestaña visible + panel abierto). Solo así una respuesta cuenta como
  // leída (✓✓ azul para el asesor). Si no la lee, el servidor la avisa por push y, a los 3 min, por SMS.
  function clienteViendoChat() {
    return panelAbierto && document.visibilityState === "visible";
  }
  function marcarLeidoSiLoVe() {
    if (clienteViendoChat()) enviar({ type: "marcar_leido", payload: {} });
  }
  let ultimaVisibilidadInformada = null;
  function reportarVisibilidad() {
    const visible = clienteViendoChat();
    if (visible === ultimaVisibilidadInformada || !ws || ws.readyState !== WebSocket.OPEN) return;
    ultimaVisibilidadInformada = visible;
    enviar({ type: "visibilidad", payload: { visible } });
  }
  document.addEventListener("visibilitychange", () => {
    reportarVisibilidad();
    if (document.visibilityState === "visible") {
      marcarLeidoSiLoVe();
      // Al volver: si tenía el chat abierto o lo atiende un asesor, se reconecta (con el globo de no leídos al día).
      if (enReposo && (panelAbierto || atendidoPorAsesor || esperandoAsesor)) salirDeReposo();
      if (!panelAbierto) programarReposo(); else clearTimeout(timerReposo);
    } else {
      programarReposo();
    }
  });
  window.addEventListener("pagehide", () => { ultimaVisibilidadInformada = null; reportarVisibilidad(); });

  // El navegador solo deja sonar audio después de un toque de la persona. Antes se pedía solo en la burbuja y el
  // botón enviar: quien entraba por el SMS (el chat se abre solo), tocaba opciones del bot o enviaba con Enter
  // quedaba sin sonido. Ahora cualquier toque o tecla dentro del chat lo habilita (y "despierta" el audio propio).
  let audioPropioDesbloqueado = false;
  function desbloquearSonido() {
    inicializarAudioWidget();
    if (audioNotificacion && !audioPropioDesbloqueado) {
      audioPropioDesbloqueado = true;
      try {
        audioNotificacion.muted = true;
        const pr = audioNotificacion.play();
        const fin = () => { try { audioNotificacion.pause(); audioNotificacion.currentTime = 0; } catch (e) { /* nada */ } audioNotificacion.muted = false; };
        if (pr && pr.then) pr.then(fin).catch(() => { audioNotificacion.muted = false; audioPropioDesbloqueado = false; });
        else fin();
      } catch (e) { audioNotificacion.muted = false; audioPropioDesbloqueado = false; }
    }
  }
  ["pointerdown", "keydown", "touchstart"].forEach((ev) => root.addEventListener(ev, desbloquearSonido, { capture: true, passive: true }));

  function vibrarAviso() {
    try { if (navigator.vibrate) navigator.vibrate([180, 90, 180]); } catch (e) { /* no soportado */ }
  }

  function iniciarParpadeoTitulo() {
    if (intervaloParpadeoTitulo) return;
    let mostrandoAviso = false;
    intervaloParpadeoTitulo = setInterval(() => {
      document.title = mostrandoAviso ? tituloOriginalPagina : "💬 Nuevo mensaje";
      mostrandoAviso = !mostrandoAviso;
    }, 1000);
  }

  function detenerParpadeoTitulo() {
    if (intervaloParpadeoTitulo) {
      clearInterval(intervaloParpadeoTitulo);
      intervaloParpadeoTitulo = null;
      document.title = tituloOriginalPagina;
    }
  }

  function avisarMensajeNuevoSiNoMiraPantalla() {
    if (pestanaEnPrimerPlano() && panelAbierto) return;   // lo está viendo
    reproducirAvisoMensajeNuevo();
    vibrarAviso();
    if (!pestanaEnPrimerPlano()) iniciarParpadeoTitulo();
  }

  document.addEventListener("visibilitychange", () => { if (pestanaEnPrimerPlano()) detenerParpadeoTitulo(); });
  window.addEventListener("focus", () => { if (pestanaEnPrimerPlano()) detenerParpadeoTitulo(); });

  // ---------------------------------------------------------------------
  // Abrir / cerrar
  // ---------------------------------------------------------------------
  // De dónde abre el chat la persona (métrica del dashboard). Por defecto
  // es un clic en la burbuja; los enlaces de SMS lo cambian antes de abrir.
  let origenApertura = "burbuja";
  let modoEncuestaSms = null;   // código del enlace ?es= del SMS de encuesta (mientras se muestra solo la encuesta)
  let sesionEncuestaSms = null;

  // Medición (GTM): eventos al dataLayer. Si la página no tiene GTM no pasa nada.
  function medir(evento, datos) {
    try { (window.dataLayer = window.dataLayer || []).push(Object.assign({ event: evento }, datos || {})); } catch (e) { /* nada */ }
  }
  const CLAVE_CHAT_ABIERTO = "sofi_webchat_abierto";

  function abrirPanel() {
    try { sessionStorage.setItem(CLAVE_CHAT_ABIERTO, "1"); } catch (e) { /* sin almacenamiento */ }
    try { ocultarTeaser(); } catch (e) { /* el teaser todavía no existe */ }
    panelAbierto = true;
    $panel.classList.add("abierto");
    $burbuja.classList.add("oculta");
    noLeidos = 0;
    actualizarBadge();
    if (modoEncuestaSms) { scrollAlFinal(); return; }   // solo la encuesta del SMS: sin conversación hasta que quiera escribir
    clearTimeout(timerReposo);
    if (enReposo) { salirDeReposo(); }
    else if (!ws) conectar();
    else { marcarLeidoSiLoVe(); reportarVisibilidad(); }
    scrollAlFinal();
    revisarHistorialPrevio(700);
  }
  function cerrarPanel() {
    panelAbierto = false;
    programarReposo();
    $panel.classList.remove("abierto");
    $burbuja.classList.remove("oculta");
    reportarVisibilidad();
  }
  $burbuja.addEventListener("click", () => {
    if (panelAbierto) { cerrarPanel(); return; }
    medir("webchat_opened", { source: "widget_marketing" });
    abrirPanel();
  });

  // ---------------------------------------------------------------------
  // Intención inicial: abrir el chat ya en una opción del menú (teaser, enlaces del portal, ?intent=).
  // El servidor la aplica solo si la conversación está en el menú inicial; si el cliente tenía una
  // conversación en curso, se ignora y se retoma donde estaba.
  // ---------------------------------------------------------------------
  const INTENCIONES = {
    entrega_medicamentos: "Entrega de medicamentos",
    compra_sctr: "Compra de SCTR",
    consultas_generales: "Consultas generales",
    contratar_eps: "Contratar una EPS",
    programas_salud: "Programas de Salud (Inscripción)",
  };
  let intencionPendiente = null;
  const etiquetasIntencion = Object.assign({}, INTENCIONES);
  function solicitarIntencion(intencion) {
    if (!intencion || !INTENCIONES[intencion]) return;
    if (ws && ws.readyState === WebSocket.OPEN && conversacionIdActual && conexionLista) {
      enviar({ type: "iniciar_intencion", payload: { intent: intencion } });
    } else {
      intencionPendiente = intencion;   // se envía al recibir "sesion_iniciada"
    }
  }
  function abrirConFuente(fuente, origen, intencion) {
    if (!panelAbierto) {
      if (!ws) origenApertura = origen;   // el origen se registra en la primera conexión
      medir("webchat_opened", { source: fuente });
      abrirPanel();
    }
    if (intencion) solicitarIntencion(intencion);
  }

  // Enlaces del portal: cualquier elemento con data-sofi-abrir (opcional data-sofi-intent) o un enlace a #chat-sofi.
  document.addEventListener("click", (e) => {
    const el = e.target && e.target.closest && e.target.closest("[data-sofi-abrir], a[href$='#chat-sofi']");
    if (!el) return;
    e.preventDefault();
    const intencion = el.getAttribute("data-sofi-intent");
    abrirConFuente("menu", "menu_portal", INTENCIONES[intencion] ? intencion : null);
  }, true);
  if (window.location.hash === "#chat-sofi") setTimeout(() => abrirConFuente("menu", "menu_portal", null), 300);

  // Botones de WhatsApp del sitio (p. ej. "Cotiza EPS") que deben abrir el webchat en vez de WhatsApp. La lista
  // ("número | intención") se edita en el Editor > Mensajes automáticos > whatsapp_a_webchat y llega con
  // /widget/textos; vacía, todos los botones siguen yendo a WhatsApp. El botón del portal no se toca.
  let desviosWhatsapp = [];
  function numeroDeEnlaceWhatsapp(href) {
    let u;
    try { u = new URL(href, window.location.href); } catch (e) { return null; }
    const host = u.hostname.replace(/^www\./, "");
    let numero = null;
    if (u.protocol === "whatsapp:" || host === "api.whatsapp.com" || host === "web.whatsapp.com") {
      numero = u.searchParams.get("phone");
    } else if (host === "wa.me") {
      numero = u.pathname.split("/")[1] || null;
    }
    return numero ? numero.replace(/\D/g, "") : null;
  }
  document.addEventListener("click", (e) => {
    if (!desviosWhatsapp.length || e.defaultPrevented) return;
    const a = e.target && e.target.closest && e.target.closest("a[href]");
    if (!a || (a.getRootNode && a.getRootNode() !== document)) return;
    const numero = numeroDeEnlaceWhatsapp(a.getAttribute("href"));
    if (!numero) return;
    const regla = desviosWhatsapp.find((r) => r && r.prefijo && numero.startsWith(String(r.prefijo)));
    if (!regla) return;
    e.preventDefault();
    e.stopPropagation();
    medir("sofi_whatsapp_redirigido", { intent: regla.intencion || null });
    abrirConFuente("whatsapp", "boton_whatsapp", INTENCIONES[regla.intencion] ? regla.intencion : null);
  }, true);
  $cerrar.addEventListener("click", cerrarPanel);

  // -----------------------------------------------------------------------
  // Enlace directo (SMS saliente que manda un asesor/supervisor, o la
  // invitación inicial tras una cita):
  //   ?wcs=<sesion_token>  -> "vuelve a tu conversación" (ya existe una
  //                           sesión) — la guardamos como sesión activa
  //                           (misma clave que usa conectar()).
  //   ?ac=1                -> invitación nueva, sin conversación previa —
  //                           solo abre el panel para que el paciente
  //                           empiece a escribir (conectar() crea la sesión
  //                           nueva como en cualquier visita normal).
  //                           ("ac" = "abrir chat"; nombre corto a propósito
  //                           porque este link va en un SMS, con poco espacio).
  // En ambos casos se abre el panel solo, sin que el usuario tenga que
  // buscar la burbuja, y se limpia el parámetro de la URL para que no quede
  // visible ni reusable desde el historial del navegador.
  // -----------------------------------------------------------------------
  try {
    const params = new URLSearchParams(window.location.search);
    const tokenEnlace = params.get("wcs");
    const abrirDesdeInvitacion = params.get("ac") === "1";
    if (abrirDesdeInvitacion) origenApertura = "invitacion_sms";
    else if (tokenEnlace) origenApertura = "enlace_sms";
    const codigoTraspaso = params.get("wct");
    const tokenArchivoSms = params.get("af");   // enlace único de un archivo que nos envió un asesor/supervisor por SMS
    if (tokenArchivoSms) origenApertura = "enlace_sms";
    const codigoEncuestaSms = params.get("es");  // SMS de encuesta: abre solo la encuesta, sin iniciar conversación
    const tokenDirecto = params.get("ad");      // enlace directo a una campaña/asesor, enviado por SMS desde el panel
    if (tokenDirecto) origenApertura = "enlace_directo";
    if (tokenEnlace) {
      localStorage.setItem(CLAVE_SESION, tokenEnlace);
    }
    if (codigoTraspaso) {
      // Llegó escaneando el QR: canjea el código (un solo uso) por la sesión de la
      // conversación y abre el chat ya con ella.
      origenApertura = "traspaso_qr";
      fetch(`${API_BASE}/widget/traspaso/canjear`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ codigo: codigoTraspaso }),
      }).then((r) => (r.ok ? r.json() : Promise.reject(r.status)))
        .then((d) => { localStorage.setItem(CLAVE_SESION, d.sesion_token); abrirPanel(); })
        .catch(() => {
          abrirPanel();
          setTimeout(() => agregarMensaje(
            "⚠️ Ese código QR venció o ya se usó. Genera uno nuevo desde tu computadora (📱 Seguir en mi celular).",
            "sistema"), 1500);
        });
    }
    if (tokenArchivoSms) {
      // Canjea el enlace (un solo uso) por la sesión del celular al que se envió el archivo y abre el chat:
      // el servidor pone el archivo en la conversación apenas se conecta.
      fetch(`${API_BASE}/widget/archivo-enlace/canjear`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token: tokenArchivoSms, sesion_token: localStorage.getItem(CLAVE_SESION) || null }),
      }).then((r) => (r.ok ? r.json() : Promise.reject(r.status)))
        .then((d) => { localStorage.setItem(CLAVE_SESION, d.sesion_token); abrirPanel(); })
        .catch(() => {
          abrirPanel();
          setTimeout(() => agregarMensaje(
            "⚠️ Ese enlace venció o ya se usó. Escríbenos por aquí y te ayudamos a recibir el archivo.",
            "sistema"), 1500);
        });
    }
    if (tokenDirecto) {
      // Canjea el enlace (un solo uso) por la sesión del celular que lo recibió; al conectarse el chat el servidor
      // lo deriva a la campaña/asesor elegido (o le muestra el mensaje de fuera de horario).
      fetch(`${API_BASE}/widget/enlace-directo/canjear`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token: tokenDirecto, sesion_token: localStorage.getItem(CLAVE_SESION) || null }),
      }).then((r) => (r.ok ? r.json() : Promise.reject(r.status)))
        .then((d) => { localStorage.setItem(CLAVE_SESION, d.sesion_token); abrirPanel(); })
        .catch(() => {
          abrirPanel();
          setTimeout(() => agregarMensaje(
            "⚠️ Ese enlace venció o ya se usó. Escríbenos por aquí y te ayudamos.",
            "sistema"), 1500);
        });
    }
    const intencionUrl = params.get("intent");
    if (intencionUrl && INTENCIONES[intencionUrl] && !tokenEnlace && !codigoTraspaso && !tokenArchivoSms && !tokenDirecto) {
      if (!abrirDesdeInvitacion) origenApertura = "enlace_intencion";
      intencionPendiente = intencionUrl;
      params.delete("intent");
      medir("webchat_opened", { source: "enlace" });
      if (!abrirDesdeInvitacion) {
        const resto0 = params.toString();
        window.history.replaceState({}, "", window.location.pathname + (resto0 ? "?" + resto0 : "") + window.location.hash);
        setTimeout(abrirPanel, 300);
      }
    }
    if (codigoEncuestaSms && !tokenEnlace && !codigoTraspaso && !tokenArchivoSms && !tokenDirecto) {
      modoEncuestaSms = codigoEncuestaSms;
      params.delete("es");
      const resto1 = params.toString();
      window.history.replaceState({}, "", window.location.pathname + (resto1 ? "?" + resto1 : "") + window.location.hash);
      $panel.classList.add("modo-encuesta");
      $estadoTexto.textContent = "Encuesta de satisfacción";
      setTimeout(() => { abrirPanel(); cargarEncuestaSms(); }, 300);
    }
    if (tokenEnlace || abrirDesdeInvitacion || codigoTraspaso || tokenArchivoSms || tokenDirecto) {
      params.delete("ad");
      params.delete("wcs");
      params.delete("wct");
      params.delete("ac");
      params.delete("af");
      const resto = params.toString();
      const nuevaUrl = window.location.pathname + (resto ? "?" + resto : "") + window.location.hash;
      window.history.replaceState({}, "", nuevaUrl);
      if (!codigoTraspaso && !tokenArchivoSms && !tokenDirecto) setTimeout(abrirPanel, 300);
    }
  } catch (e) {
    // localStorage bloqueado (modo privado estricto) o URL no soportada —
    // no rompe el widget normal, simplemente no hace el auto-open.
  }

  function actualizarBadge() {
    if (noLeidos > 0) {
      $badge.textContent = noLeidos > 9 ? "9+" : String(noLeidos);
      $badge.style.display = "flex";
    } else {
      $badge.style.display = "none";
    }
  }

  // ---------------------------------------------------------------------
  // Render de mensajes
  // ---------------------------------------------------------------------
  let scrollPendiente = false;
  let pegadoAlFinal = true;   // ver mantenerAbajo()
  let bajandoHasta = 0;       // mientras dura el scroll suave hacia abajo, no cuenta como "subió a leer"
  let mensajesSinVer = 0;
  const $nmCuenta = $nuevoMensaje.querySelector(".nm-cuenta");
  let checksPendientesRecibido = []; // FIFO: el orden de llegada de las confirmaciones coincide con el de envío
  let divsPendientesId = []; // FIFO paralelo: le asigna a cada burbuja propia su "id" real de la base de datos en cuanto el servidor confirma, para poder editarla/responderla/eliminarla después
  function scrollAlFinal() {
    // Si ya hay uno programado, no dupliques — deja que se resuelva UNA sola vez,
    // en el siguiente frame, cuando todo lo que se agregó en esta tanda (mensaje
    // + botones, por ejemplo) ya esté en el DOM. Interrumpir un scroll suave a
    // medio camino con otro es lo que lo dejaba cortado antes de llegar al final.
    if (scrollPendiente) return;
    scrollPendiente = true;
    pegadoAlFinal = true;
    bajandoHasta = Date.now() + 700;
    requestAnimationFrame(() => {
      scrollPendiente = false;
      $cuerpo.scrollTop = $cuerpo.scrollHeight;
    });
    ocultarIndicadorNuevoMensaje();
  }
  // "Pegado al final" (como WhatsApp): mientras la persona esté viendo lo último, todo lo que cambie de alto
  // (una foto que termina de cargar, los botones del bot, el teclado del celular que se abre o cierra) la mantiene
  // abajo. Si subió a leer algo anterior, no se la mueve: aparece el botón para bajar.
  function mantenerAbajo() {
    if (!pegadoAlFinal) return;
    bajandoHasta = Date.now() + 300;   // no es un scroll de la persona: sin fecha flotante
    $cuerpo.scrollTop = $cuerpo.scrollHeight;
  }
  if (window.ResizeObserver) {
    const ro = new ResizeObserver(() => mantenerAbajo());
    ro.observe($cuerpo);
    new MutationObserver((cambios) => cambios.forEach((c) => c.addedNodes.forEach((n) => {
      if (n.nodeType === 1) ro.observe(n);
    }))).observe($cuerpo, { childList: true });
  }
  if (window.visualViewport) window.visualViewport.addEventListener("resize", () => requestAnimationFrame(mantenerAbajo));
  $cuerpo.addEventListener("load", (e) => { if (e.target && e.target.tagName === "IMG") mantenerAbajo(); }, true);

  // Umbral de "está viendo el final del chat" — si el usuario se desplazó
  // más arriba que esto (revisando mensajes viejos), un mensaje nuevo no lo
  // debe arrastrar de un jalón hasta abajo; en cambio se le avisa con la
  // flechita "Mensaje nuevo ⬇️" para que decida cuándo bajar.
  function estaCercaDelFinal() {
    return $cuerpo.scrollHeight - $cuerpo.scrollTop - $cuerpo.clientHeight < 80;
  }
  function mostrarIndicadorNuevoMensaje(nuevo) {
    if (nuevo) mensajesSinVer++;
    $nmCuenta.textContent = mensajesSinVer > 99 ? "99+" : String(mensajesSinVer);
    $nmCuenta.classList.toggle("con", mensajesSinVer > 0);
    $nuevoMensaje.setAttribute("aria-label", mensajesSinVer ? `Ir al último mensaje (${mensajesSinVer} nuevos)` : "Ir al último mensaje");
    $nuevoMensaje.classList.add("visible");
  }
  function ocultarIndicadorNuevoMensaje() {
    mensajesSinVer = 0;
    $nmCuenta.classList.remove("con");
    $nuevoMensaje.classList.remove("visible");
  }
  $cuerpo.addEventListener("scroll", () => {
    // Lejos del final (más de media pantalla), el botón para bajar siempre está a mano.
    if (Date.now() < bajandoHasta && !estaCercaDelFinal()) return;
    pegadoAlFinal = estaCercaDelFinal();
    if (pegadoAlFinal) ocultarIndicadorNuevoMensaje();
    else if ($cuerpo.scrollHeight - $cuerpo.scrollTop - $cuerpo.clientHeight > Math.max(160, $cuerpo.clientHeight * 0.5)) mostrarIndicadorNuevoMensaje(false);
    if ($cuerpo.scrollTop < 80) pedirHistorialPrevio();
  }, { passive: true });

  // ---------------------------------------------------------------------
  // Conversaciones pasadas (hasta 3 meses): al subir el scroll hasta el inicio se cargan
  // en bloques, de la más reciente hacia atrás. Solo si el celular está verificado
  // (el servidor decide); son de solo lectura.
  // ---------------------------------------------------------------------
  let previoCursor = null;     // id del mensaje más antiguo ya cargado
  let previoFin = false;       // no hay más (o no está disponible)
  let previoCargando = false;
  let previoCargados = 0;
  let previoAutoSeguidos = 0;
  let previoTimer = null;
  let sepPorConv = {};

  function resetPrevio() {
    previoCursor = null; previoFin = false; previoCargando = false; previoCargados = 0;
    previoAutoSeguidos = 0; sepPorConv = {};
    if (previoTimer) { clearTimeout(previoTimer); previoTimer = null; }
  }
  function pedirHistorialPrevio() {
    if (previoFin || previoCargando || !ws || ws.readyState !== WebSocket.OPEN) return;
    previoCargando = true;
    if (!$cuerpo.querySelector(".cargando-previo")) {
      const ind = document.createElement("div");
      ind.className = "cargando-previo";
      ind.textContent = "Cargando conversaciones anteriores…";
      $cuerpo.insertBefore(ind, $cuerpo.firstChild);
    }
    enviar({ type: "cargar_historial_previo", payload: { antes_de: previoCursor } });
  }
  // Si lo que hay en pantalla no alcanza para hacer scroll, se carga solo lo anterior.
  function revisarHistorialPrevio(ms) {
    if (previoTimer) clearTimeout(previoTimer);
    previoTimer = setTimeout(() => {
      previoTimer = null;
      if (panelAbierto && !previoFin && !previoCargando && $cuerpo.scrollHeight <= $cuerpo.clientHeight + 4) {
        pedirHistorialPrevio();
      }
    }, ms || 400);
  }
  function crearSeparadorConv(convId, info) {
    if (sepPorConv[convId]) sepPorConv[convId].remove();
    const sep = document.createElement("div");
    sep.className = "sep-hist";
    const t = document.createElement("span");
    // La fecha ya la muestra el separador del día; aquí, de qué fue esa conversación.
    const partes = ["Conversación anterior"];
    if (info && info.campana) partes.push(info.campana);
    t.textContent = partes.filter(Boolean).join(" · ");
    sep.appendChild(t);
    sepPorConv[convId] = sep;
    return sep;
  }
  function crearMensajePrevio(m) {
    const tipo = m.emisor_tipo === "usuario" ? "usuario" : m.emisor_tipo === "sistema" ? "sistema" : "bot";
    const div = document.createElement("div");
    div.className = "msg previo " + tipo;
    div.dataset.enviado = String(m.enviado_en ? new Date(m.enviado_en).getTime() : 0);
    if (m.eliminado_en) {
      div.classList.add("eliminado");
      const sp = document.createElement("span");
      sp.className = "texto-mensaje";
      sp.textContent = "🚫 Este mensaje se eliminó";
      div.appendChild(sp);
    } else if (m.tipo_contenido === "archivo") {
      if (m.archivo_disponible) {
        const url = urlArchivoWidget(m.contenido, m.conversacion_id);
        if (esImagen(m.contenido)) {
          const img = document.createElement("img");
          img.src = url; img.className = "msg-imagen"; img.loading = "lazy";
          img.addEventListener("click", () => abrirLightbox(url));
          div.appendChild(img);
        } else if (esAudio(m.contenido)) {
          const audio = document.createElement("audio");
          audio.controls = true; audio.preload = "none"; audio.src = url;
          audio.style.cssText = "max-width:230px;width:100%;";
          div.appendChild(audio);
        } else {
          const a = document.createElement("a");
          a.href = url; a.target = "_blank"; a.rel = "noopener noreferrer";
          a.textContent = "📎 Ver archivo enviado"; a.style.color = "inherit";
          div.appendChild(a);
        }
      } else {
        const sp = document.createElement("span");
        sp.className = "texto-mensaje archivo-no-disponible";
        sp.textContent = "📎 Aquí había un archivo, pero ya no está disponible.";
        div.appendChild(sp);
      }
    } else {
      const sp = document.createElement("span");
      sp.className = "texto-mensaje";
      sp.innerHTML = formatearTexto(m.contenido);
      div.appendChild(sp);
    }
    if (tipo !== "sistema") {
      if (m.editado_en && !m.eliminado_en) {
        const tag = document.createElement("span");
        tag.className = "editado-tag"; tag.textContent = "(editado)";
        div.appendChild(tag);
      }
      const hora = document.createElement("span");
      hora.className = "hora";
      hora.textContent = formatearHora(m.enviado_en);
      div.appendChild(hora);
    }
    return div;
  }
  function mostrarHistorialPrevio(p) {
    previoCargando = false;
    // Se mide ANTES de quitar el "Cargando…", para que ese hueco también cuente al conservar la posición.
    const estabaAbajo = estaCercaDelFinal();
    const alturaAntes = $cuerpo.scrollHeight, topAntes = $cuerpo.scrollTop;
    const ind = $cuerpo.querySelector(".cargando-previo");
    if (ind) ind.remove();
    const msgs = (p && p.mensajes) || [];
    if (!p || !p.disponible || !msgs.length) { previoFin = true; return; }

    const frag = document.createDocumentFragment();
    let convPrev = null;
    msgs.forEach((m) => {
      if (m.conversacion_id !== convPrev) {
        convPrev = m.conversacion_id;
        frag.appendChild(crearSeparadorConv(m.conversacion_id, (p.conversaciones || {})[String(m.conversacion_id)]));
      }
      frag.appendChild(crearMensajePrevio(m));
    });
    if (previoCargados === 0) {  // primer bloque: marca dónde empieza la conversación actual
      const act = document.createElement("div");
      act.className = "sep-actual";
      const t = document.createElement("span");
      t.textContent = "Conversación actual";
      act.appendChild(t);
      frag.appendChild(act);
    }
    const finViejo = $cuerpo.querySelector(".sep-fin");
    if (finViejo) finViejo.remove();
    if (!p.hay_mas) {
      const fin = document.createElement("div");
      fin.className = "sep-fin";
      fin.textContent = "Aquí empieza tu historial (últimos 3 meses)";
      frag.insertBefore(fin, frag.firstChild);
    }
    $cuerpo.insertBefore(frag, $cuerpo.firstChild);
    actualizarSeparadoresDia(false);   // antes de medir, para que la posición no salte
    previoCursor = msgs[0].id;
    previoCargados += msgs.length;
    previoFin = !p.hay_mas;

    // Sin saltos: si la persona estaba abajo se queda abajo; si estaba arriba, se mantiene lo que miraba.
    $cuerpo.style.scrollBehavior = "auto";
    if (estabaAbajo) $cuerpo.scrollTop = $cuerpo.scrollHeight;
    else $cuerpo.scrollTop = topAntes + ($cuerpo.scrollHeight - alturaAntes);
    requestAnimationFrame(() => { $cuerpo.style.scrollBehavior = ""; });

    // Si todavía no hay con qué hacer scroll, sigue cargando (con tope).
    if (!previoFin && $cuerpo.scrollHeight <= $cuerpo.clientHeight + 4 && previoAutoSeguidos < 5) {
      previoAutoSeguidos++;
      revisarHistorialPrevio(60);
    }
  }
  $nuevoMensaje.addEventListener("click", () => {
    scrollAlFinal();
    marcarLeidoSiLoVe();
  });

  // ---------------------------------------------------------------------
  // Fechas como en WhatsApp: un separador cada vez que cambia el día ("Hoy", "Ayer", "Martes",
  // "12 de octubre", "12 de octubre de 2025") y, mientras se hace scroll, la fecha de lo que se está
  // viendo flotando arriba. Así, al subir a conversaciones anteriores se sabe de cuándo son.
  // ---------------------------------------------------------------------
  const DIAS_SEMANA = ["Domingo", "Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado"];
  const MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre"];
  function claveDia(d) { return d.getFullYear() + "-" + d.getMonth() + "-" + d.getDate(); }
  function etiquetaDia(ms) {
    const d = new Date(ms);
    const hoy = new Date(); hoy.setHours(0, 0, 0, 0);
    const dia = new Date(d); dia.setHours(0, 0, 0, 0);
    const dif = Math.round((hoy - dia) / 86400000);
    if (dif === 0) return "Hoy";
    if (dif === 1) return "Ayer";
    if (dif > 1 && dif < 7) return DIAS_SEMANA[d.getDay()];
    return `${d.getDate()} de ${MESES[d.getMonth()]}` + (d.getFullYear() !== hoy.getFullYear() ? ` de ${d.getFullYear()}` : "");
  }
  const msDe = (el) => Number((el && el.dataset && el.dataset.enviado) || 0);
  let rehaciendoDias = false;
  // Rehace todos los separadores de día. conservarVista: mantiene en su lugar lo que la persona está mirando
  // (si se agregan separadores arriba de lo visible, el contenido no salta).
  function actualizarSeparadoresDia(conservarVista) {
    rehaciendoDias = true;
    try {
      const abajo = estaCercaDelFinal();
      let ancla = null, desfase = 0;
      if (conservarVista && !abajo) {
        ancla = [...$cuerpo.children].find((el) => !el.classList.contains("sep-dia") && el.offsetTop + el.offsetHeight > $cuerpo.scrollTop);
        if (ancla) desfase = ancla.offsetTop - $cuerpo.scrollTop;
      }
      $cuerpo.querySelectorAll(":scope > .sep-dia").forEach((el) => el.remove());
      let diaPrevio = null;
      [...$cuerpo.children].forEach((el) => {
        if (!el.classList.contains("msg")) return;
        const ms = msDe(el);
        if (!ms) return;
        const clave = claveDia(new Date(ms));
        if (clave === diaPrevio) return;
        diaPrevio = clave;
        const sep = document.createElement("div");
        sep.className = "sep-dia";
        sep.dataset.enviado = String(ms);
        const t = document.createElement("span");
        t.textContent = etiquetaDia(ms);
        sep.appendChild(t);
        // Va antes del separador "Conversación anterior / actual" que encabeza ese mensaje, si lo hay.
        let antes = el;
        while (antes.previousElementSibling && /\bsep-(hist|actual)\b/.test(antes.previousElementSibling.className)) antes = antes.previousElementSibling;
        $cuerpo.insertBefore(sep, antes);
      });
      if (ancla) {
        $cuerpo.style.scrollBehavior = "auto";
        $cuerpo.scrollTop = ancla.offsetTop - desfase;
        $cuerpo.style.scrollBehavior = "";
      } else if (conservarVista && abajo) {
        $cuerpo.style.scrollBehavior = "auto";
        $cuerpo.scrollTop = $cuerpo.scrollHeight;
        $cuerpo.style.scrollBehavior = "";
      }
    } finally {
      rehaciendoDias = false;
    }
  }
  // Cualquier mensaje nuevo (en vivo, reconexión, historial anterior) vuelve a ordenar los separadores.
  let diasPendiente = false;
  new MutationObserver((cambios) => {
    if (rehaciendoDias || diasPendiente) return;
    const relevante = cambios.some((c) => [...c.addedNodes, ...c.removedNodes].some((n) => n.nodeType === 1 && n.classList.contains("msg")));
    if (!relevante) return;
    diasPendiente = true;
    requestAnimationFrame(() => { diasPendiente = false; actualizarSeparadoresDia(true); });
  }).observe($cuerpo, { childList: true });
  // A medianoche "Hoy" pasa a ser "Ayer" aunque el chat siga abierto.
  setInterval(() => {
    $cuerpo.querySelectorAll(":scope > .sep-dia").forEach((el) => {
      const t = etiquetaDia(msDe(el));
      if (el.firstChild && el.firstChild.textContent !== t) el.firstChild.textContent = t;
    });
  }, 60000);

  const $fechaFlotante = document.createElement("div");
  $fechaFlotante.className = "fecha-flotante";
  $fechaFlotante.setAttribute("aria-hidden", "true");
  $panel.appendChild($fechaFlotante);
  let fechaTimer = null;
  function mostrarFechaFlotante() {
    if (Date.now() < bajandoHasta) return;   // bajada automática al último mensaje: no hace falta la fecha
    const arriba = $cuerpo.scrollTop;
    // El primer mensaje (o separador de día) visible define la fecha.
    const primero = [...$cuerpo.children].find((el) => msDe(el) && el.offsetTop + el.offsetHeight > arriba + 4);
    if (!primero || $cuerpo.scrollHeight <= $cuerpo.clientHeight + 4) return;
    // Si el separador de ese día ya se ve arriba, no hace falta repetirlo.
    const sepVisible = [...$cuerpo.querySelectorAll(":scope > .sep-dia")].some((s) => s.offsetTop >= arriba && s.offsetTop < arriba + 34);
    $fechaFlotante.textContent = etiquetaDia(msDe(primero));
    $fechaFlotante.style.top = ($cuerpo.offsetTop + 8) + "px";
    $fechaFlotante.classList.toggle("visible", !sepVisible);
    clearTimeout(fechaTimer);
    fechaTimer = setTimeout(() => $fechaFlotante.classList.remove("visible"), 1300);
  }
  $cuerpo.addEventListener("scroll", mostrarFechaFlotante, { passive: true });

  function formatearHora(fecha) {
    const d = fecha ? new Date(fecha) : new Date();
    return String(d.getHours()).padStart(2, "0") + ":" + String(d.getMinutes()).padStart(2, "0");
  }

  function formatearTexto(texto) {
    // Escapa HTML primero (por seguridad, incluye lo que escriba el usuario)
    // y recién después interpreta *negrita*, _cursiva_ y ~tachado~ — igual
    // que WhatsApp — sin correr riesgo de inyección de código.
    const escapado = (texto || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;");

    // Protege las URLs ANTES de aplicar *negrita*/_cursiva_/~tachado~: un
    // nombre de archivo con guiones bajos (ej. "SCTR_EMPRESA_20260930.xlsx",
    // como los que genera "Generar Excel") se confundía con la marca de
    // "_cursiva_" y el formateo se comía los guiones bajos, dejando un link
    // roto que apuntaba a un archivo que no existe. Se reemplaza cada URL
    // por un marcador temporal, se formatea el resto del texto con
    // tranquilidad, y al final se restauran las URLs ya como links reales.
    const urls = [];
    const conMarcadores = escapado.replace(/(https?:\/\/[^\s<]+)/g, (match) => {
      urls.push(match);
      return `\u0000${urls.length - 1}\u0000`;
    });

    const formateado = conMarcadores
      .replace(/\*([^*\n]+)\*/g, "<b>$1</b>")
      .replace(/_([^_\n]+)_/g, "<i>$1</i>")
      .replace(/~([^~\n]+)~/g, "<s>$1</s>");

    return formateado.replace(/\u0000(\d+)\u0000/g, (_, i) => {
      const url = urls[Number(i)];
      // No mostrar nunca la URL cruda en la burbuja del chat (expone
      // nombres de bucket/rutas internas de otros servicios, como el Excel
      // que genera sofi-apis) — en su lugar, una etiqueta genérica.
      // Si es un link de descarga conocido (ej. ese mismo Excel), además lo
      // hacemos pasar por /widget/redirigir para que ni siquiera el href
      // visible (al pasar el mouse, o mirando el código fuente del mensaje)
      // muestre el dominio/ruta real de Google Cloud Storage — solo se ve
      // nuestro propio dominio hasta el momento en que arranca la descarga.
      const esDescargaConocida = /^https:\/\/storage\.googleapis\.com\/sanitas-recetas-archivos\//.test(url);
      if (esDescargaConocida) {
        const linkOculto = `${API_BASE}/widget/redirigir?u=${base64UrlEncode(url)}`;
        return `<a href="${linkOculto}" target="_blank" rel="noopener noreferrer">⬇️ Descargar archivo</a>`;
      }
      // Enlace al mapa (confirmación de Médico a domicilio): etiqueta propia, para que se entienda qué abre.
      if (/^https:\/\/www\.google\.com\/maps\?q=-?\d+(\.\d+)?,-?\d+(\.\d+)?$/.test(url)) {
        return `<a href="${url}" target="_blank" rel="noopener noreferrer">📍 Ver en el mapa</a>`;
      }
      return `<a href="${url}" target="_blank" rel="noopener noreferrer">🔗 Abrir enlace</a>`;
    });
  }

  // Codifica un texto a base64 "URL-safe" (sin +, / ni = de relleno) para
  // pasarlo como query param sin que rompa la URL — usado por
  // formatearTexto() para armar el link de /widget/redirigir.
  function base64UrlEncode(str) {
    return btoa(unescape(encodeURIComponent(str)))
      .replace(/\+/g, "-")
      .replace(/\//g, "_")
      .replace(/=+$/, "");
  }

  // Ventana de edición, igual que la que aplica el servidor (main.py,
  // VENTANA_EDICION_MINUTOS) — se usa solo para decidir si se muestra la
  // opción "Editar" en el menú; el servidor es quien de verdad la exige.
  const VENTANA_EDICION_MS = 2 * 60 * 1000;

  function etiquetaEmisor(tipo) {
    if (tipo === "usuario") return "Tú";
    if (tipo === "bot") return "Asistente";
    return "Asesor";
  }

  // ID del mensaje al que se está respondiendo (null si no hay ninguno
  // seleccionado) — se manda como "respondido_a_id" en el próximo envío.
  let respondiendoAId = null;
  let respondiendoAPreview = null;

  function iniciarRespuesta(mensajeId, emisorTipo, textoOriginal) {
    respondiendoAId = mensajeId;
    respondiendoAPreview = { emisor_tipo: emisorTipo, texto: (textoOriginal || "").slice(0, 160) };
    $responderTexto.textContent = `${etiquetaEmisor(emisorTipo)}: ${(textoOriginal || "").slice(0, 120)}`;
    $responderBanner.classList.add("abierto");
    $textoInput.focus();
  }
  function cancelarRespuesta() {
    respondiendoAId = null;
    respondiendoAPreview = null;
    $responderBanner.classList.remove("abierto");
  }
  $cancelarResponder.addEventListener("click", cancelarRespuesta);

  function iniciarEdicion(div, mensajeId, textoActual) {
    const span = div.querySelector(".texto-mensaje");
    if (!span) return;
    const original = textoActual;
    span.innerHTML = "";
    const input = document.createElement("input");
    input.type = "text";
    input.value = original;
    input.style.cssText = "width:100%;border:1px solid rgba(255,255,255,.6);border-radius:6px;padding:4px 6px;font:inherit;text-align:right;";
    span.appendChild(input);
    input.focus();
    input.setSelectionRange(input.value.length, input.value.length);
    const confirmar = () => {
      const nuevo = input.value.trim();
      if (nuevo && nuevo !== original) {
        enviar({ type: "editar_mensaje", payload: { mensaje_id: mensajeId, texto: nuevo } });
      } else {
        span.innerHTML = formatearTexto(original);
      }
    };
    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter") confirmar();
      if (e.key === "Escape") span.innerHTML = formatearTexto(original);
    });
    input.addEventListener("blur", confirmar);
  }

  function confirmarEliminar(mensajeId) {
    if (!confirm("¿Eliminar este mensaje?")) return;
    enviar({ type: "eliminar_mensaje", payload: { mensaje_id: mensajeId } });
  }

  function cerrarTodosLosMenus() {
    $cuerpo.querySelectorAll(".msg-menu.abierto").forEach((m) => m.classList.remove("abierto"));
    $cuerpo.querySelectorAll(".msg-acciones.abierto").forEach((b) => b.classList.remove("abierto"));
  }
  document.addEventListener("click", (e) => {
    if (!e.target.closest(".msg-acciones") && !e.target.closest(".msg-menu")) cerrarTodosLosMenus();
  });

  function agregarBotonAcciones(div, { mensajeId, tipo, tipoContenido, texto, enviadoEnMs, esArchivo }) {
    const btn = document.createElement("button");
    btn.className = "msg-acciones";
    btn.type = "button";
    btn.textContent = "⋯";
    btn.setAttribute("aria-label", "Opciones del mensaje");
    const menu = document.createElement("div");
    menu.className = "msg-menu";

    const item = (label, fn) => {
      const b = document.createElement("button");
      b.type = "button";
      b.textContent = label;
      b.addEventListener("click", (e) => { e.stopPropagation(); cerrarTodosLosMenus(); fn(); });
      menu.appendChild(b);
    };

    // Se lee "div.dataset.id" al momento del clic (no un valor fijo al crear
    // el menú): recién enviado un mensaje propio todavía no tiene id — lo
    // recibe un instante después, cuando el servidor confirma — así que si
    // se leyera una sola vez al armar el menú, quedaría con "undefined".
    const barra = document.createElement("div");
    barra.className = "msg-reacciones-barra";
    EMOJIS_REACCION.forEach((em) => {
      const b = document.createElement("button");
      b.type = "button";
      b.textContent = em;
      b.addEventListener("click", (e) => {
        e.stopPropagation();
        cerrarTodosLosMenus();
        if (div.dataset.id) enviar({ type: "reaccionar_mensaje", payload: { mensaje_id: Number(div.dataset.id), emoji: em } });
      });
      barra.appendChild(b);
    });
    menu.appendChild(barra);
    item("↩️ Responder", () => { if (div.dataset.id) iniciarRespuesta(div.dataset.id, tipo, texto); });
    if (tipo === "usuario") {
      const dentroDeVentana = Date.now() - enviadoEnMs <= VENTANA_EDICION_MS;
      if (!esArchivo && dentroDeVentana) {
        item("✏️ Editar", () => { if (div.dataset.id) iniciarEdicion(div, div.dataset.id, texto); });
      }
      item("🗑️ Eliminar", () => { if (div.dataset.id) confirmarEliminar(div.dataset.id); });
    }

    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      const yaAbierto = menu.classList.contains("abierto");
      cerrarTodosLosMenus();
      if (!yaAbierto) {
        menu.classList.add("abierto");
        btn.classList.add("abierto");
      }
    });
    div.appendChild(btn);
    div.appendChild(menu);
  }

  // Indicador "escribiendo…" (tres puntos): el servidor lo manda cuando una respuesta tarda
  // (agente de IA). Desaparece solo al llegar cualquier mensaje, o a los 60 s por seguridad.
  let divEscribiendo = null, temporizadorEscribiendo = null;
  function quitarEscribiendo() {
    clearTimeout(temporizadorEscribiendo);
    if (divEscribiendo) { divEscribiendo.remove(); divEscribiendo = null; }
  }
  function mostrarEscribiendo() {
    quitarEscribiendo();
    const d = document.createElement("div");
    d.className = "msg bot escribiendo";
    d.setAttribute("role", "status");
    d.setAttribute("aria-label", "Sofi está escribiendo");
    d.innerHTML = '<span class="punto"></span><span class="punto"></span><span class="punto"></span>';
    $cuerpo.appendChild(d);
    divEscribiendo = d;
    temporizadorEscribiendo = setTimeout(quitarEscribiendo, 60000);
    scrollAlFinal();
  }

  function agregarMensaje(texto, tipo, imagenUrl, ruta, extra) {
    extra = extra || {};
    const cercaDelFinalAntes = estaCercaDelFinal();
    const div = document.createElement("div");
    div.className = "msg " + tipo;
    const enviadoEnMs = Date.now();
    div.dataset.enviado = String(enviadoEnMs);
    if (extra.mensajeId) div.dataset.id = String(extra.mensajeId);

    if (extra.respondidoA) {
      const cita = document.createElement("span");
      cita.className = "msg-cita";
      const ra = extra.respondidoA;
      cita.textContent = `${etiquetaEmisor(ra.emisor_tipo)}: ${(ra.texto || "").slice(0, 120)}`;
      div.appendChild(cita);
    }

    if (imagenUrl) {
      if (ruta && esAudio(ruta)) {
        const audio = document.createElement("audio");
        audio.controls = true;
        audio.preload = "metadata";
        audio.src = imagenUrl;
        audio.style.cssText = "max-width:230px;width:100%;";
        div.appendChild(audio);
      } else {
        // Si el archivo es un PDF (p.ej. la carta de tarifas 2026, o un
        // documento que mandó el asesor) en vez de una imagen, no tiene
        // sentido meterlo en un <img> (se ve como ícono roto) — se muestra
        // como un link de descarga en su lugar.
        //
        // OJO: cuando el archivo viene de /widget/archivo (asesor/supervisor),
        // "imagenUrl" ya incluye ?conversacion_id=...&ruta=...&sesion_token=...
        // por delante, así que buscar ".pdf" al FINAL de esa URL nunca daba
        // con nada (el ".pdf" real queda en medio, dentro del query string) —
        // eso hacía que un PDF terminara metido en un <img> y se viera como
        // ícono roto. Por eso, si tenemos la "ruta" original (el nombre real
        // del archivo, antes de armar la URL), la usamos en su lugar.
        const esPdf = ruta ? !esImagen(ruta) : /\.pdf(\?|#|$)/i.test(imagenUrl);
        if (esPdf) {
          const link = document.createElement("a");
          link.href = imagenUrl;
          link.target = "_blank";
          link.rel = "noopener";
          link.className = "msg-archivo-link";
          link.textContent = "📄 Descargar documento";
          div.appendChild(link);
        } else {
          const img = document.createElement("img");
          img.src = imagenUrl;
          img.className = "msg-imagen";
          img.loading = "lazy";
          img.addEventListener("click", () => abrirLightbox(imagenUrl));
          div.appendChild(img);
        }
      }
    }
    const textoSpan = document.createElement("span");
    textoSpan.className = "texto-mensaje";
    textoSpan.innerHTML = formatearTexto(texto);
    div.appendChild(textoSpan);
    if (tipo !== "sistema") {
      const hora = document.createElement("span");
      hora.className = "hora";
      hora.textContent = formatearHora();
      if (tipo === "usuario") {
        const check = document.createElement("span");
        check.className = "check";
        check.textContent = " ✓";
        hora.appendChild(check);
        checksPendientesRecibido.push(check);
        divsPendientesId.push(div);
        ultimaBurbujaUsuario = div; ultimaBurbujaUsuarioTs = Date.now();
      }
      div.appendChild(hora);
      agregarBotonAcciones(div, {
        tipo, texto, enviadoEnMs, esArchivo: !!imagenUrl || !!extra.esArchivo,
      });
    }
    $cuerpo.appendChild(div);
    // Los mensajes propios (o cuando ya se estaba viendo el final del chat)
    // sí empujan el scroll hasta abajo, como siempre. Pero si la persona
    // estaba revisando mensajes viejos más arriba, un mensaje del bot o del
    // asesor NO la arrastra de un jalón — solo se enciende la flechita
    // "Mensaje nuevo ⬇️" para que decida cuándo bajar.
    if (tipo === "usuario" || cercaDelFinalAntes || pegadoAlFinal) {
      scrollAlFinal();
    } else {
      mostrarIndicadorNuevoMensaje(true);
    }
    if (!panelAbierto && tipo !== "usuario") {
      noLeidos++;
      actualizarBadge();
    }
    return div;
  }

  // ---- Espera en cola: el servidor manda la posición y el tiempo estimado al entrar a la cola y cada vez que
  // cambian; si la espera es larga, ofrece avisarle por SMS / notificación cuando quede 1 persona antes. ----
  let $esperaCola = null;
  function quitarEsperaCola() {
    if ($esperaCola) $esperaCola.remove();
    $esperaCola = null;
  }
  function textoCanalesAviso(p) {
    const c = p.canales || {};
    const sms = c.sms ? `por SMS${p.celular_oculto ? " al " + p.celular_oculto : ""}` : "";
    if (sms && c.push) return `${sms} y con una notificación`;
    return sms || (c.push ? "con una notificación" : "");
  }
  function mostrarEsperaCola(p) {
    const enBandeja = p && p.modo === "bandeja";
    if (!p || p.personas_antes == null || !(enBandeja ? atendidoPorAsesor : esperandoAsesor)) { quitarEsperaCola(); return; }
    const cerca = estaCercaDelFinal();
    if (!$esperaCola || !$esperaCola.isConnected) {
      $esperaCola = document.createElement("div");
      $esperaCola.className = "espera-cola";
      $esperaCola.setAttribute("role", "status");
    }
    const n = p.personas_antes;
    const quien = p.asesor || "Tu asesor";
    const pos = enBandeja
      ? (n === 0 ? `${quien} ya tiene tu conversación y eres el siguiente.`
                 : `${quien} está atendiendo a ${n} ${n === 1 ? "persona" : "personas"} antes que tú.`)
      : (n === 0 ? "Eres el siguiente en la fila." : `Hay ${n} ${n === 1 ? "persona" : "personas"} antes que tú.`);
    let tiempo = "";
    if (p.en_breve) tiempo = enBandeja ? "Te responderá en breve." : "Te atenderán en breve.";
    else if (p.rango) tiempo = enBandeja ? `Te responderá en unos ${p.rango[0]} a ${p.rango[1]} minutos.`
                                         : `Tiempo estimado: entre ${p.rango[0]} y ${p.rango[1]} minutos.`;
    const canales = textoCanalesAviso(p);
    const conQuien = (p.avisar_con === 1 ? "quede 1 persona antes que tú" : "sea tu turno")
      + (enBandeja ? ` o cuando ${p.asesor || "tu asesor"} te responda` : "");
    let aviso = "";
    if (p.aviso_pedido) {
      aviso = `<div class="ec-ok">🔔 <b>Listo, te avisaremos</b>${canales ? " " + bqEsc(canales) : ""} cuando ${conQuien}. Puedes cerrar esta ventana sin perder tu lugar.
        <br><button type="button" class="ec-cancelar">Cancelar aviso</button></div>`;
    } else if (p.ofrecer_aviso && canales) {
      aviso = `<div class="ec-oferta">¿Prefieres no esperar con el chat abierto? Te avisamos ${bqEsc(canales)} cuando ${conQuien}, sin perder tu lugar.
        <button type="button" class="ec-btn">🔔 Avísame cuando me toque</button></div>`;
    }
    $esperaCola.innerHTML = `<div class="ec-pos">⏳ ${bqEsc(pos)}</div>${tiempo ? `<div class="ec-tiempo">${bqEsc(tiempo)}</div>` : ""}${aviso}`;
    const btn = $esperaCola.querySelector(".ec-btn");
    if (btn) btn.addEventListener("click", () => {
      btn.disabled = true; btn.textContent = "Guardando…";
      enviar({ type: "aviso_turno", payload: { pedir: true } });
      medir("sofi_aviso_turno_pedido", { personas_antes: n });
    });
    const cancelar = $esperaCola.querySelector(".ec-cancelar");
    if (cancelar) cancelar.addEventListener("click", () => {
      cancelar.disabled = true;
      enviar({ type: "aviso_turno", payload: { pedir: false } });
      medir("sofi_aviso_turno_cancelado", {});
    });
    // Siempre al final del chat, para que se vea aunque lleguen otros mensajes mientras espera.
    const invitacion = $cuerpo.lastElementChild && $cuerpo.lastElementChild.classList.contains("act-datos") ? $cuerpo.lastElementChild : null;
    const ultimo = invitacion ? invitacion.previousElementSibling : $cuerpo.lastElementChild;
    if ($esperaCola.parentNode !== $cuerpo || ultimo !== $esperaCola) $cuerpo.insertBefore($esperaCola, invitacion);
    if (cerca) scrollAlFinal();
  }

  // ---- Invitación a actualizar celular y correo (el servidor decide cuándo y cuántas veces; ver promo_datos.py) ----
  function mostrarActualizacionDatos(p) {
    if (!p || !p.url || !/^https:\/\//.test(p.url)) return;
    if ($cuerpo.querySelector(".act-datos:not(.ad-gracias)")) return;
    const cerca = estaCercaDelFinal();
    let dominio = "";
    try { dominio = new URL(p.url).hostname; } catch (e) { /* sin dominio */ }
    const caja = document.createElement("div");
    caja.className = "act-datos";
    caja.innerHTML = `<div class="ad-tit">📲 ${bqEsc(p.titulo || "¿Tus datos están al día?")}</div>
      <div class="ad-txt">${bqEsc(p.texto || "")}</div>
      <div class="ad-acc"><a class="ad-btn" href="${bqEsc(p.url)}" target="_blank" rel="noopener">Actualizar mis datos ↗</a>
        <button type="button" class="ad-no">Ahora no</button></div>
      ${dominio ? `<div class="ad-oficial">🔒 Página oficial de Sanitas: ${bqEsc(dominio)}</div>` : ""}`;
    const evento = (ev) => enviar({ type: "actualizacion_datos_evento", payload: { lugar: p.lugar, evento: ev } });
    caja.querySelector(".ad-btn").addEventListener("click", () => {
      evento("clic");
      medir("sofi_actualizar_datos_clic", { lugar: p.lugar });
      caja.className = "act-datos ad-gracias";
      caja.textContent = "¡Gracias! Se abrió la página de Sanitas en otra pestaña. Aquí sigues en el chat.";
    });
    caja.querySelector(".ad-no").addEventListener("click", () => {
      evento("cerrado");
      caja.remove();
    });
    // En la espera va justo debajo de la tarjeta de espera; en los demás casos, al final del chat.
    $cuerpo.appendChild(caja);
    if (cerca) scrollAlFinal();
  }

  function marcarMensajeRecibido(mensajeId, recibido) {
    // El servidor confirmó que guardó/entregó el mensaje — pasa de ✓ a ✓✓
    // (gris) y le asigna a esa burbuja su id real (para poder editarla,
    // responderla o eliminarla más adelante).
    const check = checksPendientesRecibido.shift();
    if (check && recibido !== false && !check.classList.contains("leido")) check.textContent = " ✓✓";
    const div = divsPendientesId.shift();
    if (div && mensajeId) div.dataset.id = String(mensajeId);
  }

  function marcarMensajesLeidos() {
    $cuerpo.querySelectorAll(".msg.usuario .check").forEach((el) => {
      el.textContent = " ✓✓";
      el.classList.add("leido");
    });
    checksPendientesRecibido = [];
  }

  function agregarMensajeHistorial(msg, esUltimoMensaje) {
    if (msg.tipo_contenido === "formulario" && msg.emisor_tipo === "bot") {
      // Formulario del bot: solo se reconstruye como formulario vivo si es
      // el ÚLTIMO mensaje del historial (es decir, todavía nadie lo
      // respondió) — así no resucita formularios de flujos ya completados
      // hace rato, que también quedaron guardados con este mismo tipo.
      if (esUltimoMensaje) {
        try {
          agregarFormulario(JSON.parse(msg.contenido));
        } catch (e) { /* contenido corrupto/antiguo — se ignora, no rompe el historial */ }
      }
      return;
    }
    if (msg.tipo_contenido === "opciones" && msg.emisor_tipo === "bot") {
      // Botones de un menú del bot: solo se reconstruyen si es el ÚLTIMO
      // mensaje (todavía nadie eligió) — así no reaparecen menús viejos ya
      // respondidos. Sin esto, al reconectarse el widget (cortes de red,
      // pestaña en segundo plano, deploy) los botones del menú desaparecían.
      if (esUltimoMensaje) {
        try {
          const ops = JSON.parse(msg.contenido);
          if (Array.isArray(ops) && ops.length) agregarOpciones(ops);
        } catch (e) { /* contenido corrupto/antiguo — se ignora */ }
      }
      return;
    }
    if (msg.tipo_contenido !== "texto" && msg.tipo_contenido !== "archivo" && msg.tipo_contenido !== "boton_click") {
      return; // otros tipos (ej. formulario ya respondido por el usuario, opciones) no se reconstruyen
    }
    const tipo = msg.emisor_tipo === "usuario" ? "usuario" : msg.emisor_tipo === "sistema" ? "sistema" : "bot";
    const div = document.createElement("div");
    div.className = "msg " + tipo;
    if (msg.id) div.dataset.id = String(msg.id);
    const enviadoEnMs = msg.enviado_en ? new Date(msg.enviado_en).getTime() : 0;
    div.dataset.enviado = String(enviadoEnMs);

    if (msg.eliminado_en) {
      div.classList.add("eliminado");
      const span = document.createElement("span");
      span.className = "texto-mensaje";
      span.textContent = "🚫 Este mensaje se eliminó";
      div.appendChild(span);
      $cuerpo.appendChild(div);
      return;
    }

    if (msg.respondido_a) {
      const cita = document.createElement("span");
      cita.className = "msg-cita";
      cita.textContent = `${etiquetaEmisor(msg.respondido_a.emisor_tipo)}: ${(msg.respondido_a.texto || "").slice(0, 120)}`;
      div.appendChild(cita);
    }

    if (msg.tipo_contenido === "archivo") {
      // Propia foto, o una que le mandó el asesor/supervisor — ambas se ven
      // igual que cualquier imagen del chat: vista previa + clic para agrandar.
      const url = urlArchivoWidget(msg.contenido);
      if (esImagen(msg.contenido)) {
        const img = document.createElement("img");
        img.src = url;
        img.className = "msg-imagen";
        img.loading = "lazy";
        img.addEventListener("click", () => abrirLightbox(url));
        div.appendChild(img);
      } else if (esAudio(msg.contenido)) {
        const audio = document.createElement("audio");
        audio.controls = true;
        audio.preload = "none";
        audio.src = url;
        audio.style.cssText = "max-width:230px;width:100%;";
        div.appendChild(audio);
      } else {
        const a = document.createElement("a");
        a.href = url;
        a.target = "_blank";
        a.rel = "noopener noreferrer";
        a.textContent = "📎 Ver archivo enviado";
        a.style.color = "inherit";
        div.appendChild(a);
      }
    } else {
      const span = document.createElement("span");
      span.className = "texto-mensaje";
      span.innerHTML = formatearTexto(msg.contenido);
      div.appendChild(span);
    }

    if (tipo !== "sistema") {
      if (msg.editado_en) {
        const tag = document.createElement("span");
        tag.className = "editado-tag";
        tag.textContent = "(editado)";
        div.appendChild(tag);
      }
      const hora = document.createElement("span");
      hora.className = "hora";
      hora.textContent = formatearHora(msg.enviado_en);
      if (tipo === "usuario") {
        const check = document.createElement("span");
        check.className = "check" + (msg.leido ? " leido" : "");
        check.textContent = msg.leido ? " ✓✓" : " ✓";
        hora.appendChild(check);
      }
      div.appendChild(hora);
      pintarReacciones(div, msg.reacciones);
      if (msg.id && msg.tipo_contenido !== "boton_click") {
        agregarBotonAcciones(div, {
          tipo, texto: msg.contenido, enviadoEnMs, esArchivo: msg.tipo_contenido === "archivo",
        });
      }
    }
    $cuerpo.appendChild(div);
  }

  // "Hola de nuevo": si el navegador ya fue reconocido, una barra discreta sobre
  // el chat muestra el nombre y permite borrar los datos con "No soy yo".
  // Mientras está en cola o con un asesor la barra se oculta (no se pueden borrar los datos a media atención);
  // vuelve a mostrarse cuando la conversación regresa al bot o se cierra.
  let nombreNoSoyYo = "";
  function conAsesor() { return atendidoPorAsesor || esperandoAsesor; }
  function mostrarNoSoyYo(nombre) {
    nombreNoSoyYo = nombre || "";
    pintarNoSoyYo();
  }
  function pintarNoSoyYo() {
    const nombre = conAsesor() ? "" : nombreNoSoyYo;
    let barra = root.querySelector(".no-soy-yo");
    if (!nombre) {
      if (barra) barra.remove();
      return;
    }
    if (!barra) {
      barra = document.createElement("div");
      barra.className = "no-soy-yo";
      $cuerpo.parentNode.insertBefore(barra, $cuerpo);
    }
    barra.textContent = "";
    const quien = document.createElement("span");
    quien.textContent = "👤 " + nombre + " ·";
    const btn = document.createElement("button");
    btn.type = "button";
    btn.textContent = "No soy yo";
    btn.title = "Olvidar mis datos en este navegador";
    btn.onclick = () => {
      if (conAsesor()) { barra.remove(); return; }
      barra.remove();
      nombreNoSoyYo = "";
      $cuerpo.innerHTML = "";
      enviar({ type: "reiniciar_datos", payload: {} });
    };
    barra.appendChild(quien);
    barra.appendChild(btn);
  }

  // ---------------------------------------------------------------------
  // Encuesta de satisfacción: tarjeta dentro del chat con las 5 preguntas (textos desde el servidor,
  // ver encuesta.py). Preguntas 1 a 4 obligatorias; la 5 es opcional.
  // ---------------------------------------------------------------------
  async function cargarEncuestaSms() {
    const codigo = modoEncuestaSms;
    let d = null;
    try {
      const r = await fetch(`${API_BASE}/widget/encuesta-sms/${encodeURIComponent(codigo)}`);
      d = r.ok ? await r.json() : null;
    } catch (e) { d = null; }
    if (d && d.sesion_token) sesionEncuestaSms = d.sesion_token;
    if (d && d.ok && d.payload) { mostrarEncuesta(d.payload); return; }
    const card = document.createElement("div");
    card.className = "encuesta enc-gracias";
    const ic = document.createElement("div"); ic.className = "enc-icono";
    const h = document.createElement("h4");
    const t = document.createElement("p");
    if (d && d.estado === "respondida") {
      ic.textContent = "💙"; h.textContent = "¡Ya respondiste esta encuesta!"; t.textContent = "Gracias por ayudarnos a mejorar.";
    } else if (d && (d.estado === "vencida" || d.estado === "no_existe")) {
      ic.textContent = "⏰"; h.textContent = "Esta encuesta ya no está disponible"; t.textContent = "Gracias de todas formas.";
    } else {
      ic.textContent = "⚠️"; h.textContent = "No pudimos abrir la encuesta"; t.textContent = "Revisa tu conexión e intenta abrir el enlace otra vez.";
    }
    card.appendChild(ic); card.appendChild(h); card.appendChild(t);
    agregarBotonChatEncuesta(card);
    $cuerpo.appendChild(card);
  }

  // Después de la encuesta del SMS: si quiere, sigue con un chat normal (retoma su sesión si en este navegador no tenía una).
  function agregarBotonChatEncuesta(card) {
    if (!modoEncuestaSms && !card.dataset.sms) return;
    const b = document.createElement("button");
    b.type = "button";
    b.className = "enc-chat";
    b.textContent = "¿Necesitas algo más? Escríbenos";
    b.onclick = () => {
      modoEncuestaSms = null;
      $panel.classList.remove("modo-encuesta");
      try {
        if (sesionEncuestaSms && !localStorage.getItem(CLAVE_SESION)) localStorage.setItem(CLAVE_SESION, sesionEncuestaSms);
      } catch (e) { /* sin almacenamiento */ }
      origenApertura = "enlace_sms";
      card.remove();
      if (!ws) conectar();
    };
    card.appendChild(document.createElement("br"));
    card.appendChild(b);
  }

  function mostrarEncuesta(p) {
    const P = p.preguntas || {};
    if (!p.encuesta_id || !P.satisfaccion) return;
    if ($cuerpo.querySelector(`.encuesta[data-id="${p.encuesta_id}"]`)) return;
    const resp = { resuelta: null, satisfaccion: null, facilidad: null, dificultad: null, mejoras: [], dificultad_otra: "", mejora_otra: "", comentario: "" };
    const card = document.createElement("div");
    card.className = "encuesta";
    card.dataset.id = String(p.encuesta_id);
    if (p.codigo_sms) card.dataset.sms = p.codigo_sms;
    card.setAttribute("role", "form");
    card.setAttribute("aria-label", P.titulo || "Encuesta");

    const el = (tag, cls, texto) => { const e = document.createElement(tag); if (cls) e.className = cls; if (texto != null) e.textContent = texto; return e; };
    if (p.anterior) card.appendChild(el("div", "enc-antes", "Sobre tu atención anterior"));
    card.appendChild(el("h4", null, P.titulo));
    card.appendChild(el("div", "enc-sub", P.subtitulo));
    card.appendChild(el("p", "enc-intro", P.intro));
    const $btnEnviar = el("button", "enc-enviar", "Enviar respuestas");
    $btnEnviar.type = "button";
    const $error = el("div", "enc-error");

    function bloque(def) {
      const b = el("div", "enc-preg");
      const t = el("p", null, def.texto);
      if (def.ayuda) t.appendChild(el("span", "enc-ayuda", def.ayuda));
      b.appendChild(t);
      card.appendChild(b);
      return b;
    }
    function actualizar() {
      const completa = (resp.resuelta || !P.resuelta) && resp.satisfaccion && resp.facilidad && resp.dificultad && resp.mejoras.length;
      $btnEnviar.disabled = !completa;
      if (completa) $error.textContent = "";
    }

    // 1. ¿Se resolvió tu solicitud? (separa el chat del servicio: p. ej. el medicamento aún no llega)
    if (P.resuelta) opciones(P.resuelta, "resuelta", false, null);

    // 2. Caritas 1 a 5
    const b1 = bloque(P.satisfaccion);
    const caras = el("div", "enc-caras");
    P.satisfaccion.opciones.forEach((o) => {
      const btn = el("button", "enc-cara");
      btn.type = "button";
      btn.setAttribute("aria-pressed", "false");
      btn.setAttribute("aria-label", `${o.valor} — ${o.texto}`);
      btn.title = o.texto;
      btn.appendChild(el("span", null, o.emoji));
      btn.appendChild(document.createTextNode(String(o.valor)));
      btn.onclick = () => {
        resp.satisfaccion = o.valor;
        caras.querySelectorAll(".enc-cara").forEach((x) => x.setAttribute("aria-pressed", String(x === btn)));
        actualizar();
      };
      caras.appendChild(btn);
    });
    b1.appendChild(caras);
    const ext = el("div", "enc-extremos");
    ext.appendChild(el("span", null, P.satisfaccion.opciones[0].texto));
    ext.appendChild(el("span", null, P.satisfaccion.opciones[P.satisfaccion.opciones.length - 1].texto));
    b1.appendChild(ext);

    // Opciones de una sola respuesta (2 y 3) o de varias (4)
    function opciones(def, campo, multi, campoOtra) {
      const b = bloque(def);
      const lista = el("div", "enc-opciones");
      lista.setAttribute("role", multi ? "group" : "radiogroup");
      let inputOtra = null;
      def.opciones.forEach((o) => {
        const btn = el("button", "enc-op" + (multi ? " multi" : ""), o.texto);
        btn.type = "button";
        btn.dataset.valor = String(o.valor);
        btn.setAttribute(multi ? "aria-pressed" : "aria-checked", "false");
        if (!multi) btn.setAttribute("role", "radio");
        btn.onclick = () => {
          if (multi) {
            const set = new Set(resp[campo]);
            if (set.has(o.valor)) set.delete(o.valor);
            else if (o.valor === "ninguna") { set.clear(); set.add("ninguna"); }   // "No necesito mejoras" va sola
            else { set.delete("ninguna"); set.add(o.valor); }
            resp[campo] = def.opciones.map((x) => x.valor).filter((v) => set.has(v));
          } else {
            resp[campo] = o.valor;
          }
          lista.querySelectorAll(".enc-op").forEach((x) => {
            const on = multi ? resp[campo].includes(x.dataset.valor) : x.dataset.valor === String(resp[campo]);
            x.classList.toggle("sel", on);
            x.setAttribute(multi ? "aria-pressed" : "aria-checked", String(on));
          });
          if (inputOtra) {
            const ver = multi ? resp[campo].includes("otra") : resp[campo] === "otra";
            inputOtra.style.display = ver ? "" : "none";
            if (ver && document.activeElement !== inputOtra) setTimeout(() => inputOtra.focus(), 0);
          }
          actualizar();
        };
        lista.appendChild(btn);
      });
      b.appendChild(lista);
      if (campoOtra) {
        inputOtra = el("input", "enc-otra");
        inputOtra.type = "text";
        inputOtra.maxLength = P.max_otra || 300;
        inputOtra.placeholder = "Cuéntanos cuál (opcional)";
        inputOtra.style.display = "none";
        inputOtra.oninput = () => { resp[campoOtra] = inputOtra.value; };
        b.appendChild(inputOtra);
      }
    }
    opciones(P.facilidad, "facilidad", false, null);
    opciones(P.dificultad, "dificultad", false, "dificultad_otra");
    opciones(P.mejoras, "mejoras", true, "mejora_otra");

    // 6. Comentario libre (opcional)
    const b5 = bloque(P.comentario);
    const ta = el("textarea");
    const maxC = (P.comentario && P.comentario.max) || 1000;
    ta.maxLength = maxC;
    ta.rows = 3;
    ta.placeholder = "Escribe aquí (opcional)";
    const cont = el("div", "enc-contador", `0 / ${maxC}`);
    ta.oninput = () => { resp.comentario = ta.value; cont.textContent = `${ta.value.length} / ${maxC}`; };
    b5.appendChild(ta);
    b5.appendChild(cont);

    card.appendChild($error);
    $btnEnviar.disabled = true;
    $btnEnviar.onclick = () => {
      if ($btnEnviar.disabled) return;
      if (!p.codigo_sms && (!ws || ws.readyState !== WebSocket.OPEN)) { $error.textContent = "Sin conexión. Intenta de nuevo en un momento."; return; }
      $btnEnviar.disabled = true;
      $btnEnviar.textContent = "Enviando...";
      $error.textContent = "";
      const respuestas = {
        resuelta: resp.resuelta, satisfaccion: resp.satisfaccion, facilidad: resp.facilidad, dificultad: resp.dificultad, mejoras: resp.mejoras,
        dificultad_otra: resp.dificultad === "otra" ? resp.dificultad_otra : "",
        mejora_otra: resp.mejoras.includes("otra") ? resp.mejora_otra : "",
        comentario: resp.comentario,
      };
      if (p.codigo_sms) {
        // Encuesta abierta desde el SMS: se responde por HTTP (no hay conversación abierta).
        fetch(`${API_BASE}/widget/encuesta-sms/${encodeURIComponent(p.codigo_sms)}/responder`, {
          method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ respuestas }),
        }).then((r) => (r.ok ? r.json() : Promise.reject(r.status)))
          .then((r) => resultadoEncuesta({ ...r, encuesta_id: p.encuesta_id }))
          .catch(() => resultadoEncuesta({ ok: false, encuesta_id: p.encuesta_id, motivo: "Sin conexión. Intenta de nuevo en un momento." }));
        return;
      }
      enviar({ type: "responder_encuesta", payload: { encuesta_id: p.encuesta_id, respuestas } });
    };
    card.appendChild($btnEnviar);
    const omitir = el("button", "enc-omitir", "Ahora no");
    omitir.type = "button";
    omitir.onclick = () => {
      if (p.codigo_sms) {
        fetch(`${API_BASE}/widget/encuesta-sms/${encodeURIComponent(p.codigo_sms)}/omitir`, { method: "POST" }).catch(() => {});
        cerrarPanel();
        card.remove();
        modoEncuestaSms = null;
        $panel.classList.remove("modo-encuesta");
        return;
      }
      enviar({ type: "omitir_encuesta", payload: { encuesta_id: p.encuesta_id } });
      card.remove();
      mostrarVolver();
    };
    card.appendChild(omitir);

    // Va antes de los botones "Iniciar nueva conversación" (si ya están), para que se vea primero.
    const acciones = $cuerpo.querySelectorAll(".volver, .acciones-cierre");
    const ancla = acciones.length ? acciones[0] : null;
    if (ancla) $cuerpo.insertBefore(card, ancla); else $cuerpo.appendChild(card);
    if (estaCercaDelFinal() || ancla || p.codigo_sms) card.scrollIntoView({ block: "start", behavior: p.codigo_sms ? "auto" : "smooth" });
    else mostrarIndicadorNuevoMensaje(true);
    if (!panelAbierto) { noLeidos++; actualizarBadge(); }
  }

  function resultadoEncuesta(p) {
    const card = $cuerpo.querySelector(`.encuesta[data-id="${p.encuesta_id}"]`);
    if (!card) return;
    if (p.ok || p.ya_respondida) {
      card.className = "encuesta enc-gracias";
      card.innerHTML = "";
      const ic = document.createElement("div"); ic.className = "enc-icono"; ic.textContent = "💙";
      const h = document.createElement("h4"); h.textContent = "¡Gracias por tu opinión!";
      const t = document.createElement("p"); t.textContent = "Tus respuestas nos ayudan a mejorar nuestro canal digital.";
      card.appendChild(ic); card.appendChild(h); card.appendChild(t);
      agregarBotonChatEncuesta(card);
      mostrarVolver();
      return;
    }
    const btn = card.querySelector(".enc-enviar");
    const err = card.querySelector(".enc-error");
    if (err) err.textContent = p.motivo || "No pudimos guardar tus respuestas. Intenta de nuevo.";
    if (btn) { btn.disabled = false; btn.textContent = "Enviar respuestas"; }
  }

  // ---------------------------------------------------------------------
  // "Para volver a escribirnos": la encuesta mostró que muchos llegan por el SMS de una asesora y después no
  // saben cómo volver por su cuenta. Al terminar la conversación (después de la encuesta, si hay) se les
  // enseña una sola vez por navegador: en el celular, a agregar a Sofi a la pantalla de inicio (la app /app;
  // el navegador solo deja instalarla desde su propio dominio, por eso se abre en otra pestaña) y, a todos,
  // que en sanitasperu.com está la burbuja. En la computadora se ofrece instalarla como programa (Chrome y Edge).
  // ---------------------------------------------------------------------
  const CLAVE_VOLVER = "sofi_volver_mostrada";
  function enLaAppSofi() {
    try {
      if ((window.matchMedia && window.matchMedia("(display-mode: standalone)").matches) || navigator.standalone) return true;
    } catch (e) { /* nada */ }
    if (CANAL) return true;   // PWA de la Línea Preferente: no se promociona el app de Sofi
    return /^\/app(\/|$)/.test(window.location.pathname);
  }
  function esIphone() {
    return /iphone|ipad|ipod/i.test(navigator.userAgent) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
  }
  function mostrarVolver() {
    if (modoEncuestaSms && !host.classList.contains("movil")) return;
    if ($cuerpo.querySelector(".volver") || enLaAppSofi()) return;
    const esMovil = host.classList.contains("movil");
    try {
      if (localStorage.getItem(CLAVE_VOLVER)) return;
      localStorage.setItem(CLAVE_VOLVER, String(Date.now()));
    } catch (e) { return; }   // sin almacenamiento no se puede asegurar que salga una sola vez

    const el = (tag, cls, texto) => { const e = document.createElement(tag); if (cls) e.className = cls; if (texto != null) e.textContent = texto; return e; };
    const card = el("div", "volver");
    card.setAttribute("role", "note");
    card.appendChild(el("h4", null, "📌 Para volver a escribirnos"));
    const urlApp = `${API_BASE || window.location.origin}/app?instalar=1`;
    let tipo = "computadora";
    if (esMovil) {
      tipo = esIphone() ? "iphone" : "android";
      card.appendChild(el("p", null, "Ten a Sofi a un toque en tu celular, como una app:"));
      if (tipo === "iphone") {
        const ol = el("ol");
        ol.appendChild(el("li", null, "Toca el botón de abajo."));
        const li = el("li");
        li.append("En la página que se abre, toca ", Object.assign(document.createElement("b"), { textContent: "Compartir (□↑)" }),
                  " y luego ", Object.assign(document.createElement("b"), { textContent: "Agregar a inicio" }), ".");
        ol.appendChild(li);
        card.appendChild(ol);
      }
      const btn = el("button", "vo-instalar", tipo === "iphone" ? "📲 Abrir Sofi para agregarla" : "📲 Agregar Sofi a mi pantalla de inicio");
      btn.type = "button";
      btn.onclick = () => {
        medir("sofi_volver_instalar_click", { dispositivo: tipo });
        window.open(urlApp, "_blank", "noopener");
      };
      card.appendChild(btn);
    } else {
      card.appendChild(el("p", null, "Instala a Sofi en esta computadora y ábrela desde su ícono, como un programa más:"));
      const btn = el("button", "vo-instalar", "💻 Instalar Sofi en esta computadora");
      btn.type = "button";
      btn.onclick = () => {
        medir("sofi_volver_instalar_click", { dispositivo: tipo });
        window.open(urlApp, "_blank", "noopener");
      };
      card.appendChild(btn);
    }
    const linea = el("p", "vo-burbuja");
    linea.append(esMovil ? "O entra a " : "Cuando quieras, entra a ", Object.assign(document.createElement("b"), { textContent: "sanitasperu.com" }),
                 " y toca la burbuja de Sofi 💬 (abajo a la derecha).");
    card.appendChild(linea);
    const cerrar = el("button", "vo-cerrar", "Entendido");
    cerrar.type = "button";
    cerrar.onclick = () => { medir("sofi_volver_cerrada", { dispositivo: tipo }); card.remove(); };
    card.appendChild(cerrar);

    const acciones = $cuerpo.querySelectorAll(".acciones-cierre");
    const ancla = acciones.length ? acciones[acciones.length - 1] : null;
    if (ancla) $cuerpo.insertBefore(card, ancla); else $cuerpo.appendChild(card);
    if (estaCercaDelFinal() || ancla) card.scrollIntoView({ block: "nearest", behavior: "smooth" });
    medir("sofi_volver_mostrada", { dispositivo: tipo, origen: origenApertura });
  }

  // "Puedes salir": que la persona sepa que no tiene que quedarse mirando la pantalla (igual que en WhatsApp).
  // Se muestra una sola vez por conversación.
  function avisoPuedesSalir() {
    const clave = "sanitas_webchat_aviso_salir_" + conversacionIdActual;
    try { if (sessionStorage.getItem(clave) || localStorage.getItem(clave)) return; } catch (e) { /* sin almacenamiento */ }
    if (avisoPuedesSalir.mostrado === conversacionIdActual) return;
    avisoPuedesSalir.mostrado = conversacionIdActual;
    try { localStorage.setItem(clave, "1"); } catch (e) { /* nada */ }
    agregarMensaje("🔔 Puedes salir del chat tranquilo: cuando el asesor te responda te avisaremos con una notificación o un SMS a tu celular.", "sistema");
  }

  // ---------------------------------------------------------------------
  // Teaser de Sofi: mensaje con 4 accesos rápidos justo encima de la burbuja. Se configura (y se apaga) desde
  // el Editor; la configuración llega con /widget/textos. Reglas: aparece a los N segundos; no aparece si ya
  // abrió el chat en esta visita, si lo cerró (en esta visita o durante N días), en las páginas excluidas, ni
  // con el chat abierto. No toca la burbuja (imagen, tamaño y posición son los de siempre).
  // ---------------------------------------------------------------------
  const $teaser = root.querySelector(".sofi-teaser");
  const CLAVE_TEASER_CERRADO = "sofi_teaser_cerrado";
  const CLAVE_TEASER_HASTA = "sofi_teaser_cerrado_hasta";
  let teaserVisible = false;
  let teaserProgramado = false;

  function leerSesion(k) { try { return sessionStorage.getItem(k); } catch (e) { return null; } }
  function leerLocal(k) { try { return localStorage.getItem(k); } catch (e) { return null; } }

  function rutaExcluida(rutas) {
    const ruta = window.location.pathname.replace(/\/+$/, "") || "/";
    return (rutas || []).some((r) => {
      const base = r.replace(/\/+$/, "") || "/";
      return base === "/" ? ruta === "/" : (ruta === base || ruta.startsWith(base + "/"));
    });
  }
  function teaserPermitido(cfg) {
    if (!cfg || !cfg.activo || !(cfg.opciones || []).length) return false;
    if (panelAbierto || leerSesion(CLAVE_CHAT_ABIERTO) || leerSesion(CLAVE_TEASER_CERRADO)) return false;
    const hasta = Number(leerLocal(CLAVE_TEASER_HASTA) || 0);
    if (hasta && Date.now() < hasta) return false;
    if (host.classList.contains("movil") && !cfg.en_celular) return false;
    if (rutaExcluida(cfg.rutas_excluidas)) return false;
    if ($burbuja.classList.contains("oculta") || !$burbuja.getBoundingClientRect().width) return false;
    return true;
  }

  let cfgTeaser = null;        // configuración, una vez cumplido el tiempo de espera
  let teaserArmado = false;    // contenido (texto y botones) ya puesto
  let teaserMedido = false;    // "sofi_teaser_shown" se mide una sola vez por página

  // ¿El teaser taparía alguno de los elementos que no debe tapar (p. ej. el botón principal del banner)?
  function tapariaElementos(caja) {
    const selectores = (cfgTeaser && cfgTeaser.no_tapar) || [];
    for (const sel of selectores) {
      let els = [];
      try { els = document.querySelectorAll(sel); } catch (e) { continue; }   // selector mal escrito: se ignora
      for (const el of els) {
        const r = el.getBoundingClientRect();
        if (!r.width || !r.height) continue;
        if (r.left < caja.right + 8 && r.right > caja.left - 8 && r.top < caja.bottom + 8 && r.bottom > caja.top - 8) return true;
      }
    }
    return false;
  }

  function armarTeaser() {
    if (teaserArmado) return;
    teaserArmado = true;
    try {
      const fuente = getComputedStyle(document.body).fontFamily;
      if (fuente) $teaser.style.setProperty("--sofi-fuente", fuente);   // la tipografía del portal
    } catch (e) { /* nada */ }
    $teaser.querySelector(".st-msg").textContent = cfgTeaser.mensaje || "Hola, soy Sofi. ¿En qué te ayudo hoy?";
    const $chips = $teaser.querySelector(".st-chips");
    $chips.innerHTML = "";
    (cfgTeaser.opciones || []).forEach((o) => {
      etiquetasIntencion[o.intent] = o.label;
      const b = document.createElement("button");
      b.type = "button";
      b.className = "st-chip";
      b.textContent = o.label;
      b.addEventListener("click", (e) => {
        e.stopPropagation();
        medir("sofi_teaser_chip_click", { intent: o.intent });
        ocultarTeaser();
        abrirConFuente("teaser", "teaser", o.intent);
      });
      $chips.appendChild(b);
    });
    armarPromoApp();
  }

  // Pie del teaser: invitación a instalar el app. En la computadora, un QR para instalarla en el celular y un botón
  // para instalarla en ESA computadora (Chrome / Edge / Safari en Mac); en el celular, un botón que abre la
  // instalación (/app, en otra pestaña: el navegador solo deja instalarla desde su propio dominio). No sale si ya está dentro del app. Se apaga desde el Editor
  // (teaser_promo_app). Se cuenta en el dashboard (panel «App»): vieron, tocaron, llegaron e instalaron.
  let promoOrigen = null;
  function contarPromo(evento, origen) {
    origen = origen || promoOrigen;
    if (!origen) return;
    medir("sofi_teaser_app_" + evento, { origen });
    try {
      fetch(`${API_BASE}/widget/promo-app`, { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ evento, origen }), keepalive: true }).catch(() => {});
    } catch (e) { /* nada */ }
  }
  function armarPromoApp() {
    const $app = $teaser.querySelector(".st-app");
    $app.innerHTML = "";
    $app.hidden = true;
    promoOrigen = null;
    if (!cfgTeaser.promo_app || enLaAppSofi()) return;
    const urlApp = `${API_BASE || window.location.origin}/app?instalar=1`;
    $app.addEventListener("click", (e) => e.stopPropagation());   // el pie no abre el chat
    if (host.classList.contains("movil")) {
      promoOrigen = "teaser_boton";
      const b = document.createElement("button");
      b.type = "button";
      b.className = "st-app-btn";
      b.textContent = "📲 Agregar Sofi a mi pantalla de inicio";
      b.addEventListener("click", () => {
        contarPromo("clic");
        window.open(`${urlApp}&origen=teaser_boton`, "_blank", "noopener");
      });
      $app.appendChild(b);
    } else {
      promoOrigen = "teaser_qr";
      const img = document.createElement("img");
      img.src = `${API_BASE}/widget/qr-app.svg`;   // lo arma el servidor con su propia dirección
      img.width = 72;
      img.height = 72;   // tamaño fijo: el teaser se ubica antes de que cargue la imagen
      img.alt = "Código QR para instalar a Sofi en tu celular";
      const texto = document.createElement("div");
      const titulo = document.createElement("b");
      titulo.textContent = "📲 Tenme en tu celular";
      // También en esta computadora: así el cliente nos escribe desde la PC con un clic, sin buscar la web.
      const pc = document.createElement("button");
      pc.type = "button";
      pc.className = "st-app-pc";
      pc.textContent = "💻 O instálame en esta PC";
      pc.addEventListener("click", () => {
        contarPromo("clic", "teaser_pc");
        window.open(`${urlApp}&origen=teaser_pc`, "_blank", "noopener");
      });
      texto.append(titulo, "Escanea con la cámara y agrégame a tu pantalla de inicio.", document.createElement("br"), pc);
      $app.append(img, texto);
    }
    $app.hidden = false;
  }

  // Decide si el teaser se ve ahora y dónde. Se llama al cumplirse la espera, al hacer scroll y al cambiar el tamaño.
  function actualizarTeaser() {
    if (!cfgTeaser) return;
    if (!teaserPermitido(cfgTeaser)) { ocultarTeaser(); return; }
    armarTeaser();
    const r = $burbuja.getBoundingClientRect();
    const k = parseFloat(getComputedStyle(host).getPropertyValue("--k")) || 1;
    const estabaVisible = teaserVisible;
    $teaser.hidden = false;
    if (!estabaVisible) $teaser.classList.add("midiendo");
    const ancho = $teaser.offsetWidth * k, alto = $teaser.offsetHeight * k;
    const vw = document.documentElement.clientWidth || window.innerWidth;
    const left = Math.max(8 * k, Math.min(r.right, vw - 8 * k) - ancho);   // alineado al borde derecho de la burbuja
    const top = r.top - 12 * k - alto;                                       // 12px sobre el borde superior de la burbuja
    const caja = { left, top, right: left + ancho, bottom: top + alto };
    if (top < 4 || tapariaElementos(caja)) {   // no entra o taparía algo importante: espera (sin darlo por cerrado)
      $teaser.classList.remove("midiendo");
      ocultarTeaser();
      return;
    }
    $teaser.style.left = left + "px";
    $teaser.style.top = top + "px";
    // La cola apunta al centro de la burbuja (sin salirse de los bordes redondeados).
    const centro = (r.left + r.width / 2 - left) / k - 7;
    $teaser.style.setProperty("--cola-x", Math.max(22, Math.min($teaser.offsetWidth - 36, centro)) + "px");
    $teaser.classList.remove("midiendo");
    if (!estabaVisible) {
      teaserVisible = true;
      requestAnimationFrame(() => $teaser.classList.add("visible"));
      if (!teaserMedido) { teaserMedido = true; medir("sofi_teaser_shown", {}); contarPromo("visto"); }
    }
  }
  let rafTeaser = 0;
  function reposicionar() {
    if (!cfgTeaser || rafTeaser) return;
    rafTeaser = requestAnimationFrame(() => { rafTeaser = 0; actualizarTeaser(); });
  }
  window.addEventListener("resize", reposicionar);
  window.addEventListener("scroll", reposicionar, { passive: true });

  function ocultarTeaser() {
    if (!teaserVisible && $teaser.hidden) return;
    teaserVisible = false;
    $teaser.classList.remove("visible", "midiendo");
    $teaser.hidden = true;
  }
  function cerrarTeaser(cfg) {
    medir("sofi_teaser_closed", {});
    ocultarTeaser();
    try { sessionStorage.setItem(CLAVE_TEASER_CERRADO, "1"); } catch (e) { /* nada */ }
    const dias = Number((cfg && cfg.dias_sin_mostrar) || 0);
    if (dias > 0) { try { localStorage.setItem(CLAVE_TEASER_HASTA, String(Date.now() + dias * 86400000)); } catch (e) { /* nada */ } }
  }
  function iniciarTeaser(cfg) {
    if (teaserProgramado || !cfg || !cfg.activo) return;
    teaserProgramado = true;
    $teaser.querySelector(".st-cerrar").addEventListener("click", (e) => { e.stopPropagation(); cerrarTeaser(cfg); });
    // Clic en el cuerpo del mensaje (fuera de los botones) = abrir el chat sin intención.
    $teaser.addEventListener("click", () => {
      medir("sofi_teaser_body_click", {});
      ocultarTeaser();
      abrirConFuente("teaser", "teaser", null);
    });
    document.addEventListener("keydown", (e) => { if (e.key === "Escape" && teaserVisible) cerrarTeaser(cfg); });
    setTimeout(() => { cfgTeaser = cfg; actualizarTeaser(); }, Math.max(0, Number(cfg.retraso_ms) || 0));
  }

  // "Continuar mi consulta anterior": el cliente volvió dentro de las 24 h del cierre. Salta el menú y vuelve a
  // la misma campaña (y al mismo asesor, si está disponible).
  function quitarRetomar() {
    $cuerpo.querySelectorAll(".retomar").forEach((x) => x.remove());
  }
  function mostrarRetomar(p) {
    if (!p || !p.anterior_id) return;
    quitarRetomar();
    const card = document.createElement("div");
    card.className = "retomar";
    const texto = document.createElement("p");
    const hace = p.hace_min < 60 ? `hace ${p.hace_min} min` : `hace ${Math.round(p.hace_min / 60)} h`;
    texto.textContent = `¿Vienes por tu consulta de ${p.campana} (${hace})? Puedes continuarla sin pasar por el menú` +
      (p.asesor ? `, con ${p.asesor} si está disponible.` : ".");
    const si = document.createElement("button");
    si.type = "button";
    si.textContent = "↩️ Continuar mi consulta anterior";
    si.onclick = () => {
      if (!ws || ws.readyState !== WebSocket.OPEN) return;
      medir("sofi_retomar", { campana: p.campana });
      card.remove();
      enviar({ type: "retomar_conversacion", payload: { anterior_id: p.anterior_id } });
    };
    const no = document.createElement("button");
    no.type = "button";
    no.className = "ret-no";
    no.textContent = "No, es otra consulta";
    no.onclick = () => card.remove();
    const fila = document.createElement("div");
    fila.className = "ret-acciones";
    fila.appendChild(si);
    fila.appendChild(no);
    card.appendChild(texto);
    card.appendChild(fila);
    $cuerpo.appendChild(card);
    if (estaCercaDelFinal()) card.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }

  function agregarAccionesCierre() {
    const cont = document.createElement("div");
    cont.className = "acciones-cierre";

    const btnNueva = document.createElement("button");
    btnNueva.textContent = "🔄 Iniciar nueva conversación";
    btnNueva.onclick = () => {
      cont.remove();
      $cuerpo.innerHTML = "";
      enviar({ type: "iniciar_nueva_conversacion", payload: {} });
    };

    const btnCambiarDatos = document.createElement("button");
    btnCambiarDatos.className = "secundario";
    btnCambiarDatos.textContent = "🧹 Cambiar mis datos (nombre/celular)";
    btnCambiarDatos.onclick = () => {
      cont.remove();
      if (conAsesor()) {   // botón viejo de un cierre anterior: ya hay otra conversación en curso
        agregarMensaje("ℹ️ No puedes cambiar tus datos mientras un asesor te atiende. Podrás hacerlo cuando termine la conversación.", "sistema");
        scrollAlFinal();
        return;
      }
      $cuerpo.innerHTML = "";
      enviar({ type: "reiniciar_datos", payload: {} });
    };

    cont.appendChild(btnNueva);
    cont.appendChild(btnCambiarDatos);
    $cuerpo.appendChild(cont);
    scrollAlFinal();
  }

  // Aviso "tu asesor no está" (desconectado o en pausa): el cliente elige esperarle o, si hay alguien disponible
  // en la misma campaña, que lo atienda otro asesor. Los botones son de un solo uso y se quitan si la
  // conversación cambia (reasignada, devuelta al bot o cerrada).
  function quitarAccionesAusente() {
    $cuerpo.querySelectorAll(".acciones-ausente").forEach((el) => el.remove());
  }
  function mostrarAvisoAusente(p) {
    quitarAccionesAusente();
    agregarMensaje(p.texto, "bot");
    const cont = document.createElement("div");
    cont.className = "acciones-ausente";
    const elegir = (accion) => {
      cont.remove();
      enviar({ type: "elegir_ante_ausencia", payload: { accion: accion } });
    };
    const btnEsperar = document.createElement("button");
    btnEsperar.textContent = `⏳ Esperar a ${p.asesor_nombre || "mi asesor"}`;
    btnEsperar.onclick = () => elegir("esperar");
    if (p.puede_reasignar) {
      const btnOtro = document.createElement("button");
      btnOtro.textContent = "🔄 Que me atienda otro asesor";
      btnOtro.onclick = () => elegir("reasignar");
      cont.appendChild(btnOtro);
      btnEsperar.className = "secundario";
    }
    cont.appendChild(btnEsperar);
    $cuerpo.appendChild(cont);
    scrollAlFinal();
  }

  // Botón "📍 Compartir mi ubicación" (opción con accion:"ubicacion", ver bot_engine.py captura_ubicacion).
  // Pide la posición con alta precisión y se la manda al servidor; si falla (permiso denegado, sin señal,
  // tiempo agotado, navegador sin soporte) avisa el motivo y el servidor responde con un mensaje claro
  // y el botón de nuevo, para reintentar.
  function pedirUbicacion(btn, cont) {
    const enviarError = (motivo) => {
      enviar({ type: "ubicacion_error", payload: { motivo: motivo } });
      cont.remove();
    };
    if (!navigator.geolocation) { enviarError("no_soportado"); return; }
    const textoOriginal = btn.textContent;
    btn.disabled = true;
    btn.textContent = "⏳ Obteniendo tu ubicación…";
    // Por si el navegador nunca llama a ninguno de los dos callbacks (pasa con algunos permisos en espera).
    const respaldo = setTimeout(() => {
      btn.disabled = false;
      btn.textContent = textoOriginal;
    }, 30000);
    navigator.geolocation.getCurrentPosition(
      (pos) => {
        clearTimeout(respaldo);
        agregarMensaje("📍 Ubicación compartida", "usuario");
        enviar({ type: "ubicacion_compartida", payload: {
          lat: pos.coords.latitude, lng: pos.coords.longitude, precision: pos.coords.accuracy } });
        cont.remove();
      },
      (err) => {
        clearTimeout(respaldo);
        enviarError(err && err.code === 1 ? "denegado" : err && err.code === 3 ? "timeout" : "no_disponible");
      },
      { enableHighAccuracy: true, timeout: 20000, maximumAge: 0 }
    );
  }

  // "🗺️ Elegir en el mapa": abre /mapa/mapa.html (Leaflet + OpenStreetMap, servido por la API) en un iframe que cubre
  // el panel. Leaflet necesita su CSS y el Shadow DOM del widget no lo recibiría; el iframe lo evita. La página devuelve
  // lat/lng por postMessage; solo se aceptan mensajes de ESE iframe y del origen de la API.
  let mapaAbierto = null;
  function abrirMapa(cont) {
    if (mapaAbierto) return;
    let origenApi;
    try { origenApi = new URL(API_BASE || window.location.origin, window.location.href).origin; }
    catch (e) { origenApi = window.location.origin; }
    const overlay = document.createElement("div");
    overlay.className = "mapa-overlay";
    const iframe = document.createElement("iframe");
    iframe.setAttribute("allow", "geolocation");
    iframe.setAttribute("title", "Elegir el lugar en el mapa");
    iframe.src = `${origenApi}/mapa/mapa.html`;
    overlay.appendChild(iframe);
    const cerrar = () => {
      window.removeEventListener("message", alMensaje);
      overlay.remove();
      mapaAbierto = null;
    };
    function alMensaje(e) {
      if (e.source !== iframe.contentWindow || e.origin !== origenApi) return;
      const d = e.data || {};
      if (d.tipo !== "sanitas_mapa") return;
      if (d.accion === "cancelar") { cerrar(); return; }
      if (d.accion === "confirmar") {
        const lat = Number(d.lat), lng = Number(d.lng);
        if (!isFinite(lat) || !isFinite(lng)) return;
        cerrar();
        agregarMensaje("🗺️ Lugar elegido en el mapa", "usuario");
        enviar({ type: "ubicacion_compartida", payload: { lat: lat, lng: lng, precision: null, origen: "mapa" } });
        cont.remove();
      }
    }
    window.addEventListener("message", alMensaje);
    mapaAbierto = overlay;
    $panel.appendChild(overlay);
  }

  function agregarOpciones(opciones) {
    const cont = document.createElement("div");
    cont.className = "opciones";
    (opciones || []).forEach((op) => {
      const btn = document.createElement("button");
      btn.textContent = op.label;
      if (op.accion === "ubicacion") {
        btn.onclick = () => pedirUbicacion(btn, cont);
        cont.appendChild(btn);
        return;
      }
      if (op.accion === "mapa") {
        btn.onclick = () => abrirMapa(cont);
        cont.appendChild(btn);
        return;
      }
      btn.onclick = () => {
        agregarMensaje(op.label, "usuario");
        enviar({ type: "click_opcion", payload: { opcion_codigo: op.id || op.label } });
        cont.remove();
      };
      cont.appendChild(btn);
    });
    $cuerpo.appendChild(cont);
    scrollAlFinal();
  }

  // Botones de "Reenviar código"/WhatsApp durante la verificación de
  // celular (nodo webchat_valida_pide_codigo). No se quitan solos al hacer
  // clic (a diferencia de agregarOpciones) porque la persona puede querer
  // reenviar más de una vez; en vez de eso se reemplazan por completo cada
  // vez que llega un nuevo mensaje_bot, para no ir apilando botones viejos
  // cuando el flujo vuelve a pedir el código (ver ws.onmessage).
  let $otpAccionesActual = null;
  let otpTimerId = null;

  // Antes de que se pueda pedir un reenvío hay que esperar este tiempo —
  // a veces el SMS solo tarda unos segundos en llegar y reenviar de
  // inmediato es innecesario. Se muestra como cuenta regresiva en el botón.
  const OTP_ESPERA_REENVIO_SEGUNDOS = 30;

  // --- Verificación por WhatsApp (respaldo del SMS) --------------------------
  const WA_APARECE_SEGUNDOS = 20;   // tras este tiempo sin SMS se ofrece "Verificar con WhatsApp"
  const WA_SONDEO_MS = 3000;
  let waTimerAparece = null;
  let waSondeoId = null;
  let waExpiraId = null;
  let waCard = null;
  let waBotonVisible = false;
  let waCodigoActual = null;

  function waDetenerTimers() {
    if (waTimerAparece) { clearTimeout(waTimerAparece); waTimerAparece = null; }
    if (waSondeoId) { clearInterval(waSondeoId); waSondeoId = null; }
    if (waExpiraId) { clearTimeout(waExpiraId); waExpiraId = null; }
  }

  function waLimpiar() {
    waDetenerTimers();
    if (waCard) { waCard.remove(); waCard = null; }
    waBotonVisible = false;
    waCodigoActual = null;
  }

  function waPedirCodigo() {
    waDetenerTimers();
    waCodigoActual = null;
    if (waCard) waCard.remove();
    waCard = document.createElement("div");
    waCard.className = "wa-card";
    waCard.innerHTML = '<h4>Verificar con WhatsApp</h4><p>Preparando tu código…</p>';
    $cuerpo.appendChild(waCard);
    scrollAlFinal();
    enviar({ type: "iniciar_verificacion_whatsapp", payload: { con_qr: esComputador } });
  }

  function waMostrarCodigo(p) {
    if (!waCard) return;
    waCodigoActual = p.codigo;
    waCard.innerHTML = "";
    const h = document.createElement("h4");
    h.textContent = "💬 Verifica con WhatsApp";
    waCard.appendChild(h);

    const instr = document.createElement("p");
    if (esComputador && p.qr) {
      instr.textContent = "Escanea este QR con tu celular y envía el mensaje que aparece, sin cambiarlo. " +
        "Debe ser desde el celular que registraste.";
      waCard.appendChild(instr);
      const img = document.createElement("img");
      img.src = p.qr;
      img.alt = "Código QR para verificar por WhatsApp";
      waCard.appendChild(img);
    } else {
      instr.textContent = "Toca el botón, se abrirá WhatsApp con el mensaje listo. Envíalo sin cambiarlo, " +
        "desde el celular que registraste.";
      waCard.appendChild(instr);
      const a = document.createElement("a");
      a.className = "wa-abrir";
      a.href = p.enlace;
      a.target = "_blank";
      a.rel = "noopener";
      a.textContent = "Abrir WhatsApp";
      waCard.appendChild(a);
    }
    const cod = document.createElement("div");
    cod.className = "wa-codigo";
    cod.textContent = p.texto;
    waCard.appendChild(cod);
    const est = document.createElement("div");
    est.className = "wa-estado";
    est.textContent = "⏳ Esperando confirmación…";
    waCard.appendChild(est);
    scrollAlFinal();

    waSondeoId = setInterval(() => {
      if (waCodigoActual) enviar({ type: "consultar_verificacion_whatsapp", payload: { codigo: waCodigoActual } });
    }, WA_SONDEO_MS);
    waExpiraId = setTimeout(() => waVencido(), (p.expira_seg || 300) * 1000);
  }

  function waVencido(texto) {
    if (!waCard) return;
    waDetenerTimers();
    waCodigoActual = null;
    waCard.innerHTML = "";
    const p = document.createElement("p");
    p.textContent = texto || "El código venció. Puedes generar uno nuevo.";
    waCard.appendChild(p);
    const b = document.createElement("button");
    b.className = "wa-nuevo";
    b.textContent = "Generar código nuevo";
    b.onclick = () => waPedirCodigo();
    waCard.appendChild(b);
  }

  function waCompletado() {
    waDetenerTimers();
    waCodigoActual = null;
    if (waCard) {
      waCard.innerHTML = '<div class="wa-estado ok">✅ Celular verificado</div>';
      const c = waCard;
      setTimeout(() => { if (waCard === c) { c.remove(); waCard = null; } }, 4000);
    }
    waBotonVisible = false;
  }

  // WebOTP (Chrome en Android): si el SMS trae "@<dominio de esta página> #código", el navegador ofrece
  // completarlo con un toque, sin tener que buscar el SMS. En otros navegadores no hace nada.
  let otpWebAbort = null;
  function escucharCodigoWebOtp() {
    if (otpWebAbort || !("OTPCredential" in window) || !navigator.credentials) return;
    let abort;
    try { abort = new AbortController(); } catch (e) { return; }
    otpWebAbort = abort;
    navigator.credentials.get({ otp: { transport: ["sms"] }, signal: abort.signal })
      .then((otp) => {
        if (otpWebAbort !== abort) return;
        otpWebAbort = null;
        if (!otp || !otp.code || !$otpAccionesActual) return;
        $textoInput.value = otp.code;
        actualizarIconoEnviar();
        enviarTexto();
      })
      .catch(() => { if (otpWebAbort === abort) otpWebAbort = null; });
  }

  function quitarAccionesOtp() {
    if (otpWebAbort) { try { otpWebAbort.abort(); } catch (e) { /* nada */ } otpWebAbort = null; }
    $textoInput.removeAttribute("autocomplete");
    $textoInput.removeAttribute("inputmode");
    if (waTimerAparece) { clearTimeout(waTimerAparece); waTimerAparece = null; }
    if (otpTimerId) {
      clearInterval(otpTimerId);
      otpTimerId = null;
    }
    if ($otpAccionesActual) {
      $otpAccionesActual.remove();
      $otpAccionesActual = null;
    }
  }

  function escaparHtmlOtp(t) {
    return String(t || "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  function agregarAccionesOtp(p) {
    p = p || {};
    quitarAccionesOtp();
    // El teclado del celular ofrece el código que llegó por SMS (iPhone: "De Mensajes"; Android: sugerencia).
    $textoInput.setAttribute("autocomplete", "one-time-code");
    $textoInput.setAttribute("inputmode", "numeric");
    escucharCodigoWebOtp();
    const cont = document.createElement("div");
    cont.className = "opciones";

    // A qué número se mandó y dónde buscarlo (muchos SMS de códigos caen en "Spam" o "Desconocidos").
    const ayuda = document.createElement("div");
    ayuda.className = "otp-ayuda" + (p.otp_ayuda_pedida ? " pedida" : "");
    ayuda.innerHTML = p.otp_ayuda_pedida
      ? "🙋 Si el código sigue sin llegar, toca «No me llega el código» para continuar."
      : (p.otp_celular ? `Lo enviamos al <b>${escaparHtmlOtp(p.otp_celular)}</b>. ` : "")
        + "Si no lo ves en unos segundos, revisa <b>Spam / Mensajes no deseados</b> (Android) "
        + "o <b>Remitentes desconocidos</b> (iPhone).";
    cont.appendChild(ayuda);

    const btnReenviar = document.createElement("button");
    btnReenviar.disabled = true;
    btnReenviar.onclick = () => {
      btnReenviar.disabled = true;
      enviar({ type: "reenviar_otp", payload: {} });
    };
    cont.appendChild(btnReenviar);

    let restante = OTP_ESPERA_REENVIO_SEGUNDOS;
    const actualizarCuentaRegresiva = () => {
      if (restante <= 0) {
        btnReenviar.textContent = "🔁 Reenviar código";
        btnReenviar.disabled = false;
        clearInterval(otpTimerId);
        otpTimerId = null;
        return;
      }
      btnReenviar.textContent = `🔁 Reenviar código (${restante}s)`;
      restante--;
    };
    actualizarCuentaRegresiva();
    otpTimerId = setInterval(actualizarCuentaRegresiva, 1000);

    // "Verificar con WhatsApp": aparece a los WA_APARECE_SEGUNDOS sin que llegue el SMS
    // (o de inmediato si ya había aparecido antes en esta verificación).
    const btnWhatsapp = document.createElement("button");
    btnWhatsapp.className = "otp-wa";
    btnWhatsapp.textContent = "💬 Verificar con WhatsApp (sin SMS)";
    btnWhatsapp.style.display = "none";
    btnWhatsapp.onclick = () => {
      agregarMensaje("💬 Verificar con WhatsApp", "usuario");
      waPedirCodigo();
    };
    cont.appendChild(btnWhatsapp);
    const mostrarBotonWa = () => { waBotonVisible = true; btnWhatsapp.style.display = ""; scrollAlFinal(); };
    if (waBotonVisible) mostrarBotonWa();
    else waTimerAparece = setTimeout(mostrarBotonWa, WA_APARECE_SEGUNDOS * 1000);

    // A diferencia de "Reenviar", este botón está disponible desde
    // el primer intento (sin esperar ni contador) -- si la persona se dio
    // cuenta de que escribió mal su celular, no tiene sentido hacerla
    // esperar un reenvío que de todas formas va a fallar.
    const btnCambiarCelular = document.createElement("button");
    btnCambiarCelular.textContent = "✏️ Cambiar celular";
    btnCambiarCelular.onclick = () => {
      btnCambiarCelular.disabled = true;
      agregarMensaje("✏️ Cambiar celular", "usuario");
      enviar({ type: "modificar_celular", payload: {} });
    };
    cont.appendChild(btnCambiarCelular);

    // Tras 2 reenvíos: "No me llega el código" -> sigue SIN validar el celular (nov-2026, antes esperaba a que un
    // supervisor lo validara y casi nunca pasaba). Destacado en naranja y a lo ancho para que se vea.
    if (p.otp_puede_ayuda) {
      const btnAyuda = document.createElement("button");
      btnAyuda.className = "otp-sin-codigo";
      btnAyuda.textContent = "🙋 No me llega el código, continuar";
      btnAyuda.onclick = () => {
        btnAyuda.disabled = true;
        btnAyuda.textContent = "Un momento…";
        agregarMensaje("🙋 No me llega el código", "usuario");
        enviar({ type: "pedir_validacion_manual", payload: {} });
      };
      cont.appendChild(btnAyuda);
    }

    $cuerpo.appendChild(cont);
    $otpAccionesActual = cont;
    scrollAlFinal();
  }

  // Borrador del formulario en curso — se guarda en localStorage (sobrevive a
  // reconexiones y recargas de página, aunque no se comparte entre
  // navegadores/dispositivos). Se identifica por la lista de variables del
  // formulario, para no restaurar datos de un formulario distinto.
  const CLAVE_BORRADOR_FORMULARIO = "sanitas_webchat_formulario_borrador";

  function guardarBorradorFormulario(campos, valores) {
    try {
      localStorage.setItem(CLAVE_BORRADOR_FORMULARIO, JSON.stringify({
        variables: (campos || []).map((c) => c.variable),
        valores,
      }));
    } catch (e) { /* localStorage lleno/bloqueado — no es crítico, se sigue sin borrador */ }
  }

  function leerBorradorFormulario(campos) {
    try {
      const guardado = JSON.parse(localStorage.getItem(CLAVE_BORRADOR_FORMULARIO) || "null");
      if (!guardado) return null;
      const variablesActuales = (campos || []).map((c) => c.variable).join(",");
      if (guardado.variables.join(",") !== variablesActuales) return null; // es de otro formulario
      return guardado.valores || null;
    } catch (e) {
      return null;
    }
  }

  function borrarBorradorFormulario() {
    try { localStorage.removeItem(CLAVE_BORRADOR_FORMULARIO); } catch (e) { /* no crítico */ }
  }

  function agregarFormulario(campos) {
    const form = document.createElement("form");
    form.className = "formulario";
    const borrador = leerBorradorFormulario(campos);

    function guardarBorradorActual() {
      const valores = {};
      (campos || []).forEach((c) => { valores[c.variable] = form.elements[c.variable].value; });
      guardarBorradorFormulario(campos, valores);
    }

    (campos || []).forEach((campo) => {
      const label = document.createElement("label");
      label.textContent = campo.label + (campo.obligatorio ? " *" : "");
      form.appendChild(label);

      if (campo.tipo === "horario_semanal") {
        // Compuesto (día desde/hasta + hora desde/hasta) en vez de texto
        // libre, para que quede siempre en un formato consistente
        // ("Lunes a Viernes de 07:00 a 17:00") sin que el usuario lo escriba
        // mal a mano.
        const DIAS_SEMANA = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"];
        const cont = document.createElement("div");
        cont.className = "campo-compuesto";
        cont.style.cssText = "display:flex;flex-wrap:wrap;gap:5px;align-items:center;";

        const selDesde = document.createElement("select");
        const selHasta = document.createElement("select");
        DIAS_SEMANA.forEach((d) => {
          const o1 = document.createElement("option"); o1.value = d; o1.textContent = d; selDesde.appendChild(o1);
          const o2 = document.createElement("option"); o2.value = d; o2.textContent = d; selHasta.appendChild(o2);
        });
        const horaDesde = document.createElement("input"); horaDesde.type = "time";
        const horaHasta = document.createElement("input"); horaHasta.type = "time";
        selDesde.value = "Lunes";
        selHasta.value = "Viernes";
        horaDesde.value = "07:00";
        horaHasta.value = "17:00";

        const hidden = document.createElement("input");
        hidden.type = "hidden";
        hidden.name = campo.variable;

        function recomponerHorario() {
          hidden.value = selDesde.value === selHasta.value
            ? `${selDesde.value} de ${horaDesde.value} a ${horaHasta.value}`
            : `${selDesde.value} a ${selHasta.value} de ${horaDesde.value} a ${horaHasta.value}`;
        }

        // Si había un borrador guardado, intenta reconstruir los selectores
        // a partir del texto compuesto guardado (ej. "Lunes a Viernes de
        // 07:00 a 17:00"); si no calza el formato, se queda con los valores
        // por defecto de arriba.
        if (borrador && borrador[campo.variable]) {
          const m = /^(.+?) de (\d{2}:\d{2}) a (\d{2}:\d{2})$/.exec(borrador[campo.variable]);
          if (m) {
            const rango = /^(.+?) a (.+)$/.exec(m[1]);
            if (rango && DIAS_SEMANA.includes(rango[1]) && DIAS_SEMANA.includes(rango[2])) {
              selDesde.value = rango[1];
              selHasta.value = rango[2];
            } else if (DIAS_SEMANA.includes(m[1])) {
              selDesde.value = m[1];
              selHasta.value = m[1];
            }
            horaDesde.value = m[2];
            horaHasta.value = m[3];
          }
        }

        [selDesde, selHasta, horaDesde, horaHasta].forEach((el) => {
          el.addEventListener("change", () => { recomponerHorario(); guardarBorradorActual(); });
        });
        recomponerHorario();

        cont.appendChild(selDesde);
        cont.appendChild(document.createTextNode(" a "));
        cont.appendChild(selHasta);
        cont.appendChild(document.createTextNode(" de "));
        cont.appendChild(horaDesde);
        cont.appendChild(document.createTextNode(" a "));
        cont.appendChild(horaHasta);
        cont.appendChild(hidden);
        form.appendChild(cont);
        return;
      }

      if (campo.tipo === "fecha_hora_programada") {
        // Día (hoy hasta +14) y hora en 24 h, SIEMPRE en hora de Lima (no la del dispositivo). Deja en un campo
        // oculto "AAAA-MM-DDTHH:MM", el formato que espera el servidor.
        const MESES = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"];
        const DIAS = ["dom", "lun", "mar", "mié", "jue", "vie", "sáb"];
        const ahoraLima = () => {
          const p = {};
          new Intl.DateTimeFormat("en-GB", { timeZone: "America/Lima", hourCycle: "h23", year: "numeric", month: "2-digit",
            day: "2-digit", hour: "2-digit", minute: "2-digit" }).formatToParts(new Date()).forEach((x) => { p[x.type] = x.value; });
          return { y: +p.year, m: +p.month, d: +p.day, h: +p.hour, mi: +p.minute };
        };
        const base = ahoraLima();
        const pad = (n) => String(n).padStart(2, "0");
        const cont = document.createElement("div");
        cont.className = "campo-compuesto";
        cont.style.cssText = "display:flex;flex-wrap:wrap;gap:6px;align-items:center;";
        const selDia = document.createElement("select");
        for (let i = 0; i <= 14; i++) {
          const f = new Date(Date.UTC(base.y, base.m - 1, base.d + i));
          const o = document.createElement("option");
          o.value = `${f.getUTCFullYear()}-${pad(f.getUTCMonth() + 1)}-${pad(f.getUTCDate())}`;
          o.textContent = (i === 0 ? "Hoy" : i === 1 ? "Mañana" : DIAS[f.getUTCDay()]) + ` ${f.getUTCDate()} ${MESES[f.getUTCMonth()]}`;
          selDia.appendChild(o);
        }
        const selHora = document.createElement("select");
        const selMin = document.createElement("select");
        for (let h = 0; h < 24; h++) { const o = document.createElement("option"); o.value = pad(h); o.textContent = pad(h); selHora.appendChild(o); }
        ["00", "15", "30", "45"].forEach((m) => { const o = document.createElement("option"); o.value = m; o.textContent = m; selMin.appendChild(o); });
        // Sugerencia inicial: dentro de ~2 horas, redondeada al próximo cuarto de hora.
        let t = base.h * 60 + base.mi + 120;
        t = Math.ceil(t / 15) * 15;
        selDia.selectedIndex = Math.min(14, Math.floor(t / 1440));
        t = t % 1440;
        selHora.value = pad(Math.floor(t / 60));
        selMin.value = pad(t % 60);
        const hidden = document.createElement("input");
        hidden.type = "hidden";
        hidden.name = campo.variable;
        const recomponer = () => { hidden.value = `${selDia.value}T${selHora.value}:${selMin.value}`; };
        if (borrador && borrador[campo.variable]) {
          const m = /^(\d{4}-\d{2}-\d{2})T(\d{2}):(\d{2})$/.exec(borrador[campo.variable]);
          if (m && [...selDia.options].some((o) => o.value === m[1]) && ["00", "15", "30", "45"].includes(m[3])) {
            selDia.value = m[1]; selHora.value = m[2]; selMin.value = m[3];
          }
        }
        [selDia, selHora, selMin].forEach((el) => el.addEventListener("change", () => { recomponer(); guardarBorradorActual(); }));
        recomponer();
        const dos = document.createElement("span");
        dos.textContent = ":";
        cont.appendChild(selDia);
        cont.appendChild(selHora);
        cont.appendChild(dos);
        cont.appendChild(selMin);
        cont.appendChild(hidden);
        form.appendChild(cont);
        const nota = document.createElement("small");
        nota.textContent = "Hora de Lima, formato 24 h.";
        nota.style.cssText = "display:block;color:#5b6b7b;margin-top:2px;";
        form.appendChild(nota);
        return;
      }

      let input;
      if (campo.tipo === "textarea") {
        input = document.createElement("textarea");
        input.rows = 3;
      } else if (campo.tipo === "opciones") {
        input = document.createElement("select");
        (campo.opciones || []).forEach((op) => {
          const opt = document.createElement("option");
          opt.value = op;
          opt.textContent = op;
          input.appendChild(opt);
        });
      } else if (campo.tipo === "fecha_hora") {
        input = document.createElement("input");
        input.type = "datetime-local";
      } else if (campo.tipo === "fecha") {
        input = document.createElement("input");
        input.type = "date";
      } else {
        input = document.createElement("input");
        input.type =
          campo.tipo === "numero" || campo.tipo === "telefono"
            ? "tel"
            : campo.tipo === "correo"
            ? "email"
            : "text";
      }
      input.name = campo.variable;
      input.required = !!campo.obligatorio;
      if (borrador && borrador[campo.variable] !== undefined) input.value = borrador[campo.variable];
      input.addEventListener("input", guardarBorradorActual);
      input.addEventListener("change", guardarBorradorActual);
      form.appendChild(input);
    });

    const btn = document.createElement("button");
    btn.type = "submit";
    btn.textContent = "Enviar";
    form.appendChild(btn);

    form.onsubmit = (e) => {
      e.preventDefault();
      const valores = {};
      (campos || []).forEach((c) => {
        let v = form.elements[c.variable].value;
        if (c.tipo === "fecha_hora" && v) {
          // "2026-09-25T14:30" (formato nativo del input) -> "25/09/2026 14:30"
          const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}:\d{2})/.exec(v);
          if (m) v = `${m[3]}/${m[2]}/${m[1]} ${m[4]}`;
        } else if (c.tipo === "fecha" && v) {
          // "2026-09-25" (formato nativo del input) -> "25/09/2026"
          const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(v);
          if (m) v = `${m[3]}/${m[2]}/${m[1]}`;
        }
        valores[c.variable] = v;
      });
      agregarMensaje("📋 Formulario enviado", "usuario");
      enviar({ type: "formulario_completado", payload: { valores } });
      borrarBorradorFormulario();
      form.remove();
    };

    $cuerpo.appendChild(form);
    scrollAlFinal();
  }

  // ---------------------------------------------------------------------
  // WebSocket
  // ---------------------------------------------------------------------
  function conectar() {
    if (ws && (ws.readyState === WebSocket.CONNECTING || ws.readyState === WebSocket.OPEN)) return;
    // Si el navegador bloquea el almacenamiento, al reconectar se usa la llave que ya teníamos en memoria
    // (si no, cada reconexión abriría una conversación nueva).
    let sesionToken = "";
    try { sesionToken = localStorage.getItem(CLAVE_SESION) || ""; } catch (e) { /* bloqueado */ }
    if (!sesionToken && sesionTokenActual) sesionToken = sesionTokenActual;
    sesionTokenActual = sesionToken;
    const parametrosWs = [];
    if (sesionToken) parametrosWs.push("sesion_token=" + encodeURIComponent(sesionToken));
    if (CANAL) parametrosWs.push("canal=" + CANAL);
    const url = `${WS_BASE}/ws/widget${parametrosWs.length ? "?" + parametrosWs.join("&") : ""}`;
    ws = new WebSocket(url);
    const esteWs = ws;   // para no confundir el cierre tardío de una conexión vieja con la actual

    ws.onopen = () => {
      conexionLista = false;
      intentosReconexion = 0;
      reconectando = false;
      // Solo informa el origen en la primera conexión de esta carga de página
      // (el servidor lo guarda únicamente si la conversación todavía no lo tiene).
      try {
        ws.send(JSON.stringify({ type: "registrar_origen",
                                 payload: { origen: origenApertura, pagina: window.location.pathname,
                                            host: window.location.hostname } }));
      } catch (e) { /* es solo una métrica */ }
      $estadoTexto.textContent = "En línea";
      $textoInput.disabled = false;
      $enviarBtn.disabled = false;
      actualizarIconoEnviar();
    };

    // Latido: sin tráfico por un rato, los balanceadores/navegadores cortan la
    // conexión y el widget tiene que reconectarse. Un mensaje liviano cada 25 s
    // la mantiene abierta.
    const latido = setInterval(() => {
      if (ws && ws.readyState === WebSocket.OPEN) {
        try { ws.send(JSON.stringify({ type: "ping", payload: {} })); } catch (e) { /* se reconecta solo */ }
      }
    }, 25000);

    ws.onclose = () => {
      clearInterval(latido);
      if (ws !== esteWs) return;   // ya se reemplazó (o se soltó por reposo): no tocar la conexión actual
      quitarEscribiendo();
      ws = null;
      conexionLista = false;
      if (cerradoManualmente || movidoAOtroDispositivo) {
        $textoInput.disabled = true;
        $enviarBtn.disabled = true;
        return;
      }
      if (enReposo) return;   // se soltó a propósito: se reconecta al volver (salirDeReposo)
      // Sin red el campo sigue habilitado: lo que escriba queda en cola y se envía al reconectar.

      reconectando = true;
      $estadoTexto.textContent = outbox.length ? "Sin conexión: se enviará al reconectar" : "Reconectando...";
      const espera = siguienteEsperaReconexion();
      intentosReconexion++;
      setTimeout(() => {
        if (!cerradoManualmente) conectar();
      }, espera);
    };

    ws.onerror = () => {
      $estadoTexto.textContent = "Error de conexión";
    };

    ws.onmessage = (event) => {
      const data = JSON.parse(event.data);
      const p = data.payload || {};
      // Cualquier evento (menos la confirmación de recibido) significa que ya llegó la respuesta.
      if (data.type !== "escribiendo" && data.type !== "mensaje_recibido_servidor") quitarEscribiendo();
      switch (data.type) {
        case "escribiendo":
          mostrarEscribiendo();
          break;
        case "aviso_cola":
          agregarMensaje(p.texto, "sistema");
          break;
        case "retomar_disponible":
          mostrarRetomar(p);
          break;
        case "espera_cola":
          mostrarEsperaCola(p);
          break;
        case "actualizacion_datos":
          mostrarActualizacionDatos(p);
          break;
        case "encuesta_satisfaccion":
          mostrarEncuesta(p);
          break;
        case "intencion_aplicada": {
          // Como si hubiera tocado el botón del menú: se muestra su elección y se quitan los botones del saludo.
          const ops = $cuerpo.querySelectorAll(".opciones");
          if (ops.length) ops[ops.length - 1].remove();
          agregarMensaje(etiquetasIntencion[p.intent] || INTENCIONES[p.intent] || p.intent, "usuario");
          break;
        }
        case "intencion_ignorada":
          medir("sofi_intent_ignored", { intent: p.intent });
          break;
        case "encuesta_resultado":
          resultadoEncuesta(p);
          break;
        case "archivo_reutilizado":
          // Archivos de su última solicitud que el cliente eligió reenviar (SCTR): se ven como enviados por él.
          agregarMensaje(`📎 ${p.nombre || "Archivo"}`, "usuario", urlArchivoWidget(p.ruta), p.ruta);
          break;
        case "traspaso_listo":
          if (p.para === "pc") { mostrarEnlacePc(p); break; }
          $qrImg.src = p.qr;
          $qrImg.style.display = "";
          $qrEstado.textContent = `Válido por ${Math.round(p.expira_seg / 60)} minutos y de un solo uso.`;
          clearTimeout(temporizadorQr);
          temporizadorQr = setTimeout(() => {
            $qrImg.style.display = "none";
            $qrEstado.textContent = "El código venció.";
            $qrRegenerar.style.display = "";
          }, p.expira_seg * 1000);
          break;
        case "traspaso_error":
          if (ayudaPcPendiente) { ayudaPcPendiente.textContent = "No pudimos generar el enlace. Inténtalo de nuevo en un momento."; ayudaPcPendiente = null; break; }
          $qrEstado.textContent = "No pudimos generar el código. Inténtalo de nuevo.";
          $qrRegenerar.style.display = "";
          break;
        case "cambiar_sesion":
          // Esta persona (mismo celular) ya tenía una conversación abierta desde otro navegador o enlace:
          // se guarda esa llave y se reconecta con ella; el servidor devuelve su historial.
          try { localStorage.setItem(CLAVE_SESION, p.sesion_token); } catch (e) { /* queda en memoria */ }
          sesionTokenActual = p.sesion_token;
          avisoUnion = p.aviso || "";
          $estadoTexto.textContent = "Recuperando tu conversación…";
          intentosReconexion = 0;
          if (ws) ws.close();
          break;
        case "sesion_en_otro_dispositivo": {
          movidoAOtroDispositivo = true;
          $qrPanel.classList.remove("visible");
          $textoInput.disabled = true;
          $enviarBtn.disabled = true;
          $estadoTexto.textContent = "Abierta en otro dispositivo";
          const aviso = document.createElement("div");
          aviso.className = "acciones-cierre";
          const texto = document.createElement("div");
          texto.className = "msg sistema";
          texto.textContent = "📱 Tu conversación continúa en otro dispositivo.";
          const btn = document.createElement("button");
          btn.textContent = "Continuar aquí";
          btn.onclick = () => { aviso.remove(); movidoAOtroDispositivo = false; conectar(); };
          aviso.appendChild(texto);
          aviso.appendChild(btn);
          $cuerpo.appendChild(aviso);
          scrollAlFinal();
          break;
        }
        case "sesion_iniciada":
          if (intencionPendiente) {
            const intencion = intencionPendiente;
            intencionPendiente = null;
            setTimeout(() => enviar({ type: "iniciar_intencion", payload: { intent: intencion } }), 0);
          }
          ultimaVisibilidadInformada = null;
          setTimeout(reportarVisibilidad, 0);
          $infoGuardada.classList.add("visible");
          if (!guardadaMostradaAlAbrir) { guardadaMostradaAlAbrir = true; mostrarGuardada(); }
          try { localStorage.setItem(CLAVE_SESION, p.sesion_token); } catch (e) { /* bloqueado: queda en memoria */ }
          sesionTokenActual = p.sesion_token;
          conversacionIdActual = p.conversacion_id;
          resetPrevio();
          revisarHistorialPrevio(1200);
          mostrarNoSoyYo(p.reconocido);
          atendidoPorAsesor = false;
          actualizarIconoEnviar();
          // Si es una reconexión, enseguida llega el "historial" (que redibuja todo y marca la conexión
          // lista). Si no llega, se da por lista y se envía lo pendiente.
          clearTimeout(esperaHistorial);
          esperaHistorial = setTimeout(() => marcarConexionLista(false), 800);
          break;
        case "otp_acciones":
          // Tras reconectar mientras esperaba el código SMS: repone los botones.
          agregarAccionesOtp(p);
          scrollAlFinal();
          break;
        case "historial":
          // Al volver del reposo con el chat cerrado: lo que llegó mientras tanto cuenta como no leído en la burbuja.
          if (ultimoIdAntesDeReposo && !panelAbierto) {
            const nuevos = (p.mensajes || []).filter((m) => (Number(m.id) || 0) > ultimoIdAntesDeReposo
              && m.emisor_tipo !== "usuario" && m.tipo_contenido !== "opciones").length;
            if (nuevos) { noLeidos += nuevos; actualizarBadge(); }
          }
          ultimoIdAntesDeReposo = 0;
          if (volviendoDeReposo) setTimeout(() => { volviendoDeReposo = false; }, 3000);  // el estado llega justo después
          // Reconstruye la pantalla tras una reconexión (deploy, corte de red, etc.)
          $cuerpo.innerHTML = "";
          resetPrevio();
          (p.mensajes || []).forEach((msg, i, arr) => agregarMensajeHistorial(msg, i === arr.length - 1));
          if (avisoUnion) { agregarMensaje(avisoUnion, "sistema"); avisoUnion = ""; }
          actualizarSeparadoresDia(false);
          scrollAlFinal();
          revisarHistorialPrevio(500);
          marcarConexionLista(true);
          marcarLeidoSiLoVe();
          reportarVisibilidad();
          break;
        case "historial_previo":
          mostrarHistorialPrevio(p);
          break;
        case "celular_verificado":
          // Historial portable (como WhatsApp): recién validado el celular, se traen enseguida sus conversaciones
          // anteriores, también las de otros equipos donde validó el mismo número, y se muestran arriba.
          resetPrevio();
          $cuerpo.querySelectorAll(".sep-fin, .sep-actual, .cargando-previo").forEach((n) => n.remove());
          setTimeout(pedirHistorialPrevio, 300);
          break;
        case "resultado_busqueda":
          mostrarResultadosBusqueda(p);
          break;
        case "contexto_mensaje":
          mostrarContextoBusqueda(p);
          break;
        case "archivos_historial":
          mostrarArchivos(p);
          break;
        case "mensaje_bot":
          agregarMensaje(p.texto, "bot", p.imagen_url);
          if (p.opciones) agregarOpciones(p.opciones);
          if (p.widget === "ayuda_archivos") mostrarAyudaArchivos(!!p.plantilla);
          // "codigo_nodo" llega en TODO captura_dato (ver bot_engine.py);
          // acá solo nos importa cuando es el que pide el código OTP, para
          // mostrarle a la persona el botón de reenviar/llamar. El reenvío
          // y el pedido de ayuda responden con otp_reenvios/otp_celular en vez
          // de codigo_nodo (no pasan por bot_engine), por eso se chequea
          // cualquiera de los dos. En cualquier otro mensaje (ya avanzó a
          // otro paso, cerró, lo derivó a un asesor) se quitan los botones.
          if (p.codigo_nodo === "webchat_valida_pide_codigo" || p.otp_reenvios !== undefined) {
            agregarAccionesOtp(p);
          } else {
            quitarAccionesOtp();
            if (!waCard || !waCodigoActual) waLimpiar();
          }
          // OJO: aquí NO se apaga atendidoPorAsesor. Al asignar, el servidor manda
          // "asignado" y enseguida el mensaje de bienvenida del asesor como
          // "mensaje_bot"; apagarlo aquí hacía desaparecer el micrófono. Los
          // estados "en_cola", "conversacion_cerrada" y "sesion_iniciada" ya lo reinician.
          break;
        case "verificacion_whatsapp_lista":
          waMostrarCodigo(p);
          break;
        case "verificacion_whatsapp_ok":
          if (waCodigoActual) enviar({ type: "consultar_verificacion_whatsapp", payload: { codigo: waCodigoActual } });
          break;
        case "verificacion_whatsapp_completada":
          waCompletado();
          break;
        case "otp_sin_verificar":
          // Siguió sin el código: se cierran la tarjeta de WhatsApp (si estaba) y los botones del código.
          waDetenerTimers();
          waCodigoActual = null;
          if (waCard) { waCard.remove(); waCard = null; }
          waBotonVisible = false;
          quitarAccionesOtp();
          break;
        case "verificacion_whatsapp_error":
          if (p.motivo === "demasiados") waVencido("Generaste muchos códigos seguidos. Espera unos minutos o usa el código del SMS.");
          else if (p.motivo === "vencido") waVencido();
          else waVencido("No pudimos usar WhatsApp en este momento. Usa el código del SMS o inténtalo de nuevo.");
          break;
        case "mostrar_formulario":
          if (p.texto) agregarMensaje(p.texto, "bot");
          agregarFormulario(p.campos);
          break;
        case "mensaje_asesor":
          quitarEsperaCola();
          agregarMensaje(p.asesor_nombre ? `${p.asesor_nombre}: ${p.texto}` : p.texto, "bot", null, null,
                         { mensajeId: p.mensaje_id, respondidoA: p.respondido_a });
          marcarLeidoSiLoVe();
          avisarMensajeNuevoSiNoMiraPantalla();
          break;
        case "archivo_asesor":
          quitarEsperaCola();
          agregarMensaje("", "bot", urlArchivoWidget(p.ruta), p.ruta, { mensajeId: p.mensaje_id });
          marcarLeidoSiLoVe();
          avisarMensajeNuevoSiNoMiraPantalla();
          break;
        case "mensajes_leidos":
          marcarMensajesLeidos();
          break;
        case "mensaje_recibido_servidor":
          if (p.cid) confirmarEntrada(p);
          else marcarMensajeRecibido(p.mensaje_id, p.recibido);
          break;
        case "mensaje_editado": {
          const divEditado = $cuerpo.querySelector(`[data-id="${p.mensaje_id}"]`);
          if (divEditado) {
            const span = divEditado.querySelector(".texto-mensaje");
            if (span) span.innerHTML = formatearTexto(p.texto);
            if (!divEditado.querySelector(".editado-tag")) {
              const hora = divEditado.querySelector(".hora");
              const tag = document.createElement("span");
              tag.className = "editado-tag";
              tag.textContent = "(editado)";
              if (hora) hora.before(tag); else divEditado.appendChild(tag);
            }
          }
          break;
        }
        case "mensaje_reaccion": {
          const divReaccion = $cuerpo.querySelector(`[data-id="${p.mensaje_id}"]`);
          if (divReaccion) pintarReacciones(divReaccion, p.reacciones);
          break;
        }
        case "mensaje_eliminado": {
          const divEliminado = $cuerpo.querySelector(`[data-id="${p.mensaje_id}"]`);
          if (divEliminado) {
            divEliminado.classList.add("eliminado");
            const span = divEliminado.querySelector(".texto-mensaje");
            if (span) span.textContent = "🚫 Este mensaje se eliminó";
            divEliminado.querySelectorAll(".msg-imagen, .msg-archivo-link, .msg-cita").forEach((el) => el.remove());
            const menu = divEliminado.querySelector(".msg-menu");
            const acciones = divEliminado.querySelector(".msg-acciones");
            if (menu) menu.remove();
            if (acciones) acciones.remove();
          }
          break;
        }
        case "en_cola":
          quitarRetomar();
          $estadoTexto.textContent = "En cola";
          if (!volviendoDeReposo) agregarMensaje("⏳ En breve te atenderá un asesor...", "sistema");
          volviendoDeReposo = false;
          avisoPuedesSalir();
          atendidoPorAsesor = false;
          esperandoAsesor = true;
          actualizarIconoEnviar();
          pintarNoSoyYo();
          break;
        case "asesor_ausente":
          mostrarAvisoAusente(p);
          break;
        case "asignado":
          quitarEsperaCola();
          quitarAccionesAusente();
          $estadoTexto.textContent = `Con ${p.asesor_nombre}`;
          if (!volviendoDeReposo) agregarMensaje(`✅ Te está atendiendo ${p.asesor_nombre}`, "sistema");
          volviendoDeReposo = false;
          avisoPuedesSalir();
          atendidoPorAsesor = true;
          esperandoAsesor = false;
          actualizarIconoEnviar();
          pintarNoSoyYo();
          break;
        case "devuelto_al_bot":
          // El asesor la pasó a una opción del menú (p. ej. "Entrega de medicamentos"): vuelve a
          // atenderla el bot, que manda enseguida los mensajes de esa opción.
          quitarEsperaCola();
          quitarAccionesAusente();
          ocultarGuardada();
          $infoGuardada.classList.remove("visible");
          $estadoTexto.textContent = "En línea";
          if (p.texto) agregarMensaje(p.texto, "sistema");
          volviendoDeReposo = false;
          atendidoPorAsesor = false;
          esperandoAsesor = false;
          actualizarIconoEnviar();
          pintarNoSoyYo();
          break;
        case "conversacion_cerrada":
          quitarEsperaCola();
          quitarAccionesAusente();
          ocultarGuardada();
          $infoGuardada.classList.remove("visible");
          agregarMensaje("— Conversación finalizada —", "sistema");
          agregarAccionesCierre();
          // Si llega la encuesta, la tarjeta sale después de responderla u omitirla.
          setTimeout(() => { if (!$cuerpo.querySelector(".encuesta:not(.enc-gracias)")) mostrarVolver(); }, 2500);
          atendidoPorAsesor = false;
          esperandoAsesor = false;
          actualizarIconoEnviar();
          pintarNoSoyYo();
          break;
      }
    };
  }

  // ---------------------------------------------------------------------
  // Envío fiable (como WhatsApp): lo que la persona escribe sin red NO se pierde.
  // Se guarda en una cola (también en el navegador, por si recarga la página) y se
  // reenvía al reconectar. Cada envío lleva un "cid": si el servidor ya lo había
  // procesado (se cortó justo antes de confirmar), responde "dup" y no se duplica.
  // ---------------------------------------------------------------------
  const TIPOS_FIABLES = { mensaje_usuario: 1, click_opcion: 1, archivo_subido: 1, formulario_completado: 1 };
  const CLAVE_OUTBOX = "sanitas_webchat_outbox";
  const VIGENCIA_OUTBOX_MS = 6 * 60 * 60 * 1000;
  let outbox = [];                 // [{cid, obj, div, ts, enviadoEn, rerender}]
  let conexionLista = false;       // true cuando el servidor ya nos devolvió el estado tras (re)conectar
  let esperaHistorial = null;
  let ultimaBurbujaUsuario = null, ultimaBurbujaUsuarioTs = 0;

  function guardarOutbox() {
    try {
      localStorage.setItem(CLAVE_OUTBOX, JSON.stringify(outbox.map(e => ({ cid: e.cid, obj: e.obj, ts: e.ts }))));
    } catch (e) { /* sin almacenamiento: queda solo en memoria */ }
  }
  function cargarOutbox() {
    try {
      const guardado = JSON.parse(localStorage.getItem(CLAVE_OUTBOX) || "[]");
      const limite = Date.now() - VIGENCIA_OUTBOX_MS;
      outbox = (Array.isArray(guardado) ? guardado : [])
        .filter(e => e && e.cid && e.obj && e.ts > limite)
        .map(e => ({ cid: e.cid, obj: e.obj, div: null, ts: e.ts, enviadoEn: 0, rerender: false }));
    } catch (e) { outbox = []; }
  }
  function marcarCheck(div, texto) {
    const c = div && div.querySelector(".check");
    if (c && !c.classList.contains("leido") && c.textContent !== " ✓✓") c.textContent = texto;
  }
  function enviarEntrada(entrada) {
    if (!(ws && ws.readyState === WebSocket.OPEN)) return;
    try { ws.send(JSON.stringify(entrada.obj)); } catch (e) { return; }
    const marca = entrada.enviadoEn = Date.now();
    marcarCheck(entrada.div, " ✓");
    // Si en 10 s el servidor no confirmó, la conexión está muerta aunque parezca abierta
    // (pasa al perder la red en el celular): se cierra para que reconecte y reenvíe.
    setTimeout(() => {
      if (entrada.enviadoEn === marca && outbox.indexOf(entrada) !== -1 && ws && ws.readyState === WebSocket.OPEN) {
        try { ws.close(); } catch (e) { /* ya cerrada */ }
      }
    }, 10000);
  }
  function vaciarOutbox() {
    if (!conexionLista) return;
    outbox.slice().forEach(enviarEntrada);
  }
  function encolar(obj) {
    const cid = (window.crypto && crypto.randomUUID) ? crypto.randomUUID()
      : String(Date.now()) + Math.random().toString(16).slice(2);
    const completo = { type: obj.type, payload: Object.assign({}, obj.payload || {}, { cid }) };
    const reciente = ultimaBurbujaUsuario && (Date.now() - ultimaBurbujaUsuarioTs < 800);
    const entrada = { cid, obj: completo, div: reciente ? ultimaBurbujaUsuario : null, ts: Date.now(), enviadoEn: 0, rerender: false };
    outbox.push(entrada);
    guardarOutbox();
    if (conexionLista && ws && ws.readyState === WebSocket.OPEN) enviarEntrada(entrada);
    else marcarCheck(entrada.div, " 🕓");
  }
  // Tras reconstruir la pantalla con el historial del servidor, se vuelven a dibujar los mensajes
  // que todavía no se confirmaron, para que la persona los siga viendo.
  function dibujarPendientes() {
    outbox.forEach((e) => {
      e.div = null; e.rerender = true;
      if (e.obj.type === "mensaje_usuario" && e.obj.payload.texto) {
        agregarMensaje(e.obj.payload.texto, "usuario");
        e.div = ultimaBurbujaUsuario;
        marcarCheck(e.div, " 🕓");
      }
    });
  }
  function marcarConexionLista(desdeHistorial) {
    clearTimeout(esperaHistorial); esperaHistorial = null;
    conexionLista = true;
    if (desdeHistorial) { checksPendientesRecibido = []; divsPendientesId = []; dibujarPendientes(); scrollAlFinal(); }
    vaciarOutbox();
  }
  function confirmarEntrada(p) {
    const i = outbox.findIndex(e => e.cid === p.cid);
    if (i === -1) return true;     // ya confirmado antes
    const e = outbox.splice(i, 1)[0];
    guardarOutbox();
    if (p.dup) {
      // El servidor ya lo tenía (llegó antes del corte): la copia que redibujamos sobra.
      if (e.rerender && e.div && e.div.parentNode) e.div.remove();
      return true;
    }
    if (e.div) {
      const ic = checksPendientesRecibido.indexOf(e.div.querySelector(".check"));
      if (ic !== -1) checksPendientesRecibido.splice(ic, 1);
      const id = divsPendientesId.indexOf(e.div);
      if (id !== -1) divsPendientesId.splice(id, 1);
      if (p.recibido !== false) marcarCheck(e.div, " ✓✓");
      if (p.mensaje_id) e.div.dataset.id = String(p.mensaje_id);
    }
    return true;
  }

  function enviar(obj) {
    if (TIPOS_FIABLES[obj.type]) { encolar(obj); return; }
    if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(obj));
  }
  cargarOutbox();
  // El navegador avisa cuando vuelve la red: se reconecta de inmediato (sin esperar el backoff) y,
  // si la conexión "abierta" estaba muerta, se fuerza a cerrarse para reenviar lo pendiente.
  window.addEventListener("offline", () => {
    conexionLista = false;
    if (!cerradoManualmente) $estadoTexto.textContent = "Sin conexión: se enviará al reconectar";
  });
  window.addEventListener("online", () => {
    if (cerradoManualmente || movidoAOtroDispositivo) return;
    if (ws && ws.readyState === WebSocket.OPEN) { try { ws.close(); } catch (e) { /* ya cerrada */ } }
    else if (!ws && !modoEncuestaSms && !enReposo) { intentosReconexion = 0; conectar(); }
  });

  // ---------------------------------------------------------------------
  // Envío de texto
  // ---------------------------------------------------------------------
  root.querySelector(".ir-menu").addEventListener("click", () => {
    if ($textoInput.disabled || atendidoPorAsesor || esperandoAsesor) return;
    agregarMensaje("🏠 Menú principal", "usuario");
    enviar({ type: "mensaje_usuario", payload: { texto: "menu" } });
    $textoInput.value = "";
    cancelarRespuesta();
    actualizarIconoEnviar();
  });
  // El ancho de la caja cambia al maximizar, al girar el celular o con el tamaño de letra: se elige el texto que cabe.
  if ("ResizeObserver" in window) {
    try { new ResizeObserver(() => actualizarModoMenu()).observe($textoInput); } catch (e) { /* nada */ }
  } else {
    window.addEventListener("resize", () => actualizarModoMenu());
  }

  function enviarTexto() {
    const texto = $textoInput.value.trim();
    if (!texto) return;
    const respondidoAId = respondiendoAId;
    agregarMensaje(texto, "usuario", null, null, { respondidoA: respondiendoAPreview });
    enviar({ type: "mensaje_usuario", payload: { texto, respondido_a_id: respondidoAId } });
    $textoInput.value = "";
    cancelarRespuesta();
    actualizarIconoEnviar();
  }

  // ---------------------------------------------------------------------
  // Notas de voz: el botón de la derecha hace de micrófono cuando la caja
  // de texto está vacía (igual que WhatsApp) — un clic empieza a grabar, y
  // mientras graba el mismo botón se pone rojo y sirve para detener y
  // mandar. Apenas la persona escribe algo, vuelve a ser la flechita ➤.
  // ---------------------------------------------------------------------
  const ICONO_ENVIAR = "➤";
  const ICONO_MIC = `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
    <path d="M12 1a3 3 0 0 0-3 3v8a3 3 0 0 0 6 0V4a3 3 0 0 0-3-3z"/>
    <path d="M19 10v2a7 7 0 0 1-14 0v-2"/>
    <line x1="12" y1="19" x2="12" y2="23"/>
    <line x1="8" y1="23" x2="16" y2="23"/>
  </svg>`;

  // Pista en la caja de texto: mientras atiende el bot, recuerda que "menú" vuelve al inicio (también la 🏠).
  // Se usa el texto más largo que entre en una línea (el ancho cambia con el equipo, el tamaño de letra y al maximizar).
  const PLACEHOLDER_NORMAL = "Escribe un mensaje...";
  const PLACEHOLDERS_BOT = [
    "Escribe o pon «menú» para volver al inicio",
    "Escribe o pon «menú» para el inicio",
    "Escribe o «menú» para el inicio",
    "Escribe «menú» para volver al inicio",
    "«menú» para volver al inicio",
    "«menú» vuelve al inicio",
    "«menú»: inicio",
  ];
  let medidorTexto = null;
  function anchoTexto(texto, fuente) {
    try {
      medidorTexto = medidorTexto || document.createElement("canvas").getContext("2d");
      medidorTexto.font = fuente;
      return medidorTexto.measureText(texto).width;
    } catch (e) { return texto.length * 7.5; }
  }
  function placeholderBot() {
    const cs = getComputedStyle($textoInput);
    const disponible = $textoInput.clientWidth - parseFloat(cs.paddingLeft || 0) - parseFloat(cs.paddingRight || 0) - 6;
    if (!(disponible > 0)) return PLACEHOLDERS_BOT[PLACEHOLDERS_BOT.length - 1];
    const fuente = `${cs.fontStyle} ${cs.fontWeight} ${cs.fontSize} ${cs.fontFamily}`;
    return PLACEHOLDERS_BOT.find((t) => anchoTexto(t, fuente) <= disponible) || PLACEHOLDERS_BOT[PLACEHOLDERS_BOT.length - 1];
  }
  function actualizarModoMenu() {
    const conBot = !atendidoPorAsesor && !esperandoAsesor;
    $pie.classList.toggle("modo-bot", conBot);
    const texto = conBot ? placeholderBot() : PLACEHOLDER_NORMAL;
    if ($textoInput.placeholder !== texto) $textoInput.placeholder = texto;
  }

  function actualizarIconoEnviar() {
    actualizarModoMenu();
    if (grabandoAudio) return;
    const hayTexto = $textoInput.value.trim().length > 0;
    if (!hayTexto && !atendidoPorAsesor) {
      // Con el bot no hay nada que grabar/enviar -- se deja la flechita
      // apagada en vez de un micrófono que fallaría al tocarlo.
      $enviarBtn.innerHTML = ICONO_ENVIAR;
      $enviarBtn.disabled = true;
      $enviarBtn.setAttribute("aria-label", "Enviar mensaje");
      return;
    }
    $enviarBtn.disabled = false;
    $enviarBtn.innerHTML = hayTexto ? ICONO_ENVIAR : ICONO_MIC;
    $enviarBtn.setAttribute("aria-label", hayTexto ? "Enviar mensaje" : "Grabar nota de voz");
  }

  let grabandoAudio = false;
  let mediaRecorderWidget = null;
  let streamAudioWidget = null;
  let chunksAudioWidget = [];
  let inicioGrabacionMs = 0;
  let intervaloGrabacion = null;
  let timeoutGrabacionMax = null;
  let canceladoGrabacion = false;

  const VENTANA_GRABACION_MAX_MS = 2 * 60 * 1000;
  const MIME_CANDIDATOS_AUDIO = ["audio/webm;codecs=opus", "audio/webm", "audio/ogg;codecs=opus", "audio/ogg", "audio/mp4"];

  function elegirMimeAudio() {
    if (!window.MediaRecorder || !MediaRecorder.isTypeSupported) return "";
    for (const m of MIME_CANDIDATOS_AUDIO) {
      try { if (MediaRecorder.isTypeSupported(m)) return m; } catch (e) { /* ignorar */ }
    }
    return "";
  }

  function actualizarTiempoGrabacion() {
    const segundos = Math.max(0, Math.floor((Date.now() - inicioGrabacionMs) / 1000));
    const mm = Math.floor(segundos / 60);
    const ss = String(segundos % 60).padStart(2, "0");
    $grabacionTiempo.textContent = `${mm}:${ss}`;
  }

  async function iniciarGrabacionAudio() {
    if (grabandoAudio) return;
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || !window.MediaRecorder) {
      agregarMensaje("⚠️ Este navegador no permite grabar audio.", "sistema");
      return;
    }
    let stream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    } catch (e) {
      agregarMensaje("⚠️ No se pudo acceder al micrófono. Revisa los permisos del navegador.", "sistema");
      return;
    }
    const mime = elegirMimeAudio();
    try {
      mediaRecorderWidget = mime ? new MediaRecorder(stream, { mimeType: mime }) : new MediaRecorder(stream);
    } catch (e) {
      stream.getTracks().forEach((t) => t.stop());
      agregarMensaje("⚠️ No se pudo iniciar la grabación de audio.", "sistema");
      return;
    }
    streamAudioWidget = stream;
    chunksAudioWidget = [];
    canceladoGrabacion = false;
    mediaRecorderWidget.ondataavailable = (e) => { if (e.data && e.data.size > 0) chunksAudioWidget.push(e.data); };
    mediaRecorderWidget.onstop = () => {
      streamAudioWidget.getTracks().forEach((t) => t.stop());
      const duracionMs = Date.now() - inicioGrabacionMs;
      if (!canceladoGrabacion && duracionMs >= 800 && chunksAudioWidget.length) {
        const blob = new Blob(chunksAudioWidget, { type: mediaRecorderWidget.mimeType || mime || "audio/webm" });
        subirAudio(blob, Math.round(duracionMs / 1000));
      }
      chunksAudioWidget = [];
    };
    mediaRecorderWidget.start();
    grabandoAudio = true;
    inicioGrabacionMs = Date.now();
    inicializarAudioWidget();
    $pie.classList.add("grabando");
    $enviarBtn.classList.add("grabando");
    $enviarBtn.innerHTML = ICONO_ENVIAR;
    $enviarBtn.setAttribute("aria-label", "Detener y enviar nota de voz");
    actualizarTiempoGrabacion();
    intervaloGrabacion = setInterval(actualizarTiempoGrabacion, 250);
    timeoutGrabacionMax = setTimeout(() => detenerGrabacionAudio(true), VENTANA_GRABACION_MAX_MS);
  }

  function detenerGrabacionAudio(enviarAudio) {
    if (!grabandoAudio) return;
    canceladoGrabacion = !enviarAudio;
    grabandoAudio = false;
    clearInterval(intervaloGrabacion);
    clearTimeout(timeoutGrabacionMax);
    $pie.classList.remove("grabando");
    $enviarBtn.classList.remove("grabando");
    actualizarIconoEnviar();
    if (mediaRecorderWidget && mediaRecorderWidget.state !== "inactive") {
      mediaRecorderWidget.stop();
    } else if (streamAudioWidget) {
      streamAudioWidget.getTracks().forEach((t) => t.stop());
    }
  }
  $grabacionCancelar.addEventListener("click", (e) => {
    e.stopPropagation();
    detenerGrabacionAudio(false);
  });

  async function subirAudio(blob, duracionSegundos) {
    const localUrl = URL.createObjectURL(blob);
    const respondidoAId = respondiendoAId;
    agregarMensaje("", "usuario", localUrl, "nota-de-voz.webm", { respondidoA: respondiendoAPreview });
    cancelarRespuesta();
    $textoInput.disabled = true;
    $enviarBtn.disabled = true;
    $adjuntarBtn.disabled = true;
    try {
      const tipo = (blob.type || "").split(";")[0];
      const extension = tipo === "audio/ogg" ? "ogg" : tipo === "audio/mp4" ? "m4a" : "webm";
      const formData = new FormData();
      formData.append("file", blob, `nota-de-voz-${Date.now()}.${extension}`);
      formData.append("conversacion_id", conversacionIdActual);
      formData.append("sesion_token", sesionTokenActual);
      const resp = await fetch(`${API_BASE}/upload`, { method: "POST", body: formData });
      if (!resp.ok) throw new Error("upload falló");
      const data = await resp.json();
      enviar({ type: "archivo_subido", payload: { url: data.url, ruta: data.ruta, respondido_a_id: respondidoAId } });
    } catch (e) {
      agregarMensaje("⚠️ No se pudo enviar la nota de voz. Intenta de nuevo.", "sistema");
    } finally {
      $textoInput.disabled = false;
      $enviarBtn.disabled = false;
      $adjuntarBtn.disabled = false;
      actualizarIconoEnviar();
    }
  }

  $enviarBtn.addEventListener("click", () => {
    if (grabandoAudio) { detenerGrabacionAudio(true); return; }
    if ($textoInput.value.trim().length > 0) { enviarTexto(); return; }
    if (!atendidoPorAsesor) return; // el bot no procesa notas de voz
    iniciarGrabacionAudio();
  });
  // La caja crece con el texto (salta de línea en vez de desplazar el texto a la derecha).
  const TEXTO_ALTO_MAX = 120;
  function ajustarAltoTexto() {
    $textoInput.style.height = "auto";
    const alto = $textoInput.scrollHeight;
    $textoInput.style.height = Math.max(40, Math.min(alto, TEXTO_ALTO_MAX)) + "px";
    $textoInput.style.overflowY = alto > TEXTO_ALTO_MAX ? "auto" : "hidden";
  }
  (function () { // también reacciona a cambios por código (.value = "")
    const desc = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value");
    Object.defineProperty($textoInput, "value", {
      get() { return desc.get.call($textoInput); },
      set(v) { desc.set.call($textoInput, v); ajustarAltoTexto(); },
      configurable: true,
    });
  })();
  $textoInput.addEventListener("input", () => { ajustarAltoTexto(); actualizarIconoEnviar(); });
  // Enter envía; Shift+Enter hace un salto de línea.
  $textoInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); enviarTexto(); }
  });
  actualizarIconoEnviar();

  // ---------------------------------------------------------------------
  // Adjuntos: click y drag&drop (con preventDefault para no perder la página)
  // ---------------------------------------------------------------------
  $adjuntarBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    $adjuntarMenu.classList.toggle("abierto");
  });
  root.querySelector('[data-tipo="documento"]').addEventListener("click", () => {
    $adjuntarMenu.classList.remove("abierto");
    $archivoInputDocumento.click();
  });
  // "Fotos": abre directo el selector de imágenes del celular (en Android, el selector de fotos con las más
  // recientes primero). El navegador no deja leer la galería por su cuenta, así que el usuario toca la foto.
  root.querySelector('[data-tipo="fotos"]').addEventListener("click", () => {
    $adjuntarMenu.classList.remove("abierto");
    $archivoInputFotos.click();
  });
  $archivoInputFotos.addEventListener("change", (e) => {
    if (e.target.files.length > 0) subirArchivo(e.target.files[0]);
    e.target.value = "";
  });
  root.querySelector('[data-tipo="camara"]').addEventListener("click", () => {
    $adjuntarMenu.classList.remove("abierto");
    if (navigator.mediaDevices && navigator.mediaDevices.getUserMedia) {
      abrirCamara();
    } else {
      // Navegador muy antiguo sin soporte de cámara en vivo: cae de vuelta
      // al selector de archivos con "capture" (funciona en algunos celulares).
      $archivoInputCamara.click();
    }
  });
  document.addEventListener("click", (e) => {
    if (!e.composedPath().includes($adjuntarMenu) && !e.composedPath().includes($adjuntarBtn)) {
      $adjuntarMenu.classList.remove("abierto");
    }
  });
  $archivoInputDocumento.addEventListener("change", (e) => {
    if (e.target.files.length > 0) subirArchivo(e.target.files[0]);
    e.target.value = "";
  });
  $archivoInputCamara.addEventListener("change", (e) => {
    if (e.target.files.length > 0) subirArchivo(e.target.files[0]);
    e.target.value = "";
  });

  ["dragover", "drop"].forEach((evento) => {
    $cuerpo.addEventListener(evento, (e) => e.preventDefault());
  });
  $cuerpo.addEventListener("dragover", (e) => {
    e.preventDefault();
    $cuerpo.classList.add("arrastrando");
  });
  $cuerpo.addEventListener("dragleave", () => $cuerpo.classList.remove("arrastrando"));
  $cuerpo.addEventListener("drop", (e) => {
    e.preventDefault();
    $cuerpo.classList.remove("arrastrando");
    const archivos = Array.from(e.dataTransfer.files || []);
    if (!archivos.length || modoEncuestaSms) return;
    if (archivos.length > 1 && archivos.every((f) => (f.type || "").startsWith("image/"))) { confirmarPegadas(archivos); return; }
    subirArchivo(archivos[0]);
  });

  // Pegar imágenes (Ctrl+V en la computadora, "Pegar" en el celular): vista previa y confirmación antes de
  // enviarlas, como en WhatsApp Web. Si lo que se pega es texto, se pega normal en la caja.
  const MAX_PEGADAS = 5;
  function imagenesDelPortapapeles(e) {
    const dt = e.clipboardData;
    if (!dt) return [];
    const archivos = [];
    if (dt.files && dt.files.length) {
      for (const f of dt.files) if ((f.type || "").startsWith("image/")) archivos.push(f);
    }
    if (!archivos.length && dt.items) {
      for (const it of dt.items) {
        if (it.kind === "file" && (it.type || "").startsWith("image/")) { const f = it.getAsFile(); if (f) archivos.push(f); }
      }
    }
    return archivos;
  }
  function nombrePegada(f, i) {
    if (f.name && f.name !== "image.png" && f.name !== "image") return f.name;
    const ext = ((f.type || "image/png").split("/")[1] || "png").replace("jpeg", "jpg").replace(/[^a-z0-9]/gi, "");
    return `imagen-pegada-${Date.now()}${i ? "-" + (i + 1) : ""}.${ext || "png"}`;
  }
  function confirmarPegadas(archivos) {
    if (root.querySelector(".pegado-overlay")) return;
    const lista = archivos.slice(0, MAX_PEGADAS);
    const urls = lista.map((f) => { try { return URL.createObjectURL(f); } catch (_) { return null; } });
    const overlay = document.createElement("div");
    overlay.className = "pegado-overlay";
    overlay.setAttribute("role", "dialog");
    overlay.setAttribute("aria-label", "Enviar imagen pegada");
    const h = document.createElement("h5");
    h.textContent = lista.length > 1 ? `¿Enviar estas ${lista.length} imágenes?` : "¿Enviar esta imagen?";
    const fotos = document.createElement("div");
    fotos.className = "peg-fotos" + (lista.length > 1 ? " varias" : "");
    urls.forEach((u) => {
      const img = document.createElement("img");
      img.alt = "Imagen pegada";
      if (u) img.src = u;
      fotos.appendChild(img);
    });
    const botones = document.createElement("div");
    botones.className = "peg-botones";
    const cancelar = document.createElement("button"); cancelar.type = "button"; cancelar.className = "peg-cancelar"; cancelar.textContent = "Cancelar";
    const enviarB = document.createElement("button"); enviarB.type = "button"; enviarB.className = "peg-enviar"; enviarB.textContent = "Enviar ➤";
    botones.appendChild(cancelar); botones.appendChild(enviarB);
    overlay.appendChild(h);
    if (archivos.length > MAX_PEGADAS) {
      const nota = document.createElement("div");
      nota.style.cssText = "font-size:12.5px;color:#5B6B7C";
      nota.textContent = `Se enviarán las primeras ${MAX_PEGADAS}.`;
      overlay.appendChild(nota);
    }
    overlay.appendChild(fotos);
    overlay.appendChild(botones);
    const cerrar = () => {
      urls.forEach((u) => { if (u) { try { URL.revokeObjectURL(u); } catch (_) { /* nada */ } } });
      overlay.remove();
      document.removeEventListener("keydown", teclas, true);
      $textoInput.focus();
    };
    const teclas = (e) => {
      if (e.key === "Escape") { e.preventDefault(); cerrar(); }
      else if (e.key === "Enter") { e.preventDefault(); enviarB.click(); }
    };
    cancelar.onclick = cerrar;
    enviarB.onclick = async () => {
      cerrar();
      for (let i = 0; i < lista.length; i++) await subirArchivo(lista[i], nombrePegada(lista[i], i));
    };
    document.addEventListener("keydown", teclas, true);
    $panel.appendChild(overlay);
    setTimeout(() => enviarB.focus(), 0);
  }
  $textoInput.addEventListener("paste", (e) => {
    const archivos = imagenesDelPortapapeles(e);
    if (!archivos.length) return;            // texto: se pega normal
    e.preventDefault();
    if ($adjuntarBtn.disabled || modoEncuestaSms || !conversacionIdActual) {
      agregarMensaje("⚠️ Espera un momento a que termine el envío anterior para pegar otra imagen.", "sistema");
      return;
    }
    confirmarPegadas(archivos);
  });

  // ---------------------------------------------------------------------
  // Guía para adjuntar archivos: las formas de enviarnos la planilla, cada una con un botón que la hace.
  // ---------------------------------------------------------------------
  let ayudaPcPendiente = null;   // caja donde mostrar el enlace para la computadora cuando llegue
  function mostrarAyudaArchivos(conPlantilla) {
    const esMovil = host.classList.contains("movil");
    const card = document.createElement("div");
    card.className = "ayuda-arch";
    const op = (accion, icono, titulo, detalle) =>
      `<button type="button" class="aa-op" data-a="${accion}"><span class="aa-ic">${icono}</span><span><b>${titulo}</b><small>${detalle}</small></span></button>`;
    card.innerHTML = `<div class="aa-tit">📎 ¿Cómo enviarnos tu archivo?</div>
      ${op("adjuntar", "📎", esMovil ? "Desde este celular" : "Desde esta computadora", "Toca aquí y elige tu Excel, PDF o foto.")}
      ${esMovil ? op("pc", "💻", "Enviarlo desde mi computadora", "¿Tu Excel está en la PC? Te damos un enlace para abrir este mismo chat allí.") + '<div class="aa-det aa-pc" hidden></div>' : ""}
      ${op("wa", "📲", "Me llegó por WhatsApp o correo", "Mira cómo guardarlo primero para poder enviarlo.")}
      <div class="aa-det aa-pasos" hidden><ol>
        <li>Abre el archivo en WhatsApp o en tu correo.</li>
        <li>Toca <b>⋮</b> o <b>Compartir</b> y elige <b>Guardar</b> o <b>Descargar</b>.</li>
        <li>Vuelve aquí, toca <b>📎 › Documento</b> y búscalo en <b>Descargas</b>.</li></ol></div>
      ${conPlantilla ? op("plantilla", "📥", "¿No tienes la planilla?", "Genera tu plantilla Excel de SCTR, complétala y envíanosla.") : ""}
      <div class="aa-nota">Excel, CSV, PDF o foto · hasta 20 MB</div>`;
    // Abre el mismo menú del 📎 (Documento, Fotos, Cámara), para que elija el tipo de archivo.
    card.querySelector('[data-a="adjuntar"]').onclick = (e) => { e.stopPropagation(); $adjuntarMenu.classList.add("abierto"); };
    const pasos = card.querySelector(".aa-pasos");
    card.querySelector('[data-a="wa"]').onclick = () => { pasos.hidden = !pasos.hidden; mantenerAbajo(); };
    const bPc = card.querySelector('[data-a="pc"]');
    if (bPc) bPc.onclick = () => {
      const caja = card.querySelector(".aa-pc");
      caja.hidden = false;
      caja.textContent = "Generando tu enlace…";
      ayudaPcPendiente = caja;
      enviar({ type: "generar_traspaso", payload: { url: window.location.origin + window.location.pathname, para: "pc" } });
      mantenerAbajo();
    };
    const bPl = card.querySelector('[data-a="plantilla"]');
    if (bPl) bPl.onclick = () => {
      bPl.disabled = true;
      bPl.querySelector("small").textContent = "Generando tu plantilla…";
      enviar({ type: "generar_plantilla_sctr", payload: {} });
      setTimeout(() => { bPl.disabled = false; bPl.querySelector("small").textContent = "Genera tu plantilla Excel de SCTR, complétala y envíanosla."; }, 20000);
    };
    $cuerpo.appendChild(card);
    scrollAlFinal();
  }
  function mostrarEnlacePc(p) {
    const caja = ayudaPcPendiente || $cuerpo.querySelector(".ayuda-arch .aa-pc:not([hidden])");
    ayudaPcPendiente = null;
    if (!caja || !p.enlace) return;
    const minutos = Math.round((p.expira_seg || 1800) / 60);
    const textoWa = "Enlace para seguir mi chat de Sanitas en la computadora y enviar mi archivo: " + p.enlace;
    caja.innerHTML = `Abre este enlace en tu computadora (vale ${minutos} minutos y una sola vez):
      <input class="aa-enlace" readonly>
      <div class="aa-bts"><button type="button" class="aa-copiar">Copiar enlace</button>
      <a class="aa-wa" target="_blank" rel="noopener">Enviármelo por WhatsApp</a></div>
      <div style="margin-top:6px">Tip: envíatelo por WhatsApp y ábrelo en <b>WhatsApp Web</b> desde tu PC.</div>`;
    const inp = caja.querySelector(".aa-enlace");
    inp.value = p.enlace;
    caja.querySelector(".aa-wa").href = "https://wa.me/?text=" + encodeURIComponent(textoWa);
    const bc = caja.querySelector(".aa-copiar");
    bc.onclick = async () => {
      try { await navigator.clipboard.writeText(p.enlace); bc.textContent = "¡Copiado! ✓"; }
      catch (e) { inp.select(); bc.textContent = "Selecciónalo y cópialo"; }
    };
    mantenerAbajo();
  }

  async function abrirCamara() {
    const overlay = document.createElement("div");
    overlay.className = "camara-overlay";
    overlay.innerHTML = `
      <div class="cam-vista">
        <video autoplay playsinline muted></video>
        <canvas class="cam-revision cam-oculto" aria-label="Foto tomada"></canvas>
      </div>
      <div class="cam-destello"></div>
      <div class="cam-arriba">
        <button type="button" class="cam-btn cam-cerrar" title="Cerrar (Esc)" aria-label="Cerrar cámara">✕</button>
        <button type="button" class="cam-btn cam-luz oculto" title="Luz" aria-label="Encender o apagar la luz">⚡</button>
      </div>
      <div class="cam-zoom">1.0x</div>
      <div class="cam-abajo cam-controles">
        <button type="button" class="cam-btn cam-galeria" title="Elegir de la galería" aria-label="Elegir una foto de la galería">🖼️</button>
        <button type="button" class="cam-disparo" title="Tomar foto (Espacio)" aria-label="Tomar foto"></button>
        <button type="button" class="cam-btn cam-girar oculto" title="Cambiar de cámara" aria-label="Cambiar entre cámara frontal y trasera">🔄</button>
      </div>
      <div class="cam-abajo cam-revision-botones cam-oculto">
        <button type="button" class="cam-repetir">↺ Repetir</button>
        <button type="button" class="cam-enviar">Enviar ➤</button>
      </div>
    `;
    root.appendChild(overlay);
    const $ = (sel) => overlay.querySelector(sel);
    const video = $("video");
    // El mismo canvas sirve de "foto congelada" en la revisión y de origen del JPG.
    const canvas = $(".cam-revision");
    const btnDisparo = $(".cam-disparo");
    const btnLuz = $(".cam-luz");
    const btnGirar = $(".cam-girar");
    const $zoom = $(".cam-zoom");
    const esMovil = host.classList.contains("movil");

    let stream = null;
    let track = null;
    let facing = "environment";
    let luzEncendida = false;
    let zoomCap = null;          // {min, max, step} si la cámara permite zoom
    let zoomActual = 1;
    let enRevision = false;
    let fotoPromesa = null;      // Promise<Blob|null> del JPG que se codifica mientras el cliente revisa
    let cerrada = false;

    async function iniciarStream(modo) {
      if (stream) stream.getTracks().forEach((t) => t.stop());
      stream = null; track = null;
      let nuevo;
      try {
        // Sin restricciones el navegador entrega 640x480. Se pide la máxima resolución que la cámara permita
        // (ideal 4K; el navegador baja a lo que soporte el dispositivo).
        nuevo = await navigator.mediaDevices.getUserMedia({
          video: { facingMode: { ideal: modo }, width: { ideal: 4096 }, height: { ideal: 2160 } },
        });
      } catch (e1) {
        nuevo = await navigator.mediaDevices.getUserMedia({ video: true });
      }
      if (cerrada) { nuevo.getTracks().forEach((t) => t.stop()); return; }
      stream = nuevo;
      track = stream.getVideoTracks()[0] || null;
      video.srcObject = stream;
      const ajustes = (track && track.getSettings) ? track.getSettings() : {};
      // Espejo como en WhatsApp: cámara frontal (o la webcam de la laptop, que no informa facingMode).
      const frontal = ajustes.facingMode ? ajustes.facingMode === "user" : (modo === "user" || !esMovil);
      overlay.classList.toggle("espejo", frontal);
      // Luz (linterna) y zoom: solo si el navegador/cámara lo permiten (Chrome en Android, sobre todo).
      const caps = (track && track.getCapabilities) ? track.getCapabilities() : {};
      luzEncendida = false;
      btnLuz.classList.remove("encendido");
      btnLuz.classList.toggle("oculto", !caps.torch);
      zoomCap = (caps.zoom && caps.zoom.max > caps.zoom.min) ? caps.zoom : null;
      zoomActual = zoomCap ? (ajustes.zoom || zoomCap.min) : 1;
      $zoom.classList.remove("visible");
    }

    try {
      await iniciarStream(facing);
    } catch (e) {
      overlay.remove();
      agregarMensaje("⚠️ No se pudo acceder a la cámara. Revisa los permisos del navegador.", "sistema");
      return;
    }
    // Botón para cambiar de cámara solo si hay más de una (los nombres se conocen recién con el permiso dado).
    try {
      const dispositivos = await navigator.mediaDevices.enumerateDevices();
      if (dispositivos.filter((d) => d.kind === "videoinput").length > 1) btnGirar.classList.remove("oculto");
    } catch (_) { /* sin botón de girar */ }

    function cerrarCamara() {
      cerrada = true;
      if (stream) stream.getTracks().forEach((t) => t.stop());
      fotoPromesa = null;
      document.removeEventListener("keydown", teclas, true);
      overlay.remove();
    }
    function modoCamara() {
      enRevision = false;
      fotoPromesa = null;
      canvas.classList.add("cam-oculto");
      video.classList.remove("cam-oculto");
      $(".cam-controles").classList.remove("cam-oculto");
      $(".cam-revision-botones").classList.add("cam-oculto");
      $(".cam-enviar").disabled = false;
      btnDisparo.disabled = false;
    }

    // Captura INSTANTÁNEA, como WhatsApp: se copia al canvas el cuadro que el video muestra en el momento
    // exacto del toque y se deja congelado en pantalla; el JPG se codifica por detrás mientras se revisa.
    // (Antes se usaba ImageCapture.takePhoto(): en Android reconfigura el sensor y reenfoca, tarda 1-2 s y
    // la foto salía de lo que la cámara veía DESPUÉS del toque.) El cuadro del video ya viene a la máxima
    // resolución que la cámara entrega en vivo (se pide 4K al abrirla).
    const MAX_BYTES_FOTO = 9.5 * 1024 * 1024; // el servidor acepta hasta 10 MB
    async function codificarJpg() {
      for (const calidad of [0.92, 0.85, 0.75]) {
        const b = await new Promise((r) => canvas.toBlob(r, "image/jpeg", calidad));
        if (b && b.size <= MAX_BYTES_FOTO) return b;
      }
      return null;
    }
    function tomarFoto() {
      if (btnDisparo.disabled || !track || !video.videoWidth) return;
      btnDisparo.disabled = true;
      canvas.width = video.videoWidth;
      canvas.height = video.videoHeight;
      canvas.getContext("2d").drawImage(video, 0, 0);    // <- el instante del toque
      const destello = $(".cam-destello");
      destello.classList.add("activo");
      setTimeout(() => destello.classList.remove("activo"), 60);
      enRevision = true;
      canvas.classList.remove("cam-oculto");
      video.classList.add("cam-oculto");
      $(".cam-controles").classList.add("cam-oculto");
      $zoom.classList.remove("visible");
      $(".cam-revision-botones").classList.remove("cam-oculto");
      fotoPromesa = codificarJpg();
    }
    async function enviarFoto() {
      if (!enRevision || !fotoPromesa) return;
      const btnEnviar = $(".cam-enviar");
      btnEnviar.disabled = true;
      const promesa = fotoPromesa;
      const blob = await promesa;       // normalmente ya está lista: se codificó mientras se revisaba
      if (cerrada || promesa !== fotoPromesa) return;   // cerró o tocó "Repetir" mientras tanto
      if (!blob) {
        btnEnviar.disabled = false;
        agregarMensaje("⚠️ La foto es demasiado pesada. Intenta de nuevo.", "sistema");
        modoCamara();
        return;
      }
      cerrarCamara();
      subirArchivo(blob, `foto-${Date.now()}.jpg`);
    }

    $(".cam-cerrar").addEventListener("click", cerrarCamara);
    btnDisparo.addEventListener("click", tomarFoto);
    $(".cam-repetir").addEventListener("click", modoCamara);
    $(".cam-enviar").addEventListener("click", enviarFoto);
    $(".cam-galeria").addEventListener("click", () => { cerrarCamara(); $archivoInputFotos.click(); });
    btnGirar.addEventListener("click", async () => {
      btnGirar.disabled = true;
      const anterior = facing;
      facing = facing === "environment" ? "user" : "environment";
      try { await iniciarStream(facing); }
      catch (e) { facing = anterior; try { await iniciarStream(facing); } catch (_) { /* nada */ } }
      btnGirar.disabled = false;
    });
    btnLuz.addEventListener("click", async () => {
      if (!track) return;
      try {
        await track.applyConstraints({ advanced: [{ torch: !luzEncendida }] });
        luzEncendida = !luzEncendida;
        btnLuz.classList.toggle("encendido", luzEncendida);
      } catch (_) { btnLuz.classList.add("oculto"); }
    });

    // Zoom de la cámara (pellizco en el celular, rueda en la laptop) — solo si la cámara lo soporta.
    let ocultarZoomT = null;
    async function aplicarZoom(valor) {
      if (!zoomCap || !track) return;
      const v = Math.min(zoomCap.max, Math.max(zoomCap.min, valor));
      zoomActual = v;
      $zoom.textContent = (v / (zoomCap.min || 1)).toFixed(1) + "x";
      $zoom.classList.add("visible");
      clearTimeout(ocultarZoomT);
      ocultarZoomT = setTimeout(() => $zoom.classList.remove("visible"), 1500);
      try { await track.applyConstraints({ advanced: [{ zoom: v }] }); } catch (_) { /* nada */ }
    }
    const dedos = new Map();
    let distIni = 0, zoomIni = 1;
    const vista = $(".cam-vista");
    vista.addEventListener("pointerdown", (e) => {
      dedos.set(e.pointerId, { x: e.clientX, y: e.clientY });
      if (dedos.size === 2) {
        const [a, b] = [...dedos.values()];
        distIni = Math.hypot(a.x - b.x, a.y - b.y); zoomIni = zoomActual;
      }
    });
    vista.addEventListener("pointermove", (e) => {
      if (!dedos.has(e.pointerId)) return;
      dedos.set(e.pointerId, { x: e.clientX, y: e.clientY });
      if (dedos.size === 2 && distIni && !video.classList.contains("cam-oculto")) {
        const [a, b] = [...dedos.values()];
        aplicarZoom(zoomIni * Math.hypot(a.x - b.x, a.y - b.y) / distIni);
      }
    });
    const finDedo = (e) => { dedos.delete(e.pointerId); if (dedos.size < 2) distIni = 0; };
    vista.addEventListener("pointerup", finDedo);
    vista.addEventListener("pointercancel", finDedo);
    vista.addEventListener("wheel", (e) => {
      if (!zoomCap || video.classList.contains("cam-oculto")) return;
      e.preventDefault();
      aplicarZoom(zoomActual + (e.deltaY < 0 ? 1 : -1) * Math.max(zoomCap.step || 0.1, (zoomCap.max - zoomCap.min) / 20));
    }, { passive: false });

    // Teclado (laptop): Esc cierra (o vuelve desde la revisión), Espacio/Enter toma la foto o la envía.
    function teclas(e) {
      if (e.repeat) return;
      // Que un botón con foco no se "clickee" además con la misma tecla (doble acción).
      if (root.activeElement && overlay.contains(root.activeElement)) root.activeElement.blur();
      if (e.key === "Escape") {
        e.preventDefault(); e.stopPropagation();
        if (enRevision) modoCamara(); else cerrarCamara();
      } else if (e.key === " " || e.key === "Enter") {
        e.preventDefault(); e.stopPropagation();
        if (enRevision) enviarFoto(); else tomarFoto();
      }
    }
    document.addEventListener("keydown", teclas, true);
  }

  // Extensiones de foto que se previsualizan como en WhatsApp (HEIC/AVIF/TIFF el servidor los pasa a JPG).
  const EXT_FOTO_LOCAL = /\.(jpe?g|jpe|jfif|png|gif|webp|bmp|heic|heif|avif|tiff?)$/i;

  // Mismo límite que el servidor (_MAX_SUBIDA_BYTES en main.py): se avisa ANTES de gastar datos subiéndolo.
  const MAX_SUBIDA_BYTES = 20 * 1024 * 1024;
  function mbTexto(bytes) { return (bytes / (1024 * 1024)).toFixed(1).replace(".", ","); }
  // Por qué no se pudo enviar un archivo: se le explica al cliente y queda en la conversación (el servidor lo guarda
  // y se lo muestra al asesor). Sin conexión, el mismo texto solo aquí.
  function avisarArchivoRechazado(motivo, nombre, tamano) {
    if (ws && ws.readyState === WebSocket.OPEN && conexionLista) {
      enviar({ type: "archivo_rechazado", payload: { motivo, nombre: String(nombre || "").slice(0, 120), tamano: tamano || 0 } });
      return;
    }
    const n = nombre ? `«${nombre}»` : "tu archivo";
    const textos = {
      grande: `⚠️ No pudimos recibir ${n} porque pesa ${mbTexto(tamano || 0)} MB y el máximo es 20 MB. Puedes enviarnos una foto de tu receta 📷 o un PDF más liviano.`,
      tipo: `⚠️ No pudimos recibir ${n}: ese tipo de archivo no se puede enviar. Envíanos una foto (JPG o PNG) o un PDF.`,
      invalido: `⚠️ No pudimos abrir ${n}: parece dañado o no es el formato que indica. Intenta enviarnos una foto de tu receta 📷 o guardar el PDF de nuevo.`,
    };
    agregarMensaje(textos[motivo] || "⚠️ No se pudo subir el archivo. Intenta de nuevo.", "sistema");
  }

  async function subirArchivo(file, nombreForzado) {
    const nombre = nombreForzado || file.name || "archivo";
    const respondidoAId = respondiendoAId;
    // Como WhatsApp: si es una foto, la burbuja la muestra AL INSTANTE (copia local, semitransparente
    // mientras sube) y al terminar se cambia por la del servidor (ya en JPG). Documentos: nombre del archivo.
    const esFoto = (file.type || "").startsWith("image/") || EXT_FOTO_LOCAL.test(nombre);
    const div = agregarMensaje(esFoto ? "" : `📎 ${nombre}`, "usuario", null, null,
      { respondidoA: respondiendoAPreview, esArchivo: true });
    div.classList.add("subiendo");
    const spanTexto = div.querySelector(".texto-mensaje");
    const estadoSubida = document.createElement("span");
    estadoSubida.className = "estado-subida";
    estadoSubida.textContent = "⏳ Enviando...";
    spanTexto.after(estadoSubida);
    let localUrl = null;
    let img = null;
    if (esFoto) {
      img = document.createElement("img");
      img.className = "msg-imagen";
      try { localUrl = URL.createObjectURL(file); } catch (_) { localUrl = null; }
      // HEIC no se puede dibujar en Chrome/Android: queda un recuadro gris hasta que llegue el JPG del servidor.
      img.onerror = () => { img.onerror = null; img.removeAttribute("src"); img.classList.add("sin-previa"); };
      if (localUrl) img.src = localUrl; else img.classList.add("sin-previa");
      img.addEventListener("click", () => { const u = img.dataset.urlServidor || localUrl; if (u) abrirLightbox(u); });
      spanTexto.before(img);
      spanTexto.style.display = "none";
      scrollAlFinal();
    }
    const liberarLocal = () => { if (localUrl) { try { URL.revokeObjectURL(localUrl); } catch (_) { /* nada */ } localUrl = null; } };
    agregarMensaje(textoEsperaSubida, "sistema");
    cancelarRespuesta();
    $textoInput.disabled = true;
    $enviarBtn.disabled = true;
    $adjuntarBtn.disabled = true;
    try {
      const formData = new FormData();
      formData.append("file", file, nombre);
      formData.append("conversacion_id", conversacionIdActual);
      formData.append("sesion_token", sesionTokenActual);
      if (file.size > MAX_SUBIDA_BYTES) throw { motivo: "grande" };
      const resp = await fetch(`${API_BASE}/upload`, { method: "POST", body: formData });
      if (!resp.ok) {
        let detalle = "";
        try { detalle = String((await resp.json()).detail || ""); } catch (_) { /* sin cuerpo */ }
        let motivo = null;
        if (resp.status === 413 || /grande/i.test(detalle)) motivo = "grande";
        else if (/solo se permiten/i.test(detalle)) motivo = "tipo";
        else if (/no es (una imagen|un PDF|un documento)/i.test(detalle)) motivo = "invalido";
        throw { motivo };
      }
      const data = await resp.json();
      enviar({ type: "archivo_subido", payload: { url: data.url, ruta: data.ruta, respondido_a_id: respondidoAId, nombre: String(nombre).slice(0, 120) } });
      div.classList.remove("subiendo");
      estadoSubida.remove();
      const urlServidor = urlArchivoWidget(data.ruta);
      if (img && esImagen(data.ruta)) {
        img.dataset.urlServidor = urlServidor;
        const definitiva = new Image();
        definitiva.onload = () => { img.onerror = null; img.classList.remove("sin-previa"); img.src = urlServidor; liberarLocal(); };
        definitiva.onerror = () => { /* se queda la copia local; al recargar se verá la del servidor */ };
        definitiva.src = urlServidor;
      } else {
        // Documento (o una foto que el servidor no pudo convertir): enlace para abrirlo.
        if (img) { img.remove(); liberarLocal(); }
        spanTexto.style.display = "";
        spanTexto.textContent = "";
        const a = document.createElement("a");
        a.href = urlServidor; a.target = "_blank"; a.rel = "noopener noreferrer";
        a.className = "msg-archivo-link"; a.style.color = "inherit";
        a.textContent = `📄 ${nombre}`;
        spanTexto.appendChild(a);
      }
    } catch (e) {
      // No llegó al servidor: la burbuja queda marcada y se saca de la cola de ✓ para que el
      // siguiente mensaje no reciba el id de esta.
      div.classList.remove("subiendo");
      const motivo = e && e.motivo;
      estadoSubida.textContent = motivo === "grande" ? `⚠️ No se envió: pesa ${mbTexto(file.size)} MB (máx. 20 MB)`
        : motivo === "tipo" ? "⚠️ No se envió: tipo de archivo no permitido"
        : motivo === "invalido" ? "⚠️ No se envió: el archivo parece dañado"
        : "⚠️ No se envió";
      const check = div.querySelector(".check");
      if (check) {
        const i = checksPendientesRecibido.indexOf(check);
        if (i >= 0) checksPendientesRecibido.splice(i, 1);
        check.remove();
      }
      const j = divsPendientesId.indexOf(div);
      if (j >= 0) divsPendientesId.splice(j, 1);
      if (motivo) avisarArchivoRechazado(motivo, nombre, file.size);
      else agregarMensaje("⚠️ No se pudo subir el archivo. Revisa tu conexión e intenta de nuevo.", "sistema");
    } finally {
      $textoInput.disabled = false;
      $enviarBtn.disabled = false;
      $adjuntarBtn.disabled = false;
      actualizarIconoEnviar();
    }
  }
})();
