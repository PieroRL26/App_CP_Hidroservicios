"""
sunat_exporter.py - Generador de archivos TXT SUNAT (PLE / SIRE) y Libro Diario PCGE (PLE 5.3)
para Planta Embotelladora de Agua 300 LPH bajo Régimen MYPE Tributario (RMT).

Formatos generados (delimitados por pipes "|"):
  1. PLE 14.1 / SIRE RVIE  - Registro de Ventas e Ingresos Electrónico (35 campos)
  2. PLE 8.1  / SIRE RCE   - Registro de Compras Electrónico (42 campos)
  3. PLE 5.3               - Libro Diario de Formato Simplificado RMT con asientos PCGE (21 campos)
"""
from __future__ import annotations

import calendar
import sqlite3
from datetime import datetime
from typing import Any, Dict, List, Tuple

from database import get_config, rows
from services import depreciacion_periodo, r2


def _fmt_date_pe(iso_date: str) -> str:
    if not iso_date:
        return ""
    try:
        return datetime.strptime(str(iso_date)[:10], "%Y-%m-%d").strftime("%d/%m/%Y")
    except ValueError:
        return str(iso_date)


def _clean_pipe(text: Any) -> str:
    s = str(text or "").replace("|", " ").replace("\n", " ").replace("\r", " ").strip()
    return " ".join(s.split())


def normalize_period(period: str) -> Tuple[str, str]:
    """Convierte '2026-12' o '202612' a ('2026-12', '202612')."""
    p = str(period or "").strip().replace("-", "")
    if len(p) != 6 or not p.isdigit():
        raise ValueError(f"Periodo inválido: '{period}'. Use YYYYMM o YYYY-MM.")
    return f"{p[:4]}-{p[4:6]}", p


def _last_day_iso(period_iso: str) -> str:
    y, m = map(int, period_iso.split("-"))
    last_d = calendar.monthrange(y, m)[1]
    return f"{y:04d}-{m:02d}-{last_d:02d}"


def generar_rvie_ple14_1(conn: sqlite3.Connection, period: str) -> Tuple[str, str, List[Dict[str, Any]]]:
    """Registro de Ventas e Ingresos Electrónico (PLE 14.1 / compatible SIRE RVIE, 35 campos)."""
    period_iso, yyyymm = normalize_period(period)
    cfg = get_config(conn)
    ruc = cfg["ruc"]

    ventas = rows(
        conn.execute(
            "SELECT v.*, c.doc_tipo AS cli_doc_tipo, c.doc_num AS cli_doc_num, c.nombre AS cli_nombre "
            "FROM ventas v JOIN clientes c ON c.id = v.cliente_id "
            "WHERE substr(v.fecha, 1, 7) = ? AND COALESCE(v.periodo_contable, 'OPERATIVO') = 'OPERATIVO' "
            "ORDER BY v.fecha ASC, v.id ASC",
            (period_iso,),
        )
    )

    lines: List[str] = []
    preview: List[Dict[str, Any]] = []
    for idx, r in enumerate(ventas, start=1):
        cuo = f"V{yyyymm}{r['id']:06d}"
        corr = f"M{idx:05d}"
        f_emi = _fmt_date_pe(r["fecha"])
        num_str = f"{int(r['numero']):08d}"
        base = float(r["base"] or 0)
        igv = float(r["igv"] or 0)
        tot = float(r["total"] or 0)
        cli_doc_tipo = r["cli_doc_tipo"] or "0"
        cli_doc_num = (r["cli_doc_num"] or "").strip() or "-"
        medio_ind = "1" if r["medio_pago"] in ("TRANSFERENCIA", "YAPE_PLIN") else ""

        fields = [
            f"{yyyymm}00",                          # 1. Periodo
            cuo,                                    # 2. CUO
            corr,                                   # 3. Correlativo asiento
            f_emi,                                  # 4. Fecha emisión
            f_emi,                                  # 5. Fecha vencimiento
            r["tipo_doc"],                          # 6. Tipo comprobante (01/03)
            r["serie"],                             # 7. Serie
            num_str,                                # 8. Número
            "",                                     # 9. Número final
            cli_doc_tipo,                           # 10. Tipo doc identidad cliente
            cli_doc_num,                            # 11. Nro doc cliente
            _clean_pipe(r["cli_nombre"])[:100],     # 12. Razón Social / Nombre
            "0.00",                                 # 13. Valor facturado exportación
            f"{base:.2f}",                          # 14. Base Imponible Gravada
            "0.00",                                 # 15. Descuento Base
            f"{igv:.2f}",                           # 16. IGV
            "0.00",                                 # 17. Descuento IGV
            "0.00",                                 # 18. Exonerada
            "0.00",                                 # 19. Inafecta
            "0.00",                                 # 20. ISC
            "0.00",                                 # 21. Base IVAP
            "0.00",                                 # 22. IVAP
            "0.00",                                 # 23. ICBPER
            "0.00",                                 # 24. Otros tributos
            f"{tot:.2f}",                           # 25. Importe Total
            "PEN",                                  # 26. Moneda
            "1.000",                                # 27. Tipo de Cambio
            "", "", "", "",                         # 28-31. Doc modificado
            "",                                     # 32. Contrato colaboración
            "",                                     # 33. Error tipo 1
            medio_ind,                              # 34. Indicador medio de pago
            "1",                                    # 35. Estado oportunidad (1 = emitido en periodo)
        ]
        lines.append("|".join(fields) + "|")
        preview.append(
            {
                "cuo": cuo,
                "fecha": f_emi,
                "tipo": r["tipo_doc"],
                "serie_numero": f"{r['serie']}-{num_str}",
                "cliente_doc": cli_doc_num,
                "cliente": r["cli_nombre"],
                "base": r2(base),
                "igv": r2(igv),
                "total": r2(tot),
            }
        )

    ind_info = "1" if lines else "0"
    filename = f"LE{ruc}{yyyymm}00140100001{ind_info}11.txt"
    content = "\r\n".join(lines) + ("\r\n" if lines else "")
    return filename, content, preview


