"""hielo_ops.py - Operaciones avanzadas de la línea Hielo (ERP v4.0.0 Fase 1).

Incluye:
  * Registro y gestión de máquinas de hielo, cámaras de frío y movilidad refrigerada.
  * Stock de hielo desglosado por ubicación (Cámara de Frío, Máquina, Movilidad, Planta).
  * Cálculo de costo real por bolsa (1.5 kg y 3 kg): energía, agua, empaque, MO y depreciación.
  * Simulador de inversión (300 kg/día, 600 kg/día, cámara de frío, movilidad, IGV con factura).
"""
from __future__ import annotations

import calendar
from datetime import date
from typing import Any, Dict, List, Optional

from database import cfg_float, get_config, rows
from models import TIPOS_ADQ_EQUIPO, TIPOS_EQUIPO_HIELO, UBICACIONES_HIELO

_ENTRADAS_MOV = {"PRODUCCION", "COMPRA_STOCK", "AJUSTE_ENTRADA", "DEVOLUCION_VENTA"}
_TIPOS_EQUIPO_SET = {c for c, _ in TIPOS_EQUIPO_HIELO}
_TIPOS_ADQ_SET = {c for c, _ in TIPOS_ADQ_EQUIPO}
_UBICACIONES_LISTA = [c for c, _ in UBICACIONES_HIELO]


def _r2(x: float) -> float:
    return round(float(x or 0.0) + 1e-9, 2)


def listar_maquinas_hielo(conn) -> List[Dict[str, Any]]:
    return rows(conn.execute("SELECT * FROM hielo_maquinas ORDER BY id ASC"))


def guardar_maquina_hielo(conn, d: Dict[str, Any], maquina_id: Optional[int] = None) -> int:
    from services import BusinessError

    nombre = (d.get("nombre") or "").strip()[:120]
    if not nombre:
        raise BusinessError("El nombre de la máquina o equipo de frío es obligatorio.")

    tipo = (d.get("tipo") or "MAQUINA_HIELO").strip().upper()
    if tipo not in _TIPOS_EQUIPO_SET:
        tipo = "MAQUINA_HIELO"

    cap_nom = max(0.0, float(d.get("capacidad_nominal_kg") or 0.0))
    cap_real = max(0.0, float(d.get("capacidad_real_kg") or 0.0))
    bolsas_15 = max(0.0, float(d.get("bolsas_15kg_dia") or 0.0))
    if bolsas_15 <= 0 and cap_real > 0:
        bolsas_15 = round(cap_real / 1.5, 1)

    pot_kw = max(0.0, float(d.get("potencia_kw") or 0.0))
    horas_dia = min(24.0, max(0.0, float(d.get("horas_dia") if d.get("horas_dia") not in (None, "") else 24.0)))
    adq_tipo = (d.get("adquisicion_tipo") or "PREOPERATIVO_SIN_FACTURA").strip().upper()
    if adq_tipo not in _TIPOS_ADQ_SET:
        adq_tipo = "PREOPERATIVO_SIN_FACTURA"
    costo = max(0.0, float(d.get("costo_adquisicion") or 0.0))
    vida_meses = max(1, int(float(d.get("vida_util_meses") or 60)))
    estado = (d.get("estado") or "OPERATIVA").strip().upper()
    if estado not in ("OPERATIVA", "MANTENIMIENTO", "INACTIVA", "PLANIFICADA"):
        estado = "OPERATIVA"
    notas = (d.get("notas") or "").strip()[:400]

    if maquina_id:
        existe = conn.execute("SELECT id FROM hielo_maquinas WHERE id=?", (int(maquina_id),)).fetchone()
        if not existe:
            raise BusinessError("Equipo de frío no encontrado.")
        conn.execute(
            "UPDATE hielo_maquinas SET "
            "nombre=?, tipo=?, capacidad_nominal_kg=?, capacidad_real_kg=?, bolsas_15kg_dia=?, "
            "potencia_kw=?, horas_dia=?, adquisicion_tipo=?, costo_adquisicion=?, vida_util_meses=?, "
            "estado=?, notas=? WHERE id=?",
            (
                nombre, tipo, cap_nom, cap_real, bolsas_15,
                pot_kw, horas_dia, adq_tipo, _r2(costo), vida_meses,
                estado, notas, int(maquina_id),
            ),
        )
        return int(maquina_id)

    return int(conn.execute(
        "INSERT INTO hielo_maquinas("
        "nombre, tipo, capacidad_nominal_kg, capacidad_real_kg, bolsas_15kg_dia, "
        "potencia_kw, horas_dia, adquisicion_tipo, costo_adquisicion, vida_util_meses, estado, notas"
        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            nombre, tipo, cap_nom, cap_real, bolsas_15,
            pot_kw, horas_dia, adq_tipo, _r2(costo), vida_meses, estado, notas,
        ),
    ).lastrowid)


