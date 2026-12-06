#!/usr/bin/env python3
"""PostToolUseFailure hook (Bash): when a command fails with an error you hit before in this repository, gives
Claude the past fix Parkho found in your runs (lib/lessons.py), once per session per lesson.

It reads the store only and records the delivery as a pending line (lib/hook_io.py) that the next digest imports
into help_delivery. With the proactive_help setting off, or on any error, it prints nothing and exits 0.
"""
from __future__ import annotations

import hashlib
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

import hook_io  # noqa: E402
import lessons  # noqa: E402

KIND = "fix_memory"
NOTICE = "Parkho gave Claude a past fix for this error, from your earlier runs."


def main(p: dict) -> dict | None:
    if p.get("tool_name") != "Bash" or p.get("is_interrupt"):
        return None
    command, error, session = (p.get("tool_input") or {}).get("command"), p.get("error"), p.get("session_id")
    if not (isinstance(command, str) and isinstance(error, str) and isinstance(session, str) and session):
        return None
    data = hook_io.default_data_dir()
    conn = hook_io.open_store(data)
    if conn is None:
        return None
    try:
        if hook_io.setting(conn, "proactive_help", "on") != "on":
            return None
        key = lessons.failure_key(p.get("cwd"), command, error)
        row = lessons.lookup(conn, key) if key else None
        if not row or hook_io.seen(conn, data, "help_delivery", session_id=session, kind=KIND, key=key):
            return None
        text = lessons.note(row)
    finally:
        conn.close()
    record = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "session_id": session, "kind": KIND,
              "key": key, "held_back": 0, "text_hash": hashlib.sha1(text.encode()).hexdigest()[:16]}
    if not hook_io.append_pending(data, "help_delivery", record):
        return None  # not recorded: say nothing rather than help that is never counted
    return {"systemMessage": NOTICE,
            "hookSpecificOutput": {"hookEventName": "PostToolUseFailure", "additionalContext": text}}


if __name__ == "__main__":
    hook_io.answer(main)
