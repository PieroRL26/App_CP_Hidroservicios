"""routers/deps.py - Dependencias compartidas, contexto Jinja2, autenticación y RBAC."""
from __future__ import annotations

import re
import uuid
from datetime import date
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import quote_plus

from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

import security
from database import get_config
from models import APP_VERSION, TURNOS, ZONAS
from services import (
    alertas_sistema,
    minimos_por_producto,
    obtener_catalogo,
    productos_map,
    zonas_entrega_listado,
)

BASE_DIR = Path(__file__).resolve().parent.parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


class AuthRequiredRedirect(Exception):
    """Excepción interceptada en app.py para redirigir a /login."""


def redir(path: str, msg: str = "", err: str = "") -> RedirectResponse:
    params = []
    if msg:
        params.append(f"msg={quote_plus(msg)}")
    if err:
        params.append(f"err={quote_plus(err)}")
    qs = ("?" + "&".join(params)) if params else ""
    return RedirectResponse(url=f"{path}{qs}", status_code=303)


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
            "SELECT id, usuario, nombre, rol, activo FROM usuarios WHERE id=?",
            (sess["id"],),
        ).fetchone()
        if row and row["activo"]:
            return dict(row)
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


def base_ctx(request: Request, nav: str, title: str, conn, user: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    cfg = get_config(conn)
    alertas = alertas_sistema(conn)
    u = user or get_current_user(request, conn) or {"usuario": "invitado", "nombre": "Invitado", "rol": "VENTAS"}
    zonas_ent = zonas_entrega_listado(conn, solo_activos=True)
    zonas_cat: list[str] = []
    for z in [x["distrito"] for x in zonas_ent] + obtener_catalogo(conn, "ZONA", ZONAS):
        if z and z not in zonas_cat:
            zonas_cat.append(z)
    return {
        "request": request,
        "nav": nav,
        "title": title,
        "APP_VERSION": APP_VERSION,
        "cfg": cfg,
        "hoy": date.today().isoformat(),
        "alertas": alertas,
        "user": u,
        "can": lambda mod: security.can_access(u.get("rol", ""), mod),
        "msg": request.query_params.get("msg", ""),
        "err": request.query_params.get("err", ""),
        "PRODUCTOS": productos_map(conn),
        "PRODUCTOS_ACTIVOS": productos_map(conn, solo_activos=True),
        "ZONAS": zonas_cat,
        "ZONAS_ENTREGA": zonas_ent,
        "MINIMOS_PRODUCTO": minimos_por_producto(conn),
        "TURNOS": obtener_catalogo(conn, "TURNO", TURNOS),
        "TIPOS_INSUMO": obtener_catalogo(conn, "TIPO_INSUMO", ["ENVASE", "QUIMICO", "REPUESTO", "MERCADERIA"]),
        "UNIDADES_INSUMO": obtener_catalogo(conn, "UNIDAD_INSUMO", ["und", "L", "gal", "kg", "m"]),
    }
