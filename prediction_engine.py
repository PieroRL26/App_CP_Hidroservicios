"""
prediction_engine.py - Motor de Predicción de Consumo, Rutas por Zona y Fidelización (Módulo 8).

Anticipa el agotamiento de agua (bidones 20L / botellas 10L) por cliente, agrupa los repartos
por zona geográfica de Lima Norte, calcula el semáforo de urgencia (Rojo/Ámbar/Verde),
evalúa el beneficio mensual "último bidón con descuento" y genera enlaces WhatsApp inteligentes.
"""
from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional
from urllib.parse import quote

from database import cfg_float, get_config, rows
from models import PRODUCTOS, ZONAS

DEFAULT_DAYS_PER_BIDON = 7.0
DEFAULT_META_MENSUAL = 4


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
) -> Dict[str, Any]:
    """
    Calcula la predicción de reposición para todos los clientes activos con historial
    de agua (o frecuencia estimada) y aplica filtros opcionales de UI.
    """
    fecha_actual = _parse_date(fecha_ref)
    marca = get_config(conn).get("nombre_comercial") or "ACQUA Nova"
    clientes = rows(conn.execute("SELECT * FROM clientes WHERE activo = 1 ORDER BY nombre"))
    pedidos_map = _pedidos_por_cliente(conn)

    todos: List[Dict[str, Any]] = []
    zonas_set = set(ZONAS)

    for c in clientes:
        if c.get("zona"):
            zonas_set.add(c["zona"])
        pedidos = pedidos_map.get(c["id"], [])
        if not pedidos:
            # Clientes sin compras de bidones solo aparecen si tienen frecuencia manual estimada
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
        wa_url = build_whatsapp_url(
            nombre=c["nombre"],
            telefono=c.get("telefono"),
            zona=zona_cli,
            cantidad=ultimo_cant,
            aplica_descuento=fid["aplica_descuento_fin_mes"],
            marca=marca,
        )

        todos.append(
            {
                "cliente_id": c["id"],
                "nombre": c["nombre"],
                "telefono": c.get("telefono") or "",
                "telefono_limpio": normalize_phone_pe(c.get("telefono")),
                "direccion": c.get("direccion") or "",
                "zona": zona_cli,
                "total_pedidos": len(pedidos),
                "ultimo_pedido_fecha": ultimo_fecha.isoformat(),
                "ultimo_pedido_cantidad": ultimo_cant,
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

    # Orden por urgencia: días restantes ascendente
    todos.sort(key=lambda x: (x["dias_restantes"], x["nombre"]))

    kpis = {
        "total_clientes": len(todos),
        "clientes_rojo": sum(1 for x in todos if x["semaforo"] == "ROJO"),
        "clientes_ambar": sum(1 for x in todos if x["semaforo"] == "AMBAR"),
        "clientes_verde": sum(1 for x in todos if x["semaforo"] == "VERDE"),
        "bidones_proyectados_semana": sum(
            x["ultimo_pedido_cantidad"] for x in todos if x["dias_restantes"] <= 7
        ),
        "clientes_con_descuento": sum(1 for x in todos if x["aplica_descuento_fin_mes"]),
    }

    filtrados = todos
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
        "clientes": filtrados,
    }
