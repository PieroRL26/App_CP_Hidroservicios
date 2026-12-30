/* app.js - Utilidades Clean UI, Escape HTML, CSRF, Sidebar Colapsable y Catálogos Dinámicos */
function escapeHtml(val) {
  return String(val ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function getCsrfToken() {
  const meta = document.querySelector('meta[name="csrf-token"]');
  if (meta && meta.content) return meta.content;
  const m = document.cookie.match(/(?:^|;\s*)acqua_csrf=([^;]+)/);
  return m ? decodeURIComponent(m[1]) : '';
}

// Adjunta X-CSRF-Token automáticamente a peticiones fetch mutantes del mismo origen
if (!window.__acquaFetchWrapped && typeof window.fetch === 'function') {
  const _nativeFetch = window.fetch.bind(window);
  window.__acquaFetchWrapped = true;
  window.fetch = function (input, init) {
    const opts = Object.assign({}, init || {});
    const method = (opts.method || (input && input.method) || 'GET').toUpperCase();
    if (['POST', 'PUT', 'PATCH', 'DELETE'].includes(method)) {
      const headers = new Headers(opts.headers || {});
      const tok = getCsrfToken();
      if (tok && !headers.has('X-CSRF-Token')) {
        headers.set('X-CSRF-Token', tok);
      }
      opts.headers = headers;
    }
    return _nativeFetch(input, opts);
  };
}

// Adjunta _csrf_token automáticamente a todos los formularios POST
document.addEventListener('submit', (e) => {
  const form = e.target;
  if (!(form instanceof HTMLFormElement)) return;
  if ((form.method || 'GET').toUpperCase() !== 'POST') return;
  const tok = getCsrfToken();
  if (!tok) return;
  let inp = form.querySelector('input[name="_csrf_token"]');
  if (!inp) {
    inp = document.createElement('input');
    inp.type = 'hidden';
    inp.name = '_csrf_token';
    form.appendChild(inp);
  }
  inp.value = tok;
}, true);

// Anti-doble-envío seguro en formularios POST (evita duplicados por doble tap en celular)
document.addEventListener('submit', (e) => {
  if (e.defaultPrevented) return;
  const form = e.target;
  if (!(form instanceof HTMLFormElement)) return;
  if ((form.method || 'GET').toUpperCase() !== 'POST') return;
  if (form.dataset.noLock === '1') return;
  const btns = form.querySelectorAll('button[type="submit"]:not([disabled])');
  setTimeout(() => {
    btns.forEach((b) => {
      b.dataset.origDisabled = '0';
      b.disabled = true;
      b.classList.add('opacity-70');
    });
  }, 0);
  setTimeout(() => {
    btns.forEach((b) => {
      if (b.dataset.origDisabled === '0') {
        b.disabled = false;
        b.classList.remove('opacity-70');
      }
    });
  }, 5000);
});

// Cerrar cualquier <dialog class="modal"> al hacer clic fuera del cuadro .modal-box
document.addEventListener('click', (e) => {
  const dlg = e.target;
  if (!(dlg instanceof HTMLDialogElement) || !dlg.open) return;
  const box = dlg.querySelector('.modal-box');
  if (!box) return;
  const r = box.getBoundingClientRect();
  const inside = e.clientX >= r.left && e.clientX <= r.right && e.clientY >= r.top && e.clientY <= r.bottom;
  if (!inside) {
    if (dlg.id === 'modal-catalogo-nuevo' && typeof cancelarCatalogoNuevo === 'function') {
      cancelarCatalogoNuevo();
    } else {
      dlg.close();
    }
  }
});

// Auto-ocultar mensajes flash de éxito + restaurar preferencias de tema/densidad
function toggleDarkMode() {
  const on = document.body.classList.toggle('erp-dark');
  try { localStorage.setItem('acqua_dark_mode', on ? '1' : '0'); } catch (_e) {}
  const btn = document.getElementById('btn-dark-toggle');
  if (btn) btn.textContent = on ? '☀️' : '🌙';
}
function toggleCompactMode() {
  const on = document.body.classList.toggle('erp-compact');
  try { localStorage.setItem('acqua_compact_mode', on ? '1' : '0'); } catch (_e) {}
}
function setErpSkin(skin) {
  const valid = ['sky', 'slate', 'emerald', 'shadcn'];
  const s = valid.includes(skin) ? skin : 'sky';
  document.body.dataset.erpSkin = s;
  try { localStorage.setItem('acqua_erp_skin', s); } catch (_e) {}
  document.querySelectorAll('.erp-skin-swatch').forEach((el) => {
    el.classList.toggle('is-active', el.dataset.skin === s);
  });
}
document.addEventListener('DOMContentLoaded', () => {
  try {
    const savedSkin = localStorage.getItem('acqua_erp_skin') || 'sky';
    setErpSkin(savedSkin);
    if (localStorage.getItem('acqua_dark_mode') === '1') {
      document.body.classList.add('erp-dark');
      const btn = document.getElementById('btn-dark-toggle');
      if (btn) btn.textContent = '☀️';
    }
    if (localStorage.getItem('acqua_compact_mode') === '1') {
      document.body.classList.add('erp-compact');
    }
  } catch (_e) {}
  document.querySelectorAll('.erp-flash-msg').forEach((el) => {
    setTimeout(() => {
      el.classList.add('is-hiding');
      setTimeout(() => el.remove(), 320);
    }, 5000);
  });
});

function fmtSoles(n) {
  return 'S/ ' + Number(n || 0).toLocaleString('es-PE', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

function closeSidebarMobile() {
  const sb = document.getElementById('sidebar');
  const bd = document.getElementById('sidebar-backdrop');
  if (sb) sb.classList.add('-translate-x-full');
  if (bd) bd.classList.add('hidden');
}

// Auto-cerrar menú lateral móvil al elegir un módulo
document.addEventListener('DOMContentLoaded', () => {
  const sb = document.getElementById('sidebar');
  if (!sb) return;
  sb.querySelectorAll('a[href]').forEach((a) => {
    a.addEventListener('click', () => {
      if (window.innerWidth < 1024) closeSidebarMobile();
    });
  });
});

function toggleSidebar() {
  const isDesktop = window.innerWidth >= 1024;
  if (isDesktop) {
    document.body.classList.toggle('sidebar-collapsed');
    localStorage.setItem('acqua_sidebar_collapsed', document.body.classList.contains('sidebar-collapsed') ? '1' : '0');
  } else {
    const sb = document.getElementById('sidebar');
    const bd = document.getElementById('sidebar-backdrop');
    if (sb) {
      const hidden = sb.classList.toggle('-translate-x-full');
      if (bd) bd.classList.toggle('hidden', hidden);
    }
  }
}

function toggleAlerts() {
  const pop = document.getElementById('alerts-popover');
  if (pop) pop.classList.toggle('hidden');
}

function openModal(id) {
  const el = document.getElementById(id);
  if (el && typeof el.showModal === 'function') el.showModal();
}

function closeModal(id) {
  const el = document.getElementById(id);
  if (el && typeof el.close === 'function') el.close();
}

function abrirInfoAyuda(titulo, mensaje, ctaUrl, ctaLabel) {
  const tEl = document.getElementById('info-ayuda-title');
  const bEl = document.getElementById('info-ayuda-body');
  const ctaEl = document.getElementById('info-ayuda-cta');
  if (tEl) tEl.textContent = String(titulo || 'Información');
  if (bEl) bEl.textContent = String(mensaje || '');
  if (ctaEl) {
    const safeUrl = String(ctaUrl || '').trim();
    if (safeUrl && (safeUrl.startsWith('/') || /^https?:\/\//i.test(safeUrl))) {
      ctaEl.href = safeUrl;
      ctaEl.textContent = String(ctaLabel || 'Ir →');
      ctaEl.classList.remove('hidden');
    } else {
      ctaEl.classList.add('hidden');
    }
  }
  openModal('modal-info-ayuda');
}

document.addEventListener('click', (e) => {
  const pop = document.getElementById('alerts-popover');
  const btn = document.getElementById('alerts-btn');
  if (pop && btn && !pop.contains(e.target) && !btn.contains(e.target)) {
    pop.classList.add('hidden');
  }
});

// Cierra popovers y modales abiertos con la tecla Escape
document.addEventListener('keydown', (e) => {
  if (e.key !== 'Escape') return;
  const pop = document.getElementById('alerts-popover');
  if (pop && !pop.classList.contains('hidden')) {
    pop.classList.add('hidden');
  }
  if (window.innerWidth < 1024) {
    closeSidebarMobile();
  }
  const catModal = document.getElementById('modal-catalogo-nuevo');
  if (catModal && catModal.hasAttribute('open')) {
    e.preventDefault();
    cancelarCatalogoNuevo();
  }
});

// Filtro rápido de filas de tabla (sin distinción de mayúsculas ni acentos)
function normalizarTextoFiltro(str) {
  return String(str || '').normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();
}

function filtrarTabla(inputId, tbodyId) {
  const first = document.getElementById(inputId);
  if (!first) return;
  const second = document.getElementById(tbodyId);
  let inp = null;
  let tbody = null;
  let term = '';
  if (second) {
    inp = first;
    tbody = second;
    term = normalizarTextoFiltro(inp.value.trim());
  } else {
    tbody = first.tagName === 'TABLE' ? (first.tBodies[0] || first) : first;
    term = normalizarTextoFiltro(String(tbodyId || '').trim());
  }
  let visibles = 0;
  tbody.querySelectorAll('tr').forEach((tr) => {
    const firstTd = tr.querySelector('td');
    if (firstTd && firstTd.hasAttribute('colspan')) return;
    const match = !term || normalizarTextoFiltro(tr.textContent).includes(term);
    tr.classList.toggle('hidden', !match);
    if (match) visibles += 1;
  });
  const countSel = inp && inp.dataset ? inp.dataset.countTarget : '';
  if (countSel) {
    const badge = document.querySelector(countSel);
    if (badge) badge.textContent = `${visibles} visible${visibles === 1 ? '' : 's'}`;
  }
}

// Restaurar estado del menú lateral y activar "➕ Agregar nuevo..." en selects con data-catalogo
let _catTargetSelect = null;
let _catPrevValue = '';

document.addEventListener('DOMContentLoaded', () => {
  if (window.innerWidth >= 1024 && localStorage.getItem('acqua_sidebar_collapsed') === '1') {
    document.body.classList.add('sidebar-collapsed');
  }

  // Persistir estado abierto/plegado de cada grupo del menú lateral
  let savedGroups = {};
  try {
    savedGroups = JSON.parse(localStorage.getItem('acqua_sidebar_groups') || '{}') || {};
  } catch (_e) {
    savedGroups = {};
  }
  document.querySelectorAll('details[data-sidebar-group]').forEach((det) => {
    const g = det.dataset.sidebarGroup;
    const hasActive = Boolean(det.querySelector('a.border-sky-400'));
    if (hasActive) {
      det.open = true;
    } else if (g && Object.prototype.hasOwnProperty.call(savedGroups, g)) {
      det.open = Boolean(savedGroups[g]);
    }
    det.addEventListener('toggle', () => {
      try {
        const curr = JSON.parse(localStorage.getItem('acqua_sidebar_groups') || '{}') || {};
        curr[g] = det.open;
        localStorage.setItem('acqua_sidebar_groups', JSON.stringify(curr));
      } catch (_e) {}
    });
  });

  const catModal = document.getElementById('modal-catalogo-nuevo');
  if (catModal) {
    catModal.addEventListener('cancel', (ev) => {
      ev.preventDefault();
      cancelarCatalogoNuevo();
    });
  }

  document.querySelectorAll('select[data-catalogo]').forEach((sel) => {
    if (!sel.querySelector('option[value="__NUEVO__"]')) {
      const opt = document.createElement('option');
      opt.value = '__NUEVO__';
      opt.textContent = '➕ Agregar nuevo...';
      sel.appendChild(opt);
    }
    sel.dataset.prevVal = sel.value;
    sel.addEventListener('focus', () => { sel.dataset.prevVal = sel.value; });
    sel.addEventListener('change', () => {
      if (sel.value === '__NUEVO__') {
        _catTargetSelect = sel;
        _catPrevValue = sel.dataset.prevVal || '';
        document.getElementById('cat-modal-tipo').textContent = sel.dataset.catalogoLabel || sel.dataset.catalogo;
        document.getElementById('cat-modal-valor').value = '';
        openModal('modal-catalogo-nuevo');
      } else {
        sel.dataset.prevVal = sel.value;
      }
    });
  });
});

function cancelarCatalogoNuevo() {
  if (_catTargetSelect) {
    _catTargetSelect.value = _catPrevValue;
  }
  closeModal('modal-catalogo-nuevo');
}

async function guardarCatalogoNuevo(ev) {
  ev.preventDefault();
  if (!_catTargetSelect) return;
  const tipo = _catTargetSelect.dataset.catalogo;
  const valor = document.getElementById('cat-modal-valor').value.trim();
  if (!valor) return;
  const res = await fetch('/api/catalogos', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ tipo, valor }),
  });
  const data = await res.json();
  if (res.ok) {
    document.querySelectorAll(`select[data-catalogo="${tipo}"]`).forEach((sel) => {
      if (!Array.from(sel.options).some((o) => o.value === data.valor)) {
        const opt = document.createElement('option');
        opt.value = data.valor;
        opt.textContent = data.valor;
        const nuevoOpt = sel.querySelector('option[value="__NUEVO__"]');
        sel.insertBefore(opt, nuevoOpt);
      }
    });
    _catTargetSelect.value = data.valor;
    _catTargetSelect.dataset.prevVal = data.valor;
    closeModal('modal-catalogo-nuevo');
  } else {
    alert(data.detail || 'No se pudo agregar.');
  }
}

// ===== Paleta de Comandos Rápida (Ctrl+K / Cmd+K) — XSS-safe =====
let _cmdActiveIdx = 0;
let _cmdFiltered = [];

function abrirCmdPalette() {
  const modal = document.getElementById('modal-cmd-palette');
  const input = document.getElementById('cmd-input');
  if (!modal || !input) return;
  input.value = '';
  renderCmdList('');
  if (!modal.hasAttribute('open')) modal.showModal();
  setTimeout(() => input.focus(), 20);
}

function renderCmdList(query) {
  const box = document.getElementById('cmd-list');
  if (!box) return;
  const items = Array.isArray(window.ERP_CMD_ITEMS) ? window.ERP_CMD_ITEMS : [];
  const q = normalizarTextoFiltro((query || '').trim());
  _cmdFiltered = q
    ? items.filter((it) => normalizarTextoFiltro(`${it.label} ${it.hint}`).includes(q))
    : items;
  _cmdActiveIdx = 0;
  box.innerHTML = '';
  if (!_cmdFiltered.length) {
    const empty = document.createElement('div');
    empty.className = 'text-center text-slate-400 py-4';
    empty.textContent = 'Sin coincidencias.';
    box.appendChild(empty);
    return;
  }
  _cmdFiltered.forEach((it, idx) => {
    const a = document.createElement('a');
    a.href = it.url;
    a.className = 'flex items-center justify-between gap-2 px-3 py-2 rounded-lg transition-colors ' +
      (idx === _cmdActiveIdx ? 'bg-sky-50 text-sky-900 font-semibold' : 'text-slate-700 hover:bg-slate-50');
    a.dataset.cmdIdx = String(idx);
    const left = document.createElement('span');
    left.className = 'flex items-center gap-2 min-w-0';
    const ico = document.createElement('span');
    ico.textContent = it.icon || '•';
    const lbl = document.createElement('span');
    lbl.className = 'truncate';
    lbl.textContent = it.label || '';
    left.appendChild(ico);
    left.appendChild(lbl);
    const hint = document.createElement('span');
    hint.className = 'text-[10px] text-slate-400 font-medium shrink-0';
    hint.textContent = it.hint || '';
    a.appendChild(left);
    a.appendChild(hint);
    box.appendChild(a);
  });
}

function updateCmdHighlight() {
  document.querySelectorAll('#cmd-list a[data-cmd-idx]').forEach((el) => {
    const active = Number(el.dataset.cmdIdx) === _cmdActiveIdx;
    el.classList.toggle('bg-sky-50', active);
    el.classList.toggle('text-sky-900', active);
    el.classList.toggle('font-semibold', active);
    if (active) el.scrollIntoView({ block: 'nearest' });
  });
}

document.addEventListener('keydown', (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
    e.preventDefault();
    abrirCmdPalette();
  }
});

document.addEventListener('DOMContentLoaded', () => {
  const inp = document.getElementById('cmd-input');
  if (!inp) return;
  inp.addEventListener('input', () => renderCmdList(inp.value));
  inp.addEventListener('keydown', (e) => {
    if (!_cmdFiltered.length) return;
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      _cmdActiveIdx = (_cmdActiveIdx + 1) % _cmdFiltered.length;
      updateCmdHighlight();
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      _cmdActiveIdx = (_cmdActiveIdx - 1 + _cmdFiltered.length) % _cmdFiltered.length;
      updateCmdHighlight();
    } else if (e.key === 'Enter') {
      e.preventDefault();
      const target = _cmdFiltered[_cmdActiveIdx];
      if (target && target.url) window.location.href = target.url;
    }
  });
});

