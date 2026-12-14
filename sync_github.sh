#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
cd "$APP_DIR"

UI_MODE="tty"
if [ ! -t 0 ] && [ -n "${DISPLAY:-}" ] && command -v zenity >/dev/null 2>&1; then
  UI_MODE="gui"
fi

info_msg() {
  echo "$1"
  if [ "$UI_MODE" = "gui" ]; then
    zenity --info --title="Sincronizar GitHub · ACQUA ERP" --width=440 --text="$1" || true
  fi
}

warn_msg() {
  echo "$1"
  if [ "$UI_MODE" = "gui" ]; then
    zenity --warning --title="Sincronizar GitHub · ACQUA ERP" --width=460 --text="$1" || true
  fi
}

err_msg() {
  echo "[ERROR] $1"
  if [ "$UI_MODE" = "gui" ]; then
    zenity --error --title="Sincronizar GitHub · ACQUA ERP" --width=460 --text="$1" || true
  elif [ -t 0 ]; then
    read -r -p "Presiona Enter para cerrar..."
  fi
}

if ! git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  err_msg "Esta carpeta no es un repositorio Git válido."
  exit 1
fi

echo "===================================================================="
echo "  Sincronizador GitHub · ACQUA Nova ERP"
echo "===================================================================="
echo "[1/4] Consultando historial remoto (origin/main)..."
git fetch origin main --quiet || {
  err_msg "No se pudo conectar con GitHub (origin/main). Verifica tu conexión a internet."
  exit 1
}

CAMBIOS_LOCALES="$(git status --porcelain)"
COMMITS_PENDIENTES="$(git rev-list --count origin/main..HEAD 2>/dev/null || echo 0)"

if [ -z "$CAMBIOS_LOCALES" ] && [ "$COMMITS_PENDIENTES" -eq 0 ]; then
  info_msg "✅ Todo ya está sincronizado con GitHub (origin/main). No hay cambios pendientes."
  exit 0
fi

if [ -n "$CAMBIOS_LOCALES" ]; then
  echo ""
  echo "Cambios detectados:"
  git status --short
  echo ""

  COMENTARIO=""
  while true; do
    if [ "$UI_MODE" = "gui" ]; then
      COMENTARIO="$(zenity --entry --title="Nueva versión a GitHub" --width=480 \
        --text="Escribe el comentario / descripción para esta nueva versión:" \
        --entry-text="" || true)"
      if [ -z "$COMENTARIO" ]; then
        warn_msg "Sincronización cancelada: debes ingresar un comentario."
        exit 1
      fi
    else
      read -r -p "Escribe el comentario para esta nueva versión (o Ctrl+C para cancelar): " COMENTARIO
    fi

    # Normalizar espacios exteriores
    COMENTARIO="$(printf '%s' "$COMENTARIO" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')"
    if [ -z "$COMENTARIO" ]; then
      warn_msg "El comentario no puede estar vacío."
      continue
    fi

    # Verificar si ese comentario ya fue subido en el historial (case-insensitive)
    DUPLICADO="$(git log --all --format="%h|%ad|%s" --date=short | python3 - "$COMENTARIO" <<'PY'
import sys
target = " ".join(sys.argv[1].split()).lower()
for line in sys.stdin:
    parts = line.rstrip("\n").split("|", 2)
    if len(parts) == 3:
        h, dt, msg = parts
        if " ".join(msg.split()).lower() == target:
            print(f"{h} ({dt})")
            break
PY
)"
    if [ -n "$DUPLICADO" ]; then
      warn_msg "⚠️ Ese comentario YA está subido en GitHub/Git en el commit ${DUPLICADO}. Escribe un comentario diferente para esta nueva versión."
      continue
    fi
    break
  done

  echo "[2/4] Guardando cambios en commit..."
  git add -A
  git commit -m "$COMENTARIO"
else
  echo "[2/4] No hay archivos nuevos; hay $COMMITS_PENDIENTES commit(s) local(es) por subir."
fi

echo "[3/4] Actualizando rama con origin/main (rebase)..."
if ! git pull --rebase origin main; then
  err_msg "Hubo un conflicto al integrar cambios remotos. Resuélvelo con git status."
  exit 1
fi

echo "[4/4] Subiendo a GitHub (origin/main)..."
if ! git push origin main; then
  err_msg "Error al hacer push a GitHub."
  exit 1
fi

ULTIMO="$(git log -1 --format='%h - %s (%ad)' --date=short)"
info_msg "✅ Sincronizado con GitHub correctamente.\n\nÚltima versión subida:\n${ULTIMO}"

if [ "$UI_MODE" = "tty" ] && [ -t 0 ]; then
  read -r -p "Presiona Enter para cerrar..."
fi
