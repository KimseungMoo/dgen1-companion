#!/usr/bin/env python3
"""Send non-blocking agent status updates to dGEN1 Companion via ADB broadcast."""
import argparse
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time

ADB = os.environ.get("ADB_BIN", "/opt/homebrew/bin/adb")
USB_SERIAL = os.environ.get("DGEN1_SERIAL", "dG1408294YZL")
WIFI_ADDR = os.environ.get("DGEN1_WIFI", "192.168.0.228:5555")
COMPONENT = "dev.sunmoo.dgen1companion/.StatusReceiver"
ACTION = "dev.sunmoo.dgen1companion.ACTION_STATUS"
def default_last_status_path():
    override = os.environ.get("DGEN1_LAST_STATUS_PATH", "").strip()
    if override:
        return Path(override)
    return Path(__file__).resolve().parent / ".last_status.json"


LAST_STATUS_PATH = default_last_status_path()


def write_last_status(state, title="", subtitle="", path=None):
    target = Path(path) if path is not None else default_last_status_path()
    payload = {
        "state": state,
        "title": title,
        "subtitle": subtitle,
        "updated_at": time.time(),
    }
    tmp_path = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(target.parent),
            prefix=".last_status.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            json.dump(payload, tmp, ensure_ascii=False)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, str(target))
        tmp_path = None
    except OSError:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def pick_device():
    try:
        out = subprocess.check_output([ADB, "devices"], timeout=2, text=True, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    online = []
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            online.append(parts[0])
    if USB_SERIAL in online:
        return USB_SERIAL
    if WIFI_ADDR in online:
        return WIFI_ADDR
    return None


def send_status(state, title="", subtitle=""):
    write_last_status(state, title, subtitle)
    dev = pick_device()
    if not dev:
        return False
    remote_cmd = " ".join(
        shlex.quote(arg)
        for arg in [
            "am", "broadcast",
            "-n", COMPONENT,
            "-a", ACTION,
            "--es", "state", state,
            "--es", "title", title,
            "--es", "subtitle", subtitle,
        ]
    )
    cmd = [ADB, "-s", dev, "shell", remote_cmd]
    try:
        subprocess.run(cmd, timeout=3, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def main():
    p = argparse.ArgumentParser(description="Update dGEN1 LED and backscreen status.")
    p.add_argument("state", choices=["working", "blocked", "done", "error", "clear", "idle"])
    p.add_argument("--title", default="")
    p.add_argument("--subtitle", default="")
    args = p.parse_args()
    ok = send_status(args.state, args.title, args.subtitle)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