// ===== Compartir PDF real por WhatsApp (Web Share API Level 2 en móvil + descarga/WA en escritorio) =====
async function compartirPdfWhatsApp(pdfUrl, filename, waUrl, btnEl) {
  const safeName = String(filename || 'documento.pdf').replace(/[^\w.\-]+/g, '_');
  const origHtml = btnEl ? btnEl.textContent : '';
  if (btnEl) {
    btnEl.disabled = true;
    btnEl.textContent = '⏳ Generando PDF...';
  }
  try {
    const resp = await fetch(pdfUrl, { credentials: 'same-origin' });
    if (!resp.ok) throw new Error('No se pudo generar el PDF.');
    const blob = await resp.blob();
    const file = new File([blob], safeName, { type: 'application/pdf' });

    if (navigator.canShare && navigator.canShare({ files: [file] }) && typeof navigator.share === 'function') {
      await navigator.share({
        title: safeName.replace(/\.pdf$/i, ''),
        text: 'Adjunto comprobante en PDF de ACQUA Nova.',
        files: [file],
      });
      return;
    }

    // Fallback escritorio: descargar PDF y abrir WhatsApp Web / app
    const urlObj = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = urlObj;
    a.download = safeName;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(urlObj), 4000);

    if (waUrl) {
      window.open(waUrl, '_blank', 'noopener,noreferrer');
    }
    if (btnEl) {
      btnEl.textContent = '✅ PDF descargado — adjúntalo en WhatsApp';
      setTimeout(() => { btnEl.textContent = origHtml; }, 3500);
    } else {
      alert('PDF descargado (' + safeName + '). Adjúntalo en la ventana de WhatsApp.');
    }
  } catch (err) {
    if (err && err.name === 'AbortError') return;
    alert((err && err.message) ? err.message : 'No se pudo compartir el PDF.');
  } finally {
    if (btnEl) {
      btnEl.disabled = false;
      if (btnEl.textContent === '⏳ Generando PDF...') {
        btnEl.textContent = origHtml;
      }
    }
  }
}

