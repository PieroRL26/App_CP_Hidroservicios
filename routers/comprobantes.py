"""routers/comprobantes.py - Emisor de Boletas, Facturas, Cotizaciones y Editor de Plantilla."""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

import prediction_engine
import security
from database import db_session
from models import MEDIOS_PAGO_VENTA, VentaIn
from pdf_docs import construir_doc_data_comercial, generar_pdf_documento_comercial
from routers.deps import base_ctx, redir, require_module, templates
from services import (
    BusinessError,
    clientes_listado,
    construir_ubl_json,
    cotizacion_detalle,
    cotizaciones_listado,
    crear_cotizacion,
    eliminar_cotizacion,
    lineas_disponibles,
    minimos_por_producto,
    tarifas,
    venta_detalle_imprimible,
    ventas_listado,
    zonas_entrega_listado,
)

router = APIRouter()


@router.get("/comprobantes", response_class=HTMLResponse)
def comprobantes_page(request: Request):
    with db_session() as conn:
        user = require_module(request, conn, "comprobantes")
        clientes = clientes_listado(conn)
        fidelizacion = {c["id"]: prediction_engine.estado_fidelizacion(conn, c["id"]) for c in clientes}
        ctx = base_ctx(request, "comprobantes", "Boletas, Facturas y Plantilla", conn, user)
        ctx.update({
            "clientes": clientes,
            "fidelizacion": fidelizacion,
            "lotes_disp": lineas_disponibles(conn),
            "tarifas": tarifas(conn),
            "cotizaciones": cotizaciones_listado(conn),
            "ventas": ventas_listado(conn, limit=30),
            "zonas_entrega": zonas_entrega_listado(conn, solo_activos=True),
            "minimos_producto": minimos_por_producto(conn),
            "MEDIOS_PAGO_VENTA": MEDIOS_PAGO_VENTA,
        })
        return templates.TemplateResponse(request, "comprobantes.html", ctx)


@router.post("/api/cotizaciones")
def api_crear_cotizacion(request: Request, payload: VentaIn, vigencia_dias: int = 7):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "comprobantes")
            cid = crear_cotizacion(conn, payload, vigencia_dias=vigencia_dias)
            q = conn.execute(
                "SELECT codigo, total, distrito, prospecto_nombre, cliente_id FROM cotizaciones WHERE id=?",
                (cid,),
            ).fetchone()
            quien = q["prospecto_nombre"] if q["cliente_id"] is None else f"cliente #{q['cliente_id']}"
            dist = f" · {q['distrito']}" if q["distrito"] else ""
            security.log_audit(conn, user, "comprobantes", "CREAR", "cotizacion", cid,
                               f"Emitió cotización {q['codigo']} ({quien}{dist}) por S/ {q['total']:.2f}")
            return {"ok": True, "cotizacion_id": cid, "codigo": q["codigo"], "total": q["total"]}
    except BusinessError as e:
        raise HTTPException(400, str(e))


def _build_wa_url_comercial(cfg: dict, det: dict) -> str:
    import re
    from urllib.parse import quote
    doc = det["doc"]
    tipo = str(det.get("tipo_vista") or "COMPROBANTE").title()
    msg = (
        f"Hola {doc.get('cliente') or ''}, te enviamos tu {tipo} {doc.get('codigo') or ''} "
        f"de {cfg.get('nombre_comercial') or 'ACQUA Nova'} por S/ {float(doc.get('total') or 0):.2f} "
        f"(fecha {doc.get('fecha') or ''}). ¡Gracias por tu preferencia!"
    )
    tel_d = re.sub(r"\D", "", doc.get("telefono") or "")
    if len(tel_d) == 9:
        tel_d = "51" + tel_d
    if tel_d:
        return f"https://wa.me/{tel_d}?text={quote(msg, safe='')}"
    return f"https://wa.me/?text={quote(msg, safe='')}"


