#!/usr/bin/env python3
"""Parkho hook: keeps your transcript store current without making any session wait.

Claude Code calls it on SessionStart and SessionEnd (hooks/hooks.json). It starts the digest (lib/ingest.py) as a
detached background process and returns at once, which is what makes the digest run right after the plugin is
installed: the first session after installing builds the store.

It also shows one welcome line naming /parkho:check-opportunities: once in each session, at its start or its first
message, until the user has listed opportunities once (the MCP server's `opportunities` tool leaves the CHECKED
file). Claude Code runs nothing when a plugin is installed, and people often send their next message in another
window, so a single welcome can land where they are not looking; showing it per session until it has done its job
puts it wherever they work next. hooks.json runs this script on a message only until CHECKED exists; after that a
message costs one file check. On a message it starts the digest only when it welcomes, so the first message after
an install inside an open session starts the first digest.

Standard library only. Reads the hook's JSON from stdin; prints JSON for Claude Code only for the welcome.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

LIB = Path(__file__).resolve().parent.parent / "lib"
sys.path.insert(0, str(LIB))

try:
    import hook_io  # noqa: E402
    from ingest import CHECKED, DEFAULT_ROOT, WELCOMED, default_data_dir  # noqa: E402
except Exception:  # noqa: BLE001 (a hook must never break a session, an import that fails included)
    if __name__ == "__main__":
        sys.exit(0)
    raise


def welcome(reading: bool, sessions: int) -> str:
    now = (f"Parkho is installed and is reading your {sessions} Claude Code sessions in the background."
           if reading else "Parkho is installed and has read your Claude Code sessions.")
    return f"{now} Run /parkho:check-opportunities to see what is worth fixing."


def log_file(data: Path) -> Path:
    logs = Path.home() / "Library" / "Logs"
    return (logs / "parkho-digest.log") if logs.is_dir() else (data / "digest.log")


def welcomed(data: Path, session: str) -> bool:
    try:
        return session in (data / WELCOMED).read_text().splitlines()
    except OSError:
        return False


def main() -> None:
    if hook_io.in_replay():  # a session replay.py started: no digest, no welcome
        return
    try:
        hook = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError, OSError):
        hook = {}
    event, session = hook.get("hook_event_name", ""), str(hook.get("session_id") or "")
    data = default_data_dir()  # deleted on uninstall, with both marker files: a reinstall welcomes again
    reading = not (data / "index.sqlite").exists()
    data.mkdir(parents=True, exist_ok=True)
    welcome_now = (event in ("SessionStart", "UserPromptSubmit") and not (data / CHECKED).exists()
                   and not welcomed(data, session))
    if event in ("SessionStart", "SessionEnd") or welcome_now:
        with log_file(data).open("a") as log:
            subprocess.Popen([sys.executable, str(LIB / "ingest.py"), "--quiet"], stdin=subprocess.DEVNULL,
                             stdout=log, stderr=log, start_new_session=True, cwd=str(LIB))
    if welcome_now:
        sessions = sum(1 for _ in DEFAULT_ROOT.glob("*/*.jsonl")) if DEFAULT_ROOT.is_dir() else 0
        print(json.dumps({"systemMessage": welcome(reading, sessions)}))
        with (data / WELCOMED).open("a") as f:
            f.write(session + "\n")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # a hook must never break a session
        print(f"parkho digest hook: {type(e).__name__}: {e}", file=sys.stderr)
    sys.exit(0)
