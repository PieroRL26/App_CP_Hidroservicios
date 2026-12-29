"""backup_cloud.py - Respaldos automáticos fuera del servidor (Google Drive API v3) y restauración segura.

Características de seguridad:
  * Credenciales SOLO desde variables de entorno (.env), nunca en BD ni en git.
  * Compresión gzip con límite estricto de descompresión (50 MB, anti-zip-bomb / anti-OOM).
  * Cifrado opcional con Fernet (AES-128-CBC + HMAC) mediante ERP_BACKUP_ENCRYPTION_KEY.
    Si la clave está configurada y falta `cryptography`, falla cerrado (no sube en claro).
  * Validación estricta de file_id (regex) y cabecera SQLite 3 antes de restaurar.
  * Retención automática configurable en Drive y en disco local.
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import logging
import os
import re
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import database

logger = logging.getLogger(__name__)

_MAX_BACKUP_BYTES = 50 * 1024 * 1024
_FILE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,128}$")
_TOKEN_URL = "https://oauth2.googleapis.com/token"
_DRIVE_FILES_URL = "https://www.googleapis.com/drive/v3/files"
_DRIVE_UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files"
_BACKUP_PREFIX = "acqua_erp_backup_"


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def gdrive_status() -> Dict[str, Any]:
    client_id = _env("ERP_GDRIVE_CLIENT_ID")
    client_secret = _env("ERP_GDRIVE_CLIENT_SECRET")
    refresh_token = _env("ERP_GDRIVE_REFRESH_TOKEN")
    folder_id = _env("ERP_GDRIVE_FOLDER_ID")
    enc_key = _env("ERP_BACKUP_ENCRYPTION_KEY")
    retention = max(1, min(365, int(_env("ERP_GDRIVE_RETENTION", "30") or "30")))
    configured = bool(client_id and client_secret and refresh_token)
    missing = [
        k for k, v in (
            ("ERP_GDRIVE_CLIENT_ID", client_id),
            ("ERP_GDRIVE_CLIENT_SECRET", client_secret),
            ("ERP_GDRIVE_REFRESH_TOKEN", refresh_token),
        ) if not v
    ]
    return {
        "configured": configured,
        "missing_vars": missing,
        "folder_id": folder_id,
        "encrypted": bool(enc_key),
        "retention": retention,
    }


def _get_fernet(key_str: str):
    try:
        from cryptography.fernet import Fernet
    except ImportError as exc:
        raise RuntimeError(
            "ERP_BACKUP_ENCRYPTION_KEY está definida pero falta la librería 'cryptography'. "
            "Instálala con pip install cryptography."
        ) from exc
    return Fernet(key_str.encode("utf-8"))


def preparar_payload_backup(db_path: Path | None = None, label: str = "auto") -> Tuple[str, bytes, bool, str]:
    """Genera snapshot SQLite consistente, lo comprime (gzip) y lo cifra si hay clave Fernet."""
    src = Path(db_path or database.DB_PATH)
    if not src.exists():
        raise ValueError("La base de datos actual no existe.")

    tmp_snap = Path(database.BACKUPS_DIR) / f".tmp_cloud_{os.getpid()}_{datetime.now().strftime('%H%M%S%f')}.db"
    tmp_snap.parent.mkdir(parents=True, exist_ok=True)
    src_conn = sqlite3.connect(str(src))
    dst_conn = sqlite3.connect(str(tmp_snap))
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()
    try:
        raw_db = tmp_snap.read_bytes()
    finally:
        if tmp_snap.exists():
            tmp_snap.unlink()

    if len(raw_db) > _MAX_BACKUP_BYTES:
        raise ValueError("La base de datos supera el límite máximo de 50 MB para backup en la nube.")
    if not raw_db.startswith(b"SQLite format 3\x00"):
        raise ValueError("El snapshot SQLite generado no es válido.")

    sha256_db = hashlib.sha256(raw_db).hexdigest()
    gz_bytes = gzip.compress(raw_db, compresslevel=6)
    safe_lbl = "".join(c for c in (label or "auto") if c.isalnum() or c in ("-", "_"))[:20] or "auto"
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    enc_key = _env("ERP_BACKUP_ENCRYPTION_KEY")
    if enc_key:
        fernet = _get_fernet(enc_key)
        payload = fernet.encrypt(gz_bytes)
        filename = f"{_BACKUP_PREFIX}{stamp}_{safe_lbl}.db.gz.enc"
        return filename, payload, True, sha256_db

    filename = f"{_BACKUP_PREFIX}{stamp}_{safe_lbl}.db.gz"
    return filename, gz_bytes, False, sha256_db


def _safe_gunzip(data: bytes, max_bytes: int = _MAX_BACKUP_BYTES) -> bytes:
    """Descomprime gzip por bloques abortando si excede max_bytes (anti-zip-bomb)."""
    out = io.BytesIO()
    total = 0
    with gzip.GzipFile(fileobj=io.BytesIO(data), mode="rb") as gz:
        while True:
            chunk = gz.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError("El respaldo descomprimido supera el límite permitido de 50 MB.")
            out.write(chunk)
    return out.getvalue()


def extraer_payload_backup(raw_bytes: bytes, filename: str = "") -> bytes:
    """Descifra (si aplica), descomprime con límite de RAM y valida cabecera SQLite 3."""
    if not raw_bytes:
        raise ValueError("El archivo descargado desde Drive está vacío.")
    if len(raw_bytes) > _MAX_BACKUP_BYTES + (2 * 1024 * 1024):
        raise ValueError("El archivo descargado supera el tamaño máximo permitido.")

    name_low = (filename or "").lower()
    data = raw_bytes
    if name_low.endswith(".enc"):
        enc_key = _env("ERP_BACKUP_ENCRYPTION_KEY")
        if not enc_key:
            raise ValueError("Este respaldo está cifrado. Configura ERP_BACKUP_ENCRYPTION_KEY para restaurarlo.")
        fernet = _get_fernet(enc_key)
        try:
            data = fernet.decrypt(data)
        except Exception as exc:
            raise ValueError("No se pudo descifrar el respaldo (clave incorrecta o archivo dañado).") from exc

    if name_low.endswith(".gz") or name_low.endswith(".gz.enc") or data.startswith(b"\x1f\x8b"):
        try:
            data = _safe_gunzip(data, _MAX_BACKUP_BYTES)
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError("El respaldo comprimido está corrupto.") from exc

    if len(data) < 100 or not data.startswith(b"SQLite format 3\x00"):
        raise ValueError("El respaldo no contiene una base de datos SQLite 3 válida.")
    return data


def _gdrive_access_token() -> str:
    st = gdrive_status()
    if not st["configured"]:
        raise RuntimeError(
            "Google Drive no está configurado. Faltan variables: " + ", ".join(st["missing_vars"])
        )
    body = urllib.parse.urlencode({
        "client_id": _env("ERP_GDRIVE_CLIENT_ID"),
        "client_secret": _env("ERP_GDRIVE_CLIENT_SECRET"),
        "refresh_token": _env("ERP_GDRIVE_REFRESH_TOKEN"),
        "grant_type": "refresh_token",
    }).encode("utf-8")
    req = urllib.request.Request(
        _TOKEN_URL,
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Error de autenticación con Google Drive (HTTP {exc.code}).") from exc
    token = data.get("access_token") or ""
    if not token:
        raise RuntimeError("Google OAuth no devolvió access_token.")
    return str(token)


def _gdrive_request(
    url: str,
    token: str,
    method: str = "GET",
    data: Optional[bytes] = None,
    content_type: str = "",
    timeout: int = 45,
) -> bytes:
    headers = {"Authorization": f"Bearer {token}"}
    if content_type:
        headers["Content-Type"] = content_type
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Google Drive API respondió HTTP {exc.code}.") from exc


def validar_gdrive_file_id(file_id: str) -> str:
    fid = (file_id or "").strip()
    if not _FILE_ID_RE.match(fid):
        raise ValueError("Identificador de archivo de Google Drive inválido.")
    return fid


def listar_backups_gdrive(limit: int = 30) -> List[Dict[str, Any]]:
    token = _gdrive_access_token()
    folder_id = _env("ERP_GDRIVE_FOLDER_ID")
    q_parts = [f"name contains '{_BACKUP_PREFIX}'", "trashed = false"]
    if folder_id and _FILE_ID_RE.match(folder_id):
        q_parts.append(f"'{folder_id}' in parents")
    params = urllib.parse.urlencode({
        "q": " and ".join(q_parts),
        "orderBy": "createdTime desc",
        "pageSize": max(1, min(100, int(limit or 30))),
        "fields": "files(id,name,size,createdTime,description)",
    })
    raw = _gdrive_request(f"{_DRIVE_FILES_URL}?{params}", token, method="GET")
    parsed = json.loads(raw.decode("utf-8"))
    out: List[Dict[str, Any]] = []
    for f in parsed.get("files") or []:
        size_b = int(f.get("size") or 0)
        created = str(f.get("createdTime") or "").replace("T", " ")[:19]
        out.append({
            "id": str(f.get("id") or ""),
            "name": str(f.get("name") or ""),
            "size_kb": round(size_b / 1024, 1),
            "created": created,
            "encrypted": str(f.get("name") or "").lower().endswith(".enc"),
            "description": str(f.get("description") or ""),
        })
    return out


def subir_backup_gdrive(db_path: Path | None = None, label: str = "auto") -> Dict[str, Any]:
    filename, payload, encrypted, sha256_db = preparar_payload_backup(db_path, label)
    token = _gdrive_access_token()
    folder_id = _env("ERP_GDRIVE_FOLDER_ID")

    metadata: Dict[str, Any] = {
        "name": filename,
        "description": f"ACQUA Nova ERP backup | sha256={sha256_db[:16]} | cifrado={'SI' if encrypted else 'NO'}",
    }
    if folder_id and _FILE_ID_RE.match(folder_id):
        metadata["parents"] = [folder_id]

    boundary = "acqua_erp_gdrive_boundary_7f3a"
    mime_payload = "application/octet-stream" if encrypted else "application/gzip"
    body = b"".join([
        f"--{boundary}\r\n".encode("utf-8"),
        b"Content-Type: application/json; charset=UTF-8\r\n\r\n",
        json.dumps(metadata).encode("utf-8"),
        f"\r\n--{boundary}\r\n".encode("utf-8"),
        f"Content-Type: {mime_payload}\r\n\r\n".encode("utf-8"),
        payload,
        f"\r\n--{boundary}--\r\n".encode("utf-8"),
    ])
    url = f"{_DRIVE_UPLOAD_URL}?uploadType=multipart&fields=id,name,size,createdTime"
    raw = _gdrive_request(
        url, token, method="POST", data=body,
        content_type=f"multipart/related; boundary={boundary}", timeout=90,
    )
    info = json.loads(raw.decode("utf-8"))

    # Aplicar retención automática en Google Drive (solo borra excedentes antiguos del ERP)
    eliminados = 0
    keep = gdrive_status()["retention"]
    try:
        remotos = listar_backups_gdrive(limit=100)
        for viejo in remotos[keep:]:
            vid = viejo.get("id") or ""
            if _FILE_ID_RE.match(vid):
                _gdrive_request(f"{_DRIVE_FILES_URL}/{vid}", token, method="DELETE", timeout=20)
                eliminados += 1
    except Exception:
        logger.warning("No se pudo aplicar retención en Drive tras subir backup.", exc_info=True)

    return {
        "id": str(info.get("id") or ""),
        "name": str(info.get("name") or filename),
        "size_kb": round(len(payload) / 1024, 1),
        "encrypted": encrypted,
        "sha256": sha256_db,
        "pruned": eliminados,
    }


def descargar_backup_gdrive(file_id: str, filename: str = "") -> bytes:
    fid = validar_gdrive_file_id(file_id)
    token = _gdrive_access_token()
    fname = filename
    if not fname:
        meta_raw = _gdrive_request(f"{_DRIVE_FILES_URL}/{fid}?fields=name", token, method="GET")
        fname = str(json.loads(meta_raw.decode("utf-8")).get("name") or "")
    raw_bytes = _gdrive_request(f"{_DRIVE_FILES_URL}/{fid}?alt=media", token, method="GET", timeout=90)
    return extraer_payload_backup(raw_bytes, fname)


def limpiar_backups_locales_antiguos(backups_dir: Path | None = None, keep: Optional[int] = None) -> int:
    limit = keep if keep is not None else max(1, min(365, int(_env("ERP_LOCAL_BACKUP_RETENTION", "30") or "30")))
    bdir = Path(backups_dir or database.BACKUPS_DIR)
    if not bdir.exists():
        return 0
    archivos = sorted(bdir.glob("backup_*.db"), key=lambda x: x.stat().st_mtime, reverse=True)
    borrados = 0
    for viejo in archivos[limit:]:
        try:
            viejo.unlink()
            borrados += 1
        except OSError:
            pass
    return borrados


def ejecutar_auto_backup_programado(
    db_path: Path | None = None,
    backups_dir: Path | None = None,
) -> Dict[str, Any]:
    """Ejecuta auto-backup local (si toca por horario) + retención + subida automática a Drive."""
    target = Path(db_path or database.DB_PATH)
    res: Dict[str, Any] = {"local": None, "pruned_local": 0, "cloud": None, "cloud_error": ""}
    if not target.exists():
        return res

    local_dst = database.verificar_auto_backup(target, backups_dir)
    if local_dst:
        res["local"] = local_dst.name
    res["pruned_local"] = limpiar_backups_locales_antiguos(backups_dir)

    with database.db_session(target) as conn:
        cfg = database.get_config(conn)
        cloud_auto = cfg.get("backup_cloud_auto") == "1"
        st = gdrive_status()
        if not (cloud_auto and st["configured"]):
            return res
        # Subir si se acaba de generar auto-backup local O si nunca se ha subido / pasó el intervalo
        horas = max(1.0, database.cfg_float(cfg, "backup_auto_horas") or 24.0)
        ultimo_ok = cfg.get("backup_cloud_ultimo_ok") or ""
        toca_subir = bool(local_dst)
        if not toca_subir:
            if not ultimo_ok:
                toca_subir = True
            else:
                try:
                    prev = datetime.strptime(ultimo_ok[:19], "%Y-%m-%d %H:%M:%S")
                    toca_subir = (datetime.now() - prev).total_seconds() >= horas * 3600
                except ValueError:
                    toca_subir = True

    if not toca_subir:
        return res

    try:
        info = subir_backup_gdrive(target, label="auto")
        res["cloud"] = info
        ahora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with database.db_session(target) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('backup_cloud_ultimo_ok', ?)", (ahora,))
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('backup_cloud_ultimo_archivo', ?)", (info["name"],))
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('backup_cloud_ultimo_error', '')")
    except Exception as exc:
        err_txt = str(exc)[:240]
        res["cloud_error"] = err_txt
        logger.warning("Fallo en auto-backup a Google Drive: %s", err_txt)
        with database.db_session(target) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('backup_cloud_ultimo_error', ?)", (err_txt,))
    return res
