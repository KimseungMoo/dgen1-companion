#!/usr/bin/env bash
# Sync runtime server files from the Git repo to ~/.local/share/dgen1-companion
# (avoids macOS TCC blocking background LaunchAgents from reading ~/Documents)
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUNTIME_DIR="$HOME/.local/share/dgen1-companion"
PLIST="$HOME/Library/LaunchAgents/dev.sunmoo.dgen1-hud.plist"

mkdir -p "$RUNTIME_DIR/models"
cp -f "$REPO_DIR/dashboard_server.py" "$REPO_DIR/hud.html" "$REPO_DIR/dgen1_status.py" "$RUNTIME_DIR/"
chmod +x "$RUNTIME_DIR/dashboard_server.py" "$RUNTIME_DIR/dgen1_status.py"

if [ -f "$REPO_DIR/models/ggml-base.bin" ] && [ ! -f "$RUNTIME_DIR/models/ggml-base.bin" ]; then
  cp -f "$REPO_DIR/models/ggml-base.bin" "$RUNTIME_DIR/models/ggml-base.bin"
fi

if [ -f "$PLIST" ]; then
  launchctl bootout "gui/$(id -u)/dev.sunmoo.dgen1-hud" 2>/dev/null || true
  launchctl bootstrap "gui/$(id -u)" "$PLIST"
fi

echo "Deployed runtime to $RUNTIME_DIR and reloaded LaunchAgent."
