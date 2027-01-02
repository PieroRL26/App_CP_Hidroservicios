"""routers/finanzas.py - Módulo 5 (Compras/Capital) + Finanzas v2.0 (Préstamos, Personal y Archivo Digital)."""
from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse

import security
from database import DOCS_DIR, db_session, rows
from hielo_ops import calcular_costo_real_bolsa
from models import CATEGORIAS_ACTIVO, CATEGORIAS_GASTO, CATEGORIAS_GASTO_HIELO, CATEGORIAS_GASTO_HIELO_GRUPOS, GRUPOS_EGRESO, GRUPOS_EGRESO_MAP, MEDIOS_PAGO_COMPRA, TIPOS_DOC_COMPRA
from routers.deps import base_ctx, read_upload_limited, redir, require_module, safe_mime_for_filename, safe_next_url, sanitize_filename, templates, to_float, validate_file_magic
from services import (
    BusinessError,
    actualizar_compra,
    analisis_rentabilidad_productos,
    anio_predeterminado,
    anios_disponibles,
    compras_listado,
    crear_compra,
    crear_gasto_hielo,
    crear_prestamo,
    detectar_posibles_duplicados_egresos,
    egresos_unificados_listado,
    eliminar_capital,
    eliminar_compra,
    eliminar_pago_personal,
    eliminar_prestamo,
    estado_resultados_y_flujo,
    guardar_config_costo_producto,
    listar_prestamos,
    pagar_cuota_prestamo,
    r2,
    registrar_pago_personal,
    resumen_consolidado_negocio,
    resumen_egresos_por_grupo,
    revertir_pago_cuota_prestamo,
    sincronizar_historial_costos,
    ventas_listado,
)

router = APIRouter()
ALLOWED_DOC_EXT = {".pdf", ".png", ".jpg", ".jpeg", ".webp"}


@router.get("/compras", response_class=HTMLResponse)
@router.get("/caja", response_class=HTMLResponse)
def compras_page(request: Request, anio: Optional[int] = None, fase: str = "TODOS"):
    fase_ok = (fase or "TODOS").strip().upper()
    if fase_ok not in ("TODOS", "PREOPERATIVO", "OPERATIVO"):
        fase_ok = "TODOS"
    with db_session() as conn:
        user = require_module(request, conn, "compras")
        anio = anio or anio_predeterminado(conn)
        ctx = base_ctx(request, "compras", "Caja, Gastos y Compras", conn, user)
        fin = estado_resultados_y_flujo(conn, anio)
        consolidado = resumen_consolidado_negocio(conn, anio=anio, fase=fase_ok)
        compras_all = compras_listado(conn)
        if fase_ok in ("PREOPERATIVO", "OPERATIVO"):
            compras_filt = [c for c in compras_all if (c.get("periodo_contable") or "OPERATIVO").upper() == fase_ok]
        else:
            compras_filt = compras_all
        egresos_unif = egresos_unificados_listado(conn, anio=anio, fase=fase_ok)
        ctx.update({
            "anio": anio,
            "fase": fase_ok,
            "anios": anios_disponibles(conn),
            "compras": compras_filt,
            "egresos_unificados": egresos_unif,
            "resumen_grupos_egreso": resumen_egresos_por_grupo(egresos_unif),
            "total_compras_formales": r2(sum(float(c["total"] or 0.0) for c in compras_filt)),
            "consolidado": consolidado,
            "gastos_rapidos": consolidado["gastos_operativos"],
            "total_gastos_rapidos": r2(sum(float(g["monto"] or 0.0) for g in consolidado["gastos_operativos"])),
            "posibles_duplicados": detectar_posibles_duplicados_egresos(conn, anio=anio, fase=fase_ok),
            "capitales": rows(conn.execute("SELECT * FROM capital ORDER BY fecha DESC")),
            "total_capital": conn.execute("SELECT COALESCE(SUM(monto),0) FROM capital").fetchone()[0],
            "items": rows(conn.execute(
                "SELECT * FROM items ORDER BY CASE WHEN tipo='EMPAQUE_HIELO' THEN 0 ELSE 1 END, nombre"
            )),
            "pnl": fin["pnl"], "flujo": fin["flujo"],
            "pnl_total": fin["pnl_total"], "flujo_total": fin["flujo_total"],
            "TIPOS_DOC_COMPRA": TIPOS_DOC_COMPRA, "CATEGORIAS_GASTO": CATEGORIAS_GASTO,
            "CATEGORIAS_GASTO_HIELO": CATEGORIAS_GASTO_HIELO,
            "CATEGORIAS_GASTO_HIELO_GRUPOS": CATEGORIAS_GASTO_HIELO_GRUPOS,
            "GRUPOS_EGRESO": GRUPOS_EGRESO,
            "GRUPOS_EGRESO_MAP": GRUPOS_EGRESO_MAP,
            "MEDIOS_PAGO_GASTO": ["EFECTIVO", "YAPE", "PLIN", "TRANSFERENCIA", "TARJETA"],
            "CATEGORIAS_ACTIVO": CATEGORIAS_ACTIVO, "MEDIOS_PAGO_COMPRA": MEDIOS_PAGO_COMPRA,
        })
        return templates.TemplateResponse(request, "compras.html", ctx)


