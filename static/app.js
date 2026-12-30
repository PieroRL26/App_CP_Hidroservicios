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
