"""routers/backups.py - Gestor independiente de Base de Datos, Auto-Backup, Restauración y Reinicio."""
from __future__ import annotations

import logging
import tempfile
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from starlette.background import BackgroundTask

import backup_cloud
import database
import excel_exporter
import pdf_docs
import security
from datetime import date, datetime
from database import (
    crear_backup, db_session, eliminar_backup, eliminar_reporte_respaldo,
    guardar_respaldo_reportes_mensual, listar_backups, listar_reportes_respaldo,
    reiniciar_datos_operativos, resolver_reporte_respaldo, restaurar_backup,
)
from routers.deps import base_ctx, read_upload_limited, redir, require_module, safe_next_url, templates
from services import datos_resumen_mensual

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
        gh_status = backup_cloud.github_backup_status()
        gh_backups = []
        gh_error = ""
        if gh_status["configured"]:
            try:
                gh_backups = backup_cloud.listar_backups_github()
            except Exception as exc:
                gh_error = str(exc)[:220]
        cloud_status = backup_cloud.gdrive_status()
        cloud_backups = []
        cloud_error = ""
        if cloud_status["configured"]:
            try:
                cloud_backups = backup_cloud.listar_backups_gdrive(limit=30)
            except Exception as exc:
                cloud_error = str(exc)[:220]
        backups_list = listar_backups()
        pr_v60 = (ctx["cfg"].get("punto_restauracion_v60") or "").strip()
        pr_v60_info = next((b for b in backups_list if b["filename"] == pr_v60), None) if pr_v60 else None
        pr_v70 = (ctx["cfg"].get("punto_restauracion_v70") or "").strip()
        pr_v70_info = next((b for b in backups_list if b["filename"] == pr_v70), None) if pr_v70 else None
        pr_v80 = (ctx["cfg"].get("punto_restauracion_v80") or "").strip()
        pr_v80_info = next((b for b in backups_list if b["filename"] == pr_v80), None) if pr_v80 else None
        ctx.update({
            "backups": backups_list,
            "reportes_respaldo": listar_reportes_respaldo(),
            "periodo_actual": date.today().strftime("%Y-%m"),
            "punto_restauracion_v60": pr_v60_info,
            "punto_restauracion_v70": pr_v70_info,
            "punto_restauracion_v80": pr_v80_info,
            "db_size_kb": round(db_file.stat().st_size / 1024, 1) if db_file.exists() else 0.0,
            "db_name": db_file.name,
            "gh_status": gh_status,
            "gh_backups": gh_backups,
            "gh_error": gh_error,
            "cloud_status": cloud_status,
            "cloud_backups": cloud_backups,
            "cloud_error": cloud_error,
        })
        return templates.TemplateResponse(request, "backups.html", ctx)


@router.post("/backups/github/subir")
def post_subir_backup_github(request: Request, etiqueta: str = Form("manual")):
    with db_session() as conn:
        user = require_module(request, conn, "backups")
        cfg = database.get_config(conn)
        max_dias = max(3, min(365, int(database.cfg_float(cfg, "backup_retencion_dias") or 30)))
        max_copias = max(3, min(365, int(database.cfg_float(cfg, "backup_retencion_copias") or 30)))
    try:
        info = backup_cloud.subir_backup_github(label=etiqueta, max_dias=max_dias, max_copias=max_copias)
        ahora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with db_session() as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('backup_cloud_ultimo_ok', ?)", (ahora,))
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('backup_cloud_ultimo_archivo', ?)", (info["name"],))
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('backup_cloud_ultimo_proveedor', 'GitHub Privado')")
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('backup_cloud_ultimo_error', '')")
            security.log_audit(
                conn, user, "backups", "BACKUP_GITHUB", "github", info["name"],
                f"Subió backup cifrado {info['name']} ({info['size_kb']} KB, podados={info['pruned']})",
            )
        extra = f" · {info['pruned']} antiguo(s) eliminado(s)" if info.get("pruned") else ""
        return redir("/backups", msg=f"Respaldo cifrado subido a GitHub Privado: {info['name']}{extra}.")
    except Exception as exc:
        err_txt = str(exc)[:220]
        logger.warning("Error subiendo backup cifrado a GitHub: %s", err_txt)
        with db_session() as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('backup_cloud_ultimo_error', ?)", (err_txt,))
        return redir("/backups", err=f"No se pudo subir a GitHub: {err_txt}")


