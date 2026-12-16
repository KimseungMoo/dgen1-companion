#!/usr/bin/env python3
"""Local Orca Companion v2 HTTP server for dGEN1 (720x720 square monitor & quick-reply controller)."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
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
from urllib.parse import parse_qs, unquote, urlparse

import dgen1_status

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_LAST_STATUS_PATH = BASE_DIR / ".last_status.json"
DEFAULT_HOST = os.environ.get("DGEN1_DASH_HOST", "0.0.0.0")
DEFAULT_PORT = int(os.environ.get("DGEN1_DASH_PORT", "8765"))
DEFAULT_CMD_TIMEOUT = 5.0
DEFAULT_CACHE_TTL = 3.0
TAILSCALE_CGNAT = ipaddress.ip_network("100.64.0.0/10")
HIDDEN_BOT_NAMES = frozenset({"dGEN1"})
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{4,100}$")
VOICE_TAG_RE = re.compile(r"<!--\s*voice:\s*(.+?)\s*-->", re.DOTALL)
MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")

TOOL_LABELS = {
    "read_file": "파일 확인",
    "write_file": "파일 작성",
    "edit_file": "파일 수정",
    "run_command": "명령 실행",
    "execute": "명령 실행",
    "search_web": "웹 검색",
    "invoke_subagent": "서브에이전트 위임",
    "update_steps": "단계 갱신",
    "call_mcp_tool": "외부 도구 호출",
    "ask_question": "사용자 질문",
}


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


def resolve_agy_bin():
    env_bin = os.environ.get("DGEN1_AGY_BIN", "").strip()
    if env_bin:
        return env_bin
    for candidate in (
        str(Path.home() / ".local" / "bin" / "agy"),
        "/opt/homebrew/bin/agy",
        "/usr/local/bin/agy",
        shutil.which("agy"),
    ):
        if candidate and os.path.exists(candidate):
            return candidate
    return ""


def _parse_json_lenient(text):
    raw = (text or "").strip()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass
    # Strip markdown code fences if present
    fenced = re.search(r"```(?:json)?\s*([\[{].*?[\]}])\s*```", raw, re.DOTALL)
    if fenced:
        try:
            return json.loads(fenced.group(1))
        except json.JSONDecodeError:
            pass
    # Try first bracketed JSON array or object
    for open_ch, close_ch in (("[", "]"), ("{", "}")):
        start = raw.find(open_ch)
        end = raw.rfind(close_ch)
        if start != -1 and end > start:
            try:
                return json.loads(raw[start : end + 1])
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


def _timestamp_sec(value):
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


def _run_cmd(args, timeout=DEFAULT_CMD_TIMEOUT, cwd=None):
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=cwd,
            check=False,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or "", None
    except subprocess.TimeoutExpired:
        return -1, "", "", f"timeout after {timeout:.0f}s"
    except OSError as exc:
        return -1, "", "", str(exc)


def normalize_agent_state(raw_state):
    val = str(raw_state or "").strip().lower()
    if val in ("blocked", "waiting", "needs_input", "needs-input", "approval"):
        return "needs_input"
    if val in ("working", "running", "in_progress", "in-progress", "active"):
        return "working"
    if val in ("error", "failed"):
        return "error"
    if val in ("done", "idle", "completed", "finished"):
        return "done"
    return "done"


def extract_voice_summary(text):
    if not text:
        return ""
    matches = VOICE_TAG_RE.findall(str(text))
    if not matches:
        return ""
    return " ".join(matches[-1].split()).strip()


def clean_markdown_preview(raw, max_len=200):
    text = str(raw or "").strip()
    if not text:
        return ""
    text = VOICE_TAG_RE.sub("", text)
    text = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)
    text = MD_LINK_RE.sub(r"\1", text)
    text = re.sub(r"^#{1,6}\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    text = re.sub(r"^\s*[-*•]\s+", "• ", text, flags=re.MULTILINE)
    text = " ".join(text.split()).strip()
    if len(text) > max_len:
        return text[: max_len - 1].rstrip() + "…"
    return text


def clean_detail_body(raw, max_len=4000):
    text = str(raw or "").strip()
    if not text:
        return ""
    text = VOICE_TAG_RE.sub("", text)
    text = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)
    text = MD_LINK_RE.sub(r"\1", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = text.strip()
    if len(text) > max_len:
        return text[: max_len - 1].rstrip() + "…"
    return text


def clean_prompt_text(raw, max_len=140):
    text = str(raw or "").strip()
    if not text:
        return ""
    if "[Payload:" in text:
        text = text.split("[Payload:", 1)[0].strip()
    m = re.search(r"Subject:\s*[^\n]+\s+(.+)$", text, re.DOTALL)
    if m and text.startswith("──── From:"):
        text = m.group(1)
    text = " ".join(text.split()).strip()
    if len(text) > max_len:
        return text[: max_len - 1].rstrip() + "…"
    return text


def friendly_tool_label(tool_name):
    raw = str(tool_name or "").strip()
    if not raw:
        return "도구 실행"
    return TOOL_LABELS.get(raw, raw)


def parse_orca_status(returncode, stdout, stderr, run_error=None):
    base = {"online": False, "runtimeState": "offline", "error": None}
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
    runtime_state = str(
        runtime.get("state")
        or data.get("runtimeState")
        or ("running" if app.get("running") else "unknown")
    )
    reachable = runtime.get("reachable")
    if reachable is None:
        reachable = bool(app.get("running"))
    online = bool(reachable) or (
        bool(app.get("running"))
        and runtime_state.lower() in ("running", "ready", "online", "connected", "ok")
    )
    return {"online": online, "runtimeState": runtime_state, "error": None}


def parse_bot_catalog(returncode, stdout, stderr, run_error=None):
    base = {"localBots": {}, "remoteBots": set(), "error": None}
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
    raw_bots = result.get("bots", []) if isinstance(result, dict) else []
    for bot in raw_bots:
        if not isinstance(bot, dict):
            continue
        name = str(bot.get("name") or "").strip()
        if not name:
            continue
        if bot.get("server"):
            # v2.0 (decision 4A): remote paired-server bots deferred to v2.1
            base["remoteBots"].add(name)
            continue
        base["localBots"][name] = {
            "id": str(bot.get("id") or ""),
            "name": name,
            "specialty": str(bot.get("specialty") or "").strip(),
            "paused": bool(bot.get("paused")),
        }
    return base


def parse_worktree_ps(returncode, stdout, stderr, run_error=None):
    """Extract unread flags, branch, repo, prompt, and address keyed by orcaSessionId & worktreeId."""
    base = {"bySession": {}, "byWorktree": {}, "error": None}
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
    wts = result.get("worktrees", []) if isinstance(result, dict) else []
    for wt in wts:
        if not isinstance(wt, dict):
            continue
        wt_id = str(wt.get("worktreeId") or "")
        raw_branch = str(wt.get("branch") or "")
        short_branch = raw_branch[len("refs/heads/") :] if raw_branch.startswith("refs/heads/") else raw_branch
        wt_meta = {
            "worktreeId": wt_id,
            "repo": str(wt.get("repo") or ""),
            "displayName": str(wt.get("displayName") or ""),
            "branch": short_branch,
            "path": str(wt.get("path") or ""),
            "unread": bool(wt.get("unread")),
            "isActive": bool(wt.get("isActive")),
            "lastActivityAt": _timestamp_sec(wt.get("lastActivityAt")),
        }
        if wt_id:
            base["byWorktree"][wt_id] = wt_meta
        for ag in wt.get("agents") or []:
            if not isinstance(ag, dict):
                continue
            sid = str(ag.get("orcaSessionId") or "").strip()
            if not sid:
                continue
            base["bySession"][sid] = {
                "worktreeId": wt_id,
                "repo": wt_meta["repo"],
                "branch": short_branch,
                "path": wt_meta["path"],
                "unread": wt_meta["unread"],
                "prompt": str(ag.get("prompt") or ""),
                "address": str(ag.get("address") or ""),
                "conversationName": str(ag.get("conversationName") or ""),
                "taskTitle": str(ag.get("taskTitle") or ""),
            }
    return base


def parse_agent_list(returncode, stdout, stderr, run_error=None):
    base = {"agents": [], "error": None}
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
    raw_agents = result.get("agents", []) if isinstance(result, dict) else []
    for ag in raw_agents:
        if not isinstance(ag, dict):
            continue
        sid = str(ag.get("orcaSessionId") or "").strip()
        if not sid:
            continue
        base["agents"].append(
            {
                "id": sid,
                "kind": str(ag.get("kind") or "chat"),
                "agent": str(ag.get("agent") or ""),
                "state": normalize_agent_state(ag.get("state")),
                "rawState": str(ag.get("state") or ""),
                "worktreeId": str(ag.get("worktreeId") or ""),
                "workspace": str(ag.get("workspace") or ""),
                "repo": str(ag.get("repo") or ""),
                "title": str(ag.get("title") or ""),
                "lastAssistantMessage": str(ag.get("lastAssistantMessage") or ""),
                "updatedAt": _timestamp_sec(ag.get("updatedAt")),
            }
        )
    return base


def parse_bot_chats_for_bot(bot_name, returncode, stdout, stderr, run_error=None):
    """Parse `orca bot chats --bot <name> --json` for non-closed bot conversations."""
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
    for ch in raw_chats:
        if not isinstance(ch, dict) or ch.get("closed"):
            continue
        cid = str(ch.get("id") or "").strip()
        if not cid:
            continue
        asked = clean_prompt_text(ch.get("lastAsked") or "", 140)
        said_raw = str(ch.get("lastSaid") or "")
        voice_summary = extract_voice_summary(said_raw)
        preview = voice_summary or clean_markdown_preview(said_raw, 190)
        if not asked and not preview:
            continue
        chat_title = str(ch.get("title") or "").strip()
        headline = asked or (chat_title if chat_title and chat_title != bot_name else "최근 대화")
        base["items"].append(
            {
                "id": cid,
                "category": "bot",
                "kind": "chat",
                "agent": "antigravity",
                "state": "done",
                "unread": False,
                "source": bot_name,
                "branch": "",
                "title": headline,
                "prompt": asked,
                "preview": preview,
                "voiceSummary": voice_summary,
                "worktreeId": "",
                "path": "",
                "updatedAt": _timestamp_sec(ch.get("lastActivityAt")),
            }
        )
    return base


def parse_agent_read(returncode, stdout, stderr, run_error=None):
    base = {
        "ok": False,
        "state": "",
        "kind": "chat",
        "agent": "",
        "lastPrompt": "",
        "lastAssistantRaw": "",
        "lastAssistantBody": "",
        "voiceSummary": "",
        "recentTools": [],
        "recentTurns": [],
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
    result = payload.get("result", payload) if isinstance(payload, dict) else {}
    entries = result.get("entries", []) if isinstance(result, dict) else []

    last_prompt = ""
    last_assistant = ""
    tools = []
    turns = []

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        kind = str(entry.get("kind") or "")
        if kind == "message":
            role = str(entry.get("role") or "")
            text = str(entry.get("text") or "").strip()
            if not text:
                continue
            if role == "user":
                last_prompt = text
                turns.append({"role": "user", "text": clean_prompt_text(text, 300)})
            elif role == "assistant":
                last_assistant = text
                turns.append({"role": "assistant", "text": clean_detail_body(text, 1600)})
        elif kind == "tool":
            name = str(entry.get("name") or "")
            state = str(entry.get("state") or "completed")
            tools.append({"name": name, "label": friendly_tool_label(name), "state": state})

    base.update(
        {
            "ok": True,
            "state": normalize_agent_state(result.get("state")) if result.get("state") else "",
            "kind": str(result.get("kind") or "chat"),
            "agent": str(result.get("agent") or ""),
            "lastPrompt": clean_prompt_text(last_prompt, 320),
            "lastAssistantRaw": last_assistant,
            "lastAssistantBody": clean_detail_body(last_assistant, 4000),
            "voiceSummary": extract_voice_summary(last_assistant),
            "recentTools": tools[-5:],
            "recentTurns": turns[-4:],
            "error": None,
        }
    )
    return base


def extract_rule_suggestions(assistant_text, state="done", category="session"):
    """Stage 1: zero-latency rule-based quick reply extractor.

    Returns (suggestions: list[{"label": str, "text": str}], needs_llm: bool).
    """
    text = str(assistant_text or "").strip()
    if state == "working":
        return (
            [
                {"label": "진행 요약", "text": "현재 진행 상황 짧게 요약해줘"},
                {"label": "핵심만 보고", "text": "완료되면 핵심 결과만 알려줘"},
            ],
            False,
        )

    if not text:
        return (
            [
                {"label": "상태 확인", "text": "현재 상태 알려줘"},
                {"label": "계속 진행", "text": "계속 진행해줘"},
            ],
            False,
        )

    suggestions = []
    seen_texts = set()

    def add_chip(label, send_text):
        clean_label = " ".join(str(label).split()).strip()
        clean_send = " ".join(str(send_text).split()).strip()
        if not clean_label or not clean_send or clean_send in seen_texts:
            return
        if len(clean_label) > 26:
            clean_label = clean_label[:25].rstrip() + "…"
        seen_texts.add(clean_send)
        suggestions.append({"label": clean_label, "text": clean_send})

    # 1) Detect multi-question recommended options (e.g., "권장" appears >= 2 times)
    rec_count = len(re.findall(r"\(권장\)|권장안", text))
    if rec_count >= 2:
        add_chip("권장안으로 진행", "권장안으로 진행")

    # 2) Detect numbered choices near the end of the message (1. / 2. / 3. or ① / ② / ③)
    tail_lines = [line.strip() for line in text.splitlines()[-24:] if line.strip()]
    numbered = []
    for line in tail_lines:
        m = re.match(r"^(?:[-*]\s*)?(?:\*\*)?(\d{1,2})[.)]\s*(?:\*\*)?(.+)$", line)
        if m:
            num = int(m.group(1))
            if 1 <= num <= 4:
                title = clean_markdown_preview(m.group(2), 40)
                # Take concise phrase before colon or em-dash
                title = re.split(r"[:：]| - ", title, maxsplit=1)[0].strip()
                if title:
                    numbered.append((num, title))
    # Only treat as selectable options if sequential starting from 1 and 2..4 items
    nums = [n for n, _ in numbered]
    if len(numbered) >= 2 and nums[0] == 1 and len(set(nums)) == len(nums) and max(nums) <= 4:
        for num, title in numbered[:3]:
            add_chip(f"{num}. {title}", f"{num}번으로 진행해줘")

    # 3) Detect A / B option patterns when numbered options weren't found
    if len(suggestions) < 2:
        ab_matches = re.findall(
            r"(?:^|\n)\s*(?:[-*]\s*)?(?:\*\*)?([A-C])(?:\s*\(권장\))?(?:\*\*)?\s*[:：)\-]\s*([^\n]{2,48})",
            text[-1200:],
        )
        seen_letters = []
        for letter, desc in ab_matches:
            if letter not in [x[0] for x in seen_letters]:
                seen_letters.append((letter, clean_markdown_preview(desc, 24)))
        if len(seen_letters) >= 2 and seen_letters[0][0] == "A":
            for letter, desc in seen_letters[:3]:
                short_desc = re.split(r"[:：,]", desc, maxsplit=1)[0].strip()
                add_chip(f"{letter}. {short_desc}", f"{letter}안으로 진행해줘")

    # 4) Detect explicit confirmation / approval prompts when explicit choices weren't already found
    tail_text = " ".join(tail_lines[-6:])
    confirm_re = re.compile(
        r"(확정|진행할까요|진행해\s*도|맞나요|승인|어느\s*쪽|어떻게\s*할까요|Yes\s*/\s*no|골라\s*주세요|선택해\s*주세요|알려\s*주세요)",
        re.IGNORECASE,
    )
    if len(suggestions) < 2 and confirm_re.search(tail_text):
        add_chip("진행해줘", "진행해줘")
        add_chip("수정할 부분 있어", "수정할 부분이 있어. 잠시만 기다려줘")
        add_chip("보류", "일단 보류해줘")

    has_explicit_choices = len(suggestions) >= 2
    if not suggestions:
        if category == "bot":
            add_chip("확인했어", "확인했어")
            add_chip("자세히 알려줘", "핵심 내용 좀 더 자세히 알려줘")
            add_chip("다음 할 일 정리", "지금 기준으로 다음 할 일 정리해줘")
        else:
            add_chip("확인했어", "확인했어")
            add_chip("다음 단계 진행", "다음 단계 진행해줘")
            add_chip("변경 요약", "핵심 변경사항만 짧게 요약해줘")

    # Request Stage 2 lightweight LLM enrichment when choices were generic or freeform
    needs_llm = (not has_explicit_choices) or (len(suggestions) < 3 and len(text) > 120)
    return suggestions[:4], needs_llm


class SuggestionEngine:
    """On-demand lightweight LLM suggestion enricher with hash-based TTL cache."""

    def __init__(self, agy_bin=None, cmd_runner=_run_cmd, ttl_sec=1800.0, max_entries=64):
        self.agy_bin = agy_bin if agy_bin is not None else resolve_agy_bin()
        self.cmd_runner = cmd_runner
        self.ttl_sec = float(ttl_sec)
        self.max_entries = int(max_entries)
        self._lock = threading.Lock()
        self._cache = {}  # key -> {"suggestions": [...], "ts": float, "status": "ready"|"error"}
        self._inflight = set()
        self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="dgen1-suggest")

    @staticmethod
    def message_hash(session_id, text):
        raw = f"{session_id}:{text}".encode("utf-8", errors="ignore")
        return hashlib.sha256(raw).hexdigest()[:16]

    def get_cached(self, msg_hash):
        now = time.monotonic()
        with self._lock:
            entry = self._cache.get(msg_hash)
            if entry and (now - entry["ts"]) < self.ttl_sec:
                return entry["status"], list(entry["suggestions"])
            if msg_hash in self._inflight:
                return "pending", []
        return "miss", []

    def request_async(self, session_id, assistant_text, category="session", last_prompt=""):
        msg_hash = self.message_hash(session_id, assistant_text)
        status, cached = self.get_cached(msg_hash)
        if status in ("ready", "pending", "error"):
            return msg_hash, status, cached

        if not self.agy_bin or not assistant_text.strip():
            return msg_hash, "disabled", []

        with self._lock:
            if msg_hash in self._inflight:
                return msg_hash, "pending", []
            self._inflight.add(msg_hash)

        self._pool.submit(self._generate_worker, msg_hash, assistant_text, category, last_prompt)
        return msg_hash, "pending", []

    def _generate_worker(self, msg_hash, assistant_text, category, last_prompt):
        suggestions = []
        status = "error"
        try:
            model = os.environ.get("DGEN1_SUGGEST_MODEL", "gemini-4-hydrogen-low").strip()
            snippet = clean_detail_body(assistant_text, 1400)
            prompt_ctx = clean_prompt_text(last_prompt, 200)
            role_hint = "개인 비서 봇" if category == "bot" else "개발·작업 AI 세션"
            prompt = (
                f"너는 {role_hint}의 응답을 보고 사용자가 휴대 기기에서 원탭으로 보낼 후속 답변 후보를 만드는 도우미다.\n"
                "규칙:\n"
                "- 한국어 짧은 문장 3개 또는 4개만 JSON 배열([\"...\"])로 출력\n"
                "- 각 항목은 22자 이내의 자연스러운 실제 사용자 지시/답변\n"
                "- 메시지에 선택지·질문이 있으면 그 선택을 직접 반영\n"
                "- 설명·코드블록 없이 JSON 배열만 출력\n\n"
                f"이전 요청: {prompt_ctx or '(없음)'}\n"
                f"최신 응답:\n{snippet}"
            )
            cmd = [
                self.agy_bin,
                "--model",
                model,
                "--disable-slash-commands",
                "--print-timeout",
                "12s",
                "-p",
                prompt,
            ]
            rc, out, _err, run_err = self.cmd_runner(cmd, 15.0, tempfile.gettempdir())
            if rc == 0 and not run_err:
                parsed = _parse_json_lenient(out)
                if isinstance(parsed, list):
                    seen = set()
                    for item in parsed:
                        if not isinstance(item, str):
                            continue
                        val = " ".join(item.split()).strip()
                        if not val or val in seen:
                            continue
                        seen.add(val)
                        label = val if len(val) <= 24 else (val[:23].rstrip() + "…")
                        suggestions.append({"label": label, "text": val[:80]})
                        if len(suggestions) >= 4:
                            break
                    if suggestions:
                        status = "ready"
        except Exception:
            status = "error"
        finally:
            now = time.monotonic()
            with self._lock:
                self._inflight.discard(msg_hash)
                if len(self._cache) >= self.max_entries:
                    oldest = sorted(self._cache.items(), key=lambda kv: kv[1]["ts"])[:8]
                    for k, _ in oldest:
                        self._cache.pop(k, None)
                self._cache[msg_hash] = {
                    "suggestions": suggestions,
                    "ts": now,
                    "status": status,
                }

    def shutdown(self):
        self._pool.shutdown(wait=False)


class StateCollector:
    """Collects live Orca sessions, local bots, and aggregate hardware LED/backscreen state."""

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
        self._bot_catalog = None
        self._bot_catalog_at = 0.0
        self._bot_chats_cache = []
        self._bot_chats_at = None
        self._prev_session_states = {}  # id -> state
        self._recent_done_at = {}  # id -> epoch sec when transitioned working -> done
        self._ack_until_ts = 0.0
        self._ack_working_sig = ""
        self._last_working_sig = ""

    def invalidate(self):
        with self._lock:
            self._cached_at = 0.0

    def acknowledge_led(self):
        with self._lock:
            self._ack_until_ts = time.time()
            self._ack_working_sig = self._last_working_sig
            self._recent_done_at.clear()
            self._cached_at = 0.0

    def resume_led(self):
        with self._lock:
            self._ack_until_ts = 0.0
            self._ack_working_sig = ""
            self._cached_at = 0.0

    def get_overview(self, force=False):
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
        now_mono = time.monotonic()
        fetch_bots = self._bot_catalog is None or (now_mono - self._bot_catalog_at) > 60.0

        commands = {
            "orca": (["status", "--json"], parse_orca_status),
            "agents": (["agent", "list", "--json"], parse_agent_list),
            "ps": (["worktree", "ps", "--limit", "30", "--json"], parse_worktree_ps),
        }
        if fetch_bots:
            commands["bots"] = (["bot", "list", "--json"], parse_bot_catalog)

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

        if fetch_bots and not results["bots"].get("error"):
            self._bot_catalog = results["bots"]
            self._bot_catalog_at = now_mono
        bot_catalog = self._bot_catalog or results.get("bots") or {"localBots": {}, "remoteBots": set()}

        local_bot_names = set(bot_catalog.get("localBots", {}).keys())
        active_local_bots = sorted(name for name in local_bot_names if name not in HIDDEN_BOT_NAMES)

        # Supplement bot chats via `orca bot chats` (10s TTL) so sleeping/unlisted bot threads remain visible
        if active_local_bots and (self._bot_chats_at is None or (now_mono - self._bot_chats_at) > 10.0):
            merged_bot_chats = []
            with ThreadPoolExecutor(max_workers=min(6, len(active_local_bots))) as pool:
                chat_futs = {
                    bname: pool.submit(self._run_orca, ["bot", "chats", "--bot", bname, "--json"])
                    for bname in active_local_bots
                }
                for bname, fut in chat_futs.items():
                    try:
                        rc, out, err, run_err = fut.result()
                        parsed = parse_bot_chats_for_bot(bname, rc, out, err, run_err)
                        merged_bot_chats.extend(parsed.get("items", []))
                    except Exception:
                        continue
            self._bot_chats_cache = merged_bot_chats
            self._bot_chats_at = now_mono

        ps_by_session = results["ps"].get("bySession", {})
        ps_by_worktree = results["ps"].get("byWorktree", {})

        sessions = []
        bots = []
        seen_bot_ids = set()

        for ag in results["agents"].get("agents", []):
            sid = ag["id"]
            ps_info = ps_by_session.get(sid) or {}
            wt_info = ps_by_worktree.get(ag["worktreeId"]) or {}

            repo = ag["repo"] or ps_info.get("repo") or wt_info.get("repo") or ""
            workspace = ag["workspace"] or wt_info.get("displayName") or ""
            branch = ps_info.get("branch") or wt_info.get("branch") or ""
            wt_path = ps_info.get("path") or wt_info.get("path") or ""
            unread = bool(ps_info.get("unread") or wt_info.get("unread"))
            prompt = clean_prompt_text(ps_info.get("prompt") or "", 140)

            is_bot = (workspace in local_bot_names) or (repo == "Bots")
            if is_bot and workspace in HIDDEN_BOT_NAMES:
                continue

            raw_msg = ag["lastAssistantMessage"]
            voice_summary = extract_voice_summary(raw_msg)
            preview = voice_summary or clean_markdown_preview(raw_msg, 190)
            if not preview and ag["state"] == "working":
                preview = f"처리 중: {prompt}" if prompt else "작업 진행 중…"

            if is_bot:
                display_source = workspace or ag["title"] or "Bot"
                headline = prompt or (ag["title"] if ag["title"] != display_source else "최근 대화")
            else:
                display_source = repo or workspace or "Workspace"
                headline = clean_prompt_text(ag["title"] or prompt or display_source, 90)

            item = {
                "id": sid,
                "category": "bot" if is_bot else "session",
                "kind": ag["kind"],
                "agent": ag["agent"],
                "state": ag["state"],
                "unread": unread,
                "source": display_source,
                "branch": branch if (not is_bot and branch and branch != display_source) else "",
                "title": headline,
                "prompt": prompt,
                "preview": preview,
                "voiceSummary": voice_summary,
                "worktreeId": ag["worktreeId"] or ps_info.get("worktreeId") or "",
                "path": wt_path,
                "updatedAt": ag["updatedAt"] or wt_info.get("lastActivityAt") or 0.0,
            }
            if is_bot:
                seen_bot_ids.add(sid)
                bots.append(item)
            else:
                sessions.append(item)

        for cached_chat in self._bot_chats_cache:
            if cached_chat["id"] not in seen_bot_ids:
                seen_bot_ids.add(cached_chat["id"])
                bots.append(dict(cached_chat))

        def session_sort_key(it):
            st = it["state"]
            if st == "needs_input":
                rank = 0
            elif st == "error":
                rank = 1
            elif st == "working":
                rank = 2
            elif st == "done" and it["unread"]:
                rank = 3
            else:
                rank = 4
            return (rank, -it["updatedAt"])

        def bot_sort_key(it):
            st = it["state"]
            if st == "needs_input":
                rank = 0
            elif st == "working":
                rank = 1
            elif it["unread"]:
                rank = 2
            else:
                rank = 3
            return (rank, -it["updatedAt"])

        sessions.sort(key=session_sort_key)
        bots.sort(key=bot_sort_key)
        sessions = sessions[:15]
        bots = bots[:15]

        hardware, top_priority_id = self._compute_hardware_state(sessions, bots)

        errors = []
        for key in ("orca", "agents", "ps"):
            err_msg = results[key].get("error")
            if err_msg:
                errors.append(f"{key}: {err_msg}")

        return {
            "timestamp": time.time(),
            "partial": len(errors) > 0,
            "errors": errors,
            "orca": results["orca"],
            "counts": {
                "sessionsNeedsInput": sum(1 for s in sessions if s["state"] == "needs_input"),
                "sessionsWorking": sum(1 for s in sessions if s["state"] == "working"),
                "sessionsUnread": sum(1 for s in sessions if s["state"] == "done" and s["unread"]),
                "botsAttention": sum(1 for b in bots if b["state"] == "needs_input" or b["unread"]),
            },
            "sessions": sessions,
            "bots": bots,
            "topPriorityId": top_priority_id,
            "hardware": hardware,
        }

    def _compute_hardware_state(self, sessions, bots):
        now = time.time()
        with self._lock:
            prev_states = dict(self._prev_session_states)
            for s in sessions:
                sid = s["id"]
                if prev_states.get(sid) == "working" and s["state"] == "done":
                    self._recent_done_at[sid] = now
                self._prev_session_states[sid] = s["state"]
            # Expire recent done notices after 10 minutes
            self._recent_done_at = {
                sid: ts for sid, ts in self._recent_done_at.items() if (now - ts) < 600.0
            }
            recent_done_ids = set(self._recent_done_at.keys())
            ack_ts = self._ack_until_ts

        needs_input = [s for s in sessions if s["state"] == "needs_input"] + [
            b for b in bots if b["state"] == "needs_input"
        ]
        working = [s for s in sessions if s["state"] == "working"]
        all_unread_done = [
            s for s in sessions if s["state"] == "done" and (s["id"] in recent_done_ids or s["unread"])
        ]
        fresh_done = [s for s in all_unread_done if s["updatedAt"] > ack_ts]
        has_any_signal = bool(needs_input or working or all_unread_done)

        def _text_sig(title_val, sub_val):
            return hashlib.sha256(f"{title_val}|{sub_val}".encode("utf-8", errors="ignore")).hexdigest()[:8]

        working_sig = ",".join(sorted(s["id"] for s in working))
        with self._lock:
            self._last_working_sig = working_sig
            ack_working_sig = self._ack_working_sig
            if working_sig != ack_working_sig:
                self._ack_working_sig = ""
                ack_working_sig = ""

        top_priority_id = ""
        if needs_input:
            unacked_needs = [x for x in needs_input if x["updatedAt"] > ack_ts or ack_ts == 0.0]
            top_priority_id = (unacked_needs[0] if unacked_needs else needs_input[0])["id"]
            if unacked_needs:
                top = unacked_needs[0]
                title_val = top["source"]
                sub_val = top["preview"] or top["title"]
                return (
                    {
                        "state": "blocked",
                        "ledMode": "all",
                        "ledCount": 9,
                        "color": "#F59E0B",
                        "title": title_val,
                        "subtitle": sub_val,
                        "targetWorktreeId": top["worktreeId"],
                        "suppressed": False,
                        "syncKey": f"blocked:{top['id']}:{int(top['updatedAt'])}:{_text_sig(title_val, sub_val)}",
                    },
                    top_priority_id,
                )

        if working:
            top = working[0]
            top_priority_id = top_priority_id or top["id"]
            if working_sig != ack_working_sig:
                count = min(9, len(working))
                title_val = top["source"] if count == 1 else f"{count}개 세션 진행 중"
                sub_val = top["preview"] or top["title"]
                return (
                    {
                        "state": "working",
                        "ledMode": "count",
                        "ledCount": count,
                        "color": "#2563EB",
                        "title": title_val,
                        "subtitle": sub_val,
                        "targetWorktreeId": top["worktreeId"],
                        "suppressed": False,
                        "syncKey": f"working:{count}:{top['id']}:{_text_sig(title_val, sub_val)}",
                    },
                    top_priority_id,
                )

        if fresh_done:
            top = fresh_done[0]
            top_priority_id = top_priority_id or top["id"]
            just_finished = top["id"] in recent_done_ids
            title_val = top["source"]
            sub_val = top["preview"] or top["title"]
            return (
                {
                    "state": "done" if just_finished else "unread_done",
                    "ledMode": "flash_then_dot" if just_finished else "dot",
                    "ledCount": 1,
                    "color": "#10B981",
                    "title": title_val,
                    "subtitle": sub_val,
                    "targetWorktreeId": top["worktreeId"],
                    "suppressed": False,
                    "syncKey": f"done:{top['id']}:{int(top['updatedAt'])}:{'f' if just_finished else 'd'}:{_text_sig(title_val, sub_val)}",
                },
                top_priority_id,
            )

        # Fallback red-button target: most recent unread bot or most recent session
        unread_bots = [b for b in bots if b["unread"]]
        if unread_bots:
            top_priority_id = unread_bots[0]["id"]
        elif sessions:
            top_priority_id = sessions[0]["id"]
        elif bots:
            top_priority_id = bots[0]["id"]

        return (
            {
                "state": "idle",
                "ledMode": "off",
                "ledCount": 0,
                "color": "#000000",
                "title": "",
                "subtitle": "",
                "targetWorktreeId": "",
                "suppressed": bool(has_any_signal and (ack_ts > 0.0 or ack_working_sig != "")),
                "syncKey": "idle",
            },
            top_priority_id,
        )


class ActionExecutor:
    """Executes v2 actions: direct session/bot reply, open worktree, focus Orca, ack LED."""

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
        self._dedup_lock = threading.Lock()
        self._recent_requests = {}  # clientRequestId -> (ts, status_code, response_dict)

    def send_reply(self, session_id, text, kind="chat", client_request_id=""):
        sid = str(session_id or "").strip()
        body = str(text or "").strip()
        req_id = str(client_request_id or "").strip()

        if not sid or not SESSION_ID_RE.match(sid):
            return 400, {"ok": False, "error": "invalid sessionId"}
        if not body:
            return 400, {"ok": False, "error": "empty reply text"}
        body = body[:2000]

        if req_id:
            now = time.monotonic()
            with self._dedup_lock:
                self._recent_requests = {
                    k: v for k, v in self._recent_requests.items() if (now - v[0]) < 60.0
                }
                if req_id in self._recent_requests:
                    _, prev_code, prev_res = self._recent_requests[req_id]
                    return prev_code, dict(prev_res, deduplicated=True)

        session_ref = sid if sid.startswith("orca_session_id:") else f"orca_session_id:{sid}"
        if kind == "terminal":
            status_code, result = self._send_terminal_reply(session_ref, body)
        else:
            status_code, result = self._send_chat_reply(session_ref, body)

        if req_id:
            with self._dedup_lock:
                self._recent_requests[req_id] = (time.monotonic(), status_code, result)
        return status_code, result

    def _send_chat_reply(self, session_ref, text):
        rc, out, err, run_err = self.cmd_runner(
            [self.orca_bin, "agent", "send", session_ref, text, "--json"],
            10.0,
        )
        payload = _parse_json_lenient(out)
        if run_err or rc != 0 or (isinstance(payload, dict) and payload.get("ok") is False):
            err_msg = run_err or _extract_error_message(payload, "") or err.strip()[:200] or f"exit {rc}"
            return 502, {"ok": False, "error": err_msg}
        return 200, {"ok": True, "sessionId": session_ref, "delivered": True}

    def _send_terminal_reply(self, session_ref, text):
        rc, out, err, run_err = self.cmd_runner(
            [self.orca_bin, "agent", "show", session_ref, "--json"],
            5.0,
        )
        payload = _parse_json_lenient(out)
        handle = ""
        if rc == 0 and not run_err and isinstance(payload, dict):
            res = payload.get("result", payload)
            if isinstance(res, dict):
                handle = str(res.get("terminalHandle") or res.get("handle") or "")
                if not handle and isinstance(res.get("panes"), list):
                    for pane in res["panes"]:
                        if isinstance(pane, dict) and pane.get("terminalHandle"):
                            handle = str(pane["terminalHandle"])
                            break
        if not handle:
            return 502, {"ok": False, "error": "terminal handle unavailable for this session"}

        rc2, out2, err2, run_err2 = self.cmd_runner(
            [
                self.orca_bin,
                "orchestration",
                "send",
                "--environment",
                "local",
                "--from",
                "dgen1-companion",
                "--to",
                handle,
                "--subject",
                "dGEN1 응답",
                "--body",
                text,
                "--json",
            ],
            10.0,
        )
        payload2 = _parse_json_lenient(out2)
        if run_err2 or rc2 != 0 or (isinstance(payload2, dict) and payload2.get("ok") is False):
            err_msg = run_err2 or _extract_error_message(payload2, "") or err2.strip()[:200] or f"exit {rc2}"
            return 502, {"ok": False, "error": err_msg}
        return 200, {"ok": True, "sessionId": session_ref, "terminalHandle": handle, "delivered": True}

    def execute(self, action, payload=None):
        payload = payload if isinstance(payload, dict) else {}
        if action in ("ack_led", "clear"):
            dgen1_status.write_last_status("clear", "", "", path=self.last_status_path)
            rc, _out, err, run_err = self.cmd_runner(
                [sys.executable, str(self.status_script_path), "clear"],
                3.0,
            )
            return 200, {
                "ok": True,
                "action": action,
                "adbSent": rc == 0 and run_err is None,
                "warning": run_err or (err.strip() if rc != 0 and err.strip() else None),
            }

        if action == "resume_led":
            return 200, {"ok": True, "action": "resume_led"}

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
            if wt_id.startswith("folder:"):
                selector = wt_id
            elif wt_id:
                selector = f"id:{wt_id}"
            elif wt_path:
                selector = f"path:{wt_path}"
            else:
                selector = ""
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

        return 400, {"ok": False, "error": f"unknown action: {action}"}


HUD_HTML_PATH = BASE_DIR / "hud.html"


def load_hud_html():
    return HUD_HTML_PATH.read_text(encoding="utf-8")


def _check_auth(handler, parsed):
    client_ip = handler.client_address[0] if handler.client_address else ""
    if not is_allowed_client_ip(client_ip):
        return 403, {"ok": False, "error": "forbidden client ip"}
    required_token = os.environ.get("DGEN1_HUD_TOKEN", "").strip()
    if required_token:
        qs = parse_qs(parsed.query)
        provided = (handler.headers.get("X-HUD-Token") or qs.get("token", [""])[0]).strip()
        if provided != required_token:
            return 401, {"ok": False, "error": "invalid token"}
    return 200, None


def make_handler(collector, action_executor, suggestion_engine=None):
    suggester = suggestion_engine or SuggestionEngine()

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

        def _find_overview_item(self, session_id):
            overview = collector.get_overview(force=False)
            for item in overview.get("sessions", []) + overview.get("bots", []):
                if item.get("id") == session_id:
                    return item
            return None

        def do_HEAD(self):
            parsed = urlparse(self.path)
            if parsed.path in ("/", "/index.html", "/health", "/api/overview"):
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
                self._send_json(200, {"ok": True, "version": "2.0"})
                return
            if parsed.path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
                return

            if parsed.path.startswith("/api/"):
                auth_code, auth_err = _check_auth(self, parsed)
                if auth_err is not None:
                    self._send_json(auth_code, auth_err)
                    return

            if parsed.path in ("/api/overview", "/api/state"):
                qs = parse_qs(parsed.query)
                force = qs.get("refresh", ["0"])[0] in ("1", "true", "yes")
                state = collector.get_overview(force=force)
                self._send_json(200, state)
                return

            if parsed.path.startswith("/api/item/"):
                rest = parsed.path[len("/api/item/") :]
                if rest.endswith("/suggestions"):
                    session_id = unquote(rest[: -len("/suggestions")].strip("/"))
                    if not SESSION_ID_RE.match(session_id):
                        self._send_json(400, {"ok": False, "error": "invalid session id"})
                        return
                    qs = parse_qs(parsed.query)
                    msg_hash = qs.get("hash", [""])[0].strip()
                    if not msg_hash:
                        self._send_json(400, {"ok": False, "error": "missing hash"})
                        return
                    status, llm_suggestions = suggester.get_cached(msg_hash)
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "hash": msg_hash,
                            "status": status,
                            "suggestions": llm_suggestions,
                        },
                    )
                    return

                session_id = unquote(rest.strip("/"))
                if not SESSION_ID_RE.match(session_id):
                    self._send_json(400, {"ok": False, "error": "invalid session id"})
                    return

                item_meta = self._find_overview_item(session_id) or {}
                session_ref = (
                    session_id if session_id.startswith("orca_session_id:") else f"orca_session_id:{session_id}"
                )
                rc, out, err, run_err = collector._run_orca(
                    ["agent", "read", session_ref, "--limit", "12", "--json"]
                )
                detail = parse_agent_read(rc, out, err, run_err)
                if not detail["ok"]:
                    self._send_json(502, {"ok": False, "error": detail["error"] or "failed to read session"})
                    return

                effective_state = item_meta.get("state") or detail["state"] or "done"
                category = item_meta.get("category") or "session"
                rule_suggestions, needs_llm = extract_rule_suggestions(
                    detail["lastAssistantRaw"],
                    state=effective_state,
                    category=category,
                )
                msg_hash = ""
                llm_status = "skipped"
                final_suggestions = rule_suggestions
                if needs_llm and detail["lastAssistantRaw"]:
                    msg_hash, llm_status, cached_llm = suggester.request_async(
                        session_id,
                        detail["lastAssistantRaw"],
                        category=category,
                        last_prompt=detail["lastPrompt"],
                    )
                    if llm_status == "ready" and cached_llm:
                        final_suggestions = cached_llm

                self._send_json(
                    200,
                    {
                        "ok": True,
                        "id": session_id,
                        "category": category,
                        "kind": item_meta.get("kind") or detail["kind"] or "chat",
                        "source": item_meta.get("source") or "",
                        "branch": item_meta.get("branch") or "",
                        "title": item_meta.get("title") or detail["lastPrompt"] or "",
                        "state": effective_state,
                        "worktreeId": item_meta.get("worktreeId") or "",
                        "path": item_meta.get("path") or "",
                        "lastPrompt": detail["lastPrompt"],
                        "lastAssistantBody": detail["lastAssistantBody"],
                        "voiceSummary": detail["voiceSummary"],
                        "recentTools": detail["recentTools"],
                        "recentTurns": detail["recentTurns"],
                        "suggestions": final_suggestions,
                        "suggestionHash": msg_hash,
                        "suggestionStatus": llm_status,
                    },
                )
                return

            self._send_json(404, {"ok": False, "error": "not found"})

        def do_POST(self):
            parsed = urlparse(self.path)
            if parsed.path not in ("/api/action", "/api/reply"):
                self._send_json(404, {"ok": False, "error": "not found"})
                return

            auth_code, auth_err = _check_auth(self, parsed)
            if auth_err is not None:
                self._send_json(auth_code, auth_err)
                return

            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send_json(400, {"ok": False, "error": "invalid content-length"})
                return

            raw = self.rfile.read(min(max(length, 0), 65536))
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"ok": False, "error": "invalid json"})
                return

            if not isinstance(payload, dict):
                self._send_json(400, {"ok": False, "error": "invalid payload"})
                return

            if parsed.path == "/api/reply":
                status_code, result = action_executor.send_reply(
                    session_id=payload.get("sessionId"),
                    text=payload.get("text"),
                    kind=str(payload.get("kind") or "chat"),
                    client_request_id=payload.get("clientRequestId") or "",
                )
                if result.get("ok"):
                    collector.invalidate()
                self._send_json(status_code, result)
                return

            if not isinstance(payload.get("action"), str):
                self._send_json(400, {"ok": False, "error": "missing action"})
                return

            action = payload["action"]
            if action in ("ack_led", "clear"):
                collector.acknowledge_led()
            elif action == "resume_led":
                collector.resume_led()
            status_code, result = action_executor.execute(action, payload)
            if action in ("ack_led", "clear", "resume_led"):
                collector.invalidate()
            self._send_json(status_code, result)

    return DashboardHandler


def create_server(
    host=DEFAULT_HOST,
    port=DEFAULT_PORT,
    collector=None,
    action_executor=None,
    suggestion_engine=None,
):
    coll = collector or StateCollector()
    exec_ = action_executor or ActionExecutor()
    sugg = suggestion_engine or SuggestionEngine()
    handler_cls = make_handler(coll, exec_, sugg)
    server = ThreadingHTTPServer((host, port), handler_cls)
    server.suggestion_engine = sugg
    return server


def main():
    parser = argparse.ArgumentParser(description="dGEN1 Orca Companion v2 server.")
    parser.add_argument("--host", default=DEFAULT_HOST, help="Bind host (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Bind port (default: 8765)")
    args = parser.parse_args()

    server = create_server(host=args.host, port=args.port)
    sys.stderr.write(f"dGEN1 Orca Companion v2 listening on http://{args.host}:{args.port}\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.suggestion_engine.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
