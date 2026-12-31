"""routers/admin.py - Login/Logout, Configuración de Empresa, Usuarios/Roles, Auditoría y Backups."""
from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from starlette.background import BackgroundTask

import security
from database import BACKUPS_DIR, crear_backup, db_session, get_config, listar_backups, restaurar_backup, rows
from models import APP_VERSION
from routers.deps import base_ctx, read_upload_limited, redir, require_module, templates

logger = logging.getLogger(__name__)
router = APIRouter()

_MAX_BACKUP_BYTES = 50 * 1024 * 1024


def _client_ip(request: Request) -> str:
    return (request.client.host if request.client else "unknown")[:64]


def _is_https(request: Request) -> bool:
    return (
        request.url.scheme == "https"
        or (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower() == "https"
    )


def _unlink_quiet(path: Path) -> None:
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    csrf_token = getattr(request.state, "csrf_token", "") or request.cookies.get(security.CSRF_COOKIE, "")
    with db_session() as conn:
        cfg = get_config(conn)
        return templates.TemplateResponse(request, "login.html", {
            "request": request,
            "cfg": cfg,
            "APP_VERSION": APP_VERSION,
            "title": "Iniciar Sesión",
            "csrf_token": csrf_token,
            "err": request.query_params.get("err", ""),
            "msg": request.query_params.get("msg", ""),
        })


@router.post("/login")
def post_login(request: Request, usuario: str = Form(...), password: str = Form(...)):
    ip = _client_ip(request)
    usr_clean = (usuario or "").strip()[:64]
    if security.is_login_rate_limited(ip, usr_clean):
        with db_session() as conn:
            security.log_audit(
                conn,
                {"usuario": usr_clean or "desconocido", "rol": "ANON"},
                "configuracion",
                "LOGIN_BLOQUEADO",
                "usuario",
                usr_clean,
                f"Bloqueo temporal por intentos fallidos desde {ip}",
            )
        return redir("/login", err="Demasiados intentos fallidos. Espera 5 minutos antes de volver a intentar.")

    with db_session() as conn:
        u = security.authenticate_user(conn, usr_clean, password)
        if not u:
            security.record_login_failure(ip, usr_clean)
            security.log_audit(
                conn,
                {"usuario": usr_clean or "desconocido", "rol": "ANON"},
                "configuracion",
                "LOGIN_FALLIDO",
                "usuario",
                usr_clean,
                f"Intento fallido de inicio de sesión desde {ip}",
            )
            return redir("/login", err="Usuario o contraseña incorrectos.")
        security.clear_login_failures(ip, usr_clean)
        token = security.sign_session(conn, {
            "id": u["id"],
            "usuario": u["usuario"],
            "rol": u["rol"],
            "sv": u.get("session_version", 1),
        })
        security.log_audit(conn, u, "configuracion", "LOGIN", "usuario", u["id"],
                           f"Inicio de sesión de {u['usuario']} ({u['rol']}) desde {ip}")
    destino = "/logistica" if (u.get("rol") or "").upper() == "REPARTIDOR" else "/"
    resp = RedirectResponse(url=destino, status_code=303)
    resp.set_cookie(
        security.SESSION_COOKIE,
        token,
        httponly=True,
        samesite="lax",
        secure=(security.is_production() or _is_https(request)),
        max_age=security.SESSION_TTL_SECONDS,
        path="/",
    )
    return resp


def _perform_logout(request: Request) -> RedirectResponse:
    token = request.cookies.get(security.SESSION_COOKIE)
    with db_session() as conn:
        sess = security.unsign_session(conn, token)
        if sess and sess.get("id"):
            conn.execute(
                "UPDATE usuarios SET session_version = COALESCE(session_version, 1) + 1 WHERE id=?",
                (sess["id"],),
            )
    resp = RedirectResponse(url="/login?msg=Sesión+cerrada", status_code=303)
    resp.delete_cookie(security.SESSION_COOKIE, path="/")
    return resp


@router.post("/logout")
def logout_post(request: Request):
    return _perform_logout(request)


@router.get("/logout")
def logout_get():
    # Evita Logout CSRF por GET; el menú usa POST /logout.
    return RedirectResponse(url="/", status_code=303)


@router.get("/configuracion", response_class=HTMLResponse)
@router.get("/ajustes", response_class=HTMLResponse)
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
        from services import diagnosticar_salud_datos
        ctx.update({
            "usuarios": usuarios,
            "logs": logs,
            "modulo_filtro": modulo_filtro,
            "backups": listar_backups(),
            "salud_datos": diagnosticar_salud_datos(conn),
            "ROLES": security.ROLES,
            "PERMISOS": security.PERMISOS_MODULO,
            "github_sync_configurado": bool((os.environ.get("ERP_GITHUB_DISPATCH_TOKEN") or "").strip()),
            "github_web_repo": (os.environ.get("ERP_GITHUB_WEB_REPO") or "PieroRL26/web-planta-de-agua").strip(),
        })
        return templates.TemplateResponse(request, "configuracion.html", ctx)


@router.post("/configuracion/salud/reparar")
def post_reparar_salud_datos(request: Request):
    from services import reparar_salud_datos_seguro

    bk_name = ""
    try:
        bk_path = crear_backup("pre_reparacion_salud")
        bk_name = bk_path.name
    except Exception:
        bk_name = ""
    with db_session() as conn:
        user = require_module(request, conn, "configuracion")
        res = reparar_salud_datos_seguro(conn)
        security.log_audit(
            conn, user, "configuracion", "REPARAR_SALUD", "sistema", "salud",
            f"Kardex corregidos={res['kardex_corregidos']} · Clientes vinculados={res['clientes_vinculados']} · Backup={bk_name or '-'}",
        )
    msg = (
        f"Reparación segura completada: {res['kardex_corregidos']} mov. de Kardex ajustados, "
        f"{res['clientes_vinculados']} venta(s) vinculadas a clientes."
    )
    if bk_name:
        msg += f" Respaldo previo: {bk_name}."
    return redir("/configuracion#salud", msg=msg)


@router.post("/configuracion/empresa")
def post_config_empresa(
    request: Request,
    nombre_comercial: str = Form(...),
    razon_social: str = Form(...),
    ruc: str = Form(...),
    ruc_fecha_obtencion: str = Form(""),
    direccion: str = Form(""),
    direccion_web: str = Form(""),
    registro_sanitario: str = Form(...),
    telefono: str = Form("981190707"),
    fecha_instalacion: str = Form(""),
    fecha_inicio_operaciones: str = Form(""),
    capacidad_lph: str = Form("300"),
    vida_util_dias: str = Form("180"),
    uit: str = Form("5500"),
    auth_requerida: Optional[str] = Form(None),
    bloqueo_calidad_activo: Optional[str] = Form(None),
    bloqueo_calidad_present: Optional[str] = Form(None),
    web_auto_sync: Optional[str] = Form(None),
    web_auto_sync_present: Optional[str] = Form(None),
    pago_metodos_present: Optional[str] = Form(None),
    pago_yape_numero: Optional[str] = Form(None),
    pago_yape_titular: Optional[str] = Form(None),
    pago_plin_numero: Optional[str] = Form(None),
    pago_plin_titular: Optional[str] = Form(None),
    pago_banco_nombre: Optional[str] = Form(None),
    pago_banco_cuenta: Optional[str] = Form(None),
    pago_banco_cci: Optional[str] = Form(None),
    pago_banco_titular: Optional[str] = Form(None),
):
    if len(ruc.strip()) != 11 or not ruc.strip().isdigit():
        return redir("/configuracion", err="El RUC debe tener exactamente 11 dígitos numéricos.")
    tel_digits = "".join(ch for ch in (telefono or "") if ch.isdigit())
    if tel_digits and not (9 <= len(tel_digits) <= 15):
        return redir("/configuracion", err="El teléfono / WhatsApp debe tener entre 9 y 15 dígitos numéricos.")
    auth_val = "1" if security.is_production() else ("1" if auth_requerida else "0")
    bloqueo_val = ("1" if bloqueo_calidad_activo else "0") if bloqueo_calidad_present else "1"
    updates = {
        "nombre_comercial": nombre_comercial.strip(),
        "razon_social": razon_social.strip(),
        "ruc": ruc.strip(),
        "ruc_fecha_obtencion": ruc_fecha_obtencion.strip(),
        "direccion": direccion.strip(),
        "direccion_web": direccion_web.strip()[:220],
        "registro_sanitario": registro_sanitario.strip(),
        "telefono": tel_digits or "981190707",
        "fecha_instalacion": fecha_instalacion.strip(),
        "fecha_inicio_operaciones": fecha_inicio_operaciones.strip(),
        "capacidad_lph": capacidad_lph.strip() or "300",
        "vida_util_dias": vida_util_dias.strip() or "180",
        "uit": uit.strip() or "5500",
        "auth_requerida": auth_val,
        "bloqueo_calidad_activo": bloqueo_val,
    }
    if web_auto_sync_present == "1":
        updates["web_auto_sync"] = "1" if web_auto_sync else "0"
    if pago_metodos_present == "1":
        from pdf_docs import resumen_metodos_pago_texto
        pago_updates = {
            "pago_yape_numero": "".join(ch for ch in (pago_yape_numero or "") if ch.isdigit())[:15],
            "pago_yape_titular": (pago_yape_titular or "").strip()[:80],
            "pago_plin_numero": "".join(ch for ch in (pago_plin_numero or "") if ch.isdigit())[:15],
            "pago_plin_titular": (pago_plin_titular or "").strip()[:80],
            "pago_banco_nombre": (pago_banco_nombre or "").strip()[:60],
            "pago_banco_cuenta": (pago_banco_cuenta or "").strip()[:60],
            "pago_banco_cci": (pago_banco_cci or "").strip()[:60],
            "pago_banco_titular": (pago_banco_titular or "").strip()[:80],
        }
        updates.update(pago_updates)
        resumen_mp = resumen_metodos_pago_texto(pago_updates)
        if resumen_mp:
            updates["doc_cuentas_pago"] = resumen_mp
    from services import marcar_sync_web_pendiente
    with db_session() as conn:
        user = require_module(request, conn, "configuracion")
        for k, v in updates.items():
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES (?, ?)", (k, v))
        marcar_sync_web_pendiente(conn, "Datos de empresa / dirección web actualizados")
        security.log_audit(conn, user, "configuracion", "EDITAR", "config", "empresa",
                           f"Actualizó datos empresa: {updates['nombre_comercial']} · RUC {updates['ruc']} · Tel {updates['telefono']} · DirWeb '{updates['direccion_web']}'")
    return redir("/configuracion", msg="Configuración de empresa, dirección web y parámetros guardada.")


@router.post("/configuracion/publicar-web")
def post_config_publicar_web(request: Request):
    from routers.productos import _ejecutar_sync_web

    with db_session() as conn:
        user = require_module(request, conn, "configuracion")
        ok, detalle = _ejecutar_sync_web(conn, user, "Publicación manual desde Configuración", respetar_auto=False)
        if not ok:
            return redir("/configuracion", err=f"No se pudo disparar la actualización web: {detalle}")
    return redir(
        "/configuracion",
        msg="¡Datos de empresa y dirección web enviados! En ~1 minuto el RUC, dirección web, Registro Sanitario, teléfono, tarifario y stock estarán actualizados en acqua-nova.pages.dev.",
    )


@router.post("/configuracion/operacion")
def post_config_operacion(
    request: Request,
    modo_operacion: str = Form("PREOPERATIVO"),
    fecha_inicio_operativo: str = Form(""),
    linea_hielo_activa: Optional[str] = Form(None),
    linea_agua_reventa_activa: Optional[str] = Form(None),
    linea_planta_agua_activa: Optional[str] = Form(None),
    linea_quimicos_activa: Optional[str] = Form(None),
    linea_servicios_activa: Optional[str] = Form(None),
):
    from datetime import date

    modo = (modo_operacion or "PREOPERATIVO").strip().upper()
    if modo not in ("PREOPERATIVO", "OPERATIVO"):
        return redir("/configuracion", err="Modo de operación inválido.")
    fecha_op = (fecha_inicio_operativo or "").strip()
    if modo == "OPERATIVO" and not fecha_op:
        fecha_op = date.today().isoformat()
    updates = {
        "modo_operacion": modo,
        "fecha_inicio_operativo": fecha_op,
        "linea_hielo_activa": "1" if linea_hielo_activa else "0",
        "linea_agua_reventa_activa": "1" if linea_agua_reventa_activa else "0",
        "linea_planta_agua_activa": "1" if linea_planta_agua_activa else "0",
        "linea_quimicos_activa": "1" if linea_quimicos_activa else "0",
        "linea_servicios_activa": "1" if linea_servicios_activa else "0",
    }
    with db_session() as conn:
        user = require_module(request, conn, "configuracion")
        for k, v in updates.items():
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES (?, ?)", (k, v))
        security.log_audit(
            conn, user, "configuracion", "OPERACION", "config", "modo_operacion",
            f"Modo={modo} · Inicio={fecha_op or '-'} · Líneas={ {k: v for k, v in updates.items() if k.startswith('linea_')} }",
        )
    etq = "OPERATIVO (RUC Activo)" if modo == "OPERATIVO" else "PREOPERATIVO (fuera de contabilidad oficial)"
    return redir("/configuracion#lineas", msg=f"Modo de operación actualizado a {etq} y líneas guardadas.")


@router.post("/configuracion/agua-modo")
def post_config_agua_modo(request: Request, modo_agua: str = Form("MAQUILA")):
    modo = (modo_agua or "MAQUILA").strip().upper()
    if modo not in ("MAQUILA", "REVENTA", "PRODUCIDO"):
        return redir("/configuracion#lineas", err="Modo de agua inválido.")
    req_lote = 1 if modo == "PRODUCIDO" else 0
    with db_session() as conn:
        user = require_module(request, conn, "configuracion")
        conn.execute(
            "UPDATE productos SET origen_producto=?, requiere_lote=? WHERE codigo IN ('AGUA10', 'BID20C', 'BID20R')",
            (modo, req_lote),
        )
        security.log_audit(
            conn, user, "configuracion", "MODO_AGUA", "productos", "AGUA",
            f"Cambió origen de AGUA10/BID20C/BID20R a {modo} (requiere_lote={req_lote})",
        )
    desc = "Planta Propia OI (exige lote QC)" if modo == "PRODUCIDO" else f"{modo.title()} (venta sin exigir lotes OI)"
    return redir("/configuracion#lineas", msg=f"Productos de agua configurados en modo {desc}.")


@router.post("/configuracion/usuario")
def post_crear_usuario(
    request: Request, usuario: str = Form(...), nombre: str = Form(...),
    rol: str = Form(...), password: str = Form(...),
):
    with db_session() as conn:
        user = require_module(request, conn, "configuracion")
        if (user.get("rol") or "").upper() != "ADMIN":
            raise HTTPException(status_code=403, detail="Solo un Administrador puede crear usuarios.")
        if rol not in security.ROLES:
            return redir("/configuracion", err="Rol inválido.")
        min_len = 8
        if len(password) < min_len or len(password) > 128:
            return redir("/configuracion", err=f"La contraseña debe tener entre {min_len} y 128 caracteres.")
        if conn.execute("SELECT id FROM usuarios WHERE usuario=?", (usuario.strip(),)).fetchone():
            return redir("/configuracion", err="Ese nombre de usuario ya existe.")
        uid = conn.execute(
            "INSERT INTO usuarios(usuario, nombre, hash, rol, activo, session_version) VALUES (?,?,?,?,1,1)",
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
        conn.execute(
            "UPDATE usuarios SET activo=?, session_version=COALESCE(session_version, 1)+1 WHERE id=?",
            (nuevo, uid),
        )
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
    with db_session() as conn:
        user = require_module(request, conn, "configuracion")
        if (user.get("rol") or "").upper() != "ADMIN":
            raise HTTPException(status_code=403, detail="Solo un Administrador puede cambiar contraseñas.")
        if len(new_password) < 8 or len(new_password) > 128:
            return redir("/configuracion", err="La nueva contraseña debe tener entre 8 y 128 caracteres.")
        if confirm_password != new_password:
            return redir("/configuracion", err="Las contraseñas no coinciden.")
        row = conn.execute("SELECT id, usuario FROM usuarios WHERE id=?", (uid,)).fetchone()
        if not row:
            return redir("/configuracion", err="Usuario no encontrado.")
        conn.execute(
            "UPDATE usuarios SET hash=?, session_version=COALESCE(session_version, 1)+1 WHERE id=?",
            (security.hash_password(new_password), uid),
        )
        security.log_audit(conn, user, "configuracion", "EDITAR", "usuario", uid,
                           f"Cambió la contraseña del usuario {row['usuario']} (sesiones anteriores revocadas)")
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
        with tempfile.TemporaryDirectory() as _td:
            pass
        fd, tmp_name = tempfile.mkstemp(suffix=".db", prefix="acqua_dl_")
        os.close(fd)
        tmp_dir = Path(tmp_name).parent
        tmp_path = Path(tmp_name)
        try:
            snap = crear_backup("descarga", backups_dir=tmp_dir)
            tmp_path.unlink(missing_ok=True)
        except Exception:
            _unlink_quiet(tmp_path)
            raise
        security.log_audit(conn, user, "configuracion", "DESCARGAR", "database", "actual",
                           "Descargó copia completa de la base de datos")
    return FileResponse(
        snap,
        media_type="application/octet-stream",
        filename="erp_acqua_backup.db",
        background=BackgroundTask(_unlink_quiet, snap),
    )


@router.get("/configuracion/backup/descargar/{filename}")
def descargar_backup(request: Request, filename: str):
    with db_session() as conn:
        user = require_module(request, conn, "configuracion")
    bdir = BACKUPS_DIR.resolve()
    safe = Path(filename).name
    if not safe.endswith(".db"):
        raise HTTPException(400, "Nombre de respaldo inválido.")
    target = (bdir / safe).resolve()
    if not target.is_relative_to(bdir) or not target.exists():
        raise HTTPException(404, "Respaldo no encontrado.")
    with db_session() as conn:
        security.log_audit(conn, user, "configuracion", "DESCARGAR", "backup", safe, f"Descargó respaldo {safe}")
    return FileResponse(target, media_type="application/octet-stream", filename=safe)


@router.post("/configuracion/backup/restaurar")
async def post_restaurar_backup(
    request: Request, filename: Optional[str] = Form(None), archivo: Optional[UploadFile] = File(None),
):
    with db_session() as conn:
        user = require_module(request, conn, "configuracion")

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
            bdir = BACKUPS_DIR.resolve()
            safe = Path(filename).name
            if not safe.endswith(".db"):
                return redir("/configuracion", err="Nombre de respaldo inválido.")
            src = (bdir / safe).resolve()
            if not src.is_relative_to(bdir):
                return redir("/configuracion", err="Ruta de respaldo inválida.")
            pre = restaurar_backup(src)
            origen = safe
        else:
            return redir("/configuracion", err="Seleccione un respaldo existente o suba un archivo .db.")

        with db_session() as conn:
            security.log_audit(conn, user, "configuracion", "RESTAURAR", "database", origen,
                               f"Restauró BD desde {origen} (respaldo previo: {pre.name})")
        return redir("/configuracion", msg=f"Base de datos restaurada desde {origen}. Respaldo previo: {pre.name}")
    except HTTPException:
        raise
    except ValueError as e:
        return redir("/configuracion", err=f"Error al restaurar respaldo: {e}")
    except Exception:
        logger.exception("Error interno al restaurar respaldo en /configuracion/backup/restaurar")
        return redir("/configuracion", err="No se pudo restaurar el respaldo. Verifica que sea un archivo .db válido.")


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
