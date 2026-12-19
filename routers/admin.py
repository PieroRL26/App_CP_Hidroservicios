"""routers/admin.py - Login/Logout, Configuración de Empresa, Usuarios/Roles, Auditoría y Backups."""
from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

import security
from database import BACKUPS_DIR, DB_PATH, crear_backup, db_session, get_config, listar_backups, restaurar_backup, rows
from routers.deps import base_ctx, redir, require_module, templates

router = APIRouter()


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    with db_session() as conn:
        cfg = get_config(conn)
        return templates.TemplateResponse(request, "login.html", {
            "request": request,
            "cfg": cfg,
            "title": "Iniciar Sesión",
            "err": request.query_params.get("err", ""),
            "msg": request.query_params.get("msg", ""),
        })


@router.post("/login")
def post_login(request: Request, usuario: str = Form(...), password: str = Form(...)):
    with db_session() as conn:
        u = security.authenticate_user(conn, usuario, password)
        if not u:
            return redir("/login", err="Usuario o contraseña incorrectos.")
        token = security.sign_session(conn, {"id": u["id"], "usuario": u["usuario"], "rol": u["rol"]})
        security.log_audit(conn, u, "configuracion", "LOGIN", "usuario", u["id"],
                           f"Inicio de sesión de {u['usuario']} ({u['rol']})")
    resp = RedirectResponse(url="/", status_code=303)
    resp.set_cookie(security.SESSION_COOKIE, token, httponly=True, samesite="lax", max_age=86400 * 7)
    return resp


@router.get("/logout")
def logout():
    resp = RedirectResponse(url="/login?msg=Sesión+cerrada", status_code=303)
    resp.delete_cookie(security.SESSION_COOKIE)
    return resp


@router.get("/configuracion", response_class=HTMLResponse)
def configuracion_page(request: Request, modulo_filtro: str = "TODOS"):
    with db_session() as conn:
        user = require_module(request, conn, "configuracion")
        q = "SELECT * FROM audit_log"
        params = []
        if modulo_filtro and modulo_filtro != "TODOS":
            q += " WHERE modulo=?"
            params.append(modulo_filtro)
        q += " ORDER BY id DESC LIMIT 120"
        logs = rows(conn.execute(q, params))
        usuarios = rows(conn.execute("SELECT id, usuario, nombre, rol, activo FROM usuarios ORDER BY id"))
        ctx = base_ctx(request, "configuracion", "Configuración, Roles, Auditoría y Backups", conn, user)
        ctx.update({
            "usuarios": usuarios,
            "logs": logs,
            "modulo_filtro": modulo_filtro,
            "backups": listar_backups(),
            "ROLES": security.ROLES,
            "PERMISOS": security.PERMISOS_MODULO,
        })
        return templates.TemplateResponse(request, "configuracion.html", ctx)


@router.post("/configuracion/empresa")
def post_config_empresa(
    request: Request,
    nombre_comercial: str = Form(...),
    razon_social: str = Form(...),
    ruc: str = Form(...),
    ruc_fecha_obtencion: str = Form(""),
    direccion: str = Form(""),
    registro_sanitario: str = Form(...),
    fecha_instalacion: str = Form(""),
    fecha_inicio_operaciones: str = Form(""),
    capacidad_lph: str = Form("300"),
    vida_util_dias: str = Form("180"),
    uit: str = Form("5500"),
    auth_requerida: Optional[str] = Form(None),
):
    if len(ruc.strip()) != 11 or not ruc.strip().isdigit():
        return redir("/configuracion", err="El RUC debe tener exactamente 11 dígitos numéricos.")
    updates = {
        "nombre_comercial": nombre_comercial.strip(),
        "razon_social": razon_social.strip(),
        "ruc": ruc.strip(),
        "ruc_fecha_obtencion": ruc_fecha_obtencion.strip(),
        "direccion": direccion.strip(),
        "registro_sanitario": registro_sanitario.strip(),
        "fecha_instalacion": fecha_instalacion.strip(),
        "fecha_inicio_operaciones": fecha_inicio_operaciones.strip(),
        "capacidad_lph": capacidad_lph.strip() or "300",
        "vida_util_dias": vida_util_dias.strip() or "180",
        "uit": uit.strip() or "5500",
        "auth_requerida": "1" if auth_requerida else "0",
    }
    with db_session() as conn:
        user = require_module(request, conn, "configuracion")
        for k, v in updates.items():
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES (?, ?)", (k, v))
        security.log_audit(conn, user, "configuracion", "EDITAR", "config", "empresa",
                           f"Actualizó datos empresa: {updates['nombre_comercial']} · RUC {updates['ruc']} · DIGESA {updates['registro_sanitario']}")
    return redir("/configuracion", msg="Configuración de empresa y parámetros guardada.")


