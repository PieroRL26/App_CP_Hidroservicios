"""routers/crm.py - CRM de Clientes, Radar 2.0, Hoja de Ruta y WhatsApp Booster."""
from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Dict, List, Optional

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

import prediction_engine
import security
from database import PROMOS_DIR, db_session, rows
from models import MEDIOS_PAGO_VENTA
from routers.deps import base_ctx, read_upload_limited, redir, require_module, safe_next_url, sanitize_filename, templates, to_float, validate_file_magic
from services import (
    BusinessError,
    clientes_listado,
    crear_hoja_ruta,
    crear_hoja_ruta_desde_programados_hielo,
    eliminar_cliente,
    eliminar_sede_cliente,
    entregar_parada_hoja_ruta,
    ficha_cliente,
    guardar_cliente,
    guardar_sede_cliente,
    hoja_ruta_detalle,
    listar_hojas_ruta,
    listar_sedes_cliente,
    render_whatsapp_template,
)

router = APIRouter()

ALLOWED_PROMO_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".pdf"}


class WhatsappPreviewIn(BaseModel):
    template_id: int
    cliente_id: int
    producto: str = "BID20R"
    cantidad: int = 2
    promo_url: str = ""
    items: Optional[List[Dict[str, object]]] = None


# =============================================================================
# CRM DE CLIENTES
# =============================================================================
@router.get("/clientes", response_class=HTMLResponse)
def clientes_page(request: Request, q: str = "", zona: str = "TODAS"):
    with db_session() as conn:
        user = require_module(request, conn, "clientes")
        lista = clientes_listado(conn)
        if q.strip():
            ql = q.strip().lower()
            lista = [c for c in lista if ql in c["nombre"].lower() or ql in (c.get("doc_num") or "").lower()
                     or ql in (c.get("telefono") or "").lower()]
        if zona != "TODAS":
            lista = [c for c in lista if c["zona"] == zona]
        prog_cnt = conn.execute(
            "SELECT COUNT(*) FROM hielo_ventas "
            "WHERE COALESCE(anulada,0)=0 AND COALESCE(estado_entrega,'ENTREGADO')='PROGRAMADO'"
        ).fetchone()[0]
        ctx = base_ctx(request, "clientes", "Clientes y Rutas", conn, user)
        ctx.update({"clientes": lista, "q": q, "zona": zona, "programados_hielo_count": int(prog_cnt or 0)})
        return templates.TemplateResponse(request, "clientes.html", ctx)


@router.get("/clientes/{cliente_id}", response_class=HTMLResponse)
def cliente_ficha_page(request: Request, cliente_id: int):
    with db_session() as conn:
        user = require_module(request, conn, "clientes")
        try:
            ficha = ficha_cliente(conn, cliente_id)
        except BusinessError as e:
            return redir("/clientes", err=str(e))
        plantillas = rows(conn.execute("SELECT * FROM whatsapp_templates WHERE activo=1 ORDER BY categoria, id"))
        ctx = base_ctx(request, "clientes", f"Ficha CRM · {ficha['cliente']['nombre']}", conn, user)
        ctx.update({"ficha": ficha, "plantillas": plantillas})
        return templates.TemplateResponse(request, "cliente_ficha.html", ctx)