// ===== Renderizado de Nota de Pedido / Boleta / Factura / Cotización a Imagen PNG de alta nitidez =====
function _canvasWrapLines(ctx, text, maxW) {
  const raw = String(text || '').trim();
  if (!raw) return [];
  const words = raw.split(/\s+/);
  const lines = [];
  let line = '';
  for (const w of words) {
    const test = line ? line + ' ' + w : w;
    if (ctx.measureText(test).width > maxW && line) {
      lines.push(line);
      line = w;
    } else {
      line = test;
    }
  }
  if (line) lines.push(line);
  return lines;
}

function _canvasRoundRect(ctx, x, y, w, h, r) {
  ctx.beginPath();
  ctx.moveTo(x + r, y);
  ctx.lineTo(x + w - r, y);
  ctx.quadraticCurveTo(x + w, y, x + w, y + r);
  ctx.lineTo(x + w, y + h - r);
  ctx.quadraticCurveTo(x + w, y + h, x + w - r, y + h);
  ctx.lineTo(x + r, y + h);
  ctx.quadraticCurveTo(x, y + h, x, y + h - r);
  ctx.lineTo(x, y + r);
  ctx.quadraticCurveTo(x, y, x + r, y);
  ctx.closePath();
}

async function renderizarDocDataAPngBlob(data) {
  const W = 820;
  const PAD = 34;
  const INNER = W - PAD * 2;
  const brand = /^#[0-9a-fA-F]{6}$/.test(data.brand_color || '') ? data.brand_color : '#0f2942';
  const items = Array.isArray(data.items) ? data.items : [];
  const mp = Array.isArray(data.metodos_pago) ? data.metodos_pago : [];

  // Canvas temporal para medir texto y calcular altura exacta sin recortes
  const mCanvas = document.createElement('canvas');
  const mCtx = mCanvas.getContext('2d');

  let H = 0;
  H += 24;   // margen superior
  H += 126;  // cabecera marca + caja código
  H += 16 + 38; // cinta de estado
  H += 16 + 104; // caja cliente
  H += 18 + 34;  // header tabla items
  const itemHeights = items.map((it) => {
    mCtx.font = '600 15px system-ui, -apple-system, sans-serif';
    const dLines = _canvasWrapLines(mCtx, it.descripcion || '', 415);
    const extra = it.detalle ? 18 : 0;
    return Math.max(42, dLines.length * 19 + extra + 18);
  });
  H += itemHeights.reduce((a, b) => a + b, 0);
  H += 20; // espacio totales
  if (data.mostrar_igv) {
    if (Number(data.descuento_monto || 0) > 0) H += 22;
    H += 44; // base + igv
    if (Number(data.op_gratuitas || 0) > 0) H += 22;
  }
  H += 46; // caja TOTAL
  if (data.mostrar_pagos_venta) H += 52; // pagado + saldo
  mCtx.font = '13.5px system-ui, -apple-system, sans-serif';
  const obsLines = data.observaciones ? _canvasWrapLines(mCtx, data.observaciones, INNER - 24) : [];
  if (obsLines.length) H += 22 + obsLines.length * 18 + 14;
  const leyLines = data.leyenda ? _canvasWrapLines(mCtx, data.leyenda, INNER - 24) : [];
  if (leyLines.length) H += 18 + leyLines.length * 17 + 16;
  if (mp.length) H += 38 + mp.length * 24 + 14;
  H += 56; // pie de página

  const scale = 2; // Retina para máxima nitidez en WhatsApp
  const canvas = document.createElement('canvas');
  canvas.width = W * scale;
  canvas.height = H * scale;
  const ctx = canvas.getContext('2d');
  ctx.scale(scale, scale);

  // Fondo blanco
  ctx.fillStyle = '#ffffff';
  ctx.fillRect(0, 0, W, H);

  let y = 24;

  // Cabecera
  _canvasRoundRect(ctx, PAD, y, INNER, 126, 14);
  ctx.fillStyle = brand;
  ctx.fill();

  ctx.fillStyle = '#ffffff';
  ctx.font = '800 28px system-ui, -apple-system, sans-serif';
  ctx.fillText(String(data.nombre_comercial || 'ACQUA Nova'), PAD + 22, y + 44);
  ctx.fillStyle = 'rgba(255,255,255,0.92)';
  ctx.font = '600 13.5px system-ui, -apple-system, sans-serif';
  ctx.fillText(`${data.razon_social || ''}  ·  RUC ${data.ruc || ''}`, PAD + 22, y + 68);
  ctx.fillStyle = 'rgba(255,255,255,0.82)';
  ctx.font = '12.5px system-ui, -apple-system, sans-serif';
  if (data.direccion) ctx.fillText(String(data.direccion).slice(0, 62), PAD + 22, y + 89);
  ctx.fillText(`WhatsApp: ${data.telefono || ''}  ·  Reg. Sanit.: ${data.registro_sanitario || '-'}`, PAD + 22, y + 109);

  // Caja código derecha
  const boxW = 248;
  const boxH = 92;
  const boxX = PAD + INNER - boxW - 18;
  const boxY = y + 17;
  _canvasRoundRect(ctx, boxX, boxY, boxW, boxH, 10);
  ctx.fillStyle = '#ffffff';
  ctx.fill();
  ctx.strokeStyle = '#cbd5e1';
  ctx.lineWidth = 1.2;
  ctx.stroke();

  ctx.textAlign = 'center';
  ctx.fillStyle = brand;
  ctx.font = '800 12.5px system-ui, -apple-system, sans-serif';
  ctx.fillText(String(data.titulo_doc || 'DOCUMENTO'), boxX + boxW / 2, boxY + 26);
  ctx.fillStyle = '#0f172a';
  ctx.font = '800 18px ui-monospace, SFMono-Regular, Menlo, monospace';
  ctx.fillText(String(data.codigo_doc || ''), boxX + boxW / 2, boxY + 54);
  ctx.fillStyle = '#64748b';
  ctx.font = '600 12.5px system-ui, -apple-system, sans-serif';
  ctx.fillText(`Fecha: ${data.fecha || ''}`, boxX + boxW / 2, boxY + 76);
  ctx.textAlign = 'left';

  y += 126 + 16;

  // Cinta estado
  let bBg = '#dcfce7', bFg = '#047857', bBd = '#86efac';
  if (data.estado_badge === 'ANULADA') { bBg = '#fee2e2'; bFg = '#b91c1c'; bBd = '#fca5a5'; }
  else if (data.estado_badge === 'PROGRAMADO') { bBg = '#fef3c7'; bFg = '#92400e'; bBd = '#fcd34d'; }
  else if (data.estado_badge === 'COTIZACION') { bBg = '#e0f2fe'; bFg = '#0369a1'; bBd = '#7dd3fc'; }

  _canvasRoundRect(ctx, PAD, y, INNER, 38, 8);
  ctx.fillStyle = bBg;
  ctx.fill();
  ctx.strokeStyle = bBd;
  ctx.lineWidth = 1.2;
  ctx.stroke();
  ctx.fillStyle = bFg;
  ctx.font = '800 13px system-ui, -apple-system, sans-serif';
  ctx.fillText(String(data.estado_texto || ''), PAD + 16, y + 24);
  if (data.es_referencial_preop) {
    ctx.textAlign = 'right';
    ctx.font = '800 11px system-ui, -apple-system, sans-serif';
    ctx.fillText('REFERENCIAL PREOPERATIVO', PAD + INNER - 14, y + 23);
    ctx.textAlign = 'left';
  }
  y += 38 + 16;

  // Caja cliente
  _canvasRoundRect(ctx, PAD, y, INNER, 104, 10);
  ctx.fillStyle = '#f8fafc';
  ctx.fill();
  ctx.strokeStyle = '#e2e8f0';
  ctx.lineWidth = 1.2;
  ctx.stroke();

  const colL = PAD + 18;
  const colR = PAD + INNER * 0.56;
  ctx.fillStyle = '#0f172a';
  ctx.font = '700 14px system-ui, -apple-system, sans-serif';
  ctx.fillText(`Cliente: ${String(data.cliente || '').slice(0, 40)}`, colL, y + 28);
  ctx.fillText(`${data.doc_label || 'Doc.'}: ${data.doc_num || '-'}`, colR, y + 28);

  ctx.fillStyle = '#334155';
  ctx.font = '13.5px system-ui, -apple-system, sans-serif';
  ctx.fillText(`Entrega: ${String(data.ubicacion || '-').slice(0, 42)}`, colL, y + 54);
  ctx.fillText(`Teléfono: ${data.telefono_cliente || '-'}`, colR, y + 54);
  ctx.fillText(`${data.entrega_label || 'Fecha'}: ${data.entrega_valor || '-'}`, colL, y + 80);
  ctx.fillText(`Pago: ${data.medio_pago || '-'}`, colR, y + 80);
  y += 104 + 18;

  // Tabla header
  _canvasRoundRect(ctx, PAD, y, INNER, 34, 6);
  ctx.fillStyle = '#eff6ff';
  ctx.fill();
  ctx.fillStyle = '#1e293b';
  ctx.font = '800 12px system-ui, -apple-system, sans-serif';
  ctx.fillText('CANT.', PAD + 14, y + 22);
  ctx.fillText('DESCRIPCIÓN', PAD + 80, y + 22);
  ctx.textAlign = 'right';
  ctx.fillText('P. UNIT.', PAD + INNER - 140, y + 22);
  ctx.fillText('IMPORTE', PAD + INNER - 14, y + 22);
  ctx.textAlign = 'left';
  y += 34;

  // Filas de ítems
  items.forEach((it, idx) => {
    const rh = itemHeights[idx];
    if (it.es_bono) {
      ctx.fillStyle = '#ecfdf5';
      ctx.fillRect(PAD, y, INNER, rh);
    }
    ctx.fillStyle = it.es_bono ? '#047857' : '#0f172a';
    ctx.font = '700 15px system-ui, -apple-system, sans-serif';
    ctx.fillText(String(it.cantidad ?? 0), PAD + 16, y + 25);

    ctx.font = '600 15px system-ui, -apple-system, sans-serif';
    const dLines = _canvasWrapLines(ctx, it.descripcion || '', 415);
    dLines.forEach((ln, li) => {
      ctx.fillText(ln, PAD + 80, y + 25 + li * 19);
    });
    if (it.detalle) {
      ctx.fillStyle = it.es_bono ? '#065f46' : '#64748b';
      ctx.font = '12px system-ui, -apple-system, sans-serif';
      ctx.fillText(String(it.detalle).slice(0, 62), PAD + 80, y + 25 + dLines.length * 19);
    }

    ctx.textAlign = 'right';
    ctx.fillStyle = it.es_bono ? '#047857' : '#334155';
    ctx.font = '14px ui-monospace, SFMono-Regular, Menlo, monospace';
    ctx.fillText(fmtSoles(it.p_unit), PAD + INNER - 140, y + 25);
    ctx.fillStyle = it.es_bono ? '#047857' : '#0f172a';
    ctx.font = '700 14.5px ui-monospace, SFMono-Regular, Menlo, monospace';
    ctx.fillText(fmtSoles(it.importe), PAD + INNER - 14, y + 25);
    ctx.textAlign = 'left';

    y += rh;
    ctx.strokeStyle = '#e2e8f0';
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(PAD, y);
    ctx.lineTo(PAD + INNER, y);
    ctx.stroke();
  });

  y += 20;

  // Bloque de totales alineado a la derecha
  const totW = 310;
  const totX = PAD + INNER - totW;
  const drawTotRow = (label, value, color) => {
    ctx.fillStyle = color || '#475569';
    ctx.font = '600 13.5px system-ui, -apple-system, sans-serif';
    ctx.fillText(label, totX + 8, y + 14);
    ctx.textAlign = 'right';
    ctx.font = '700 14px ui-monospace, SFMono-Regular, Menlo, monospace';
    ctx.fillText(value, PAD + INNER - 12, y + 14);
    ctx.textAlign = 'left';
    y += 22;
  };
  if (data.mostrar_igv) {
    if (Number(data.descuento_monto || 0) > 0) drawTotRow('Descuento Fidelidad:', '- ' + fmtSoles(data.descuento_monto), '#b45309');
    drawTotRow('Op. Gravada (Base):', fmtSoles(data.base), '#475569');
    drawTotRow('IGV (18%):', fmtSoles(data.igv), '#475569');
    if (Number(data.op_gratuitas || 0) > 0) drawTotRow('Op. Gratuitas (Ref.):', fmtSoles(data.op_gratuitas), '#92400e');
  }

  _canvasRoundRect(ctx, totX, y, totW, 38, 8);
  ctx.fillStyle = '#f1f5f9';
  ctx.fill();
  ctx.strokeStyle = brand;
  ctx.lineWidth = 1.6;
  ctx.stroke();
  ctx.fillStyle = brand;
  ctx.font = '800 16px system-ui, -apple-system, sans-serif';
  ctx.fillText('TOTAL:', totX + 12, y + 25);
  ctx.textAlign = 'right';
  ctx.font = '800 18px ui-monospace, SFMono-Regular, Menlo, monospace';
  ctx.fillText(fmtSoles(data.total), PAD + INNER - 12, y + 25);
  ctx.textAlign = 'left';
  y += 46;

  if (data.mostrar_pagos_venta) {
    drawTotRow((data.pagado_label || 'Pagado') + ':', fmtSoles(data.pagado), '#0f172a');
    const saldoNum = Number(data.saldo || 0);
    if (saldoNum > 0.01) drawTotRow('SALDO PENDIENTE:', fmtSoles(saldoNum), '#b91c1c');
    else drawTotRow('ESTADO PAGO:', 'CANCELADO', '#047857');
    y += 8;
  }

  if (obsLines.length) {
    ctx.fillStyle = '#0f172a';
    ctx.font = '700 13px system-ui, -apple-system, sans-serif';
    ctx.fillText('Observaciones:', PAD, y + 14);
    y += 22;
    ctx.fillStyle = '#475569';
    ctx.font = '13.5px system-ui, -apple-system, sans-serif';
    obsLines.forEach((ln) => {
      ctx.fillText(ln, PAD, y + 12);
      y += 18;
    });
    y += 14;
  }

  if (leyLines.length) {
    const lh = 16 + leyLines.length * 17;
    _canvasRoundRect(ctx, PAD, y, INNER, lh, 8);
    ctx.fillStyle = '#fffbeb';
    ctx.fill();
    ctx.strokeStyle = '#fcd34d';
    ctx.lineWidth = 1.1;
    ctx.stroke();
    ctx.fillStyle = '#92400e';
    ctx.font = '700 12px system-ui, -apple-system, sans-serif';
    leyLines.forEach((ln, li) => {
      ctx.fillText(ln, PAD + 12, y + 20 + li * 17);
    });
    y += lh + 16;
  }

  if (mp.length) {
    const mpH = 38 + mp.length * 24;
    _canvasRoundRect(ctx, PAD, y, INNER, mpH, 10);
    ctx.fillStyle = '#f8fafc';
    ctx.fill();
    ctx.strokeStyle = '#cbd5e1';
    ctx.lineWidth = 1.2;
    ctx.stroke();
    ctx.fillStyle = brand;
    ctx.font = '800 12.5px system-ui, -apple-system, sans-serif';
    ctx.fillText('MÉTODOS DE PAGO', PAD + 16, y + 24);
    mp.forEach((m, mi) => {
      const my = y + 48 + mi * 24;
      ctx.fillStyle = '#334155';
      ctx.font = '700 13.5px system-ui, -apple-system, sans-serif';
      ctx.fillText(`${m.label}:`, PAD + 16, my);
      ctx.textAlign = 'right';
      ctx.fillStyle = '#0f172a';
      ctx.font = '700 13.5px ui-monospace, SFMono-Regular, Menlo, monospace';
      ctx.fillText(String(m.value || ''), PAD + INNER - 16, my);
      ctx.textAlign = 'left';
    });
    y += mpH + 14;
  }

  // Pie de página
  ctx.setLineDash([5, 4]);
  ctx.strokeStyle = '#cbd5e1';
  ctx.lineWidth = 1;
  ctx.beginPath();
  ctx.moveTo(PAD, y + 6);
  ctx.lineTo(PAD + INNER, y + 6);
  ctx.stroke();
  ctx.setLineDash([]);
  ctx.fillStyle = '#64748b';
  ctx.font = '12.5px system-ui, -apple-system, sans-serif';
  ctx.textAlign = 'center';
  ctx.fillText(String(data.pie_pagina || 'Gracias por su preferencia.').slice(0, 96), W / 2, y + 30);
  ctx.textAlign = 'left';

  return new Promise((resolve, reject) => {
    canvas.toBlob((blob) => {
      if (blob) resolve(blob);
      else reject(new Error('No se pudo convertir el comprobante a imagen PNG.'));
    }, 'image/png', 1.0);
  });
}

