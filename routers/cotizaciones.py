"""routers/cotizaciones.py - Módulo independiente de Cotizaciones conectado a Ventas."""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

import prediction_engine
import security
from database import db_session
from models import MEDIOS_PAGO_VENTA
from routers.deps import base_ctx, redir, require_module, templates, to_float
from services import (
    BusinessError,
    anular_cotizacion,
    clientes_listado,
    convertir_cotizacion_a_pedido_hielo,
    convertir_cotizacion_a_venta,
    cotizaciones_listado,
    eliminar_cotizacion,
    minimos_por_producto,
    tarifas,
    zonas_entrega_listado,
)

router = APIRouter()


@router.get("/cotizaciones", response_class=HTMLResponse)
def cotizaciones_page(request: Request, estado_filtro: str = "TODAS"):
    with db_session() as conn:
        user = require_module(request, conn, "cotizaciones")
        clientes = clientes_listado(conn)
        fidelizacion = {c["id"]: prediction_engine.estado_fidelizacion(conn, c["id"]) for c in clientes}
        todas = cotizaciones_listado(conn, estado_filtro="TODAS")
        lista = cotizaciones_listado(conn, estado_filtro=estado_filtro)

        kpis = {
            "total": len(todas),
            "pendientes": sum(1 for q in todas if q["estado"] == "PENDIENTE"),
            "monto_pendiente": round(sum(float(q["total"] or 0) for q in todas if q["estado"] == "PENDIENTE"), 2),
            "convertidas": sum(1 for q in todas if q["estado"] == "CONVERTIDA"),
            "vencidas": sum(1 for q in todas if q.get("vencida")),
        }
        kpis["tasa_conversion"] = (
            round((kpis["convertidas"] / kpis["total"]) * 100, 1) if kpis["total"] else 0.0
        )

        ctx = base_ctx(request, "cotizaciones", "Cotizaciones Comerciales", conn, user)
        ctx.update({
            "clientes": clientes,
            "fidelizacion": fidelizacion,
            "tarifas": tarifas(conn),
            "cotizaciones": lista,
            "estado_filtro": (estado_filtro or "TODAS").upper(),
            "kpis": kpis,
            "zonas_entrega": zonas_entrega_listado(conn, solo_activos=True),
            "minimos_producto": minimos_por_producto(conn),
            "MEDIOS_PAGO_VENTA": MEDIOS_PAGO_VENTA,
        })
        return templates.TemplateResponse(request, "cotizaciones.html", ctx)


@router.post("/cotizaciones/{cot_id}/convertir-venta")
def post_convertir_cotizacion_venta(
    request: Request,
    cot_id: int,
    tipo_doc: str = Form("03"),
    medio_pago: str = Form("EFECTIVO"),
    monto_pagado: Optional[str] = Form(None),
    fecha_venta: Optional[str] = Form(None),
):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "cotizaciones")
            vid = convertir_cotizacion_a_venta(
                conn,
                cot_id=cot_id,
                tipo_doc=tipo_doc,
                medio_pago=medio_pago,
                monto_pagado=to_float(monto_pagado),
                fecha_venta=fecha_venta,
            )
            v = conn.execute("SELECT serie, numero, total FROM ventas WHERE id=?", (vid,)).fetchone()
            comp = f"{v['serie']}-{int(v['numero']):08d}"
            security.log_audit(
                conn, user, "cotizaciones", "CONVERTIR_VENTA", "cotizacion", cot_id,
                f"Convirtió cotización #{cot_id} en venta {comp} (S/ {v['total']:.2f})",
            )
        return redir("/cotizaciones", msg=f"Cotización convertida en venta {comp} (S/ {v['total']:.2f}). Ya aparece en el módulo de Ventas.")
    except BusinessError as e:
        return redir("/cotizaciones", err=str(e))


@router.post("/cotizaciones/{cot_id}/convertir-pedido")
def post_convertir_cotizacion_pedido(
    request: Request,
    cot_id: int,
    fecha_entrega: Optional[str] = Form(None),
    hora_entrega: str = Form(""),
    medio_pago: str = Form("EFECTIVO"),
    monto_pagado: Optional[str] = Form(None),
):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "cotizaciones")
            res = convertir_cotizacion_a_pedido_hielo(
                conn,
                cot_id=cot_id,
                fecha_entrega=fecha_entrega,
                hora_entrega=hora_entrega,
                medio_pago=medio_pago,
                monto_pagado=to_float(monto_pagado) if (monto_pagado not in (None, "")) else 0.0,
                creado_por=user.get("usuario", ""),
            )
            security.log_audit(
                conn, user, "cotizaciones", "CONVERTIR_PEDIDO", "cotizacion", cot_id,
                f"Convirtió cotización {res['codigo']} en {res['count']} pedido(s) programado(s) de hielo",
            )
        return redir(
            "/pedidos",
            msg=f"Cotización {res['codigo']} convertida en {res['count']} pedido(s) programado(s) (sin descontar stock físico hasta entregar).",
        )
    except BusinessError as e:
        return redir("/cotizaciones", err=str(e))


@router.post("/cotizaciones/{cot_id}/anular")
def post_anular_cotizacion_mod(request: Request, cot_id: int):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "cotizaciones")
            anular_cotizacion(conn, cot_id)
            security.log_audit(conn, user, "cotizaciones", "ANULAR", "cotizacion", cot_id, f"Anuló cotización #{cot_id}")
        return redir("/cotizaciones", msg="Cotización marcada como anulada.")
    except BusinessError as e:
        return redir("/cotizaciones", err=str(e))


@router.post("/cotizaciones/{cot_id}/eliminar")
def post_eliminar_cotizacion_mod(request: Request, cot_id: int):
    with db_session() as conn:
        user = require_module(request, conn, "cotizaciones")
        eliminar_cotizacion(conn, cot_id)
        security.log_audit(conn, user, "cotizaciones", "ELIMINAR", "cotizacion", cot_id, f"Eliminó cotización #{cot_id}")
    return redir("/cotizaciones", msg="Cotización eliminada.")
