"""
app.py - Aplicación web ERP ACQUA Nova (FastAPI + Jinja2 + SQLite).

Interconecta los 8 módulos en una sola arquitectura limpia:
  * /                  -> Módulo 7: Dashboard Ejecutivo de KPIs (tiempo real)
  * /produccion        -> Módulo 1: Producción 300 LPH, Lotes, BOM, Lavado y Rotulado
  * /inventario        -> Módulo 1: Inventario de Insumos/Envases de Consumo vs Activos
  * /calidad           -> Módulo 2: Calidad Fisicoquímica, Micro, VMA y Bloqueo Sanitario
  * /activos           -> Módulo 3: Activos Fijos (RYO S/ 25,000), Depreciación y Mantenimiento
  * /ventas            -> Módulo 4: Ventas Escalonadas, Clientes por Zona, CxC y Envases
  * /compras           -> Módulo 5: Compras/Gastos (01/03/02/1683), Capital, P&L vs Flujo
  * /tributario        -> Módulo 6: F.621, Anual RMT, TXT SUNAT (PLE/SIRE) y Excel
  * /radar-reposicion  -> Módulo 8: Radar de Reposición, Rutas por Zona, Fidelización y WhatsApp
"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote_plus

from fastapi import FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

import excel_exporter
import prediction_engine
import seed
import sunat_exporter
from database import DB_PATH, db_session, get_config, init_db, rows
from models import (
    CATEGORIAS_ACTIVO,
    CATEGORIAS_GASTO,
    LIMITES_MICRO,
    LIMITES_VMA,
    MEDIOS_PAGO_COMPRA,
    MEDIOS_PAGO_VENTA,
    PARAMETROS_QC,
    PRODUCTOS,
    PUNTOS_MUESTREO,
    TIPOS_DOC_COMPRA,
    TURNOS,
    ZONAS,
    LavadoIn,
    LineaLote,
    LoteIn,
    VentaIn,
)
from services import (
    BusinessError,
    activos_listado,
    ajustar_inventario,
    alertas_sistema,
    anular_venta,
    calcular_compra,
    clientes_listado,
    compras_listado,
    compute_kpis,
    cotizar_venta,
    crear_compra,
    crear_lote,
    crear_venta,
    descartar_lote,
    eliminar_compra,
    eliminar_lote,
    estado_planes,
    estado_resultados_y_flujo,
    flota_disponible,
    guardar_cliente,
    liberar_tras_reanalisis,
    lineas_disponibles,
    liquidacion_621,
    lotes_listado,
    movimiento_envase,
    periodos_activos,
    r2,
    rango_periodo,
    registrar_cobro,
    registrar_descarga,
    registrar_mantenimiento,
    registrar_micro,
    registrar_qc,
    regularizacion_anual,
    saldo_envases,
    siguiente_codigo_lote,
    stock_producto_terminado,
    tarifas,
    ventas_listado,
)

BASE_DIR = Path(__file__).resolve().parent


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    if os.environ.get("ERP_AUTO_SEED", "1") == "1":
        seed.seed_data()
    yield


app = FastAPI(title="ACQUA Nova ERP · Planta Agua 300 LPH", version="2.0.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


def _redir(path: str, msg: str = "", err: str = "") -> RedirectResponse:
    params = []
    if msg:
        params.append(f"msg={quote_plus(msg)}")
    if err:
        params.append(f"err={quote_plus(err)}")
    qs = ("?" + "&".join(params)) if params else ""
    return RedirectResponse(url=f"{path}{qs}", status_code=303)


def _ctx(request: Request, nav: str, title: str, conn) -> Dict[str, Any]:
    cfg = get_config(conn)
    alertas = alertas_sistema(conn)
    return {
        "request": request,
        "nav": nav,
        "title": title,
        "cfg": cfg,
        "hoy": date.today().isoformat(),
        "alertas": alertas,
        "msg": request.query_params.get("msg", ""),
        "err": request.query_params.get("err", ""),
        "PRODUCTOS": PRODUCTOS,
        "ZONAS": ZONAS,
        "TURNOS": TURNOS,
    }


def _to_float(val: Any) -> Optional[float]:
    if val is None:
        return None
    s = str(val).strip()
    if s == "":
        return None
    return float(s)


# =============================================================================
# HEALTHCHECK
# =============================================================================
@app.get("/health")
def health() -> Dict[str, str]:
    return {"status": "ok", "db": str(DB_PATH.name)}


# =============================================================================
# MÓDULO 7: DASHBOARD EJECUTIVO DE KPIs
# =============================================================================
@app.get("/", response_class=HTMLResponse)
def dashboard_page(
    request: Request,
    periodo: Optional[str] = None,
    d1: Optional[str] = None,
    d2: Optional[str] = None,
):
    with db_session() as conn:
        periodos = periodos_activos(conn)
        hoy = date.today()
        if d1 and d2:
            f1, f2 = d1, d2
            sel_periodo = "CUSTOM"
        elif periodo == "ALL" and periodos:
            f1, _ = rango_periodo(periodos[0])
            _, f2 = rango_periodo(periodos[-1])
            sel_periodo = "ALL"
        else:
            sel_periodo = periodo if periodo in periodos else (periodos[-1] if periodos else f"{hoy.year}{hoy.month:02d}")
            f1, f2 = rango_periodo(sel_periodo)
        kpis = compute_kpis(conn, f1, f2)
        radar_resumen = prediction_engine.calcular_radar(conn)["kpis"]
        ctx = _ctx(request, "dashboard", "Dashboard Ejecutivo de KPIs", conn)
        ctx.update({
            "kpis": kpis,
            "radar_resumen": radar_resumen,
            "periodos": periodos,
            "sel_periodo": sel_periodo,
            "d1": f1,
            "d2": f2,
        })
        return templates.TemplateResponse(request, "dashboard.html", ctx)


@app.get("/api/kpis")
def api_kpis(d1: Optional[str] = None, d2: Optional[str] = None):
    hoy = date.today()
    f1 = d1 or hoy.replace(day=1).isoformat()
    f2 = d2 or hoy.isoformat()
    with db_session() as conn:
        return compute_kpis(conn, f1, f2)


# =============================================================================
# MÓDULO 1: PRODUCCIÓN, LOTES (300 LPH), BOM Y ROTULADO
# =============================================================================
@app.get("/produccion", response_class=HTMLResponse)
def produccion_page(request: Request):
    with db_session() as conn:
        ctx = _ctx(request, "produccion", "Producción 300 LPH, Lotes y Rotulado", conn)
        hoy = date.today().isoformat()
        ctx.update({
            "lotes": lotes_listado(conn),
            "stock_pt": stock_producto_terminado(conn),
            "items": rows(conn.execute("SELECT * FROM items ORDER BY tipo, nombre")),
            "next_code": siguiente_codigo_lote(conn, hoy),
            "lavados": rows(conn.execute(
                "SELECT lv.*, l.codigo FROM lavados lv JOIN lotes l ON l.id=lv.lote_id ORDER BY lv.id DESC LIMIT 30"
            )),
        })
        return templates.TemplateResponse(request, "produccion.html", ctx)


@app.post("/produccion/lotes")
def post_lote_form(
    fecha: str = Form(...),
    hora_inicio: str = Form(...),
    hora_fin: str = Form(...),
    turno: str = Form("Mañana"),
    operador: str = Form(...),
    agua_cruda_l: float = Form(...),
    permeado_l: float = Form(...),
    qty_agua10: int = Form(0),
    merma_agua10: int = Form(0),
    qty_bid20c: int = Form(0),
    merma_bid20c: int = Form(0),
    qty_bid20r: int = Form(0),
    merma_bid20r: int = Form(0),
    lav_recibidos: int = Form(0),
    lav_aptos: int = Form(0),
    lav_contaminados: int = Form(0),
    lav_deformados: int = Form(0),
    lav_detergente: float = Form(0.0),
    lav_sanitizante: float = Form(0.0),
    lav_ppm: Optional[str] = Form(None),
    lav_min: Optional[str] = Form(None),
    observaciones: str = Form(""),
):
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
            concentracion_ppm=_to_float(lav_ppm), tiempo_contacto_min=_to_float(lav_min),
            responsable=operador,
        )
    try:
        with db_session() as conn:
            lid = crear_lote(conn, LoteIn(
                fecha=fecha, hora_inicio=hora_inicio, hora_fin=hora_fin, turno=turno,
                operador=operador, agua_cruda_l=agua_cruda_l, permeado_l=permeado_l,
                observaciones=observaciones, lineas=lineas, lavado=lav,
            ))
            cod = conn.execute("SELECT codigo FROM lotes WHERE id=?", (lid,)).fetchone()[0]
        return _redir("/produccion", msg=f"Lote {cod} registrado. Pase a Calidad para liberar.")
    except BusinessError as e:
        return _redir("/produccion", err=str(e))


@app.post("/produccion/lotes/{lote_id}/eliminar")
def post_eliminar_lote(lote_id: int):
    try:
        with db_session() as conn:
            eliminar_lote(conn, lote_id)
        return _redir("/produccion", msg="Lote eliminado y stock de insumos revertido.")
    except BusinessError as e:
        return _redir("/produccion", err=str(e))


@app.get("/lote/{lote_id}/rotulo", response_class=HTMLResponse)
def rotulo_page(request: Request, lote_id: int):
    with db_session() as conn:
        lote = conn.execute("SELECT * FROM lotes WHERE id=?", (lote_id,)).fetchone()
        if not lote:
            raise HTTPException(404, "Lote no encontrado")
        ctx = _ctx(request, "produccion", f"Rótulo {lote['codigo']}", conn)
        ctx["lote"] = dict(lote)
        ctx["lineas"] = rows(conn.execute("SELECT * FROM lote_lineas WHERE lote_id=?", (lote_id,)))
        return templates.TemplateResponse(request, "rotulo.html", ctx)


@app.post("/api/lotes")
def api_crear_lote(payload: LoteIn):
    try:
        with db_session() as conn:
            lid = crear_lote(conn, payload)
            return {"ok": True, "lote_id": lid}
    except BusinessError as e:
        raise HTTPException(400, str(e))


# =============================================================================
# INVENTARIO DE INSUMOS vs ACTIVOS AUXILIARES
# =============================================================================
@app.get("/inventario", response_class=HTMLResponse)
def inventario_page(request: Request):
    with db_session() as conn:
        ctx = _ctx(request, "inventario", "Inventario de Insumos y Envases", conn)
        ctx.update({
            "items": rows(conn.execute("SELECT * FROM items ORDER BY tipo, nombre")),
            "movimientos": rows(conn.execute(
                "SELECT m.*, i.codigo, i.nombre, i.unidad FROM movimientos_inv m "
                "JOIN items i ON i.id=m.item_id ORDER BY m.id DESC LIMIT 60"
            )),
            "activos_aux": rows(conn.execute(
                "SELECT * FROM activos WHERE categoria IN ('PALETS','FLOTA_BIDONES','DISPENSADORES') ORDER BY id"
            )),
            "flota_bidon": flota_disponible(conn, "BIDON20"),
            "flota_disp": flota_disponible(conn, "DISPENSADOR"),
        })
        return templates.TemplateResponse(request, "inventario.html", ctx)


@app.post("/inventario/ajustar")
def post_ajustar_inventario(
    item_id: int = Form(...),
    fecha: str = Form(...),
    tipo: str = Form(...),
    cantidad: float = Form(...),
    motivo: str = Form(""),
):
    try:
        with db_session() as conn:
            ajustar_inventario(conn, item_id, fecha, cantidad, tipo, motivo)
        return _redir("/inventario", msg="Movimiento de inventario registrado.")
    except BusinessError as e:
        return _redir("/inventario", err=str(e))


# =============================================================================
# MÓDULO 2: CALIDAD FISICOQUÍMICA, MICROBIOLOGÍA Y BLOQUEO SANITARIO
# =============================================================================
@app.get("/calidad", response_class=HTMLResponse)
def calidad_page(request: Request):
    with db_session() as conn:
        lotes = lotes_listado(conn)
        lecturas = rows(conn.execute(
            "SELECT q.*, l.codigo FROM qc_lecturas q JOIN lotes l ON l.id=q.lote_id ORDER BY q.id DESC LIMIT 80"
        ))
        puntos_por_lote: Dict[int, Dict[str, Dict]] = {}
        for q in lecturas:
            puntos_por_lote.setdefault(q["lote_id"], {})[q["punto"]] = q
        ctx = _ctx(request, "calidad", "Control de Calidad e Inocuidad", conn)
        ctx.update({
            "lotes": lotes,
            "lecturas": lecturas,
            "puntos_por_lote": puntos_por_lote,
            "micros": rows(conn.execute(
                "SELECT m.*, l.codigo FROM micro_analisis m LEFT JOIN lotes l ON l.id=m.lote_id ORDER BY m.fecha DESC, m.id DESC"
            )),
            "descargas": rows(conn.execute(
                "SELECT d.*, l.codigo FROM descargas d LEFT JOIN lotes l ON l.id=d.lote_id ORDER BY d.fecha DESC, d.id DESC"
            )),
            "PUNTOS_MUESTREO": PUNTOS_MUESTREO,
            "PARAMETROS_QC": PARAMETROS_QC,
            "LIMITES_MICRO": LIMITES_MICRO,
            "LIMITES_VMA": LIMITES_VMA,
        })
        return templates.TemplateResponse(request, "calidad.html", ctx)


@app.post("/calidad/lectura")
def post_qc_lectura(
    lote_id: int = Form(...),
    punto: str = Form(...),
    fecha: str = Form(...),
    hora: str = Form("10:00"),
    ph: Optional[str] = Form(None),
    tds: Optional[str] = Form(None),
    conductividad: Optional[str] = Form(None),
    dureza: Optional[str] = Form(None),
    cloro: Optional[str] = Form(None),
    ozono: Optional[str] = Form(None),
    turbiedad: Optional[str] = Form(None),
    analista: str = Form(""),
):
    valores = {
        "ph": _to_float(ph), "tds": _to_float(tds), "conductividad": _to_float(conductividad),
        "dureza": _to_float(dureza), "cloro": _to_float(cloro), "ozono": _to_float(ozono),
        "turbiedad": _to_float(turbiedad),
    }
    try:
        with db_session() as conn:
            res = registrar_qc(conn, lote_id, punto, fecha, hora, valores, analista)
        if res["conforme"]:
            return _redir("/calidad", msg=f"Muestra conforme ({PUNTOS_MUESTREO[punto]['nombre']}). Estado del lote: {res['estado_lote']}.")
        return _redir("/calidad", err=f"LOTE EN CUARENTENA: {', '.join(res['desviaciones'])}")
    except BusinessError as e:
        return _redir("/calidad", err=str(e))


@app.post("/calidad/liberar/{lote_id}")
def post_liberar_lote(lote_id: int, responsable: str = Form(...), justificacion: str = Form(...)):
    try:
        with db_session() as conn:
            est = liberar_tras_reanalisis(conn, lote_id, responsable, justificacion)
        return _redir("/calidad", msg=f"Lote liberado formalmente ({est}).")
    except BusinessError as e:
        return _redir("/calidad", err=str(e))


@app.post("/calidad/descartar/{lote_id}")
def post_descartar_lote(lote_id: int, motivo: str = Form("Producto no conforme")):
    try:
        with db_session() as conn:
            descartar_lote(conn, lote_id, motivo)
        return _redir("/calidad", msg="Lote descartado y enviado a merma sanitaria.")
    except BusinessError as e:
        return _redir("/calidad", err=str(e))


@app.post("/calidad/micro")
def post_micro(
    lote_id: Optional[str] = Form(None),
    fecha: str = Form(...),
    laboratorio: str = Form(""),
    informe: str = Form(""),
    acreditado: Optional[str] = Form(None),
    coliformes_totales: Optional[str] = Form(None),
    coliformes_termotolerantes: Optional[str] = Form(None),
    e_coli: Optional[str] = Form(None),
    pseudomonas: Optional[str] = Form(None),
    heterotrofos: Optional[str] = Form(None),
    observaciones: str = Form(""),
):
    try:
        with db_session() as conn:
            ok = registrar_micro(conn, {
                "lote_id": int(lote_id) if lote_id else None,
                "fecha": fecha, "laboratorio": laboratorio, "informe": informe,
                "acreditado": bool(acreditado),
                "coliformes_totales": _to_float(coliformes_totales),
                "coliformes_termotolerantes": _to_float(coliformes_termotolerantes),
                "e_coli": _to_float(e_coli),
                "pseudomonas": _to_float(pseudomonas),
                "heterotrofos": _to_float(heterotrofos),
                "observaciones": observaciones,
            })
        return _redir("/calidad", msg="Ensayo microbiológico CONFORME." if ok else "ALERTA: Ensayo microbiológico NO CONFORME (lote bloqueado).")
    except BusinessError as e:
        return _redir("/calidad", err=str(e))


@app.post("/calidad/descarga")
def post_descarga(
    fecha: str = Form(...),
    lote_id: Optional[str] = Form(None),
    volumen_m3: Optional[str] = Form(None),
    destino: str = Form("Alcantarillado SEDAPAL"),
    ph: Optional[str] = Form(None),
    temperatura: Optional[str] = Form(None),
    sst: Optional[str] = Form(None),
    aceites: Optional[str] = Form(None),
    dbo: Optional[str] = Form(None),
    observaciones: str = Form(""),
):
    try:
        with db_session() as conn:
            ok = registrar_descarga(conn, {
                "fecha": fecha, "lote_id": int(lote_id) if lote_id else None,
                "volumen_m3": _to_float(volumen_m3), "destino": destino,
                "ph": _to_float(ph), "temperatura": _to_float(temperatura),
                "sst": _to_float(sst), "aceites": _to_float(aceites), "dbo": _to_float(dbo),
                "observaciones": observaciones,
            })
        return _redir("/calidad", msg="Descarga VMA registrada." if ok else "ALERTA: Parámetro de descarga fuera de VMA.")
    except BusinessError as e:
        return _redir("/calidad", err=str(e))


# =============================================================================
# MÓDULO 3: EQUIPOS, ACTIVOS FIJOS Y MANTENIMIENTO
# =============================================================================
@app.get("/activos", response_class=HTMLResponse)
def activos_page(request: Request):
    with db_session() as conn:
        activos = activos_listado(conn)
        ctx = _ctx(request, "activos", "Activos Fijos y Mantenimiento 300 LPH", conn)
        ctx.update({
            "activos": activos,
            "planes": estado_planes(conn),
            "registros": rows(conn.execute(
                "SELECT r.*, a.nombre AS activo FROM mant_registros r JOIN activos a ON a.id=r.activo_id "
                "ORDER BY r.fecha DESC, r.id DESC LIMIT 50"
            )),
            "total_valor": r2(sum(a["valor_total"] for a in activos)),
            "total_base": r2(sum(a["base"] for a in activos)),
            "total_igv": r2(sum(a["igv"] for a in activos)),
            "total_depr_mes": r2(sum(a["depr_mensual"] for a in activos)),
            "flota_bidon": flota_disponible(conn, "BIDON20"),
            "flota_disp": flota_disponible(conn, "DISPENSADOR"),
            "CATEGORIAS_ACTIVO": CATEGORIAS_ACTIVO,
        })
        return templates.TemplateResponse(request, "activos.html", ctx)


@app.post("/activos/nuevo")
def post_nuevo_activo(
    codigo: str = Form(""),
    nombre: str = Form(...),
    categoria: str = Form(...),
    fecha_adquisicion: str = Form(...),
    cantidad: int = Form(1),
    valor_total: float = Form(...),
    con_igv: Optional[str] = Form(None),
    tasa_depr: Optional[str] = Form(None),
    proveedor: str = Form(""),
    comprobante: str = Form(""),
    en_linea: Optional[str] = Form(None),
):
    try:
        with db_session() as conn:
            if categoria not in CATEGORIAS_ACTIVO:
                raise BusinessError("Categoría inválida.")
            tasa = float(tasa_depr) / 100 if tasa_depr not in (None, "") else CATEGORIAS_ACTIVO[categoria][1]
            if con_igv:
                base = r2(valor_total / 1.18)
                igv = r2(valor_total - base)
            else:
                base, igv = r2(valor_total), 0.0
            n = conn.execute("SELECT COUNT(*) FROM activos").fetchone()[0] + 1
            conn.execute(
                "INSERT INTO activos(codigo,nombre,categoria,fecha_adquisicion,cantidad,valor_total,base,igv,"
                "tasa_depr,depreciable,proveedor,comprobante,en_linea) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (codigo or f"AF-{n:03d}", nombre, categoria, fecha_adquisicion, cantidad, r2(valor_total),
                 base, igv, tasa, int(categoria != "INSTRUMENTOS" and tasa > 0), proveedor, comprobante, int(bool(en_linea))),
            )
        return _redir("/activos", msg="Activo fijo registrado.")
    except BusinessError as e:
        return _redir("/activos", err=str(e))


@app.post("/activos/plan")
def post_nuevo_plan(
    activo_id: int = Form(...),
    tarea: str = Form(...),
    tipo: str = Form("PREVENTIVO"),
    frecuencia_horas: Optional[str] = Form(None),
    frecuencia_dias: Optional[str] = Form(None),
    ultima_fecha: str = Form(""),
):
    with db_session() as conn:
        a = conn.execute("SELECT horas_operacion FROM activos WHERE id=?", (activo_id,)).fetchone()
        if not a:
            return _redir("/activos", err="Equipo no encontrado.")
        conn.execute(
            "INSERT INTO mant_planes(activo_id,tarea,tipo,frecuencia_horas,frecuencia_dias,ultima_fecha,ultima_horas) "
            "VALUES (?,?,?,?,?,?,?)",
            (activo_id, tarea, tipo, _to_float(frecuencia_horas), _to_float(frecuencia_dias),
             ultima_fecha or date.today().isoformat(), a["horas_operacion"]),
        )
    return _redir("/activos", msg="Plan de mantenimiento agregado.")


@app.post("/activos/mantenimiento")
def post_mantenimiento(
    activo_id: int = Form(...),
    plan_id: Optional[str] = Form(None),
    fecha: str = Form(...),
    tipo: str = Form("PREVENTIVO"),
    descripcion: str = Form(""),
    costo: float = Form(0.0),
    horas_parada: float = Form(0.0),
    tecnico: str = Form(""),
):
    try:
        with db_session() as conn:
            registrar_mantenimiento(conn, {
                "activo_id": activo_id, "plan_id": int(plan_id) if plan_id else None,
                "fecha": fecha, "tipo": tipo, "descripcion": descripcion,
                "costo": costo, "horas_parada": horas_parada, "tecnico": tecnico,
            })
        return _redir("/activos", msg="Mantenimiento registrado.")
    except BusinessError as e:
        return _redir("/activos", err=str(e))


# =============================================================================
# MÓDULO 4: VENTAS, CLIENTES POR ZONA, TARIFARIO Y ENVASES
# =============================================================================
@app.get("/ventas", response_class=HTMLResponse)
def ventas_page(request: Request):
    with db_session() as conn:
        clientes = clientes_listado(conn)
        fidelizacion = {c["id"]: prediction_engine.estado_fidelizacion(conn, c["id"]) for c in clientes}
        ctx = _ctx(request, "ventas", "Ventas, Clientes y Envases", conn)
        ctx.update({
            "clientes": clientes,
            "fidelizacion": fidelizacion,
            "ventas": ventas_listado(conn),
            "tarifas": tarifas(conn),
            "lotes_disp": lineas_disponibles(conn),
            "stock_disp_acc": conn.execute("SELECT stock FROM items WHERE codigo='DISPV'").fetchone()[0],
            "flota_bidon": flota_disponible(conn, "BIDON20"),
            "flota_disp": flota_disponible(conn, "DISPENSADOR"),
            "envases_mov": rows(conn.execute(
                "SELECT em.*, c.nombre AS cliente FROM envases_mov em JOIN clientes c ON c.id=em.cliente_id "
                "ORDER BY em.id DESC LIMIT 40"
            )),
            "MEDIOS_PAGO_VENTA": MEDIOS_PAGO_VENTA,
        })
        return templates.TemplateResponse(request, "ventas.html", ctx)


@app.post("/api/cotizar")
def api_cotizar(payload: VentaIn):
    try:
        with db_session() as conn:
            cot = cotizar_venta(conn, payload)
            fid = prediction_engine.estado_fidelizacion(conn, payload.cliente_id, payload.fecha) if payload.cliente_id else {}
            return {**cot, "fidelizacion": fid}
    except BusinessError as e:
        raise HTTPException(400, str(e))


@app.post("/api/ventas")
def api_crear_venta(payload: VentaIn):
    try:
        with db_session() as conn:
            vid = crear_venta(conn, payload)
            v = conn.execute("SELECT serie, numero, total FROM ventas WHERE id=?", (vid,)).fetchone()
            return {"ok": True, "venta_id": vid, "comprobante": f"{v['serie']}-{v['numero']:08d}", "total": v["total"]}
    except BusinessError as e:
        raise HTTPException(400, str(e))


@app.post("/ventas/{venta_id}/anular")
def post_anular_venta(venta_id: int):
    try:
        with db_session() as conn:
            anular_venta(conn, venta_id)
        return _redir("/ventas", msg="Comprobante anulado y stock restaurado.")
    except BusinessError as e:
        return _redir("/ventas", err=str(e))


@app.post("/ventas/{venta_id}/cobro")
def post_cobro(
    venta_id: int,
    fecha: str = Form(...),
    monto: float = Form(...),
    medio: str = Form("EFECTIVO"),
    nro_operacion: str = Form(""),
):
    try:
        with db_session() as conn:
            registrar_cobro(conn, venta_id, fecha, monto, medio, nro_operacion)
        return _redir("/ventas", msg="Cobranza registrada.")
    except BusinessError as e:
        return _redir("/ventas", err=str(e))


@app.post("/clientes/guardar")
def post_guardar_cliente(
    cliente_id: Optional[str] = Form(None),
    nombre: str = Form(...),
    doc_tipo: str = Form("1"),
    doc_num: str = Form(""),
    telefono: str = Form(""),
    direccion: str = Form(""),
    zona: str = Form("Ancón Centro"),
    frecuencia_estimada_dias: Optional[str] = Form(None),
    meta_mensual: Optional[str] = Form(None),
):
    try:
        with db_session() as conn:
            guardar_cliente(conn, {
                "nombre": nombre, "doc_tipo": doc_tipo, "doc_num": doc_num,
                "telefono": telefono, "direccion": direccion, "zona": zona,
                "frecuencia_estimada_dias": _to_float(frecuencia_estimada_dias),
                "meta_mensual": int(meta_mensual) if meta_mensual else None,
            }, cliente_id=int(cliente_id) if cliente_id else None)
        return _redir("/ventas", msg="Cliente guardado correctamente.")
    except BusinessError as e:
        return _redir("/ventas", err=str(e))


@app.post("/envases/movimiento")
def post_envase_mov(
    cliente_id: int = Form(...),
    fecha: str = Form(...),
    envase: str = Form("BIDON20"),
    tipo: str = Form("DEVOLUCION"),
    cantidad: int = Form(...),
    observaciones: str = Form(""),
):
    try:
        with db_session() as conn:
            movimiento_envase(conn, {
                "cliente_id": cliente_id, "fecha": fecha, "envase": envase,
                "tipo": tipo, "cantidad": cantidad, "observaciones": observaciones,
            })
        return _redir("/ventas", msg="Movimiento de envase registrado.")
    except BusinessError as e:
        return _redir("/ventas", err=str(e))


# =============================================================================
# MÓDULO 5: COMPRAS, GASTOS, CAPITAL DE TRABAJO Y P&L VS FLUJO
# =============================================================================
@app.get("/compras", response_class=HTMLResponse)
def compras_page(request: Request, anio: Optional[int] = None):
    anio = anio or date.today().year
    with db_session() as conn:
        ctx = _ctx(request, "compras", "Compras, Gastos y Capital", conn)
        fin = estado_resultados_y_flujo(conn, anio)
        ctx.update({
            "anio": anio,
            "compras": compras_listado(conn),
            "capitales": rows(conn.execute("SELECT * FROM capital ORDER BY fecha DESC")),
            "total_capital": conn.execute("SELECT COALESCE(SUM(monto),0) FROM capital").fetchone()[0],
            "items": rows(conn.execute("SELECT * FROM items ORDER BY nombre")),
            "pnl": fin["pnl"],
            "flujo": fin["flujo"],
            "pnl_total": fin["pnl_total"],
            "flujo_total": fin["flujo_total"],
            "TIPOS_DOC_COMPRA": TIPOS_DOC_COMPRA,
            "CATEGORIAS_GASTO": CATEGORIAS_GASTO,
            "CATEGORIAS_ACTIVO": CATEGORIAS_ACTIVO,
            "MEDIOS_PAGO_COMPRA": MEDIOS_PAGO_COMPRA,
        })
        return templates.TemplateResponse(request, "compras.html", ctx)


@app.post("/compras/nuevo")
def post_nueva_compra(
    fecha: str = Form(...),
    tipo_doc: str = Form(...),
    serie: str = Form(""),
    numero: str = Form(""),
    prov_doc_tipo: str = Form("6"),
    prov_doc_num: str = Form(""),
    prov_nombre: str = Form(""),
    categoria: str = Form(...),
    descripcion: str = Form(""),
    moneda: str = Form("PEN"),
    total: float = Form(...),
    afecto_igv: Optional[str] = Form(None),
    medio_pago: str = Form("TRANSFERENCIA"),
    nro_operacion: str = Form(""),
    constancia: str = Form(""),
    cumple_requisitos: Optional[str] = Form(None),
    item_id: Optional[str] = Form(None),
    item_cantidad: Optional[str] = Form(None),
    categoria_activo: str = Form("MAQUINARIA"),
):
    try:
        with db_session() as conn:
            crear_compra(conn, {
                "fecha": fecha, "tipo_doc": tipo_doc, "serie": serie, "numero": numero,
                "prov_doc_tipo": prov_doc_tipo, "prov_doc_num": prov_doc_num, "prov_nombre": prov_nombre,
                "categoria": categoria, "descripcion": descripcion, "moneda": moneda, "total": total,
                "afecto_igv": bool(afecto_igv), "medio_pago": medio_pago, "nro_operacion": nro_operacion,
                "constancia": constancia, "cumple_requisitos": bool(cumple_requisitos),
                "item_id": int(item_id) if item_id else None,
                "item_cantidad": _to_float(item_cantidad),
                "categoria_activo": categoria_activo,
            })
        return _redir("/compras", msg="Egreso registrado y clasificado tributariamente.")
    except BusinessError as e:
        return _redir("/compras", err=str(e))


@app.post("/compras/{compra_id}/eliminar")
def post_eliminar_compra(compra_id: int):
    try:
        with db_session() as conn:
            eliminar_compra(conn, compra_id)
        return _redir("/compras", msg="Compra / gasto eliminado.")
    except BusinessError as e:
        return _redir("/compras", err=str(e))


@app.post("/capital/nuevo")
def post_capital(
    fecha: str = Form(...),
    concepto: str = Form(...),
    monto: float = Form(...),
    medio: str = Form("TRANSFERENCIA"),
    nro_operacion: str = Form(""),
):
    if monto <= 0:
        return _redir("/compras", err="El aporte de capital debe ser positivo.")
    with db_session() as conn:
        conn.execute("INSERT INTO capital(fecha,concepto,monto,medio,nro_operacion) VALUES (?,?,?,?,?)",
                     (fecha, concepto, r2(monto), medio, nro_operacion))
    return _redir("/compras", msg="Aporte de capital registrado.")


# =============================================================================
# MÓDULO 6: CONTABILIDAD TRIBUTARIA RMT Y EXPORTACIÓN SUNAT TXT / EXCEL
# =============================================================================
@app.get("/tributario", response_class=HTMLResponse)
def tributario_page(request: Request, periodo: Optional[str] = None, anio: Optional[int] = None):
    with db_session() as conn:
        periodos = periodos_activos(conn)
        sel_p = periodo if periodo in periodos else (periodos[-1] if periodos else f"{date.today().year}{date.today().month:02d}")
        anio = anio or int(sel_p[:4])
        liq = liquidacion_621(conn)
        reg_anual = regularizacion_anual(conn, anio)
        fn_rvie, _, prev_rvie = sunat_exporter.generar_rvie_ple14_1(conn, sel_p)
        fn_rce, _, prev_rce = sunat_exporter.generar_rce_ple8_1(conn, sel_p)
        fn_dia, _, prev_dia = sunat_exporter.generar_diario_ple5_3(conn, sel_p)
        ctx = _ctx(request, "tributario", "Tributación RMT y Archivos SUNAT", conn)
        ctx.update({
            "periodos": periodos,
            "sel_periodo": sel_p,
            "anio": anio,
            "liquidacion": liq,
            "reg_anual": reg_anual,
            "fn_rvie": fn_rvie, "prev_rvie": prev_rvie,
            "fn_rce": fn_rce, "prev_rce": prev_rce,
            "fn_dia": fn_dia, "prev_dia": prev_dia,
            "total_debe": r2(sum(e["debe"] for e in prev_dia)),
            "total_haber": r2(sum(e["haber"] for e in prev_dia)),
        })
        return templates.TemplateResponse(request, "tributario.html", ctx)


@app.get("/export/sunat/rvie/{periodo}")
def download_rvie(periodo: str):
    with db_session() as conn:
        filename, content, _ = sunat_exporter.generar_rvie_ple14_1(conn, periodo)
    return Response(
        content=content.encode("utf-8"),
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/export/sunat/rce/{periodo}")
def download_rce(periodo: str):
    with db_session() as conn:
        filename, content, _ = sunat_exporter.generar_rce_ple8_1(conn, periodo)
    return Response(
        content=content.encode("utf-8"),
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/export/sunat/diario/{periodo}")
def download_diario(periodo: str):
    with db_session() as conn:
        filename, content, _ = sunat_exporter.generar_diario_ple5_3(conn, periodo)
    return Response(
        content=content.encode("utf-8"),
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/export/excel")
def download_excel(anio: Optional[int] = None):
    anio = anio or date.today().year
    with db_session() as conn:
        xlsx_bytes = excel_exporter.export_erp_workbook(conn, anio=anio)
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="Control_Financiero_Planta_Agua_RMT_{anio}.xlsx"'},
    )


# =============================================================================
# MÓDULO 8: RADAR DE REPOSICIÓN, RUTAS POR ZONA Y FIDELIZACIÓN
# =============================================================================
@app.get("/radar-reposicion", response_class=HTMLResponse)
def radar_reposicion_page(
    request: Request,
    zona: str = "TODAS",
    semaforo: str = "TODOS",
    solo_descuento: bool = False,
):
    with db_session() as conn:
        radar = prediction_engine.calcular_radar(
            conn, zona=zona, semaforo=semaforo, solo_descuento=solo_descuento
        )
        ctx = _ctx(request, "radar", "Radar de Reposición, Rutas y Fidelización", conn)
        ctx.update({
            "radar": radar,
            "filtro_zona": zona,
            "filtro_semaforo": semaforo,
            "filtro_descuento": solo_descuento,
        })
        return templates.TemplateResponse(request, "radar_reposicion.html", ctx)


@app.get("/api/radar-reposicion")
def api_radar_reposicion(
    zona: str = "TODAS",
    semaforo: str = "TODOS",
    solo_descuento: bool = False,
    fecha_ref: Optional[str] = None,
):
    with db_session() as conn:
        return prediction_engine.calcular_radar(
            conn, fecha_ref=fecha_ref, zona=zona, semaforo=semaforo, solo_descuento=solo_descuento
        )
