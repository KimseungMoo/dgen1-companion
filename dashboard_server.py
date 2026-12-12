#!/usr/bin/env python3
"""Local Orca mini-dashboard HTTP server for dGEN1 (720x720 square HUD)."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlparse

import dgen1_status

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_LAST_STATUS_PATH = BASE_DIR / ".last_status.json"
DEFAULT_HOST = os.environ.get("DGEN1_DASH_HOST", "0.0.0.0")
DEFAULT_PORT = int(os.environ.get("DGEN1_DASH_PORT", "8765"))
DEFAULT_CMD_TIMEOUT = 4.0
DEFAULT_CACHE_TTL = 3.0
TAILSCALE_CGNAT = ipaddress.ip_network("100.64.0.0/10")
WHISPER_MODEL_PATH = Path(os.environ.get("DGEN1_WHISPER_MODEL", str(BASE_DIR / "models" / "ggml-base.bin")))
MAX_AUDIO_BYTES = 5 * 1024 * 1024
AGENT_VOICE_STATE_DIR = Path.home() / "Library" / "Application Support" / "agent-voice"
QUOTA_SCRIPT_PATH = Path.home() / ".config" / "agent-toolkit" / "scripts" / "quota-check.sh"


def read_voice_muted(state_dir=AGENT_VOICE_STATE_DIR):
    vol_path = Path(state_dir) / "volume"
    try:
        val = float(vol_path.read_text(encoding="utf-8").strip())
        return val <= 0.0
    except (OSError, ValueError):
        return False


def toggle_voice_mute(state_dir=AGENT_VOICE_STATE_DIR):
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    vol_path = state_dir / "volume"
    prev_path = state_dir / "volume.prev"
    currently_muted = read_voice_muted(state_dir)
    if currently_muted:
        restore = "1.0"
        try:
            prev = float(prev_path.read_text(encoding="utf-8").strip())
            if prev > 0.0:
                restore = f"{min(2.0, prev):.2f}"
        except (OSError, ValueError):
            pass
        vol_path.write_text(restore + "\n", encoding="utf-8")
        return False
    else:
        try:
            cur = float(vol_path.read_text(encoding="utf-8").strip())
            if cur > 0.0:
                prev_path.write_text(f"{cur:.2f}\n", encoding="utf-8")
        except (OSError, ValueError):
            prev_path.write_text("1.0\n", encoding="utf-8")
        vol_path.write_text("0.0\n", encoding="utf-8")
        return True


def collect_quota_summary(script_path=QUOTA_SCRIPT_PATH):
    info = {"codex5h": None, "codexWeekly": None, "updated_at": time.time()}
    if not Path(script_path).is_file():
        return info
    rc, out, _err, run_err = _run_cmd(["bash", str(script_path)], timeout=8.0)
    if run_err or rc != 0:
        return info
    m5 = re.search(r"5h:\s*remaining=(\d+)%", out)
    mw = re.search(r"weekly:\s*remaining=(\d+)%", out)
    if m5:
        info["codex5h"] = int(m5.group(1))
    if mw:
        info["codexWeekly"] = int(mw.group(1))
    return info


def resolve_whisper_bin():
    for candidate in ("/opt/homebrew/bin/whisper-cli", "/usr/local/bin/whisper-cli", shutil.which("whisper-cli")):
        if candidate and os.path.exists(candidate):
            return candidate
    return ""


def transcribe_wav_bytes(wav_bytes, lang="ko", timeout=25.0):
    whisper_bin = resolve_whisper_bin()
    if not whisper_bin:
        return 503, {"ok": False, "error": "whisper-cli not installed"}
    if not WHISPER_MODEL_PATH.is_file():
        return 503, {"ok": False, "error": f"whisper model missing: {WHISPER_MODEL_PATH.name}"}
    if not wav_bytes or len(wav_bytes) < 44:
        return 400, {"ok": False, "error": "empty audio"}

    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(prefix="dgen1_rec_", suffix=".wav", delete=False) as tf:
            tf.write(wav_bytes)
            tmp_path = tf.name
        rc, out, err, run_err = _run_cmd(
            [whisper_bin, "-m", str(WHISPER_MODEL_PATH), "-l", lang, "-nt", "-np", "-f", tmp_path],
            timeout=timeout,
        )
        if run_err or rc != 0:
            return 502, {"ok": False, "error": (run_err or err.strip() or f"whisper exit {rc}")[:200]}
        text = " ".join(line.strip() for line in out.splitlines() if line.strip()).strip()
        return 200, {"ok": True, "text": text}
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def is_allowed_client_ip(addr):
    if not addr:
        return False
    try:
        ip = ipaddress.ip_address(addr.split("%")[0])
        if ip.is_loopback or ip.is_private:
            return True
        if ip.version == 4 and ip in TAILSCALE_CGNAT:
            return True
    except ValueError:
        return False
    return False


def detect_network_info(port=DEFAULT_PORT):
    tailscale_ip = ""
    for ts_bin in ("/usr/local/bin/tailscale", "/Applications/Tailscale.app/Contents/MacOS/Tailscale", "tailscale"):
        rc, out, _err, run_err = _run_cmd([ts_bin, "ip", "-4"], timeout=1.5)
        if rc == 0 and not run_err and out.strip():
            tailscale_ip = out.strip().splitlines()[0].strip()
            break
    lan_ip = ""
    for iface in ("en0", "en1"):
        rc, out, _err, run_err = _run_cmd(["/usr/sbin/ipconfig", "getifaddr", iface], timeout=1.0)
        if rc == 0 and not run_err and out.strip():
            lan_ip = out.strip().splitlines()[0].strip()
            break
    return {
        "tailscaleIp": tailscale_ip,
        "lanIp": lan_ip,
        "port": port,
    }


def resolve_orca_bin():
    env_bin = os.environ.get("ORCA_CLI_COMMAND", "").strip()
    if env_bin:
        return env_bin
    found = shutil.which("orca")
    if found:
        return found
    mac_app_bin = "/Applications/Orca.app/Contents/Resources/bin/orca"
    if os.path.exists(mac_app_bin):
        return mac_app_bin
    return "orca"


def _parse_json_lenient(text):
    raw = (text or "").strip()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass
    for line in raw.splitlines():
        candidate = line.strip()
        if candidate.startswith("{") or candidate.startswith("["):
            try:
                return json.loads(candidate)
            except json.JSONDecodeError:
                continue
    return None


def _extract_error_message(payload, fallback=""):
    if isinstance(payload, dict) and payload.get("ok") is False:
        err = payload.get("error")
        if isinstance(err, dict):
            return err.get("message") or err.get("code") or fallback or "command failed"
        if isinstance(err, str) and err:
            return err
        return fallback or "command failed"
    return fallback


def _activity_sort_key(value):
    if value is None or value == "":
        return 0.0
    if isinstance(value, (int, float)):
        num = float(value)
        return num / 1000.0 if num > 1e12 else num
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return 0.0
        try:
            num = float(text)
            return num / 1000.0 if num > 1e12 else num
        except ValueError:
            pass
        try:
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return 0.0
    return 0.0


def _run_cmd(args, timeout=DEFAULT_CMD_TIMEOUT):
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or "", None
    except subprocess.TimeoutExpired:
        return -1, "", "", f"timeout after {timeout:.0f}s"
    except OSError as exc:
        return -1, "", "", str(exc)


def parse_orca_status(returncode, stdout, stderr, run_error=None):
    base = {
        "online": False,
        "runtimeState": "offline",
        "reachable": False,
        "appRunning": False,
        "appVersion": "",
        "error": None,
    }
    if run_error:
        base["error"] = run_error
        return base
    payload = _parse_json_lenient(stdout)
    if payload is None:
        base["error"] = (stderr or stdout or f"exit {returncode}").strip()[:200]
        return base
    if isinstance(payload, dict) and payload.get("ok") is False:
        base["error"] = _extract_error_message(payload, f"exit {returncode}")
        return base

    data = payload.get("result", payload) if isinstance(payload, dict) else {}
    if not isinstance(data, dict):
        base["error"] = "unexpected status payload"
        return base

    runtime = data.get("runtime") if isinstance(data.get("runtime"), dict) else {}
    app = data.get("app") if isinstance(data.get("app"), dict) else {}

    runtime_state = (
        runtime.get("state")
        or data.get("runtimeState")
        or data.get("state")
        or ("running" if app.get("running") else "unknown")
    )
    reachable = runtime.get("reachable")
    if reachable is None:
        reachable = data.get("reachable")
    if reachable is None:
        reachable = bool(app.get("running"))

    app_running = app.get("running")
    if app_running is None:
        app_running = data.get("appRunning")
    if app_running is None:
        app_running = bool(reachable)

    app_version = (
        app.get("version")
        or app.get("appVersion")
        or data.get("appVersion")
        or data.get("version")
        or ""
    )

    online = bool(reachable) or (
        bool(app_running)
        and str(runtime_state).lower() in ("running", "ready", "online", "connected", "ok")
    )

    base.update(
        {
            "online": online,
            "runtimeState": str(runtime_state),
            "reachable": bool(reachable),
            "appRunning": bool(app_running),
            "appVersion": str(app_version),
            "error": None if returncode == 0 else (stderr.strip()[:200] or None),
        }
    )
    return base


def parse_worktree_list(returncode, stdout, stderr, run_error=None):
    base = {"total": 0, "items": [], "error": None}
    if run_error:
        base["error"] = run_error
        return base
    payload = _parse_json_lenient(stdout)
    if payload is None:
        base["error"] = (stderr or stdout or f"exit {returncode}").strip()[:200]
        return base
    if isinstance(payload, dict) and payload.get("ok") is False:
        base["error"] = _extract_error_message(payload, f"exit {returncode}")
        return base

    result = payload.get("result", payload) if isinstance(payload, dict) else payload
    raw_items = []
    if isinstance(result, list):
        raw_items = result
    elif isinstance(result, dict):
        for key in ("worktrees", "items", "list", "data"):
            if isinstance(result.get(key), list):
                raw_items = result[key]
                break

    filtered = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        status_raw = str(item.get("workspaceStatus") or item.get("status") or "idle")
        if (
            item.get("archived")
            or item.get("isArchived")
            or item.get("archivedAt")
            or status_raw.lower() == "archived"
        ):
            continue
        path_val = str(item.get("path") or "")
        raw_name = str(item.get("displayName") or item.get("name") or "")
        raw_branch = str(item.get("branch") or item.get("gitBranch") or "")
        short_branch = raw_branch[len("refs/heads/"):] if raw_branch.startswith("refs/heads/") else raw_branch
        folder_name = Path(path_val).name if path_val else ""
        if folder_name and raw_name.lower() in ("", "main", "master", short_branch.lower()):
            display_name = folder_name
        else:
            display_name = raw_name or folder_name or "worktree"
        filtered.append(
            {
                "id": str(item.get("id") or ""),
                "displayName": str(display_name),
                "branch": short_branch,
                "workspaceStatus": status_raw,
                "isUnread": bool(item.get("isUnread") or item.get("unread")),
                "lastActivityAt": item.get("lastActivityAt") or item.get("updatedAt") or "",
                "path": path_val,
            }
        )

    filtered.sort(
        key=lambda wt: (1 if wt["isUnread"] else 0, _activity_sort_key(wt["lastActivityAt"])),
        reverse=True,
    )
    base["total"] = len(filtered)
    base["items"] = filtered[:4]
    return base


def parse_inbox(returncode, stdout, stderr, run_error=None):
    base = {"unreadCount": 0, "totalCount": 0, "items": [], "error": None}
    if run_error:
        base["error"] = run_error
        return base
    payload = _parse_json_lenient(stdout)
    if payload is None:
        base["error"] = (stderr or stdout or f"exit {returncode}").strip()[:200]
        return base
    if isinstance(payload, dict) and payload.get("ok") is False:
        base["error"] = _extract_error_message(payload, f"exit {returncode}")
        return base

    result = payload.get("result", payload) if isinstance(payload, dict) else payload
    raw_items = []
    if isinstance(result, list):
        raw_items = result
    elif isinstance(result, dict):
        for key in ("messages", "items", "inbox", "list"):
            if isinstance(result.get(key), list):
                raw_items = result[key]
                break

    normalized = []
    unread_count = 0
    for msg in raw_items:
        if not isinstance(msg, dict):
            continue
        handled = bool(msg.get("handled", False))
        if not handled or msg.get("unread") or msg.get("isUnread"):
            unread_count += 1
        sender = msg.get("from") or msg.get("sender") or ""
        if isinstance(sender, dict):
            sender = sender.get("name") or sender.get("id") or ""
        ts = _activity_sort_key(
            msg.get("createdAt") or msg.get("timestamp") or msg.get("sentAt") or msg.get("updatedAt")
        )
        normalized.append(
            (
                0 if not handled else 1,
                -ts,
                {
                    "subject": str(msg.get("subject") or msg.get("title") or "(no subject)"),
                    "from": str(sender),
                    "type": str(msg.get("type") or ""),
                    "handled": handled,
                    "priority": str(msg.get("priority") or "normal"),
                },
            )
        )

    normalized.sort(key=lambda pair: (pair[0], pair[1]))
    base["totalCount"] = len(normalized)
    base["unreadCount"] = unread_count
    base["items"] = [entry[2] for entry in normalized[:2]]
    return base


def parse_automations(returncode, stdout, stderr, run_error=None):
    base = {"total": 0, "enabled": 0, "error": None}
    if run_error:
        base["error"] = run_error
        return base
    payload = _parse_json_lenient(stdout)
    if payload is None:
        base["error"] = (stderr or stdout or f"exit {returncode}").strip()[:200]
        return base
    if isinstance(payload, dict) and payload.get("ok") is False:
        base["error"] = _extract_error_message(payload, f"exit {returncode}")
        return base

    result = payload.get("result", payload) if isinstance(payload, dict) else payload
    raw_items = []
    if isinstance(result, list):
        raw_items = result
    elif isinstance(result, dict):
        for key in ("automations", "items", "list", "schedules"):
            if isinstance(result.get(key), list):
                raw_items = result[key]
                break

    enabled = 0
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        if item.get("enabled") is False or item.get("paused") is True:
            continue
        status = str(item.get("status") or item.get("state") or "").lower()
        if (
            item.get("enabled") is True
            or item.get("active") is True
            or item.get("scheduled") is True
            or status in ("enabled", "active", "scheduled", "running")
        ):
            enabled += 1

    base["total"] = len(raw_items)
    base["enabled"] = enabled
    return base


def parse_bot_list(returncode, stdout, stderr, run_error=None):
    base = {"count": 0, "error": None}
    if run_error:
        base["error"] = run_error
        return base

    raw = (stdout or "").strip()
    if returncode != 0:
        base["error"] = (stderr or raw or f"exit {returncode}").strip()[:200]
        return base

    lower = raw.lower()
    if "session_tool_caller_missing" in lower or "shared orca chat" in lower:
        base["error"] = raw[:200]
        return base

    if raw.startswith("{") or raw.startswith("["):
        payload = _parse_json_lenient(raw)
        if isinstance(payload, dict) and payload.get("ok") is False:
            base["error"] = _extract_error_message(payload, "bot list failed")
            return base
        result = payload.get("result", payload) if isinstance(payload, dict) else payload
        if isinstance(result, list):
            base["count"] = len(result)
            return base
        if isinstance(result, dict):
            for key in ("bots", "items", "list"):
                if isinstance(result.get(key), list):
                    base["count"] = len(result[key])
                    return base

    lines = raw.splitlines()
    if any("id address:" in line for line in lines):
        base["count"] = sum(1 for line in lines if "id address:" in line)
        return base

    count = 0
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        low = stripped.lower()
        if low.startswith("no bots") or low.startswith("0 bots") or low.startswith("found 0"):
            continue
        if set(stripped) <= set("-=_|+ "):
            continue
        if low.startswith("name ") or low.startswith("id ") or low == "name" or low.startswith("bot\t"):
            continue
        if low.startswith("total:") or low.startswith("error:"):
            continue
        count += 1
    base["count"] = count
    return base


VOICE_TAG_RE = re.compile(r"<!--\s*voice:\s*(.+?)\s*-->", re.DOTALL)
ANTIGRAVITY_BRAIN_DIR = Path.home() / ".gemini" / "antigravity-cli" / "brain"


def read_last_session_summary(brain_dir=ANTIGRAVITY_BRAIN_DIR):
    """Read latest session's 1-sentence summary from recent Antigravity transcript (zero LLM cost)."""
    default = {"summary": "", "updated_at": None, "source": ""}
    try:
        candidates = list(Path(brain_dir).glob("*/.system_generated/logs/transcript.jsonl"))
        if not candidates:
            return default
        candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        for path in candidates[:3]:
            mtime = path.stat().st_mtime
            size = path.stat().st_size
            with path.open("rb") as fh:
                if size > 65536:
                    fh.seek(size - 65536)
                tail = fh.read().decode("utf-8", errors="ignore")
            matches = VOICE_TAG_RE.findall(tail)
            if matches:
                summary = " ".join(matches[-1].split()).strip()
                if summary:
                    return {
                        "summary": summary[:160],
                        "updated_at": mtime,
                        "source": "Antigravity",
                    }
    except OSError:
        pass
    return default