@router.get("/comprobantes/venta/{venta_id}", response_class=HTMLResponse)
def ver_comprobante_venta(request: Request, venta_id: int):
    with db_session() as conn:
        user = require_module(request, conn, "comprobantes")
        try:
            det = venta_detalle_imprimible(conn, venta_id)
        except BusinessError as e:
            return redir("/comprobantes", err=str(e))
        ctx = base_ctx(request, "comprobantes", f"{det['tipo_vista']} {det['doc']['codigo']}", conn, user)
        ctx.update(det)
        ctx.update({
            "pdf_url": f"/comprobantes/venta/{venta_id}/pdf",
            "pdf_filename": f"{det['tipo_vista']}_{det['doc']['codigo']}.pdf",
            "doc_data_url": f"/api/comprobantes/venta/{venta_id}/doc-data",
            "img_filename": f"{det['tipo_vista']}_{det['doc']['codigo']}.png",
            "wa_url": _build_wa_url_comercial(ctx["cfg"], det),
        })
        return templates.TemplateResponse(request, "documento_imprimible.html", ctx)


@router.get("/api/comprobantes/venta/{venta_id}/doc-data")
def api_comprobante_venta_doc_data(request: Request, venta_id: int):
    with db_session() as conn:
        user = require_module(request, conn, "comprobantes")
        try:
            det = venta_detalle_imprimible(conn, venta_id)
        except BusinessError as e:
            raise HTTPException(404, str(e))
        ctx = base_ctx(request, "comprobantes", det["doc"]["codigo"], conn, user)
        return JSONResponse(construir_doc_data_comercial(ctx["cfg"], det))


@router.get("/comprobantes/venta/{venta_id}/pdf")
def export_venta_pdf(request: Request, venta_id: int, download: int = Query(0)):
    with db_session() as conn:
        user = require_module(request, conn, "comprobantes")
        try:
            det = venta_detalle_imprimible(conn, venta_id)
        except BusinessError as e:
            raise HTTPException(404, str(e))
        ctx = base_ctx(request, "comprobantes", det["doc"]["codigo"], conn, user)
        pdf_bytes = generar_pdf_documento_comercial(ctx["cfg"], det)
    filename = f"{det['tipo_vista']}_{det['doc']['codigo']}.pdf"
    disp = "attachment" if download else "inline"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'{disp}; filename="{filename}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/comprobantes/cotizacion/{cot_id}", response_class=HTMLResponse)
def ver_cotizacion(request: Request, cot_id: int):
    with db_session() as conn:
        user = require_module(request, conn, "comprobantes")
        try:
            det = cotizacion_detalle(conn, cot_id)
        except BusinessError as e:
            return redir("/comprobantes", err=str(e))
        ctx = base_ctx(request, "comprobantes", f"Cotización {det['doc']['codigo']}", conn, user)
        ctx.update(det)
        ctx.update({
            "pdf_url": f"/comprobantes/cotizacion/{cot_id}/pdf",
            "pdf_filename": f"Cotizacion_{det['doc']['codigo']}.pdf",
            "doc_data_url": f"/api/comprobantes/cotizacion/{cot_id}/doc-data",
            "img_filename": f"Cotizacion_{det['doc']['codigo']}.png",
            "wa_url": _build_wa_url_comercial(ctx["cfg"], det),
        })
        return templates.TemplateResponse(request, "documento_imprimible.html", ctx)


@router.get("/api/comprobantes/cotizacion/{cot_id}/doc-data")
def api_comprobante_cotizacion_doc_data(request: Request, cot_id: int):
    with db_session() as conn:
        user = require_module(request, conn, "comprobantes")
        try:
            det = cotizacion_detalle(conn, cot_id)
        except BusinessError as e:
            raise HTTPException(404, str(e))
        ctx = base_ctx(request, "comprobantes", det["doc"]["codigo"], conn, user)
        return JSONResponse(construir_doc_data_comercial(ctx["cfg"], det))