async function _obtenerPngDesdeUrl(docDataUrl) {
  const resp = await fetch(docDataUrl, { credentials: 'same-origin' });
  if (!resp.ok) throw new Error('No se pudo obtener los datos del documento.');
  const data = await resp.json();
  return renderizarDocDataAPngBlob(data);
}

async function descargarImagenDocumento(docDataUrl, filename, btnEl) {
  const safeName = String(filename || 'comprobante.png').replace(/[^\w.\-]+/g, '_');
  const orig = btnEl ? btnEl.textContent : '';
  if (btnEl) {
    btnEl.disabled = true;
    btnEl.textContent = '⏳ Generando PNG...';
  }
  try {
    const blob = await _obtenerPngDesdeUrl(docDataUrl);
    const urlObj = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = urlObj;
    a.download = safeName;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(urlObj), 4000);
    if (btnEl) {
      btnEl.textContent = '✅ PNG descargado';
      setTimeout(() => { btnEl.textContent = orig; }, 2600);
    }
  } catch (err) {
    alert((err && err.message) ? err.message : 'No se pudo descargar la imagen.');
  } finally {
    if (btnEl) {
      btnEl.disabled = false;
      if (btnEl.textContent === '⏳ Generando PNG...') btnEl.textContent = orig;
    }
  }
}

