#!/usr/bin/env bash
set -euo pipefail

has_xdg=0
has_pp=0
has_brightness=0
command -v xdg-settings >/dev/null 2>&1 && has_xdg=1
command -v powerprofilesctl >/dev/null 2>&1 && has_pp=1
command -v brightnessctl >/dev/null 2>&1 && has_brightness=1

valid=(estado)
if (( has_xdg )); then
  valid+=(default-browser "set-default-browser <archivo.desktop>")
fi
if (( has_pp )); then
  valid+=(power-profile "set-power-profile <perfil>")
fi
if (( has_brightness )); then
  valid+=("brillo <0-100>")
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

read_battery_sysfs() {
  local dir capacity status
  for dir in /sys/class/power_supply/BAT*; do
    [ -d "$dir" ] || continue
    [ -r "$dir/capacity" ] || continue
    capacity="$(cat "$dir/capacity" 2>/dev/null || true)"
    [ -n "$capacity" ] || continue
    status="$(cat "$dir/status" 2>/dev/null || true)"
    printf 'Batería %s%% (%s)' "$capacity" "${status:-?}"
    return 0
  done
  return 1
}

read_battery_upower() {
  command -v upower >/dev/null 2>&1 || return 1
  local dev info percentage state
  dev="$(upower -e 2>/dev/null | awk '/\/battery_/ {print; exit}')"
  [ -n "$dev" ] || return 1
  info="$(upower -i "$dev" 2>/dev/null || true)"
  percentage="$(printf '%s\n' "$info" | awk -F: '/^[[:space:]]*percentage:/ {gsub(/[ %]/,"",$2); print $2; exit}')"
  state="$(printf '%s\n' "$info" | awk -F: '/^[[:space:]]*state:/ {gsub(/^[[:space:]]+|[[:space:]]+$/,"",$2); print $2; exit}')"
  [ -n "$percentage" ] || return 1
  printf 'Batería %s%% (%s)' "$percentage" "${state:-?}"
}

cmd_estado() {
  if [ "$#" -ne 0 ]; then
    fail "estado no acepta argumentos. Subcomandos válidos: $(valid_list)"
  fi
  local ram cores battery out part
  local parts=()
  if command -v free >/dev/null 2>&1; then
    ram="$(LC_ALL=C free -m | awk 'NR==2 {printf "RAM usada %s MB, disponible %s MB de %s MB", $3, $7, $2}')"
    [ -n "$ram" ] && parts+=("$ram")
  fi
  if command -v nproc >/dev/null 2>&1; then
    cores="$(nproc 2>/dev/null || true)"
    [ -n "$cores" ] && parts+=("CPU $cores núcleos")
  fi
  battery="$(read_battery_sysfs || read_battery_upower || true)"
  [ -n "$battery" ] && parts+=("$battery")
  if [ "${#parts[@]}" -eq 0 ]; then
    printf 'sin datos disponibles\n'
    return 0
  fi
  out=""
  for part in "${parts[@]}"; do
    out+="${out:+ | }$part"
  done
  printf '%s\n' "$out"
}

if [ "$#" -lt 1 ]; then
  fail "falta subcomando. Subcomandos válidos: $(valid_list)"
fi

cmd="$1"
shift

case "$cmd" in
  estado)
    cmd_estado "$@"
    ;;
  default-browser)
    if (( ! has_xdg )); then
      fail "'$cmd' no disponible: xdg-settings no está instalado. Subcomandos válidos: $(valid_list)"
    fi
    if [ "$#" -ne 0 ]; then
      fail "default-browser no acepta argumentos. Subcomandos válidos: $(valid_list)"
    fi
    xdg-settings get default-web-browser
    ;;
  set-default-browser)
    if (( ! has_xdg )); then
      fail "'$cmd' no disponible: xdg-settings no está instalado. Subcomandos válidos: $(valid_list)"
    fi
    if [ "$#" -ne 1 ]; then
      fail "set-default-browser requiere exactamente un archivo .desktop. Subcomandos válidos: $(valid_list)"
    fi
    browser="$1"
    if [[ ! "$browser" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*\.desktop$ ]]; then
      fail "archivo .desktop inválido: '$browser' (sin rutas, espacios ni flags). Subcomandos válidos: $(valid_list)"
    fi
    xdg-settings set default-web-browser "$browser"
    ;;
  power-profile)
    if (( ! has_pp )); then
      fail "'$cmd' no disponible: powerprofilesctl no está instalado. Subcomandos válidos: $(valid_list)"
    fi
    if [ "$#" -ne 0 ]; then
      fail "power-profile no acepta argumentos. Subcomandos válidos: $(valid_list)"
    fi
    powerprofilesctl get
    ;;
  set-power-profile)
    if (( ! has_pp )); then
      fail "'$cmd' no disponible: powerprofilesctl no está instalado. Subcomandos válidos: $(valid_list)"
    fi
    if [ "$#" -ne 1 ]; then
      fail "set-power-profile requiere exactamente un perfil. Subcomandos válidos: $(valid_list)"
    fi
    profile="$1"
    case "$profile" in
      performance|balanced|power-saver)
        powerprofilesctl set "$profile"
        ;;
      *)
        fail "perfil inválido: '$profile' (válidos: performance, balanced, power-saver). Subcomandos válidos: $(valid_list)"
        ;;
    esac
    ;;
  brillo)
    if (( ! has_brightness )); then
      fail "'$cmd' no disponible: brightnessctl no está instalado. Subcomandos válidos: $(valid_list)"
    fi
    if [ "$#" -ne 1 ]; then
      fail "brillo requiere exactamente un entero <0-100>. Subcomandos válidos: $(valid_list)"
    fi
    value="$1"
    if [[ ! "$value" =~ ^[0-9]+$ ]]; then
      fail "brillo inválido: '$value' (debe ser entero entre 0 y 100). Subcomandos válidos: $(valid_list)"
    fi
    number=$((10#$value))
    if (( number < 0 || number > 100 )); then
      fail "brillo fuera de rango: $number (debe estar entre 0 y 100). Subcomandos válidos: $(valid_list)"
    fi
    brightnessctl set "${number}%"
    ;;
  *)
    fail "subcomando inválido: '$cmd'. Subcomandos válidos: $(valid_list)"
    ;;
esac
