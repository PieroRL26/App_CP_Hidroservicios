"""routers/hielo.py - Módulo independiente de Negocio Hielo (1.5 kg y 3 kg).

Totalmente aislado de ventas, compras, flujo de caja y tributos de la empresa.
Incluye:
  - Ventas (con DNI y ubicación Google Maps opcionales, edición y eliminación)
  - Gastos (categorías ampliadas terminando en 'Otros', edición y eliminación)
  - Kardex / almacenamiento simple de hielo listo para vender (100% independiente)
"""
from __future__ import annotations

import csv
import io
from datetime import date
from typing import Optional

from fastapi import APIRouter, Form, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

import security
from database import db_session, reconciliar_kardex_hielo, rows
from pdf_docs import (
    codigo_nota_pedido_hielo,
    construir_doc_data_hielo,
    generar_pdf_nota_pedido_hielo,
    metodos_pago_lineas,
    resumen_metodos_pago_texto,
)
from hielo_ops import (
    calcular_costo_real_bolsa,
    cierre_caja_diario_hielo,
    eliminar_maquina_hielo,
    guardar_arqueo_caja_diario,
    guardar_maquina_hielo,
    listar_maquinas_hielo,
    simular_inversion_hielo,
    stock_hielo_por_ubicacion,
)
from models import (
    CATEGORIAS_GASTO_HIELO, MEDIOS_PAGO_VENTA, PRODUCTOS_HIELO,
    TIPOS_ADQ_EQUIPO, TIPOS_EQUIPO_HIELO, TIPOS_MOV_HIELO, UBICACIONES_HIELO,
)
from routers.deps import base_ctx, redir, require_module, safe_next_url, templates, to_float
from services import (
    BusinessError,
    actualizar_gasto_hielo,
    actualizar_mov_stock_hielo,
    actualizar_venta_hielo,
    analizar_notas_kardex_hielo,
    anular_venta_hielo,
    build_google_maps_link,
    cambiar_modulo_paralelo,
    clientes_listado,
    cobrar_venta_hielo,
    cotizar_hielo_rapido,
    crear_gasto_hielo,
    crear_mov_stock_hielo,
    crear_venta_hielo,
    eliminar_gasto_hielo,
    eliminar_mov_insumo_hielo,
    eliminar_mov_stock_hielo,
    eliminar_venta_hielo,
    emitir_comprobante_desde_hielo,
    entregar_venta_hielo,
    guardar_bom_hielo,
    guardar_insumo_hielo,
    listar_todas_sedes_por_cliente,
    marcar_venta_hielo_programada,
    pasar_venta_hielo_a_oficial,
    reactivar_venta_hielo,
    registrar_mov_insumo_hielo,
    resumen_hielo,
    ventas_oficiales_independientes,
    vincular_gasto_existente_almacen,
)

router = APIRouter()


def _fase_valida(raw: Optional[str]) -> str:
    f = (raw or "TODOS").strip().upper()
    return f if f in ("TODOS", "PREOPERATIVO", "OPERATIVO") else "TODOS"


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


def _formato_doc_hielo(raw: Optional[str], fallback: str = "NOTA") -> str:
    f = (raw or fallback or "NOTA").strip().upper()
    if f in ("01", "FACTURA"):
        return "FACTURA"
    if f in ("03", "BOLETA"):
        return "BOLETA"
    return "NOTA"


def _build_wa_url_hielo(cfg: dict, v: dict, formato: str = "NOTA", oficial_codigo: str = "") -> str:
    import re
    from urllib.parse import quote
    fmt = _formato_doc_hielo(formato, v.get("tipo_comprobante") or "NOTA")
    prod_lbl = (
        "Hielo bolsa 1.5 kg"
        if v["producto"] == "ICE15KG"
        else ("Hielo bolsa 3 kg" if v["producto"] == "ICE3KG" else v["producto"])
    )
    saldo = 0.0 if int(v.get("anulada") or 0) else max(0.0, float(v["total"] or 0.0) - float(v["pagado"] or 0.0))
    es_prog = (v.get("estado_entrega") or "ENTREGADO") == "PROGRAMADO" and not int(v.get("anulada") or 0)
    est_txt = (
        f"Entrega programada: {v.get('fecha_entrega_programada') or v['fecha']} {v.get('hora_entrega_programada') or ''}".strip()
        if es_prog else f"Entregado el: {v.get('fecha_entrega_real') or v['fecha']}"
    )
    cod_np = codigo_nota_pedido_hielo(v)
    if fmt == "FACTURA":
        pref_cod = oficial_codigo or f"PRE-F-{cod_np}"
        lbl_doc = f"Factura {pref_cod}"
    elif fmt == "BOLETA":
        pref_cod = oficial_codigo or f"PRE-B-{cod_np}"
        lbl_doc = f"Boleta {pref_cod}"
    else:
        lbl_doc = f"Nota de Pedido {cod_np}"

    mp_resumen = resumen_metodos_pago_texto(cfg)
    msg_wa = (
        f"Hola {v['cliente_nombre']}, te enviamos tu {lbl_doc} en {cfg.get('nombre_comercial') or 'ACQUA Nova'}:\n"
        f"• {v['cantidad']}x {prod_lbl}" + (f" (+{v['bonificacion']} gratis)" if v.get("bonificacion") else "") + "\n"
        f"• Total: S/ {float(v['total']):.2f} | Pagado: S/ {float(v['pagado']):.2f}"
        + (f" | Saldo: S/ {saldo:.2f}" if saldo > 0.01 else " (Cancelado)") + "\n"
        f"• {est_txt}"
    )
    if mp_resumen and (saldo > 0.01 or fmt == "NOTA"):
        msg_wa += f"\n• Medios de pago: {mp_resumen}"
    tel_d = re.sub(r"\D", "", v.get("telefono") or "")
    if len(tel_d) == 9:
        tel_d = "51" + tel_d
    if tel_d:
        return f"https://wa.me/{tel_d}?text={quote(msg_wa, safe='')}"
    return f"https://wa.me/?text={quote(msg_wa, safe='')}"


def _codigo_oficial_hielo(conn, v: dict) -> str:
    if v.get("venta_oficial_id"):
        vof = conn.execute("SELECT serie, numero FROM ventas WHERE id=?", (int(v["venta_oficial_id"]),)).fetchone()
        if vof:
            return f"{vof['serie']}-{int(vof['numero']):08d}"
    return ""