def _clean_asked_text(raw):
    text = str(raw or "").strip()
    if "[Payload:" in text:
        text = text.split("[Payload:", 1)[0].strip()
    m = re.search(r"Subject:\s*dGEN1\s*음성\s*메모\s*(.+)$", text, re.DOTALL)
    if m:
        return " ".join(m.group(1).split()).strip()
    m2 = re.search(r"Subject:\s*[^\n]+\s+(.+)$", text, re.DOTALL)
    if m2 and text.startswith("──── From:"):
        return " ".join(m2.group(1).split()).strip()
    return " ".join(text.split()).strip()


def _clean_said_text(raw):
    text = str(raw or "").strip()
    if "<!--" in text:
        text = text.split("<!--", 1)[0].strip()
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = text.replace("`", "")
    return " ".join(text.split()).strip()


def parse_dgen1_chats(returncode, stdout, stderr, run_error=None):
    base = {"items": [], "error": None}
    if run_error:
        base["error"] = run_error
        return base
    payload = _parse_json_lenient(stdout)
    if payload is None:
        base["error"] = (stderr or stdout or f"exit {returncode}").strip()[:200]
        return base
    if isinstance(payload, dict) and payload.get("ok") is False:
        base["error"] = _extract_error_message(payload, f"exit {returncode}")
        return base
    result = payload.get("result", payload) if isinstance(payload, dict) else {}
    raw_chats = result.get("chats", []) if isinstance(result, dict) else []
    items = []
    for ch in raw_chats:
        if not isinstance(ch, dict):
            continue
        asked = _clean_asked_text(ch.get("lastAsked"))
        said = _clean_said_text(ch.get("lastSaid"))
        if not asked and not said:
            continue
        items.append(
            {
                "id": str(ch.get("id") or ""),
                "title": str(ch.get("title") or "Chat"),
                "home": bool(ch.get("home")),
                "lastActivityAt": _activity_sort_key(ch.get("lastActivityAt")),
                "asked": asked[:240],
                "said": said[:600],
            }
        )
    items.sort(key=lambda c: c["lastActivityAt"], reverse=True)
    base["items"] = items[:8]
    return base


