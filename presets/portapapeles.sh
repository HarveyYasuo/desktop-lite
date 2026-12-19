#!/usr/bin/env bash
set -euo pipefail

has_copy=0
has_paste=0
command -v wl-copy >/dev/null 2>&1 && has_copy=1
command -v wl-paste >/dev/null 2>&1 && has_paste=1

valid=()
if (( has_paste )); then
  valid+=(get)
fi
if (( has_copy )); then
  valid+=("set <texto>")
fi

valid_list() {
  if [ "${#valid[@]}" -eq 0 ]; then
    printf 'ninguno'
  else
    printf '%s' "${valid[*]}"
  fi
}

fail() {
  printf 'error: %s\n' "$1" >&2
  exit 2
}

if [ "$#" -lt 1 ]; then
  fail "falta subcomando. Subcomandos válidos: $(valid_list)"
fi

cmd="$1"
shift

case "$cmd" in
  get)
    if (( ! has_paste )); then
      fail "'get' no disponible: falta wl-paste. Subcomandos válidos: $(valid_list)"
    fi
    if [ "$#" -ne 0 ]; then
      fail "get no acepta argumentos. Subcomandos válidos: $(valid_list)"
    fi
    raw="$(set +o pipefail; wl-paste --no-newline 2>/dev/null | head -c 16000 || true)"
    printf '%s\n' "${raw:0:4000}"
    ;;
  set)
    if (( ! has_copy )); then
      fail "'set' no disponible: falta wl-copy. Subcomandos válidos: $(valid_list)"
    fi
    if [ "$#" -ne 1 ]; then
      fail "set requiere exactamente un argumento <texto>. Subcomandos válidos: $(valid_list)"
    fi
    text="$1"
    if [ -z "$text" ]; then
      fail "set requiere texto no vacío. Subcomandos válidos: $(valid_list)"
    fi
    printf '%s' "$text" | wl-copy
    ;;
  *)
    fail "subcomando inválido: '$cmd'. Subcomandos válidos: $(valid_list)"
    ;;
esac
