"""routers/productos.py - Gestor independiente de Productos, Tarifas Escalonadas, Bonificaciones y Catálogos."""
from __future__ import annotations

import csv
import hmac
import io
import json
import logging
import os
import urllib.error
import urllib.request
from collections import defaultdict
from pathlib import Path
from typing import Optional, Tuple

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from pydantic import BaseModel

import security
from database import PRODUCTOS_IMG_DIR, PRODUCTOS_SDS_DIR, db_session, rows
from routers.deps import base_ctx, read_upload_limited, redir, require_module, safe_mime_for_filename, templates, validate_file_magic
from services import (
    ALLOWED_PRODUCT_IMG_EXT,
    BusinessError,
    agregar_catalogo,
    bom_listado,
    cambiar_disponibilidad_web,
    cambiar_modulo_paralelo,
    cambiar_publicar_web,
    eliminar_imagen_producto,
    eliminar_producto,
    eliminar_sds_producto,
    eliminar_tarifa,
    eliminar_zona_entrega,
    estado_sync_web,
    exportar_catalogo_web,
    guardar_imagen_producto,
    guardar_producto,
    guardar_sds_producto,
    guardar_tarifa,
    guardar_zona_entrega,
    marcar_sync_web_pendiente,
    productos_map,
    registrar_mov_stock_producto,
    registrar_resultado_sync_web,
    stock_efectivo_por_producto,
    tarifas,
    zonas_entrega_listado,
)

router = APIRouter()
logger = logging.getLogger(__name__)

_CATALOGOS_PERMITIDOS = {"ZONA", "TURNO", "TIPO_INSUMO", "UNIDAD_INSUMO", "CAT_ACTIVO", "MEDIO_PAGO", "GRUPO_COMPRA"}
_MAX_PRODUCT_IMG_BYTES = 5 * 1024 * 1024
_MAX_SDS_BYTES = 10 * 1024 * 1024