@router.post("/clientes/guardar")
def post_guardar_cliente(
    request: Request, cliente_id: Optional[str] = Form(None), nombre: str = Form(...),
    doc_tipo: str = Form("1"), doc_num: str = Form(""), telefono: str = Form(""),
    direccion: str = Form(""), zona: str = Form("Ancón Centro"),
    frecuencia_estimada_dias: Optional[str] = Form(None), meta_mensual: Optional[str] = Form(None),
    maps_url: str = Form(""), comentario: str = Form(""),
    sede_nombre: str = Form(""), sede_distrito: str = Form(""),
    sede_direccion: str = Form(""), sede_maps: str = Form(""),
    next_url: str = Form("/clientes"),
):
    try:
        meta_val = to_float(meta_mensual)
        meta_int = int(round(meta_val)) if (meta_val is not None and meta_val > 0) else None
        with db_session() as conn:
            user = require_module(request, conn, "clientes")
            cid = guardar_cliente(conn, {
                "nombre": nombre, "doc_tipo": doc_tipo, "doc_num": doc_num,
                "telefono": telefono, "direccion": direccion, "zona": zona,
                "frecuencia_estimada_dias": to_float(frecuencia_estimada_dias),
                "meta_mensual": meta_int,
                "maps_url": maps_url, "comentario": comentario,
            }, cliente_id=int(cliente_id) if cliente_id else None)
            if (sede_nombre or "").strip():
                existentes = listar_sedes_cliente(conn, cid)
                guardar_sede_cliente(conn, cid, {
                    "nombre_sede": sede_nombre.strip(),
                    "distrito": (sede_distrito or zona or "Ancón").strip(),
                    "direccion": (sede_direccion or "").strip(),
                    "maps_url": (sede_maps or "").strip(),
                    "telefono": telefono,
                    "es_principal": "1" if not existentes else "0",
                })
            accion = "EDITAR" if cliente_id else "CREAR"
            security.log_audit(conn, user, "clientes", accion, "cliente", cid, f"{accion.title()} cliente {nombre} [{zona}]")
        return redir(safe_next_url(next_url, "/clientes"), msg="Cliente guardado correctamente.")
    except (BusinessError, ValueError) as e:
        return redir(safe_next_url(next_url, "/clientes"), err=str(e))


@router.post("/clientes/{cliente_id}/frecuencia")
def post_ajustar_frecuencia(
    request: Request, cliente_id: int,
    frecuencia_estimada_dias: Optional[str] = Form(None),
    meta_mensual: Optional[str] = Form(None),
    zona: str = Form("General"),
):
    meta_val = to_float(meta_mensual)
    meta_int = int(round(meta_val)) if (meta_val is not None and meta_val > 0) else None
    with db_session() as conn:
        user = require_module(request, conn, "clientes")
        conn.execute(
            "UPDATE clientes SET frecuencia_estimada_dias=?, meta_mensual=?, zona=? WHERE id=?",
            (to_float(frecuencia_estimada_dias), meta_int, zona, cliente_id),
        )
        security.log_audit(conn, user, "clientes", "EDITAR", "cliente", cliente_id,
                           f"Ajustó frecuencia manual ({frecuencia_estimada_dias or 'auto'} d) y meta ({meta_int or 'def'})")
    return redir(f"/clientes/{cliente_id}", msg="Parámetros de consumo y zona actualizados.")


@router.post("/clientes/{cliente_id}/eliminar")
def post_eliminar_cliente(request: Request, cliente_id: int):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "clientes")
            res = eliminar_cliente(conn, cliente_id)
            security.log_audit(conn, user, "clientes", "ELIMINAR", "cliente", cliente_id, f"Cliente {res}")
        return redir("/clientes", msg=f"Cliente {res} correctamente.")
    except BusinessError as e:
        return redir("/clientes", err=str(e))


@router.get("/api/clientes/{cliente_id}/sedes")
def api_cliente_sedes(request: Request, cliente_id: int):
    with db_session() as conn:
        user = require_module(request, conn, "clientes")
        if not user:
            raise HTTPException(status_code=403, detail="No autorizado")
        return JSONResponse(listar_sedes_cliente(conn, cliente_id))


@router.post("/clientes/{cliente_id}/sedes")
def post_guardar_sede_cliente(
    request: Request,
    cliente_id: int,
    sede_id: Optional[str] = Form(None),
    nombre_sede: str = Form(...),
    distrito: str = Form("Ancón"),
    direccion: str = Form(""),
    maps_url: str = Form(""),
    telefono: str = Form(""),
    referencia: str = Form(""),
    es_principal: str = Form("0"),
    next_url: str = Form(""),
):
    fallback = f"/clientes/{cliente_id}"
    try:
        with db_session() as conn:
            user = require_module(request, conn, "clientes")
            sid_int = int(sede_id) if (sede_id and str(sede_id).strip().isdigit()) else None
            saved_id = guardar_sede_cliente(conn, cliente_id, {
                "nombre_sede": nombre_sede,
                "distrito": distrito,
                "direccion": direccion,
                "maps_url": maps_url,
                "telefono": telefono,
                "referencia": referencia,
                "es_principal": es_principal,
            }, sede_id=sid_int)
            security.log_audit(
                conn, user, "clientes", "EDITAR" if sid_int else "CREAR", "cliente_sede", saved_id,
                f"Sede '{nombre_sede}' del cliente #{cliente_id} [{distrito}]",
            )
        return redir(safe_next_url(next_url or fallback, fallback), msg="Sede guardada correctamente.")
    except BusinessError as e:
        return redir(safe_next_url(next_url or fallback, fallback), err=str(e))


@router.post("/clientes/{cliente_id}/sedes/{sede_id}/eliminar")
def post_eliminar_sede_cliente(request: Request, cliente_id: int, sede_id: int):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "clientes")
            eliminar_sede_cliente(conn, cliente_id, sede_id)
            security.log_audit(
                conn, user, "clientes", "ELIMINAR", "cliente_sede", sede_id,
                f"Eliminó sede #{sede_id} del cliente #{cliente_id}",
            )
        return redir(f"/clientes/{cliente_id}", msg="Sede eliminada correctamente.")
    except BusinessError as e:
        return redir(f"/clientes/{cliente_id}", err=str(e))


# =============================================================================
# RADAR 2.0 (con selector para Hoja de Ruta)
# =============================================================================
@router.get("/radar-reposicion", response_class=HTMLResponse)
def radar_reposicion_page(
    request: Request,
    zona: str = "TODAS",
    semaforo: str = "TODOS",
    solo_descuento: bool = False,
    linea: str = "TODAS",
    producto: str = "TODOS",
    template_id: Optional[str] = None,
):
    tpl_id = int(template_id) if template_id and str(template_id).strip().isdigit() else None
    with db_session() as conn:
        user = require_module(request, conn, "radar")
        radar = prediction_engine.calcular_radar(
            conn,
            zona=zona,
            semaforo=semaforo,
            solo_descuento=solo_descuento,
            linea=linea,
            producto=producto,
            template_id=tpl_id,
        )
        plantillas = rows(conn.execute("SELECT * FROM whatsapp_templates WHERE activo=1 ORDER BY categoria, id DESC"))
        sin_filtros_radar = (
            zona == "TODAS" and semaforo == "TODOS" and not solo_descuento
            and (linea or "TODAS").upper() == "TODAS" and (producto or "TODOS").upper() == "TODOS"
        )
        ctx = base_ctx(
            request, "radar", "Radar Multi-Producto (Hielo, Agua y Otros)", conn, user,
            radar_data=radar if sin_filtros_radar else None,
        )
        ctx.update({
            "radar": radar,
            "plantillas": plantillas,
            "filtro_zona": zona,
            "filtro_semaforo": semaforo,
            "filtro_descuento": solo_descuento,
            "filtro_linea": (linea or "TODAS").upper(),
            "filtro_producto": (producto or "TODOS").upper(),
            "filtro_template_id": tpl_id,
        })
        return templates.TemplateResponse(request, "radar_reposicion.html", ctx)


@router.get("/api/radar-reposicion")
def api_radar_reposicion(
    request: Request,
    zona: str = "TODAS",
    semaforo: str = "TODOS",
    solo_descuento: bool = False,
    linea: str = "TODAS",
    producto: str = "TODOS",
    template_id: Optional[int] = None,
    fecha_ref: Optional[str] = None,
):
    with db_session() as conn:
        require_module(request, conn, "radar")
        return prediction_engine.calcular_radar(
            conn,
            fecha_ref=fecha_ref,
            zona=zona,
            semaforo=semaforo,
            solo_descuento=solo_descuento,
            linea=linea,
            producto=producto,
            template_id=template_id,
        )