def eliminar_maquina_hielo(conn, maquina_id: int) -> None:
    from services import BusinessError

    existe = conn.execute("SELECT id FROM hielo_maquinas WHERE id=?", (int(maquina_id),)).fetchone()
    if not existe:
        raise BusinessError("Equipo de frío no encontrado.")
    conn.execute("UPDATE hielo_stock_mov SET maquina_id=NULL WHERE maquina_id=?", (int(maquina_id),))
    conn.execute("DELETE FROM hielo_maquinas WHERE id=?", (int(maquina_id),))


def stock_hielo_por_ubicacion(conn) -> Dict[str, Dict[str, int]]:
    """Devuelve saldo neto por ubicación ('CONGELADORA', 'CAMARA_FRIO', 'MAQUINA', 'MOVILIDAD', 'PLANTA') y producto."""
    out: Dict[str, Dict[str, int]] = {
        u: {"ICE15KG": 0, "ICE3KG": 0, "total_bolsas": 0, "kg_total": 0}
        for u in _UBICACIONES_LISTA
    }
    sql = (
        "SELECT COALESCE(NULLIF(TRIM(ubicacion), ''), 'CONGELADORA') AS ub, producto, tipo, SUM(cantidad) AS s "
        "FROM hielo_stock_mov GROUP BY ub, producto, tipo"
    )
    for r in conn.execute(sql):
        ub = (r["ub"] or "CONGELADORA").strip().upper()
        if ub not in out:
            out[ub] = {"ICE15KG": 0, "ICE3KG": 0, "total_bolsas": 0, "kg_total": 0}
        prod = (r["producto"] or "").strip().upper()
        cant = int(r["s"] or 0)
        delta = cant if r["tipo"] in _ENTRADAS_MOV else -cant
        out[ub][prod] = out[ub].get(prod, 0) + delta
        out[ub]["total_bolsas"] += delta
        if prod == "ICE15KG":
            out[ub]["kg_total"] += int(round(delta * 1.5))
        elif prod == "ICE3KG":
            out[ub]["kg_total"] += int(round(delta * 3.0))
    return out


def _precios_referencia_hielo(conn, codigo: str) -> Dict[str, float]:
    rows_t = rows(conn.execute(
        "SELECT min_qty, precio FROM tarifas WHERE producto=? ORDER BY min_qty ASC",
        (codigo,),
    ))
    if not rows_t:
        return {"minorista": 3.5 if codigo == "ICE15KG" else 6.5, "mayorista": 2.0 if codigo == "ICE15KG" else 4.0}
    precios = [float(r["precio"]) for r in rows_t]
    return {"minorista": _r2(precios[0]), "mayorista": _r2(min(precios))}


