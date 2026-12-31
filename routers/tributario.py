"""routers/tributario.py - Módulo 6: Contabilidad Tributaria RMT, TXT SUNAT (PLE/SIRE) y Excel."""
from __future__ import annotations

from datetime import date
from typing import Optional

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, Response

import excel_exporter
import pdf_docs
import security
import sunat_exporter
from database import db_session
from routers.deps import AuthRequiredRedirect, base_ctx, get_current_user, require_module, templates
from services import (
    anio_predeterminado, datos_resumen_mensual, liquidacion_621,
    periodos_activos, r2, regularizacion_anual,
)
from fastapi import HTTPException

router = APIRouter()


@router.get("/tributario", response_class=HTMLResponse)
def tributario_page(request: Request, periodo: Optional[str] = None, anio: Optional[int] = None):
    with db_session() as conn:
        user = require_module(request, conn, "tributario")
        periodos = periodos_activos(conn)
        sel_p = periodo if periodo in periodos else (periodos[-1] if periodos else f"{date.today().year}{date.today().month:02d}")
        anio = anio or int(sel_p[:4])
        liq = liquidacion_621(conn)
        reg_anual = regularizacion_anual(conn, anio)
        fn_rvie, _, prev_rvie = sunat_exporter.generar_rvie_ple14_1(conn, sel_p)
        fn_rce, _, prev_rce = sunat_exporter.generar_rce_ple8_1(conn, sel_p)
        fn_dia, _, prev_dia = sunat_exporter.generar_diario_ple5_3(conn, sel_p)
        ctx = base_ctx(request, "tributario", "Tributación RMT y Reportes SUNAT", conn, user)
        ctx.update({
            "periodos": periodos, "sel_periodo": sel_p, "anio": anio,
            "liquidacion": liq, "reg_anual": reg_anual,
            "fn_rvie": fn_rvie, "prev_rvie": prev_rvie,
            "fn_rce": fn_rce, "prev_rce": prev_rce,
            "fn_dia": fn_dia, "prev_dia": prev_dia,
            "total_debe": r2(sum(e["debe"] for e in prev_dia)),
            "total_haber": r2(sum(e["haber"] for e in prev_dia)),
        })
        return templates.TemplateResponse(request, "tributario.html", ctx)


@router.get("/export/sunat/rvie/{periodo}")
def download_rvie(request: Request, periodo: str):
    with db_session() as conn:
        user = require_module(request, conn, "tributario")
        filename, content, _ = sunat_exporter.generar_rvie_ple14_1(conn, periodo)
        security.log_audit(conn, user, "tributario", "EXPORTAR", "sunat_rvie", periodo, f"Descargó {filename}")
    return Response(
        content=content.encode("utf-8"),
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/export/sunat/rce/{periodo}")
def download_rce(request: Request, periodo: str):
    with db_session() as conn:
        user = require_module(request, conn, "tributario")
        filename, content, _ = sunat_exporter.generar_rce_ple8_1(conn, periodo)
        security.log_audit(conn, user, "tributario", "EXPORTAR", "sunat_rce", periodo, f"Descargó {filename}")
    return Response(
        content=content.encode("utf-8"),
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/export/sunat/diario/{periodo}")
def download_diario(request: Request, periodo: str):
    with db_session() as conn:
        user = require_module(request, conn, "tributario")
        filename, content, _ = sunat_exporter.generar_diario_ple5_3(conn, periodo)
        security.log_audit(conn, user, "tributario", "EXPORTAR", "sunat_diario", periodo, f"Descargó {filename}")
    return Response(
        content=content.encode("utf-8"),
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/export/excel")
def download_excel(request: Request, anio: Optional[int] = None):
    with db_session() as conn:
        user = require_module(request, conn, "tributario")
        anio = anio or anio_predeterminado(conn)
        xlsx_bytes = excel_exporter.export_erp_workbook(conn, anio=anio)
        security.log_audit(conn, user, "tributario", "EXPORTAR", "excel_rmt", str(anio),
                           f"Descargó libro Excel RMT {anio}")
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="Control_Financiero_Planta_Agua_RMT_{anio}.xlsx"'},
    )


def _require_report_access(request: Request, conn):
    user = get_current_user(request, conn)
    if not user:
        raise AuthRequiredRedirect()
    if not any(security.can_access(user["rol"], m) for m in ("hielo", "finanzas", "compras", "tributario")):
        raise HTTPException(
            status_code=403,
            detail=f"El rol '{user['rol']}' no tiene permiso para exportar reportes ejecutivos.",
        )
    return user


@router.get("/export/resumen-mensual/pdf")
def download_resumen_mensual_pdf(request: Request, periodo: Optional[str] = None, fase: str = "TODOS"):
    per = (periodo or "").strip() or date.today().strftime("%Y-%m")
    with db_session() as conn:
        user = _require_report_access(request, conn)
        datos = datos_resumen_mensual(conn, periodo=per, fase=fase)
        pdf_bytes = pdf_docs.generar_pdf_resumen_mensual(datos)
        security.log_audit(
            conn, user, "tributario", "EXPORTAR", "resumen_mensual_pdf", datos["periodo"],
            f"Descargó resumen mensual PDF {datos['periodo']} ({datos['fase']})",
        )
    fname = f"Resumen_Ejecutivo_{datos['periodo']}_{datos['fase']}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@router.get("/export/resumen-mensual/excel")
def download_resumen_mensual_excel(request: Request, periodo: Optional[str] = None, fase: str = "TODOS"):
    per = (periodo or "").strip() or date.today().strftime("%Y-%m")
    with db_session() as conn:
        user = _require_report_access(request, conn)
        datos = datos_resumen_mensual(conn, periodo=per, fase=fase)
        xlsx_bytes = excel_exporter.export_resumen_mensual_workbook(conn, periodo=datos["periodo"], fase=datos["fase"])
        security.log_audit(
            conn, user, "tributario", "EXPORTAR", "resumen_mensual_xlsx", datos["periodo"],
            f"Descargó Excel consolidado mensual {datos['periodo']} ({datos['fase']})",
        )
    fname = f"Consolidado_Mensual_{datos['periodo']}_{datos['fase']}.xlsx"
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )
