#!/usr/bin/env python3
"""Parkho hook: offers a fix at the end of a task, when the work just done is an opportunity that qualifies.

Claude Code calls it on Stop (Claude finished a turn) and on SessionStart (hooks/hooks.json). It prints at most one
line for you, as `{"systemMessage": ...}`:

    Parkho: The same 3 commands, values aside, in 4 runs: npm run build → npm publish. Fix: a script or Makefile
    target that runs these commands. `/parkho:apply-fix 3f2a` drafts it.

when a qualifying opportunity has a run from this session (at Stop) or from the last session that ended in the past
day (at a new session's start, once /parkho:check-opportunities has been run, so the welcome line has the first
start to itself), you have made no decision on it, it was never offered before, and no line was shown today.
It never uses Stop's `decision: "block"` or `additionalContext`: both make Claude carry on working.

At Stop it then starts a digest of this session only (lib/ingest.py --session), detached, so the next Stop sees this
turn's work. The check before it reads the store only (a read-only connection, a short timeout) and records a line
shown by appending to pending/nudge.jsonl in the data folder; the next digest moves it into the `nudge` table
(lib/nudges.py). Off when the `proactive_help` setting is off. Any error: prints nothing, exits 0.
Standard library only. Self-contained on purpose: importing lib/ingest.py would cost more than the check.
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

LIB = Path(__file__).resolve().parent.parent / "lib"
MIN_SCHEMA = 13           # the store version that has the nudge table
PENDING = Path("pending") / "nudge.jsonl"
CHECKED = ".checked"      # ingest.CHECKED: the user has run /parkho:check-opportunities once
RECENT = timedelta(days=1)  # at a session's start: only work from a session that ended in the past day
# Rows about Parkho's own bookkeeping, not about the work just done
NOT_ABOUT_THE_WORK = {"no_effect", "hurts", "model_changed", "public_update", "unused_public_skill"}
MAX_SUMMARY = 220         # the whole line stays under about 400 characters
MAX_FIX = 100
MIN_REF = 4


def data_dir() -> Path:
    """ingest.default_data_dir(), copied so the hook does not import the digest's modules."""
    if os.environ.get("PSL_DATA"):
        return Path(os.environ["PSL_DATA"]).expanduser()
    if os.environ.get("CLAUDE_PLUGIN_DATA"):
        return Path(os.environ["CLAUDE_PLUGIN_DATA"]).expanduser() / "store"
    if sys.platform == "darwin":
        return Path("~/Library/Application Support/parkho-self-lr").expanduser()
    return Path(os.environ.get("XDG_DATA_HOME", "~/.local/share")).expanduser() / "parkho-self-lr"


def open_store(data: Path) -> sqlite3.Connection | None:
    db = data / "index.sqlite"
    if not db.exists():
        return None
    conn = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=0.1)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    if not row or not str(row[0]).isdigit() or int(row[0]) < MIN_SCHEMA:
        conn.close()
        return None
    return conn


