/* Módulo «Documentación de reembolsos» de las consolas de asesor y supervisor (también lo usan los médicos auditores).
 * Muestra TODO lo que el cliente subió (hoja del médico, recetas, facturas, placas, DNI...), el resumen de gastos con
 * el detalle de ítems, las observaciones de la lectura automática y el flujo de Auditoría Médica.
 * Lo carga formatos_menu.js la primera vez que se abre. Usa lo que definen las consolas: tokenGuardado,
 * urlBaseGuardada y tokenArchivo (token de 5 min para abrir archivos). Backend: reembolso_doc.py. */
(function () {
  'use strict';
  if (window.abrirReembolsosDoc) return;

  var COLOR = { pendiente: ['#8A5A00', '#FFF4DE'], en_revision: ['#0A4C8C', '#E6F0FA'], observado: ['#9A4A00', '#FFE9D6'],
                conforme: ['#197A54', '#E3F5EC'], no_conforme: ['#B0312B', '#FDE8E6'], '': ['#4A5B70', '#EEF2F6'] };
  var ESTADOS = { pendiente: 'Pendiente de auditoría', en_revision: 'En revisión', observado: 'Observado',
                  conforme: 'Conforme', no_conforme: 'No conforme', sin_auditoria: 'Sin auditoría' };
  var CAMPO = 'padding:8px 10px;border:1px solid #C9D6E4;border-radius:8px;font-size:13.5px;font-family:inherit;background:#fff;box-sizing:border-box';
  var BTN = 'border:0;border-radius:8px;background:#0A4C8C;color:#fff;font-weight:700;padding:9px 14px;font-size:13.5px;cursor:pointer';
  var BTN2 = 'border:1px solid #C9D6E4;border-radius:8px;background:#fff;color:#0A4C8C;font-weight:700;padding:8px 12px;font-size:13px;cursor:pointer';

  var S = { lista: [], sel: null, q: '', detalle: null, esAuditor: false, esSupervisor: false, qDetalle: '' };
  var raiz = null;

  function $(id) { return document.getElementById(id); }
  function esc(v) { return (typeof escapeHtml === 'function') ? escapeHtml(v) : String(v == null ? '' : v).replace(/[&<>"']/g, function (c) { return '&#' + c.charCodeAt(0) + ';'; }); }

  function api(metodo, ruta, cuerpo) {
    var op = { method: metodo, headers: { Authorization: 'Bearer ' + tokenGuardado } };
    if (cuerpo !== undefined) { op.headers['Content-Type'] = 'application/json'; op.body = JSON.stringify(cuerpo); }
    return fetch(urlBaseGuardada + ruta, op).then(function (r) {
      if (r.status === 401) throw new Error('Tu sesión venció. Vuelve a ingresar.');
      return r.json().catch(function () { return {}; }).then(function (j) {
        if (!r.ok) throw new Error(j.motivo || j.detail || ('No se pudo completar la operación (' + r.status + ').'));
        return j;
      });
    });
  }

  function urlArch(sid, archivo) {
    var t = (typeof tokenArchivo !== 'undefined' && tokenArchivo) ? tokenArchivo : tokenGuardado;
    return urlBaseGuardada + '/reembolsos/' + sid + '/archivo?archivo=' + encodeURIComponent(archivo) +
      '&token=' + encodeURIComponent(t) + (S.qDetalle ? '&q=' + encodeURIComponent(S.qDetalle) : '');
  }

  function chip(estado, texto) {
    var c = COLOR[estado] || COLOR[''];
    return '<span style="font-size:11px;font-weight:700;color:' + c[0] + ';background:' + c[1] + ';border-radius:10px;padding:2px 8px;white-space:nowrap">' + esc(texto) + '</span>';
  }

  // ------------------------------------------------------------------ armado de la pantalla
  function crear() {
    raiz = document.createElement('div');
    raiz.id = 'moduloReembolsosDoc';
    raiz.style.cssText = 'position:fixed;inset:0;z-index:9100;background:#F4F7FB;display:none;flex-direction:column;font-family:inherit;color:#1F2D3D';
    raiz.innerHTML =
      '<style>#moduloReembolsosDoc .rd-fila{padding:10px 12px;border-bottom:1px solid #EEF2F6;cursor:pointer;background:#fff}' +
      '#moduloReembolsosDoc .rd-fila:hover{background:#F4F9FF}#moduloReembolsosDoc .rd-fila.sel{background:#E6F0FA}' +
      '#moduloReembolsosDoc .rd-caja{background:#fff;border:1px solid #DCE5EF;border-radius:12px;padding:12px 14px;margin-bottom:12px}' +
      '#moduloReembolsosDoc h3{font-size:14px;margin:0 0 8px}#moduloReembolsosDoc .rd-mini{font-size:12px;color:#4A5B70}' +
      '#moduloReembolsosDoc .rd-arch{display:inline-block;width:132px;margin:0 8px 8px 0;vertical-align:top;border:1px solid #DCE5EF;border-radius:10px;overflow:hidden;background:#fff;cursor:pointer}' +
      '#moduloReembolsosDoc .rd-arch .rd-vista{height:100px;background:#EEF2F7;display:flex;align-items:center;justify-content:center;font-size:26px;overflow:hidden}' +
      '#moduloReembolsosDoc .rd-arch img{width:100%;height:100%;object-fit:cover}' +
      '#moduloReembolsosDoc .rd-arch .rd-nom{padding:4px 6px;font-size:11px;word-break:break-all}' +
      '#moduloReembolsosDoc table{border-collapse:collapse;width:100%;font-size:12.5px}#moduloReembolsosDoc td,#moduloReembolsosDoc th{padding:4px 6px;border-bottom:1px solid #EEF2F6;text-align:left;vertical-align:top}' +
      '#moduloReembolsosDoc .rd-der{text-align:right!important;white-space:nowrap}' +
      '@media (max-width:820px){#rdCuerpo{flex-direction:column!important}#rdLista{width:100%!important;max-height:38vh}}</style>' +
      '<div style="display:flex;align-items:center;gap:10px;padding:10px 14px;background:#0A2A4A;color:#fff">' +
        '<div style="font-weight:800;font-size:15px;flex:1">📎 Documentación de reembolsos</div>' +
        '<button type="button" id="rdAuditores" style="' + BTN2 + ';display:none">🩺 Médicos auditores</button>' +
        '<button type="button" id="rdCerrar" style="' + BTN2 + '">Cerrar ✕</button></div>' +
      '<div id="rdCuerpo" style="flex:1;display:flex;min-height:0">' +
        '<div id="rdLista" style="width:380px;max-width:100%;display:flex;flex-direction:column;border-right:1px solid #DCE5EF;background:#fff;min-height:0">' +
          '<div style="padding:10px;border-bottom:1px solid #DCE5EF">' +
            '<div style="display:flex;gap:6px"><input id="rdQ" autocomplete="off" placeholder="Nombre, DNI, correo o celular" style="' + CAMPO + ';flex:1;min-width:0">' +
            '<button type="button" id="rdBuscar" style="' + BTN + '">Buscar</button></div>' +
            '<div style="display:flex;gap:6px;margin-top:6px"><select id="rdEstado" style="' + CAMPO + ';flex:1;min-width:0"></select>' +
            '<input id="rdDesde" type="date" title="Firmados desde" style="' + CAMPO + ';width:128px"><input id="rdHasta" type="date" title="Firmados hasta" style="' + CAMPO + ';width:128px"></div>' +
            '<div id="rdAviso" class="rd-mini" style="margin-top:6px;min-height:16px"></div></div>' +
          '<div id="rdFilas" style="flex:1;overflow-y:auto"></div></div>' +
        '<div id="rdDetalle" style="flex:1;overflow-y:auto;padding:14px;min-width:0"><div class="rd-mini" style="padding:20px;text-align:center">Elige un reembolso de la lista para ver su documentación.</div></div>' +
      '</div>';
    document.body.appendChild(raiz);
    $('rdCerrar').onclick = function () { raiz.style.display = 'none'; };
    document.addEventListener('keydown', function (e) { if (e.key === 'Escape' && raiz.style.display !== 'none' && !$('rdVisor')) raiz.style.display = 'none'; });
    $('rdBuscar').onclick = cargarLista;
    $('rdQ').addEventListener('keydown', function (e) { if (e.key === 'Enter') cargarLista(); });
    ['rdEstado', 'rdDesde', 'rdHasta'].forEach(function (i) { $(i).onchange = cargarLista; });
    $('rdAuditores').onclick = abrirAuditores;
    var op = [['', 'Todos los estados'], ['sin_auditoria', 'Sin auditoría médica']];
    Object.keys(ESTADOS).forEach(function (k) { if (k !== 'sin_auditoria') op.push([k, ESTADOS[k]]); });
    $('rdEstado').innerHTML = op.map(function (o) { return '<option value="' + o[0] + '">' + esc(o[1]) + '</option>'; }).join('');
  }

  // ------------------------------------------------------------------ lista
  function cargarLista() {
    var aviso = $('rdAviso');
    aviso.style.color = '#4A5B70'; aviso.textContent = 'Cargando…';
    S.q = $('rdQ').value.trim();
    var qs = 'estado=' + encodeURIComponent($('rdEstado').value) + '&q=' + encodeURIComponent(S.q) +
             '&desde=' + encodeURIComponent($('rdDesde').value) + '&hasta=' + encodeURIComponent($('rdHasta').value);
    return api('GET', '/reembolsos/lista?' + qs).then(function (r) {
      S.lista = r.resultados || []; S.esAuditor = !!r.es_auditor; S.esSupervisor = !!r.es_supervisor;
      $('rdAuditores').style.display = S.esSupervisor ? '' : 'none';
      aviso.textContent = S.lista.length ? (S.lista.length + ' reembolso(s)' + (r.tope ? ' (se muestran los 100 más recientes)' : '') + '.')
        : 'No hay reembolsos con ese filtro.' + (S.esAuditor ? '' : ' Para ver los de otro cliente, busca por su DNI, correo o celular exactos.');
      pintarLista();
    }).catch(function (err) { aviso.style.color = '#C0392B'; aviso.textContent = err.message; $('rdFilas').innerHTML = ''; });
  }

  function pintarLista() {
    $('rdFilas').innerHTML = S.lista.map(function (x) {
      return '<div class="rd-fila' + (x.id === S.sel ? ' sel' : '') + '" data-id="' + x.id + '">' +
        '<div style="display:flex;justify-content:space-between;align-items:flex-start;gap:6px"><b style="min-width:0">' + esc(x.nombre || '—') + '</b>' + chip(x.auditoria, x.auditoria_texto) + '</div>' +
        '<div class="rd-mini">' + esc(x.tipos.join(' + ')) + '</div>' +
        '<div class="rd-mini">' + (x.total ? '<b>' + esc(x.total) + '</b> · ' : '') + x.archivos + ' archivo(s) · firmado ' + esc(x.firmado) +
        (x.observaciones ? ' · <span style="color:#9A4A00">⚠ ' + x.observaciones + ' obs.</span>' : '') +
        (x.sugerida ? ' · <span style="color:#8A5A00">🩺 sugerido para auditoría</span>' : '') + '</div></div>';
    }).join('');
    Array.prototype.forEach.call($('rdFilas').querySelectorAll('.rd-fila'), function (f) {
      f.onclick = function () { abrirDetalle(Number(f.dataset.id)); };
    });
  }

  // ------------------------------------------------------------------ detalle
  function abrirDetalle(id) {
    S.sel = id; S.qDetalle = S.q; pintarLista();
    var d = $('rdDetalle'); d.innerHTML = '<div class="rd-mini" style="padding:20px">Cargando…</div>';
    api('GET', '/reembolsos/' + id + '?q=' + encodeURIComponent(S.qDetalle)).then(function (r) { S.detalle = r; pintarDetalle(r); })
      .catch(function (err) { d.innerHTML = '<div style="padding:20px;color:#C0392B">' + esc(err.message) + '</div>'; });
  }

  function filaDato(k, v) { return v ? '<div><span class="rd-mini">' + esc(k) + ':</span> ' + esc(v) + '</div>' : ''; }

  function bloqueAuditoria(r) {
    var v = r.revision, p = r.permisos, h = '<div class="rd-caja"><h3>🩺 Auditoría médica ' + chip(v.estado, v.texto) + '</h3>';
    if (r.sugerencia.length && !v.estado) h += '<div style="font-size:12.5px;color:#8A5A00;margin-bottom:6px">Se sugiere auditoría médica: ' + esc(r.sugerencia.join(' · ')) + '.</div>';
    if (v.estado) {
      h += '<div class="rd-mini">Enviado ' + esc(v.enviado) + (v.auditor ? ' · auditor: ' + esc(v.auditor) : '') + '</div>';
      if (v.motivo_envio) h += '<div style="font-size:13px;margin:4px 0"><b>Motivo del envío:</b> ' + esc(v.motivo_envio) + '</div>';
      if (v.dictamen) h += '<div style="font-size:13px;margin:4px 0;padding:8px;background:#F4F7FB;border-radius:8px"><b>Dictamen:</b> ' + esc(v.dictamen) + '</div>';
    } else if (!p.enviar) h += '<div class="rd-mini">Este reembolso no fue enviado a auditoría médica.</div>';
    if (p.enviar) {
      h += '<textarea id="rdMotivo" rows="2" maxlength="500" placeholder="¿Por qué debe auditarlo un médico? (obligatorio)" style="' + CAMPO + ';width:100%;margin-top:6px">' +
           esc(r.sugerencia.join('. ')) + '</textarea><button type="button" id="rdEnviarAud" style="' + BTN + ';margin-top:6px">' +
           (v.estado === 'observado' ? 'Volver a enviar a Auditoría Médica' : 'Enviar a Auditoría Médica') + '</button>';
    }
    if (p.tomar) h += '<button type="button" id="rdTomar" style="' + BTN + ';margin-top:6px">Tomar para revisión</button>';
    if (p.dictaminar) {
      h += '<div style="margin-top:8px;padding-top:8px;border-top:1px solid #EEF2F6"><b style="font-size:13px">Registrar dictamen</b>' +
        '<select id="rdResultado" style="' + CAMPO + ';display:block;margin:6px 0"><option value="conforme">Conforme</option>' +
        '<option value="observado">Observado (se necesita más información)</option><option value="no_conforme">No conforme</option></select>' +
        '<textarea id="rdDictamen" rows="3" maxlength="1000" placeholder="Fundamento médico (obligatorio si es observado o no conforme; lo verá el asesor)" style="' + CAMPO + ';width:100%"></textarea>' +
        '<button type="button" id="rdGuardarDict" style="' + BTN + ';margin-top:6px">Guardar dictamen</button>' +
        (p.liberar ? ' <button type="button" id="rdLiberar" style="' + BTN2 + ';margin-top:6px">Liberar (devolver a pendientes)</button>' : '') + '</div>';
    }
    if (r.historial.length) {
      h += '<details style="margin-top:8px"><summary style="cursor:pointer;font-size:12.5px;font-weight:600">Historial (' + r.historial.length + ')</summary>' +
        r.historial.map(function (x) {
          return '<div class="rd-mini" style="margin-top:4px">' + esc(x.en) + ' · <b>' + esc(x.quien || '—') + '</b> · ' + esc(x.accion) + (x.estado ? ' → ' + esc(x.estado) : '') +
            (x.comentario ? ' — ' + esc(x.comentario) : '') + '</div>';
        }).join('') + '</details>';
    }
    return h + '<div id="rdMsgAud" style="font-size:12.5px;min-height:16px;margin-top:6px"></div></div>';
  }

  function bloqueGastos(r) {
    var g = r.gastos, h = '<div class="rd-caja"><h3>🧾 Resumen de gastos</h3>';
    if (!g || !g.comprobantes || !g.comprobantes.length) return h + '<div class="rd-mini">No se pudo leer ningún comprobante: revisa las facturas directamente.</div></div>';
    var tot = Object.keys(g.totales || {}).map(function (m) { return (m === 'USD' ? 'US$ ' : m === 'PEN' ? 'S/ ' : '') + Number(g.totales[m]).toFixed(2); }).join(' + ');
    h += '<div style="font-size:16px;font-weight:800;margin-bottom:6px">Total sustentado: ' + esc(tot || '—') + '</div>';
    h += g.comprobantes.map(function (c) {
      var sim = c.moneda === 'USD' ? 'US$ ' : 'S/ ';
      var items = (c.items || []).map(function (i) {
        return '<tr><td>' + esc(i.descripcion) + '</td><td class="rd-der">' + (i.cantidad != null ? esc(i.cantidad) : '') + '</td><td class="rd-der">' +
          (i.importe != null ? sim + Number(i.importe).toFixed(2) : '') + '</td></tr>';
      }).join('');
      return '<details style="border-top:1px solid #EEF2F6;padding:6px 0"><summary style="cursor:pointer;font-size:13px"><b>' + esc(c.documento) + '</b> · ' + esc(c.tipo) + ' ' + esc((c.serie || '') + (c.numero ? '-' + c.numero : '')) +
        ' · <b>' + (c.total != null ? sim + Number(c.total).toFixed(2) : '—') + '</b>' + (c.cuadra === false ? ' <span style="color:#B0312B">⚠ no cuadra</span>' : '') + '</summary>' +
        (items ? '<table><tr><th>Ítem</th><th class="rd-der">Cant.</th><th class="rd-der">Importe</th></tr>' + items + '</table>' : '<div class="rd-mini">Sin detalle de ítems leído.</div>') + '</details>';
    }).join('');
    return h + '</div>';
  }

  function tarjetaArchivo(sid, a) {
    var vista = a.pdf ? '📄' : '<img loading="lazy" alt="" src="' + esc(urlArch(sid, a.id)) + '">';
    return '<div class="rd-arch" data-arch="' + esc(a.id) + '" data-pdf="' + (a.pdf ? 1 : 0) + '" title="Abrir"><div class="rd-vista">' + vista + '</div><div class="rd-nom">' + esc(a.nombre) + '</div></div>';
  }

  function bloqueDocumentos(r) {
    var sid = r.resumen.id, h = '<div class="rd-caja"><h3>📁 Documentos del cliente</h3>';
    var base = [];
    if (r.base.pdf) base.push(['pdf', 'Formato firmado (PDF con hoja de control)', true]);
    if (r.base.dni_anverso) base.push(['dni_anverso', 'Documento de identidad (anverso)', false]);
    if (r.base.dni_reverso) base.push(['dni_reverso', 'Documento de identidad (reverso)', false]);
    h += '<div style="margin-bottom:6px">' + base.map(function (b) { return tarjetaArchivo(sid, { id: b[0], nombre: b[1], pdf: b[2] }); }).join('') + '</div>';
    r.documentos.forEach(function (d) {
      var falta = !d.archivos.length;
      h += '<div style="border-top:1px solid #EEF2F6;padding-top:8px;margin-top:4px"><div style="font-weight:700;font-size:13px">' + esc(d.etiqueta) +
        ' <span class="rd-mini">' + (d.obligatorio ? '(obligatorio)' : '(opcional)') + '</span>' +
        (falta ? ' <span style="color:' + (d.obligatorio ? '#B0312B' : '#8A97A6') + '">— no presentado</span>' : '') + '</div>';
      d.archivos.forEach(function (a) {
        var est = { fallida: '⚠ No se pudo leer automáticamente', ilegible: '⚠ Poco legible', no_es: '⚠ No parece un comprobante', pendiente: 'Lectura pendiente' }[a.lectura] || '';
        h += '<div style="display:flex;gap:8px;align-items:flex-start;margin:4px 0">' + tarjetaArchivo(sid, a) +
          '<div class="rd-mini" style="flex:1;min-width:0">' + (est ? '<div style="color:#9A4A00">' + esc(est) + '</div>' : '') +
          a.campos.map(function (c) { return '<div><b>' + esc(c[0]) + ':</b> ' + esc(c[1]) + '</div>'; }).join('') + '</div></div>';
      });
      h += '</div>';
    });
    return h + '</div>';
  }

  function pintarDetalle(r) {
    var s = r.resumen, t = r.titular, p = r.paciente, dc = r.declaracion;
    var h = '<div class="rd-caja"><div style="display:flex;justify-content:space-between;align-items:flex-start;gap:8px;flex-wrap:wrap"><div><div style="font-size:16px;font-weight:800">' + esc(s.nombre || '—') + '</div>' +
      '<div class="rd-mini">' + esc(s.n_documento) + (s.correo ? ' · ' + esc(s.correo) : '') + '</div>' +
      '<div class="rd-mini">Firmado ' + esc(s.firmado) + (s.enviado_por ? ' · enviado por ' + esc(s.enviado_por) : '') + '</div></div>' + chip(s.auditoria, s.auditoria_texto) + '</div>' +
      '<div style="margin-top:8px;font-size:13px"><b>' + esc(dc.tipos.join(' + ')) + '</b>' + (dc.fecha_atencion ? ' · atención del ' + esc(dc.fecha_atencion) : '') + '</div>' +
      (dc.hospitalizacion ? '<div class="rd-mini">Hospitalización ' + (dc.hospitalizacion.cirugia ? 'con' : 'sin') + ' intervención quirúrgica</div>' : '') +
      (dc.odontologico.length ? '<div class="rd-mini">Tratamientos: ' + esc(dc.odontologico.join(', ')) + '</div>' : '') +
      '<div style="margin-top:8px;font-size:13px">' + filaDato('Titular', t.nombre + (t.documento ? ' (' + t.documento + ')' : '')) +
      filaDato('Paciente', r.paciente_es_titular ? 'el mismo titular' : (p.nombre + (p.parentesco ? ' · ' + p.parentesco.toLowerCase() : '') + (p.edad ? ' · ' + p.edad + ' años' : ''))) +
      filaDato('Forma de pago', r.pago.texto) + '</div></div>';
    h += bloqueAuditoria(r);
    if (r.observaciones.length) h += '<div class="rd-caja" style="border-color:#F2D9A8;background:#FFFBF2"><h3>⚠ Observaciones de la lectura automática</h3>' +
      '<div class="rd-mini" style="margin-bottom:4px">No bloquean el reembolso: son puntos para revisar.</div>' +
      r.observaciones.map(function (o) { return '<div style="font-size:12.5px;margin:3px 0">• ' + esc(o) + '</div>'; }).join('') + '</div>';
    h += bloqueGastos(r) + bloqueDocumentos(r);
    $('rdDetalle').innerHTML = h;
    enlazarDetalle(r);
  }

  function enlazarDetalle(r) {
    var sid = r.resumen.id;
    Array.prototype.forEach.call($('rdDetalle').querySelectorAll('.rd-arch'), function (el) {
      el.onclick = function () {
        if (el.dataset.pdf === '1') { window.open(urlArch(sid, el.dataset.arch), '_blank', 'noopener'); return; }
        abrirVisor(sid, el.dataset.arch);
      };
    });
    var msg = function (t, ok) { var m = $('rdMsgAud'); if (m) { m.style.color = ok ? '#197A54' : '#C0392B'; m.textContent = t; } };
    var enviar = function (cuerpo) {
      cuerpo.q = S.qDetalle;
      return api('POST', '/reembolsos/' + sid + '/auditoria', cuerpo).then(function () { cargarLista(); abrirDetalle(sid); })
        .catch(function (err) { msg(err.message, false); });
    };
    if ($('rdEnviarAud')) $('rdEnviarAud').onclick = function () { enviar({ accion: 'enviar', comentario: $('rdMotivo').value }); };
    if ($('rdTomar')) $('rdTomar').onclick = function () { enviar({ accion: 'tomar' }); };
    if ($('rdLiberar')) $('rdLiberar').onclick = function () { enviar({ accion: 'liberar' }); };
    if ($('rdGuardarDict')) $('rdGuardarDict').onclick = function () {
      enviar({ accion: 'dictamen', estado: $('rdResultado').value, comentario: $('rdDictamen').value });
    };
  }

  // ------------------------------------------------------------------ visor de imágenes (anterior / siguiente)
  function abrirVisor(sid, archivo) {
    var ids = Array.prototype.map.call($('rdDetalle').querySelectorAll('.rd-arch[data-pdf="0"]'), function (e) { return e.dataset.arch; });
    var pos = Math.max(0, ids.indexOf(archivo));
    var v = document.createElement('div'); v.id = 'rdVisor';
    v.style.cssText = 'position:fixed;inset:0;z-index:9300;background:rgba(5,15,28,.92);display:flex;flex-direction:column';
    v.innerHTML = '<div style="display:flex;gap:8px;align-items:center;padding:8px 12px;color:#fff"><span id="rdVisorPos" style="flex:1;font-size:13px"></span>' +
      '<button type="button" id="rdPrev" style="' + BTN2 + '">‹</button><button type="button" id="rdNext" style="' + BTN2 + '">›</button>' +
      '<a id="rdNueva" target="_blank" rel="noopener" style="' + BTN2 + ';text-decoration:none">Abrir en pestaña</a>' +
      '<button type="button" id="rdVisorCerrar" style="' + BTN2 + '">✕</button></div>' +
      '<div style="flex:1;min-height:0;display:flex;align-items:center;justify-content:center;padding:8px;overflow:auto"><img id="rdImg" alt="" style="max-width:100%;max-height:100%;object-fit:contain;background:#fff"></div>';
    document.body.appendChild(v);
    var cerrar = function () { document.removeEventListener('keydown', tecla); v.remove(); };
    var mostrar = function () {
      var u = urlArch(sid, ids[pos]);
      $('rdImg').src = u; $('rdNueva').href = u;
      $('rdVisorPos').textContent = 'Imagen ' + (pos + 1) + ' de ' + ids.length;
    };
    var mover = function (d) { pos = (pos + d + ids.length) % ids.length; mostrar(); };
    var tecla = function (e) { if (e.key === 'Escape') cerrar(); else if (e.key === 'ArrowLeft') mover(-1); else if (e.key === 'ArrowRight') mover(1); };
    document.addEventListener('keydown', tecla);
    $('rdVisorCerrar').onclick = cerrar; $('rdPrev').onclick = function () { mover(-1); }; $('rdNext').onclick = function () { mover(1); };
    mostrar();
  }

  // ------------------------------------------------------------------ médicos auditores (solo supervisor)
  function abrirAuditores() {
    var m = document.createElement('div');
    m.style.cssText = 'position:fixed;inset:0;z-index:9300;background:rgba(10,30,50,.5);display:flex;align-items:center;justify-content:center;padding:16px';
    m.innerHTML = '<div style="background:#fff;border-radius:14px;max-width:520px;width:100%;max-height:90vh;overflow-y:auto;padding:16px;position:relative">' +
      '<button type="button" id="auCerrar" style="position:absolute;top:8px;right:10px;border:0;background:none;font-size:20px;cursor:pointer">×</button>' +
      '<div style="font-weight:700;font-size:15px">🩺 Médicos auditores</div>' +
      '<div class="rd-mini" style="margin:4px 0 10px">Marca las cuentas de los médicos que auditan reembolsos. Ven solo los reembolsos que se les envían a Auditoría Médica. ' +
      'Usa cuentas de asesor <b>sin campañas</b> para que no les lleguen conversaciones.</div><div id="auLista" class="rd-mini">Cargando…</div></div>';
    document.body.appendChild(m);
    $('auCerrar').onclick = function () { m.remove(); };
    api('GET', '/reembolsos/auditores').then(function (r) {
      $('auLista').innerHTML = r.cuentas.map(function (c) {
        return '<label style="display:flex;gap:8px;align-items:center;padding:6px 0;border-top:1px solid #EEF2F6;font-size:13px;color:#1F2D3D;cursor:pointer">' +
          '<input type="checkbox" data-id="' + c.id + '"' + (c.auditor ? ' checked' : '') + '><span style="flex:1"><b>' + esc(c.nombre) + '</b> <span class="rd-mini">' + esc(c.usuario) + '</span></span>' +
          (c.campanas ? '<span style="font-size:11px;color:#9A4A00">tiene ' + c.campanas + ' campaña(s)</span>' : '') + '</label>';
      }).join('') || 'No hay cuentas de asesor.';
      Array.prototype.forEach.call($('auLista').querySelectorAll('input'), function (i) {
        i.onchange = function () {
          api('POST', '/reembolsos/auditores', { asesor_id: Number(i.dataset.id), auditor: i.checked }).catch(function (err) { i.checked = !i.checked; alert(err.message); });
        };
      });
    }).catch(function (err) { $('auLista').textContent = err.message; });
  }

  window.abrirReembolsosDoc = function () {
    if (!raiz) crear();
    raiz.style.display = 'flex';
    S.sel = null; S.detalle = null;
    $('rdDetalle').innerHTML = '<div class="rd-mini" style="padding:20px;text-align:center">Elige un reembolso de la lista para ver su documentación.</div>';
    cargarLista().then(function () {
      // Los médicos auditores empiezan viendo lo pendiente.
      if (S.esAuditor && !S.esSupervisor && !$('rdEstado').dataset.listo) { $('rdEstado').dataset.listo = '1'; $('rdEstado').value = 'pendiente'; cargarLista(); }
    });
  };
})();