@router.post("/caja/gasto")
def post_caja_gasto_unificado(
    request: Request,
    fecha: str = Form(...),
    categoria: str = Form(...),
    descripcion: str = Form(...),
    monto: str = Form(...),
    proveedor: str = Form(""),
    medio_pago: str = Form("EFECTIVO"),
    observaciones: str = Form(""),
    tiene_comprobante: str = Form("0"),
    tipo_comprobante: str = Form(""),
    serie_comprobante: str = Form(""),
    numero_comprobante: str = Form(""),
    ruc_proveedor: str = Form(""),
    item_id: str = Form(""),
    item_cantidad: str = Form(""),
    next_url: str = Form("/caja"),
):
    dest_ok = safe_next_url(next_url, "/caja")
    try:
        with db_session() as conn:
            user = require_module(request, conn, "compras")
            it_id_int = int(item_id) if (item_id and str(item_id).strip().isdigit()) else None
            it_qty = float(to_float(item_cantidad) or 0.0) if it_id_int else 0.0
            tc_flag = str(tiene_comprobante or "").strip().lower() in ("1", "on", "true", "si")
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
                item_id=it_id_int,
                item_cantidad=it_qty,
                tiene_comprobante=tc_flag,
                tipo_comprobante=tipo_comprobante,
                serie_comprobante=serie_comprobante,
                numero_comprobante=numero_comprobante,
                ruc_proveedor=ruc_proveedor,
            )
            extra = f" (+{it_qty:g} al almacén)" if (it_id_int and it_qty > 0) else ""
            comp_txt = " [con comprobante]" if tc_flag else ""
            security.log_audit(
                conn, user, "compras", "CREAR_GASTO_CAJA", "hielo_gasto", gid,
                f"Gasto caja #{gid}: {categoria} - S/ {float(to_float(monto) or 0.0):.2f}{comp_txt}{extra}",
            )
        msg_ok = "Gasto registrado e ingresado al almacén." if (it_id_int and it_qty > 0) else "Gasto registrado en el libro de Caja."
        return redir(dest_ok, msg=msg_ok)
    except (BusinessError, ValueError) as exc:
        return redir(dest_ok, err=str(exc))


def _compra_dict(
    fecha: str, tipo_doc: str, serie: str, numero: str, prov_doc_tipo: str, prov_doc_num: str,
    prov_nombre: str, categoria: str, descripcion: str, moneda: str, total: float,
    afecto_igv: Optional[str], medio_pago: str, nro_operacion: str, constancia: str,
    cumple_requisitos: Optional[str], item_id: Optional[str], item_cantidad: Optional[str],
    categoria_activo: str, periodo_contable: str = "OPERATIVO",
) -> dict:
    fase_c = (periodo_contable or "OPERATIVO").strip().upper()
    if fase_c not in ("PREOPERATIVO", "OPERATIVO"):
        fase_c = "OPERATIVO"
    return {
        "fecha": fecha, "tipo_doc": tipo_doc, "serie": serie, "numero": numero,
        "prov_doc_tipo": prov_doc_tipo, "prov_doc_num": prov_doc_num, "prov_nombre": prov_nombre,
        "categoria": categoria, "descripcion": descripcion, "moneda": moneda, "total": total,
        "afecto_igv": bool(afecto_igv), "medio_pago": medio_pago, "nro_operacion": nro_operacion,
        "constancia": constancia, "cumple_requisitos": bool(cumple_requisitos),
        "item_id": int(item_id) if item_id else None,
        "item_cantidad": to_float(item_cantidad),
        "categoria_activo": categoria_activo,
        "periodo_contable": fase_c,
    }