@router.get("/hielo", response_class=HTMLResponse)
@router.get("/pedidos", response_class=HTMLResponse)
@router.get("/gestion-paralela", response_class=HTMLResponse)
def hielo_page(
    request: Request,
    periodo: str = "",
    fase: str = "TODOS",
    last_venta_id: int = 0,
    vista: str = "",
    nueva: int = 0,
):
    per = _periodo_valido(periodo)
    fase_ok = _fase_valida(fase)
    vista_ok = (vista or "").strip().lower()
    if vista_ok not in ("", "ventas", "kardex", "equipos", "simulador"):
        vista_ok = ""
    nav_key = "configuracion" if vista_ok in ("equipos", "simulador") else "hielo"
    page_title = (
        "Equipos de Frío y Simulador" if vista_ok in ("equipos", "simulador")
        else "Ventas y Pedidos"
    )
    with db_session() as conn:
        user = require_module(request, conn, "hielo")
        res = resumen_hielo(conn, per, fase=fase_ok)
        maquinas = listar_maquinas_hielo(conn)
        stock_ub = stock_hielo_por_ubicacion(conn)
        costo_bolsa = calcular_costo_real_bolsa(conn, per, fase=fase_ok)
        sim_default = simular_inversion_hielo({
            "inv_maquina": 18000,
            "inv_camara": 8000,
            "inv_movilidad": 6000,
            "con_factura": True,
            "capacidad_nominal_kg": 300,
            "eficiencia_pct": 74.2,
            "precio_prom_15kg": 2.20,
            "costo_var_15kg": costo_bolsa["bolsa_15kg"]["costo_tecnico"] or 0.70,
            "gastos_fijos_mes": 1500,
            "dias_mes": 30,
            "ocupacion_ventas_pct": 80,
        })
        ctx = base_ctx(request, nav_key, page_title, conn, user)
        last_venta = None
        last_venta_wa_url = ""
        last_venta_pdf_url = ""
        last_venta_pdf_filename = ""
        last_venta_doc_data_url = ""
        last_venta_img_filename = ""
        last_venta_oficial_cod = ""
        last_venta_oficial_url = ""
        last_venta_codigo_np = ""
        if last_venta_id and last_venta_id > 0:
            lv_row = conn.execute("SELECT * FROM hielo_ventas WHERE id=?", (int(last_venta_id),)).fetchone()
            if lv_row:
                last_venta = dict(lv_row)
                last_venta_codigo_np = codigo_nota_pedido_hielo(last_venta)
                last_venta_oficial_cod = _codigo_oficial_hielo(conn, last_venta)
                if last_venta.get("venta_oficial_id"):
                    last_venta_oficial_url = f"/comprobantes/venta/{int(last_venta['venta_oficial_id'])}"
                fmt_lv = _formato_doc_hielo(last_venta.get("tipo_comprobante") or "NOTA")
                last_venta_wa_url = _build_wa_url_hielo(ctx["cfg"], last_venta, fmt_lv, last_venta_oficial_cod)
                last_venta_pdf_url = f"/hielo/ventas/{last_venta['id']}/pdf?formato={fmt_lv}"
                last_venta_doc_data_url = f"/api/hielo/ventas/{last_venta['id']}/doc-data?formato={fmt_lv}"
                pref_lv = {"FACTURA": "Factura", "BOLETA": "Boleta"}.get(fmt_lv, "NotaPedido")
                last_venta_pdf_filename = f"{pref_lv}_{last_venta_codigo_np}.pdf"
                last_venta_img_filename = f"{pref_lv}_{last_venta_codigo_np}.png"
        ctx.update({
            "periodo": per,
            "fase": fase_ok,
            "vista": vista_ok,
            "auto_nueva": bool(nueva),
            "ventas_oficiales_extra": ventas_oficiales_independientes(conn, per, fase_ok),
            "periodo_actual": date.today().strftime("%Y-%m"),
            "res": res,
            "maquinas": maquinas,
            "stock_ubicaciones": stock_ub,
            "costo_bolsa": costo_bolsa,
            "sim_default": sim_default,
            "last_venta": last_venta,
            "last_venta_codigo_np": last_venta_codigo_np,
            "last_venta_wa_url": last_venta_wa_url,
            "last_venta_pdf_url": last_venta_pdf_url,
            "last_venta_pdf_filename": last_venta_pdf_filename,
            "last_venta_doc_data_url": last_venta_doc_data_url,
            "last_venta_img_filename": last_venta_img_filename,
            "last_venta_oficial_cod": last_venta_oficial_cod,
            "last_venta_oficial_url": last_venta_oficial_url,
            "clientes": clientes_listado(conn),
            "sedes_por_cliente": listar_todas_sedes_por_cliente(conn),
            "productos_paralelos": res.get("productos_paralelos", []),
            "productos_habilitables": res.get("productos_habilitables", []),
            "PRODUCTOS_HIELO": PRODUCTOS_HIELO,
            "CATEGORIAS_GASTO_HIELO": CATEGORIAS_GASTO_HIELO,
            "TIPOS_MOV_HIELO": TIPOS_MOV_HIELO,
            "UBICACIONES_HIELO": UBICACIONES_HIELO,
            "TIPOS_EQUIPO_HIELO": TIPOS_EQUIPO_HIELO,
            "TIPOS_ADQ_EQUIPO": TIPOS_ADQ_EQUIPO,
            "MEDIOS_PAGO_HIELO": ["EFECTIVO", "YAPE", "PLIN", "TRANSFERENCIA", "CREDITO"],
            "MEDIOS_PAGO_GASTO": ["EFECTIVO", "YAPE", "PLIN", "TRANSFERENCIA", "TARJETA"],
            "MEDIOS_PAGO_VENTA": MEDIOS_PAGO_VENTA,
            "items_almacen": rows(conn.execute(
                "SELECT id, codigo, nombre, unidad, tipo FROM items "
                "ORDER BY CASE WHEN tipo='EMPAQUE_HIELO' THEN 0 ELSE 1 END, nombre"
            )),
        })
        return templates.TemplateResponse(request, "hielo.html", ctx)


@router.post("/hielo/maquinas")
def post_hielo_maquina(
    request: Request,
    maquina_id: Optional[str] = Form(None),
    nombre: str = Form(...),
    tipo: str = Form("MAQUINA_HIELO"),
    capacidad_nominal_kg: str = Form("0"),
    capacidad_real_kg: str = Form("0"),
    bolsas_15kg_dia: str = Form("0"),
    potencia_kw: str = Form("0"),
    horas_dia: str = Form("24"),
    adquisicion_tipo: str = Form("PREOPERATIVO_SIN_FACTURA"),
    costo_adquisicion: str = Form("0"),
    vida_util_meses: str = Form("60"),
    estado: str = Form("OPERATIVA"),
    notas: str = Form(""),
    periodo: str = Form(""),
):
    per = _periodo_valido(periodo)
    try:
        with db_session() as conn:
            user = require_module(request, conn, "hielo")
            mid_int = int(maquina_id) if (maquina_id and str(maquina_id).strip().isdigit()) else None
            saved_id = guardar_maquina_hielo(conn, {
                "nombre": nombre,
                "tipo": tipo,
                "capacidad_nominal_kg": to_float(capacidad_nominal_kg) or 0.0,
                "capacidad_real_kg": to_float(capacidad_real_kg) or 0.0,
                "bolsas_15kg_dia": to_float(bolsas_15kg_dia) or 0.0,
                "potencia_kw": to_float(potencia_kw) or 0.0,
                "horas_dia": to_float(horas_dia) if horas_dia not in (None, "") else 24.0,
                "adquisicion_tipo": adquisicion_tipo,
                "costo_adquisicion": to_float(costo_adquisicion) or 0.0,
                "vida_util_meses": int(float(vida_util_meses or 60)),
                "estado": estado,
                "notas": notas,
            }, maquina_id=mid_int)
            security.log_audit(
                conn, user, "hielo", "EDITAR" if mid_int else "CREAR", "hielo_maquina", saved_id,
                f"Equipo de frío '{nombre}' ({tipo})",
            )
        return redir(f"/hielo?periodo={per}#equipos", msg="Equipo de frío guardado correctamente.")
    except (BusinessError, ValueError) as exc:
        return redir(f"/hielo?periodo={per}#equipos", err=str(exc))


