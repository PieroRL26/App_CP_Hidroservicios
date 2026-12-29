"""
prediction_engine.py - Motor de Predicción Multi-Producto (Agua, Hielo y Otros), Rutas y Fidelización.

Anticipa el agotamiento de agua (bidones 20L / botellas 10L), hielo (bolsas 1.5 kg / 3 kg)
y otros productos recurrentes por cliente, agrupa los repartos por zona geográfica,
calcula el semáforo de urgencia (Rojo/Ámbar/Verde), evalúa el beneficio mensual
"último bidón con descuento" y genera enlaces WhatsApp con plantillas editables.
"""
from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

from database import cfg_float, get_config, rows
from models import PRODUCTOS, ZONAS

DEFAULT_DAYS_PER_BIDON = 7.0
DEFAULT_DAYS_ICE_REORDER = 5.0
DEFAULT_DAYS_OTHER_REORDER = 15.0
DEFAULT_META_MENSUAL = 4
_CLIENTES_GENERICOS = {
    "", "cliente varios", "clientes varios", "varios",
    "publico general", "público general", "sin nombre",
}


def _parse_date(raw: Optional[str]) -> date:
    if not raw:
        return date.today()
    return datetime.strptime(str(raw).strip()[:10], "%Y-%m-%d").date()


def normalize_phone_pe(raw_phone: Optional[str]) -> str:
    """Extrae dígitos válidos de teléfono peruano para construir https://wa.me/51{telefono}."""
    digits = re.sub(r"\D", "", raw_phone or "")
    if not digits:
        return ""
    if len(digits) == 11 and digits.startswith("51"):
        digits = digits[2:]
    elif len(digits) > 11 and digits.startswith("0051"):
        digits = digits[4:]
    return digits


def build_whatsapp_url(
    nombre: str,
    telefono: Optional[str],
    zona: str,
    cantidad: int,
    aplica_descuento: bool,
    marca: str = "ACQUA Nova",
) -> str:
    """Construye enlace wa.me/51{telefono} con mensaje estándar o promocional de fidelización."""
    phone = normalize_phone_pe(telefono)
    if not phone:
        return ""
    nombre_limpio = (nombre or "cliente").strip()
    zona_limpia = (zona or "General").strip()
    marca_limpia = (marca or "ACQUA Nova").strip()
    cant = max(1, int(cantidad or 1))
    if aplica_descuento:
        msg = (
            f"Hola {nombre_limpio}, soy de {marca_limpia} 💧. Tu agua está por terminarse y por ser "
            f"cliente frecuente este mes, ¡tu siguiente bidón va con precio especial de descuento! 🎉 "
            f"Estaremos por {zona_limpia}, ¿te lo separamos hoy?"
        )
    else:
        msg = (
            f"Hola {nombre_limpio}, soy de {marca_limpia} 💧. Calculamos que tu agua está por terminarse "
            f"pronto. Estaremos pasando por {zona_limpia}, ¿te separamos tus {cant} bidones para "
            f"llevártelos hoy sin costo de envío?"
        )
    return f"https://wa.me/51{phone}?text={quote(msg, safe='')}"


def build_whatsapp_url_for_item(
    nombre: str,
    telefono: Optional[str],
    zona: str,
    cantidad: int,
    aplica_descuento: bool,
    marca: str = "ACQUA Nova",
    linea: str = "AGUA",
    producto_nombre: str = "Agua Purificada (Bidones)",
    unidad: str = "bidón(es)",
    dias_restantes: int = 0,
    template_cuerpo: Optional[str] = None,
) -> str:
    """Construye enlace wa.me/51{tel} usando plantilla editable o mensaje inteligente por línea."""
    phone = normalize_phone_pe(telefono)
    if not phone:
        return ""
    nombre_limpio = (nombre or "cliente").strip()
    zona_limpia = (zona or "General").strip()
    marca_limpia = (marca or "ACQUA Nova").strip()
    prod_limpio = (producto_nombre or "tu producto").strip()
    uni_limpia = (unidad or "und").strip()
    cant = max(1, int(cantidad or 1))

    if template_cuerpo and template_cuerpo.strip():
        desc_txt = "con precio especial de descuento" if aplica_descuento else ""
        msg = template_cuerpo.strip()
        replacements = {
            "{cliente}": nombre_limpio,
            "{nombre}": nombre_limpio,
            "{marca}": marca_limpia,
            "{producto}": prod_limpio,
            "{cantidad}": str(cant),
            "{unidad}": uni_limpia,
            "{zona}": zona_limpia,
            "{dias}": str(dias_restantes),
            "{descuento}": desc_txt,
        }
        for token, val in replacements.items():
            msg = msg.replace(token, val)
        return f"https://wa.me/51{phone}?text={quote(msg, safe='')}"

    if linea == "AGUA":
        return build_whatsapp_url(
            nombre=nombre_limpio,
            telefono=phone,
            zona=zona_limpia,
            cantidad=cant,
            aplica_descuento=aplica_descuento,
            marca=marca_limpia,
        )
    if linea == "HIELO":
        msg = (
            f"Hola {nombre_limpio}, soy de {marca_limpia} 🧊. Calculamos que pronto necesitarás "
            f"reposición de {prod_limpio} (último pedido: {cant} {uni_limpia}). Estaremos "
            f"repartiendo por {zona_limpia}, ¿te separamos tu pedido hoy?"
        )
        return f"https://wa.me/51{phone}?text={quote(msg, safe='')}"
    msg = (
        f"Hola {nombre_limpio}, soy de {marca_limpia}. Te escribimos para coordinar la "
        f"reposición de {prod_limpio} (último pedido: {cant} {uni_limpia}) en {zona_limpia}. "
        f"¿Deseas que te lo separemos?"
    )
    return f"https://wa.me/51{phone}?text={quote(msg, safe='')}"


