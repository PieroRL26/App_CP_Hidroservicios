"""routers/productos.py - Gestor independiente de Productos, Tarifas Escalonadas, Bonificaciones y Catálogos."""
from __future__ import annotations

import csv
import io
import json
from typing import Optional

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel

import security
from database import db_session
from routers.deps import base_ctx, redir, require_module, templates
from services import (
    BusinessError,
    agregar_catalogo,
    eliminar_producto,
    eliminar_tarifa,
    eliminar_zona_entrega,
    exportar_catalogo_web,
    guardar_producto,
    guardar_tarifa,
    guardar_zona_entrega,
    productos_map,
    tarifas,
    zonas_entrega_listado,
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
            "zonas_entrega_lista": zonas_entrega_listado(conn, solo_activos=False),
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


@router.post("/productos/zona-entrega")
def post_guardar_zona_entrega(
    request: Request,
    zona_id: Optional[str] = Form(None),
    distrito: str = Form(...),
    zona: str = Form("General"),
    minimo_ruta: float = Form(0.0),
    minimo_inmediato: float = Form(0.0),
    recargo_movilidad: float = Form(0.0),
    orden: int = Form(50),
    activo: Optional[str] = Form(None),
):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "productos")
            zid = guardar_zona_entrega(conn, {
                "distrito": distrito,
                "zona": zona,
                "minimo_ruta": minimo_ruta,
                "minimo_inmediato": minimo_inmediato,
                "recargo_movilidad": recargo_movilidad,
                "orden": orden,
                "activo": bool(activo) if zona_id else True,
            }, zona_id=int(zona_id) if zona_id else None)
            security.log_audit(
                conn, user, "productos", "EDITAR" if zona_id else "CREAR", "zona_entrega", zid,
                f"Zona {distrito} ({zona}): ruta S/ {minimo_ruta:.2f} · inm S/ {minimo_inmediato:.2f}",
            )
        return redir("/productos", msg="Regla de entrega por distrito guardada.")
    except BusinessError as e:
        return redir("/productos", err=str(e))


@router.post("/productos/zona-entrega/{zona_id}/eliminar")
def post_eliminar_zona_entrega(request: Request, zona_id: int):
    with db_session() as conn:
        user = require_module(request, conn, "productos")
        eliminar_zona_entrega(conn, zona_id)
        security.log_audit(conn, user, "productos", "ELIMINAR", "zona_entrega", zona_id, f"Eliminó distrito #{zona_id}")
    return redir("/productos", msg="Regla de distrito eliminada.")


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


@router.get("/api/public/catalogo.json")
def api_public_catalogo():
    """Endpoint JSON público (con CORS) para consumir catálogo y tarifario desde otro proyecto web."""
    with db_session() as conn:
        data = exportar_catalogo_web(conn)
    return JSONResponse(
        content=data,
        headers={"Access-Control-Allow-Origin": "*", "Cache-Control": "no-store"},
    )


@router.get("/productos/export/json")
def export_catalogo_json(request: Request):
    with db_session() as conn:
        require_module(request, conn, "productos")
        data = exportar_catalogo_web(conn)
    return JSONResponse(
        content=data,
        headers={"Content-Disposition": 'attachment; filename="catalogo_acqua_nova.json"'},
    )


@router.get("/productos/export/js")
def export_catalogo_js(request: Request):
    with db_session() as conn:
        require_module(request, conn, "productos")
        data = exportar_catalogo_web(conn)
    payload_js = json.dumps(data, ensure_ascii=False, indent=2)
    helper = (
        "// Catálogo y Tarifario ACQUA Nova ERP — listo para integrar en cualquier página web\n"
        f"window.ACQUA_CATALOGO = {payload_js};\n"
        "window.ACQUA_CATALOGO.cotizar = function(codigo, cantidad) {\n"
        "  const qty = Math.max(1, parseInt(cantidad || 1, 10));\n"
        "  const prod = (this.productos || []).find(p => p.codigo === codigo);\n"
        "  if (!prod) return null;\n"
        "  const tramo = (prod.tarifas || []).slice().reverse().find(t => qty >= t.min_cantidad && (t.max_cantidad === null || qty <= t.max_cantidad)) || prod.tarifas[0];\n"
        "  if (!tramo) return null;\n"
        "  return {\n"
        "    codigo: prod.codigo,\n"
        "    nombre: prod.nombre,\n"
        "    cantidad: qty,\n"
        "    precio_unitario: tramo.precio_unitario,\n"
        "    subtotal: Number((tramo.precio_unitario * qty).toFixed(2)),\n"
        "    bonificacion: tramo.bonificacion || null\n"
        "  };\n"
        "};\n"
        "window.ACQUA_CATALOGO.evaluarDistrito = function(subtotal, distrito, esRecojo) {\n"
        "  if (esRecojo) return { estado: 'recojo_en_planta', cumple_ruta: true, cumple_inmediato: true, falta_ruta: 0, falta_inmediato: 0 };\n"
        "  const rules = (this.reglas_entrega && this.reglas_entrega.distritos) || [];\n"
        "  const cfg = rules.find(d => d.distrito.toLowerCase() === String(distrito || '').toLowerCase());\n"
        "  if (!cfg) return { estado: 'sin_distrito', cumple_ruta: true, cumple_inmediato: true, falta_ruta: 0, falta_inmediato: 0 };\n"
        "  const sub = Number(subtotal || 0);\n"
        "  if (sub >= cfg.minimo_inmediato) return { estado: 'envio_inmediato', cumple_ruta: true, cumple_inmediato: true, falta_ruta: 0, falta_inmediato: 0 };\n"
        "  if (sub >= cfg.minimo_ruta) return { estado: 'dia_de_ruta', cumple_ruta: true, cumple_inmediato: false, falta_ruta: 0, falta_inmediato: Number((cfg.minimo_inmediato - sub).toFixed(2)) };\n"
        "  return { estado: 'bajo_minimo', cumple_ruta: false, cumple_inmediato: false, falta_ruta: Number((cfg.minimo_ruta - sub).toFixed(2)), falta_inmediato: Number((cfg.minimo_inmediato - sub).toFixed(2)) };\n"
        "};\n"
    )
    return Response(
        content=helper,
        media_type="application/javascript; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="catalogo_acqua_nova.js"'},
    )


@router.get("/productos/export/csv")
def export_catalogo_csv(request: Request):
    with db_session() as conn:
        require_module(request, conn, "productos")
        data = exportar_catalogo_web(conn)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Codigo", "Producto", "Litros", "MinQty", "MaxQty", "PrecioUnit_IGV", "PrecioSinIGV", "BonoUnidades", "BonoProducto"])
    for p in data["productos"]:
        for t in p["tarifas"]:
            bono = t.get("bonificacion") or {}
            w.writerow([
                p["codigo"], p["nombre"], p["litros"], t["min_cantidad"],
                t["max_cantidad"] if t["max_cantidad"] is not None else "SIN_LIMITE",
                f"{t['precio_unitario']:.2f}", f"{t['precio_sin_igv']:.2f}",
                bono.get("unidades", 0), bono.get("producto", ""),
            ])
    return Response(
        content=b"\xef\xbb\xbf" + buf.getvalue().encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="catalogo_productos_tarifas.csv"'},
    )
