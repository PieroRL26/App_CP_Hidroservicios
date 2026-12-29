#!/usr/bin/env python3
"""Asistente CLI de 1 paso para obtener ERP_GDRIVE_REFRESH_TOKEN (scope mínimo drive.file).

Uso:
  python3 scripts/gdrive_auth.py

Requiere solo stdlib de Python (no necesita dependencias extra).
Guarda los valores impresos en tu archivo .env de pieco-server (nunca los subas a git).
"""
from __future__ import annotations

import base64
import json
import secrets
import urllib.parse
import urllib.request

SCOPE = "https://www.googleapis.com/auth/drive.file"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REDIRECT_URI = "http://127.0.0.1:8765"


def main() -> None:
    print("=== Configurar Backup Automático en Google Drive (ACQUA Nova ERP) ===")
    print("1. En Google Cloud Console -> APIs y servicios -> Habilitar 'Google Drive API'.")
    print("2. Pantalla de consentimiento OAuth -> Tipo: Externo (agrega tu correo como usuario de prueba).")
    print("3. Credenciales -> Crear ID de cliente OAuth -> Tipo: 'App de escritorio'.\n")
    client_id = input("Pega tu ERP_GDRIVE_CLIENT_ID: ").strip()
    client_secret = input("Pega tu ERP_GDRIVE_CLIENT_SECRET: ").strip()
    if not client_id or not client_secret:
        raise SystemExit("Client ID y Client Secret son obligatorios.")

    params = urllib.parse.urlencode({
        "client_id": client_id,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": SCOPE,
        "access_type": "offline",
        "prompt": "consent",
    })
    print("\nAbre esta URL en tu navegador y autoriza el acceso:")
    print(f"\n  {AUTH_URL}?{params}\n")
    print("Después de autorizar, el navegador redirigirá a http://127.0.0.1:8765/?code=...")
    print("(Es normal que la página no cargue; solo copia el valor de 'code=' de la barra de direcciones.)\n")
    raw = input("Pega el código 'code' (o la URL completa): ").strip()
    if "code=" in raw:
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(raw).query)
        code = (qs.get("code") or [""])[0]
    else:
        code = raw
    if not code:
        raise SystemExit("No se encontró el código OAuth.")

    body = urllib.parse.urlencode({
        "code": code,
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": REDIRECT_URI,
        "grant_type": "authorization_code",
    }).encode("utf-8")
    req = urllib.request.Request(
        TOKEN_URL, data=body, headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST"
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    refresh = data.get("refresh_token") or ""
    if not refresh:
        raise SystemExit(f"Google no devolvió refresh_token. Respuesta: {data}")

    fernet_key = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("utf-8")
    print("\n=== Copia estas líneas a tu archivo .env en pieco-server ===")
    print(f"ERP_GDRIVE_CLIENT_ID={client_id}")
    print(f"ERP_GDRIVE_CLIENT_SECRET={client_secret}")
    print(f"ERP_GDRIVE_REFRESH_TOKEN={refresh}")
    print("# Opcional (ID de una carpeta exclusiva en tu Drive):")
    print("# ERP_GDRIVE_FOLDER_ID=")
    print("# Opcional (cifrado AES antes de subir a Drive — ¡GUARDA ESTA CLAVE EN UN LUGAR SEGURO!):")
    print(f"# ERP_BACKUP_ENCRYPTION_KEY={fernet_key}")
    print("ERP_GDRIVE_RETENTION=30")


if __name__ == "__main__":
    main()