@router.post("/radar-reposicion/plantilla")
def post_radar_guardar_plantilla(
    request: Request,
    template_id: Optional[str] = Form(None),
    nombre: str = Form(...),
    categoria: str = Form("OFRECER"),
    cuerpo: str = Form(...),
):
    cat = (categoria or "OFRECER").strip().upper()
    if cat not in ("OFRECER", "NEGOCIAR", "CONCRETAR"):
        return redir("/radar-reposicion", err="Categoría inválida (OFRECER, NEGOCIAR o CONCRETAR).")
    nom = nombre.strip()
    body = cuerpo.strip()
    if not nom or not body:
        return redir("/radar-reposicion", err="Nombre y mensaje de plantilla son obligatorios.")
    tid_raw = (template_id or "").strip()
    with db_session() as conn:
        user = require_module(request, conn, "radar")
        if tid_raw.isdigit():
            tid = int(tid_raw)
            conn.execute(
                "UPDATE whatsapp_templates SET nombre=?, categoria=?, cuerpo=?, activo=1 WHERE id=?",
                (nom, cat, body, tid),
            )
            security.log_audit(conn, user, "radar", "EDITAR", "whatsapp_template", tid, f"Editó plantilla [{cat}] {nom}")
            return redir("/radar-reposicion", msg="Plantilla WhatsApp actualizada.")
        tid = conn.execute(
            "INSERT INTO whatsapp_templates(nombre, categoria, cuerpo) VALUES (?,?,?)",
            (nom, cat, body),
        ).lastrowid
        security.log_audit(conn, user, "radar", "CREAR", "whatsapp_template", tid, f"Creó plantilla [{cat}] {nom}")
    return redir("/radar-reposicion", msg="Plantilla WhatsApp guardada.")


@router.post("/radar-reposicion/plantilla/{tpl_id}/eliminar")
def post_radar_eliminar_plantilla(request: Request, tpl_id: int):
    with db_session() as conn:
        user = require_module(request, conn, "radar")
        conn.execute("DELETE FROM whatsapp_templates WHERE id=?", (tpl_id,))
        security.log_audit(conn, user, "radar", "ELIMINAR", "whatsapp_template", tpl_id, f"Eliminó plantilla #{tpl_id}")
    return redir("/radar-reposicion", msg="Plantilla WhatsApp eliminada.")


# =============================================================================
# LOGÍSTICA: HOJA DE RUTA / REPARTO
# =============================================================================
@router.get("/logistica", response_class=HTMLResponse)
def logistica_page(request: Request):
    with db_session() as conn:
        user = require_module(request, conn, "logistica")
        ctx = base_ctx(request, "logistica", "Logística y Hojas de Ruta", conn, user)
        prog_cnt = conn.execute(
            "SELECT COUNT(*) FROM hielo_ventas "
            "WHERE COALESCE(anulada,0)=0 AND COALESCE(estado_entrega,'ENTREGADO')='PROGRAMADO'"
        ).fetchone()[0]
        ctx.update({
            "hojas": listar_hojas_ruta(conn),
            "clientes": clientes_listado(conn),
            "programados_hielo_count": int(prog_cnt or 0),
        })
        return templates.TemplateResponse(request, "logistica.html", ctx)


@router.post("/logistica/hoja-ruta/desde-hielo")
def post_crear_hoja_ruta_desde_hielo(
    request: Request,
    fecha: str = Form(""),
    chofer: str = Form("Reparto Hielo"),
    vehiculo: str = Form("Movilidad Reparto"),
    next_url: str = Form(""),
):
    fallback = safe_next_url(next_url, "/logistica")
    f_val = (fecha or date.today().isoformat()).strip()
    try:
        with db_session() as conn:
            user = require_module(request, conn, "logistica")
            if (user.get("rol") or "").upper() == "REPARTIDOR":
                return redir(fallback, err="El rol Repartidor no puede crear nuevas hojas de ruta.")
            res = crear_hoja_ruta_desde_programados_hielo(
                conn, fecha=f_val, chofer=chofer.strip() or "Reparto Hielo",
                vehiculo=vehiculo.strip() or "Movilidad Reparto", incluir_todos=True,
            )
            security.log_audit(
                conn, user, "logistica", "CREAR", "hoja_ruta", res["hoja_id"],
                f"Generó Hoja de Ruta {res['codigo']} desde {res['paradas']} pedido(s) programado(s) de hielo",
            )
        return redir(
            f"/logistica/hoja-ruta/{res['hoja_id']}",
            msg=f"Hoja de Ruta {res['codigo']} generada con {res['paradas']} parada(s) de hielo.",
        )
    except BusinessError as e:
        return redir(fallback, err=str(e))


