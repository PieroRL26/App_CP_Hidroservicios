/* app.js - Utilidades transversales del ERP ACQUA Nova */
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
