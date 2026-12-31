"""
excel_exporter.py - Exportador integral a Excel (.xlsx) con 6 pestañas conectadas
mediante fórmulas dinámicas de Excel, formato contable peruano (S/) y trazabilidad operativa.

Replica y amplía el modelo "Control_Financiero_Planta_Agua_RMT.xlsx":
  1. 1_INVERSION_Y_ACTIVOS     (Capital, Activos Fijos RYO, Depreciación, Tarifario)
  2. 2_REGISTRO_VENTAS         (Ventas con Base/IGV/Total por fórmula + CxC)
  3. 3_REGISTRO_COMPRAS_GASTOS (Compras, 01/03/02/1683, Bancarización, Crédito Fiscal)
  4. 4_LIQUIDACION_SUNAT_RMT   (Cadena F.621 Ene-Dic con SUMIFS y arrastre Saldo a Favor + Anual RMT)
  5. 5_ESTADO_RESULTADOS_FLUJO (P&L Devengado vs Flujo de Caja Real mensual/anual)
  6. 6_PRODUCCION_Y_CALIDAD    (Lotes 300 LPH, Balance Hídrico, Mermas y Calidad)
"""
from __future__ import annotations

import io
import sqlite3
from datetime import date, datetime
from typing import Any, List, Optional

import openpyxl
import pandas as pd
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from database import cfg_float, get_config, rows
from models import PRODUCTOS
from services import activos_listado, lotes_listado, tarifas

NAVY_FILL = PatternFill("solid", fgColor="0F2942")
TEAL_FILL = PatternFill("solid", fgColor="0E7490")
SUBHEADER_FILL = PatternFill("solid", fgColor="E0F2FE")
ZEBRA_FILL = PatternFill("solid", fgColor="F8FAFC")
TOTAL_FILL = PatternFill("solid", fgColor="ECFEFF")
WARN_FILL = PatternFill("solid", fgColor="FEE2E2")
OK_FILL = PatternFill("solid", fgColor="DCFCE7")

TITLE_FONT = Font(name="Calibri", size=13, bold=True, color="0F2942")
SUB_FONT = Font(name="Calibri", size=10, italic=True, color="475569")
HEADER_FONT = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
SECTION_FONT = Font(name="Calibri", size=11, bold=True, color="0E7490")
BOLD_FONT = Font(name="Calibri", size=10, bold=True, color="0F172A")
REG_FONT = Font(name="Calibri", size=10, color="1E293B")
WARN_FONT = Font(name="Calibri", size=10, bold=True, color="B91C1C")
OK_FONT = Font(name="Calibri", size=10, bold=True, color="15803D")

THIN_BORDER = Border(
    left=Side(style="thin", color="CBD5E1"),
    right=Side(style="thin", color="CBD5E1"),
    top=Side(style="thin", color="CBD5E1"),
    bottom=Side(style="thin", color="CBD5E1"),
)
TOTAL_BORDER = Border(
    top=Side(style="thin", color="0F2942"),
    bottom=Side(style="double", color="0F2942"),
    left=Side(style="thin", color="CBD5E1"),
    right=Side(style="thin", color="CBD5E1"),
)

FMT_SOLES = '"S/ "#,##0.00'
FMT_PCT = "0.00%"
FMT_INT = "#,##0"
FMT_DEC = "#,##0.00"
FMT_DATE = "yyyy-mm-dd"

MESES_ES = [
    "Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio",
    "Julio", "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre",
]


def _banner(ws: Any, title: str, subtitle: str, max_col: int) -> None:
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=max_col)
    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=max_col)
    c1 = ws.cell(1, 1, title)
    c1.font = TITLE_FONT
    c1.fill = SUBHEADER_FILL
    c1.alignment = Alignment(horizontal="left", vertical="center", indent=1)
    c2 = ws.cell(2, 1, subtitle)
    c2.font = SUB_FONT
    c2.alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws.row_dimensions[1].height = 24
    ws.row_dimensions[2].height = 18


def _headers(ws: Any, row_idx: int, headers: List[str], fill: PatternFill = NAVY_FILL) -> None:
    ws.row_dimensions[row_idx].height = 22
    for idx, text in enumerate(headers, start=1):
        cell = ws.cell(row_idx, idx, text)
        cell.font = HEADER_FONT
        cell.fill = fill
        cell.border = THIN_BORDER
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)


def _autofit(ws: Any, min_w: int = 11, max_w: int = 42) -> None:
    for col in ws.columns:
        col_letter = get_column_letter(col[0].column)
        max_len = min_w
        for cell in col:
            if cell.row <= 2:
                continue
            val = str(cell.value or "")
            if val.startswith("="):
                val = "S/ 99,999.99"
            max_len = max(max_len, min(len(val) + 3, max_w))
        ws.column_dimensions[col_letter].width = max_len


def _excel_date(iso_str: Optional[str]) -> Any:
    if not iso_str:
        return None
    try:
        return datetime.strptime(str(iso_str)[:10], "%Y-%m-%d").date()
    except ValueError:
        return str(iso_str)


def _xls_safe(val):
    """Mitiga Excel Formula Injection en texto proveniente de usuarios."""
    if isinstance(val, str) and val.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + val
    return val