def read_last_agent_status(path=DEFAULT_LAST_STATUS_PATH):
    default = {"state": "idle", "title": "", "subtitle": "", "updated_at": None}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return default
        return {
            "state": str(data.get("state") or "idle"),
            "title": str(data.get("title") or ""),
            "subtitle": str(data.get("subtitle") or ""),
            "updated_at": data.get("updated_at"),
        }
    except (OSError, json.JSONDecodeError):
        return default


class StateCollector:
    """Collects Orca + dGEN1 agent status with short TTL caching."""

    def __init__(
        self,
        orca_bin=None,
        last_status_path=DEFAULT_LAST_STATUS_PATH,
        cache_ttl=DEFAULT_CACHE_TTL,
        cmd_timeout=DEFAULT_CMD_TIMEOUT,
        cmd_runner=_run_cmd,
    ):
        self.orca_bin = orca_bin or resolve_orca_bin()
        self.last_status_path = Path(last_status_path)
        self.cache_ttl = float(cache_ttl)
        self.cmd_timeout = float(cmd_timeout)
        self.cmd_runner = cmd_runner
        self._lock = threading.Lock()
        self._cached_state = None
        self._cached_at = 0.0
        self._net_info = None
        self._net_checked_at = 0.0
        self._quota_info = None
        self._quota_checked_at = 0.0

    def invalidate(self):
        with self._lock:
            self._cached_at = 0.0

    def get_state(self, force=False):
        now = time.monotonic()
        with self._lock:
            if (
                not force
                and self._cached_state is not None
                and (now - self._cached_at) < self.cache_ttl
            ):
                return self._cached_state

        state = self._collect_fresh()
        with self._lock:
            self._cached_state = state
            self._cached_at = time.monotonic()
        return state

    def _run_orca(self, subargs):
        return self.cmd_runner([self.orca_bin] + list(subargs), self.cmd_timeout)

    def _collect_fresh(self):
        commands = {
            "orca": (["status", "--json"], parse_orca_status),
            "worktrees": (["worktree", "list", "--json"], parse_worktree_list),
            "inbox": (["orchestration", "inbox", "--json"], parse_inbox),
            "automations": (["automations", "list", "--json"], parse_automations),
            "bots": (["bot", "list"], parse_bot_list),
            "dgen1Chats": (["bot", "chats", "--bot", "dGEN1", "--json"], parse_dgen1_chats),
        }

        results = {}
        with ThreadPoolExecutor(max_workers=len(commands)) as pool:
            futures = {
                key: pool.submit(self._run_orca, spec[0])
                for key, spec in commands.items()
            }
            for key, fut in futures.items():
                parser = commands[key][1]
                try:
                    rc, out, err, run_err = fut.result()
                    results[key] = parser(rc, out, err, run_err)
                except Exception as exc:
                    results[key] = parser(-1, "", "", str(exc))

        errors = []
        for key in ("orca", "worktrees", "inbox", "automations", "bots"):
            err_msg = results[key].get("error")
            if err_msg:
                errors.append(f"{key}: {err_msg}")

        now_mono = time.monotonic()
        if self._net_info is None or (now_mono - self._net_checked_at) > 60.0:
            self._net_info = detect_network_info(DEFAULT_PORT)
            self._net_checked_at = now_mono
        if self._quota_info is None or (now_mono - self._quota_checked_at) > 300.0:
            self._quota_info = collect_quota_summary()
            self._quota_checked_at = now_mono

        return {
            "timestamp": time.time(),
            "partial": len(errors) > 0,
            "errors": errors,
            "orca": results["orca"],
            "agent": read_last_agent_status(self.last_status_path),
            "lastSession": read_last_session_summary(),
            "worktrees": results["worktrees"],
            "inbox": results["inbox"],
            "automations": results["automations"],
            "bots": results["bots"],
            "dgen1Chats": results["dgen1Chats"],
            "quota": self._quota_info,
            "voiceMuted": read_voice_muted(),
            "network": self._net_info,
        }


