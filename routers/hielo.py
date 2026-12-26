"""routers/hielo.py - Módulo independiente de Negocio Hielo (1.5 kg y 3 kg).

Totalmente aislado de ventas, compras, flujo de caja y tributos de la empresa.
"""
from __future__ import annotations

from datetime import date
from typing import Optional

from fastapi import APIRouter, Form, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse

import security
from database import db_session
from models import CATEGORIAS_GASTO_HIELO, MEDIOS_PAGO_VENTA, PRODUCTOS_HIELO
from routers.deps import base_ctx, redir, require_module, templates, to_float
from services import (
    BusinessError,
    cobrar_venta_hielo,
    cotizar_hielo_rapido,
    crear_gasto_hielo,
    crear_venta_hielo,
    eliminar_gasto_hielo,
    eliminar_venta_hielo,
    resumen_hielo,
)

router = APIRouter()


def _periodo_valido(raw: Optional[str]) -> str:
    p = (raw or "").strip().upper()
    if p == "TODOS":
        return "TODOS"
    if len(p) == 7 and p[4] == "-" and p[:4].isdigit() and p[5:7].isdigit():
        mes = int(p[5:7])
        if 1 <= mes <= 12:
            return p
    hoy = date.today()
    return f"{hoy.year:04d}-{hoy.month:02d}"


@router.get("/hielo", response_class=HTMLResponse)
def hielo_page(request: Request, periodo: str = ""):
    per = _periodo_valido(periodo)
    with db_session() as conn:
        user = require_module(request, conn, "hielo")
        res = resumen_hielo(conn, per)
        ctx = base_ctx(request, "hielo", "Negocio Hielo (Caja Independiente)", conn, user)
        ctx.update({
            "periodo": per,
            "periodo_actual": date.today().strftime("%Y-%m"),
            "res": res,
            "PRODUCTOS_HIELO": PRODUCTOS_HIELO,
            "CATEGORIAS_GASTO_HIELO": CATEGORIAS_GASTO_HIELO,
            "MEDIOS_PAGO_HIELO": ["EFECTIVO", "YAPE_PLIN", "TRANSFERENCIA", "CREDITO"],
            "MEDIOS_PAGO_GASTO": ["EFECTIVO", "YAPE_PLIN", "TRANSFERENCIA", "TARJETA"],
            "MEDIOS_PAGO_VENTA": MEDIOS_PAGO_VENTA,
        })
        return templates.TemplateResponse(request, "hielo.html", ctx)


@router.get("/api/hielo/cotizar")
def api_hielo_cotizar(
    request: Request,
    producto: str = Query(...),
    cantidad: int = Query(..., ge=1),
):
    with db_session() as conn:
        require_module(request, conn, "hielo")
        try:
            data = cotizar_hielo_rapido(conn, producto, cantidad)
            return JSONResponse(data)
        except BusinessError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)


@router.post("/hielo/ventas")
def post_hielo_venta(
    request: Request,
    fecha: str = Form(...),
    producto: str = Form(...),
    cantidad: int = Form(...),
    precio_unit: str = Form(...),
    delivery_cobrado: str = Form("0"),
    bonificacion: Optional[str] = Form(None),
    cliente_nombre: str = Form("Cliente Varios"),
    telefono: str = Form(""),
    distrito: str = Form("Ancón"),
    medio_pago: str = Form("EFECTIVO"),
    pagado: Optional[str] = Form(None),
    observaciones: str = Form(""),
    periodo: str = Form(""),
):
    per = _periodo_valido(periodo or fecha[:7])
    try:
        with db_session() as conn:
            user = require_module(request, conn, "hielo")
            bono_val = int(bonificacion) if bonificacion not in (None, "") else None
            vid = crear_venta_hielo(
                conn,
                fecha=fecha,
                cliente_nombre=cliente_nombre,
                telefono=telefono,
                distrito=distrito,
                producto=producto,
                cantidad=cantidad,
                precio_unit=float(to_float(precio_unit) or 0.0),
                delivery_cobrado=float(to_float(delivery_cobrado) or 0.0),
                medio_pago=medio_pago,
                pagado=to_float(pagado),
                bonificacion=bono_val,
                observaciones=observaciones,
                creado_por=user.get("usuario", ""),
            )
            security.log_audit(
                conn, user, "hielo", "CREAR_VENTA_HIELO", "hielo_venta", vid,
                f"Venta hielo #{vid}: {cantidad}x {producto} ({cliente_nombre})",
            )
        return redir(f"/hielo?periodo={per}", msg="Venta de hielo registrada en caja independiente.")
    except (BusinessError, ValueError) as exc:
        return redir(f"/hielo?periodo={per}", err=str(exc))


