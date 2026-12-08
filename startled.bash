#!/usr/bin/env bash
set -euo pipefail

if [[ $# -lt 1 ]]; then
  echo "Usage: $0 <config-basename-or-path>" >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_BIN="${SKYWATCH_VENV:-/home/skywatch/code/skenv}/bin"
CONFIG_ARG="$1"
if [[ ! -f "$CONFIG_ARG" ]]; then
  CONFIG_ARG="${SCRIPT_DIR}/${CONFIG_ARG}.cfg"
fi

exec "${VENV_BIN}/python3" "${SCRIPT_DIR}/ledStatus.py" -s -c "$CONFIG_ARG"