@router.get("/comprobantes/cotizacion/{cot_id}/pdf")
def export_cotizacion_pdf(request: Request, cot_id: int, download: int = Query(0)):
    with db_session() as conn:
        user = require_module(request, conn, "comprobantes")
        try:
            det = cotizacion_detalle(conn, cot_id)
        except BusinessError as e:
            raise HTTPException(404, str(e))
        ctx = base_ctx(request, "comprobantes", det["doc"]["codigo"], conn, user)
        pdf_bytes = generar_pdf_documento_comercial(ctx["cfg"], det)
    filename = f"Cotizacion_{det['doc']['codigo']}.pdf"
    disp = "attachment" if download else "inline"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'{disp}; filename="{filename}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/comprobantes/cotizacion/{cot_id}/eliminar")
def post_eliminar_cotizacion(request: Request, cot_id: int):
    with db_session() as conn:
        user = require_module(request, conn, "comprobantes")
        eliminar_cotizacion(conn, cot_id)
        security.log_audit(conn, user, "comprobantes", "ELIMINAR", "cotizacion", cot_id, f"Eliminó cotización #{cot_id}")
    return redir("/comprobantes", msg="Cotización eliminada.")


@router.post("/comprobantes/plantilla")
def post_guardar_plantilla_doc(
    request: Request,
    doc_formato: str = Form("A4"),
    doc_color: str = Form("#0f2942"),
    doc_subtitulo: str = Form(""),
    doc_cuentas_pago: str = Form(""),
    doc_pie_pagina: str = Form(""),
    doc_terminos_cot: str = Form(""),
    doc_mostrar_lotes: Optional[str] = Form(None),
    doc_mostrar_bonos: Optional[str] = Form(None),
):
    import re
    color_raw = (doc_color or "").strip()
    color_safe = color_raw if re.fullmatch(r"#[0-9a-fA-F]{6}", color_raw) else "#0f2942"
    updates = {
        "doc_formato": "TICKET80" if doc_formato == "TICKET80" else "A4",
        "doc_color": color_safe,
        "doc_subtitulo": doc_subtitulo.strip(),
        "doc_cuentas_pago": doc_cuentas_pago.strip(),
        "doc_pie_pagina": doc_pie_pagina.strip(),
        "doc_terminos_cot": doc_terminos_cot.strip(),
        "doc_mostrar_lotes": "1" if doc_mostrar_lotes else "0",
        "doc_mostrar_bonos": "1" if doc_mostrar_bonos else "0",
    }
    with db_session() as conn:
        user = require_module(request, conn, "comprobantes")
        for k, v in updates.items():
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES (?, ?)", (k, v))
        security.log_audit(conn, user, "comprobantes", "EDITAR", "plantilla_doc", "config",
                           f"Actualizó plantilla ({updates['doc_formato']}, color {updates['doc_color']})")
    return redir("/comprobantes", msg="Formato y aspecto de plantilla guardados.")


@router.get("/comprobantes/venta/{venta_id}/ubl-json")
def export_venta_ubl_json(request: Request, venta_id: int):
    with db_session() as conn:
        require_module(request, conn, "comprobantes")
        try:
            det = venta_detalle_imprimible(conn, venta_id)
        except BusinessError as e:
            raise HTTPException(404, str(e))
        ubl = construir_ubl_json(conn, det)
    return JSONResponse(
        content=ubl,
        headers={"Content-Disposition": f'attachment; filename="UBL21_{det["doc"]["codigo"]}.json"'},
    )


@router.get("/comprobantes/cotizacion/{cot_id}/ubl-json")
def export_cotizacion_ubl_json(request: Request, cot_id: int):
    with db_session() as conn:
        require_module(request, conn, "comprobantes")
        try:
            det = cotizacion_detalle(conn, cot_id)
        except BusinessError as e:
            raise HTTPException(404, str(e))
        ubl = construir_ubl_json(conn, det)
    return JSONResponse(
        content=ubl,
        headers={"Content-Disposition": f'attachment; filename="UBL21_{det["doc"]["codigo"]}.json"'},
    )