def calcular_costo_real_bolsa(conn, periodo: str = "", fase: str = "TODOS") -> Dict[str, Any]:
    cfg = get_config(conn)
    tarifa_kwh = max(0.0, cfg_float(cfg, "hielo_tarifa_kwh") or 0.78)
    costo_agua = max(0.0, cfg_float(cfg, "hielo_costo_agua_bolsa") or 0.05)
    costo_bolsa_15 = max(0.0, cfg_float(cfg, "hielo_costo_bolsa_15") or 0.18)
    costo_bolsa_30 = max(0.0, cfg_float(cfg, "hielo_costo_bolsa_30") or 0.28)
    costo_mo = max(0.0, cfg_float(cfg, "hielo_costo_mo_bolsa") or 0.20)

    maqs = [m for m in listar_maquinas_hielo(conn) if m.get("estado") == "OPERATIVA"]
    maqs_hielo = [m for m in maqs if m.get("tipo") == "MAQUINA_HIELO"]

    cap_nom_dia = sum(float(m.get("capacidad_nominal_kg") or 0) for m in maqs_hielo)
    cap_real_dia = sum(float(m.get("capacidad_real_kg") or 0) for m in maqs_hielo)
    bolsas_15_dia = sum(
        float(m.get("bolsas_15kg_dia") or 0) or (float(m.get("capacidad_real_kg") or 0) / 1.5)
        for m in maqs_hielo
    )
    if bolsas_15_dia <= 0:
        bolsas_15_dia = cap_real_dia / 1.5 if cap_real_dia > 0 else 59.0

    kwh_dia = sum(float(m.get("potencia_kw") or 0) * float(m.get("horas_dia") or 0) for m in maqs)
    depreciacion_mes = sum(
        float(m.get("costo_adquisicion") or 0) / max(1, int(m.get("vida_util_meses") or 60))
        for m in maqs
    )
    bolsas_15_mes_cap = max(1.0, bolsas_15_dia * 30.0)

    energia_15 = (kwh_dia * tarifa_kwh) / max(1.0, bolsas_15_dia)
    depr_15 = depreciacion_mes / bolsas_15_mes_cap

    costo_tec_15 = _r2(energia_15 + costo_agua + costo_bolsa_15 + costo_mo + depr_15)
    costo_tec_30 = _r2((energia_15 * 2.0) + (costo_agua * 2.0) + costo_bolsa_30 + (costo_mo * 1.4) + (depr_15 * 2.0))

    # Gastos y volumen observado en el periodo
    es_todos = (periodo or "").upper() in ("", "TODOS")
    fase_norm = (fase or "TODOS").strip().upper()
    if fase_norm not in ("TODOS", "PREOPERATIVO", "OPERATIVO"):
        fase_norm = "TODOS"

    wh_g, pr_g = [], []
    wh_v, pr_v = ["COALESCE(anulada, 0) = 0", "COALESCE(estado_entrega, 'ENTREGADO') = 'ENTREGADO'"], []
    wh_m, pr_m = ["tipo='PRODUCCION'"], []
    if not es_todos and len(periodo) == 7:
        wh_g.append("substr(fecha,1,7)=?")
        pr_g.append(periodo)
        wh_v.append("substr(fecha,1,7)=?")
        pr_v.append(periodo)
        wh_m.append("substr(fecha,1,7)=?")
        pr_m.append(periodo)
    if fase_norm in ("PREOPERATIVO", "OPERATIVO"):
        wh_g.append("COALESCE(periodo_contable,'PREOPERATIVO')=?")
        pr_g.append(fase_norm)
        wh_v.append("COALESCE(periodo_contable,'PREOPERATIVO')=?")
        pr_v.append(fase_norm)

    sql_g = "SELECT COALESCE(SUM(monto), 0) FROM hielo_gastos" + (" WHERE " + " AND ".join(wh_g) if wh_g else "")
    gastos_periodo = float(conn.execute(sql_g, pr_g).fetchone()[0] or 0.0)

    sql_v = (
        "SELECT producto, COALESCE(SUM(cantidad), 0) AS s FROM hielo_ventas"
        + (" WHERE " + " AND ".join(wh_v) if wh_v else "")
        + " GROUP BY producto"
    )
    vend_map = {r["producto"]: int(r["s"] or 0) for r in conn.execute(sql_v, pr_v)}
    eq_vendidas = vend_map.get("ICE15KG", 0) + (vend_map.get("ICE3KG", 0) * 2)

    sql_m = (
        "SELECT producto, COALESCE(SUM(cantidad), 0) AS s FROM hielo_stock_mov WHERE "
        + " AND ".join(wh_m)
        + " GROUP BY producto"
    )
    prod_map = {r["producto"]: int(r["s"] or 0) for r in conn.execute(sql_m, pr_m)}
    eq_producidas = prod_map.get("ICE15KG", 0) + (prod_map.get("ICE3KG", 0) * 2)
    kg_producidos = _r2((prod_map.get("ICE15KG", 0) * 1.5) + (prod_map.get("ICE3KG", 0) * 3.0))

    base_eq_obs = eq_producidas if eq_producidas > 0 else eq_vendidas
    costo_obs_15 = _r2(gastos_periodo / base_eq_obs) if base_eq_obs > 0 and gastos_periodo > 0 else 0.0
    costo_obs_30 = _r2(costo_obs_15 * 2.0) if costo_obs_15 > 0 else 0.0

    # Uso de capacidad real (%)
    dias_periodo = 30
    if not es_todos and len(periodo) == 7 and periodo[4] == "-":
        try:
            y, m = int(periodo[:4]), int(periodo[5:7])
            hoy = date.today()
            if y == hoy.year and m == hoy.month:
                dias_periodo = max(1, hoy.day)
            else:
                dias_periodo = calendar.monthrange(y, m)[1]
        except ValueError:
            dias_periodo = 30
    cap_real_periodo_kg = round(cap_real_dia * dias_periodo, 1)
    uso_capacidad_pct = round((kg_producidos / cap_real_periodo_kg) * 100.0, 1) if cap_real_periodo_kg > 0 else 0.0

    p15 = _precios_referencia_hielo(conn, "ICE15KG")
    p30 = _precios_referencia_hielo(conn, "ICE3KG")

    def _margen(precio: float, costo: float) -> Dict[str, float]:
        util = _r2(precio - costo)
        pct = round((util / precio) * 100.0, 1) if precio > 0 else 0.0
        return {"precio": precio, "utilidad": util, "pct": pct}

    return {
        "parametros": {
            "tarifa_kwh": tarifa_kwh,
            "costo_agua_bolsa": costo_agua,
            "costo_bolsa_15": costo_bolsa_15,
            "costo_bolsa_30": costo_bolsa_30,
            "costo_mo_bolsa": costo_mo,
        },
        "capacidad": {
            "equipos_operativos": len(maqs),
            "maquinas_hielo": len(maqs_hielo),
            "nominal_kg_dia": round(cap_nom_dia, 1),
            "real_kg_dia": round(cap_real_dia, 1),
            "bolsas_15kg_dia": round(bolsas_15_dia, 1),
            "kwh_dia": round(kwh_dia, 2),
            "depreciacion_mes": _r2(depreciacion_mes),
            "kg_producidos_periodo": kg_producidos,
            "cap_real_periodo_kg": cap_real_periodo_kg,
            "uso_capacidad_pct": uso_capacidad_pct,
        },
        "bolsa_15kg": {
            "energia": _r2(energia_15),
            "agua": _r2(costo_agua),
            "empaque": _r2(costo_bolsa_15),
            "mano_obra": _r2(costo_mo),
            "depreciacion": _r2(depr_15),
            "costo_tecnico": costo_tec_15,
            "costo_observado": costo_obs_15,
            "margen_minorista": _margen(p15["minorista"], costo_tec_15),
            "margen_mayorista": _margen(p15["mayorista"], costo_tec_15),
        },
        "bolsa_3kg": {
            "energia": _r2(energia_15 * 2.0),
            "agua": _r2(costo_agua * 2.0),
            "empaque": _r2(costo_bolsa_30),
            "mano_obra": _r2(costo_mo * 1.4),
            "depreciacion": _r2(depr_15 * 2.0),
            "costo_tecnico": costo_tec_30,
            "costo_observado": costo_obs_30,
            "margen_minorista": _margen(p30["minorista"], costo_tec_30),
            "margen_mayorista": _margen(p30["mayorista"], costo_tec_30),
        },
        "gastos_periodo": _r2(gastos_periodo),
        "eq_vendidas_periodo": eq_vendidas,
        "eq_producidas_periodo": eq_producidas,
    }