@router.post("/hielo/maquinas/{maquina_id}/eliminar")
def post_hielo_maquina_eliminar(request: Request, maquina_id: int, periodo: str = Form("")):
    per = _periodo_valido(periodo)
    try:
        with db_session() as conn:
            user = require_module(request, conn, "hielo")
            eliminar_maquina_hielo(conn, maquina_id)
            security.log_audit(
                conn, user, "hielo", "ELIMINAR", "hielo_maquina", maquina_id,
                f"Eliminó equipo de frío #{maquina_id}",
            )
        return redir(f"/hielo?periodo={per}#equipos", msg="Equipo de frío eliminado.")
    except BusinessError as exc:
        return redir(f"/hielo?periodo={per}#equipos", err=str(exc))


@router.post("/hielo/costos-config")
def post_hielo_costos_config(
    request: Request,
    hielo_tarifa_kwh: str = Form("0.78"),
    hielo_costo_agua_bolsa: str = Form("0.05"),
    hielo_costo_bolsa_15: str = Form("0.18"),
    hielo_costo_bolsa_30: str = Form("0.28"),
    hielo_costo_mo_bolsa: str = Form("0.20"),
    periodo: str = Form(""),
):
    per = _periodo_valido(periodo)
    try:
        updates = {
            "hielo_tarifa_kwh": f"{max(0.0, float(to_float(hielo_tarifa_kwh) or 0.0)):.4f}",
            "hielo_costo_agua_bolsa": f"{max(0.0, float(to_float(hielo_costo_agua_bolsa) or 0.0)):.4f}",
            "hielo_costo_bolsa_15": f"{max(0.0, float(to_float(hielo_costo_bolsa_15) or 0.0)):.4f}",
            "hielo_costo_bolsa_30": f"{max(0.0, float(to_float(hielo_costo_bolsa_30) or 0.0)):.4f}",
            "hielo_costo_mo_bolsa": f"{max(0.0, float(to_float(hielo_costo_mo_bolsa) or 0.0)):.4f}",
        }
        with db_session() as conn:
            user = require_module(request, conn, "hielo")
            for k, v in updates.items():
                conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES (?, ?)", (k, v))
            security.log_audit(conn, user, "hielo", "EDITAR", "config", "costos_hielo", f"Parámetros costo bolsa: {updates}")
        return redir(f"/hielo?periodo={per}#equipos", msg="Parámetros de costo por bolsa actualizados.")
    except (BusinessError, ValueError) as exc:
        return redir(f"/hielo?periodo={per}#equipos", err=str(exc))


@router.post("/hielo/ventas/{venta_id}/pasar-oficial")
def post_hielo_pasar_oficial(
    request: Request,
    venta_id: int,
    tipo_doc: str = Form("03"),
    periodo: str = Form(""),
):
    per = _periodo_valido(periodo)
    try:
        with db_session() as conn:
            user = require_module(request, conn, "hielo")
            vid_of = pasar_venta_hielo_a_oficial(conn, venta_id, tipo_doc=tipo_doc)
            security.log_audit(
                conn, user, "hielo", "PASAR_OFICIAL", "hielo_venta", venta_id,
                f"Pasó venta hielo #{venta_id} a comprobante oficial #{vid_of} (tipo {tipo_doc})",
            )
        return redir(f"/hielo?periodo={per}", msg=f"Venta pasada a Comprobante Oficial #{vid_of} (pendiente de emitir en Portal SUNAT SOL).")
    except (BusinessError, ValueError) as exc:
        return redir(f"/hielo?periodo={per}", err=str(exc))


