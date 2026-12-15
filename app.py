"""
app.py - Punto de entrada FastAPI modularizado (v2.0) para ACQUA Nova ERP.

Registra los 8 módulos mediante `APIRouter` en `routers/`:
  * dashboard, produccion (Prod/Inv/Calidad), activos, ventas, crm (Clientes/Radar/Logística/WhatsApp),
    finanzas (Compras/Capital/Préstamos/Personal/Docs), tributario (SUNAT TXT/Excel), admin (Login/Config/Audit/Backups).
"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

import seed
from database import PROMOS_DIR, db_session, get_config, init_db, verificar_auto_backup
from models import APP_VERSION
from routers import activos, admin, backups, comprobantes, crm, dashboard, finanzas, produccion, productos, tributario, ventas
from routers.deps import AuthRequiredRedirect, templates

BASE_DIR = Path(__file__).resolve().parent


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    erp_env = os.environ.get("ERP_ENV", "development").strip().lower()
    auto_seed_raw = os.environ.get("ERP_AUTO_SEED")
    should_seed = (auto_seed_raw == "1") if auto_seed_raw is not None else (erp_env != "production")
    if should_seed:
        seed.seed_data()
    verificar_auto_backup()
    yield


app = FastAPI(title=f"ACQUA Nova ERP v{APP_VERSION} · Planta Agua 300 LPH", version=APP_VERSION, lifespan=lifespan)
PROMOS_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")


@app.exception_handler(AuthRequiredRedirect)
async def _auth_redirect_handler(request: Request, _exc: AuthRequiredRedirect):
    return RedirectResponse(url="/login", status_code=303)


@app.exception_handler(HTTPException)
async def _http_exception_handler(request: Request, exc: HTTPException):
    if exc.status_code == 403 and not request.url.path.startswith("/api/"):
        with db_session() as conn:
            cfg = get_config(conn)
        return templates.TemplateResponse(
            request,
            "error_403.html",
            {"request": request, "cfg": cfg, "detail": exc.detail, "title": "Acceso Restringido"},
            status_code=403,
        )
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


for mod_router in (
    dashboard.router,
    produccion.router,
    activos.router,
    productos.router,
    ventas.router,
    comprobantes.router,
    crm.router,
    finanzas.router,
    tributario.router,
    backups.router,
    admin.router,
):
    app.include_router(mod_router)
