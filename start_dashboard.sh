#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ADB="${ADB_BIN:-/opt/homebrew/bin/adb}"
USB_SERIAL="${DGEN1_SERIAL:-dG1408294YZL}"
WIFI_ADDR="${DGEN1_WIFI:-192.168.0.228:5555}"
PORT="${DGEN1_DASH_PORT:-8765}"
LOG_FILE="/tmp/dgen1-dashboard.log"

pick_device() {
  local devices
  devices="$("$ADB" devices 2>/dev/null | awk 'NR>1 && $2=="device" {print $1}')"
  if printf '%s\n' "$devices" | grep -Fxq "$USB_SERIAL"; then
    printf '%s\n' "$USB_SERIAL"
    return 0
  fi
  if printf '%s\n' "$devices" | grep -Fxq "$WIFI_ADDR"; then
    printf '%s\n' "$WIFI_ADDR"
    return 0
  fi
  return 1
}

is_port_listening() {
  python3 - "$1" <<'PY'
import socket, sys
port = int(sys.argv[1])
s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
s.settimeout(0.5)
try:
    rc = s.connect_ex(("127.0.0.1", port))
    sys.exit(0 if rc == 0 else 1)
finally:
    s.close()
PY
}

if ! is_port_listening "$PORT"; then
  echo "Starting dashboard_server.py on 127.0.0.1:${PORT} (log: ${LOG_FILE})..."
  nohup python3 "${SCRIPT_DIR}/dashboard_server.py" --port "$PORT" >>"$LOG_FILE" 2>&1 &
  for _ in $(seq 1 15); do
    if is_port_listening "$PORT"; then
      break
    fi
    sleep 0.2
  done
else
  echo "dashboard_server.py already listening on port ${PORT}."
fi

DEV=""
if ! DEV="$(pick_device)"; then
  echo "dGEN1 not listed; trying adb connect ${WIFI_ADDR}..."
  "$ADB" connect "$WIFI_ADDR" >/dev/null 2>&1 || true
  DEV="$(pick_device || true)"
fi

if [[ -z "$DEV" ]]; then
  echo "Error: No online dGEN1 device found (${USB_SERIAL} or ${WIFI_ADDR})." >&2
  exit 1
fi

echo "Using dGEN1 device: ${DEV}"
"$ADB" -s "$DEV" reverse "tcp:${PORT}" "tcp:${PORT}"
"$ADB" -s "$DEV" shell am start -n dev.sunmoo.dgen1companion/.MainActivity
echo "dGEN1 Orca HUD launched."