@router.post("/logistica/hoja-ruta")
async def post_crear_hoja_ruta(request: Request):
    form = await request.form()
    fecha = str(form.get("fecha") or date.today().isoformat())
    chofer = str(form.get("chofer") or "Por asignar")
    vehiculo = str(form.get("vehiculo") or "Furgoneta Reparto")
    observaciones = str(form.get("observaciones") or "")
    selected_ids: List[str] = form.getlist("cliente_ids")
    items_input: List[Dict] = []
    for cid in selected_ids:
        items_input.append({
            "cliente_id": int(cid),
            "bid20r": int(form.get(f"bid20r_{cid}") or 0),
            "bid20c": int(form.get(f"bid20c_{cid}") or 0),
            "agua10": int(form.get(f"agua10_{cid}") or 0),
            "acc": int(form.get(f"acc_{cid}") or 0),
            "ice15": int(form.get(f"ice15_{cid}") or 0),
            "ice30": int(form.get(f"ice30_{cid}") or 0),
        })
    try:
        with db_session() as conn:
            user = require_module(request, conn, "logistica")
            if (user.get("rol") or "").upper() == "REPARTIDOR":
                return redir("/logistica", err="El rol Repartidor no puede crear nuevas hojas de ruta.")
            hid = crear_hoja_ruta(conn, fecha, chofer, vehiculo, items_input, observaciones)
            cod = conn.execute("SELECT codigo FROM hojas_ruta WHERE id=?", (hid,)).fetchone()[0]
            security.log_audit(conn, user, "logistica", "CREAR", "hoja_ruta", hid,
                               f"Generó Hoja de Ruta {cod} con {len(items_input)} paradas")
        return redir(f"/logistica/hoja-ruta/{hid}", msg=f"Hoja de Ruta {cod} generada.")
    except BusinessError as e:
        return redir("/radar-reposicion", err=str(e))


@router.get("/logistica/hoja-ruta/{hoja_id}", response_class=HTMLResponse)
def hoja_ruta_page(request: Request, hoja_id: int):
    with db_session() as conn:
        user = require_module(request, conn, "logistica")
        try:
            det = hoja_ruta_detalle(conn, hoja_id)
        except BusinessError as e:
            return redir("/logistica", err=str(e))
        ctx = base_ctx(request, "logistica", f"Hoja de Reparto {det['hoja']['codigo']}", conn, user)
        ctx.update(det)
        ctx["MEDIOS_PAGO_VENTA"] = MEDIOS_PAGO_VENTA
        return templates.TemplateResponse(request, "hoja_ruta.html", ctx)


@router.post("/logistica/hoja-ruta/{hoja_id}/estado")
def post_estado_hoja_ruta(request: Request, hoja_id: int, estado: str = Form(...)):
    if estado not in ("PLANIFICADA", "EN_RUTA", "COMPLETADA"):
        return redir(f"/logistica/hoja-ruta/{hoja_id}", err="Estado inválido.")
    with db_session() as conn:
        user = require_module(request, conn, "logistica")
        conn.execute("UPDATE hojas_ruta SET estado=? WHERE id=?", (estado, hoja_id))
        security.log_audit(conn, user, "logistica", "EDITAR", "hoja_ruta", hoja_id, f"Estado -> {estado}")
    return redir(f"/logistica/hoja-ruta/{hoja_id}", msg=f"Hoja marcada como {estado}.")


