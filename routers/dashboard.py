"""routers/dashboard.py - Módulo 7 (Dashboard KPIs) y Healthcheck."""
from __future__ import annotations

from datetime import date
from typing import Dict, Optional

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

import prediction_engine
from database import DB_PATH, db_session
from models import APP_VERSION
from routers.deps import base_ctx, require_module, templates
from services import compute_kpis, periodos_activos, rango_periodo

router = APIRouter()


@router.get("/health")
def health() -> Dict[str, str]:
    return {"status": "ok", "db": str(DB_PATH.name), "version": APP_VERSION}


@router.get("/", response_class=HTMLResponse)
def dashboard_page(
    request: Request,
    periodo: Optional[str] = None,
    d1: Optional[str] = None,
    d2: Optional[str] = None,
):
    with db_session() as conn:
        user = require_module(request, conn, "dashboard")
        periodos = periodos_activos(conn)
        hoy = date.today()
        if d1 and d2:
            f1, f2 = d1, d2
            sel_periodo = "CUSTOM"
        elif periodo == "ALL" and periodos:
            f1, _ = rango_periodo(periodos[0])
            _, f2 = rango_periodo(periodos[-1])
            sel_periodo = "ALL"
        else:
            sel_periodo = periodo if periodo in periodos else (periodos[-1] if periodos else f"{hoy.year}{hoy.month:02d}")
            f1, f2 = rango_periodo(sel_periodo)

        kpis = compute_kpis(conn, f1, f2)
        radar_resumen = prediction_engine.calcular_radar(conn)["kpis"]
        ctx = base_ctx(request, "dashboard", "Dashboard Ejecutivo de KPIs", conn, user)
        ctx.update({
            "kpis": kpis,
            "radar_resumen": radar_resumen,
            "periodos": periodos,
            "sel_periodo": sel_periodo,
            "d1": f1,
            "d2": f2,
        })
        return templates.TemplateResponse(request, "dashboard.html", ctx)


@router.get("/api/kpis")
def api_kpis(request: Request, d1: Optional[str] = None, d2: Optional[str] = None):
    hoy = date.today()
    f1 = d1 or hoy.replace(day=1).isoformat()
    f2 = d2 or hoy.isoformat()
    with db_session() as conn:
        require_module(request, conn, "dashboard")
        return compute_kpis(conn, f1, f2)
