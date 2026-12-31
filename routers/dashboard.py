"""routers/dashboard.py - Módulo 7 (Dashboard KPIs) y Healthcheck."""
from __future__ import annotations

from datetime import date
from typing import Dict, Optional

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

import prediction_engine
from database import DB_PATH, db_session, rows
from hielo_ops import calcular_costo_real_bolsa, listar_maquinas_hielo, stock_hielo_por_ubicacion
from models import APP_VERSION, CATEGORIAS_GASTO_HIELO, UBICACIONES_HIELO
from routers.deps import base_ctx, get_current_user, require_module, templates
from services import compute_kpis, historial_kpi_negocio, periodos_activos, rango_periodo, resumen_consolidado_negocio, resumen_hielo

router = APIRouter()


@router.get("/health")
def health() -> Dict[str, str]:
    return {"status": "ok"}


@router.get("/", response_class=HTMLResponse)
def dashboard_page(
    request: Request,
    periodo: Optional[str] = None,
    d1: Optional[str] = None,
    d2: Optional[str] = None,
    fase: str = "TODOS",
):
    fase_ok = (fase or "TODOS").strip().upper()
    if fase_ok not in ("TODOS", "PREOPERATIVO", "OPERATIVO"):
        fase_ok = "TODOS"
    with db_session() as conn:
        u_cur = get_current_user(request, conn)
        if u_cur and (u_cur.get("rol") or "").upper() == "REPARTIDOR":
            return RedirectResponse(url="/logistica", status_code=303)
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
        radar_full = prediction_engine.calcular_radar(conn)
        radar_resumen = radar_full["kpis"]
        mes_ref = f"{hoy.year:04d}-{hoy.month:02d}"
        res_hielo_dash = resumen_hielo(conn, mes_ref, fase=fase_ok)
        consolidado = resumen_consolidado_negocio(conn, anio=int(mes_ref[:4]), mes=mes_ref, fase=fase_ok)
        costo_hielo_dash = calcular_costo_real_bolsa(conn, mes_ref, fase=fase_ok)
        maquinas_hielo = listar_maquinas_hielo(conn)
        stock_ub = stock_hielo_por_ubicacion(conn)
        ctx = base_ctx(request, "dashboard", "Hoy", conn, user, radar_data=radar_full)
        ctx.update({
            "kpis": kpis,
            "fase": fase_ok,
            "consolidado": consolidado,
            "radar_resumen": radar_resumen,
            "res_hielo": res_hielo_dash,
            "costo_hielo": costo_hielo_dash,
            "maquinas_hielo": maquinas_hielo,
            "stock_ubicaciones": stock_ub,
            "mes_ref_hielo": mes_ref,
            "periodos": periodos,
            "sel_periodo": sel_periodo,
            "d1": f1,
            "d2": f2,
            "CATEGORIAS_GASTO_HIELO": CATEGORIAS_GASTO_HIELO,
            "MEDIOS_PAGO_GASTO": ["EFECTIVO", "YAPE", "PLIN", "TRANSFERENCIA", "TARJETA"],
            "UBICACIONES_HIELO": UBICACIONES_HIELO,
            "items_almacen": rows(conn.execute(
                "SELECT id, codigo, nombre, unidad, tipo FROM items "
                "ORDER BY CASE WHEN tipo='EMPAQUE_HIELO' THEN 0 ELSE 1 END, nombre"
            )),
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


@router.get("/api/kpis/historial")
def api_kpis_historial(
    request: Request,
    metric: str = "caja",
    agrupacion: str = "dia",
    fase: str = "TODOS",
):
    with db_session() as conn:
        require_module(request, conn, "dashboard")
        return historial_kpi_negocio(conn, metric=metric, agrupacion=agrupacion, fase=fase)
