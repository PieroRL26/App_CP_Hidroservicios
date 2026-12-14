"""
security.py - Autenticación, Control de Roles (RBAC) y Log de Auditoría.

Roles soportados:
  * ADMIN    : Acceso total (incluye Tributación SUNAT, Finanzas, Usuarios, Backups).
  * OPERADOR : Planta (Producción 300 LPH, Inventario, Calidad, Activos/Mantenimiento, Docs).
  * VENTAS   : Comercial (Ventas, Clientes CRM, Radar 2.0, Hoja de Ruta, WhatsApp Booster).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import sqlite3
from datetime import datetime
from typing import Any, Dict, Optional, Tuple

ROLES: Tuple[str, ...] = ("ADMIN", "OPERADOR", "VENTAS")

PERMISOS_MODULO: Dict[str, set] = {
    "ADMIN": {
        "dashboard", "produccion", "inventario", "calidad", "activos",
        "ventas", "clientes", "radar", "logistica", "whatsapp",
        "productos", "comprobantes", "compras", "finanzas", "tributario",
        "configuracion", "backups", "documentos",
    },
    "OPERADOR": {
        "dashboard", "produccion", "inventario", "calidad", "activos", "productos", "documentos",
    },
    "VENTAS": {
        "dashboard", "ventas", "clientes", "radar", "logistica", "whatsapp", "productos", "comprobantes",
    },
}

SESSION_COOKIE = "acqua_session"


def hash_password(password: str, salt: Optional[str] = None) -> str:
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 100_000)
    return f"pbkdf2_sha256${salt}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    if not stored or "$" not in stored:
        return False
    parts = stored.split("$")
    if len(parts) != 3 or parts[0] != "pbkdf2_sha256":
        return False
    _, salt, expected = parts
    candidate = hash_password(password, salt).split("$")[2]
    return hmac.compare_digest(candidate, expected)


def _get_secret(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT valor FROM config WHERE clave='session_secret'").fetchone()
    if row and row["valor"]:
        return row["valor"]
    secret = secrets.token_hex(32)
    conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('session_secret', ?)", (secret,))
    return secret


def sign_session(conn: sqlite3.Connection, payload: Dict[str, Any]) -> str:
    secret = _get_secret(conn).encode("utf-8")
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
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
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def ensure_default_users(conn: sqlite3.Connection) -> None:
    if conn.execute("SELECT COUNT(*) FROM usuarios").fetchone()[0] > 0:
        return
    defaults = [
        ("admin", "Administrador General", "admin123", "ADMIN"),
        ("operador", "Operador Planta 300 LPH", "operador123", "OPERADOR"),
        ("ventas", "Ejecutivo Comercial", "ventas123", "VENTAS"),
    ]
    for usr, nom, pwd, rol in defaults:
        conn.execute(
            "INSERT OR IGNORE INTO usuarios(usuario, nombre, hash, rol, activo) VALUES (?,?,?,?,1)",
            (usr, nom, hash_password(pwd), rol),
        )


def authenticate_user(conn: sqlite3.Connection, usuario: str, password: str) -> Optional[Dict[str, Any]]:
    row = conn.execute(
        "SELECT id, usuario, nombre, hash, rol, activo FROM usuarios WHERE usuario = ?",
        ((usuario or "").strip(),),
    ).fetchone()
    if not row or not row["activo"]:
        return None
    if not verify_password(password, row["hash"]):
        return None
    return {"id": row["id"], "usuario": row["usuario"], "nombre": row["nombre"], "rol": row["rol"]}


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