def generar_rce_ple8_1(conn: sqlite3.Connection, period: str) -> Tuple[str, str, List[Dict[str, Any]]]:
    """
    Registro de Compras Electrónico (PLE 8.1 / compatible SIRE RCE, 42 campos).
    Incluye Facturas 01, Boletas 03, Servicios Públicos 14 y FV 1683 (mapeado a tipo 00).
    """
    period_iso, yyyymm = normalize_period(period)
    cfg = get_config(conn)
    ruc = cfg["ruc"]

    compras = rows(
        conn.execute(
            "SELECT * FROM compras WHERE substr(fecha, 1, 7) = ? "
            "AND COALESCE(periodo_contable, 'OPERATIVO') = 'OPERATIVO' "
            "AND tipo_doc IN ('01', '03', '14', '1683') ORDER BY fecha ASC, id ASC",
            (period_iso,),
        )
    )

    lines: List[str] = []
    preview: List[Dict[str, Any]] = []
    for idx, r in enumerate(compras, start=1):
        cuo = f"C{yyyymm}{r['id']:06d}"
        corr = f"M{idx:05d}"
        f_emi = _fmt_date_pe(r["fecha"])
        tcomp_sunat = "00" if r["tipo_doc"] == "1683" else r["tipo_doc"]
        tiene_cf = float(r["credito_fiscal"] or 0) > 0

        if tiene_cf:
            base_grav = float(r["base"] or 0)
            igv_grav = float(r["credito_fiscal"] or 0)
            val_no_grav = 0.0
            estado = "1"
        else:
            base_grav = 0.0
            igv_grav = 0.0
            val_no_grav = float(r["total"] or 0)
            estado = "0"

        if r["grupo"] == "ACTIVO":
            clasif = "2"
        elif r["grupo"] in ("COGS", "INVENTARIO"):
            clasif = "1"
        else:
            clasif = "5"

        tc_val = f"{float(r['tipo_cambio'] or 1):.3f}"
        medio_ind = "1" if r["bancarizado"] else ""
        serie = _clean_pipe(r["serie"] or ("1683" if r["tipo_doc"] == "1683" else "0001"))[:20]
        numero = _clean_pipe(r["numero"] or r["constancia"] or f"{r['id']:06d}")[:20]
        prov_doc_tipo = r["prov_doc_tipo"] or "6"
        prov_doc_num = (r["prov_doc_num"] or "").strip() or "-"

        fields = [
            f"{yyyymm}00",                              # 1. Periodo
            cuo,                                        # 2. CUO
            corr,                                       # 3. Correlativo
            f_emi,                                      # 4. Fecha emisión
            f_emi,                                      # 5. Fecha vencimiento
            tcomp_sunat,                                # 6. Tipo comprobante
            serie,                                      # 7. Serie
            "",                                         # 8. Año DUA/DSI
            numero,                                     # 9. Número
            "",                                         # 10. Número final
            prov_doc_tipo,                              # 11. Tipo doc proveedor
            prov_doc_num,                               # 12. Nro doc proveedor
            _clean_pipe(r["prov_nombre"] or "PROVEEDOR")[:100],  # 13. Razón social
            f"{base_grav:.2f}",                         # 14. Base Gravada destino Gravado
            f"{igv_grav:.2f}",                          # 15. IGV Gravado destino Gravado
            "0.00", "0.00",                             # 16-17. Base/IGV Mixto
            "0.00", "0.00",                             # 18-19. Base/IGV No Gravado
            f"{val_no_grav:.2f}",                       # 20. Adquisiciones no gravadas
            "0.00",                                     # 21. ISC
            "0.00",                                     # 22. ICBPER
            "0.00",                                     # 23. Otros tributos
            f"{float(r['total'] or 0):.2f}",             # 24. Importe Total
            r["moneda"] or "PEN",                       # 25. Moneda
            tc_val,                                     # 26. Tipo Cambio
            "", "", "", "", "",                         # 27-31. Doc mod
            "", "",                                     # 32-33. Detracción
            "",                                         # 34. Marca retención
            clasif,                                     # 35. Clasificación Tabla 30
            "",                                         # 36. Contrato colaboración
            "", "", "", "",                             # 37-40. Errores
            medio_ind,                                  # 41. Indicador medio pago
            estado,                                     # 42. Estado oportunidad
        ]
        lines.append("|".join(fields) + "|")
        preview.append(
            {
                "cuo": cuo,
                "fecha": f_emi,
                "tipo": r["tipo_doc"],
                "serie_numero": f"{serie}-{numero}",
                "proveedor_doc": prov_doc_num,
                "proveedor": r["prov_nombre"] or "",
                "base_gravada": r2(base_grav),
                "igv_credito": r2(igv_grav),
                "no_gravado": r2(val_no_grav),
                "total": r2(r["total"] or 0),
                "credito_valido": tiene_cf,
            }
        )

    ind_info = "1" if lines else "0"
    filename = f"LE{ruc}{yyyymm}00080100001{ind_info}11.txt"
    content = "\r\n".join(lines) + ("\r\n" if lines else "")
    return filename, content, preview


