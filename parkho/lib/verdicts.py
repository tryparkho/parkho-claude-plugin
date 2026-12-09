"""The verdict line at a session's start (#17): the first time a change's verdict becomes Helps, Hurts or No effect,
one line tells you, once per change ever, at most one a day (none when Parkho's band draws it as a card instead):

    Parkho · your fix helps · /parkho:check-opportunities

`verdict_line(conn, data)` reads the store read-only (the hook's connection, hook_io.open_store) and returns the line
and the records to keep, or None; `show(data, session_id)` opens the store, picks the line and records it by
appending to pending/verdict_seen.jsonl under the file's lock (hook_io.append_pending), and returns it. The hook that
shows session-start lines calls `show` after any fix offer, and puts the offer first. Each digest moves the pending
lines into the kept `verdict_seen` table (`record`). Broad results never get a line (they have no verdict word), nor
Measuring or Matching changed. Standard library only; imports hook_io, nothing heavy.
"""
from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import hook_io

TABLE = "verdict_seen"
FIELDS = ("change_id", "verdict", "ts", "session_id")
MIN_SCHEMA = 18
SHOWN = ("Hurts", "Helps", "No effect")  # in this order when several are new
KIND_WORDS = {"claude_md_line": "CLAUDE.md line", "mcp_server": "MCP server", "permission": "permission rule",
              "claude_code_version": "Claude Code version"}
MAX_NAME = 80


def _local_day(ts: str):
    return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).astimezone().date()


def _seen(conn: sqlite3.Connection, data: Path) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT change_id, ts FROM verdict_seen")] + \
        hook_io.pending_records(data, TABLE)


def _name(c: sqlite3.Row) -> str:
    import json
    detail = json.loads(c["detail"] or "{}")
    kind = KIND_WORDS.get(c["kind"], c["kind"].replace("_", " "))
    name = f"\"{detail['text']}\"" if detail.get("text") else c["name"]
    if len(name) > MAX_NAME:
        name = name[:MAX_NAME - 1] + "…"
    where = f" ({c['scope']})" if c["scope"] != "global" else ""
    who = "Parkho's fix" if c["source"] == "parkho_fix" else "your"
    return f"{who} {kind} {name}{where}"


def verdict_line(conn: sqlite3.Connection, data: Path) -> tuple[str, list[dict]] | None:
    """The line for the newest verdict you have not been told about, and the verdict_seen records for it (every change
    measured together with it), or None: none new, or a verdict line was already shown today."""
    seen = _seen(conn, data)
    today = datetime.now().astimezone().date()
    if any(s.get("ts") and _local_day(s["ts"]) == today for s in seen):
        return None  # one a day
    told = {s.get("change_id") for s in seen}
    rows = conn.execute(
        "SELECT c.*, s.verdict, s.note, s.n_before, s.n_after FROM change_score s JOIN setup_change c ON c.id = "
        "s.change_id WHERE s.broad = 0 AND s.verdict IN (?, ?, ?) GROUP BY c.id ORDER BY c.ts DESC, c.id",
        SHOWN).fetchall()
    fresh = sorted((r for r in rows if r["id"] not in told), key=lambda r: SHOWN.index(r["verdict"]))
    if not fresh:
        return None
    c = fresh[0]
    together = [c["id"]] + [r["id"] for r in rows if r["id"] != c["id"] and r["id"] not in told
                            and r["id"][:8] in set(re.findall(r"\(([0-9a-f]{8})\)", c["note"] or ""))]
    verdict = c["verdict"]
    # One short line (the band, when it can draw, shows the card instead: hooks/offer.py); the numbers are in
    # /parkho:check-opportunities under Your changes, and on the band's card.
    who = "your fix" if c["source"] == "parkho_fix" else "your change"
    said = {"Helps": "helps", "Hurts": "makes things worse", "No effect": "made no difference"}[verdict]
    line = f"Parkho · {who} {said} · /parkho:check-opportunities"
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return line, [{"change_id": k, "verdict": verdict, "ts": stamp} for k in together]


def show(data: Path, session_id: str | None = None) -> str | None:
    """Picks the line, records it in pending/verdict_seen.jsonl and returns it; None when there is none, or it could
    not be recorded (then nothing is shown). Any error: None."""
    try:
        conn = hook_io.open_store(data, min_schema=MIN_SCHEMA)
        if conn is None:
            return None
        try:
            if not hook_io.help_on(conn):
                return None
            found = verdict_line(conn, data)
        finally:
            conn.close()
        if not found:
            return None
        line, records = found
        today = datetime.now().astimezone().date()

        def taken(pending: list[dict]) -> bool:  # re-checked under the file's lock: another hook may have just shown one
            return any(p.get("ts") and _local_day(p["ts"]) == today or p.get("change_id") == records[0]["change_id"]
                       for p in pending)
        if not hook_io.append_pending(data, TABLE, dict(records[0], session_id=session_id), unless=taken):
            return None
        for r in records[1:]:
            hook_io.append_pending(data, TABLE, dict(r, session_id=session_id))
        return line
    except Exception:  # noqa: BLE001 (a store being rebuilt, a locked file: no line, nothing said)
        return None


def record(conn: sqlite3.Connection, data_dir: Path) -> int:
    """For the digest: moves the hook's pending lines into verdict_seen. A change already there keeps its row."""
    return hook_io.import_pending(conn, data_dir, TABLE, FIELDS, required=("change_id", "verdict", "ts"))
