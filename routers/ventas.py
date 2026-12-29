"""routers/ventas.py - Módulo 4: Ventas con Tarifario Escalonado, Cobranzas y Envases."""
from __future__ import annotations

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse

import prediction_engine
import security
from database import db_session, rows
from models import MEDIOS_PAGO_VENTA, VentaIn
from routers.deps import base_ctx, redir, require_module, safe_next_url, templates
from services import (
    BusinessError,
    actualizar_estado_portal_sunat,
    actualizar_venta,
    anular_venta,
    clientes_listado,
    cotizar_venta,
    crear_venta,
    flota_disponible,
    lineas_disponibles,
    movimiento_envase,
    registrar_cobro,
    tarifas,
    ventas_listado,
)

router = APIRouter()


@router.get("/ventas", response_class=HTMLResponse)
def ventas_page(request: Request, page: int = 1):
    with db_session() as conn:
        user = require_module(request, conn, "ventas")
        clientes = clientes_listado(conn)
        fidelizacion = {c["id"]: prediction_engine.estado_fidelizacion(conn, c["id"]) for c in clientes}
        ctx = base_ctx(request, "ventas", "Ventas, Tarifario y Envases", conn, user)
        row_disp = conn.execute("SELECT stock FROM items WHERE codigo='DISPV'").fetchone()
        ventas_all = ventas_listado(conn)
        per_page = 35
        total_ventas = len(ventas_all)
        total_pages = max(1, (total_ventas + per_page - 1) // per_page)
        page = max(1, min(page, total_pages))
        start = (page - 1) * per_page
        ventas_pagina = ventas_all[start : start + per_page]
        ctx.update({
            "clientes": clientes,
            "fidelizacion": fidelizacion,
            "ventas": ventas_all,
            "ventas_pagina": ventas_pagina,
            "page": page,
            "total_pages": total_pages,
            "total_ventas": total_ventas,
            "tarifas": tarifas(conn),
            "lotes_disp": lineas_disponibles(conn),
            "stock_disp_acc": row_disp[0] if row_disp else 0,
            "flota_bidon": flota_disponible(conn, "BIDON20"),
            "flota_disp": flota_disponible(conn, "DISPENSADOR"),
            "envases_mov": rows(conn.execute(
                "SELECT em.*, c.nombre AS cliente FROM envases_mov em JOIN clientes c ON c.id=em.cliente_id "
                "ORDER BY em.id DESC LIMIT 40"
            )),
            "MEDIOS_PAGO_VENTA": MEDIOS_PAGO_VENTA,
        })
        return templates.TemplateResponse(request, "ventas.html", ctx)


@router.post("/api/cotizar")
def api_cotizar(request: Request, payload: VentaIn):
    try:
        with db_session() as conn:
            require_module(request, conn, "ventas")
            cot = cotizar_venta(conn, payload, estricto=False)
            modo_cli = (payload.modo_cliente or "").strip().lower()
            fid = (
                prediction_engine.estado_fidelizacion(conn, payload.cliente_id, payload.fecha)
                if (payload.cliente_id and payload.cliente_id > 0 and not payload.es_cliente_nuevo and modo_cli not in ("varios", "nuevo"))
                else {}
            )
            return {**cot, "fidelizacion": fid}
    except BusinessError as e:
        raise HTTPException(400, str(e))


@router.post("/api/ventas")
def api_crear_venta(request: Request, payload: VentaIn):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "ventas")
            vid = crear_venta(conn, payload)
            v = conn.execute("SELECT serie, numero, total FROM ventas WHERE id=?", (vid,)).fetchone()
            comp = f"{v['serie']}-{v['numero']:08d}"
            security.log_audit(conn, user, "ventas", "CREAR", "venta", vid,
                               f"Emitió {comp} por S/ {v['total']:.2f}")
            return {"ok": True, "venta_id": vid, "comprobante": comp, "total": v["total"]}
    except BusinessError as e:
        raise HTTPException(400, str(e))


