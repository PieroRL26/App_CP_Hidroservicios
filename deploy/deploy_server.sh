#!/usr/bin/env bash
# deploy/deploy_server.sh - Despliega o actualiza ACQUA Nova ERP en el servidor Linux (pieco-ts)
set -euo pipefail

REPO_URL="https://github.com/PieroRL26/App_CP_Hidroservicios.git"
APP_DIR="${HOME}/App_CP_Hidroservicios"

echo "==> [1/4] Sincronizando repositorio en ${APP_DIR}..."
if [ -d "${APP_DIR}/.git" ]; then
  git -C "${APP_DIR}" fetch origin
  git -C "${APP_DIR}" checkout main
  git -C "${APP_DIR}" pull --ff-only origin main
else
  git clone "${REPO_URL}" "${APP_DIR}"
fi

cd "${APP_DIR}"

echo "==> [2/4] Configurando entorno virtual Python..."
if [ ! -x ".venv_erp/bin/python" ]; then
  python3 -m venv .venv_erp || (python3 -m venv --without-pip .venv_erp && curl -sS https://bootstrap.pypa.io/get-pip.py | .venv_erp/bin/python)
fi
.venv_erp/bin/pip install --upgrade pip -q
.venv_erp/bin/pip install -r requirements.txt -q

echo "==> [3/4] Inicializando base de datos si no existe..."
if [ ! -f "erp_acqua.db" ]; then
  .venv_erp/bin/python seed.py
fi

echo "==> [4/4] Configurando servicio systemd erp-acqua..."
if command -v sudo >/dev/null 2>&1; then
  sudo cp deploy/erp-acqua.service /etc/systemd/system/erp-acqua.service
  sudo sed -i "s|User=pieco|User=${USER}|g; s|/home/pieco/App_CP_Hidroservicios|${APP_DIR}|g" /etc/systemd/system/erp-acqua.service
  sudo systemctl daemon-reload
  sudo systemctl enable erp-acqua
  sudo systemctl restart erp-acqua
  sudo systemctl status erp-acqua --no-pager -l | head -n 15
else
  echo "systemd/sudo no disponible; iniciando con nohup..."
  pkill -f "uvicorn app:app" || true
  nohup .venv_erp/bin/uvicorn app:app --host 0.0.0.0 --port 8000 > erp.log 2>&1 &
fi

echo ""
echo "Despliegue completado."
echo " - Tailscale: http://100.116.127.124:8000"
echo " - Local:     http://127.0.0.1:8000"
