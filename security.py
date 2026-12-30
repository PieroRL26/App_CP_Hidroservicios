"""
security.py - Autenticación, Control de Roles (RBAC), Rate Limiting y Log de Auditoría.

Roles soportados:
  * ADMIN    : Acceso total (incluye Tributación SUNAT, Finanzas, Usuarios, Backups, Precios).
  * OPERADOR : Planta (Producción 300 LPH, Inventario, Calidad, Activos/Mantenimiento, Docs sanitarios).
  * VENTAS   : Comercial (Ventas, Clientes CRM, Radar 2.0, Hoja de Ruta, WhatsApp Booster, lectura productos).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import sys
import threading
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROLES: Tuple[str, ...] = ("ADMIN", "OPERADOR", "VENTAS", "REPARTIDOR")

PERMISOS_MODULO: Dict[str, set] = {
    "ADMIN": {
        "dashboard", "produccion", "inventario", "calidad", "activos",
        "ventas", "cotizaciones", "hielo", "clientes", "radar", "logistica", "whatsapp",
        "productos", "productos_admin", "comprobantes", "compras", "finanzas", "tributario",
        "configuracion", "backups", "documentos",
    },
    "OPERADOR": {
        "dashboard", "produccion", "inventario", "calidad", "activos", "productos", "documentos",
    },
    "VENTAS": {
        "dashboard", "ventas", "cotizaciones", "hielo", "clientes", "radar", "logistica", "whatsapp", "productos", "comprobantes",
    },
    "REPARTIDOR": {
        "logistica",
    },
}

SESSION_COOKIE = "acqua_session"
CSRF_COOKIE = "acqua_csrf"
PBKDF2_ITERS = 600_000
LEGACY_PBKDF2_ITERS = 100_000
SESSION_TTL_SECONDS = int(os.environ.get("ERP_SESSION_TTL_SECONDS", str(86400 * 7)))

# Rate limiting en memoria (acotado para no consumir RAM excesiva en servidor de 3.3 GB)
_RATE_LOCK = threading.Lock()
_LOGIN_FAILS_IP: Dict[str, List[float]] = defaultdict(list)
_LOGIN_FAILS_PAIR: Dict[str, List[float]] = defaultdict(list)
_LOGIN_FAILS_USER: Dict[str, List[float]] = defaultdict(list)
_PUBLIC_API_HITS: Dict[str, List[float]] = defaultdict(list)
_WEB_PUBLISH_HITS: Dict[str, List[float]] = defaultdict(list)

LOGIN_WINDOW_SEC = 300
LOGIN_MAX_IP = 10
LOGIN_MAX_PAIR = 6
LOGIN_MAX_USER = 15
PUBLIC_API_WINDOW_SEC = 60
PUBLIC_API_MAX_HITS = 60
WEB_PUBLISH_WINDOW_SEC = 300
WEB_PUBLISH_MAX_HITS = 5
_MAX_RATE_KEYS = 2000


def is_production() -> bool:
    return os.environ.get("ERP_ENV", "development").strip().lower() == "production"


def _prune_bucket(bucket: Dict[str, List[float]], window: float, now: float) -> None:
    if len(bucket) <= _MAX_RATE_KEYS:
        return
    expired = [k for k, ts in bucket.items() if not ts or (now - ts[-1]) >= window]
    for k in expired:
        bucket.pop(k, None)
    if len(bucket) > _MAX_RATE_KEYS:
        for k in list(bucket.keys())[: len(bucket) - _MAX_RATE_KEYS]:
            bucket.pop(k, None)


def reset_rate_limits() -> None:
    with _RATE_LOCK:
        _LOGIN_FAILS_IP.clear()
        _LOGIN_FAILS_PAIR.clear()
        _LOGIN_FAILS_USER.clear()
        _PUBLIC_API_HITS.clear()
        _WEB_PUBLISH_HITS.clear()


def is_login_rate_limited(ip: str, usuario: str) -> bool:
    now = time.monotonic()
    ip_k = (ip or "unknown")[:64]
    usr_k = (usuario or "").strip().lower()[:64]
    pair_k = f"{ip_k}|{usr_k}"
    with _RATE_LOCK:
        for bucket, key, limit in (
            (_LOGIN_FAILS_IP, ip_k, LOGIN_MAX_IP),
            (_LOGIN_FAILS_PAIR, pair_k, LOGIN_MAX_PAIR),
            (_LOGIN_FAILS_USER, usr_k, LOGIN_MAX_USER),
        ):
            if not key:
                continue
            rec = [t for t in bucket.get(key, []) if (now - t) < LOGIN_WINDOW_SEC]
            if rec:
                bucket[key] = rec
            else:
                bucket.pop(key, None)
            if len(rec) >= limit:
                return True
        return False


def record_login_failure(ip: str, usuario: str) -> None:
    now = time.monotonic()
    ip_k = (ip or "unknown")[:64]
    usr_k = (usuario or "").strip().lower()[:64]
    pair_k = f"{ip_k}|{usr_k}"
    with _RATE_LOCK:
        for bucket, key in (
            (_LOGIN_FAILS_IP, ip_k),
            (_LOGIN_FAILS_PAIR, pair_k),
            (_LOGIN_FAILS_USER, usr_k),
        ):
            if not key:
                continue
            _prune_bucket(bucket, LOGIN_WINDOW_SEC, now)
            rec = [t for t in bucket.get(key, []) if (now - t) < LOGIN_WINDOW_SEC]
            rec.append(now)
            bucket[key] = rec


def clear_login_failures(ip: str, usuario: str) -> None:
    ip_k = (ip or "unknown")[:64]
    usr_k = (usuario or "").strip().lower()[:64]
    pair_k = f"{ip_k}|{usr_k}"
    with _RATE_LOCK:
        _LOGIN_FAILS_PAIR.pop(pair_k, None)
        _LOGIN_FAILS_USER.pop(usr_k, None)


def check_public_api_rate_limit(ip: str) -> bool:
    """Devuelve True si la petición está permitida, False si excede el límite."""
    now = time.monotonic()
    ip_k = (ip or "unknown")[:64]
    with _RATE_LOCK:
        _prune_bucket(_PUBLIC_API_HITS, PUBLIC_API_WINDOW_SEC, now)
        rec = [t for t in _PUBLIC_API_HITS.get(ip_k, []) if (now - t) < PUBLIC_API_WINDOW_SEC]
        if len(rec) >= PUBLIC_API_MAX_HITS:
            _PUBLIC_API_HITS[ip_k] = rec
            return False
        rec.append(now)
        _PUBLIC_API_HITS[ip_k] = rec
        return True


def check_web_publish_rate_limit(key: str = "global") -> bool:
    """Limita el disparo del botón Publicar en la Web (máx. 5 cada 5 minutos)."""
    now = time.monotonic()
    k = (key or "global")[:64]
    with _RATE_LOCK:
        _prune_bucket(_WEB_PUBLISH_HITS, WEB_PUBLISH_WINDOW_SEC, now)
        rec = [t for t in _WEB_PUBLISH_HITS.get(k, []) if (now - t) < WEB_PUBLISH_WINDOW_SEC]
        if len(rec) >= WEB_PUBLISH_MAX_HITS:
            _WEB_PUBLISH_HITS[k] = rec
            return False
        rec.append(now)
        _WEB_PUBLISH_HITS[k] = rec
        return True


def hash_password(password: str, salt: Optional[str] = None, iters: int = PBKDF2_ITERS) -> str:
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), int(iters))
    return f"pbkdf2_sha256${int(iters)}${salt}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    if not stored or "$" not in stored:
        return False
    parts = stored.split("$")
    if parts[0] != "pbkdf2_sha256":
        return False
    try:
        if len(parts) == 3:
            _, salt, expected = parts
            iters = LEGACY_PBKDF2_ITERS
        elif len(parts) == 4:
            _, iters_str, salt, expected = parts
            iters = int(iters_str)
            if iters < 10_000 or iters > 2_000_000:
                return False
        else:
            return False
    except (TypeError, ValueError):
        return False
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), iters)
    return hmac.compare_digest(dk.hex(), expected)


def needs_rehash(stored: str) -> bool:
    if not stored:
        return True
    parts = stored.split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
        return True
    try:
        return int(parts[1]) < PBKDF2_ITERS
    except ValueError:
        return True


# Hash dummy para mitigar enumeración de usuarios por timing en authenticate_user
_DUMMY_HASH = hash_password(secrets.token_urlsafe(24))


def _get_secret(conn: Optional[sqlite3.Connection] = None) -> str:
    """Obtiene el secreto HMAC de sesiones fuera de SQLite (env var o archivo 0600 local)."""
    env_secret = os.environ.get("ERP_SESSION_SECRET", "").strip()
    if len(env_secret) >= 32:
        return env_secret
    import database
    secret_file = Path(database.DB_PATH).resolve().parent / ".session_secret"
    if secret_file.exists():
        val = secret_file.read_text(encoding="utf-8").strip()
        if len(val) >= 32:
            return val
    secret_file.parent.mkdir(parents=True, exist_ok=True)
    secret = secrets.token_hex(32)
    try:
        fd = os.open(str(secret_file), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(secret)
    except OSError:
        # En entorno con FS solo lectura sin ERP_SESSION_SECRET, genera secreto efímero en memoria
        return secrets.token_hex(32)
    return secret


def sign_session(conn: sqlite3.Connection, payload: Dict[str, Any]) -> str:
    now = int(time.time())
    ttl = max(300, int(os.environ.get("ERP_SESSION_TTL_SECONDS", str(SESSION_TTL_SECONDS))))
    data = dict(payload)
    data["iat"] = now
    data["exp"] = now + ttl
    secret = _get_secret(conn).encode("utf-8")
    raw = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("ascii")
    sig = hmac.new(secret, b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def unsign_session(conn: sqlite3.Connection, token: Optional[str]) -> Optional[Dict[str, Any]]:
    if not token or "." not in token:
        return None
    b64, sig = token.rsplit(".", 1)
    secret = _get_secret(conn).encode("utf-8")
    expected = hmac.new(secret, b64.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        raw = base64.urlsafe_b64decode(b64.encode("ascii"))
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            return None
        exp = data.get("exp")
        if not isinstance(exp, (int, float)) or time.time() > float(exp):
            return None
        return data
    except Exception:
        return None


def ensure_default_users(conn: sqlite3.Connection) -> None:
    if conn.execute("SELECT COUNT(*) FROM usuarios").fetchone()[0] > 0:
        return
    if is_production():
        admin_pwd = (os.environ.get("ERP_ADMIN_PASSWORD") or "").strip()
        if len(admin_pwd) < 8:
            admin_pwd = secrets.token_urlsafe(16)
            print(
                f"[ACQUA ERP SECURITY] Usuario inicial 'admin' creado con clave temporal: {admin_pwd} "
                "(Define ERP_ADMIN_PASSWORD en .env y cámbiala tras ingresar).",
                file=sys.stderr,
                flush=True,
            )
        conn.execute(
            "INSERT OR IGNORE INTO usuarios(usuario, nombre, hash, rol, activo, session_version) VALUES (?,?,?,?,1,1)",
            ("admin", "Administrador General", hash_password(admin_pwd), "ADMIN"),
        )
        return

    defaults = [
        ("admin", "Administrador General", "admin123", "ADMIN"),
        ("operador", "Operador Planta 300 LPH", "operador123", "OPERADOR"),
        ("ventas", "Ejecutivo Comercial", "ventas123", "VENTAS"),
    ]
    for usr, nom, pwd, rol in defaults:
        conn.execute(
            "INSERT OR IGNORE INTO usuarios(usuario, nombre, hash, rol, activo, session_version) VALUES (?,?,?,?,1,1)",
            (usr, nom, hash_password(pwd), rol),
        )


def authenticate_user(conn: sqlite3.Connection, usuario: str, password: str) -> Optional[Dict[str, Any]]:
    row = conn.execute(
        "SELECT id, usuario, nombre, hash, rol, activo, COALESCE(session_version, 1) AS session_version "
        "FROM usuarios WHERE usuario = ?",
        ((usuario or "").strip(),),
    ).fetchone()
    if not row or not row["activo"]:
        verify_password(password or "", _DUMMY_HASH)
        return None
    if not verify_password(password or "", row["hash"]):
        return None
    if needs_rehash(row["hash"]):
        conn.execute("UPDATE usuarios SET hash=? WHERE id=?", (hash_password(password), row["id"]))
    return {
        "id": row["id"],
        "usuario": row["usuario"],
        "nombre": row["nombre"],
        "rol": row["rol"],
        "session_version": int(row["session_version"] or 1),
    }


def can_access(rol: str, modulo: str) -> bool:
    return modulo in PERMISOS_MODULO.get((rol or "").upper(), set())


def log_audit(
    conn: sqlite3.Connection,
    user: Optional[Dict[str, Any]],
    modulo: str,
    accion: str,
    entidad: str,
    entidad_id: Any,
    resumen: str,
    detalle: Any = None,
) -> None:
    usr = (user or {}).get("usuario") or "sistema"
    rol = (user or {}).get("rol") or "ADMIN"
    det_str = detalle if isinstance(detalle, str) else (json.dumps(detalle, ensure_ascii=False) if detalle is not None else "")
    conn.execute(
        "INSERT INTO audit_log(fecha_hora, usuario, rol, modulo, accion, entidad, entidad_id, resumen, detalle) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            usr,
            rol,
            modulo,
            accion.upper(),
            entidad,
            str(entidad_id or ""),
            resumen,
            det_str[:2000],
        ),
    )
