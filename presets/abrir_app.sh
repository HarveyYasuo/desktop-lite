#!/usr/bin/env bash
set -euo pipefail

fail() {
  printf 'error: %s\n' "$1" >&2
  exit 2
}

usage() {
  printf 'uso: %s <archivo.desktop|alias> (sin rutas, espacios ni flags)\n' "${0##*/}" >&2
}

if [ "$#" -ne 1 ]; then
  usage
  fail "se requiere exactamente un argumento"
fi

arg="$1"
if [ -z "$arg" ] || [[ "$arg" == *"/"* ]] || [[ "$arg" == *"\\"* ]] || \
   [[ "$arg" == *".."* ]] || [[ "$arg" == -* ]] || [[ "$arg" =~ [[:space:]] ]]; then
  fail "argumento inválido: '$arg' (sin rutas, '..', espacios ni flags)"
fi

candidates=()
if [[ "$arg" == *.desktop ]]; then
  if [[ ! "$arg" =~ ^[A-Za-z0-9][A-Za-z0-9._+-]*\.desktop$ ]]; then
    fail "archivo .desktop inválido: '$arg'"
  fi
  candidates+=("$arg")
else
  if [[ ! "$arg" =~ ^[A-Za-z0-9][A-Za-z0-9._+-]*$ ]]; then
    fail "alias inválido: '$arg'"
  fi
  case "$arg" in
    konsole)
      candidates+=("org.kde.konsole.desktop" "konsole.desktop")
      ;;
    firefox)
      candidates+=("firefox.desktop" "org.mozilla.firefox.desktop")
      ;;
    *)
      candidates+=("${arg}.desktop")
      ;;
  esac
fi

if ! command -v gtk-launch >/dev/null 2>&1; then
  fail "falta gtk-launch; no se puede lanzar la aplicación"
fi

home_dir="${HOME:-}"
app_dirs=(
  "/usr/share/applications"
  "/var/lib/flatpak/exports/share/applications"
)
if [ -n "$home_dir" ]; then
  app_dirs=(
    "${home_dir}/.local/share/applications"
    "${home_dir}/.local/share/flatpak/exports/share/applications"
    "${app_dirs[@]}"
  )
fi

resolved=""
resolved_name=""
for candidate in "${candidates[@]}"; do
  for dir in "${app_dirs[@]}"; do
    path="${dir}/${candidate}"
    if [ -f "$path" ] && [ -r "$path" ]; then
      resolved="$path"
      resolved_name="$candidate"
      break 2
    fi
  done
done

if [ -z "$resolved" ]; then
  fail "aplicación no encontrada: '$arg' (se buscó ${candidates[*]} en directorios de aplicaciones)"
fi

if [ "${ABRIR_APP_CHECK:-0}" = "1" ]; then
  printf 'ok:%s\n' "$resolved"
  exit 0
fi

gtk-launch "$resolved_name"