def _disparar_sync_web_github(repo: str, token: str) -> Tuple[bool, str]:
    """Envía repository_dispatch a GitHub Actions para actualizar la web al instante."""
    url = f"https://api.github.com/repos/{repo}/dispatches"
    body = json.dumps({"event_type": "erp-catalogo-update"}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
            "User-Agent": "ACQUA-Nova-ERP",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            if 200 <= resp.status < 300:
                return True, f"HTTP {resp.status}"
            return False, f"GitHub respondió HTTP {resp.status}"
    except urllib.error.HTTPError as e:
        return False, f"GitHub respondió HTTP {e.code}"
    except Exception:
        logger.exception("Error disparando repository_dispatch hacia %s", repo)
        return False, "No se pudo conectar con la API de GitHub."


def _csv_safe(val):
    if isinstance(val, str) and val.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + val
    return val


class CatalogoIn(BaseModel):
    tipo: str
    valor: str


def _ejecutar_sync_web(conn, user, motivo: str, respetar_auto: bool = False) -> Tuple[bool, str]:
    """Ejecuta repository_dispatch hacia GitHub y registra el estado de sincronización en config."""
    token = (os.environ.get("ERP_GITHUB_DISPATCH_TOKEN") or "").strip()
    repo = (os.environ.get("ERP_GITHUB_WEB_REPO") or "PieroRL26/web-planta-de-agua").strip()
    if respetar_auto:
        st = estado_sync_web(conn)
        if not st["auto_sync"]:
            marcar_sync_web_pendiente(conn, motivo)
            return False, "Auto-sync pausado (pendiente de publicar manualmente)."
    if not token:
        marcar_sync_web_pendiente(conn, motivo)
        return False, "Falta ERP_GITHUB_DISPATCH_TOKEN en .env (ciclo automático cada 2h activo)."
    if not security.check_web_publish_rate_limit(str(user.get("id") or user.get("usuario"))):
        marcar_sync_web_pendiente(conn, motivo)
        return False, "Límite temporal alcanzado (máx. 5 publicaciones cada 5 min)."
    ok, detalle = _disparar_sync_web_github(repo, token)
    registrar_resultado_sync_web(conn, ok, detalle, motivo=motivo)
    if ok:
        security.log_audit(conn, user, "productos", "PUBLICAR_WEB", "catalogo", repo,
                           f"Sync web exitoso ({motivo}) -> {detalle}")
    else:
        security.log_audit(conn, user, "productos", "PUBLICAR_WEB_ERROR", "catalogo", repo,
                           f"Falló sync web ({motivo}): {detalle}")
    return ok, detalle


@router.get("/productos", response_class=HTMLResponse)
def productos_page(request: Request):
    with db_session() as conn:
        user = require_module(request, conn, "productos")
        ctx = base_ctx(request, "productos", "Productos, SKU, Stock y Sync Web", conn, user)
        prods = productos_map(conn, solo_activos=True)
        stock_eff = stock_efectivo_por_producto(conn)
        prods_lista = []
        for cod, p in prods.items():
            item = dict(p)
            item["stock_efectivo"] = round(float(stock_eff.get(cod, 0.0)), 2)
            prods_lista.append(item)
        movs_stock = rows(conn.execute(
            "SELECT m.*, p.nombre AS producto_nombre, p.sku AS producto_sku "
            "FROM producto_stock_mov m LEFT JOIN productos p ON p.codigo=m.producto_codigo "
            "ORDER BY m.id DESC LIMIT 40"
        ))
        tars = tarifas(conn)
        tarifas_por_prod = defaultdict(list)
        for t in tars:
            tarifas_por_prod[t["producto"]].append(t)
        bom_por_prod = defaultdict(list)
        for br in bom_listado(conn):
            bom_por_prod[br["producto_codigo"]].append(br)
        ctx.update({
            "productos_lista": prods_lista,
            "movimientos_stock": movs_stock,
            "tarifas_lista": tars,
            "tarifas_por_prod": dict(tarifas_por_prod),
            "bom_por_prod": dict(bom_por_prod),
            "zonas_entrega_lista": zonas_entrega_listado(conn, solo_activos=False),
            "github_sync_configurado": bool((os.environ.get("ERP_GITHUB_DISPATCH_TOKEN") or "").strip()),
            "github_web_repo": (os.environ.get("ERP_GITHUB_WEB_REPO") or "PieroRL26/web-planta-de-agua").strip(),
        })
        return templates.TemplateResponse(request, "productos.html", ctx)


@router.post("/productos/sync-config")
def post_sync_config(request: Request, web_auto_sync: Optional[str] = Form(None)):
    with db_session() as conn:
        user = require_module(request, conn, "productos_admin")
        val = "1" if web_auto_sync else "0"
        conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('web_auto_sync', ?)", (val,))
        security.log_audit(conn, user, "productos", "CONFIG_SYNC", "config", "web_auto_sync",
                           f"Auto-sync web {'ACTIVADO' if val == '1' else 'PAUSADO'}")
    return redir("/productos", msg=f"Auto-sincronización Web {'activada' if val == '1' else 'pausada'}.")


@router.post("/productos/publicar-web")
def post_publicar_tarifario_web(request: Request):
    with db_session() as conn:
        user = require_module(request, conn, "productos_admin")
        ok, detalle = _ejecutar_sync_web(conn, user, "Publicación manual desde Catálogo", respetar_auto=False)
        if not ok:
            return redir("/productos", err=f"No se pudo disparar la actualización web: {detalle}")
    return redir(
        "/productos",
        msg="¡Catálogo, SKU, stock, dirección web, tarifario y envíos enviados a la Web! En ~1 minuto estarán en línea en acqua-nova.pages.dev.",
    )


@router.post("/productos/{codigo}/toggle-publicar-web")
def post_toggle_publicar_web(request: Request, codigo: str):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "productos_admin")
            cod = codigo.strip().upper()
            row = conn.execute("SELECT nombre, publicar_web FROM productos WHERE codigo=?", (cod,)).fetchone()
            if not row:
                return redir("/productos", err=f"Producto {cod} no encontrado.")
            nuevo = not bool(row["publicar_web"])
            cambiar_publicar_web(conn, cod, nuevo)
            estado_txt = "PUBLICADO EN API WEB" if nuevo else "OCULTO DE LA WEB"
            security.log_audit(conn, user, "productos", "PUBLICAR_PROD_WEB", "producto", cod,
                               f"Cambió publicación web de {cod} a {estado_txt}")
            msg = f"{row['nombre']}: {estado_txt}."
            ok, detalle = _ejecutar_sync_web(conn, user, f"Visibilidad web {cod} -> {estado_txt}", respetar_auto=True)
            if ok:
                msg += " Sincronización automática enviada (~1 min)."
            else:
                msg += f" ({detalle})"
        return redir("/productos", msg=msg)
    except BusinessError as e:
        return redir("/productos", err=str(e))