ALLOWED_VOICE_BOTS = ("dGEN1", "업무비서", "알림비서", "가계비서", "집안관리", "은지기록")


class ActionExecutor:
    """Executes HUD touch actions (clear LED, focus Orca, open worktree, voice note)."""

    def __init__(
        self,
        last_status_path=DEFAULT_LAST_STATUS_PATH,
        status_script_path=BASE_DIR / "dgen1_status.py",
        cmd_runner=_run_cmd,
        orca_bin=None,
    ):
        self.last_status_path = Path(last_status_path)
        self.status_script_path = Path(status_script_path)
        self.cmd_runner = cmd_runner
        self.orca_bin = orca_bin or resolve_orca_bin()

    def execute(self, action, payload=None):
        payload = payload if isinstance(payload, dict) else {}
        if action == "clear":
            dgen1_status.write_last_status("clear", "", "", path=self.last_status_path)
            rc, _out, err, run_err = self.cmd_runner(
                [sys.executable, str(self.status_script_path), "clear"],
                3.0,
            )
            return 200, {
                "ok": True,
                "action": "clear",
                "adbSent": rc == 0 and run_err is None,
                "warning": run_err or (err.strip() if rc != 0 and err.strip() else None),
            }

        if action == "toggle_mute":
            muted = toggle_voice_mute()
            return 200, {"ok": True, "action": "toggle_mute", "voiceMuted": muted}

        if action == "focus_orca":
            rc, _out, err, run_err = self.cmd_runner(["open", "-a", "Orca"], 3.0)
            ok = rc == 0 and run_err is None
            return 200, {
                "ok": ok,
                "action": "focus_orca",
                "error": None if ok else (run_err or err.strip() or f"exit {rc}"),
            }

        if action == "open_worktree":
            wt_id = str(payload.get("id") or "").strip()
            wt_path = str(payload.get("path") or "").strip()
            selector = f"id:{wt_id}" if wt_id else (f"path:{wt_path}" if wt_path else "")
            activated = False
            warn = None
            if selector:
                rc, _out, err, run_err = self.cmd_runner(
                    [self.orca_bin, "worktree", "activate", "--environment", "local", "--worktree", selector],
                    4.0,
                )
                activated = rc == 0 and run_err is None
                if not activated:
                    warn = run_err or err.strip()[:160] or None
            rc2, _out2, err2, run_err2 = self.cmd_runner(["open", "-a", "Orca"], 3.0)
            focused = rc2 == 0 and run_err2 is None
            return 200, {
                "ok": activated or focused,
                "action": "open_worktree",
                "activated": activated,
                "focused": focused,
                "warning": warn,
            }

        if action == "voice_note":
            bot = str(payload.get("bot") or "dGEN1").strip()
            text = str(payload.get("text") or "").strip()
            if bot not in ALLOWED_VOICE_BOTS:
                return 400, {"ok": False, "error": f"unsupported bot: {bot}"}
            if not text:
                return 400, {"ok": False, "error": "empty note text"}
            rc, _out, err, run_err = self.cmd_runner(
                [
                    self.orca_bin,
                    "orchestration",
                    "send",
                    "--environment",
                    "local",
                    "--from",
                    "dgen1-hud",
                    "--to",
                    f"bot:{bot}",
                    "--type",
                    "handoff",
                    "--subject",
                    "dGEN1 음성 메모",
                    "--body",
                    text[:2000],
                ],
                8.0,
            )
            ok = rc == 0 and run_err is None
            if ok:
                dgen1_status.write_last_status("done", f"{bot} 전달됨", text[:160], path=self.last_status_path)
            return (200 if ok else 502), {
                "ok": ok,
                "action": "voice_note",
                "bot": bot,
                "error": None if ok else (run_err or err.strip()[:200] or f"exit {rc}"),
            }

        return 400, {"ok": False, "error": f"unknown action: {action}"}


