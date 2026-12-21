"""routers/backups.py - Gestor independiente de Base de Datos, Auto-Backup, Restauración y Reinicio."""
from __future__ import annotations

import logging
import tempfile
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from starlette.background import BackgroundTask

import database
import security
from database import crear_backup, db_session, eliminar_backup, listar_backups, reiniciar_datos_operativos, restaurar_backup
from routers.deps import base_ctx, read_upload_limited, redir, require_module, templates

logger = logging.getLogger(__name__)
router = APIRouter()

_MAX_BACKUP_BYTES = 50 * 1024 * 1024


def _unlink_quiet(path: Path) -> None:
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass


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
        tmp_dir = Path(tempfile.gettempdir())
        snap = crear_backup("descarga", backups_dir=tmp_dir)
        security.log_audit(conn, user, "backups", "DESCARGAR", "database", "actual",
                           "Descargó copia completa de la base de datos")
    return FileResponse(
        snap,
        media_type="application/octet-stream",
        filename="erp_acqua_backup.db",
        background=BackgroundTask(_unlink_quiet, snap),
    )


@router.get("/backups/descargar/{filename}")
def descargar_backup_mod(request: Request, filename: str):
    with db_session() as conn:
        user = require_module(request, conn, "backups")
    bdir = database.BACKUPS_DIR.resolve()
    safe = Path(filename).name
    if not safe.endswith(".db"):
        raise HTTPException(400, "Nombre de respaldo inválido.")
    target = (bdir / safe).resolve()
    if not target.is_relative_to(bdir) or not target.exists():
        raise HTTPException(404, "Respaldo no encontrado.")
    with db_session() as conn:
        security.log_audit(conn, user, "backups", "DESCARGAR", "backup", safe, f"Descargó respaldo {safe}")
    return FileResponse(target, media_type="application/octet-stream", filename=safe)


@router.post("/backups/restaurar")
async def post_restaurar_backup_mod(
    request: Request, filename: Optional[str] = Form(None), archivo: Optional[UploadFile] = File(None),
):
    with db_session() as conn:
        user = require_module(request, conn, "backups")
    try:
        if archivo and archivo.filename:
            raw = await read_upload_limited(archivo, _MAX_BACKUP_BYTES)
            with tempfile.NamedTemporaryFile(delete=False, suffix=".db") as tmp:
                tmp.write(raw)
                tmp_path = Path(tmp.name)
            try:
                pre = restaurar_backup(tmp_path)
            finally:
                _unlink_quiet(tmp_path)
            origen = Path(archivo.filename).name
        elif filename:
            bdir = database.BACKUPS_DIR.resolve()
            safe = Path(filename).name
            if not safe.endswith(".db"):
                return redir("/backups", err="Nombre de respaldo inválido.")
            src = (bdir / safe).resolve()
            if not src.is_relative_to(bdir):
                return redir("/backups", err="Ruta de respaldo inválida.")
            pre = restaurar_backup(src)
            origen = safe
        else:
            return redir("/backups", err="Seleccione un respaldo existente o suba un archivo .db.")
        with db_session() as conn:
            security.log_audit(conn, user, "backups", "RESTAURAR", "database", origen,
                               f"Restauró BD desde {origen} (respaldo previo: {pre.name})")
        return redir("/backups", msg=f"Base de datos restaurada desde {origen}. Respaldo previo: {pre.name}")
    except HTTPException:
        raise
    except ValueError as e:
        return redir("/backups", err=f"Error al restaurar respaldo: {e}")
    except Exception:
        logger.exception("Error interno al restaurar respaldo en /backups/restaurar")
        return redir("/backups", err="No se pudo restaurar el respaldo. Verifica que sea un archivo .db válido.")


@router.post("/backups/eliminar/{filename}")
def post_eliminar_backup_mod(request: Request, filename: str):
    with db_session() as conn:
        user = require_module(request, conn, "backups")
        try:
            eliminar_backup(filename)
        except ValueError as e:
            return redir("/backups", err=str(e))
        security.log_audit(conn, user, "backups", "ELIMINAR", "backup", Path(filename).name, f"Eliminó backup {Path(filename).name}")
    return redir("/backups", msg=f"Respaldo {Path(filename).name} eliminado.")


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
    except ValueError as e:
        return redir("/backups", err=f"No se pudo reiniciar: {e}")
    except Exception:
        logger.exception("Error interno al reiniciar BD")
        return redir("/backups", err="No se pudo completar el reinicio de datos.")