@router.post("/productos/{codigo}/toggle-paralelo")
def post_toggle_paralelo(request: Request, codigo: str):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "productos_admin")
            cod = codigo.strip().upper()
            row = conn.execute("SELECT nombre, en_modulo_paralelo FROM productos WHERE codigo=?", (cod,)).fetchone()
            if not row:
                return redir("/productos", err=f"Producto {cod} no encontrado.")
            nuevo = not bool(row["en_modulo_paralelo"])
            cambiar_modulo_paralelo(conn, cod, nuevo)
            txt = "HABILITADO en Caja Paralela (sin Finanzas)" if nuevo else "RETIRADO de Caja Paralela"
            security.log_audit(conn, user, "productos", "MODULO_PARALELO", "producto", cod, f"{cod}: {txt}")
        return redir("/productos", msg=f"{row['nombre']}: {txt}.")
    except BusinessError as e:
        return redir("/productos", err=str(e))


@router.post("/productos/{codigo}/stock")
def post_stock_producto(
    request: Request,
    codigo: str,
    fecha: str = Form(...),
    tipo: str = Form(...),
    cantidad: float = Form(...),
    referencia: str = Form(""),
    notas: str = Form(""),
):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "productos_admin")
            info = registrar_mov_stock_producto(
                conn, codigo, fecha, tipo, cantidad, referencia=referencia, notas=notas, creado_por=user.get("usuario", "")
            )
            security.log_audit(
                conn, user, "productos", "STOCK_PROD", "producto", info["codigo"],
                f"Movimiento stock {tipo} {cantidad:g} en {info['codigo']} -> saldo {info['stock_actual']:g}",
            )
            msg = f"Stock de {info['codigo']} actualizado: {info['stock_actual']:g}."
            if info["cambio_disponibilidad_web"]:
                estado_txt = "EN STOCK" if info["disponible_web"] else "SIN STOCK"
                msg += f" Disponibilidad web actualizada a {estado_txt}."
                ok, detalle = _ejecutar_sync_web(conn, user, f"Auto-stock {info['codigo']} -> {estado_txt}", respetar_auto=True)
                if ok:
                    msg += " Web sincronizándose (~1 min)."
                else:
                    msg += f" ({detalle})"
        return redir("/productos", msg=msg)
    except (BusinessError, ValueError) as e:
        return redir("/productos", err=str(e))


@router.post("/productos/{codigo}/toggle-stock-web")
def post_toggle_stock_web(request: Request, codigo: str):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "productos_admin")
            cod = codigo.strip().upper()
            row = conn.execute("SELECT nombre, disponible_web FROM productos WHERE codigo=?", (cod,)).fetchone()
            if not row:
                return redir("/productos", err=f"Producto {cod} no encontrado.")
            actual = bool(row["disponible_web"] if row["disponible_web"] is not None else 1)
            nuevo = not actual
            cambiar_disponibilidad_web(conn, cod, nuevo)
            estado_txt = "EN STOCK" if nuevo else "SIN STOCK"
            security.log_audit(conn, user, "productos", "STOCK_WEB", "producto", cod,
                               f"Cambió disponibilidad web de {cod} a {estado_txt}")
            msg = f"Stock web de {row['nombre']} actualizado a: {estado_txt}."
            ok, detalle = _ejecutar_sync_web(conn, user, f"Stock web {cod} -> {estado_txt}", respetar_auto=True)
            if ok:
                msg += " Web actualizándose automáticamente (~1 min)."
            else:
                msg += f" ({detalle})"
        return redir("/productos", msg=msg)
    except BusinessError as e:
        return redir("/productos", err=str(e))


