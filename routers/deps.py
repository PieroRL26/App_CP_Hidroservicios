"""routers/deps.py - Dependencias compartidas, contexto Jinja2, autenticación, CSRF y RBAC."""
from __future__ import annotations

import hmac
import os
import re
import uuid
from datetime import date
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import quote_plus, urlparse

from fastapi import HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

import security
from database import get_config, rows
from models import (
    APP_VERSION, CATEGORIAS_GASTO_HIELO, CATEGORIAS_GASTO_HIELO_GRUPOS, CATEGORIAS_PRODUCTO,
    CATEGORIAS_PRODUCTO_MAP, GRUPOS_EGRESO, GRUPOS_EGRESO_MAP, ORIGENES_PRODUCTO,
    SUBCATEGORIAS_QUIMICOS, TIPOS_ADQ_EQUIPO, TIPOS_EQUIPO_HIELO, TURNOS,
    TIPOS_MOV_HIELO, UBICACIONES_HIELO, UNIDADES_PRODUCTO, ZONAS,
)
from pdf_docs import codigo_nota_pedido_hielo, metodos_pago_lineas
from services import (
    alertas_sistema,
    estado_sync_web,
    listar_maquinas_hielo,
    minimos_por_producto,
    obtener_catalogo,
    productos_map,
    productos_paralelos_map,
    zonas_entrega_listado,
)

BASE_DIR = Path(__file__).resolve().parent.parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


def has_compiled_css() -> bool:
    return (BASE_DIR / "static" / "tailwind.min.css").is_file()


templates.env.globals["has_compiled_css"] = has_compiled_css
templates.env.globals["APP_VERSION"] = APP_VERSION
templates.env.globals["codigo_nota_pedido_hielo"] = codigo_nota_pedido_hielo
templates.env.globals["metodos_pago_lineas"] = metodos_pago_lineas