@router.post("/backups/github/restaurar")
def post_restaurar_backup_github(request: Request, filename: str = Form(...)):
    with db_session() as conn:
        user = require_module(request, conn, "backups")
    try:
        raw_db = backup_cloud.descargar_backup_github(filename)
        with tempfile.NamedTemporaryFile(delete=False, suffix=".db") as tmp:
            tmp.write(raw_db)
            tmp_path = Path(tmp.name)
        try:
            pre = restaurar_backup(tmp_path)
        finally:
            _unlink_quiet(tmp_path)
        safe_name = Path(filename).name
        with db_session() as conn:
            security.log_audit(
                conn, user, "backups", "RESTAURAR_GITHUB", "github", safe_name,
                f"Restauró BD desde GitHub Privado ({safe_name}, previo={pre.name})",
            )
        return redir("/backups", msg=f"Base de datos restaurada desde GitHub Privado ({safe_name}). Respaldo previo: {pre.name}.")
    except ValueError as exc:
        return redir("/backups", err=f"Respaldo inválido: {exc}")
    except Exception as exc:
        logger.exception("Error restaurando backup desde GitHub Privado")
        return redir("/backups", err=f"No se pudo restaurar desde GitHub: {str(exc)[:180]}")


@router.post("/backups/github/eliminar")
def post_eliminar_backup_github(request: Request, filename: str = Form(...), sha: str = Form(...)):
    with db_session() as conn:
        user = require_module(request, conn, "backups")
    try:
        backup_cloud.eliminar_backup_github(filename, sha)
        with db_session() as conn:
            security.log_audit(conn, user, "backups", "ELIMINAR_GITHUB", "github", Path(filename).name,
                               f"Eliminó backup remoto {Path(filename).name}")
        return redir("/backups", msg=f"Respaldo remoto eliminado de GitHub: {Path(filename).name}.")
    except Exception as exc:
        return redir("/backups", err=f"No se pudo eliminar respaldo remoto: {str(exc)[:180]}")


@router.post("/backups/cloud/config")
def post_config_cloud_backup(
    request: Request,
    backup_cloud_auto: Optional[str] = Form(None),
):
    with db_session() as conn:
        user = require_module(request, conn, "backups")
        conn.execute(
            "INSERT OR REPLACE INTO config(clave, valor) VALUES ('backup_cloud_auto', ?)",
            ("1" if backup_cloud_auto else "0",),
        )
        security.log_audit(
            conn, user, "backups", "EDITAR", "cloud_backup", "gdrive",
            f"Subida automática a Google Drive: {'ACTIVA' if backup_cloud_auto else 'INACTIVA'}",
        )
    return redir("/backups", msg="Configuración de backup en Google Drive guardada.")


@router.post("/backups/cloud/subir")
def post_subir_backup_cloud(request: Request, etiqueta: str = Form("manual")):
    with db_session() as conn:
        user = require_module(request, conn, "backups")
    try:
        info = backup_cloud.subir_backup_gdrive(label=etiqueta)
        ahora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with db_session() as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('backup_cloud_ultimo_ok', ?)", (ahora,))
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('backup_cloud_ultimo_archivo', ?)", (info["name"],))
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('backup_cloud_ultimo_error', '')")
            security.log_audit(
                conn, user, "backups", "BACKUP_CLOUD", "gdrive", info["name"],
                f"Subió respaldo {info['name']} ({info['size_kb']} KB, cifrado={info['encrypted']})",
            )
        extra = " (cifrado AES)" if info["encrypted"] else ""
        return redir("/backups", msg=f"Respaldo subido a Google Drive: {info['name']}{extra}.")
    except Exception as exc:
        err_txt = str(exc)[:220]
        logger.warning("Error subiendo backup a Drive: %s", err_txt)
        with db_session() as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('backup_cloud_ultimo_error', ?)", (err_txt,))
        return redir("/backups", err=f"No se pudo subir a Google Drive: {err_txt}")


