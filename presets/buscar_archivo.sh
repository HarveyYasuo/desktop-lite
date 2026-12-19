#!/usr/bin/env bash
set -euo pipefail

fail() {
  printf 'error: %s\n' "$1" >&2
  exit 2
}

if [ "$#" -ne 1 ]; then
  fail "se requiere exactamente un argumento: término de búsqueda por nombre de archivo"
fi

term="$1"
if [ -z "$term" ] || [[ "$term" == -* ]] || [[ "$term" == *"/"* ]] || \
   [[ "$term" == *".."* ]] || [[ "$term" =~ [[:cntrl:]] ]]; then
  fail "término inválido: '$term' (sin rutas '/', '..', controles ni flags '-...')"
fi

home_dir="${HOME:-}"
if [ -z "$home_dir" ] || [ ! -d "$home_dir" ] || [ ! -r "$home_dir" ]; then
  fail "HOME no disponible o no legible"
fi

path_allowed() {
  local path="$1" base
  base="${path##*/}"
  if [[ "$base" == .env* ]]; then
    return 1
  fi
  case "$path" in
    */.ssh/*|*/.gnupg/*|*/.cache/*|*/node_modules/*|*/.git/*|*/.config/opencode/*)
      return 1
      ;;
  esac
  return 0
}

count=0
if command -v fd >/dev/null 2>&1; then
  fd_args=(
    --hidden
    --type f
    --color never
    --fixed-strings
    --max-results 20
    --exclude .config/opencode
    --exclude .ssh
    --exclude .gnupg
    --exclude .cache
    --exclude node_modules
    --exclude .git
    --exclude '.env*'
  )
  while IFS= read -r path; do
    [ -n "$path" ] || continue
    path_allowed "$path" || continue
    printf '%s\n' "$path"
    count=$((count + 1))
    if [ "$count" -ge 20 ]; then
      break
    fi
  done < <(fd "${fd_args[@]}" -- "$term" "$home_dir" 2>/dev/null)
else
  if ! command -v find >/dev/null 2>&1; then
    fail "no hay fd ni find disponibles"
  fi
  escaped="$(printf '%s' "$term" | sed 's/[][*?\\]/\\&/g')"
  while IFS= read -r -d '' path; do
    path_allowed "$path" || continue
    printf '%s\n' "$path"
    count=$((count + 1))
    if [ "$count" -ge 20 ]; then
      break
    fi
  done < <(
    find "$home_dir" \
      \( \( -type d \( \
        -path "$home_dir/.config/opencode" -o \
        -name .ssh -o \
        -name .gnupg -o \
        -name .cache -o \
        -name node_modules -o \
        -name .git \
      \) \) -prune \) -o \
      \( -type f -iname "*${escaped}*" ! -name '.env*' -print0 \) 2>/dev/null
  )
fi
