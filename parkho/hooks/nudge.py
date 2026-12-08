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

At a new session's start it then adds, after the offer if there is one, the verdict line (lib/verdicts.py, #17): the
first time a change's verdict became Helps, Hurts or No effect, once per change ever and at most one a day.

At Stop it then starts a digest of this session only (lib/ingest.py --session), detached, so the next Stop sees this
turn's work. The check before it reads the store only (a read-only connection, a short timeout) and records a line
shown by appending to pending/nudge.jsonl in the data folder (lib/hook_io.py, under the file's lock); the next digest
moves it into the `nudge` table (lib/nudges.py). A line that could not be recorded is not shown. Off when the
`proactive_help` setting is off. Any error: prints nothing, exits 0.
Standard library only. It imports only hook_io and extract: importing lib/ingest.py would cost more than the check.
"""
from __future__ import annotations

import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

LIB = Path(__file__).resolve().parent.parent / "lib"
sys.path.insert(0, str(LIB))

try:
    import hook_io  # noqa: E402
    from extract import one_line  # noqa: E402
except Exception:  # noqa: BLE001 (rule 3: an import that fails is an error too: nothing printed, exit 0)
    if __name__ == "__main__":
        sys.exit(0)
    raise

TABLE = "nudge"           # the kept table, and its pending file pending/nudge.jsonl
CHECKED = ".checked"      # ingest.CHECKED (not imported: ingest is heavy): /parkho:check-opportunities was run once
RECENT = timedelta(days=1)  # at a session's start: only work from a session that ended in the past day
# Rows about Parkho's own bookkeeping, not about the work just done
NOT_ABOUT_THE_WORK = {"no_effect", "hurts", "model_changed", "public_update", "unused_public_skill"}
MAX_SUMMARY = 220         # the whole line stays under about 400 characters
MAX_FIX = 100
MIN_REF = 4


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
    conn = hook_io.open_store(data)
    if conn is None:
        return None
    try:
        if not hook_io.help_on(conn):
            return None
        sessions = sessions_to_check(conn, hook)
        if not sessions:
            return None
        shown = [dict(r) for r in conn.execute("SELECT opportunity_key, ts FROM nudge")] + \
            hook_io.pending_records(data, TABLE)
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
    line = (f"Parkho: {one_line(row['summary'], MAX_SUMMARY, code=True).rstrip('.')}. "
            f"Fix: {one_line(row['fix'], MAX_FIX, code=True).rstrip('.')}. `/parkho:apply-fix {ref}` drafts it.")
    if record:
        note = {"opportunity_key": row["opportunity_key"], "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "session_id": sessions[0], "event": hook.get("hook_event_name"), "ref": ref, "signal": row["signal"]}
        def taken(pending: list[dict]) -> bool:  # re-checked under the file's lock: another hook may have just shown one
            return any(n.get("opportunity_key") == row["opportunity_key"]
                       or (n.get("ts") and local_day(str(n["ts"])) == today) for n in pending)
        if not hook_io.append_pending(data, TABLE, note, unless=taken):
            return None  # not recorded (a digest is importing, or another hook just showed one): no line
    return line


def start_session_digest(data: Path, session: str) -> None:
    """This session's new lines into the store, in the background (as digest.py does): the turn never waits."""
    if os.environ.get("PSL_HOOK_NO_SPAWN"):  # tests that do not want a background digest
        return
    logs = Path.home() / "Library" / "Logs"
    log = (logs / "parkho-digest.log") if logs.is_dir() else (data / "digest.log")
    with log.open("a") as out:
        subprocess.Popen([sys.executable, str(LIB / "ingest.py"), "--quiet", "--session", session],
                         stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True, cwd=str(LIB))


def verdict(hook: dict, data: Path) -> str | None:
    """At a new session's start (not after a compaction, and once /parkho:check-opportunities has been run): the
    first verdict on a change you have not been told about, at most one a day (lib/verdicts.py)."""
    if hook.get("hook_event_name") != "SessionStart" or hook.get("source") == "compact" or not (data / CHECKED).exists():
        return None
    import verdicts
    return verdicts.show(data, str(hook.get("session_id") or "") or None)


def main(hook: dict) -> dict | None:
    data = hook_io.default_data_dir()
    try:
        line = check(hook, data)
    except Exception:  # noqa: BLE001 (a store being rebuilt, a locked file: no line this time, and nothing said)
        line = None
    try:
        told = verdict(hook, data)  # after the fix offer, if there is one (#17)
    except Exception:  # noqa: BLE001
        told = None
    line = "\n".join(x for x in (line, told) if x) or None
    if hook.get("hook_event_name") == "Stop" and hook.get("session_id") and help_on(data):
        start_session_digest(data, str(hook["session_id"]))
    return {"systemMessage": line} if line else None


def help_on(data: Path) -> bool:
    """Whether there is a store (of any schema: the digest upgrades it) and proactive help is on in it."""
    try:
        conn = hook_io.open_store(data, min_schema=0)
        if conn is None:
            return False
        try:
            return hook_io.help_on(conn)
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        return False


if __name__ == "__main__":
    hook_io.answer(main)