@router.post("/productos/{codigo}/imagen")
async def post_subir_imagen_producto(request: Request, codigo: str, archivo: UploadFile = File(...)):
    with db_session() as conn:
        user = require_module(request, conn, "productos_admin")
    ext = Path(archivo.filename or "").suffix.lower()
    if ext not in ALLOWED_PRODUCT_IMG_EXT:
        return redir("/productos", err="Formato no permitido. Solo imágenes JPG, PNG o WEBP.")
    try:
        data = await read_upload_limited(archivo, _MAX_PRODUCT_IMG_BYTES)
        validate_file_magic(data, ext)
    except HTTPException as e:
        return redir("/productos", err=str(e.detail))
    except ValueError as e:
        return redir("/productos", err=str(e))
    try:
        with db_session() as conn:
            info = guardar_imagen_producto(conn, codigo, data, ext)
            security.log_audit(
                conn, user, "productos", "IMAGEN_WEB", "producto", info["codigo"],
                f"Actualizó foto web de {info['codigo']} ({info['imagen_hash']})",
            )
            msg = f"Foto de {info['codigo']} actualizada correctamente."
            ok, detalle = _ejecutar_sync_web(conn, user, f"Foto web {info['codigo']} actualizada", respetar_auto=True)
            if ok:
                msg += " Web sincronizándose (~1 min)."
            else:
                msg += f" ({detalle})"
        return redir("/productos", msg=msg)
    except BusinessError as e:
        return redir("/productos", err=str(e))


@router.post("/productos/{codigo}/imagen/eliminar")
def post_eliminar_imagen_producto(request: Request, codigo: str):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "productos_admin")
            cod = codigo.strip().upper()
            eliminar_imagen_producto(conn, cod)
            security.log_audit(
                conn, user, "productos", "IMAGEN_WEB_DEL", "producto", cod,
                f"Eliminó foto web personalizada de {cod}",
            )
            msg = f"Foto personalizada de {cod} eliminada."
            ok, detalle = _ejecutar_sync_web(conn, user, f"Foto web {cod} eliminada", respetar_auto=True)
            if ok:
                msg += " Web sincronizándose (~1 min)."
            else:
                msg += f" ({detalle})"
        return redir("/productos", msg=msg)
    except BusinessError as e:
        return redir("/productos", err=str(e))


def _servir_imagen_producto_segura(filename: str, cache_control: str) -> FileResponse:
    safe_name = Path(filename or "").name
    if not safe_name or safe_name != (filename or ""):
        raise HTTPException(404, "Imagen no encontrada.")
    base_dir = PRODUCTOS_IMG_DIR.resolve()
    target = (base_dir / safe_name).resolve()
    if not target.is_relative_to(base_dir) or not target.exists() or not target.is_file():
        raise HTTPException(404, "Imagen no encontrada.")
    return FileResponse(
        path=str(target),
        media_type=safe_mime_for_filename(safe_name),
        headers={
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "Cache-Control": cache_control,
        },
    )


@router.get("/productos/{codigo}/imagen")
def get_imagen_producto(request: Request, codigo: str):
    with db_session() as conn:
        require_module(request, conn, "productos")
        cod = codigo.strip().upper()
        row = conn.execute("SELECT imagen_web FROM productos WHERE codigo=?", (cod,)).fetchone()
        if not row or not (row["imagen_web"] or "").strip():
            raise HTTPException(404, "El producto no tiene imagen personalizada.")
        fname = row["imagen_web"].strip()
    return _servir_imagen_producto_segura(fname, "private, max-age=300")


