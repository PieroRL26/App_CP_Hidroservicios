@echo off
setlocal
cd /d "%~dp0"
echo ====================================================================
echo   ACQUA Nova ERP - Planta Embotelladora 300 LPH (Ancon, Lima RMT)
echo ====================================================================
echo.

where python >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python 3 no esta instalado o no figura en el PATH.
    pause
    exit /b 1
)

if not exist ".venv_erp\Scripts\python.exe" (
    echo [1/3] Creando entorno virtual .venv_erp ...
    python -m venv .venv_erp
)

echo [2/3] Instalando dependencias desde requirements.txt ...
".venv_erp\Scripts\python.exe" -m pip install --upgrade pip -q
".venv_erp\Scripts\pip.exe" install -r requirements.txt -q

if not exist "erp_acqua.db" (
    echo [2.5/3] Inicializando base de datos con datos demo ...
    ".venv_erp\Scripts\python.exe" seed.py
)

echo [3/3] Iniciando servidor en http://127.0.0.1:8000 ...
start "" http://127.0.0.1:8000
".venv_erp\Scripts\uvicorn.exe" app:app --host 127.0.0.1 --port 8000 --reload
pause
