"""routers/hielo.py - Módulo independiente de Negocio Hielo (1.5 kg y 3 kg).

Totalmente aislado de ventas, compras, flujo de caja y tributos de la empresa.
Incluye:
  - Ventas (con DNI y ubicación Google Maps opcionales, edición y eliminación)
  - Gastos (categorías ampliadas terminando en 'Otros', edición y eliminación)
  - Kardex / almacenamiento simple de hielo listo para vender (100% independiente)
"""
from __future__ import annotations

from datetime import date
from typing import Optional

from fastapi import APIRouter, Form, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse

import security
from database import db_session
from models import CATEGORIAS_GASTO_HIELO, MEDIOS_PAGO_VENTA, PRODUCTOS_HIELO, TIPOS_MOV_HIELO
from routers.deps import base_ctx, redir, require_module, templates, to_float
from services import (
    BusinessError,
    actualizar_gasto_hielo,
    actualizar_mov_stock_hielo,
    actualizar_venta_hielo,
    analizar_notas_kardex_hielo,
    cambiar_modulo_paralelo,
    clientes_listado,
    cobrar_venta_hielo,
    cotizar_hielo_rapido,
    crear_gasto_hielo,
    crear_mov_stock_hielo,
    crear_venta_hielo,
    eliminar_gasto_hielo,
    eliminar_mov_stock_hielo,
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
@router.get("/gestion-paralela", response_class=HTMLResponse)
def hielo_page(request: Request, periodo: str = ""):
    per = _periodo_valido(periodo)
    with db_session() as conn:
        user = require_module(request, conn, "hielo")
        res = resumen_hielo(conn, per)
        ctx = base_ctx(request, "hielo", "Gestión Paralela · Hielo y Otros (Sin Finanzas)", conn, user)
        ctx.update({
            "periodo": per,
            "periodo_actual": date.today().strftime("%Y-%m"),
            "res": res,
            "clientes": clientes_listado(conn),
            "productos_paralelos": res.get("productos_paralelos", []),
            "productos_habilitables": res.get("productos_habilitables", []),
            "PRODUCTOS_HIELO": PRODUCTOS_HIELO,
            "CATEGORIAS_GASTO_HIELO": CATEGORIAS_GASTO_HIELO,
            "TIPOS_MOV_HIELO": TIPOS_MOV_HIELO,
            "MEDIOS_PAGO_HIELO": ["EFECTIVO", "YAPE_PLIN", "TRANSFERENCIA", "CREDITO"],
            "MEDIOS_PAGO_GASTO": ["EFECTIVO", "YAPE_PLIN", "TRANSFERENCIA", "TARJETA"],
            "MEDIOS_PAGO_VENTA": MEDIOS_PAGO_VENTA,
        })
        return templates.TemplateResponse(request, "hielo.html", ctx)


@router.post("/hielo/productos/habilitar")
def post_hielo_habilitar_producto(request: Request, codigo: str = Form(...), periodo: str = Form("")):
    per = _periodo_valido(periodo)
    try:
        with db_session() as conn:
            user = require_module(request, conn, "hielo")
            cod = (codigo or "").strip().upper()
            cambiar_modulo_paralelo(conn, cod, True)
            security.log_audit(conn, user, "hielo", "HABILITAR_PRODUCTO_PARALELO", "producto", cod,
                               f"Habilitó {cod} en Gestión Paralela (sin Finanzas)")
        return redir(f"/hielo?periodo={per}", msg=f"Producto {cod} habilitado en Gestión Paralela (aislado de Finanzas).")
    except BusinessError as exc:
        return redir(f"/hielo?periodo={per}", err=str(exc))


@router.post("/hielo/productos/{codigo}/deshabilitar")
def post_hielo_deshabilitar_producto(request: Request, codigo: str, periodo: str = Form("")):
    per = _periodo_valido(periodo)
    try:
        with db_session() as conn:
            user = require_module(request, conn, "hielo")
            cod = (codigo or "").strip().upper()
            cambiar_modulo_paralelo(conn, cod, False)
            security.log_audit(conn, user, "hielo", "DESHABILITAR_PRODUCTO_PARALELO", "producto", cod,
                               f"Retiró {cod} de Gestión Paralela")
        return redir(f"/hielo?periodo={per}", msg=f"Producto {cod} retirado de Gestión Paralela.")
    except BusinessError as exc:
        return redir(f"/hielo?periodo={per}", err=str(exc))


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
    cliente_nombre: str = Form("Clientes varios"),
    cliente_id: Optional[str] = Form(None),
    modo_cliente: str = Form(""),
    dni: str = Form(""),
    telefono: str = Form(""),
    distrito: str = Form("Ancón"),
    ubicacion_maps: str = Form(""),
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
            cid_val = int(cliente_id) if (cliente_id and str(cliente_id).strip().isdigit()) else None
            vid = crear_venta_hielo(
                conn,
                fecha=fecha,
                cliente_nombre=cliente_nombre,
                cliente_id=cid_val,
                modo_cliente=modo_cliente,
                dni=dni,
                telefono=telefono,
                distrito=distrito,
                ubicacion_maps=ubicacion_maps,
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
        return redir(f"/hielo?periodo={per}", msg="Venta de hielo registrada, cliente sincronizado y descontada del Kardex.")
    except (BusinessError, ValueError) as exc:
        return redir(f"/hielo?periodo={per}", err=str(exc))


@router.post("/hielo/ventas/{venta_id}/editar")
def post_hielo_venta_editar(
    request: Request,
    venta_id: int,
    fecha: str = Form(...),
    producto: str = Form(...),
    cantidad: int = Form(...),
    precio_unit: str = Form(...),
    delivery_cobrado: str = Form("0"),
    bonificacion: str = Form("0"),
    cliente_nombre: str = Form("Clientes varios"),
    cliente_id: Optional[str] = Form(None),
    modo_cliente: str = Form(""),
    dni: str = Form(""),
    telefono: str = Form(""),
    distrito: str = Form("Ancón"),
    ubicacion_maps: str = Form(""),
    medio_pago: str = Form("EFECTIVO"),
    pagado: Optional[str] = Form(None),
    observaciones: str = Form(""),
    periodo: str = Form(""),
):
    per = _periodo_valido(periodo or fecha[:7])
    try:
        with db_session() as conn:
            user = require_module(request, conn, "hielo")
            cid_val = int(cliente_id) if (cliente_id and str(cliente_id).strip().isdigit()) else None
            info = actualizar_venta_hielo(
                conn,
                venta_id=venta_id,
                fecha=fecha,
                cliente_nombre=cliente_nombre,
                cliente_id=cid_val,
                modo_cliente=modo_cliente,
                dni=dni,
                telefono=telefono,
                distrito=distrito,
                ubicacion_maps=ubicacion_maps,
                producto=producto,
                cantidad=cantidad,
                precio_unit=float(to_float(precio_unit) or 0.0),
                delivery_cobrado=float(to_float(delivery_cobrado) or 0.0),
                medio_pago=medio_pago,
                pagado=to_float(pagado),
                bonificacion=int(bonificacion or 0),
                observaciones=observaciones,
                creado_por=user.get("usuario", ""),
            )
            security.log_audit(
                conn, user, "hielo", "EDITAR_VENTA_HIELO", "hielo_venta", venta_id,
                f"Editó venta hielo #{venta_id}: {cantidad}x {producto} Total S/ {info['total']:.2f}",
            )
        return redir(f"/hielo?periodo={per}", msg="Venta de hielo actualizada; caja y Kardex recalculados.")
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
                f"Eliminó venta de hielo #{venta_id} y revirtió su salida de Kardex",
            )
        return redir(f"/hielo?periodo={per}", msg="Venta de hielo eliminada; caja y stock recalculados.")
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


@router.post("/hielo/gastos/{gasto_id}/editar")
def post_hielo_gasto_editar(
    request: Request,
    gasto_id: int,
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
            actualizar_gasto_hielo(
                conn,
                gasto_id=gasto_id,
                fecha=fecha,
                categoria=categoria,
                descripcion=descripcion,
                monto=float(to_float(monto) or 0.0),
                proveedor=proveedor,
                medio_pago=medio_pago,
                observaciones=observaciones,
            )
            security.log_audit(
                conn, user, "hielo", "EDITAR_GASTO_HIELO", "hielo_gasto", gasto_id,
                f"Editó gasto hielo #{gasto_id}: {categoria} - S/ {float(to_float(monto) or 0.0):.2f}",
            )
        return redir(f"/hielo?periodo={per}", msg="Gasto de hielo actualizado y flujo recalculado.")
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
        return redir(f"/hielo?periodo={per}", msg="Gasto de hielo eliminado y flujo recalculado.")
    except BusinessError as exc:
        return redir(f"/hielo?periodo={per}", err=str(exc))


@router.post("/hielo/stock")
def post_hielo_stock(
    request: Request,
    fecha: str = Form(...),
    producto: str = Form(...),
    tipo: str = Form(...),
    cantidad: int = Form(...),
    fecha_inicio: str = Form(""),
    hora_inicio: str = Form(""),
    fecha_fin: str = Form(""),
    hora_fin: str = Form(""),
    notas: str = Form(""),
    periodo: str = Form(""),
):
    per = _periodo_valido(periodo or fecha[:7])
    try:
        with db_session() as conn:
            user = require_module(request, conn, "hielo")
            mid = crear_mov_stock_hielo(
                conn,
                fecha=fecha,
                producto=producto,
                tipo=tipo,
                cantidad=cantidad,
                fecha_inicio=fecha_inicio,
                hora_inicio=hora_inicio,
                fecha_fin=fecha_fin,
                hora_fin=hora_fin,
                notas=notas,
                creado_por=user.get("usuario", ""),
            )
            security.log_audit(
                conn, user, "hielo", "CREAR_STOCK_HIELO", "hielo_stock", mid,
                f"Movimiento Kardex hielo #{mid}: {tipo} {cantidad}x {producto}",
            )
        return redir(f"/hielo?periodo={per}", msg="Movimiento registrado en el Kardex de hielo.")
    except (BusinessError, ValueError) as exc:
        return redir(f"/hielo?periodo={per}", err=str(exc))


@router.post("/hielo/stock/analizar-notas")
def post_hielo_stock_analizar_notas(
    request: Request,
    periodo: str = Form(""),
):
    per = _periodo_valido(periodo)
    with db_session() as conn:
        user = require_module(request, conn, "hielo")
        info = analizar_notas_kardex_hielo(conn)
        security.log_audit(
            conn, user, "hielo", "ANALIZAR_NOTAS_HIELO", "hielo_stock", "lote",
            f"Analizó {info['revisados']} nota(s) del Kardex hielo; {info['actualizados']} horario(s) completados.",
        )
    return redir(
        f"/hielo?periodo={per}",
        msg=f"Notas analizadas: {info['actualizados']} de {info['revisados']} movimiento(s) recibieron fecha/hora de inicio y fin automáticamente.",
    )


@router.post("/hielo/stock/{mov_id}/editar")
def post_hielo_stock_editar(
    request: Request,
    mov_id: int,
    fecha: str = Form(...),
    producto: str = Form(...),
    tipo: str = Form(...),
    cantidad: int = Form(...),
    fecha_inicio: str = Form(""),
    hora_inicio: str = Form(""),
    fecha_fin: str = Form(""),
    hora_fin: str = Form(""),
    notas: str = Form(""),
    periodo: str = Form(""),
):
    per = _periodo_valido(periodo or fecha[:7])
    try:
        with db_session() as conn:
            user = require_module(request, conn, "hielo")
            actualizar_mov_stock_hielo(
                conn,
                mov_id=mov_id,
                fecha=fecha,
                producto=producto,
                tipo=tipo,
                cantidad=cantidad,
                fecha_inicio=fecha_inicio,
                hora_inicio=hora_inicio,
                fecha_fin=fecha_fin,
                hora_fin=hora_fin,
                notas=notas,
            )
            security.log_audit(
                conn, user, "hielo", "EDITAR_STOCK_HIELO", "hielo_stock", mov_id,
                f"Editó movimiento Kardex hielo #{mov_id}: {tipo} {cantidad}x {producto}",
            )
        return redir(f"/hielo?periodo={per}", msg="Movimiento de Kardex actualizado y stock recalculado.")
    except (BusinessError, ValueError) as exc:
        return redir(f"/hielo?periodo={per}", err=str(exc))


@router.post("/hielo/stock/{mov_id}/eliminar")
def post_hielo_stock_eliminar(
    request: Request,
    mov_id: int,
    periodo: str = Form(""),
):
    per = _periodo_valido(periodo)
    try:
        with db_session() as conn:
            user = require_module(request, conn, "hielo")
            eliminar_mov_stock_hielo(conn, mov_id)
            security.log_audit(
                conn, user, "hielo", "ELIMINAR_STOCK_HIELO", "hielo_stock", mov_id,
                f"Eliminó movimiento Kardex hielo #{mov_id}",
            )
        return redir(f"/hielo?periodo={per}", msg="Movimiento de Kardex eliminado y stock recalculado.")
    except BusinessError as exc:
        return redir(f"/hielo?periodo={per}", err=str(exc))
