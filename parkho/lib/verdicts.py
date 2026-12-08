"""The verdict line at a session's start (#17): the first time a change's verdict becomes Helps, Hurts or No effect,
one line tells you, once per change ever, at most one a day.

    Parkho: your CLAUDE.md line "Run the tests with `npm test`." (repo api) helps: per run 1 min less of Claude's
    time (5 before, 6 after). `/parkho:check-opportunities` shows it under Your changes.

`verdict_line(conn, data)` reads the store read-only (the hook's connection, hook_io.open_store) and returns the line
and the records to keep, or None; `show(data, session_id)` opens the store, picks the line and records it by
appending to pending/verdict_seen.jsonl under the file's lock (hook_io.append_pending), and returns it. The hook that
shows session-start lines calls `show` after any fix offer, and puts the offer first. Each digest moves the pending
lines into the kept `verdict_seen` table (`record`). Broad results never get a line (they have no verdict word), nor
Measuring or Matching changed. Standard library only; imports hook_io and units, nothing heavy.
"""
from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import hook_io
import units

TABLE = "verdict_seen"
FIELDS = ("change_id", "verdict", "ts", "session_id")
MIN_SCHEMA = 17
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


def _per_run(rows: dict[str, sqlite3.Row], cost_unit: str) -> str:
    parts = []
    s = rows["step_ins"]["effect"] if "step_ins" in rows else None
    if s:
        parts.append(f"{units.fmt_step_ins(abs(s))} {'fewer' if s < 0 else 'more'}")
    d = rows["dollars"]["effect"] if "dollars" in rows else None
    t = rows["cost"]["effect"] if "cost" in rows else None
    if d and cost_unit != "tokens":
        parts.append(f"{units.fmt_dollars(abs(d)).removesuffix(' at API prices')} {'less' if d < 0 else 'more'} at "
                     "API prices")
    elif t:
        parts.append(f"{units.fmt_tokens(abs(t))} {'fewer' if t < 0 else 'more'}")
    sec = rows["time"]["effect"] if "time" in rows else None
    if sec and abs(sec) >= 1:
        parts.append(units.fmt_time(abs(sec)).replace(" of Claude's", f" {'less' if sec < 0 else 'more'} of Claude's"))
    return " · ".join(parts)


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
    measures = {r["measure"]: r for r in conn.execute("SELECT * FROM change_score WHERE change_id = ?", (c["id"],))}
    verdict = c["verdict"]
    what = _name(c) + (f" and {len(together) - 1} change{'s' if len(together) > 2 else ''} measured with it"
                       if len(together) > 1 else "")
    if verdict == "No effect":
        said = "made no difference"
    else:
        per = _per_run(measures, units.cost_unit(conn))
        said = ("helps" if verdict == "Helps" else "makes things worse") + (f": per run {per}" if per else "")
    tail = " Roll back or Archive waits in `/parkho:check-opportunities`." if verdict != "Helps" and \
        c["source"] == "parkho_fix" else " `/parkho:check-opportunities` shows it under Your changes."
    line = f"Parkho: {what} {said} ({c['n_before']} before, {c['n_after']} after).{tail}"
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