@router.post("/compras/nuevo")
def post_nueva_compra(
    request: Request, fecha: str = Form(...), tipo_doc: str = Form(...), serie: str = Form(""),
    numero: str = Form(""), prov_doc_tipo: str = Form("6"), prov_doc_num: str = Form(""),
    prov_nombre: str = Form(""), categoria: str = Form(...), descripcion: str = Form(""),
    moneda: str = Form("PEN"), total: float = Form(...), afecto_igv: Optional[str] = Form(None),
    medio_pago: str = Form("TRANSFERENCIA"), nro_operacion: str = Form(""), constancia: str = Form(""),
    cumple_requisitos: Optional[str] = Form(None), item_id: Optional[str] = Form(None),
    item_cantidad: Optional[str] = Form(None), categoria_activo: str = Form("MAQUINARIA"),
    periodo_contable: str = Form("OPERATIVO"),
):
    payload = _compra_dict(
        fecha, tipo_doc, serie, numero, prov_doc_tipo, prov_doc_num, prov_nombre,
        categoria, descripcion, moneda, total, afecto_igv, medio_pago, nro_operacion,
        constancia, cumple_requisitos, item_id, item_cantidad, categoria_activo,
        periodo_contable=periodo_contable,
    )
    try:
        with db_session() as conn:
            user = require_module(request, conn, "compras")
            cid = crear_compra(conn, payload)
            security.log_audit(conn, user, "compras", "CREAR", "compra", cid,
                               f"Doc {tipo_doc} {serie}-{numero} ({prov_nombre}) S/ {total:.2f}")
        return redir("/compras", msg="Egreso registrado y clasificado tributariamente.")
    except BusinessError as e:
        return redir("/compras", err=str(e))


@router.post("/compras/{compra_id}/editar")
def post_editar_compra(
    request: Request, compra_id: int, fecha: str = Form(...), tipo_doc: str = Form(...),
    serie: str = Form(""), numero: str = Form(""), prov_doc_tipo: str = Form("6"),
    prov_doc_num: str = Form(""), prov_nombre: str = Form(""), categoria: str = Form(...),
    descripcion: str = Form(""), moneda: str = Form("PEN"), total: float = Form(...),
    afecto_igv: Optional[str] = Form(None), medio_pago: str = Form("TRANSFERENCIA"),
    nro_operacion: str = Form(""), constancia: str = Form(""),
    cumple_requisitos: Optional[str] = Form(None), item_id: Optional[str] = Form(None),
    item_cantidad: Optional[str] = Form(None), categoria_activo: str = Form("MAQUINARIA"),
    periodo_contable: str = Form("OPERATIVO"),
):
    payload = _compra_dict(
        fecha, tipo_doc, serie, numero, prov_doc_tipo, prov_doc_num, prov_nombre,
        categoria, descripcion, moneda, total, afecto_igv, medio_pago, nro_operacion,
        constancia, cumple_requisitos, item_id, item_cantidad, categoria_activo,
        periodo_contable=periodo_contable,
    )
    try:
        with db_session() as conn:
            user = require_module(request, conn, "compras")
            new_id = actualizar_compra(conn, compra_id, payload)
            security.log_audit(conn, user, "compras", "EDITAR", "compra", new_id,
                               f"Editó compra #{compra_id} -> #{new_id} S/ {total:.2f}")
        return redir("/compras", msg="Compra / gasto actualizado con validación tributaria.")
    except BusinessError as e:
        return redir("/compras", err=str(e))


@router.post("/compras/{compra_id}/eliminar")
def post_eliminar_compra(request: Request, compra_id: int):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "compras")
            eliminar_compra(conn, compra_id)
            security.log_audit(conn, user, "compras", "ELIMINAR", "compra", compra_id, f"Eliminó compra #{compra_id}")
        return redir("/compras", msg="Compra / gasto eliminado.")
    except BusinessError as e:
        return redir("/compras", err=str(e))