async function compartirImagenWhatsApp(docDataUrl, filename, waUrl, btnEl) {
  const safeName = String(filename || 'comprobante.png').replace(/[^\w.\-]+/g, '_');
  const orig = btnEl ? btnEl.textContent : '';
  if (btnEl) {
    btnEl.disabled = true;
    btnEl.textContent = '⏳ Generando imagen...';
  }
  try {
    const blob = await _obtenerPngDesdeUrl(docDataUrl);
    const file = new File([blob], safeName, { type: 'image/png' });

    if (navigator.canShare && navigator.canShare({ files: [file] }) && typeof navigator.share === 'function') {
      await navigator.share({
        title: safeName.replace(/\.png$/i, ''),
        text: 'Adjunto comprobante en imagen de ACQUA Nova.',
        files: [file],
      });
      return;
    }

    // Escritorio: intentar copiar imagen al portapapeles (Ctrl+V directo en WA Web) + descargar + abrir WA
    let copiada = false;
    if (navigator.clipboard && typeof ClipboardItem === 'function') {
      try {
        await navigator.clipboard.write([new ClipboardItem({ 'image/png': blob })]);
        copiada = true;
      } catch (_e) {}
    }
    const urlObj = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = urlObj;
    a.download = safeName;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(urlObj), 4000);

    if (waUrl) {
      window.open(waUrl, '_blank', 'noopener,noreferrer');
    }
    if (btnEl) {
      btnEl.textContent = copiada ? '✅ Copiada (Ctrl+V en WA) y descargada' : '✅ PNG descargado — adjúntalo en WA';
      setTimeout(() => { btnEl.textContent = orig; }, 4000);
    } else {
      alert(copiada ? 'Imagen copiada al portapapeles y descargada. Pégala con Ctrl+V en WhatsApp.' : 'Imagen descargada (' + safeName + '). Adjúntala en WhatsApp.');
    }
  } catch (err) {
    if (err && err.name === 'AbortError') return;
    alert((err && err.message) ? err.message : 'No se pudo compartir la imagen.');
  } finally {
    if (btnEl) {
      btnEl.disabled = false;
      if (btnEl.textContent === '⏳ Generando imagen...') btnEl.textContent = orig;
    }
  }
}

