/* Línea Preferente — módulo de la consola de supervisor (Sofi Desk).
   1) Mantenimiento de los contactos aprobados (brokers, RR.HH. de empresas clientes, Postventa): solo lo ven los
      supervisores que tienen la campaña linea_preferente (o el supervisor máximo). Si el servidor responde 403, el
      módulo no muestra nada.
   2) Alerta "Línea Preferente sin atender": escucha pasiva del WebSocket de supervisor (mismo patrón que
      supervisor_resumen.js). El servidor solo la manda a los supervisores de la campaña. Suena, queda en pantalla
      hasta cerrarla y, si el navegador lo permite, muestra una notificación del sistema.
   Se carga con UNA línea en <head> de supervisor.html, ANTES del script de la página:
       <script src="/static/linea_preferente.js"></script> */
(function () {
  "use strict";

  const API = "/supervisor/linea-preferente";
  let datos = { contactos: [], tipos: {}, url_app: "" };
  let habilitado = false;

  const token = () => { try { return tokenGuardado || null; } catch (e) { return null; } };   // global de supervisor.html
  const base = () => { try { return urlBaseGuardada || location.origin; } catch (e) { return location.origin; } };
  const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  async function api(ruta, opciones) {
    const r = await fetch(base() + ruta, Object.assign({}, opciones || {}, {
      headers: Object.assign({ Authorization: "Bearer " + token() }, (opciones && opciones.body) ? { "Content-Type": "application/json" } : {}),
    }));
    let cuerpo = {};
    try { cuerpo = await r.json(); } catch (e) { /* sin cuerpo */ }
    if (!r.ok) {
      const err = new Error((cuerpo && cuerpo.detail) || ("Error " + r.status));
      err.status = r.status;
      throw err;
    }
    return cuerpo;
  }

  // ---------------------------------------------------------------------------------------------------------
  // Alerta: escucha pasiva del WebSocket de supervisor
  // ---------------------------------------------------------------------------------------------------------
  const WS_ORIGINAL = window.WebSocket;
  function WSEnvuelto(url, protocolos) {
    const ws = protocolos === undefined ? new WS_ORIGINAL(url) : new WS_ORIGINAL(url, protocolos);
    if (String(url).indexOf("/ws/supervisor") !== -1) {
      ws.addEventListener("message", (ev) => {
        try {
          const m = JSON.parse(ev.data);
          if (m.type === "alerta_preferente") mostrarAlerta(m.payload || {});
        } catch (e) { /* no es JSON */ }
      });
    }
    return ws;
  }
  WSEnvuelto.prototype = WS_ORIGINAL.prototype;
  ["CONNECTING", "OPEN", "CLOSING", "CLOSED"].forEach((k) => { WSEnvuelto[k] = WS_ORIGINAL[k]; });
  window.WebSocket = WSEnvuelto;

  let audio = null;
  function sonar() {
    try {
      if (!audio) audio = new Audio("/static/sonidos/notificacion.mp3");
      audio.currentTime = 0;
      const p = audio.play();
      if (p && p.catch) p.catch(() => {});
    } catch (e) { /* sin sonido */ }
  }

  let tituloOriginal = null, timerTitulo = null;
  function parpadearTitulo() {
    if (timerTitulo) return;
    tituloOriginal = document.title;
    let on = false;
    timerTitulo = setInterval(() => {
      on = !on;
      document.title = on ? "🚨 Línea Preferente sin atender" : tituloOriginal;
      if (!document.hidden && !document.getElementById("lpAlertas")?.children.length) pararTitulo();
    }, 1000);
  }
  function pararTitulo() {
    if (timerTitulo) { clearInterval(timerTitulo); timerTitulo = null; }
    if (tituloOriginal) document.title = tituloOriginal;
  }

  function contenedorAlertas() {
    let c = document.getElementById("lpAlertas");
    if (!c) {
      c = document.createElement("div");
      c.id = "lpAlertas";
      c.setAttribute("aria-live", "assertive");
      c.style.cssText = "position:fixed;left:16px;bottom:16px;z-index:100000;display:flex;flex-direction:column;gap:8px;max-width:min(440px,calc(100vw - 32px));";
      document.body.appendChild(c);
    }
    return c;
  }

  function escucharDesdeAlerta(i) {
    try {
      if (typeof escuchar === "function") {   // función de supervisor.html
        escuchar(i.conversacion_id, i.cliente || ("Conversación #" + i.conversacion_id), "", null, null, "");
        return true;
      }
    } catch (e) { /* sin acceso */ }
    return false;
  }

  function mostrarAlerta(p) {
    const items = (p && p.items) || [];
    if (!items.length) return;
    const cont = contenedorAlertas();
    items.forEach((i) => {
      const previa = cont.querySelector(`[data-conv="${Number(i.conversacion_id)}"]`);
      if (previa) previa.remove();   // se reemplaza por la alerta con los minutos actualizados
      const caja = document.createElement("div");
      caja.dataset.conv = String(Number(i.conversacion_id));
      caja.style.cssText = "background:#fff;border:1px solid #F1C6C2;border-left:6px solid #D0392F;border-radius:10px;padding:12px 34px 12px 14px;box-shadow:0 10px 30px rgba(16,35,58,.25);font-size:13px;line-height:1.45;position:relative;";
      const estado = i.estado === "en_cola" ? "en cola, sin asesor" : `asignada a ${esc(i.asesor || "un asesor")}, sin respuesta`;
      caja.innerHTML = `<div style="font-weight:700;color:#B3261E;margin-bottom:4px">🚨 Línea Preferente sin atender · ${Number(i.minutos) || 0} min</div>
        <div><b>${esc(i.cliente || "Contacto")}</b>${i.empresa && i.empresa !== "-" ? " · " + esc(i.empresa) : ""}</div>
        <div>${i.solicitud ? "📌 " + esc(i.solicitud) + " · " : ""}#${Number(i.conversacion_id)} · ${estado}</div>
        <div style="margin-top:8px"><button type="button" class="lp-ver" style="border:0;background:#0A4C8C;color:#fff;border-radius:7px;padding:6px 12px;font:inherit;font-weight:600;cursor:pointer">👂 Ver conversación</button></div>
        <button type="button" class="lp-x" aria-label="Cerrar" style="position:absolute;top:6px;right:8px;border:0;background:none;font-size:18px;cursor:pointer;color:#4A5B70">×</button>`;
      caja.querySelector(".lp-x").onclick = () => { caja.remove(); if (!cont.children.length) pararTitulo(); };
      caja.querySelector(".lp-ver").onclick = () => {
        if (escucharDesdeAlerta(i)) { caja.remove(); if (!cont.children.length) pararTitulo(); }
      };
      cont.appendChild(caja);
    });
    while (cont.children.length > 5) cont.firstChild.remove();
    sonar();
    parpadearTitulo();
    try {
      if ("Notification" in window && Notification.permission === "granted" && document.hidden) {
        const i = items[0];
        const n = new Notification("🚨 Línea Preferente sin atender", {
          body: `${i.cliente || "Contacto"}${i.solicitud ? " · " + i.solicitud : ""} · ${Number(i.minutos) || 0} min`,
          tag: "linea-preferente", renotify: true, requireInteraction: true,
        });
        n.onclick = () => { window.focus(); n.close(); };
      }
    } catch (e) { /* sin notificaciones */ }
  }

  // ---------------------------------------------------------------------------------------------------------
  // Mantenimiento de contactos
  // ---------------------------------------------------------------------------------------------------------
  function crearModal() {
    if (document.getElementById("lpModal")) return document.getElementById("lpModal");
    const fondo = document.createElement("div");
    fondo.id = "lpModal";
    fondo.style.cssText = "position:fixed;inset:0;background:rgba(10,30,60,.45);z-index:99990;display:none;align-items:flex-start;justify-content:center;overflow:auto;padding:30px 12px;";
    fondo.innerHTML = `
      <div role="dialog" aria-modal="true" aria-labelledby="lpTitulo" style="background:#fff;border-radius:14px;max-width:980px;width:100%;padding:20px 22px;box-shadow:0 20px 60px rgba(0,0,0,.25);font-size:13.5px;">
        <div style="display:flex;align-items:center;gap:10px;margin-bottom:6px">
          <h3 id="lpTitulo" style="margin:0;font-size:18px">⭐ Línea Preferente</h3>
          <button type="button" id="lpCerrar" aria-label="Cerrar" style="margin-left:auto;border:0;background:none;font-size:22px;cursor:pointer;color:#4A5B70">×</button>
        </div>
        <p style="margin:0 0 12px;color:#4A5B70">Grupos por broker: sus contactos y Postventa abren <b>temas</b> en la app y cada tema llega a la campaña <b>⭐ Línea Preferente</b>. Solo los contactos activos pueden ingresar (validan su celular con código SMS).</p>
        <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;background:#F3F7FB;border:1px solid #E1E8F0;border-radius:10px;padding:10px 12px;margin-bottom:14px">
          <span>📲 Enlace del app:</span><code id="lpUrl" style="background:#fff;border:1px solid #E1E8F0;border-radius:6px;padding:3px 8px"></code>
          <button type="button" id="lpCopiar" class="gris chico">Copiar</button>
          <button type="button" id="lpNotif" class="gris chico" style="margin-left:auto">🔔 Activar alertas del navegador</button>
        </div>
        <div role="tablist" style="display:flex;gap:6px;margin-bottom:12px;border-bottom:1px solid #E1E8F0">
          <button type="button" role="tab" class="lp-tab" data-tab="grupos" style="border:0;background:none;padding:8px 12px;font:inherit;font-weight:700;cursor:pointer;border-bottom:3px solid #0A4C8C">👥 Grupos</button>
          <button type="button" role="tab" class="lp-tab" data-tab="contactos" style="border:0;background:none;padding:8px 12px;font:inherit;font-weight:600;cursor:pointer;border-bottom:3px solid transparent;color:#4A5B70">📇 Contactos</button>
        </div>
        <div id="lpTabGrupos">
          <form id="lpGForm" autocomplete="off" style="display:flex;gap:8px;flex-wrap:wrap;align-items:end;border:1px solid #E1E8F0;border-radius:10px;padding:12px;margin-bottom:12px">
            <label style="flex:1;min-width:220px">Nuevo grupo (un grupo por broker)<input id="lpGNombre" maxlength="120" placeholder="Ej.: Corredora Pacífico Brokers" style="width:100%;box-sizing:border-box"></label>
            <button type="submit">➕ Crear grupo</button>
            <div id="lpGMsg" style="flex-basis:100%;font-size:12.5px;min-height:16px"></div>
          </form>
          <input id="lpGBuscar" type="search" placeholder="Buscar grupo o miembro" style="width:100%;box-sizing:border-box;margin-bottom:8px;padding:8px 10px;border:1px solid #E1E8F0;border-radius:7px;font:inherit">
          <div id="lpGLista" style="max-height:56vh;overflow:auto"></div>
        </div>
        <div id="lpTabContactos" style="display:none">
        <form id="lpForm" autocomplete="off" style="display:grid;grid-template-columns:repeat(auto-fill,minmax(170px,1fr));gap:8px;align-items:end;border:1px solid #E1E8F0;border-radius:10px;padding:12px;margin-bottom:14px">
          <input type="hidden" id="lpId">
          <label>Celular *<input id="lpCelular" inputmode="numeric" maxlength="15" placeholder="987654321" style="width:100%;box-sizing:border-box"></label>
          <label>Nombre *<input id="lpNombre" maxlength="150" style="width:100%;box-sizing:border-box"></label>
          <label>Tipo *<select id="lpTipo" style="width:100%;box-sizing:border-box"></select></label>
          <label>Empresa / corredora<input id="lpEmpresa" maxlength="150" style="width:100%;box-sizing:border-box"></label>
          <label>Cargo<input id="lpCargo" maxlength="100" style="width:100%;box-sizing:border-box"></label>
          <label>Notas internas<input id="lpNotas" maxlength="1000" style="width:100%;box-sizing:border-box"></label>
          <label style="display:flex;gap:6px;align-items:center"><input type="checkbox" id="lpActivo" checked> Activo</label>
          <div style="display:flex;gap:6px">
            <button type="submit" id="lpGuardar">➕ Agregar</button>
            <button type="button" id="lpCancelar" class="gris" style="display:none">Cancelar</button>
          </div>
          <div id="lpMsg" style="grid-column:1/-1;font-size:12.5px;min-height:16px"></div>
        </form>
        <input id="lpBuscar" type="search" placeholder="Buscar por nombre, celular o empresa" style="width:100%;box-sizing:border-box;margin-bottom:8px;padding:8px 10px;border:1px solid #E1E8F0;border-radius:7px;font:inherit">
        <div id="lpLista" style="max-height:52vh;overflow:auto"></div>
        </div>
      </div>`;
    document.body.appendChild(fondo);
    const $ = (id) => document.getElementById(id);
    $("lpCerrar").onclick = cerrar;
    fondo.addEventListener("click", (e) => { if (e.target === fondo) cerrar(); });
    document.addEventListener("keydown", (e) => { if (e.key === "Escape" && fondo.style.display === "flex") cerrar(); });
    $("lpCopiar").onclick = async () => {
      try { await navigator.clipboard.writeText(datos.url_app || ""); $("lpCopiar").textContent = "¡Copiado!"; }
      catch (e) { $("lpCopiar").textContent = "Cópialo a mano"; }
      setTimeout(() => { $("lpCopiar").textContent = "Copiar"; }, 2000);
    };
    $("lpNotif").onclick = async () => {
      if (!("Notification" in window)) { alert("Este navegador no permite notificaciones."); return; }
      const p = await Notification.requestPermission();
      pintarBotonNotif();
      if (p === "granted") sonar();
    };
    $("lpBuscar").oninput = pintarLista;
    fondo.querySelectorAll(".lp-tab").forEach((b) => { b.onclick = () => cambiarTab(b.dataset.tab); });
    $("lpGBuscar").oninput = pintarGrupos;
    $("lpGForm").onsubmit = async (e) => {
      e.preventDefault();
      try {
        await api(API + "/grupos", { method: "POST", body: JSON.stringify({ nombre: $("lpGNombre").value }) });
        $("lpGNombre").value = "";
        mensajeG("✅ Grupo creado. Agrégale miembros abajo.", false);
        await cargarGrupos();
      } catch (err) { mensajeG(err.message, true); }
    };
    $("lpCancelar").onclick = limpiarForm;
    $("lpForm").onsubmit = async (e) => {
      e.preventDefault();
      const cuerpo = {
        id: $("lpId").value ? Number($("lpId").value) : null,
        celular: $("lpCelular").value, nombre: $("lpNombre").value, tipo: $("lpTipo").value,
        empresa: $("lpEmpresa").value, cargo: $("lpCargo").value, notas: $("lpNotas").value, activo: $("lpActivo").checked,
      };
      $("lpGuardar").disabled = true;
      try {
        await api(API, { method: "POST", body: JSON.stringify(cuerpo) });
        mensaje("✅ Guardado.", false);
        limpiarForm();
        await cargar();
      } catch (err) { mensaje(err.message, true); }
      finally { $("lpGuardar").disabled = false; }
    };
    return fondo;
  }

  function mensaje(texto, error) {
    const m = document.getElementById("lpMsg");
    if (!m) return;
    m.textContent = texto || "";
    m.style.color = error ? "#B3261E" : "#1E7B4F";
  }

  function pintarBotonNotif() {
    const b = document.getElementById("lpNotif");
    if (!b) return;
    const p = ("Notification" in window) ? Notification.permission : "no";
    b.textContent = p === "granted" ? "🔔 Alertas del navegador activas" : "🔔 Activar alertas del navegador";
    b.disabled = p === "granted" || p === "denied";
    if (p === "denied") b.textContent = "🔕 Alertas bloqueadas en el navegador";
  }

  function limpiarForm() {
    const $ = (id) => document.getElementById(id);
    ["lpId", "lpCelular", "lpNombre", "lpEmpresa", "lpCargo", "lpNotas"].forEach((id) => { $(id).value = ""; });
    $("lpActivo").checked = true;
    $("lpTipo").value = "broker";
    $("lpGuardar").textContent = "➕ Agregar";
    $("lpCancelar").style.display = "none";
  }

  function editar(c) {
    const $ = (id) => document.getElementById(id);
    $("lpId").value = c.id; $("lpCelular").value = c.celular; $("lpNombre").value = c.nombre; $("lpTipo").value = c.tipo;
    $("lpEmpresa").value = c.empresa || ""; $("lpCargo").value = c.cargo || ""; $("lpNotas").value = c.notas || "";
    $("lpActivo").checked = !!c.activo;
    $("lpGuardar").textContent = "💾 Guardar cambios";
    $("lpCancelar").style.display = "";
    mensaje("Editando a " + c.nombre + ".", false);
    $("lpNombre").focus();
  }

  const fecha = (iso) => {
    if (!iso) return "—";
    try { return new Date(iso).toLocaleString("es-PE", { dateStyle: "short", timeStyle: "short" }); } catch (e) { return iso; }
  };

  function pintarLista() {
    const lista = document.getElementById("lpLista");
    if (!lista) return;
    const q = (document.getElementById("lpBuscar").value || "").trim().toLowerCase();
    const filas = datos.contactos.filter((c) => !q || [c.nombre, c.celular, c.empresa, c.cargo].join(" ").toLowerCase().includes(q));
    if (!filas.length) {
      lista.innerHTML = `<div style="padding:16px;color:#4A5B70;text-align:center">${datos.contactos.length ? "Sin resultados." : "Todavía no hay contactos aprobados. Agrega el primero arriba."}</div>`;
      return;
    }
    lista.innerHTML = `<table style="width:100%;border-collapse:collapse">
      <thead><tr style="text-align:left;color:#4A5B70;font-size:12px;border-bottom:1px solid #E1E8F0">
        <th style="padding:6px">Contacto</th><th style="padding:6px">Celular</th><th style="padding:6px">Tipo</th>
        <th style="padding:6px">Empresa · cargo</th><th style="padding:6px">Último uso</th><th style="padding:6px">Estado</th><th style="padding:6px"></th></tr></thead>
      <tbody>${filas.map((c) => `<tr data-id="${Number(c.id)}" style="border-bottom:1px solid #F0F3F7;${c.activo ? "" : "opacity:.55"}">
        <td style="padding:6px"><b>${esc(c.nombre)}</b>${c.notas ? `<div style="font-size:11.5px;color:#4A5B70">${esc(c.notas)}</div>` : ""}</td>
        <td style="padding:6px;white-space:nowrap">${esc(c.celular)}</td>
        <td style="padding:6px">${esc(c.tipo_nombre)}</td>
        <td style="padding:6px">${esc(c.empresa || "—")}${c.cargo ? " · " + esc(c.cargo) : ""}</td>
        <td style="padding:6px;white-space:nowrap">${fecha(c.ultimo_uso_en)}</td>
        <td style="padding:6px">${c.activo ? "🟢 Activo" : "⚪ Inactivo"}</td>
        <td style="padding:6px;white-space:nowrap;text-align:right">
          <button type="button" class="gris chico" data-acc="editar" title="Editar">✏️</button>
          <button type="button" class="gris chico" data-acc="activo" title="${c.activo ? "Desactivar" : "Activar"}">${c.activo ? "⏸️" : "▶️"}</button>
          <button type="button" class="gris chico" data-acc="sms" title="Enviarle por SMS el enlace del app" ${c.activo ? "" : "disabled"}>📲</button>
          <button type="button" class="gris chico" data-acc="borrar" title="Eliminar">🗑️</button>
        </td></tr>`).join("")}</tbody></table>`;
    lista.querySelectorAll("button[data-acc]").forEach((b) => {
      b.onclick = async () => {
        const c = datos.contactos.find((x) => String(x.id) === b.closest("tr").dataset.id);
        if (!c) return;
        const acc = b.dataset.acc;
        try {
          if (acc === "editar") { editar(c); return; }
          if (acc === "activo") {
            await api(API, { method: "POST", body: JSON.stringify(Object.assign({}, c, { activo: !c.activo })) });
            mensaje(c.activo ? `⏸️ ${c.nombre} ya no podrá entrar a la Línea Preferente.` : `▶️ ${c.nombre} vuelve a tener acceso.`, false);
          } else if (acc === "sms") {
            if (!confirm(`¿Enviar a ${c.nombre} (${c.celular}) el SMS con el enlace del app?`)) return;
            b.disabled = true;
            await api(`${API}/${Number(c.id)}/sms`, { method: "POST" });
            mensaje(`📲 SMS enviado a ${c.nombre}.`, false);
          } else if (acc === "borrar") {
            if (!confirm(`¿Eliminar a ${c.nombre} (${c.celular})? Ya no podrá entrar a la Línea Preferente.`)) return;
            await api(`${API}/${Number(c.id)}`, { method: "DELETE" });
            mensaje(`🗑️ ${c.nombre} eliminado.`, false);
          }
          await cargar();
        } catch (err) { mensaje(err.message, true); b.disabled = false; }
      };
    });
  }

  // ---------------------------------------------------------------------------------------------------------
  // Grupos
  // ---------------------------------------------------------------------------------------------------------
  let datosG = { grupos: [], contactos: [] };
  function cambiarTab(tab) {
    document.querySelectorAll("#lpModal .lp-tab").forEach((b) => {
      const sel = b.dataset.tab === tab;
      b.style.borderBottomColor = sel ? "#0A4C8C" : "transparent"; b.style.fontWeight = sel ? "700" : "600"; b.style.color = sel ? "" : "#4A5B70";
    });
    document.getElementById("lpTabGrupos").style.display = tab === "grupos" ? "" : "none";
    document.getElementById("lpTabContactos").style.display = tab === "contactos" ? "" : "none";
    if (tab === "grupos") cargarGrupos().catch((err) => mensajeG(err.message, true));
  }
  function mensajeG(texto, error) {
    const m = document.getElementById("lpGMsg");
    if (!m) return;
    m.textContent = texto || ""; m.style.color = error ? "#B3261E" : "#1E7B4F";
  }
  async function cargarGrupos() {
    datosG = await api(API + "/grupos");
    pintarGrupos();
  }
  function pintarGrupos() {
    const lista = document.getElementById("lpGLista");
    if (!lista) return;
    const q = (document.getElementById("lpGBuscar").value || "").trim().toLowerCase();
    const grupos = datosG.grupos.filter((g) => !q || (g.nombre + " " + g.miembros.map((m) => m.nombre + " " + m.celular).join(" ")).toLowerCase().includes(q));
    if (!grupos.length) {
      lista.innerHTML = `<div style="padding:16px;color:#4A5B70;text-align:center">${datosG.grupos.length ? "Sin resultados." : "Todavía no hay grupos. Crea el primero arriba."}</div>`;
      return;
    }
    const activos = datosG.contactos.filter((c) => c.activo);
    lista.innerHTML = grupos.map((g) => {
      const ids = new Set(g.miembros.map((m) => m.id));
      const opciones = activos.filter((c) => !ids.has(c.id))
        .map((c) => `<option value="${Number(c.id)}">${esc(c.nombre)} · ${esc(c.tipo_nombre)} · ${esc(c.celular)}</option>`).join("");
      return `<div data-g="${Number(g.id)}" style="border:1px solid #E1E8F0;border-radius:10px;padding:12px;margin-bottom:10px;${g.activo ? "" : "opacity:.6"}">
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
          <b style="font-size:15px">${esc(g.nombre)}</b>
          <span style="font-size:12px;color:#4A5B70">${g.miembros.length} miembros · ${g.temas} temas · ${g.abiertos} abiertos</span>
          <span style="margin-left:auto;display:flex;gap:6px">
            <button type="button" class="gris chico" data-acc="renombrar">✏️ Renombrar</button>
            <button type="button" class="gris chico" data-acc="activo">${g.activo ? "⏸️ Desactivar" : "▶️ Activar"}</button>
          </span>
        </div>
        <div style="display:flex;flex-wrap:wrap;gap:6px;margin:10px 0">
          ${g.miembros.map((m) => `<span style="display:inline-flex;align-items:center;gap:6px;background:${m.tipo === "postventa" ? "#FBF3DF" : "#F3F7FB"};border:1px solid #E1E8F0;border-radius:999px;padding:4px 6px 4px 10px;font-size:12.5px">
            ${esc(m.nombre)} <small style="color:#4A5B70">${esc(m.rol)}</small>
            <button type="button" data-quitar="${Number(m.id)}" title="Quitar del grupo" aria-label="Quitar a ${esc(m.nombre)}" style="border:0;background:none;cursor:pointer;color:#B3261E;font-size:15px;line-height:1">×</button></span>`).join("")
            || '<span style="color:#4A5B70;font-size:12.5px">Sin miembros todavía.</span>'}
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
          <select data-sel style="flex:1;min-width:240px"><option value="">Agregar contacto existente…</option>${opciones}</select>
          <label style="display:flex;gap:4px;align-items:center;font-size:12.5px"><input type="checkbox" data-sms checked> Enviar SMS de invitación</label>
          <button type="button" data-acc="agregar">➕ Agregar</button>
        </div>
        <div style="font-size:11.5px;color:#4A5B70;margin-top:6px">¿No está en la lista? Créalo primero en la pestaña 📇 Contactos.</div>
      </div>`;
    }).join("");
    lista.querySelectorAll("[data-g]").forEach((caja) => {
      const g = datosG.grupos.find((x) => String(x.id) === caja.dataset.g);
      caja.querySelectorAll("[data-quitar]").forEach((b) => { b.onclick = async () => {
        const m = g.miembros.find((x) => String(x.id) === b.dataset.quitar);
        if (!confirm(`¿Quitar a ${m ? m.nombre : "esta persona"} del grupo ${g.nombre}?`)) return;
        try { await api(`${API}/grupos/${g.id}/miembros/${b.dataset.quitar}`, { method: "DELETE" }); await cargarGrupos(); }
        catch (err) { mensajeG(err.message, true); }
      }; });
      caja.querySelector('[data-acc="agregar"]').onclick = async () => {
        const id = caja.querySelector("[data-sel]").value;
        if (!id) { mensajeG("Elige un contacto para agregar.", true); return; }
        try {
          const r = await api(`${API}/grupos/${g.id}/miembros`, { method: "POST",
            body: JSON.stringify({ contacto_existente_id: Number(id), enviar_sms: caja.querySelector("[data-sms]").checked }) });
          mensajeG(`✅ ${r.nombre} agregado a ${g.nombre}${r.sms ? " (SMS enviado)" : ""}.`, false);
          await cargarGrupos();
        } catch (err) { mensajeG(err.message, true); }
      };
      caja.querySelector('[data-acc="activo"]').onclick = async () => {
        if (g.activo && !confirm(`¿Desactivar el grupo ${g.nombre}? Sus miembros dejarán de verlo.`)) return;
        try { await api(`${API}/grupos/${g.id}`, { method: "POST", body: JSON.stringify({ activo: !g.activo }) }); await cargarGrupos(); }
        catch (err) { mensajeG(err.message, true); }
      };
      caja.querySelector('[data-acc="renombrar"]').onclick = async () => {
        const nombre = prompt("Nuevo nombre del grupo:", g.nombre);
        if (!nombre || nombre === g.nombre) return;
        try { await api(`${API}/grupos/${g.id}`, { method: "POST", body: JSON.stringify({ nombre }) }); await cargarGrupos(); }
        catch (err) { mensajeG(err.message, true); }
      };
    });
  }

  async function cargar() {
    datos = await api(API);
    const sel = document.getElementById("lpTipo");
    if (sel && !sel.options.length) {
      Object.entries(datos.tipos || {}).forEach(([k, v]) => { const o = document.createElement("option"); o.value = k; o.textContent = v; sel.appendChild(o); });
      sel.value = "broker";
    }
    const url = document.getElementById("lpUrl");
    if (url) url.textContent = datos.url_app || "";
    pintarLista();
  }

  async function abrir() {
    const m = crearModal();
    if (m.style.display === "flex") return;
    m.style.display = "flex";
    pintarBotonNotif();
    try { await cargar(); } catch (err) { mensaje(err.message, true); }
    cambiarTab("grupos");
  }
  function cerrar() {
    const m = document.getElementById("lpModal");
    if (m) m.style.display = "none";
  }

  function agregarAccesos() {
    if (document.getElementById("btnLineaPreferente")) return;
    // Botón en la barra superior (junto a «Asesores»)
    const ref = document.getElementById("btnAsesoresAdmin");
    const b = document.createElement("button");
    b.id = "btnLineaPreferente";
    b.type = "button";
    b.textContent = "⭐ Línea Preferente";
    b.onclick = abrir;
    if (ref && ref.parentNode) ref.parentNode.insertBefore(b, ref.nextSibling);
    // Enlace en el menú lateral (si la consola usa la navegación nueva)
    const nav = document.querySelector(".sofi-nav .nav-links");
    if (nav) {
      const a = document.createElement("a");
      a.href = "#";
      a.innerHTML = '<span aria-hidden="true" style="width:18px;text-align:center">⭐</span><span>Línea Preferente</span>';
      a.addEventListener("click", (e) => { e.preventDefault(); abrir(); });
      const asesores = nav.querySelector('[data-click="btnAsesoresAdmin"]');
      if (asesores && asesores.nextSibling) nav.insertBefore(a, asesores.nextSibling); else nav.appendChild(a);
      b.style.display = "none";   // con el menú lateral basta el enlace
    }
  }

  // Espera a que el supervisor inicie sesión y pregunta si puede administrar la Línea Preferente (403 = no).
  let intentos = 0;
  async function revisarPermiso() {
    if (habilitado) return;
    if (!token()) { setTimeout(revisarPermiso, 3000); return; }
    try {
      await api(API);
      habilitado = true;
      agregarAccesos();
    } catch (err) {
      if ((err.status === 401 || !err.status) && intentos++ < 30) setTimeout(revisarPermiso, 5000);
      // 403 (no es de la campaña) o 503 (falta la migración): no se muestra nada
    }
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", () => setTimeout(revisarPermiso, 1500));
  else setTimeout(revisarPermiso, 1500);
})();
