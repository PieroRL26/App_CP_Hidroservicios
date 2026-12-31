"""routers/produccion.py - Módulos 1 y 2: Producción 300 LPH, Inventario, Calidad e Inocuidad."""
from __future__ import annotations

from datetime import date
from typing import Dict, Optional

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

import security
from database import db_session, rows
from hielo_ops import listar_maquinas_hielo, stock_hielo_por_ubicacion
from models import (
    ENCARGADOS_CALIDAD,
    LIMITES_MICRO,
    LIMITES_VMA,
    PARAMETROS_QC,
    PRODUCTOS_HIELO,
    PUNTOS_MUESTREO,
    TIPOS_MOV_HIELO,
    UBICACIONES_HIELO,
    LavadoIn,
    LineaLote,
    LoteIn,
)
from routers.deps import base_ctx, redir, require_module, safe_next_url, templates, to_float
from services import (
    BusinessError,
    actualizar_descarga,
    actualizar_item,
    actualizar_lote,
    actualizar_micro,
    actualizar_qc_lectura,
    ajustar_inventario,
    bom_listado,
    capacidad_bom_productos,
    crear_item,
    crear_lote,
    descartar_lote,
    eliminar_bom_item,
    eliminar_descarga,
    eliminar_item,
    eliminar_lote,
    eliminar_micro,
    eliminar_qc_lectura,
    flota_disponible,
    guardar_bom_item,
    kardex_insumo,
    liberar_lote_directo,
    liberar_tras_reanalisis,
    listar_insumos_hielo,
    registrar_ingreso_insumo_directo,
    stock_hielo_actual,
    lotes_listado,
    registrar_descarga,
    registrar_micro,
    registrar_qc,
    siguiente_codigo_lote,
    stock_producto_terminado,
)

router = APIRouter()


def _build_lote_in(
    fecha: str, hora_inicio: str, hora_fin: str, turno: str, operador: str,
    agua_cruda_l: float, permeado_l: float,
    qty_agua10: int, merma_agua10: int,
    qty_bid20c: int, merma_bid20c: int,
    qty_bid20r: int, merma_bid20r: int,
    lav_recibidos: int, lav_aptos: int, lav_contaminados: int, lav_deformados: int,
    lav_detergente: float, lav_sanitizante: float, lav_ppm: Optional[str], lav_min: Optional[str],
    observaciones: str,
    omitir_bloqueo_calidad: bool = False,
    encargado_liberacion: str = "",
) -> LoteIn:
    lineas = [
        LineaLote(producto="AGUA10", cantidad=qty_agua10, merma=merma_agua10),
        LineaLote(producto="BID20C", cantidad=qty_bid20c, merma=merma_bid20c),
        LineaLote(producto="BID20R", cantidad=qty_bid20r, merma=merma_bid20r),
    ]
    lav = None
    if qty_bid20r + merma_bid20r > 0 or lav_recibidos > 0:
        lav = LavadoIn(
            recibidos=lav_recibidos, aptos=lav_aptos,
            rechazados_contaminados=lav_contaminados, rechazados_deformados=lav_deformados,
            detergente_l=lav_detergente, sanitizante_l=lav_sanitizante,
            concentracion_ppm=to_float(lav_ppm), tiempo_contacto_min=to_float(lav_min),
            responsable=operador,
        )
    return LoteIn(
        fecha=fecha, hora_inicio=hora_inicio, hora_fin=hora_fin, turno=turno,
        operador=operador, agua_cruda_l=agua_cruda_l, permeado_l=permeado_l,
        observaciones=observaciones, lineas=lineas, lavado=lav,
        omitir_bloqueo_calidad=omitir_bloqueo_calidad,
        encargado_liberacion=(encargado_liberacion or "").strip(),
    )


@router.get("/produccion", response_class=HTMLResponse)
def produccion_page(request: Request):
    with db_session() as conn:
        user = require_module(request, conn, "produccion")
        ctx = base_ctx(request, "produccion", "Producción 300 LPH, Lotes y Rotulado", conn, user)
        hoy = date.today().isoformat()
        lotes = lotes_listado(conn)
        lav_map = {lv["lote_id"]: lv for lv in rows(conn.execute("SELECT * FROM lavados"))}
        for l in lotes:
            l["lavado"] = lav_map.get(l["id"])
        ctx.update({
            "lotes": lotes,
            "stock_pt": stock_producto_terminado(conn),
            "items": rows(conn.execute("SELECT * FROM items ORDER BY tipo, nombre")),
            "next_code": siguiente_codigo_lote(conn, hoy),
            "lavados": rows(conn.execute(
                "SELECT lv.*, l.codigo FROM lavados lv JOIN lotes l ON l.id=lv.lote_id ORDER BY lv.id DESC LIMIT 30"
            )),
            "ENCARGADOS_CALIDAD": ENCARGADOS_CALIDAD,
        })
        return templates.TemplateResponse(request, "produccion.html", ctx)


