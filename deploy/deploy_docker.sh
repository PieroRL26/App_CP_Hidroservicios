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

echo "==> [2/3] Construyendo y levantando contenedor acqua-erp (puerto 8000)..."
docker compose up -d --build

echo "==> [3/3] Estado del contenedor:"
docker ps --filter "name=acqua-erp" --format "table {{.Names}}\t{{.Status}}\t{{.Ports}}"
echo ""
echo "Accesos:"
echo "  - Red local Wi-Fi : http://192.168.0.200:8000"
echo "  - Tailscale       : http://100.116.127.124:8000"
echo "  - Para Cloudflare : apunta el servicio en Zero Trust a http://192.168.0.200:8000 (o http://host.docker.internal:8000)"