@router.post("/hielo/ventas/{venta_id}/cobrar")
def post_hielo_cobrar(
    request: Request,
    venta_id: int,
    monto: str = Form(...),
    medio_pago: Optional[str] = Form(None),
    periodo: str = Form(""),
):
    per = _periodo_valido(periodo)
    try:
        with db_session() as conn:
            user = require_module(request, conn, "hielo")
            info = cobrar_venta_hielo(conn, venta_id, float(to_float(monto) or 0.0), medio_pago or None)
            security.log_audit(
                conn, user, "hielo", "COBRAR_VENTA_HIELO", "hielo_venta", venta_id,
                f"Cobro S/ {info['monto_aplicado']:.2f} en venta hielo #{venta_id} ({info['estado_pago']})",
            )
        return redir(f"/hielo?periodo={per}", msg=f"Cobro registrado (S/ {info['monto_aplicado']:.2f}). Estado: {info['estado_pago']}.")
    except (BusinessError, ValueError) as exc:
        return redir(f"/hielo?periodo={per}", err=str(exc))


@router.post("/hielo/ventas/{venta_id}/eliminar")
def post_hielo_venta_eliminar(
    request: Request,
    venta_id: int,
    periodo: str = Form(""),
):
    per = _periodo_valido(periodo)
    try:
        with db_session() as conn:
            user = require_module(request, conn, "hielo")
            eliminar_venta_hielo(conn, venta_id)
            security.log_audit(
                conn, user, "hielo", "ELIMINAR_VENTA_HIELO", "hielo_venta", venta_id,
                f"Eliminó venta de hielo #{venta_id}",
            )
        return redir(f"/hielo?periodo={per}", msg="Venta de hielo eliminada.")
    except BusinessError as exc:
        return redir(f"/hielo?periodo={per}", err=str(exc))


@router.post("/hielo/gastos")
def post_hielo_gasto(
    request: Request,
    fecha: str = Form(...),
    categoria: str = Form(...),
    descripcion: str = Form(...),
    monto: str = Form(...),
    proveedor: str = Form(""),
    medio_pago: str = Form("EFECTIVO"),
    observaciones: str = Form(""),
    periodo: str = Form(""),
):
    per = _periodo_valido(periodo or fecha[:7])
    try:
        with db_session() as conn:
            user = require_module(request, conn, "hielo")
            gid = crear_gasto_hielo(
                conn,
                fecha=fecha,
                categoria=categoria,
                descripcion=descripcion,
                monto=float(to_float(monto) or 0.0),
                proveedor=proveedor,
                medio_pago=medio_pago,
                observaciones=observaciones,
                creado_por=user.get("usuario", ""),
            )
            security.log_audit(
                conn, user, "hielo", "CREAR_GASTO_HIELO", "hielo_gasto", gid,
                f"Gasto hielo #{gid}: {categoria} - S/ {float(to_float(monto) or 0.0):.2f}",
            )
        return redir(f"/hielo?periodo={per}", msg="Gasto de hielo registrado en caja independiente.")
    except (BusinessError, ValueError) as exc:
        return redir(f"/hielo?periodo={per}", err=str(exc))


@router.post("/hielo/gastos/{gasto_id}/eliminar")
def post_hielo_gasto_eliminar(
    request: Request,
    gasto_id: int,
    periodo: str = Form(""),
):
    per = _periodo_valido(periodo)
    try:
        with db_session() as conn:
            user = require_module(request, conn, "hielo")
            eliminar_gasto_hielo(conn, gasto_id)
            security.log_audit(
                conn, user, "hielo", "ELIMINAR_GASTO_HIELO", "hielo_gasto", gasto_id,
                f"Eliminó gasto de hielo #{gasto_id}",
            )
        return redir(f"/hielo?periodo={per}", msg="Gasto de hielo eliminado.")
    except BusinessError as exc:
        return redir(f"/hielo?periodo={per}", err=str(exc))