@router.post("/produccion/lotes")
def post_lote_form(
    request: Request,
    fecha: str = Form(...), hora_inicio: str = Form(...), hora_fin: str = Form(...),
    turno: str = Form("Mañana"), operador: str = Form(...),
    agua_cruda_l: float = Form(...), permeado_l: float = Form(...),
    qty_agua10: int = Form(0), merma_agua10: int = Form(0),
    qty_bid20c: int = Form(0), merma_bid20c: int = Form(0),
    qty_bid20r: int = Form(0), merma_bid20r: int = Form(0),
    lav_recibidos: int = Form(0), lav_aptos: int = Form(0),
    lav_contaminados: int = Form(0), lav_deformados: int = Form(0),
    lav_detergente: float = Form(0.0), lav_sanitizante: float = Form(0.0),
    lav_ppm: Optional[str] = Form(None), lav_min: Optional[str] = Form(None),
    observaciones: str = Form(""),
    omitir_bloqueo_calidad: Optional[str] = Form(None),
    encargado_liberacion: str = Form(""),
):
    omitir = bool(omitir_bloqueo_calidad)
    payload = _build_lote_in(
        fecha, hora_inicio, hora_fin, turno, operador, agua_cruda_l, permeado_l,
        qty_agua10, merma_agua10, qty_bid20c, merma_bid20c, qty_bid20r, merma_bid20r,
        lav_recibidos, lav_aptos, lav_contaminados, lav_deformados,
        lav_detergente, lav_sanitizante, lav_ppm, lav_min, observaciones,
        omitir_bloqueo_calidad=omitir,
        encargado_liberacion=encargado_liberacion,
    )
    try:
        with db_session() as conn:
            user = require_module(request, conn, "produccion")
            lid = crear_lote(conn, payload)
            cod = conn.execute("SELECT codigo FROM lotes WHERE id=?", (lid,)).fetchone()[0]
            detalle = f"Creó lote {cod} ({permeado_l:g} L permeado)"
            if omitir:
                detalle += f" · Liberado sin bloqueo QC por {encargado_liberacion.strip()}"
            security.log_audit(conn, user, "produccion", "CREAR", "lote", lid, detalle)
        msg_ok = (
            f"Lote {cod} registrado y LIBERADO por {encargado_liberacion.strip()}."
            if omitir else f"Lote {cod} registrado. Pase a Calidad para liberar."
        )
        return redir("/produccion", msg=msg_ok)
    except BusinessError as e:
        return redir("/produccion", err=str(e))


@router.post("/produccion/lotes/{lote_id}/editar")
def post_editar_lote(
    request: Request, lote_id: int,
    fecha: str = Form(...), hora_inicio: str = Form(...), hora_fin: str = Form(...),
    turno: str = Form("Mañana"), operador: str = Form(...),
    agua_cruda_l: float = Form(...), permeado_l: float = Form(...),
    qty_agua10: int = Form(0), merma_agua10: int = Form(0),
    qty_bid20c: int = Form(0), merma_bid20c: int = Form(0),
    qty_bid20r: int = Form(0), merma_bid20r: int = Form(0),
    lav_recibidos: int = Form(0), lav_aptos: int = Form(0),
    lav_contaminados: int = Form(0), lav_deformados: int = Form(0),
    lav_detergente: float = Form(0.0), lav_sanitizante: float = Form(0.0),
    lav_ppm: Optional[str] = Form(None), lav_min: Optional[str] = Form(None),
    observaciones: str = Form(""),
    omitir_bloqueo_calidad: Optional[str] = Form(None),
    encargado_liberacion: str = Form(""),
):
    omitir = bool(omitir_bloqueo_calidad)
    payload = _build_lote_in(
        fecha, hora_inicio, hora_fin, turno, operador, agua_cruda_l, permeado_l,
        qty_agua10, merma_agua10, qty_bid20c, merma_bid20c, qty_bid20r, merma_bid20r,
        lav_recibidos, lav_aptos, lav_contaminados, lav_deformados,
        lav_detergente, lav_sanitizante, lav_ppm, lav_min, observaciones,
        omitir_bloqueo_calidad=omitir,
        encargado_liberacion=encargado_liberacion,
    )
    try:
        with db_session() as conn:
            user = require_module(request, conn, "produccion")
            actualizar_lote(conn, lote_id, payload)
            cod = conn.execute("SELECT codigo FROM lotes WHERE id=?", (lote_id,)).fetchone()[0]
            security.log_audit(conn, user, "produccion", "EDITAR", "lote", lote_id,
                               f"Editó lote {cod}" + (f" · Liberado por {encargado_liberacion.strip()}" if omitir else " (re-evaluación sanitaria activada)"))
        msg_ok = (
            f"Lote {cod} actualizado y LIBERADO por {encargado_liberacion.strip()}."
            if omitir else f"Lote {cod} actualizado y enviado a revalidación en Calidad."
        )
        return redir("/produccion", msg=msg_ok)
    except BusinessError as e:
        return redir("/produccion", err=str(e))


