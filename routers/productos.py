"""routers/productos.py - Gestor independiente de Productos, Tarifas Escalonadas, Bonificaciones y Catálogos."""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

import security
from database import db_session
from routers.deps import base_ctx, redir, require_module, templates
from services import (
    BusinessError,
    agregar_catalogo,
    eliminar_producto,
    eliminar_tarifa,
    guardar_producto,
    guardar_tarifa,
    productos_map,
    tarifas,
)

router = APIRouter()


class CatalogoIn(BaseModel):
    tipo: str
    valor: str


@router.get("/productos", response_class=HTMLResponse)
def productos_page(request: Request):
    with db_session() as conn:
        user = require_module(request, conn, "productos")
        ctx = base_ctx(request, "productos", "Productos, Tarifas y Bonificaciones", conn, user)
        prods = productos_map(conn, solo_activos=True)
        ctx.update({
            "productos_lista": list(prods.values()),
            "tarifas_lista": tarifas(conn),
        })
        return templates.TemplateResponse(request, "productos.html", ctx)


@router.post("/productos/guardar")
def post_guardar_producto(
    request: Request,
    codigo: str = Form(...),
    nombre: str = Form(...),
    litros: float = Form(0.0),
    producible: Optional[str] = Form(None),
    cuenta_bidones: Optional[str] = Form(None),
    requiere_lote: Optional[str] = Form(None),
    orden: int = Form(50),
):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "productos")
            cod = guardar_producto(conn, {
                "codigo": codigo, "nombre": nombre, "litros": litros,
                "producible": bool(producible), "cuenta_bidones": bool(cuenta_bidones),
                "requiere_lote": bool(requiere_lote), "orden": orden,
            })
            security.log_audit(conn, user, "productos", "GUARDAR", "producto", cod,
                               f"Guardó producto {cod} - {nombre}")
        return redir("/productos", msg=f"Producto {cod} guardado.")
    except BusinessError as e:
        return redir("/productos", err=str(e))


@router.post("/productos/{codigo}/eliminar")
def post_eliminar_producto(request: Request, codigo: str):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "productos")
            res = eliminar_producto(conn, codigo)
            security.log_audit(conn, user, "productos", "ELIMINAR", "producto", codigo,
                               f"Producto {codigo} {res}")
        return redir("/productos", msg=f"Producto {codigo} {res}.")
    except BusinessError as e:
        return redir("/productos", err=str(e))


@router.post("/productos/tarifa")
def post_guardar_tarifa(
    request: Request,
    tarifa_id: Optional[str] = Form(None),
    producto: str = Form(...),
    min_qty: int = Form(...),
    max_qty: Optional[str] = Form(None),
    precio: float = Form(...),
    bonificacion_unidades: int = Form(0),
    bonificacion_producto: str = Form(""),
):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "productos")
            tid = guardar_tarifa(conn, {
                "producto": producto, "min_qty": min_qty, "max_qty": max_qty,
                "precio": precio, "bonificacion_unidades": bonificacion_unidades,
                "bonificacion_producto": bonificacion_producto,
            }, tarifa_id=int(tarifa_id) if tarifa_id else None)
            security.log_audit(conn, user, "productos", "EDITAR" if tarifa_id else "CREAR",
                               "tarifa", tid, f"Tarifa {producto} ({min_qty}-{max_qty or '∞'}) S/ {precio:.2f} + {bonificacion_unidades} bono")
        return redir("/productos", msg="Tarifa y bonificación guardadas.")
    except BusinessError as e:
        return redir("/productos", err=str(e))


@router.post("/productos/tarifa/{tarifa_id}/eliminar")
def post_eliminar_tarifa(request: Request, tarifa_id: int):
    with db_session() as conn:
        user = require_module(request, conn, "productos")
        eliminar_tarifa(conn, tarifa_id)
        security.log_audit(conn, user, "productos", "ELIMINAR", "tarifa", tarifa_id, f"Eliminó tramo tarifa #{tarifa_id}")
    return redir("/productos", msg="Tramo de tarifa eliminado.")


@router.post("/api/catalogos")
def api_agregar_catalogo(request: Request, payload: CatalogoIn):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "dashboard")
            val = agregar_catalogo(conn, payload.tipo, payload.valor)
            security.log_audit(conn, user, "configuracion", "CREAR", "catalogo", payload.tipo,
                               f"Agregó '{val}' a {payload.tipo}")
            return {"ok": True, "tipo": payload.tipo.upper(), "valor": val}
    except BusinessError as e:
        raise HTTPException(400, str(e))