@router.post("/productos/{codigo}/sds")
async def post_subir_sds_producto(request: Request, codigo: str, archivo: UploadFile = File(...)):
    with db_session() as conn:
        user = require_module(request, conn, "productos_admin")
    ext = Path(archivo.filename or "").suffix.lower()
    if ext != ".pdf":
        return redir("/productos", err="La Hoja de Seguridad / Ficha Técnica debe ser un archivo PDF (.pdf).")
    try:
        data = await read_upload_limited(archivo, _MAX_SDS_BYTES)
        validate_file_magic(data, ".pdf")
    except HTTPException as e:
        return redir("/productos", err=str(e.detail))
    except ValueError as e:
        return redir("/productos", err=str(e))
    try:
        with db_session() as conn:
            info = guardar_sds_producto(conn, codigo, data)
            security.log_audit(
                conn, user, "productos", "SDS_PDF", "producto", info["codigo"],
                f"Subió Hoja de Seguridad / Ficha PDF ({info['sds_filename']})",
            )
        return redir("/productos", msg=f"Hoja de Seguridad / Ficha PDF guardada para {info['codigo']}.")
    except BusinessError as e:
        return redir("/productos", err=str(e))


@router.post("/productos/{codigo}/sds/eliminar")
def post_eliminar_sds_producto(request: Request, codigo: str):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "productos_admin")
            cod = codigo.strip().upper()
            eliminar_sds_producto(conn, cod)
            security.log_audit(conn, user, "productos", "SDS_PDF_DEL", "producto", cod, f"Eliminó PDF SDS de {cod}")
        return redir("/productos", msg=f"Hoja de Seguridad PDF eliminada de {cod}.")
    except BusinessError as e:
        return redir("/productos", err=str(e))


@router.get("/productos/{codigo}/sds")
def get_sds_producto(request: Request, codigo: str):
    with db_session() as conn:
        require_module(request, conn, "productos")
        cod = codigo.strip().upper()
        row = conn.execute("SELECT sds_filename FROM productos WHERE codigo=?", (cod,)).fetchone()
        if not row or not (row["sds_filename"] or "").strip():
            raise HTTPException(404, "El producto no tiene PDF SDS adjunto.")
        fname = row["sds_filename"].strip()
    safe_name = Path(fname).name
    if not safe_name or safe_name != fname or not safe_name.lower().endswith(".pdf"):
        raise HTTPException(404, "Archivo no encontrado.")
    base_dir = PRODUCTOS_SDS_DIR.resolve()
    target = (base_dir / safe_name).resolve()
    if not target.is_relative_to(base_dir) or not target.exists() or not target.is_file():
        raise HTTPException(404, "Archivo no encontrado.")
    return FileResponse(
        path=str(target),
        media_type="application/pdf",
        headers={
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "Cache-Control": "private, max-age=300",
        },
    )


@router.get("/api/public/productos/{codigo}/imagen")
def api_public_imagen_producto(request: Request, codigo: str):
    """Endpoint seguro para que GitHub Actions descargue la foto hacia el CDN de Cloudflare Pages."""
    client_ip = (request.client.host if request.client else "unknown")[:64]
    if not security.check_public_api_rate_limit(client_ip):
        raise HTTPException(429, "Demasiadas solicitudes. Intenta nuevamente en un minuto.")
    expected_token = (os.environ.get("ERP_CATALOGO_TOKEN") or "").strip()
    if expected_token:
        sent_token = (request.headers.get("x-catalog-token") or "").strip()
        if not sent_token or not hmac.compare_digest(sent_token, expected_token):
            raise HTTPException(403, "Token de acceso al catálogo inválido.")
    cod = "".join(c for c in (codigo or "").upper().strip() if c.isalnum() or c in ("_", "-"))[:16]
    with db_session() as conn:
        row = conn.execute(
            "SELECT imagen_web FROM productos WHERE codigo=? AND activo=1 AND COALESCE(publicar_web,0)=1",
            (cod,),
        ).fetchone()
        if not row or not (row["imagen_web"] or "").strip():
            raise HTTPException(404, "Imagen pública no disponible para este producto.")
        fname = row["imagen_web"].strip()
    return _servir_imagen_producto_segura(fname, "no-store")


