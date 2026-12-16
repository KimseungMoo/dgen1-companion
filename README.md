# dgen1-companion

English | [한국어](README.ko.md)

Companion Android app and local Mac server for using [dGEN1](https://ethos.xyz) (ethOS, Android 15) as a dedicated **Orca session monitor** at your desk and a **one-tap quick-reply controller** on the go.

## Key Features (v2)

- **2-Tab 720x720 Full-Screen HUD (`hud.html`, `MainActivity.kt`)**: Focused on two screens: **Sessions** (`세션`: ordered by waiting -> working -> unread done -> recent done) and **Bots** (`봇`: latest local Orca bot conversations).
- **Detail View + 2-Stage Quick Replies (`dashboard_server.py`)**: Opening a card fetches full context and running tool steps via `orca agent read`, then provides quick replies using a Stage 1 instant rule parser plus a Stage 2 on-demand lightweight CLI cache.
- **Accidental-Tap Protection + Optional Typing**: Tapping a quick reply starts a 1.5-second cancellable send banner before sending via `orca agent send` (or `orca orchestration send` for terminal sessions). Expand the inline text box only when freeform typing is needed.
- **3x3 RGB LED, 428x142 Backscreen, and Red Button (`StatusController.kt`)**:
  - **LED**: Waiting for input (all orange) > Working (blue LEDs matching active session count, up to 9) > Just finished (green flash, then center LED held)
  - **Backscreen**: Displays the top-priority item; tap left side to clear the LED/card, tap right side to focus Orca on your Mac
  - **Red physical button**: Single press opens or closes the top-priority waiting/unread card (double press remains reserved for dGEN1 native laser)
- **Multi-Network Auto-Connect**: Automatically probes your saved custom endpoint, Tailscale, LAN, and `127.0.0.1:8765` (`adb reverse`) via `/health`.

## Quick Start (Install & Run)

### Prerequisites

- **macOS** with [Orca](https://dev.orca.app) installed (`orca` CLI in `PATH` or `/Applications/Orca.app/Contents/Resources/bin/orca`)
- **Python 3** (standard library only, no `pip install` required)
- **Optional**:
  - `adb` (Android Platform Tools) for USB debugging and APK installation
  - Android SDK + Gradle 8.11.1 (or Android Studio) to build the Android app
  - [Tailscale](https://tailscale.com) for remote access outside your local Wi-Fi
  - `agy` CLI for Stage 2 AI-assisted quick reply suggestions

### 1. Install and Start the Mac Server

#### Option A: Homebrew (Recommended)

```bash
brew install KimseungMoo/tap/dgen1-companion

# Start in the background as a macOS LaunchAgent
brew services start dgen1-companion
```

Or run in the foreground:

```bash
dgen1-companion --host 0.0.0.0 --port 8765
```

#### Option B: Clone and Run Manually

```bash
git clone https://github.com/KimseungMoo/dgen1-companion.git
cd dgen1-companion

# Run unit tests
python3 -m unittest test_dashboard_server.py

# Start the server on 0.0.0.0:8765
python3 dashboard_server.py --host 0.0.0.0 --port 8765
```

Open `http://127.0.0.1:8765` in a browser (or check `http://127.0.0.1:8765/health`) to verify the HUD is serving live Orca state.

### 2. Install the Android App on dGEN1

- **Option A: Prebuilt APK (Fastest)**: Download the latest APK from [GitHub Releases](https://github.com/KimseungMoo/dgen1-companion/releases/latest) and install over ADB:

```bash
gh release download -R KimseungMoo/dgen1-companion -p "*.apk"
adb install -r dgen1-companion-*.apk
```

- **Option B: Build from Source (Android Studio or CLI)**:
  - Open this repository in Android Studio, sync Gradle, and run `:app` on your dGEN1, or build via CLI:

```bash
export ANDROID_HOME=/opt/homebrew/share/android-commandlinetools
gradle :app:assembleDebug
# Or use a local Gradle distribution:
# ~/.cache/gradle-dist/gradle-8.11.1/bin/gradle :app:assembleDebug

adb install -r app/build/outputs/apk/debug/app-debug.apk
```

> **Tip**: You do not need to edit code to set your Mac IP. When the app shows the **Orca Offline** screen, type your Mac's `<IP>:8765` and tap **Connect** to save it. (If you prefer baking your own defaults in before building, edit `DEFAULT_ENDPOINTS` in [`MainActivity.kt`](app/src/main/java/dev/sunmoo/dgen1companion/MainActivity.kt).)

### 3. Connect dGEN1 to Your Mac

- **USB (`adb reverse`, fastest local setup)**:

```bash
adb reverse tcp:8765 tcp:8765
adb shell am start -n dev.sunmoo.dgen1companion/.MainActivity
```

You can also use [`start_dashboard.sh`](start_dashboard.sh) to start the server, bind `adb reverse`, and launch the app in one command (override `DGEN1_SERIAL` or `DGEN1_WIFI` for your device).

- **Wi-Fi (LAN) or Tailscale (wireless / remote)**:
  1. Ensure your Mac server is running with `--host 0.0.0.0`.
  2. Connect both Mac and dGEN1 to the same Wi-Fi or Tailscale network.
  3. On dGEN1, enter `<YOUR_MAC_IP>:8765` in the **Orca Offline** input and tap **Connect**.

> **Security**: All `/api/*` routes only accept loopback, private RFC1918 LAN, and Tailscale CGNAT (`100.64.0.0/10`) client IPs. Set `DGEN1_HUD_TOKEN` to also require token authentication (`X-HUD-Token` header or `?token=` query parameter).

### 4. Always-On Background Service on macOS (Optional)

macOS TCC blocks background `LaunchAgent` processes from accessing `~/Documents`. Use [`deploy_local.sh`](deploy_local.sh) to sync runtime files to `~/.local/share/dgen1-companion` and reload the LaunchAgent.

Create `~/Library/LaunchAgents/dev.sunmoo.dgen1-hud.plist`:

```bash
mkdir -p ~/Library/LaunchAgents
cat <<EOF > ~/Library/LaunchAgents/dev.sunmoo.dgen1-hud.plist
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>dev.sunmoo.dgen1-hud</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/python3</string>
    <string>${HOME}/.local/share/dgen1-companion/dashboard_server.py</string>
    <string>--host</string>
    <string>0.0.0.0</string>
    <string>--port</string>
    <string>8765</string>
  </array>
  <key>WorkingDirectory</key>
  <string>${HOME}/.local/share/dgen1-companion</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>HOME</key>
    <string>${HOME}</string>
    <key>PATH</key>
    <string>${HOME}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:/Applications/Orca.app/Contents/Resources/bin</string>
    <key>PYTHONUNBUFFERED</key>
    <string>1</string>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>/tmp/dgen1-dashboard.log</string>
  <key>StandardErrorPath</key>
  <string>/tmp/dgen1-dashboard.log</string>
</dict>
</plist>
EOF

bash deploy_local.sh
```

Check logs at `/tmp/dgen1-dashboard.log` if needed.

## Environment Variables

| Variable | Default | Description |
| :--- | :--- | :--- |
| `DGEN1_DASH_HOST` | `0.0.0.0` | Server bind address |
| `DGEN1_DASH_PORT` | `8765` | Server bind port |
| `DGEN1_HUD_TOKEN` | _(empty)_ | Optional auth token checked via `X-HUD-Token` or `?token=` |
| `DGEN1_LAST_STATUS_PATH` | `.last_status.json` next to script | Override path for persisted LED/backscreen state JSON |
| `ORCA_CLI_COMMAND` | auto-detected | Path to `orca` CLI binary |
| `DGEN1_AGY_BIN` | auto-detected | Path to `agy` CLI for Stage 2 quick replies |
| `DGEN1_SUGGEST_MODEL` | configured default | Lightweight model override for Stage 2 quick replies |
| `DGEN1_SERIAL` | `dG1408294YZL` | USB ADB device serial used by helper scripts |
| `DGEN1_WIFI` | `192.168.0.228:5555` | Wireless ADB address used by helper scripts |

## Project Files

- `dashboard_server.py`: Mac HTTP server (`0.0.0.0:8765`, Python standard library only)
- `hud.html`: 720x720 square and mobile-responsive 2-tab web UI
- `dgen1_status.py`: ADB status broadcast helper and `.last_status.json` writer
- `deploy_local.sh`: Runtime sync to `~/.local/share/dgen1-companion` and LaunchAgent reloader
- `start_dashboard.sh`: One-shot script for local server + `adb reverse` + app launch
- `test_dashboard_server.py`: Unit tests for parsers, quick-reply engine, and HTTP API
- `app/`: Kotlin Android companion app (`TerminalSDK` integration)
- `docs/intent/companion-purpose.md`: Product intent document (Korean)
- `docs/spec/companion-v2-spec.md`: v2 detailed design specification (Korean)