@router.post("/capital/nuevo")
def post_capital(
    request: Request, fecha: str = Form(...), concepto: str = Form(...),
    monto: float = Form(...), medio: str = Form("TRANSFERENCIA"), nro_operacion: str = Form(""),
):
    if monto <= 0:
        return redir("/compras", err="El aporte de capital debe ser positivo.")
    with db_session() as conn:
        user = require_module(request, conn, "compras")
        cid = conn.execute("INSERT INTO capital(fecha,concepto,monto,medio,nro_operacion) VALUES (?,?,?,?,?)",
                           (fecha, concepto, r2(monto), medio, nro_operacion)).lastrowid
        security.log_audit(conn, user, "compras", "CREAR", "capital", cid, f"Aporte capital S/ {monto:.2f}")
    return redir("/compras", msg="Aporte de capital registrado.")


@router.post("/capital/{cap_id}/eliminar")
def post_eliminar_capital(request: Request, cap_id: int):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "compras")
            eliminar_capital(conn, cap_id)
            security.log_audit(conn, user, "compras", "ELIMINAR", "capital", cap_id, f"Eliminó aporte capital #{cap_id}")
        return redir("/compras", msg="Aporte de capital eliminado.")
    except BusinessError as e:
        return redir("/compras", err=str(e))


@router.get("/flujo-caja", response_class=HTMLResponse)
def flujo_caja_page(request: Request, anio: Optional[int] = None, fase: str = "TODOS"):
    fase_ok = (fase or "TODOS").strip().upper()
    if fase_ok not in ("TODOS", "PREOPERATIVO", "OPERATIVO"):
        fase_ok = "TODOS"
    with db_session() as conn:
        user = require_module(request, conn, "finanzas")
        anio = anio or anio_predeterminado(conn)
        fin = estado_resultados_y_flujo(conn, anio)
        consolidado = resumen_consolidado_negocio(conn, anio=anio, fase=fase_ok)
        prestamos = listar_prestamos(conn)
        capitales = rows(conn.execute("SELECT * FROM capital ORDER BY fecha DESC, id DESC"))
        todas_ventas = ventas_listado(conn, limit=500)
        cxc_pendientes = []
        for v in todas_ventas:
            saldo = r2(float(v["total"] or 0) - float(v["pagado"] or 0))
            if v["estado_pago"] != "PAGADO" and saldo > 0.005:
                v_copy = dict(v)
                v_copy["saldo_pendiente"] = saldo
                cxc_pendientes.append(v_copy)
        ctx = base_ctx(request, "flujo_caja", "Flujo de Caja, P&L y Cuentas por Cobrar", conn, user)
        ctx.update({
            "anio": anio,
            "fase": fase_ok,
            "consolidado": consolidado,
            "anios": anios_disponibles(conn),
            "pnl": fin["pnl"],
            "flujo": fin["flujo"],
            "pnl_total": fin["pnl_total"],
            "flujo_total": fin["flujo_total"],
            "deuda_total": r2(sum(p["saldo_capital"] for p in prestamos)),
            "capitales": capitales,
            "total_capital": r2(sum(float(c["monto"] or 0) for c in capitales)),
            "cxc_pendientes": cxc_pendientes,
            "total_cxc": r2(sum(v["saldo_pendiente"] for v in cxc_pendientes)),
        })
        return templates.TemplateResponse(request, "flujo_caja.html", ctx)


