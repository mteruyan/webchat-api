/* Seguimiento de formatos (asesor y supervisor): los últimos formatos enviados —por un asesor o por el propio cliente
 * desde «Trámites Administrativos» del widget— con su estado: Pendiente por firmar, Abierto, Firmado, Atendido,
 * No se pudo atender (el backoffice respondió con una carta y el motivo), Vencido o Anulado. Los firmados se pueden marcar como «Atendido».
 * Se descarga la primera vez que se abre (lo carga formatos_menu.js). Usa tokenGuardado, urlBaseGuardada, urlArchivo()
 * y escapeHtml() de las consolas. Expone window.abrirSeguimientoFormatos(). */
(function () {
  'use strict';

  var ESTADOS = {
    pendiente: ['Pendiente por firmar', '#4A5B70', '#EEF2F6'],
    abierto:   ['Abierto (sin firmar)', '#8A5A00', '#FFF4DE'],
    firmado:   ['Firmado', '#197A54', '#E3F5EC'],
    atendido:  ['Atendido', '#0A4C8C', '#E4EFFA'],
    no_atendido: ['No se pudo atender', '#C0392B', '#FDECEA'],
    vencido:   ['Vencido', '#8A97A6', '#F1F3F5'],
    anulado:   ['Anulado', '#8A97A6', '#F1F3F5']
  };
  var ORDEN = ['pendiente', 'abierto', 'firmado', 'atendido', 'no_atendido', 'vencido', 'anulado'];
  var FORMATOS = [['', 'Todos los formatos'], ['SINIESTRALIDAD', 'Siniestralidad'], ['AFILIACION', 'Afiliación'], ['CONST_DESAFILIACION', 'Const. desafiliación'], ['LATENCIA', 'Latencia'],
                  ['REEMBOLSO', 'Reembolso'], ['RENOVACION', 'Renovación'], ['DESAFILIACION', 'Desafiliación']];
  var CAMPO = 'padding:8px 10px;border:1px solid #C9D6E4;border-radius:8px;font-size:13px;font-family:inherit;background:#fff;box-sizing:border-box';

  var caja = null, filtroEstado = '', temporizador = null, cargando = false, vista = 'lista';
  var esSupervisor = /supervisor/i.test(location.pathname);   // el resumen solo lo ve un supervisor (lo exige también el servidor)

  function esc(v) { return (typeof escapeHtml === 'function') ? escapeHtml(v) : String(v == null ? '' : v).replace(/[&<>"']/g, function (c) { return '&#' + c.charCodeAt(0) + ';'; }); }
  function $(id) { return document.getElementById(id); }

  function api(metodo, ruta, cuerpo) {
    var opciones = { method: metodo, headers: { Authorization: 'Bearer ' + tokenGuardado } };
    if (cuerpo !== undefined) { opciones.headers['Content-Type'] = 'application/json'; opciones.body = JSON.stringify(cuerpo); }
    return fetch(urlBaseGuardada + ruta, opciones).then(function (r) {
      if (r.status === 401) throw new Error('Tu sesión venció. Vuelve a ingresar.');
      if (!r.ok) throw new Error('No se pudo completar la operación (' + r.status + ').');
      return r.json();
    });
  }

  function chip(estado) {
    var e = ESTADOS[estado] || [estado, '#4A5B70', '#EEF2F6'];
    return '<span style="font-size:11px;font-weight:700;white-space:nowrap;color:' + e[1] + ';background:' + e[2] + ';border-radius:10px;padding:2px 9px">' + esc(e[0]) + '</span>';
  }

  function fechaClave(x) {
    if (x.estado === 'atendido') return 'Atendido ' + esc(x.atendido) + (x.atendido_por ? ' por ' + esc(x.atendido_por) : '');
    if (x.estado === 'no_atendido') return 'Respondido ' + esc(x.atendido) + (x.atendido_por ? ' por ' + esc(x.atendido_por) : '') +
      (x.no_atendido_motivo ? '<br><span style="color:#C0392B">Motivo: ' + esc(x.no_atendido_motivo) + '</span>' : '');
    if (x.estado === 'firmado') return 'Firmado ' + esc(x.firmado);
    if (x.estado === 'abierto') return 'Abierto ' + esc(x.abierto) + ' · vence ' + esc(x.vence);
    if (x.estado === 'pendiente') return 'Vence ' + esc(x.vence);
    return 'Venció ' + esc(x.vence);
  }

  function pintarConteo(conteo) {
    var total = ORDEN.reduce(function (a, k) { return a + (conteo[k] || 0); }, 0);
    var html = '<button type="button" data-estado="" style="' + estiloBoton('', total) + '">Todos · ' + total + '</button>';
    ORDEN.forEach(function (k) {
      html += '<button type="button" data-estado="' + k + '" style="' + estiloBoton(k, conteo[k] || 0) + '">' + esc(ESTADOS[k][0]) + ' · ' + (conteo[k] || 0) + '</button>';
    });
    $('fsConteo').innerHTML = html;
    Array.prototype.forEach.call($('fsConteo').querySelectorAll('button'), function (b) {
      b.onclick = function () { filtroEstado = b.dataset.estado; cargar(); };
    });
  }

  function estiloBoton(estado) {
    var activo = filtroEstado === estado;
    var e = ESTADOS[estado] || ['', '#1F2D3D', '#fff'];
    return 'cursor:pointer;border-radius:16px;font-size:12px;font-weight:700;padding:5px 12px;font-family:inherit;border:1.5px solid ' +
      (activo ? e[1] : '#DCE4EC') + ';color:' + e[1] + ';background:' + (activo ? e[2] : '#fff');
  }

  function pintarFilas(r) {
    var cont = $('fsLista');
    if (!r.resultados.length) {
      cont.innerHTML = '<div style="padding:22px 0;text-align:center;color:#6B7A8A">No hay formatos para estos filtros.</div>';
      return;
    }
    cont.innerHTML = r.resultados.map(function (x) {
      var datos = [x.n_documento ? 'Doc. ' + esc(x.n_documento) : '', x.celular ? 'Cel. ' + esc(x.celular) : '',
                   x.contrato ? 'Contrato ' + esc(x.contrato) : '', x.correo ? esc(x.correo) : ''].filter(Boolean).join(' · ');
      var origen = x.origen === 'cliente'
        ? '<span style="color:#0A4C8C;font-weight:600">🤳 Autoservicio (cliente)</span>'
        : 'Enviado por ' + esc(x.enviado_por || 'un asesor');
      if (x.origen === 'cliente' && ['pendiente', 'abierto', 'firmado'].indexOf(x.estado) > -1) origen += ' · ' + (x.backoffice ? 'Lo lleva ' + esc(x.backoffice) : '<span style="color:#B45309">Sin asignar a backoffice</span>');
      var falla = x.correo_ok === false ? ' <span style="color:#C0392B">⚠️ el correo falló</span>' : '';
      var acciones = '';
      if (x.ruta_pdf) acciones += '<a href="' + urlArchivo(x.ruta_pdf) + '" target="_blank" rel="noopener" style="color:#0A4C8C;font-weight:700;text-decoration:none;white-space:nowrap">📄 Ver PDF</a>';
      if (x.ruta_respuesta) acciones += '<a href="' + urlArchivo(x.ruta_respuesta) + '" target="_blank" rel="noopener" style="margin-top:4px;color:#C0392B;font-weight:700;text-decoration:none;white-space:nowrap">✉️ Ver carta</a>';
      if (x.estado === 'firmado') acciones += '<button type="button" data-atender="' + x.id + '" style="margin-top:6px;border:0;border-radius:8px;background:#197A54;color:#fff;font-weight:700;font-size:12px;padding:6px 10px;cursor:pointer">✔ Marcar atendido</button>';
      if (x.estado === 'atendido') acciones += '<button type="button" data-desatender="' + x.id + '" style="margin-top:6px;border:0;background:none;color:#6B7A8A;font-size:12px;cursor:pointer;text-decoration:underline">Quitar atendido</button>';
      return '<div style="display:flex;gap:10px;align-items:flex-start;justify-content:space-between;padding:10px 0;border-top:1px solid #EEF2F6">' +
        '<div style="min-width:0"><div style="font-weight:700;color:#1F2D3D">' + esc(x.formato_nombre) + ' ' + chip(x.estado) + '</div>' +
        '<div style="font-weight:600">' + esc(x.nombre || '— (aún sin nombre)') + '</div>' +
        '<div style="color:#4A5B70">' + datos + falla + '</div>' +
        '<div style="color:#6B7A8A">Enviado ' + esc(x.creado) + ' · ' + origen + '</div>' +
        '<div style="color:#6B7A8A">' + fechaClave(x) + '</div></div>' +
        '<div style="flex-shrink:0;display:flex;flex-direction:column;align-items:flex-end">' + acciones + '</div></div>';
    }).join('') + (r.hay_mas ? '<div style="padding:10px 0;color:#6B7A8A;text-align:center">Se muestran los 200 más recientes: afina los filtros para ver otros.</div>' : '');
    Array.prototype.forEach.call(cont.querySelectorAll('[data-atender],[data-desatender]'), function (b) {
      b.onclick = function () {
        var id = Number(b.dataset.atender || b.dataset.desatender), marcar = !!b.dataset.atender;
        b.disabled = true;
        api('POST', '/formatos/atendido', { id: id, atendido: marcar }).then(function (res) {
          if (!res.ok) { $('fsAviso').style.color = '#C0392B'; $('fsAviso').textContent = '⚠️ ' + (res.motivo || 'No se pudo actualizar.'); b.disabled = false; return; }
          cargar();
        }).catch(function (err) { $('fsAviso').style.color = '#C0392B'; $('fsAviso').textContent = '⚠️ ' + err.message; b.disabled = false; });
      };
    });
  }

  function cargar() {
    if (cargando) return;
    cargando = true;
    var aviso = $('fsAviso');
    aviso.style.color = '#4A5B70'; aviso.textContent = 'Cargando…';
    var qs = 'estado=' + encodeURIComponent(filtroEstado) + '&formato=' + encodeURIComponent($('fsFormato').value) +
      '&origen=' + encodeURIComponent($('fsOrigen').value) + '&dias=' + encodeURIComponent($('fsDias').value) +
      '&q=' + encodeURIComponent($('fsTexto').value.trim());
    api('GET', '/formatos/seguimiento?' + qs).then(function (r) {
      cargando = false;
      if (!r.ok) { aviso.style.color = '#C0392B'; aviso.textContent = '⚠️ ' + (r.motivo || 'No se pudo cargar.'); return; }
      aviso.textContent = '';
      pintarConteo(r.conteo);
      pintarFilas(r);
    }).catch(function (err) { cargando = false; aviso.style.color = '#C0392B'; aviso.textContent = '⚠️ ' + err.message; });
  }

  function estiloTab(activa) {
    return 'cursor:pointer;border-radius:8px;font-size:13px;font-weight:700;padding:7px 14px;font-family:inherit;border:1.5px solid ' +
      (activa ? '#0A4C8C' : '#DCE4EC') + ';background:' + (activa ? '#0A4C8C' : '#fff') + ';color:' + (activa ? '#fff' : '#1F2D3D');
  }

  function cambiarVista(v) {
    vista = v;
    $('fsVistaLista').style.display = v === 'lista' ? '' : 'none';
    $('fsVistaResumen').style.display = v === 'resumen' ? '' : 'none';
    $('fsTabLista').style.cssText = estiloTab(v === 'lista');
    $('fsTabResumen').style.cssText = estiloTab(v === 'resumen');
    if (v === 'resumen') cargarResumen(); else cargar();
  }

  // ------------------------------------------------------------------ Resumen para el supervisor
  var resDias = '7', resOrigen = 'cliente';

  function dur(min) {
    if (min == null) return '—';
    if (min < 60) return min + ' min';
    var h = Math.floor(min / 60), m = min % 60;
    if (h < 24) return h + ' h ' + m + ' min';
    return Math.floor(h / 24) + ' d ' + (h % 24) + ' h';
  }

  function tarjeta(titulo, valor, nota, color, fondo) {
    return '<div style="flex:1;min-width:140px;border-radius:12px;padding:12px 14px;background:' + fondo + ';border:1px solid #E1E8EF">' +
      '<div style="font-size:11.5px;font-weight:700;color:#4A5B70;text-transform:uppercase;letter-spacing:.03em">' + titulo + '</div>' +
      '<div style="font-size:30px;font-weight:800;color:' + color + ';line-height:1.15">' + valor + '</div>' +
      (nota ? '<div style="font-size:11.5px;color:#6B7A8A">' + nota + '</div>' : '') + '</div>';
  }

  function tabla(cabeza, filas) {
    var th = 'text-align:left;padding:6px 8px;font-size:11.5px;color:#4A5B70;border-bottom:1.5px solid #DCE4EC';
    var td = 'padding:7px 8px;border-bottom:1px solid #EEF2F6';
    return '<table style="width:100%;border-collapse:collapse;font-size:12.5px"><thead><tr>' +
      cabeza.map(function (c, i) { return '<th style="' + th + (i ? ';text-align:right' : '') + '">' + c + '</th>'; }).join('') + '</tr></thead><tbody>' +
      (filas.length ? filas.map(function (f) { return '<tr>' + f.map(function (c, i) { return '<td style="' + td + (i ? ';text-align:right' : ';font-weight:600') + '">' + c + '</td>'; }).join('') + '</tr>'; }).join('')
        : '<tr><td colspan="' + cabeza.length + '" style="' + td + ';color:#6B7A8A">Sin datos para este periodo.</td></tr>') + '</tbody></table>';
  }

  function barras(dias) {
    var max = Math.max.apply(null, [1].concat(dias.map(function (d) { return Math.max(d.solicitados, d.firmados, d.atendidos); })));
    var col = function (n, c) { return '<div title="' + n + '" style="width:8px;height:' + Math.max(2, Math.round(n / max * 70)) + 'px;background:' + c + ';border-radius:2px 2px 0 0"></div>'; };
    return '<div style="display:flex;align-items:flex-end;gap:' + (dias.length > 14 ? 3 : 8) + 'px;height:84px;overflow-x:auto;padding-bottom:2px">' + dias.map(function (d) {
      return '<div style="display:flex;flex-direction:column;align-items:center;gap:2px" title="' + esc(d.dia) + ': ' + d.solicitados + ' solicitados, ' + d.firmados + ' firmados, ' + d.atendidos + ' atendidos">' +
        '<div style="display:flex;align-items:flex-end;gap:1px;height:72px">' + col(d.solicitados, '#9DB4CC') + col(d.firmados, '#197A54') + col(d.atendidos, '#0A4C8C') + '</div>' +
        '<div style="font-size:9.5px;color:#6B7A8A">' + esc(d.dia.slice(8)) + '</div></div>';
    }).join('') + '</div>' +
      '<div style="font-size:11.5px;color:#4A5B70;margin-top:4px"><span style="color:#9DB4CC">■</span> Solicitados &nbsp;<span style="color:#197A54">■</span> Firmados &nbsp;<span style="color:#0A4C8C">■</span> Atendidos</div>';
  }

  function pintarResumen(r) {
    var t = r.totales;
    var h = '<div style="display:flex;flex-wrap:wrap;gap:8px;margin-bottom:12px">' +
      tarjeta('Por atender', t.por_atender, 'Ya firmó el cliente', '#B45309', '#FFF7E8') +
      tarjeta('Esperando firma', t.esperando_firma, 'Recibieron el correo, aún no firman', '#4A5B70', '#F4F7FA') +
      tarjeta('Atendidos', t.atendidos, 'En los últimos ' + r.dias + ' días', '#197A54', '#E8F6EF') +
      tarjeta('No se pudo atender', t.no_atendidos || 0, 'Respondidos con carta y motivo', '#C0392B', '#FDECEA') +
      tarjeta('Sin asignar', t.sin_asignar, t.sin_asignar ? 'Sin asesor de backoffice disponible (conectado y sin pausa)' : 'Todo asignado', t.sin_asignar ? '#C0392B' : '#197A54', t.sin_asignar ? '#FDECEA' : '#F4F7FA') + '</div>' +
      '<div style="display:flex;flex-wrap:wrap;gap:8px;margin-bottom:14px;font-size:12.5px;color:#1F2D3D">' +
        '<div style="flex:1;min-width:200px;background:#F4F7FA;border-radius:10px;padding:9px 12px">⏱️ <b>Firmado esperando más tiempo:</b> ' + dur(r.espera_max_min) + '</div>' +
        '<div style="flex:1;min-width:200px;background:#F4F7FA;border-radius:10px;padding:9px 12px">⌛ <b>Espera media de los por atender:</b> ' + dur(r.espera_media_min) + '</div>' +
        '<div style="flex:1;min-width:200px;background:#F4F7FA;border-radius:10px;padding:9px 12px">✔ <b>Tiempo medio de atención</b> (firma → respuesta): ' + dur(r.tiempo_atencion_medio_min) + '</div></div>' +
      '<div style="font-size:12.5px;color:#4A5B70;margin-bottom:12px">En los últimos ' + r.dias + ' días: <b>' + t.solicitados + '</b> solicitados · <b>' + t.firmados + '</b> firmados · <b>' + t.atendidos + '</b> atendidos · <b>' + (t.no_atendidos || 0) + '</b> no se pudieron atender · ' + t.vencidos + ' vencidos sin firma · ' + t.anulados + ' anulados.</div>' +
      '<div style="font-weight:700;margin:12px 0 4px">Por formato</div>' +
      tabla(['Formato', 'Esperando firma', 'Por atender', 'Atendidos', 'No atendidos'], r.por_formato.map(function (f) { return [esc(f.formato_nombre), f.esperando_firma, f.por_atender, f.atendidos, f.no_atendidos || 0]; })) +
      '<div style="font-weight:700;margin:14px 0 4px">Por asesor de backoffice</div>' +
      tabla(['Asesor', 'Esperando firma', 'Por atender', 'Atendidos', 'No atendidos', 'Tiempo medio'], r.por_asesor.map(function (a) { return [esc(a.asesor), a.esperando_firma, a.por_atender, a.atendidos, a.no_atendidos || 0, dur(a.tiempo_medio_min)]; })) +
      '<div style="font-weight:700;margin:14px 0 6px">Por día</div>' + barras(r.por_dia) +
      '<div style="font-weight:700;margin:14px 0 4px">Los que más llevan esperando atención</div>' +
      tabla(['Cliente', 'Formato', 'Asignado a', 'Esperando'], r.mas_antiguos.map(function (m) { return [esc(m.nombre || '—'), esc(m.formato_nombre), esc(m.asesor || 'Sin asignar'), dur(m.espera_min)]; }));
    $('fsResContenido').innerHTML = h;
  }

  function cargarResumen() {
    var cont = $('fsVistaResumen');
    if (!$('fsResContenido')) {
      cont.innerHTML = '<div style="font-size:12.5px;color:#4A5B70;margin-bottom:10px">Trámites que los clientes piden solos desde el widget (<b>Trámites Administrativos</b>) y cómo van en el backoffice. Lo pendiente cuenta todo lo abierto, sin importar la fecha.</div>' +
        '<div style="display:flex;flex-wrap:wrap;gap:8px;margin-bottom:10px">' +
          '<select id="fsResDias" style="' + CAMPO + '"><option value="1">Hoy</option><option value="7" selected>Últimos 7 días</option><option value="30">Últimos 30 días</option><option value="90">Últimos 90 días</option></select>' +
          '<select id="fsResOrigen" style="' + CAMPO + '"><option value="cliente" selected>Solo autoservicio (backoffice)</option><option value="todos">Todos los formatos enviados</option></select>' +
          '<button type="button" id="fsResActualizar" style="border:0;border-radius:8px;background:#0A4C8C;color:#fff;font-weight:700;padding:8px 16px;font-size:13px;cursor:pointer">Actualizar</button></div>' +
        '<div id="fsResAviso" style="font-size:12.5px;min-height:18px;margin:4px 0"></div><div id="fsResContenido"></div>';
      $('fsResDias').onchange = $('fsResOrigen').onchange = $('fsResActualizar').onclick = cargarResumen;
    }
    var aviso = $('fsResAviso');
    aviso.style.color = '#4A5B70'; aviso.textContent = 'Cargando…';
    api('GET', '/formatos/resumen?dias=' + encodeURIComponent($('fsResDias').value) + '&origen=' + encodeURIComponent($('fsResOrigen').value)).then(function (r) {
      if (!r.ok) { aviso.style.color = '#C0392B'; aviso.textContent = '⚠️ ' + (r.motivo || 'No se pudo cargar el resumen.'); return; }
      aviso.textContent = '';
      pintarResumen(r);
    }).catch(function (err) { aviso.style.color = '#C0392B'; aviso.textContent = '⚠️ ' + err.message; });
  }

  function crear() {
    caja = document.createElement('div');
    caja.id = 'modalSeguimientoFormatos';
    caja.style.cssText = 'position:fixed;inset:0;background:rgba(10,30,50,.45);z-index:9000;display:none;align-items:center;justify-content:center;padding:16px;';
    caja.innerHTML = '<div style="background:#fff;border-radius:14px;max-width:860px;width:100%;max-height:92vh;overflow-y:auto;padding:18px 18px 16px;position:relative;box-shadow:0 20px 50px rgba(10,30,50,.3)">' +
      '<button type="button" data-cerrar aria-label="Cerrar" style="position:absolute;top:8px;right:10px;border:0;background:none;font-size:20px;cursor:pointer;color:#4A5B70">×</button>' +
      '<div style="font-weight:700;font-size:16px;margin-bottom:6px">📊 Seguimiento de formatos</div>' +
      (esSupervisor ? '<div style="display:flex;gap:6px;margin-bottom:10px">' +
        '<button type="button" id="fsTabLista" style="' + estiloTab(true) + '">Lista</button>' +
        '<button type="button" id="fsTabResumen" style="' + estiloTab(false) + '">📈 Resumen para el supervisor</button></div>' : '') +
      '<div id="fsVistaLista">' +
      '<div style="font-size:12.5px;color:#4A5B70;margin-bottom:10px">Los últimos formatos enviados —por asesores y por los propios clientes desde «Trámites Administrativos»— y en qué estado están. Cuando atiendas uno firmado, márcalo como <b>Atendido</b>.</div>' +
      '<div id="fsConteo" style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:10px"></div>' +
      '<div style="display:flex;flex-wrap:wrap;gap:8px;margin-bottom:6px">' +
        '<select id="fsFormato" style="' + CAMPO + '">' + FORMATOS.map(function (f) { return '<option value="' + f[0] + '">' + f[1] + '</option>'; }).join('') + '</select>' +
        '<select id="fsOrigen" style="' + CAMPO + '"><option value="">Cualquier origen</option><option value="cliente">Autoservicio (cliente)</option><option value="asesor">Enviados por asesor</option></select>' +
        '<select id="fsDias" style="' + CAMPO + '"><option value="7">Últimos 7 días</option><option value="30" selected>Últimos 30 días</option><option value="90">Últimos 90 días</option><option value="365">Último año</option></select>' +
        '<input id="fsTexto" autocomplete="off" placeholder="Nombre, correo, DNI, celular o contrato" style="' + CAMPO + ';flex:1;min-width:180px">' +
        '<button type="button" id="fsBuscar" style="border:0;border-radius:8px;background:#0A4C8C;color:#fff;font-weight:700;padding:0 16px;font-size:13px;cursor:pointer">Buscar</button>' +
      '</div>' +
      '<div id="fsAviso" style="font-size:12.5px;min-height:18px;margin:4px 0"></div>' +
      '<div id="fsLista" style="font-size:12.5px"></div></div>' +
      '<div id="fsVistaResumen" style="display:none"></div></div>';
    document.body.appendChild(caja);
    var cerrar = function () { caja.style.display = 'none'; clearInterval(temporizador); temporizador = null; };
    caja.addEventListener('click', function (e) { if (e.target === caja) cerrar(); });
    caja.querySelector('[data-cerrar]').onclick = cerrar;
    document.addEventListener('keydown', function (e) { if (e.key === 'Escape' && caja.style.display !== 'none') cerrar(); });
    ['fsFormato', 'fsOrigen', 'fsDias'].forEach(function (i) { $(i).onchange = cargar; });
    $('fsBuscar').onclick = cargar;
    if (esSupervisor) {
      $('fsTabLista').onclick = function () { cambiarVista('lista'); };
      $('fsTabResumen').onclick = function () { cambiarVista('resumen'); };
    }
    $('fsTexto').addEventListener('keydown', function (e) { if (e.key === 'Enter') cargar(); });
  }

  window.abrirSeguimientoFormatos = function () {
    if (!caja) crear();
    caja.style.display = 'flex';
    if (esSupervisor) cambiarVista(vista); else cargar();
    clearInterval(temporizador);
    temporizador = setInterval(function () { if (caja.style.display !== 'none') { if (vista === 'resumen') cargarResumen(); else cargar(); } }, 60000);
  };
})();