def generar_asientos_pcge(conn: sqlite3.Connection, period: str) -> List[Dict[str, Any]]:
    """Genera asientos contables cuadrados (Debe = Haber) según el PCGE para el periodo."""
    period_iso, yyyymm = normalize_period(period)
    entries: List[Dict[str, Any]] = []
    seq = 1

    def add_entry(
        cuo: str,
        fecha_iso: str,
        glosa: str,
        cuenta: str,
        debe: float,
        haber: float,
        tipo_doc: str = "",
        serie: str = "",
        numero: str = "",
        doc_tercero: str = "",
        libro: str = "",
        doc_tipo_tercero: str = "",
    ) -> None:
        nonlocal seq
        d_val, h_val = r2(debe), r2(haber)
        if d_val == 0 and h_val == 0:
            return
        doc_num = (doc_tercero or "").strip()
        tipo_ter = doc_tipo_tercero or (
            "6" if len(doc_num) == 11 else ("1" if len(doc_num) == 8 else ("0" if doc_num else ""))
        )
        entries.append(
            {
                "periodo_ple": f"{yyyymm}00",
                "cuo": cuo,
                "correlativo": f"M{seq:05d}",
                "cuenta": cuenta,
                "fecha": _fmt_date_pe(fecha_iso),
                "glosa": _clean_pipe(glosa)[:200],
                "debe": d_val,
                "haber": h_val,
                "tipo_doc": tipo_doc,
                "serie": _clean_pipe(serie)[:20],
                "numero": _clean_pipe(numero)[:20],
                "doc_tipo_tercero": tipo_ter,
                "doc_tercero": doc_num,
                "libro": libro,
            }
        )
        seq += 1

    # 1. Aportes de capital
    for k in rows(conn.execute("SELECT * FROM capital WHERE substr(fecha,1,7)=? ORDER BY fecha, id", (period_iso,))):
        cuo = f"K{yyyymm}{k['id']:06d}"
        glosa = f"Aporte de capital: {k['concepto'] or 'Socio(s)'}"
        add_entry(cuo, k["fecha"], glosa, "1041", k["monto"], 0, "00", "CAP", str(k["id"]))
        add_entry(cuo, k["fecha"], glosa, "5011", 0, k["monto"], "00", "CAP", str(k["id"]))

    # 2. Ventas + costo de ventas + cobranzas reales por fecha de cobro
    ventas = rows(
        conn.execute(
            "SELECT v.*, c.doc_tipo AS cli_doc_tipo, c.doc_num AS cli_doc FROM ventas v JOIN clientes c ON c.id=v.cliente_id "
            "WHERE substr(v.fecha,1,7)=? AND COALESCE(v.periodo_contable,'OPERATIVO')='OPERATIVO' ORDER BY v.fecha, v.id",
            (period_iso,),
        )
    )
    for v in ventas:
        cuo = f"V{yyyymm}{v['id']:06d}"
        num_str = f"{int(v['numero']):08d}"
        glosa = f"Venta {v['serie']}-{num_str}"
        cli_doc_t = v["cli_doc_tipo"] or ""
        add_entry(cuo, v["fecha"], glosa, "1212", v["total"], 0, v["tipo_doc"], v["serie"], num_str, v["cli_doc"] or "", "140100", cli_doc_t)
        add_entry(cuo, v["fecha"], glosa, "40111", 0, v["igv"], v["tipo_doc"], v["serie"], num_str, v["cli_doc"] or "", "140100", cli_doc_t)
        add_entry(cuo, v["fecha"], glosa, "7022", 0, v["base"], v["tipo_doc"], v["serie"], num_str, v["cli_doc"] or "", "140100", cli_doc_t)

        if (v["costo_total"] or 0) > 0:
            cuo_cv = f"CV{yyyymm}{v['id']:05d}"
            glosa_cv = f"Costo de ventas {v['serie']}-{num_str}"
            add_entry(cuo_cv, v["fecha"], glosa_cv, "6922", v["costo_total"], 0, v["tipo_doc"], v["serie"], num_str)
            add_entry(cuo_cv, v["fecha"], glosa_cv, "2111", 0, v["costo_total"], v["tipo_doc"], v["serie"], num_str)

    cobros_mes = rows(
        conn.execute(
            "SELECT cb.*, v.tipo_doc, v.serie, v.numero FROM cobros cb "
            "JOIN ventas v ON v.id=cb.venta_id "
            "WHERE substr(cb.fecha,1,7)=? AND COALESCE(v.periodo_contable,'OPERATIVO')='OPERATIVO' ORDER BY cb.fecha, cb.id",
            (period_iso,),
        )
    )
    for cb in cobros_mes:
        cuo_cb = f"CB{yyyymm}{cb['id']:05d}"
        num_str = f"{int(cb['numero']):08d}"
        cta_caja = "1011" if cb["medio"] == "EFECTIVO" else "1041"
        glosa_cb = f"Cobranza {cb['serie']}-{num_str} ({cb['medio']})"
        add_entry(cuo_cb, cb["fecha"], glosa_cb, cta_caja, cb["monto"], 0, cb["tipo_doc"], cb["serie"], num_str)
        add_entry(cuo_cb, cb["fecha"], glosa_cb, "1212", 0, cb["monto"], cb["tipo_doc"], cb["serie"], num_str)

    # 3. Compras / gastos / activos
    compras = rows(conn.execute(
        "SELECT * FROM compras WHERE substr(fecha,1,7)=? AND COALESCE(periodo_contable,'OPERATIVO')='OPERATIVO' ORDER BY fecha, id",
        (period_iso,),
    ))
    for c in compras:
        cuo = f"C{yyyymm}{c['id']:06d}"
        serie = c["serie"] or c["tipo_doc"]
        numero = c["numero"] or c["constancia"] or str(c["id"])
        glosa = f"{c['categoria']} - {c['prov_nombre'] or c['descripcion'] or ''}"
        cta_gasto = c["cuenta_pcge"] or "6599"
        cta_pasivo = "424" if c["tipo_doc"] == "02" else ("4111" if c["tipo_doc"] == "PLA" else "4212")
        libro = "080100" if c["tipo_doc"] in ("01", "03", "14", "1683") else ""
        tcomp_ple = "00" if c["tipo_doc"] in ("1683", "PLA", "TAS", "BCO", "00") else c["tipo_doc"]
        prov_doc_t = c["prov_doc_tipo"] or ""

        add_entry(cuo, c["fecha"], glosa, cta_gasto, c["costo_contable"], 0, tcomp_ple, serie, numero, c["prov_doc_num"] or "", libro, prov_doc_t)
        if (c["credito_fiscal"] or 0) > 0:
            add_entry(cuo, c["fecha"], glosa, "40111", c["credito_fiscal"], 0, tcomp_ple, serie, numero, c["prov_doc_num"] or "", libro, prov_doc_t)
        if (c["retencion"] or 0) > 0:
            add_entry(cuo, c["fecha"], glosa, "40172", 0, c["retencion"], tcomp_ple, serie, numero, c["prov_doc_num"] or "", "", prov_doc_t)
        neto_pagar = r2(c["total"] - (c["retencion"] or 0))
        add_entry(cuo, c["fecha"], glosa, cta_pasivo, 0, neto_pagar, tcomp_ple, serie, numero, c["prov_doc_num"] or "", libro, prov_doc_t)

        # Pago de la operación
        cuo_pg = f"PG{yyyymm}{c['id']:05d}"
        cta_caja = "1011" if c["medio_pago"] == "EFECTIVO" else "1041"
        glosa_pg = f"Pago {serie}-{numero} ({c['medio_pago']})"
        add_entry(cuo_pg, c["fecha"], glosa_pg, cta_pasivo, neto_pagar, 0, tcomp_ple, serie, numero)
        add_entry(cuo_pg, c["fecha"], glosa_pg, cta_caja, 0, neto_pagar, tcomp_ple, serie, numero)

    # 4. Depreciación mensual de activos fijos
    depr_mes = depreciacion_periodo(conn, yyyymm)
    if depr_mes > 0:
        cuo_dep = f"D{yyyymm}000001"
        f_fin = _last_day_iso(period_iso)
        glosa_dep = f"Depreciación tributaria activos fijos {period_iso} (10% anual)"
        add_entry(cuo_dep, f_fin, glosa_dep, "6841", depr_mes, 0, "00", "DEP", yyyymm)
        add_entry(cuo_dep, f_fin, glosa_dep, "3952", 0, depr_mes, "00", "DEP", yyyymm)

    return entries