@router.post("/produccion/lotes/{lote_id}/eliminar")
def post_eliminar_lote(request: Request, lote_id: int):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "produccion")
            row = conn.execute("SELECT codigo FROM lotes WHERE id=?", (lote_id,)).fetchone()
            eliminar_lote(conn, lote_id)
            security.log_audit(conn, user, "produccion", "ELIMINAR", "lote", lote_id,
                               f"Eliminó lote {row['codigo'] if row else lote_id}")
        return redir("/produccion", msg="Lote eliminado y stock de insumos revertido.")
    except BusinessError as e:
        return redir("/produccion", err=str(e))


@router.get("/lote/{lote_id}/rotulo", response_class=HTMLResponse)
def rotulo_page(request: Request, lote_id: int):
    with db_session() as conn:
        user = require_module(request, conn, "produccion")
        lote = conn.execute("SELECT * FROM lotes WHERE id=?", (lote_id,)).fetchone()
        if not lote:
            raise HTTPException(404, "Lote no encontrado")
        ctx = base_ctx(request, "produccion", f"Rótulo {lote['codigo']}", conn, user)
        ctx["lote"] = dict(lote)
        ctx["lineas"] = rows(conn.execute("SELECT * FROM lote_lineas WHERE lote_id=?", (lote_id,)))
        return templates.TemplateResponse(request, "rotulo.html", ctx)


@router.post("/api/lotes")
def api_crear_lote(request: Request, payload: LoteIn):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "produccion")
            lid = crear_lote(conn, payload)
            security.log_audit(conn, user, "produccion", "CREAR", "lote", lid, f"API creó lote #{lid}")
            return {"ok": True, "lote_id": lid}
    except BusinessError as e:
        raise HTTPException(400, str(e))


# =============================================================================
# INVENTARIO
# =============================================================================
@router.get("/inventario", response_class=HTMLResponse)
@router.get("/almacen", response_class=HTMLResponse)
def inventario_page(request: Request, item_id: Optional[str] = None):
    filtro_id = int(item_id) if (item_id and item_id.isdigit()) else None
    with db_session() as conn:
        user = require_module(request, conn, "inventario")
        ctx = base_ctx(request, "inventario", "Almacén, Stock y Recetas BOM", conn, user)
        hielo_ins_data = listar_insumos_hielo(conn, limit_movs=40)
        hielo_movs = rows(conn.execute(
            "SELECT m.*, mq.nombre AS maquina_nombre "
            "FROM hielo_stock_mov m LEFT JOIN hielo_maquinas mq ON mq.id = m.maquina_id "
            "ORDER BY m.fecha DESC, m.id DESC LIMIT 40"
        ))
        ctx.update({
            "items": rows(conn.execute("SELECT * FROM items ORDER BY tipo, nombre")),
            "kardex": kardex_insumo(conn, item_id=filtro_id, limit=180),
            "filtro_item_id": filtro_id,
            "bom_lista": bom_listado(conn),
            "capacidad_bom": capacidad_bom_productos(conn),
            "hielo_insumos_data": hielo_ins_data,
            "hielo_stock_map": {x["codigo"]: float(x["stock_actual"] or 0) for x in hielo_ins_data.get("items", [])},
            "stock_hielo": stock_hielo_actual(conn),
            "stock_ubicaciones": stock_hielo_por_ubicacion(conn),
            "hielo_movs": hielo_movs,
            "maquinas_hielo": listar_maquinas_hielo(conn),
            "PRODUCTOS_HIELO": PRODUCTOS_HIELO,
            "TIPOS_MOV_HIELO": TIPOS_MOV_HIELO,
            "UBICACIONES_HIELO": UBICACIONES_HIELO,
            "todos_productos": rows(conn.execute("SELECT codigo, nombre, sku, categoria FROM productos WHERE activo=1 ORDER BY orden, codigo")),
            "MEDIOS_PAGO_GASTO": ["EFECTIVO", "YAPE_PLIN", "TRANSFERENCIA", "TARJETA"],
            "activos_aux": rows(conn.execute(
                "SELECT * FROM activos WHERE categoria IN ('PALETS','FLOTA_BIDONES','DISPENSADORES') ORDER BY id"
            )),
            "flota_bidon": flota_disponible(conn, "BIDON20"),
            "flota_disp": flota_disponible(conn, "DISPENSADOR"),
        })
        return templates.TemplateResponse(request, "inventario.html", ctx)


