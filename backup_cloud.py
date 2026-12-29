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

import base64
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
_MIN_KEEP_SAFETY = 3
_FILE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,128}$")
_GH_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_GH_FNAME_RE = re.compile(r"^acqua_erp_backup_([0-9]{8}_[0-9]{6})_[A-Za-z0-9_-]{1,24}\.db\.gz\.enc$")
_GH_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_TOKEN_URL = "https://oauth2.googleapis.com/token"
_DRIVE_FILES_URL = "https://www.googleapis.com/drive/v3/files"
_DRIVE_UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files"
_GH_API_URL = "https://api.github.com"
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


def github_backup_status() -> Dict[str, Any]:
    token = _env("ERP_GH_BACKUP_TOKEN")
    repo = _env("ERP_GH_BACKUP_REPO")
    branch = _env("ERP_GH_BACKUP_BRANCH", "main") or "main"
    enc_key = _env("ERP_BACKUP_ENCRYPTION_KEY")
    repo_ok = bool(repo and _GH_REPO_RE.match(repo))
    missing = []
    if not token:
        missing.append("ERP_GH_BACKUP_TOKEN")
    if not repo_ok:
        missing.append("ERP_GH_BACKUP_REPO")
    if not enc_key:
        missing.append("ERP_BACKUP_ENCRYPTION_KEY")
    return {
        "configured": bool(token and repo_ok and enc_key),
        "missing_vars": missing,
        "repo": repo,
        "branch": branch,
        "encrypted": bool(enc_key),
    }


def _parse_backup_dt(filename: str) -> Optional[datetime]:
    m = _GH_FNAME_RE.match(filename or "")
    if not m:
        m2 = re.search(r"([0-9]{8}_[0-9]{6})", filename or "")
        stamp = m2.group(1) if m2 else ""
    else:
        stamp = m.group(1)
    if not stamp:
        return None
    try:
        return datetime.strptime(stamp, "%Y%m%d_%H%M%S")
    except ValueError:
        return None


def _gh_request(
    url: str,
    token: str,
    method: str = "GET",
    body_dict: Optional[Dict[str, Any]] = None,
    accept: str = "application/vnd.github+json",
    timeout: int = 45,
) -> bytes:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": accept,
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "ACQUA-Nova-ERP-Backup",
    }
    data = None
    if body_dict is not None:
        data = json.dumps(body_dict).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"GitHub API respondió HTTP {exc.code}.") from exc


def _verificar_repo_privado(repo: str, token: str) -> None:
    if not _GH_REPO_RE.match(repo or ""):
        raise ValueError("ERP_GH_BACKUP_REPO debe tener el formato usuario/repositorio.")
    raw = _gh_request(f"{_GH_API_URL}/repos/{repo}", token, method="GET", timeout=20)
    info = json.loads(raw.decode("utf-8"))
    if info.get("private") is not True:
        raise ValueError(
            "El repositorio de backups en GitHub DEBE ser PRIVADO (actualmente es público). "
            "Se canceló la subida por seguridad."
        )


def preparar_payload_backup(
    db_path: Path | None = None,
    label: str = "auto",
    require_encryption: bool = False,
) -> Tuple[str, bytes, bool, str]:
    """Genera snapshot SQLite consistente, lo comprime (gzip) y lo cifra con Fernet si hay clave."""
    src = Path(db_path or database.DB_PATH)
    if not src.exists():
        raise ValueError("La base de datos actual no existe.")

    enc_key = _env("ERP_BACKUP_ENCRYPTION_KEY")
    if require_encryption and not enc_key:
        raise ValueError(
            "Para subir respaldos a GitHub debes configurar ERP_BACKUP_ENCRYPTION_KEY (cifrado AES obligatorio)."
        )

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