# =============================================================================
# FINANZAS V2.0: PRÉSTAMOS/AMORTIZACIONES, PERSONAL Y ARCHIVO DIGITAL
# =============================================================================
@router.get("/finanzas", response_class=HTMLResponse)
def finanzas_page(request: Request):
    with db_session() as conn:
        user = require_module(request, conn, "finanzas")
        prestamos = listar_prestamos(conn)
        personal = rows(conn.execute("SELECT * FROM planilla_pagos ORDER BY fecha_pago DESC, id DESC"))
        docs = rows(conn.execute(
            "SELECT d.*, c.prov_nombre, c.serie, c.numero, l.codigo AS lote_codigo "
            "FROM documentos_digitales d "
            "LEFT JOIN compras c ON c.id=d.compra_id "
            "LEFT JOIN lotes l ON l.id=d.lote_id "
            "ORDER BY d.fecha DESC, d.id DESC"
        ))
        ctx = base_ctx(request, "finanzas", "Finanzas, Préstamos, Personal y Archivo Digital", conn, user)
        ctx.update({
            "prestamos": prestamos,
            "deuda_total": r2(sum(p["saldo_capital"] for p in prestamos)),
            "personal": personal,
            "total_personal": r2(sum(p["neto_pagar"] for p in personal)),
            "documentos": docs,
            "compras": rows(conn.execute("SELECT id, fecha, tipo_doc, serie, numero, prov_nombre, total FROM compras ORDER BY fecha DESC LIMIT 50")),
            "lotes": rows(conn.execute("SELECT id, codigo, fecha FROM lotes ORDER BY fecha DESC LIMIT 50")),
            "MEDIOS_PAGO_COMPRA": MEDIOS_PAGO_COMPRA,
        })
        return templates.TemplateResponse(request, "finanzas.html", ctx)


@router.post("/finanzas/prestamos")
def post_crear_prestamo(
    request: Request, nombre: str = Form(...), tipo: str = Form("BANCARIO"),
    entidad: str = Form(""), fecha_desembolso: str = Form(...),
    monto: float = Form(...), tasa_anual: float = Form(0.0),
    plazo_meses: int = Form(...), observaciones: str = Form(""),
):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "finanzas")
            pid = crear_prestamo(conn, {
                "nombre": nombre, "tipo": tipo, "entidad": entidad,
                "fecha_desembolso": fecha_desembolso, "monto": monto,
                "tasa_anual": tasa_anual, "plazo_meses": plazo_meses, "observaciones": observaciones,
            })
            security.log_audit(conn, user, "finanzas", "CREAR", "prestamo", pid,
                               f"Préstamo {nombre} ({entidad}) S/ {monto:.2f} a {plazo_meses}m")
        return redir("/finanzas", msg="Préstamo y tabla de amortización creados (impacta Flujo de Caja).")
    except BusinessError as e:
        return redir("/finanzas", err=str(e))


@router.post("/finanzas/prestamos/cuota/{cuota_id}/pagar")
def post_pagar_cuota(
    request: Request, cuota_id: int, fecha_pago: str = Form(...), medio_pago: str = Form("TRANSFERENCIA"),
):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "finanzas")
            pagar_cuota_prestamo(conn, cuota_id, fecha_pago, medio_pago)
            security.log_audit(conn, user, "finanzas", "PAGAR", "prestamo_cuota", cuota_id,
                               f"Pagó cuota #{cuota_id} el {fecha_pago}")
        return redir("/finanzas", msg="Cuota pagada y descontada del Flujo de Caja.")
    except BusinessError as e:
        return redir("/finanzas", err=str(e))


@router.post("/finanzas/prestamos/cuota/{cuota_id}/revertir")
def post_revertir_cuota(request: Request, cuota_id: int):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "finanzas")
            revertir_pago_cuota_prestamo(conn, cuota_id)
            security.log_audit(conn, user, "finanzas", "REVERTIR", "prestamo_cuota", cuota_id,
                               f"Revirtió pago de cuota #{cuota_id}")
        return redir("/finanzas", msg="Pago de cuota revertido a PENDIENTE.")
    except BusinessError as e:
        return redir("/finanzas", err=str(e))


@router.post("/finanzas/prestamos/{prestamo_id}/eliminar")
def post_eliminar_prestamo(request: Request, prestamo_id: int):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "finanzas")
            eliminar_prestamo(conn, prestamo_id)
            security.log_audit(conn, user, "finanzas", "ELIMINAR", "prestamo", prestamo_id, f"Eliminó préstamo #{prestamo_id}")
        return redir("/finanzas", msg="Préstamo eliminado.")
    except BusinessError as e:
        return redir("/finanzas", err=str(e))