def simular_inversion_hielo(params: Dict[str, Any]) -> Dict[str, Any]:
    """Simula inversión en máquina 300/600 kg/día, cámara de frío y movilidad con/sin factura RUC."""
    inv_maq = max(0.0, float(params.get("inv_maquina") or 0.0))
    inv_cam = max(0.0, float(params.get("inv_camara") or 0.0))
    inv_mov = max(0.0, float(params.get("inv_movilidad") or 0.0))
    con_factura = bool(params.get("con_factura", True))
    cap_nom_kg = max(1.0, float(params.get("capacidad_nominal_kg") or 300.0))
    eficiencia_pct = min(100.0, max(10.0, float(params.get("eficiencia_pct") or 74.2)))
    precio_prom = max(0.1, float(params.get("precio_prom_15kg") or 2.20))
    costo_var = max(0.0, float(params.get("costo_var_15kg") or 0.70))
    gastos_fijos = max(0.0, float(params.get("gastos_fijos_mes") or 1200.0))
    dias_mes = min(31.0, max(1.0, float(params.get("dias_mes") or 30.0)))
    ocupacion_pct = min(100.0, max(5.0, float(params.get("ocupacion_ventas_pct") or 80.0)))

    inv_total = _r2(inv_maq + inv_cam + inv_mov)
    if con_factura and inv_total > 0:
        inv_neta = _r2(inv_total / 1.18)
        igv_credito = _r2(inv_total - inv_neta)
    else:
        inv_neta = inv_total
        igv_credito = 0.0

    cap_real_kg = round(cap_nom_kg * (eficiencia_pct / 100.0), 1)
    bolsas_dia = round(cap_real_kg / 1.5, 1)
    bolsas_mes_cap = round(bolsas_dia * dias_mes, 0)
    bolsas_mes_vend = round(bolsas_mes_cap * (ocupacion_pct / 100.0), 0)

    ventas_mes = _r2(bolsas_mes_vend * precio_prom)
    costos_var_mes = _r2(bolsas_mes_vend * costo_var)
    mc_unit = _r2(precio_prom - costo_var)
    utilidad_mes = _r2(ventas_mes - costos_var_mes - gastos_fijos)

    if mc_unit > 0 and gastos_fijos > 0:
        pe_bolsas_mes = round(gastos_fijos / mc_unit, 1)
        pe_bolsas_dia = round(pe_bolsas_mes / dias_mes, 1)
        pe_soles_mes = _r2(pe_bolsas_mes * precio_prom)
    else:
        pe_bolsas_mes = 0.0
        pe_bolsas_dia = 0.0
        pe_soles_mes = 0.0

    payback_meses = round(inv_neta / utilidad_mes, 1) if utilidad_mes > 0 and inv_neta > 0 else None

    return {
        "inversion_total": inv_total,
        "con_factura": con_factura,
        "igv_credito_fiscal": igv_credito,
        "inversion_neta_sin_igv": inv_neta,
        "capacidad_nominal_kg": cap_nom_kg,
        "eficiencia_pct": eficiencia_pct,
        "capacidad_real_kg_dia": cap_real_kg,
        "bolsas_15kg_dia": bolsas_dia,
        "bolsas_15kg_mes_cap": bolsas_mes_cap,
        "bolsas_15kg_mes_vend": bolsas_mes_vend,
        "precio_prom_15kg": _r2(precio_prom),
        "costo_var_15kg": _r2(costo_var),
        "margen_contribucion_unit": mc_unit,
        "gastos_fijos_mes": _r2(gastos_fijos),
        "ventas_mes": ventas_mes,
        "costos_var_mes": costos_var_mes,
        "utilidad_mes": utilidad_mes,
        "punto_equilibrio_bolsas_mes": pe_bolsas_mes,
        "punto_equilibrio_bolsas_dia": pe_bolsas_dia,
        "punto_equilibrio_soles_mes": pe_soles_mes,
        "payback_meses": payback_meses,
    }