@router.post("/api/hielo/simular-inversion")
async def api_hielo_simular_inversion(request: Request):
    with db_session() as conn:
        require_module(request, conn, "hielo")
    try:
        body = await request.json()
        if not isinstance(body, dict):
            return JSONResponse({"detail": "Cuerpo JSON inválido."}, status_code=400)
        return JSONResponse(simular_inversion_hielo(body))
    except (ValueError, TypeError) as exc:
        return JSONResponse({"detail": str(exc)}, status_code=400)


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
    sede_id: Optional[str] = Form(None),
    sede_nombre: str = Form(""),
    modo_cliente: str = Form(""),
    dni: str = Form(""),
    telefono: str = Form(""),
    distrito: str = Form("Ancón"),
    ubicacion_maps: str = Form(""),
    medio_pago: str = Form("EFECTIVO"),
    pagado: Optional[str] = Form(None),
    estado_entrega: str = Form("ENTREGADO"),
    fecha_entrega_programada: str = Form(""),
    hora_entrega_programada: str = Form(""),
    observaciones: str = Form(""),
    periodo: str = Form(""),
):
    per = _periodo_valido(periodo or fecha[:7])
    try:
        with db_session() as conn:
            user = require_module(request, conn, "hielo")
            bono_val = int(bonificacion) if bonificacion not in (None, "") else None
            cid_val = int(cliente_id) if (cliente_id and str(cliente_id).strip().isdigit()) else None
            sid_val = int(sede_id) if (sede_id and str(sede_id).strip().isdigit()) else None
            vid = crear_venta_hielo(
                conn,
                fecha=fecha,
                cliente_nombre=cliente_nombre,
                cliente_id=cid_val,
                sede_id=sid_val,
                sede_nombre=sede_nombre,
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
                estado_entrega=estado_entrega,
                fecha_entrega_programada=fecha_entrega_programada,
                hora_entrega_programada=hora_entrega_programada,
                observaciones=observaciones,
                creado_por=user.get("usuario", ""),
            )
            es_prog = (estado_entrega or "").strip().upper() == "PROGRAMADO"
            security.log_audit(
                conn, user, "hielo", "CREAR_VENTA_HIELO", "hielo_venta", vid,
                f"{'Pedido programado' if es_prog else 'Venta hielo'} #{vid}: {cantidad}x {producto} ({cliente_nombre})",
            )
        msg_ok = (
            "Pedido programado registrado (stock reservado hasta su entrega)."
            if (estado_entrega or "").strip().upper() == "PROGRAMADO"
            else "Venta de hielo registrada, cliente sincronizado y descontada del Kardex."
        )
        return redir(f"/hielo?periodo={per}&last_venta_id={vid}", msg=msg_ok)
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
    sede_id: Optional[str] = Form(None),
    sede_nombre: str = Form(""),
    modo_cliente: str = Form(""),
    dni: str = Form(""),
    telefono: str = Form(""),
    distrito: str = Form("Ancón"),
    ubicacion_maps: str = Form(""),
    medio_pago: str = Form("EFECTIVO"),
    pagado: Optional[str] = Form(None),
    estado_entrega: Optional[str] = Form(None),
    fecha_entrega_programada: Optional[str] = Form(None),
    hora_entrega_programada: Optional[str] = Form(None),
    observaciones: str = Form(""),
    periodo: str = Form(""),
):
    per = _periodo_valido(periodo or fecha[:7])
    try:
        with db_session() as conn:
            user = require_module(request, conn, "hielo")
            cid_val = int(cliente_id) if (cliente_id and str(cliente_id).strip().isdigit()) else None
            sid_val = int(sede_id) if (sede_id is not None and str(sede_id).strip().isdigit()) else (0 if sede_id == "" else None)
            info = actualizar_venta_hielo(
                conn,
                venta_id=venta_id,
                fecha=fecha,
                cliente_nombre=cliente_nombre,
                cliente_id=cid_val,
                sede_id=sid_val,
                sede_nombre=sede_nombre if sede_id is not None else None,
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
                estado_entrega=estado_entrega,
                fecha_entrega_programada=fecha_entrega_programada,
                hora_entrega_programada=hora_entrega_programada,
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


@router.post("/hielo/ventas/{venta_id}/entregar")
def post_hielo_entregar(
    request: Request,
    venta_id: int,
    fecha_entrega: str = Form(""),
    monto_cobrar: str = Form("0"),
    medio_pago: str = Form(""),
    observaciones: str = Form(""),
    periodo: str = Form(""),
    fase: str = Form("TODOS"),
):
    per = _periodo_valido(periodo)
    fase_ok = _fase_valida(fase)
    try:
        with db_session() as conn:
            user = require_module(request, conn, "hielo")
            info = entregar_venta_hielo(
                conn,
                venta_id=venta_id,
                fecha_entrega=fecha_entrega,
                monto_cobrar=float(to_float(monto_cobrar) or 0.0),
                medio_pago=medio_pago or None,
                observaciones=observaciones,
                creado_por=user.get("usuario", ""),
            )
            security.log_audit(
                conn, user, "hielo", "ENTREGAR_VENTA_HIELO", "hielo_venta", venta_id,
                f"Entregó pedido #{venta_id} ({info['bolsas_descontadas']} bol.) el {info['fecha_entrega_real']}, cobró S/ {info['monto_cobrado']:.2f}",
            )
        extra = f" · Cobrado S/ {info['monto_cobrado']:.2f}" if info["monto_cobrado"] > 0 else ""
        return redir(
            f"/hielo?periodo={per}&fase={fase_ok}",
            msg=f"Pedido #{venta_id} entregado ({info['bolsas_descontadas']} bolsas descontadas del Kardex{extra}).",
        )
    except (BusinessError, ValueError) as exc:
        return redir(f"/hielo?periodo={per}&fase={fase_ok}", err=str(exc))


@router.post("/hielo/ventas/{venta_id}/marcar-programado")
def post_hielo_marcar_programado(
    request: Request,
    venta_id: int,
    fecha_entrega_programada: str = Form(""),
    hora_entrega_programada: str = Form(""),
    periodo: str = Form(""),
    fase: str = Form("TODOS"),
):
    per = _periodo_valido(periodo)
    fase_ok = _fase_valida(fase)
    try:
        with db_session() as conn:
            user = require_module(request, conn, "hielo")
            info = marcar_venta_hielo_programada(
                conn,
                venta_id=venta_id,
                fecha_entrega_programada=fecha_entrega_programada,
                hora_entrega_programada=hora_entrega_programada,
                creado_por=user.get("usuario", ""),
            )
            security.log_audit(
                conn, user, "hielo", "MARCAR_PROGRAMADO_HIELO", "hielo_venta", venta_id,
                f"Revirtió venta #{venta_id} a PROGRAMADO (+{info['bolsas_restauradas']} bol. devueltas al stock)",
            )
        return redir(
            f"/hielo?periodo={per}&fase={fase_ok}",
            msg=f"Pedido #{venta_id} marcado como PROGRAMADO. Se devolvieron {info['bolsas_restauradas']} bol. al stock hasta su entrega.",
        )
    except (BusinessError, ValueError) as exc:
        return redir(f"/hielo?periodo={per}&fase={fase_ok}", err=str(exc))


@router.get("/api/hielo/ventas/{venta_id}/doc-data")
def api_hielo_venta_doc_data(request: Request, venta_id: int, formato: str = Query("")):
    with db_session() as conn:
        user = require_module(request, conn, "hielo")
        row = conn.execute("SELECT * FROM hielo_ventas WHERE id=?", (int(venta_id),)).fetchone()
        if not row:
            return JSONResponse({"detail": "Pedido de hielo no encontrado."}, status_code=404)
        v = dict(row)
        ctx = base_ctx(request, "hielo", f"Doc {venta_id}", conn, user)
        fmt = _formato_doc_hielo(formato, v.get("tipo_comprobante") or "NOTA")
        oficial_cod = _codigo_oficial_hielo(conn, v)
        return JSONResponse(construir_doc_data_hielo(ctx["cfg"], v, formato=fmt, oficial_codigo=oficial_cod))


@router.get("/hielo/ventas/{venta_id}/pdf")
def hielo_venta_pdf(
    request: Request,
    venta_id: int,
    formato: str = Query(""),
    download: int = Query(0),
):
    with db_session() as conn:
        user = require_module(request, conn, "hielo")
        row = conn.execute("SELECT * FROM hielo_ventas WHERE id=?", (int(venta_id),)).fetchone()
        if not row:
            return redir("/hielo", err="Pedido de hielo no encontrado.")
        v = dict(row)
        cod_np = codigo_nota_pedido_hielo(v)
        ctx = base_ctx(request, "hielo", f"PDF {cod_np}", conn, user)
        fmt = _formato_doc_hielo(formato, v.get("tipo_comprobante") or "NOTA")
        oficial_cod = _codigo_oficial_hielo(conn, v)
        pdf_bytes = generar_pdf_nota_pedido_hielo(ctx["cfg"], v, formato=fmt, oficial_codigo=oficial_cod)
    pref = {"FACTURA": "Factura", "BOLETA": "Boleta"}.get(fmt, "NotaPedido")
    filename = f"{pref}_{cod_np}.pdf"
    disp = "attachment" if download else "inline"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'{disp}; filename="{filename}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/hielo/ventas/{venta_id}/ticket", response_class=HTMLResponse)
def hielo_ticket_page(request: Request, venta_id: int, formato: str = Query("")):
    with db_session() as conn:
        user = require_module(request, conn, "hielo")
        row = conn.execute("SELECT * FROM hielo_ventas WHERE id=?", (int(venta_id),)).fetchone()
        if not row:
            return redir("/hielo", err="Pedido de hielo no encontrado.")
        v = dict(row)
        cod_np = codigo_nota_pedido_hielo(v)
        fmt = _formato_doc_hielo(formato, v.get("tipo_comprobante") or "NOTA")
        oficial_cod = _codigo_oficial_hielo(conn, v)
        titulo = (
            f"Factura {oficial_cod or cod_np}" if fmt == "FACTURA"
            else (f"Boleta {oficial_cod or cod_np}" if fmt == "BOLETA" else f"Nota de Pedido {cod_np}")
        )
        ctx = base_ctx(request, "hielo", titulo, conn, user)
        wa_url = _build_wa_url_hielo(ctx["cfg"], v, formato=fmt, oficial_codigo=oficial_cod)
        maps_link = build_google_maps_link(
            v.get("ubicacion_maps", ""), "", v.get("distrito", ""),
            v.get("cliente_nombre", ""), v.get("sede_nombre", ""),
        )
        pref = {"FACTURA": "Factura", "BOLETA": "Boleta"}.get(fmt, "NotaPedido")
        pdf_url = f"/hielo/ventas/{venta_id}/pdf?formato={fmt}"
        pdf_filename = f"{pref}_{cod_np}.pdf"
        doc_data_url = f"/api/hielo/ventas/{venta_id}/doc-data?formato={fmt}"
        img_filename = f"{pref}_{cod_np}.png"
        ctx.update({
            "v": v,
            "codigo_np": cod_np,
            "metodos_pago": metodos_pago_lineas(ctx["cfg"]),
            "formato_doc": fmt,
            "oficial_codigo": oficial_cod,
            "pdf_url": pdf_url,
            "pdf_filename": pdf_filename,
            "doc_data_url": doc_data_url,
            "img_filename": img_filename,
            "wa_url": wa_url,
            "maps_link": maps_link,
        })
        return templates.TemplateResponse(request, "hielo_ticket.html", ctx)


@router.post("/hielo/metodos-pago")
def post_hielo_metodos_pago(
    request: Request,
    pago_yape_numero: str = Form(""),
    pago_yape_titular: str = Form(""),
    pago_plin_numero: str = Form(""),
    pago_plin_titular: str = Form(""),
    pago_banco_nombre: str = Form(""),
    pago_banco_cuenta: str = Form(""),
    pago_banco_cci: str = Form(""),
    pago_banco_titular: str = Form(""),
    periodo: str = Form(""),
    fase: str = Form("TODOS"),
):
    per = _periodo_valido(periodo)
    fase_ok = _fase_valida(fase)
    updates = {
        "pago_yape_numero": "".join(ch for ch in (pago_yape_numero or "") if ch.isdigit())[:15],
        "pago_yape_titular": (pago_yape_titular or "").strip()[:80],
        "pago_plin_numero": "".join(ch for ch in (pago_plin_numero or "") if ch.isdigit())[:15],
        "pago_plin_titular": (pago_plin_titular or "").strip()[:80],
        "pago_banco_nombre": (pago_banco_nombre or "").strip()[:60],
        "pago_banco_cuenta": (pago_banco_cuenta or "").strip()[:60],
        "pago_banco_cci": (pago_banco_cci or "").strip()[:60],
        "pago_banco_titular": (pago_banco_titular or "").strip()[:80],
    }
    resumen_mp = resumen_metodos_pago_texto(updates)
    if resumen_mp:
        updates["doc_cuentas_pago"] = resumen_mp
    with db_session() as conn:
        user = require_module(request, conn, "hielo")
        for k, v in updates.items():
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES (?, ?)", (k, v))
        security.log_audit(
            conn, user, "hielo", "EDITAR", "config", "metodos_pago",
            f"Actualizó métodos de pago: {resumen_mp or '(vacío)'}",
        )
    return redir(f"/hielo?periodo={per}&fase={fase_ok}", msg="Métodos de pago actualizados para Notas de Pedido y PDF.")


@router.post("/hielo/ventas/{venta_id}/emitir-comprobante")
def post_hielo_emitir_comprobante(
    request: Request,
    venta_id: int,
    tipo_doc: str = Form("03"),
    ruc: str = Form(""),
    razon_social: str = Form(""),
    direccion: str = Form(""),
    periodo: str = Form(""),
    fase: str = Form("TODOS"),
):
    per = _periodo_valido(periodo)
    fase_ok = _fase_valida(fase)
    try:
        with db_session() as conn:
            user = require_module(request, conn, "hielo")
            res = emitir_comprobante_desde_hielo(
                conn,
                venta_id=venta_id,
                tipo_doc=tipo_doc,
                ruc=ruc,
                razon_social=razon_social,
                direccion=direccion,
                creado_por=user.get("usuario", ""),
            )
            security.log_audit(
                conn, user, "hielo", "EMITIR_COMPROBANTE_HIELO", "hielo_venta", venta_id,
                f"Emitió {res['formato']} ({res['codigo']}) desde venta hielo #{venta_id}"
                + (f" · RUC {res['ruc_guardado']}" if res.get("ruc_guardado") else "")
                + (" [OFICIAL]" if res["es_oficial"] else " [REFERENCIAL PREOP]"),
            )
        if res["es_oficial"]:
            return redir(
                f"/hielo?periodo={per}&fase={fase_ok}&last_venta_id={venta_id}",
                msg=f"{res['formato'].title()} oficial {res['codigo']} emitida y lista para enviar en PDF.",
            )
        return redir(
            f"/hielo/ventas/{venta_id}/ticket?formato={res['formato']}",
            msg=f"{res['formato'].title()} referencial ({res['codigo']}) generada (aislada en PREOPERATIVO).",
        )
    except (BusinessError, ValueError) as exc:
        return redir(f"/hielo?periodo={per}&fase={fase_ok}", err=str(exc))


@router.post("/hielo/insumos")
def post_hielo_insumo_guardar(
    request: Request,
    codigo: str = Form(...),
    nombre: str = Form(...),
    unidad: str = Form("und"),
    stock_minimo: str = Form("0"),
    costo_unit: str = Form("0"),
    notas: str = Form(""),
    periodo: str = Form(""),
    fase: str = Form("TODOS"),
):
    per = _periodo_valido(periodo)
    fase_ok = _fase_valida(fase)
    try:
        with db_session() as conn:
            user = require_module(request, conn, "hielo")
            cod = guardar_insumo_hielo(
                conn,
                codigo=codigo,
                nombre=nombre,
                unidad=unidad,
                stock_minimo=float(to_float(stock_minimo) or 0.0),
                costo_unit=float(to_float(costo_unit) or 0.0),
                notas=notas,
            )
            security.log_audit(conn, user, "hielo", "GUARDAR_INSUMO_HIELO", "hielo_insumo", cod, f"Guardó insumo hielo {cod} ({nombre})")
        return redir(f"/hielo?periodo={per}&fase={fase_ok}#kardex", msg=f"Insumo '{cod}' guardado correctamente.")
    except (BusinessError, ValueError) as exc:
        return redir(f"/hielo?periodo={per}&fase={fase_ok}#kardex", err=str(exc))


@router.post("/hielo/insumos/movimiento")
def post_hielo_insumo_mov(
    request: Request,
    fecha: str = Form(...),
    insumo_codigo: str = Form(...),
    tipo: str = Form("COMPRA"),
    cantidad: str = Form(...),
    costo_total: str = Form("0"),
    proveedor: str = Form(""),
    medio_pago: str = Form("EFECTIVO"),
    notas: str = Form(""),
    registrar_gasto: Optional[str] = Form(None),
    periodo: str = Form(""),
    fase: str = Form("TODOS"),
):
    per = _periodo_valido(periodo or fecha[:7])
    fase_ok = _fase_valida(fase)
    try:
        with db_session() as conn:
            user = require_module(request, conn, "hielo")
            reg_g = str(registrar_gasto or "").strip().lower() in ("1", "on", "true", "si")
            mid = registrar_mov_insumo_hielo(
                conn,
                fecha=fecha,
                insumo_codigo=insumo_codigo,
                tipo=tipo,
                cantidad=float(to_float(cantidad) or 0.0),
                costo_total=float(to_float(costo_total) or 0.0),
                notas=notas,
                creado_por=user.get("usuario", ""),
                registrar_gasto=reg_g,
                medio_pago=medio_pago,
                proveedor=proveedor,
            )
            security.log_audit(
                conn, user, "hielo", "MOV_INSUMO_HIELO", "hielo_insumo_mov", mid,
                f"Movimiento insumo #{mid}: {tipo} {cantidad}x {insumo_codigo}" + (" (+gasto)" if reg_g else ""),
            )
        extra = " y gasto registrado en caja hielo" if (reg_g and tipo.upper() == "COMPRA") else ""
        return redir(f"/hielo?periodo={per}&fase={fase_ok}#kardex", msg=f"Stock de insumo actualizado{extra}.")
    except (BusinessError, ValueError) as exc:
        return redir(f"/hielo?periodo={per}&fase={fase_ok}#kardex", err=str(exc))


@router.post("/hielo/insumos/bom")
def post_hielo_insumo_bom(
    request: Request,
    producto_codigo: str = Form(...),
    insumo_codigo: str = Form(...),
    cantidad_por_bolsa: str = Form(...),
    periodo: str = Form(""),
    fase: str = Form("TODOS"),
):
    per = _periodo_valido(periodo)
    fase_ok = _fase_valida(fase)
    try:
        with db_session() as conn:
            user = require_module(request, conn, "hielo")
            qty = float(to_float(cantidad_por_bolsa) or 0.0)
            guardar_bom_hielo(conn, producto_codigo, insumo_codigo, qty)
            security.log_audit(
                conn, user, "hielo", "BOM_INSUMO_HIELO", "hielo_insumos_bom",
                f"{producto_codigo}:{insumo_codigo}",
                f"Receta empaque {producto_codigo} -> {qty}x {insumo_codigo}",
            )
        return redir(f"/hielo?periodo={per}&fase={fase_ok}#kardex", msg="Receta de empaque actualizada.")
    except (BusinessError, ValueError) as exc:
        return redir(f"/hielo?periodo={per}&fase={fase_ok}#kardex", err=str(exc))


@router.post("/hielo/insumos/movimiento/{mov_id}/eliminar")
def post_hielo_insumo_mov_eliminar(
    request: Request,
    mov_id: int,
    periodo: str = Form(""),
    fase: str = Form("TODOS"),
):
    per = _periodo_valido(periodo)
    fase_ok = _fase_valida(fase)
    try:
        with db_session() as conn:
            user = require_module(request, conn, "hielo")
            eliminar_mov_insumo_hielo(conn, mov_id)
            security.log_audit(conn, user, "hielo", "ELIMINAR_MOV_INSUMO_HIELO", "hielo_insumo_mov", mov_id, f"Eliminó mov. insumo #{mov_id}")
        return redir(f"/hielo?periodo={per}&fase={fase_ok}#kardex", msg="Movimiento de insumo eliminado y stock recalculado.")
    except BusinessError as exc:
        return redir(f"/hielo?periodo={per}&fase={fase_ok}#kardex", err=str(exc))


@router.get("/hielo/ventas/{venta_id}/cobrar")
def _cobrar_get_noop():
    return redir("/hielo")


@router.post("/hielo/ventas/{venta_id}/cobrar")
def post_hielo_cobrar(
    request: Request,
    venta_id: int,
    monto: str = Form(...),
    medio_pago: Optional[str] = Form(None),
    fecha_cobro: str = Form(""),
    periodo: str = Form(""),
):
    per = _periodo_valido(periodo)
    try:
        with db_session() as conn:
            user = require_module(request, conn, "hielo")
            info = cobrar_venta_hielo(
                conn, venta_id, float(to_float(monto) or 0.0),
                medio_pago or None, fecha_cobro=fecha_cobro, creado_por=user.get("usuario", ""),
            )
            security.log_audit(
                conn, user, "hielo", "COBRAR_VENTA_HIELO", "hielo_venta", venta_id,
                f"Cobro S/ {info['monto_aplicado']:.2f} en venta hielo #{venta_id} ({info['estado_pago']})",
            )
        return redir(f"/hielo?periodo={per}", msg=f"Cobro registrado (S/ {info['monto_aplicado']:.2f}). Estado: {info['estado_pago']}.")
    except (BusinessError, ValueError) as exc:
        return redir(f"/hielo?periodo={per}", err=str(exc))


def _csv_safe(val):
    if isinstance(val, str) and val.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + val
    return val


@router.get("/api/hielo/cierre-dia")
def api_hielo_cierre_dia(request: Request, fecha: str = Query("")):
    with db_session() as conn:
        require_module(request, conn, "hielo")
        try:
            data = cierre_caja_diario_hielo(conn, fecha)
            return JSONResponse(data)
        except BusinessError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)