@router.post("/configuracion/usuario")
def post_crear_usuario(
    request: Request, usuario: str = Form(...), nombre: str = Form(...),
    rol: str = Form(...), password: str = Form(...),
):
    if rol not in security.ROLES:
        return redir("/configuracion", err="Rol inválido.")
    if len(password) < 4:
        return redir("/configuracion", err="La contraseña debe tener al menos 4 caracteres.")
    with db_session() as conn:
        user = require_module(request, conn, "configuracion")
        if conn.execute("SELECT id FROM usuarios WHERE usuario=?", (usuario.strip(),)).fetchone():
            return redir("/configuracion", err="Ese nombre de usuario ya existe.")
        uid = conn.execute(
            "INSERT INTO usuarios(usuario, nombre, hash, rol, activo) VALUES (?,?,?,?,1)",
            (usuario.strip(), nombre.strip(), security.hash_password(password), rol),
        ).lastrowid
        security.log_audit(conn, user, "configuracion", "CREAR", "usuario", uid,
                           f"Creó usuario {usuario.strip()} con rol {rol}")
    return redir("/configuracion", msg=f"Usuario {usuario} ({rol}) creado.")


@router.post("/configuracion/usuario/{uid}/toggle")
def post_toggle_usuario(request: Request, uid: int):
    with db_session() as conn:
        user = require_module(request, conn, "configuracion")
        if (user.get("rol") or "").upper() != "ADMIN":
            raise HTTPException(status_code=403, detail="Solo un Administrador puede modificar usuarios.")
        row = conn.execute("SELECT id, usuario, activo FROM usuarios WHERE id=?", (uid,)).fetchone()
        if not row:
            return redir("/configuracion", err="Usuario no encontrado.")
        if row["usuario"] == "admin":
            return redir("/configuracion", err="No se puede desactivar el usuario admin principal.")
        if row["id"] == user.get("id"):
            return redir("/configuracion", err="No puedes desactivar tu propio usuario mientras estás conectado.")
        nuevo = 0 if row["activo"] else 1
        conn.execute("UPDATE usuarios SET activo=? WHERE id=?", (nuevo, uid))
        security.log_audit(conn, user, "configuracion", "EDITAR", "usuario", uid,
                           f"{'Activó' if nuevo else 'Desactivó'} usuario {row['usuario']}")
    return redir("/configuracion", msg="Estado de usuario actualizado.")


@router.post("/configuracion/usuario/{uid}/password")
def post_cambiar_password_usuario(
    request: Request,
    uid: int,
    new_password: str = Form(...),
    confirm_password: str = Form(""),
):
    if len(new_password) < 4:
        return redir("/configuracion", err="La nueva contraseña debe tener al menos 4 caracteres.")
    if confirm_password and new_password != confirm_password:
        return redir("/configuracion", err="Las contraseñas no coinciden.")
    with db_session() as conn:
        user = require_module(request, conn, "configuracion")
        if (user.get("rol") or "").upper() != "ADMIN":
            raise HTTPException(status_code=403, detail="Solo un Administrador puede cambiar contraseñas.")
        row = conn.execute("SELECT id, usuario FROM usuarios WHERE id=?", (uid,)).fetchone()
        if not row:
            return redir("/configuracion", err="Usuario no encontrado.")
        conn.execute("UPDATE usuarios SET hash=? WHERE id=?", (security.hash_password(new_password), uid))
        security.log_audit(conn, user, "configuracion", "EDITAR", "usuario", uid,
                           f"Cambió la contraseña del usuario {row['usuario']}")
    return redir("/configuracion", msg=f"Contraseña actualizada para el usuario {row['usuario']}.")