def _norm_nombre(raw: Optional[str]) -> str:
    return re.sub(r"\s+", " ", (raw or "").strip().lower())


def _productos_meta_map(conn: sqlite3.Connection) -> Dict[str, Dict[str, Any]]:
    meta: Dict[str, Dict[str, Any]] = {}
    for cod, pr in PRODUCTOS.items():
        meta[cod] = {
            "codigo": cod,
            "nombre": pr.get("nombre") or cod,
            "categoria": (pr.get("categoria") or "AGUA").upper(),
            "unidad": pr.get("unidad") or "und",
        }
    try:
        for r in conn.execute("SELECT codigo, nombre, categoria, unidad FROM productos"):
            meta[r["codigo"]] = {
                "codigo": r["codigo"],
                "nombre": r["nombre"] or r["codigo"],
                "categoria": (r["categoria"] or "AGUA").upper(),
                "unidad": r["unidad"] or "und",
            }
    except sqlite3.OperationalError:
        pass
    return meta


def _pedidos_hielo_por_cliente_producto(
    conn: sqlite3.Connection,
    clientes_by_id: Dict[int, Dict[str, Any]],
    clientes_by_name: Dict[str, Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Agrupa ventas activas de hielo (no anuladas, no genéricas) por cliente y producto."""
    try:
        cur = conn.execute(
            "SELECT id, fecha, cliente_id, cliente_nombre, telefono, distrito, producto, cantidad "
            "FROM hielo_ventas "
            "WHERE COALESCE(anulada, 0) = 0 AND cantidad > 0 "
            "ORDER BY fecha ASC, id ASC"
        )
    except sqlite3.OperationalError:
        return []

    grupos: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for r in cur:
        nom_raw = (r["cliente_nombre"] or "").strip()
        nom_key = _norm_nombre(nom_raw)
        cid = r["cliente_id"]
        cli_row = clientes_by_id.get(cid) if cid else clientes_by_name.get(nom_key)
        if cli_row:
            nom_display = (cli_row.get("nombre") or nom_raw).strip()
            if _norm_nombre(nom_display) in _CLIENTES_GENERICOS:
                continue
            key_cli = f"cid:{cli_row['id']}"
            resolved_cid: Optional[int] = cli_row["id"]
        else:
            if nom_key in _CLIENTES_GENERICOS:
                continue
            key_cli = f"nom:{nom_key}"
            resolved_cid = None
            nom_display = nom_raw

        prod_cod = (r["producto"] or "ICE15KG").strip().upper()
        gk = (key_cli, prod_cod)
        if gk not in grupos:
            grupos[gk] = {
                "cliente_id": resolved_cid,
                "nombre": nom_display,
                "telefono": (cli_row.get("telefono") if cli_row else "") or (r["telefono"] or ""),
                "direccion": (cli_row.get("direccion") if cli_row else "") or "",
                "zona": (cli_row.get("zona") if cli_row else "") or (r["distrito"] or "Ancón"),
                "frecuencia_estimada_dias": cli_row.get("frecuencia_estimada_dias") if cli_row else None,
                "producto_codigo": prod_cod,
                "por_fecha": defaultdict(int),
            }
        else:
            if not grupos[gk]["telefono"] and r["telefono"]:
                grupos[gk]["telefono"] = r["telefono"]
            if (not grupos[gk]["zona"] or grupos[gk]["zona"] == "General") and r["distrito"]:
                grupos[gk]["zona"] = r["distrito"]
        f_iso = _parse_date(r["fecha"]).isoformat()
        grupos[gk]["por_fecha"][f_iso] += int(r["cantidad"] or 0)

    out: List[Dict[str, Any]] = []
    for g in grupos.values():
        pedidos = [
            {"fecha": _parse_date(fk), "cantidad": int(q)}
            for fk, q in sorted(g["por_fecha"].items())
            if q > 0
        ]
        if pedidos:
            g["pedidos"] = pedidos
            out.append(g)
    return out


def _pedidos_otros_por_cliente_producto(
    conn: sqlite3.Connection,
    productos_bidon: Tuple[str, ...],
) -> List[Tuple[int, str, List[Dict[str, Any]]]]:
    """Agrupa ventas oficiales de productos que no son bidones/botellas de agua."""
    if productos_bidon:
        ph = ",".join("?" for _ in productos_bidon)
        where_extra = f"WHERE vi.producto NOT IN ({ph})"
        params: Tuple[Any, ...] = productos_bidon
    else:
        where_extra = ""
        params = ()
    cur = conn.execute(
        f"SELECT v.cliente_id, vi.producto, v.fecha, SUM(vi.cantidad) AS cantidad "
        f"FROM ventas v JOIN venta_items vi ON vi.venta_id = v.id "
        f"{where_extra} "
        f"GROUP BY v.cliente_id, vi.producto, v.fecha "
        f"ORDER BY v.cliente_id ASC, vi.producto ASC, v.fecha ASC",
        params,
    )
    grouped: Dict[Tuple[int, str], List[Dict[str, Any]]] = defaultdict(list)
    for r in cur:
        q = int(r["cantidad"] or 0)
        if q > 0:
            grouped[(int(r["cliente_id"]), str(r["producto"]))].append(
                {"fecha": _parse_date(r["fecha"]), "cantidad": q}
            )
    return [(cid, prod, peds) for (cid, prod), peds in grouped.items()]


def _productos_bidon_codigos(conn: sqlite3.Connection) -> tuple[str, ...]:
    cods = tuple(
        r[0] for r in conn.execute("SELECT codigo FROM productos WHERE cuenta_bidones = 1 AND activo = 1")
    )
    if cods:
        return cods
    return tuple(k for k, v in PRODUCTOS.items() if v.get("cuenta_bidones"))


def _bidones_por_mes_cliente(conn: sqlite3.Connection, cliente_id: int) -> Dict[str, int]:
    productos_bidon = _productos_bidon_codigos(conn)
    placeholders = ",".join("?" for _ in productos_bidon)
    res: Dict[str, int] = defaultdict(int)
    cur = conn.execute(
        f"SELECT substr(v.fecha, 1, 7) AS ym, COALESCE(SUM(vi.cantidad), 0) AS qty "
        f"FROM ventas v JOIN venta_items vi ON vi.venta_id = v.id "
        f"WHERE v.cliente_id = ? AND vi.producto IN ({placeholders}) "
        f"GROUP BY ym ORDER BY ym",
        (cliente_id, *productos_bidon),
    )
    for r in cur:
        res[r["ym"]] = int(r["qty"] or 0)
    return res


def estado_fidelizacion(
    conn: sqlite3.Connection,
    cliente_id: int,
    fecha_ref: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Evalúa el contador mensual del cliente y determina si califica al descuento de fin de mes.
    Activa `aplica_descuento_fin_mes = True` cuando acumula >= 3 bidones en el mes actual
    (o está a 1 bidón de su meta / promedio mensual) y aún no usó el descuento en ese mes.
    """
    cfg = get_config(conn)
    ref = _parse_date(fecha_ref)
    ym_actual = f"{ref.year:04d}-{ref.month:02d}"
    cli = conn.execute("SELECT id, nombre, meta_mensual FROM clientes WHERE id = ?", (cliente_id,)).fetchone()
    if not cli or (cli["nombre"] or "").strip().lower() in ("cliente varios", "clientes varios", "varios", "publico general", "público general"):
        return {
            "bidones_mes": 0,
            "meta_mensual": DEFAULT_META_MENSUAL,
            "promedio_mensual": 0.0,
            "ya_uso_descuento": False,
            "aplica_descuento_fin_mes": False,
            "descuento_monto": cfg_float(cfg, "descuento_fidelidad_monto"),
        }

    por_mes = _bidones_por_mes_cliente(conn, cliente_id)
    bidones_mes = por_mes.get(ym_actual, 0)
    meses_previos = [q for m, q in por_mes.items() if m < ym_actual and q > 0]
    promedio_hist = round(sum(meses_previos) / len(meses_previos), 2) if meses_previos else 0.0

    meta_config = int(cfg_float(cfg, "meta_mensual_bidones") or DEFAULT_META_MENSUAL)
    meta_cli = int(cli["meta_mensual"]) if cli["meta_mensual"] else 0
    if meta_cli > 0:
        meta_efectiva = meta_cli
    elif promedio_hist >= 3:
        meta_efectiva = max(DEFAULT_META_MENSUAL, int(round(promedio_hist)))
    else:
        meta_efectiva = meta_config

    ya_uso = (
        conn.execute(
            "SELECT COUNT(*) FROM ventas WHERE cliente_id = ? AND substr(fecha, 1, 7) = ? AND descuento_fidelidad = 1",
            (cliente_id, ym_actual),
        ).fetchone()[0]
        > 0
    )

    aplica = (
        (not ya_uso)
        and bidones_mes >= 1
        and (bidones_mes >= 3 or (meta_efectiva > 1 and bidones_mes >= meta_efectiva - 1))
    )

    return {
        "bidones_mes": bidones_mes,
        "meta_mensual": meta_efectiva,
        "promedio_mensual": promedio_hist,
        "ya_uso_descuento": ya_uso,
        "aplica_descuento_fin_mes": aplica,
        "descuento_monto": cfg_float(cfg, "descuento_fidelidad_monto"),
    }


def _pedidos_por_cliente(conn: sqlite3.Connection) -> Dict[int, List[Dict[str, Any]]]:
    """Agrupa ventas por cliente considerando únicamente productos de agua (bidones/botellas)."""
    productos_bidon = _productos_bidon_codigos(conn)
    placeholders = ",".join("?" for _ in productos_bidon)
    cur = conn.execute(
        f"SELECT v.cliente_id, v.id AS venta_id, v.fecha, SUM(vi.cantidad) AS cantidad "
        f"FROM ventas v JOIN venta_items vi ON vi.venta_id = v.id "
        f"WHERE vi.producto IN ({placeholders}) "
        f"GROUP BY v.cliente_id, v.id, v.fecha "
        f"ORDER BY v.cliente_id ASC, v.fecha ASC, v.id ASC",
        productos_bidon,
    )
    grouped: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    for r in cur:
        if (r["cantidad"] or 0) > 0:
            grouped[r["cliente_id"]].append(
                {
                    "venta_id": r["venta_id"],
                    "fecha": _parse_date(r["fecha"]),
                    "cantidad": int(r["cantidad"]),
                }
            )
    return grouped


def calcular_radar(
    conn: sqlite3.Connection,
    fecha_ref: Optional[str] = None,
    zona: Optional[str] = None,
    semaforo: Optional[str] = None,
    solo_descuento: bool = False,
    linea: Optional[str] = None,
    producto: Optional[str] = None,
    template_id: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Calcula la predicción de reposición multi-producto (Agua, Hielo y Otros) para clientes
    activos y clientes recurrentes de hielo, aplicando filtros opcionales de UI.
    """
    fecha_actual = _parse_date(fecha_ref)
    ym_actual = f"{fecha_actual.year:04d}-{fecha_actual.month:02d}"
    marca = get_config(conn).get("nombre_comercial") or "ACQUA Nova"
    clientes = rows(conn.execute("SELECT * FROM clientes WHERE activo = 1 ORDER BY nombre"))
    clientes_by_id: Dict[int, Dict[str, Any]] = {c["id"]: c for c in clientes}
    clientes_by_name: Dict[str, Dict[str, Any]] = {
        _norm_nombre(c.get("nombre")): c for c in clientes if _norm_nombre(c.get("nombre")) not in _CLIENTES_GENERICOS
    }
    prod_meta = _productos_meta_map(conn)
    productos_bidon = _productos_bidon_codigos(conn)
    pedidos_map = _pedidos_por_cliente(conn)

    template_cuerpo: Optional[str] = None
    if template_id:
        tpl_row = conn.execute(
            "SELECT cuerpo FROM whatsapp_templates WHERE id = ?",
            (int(template_id),),
        ).fetchone()
        if tpl_row:
            template_cuerpo = tpl_row["cuerpo"]

    todos: List[Dict[str, Any]] = []
    zonas_set = set(ZONAS)
    seen_cli_prod: set[Tuple[Optional[int], str, str]] = set()

    # 1) BLOQUE AGUA (compatible con tests históricos de bidones/fidelización)
    for c in clientes:
        if c.get("zona"):
            zonas_set.add(c["zona"])
        pedidos = pedidos_map.get(c["id"], [])
        if not pedidos:
            if not c.get("frecuencia_estimada_dias"):
                continue
            freq = float(c["frecuencia_estimada_dias"])
            consumo_diario = 1.0 / freq if freq > 0 else (1.0 / DEFAULT_DAYS_PER_BIDON)
            ultimo_fecha = _parse_date(c["creado"]) if c.get("creado") else fecha_actual
            ultimo_cant = 1
            metodo = "Frecuencia manual"
        else:
            ultimo = pedidos[-1]
            primero = pedidos[0]
            ultimo_fecha = ultimo["fecha"]
            ultimo_cant = ultimo["cantidad"]
            dias_span = (ultimo_fecha - primero["fecha"]).days

            if len(pedidos) >= 2 and dias_span > 0:
                suma_prev = sum(p["cantidad"] for p in pedidos[:-1])
                if suma_prev > 0:
                    consumo_diario = suma_prev / dias_span
                    metodo = f"Histórico ({len(pedidos)} pedidos)"
                else:
                    freq = float(c["frecuencia_estimada_dias"] or DEFAULT_DAYS_PER_BIDON)
                    consumo_diario = 1.0 / (freq if freq > 0 else DEFAULT_DAYS_PER_BIDON)
                    metodo = "Referencia por defecto"
            else:
                freq = float(c["frecuencia_estimada_dias"] or DEFAULT_DAYS_PER_BIDON)
                consumo_diario = 1.0 / (freq if freq > 0 else DEFAULT_DAYS_PER_BIDON)
                metodo = "Frecuencia manual" if c.get("frecuencia_estimada_dias") else "Base 7 días/bidón"

        if consumo_diario <= 0:
            consumo_diario = 1.0 / DEFAULT_DAYS_PER_BIDON

        dias_por_bidon = round(1.0 / consumo_diario, 1)
        dias_duracion = ultimo_cant / consumo_diario
        fecha_agotamiento = ultimo_fecha + timedelta(days=int(round(dias_duracion)))
        dias_restantes = (fecha_agotamiento - fecha_actual).days

        if dias_restantes <= 1:
            sem = "ROJO"
            sem_label = "Crítico / Por agotarse"
        elif dias_restantes <= 3:
            sem = "AMBAR"
            sem_label = "Próximo a pedir"
        else:
            sem = "VERDE"
            sem_label = "Abastecido"

        fid = estado_fidelizacion(conn, c["id"], fecha_actual.isoformat())
        zona_cli = c.get("zona") or "General"
        wa_url = build_whatsapp_url_for_item(
            nombre=c["nombre"],
            telefono=c.get("telefono"),
            zona=zona_cli,
            cantidad=ultimo_cant,
            aplica_descuento=fid["aplica_descuento_fin_mes"],
            marca=marca,
            linea="AGUA",
            producto_nombre="Agua Purificada (Bidones)",
            unidad="bidón(es)",
            dias_restantes=dias_restantes,
            template_cuerpo=template_cuerpo,
        )

        todos.append(
            {
                "cliente_id": c["id"],
                "nombre": c["nombre"],
                "telefono": c.get("telefono") or "",
                "telefono_limpio": normalize_phone_pe(c.get("telefono")),
                "direccion": c.get("direccion") or "",
                "zona": zona_cli,
                "linea": "AGUA",
                "producto_codigo": "AGUA_BIDON",
                "producto_nombre": "Agua Purificada (Bidones)",
                "unidad_etiqueta": "bidón(es)",
                "origen_datos": "VENTAS",
                "total_pedidos": len(pedidos),
                "ultimo_pedido_fecha": ultimo_fecha.isoformat(),
                "ultimo_pedido_cantidad": ultimo_cant,
                "compras_mes": fid["bidones_mes"],
                "consumo_promedio_diario": round(consumo_diario, 3),
                "dias_por_bidon": dias_por_bidon,
                "dias_duracion_estimada": round(dias_duracion, 1),
                "fecha_estimada_agotamiento": fecha_agotamiento.isoformat(),
                "dias_restantes": dias_restantes,
                "semaforo": sem,
                "semaforo_label": sem_label,
                "metodo_calculo": metodo,
                "bidones_mes": fid["bidones_mes"],
                "meta_mensual": fid["meta_mensual"],
                "promedio_mensual": fid["promedio_mensual"],
                "ya_uso_descuento": fid["ya_uso_descuento"],
                "aplica_descuento_fin_mes": fid["aplica_descuento_fin_mes"],
                "descuento_monto": fid["descuento_monto"],
                "whatsapp_url": wa_url,
            }
        )

    # 2) BLOQUE HIELO (ventas activas en hielo_ventas, excluyendo anuladas y 'Clientes varios')
    hielo_grupos = _pedidos_hielo_por_cliente_producto(conn, clientes_by_id, clientes_by_name)
    for g in hielo_grupos:
        pedidos = g["pedidos"]
        prod_cod = g["producto_codigo"]
        info_p = prod_meta.get(prod_cod, {"nombre": prod_cod, "unidad": "bolsa(s)"})
        prod_nom = info_p["nombre"]
        uni_lbl = "bolsa(s)" if "bolsa" in (info_p.get("unidad") or "").lower() or prod_cod.startswith("ICE") else (info_p.get("unidad") or "und")

        zona_cli = g["zona"] or "Ancón"
        zonas_set.add(zona_cli)

        ultimo = pedidos[-1]
        primero = pedidos[0]
        ultimo_fecha = ultimo["fecha"]
        ultimo_cant = ultimo["cantidad"]
        dias_span = (ultimo_fecha - primero["fecha"]).days
        freq_manual = float(g["frecuencia_estimada_dias"]) if g.get("frecuencia_estimada_dias") else None

        if len(pedidos) >= 2 and dias_span > 0:
            suma_prev = sum(p["cantidad"] for p in pedidos[:-1])
            if suma_prev > 0:
                consumo_diario = suma_prev / dias_span
                dias_duracion = max(1.0, min(60.0, ultimo_cant / consumo_diario))
                metodo = f"Histórico Hielo ({len(pedidos)} ped.)"
            else:
                ciclo = freq_manual if (freq_manual and freq_manual > 0) else DEFAULT_DAYS_ICE_REORDER
                dias_duracion = ciclo
                consumo_diario = ultimo_cant / ciclo
                metodo = "Ciclo comercial 5 días"
        else:
            ciclo = freq_manual if (freq_manual and freq_manual > 0) else DEFAULT_DAYS_ICE_REORDER
            dias_duracion = ciclo
            consumo_diario = ultimo_cant / ciclo
            metodo = "Frecuencia manual" if freq_manual else "Ciclo comercial 5 días"

        if consumo_diario <= 0:
            consumo_diario = max(1.0, float(ultimo_cant)) / DEFAULT_DAYS_ICE_REORDER

        fecha_agotamiento = ultimo_fecha + timedelta(days=int(round(dias_duracion)))
        dias_restantes = (fecha_agotamiento - fecha_actual).days

        if dias_restantes <= 1:
            sem = "ROJO"
            sem_label = "Crítico / Por agotarse"
        elif dias_restantes <= 3:
            sem = "AMBAR"
            sem_label = "Próximo a pedir"
        else:
            sem = "VERDE"
            sem_label = "Abastecido"

        compras_mes = sum(
            p["cantidad"] for p in pedidos
            if f"{p['fecha'].year:04d}-{p['fecha'].month:02d}" == ym_actual
        )
        wa_url = build_whatsapp_url_for_item(
            nombre=g["nombre"],
            telefono=g.get("telefono"),
            zona=zona_cli,
            cantidad=ultimo_cant,
            aplica_descuento=False,
            marca=marca,
            linea="HIELO",
            producto_nombre=prod_nom,
            unidad=uni_lbl,
            dias_restantes=dias_restantes,
            template_cuerpo=template_cuerpo,
        )
        seen_cli_prod.add((g["cliente_id"], _norm_nombre(g["nombre"]), prod_cod))
        todos.append(
            {
                "cliente_id": g["cliente_id"],
                "nombre": g["nombre"],
                "telefono": g.get("telefono") or "",
                "telefono_limpio": normalize_phone_pe(g.get("telefono")),
                "direccion": g.get("direccion") or "",
                "zona": zona_cli,
                "linea": "HIELO",
                "producto_codigo": prod_cod,
                "producto_nombre": prod_nom,
                "unidad_etiqueta": uni_lbl,
                "origen_datos": "HIELO",
                "total_pedidos": len(pedidos),
                "ultimo_pedido_fecha": ultimo_fecha.isoformat(),
                "ultimo_pedido_cantidad": ultimo_cant,
                "compras_mes": compras_mes,
                "consumo_promedio_diario": round(consumo_diario, 3),
                "dias_por_bidon": round(1.0 / consumo_diario, 1),
                "dias_duracion_estimada": round(dias_duracion, 1),
                "fecha_estimada_agotamiento": fecha_agotamiento.isoformat(),
                "dias_restantes": dias_restantes,
                "semaforo": sem,
                "semaforo_label": sem_label,
                "metodo_calculo": metodo,
                "bidones_mes": 0,
                "meta_mensual": 0,
                "promedio_mensual": 0.0,
                "ya_uso_descuento": False,
                "aplica_descuento_fin_mes": False,
                "descuento_monto": 0.0,
                "whatsapp_url": wa_url,
            }
        )

    # 3) BLOQUE OTROS (productos no-agua en ventas oficiales)
    otros_grupos = _pedidos_otros_por_cliente_producto(conn, productos_bidon)
    for cid, prod_cod, pedidos in otros_grupos:
        c = clientes_by_id.get(cid)
        if not c:
            continue
        nom_key = _norm_nombre(c.get("nombre"))
        if nom_key in _CLIENTES_GENERICOS:
            continue
        if (cid, nom_key, prod_cod) in seen_cli_prod:
            continue
        info_p = prod_meta.get(prod_cod, {"nombre": prod_cod, "categoria": "OTROS", "unidad": "und"})
        cat_upper = (info_p.get("categoria") or "OTROS").upper()
        linea_item = "HIELO" if cat_upper == "HIELO" or prod_cod.startswith("ICE") else "OTROS"
        uni_lbl = "bolsa(s)" if linea_item == "HIELO" else (info_p.get("unidad") or "und")
        default_ciclo = DEFAULT_DAYS_ICE_REORDER if linea_item == "HIELO" else DEFAULT_DAYS_OTHER_REORDER

        zona_cli = c.get("zona") or "General"
        zonas_set.add(zona_cli)

        ultimo = pedidos[-1]
        primero = pedidos[0]
        ultimo_fecha = ultimo["fecha"]
        ultimo_cant = ultimo["cantidad"]
        dias_span = (ultimo_fecha - primero["fecha"]).days
        freq_manual = float(c["frecuencia_estimada_dias"]) if c.get("frecuencia_estimada_dias") else None

        if len(pedidos) >= 2 and dias_span > 0:
            suma_prev = sum(p["cantidad"] for p in pedidos[:-1])
            if suma_prev > 0:
                consumo_diario = suma_prev / dias_span
                dias_duracion = max(1.0, min(90.0, ultimo_cant / consumo_diario))
                metodo = f"Histórico ({len(pedidos)} ped.)"
            else:
                ciclo = freq_manual if (freq_manual and freq_manual > 0) else default_ciclo
                dias_duracion = ciclo
                consumo_diario = ultimo_cant / ciclo
                metodo = f"Ciclo {int(default_ciclo)} días"
        else:
            ciclo = freq_manual if (freq_manual and freq_manual > 0) else default_ciclo
            dias_duracion = ciclo
            consumo_diario = ultimo_cant / ciclo
            metodo = "Frecuencia manual" if freq_manual else f"Ciclo {int(default_ciclo)} días"

        fecha_agotamiento = ultimo_fecha + timedelta(days=int(round(dias_duracion)))
        dias_restantes = (fecha_agotamiento - fecha_actual).days

        if dias_restantes <= 1:
            sem = "ROJO"
            sem_label = "Crítico / Por agotarse"
        elif dias_restantes <= 3:
            sem = "AMBAR"
            sem_label = "Próximo a pedir"
        else:
            sem = "VERDE"
            sem_label = "Abastecido"

        compras_mes = sum(
            p["cantidad"] for p in pedidos
            if f"{p['fecha'].year:04d}-{p['fecha'].month:02d}" == ym_actual
        )
        wa_url = build_whatsapp_url_for_item(
            nombre=c["nombre"],
            telefono=c.get("telefono"),
            zona=zona_cli,
            cantidad=ultimo_cant,
            aplica_descuento=False,
            marca=marca,
            linea=linea_item,
            producto_nombre=info_p["nombre"],
            unidad=uni_lbl,
            dias_restantes=dias_restantes,
            template_cuerpo=template_cuerpo,
        )
        todos.append(
            {
                "cliente_id": c["id"],
                "nombre": c["nombre"],
                "telefono": c.get("telefono") or "",
                "telefono_limpio": normalize_phone_pe(c.get("telefono")),
                "direccion": c.get("direccion") or "",
                "zona": zona_cli,
                "linea": linea_item,
                "producto_codigo": prod_cod,
                "producto_nombre": info_p["nombre"],
                "unidad_etiqueta": uni_lbl,
                "origen_datos": "VENTAS",
                "total_pedidos": len(pedidos),
                "ultimo_pedido_fecha": ultimo_fecha.isoformat(),
                "ultimo_pedido_cantidad": ultimo_cant,
                "compras_mes": compras_mes,
                "consumo_promedio_diario": round(consumo_diario, 3),
                "dias_por_bidon": round(1.0 / consumo_diario, 1) if consumo_diario > 0 else 0.0,
                "dias_duracion_estimada": round(dias_duracion, 1),
                "fecha_estimada_agotamiento": fecha_agotamiento.isoformat(),
                "dias_restantes": dias_restantes,
                "semaforo": sem,
                "semaforo_label": sem_label,
                "metodo_calculo": metodo,
                "bidones_mes": 0,
                "meta_mensual": 0,
                "promedio_mensual": 0.0,
                "ya_uso_descuento": False,
                "aplica_descuento_fin_mes": False,
                "descuento_monto": 0.0,
                "whatsapp_url": wa_url,
            }
        )

    # Orden por urgencia: días restantes ascendente
    todos.sort(key=lambda x: (x["dias_restantes"], x["nombre"], x["producto_codigo"]))

    # Lista de productos disponibles para filtro UI
    prods_disp_map: Dict[str, Dict[str, str]] = {
        "AGUA_BIDON": {"codigo": "AGUA_BIDON", "nombre": "Agua Purificada (Bidones)", "linea": "AGUA"},
        "ICE15KG": {
            "codigo": "ICE15KG",
            "nombre": prod_meta.get("ICE15KG", {}).get("nombre", "Hielo bolsa 1.5 kg"),
            "linea": "HIELO",
        },
        "ICE3KG": {
            "codigo": "ICE3KG",
            "nombre": prod_meta.get("ICE3KG", {}).get("nombre", "Hielo bolsa 3 kg"),
            "linea": "HIELO",
        },
    }
    for x in todos:
        pc = x["producto_codigo"]
        if pc not in prods_disp_map:
            prods_disp_map[pc] = {"codigo": pc, "nombre": x["producto_nombre"], "linea": x["linea"]}
    productos_disponibles = sorted(
        prods_disp_map.values(),
        key=lambda d: ({"HIELO": 0, "AGUA": 1, "OTROS": 2}.get(d["linea"], 3), d["nombre"]),
    )

    # Base de KPIs respetando filtro de línea/producto si aplica
    base_kpi = todos
    linea_norm = (linea or "TODAS").strip().upper()
    prod_norm = (producto or "TODOS").strip().upper()
    if linea_norm and linea_norm != "TODAS":
        base_kpi = [x for x in base_kpi if x["linea"] == linea_norm]
    if prod_norm and prod_norm != "TODOS":
        base_kpi = [x for x in base_kpi if x["producto_codigo"].upper() == prod_norm]

    kpis = {
        "total_clientes": len(base_kpi),
        "clientes_rojo": sum(1 for x in base_kpi if x["semaforo"] == "ROJO"),
        "clientes_ambar": sum(1 for x in base_kpi if x["semaforo"] == "AMBAR"),
        "clientes_verde": sum(1 for x in base_kpi if x["semaforo"] == "VERDE"),
        "bidones_proyectados_semana": sum(
            x["ultimo_pedido_cantidad"] for x in base_kpi if x["linea"] == "AGUA" and x["dias_restantes"] <= 7
        ),
        "clientes_con_descuento": sum(1 for x in base_kpi if x["aplica_descuento_fin_mes"]),
        "hielo_clientes_activos": sum(1 for x in todos if x["linea"] == "HIELO"),
        "hielo_bolsas_proyectadas_semana": sum(
            x["ultimo_pedido_cantidad"] for x in todos if x["linea"] == "HIELO" and x["dias_restantes"] <= 7
        ),
        "hielo_urgentes": sum(
            1 for x in todos if x["linea"] == "HIELO" and x["semaforo"] == "ROJO"
        ),
    }

    filtrados = base_kpi
    if zona and zona != "TODAS":
        filtrados = [x for x in filtrados if x["zona"] == zona]
    if semaforo and semaforo != "TODOS":
        filtrados = [x for x in filtrados if x["semaforo"] == semaforo.upper()]
    if solo_descuento:
        filtrados = [x for x in filtrados if x["aplica_descuento_fin_mes"]]

    return {
        "fecha_referencia": fecha_actual.isoformat(),
        "kpis": kpis,
        "zonas": sorted(zonas_set),
        "productos_disponibles": productos_disponibles,
        "clientes": filtrados,
    }