HUD_HTML_PATH = BASE_DIR / "hud.html"


def load_hud_html():
    return HUD_HTML_PATH.read_text(encoding="utf-8")


HUD_HTML = load_hud_html()


def make_handler(collector, action_executor):
    class DashboardHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            sys.stderr.write(
                f"[{time.strftime('%H:%M:%S')}] {self.address_string()} - {format % args}\n"
            )

        def _send_bytes(self, status_code, content_type, body_bytes):
            self.send_response(status_code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body_bytes)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body_bytes)

        def _send_json(self, status_code, payload):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status_code, "application/json; charset=utf-8", body)

        def do_HEAD(self):
            parsed = urlparse(self.path)
            if parsed.path in ("/", "/index.html", "/health", "/api/state"):
                self.send_response(200)
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
            self.send_response(404)
            self.end_headers()

        def do_GET(self):
            parsed = urlparse(self.path)
            if parsed.path in ("/", "/index.html"):
                self._send_bytes(200, "text/html; charset=utf-8", load_hud_html().encode("utf-8"))
                return
            if parsed.path == "/health":
                self._send_json(200, {"ok": True})
                return
            if parsed.path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
                return
            if parsed.path == "/api/state":
                qs = parse_qs(parsed.query)
                force = qs.get("refresh", ["0"])[0] in ("1", "true", "yes")
                state = collector.get_state(force=force)
                self._send_json(200, state)
                return
            self._send_json(404, {"ok": False, "error": "not found"})

        def do_POST(self):
            parsed = urlparse(self.path)
            if parsed.path not in ("/api/action", "/api/transcribe"):
                self._send_json(404, {"ok": False, "error": "not found"})
                return

            client_ip = self.client_address[0] if self.client_address else ""
            if not is_allowed_client_ip(client_ip):
                self._send_json(403, {"ok": False, "error": "forbidden client ip"})
                return

            required_token = os.environ.get("DGEN1_HUD_TOKEN", "").strip()
            if required_token:
                qs = parse_qs(parsed.query)
                provided = (self.headers.get("X-HUD-Token") or qs.get("token", [""])[0]).strip()
                if provided != required_token:
                    self._send_json(401, {"ok": False, "error": "invalid token"})
                    return

            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send_json(400, {"ok": False, "error": "invalid content-length"})
                return

            if parsed.path == "/api/transcribe":
                if length <= 0 or length > MAX_AUDIO_BYTES:
                    self._send_json(400, {"ok": False, "error": "invalid audio size"})
                    return
                wav_bytes = self.rfile.read(length)
                qs = parse_qs(parsed.query)
                lang = qs.get("lang", ["ko"])[0] or "ko"
                status_code, result = transcribe_wav_bytes(wav_bytes, lang=lang)
                self._send_json(status_code, result)
                return

            raw = self.rfile.read(min(max(length, 0), 65536))
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"ok": False, "error": "invalid json"})
                return

            if not isinstance(payload, dict) or not isinstance(payload.get("action"), str):
                self._send_json(400, {"ok": False, "error": "missing action"})
                return

            action = payload["action"]
            status_code, result = action_executor.execute(action, payload)
            if action in ("clear", "voice_note", "toggle_mute"):
                collector.invalidate()
            self._send_json(status_code, result)

    return DashboardHandler


def create_server(host=DEFAULT_HOST, port=DEFAULT_PORT, collector=None, action_executor=None):
    coll = collector or StateCollector()
    exec_ = action_executor or ActionExecutor()
    handler_cls = make_handler(coll, exec_)
    return ThreadingHTTPServer((host, port), handler_cls)


def main():
    parser = argparse.ArgumentParser(description="dGEN1 local Orca mini-dashboard server.")
    parser.add_argument("--host", default=DEFAULT_HOST, help="Bind host (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Bind port (default: 8765)")
    args = parser.parse_args()

    server = create_server(host=args.host, port=args.port)
    sys.stderr.write(f"dGEN1 Orca HUD listening on http://{args.host}:{args.port}\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