@router.post("/inventario/ingreso")
def post_ingreso_inventario(
    request: Request,
    item_id: int = Form(...),
    fecha: str = Form(...),
    cantidad: float = Form(...),
    costo_total: float = Form(0.0),
    referencia: str = Form("Compra / Ingreso directo"),
    proveedor: str = Form(""),
    medio_pago: str = Form("EFECTIVO"),
    registrar_gasto: Optional[str] = Form(None),
):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "inventario")
            reg_g = str(registrar_gasto or "").strip().lower() in ("1", "on", "true", "si")
            info = registrar_ingreso_insumo_directo(
                conn,
                item_id=item_id,
                fecha=fecha,
                cantidad=cantidad,
                costo_total=costo_total,
                referencia=referencia,
                registrar_gasto_rapido=reg_g,
                proveedor=proveedor,
                medio_pago=medio_pago,
                creado_por=user.get("usuario", ""),
            )
            security.log_audit(
                conn, user, "inventario", "INGRESO", "item", item_id,
                f"Ingreso {info['cantidad']:g}x {info['codigo']} ({referencia})"
                + (" [+gasto rápido]" if reg_g else ""),
            )
        sync_txt = " (sincronizado con Empaque Hielo)" if info["sincronizado_hielo"] else ""
        return redir("/inventario", msg=f"Ingreso registrado: +{info['cantidad']:g} {info['nombre']}{sync_txt}.")
    except (BusinessError, ValueError) as e:
        return redir("/inventario", err=str(e))


@router.get("/inventario/kardex.csv")
def exportar_kardex_csv(request: Request, item_id: Optional[str] = None):
    import csv, io
    filtro_id = int(item_id) if (item_id and item_id.isdigit()) else None
    with db_session() as conn:
        require_module(request, conn, "inventario")
        data = kardex_insumo(conn, item_id=filtro_id, limit=1000)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Fecha", "Codigo", "Insumo", "Tipo", "Entrada", "Salida", "Saldo Cant.", "Unidad", "Costo Unit. (S/)", "Valor Mov. (S/)", "Saldo Valorizado (S/)", "Referencia"])
    def _csv_safe(val):
        if isinstance(val, str) and val.startswith(("=", "+", "-", "@", "\t", "\r")):
            return "'" + val
        return val
    for r in data:
        w.writerow([_csv_safe(r["fecha"]), _csv_safe(r["codigo"]), _csv_safe(r["nombre"]), _csv_safe(r["tipo"]), f"{r['entrada']:.2f}", f"{r['salida']:.2f}",
                    f"{r['saldo_cant']:.2f}", _csv_safe(r["unidad"]), f"{r['costo_unit']:.4f}", f"{r['valor_mov']:.2f}",
                    f"{r['saldo_valor']:.2f}", _csv_safe(r["referencia"])])
    return Response(
        content=b"\xef\xbb\xbf" + buf.getvalue().encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="kardex_inventario_acqua.csv"'},
    )


