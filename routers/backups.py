"""routers/backups.py - Gestor independiente de Base de Datos, Auto-Backup, Restauración y Reinicio."""
from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse

import database
import security
from database import crear_backup, db_session, eliminar_backup, listar_backups, reiniciar_datos_operativos, restaurar_backup
from routers.deps import base_ctx, redir, require_module, templates

router = APIRouter()


@router.get("/backups", response_class=HTMLResponse)
def backups_page(request: Request):
    with db_session() as conn:
        user = require_module(request, conn, "backups")
        ctx = base_ctx(request, "backups", "Gestor de Base de Datos y Backups", conn, user)
        db_file = Path(database.DB_PATH)
        ctx.update({
            "backups": listar_backups(),
            "db_size_kb": round(db_file.stat().st_size / 1024, 1) if db_file.exists() else 0.0,
            "db_name": db_file.name,
        })
        return templates.TemplateResponse(request, "backups.html", ctx)


@router.post("/backups/crear")
def post_crear_backup_mod(request: Request, etiqueta: str = Form("manual")):
    with db_session() as conn:
        user = require_module(request, conn, "backups")
        dst = crear_backup(etiqueta)
        security.log_audit(conn, user, "backups", "BACKUP", "database", dst.name, f"Generó respaldo {dst.name}")
    return redir("/backups", msg=f"Respaldo creado: {dst.name}")


@router.post("/backups/config-auto")
def post_config_auto_backup(
    request: Request,
    backup_auto_activo: Optional[str] = Form(None),
    backup_auto_horas: int = Form(24),
):
    horas = max(1, min(720, int(backup_auto_horas or 24)))
    with db_session() as conn:
        user = require_module(request, conn, "backups")
        conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('backup_auto_activo', ?)",
                     ("1" if backup_auto_activo else "0",))
        conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('backup_auto_horas', ?)", (str(horas),))
        security.log_audit(conn, user, "backups", "EDITAR", "auto_backup", str(horas),
                           f"Auto-backup {'ACTIVO' if backup_auto_activo else 'INACTIVO'} cada {horas}h")
    return redir("/backups", msg="Programación de backup automático actualizada.")


@router.get("/backups/descargar-actual")
def descargar_db_actual_mod(request: Request):
    with db_session() as conn:
        user = require_module(request, conn, "backups")
        snap = crear_backup("descarga")
        security.log_audit(conn, user, "backups", "DESCARGAR", "database", snap.name,
                           "Descargó copia completa de erp_acqua.db")
    return FileResponse(snap, media_type="application/octet-stream", filename="erp_acqua_backup.db")


@router.get("/backups/descargar/{filename}")
def descargar_backup_mod(request: Request, filename: str):
    with db_session() as conn:
        require_module(request, conn, "backups")
    safe = Path(filename).name
    target = database.BACKUPS_DIR / safe
    if not target.exists():
        raise HTTPException(404, "Respaldo no encontrado.")
    return FileResponse(target, media_type="application/octet-stream", filename=safe)


@router.post("/backups/restaurar")
async def post_restaurar_backup_mod(
    request: Request, filename: Optional[str] = Form(None), archivo: Optional[UploadFile] = File(None),
):
    with db_session() as conn:
        user = require_module(request, conn, "backups")
    try:
        if archivo and archivo.filename:
            raw = await archivo.read()
            with tempfile.NamedTemporaryFile(delete=False, suffix=".db") as tmp:
                tmp.write(raw)
                tmp_path = Path(tmp.name)
            try:
                pre = restaurar_backup(tmp_path)
            finally:
                if tmp_path.exists():
                    tmp_path.unlink()
            origen = archivo.filename
        elif filename:
            safe = Path(filename).name
            pre = restaurar_backup(database.BACKUPS_DIR / safe)
            origen = safe
        else:
            return redir("/backups", err="Seleccione un respaldo existente o suba un archivo .db.")
        with db_session() as conn:
            security.log_audit(conn, user, "backups", "RESTAURAR", "database", origen,
                               f"Restauró BD desde {origen} (respaldo previo: {pre.name})")
        return redir("/backups", msg=f"Base de datos restaurada desde {origen}. Respaldo previo: {pre.name}")
    except Exception as e:
        return redir("/backups", err=f"Error al restaurar respaldo: {e}")


@router.post("/backups/eliminar/{filename}")
def post_eliminar_backup_mod(request: Request, filename: str):
    with db_session() as conn:
        user = require_module(request, conn, "backups")
        eliminar_backup(filename)
        security.log_audit(conn, user, "backups", "ELIMINAR", "backup", filename, f"Eliminó backup {filename}")
    return redir("/backups", msg=f"Respaldo {filename} eliminado.")


@router.post("/backups/reiniciar")
def post_reiniciar_bd(request: Request, modo: str = Form(...), confirmacion: str = Form("")):
    if confirmacion.strip().upper() != "CONFIRMAR":
        return redir("/backups", err="Escribe CONFIRMAR en mayúsculas para ejecutar el reinicio de datos.")
    with db_session() as conn:
        user = require_module(request, conn, "backups")
    try:
        pre = reiniciar_datos_operativos(modo)
        with db_session() as conn:
            security.log_audit(conn, user, "backups", "REINICIAR", "database", modo,
                               f"Reinicio modo {modo} (respaldo previo: {pre.name})")
        msgs = {
            "DEMO": "Datos de ejemplo restaurados correctamente.",
            "SOLO_PLANTA": "Datos operativos borrados; planta, activos, productos y tarifas conservados.",
            "DATOS_REALES": "Base limpia en S/ 0.00 (compras, activos demo, flujo de caja, FV 621, clientes y capital limpiados; empresa, RUC, DIGESA, usuarios, productos, tarifas y BOM conservados).",
        }
        return redir("/backups", msg=f"{msgs.get(modo, 'OK')} (Backup previo: {pre.name})")
    except Exception as e:
        return redir("/backups", err=f"No se pudo reiniciar: {e}")
