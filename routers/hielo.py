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
from database import db_session, reconciliar_kardex_hielo
from hielo_ops import (
    calcular_costo_real_bolsa,
    cierre_caja_diario_hielo,
    eliminar_maquina_hielo,
    guardar_maquina_hielo,
    listar_maquinas_hielo,
    simular_inversion_hielo,
    stock_hielo_por_ubicacion,
)
from models import (
    CATEGORIAS_GASTO_HIELO, MEDIOS_PAGO_VENTA, PRODUCTOS_HIELO,
    TIPOS_ADQ_EQUIPO, TIPOS_EQUIPO_HIELO, TIPOS_MOV_HIELO, UBICACIONES_HIELO,
)
from routers.deps import base_ctx, redir, require_module, templates, to_float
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
    eliminar_mov_stock_hielo,
    eliminar_venta_hielo,
    entregar_venta_hielo,
    listar_todas_sedes_por_cliente,
    marcar_venta_hielo_programada,
    pasar_venta_hielo_a_oficial,
    reactivar_venta_hielo,
    resumen_hielo,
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


@router.get("/hielo", response_class=HTMLResponse)
@router.get("/gestion-paralela", response_class=HTMLResponse)
def hielo_page(request: Request, periodo: str = "", fase: str = "TODOS"):
    per = _periodo_valido(periodo)
    fase_ok = _fase_valida(fase)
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
        ctx = base_ctx(request, "hielo", "Hielo, Congeladora 339L, Máquinas y Caja", conn, user)
        ctx.update({
            "periodo": per,
            "fase": fase_ok,
            "periodo_actual": date.today().strftime("%Y-%m"),
            "res": res,
            "maquinas": maquinas,
            "stock_ubicaciones": stock_ub,
            "costo_bolsa": costo_bolsa,
            "sim_default": sim_default,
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
            "MEDIOS_PAGO_HIELO": ["EFECTIVO", "YAPE_PLIN", "TRANSFERENCIA", "CREDITO"],
            "MEDIOS_PAGO_GASTO": ["EFECTIVO", "YAPE_PLIN", "TRANSFERENCIA", "TARJETA"],
            "MEDIOS_PAGO_VENTA": MEDIOS_PAGO_VENTA,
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
        return redir(f"/hielo?periodo={per}", msg=msg_ok)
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


@router.get("/hielo/ventas/{venta_id}/ticket", response_class=HTMLResponse)
def hielo_ticket_page(request: Request, venta_id: int):
    import re
    from urllib.parse import quote
    with db_session() as conn:
        user = require_module(request, conn, "hielo")
        row = conn.execute("SELECT * FROM hielo_ventas WHERE id=?", (int(venta_id),)).fetchone()
        if not row:
            return redir("/hielo", err="Pedido de hielo no encontrado.")
        v = dict(row)
        ctx = base_ctx(request, "hielo", f"Nota de Pedido #{venta_id:05d}", conn, user)
        tel_d = re.sub(r"\D", "", v.get("telefono") or "")
        wa_url = ""
        if tel_d:
            if len(tel_d) == 9:
                tel_d = "51" + tel_d
            prod_lbl = "Hielo bolsa 1.5 kg" if v["producto"] == "ICE15KG" else ("Hielo bolsa 3 kg" if v["producto"] == "ICE3KG" else v["producto"])
            saldo = max(0.0, float(v["total"] or 0.0) - float(v["pagado"] or 0.0))
            es_prog = (v.get("estado_entrega") or "ENTREGADO") == "PROGRAMADO" and not int(v.get("anulada") or 0)
            est_txt = (
                f"Entrega programada: {v.get('fecha_entrega_programada') or v['fecha']} {v.get('hora_entrega_programada') or ''}".strip()
                if es_prog else f"Entregado el: {v.get('fecha_entrega_real') or v['fecha']}"
            )
            msg_wa = (
                f"Hola {v['cliente_nombre']}, te enviamos el resumen de tu pedido #{v['id']:05d} en {ctx['cfg']['nombre_comercial']}:\n"
                f"• {v['cantidad']}x {prod_lbl}" + (f" (+{v['bonificacion']} gratis)" if v.get("bonificacion") else "") + "\n"
                f"• Total: S/ {float(v['total']):.2f} | Pagado: S/ {float(v['pagado']):.2f}"
                + (f" | Saldo: S/ {saldo:.2f}" if saldo > 0.01 else " (Cancelado)") + "\n"
                f"• {est_txt}"
            )
            wa_url = f"https://wa.me/{tel_d}?text={quote(msg_wa, safe='')}"
        maps_link = build_google_maps_link(
            v.get("ubicacion_maps", ""), "", v.get("distrito", ""),
            v.get("cliente_nombre", ""), v.get("sede_nombre", ""),
        )
        ctx.update({"v": v, "wa_url": wa_url, "maps_link": maps_link})
        return templates.TemplateResponse(request, "hielo_ticket.html", ctx)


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
    ubicacion: str = Form("CONGELADORA"),
    maquina_id: Optional[str] = Form(None),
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
        return redir(f"/hielo?periodo={per}", msg="Movimiento registrado en el Kardex de hielo.")
    except (BusinessError, ValueError) as exc:
        return redir(f"/hielo?periodo={per}", err=str(exc))


@router.post("/hielo/stock/reconciliar")
def post_hielo_stock_reconciliar(
    request: Request,
    periodo: str = Form(""),
):
    per = _periodo_valido(periodo)
    with db_session() as conn:
        user = require_module(request, conn, "hielo")
        info = reconciliar_kardex_hielo(conn)
        security.log_audit(
            conn, user, "hielo", "RECONCILIAR_KARDEX_HIELO", "hielo_stock", "kardex",
            f"Reconcilió Kardex hielo: {info}",
        )
    return redir(
        f"/hielo?periodo={per}#kardex",
        msg=(
            f"Kardex reconciliado: {info['eliminados_programados']} salida(s) indebida(s) de pedidos programados eliminada(s), "
            f"{info['faltantes_creados']} salida(s) faltante(s) creada(s), {info['corregidos']} ajuste(s)."
        ),
    )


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
    ubicacion: str = Form("CONGELADORA"),
    maquina_id: Optional[str] = Form(None),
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