// ===== Modal Universal de Detalle al Clic (v6.2.0 — 100% XSS-safe) =====
function shouldIgnoreRowClick(ev) {
  if (!ev || !ev.target || typeof ev.target.closest !== 'function') return false;
  return Boolean(ev.target.closest('a, button, input, select, textarea, form, label, summary, [data-no-row-click]'));
}

function _isSafeHref(u) {
  const s = String(u || '').trim();
  if (!s) return false;
  if (s.startsWith('/') && !s.startsWith('//')) return true;
  return /^https?:\/\//i.test(s);
}

function abrirDetalleRegistro(cfg) {
  if (!cfg || typeof cfg !== 'object') return;
  const titleEl = document.getElementById('det-reg-title');
  const subEl = document.getElementById('det-reg-subtitle');
  const badgesEl = document.getElementById('det-reg-badges');
  const rowsEl = document.getElementById('det-reg-rows');
  const actsEl = document.getElementById('det-reg-actions');
  if (!titleEl || !rowsEl || !actsEl) return;

  titleEl.textContent = String(cfg.title || 'Detalle');

  if (subEl) {
    const subTxt = String(cfg.subtitle || '').trim();
    subEl.textContent = subTxt;
    subEl.classList.toggle('hidden', !subTxt);
  }

  if (badgesEl) {
    badgesEl.textContent = '';
    const badges = Array.isArray(cfg.badges) ? cfg.badges : [];
    const validBadges = badges.filter((b) => b && b.text);
    validBadges.forEach((b) => {
      const sp = document.createElement('span');
      sp.className = 'pill ' + String(b.cls || 'pill-slate');
      sp.textContent = String(b.text);
      badgesEl.appendChild(sp);
    });
    badgesEl.classList.toggle('hidden', validBadges.length === 0);
  }

  rowsEl.textContent = '';
  const rows = Array.isArray(cfg.rows) ? cfg.rows : [];
  rows.forEach((pair) => {
    if (!Array.isArray(pair) || pair.length < 2) return;
    const [lbl, val] = pair;
    if (val === null || val === undefined || String(val).trim() === '') return;
    const row = document.createElement('div');
    row.className = 'flex items-start justify-between gap-3 py-1.5';
    const k = document.createElement('span');
    k.className = 'text-slate-500 shrink-0';
    k.textContent = String(lbl || '');
    const v = document.createElement('strong');
    v.className = 'text-slate-900 text-right tabular-nums break-words min-w-0';
    v.textContent = String(val);
    row.appendChild(k);
    row.appendChild(v);
    rowsEl.appendChild(row);
  });

  actsEl.textContent = '';
  const actions = Array.isArray(cfg.actions) ? cfg.actions : [];
  actions.forEach((act) => {
    if (!act || !act.label) return;
    const cls = 'btn btn-xs ' + String(act.cls || 'btn-outline border-slate-300 bg-white');
    if (act.href) {
      if (!_isSafeHref(act.href)) return;
      const a = document.createElement('a');
      a.href = String(act.href).trim();
      a.className = cls;
      a.textContent = String(act.label);
      if (act.target === '_blank' || /^https?:\/\//i.test(a.href)) {
        a.target = '_blank';
        a.rel = 'noopener noreferrer';
      }
      actsEl.appendChild(a);
    } else if (act.postUrl) {
      if (!_isSafeHref(act.postUrl)) return;
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = cls;
      btn.textContent = String(act.label);
      btn.addEventListener('click', () => {
        if (act.confirm && !window.confirm(String(act.confirm))) return;
        const form = document.createElement('form');
        form.method = 'post';
        form.action = String(act.postUrl).trim();
        form.className = 'hidden';
        const csrfMeta = document.querySelector('meta[name="csrf-token"]');
        const csrfInp = document.createElement('input');
        csrfInp.type = 'hidden';
        csrfInp.name = '_csrf_token';
        csrfInp.value = csrfMeta ? csrfMeta.content : '';
        form.appendChild(csrfInp);
        if (act.fields && typeof act.fields === 'object') {
          Object.entries(act.fields).forEach(([fk, fv]) => {
            const inp = document.createElement('input');
            inp.type = 'hidden';
            inp.name = fk;
            inp.value = String(fv ?? '');
            form.appendChild(inp);
          });
        }
        document.body.appendChild(form);
        form.submit();
      });
      actsEl.appendChild(btn);
    } else if (typeof act.onclick === 'function') {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = cls;
      btn.textContent = String(act.label);
      btn.addEventListener('click', () => {
        if (!act.keepOpen) closeModal('modal-detalle-registro');
        act.onclick(btn);
      });
      actsEl.appendChild(btn);
    }
  });
  const btnClose = document.createElement('button');
  btnClose.type = 'button';
  btnClose.className = 'btn btn-ghost btn-xs border border-slate-200';
  btnClose.textContent = 'Cerrar';
  btnClose.addEventListener('click', () => closeModal('modal-detalle-registro'));
  actsEl.appendChild(btnClose);

  openModal('modal-detalle-registro');
}

