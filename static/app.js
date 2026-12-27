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

function fmtSoles(n) {
  return 'S/ ' + Number(n || 0).toLocaleString('es-PE', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

function toggleSidebar() {
  const isDesktop = window.innerWidth >= 1024;
  if (isDesktop) {
    document.body.classList.toggle('sidebar-collapsed');
    localStorage.setItem('acqua_sidebar_collapsed', document.body.classList.contains('sidebar-collapsed') ? '1' : '0');
  } else {
    const sb = document.getElementById('sidebar');
    if (sb) sb.classList.toggle('-translate-x-full');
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
