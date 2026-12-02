#!/usr/bin/env python3
"""Parkho hook: keeps your transcript store current without making any session wait.

Claude Code calls it on SessionStart and SessionEnd (hooks/hooks.json). It starts the digest (lib/ingest.py) as a
detached background process and returns at once, which is what makes the digest run right after the plugin is
installed: the first session after installing builds the store.

It also shows one welcome line naming /parkho:check-opportunities, once per install: at the first session start or
the first message after installing, whichever comes first. People usually install inside a session that has already
started, so the first message is often the first chance; and by their next session something (a session ending, or
the command itself) has often built the store already, so the welcome is tied to a marker file, not to the store.
hooks.json runs this script on a message only until that marker exists.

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

from ingest import DEFAULT_ROOT, default_data_dir  # noqa: E402


WELCOMED = ".welcomed"  # in the store folder, which uninstalling deletes: one welcome per install


def welcome(reading: bool, sessions: int) -> str:
    now = (f"Parkho is installed and is reading your {sessions} Claude Code sessions in the background."
           if reading else "Parkho is installed and has read your Claude Code sessions.")
    return f"{now} Run /parkho:check-opportunities to see what is worth fixing."


def log_file(data: Path) -> Path:
    logs = Path.home() / "Library" / "Logs"
    return (logs / "parkho-digest.log") if logs.is_dir() else (data / "digest.log")


def main() -> None:
    try:
        event = json.load(sys.stdin).get("hook_event_name", "")
    except (json.JSONDecodeError, ValueError, OSError):
        event = ""
    data = default_data_dir()
    reading = not (data / "index.sqlite").exists()
    data.mkdir(parents=True, exist_ok=True)
    with log_file(data).open("a") as log:
        subprocess.Popen([sys.executable, str(LIB / "ingest.py"), "--quiet"], stdin=subprocess.DEVNULL,
                         stdout=log, stderr=log, start_new_session=True, cwd=str(LIB))
    marker = data / WELCOMED
    if event in ("SessionStart", "UserPromptSubmit") and not marker.exists():
        sessions = sum(1 for _ in DEFAULT_ROOT.glob("*/*.jsonl")) if DEFAULT_ROOT.is_dir() else 0
        print(json.dumps({"systemMessage": welcome(reading, sessions)}))
        marker.touch()


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # a hook must never break a session
        print(f"parkho digest hook: {type(e).__name__}: {e}", file=sys.stderr)
    sys.exit(0)