@router.post("/logistica/hoja-ruta/item/{item_id}/toggle")
def post_toggle_entrega_item(request: Request, item_id: int):
    with db_session() as conn:
        user = require_module(request, conn, "logistica")
        row = conn.execute("SELECT hoja_id, entregado FROM hoja_ruta_items WHERE id=?", (item_id,)).fetchone()
        if not row:
            return redir("/logistica", err="Parada no encontrada.")
        nuevo = 0 if row["entregado"] else 1
        conn.execute("UPDATE hoja_ruta_items SET entregado=? WHERE id=?", (nuevo, item_id))
        security.log_audit(conn, user, "logistica", "EDITAR", "hoja_ruta_item", item_id,
                           f"Parada {'entregada' if nuevo else 'pendiente'}")
        return redir(f"/logistica/hoja-ruta/{row['hoja_id']}")


@router.post("/logistica/hoja-ruta/item/{item_id}/entregar")
def post_entregar_parada_hoja_ruta(
    request: Request,
    item_id: int,
    monto_cobrado: Optional[str] = Form(None),
    medio_pago: str = Form("EFECTIVO"),
    observaciones: str = Form(""),
):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "logistica")
            res = entregar_parada_hoja_ruta(
                conn,
                item_id=item_id,
                monto_cobrado=to_float(monto_cobrado) if (monto_cobrado not in (None, "")) else None,
                medio_pago=medio_pago,
                observaciones=observaciones,
                creado_por=user.get("usuario", ""),
            )
            det_msg = f"Entregó parada #{item_id}"
            if res["hielo_entregado"]:
                det_msg += f" · descontó {res['bolsas_descontadas']} bol. hielo · cobró S/ {res['monto_cobrado']:.2f}"
            security.log_audit(conn, user, "logistica", "ENTREGAR", "hoja_ruta_item", item_id, det_msg)
        if res["hielo_entregado"]:
            msg_ok = (
                f"Entrega confirmada: {res['bolsas_descontadas']} bol. descontadas del Kardex"
                + (f" y S/ {res['monto_cobrado']:.2f} cobrados." if res["monto_cobrado"] > 0 else ".")
            )
        else:
            msg_ok = "Parada marcada como entregada."
        if res["hoja_completada"]:
            msg_ok += " ¡Hoja de Ruta COMPLETADA!"
        return redir(f"/logistica/hoja-ruta/{res['hoja_id']}", msg=msg_ok)
    except (BusinessError, ValueError) as e:
        with db_session() as conn:
            r_it = conn.execute("SELECT hoja_id FROM hoja_ruta_items WHERE id=?", (item_id,)).fetchone()
            hid_fb = int(r_it["hoja_id"]) if r_it else 0
        return redir(f"/logistica/hoja-ruta/{hid_fb}" if hid_fb else "/logistica", err=str(e))


# =============================================================================
# WHATSAPP BOOSTER & MEDIA MANAGER (/static/promos)
# =============================================================================
def _public_base_url(request: Request) -> str:
    import os
    configured = (os.environ.get("ERP_PUBLIC_BASE_URL") or "").strip().rstrip("/")
    if configured:
        return configured
    return str(request.base_url).rstrip("/")


@router.get("/crm-whatsapp", response_class=HTMLResponse)
def crm_whatsapp_page(request: Request):
    with db_session() as conn:
        user = require_module(request, conn, "whatsapp")
        ctx = base_ctx(request, "whatsapp", "WhatsApp Booster y Media Promos", conn, user)
        ctx.update({
            "plantillas": rows(conn.execute("SELECT * FROM whatsapp_templates ORDER BY categoria, id DESC")),
            "promos": rows(conn.execute("SELECT * FROM media_promos ORDER BY id DESC")),
            "clientes": clientes_listado(conn),
            "public_base_url": _public_base_url(request),
        })
        return templates.TemplateResponse(request, "crm_whatsapp.html", ctx)