@router.post("/productos/guardar")
def post_guardar_producto(
    request: Request,
    codigo: str = Form(...),
    sku: str = Form(""),
    nombre: str = Form(...),
    categoria: str = Form("OTROS"),
    unidad: str = Form("und"),
    descripcion_corta: str = Form(""),
    slug_web: str = Form(""),
    descripcion_web: str = Form(""),
    litros: float = Form(0.0),
    stock_actual: Optional[str] = Form(None),
    stock_minimo: float = Form(0.0),
    producible: Optional[str] = Form(None),
    cuenta_bidones: Optional[str] = Form(None),
    requiere_lote: Optional[str] = Form(None),
    disponible_web: Optional[str] = Form(None),
    disponible_web_present: Optional[str] = Form(None),
    publicar_web: Optional[str] = Form(None),
    publicar_web_present: Optional[str] = Form(None),
    en_modulo_paralelo: Optional[str] = Form(None),
    en_modulo_paralelo_present: Optional[str] = Form(None),
    control_stock_web: Optional[str] = Form(None),
    control_stock_web_present: Optional[str] = Form(None),
    origen_producto: str = Form(""),
    registro_sanitario: str = Form(""),
    subcategoria: str = Form(""),
    es_fiscalizado: Optional[str] = Form(None),
    es_fiscalizado_present: Optional[str] = Form(None),
    orden: int = Form(50),
):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "productos_admin")
            payload = {
                "codigo": codigo, "sku": sku, "nombre": nombre, "categoria": categoria,
                "unidad": unidad, "descripcion_corta": descripcion_corta,
                "slug_web": slug_web, "descripcion_web": descripcion_web,
                "litros": litros,
                "stock_minimo": stock_minimo,
                "producible": bool(producible), "cuenta_bidones": bool(cuenta_bidones),
                "requiere_lote": bool(requiere_lote), "orden": orden,
                "origen_producto": origen_producto,
                "registro_sanitario": registro_sanitario,
                "subcategoria": subcategoria,
            }
            if es_fiscalizado_present == "1":
                payload["es_fiscalizado"] = bool(es_fiscalizado)
            if stock_actual not in (None, ""):
                payload["stock_actual"] = float(stock_actual)
            if disponible_web_present == "1":
                payload["disponible_web"] = bool(disponible_web)
            if publicar_web_present == "1":
                payload["publicar_web"] = bool(publicar_web)
            if en_modulo_paralelo_present == "1":
                payload["en_modulo_paralelo"] = bool(en_modulo_paralelo)
            if control_stock_web_present == "1":
                payload["control_stock_web"] = bool(control_stock_web)
            cod = guardar_producto(conn, payload)
            security.log_audit(conn, user, "productos", "GUARDAR", "producto", cod,
                               f"Guardó producto {cod} ({categoria}) - {nombre}")
        return redir("/productos", msg=f"Producto {cod} guardado.")
    except (BusinessError, ValueError) as e:
        return redir("/productos", err=str(e))


@router.post("/productos/{codigo}/eliminar")
def post_eliminar_producto(request: Request, codigo: str):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "productos_admin")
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
            user = require_module(request, conn, "productos_admin")
            tid = guardar_tarifa(conn, {
                "producto": producto, "min_qty": min_qty, "max_qty": max_qty,
                "precio": precio, "bonificacion_unidades": bonificacion_unidades,
                "bonificacion_producto": bonificacion_producto,
            }, tarifa_id=int(tarifa_id) if tarifa_id else None)
            marcar_sync_web_pendiente(conn, f"Tarifa {producto} modificada")
            security.log_audit(conn, user, "productos", "EDITAR" if tarifa_id else "CREAR",
                               "tarifa", tid, f"Tarifa {producto} ({min_qty}-{max_qty or '∞'}) S/ {precio:.2f} + {bonificacion_unidades} bono")
        return redir("/productos", msg="Tarifa y bonificación guardadas.")
    except BusinessError as e:
        return redir("/productos", err=str(e))