@router.post("/api/hielo/cierre-dia/arqueo")
async def api_hielo_guardar_arqueo(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"detail": "Cuerpo JSON inválido."}, status_code=400)
    fecha = str(body.get("fecha") or "").strip()
    obs = str(body.get("observaciones") or "").strip()
    try:
        c_ef = float(body.get("contado_efectivo") or 0.0)
        c_yp = float(body.get("contado_yape_plin") or 0.0)
        c_tr = float(body.get("contado_transferencia") or 0.0)
    except (TypeError, ValueError):
        return JSONResponse({"detail": "Los montos contados deben ser numéricos."}, status_code=400)
    with db_session() as conn:
        user = require_module(request, conn, "hielo")
        try:
            data = guardar_arqueo_caja_diario(
                conn,
                fecha_iso=fecha,
                contado_efectivo=c_ef,
                contado_yape_plin=c_yp,
                contado_transferencia=c_tr,
                observaciones=obs,
                usuario=user.get("usuario", ""),
            )
            arq = data.get("arqueo_guardado") or {}
            security.log_audit(
                conn, user, "hielo", "ARQUEO_CAJA", "cierres_caja_diario", arq.get("id", 0),
                f"Arqueo {data['fecha']}: {arq.get('estado')} (dif. S/ {float(arq.get('diferencia_total') or 0):.2f})",
            )
            return JSONResponse(data)
        except BusinessError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)