@router.post("/crm-whatsapp/plantilla")
def post_guardar_plantilla(
    request: Request, nombre: str = Form(...), categoria: str = Form(...), cuerpo: str = Form(...),
):
    if categoria not in ("OFRECER", "NEGOCIAR", "CONCRETAR"):
        return redir("/crm-whatsapp", err="Categoría inválida (OFRECER, NEGOCIAR, CONCRETAR).")
    with db_session() as conn:
        user = require_module(request, conn, "whatsapp")
        tid = conn.execute(
            "INSERT INTO whatsapp_templates(nombre, categoria, cuerpo) VALUES (?,?,?)",
            (nombre.strip(), categoria, cuerpo.strip()),
        ).lastrowid
        security.log_audit(conn, user, "whatsapp", "CREAR", "whatsapp_template", tid,
                           f"Plantilla [{categoria}] {nombre}")
    return redir("/crm-whatsapp", msg="Plantilla WhatsApp guardada.")


@router.post("/crm-whatsapp/plantilla/{tpl_id}/eliminar")
def post_eliminar_plantilla(request: Request, tpl_id: int):
    with db_session() as conn:
        user = require_module(request, conn, "whatsapp")
        conn.execute("DELETE FROM whatsapp_templates WHERE id=?", (tpl_id,))
        security.log_audit(conn, user, "whatsapp", "ELIMINAR", "whatsapp_template", tpl_id, f"Eliminó plantilla #{tpl_id}")
    return redir("/crm-whatsapp", msg="Plantilla eliminada.")


@router.post("/crm-whatsapp/promo")
async def post_subir_promo(
    request: Request, titulo: str = Form(...), descripcion: str = Form(""), archivo: UploadFile = File(...),
):
    with db_session() as conn:
        user = require_module(request, conn, "whatsapp")
    ext = Path(archivo.filename or "").suffix.lower()
    if ext not in ALLOWED_PROMO_EXT:
        return redir("/crm-whatsapp", err="Formato no permitido. Use PNG, JPG, WEBP, GIF o PDF.")
    data = await read_upload_limited(archivo, 10 * 1024 * 1024)
    try:
        safe_mime = validate_file_magic(data, ext)
    except ValueError as e:
        return redir("/crm-whatsapp", err=str(e))
    PROMOS_DIR.mkdir(parents=True, exist_ok=True)
    safe_name = sanitize_filename(archivo.filename or "promo" + ext)
    (PROMOS_DIR / safe_name).write_bytes(data)
    with db_session() as conn:
        mid = conn.execute(
            "INSERT INTO media_promos(titulo, descripcion, filename, mime_type, tamano_bytes) VALUES (?,?,?,?,?)",
            (titulo.strip(), descripcion.strip(), safe_name, safe_mime, len(data)),
        ).lastrowid
        security.log_audit(conn, user, "whatsapp", "CREAR", "media_promo", mid, f"Subió flyer {titulo} ({safe_name})")
    return redir("/crm-whatsapp", msg="Flyer promocional guardado en el servidor (/static/promos).")


@router.post("/crm-whatsapp/promo/{promo_id}/eliminar")
def post_eliminar_promo(request: Request, promo_id: int):
    with db_session() as conn:
        user = require_module(request, conn, "whatsapp")
        row = conn.execute("SELECT filename FROM media_promos WHERE id=?", (promo_id,)).fetchone()
        if row:
            f = PROMOS_DIR / row["filename"]
            if f.exists():
                f.unlink()
            conn.execute("DELETE FROM media_promos WHERE id=?", (promo_id,))
            security.log_audit(conn, user, "whatsapp", "ELIMINAR", "media_promo", promo_id, f"Eliminó flyer {row['filename']}")
    return redir("/crm-whatsapp", msg="Flyer eliminado.")


@router.post("/api/whatsapp/preview")
def api_whatsapp_preview(request: Request, payload: WhatsappPreviewIn):
    try:
        with db_session() as conn:
            require_module(request, conn, "whatsapp")
            promo_full = payload.promo_url
            if promo_full and promo_full.startswith("/"):
                promo_full = _public_base_url(request) + promo_full
            return render_whatsapp_template(
                conn, payload.template_id, payload.cliente_id, payload.producto, payload.cantidad,
                promo_full, items=payload.items,
            )
    except BusinessError as e:
        raise HTTPException(400, str(e))
