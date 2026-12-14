#!/usr/bin/env bash
set -euo pipefail

SETUP_ONLY=0
if [ "${1:-}" = "--setup-only" ]; then
  SETUP_ONLY=1
fi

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
echo "  ACQUA Nova ERP v2.2 - Planta Embotelladora 300 LPH (Ancón, RMT)"
echo "===================================================================="

ensure_pip() {
  if .venv_erp/bin/python -m pip --version >/dev/null 2>&1; then
    return 0
  fi
  echo "[1.5/4] Instalando pip en .venv_erp (sin ensurepip en el sistema)..."
  local tmp_get_pip
  tmp_get_pip="$(mktemp /tmp/get-pip.XXXXXX.py)"
  if ! .venv_erp/bin/python - "$tmp_get_pip" <<'PY'
import sys, urllib.request
urllib.request.urlretrieve("https://bootstrap.pypa.io/get-pip.py", sys.argv[1])
PY
  then
    rm -f "$tmp_get_pip"
    echo "[ERROR] No se pudo descargar get-pip.py. Verifica tu conexión a internet o instala python3-venv."
    return 1
  fi
  if ! .venv_erp/bin/python "$tmp_get_pip" --quiet; then
    rm -f "$tmp_get_pip"
    echo "[ERROR] Falló la instalación de pip en .venv_erp."
    return 1
  fi
  rm -f "$tmp_get_pip"
}

# Verificar si .venv_erp existe y sigue apuntando a la ruta actual (portable tras mover/renombrar carpeta)
VENV_OK=0
if [ -d ".venv_erp" ]; then
  if [ -x ".venv_erp/bin/python" ] && [ -f ".venv_erp/bin/activate" ]; then
    if grep -qF "VIRTUAL_ENV='$APP_DIR/.venv_erp'" .venv_erp/bin/activate \
       || grep -qF "VIRTUAL_ENV=\"$APP_DIR/.venv_erp\"" .venv_erp/bin/activate \
       || grep -qF "VIRTUAL_ENV=$APP_DIR/.venv_erp" .venv_erp/bin/activate; then
      if .venv_erp/bin/python -c "import fastapi, uvicorn, jinja2, openpyxl, pandas, httpx" >/dev/null 2>&1; then
        VENV_OK=1
      fi
    else
      echo "[!] Carpeta movida/renombrada detectada; reconstruyendo entorno virtual .venv_erp..."
      rm -rf .venv_erp
    fi
  else
    echo "[!] Entorno virtual .venv_erp incompleto detectado; reconstruyendo..."
    rm -rf .venv_erp
  fi
fi

if [ "$VENV_OK" -eq 0 ]; then
  if [ ! -d ".venv_erp" ] || [ ! -x ".venv_erp/bin/python" ] || [ ! -f ".venv_erp/bin/activate" ]; then
    echo "[1/4] Creando entorno virtual .venv_erp en $APP_DIR..."
    if python3 -c "import ensurepip" >/dev/null 2>&1; then
      python3 -m venv .venv_erp
    else
      python3 -m venv --without-pip .venv_erp
    fi
  fi
  ensure_pip
  echo "[2/4] Instalando/actualizando dependencias..."
  .venv_erp/bin/python -m pip install -q -r requirements.txt
  touch .venv_erp/.deps_ok
elif [ ! -f ".venv_erp/.deps_ok" ] || [ "requirements.txt" -nt ".venv_erp/.deps_ok" ]; then
  ensure_pip
  echo "[2/4] Actualizando dependencias..."
  .venv_erp/bin/python -m pip install -q -r requirements.txt
  touch .venv_erp/.deps_ok
fi

if [ ! -f "erp_acqua.db" ]; then
  echo "[3/4] Inicializando base de datos con datos semilla..."
  .venv_erp/bin/python seed.py
fi

if [ "$SETUP_ONLY" -eq 1 ]; then
  echo "[OK] Entorno virtual y dependencias listos en $APP_DIR/.venv_erp"
  exit 0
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

exec .venv_erp/bin/python -m uvicorn app:app --host 0.0.0.0 --port "$PORT"
