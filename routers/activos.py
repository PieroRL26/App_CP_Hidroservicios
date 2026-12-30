"""routers/activos.py - Módulo 3: Equipos, Activos Fijos y Mantenimiento."""
from __future__ import annotations

from datetime import date
from typing import Optional

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

import security
from database import db_session, rows
from models import CATEGORIAS_ACTIVO
from routers.deps import base_ctx, redir, require_module, templates, to_float
from services import (
    BusinessError,
    activos_listado,
    actualizar_activo,
    eliminar_activo,
    estado_planes,
    flota_disponible,
    listar_maquinas_hielo,
    r2,
    registrar_mantenimiento,
)

router = APIRouter()


@router.get("/activos", response_class=HTMLResponse)
def activos_page(request: Request):
    with db_session() as conn:
        user = require_module(request, conn, "activos")
        activos = activos_listado(conn)
        ctx = base_ctx(request, "activos", "Activos Fijos y Mantenimiento 300 LPH", conn, user)
        ctx.update({
            "activos": activos,
            "planes": estado_planes(conn),
            "registros": rows(conn.execute(
                "SELECT r.*, a.nombre AS activo FROM mant_registros r JOIN activos a ON a.id=r.activo_id "
                "ORDER BY r.fecha DESC, r.id DESC LIMIT 50"
            )),
            "total_valor": r2(sum(a["valor_total"] for a in activos)),
            "total_base": r2(sum(a["base"] for a in activos)),
            "total_igv": r2(sum(a["igv"] for a in activos)),
            "total_depr_mes": r2(sum(a["depr_mensual"] for a in activos)),
            "flota_bidon": flota_disponible(conn, "BIDON20"),
            "flota_disp": flota_disponible(conn, "DISPENSADOR"),
            "maquinas_hielo": listar_maquinas_hielo(conn),
            "CATEGORIAS_ACTIVO": CATEGORIAS_ACTIVO,
        })
        return templates.TemplateResponse(request, "activos.html", ctx)


@router.post("/activos/nuevo")
def post_nuevo_activo(
    request: Request, codigo: str = Form(""), nombre: str = Form(...),
    categoria: str = Form(...), fecha_adquisicion: str = Form(...),
    cantidad: int = Form(1), valor_total: float = Form(...),
    con_igv: Optional[str] = Form(None), tasa_depr: Optional[str] = Form(None),
    proveedor: str = Form(""), comprobante: str = Form(""),
    en_linea: Optional[str] = Form(None),
):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "activos")
            if categoria not in CATEGORIAS_ACTIVO:
                raise BusinessError("Categoría inválida.")
            tasa = float(tasa_depr) / 100 if tasa_depr not in (None, "") else CATEGORIAS_ACTIVO[categoria][1]
            if con_igv:
                base = r2(valor_total / 1.18)
                igv = r2(valor_total - base)
            else:
                base, igv = r2(valor_total), 0.0
            n = conn.execute("SELECT COUNT(*) FROM activos").fetchone()[0] + 1
            cod_final = codigo or f"AF-{n:03d}"
            aid = conn.execute(
                "INSERT INTO activos(codigo,nombre,categoria,fecha_adquisicion,cantidad,valor_total,base,igv,"
                "tasa_depr,depreciable,proveedor,comprobante,en_linea) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (cod_final, nombre, categoria, fecha_adquisicion, cantidad, r2(valor_total),
                 base, igv, tasa, int(categoria != "INSTRUMENTOS" and tasa > 0), proveedor, comprobante, int(bool(en_linea))),
            ).lastrowid
            security.log_audit(conn, user, "activos", "CREAR", "activo", aid, f"Registró activo {cod_final} - {nombre}")
        return redir("/activos", msg="Activo fijo registrado.")
    except BusinessError as e:
        return redir("/activos", err=str(e))