@router.post("/configuracion/usuario/{uid}/eliminar")
def post_eliminar_usuario(request: Request, uid: int):
    with db_session() as conn:
        user = require_module(request, conn, "configuracion")
        if (user.get("rol") or "").upper() != "ADMIN":
            raise HTTPException(status_code=403, detail="Solo un Administrador puede eliminar usuarios.")
        row = conn.execute("SELECT id, usuario, rol, activo FROM usuarios WHERE id=?", (uid,)).fetchone()
        if not row:
            return redir("/configuracion", err="Usuario no encontrado.")
        if row["usuario"] == "admin":
            return redir("/configuracion", err="No se puede eliminar el usuario admin principal.")
        if row["id"] == user.get("id"):
            return redir("/configuracion", err="No puedes eliminar tu propio usuario mientras estás conectado.")
        if row["rol"] == "ADMIN" and row["activo"]:
            otros_admin = conn.execute(
                "SELECT COUNT(*) FROM usuarios WHERE rol='ADMIN' AND activo=1 AND id != ?", (uid,)
            ).fetchone()[0]
            if otros_admin == 0:
                return redir("/configuracion", err="Debe quedar al menos un administrador activo en el sistema.")
        conn.execute("DELETE FROM usuarios WHERE id=?", (uid,))
        security.log_audit(conn, user, "configuracion", "ELIMINAR", "usuario", uid,
                           f"Eliminó usuario {row['usuario']} ({row['rol']})")
    return redir("/configuracion", msg=f"Usuario {row['usuario']} eliminado correctamente.")


@router.post("/configuracion/backup/crear")
def post_crear_backup(request: Request, etiqueta: str = Form("manual")):
    with db_session() as conn:
        user = require_module(request, conn, "configuracion")
        dst = crear_backup(etiqueta)
        security.log_audit(conn, user, "configuracion", "BACKUP", "database", dst.name,
                           f"Generó respaldo {dst.name}")
    return redir("/configuracion", msg=f"Respaldo creado: {dst.name}")


@router.get("/configuracion/backup/descargar-actual")
def descargar_db_actual(request: Request):
    with db_session() as conn:
        user = require_module(request, conn, "configuracion")
        snap = crear_backup("descarga")
        security.log_audit(conn, user, "configuracion", "DESCARGAR", "database", snap.name,
                           "Descargó copia completa de erp_acqua.db")
    return FileResponse(snap, media_type="application/octet-stream", filename="erp_acqua_backup.db")


@router.get("/configuracion/backup/descargar/{filename}")
def descargar_backup(request: Request, filename: str):
    with db_session() as conn:
        require_module(request, conn, "configuracion")
    safe = Path(filename).name
    target = BACKUPS_DIR / safe
    if not target.exists():
        raise HTTPException(404, "Respaldo no encontrado.")
    return FileResponse(target, media_type="application/octet-stream", filename=safe)


@router.post("/configuracion/backup/restaurar")
async def post_restaurar_backup(
    request: Request, filename: Optional[str] = Form(None), archivo: Optional[UploadFile] = File(None),
):
    with db_session() as conn:
        user = require_module(request, conn, "configuracion")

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
            src = BACKUPS_DIR / safe
            pre = restaurar_backup(src)
            origen = safe
        else:
            return redir("/configuracion", err="Seleccione un respaldo existente o suba un archivo .db.")

        with db_session() as conn:
            security.log_audit(conn, user, "configuracion", "RESTAURAR", "database", origen,
                               f"Restauró BD desde {origen} (respaldo previo: {pre.name})")
        return redir("/configuracion", msg=f"Base de datos restaurada desde {origen}. Respaldo previo: {pre.name}")
    except Exception as e:
        return redir("/configuracion", err=f"Error al restaurar respaldo: {e}")


@router.post("/configuracion/auditoria/limpiar")
def post_limpiar_auditoria(
    request: Request,
    confirmacion: str = Form(""),
    antes_de: str = Form(""),
):
    if confirmacion.strip().upper() != "LIMPIAR":
        return redir("/configuracion", err="Escribe LIMPIAR en mayúsculas para depurar el log de auditoría.")
    antes_de = (antes_de or "").strip()
    with db_session() as conn:
        user = require_module(request, conn, "configuracion")
        if antes_de:
            borrados = conn.execute(
                "DELETE FROM audit_log WHERE substr(fecha_hora, 1, 10) < ?",
                (antes_de[:10],),
            ).rowcount
            detalle = f"Depuró {borrados} log(s) anteriores a {antes_de[:10]}"
        else:
            borrados = conn.execute("DELETE FROM audit_log").rowcount
            detalle = f"Limpió historial completo de auditoría ({borrados} registros previos)"
        security.log_audit(conn, user, "configuracion", "LIMPIAR", "audit_log", str(borrados), detalle)
    return redir("/configuracion", msg=f"{detalle}.")