// ===== Posicionamiento seguro anti-desborde para dropdowns en celular y escritorio (v6.7.0) =====
function posicionarDropdownSeguro(dd) {
  if (!dd) return;
  const menu = dd.querySelector('.dropdown-content');
  const trig = dd.querySelector('[data-dd-trigger], label[tabindex], summary, button');
  if (!menu || !trig) return;

  const vw = window.innerWidth;
  const vh = window.innerHeight;
  const pad = 8;

  menu.style.position = 'fixed';
  menu.style.zIndex = '70';
  menu.style.right = 'auto';
  menu.style.bottom = 'auto';
  menu.style.margin = '0';
  menu.style.left = '0px';
  menu.style.top = '0px';
  menu.style.maxWidth = `${Math.max(180, vw - pad * 2)}px`;
  menu.style.maxHeight = `${Math.max(180, vh - pad * 3)}px`;
  menu.style.overflowY = 'auto';

  // Compensar containing block en ancestors con backdrop-filter / transform (ej. <header>)
  const cb = menu.getBoundingClientRect();
  const offsetLeft = cb.left;
  const offsetTop = cb.top;

  const tRect = trig.getBoundingClientRect();
  const mRect = menu.getBoundingClientRect();
  const menuW = Math.min(mRect.width || 220, vw - pad * 2);
  const menuH = Math.min(mRect.height || 200, vh - pad * 3);

  const alignEnd = dd.classList.contains('dropdown-end');
  let left = alignEnd ? (tRect.right - menuW) : tRect.left;
  left = Math.max(pad, Math.min(left, vw - menuW - pad));

  let top = tRect.bottom + 6;
  if (top + menuH > vh - pad) {
    const above = tRect.top - menuH - 6;
    top = above >= pad ? above : Math.max(pad, vh - menuH - pad);
  }

  menu.style.left = `${Math.round(left - offsetLeft)}px`;
  menu.style.top = `${Math.round(top - offsetTop)}px`;
}

