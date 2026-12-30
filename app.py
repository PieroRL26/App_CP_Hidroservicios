"""
app.py - Punto de entrada FastAPI modularizado (v2.0) para ACQUA Nova ERP.

Registra los 8 módulos mediante `APIRouter` en `routers/` y endurece cabeceras HTTP,
CSRF, OpenAPI (desactivado en producción) y TrustedHostMiddleware.
"""
from __future__ import annotations

import asyncio
import os
import secrets
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

import backup_cloud
import security
import seed
from database import PROMOS_DIR, db_session, get_config, init_db
from models import APP_VERSION
from routers import activos, admin, backups, comprobantes, cotizaciones, crm, dashboard, finanzas, hielo, produccion, productos, tributario, ventas
from routers.deps import AuthRequiredRedirect, templates, verify_csrf

BASE_DIR = Path(__file__).resolve().parent
_IS_PROD = security.is_production()


async def _auto_backup_loop() -> None:
    """Ejecuta verificación periódica de auto-backup local y en Google Drive cada 30 min."""
    while True:
        await asyncio.sleep(1800)
        try:
            await asyncio.to_thread(backup_cloud.ejecutar_auto_backup_programado)
        except Exception:
            pass


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    erp_env = os.environ.get("ERP_ENV", "development").strip().lower()
    auto_seed_raw = os.environ.get("ERP_AUTO_SEED")
    should_seed = (auto_seed_raw == "1") if auto_seed_raw is not None else (erp_env != "production")
    if should_seed:
        seed.seed_data()
    if os.environ.get("ERP_DISABLE_BG_TASKS") != "1":
        try:
            backup_cloud.ejecutar_auto_backup_programado()
        except Exception:
            pass
    bg_task = None
    if os.environ.get("ERP_DISABLE_BG_TASKS") != "1":
        bg_task = asyncio.create_task(_auto_backup_loop())
    try:
        yield
    finally:
        if bg_task is not None:
            bg_task.cancel()
            try:
                await bg_task
            except asyncio.CancelledError:
                pass


app = FastAPI(
    title=f"ACQUA Nova ERP v{APP_VERSION} · Planta Agua 300 LPH",
    version=APP_VERSION,
    lifespan=lifespan,
    docs_url=None if _IS_PROD else "/docs",
    redoc_url=None if _IS_PROD else "/redoc",
    openapi_url=None if _IS_PROD else "/openapi.json",
    dependencies=[Depends(verify_csrf)],
)
app.add_middleware(GZipMiddleware, minimum_size=1000)

_trusted_hosts_env = os.environ.get("ERP_TRUSTED_HOSTS", "").strip()
if _trusted_hosts_env:
    _hosts = [h.strip() for h in _trusted_hosts_env.split(",") if h.strip()]
    if _hosts:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=_hosts)


@app.middleware("http")
async def security_headers_and_csrf_cookie(request: Request, call_next):
    csrf_cookie = request.cookies.get(security.CSRF_COOKIE)
    new_csrf = False
    if not csrf_cookie or len(csrf_cookie) < 32:
        csrf_cookie = secrets.token_hex(32)
        new_csrf = True
    request.state.csrf_token = csrf_cookie

    response = await call_next(request)

    is_https = (
        request.url.scheme == "https"
        or (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower() == "https"
    )
    if new_csrf:
        response.set_cookie(
            security.CSRF_COOKIE,
            csrf_cookie,
            httponly=False,
            samesite="lax",
            secure=(security.is_production() or is_https),
            path="/",
        )

    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault(
        "Permissions-Policy",
        "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
    )
    if is_https:
        response.headers.setdefault(
            "Strict-Transport-Security",
            "max-age=31536000; includeSubDomains",
        )

    path = request.url.path
    if path.startswith("/static/promos/"):
        response.headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
        if path.lower().endswith(".pdf"):
            response.headers["Content-Disposition"] = "attachment"
    elif path.startswith("/static/"):
        response.headers.setdefault("Cache-Control", "public, max-age=604800")
    else:
        response.headers.setdefault("Cache-Control", "no-store")
        has_local_tw = (BASE_DIR / "static" / "tailwind.min.css").is_file()
        script_src = (
            "'self' 'unsafe-inline' https://cdn.jsdelivr.net"
            if has_local_tw
            else "'self' 'unsafe-inline' https://cdn.tailwindcss.com https://cdn.jsdelivr.net"
        )
        style_src = "'self' 'unsafe-inline'" if has_local_tw else "'self' 'unsafe-inline' https://cdn.jsdelivr.net"
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; "
            f"script-src {script_src}; "
            f"style-src {style_src}; "
            "img-src 'self' data: blob:; "
            "font-src 'self' data:; "
            "connect-src 'self'; "
            "object-src 'none'; "
            "base-uri 'self'; "
            "frame-ancestors 'none'; "
            "form-action 'self'",
        )

    return response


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
    cotizaciones.router,
    hielo.router,
    comprobantes.router,
    crm.router,
    finanzas.router,
    tributario.router,
    backups.router,
    admin.router,
):
    app.include_router(mod_router)