@router.post("/activos/{activo_id}/editar")
def post_editar_activo(
    request: Request, activo_id: int, codigo: str = Form(""), nombre: str = Form(...),
    categoria: str = Form(...), fecha_adquisicion: str = Form(...),
    cantidad: int = Form(1), valor_total: float = Form(...),
    con_igv: Optional[str] = Form(None), tasa_depr: Optional[str] = Form(None),
    proveedor: str = Form(""), comprobante: str = Form(""),
    en_linea: Optional[str] = Form(None), estado: str = Form("OPERATIVO"),
):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "activos")
            actualizar_activo(conn, activo_id, {
                "codigo": codigo, "nombre": nombre, "categoria": categoria,
                "fecha_adquisicion": fecha_adquisicion, "cantidad": cantidad,
                "valor_total": valor_total, "con_igv": bool(con_igv),
                "tasa_depr": tasa_depr, "proveedor": proveedor,
                "comprobante": comprobante, "en_linea": bool(en_linea), "estado": estado,
            })
            security.log_audit(conn, user, "activos", "EDITAR", "activo", activo_id, f"Editó activo {nombre}")
        return redir("/activos", msg="Activo fijo actualizado.")
    except BusinessError as e:
        return redir("/activos", err=str(e))


@router.post("/activos/{activo_id}/eliminar")
def post_eliminar_activo(request: Request, activo_id: int):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "activos")
            eliminar_activo(conn, activo_id)
            security.log_audit(conn, user, "activos", "ELIMINAR", "activo", activo_id, f"Eliminó activo #{activo_id}")
        return redir("/activos", msg="Activo fijo eliminado.")
    except BusinessError as e:
        return redir("/activos", err=str(e))


@router.post("/activos/plan")
def post_nuevo_plan(
    request: Request, activo_id: int = Form(...), tarea: str = Form(...),
    tipo: str = Form("PREVENTIVO"), frecuencia_horas: Optional[str] = Form(None),
    frecuencia_dias: Optional[str] = Form(None), ultima_fecha: str = Form(""),
):
    with db_session() as conn:
        user = require_module(request, conn, "activos")
        a = conn.execute("SELECT horas_operacion FROM activos WHERE id=?", (activo_id,)).fetchone()
        if not a:
            return redir("/activos", err="Equipo no encontrado.")
        pid = conn.execute(
            "INSERT INTO mant_planes(activo_id,tarea,tipo,frecuencia_horas,frecuencia_dias,ultima_fecha,ultima_horas) "
            "VALUES (?,?,?,?,?,?,?)",
            (activo_id, tarea, tipo, to_float(frecuencia_horas), to_float(frecuencia_dias),
             ultima_fecha or date.today().isoformat(), a["horas_operacion"]),
        ).lastrowid
        security.log_audit(conn, user, "activos", "CREAR", "mant_plan", pid, f"Plan mant.: {tarea}")
    return redir("/activos", msg="Plan de mantenimiento agregado.")


@router.post("/activos/mantenimiento")
def post_mantenimiento(
    request: Request, activo_id: int = Form(...), plan_id: Optional[str] = Form(None),
    fecha: str = Form(...), tipo: str = Form("PREVENTIVO"), descripcion: str = Form(""),
    costo: float = Form(0.0), horas_parada: float = Form(0.0), tecnico: str = Form(""),
):
    try:
        with db_session() as conn:
            user = require_module(request, conn, "activos")
            registrar_mantenimiento(conn, {
                "activo_id": activo_id, "plan_id": int(plan_id) if plan_id else None,
                "fecha": fecha, "tipo": tipo, "descripcion": descripcion,
                "costo": costo, "horas_parada": horas_parada, "tecnico": tecnico,
            })
            security.log_audit(conn, user, "activos", "CREAR", "mant_registro", activo_id,
                               f"Mantenimiento {tipo}: {descripcion}")
        return redir("/activos", msg="Mantenimiento registrado.")
    except BusinessError as e:
        return redir("/activos", err=str(e))