def export_erp_workbook(conn: sqlite3.Connection, anio: Optional[int] = None) -> bytes:
    """Genera el libro Excel completo con 6 pestañas interconectadas por fórmulas."""
    cfg = get_config(conn)
    anio = anio or date.today().year
    uit = cfg_float(cfg, "uit") or 5500.0

    wb = openpyxl.Workbook()
    ws_inv = wb.active
    ws_inv.title = "1_INVERSION_Y_ACTIVOS"
    ws_ven = wb.create_sheet("2_REGISTRO_VENTAS")
    ws_com = wb.create_sheet("3_REGISTRO_COMPRAS_GASTOS")
    ws_liq = wb.create_sheet("4_LIQUIDACION_SUNAT_RMT")
    ws_res = wb.create_sheet("5_ESTADO_RESULTADOS_FLUJO")
    ws_prd = wb.create_sheet("6_PRODUCCION_Y_CALIDAD")

    subtitle = f"{cfg['razon_social']} | RUC {cfg['ruc']} | Planta {cfg['capacidad_lph']} LPH | Ejercicio {anio}"

    # =========================================================================
    # PESTAÑA 1: INVERSIÓN, ACTIVOS FIJOS Y TARIFARIO
    # =========================================================================
    _banner(ws_inv, "1. INVERSIÓN, CAPITAL SOCIAL, ACTIVOS FIJOS Y TARIFARIO", subtitle, 10)
    ws_inv.cell(4, 1, "SECCIÓN 1: APORTE DE CAPITAL INICIAL").font = SECTION_FONT
    _headers(ws_inv, 5, ["Fecha", "Concepto / Socio(s)", "Medio de Pago", "N° Operación", "Monto (S/)"], TEAL_FILL)
    caps = rows(conn.execute("SELECT * FROM capital ORDER BY fecha, id"))
    r = 6
    if not caps:
        caps = [{"fecha": f"{anio}-01-01", "concepto": "Sin aportes registrados", "medio": "-", "nro_operacion": "-", "monto": 0.0}]
    for cap in caps:
        ws_inv.cell(r, 1, _excel_date(cap["fecha"])).number_format = FMT_DATE
        ws_inv.cell(r, 2, _xls_safe(cap["concepto"] or ""))
        ws_inv.cell(r, 3, _xls_safe(cap["medio"] or ""))
        ws_inv.cell(r, 4, _xls_safe(cap["nro_operacion"] or ""))
        c_m = ws_inv.cell(r, 5, float(cap["monto"] or 0))
        c_m.number_format = FMT_SOLES
        for c in range(1, 6):
            ws_inv.cell(r, c).border = THIN_BORDER
            ws_inv.cell(r, c).font = REG_FONT
        r += 1
    cap_total_row = r
    ws_inv.cell(cap_total_row, 1, "TOTAL CAPITAL APORTADO").font = BOLD_FONT
    ws_inv.merge_cells(start_row=cap_total_row, start_column=1, end_row=cap_total_row, end_column=4)
    c_cap_tot = ws_inv.cell(cap_total_row, 5, f"=SUM(E6:E{cap_total_row - 1})")
    c_cap_tot.number_format = FMT_SOLES
    for c in range(1, 6):
        ws_inv.cell(cap_total_row, c).fill = TOTAL_FILL
        ws_inv.cell(cap_total_row, c).border = TOTAL_BORDER
        ws_inv.cell(cap_total_row, c).font = BOLD_FONT

    # Sección 2: Activos Fijos
    af_sec_row = cap_total_row + 2
    ws_inv.cell(af_sec_row, 1, "SECCIÓN 2: ACTIVO FIJO Y DEPRECIACIÓN TRIBUTARIA (10% ANUAL)").font = SECTION_FONT
    af_hdr_row = af_sec_row + 1
    _headers(
        ws_inv,
        af_hdr_row,
        [
            "Código", "Nombre del Activo / Equipo", "Categoría", "Fecha Adq.",
            "Cant.", "Total inc. IGV (S/)", "Base Imponible (S/)", "IGV Crédito (S/)",
            "Tasa Depr. Anual", "Depr. Mensual (S/)",
        ],
    )
    activos = activos_listado(conn)
    af_start = af_hdr_row + 1
    r = af_start
    for a in activos:
        ws_inv.cell(r, 1, _xls_safe(a["codigo"]))
        ws_inv.cell(r, 2, _xls_safe(a["nombre"]))
        ws_inv.cell(r, 3, _xls_safe(a["categoria_nombre"]))
        c_d = ws_inv.cell(r, 4, _excel_date(a["fecha_adquisicion"]))
        c_d.number_format = FMT_DATE
        c_q = ws_inv.cell(r, 5, int(a["cantidad"] or 1))
        c_q.number_format = FMT_INT
        c_tot = ws_inv.cell(r, 6, float(a["valor_total"] or 0))
        c_tot.number_format = FMT_SOLES
        if float(a["igv"] or 0) > 0:
            ws_inv.cell(r, 7, f"=ROUND(F{r}/1.18, 2)").number_format = FMT_SOLES
            ws_inv.cell(r, 8, f"=ROUND(F{r}-G{r}, 2)").number_format = FMT_SOLES
        else:
            ws_inv.cell(r, 7, float(a["base"] or 0)).number_format = FMT_SOLES
            ws_inv.cell(r, 8, 0.0).number_format = FMT_SOLES
        c_td = ws_inv.cell(r, 9, float(a["tasa_depr"] or 0) if a["depreciable"] else 0.0)
        c_td.number_format = FMT_PCT
        ws_inv.cell(r, 10, f"=ROUND((G{r}*I{r})/12, 2)").number_format = FMT_SOLES
        for c in range(1, 11):
            ws_inv.cell(r, c).border = THIN_BORDER
            ws_inv.cell(r, c).font = REG_FONT
            if (r - af_start) % 2 == 1:
                ws_inv.cell(r, c).fill = ZEBRA_FILL
        r += 1
    af_end = max(af_start, r - 1)
    af_tot_row = af_end + 1
    ws_inv.cell(af_tot_row, 1, "TOTAL ACTIVOS FIJOS").font = BOLD_FONT
    ws_inv.merge_cells(start_row=af_tot_row, start_column=1, end_row=af_tot_row, end_column=5)
    for col_idx, col_l in [(6, "F"), (7, "G"), (8, "H"), (10, "J")]:
        c_sum = ws_inv.cell(af_tot_row, col_idx, f"=SUM({col_l}{af_start}:{col_l}{af_end})")
        c_sum.number_format = FMT_SOLES
    for c in range(1, 11):
        ws_inv.cell(af_tot_row, c).fill = TOTAL_FILL
        ws_inv.cell(af_tot_row, c).border = TOTAL_BORDER
        ws_inv.cell(af_tot_row, c).font = BOLD_FONT

    # Sección 3: Tarifario escalonado
    tar_sec_row = af_tot_row + 2
    ws_inv.cell(tar_sec_row, 1, "SECCIÓN 3: LISTA DE PRECIOS ESCALONADA (CON IGV 18%)").font = SECTION_FONT
    _headers(ws_inv, tar_sec_row + 1, ["Código", "Presentación", "Cant. Mínima", "Cant. Máxima", "Precio Unit. (S/)"], TEAL_FILL)
    r = tar_sec_row + 2
    for t in tarifas(conn):
        ws_inv.cell(r, 1, t["producto"])
        ws_inv.cell(r, 2, PRODUCTOS.get(t["producto"], {}).get("nombre", t["producto"]))
        ws_inv.cell(r, 3, int(t["min_qty"])).number_format = FMT_INT
        ws_inv.cell(r, 4, int(t["max_qty"]) if t["max_qty"] else "(sin límite)")
        ws_inv.cell(r, 5, float(t["precio"])).number_format = FMT_SOLES
        for c in range(1, 6):
            ws_inv.cell(r, c).border = THIN_BORDER
            ws_inv.cell(r, c).font = REG_FONT
        r += 1

    # =========================================================================
    # PESTAÑA 2: REGISTRO DE VENTAS
    # =========================================================================
    _banner(ws_ven, "2. REGISTRO DE VENTAS E INGRESOS (DESGLOSE AUTOMÁTICO IGV 18%)", subtitle, 11)
    _headers(
        ws_ven,
        4,
        [
            "ID", "Fecha", "Tipo", "Comprobante", "Doc. Cliente", "Razón Social / Nombre",
            "Zona", "Base Imponible (S/)", "IGV 18% (S/)", "Total inc. IGV (S/)", "Pagado (S/)",
        ],
    )
    ventas = rows(
        conn.execute(
            "SELECT v.*, c.nombre AS cliente, c.doc_num, c.zona FROM ventas v "
            "JOIN clientes c ON c.id=v.cliente_id ORDER BY v.fecha, v.id"
        )
    )
    v_start = 5
    r = v_start
    if not ventas:
        ws_ven.cell(r, 1, 0)
        ws_ven.cell(r, 2, _excel_date(f"{anio}-01-01")).number_format = FMT_DATE
        ws_ven.cell(r, 6, "Sin ventas registradas")
        ws_ven.cell(r, 8, "=ROUND(J5/1.18,2)").number_format = FMT_SOLES
        ws_ven.cell(r, 9, "=ROUND(J5-H5,2)").number_format = FMT_SOLES
        ws_ven.cell(r, 10, 0.0).number_format = FMT_SOLES
        ws_ven.cell(r, 11, 0.0).number_format = FMT_SOLES
        r += 1
    else:
        for v in ventas:
            ws_ven.cell(r, 1, v["id"]).number_format = FMT_INT
            ws_ven.cell(r, 2, _excel_date(v["fecha"])).number_format = FMT_DATE
            ws_ven.cell(r, 3, v["tipo_doc"])
            ws_ven.cell(r, 4, f"{v['serie']}-{int(v['numero']):08d}")
            ws_ven.cell(r, 5, _xls_safe(v["doc_num"] or "-"))
            ws_ven.cell(r, 6, _xls_safe(v["cliente"]))
            ws_ven.cell(r, 7, _xls_safe(v["zona"] or "General"))
            ws_ven.cell(r, 8, f"=ROUND(J{r}/1.18, 2)").number_format = FMT_SOLES
            ws_ven.cell(r, 9, f"=ROUND(J{r}-H{r}, 2)").number_format = FMT_SOLES
            ws_ven.cell(r, 10, float(v["total"] or 0)).number_format = FMT_SOLES
            ws_ven.cell(r, 11, float(v["pagado"] or 0)).number_format = FMT_SOLES
            for c in range(1, 12):
                ws_ven.cell(r, c).border = THIN_BORDER
                ws_ven.cell(r, c).font = REG_FONT
                if (r - v_start) % 2 == 1:
                    ws_ven.cell(r, c).fill = ZEBRA_FILL
            r += 1
    v_end = r - 1
    v_tot = v_end + 1
    ws_ven.cell(v_tot, 1, "TOTAL VENTAS")
    ws_ven.merge_cells(start_row=v_tot, start_column=1, end_row=v_tot, end_column=7)
    for col_idx, col_l in [(8, "H"), (9, "I"), (10, "J"), (11, "K")]:
        ws_ven.cell(v_tot, col_idx, f"=SUM({col_l}{v_start}:{col_l}{v_end})").number_format = FMT_SOLES
    for c in range(1, 12):
        ws_ven.cell(v_tot, c).fill = TOTAL_FILL
        ws_ven.cell(v_tot, c).border = TOTAL_BORDER
        ws_ven.cell(v_tot, c).font = BOLD_FONT
    ws_ven.freeze_panes = "A5"

    # =========================================================================
    # PESTAÑA 3: REGISTRO DE COMPRAS Y GASTOS
    # =========================================================================
    _banner(ws_com, "3. REGISTRO DE COMPRAS, GASTOS Y BANCARIZACIÓN (LEY 28194)", subtitle, 13)
    _headers(
        ws_com,
        4,
        [
            "ID", "Fecha", "Tipo", "Comprobante", "Proveedor", "Categoría", "Grupo",
            "Medio Pago", "Base (S/)", "IGV Crédito (S/)", "Costo Contable (S/)",
            "Total Pagado (S/)", "Tratamiento Renta",
        ],
    )
    compras = rows(conn.execute("SELECT * FROM compras ORDER BY fecha, id"))
    c_start = 5
    r = c_start
    if not compras:
        ws_com.cell(r, 1, 0)
        ws_com.cell(r, 2, _excel_date(f"{anio}-01-01")).number_format = FMT_DATE
        ws_com.cell(r, 6, "Sin compras")
        for col_idx in (9, 10, 11, 12):
            ws_com.cell(r, col_idx, 0.0).number_format = FMT_SOLES
        r += 1
    else:
        for cp in compras:
            ws_com.cell(r, 1, cp["id"]).number_format = FMT_INT
            ws_com.cell(r, 2, _excel_date(cp["fecha"])).number_format = FMT_DATE
            ws_com.cell(r, 3, cp["tipo_doc"])
            ws_com.cell(r, 4, f"{cp['serie'] or ''}-{cp['numero'] or cp['constancia'] or ''}".strip("-"))
            ws_com.cell(r, 5, cp["prov_nombre"] or "")
            ws_com.cell(r, 6, cp["categoria"])
            ws_com.cell(r, 7, cp["grupo"] or "")
            ws_com.cell(r, 8, cp["medio_pago"] or "")
            ws_com.cell(r, 9, float(cp["base"] or 0)).number_format = FMT_SOLES
            ws_com.cell(r, 10, float(cp["credito_fiscal"] or 0)).number_format = FMT_SOLES
            ws_com.cell(r, 11, float(cp["costo_contable"] or 0)).number_format = FMT_SOLES
            ws_com.cell(r, 12, float(cp["total"] or 0)).number_format = FMT_SOLES
            ws_com.cell(r, 13, cp["tratamiento_renta"] or "")
            for c in range(1, 14):
                ws_com.cell(r, c).border = THIN_BORDER
                ws_com.cell(r, c).font = WARN_FONT if cp["tratamiento_renta"] == "NO_DEDUCIBLE" else REG_FONT
                if cp["tratamiento_renta"] == "NO_DEDUCIBLE":
                    ws_com.cell(r, c).fill = WARN_FILL
                elif (r - c_start) % 2 == 1:
                    ws_com.cell(r, c).fill = ZEBRA_FILL
            r += 1
    c_end = r - 1
    c_tot = c_end + 1
    ws_com.cell(c_tot, 1, "TOTAL COMPRAS Y GASTOS")
    ws_com.merge_cells(start_row=c_tot, start_column=1, end_row=c_tot, end_column=8)
    for col_idx, col_l in [(9, "I"), (10, "J"), (11, "K"), (12, "L")]:
        ws_com.cell(c_tot, col_idx, f"=SUM({col_l}{c_start}:{col_l}{c_end})").number_format = FMT_SOLES
    for c in range(1, 14):
        ws_com.cell(c_tot, c).fill = TOTAL_FILL
        ws_com.cell(c_tot, c).border = TOTAL_BORDER
        ws_com.cell(c_tot, c).font = BOLD_FONT
    ws_com.freeze_panes = "A5"

    # =========================================================================
    # PESTAÑA 4: LIQUIDACIÓN SUNAT RMT (F.621 Y REGULARIZACIÓN ANUAL)
    # =========================================================================
    _banner(ws_liq, "4. LIQUIDACIÓN MENSUAL F.621 (IGV + PAGO A CUENTA IR 1%) Y ANUAL RMT", subtitle, 14)
    _headers(ws_liq, 4, ["CONCEPTO TRIBUTARIO"] + MESES_ES + ["ACUMULADO"])

    # Filas helper invisibles/referencia de fechas al final o usando DATE(anio, mes, 1)
    # Fila 5: Ventas Base | Fila 6: IGV Ventas | Fila 7: IGV Compras (Crédito Fiscal)
    # Fila 8: Saldo Favor Mes Anterior | Fila 9: IGV Resultante | Fila 10: IGV a Pagar
    # Fila 11: Saldo Favor Siguiente | Fila 12: Pago a Cuenta IR (1% RMT) | Fila 13: Total Tributos
    labels_liq = [
        (5, "Ingresos Netos (Base Imponible Ventas)"),
        (6, "(+) Débito Fiscal (IGV Ventas 18%)"),
        (7, "(-) Crédito Fiscal (IGV Compras válidas)"),
        (8, "(-) Saldo a Favor del Mes Anterior"),
        (9, "(=) IGV Resultante del Mes"),
        (10, "IGV a Pagar en F.621"),
        (11, "Saldo a Favor para Mes Siguiente"),
        (12, "Pago a Cuenta Impuesto a la Renta (1.0% RMT)"),
        (13, "TOTAL A PAGAR SUNAT DEL MES (IGV + IR)"),
    ]
    for r_idx, lbl in labels_liq:
        ws_liq.cell(r_idx, 1, lbl).font = BOLD_FONT if r_idx in (10, 12, 13) else REG_FONT
        ws_liq.cell(r_idx, 1).border = THIN_BORDER

    for m in range(1, 13):
        col = m + 1
        cl = get_column_letter(col)
        prev_cl = get_column_letter(col - 1)
        f_ini = f"DATE({anio},{m},1)"
        f_fin = f"EOMONTH(DATE({anio},{m},1),0)"

        ws_liq.cell(5, col, f'=SUMIFS(\'2_REGISTRO_VENTAS\'!$H${v_start}:$H${v_end},\'2_REGISTRO_VENTAS\'!$B${v_start}:$B${v_end},">="&{f_ini},\'2_REGISTRO_VENTAS\'!$B${v_start}:$B${v_end},"<="&{f_fin})')
        ws_liq.cell(6, col, f'=SUMIFS(\'2_REGISTRO_VENTAS\'!$I${v_start}:$I${v_end},\'2_REGISTRO_VENTAS\'!$B${v_start}:$B${v_end},">="&{f_ini},\'2_REGISTRO_VENTAS\'!$B${v_start}:$B${v_end},"<="&{f_fin})')
        ws_liq.cell(7, col, f'=SUMIFS(\'3_REGISTRO_COMPRAS_GASTOS\'!$J${c_start}:$J${c_end},\'3_REGISTRO_COMPRAS_GASTOS\'!$B${c_start}:$B${c_end},">="&{f_ini},\'3_REGISTRO_COMPRAS_GASTOS\'!$B${c_start}:$B${c_end},"<="&{f_fin})')
        ws_liq.cell(8, col, 0.0 if m == 1 else f"={prev_cl}11")
        ws_liq.cell(9, col, f"={cl}6-{cl}7-{cl}8")
        ws_liq.cell(10, col, f"=MAX(0,{cl}9)")
        ws_liq.cell(11, col, f"=MAX(0,-{cl}9)")
        ws_liq.cell(12, col, f"=ROUND({cl}5*0.01,2)")
        ws_liq.cell(13, col, f"={cl}10+{cl}12")

        for r_idx in range(5, 14):
            cell = ws_liq.cell(r_idx, col)
            cell.number_format = FMT_SOLES
            cell.border = TOTAL_BORDER if r_idx == 13 else THIN_BORDER
            cell.font = BOLD_FONT if r_idx in (10, 12, 13) else REG_FONT
            if r_idx == 13:
                cell.fill = TOTAL_FILL

    for r_idx in range(5, 14):
        if r_idx == 8:
            formula_acc = "=B8"
        elif r_idx == 11:
            formula_acc = "=M11"
        else:
            formula_acc = f"=SUM(B{r_idx}:M{r_idx})"
        c_acc = ws_liq.cell(r_idx, 14, formula_acc)
        c_acc.number_format = FMT_SOLES
        c_acc.border = TOTAL_BORDER if r_idx == 13 else THIN_BORDER
        c_acc.font = BOLD_FONT
        c_acc.fill = TOTAL_FILL

    # Regularización Anual RMT (conectada con Pestaña 5 EBIT)
    ws_liq.cell(16, 1, "REGULARIZACIÓN ANUAL IMPUESTO A LA RENTA - RÉGIMEN MYPE TRIBUTARIO").font = SECTION_FONT
    reg_rows = [
        (17, "UIT vigente (S/)", uit),
        (18, "Utilidad Operativa Contable (EBIT)", "='5_ESTADO_RESULTADOS_FLUJO'!N11"),
        (19, "(+) Adiciones / Gastos No Deducibles", f'=SUMIFS(\'3_REGISTRO_COMPRAS_GASTOS\'!$K${c_start}:$K${c_end},\'3_REGISTRO_COMPRAS_GASTOS\'!$M${c_start}:$M${c_end},"NO_DEDUCIBLE")'),
        (20, "(=) Renta Neta Imponible Anual", "=B18+B19"),
        (21, "Tramo 1: hasta 15 UIT (10%)", "=ROUND(MIN(MAX(0,B20),15*B17)*0.10,2)"),
        (22, "Tramo 2: exceso de 15 UIT (29.5%)", "=ROUND(MAX(0,B20-15*B17)*0.295,2)"),
        (23, "Impuesto a la Renta Anual Determinado", "=B21+B22"),
        (24, "(-) Pagos a Cuenta Mensuales RMT", "=N12"),
        (25, "(=) Saldo por Regularizar (o Saldo a Favor)", "=B23-B24"),
    ]
    for r_idx, lbl, formula in reg_rows:
        ws_liq.cell(r_idx, 1, lbl).font = BOLD_FONT if r_idx in (20, 23, 25) else REG_FONT
        ws_liq.cell(r_idx, 1).border = THIN_BORDER
        val_c = ws_liq.cell(r_idx, 2, formula)
        val_c.number_format = FMT_SOLES
        val_c.border = TOTAL_BORDER if r_idx == 25 else THIN_BORDER
        val_c.font = BOLD_FONT if r_idx in (20, 23, 25) else REG_FONT
        if r_idx == 25:
            val_c.fill = TOTAL_FILL

    # =========================================================================
    # PESTAÑA 5: ESTADO DE RESULTADOS (P&L) VS FLUJO DE CAJA REAL
    # =========================================================================
    _banner(ws_res, "5. ESTADO DE RESULTADOS (P&L) VS FLUJO DE CAJA REAL (EFECTIVO)", subtitle, 14)
    _headers(ws_res, 4, ["ESTADO DE RESULTADOS (DEVENGADO)"] + MESES_ES + ["ACUMULADO"])
    pnl_labels = [
        (5, "(+) Ingresos Netos por Ventas (Base)"),
        (6, "(-) Costos Directos COGS (Compras COGS)"),
        (7, "(=) UTILIDAD BRUTA"),
        (8, "(-) Gastos Operativos OpEx + Otros"),
        (9, "(-) Depreciación Mensual Activos Fijos"),
        (10, "(=) UTILIDAD OPERATIVA (EBIT)"),
        (11, "(-) Pago a Cuenta IR RMT (1%)"),
        (12, "(=) UTILIDAD NETA DEL PERÍODO"),
    ]
    for r_idx, lbl in pnl_labels:
        ws_res.cell(r_idx, 1, lbl).font = BOLD_FONT if r_idx in (7, 10, 12) else REG_FONT
        ws_res.cell(r_idx, 1).border = THIN_BORDER

    for m in range(1, 13):
        col = m + 1
        cl = get_column_letter(col)
        f_ini = f"DATE({anio},{m},1)"
        f_fin = f"EOMONTH(DATE({anio},{m},1),0)"

        ws_res.cell(5, col, f"='4_LIQUIDACION_SUNAT_RMT'!{cl}5")
        ws_res.cell(6, col, f'=SUMIFS(\'3_REGISTRO_COMPRAS_GASTOS\'!$K${c_start}:$K${c_end},\'3_REGISTRO_COMPRAS_GASTOS\'!$B${c_start}:$B${c_end},">="&{f_ini},\'3_REGISTRO_COMPRAS_GASTOS\'!$B${c_start}:$B${c_end},"<="&{f_fin},\'3_REGISTRO_COMPRAS_GASTOS\'!$G${c_start}:$G${c_end},"COGS")')
        ws_res.cell(7, col, f"={cl}5-{cl}6")
        ws_res.cell(8, col, f'=SUMIFS(\'3_REGISTRO_COMPRAS_GASTOS\'!$K${c_start}:$K${c_end},\'3_REGISTRO_COMPRAS_GASTOS\'!$B${c_start}:$B${c_end},">="&{f_ini},\'3_REGISTRO_COMPRAS_GASTOS\'!$B${c_start}:$B${c_end},"<="&{f_fin},\'3_REGISTRO_COMPRAS_GASTOS\'!$G${c_start}:$G${c_end},"OPEX")+SUMIFS(\'3_REGISTRO_COMPRAS_GASTOS\'!$K${c_start}:$K${c_end},\'3_REGISTRO_COMPRAS_GASTOS\'!$B${c_start}:$B${c_end},">="&{f_ini},\'3_REGISTRO_COMPRAS_GASTOS\'!$B${c_start}:$B${c_end},"<="&{f_fin},\'3_REGISTRO_COMPRAS_GASTOS\'!$G${c_start}:$G${c_end},"NO_DEDUCIBLE")')
        ws_res.cell(9, col, f"=SUMIFS('1_INVERSION_Y_ACTIVOS'!$J${af_start}:$J${af_end},'1_INVERSION_Y_ACTIVOS'!$D${af_start}:$D${af_end},\"<=\"&{f_fin})")
        ws_res.cell(10, col, f"={cl}7-{cl}8-{cl}9")
        ws_res.cell(11, col, f"='4_LIQUIDACION_SUNAT_RMT'!{cl}12")
        ws_res.cell(12, col, f"={cl}10-{cl}11")
        for r_idx in range(5, 13):
            cell = ws_res.cell(r_idx, col)
            cell.number_format = FMT_SOLES
            cell.border = TOTAL_BORDER if r_idx == 12 else THIN_BORDER
            cell.font = BOLD_FONT if r_idx in (7, 10, 12) else REG_FONT
            if r_idx == 12:
                cell.fill = TOTAL_FILL
    for r_idx in range(5, 13):
        c_acc = ws_res.cell(r_idx, 14, f"=SUM(B{r_idx}:M{r_idx})")
        c_acc.number_format = FMT_SOLES
        c_acc.border = TOTAL_BORDER if r_idx == 12 else THIN_BORDER
        c_acc.font = BOLD_FONT
        c_acc.fill = TOTAL_FILL

    # Conectar EBIT de pestaña 4 con fila 10 de pestaña 5
    ws_liq.cell(18, 2, "='5_ESTADO_RESULTADOS_FLUJO'!N10")

    # Flujo de Caja Real (filas 15-24)
    _headers(ws_res, 15, ["FLUJO DE CAJA REAL (EFECTIVO)"] + MESES_ES + ["ACUMULADO"], TEAL_FILL)
    flujo_labels = [
        (16, "(+) Aportes de Capital Social"),
        (17, "(+) Cobros de Ventas (Efectivo recibido)"),
        (18, "(-) Inversión en Activos Fijos"),
        (19, "(-) Pagos Operativos y Compras (con IGV)"),
        (20, "(-) Pago Tributos SUNAT (IGV + IR mes ant.)"),
        (21, "(=) FLUJO DE CAJA NETO DEL MES"),
        (22, "(=) SALDO ACUMULADO DE CAJA / BANCO"),
    ]
    for r_idx, lbl in flujo_labels:
        ws_res.cell(r_idx, 1, lbl).font = BOLD_FONT if r_idx in (21, 22) else REG_FONT
        ws_res.cell(r_idx, 1).border = THIN_BORDER

    for m in range(1, 13):
        col = m + 1
        cl = get_column_letter(col)
        prev_cl = get_column_letter(col - 1)
        f_ini = f"DATE({anio},{m},1)"
        f_fin = f"EOMONTH(DATE({anio},{m},1),0)"

        ws_res.cell(16, col, f"=SUMIFS('1_INVERSION_Y_ACTIVOS'!$E$6:$E${cap_total_row - 1},'1_INVERSION_Y_ACTIVOS'!$A$6:$A${cap_total_row - 1},\">=\"&{f_ini},'1_INVERSION_Y_ACTIVOS'!$A$6:$A${cap_total_row - 1},\"<=\"&{f_fin})")
        ws_res.cell(17, col, f"=SUMIFS('2_REGISTRO_VENTAS'!$K${v_start}:$K${v_end},'2_REGISTRO_VENTAS'!$B${v_start}:$B${v_end},\">=\"&{f_ini},'2_REGISTRO_VENTAS'!$B${v_start}:$B${v_end},\"<=\"&{f_fin})")
        ws_res.cell(18, col, f"=-SUMIFS('3_REGISTRO_COMPRAS_GASTOS'!$L${c_start}:$L${c_end},'3_REGISTRO_COMPRAS_GASTOS'!$B${c_start}:$B${c_end},\">=\"&{f_ini},'3_REGISTRO_COMPRAS_GASTOS'!$B${c_start}:$B${c_end},\"<=\"&{f_fin},'3_REGISTRO_COMPRAS_GASTOS'!$G${c_start}:$G${c_end},\"ACTIVO\")")
        ws_res.cell(19, col, f"=-(SUMIFS('3_REGISTRO_COMPRAS_GASTOS'!$L${c_start}:$L${c_end},'3_REGISTRO_COMPRAS_GASTOS'!$B${c_start}:$B${c_end},\">=\"&{f_ini},'3_REGISTRO_COMPRAS_GASTOS'!$B${c_start}:$B${c_end},\"<=\"&{f_fin})-ABS({cl}18))")
        ws_res.cell(20, col, 0.0 if m == 1 else f"=-'4_LIQUIDACION_SUNAT_RMT'!{prev_cl}13")
        ws_res.cell(21, col, f"=SUM({cl}16:{cl}20)")
        ws_res.cell(22, col, f"={cl}21" if m == 1 else f"={prev_cl}22+{cl}21")

        for r_idx in range(16, 23):
            cell = ws_res.cell(r_idx, col)
            cell.number_format = FMT_SOLES
            cell.border = TOTAL_BORDER if r_idx == 22 else THIN_BORDER
            cell.font = BOLD_FONT if r_idx in (21, 22) else REG_FONT
            if r_idx == 22:
                cell.fill = TOTAL_FILL

    for r_idx in range(16, 23):
        c_acc = ws_res.cell(r_idx, 14, "=M22" if r_idx == 22 else f"=SUM(B{r_idx}:M{r_idx})")
        c_acc.number_format = FMT_SOLES
        c_acc.border = TOTAL_BORDER if r_idx == 22 else THIN_BORDER
        c_acc.font = BOLD_FONT
        c_acc.fill = TOTAL_FILL

    # =========================================================================
    # PESTAÑA 6: PRODUCCIÓN, BALANCE HÍDRICO Y CALIDAD (con Pandas + OpenPyXL)
    # =========================================================================
    _banner(ws_prd, "6. PRODUCCIÓN (300 LPH), BALANCE HÍDRICO Y CONTROL SANITARIO", subtitle, 11)
    lotes = lotes_listado(conn, limit=500)
    df_lotes = pd.DataFrame(
        [
            {
                "Código Lote": l["codigo"],
                "Fecha": l["fecha"],
                "Vencimiento": l["fecha_vencimiento"],
                "Turno": l["turno"],
                "Operador": l["operador"],
                "Horas": float(l["horas"] or 0),
                "Agua Cruda (L)": float(l["agua_cruda_l"] or 0),
                "Permeado OI (L)": float(l["permeado_l"] or 0),
                "Rechazo OI (L)": float(l["rechazo_l"] or 0),
                "Envasado (L)": float(l["litros_envasados"] or 0),
                "Estado Sanitario": l["estado"],
            }
            for l in lotes
        ]
    )
    cols_prd = [
        "Código Lote", "Fecha", "Vencimiento", "Turno", "Operador",
        "Horas", "Agua Cruda (L)", "Permeado OI (L)", "Rechazo OI (L)",
        "Envasado (L)", "Estado Sanitario",
    ]
    _headers(ws_prd, 4, cols_prd)
    r = 5
    for _, row_s in df_lotes.iterrows():
        for c_idx, col_name in enumerate(cols_prd, start=1):
            val = row_s[col_name]
            cell = ws_prd.cell(r, c_idx, _xls_safe(val))
            cell.border = THIN_BORDER
            cell.font = REG_FONT
            if c_idx in (6, 7, 8, 9, 10):
                cell.number_format = FMT_DEC
            if col_name == "Estado Sanitario":
                if val == "LIBERADO":
                    cell.fill = OK_FILL
                    cell.font = OK_FONT
                elif val == "CUARENTENA":
                    cell.fill = WARN_FILL
                    cell.font = WARN_FONT
        r += 1
    if len(df_lotes) > 0:
        tot_r = r
        ws_prd.cell(tot_r, 1, "TOTALES").font = BOLD_FONT
        ws_prd.merge_cells(start_row=tot_r, start_column=1, end_row=tot_r, end_column=5)
        for col_idx, col_l in [(6, "F"), (7, "G"), (8, "H"), (9, "I"), (10, "J")]:
            c_s = ws_prd.cell(tot_r, col_idx, f"=SUM({col_l}5:{col_l}{tot_r - 1})")
            c_s.number_format = FMT_DEC
        for c_idx in range(1, 12):
            ws_prd.cell(tot_r, c_idx).fill = TOTAL_FILL
            ws_prd.cell(tot_r, c_idx).border = TOTAL_BORDER
            ws_prd.cell(tot_r, c_idx).font = BOLD_FONT

    for ws in wb.worksheets:
        _autofit(ws)
        ws.views.sheetView[0].showGridLines = True

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf.getvalue()