def pending_lines(data: Path) -> list[dict]:
    """Lines shown but not yet moved into the store (including a file a digest is importing right now)."""
    out = []
    for path in (data / PENDING, (data / PENDING).with_name(PENDING.name + ".importing")):
        try:
            text = path.read_text(errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            try:
                n = json.loads(line)
            except ValueError:
                continue
            if isinstance(n, dict):
                out.append(n)
    return out


def local_day(ts: str):
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().date()


def reference(key: str, keys: list[str]) -> str:
    """The shortest start of the key's hash (4 characters or more) that is in no other current key, which
    /parkho:apply-fix resolves to this row. Never digits only (apply-fix reads a number as a list position)."""
    digest = key.rsplit(":", 1)[-1]
    for n in range(MIN_REF, len(digest) + 1):
        ref = digest[:n]
        if not ref.isdigit() and sum(ref in k for k in keys) == 1:
            return ref
    return key


def sessions_to_check(conn, hook: dict) -> list[str]:
    event, session = hook.get("hook_event_name"), str(hook.get("session_id") or "")
    if event == "Stop":
        if hook.get("stop_hook_active") or hook.get("background_tasks"):
            return []  # Claude is carrying on, or work is still running: not the end of a task
        return [session] if session else []
    if event == "SessionStart" and hook.get("source") != "compact":
        row = conn.execute("SELECT session_id, end_ts FROM session WHERE session_id != ? AND end_ts IS NOT NULL "
                           "ORDER BY end_ts DESC LIMIT 1", (session,)).fetchone()
        if row and datetime.now(timezone.utc) - datetime.fromisoformat(row["end_ts"].replace("Z", "+00:00")) <= RECENT:
            return [row["session_id"]]
    return []


def check(hook: dict, data: Path, record: bool = True) -> str | None:
    """The line to show for this hook call, or None. With record, notes the line in pending/nudge.jsonl."""
    if hook.get("hook_event_name") == "SessionStart" and not (data / CHECKED).exists():
        return None
    conn = open_store(data)
    if conn is None:
        return None
    try:
        off = conn.execute("SELECT value FROM setting WHERE key = 'proactive_help'").fetchone()
        if off and str(off[0]).lower() == "off":
            return None
        sessions = sessions_to_check(conn, hook)
        if not sessions:
            return None
        shown = [dict(r) for r in conn.execute("SELECT opportunity_key, ts FROM nudge")] + pending_lines(data)
        today = datetime.now().astimezone().date()
        if any(n.get("ts") and local_day(str(n["ts"])) == today for n in shown):
            return None  # one a day
        offered = {n.get("opportunity_key") for n in shown}
        like = " OR ".join("o.run_keys LIKE ?" for _ in sessions)
        rows = conn.execute(
            f"SELECT o.opportunity_key, o.signal, o.summary, o.fix FROM opportunity o "
            f"LEFT JOIN decision d ON d.opportunity_key = o.opportunity_key "
            f"WHERE o.qualifies = 1 AND d.opportunity_key IS NULL AND ({like}) "
            f"ORDER BY o.runs DESC, o.occurrences DESC, o.opportunity_key",
            [f'%"{s}@%' for s in sessions]).fetchall()
        row = next((r for r in rows if r["signal"] not in NOT_ABOUT_THE_WORK and r["opportunity_key"] not in offered),
                   None)
        if row is None:
            return None
        keys = [r[0] for r in conn.execute("SELECT opportunity_key FROM opportunity")]
    finally:
        conn.close()
    ref = reference(row["opportunity_key"], keys)
    line = (f"Parkho: {words(row['summary'], MAX_SUMMARY).rstrip('.')}. Fix: {words(row['fix'], MAX_FIX).rstrip('.')}. "
            f"`/parkho:apply-fix {ref}` drafts it.")
    if record:
        note = {"opportunity_key": row["opportunity_key"], "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "session_id": sessions[0], "event": hook.get("hook_event_name"), "ref": ref, "signal": row["signal"]}
        (data / PENDING).parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(data / PENDING, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, (json.dumps(note) + "\n").encode())
        finally:
            os.close(fd)
    return line


def words(text: str, cap: int) -> str:
    """Code-written text, on one line, secrets removed, cut at `cap` characters."""
    sys.path.insert(0, str(LIB))
    from extract import redact
    text = " ".join(str(redact(text or "")).split())
    return text if len(text) <= cap else text[:cap - 1].rstrip() + "…"


def start_session_digest(data: Path, session: str) -> None:
    """This session's new lines into the store, in the background (as digest.py does): the turn never waits."""
    if os.environ.get("PSL_HOOK_NO_SPAWN"):  # tests that do not want a background digest
        return
    logs = Path.home() / "Library" / "Logs"
    log = (logs / "parkho-digest.log") if logs.is_dir() else (data / "digest.log")
    with log.open("a") as out:
        subprocess.Popen([sys.executable, str(LIB / "ingest.py"), "--quiet", "--session", session],
                         stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True, cwd=str(LIB))


def main() -> None:
    try:
        hook = json.load(sys.stdin)
    except (ValueError, OSError):
        return
    if not isinstance(hook, dict):
        return
    data = data_dir()
    try:
        line = check(hook, data)
    except Exception as e:  # a store being rebuilt, a locked file: no line this time
        print(f"parkho nudge hook: {type(e).__name__}: {e}", file=sys.stderr)
        line = None
    if line:
        print(json.dumps({"systemMessage": line}))
    if hook.get("hook_event_name") == "Stop" and hook.get("session_id") and data.is_dir() \
            and (data / "index.sqlite").exists() and not off(data):
        start_session_digest(data, str(hook["session_id"]))


def off(data: Path) -> bool:
    try:
        conn = sqlite3.connect((data / "index.sqlite").as_uri() + "?mode=ro", uri=True, timeout=0.1)
        try:
            row = conn.execute("SELECT value FROM setting WHERE key = 'proactive_help'").fetchone()
        finally:
            conn.close()
        return bool(row) and str(row[0]).lower() == "off"
    except sqlite3.Error:
        return True


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # a hook must never break a session
        print(f"parkho nudge hook: {type(e).__name__}: {e}", file=sys.stderr)
    sys.exit(0)