def cierre_caja_diario_hielo(conn, fecha_iso: str = "") -> Dict[str, Any]:
    """Genera el corte/cierre diario de caja de hielo por medio de pago + resumen WhatsApp."""
    from services import parse_date

    f = (fecha_iso or "").strip()[:10] or date.today().isoformat()
    parse_date(f)
    cfg = get_config(conn)
    marca = (cfg.get("nombre_comercial") or "ACQUA Nova").strip()

    ventas_all = rows(conn.execute(
        "SELECT * FROM hielo_ventas WHERE fecha=? ORDER BY id ASC",
        (f,),
    ))
    gastos_all = rows(conn.execute(
        "SELECT * FROM hielo_gastos WHERE fecha=? ORDER BY id ASC",
        (f,),
    ))

    activas = [v for v in ventas_all if not int(v.get("anulada") or 0)]
    anuladas = [v for v in ventas_all if int(v.get("anulada") or 0)]

    ingresos_medio = {"EFECTIVO": 0.0, "YAPE": 0.0, "PLIN": 0.0, "YAPE_PLIN": 0.0, "TRANSFERENCIA": 0.0, "CREDITO": 0.0}
    cobrado_por_cobros = 0.0
    # 1) Cobros trazados por fecha exacta en hielo_cobros (adelantos, contados y saldos)
    try:
        cobros_dia = rows(conn.execute(
            "SELECT hc.monto, hc.medio_pago FROM hielo_cobros hc "
            "JOIN hielo_ventas hv ON hv.id = hc.venta_id "
            "WHERE hc.fecha=? AND COALESCE(hv.anulada, 0)=0",
            (f,),
        ))
        for c in cobros_dia:
            mp = (c.get("medio_pago") or "EFECTIVO").strip().upper()
            ingresos_medio[mp] = _r2(ingresos_medio.get(mp, 0.0) + float(c.get("monto") or 0.0))
            cobrado_por_cobros = _r2(cobrado_por_cobros + float(c.get("monto") or 0.0))
    except Exception:
        pass
    # 2) Ventas históricas sin registros en hielo_cobros (1 sola consulta, sin N+1)
    ids_activas = [int(v["id"]) for v in activas]
    ids_con_cobros: set[int] = set()
    if ids_activas:
        ph = ",".join("?" for _ in ids_activas)
        ids_con_cobros = {
            int(r[0]) for r in conn.execute(
                f"SELECT DISTINCT venta_id FROM hielo_cobros WHERE venta_id IN ({ph})",
                ids_activas,
            )
        }
    ventas_sin_cobros = [v for v in activas if int(v["id"]) not in ids_con_cobros]
    cobrado_legacy = 0.0
    for v in ventas_sin_cobros:
        mp = (v.get("medio_pago") or "EFECTIVO").strip().upper()
        ingresos_medio[mp] = _r2(ingresos_medio.get(mp, 0.0) + float(v.get("pagado") or 0.0))
        cobrado_legacy = _r2(cobrado_legacy + float(v.get("pagado") or 0.0))

    gastos_medio = {"EFECTIVO": 0.0, "YAPE": 0.0, "PLIN": 0.0, "YAPE_PLIN": 0.0, "TRANSFERENCIA": 0.0, "TARJETA": 0.0}
    for g in gastos_all:
        mp = (g.get("medio_pago") or "EFECTIVO").strip().upper()
        if mp not in gastos_medio:
            gastos_medio[mp] = 0.0
        gastos_medio[mp] = _r2(gastos_medio[mp] + float(g.get("monto") or 0.0))

    entregadas_dia = rows(conn.execute(
        "SELECT * FROM hielo_ventas WHERE COALESCE(anulada,0)=0 "
        "AND COALESCE(estado_entrega,'ENTREGADO')='ENTREGADO' "
        "AND COALESCE(NULLIF(fecha_entrega_real,''), fecha)=?",
        (f,),
    ))
    vendido_total = _r2(sum(float(v.get("total") or 0.0) for v in entregadas_dia))
    cobrado_total = _r2(cobrado_por_cobros + cobrado_legacy)
    por_cobrar = _r2(sum(max(0.0, float(v.get("total") or 0.0) - float(v.get("pagado") or 0.0)) for v in activas))
    gastos_total = _r2(sum(float(g.get("monto") or 0.0) for g in gastos_all))
    reembolsos_total = _r2(sum(float(v.get("monto_reembolso") or 0.0) for v in anuladas))
    caja_neta = _r2(cobrado_total - gastos_total - reembolsos_total)
    efectivo_en_mano = _r2(ingresos_medio.get("EFECTIVO", 0.0) - gastos_medio.get("EFECTIVO", 0.0) - reembolsos_total)

    entregas_realizadas_dia = len(entregadas_dia)
    entregas_pendientes_hoy = int(conn.execute(
        "SELECT COUNT(*) FROM hielo_ventas WHERE COALESCE(anulada,0)=0 "
        "AND COALESCE(estado_entrega,'ENTREGADO')='PROGRAMADO' "
        "AND COALESCE(NULLIF(fecha_entrega_programada,''), fecha) <= ?",
        (f,),
    ).fetchone()[0] or 0)

    bolsas_15 = sum(int(v.get("cantidad") or 0) for v in entregadas_dia if v.get("producto") == "ICE15KG")
    bonos_15 = sum(int(v.get("bonificacion") or 0) for v in entregadas_dia if v.get("producto") == "ICE15KG")
    bolsas_30 = sum(int(v.get("cantidad") or 0) for v in entregadas_dia if v.get("producto") == "ICE3KG")
    bonos_30 = sum(int(v.get("bonificacion") or 0) for v in entregadas_dia if v.get("producto") == "ICE3KG")

    lineas_wa = [
        f"*CIERRE DE CAJA HIELO — {marca}*",
        f"Fecha: {f}",
        "",
        f"• Ventas registradas: {len(activas)} (anuladas: {len(anuladas)})",
        f"• Bolsas 1.5 kg: {bolsas_15}" + (f" (+{bonos_15} bono)" if bonos_15 else ""),
        f"• Bolsas 3 kg: {bolsas_30}" + (f" (+{bonos_30} bono)" if bonos_30 else ""),
    ]
    if entregas_realizadas_dia > 0 or entregas_pendientes_hoy > 0:
        lineas_wa.append(
            f"• Entregas del día: {entregas_realizadas_dia} realizadas / {entregas_pendientes_hoy} pendientes"
        )
    lineas_wa.extend([
        "",
        "*Ingresos cobrados en la fecha:*",
        f"  - Efectivo: S/ {ingresos_medio['EFECTIVO']:.2f}",
        f"  - Yape: S/ {ingresos_medio['YAPE']:.2f}",
        f"  - Plin: S/ {ingresos_medio['PLIN']:.2f}",
        *([f"  - Yape/Plin (hist.): S/ {ingresos_medio['YAPE_PLIN']:.2f}"] if ingresos_medio.get("YAPE_PLIN", 0.0) > 0 else []),
        f"  - Transferencia: S/ {ingresos_medio['TRANSFERENCIA']:.2f}",
        f"• Total vendido (pedidos del día): S/ {vendido_total:.2f}",
        f"• Total cobrado (incl. adelantos/saldos): S/ {cobrado_total:.2f}",
        f"• Por cobrar (CxC): S/ {por_cobrar:.2f}",
        f"• Gastos del día: S/ {gastos_total:.2f}",
    ])
    if reembolsos_total > 0:
        lineas_wa.append(f"• Reembolsos (anuladas): S/ {reembolsos_total:.2f}")
    lineas_wa.extend([
        "",
        f"*Caja neta del día: S/ {caja_neta:.2f}*",
        f"*Efectivo en mano: S/ {efectivo_en_mano:.2f}*",
    ])

    esperado_efectivo = _r2(ingresos_medio.get("EFECTIVO", 0.0) - gastos_medio.get("EFECTIVO", 0.0) - reembolsos_total)
    esperado_yape = _r2(ingresos_medio.get("YAPE", 0.0) - gastos_medio.get("YAPE", 0.0))
    esperado_plin = _r2(ingresos_medio.get("PLIN", 0.0) - gastos_medio.get("PLIN", 0.0))
    esperado_yape_plin = _r2(
        esperado_yape + esperado_plin + ingresos_medio.get("YAPE_PLIN", 0.0) - gastos_medio.get("YAPE_PLIN", 0.0)
    )
    esperado_transferencia = _r2(ingresos_medio.get("TRANSFERENCIA", 0.0) - gastos_medio.get("TRANSFERENCIA", 0.0))

    arqueo_guardado = None
    historial_cierres: List[Dict[str, Any]] = []
    try:
        r_arq = conn.execute(
            "SELECT * FROM cierres_caja_diario WHERE fecha=? ORDER BY id DESC LIMIT 1",
            (f,),
        ).fetchone()
        if r_arq:
            arqueo_guardado = dict(r_arq)
        historial_cierres = rows(conn.execute(
            "SELECT * FROM cierres_caja_diario ORDER BY fecha DESC, id DESC LIMIT 7"
        ))
    except Exception:
        pass

    return {
        "fecha": f,
        "ventas_activas": len(activas),
        "ventas_anuladas": len(anuladas),
        "bolsas_15kg": bolsas_15,
        "bonos_15kg": bonos_15,
        "bolsas_3kg": bolsas_30,
        "bonos_30kg": bonos_30,
        "entregas_realizadas_dia": entregas_realizadas_dia,
        "entregas_pendientes_hoy": entregas_pendientes_hoy,
        "vendido_total": vendido_total,
        "cobrado_total": cobrado_total,
        "por_cobrar": por_cobrar,
        "gastos_total": gastos_total,
        "reembolsos_total": reembolsos_total,
        "caja_neta_dia": caja_neta,
        "efectivo_en_mano": efectivo_en_mano,
        "esperado_efectivo": esperado_efectivo,
        "esperado_yape": esperado_yape,
        "esperado_plin": esperado_plin,
        "esperado_yape_plin": esperado_yape_plin,
        "esperado_transferencia": esperado_transferencia,
        "ingresos_por_medio": ingresos_medio,
        "gastos_por_medio": gastos_medio,
        "arqueo_guardado": arqueo_guardado,
        "historial_cierres": historial_cierres,
        "texto_whatsapp": "\n".join(lineas_wa),
    }