def listar_backups_github() -> List[Dict[str, Any]]:
    st = github_backup_status()
    if not st["configured"]:
        raise RuntimeError("Backup en GitHub no configurado. Faltan: " + ", ".join(st["missing_vars"]))
    token = _env("ERP_GH_BACKUP_TOKEN")
    repo = st["repo"]
    branch = urllib.parse.quote(st["branch"], safe="")
    url = f"{_GH_API_URL}/repos/{repo}/contents/backups?ref={branch}"
    try:
        raw = _gh_request(url, token, method="GET", timeout=25)
    except RuntimeError as exc:
        if "HTTP 404" in str(exc):
            return []
        raise
    items = json.loads(raw.decode("utf-8"))
    if not isinstance(items, list):
        return []
    ahora = datetime.now()
    out: List[Dict[str, Any]] = []
    for it in items:
        fname = str(it.get("name") or "")
        if not _GH_FNAME_RE.match(fname):
            continue
        dt = _parse_backup_dt(fname)
        age_days = max(0, (ahora - dt).days) if dt else 0
        out.append({
            "name": fname,
            "sha": str(it.get("sha") or ""),
            "size_kb": round(int(it.get("size") or 0) / 1024, 1),
            "created": dt.strftime("%Y-%m-%d %H:%M:%S") if dt else "—",
            "age_days": age_days,
            "encrypted": True,
        })
    out.sort(key=lambda x: x["name"], reverse=True)
    return out


def eliminar_backup_github(filename: str, sha: str) -> None:
    st = github_backup_status()
    if not st["configured"]:
        raise RuntimeError("Backup en GitHub no configurado.")
    fname = (filename or "").strip()
    if not _GH_FNAME_RE.match(fname):
        raise ValueError("Nombre de archivo de backup inválido.")
    sha_ok = (sha or "").strip()
    if not _GH_SHA_RE.match(sha_ok):
        raise ValueError("SHA de archivo de backup inválido.")
    token = _env("ERP_GH_BACKUP_TOKEN")
    repo = st["repo"]
    url = f"{_GH_API_URL}/repos/{repo}/contents/backups/{fname}"
    _gh_request(
        url, token, method="DELETE",
        body_dict={"message": f"chore(backup): prune {fname}", "sha": sha_ok, "branch": st["branch"]},
        timeout=25,
    )


def podar_backups_github(max_dias: int = 30, max_copias: int = 30) -> int:
    """Elimina respaldos remotos antiguos por días y cantidad, preservando siempre mín. 3 copias."""
    dias_lim = max(1, min(3650, int(max_dias or 30)))
    copias_lim = max(_MIN_KEEP_SAFETY, min(365, int(max_copias or 30)))
    remotos = listar_backups_github()
    eliminados = 0
    for idx, b in enumerate(remotos):
        if idx < _MIN_KEEP_SAFETY:
            continue
        if idx >= copias_lim or int(b.get("age_days") or 0) > dias_lim:
            try:
                eliminar_backup_github(b["name"], b["sha"])
                eliminados += 1
            except Exception:
                logger.warning("No se pudo eliminar backup antiguo %s en GitHub.", b.get("name"), exc_info=True)
    return eliminados


def subir_backup_github(
    db_path: Path | None = None,
    label: str = "auto",
    max_dias: int = 30,
    max_copias: int = 30,
) -> Dict[str, Any]:
    st = github_backup_status()
    if not st["configured"]:
        raise RuntimeError("Backup en GitHub no configurado. Faltan: " + ", ".join(st["missing_vars"]))
    token = _env("ERP_GH_BACKUP_TOKEN")
    repo = st["repo"]
    _verificar_repo_privado(repo, token)

    filename, payload, encrypted, sha256_db = preparar_payload_backup(
        db_path, label, require_encryption=True
    )
    b64_content = base64.b64encode(payload).decode("ascii")
    url = f"{_GH_API_URL}/repos/{repo}/contents/backups/{filename}"
    _gh_request(
        url, token, method="PUT",
        body_dict={
            "message": f"backup: {filename} (sha256={sha256_db[:12]})",
            "content": b64_content,
            "branch": st["branch"],
        },
        timeout=90,
    )
    pruned = 0
    try:
        pruned = podar_backups_github(max_dias=max_dias, max_copias=max_copias)
    except Exception:
        logger.warning("No se pudo aplicar retención en GitHub tras subir backup.", exc_info=True)
    return {
        "name": filename,
        "size_kb": round(len(payload) / 1024, 1),
        "encrypted": encrypted,
        "sha256": sha256_db,
        "pruned": pruned,
    }