def generar_diario_ple5_3(conn: sqlite3.Connection, period: str) -> Tuple[str, str, List[Dict[str, Any]]]:
    """Libro Diario de Formato Simplificado (PLE 5.3 para Régimen MYPE Tributario, 21 campos)."""
    _, yyyymm = normalize_period(period)
    cfg = get_config(conn)
    ruc = cfg["ruc"]
    entries = generar_asientos_pcge(conn, period)

    lines: List[str] = []
    for e in entries:
        fields = [
            e["periodo_ple"],       # 1. Periodo
            e["cuo"],               # 2. CUO
            e["correlativo"],       # 3. Correlativo asiento
            e["cuenta"],            # 4. Código cuenta PCGE
            "",                     # 5. Unidad de operación
            "",                     # 6. Centro de costo
            "PEN",                  # 7. Moneda
            e.get("doc_tipo_tercero", ""),    # 8. Tipo doc tercero
            e["doc_tercero"],       # 9. Nro doc tercero
            e["tipo_doc"] or "00",  # 10. Tipo comprobante
            e["serie"],             # 11. Serie
            e["numero"] or "0",     # 12. Número
            e["fecha"],             # 13. Fecha contable
            e["fecha"],             # 14. Fecha vencimiento
            e["fecha"],             # 15. Fecha operación
            e["glosa"],             # 16. Glosa
            "",                     # 17. Glosa referencial
            f"{e['debe']:.2f}",     # 18. Debe
            f"{e['haber']:.2f}",    # 19. Haber
            e["libro"],             # 20. Dato estructurado (libro origen)
            "1",                    # 21. Estado oportunidad
        ]
        lines.append("|".join(fields) + "|")

    ind_info = "1" if lines else "0"
    filename = f"LE{ruc}{yyyymm}00050300001{ind_info}11.txt"
    content = "\r\n".join(lines) + ("\r\n" if lines else "")
    return filename, content, entries
