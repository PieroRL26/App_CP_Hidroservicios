#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"

if [ ! -d ".venv_erp" ] || [ ! -x ".venv_erp/bin/python" ]; then
  python3 -m venv .venv_erp
fi

.venv_erp/bin/pip install -q -r requirements.txt
[ -f "erp_acqua.db" ] || .venv_erp/bin/python seed.py

echo "Abriendo ERP ACQUA Nova en el navegador..."
(sleep 2; python3 -m webbrowser "http://localhost:8000") &

exec .venv_erp/bin/uvicorn app:app --host 0.0.0.0 --port 8000 --reload