@router.post("/finanzas/personal")
def post_pago_personal(
    request: Request, fecha_pago: str = Form(...), periodo: str = Form(...),
    empleado: str = Form(...), dni: str = Form(""), cargo: str = Form(""),
    tipo_pago: str = Form("SALARIO"), centro_costo: str = Form("PLANTA_COGS"),
    monto_base: float = Form(...), bonificacion: float = Form(0.0), descuento: float = Form(0.0),
    medio_pago: str = Form("TRANSFERENCIA"), nro_operacion: str = Form(""),
):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "finanzas")
            pid = registrar_pago_personal(conn, {
                "fecha_pago": fecha_pago, "periodo": periodo, "empleado": empleado, "dni": dni,
                "cargo": cargo, "tipo_pago": tipo_pago, "centro_costo": centro_costo,
                "monto_base": monto_base, "bonificacion": bonificacion, "descuento": descuento,
                "medio_pago": medio_pago, "nro_operacion": nro_operacion,
            })
            security.log_audit(conn, user, "finanzas", "CREAR", "planilla_pago", pid,
                               f"Pago personal {empleado} ({tipo_pago}) Neto S/ {monto_base + bonificacion - descuento:.2f}")
        return redir("/finanzas", msg="Pago de personal registrado y enlazado a Gastos/Planilla.")
    except BusinessError as e:
        return redir("/finanzas", err=str(e))


@router.post("/finanzas/personal/{pago_id}/eliminar")
def post_eliminar_pago_personal(request: Request, pago_id: int):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "finanzas")
            eliminar_pago_personal(conn, pago_id)
            security.log_audit(conn, user, "finanzas", "ELIMINAR", "planilla_pago", pago_id, f"Eliminó pago personal #{pago_id}")
        return redir("/finanzas", msg="Pago de personal eliminado.")
    except BusinessError as e:
        return redir("/finanzas", err=str(e))


@router.post("/finanzas/documentos")
async def post_subir_documento(
    request: Request, fecha: str = Form(...), categoria: str = Form(...),
    titulo: str = Form(...), compra_id: Optional[str] = Form(None),
    lote_id: Optional[str] = Form(None), notas: str = Form(""),
    archivo: UploadFile = File(...),
):
    with db_session() as conn:
        user = require_module(request, conn, "documentos")
    ext = Path(archivo.filename or "").suffix.lower()
    if ext not in ALLOWED_DOC_EXT:
        return redir("/finanzas", err="Formato no soportado. Suba PDF, PNG, JPG o WEBP.")
    if (user.get("rol") or "").upper() != "ADMIN" and categoria.strip().upper() != "CERT_SANITARIO":
        raise HTTPException(403, "Solo un Administrador puede subir documentos financieros o contratos.")
    data = await read_upload_limited(archivo, 15 * 1024 * 1024)
    try:
        safe_mime = validate_file_magic(data, ext)
    except ValueError as e:
        return redir("/finanzas", err=str(e))
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    safe_name = sanitize_filename(archivo.filename or f"doc{ext}")
    (DOCS_DIR / safe_name).write_bytes(data)

    with db_session() as conn:
        did = conn.execute(
            "INSERT INTO documentos_digitales(fecha, categoria, titulo, filename, nombre_original, mime_type, "
            "tamano_bytes, compra_id, lote_id, notas, subido_por) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (fecha, categoria, titulo.strip(), safe_name, Path(archivo.filename or safe_name).name,
             safe_mime, len(data),
             int(compra_id) if compra_id else None, int(lote_id) if lote_id else None,
             notas.strip(), user["usuario"]),
        ).lastrowid
        security.log_audit(conn, user, "finanzas", "CREAR", "documento_digital", did,
                           f"Subió {categoria}: {titulo}")
    return redir("/finanzas", msg="Documento archivado digitalmente.")


@router.get("/finanzas/documentos/{doc_id}/ver")
def ver_documento_digital(request: Request, doc_id: int):
    with db_session() as conn:
        user = require_module(request, conn, "documentos")
        doc = conn.execute("SELECT * FROM documentos_digitales WHERE id=?", (doc_id,)).fetchone()
        if not doc:
            raise HTTPException(404, "Documento no encontrado.")
        if (user.get("rol") or "").upper() != "ADMIN":
            if (doc["categoria"] or "").upper() != "CERT_SANITARIO" and doc["subido_por"] != user.get("usuario"):
                raise HTTPException(403, "No tienes permiso para ver este documento financiero.")
        docs_root = DOCS_DIR.resolve()
        path = (docs_root / Path(doc["filename"]).name).resolve()
        if not path.is_relative_to(docs_root) or not path.exists():
            raise HTTPException(404, "Archivo físico no encontrado.")
        return FileResponse(path, media_type=safe_mime_for_filename(doc["filename"]),
                            filename=Path(doc["nombre_original"] or doc["filename"]).name)


