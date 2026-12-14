#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
cd "$APP_DIR"

pause_on_error() {
  local code=$?
  if [ "$code" -ne 0 ]; then
    echo ""
    echo "[ERROR] El servidor se detuvo con código $code."
    if [ -t 0 ]; then
      read -r -p "Presiona Enter para cerrar..."
    elif command -v zenity >/dev/null 2>&1 && [ -n "${DISPLAY:-}" ]; then
      zenity --error --title="ACQUA Nova ERP" --text="El servidor se detuvo con error (código $code). Revisa la terminal." || true
    fi
  fi
}
trap pause_on_error EXIT

echo "===================================================================="
echo "  ACQUA Nova ERP v2.0 - Planta Embotelladora 300 LPH (Ancón, RMT)"
echo "===================================================================="

if [ ! -d ".venv_erp" ] || [ ! -x ".venv_erp/bin/python" ]; then
  echo "[1/4] Creando entorno virtual .venv_erp..."
  python3 -m venv .venv_erp
fi

if [ ! -x ".venv_erp/bin/uvicorn" ] || [ ! -f ".venv_erp/.deps_ok" ] || [ "requirements.txt" -nt ".venv_erp/.deps_ok" ]; then
  echo "[2/4] Instalando/actualizando dependencias..."
  .venv_erp/bin/pip install -q -r requirements.txt
  touch .venv_erp/.deps_ok
fi

if [ ! -f "erp_acqua.db" ]; then
  echo "[3/4] Inicializando base de datos con datos semilla..."
  .venv_erp/bin/python seed.py
fi

# Liberar instancia previa de uvicorn de este ERP si quedó colgada en puerto 8000
port_in_use() {
  .venv_erp/bin/python - "$1" <<'PY'
import socket, sys
p = int(sys.argv[1])
with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
    s.settimeout(0.4)
    sys.exit(0 if s.connect_ex(("127.0.0.1", p)) == 0 else 1)
PY
}

if port_in_use 8000; then
  if pgrep -f "[u]vicorn.*app:app" >/dev/null 2>&1; then
    echo "[*] Deteniendo instancia previa de ACQUA Nova ERP en puerto 8000..."
    pkill -f "[u]vicorn.*app:app" || true
    for _ in $(seq 1 10); do
      port_in_use 8000 || break
      sleep 0.2
    done
  fi
fi

PORT=8000
while port_in_use "$PORT" && [ "$PORT" -lt 8010 ]; do
  echo "[!] Puerto $PORT ocupado por otro servicio; probando $((PORT + 1))..."
  PORT=$((PORT + 1))
done

if port_in_use "$PORT"; then
  echo "[ERROR] No se encontró puerto libre entre 8000 y 8010."
  exit 1
fi

URL="http://localhost:${PORT}"
echo "[4/4] Iniciando servidor en ${URL} ..."

# Esperar a que /health responda 200 OK antes de abrir el navegador (evita carga infinita)
(
  for _ in $(seq 1 60); do
    if .venv_erp/bin/python - "http://127.0.0.1:${PORT}/health" >/dev/null 2>&1 <<'PY'
import sys, urllib.request
with urllib.request.urlopen(sys.argv[1], timeout=1) as r:
    sys.exit(0 if r.status == 200 else 1)
PY
    then
      if command -v xdg-open >/dev/null 2>&1; then
        xdg-open "$URL" >/dev/null 2>&1 || true
      else
        .venv_erp/bin/python -m webbrowser "$URL" >/dev/null 2>&1 || true
      fi
      exit 0
    fi
    sleep 0.25
  done
) &

exec .venv_erp/bin/uvicorn app:app --host 0.0.0.0 --port "$PORT"
