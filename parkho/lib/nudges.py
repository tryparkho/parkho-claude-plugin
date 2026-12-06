"""Fixes offered at the end of a task (hooks/nudge.py): moving them into the store, and their outcomes.

The hook answers inside the turn, so it never writes SQLite (a digest can hold a long write transaction). It appends
one JSON line per line shown to `pending/nudge.jsonl` in the data folder. Each digest calls `record`, which moves
those lines into the kept `nudge` table and sets each nudge's outcome from your decision on its opportunity:
applied, dismissed or never; `ignored` when there was none within IGNORED_AFTER; NULL while still open.
Standard library only.
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

PENDING = Path("pending") / "nudge.jsonl"
IMPORTING = ".importing"     # the pending file, renamed while a digest imports it (the hook reads it too)
IGNORED_AFTER = timedelta(days=7)
RESPONSES = ("applied", "dismissed", "never", "ignored")
FIELDS = ("opportunity_key", "ts", "session_id", "event", "ref", "signal")


def record(conn: sqlite3.Connection, data_dir: Path) -> int:
    """Imports the hook's pending lines into `nudge`, then updates outcomes. Returns the lines imported.

    The pending file is renamed first, so a hook appending meanwhile starts a new file; a rename left by a digest
    that stopped half way is imported first. A line already in the table (same opportunity) is kept as it was."""
    pending = data_dir / PENDING
    importing = pending.with_name(pending.name + IMPORTING)
    if pending.exists() and not importing.exists():
        os.replace(pending, importing)
    rows = []
    if importing.exists():
        for line in importing.read_text(errors="replace").splitlines():
            try:
                n = json.loads(line)
            except ValueError:
                continue  # half a line from a hook stopped mid-write
            if isinstance(n, dict) and n.get("opportunity_key") and n.get("ts"):
                rows.append(tuple(str(n[f]) if n.get(f) is not None else None for f in FIELDS))
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.executemany(f"INSERT OR IGNORE INTO nudge ({', '.join(FIELDS)}) VALUES ({', '.join('?' * len(FIELDS))})",
                         rows)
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
    if importing.exists():
        importing.unlink()
    return len(rows)