@router.get("/hielo/export/csv")
def export_hielo_csv(
    request: Request,
    tipo: str = Query("ventas"),
    periodo: str = Query(""),
    fase: str = Query("TODOS"),
):
    per = _periodo_valido(periodo)
    fase_ok = _fase_valida(fase)
    tp = (tipo or "ventas").strip().lower()
    if tp not in ("ventas", "gastos", "kardex"):
        tp = "ventas"
    with db_session() as conn:
        require_module(request, conn, "hielo")
        res = resumen_hielo(conn, per, fase=fase_ok)

    buf = io.StringIO()
    w = csv.writer(buf)
    if tp == "ventas":
        w.writerow([
            "ID", "Fecha", "Fase", "Cliente", "DNI_RUC", "Telefono", "Distrito",
            "Producto", "Cantidad", "Bono", "PrecioUnit", "Delivery", "Total",
            "Cobrado", "MedioPago", "Estado", "EstadoEntrega", "FechaEntregaProgramada",
            "HoraEntrega", "FechaEntregaReal", "Anulada", "DestinoDevolucion",
            "Reembolso", "MotivoAnulacion", "Observaciones",
        ])
        for v in res["ventas"]:
            w.writerow([
                v["id"], _csv_safe(v["fecha"]), _csv_safe(v.get("periodo_contable", "PREOPERATIVO")),
                _csv_safe(v["cliente_nombre"]), _csv_safe(v.get("dni", "")),
                _csv_safe(v.get("telefono", "")), _csv_safe(v.get("distrito", "")),
                _csv_safe(v["producto"]), v["cantidad"], v.get("bonificacion", 0),
                f"{float(v['precio_unit'] or 0):.2f}", f"{float(v.get('delivery_cobrado') or 0):.2f}",
                f"{float(v['total'] or 0):.2f}", f"{float(v.get('pagado') or 0):.2f}",
                _csv_safe(v.get("medio_pago", "")), _csv_safe(v.get("estado_pago", "")),
                _csv_safe(v.get("estado_entrega", "ENTREGADO")),
                _csv_safe(v.get("fecha_entrega_programada", "")),
                _csv_safe(v.get("hora_entrega_programada", "")),
                _csv_safe(v.get("fecha_entrega_real", "")),
                "SI" if int(v.get("anulada") or 0) else "NO",
                _csv_safe(v.get("destino_devolucion", "")),
                f"{float(v.get('monto_reembolso') or 0):.2f}",
                _csv_safe(v.get("motivo_anulacion", "")),
                _csv_safe(v.get("observaciones", "")),
            ])
    elif tp == "gastos":
        w.writerow(["ID", "Fecha", "Fase", "Categoria", "Descripcion", "Proveedor", "MedioPago", "Monto", "Observaciones"])
        for g in res["gastos"]:
            w.writerow([
                g["id"], _csv_safe(g["fecha"]), _csv_safe(g.get("periodo_contable", "PREOPERATIVO")),
                _csv_safe(g["categoria"]), _csv_safe(g["descripcion"]),
                _csv_safe(g.get("proveedor", "")), _csv_safe(g.get("medio_pago", "")),
                f"{float(g['monto'] or 0):.2f}", _csv_safe(g.get("observaciones", "")),
            ])
    else:
        w.writerow(["ID", "Fecha", "Producto", "Tipo", "Ubicacion", "Maquina", "Signo", "Cantidad", "Saldo", "Inicio", "Fin", "Notas"])
        for m in res["kardex"]:
            ini = f"{m.get('fecha_inicio', '')} {m.get('hora_inicio', '')}".strip()
            fin = f"{m.get('fecha_fin', '')} {m.get('hora_fin', '')}".strip()
            w.writerow([
                m["id"], _csv_safe(m["fecha"]), _csv_safe(m["producto"]), _csv_safe(m["tipo"]),
                _csv_safe(m.get("ubicacion", "CONGELADORA")), _csv_safe(m.get("maquina_nombre", "")),
                "+" if m.get("signo", 1) > 0 else "-", m["cantidad"], m.get("saldo_resultante", 0),
                _csv_safe(ini), _csv_safe(fin), _csv_safe(m.get("notas", "")),
            ])
    safe_per = per.replace("-", "")
    return Response(
        content=b"\xef\xbb\xbf" + buf.getvalue().encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="hielo_{tp}_{safe_per}.csv"'},
    )


