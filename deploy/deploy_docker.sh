#!/usr/bin/env bash
# deploy/deploy_docker.sh - Despliega o actualiza ACQUA Nova ERP en Docker sobre el servidor
set -euo pipefail

REPO_URL="https://github.com/PieroRL26/App_CP_Hidroservicios.git"
APP_DIR="${HOME}/App_CP_Hidroservicios"

echo "==> [1/3] Sincronizando repositorio en ${APP_DIR}..."
if [ -d "${APP_DIR}/.git" ]; then
  git -C "${APP_DIR}" fetch origin
  git -C "${APP_DIR}" checkout main
  git -C "${APP_DIR}" pull --ff-only origin main
else
  git clone "${REPO_URL}" "${APP_DIR}"
fi

cd "${APP_DIR}"
mkdir -p data uploads/documentos static/promos backups

echo "==> [2/3] Construyendo y levantando contenedor erp-cp-hidroservicios (solo 127.0.0.1:5002)..."
docker compose up -d --build

echo "==> [3/3] Estado del contenedor:"
docker ps --filter "name=erp-cp-hidroservicios" --format "table {{.Names}}\t{{.Status}}\t{{.Ports}}"
echo ""
echo "Accesos:"
echo "  - Loopback local  : http://127.0.0.1:5002"
echo "  - Tailscale Funnel: apunta el servicio HTTPS hacia http://127.0.0.1:5002"
