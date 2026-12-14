/* app.js - Utilidades Clean UI, Sidebar Colapsable y Catálogos Dinámicos */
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

// Restaurar estado del menú lateral y activar "➕ Agregar nuevo..." en selects con data-catalogo
let _catTargetSelect = null;
let _catPrevValue = '';

document.addEventListener('DOMContentLoaded', () => {
  if (window.innerWidth >= 1024 && localStorage.getItem('acqua_sidebar_collapsed') === '1') {
    document.body.classList.add('sidebar-collapsed');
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
