#!/usr/bin/env bash
set -euo pipefail

has_playerctl=0
has_wpctl=0
command -v playerctl >/dev/null 2>&1 && has_playerctl=1
command -v wpctl >/dev/null 2>&1 && has_wpctl=1

valid=()
if (( has_playerctl )); then
  valid+=(play pause play-pause next prev status)
fi
if (( has_wpctl )); then
  valid+=(vol-up vol-down "vol-set <0-100>" mute)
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
  play|pause|play-pause|next|prev|status)
    if (( ! has_playerctl )); then
      fail "'$cmd' no disponible: playerctl no está instalado. Subcomandos válidos: $(valid_list)"
    fi
    if [ "$#" -ne 0 ]; then
      fail "'$cmd' no acepta argumentos. Subcomandos válidos: $(valid_list)"
    fi
    if [ "$cmd" = "prev" ]; then
      playerctl previous
    else
      playerctl "$cmd"
    fi
    ;;
  vol-up|vol-down)
    if (( ! has_wpctl )); then
      fail "'$cmd' no disponible: wpctl no está instalado. Subcomandos válidos: $(valid_list)"
    fi
    if [ "$#" -ne 0 ]; then
      fail "'$cmd' no acepta argumentos. Subcomandos válidos: $(valid_list)"
    fi
    if [ "$cmd" = "vol-up" ]; then
      wpctl set-volume @DEFAULT_AUDIO_SINK@ 5%+
    else
      wpctl set-volume @DEFAULT_AUDIO_SINK@ 5%-
    fi
    ;;
  vol-set)
    if (( ! has_wpctl )); then
      fail "'$cmd' no disponible: wpctl no está instalado. Subcomandos válidos: $(valid_list)"
    fi
    if [ "$#" -ne 1 ]; then
      fail "vol-set requiere exactamente un argumento <0-100>. Subcomandos válidos: $(valid_list)"
    fi
    value="$1"
    if [[ ! "$value" =~ ^[0-9]+$ ]]; then
      fail "volumen inválido: '$value' (debe ser entero entre 0 y 100). Subcomandos válidos: $(valid_list)"
    fi
    number=$((10#$value))
    if (( number < 0 || number > 100 )); then
      fail "volumen fuera de rango: $number (debe estar entre 0 y 100). Subcomandos válidos: $(valid_list)"
    fi
    wpctl set-volume @DEFAULT_AUDIO_SINK@ "${number}%"
    ;;
  mute)
    if (( ! has_wpctl )); then
      fail "'$cmd' no disponible: wpctl no está instalado. Subcomandos válidos: $(valid_list)"
    fi
    if [ "$#" -ne 0 ]; then
      fail "'$cmd' no acepta argumentos. Subcomandos válidos: $(valid_list)"
    fi
    wpctl set-mute @DEFAULT_AUDIO_SINK@ toggle
    ;;
  *)
    fail "subcomando inválido: '$cmd'. Subcomandos válidos: $(valid_list)"
    ;;
esac
