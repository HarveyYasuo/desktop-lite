#!/usr/bin/env bash
set -euo pipefail
URL="${1:?falta URL}"
[[ "$URL" == http://* || "$URL" == https://* ]] || { echo "URL no permitida" >&2; exit 2; }
xdg-open "$URL" >/dev/null 2>&1 &
echo "abierto:$URL"