@router.post("/hielo/ventas/{venta_id}/anular")
def post_hielo_venta_anular(
    request: Request,
    venta_id: int,
    motivo: str = Form(""),
    destino_devolucion: str = Form("DEVOLVER_STOCK"),
    monto_reembolso: str = Form("0"),
    periodo: str = Form(""),
    fase: str = Form("TODOS"),
):
    per = _periodo_valido(periodo)
    fase_ok = _fase_valida(fase)
    try:
        with db_session() as conn:
            user = require_module(request, conn, "hielo")
            info = anular_venta_hielo(
                conn,
                venta_id=venta_id,
                motivo=motivo,
                destino_devolucion=destino_devolucion,
                monto_reembolso=float(to_float(monto_reembolso) or 0.0),
                creado_por=user.get("usuario", ""),
            )
            dest_txt = "reingresó a Cámara de Frío" if info["destino_devolucion"] == "DEVOLVER_STOCK" else "quedó registrada como Merma"
            reemb_txt = f" Reembolso: S/ {info['monto_reembolso']:.2f}." if info["monto_reembolso"] > 0 else ""
            security.log_audit(
                conn, user, "hielo", "ANULAR_VENTA_HIELO", "hielo_venta", venta_id,
                f"Anuló venta #{venta_id} ({info['cliente_nombre']}, {info['bolsas']}x {info['producto']}) -> {info['destino_devolucion']}.{reemb_txt} Motivo: {motivo or '-'}",
            )
        return redir(
            f"/hielo?periodo={per}&fase={fase_ok}",
            msg=f"Venta #{venta_id} anulada y excluida de los KPIs ({info['bolsas']} bol. {dest_txt}).{reemb_txt}",
        )
    except (BusinessError, ValueError) as exc:
        return redir(f"/hielo?periodo={per}&fase={fase_ok}", err=str(exc))


@router.post("/hielo/ventas/{venta_id}/reactivar")
def post_hielo_venta_reactivar(
    request: Request,
    venta_id: int,
    periodo: str = Form(""),
    fase: str = Form("TODOS"),
):
    per = _periodo_valido(periodo)
    fase_ok = _fase_valida(fase)
    try:
        with db_session() as conn:
            user = require_module(request, conn, "hielo")
            reactivar_venta_hielo(conn, venta_id, creado_por=user.get("usuario", ""))
            security.log_audit(
                conn, user, "hielo", "REACTIVAR_VENTA_HIELO", "hielo_venta", venta_id,
                f"Reactivó venta de hielo #{venta_id}",
            )
        return redir(f"/hielo?periodo={per}&fase={fase_ok}", msg=f"Venta #{venta_id} reactivada; KPIs y Kardex actualizados.")
    except BusinessError as exc:
        return redir(f"/hielo?periodo={per}&fase={fase_ok}", err=str(exc))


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
    next_url: str = Form(""),
    item_id: str = Form(""),
    item_cantidad: str = Form(""),
    tiene_comprobante: str = Form("0"),
    tipo_comprobante: str = Form(""),
    serie_comprobante: str = Form(""),
    numero_comprobante: str = Form(""),
    ruc_proveedor: str = Form(""),
):
    per = _periodo_valido(periodo or fecha[:7])
    dest_ok = safe_next_url(next_url, f"/hielo?periodo={per}") if (next_url or "").strip() else f"/hielo?periodo={per}"
    try:
        with db_session() as conn:
            user = require_module(request, conn, "hielo")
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
            security.log_audit(
                conn, user, "hielo", "CREAR_GASTO_HIELO", "hielo_gasto", gid,
                f"Gasto rápido #{gid}: {categoria} - S/ {float(to_float(monto) or 0.0):.2f}{extra}",
            )
        msg_ok = "Gasto registrado e ingresado al almacén." if (it_id_int and it_qty > 0) else "Gasto operativo registrado correctamente."
        return redir(dest_ok, msg=msg_ok)
    except (BusinessError, ValueError) as exc:
        return redir(dest_ok, err=str(exc))


