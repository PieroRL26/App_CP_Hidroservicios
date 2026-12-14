#!/usr/bin/env bash
# deploy/setup_cloudflare.sh - Publica el ERP de forma gratuita con Cloudflare Tunnel
# Soporta:
#   1) Quick Tunnel gratuito sin dominio ni cuenta (https://*.trycloudflare.com)
#   2) Named Tunnel gratuito con cuenta Zero Trust + token (dominio propio)
set -euo pipefail

TUNNEL_TOKEN="${1:-}"

if ! command -v cloudflared >/dev/null 2>&1; then
  echo "==> Instalando cloudflared..."
  ARCH="$(uname -m)"
  case "$ARCH" in
    x86_64|amd64) CF_ARCH="amd64" ;;
    aarch64|arm64) CF_ARCH="arm64" ;;
    armv7l|armhf) CF_ARCH="arm" ;;
    *) echo "Arquitectura no soportada: $ARCH"; exit 1 ;;
  esac
  curl -fsSL "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-${CF_ARCH}.deb" -o /tmp/cloudflared.deb
  sudo dpkg -i /tmp/cloudflared.deb
  rm -f /tmp/cloudflared.deb
fi

if [ -n "$TUNNEL_TOKEN" ]; then
  echo "==> Configurando Cloudflare Named Tunnel permanente (gratuito)..."
  sudo cloudflared service install "$TUNNEL_TOKEN" || true
  sudo systemctl enable cloudflared
  sudo systemctl restart cloudflared
  echo "Túnel permanente activo. Configura el Public Hostname en Cloudflare Zero Trust -> http://127.0.0.1:8000"
else
  echo "==> Configurando Cloudflare Quick Tunnel gratuito (sin cuenta ni dominio)..."
  cat <<'EOF' | sudo tee /etc/systemd/system/erp-cloudflared.service >/dev/null
[Unit]
Description=Cloudflare Quick Tunnel gratuito para ACQUA Nova ERP
After=network-online.target erp-acqua.service
Wants=network-online.target

[Service]
Type=simple
ExecStart=/usr/bin/cloudflared tunnel --no-autoupdate --url http://127.0.0.1:8000
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
  sudo systemctl daemon-reload
  sudo systemctl enable erp-cloudflared
  sudo systemctl restart erp-cloudflared
  sleep 4
  echo "==> URL pública gratuita de Cloudflare:"
  journalctl -u erp-cloudflared -n 40 --no-pager | grep -oE 'https://[a-zA-Z0-9.-]+\.trycloudflare\.com' | tail -n 1 || echo "Consulta con: journalctl -u erp-cloudflared -n 50 | grep trycloudflare"
fi
