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
from typing import Optional, Tuple

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel

import security
from database import db_session
from routers.deps import base_ctx, redir, require_module, templates
from services import (
    BusinessError,
    agregar_catalogo,
    cambiar_disponibilidad_web,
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
logger = logging.getLogger(__name__)

_CATALOGOS_PERMITIDOS = {"ZONA", "TURNO", "TIPO_INSUMO", "UNIDAD_INSUMO", "CAT_ACTIVO", "MEDIO_PAGO", "GRUPO_COMPRA"}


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
            "github_sync_configurado": bool((os.environ.get("ERP_GITHUB_DISPATCH_TOKEN") or "").strip()),
            "github_web_repo": (os.environ.get("ERP_GITHUB_WEB_REPO") or "PieroRL26/web-planta-de-agua").strip(),
        })
        return templates.TemplateResponse(request, "productos.html", ctx)


@router.post("/productos/publicar-web")
def post_publicar_tarifario_web(request: Request):
    with db_session() as conn:
        user = require_module(request, conn, "productos_admin")
        if not security.check_web_publish_rate_limit(str(user.get("id") or user.get("usuario"))):
            return redir("/productos", err="Espera unos minutos antes de volver a publicar (máx. 5 veces cada 5 min).")
        token = (os.environ.get("ERP_GITHUB_DISPATCH_TOKEN") or "").strip()
        repo = (os.environ.get("ERP_GITHUB_WEB_REPO") or "PieroRL26/web-planta-de-agua").strip()
        if not token:
            return redir(
                "/productos",
                err="Falta configurar ERP_GITHUB_DISPATCH_TOKEN en el archivo .env del servidor para publicar al instante (el ciclo automático cada 2h sigue activo).",
            )
        ok, detalle = _disparar_sync_web_github(repo, token)
        if not ok:
            security.log_audit(conn, user, "productos", "PUBLICAR_WEB_ERROR", "catalogo", repo,
                               f"Falló publicación web: {detalle}")
            return redir("/productos", err=f"No se pudo disparar la actualización web ({detalle}).")
        security.log_audit(conn, user, "productos", "PUBLICAR_WEB", "catalogo", repo,
                           f"Disparó actualización inmediata de tarifario y reglas de envío en {repo}")
    return redir(
        "/productos",
        msg="¡Tarifario y reglas de envío enviados a la Web! En ~1 minuto los precios, bonos y mínimos por distrito estarán en línea en acqua-nova.pages.dev.",
    )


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
            token = (os.environ.get("ERP_GITHUB_DISPATCH_TOKEN") or "").strip()
            repo = (os.environ.get("ERP_GITHUB_WEB_REPO") or "PieroRL26/web-planta-de-agua").strip()
            if token and security.check_web_publish_rate_limit(str(user.get("id") or user.get("usuario"))):
                ok, detalle = _disparar_sync_web_github(repo, token)
                if ok:
                    security.log_audit(conn, user, "productos", "PUBLICAR_WEB", "catalogo", repo,
                                       f"Auto-sync web tras cambio de stock {cod} -> {estado_txt}")
                    msg += " Web actualizándose automáticamente (~1 min)."
                else:
                    msg += f" Aviso: no se pudo auto-publicar ({detalle}); usa el botón 'Publicar'."
            elif not token:
                msg += " Configura ERP_GITHUB_DISPATCH_TOKEN para sincronización automática al instante."
        return redir("/productos", msg=msg)
    except BusinessError as e:
        return redir("/productos", err=str(e))


@router.post("/productos/guardar")
def post_guardar_producto(
    request: Request,
    codigo: str = Form(...),
    nombre: str = Form(...),
    litros: float = Form(0.0),
    producible: Optional[str] = Form(None),
    cuenta_bidones: Optional[str] = Form(None),
    requiere_lote: Optional[str] = Form(None),
    disponible_web: Optional[str] = Form(None),
    disponible_web_present: Optional[str] = Form(None),
    orden: int = Form(50),
):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "productos_admin")
            payload = {
                "codigo": codigo, "nombre": nombre, "litros": litros,
                "producible": bool(producible), "cuenta_bidones": bool(cuenta_bidones),
                "requiere_lote": bool(requiere_lote), "orden": orden,
            }
            if disponible_web_present == "1":
                payload["disponible_web"] = bool(disponible_web)
            cod = guardar_producto(conn, payload)
            security.log_audit(conn, user, "productos", "GUARDAR", "producto", cod,
                               f"Guardó producto {cod} - {nombre}")
        return redir("/productos", msg=f"Producto {cod} guardado.")
    except BusinessError as e:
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
    w.writerow(["Codigo", "Producto", "Litros", "MinQty", "MaxQty", "PrecioUnit_IGV", "PrecioSinIGV", "BonoUnidades", "BonoProducto"])
    for p in data["productos"]:
        for t in p["tarifas"]:
            bono = t.get("bonificacion") or {}
            w.writerow([
                _csv_safe(p["codigo"]), _csv_safe(p["nombre"]), p["litros"], t["min_cantidad"],
                t["max_cantidad"] if t["max_cantidad"] is not None else "SIN_LIMITE",
                f"{t['precio_unitario']:.2f}", f"{t['precio_sin_igv']:.2f}",
                bono.get("unidades", 0), _csv_safe(bono.get("producto", "")),
            ])
    return Response(
        content=b"\xef\xbb\xbf" + buf.getvalue().encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="catalogo_productos_tarifas.csv"'},
    )