@router.post("/inventario/bom/guardar")
def post_guardar_bom(
    request: Request,
    producto_codigo: str = Form(...),
    item_codigo: str = Form(...),
    cantidad: float = Form(1.0),
):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "inventario")
            guardar_bom_item(conn, producto_codigo, item_codigo, cantidad)
            security.log_audit(conn, user, "inventario", "EDITAR", "bom", producto_codigo,
                               f"BOM {producto_codigo}: {cantidad}x {item_codigo}")
        return redir("/inventario", msg=f"Receta BOM actualizada: {producto_codigo} → {cantidad:g}x {item_codigo}.")
    except BusinessError as e:
        return redir("/inventario", err=str(e))


@router.post("/inventario/bom/{bom_id}/eliminar")
def post_eliminar_bom(request: Request, bom_id: int):
    with db_session() as conn:
        user = require_module(request, conn, "inventario")
        eliminar_bom_item(conn, bom_id)
        security.log_audit(conn, user, "inventario", "ELIMINAR", "bom", bom_id, f"Eliminó línea BOM #{bom_id}")
    return redir("/inventario", msg="Insumo quitado de la receta BOM.")


@router.post("/inventario/ajustar")
def post_ajustar_inventario(
    request: Request, item_id: int = Form(...), fecha: str = Form(...),
    tipo: str = Form(...), cantidad: float = Form(...), motivo: str = Form(""),
):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "inventario")
            ajustar_inventario(conn, item_id, fecha, cantidad, tipo, motivo)
            security.log_audit(conn, user, "inventario", "AJUSTAR", "item", item_id,
                               f"{tipo} de {cantidad} und ({motivo})")
        return redir("/inventario", msg="Movimiento de inventario registrado.")
    except BusinessError as e:
        return redir("/inventario", err=str(e))


@router.post("/inventario/item/guardar")
def post_guardar_item(
    request: Request,
    item_id: Optional[str] = Form(None),
    codigo: str = Form(""),
    nombre: str = Form(...),
    tipo: str = Form("ENVASE"),
    unidad: str = Form("und"),
    stock_minimo: float = Form(0),
    cuenta_pcge: str = Form("2611"),
    stock: float = Form(0),
    costo_promedio: float = Form(0),
):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "inventario")
            if item_id:
                actualizar_item(conn, int(item_id), {
                    "nombre": nombre, "tipo": tipo, "unidad": unidad,
                    "stock_minimo": stock_minimo, "cuenta_pcge": cuenta_pcge,
                })
                security.log_audit(conn, user, "inventario", "EDITAR", "item", item_id, f"Editó insumo {nombre}")
                msg = "Insumo actualizado."
            else:
                iid = crear_item(conn, {
                    "codigo": codigo, "nombre": nombre, "tipo": tipo, "unidad": unidad,
                    "stock": stock, "costo_promedio": costo_promedio,
                    "stock_minimo": stock_minimo, "cuenta_pcge": cuenta_pcge,
                })
                security.log_audit(conn, user, "inventario", "CREAR", "item", iid, f"Creó insumo {codigo} - {nombre}")
                msg = f"Insumo {codigo.upper()} creado."
        return redir("/inventario", msg=msg)
    except BusinessError as e:
        return redir("/inventario", err=str(e))


@router.post("/inventario/item/{item_id}/eliminar")
def post_eliminar_item(request: Request, item_id: int):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "inventario")
            eliminar_item(conn, item_id)
            security.log_audit(conn, user, "inventario", "ELIMINAR", "item", item_id, f"Eliminó insumo #{item_id}")
        return redir("/inventario", msg="Insumo eliminado.")
    except BusinessError as e:
        return redir("/inventario", err=str(e))