@router.post("/productos/tarifa/{tarifa_id}/eliminar")
def post_eliminar_tarifa(request: Request, tarifa_id: int):
    with db_session() as conn:
        user = require_module(request, conn, "productos_admin")
        eliminar_tarifa(conn, tarifa_id)
        marcar_sync_web_pendiente(conn, f"Tarifa #{tarifa_id} eliminada")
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
            user = require_module(request, conn, "productos_admin")
            zid = guardar_zona_entrega(conn, {
                "distrito": distrito,
                "zona": zona,
                "minimo_ruta": minimo_ruta,
                "minimo_inmediato": minimo_inmediato,
                "recargo_movilidad": recargo_movilidad,
                "orden": orden,
                "activo": bool(activo) if zona_id else True,
            }, zona_id=int(zona_id) if zona_id else None)
            marcar_sync_web_pendiente(conn, f"Regla de envío {distrito} actualizada")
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
        user = require_module(request, conn, "productos_admin")
        eliminar_zona_entrega(conn, zona_id)
        marcar_sync_web_pendiente(conn, f"Distrito #{zona_id} eliminado")
        security.log_audit(conn, user, "productos", "ELIMINAR", "zona_entrega", zona_id, f"Eliminó distrito #{zona_id}")
    return redir("/productos", msg="Regla de distrito eliminada.")


@router.post("/api/catalogos")
def api_agregar_catalogo(request: Request, payload: CatalogoIn):
    tipo_norm = (payload.tipo or "").strip().upper()
    if tipo_norm not in _CATALOGOS_PERMITIDOS:
        raise HTTPException(400, "Tipo de catálogo no permitido.")
    try:
        with db_session() as conn:
            user = require_module(request, conn, "productos_admin" if tipo_norm == "ZONA" else "dashboard")
            val = agregar_catalogo(conn, tipo_norm, payload.valor)
            security.log_audit(conn, user, "configuracion", "CREAR", "catalogo", tipo_norm,
                               f"Agregó '{val}' a {tipo_norm}")
            return {"ok": True, "tipo": tipo_norm, "valor": val}
    except BusinessError as e:
        raise HTTPException(400, str(e))


@router.get("/api/public/catalogo.json")
def api_public_catalogo(request: Request):
    """Endpoint JSON público (con rate limit y token opcional X-Catalog-Token) para catálogo web."""
    client_ip = (request.client.host if request.client else "unknown")[:64]
    if not security.check_public_api_rate_limit(client_ip):
        raise HTTPException(429, "Demasiadas solicitudes. Intenta nuevamente en un minuto.")
    expected_token = (os.environ.get("ERP_CATALOGO_TOKEN") or "").strip()
    if expected_token:
        sent_token = (request.headers.get("x-catalog-token") or "").strip()
        if not sent_token or not hmac.compare_digest(sent_token, expected_token):
            raise HTTPException(403, "Token de acceso al catálogo inválido.")
    cors_origin = (os.environ.get("ERP_PUBLIC_CORS_ORIGIN") or "*").strip() or "*"
    with db_session() as conn:
        data = exportar_catalogo_web(conn)
    return JSONResponse(
        content=data,
        headers={"Access-Control-Allow-Origin": cors_origin, "Cache-Control": "no-store"},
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
    w.writerow(["SKU", "Codigo", "Categoria", "Producto", "Litros", "StockERP", "MinQty", "MaxQty", "PrecioUnit_IGV", "PrecioSinIGV", "BonoUnidades", "BonoProducto"])
    for p in data["productos"]:
        for t in p["tarifas"]:
            bono = t.get("bonificacion") or {}
            w.writerow([
                _csv_safe(p.get("sku", "")), _csv_safe(p["codigo"]), _csv_safe(p.get("categoria", "")),
                _csv_safe(p["nombre"]), p["litros"], p.get("stock_erp", 0), t["min_cantidad"],
                t["max_cantidad"] if t["max_cantidad"] is not None else "SIN_LIMITE",
                f"{t['precio_unitario']:.2f}", f"{t['precio_sin_igv']:.2f}",
                bono.get("unidades", 0), _csv_safe(bono.get("producto", "")),
            ])
    return Response(
        content=b"\xef\xbb\xbf" + buf.getvalue().encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="catalogo_productos_tarifas.csv"'},
    )