@router.post("/hielo/gastos/{gasto_id}/ingresar-almacen")
def post_hielo_gasto_ingresar_almacen(
    request: Request,
    gasto_id: int,
    item_id: str = Form(...),
    item_cantidad: str = Form(...),
    next_url: str = Form(""),
):
    dest = safe_next_url(next_url, "/compras")
    try:
        with db_session() as conn:
            user = require_module(request, conn, "hielo")
            it_id_int = int(item_id) if (item_id and str(item_id).strip().isdigit()) else 0
            qty = float(to_float(item_cantidad) or 0.0)
            res = vincular_gasto_existente_almacen(
                conn, gasto_id, it_id_int, qty, creado_por=user.get("usuario", "")
            )
            security.log_audit(
                conn, user, "hielo", "GASTO_A_ALMACEN", "hielo_gasto", gasto_id,
                f"Ingresó gasto #{gasto_id} al almacén: +{res['cantidad']:g} {res['codigo']}",
            )
        return redir(dest, msg=f"Ingresado al almacén: +{res['cantidad']:g} {res['nombre']} (sin duplicar gasto).")
    except (BusinessError, ValueError) as exc:
        return redir(dest, err=str(exc))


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
    next_url: str = Form(""),
    tiene_comprobante: str = Form("0"),
    tipo_comprobante: str = Form(""),
    serie_comprobante: str = Form(""),
    numero_comprobante: str = Form(""),
    ruc_proveedor: str = Form(""),
):
    per = _periodo_valido(periodo or fecha[:7])
    fallback = f"/hielo?periodo={per}"
    dest = safe_next_url(next_url, fallback)
    try:
        with db_session() as conn:
            user = require_module(request, conn, "hielo")
            tc_flag = str(tiene_comprobante or "").strip().lower() in ("1", "on", "true", "si")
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
                tiene_comprobante=tc_flag,
                tipo_comprobante=tipo_comprobante,
                serie_comprobante=serie_comprobante,
                numero_comprobante=numero_comprobante,
                ruc_proveedor=ruc_proveedor,
            )
            security.log_audit(
                conn, user, "hielo", "EDITAR_GASTO_HIELO", "hielo_gasto", gasto_id,
                f"Editó gasto hielo #{gasto_id}: {categoria} - S/ {float(to_float(monto) or 0.0):.2f}",
            )
        return redir(dest, msg="Gasto de hielo actualizado y flujo recalculado.")
    except (BusinessError, ValueError) as exc:
        return redir(dest, err=str(exc))


@router.post("/hielo/gastos/{gasto_id}/eliminar")
def post_hielo_gasto_eliminar(
    request: Request,
    gasto_id: int,
    periodo: str = Form(""),
    next_url: str = Form(""),
):
    per = _periodo_valido(periodo)
    fallback = f"/hielo?periodo={per}"
    dest = safe_next_url(next_url, fallback)
    try:
        with db_session() as conn:
            user = require_module(request, conn, "hielo")
            eliminar_gasto_hielo(conn, gasto_id)
            security.log_audit(
                conn, user, "hielo", "ELIMINAR_GASTO_HIELO", "hielo_gasto", gasto_id,
                f"Eliminó gasto de hielo #{gasto_id}",
            )
        return redir(dest, msg="Gasto de hielo eliminado y flujo recalculado.")
    except BusinessError as exc:
        return redir(dest, err=str(exc))


@router.post("/hielo/stock")
def post_hielo_stock(
    request: Request,
    fecha: str = Form(...),
    producto: str = Form(...),
    tipo: str = Form(...),
    cantidad: int = Form(...),
    ubicacion: str = Form("CONGELADORA"),
    maquina_id: Optional[str] = Form(None),
    fecha_inicio: str = Form(""),
    hora_inicio: str = Form(""),
    fecha_fin: str = Form(""),
    hora_fin: str = Form(""),
    notas: str = Form(""),
    periodo: str = Form(""),
    next_url: str = Form(""),
):
    per = _periodo_valido(periodo or fecha[:7])
    dest = safe_next_url(next_url, f"/hielo?periodo={per}") if (next_url or "").strip() else f"/hielo?periodo={per}"
    try:
        with db_session() as conn:
            user = require_module(request, conn, "hielo")
            maq_val = int(maquina_id) if (maquina_id and str(maquina_id).strip().isdigit()) else None
            mid = crear_mov_stock_hielo(
                conn,
                fecha=fecha,
                producto=producto,
                tipo=tipo,
                cantidad=cantidad,
                ubicacion=ubicacion,
                maquina_id=maq_val,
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
        return redir(dest, msg="Movimiento registrado en el Kardex de hielo.")
    except (BusinessError, ValueError) as exc:
        return redir(dest, err=str(exc))


@router.post("/hielo/stock/reconciliar")
def post_hielo_stock_reconciliar(
    request: Request,
    periodo: str = Form(""),
    next_url: str = Form(""),
):
    per = _periodo_valido(periodo)
    dest = safe_next_url(next_url, f"/hielo?periodo={per}#kardex") if (next_url or "").strip() else f"/hielo?periodo={per}#kardex"
    with db_session() as conn:
        user = require_module(request, conn, "hielo")
        info = reconciliar_kardex_hielo(conn)
        security.log_audit(
            conn, user, "hielo", "RECONCILIAR_KARDEX_HIELO", "hielo_stock", "kardex",
            f"Reconcilió Kardex hielo: {info}",
        )
    return redir(
        dest,
        msg=(
            f"Kardex reconciliado: {info['eliminados_programados']} salida(s) indebida(s) de pedidos programados eliminada(s), "
            f"{info['faltantes_creados']} salida(s) faltante(s) creada(s), {info['corregidos']} ajuste(s)."
        ),
    )


@router.post("/hielo/stock/analizar-notas")
def post_hielo_stock_analizar_notas(
    request: Request,
    periodo: str = Form(""),
    next_url: str = Form(""),
):
    per = _periodo_valido(periodo)
    dest = safe_next_url(next_url, f"/hielo?periodo={per}") if (next_url or "").strip() else f"/hielo?periodo={per}"
    with db_session() as conn:
        user = require_module(request, conn, "hielo")
        info = analizar_notas_kardex_hielo(conn)
        security.log_audit(
            conn, user, "hielo", "ANALIZAR_NOTAS_HIELO", "hielo_stock", "lote",
            f"Analizó {info['revisados']} nota(s) del Kardex hielo; {info['actualizados']} horario(s) completados.",
        )
    return redir(
        dest,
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
    ubicacion: str = Form("CONGELADORA"),
    maquina_id: Optional[str] = Form(None),
    fecha_inicio: str = Form(""),
    hora_inicio: str = Form(""),
    fecha_fin: str = Form(""),
    hora_fin: str = Form(""),
    notas: str = Form(""),
    periodo: str = Form(""),
    next_url: str = Form(""),
):
    per = _periodo_valido(periodo or fecha[:7])
    dest = safe_next_url(next_url, f"/hielo?periodo={per}") if (next_url or "").strip() else f"/hielo?periodo={per}"
    try:
        with db_session() as conn:
            user = require_module(request, conn, "hielo")
            maq_val = int(maquina_id) if (maquina_id and str(maquina_id).strip().isdigit()) else None
            actualizar_mov_stock_hielo(
                conn,
                mov_id=mov_id,
                fecha=fecha,
                producto=producto,
                tipo=tipo,
                cantidad=cantidad,
                ubicacion=ubicacion,
                maquina_id=maq_val,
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
        return redir(dest, msg="Movimiento de Kardex actualizado y stock recalculado.")
    except (BusinessError, ValueError) as exc:
        return redir(dest, err=str(exc))


@router.post("/hielo/stock/{mov_id}/eliminar")
def post_hielo_stock_eliminar(
    request: Request,
    mov_id: int,
    periodo: str = Form(""),
    next_url: str = Form(""),
):
    per = _periodo_valido(periodo)
    dest = safe_next_url(next_url, f"/hielo?periodo={per}") if (next_url or "").strip() else f"/hielo?periodo={per}"
    try:
        with db_session() as conn:
            user = require_module(request, conn, "hielo")
            eliminar_mov_stock_hielo(conn, mov_id)
            security.log_audit(
                conn, user, "hielo", "ELIMINAR_STOCK_HIELO", "hielo_stock", mov_id,
                f"Eliminó movimiento Kardex hielo #{mov_id}",
            )
        return redir(dest, msg="Movimiento de Kardex eliminado y stock recalculado.")
    except BusinessError as exc:
        return redir(dest, err=str(exc))