# =============================================================================
# MÓDULO 2: CALIDAD
# =============================================================================
@router.get("/calidad", response_class=HTMLResponse)
def calidad_page(request: Request):
    with db_session() as conn:
        user = require_module(request, conn, "calidad")
        lotes = lotes_listado(conn)
        lecturas = rows(conn.execute(
            "SELECT q.*, l.codigo FROM qc_lecturas q JOIN lotes l ON l.id=q.lote_id ORDER BY q.id DESC LIMIT 80"
        ))
        puntos_por_lote: Dict[int, Dict[str, Dict]] = {}
        for q in lecturas:
            puntos_por_lote.setdefault(q["lote_id"], {})[q["punto"]] = q
        ctx = base_ctx(request, "calidad", "Control de Calidad e Inocuidad", conn, user)
        ctx.update({
            "lotes": lotes, "lecturas": lecturas, "puntos_por_lote": puntos_por_lote,
            "micros": rows(conn.execute(
                "SELECT m.*, l.codigo FROM micro_analisis m LEFT JOIN lotes l ON l.id=m.lote_id ORDER BY m.fecha DESC, m.id DESC"
            )),
            "descargas": rows(conn.execute(
                "SELECT d.*, l.codigo FROM descargas d LEFT JOIN lotes l ON l.id=d.lote_id ORDER BY d.fecha DESC, d.id DESC"
            )),
            "PUNTOS_MUESTREO": PUNTOS_MUESTREO, "PARAMETROS_QC": PARAMETROS_QC,
            "LIMITES_MICRO": LIMITES_MICRO, "LIMITES_VMA": LIMITES_VMA,
            "ENCARGADOS_CALIDAD": ENCARGADOS_CALIDAD,
        })
        return templates.TemplateResponse(request, "calidad.html", ctx)


@router.post("/calidad/lectura")
def post_qc_lectura(
    request: Request, lote_id: int = Form(...), punto: str = Form(...),
    fecha: str = Form(...), hora: str = Form("10:00"),
    ph: Optional[str] = Form(None), tds: Optional[str] = Form(None),
    conductividad: Optional[str] = Form(None), dureza: Optional[str] = Form(None),
    cloro: Optional[str] = Form(None), ozono: Optional[str] = Form(None),
    turbiedad: Optional[str] = Form(None), analista: str = Form(""),
):
    valores = {
        "ph": to_float(ph), "tds": to_float(tds), "conductividad": to_float(conductividad),
        "dureza": to_float(dureza), "cloro": to_float(cloro), "ozono": to_float(ozono),
        "turbiedad": to_float(turbiedad),
    }
    try:
        with db_session() as conn:
            user = require_module(request, conn, "calidad")
            res = registrar_qc(conn, lote_id, punto, fecha, hora, valores, analista)
            security.log_audit(conn, user, "calidad", "CREAR", "qc_lectura", lote_id,
                               f"Muestra {punto} -> {res['estado_lote']}")
        if res["conforme"]:
            return redir("/calidad", msg=f"Muestra conforme ({PUNTOS_MUESTREO[punto]['nombre']}). Estado del lote: {res['estado_lote']}.")
        return redir("/calidad", err=f"LOTE EN CUARENTENA: {', '.join(res['desviaciones'])}")
    except BusinessError as e:
        return redir("/calidad", err=str(e))


@router.post("/calidad/liberar/{lote_id}")
def post_liberar_lote(request: Request, lote_id: int, responsable: str = Form(...), justificacion: str = Form(...)):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "calidad")
            est = liberar_tras_reanalisis(conn, lote_id, responsable, justificacion)
            security.log_audit(conn, user, "calidad", "LIBERAR", "lote", lote_id,
                               f"Liberó lote tras reanálisis ({responsable}: {justificacion})")
        return redir("/calidad", msg=f"Lote liberado formalmente ({est}).")
    except BusinessError as e:
        return redir("/calidad", err=str(e))


@router.post("/calidad/liberar-directo/{lote_id}")
def post_liberar_directo(
    request: Request,
    lote_id: int,
    encargado: str = Form(...),
    motivo: str = Form(""),
    next_url: str = Form("/calidad"),
):
    dest = safe_next_url(next_url, "/calidad")
    try:
        with db_session() as conn:
            user = require_module(request, conn, "calidad")
            est = liberar_lote_directo(conn, lote_id, encargado, motivo)
            security.log_audit(
                conn, user, "calidad", "LIBERAR_DIRECTO", "lote", lote_id,
                f"Liberación directa sin bloqueo QC por {encargado.strip()}" + (f": {motivo.strip()}" if motivo.strip() else ""),
            )
        return redir(dest, msg=f"Lote liberado ({est}) bajo autorización de {encargado.strip()}.")
    except BusinessError as e:
        return redir(dest, err=str(e))


@router.post("/calidad/descartar/{lote_id}")
def post_descartar_lote(request: Request, lote_id: int, motivo: str = Form("Producto no conforme")):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "calidad")
            descartar_lote(conn, lote_id, motivo)
            security.log_audit(conn, user, "calidad", "DESCARTAR", "lote", lote_id, f"Descartó lote: {motivo}")
        return redir("/calidad", msg="Lote descartado y enviado a merma sanitaria.")
    except BusinessError as e:
        return redir("/calidad", err=str(e))