def guardar_arqueo_caja_diario(
    conn,
    fecha_iso: str,
    contado_efectivo: float,
    contado_yape_plin: float,
    contado_transferencia: float,
    observaciones: str = "",
    usuario: str = "",
) -> Dict[str, Any]:
    """Registra el arqueo/cierre físico del día comparando dinero real vs sistema."""
    actual = cierre_caja_diario_hielo(conn, fecha_iso)
    f = actual["fecha"]
    esp_ef = float(actual["esperado_efectivo"])
    esp_yp = float(actual["esperado_yape_plin"])
    esp_tr = float(actual["esperado_transferencia"])

    c_ef = _r2(float(contado_efectivo or 0.0))
    c_yp = _r2(float(contado_yape_plin or 0.0))
    c_tr = _r2(float(contado_transferencia or 0.0))
    dif_ef = _r2(c_ef - esp_ef)
    dif_yp = _r2(c_yp - esp_yp)
    dif_tr = _r2(c_tr - esp_tr)
    dif_tot = _r2(dif_ef + dif_yp + dif_tr)

    if abs(dif_tot) <= 0.01:
        estado = "CUADRADO"
    elif dif_tot > 0.01:
        estado = "SOBRANTE"
    else:
        estado = "FALTANTE"

    conn.execute(
        "INSERT INTO cierres_caja_diario("
        "fecha, esperado_efectivo, esperado_yape_plin, esperado_transferencia, "
        "contado_efectivo, contado_yape_plin, contado_transferencia, "
        "diferencia_efectivo, diferencia_total, estado, observaciones, usuario"
        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            f, esp_ef, esp_yp, esp_tr,
            c_ef, c_yp, c_tr,
            dif_ef, dif_tot, estado, (observaciones or "").strip()[:300], (usuario or "").strip()[:64],
        ),
    )
    return cierre_caja_diario_hielo(conn, f)
