"""
services.py - Lógica de negocio del ERP (Módulos 1 a 7).

Reglas clave implementadas:
  * Explosión BOM y costeo promedio ponderado de insumos al producir un lote.
  * Validación de capacidad 300 LPH y balance hídrico (agua cruda = permeado + rechazo).
  * Ciclo de lavado/sanitización obligatorio para Bidón 20L Solo Recarga.
  * Bloqueo sanitario: lote EN_ANALISIS / CUARENTENA no se puede vender.
  * Ventas con tarifario escalonado IGV incluido, cuenta corriente de envases y CxC.
  * Compras con tratamiento IGV / Renta por tipo de documento + bancarización Ley 28194.
  * Liquidación mensual F.621 (IGV con arrastre de saldo a favor + pago a cuenta RMT 1%).
  * Regularización anual RMT (10% hasta 15 UIT / 29.5% exceso).
  * Estado de Resultados vs Flujo de Caja y KPIs del dashboard.
"""
from __future__ import annotations

import hashlib
import io
import math
import re
import sqlite3
import unicodedata
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote_plus, urlparse

import prediction_engine
from database import PRODUCTOS_IMG_DIR, PRODUCTOS_SDS_DIR, cfg_float, get_config, reconciliar_kardex_hielo, rows
from models import (
    BOM, CAPACIDAD_LPH, CATEGORIAS_ACTIVO, CATEGORIAS_GASTO, CATEGORIAS_GASTO_ALIAS, ENCARGADOS_CALIDAD,
    ESTADOS_PORTAL_SUNAT, GRUPOS_EGRESO, GRUPOS_EGRESO_MAP, IGV_RATE, LIMITE_BOLETAS_RUS_PCT,
    LIMITE_BOLETAS_RUS_UIT, LIMITES_MICRO, LIMITES_VMA, MEDIOS_BANCARIZADOS, MEDIOS_PAGO_VENTA,
    ORIGENES_PRODUCTO, PARAMETROS_QC, PRODUCTOS, PRODUCTOS_HIELO, CATEGORIAS_PRODUCTO,
    CATEGORIAS_PRODUCTO_MAP, SKU_DEFAULT_MAP, UBICACIONES_HIELO,
    UNIDADES_PRODUCTO, PUNTOS_MUESTREO, TASA_1RA_CATEGORIA, TASA_RETENCION_4TA,
    TIPOS_DOC_COMPRA, TIPOS_MOV_HIELO, UMBRAL_BANCARIZACION_PEN, UMBRAL_BANCARIZACION_USD, UMBRAL_BOLETA_DNI,
    UMBRAL_RETENCION_4TA, VENTA_DIRECTA_ITEM, ZONAS, LoteIn, VentaIn, VentaItemIn, clasificar_grupo_egreso,
)


class BusinessError(Exception):
    """Error de regla de negocio: se muestra tal cual al usuario."""


def r2(x: float) -> float:
    return round(float(x or 0) + 1e-9, 2)


def parse_date(s: str) -> date:
    try:
        return datetime.strptime(str(s)[:10], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        raise BusinessError(f"Fecha inválida: '{s}'. Use el formato AAAA-MM-DD.")


def periodo_de(fecha: str) -> str:
    return str(fecha)[:4] + str(fecha)[5:7]


def rango_periodo(periodo: str) -> Tuple[str, str]:
    y, m = int(periodo[:4]), int(periodo[4:6])
    d1 = date(y, m, 1)
    d2 = (date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1))
    return d1.isoformat(), d2.isoformat()


def dias_habiles(d1: date, d2: date) -> int:
    """Días de operación lunes-sábado en el rango (inclusive)."""
    n, d = 0, d1
    while d <= d2:
        if d.weekday() < 6:
            n += 1
        d += timedelta(days=1)
    return max(n, 1)


def horas_entre(hi: str, hf: str) -> float:
    try:
        t1 = datetime.strptime(hi[:5], "%H:%M")
        t2 = datetime.strptime(hf[:5], "%H:%M")
    except (TypeError, ValueError):
        raise BusinessError("Hora inválida (use HH:MM).")
    diff = (t2 - t1).total_seconds() / 3600
    if diff <= 0:
        diff += 24  # turno que cruza medianoche
    return round(diff, 2)


# =============================================================================
# PRODUCTOS, TARIFARIO CON BONIFICACIONES Y CATÁLOGOS DINÁMICOS
# =============================================================================
def generar_sku_sugerido(codigo: str, categoria: str = "OTROS") -> str:
    cod = "".join(c for c in (codigo or "").upper().strip() if c.isalnum())[:10] or "PROD"
    if cod in SKU_DEFAULT_MAP:
        return SKU_DEFAULT_MAP[cod]
    pref_map = {
        "AGUA": "AGUA",
        "HIELO": "HIE",
        "FILTROS": "FIL",
        "INSUMOS_TRATAMIENTO": "INS",
        "EQUIPOS": "EQP",
        "ACCESORIOS": "ACC",
        "OTROS": "OTR",
    }
    pref = pref_map.get((categoria or "OTROS").upper(), "OTR")
    return f"AQN-{pref}-{cod[:8]}"


def marcar_sync_web_pendiente(conn, motivo: str = "Cambios en ERP") -> None:
    conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('web_sync_pendiente', '1')")
    conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('web_sync_motivo', ?)", ((motivo or "")[:180],))


def registrar_resultado_sync_web(conn, ok: bool, detalle: str = "", motivo: str = "") -> None:
    ahora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if ok:
        conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('web_sync_pendiente', '0')")
        conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('web_sync_motivo', '')")
        conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('web_sync_ultimo_ok', ?)", (ahora,))
        conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('web_sync_ultimo_estado', 'OK')")
    else:
        conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('web_sync_ultimo_estado', 'ERROR')")
        if motivo:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('web_sync_motivo', ?)", (motivo[:180],))
    conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('web_sync_ultimo_detalle', ?)", ((detalle or "")[:240],))


def estado_sync_web(conn) -> Dict[str, Any]:
    cfg = get_config(conn)
    total_activos = conn.execute("SELECT COUNT(*) FROM productos WHERE activo=1").fetchone()[0]
    publicados = conn.execute("SELECT COUNT(*) FROM productos WHERE activo=1 AND COALESCE(publicar_web,0)=1").fetchone()[0]
    paralelos = conn.execute("SELECT COUNT(*) FROM productos WHERE activo=1 AND COALESCE(en_modulo_paralelo,0)=1").fetchone()[0]
    con_auto_stock = conn.execute(
        "SELECT COUNT(*) FROM productos WHERE activo=1 AND COALESCE(publicar_web,0)=1 AND COALESCE(control_stock_web,0)=1"
    ).fetchone()[0]
    return {
        "auto_sync": cfg.get("web_auto_sync", "1") == "1",
        "pendiente": cfg.get("web_sync_pendiente", "0") == "1",
        "motivo": cfg.get("web_sync_motivo", ""),
        "ultimo_ok": cfg.get("web_sync_ultimo_ok", ""),
        "ultimo_estado": cfg.get("web_sync_ultimo_estado", ""),
        "ultimo_detalle": cfg.get("web_sync_ultimo_detalle", ""),
        "direccion_web": (cfg.get("direccion_web") or "").strip(),
        "total_productos": int(total_activos or 0),
        "publicados_web": int(publicados or 0),
        "en_paralelo": int(paralelos or 0),
        "con_auto_stock": int(con_auto_stock or 0),
    }


ALLOWED_PRODUCT_IMG_EXT = {".jpg", ".jpeg", ".png", ".webp"}
BASE_SLUGS_WEB: Dict[str, str] = {
    "AGUA10": "agua-10l",
    "BID20C": "bidon-20l-completo",
    "BID20R": "bidon-20l-recarga",
    "ICE15KG": "hielo-1-5kg",
    "ICE3KG": "hielo-3kg",
}


def generar_slug_web(codigo: str, nombre: str = "", slug_custom: str = "") -> str:
    cod = (codigo or "").strip().upper()
    custom = (slug_custom or "").strip().lower()
    if not custom and cod in BASE_SLUGS_WEB:
        return BASE_SLUGS_WEB[cod]
    raw = custom or (nombre or "").strip().lower() or cod.lower()
    norm = unicodedata.normalize("NFKD", raw).encode("ascii", "ignore").decode("ascii").lower()
    norm = re.sub(r"[^a-z0-9]+", "-", norm).strip("-")
    norm = re.sub(r"-{2,}", "-", norm)[:60].strip("-")
    if len(norm) < 2:
        cod_norm = re.sub(r"[^a-z0-9]+", "-", cod.lower()).strip("-")[:50]
        norm = cod_norm if len(cod_norm) >= 2 else f"prod-{cod_norm or 'item'}"
    return norm


def _resolver_ruta_imagen_producto(nombre_archivo: str) -> Optional[Path]:
    safe = Path(nombre_archivo or "").name
    if not safe or safe != (nombre_archivo or ""):
        return None
    base = PRODUCTOS_IMG_DIR.resolve()
    target = (base / safe).resolve()
    if not target.is_relative_to(base):
        return None
    return target


def _borrar_archivo_imagen_producto(nombre_archivo: str) -> None:
    if not nombre_archivo:
        return
    target = _resolver_ruta_imagen_producto(nombre_archivo)
    if target and target.exists() and target.is_file():
        try:
            target.unlink()
        except OSError:
            pass


def _optimizar_imagen_producto(data: bytes, ext: str) -> Tuple[bytes, str]:
    """Re-codifica a WebP y elimina metadatos EXIF/GPS si Pillow está instalado."""
    ext_low = (ext or "").lower()
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return data, ext_low
    with Image.open(io.BytesIO(data)) as img:
        img = ImageOps.exif_transpose(img)
        if img.mode in ("RGBA", "LA", "P"):
            img = img.convert("RGBA")
        else:
            img = img.convert("RGB")
        img.thumbnail((1400, 1400), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        img.save(out, format="WEBP", quality=84, method=4)
        return out.getvalue(), ".webp"


def guardar_imagen_producto(conn, codigo: str, data: bytes, ext: str) -> Dict[str, str]:
    """Valida, optimiza (si Pillow disponible), guarda con hash y registra en DB la foto web."""
    cod = "".join(c for c in (codigo or "").upper().strip() if c.isalnum() or c in ("_", "-"))[:16]
    row = conn.execute(
        "SELECT codigo, imagen_web, publicar_web FROM productos WHERE codigo=?", (cod,)
    ).fetchone()
    if not row:
        raise BusinessError(f"Producto no encontrado: {cod}")
    ext_low = (ext or "").lower()
    if ext_low not in ALLOWED_PRODUCT_IMG_EXT:
        raise BusinessError("Formato no permitido. Usa JPG, PNG o WEBP.")
    if not data:
        raise BusinessError("El archivo de imagen está vacío.")
    data_final, ext_final = _optimizar_imagen_producto(data, ext_low)
    digest = hashlib.sha256(data_final).hexdigest()[:12]
    PRODUCTOS_IMG_DIR.mkdir(parents=True, exist_ok=True)
    filename = f"{cod}_{digest}{ext_final}"
    target = _resolver_ruta_imagen_producto(filename)
    if not target:
        raise BusinessError("Ruta de almacenamiento inválida.")
    anterior = (row["imagen_web"] or "").strip()
    target.write_bytes(data_final)
    if anterior and anterior != filename:
        _borrar_archivo_imagen_producto(anterior)
    conn.execute(
        "UPDATE productos SET imagen_web=?, imagen_hash=? WHERE codigo=?",
        (filename, digest, cod),
    )
    if int(row["publicar_web"] or 0) == 1:
        marcar_sync_web_pendiente(conn, f"Foto web de {cod} actualizada")
    return {"codigo": cod, "imagen_web": filename, "imagen_hash": digest}


def eliminar_imagen_producto(conn, codigo: str) -> None:
    cod = (codigo or "").strip().upper()
    row = conn.execute(
        "SELECT codigo, imagen_web, publicar_web FROM productos WHERE codigo=?", (cod,)
    ).fetchone()
    if not row:
        raise BusinessError(f"Producto no encontrado: {cod}")
    anterior = (row["imagen_web"] or "").strip()
    if anterior:
        _borrar_archivo_imagen_producto(anterior)
    conn.execute("UPDATE productos SET imagen_web='', imagen_hash='' WHERE codigo=?", (cod,))
    if anterior and int(row["publicar_web"] or 0) == 1:
        marcar_sync_web_pendiente(conn, f"Foto web de {cod} eliminada")


def _resolver_ruta_sds_producto(nombre_archivo: str) -> Optional[Path]:
    safe = Path(nombre_archivo or "").name
    if not safe or safe != (nombre_archivo or "") or not safe.lower().endswith(".pdf"):
        return None
    base = PRODUCTOS_SDS_DIR.resolve()
    target = (base / safe).resolve()
    if not target.is_relative_to(base):
        return None
    return target


def _borrar_archivo_sds_producto(nombre_archivo: str) -> None:
    if not nombre_archivo:
        return
    target = _resolver_ruta_sds_producto(nombre_archivo)
    if target and target.exists() and target.is_file():
        try:
            target.unlink()
        except OSError:
            pass


def guardar_sds_producto(conn, codigo: str, data: bytes) -> Dict[str, str]:
    cod = "".join(c for c in (codigo or "").upper().strip() if c.isalnum() or c in ("_", "-"))[:16]
    row = conn.execute("SELECT codigo, sds_filename FROM productos WHERE codigo=?", (cod,)).fetchone()
    if not row:
        raise BusinessError(f"Producto no encontrado: {cod}")
    if not data or not data.startswith(b"%PDF-"):
        raise BusinessError("El archivo no es un PDF válido.")
    digest = hashlib.sha256(data).hexdigest()[:10]
    PRODUCTOS_SDS_DIR.mkdir(parents=True, exist_ok=True)
    filename = f"{cod}_sds_{digest}.pdf"
    target = _resolver_ruta_sds_producto(filename)
    if not target:
        raise BusinessError("Ruta de almacenamiento SDS inválida.")
    anterior = (row["sds_filename"] or "").strip()
    target.write_bytes(data)
    if anterior and anterior != filename:
        _borrar_archivo_sds_producto(anterior)
    conn.execute("UPDATE productos SET sds_filename=? WHERE codigo=?", (filename, cod))
    return {"codigo": cod, "sds_filename": filename}


def eliminar_sds_producto(conn, codigo: str) -> None:
    cod = (codigo or "").strip().upper()
    row = conn.execute("SELECT codigo, sds_filename FROM productos WHERE codigo=?", (cod,)).fetchone()
    if not row:
        raise BusinessError(f"Producto no encontrado: {cod}")
    anterior = (row["sds_filename"] or "").strip()
    if anterior:
        _borrar_archivo_sds_producto(anterior)
    conn.execute("UPDATE productos SET sds_filename='' WHERE codigo=?", (cod,))


def productos_map(conn, solo_activos: bool = False) -> Dict[str, Dict]:
    res: Dict[str, Dict] = {}
    q = "SELECT * FROM productos" + (" WHERE activo=1" if solo_activos else "") + " ORDER BY orden, codigo"
    for r in conn.execute(q):
        keys = set(r.keys())
        cat = ((r["categoria"] if "categoria" in keys else "") or "AGUA").strip().upper()
        if cat not in CATEGORIAS_PRODUCTO_MAP:
            cat = "OTROS"
        cod = r["codigo"]
        sku = ((r["sku"] if "sku" in keys else "") or "").strip().upper() or generar_sku_sugerido(cod, cat)
        slug_raw = (r["slug_web"] if "slug_web" in keys else "") or ""
        slug_web = generar_slug_web(cod, r["nombre"], slug_raw)
        res[cod] = {
            "codigo": cod,
            "sku": sku,
            "nombre": r["nombre"],
            "categoria": cat,
            "categoria_nombre": CATEGORIAS_PRODUCTO_MAP[cat]["nombre"],
            "categoria_icono": CATEGORIAS_PRODUCTO_MAP[cat]["icono"],
            "unidad": ((r["unidad"] if "unidad" in keys else "") or "und").strip() or "und",
            "descripcion_corta": ((r["descripcion_corta"] if "descripcion_corta" in keys else "") or "").strip(),
            "descripcion_web": ((r["descripcion_web"] if "descripcion_web" in keys else "") or "").strip(),
            "slug_web": slug_web,
            "imagen_web": ((r["imagen_web"] if "imagen_web" in keys else "") or "").strip(),
            "imagen_hash": ((r["imagen_hash"] if "imagen_hash" in keys else "") or "").strip(),
            "sds_filename": ((r["sds_filename"] if "sds_filename" in keys else "") or "").strip(),
            "litros": float(r["litros"] or 0),
            "producible": bool(r["producible"]),
            "cuenta_bidones": bool(r["cuenta_bidones"]),
            "requiere_lote": bool(r["requiere_lote"]),
            "activo": bool(r["activo"]),
            "disponible_web": bool(
                r["disponible_web"]
                if "disponible_web" in keys and r["disponible_web"] is not None
                else 1
            ),
            "publicar_web": bool(r["publicar_web"]) if "publicar_web" in keys and r["publicar_web"] is not None else False,
            "en_modulo_paralelo": bool(r["en_modulo_paralelo"]) if "en_modulo_paralelo" in keys and r["en_modulo_paralelo"] is not None else False,
            "stock_actual": float(r["stock_actual"] or 0) if "stock_actual" in keys and r["stock_actual"] is not None else 0.0,
            "stock_minimo": float(r["stock_minimo"] or 0) if "stock_minimo" in keys and r["stock_minimo"] is not None else 0.0,
            "control_stock_web": bool(r["control_stock_web"]) if "control_stock_web" in keys and r["control_stock_web"] is not None else False,
            "origen_producto": ((r["origen_producto"] if "origen_producto" in keys else "") or "PRODUCIDO").strip().upper() or "PRODUCIDO",
            "registro_sanitario": ((r["registro_sanitario"] if "registro_sanitario" in keys else "") or "").strip(),
            "subcategoria": ((r["subcategoria"] if "subcategoria" in keys else "") or "").strip().upper(),
            "es_fiscalizado": bool(r["es_fiscalizado"]) if "es_fiscalizado" in keys and r["es_fiscalizado"] is not None else False,
            "orden": int(r["orden"] or 99),
        }
    return res or dict(PRODUCTOS)


def productos_paralelos_map(conn) -> Dict[str, Dict]:
    """Productos activos disponibles en Ventas directas según líneas activadas (sin duplicar Finanzas)."""
    prods = productos_map(conn, solo_activos=True)
    cfg = get_config(conn)
    agua_on = (cfg.get("linea_agua_reventa_activa") or "1") == "1"
    quim_on = (cfg.get("linea_quimicos_activa") or "0") == "1"
    serv_on = (cfg.get("linea_servicios_activa") or "0") == "1"
    out: Dict[str, Dict] = {}
    for c, p in prods.items():
        cat = str(p.get("categoria") or "").upper()
        if (
            p.get("en_modulo_paralelo")
            or c in PRODUCTOS_HIELO
            or (agua_on and cat == "AGUA")
            or (quim_on and cat in ("INSUMOS_TRATAMIENTO", "FILTROS", "EQUIPOS"))
            or (serv_on and cat == "SERVICIOS")
        ):
            out[c] = p
    return out


def guardar_producto(conn, d: Dict[str, Any]) -> str:
    cod = "".join(c for c in (d.get("codigo") or "").upper().strip() if c.isalnum() or c in ("_", "-"))[:16]
    nombre = (d.get("nombre") or "").strip()
    if not cod or not nombre:
        raise BusinessError("El código y nombre del producto son obligatorios.")
    cat = (d.get("categoria") or "OTROS").strip().upper()
    if cat not in CATEGORIAS_PRODUCTO_MAP:
        cat = "OTROS"
    sku_raw = (d.get("sku") or "").upper().strip()
    sku = "".join(c for c in sku_raw if c.isalnum() or c in ("-", "_"))[:24] or generar_sku_sugerido(cod, cat)
    dup_sku = conn.execute("SELECT codigo FROM productos WHERE UPPER(sku)=UPPER(?) AND codigo!=?", (sku, cod)).fetchone()
    if dup_sku:
        raise BusinessError(f"El SKU '{sku}' ya está asignado al producto '{dup_sku['codigo']}'.")
    unidad = (d.get("unidad") or "und").strip()[:20] or "und"
    desc_corta = (d.get("descripcion_corta") or "").strip()[:160]
    desc_web = (d.get("descripcion_web") or "").strip()[:1200]
    litros = float(d.get("litros") or 0)
    producible = int(bool(d.get("producible")))
    cuenta_bidones = int(bool(d.get("cuenta_bidones")))
    requiere_lote = int(bool(d.get("requiere_lote")))
    orden = int(d.get("orden") or 50)
    stock_min = max(0.0, float(d.get("stock_minimo") or 0))
    slug_base = generar_slug_web(cod, nombre, d.get("slug_web") or "")
    slug_val = slug_base
    usados_slug = {
        (r["slug_web"] or "").strip().lower()
        for r in conn.execute("SELECT slug_web FROM productos WHERE codigo!=? AND slug_web IS NOT NULL AND TRIM(slug_web)!=''", (cod,))
    }
    s_idx = 2
    while slug_val in usados_slug:
        suf = f"-{s_idx}"
        slug_val = f"{slug_base[:60 - len(suf)]}{suf}"
        s_idx += 1
    existe = conn.execute(
        "SELECT codigo, disponible_web, publicar_web, en_modulo_paralelo, stock_actual, control_stock_web, "
        "slug_web, descripcion_web, origen_producto, registro_sanitario, subcategoria, es_fiscalizado "
        "FROM productos WHERE codigo=?",
        (cod,),
    ).fetchone()
    disp_web = d.get("disponible_web")
    pub_web = d.get("publicar_web")
    en_par = d.get("en_modulo_paralelo")
    ctrl_sw = d.get("control_stock_web")
    stock_in = d.get("stock_actual")
    origen_set = {c for c, _ in ORIGENES_PRODUCTO}
    origen_in = (d.get("origen_producto") or "").strip().upper()
    reg_san_in = d.get("registro_sanitario")
    subcat_in = d.get("subcategoria")
    fisc_in = d.get("es_fiscalizado")

    if existe:
        disp_val = int(bool(disp_web)) if disp_web is not None else int(existe["disponible_web"] if existe["disponible_web"] is not None else 1)
        pub_val = int(bool(pub_web)) if pub_web is not None else int(existe["publicar_web"] or 0)
        par_val = int(bool(en_par)) if en_par is not None else int(existe["en_modulo_paralelo"] or 0)
        ctrl_val = int(bool(ctrl_sw)) if ctrl_sw is not None else int(existe["control_stock_web"] or 0)
        stock_val = max(0.0, float(stock_in)) if stock_in not in (None, "") else float(existe["stock_actual"] or 0)
        origen_val = origen_in if origen_in in origen_set else ((existe["origen_producto"] or "PRODUCIDO").strip().upper() or "PRODUCIDO")
        if origen_in in ("MAQUILA", "REVENTA", "SERVICIO") and not d.get("requiere_lote"):
            requiere_lote = 0
        reg_san_val = (reg_san_in or "").strip()[:100] if reg_san_in is not None else (existe["registro_sanitario"] or "")
        subcat_val = (subcat_in or "").strip().upper()[:40] if subcat_in is not None else (existe["subcategoria"] or "")
        fisc_val = int(bool(fisc_in)) if fisc_in is not None else int(existe["es_fiscalizado"] or 0)
        if ctrl_val == 1 and not par_val and not requiere_lote:
            disp_val = 1 if stock_val > 0 else 0
        if "descripcion_web" not in d:
            desc_web = (existe["descripcion_web"] or "")
        if not (d.get("slug_web") or "").strip() and (existe["slug_web"] or "").strip():
            slug_val = (existe["slug_web"] or "").strip().lower()
        conn.execute(
            "UPDATE productos SET sku=?, nombre=?, categoria=?, unidad=?, descripcion_corta=?, descripcion_web=?, slug_web=?, litros=?, "
            "producible=?, cuenta_bidones=?, requiere_lote=?, activo=1, disponible_web=?, publicar_web=?, "
            "en_modulo_paralelo=?, stock_actual=?, stock_minimo=?, control_stock_web=?, "
            "origen_producto=?, registro_sanitario=?, subcategoria=?, es_fiscalizado=?, orden=? WHERE codigo=?",
            (sku, nombre, cat, unidad, desc_corta, desc_web, slug_val, litros, producible, cuenta_bidones, requiere_lote,
             disp_val, pub_val, par_val, stock_val, stock_min, ctrl_val,
             origen_val, reg_san_val, subcat_val, fisc_val, orden, cod),
        )
        if pub_val == 1 or int(existe["publicar_web"] or 0) != pub_val:
            marcar_sync_web_pendiente(conn, f"Producto {cod} ({sku}) actualizado")
    else:
        # Los productos nuevos nacen con publicar_web=0 salvo indicación explícita
        pub_val = int(bool(pub_web)) if pub_web is not None else 0
        par_val = int(bool(en_par)) if en_par is not None else 0
        ctrl_val = int(bool(ctrl_sw)) if ctrl_sw is not None else 0
        stock_val = max(0.0, float(stock_in)) if stock_in not in (None, "") else 0.0
        disp_val = 1 if disp_web is None else int(bool(disp_web))
        origen_val = origen_in if origen_in in origen_set else "PRODUCIDO"
        if origen_val in ("MAQUILA", "REVENTA", "SERVICIO") and not d.get("requiere_lote"):
            requiere_lote = 0
        reg_san_val = (reg_san_in or "").strip()[:100]
        subcat_val = (subcat_in or "").strip().upper()[:40]
        fisc_val = int(bool(fisc_in)) if fisc_in is not None else 0
        if ctrl_val == 1 and not par_val and not requiere_lote:
            disp_val = 1 if stock_val > 0 else 0
        conn.execute(
            "INSERT INTO productos(codigo, sku, nombre, categoria, unidad, descripcion_corta, descripcion_web, slug_web, litros, producible, "
            "cuenta_bidones, requiere_lote, activo, disponible_web, publicar_web, en_modulo_paralelo, "
            "stock_actual, stock_minimo, control_stock_web, origen_producto, registro_sanitario, subcategoria, es_fiscalizado, orden) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1,?,?,?,?,?,?,?,?,?,?,?)",
            (cod, sku, nombre, cat, unidad, desc_corta, desc_web, slug_val, litros, producible, cuenta_bidones, requiere_lote,
             disp_val, pub_val, par_val, stock_val, stock_min, ctrl_val,
             origen_val, reg_san_val, subcat_val, fisc_val, orden),
        )
        if pub_val == 1:
            marcar_sync_web_pendiente(conn, f"Nuevo producto {cod} ({sku}) publicado para web")
    return cod


def cambiar_disponibilidad_web(conn, codigo: str, disponible: bool) -> bool:
    cod = (codigo or "").strip().upper()
    existe = conn.execute("SELECT codigo FROM productos WHERE codigo=?", (cod,)).fetchone()
    if not existe:
        raise BusinessError(f"Producto no encontrado: {cod}")
    val = 1 if disponible else 0
    conn.execute("UPDATE productos SET disponible_web=? WHERE codigo=?", (val, cod))
    marcar_sync_web_pendiente(conn, f"Stock web {cod} -> {'EN STOCK' if val else 'SIN STOCK'}")
    return bool(val)


def cambiar_publicar_web(conn, codigo: str, publicar: bool) -> bool:
    cod = (codigo or "").strip().upper()
    existe = conn.execute("SELECT codigo, nombre FROM productos WHERE codigo=?", (cod,)).fetchone()
    if not existe:
        raise BusinessError(f"Producto no encontrado: {cod}")
    val = 1 if publicar else 0
    conn.execute("UPDATE productos SET publicar_web=? WHERE codigo=?", (val, cod))
    marcar_sync_web_pendiente(conn, f"Publicación web {cod} -> {'VISIBLE' if val else 'OCULTO'}")
    return bool(val)


def cambiar_modulo_paralelo(conn, codigo: str, activo: bool) -> bool:
    cod = (codigo or "").strip().upper()
    existe = conn.execute("SELECT codigo FROM productos WHERE codigo=?", (cod,)).fetchone()
    if not existe:
        raise BusinessError(f"Producto no encontrado: {cod}")
    if cod in PRODUCTOS_HIELO and not activo:
        raise BusinessError("Los productos base de hielo (ICE15KG / ICE3KG) permanecen en Gestión Paralela.")
    val = 1 if activo else 0
    conn.execute("UPDATE productos SET en_modulo_paralelo=? WHERE codigo=?", (val, cod))
    return bool(val)


def registrar_mov_stock_producto(
    conn,
    codigo: str,
    fecha: str,
    tipo: str,
    cantidad: float,
    referencia: str = "",
    notas: str = "",
    creado_por: str = "",
) -> Dict[str, Any]:
    parse_date(fecha)
    cod = (codigo or "").strip().upper()
    row = conn.execute("SELECT * FROM productos WHERE codigo=?", (cod,)).fetchone()
    if not row:
        raise BusinessError(f"Producto no encontrado: {cod}")
    tp = (tipo or "").strip().upper()
    if tp not in ("INGRESO", "SALIDA", "MERMA", "AJUSTE_FIJO"):
        raise BusinessError("Tipo de movimiento inválido (use INGRESO, SALIDA, MERMA o AJUSTE_FIJO).")
    qty = float(cantidad)
    if qty < 0 or (tp != "AJUSTE_FIJO" and qty == 0):
        raise BusinessError("La cantidad debe ser positiva.")
    actual = float(row["stock_actual"] or 0)
    if tp == "INGRESO":
        nuevo = round(actual + qty, 2)
    elif tp in ("SALIDA", "MERMA"):
        if qty > actual + 1e-6:
            raise BusinessError(f"Stock insuficiente de {row['nombre']} (disponible: {actual:g}).")
        nuevo = round(max(0.0, actual - qty), 2)
    else:
        nuevo = round(qty, 2)
    conn.execute("UPDATE productos SET stock_actual=? WHERE codigo=?", (nuevo, cod))
    conn.execute(
        "INSERT INTO producto_stock_mov(fecha, producto_codigo, tipo, cantidad, saldo_resultante, referencia, notas, creado_por) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (fecha[:10], cod, tp, round(qty, 2), nuevo, (referencia or "")[:80], (notas or "")[:240], (creado_por or "")[:64]),
    )
    cambio_disp = False
    disp_nueva = bool(row["disponible_web"] if row["disponible_web"] is not None else 1)
    if int(row["control_stock_web"] or 0) == 1 and int(row["en_modulo_paralelo"] or 0) == 0:
        esperada = nuevo > 0
        if esperada != disp_nueva:
            conn.execute("UPDATE productos SET disponible_web=? WHERE codigo=?", (1 if esperada else 0, cod))
            disp_nueva = esperada
            cambio_disp = True
            if int(row["publicar_web"] or 0) == 1:
                marcar_sync_web_pendiente(conn, f"Auto-stock {cod}: {'EN STOCK' if esperada else 'AGOTADO'} ({nuevo:g})")
    return {"codigo": cod, "stock_actual": nuevo, "disponible_web": disp_nueva, "cambio_disponibilidad_web": cambio_disp}


def stock_efectivo_por_producto(conn) -> Dict[str, float]:
    """Devuelve el stock real efectivo para cada producto según su tipo de gestión."""
    prods = productos_map(conn, solo_activos=True)
    par_stock = stock_hielo_actual(conn)
    lotes_stock: Dict[str, float] = {}
    for r in conn.execute(
        "SELECT ll.producto, COALESCE(SUM(ll.cantidad - ll.vendido), 0) AS disp "
        "FROM lote_lineas ll JOIN lotes l ON l.id=ll.lote_id "
        "WHERE l.estado='LIBERADO' GROUP BY ll.producto"
    ):
        lotes_stock[r["producto"]] = float(r["disp"] or 0)
    out: Dict[str, float] = {}
    for cod, p in prods.items():
        if p.get("en_modulo_paralelo"):
            out[cod] = float(par_stock.get(cod, {}).get("stock_actual", 0))
        elif p.get("requiere_lote"):
            out[cod] = float(lotes_stock.get(cod, 0.0))
        else:
            out[cod] = float(p.get("stock_actual", 0.0))
    return out


def eliminar_producto(conn, codigo: str) -> str:
    if codigo in ("AGUA10", "BID20C", "BID20R"):
        raise BusinessError("No se pueden eliminar los 3 productos base de planta (puedes editar sus tarifas o bonos).")
    usado = (
        conn.execute("SELECT COUNT(*) FROM venta_items WHERE producto=?", (codigo,)).fetchone()[0] > 0
        or conn.execute("SELECT COUNT(*) FROM lote_lineas WHERE producto=?", (codigo,)).fetchone()[0] > 0
    )
    if usado:
        conn.execute("UPDATE productos SET activo=0, publicar_web=0 WHERE codigo=?", (codigo,))
        marcar_sync_web_pendiente(conn, f"Producto {codigo} desactivado")
        return "desactivado"
    row_img = conn.execute("SELECT imagen_web, sds_filename FROM productos WHERE codigo=?", (codigo,)).fetchone()
    if row_img:
        if row_img["imagen_web"]:
            _borrar_archivo_imagen_producto(row_img["imagen_web"])
        if "sds_filename" in row_img.keys() and row_img["sds_filename"]:
            _borrar_archivo_sds_producto(row_img["sds_filename"])
    conn.execute("DELETE FROM tarifas WHERE producto=?", (codigo,))
    conn.execute("DELETE FROM productos WHERE codigo=?", (codigo,))
    marcar_sync_web_pendiente(conn, f"Producto {codigo} eliminado")
    return "eliminado"


def tarifas(conn) -> List[Dict]:
    return rows(conn.execute("SELECT * FROM tarifas ORDER BY producto, min_qty"))


def guardar_tarifa(conn, d: Dict[str, Any], tarifa_id: Optional[int] = None) -> int:
    prod = (d.get("producto") or "").strip()
    if prod not in productos_map(conn):
        raise BusinessError("Seleccione un producto válido.")
    min_q = int(d.get("min_qty") or 1)
    max_q = int(d["max_qty"]) if d.get("max_qty") not in (None, "", 0, "0") else None
    precio = float(d.get("precio") or 0)
    bono_u = max(0, int(d.get("bonificacion_unidades") or 0))
    bono_p = (d.get("bonificacion_producto") or "").strip() if bono_u > 0 else ""
    if min_q <= 0 or precio <= 0:
        raise BusinessError("El rango mínimo y el precio deben ser mayores a cero.")
    if max_q is not None and max_q < min_q:
        raise BusinessError("El rango máximo no puede ser menor al mínimo.")
    if bono_u > 0 and not bono_p:
        bono_p = prod
    if tarifa_id:
        conn.execute(
            "UPDATE tarifas SET producto=?, min_qty=?, max_qty=?, precio=?, bonificacion_unidades=?, bonificacion_producto=? WHERE id=?",
            (prod, min_q, max_q, r2(precio), bono_u, bono_p, tarifa_id),
        )
        return tarifa_id
    return conn.execute(
        "INSERT INTO tarifas(producto, min_qty, max_qty, precio, bonificacion_unidades, bonificacion_producto) "
        "VALUES (?,?,?,?,?,?)",
        (prod, min_q, max_q, r2(precio), bono_u, bono_p),
    ).lastrowid


def eliminar_tarifa(conn, tarifa_id: int) -> None:
    conn.execute("DELETE FROM tarifas WHERE id=?", (tarifa_id,))


def tarifa_detalle(conn, producto: str, qty: int) -> Dict[str, Any]:
    prods = productos_map(conn)
    if producto not in prods:
        raise BusinessError(f"Producto desconocido: {producto}")
    tramos = list(conn.execute("SELECT * FROM tarifas WHERE producto=? ORDER BY min_qty ASC", (producto,)))
    if not tramos:
        raise BusinessError(f"No hay tarifa configurada para {producto} x {qty}.")
    elegido = None
    for t in reversed(tramos):
        if qty >= t["min_qty"] and (t["max_qty"] is None or qty <= t["max_qty"]):
            elegido = t
            break
    # Si supera el tramo máximo finito (ej. >50 bolsas hielo 1.5 kg), aplica el último tramo sin fallar
    if elegido is None and qty > tramos[-1]["min_qty"]:
        elegido = tramos[-1]
    if elegido is None:
        raise BusinessError(f"No hay tarifa configurada para {producto} x {qty}.")
    min_q = int(elegido["min_qty"])
    max_q = int(elegido["max_qty"]) if elegido["max_qty"] is not None else None
    if max_q is None:
        tramo = f"{min_q} o más"
    elif max_q == min_q:
        tramo = f"{min_q} unid."
    else:
        tramo = f"{min_q} a {max_q}"
    bono_u = int(elegido["bonificacion_unidades"] or 0)
    bono_p = elegido["bonificacion_producto"] or (producto if bono_u > 0 else "")
    return {"precio": float(elegido["precio"]), "tramo": tramo, "bono_unidades": bono_u, "bono_producto": bono_p}


def precio_unitario(conn, producto: str, qty: int) -> Tuple[float, str]:
    det = tarifa_detalle(conn, producto, qty)
    return det["precio"], det["tramo"]


def precio_referencia_producto(conn, producto: str, qty: int = 1) -> Tuple[float, str]:
    """Obtiene el precio de tarifa para `qty`, o el menor tramo disponible, o 0.0 si no tiene tarifa."""
    try:
        return precio_unitario(conn, producto, qty)[0], "TARIFARIO"
    except BusinessError:
        row = conn.execute(
            "SELECT precio FROM tarifas WHERE producto=? ORDER BY min_qty ASC LIMIT 1",
            (producto,),
        ).fetchone()
        if row:
            return float(row["precio"]), "TARIFARIO"
        return 0.0, "SIN_TARIFA"


# =============================================================================
# V2.8.0: REGLAS POR DISTRITO, MÍNIMOS POR PRODUCTO Y RECOMENDADOR COMERCIAL
# =============================================================================
_ALIAS_DISTRITO = {
    "ancon": "ancón",
    "ancón centro": "ancón",
    "ancon centro": "ancón",
    "villas": "villas de ancón",
    "villas de ancon": "villas de ancón",
    "otros": "otros distritos (consultar)",
    "otros distritos": "otros distritos (consultar)",
}


def zonas_entrega_listado(conn, solo_activos: bool = True) -> List[Dict[str, Any]]:
    sql = "SELECT * FROM zonas_entrega"
    if solo_activos:
        sql += " WHERE activo=1"
    sql += " ORDER BY orden ASC, minimo_ruta ASC, distrito ASC"
    return rows(conn.execute(sql))


def obtener_distrito_cfg(conn, distrito: Optional[str]) -> Optional[Dict[str, Any]]:
    d = (distrito or "").strip()
    if not d:
        return None
    low = d.lower()
    for z in zonas_entrega_listado(conn, solo_activos=True):
        if z["distrito"].strip().lower() == low:
            return z
    alias = _ALIAS_DISTRITO.get(low)
    if alias:
        for z in zonas_entrega_listado(conn, solo_activos=True):
            if z["distrito"].strip().lower() == alias:
                return z
    return None


def guardar_zona_entrega(conn, data: Dict[str, Any], zona_id: Optional[int] = None) -> int:
    distrito = (data.get("distrito") or "").strip()
    zona = (data.get("zona") or "").strip() or "General"
    if not distrito:
        raise BusinessError("El nombre del distrito o sector es obligatorio.")
    try:
        min_ruta = r2(float(data.get("minimo_ruta") or 0))
        min_inm = r2(float(data.get("minimo_inmediato") or 0))
        recargo = r2(float(data.get("recargo_movilidad") or 0))
        orden = int(data.get("orden") or 50)
    except (TypeError, ValueError):
        raise BusinessError("Los montos y orden deben ser valores numéricos válidos.")
    if min_ruta < 0 or min_inm < 0 or recargo < 0:
        raise BusinessError("Los montos mínimos y recargos no pueden ser negativos.")
    if min_inm > 0 and min_inm < min_ruta:
        raise BusinessError("El mínimo de envío inmediato no puede ser menor al mínimo en día de ruta.")
    activo = 1 if data.get("activo", True) else 0
    if zona_id:
        conn.execute(
            "UPDATE zonas_entrega SET distrito=?, zona=?, minimo_ruta=?, minimo_inmediato=?, "
            "recargo_movilidad=?, activo=?, orden=? WHERE id=?",
            (distrito, zona, min_ruta, min_inm, recargo, activo, orden, zona_id),
        )
        return zona_id
    dup = conn.execute("SELECT id FROM zonas_entrega WHERE LOWER(distrito)=LOWER(?)", (distrito,)).fetchone()
    if dup:
        conn.execute(
            "UPDATE zonas_entrega SET zona=?, minimo_ruta=?, minimo_inmediato=?, recargo_movilidad=?, "
            "activo=?, orden=? WHERE id=?",
            (zona, min_ruta, min_inm, recargo, activo, orden, dup["id"]),
        )
        return int(dup["id"])
    return conn.execute(
        "INSERT INTO zonas_entrega(distrito, zona, minimo_ruta, minimo_inmediato, recargo_movilidad, activo, orden) "
        "VALUES (?,?,?,?,?,?,?)",
        (distrito, zona, min_ruta, min_inm, recargo, activo, orden),
    ).lastrowid


def eliminar_zona_entrega(conn, zona_id: int) -> None:
    conn.execute("DELETE FROM zonas_entrega WHERE id=?", (zona_id,))


def minimos_por_producto(conn) -> Dict[str, int]:
    """Menor min_cantidad configurado en el tarifario para cada producto activo."""
    prods = productos_map(conn, solo_activos=True)
    mins: Dict[str, int] = {}
    for row in conn.execute("SELECT producto, MIN(min_qty) AS min_q FROM tarifas GROUP BY producto"):
        mins[row["producto"]] = max(1, int(row["min_q"] or 1))
    return {cod: mins.get(cod, 1) for cod in prods}


def evaluar_pedido_distrito(
    subtotal_total: Decimal | float,
    distrito_cfg: Optional[Dict[str, Any]],
    es_recojo_planta: bool = False,
) -> Dict[str, Any]:
    """Evalúa un pedido combinado frente a las reglas del distrito o recojo en planta."""
    sub = Decimal(str(round(float(subtotal_total or 0), 2)))
    if es_recojo_planta:
        return {
            "estado": "recojo_en_planta",
            "cumple_ruta": True,
            "cumple_inmediato": True,
            "falta_ruta": 0.0,
            "falta_inmediato": 0.0,
            "recargo_movilidad": 0.0,
            "distrito": (distrito_cfg or {}).get("distrito", "Recojo en planta"),
            "zona": "Planta",
            "minimo_ruta": 0.0,
            "minimo_inmediato": 0.0,
        }
    if not distrito_cfg:
        return {
            "estado": "sin_distrito",
            "cumple_ruta": True,
            "cumple_inmediato": True,
            "falta_ruta": 0.0,
            "falta_inmediato": 0.0,
            "recargo_movilidad": 0.0,
            "distrito": "",
            "zona": "",
            "minimo_ruta": 0.0,
            "minimo_inmediato": 0.0,
        }
    min_ruta = Decimal(str(distrito_cfg.get("minimo_ruta", 0)))
    min_inm = Decimal(str(distrito_cfg.get("minimo_inmediato", 0)))
    recargo = float(distrito_cfg.get("recargo_movilidad", 0) or 0)
    base_info = {
        "distrito": distrito_cfg.get("distrito", ""),
        "zona": distrito_cfg.get("zona", ""),
        "minimo_ruta": float(min_ruta),
        "minimo_inmediato": float(min_inm),
        "recargo_movilidad": recargo,
    }
    if min_inm > 0 and sub >= min_inm:
        return {
            "estado": "envio_inmediato",
            "cumple_ruta": True,
            "cumple_inmediato": True,
            "falta_ruta": 0.0,
            "falta_inmediato": 0.0,
            **base_info,
        }
    if sub >= min_ruta:
        return {
            "estado": "dia_de_ruta",
            "cumple_ruta": True,
            "cumple_inmediato": False if min_inm > 0 else True,
            "falta_ruta": 0.0,
            "falta_inmediato": float(round(min_inm - sub, 2)) if min_inm > 0 else 0.0,
            **base_info,
        }
    return {
        "estado": "bajo_minimo",
        "cumple_ruta": False,
        "cumple_inmediato": False,
        "falta_ruta": float(round(min_ruta - sub, 2)),
        "falta_inmediato": float(round(min_inm - sub, 2)) if min_inm > 0 else 0.0,
        **base_info,
    }


def _cotizar_producto_qty(conn, producto: str, qty: int) -> Optional[Dict[str, Any]]:
    tramos = rows(conn.execute("SELECT * FROM tarifas WHERE producto=? ORDER BY min_qty ASC", (producto,)))
    if not tramos:
        return None
    min_cfg = max(1, int(tramos[0]["min_qty"] or 1))
    elegido = None
    for t in reversed(tramos):
        if qty >= int(t["min_qty"]) and (t["max_qty"] is None or qty <= int(t["max_qty"])):
            elegido = t
            break
    cumple_min = qty >= min_cfg
    if not elegido:
        # Si supera el tramo máximo finito (ej. >50 bolsas), mantener el último tramo mayorista
        elegido = tramos[-1] if qty > int(tramos[-1]["min_qty"]) else tramos[0]
    precio = float(elegido["precio"])
    bono_u = int(elegido["bonificacion_unidades"] or 0) if cumple_min else 0
    bono_p = (elegido["bonificacion_producto"] or producto) if bono_u > 0 else ""
    t_min = int(elegido["min_qty"])
    t_max = int(elegido["max_qty"]) if elegido["max_qty"] is not None else None
    if t_max is None:
        tramo_txt = f"{t_min} o más"
    elif t_min == t_max:
        tramo_txt = f"{t_min} unid."
    else:
        tramo_txt = f"{t_min} a {t_max}"
    if not cumple_min:
        tramo_txt = f"Bajo mínimo (mín. {min_cfg} und)"
    return {
        "producto": producto,
        "cantidad": qty,
        "precio_unit": precio,
        "subtotal": r2(precio * qty),
        "tramo": tramo_txt,
        "bono_unidades": bono_u,
        "bono_producto": bono_p,
        "cumple_min": cumple_min,
        "min_cantidad": min_cfg,
    }


def cantidad_minima_para_monto(conn, producto: str, monto_objetivo: float, max_qty: int = 500) -> Optional[Dict[str, Any]]:
    """Itera desde min_cantidad hacia arriba hasta el primer qty cuyo subtotal >= monto_objetivo."""
    tramos = rows(conn.execute("SELECT * FROM tarifas WHERE producto=? ORDER BY min_qty ASC", (producto,)))
    if not tramos:
        return None
    min_q = max(1, int(tramos[0]["min_qty"] or 1))
    objetivo = round(float(monto_objetivo or 0), 2)
    for qty in range(min_q, max_qty + 1):
        c = _cotizar_producto_qty(conn, producto, qty)
        if c and c["subtotal"] + 1e-9 >= objetivo:
            return c
    return None


def equivalentes_distrito(conn, minimo_ruta: float) -> List[Dict[str, Any]]:
    """Calcula dinámicamente el mínimo equivalente por producto para un distrito dado."""
    if not minimo_ruta or minimo_ruta <= 0:
        return []
    prods = productos_map(conn, solo_activos=True)
    mins = minimos_por_producto(conn)
    out = []
    for cod, p in prods.items():
        if not rows(conn.execute("SELECT 1 FROM tarifas WHERE producto=? LIMIT 1", (cod,))):
            continue
        res = cantidad_minima_para_monto(conn, cod, minimo_ruta)
        if not res:
            continue
        bono_nom = prods.get(res["bono_producto"], {}).get("nombre", res["bono_producto"]) if res["bono_unidades"] else ""
        out.append({
            "codigo": cod,
            "nombre": p["nombre"],
            "min_cantidad": mins.get(cod, 1),
            "qty_ruta": res["cantidad"],
            "precio_unit": res["precio_unit"],
            "subtotal_ruta": res["subtotal"],
            "bono_unidades": res["bono_unidades"],
            "bono_nombre": bono_nom,
        })
    return out


def recomendar_compra_cotizacion(
    conn,
    lineas_cot: List[Dict[str, Any]],
    subtotal_total: float,
    distrito: Optional[str] = None,
    es_recojo_planta: bool = False,
) -> Dict[str, Any]:
    """
    Analiza mínimos por producto, mínimo por distrito y saltos de tarifa/bonificación.
    Devuelve recomendaciones internas para el vendedor (NO se imprimen en comprobantes).
    """
    prods = productos_map(conn)
    distrito_cfg = obtener_distrito_cfg(conn, distrito)
    ev = evaluar_pedido_distrito(subtotal_total, distrito_cfg, es_recojo_planta=es_recojo_planta)
    mins = minimos_por_producto(conn)

    # Acumular cantidades por producto
    qty_por_prod: Dict[str, int] = defaultdict(int)
    sub_por_prod: Dict[str, float] = defaultdict(float)
    for ln in lineas_cot:
        qty_por_prod[ln["producto"]] += int(ln["cantidad"])
        sub_por_prod[ln["producto"]] = r2(sub_por_prod[ln["producto"]] + float(ln["subtotal"]))

    # 1. Validación de mínimos por producto
    violaciones_min = []
    for cod, q in qty_por_prod.items():
        min_q = mins.get(cod, 1)
        if q < min_q:
            violaciones_min.append({
                "producto": cod,
                "nombre": prods.get(cod, {}).get("nombre", cod),
                "qty_actual": q,
                "min_cantidad": min_q,
                "faltan": min_q - q,
            })

    def _buscar_salto_cercano(cod: str, q_base: int, margen_und: int = 4) -> Optional[Dict[str, Any]]:
        tramos = rows(conn.execute("SELECT * FROM tarifas WHERE producto=? ORDER BY min_qty ASC", (cod,)))
        actual = _cotizar_producto_qty(conn, cod, q_base)
        if not actual or not tramos:
            return None
        for t in tramos:
            t_min = int(t["min_qty"])
            if t_min > q_base and (t_min - q_base) <= margen_und:
                cand = _cotizar_producto_qty(conn, cod, t_min)
                if not cand:
                    continue
                mejora_precio = cand["precio_unit"] < actual["precio_unit"]
                mejora_bono = cand["bono_unidades"] > actual["bono_unidades"]
                if mejora_precio or mejora_bono:
                    b_nom = prods.get(cand["bono_producto"], {}).get("nombre", cand["bono_producto"]) if cand["bono_unidades"] else ""
                    costo_ef_act = r2(actual["subtotal"] / max(1, q_base + actual["bono_unidades"]))
                    costo_ef_nvo = r2(cand["subtotal"] / max(1, t_min + cand["bono_unidades"]))
                    return {
                        "producto": cod,
                        "nombre": prods.get(cod, {}).get("nombre", cod),
                        "qty_actual": q_base,
                        "qty_sugerida": t_min,
                        "diferencia_qty": t_min - q_base,
                        "precio_actual": actual["precio_unit"],
                        "precio_nuevo": cand["precio_unit"],
                        "subtotal_nuevo": cand["subtotal"],
                        "bono_unidades": cand["bono_unidades"],
                        "bono_producto": cand["bono_producto"],
                        "bono_nombre": b_nom,
                        "costo_efectivo_actual": costo_ef_act,
                        "costo_efectivo_nuevo": costo_ef_nvo,
                        "ahorro_efectivo_unit": r2(max(0.0, costo_ef_act - costo_ef_nvo)),
                    }
        return None

    # 2. Ajuste al mínimo recomendado de distrito (ruta e inmediato)
    ajuste_ruta = None
    opcion_optima = None
    ajuste_inmediato = None
    if qty_por_prod and not es_recojo_planta and distrito_cfg:
        min_ruta = float(distrito_cfg.get("minimo_ruta", 0) or 0)
        min_inm = float(distrito_cfg.get("minimo_inmediato", 0) or 0)

        if ev["estado"] == "bajo_minimo":
            candidatos_ruta = []
            for cod, q_act in qty_por_prod.items():
                otros_sub = r2(subtotal_total - sub_por_prod[cod])
                objetivo_prod = max(0.0, r2(min_ruta - otros_sub))
                res = cantidad_minima_para_monto(conn, cod, objetivo_prod)
                if res:
                    sobrecosto = r2(res["subtotal"] - sub_por_prod[cod])
                    candidatos_ruta.append({
                        "producto": cod,
                        "nombre": prods.get(cod, {}).get("nombre", cod),
                        "qty_actual": q_act,
                        "qty_sugerida": res["cantidad"],
                        "subtotal_prod": res["subtotal"],
                        "subtotal_total_nuevo": r2(otros_sub + res["subtotal"]),
                        "sobrecosto": sobrecosto,
                        "bono_unidades": res["bono_unidades"],
                        "bono_nombre": prods.get(res["bono_producto"], {}).get("nombre", res["bono_producto"]) if res["bono_unidades"] else "",
                    })
            if candidatos_ruta:
                ajuste_ruta = min(candidatos_ruta, key=lambda x: (x["sobrecosto"], x["qty_sugerida"]))
                # Si al subir unas pocas unidades extra desbloquea mejor precio o bono, ofrecerlo como opción óptima
                salto = _buscar_salto_cercano(
                    ajuste_ruta["producto"],
                    ajuste_ruta["qty_sugerida"],
                    margen_und=max(3, int(round(ajuste_ruta["qty_sugerida"] * 0.15))),
                )
                if salto:
                    otros_sub = r2(subtotal_total - sub_por_prod[salto["producto"]])
                    salto["subtotal_total_nuevo"] = r2(otros_sub + salto["subtotal_nuevo"])
                    opcion_optima = salto

        if ev["estado"] in ("bajo_minimo", "dia_de_ruta") and min_inm > 0:
            candidatos_inm = []
            for cod, q_act in qty_por_prod.items():
                otros_sub = r2(subtotal_total - sub_por_prod[cod])
                objetivo_prod = max(0.0, r2(min_inm - otros_sub))
                res = cantidad_minima_para_monto(conn, cod, objetivo_prod)
                if res:
                    sobrecosto = r2(res["subtotal"] - sub_por_prod[cod])
                    candidatos_inm.append({
                        "producto": cod,
                        "nombre": prods.get(cod, {}).get("nombre", cod),
                        "qty_actual": q_act,
                        "qty_sugerida": res["cantidad"],
                        "subtotal_total_nuevo": r2(otros_sub + res["subtotal"]),
                        "sobrecosto": sobrecosto,
                        "bono_unidades": res["bono_unidades"],
                        "bono_nombre": prods.get(res["bono_producto"], {}).get("nombre", res["bono_producto"]) if res["bono_unidades"] else "",
                    })
            if candidatos_inm:
                ajuste_inmediato = min(candidatos_inm, key=lambda x: (x["sobrecosto"], x["qty_sugerida"]))

    # 3. Oportunidades de salto de escala / bono por cada producto del carrito
    oportunidades_escala = []
    for cod, q_act in qty_por_prod.items():
        q_base = max(q_act, mins.get(cod, 1))
        salto = _buscar_salto_cercano(cod, q_base, margen_und=max(6, int(round(q_base * 0.5))))
        if salto:
            salto["qty_actual"] = q_act
            salto["diferencia_qty"] = salto["qty_sugerida"] - q_act
            oportunidades_escala.append(salto)

    equiv = []
    if distrito_cfg and not es_recojo_planta:
        equiv = equivalentes_distrito(conn, float(distrito_cfg.get("minimo_ruta", 0) or 0))

    return {
        "evaluacion_distrito": ev,
        "violaciones_min_producto": violaciones_min,
        "ajuste_ruta": ajuste_ruta,
        "opcion_optima": opcion_optima,
        "ajuste_inmediato": ajuste_inmediato,
        "oportunidades_escala": oportunidades_escala,
        "equivalentes_distrito": equiv,
    }


def obtener_catalogo(conn, tipo: str, base_list: List[str]) -> List[str]:
    extras = [r[0] for r in conn.execute("SELECT valor FROM catalogos_extra WHERE tipo=? ORDER BY valor", (tipo,))]
    out = list(base_list)
    for v in extras:
        if v not in out:
            out.append(v)
    return out


def agregar_catalogo(conn, tipo: str, valor: str) -> str:
    t = (tipo or "").strip().upper()
    v = (valor or "").strip()
    if not t or not v:
        raise BusinessError("El valor no puede estar vacío.")
    conn.execute("INSERT OR IGNORE INTO catalogos_extra(tipo, valor) VALUES (?,?)", (t, v))
    return v


def desglose_igv(total: float) -> Dict[str, float]:
    base = r2(total / (1 + IGV_RATE))
    return {"base": base, "igv": r2(total - base), "total": r2(total)}


# =============================================================================
# INVENTARIO (costo promedio ponderado) + CRUD INSUMOS
# =============================================================================
def crear_item(conn, d: Dict[str, Any]) -> int:
    cod = "".join(c for c in (d.get("codigo") or "").upper().strip() if c.isalnum() or c in ("_", "-"))[:16]
    nombre = (d.get("nombre") or "").strip()
    if not cod or not nombre:
        raise BusinessError("Código y nombre del insumo son obligatorios.")
    if conn.execute("SELECT id FROM items WHERE codigo=?", (cod,)).fetchone():
        raise BusinessError(f"Ya existe un insumo con el código {cod}.")
    return conn.execute(
        "INSERT INTO items(codigo, nombre, tipo, unidad, stock, costo_promedio, stock_minimo, cuenta_pcge) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (cod, nombre, d.get("tipo") or "ENVASE", d.get("unidad") or "und",
         float(d.get("stock") or 0), float(d.get("costo_promedio") or 0),
         float(d.get("stock_minimo") or 0), d.get("cuenta_pcge") or "2611"),
    ).lastrowid


def actualizar_item(conn, item_id: int, d: Dict[str, Any]) -> None:
    it = conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
    if not it:
        raise BusinessError("Insumo no encontrado.")
    nombre = (d.get("nombre") or "").strip()
    if not nombre:
        raise BusinessError("El nombre es obligatorio.")
    conn.execute(
        "UPDATE items SET nombre=?, tipo=?, unidad=?, stock_minimo=?, cuenta_pcge=? WHERE id=?",
        (nombre, d.get("tipo") or it["tipo"], d.get("unidad") or it["unidad"],
         float(d.get("stock_minimo") or 0), d.get("cuenta_pcge") or it["cuenta_pcge"], item_id),
    )


def eliminar_item(conn, item_id: int) -> None:
    it = conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
    if not it:
        raise BusinessError("Insumo no encontrado.")
    if it["codigo"] in ("BOT10", "TAPA10", "PREC10", "ETIQ10", "BID20N", "TAPA20", "PREC20", "ETIQ20", "CANO20",
                       "DET", "SAN", "AI", "CART2", "DISPV"):
        raise BusinessError("Insumo base del BOM/sistema: puedes editar su nombre o stock mínimo.")
    if conn.execute("SELECT COUNT(*) FROM movimientos_inv WHERE item_id=?", (item_id,)).fetchone()[0] > 0:
        raise BusinessError("El insumo tiene movimientos en kardex y no puede eliminarse.")
    conn.execute("DELETE FROM items WHERE id=?", (item_id,))


def bom_de_producto(conn, prod_codigo: str) -> List[Tuple[str, float]]:
    """Retorna la lista (item_codigo, cantidad) configurada en BD o en BOM por defecto."""
    data = rows(conn.execute("SELECT item_codigo, cantidad FROM producto_bom WHERE producto_codigo=? ORDER BY id",
                             (prod_codigo,)))
    if data:
        return [(r["item_codigo"], float(r["cantidad"])) for r in data]
    return list(BOM.get(prod_codigo, []))


def bom_listado(conn) -> List[Dict[str, Any]]:
    return rows(conn.execute(
        "SELECT pb.*, p.nombre AS producto_nombre, i.nombre AS item_nombre, i.unidad AS item_unidad, i.stock "
        "FROM producto_bom pb "
        "LEFT JOIN productos p ON p.codigo=pb.producto_codigo "
        "LEFT JOIN items i ON i.codigo=pb.item_codigo "
        "ORDER BY pb.producto_codigo, pb.id"
    ))


def guardar_bom_item(conn, producto_codigo: str, item_codigo: str, cantidad: float) -> None:
    prods = productos_map(conn)
    if producto_codigo not in prods:
        raise BusinessError(f"Producto inválido: {producto_codigo}")
    it = item_por_codigo(conn, item_codigo)
    qty = float(cantidad or 0)
    if qty <= 0:
        raise BusinessError("La cantidad del insumo en el BOM debe ser mayor a cero.")
    conn.execute(
        "INSERT INTO producto_bom(producto_codigo, item_codigo, cantidad) VALUES (?,?,?) "
        "ON CONFLICT(producto_codigo, item_codigo) DO UPDATE SET cantidad=excluded.cantidad",
        (producto_codigo, item_codigo, qty),
    )
    # Sincronizar automáticamente hacia insumos de empaque de hielo si el producto es hielo/paralelo
    prod_row = prods.get(producto_codigo) or {}
    if producto_codigo in PRODUCTOS_HIELO or int(prod_row.get("en_modulo_paralelo") or 0) == 1:
        conn.execute(
            "INSERT OR IGNORE INTO hielo_insumos(codigo, nombre, unidad, stock_actual, stock_minimo, costo_unit, activo, notas) "
            "VALUES (?,?,?,0,?,?,1,'Sincronizado desde Inventario / BOM')",
            (
                item_codigo,
                it["nombre"],
                it["unidad"] or "und",
                float(it["stock_minimo"] or 0.0),
                float(it["costo_promedio"] or 0.0),
            ),
        )
        conn.execute(
            "INSERT INTO hielo_insumos_bom(producto_codigo, insumo_codigo, cantidad_por_bolsa) "
            "VALUES (?,?,?) ON CONFLICT(producto_codigo, insumo_codigo) DO UPDATE SET cantidad_por_bolsa=excluded.cantidad_por_bolsa",
            (producto_codigo, item_codigo, round(qty, 4)),
        )


def eliminar_bom_item(conn, bom_id: int) -> None:
    row = conn.execute("SELECT producto_codigo, item_codigo FROM producto_bom WHERE id=?", (bom_id,)).fetchone()
    conn.execute("DELETE FROM producto_bom WHERE id=?", (bom_id,))
    if row:
        conn.execute(
            "DELETE FROM hielo_insumos_bom WHERE producto_codigo=? AND insumo_codigo=?",
            (row["producto_codigo"], row["item_codigo"]),
        )


def capacidad_bom_productos(conn) -> List[Dict[str, Any]]:
    """Calcula cuántas unidades de cada producto con BOM se pueden atender con el stock actual."""
    bom_rows = rows(conn.execute(
        "SELECT pb.producto_codigo, COALESCE(p.nombre, pb.producto_codigo) AS producto_nombre, "
        "pb.item_codigo, pb.cantidad, COALESCE(i.nombre, pb.item_codigo) AS item_nombre, "
        "COALESCE(i.stock, 0) AS stock, COALESCE(i.stock_minimo, 0) AS stock_minimo, "
        "COALESCE(i.unidad, 'und') AS unidad, COALESCE(i.costo_promedio, 0) AS costo_unit "
        "FROM producto_bom pb "
        "LEFT JOIN productos p ON p.codigo = pb.producto_codigo "
        "LEFT JOIN items i ON i.codigo = pb.item_codigo "
        "ORDER BY pb.producto_codigo, pb.id"
    ))
    agrupado: Dict[str, Dict[str, Any]] = {}
    for br in bom_rows:
        pc = br["producto_codigo"]
        req = float(br["cantidad"] or 0.0)
        if req <= 0:
            continue
        stk = float(br["stock"] or 0.0)
        posible = max(0, int(stk // req)) if stk >= 0 else 0
        costo_ln = r2(req * float(br["costo_unit"] or 0.0))
        entry = agrupado.setdefault(pc, {
            "producto_codigo": pc,
            "producto_nombre": br["producto_nombre"],
            "unidades_posibles": posible,
            "insumo_limitante": br["item_nombre"],
            "insumo_limitante_cod": br["item_codigo"],
            "limitante_stock": stk,
            "limitante_unidad": br["unidad"],
            "costo_bom_unit": 0.0,
            "n_insumos": 0,
            "algun_bajo_min": False,
        })
        entry["n_insumos"] += 1
        entry["costo_bom_unit"] = r2(entry["costo_bom_unit"] + costo_ln)
        if stk < float(br["stock_minimo"] or 0.0):
            entry["algun_bajo_min"] = True
        if posible < entry["unidades_posibles"]:
            entry["unidades_posibles"] = posible
            entry["insumo_limitante"] = br["item_nombre"]
            entry["insumo_limitante_cod"] = br["item_codigo"]
            entry["limitante_stock"] = stk
            entry["limitante_unidad"] = br["unidad"]

    out: List[Dict[str, Any]] = []
    for entry in agrupado.values():
        if entry["unidades_posibles"] <= 0:
            entry["estado"] = "CRITICO"
        elif entry["algun_bajo_min"] or entry["unidades_posibles"] < 50:
            entry["estado"] = "BAJO"
        else:
            entry["estado"] = "OK"
        out.append(entry)
    return out


def registrar_ingreso_insumo_directo(
    conn,
    item_id: int,
    fecha: str,
    cantidad: float,
    costo_total: float = 0.0,
    referencia: str = "Compra / Ingreso directo",
    registrar_gasto_rapido: bool = False,
    proveedor: str = "",
    medio_pago: str = "EFECTIVO",
    creado_por: str = "",
) -> Dict[str, Any]:
    """Registra ingreso/compra de insumo en Kardex (`items` + `movimientos_inv`),
    sincroniza `hielo_insumos` si aplica y opcionalmente crea gasto rápido en caja."""
    parse_date(fecha)
    it = conn.execute("SELECT * FROM items WHERE id=?", (int(item_id),)).fetchone()
    if not it:
        raise BusinessError("Insumo no encontrado.")
    qty = round(float(cantidad or 0.0), 4)
    if qty <= 0:
        raise BusinessError("La cantidad a ingresar debe ser mayor a 0.")
    ctot = r2(max(0.0, float(costo_total or 0.0)))
    cu = (ctot / qty) if ctot > 0 else float(it["costo_promedio"] or 0.0)
    ref_clean = (referencia or "Compra / Ingreso directo").strip()[:120]
    inv_ingreso(conn, int(item_id), fecha[:10], qty, cu, ref_clean)
    mv_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    # Sincronizar hacia hielo_insumos si existe el mismo código (libro unificado v8.0)
    sincronizado_hielo = False
    if conn.execute("SELECT 1 FROM hielo_insumos WHERE codigo=?", (it["codigo"],)).fetchone():
        him_id = int(conn.execute(
            "INSERT INTO hielo_insumos_mov(fecha, insumo_codigo, tipo, cantidad, venta_id, costo_total, notas, creado_por) "
            "VALUES (?,?, 'COMPRA', ?, NULL, ?, ?, ?)",
            (fecha[:10], it["codigo"], qty, ctot, ref_clean, (creado_por or "")[:64]),
        ).lastrowid)
        conn.execute("UPDATE movimientos_inv SET hielo_insumo_mov_id=? WHERE id=?", (him_id, int(mv_id)))
        if ctot > 0:
            conn.execute("UPDATE hielo_insumos SET costo_unit=? WHERE codigo=?", (round(cu, 4), it["codigo"]))
        _recalcular_stock_item_unificado(conn, it["codigo"])
        sincronizado_hielo = True
    else:
        _recalcular_stock_item_unificado(conn, it["codigo"])

    if registrar_gasto_rapido and ctot > 0:
        crear_gasto_hielo(
            conn,
            fecha=fecha[:10],
            categoria="Bolsas y Precintos" if it["tipo"] in ("EMPAQUE_HIELO", "ENVASE") else "Otros",
            descripcion=f"Compra {qty:g} {it['unidad']} {it['nombre']}"[:160],
            monto=ctot,
            proveedor=(proveedor or "").strip()[:120],
            medio_pago=medio_pago or "EFECTIVO",
            observaciones=ref_clean[:240],
            creado_por=creado_por,
            item_id=int(item_id),
            item_cantidad=qty,
            registrar_en_almacen=False,
        )
    return {"codigo": it["codigo"], "nombre": it["nombre"], "cantidad": qty, "sincronizado_hielo": sincronizado_hielo}


def kardex_insumo(conn, item_id: Optional[int] = None, limit: int = 150) -> List[Dict[str, Any]]:
    """Kardex valorizado con saldo acumulado cronológico por insumo."""
    sql = (
        "SELECT m.*, i.codigo, i.nombre, i.unidad, i.costo_promedio AS costo_actual "
        "FROM movimientos_inv m JOIN items i ON i.id=m.item_id "
    )
    params: Tuple[Any, ...] = ()
    if item_id:
        sql += "WHERE m.item_id=? "
        params = (int(item_id),)
    sql += "ORDER BY m.fecha ASC, m.id ASC"
    saldos: Dict[int, float] = defaultdict(float)
    out: List[Dict[str, Any]] = []
    for r in rows(conn.execute(sql, params)):
        qty = float(r["cantidad"] or 0)
        saldos[r["item_id"]] = round(saldos[r["item_id"]] + qty, 4)
        cu = float(r["costo_unit"] or 0)
        r["entrada"] = qty if qty > 0 else 0.0
        r["salida"] = abs(qty) if qty < 0 else 0.0
        r["saldo_cant"] = saldos[r["item_id"]]
        r["valor_mov"] = r2(abs(qty) * cu)
        r["saldo_valor"] = r2(max(0.0, r["saldo_cant"]) * float(r["costo_actual"] or cu))
        out.append(r)
    out.reverse()
    return out[:limit]
def item_por_codigo(conn, codigo: str) -> sqlite3.Row:
    it = conn.execute("SELECT * FROM items WHERE codigo=?", (codigo,)).fetchone()
    if not it:
        raise BusinessError(f"Insumo no registrado: {codigo}")
    return it


def inv_ingreso(conn, item_id: int, fecha: str, cantidad: float, costo_unit: float, ref: str,
                compra_id: Optional[int] = None) -> None:
    it = conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
    stock_raw = float(it["stock"] or 0.0)
    stock_ant_pos = max(stock_raw, 0.0)
    nuevo_stock = round(stock_raw + float(cantidad), 4)
    denom_costo = stock_ant_pos + float(cantidad)
    nuevo_costo = ((stock_ant_pos * float(it["costo_promedio"] or 0.0)) + float(cantidad) * float(costo_unit)) / denom_costo if denom_costo > 0 else float(costo_unit)
    conn.execute("UPDATE items SET stock=?, costo_promedio=? WHERE id=?",
                 (nuevo_stock, round(nuevo_costo, 4), item_id))
    conn.execute("INSERT INTO movimientos_inv(fecha,item_id,tipo,cantidad,costo_unit,referencia,compra_id) "
                 "VALUES (?,?,?,?,?,?,?)", (fecha, item_id, "INGRESO", cantidad, costo_unit, ref, compra_id))


def inv_salida(conn, codigo: str, fecha: str, cantidad: float, tipo: str, ref: str,
               lote_id: Optional[int] = None, venta_id: Optional[int] = None,
               permitir_negativo: bool = False) -> float:
    """Descuenta stock; devuelve el costo total de la salida."""
    if cantidad <= 0:
        return 0.0
    it = item_por_codigo(conn, codigo)
    if not permitir_negativo and it["stock"] + 1e-9 < cantidad:
        raise BusinessError(
            f"Stock insuficiente de '{it['nombre']}': disponible {it['stock']:g} {it['unidad']}, "
            f"requerido {cantidad:g}. Registre la compra/ingreso en Módulo 5.")
    conn.execute("UPDATE items SET stock = ROUND(stock - ?, 4) WHERE id=?", (cantidad, it["id"]))
    conn.execute("INSERT INTO movimientos_inv(fecha,item_id,tipo,cantidad,costo_unit,referencia,lote_id,venta_id) "
                 "VALUES (?,?,?,?,?,?,?,?)",
                 (fecha, it["id"], tipo, -cantidad, it["costo_promedio"], ref, lote_id, venta_id))
    return cantidad * float(it["costo_promedio"])


def ajustar_inventario(conn, item_id: int, fecha: str, cantidad: float, tipo: str, motivo: str) -> None:
    it = conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
    if not it:
        raise BusinessError("Insumo no encontrado.")
    if tipo in ("MERMA", "AJUSTE_SALIDA"):
        inv_salida(conn, it["codigo"], fecha, abs(cantidad), "MERMA" if tipo == "MERMA" else "AJUSTE",
                   motivo or "Ajuste de inventario")
    else:
        inv_ingreso(conn, item_id, fecha, abs(cantidad), it["costo_promedio"], motivo or "Ajuste (+)")


def _revertir_movimientos(conn, campo: str, ref_id: int) -> None:
    """Reversa salidas/ingresos de inventario vinculados a lote/venta/compra."""
    if campo not in ("lote_id", "venta_id", "compra_id"):
        raise ValueError(f"Campo de referencia inválido: {campo}")
    for m in rows(conn.execute(f"SELECT * FROM movimientos_inv WHERE {campo}=?", (ref_id,))):
        it = conn.execute("SELECT * FROM items WHERE id=?", (m["item_id"],)).fetchone()
        if m["cantidad"] > 0 and it["stock"] + 1e-9 < m["cantidad"]:
            raise BusinessError(f"No se puede revertir: el insumo '{it['nombre']}' ya fue consumido.")
        conn.execute("UPDATE items SET stock = stock - ? WHERE id=?", (m["cantidad"], m["item_id"]))
    conn.execute(f"DELETE FROM movimientos_inv WHERE {campo}=?", (ref_id,))


# =============================================================================
# MÓDULO 1: PRODUCCIÓN, LOTES, BOM, LAVADO Y BALANCE HÍDRICO
# =============================================================================
def siguiente_codigo_lote(conn, fecha: str) -> str:
    pref = f"LOTE-{periodo_de(fecha)}-"
    row = conn.execute("SELECT codigo FROM lotes WHERE codigo LIKE ? ORDER BY codigo DESC LIMIT 1",
                       (pref + "%",)).fetchone()
    n = int(row["codigo"].split("-")[-1]) + 1 if row else 1
    return f"{pref}{n:03d}"


def _validar_lote_datos(conn, cfg: Dict[str, Any], data: LoteIn) -> Tuple[date, float, List[Any], float]:
    f = parse_date(data.fecha)
    horas = horas_entre(data.hora_inicio, data.hora_fin)
    lineas = [l for l in data.lineas if (l.cantidad or 0) > 0 or (l.merma or 0) > 0]
    if not lineas:
        raise BusinessError("Ingrese al menos una presentación con cantidad producida.")
    prods = productos_map(conn)
    for l in lineas:
        if l.producto not in prods or not prods[l.producto]["producible"]:
            raise BusinessError(f"La presentación {l.producto} no es producible.")
    litros_env = sum(l.cantidad * float(prods[l.producto]["litros"] or 0) for l in lineas)
    cap = cfg_float(cfg, "capacidad_lph") or CAPACIDAD_LPH
    cap_turno = cap * horas
    if data.permeado_l > cap_turno * 1.05:
        raise BusinessError(
            f"El permeado declarado ({data.permeado_l:,.0f} L) excede la capacidad nominal de la planta "
            f"({cap:.0f} LPH × {horas:g} h = {cap_turno:,.0f} L). Revise horas o caudalímetro.")
    if litros_env > data.permeado_l + 1e-6:
        raise BusinessError(f"Los litros envasados ({litros_env:,.0f} L) no pueden superar el agua tratada / "
                            f"permeado ({data.permeado_l:,.0f} L).")
    if data.agua_cruda_l < data.permeado_l:
        raise BusinessError("Balance hídrico inválido: el agua cruda de entrada debe ser ≥ permeado.")

    recarga = sum(l.cantidad + l.merma for l in lineas if l.producto == "BID20R")
    lav = data.lavado
    if recarga > 0:
        if not lav:
            raise BusinessError("Bidón 20L Solo Recarga exige registrar el ciclo de lavado y sanitización.")
        if lav.recibidos != lav.aptos + lav.rechazados_contaminados + lav.rechazados_deformados:
            raise BusinessError("Lavado: recibidos debe ser = aptos + rechazados (contaminados + deformados).")
        if lav.aptos < recarga:
            raise BusinessError(f"Solo hay {lav.aptos} bidones retornables aptos (lavados/sanitizados) y se "
                                f"intenta llenar {recarga}. No se reutilizan envases contaminados o deformados.")
        if lav.sanitizante_l <= 0 or lav.detergente_l <= 0:
            raise BusinessError("Registre el consumo de detergente y sanitizante del ciclo de lavado.")
    return f, horas, lineas, litros_env


def _aplicar_lote_bom(conn, lote_id: int, codigo: str, data: LoteIn, horas: float, lineas: List[Any]) -> None:
    recarga = sum(l.cantidad + l.merma for l in lineas if l.producto == "BID20R")
    lav = data.lavado
    costo_lavado = 0.0
    if recarga > 0 and lav:
        costo_lavado += inv_salida(conn, "DET", data.fecha, lav.detergente_l, "CONSUMO", f"Lavado {codigo}", lote_id)
        costo_lavado += inv_salida(conn, "SAN", data.fecha, lav.sanitizante_l, "CONSUMO", f"Lavado {codigo}", lote_id)
        conn.execute(
            "INSERT INTO lavados(lote_id,fecha,recibidos,aptos,rechazados_contaminados,rechazados_deformados,"
            "detergente_l,sanitizante_l,concentracion_ppm,tiempo_contacto_min,enjuague_ozonizado,responsable) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (lote_id, data.fecha, lav.recibidos, lav.aptos, lav.rechazados_contaminados, lav.rechazados_deformados,
             lav.detergente_l, lav.sanitizante_l, lav.concentracion_ppm, lav.tiempo_contacto_min,
             int(lav.enjuague_ozonizado), lav.responsable or data.operador))

    costo_total = 0.0
    for l in lineas:
        costo = 0.0
        for cod, qty in bom_de_producto(conn, l.producto):
            if l.merma:
                costo += inv_salida(conn, cod, data.fecha, qty * l.merma, "MERMA", f"Merma envasado {codigo}", lote_id)
            costo += inv_salida(conn, cod, data.fecha, qty * l.cantidad, "CONSUMO", f"BOM {codigo}", lote_id)
        if l.producto == "BID20R":
            costo += costo_lavado
        costo_total += costo
        costo_unit = costo / l.cantidad if l.cantidad else 0
        conn.execute("INSERT INTO lote_lineas(lote_id,producto,cantidad,merma,costo_unit) VALUES (?,?,?,?,?)",
                     (lote_id, l.producto, l.cantidad, l.merma, round(costo_unit, 4)))
    conn.execute("UPDATE lotes SET costo_materiales=? WHERE id=?", (r2(costo_total), lote_id))
    conn.execute("UPDATE activos SET horas_operacion = horas_operacion + ? WHERE en_linea=1", (horas,))


def _validar_encargado_calidad(encargado: str) -> str:
    enc = (encargado or "").strip()
    if enc not in ENCARGADOS_CALIDAD:
        raise BusinessError(
            "Debe seleccionar un encargado autorizado: " + " o ".join(ENCARGADOS_CALIDAD) + "."
        )
    return enc


def crear_lote(conn, data: LoteIn) -> int:
    cfg = get_config(conn)
    f, horas, lineas, litros_env = _validar_lote_datos(conn, cfg, data)
    codigo = siguiente_codigo_lote(conn, data.fecha)
    venc = (f + timedelta(days=int(cfg_float(cfg, "vida_util_dias") or 180))).isoformat()
    merma_total = sum(l.merma for l in lineas)
    estado_ini = "EN_ANALISIS"
    lib_sin_qc = 0
    encargado = ""
    lib_manual = None
    if data.omitir_bloqueo_calidad:
        encargado = _validar_encargado_calidad(data.encargado_liberacion)
        estado_ini = "LIBERADO"
        lib_sin_qc = 1
        lib_manual = f"{date.today().isoformat()} · {encargado}: Liberación directa sin bloqueo por calidad"
    cur = conn.execute(
        "INSERT INTO lotes(codigo,fecha,hora_inicio,hora_fin,horas,turno,operador,registro_sanitario,"
        "fecha_vencimiento,agua_cruda_l,permeado_l,rechazo_l,litros_envasados,envases_merma,estado,"
        "liberacion_manual,liberado_sin_qc,encargado_liberacion,observaciones) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (codigo, data.fecha, data.hora_inicio, data.hora_fin, horas, data.turno, data.operador,
         data.registro_sanitario or cfg.get("registro_sanitario"), venc, data.agua_cruda_l, data.permeado_l,
         r2(data.agua_cruda_l - data.permeado_l), litros_env, merma_total, estado_ini,
         lib_manual, lib_sin_qc, encargado, data.observaciones))
    lote_id = cur.lastrowid
    _aplicar_lote_bom(conn, lote_id, codigo, data, horas, lineas)
    return lote_id


def actualizar_lote(conn, lote_id: int, data: LoteIn) -> None:
    lote = conn.execute("SELECT * FROM lotes WHERE id=?", (lote_id,)).fetchone()
    if not lote:
        raise BusinessError("Lote no encontrado.")
    vendido = conn.execute("SELECT COALESCE(SUM(vendido),0) FROM lote_lineas WHERE lote_id=?", (lote_id,)).fetchone()[0]
    if vendido:
        raise BusinessError("El lote ya tiene ventas vinculadas: no se puede editar (trazabilidad).")
    cfg = get_config(conn)
    if data.omitir_bloqueo_calidad:
        enc = _validar_encargado_calidad(data.encargado_liberacion)
        estado_upd = "LIBERADO"
        motivo_upd = None
        lib_sin_qc = 1
        lib_manual = f"{date.today().isoformat()} · {enc}: Liberación directa sin bloqueo por calidad"
    else:
        enc = ""
        estado_upd = "EN_ANALISIS"
        motivo_upd = "Modificado: requiere revalidación de calidad"
        lib_sin_qc = 0
        lib_manual = None

    # Revertir consumo y horas previas antes de validar el nuevo BOM
    _revertir_movimientos(conn, "lote_id", lote_id)
    conn.execute("UPDATE activos SET horas_operacion = MAX(0, horas_operacion - ?) WHERE en_linea=1", (lote["horas"],))
    conn.execute("DELETE FROM lote_lineas WHERE lote_id=?", (lote_id,))
    conn.execute("DELETE FROM lavados WHERE lote_id=?", (lote_id,))

    f, horas, lineas, litros_env = _validar_lote_datos(conn, cfg, data)
    venc = (f + timedelta(days=int(cfg_float(cfg, "vida_util_dias") or 180))).isoformat()
    merma_total = sum(l.merma for l in lineas)
    conn.execute(
        "UPDATE lotes SET fecha=?,hora_inicio=?,hora_fin=?,horas=?,turno=?,operador=?,registro_sanitario=?,"
        "fecha_vencimiento=?,agua_cruda_l=?,permeado_l=?,rechazo_l=?,litros_envasados=?,envases_merma=?,"
        "estado=?, motivo_bloqueo=?, liberacion_manual=?, liberado_sin_qc=?, encargado_liberacion=?, "
        "observaciones=? WHERE id=?",
        (data.fecha, data.hora_inicio, data.hora_fin, horas, data.turno, data.operador,
         data.registro_sanitario or cfg.get("registro_sanitario"), venc, data.agua_cruda_l, data.permeado_l,
         r2(data.agua_cruda_l - data.permeado_l), litros_env, merma_total,
         estado_upd, motivo_upd, lib_manual, lib_sin_qc, enc, data.observaciones, lote_id))
    _aplicar_lote_bom(conn, lote_id, lote["codigo"], data, horas, lineas)
    if not lib_sin_qc:
        reevaluar_lote(conn, lote_id)


def eliminar_lote(conn, lote_id: int) -> None:
    lote = conn.execute("SELECT * FROM lotes WHERE id=?", (lote_id,)).fetchone()
    if not lote:
        raise BusinessError("Lote no encontrado.")
    vendido = conn.execute("SELECT COALESCE(SUM(vendido),0) FROM lote_lineas WHERE lote_id=?", (lote_id,)).fetchone()[0]
    if vendido:
        raise BusinessError("El lote ya tiene ventas vinculadas: no se puede eliminar (trazabilidad).")
    for m in rows(conn.execute("SELECT * FROM movimientos_inv WHERE lote_id=?", (lote_id,))):
        conn.execute("UPDATE items SET stock = stock - ? WHERE id=?", (m["cantidad"], m["item_id"]))
    conn.execute("DELETE FROM movimientos_inv WHERE lote_id=?", (lote_id,))
    conn.execute("UPDATE activos SET horas_operacion = MAX(0, horas_operacion - ?) WHERE en_linea=1", (lote["horas"],))
    conn.execute("DELETE FROM lotes WHERE id=?", (lote_id,))


def descartar_lote(conn, lote_id: int, motivo: str) -> None:
    lote = conn.execute("SELECT * FROM lotes WHERE id=?", (lote_id,)).fetchone()
    if not lote:
        raise BusinessError("Lote no encontrado.")
    if lote["estado"] == "LIBERADO":
        raise BusinessError("Solo se descartan lotes en CUARENTENA o EN ANÁLISIS.")
    conn.execute("UPDATE lotes SET estado='DESCARTADO', motivo_bloqueo=? WHERE id=?",
                 (f"DESCARTADO: {motivo or 'Producto no conforme'}", lote_id))
    conn.execute("UPDATE lote_lineas SET merma = merma + (cantidad - vendido), cantidad = vendido WHERE lote_id=?",
                 (lote_id,))


def lotes_listado(conn, limit: int = 200) -> List[Dict]:
    data = rows(conn.execute("SELECT * FROM lotes ORDER BY fecha DESC, codigo DESC LIMIT ?", (limit,)))
    lineas = defaultdict(list)
    for ln in rows(conn.execute("SELECT * FROM lote_lineas")):
        lineas[ln["lote_id"]].append(ln)
    for l in data:
        l["lineas"] = lineas.get(l["id"], [])
        l["disponible"] = sum(x["cantidad"] - x["vendido"] for x in l["lineas"])
        l["recuperacion"] = (l["permeado_l"] / l["agua_cruda_l"] * 100) if l["agua_cruda_l"] else 0
    return data


def lineas_disponibles(conn, fecha: Optional[str] = None) -> List[Dict]:
    """Líneas de lote LIBERADAS, vigentes y con saldo: únicas asignables a ventas."""
    fecha = fecha or date.today().isoformat()
    return rows(conn.execute(
        "SELECT ll.id, ll.producto, ll.cantidad - ll.vendido AS disponible, l.codigo, l.fecha, "
        "l.fecha_vencimiento FROM lote_lineas ll JOIN lotes l ON l.id = ll.lote_id "
        "WHERE l.estado='LIBERADO' AND ll.cantidad - ll.vendido > 0 AND l.fecha_vencimiento >= ? "
        "ORDER BY l.fecha, l.codigo", (fecha,)))


def stock_producto_terminado(conn) -> Dict[str, Dict[str, int]]:
    res = {p: {"LIBERADO": 0, "EN_ANALISIS": 0, "CUARENTENA": 0} for p in BOM}
    for r in conn.execute("SELECT ll.producto, l.estado, SUM(ll.cantidad - ll.vendido) s FROM lote_lineas ll "
                          "JOIN lotes l ON l.id=ll.lote_id WHERE l.estado != 'DESCARTADO' "
                          "GROUP BY ll.producto, l.estado"):
        if r["producto"] in res and r["estado"] in res[r["producto"]]:
            res[r["producto"]][r["estado"]] = int(r["s"] or 0)
    return res


# =============================================================================
# MÓDULO 2: CALIDAD Y BLOQUEO SANITARIO
# =============================================================================
def evaluar_lectura(punto: str, valores: Dict[str, Optional[float]]) -> Tuple[bool, List[str]]:
    spec = PUNTOS_MUESTREO[punto]
    desv = []
    for p, (mn, mx) in spec["limites"].items():
        v = valores.get(p)
        if v is None:
            continue
        nombre, unidad = PARAMETROS_QC[p]
        if mn is not None and v < mn - 1e-9:
            desv.append(f"{nombre} {v:g} {unidad} < mín {mn:g}")
        if mx is not None and v > mx + 1e-9:
            desv.append(f"{nombre} {v:g} {unidad} > máx {mx:g}")
    return (not desv), desv


def registrar_qc(conn, lote_id: int, punto: str, fecha: str, hora: str, valores: Dict[str, Optional[float]],
                 analista: str) -> Dict[str, Any]:
    if punto not in PUNTOS_MUESTREO:
        raise BusinessError("Punto de muestreo inválido.")
    lote = conn.execute("SELECT * FROM lotes WHERE id=?", (lote_id,)).fetchone()
    if not lote:
        raise BusinessError("Lote no encontrado.")
    if lote["estado"] == "DESCARTADO":
        raise BusinessError("El lote fue descartado.")
    faltan = [PARAMETROS_QC[p][0] for p in PUNTOS_MUESTREO[punto]["requeridos"] if valores.get(p) is None]
    if faltan:
        raise BusinessError(f"Parámetros obligatorios para {PUNTOS_MUESTREO[punto]['nombre']}: {', '.join(faltan)}")
    ok, desv = evaluar_lectura(punto, valores)
    conn.execute(
        "INSERT INTO qc_lecturas(lote_id,punto,fecha,hora,ph,tds,conductividad,dureza,cloro,ozono,turbiedad,"
        "conforme,desviaciones,analista) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (lote_id, punto, fecha, hora, valores.get("ph"), valores.get("tds"), valores.get("conductividad"),
         valores.get("dureza"), valores.get("cloro"), valores.get("ozono"), valores.get("turbiedad"),
         int(ok), "; ".join(desv), analista))
    estado = reevaluar_lote(conn, lote_id)
    return {"conforme": ok, "desviaciones": desv, "estado_lote": estado}


def reevaluar_lote(conn, lote_id: int) -> str:
    lote = conn.execute("SELECT * FROM lotes WHERE id=?", (lote_id,)).fetchone()
    if lote["estado"] == "DESCARTADO":
        return "DESCARTADO"
    lecturas = rows(conn.execute("SELECT * FROM qc_lecturas WHERE lote_id=? ORDER BY fecha, id", (lote_id,)))
    ultima = {}
    for lec in lecturas:
        ultima[lec["punto"]] = lec
    fallas_hist = any(not l["conforme"] for l in lecturas)
    micro = conn.execute("SELECT * FROM micro_analisis WHERE lote_id=? ORDER BY fecha DESC, id DESC LIMIT 1",
                         (lote_id,)).fetchone()
    micro_hist_fail = conn.execute("SELECT COUNT(*) FROM micro_analisis WHERE lote_id=? AND conforme=0",
                                   (lote_id,)).fetchone()[0] > 0
    completos = set(ultima) == set(PUNTOS_MUESTREO)
    ultimas_ok = all(l["conforme"] for l in ultima.values())

    qc_primera = lote["qc_primera"]
    if fallas_hist or micro_hist_fail:
        qc_primera = 0
    elif completos and qc_primera is None:
        qc_primera = 1

    if micro is not None and not micro["conforme"]:
        estado, motivo = "CUARENTENA", "Análisis microbiológico NO CONFORME (" + (micro["observaciones"] or "") + ")"
    elif not ultimas_ok:
        motivo = " | ".join(f"{PUNTOS_MUESTREO[p]['nombre']}: {l['desviaciones']}"
                            for p, l in ultima.items() if not l["conforme"])
        estado = "CUARENTENA"
    elif (fallas_hist or micro_hist_fail) and not lote["liberacion_manual"]:
        estado, motivo = "CUARENTENA", "Reanálisis conforme: requiere liberación formal del Jefe de Calidad"
    elif completos or int(lote["liberado_sin_qc"] or 0) == 1:
        estado, motivo = "LIBERADO", None
    else:
        faltan = [v["nombre"] for k, v in PUNTOS_MUESTREO.items() if k not in ultima]
        estado, motivo = "EN_ANALISIS", "Pendiente: " + ", ".join(faltan)
    conn.execute("UPDATE lotes SET estado=?, motivo_bloqueo=?, qc_primera=? WHERE id=?",
                 (estado, motivo, qc_primera, lote_id))
    return estado


def liberar_lote_directo(conn, lote_id: int, encargado: str, motivo: str = "") -> str:
    enc = _validar_encargado_calidad(encargado)
    lote = conn.execute("SELECT * FROM lotes WHERE id=?", (lote_id,)).fetchone()
    if not lote:
        raise BusinessError("Lote no encontrado.")
    if lote["estado"] == "DESCARTADO":
        raise BusinessError("No se puede liberar un lote descartado.")
    det = (motivo or "").strip() or "Liberación directa sin bloqueo por calidad"
    conn.execute(
        "UPDATE lotes SET estado='LIBERADO', motivo_bloqueo=NULL, liberado_sin_qc=1, "
        "encargado_liberacion=?, liberacion_manual=? WHERE id=?",
        (enc, f"{date.today().isoformat()} · {enc}: {det}", lote_id),
    )
    return "LIBERADO"


def liberar_tras_reanalisis(conn, lote_id: int, responsable: str, justificacion: str) -> str:
    if not responsable or not justificacion:
        raise BusinessError("Indique responsable y justificación técnica de la liberación.")
    lote = conn.execute("SELECT * FROM lotes WHERE id=?", (lote_id,)).fetchone()
    if not lote:
        raise BusinessError("Lote no encontrado.")
    conn.execute("UPDATE lotes SET liberacion_manual=? WHERE id=?",
                 (f"{date.today().isoformat()} · {responsable}: {justificacion}", lote_id))
    estado = reevaluar_lote(conn, lote_id)
    if estado != "LIBERADO":
        conn.execute("UPDATE lotes SET liberacion_manual=NULL WHERE id=?", (lote_id,))
        reevaluar_lote(conn, lote_id)
        raise BusinessError("No se puede liberar: las últimas lecturas de todos los puntos deben estar conformes "
                            "(y el último análisis microbiológico, si existe).")
    return estado


def registrar_micro(conn, data: Dict[str, Any]) -> bool:
    desv = []
    for k, (nombre, unidad, lim) in LIMITES_MICRO.items():
        v = data.get(k)
        if v is not None and v > lim:
            desv.append(f"{nombre} {v:g} {unidad} (límite {lim:g})")
    ok = not desv
    obs = data.get("observaciones") or ""
    if desv:
        obs = ("; ".join(desv) + (" · " + obs if obs else ""))
    conn.execute(
        "INSERT INTO micro_analisis(lote_id,fecha,laboratorio,acreditado,informe,coliformes_totales,"
        "coliformes_termotolerantes,e_coli,pseudomonas,heterotrofos,conforme,observaciones) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (data.get("lote_id"), data["fecha"], data.get("laboratorio"), int(bool(data.get("acreditado", True))),
         data.get("informe"), data.get("coliformes_totales"), data.get("coliformes_termotolerantes"),
         data.get("e_coli"), data.get("pseudomonas"), data.get("heterotrofos"), int(ok), obs))
    if data.get("lote_id"):
        reevaluar_lote(conn, int(data["lote_id"]))
    return ok


def registrar_descarga(conn, data: Dict[str, Any]) -> bool:
    ok = True
    for k, (mn, mx) in LIMITES_VMA.items():
        v = data.get(k)
        if v is None:
            continue
        if (mn is not None and v < mn) or (mx is not None and v > mx):
            ok = False
    conn.execute("INSERT INTO descargas(fecha,lote_id,volumen_m3,destino,ph,temperatura,sst,aceites,dbo,conforme,"
                 "observaciones) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                 (data["fecha"], data.get("lote_id"), data.get("volumen_m3"), data.get("destino"), data.get("ph"),
                  data.get("temperatura"), data.get("sst"), data.get("aceites"), data.get("dbo"), int(ok),
                  data.get("observaciones")))
    return ok


# =============================================================================
# MÓDULO 3: ACTIVOS FIJOS, DEPRECIACIÓN Y MANTENIMIENTO
# =============================================================================
def _meses_entre(d_ini: date, periodo: str) -> int:
    """Número de meses de depreciación transcurridos hasta 'periodo' inclusive (inicia el mes de adquisición)."""
    y, m = int(periodo[:4]), int(periodo[4:6])
    return (y - d_ini.year) * 12 + (m - d_ini.month) + 1


def depreciacion_activo_periodo(a: Dict, periodo: str) -> float:
    if not a["depreciable"] or not a["tasa_depr"]:
        return 0.0
    d = parse_date(a["fecha_adquisicion"])
    n = _meses_entre(d, periodo)
    if n <= 0:
        return 0.0
    mensual = a["base"] * a["tasa_depr"] / 12
    acumulada_previa = mensual * (n - 1)
    return max(0.0, min(mensual, a["base"] - acumulada_previa))


def depreciacion_periodo(conn, periodo: str) -> float:
    return r2(sum(depreciacion_activo_periodo(a, periodo) for a in rows(conn.execute("SELECT * FROM activos"))))


def depreciacion_rango(conn, d1: str, d2: str) -> float:
    activos_all = rows(conn.execute("SELECT * FROM activos WHERE depreciable=1 AND tasa_depr > 0"))
    if not activos_all:
        return 0.0
    depr = 0.0
    p = periodo_de(d1)
    p_fin = periodo_de(d2)
    while p <= p_fin:
        depr += sum(depreciacion_activo_periodo(a, p) for a in activos_all)
        y, m = int(p[:4]), int(p[4:])
        p = f"{y + (m == 12)}{m % 12 + 1:02d}"
    return r2(depr)


def activos_listado(conn, ref: Optional[date] = None) -> List[Dict]:
    ref = ref or date.today()
    per = f"{ref.year}{ref.month:02d}"
    data = rows(conn.execute("SELECT * FROM activos ORDER BY id"))
    for a in data:
        a["depr_mensual"] = r2(a["base"] * a["tasa_depr"] / 12) if a["depreciable"] else 0.0
        a["depr_anual"] = r2(a["base"] * a["tasa_depr"]) if a["depreciable"] else 0.0
        n = max(0, _meses_entre(parse_date(a["fecha_adquisicion"]), per)) if a["depreciable"] else 0
        a["meses_depr"] = n
        a["depr_acumulada"] = r2(min(a["base"], a["depr_mensual"] * n))
        a["valor_neto"] = r2(a["base"] - a["depr_acumulada"])
        a["categoria_nombre"] = CATEGORIAS_ACTIVO.get(a["categoria"], (a["categoria"],))[0]
    return data


def flota_disponible(conn, envase: str) -> Dict[str, int]:
    cat = "FLOTA_BIDONES" if envase == "BIDON20" else "DISPENSADORES"
    total = conn.execute("SELECT COALESCE(SUM(cantidad),0) FROM activos WHERE categoria=? AND estado!='BAJA'",
                         (cat,)).fetchone()[0]
    prestado = conn.execute(
        "SELECT COALESCE(SUM(CASE WHEN tipo='PRESTAMO' THEN cantidad ELSE -cantidad END),0) FROM envases_mov "
        "WHERE envase=?", (envase,)).fetchone()[0]
    return {"total": int(total), "prestado": int(prestado), "disponible": int(total - prestado)}


def estado_planes(conn, hoy: Optional[date] = None) -> List[Dict]:
    hoy = hoy or date.today()
    data = rows(conn.execute(
        "SELECT p.*, a.nombre AS activo, a.codigo AS activo_codigo, a.horas_operacion FROM mant_planes p "
        "JOIN activos a ON a.id=p.activo_id ORDER BY a.id, p.id"))
    for p in data:
        h_desde = max(0.0, (p["horas_operacion"] or 0) - (p["ultima_horas"] or 0))
        d_desde = (hoy - parse_date(p["ultima_fecha"])).days if p["ultima_fecha"] else 9999
        ratios = []
        if p["frecuencia_horas"]:
            ratios.append(h_desde / p["frecuencia_horas"])
        if p["frecuencia_dias"]:
            ratios.append(d_desde / p["frecuencia_dias"])
        ratio = max(ratios) if ratios else 0
        p["horas_desde"] = round(h_desde, 1)
        p["dias_desde"] = d_desde
        p["avance"] = round(ratio * 100)
        p["estado"] = "VENCIDO" if ratio >= 1 else ("PRÓXIMO" if ratio >= 0.85 else "AL DÍA")
        if p["frecuencia_dias"] and p["ultima_fecha"]:
            p["proxima_fecha"] = (parse_date(p["ultima_fecha"]) + timedelta(days=p["frecuencia_dias"])).isoformat()
        else:
            p["proxima_fecha"] = None
    return data


def registrar_mantenimiento(conn, data: Dict[str, Any]) -> None:
    a = conn.execute("SELECT * FROM activos WHERE id=?", (data["activo_id"],)).fetchone()
    if not a:
        raise BusinessError("Equipo no encontrado.")
    parse_date(data["fecha"])
    plan_id = data.get("plan_id") or None
    conn.execute("INSERT INTO mant_registros(activo_id,plan_id,fecha,tipo,descripcion,costo,horas_parada,horas_equipo,"
                 "tecnico) VALUES (?,?,?,?,?,?,?,?,?)",
                 (a["id"], plan_id, data["fecha"], data["tipo"], data.get("descripcion"), data.get("costo") or 0,
                  data.get("horas_parada") or 0, a["horas_operacion"], data.get("tecnico")))
    if plan_id:
        conn.execute("UPDATE mant_planes SET ultima_fecha=?, ultima_horas=? WHERE id=?",
                     (data["fecha"], a["horas_operacion"], plan_id))


# =============================================================================
# MÓDULO 4: CLIENTES, VENTAS, COBROS Y ENVASES
# =============================================================================
NOMBRES_CLIENTES_VARIOS = {
    "cliente varios",
    "clientes varios",
    "varios",
    "publico general",
    "público general",
}


def obtener_o_crear_clientes_varios(conn) -> int:
    """Retorna el ID del cliente genérico activo 'Clientes varios' (creándolo o reactivándolo si falta)."""
    row = conn.execute(
        "SELECT id, activo, nombre FROM clientes "
        "WHERE LOWER(TRIM(nombre)) IN ('clientes varios', 'cliente varios') "
        "ORDER BY CASE WHEN LOWER(TRIM(nombre))='clientes varios' THEN 0 ELSE 1 END, id ASC LIMIT 1"
    ).fetchone()
    if row:
        if not row["activo"]:
            conn.execute("UPDATE clientes SET activo=1 WHERE id=?", (row["id"],))
        return int(row["id"])
    return int(conn.execute(
        "INSERT INTO clientes(nombre, doc_tipo, doc_num, telefono, direccion, zona, maps_url, comentario, activo) "
        "VALUES ('Clientes varios', '0', '', '', '', 'Ancón', '', 'Cliente genérico para ventas rápidas', 1)"
    ).lastrowid)


def asegurar_cliente_desde_venta(
    conn,
    nombre: str,
    doc_tipo: str = "",
    doc_num: str = "",
    telefono: str = "",
    direccion: str = "",
    zona: str = "Ancón",
    maps_url: str = "",
    comentario: str = "",
) -> int:
    """Busca y enriquece un cliente existente o lo crea automáticamente (deduplicando por doc o nombre)."""
    nom = (nombre or "").strip()
    if not nom or nom.lower() in NOMBRES_CLIENTES_VARIOS:
        return obtener_o_crear_clientes_varios(conn)

    doc_clean = "".join(ch for ch in (doc_num or "").strip() if ch.isdigit())
    dt = (doc_tipo or "").strip()
    if not dt:
        if len(doc_clean) == 11:
            dt = "6"
        elif len(doc_clean) == 8:
            dt = "1"
        else:
            dt = "0"
    elif dt == "6" and len(doc_clean) != 11:
        dt = "0"
        doc_clean = ""
    elif dt == "1" and doc_clean and len(doc_clean) != 8:
        dt = "0"
        doc_clean = ""

    tel_clean = (telefono or "").strip()[:40]
    dir_clean = (direccion or "").strip()[:200]
    zona_clean = (zona or "Ancón").strip()[:80] or "Ancón"
    maps_raw = (maps_url or "").strip()[:300]
    maps_valid = ""
    if maps_raw:
        from urllib.parse import urlparse
        parsed_m = urlparse(maps_raw)
        if parsed_m.scheme.lower() in ("http", "https") and parsed_m.netloc:
            maps_valid = maps_raw
        elif not dir_clean and not maps_raw.lower().startswith(("javascript:", "data:", "vbscript:")):
            dir_clean = maps_raw[:200]

    existente = None
    if doc_clean:
        existente = conn.execute(
            "SELECT * FROM clientes WHERE doc_num=? AND activo=1 ORDER BY id ASC LIMIT 1",
            (doc_clean,),
        ).fetchone()
    if not existente:
        existente = conn.execute(
            "SELECT * FROM clientes WHERE LOWER(TRIM(nombre))=LOWER(?) AND activo=1 ORDER BY id ASC LIMIT 1",
            (nom,),
        ).fetchone()

    if existente:
        sets: List[str] = []
        params: List[Any] = []
        if tel_clean and not (existente["telefono"] or "").strip():
            sets.append("telefono=?")
            params.append(tel_clean)
        if dir_clean and not (existente["direccion"] or "").strip():
            sets.append("direccion=?")
            params.append(dir_clean)
        if maps_valid and not (existente["maps_url"] or "").strip():
            sets.append("maps_url=?")
            params.append(maps_valid)
        if doc_clean and not (existente["doc_num"] or "").strip():
            sets.append("doc_num=?")
            params.append(doc_clean)
            sets.append("doc_tipo=?")
            params.append(dt)
        if sets:
            params.append(existente["id"])
            conn.execute(f"UPDATE clientes SET {', '.join(sets)} WHERE id=?", params)
        return int(existente["id"])

    return guardar_cliente(conn, {
        "nombre": nom[:120],
        "doc_tipo": dt,
        "doc_num": doc_clean,
        "telefono": tel_clean,
        "direccion": dir_clean,
        "zona": zona_clean,
        "maps_url": maps_valid,
        "comentario": (comentario or "").strip()[:240],
    })


def guardar_cliente(conn, data: Dict[str, Any], cliente_id: Optional[int] = None) -> int:
    nombre = (data.get("nombre") or "").strip()
    if not nombre:
        raise BusinessError("El nombre / razón social es obligatorio.")
    doc_tipo = data.get("doc_tipo") or "1"
    doc = (data.get("doc_num") or "").strip()
    if doc_tipo == "6" and (len(doc) != 11 or not doc.isdigit()):
        raise BusinessError("El RUC debe tener 11 dígitos.")
    if doc_tipo == "1" and doc and (len(doc) != 8 or not doc.isdigit()):
        raise BusinessError("El DNI debe tener 8 dígitos.")
    maps_url = (data.get("maps_url") or "").strip()
    if maps_url:
        low_m = maps_url.lower()
        if low_m.startswith(("javascript:", "data:", "vbscript:", "file:")):
            raise BusinessError("El enlace de Google Maps contiene un esquema no permitido.")
    vals = (
        nombre, doc_tipo, doc, data.get("telefono"), data.get("direccion"),
        data.get("zona") or "General",
        data.get("frecuencia_estimada_dias") or None,
        data.get("meta_mensual") or None,
        maps_url,
        (data.get("comentario") or "").strip(),
    )
    if cliente_id:
        conn.execute(
            "UPDATE clientes SET nombre=?,doc_tipo=?,doc_num=?,telefono=?,direccion=?,zona=?,"
            "frecuencia_estimada_dias=?,meta_mensual=?,maps_url=?,comentario=? WHERE id=?",
            vals + (cliente_id,),
        )
        return cliente_id
    return conn.execute(
        "INSERT INTO clientes(nombre,doc_tipo,doc_num,telefono,direccion,zona,"
        "frecuencia_estimada_dias,meta_mensual,maps_url,comentario) VALUES (?,?,?,?,?,?,?,?,?,?)",
        vals,
    ).lastrowid


def saldo_envases(conn) -> Dict[int, Dict[str, int]]:
    res: Dict[int, Dict[str, int]] = defaultdict(lambda: {"BIDON20": 0, "DISPENSADOR": 0})
    for r in conn.execute("SELECT cliente_id, envase, SUM(CASE WHEN tipo='PRESTAMO' THEN cantidad ELSE -cantidad END) s "
                          "FROM envases_mov GROUP BY cliente_id, envase"):
        res[r["cliente_id"]][r["envase"]] = int(r["s"] or 0)
    return res


def build_google_maps_link(
    maps_url: str = "",
    direccion: str = "",
    distrito: str = "",
    cliente_nombre: str = "",
    sede_nombre: str = "",
) -> str:
    """Devuelve un enlace seguro https:// a Google Maps para abrir la ubicación del cliente/sede."""
    raw = (maps_url or "").strip()
    if raw:
        parsed = urlparse(raw)
        if parsed.scheme in ("http", "https") and parsed.netloc:
            return raw
    partes: List[str] = []
    if raw and not raw.lower().startswith(("javascript:", "data:", "vbscript:", "file:")):
        partes.append(raw)
    dir_c = (direccion or "").strip()
    if dir_c:
        partes.append(dir_c)
    sede_c = (sede_nombre or "").strip()
    if sede_c and sede_c.lower() not in ("principal", "sede principal"):
        partes.append(sede_c)
    dist_c = (distrito or "").strip()
    if dist_c and dist_c.lower() not in ("otros", "general", "otros (consultar)"):
        partes.append(dist_c)
    cli_c = (cliente_nombre or "").strip()
    if cli_c and cli_c.lower() not in NOMBRES_CLIENTES_VARIOS and not raw and not dir_c:
        partes.insert(0, cli_c)
    if not partes:
        return ""
    partes_norm = " ".join(partes).lower()
    if "peru" not in partes_norm and "perú" not in partes_norm and "lima" not in partes_norm:
        partes.append("Lima, Perú")
    return f"https://www.google.com/maps/search/?api=1&query={quote_plus(', '.join(partes))}"


def listar_sedes_cliente(conn, cliente_id: int) -> List[Dict[str, Any]]:
    try:
        data = rows(conn.execute(
            "SELECT * FROM cliente_sedes WHERE cliente_id=? AND COALESCE(activo,1)=1 "
            "ORDER BY COALESCE(es_principal,0) DESC, id ASC",
            (int(cliente_id),),
        ))
    except sqlite3.OperationalError:
        return []
    for s in data:
        s["maps_link"] = build_google_maps_link(
            s.get("maps_url", ""), s.get("direccion", ""), s.get("distrito", ""), "", s.get("nombre_sede", ""),
        )
    return data


def listar_todas_sedes_por_cliente(conn) -> Dict[int, List[Dict[str, Any]]]:
    out: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    try:
        data = rows(conn.execute(
            "SELECT * FROM cliente_sedes WHERE COALESCE(activo,1)=1 "
            "ORDER BY cliente_id ASC, COALESCE(es_principal,0) DESC, id ASC"
        ))
    except sqlite3.OperationalError:
        return {}
    for s in data:
        s["maps_link"] = build_google_maps_link(
            s.get("maps_url", ""), s.get("direccion", ""), s.get("distrito", ""), "", s.get("nombre_sede", ""),
        )
        out[int(s["cliente_id"])].append(s)
    return dict(out)


def guardar_sede_cliente(
    conn, cliente_id: int, data: Dict[str, Any], sede_id: Optional[int] = None
) -> int:
    cli = conn.execute("SELECT id FROM clientes WHERE id=?", (int(cliente_id),)).fetchone()
    if not cli:
        raise BusinessError("Cliente no encontrado.")
    nombre_sede = (data.get("nombre_sede") or "").strip()[:120]
    if not nombre_sede:
        raise BusinessError("El nombre de la sede o local es obligatorio.")
    distrito = (data.get("distrito") or "Ancón").strip()[:80] or "Ancón"
    direccion = (data.get("direccion") or "").strip()[:240]
    maps_url = _sanitizar_maps_hielo(data.get("maps_url") or "")
    telefono = (data.get("telefono") or "").strip()[:40]
    referencia = (data.get("referencia") or "").strip()[:240]
    es_principal = 1 if str(data.get("es_principal") or "").strip() in ("1", "true", "True", "on", "si", "sí") else 0

    if es_principal:
        conn.execute("UPDATE cliente_sedes SET es_principal=0 WHERE cliente_id=?", (int(cliente_id),))

    if sede_id:
        row_s = conn.execute(
            "SELECT id FROM cliente_sedes WHERE id=? AND cliente_id=?",
            (int(sede_id), int(cliente_id)),
        ).fetchone()
        if not row_s:
            raise BusinessError("Sede no encontrada para este cliente.")
        conn.execute(
            "UPDATE cliente_sedes SET nombre_sede=?, distrito=?, direccion=?, maps_url=?, "
            "telefono=?, referencia=?, es_principal=?, activo=1 WHERE id=? AND cliente_id=?",
            (nombre_sede, distrito, direccion, maps_url, telefono, referencia, es_principal, int(sede_id), int(cliente_id)),
        )
        return int(sede_id)

    return int(conn.execute(
        "INSERT INTO cliente_sedes("
        "cliente_id, nombre_sede, distrito, direccion, maps_url, telefono, referencia, es_principal, activo"
        ") VALUES (?,?,?,?,?,?,?,?,1)",
        (int(cliente_id), nombre_sede, distrito, direccion, maps_url, telefono, referencia, es_principal),
    ).lastrowid)


def eliminar_sede_cliente(conn, cliente_id: int, sede_id: int) -> None:
    row_s = conn.execute(
        "SELECT id FROM cliente_sedes WHERE id=? AND cliente_id=?",
        (int(sede_id), int(cliente_id)),
    ).fetchone()
    if not row_s:
        raise BusinessError("Sede no encontrada para este cliente.")
    conn.execute("UPDATE hielo_ventas SET sede_id=NULL WHERE sede_id=?", (int(sede_id),))
    conn.execute("DELETE FROM cliente_sedes WHERE id=? AND cliente_id=?", (int(sede_id), int(cliente_id)))


def clientes_listado(conn) -> List[Dict]:
    saldos = saldo_envases(conn)
    sedes_map = listar_todas_sedes_por_cliente(conn)
    data = rows(conn.execute(
        "SELECT c.*, "
        "(SELECT COALESCE(SUM(total - pagado),0) FROM ventas v WHERE v.cliente_id=c.id) AS cxc_oficial, "
        "(SELECT MAX(fecha) FROM ventas v WHERE v.cliente_id=c.id) AS ultima_oficial, "
        "(SELECT COALESCE(SUM(total),0) FROM ventas v WHERE v.cliente_id=c.id) AS compras_oficial, "
        "(SELECT COALESCE(SUM(CASE WHEN total > pagado THEN total - pagado ELSE 0 END),0) "
        "   FROM hielo_ventas hv WHERE hv.cliente_id=c.id AND COALESCE(hv.anulada,0)=0 "
        "   AND hv.venta_oficial_id IS NULL AND COALESCE(hv.estado_entrega,'ENTREGADO')='ENTREGADO') AS cxc_hielo, "
        "(SELECT COALESCE(SUM(total),0) "
        "   FROM hielo_ventas hv WHERE hv.cliente_id=c.id AND COALESCE(hv.anulada,0)=0 "
        "   AND hv.venta_oficial_id IS NULL AND COALESCE(hv.estado_entrega,'ENTREGADO')='ENTREGADO') AS compras_hielo, "
        "(SELECT MAX(fecha) "
        "   FROM hielo_ventas hv WHERE hv.cliente_id=c.id AND COALESCE(hv.anulada,0)=0 "
        "   AND hv.venta_oficial_id IS NULL) AS ultima_hielo "
        "FROM clientes c WHERE c.activo=1 ORDER BY c.nombre"))
    for c in data:
        co = float(c.get("compras_oficial") or 0)
        ch = float(c.get("compras_hielo") or 0)
        xo = float(c.get("cxc_oficial") or 0)
        xh = float(c.get("cxc_hielo") or 0)
        c["compras_oficial"] = r2(co)
        c["compras_hielo"] = r2(ch)
        c["cxc_oficial"] = r2(xo)
        c["cxc_hielo"] = r2(xh)
        c["total_compras"] = r2(co + ch)
        c["cxc"] = r2(xo + xh)
        u1 = (c.get("ultima_oficial") or "").strip()
        u2 = (c.get("ultima_hielo") or "").strip()
        c["ultima_compra"] = max(u1, u2) if (u1 or u2) else None
        c["bidones_prestados"] = saldos[c["id"]]["BIDON20"]
        c["dispensadores_prestados"] = saldos[c["id"]]["DISPENSADOR"]
        s_list = sedes_map.get(int(c["id"]), [])
        c["sedes"] = s_list
        c["sedes_count"] = len(s_list)
        c["maps_link"] = build_google_maps_link(
            c.get("maps_url", ""), c.get("direccion", ""), c.get("zona", ""), c.get("nombre", ""),
        )
        c["consumo_resumen"] = ""
        c["semaforo_peor"] = ""

    # Resumen rápido de consumo por producto y peor semáforo para la lista de Clientes
    prod_nom_map = {cod: info.get("nombre", cod) for cod, info in productos_map(conn, solo_activos=False).items()}
    cons_cli: Dict[int, Dict[str, List[int]]] = defaultdict(lambda: defaultdict(list))
    ult_cli: Dict[int, str] = {}
    try:
        for rh in conn.execute(
            "SELECT cliente_id, producto, cantidad, fecha FROM hielo_ventas "
            "WHERE cliente_id IS NOT NULL AND COALESCE(anulada,0)=0 AND COALESCE(estado_entrega,'ENTREGADO')='ENTREGADO'"
        ):
            cid_h = int(rh["cliente_id"])
            cons_cli[cid_h][str(rh["producto"] or "")].append(int(rh["cantidad"] or 0))
            fh = str(rh["fecha"] or "")
            if fh > ult_cli.get(cid_h, ""):
                ult_cli[cid_h] = fh
    except sqlite3.OperationalError:
        pass
    try:
        for rv in conn.execute(
            "SELECT v.cliente_id, vi.producto, vi.cantidad, v.fecha FROM venta_items vi "
            "JOIN ventas v ON v.id=vi.venta_id WHERE v.cliente_id IS NOT NULL"
        ):
            cid_v = int(rv["cliente_id"])
            cons_cli[cid_v][str(rv["producto"] or "")].append(int(rv["cantidad"] or 0))
            fv = str(rv["fecha"] or "")
            if fv > ult_cli.get(cid_v, ""):
                ult_cli[cid_v] = fv
    except sqlite3.OperationalError:
        pass
    try:
        rad_all = prediction_engine.calcular_radar(conn)
        rad_sem: Dict[int, str] = {}
        prio_sem = {"ROJO": 3, "AMBAR": 2, "VERDE": 1}
        for rc in rad_all.get("clientes", []):
            cid_r = rc.get("cliente_id")
            if not cid_r:
                continue
            sem_r = str(rc.get("semaforo") or "").upper()
            if prio_sem.get(sem_r, 0) > prio_sem.get(rad_sem.get(int(cid_r), ""), 0):
                rad_sem[int(cid_r)] = sem_r
    except Exception:
        rad_sem = {}
    hoy_dt = date.today()
    for c in data:
        cid_c = int(c["id"])
        pmap = cons_cli.get(cid_c)
        if pmap:
            top_parts = []
            for pcod, qlist in sorted(pmap.items(), key=lambda kv: sum(kv[1]), reverse=True)[:2]:
                pnom = prod_nom_map.get(pcod, pcod).replace("Hielo bolsa ", "Hielo ").replace("Botella ", "")
                prom = sum(qlist) / len(qlist)
                top_parts.append(f"{pnom} ({prom:.1f}/ped.)")
            c["consumo_resumen"] = " · ".join(top_parts)
        sem = rad_sem.get(cid_c, "")
        if not sem and cid_c in ult_cli:
            try:
                dias_ult = (hoy_dt - parse_date(ult_cli[cid_c])).days
                freq_m = float(c.get("frecuencia_estimada_dias") or 0) or 15.0
                sem = "ROJO" if dias_ult >= freq_m else ("AMBAR" if dias_ult >= freq_m * 0.75 else "VERDE")
            except Exception:
                sem = ""
        c["semaforo_peor"] = sem
    return data


def _registrar_envase(conn, cliente_id, fecha, envase, tipo, cantidad, venta_id=None, obs=None):
    if cantidad <= 0:
        return
    if tipo == "PRESTAMO":
        disp = flota_disponible(conn, envase)
        if cantidad > disp["disponible"]:
            raise BusinessError(f"Flota insuficiente de {envase}: disponibles {disp['disponible']} de "
                                f"{disp['total']} (prestados {disp['prestado']}). Registre más flota en Activos.")
    else:
        saldo = saldo_envases(conn)[cliente_id][envase]
        if cantidad > saldo:
            raise BusinessError(f"El cliente solo tiene {saldo} {envase} en préstamo; no puede devolver {cantidad}.")
    conn.execute("INSERT INTO envases_mov(cliente_id,fecha,envase,tipo,cantidad,venta_id,observaciones) "
                 "VALUES (?,?,?,?,?,?,?)", (cliente_id, fecha, envase, tipo, cantidad, venta_id, obs))


def movimiento_envase(conn, data: Dict[str, Any]) -> None:
    parse_date(data["fecha"])
    _registrar_envase(conn, int(data["cliente_id"]), data["fecha"], data["envase"], data["tipo"],
                      int(data["cantidad"]), None, data.get("observaciones"))


def _precio_referencial_bono(conn, producto: str) -> float:
    """Precio normal unitario (inc. IGV) para valorización referencial de bonificaciones gratuitas."""
    try:
        return float(tarifa_detalle(conn, producto, 1)["precio"])
    except BusinessError:
        row = conn.execute("SELECT precio FROM tarifas WHERE producto=? ORDER BY min_qty ASC LIMIT 1",
                           (producto,)).fetchone()
        return float(row["precio"]) if row else 0.0


def _consolidar_bonificaciones_ubl(conn, items_raw: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Agrupa todas las bonificaciones comerciales en ítems propios consolidados para SUNAT UBL 2.1:
      - Cantidad exacta total por producto bonificado (ej. 1+2 = 3 unidades)
      - Tipo de afectación IGV Catálogo 07: '15' (Gravado - Retiro por bonificación / Op. Gratuita)
      - Tributo Catálogo 05: '9996' (GRA)
      - Valor referencial unitario normal (inc. IGV y Base Imponible) con importe a cobrar S/ 0.00
    """
    prods = productos_map(conn)
    acum: Dict[str, Dict[str, Any]] = {}
    for it in items_raw:
        bu = int(it.get("bonificacion_unidades") if it.get("bonificacion_unidades") is not None
                 else it.get("bono_unidades") or 0)
        if bu <= 0:
            continue
        bp = it.get("bonificacion_producto") or it.get("bono_producto") or it.get("producto") or ""
        if not bp:
            continue
        orig = it.get("nombre_prod") or it.get("nombre") or prods.get(it.get("producto", ""), {}).get("nombre", it.get("producto", ""))
        if bp not in acum:
            acum[bp] = {"producto": bp, "cantidad": 0, "origenes": []}
        acum[bp]["cantidad"] += bu
        acum[bp]["origenes"].append(f"+{bu} por {orig}")

    items_bono: List[Dict[str, Any]] = []
    tot_ref = 0.0
    for bp, d in acum.items():
        cant = int(d["cantidad"])
        v_unit = _precio_referencial_bono(conn, bp)
        v_base_unit = r2(v_unit / (1 + IGV_RATE))
        v_tot = r2(v_unit * cant)
        v_base_tot = r2(v_tot / (1 + IGV_RATE))
        tot_ref += v_tot
        items_bono.append({
            "producto": bp,
            "nombre_prod": prods.get(bp, {}).get("nombre", bp),
            "cantidad": cant,
            "detalle_origen": ", ".join(d["origenes"]),
            "tipo_afectacion_igv": "15",
            "glosa_afectacion": "Bonificación / Op. Gratuita (Art. 5 Reg. IGV)",
            "codigo_tributo": "9996",
            "nombre_tributo": "GRA",
            "tipo_precio_ubl": "02",
            "valor_ref_unit": r2(v_unit),
            "valor_ref_base_unit": v_base_unit,
            "valor_ref_total": v_tot,
            "valor_ref_base_total": v_base_tot,
            "igv_referencial": r2(v_tot - v_base_tot),
            "importe_cobrar": 0.00,
        })
    return {
        "items_bonificacion": items_bono,
        "total_op_gratuitas": r2(tot_ref),
        "base_op_gratuitas": r2(tot_ref / (1 + IGV_RATE)) if tot_ref else 0.0,
    }


def cotizar_venta(conn, v: VentaIn, estricto: bool = True) -> Dict[str, Any]:
    """Calcula precios por volumen, bonificaciones multi-producto, mínimos y recomendaciones comerciales sin grabar."""
    cfg = get_config(conn)
    prods = productos_map(conn)
    mins = minimos_por_producto(conn)
    qty_prod: Dict[str, int] = defaultdict(int)
    for it in v.items:
        if it.producto not in prods:
            raise BusinessError(f"Producto desconocido: {it.producto}")
        qty_prod[it.producto] += it.cantidad

    bonos_asignados = set()
    bonos_resumen: List[Dict[str, Any]] = []
    lineas = []
    alertas_min_prod: List[Dict[str, Any]] = []
    vistos_alerta = set()
    for it in v.items:
        bajo_min_prod = False
        min_req = mins.get(it.producto, 1)
        try:
            td = tarifa_detalle(conn, it.producto, qty_prod[it.producto])
            precio_lista, tramo = td["precio"], td["tramo"]
            precio = precio_lista
            if (it.producto == "ACC" or not prods[it.producto]["requiere_lote"]) and it.precio_manual:
                precio = float(it.precio_manual)
            bono_u, bono_p = 0, ""
            if td["bono_unidades"] > 0 and it.producto not in bonos_asignados:
                bono_u = td["bono_unidades"]
                bono_p = td["bono_producto"]
                bonos_asignados.add(it.producto)
                bono_nom = prods.get(bono_p, {}).get("nombre", bono_p)
                bonos_resumen.append({
                    "origen": it.producto, "unidades": bono_u, "producto": bono_p,
                    "nombre": bono_nom, "nombre_producto": bono_nom,
                })
        except BusinessError:
            if not prods[it.producto]["requiere_lote"] and it.precio_manual and float(it.precio_manual) > 0:
                precio_lista = float(it.precio_manual)
                precio = precio_lista
                tramo = "Precio manual"
                bono_u, bono_p = 0, ""
            else:
                q_tot = qty_prod[it.producto]
                row_min = conn.execute(
                    "SELECT * FROM tarifas WHERE producto=? ORDER BY min_qty ASC LIMIT 1",
                    (it.producto,),
                ).fetchone()
                if row_min and q_tot < int(row_min["min_qty"]):
                    min_req = int(row_min["min_qty"])
                    if estricto:
                        raise BusinessError(
                            f"{prods[it.producto]['nombre']} requiere un mínimo de {min_req} unidades "
                            f"según tarifario (ingresaste {q_tot})."
                        )
                    bajo_min_prod = True
                    precio_lista = float(row_min["precio"])
                    precio = precio_lista
                    tramo = f"Bajo mínimo (mín. {min_req})"
                    bono_u, bono_p = 0, ""
                    if it.producto not in vistos_alerta:
                        vistos_alerta.add(it.producto)
                        alertas_min_prod.append({
                            "producto": it.producto,
                            "nombre": prods[it.producto]["nombre"],
                            "qty_actual": q_tot,
                            "min_cantidad": min_req,
                            "faltan": min_req - q_tot,
                        })
                else:
                    raise
        lineas.append({
            "producto": it.producto, "nombre": prods[it.producto]["nombre"],
            "cantidad": it.cantidad, "lote_linea_id": it.lote_linea_id,
            "precio_lista": precio_lista, "precio_unit": precio, "tramo": tramo,
            "subtotal": r2(precio * it.cantidad), "descuento": 0.0,
            "bono_unidades": bono_u, "bono_producto": bono_p,
            "min_cantidad": min_req, "bajo_minimo_producto": bajo_min_prod,
        })
    descuento = 0.0
    modo_cli = (getattr(v, "modo_cliente", "") or "").strip().lower()
    es_varios_o_nuevo = modo_cli in ("varios", "nuevo") or bool(v.es_cliente_nuevo)
    cli_row_check = None
    if v.cliente_id and v.cliente_id > 0 and not es_varios_o_nuevo:
        cli_row_check = conn.execute("SELECT nombre, zona FROM clientes WHERE id=?", (v.cliente_id,)).fetchone()
        if cli_row_check and (cli_row_check["nombre"] or "").strip().lower() in NOMBRES_CLIENTES_VARIOS:
            es_varios_o_nuevo = True
    if v.aplicar_descuento and v.cliente_id and not es_varios_o_nuevo:
        fid = prediction_engine.estado_fidelizacion(conn, v.cliente_id, v.fecha)
        if not fid["aplica_descuento_fin_mes"]:
            raise BusinessError("El cliente no califica (o ya usó) el descuento de fin de mes.")
        objetivo = next((l for p in ("BID20R", "BID20C", "AGUA10") for l in lineas if l["producto"] == p), None)
        if not objetivo:
            raise BusinessError("El descuento de fidelización aplica sobre un bidón / botella.")
        descuento = min(cfg_float(cfg, "descuento_fidelidad_monto"), objetivo["precio_unit"])
        objetivo["descuento"] = r2(descuento)
        objetivo["subtotal"] = r2(objetivo["subtotal"] - descuento)
    total = r2(sum(l["subtotal"] for l in lineas))
    ubl_bonos = _consolidar_bonificaciones_ubl(conn, lineas)
    # Distrito efectivo: explícito o zona del cliente registrado
    distrito_eff = (v.distrito or "").strip()
    if not distrito_eff and cli_row_check and cli_row_check["zona"]:
        distrito_eff = cli_row_check["zona"]
    elif not distrito_eff and modo_cli in ("varios", "nuevo"):
        distrito_eff = "Ancón"
    recs = recomendar_compra_cotizacion(
        conn, lineas, total, distrito=distrito_eff, es_recojo_planta=bool(v.es_recojo_planta)
    )
    return {
        "lineas": lineas, "bonificaciones": bonos_resumen, "descuento": r2(descuento),
        "minimos_producto": mins,
        "cumple_minimos_producto": len(alertas_min_prod) == 0,
        "alertas_minimo_producto": alertas_min_prod,
        "evaluacion_distrito": recs["evaluacion_distrito"],
        "recomendaciones": recs,
        **ubl_bonos, **desglose_igv(total),
    }


def _siguiente_numero(conn, serie: str) -> int:
    return (conn.execute("SELECT COALESCE(MAX(numero),0) FROM ventas WHERE serie=?", (serie,)).fetchone()[0] or 0) + 1


def crear_venta(conn, v: VentaIn) -> int:
    cfg = get_config(conn)
    prods = productos_map(conn)
    parse_date(v.fecha)
    modo_cli = (getattr(v, "modo_cliente", "") or "").strip().lower()
    if modo_cli == "varios" or v.cliente_id == -1:
        v.cliente_id = obtener_o_crear_clientes_varios(conn)
        v.es_cliente_nuevo = False
    elif modo_cli == "nuevo" or v.es_cliente_nuevo:
        p_nom = (v.prospecto_nombre or "").strip()
        if not p_nom:
            raise BusinessError("Ingrese el nombre / razón social del cliente nuevo.")
        p_doc_num = (v.prospecto_doc_num or "").strip()
        p_doc_tipo = (v.prospecto_doc_tipo or "1").strip() or "1"
        if v.tipo_doc == "01":
            if len(p_doc_num) != 11 or not p_doc_num.isdigit():
                raise BusinessError("La Factura (01) exige un RUC de 11 dígitos.")
            p_doc_tipo = "6"
        v.cliente_id = asegurar_cliente_desde_venta(
            conn,
            nombre=p_nom,
            doc_tipo=p_doc_tipo,
            doc_num=p_doc_num,
            telefono=v.prospecto_telefono or "",
            direccion=v.prospecto_direccion or "",
            zona=(v.distrito or "Ancón").strip() or "Ancón",
            maps_url=getattr(v, "prospecto_maps_url", "") or "",
            comentario="Auto-guardado desde Ventas",
        )
        v.es_cliente_nuevo = False
    cli = conn.execute("SELECT * FROM clientes WHERE id=?", (v.cliente_id,)).fetchone()
    if not cli:
        raise BusinessError("Seleccione un cliente válido.")
    if v.tipo_doc not in ("01", "03"):
        raise BusinessError("Tipo de comprobante inválido (01 Factura / 03 Boleta).")
    if v.tipo_doc == "01" and (cli["doc_tipo"] != "6" or len(cli["doc_num"] or "") != 11):
        raise BusinessError("La Factura (01) exige cliente con RUC de 11 dígitos. Use Boleta (03) o actualice el cliente.")
    if v.medio_pago not in MEDIOS_PAGO_VENTA and v.medio_pago != "YAPE_PLIN":
        raise BusinessError("Medio de pago inválido.")
    if not v.items:
        raise BusinessError("Agregue al menos un producto.")

    cot = cotizar_venta(conn, v, estricto=False)
    if v.tipo_doc == "03" and cot["total"] >= UMBRAL_BOLETA_DNI and cli["doc_tipo"] not in ("1", "4", "6"):
        raise BusinessError(f"Boletas ≥ S/ {UMBRAL_BOLETA_DNI:.0f} deben identificar al adquirente (DNI/CE/RUC).")

    # Validación de lotes (bloqueo sanitario) y stock
    uso_linea: Dict[int, int] = defaultdict(int)
    for ln in cot["lineas"]:
        pinfo = prods[ln["producto"]]
        exige_lote = bool(pinfo["requiere_lote"]) and pinfo.get("origen_producto", "PRODUCIDO") == "PRODUCIDO"
        if exige_lote:
            if not ln["lote_linea_id"]:
                raise BusinessError(f"Seleccione el Código de Lote para {pinfo['nombre']}.")
            row = conn.execute("SELECT ll.*, l.codigo, l.estado, l.fecha_vencimiento, l.motivo_bloqueo "
                               "FROM lote_lineas ll JOIN lotes l ON l.id=ll.lote_id WHERE ll.id=?",
                               (ln["lote_linea_id"],)).fetchone()
            if not row or row["producto"] != ln["producto"]:
                raise BusinessError("El lote seleccionado no corresponde a la presentación.")
            if row["estado"] != "LIBERADO":
                raise BusinessError(f"🔴 BLOQUEO SANITARIO: el lote {row['codigo']} está en {row['estado']} "
                                    f"({row['motivo_bloqueo'] or 'sin monitoreo aprobado'}). No puede venderse.")
            if row["fecha_vencimiento"] < v.fecha:
                raise BusinessError(f"El lote {row['codigo']} está vencido ({row['fecha_vencimiento']}).")
            uso_linea[row["id"]] += ln["cantidad"]
            disp = row["cantidad"] - row["vendido"]
            if uso_linea[row["id"]] > disp:
                raise BusinessError(f"El lote {row['codigo']} solo tiene {disp} unidades disponibles.")
            ln["costo_unit"] = row["costo_unit"]
        elif ln["producto"] in VENTA_DIRECTA_ITEM:
            it = item_por_codigo(conn, VENTA_DIRECTA_ITEM[ln["producto"]])
            if it["stock"] < ln["cantidad"]:
                raise BusinessError(f"Stock insuficiente de {it['nombre']} ({it['stock']:g}).")
            ln["costo_unit"] = it["costo_promedio"]
        else:
            ln["costo_unit"] = 0.0

    serie = cfg["serie_factura"] if v.tipo_doc == "01" else cfg["serie_boleta"]
    numero = _siguiente_numero(conn, serie)
    if v.medio_pago == "CREDITO":
        pagado = float(v.monto_pagado or 0)
    else:
        pagado = float(v.monto_pagado) if v.monto_pagado is not None else cot["total"]
    pagado = r2(max(0.0, min(pagado, cot["total"])))
    estado = "PAGADO" if pagado >= cot["total"] - 0.005 else ("PENDIENTE" if pagado == 0 else "PARCIAL")
    costo_total = r2(sum(l["costo_unit"] * l["cantidad"] for l in cot["lineas"]))
    venta_id = conn.execute(
        "INSERT INTO ventas(fecha,tipo_doc,serie,numero,cliente_id,base,igv,total,medio_pago,pagado,estado_pago,"
        "descuento_fidelidad,descuento_monto,costo_total,observaciones) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (v.fecha, v.tipo_doc, serie, numero, v.cliente_id, cot["base"], cot["igv"], cot["total"], v.medio_pago,
         pagado, estado, int(cot["descuento"] > 0), cot["descuento"], costo_total, v.observaciones)).lastrowid
    for ln in cot["lineas"]:
        conn.execute(
            "INSERT INTO venta_items(venta_id,producto,lote_linea_id,cantidad,precio_lista,precio_unit,"
            "subtotal,costo_unit,bonificacion_unidades,bonificacion_producto) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (venta_id, ln["producto"], ln["lote_linea_id"], ln["cantidad"], ln["precio_lista"],
             ln["precio_unit"], ln["subtotal"], ln["costo_unit"], ln["bono_unidades"], ln["bono_producto"]))
        if ln["lote_linea_id"] and prods[ln["producto"]]["requiere_lote"] and prods[ln["producto"]].get("origen_producto", "PRODUCIDO") == "PRODUCIDO":
            conn.execute("UPDATE lote_lineas SET vendido = vendido + ? WHERE id=?", (ln["cantidad"], ln["lote_linea_id"]))
        elif ln["producto"] in VENTA_DIRECTA_ITEM:
            inv_salida(conn, VENTA_DIRECTA_ITEM[ln["producto"]], v.fecha, ln["cantidad"], "VENTA",
                       f"{serie}-{numero:08d}", venta_id=venta_id)
        elif prods[ln["producto"]].get("origen_producto") in ("MAQUILA", "REVENTA") and not prods[ln["producto"]]["requiere_lote"]:
            row_stk = conn.execute("SELECT stock_actual FROM productos WHERE codigo=?", (ln["producto"],)).fetchone()
            stk_act = float(row_stk["stock_actual"] or 0.0) if row_stk else 0.0
            if stk_act > 0:
                nuevo_stk = round(max(0.0, stk_act - float(ln["cantidad"])), 2)
                conn.execute("UPDATE productos SET stock_actual=? WHERE codigo=?", (nuevo_stk, ln["producto"]))
                conn.execute(
                    "INSERT INTO producto_stock_mov(fecha, producto_codigo, tipo, cantidad, saldo_resultante, referencia, notas) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (v.fecha[:10], ln["producto"], "SALIDA", float(ln["cantidad"]), nuevo_stk, f"{serie}-{numero:08d}", "Venta oficial (Maquila/Reventa)"),
                )
        # Consumo automático de insumos/empaques según receta BOM para productos sin lote (Hielo, Filtros, futuros)
        es_por_lote = bool(
            ln["lote_linea_id"]
            and prods[ln["producto"]]["requiere_lote"]
            and prods[ln["producto"]].get("origen_producto", "PRODUCIDO") == "PRODUCIDO"
        )
        if not es_por_lote and ln["producto"] not in VENTA_DIRECTA_ITEM:
            bom_ln = bom_de_producto(conn, ln["producto"])
            if bom_ln:
                total_unid = int(ln["cantidad"]) + max(0, int(ln.get("bono_unidades") or 0))
                for item_cod, qty_por_u in bom_ln:
                    qty_cons = round(total_unid * float(qty_por_u or 0.0), 4)
                    if qty_cons > 0:
                        try:
                            inv_salida(
                                conn, item_cod, v.fecha, qty_cons, "CONSUMO_VENTA",
                                f"{serie}-{numero:08d} ({ln['producto']})",
                                venta_id=venta_id, permitir_negativo=True,
                            )
                        except BusinessError:
                            pass
    if pagado > 0:
        conn.execute("INSERT INTO cobros(venta_id,fecha,monto,medio,nro_operacion) VALUES (?,?,?,?,?)",
                     (venta_id, v.fecha, pagado, v.medio_pago if v.medio_pago != "CREDITO" else "EFECTIVO",
                      v.nro_operacion))
    ref = f"{serie}-{numero:08d}"
    _registrar_envase(conn, v.cliente_id, v.fecha, "BIDON20", "PRESTAMO", v.bidones_prestados, venta_id, ref)
    _registrar_envase(conn, v.cliente_id, v.fecha, "BIDON20", "DEVOLUCION", v.bidones_devueltos, venta_id, ref)
    _registrar_envase(conn, v.cliente_id, v.fecha, "DISPENSADOR", "PRESTAMO", v.dispensadores_prestados, venta_id, ref)
    _registrar_envase(conn, v.cliente_id, v.fecha, "DISPENSADOR", "DEVOLUCION", v.dispensadores_devueltos, venta_id, ref)
    return venta_id


def anular_venta(conn, venta_id: int) -> None:
    v = conn.execute("SELECT * FROM ventas WHERE id=?", (venta_id,)).fetchone()
    if not v:
        raise BusinessError("Venta no encontrada.")
    conn.execute("UPDATE cotizaciones SET estado='PENDIENTE', venta_id=NULL WHERE venta_id=?", (venta_id,))
    prods = productos_map(conn)
    for it in rows(conn.execute("SELECT * FROM venta_items WHERE venta_id=?", (venta_id,))):
        if it["lote_linea_id"] and prods.get(it["producto"], {}).get("requiere_lote"):
            conn.execute("UPDATE lote_lineas SET vendido = MAX(0, vendido - ?) WHERE id=?",
                         (it["cantidad"], it["lote_linea_id"]))
    for m in rows(conn.execute("SELECT * FROM movimientos_inv WHERE venta_id=?", (venta_id,))):
        conn.execute("UPDATE items SET stock = stock - ? WHERE id=?", (m["cantidad"], m["item_id"]))
    conn.execute("DELETE FROM movimientos_inv WHERE venta_id=?", (venta_id,))
    conn.execute("DELETE FROM ventas WHERE id=?", (venta_id,))


def actualizar_venta(conn, venta_id: int, v: VentaIn) -> int:
    actual = conn.execute("SELECT * FROM ventas WHERE id=?", (venta_id,)).fetchone()
    if not actual:
        raise BusinessError("Venta no encontrada.")
    cot_ids = [r[0] for r in conn.execute("SELECT id FROM cotizaciones WHERE venta_id=?", (venta_id,))]
    mismo_tipo = actual["tipo_doc"] == v.tipo_doc
    serie, numero = actual["serie"], actual["numero"]
    anular_venta(conn, venta_id)
    nuevo_id = crear_venta(conn, v)
    if mismo_tipo:
        conn.execute("UPDATE ventas SET serie=?, numero=? WHERE id=?", (serie, numero, nuevo_id))
    for cid in cot_ids:
        conn.execute("UPDATE cotizaciones SET estado='CONVERTIDA', venta_id=? WHERE id=?", (nuevo_id, cid))
    return nuevo_id


def eliminar_cliente(conn, cliente_id: int) -> str:
    cli = conn.execute("SELECT * FROM clientes WHERE id=?", (cliente_id,)).fetchone()
    if not cli:
        raise BusinessError("Cliente no encontrado.")
    tiene_hist = (
        conn.execute("SELECT COUNT(*) FROM ventas WHERE cliente_id=?", (cliente_id,)).fetchone()[0] > 0
        or conn.execute("SELECT COUNT(*) FROM envases_mov WHERE cliente_id=?", (cliente_id,)).fetchone()[0] > 0
    )
    if tiene_hist:
        conn.execute("UPDATE clientes SET activo=0 WHERE id=?", (cliente_id,))
        return "desactivado"
    # Preservar cotizaciones previas convirtiendo sus datos a snapshot de prospecto
    conn.execute(
        "UPDATE cotizaciones SET "
        "prospecto_nombre=COALESCE(NULLIF(prospecto_nombre, ''), ?), "
        "prospecto_doc_tipo=COALESCE(NULLIF(prospecto_doc_tipo, ''), ?), "
        "prospecto_doc_num=COALESCE(NULLIF(prospecto_doc_num, ''), ?), "
        "prospecto_telefono=COALESCE(NULLIF(prospecto_telefono, ''), ?), "
        "prospecto_direccion=COALESCE(NULLIF(prospecto_direccion, ''), ?), "
        "distrito=COALESCE(NULLIF(distrito, ''), ?), "
        "cliente_id=NULL "
        "WHERE cliente_id=?",
        (
            cli["nombre"] or "", cli["doc_tipo"] or "1", cli["doc_num"] or "",
            cli["telefono"] or "", cli["direccion"] or "", cli["zona"] or "",
            cliente_id,
        ),
    )
    conn.execute("DELETE FROM clientes WHERE id=?", (cliente_id,))
    return "eliminado"


def ficha_cliente(conn, cliente_id: int) -> Dict[str, Any]:
    cli = conn.execute("SELECT * FROM clientes WHERE id=?", (cliente_id,)).fetchone()
    if not cli:
        raise BusinessError("Cliente no encontrado.")
    c = dict(cli)
    saldos = saldo_envases(conn)[cliente_id]
    c["bidones_prestados"] = saldos["BIDON20"]
    c["dispensadores_prestados"] = saldos["DISPENSADOR"]
    ventas_cli = rows(conn.execute(
        "SELECT * FROM ventas WHERE cliente_id=? ORDER BY fecha DESC, id DESC", (cliente_id,)
    ))
    items_map = defaultdict(list)
    for it in rows(conn.execute(
        "SELECT vi.*, l.codigo AS lote FROM venta_items vi LEFT JOIN lote_lineas ll ON ll.id=vi.lote_linea_id "
        "LEFT JOIN lotes l ON l.id=ll.lote_id"
    )):
        items_map[it["venta_id"]].append(it)
    for vt in ventas_cli:
        vt["items"] = items_map.get(vt["id"], [])
        vt["comprobante"] = f"{vt['serie']}-{int(vt['numero']):08d}"
    envases = rows(conn.execute(
        "SELECT * FROM envases_mov WHERE cliente_id=? ORDER BY fecha DESC, id DESC", (cliente_id,)
    ))
    cxc = r2(sum((x["total"] - x["pagado"]) for x in ventas_cli))
    total_comprado = r2(sum(x["total"] for x in ventas_cli))
    try:
        ventas_hielo = rows(conn.execute(
            "SELECT * FROM hielo_ventas "
            "WHERE cliente_id=? OR LOWER(TRIM(cliente_nombre))=LOWER(TRIM(?)) "
            "ORDER BY fecha DESC, id DESC LIMIT 100",
            (cliente_id, c["nombre"] or ""),
        ))
    except sqlite3.OperationalError:
        ventas_hielo = []
    total_hielo = r2(sum(
        float(x.get("total") or 0) for x in ventas_hielo
        if not x.get("anulada") and (x.get("estado_entrega") or "ENTREGADO").upper() == "ENTREGADO"
    ))
    bolsas_hielo = sum(
        int(x.get("cantidad") or 0) for x in ventas_hielo
        if not x.get("anulada") and (x.get("estado_entrega") or "ENTREGADO").upper() == "ENTREGADO"
    )
    prog_hielo = [
        x for x in ventas_hielo
        if not x.get("anulada") and (x.get("estado_entrega") or "ENTREGADO").upper() == "PROGRAMADO"
    ]
    for vh in ventas_hielo:
        vh["maps_link"] = build_google_maps_link(
            vh.get("ubicacion_maps", ""), "", vh.get("distrito", ""),
            vh.get("cliente_nombre", ""), vh.get("sede_nombre", ""),
        )
    sedes = listar_sedes_cliente(conn, cliente_id)
    c["maps_link"] = build_google_maps_link(
        c.get("maps_url", ""), c.get("direccion", ""), c.get("zona", ""), c.get("nombre", ""),
    )
    fidelizacion = prediction_engine.estado_fidelizacion(conn, cliente_id)
    radar = prediction_engine.calcular_radar(conn)
    radar_items = [x for x in radar["clientes"] if x.get("cliente_id") == cliente_id]
    pred = radar_items[0] if radar_items else None

    # Control interno de consumo por producto (por pedido y por mes) + semáforo de reposición
    hoy_dt = date.today()
    prods_info = productos_map(conn, solo_activos=False)
    rad_by_prod = {str(ri.get("producto") or ""): ri for ri in radar_items}
    freq_manual = float(c.get("frecuencia_estimada_dias") or 0) or None
    agg_prod: Dict[str, Dict[str, Any]] = {}
    agg_mes: Dict[str, Dict[str, Any]] = {}

    def _add_consumo(cod: str, fecha_s: str, qty: int, monto_s: float) -> None:
        if not cod or qty <= 0:
            return
        fs = str(fecha_s or "")[:10]
        if len(fs) != 10:
            return
        ent = agg_prod.setdefault(cod, {
            "codigo": cod,
            "nombre": prods_info.get(cod, {}).get("nombre", cod),
            "pedidos": 0,
            "unidades_total": 0,
            "total_soles": 0.0,
            "fechas": [],
        })
        ent["pedidos"] += 1
        ent["unidades_total"] += int(qty)
        ent["total_soles"] = r2(ent["total_soles"] + float(monto_s or 0.0))
        ent["fechas"].append(fs)
        ym = fs[:7]
        ment = agg_mes.setdefault(ym, {"periodo": ym, "pedidos": 0, "unidades": 0, "total_soles": 0.0, "prods": defaultdict(int)})
        ment["pedidos"] += 1
        ment["unidades"] += int(qty)
        ment["total_soles"] = r2(ment["total_soles"] + float(monto_s or 0.0))
        ment["prods"][cod] += int(qty)

    for vh in ventas_hielo:
        if not vh.get("anulada") and (vh.get("estado_entrega") or "ENTREGADO").upper() == "ENTREGADO":
            _add_consumo(str(vh.get("producto") or ""), str(vh.get("fecha") or ""), int(vh.get("cantidad") or 0), float(vh.get("total") or 0.0))
    for vt in ventas_cli:
        for it in vt.get("items", []):
            if float(it.get("subtotal") or 0.0) <= 0 and float(it.get("bono_unidades") or 0.0) > 0:
                continue
            _add_consumo(str(it.get("producto") or ""), str(vt.get("fecha") or ""), int(it.get("cantidad") or 0), float(it.get("subtotal") or 0.0))

    consumo_por_producto: List[Dict[str, Any]] = []
    for cod, d in sorted(agg_prod.items(), key=lambda kv: kv[1]["total_soles"], reverse=True):
        fechas_unq = sorted(set(d["fechas"]))
        f_prim = parse_date(fechas_unq[0])
        f_ult = parse_date(fechas_unq[-1])
        dias_sin = max(0, (hoy_dt - f_ult).days)
        meses_act = max(1, (hoy_dt.year - f_prim.year) * 12 + (hoy_dt.month - f_prim.month) + 1)
        freq_real = None
        if len(fechas_unq) >= 2:
            gaps = [(parse_date(fechas_unq[i]) - parse_date(fechas_unq[i - 1])).days for i in range(1, len(fechas_unq))]
            gaps_pos = [g for g in gaps if g > 0]
            if gaps_pos:
                freq_real = round(sum(gaps_pos) / len(gaps_pos), 1)
        freq_obj = freq_manual or freq_real or 15.0
        ri = rad_by_prod.get(cod)
        if ri and ri.get("semaforo"):
            sem = str(ri["semaforo"]).upper()
            dias_rest = ri.get("dias_restantes")
            wa_url_p = ri.get("whatsapp_url") or ""
        else:
            if dias_sin >= freq_obj:
                sem = "ROJO"
            elif dias_sin >= freq_obj * 0.75:
                sem = "AMBAR"
            else:
                sem = "VERDE"
            dias_rest = int(round(freq_obj - dias_sin))
            wa_url_p = ""
        consumo_por_producto.append({
            "codigo": cod,
            "nombre": d["nombre"],
            "pedidos": d["pedidos"],
            "unidades_total": d["unidades_total"],
            "prom_por_pedido": round(d["unidades_total"] / max(1, d["pedidos"]), 1),
            "meses_activos": meses_act,
            "prom_mensual": round(d["unidades_total"] / meses_act, 1),
            "total_soles": d["total_soles"],
            "ultima_fecha": fechas_unq[-1],
            "dias_sin_comprar": dias_sin,
            "frecuencia_real_dias": freq_real,
            "frecuencia_objetivo_dias": round(freq_obj, 1),
            "dias_restantes": dias_rest,
            "semaforo": sem,
            "whatsapp_url": wa_url_p,
        })

    consumo_mensual: List[Dict[str, Any]] = []
    for ym in sorted(agg_mes.keys(), reverse=True)[:6]:
        mm = agg_mes[ym]
        det_p = ", ".join(
            f"{qty}× {prods_info.get(pcod, {}).get('nombre', pcod)}"
            for pcod, qty in sorted(mm["prods"].items(), key=lambda kv: kv[1], reverse=True)
        )
        consumo_mensual.append({
            "periodo": ym,
            "pedidos": mm["pedidos"],
            "unidades": mm["unidades"],
            "total_soles": mm["total_soles"],
            "detalle_productos": det_p,
        })

    return {
        "cliente": c, "sedes": sedes, "ventas": ventas_cli, "ventas_hielo": ventas_hielo,
        "total_hielo": total_hielo, "bolsas_hielo": bolsas_hielo,
        "programados_hielo_count": len(prog_hielo),
        "programados_hielo_bolsas": sum(int(x.get("cantidad") or 0) for x in prog_hielo),
        "envases": envases, "cxc": cxc, "total_comprado": total_comprado,
        "fidelizacion": fidelizacion, "radar": pred, "radar_items": radar_items,
        "consumo_por_producto": consumo_por_producto,
        "consumo_mensual": consumo_mensual,
    }


def registrar_cobro(conn, venta_id: int, fecha: str, monto: float, medio: str, nro_operacion: str = "") -> None:
    v = conn.execute("SELECT * FROM ventas WHERE id=?", (venta_id,)).fetchone()
    if not v:
        raise BusinessError("Venta no encontrada.")
    parse_date(fecha)
    saldo = r2(v["total"] - v["pagado"])
    if monto <= 0 or monto > saldo + 0.005:
        raise BusinessError(f"Monto inválido. Saldo pendiente: S/ {saldo:,.2f}")
    conn.execute("INSERT INTO cobros(venta_id,fecha,monto,medio,nro_operacion) VALUES (?,?,?,?,?)",
                 (venta_id, fecha, monto, medio, nro_operacion))
    pagado = r2(v["pagado"] + monto)
    estado = "PAGADO" if pagado >= v["total"] - 0.005 else "PARCIAL"
    conn.execute("UPDATE ventas SET pagado=?, estado_pago=? WHERE id=?", (pagado, estado, venta_id))


def ventas_listado(conn, d1: Optional[str] = None, d2: Optional[str] = None, limit: int = 300) -> List[Dict]:
    q = ("SELECT v.*, c.nombre AS cliente, c.doc_num, c.zona FROM ventas v JOIN clientes c ON c.id=v.cliente_id "
         "WHERE 1=1")
    p: List[Any] = []
    if d1:
        q += " AND v.fecha >= ?"; p.append(d1)
    if d2:
        q += " AND v.fecha <= ?"; p.append(d2)
    q += " ORDER BY v.fecha DESC, v.id DESC LIMIT ?"
    p.append(limit)
    data = rows(conn.execute(q, p))
    items = defaultdict(list)
    for it in rows(conn.execute("SELECT vi.*, l.codigo AS lote FROM venta_items vi LEFT JOIN lote_lineas ll "
                                "ON ll.id=vi.lote_linea_id LEFT JOIN lotes l ON l.id=ll.lote_id")):
        items[it["venta_id"]].append(it)
    env_map: Dict[int, Dict[str, int]] = defaultdict(lambda: {
        "bidones_prestados": 0, "bidones_devueltos": 0,
        "dispensadores_prestados": 0, "dispensadores_devueltos": 0,
    })
    for ev in conn.execute(
        "SELECT venta_id, envase, tipo, SUM(cantidad) AS qty FROM envases_mov "
        "WHERE venta_id IS NOT NULL GROUP BY venta_id, envase, tipo"
    ):
        vid = int(ev["venta_id"])
        qty = int(ev["qty"] or 0)
        if ev["envase"] == "BIDON20" and ev["tipo"] == "PRESTAMO":
            env_map[vid]["bidones_prestados"] = qty
        elif ev["envase"] == "BIDON20" and ev["tipo"] == "DEVOLUCION":
            env_map[vid]["bidones_devueltos"] = qty
        elif ev["envase"] == "DISPENSADOR" and ev["tipo"] == "PRESTAMO":
            env_map[vid]["dispensadores_prestados"] = qty
        elif ev["envase"] == "DISPENSADOR" and ev["tipo"] == "DEVOLUCION":
            env_map[vid]["dispensadores_devueltos"] = qty
    for v in data:
        v["items"] = items.get(v["id"], [])
        v["comprobante"] = f"{v['serie']}-{v['numero']:08d}"
        v.update(env_map[v["id"]])
    return data


# =============================================================================
# MÓDULO 5: COMPRAS, GASTOS Y CAPITAL
# =============================================================================
def calcular_compra(cfg: Dict, d: Dict[str, Any]) -> Dict[str, Any]:
    tipo = d.get("tipo_doc")
    if tipo not in TIPOS_DOC_COMPRA:
        raise BusinessError("Tipo de documento inválido.")
    cat_raw = d.get("categoria")
    cat = CATEGORIAS_GASTO_ALIAS.get(cat_raw, cat_raw)
    if cat not in CATEGORIAS_GASTO:
        raise BusinessError("Categoría de gasto inválida.")
    grupo, cuenta = CATEGORIAS_GASTO[cat]
    if grupo == "ACTIVO" and d.get("categoria_activo") in CATEGORIAS_ACTIVO:
        cuenta = CATEGORIAS_ACTIVO[d["categoria_activo"]][2]
    moneda = d.get("moneda") or "PEN"
    tc = float(d.get("tipo_cambio") or (cfg_float(cfg, "tipo_cambio") if moneda == "USD" else 1)) if moneda == "USD" else 1.0
    total_orig = float(d.get("total") or 0)
    if total_orig <= 0:
        raise BusinessError("El importe total debe ser mayor a cero.")
    total = r2(total_orig * tc)
    afecto = str(d.get("afecto_igv", "1")) in ("1", "true", "True", "on")
    if TIPOS_DOC_COMPRA[tipo]["igv"] and afecto:
        base = r2(total / (1 + IGV_RATE))
        igv = r2(total - base)
        no_grav = 0.0
    else:
        base, igv, no_grav = (0.0, 0.0, total) if TIPOS_DOC_COMPRA[tipo]["registro_compras"] else (total, 0.0, 0.0)
    if tipo == "01" and len((d.get("prov_doc_num") or "").strip()) != 11:
        raise BusinessError("La Factura (01) requiere RUC del proveedor (11 dígitos).")

    retencion = r2(total * TASA_RETENCION_4TA) if tipo == "02" and total > UMBRAL_RETENCION_4TA else 0.0
    imp_1683 = r2(total * TASA_1RA_CATEGORIA) if tipo == "1683" else 0.0
    medio = d.get("medio_pago") or "EFECTIVO"
    banc_req = total >= UMBRAL_BANCARIZACION_PEN or (moneda == "USD" and total_orig >= UMBRAL_BANCARIZACION_USD)
    bancarizado = medio in MEDIOS_BANCARIZADOS
    cumple = str(d.get("cumple_requisitos", "1")) in ("1", "true", "True", "on")
    nro_op = (d.get("nro_operacion") or "").strip()
    constancia = (d.get("constancia") or "").strip()

    obs: List[str] = []
    cf = igv
    trat = "DEDUCIBLE"
    if grupo == "NO_DEDUCIBLE":
        trat, cf = "NO_DEDUCIBLE", 0.0
        obs.append("Gasto sin sustento tributario: reparo (adición en DJ anual)")
    if tipo == "00":
        trat, cf = "NO_DEDUCIBLE", 0.0
        obs.append("Recibo interno / sin comprobante SUNAT: reparo (adición en DJ anual)")
    if banc_req and not bancarizado:
        trat, cf = "NO_DEDUCIBLE", 0.0
        obs.append("Ley 28194: pago ≥ S/ 2,000 / US$ 500 sin medio de pago → sin crédito fiscal ni deducción")
    elif banc_req and not nro_op:
        trat, cf = "NO_DEDUCIBLE", 0.0
        obs.append("Falta N° de operación / voucher que sustente la bancarización")
    if tipo == "1683" and not constancia:
        trat = "NO_DEDUCIBLE"
        obs.append("Falta constancia FV 1683 (pago del 5% por el arrendador PN)")
    if tipo in ("PLA", "TAS", "14", "1683") and not cumple:
        obs.append("Sin contrato / uso no vinculado al negocio")
    if not cumple:
        trat, cf = "NO_DEDUCIBLE", 0.0
        if "Sin contrato / uso no vinculado al negocio" not in obs:
            obs.append("No cumple requisitos (causalidad / comprobante)")
    if tipo == "03" and trat == "DEDUCIBLE":
        trat = "LIMITADO_6PCT"
        obs.append("Boleta: sin crédito fiscal; deducible hasta 6% de compras con factura (Art. 37 LIR)")
    if retencion:
        obs.append(f"Retención 4ta categoría 8%: S/ {retencion:,.2f} (declarar en PDT 621)")
    costo = r2((base + no_grav) + (igv - cf))
    return {
        "tipo_doc": tipo, "categoria": cat, "grupo": grupo, "cuenta_pcge": cuenta, "moneda": moneda,
        "tipo_cambio": tc, "base": base, "igv": igv, "no_gravado": no_grav, "total": total,
        "retencion": retencion, "impuesto_1683": imp_1683, "medio_pago": medio,
        "bancarizacion_requerida": int(banc_req), "bancarizado": int(bancarizado),
        "cumple_requisitos": int(cumple), "credito_fiscal": r2(cf), "costo_contable": costo,
        "tratamiento_renta": trat, "motivo_observacion": "; ".join(obs), "nro_operacion": nro_op,
        "constancia": constancia,
    }


def crear_compra(conn, d: Dict[str, Any]) -> int:
    cfg = get_config(conn)
    parse_date(d.get("fecha"))
    c = calcular_compra(cfg, d)
    item_id = int(d["item_id"]) if d.get("item_id") else None
    qty = float(d.get("item_cantidad") or 0)
    if c["grupo"] == "INVENTARIO" and (not item_id or qty <= 0):
        raise BusinessError("Para compras de inventario seleccione el insumo y la cantidad recibida.")
    fase_c = (d.get("periodo_contable") or "OPERATIVO").strip().upper()
    if fase_c not in ("PREOPERATIVO", "OPERATIVO"):
        fase_c = "OPERATIVO"
    cid = conn.execute(
        "INSERT INTO compras(fecha,tipo_doc,serie,numero,prov_doc_tipo,prov_doc_num,prov_nombre,categoria,grupo,"
        "cuenta_pcge,descripcion,moneda,tipo_cambio,base,igv,no_gravado,total,retencion,impuesto_1683,constancia,"
        "medio_pago,nro_operacion,bancarizacion_requerida,bancarizado,cumple_requisitos,credito_fiscal,"
        "costo_contable,tratamiento_renta,motivo_observacion,periodo_contable,item_id,item_cantidad) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (d["fecha"], c["tipo_doc"], d.get("serie"), d.get("numero"), d.get("prov_doc_tipo") or "6",
         d.get("prov_doc_num"), d.get("prov_nombre"), c["categoria"], c["grupo"], c["cuenta_pcge"],
         d.get("descripcion"), c["moneda"], c["tipo_cambio"], c["base"], c["igv"], c["no_gravado"], c["total"],
         c["retencion"], c["impuesto_1683"], c["constancia"], c["medio_pago"], c["nro_operacion"],
         c["bancarizacion_requerida"], c["bancarizado"], c["cumple_requisitos"], c["credito_fiscal"],
         c["costo_contable"], c["tratamiento_renta"], c["motivo_observacion"], fase_c, item_id, qty or None)).lastrowid
    if c["grupo"] == "INVENTARIO":
        inv_ingreso(conn, item_id, d["fecha"], qty, c["costo_contable"] / qty,
                    f"Compra {d.get('serie') or ''}-{d.get('numero') or ''}", compra_id=cid)
        mv_id_c = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        it_row = conn.execute("SELECT codigo FROM items WHERE id=?", (item_id,)).fetchone()
        if it_row and conn.execute("SELECT 1 FROM hielo_insumos WHERE codigo=?", (it_row["codigo"],)).fetchone():
            him_id_c = int(conn.execute(
                "INSERT INTO hielo_insumos_mov(fecha, insumo_codigo, tipo, cantidad, venta_id, costo_total, notas, creado_por) "
                "VALUES (?,?, 'COMPRA', ?, NULL, ?, ?, 'compras')",
                (d["fecha"][:10], it_row["codigo"], qty, r2(c["costo_contable"]), f"Compra #{cid}"),
            ).lastrowid)
            conn.execute("UPDATE movimientos_inv SET hielo_insumo_mov_id=? WHERE id=?", (him_id_c, int(mv_id_c)))
            _recalcular_stock_item_unificado(conn, it_row["codigo"])
    if c["grupo"] == "ACTIVO":
        cat_act_def = ("VEHICULO" if "Vehículos" in c["categoria"]
                       else ("MOBILIARIO" if "Muebles" in c["categoria"] else "MAQUINARIA"))
        cat = d.get("categoria_activo") or cat_act_def
        if cat not in CATEGORIAS_ACTIVO:
            raise BusinessError("Categoría de activo inválida.")
        tasa = d.get("tasa_depr")
        tasa = float(tasa) / 100 if tasa not in (None, "") else CATEGORIAS_ACTIVO[cat][1]
        n = conn.execute("SELECT COUNT(*) FROM activos").fetchone()[0] + 1
        conn.execute(
            "INSERT INTO activos(codigo,nombre,categoria,fecha_adquisicion,cantidad,valor_total,base,igv,tasa_depr,"
            "depreciable,proveedor,comprobante,en_linea,compra_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (d.get("codigo_activo") or f"AF-{n:03d}", d.get("descripcion") or "Activo fijo", cat, d["fecha"],
             int(d.get("cantidad_activo") or 1), c["total"], c["costo_contable"], c["credito_fiscal"], tasa,
             int(cat != "INSTRUMENTOS" and tasa > 0), d.get("prov_nombre"),
             f"{d.get('serie') or ''}-{d.get('numero') or ''}", int(bool(d.get("en_linea"))), cid))
    return cid


def eliminar_compra(conn, compra_id: int, _desde_update: bool = False) -> None:
    c = conn.execute("SELECT * FROM compras WHERE id=?", (compra_id,)).fetchone()
    if not c:
        raise BusinessError("Compra no encontrada.")
    _revertir_movimientos(conn, "compra_id", compra_id)
    hi_cods = [
        r["insumo_codigo"]
        for r in conn.execute("SELECT DISTINCT insumo_codigo FROM hielo_insumos_mov WHERE notas=?", (f"Compra #{compra_id}",)).fetchall()
    ]
    if hi_cods:
        conn.execute("DELETE FROM hielo_insumos_mov WHERE notas=?", (f"Compra #{compra_id}",))
        for icod in hi_cods:
            _recalcular_stock_item_unificado(conn, icod)
    if not _desde_update:
        conn.execute("DELETE FROM planilla_pagos WHERE compra_id=?", (compra_id,))
    conn.execute("DELETE FROM activos WHERE compra_id=?", (compra_id,))
    conn.execute("DELETE FROM compras WHERE id=?", (compra_id,))


def actualizar_compra(conn, compra_id: int, d: Dict[str, Any]) -> int:
    actual = conn.execute("SELECT * FROM compras WHERE id=?", (compra_id,)).fetchone()
    if not actual:
        raise BusinessError("Compra no encontrada.")
    doc_ids = [r[0] for r in conn.execute("SELECT id FROM documentos_digitales WHERE compra_id=?", (compra_id,))]
    pla_ids = [r[0] for r in conn.execute("SELECT id FROM planilla_pagos WHERE compra_id=?", (compra_id,))]
    eliminar_compra(conn, compra_id, _desde_update=True)
    new_id = crear_compra(conn, d)
    for did in doc_ids:
        conn.execute("UPDATE documentos_digitales SET compra_id=? WHERE id=?", (new_id, did))
    for pid in pla_ids:
        conn.execute("UPDATE planilla_pagos SET compra_id=? WHERE id=?", (new_id, pid))
    return new_id


def eliminar_capital(conn, cap_id: int) -> None:
    if not conn.execute("SELECT id FROM capital WHERE id=?", (cap_id,)).fetchone():
        raise BusinessError("Aporte de capital no encontrado.")
    conn.execute("DELETE FROM capital WHERE id=?", (cap_id,))


def actualizar_activo(conn, activo_id: int, d: Dict[str, Any]) -> None:
    a = conn.execute("SELECT * FROM activos WHERE id=?", (activo_id,)).fetchone()
    if not a:
        raise BusinessError("Activo no encontrado.")
    cat = d.get("categoria") or a["categoria"]
    if cat not in CATEGORIAS_ACTIVO:
        raise BusinessError("Categoría de activo inválida.")
    valor_total = float(d.get("valor_total") or 0)
    con_igv = bool(d.get("con_igv"))
    tasa = float(d["tasa_depr"]) / 100 if d.get("tasa_depr") not in (None, "") else CATEGORIAS_ACTIVO[cat][1]
    base = r2(valor_total / 1.18) if con_igv else r2(valor_total)
    igv = r2(valor_total - base) if con_igv else 0.0
    conn.execute(
        "UPDATE activos SET codigo=?,nombre=?,categoria=?,fecha_adquisicion=?,cantidad=?,valor_total=?,"
        "base=?,igv=?,tasa_depr=?,depreciable=?,proveedor=?,comprobante=?,en_linea=?,estado=? WHERE id=?",
        (d.get("codigo") or a["codigo"], d["nombre"], cat, d["fecha_adquisicion"],
         int(d.get("cantidad") or 1), r2(valor_total), base, igv, tasa,
         int(cat != "INSTRUMENTOS" and tasa > 0), d.get("proveedor") or "", d.get("comprobante") or "",
         int(bool(d.get("en_linea"))), d.get("estado") or "OPERATIVO", activo_id))


def eliminar_activo(conn, activo_id: int) -> None:
    a = conn.execute("SELECT * FROM activos WHERE id=?", (activo_id,)).fetchone()
    if not a:
        raise BusinessError("Activo no encontrado.")
    if a["compra_id"]:
        raise BusinessError("Este activo proviene de una compra registrada: elimine la compra en Módulo 5.")
    conn.execute("DELETE FROM activos WHERE id=?", (activo_id,))


def compras_listado(conn, d1: Optional[str] = None, d2: Optional[str] = None) -> List[Dict]:
    q = (
        "SELECT c.*, a.categoria_activo "
        "FROM compras c "
        "LEFT JOIN (SELECT compra_id, MAX(categoria) AS categoria_activo FROM activos WHERE compra_id IS NOT NULL GROUP BY compra_id) a "
        "ON a.compra_id=c.id WHERE 1=1"
    )
    p: List[Any] = []
    if d1:
        q += " AND c.fecha >= ?"; p.append(d1)
    if d2:
        q += " AND c.fecha <= ?"; p.append(d2)
    return rows(conn.execute(q + " ORDER BY c.fecha DESC, c.id DESC", p))


# =============================================================================
# MÓDULO 6: TRIBUTACIÓN RMT
# =============================================================================
def periodos_activos(conn) -> List[str]:
    fechas = [r[0] for r in conn.execute(
        "SELECT MIN(fecha) FROM (SELECT fecha FROM ventas UNION ALL SELECT fecha FROM compras "
        "UNION ALL SELECT fecha FROM capital UNION ALL SELECT fecha FROM lotes "
        "UNION ALL SELECT fecha_adquisicion AS fecha FROM activos)") if r[0]]
    hoy = date.today()
    if not fechas:
        cfg = get_config(conn)
        ini = (cfg.get("fecha_inicio_operaciones") or "").strip()
        if ini:
            try:
                d_ini = parse_date(ini).replace(day=1)
                return [f"{d_ini.year}{d_ini.month:02d}"]
            except BusinessError:
                pass
        return [f"{hoy.year}{hoy.month:02d}"]
    d = parse_date(fechas[0]).replace(day=1)
    ultimo = conn.execute(
        "SELECT MAX(fecha) FROM (SELECT fecha FROM ventas UNION ALL SELECT fecha FROM compras "
        "UNION ALL SELECT fecha FROM capital UNION ALL SELECT fecha FROM lotes)"
    ).fetchone()[0]
    fin = max(hoy, parse_date(ultimo) if ultimo else hoy).replace(day=1)
    res = []
    while d <= fin:
        res.append(f"{d.year}{d.month:02d}")
        d = date(d.year + (d.month == 12), d.month % 12 + 1, 1)
    return res


def anios_disponibles(conn) -> List[int]:
    years = {date.today().year}
    cfg = get_config(conn)
    for key in ("fecha_inicio_operaciones", "fecha_instalacion"):
        val = (cfg.get(key) or "").strip()
        if len(val) >= 4 and val[:4].isdigit():
            years.add(int(val[:4]))
    for row in conn.execute(
        "SELECT DISTINCT substr(fecha,1,4) y FROM ("
        "SELECT fecha FROM ventas UNION ALL SELECT fecha FROM compras "
        "UNION ALL SELECT fecha FROM capital UNION ALL SELECT fecha FROM lotes "
        "UNION ALL SELECT fecha_adquisicion AS fecha FROM activos "
        "UNION ALL SELECT fecha FROM hielo_ventas "
        "UNION ALL SELECT fecha FROM hielo_gastos)"
    ):
        if row[0] and str(row[0]).isdigit():
            years.add(int(row[0]))
    return sorted(years)


def anio_predeterminado(conn) -> int:
    hoy_y = date.today().year
    tiene_en_hoy = conn.execute(
        "SELECT COUNT(*) FROM ("
        "SELECT fecha FROM ventas UNION ALL SELECT fecha FROM compras "
        "UNION ALL SELECT fecha FROM capital UNION ALL SELECT fecha FROM lotes "
        "UNION ALL SELECT fecha_adquisicion AS fecha FROM activos "
        "UNION ALL SELECT fecha FROM hielo_ventas "
        "UNION ALL SELECT fecha FROM hielo_gastos"
        ") WHERE substr(fecha,1,4)=?",
        (str(hoy_y),),
    ).fetchone()[0]
    if tiene_en_hoy > 0:
        return hoy_y
    cfg = get_config(conn)
    ini = (cfg.get("fecha_inicio_operaciones") or "").strip()
    if len(ini) >= 4 and ini[:4].isdigit():
        return int(ini[:4])
    return hoy_y


def impuesto_rmt_anual(renta_neta: float, uit: float) -> float:
    if renta_neta <= 0:
        return 0.0
    tramo = 15 * uit
    return r2(min(renta_neta, tramo) * 0.10 + max(0.0, renta_neta - tramo) * 0.295)


def liquidacion_621(conn) -> List[Dict]:
    """Cadena mensual del F.621: IGV con arrastre de saldo a favor + pago a cuenta IR RMT."""
    cfg = get_config(conn)
    uit = cfg_float(cfg, "uit")
    vent = {r["p"]: r for r in rows(conn.execute(
        "SELECT substr(fecha,1,4)||substr(fecha,6,2) p, SUM(base) base, SUM(igv) igv, SUM(total) total, COUNT(*) n "
        "FROM ventas WHERE COALESCE(periodo_contable,'OPERATIVO')='OPERATIVO' GROUP BY p"))}
    comp = {r["p"]: r for r in rows(conn.execute(
        "SELECT substr(fecha,1,4)||substr(fecha,6,2) p, SUM(CASE WHEN credito_fiscal>0 THEN base ELSE 0 END) base_cf, "
        "SUM(credito_fiscal) cf, SUM(igv) igv_doc, SUM(retencion) ret FROM compras "
        "WHERE COALESCE(periodo_contable,'OPERATIVO')='OPERATIVO' GROUP BY p"))}
    saldo = 0.0
    acum_anio: Dict[str, float] = defaultdict(float)
    res = []
    for p in periodos_activos(conn):
        v = vent.get(p, {})
        c = comp.get(p, {})
        igv_v = r2(v.get("igv") or 0)
        cf = r2(c.get("cf") or 0)
        ingresos = r2(v.get("base") or 0)
        neto = r2(igv_v - cf - saldo)
        igv_pagar = max(0.0, neto)
        saldo_sig = r2(max(0.0, -neto))
        acum_anio[p[:4]] += ingresos
        tasa = 0.01 if acum_anio[p[:4]] <= 300 * uit else 0.015
        ir = r2(ingresos * tasa)
        res.append({
            "periodo": p, "ventas_base": ingresos, "igv_ventas": igv_v, "n_ventas": v.get("n") or 0,
            "compras_base_cf": r2(c.get("base_cf") or 0), "igv_compras": cf,
            "igv_no_recuperable": r2((c.get("igv_doc") or 0) - cf),
            "saldo_anterior": r2(saldo), "igv_resultante": neto, "igv_pagar": r2(igv_pagar),
            "saldo_favor_siguiente": saldo_sig, "tasa_ir": tasa, "ir_pago_cuenta": ir,
            "retenciones_4ta": r2(c.get("ret") or 0),
            "total_pagar": r2(igv_pagar + ir + (c.get("ret") or 0)),
            "f621_igv": round(igv_pagar), "f621_ir": round(ir),
        })
        saldo = saldo_sig
    return res


def gastos_por_periodo(conn, d1: str, d2: str) -> Dict[str, float]:
    g = defaultdict(float)
    for r in conn.execute("SELECT grupo, tratamiento_renta, SUM(costo_contable) s FROM compras "
                          "WHERE fecha BETWEEN ? AND ? AND COALESCE(periodo_contable,'OPERATIVO')='OPERATIVO' "
                          "GROUP BY grupo, tratamiento_renta", (d1, d2)):
        g[r["grupo"]] += r["s"] or 0
        if r["tratamiento_renta"] == "NO_DEDUCIBLE" and r["grupo"] in ("COGS", "OPEX", "NO_DEDUCIBLE"):
            g["no_deducible"] += r["s"] or 0
        if r["tratamiento_renta"] == "LIMITADO_6PCT" and r["grupo"] in ("COGS", "OPEX"):
            g["boletas"] += r["s"] or 0
    return g


def resultados_rango(conn, d1: str, d2: str) -> Dict[str, float]:
    ventas = conn.execute("SELECT COALESCE(SUM(base),0), COALESCE(SUM(costo_total),0), COALESCE(SUM(total),0) "
                          "FROM ventas WHERE fecha BETWEEN ? AND ? AND COALESCE(periodo_contable,'OPERATIVO')='OPERATIVO'", (d1, d2)).fetchone()
    g = gastos_por_periodo(conn, d1, d2)
    depr = depreciacion_rango(conn, d1, d2)
    ingresos, cmv = ventas[0], ventas[1]
    cogs = g["COGS"]
    bruta = ingresos - cmv - cogs
    opex = g["OPEX"] + g["NO_DEDUCIBLE"]
    ebit = bruta - opex - depr
    return {"ingresos": r2(ingresos), "ventas_total": r2(ventas[2]), "costo_materiales": r2(cmv), "cogs_directo": r2(cogs),
            "utilidad_bruta": r2(bruta), "opex": r2(opex), "depreciacion": r2(depr), "ebit": r2(ebit),
            "no_deducible": r2(g["no_deducible"]), "boletas": r2(g["boletas"])}


def estado_resultados_y_flujo(conn, anio: int) -> Dict[str, Any]:
    """P&L mensual (devengado) vs Flujo de Caja Real (percibido) del año."""
    cfg = get_config(conn)
    uit = cfg_float(cfg, "uit")
    liq = {l["periodo"]: l for l in liquidacion_621(conn)}
    meses = [f"{anio}{m:02d}" for m in range(1, 13)]
    pnl, flujo = [], []
    acum_base, ir_acum = 0.0, 0.0
    saldo_caja = conn.execute(
        "SELECT (SELECT COALESCE(SUM(monto),0) FROM capital WHERE fecha < ?) + "
        "(SELECT COALESCE(SUM(monto),0) FROM cobros WHERE fecha < ?) + "
        "(SELECT COALESCE(SUM(monto),0) FROM prestamos WHERE fecha_desembolso < ?) - "
        "(SELECT COALESCE(SUM(total),0) FROM compras WHERE fecha < ?) - "
        "(SELECT COALESCE(SUM(cuota_total),0) FROM prestamo_cuotas WHERE estado='PAGADA' AND fecha_pago < ?)",
        (f"{anio}-01-01",) * 5).fetchone()[0]
    prev_anio = f"{anio - 1}12"
    impuestos_prev = liq.get(prev_anio, {})
    pendiente_pago = (impuestos_prev.get("igv_pagar", 0) + impuestos_prev.get("ir_pago_cuenta", 0)) if impuestos_prev else 0
    for p in meses:
        d1, d2 = rango_periodo(p)
        r = resultados_rango(conn, d1, d2)
        base_trib = r["ebit"] + r["no_deducible"]
        acum_base += base_trib
        ir_total = impuesto_rmt_anual(acum_base, uit)
        ir_mes = r2(ir_total - ir_acum)
        ir_acum = ir_total
        r["ir_estimado"] = ir_mes
        r["utilidad_neta"] = r2(r["ebit"] - ir_mes)
        r["periodo"] = p
        pnl.append(r)

        cap = conn.execute("SELECT COALESCE(SUM(monto),0) FROM capital WHERE fecha BETWEEN ? AND ?", (d1, d2)).fetchone()[0]
        cob = conn.execute("SELECT COALESCE(SUM(monto),0) FROM cobros WHERE fecha BETWEEN ? AND ?", (d1, d2)).fetchone()[0]
        desemb = conn.execute("SELECT COALESCE(SUM(monto),0) FROM prestamos WHERE fecha_desembolso BETWEEN ? AND ?",
                              (d1, d2)).fetchone()[0]
        cuotas_p = conn.execute(
            "SELECT COALESCE(SUM(cuota_total),0) FROM prestamo_cuotas WHERE estado='PAGADA' AND fecha_pago BETWEEN ? AND ?",
            (d1, d2)).fetchone()[0]
        inv = conn.execute("SELECT COALESCE(SUM(total),0) FROM compras WHERE grupo='ACTIVO' AND fecha BETWEEN ? AND ?",
                           (d1, d2)).fetchone()[0]
        pag = conn.execute("SELECT COALESCE(SUM(total),0) FROM compras WHERE grupo!='ACTIVO' AND fecha BETWEEN ? AND ?",
                           (d1, d2)).fetchone()[0]
        imp = pendiente_pago  # impuestos del mes anterior se pagan según cronograma en el mes siguiente
        l = liq.get(p, {})
        pendiente_pago = l.get("igv_pagar", 0) + l.get("ir_pago_cuenta", 0) if l else 0
        neto = cap + cob + desemb - inv - pag - imp - cuotas_p
        saldo_caja += neto
        flujo.append({"periodo": p, "capital": r2(cap), "cobros": r2(cob), "prestamos": r2(desemb),
                      "cuotas": r2(-cuotas_p), "inversion": r2(-inv),
                      "pagos": r2(-pag), "impuestos": r2(-imp), "neto": r2(neto), "saldo": r2(saldo_caja)})
    tot = {k: r2(sum(x[k] for x in pnl)) for k in pnl[0] if k != "periodo"}
    totf = {k: r2(sum(x[k] for x in flujo)) for k in flujo[0] if k not in ("periodo", "saldo")}
    totf["saldo"] = flujo[-1]["saldo"]
    return {"pnl": pnl, "flujo": flujo, "pnl_total": tot, "flujo_total": totf}


def regularizacion_anual(conn, anio: int) -> Dict[str, Any]:
    cfg = get_config(conn)
    uit = cfg_float(cfg, "uit")
    d1, d2 = f"{anio}-01-01", f"{anio}-12-31"
    r = resultados_rango(conn, d1, d2)
    compras_factura = conn.execute(
        "SELECT COALESCE(SUM(base),0) FROM compras WHERE tipo_doc='01' AND fecha BETWEEN ? AND ? "
        "AND COALESCE(periodo_contable,'OPERATIVO')='OPERATIVO'",
        (d1, d2),
    ).fetchone()[0]
    limite_boletas = min(compras_factura * LIMITE_BOLETAS_RUS_PCT, LIMITE_BOLETAS_RUS_UIT * uit)
    exceso_boletas = max(0.0, r["boletas"] - limite_boletas)
    adiciones = r["no_deducible"] + exceso_boletas
    renta_neta = r["ebit"] + adiciones
    impuesto = impuesto_rmt_anual(renta_neta, uit)
    pagos_cuenta = sum(l["ir_pago_cuenta"] for l in liquidacion_621(conn) if l["periodo"].startswith(str(anio)))
    tramo1 = min(max(renta_neta, 0), 15 * uit)
    return {
        **r, "anio": anio, "uit": uit, "compras_factura": r2(compras_factura), "limite_boletas": r2(limite_boletas),
        "exceso_boletas": r2(exceso_boletas), "adiciones": r2(adiciones), "renta_neta": r2(renta_neta),
        "tramo1_base": r2(tramo1), "tramo1_imp": r2(tramo1 * 0.10),
        "tramo2_base": r2(max(0.0, renta_neta - 15 * uit)), "tramo2_imp": r2(max(0.0, renta_neta - 15 * uit) * 0.295),
        "impuesto": impuesto, "pagos_cuenta": r2(pagos_cuenta), "saldo_regularizar": r2(impuesto - pagos_cuenta),
        "limite_15uit": r2(15 * uit), "limite_300uit": r2(300 * uit),
    }


# =============================================================================
# MÓDULO 7: KPIs
# =============================================================================
def compute_kpis(conn, d1: str, d2: str) -> Dict[str, Any]:
    cfg = get_config(conn)
    f1, f2 = parse_date(d1), parse_date(d2)
    cap = cfg_float(cfg, "capacidad_lph") or CAPACIDAD_LPH
    h_dia = cfg_float(cfg, "horas_planificadas_dia") or 8
    dh = dias_habiles(f1, f2)
    horas_plan = dh * h_dia

    # ---------- Producción ----------
    lot = conn.execute(
        "SELECT COUNT(*) n, COALESCE(SUM(litros_envasados),0) env, COALESCE(SUM(permeado_l),0) perm, "
        "COALESCE(SUM(agua_cruda_l),0) cruda, COALESCE(SUM(rechazo_l),0) rech, COALESCE(SUM(horas),0) h "
        "FROM lotes WHERE fecha BETWEEN ? AND ?", (d1, d2)).fetchone()
    ll = conn.execute("SELECT COALESCE(SUM(ll.cantidad),0) c, COALESCE(SUM(ll.merma),0) m FROM lote_lineas ll "
                      "JOIN lotes l ON l.id=ll.lote_id WHERE l.fecha BETWEEN ? AND ?", (d1, d2)).fetchone()
    cap_inst = cap * horas_plan
    unidades = {r["producto"]: r for r in rows(conn.execute(
        "SELECT ll.producto, SUM(ll.cantidad) c, SUM(ll.cantidad*ll.costo_unit) costo FROM lote_lineas ll "
        "JOIN lotes l ON l.id=ll.lote_id WHERE l.fecha BETWEEN ? AND ? GROUP BY ll.producto", (d1, d2)))}
    res = resultados_rango(conn, d1, d2)
    depr_planta = res["depreciacion"]
    overhead_l = (res["cogs_directo"] + depr_planta) / lot["env"] if lot["env"] else 0
    costo_unit = {}
    for p in BOM:
        u = unidades.get(p)
        mat = (u["costo"] / u["c"]) if u and u["c"] else 0
        costo_unit[p] = {"materiales": r2(mat), "conversion": r2(overhead_l * PRODUCTOS[p]["litros"]),
                         "total": r2(mat + overhead_l * PRODUCTOS[p]["litros"]), "unidades": int(u["c"]) if u else 0}
    produccion = {
        "lotes": lot["n"], "litros_envasados": r2(lot["env"]), "permeado": r2(lot["perm"]),
        "agua_cruda": r2(lot["cruda"]), "rechazo": r2(lot["rech"]), "horas": r2(lot["h"]),
        "capacidad_instalada": r2(cap_inst), "horas_planificadas": horas_plan,
        "utilizacion": r2(lot["perm"] / cap_inst * 100) if cap_inst else 0,
        "rendimiento_lph": r2(lot["perm"] / lot["h"]) if lot["h"] else 0,
        "eficiencia_conversion": r2(lot["env"] / lot["cruda"] * 100) if lot["cruda"] else 0,
        "recuperacion_oi": r2(lot["perm"] / lot["cruda"] * 100) if lot["cruda"] else 0,
        "ratio_tratada_rechazo": r2(lot["perm"] / lot["rech"]) if lot["rech"] else 0,
        "merma_pct": r2(ll["m"] / (ll["c"] + ll["m"]) * 100) if (ll["c"] + ll["m"]) else 0,
        "envases_merma": ll["m"], "unidades": ll["c"], "costo_unitario": costo_unit,
        "overhead_litro": round(overhead_l, 4),
    }
    serie_prod = rows(conn.execute(
        "SELECT fecha, SUM(litros_envasados) env, SUM(rechazo_l) rech, SUM(permeado_l) perm FROM lotes "
        "WHERE fecha BETWEEN ? AND ? GROUP BY fecha ORDER BY fecha", (d1, d2)))

    # ---------- Calidad ----------
    q = conn.execute("SELECT SUM(CASE WHEN qc_primera=1 THEN 1 ELSE 0 END) ok, "
                     "SUM(CASE WHEN qc_primera IS NOT NULL THEN 1 ELSE 0 END) ev FROM lotes WHERE fecha BETWEEN ? AND ?",
                     (d1, d2)).fetchone()
    estados = {r["estado"]: r["n"] for r in rows(conn.execute(
        "SELECT estado, COUNT(*) n FROM lotes WHERE fecha BETWEEN ? AND ? GROUP BY estado", (d1, d2)))}
    bloqueados_total = conn.execute("SELECT COUNT(*) FROM lotes WHERE estado='CUARENTENA'").fetchone()[0]
    lect = rows(conn.execute("SELECT punto, fecha, AVG(ph) ph, AVG(tds) tds, AVG(cloro) cloro FROM qc_lecturas "
                             "WHERE fecha BETWEEN ? AND ? GROUP BY punto, fecha ORDER BY fecha", (d1, d2)))
    fechas_qc = sorted({l["fecha"] for l in lect})
    tendencias = {}
    for par in ("tds", "ph", "cloro"):
        tendencias[par] = {}
        for punto in PUNTOS_MUESTREO:
            idx = {l["fecha"]: l[par] for l in lect if l["punto"] == punto}
            if any(v is not None for v in idx.values()):
                tendencias[par][punto] = [round(idx[f], 3) if idx.get(f) is not None else None for f in fechas_qc]
    alertas = rows(conn.execute(
        "SELECT q.fecha, q.punto, q.desviaciones, l.codigo FROM qc_lecturas q JOIN lotes l ON l.id=q.lote_id "
        "WHERE q.conforme=0 AND q.fecha BETWEEN ? AND ? ORDER BY q.fecha DESC LIMIT 10", (d1, d2)))
    micro = conn.execute("SELECT COUNT(*) n, SUM(conforme) ok FROM micro_analisis WHERE fecha BETWEEN ? AND ?",
                         (d1, d2)).fetchone()
    calidad = {
        "evaluados": q["ev"] or 0, "aprobados_primera": q["ok"] or 0,
        "pct_primera": r2((q["ok"] or 0) / q["ev"] * 100) if q["ev"] else 0,
        "estados": estados, "cuarentena_total": bloqueados_total, "fechas": fechas_qc, "tendencias": tendencias,
        "alertas": alertas, "micro_n": micro["n"] or 0, "micro_ok": micro["ok"] or 0,
    }

    # ---------- Ventas y rentabilidad ----------
    vs = conn.execute("SELECT COUNT(*) n, COALESCE(SUM(total),0) t FROM ventas WHERE fecha BETWEEN ? AND ?",
                      (d1, d2)).fetchone()
    mix = rows(conn.execute(
        "SELECT vi.producto, SUM(vi.cantidad) unidades, SUM(vi.subtotal) monto FROM venta_items vi "
        "JOIN ventas v ON v.id=vi.venta_id WHERE v.fecha BETWEEN ? AND ? GROUP BY vi.producto", (d1, d2)))
    prods = productos_map(conn)
    for m in mix:
        m["nombre"] = prods.get(m["producto"], {}).get("nombre", m["producto"])
    serie_ventas = rows(conn.execute("SELECT fecha, SUM(total) total FROM ventas WHERE fecha BETWEEN ? AND ? "
                                     "GROUP BY fecha ORDER BY fecha", (d1, d2)))
    uai = res["ebit"]
    ir_est = impuesto_rmt_anual(uai + res["no_deducible"], cfg_float(cfg, "uit"))
    caja = conn.execute(
        "SELECT (SELECT COALESCE(SUM(monto),0) FROM capital WHERE fecha <= ?) + "
        "(SELECT COALESCE(SUM(monto),0) FROM cobros WHERE fecha <= ?) + "
        "(SELECT COALESCE(SUM(monto),0) FROM prestamos WHERE fecha_desembolso <= ?) - "
        "(SELECT COALESCE(SUM(total),0) FROM compras WHERE fecha <= ?) - "
        "(SELECT COALESCE(SUM(cuota_total),0) FROM prestamo_cuotas WHERE estado='PAGADA' AND fecha_pago <= ?)",
        (d2,) * 5).fetchone()[0]
    liq = [l for l in liquidacion_621(conn) if l["periodo"] < periodo_de(d2)]
    impuestos_pagados = sum(l["igv_pagar"] + l["ir_pago_cuenta"] for l in liq)
    cxc = conn.execute("SELECT COALESCE(SUM(total - pagado),0) FROM ventas").fetchone()[0]
    fb = flota_disponible(conn, "BIDON20")
    fd = flota_disponible(conn, "DISPENSADOR")
    ventas = {
        "total": r2(vs["t"]), "base": res["ingresos"], "n": vs["n"],
        "ticket_promedio": r2(vs["t"] / vs["n"]) if vs["n"] else 0, "mix": mix,
        "margen_bruto": r2(res["utilidad_bruta"] / res["ingresos"] * 100) if res["ingresos"] else 0,
        "utilidad_bruta": res["utilidad_bruta"], "ebit": res["ebit"], "ir_estimado": ir_est,
        "utilidad_neta": r2(uai - ir_est), "caja": r2(caja - impuestos_pagados), "cxc": r2(cxc),
        "bidones_prestados": fb["prestado"], "flota_bidones": fb["total"], "dispensadores_prestados": fd["prestado"],
        "resultados": res,
    }

    # ---------- Mantenimiento ----------
    mt = conn.execute("SELECT COALESCE(SUM(horas_parada),0) hp, COALESCE(SUM(costo),0) c, "
                      "SUM(CASE WHEN tipo='CORRECTIVO' THEN 1 ELSE 0 END) corr, "
                      "SUM(CASE WHEN tipo!='CORRECTIVO' THEN 1 ELSE 0 END) prev "
                      "FROM mant_registros WHERE fecha BETWEEN ? AND ?", (d1, d2)).fetchone()
    planes = estado_planes(conn, min(f2, date.today()))
    al_dia = sum(1 for p in planes if p["estado"] != "VENCIDO")

    def horas_eq(nombre_like: str, tarea_like: str) -> Dict[str, float]:
        a = conn.execute("SELECT id, horas_operacion FROM activos WHERE nombre LIKE ? LIMIT 1", (nombre_like,)).fetchone()
        if not a:
            return {"total": 0, "desde_cambio": 0}
        p = conn.execute("SELECT ultima_horas, frecuencia_horas FROM mant_planes WHERE activo_id=? AND tarea LIKE ? LIMIT 1",
                         (a["id"], tarea_like)).fetchone()
        desde = a["horas_operacion"] - (p["ultima_horas"] if p else 0)
        return {"total": r2(a["horas_operacion"]), "desde_cambio": r2(desde),
                "vida": p["frecuencia_horas"] if p and p["frecuencia_horas"] else None}

    mantenimiento = {
        "disponibilidad": r2(max(0.0, (horas_plan - mt["hp"]) / horas_plan * 100)) if horas_plan else 100,
        "horas_parada": r2(mt["hp"]), "correctivos": mt["corr"] or 0, "preventivos": mt["prev"] or 0,
        "cumplimiento": r2(al_dia / len(planes) * 100) if planes else 100,
        "planes_vencidos": [p for p in planes if p["estado"] == "VENCIDO"],
        "planes_proximos": [p for p in planes if p["estado"] == "PRÓXIMO"],
        "costo": r2(mt["c"]), "costo_litro": round(mt["c"] / lot["env"], 4) if lot["env"] else 0,
        "uv": horas_eq("%UV%", "%tubo%"), "ro": horas_eq("%smosis%", "%membrana%"),
    }
    eq_calc = _calcular_rentabilidad_rango(conn, d1, d2)["equilibrio"]
    return {"d1": d1, "d2": d2, "dias_habiles": dh, "produccion": produccion, "serie_prod": serie_prod,
            "calidad": calidad, "ventas": ventas, "serie_ventas": serie_ventas,
            "mantenimiento": mantenimiento, "equilibrio": eq_calc}


def alertas_sistema(conn, radar_data: Optional[Dict[str, Any]] = None) -> List[Dict[str, str]]:
    """Alertas transversales con módulo, nivel de urgencia y botón de acción directa."""
    al: List[Dict[str, str]] = []
    for l in conn.execute("SELECT codigo, motivo_bloqueo FROM lotes WHERE estado='CUARENTENA' ORDER BY fecha DESC LIMIT 5"):
        al.append({
            "nivel": "rojo", "modulo": "Calidad DIGESA", "icono": "🧪",
            "texto": f"Lote {l['codigo']} en CUARENTENA: {l['motivo_bloqueo']}",
            "url": "/calidad", "accion": "Ir a Calidad",
        })
    pend_qc = conn.execute("SELECT COUNT(*) FROM lotes WHERE estado='EN_ANALISIS'").fetchone()[0]
    if pend_qc:
        al.append({
            "nivel": "ambar", "modulo": "Calidad DIGESA", "icono": "🔬",
            "texto": f"{pend_qc} lote(s) en análisis fisicoquímico pendientes de liberación.",
            "url": "/calidad", "accion": "Completar QC",
        })
    for p in estado_planes(conn):
        if p["estado"] == "VENCIDO":
            al.append({
                "nivel": "rojo", "modulo": "Equipos y Mant.", "icono": "⚙️",
                "texto": f"Mantenimiento vencido: {p['tarea']} · {p['activo']}",
                "url": "/activos", "accion": "Atender Mant.",
            })
        elif p["estado"] == "PRÓXIMO":
            al.append({
                "nivel": "ambar", "modulo": "Equipos y Mant.", "icono": "🔧",
                "texto": f"Mantenimiento próximo: {p['tarea']} · {p['activo']}",
                "url": "/activos", "accion": "Programar Mant.",
            })
    cfg_al_top = get_config(conn)
    planta_on = (cfg_al_top.get("linea_planta_agua_activa") or "0") == "1"
    hay_lotes = bool(conn.execute("SELECT 1 FROM lotes LIMIT 1").fetchone())
    item_codigos_alertados: set[str] = set()
    for it in conn.execute(
        "SELECT id, codigo, nombre, stock, stock_minimo, unidad, "
        "COALESCE(linea_negocio, 'PLANTA_OI') AS linea_negocio, COALESCE(activo, 1) AS activo "
        "FROM items WHERE COALESCE(activo, 1)=1 AND stock < stock_minimo"
    ):
        icod = str(it["codigo"] or "").upper()
        lin = str(it["linea_negocio"] or "PLANTA_OI").upper()
        if not planta_on and not hay_lotes and (lin == "PLANTA_OI" or (icod == "DISPV" and float(it["stock"] or 0) == 0)):
            has_mov = conn.execute("SELECT 1 FROM movimientos_inv WHERE item_id=? LIMIT 1", (int(it["id"]),)).fetchone()
            if not has_mov:
                continue
        item_codigos_alertados.add(icod)
        al.append({
            "nivel": "rojo" if float(it["stock"] or 0) <= 0 else "ambar",
            "modulo": "Inventario / BOM", "icono": "📦",
            "texto": f"Stock bajo: {it['nombre']} ({it['stock']:g}/{it['stock_minimo']:g} {it['unidad']})",
            "url": f"/almacen?item_id={it['id']}", "accion": "Reponer Stock",
        })
    try:
        hoy_iso = date.today().isoformat()
        prog_rows = conn.execute(
            "SELECT COUNT(*) c, SUM(CASE WHEN COALESCE(NULLIF(fecha_entrega_programada,''), fecha) < ? THEN 1 ELSE 0 END) atras "
            "FROM hielo_ventas WHERE COALESCE(anulada, 0)=0 AND COALESCE(estado_entrega, 'ENTREGADO')='PROGRAMADO' "
            "AND COALESCE(NULLIF(fecha_entrega_programada,''), fecha) <= ?",
            (hoy_iso, hoy_iso),
        ).fetchone()
        if prog_rows and int(prog_rows["c"] or 0) > 0:
            n_prog = int(prog_rows["c"] or 0)
            n_atr = int(prog_rows["atras"] or 0)
            al.append({
                "nivel": "rojo" if n_atr > 0 else "ambar",
                "modulo": "Hielo · Entregas", "icono": "📅",
                "texto": f"{n_prog} pedido(s) de hielo por entregar hoy/atrasados ({n_atr} atrasado(s)).",
                "url": "/pedidos", "accion": "Ver Entregas",
            })
        # Alerta si el stock físico en cámara no alcanza para cubrir los pedidos programados
        st_h = stock_hielo_actual(conn)
        for cod_h, lbl_h in (("ICE15KG", "1.5 kg"), ("ICE3KG", "3 kg")):
            info_h = st_h.get(cod_h, {})
            if int(info_h.get("stock_reservado") or 0) > 0 and int(info_h.get("stock_disponible") or 0) < 0:
                deficit_h = abs(int(info_h.get("stock_disponible") or 0))
                al.append({
                    "nivel": "rojo", "modulo": "Hielo · Stock", "icono": "❄️",
                    "texto": f"Déficit de {deficit_h} bol. de hielo {lbl_h} para cubrir pedidos programados.",
                    "url": "/almacen", "accion": "Gestionar / Producir",
                })
        cfg_al = get_config(conn)
        err_cloud = (cfg_al.get("backup_cloud_ultimo_error") or "").strip()
        if err_cloud:
            prov_lbl = (cfg_al.get("backup_cloud_ultimo_proveedor") or "Nube").strip()
            al.append({
                "nivel": "ambar", "modulo": "Backup Cloud", "icono": "☁️",
                "texto": f"Último respaldo automático a {prov_lbl} falló: {err_cloud[:90]}",
                "url": "/backups", "accion": "Revisar Backup",
            })
        # Alertas de insumos de empaque de hielo bajo mínimo (evita duplicar con items unificado)
        for hi in conn.execute(
            "SELECT i.codigo, i.nombre, i.stock_actual, i.stock_minimo, i.unidad "
            "FROM hielo_insumos i "
            "WHERE i.activo=1 AND i.stock_minimo > 0 AND i.stock_actual <= i.stock_minimo "
            "AND EXISTS (SELECT 1 FROM hielo_insumos_mov m WHERE m.insumo_codigo=i.codigo)"
        ):
            if str(hi["codigo"] or "").upper() in item_codigos_alertados:
                continue
            al.append({
                "nivel": "rojo" if float(hi["stock_actual"] or 0) <= 0 else "ambar",
                "modulo": "Empaque Hielo", "icono": "🧴",
                "texto": f"Insumo de hielo bajo mínimo: {hi['nombre']} ({float(hi['stock_actual']):g}/{float(hi['stock_minimo']):g} {hi['unidad']})",
                "url": "/almacen", "accion": "Comprar Insumo",
            })
        # v6.6.0: Alerta de déficit de empaque vs pedidos programados de hielo
        if conn.execute("SELECT COUNT(*) FROM hielo_insumos_mov").fetchone()[0] > 0:
            cap_list = listar_insumos_hielo(conn, limit_movs=1).get("capacidad_empaque", [])
            cap_emp = {c["producto_codigo"]: c for c in cap_list}
            for cod_h, lbl_h in (("ICE15KG", "1.5 kg"), ("ICE3KG", "3 kg")):
                reserv_h = int(st_h.get(cod_h, {}).get("stock_reservado") or 0)
                cap_h = cap_emp.get(cod_h)
                if reserv_h > 0 and cap_h is not None:
                    pos_h = int(cap_h.get("unidades_posibles") or 0)
                    if pos_h < reserv_h:
                        al.append({
                            "nivel": "rojo", "modulo": "Empaque Hielo", "icono": "🧴",
                            "texto": (
                                f"Empaque insuficiente para {reserv_h} ped. prog. de hielo {lbl_h}: "
                                f"alcanza para {pos_h} ({cap_h.get('insumo_limitante', 'insumo')})."
                            ),
                            "url": "/compras", "accion": "Comprar Empaque",
                        })
        # v6.6.0: Alertas de cuotas de préstamos vencidas o próximas (<= 5 días)
        limite_cuota = (date.today() + timedelta(days=5)).isoformat()
        for cu in conn.execute(
            "SELECT pc.nro_cuota, pc.fecha_vencimiento, pc.cuota_total, p.nombre "
            "FROM prestamo_cuotas pc JOIN prestamos p ON p.id=pc.prestamo_id "
            "WHERE p.estado='ACTIVO' AND pc.estado='PENDIENTE' AND pc.fecha_vencimiento <= ? "
            "ORDER BY pc.fecha_vencimiento ASC LIMIT 5",
            (limite_cuota,),
        ):
            vencida = (cu["fecha_vencimiento"] or "") < hoy_iso
            al.append({
                "nivel": "rojo" if vencida else "ambar",
                "modulo": "Préstamos", "icono": "🏦",
                "texto": (
                    f"Cuota #{cu['nro_cuota']} de {cu['nombre']} "
                    f"{'VENCIDA el' if vencida else 'vence el'} {cu['fecha_vencimiento']} "
                    f"(S/ {float(cu['cuota_total'] or 0):,.2f})."
                ),
                "url": "/finanzas", "accion": "Pagar Cuota",
            })
    except Exception:
        pass
    try:
        radar = radar_data if radar_data is not None else prediction_engine.calcular_radar(conn)
        rojos = radar["kpis"]["clientes_rojo"]
        if rojos > 0:
            al.append({
                "nivel": "rojo", "modulo": "Radar Multi-Producto", "icono": "📡",
                "texto": f"{rojos} cliente(s) en semáforo ROJO por reposición (Hielo/Agua) hoy/mañana.",
                "url": "/radar-reposicion?semaforo=ROJO", "accion": "Atender Radar",
            })
    except Exception:
        pass
    cxc = conn.execute(
        "SELECT COUNT(*) c, COALESCE(SUM(total - pagado), 0) saldo FROM ventas WHERE estado_pago != 'PAGADO'"
    ).fetchone()
    if cxc and cxc["c"] > 0:
        al.append({
            "nivel": "ambar", "modulo": "Ventas y CxC", "icono": "💰",
            "texto": f"{cxc['c']} comprobante(s) por cobrar (Saldo: S/ {float(cxc['saldo']):,.2f}).",
            "url": "/ventas", "accion": "Gestionar Cobros",
        })
    try:
        if conn.execute("SELECT COUNT(*) FROM ventas").fetchone()[0] > 0:
            per_ult = periodos_activos(conn)[-1]
            d1_eq, d2_eq = rango_periodo(per_ult)
            eq_data = _calcular_rentabilidad_rango(conn, d1_eq, d2_eq)
            bajo_eq = [
                f for f in eq_data["filas"]
                if f["unidades_vendidas"] > 0 and f["precio_equilibrio_igv"] > 0
                and f["precio_bruto_unit"] < f["precio_equilibrio_igv"] - 0.01
            ]
            if bajo_eq:
                peor = min(bajo_eq, key=lambda x: x["brecha_precio_igv"])
                al.append({
                    "nivel": "ambar", "modulo": "Rentabilidad", "icono": "📉",
                    "texto": (
                        f"{len(bajo_eq)} producto(s) por debajo de su precio de equilibrio en {per_ult[:4]}-{per_ult[4:]} "
                        f"(ej. {peor['codigo']}: S/ {peor['precio_bruto_unit']:.2f} vs S/ {peor['precio_equilibrio_igv']:.2f} c/IGV)."
                    ),
                    "url": f"/rentabilidad?periodo={per_ult}", "accion": "Revisar Precios",
                })
    except Exception:
        pass
    al.sort(key=lambda x: 0 if x["nivel"] == "rojo" else 1)
    return al


# =============================================================================
# V2.0: LOGÍSTICA (HOJA DE RUTA), WHATSAPP BOOSTER, PRÉSTAMOS Y PERSONAL
# =============================================================================
def _add_months(d: date, months: int) -> date:
    m = d.month - 1 + months
    y = d.year + m // 12
    m = m % 12 + 1
    import calendar
    day = min(d.day, calendar.monthrange(y, m)[1])
    return date(y, m, day)


def crear_hoja_ruta(
    conn,
    fecha: str,
    chofer: str,
    vehiculo: str,
    items_input: List[Dict[str, Any]],
    observaciones: str = "",
) -> int:
    parse_date(fecha)
    validos = [
        it for it in items_input
        if (
            int(it.get("bid20r") or 0) + int(it.get("bid20c") or 0) + int(it.get("agua10") or 0)
            + int(it.get("acc") or 0) + int(it.get("ice15") or 0) + int(it.get("ice30") or 0)
        ) > 0
    ]
    if not validos:
        raise BusinessError("Seleccione al menos un cliente con cantidades mayores a cero para la Hoja de Ruta.")

    pref = f"HR-{fecha.replace('-', '')}-"
    row = conn.execute("SELECT codigo FROM hojas_ruta WHERE codigo LIKE ? ORDER BY codigo DESC LIMIT 1",
                       (pref + "%",)).fetchone()
    seq = int(row["codigo"].split("-")[-1]) + 1 if row else 1
    codigo = f"{pref}{seq:02d}"

    zonas_set = []
    enriched = []
    for idx, it in enumerate(validos, start=1):
        cid = int(it["cliente_id"])
        cli = conn.execute("SELECT id, zona FROM clientes WHERE id=?", (cid,)).fetchone()
        if not cli:
            continue
        zona_it = (it.get("zona") or cli["zona"] or "").strip()
        if zona_it and zona_it not in zonas_set:
            zonas_set.append(zona_it)
        b20r = int(it.get("bid20r") or 0)
        b20c = int(it.get("bid20c") or 0)
        a10 = int(it.get("agua10") or 0)
        acc = int(it.get("acc") or 0)
        ice15 = int(it.get("ice15") or 0)
        ice30 = int(it.get("ice30") or 0)
        sede_nom = (it.get("sede_nombre") or "").strip()[:120]
        maps_u = _sanitizar_maps_hielo(it.get("maps_url") or "")
        hv_id = int(it["hielo_venta_id"]) if it.get("hielo_venta_id") else None
        if it.get("monto_estimado") is not None:
            monto = r2(max(float(it.get("monto_estimado") or 0), 0.0))
        else:
            monto = 0.0
            for prod, q in (
                ("BID20R", b20r), ("BID20C", b20c), ("AGUA10", a10),
                ("ACC", acc), ("ICE15KG", ice15), ("ICE3KG", ice30),
            ):
                if q > 0:
                    p_u, _ = precio_referencia_producto(conn, prod, q)
                    monto += p_u * q
            monto = r2(monto)
        enriched.append((cid, b20r, b20c, a10, acc, ice15, ice30, sede_nom, maps_u, hv_id, monto, idx))

    if not enriched:
        raise BusinessError("No hay clientes válidos para la Hoja de Ruta.")

    hoja_id = conn.execute(
        "INSERT INTO hojas_ruta(codigo, fecha, chofer, vehiculo, zonas, estado, observaciones) "
        "VALUES (?,?,?,?,?,'PLANIFICADA',?)",
        (codigo, fecha, chofer or "Por asignar", vehiculo or "Furgoneta Reparto", ", ".join(zonas_set) or "General", observaciones),
    ).lastrowid
    for cid, b20r, b20c, a10, acc, ice15, ice30, sede_nom, maps_u, hv_id, monto, idx in enriched:
        conn.execute(
            "INSERT INTO hoja_ruta_items("
            "hoja_id, cliente_id, bid20r, bid20c, agua10, acc, ice15, ice30, "
            "sede_nombre, maps_url, hielo_venta_id, monto_estimado, orden"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (hoja_id, cid, b20r, b20c, a10, acc, ice15, ice30, sede_nom, maps_u, hv_id, monto, idx),
        )
    return hoja_id


def crear_hoja_ruta_desde_programados_hielo(
    conn,
    fecha: str,
    chofer: str = "Reparto Hielo",
    vehiculo: str = "Movilidad Reparto",
    incluir_todos: bool = True,
) -> Dict[str, Any]:
    """Genera una Hoja de Ruta a partir de los pedidos PROGRAMADOS de Hielo."""
    parse_date(fecha)
    progs = rows(conn.execute(
        "SELECT * FROM hielo_ventas "
        "WHERE COALESCE(anulada,0)=0 AND COALESCE(estado_entrega,'ENTREGADO')='PROGRAMADO' "
        "AND COALESCE(NULLIF(fecha_entrega_programada,''), fecha) <= ? "
        "ORDER BY COALESCE(NULLIF(fecha_entrega_programada,''), fecha) ASC, "
        "COALESCE(hora_entrega_programada,'') ASC, id ASC",
        (fecha,),
    ))
    alcance_lbl = f"hasta {fecha}"
    if not progs and incluir_todos:
        progs = rows(conn.execute(
            "SELECT * FROM hielo_ventas "
            "WHERE COALESCE(anulada,0)=0 AND COALESCE(estado_entrega,'ENTREGADO')='PROGRAMADO' "
            "ORDER BY COALESCE(NULLIF(fecha_entrega_programada,''), fecha) ASC, "
            "COALESCE(hora_entrega_programada,'') ASC, id ASC"
        ))
        alcance_lbl = "todos los pendientes"
    if not progs:
        raise BusinessError("No hay pedidos programados de hielo pendientes para generar Hoja de Ruta.")

    items_input: List[Dict[str, Any]] = []
    for p in progs:
        cid = p.get("cliente_id")
        if cid:
            exists = conn.execute("SELECT id FROM clientes WHERE id=?", (int(cid),)).fetchone()
            if not exists:
                cid = None
        if not cid:
            nom = (p.get("cliente_nombre") or "").strip() or "Clientes varios"
            if nom.lower() in NOMBRES_CLIENTES_VARIOS:
                cid = obtener_o_crear_clientes_varios(conn)
            else:
                cid = asegurar_cliente_desde_venta(
                    conn, nombre=nom, doc_num=(p.get("dni") or "").strip(),
                    telefono=(p.get("telefono") or "").strip(),
                    zona=(p.get("distrito") or "Ancón").strip(),
                    maps_url=(p.get("ubicacion_maps") or "").strip(),
                )
            conn.execute("UPDATE hielo_ventas SET cliente_id=? WHERE id=?", (int(cid), int(p["id"])))

        prod = (p.get("producto") or "").upper()
        total_u = int(p.get("cantidad") or 0) + int(p.get("bonificacion") or 0)
        ice15 = total_u if prod == "ICE15KG" else 0
        ice30 = total_u if prod == "ICE3KG" else 0
        b20r = total_u if prod == "BID20R" else 0
        b20c = total_u if prod == "BID20C" else 0
        a10 = total_u if prod == "AGUA10" else 0
        acc = total_u if (ice15 == 0 and ice30 == 0 and b20r == 0 and b20c == 0 and a10 == 0) else 0

        maps_u = (p.get("ubicacion_maps") or "").strip()
        if not maps_u and p.get("sede_id"):
            s_row = conn.execute("SELECT maps_url FROM cliente_sedes WHERE id=?", (int(p["sede_id"]),)).fetchone()
            if s_row and s_row["maps_url"]:
                maps_u = s_row["maps_url"]

        saldo = r2(max(float(p.get("total") or 0) - float(p.get("pagado") or 0), 0.0))
        items_input.append({
            "cliente_id": int(cid),
            "zona": (p.get("distrito") or "").strip(),
            "bid20r": b20r,
            "bid20c": b20c,
            "agua10": a10,
            "acc": acc,
            "ice15": ice15,
            "ice30": ice30,
            "sede_nombre": (p.get("sede_nombre") or "").strip(),
            "maps_url": maps_u,
            "hielo_venta_id": int(p["id"]),
            "monto_estimado": saldo,
        })

    obs = f"Generada automáticamente desde {len(items_input)} pedido(s) programado(s) de hielo ({alcance_lbl})."
    hid = crear_hoja_ruta(conn, fecha, chofer, vehiculo, items_input, obs)
    cod = conn.execute("SELECT codigo FROM hojas_ruta WHERE id=?", (hid,)).fetchone()[0]
    return {"hoja_id": hid, "codigo": cod, "paradas": len(items_input)}


def hoja_ruta_detalle(conn, hoja_id: int) -> Dict[str, Any]:
    h = conn.execute("SELECT * FROM hojas_ruta WHERE id=?", (hoja_id,)).fetchone()
    if not h:
        raise BusinessError("Hoja de Ruta no encontrada.")
    items = rows(conn.execute(
        "SELECT hi.*, c.nombre AS cliente, c.telefono, c.direccion, c.zona, c.maps_url AS cli_maps_url, "
        "hv.estado_entrega AS hv_estado_entrega, hv.total AS hv_total, hv.pagado AS hv_pagado, "
        "hv.medio_pago AS hv_medio_pago, hv.anulada AS hv_anulada, hv.producto AS hv_producto "
        "FROM hoja_ruta_items hi "
        "JOIN clientes c ON c.id=hi.cliente_id "
        "LEFT JOIN hielo_ventas hv ON hv.id=hi.hielo_venta_id "
        "WHERE hi.hoja_id=? ORDER BY c.zona, hi.orden, hi.id", (hoja_id,)
    ))
    for it in items:
        it["ice15"] = int(it.get("ice15") or 0)
        it["ice30"] = int(it.get("ice30") or 0)
        it["hv_saldo"] = r2(max(float(it.get("hv_total") or 0) - float(it.get("hv_pagado") or 0), 0.0))
        it["hv_pendiente_entrega"] = bool(
            it.get("hielo_venta_id")
            and not int(it.get("hv_anulada") or 0)
            and (it.get("hv_estado_entrega") or "") == "PROGRAMADO"
        )
        it["maps_link"] = build_google_maps_link(
            it.get("maps_url") or it.get("cli_maps_url") or "",
            it.get("direccion") or "",
            it.get("zona") or "",
            it.get("cliente") or "",
        )
    tot_b20r = sum(x["bid20r"] for x in items)
    tot_b20c = sum(x["bid20c"] for x in items)
    tot_a10 = sum(x["agua10"] for x in items)
    tot_acc = sum(x["acc"] for x in items)
    tot_ice15 = sum(x["ice15"] for x in items)
    tot_ice30 = sum(x["ice30"] for x in items)
    tot_litros = (tot_b20r + tot_b20c) * 20 + tot_a10 * 10
    totales = {
        "paradas": len(items),
        "entregados": sum(1 for x in items if x["entregado"]),
        "bid20r": tot_b20r,
        "bid20c": tot_b20c,
        "total_bidones_20l": tot_b20r + tot_b20c,
        "agua10": tot_a10,
        "acc": tot_acc,
        "ice15": tot_ice15,
        "ice30": tot_ice30,
        "litros": tot_litros,
        "peso_kg": round(tot_litros * 1.05 + tot_ice15 * 1.5 + tot_ice30 * 3.0, 1),
        "monto_estimado": r2(sum(x["monto_estimado"] for x in items)),
    }
    return {"hoja": dict(h), "items": items, "totales": totales}


def entregar_parada_hoja_ruta(
    conn,
    item_id: int,
    monto_cobrado: Optional[float] = None,
    medio_pago: Optional[str] = None,
    observaciones: str = "",
    creado_por: str = "",
) -> Dict[str, Any]:
    """Confirma entrega de una parada desde Hoja de Ruta; si tiene hielo_venta PROGRAMADA, descuenta stock y cobra."""
    row = conn.execute("SELECT * FROM hoja_ruta_items WHERE id=?", (int(item_id),)).fetchone()
    if not row:
        raise BusinessError("Parada no encontrada en la Hoja de Ruta.")
    hoja_id = int(row["hoja_id"])
    hielo_entregado = False
    bolsas_desc = 0
    cobrado = 0.0

    hv_id = row["hielo_venta_id"]
    if hv_id:
        hv = conn.execute("SELECT * FROM hielo_ventas WHERE id=?", (int(hv_id),)).fetchone()
        if hv and not int(hv["anulada"] or 0) and (hv["estado_entrega"] or "ENTREGADO") == "PROGRAMADO":
            saldo_hv = max(0.0, r2(float(hv["total"] or 0.0) - float(hv["pagado"] or 0.0)))
            m_cob = saldo_hv if monto_cobrado is None else max(0.0, float(monto_cobrado or 0.0))
            res_hv = entregar_venta_hielo(
                conn,
                venta_id=int(hv_id),
                fecha_entrega=date.today().isoformat(),
                monto_cobrar=m_cob,
                medio_pago=medio_pago,
                observaciones=observaciones,
                creado_por=creado_por,
            )
            hielo_entregado = True
            bolsas_desc = int(res_hv.get("bolsas_descontadas") or 0)
            cobrado = float(res_hv.get("monto_cobrado") or 0.0)

    conn.execute("UPDATE hoja_ruta_items SET entregado=1 WHERE id=?", (int(item_id),))
    pend = conn.execute(
        "SELECT COUNT(*) FROM hoja_ruta_items WHERE hoja_id=? AND COALESCE(entregado,0)=0",
        (hoja_id,),
    ).fetchone()[0]
    hoja_completada = (int(pend or 0) == 0)
    if hoja_completada:
        conn.execute("UPDATE hojas_ruta SET estado='COMPLETADA' WHERE id=?", (hoja_id,))
    else:
        conn.execute("UPDATE hojas_ruta SET estado='EN_RUTA' WHERE id=? AND estado='PLANIFICADA'", (hoja_id,))

    return {
        "hoja_id": hoja_id,
        "hielo_entregado": hielo_entregado,
        "monto_cobrado": cobrado,
        "bolsas_descontadas": bolsas_desc,
        "hoja_completada": hoja_completada,
    }


def listar_hojas_ruta(conn) -> List[Dict[str, Any]]:
    hojas = rows(conn.execute("SELECT * FROM hojas_ruta ORDER BY fecha DESC, id DESC LIMIT 50"))
    for h in hojas:
        agg = conn.execute(
            "SELECT COUNT(*) n, COALESCE(SUM(bid20r),0) b20r, COALESCE(SUM(bid20c),0) b20c, "
            "COALESCE(SUM(agua10),0) a10, COALESCE(SUM(acc),0) acc, "
            "COALESCE(SUM(ice15),0) ice15, COALESCE(SUM(ice30),0) ice30, "
            "COALESCE(SUM(monto_estimado),0) monto "
            "FROM hoja_ruta_items WHERE hoja_id=?", (h["id"],)
        ).fetchone()
        h["paradas"] = agg["n"]
        h["total_bid20"] = agg["b20r"] + agg["b20c"]
        h["total_a10"] = agg["a10"]
        h["total_acc"] = agg["acc"]
        h["total_ice15"] = agg["ice15"]
        h["total_ice30"] = agg["ice30"]
        h["monto_estimado"] = r2(agg["monto"])
    return hojas


def render_whatsapp_template(
    conn,
    template_id: int,
    cliente_id: int,
    producto: str = "BID20R",
    cantidad: int = 2,
    promo_url: str = "",
    items: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    from urllib.parse import quote
    tpl = conn.execute("SELECT * FROM whatsapp_templates WHERE id=?", (template_id,)).fetchone()
    if not tpl:
        raise BusinessError("Plantilla no encontrada.")
    cli = conn.execute("SELECT * FROM clientes WHERE id=?", (cliente_id,)).fetchone()
    if not cli:
        raise BusinessError("Cliente no encontrado.")
    cfg = get_config(conn)
    prods = productos_map(conn)

    lista_req = items if items else [{"producto": producto, "cantidad": cantidad}]
    qty_prod: Dict[str, int] = defaultdict(int)
    for it in lista_req:
        q = int(it.get("cantidad") or 0)
        p = it.get("producto") or ""
        if q > 0 and p in prods:
            qty_prod[p] += q
    if not qty_prod:
        raise BusinessError("Agregue al menos un producto con cantidad mayor a cero.")

    fid = prediction_engine.estado_fidelizacion(conn, cliente_id)
    desc = cfg_float(cfg, "descuento_fidelidad_monto") if fid["aplica_descuento_fin_mes"] else 0.0

    partes_detalle: List[str] = []
    partes_bono: List[str] = []
    total_bruto = 0.0
    total_cant = 0
    primer_p_unit = 0.0
    primer_tramo = ""
    primer_nombre = ""

    for p, q in qty_prod.items():
        try:
            td = tarifa_detalle(conn, p, q)
        except BusinessError:
            min_q = minimos_por_producto(conn).get(p, 1)
            raise BusinessError(
                f"{prods[p]['nombre']} requiere un mínimo de {min_q} unidades según tarifario (ingresaste {q})."
            )
        sub = r2(td["precio"] * q)
        total_bruto += sub
        total_cant += q
        nom = prods[p]["nombre"]
        if not primer_nombre:
            primer_nombre, primer_p_unit, primer_tramo = nom, td["precio"], td["tramo"]
        txt_ln = f"{q}x {nom} (S/ {sub:.2f})"
        if td["bono_unidades"] > 0:
            b_nom = prods.get(td["bono_producto"], {}).get("nombre", td["bono_producto"])
            bono_txt = f"+ {td['bono_unidades']} {b_nom} GRATIS"
            txt_ln += f" [{bono_txt}]"
            partes_bono.append(bono_txt)
        partes_detalle.append(txt_ln)

    monto = r2(max(0.0, total_bruto - desc))
    detalle_str = " + ".join(partes_detalle)
    bono_str = ", ".join(partes_bono) if partes_bono else "Sin bonos adicionales"

    reemplazos = {
        "{nombre}": cli["nombre"],
        "{zona}": cli["zona"] or "General",
        "{cantidad}": str(total_cant),
        "{producto}": primer_nombre if len(qty_prod) == 1 else detalle_str,
        "{detalle_pedido}": detalle_str,
        "{bonificaciones}": bono_str,
        "{precio_unit}": f"{primer_p_unit:.2f}",
        "{monto}": f"{monto:.2f}",
        "{descuento}": f"{desc:.2f}",
        "{marca}": cfg.get("nombre_comercial") or "ACQUA Nova",
        "{promo_url}": promo_url or "",
    }
    mensaje = tpl["cuerpo"]
    for k, v in reemplazos.items():
        mensaje = mensaje.replace(k, v)
    if len(qty_prod) > 1 and "{detalle_pedido}" not in tpl["cuerpo"] and "{producto}" not in tpl["cuerpo"]:
        mensaje = f"{mensaje.strip()} | Pedido: {detalle_str}"
    if promo_url and "{promo_url}" not in tpl["cuerpo"]:
        mensaje = f"{mensaje.strip()} | Flyer: {promo_url}"
    if partes_bono and "{bonificaciones}" not in tpl["cuerpo"] and "GRATIS" not in mensaje:
        mensaje = f"{mensaje.strip()} | 🎁 Incluye bono: {bono_str}"
    mensaje = " ".join(mensaje.split()) if "\n" not in mensaje else mensaje.strip()
    tel = prediction_engine.normalize_phone_pe(cli["telefono"])
    url = f"https://wa.me/51{tel}?text={quote(mensaje, safe='')}" if tel else ""
    return {
        "mensaje": mensaje, "whatsapp_url": url, "telefono": tel,
        "monto": monto, "precio_unit": primer_p_unit, "tramo": primer_tramo,
        "descuento": desc, "bonificaciones": partes_bono, "detalle": detalle_str,
    }


# =============================================================================
# V2.1: COTIZACIONES, IMPRESIÓN DE COMPROBANTES Y CRUD EDICIÓN CALIDAD
# =============================================================================
def crear_cotizacion(conn, v: VentaIn, vigencia_dias: int = 7) -> int:
    parse_date(v.fecha)
    if not v.items:
        raise BusinessError("Agregue al menos un producto.")
    es_nuevo = bool(v.es_cliente_nuevo) or not v.cliente_id
    cliente_id_db: Optional[int] = None
    p_nombre = (v.prospecto_nombre or "").strip()
    p_doc_tipo = (v.prospecto_doc_tipo or "1").strip() or "1"
    p_doc_num = (v.prospecto_doc_num or "").strip()
    p_tel = (v.prospecto_telefono or "").strip()
    p_dir = (v.prospecto_direccion or "").strip()
    distrito = (v.distrito or "").strip()
    es_recojo = 1 if v.es_recojo_planta else 0

    if es_nuevo:
        if not p_nombre:
            raise BusinessError("Ingrese el nombre o razón social del cliente nuevo.")
        v_eval = v.model_copy(update={"es_cliente_nuevo": True, "cliente_id": None, "distrito": distrito})
    else:
        cli = conn.execute("SELECT id, zona FROM clientes WHERE id=?", (v.cliente_id,)).fetchone()
        if not cli:
            raise BusinessError("Seleccione un cliente válido o active 'Cliente nuevo'.")
        cliente_id_db = int(cli["id"])
        if not distrito and cli["zona"]:
            distrito = cli["zona"]
        p_nombre = p_doc_num = p_tel = p_dir = ""
        v_eval = v.model_copy(update={"es_cliente_nuevo": False, "distrito": distrito})

    cot = cotizar_venta(conn, v_eval, estricto=False)
    pref = f"COT-{periodo_de(v.fecha)}-"
    row = conn.execute("SELECT codigo FROM cotizaciones WHERE codigo LIKE ? ORDER BY codigo DESC LIMIT 1",
                       (pref + "%",)).fetchone()
    seq = int(row["codigo"].split("-")[-1]) + 1 if row else 1
    codigo = f"{pref}{seq:03d}"
    cid = conn.execute(
        "INSERT INTO cotizaciones("
        "codigo, fecha, vigencia_dias, cliente_id, base, igv, total, descuento_monto, estado, observaciones, "
        "prospecto_nombre, prospecto_doc_tipo, prospecto_doc_num, prospecto_telefono, prospecto_direccion, "
        "distrito, es_recojo_planta"
        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            codigo, v.fecha, int(vigencia_dias or 7), cliente_id_db, cot["base"], cot["igv"], cot["total"],
            cot["descuento"], "PENDIENTE", v.observaciones,
            p_nombre, p_doc_tipo, p_doc_num, p_tel, p_dir, distrito, es_recojo,
        ),
    ).lastrowid
    for ln in cot["lineas"]:
        conn.execute(
            "INSERT INTO cotizacion_items(cotizacion_id, producto, cantidad, precio_lista, precio_unit, subtotal, "
            "bonificacion_unidades, bonificacion_producto) VALUES (?,?,?,?,?,?,?,?)",
            (cid, ln["producto"], ln["cantidad"], ln["precio_lista"], ln["precio_unit"], ln["subtotal"],
             ln["bono_unidades"], ln["bono_producto"]),
        )
    return cid


def cotizaciones_listado(conn, estado_filtro: str = "TODAS") -> List[Dict[str, Any]]:
    where_sql = ""
    params: list[Any] = []
    ef = (estado_filtro or "TODAS").strip().upper()
    estado_expr = "CASE WHEN UPPER(TRIM(COALESCE(q.estado, ''))) IN ('', 'EMITIDA') THEN 'PENDIENTE' ELSE UPPER(TRIM(q.estado)) END"
    if ef in ("PENDIENTE", "CONVERTIDA", "ANULADA"):
        where_sql = f"WHERE ({estado_expr}) = ?"
        params.append(ef)
    data = rows(conn.execute(
        f"SELECT q.*, "
        f"{estado_expr} AS estado_norm, "
        "COALESCE(c.nombre, NULLIF(q.prospecto_nombre, ''), 'Cliente nuevo') AS cliente, "
        "COALESCE(c.doc_num, q.prospecto_doc_num, '') AS doc_num, "
        "COALESCE(c.doc_tipo, NULLIF(q.prospecto_doc_tipo, ''), '1') AS doc_tipo, "
        "COALESCE(NULLIF(q.prospecto_telefono, ''), c.telefono, '') AS telefono, "
        "COALESCE(NULLIF(q.distrito, ''), c.zona, 'General') AS zona, "
        "CASE WHEN q.cliente_id IS NULL THEN 1 ELSE 0 END AS es_prospecto, "
        "CASE WHEN v.id IS NOT NULL THEN v.serie || '-' || printf('%08d', v.numero) ELSE '' END AS venta_comprobante "
        "FROM cotizaciones q "
        "LEFT JOIN clientes c ON c.id=q.cliente_id "
        "LEFT JOIN ventas v ON v.id=q.venta_id "
        f"{where_sql} "
        "ORDER BY q.fecha DESC, q.id DESC LIMIT 120",
        params,
    ))
    prods = productos_map(conn)
    items = defaultdict(list)
    for it in rows(conn.execute("SELECT * FROM cotizacion_items")):
        it["nombre_prod"] = prods.get(it["producto"], {}).get("nombre", it["producto"])
        items[it["cotizacion_id"]].append(it)
    hoy_d = date.today()
    for d in data:
        d["estado"] = d.pop("estado_norm", "PENDIENTE")
        d["items"] = items.get(d["id"], [])
        try:
            fv = parse_date(d["fecha"]) + timedelta(days=int(d.get("vigencia_dias") or 7))
            d["fecha_vence"] = fv.isoformat()
            d["vencida"] = (d["estado"] == "PENDIENTE" and fv < hoy_d)
        except Exception:
            d["fecha_vence"] = d["fecha"]
            d["vencida"] = False
    return data


def convertir_cotizacion_a_venta(
    conn,
    cot_id: int,
    tipo_doc: str = "03",
    medio_pago: str = "EFECTIVO",
    monto_pagado: Optional[float] = None,
    fecha_venta: Optional[str] = None,
) -> int:
    """Convierte una cotización pendiente en una venta real (Boleta 03 / Factura 01)."""
    q = conn.execute("SELECT * FROM cotizaciones WHERE id=?", (cot_id,)).fetchone()
    if not q:
        raise BusinessError("Cotización no encontrada.")
    estado = (q["estado"] or "PENDIENTE").upper()
    if estado == "CONVERTIDA":
        raise BusinessError("Esta cotización ya fue convertida en una venta.")
    if estado == "ANULADA":
        raise BusinessError("No se puede convertir una cotización anulada.")

    items_cot = rows(conn.execute("SELECT * FROM cotizacion_items WHERE cotizacion_id=?", (cot_id,)))
    if not items_cot:
        raise BusinessError("La cotización no tiene productos.")

    cliente_id = q["cliente_id"]
    if not cliente_id:
        p_doc_num = (q["prospecto_doc_num"] or "").strip()
        p_doc_tipo = (q["prospecto_doc_tipo"] or "1").strip() or "1"
        if not p_doc_num and p_doc_tipo == "6":
            p_doc_tipo = "0"
        existente = None
        if p_doc_num:
            existente = conn.execute(
                "SELECT id FROM clientes WHERE doc_tipo=? AND doc_num=? AND activo=1 ORDER BY id ASC LIMIT 1",
                (p_doc_tipo, p_doc_num),
            ).fetchone()
        if existente:
            cliente_id = int(existente["id"])
        else:
            cliente_id = guardar_cliente(conn, {
                "nombre": (q["prospecto_nombre"] or "Cliente Cotización").strip(),
                "doc_tipo": p_doc_tipo,
                "doc_num": p_doc_num,
                "telefono": (q["prospecto_telefono"] or "").strip(),
                "direccion": (q["prospecto_direccion"] or "").strip(),
                "zona": (q["distrito"] or "Ancón").strip() or "Ancón",
            })
        conn.execute("UPDATE cotizaciones SET cliente_id=? WHERE id=?", (cliente_id, cot_id))

    cli = conn.execute("SELECT id, doc_tipo, doc_num FROM clientes WHERE id=?", (cliente_id,)).fetchone()
    td = "01" if str(tipo_doc).strip() == "01" else "03"
    if td == "01" and (not cli or len((cli["doc_num"] or "").strip()) != 11 or not (cli["doc_num"] or "").strip().isdigit()):
        raise BusinessError("Para emitir Factura (01), el cliente debe tener un RUC válido de 11 dígitos.")

    prods = productos_map(conn)
    lotes_disp = lineas_disponibles(conn)
    venta_items: List[VentaItemIn] = []
    for it in items_cot:
        prod_cod = it["producto"]
        qty = int(it["cantidad"])
        lote_id = None
        if prods.get(prod_cod, {}).get("requiere_lote"):
            for ll in lotes_disp:
                if ll["producto"] == prod_cod and int(ll["disponible"]) >= qty:
                    lote_id = int(ll["id"])
                    ll["disponible"] = int(ll["disponible"]) - qty
                    break
        venta_items.append(VentaItemIn(
            producto=prod_cod,
            cantidad=qty,
            lote_linea_id=lote_id,
            precio_manual=float(it["precio_unit"]),
        ))

    fv = (fecha_venta or date.today().isoformat()).strip()
    parse_date(fv)
    v_in = VentaIn(
        fecha=fv,
        tipo_doc=td,
        cliente_id=int(cliente_id),
        medio_pago=(medio_pago or "EFECTIVO").strip().upper(),
        monto_pagado=monto_pagado,
        items=venta_items,
        aplicar_descuento=float(q["descuento_monto"] or 0) > 0,
        observaciones=f"Generada desde {q['codigo']}" + (f" · {q['observaciones']}" if q["observaciones"] else ""),
        distrito=q["distrito"] or "",
        es_recojo_planta=bool(q["es_recojo_planta"]),
    )
    venta_id = crear_venta(conn, v_in)
    conn.execute("UPDATE cotizaciones SET estado='CONVERTIDA', venta_id=? WHERE id=?", (venta_id, cot_id))
    return venta_id


def convertir_cotizacion_a_pedido_hielo(
    conn,
    cot_id: int,
    fecha_entrega: Optional[str] = None,
    hora_entrega: str = "",
    medio_pago: str = "EFECTIVO",
    monto_pagado: Optional[float] = None,
    creado_por: str = "",
) -> Dict[str, Any]:
    """Convierte una cotización pendiente en uno o más pedidos PROGRAMADOS (sin descontar stock físico)."""
    q = conn.execute("SELECT * FROM cotizaciones WHERE id=?", (cot_id,)).fetchone()
    if not q:
        raise BusinessError("Cotización no encontrada.")
    estado = (q["estado"] or "PENDIENTE").upper()
    if estado == "CONVERTIDA":
        raise BusinessError("Esta cotización ya fue convertida.")
    if estado == "ANULADA":
        raise BusinessError("No se puede convertir una cotización anulada.")

    items_cot = rows(conn.execute("SELECT * FROM cotizacion_items WHERE cotizacion_id=?", (cot_id,)))
    if not items_cot:
        raise BusinessError("La cotización no tiene productos.")

    par_map = productos_paralelos_map(conn)
    no_par = [str(it["producto"]) for it in items_cot if str(it["producto"]).upper() not in par_map]
    if no_par:
        raise BusinessError(
            f"Los productos {', '.join(sorted(set(no_par)))} no están habilitados en Pedidos/Hielo. "
            "Usa '✅ A Venta' o habilítalos en Catálogo (/productos)."
        )

    cliente_id = q["cliente_id"]
    if not cliente_id:
        p_doc_num = (q["prospecto_doc_num"] or "").strip()
        p_doc_tipo = (q["prospecto_doc_tipo"] or "1").strip() or "1"
        if not p_doc_num and p_doc_tipo == "6":
            p_doc_tipo = "0"
        existente = None
        if p_doc_num:
            existente = conn.execute(
                "SELECT id FROM clientes WHERE doc_tipo=? AND doc_num=? AND activo=1 ORDER BY id ASC LIMIT 1",
                (p_doc_tipo, p_doc_num),
            ).fetchone()
        if existente:
            cliente_id = int(existente["id"])
        else:
            cliente_id = guardar_cliente(conn, {
                "nombre": (q["prospecto_nombre"] or "Cliente Cotización").strip(),
                "doc_tipo": p_doc_tipo,
                "doc_num": p_doc_num,
                "telefono": (q["prospecto_telefono"] or "").strip(),
                "direccion": (q["prospecto_direccion"] or "").strip(),
                "zona": (q["distrito"] or "Ancón").strip() or "Ancón",
            })
        conn.execute("UPDATE cotizaciones SET cliente_id=? WHERE id=?", (cliente_id, cot_id))

    cli = conn.execute("SELECT * FROM clientes WHERE id=?", (int(cliente_id),)).fetchone()
    f_ent = (fecha_entrega or date.today().isoformat()).strip()
    parse_date(f_ent)
    hoy_iso = date.today().isoformat()
    restante_pag = max(float(monto_pagado or 0.0), 0.0) if monto_pagado is not None else 0.0
    cli_nom = (cli["nombre"] if cli else (q["prospecto_nombre"] or "Cliente Cotización")).strip()
    cli_tel = (cli["telefono"] if cli else (q["prospecto_telefono"] or "")).strip()
    cli_dni = (cli["doc_num"] if cli else (q["prospecto_doc_num"] or "")).strip()
    cli_maps = (cli["maps_url"] if cli else "").strip() if cli else ""
    dist = (q["distrito"] or (cli["zona"] if cli else "Ancón") or "Ancón").strip()

    venta_ids: List[int] = []
    for it in items_cot:
        qty = int(it["cantidad"])
        p_u = float(it["precio_unit"])
        sub = r2(qty * p_u)
        pag_linea = r2(min(restante_pag, sub))
        restante_pag = r2(max(restante_pag - pag_linea, 0.0))
        vid = crear_venta_hielo(
            conn,
            fecha=hoy_iso,
            cliente_nombre=cli_nom,
            telefono=cli_tel,
            distrito=dist,
            producto=str(it["producto"]).upper(),
            cantidad=qty,
            precio_unit=p_u,
            delivery_cobrado=0.0,
            medio_pago=(medio_pago or "EFECTIVO").strip().upper(),
            pagado=pag_linea,
            bonificacion=int(it["bonificacion_unidades"] or 0),
            observaciones=f"Desde Cotización {q['codigo']}" + (f" · {q['observaciones']}" if q["observaciones"] else ""),
            creado_por=creado_por,
            dni=cli_dni,
            ubicacion_maps=cli_maps,
            cliente_id=int(cliente_id),
            modo_cliente="registrado",
            estado_entrega="PROGRAMADO",
            fecha_entrega_programada=f_ent,
            hora_entrega_programada=(hora_entrega or "").strip()[:20],
        )
        venta_ids.append(vid)

    conn.execute("UPDATE cotizaciones SET estado='CONVERTIDA', cliente_id=? WHERE id=?", (int(cliente_id), cot_id))
    return {"venta_ids": venta_ids, "codigo": q["codigo"], "count": len(venta_ids)}


def anular_cotizacion(conn, cot_id: int) -> None:
    q = conn.execute("SELECT estado FROM cotizaciones WHERE id=?", (cot_id,)).fetchone()
    if not q:
        raise BusinessError("Cotización no encontrada.")
    if (q["estado"] or "PENDIENTE").upper() == "CONVERTIDA":
        raise BusinessError("No se puede anular una cotización que ya fue convertida en venta.")
    conn.execute("UPDATE cotizaciones SET estado='ANULADA' WHERE id=?", (cot_id,))


def cotizacion_detalle(conn, cot_id: int) -> Dict[str, Any]:
    q = conn.execute(
        "SELECT q.*, "
        "COALESCE(c.nombre, NULLIF(q.prospecto_nombre, ''), 'Cliente nuevo') AS cliente, "
        "COALESCE(c.doc_tipo, NULLIF(q.prospecto_doc_tipo, ''), '1') AS doc_tipo, "
        "COALESCE(c.doc_num, q.prospecto_doc_num, '') AS doc_num, "
        "COALESCE(c.direccion, q.prospecto_direccion, '') AS direccion, "
        "COALESCE(c.telefono, q.prospecto_telefono, '') AS telefono, "
        "COALESCE(NULLIF(q.distrito, ''), c.zona, 'General') AS zona, "
        "CASE WHEN q.cliente_id IS NULL THEN 1 ELSE 0 END AS es_prospecto "
        "FROM cotizaciones q "
        "LEFT JOIN clientes c ON c.id=q.cliente_id "
        "WHERE q.id=?",
        (cot_id,),
    ).fetchone()
    if not q:
        raise BusinessError("Cotización no encontrada.")
    prods = productos_map(conn)
    items = rows(conn.execute("SELECT * FROM cotizacion_items WHERE cotizacion_id=?", (cot_id,)))
    for it in items:
        it["nombre_prod"] = prods.get(it["producto"], {}).get("nombre", it["producto"])
        if it["bonificacion_unidades"]:
            it["bono_nombre"] = prods.get(it["bonificacion_producto"], {}).get("nombre", it["bonificacion_producto"])
    ubl_bonos = _consolidar_bonificaciones_ubl(conn, items)
    return {"doc": dict(q), "items": items, "tipo_vista": "COTIZACION", **ubl_bonos}


def eliminar_cotizacion(conn, cot_id: int) -> None:
    conn.execute("DELETE FROM cotizaciones WHERE id=?", (cot_id,))


def venta_detalle_imprimible(conn, venta_id: int) -> Dict[str, Any]:
    v = conn.execute(
        "SELECT v.*, c.nombre AS cliente, c.doc_tipo, c.doc_num, c.direccion, c.telefono, c.zona "
        "FROM ventas v JOIN clientes c ON c.id=v.cliente_id WHERE v.id=?", (venta_id,)
    ).fetchone()
    if not v:
        raise BusinessError("Comprobante no encontrado.")
    prods = productos_map(conn)
    items = rows(conn.execute(
        "SELECT vi.*, l.codigo AS lote_codigo, l.fecha_vencimiento AS lote_venc "
        "FROM venta_items vi LEFT JOIN lote_lineas ll ON ll.id=vi.lote_linea_id "
        "LEFT JOIN lotes l ON l.id=ll.lote_id WHERE vi.venta_id=?", (venta_id,)
    ))
    for it in items:
        it["nombre_prod"] = prods.get(it["producto"], {}).get("nombre", it["producto"])
        if it["bonificacion_unidades"]:
            it["bono_nombre"] = prods.get(it["bonificacion_producto"], {}).get("nombre", it["bonificacion_producto"])
    d = dict(v)
    d["codigo"] = f"{d['serie']}-{int(d['numero']):08d}"
    ubl_bonos = _consolidar_bonificaciones_ubl(conn, items)
    return {"doc": d, "items": items, "tipo_vista": "FACTURA" if d["tipo_doc"] == "01" else "BOLETA", **ubl_bonos}


def construir_ubl_json(conn, det: Dict[str, Any]) -> Dict[str, Any]:
    """Estructura JSON UBL 2.1 SUNAT separando líneas gravadas (Cód. 10) y bonificaciones gratuitas (Cód. 15)."""
    cfg = get_config(conn)
    doc = det["doc"]
    lineas_gravadas = []
    for idx, it in enumerate(det["items"], start=1):
        sub = float(it.get("subtotal") or 0)
        base_ln = r2(sub / (1 + IGV_RATE))
        pu = float(it.get("precio_unit") or 0)
        lineas_gravadas.append({
            "item": idx,
            "codigo_producto": it["producto"],
            "descripcion": it["nombre_prod"],
            "unidad_medida": "NIU",
            "cantidad": int(it["cantidad"]),
            "tipo_afectacion_igv": "10",
            "codigo_tributo": "1000",
            "tipo_precio_ubl": "01",
            "valor_unitario_sin_igv": r2(pu / (1 + IGV_RATE)),
            "precio_unitario_con_igv": r2(pu),
            "valor_venta": base_ln,
            "igv": r2(sub - base_ln),
            "importe_total": r2(sub),
            "lote": it.get("lote_codigo") or "",
        })
    lineas_gratuitas = []
    for idx, b in enumerate(det.get("items_bonificacion", []), start=len(lineas_gravadas) + 1):
        lineas_gratuitas.append({
            "item": idx,
            "codigo_producto": b["producto"],
            "descripcion": f"{b['nombre_prod']} (BONIFICACIÓN COMERCIAL)",
            "detalle_origen": b["detalle_origen"],
            "unidad_medida": "NIU",
            "cantidad": int(b["cantidad"]),
            "tipo_afectacion_igv": b["tipo_afectacion_igv"],
            "codigo_tributo": b["codigo_tributo"],
            "nombre_tributo": b["nombre_tributo"],
            "tipo_precio_ubl": b["tipo_precio_ubl"],
            "valor_referencial_base_unitario": b["valor_ref_base_unit"],
            "valor_referencial_unitario": b["valor_ref_unit"],
            "valor_referencial_base_total": b["valor_ref_base_total"],
            "valor_referencial_total": b["valor_ref_total"],
            "importe_cobrar": 0.00,
        })
    leyendas = []
    if lineas_gratuitas:
        leyendas.append({
            "codigo": "1002",
            "descripcion": "TRANSFERENCIA GRATUITA DE UN BIEN Y/O SERVICIO PRESTADO GRATUITAMENTE",
        })
    return {
        "ubl_version": "2.1",
        "emisor": {
            "ruc": cfg.get("ruc", ""),
            "razon_social": cfg.get("razon_social", ""),
            "nombre_comercial": cfg.get("nombre_comercial", ""),
            "registro_digesa": cfg.get("registro_sanitario", ""),
        },
        "comprobante": {
            "tipo_vista": det["tipo_vista"],
            "tipo_doc_sunat": doc.get("tipo_doc", "COT"),
            "codigo": doc["codigo"],
            "fecha_emision": doc["fecha"],
            "moneda": "PEN",
        },
        "cliente": {
            "nombre": doc.get("cliente", ""),
            "doc_tipo": doc.get("doc_tipo", "1"),
            "doc_num": doc.get("doc_num", ""),
            "direccion": doc.get("direccion", ""),
        },
        "lineas_gravadas": lineas_gravadas,
        "lineas_gratuitas_bonificacion": lineas_gratuitas,
        "totales": {
            "op_gravadas": r2(doc.get("base") or 0),
            "igv_18": r2(doc.get("igv") or 0),
            "op_gratuitas_valor_ref": det.get("total_op_gratuitas", 0.0),
            "total_pagar": r2(doc.get("total") or 0),
        },
        "leyendas": leyendas,
    }


def exportar_catalogo_web(conn) -> Dict[str, Any]:
    """Exporta SOLO productos marcados con publicar_web=1, con SKU, categoría, stock ERP, precios y reglas de envío."""
    cfg = get_config(conn)
    prods = productos_map(conn, solo_activos=True)
    stock_eff = stock_efectivo_por_producto(conn)
    tars = tarifas(conn)
    tar_por_prod: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for t in tars:
        bu = int(t.get("bonificacion_unidades") or 0)
        bp = t.get("bonificacion_producto") or (t["producto"] if bu > 0 else "")
        p_unit = r2(float(t["precio"]))
        bono_obj = None
        if bu > 0:
            bono_obj = {
                "unidades": bu,
                "producto": bp,
                "nombre_producto": prods.get(bp, {}).get("nombre", bp),
                "afectacion_igv_sunat": "15",
            }
        tar_por_prod[t["producto"]].append({
            "id": t["id"],
            "min_cantidad": int(t["min_qty"]),
            "max_cantidad": int(t["max_qty"]) if t["max_qty"] else None,
            "precio_unitario": p_unit,
            "precio_sin_igv": r2(p_unit / (1 + IGV_RATE)),
            "bonificacion": bono_obj,
        })

    productos_out = []
    codigos_ocultos = []
    for cod, p in prods.items():
        if not p.get("publicar_web"):
            codigos_ocultos.append(cod)
            continue
        tramos = sorted(tar_por_prod.get(cod, []), key=lambda x: x["min_cantidad"])
        precios = [x["precio_unitario"] for x in tramos]
        s_erp = round(float(stock_eff.get(cod, 0.0)), 2)
        if p.get("control_stock_web"):
            disp_final = s_erp > 0
        else:
            disp_final = bool(p.get("disponible_web", True))
        img_web = (p.get("imagen_web") or "").strip()
        img_hash = (p.get("imagen_hash") or "").strip()
        productos_out.append({
            "codigo": cod,
            "slug": p.get("slug_web") or generar_slug_web(cod, p["nombre"]),
            "orden": int(p.get("orden") or 99),
            "sku": p.get("sku") or generar_sku_sugerido(cod, p.get("categoria", "OTROS")),
            "categoria": p.get("categoria") or "OTROS",
            "unidad": p.get("unidad") or "und",
            "descripcion_corta": p.get("descripcion_corta") or "",
            "descripcion_web": p.get("descripcion_web") or "",
            "nombre": p["nombre"],
            "litros": float(p.get("litros") or 0),
            "producible": bool(p.get("producible")),
            "disponible": disp_final,
            "control_stock_web": bool(p.get("control_stock_web")),
            "stock_erp": s_erp,
            "origen_producto": p.get("origen_producto") or "PRODUCIDO",
            "registro_sanitario": p.get("registro_sanitario") or "",
            "imagen_hash": img_hash if img_web else "",
            "imagen_url_sync": f"/api/public/productos/{cod}/imagen" if img_web else "",
            "min_cantidad": tramos[0]["min_cantidad"] if tramos else 1,
            "max_cantidad": tramos[-1]["max_cantidad"] if tramos else None,
            "precio_base": precios[0] if precios else 0.0,
            "precio_desde": min(precios) if precios else 0.0,
            "tarifas": tramos,
        })
    codigos_ocultos.sort()

    distritos_entrega = []
    eq_codes = ("AGUA10", "BID20R", "BID20C", "ICE15KG", "ICE3KG")
    for z in zonas_entrega_listado(conn, solo_activos=True):
        min_r = r2(float(z["minimo_ruta"]))
        min_i = r2(float(z["minimo_inmediato"]))
        recargo = r2(float(z["recargo_movilidad"]))
        coordinar_whatsapp = "otros" in (z["distrito"] or "").lower()
        envio_gratis = bool(not coordinar_whatsapp and recargo == 0)
        equivalentes: Dict[str, int] = {}
        if coordinar_whatsapp or min_r <= 0:
            for eq_cod in eq_codes:
                equivalentes[eq_cod] = 1
            equivalente_texto = "Consultar cobertura y costo de delivery según distancia por WhatsApp"
        else:
            for eq_cod in eq_codes:
                res_eq = cantidad_minima_para_monto(conn, eq_cod, min_r)
                equivalentes[eq_cod] = int(res_eq["cantidad"]) if res_eq else 1
            equivalente_texto = (
                f"{equivalentes['AGUA10']} U Agua 10L · "
                f"{equivalentes['BID20R']} U Recarga 20L · "
                f"{equivalentes['BID20C']} U Bidón Completo · "
                f"{equivalentes['ICE15KG']} U Hielo 1.5 kg · "
                f"{equivalentes['ICE3KG']} U Hielo 3 kg"
            )
        distritos_entrega.append({
            "zona": z["zona"],
            "distrito": z["distrito"],
            "minimo_ruta": min_r,
            "minimo_inmediato": min_i,
            "recargo_movilidad": recargo,
            "envio_gratis": envio_gratis,
            "coordinar_whatsapp": coordinar_whatsapp,
            "equivalente_texto": equivalente_texto,
            "equivalentes": equivalentes,
        })
    zonas_unicas: List[str] = []
    for z_nom in [d["distrito"] for d in distritos_entrega]:
        if z_nom and z_nom.strip().lower() != "general" and z_nom not in zonas_unicas:
            zonas_unicas.append(z_nom)

    tel_digits = "".join(ch for ch in (cfg.get("telefono") or "981190707") if ch.isdigit())
    if len(tel_digits) == 9 and tel_digits.startswith("9"):
        wa_num = f"51{tel_digits}"
        wa_vis = f"+51 {tel_digits[:3]} {tel_digits[3:6]} {tel_digits[6:]}"
    elif len(tel_digits) == 11 and tel_digits.startswith("51"):
        wa_num = tel_digits
        loc = tel_digits[2:]
        wa_vis = f"+51 {loc[:3]} {loc[3:6]} {loc[6:]}"
    elif len(tel_digits) >= 9:
        wa_num = tel_digits
        wa_vis = f"+{tel_digits}"
    else:
        tel_digits = "981190707"
        wa_num = "51981190707"
        wa_vis = "+51 981 190 707"

    return {
        "schema_version": "1.1",
        "generado_en": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "moneda": "PEN",
        "igv_rate": IGV_RATE,
        "igv_incluido": True,
        "empresa": {
            "nombre_comercial": cfg.get("nombre_comercial", "ACQUA Nova"),
            "razon_social": cfg.get("razon_social", ""),
            "ruc": cfg.get("ruc", ""),
            "direccion": (cfg.get("direccion_web") or "").strip(),
            "registro_sanitario": cfg.get("registro_sanitario", ""),
            "telefono": tel_digits,
            "whatsapp": wa_num,
            "whatsapp_visible": wa_vis,
        },
        "zonas_reparto": zonas_unicas,
        "reglas_entrega": {
            "minimo_por_producto": 1,
            "minimo_en_carrito": True,
            "permite_combinar": True,
            "recojo_sin_minimo": True,
            "recojo_en_planta": {
                "etiqueta": "Recojo en planta (Ancón)",
                "descripcion": "Sin mínimo de compra (S/ 0.00) — pide desde 1 unidad con precios de planta.",
            },
            "distritos": distritos_entrega,
        },
        "productos": productos_out,
        "codigos_ocultos": codigos_ocultos,
    }


def actualizar_qc_lectura(
    conn, reading_id: int, fecha: str, hora: str, valores: Dict[str, Optional[float]], analista: str,
) -> Dict[str, Any]:
    r = conn.execute("SELECT * FROM qc_lecturas WHERE id=?", (reading_id,)).fetchone()
    if not r:
        raise BusinessError("Lectura QC no encontrada.")
    punto = r["punto"]
    faltan = [PARAMETROS_QC[p][0] for p in PUNTOS_MUESTREO[punto]["requeridos"] if valores.get(p) is None]
    if faltan:
        raise BusinessError(f"Parámetros obligatorios para {PUNTOS_MUESTREO[punto]['nombre']}: {', '.join(faltan)}")
    ok, desv = evaluar_lectura(punto, valores)
    conn.execute(
        "UPDATE qc_lecturas SET fecha=?, hora=?, ph=?, tds=?, conductividad=?, dureza=?, cloro=?, ozono=?, "
        "turbiedad=?, conforme=?, desviaciones=?, analista=? WHERE id=?",
        (fecha, hora, valores.get("ph"), valores.get("tds"), valores.get("conductividad"),
         valores.get("dureza"), valores.get("cloro"), valores.get("ozono"), valores.get("turbiedad"),
         int(ok), "; ".join(desv), analista, reading_id),
    )
    estado = reevaluar_lote(conn, r["lote_id"])
    return {"conforme": ok, "desviaciones": desv, "estado_lote": estado, "lote_id": r["lote_id"]}


def eliminar_qc_lectura(conn, reading_id: int) -> None:
    r = conn.execute("SELECT lote_id FROM qc_lecturas WHERE id=?", (reading_id,)).fetchone()
    if not r:
        raise BusinessError("Lectura QC no encontrada.")
    conn.execute("DELETE FROM qc_lecturas WHERE id=?", (reading_id,))
    reevaluar_lote(conn, r["lote_id"])


def actualizar_micro(conn, micro_id: int, data: Dict[str, Any]) -> bool:
    prev = conn.execute("SELECT lote_id FROM micro_analisis WHERE id=?", (micro_id,)).fetchone()
    if not prev:
        raise BusinessError("Ensayo microbiológico no encontrado.")
    desv = []
    for k, (nombre, unidad, lim) in LIMITES_MICRO.items():
        v = data.get(k)
        if v is not None and v > lim:
            desv.append(f"{nombre} {v:g} {unidad} (límite {lim:g})")
    ok = not desv
    obs = data.get("observaciones") or ""
    if desv:
        obs = ("; ".join(desv) + (" · " + obs if obs else ""))
    new_lote_id = data.get("lote_id")
    conn.execute(
        "UPDATE micro_analisis SET lote_id=?,fecha=?,laboratorio=?,acreditado=?,informe=?,"
        "coliformes_totales=?,coliformes_termotolerantes=?,e_coli=?,pseudomonas=?,heterotrofos=?,"
        "conforme=?,observaciones=? WHERE id=?",
        (new_lote_id, data["fecha"], data.get("laboratorio"), int(bool(data.get("acreditado", True))),
         data.get("informe"), data.get("coliformes_totales"), data.get("coliformes_termotolerantes"),
         data.get("e_coli"), data.get("pseudomonas"), data.get("heterotrofos"), int(ok), obs, micro_id),
    )
    for lid in {prev["lote_id"], new_lote_id}:
        if lid:
            reevaluar_lote(conn, int(lid))
    return ok


def eliminar_micro(conn, micro_id: int) -> None:
    prev = conn.execute("SELECT lote_id FROM micro_analisis WHERE id=?", (micro_id,)).fetchone()
    if not prev:
        raise BusinessError("Ensayo microbiológico no encontrado.")
    conn.execute("DELETE FROM micro_analisis WHERE id=?", (micro_id,))
    if prev["lote_id"]:
        reevaluar_lote(conn, int(prev["lote_id"]))


def actualizar_descarga(conn, log_id: int, data: Dict[str, Any]) -> bool:
    if not conn.execute("SELECT id FROM descargas WHERE id=?", (log_id,)).fetchone():
        raise BusinessError("Registro de descarga no encontrado.")
    ok = True
    for k, (mn, mx) in LIMITES_VMA.items():
        v = data.get(k)
        if v is None:
            continue
        if (mn is not None and v < mn) or (mx is not None and v > mx):
            ok = False
    conn.execute(
        "UPDATE descargas SET fecha=?,lote_id=?,volumen_m3=?,destino=?,ph=?,temperatura=?,sst=?,aceites=?,"
        "dbo=?,conforme=?,observaciones=? WHERE id=?",
        (data["fecha"], data.get("lote_id"), data.get("volumen_m3"), data.get("destino"), data.get("ph"),
         data.get("temperatura"), data.get("sst"), data.get("aceites"), data.get("dbo"), int(ok),
         data.get("observaciones"), log_id),
    )
    return ok


def eliminar_descarga(conn, log_id: int) -> None:
    conn.execute("DELETE FROM descargas WHERE id=?", (log_id,))


def crear_prestamo(conn, d: Dict[str, Any]) -> int:
    parse_date(d["fecha_desembolso"])
    monto = float(d["monto"])
    plazo = int(d["plazo_meses"])
    tasa_anual = float(d.get("tasa_anual") or 0.0)
    if monto <= 0 or plazo <= 0:
        raise BusinessError("El monto y el plazo en meses deben ser mayores a cero.")
    if tasa_anual < 0:
        raise BusinessError("La tasa anual no puede ser negativa.")

    pid = conn.execute(
        "INSERT INTO prestamos(nombre, tipo, entidad, fecha_desembolso, monto, tasa_anual, plazo_meses, observaciones) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (d["nombre"].strip(), d.get("tipo") or "BANCARIO", d.get("entidad") or "", d["fecha_desembolso"],
         r2(monto), round(tasa_anual, 4), plazo, d.get("observaciones") or ""),
    ).lastrowid

    f_des = parse_date(d["fecha_desembolso"])
    i_mensual = (1 + tasa_anual / 100.0) ** (1 / 12) - 1 if tasa_anual > 0 else 0.0
    if i_mensual > 0:
        cuota_fija = monto * i_mensual / (1 - (1 + i_mensual) ** (-plazo))
    else:
        cuota_fija = monto / plazo

    saldo = monto
    for k in range(1, plazo + 1):
        vence = _add_months(f_des, k).isoformat()
        interes = r2(saldo * i_mensual)
        if k == plazo:
            amort = r2(saldo)
            cuota_tot = r2(amort + interes)
            saldo_fin = 0.0
        else:
            cuota_tot = r2(cuota_fija)
            amort = r2(cuota_tot - interes)
            saldo_fin = r2(max(0.0, saldo - amort))
        conn.execute(
            "INSERT INTO prestamo_cuotas(prestamo_id, nro_cuota, fecha_vencimiento, saldo_inicial, amortizacion, "
            "interes, cuota_total, saldo_final, estado) VALUES (?,?,?,?,?,?,?,?,'PENDIENTE')",
            (pid, k, vence, r2(saldo), amort, interes, cuota_tot, saldo_fin),
        )
        saldo = saldo_fin
    return pid


def pagar_cuota_prestamo(conn, cuota_id: int, fecha_pago: str, medio_pago: str = "TRANSFERENCIA") -> None:
    parse_date(fecha_pago)
    c = conn.execute("SELECT * FROM prestamo_cuotas WHERE id=?", (cuota_id,)).fetchone()
    if not c:
        raise BusinessError("Cuota no encontrada.")
    if c["estado"] == "PAGADA":
        raise BusinessError("La cuota ya figura pagada.")
    conn.execute("UPDATE prestamo_cuotas SET estado='PAGADA', fecha_pago=?, medio_pago=? WHERE id=?",
                 (fecha_pago, medio_pago, cuota_id))
    pend = conn.execute("SELECT COUNT(*) FROM prestamo_cuotas WHERE prestamo_id=? AND estado='PENDIENTE'",
                        (c["prestamo_id"],)).fetchone()[0]
    if pend == 0:
        conn.execute("UPDATE prestamos SET estado='CANCELADO' WHERE id=?", (c["prestamo_id"],))


def revertir_pago_cuota_prestamo(conn, cuota_id: int) -> None:
    c = conn.execute("SELECT * FROM prestamo_cuotas WHERE id=?", (cuota_id,)).fetchone()
    if not c:
        raise BusinessError("Cuota no encontrada.")
    if c["estado"] != "PAGADA":
        raise BusinessError("La cuota no figura pagada.")
    conn.execute(
        "UPDATE prestamo_cuotas SET estado='PENDIENTE', fecha_pago=NULL, medio_pago=NULL WHERE id=?",
        (cuota_id,),
    )
    conn.execute("UPDATE prestamos SET estado='ACTIVO' WHERE id=?", (c["prestamo_id"],))


def eliminar_prestamo(conn, prestamo_id: int) -> None:
    if not conn.execute("SELECT id FROM prestamos WHERE id=?", (prestamo_id,)).fetchone():
        raise BusinessError("Préstamo no encontrado.")
    conn.execute("DELETE FROM prestamos WHERE id=?", (prestamo_id,))


def listar_prestamos(conn) -> List[Dict[str, Any]]:
    data = rows(conn.execute("SELECT * FROM prestamos ORDER BY fecha_desembolso DESC, id DESC"))
    cuotas = defaultdict(list)
    for q in rows(conn.execute("SELECT * FROM prestamo_cuotas ORDER BY nro_cuota")):
        cuotas[q["prestamo_id"]].append(q)
    for p in data:
        qs = cuotas.get(p["id"], [])
        p["cuotas"] = qs
        p["pagado_capital"] = r2(sum(q["amortizacion"] for q in qs if q["estado"] == "PAGADA"))
        p["saldo_capital"] = r2(p["monto"] - p["pagado_capital"])
        p["interes_total"] = r2(sum(q["interes"] for q in qs))
    return data


def registrar_pago_personal(conn, d: Dict[str, Any]) -> int:
    parse_date(d["fecha_pago"])
    base = float(d.get("monto_base") or 0)
    bono = float(d.get("bonificacion") or 0)
    desc = float(d.get("descuento") or 0)
    neto = r2(base + bono - desc)
    if neto <= 0:
        raise BusinessError("El neto a pagar del trabajador debe ser mayor a cero.")
    centro = d.get("centro_costo") or "PLANTA_COGS"
    cat = ("COGS - Mano de obra directa (planilla operarios)" if centro == "PLANTA_COGS"
           else "OPEX - Planilla administrativa y reparto (sueldos, EsSalud, beneficios)")
    medio = d.get("medio_pago") or "TRANSFERENCIA"
    compra_id = crear_compra(conn, {
        "fecha": d["fecha_pago"],
        "tipo_doc": "PLA",
        "serie": "PLAME",
        "numero": d["periodo"].replace("-", ""),
        "prov_doc_tipo": "1" if d.get("dni") else "0",
        "prov_doc_num": d.get("dni") or "-",
        "prov_nombre": d["empleado"].strip(),
        "categoria": cat,
        "descripcion": f"{d.get('tipo_pago') or 'SALARIO'} {d['periodo']} · {d.get('cargo') or ''} (Base {base:.2f} + Bono {bono:.2f} - Desc {desc:.2f})",
        "total": neto,
        "medio_pago": medio,
        "nro_operacion": d.get("nro_operacion") or f"PLA-{d['periodo']}",
    })
    return conn.execute(
        "INSERT INTO planilla_pagos(fecha_pago, periodo, empleado, dni, cargo, tipo_pago, centro_costo,"
        "monto_base, bonificacion, descuento, neto_pagar, medio_pago, nro_operacion, compra_id) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (d["fecha_pago"], d["periodo"], d["empleado"].strip(), d.get("dni") or "", d.get("cargo") or "",
         d.get("tipo_pago") or "SALARIO", centro, r2(base), r2(bono), r2(desc), neto, medio,
         d.get("nro_operacion") or "", compra_id),
    ).lastrowid


def eliminar_pago_personal(conn, pago_id: int) -> None:
    row = conn.execute("SELECT * FROM planilla_pagos WHERE id=?", (pago_id,)).fetchone()
    if not row:
        raise BusinessError("Registro de personal no encontrado.")
    conn.execute("DELETE FROM planilla_pagos WHERE id=?", (pago_id,))
    if row["compra_id"]:
        eliminar_compra(conn, row["compra_id"])


# =============================================================================
# RENTABILIDAD Y COSTO UNITARIO EVOLUTIVO POR PRODUCTO
# =============================================================================
def guardar_config_costo_producto(conn, producto_codigo: str, d: Dict[str, Any]) -> None:
    prods = productos_map(conn)
    cod = (producto_codigo or "").strip().upper()
    if cod not in prods:
        raise BusinessError(f"Producto inválido: {producto_codigo}")
    est = float(d.get("costo_prod_estimado") or 0)
    extra = float(d.get("costo_venta_extra") or 0)
    margen_obj = float(d.get("margen_objetivo_pct") if d.get("margen_objetivo_pct") not in (None, "") else 35.0)
    if est < 0 or extra < 0:
        raise BusinessError("Los costos configurados no pueden ser negativos.")
    if margen_obj < 0 or margen_obj > 95:
        raise BusinessError("El margen objetivo debe estar entre 0% y 95%.")
    notas = (d.get("notas") or "").strip()[:300]
    conn.execute(
        "INSERT INTO producto_costos_config(producto_codigo, costo_prod_estimado, costo_venta_extra, "
        "margen_objetivo_pct, notas, actualizado_en) VALUES (?,?,?,?,?,CURRENT_TIMESTAMP) "
        "ON CONFLICT(producto_codigo) DO UPDATE SET "
        "costo_prod_estimado=excluded.costo_prod_estimado, "
        "costo_venta_extra=excluded.costo_venta_extra, "
        "margen_objetivo_pct=excluded.margen_objetivo_pct, "
        "notas=excluded.notas, "
        "actualizado_en=CURRENT_TIMESTAMP",
        (cod, round(est, 4), round(extra, 4), r2(margen_obj), notas),
    )


def _calcular_rentabilidad_rango(conn, d1: str, d2: str) -> Dict[str, Any]:
    """
    Calcula costo unitario (producción + venta), valor venta neto, márgenes y punto de equilibrio
    por cada producto activo en el rango [d1, d2], combinando automáticamente datos reales de
    Kardex/Lotes/Compras/Ventas con parámetros base configurados cuando aún no hay historial real.
    """
    prods = productos_map(conn, solo_activos=True)
    items_by_code = {r["codigo"]: dict(r) for r in conn.execute("SELECT * FROM items")}
    cfgs = {r["producto_codigo"]: dict(r) for r in conn.execute("SELECT * FROM producto_costos_config")}

    prod_real = {
        r["producto"]: dict(r)
        for r in conn.execute(
            "SELECT ll.producto, COALESCE(SUM(ll.cantidad),0) AS unidades_prod, "
            "COALESCE(SUM(ll.merma),0) AS merma_prod, "
            "COALESCE(SUM(ll.cantidad * ll.costo_unit),0) AS costo_lote_total "
            "FROM lote_lineas ll JOIN lotes l ON l.id=ll.lote_id "
            "WHERE l.fecha BETWEEN ? AND ? GROUP BY ll.producto",
            (d1, d2),
        )
    }
    vent_real = {
        r["producto"]: dict(r)
        for r in conn.execute(
            "SELECT vi.producto, COALESCE(SUM(vi.cantidad),0) AS unidades_vendidas, "
            "COALESCE(SUM(vi.bonificacion_unidades),0) AS bono_unidades, "
            "COALESCE(SUM(vi.subtotal),0) AS ingresos_brutos, "
            "COALESCE(SUM(vi.cantidad * vi.costo_unit),0) AS costo_venta_kardex "
            "FROM venta_items vi JOIN ventas v ON v.id=vi.venta_id "
            "WHERE v.fecha BETWEEN ? AND ? GROUP BY vi.producto",
            (d1, d2),
        )
    }
    # v6.6.0: incluir producción y ventas reales de Hielo (entregadas y no convertidas a oficial)
    for r in conn.execute(
        "SELECT producto, COALESCE(SUM(cantidad),0) AS unidades_prod "
        "FROM hielo_stock_mov WHERE tipo='PRODUCCION' AND fecha BETWEEN ? AND ? GROUP BY producto",
        (d1, d2),
    ):
        cod_h = r["producto"]
        if cod_h in prod_real:
            prod_real[cod_h]["unidades_prod"] = float(prod_real[cod_h].get("unidades_prod") or 0) + float(r["unidades_prod"] or 0)
        else:
            prod_real[cod_h] = {
                "producto": cod_h,
                "unidades_prod": float(r["unidades_prod"] or 0),
                "merma_prod": 0.0,
                "costo_lote_total": 0.0,
            }
    for r in conn.execute(
        "SELECT producto, COALESCE(SUM(cantidad),0) AS unidades_vendidas, "
        "COALESCE(SUM(bonificacion),0) AS bono_unidades, "
        "COALESCE(SUM(total),0) AS ingresos_brutos "
        "FROM hielo_ventas "
        "WHERE COALESCE(anulada,0)=0 AND COALESCE(estado_entrega,'ENTREGADO')='ENTREGADO' "
        "AND venta_oficial_id IS NULL AND fecha BETWEEN ? AND ? GROUP BY producto",
        (d1, d2),
    ):
        cod_h = r["producto"]
        if cod_h in vent_real:
            vent_real[cod_h]["unidades_vendidas"] = float(vent_real[cod_h].get("unidades_vendidas") or 0) + float(r["unidades_vendidas"] or 0)
            vent_real[cod_h]["bono_unidades"] = float(vent_real[cod_h].get("bono_unidades") or 0) + float(r["bono_unidades"] or 0)
            vent_real[cod_h]["ingresos_brutos"] = float(vent_real[cod_h].get("ingresos_brutos") or 0) + float(r["ingresos_brutos"] or 0)
        else:
            vent_real[cod_h] = {
                "producto": cod_h,
                "unidades_vendidas": float(r["unidades_vendidas"] or 0),
                "bono_unidades": float(r["bono_unidades"] or 0),
                "ingresos_brutos": float(r["ingresos_brutos"] or 0),
                "costo_venta_kardex": 0.0,
            }

    g = gastos_por_periodo(conn, d1, d2)
    depr = depreciacion_rango(conn, d1, d2)
    total_cif = r2(g["COGS"] + depr)
    total_opex = r2(g["OPEX"] + g["NO_DEDUCIBLE"])

    # Pesos de prorrateo CIF (por litros producidos en productos producibles, fallback a litros vendidos)
    litros_prod_map: Dict[str, float] = {}
    litros_vent_prod_map: Dict[str, float] = {}
    for cod, p in prods.items():
        if p.get("producible"):
            lit = max(float(p.get("litros") or 0), 1.0)
            u_p = float(prod_real.get(cod, {}).get("unidades_prod") or 0)
            u_v = float(vent_real.get(cod, {}).get("unidades_vendidas") or 0)
            litros_prod_map[cod] = u_p * lit
            litros_vent_prod_map[cod] = u_v * lit
    tot_lit_prod = sum(litros_prod_map.values())
    tot_lit_vent_prod = sum(litros_vent_prod_map.values())

    # Pesos de prorrateo OPEX (participación en ingresos netos reales)
    ing_neto_map: Dict[str, float] = {}
    for cod in prods:
        ing_b = float(vent_real.get(cod, {}).get("ingresos_brutos") or 0)
        ing_neto_map[cod] = ing_b / (1 + IGV_RATE)
    tot_ing_neto = sum(ing_neto_map.values())

    filas: List[Dict[str, Any]] = []
    for cod, p in prods.items():
        c_cfg = cfgs.get(cod, {})
        est_prod = float(c_cfg.get("costo_prod_estimado") or 0.0)
        extra_venta = float(c_cfg.get("costo_venta_extra") or 0.0)
        margen_obj = float(c_cfg.get("margen_objetivo_pct") if c_cfg.get("margen_objetivo_pct") is not None else 35.0)
        notas = c_cfg.get("notas") or ""

        # Desglose BOM / Kardex actual
        bom_detalle: List[Dict[str, Any]] = []
        costo_bom_actual = 0.0
        if cod in VENTA_DIRECTA_ITEM:
            it = items_by_code.get(VENTA_DIRECTA_ITEM[cod])
            if it:
                cu = float(it.get("costo_promedio") or 0.0)
                costo_bom_actual = cu
                bom_detalle.append({
                    "item_codigo": it["codigo"], "item_nombre": it["nombre"],
                    "unidad": it["unidad"], "cantidad": 1.0,
                    "costo_unit": round(cu, 4), "subtotal": round(cu, 4),
                })
        else:
            for item_cod, qty in bom_de_producto(conn, cod):
                it = items_by_code.get(item_cod)
                cu = float(it.get("costo_promedio") or 0.0) if it else 0.0
                sub = round(qty * cu, 4)
                costo_bom_actual += sub
                bom_detalle.append({
                    "item_codigo": item_cod,
                    "item_nombre": it["nombre"] if it else item_cod,
                    "unidad": it["unidad"] if it else "und",
                    "cantidad": qty, "costo_unit": round(cu, 4), "subtotal": sub,
                })

        pr = prod_real.get(cod, {})
        vr = vent_real.get(cod, {})
        u_prod = int(pr.get("unidades_prod") or 0)
        merma_prod = int(pr.get("merma_prod") or 0)
        u_vend = int(vr.get("unidades_vendidas") or 0)
        u_bono = int(vr.get("bono_unidades") or 0)

        costo_lote_unit = (float(pr.get("costo_lote_total") or 0.0) / u_prod) if u_prod > 0 else 0.0
        costo_kardex_venta_unit = (float(vr.get("costo_venta_kardex") or 0.0) / u_vend) if u_vend > 0 else 0.0

        # Prioridad de costo directo: 1) Lotes reales del periodo, 2) Costo venta registrado, 3) Kardex BOM actual, 4) Estimado manual
        if u_prod > 0 and costo_lote_unit > 0:
            costo_mat_unit = costo_lote_unit
            fuente_mat = "REAL_LOTE"
        elif u_vend > 0 and costo_kardex_venta_unit > 0:
            costo_mat_unit = costo_kardex_venta_unit
            fuente_mat = "REAL_KARDEX"
        elif costo_bom_actual > 0:
            costo_mat_unit = costo_bom_actual
            fuente_mat = "REAL_KARDEX"
        elif est_prod > 0:
            costo_mat_unit = est_prod
            fuente_mat = "ESTIMADO"
        else:
            costo_mat_unit = 0.0
            fuente_mat = "SIN_DATOS"

        # Prorrateo de Costos Indirectos de Planta (COGS + Depreciación)
        cif_asignado = 0.0
        if p.get("producible") and total_cif > 0:
            if tot_lit_prod > 0:
                cif_asignado = total_cif * (litros_prod_map[cod] / tot_lit_prod)
            elif tot_lit_vent_prod > 0:
                cif_asignado = total_cif * (litros_vent_prod_map[cod] / tot_lit_vent_prod)
        base_und_cif = u_prod if u_prod > 0 else u_vend
        costo_cif_unit = (cif_asignado / base_und_cif) if base_und_cif > 0 else 0.0

        costo_prod_unit = costo_mat_unit + costo_cif_unit

        # Prorrateo de OPEX (gastos administrativos/comerciales) + costo extra de reparto por unidad
        ingresos_brutos = float(vr.get("ingresos_brutos") or 0.0)
        ingresos_netos = ing_neto_map[cod]
        opex_asignado = (total_opex * (ingresos_netos / tot_ing_neto)) if (tot_ing_neto > 0 and u_vend > 0) else 0.0
        opex_unit = (opex_asignado / u_vend) if u_vend > 0 else 0.0
        costo_venta_unit = opex_unit + extra_venta

        costo_total_unit = costo_prod_unit + costo_venta_unit

        if u_vend > 0:
            precio_bruto_unit = ingresos_brutos / u_vend
            precio_neto_unit = ingresos_netos / u_vend
            precio_fuente = "REAL_VENTAS"
        else:
            tar_precio, precio_fuente = precio_referencia_producto(conn, cod, 1)
            precio_bruto_unit = float(tar_precio or 0.0)
            precio_neto_unit = precio_bruto_unit / (1 + IGV_RATE)

        margen_bruto_unit = precio_neto_unit - costo_prod_unit
        margen_bruto_pct = ((margen_bruto_unit / precio_neto_unit) * 100.0) if precio_neto_unit > 0 else 0.0
        margen_neto_unit = precio_neto_unit - costo_total_unit
        margen_neto_pct = ((margen_neto_unit / precio_neto_unit) * 100.0) if precio_neto_unit > 0 else 0.0
        utilidad_total = margen_neto_unit * u_vend

        costo_variable_unit = round(costo_mat_unit + extra_venta, 4)
        margen_contribucion_unit = r2(precio_neto_unit - costo_variable_unit)
        margen_contribucion_pct = r2((margen_contribucion_unit / precio_neto_unit) * 100.0) if precio_neto_unit > 0 else 0.0
        costos_fijos_asig = r2(cif_asignado + opex_asignado)
        punto_equilibrio_und = (
            math.ceil(costos_fijos_asig / margen_contribucion_unit)
            if (costos_fijos_asig > 0 and margen_contribucion_unit > 0) else 0
        )
        venta_equilibrio_neta = (
            r2(costos_fijos_asig / (margen_contribucion_unit / precio_neto_unit))
            if (costos_fijos_asig > 0 and margen_contribucion_unit > 0 and precio_neto_unit > 0) else 0.0
        )
        venta_equilibrio_igv = r2(venta_equilibrio_neta * (1 + IGV_RATE))
        precio_equilibrio_neto = (
            round(costo_variable_unit + (costos_fijos_asig / u_vend), 4)
            if u_vend > 0 else round(costo_total_unit, 4)
        )
        precio_equilibrio_igv = r2(precio_equilibrio_neto * (1 + IGV_RATE))
        brecha_precio_igv = r2(precio_bruto_unit - precio_equilibrio_igv) if precio_equilibrio_igv > 0 else 0.0

        precio_sugerido_igv = 0.0
        if precio_equilibrio_neto > 0 and margen_obj < 95:
            precio_sugerido_igv = r2((precio_equilibrio_neto / (1.0 - margen_obj / 100.0)) * (1 + IGV_RATE))

        if fuente_mat == "SIN_DATOS" and costo_total_unit == 0:
            fuente = "SIN_DATOS"
        elif fuente_mat == "ESTIMADO" and costo_cif_unit == 0 and opex_unit == 0:
            fuente = "ESTIMADO"
        elif fuente_mat.startswith("REAL") and extra_venta == 0:
            fuente = "REAL"
        else:
            fuente = "MIXTO"

        if costo_total_unit == 0:
            estado = "SIN_COSTO"
        elif margen_neto_pct >= margen_obj:
            estado = "OPTIMO"
        elif margen_neto_pct > 0:
            estado = "AJUSTADO"
        else:
            estado = "PERDIDA"

        filas.append({
            "codigo": cod,
            "nombre": p["nombre"],
            "litros": float(p.get("litros") or 0.0),
            "producible": bool(p.get("producible")),
            "unidades_producidas": u_prod,
            "merma_producida": merma_prod,
            "unidades_vendidas": u_vend,
            "bono_unidades": u_bono,
            "ingresos_brutos": r2(ingresos_brutos),
            "ingresos_netos": r2(ingresos_netos),
            "costo_materiales_unit": round(costo_mat_unit, 4),
            "costo_bom_actual": round(costo_bom_actual, 4),
            "costo_cif_unit": round(costo_cif_unit, 4),
            "costo_prod_unit": round(costo_prod_unit, 4),
            "costo_opex_unit": round(opex_unit, 4),
            "costo_venta_extra": round(extra_venta, 4),
            "costo_venta_unit": round(costo_venta_unit, 4),
            "costo_total_unit": round(costo_total_unit, 4),
            "costo_prod_estimado": round(est_prod, 4),
            "margen_objetivo_pct": r2(margen_obj),
            "notas": notas,
            "precio_bruto_unit": r2(precio_bruto_unit),
            "precio_neto_unit": r2(precio_neto_unit),
            "precio_fuente": precio_fuente,
            "margen_bruto_unit": r2(margen_bruto_unit),
            "margen_bruto_pct": r2(margen_bruto_pct),
            "margen_neto_unit": r2(margen_neto_unit),
            "margen_neto_pct": r2(margen_neto_pct),
            "utilidad_total": r2(utilidad_total),
            "precio_sugerido_igv": precio_sugerido_igv,
            "costo_variable_unit": costo_variable_unit,
            "margen_contribucion_unit": margen_contribucion_unit,
            "margen_contribucion_pct": margen_contribucion_pct,
            "costos_fijos_asig": costos_fijos_asig,
            "punto_equilibrio_und": punto_equilibrio_und,
            "venta_equilibrio_neta": venta_equilibrio_neta,
            "venta_equilibrio_igv": venta_equilibrio_igv,
            "precio_equilibrio_neto": precio_equilibrio_neto,
            "precio_equilibrio_igv": precio_equilibrio_igv,
            "brecha_precio_igv": brecha_precio_igv,
            "cif_asignado": r2(cif_asignado),
            "opex_asignado": r2(opex_asignado),
            "fuente_mat": fuente_mat,
            "fuente": fuente,
            "estado": estado,
            "bom_detalle": bom_detalle,
        })

    costos_fijos_totales = r2(total_cif + total_opex)
    costos_variables_totales = r2(sum(f["costo_variable_unit"] * f["unidades_vendidas"] for f in filas))
    ing_netos_tot = r2(sum(f["ingresos_netos"] for f in filas))
    ing_brutos_tot = r2(sum(f["ingresos_brutos"] for f in filas))
    mc_total = r2(ing_netos_tot - costos_variables_totales)

    if ing_netos_tot > 0 and mc_total > 0:
        mc_ratio = mc_total / ing_netos_tot
        mc_fuente = "REAL_MEZCLA"
    else:
        ratios_validos = [
            f["margen_contribucion_pct"] / 100.0
            for f in filas
            if f["precio_neto_unit"] > 0 and f["margen_contribucion_unit"] > 0
        ]
        if ratios_validos:
            mc_ratio = sum(ratios_validos) / len(ratios_validos)
            mc_fuente = "ESTIMADO_TARIFARIO"
        else:
            mc_ratio = 0.0
            mc_fuente = "SIN_DATOS"

    v_eq_neta = r2(costos_fijos_totales / mc_ratio) if (costos_fijos_totales > 0 and mc_ratio > 0) else 0.0
    v_eq_igv = r2(v_eq_neta * (1 + IGV_RATE))
    avance_pct = r2((ing_netos_tot / v_eq_neta) * 100.0) if v_eq_neta > 0 else 0.0
    falta_neta = r2(max(0.0, v_eq_neta - ing_netos_tot))
    falta_igv = r2(max(0.0, v_eq_igv - ing_brutos_tot))
    excedente_neto = r2(max(0.0, ing_netos_tot - v_eq_neta)) if v_eq_neta > 0 else 0.0

    if v_eq_neta > 0 and ing_netos_tot >= v_eq_neta:
        eq_estado = "SUPERADO"
    elif v_eq_neta > 0 and ing_netos_tot > 0:
        eq_estado = "EN_CAMINO"
    elif v_eq_neta > 0:
        eq_estado = "PENDIENTE"
    else:
        eq_estado = "SIN_DATOS"

    equilibrio = {
        "costos_fijos": costos_fijos_totales,
        "costos_variables": costos_variables_totales,
        "ingresos_netos": ing_netos_tot,
        "ingresos_brutos": ing_brutos_tot,
        "margen_contribucion_total": mc_total,
        "mc_ponderado_pct": r2(mc_ratio * 100.0),
        "mc_fuente": mc_fuente,
        "venta_equilibrio_neta": v_eq_neta,
        "venta_equilibrio_igv": v_eq_igv,
        "avance_pct": avance_pct,
        "falta_vender_neta": falta_neta,
        "falta_vender_igv": falta_igv,
        "excedente_neto": excedente_neto,
        "estado": eq_estado,
    }

    return {
        "d1": d1, "d2": d2,
        "total_cif": total_cif, "total_opex": total_opex,
        "cogs_compras": r2(g["COGS"]), "depreciacion": r2(depr),
        "equilibrio": equilibrio,
        "filas": filas,
    }


def sincronizar_historial_costos(conn, periodos_subset: Optional[List[str]] = None) -> int:
    """Recalcula y actualiza mes a mes la tabla `producto_costos_historial` con los costos reales/estimados."""
    periodos = periodos_subset if periodos_subset is not None else periodos_activos(conn)
    act = 0
    for p in periodos:
        d1, d2 = rango_periodo(p)
        calc = _calcular_rentabilidad_rango(conn, d1, d2)
        for f in calc["filas"]:
            conn.execute(
                "INSERT INTO producto_costos_historial("
                "periodo, producto_codigo, unidades_producidas, unidades_vendidas, "
                "costo_materiales_unit, costo_cif_unit, costo_prod_unit, costo_venta_unit, "
                "costo_total_unit, precio_neto_unit, precio_bruto_unit, margen_bruto_unit, "
                "margen_neto_unit, margen_neto_pct, utilidad_total, fuente, actualizado_en"
                ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP) "
                "ON CONFLICT(periodo, producto_codigo) DO UPDATE SET "
                "unidades_producidas=excluded.unidades_producidas, "
                "unidades_vendidas=excluded.unidades_vendidas, "
                "costo_materiales_unit=excluded.costo_materiales_unit, "
                "costo_cif_unit=excluded.costo_cif_unit, "
                "costo_prod_unit=excluded.costo_prod_unit, "
                "costo_venta_unit=excluded.costo_venta_unit, "
                "costo_total_unit=excluded.costo_total_unit, "
                "precio_neto_unit=excluded.precio_neto_unit, "
                "precio_bruto_unit=excluded.precio_bruto_unit, "
                "margen_bruto_unit=excluded.margen_bruto_unit, "
                "margen_neto_unit=excluded.margen_neto_unit, "
                "margen_neto_pct=excluded.margen_neto_pct, "
                "utilidad_total=excluded.utilidad_total, "
                "fuente=excluded.fuente, "
                "actualizado_en=CURRENT_TIMESTAMP",
                (
                    p, f["codigo"], f["unidades_producidas"], f["unidades_vendidas"],
                    f["costo_materiales_unit"], f["costo_cif_unit"], f["costo_prod_unit"],
                    f["costo_venta_unit"], f["costo_total_unit"], f["precio_neto_unit"],
                    f["precio_bruto_unit"], f["margen_bruto_unit"], f["margen_neto_unit"],
                    f["margen_neto_pct"], f["utilidad_total"], f["fuente"],
                ),
            )
            act += 1
    return act


def analisis_rentabilidad_productos(
    conn, anio: Optional[int] = None, periodo: str = "ANUAL", producto_sel: Optional[str] = None,
) -> Dict[str, Any]:
    anios = anios_disponibles(conn)
    anio = anio if anio in anios else anio_predeterminado(conn)
    periodos = periodos_activos(conn)
    tiene_hist = conn.execute("SELECT COUNT(*) FROM producto_costos_historial").fetchone()[0] > 0
    if tiene_hist:
        subset = [p for p in periodos if p.startswith(str(anio))]
        if periodos and periodos[-1] not in subset:
            subset.append(periodos[-1])
        sincronizar_historial_costos(conn, periodos_subset=subset)
    else:
        sincronizar_historial_costos(conn, periodos_subset=periodos)

    if periodo and periodo != "ANUAL" and periodo in periodos:
        d1, d2 = rango_periodo(periodo)
        sel_periodo = periodo
    else:
        d1, d2 = f"{anio}-01-01", f"{anio}-12-31"
        sel_periodo = "ANUAL"

    calc = _calcular_rentabilidad_rango(conn, d1, d2)
    hist_all = rows(conn.execute(
        "SELECT h.*, COALESCE(p.nombre, h.producto_codigo) AS producto_nombre "
        "FROM producto_costos_historial h "
        "LEFT JOIN productos p ON p.codigo=h.producto_codigo "
        "ORDER BY h.periodo ASC, h.producto_codigo ASC"
    ))

    # Calcular tendencia de costo unitario por producto (último mes con costo vs mes anterior con costo)
    por_prod: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for h in hist_all:
        por_prod[h["producto_codigo"]].append(h)

    for f in calc["filas"]:
        serie = [x for x in por_prod.get(f["codigo"], []) if (x["costo_total_unit"] or 0) > 0]
        if len(serie) >= 2:
            prev, ult = serie[-2], serie[-1]
            delta_pct = ((ult["costo_total_unit"] - prev["costo_total_unit"]) / prev["costo_total_unit"]) * 100.0
            f["delta_costo_pct"] = r2(delta_pct)
            f["delta_margen_pts"] = r2(ult["margen_neto_pct"] - prev["margen_neto_pct"])
        else:
            f["delta_costo_pct"] = None
            f["delta_margen_pts"] = None

    codigos = [f["codigo"] for f in calc["filas"]]
    sel_prod = producto_sel if producto_sel in codigos else (codigos[0] if codigos else "")
    serie_sel = por_prod.get(sel_prod, [])

    chart_evolucion = {
        "labels": [f"{x['periodo'][:4]}-{x['periodo'][4:]}" for x in serie_sel],
        "costo_prod": [round(float(x["costo_prod_unit"] or 0), 4) for x in serie_sel],
        "costo_venta": [round(float(x["costo_venta_unit"] or 0), 4) for x in serie_sel],
        "costo_total": [round(float(x["costo_total_unit"] or 0), 4) for x in serie_sel],
        "precio_neto": [round(float(x["precio_neto_unit"] or 0), 2) for x in serie_sel],
        "margen_pct": [round(float(x["margen_neto_pct"] or 0), 2) for x in serie_sel],
    }

    ing_neto_tot = r2(sum(f["ingresos_netos"] for f in calc["filas"]))
    util_tot = r2(sum(f["utilidad_total"] for f in calc["filas"]))
    costo_asig_tot = r2(ing_neto_tot - util_tot) if ing_neto_tot > 0 else 0.0
    margen_global = r2((util_tot / ing_neto_tot) * 100.0) if ing_neto_tot > 0 else 0.0

    con_ventas = [f for f in calc["filas"] if f["unidades_vendidas"] > 0]
    con_costo = [f for f in calc["filas"] if f["costo_total_unit"] > 0]
    pool_top = con_ventas or con_costo
    top_prod = max(pool_top, key=lambda x: (x["utilidad_total"], x["margen_neto_pct"]), default=None)
    low_prod = min(con_costo, key=lambda x: x["margen_neto_pct"], default=None)

    return {
        "anio": anio,
        "anios": anios,
        "periodos": periodos,
        "sel_periodo": sel_periodo,
        "sel_producto": sel_prod,
        "filas": calc["filas"],
        "equilibrio": calc["equilibrio"],
        "historial": list(reversed(hist_all)),
        "chart_evolucion": chart_evolucion,
        "resumen": {
            "ingresos_netos": ing_neto_tot,
            "costo_total": costo_asig_tot,
            "utilidad_total": util_tot,
            "margen_global_pct": margen_global,
            "total_cif": calc["total_cif"],
            "total_opex": calc["total_opex"],
            "cogs_compras": calc["cogs_compras"],
            "depreciacion": calc["depreciacion"],
            "equilibrio": calc["equilibrio"],
            "top_prod": top_prod,
            "low_prod": low_prod,
            "productos_con_costo": len(con_costo),
        },
    }


# =============================================================================
# MÓDULO INDEPENDIENTE: NEGOCIO HIELO (1.5 KG Y 3 KG)
# Totalmente aislado de ventas/compras/flujo/tributos de la empresa.
# =============================================================================
HIELO_MOV_ENTRADAS = {"PRODUCCION", "COMPRA_STOCK", "AJUSTE_ENTRADA", "DEVOLUCION_VENTA"}
HIELO_MOV_SALIDAS = {"VENTA", "MERMA", "AJUSTE_SALIDA"}


def _sanitizar_maps_hielo(raw: str) -> str:
    s = (raw or "").strip()[:300]
    low = s.lower()
    if low.startswith(("javascript:", "data:", "vbscript:")):
        return ""
    return s


def _parse_hora_token(tok: str) -> Optional[str]:
    """Convierte tokens como '22:00', '22.30', '10pm', '10:30 pm', '6am', '22h' a 'HH:MM'."""
    t = (tok or "").strip().lower().replace("a.m.", "am").replace("p.m.", "pm").replace("hrs", "h").replace("hr", "h")
    m = re.fullmatch(r"(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm|h)?", t)
    if not m:
        return None
    hh = int(m.group(1))
    mm = int(m.group(2) or 0)
    suf = m.group(3) or ""
    if mm < 0 or mm > 59:
        return None
    if suf == "pm":
        if not (1 <= hh <= 12):
            return None
        if hh != 12:
            hh += 12
    elif suf == "am":
        if not (1 <= hh <= 12):
            return None
        if hh == 12:
            hh = 0
    else:
        if not (0 <= hh <= 23):
            return None
    return f"{hh:02d}:{mm:02d}"


def _parse_fecha_corta(iso_s: Optional[str], d_s: Optional[str], m_s: Optional[str], y_s: Optional[str], ref_year: int) -> Optional[str]:
    try:
        if iso_s:
            return date.fromisoformat(iso_s).isoformat()
        if d_s and m_s:
            yy = int(y_s) if y_s else ref_year
            if yy < 100:
                yy += 2000
            return date(yy, int(m_s), int(d_s)).isoformat()
    except ValueError:
        return None
    return None


def analizar_horario_en_notas_hielo(notas: str, fecha_ref: str) -> Dict[str, str]:
    """Extrae fechas y horas de inicio/fin desde el texto de Notas/Lote sin modificar la nota original."""
    vacio = {"fecha_inicio": "", "hora_inicio": "", "fecha_fin": "", "hora_fin": ""}
    txt = (notas or "").strip()
    if not txt:
        return vacio
    try:
        f_ref_dt = parse_date(fecha_ref[:10])
    except BusinessError:
        f_ref_dt = date.today()
    f_ref = f_ref_dt.isoformat()

    # 1) Rango con fecha + hora explícitas (ej: "25/12 22:00 - 26/12 06:00" o "2026-12-25 22:00 a 2026-12-26 06:00")
    t_pat = r"(?:\d{1,2}(?:[:.]\d{2})?\s*(?:am|pm|a\.m\.|p\.m\.|hrs?|h)?)"
    d_pat = r"(?:(\d{4}-\d{2}-\d{2})|(\d{1,2})[/-](\d{1,2})(?:[/-](\d{2,4}))?)"
    sep_pat = r"(?:-|–|—|al|a|hasta|->|→)"
    m_full = re.search(
        rf"{d_pat}\s+({t_pat})\s*{sep_pat}\s*{d_pat}\s+({t_pat})",
        txt,
        flags=re.IGNORECASE,
    )
    if m_full:
        fi = _parse_fecha_corta(m_full.group(1), m_full.group(2), m_full.group(3), m_full.group(4), f_ref_dt.year)
        hi = _parse_hora_token(m_full.group(5))
        ff = _parse_fecha_corta(m_full.group(6), m_full.group(7), m_full.group(8), m_full.group(9), f_ref_dt.year)
        hf = _parse_hora_token(m_full.group(10))
        if fi and ff and hi and hf:
            return {"fecha_inicio": fi, "hora_inicio": hi, "fecha_fin": ff, "hora_fin": hf}

    # 1b) Rango con HORA + FECHA explícitas (ej: "12:54pm 25/12 - 5:30pm 25/12", "5:30am 25/12 - 11:00 pm 25/12")
    m_td = re.search(
        rf"({t_pat})\s+{d_pat}\s*{sep_pat}\s*({t_pat})\s+{d_pat}",
        txt,
        flags=re.IGNORECASE,
    )
    if m_td:
        hi = _parse_hora_token(m_td.group(1))
        fi = _parse_fecha_corta(m_td.group(2), m_td.group(3), m_td.group(4), m_td.group(5), f_ref_dt.year)
        hf = _parse_hora_token(m_td.group(6))
        ff = _parse_fecha_corta(m_td.group(7), m_td.group(8), m_td.group(9), m_td.group(10), f_ref_dt.year)
        if fi and ff and hi and hf:
            return {"fecha_inicio": fi, "hora_inicio": hi, "fecha_fin": ff, "hora_fin": hf}

    # 1c) Rango con una sola fecha ("5:30am 25/12 - 11:00pm" o "5:30am - 11:00pm 25/12")
    m_td1 = re.search(
        rf"({t_pat})\s+{d_pat}\s*{sep_pat}\s*({t_pat})",
        txt,
        flags=re.IGNORECASE,
    )
    if m_td1:
        hi = _parse_hora_token(m_td1.group(1))
        fi = _parse_fecha_corta(m_td1.group(2), m_td1.group(3), m_td1.group(4), m_td1.group(5), f_ref_dt.year)
        hf = _parse_hora_token(m_td1.group(6))
        if fi and hi and hf:
            ff = (date.fromisoformat(fi) + timedelta(days=1)).isoformat() if hf < hi else fi
            return {"fecha_inicio": fi, "hora_inicio": hi, "fecha_fin": ff, "hora_fin": hf}
    m_td2 = re.search(
        rf"({t_pat})\s*{sep_pat}\s*({t_pat})\s+{d_pat}",
        txt,
        flags=re.IGNORECASE,
    )
    if m_td2:
        hi = _parse_hora_token(m_td2.group(1))
        hf = _parse_hora_token(m_td2.group(2))
        ff = _parse_fecha_corta(m_td2.group(3), m_td2.group(4), m_td2.group(5), m_td2.group(6), f_ref_dt.year)
        if ff and hi and hf:
            fi = (date.fromisoformat(ff) - timedelta(days=1)).isoformat() if hf < hi else ff
            return {"fecha_inicio": fi, "hora_inicio": hi, "fecha_fin": ff, "hora_fin": hf}

    # 2) Rango solo horas (ej: "22:00 - 06:00", "10:30pm a 5:30am", "22h a 6h", "inicio 21:00 fin 04:30")
    m_rng = re.search(
        r"(\d{1,2}(?:[:.]\d{2})\s*(?:am|pm|a\.m\.|p\.m\.)?|\d{1,2}\s*(?:am|pm|a\.m\.|p\.m\.|hrs?|h))\s*"
        r"(?:-|–|—|al|a|hasta|->|→|fin\s*:?\s*)\s*"
        r"(\d{1,2}(?:[:.]\d{2})\s*(?:am|pm|a\.m\.|p\.m\.)?|\d{1,2}\s*(?:am|pm|a\.m\.|p\.m\.|hrs?|h))",
        txt,
        flags=re.IGNORECASE,
    )
    if not m_rng:
        # 2b) Rango numérico simple sin sufijo (ej: "22 a 6", "22 - 6", "7 al 14")
        m_rng = re.search(
            r"(?<![/\-\d])(\d{1,2})(?![/\-\d:.])\s*(?:al|a|hasta|->|→|\s+[-–—]\s+)\s*(?<![/\-\d])(\d{1,2})(?![/\-\d:.])",
            txt,
            flags=re.IGNORECASE,
        )
    if m_rng:
        tok1, tok2 = m_rng.group(1), m_rng.group(2)
        hi = _parse_hora_token(tok1)
        hf = _parse_hora_token(tok2)
        if hi and hf:
            fi = f_ref
            ff = (f_ref_dt + timedelta(days=1)).isoformat() if hf < hi else fi
            return {"fecha_inicio": fi, "hora_inicio": hi, "fecha_fin": ff, "hora_fin": hf}

    # 3) Horas sueltas con palabra clave inicio / fin
    m_ini = re.search(
        r"(?:inici[oóa]|empez[oó]|desde|arranc[oó]|prende\w*)\s*:?\s*(\d{1,2}(?:[:.]\d{2})?\s*(?:am|pm|a\.m\.|p\.m\.|hrs?|h)?)",
        txt,
        flags=re.IGNORECASE,
    )
    m_fin = re.search(
        r"(?:fin(?:aliz[oóa])?|termin[oó]|cerr[oó]|apag\w*|hasta)\s*:?\s*(\d{1,2}(?:[:.]\d{2})?\s*(?:am|pm|a\.m\.|p\.m\.|hrs?|h)?)",
        txt,
        flags=re.IGNORECASE,
    )
    hi = _parse_hora_token(m_ini.group(1)) if m_ini else None
    hf = _parse_hora_token(m_fin.group(1)) if m_fin else None
    if hi or hf:
        fi = f_ref if hi else ""
        ff = ""
        if hi and hf:
            ff = (f_ref_dt + timedelta(days=1)).isoformat() if hf < hi else fi
        elif hf:
            ff = f_ref
        return {"fecha_inicio": fi, "hora_inicio": hi or "", "fecha_fin": ff, "hora_fin": hf or ""}

    return vacio


def _validar_hora_hhmm(raw: str, etiqueta: str) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    if re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", s):
        return s
    parsed = _parse_hora_token(s)
    if parsed:
        return parsed
    m_num = re.fullmatch(r"(\d{1,2})(\d{2})", s)
    if m_num:
        hh, mm = int(m_num.group(1)), int(m_num.group(2))
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            return f"{hh:02d}:{mm:02d}"
    raise BusinessError(f"Hora de {etiqueta} inválida ('{s}'). Use formato HH:MM (ej. 07:30 o 22:00).")


def normalizar_y_validar_horario_hielo(
    fecha_mov: str,
    fecha_inicio: str = "",
    hora_inicio: str = "",
    fecha_fin: str = "",
    hora_fin: str = "",
    notas: str = "",
) -> Dict[str, str]:
    fi = (fecha_inicio or "").strip()[:10]
    ff = (fecha_fin or "").strip()[:10]
    hi = _validar_hora_hhmm(hora_inicio, "inicio")
    hf = _validar_hora_hhmm(hora_fin, "fin")

    # Si no ingresó horas manualmente, intentar inferir desde notas sin modificar la nota
    if not hi and not hf and not fi and not ff and (notas or "").strip():
        inf = analizar_horario_en_notas_hielo(notas, fecha_mov)
        fi, hi, ff, hf = inf["fecha_inicio"], inf["hora_inicio"], inf["fecha_fin"], inf["hora_fin"]

    if fi:
        parse_date(fi)
    if ff:
        parse_date(ff)

    if hi and not fi:
        fi = fecha_mov[:10]
    if hf and not ff:
        if hi and fi and hf < hi:
            ff = (parse_date(fi) + timedelta(days=1)).isoformat()
        else:
            ff = fi or fecha_mov[:10]
    if hi and hf and fi and ff:
        dt_i = datetime.strptime(f"{fi} {hi}", "%Y-%m-%d %H:%M")
        dt_f = datetime.strptime(f"{ff} {hf}", "%Y-%m-%d %H:%M")
        if dt_f < dt_i:
            raise BusinessError("La fecha y hora de fin no pueden ser anteriores a la fecha y hora de inicio.")
    return {"fecha_inicio": fi, "hora_inicio": hi, "fecha_fin": ff, "hora_fin": hf}


def calcular_metricas_horario_hielo(m: Dict[str, Any]) -> Dict[str, Any]:
    fi = (m.get("fecha_inicio") or "").strip()[:10]
    hi = (m.get("hora_inicio") or "").strip()[:5]
    ff = (m.get("fecha_fin") or "").strip()[:10]
    hf = (m.get("hora_fin") or "").strip()[:5]
    duracion_min = 0
    duracion_texto = ""
    bolsas_por_hora = 0.0
    es_madrugada = False
    if hi:
        es_madrugada = (hi >= "20:00" or hi < "06:00")
    if fi and ff and ff > fi:
        es_madrugada = True
    if fi and hi and ff and hf:
        try:
            dt_i = datetime.strptime(f"{fi} {hi}", "%Y-%m-%d %H:%M")
            dt_f = datetime.strptime(f"{ff} {hf}", "%Y-%m-%d %H:%M")
            diff = int((dt_f - dt_i).total_seconds() // 60)
            if diff > 0:
                duracion_min = diff
                duracion_texto = f"{diff // 60}h {diff % 60:02d}m"
                cant = int(m.get("cantidad") or 0)
                if cant > 0:
                    bolsas_por_hora = round(cant / (diff / 60.0), 1)
        except ValueError:
            pass
    return {
        "tiene_horario": bool(hi or hf),
        "duracion_min": duracion_min,
        "duracion_texto": duracion_texto,
        "es_madrugada": es_madrugada,
        "bolsas_por_hora": bolsas_por_hora,
    }


def kardex_hielo_enriquecido(conn, limit: int = 60) -> List[Dict[str, Any]]:
    """Movimientos de hielo terminado (más recientes primero) con saldo, horario, duración y rendimiento b/h.

    Fuente única para Almacén y Ventas: incluye fecha/hora de inicio y fin cuando fueron registradas.
    """
    all_movs = rows(conn.execute(
        "SELECT m.*, COALESCE(NULLIF(TRIM(m.ubicacion),''), 'CONGELADORA') AS ubicacion, "
        "COALESCE(mq.nombre, '') AS maquina_nombre "
        "FROM hielo_stock_mov m LEFT JOIN hielo_maquinas mq ON mq.id = m.maquina_id "
        "ORDER BY m.fecha ASC, m.id ASC"
    ))
    saldo: Dict[str, int] = {}
    out: List[Dict[str, Any]] = []
    for m in all_movs:
        prod = m["producto"]
        cant = int(m["cantidad"] or 0)
        es_ent = m["tipo"] in HIELO_MOV_ENTRADAS
        saldo[prod] = saldo.get(prod, 0) + (cant if es_ent else -cant)
        m["signo"] = 1 if es_ent else -1
        m["saldo_resultante"] = saldo[prod]
        m.update(calcular_metricas_horario_hielo(m))
        out.append(m)
    out.reverse()
    return out[: max(1, int(limit))]


def analizar_notas_kardex_hielo(conn) -> Dict[str, int]:
    """Analiza notas/lote ya registradas en hielo_stock_mov sin horario y llena campos de fecha/hora."""
    pendientes = rows(conn.execute(
        "SELECT id, fecha, notas FROM hielo_stock_mov "
        "WHERE venta_id IS NULL "
        "AND (hora_inicio IS NULL OR TRIM(hora_inicio)='') "
        "AND (hora_fin IS NULL OR TRIM(hora_fin)='') "
        "AND notas IS NOT NULL AND TRIM(notas)!=''"
    ))
    actualizados = 0
    for m in pendientes:
        inf = analizar_horario_en_notas_hielo(m["notas"], str(m["fecha"] or "")[:10])
        if inf["hora_inicio"] or inf["hora_fin"]:
            conn.execute(
                "UPDATE hielo_stock_mov SET fecha_inicio=?, hora_inicio=?, fecha_fin=?, hora_fin=? WHERE id=?",
                (inf["fecha_inicio"], inf["hora_inicio"], inf["fecha_fin"], inf["hora_fin"], m["id"]),
            )
            actualizados += 1
    return {"revisados": len(pendientes), "actualizados": actualizados}


def historial_kpi_negocio(
    conn,
    metric: str = "caja",
    agrupacion: str = "dia",
    fase: str = "TODOS",
) -> Dict[str, Any]:
    """Historial consolidado por DÍA o por MES para los indicadores clave del ERP (v8.1.0)."""
    m = (metric or "caja").strip().lower()
    if m not in ("stock", "bolsas", "ingresos", "caja", "empaque"):
        m = "caja"
    agr = "mes" if (agrupacion or "").strip().lower() == "mes" else "dia"
    f_ok = (fase or "TODOS").strip().upper()
    if f_ok not in ("TODOS", "PREOPERATIVO", "OPERATIVO"):
        f_ok = "TODOS"
    k_len = 7 if agr == "mes" else 10
    max_rows = 12 if agr == "mes" else 31

    def _ok_fase(val: Any, default_fase: str) -> bool:
        if f_ok == "TODOS":
            return True
        return (str(val or "").strip().upper() or default_fase) == f_ok

    def _norm_key(fecha_raw: Any) -> str:
        s = str(fecha_raw or "").strip()
        return s[:k_len] if len(s) >= k_len else ""

    if m == "stock":
        agg: Dict[str, Dict[str, int]] = defaultdict(lambda: {"prod": 0, "sal": 0})
        for r in conn.execute("SELECT fecha, tipo, cantidad FROM hielo_stock_mov ORDER BY fecha ASC, id ASC"):
            pk = _norm_key(r["fecha"])
            if not pk:
                continue
            qty = int(r["cantidad"] or 0)
            if r["tipo"] in HIELO_MOV_ENTRADAS:
                agg[pk]["prod"] += qty
            else:
                agg[pk]["sal"] += qty
        saldo_run = 0
        serie_asc = []
        tot_prod = 0
        for pk in sorted(agg.keys()):
            p = agg[pk]["prod"]
            s = agg[pk]["sal"]
            neto = p - s
            saldo_run += neto
            tot_prod += p
            serie_asc.append((pk, p, s, neto, saldo_run))
        serie = list(reversed(serie_asc))[:max_rows]
        max_bar = max([max(abs(x[1]), abs(x[2]), abs(x[4])) for x in serie] or [1])
        st_act = stock_hielo_actual(conn)
        fisico = sum(int(st_act.get(c, {}).get("stock_actual") or 0) for c in ("ICE15KG", "ICE3KG"))
        reserv = sum(int(st_act.get(c, {}).get("stock_reservado") or 0) for c in ("ICE15KG", "ICE3KG"))
        libre = fisico - reserv
        tandas = [x for x in kardex_hielo_enriquecido(conn, limit=60) if not x.get("venta_id")][:20]
        return {
            "metric": "stock",
            "agrupacion": agr,
            "fase": f_ok,
            "titulo": "❄️ Historial de Stock y Producción",
            "subtitulo": "Congeladora 339L · Entradas, salidas y saldo de cierre",
            "resumen": [
                {"label": "Físico actual", "valor": f"{fisico} bol.", "tono": "neu"},
                {"label": "Reservado", "valor": f"{reserv} bol.", "tono": "amb" if reserv > 0 else "neu"},
                {"label": "Libre p/ vender", "valor": f"{libre} bol.", "tono": "neg" if libre < 0 else "pos"},
                {"label": "Total producido", "valor": f"{tot_prod} bol.", "tono": "pos"},
            ],
            "columnas": ["Periodo", "Prod. (+)", "Salidas (−)", "Neto", "Saldo Cierre"],
            "filas": [
                {
                    "periodo": pk,
                    "bar_pct": round(min(100.0, (max(p, 0) / max_bar) * 100.0), 1),
                    "celdas": [f"+{p}", f"-{s}", f"{'+' if neto >= 0 else ''}{neto}", f"{sc} bol."],
                    "tono": "pos" if neto >= 0 else "neg",
                }
                for pk, p, s, neto, sc in serie
            ],
            "tandas_horario": [
                {
                    "id": int(t["id"]),
                    "fecha": t["fecha"],
                    "producto": t["producto"],
                    "tipo": t["tipo"],
                    "cantidad": int(t["cantidad"] or 0),
                    "fecha_inicio": t.get("fecha_inicio") or "",
                    "hora_inicio": t.get("hora_inicio") or "",
                    "fecha_fin": t.get("fecha_fin") or "",
                    "hora_fin": t.get("hora_fin") or "",
                    "duracion_texto": t.get("duracion_texto") or "",
                    "bolsas_por_hora": float(t.get("bolsas_por_hora") or 0.0),
                    "es_madrugada": bool(t.get("es_madrugada")),
                    "tiene_horario": bool(t.get("tiene_horario")),
                    "notas": t.get("notas") or "",
                }
                for t in tandas
            ],
            "cta": {"label": "Ir a Almacén →", "url": "/almacen"},
        }

    if m == "bolsas":
        agg_b: Dict[str, Dict[str, Any]] = defaultdict(lambda: {"n": 0, "b15": 0, "b30": 0, "tot": 0, "imp": 0.0})
        for r in conn.execute(
            "SELECT COALESCE(NULLIF(fecha_entrega_real,''), fecha) AS fref, producto, cantidad, total, "
            "COALESCE(NULLIF(TRIM(periodo_contable),''), 'PREOPERATIVO') AS fase "
            "FROM hielo_ventas WHERE COALESCE(anulada,0)=0 AND COALESCE(estado_entrega,'ENTREGADO')='ENTREGADO'"
        ):
            if not _ok_fase(r["fase"], "PREOPERATIVO"):
                continue
            pk = _norm_key(r["fref"])
            if not pk:
                continue
            q = int(r["cantidad"] or 0)
            agg_b[pk]["n"] += 1
            if r["producto"] == "ICE15KG":
                agg_b[pk]["b15"] += q
            else:
                agg_b[pk]["b30"] += q
            agg_b[pk]["tot"] += q
            agg_b[pk]["imp"] += float(r["total"] or 0.0)
        for r in conn.execute(
            "SELECT v.fecha, v.total, COALESCE(NULLIF(TRIM(v.periodo_contable),''), 'OPERATIVO') AS fase, "
            "vi.producto, vi.cantidad "
            "FROM ventas v JOIN venta_items vi ON vi.venta_id = v.id "
            "WHERE NOT EXISTS (SELECT 1 FROM hielo_ventas hv WHERE hv.venta_oficial_id = v.id)"
        ):
            if not _ok_fase(r["fase"], "OPERATIVO"):
                continue
            pk = _norm_key(r["fecha"])
            if not pk:
                continue
            q = int(r["cantidad"] or 0)
            agg_b[pk]["n"] += 1
            if r["producto"] == "ICE15KG":
                agg_b[pk]["b15"] += q
            else:
                agg_b[pk]["b30"] += q
            agg_b[pk]["tot"] += q
            agg_b[pk]["imp"] += float(r["total"] or 0.0)
        keys = sorted(agg_b.keys(), reverse=True)[:max_rows]
        max_bar = max([agg_b[k]["tot"] for k in keys] or [1])
        tot_u = sum(v["tot"] for v in agg_b.values())
        tot_15 = sum(v["b15"] for v in agg_b.values())
        tot_30 = sum(v["b30"] for v in agg_b.values())
        tot_n = sum(v["n"] for v in agg_b.values())
        return {
            "metric": "bolsas",
            "agrupacion": agr,
            "fase": f_ok,
            "titulo": "🧊 Historial de Bolsas / Unidades Vendidas",
            "subtitulo": "Solo ventas entregadas (sin pedidos pendientes ni anuladas)",
            "resumen": [
                {"label": "Total unid.", "valor": f"{tot_u}", "tono": "pos"},
                {"label": "Hielo 1.5 kg", "valor": f"{tot_15} bol.", "tono": "neu"},
                {"label": "3 kg / Otros", "valor": f"{tot_30} und.", "tono": "neu"},
                {"label": "Prom./venta", "valor": f"{(tot_u / tot_n) if tot_n else 0:.1f}", "tono": "neu"},
            ],
            "columnas": ["Periodo", "Ventas", "1.5 kg", "3 kg / Otros", "Total", "Prom.", "Importe"],
            "filas": [
                {
                    "periodo": k,
                    "bar_pct": round(min(100.0, (agg_b[k]["tot"] / max_bar) * 100.0), 1),
                    "celdas": [
                        str(agg_b[k]["n"]),
                        str(agg_b[k]["b15"]),
                        str(agg_b[k]["b30"]),
                        str(agg_b[k]["tot"]),
                        f"{(agg_b[k]['tot'] / agg_b[k]['n']) if agg_b[k]['n'] else 0:.1f}",
                        f"S/ {agg_b[k]['imp']:,.2f}",
                    ],
                    "tono": "pos",
                }
                for k in keys
            ],
            "tandas_horario": [],
            "cta": {"label": "Ir a Ventas →", "url": "/pedidos"},
        }

    if m == "ingresos":
        agg_i: Dict[str, Dict[str, Any]] = defaultdict(lambda: {"n": 0, "vend": 0.0, "cob": 0.0, "pend": 0.0})
        for r in conn.execute(
            "SELECT fecha, total, pagado, COALESCE(estado_entrega,'ENTREGADO') AS ent, "
            "COALESCE(NULLIF(TRIM(periodo_contable),''), 'PREOPERATIVO') AS fase "
            "FROM hielo_ventas WHERE COALESCE(anulada,0)=0"
        ):
            if not _ok_fase(r["fase"], "PREOPERATIVO"):
                continue
            pk = _norm_key(r["fecha"])
            if not pk:
                continue
            tot = float(r["total"] or 0.0)
            pag = float(r["pagado"] or 0.0)
            agg_i[pk]["n"] += 1
            if r["ent"] != "PROGRAMADO":
                agg_i[pk]["vend"] += tot
            agg_i[pk]["cob"] += pag
            agg_i[pk]["pend"] += max(0.0, tot - pag)
        for r in conn.execute(
            "SELECT v.fecha, v.total, v.pagado, COALESCE(NULLIF(TRIM(v.periodo_contable),''), 'OPERATIVO') AS fase "
            "FROM ventas v WHERE NOT EXISTS (SELECT 1 FROM hielo_ventas hv WHERE hv.venta_oficial_id = v.id)"
        ):
            if not _ok_fase(r["fase"], "OPERATIVO"):
                continue
            pk = _norm_key(r["fecha"])
            if not pk:
                continue
            tot = float(r["total"] or 0.0)
            pag = float(r["pagado"] or 0.0)
            agg_i[pk]["n"] += 1
            agg_i[pk]["vend"] += tot
            agg_i[pk]["cob"] += pag
            agg_i[pk]["pend"] += max(0.0, tot - pag)
        keys = sorted(agg_i.keys(), reverse=True)[:max_rows]
        max_bar = max([max(agg_i[k]["vend"], agg_i[k]["cob"]) for k in keys] or [1.0])
        t_vend = sum(v["vend"] for v in agg_i.values())
        t_cob = sum(v["cob"] for v in agg_i.values())
        t_pend = sum(v["pend"] for v in agg_i.values())
        t_n = sum(v["n"] for v in agg_i.values())
        return {
            "metric": "ingresos",
            "agrupacion": agr,
            "fase": f_ok,
            "titulo": "💰 Historial de Ingresos y Cobros",
            "subtitulo": "Ventas entregadas vs cobrado en caja y saldo por cobrar",
            "resumen": [
                {"label": "Vendido (entreg.)", "valor": f"S/ {t_vend:,.2f}", "tono": "neu"},
                {"label": "Cobrado en caja", "valor": f"S/ {t_cob:,.2f}", "tono": "pos"},
                {"label": "Por cobrar", "valor": f"S/ {t_pend:,.2f}", "tono": "amb" if t_pend > 0.01 else "pos"},
                {"label": "Operaciones", "valor": str(t_n), "tono": "neu"},
            ],
            "columnas": ["Periodo", "Op.", "Vendido", "Cobrado", "Por cobrar"],
            "filas": [
                {
                    "periodo": k,
                    "bar_pct": round(min(100.0, (max(agg_i[k]["cob"], agg_i[k]["vend"]) / max_bar) * 100.0), 1),
                    "celdas": [
                        str(agg_i[k]["n"]),
                        f"S/ {agg_i[k]['vend']:,.2f}",
                        f"S/ {agg_i[k]['cob']:,.2f}",
                        f"S/ {agg_i[k]['pend']:,.2f}",
                    ],
                    "tono": "pos" if agg_i[k]["pend"] <= 0.01 else "neu",
                }
                for k in keys
            ],
            "tandas_horario": [],
            "cta": {"label": "Ir a Ventas →", "url": "/pedidos"},
        }

    if m == "empaque":
        agg_e: Dict[str, Dict[str, Any]] = defaultdict(lambda: {"ing": 0.0, "cons": 0.0, "movs": 0, "val": 0.0})
        for r in conn.execute("SELECT fecha, cantidad, costo_unit FROM movimientos_inv"):
            pk = _norm_key(r["fecha"])
            if not pk:
                continue
            q = float(r["cantidad"] or 0.0)
            cu = float(r["costo_unit"] or 0.0)
            agg_e[pk]["movs"] += 1
            if q >= 0:
                agg_e[pk]["ing"] += q
            else:
                agg_e[pk]["cons"] += abs(q)
            agg_e[pk]["val"] += abs(q) * cu
        keys = sorted(agg_e.keys(), reverse=True)[:max_rows]
        max_bar = max([max(agg_e[k]["ing"], agg_e[k]["cons"]) for k in keys] or [1.0])
        st_map = {r["codigo"]: float(r["stock"] or 0.0) for r in conn.execute("SELECT codigo, stock FROM items WHERE codigo IN ('BOLSA_15KG','BOLSA_3KG','PRECINTO_HIELO')")}
        caps = {c["producto_codigo"]: c["unidades_posibles"] for c in listar_insumos_hielo(conn, limit_movs=1).get("capacidad_empaque", [])}
        return {
            "metric": "empaque",
            "agrupacion": agr,
            "fase": f_ok,
            "titulo": "🧴 Historial de Empaques e Insumos",
            "subtitulo": "Movimientos del Kardex unificado (ingresos y consumos por venta)",
            "resumen": [
                {"label": "Bolsa 1.5 kg", "valor": f"{st_map.get('BOLSA_15KG', 0):g} und", "tono": "neu"},
                {"label": "Bolsa 3 kg", "valor": f"{st_map.get('BOLSA_3KG', 0):g} und", "tono": "neu"},
                {"label": "Precintos", "valor": f"{st_map.get('PRECINTO_HIELO', 0):g} und", "tono": "neu"},
                {"label": "Cap. 1.5 / 3kg", "valor": f"{caps.get('ICE15KG', 0)} / {caps.get('ICE3KG', 0)}", "tono": "pos"},
            ],
            "columnas": ["Periodo", "Ingresos (+)", "Consumo (−)", "Movs.", "Valor mov."],
            "filas": [
                {
                    "periodo": k,
                    "bar_pct": round(min(100.0, (max(agg_e[k]["ing"], agg_e[k]["cons"]) / max_bar) * 100.0), 1),
                    "celdas": [
                        f"+{agg_e[k]['ing']:g}",
                        f"-{agg_e[k]['cons']:g}",
                        str(agg_e[k]["movs"]),
                        f"S/ {agg_e[k]['val']:,.2f}",
                    ],
                    "tono": "pos" if agg_e[k]["ing"] >= agg_e[k]["cons"] else "neg",
                }
                for k in keys
            ],
            "tandas_horario": [],
            "cta": {"label": "Ir a Almacén →", "url": "/almacen"},
        }

    # Default: caja (cobros - gastos sin doc - compras formales)
    agg_c: Dict[str, Dict[str, float]] = defaultdict(lambda: {"cob": 0.0, "gs": 0.0, "cf": 0.0})
    for r in conn.execute(
        "SELECT fecha, pagado, COALESCE(NULLIF(TRIM(periodo_contable),''), 'PREOPERATIVO') AS fase "
        "FROM hielo_ventas WHERE COALESCE(anulada,0)=0"
    ):
        if not _ok_fase(r["fase"], "PREOPERATIVO"):
            continue
        pk = _norm_key(r["fecha"])
        if pk:
            agg_c[pk]["cob"] += float(r["pagado"] or 0.0)
    for r in conn.execute(
        "SELECT v.fecha, v.pagado, COALESCE(NULLIF(TRIM(v.periodo_contable),''), 'OPERATIVO') AS fase "
        "FROM ventas v WHERE NOT EXISTS (SELECT 1 FROM hielo_ventas hv WHERE hv.venta_oficial_id = v.id)"
    ):
        if not _ok_fase(r["fase"], "OPERATIVO"):
            continue
        pk = _norm_key(r["fecha"])
        if pk:
            agg_c[pk]["cob"] += float(r["pagado"] or 0.0)
    for r in conn.execute(
        "SELECT fecha, monto, COALESCE(NULLIF(TRIM(periodo_contable),''), 'PREOPERATIVO') AS fase "
        "FROM hielo_gastos WHERE compra_oficial_id IS NULL"
    ):
        if not _ok_fase(r["fase"], "PREOPERATIVO"):
            continue
        pk = _norm_key(r["fecha"])
        if pk:
            agg_c[pk]["gs"] += float(r["monto"] or 0.0)
    for r in conn.execute(
        "SELECT fecha, total, COALESCE(NULLIF(TRIM(periodo_contable),''), 'OPERATIVO') AS fase FROM compras"
    ):
        if not _ok_fase(r["fase"], "OPERATIVO"):
            continue
        pk = _norm_key(r["fecha"])
        if pk:
            agg_c[pk]["cf"] += float(r["total"] or 0.0)

    acum = 0.0
    serie_c = []
    for pk in sorted(agg_c.keys()):
        cob = r2(agg_c[pk]["cob"])
        gs = r2(agg_c[pk]["gs"])
        cf = r2(agg_c[pk]["cf"])
        neto = r2(cob - gs - cf)
        acum = r2(acum + neto)
        serie_c.append((pk, cob, gs, cf, neto, acum))
    serie_c_desc = list(reversed(serie_c))[:max_rows]
    max_bar = max([max(abs(x[1]), abs(x[2] + x[3]), abs(x[4])) for x in serie_c_desc] or [1.0])
    t_cob = r2(sum(x[1] for x in serie_c))
    t_gas = r2(sum(x[2] + x[3] for x in serie_c))
    t_neto = r2(t_cob - t_gas)
    return {
        "metric": "caja",
        "agrupacion": agr,
        "fase": f_ok,
        "titulo": "💵 Historial de Caja y Flujo Neto",
        "subtitulo": "Cobros reales menos gastos y compras (sin doble conteo)",
        "resumen": [
            {"label": "Cobrado total", "valor": f"S/ {t_cob:,.2f}", "tono": "pos"},
            {"label": "Gastos / Compras", "valor": f"S/ {t_gas:,.2f}", "tono": "neg"},
            {"label": "Flujo neto", "valor": f"S/ {t_neto:,.2f}", "tono": "pos" if t_neto >= 0 else "neg"},
            {"label": "Periodos", "valor": str(len(serie_c)), "tono": "neu"},
        ],
        "columnas": ["Periodo", "Cobrado (+)", "Gastos (−)", "Compras (−)", "Neto", "Acumulado"],
        "filas": [
            {
                "periodo": pk,
                "bar_pct": round(min(100.0, (max(cob, gs + cf) / max_bar) * 100.0), 1),
                "celdas": [
                    f"S/ {cob:,.2f}",
                    f"S/ {gs:,.2f}",
                    f"S/ {cf:,.2f}",
                    f"{'+' if neto >= 0 else ''}S/ {neto:,.2f}",
                    f"S/ {ac:,.2f}",
                ],
                "tono": "pos" if neto >= 0 else "neg",
            }
            for pk, cob, gs, cf, neto, ac in serie_c_desc
        ],
        "tandas_horario": [],
        "cta": {"label": "Ir a Caja →", "url": "/caja"},
    }


def _sync_kardex_venta_hielo(
    conn,
    venta_id: int,
    fecha: str,
    producto: str,
    cantidad: int,
    bonificacion: int,
    cliente_nombre: str,
    creado_por: str = "",
    estado_entrega: str = "ENTREGADO",
) -> None:
    conn.execute("DELETE FROM hielo_stock_mov WHERE venta_id=?", (venta_id,))
    if (estado_entrega or "ENTREGADO").strip().upper() == "PROGRAMADO":
        return
    total_bolsas = int(cantidad) + max(0, int(bonificacion or 0))
    nota_bono = f" (+{int(bonificacion)} bono)" if int(bonificacion or 0) > 0 else ""
    conn.execute(
        "INSERT INTO hielo_stock_mov(fecha, producto, tipo, cantidad, venta_id, ubicacion, notas, creado_por) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (
            fecha[:10], producto, "VENTA", total_bolsas, venta_id, "CONGELADORA",
            f"Venta #{venta_id} — {cliente_nombre[:80]}{nota_bono}", creado_por[:64],
        ),
    )


def _recalcular_stock_item_unificado(conn, codigo: str) -> float:
    """Fuente única de verdad (v8.0): recalcula stock desde `movimientos_inv` y sincroniza `items` + `hielo_insumos`."""
    cod = (codigo or "").strip().upper()
    if not cod:
        return 0.0
    it = conn.execute("SELECT id FROM items WHERE codigo=?", (cod,)).fetchone()
    if it:
        r = conn.execute(
            "SELECT COALESCE(SUM(cantidad), 0) AS saldo FROM movimientos_inv WHERE item_id=?",
            (int(it["id"]),),
        ).fetchone()
        saldo = round(float(r["saldo"] or 0.0), 4)
        conn.execute("UPDATE items SET stock=? WHERE id=?", (saldo, int(it["id"])))
        if conn.execute("SELECT 1 FROM hielo_insumos WHERE codigo=?", (cod,)).fetchone():
            conn.execute("UPDATE hielo_insumos SET stock_actual=? WHERE codigo=?", (saldo, cod))
        return saldo
    # Respaldo solo si el código no existe aún en items
    r2_hi = conn.execute(
        "SELECT "
        "COALESCE(SUM(CASE WHEN tipo IN ('COMPRA','AJUSTE_ENTRADA') THEN cantidad ELSE 0 END), 0) - "
        "COALESCE(SUM(CASE WHEN tipo IN ('CONSUMO_VENTA','MERMA','AJUSTE_SALIDA') THEN cantidad ELSE 0 END), 0) "
        "AS saldo FROM hielo_insumos_mov WHERE insumo_codigo=?",
        (cod,),
    ).fetchone()
    saldo_hi = round(float(r2_hi["saldo"] or 0.0), 3)
    conn.execute("UPDATE hielo_insumos SET stock_actual=? WHERE codigo=?", (saldo_hi, cod))
    return saldo_hi


def _recalcular_stock_insumo_hielo(conn, insumo_codigo: str) -> float:
    """Alias retrocompatible que delega al cálculo unificado v8.0 (`movimientos_inv`)."""
    return _recalcular_stock_item_unificado(conn, insumo_codigo)


def _sync_insumos_venta_hielo(
    conn,
    venta_id: int,
    fecha: str,
    producto: str,
    cantidad: int,
    bonificacion: int,
    cliente_nombre: str,
    creado_por: str = "",
    estado_entrega: str = "ENTREGADO",
) -> None:
    """Descuenta insumos de empaque (bolsa, precinto, etc.) en el libro unificado solo al ENTREGAR."""
    prev_cods = [
        r["insumo_codigo"]
        for r in conn.execute(
            "SELECT DISTINCT insumo_codigo FROM hielo_insumos_mov WHERE venta_id=?",
            (int(venta_id),),
        ).fetchall()
    ]
    prev_cods_inv = [
        r["codigo"]
        for r in conn.execute(
            "SELECT DISTINCT i.codigo FROM movimientos_inv m JOIN items i ON i.id = m.item_id WHERE m.hielo_venta_id=?",
            (int(venta_id),),
        ).fetchall()
    ]
    conn.execute("DELETE FROM movimientos_inv WHERE hielo_venta_id=?", (int(venta_id),))
    conn.execute("DELETE FROM hielo_insumos_mov WHERE venta_id=?", (int(venta_id),))

    touched = set(prev_cods) | set(prev_cods_inv)
    if (estado_entrega or "ENTREGADO").strip().upper() != "PROGRAMADO":
        prod_cod = (producto or "").strip().upper()
        total_bolsas = max(0, int(cantidad or 0)) + max(0, int(bonificacion or 0))
        if total_bolsas > 0:
            bom_rows = rows(conn.execute(
                "SELECT b.item_codigo AS insumo_codigo, b.cantidad AS cantidad_por_bolsa, "
                "i.id AS item_id, "
                "COALESCE(NULLIF(i.costo_promedio, 0), (SELECT costo_unit FROM hielo_insumos hi WHERE hi.codigo = i.codigo), 0) AS costo_unit "
                "FROM producto_bom b "
                "JOIN items i ON i.codigo = b.item_codigo "
                "WHERE b.producto_codigo=? AND COALESCE(i.activo, 1)=1",
                (prod_cod,),
            ))
            if not bom_rows:
                bom_rows = rows(conn.execute(
                    "SELECT b.insumo_codigo, b.cantidad_por_bolsa, "
                    "(SELECT id FROM items it WHERE it.codigo = b.insumo_codigo) AS item_id, "
                    "COALESCE(i.costo_unit, 0) AS costo_unit "
                    "FROM hielo_insumos_bom b "
                    "LEFT JOIN hielo_insumos i ON i.codigo = b.insumo_codigo "
                    "WHERE b.producto_codigo=? AND COALESCE(i.activo, 1)=1",
                    (prod_cod,),
                ))
            nota_bono = f" (+{int(bonificacion)} bono)" if int(bonificacion or 0) > 0 else ""
            ref_txt = f"Venta #{venta_id} — {cliente_nombre[:70]}{nota_bono}"
            for br in bom_rows:
                icod = str(br["insumo_codigo"] or "").strip().upper()
                factor = float(br["cantidad_por_bolsa"] or 0.0)
                qty_cons = round(total_bolsas * factor, 3)
                if not icod or qty_cons <= 0:
                    continue
                cu = float(br["costo_unit"] or 0.0)
                costo_tot = r2(qty_cons * cu)
                him_id = None
                if conn.execute("SELECT 1 FROM hielo_insumos WHERE codigo=?", (icod,)).fetchone():
                    him_id = int(conn.execute(
                        "INSERT INTO hielo_insumos_mov("
                        "fecha, insumo_codigo, tipo, cantidad, venta_id, costo_total, notas, creado_por"
                        ") VALUES (?,?,?,?,?,?,?,?)",
                        (
                            str(fecha)[:10], icod, "CONSUMO_VENTA", qty_cons, int(venta_id),
                            costo_tot, ref_txt, (creado_por or "")[:64],
                        ),
                    ).lastrowid)
                if br.get("item_id"):
                    conn.execute(
                        "INSERT INTO movimientos_inv("
                        "fecha, item_id, tipo, cantidad, costo_unit, referencia, hielo_venta_id, hielo_insumo_mov_id"
                        ") VALUES (?,?,?,?,?,?,?,?)",
                        (
                            str(fecha)[:10], int(br["item_id"]), "CONSUMO_VENTA",
                            -qty_cons, round(cu, 4), ref_txt[:140], int(venta_id), him_id,
                        ),
                    )
                touched.add(icod)

    for icod in touched:
        _recalcular_stock_item_unificado(conn, icod)


def listar_insumos_hielo(conn, limit_movs: int = 80) -> Dict[str, Any]:
    """Devuelve catálogo de insumos de empaque, alertas bajo mínimo, BOM y últimos movimientos."""
    insumos = rows(conn.execute(
        "SELECT * FROM hielo_insumos ORDER BY activo DESC, codigo ASC"
    ))
    bom_rows = rows(conn.execute(
        "SELECT b.*, COALESCE(i.nombre, b.insumo_codigo) AS insumo_nombre, "
        "COALESCE(i.unidad, 'und') AS unidad, COALESCE(i.costo_unit, 0) AS costo_unit "
        "FROM hielo_insumos_bom b "
        "LEFT JOIN hielo_insumos i ON i.codigo = b.insumo_codigo "
        "ORDER BY b.producto_codigo ASC, b.insumo_codigo ASC"
    ))
    bom_por_prod: Dict[str, List[Dict[str, Any]]] = {}
    costo_empaque_por_prod: Dict[str, float] = {}
    for br in bom_rows:
        pc = br["producto_codigo"]
        bom_por_prod.setdefault(pc, []).append(br)
        costo_empaque_por_prod[pc] = r2(
            costo_empaque_por_prod.get(pc, 0.0)
            + float(br["cantidad_por_bolsa"] or 0.0) * float(br["costo_unit"] or 0.0)
        )
    alertas_bajo_min: List[Dict[str, Any]] = []
    for ins in insumos:
        st = float(ins.get("stock_actual") or 0.0)
        smin = float(ins.get("stock_minimo") or 0.0)
        ins["bajo_minimo"] = bool(int(ins.get("activo") or 0) == 1 and smin > 0 and st <= smin)
        ins["valor_stock"] = r2(max(0.0, st) * float(ins.get("costo_unit") or 0.0))
        if ins["bajo_minimo"]:
            alertas_bajo_min.append(ins)

    ins_by_cod = {i["codigo"]: i for i in insumos}
    capacidad_empaque: List[Dict[str, Any]] = []
    for pcod, blist in bom_por_prod.items():
        posible_min: Optional[int] = None
        limitante_nom = ""
        limitante_stk = 0.0
        limitante_uni = "und"
        algun_bajo = False
        for br in blist:
            ic = br["insumo_codigo"]
            req = float(br.get("cantidad_por_bolsa") or 0.0)
            if req <= 0:
                continue
            ins_info = ins_by_cod.get(ic) or {}
            if int(ins_info.get("activo") or 1) != 1:
                continue
            stk = float(ins_info.get("stock_actual") or 0.0)
            pos = max(0, int(stk // req)) if stk >= 0 else 0
            if ins_info.get("bajo_minimo"):
                algun_bajo = True
            if posible_min is None or pos < posible_min:
                posible_min = pos
                limitante_nom = ins_info.get("nombre") or br.get("insumo_nombre") or ic
                limitante_stk = stk
                limitante_uni = ins_info.get("unidad") or br.get("unidad") or "und"
        if posible_min is None:
            continue
        est = "CRITICO" if posible_min <= 0 else ("BAJO" if (posible_min < 50 or algun_bajo) else "OK")
        capacidad_empaque.append({
            "producto_codigo": pcod,
            "unidades_posibles": posible_min,
            "insumo_limitante": limitante_nom,
            "limitante_stock": limitante_stk,
            "unidad": limitante_uni,
            "costo_empaque": costo_empaque_por_prod.get(pcod, 0.0),
            "estado": est,
        })

    movs = rows(conn.execute(
        "SELECT m.*, COALESCE(i.nombre, m.insumo_codigo) AS insumo_nombre, "
        "COALESCE(i.unidad, 'und') AS unidad "
        "FROM hielo_insumos_mov m "
        "LEFT JOIN hielo_insumos i ON i.codigo = m.insumo_codigo "
        "ORDER BY m.fecha DESC, m.id DESC LIMIT ?",
        (int(limit_movs),),
    ))
    return {
        "items": insumos,
        "bom": bom_rows,
        "bom_por_producto": bom_por_prod,
        "costo_empaque_por_producto": costo_empaque_por_prod,
        "capacidad_empaque": capacidad_empaque,
        "alertas_bajo_min": alertas_bajo_min,
        "movimientos": movs,
    }


def guardar_insumo_hielo(
    conn,
    codigo: str,
    nombre: str,
    unidad: str = "und",
    stock_minimo: float = 0.0,
    costo_unit: float = 0.0,
    notas: str = "",
    activo: int = 1,
) -> str:
    cod = "".join(ch for ch in (codigo or "").strip().upper() if ch.isalnum() or ch in ("_", "-"))[:32]
    if not cod:
        raise BusinessError("El código del insumo es obligatorio.")
    nom = (nombre or "").strip()[:100]
    if not nom:
        raise BusinessError("El nombre del insumo es obligatorio.")
    uni = (unidad or "und").strip()[:16] or "und"
    smin = max(0.0, float(stock_minimo or 0.0))
    cu = max(0.0, float(costo_unit or 0.0))
    act = 1 if activo else 0
    ex = conn.execute("SELECT id FROM hielo_insumos WHERE codigo=?", (cod,)).fetchone()
    if ex:
        conn.execute(
            "UPDATE hielo_insumos SET nombre=?, unidad=?, stock_minimo=?, costo_unit=?, activo=?, notas=? WHERE codigo=?",
            (nom, uni, smin, cu, act, (notas or "").strip()[:240], cod),
        )
    else:
        conn.execute(
            "INSERT INTO hielo_insumos(codigo, nombre, unidad, stock_actual, stock_minimo, costo_unit, activo, notas) "
            "VALUES (?,?,?,0,?,?,?,?)",
            (cod, nom, uni, smin, cu, act, (notas or "").strip()[:240]),
        )
    it_ex = conn.execute("SELECT id FROM items WHERE codigo=?", (cod,)).fetchone()
    if it_ex:
        conn.execute(
            "UPDATE items SET nombre=?, unidad=?, stock_minimo=?, "
            "costo_promedio=CASE WHEN ?>0 THEN ? ELSE costo_promedio END, "
            "linea_negocio='HIELO', activo=? WHERE id=?",
            (nom, uni, smin, cu, round(cu, 4), act, int(it_ex["id"])),
        )
    else:
        conn.execute(
            "INSERT INTO items(codigo, nombre, tipo, unidad, stock, costo_promedio, stock_minimo, cuenta_pcge, linea_negocio, activo) "
            "VALUES (?,?, 'EMPAQUE_HIELO', ?, 0, ?, ?, '2611', 'HIELO', ?)",
            (cod, nom, uni, round(cu, 4), smin, act),
        )
    return cod


def guardar_bom_hielo(
    conn, producto_codigo: str, insumo_codigo: str, cantidad_por_bolsa: float
) -> None:
    pcod = (producto_codigo or "").strip().upper()
    icod = (insumo_codigo or "").strip().upper()
    if not pcod or not icod:
        raise BusinessError("Producto e insumo son obligatorios.")
    if not conn.execute("SELECT 1 FROM hielo_insumos WHERE codigo=?", (icod,)).fetchone():
        raise BusinessError(f"El insumo '{icod}' no existe.")
    qty = float(cantidad_por_bolsa or 0.0)
    if qty <= 0:
        conn.execute(
            "DELETE FROM hielo_insumos_bom WHERE producto_codigo=? AND insumo_codigo=?",
            (pcod, icod),
        )
        conn.execute(
            "DELETE FROM producto_bom WHERE producto_codigo=? AND item_codigo=?",
            (pcod, icod),
        )
    else:
        conn.execute(
            "INSERT INTO hielo_insumos_bom(producto_codigo, insumo_codigo, cantidad_por_bolsa) "
            "VALUES (?,?,?) ON CONFLICT(producto_codigo, insumo_codigo) DO UPDATE SET cantidad_por_bolsa=excluded.cantidad_por_bolsa",
            (pcod, icod, round(qty, 4)),
        )
        if (
            conn.execute("SELECT 1 FROM productos WHERE codigo=?", (pcod,)).fetchone()
            and conn.execute("SELECT 1 FROM items WHERE codigo=?", (icod,)).fetchone()
        ):
            conn.execute(
                "INSERT INTO producto_bom(producto_codigo, item_codigo, cantidad) VALUES (?,?,?) "
                "ON CONFLICT(producto_codigo, item_codigo) DO UPDATE SET cantidad=excluded.cantidad",
                (pcod, icod, round(qty, 4)),
            )


def registrar_mov_insumo_hielo(
    conn,
    fecha: str,
    insumo_codigo: str,
    tipo: str,
    cantidad: float,
    costo_total: float = 0.0,
    notas: str = "",
    creado_por: str = "",
    registrar_gasto: bool = False,
    medio_pago: str = "EFECTIVO",
    proveedor: str = "",
) -> int:
    parse_date(fecha)
    icod = (insumo_codigo or "").strip().upper()
    ins = conn.execute("SELECT * FROM hielo_insumos WHERE codigo=?", (icod,)).fetchone()
    if not ins:
        raise BusinessError(f"Insumo '{icod}' no encontrado.")
    tp = (tipo or "COMPRA").strip().upper()
    if tp not in ("COMPRA", "AJUSTE_ENTRADA", "MERMA", "AJUSTE_SALIDA"):
        raise BusinessError("Tipo de movimiento de insumo inválido.")
    qty = round(float(cantidad or 0.0), 3)
    if qty <= 0:
        raise BusinessError("La cantidad debe ser mayor a 0.")
    ctot = r2(max(0.0, float(costo_total or 0.0)))
    cu_mov = round(ctot / qty, 4) if (tp == "COMPRA" and ctot > 0) else round(float(ins["costo_unit"] or 0.0), 4)
    if tp == "COMPRA" and ctot > 0:
        conn.execute("UPDATE hielo_insumos SET costo_unit=? WHERE codigo=?", (cu_mov, icod))
    mid = int(conn.execute(
        "INSERT INTO hielo_insumos_mov("
        "fecha, insumo_codigo, tipo, cantidad, venta_id, costo_total, notas, creado_por"
        ") VALUES (?,?,?,?,NULL,?,?,?)",
        (fecha[:10], icod, tp, qty, ctot, (notas or "").strip()[:240], (creado_por or "")[:64]),
    ).lastrowid)
    it_row = conn.execute("SELECT id FROM items WHERE codigo=?", (icod,)).fetchone()
    if not it_row:
        it_id_val = int(conn.execute(
            "INSERT INTO items(codigo, nombre, tipo, unidad, stock, costo_promedio, stock_minimo, cuenta_pcge, linea_negocio, activo) "
            "VALUES (?,?, 'EMPAQUE_HIELO', ?, 0, ?, ?, '2611', 'HIELO', 1)",
            (icod, ins["nombre"], ins["unidad"] or "und", cu_mov, float(ins["stock_minimo"] or 0.0)),
        ).lastrowid)
    else:
        it_id_val = int(it_row["id"])
    signed_qty = qty if tp in ("COMPRA", "AJUSTE_ENTRADA") else -qty
    conn.execute(
        "INSERT INTO movimientos_inv("
        "fecha, item_id, tipo, cantidad, costo_unit, referencia, hielo_insumo_mov_id"
        ") VALUES (?,?,?,?,?,?,?)",
        (
            fecha[:10], it_id_val, "INGRESO" if tp in ("COMPRA", "AJUSTE_ENTRADA") else tp,
            signed_qty, cu_mov, ((notas or f"{tp} {icod}")[:140]), mid,
        ),
    )
    if tp == "COMPRA" and ctot > 0:
        conn.execute("UPDATE items SET costo_promedio=? WHERE id=?", (cu_mov, it_id_val))
    _recalcular_stock_item_unificado(conn, icod)
    if registrar_gasto and tp == "COMPRA" and ctot > 0:
        desc = f"Compra {qty:g} {ins['unidad']} {ins['nombre']}"
        crear_gasto_hielo(
            conn,
            fecha=fecha[:10],
            categoria="Bolsas y Precintos",
            descripcion=desc[:160],
            monto=ctot,
            proveedor=(proveedor or "").strip()[:120],
            medio_pago=medio_pago or "EFECTIVO",
            observaciones=(notas or f"Desde movimiento insumo #{mid}")[:240],
            creado_por=creado_por,
            item_id=it_id_val,
            item_cantidad=qty,
            registrar_en_almacen=False,
        )
    return mid


def eliminar_mov_insumo_hielo(conn, mov_id: int) -> None:
    row = conn.execute("SELECT insumo_codigo, venta_id FROM hielo_insumos_mov WHERE id=?", (int(mov_id),)).fetchone()
    if not row:
        raise BusinessError("Movimiento de insumo no encontrado.")
    if row["venta_id"] is not None:
        raise BusinessError("Este consumo proviene de una venta entregada; edita o anula la venta para ajustarlo.")
    conn.execute("DELETE FROM movimientos_inv WHERE hielo_insumo_mov_id=?", (int(mov_id),))
    conn.execute("DELETE FROM hielo_insumos_mov WHERE id=?", (int(mov_id),))
    _recalcular_stock_item_unificado(conn, row["insumo_codigo"])


def _sync_disponible_web_paralelo(conn, prod_cod: str) -> None:
    st = stock_hielo_actual(conn).get(prod_cod, {}).get("stock_actual", 0)
    # v8.0: mantener productos.stock_actual siempre sincronizado con el Kardex de producto terminado
    conn.execute("UPDATE productos SET stock_actual=? WHERE codigo=?", (float(st), prod_cod))
    row = conn.execute(
        "SELECT publicar_web, control_stock_web, disponible_web FROM productos WHERE codigo=?",
        (prod_cod,),
    ).fetchone()
    if not row or int(row["control_stock_web"] or 0) != 1:
        return
    esperada = 1 if st > 0 else 0
    if int(row["disponible_web"] if row["disponible_web"] is not None else 1) != esperada:
        conn.execute("UPDATE productos SET disponible_web=? WHERE codigo=?", (esperada, prod_cod))
        if int(row["publicar_web"] or 0) == 1:
            marcar_sync_web_pendiente(
                conn,
                f"Auto-stock paralelo {prod_cod}: {'EN STOCK' if esperada else 'AGOTADO'} ({st})",
            )


def cotizar_hielo_rapido(conn, producto: str, cantidad: int) -> Dict[str, Any]:
    prod = (producto or "").strip().upper()
    prods_par = productos_paralelos_map(conn)
    if prod not in prods_par:
        raise BusinessError(f"El producto '{prod}' no está habilitado en Gestión Paralela.")
    qty = int(cantidad)
    if qty < 1:
        raise BusinessError("La cantidad debe ser al menos 1.")
    try:
        det = tarifa_detalle(conn, prod, qty)
        precio_u = float(det["precio"])
        bono = int(det["bono_unidades"] or 0)
        tramo = str(det["tramo"] or "Tarifa")
    except BusinessError:
        precio_u, _ = precio_referencia_producto(conn, prod, qty)
        bono = 0
        tramo = "Referencia"
    return {
        "producto": prod,
        "cantidad": qty,
        "precio_unit": r2(precio_u),
        "bonificacion": bono,
        "subtotal": r2(qty * precio_u),
        "tramo": tramo,
    }


def crear_venta_hielo(
    conn,
    fecha: str,
    cliente_nombre: str,
    telefono: str,
    distrito: str,
    producto: str,
    cantidad: int,
    precio_unit: float,
    delivery_cobrado: float = 0.0,
    medio_pago: str = "EFECTIVO",
    pagado: Optional[float] = None,
    bonificacion: Optional[int] = None,
    observaciones: str = "",
    creado_por: str = "",
    dni: str = "",
    ubicacion_maps: str = "",
    cliente_id: Optional[int] = None,
    modo_cliente: str = "",
    estado_entrega: str = "ENTREGADO",
    fecha_entrega_programada: str = "",
    hora_entrega_programada: str = "",
    sede_id: Optional[int] = None,
    sede_nombre: str = "",
) -> int:
    parse_date(fecha)
    prod = (producto or "").strip().upper()
    if prod not in productos_paralelos_map(conn):
        raise BusinessError(f"El producto '{prod}' no está habilitado en Gestión Paralela.")
    qty = int(cantidad)
    if qty < 1:
        raise BusinessError("La cantidad debe ser mayor o igual a 1.")
    p_unit = float(precio_unit)
    deliv = float(delivery_cobrado or 0.0)
    if p_unit < 0 or deliv < 0:
        raise BusinessError("El precio y el delivery no pueden ser negativos.")

    subtotal = r2(qty * p_unit)
    total = r2(subtotal + deliv)

    if bonificacion is None:
        cot = cotizar_hielo_rapido(conn, prod, qty)
        bono_val = int(cot["bonificacion"])
    else:
        bono_val = max(0, int(bonificacion))

    medio = (medio_pago or "EFECTIVO").strip().upper()
    if pagado is None:
        pagado_real = 0.0 if medio == "CREDITO" else total
    else:
        pagado_real = r2(min(max(float(pagado), 0.0), total))

    if pagado_real >= total - 0.01:
        estado_pago = "PAGADO"
        pagado_real = total
    elif pagado_real > 0:
        estado_pago = "PARCIAL"
    else:
        estado_pago = "PENDIENTE"

    modo = (modo_cliente or "").strip().lower()
    dni_clean = "".join(ch for ch in (dni or "").strip() if ch.isalnum())[:20]
    tel_clean = (telefono or "").strip()[:40]
    dist_clean = (distrito or "Ancón").strip()[:80] or "Ancón"
    maps_clean = _sanitizar_maps_hielo(ubicacion_maps)

    if modo == "varios":
        cli_id_final = obtener_o_crear_clientes_varios(conn)
        cli = "Clientes varios"
    elif modo == "registrado" and cliente_id:
        cli_row = conn.execute("SELECT * FROM clientes WHERE id=?", (int(cliente_id),)).fetchone()
        if not cli_row:
            raise BusinessError("Cliente seleccionado no encontrado.")
        cli_id_final = int(cli_row["id"])
        cli = (cli_row["nombre"] or "Clientes varios").strip()[:120]
        if not dni_clean:
            dni_clean = (cli_row["doc_num"] or "").strip()[:20]
        if not tel_clean:
            tel_clean = (cli_row["telefono"] or "").strip()[:40]
        if not (distrito or "").strip():
            dist_clean = (cli_row["zona"] or "Ancón").strip()[:80]
        if not maps_clean:
            maps_clean = _sanitizar_maps_hielo(cli_row["maps_url"] or "")
        # Enriquecer datos nuevos en ficha de cliente si estaban vacíos
        if cli.lower() not in NOMBRES_CLIENTES_VARIOS:
            asegurar_cliente_desde_venta(
                conn, nombre=cli, doc_num=dni_clean, telefono=tel_clean,
                zona=dist_clean, maps_url=maps_clean,
            )
    else:
        cli = (cliente_nombre or "").strip() or "Clientes varios"
        if cli.lower() in NOMBRES_CLIENTES_VARIOS:
            cli_id_final = obtener_o_crear_clientes_varios(conn)
            cli = "Clientes varios"
        else:
            cli_id_final = asegurar_cliente_desde_venta(
                conn,
                nombre=cli,
                doc_num=dni_clean,
                telefono=tel_clean,
                zona=dist_clean,
                maps_url=maps_clean,
                comentario="Auto-guardado desde Ventas Hielo",
            )

    sede_id_final: Optional[int] = int(sede_id) if sede_id else None
    sede_nom_final = (sede_nombre or "").strip()[:120]
    if sede_id_final:
        s_row = conn.execute(
            "SELECT * FROM cliente_sedes WHERE id=? AND COALESCE(activo,1)=1",
            (sede_id_final,),
        ).fetchone()
        if s_row and (not cli_id_final or int(s_row["cliente_id"]) == int(cli_id_final)):
            sede_nom_final = (s_row["nombre_sede"] or sede_nom_final).strip()[:120]
            if not (distrito or "").strip() or (dist_clean == "Ancón" and s_row["distrito"] and s_row["distrito"] != "Ancón"):
                dist_clean = (s_row["distrito"] or dist_clean).strip()[:80]
            if not maps_clean:
                maps_clean = _sanitizar_maps_hielo(s_row["maps_url"] or s_row["direccion"] or "")
            if not tel_clean and s_row["telefono"]:
                tel_clean = (s_row["telefono"] or "").strip()[:40]
        else:
            sede_id_final = None

    est_ent = "PROGRAMADO" if (estado_entrega or "").strip().upper() == "PROGRAMADO" else "ENTREGADO"
    f_ent_prog = (fecha_entrega_programada or "").strip()[:10]
    h_ent_prog = (hora_entrega_programada or "").strip()[:32]
    if f_ent_prog:
        parse_date(f_ent_prog)
    if est_ent == "PROGRAMADO":
        if not f_ent_prog:
            f_ent_prog = fecha[:10]
        f_ent_real = ""
    else:
        f_ent_real = fecha[:10]

    cfg_op = get_config(conn)
    fase_op = (cfg_op.get("modo_operacion") or "PREOPERATIVO").strip().upper()
    if fase_op not in ("PREOPERATIVO", "OPERATIVO"):
        fase_op = "PREOPERATIVO"
    vid = int(conn.execute(
        "INSERT INTO hielo_ventas("
        "fecha, cliente_id, sede_id, sede_nombre, cliente_nombre, dni, telefono, distrito, ubicacion_maps, producto, cantidad, bonificacion, "
        "precio_unit, delivery_cobrado, subtotal, total, medio_pago, pagado, estado_pago, "
        "periodo_contable, estado_entrega, fecha_entrega_programada, hora_entrega_programada, fecha_entrega_real, "
        "observaciones, creado_por"
        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            fecha[:10], cli_id_final, sede_id_final, sede_nom_final, cli[:120], dni_clean, tel_clean,
            dist_clean, maps_clean,
            prod, qty, bono_val, r2(p_unit), r2(deliv), subtotal, total,
            medio, pagado_real, estado_pago, fase_op,
            est_ent, f_ent_prog, h_ent_prog, f_ent_real,
            (observaciones or "").strip()[:300], creado_por[:64],
        ),
    ).lastrowid)
    if pagado_real > 0:
        tipo_cobro = "ADELANTO" if est_ent == "PROGRAMADO" else "CONTADO"
        conn.execute(
            "INSERT INTO hielo_cobros(venta_id, fecha, monto, medio_pago, tipo, notas, creado_por) "
            "VALUES (?,?,?,?,?,?,?)",
            (
                vid, fecha[:10], pagado_real, medio, tipo_cobro,
                "Adelanto al programar pedido" if est_ent == "PROGRAMADO" else "Pago al registrar venta",
                creado_por[:64],
            ),
        )
    _sync_kardex_venta_hielo(
        conn, vid, f_ent_real or fecha, prod, qty, bono_val, cli, creado_por, estado_entrega=est_ent
    )
    _sync_insumos_venta_hielo(
        conn, vid, f_ent_real or fecha, prod, qty, bono_val, cli, creado_por, estado_entrega=est_ent
    )
    _sync_disponible_web_paralelo(conn, prod)
    return vid


def actualizar_venta_hielo(
    conn,
    venta_id: int,
    fecha: str,
    cliente_nombre: str,
    dni: str,
    telefono: str,
    distrito: str,
    ubicacion_maps: str,
    producto: str,
    cantidad: int,
    precio_unit: float,
    delivery_cobrado: float = 0.0,
    medio_pago: str = "EFECTIVO",
    pagado: Optional[float] = None,
    bonificacion: int = 0,
    observaciones: str = "",
    creado_por: str = "",
    cliente_id: Optional[int] = None,
    modo_cliente: str = "",
    estado_entrega: Optional[str] = None,
    fecha_entrega_programada: Optional[str] = None,
    hora_entrega_programada: Optional[str] = None,
    sede_id: Optional[int] = None,
    sede_nombre: Optional[str] = None,
) -> Dict[str, Any]:
    prev = conn.execute("SELECT * FROM hielo_ventas WHERE id=?", (venta_id,)).fetchone()
    if not prev:
        raise BusinessError("Venta de hielo no encontrada.")
    if "anulada" in prev.keys() and int(prev["anulada"] or 0) == 1:
        raise BusinessError("Esta venta está anulada. Reactívala primero si deseas modificarla.")
    parse_date(fecha)
    prod = (producto or "").strip().upper()
    if prod not in productos_paralelos_map(conn):
        raise BusinessError(f"El producto '{prod}' no está habilitado en Gestión Paralela.")
    qty = int(cantidad)
    if qty < 1:
        raise BusinessError("La cantidad debe ser mayor o igual a 1.")
    p_unit = float(precio_unit)
    deliv = float(delivery_cobrado or 0.0)
    bono_val = max(0, int(bonificacion or 0))
    if p_unit < 0 or deliv < 0:
        raise BusinessError("El precio y el delivery no pueden ser negativos.")

    subtotal = r2(qty * p_unit)
    total = r2(subtotal + deliv)
    medio = (medio_pago or prev["medio_pago"] or "EFECTIVO").strip().upper()
    if pagado is None:
        if medio != "CREDITO" and prev["estado_pago"] == "PAGADO":
            pagado_real = total
        else:
            pagado_real = r2(min(max(float(prev["pagado"] or 0.0), 0.0), total))
    else:
        pagado_real = r2(min(max(float(pagado), 0.0), total))

    if pagado_real >= total - 0.01:
        estado_pago = "PAGADO"
        pagado_real = total
    elif pagado_real > 0:
        estado_pago = "PARCIAL"
    else:
        estado_pago = "PENDIENTE"

    cli = (cliente_nombre or "").strip() or "Clientes varios"
    dni_clean = "".join(ch for ch in (dni or "").strip() if ch.isalnum())[:20]
    tel_clean = (telefono or "").strip()[:40]
    dist_clean = (distrito or "Ancón").strip()[:80] or "Ancón"
    maps_clean = _sanitizar_maps_hielo(ubicacion_maps)

    if (modo_cliente or "").strip().lower() == "varios" or cli.lower() in NOMBRES_CLIENTES_VARIOS:
        cli_id_final = obtener_o_crear_clientes_varios(conn)
        cli = "Clientes varios"
    elif (modo_cliente or "").strip().lower() == "registrado" and cliente_id:
        cli_id_final = int(cliente_id)
    else:
        cli_id_final = asegurar_cliente_desde_venta(
            conn,
            nombre=cli,
            doc_num=dni_clean,
            telefono=tel_clean,
            zona=dist_clean,
            maps_url=maps_clean,
            comentario="Auto-guardado desde Ventas Hielo",
        )

    prev_keys = prev.keys()
    sede_id_prev = prev["sede_id"] if "sede_id" in prev_keys else None
    sede_nom_prev = (prev["sede_nombre"] if "sede_nombre" in prev_keys else "") or ""
    if sede_id is not None:
        sede_id_final: Optional[int] = int(sede_id) if sede_id else None
        sede_nom_final = (sede_nombre or "").strip()[:120]
        if sede_id_final:
            s_row = conn.execute(
                "SELECT * FROM cliente_sedes WHERE id=? AND COALESCE(activo,1)=1",
                (sede_id_final,),
            ).fetchone()
            if s_row:
                sede_nom_final = (s_row["nombre_sede"] or sede_nom_final).strip()[:120]
                if not maps_clean:
                    maps_clean = _sanitizar_maps_hielo(s_row["maps_url"] or s_row["direccion"] or "")
                if not (distrito or "").strip() and s_row["distrito"]:
                    dist_clean = (s_row["distrito"] or dist_clean).strip()[:80]
                if not tel_clean and s_row["telefono"]:
                    tel_clean = (s_row["telefono"] or "").strip()[:40]
            else:
                sede_id_final = None
    else:
        sede_id_final = sede_id_prev
        sede_nom_final = sede_nom_prev if sede_nombre is None else (sede_nombre or "").strip()[:120]

    est_ent_prev = (prev["estado_entrega"] if "estado_entrega" in prev_keys and prev["estado_entrega"] else "ENTREGADO")
    f_prog_prev = (prev["fecha_entrega_programada"] if "fecha_entrega_programada" in prev_keys else "") or ""
    h_prog_prev = (prev["hora_entrega_programada"] if "hora_entrega_programada" in prev_keys else "") or ""
    f_real_prev = (prev["fecha_entrega_real"] if "fecha_entrega_real" in prev_keys else "") or ""

    est_ent = est_ent_prev if estado_entrega is None else (
        "PROGRAMADO" if (estado_entrega or "").strip().upper() == "PROGRAMADO" else "ENTREGADO"
    )
    f_ent_prog = f_prog_prev if fecha_entrega_programada is None else (fecha_entrega_programada or "").strip()[:10]
    h_ent_prog = h_prog_prev if hora_entrega_programada is None else (hora_entrega_programada or "").strip()[:32]
    if f_ent_prog:
        parse_date(f_ent_prog)
    if est_ent == "PROGRAMADO":
        if not f_ent_prog:
            f_ent_prog = fecha[:10]
        f_ent_real = ""
    else:
        f_ent_real = f_real_prev or date.today().isoformat() if est_ent_prev == "PROGRAMADO" else (f_real_prev or fecha[:10])

    conn.execute(
        "UPDATE hielo_ventas SET "
        "fecha=?, cliente_id=?, sede_id=?, sede_nombre=?, cliente_nombre=?, dni=?, telefono=?, distrito=?, ubicacion_maps=?, "
        "producto=?, cantidad=?, bonificacion=?, precio_unit=?, delivery_cobrado=?, "
        "subtotal=?, total=?, medio_pago=?, pagado=?, estado_pago=?, "
        "estado_entrega=?, fecha_entrega_programada=?, hora_entrega_programada=?, fecha_entrega_real=?, "
        "observaciones=? WHERE id=?",
        (
            fecha[:10], cli_id_final, sede_id_final, sede_nom_final, cli[:120], dni_clean, tel_clean,
            dist_clean, maps_clean,
            prod, qty, bono_val, r2(p_unit), r2(deliv),
            subtotal, total, medio, pagado_real, estado_pago,
            est_ent, f_ent_prog, h_ent_prog, f_ent_real,
            (observaciones or "").strip()[:300], venta_id,
        ),
    )
    cobros_rows = rows(conn.execute("SELECT id, monto FROM hielo_cobros WHERE venta_id=? ORDER BY id ASC", (venta_id,)))
    if len(cobros_rows) == 1:
        if pagado_real > 0:
            conn.execute(
                "UPDATE hielo_cobros SET fecha=?, monto=?, medio_pago=? WHERE id=?",
                (fecha[:10], pagado_real, medio, cobros_rows[0]["id"]),
            )
        else:
            conn.execute("DELETE FROM hielo_cobros WHERE id=?", (cobros_rows[0]["id"],))
    elif len(cobros_rows) > 1:
        sum_c = r2(sum(float(cr["monto"] or 0.0) for cr in cobros_rows))
        if abs(sum_c - pagado_real) > 0.01:
            if pagado_real <= 0:
                conn.execute("DELETE FROM hielo_cobros WHERE venta_id=?", (venta_id,))
            else:
                delta = r2(pagado_real - sum_c)
                last_c = cobros_rows[-1]
                new_last = r2(float(last_c["monto"] or 0.0) + delta)
                if new_last > 0:
                    conn.execute("UPDATE hielo_cobros SET monto=? WHERE id=?", (new_last, last_c["id"]))
                else:
                    conn.execute("DELETE FROM hielo_cobros WHERE venta_id=?", (venta_id,))
                    tipo_cobro = "ADELANTO" if est_ent == "PROGRAMADO" else "CONTADO"
                    conn.execute(
                        "INSERT INTO hielo_cobros(venta_id, fecha, monto, medio_pago, tipo, notas, creado_por) "
                        "VALUES (?,?,?,?,?,?,?)",
                        (venta_id, fecha[:10], pagado_real, medio, tipo_cobro, "Reconciliado desde edición", (creado_por or prev["creado_por"] or "")[:64]),
                    )
    elif len(cobros_rows) == 0 and pagado_real > 0:
        tipo_cobro = "ADELANTO" if est_ent == "PROGRAMADO" else "CONTADO"
        conn.execute(
            "INSERT INTO hielo_cobros(venta_id, fecha, monto, medio_pago, tipo, notas, creado_por) "
            "VALUES (?,?,?,?,?,?,?)",
            (venta_id, fecha[:10], pagado_real, medio, tipo_cobro, "Actualizado desde edición", (creado_por or prev["creado_por"] or "")[:64]),
        )
    _sync_kardex_venta_hielo(
        conn, venta_id, f_ent_real or fecha, prod, qty, bono_val, cli,
        creado_por or prev["creado_por"], estado_entrega=est_ent,
    )
    _sync_insumos_venta_hielo(
        conn, venta_id, f_ent_real or fecha, prod, qty, bono_val, cli,
        creado_por or prev["creado_por"], estado_entrega=est_ent,
    )
    _sync_disponible_web_paralelo(conn, prev["producto"])
    if prod != prev["producto"]:
        _sync_disponible_web_paralelo(conn, prod)
    return {
        "venta_id": venta_id, "total": total, "pagado": pagado_real,
        "estado_pago": estado_pago, "estado_entrega": est_ent,
    }


def entregar_venta_hielo(
    conn,
    venta_id: int,
    fecha_entrega: str = "",
    monto_cobrar: float = 0.0,
    medio_pago: Optional[str] = None,
    observaciones: str = "",
    creado_por: str = "",
) -> Dict[str, Any]:
    """Confirma la entrega física de un pedido programado, descuenta Kardex y cobra el saldo opcional."""
    hv = conn.execute("SELECT * FROM hielo_ventas WHERE id=?", (int(venta_id),)).fetchone()
    if not hv:
        raise BusinessError("Pedido de hielo no encontrado.")
    if "anulada" in hv.keys() and int(hv["anulada"] or 0) == 1:
        raise BusinessError("Este pedido está anulado. Reactívalo primero si deseas entregarlo.")

    f_ent = (fecha_entrega or "").strip()[:10] or date.today().isoformat()
    parse_date(f_ent)

    total = float(hv["total"] or 0.0)
    pagado_act = float(hv["pagado"] or 0.0)
    saldo = max(0.0, r2(total - pagado_act))
    m_cob = max(0.0, float(monto_cobrar or 0.0))
    aplicado = r2(min(m_cob, saldo)) if (m_cob > 0 and saldo > 0) else 0.0
    nuevo_pagado = r2(min(total, pagado_act + aplicado))
    if nuevo_pagado >= total - 0.01:
        nuevo_estado = "PAGADO"
        nuevo_pagado = r2(total)
    elif nuevo_pagado > 0:
        nuevo_estado = "PARCIAL"
    else:
        nuevo_estado = "PENDIENTE"

    medio_final = (medio_pago or hv["medio_pago"] or "EFECTIVO").strip().upper()
    obs_prev = (hv["observaciones"] or "").strip()
    obs_add = (observaciones or "").strip()
    obs_final = f"{obs_prev} | {obs_add}".strip(" |")[:300] if obs_add else obs_prev

    conn.execute(
        "UPDATE hielo_ventas SET estado_entrega='ENTREGADO', fecha_entrega_real=?, "
        "pagado=?, estado_pago=?, medio_pago=?, observaciones=? WHERE id=?",
        (f_ent, nuevo_pagado, nuevo_estado, medio_final, obs_final, int(venta_id)),
    )
    if aplicado > 0:
        conn.execute(
            "INSERT INTO hielo_cobros(venta_id, fecha, monto, medio_pago, tipo, notas, creado_por) "
            "VALUES (?,?,?,?,?,?,?)",
            (int(venta_id), f_ent, aplicado, medio_final, "SALDO", "Cobro al entregar pedido", creado_por[:64]),
        )
    qty = int(hv["cantidad"] or 0)
    bono = max(0, int(hv["bonificacion"] or 0))
    _sync_kardex_venta_hielo(
        conn, int(venta_id), f_ent, hv["producto"], qty, bono,
        hv["cliente_nombre"] or "Clientes varios", creado_por or (hv["creado_por"] or ""),
        estado_entrega="ENTREGADO",
    )
    _sync_insumos_venta_hielo(
        conn, int(venta_id), f_ent, hv["producto"], qty, bono,
        hv["cliente_nombre"] or "Clientes varios", creado_por or (hv["creado_por"] or ""),
        estado_entrega="ENTREGADO",
    )
    _sync_disponible_web_paralelo(conn, hv["producto"])
    return {
        "venta_id": int(venta_id),
        "fecha_entrega_real": f_ent,
        "monto_cobrado": aplicado,
        "pagado_total": nuevo_pagado,
        "estado_pago": nuevo_estado,
        "bolsas_descontadas": qty + bono,
    }


def cobrar_venta_hielo(
    conn,
    venta_id: int,
    monto: float,
    medio_pago: Optional[str] = None,
    fecha_cobro: str = "",
    creado_por: str = "",
) -> Dict[str, Any]:
    row = conn.execute("SELECT * FROM hielo_ventas WHERE id=?", (venta_id,)).fetchone()
    if not row:
        raise BusinessError("Venta de hielo no encontrada.")
    if "anulada" in row.keys() and int(row["anulada"] or 0) == 1:
        raise BusinessError("Esta venta está anulada. Reactívala primero si deseas registrar cobros.")
    m = float(monto)
    if m <= 0:
        raise BusinessError("El monto a cobrar debe ser mayor a 0.")
    f_cobro = (fecha_cobro or "").strip()[:10] or date.today().isoformat()
    parse_date(f_cobro)
    total = float(row["total"] or 0.0)
    pagado_act = float(row["pagado"] or 0.0)
    saldo = max(0.0, r2(total - pagado_act))
    if saldo <= 0.0:
        raise BusinessError("Esta venta de hielo ya se encuentra completamente pagada.")
    aplicado = r2(min(m, saldo))
    nuevo_pagado = r2(min(total, pagado_act + aplicado))
    nuevo_estado = "PAGADO" if nuevo_pagado >= total - 0.01 else ("PARCIAL" if nuevo_pagado > 0 else "PENDIENTE")
    if nuevo_estado == "PAGADO":
        nuevo_pagado = r2(total)
    medio_final = (medio_pago or row["medio_pago"] or "EFECTIVO").strip().upper()
    conn.execute(
        "UPDATE hielo_ventas SET pagado=?, estado_pago=?, medio_pago=? WHERE id=?",
        (nuevo_pagado, nuevo_estado, medio_final, venta_id),
    )
    est_ent = (row["estado_entrega"] if "estado_entrega" in row.keys() and row["estado_entrega"] else "ENTREGADO")
    conn.execute(
        "INSERT INTO hielo_cobros(venta_id, fecha, monto, medio_pago, tipo, notas, creado_por) "
        "VALUES (?,?,?,?,?,?,?)",
        (
            venta_id, f_cobro, aplicado, medio_final,
            "ADELANTO" if est_ent == "PROGRAMADO" else "SALDO",
            "Cobro parcial / saldo", creado_por[:64],
        ),
    )
    return {
        "venta_id": venta_id,
        "monto_aplicado": aplicado,
        "pagado_total": nuevo_pagado,
        "estado_pago": nuevo_estado,
    }


def marcar_venta_hielo_programada(
    conn,
    venta_id: int,
    fecha_entrega_programada: str = "",
    hora_entrega_programada: str = "",
    creado_por: str = "",
) -> Dict[str, Any]:
    """Revierte una venta ENTREGADA activa a pedido PROGRAMADO y restaura su stock físico en Kardex."""
    hv = conn.execute("SELECT * FROM hielo_ventas WHERE id=?", (int(venta_id),)).fetchone()
    if not hv:
        raise BusinessError("Pedido de hielo no encontrado.")
    if "anulada" in hv.keys() and int(hv["anulada"] or 0) == 1:
        raise BusinessError("Este pedido está anulado.")
    if "venta_oficial_id" in hv.keys() and hv["venta_oficial_id"] is not None:
        raise BusinessError(
            f"Este pedido ya tiene comprobante oficial #{hv['venta_oficial_id']}; no puede revertirse a programado."
        )
    f_prog = (fecha_entrega_programada or "").strip()[:10] or (hv["fecha_entrega_programada"] or hv["fecha"])[:10]
    parse_date(f_prog)
    h_prog = (hora_entrega_programada or "").strip()[:32] or (hv["hora_entrega_programada"] or "")[:32]
    conn.execute(
        "UPDATE hielo_ventas SET estado_entrega='PROGRAMADO', fecha_entrega_programada=?, "
        "hora_entrega_programada=?, fecha_entrega_real='' WHERE id=?",
        (f_prog, h_prog, int(venta_id)),
    )
    _sync_kardex_venta_hielo(
        conn, int(venta_id), f_prog, hv["producto"],
        int(hv["cantidad"] or 0), int(hv["bonificacion"] or 0),
        hv["cliente_nombre"] or "Clientes varios", creado_por or (hv["creado_por"] or ""),
        estado_entrega="PROGRAMADO",
    )
    _sync_insumos_venta_hielo(
        conn, int(venta_id), f_prog, hv["producto"],
        int(hv["cantidad"] or 0), int(hv["bonificacion"] or 0),
        hv["cliente_nombre"] or "Clientes varios", creado_por or (hv["creado_por"] or ""),
        estado_entrega="PROGRAMADO",
    )
    _sync_disponible_web_paralelo(conn, hv["producto"])
    return {
        "venta_id": int(venta_id),
        "producto": hv["producto"],
        "bolsas_restauradas": int(hv["cantidad"] or 0) + max(0, int(hv["bonificacion"] or 0)),
        "fecha_entrega_programada": f_prog,
    }


def eliminar_venta_hielo(conn, venta_id: int) -> None:
    prev = conn.execute("SELECT producto FROM hielo_ventas WHERE id=?", (venta_id,)).fetchone()
    ins_cods = [
        r["insumo_codigo"]
        for r in conn.execute("SELECT DISTINCT insumo_codigo FROM hielo_insumos_mov WHERE venta_id=?", (venta_id,)).fetchall()
    ]
    conn.execute("DELETE FROM hielo_insumos_mov WHERE venta_id=?", (venta_id,))
    conn.execute("DELETE FROM hielo_stock_mov WHERE venta_id=?", (venta_id,))
    conn.execute("DELETE FROM hielo_cobros WHERE venta_id=?", (venta_id,))
    cur = conn.execute("DELETE FROM hielo_ventas WHERE id=?", (venta_id,))
    if cur.rowcount == 0:
        raise BusinessError("Venta no encontrada.")
    for icod in ins_cods:
        _recalcular_stock_insumo_hielo(conn, icod)
    if prev:
        _sync_disponible_web_paralelo(conn, prev["producto"])


def anular_venta_hielo(
    conn,
    venta_id: int,
    motivo: str = "",
    destino_devolucion: str = "DEVOLVER_STOCK",
    creado_por: str = "",
    monto_reembolso: float = 0.0,
) -> Dict[str, Any]:
    hv = conn.execute("SELECT * FROM hielo_ventas WHERE id=?", (int(venta_id),)).fetchone()
    if not hv:
        raise BusinessError("Venta de hielo no encontrada.")
    if "anulada" in hv.keys() and int(hv["anulada"] or 0) == 1:
        raise BusinessError("Esta venta ya se encuentra anulada.")
    if "venta_oficial_id" in hv.keys() and hv["venta_oficial_id"] is not None:
        raise BusinessError(
            f"Esta venta está vinculada al comprobante oficial #{hv['venta_oficial_id']}. Anúlalo primero en /ventas."
        )
    destino = (destino_devolucion or "DEVOLVER_STOCK").strip().upper()
    if destino not in ("DEVOLVER_STOCK", "MERMA"):
        destino = "DEVOLVER_STOCK"
    motivo_clean = (motivo or "").strip()[:240]
    total_hv = float(hv["total"] or 0.0)
    reemb = r2(min(max(float(monto_reembolso or 0.0), 0.0), total_hv))
    hoy_iso = date.today().isoformat()
    est_ent_hv = (hv["estado_entrega"] if "estado_entrega" in hv.keys() and hv["estado_entrega"] else "ENTREGADO")
    total_bolsas = int(hv["cantidad"] or 0) + max(0, int(hv["bonificacion"] or 0))
    if est_ent_hv == "PROGRAMADO":
        # El hielo nunca salió de cámara: no crear devolución ni merma en Kardex
        destino = "NO_ENTREGADO"
        ins_cods = [
            r["insumo_codigo"]
            for r in conn.execute("SELECT DISTINCT insumo_codigo FROM hielo_insumos_mov WHERE venta_id=?", (int(venta_id),)).fetchall()
        ]
        conn.execute("DELETE FROM hielo_insumos_mov WHERE venta_id=?", (int(venta_id),))
        for icod in ins_cods:
            _recalcular_stock_insumo_hielo(conn, icod)
        conn.execute("DELETE FROM hielo_stock_mov WHERE venta_id=?", (int(venta_id),))
        conn.execute(
            "UPDATE hielo_ventas SET anulada=1, estado_pago='ANULADA', motivo_anulacion=?, fecha_anulacion=?, "
            "destino_devolucion=?, monto_reembolso=? WHERE id=?",
            (motivo_clean, hoy_iso, destino, reemb, int(venta_id)),
        )
    else:
        conn.execute(
            "UPDATE hielo_ventas SET anulada=1, estado_pago='ANULADA', motivo_anulacion=?, fecha_anulacion=?, "
            "destino_devolucion=?, monto_reembolso=? WHERE id=?",
            (motivo_clean, hoy_iso, destino, reemb, int(venta_id)),
        )
        if destino == "DEVOLVER_STOCK":
            ins_cods = [
                r["insumo_codigo"]
                for r in conn.execute("SELECT DISTINCT insumo_codigo FROM hielo_insumos_mov WHERE venta_id=?", (int(venta_id),)).fetchall()
            ]
            conn.execute("DELETE FROM hielo_insumos_mov WHERE venta_id=?", (int(venta_id),))
            for icod in ins_cods:
                _recalcular_stock_insumo_hielo(conn, icod)
            nota = f"Devolución venta #{venta_id} — {(hv['cliente_nombre'] or '')[:60]}"
            if motivo_clean:
                nota += f" ({motivo_clean[:100]})"
            conn.execute(
                "INSERT INTO hielo_stock_mov(fecha, producto, tipo, cantidad, venta_id, ubicacion, notas, creado_por) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (hoy_iso, hv["producto"], "DEVOLUCION_VENTA", total_bolsas, int(venta_id), "CONGELADORA", nota[:240], (creado_por or "")[:64]),
            )
        else:
            mov = conn.execute(
                "SELECT id, notas FROM hielo_stock_mov WHERE venta_id=? AND tipo='VENTA' ORDER BY id DESC LIMIT 1",
                (int(venta_id),),
            ).fetchone()
            suf = f" [Anulada/Merma: {motivo_clean[:90]}]" if motivo_clean else " [Anulada/Merma]"
            if mov:
                conn.execute(
                    "UPDATE hielo_stock_mov SET tipo='MERMA', notas=? WHERE id=?",
                    (((mov["notas"] or "") + suf)[:240], mov["id"]),
                )
            else:
                conn.execute(
                    "INSERT INTO hielo_stock_mov(fecha, producto, tipo, cantidad, venta_id, ubicacion, notas, creado_por) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (hoy_iso, hv["producto"], "MERMA", total_bolsas, int(venta_id), "CONGELADORA", f"Venta #{venta_id}{suf}"[:240], (creado_por or "")[:64]),
                )
    _sync_disponible_web_paralelo(conn, hv["producto"])
    return {
        "venta_id": int(venta_id),
        "destino_devolucion": destino,
        "bolsas": total_bolsas,
        "producto": hv["producto"],
        "cliente_nombre": hv["cliente_nombre"],
        "monto_reembolso": reemb,
    }


def reactivar_venta_hielo(conn, venta_id: int, creado_por: str = "") -> None:
    hv = conn.execute("SELECT * FROM hielo_ventas WHERE id=?", (int(venta_id),)).fetchone()
    if not hv:
        raise BusinessError("Venta de hielo no encontrada.")
    if "anulada" not in hv.keys() or int(hv["anulada"] or 0) != 1:
        raise BusinessError("Esta venta no está anulada.")
    total = float(hv["total"] or 0.0)
    pagado = float(hv["pagado"] or 0.0)
    if pagado >= total - 0.01:
        nuevo_estado = "PAGADO"
    elif pagado > 0:
        nuevo_estado = "PARCIAL"
    else:
        nuevo_estado = "PENDIENTE"
    conn.execute(
        "UPDATE hielo_ventas SET anulada=0, estado_pago=?, motivo_anulacion='', fecha_anulacion='', "
        "destino_devolucion='', monto_reembolso=0 WHERE id=?",
        (nuevo_estado, int(venta_id)),
    )
    est_ent_hv = (hv["estado_entrega"] if "estado_entrega" in hv.keys() and hv["estado_entrega"] else "ENTREGADO")
    f_ref_hv = (hv["fecha_entrega_real"] if "fecha_entrega_real" in hv.keys() and hv["fecha_entrega_real"] else hv["fecha"])
    _sync_kardex_venta_hielo(
        conn, int(venta_id), str(f_ref_hv)[:10], hv["producto"],
        int(hv["cantidad"] or 0), int(hv["bonificacion"] or 0),
        hv["cliente_nombre"] or "Clientes varios", creado_por or (hv["creado_por"] or ""),
        estado_entrega=est_ent_hv,
    )
    _sync_insumos_venta_hielo(
        conn, int(venta_id), str(f_ref_hv)[:10], hv["producto"],
        int(hv["cantidad"] or 0), int(hv["bonificacion"] or 0),
        hv["cliente_nombre"] or "Clientes varios", creado_por or (hv["creado_por"] or ""),
        estado_entrega=est_ent_hv,
    )
    _sync_disponible_web_paralelo(conn, hv["producto"])


def _sincronizar_gasto_a_almacen(
    conn,
    gasto_id: int,
    fecha: str,
    descripcion: str,
    monto: float,
    item_id: int,
    item_cantidad: float,
    creado_por: str = "",
) -> Dict[str, Any]:
    """Ingresa un gasto rápido al almacén (`items` + `movimientos_inv`) y sincroniza `hielo_insumos` si aplica."""
    it = conn.execute("SELECT * FROM items WHERE id=?", (int(item_id),)).fetchone()
    if not it:
        raise BusinessError("Insumo de almacén no encontrado.")
    qty = round(float(item_cantidad or 0.0), 4)
    if qty <= 0:
        raise BusinessError("La cantidad a ingresar al almacén debe ser mayor a 0.")
    m = r2(max(0.0, float(monto or 0.0)))
    cu = (m / qty) if qty > 0 else 0.0
    ref = f"Gasto #{int(gasto_id)} · {(descripcion or '').strip()[:60]}"
    inv_ingreso(conn, int(item_id), str(fecha)[:10], qty, cu, ref)
    mv_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    him_id = None
    sinc_hielo = False
    if conn.execute("SELECT 1 FROM hielo_insumos WHERE codigo=?", (it["codigo"],)).fetchone():
        him_id = int(conn.execute(
            "INSERT INTO hielo_insumos_mov(fecha, insumo_codigo, tipo, cantidad, venta_id, costo_total, notas, creado_por) "
            "VALUES (?,?, 'COMPRA', ?, NULL, ?, ?, ?)",
            (str(fecha)[:10], it["codigo"], qty, m, ref, (creado_por or "")[:64]),
        ).lastrowid)
        if m > 0:
            conn.execute("UPDATE hielo_insumos SET costo_unit=? WHERE codigo=?", (round(cu, 4), it["codigo"]))
        sinc_hielo = True
    conn.execute(
        "UPDATE movimientos_inv SET hielo_gasto_id=?, hielo_insumo_mov_id=? WHERE id=?",
        (int(gasto_id), him_id, int(mv_id)),
    )
    _recalcular_stock_item_unificado(conn, it["codigo"])
    return {"codigo": it["codigo"], "nombre": it["nombre"], "cantidad": qty, "sincronizado_hielo": sinc_hielo}


def crear_gasto_hielo(
    conn,
    fecha: str,
    categoria: str,
    descripcion: str,
    monto: float,
    proveedor: str = "",
    medio_pago: str = "EFECTIVO",
    observaciones: str = "",
    creado_por: str = "",
    item_id: Optional[int] = None,
    item_cantidad: float = 0.0,
    registrar_en_almacen: bool = True,
    tiene_comprobante: bool = False,
    tipo_comprobante: str = "",
    serie_comprobante: str = "",
    numero_comprobante: str = "",
    ruc_proveedor: str = "",
) -> int:
    parse_date(fecha)
    desc = (descripcion or "").strip()
    if not desc:
        raise BusinessError("La descripción del gasto es obligatoria.")
    m = float(monto)
    if m <= 0:
        raise BusinessError("El monto del gasto debe ser mayor a 0.")
    cat = (categoria or "Otros").strip()[:80]
    medio = (medio_pago or "EFECTIVO").strip().upper()
    cfg_op = get_config(conn)
    fase_op = (cfg_op.get("modo_operacion") or "PREOPERATIVO").strip().upper()
    if fase_op not in ("PREOPERATIVO", "OPERATIVO"):
        fase_op = "PREOPERATIVO"
    it_row = None
    qty = round(float(item_cantidad or 0.0), 4)
    if item_id and int(item_id) > 0 and qty > 0:
        it_row = conn.execute("SELECT id, codigo, nombre FROM items WHERE id=?", (int(item_id),)).fetchone()
        if not it_row:
            raise BusinessError("Insumo seleccionado para almacén no existe.")
    tc_val = 1 if tiene_comprobante else 0
    gid = int(conn.execute(
        "INSERT INTO hielo_gastos("
        "fecha, categoria, descripcion, proveedor, monto, medio_pago, periodo_contable, observaciones, creado_por, "
        "item_id, item_cantidad, item_codigo, item_nombre, "
        "tiene_comprobante, tipo_comprobante, serie_comprobante, numero_comprobante, ruc_proveedor"
        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            fecha[:10], cat, desc[:200], (proveedor or "").strip()[:120],
            r2(m), medio, fase_op, (observaciones or "").strip()[:300], creado_por[:64],
            int(it_row["id"]) if it_row else None,
            qty if it_row else None,
            it_row["codigo"] if it_row else "",
            it_row["nombre"] if it_row else "",
            tc_val,
            (tipo_comprobante or "").strip()[:20] if tc_val else "",
            (serie_comprobante or "").strip()[:20] if tc_val else "",
            (numero_comprobante or "").strip()[:24] if tc_val else "",
            (ruc_proveedor or "").strip()[:20] if tc_val else "",
        ),
    ).lastrowid)
    if it_row and registrar_en_almacen:
        _sincronizar_gasto_a_almacen(
            conn, gid, fecha[:10], desc, r2(m), int(it_row["id"]), qty, creado_por=creado_por
        )
    return gid


def vincular_gasto_existente_almacen(
    conn, gasto_id: int, item_id: int, cantidad: float, creado_por: str = ""
) -> Dict[str, Any]:
    """Vincula un gasto rápido existente al almacén (`items` + `hielo_insumos`) sin duplicar el egreso en caja."""
    g = conn.execute("SELECT * FROM hielo_gastos WHERE id=?", (int(gasto_id),)).fetchone()
    if not g:
        raise BusinessError("Gasto rápido no encontrado.")
    if g["item_id"]:
        raise BusinessError("Este gasto ya fue ingresado al almacén anteriormente.")
    it = conn.execute("SELECT id, codigo, nombre FROM items WHERE id=?", (int(item_id),)).fetchone()
    if not it:
        raise BusinessError("Insumo de almacén no encontrado.")
    qty = round(float(cantidad or 0.0), 4)
    if qty <= 0:
        raise BusinessError("La cantidad debe ser mayor a 0.")
    conn.execute(
        "UPDATE hielo_gastos SET item_id=?, item_cantidad=?, item_codigo=?, item_nombre=? WHERE id=?",
        (int(it["id"]), qty, it["codigo"], it["nombre"], int(gasto_id)),
    )
    return _sincronizar_gasto_a_almacen(
        conn, int(gasto_id), g["fecha"], g["descripcion"], float(g["monto"] or 0.0),
        int(it["id"]), qty, creado_por=creado_por,
    )


def detectar_posibles_duplicados_egresos(
    conn, anio: Optional[int] = None, fase: str = "TODOS"
) -> List[Dict[str, Any]]:
    """Detecta posibles gastos duplicados (Gasto Rápido vs Compra Formal o Gasto Rápido repetido)."""
    f_norm = (fase or "TODOS").strip().upper()
    params_g: List[Any] = []
    where_g = ["compra_oficial_id IS NULL"]
    params_c: List[Any] = []
    where_c = ["1=1"]
    if anio:
        where_g.append("substr(fecha, 1, 4) = ?")
        params_g.append(str(int(anio)))
        where_c.append("substr(fecha, 1, 4) = ?")
        params_c.append(str(int(anio)))
    if f_norm in ("PREOPERATIVO", "OPERATIVO"):
        where_g.append("COALESCE(periodo_contable,'PREOPERATIVO') = ?")
        params_g.append(f_norm)
        where_c.append("COALESCE(periodo_contable,'OPERATIVO') = ?")
        params_c.append(f_norm)

    gastos = rows(conn.execute(
        f"SELECT id, fecha, categoria, descripcion, monto FROM hielo_gastos WHERE {' AND '.join(where_g)} ORDER BY fecha DESC, id DESC",
        params_g,
    ))
    compras = rows(conn.execute(
        f"SELECT id, fecha, prov_nombre, descripcion, total FROM compras WHERE {' AND '.join(where_c)} ORDER BY fecha DESC, id DESC",
        params_c,
    ))
    alertas: List[Dict[str, Any]] = []
    # 1. Gasto Rápido vs Compra Formal (misma fecha y mismo monto ±0.01)
    for g in gastos:
        for c in compras:
            if g["fecha"] == c["fecha"] and abs(float(g["monto"] or 0.0) - float(c["total"] or 0.0)) <= 0.01:
                alertas.append({
                    "tipo": "RAPIDO_VS_FORMAL",
                    "fecha": g["fecha"],
                    "monto": r2(float(g["monto"] or 0.0)),
                    "detalle_a": f"Gasto rápido: {g['descripcion']} ({g['categoria']})",
                    "detalle_b": f"Compra formal #{c['id']}: {c['prov_nombre'] or c['descripcion'] or ''}",
                    "gasto_id": g["id"],
                })
                if len(alertas) >= 10:
                    return alertas
    # 2. Dos Gastos Rápidos idénticos en fecha y monto
    for i in range(len(gastos)):
        for j in range(i + 1, len(gastos)):
            a, b = gastos[i], gastos[j]
            if a["fecha"] == b["fecha"] and abs(float(a["monto"] or 0.0) - float(b["monto"] or 0.0)) <= 0.01:
                alertas.append({
                    "tipo": "RAPIDO_REPETIDO",
                    "fecha": a["fecha"],
                    "monto": r2(float(a["monto"] or 0.0)),
                    "detalle_a": f"#{a['id']}: {a['descripcion']}",
                    "detalle_b": f"#{b['id']}: {b['descripcion']}",
                    "gasto_id": a["id"],
                })
                if len(alertas) >= 10:
                    return alertas
    return alertas


def actualizar_gasto_hielo(
    conn,
    gasto_id: int,
    fecha: str,
    categoria: str,
    descripcion: str,
    monto: float,
    proveedor: str = "",
    medio_pago: str = "EFECTIVO",
    observaciones: str = "",
    tiene_comprobante: Optional[bool] = None,
    tipo_comprobante: str = "",
    serie_comprobante: str = "",
    numero_comprobante: str = "",
    ruc_proveedor: str = "",
) -> None:
    prev = conn.execute(
        "SELECT id, item_id, item_codigo, item_cantidad, "
        "COALESCE(tiene_comprobante, 0) AS tc, COALESCE(tipo_comprobante, '') AS tdoc, "
        "COALESCE(serie_comprobante, '') AS sdoc, COALESCE(numero_comprobante, '') AS ndoc, "
        "COALESCE(ruc_proveedor, '') AS rdoc "
        "FROM hielo_gastos WHERE id=?",
        (int(gasto_id),),
    ).fetchone()
    if not prev:
        raise BusinessError("Gasto de hielo no encontrado.")
    parse_date(fecha)
    desc = (descripcion or "").strip()
    if not desc:
        raise BusinessError("La descripción del gasto es obligatoria.")
    m = float(monto)
    if m <= 0:
        raise BusinessError("El monto del gasto debe ser mayor a 0.")
    cat = (categoria or "Otros").strip()[:80]
    medio = (medio_pago or "EFECTIVO").strip().upper()
    if tiene_comprobante is None:
        tc_val = int(prev["tc"] or 0)
        td_val, sd_val, nd_val, rd_val = prev["tdoc"], prev["sdoc"], prev["ndoc"], prev["rdoc"]
    else:
        tc_val = 1 if tiene_comprobante else 0
        td_val = (tipo_comprobante or "").strip()[:20] if tc_val else ""
        sd_val = (serie_comprobante or "").strip()[:20] if tc_val else ""
        nd_val = (numero_comprobante or "").strip()[:24] if tc_val else ""
        rd_val = (ruc_proveedor or "").strip()[:20] if tc_val else ""
    conn.execute(
        "UPDATE hielo_gastos SET "
        "fecha=?, categoria=?, descripcion=?, proveedor=?, monto=?, medio_pago=?, observaciones=?, "
        "tiene_comprobante=?, tipo_comprobante=?, serie_comprobante=?, numero_comprobante=?, ruc_proveedor=? "
        "WHERE id=?",
        (
            fecha[:10], cat, desc[:200], (proveedor or "").strip()[:120],
            r2(m), medio, (observaciones or "").strip()[:300],
            tc_val, td_val, sd_val, nd_val, rd_val, int(gasto_id),
        ),
    )
    # v6.6.0: mantener sincronizado el costo/fecha del movimiento de almacén vinculado
    if prev["item_id"]:
        like_ref = f"Gasto #{int(gasto_id)}%"
        qty_it = float(prev["item_cantidad"] or 0.0)
        nuevo_cu = round(r2(m) / qty_it, 4) if qty_it > 0 else 0.0
        if nuevo_cu > 0:
            conn.execute(
                "UPDATE movimientos_inv SET fecha=?, costo_unit=? WHERE item_id=? AND referencia LIKE ?",
                (fecha[:10], nuevo_cu, int(prev["item_id"]), like_ref),
            )
            conn.execute(
                "UPDATE items SET costo_promedio=? WHERE id=?",
                (nuevo_cu, int(prev["item_id"])),
            )
        else:
            conn.execute(
                "UPDATE movimientos_inv SET fecha=? WHERE item_id=? AND referencia LIKE ?",
                (fecha[:10], int(prev["item_id"]), like_ref),
            )
        if prev["item_codigo"]:
            conn.execute(
                "UPDATE hielo_insumos_mov SET fecha=?, costo_total=? WHERE insumo_codigo=? AND notas LIKE ?",
                (fecha[:10], r2(m), str(prev["item_codigo"]), like_ref),
            )
            if nuevo_cu > 0:
                conn.execute(
                    "UPDATE hielo_insumos SET costo_unit=? WHERE codigo=?",
                    (nuevo_cu, str(prev["item_codigo"])),
                )


def listar_maquinas_hielo(conn) -> List[Dict[str, Any]]:
    """Lista las máquinas/equipos de frío registrados en Operación Hielo."""
    return rows(conn.execute("SELECT * FROM hielo_maquinas ORDER BY id ASC"))


def diagnosticar_salud_datos(conn) -> Dict[str, Any]:
    """Diagnóstico en vivo (solo lectura) de integridad, duplicaciones y enlaces faltantes en la BD."""
    hoy_iso = date.today().isoformat()
    try:
        integrity = str(conn.execute("PRAGMA integrity_check").fetchone()[0] or "ok")
    except Exception as exc:
        integrity = f"error: {exc}"

    conteos = {
        "hielo_ventas_activas": int(conn.execute(
            "SELECT COUNT(*) FROM hielo_ventas WHERE COALESCE(anulada,0)=0"
        ).fetchone()[0] or 0),
        "hielo_programados": int(conn.execute(
            "SELECT COUNT(*) FROM hielo_ventas WHERE COALESCE(anulada,0)=0 AND COALESCE(estado_entrega,'ENTREGADO')='PROGRAMADO'"
        ).fetchone()[0] or 0),
        "hielo_gastos": int(conn.execute("SELECT COUNT(*) FROM hielo_gastos").fetchone()[0] or 0),
        "ventas_oficiales": int(conn.execute("SELECT COUNT(*) FROM ventas").fetchone()[0] or 0),
        "compras_formales": int(conn.execute("SELECT COUNT(*) FROM compras").fetchone()[0] or 0),
        "clientes": int(conn.execute("SELECT COUNT(*) FROM clientes WHERE activo=1").fetchone()[0] or 0),
    }

    gastos_insumos_sin_almacen = rows(conn.execute(
        "SELECT id, fecha, categoria, descripcion, monto FROM hielo_gastos "
        "WHERE item_id IS NULL AND ("
        "  LOWER(COALESCE(categoria,'') || ' ' || COALESCE(descripcion,'')) LIKE '%bolsa%' OR "
        "  LOWER(COALESCE(categoria,'') || ' ' || COALESCE(descripcion,'')) LIKE '%precinto%' OR "
        "  LOWER(COALESCE(categoria,'') || ' ' || COALESCE(descripcion,'')) LIKE '%empaque%' OR "
        "  LOWER(COALESCE(categoria,'') || ' ' || COALESCE(descripcion,'')) LIKE '%insumo%'"
        ") ORDER BY fecha DESC, id DESC LIMIT 20"
    ))

    posibles_duplicados = detectar_posibles_duplicados_egresos(conn, fase="TODOS")

    ventas_hielo_sin_cliente = int(conn.execute(
        "SELECT COUNT(*) FROM hielo_ventas "
        "WHERE COALESCE(anulada,0)=0 AND cliente_id IS NULL "
        "AND TRIM(COALESCE(cliente_nombre,'')) != '' "
        "AND LOWER(TRIM(cliente_nombre)) NOT IN ('clientes varios','cliente varios','varios','publico general','público general')"
    ).fetchone()[0] or 0)

    programados_atrasados = int(conn.execute(
        "SELECT COUNT(*) FROM hielo_ventas "
        "WHERE COALESCE(anulada,0)=0 AND COALESCE(estado_entrega,'ENTREGADO')='PROGRAMADO' "
        "AND COALESCE(NULLIF(fecha_entrega_programada,''), fecha) < ?",
        (hoy_iso,),
    ).fetchone()[0] or 0)

    descuadres_empaque: List[Dict[str, Any]] = []
    for r in conn.execute(
        "SELECT hi.codigo, hi.nombre, hi.unidad, hi.stock_actual AS stock_hielo, "
        "COALESCE(it.stock, 0) AS stock_items "
        "FROM hielo_insumos hi LEFT JOIN items it ON it.codigo = hi.codigo "
        "WHERE hi.activo=1 ORDER BY hi.codigo"
    ):
        dif = r2(float(r["stock_items"] or 0) - float(r["stock_hielo"] or 0))
        if abs(dif) > 0.01:
            descuadres_empaque.append({
                "codigo": r["codigo"],
                "nombre": r["nombre"],
                "unidad": r["unidad"],
                "stock_items": r2(float(r["stock_items"] or 0)),
                "stock_hielo": r2(float(r["stock_hielo"] or 0)),
                "diferencia": dif,
            })

    total_hallazgos = (
        len(gastos_insumos_sin_almacen)
        + len(posibles_duplicados)
        + (1 if ventas_hielo_sin_cliente > 0 else 0)
        + (1 if programados_atrasados > 0 else 0)
    )

    return {
        "integrity": integrity,
        "conteos": conteos,
        "gastos_insumos_sin_almacen": gastos_insumos_sin_almacen,
        "posibles_duplicados": posibles_duplicados,
        "ventas_hielo_sin_cliente": ventas_hielo_sin_cliente,
        "programados_atrasados": programados_atrasados,
        "descuadres_empaque": descuadres_empaque,
        "total_hallazgos": total_hallazgos,
    }


def reparar_salud_datos_seguro(conn) -> Dict[str, int]:
    """Reparaciones no destructivas: reconcilia Kardex hielo y vincula cliente_id por coincidencia exacta."""
    from database import reconciliar_kardex_hielo

    rec = reconciliar_kardex_hielo(conn)
    kardex_corr = int(rec.get("eliminados_programados", 0)) + int(rec.get("faltantes_creados", 0)) + int(rec.get("corregidos", 0))

    vinculados = 0
    sin_cli = conn.execute(
        "SELECT id, cliente_nombre FROM hielo_ventas "
        "WHERE COALESCE(anulada,0)=0 AND cliente_id IS NULL "
        "AND TRIM(COALESCE(cliente_nombre,'')) != '' "
        "AND LOWER(TRIM(cliente_nombre)) NOT IN ('clientes varios','cliente varios','varios','publico general','público general')"
    ).fetchall()
    for hv in sin_cli:
        match = conn.execute(
            "SELECT id FROM clientes WHERE activo=1 AND LOWER(TRIM(nombre))=LOWER(TRIM(?)) "
            "ORDER BY id ASC LIMIT 1",
            (hv["cliente_nombre"],),
        ).fetchone()
        if match:
            conn.execute("UPDATE hielo_ventas SET cliente_id=? WHERE id=?", (int(match["id"]), int(hv["id"])))
            vinculados += 1

    return {"kardex_corregidos": kardex_corr, "clientes_vinculados": vinculados}


def ventas_oficiales_independientes(
    conn,
    periodo: str = "TODOS",
    fase: str = "TODOS",
) -> List[Dict[str, Any]]:
    """Lista comprobantes de `ventas` que NO provienen de `hielo_ventas` (evita duplicar en vista unificada)."""
    where = ["NOT EXISTS (SELECT 1 FROM hielo_ventas hv WHERE hv.venta_oficial_id = v.id)"]
    params: List[Any] = []
    per = (periodo or "TODOS").strip()
    if per and per != "TODOS":
        where.append("substr(v.fecha, 1, 7) = ?")
        params.append(per[:7])
    f_ok = (fase or "TODOS").strip().upper()
    if f_ok in ("PREOPERATIVO", "OPERATIVO"):
        where.append("COALESCE(NULLIF(TRIM(v.periodo_contable), ''), 'OPERATIVO') = ?")
        params.append(f_ok)

    sql = (
        "SELECT v.id, v.fecha, v.tipo_doc, v.serie, v.numero, v.total, v.pagado, "
        "v.estado_pago, v.medio_pago, COALESCE(NULLIF(TRIM(v.periodo_contable), ''), 'OPERATIVO') AS periodo_contable, "
        "COALESCE(v.sunat_portal_estado, 'PENDIENTE_PORTAL') AS sunat_portal_estado, "
        "c.nombre AS cliente_nombre, c.zona "
        "FROM ventas v JOIN clientes c ON c.id = v.cliente_id "
        f"WHERE {' AND '.join(where)} "
        "ORDER BY v.fecha DESC, v.id DESC LIMIT 250"
    )
    lista = rows(conn.execute(sql, params))
    if not lista:
        return []
    vids = [int(x["id"]) for x in lista]
    ph = ",".join("?" for _ in vids)
    items_by_v: Dict[int, List[str]] = defaultdict(list)
    for it in conn.execute(
        f"SELECT venta_id, cantidad, producto FROM venta_items WHERE venta_id IN ({ph}) ORDER BY id",
        vids,
    ):
        items_by_v[int(it["venta_id"])].append(f"{int(it['cantidad'])}× {it['producto']}")
    for v in lista:
        total = float(v.get("total") or 0.0)
        pagado = float(v.get("pagado") or 0.0)
        v["comprobante"] = f"{v['serie']}-{int(v['numero']):08d}"
        v["saldo"] = r2(max(total - pagado, 0.0))
        v["resumen_items"] = ", ".join(items_by_v.get(int(v["id"]), [])) or "—"
    return lista


def egresos_unificados_listado(
    conn,
    anio: int,
    fase: str = "TODOS",
) -> List[Dict[str, Any]]:
    """Une gastos rápidos (sin factura) y compras formales (SUNAT) en un solo libro cronológico de lectura."""
    fase_ok = (fase or "TODOS").strip().upper()
    consolidado = resumen_consolidado_negocio(conn, anio=anio, fase=fase_ok)
    gastos_rapidos = consolidado.get("gastos_operativos", [])
    compras_all = compras_listado(conn)
    if fase_ok in ("PREOPERATIVO", "OPERATIVO"):
        compras_filt = [c for c in compras_all if (c.get("periodo_contable") or "OPERATIVO").upper() == fase_ok]
    else:
        compras_filt = compras_all
    anio_str = str(anio)
    compras_filt = [c for c in compras_filt if str(c.get("fecha") or "").startswith(anio_str)]

    unif: List[Dict[str, Any]] = []
    for idx, g in enumerate(gastos_rapidos):
        tc_g = int(g.get("tiene_comprobante") or 0)
        if tc_g == 1:
            t_lbl = (g.get("tipo_comprobante") or "DOC").strip()
            s_lbl = (g.get("serie_comprobante") or "").strip()
            n_lbl = (g.get("numero_comprobante") or "").strip()
            sn_lbl = f"{s_lbl}-{n_lbl}" if (s_lbl and n_lbl) else (s_lbl or n_lbl)
            doc_g = f"{t_lbl} · {sn_lbl}".strip(" ·")
        else:
            doc_g = "Sin comprobante"
        unif.append({
            "origen": "SIN_FACTURA",
            "tiene_comprobante": tc_g,
            "tipo_comprobante": g.get("tipo_comprobante") or "",
            "serie_comprobante": g.get("serie_comprobante") or "",
            "numero_comprobante": g.get("numero_comprobante") or "",
            "ruc_proveedor": g.get("ruc_proveedor") or "",
            "id": int(g["id"]),
            "idx_rapido": idx,
            "fecha": g.get("fecha") or "",
            "fase": g.get("fase") or "PREOPERATIVO",
            "categoria": g.get("categoria") or "Otros",
            "grupo_gerencial": clasificar_grupo_egreso(g.get("categoria") or "", "", g.get("item_id")),
            "descripcion": g.get("descripcion") or "",
            "proveedor": g.get("proveedor") or "",
            "medio_pago": g.get("medio_pago") or "EFECTIVO",
            "monto": r2(float(g.get("monto") or 0.0)),
            "doc_label": doc_g,
            "item_id": g.get("item_id"),
            "item_codigo": g.get("item_codigo") or "",
            "item_cantidad": g.get("item_cantidad") or 0,
            "item_nombre": g.get("item_nombre") or "",
            "observaciones": g.get("observaciones") or "",
            "credito_fiscal": 0.0,
            "tratamiento_renta": "",
        })
    for c in compras_filt:
        num = c.get("numero") or c.get("constancia") or ""
        ser = c.get("serie") or ""
        doc_lbl = f"{c.get('tipo_doc', '')} · {ser}-{num}" if (ser or num) else str(c.get('tipo_doc', 'DOC'))
        unif.append({
            "origen": "CON_FACTURA",
            "tiene_comprobante": 1,
            "tipo_comprobante": c.get("tipo_doc") or "",
            "serie_comprobante": ser,
            "numero_comprobante": num,
            "ruc_proveedor": c.get("prov_doc_num") or "",
            "id": int(c["id"]),
            "idx_rapido": -1,
            "fecha": c.get("fecha") or "",
            "fase": (c.get("periodo_contable") or "OPERATIVO").upper(),
            "categoria": c.get("categoria") or "",
            "grupo_gerencial": clasificar_grupo_egreso(c.get("categoria") or "", c.get("grupo") or "", c.get("item_id")),
            "descripcion": c.get("descripcion") or c.get("categoria") or "",
            "proveedor": c.get("prov_nombre") or "",
            "medio_pago": c.get("medio_pago") or "",
            "monto": r2(float(c.get("total") or 0.0)),
            "doc_label": doc_lbl.strip(" ·-"),
            "item_id": None,
            "item_codigo": "",
            "item_cantidad": 0,
            "item_nombre": "",
            "observaciones": c.get("motivo_observacion") or "",
            "credito_fiscal": r2(float(c.get("credito_fiscal") or 0.0)),
            "tratamiento_renta": c.get("tratamiento_renta") or "",
        })
    for u in unif:
        meta_g = GRUPOS_EGRESO_MAP.get(u["grupo_gerencial"], {"nombre": "Otros", "icono": "📌"})
        u["grupo_nombre"] = meta_g["nombre"]
        u["grupo_icono"] = meta_g["icono"]
    unif.sort(key=lambda x: (x["fecha"], x["id"]), reverse=True)
    return unif


def resumen_egresos_por_grupo(egresos: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Resume los egresos unificados en los 5 grupos gerenciales estándar con cantidad, total y %."""
    agg: Dict[str, Dict[str, Any]] = {
        cod: {"codigo": cod, "nombre": nom, "icono": ic, "cantidad": 0, "total": 0.0, "pct": 0.0}
        for cod, nom, ic in GRUPOS_EGRESO
    }
    gran_total = 0.0
    for e in egresos:
        g = e.get("grupo_gerencial") or clasificar_grupo_egreso(e.get("categoria") or "", "", e.get("item_id"))
        if g not in agg:
            g = "OTROS"
        m = float(e.get("monto") or 0.0)
        agg[g]["cantidad"] += 1
        agg[g]["total"] = r2(agg[g]["total"] + m)
        gran_total = r2(gran_total + m)
    out: List[Dict[str, Any]] = []
    for cod, _, _ in GRUPOS_EGRESO:
        row = agg[cod]
        row["pct"] = round((row["total"] / gran_total) * 100.0, 1) if gran_total > 0 else 0.0
        out.append(row)
    return out


def eliminar_gasto_hielo(conn, gasto_id: int) -> None:
    prev = conn.execute(
        "SELECT id, item_id, item_codigo FROM hielo_gastos WHERE id=?", (int(gasto_id),)
    ).fetchone()
    if not prev:
        raise BusinessError("Gasto de hielo no encontrado.")
    conn.execute("DELETE FROM hielo_gastos WHERE id=?", (int(gasto_id),))
    if prev["item_id"]:
        like_ref = f"Gasto #{int(gasto_id)}%"
        conn.execute(
            "DELETE FROM movimientos_inv WHERE hielo_gasto_id=? OR (item_id=? AND referencia LIKE ?)",
            (int(gasto_id), int(prev["item_id"]), like_ref),
        )
        if prev["item_codigo"]:
            conn.execute(
                "DELETE FROM hielo_insumos_mov WHERE notas LIKE ?",
                (like_ref,),
            )
            _recalcular_stock_item_unificado(conn, prev["item_codigo"])
        else:
            r_cod = conn.execute("SELECT codigo FROM items WHERE id=?", (int(prev["item_id"]),)).fetchone()
            if r_cod:
                _recalcular_stock_item_unificado(conn, r_cod["codigo"])


def crear_mov_stock_hielo(
    conn,
    fecha: str,
    producto: str,
    tipo: str,
    cantidad: int,
    notas: str = "",
    creado_por: str = "",
    fecha_inicio: str = "",
    hora_inicio: str = "",
    fecha_fin: str = "",
    hora_fin: str = "",
    ubicacion: str = "CONGELADORA",
    maquina_id: Optional[int] = None,
) -> int:
    parse_date(fecha)
    prod = (producto or "").strip().upper()
    if prod not in productos_paralelos_map(conn):
        raise BusinessError(f"El producto '{prod}' no está habilitado en Gestión Paralela.")
    tp = (tipo or "").strip().upper()
    if tp not in TIPOS_MOV_HIELO:
        raise BusinessError(f"Tipo de movimiento de stock inválido: {tp}")
    qty = int(cantidad)
    if qty < 1:
        raise BusinessError("La cantidad debe ser al menos 1 bolsa.")
    ub_set = {c for c, _ in UBICACIONES_HIELO}
    ub_clean = (ubicacion or "CONGELADORA").strip().upper()
    if ub_clean not in ub_set:
        ub_clean = "CONGELADORA"
    maq_val = int(maquina_id) if maquina_id else None
    if maq_val is not None:
        if not conn.execute("SELECT id FROM hielo_maquinas WHERE id=?", (maq_val,)).fetchone():
            maq_val = None
    hor = normalizar_y_validar_horario_hielo(
        fecha[:10], fecha_inicio, hora_inicio, fecha_fin, hora_fin, notas=notas
    )
    mid = int(conn.execute(
        "INSERT INTO hielo_stock_mov("
        "fecha, producto, tipo, cantidad, venta_id, ubicacion, maquina_id, fecha_inicio, hora_inicio, fecha_fin, hora_fin, notas, creado_por"
        ") VALUES (?,?,?,?,NULL,?,?,?,?,?,?,?,?)",
        (
            fecha[:10], prod, tp, qty,
            ub_clean, maq_val,
            hor["fecha_inicio"], hor["hora_inicio"], hor["fecha_fin"], hor["hora_fin"],
            (notas or "").strip()[:240], creado_por[:64],
        ),
    ).lastrowid)
    _sync_disponible_web_paralelo(conn, prod)
    return mid


def actualizar_mov_stock_hielo(
    conn,
    mov_id: int,
    fecha: str,
    producto: str,
    tipo: str,
    cantidad: int,
    notas: str = "",
    fecha_inicio: str = "",
    hora_inicio: str = "",
    fecha_fin: str = "",
    hora_fin: str = "",
    ubicacion: Optional[str] = None,
    maquina_id: Optional[int] = None,
) -> None:
    row = conn.execute("SELECT * FROM hielo_stock_mov WHERE id=?", (mov_id,)).fetchone()
    if not row:
        raise BusinessError("Movimiento de Kardex de hielo no encontrado.")
    if row["venta_id"] is not None:
        raise BusinessError("Este movimiento proviene de una venta: edítalo desde la tabla de Ventas de Hielo.")
    parse_date(fecha)
    prod = (producto or "").strip().upper()
    if prod not in productos_paralelos_map(conn):
        raise BusinessError(f"El producto '{prod}' no está habilitado en Gestión Paralela.")
    tp = (tipo or "").strip().upper()
    if tp not in TIPOS_MOV_HIELO:
        raise BusinessError(f"Tipo de movimiento de stock inválido: {tp}")
    qty = int(cantidad)
    if qty < 1:
        raise BusinessError("La cantidad debe ser al menos 1 bolsa.")
    ub_set = {c for c, _ in UBICACIONES_HIELO}
    if ubicacion is not None:
        ub_clean = (ubicacion or "CONGELADORA").strip().upper()
        if ub_clean not in ub_set:
            ub_clean = "CONGELADORA"
    else:
        ub_clean = (row["ubicacion"] or "CONGELADORA").strip().upper() if "ubicacion" in row.keys() else "CONGELADORA"
    maq_val = int(maquina_id) if maquina_id else None
    if maq_val is not None:
        if not conn.execute("SELECT id FROM hielo_maquinas WHERE id=?", (maq_val,)).fetchone():
            maq_val = None
    hor = normalizar_y_validar_horario_hielo(
        fecha[:10], fecha_inicio, hora_inicio, fecha_fin, hora_fin, notas=notas
    )
    conn.execute(
        "UPDATE hielo_stock_mov SET "
        "fecha=?, producto=?, tipo=?, cantidad=?, ubicacion=?, maquina_id=?, fecha_inicio=?, hora_inicio=?, fecha_fin=?, hora_fin=?, notas=? "
        "WHERE id=?",
        (
            fecha[:10], prod, tp, qty,
            ub_clean, maq_val,
            hor["fecha_inicio"], hor["hora_inicio"], hor["fecha_fin"], hor["hora_fin"],
            (notas or "").strip()[:240], mov_id,
        ),
    )
    _sync_disponible_web_paralelo(conn, row["producto"])
    if prod != row["producto"]:
        _sync_disponible_web_paralelo(conn, prod)


def eliminar_mov_stock_hielo(conn, mov_id: int) -> None:
    row = conn.execute("SELECT id, producto, venta_id FROM hielo_stock_mov WHERE id=?", (mov_id,)).fetchone()
    if not row:
        raise BusinessError("Movimiento de Kardex no encontrado.")
    if row["venta_id"] is not None:
        raise BusinessError("Este movimiento proviene de una venta: elimínalo desde la tabla de Ventas.")
    conn.execute("DELETE FROM hielo_stock_mov WHERE id=?", (mov_id,))
    _sync_disponible_web_paralelo(conn, row["producto"])


def stock_hielo_actual(conn) -> Dict[str, Dict[str, int]]:
    par_codes = list(productos_paralelos_map(conn).keys())
    for c in PRODUCTOS_HIELO:
        if c not in par_codes:
            par_codes.append(c)
    out = {c: {"entradas": 0, "salidas": 0, "stock_actual": 0} for c in par_codes}
    for r in conn.execute("SELECT producto, tipo, SUM(cantidad) AS s FROM hielo_stock_mov GROUP BY producto, tipo"):
        prod = r["producto"]
        if prod not in out:
            out[prod] = {"entradas": 0, "salidas": 0, "stock_actual": 0}
        cant = int(r["s"] or 0)
        if r["tipo"] in HIELO_MOV_ENTRADAS:
            out[prod]["entradas"] += cant
        else:
            out[prod]["salidas"] += cant
    for c in out:
        out[c]["stock_actual"] = out[c]["entradas"] - out[c]["salidas"]
        out[c]["stock_reservado"] = 0
        out[c]["stock_disponible"] = out[c]["stock_actual"]
    try:
        for r in conn.execute(
            "SELECT producto, SUM(cantidad + COALESCE(bonificacion, 0)) AS res "
            "FROM hielo_ventas "
            "WHERE COALESCE(anulada, 0)=0 AND COALESCE(estado_entrega, 'ENTREGADO')='PROGRAMADO' "
            "GROUP BY producto"
        ):
            prod = r["producto"]
            if prod not in out:
                out[prod] = {"entradas": 0, "salidas": 0, "stock_actual": 0, "stock_reservado": 0, "stock_disponible": 0}
            res_q = int(r["res"] or 0)
            out[prod]["stock_reservado"] = res_q
            out[prod]["stock_disponible"] = out[prod]["stock_actual"] - res_q
    except sqlite3.OperationalError:
        pass
    return out


def actualizar_estado_portal_sunat(
    conn, venta_id: int, estado: str, nro_portal: str = "", nota_credito: str = ""
) -> None:
    row = conn.execute("SELECT id FROM ventas WHERE id=?", (int(venta_id),)).fetchone()
    if not row:
        raise BusinessError("Comprobante no encontrado.")
    est = (estado or "PENDIENTE_PORTAL").strip().upper()
    if est not in ESTADOS_PORTAL_SUNAT:
        raise BusinessError(f"Estado de portal SUNAT inválido: {est}")
    nro_clean = (nro_portal or "").strip().upper()[:32]
    nc_clean = (nota_credito or "").strip().upper()[:32]
    conn.execute(
        "UPDATE ventas SET sunat_portal_estado=?, sunat_portal_nro=?, sunat_nota_credito=? WHERE id=?",
        (est, nro_clean, nc_clean, int(venta_id)),
    )


def pasar_venta_hielo_a_oficial(conn, venta_id: int, tipo_doc: str = "03") -> int:
    """Convierte una venta de hielo de periodo OPERATIVO en comprobante oficial (sin duplicar)."""
    cfg = get_config(conn)
    if (cfg.get("modo_operacion") or "PREOPERATIVO").strip().upper() != "OPERATIVO":
        raise BusinessError("Solo puedes pasar ventas a Comprobante Oficial cuando el ERP está en modo OPERATIVO (RUC activo).")
    hv = conn.execute("SELECT * FROM hielo_ventas WHERE id=?", (int(venta_id),)).fetchone()
    if not hv:
        raise BusinessError("Venta de hielo no encontrada.")
    if "anulada" in hv.keys() and int(hv["anulada"] or 0) == 1:
        raise BusinessError("Esta venta está anulada. Reactívala primero si deseas pasarla a comprobante oficial.")
    fase_v = (hv["periodo_contable"] or "PREOPERATIVO").strip().upper()
    if fase_v != "OPERATIVO":
        raise BusinessError("Las ventas del periodo PREOPERATIVO se mantienen fuera de la contabilidad oficial.")
    if hv["venta_oficial_id"] is not None:
        raise BusinessError(f"Esta venta ya fue pasada al comprobante oficial #{hv['venta_oficial_id']}.")
    td = "01" if tipo_doc == "01" else "03"
    cid = int(hv["cliente_id"]) if hv["cliente_id"] else obtener_o_crear_clientes_varios(conn)
    cli = conn.execute("SELECT * FROM clientes WHERE id=?", (cid,)).fetchone()
    if td == "01" and (not cli or cli["doc_tipo"] != "6" or len(cli["doc_num"] or "") != 11):
        raise BusinessError("Para Factura (01) el cliente debe tener RUC de 11 dígitos. Usa Boleta (03) o actualiza el cliente.")
    medio = (hv["medio_pago"] or "EFECTIVO").strip().upper()
    if medio not in MEDIOS_PAGO_VENTA and medio != "YAPE_PLIN":
        medio = "EFECTIVO"
    total_hv = float(hv["total"] or 0.0)
    pagado_hv = float(hv["pagado"] or 0.0)
    # Incluir delivery en el precio unitario efectivo si se cobró aparte
    qty = max(1, int(hv["cantidad"] or 1))
    p_unit_ef = r2(total_hv / qty)
    nota_extra = f"Origen Hielo #{hv['id']}"
    if hv["observaciones"]:
        nota_extra += f" · {hv['observaciones']}"
    vid_of = crear_venta(
        conn,
        VentaIn(
            fecha=str(hv["fecha"])[:10],
            tipo_doc=td,
            cliente_id=cid,
            medio_pago=medio,
            monto_pagado=pagado_hv,
            observaciones=nota_extra[:240],
            items=[
                VentaItemIn(
                    producto=hv["producto"],
                    cantidad=qty,
                    precio_manual=p_unit_ef,
                )
            ],
        ),
    )
    conn.execute("UPDATE hielo_ventas SET venta_oficial_id=? WHERE id=?", (vid_of, int(venta_id)))
    return vid_of


def emitir_comprobante_desde_hielo(
    conn,
    venta_id: int,
    tipo_doc: str,
    ruc: str = "",
    razon_social: str = "",
    direccion: str = "",
    creado_por: str = "",
) -> Dict[str, Any]:
    """Emite Boleta (03) o Factura (01) desde una venta de hielo.

    * Si es Factura (01) y el cliente/venta no tiene RUC válido de 11 dígitos, exige y guarda RUC + Razón Social.
    * En modo OPERATIVO (y venta OPERATIVA) genera/reutiliza el comprobante oficial en tabla `ventas`.
    * En modo PREOPERATIVO mantiene aislamiento total: guarda `tipo_comprobante` + RUC y devuelve PDF/ticket referencial.
    """
    hv = conn.execute("SELECT * FROM hielo_ventas WHERE id=?", (int(venta_id),)).fetchone()
    if not hv:
        raise BusinessError("Venta de hielo no encontrada.")
    if "anulada" in hv.keys() and int(hv["anulada"] or 0) == 1:
        raise BusinessError("No puedes emitir comprobante de una venta anulada.")

    td = "01" if str(tipo_doc or "").strip().upper() in ("01", "FACTURA") else "03"
    fmt = "FACTURA" if td == "01" else "BOLETA"

    ruc_in = "".join(ch for ch in (ruc or "").strip() if ch.isdigit())
    razon_in = (razon_social or "").strip()[:140]
    dir_in = (direccion or "").strip()[:200]

    cli_id = int(hv["cliente_id"]) if hv["cliente_id"] else None
    cli = conn.execute("SELECT * FROM clientes WHERE id=?", (cli_id,)).fetchone() if cli_id else None

    existing_ruc = ""
    if cli and (cli["doc_tipo"] == "6" or len((cli["doc_num"] or "").strip()) == 11):
        cand = "".join(ch for ch in (cli["doc_num"] or "") if ch.isdigit())
        if len(cand) == 11:
            existing_ruc = cand
    if not existing_ruc:
        cand2 = "".join(ch for ch in (hv["dni"] or "") if ch.isdigit())
        if len(cand2) == 11:
            existing_ruc = cand2

    ruc_final = ruc_in or existing_ruc
    if td == "01":
        if len(ruc_final) != 11 or not ruc_final.isdigit():
            raise BusinessError("Para emitir Factura (01) debes ingresar un RUC válido de 11 dígitos.")
        razon_final = razon_in or (cli["nombre"] if cli and (cli["nombre"] or "").lower() not in NOMBRES_CLIENTES_VARIOS else "") or (
            hv["cliente_nombre"] if (hv["cliente_nombre"] or "").lower() not in NOMBRES_CLIENTES_VARIOS else ""
        )
        if not razon_final:
            raise BusinessError("Para emitir Factura (01) debes indicar la Razón Social del cliente.")

        # Actualizar o crear ficha de cliente con RUC y Razón Social
        if cli and (cli["nombre"] or "").lower() not in NOMBRES_CLIENTES_VARIOS:
            conn.execute(
                "UPDATE clientes SET doc_tipo='6', doc_num=?, nombre=?, direccion=COALESCE(NULLIF(?,''), direccion) WHERE id=?",
                (ruc_final, razon_final, dir_in, int(cli["id"])),
            )
            cli_id = int(cli["id"])
        else:
            ex_by_ruc = conn.execute("SELECT id FROM clientes WHERE doc_num=? LIMIT 1", (ruc_final,)).fetchone()
            if ex_by_ruc:
                cli_id = int(ex_by_ruc["id"])
                conn.execute(
                    "UPDATE clientes SET doc_tipo='6', nombre=?, direccion=COALESCE(NULLIF(?,''), direccion) WHERE id=?",
                    (razon_final, dir_in, cli_id),
                )
            else:
                cli_id = int(conn.execute(
                    "INSERT INTO clientes(nombre, doc_tipo, doc_num, telefono, direccion, zona, comentario) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (
                        razon_final, "6", ruc_final, (hv["telefono"] or "").strip()[:40],
                        dir_in, (hv["distrito"] or "Ancón").strip()[:80],
                        "Auto-registrado al emitir Factura desde Hielo",
                    ),
                ).lastrowid)
        conn.execute(
            "UPDATE hielo_ventas SET cliente_id=?, cliente_nombre=?, dni=?, tipo_comprobante=? WHERE id=?",
            (cli_id, razon_final[:120], ruc_final, fmt, int(venta_id)),
        )
    else:
        conn.execute(
            "UPDATE hielo_ventas SET tipo_comprobante=? WHERE id=?",
            (fmt, int(venta_id)),
        )

    cfg = get_config(conn)
    modo_op = (cfg.get("modo_operacion") or "PREOPERATIVO").strip().upper()
    fase_v = (hv["periodo_contable"] or "PREOPERATIVO").strip().upper()

    # Si ya está vinculada a un comprobante oficial
    if hv["venta_oficial_id"] is not None:
        vid_of = int(hv["venta_oficial_id"])
        vof = conn.execute("SELECT serie, numero FROM ventas WHERE id=?", (vid_of,)).fetchone()
        cod_of = f"{vof['serie']}-{int(vof['numero']):08d}" if vof else f"#{vid_of}"
        return {
            "es_oficial": True,
            "formato": fmt,
            "tipo_doc": td,
            "venta_oficial_id": vid_of,
            "codigo": cod_of,
            "ticket_url": f"/comprobantes/venta/{vid_of}",
            "pdf_url": f"/comprobantes/venta/{vid_of}/pdf",
            "ruc_guardado": ruc_final if td == "01" else "",
        }

    # Si ambos están en OPERATIVO -> convertir a comprobante oficial real en `ventas`
    if modo_op == "OPERATIVO" and fase_v == "OPERATIVO":
        vid_of = pasar_venta_hielo_a_oficial(conn, int(venta_id), tipo_doc=td)
        vof = conn.execute("SELECT serie, numero FROM ventas WHERE id=?", (vid_of,)).fetchone()
        cod_of = f"{vof['serie']}-{int(vof['numero']):08d}" if vof else f"#{vid_of}"
        return {
            "es_oficial": True,
            "formato": fmt,
            "tipo_doc": td,
            "venta_oficial_id": vid_of,
            "codigo": cod_of,
            "ticket_url": f"/comprobantes/venta/{vid_of}",
            "pdf_url": f"/comprobantes/venta/{vid_of}/pdf",
            "ruc_guardado": ruc_final if td == "01" else "",
        }

    # Modo PREOPERATIVO: aislamiento total, comprobante referencial descargable/enviable en PDF
    return {
        "es_oficial": False,
        "formato": fmt,
        "tipo_doc": td,
        "venta_oficial_id": None,
        "codigo": f"PRE-{'F' if td == '01' else 'B'}-{int(venta_id):05d}",
        "ticket_url": f"/hielo/ventas/{int(venta_id)}/ticket?formato={fmt}",
        "pdf_url": f"/hielo/ventas/{int(venta_id)}/pdf?formato={fmt}",
        "ruc_guardado": ruc_final if td == "01" else "",
    }


def resumen_hielo(conn, periodo: str, fase: str = "TODOS") -> Dict[str, Any]:
    es_todos = (periodo or "").upper() == "TODOS"
    fase_norm = (fase or "TODOS").strip().upper()
    if fase_norm not in ("TODOS", "PREOPERATIVO", "OPERATIVO"):
        fase_norm = "TODOS"

    wh_v, pr_v = [], []
    wh_g, pr_g = [], []
    if not es_todos:
        wh_v.append("substr(fecha,1,7)=?")
        pr_v.append(periodo)
        wh_g.append("substr(fecha,1,7)=?")
        pr_g.append(periodo)
    if fase_norm in ("PREOPERATIVO", "OPERATIVO"):
        wh_v.append("COALESCE(periodo_contable,'PREOPERATIVO')=?")
        pr_v.append(fase_norm)
        wh_g.append("COALESCE(periodo_contable,'PREOPERATIVO')=?")
        pr_g.append(fase_norm)

    sql_v = "SELECT * FROM hielo_ventas" + (" WHERE " + " AND ".join(wh_v) if wh_v else "") + " ORDER BY fecha DESC, id DESC"
    sql_g = "SELECT * FROM hielo_gastos" + (" WHERE " + " AND ".join(wh_g) if wh_g else "") + " ORDER BY fecha DESC, id DESC"
    sql_gc = (
        "SELECT categoria, ROUND(SUM(monto), 2) AS total FROM hielo_gastos"
        + (" WHERE " + " AND ".join(wh_g) if wh_g else "")
        + " GROUP BY categoria ORDER BY total DESC"
    )
    ventas = rows(conn.execute(sql_v, pr_v))
    for _v in ventas:
        _v["maps_link"] = build_google_maps_link(
            _v.get("ubicacion_maps", ""), "", _v.get("distrito", ""),
            _v.get("cliente_nombre", ""), _v.get("sede_nombre", ""),
        )
    gastos = rows(conn.execute(sql_g, pr_g))
    gastos_cat = rows(conn.execute(sql_gc, pr_g))

    # Totales históricos separados por fase contable:
    # 'ventas_total' y 'pedidos' cuentan SOLO ventas entregadas;
    # 'cobrado_total' incluye todo efectivo cobrado (entregadas + adelantos de programados).
    resumen_fases: Dict[str, Dict[str, Any]] = {}
    for f_nom in ("PREOPERATIVO", "OPERATIVO"):
        rv = conn.execute(
            "SELECT "
            "SUM(CASE WHEN COALESCE(estado_entrega,'ENTREGADO')='ENTREGADO' THEN 1 ELSE 0 END) AS n, "
            "COALESCE(SUM(CASE WHEN COALESCE(estado_entrega,'ENTREGADO')='ENTREGADO' THEN total ELSE 0 END),0) AS tot, "
            "COALESCE(SUM(pagado),0) AS cob "
            "FROM hielo_ventas WHERE COALESCE(periodo_contable,'PREOPERATIVO')=? AND COALESCE(anulada,0)=0",
            (f_nom,),
        ).fetchone()
        rg = conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(monto),0) AS gas "
            "FROM hielo_gastos WHERE COALESCE(periodo_contable,'PREOPERATIVO')=?",
            (f_nom,),
        ).fetchone()
        cob_f = r2(float(rv["cob"] or 0))
        gas_f = r2(float(rg["gas"] or 0))
        resumen_fases[f_nom] = {
            "pedidos": int(rv["n"] or 0),
            "ventas_total": r2(float(rv["tot"] or 0)),
            "cobrado_total": cob_f,
            "gastos_n": int(rg["n"] or 0),
            "gastos_total": gas_f,
            "flujo_neto": r2(cob_f - gas_f),
        }

    ventas_activas = [v for v in ventas if not int(v.get("anulada") or 0)]
    ventas_entregadas = [v for v in ventas_activas if (v.get("estado_entrega") or "ENTREGADO").upper() == "ENTREGADO"]
    ventas_programadas_periodo = [v for v in ventas_activas if (v.get("estado_entrega") or "ENTREGADO").upper() == "PROGRAMADO"]
    ventas_anuladas_count = len(ventas) - len(ventas_activas)

    # Ventas entregadas (solo estas se consideran "vendidas" / entregadas)
    ventas_total = r2(sum(float(v["total"] or 0) for v in ventas_entregadas))
    cobrado_entregadas = r2(sum(float(v["pagado"] or 0) for v in ventas_entregadas))
    adelantos_programados_periodo = r2(sum(float(v["pagado"] or 0) for v in ventas_programadas_periodo))
    cobrado_total = r2(cobrado_entregadas + adelantos_programados_periodo)
    delivery_total = r2(sum(float(v["delivery_cobrado"] or 0) for v in ventas_entregadas))
    por_cobrar = r2(max(0.0, ventas_total - cobrado_entregadas))
    gastos_total = r2(sum(float(g["monto"] or 0) for g in gastos))
    flujo_neto = r2(cobrado_total - gastos_total)
    utilidad_devengada = r2(ventas_total - gastos_total)
    margen_caja_pct = round((flujo_neto / cobrado_total) * 100.0, 1) if cobrado_total > 0 else 0.0

    # Flujo del año de referencia (reinicia cada año) y saldo acumulado histórico (respetando fase)
    anio_ref = int(periodo[:4]) if (not es_todos and len(periodo) >= 4 and periodo[:4].isdigit()) else date.today().year
    wh_fase_v = " AND COALESCE(periodo_contable,'PREOPERATIVO')=?" if fase_norm in ("PREOPERATIVO", "OPERATIVO") else ""
    pr_fase_v = (fase_norm,) if fase_norm in ("PREOPERATIVO", "OPERATIVO") else ()
    wh_fase_g = " WHERE COALESCE(periodo_contable,'PREOPERATIVO')=?" if fase_norm in ("PREOPERATIVO", "OPERATIVO") else ""

    anual_cob = float(conn.execute(
        f"SELECT COALESCE(SUM(pagado), 0) FROM hielo_ventas WHERE COALESCE(anulada,0)=0 AND substr(fecha,1,4)=?{wh_fase_v}",
        (str(anio_ref), *pr_fase_v),
    ).fetchone()[0] or 0)
    anual_gas = float(conn.execute(
        f"SELECT COALESCE(SUM(monto), 0) FROM hielo_gastos WHERE substr(fecha,1,4)=?{wh_fase_v}",
        (str(anio_ref), *pr_fase_v),
    ).fetchone()[0] or 0)
    flujo_neto_anual = r2(anual_cob - anual_gas)

    acum_cob = float(conn.execute(
        f"SELECT COALESCE(SUM(pagado), 0) FROM hielo_ventas WHERE COALESCE(anulada,0)=0{wh_fase_v}",
        pr_fase_v,
    ).fetchone()[0] or 0)
    acum_gas = float(conn.execute(
        f"SELECT COALESCE(SUM(monto), 0) FROM hielo_gastos{wh_fase_g}",
        pr_fase_v,
    ).fetchone()[0] or 0)
    saldo_acumulado_caja = r2(acum_cob - acum_gas)

    # Productos habilitados en Gestión Paralela (siempre incluye ICE15KG e ICE3KG)
    todos_activos = productos_map(conn, solo_activos=True)
    prods_par = productos_paralelos_map(conn)
    cods_par = list(prods_par.keys())
    for c_base in PRODUCTOS_HIELO:
        if c_base not in cods_par:
            cods_par.append(c_base)
    prods_habilitables = [
        p for c, p in todos_activos.items()
        if c not in prods_par and not p.get("requiere_lote")
    ]

    # Kardex cronológico con saldo acumulado por producto
    all_movs = rows(conn.execute(
        "SELECT m.*, COALESCE(NULLIF(TRIM(m.ubicacion),''), 'CONGELADORA') AS ubicacion, "
        "COALESCE(mq.nombre, '') AS maquina_nombre "
        "FROM hielo_stock_mov m "
        "LEFT JOIN hielo_maquinas mq ON mq.id = m.maquina_id "
        "ORDER BY m.fecha ASC, m.id ASC"
    ))
    saldo_running: Dict[str, int] = {c: 0 for c in cods_par}
    produccion_periodo: Dict[str, int] = {c: 0 for c in cods_par}
    kardex_calc: List[Dict[str, Any]] = []
    for m in all_movs:
        prod = m["producto"]
        if prod not in saldo_running:
            saldo_running[prod] = 0
        cant = int(m["cantidad"] or 0)
        es_entrada = m["tipo"] in HIELO_MOV_ENTRADAS
        saldo_running[prod] += cant if es_entrada else -cant
        m["signo"] = 1 if es_entrada else -1
        m["saldo_resultante"] = saldo_running[prod]
        en_periodo = es_todos or str(m["fecha"])[:7] == periodo
        if en_periodo:
            if es_entrada:
                produccion_periodo[prod] = produccion_periodo.get(prod, 0) + cant
            m.update(calcular_metricas_horario_hielo(m))
            kardex_calc.append(m)
    kardex_desc = list(reversed(kardex_calc))
    stock_actual = stock_hielo_actual(conn)

    # KPIs de ventas ENTREGADAS del DÍA actual (pedidos programados NO cuentan como vendidos aún)
    hoy_iso = date.today().isoformat()
    ventas_hoy = rows(conn.execute(
        "SELECT * FROM hielo_ventas "
        "WHERE COALESCE(anulada,0)=0 AND COALESCE(estado_entrega,'ENTREGADO')='ENTREGADO' "
        "AND COALESCE(NULLIF(fecha_entrega_real,''), fecha)=?",
        (hoy_iso,),
    ))
    prog_hoy_rows = rows(conn.execute(
        "SELECT producto, COALESCE(SUM(cantidad),0) AS q FROM hielo_ventas "
        "WHERE COALESCE(anulada,0)=0 AND COALESCE(estado_entrega,'ENTREGADO')='PROGRAMADO' "
        "AND COALESCE(NULLIF(fecha_entrega_programada,''), fecha)<=? GROUP BY producto",
        (hoy_iso,),
    ))
    prog_hoy_map = {r["producto"]: int(r["q"] or 0) for r in prog_hoy_rows}
    hoy_kpi: Dict[str, Dict[str, Any]] = {}
    for code in cods_par:
        sub_h = [v for v in ventas_hoy if v["producto"] == code]
        bolsas_h = sum(int(v["cantidad"] or 0) for v in sub_h)
        bono_h = sum(int(v["bonificacion"] or 0) for v in sub_h)
        ped_h = len(sub_h)
        monto_h = r2(sum(float(v["total"] or 0) for v in sub_h))
        hoy_kpi[code] = {
            "fecha": hoy_iso,
            "bolsas_hoy": bolsas_h,
            "bono_hoy": bono_h,
            "pedidos_hoy": ped_h,
            "monto_hoy": monto_h,
            "pendientes_entrega_hoy": prog_hoy_map.get(code, 0),
            "promedio_bolsas_venta_hoy": round(bolsas_h / ped_h, 1) if ped_h > 0 else 0.0,
            "promedio_soles_venta_hoy": r2(monto_h / ped_h) if ped_h > 0 else 0.0,
        }

    por_producto: Dict[str, Dict[str, Any]] = {}
    for code in cods_par:
        sub = [v for v in ventas_entregadas if v["producto"] == code]
        ped_p = len(sub)
        uni_p = sum(int(v["cantidad"] or 0) for v in sub)
        tot_p = r2(sum(float(v["total"] or 0) for v in sub))
        por_producto[code] = {
            "pedidos": ped_p,
            "unidades": uni_p,
            "bonificacion": sum(int(v["bonificacion"] or 0) for v in sub),
            "total": tot_p,
            "cobrado": r2(sum(float(v["pagado"] or 0) for v in sub)),
            "producido_periodo": produccion_periodo.get(code, 0),
            "promedio_bolsas_venta": round(uni_p / ped_p, 1) if ped_p > 0 else 0.0,
            "promedio_soles_venta": r2(tot_p / ped_p) if ped_p > 0 else 0.0,
        }

    # Serie últimos 6 meses (incluyendo mes actual o seleccionado)
    hoy = date.today()
    ref_y, ref_m = hoy.year, hoy.month
    if not es_todos and len(periodo) == 7 and periodo[4] == "-":
        try:
            ref_y, ref_m = int(periodo[:4]), int(periodo[5:7])
        except ValueError:
            pass
    meses_6: List[str] = []
    for offset in range(5, -1, -1):
        m_idx = (ref_y * 12 + (ref_m - 1)) - offset
        y = m_idx // 12
        m = (m_idx % 12) + 1
        meses_6.append(f"{y:04d}-{m:02d}")

    ing_map = {
        r["p"]: float(r["s"] or 0)
        for r in rows(conn.execute(
            "SELECT substr(fecha,1,7) AS p, SUM(pagado) AS s FROM hielo_ventas WHERE COALESCE(anulada,0)=0 GROUP BY p"
        ))
    }
    gas_map = {
        r["p"]: float(r["s"] or 0)
        for r in rows(conn.execute(
            "SELECT substr(fecha,1,7) AS p, SUM(monto) AS s FROM hielo_gastos GROUP BY p"
        ))
    }
    serie_6m = []
    for p in meses_6:
        ing = r2(ing_map.get(p, 0.0))
        gas = r2(gas_map.get(p, 0.0))
        serie_6m.append({
            "periodo": p,
            "ingresos_cobrado": ing,
            "gastos": gas,
            "flujo_neto": r2(ing - gas),
        })

    # Pedidos programados pendientes (sin restricción de mes para no perder fin de mes -> mes siguiente)
    wh_prog = ["COALESCE(anulada, 0)=0", "COALESCE(estado_entrega, 'ENTREGADO')='PROGRAMADO'"]
    pr_prog: List[Any] = []
    if fase_norm in ("PREOPERATIVO", "OPERATIVO"):
        wh_prog.append("COALESCE(periodo_contable,'PREOPERATIVO')=?")
        pr_prog.append(fase_norm)
    pedidos_programados = rows(conn.execute(
        "SELECT * FROM hielo_ventas WHERE " + " AND ".join(wh_prog)
        + " ORDER BY COALESCE(NULLIF(fecha_entrega_programada,''), fecha) ASC, hora_entrega_programada ASC, id ASC",
        pr_prog,
    ))
    prog_hoy = prog_atr = prog_prox = 0
    prog_b15 = prog_b30 = 0
    prog_adelantos = prog_por_cobrar = 0.0
    for p in pedidos_programados:
        f_eff = (p.get("fecha_entrega_programada") or p.get("fecha") or "")[:10]
        p["fecha_ent_eff"] = f_eff
        p["saldo"] = r2(max(0.0, float(p.get("total") or 0.0) - float(p.get("pagado") or 0.0)))
        p["maps_link"] = build_google_maps_link(
            p.get("ubicacion_maps", ""), "", p.get("distrito", ""),
            p.get("cliente_nombre", ""), p.get("sede_nombre", ""),
        )
        if f_eff and f_eff < hoy_iso:
            p["urgencia"] = "ATRASADO"
            prog_atr += 1
        elif f_eff == hoy_iso:
            p["urgencia"] = "HOY"
            prog_hoy += 1
        else:
            p["urgencia"] = "PROXIMO"
            prog_prox += 1
        if p.get("producto") == "ICE15KG":
            prog_b15 += int(p.get("cantidad") or 0) + int(p.get("bonificacion") or 0)
        elif p.get("producto") == "ICE3KG":
            prog_b30 += int(p.get("cantidad") or 0) + int(p.get("bonificacion") or 0)
        prog_adelantos += float(p.get("pagado") or 0.0)
        prog_por_cobrar += p["saldo"]
    programados_resumen = {
        "total": len(pedidos_programados),
        "hoy": prog_hoy,
        "atrasados": prog_atr,
        "proximos": prog_prox,
        "bolsas_15": prog_b15,
        "bolsas_30": prog_b30,
        "adelantos_cobrados": r2(prog_adelantos),
        "por_cobrar": r2(prog_por_cobrar),
    }

    # Alerta inteligente Stock en Cámara vs Pedidos Programados + Horas estimadas de máquina
    try:
        cap_real_dia = float(conn.execute(
            "SELECT COALESCE(SUM(capacidad_real_kg), 0) FROM hielo_maquinas "
            "WHERE estado='OPERATIVA' AND tipo='MAQUINA_HIELO'"
        ).fetchone()[0] or 0.0)
    except sqlite3.OperationalError:
        cap_real_dia = 0.0
    if cap_real_dia <= 0:
        cap_real_dia = 89.0
    kg_hora = cap_real_dia / 24.0
    alertas_stock_programado: List[Dict[str, Any]] = []
    tiene_deficit_stock = False
    for cod_h, lbl_h, peso_kg in (("ICE15KG", "1.5 kg", 1.5), ("ICE3KG", "3 kg", 3.0)):
        st_h = stock_actual.get(cod_h, {})
        phys = int(st_h.get("stock_actual") or 0)
        resv = int(st_h.get("stock_reservado") or 0)
        disp = int(st_h.get("stock_disponible") or (phys - resv))
        if resv <= 0:
            continue
        if disp < 0:
            deficit = abs(disp)
            horas_prod = round((deficit * peso_kg) / kg_hora, 1)
            tiene_deficit_stock = True
            alertas_stock_programado.append({
                "producto": cod_h,
                "label": lbl_h,
                "nivel": "rojo",
                "stock_actual": phys,
                "stock_reservado": resv,
                "stock_disponible": disp,
                "deficit": deficit,
                "horas_prod": horas_prod,
                "mensaje": f"Faltan {deficit} bol. de hielo {lbl_h} para cubrir pedidos programados (~{horas_prod} h de máquina).",
            })
        elif disp < 10:
            alertas_stock_programado.append({
                "producto": cod_h,
                "label": lbl_h,
                "nivel": "ambar",
                "stock_actual": phys,
                "stock_reservado": resv,
                "stock_disponible": disp,
                "deficit": 0,
                "horas_prod": 0.0,
                "mensaje": f"Stock ajustado en hielo {lbl_h}: {phys} en congeladora − {resv} reserv. = {disp} bol. libres.",
            })

    # Serie de tendencia diaria (últimos 30 días): entregadas vs producidas y caja diaria
    d_ini = hoy - timedelta(days=29)
    d_ini_iso = d_ini.isoformat()
    ent_dia_map: Dict[str, Dict[str, int]] = defaultdict(lambda: {"ICE15KG": 0, "ICE3KG": 0})
    for r in conn.execute(
        "SELECT COALESCE(NULLIF(fecha_entrega_real,''), fecha) AS fd, producto, SUM(cantidad) AS s "
        "FROM hielo_ventas WHERE COALESCE(anulada,0)=0 AND COALESCE(estado_entrega,'ENTREGADO')='ENTREGADO' "
        "AND COALESCE(NULLIF(fecha_entrega_real,''), fecha) >= ? "
        "GROUP BY fd, producto",
        (d_ini_iso,),
    ):
        ent_dia_map[str(r["fd"])[:10]][str(r["producto"])] = int(r["s"] or 0)

    prod_dia_map: Dict[str, int] = defaultdict(int)
    for r in conn.execute(
        "SELECT fecha, producto, SUM(cantidad) AS s FROM hielo_stock_mov "
        "WHERE tipo='PRODUCCION' AND fecha >= ? GROUP BY fecha, producto",
        (d_ini_iso,),
    ):
        fd = str(r["fecha"])[:10]
        cant_r = int(r["s"] or 0)
        if r["producto"] == "ICE15KG":
            prod_dia_map[fd] += cant_r
        elif r["producto"] == "ICE3KG":
            prod_dia_map[fd] += cant_r * 2

    cob_dia_map: Dict[str, float] = defaultdict(float)
    try:
        for r in conn.execute(
            "SELECT hc.fecha, SUM(hc.monto) AS s FROM hielo_cobros hc "
            "JOIN hielo_ventas hv ON hv.id = hc.venta_id "
            "WHERE COALESCE(hv.anulada,0)=0 AND hc.fecha >= ? GROUP BY hc.fecha",
            (d_ini_iso,),
        ):
            cob_dia_map[str(r["fecha"])[:10]] += float(r["s"] or 0.0)
        for r in conn.execute(
            "SELECT hv.fecha, SUM(hv.pagado) AS s FROM hielo_ventas hv "
            "WHERE COALESCE(hv.anulada,0)=0 AND hv.fecha >= ? "
            "AND NOT EXISTS (SELECT 1 FROM hielo_cobros hc WHERE hc.venta_id = hv.id) "
            "GROUP BY hv.fecha",
            (d_ini_iso,),
        ):
            cob_dia_map[str(r["fecha"])[:10]] += float(r["s"] or 0.0)
    except sqlite3.OperationalError:
        pass

    gas_dia_map: Dict[str, float] = {
        str(r["fecha"])[:10]: float(r["s"] or 0.0)
        for r in conn.execute(
            "SELECT fecha, SUM(monto) AS s FROM hielo_gastos WHERE fecha >= ? GROUP BY fecha",
            (d_ini_iso,),
        )
    }

    serie_diaria_30d: List[Dict[str, Any]] = []
    for off in range(30):
        fd_dt = d_ini + timedelta(days=off)
        fd = fd_dt.isoformat()
        b15 = ent_dia_map[fd].get("ICE15KG", 0)
        b30 = ent_dia_map[fd].get("ICE3KG", 0)
        cob_d = r2(cob_dia_map.get(fd, 0.0))
        gas_d = r2(gas_dia_map.get(fd, 0.0))
        serie_diaria_30d.append({
            "fecha": fd,
            "etiqueta": fd_dt.strftime("%d/%m"),
            "bolsas_15": b15,
            "bolsas_30": b30,
            "eq_15_entregadas": b15 + (b30 * 2),
            "eq_15_producidas": prod_dia_map.get(fd, 0),
            "cobrado": cob_d,
            "gastos": gas_d,
            "flujo": r2(cob_d - gas_d),
        })

    return {
        "periodo": periodo,
        "fase": fase_norm,
        "resumen_fases": resumen_fases,
        "ventas_total": ventas_total,
        "cobrado_total": cobrado_total,
        "cobrado_entregadas": cobrado_entregadas,
        "adelantos_programados_periodo": adelantos_programados_periodo,
        "delivery_total": delivery_total,
        "por_cobrar": por_cobrar,
        "gastos_total": gastos_total,
        "flujo_neto": flujo_neto,
        "utilidad_devengada": utilidad_devengada,
        "margen_caja_pct": margen_caja_pct,
        "anio_ref": anio_ref,
        "flujo_neto_anual": flujo_neto_anual,
        "saldo_acumulado_caja": saldo_acumulado_caja,
        "hoy_kpi": hoy_kpi,
        "por_producto": por_producto,
        "productos_paralelos": list(prods_par.values()),
        "productos_habilitables": prods_habilitables,
        "stock": stock_actual,
        "insumos": listar_insumos_hielo(conn),
        "alertas_stock_programado": alertas_stock_programado,
        "tiene_deficit_stock": tiene_deficit_stock,
        "kardex": kardex_desc,
        "gastos_por_categoria": gastos_cat,
        "serie_6m": serie_6m,
        "serie_diaria_30d": serie_diaria_30d,
        "ventas": ventas,
        "ventas_activas_count": len(ventas_activas),
        "ventas_entregadas_count": len(ventas_entregadas),
        "ventas_programadas_count": len(ventas_programadas_periodo),
        "ventas_anuladas_count": ventas_anuladas_count,
        "pedidos_programados": pedidos_programados,
        "programados_resumen": programados_resumen,
        "gastos": gastos,
    }


def resumen_consolidado_negocio(
    conn, anio: int, mes: Optional[str] = None, fase: str = "TODOS"
) -> Dict[str, Any]:
    """Consolidado unificado de TODO el negocio (Hielo/Pedidos + Oficial RUC) sin doble conteo.

    * Excluye `hielo_ventas` con `venta_oficial_id IS NOT NULL` (evita duplicar con `ventas`).
    * Excluye `hielo_gastos` con `compra_oficial_id IS NOT NULL` (evita duplicar con `compras`).
    * Separa estrictamente `PREOPERATIVO` (antes de RUC) vs `OPERATIVO` (con RUC / SUNAT).
    """
    fase_norm = (fase or "TODOS").strip().upper()
    if fase_norm not in ("TODOS", "PREOPERATIVO", "OPERATIVO"):
        fase_norm = "TODOS"

    anio_i = int(anio)
    mes_norm = (mes or "").strip()[:7] if mes else ""
    es_mes = len(mes_norm) == 7 and mes_norm[4] == "-"

    def _in_period(fecha_str: str) -> bool:
        f = str(fecha_str or "")[:10]
        if es_mes:
            return f[:7] == mes_norm
        return f[:4] == f"{anio_i:04d}"

    def _blank_bucket() -> Dict[str, Any]:
        return {"ventas": 0.0, "cobrado": 0.0, "por_cobrar": 0.0, "gastos": 0.0, "flujo_neto": 0.0, "pedidos": 0}

    por_fase: Dict[str, Dict[str, Any]] = {
        "PREOPERATIVO": _blank_bucket(),
        "OPERATIVO": _blank_bucket(),
    }
    serie_map: Dict[str, Dict[str, Any]] = {
        f"{anio_i:04d}-{m:02d}": {
            "periodo": f"{anio_i:04d}-{m:02d}",
            "preop_ingresos": 0.0,
            "preop_gastos": 0.0,
            "oper_ingresos": 0.0,
            "oper_gastos": 0.0,
            "ingresos_total": 0.0,
            "gastos_total": 0.0,
            "flujo_neto": 0.0,
            "saldo_acumulado": 0.0,
        }
        for m in range(1, 13)
    }

    # 1. Ventas de pedidos / hielo NO convertidas a comprobante oficial
    hv_rows = rows(conn.execute(
        "SELECT id, fecha, total, pagado, COALESCE(periodo_contable,'PREOPERATIVO') AS fase, "
        "COALESCE(estado_entrega,'ENTREGADO') AS estado_entrega "
        "FROM hielo_ventas WHERE COALESCE(anulada,0)=0 AND venta_oficial_id IS NULL"
    ))
    for hv in hv_rows:
        f_nom = "OPERATIVO" if (hv["fase"] or "").upper() == "OPERATIVO" else "PREOPERATIVO"
        tot = float(hv["total"] or 0.0)
        pag = float(hv["pagado"] or 0.0)
        ent = (hv["estado_entrega"] or "ENTREGADO").upper() == "ENTREGADO"
        if _in_period(hv["fecha"]):
            if ent:
                por_fase[f_nom]["ventas"] += tot
                por_fase[f_nom]["pedidos"] += 1
            por_fase[f_nom]["cobrado"] += pag
            por_fase[f_nom]["por_cobrar"] += max(0.0, tot - pag)
        p_key = str(hv["fecha"] or "")[:7]
        if p_key in serie_map:
            if f_nom == "PREOPERATIVO":
                serie_map[p_key]["preop_ingresos"] += pag
            else:
                serie_map[p_key]["oper_ingresos"] += pag

    # 2. Ventas oficiales (Boletas / Facturas en tabla `ventas`)
    v_rows = rows(conn.execute(
        "SELECT id, fecha, total, pagado, COALESCE(periodo_contable,'OPERATIVO') AS fase FROM ventas"
    ))
    for v in v_rows:
        f_nom = "PREOPERATIVO" if (v["fase"] or "").upper() == "PREOPERATIVO" else "OPERATIVO"
        tot = float(v["total"] or 0.0)
        pag = float(v["pagado"] or 0.0)
        if _in_period(v["fecha"]):
            por_fase[f_nom]["ventas"] += tot
            por_fase[f_nom]["pedidos"] += 1
            por_fase[f_nom]["cobrado"] += pag
            por_fase[f_nom]["por_cobrar"] += max(0.0, tot - pag)
        p_key = str(v["fecha"] or "")[:7]
        if p_key in serie_map:
            if f_nom == "PREOPERATIVO":
                serie_map[p_key]["preop_ingresos"] += pag
            else:
                serie_map[p_key]["oper_ingresos"] += pag

    # 3. Gastos rápidos / operativos (hielo_gastos sin compra_oficial_id)
    hg_rows = rows(conn.execute(
        "SELECT *, COALESCE(periodo_contable,'PREOPERATIVO') AS fase "
        "FROM hielo_gastos WHERE compra_oficial_id IS NULL ORDER BY fecha DESC, id DESC"
    ))
    gastos_operativos: List[Dict[str, Any]] = []
    for hg in hg_rows:
        f_nom = "OPERATIVO" if (hg["fase"] or "").upper() == "OPERATIVO" else "PREOPERATIVO"
        mto = float(hg["monto"] or 0.0)
        if _in_period(hg["fecha"]):
            por_fase[f_nom]["gastos"] += mto
            if fase_norm == "TODOS" or fase_norm == f_nom:
                gastos_operativos.append(hg)
        p_key = str(hg["fecha"] or "")[:7]
        if p_key in serie_map:
            if f_nom == "PREOPERATIVO":
                serie_map[p_key]["preop_gastos"] += mto
            else:
                serie_map[p_key]["oper_gastos"] += mto

    # 4. Compras formales (tabla `compras`)
    c_rows = rows(conn.execute(
        "SELECT id, fecha, total, COALESCE(periodo_contable,'OPERATIVO') AS fase FROM compras"
    ))
    for c in c_rows:
        f_nom = "PREOPERATIVO" if (c["fase"] or "").upper() == "PREOPERATIVO" else "OPERATIVO"
        mto = float(c["total"] or 0.0)
        if _in_period(c["fecha"]):
            por_fase[f_nom]["gastos"] += mto
        p_key = str(c["fecha"] or "")[:7]
        if p_key in serie_map:
            if f_nom == "PREOPERATIVO":
                serie_map[p_key]["preop_gastos"] += mto
            else:
                serie_map[p_key]["oper_gastos"] += mto

    for f_nom in ("PREOPERATIVO", "OPERATIVO"):
        b = por_fase[f_nom]
        b["ventas"] = r2(b["ventas"])
        b["cobrado"] = r2(b["cobrado"])
        b["por_cobrar"] = r2(b["por_cobrar"])
        b["gastos"] = r2(b["gastos"])
        b["flujo_neto"] = r2(b["cobrado"] - b["gastos"])
        b["margen_pct"] = r2((b["flujo_neto"] / b["cobrado"] * 100.0)) if b["cobrado"] > 0 else 0.0

    if fase_norm == "TODOS":
        tp = {
            "ventas": r2(por_fase["PREOPERATIVO"]["ventas"] + por_fase["OPERATIVO"]["ventas"]),
            "cobrado": r2(por_fase["PREOPERATIVO"]["cobrado"] + por_fase["OPERATIVO"]["cobrado"]),
            "por_cobrar": r2(por_fase["PREOPERATIVO"]["por_cobrar"] + por_fase["OPERATIVO"]["por_cobrar"]),
            "gastos": r2(por_fase["PREOPERATIVO"]["gastos"] + por_fase["OPERATIVO"]["gastos"]),
            "pedidos": int(por_fase["PREOPERATIVO"]["pedidos"] + por_fase["OPERATIVO"]["pedidos"]),
        }
        tp["flujo_neto"] = r2(tp["cobrado"] - tp["gastos"])
        tp["margen_pct"] = r2((tp["flujo_neto"] / tp["cobrado"] * 100.0)) if tp["cobrado"] > 0 else 0.0
    else:
        tp = dict(por_fase[fase_norm])

    saldo_acum = 0.0
    serie_anual_12m: List[Dict[str, Any]] = []
    for k in sorted(serie_map.keys()):
        s = serie_map[k]
        s["preop_ingresos"] = r2(s["preop_ingresos"])
        s["preop_gastos"] = r2(s["preop_gastos"])
        s["oper_ingresos"] = r2(s["oper_ingresos"])
        s["oper_gastos"] = r2(s["oper_gastos"])
        if fase_norm == "PREOPERATIVO":
            ing_f, gas_f = s["preop_ingresos"], s["preop_gastos"]
        elif fase_norm == "OPERATIVO":
            ing_f, gas_f = s["oper_ingresos"], s["oper_gastos"]
        else:
            ing_f = r2(s["preop_ingresos"] + s["oper_ingresos"])
            gas_f = r2(s["preop_gastos"] + s["oper_gastos"])
        s["ingresos_total"] = ing_f
        s["gastos_total"] = gas_f
        s["flujo_neto"] = r2(ing_f - gas_f)
        saldo_acum = r2(saldo_acum + s["flujo_neto"])
        s["saldo_acumulado"] = saldo_acum
        serie_anual_12m.append(s)

    return {
        "fase": fase_norm,
        "anio": anio_i,
        "mes": mes_norm,
        "por_fase": por_fase,
        "totales_periodo": tp,
        "serie_anual_12m": serie_anual_12m,
        "gastos_operativos": gastos_operativos,
    }


def datos_resumen_mensual(conn: sqlite3.Connection, periodo: str = "", fase: str = "TODOS") -> Dict[str, Any]:
    """Consolida KPIs, ventas, producciones, gastos, stock y CxC de un mes para PDF y Excel."""
    from hielo_ops import calcular_costo_real_bolsa

    raw_per = (periodo or "").strip()
    if len(raw_per) == 7 and raw_per[4] == "-" and raw_per[:4].isdigit() and raw_per[5:7].isdigit():
        per = raw_per
    elif len(raw_per) == 6 and raw_per.isdigit():
        per = f"{raw_per[:4]}-{raw_per[4:6]}"
    else:
        per = date.today().strftime("%Y-%m")
    anio_i = int(per[:4])
    fase_norm = (fase or "TODOS").strip().upper()
    if fase_norm not in ("TODOS", "PREOPERATIVO", "OPERATIVO"):
        fase_norm = "TODOS"

    cfg = get_config(conn)
    res_h = resumen_hielo(conn, periodo=per, fase=fase_norm)
    costo_h = calcular_costo_real_bolsa(conn, periodo=per, fase=fase_norm)
    flujo_anual = estado_resultados_y_flujo(conn, anio_i)

    # Cobros del mes desglosados por medio de pago (YAPE, PLIN, EFECTIVO, TRANSFERENCIA, legacy YAPE_PLIN)
    cobros_medio: Dict[str, float] = {
        "EFECTIVO": 0.0, "YAPE": 0.0, "PLIN": 0.0, "YAPE_PLIN": 0.0, "TRANSFERENCIA": 0.0, "CREDITO": 0.0,
    }
    wh_v_fase = ""
    pr_fase: List[Any] = []
    if fase_norm in ("PREOPERATIVO", "OPERATIVO"):
        wh_v_fase = " AND COALESCE(hv.periodo_contable, 'PREOPERATIVO')=?"
        pr_fase.append(fase_norm)

    ids_con_cobro: set[int] = set()
    try:
        for rc in conn.execute(
            "SELECT hc.venta_id, hc.medio_pago, hc.monto FROM hielo_cobros hc "
            "JOIN hielo_ventas hv ON hv.id = hc.venta_id "
            f"WHERE substr(hc.fecha,1,7)=? AND COALESCE(hv.anulada,0)=0{wh_v_fase}",
            [per, *pr_fase],
        ):
            ids_con_cobro.add(int(rc["venta_id"]))
            mp = (rc["medio_pago"] or "EFECTIVO").strip().upper()
            cobros_medio[mp] = r2(cobros_medio.get(mp, 0.0) + float(rc["monto"] or 0.0))
    except sqlite3.OperationalError:
        pass

    ventas_mes = [v for v in res_h.get("ventas", [])]
    for v in ventas_mes:
        if int(v.get("anulada") or 0):
            continue
        vid = int(v["id"])
        if vid not in ids_con_cobro:
            pag = float(v.get("pagado") or 0.0)
            if pag > 0:
                mp = (v.get("medio_pago") or "EFECTIVO").strip().upper()
                cobros_medio[mp] = r2(cobros_medio.get(mp, 0.0) + pag)

    # Gastos del mes: hielo_gastos + compras oficiales SUNAT
    gastos_h = list(res_h.get("gastos", []))
    wh_c = ["substr(fecha,1,7)=?"]
    pr_c: List[Any] = [per]
    if fase_norm in ("PREOPERATIVO", "OPERATIVO"):
        wh_c.append("COALESCE(periodo_contable,'OPERATIVO')=?")
        pr_c.append(fase_norm)
    compras_mes = rows(conn.execute(
        "SELECT id, fecha, tipo_doc, serie, numero, prov_nombre AS proveedor, prov_doc_num AS ruc_proveedor, categoria, "
        "grupo, total, medio_pago, COALESCE(periodo_contable,'OPERATIVO') AS periodo_contable, descripcion AS observaciones "
        f"FROM compras WHERE {' AND '.join(wh_c)} ORDER BY fecha DESC, id DESC",
        pr_c,
    ))
    gastos_por_categoria: Dict[str, float] = defaultdict(float)
    egresos_detalle: List[Dict[str, Any]] = []
    for g in gastos_h:
        cat = str(g.get("categoria") or "Otros")
        monto = float(g.get("monto") or 0.0)
        gastos_por_categoria[cat] = r2(gastos_por_categoria[cat] + monto)
        egresos_detalle.append({
            "fecha": str(g.get("fecha") or ""),
            "origen": "GASTO_DIRECTO",
            "documento": (
                f"{g.get('tipo_comprobante') or 'COMP'} {g.get('serie_comprobante') or ''}-{g.get('numero_comprobante') or ''}".strip(" -")
                if int(g.get("tiene_comprobante") or 0) else "Sin comprobante"
            ),
            "categoria": cat,
            "descripcion": str(g.get("descripcion") or ""),
            "proveedor": str(g.get("proveedor") or ""),
            "medio_pago": str(g.get("medio_pago") or ""),
            "fase": str(g.get("periodo_contable") or "PREOPERATIVO"),
            "monto": r2(monto),
        })
    for c in compras_mes:
        cat = str(c.get("categoria") or c.get("grupo") or "Compra Oficial")
        monto = float(c.get("total") or 0.0)
        gastos_por_categoria[cat] = r2(gastos_por_categoria[cat] + monto)
        doc_lbl = f"{c.get('tipo_doc') or ''} {c.get('serie') or ''}-{c.get('numero') or ''}".strip(" -")
        egresos_detalle.append({
            "fecha": str(c.get("fecha") or ""),
            "origen": "COMPRA_SUNAT",
            "documento": doc_lbl or "Doc. SUNAT",
            "categoria": cat,
            "descripcion": str(c.get("observaciones") or cat),
            "proveedor": str(c.get("proveedor") or ""),
            "medio_pago": str(c.get("medio_pago") or ""),
            "fase": str(c.get("periodo_contable") or "OPERATIVO"),
            "monto": r2(monto),
        })
    egresos_detalle.sort(key=lambda x: x["fecha"], reverse=True)
    top_categorias_gasto = sorted(
        [{"categoria": k, "monto": r2(v)} for k, v in gastos_por_categoria.items()],
        key=lambda x: x["monto"],
        reverse=True,
    )

    # Producciones del mes con horario
    producciones_mes = [
        m for m in res_h.get("kardex", [])
        if m.get("tipo") == "PRODUCCION" and not m.get("venta_id") and str(m.get("fecha") or "").startswith(per)
    ]

    # Ventas oficiales (agua/facturación SUNAT) del mes si aplica
    ventas_oficiales_mes = rows(conn.execute(
        "SELECT v.id, v.fecha, v.tipo_doc, v.serie, v.numero, COALESCE(c.nombre, 'Clientes varios') AS cliente_nombre, "
        "v.total, v.pagado, v.medio_pago, v.estado_pago "
        "FROM ventas v LEFT JOIN clientes c ON c.id = v.cliente_id "
        "WHERE substr(v.fecha,1,7)=? ORDER BY v.fecha DESC, v.id DESC",
        (per,),
    ))
    total_ventas_of = r2(sum(float(x.get("total") or 0.0) for x in ventas_oficiales_mes))
    total_cobrado_of = r2(sum(float(x.get("pagado") or 0.0) for x in ventas_oficiales_mes))
    total_compras_of = r2(sum(float(x.get("total") or 0.0) for x in compras_mes))

    # Cartera por cobrar y resumen de clientes del mes
    por_cobrar_lista: List[Dict[str, Any]] = []
    clientes_agg: Dict[str, Dict[str, Any]] = {}
    for v in ventas_mes:
        if int(v.get("anulada") or 0):
            continue
        cli_nom = str(v.get("cliente_nombre") or "Clientes varios")
        tot = float(v.get("total") or 0.0)
        pag = float(v.get("pagado") or 0.0)
        saldo = r2(max(0.0, tot - pag))
        ent = clientes_agg.setdefault(cli_nom, {
            "cliente": cli_nom,
            "distrito": str(v.get("distrito") or ""),
            "telefono": str(v.get("telefono") or ""),
            "pedidos": 0,
            "bolsas": 0,
            "total": 0.0,
            "pagado": 0.0,
            "saldo": 0.0,
        })
        ent["pedidos"] += 1
        ent["bolsas"] += int(v.get("cantidad") or 0)
        ent["total"] = r2(ent["total"] + tot)
        ent["pagado"] = r2(ent["pagado"] + pag)
        ent["saldo"] = r2(ent["saldo"] + saldo)
        if saldo > 0.01:
            por_cobrar_lista.append({
                "id": int(v["id"]),
                "fecha": str(v.get("fecha") or ""),
                "cliente": cli_nom,
                "producto": str(v.get("producto") or ""),
                "cantidad": int(v.get("cantidad") or 0),
                "estado_entrega": str(v.get("estado_entrega") or "ENTREGADO"),
                "total": r2(tot),
                "pagado": r2(pag),
                "saldo": saldo,
                "telefono": str(v.get("telefono") or ""),
            })
    top_clientes = sorted(clientes_agg.values(), key=lambda x: x["total"], reverse=True)
    por_cobrar_lista.sort(key=lambda x: x["saldo"], reverse=True)

    # Stock consolidado de hielo e insumos
    stock_hielo = res_h.get("stock", {})
    insumos_data = res_h.get("insumos", {})
    insumos_items = insumos_data.get("items", []) if isinstance(insumos_data, dict) else []

    por_prod = res_h.get("por_producto", {})
    ventas_h_total = r2(float(res_h.get("ventas_total") or 0.0))
    cobrado_h = r2(float(res_h.get("cobrado_total") or 0.0))
    gastos_h_tot = r2(float(res_h.get("gastos_total") or 0.0))
    flujo_h_neto = r2(float(res_h.get("flujo_neto") or 0.0))
    por_cobrar_h = r2(float(res_h.get("por_cobrar") or 0.0))
    total_ingresos_cobrado = r2(cobrado_h + (total_cobrado_of if fase_norm != "PREOPERATIVO" else 0.0))
    total_egresos = r2(gastos_h_tot + total_compras_of)
    flujo_neto_consolidado = r2(total_ingresos_cobrado - total_egresos)

    return {
        "periodo": per,
        "anio": anio_i,
        "fase": fase_norm,
        "generado_en": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "empresa": {
            "nombre_comercial": str(cfg.get("nombre_comercial") or "ACQUA Nova"),
            "razon_social": str(cfg.get("razon_social") or "C&P HIDROSERVICIOS S.A.C."),
            "ruc": str(cfg.get("ruc") or ""),
            "direccion": str(cfg.get("direccion") or ""),
            "modo_operacion": str(cfg.get("modo_operacion") or "PREOPERATIVO").upper(),
        },
        "kpis": {
            "ventas_hielo_total": ventas_h_total,
            "cobrado_hielo": cobrado_h,
            "gastos_hielo": gastos_h_tot,
            "flujo_neto_hielo": flujo_h_neto,
            "por_cobrar_hielo": por_cobrar_h,
            "ventas_oficiales_total": total_ventas_of,
            "cobrado_oficial": total_cobrado_of,
            "compras_oficiales": total_compras_of,
            "total_ingresos_consolidado": total_ingresos_cobrado,
            "total_egresos_consolidado": total_egresos,
            "flujo_neto_consolidado": flujo_neto_consolidado,
            "saldo_caja_anual": r2(float(flujo_anual.get("flujo_total", {}).get("saldo") or 0.0)),
            "bolsas_15kg_vend": int(por_prod.get("ICE15KG", {}).get("unidades") or 0),
            "bolsas_3kg_vend": int(por_prod.get("ICE3KG", {}).get("unidades") or 0),
            "bolsas_15kg_prod": int(sum(int(m.get("cantidad") or 0) for m in producciones_mes if m.get("producto") == "ICE15KG")),
            "bolsas_3kg_prod": int(sum(int(m.get("cantidad") or 0) for m in producciones_mes if m.get("producto") == "ICE3KG")),
            "pedidos_count": int(res_h.get("ventas_activas_count") or 0),
            "producciones_count": len(producciones_mes),
            "costo_tec_15": float(costo_h.get("bolsa_15kg", {}).get("costo_tecnico") or 0.0),
            "costo_tec_30": float(costo_h.get("bolsa_3kg", {}).get("costo_tecnico") or 0.0),
            "uso_capacidad_pct": float(costo_h.get("capacidad", {}).get("uso_capacidad_pct") or 0.0),
            "cap_real_kg_dia": float(costo_h.get("capacidad", {}).get("real_kg_dia") or 89.0),
        },
        "cobros_por_medio": cobros_medio,
        "top_categorias_gasto": top_categorias_gasto,
        "ventas": ventas_mes,
        "ventas_oficiales": ventas_oficiales_mes,
        "producciones": producciones_mes,
        "egresos": egresos_detalle,
        "stock_hielo": stock_hielo,
        "insumos": insumos_items,
        "por_cobrar": por_cobrar_lista,
        "top_clientes": top_clientes,
        "alertas_stock": res_h.get("alertas_stock_programado", []),
        "programados_resumen": res_h.get("programados_resumen", {}),
    }