@router.put("/api/ventas/{venta_id}")
def api_editar_venta(request: Request, venta_id: int, payload: VentaIn):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "ventas")
            nuevo_id = actualizar_venta(conn, venta_id, payload)
            v = conn.execute("SELECT serie, numero, total FROM ventas WHERE id=?", (nuevo_id,)).fetchone()
            comp = f"{v['serie']}-{v['numero']:08d}"
            security.log_audit(conn, user, "ventas", "EDITAR", "venta", nuevo_id,
                               f"Editó comprobante {comp} (total S/ {v['total']:.2f})")
            return {"ok": True, "venta_id": nuevo_id, "comprobante": comp, "total": v["total"]}
    except BusinessError as e:
        raise HTTPException(400, str(e))


@router.post("/ventas/{venta_id}/anular")
def post_anular_venta(request: Request, venta_id: int):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "ventas")
            v = conn.execute("SELECT serie, numero FROM ventas WHERE id=?", (venta_id,)).fetchone()
            anular_venta(conn, venta_id)
            comp = f"{v['serie']}-{v['numero']:08d}" if v else str(venta_id)
            security.log_audit(conn, user, "ventas", "ELIMINAR", "venta", venta_id, f"Anuló comprobante {comp}")
        return redir("/ventas", msg="Comprobante anulado y stock restaurado.")
    except BusinessError as e:
        return redir("/ventas", err=str(e))


@router.post("/ventas/{venta_id}/sunat-portal")
def post_sunat_portal(
    request: Request,
    venta_id: int,
    estado: str = Form("EMITIDO_PORTAL"),
    nro_portal: str = Form(""),
    nota_credito: str = Form(""),
    next_url: str = Form("/ventas"),
):
    dest = safe_next_url(next_url, "/ventas")
    try:
        with db_session() as conn:
            user = require_module(request, conn, "ventas")
            actualizar_estado_portal_sunat(conn, venta_id, estado, nro_portal, nota_credito)
            security.log_audit(
                conn, user, "ventas", "PORTAL_SUNAT", "venta", venta_id,
                f"Estado Portal SUNAT -> {estado} ({nro_portal or '-'}) NC: {nota_credito or '-'}",
            )
        return redir(dest, msg=f"Estado Portal SUNAT actualizado a {estado}.")
    except BusinessError as e:
        return redir(dest, err=str(e))


@router.post("/ventas/{venta_id}/cobro")
def post_cobro(
    request: Request, venta_id: int, fecha: str = Form(...),
    monto: float = Form(...), medio: str = Form("EFECTIVO"), nro_operacion: str = Form(""),
    next_url: str = Form("/ventas"),
):
    dest = safe_next_url(next_url, "/ventas")
    try:
        with db_session() as conn:
            user = require_module(request, conn, "ventas")
            registrar_cobro(conn, venta_id, fecha, monto, medio, nro_operacion)
            security.log_audit(conn, user, "ventas", "COBRAR", "venta", venta_id,
                               f"Cobro S/ {monto:.2f} ({medio})")
        return redir(dest, msg="Cobranza registrada.")
    except BusinessError as e:
        return redir(dest, err=str(e))


@router.post("/envases/movimiento")
def post_envase_mov(
    request: Request, cliente_id: int = Form(...), fecha: str = Form(...),
    envase: str = Form("BIDON20"), tipo: str = Form("DEVOLUCION"),
    cantidad: int = Form(...), observaciones: str = Form(""),
):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "ventas")
            movimiento_envase(conn, {
                "cliente_id": cliente_id, "fecha": fecha, "envase": envase,
                "tipo": tipo, "cantidad": cantidad, "observaciones": observaciones,
            })
            security.log_audit(conn, user, "ventas", "CREAR", "envase", cliente_id,
                               f"{tipo} {cantidad}x {envase} cliente #{cliente_id}")
        return redir("/ventas", msg="Movimiento de envase registrado.")
    except BusinessError as e:
        return redir("/ventas", err=str(e))