@router.post("/calidad/micro")
def post_micro(
    request: Request, lote_id: Optional[str] = Form(None), fecha: str = Form(...),
    laboratorio: str = Form(""), informe: str = Form(""), acreditado: Optional[str] = Form(None),
    coliformes_totales: Optional[str] = Form(None), coliformes_termotolerantes: Optional[str] = Form(None),
    e_coli: Optional[str] = Form(None), pseudomonas: Optional[str] = Form(None),
    heterotrofos: Optional[str] = Form(None), observaciones: str = Form(""),
):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "calidad")
            ok = registrar_micro(conn, {
                "lote_id": int(lote_id) if lote_id else None,
                "fecha": fecha, "laboratorio": laboratorio, "informe": informe,
                "acreditado": bool(acreditado),
                "coliformes_totales": to_float(coliformes_totales),
                "coliformes_termotolerantes": to_float(coliformes_termotolerantes),
                "e_coli": to_float(e_coli), "pseudomonas": to_float(pseudomonas),
                "heterotrofos": to_float(heterotrofos), "observaciones": observaciones,
            })
            security.log_audit(conn, user, "calidad", "CREAR", "micro", lote_id or "general",
                               f"Ensayo microbiológico {'CONFORME' if ok else 'NO CONFORME'}")
        return redir("/calidad", msg="Ensayo microbiológico CONFORME." if ok else "ALERTA: Ensayo microbiológico NO CONFORME (lote bloqueado).")
    except BusinessError as e:
        return redir("/calidad", err=str(e))


@router.post("/calidad/descarga")
def post_descarga(
    request: Request, fecha: str = Form(...), lote_id: Optional[str] = Form(None),
    volumen_m3: Optional[str] = Form(None), destino: str = Form("Alcantarillado SEDAPAL"),
    ph: Optional[str] = Form(None), temperatura: Optional[str] = Form(None),
    sst: Optional[str] = Form(None), aceites: Optional[str] = Form(None),
    dbo: Optional[str] = Form(None), observaciones: str = Form(""),
):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "calidad")
            ok = registrar_descarga(conn, {
                "fecha": fecha, "lote_id": int(lote_id) if lote_id else None,
                "volumen_m3": to_float(volumen_m3), "destino": destino,
                "ph": to_float(ph), "temperatura": to_float(temperatura),
                "sst": to_float(sst), "aceites": to_float(aceites), "dbo": to_float(dbo),
                "observaciones": observaciones,
            })
            security.log_audit(conn, user, "calidad", "CREAR", "descarga_vma", lote_id or "",
                               f"Descarga VMA {'conforme' if ok else 'fuera de VMA'}")
        return redir("/calidad", msg="Descarga VMA registrada." if ok else "ALERTA: Parámetro de descarga fuera de VMA.")
    except BusinessError as e:
        return redir("/calidad", err=str(e))


@router.post("/calidad/lectura/{reading_id}/editar")
def post_editar_qc_lectura(
    request: Request, reading_id: int, fecha: str = Form(...), hora: str = Form("10:00"),
    ph: Optional[str] = Form(None), tds: Optional[str] = Form(None),
    conductividad: Optional[str] = Form(None), dureza: Optional[str] = Form(None),
    cloro: Optional[str] = Form(None), ozono: Optional[str] = Form(None),
    turbiedad: Optional[str] = Form(None), analista: str = Form(""),
):
    valores = {
        "ph": to_float(ph), "tds": to_float(tds), "conductividad": to_float(conductividad),
        "dureza": to_float(dureza), "cloro": to_float(cloro), "ozono": to_float(ozono),
        "turbiedad": to_float(turbiedad),
    }
    try:
        with db_session() as conn:
            user = require_module(request, conn, "calidad")
            res = actualizar_qc_lectura(conn, reading_id, fecha, hora, valores, analista)
            security.log_audit(conn, user, "calidad", "EDITAR", "qc_lectura", reading_id,
                               f"Editó muestra #{reading_id} -> lote {res['estado_lote']}")
        if res["conforme"]:
            return redir("/calidad", msg=f"Lectura actualizada. Estado del lote: {res['estado_lote']}.")
        return redir("/calidad", err=f"LOTE EN CUARENTENA tras edición: {', '.join(res['desviaciones'])}")
    except BusinessError as e:
        return redir("/calidad", err=str(e))