def export_resumen_mensual_workbook(
    conn: sqlite3.Connection,
    periodo: str = "",
    fase: str = "TODOS",
) -> bytes:
    """Genera el Excel consolidado mensual (6 hojas) incluyendo Preoperativo y Operativo."""
    from services import datos_resumen_mensual

    datos = datos_resumen_mensual(conn, periodo=periodo, fase=fase)
    per = datos["periodo"]
    fase_lbl = datos["fase"]
    emp = datos["empresa"]
    kp = datos["kpis"]
    cob = datos["cobros_por_medio"]
    subtitle = (
        f"{emp['razon_social']} | RUC {emp['ruc']} | Periodo: {per} | "
        f"Fase: {fase_lbl} | Generado: {datos['generado_en']}"
    )

    wb = openpyxl.Workbook()

    # 1. Resumen Ejecutivo
    ws_res = wb.active
    ws_res.title = "Resumen Ejecutivo"
    _banner(ws_res, f"RESUMEN EJECUTIVO MENSUAL - {emp['nombre_comercial']}", subtitle, 4)
    _headers(ws_res, 4, ["Indicador", "Valor", "Unidad / Nota", "Detalle"], TEAL_FILL)
    kpi_rows = [
        ("Ventas Hielo (Pedidos)", kp["ventas_hielo_total"], FMT_SOLES, f"{kp['pedidos_count']} pedido(s)"),
        ("Ingresos Hielo Cobrados", kp["cobrado_hielo"], FMT_SOLES, "Incluye adelantos y saldos"),
        ("Gastos Directos Hielo", kp["gastos_hielo"], FMT_SOLES, "Sin factura / recibos / boletas"),
        ("Flujo Neto Hielo", kp["flujo_neto_hielo"], FMT_SOLES, "Cobrado - Gastos"),
        ("Por Cobrar Hielo (CxC)", kp["por_cobrar_hielo"], FMT_SOLES, f"{len(datos['por_cobrar'])} pedido(s) con saldo"),
        ("Ventas Oficiales SUNAT", kp["ventas_oficiales_total"], FMT_SOLES, f"{len(datos['ventas_oficiales'])} comprobante(s)"),
        ("Compras Oficiales SUNAT", kp["compras_oficiales"], FMT_SOLES, "Registro de compras"),
        ("Total Ingresos Consolidado", kp["total_ingresos_consolidado"], FMT_SOLES, "Preop. + Oper. según filtro"),
        ("Total Egresos Consolidado", kp["total_egresos_consolidado"], FMT_SOLES, "Gastos directos + Compras SUNAT"),
        ("Flujo Neto Consolidado", kp["flujo_neto_consolidado"], FMT_SOLES, "Resultado efectivo del mes"),
        ("Saldo Caja Acumulado Año", kp["saldo_caja_anual"], FMT_SOLES, f"Año {datos['anio']}"),
        ("Bolsas 1.5 kg Vendidas", kp["bolsas_15kg_vend"], FMT_INT, f"Producidas: {kp['bolsas_15kg_prod']}"),
        ("Bolsas 3 kg Vendidas", kp["bolsas_3kg_vend"], FMT_INT, f"Producidas: {kp['bolsas_3kg_prod']}"),
        ("Costo Técnico Bolsa 1.5 kg", kp["costo_tec_15"], FMT_SOLES, "Energía + agua + empaque + MO + depr."),
        ("Costo Técnico Bolsa 3 kg", kp["costo_tec_30"], FMT_SOLES, "Energía + agua + empaque + MO + depr."),
        ("Uso Capacidad Real", kp["uso_capacidad_pct"] / 100.0, FMT_PCT, f"Base {kp['cap_real_kg_dia']} kg/día"),
    ]
    r = 5
    for lbl, val, fmt, det in kpi_rows:
        ws_res.cell(r, 1, lbl).font = BOLD_FONT
        c_v = ws_res.cell(r, 2, val)
        c_v.number_format = fmt
        c_v.font = REG_FONT
        ws_res.cell(r, 3, "S/" if fmt == FMT_SOLES else ("%" if fmt == FMT_PCT else "und")).font = REG_FONT
        ws_res.cell(r, 4, _xls_safe(det)).font = REG_FONT
        for c in range(1, 5):
            ws_res.cell(r, c).border = THIN_BORDER
            if r % 2 == 0:
                ws_res.cell(r, c).fill = ZEBRA_FILL
        r += 1

    r += 1
    ws_res.cell(r, 1, "COBROS POR MEDIO DE PAGO").font = SECTION_FONT
    r += 1
    _headers(ws_res, r, ["Medio de Pago", "Monto (S/)", "Participación", "Nota"], NAVY_FILL)
    r += 1
    tot_cob = sum(float(cob.get(k) or 0.0) for k in ("EFECTIVO", "YAPE", "PLIN", "YAPE_PLIN", "TRANSFERENCIA"))
    for k, lbl_m in (("EFECTIVO", "Efectivo"), ("YAPE", "Yape"), ("PLIN", "Plin"), ("TRANSFERENCIA", "Transferencia"), ("YAPE_PLIN", "Yape/Plin (hist.)")):
        mv = float(cob.get(k) or 0.0)
        if k == "YAPE_PLIN" and mv <= 0:
            continue
        ws_res.cell(r, 1, lbl_m).font = BOLD_FONT
        ws_res.cell(r, 2, mv).number_format = FMT_SOLES
        ws_res.cell(r, 3, (mv / tot_cob) if tot_cob > 0 else 0.0).number_format = FMT_PCT
        ws_res.cell(r, 4, "Registrado en cobros del mes").font = REG_FONT
        for c in range(1, 5):
            ws_res.cell(r, c).border = THIN_BORDER
        r += 1

    # 2. Ventas y Pedidos
    ws_ven = wb.create_sheet("Ventas y Pedidos")
    _banner(ws_ven, "VENTAS Y PEDIDOS DE HIELO DEL MES", subtitle, 12)
    _headers(
        ws_ven, 4,
        ["ID", "Fecha", "Fase", "Cliente", "Producto", "Cant.", "Bono", "Total (S/)", "Pagado (S/)", "Saldo (S/)", "Medio Pago", "Estado Entrega"],
    )
    r = 5
    for v in datos["ventas"]:
        anulada = int(v.get("anulada") or 0)
        tot = float(v.get("total") or 0.0)
        pag = float(v.get("pagado") or 0.0)
        saldo = 0.0 if anulada else max(0.0, tot - pag)
        ws_ven.cell(r, 1, int(v["id"]))
        ws_ven.cell(r, 2, _excel_date(v.get("fecha"))).number_format = FMT_DATE
        ws_ven.cell(r, 3, _xls_safe(v.get("periodo_contable") or "PREOPERATIVO"))
        ws_ven.cell(r, 4, _xls_safe(v.get("cliente_nombre") or ""))
        ws_ven.cell(r, 5, _xls_safe(v.get("producto") or ""))
        ws_ven.cell(r, 6, int(v.get("cantidad") or 0)).number_format = FMT_INT
        ws_ven.cell(r, 7, int(v.get("bonificacion") or 0)).number_format = FMT_INT
        ws_ven.cell(r, 8, tot).number_format = FMT_SOLES
        ws_ven.cell(r, 9, pag).number_format = FMT_SOLES
        ws_ven.cell(r, 10, saldo).number_format = FMT_SOLES
        ws_ven.cell(r, 11, _xls_safe(v.get("medio_pago") or ""))
        ws_ven.cell(r, 12, "ANULADA" if anulada else _xls_safe(v.get("estado_entrega") or "ENTREGADO"))
        for c in range(1, 13):
            cell = ws_ven.cell(r, c)
            cell.border = THIN_BORDER
            if anulada:
                cell.fill = WARN_FILL
        r += 1
    if r > 5:
        ws_ven.cell(r, 1, "TOTALES").font = BOLD_FONT
        ws_ven.merge_cells(start_row=r, start_column=1, end_row=r, end_column=5)
        for ci, cl in ((6, "F"), (7, "G"), (8, "H"), (9, "I"), (10, "J")):
            cc = ws_ven.cell(r, ci, f"=SUM({cl}5:{cl}{r - 1})")
            cc.number_format = FMT_INT if ci in (6, 7) else FMT_SOLES
        for c in range(1, 13):
            ws_ven.cell(r, c).fill = TOTAL_FILL
            ws_ven.cell(r, c).border = TOTAL_BORDER
            ws_ven.cell(r, c).font = BOLD_FONT

    # 3. Producciones
    ws_prd = wb.create_sheet("Producciones")
    _banner(ws_prd, "PRODUCCIONES DE HIELO CON FECHA Y HORA", subtitle, 9)
    _headers(
        ws_prd, 4,
        ["Fecha", "Producto", "Cantidad (bol.)", "Inicio", "Fin", "Duración", "Bol./Hora", "Ubicación", "Notas"],
    )
    r = 5
    for pm in datos["producciones"]:
        ini_txt = f"{pm.get('fecha_inicio') or ''} {pm.get('hora_inicio') or ''}".strip()
        fin_txt = f"{pm.get('fecha_fin') or ''} {pm.get('hora_fin') or ''}".strip()
        ws_prd.cell(r, 1, _excel_date(pm.get("fecha"))).number_format = FMT_DATE
        ws_prd.cell(r, 2, _xls_safe(pm.get("producto") or ""))
        ws_prd.cell(r, 3, int(pm.get("cantidad") or 0)).number_format = FMT_INT
        ws_prd.cell(r, 4, _xls_safe(ini_txt))
        ws_prd.cell(r, 5, _xls_safe(fin_txt))
        ws_prd.cell(r, 6, _xls_safe(pm.get("duracion_texto") or ""))
        ws_prd.cell(r, 7, float(pm.get("bolsas_por_hora") or 0.0)).number_format = FMT_DEC
        ws_prd.cell(r, 8, _xls_safe(pm.get("ubicacion") or "CONGELADORA"))
        ws_prd.cell(r, 9, _xls_safe(pm.get("notas") or ""))
        for c in range(1, 10):
            ws_prd.cell(r, c).border = THIN_BORDER
        r += 1
    if r > 5:
        ws_prd.cell(r, 1, "TOTAL PRODUCIDO").font = BOLD_FONT
        ws_prd.merge_cells(start_row=r, start_column=1, end_row=r, end_column=2)
        ws_prd.cell(r, 3, f"=SUM(C5:C{r - 1})").number_format = FMT_INT
        for c in range(1, 10):
            ws_prd.cell(r, c).fill = TOTAL_FILL
            ws_prd.cell(r, c).border = TOTAL_BORDER
            ws_prd.cell(r, c).font = BOLD_FONT

    # 4. Caja y Gastos
    ws_gas = wb.create_sheet("Caja y Gastos")
    _banner(ws_gas, "EGRESOS CONSOLIDADOS (GASTOS DIRECTOS + COMPRAS SUNAT)", subtitle, 8)
    _headers(ws_gas, 4, ["Fecha", "Origen", "Documento", "Fase", "Categoría", "Descripción / Proveedor", "Medio", "Monto (S/)"])
    r = 5
    for e in datos["egresos"]:
        ws_gas.cell(r, 1, _excel_date(e["fecha"])).number_format = FMT_DATE
        ws_gas.cell(r, 2, _xls_safe(e["origen"]))
        ws_gas.cell(r, 3, _xls_safe(e["documento"]))
        ws_gas.cell(r, 4, _xls_safe(e["fase"]))
        ws_gas.cell(r, 5, _xls_safe(e["categoria"]))
        desc_p = f"{e['descripcion']}" + (f" ({e['proveedor']})" if e["proveedor"] else "")
        ws_gas.cell(r, 6, _xls_safe(desc_p))
        ws_gas.cell(r, 7, _xls_safe(e["medio_pago"]))
        ws_gas.cell(r, 8, float(e["monto"] or 0.0)).number_format = FMT_SOLES
        for c in range(1, 9):
            ws_gas.cell(r, c).border = THIN_BORDER
        r += 1
    if r > 5:
        ws_gas.cell(r, 1, "TOTAL EGRESOS").font = BOLD_FONT
        ws_gas.merge_cells(start_row=r, start_column=1, end_row=r, end_column=7)
        ws_gas.cell(r, 8, f"=SUM(H5:H{r - 1})").number_format = FMT_SOLES
        for c in range(1, 9):
            ws_gas.cell(r, c).fill = TOTAL_FILL
            ws_gas.cell(r, c).border = TOTAL_BORDER
            ws_gas.cell(r, c).font = BOLD_FONT

    # 5. Stock e Insumos
    ws_stk = wb.create_sheet("Stock e Insumos")
    _banner(ws_stk, "STOCK ACTUAL DE HIELO E INSUMOS DE EMPAQUE", subtitle, 6)
    _headers(ws_stk, 4, ["Código", "Descripción", "Tipo", "Stock Actual", "Reservado / Mín.", "Disponible / Unidad"])
    r = 5
    for cod_h, nom_h in (("ICE15KG", "Hielo Bolsa 1.5 kg"), ("ICE3KG", "Hielo Bolsa 3 kg")):
        sh = datos["stock_hielo"].get(cod_h, {})
        ws_stk.cell(r, 1, cod_h)
        ws_stk.cell(r, 2, nom_h)
        ws_stk.cell(r, 3, "HIELO_TERMINADO")
        ws_stk.cell(r, 4, int(sh.get("stock_actual") or 0)).number_format = FMT_INT
        ws_stk.cell(r, 5, int(sh.get("stock_reservado") or 0)).number_format = FMT_INT
        ws_stk.cell(r, 6, int(sh.get("stock_disponible") or 0)).number_format = FMT_INT
        for c in range(1, 7):
            ws_stk.cell(r, c).border = THIN_BORDER
            ws_stk.cell(r, c).fill = SUBHEADER_FILL
        r += 1
    for ins in datos["insumos"]:
        ws_stk.cell(r, 1, _xls_safe(ins.get("codigo") or ""))
        ws_stk.cell(r, 2, _xls_safe(ins.get("nombre") or ""))
        ws_stk.cell(r, 3, "INSUMO")
        ws_stk.cell(r, 4, float(ins.get("stock_actual") or 0.0)).number_format = FMT_DEC
        ws_stk.cell(r, 5, float(ins.get("stock_minimo") or 0.0)).number_format = FMT_DEC
        ws_stk.cell(r, 6, _xls_safe(ins.get("unidad") or "und"))
        for c in range(1, 7):
            ws_stk.cell(r, c).border = THIN_BORDER
        r += 1

    # 6. Por Cobrar y Clientes
    ws_cxc = wb.create_sheet("Por Cobrar y Clientes")
    _banner(ws_cxc, "CLIENTES DEL MES Y CUENTAS POR COBRAR", subtitle, 7)
    _headers(ws_cxc, 4, ["Cliente", "Distrito", "Teléfono", "Pedidos", "Bolsas", "Total (S/)", "Saldo Pend. (S/)"])
    r = 5
    for cl in datos["top_clientes"]:
        ws_cxc.cell(r, 1, _xls_safe(cl["cliente"]))
        ws_cxc.cell(r, 2, _xls_safe(cl["distrito"]))
        ws_cxc.cell(r, 3, _xls_safe(cl["telefono"]))
        ws_cxc.cell(r, 4, int(cl["pedidos"])).number_format = FMT_INT
        ws_cxc.cell(r, 5, int(cl["bolsas"])).number_format = FMT_INT
        ws_cxc.cell(r, 6, float(cl["total"])).number_format = FMT_SOLES
        ws_cxc.cell(r, 7, float(cl["saldo"])).number_format = FMT_SOLES
        for c in range(1, 8):
            ws_cxc.cell(r, c).border = THIN_BORDER
        r += 1

    for ws in wb.worksheets:
        _autofit(ws)
        ws.views.sheetView[0].showGridLines = True

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf.getvalue()