@router.post("/backups/cloud/restaurar")
def post_restaurar_backup_cloud(
    request: Request,
    file_id: str = Form(...),
    filename: str = Form(""),
):
    with db_session() as conn:
        user = require_module(request, conn, "backups")
    try:
        raw_db = backup_cloud.descargar_backup_gdrive(file_id, filename=filename)
        with tempfile.NamedTemporaryFile(delete=False, suffix=".db") as tmp:
            tmp.write(raw_db)
            tmp_path = Path(tmp.name)
        try:
            pre = restaurar_backup(tmp_path)
        finally:
            _unlink_quiet(tmp_path)
        label_src = Path(filename).name if filename else file_id
        with db_session() as conn:
            security.log_audit(
                conn, user, "backups", "RESTAURAR_CLOUD", "gdrive", label_src,
                f"Restauró BD desde Google Drive ({label_src}, backup previo: {pre.name})",
            )
        return redir("/backups", msg=f"Base de datos restaurada desde Google Drive ({label_src}). Respaldo previo local: {pre.name}.")
    except ValueError as exc:
        return redir("/backups", err=f"Respaldo inválido: {exc}")
    except Exception as exc:
        logger.exception("Error restaurando backup desde Google Drive")
        return redir("/backups", err=f"No se pudo restaurar desde Google Drive: {str(exc)[:180]}")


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
    backup_cloud_auto: Optional[str] = Form(None),
    backup_auto_horas: int = Form(24),
    backup_retencion_dias: int = Form(30),
    backup_retencion_copias: int = Form(30),
):
    horas = max(1, min(720, int(backup_auto_horas or 24)))
    dias = max(3, min(365, int(backup_retencion_dias or 30)))
    copias = max(3, min(365, int(backup_retencion_copias or 30)))
    with db_session() as conn:
        user = require_module(request, conn, "backups")
        conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('backup_auto_activo', ?)",
                     ("1" if backup_auto_activo else "0",))
        conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('backup_cloud_auto', ?)",
                     ("1" if backup_cloud_auto else "0",))
        conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('backup_auto_horas', ?)", (str(horas),))
        conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('backup_retencion_dias', ?)", (str(dias),))
        conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('backup_retencion_copias', ?)", (str(copias),))
        podados = backup_cloud.limpiar_backups_locales_antiguos(keep=copias, max_dias=dias)
        security.log_audit(
            conn, user, "backups", "EDITAR", "auto_backup", str(horas),
            f"Auto-backup {'ON' if backup_auto_activo else 'OFF'} / Cloud {'ON' if backup_cloud_auto else 'OFF'} "
            f"cada {horas}h, retención {dias}d / máx {copias} copias (podados local={podados})",
        )
    extra = f" ({podados} backup(s) local(es) antiguo(s) eliminado(s).)" if podados else ""
    return redir("/backups", msg=f"Programación y retención por antigüedad actualizadas.{extra}")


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


@router.post("/backups/guardar-resumen-mensual")
def post_guardar_resumen_mensual(
    request: Request,
    periodo: str = Form(""),
    fase: str = Form("TODOS"),
    next_url: str = Form("/backups"),
):
    dest = safe_next_url(next_url, fallback="/backups")
    per = (periodo or "").strip() or date.today().strftime("%Y-%m")
    with db_session() as conn:
        user = require_module(request, conn, "backups")
        datos = datos_resumen_mensual(conn, periodo=per, fase=fase)
        pdf_bytes = pdf_docs.generar_pdf_resumen_mensual(datos)
        xlsx_bytes = excel_exporter.export_resumen_mensual_workbook(conn, periodo=datos["periodo"], fase=datos["fase"])
        info = guardar_respaldo_reportes_mensual(datos["periodo"], datos["fase"], pdf_bytes, xlsx_bytes)
        security.log_audit(
            conn, user, "backups", "BACKUP_REPORTE", "reportes_mensuales", datos["periodo"],
            f"Guardó respaldo mensual {info['pdf_filename']} y {info['xlsx_filename']}",
        )
    return redir(
        dest,
        msg=f"Respaldo mensual {info['periodo']} guardado ({info['pdf_filename']} y {info['xlsx_filename']}).",
    )


@router.get("/backups/reportes/descargar/{filename}")
def download_reporte_respaldo(request: Request, filename: str):
    with db_session() as conn:
        user = require_module(request, conn, "backups")
        try:
            src = resolver_reporte_respaldo(filename)
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e))
        security.log_audit(conn, user, "backups", "DESCARGAR", "reporte_respaldo", src.name, f"Descargó {src.name}")
    media = (
        "application/pdf"
        if src.suffix.lower() == ".pdf"
        else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    return FileResponse(path=src, filename=src.name, media_type=media)


@router.post("/backups/reportes/eliminar")
def post_eliminar_reporte_respaldo(request: Request, filename: str = Form(...)):
    with db_session() as conn:
        user = require_module(request, conn, "backups")
        try:
            eliminar_reporte_respaldo(filename)
        except ValueError as e:
            return redir("/backups", err=str(e))
        security.log_audit(
            conn, user, "backups", "ELIMINAR", "reporte_respaldo", Path(filename).name,
            f"Eliminó reporte respaldo {Path(filename).name}",
        )
    return redir("/backups", msg=f"Reporte {Path(filename).name} eliminado.")