@router.post("/calidad/lectura/{reading_id}/eliminar")
def post_eliminar_qc_lectura(request: Request, reading_id: int):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "calidad")
            eliminar_qc_lectura(conn, reading_id)
            security.log_audit(conn, user, "calidad", "ELIMINAR", "qc_lectura", reading_id, f"Eliminó lectura #{reading_id}")
        return redir("/calidad", msg="Lectura eliminada y estado del lote recalculado.")
    except BusinessError as e:
        return redir("/calidad", err=str(e))


@router.post("/calidad/micro/{micro_id}/editar")
def post_editar_micro(
    request: Request, micro_id: int, lote_id: Optional[str] = Form(None), fecha: str = Form(...),
    laboratorio: str = Form(""), informe: str = Form(""), acreditado: Optional[str] = Form(None),
    coliformes_totales: Optional[str] = Form(None), coliformes_termotolerantes: Optional[str] = Form(None),
    e_coli: Optional[str] = Form(None), pseudomonas: Optional[str] = Form(None),
    heterotrofos: Optional[str] = Form(None), observaciones: str = Form(""),
):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "calidad")
            ok = actualizar_micro(conn, micro_id, {
                "lote_id": int(lote_id) if lote_id else None, "fecha": fecha,
                "laboratorio": laboratorio, "informe": informe, "acreditado": bool(acreditado),
                "coliformes_totales": to_float(coliformes_totales),
                "coliformes_termotolerantes": to_float(coliformes_termotolerantes),
                "e_coli": to_float(e_coli), "pseudomonas": to_float(pseudomonas),
                "heterotrofos": to_float(heterotrofos), "observaciones": observaciones,
            })
            security.log_audit(conn, user, "calidad", "EDITAR", "micro", micro_id,
                               f"Editó ensayo micro #{micro_id} ({'CONFORME' if ok else 'NO CONFORME'})")
        return redir("/calidad", msg="Ensayo microbiológico actualizado.")
    except BusinessError as e:
        return redir("/calidad", err=str(e))


@router.post("/calidad/micro/{micro_id}/eliminar")
def post_eliminar_micro(request: Request, micro_id: int):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "calidad")
            eliminar_micro(conn, micro_id)
            security.log_audit(conn, user, "calidad", "ELIMINAR", "micro", micro_id, f"Eliminó ensayo micro #{micro_id}")
        return redir("/calidad", msg="Ensayo microbiológico eliminado.")
    except BusinessError as e:
        return redir("/calidad", err=str(e))


@router.post("/calidad/descarga/{log_id}/editar")
def post_editar_descarga(
    request: Request, log_id: int, fecha: str = Form(...), lote_id: Optional[str] = Form(None),
    volumen_m3: Optional[str] = Form(None), destino: str = Form("Alcantarillado SEDAPAL"),
    ph: Optional[str] = Form(None), temperatura: Optional[str] = Form(None),
    sst: Optional[str] = Form(None), aceites: Optional[str] = Form(None),
    dbo: Optional[str] = Form(None), observaciones: str = Form(""),
):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "calidad")
            ok = actualizar_descarga(conn, log_id, {
                "fecha": fecha, "lote_id": int(lote_id) if lote_id else None,
                "volumen_m3": to_float(volumen_m3), "destino": destino,
                "ph": to_float(ph), "temperatura": to_float(temperatura),
                "sst": to_float(sst), "aceites": to_float(aceites), "dbo": to_float(dbo),
                "observaciones": observaciones,
            })
            security.log_audit(conn, user, "calidad", "EDITAR", "descarga_vma", log_id,
                               f"Editó descarga #{log_id} ({'OK' if ok else 'FUERA VMA'})")
        return redir("/calidad", msg="Descarga VMA actualizada.")
    except BusinessError as e:
        return redir("/calidad", err=str(e))


@router.post("/calidad/descarga/{log_id}/eliminar")
def post_eliminar_descarga(request: Request, log_id: int):
    with db_session() as conn:
        user = require_module(request, conn, "calidad")
        eliminar_descarga(conn, log_id)
        security.log_audit(conn, user, "calidad", "ELIMINAR", "descarga_vma", log_id, f"Eliminó descarga #{log_id}")
    return redir("/calidad", msg="Registro de descarga eliminado.")