_SAFE_MIME_BY_EXT = {
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


class AuthRequiredRedirect(Exception):
    """Excepción interceptada en app.py para redirigir a /login."""


def is_csrf_enabled() -> bool:
    raw = os.environ.get("ERP_CSRF_ENABLED")
    if raw is not None:
        return raw.strip() in ("1", "true", "True", "yes")
    return security.is_production()


async def verify_csrf(request: Request) -> None:
    """Valida protección CSRF (Double-Submit Cookie + Origin/Referer) en mutaciones."""
    if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
        return
    if not is_csrf_enabled():
        return

    # 1. Validación estricta de Origin/Referer si están presentes
    req_host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip().lower()
    origin = request.headers.get("origin")
    referer = request.headers.get("referer")
    if origin:
        origin_host = urlparse(origin).netloc.lower()
        if req_host and origin_host and origin_host != req_host:
            raise HTTPException(status_code=403, detail="Origen de petición no autorizado (CSRF).")
    elif referer:
        ref_host = urlparse(referer).netloc.lower()
        if req_host and ref_host and ref_host != req_host:
            raise HTTPException(status_code=403, detail="Referer de petición no autorizado (CSRF).")

    # 2. Double-submit token (header X-CSRF-Token o campo _csrf_token del form)
    cookie_token = request.cookies.get(security.CSRF_COOKIE) or ""
    sent_token = request.headers.get("x-csrf-token") or ""
    if not sent_token:
        ctype = (request.headers.get("content-type") or "").lower()
        if "application/x-www-form-urlencoded" in ctype or "multipart/form-data" in ctype:
            form = await request.form()
            val = form.get("_csrf_token")
            if isinstance(val, str):
                sent_token = val
    if not cookie_token or not sent_token or not hmac.compare_digest(cookie_token, sent_token):
        raise HTTPException(status_code=403, detail="Token CSRF inválido o faltante. Recarga la página e inténtalo nuevamente.")


def redir(path: str, msg: str = "", err: str = "") -> RedirectResponse:
    params = []
    if msg:
        params.append(f"msg={quote_plus(msg)}")
    if err:
        params.append(f"err={quote_plus(err)}")
    if not params:
        return RedirectResponse(url=path, status_code=303)
    base, frag = (path.split("#", 1) + [""])[:2]
    sep = "&" if "?" in base else "?"
    url = f"{base}{sep}{'&'.join(params)}"
    if frag:
        url = f"{url}#{frag}"
    return RedirectResponse(url=url, status_code=303)


def safe_next_url(next_url: str, fallback: str = "/clientes") -> str:
    raw = (next_url or "").strip()
    if not raw or not raw.startswith("/") or raw.startswith("//"):
        return fallback
    parsed = urlparse(raw)
    if parsed.scheme or parsed.netloc:
        return fallback
    return raw


async def read_upload_limited(archivo: UploadFile, max_bytes: int, chunk_size: int = 65536) -> bytes:
    """Lee un UploadFile por bloques abortando con HTTP 413 antes de saturar la RAM."""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await archivo.read(chunk_size)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            mb = max_bytes / (1024 * 1024)
            raise HTTPException(status_code=413, detail=f"El archivo supera el tamaño máximo permitido ({mb:.0f} MB).")
        chunks.append(chunk)
    return b"".join(chunks)


def validate_file_magic(data: bytes, ext: str) -> str:
    """Verifica firma binaria real (magic bytes) y devuelve el MIME seguro por extensión."""
    ext_low = (ext or "").lower()
    if ext_low not in _SAFE_MIME_BY_EXT:
        raise ValueError("Extensión de archivo no permitida.")
    ok = False
    if ext_low == ".pdf":
        ok = data.startswith(b"%PDF-")
    elif ext_low == ".png":
        ok = data.startswith(b"\x89PNG\r\n\x1a\n")
    elif ext_low in (".jpg", ".jpeg"):
        ok = data.startswith(b"\xff\xd8\xff")
    elif ext_low == ".webp":
        ok = len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    elif ext_low == ".gif":
        ok = data.startswith((b"GIF87a", b"GIF89a"))
    if not ok:
        raise ValueError("El contenido del archivo no coincide con su formato declarado.")
    return _SAFE_MIME_BY_EXT[ext_low]


def safe_mime_for_filename(filename: str) -> str:
    ext = Path(filename or "").suffix.lower()
    return _SAFE_MIME_BY_EXT.get(ext, "application/octet-stream")


def to_float(val: Any) -> Optional[float]:
    if val is None:
        return None
    s = str(val).strip()
    return None if s == "" else float(s)


def sanitize_filename(name: str, fallback: str = "archivo") -> str:
    clean = re.sub(r"[^a-zA-Z0-9._-]", "_", Path(name or fallback).name)
    return f"{uuid.uuid4().hex[:10]}_{clean[-60:]}"


def get_current_user(request: Request, conn) -> Optional[Dict[str, Any]]:
    token = request.cookies.get(security.SESSION_COOKIE)
    sess = security.unsign_session(conn, token)
    if sess and sess.get("id"):
        row = conn.execute(
            "SELECT id, usuario, nombre, rol, activo, COALESCE(session_version, 1) AS session_version "
            "FROM usuarios WHERE id=?",
            (sess["id"],),
        ).fetchone()
        if row and row["activo"]:
            if int(sess.get("sv") or 0) == int(row["session_version"] or 1):
                return dict(row)
    # En producción: SIEMPRE fail-closed (prohibido bypass local anónimo)
    if security.is_production():
        return None
    cfg = get_config(conn)
    if cfg.get("auth_requerida") == "1":
        return None
    return {"id": 0, "usuario": "admin", "nombre": "Administrador Local", "rol": "ADMIN", "local_bypass": True}


def require_module(request: Request, conn, modulo: str) -> Dict[str, Any]:
    user = get_current_user(request, conn)
    if not user:
        if request.url.path.startswith("/api/"):
            raise HTTPException(status_code=401, detail="Sesión requerida.")
        raise AuthRequiredRedirect()
    if not security.can_access(user["rol"], modulo):
        raise HTTPException(
            status_code=403,
            detail=f"El rol '{user['rol']}' no tiene permiso para acceder al módulo '{modulo}'.",
        )
    return user


def base_ctx(
    request: Request,
    nav: str,
    title: str,
    conn,
    user: Optional[Dict[str, Any]] = None,
    radar_data: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    cfg = get_config(conn)
    u = user or get_current_user(request, conn) or {"usuario": "invitado", "nombre": "Invitado", "rol": "VENTAS"}
    alertas = [] if (u.get("rol") or "").upper() == "REPARTIDOR" else alertas_sistema(conn, radar_data=radar_data)
    zonas_ent = zonas_entrega_listado(conn, solo_activos=True)
    zonas_cat: list[str] = []
    for z in [x["distrito"] for x in zonas_ent] + obtener_catalogo(conn, "ZONA", ZONAS):
        if z and z not in zonas_cat:
            zonas_cat.append(z)
    prods_all = productos_map(conn)
    prods_activos = {k: v for k, v in prods_all.items() if v.get("activo")}
    es_repartidor = (u.get("rol") or "").upper() == "REPARTIDOR"
    hs_productos: list = []
    hs_maquinas: list = []
    gu_items: list = []
    if not es_repartidor:
        hs_productos = [
            {
                "codigo": c,
                "nombre": p.get("nombre") or c,
                "sku": p.get("sku") or c,
                "unidad": p.get("unidad") or "bol.",
                "categoria": p.get("categoria") or "HIELO",
            }
            for c, p in productos_paralelos_map(conn).items()
        ]
        hs_maquinas = [{"id": m["id"], "nombre": m["nombre"]} for m in listar_maquinas_hielo(conn)]
        gu_items = rows(conn.execute(
            "SELECT id, codigo, nombre, unidad, tipo FROM items "
            "WHERE COALESCE(activo,1)=1 ORDER BY CASE WHEN tipo='EMPAQUE_HIELO' THEN 0 ELSE 1 END, nombre"
        ))
    csrf_token = getattr(request.state, "csrf_token", "") or request.cookies.get(security.CSRF_COOKIE, "")
    return {
        "request": request,
        "nav": nav,
        "title": title,
        "APP_VERSION": APP_VERSION,
        "cfg": cfg,
        "hoy": date.today().isoformat(),
        "alertas": alertas,
        "user": u,
        "csrf_token": csrf_token,
        "can": lambda mod: security.can_access(u.get("rol", ""), mod),
        "msg": request.query_params.get("msg", ""),
        "err": request.query_params.get("err", ""),
        "PRODUCTOS": prods_all,
        "PRODUCTOS_ACTIVOS": prods_activos,
        "CATEGORIAS_PRODUCTO": CATEGORIAS_PRODUCTO,
        "CATEGORIAS_PRODUCTO_MAP": CATEGORIAS_PRODUCTO_MAP,
        "ORIGENES_PRODUCTO": ORIGENES_PRODUCTO,
        "SUBCATEGORIAS_QUIMICOS": SUBCATEGORIAS_QUIMICOS,
        "UBICACIONES_HIELO": UBICACIONES_HIELO,
        "HS_TIPOS": list(TIPOS_MOV_HIELO),
        "HS_PRODUCTOS": hs_productos,
        "HS_MAQUINAS": hs_maquinas,
        "GU_CATEGORIAS": list(CATEGORIAS_GASTO_HIELO),
        "GU_CATEGORIAS_GRUPOS": CATEGORIAS_GASTO_HIELO_GRUPOS,
        "GRUPOS_EGRESO": GRUPOS_EGRESO,
        "GRUPOS_EGRESO_MAP": GRUPOS_EGRESO_MAP,
        "GU_MEDIOS": ["EFECTIVO", "YAPE", "PLIN", "TRANSFERENCIA", "TARJETA"],
        "GU_ITEMS": gu_items,
        "TIPOS_EQUIPO_HIELO": TIPOS_EQUIPO_HIELO,
        "TIPOS_ADQ_EQUIPO": TIPOS_ADQ_EQUIPO,
        "UNIDADES_PRODUCTO": UNIDADES_PRODUCTO,
        "modo_operacion": (cfg.get("modo_operacion") or "PREOPERATIVO").strip().upper(),
        "lineas_activas": {
            "hielo": cfg.get("linea_hielo_activa", "1") == "1",
            "agua_reventa": cfg.get("linea_agua_reventa_activa", "1") == "1",
            "planta_agua": cfg.get("linea_planta_agua_activa", "0") == "1",
            "quimicos": cfg.get("linea_quimicos_activa", "0") == "1",
            "servicios": cfg.get("linea_servicios_activa", "0") == "1",
        },
        "web_sync": estado_sync_web(conn),
        "ZONAS": zonas_cat,
        "ZONAS_ENTREGA": zonas_ent,
        "MINIMOS_PRODUCTO": minimos_por_producto(conn),
        "TURNOS": obtener_catalogo(conn, "TURNO", TURNOS),
        "TIPOS_INSUMO": obtener_catalogo(conn, "TIPO_INSUMO", ["ENVASE", "EMPAQUE_HIELO", "QUIMICO", "REPUESTO", "MERCADERIA"]),
        "UNIDADES_INSUMO": obtener_catalogo(conn, "UNIDAD_INSUMO", ["und", "L", "gal", "kg", "m"]),
    }
