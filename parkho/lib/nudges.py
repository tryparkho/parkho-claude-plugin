"""Fixes offered at the end of a task (hooks/nudge.py): moving them into the store, and their outcomes.

The hook answers inside the turn, so it never writes SQLite (a digest can hold a long write transaction). It appends
one JSON line per line shown to `pending/nudge.jsonl` in the data folder (hook_io.append_pending, under the file's
lock). Each digest calls `record`, which moves those lines into the kept `nudge` table (hook_io.import_pending, under
the same lock, so a line the hook appends meanwhile is never lost) and sets each nudge's outcome from your decision on
its opportunity: applied, dismissed or never; `ignored` when there was none within IGNORED_AFTER; NULL while still
open. Standard library only.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import hook_io

TABLE = "nudge"
IGNORED_AFTER = timedelta(days=7)
RESPONSES = ("applied", "dismissed", "never", "ignored")
FIELDS = ("opportunity_key", "ts", "session_id", "event", "ref", "signal")


def record(conn: sqlite3.Connection, data_dir: Path) -> int:
    """Imports the hook's pending lines into `nudge`, then updates outcomes. Returns the lines read. A line already
    in the table (same opportunity) is kept as it was."""
    n = hook_io.import_pending(conn, data_dir, TABLE, FIELDS, required=("opportunity_key", "ts"))
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("""UPDATE nudge SET
                          response = (SELECT decision FROM decision d WHERE d.opportunity_key = nudge.opportunity_key),
                          response_ts = (SELECT ts FROM decision d WHERE d.opportunity_key = nudge.opportunity_key)
                        WHERE opportunity_key IN (SELECT opportunity_key FROM decision)""")
        cutoff = (datetime.now(timezone.utc) - IGNORED_AFTER).isoformat(timespec="seconds")
        conn.execute("UPDATE nudge SET response = 'ignored' WHERE response IS NULL AND ts < ?", (cutoff,))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return n