function cerrarTodosDropdowns(exceptDd) {
  document.querySelectorAll('.dropdown.dropdown-open').forEach((other) => {
    if (exceptDd && other === exceptDd) return;
    other.classList.remove('dropdown-open');
    const t = other.querySelector('[data-dd-trigger]');
    if (t) t.setAttribute('aria-expanded', 'false');
  });
}

function initSmartDropdowns() {
  document.querySelectorAll('.dropdown').forEach((dd) => {
    const trig = dd.querySelector('[data-dd-trigger], label[tabindex], summary, button');
    if (!trig) return;
    const isDetails = dd.tagName === 'DETAILS';
    const recalc = () => {
      requestAnimationFrame(() => {
        if (isDetails && !dd.open) return;
        posicionarDropdownSeguro(dd);
      });
    };
    if (!isDetails) {
      trig.addEventListener('click', (ev) => {
        ev.preventDefault();
        ev.stopPropagation();
        const willOpen = !dd.classList.contains('dropdown-open');
        cerrarTodosDropdowns(dd);
        dd.classList.toggle('dropdown-open', willOpen);
        if (trig.hasAttribute('aria-expanded')) {
          trig.setAttribute('aria-expanded', willOpen ? 'true' : 'false');
        }
        if (willOpen) recalc();
      });
    } else {
      trig.addEventListener('click', recalc);
      dd.addEventListener('toggle', recalc);
    }
    const menu = dd.querySelector('.dropdown-content');
    if (menu) {
      menu.addEventListener('click', (ev) => {
        const hitBtn = ev.target && ev.target.closest ? ev.target.closest('button[type="button"]') : null;
        if (hitBtn && !hitBtn.classList.contains('erp-skin-swatch')) {
          setTimeout(() => {
            if (isDetails) dd.open = false;
            dd.classList.remove('dropdown-open');
            if (trig.hasAttribute('aria-expanded')) trig.setAttribute('aria-expanded', 'false');
          }, 80);
        }
      });
    }
  });

  document.addEventListener('click', (ev) => {
    if (!ev.target || !ev.target.closest || !ev.target.closest('.dropdown')) {
      cerrarTodosDropdowns(null);
    }
  });
  document.addEventListener('keydown', (ev) => {
    if (ev.key === 'Escape') cerrarTodosDropdowns(null);
  });

  const repositionActive = () => {
    document.querySelectorAll('.dropdown').forEach((dd) => {
      const open = (dd.tagName === 'DETAILS' && dd.open) || dd.classList.contains('dropdown-open');
      if (open) posicionarDropdownSeguro(dd);
    });
  };
  window.addEventListener('resize', repositionActive, { passive: true });
  window.addEventListener('scroll', repositionActive, { passive: true, capture: true });
}

document.addEventListener('DOMContentLoaded', initSmartDropdowns);