def descargar_backup_github(filename: str) -> bytes:
    st = github_backup_status()
    if not st["configured"]:
        raise RuntimeError("Backup en GitHub no configurado.")
    fname = (filename or "").strip()
    if not _GH_FNAME_RE.match(fname):
        raise ValueError("Nombre de archivo de backup inválido.")
    token = _env("ERP_GH_BACKUP_TOKEN")
    repo = st["repo"]
    branch = urllib.parse.quote(st["branch"], safe="")
    url = f"{_GH_API_URL}/repos/{repo}/contents/backups/{fname}?ref={branch}"
    raw_bytes = _gh_request(url, token, method="GET", accept="application/vnd.github.raw", timeout=90)
    return extraer_payload_backup(raw_bytes, fname)


def limpiar_backups_locales_antiguos(
    backups_dir: Path | None = None,
    keep: Optional[int] = None,
    max_dias: Optional[int] = None,
) -> int:
    limit = max(_MIN_KEEP_SAFETY, min(365, int(keep if keep is not None else (_env("ERP_LOCAL_BACKUP_RETENTION", "30") or "30"))))
    dias_lim = max(1, min(3650, int(max_dias))) if max_dias is not None else None
    bdir = Path(backups_dir or database.BACKUPS_DIR)
    if not bdir.exists():
        return 0
    archivos = sorted(bdir.glob("backup_*.db"), key=lambda x: x.stat().st_mtime, reverse=True)
    ahora = datetime.now()
    borrados = 0
    for idx, viejo in enumerate(archivos):
        if idx < _MIN_KEEP_SAFETY:
            continue
        dt = _parse_backup_dt(viejo.name) or datetime.fromtimestamp(viejo.stat().st_mtime)
        excede_dias = (dias_lim is not None) and ((ahora - dt).days > dias_lim)
        if idx >= limit or excede_dias:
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
    """Ejecuta auto-backup local + retención por antigüedad/copias + subida cifrada a GitHub Privado (o Drive)."""
    target = Path(db_path or database.DB_PATH)
    res: Dict[str, Any] = {"local": None, "pruned_local": 0, "cloud": None, "cloud_error": ""}
    if not target.exists():
        return res

    local_dst = database.verificar_auto_backup(target, backups_dir)
    if local_dst:
        res["local"] = local_dst.name

    with database.db_session(target) as conn:
        cfg = database.get_config(conn)
        max_dias = max(3, min(365, int(database.cfg_float(cfg, "backup_retencion_dias") or 30)))
        max_copias = max(_MIN_KEEP_SAFETY, min(365, int(database.cfg_float(cfg, "backup_retencion_copias") or 30)))
        cloud_auto = cfg.get("backup_cloud_auto") == "1"
        horas = max(1.0, database.cfg_float(cfg, "backup_auto_horas") or 24.0)
        ultimo_ok = cfg.get("backup_cloud_ultimo_ok") or ""

    res["pruned_local"] = limpiar_backups_locales_antiguos(backups_dir, keep=max_copias, max_dias=max_dias)

    gh_st = github_backup_status()
    gd_st = gdrive_status()
    if not (cloud_auto and (gh_st["configured"] or gd_st["configured"])):
        return res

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
        if gh_st["configured"]:
            info = subir_backup_github(target, label="auto", max_dias=max_dias, max_copias=max_copias)
            proveedor = "GitHub Privado"
        else:
            info = subir_backup_gdrive(target, label="auto")
            proveedor = "Google Drive"
        res["cloud"] = info
        ahora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with database.db_session(target) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('backup_cloud_ultimo_ok', ?)", (ahora,))
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('backup_cloud_ultimo_archivo', ?)", (info["name"],))
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('backup_cloud_ultimo_proveedor', ?)", (proveedor,))
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('backup_cloud_ultimo_error', '')")
    except Exception as exc:
        err_txt = str(exc)[:240]
        res["cloud_error"] = err_txt
        logger.warning("Fallo en auto-backup cloud: %s", err_txt)
        with database.db_session(target) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('backup_cloud_ultimo_error', ?)", (err_txt,))
    return res
