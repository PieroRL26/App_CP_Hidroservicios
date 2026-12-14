/* app.js - Utilidades transversales Clean UI v2.0 */
function fmtSoles(n) {
  return 'S/ ' + Number(n || 0).toLocaleString('es-PE', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

function toggleSidebar() {
  const sb = document.getElementById('sidebar');
  if (sb) sb.classList.toggle('-translate-x-full');
}

function toggleAlerts() {
  const pop = document.getElementById('alerts-popover');
  if (pop) pop.classList.toggle('hidden');
}

document.addEventListener('click', (e) => {
  const pop = document.getElementById('alerts-popover');
  const btn = document.getElementById('alerts-btn');
  if (pop && btn && !pop.contains(e.target) && !btn.contains(e.target)) {
    pop.classList.add('hidden');
  }
});

function openModal(id) {
  const el = document.getElementById(id);
  if (el && typeof el.showModal === 'function') el.showModal();
}

function closeModal(id) {
  const el = document.getElementById(id);
  if (el && typeof el.close === 'function') el.close();
}