@router.post("/finanzas/documentos/{doc_id}/eliminar")
def post_eliminar_documento(request: Request, doc_id: int):
    with db_session() as conn:
        user = require_module(request, conn, "documentos")
        doc = conn.execute("SELECT * FROM documentos_digitales WHERE id=?", (doc_id,)).fetchone()
        if doc:
            if (user.get("rol") or "").upper() != "ADMIN":
                if (doc["categoria"] or "").upper() != "CERT_SANITARIO" and doc["subido_por"] != user.get("usuario"):
                    raise HTTPException(403, "No tienes permiso para eliminar este documento.")
            docs_root = DOCS_DIR.resolve()
            f = (docs_root / Path(doc["filename"]).name).resolve()
            if f.is_relative_to(docs_root) and f.exists():
                f.unlink()
            conn.execute("DELETE FROM documentos_digitales WHERE id=?", (doc_id,))
            security.log_audit(conn, user, "finanzas", "ELIMINAR", "documento_digital", doc_id,
                               f"Eliminó documento {doc['titulo']}")
    return redir("/finanzas", msg="Documento eliminado.")


# =============================================================================
# RENTABILIDAD Y COSTO UNITARIO EVOLUTIVO POR PRODUCTO
# =============================================================================
@router.get("/rentabilidad", response_class=HTMLResponse)
def rentabilidad_page(
    request: Request,
    anio: Optional[int] = None,
    periodo: str = "ANUAL",
    producto: Optional[str] = None,
):
    with db_session() as conn:
        user = require_module(request, conn, "finanzas")
        data = analisis_rentabilidad_productos(conn, anio=anio, periodo=periodo, producto_sel=producto)
        per_hielo = (
            f"{periodo[:4]}-{periodo[4:]}"
            if periodo and periodo != "ANUAL" and len(periodo) == 6
            else "TODOS"
        )
        ctx = base_ctx(request, "rentabilidad", "Costos y Rentabilidad por Producto", conn, user)
        ctx.update(data)
        ctx["costo_hielo"] = calcular_costo_real_bolsa(conn, per_hielo)
        return templates.TemplateResponse(request, "rentabilidad.html", ctx)


@router.post("/rentabilidad/config")
def post_rentabilidad_config(
    request: Request,
    producto_codigo: str = Form(...),
    costo_prod_estimado: float = Form(0.0),
    costo_venta_extra: float = Form(0.0),
    margen_objetivo_pct: float = Form(35.0),
    notas: str = Form(""),
):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "finanzas")
            guardar_config_costo_producto(conn, producto_codigo, {
                "costo_prod_estimado": costo_prod_estimado,
                "costo_venta_extra": costo_venta_extra,
                "margen_objetivo_pct": margen_objetivo_pct,
                "notas": notas,
            })
            sincronizar_historial_costos(conn)
            security.log_audit(
                conn, user, "finanzas", "EDITAR", "producto_costo", producto_codigo,
                f"Configuró costo base/margen para {producto_codigo} (Est. S/ {costo_prod_estimado:.2f}, Reparto S/ {costo_venta_extra:.2f}, Obj. {margen_objetivo_pct:.1f}%)",
            )
        return redir("/rentabilidad", msg=f"Parámetros de costo y margen guardados para {producto_codigo}.")
    except BusinessError as e:
        return redir("/rentabilidad", err=str(e))


@router.post("/rentabilidad/recalcular")
def post_rentabilidad_recalcular(request: Request):
    with db_session() as conn:
        user = require_module(request, conn, "finanzas")
        n = sincronizar_historial_costos(conn)
        security.log_audit(conn, user, "finanzas", "RECALCULAR", "costos_productos", str(n),
                           f"Recalculó histórico evolutivo de costos ({n} registros)")
    return redir("/rentabilidad", msg=f"Histórico de costos unitarios actualizado ({n} registros).")
