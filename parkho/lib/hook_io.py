"""Shared helpers for hooks that answer within the turn (fix_memory.py; later the session note and nudges).

Rules these helpers keep (roadmap rule 3):
- the store is opened read-only (never ingest.connect, which writes and may upgrade);
- a hook never writes SQLite: what it must record goes as one JSON line to <store>/pending/<table>.jsonl, and the
  next digest imports it into the kept table of the same name (import_pending), then empties the file;
- any error means no output and exit 0 (answer()).

Import cost matters here: this module imports only the standard library.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Callable

PENDING = "pending"         # folder in the store for records hooks append
LOCK_WAIT_S = 0.2           # how long a hook waits for the pending file while a digest imports it
MIN_SCHEMA = 14             # the first store schema with lesson and help_delivery
REPLAY_ENV = "PARKHO_REPLAY"  # set by replay.py for every session it starts: Parkho's hooks stay silent there


def default_data_dir() -> Path:
    """$PSL_DATA; else, inside the Claude Code plugin, its persistent data folder; else a per-user folder."""
    if os.environ.get("PSL_DATA"):
        return Path(os.environ["PSL_DATA"]).expanduser()
    if os.environ.get("CLAUDE_PLUGIN_DATA"):
        return Path(os.environ["CLAUDE_PLUGIN_DATA"]).expanduser() / "store"
    if sys.platform == "darwin":
        return Path("~/Library/Application Support/parkho-self-lr").expanduser()
    return Path(os.environ.get("XDG_DATA_HOME", "~/.local/share")).expanduser() / "parkho-self-lr"


def read_input() -> dict:
    payload = json.loads(sys.stdin.read() or "{}")
    return payload if isinstance(payload, dict) else {}


def open_store(data: Path, min_schema: int = MIN_SCHEMA) -> sqlite3.Connection | None:
    """A read-only connection to the store, or None when there is none or it is older than `min_schema`."""
    path = data / "index.sqlite"
    if not path.exists():
        return None
    conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=0.2)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    if not row or not str(row[0]).isdigit() or int(row[0]) < min_schema:
        conn.close()
        return None
    return conn


def setting(conn: sqlite3.Connection, key: str, default: str) -> str:
    """A Parkho setting (/parkho:settings); no row means the default."""
    row = conn.execute("SELECT value FROM setting WHERE key = ?", (key,)).fetchone()
    return str(row[0]) if row and row[0] is not None else default


def help_on(conn: sqlite3.Connection) -> bool:
    """The proactive_help setting, as every help hook reads it: only an explicit "off" turns help off."""
    return setting(conn, "proactive_help", "on").strip().lower() != "off"


HOLD_BACK = 0.1             # Eval 4 (#8): the share of Parkho's own help held back to measure it


def held_back(session_id: str, kind: str, key: str, rate: float = HOLD_BACK) -> bool:
    """Whether this delivery is held back for the comparison (the holdout setting on): a stable hash of the session,
    the kind of help and its key, so the same session gets the same answer every time it asks. `rate`: the share held
    back (a trial of a fix, #19, leaves it out of 1 session in 5)."""
    h = hashlib.sha1(f"{session_id}\0{kind}\0{key}".encode()).digest()
    return int.from_bytes(h[:8], "big") / 2 ** 64 < rate


def pending_path(data: Path, name: str) -> Path:
    return data / PENDING / f"{name}.jsonl"


def _lock(fd: int, wait: float) -> bool:
    deadline = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.005)


def append_pending(data: Path, name: str, record: dict,
                   unless: Callable[[list[dict]], bool] | None = None) -> bool:
    """Appends one record for the next digest to import into table `name`. False when it could not (then the hook
    should not act as if it was recorded), or when `unless(the pending records)` is true: a limit checked under the
    file's lock, so two hooks running at once cannot both pass it."""
    path = pending_path(data, name)
    path.parent.mkdir(exist_ok=True)
    line = (json.dumps(record, separators=(",", ":")) + "\n").encode()
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        if not _lock(fd, LOCK_WAIT_S):
            return False
        if unless and unless(pending_records(data, name)):
            return False
        os.write(fd, line)  # one small write with O_APPEND
        return True
    finally:
        os.close(fd)  # closing releases the lock


def pending_records(data: Path, name: str) -> list[dict]:
    """Records appended for table `name` and not imported yet. A torn or bad line is skipped."""
    path = pending_path(data, name)
    if not path.exists():
        return []
    out = []
    for line in path.read_text(errors="replace").splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def seen(conn: sqlite3.Connection, data: Path, name: str, **match) -> bool:
    """Whether table `name`, or its pending file, already has a record with these values (a rate limit)."""
    where = " AND ".join(f"{k} = ?" for k in match)
    if conn.execute(f"SELECT 1 FROM {name} WHERE {where} LIMIT 1", tuple(match.values())).fetchone():
        return True
    return any(all(rec.get(k) == v for k, v in match.items()) for rec in pending_records(data, name))


def import_pending(conn: sqlite3.Connection, data: Path, name: str, columns: tuple[str, ...],
                   required: tuple[str, ...] = (), defaults: dict | None = None) -> int:
    """For the digest (it writes the store): moves the pending records of table `name` into it, then empties the
    file. Holds the file's lock throughout, so a hook appending meanwhile waits (or gives up) rather than being lost.
    The table's key makes a re-import harmless. A record missing a `required` value is dropped; another missing
    value takes its `defaults` value, else NULL. Returns how many records were read."""
    path = pending_path(data, name)
    if not path.exists() or not path.stat().st_size:
        return 0
    fd = os.open(path, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        recs = pending_records(data, name)
        defaults = defaults or {}
        rows = [tuple(r[c] if r.get(c) is not None else defaults.get(c) for c in columns)
                for r in recs if all(r.get(c) is not None for c in required)]
        conn.execute("BEGIN")
        try:
            conn.executemany(f"INSERT OR IGNORE INTO {name} ({', '.join(columns)}) "
                             f"VALUES ({', '.join('?' for _ in columns)})", rows)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        os.ftruncate(fd, 0)
        return len(recs)
    finally:
        os.close(fd)


def in_replay() -> bool:
    """Whether this hook runs inside a session replay.py started: there Parkho neither helps nor records anything."""
    return bool(os.environ.get(REPLAY_ENV))


def answer(main: Callable[[dict], dict | None]) -> None:
    """Runs a hook: main(payload) returns the JSON to print, or None for nothing. Any error: nothing, exit 0. Inside
    a replay session it does nothing at all."""
    try:
        if in_replay():
            sys.exit(0)
        out = main(read_input())
        if out:
            text = json.dumps(out)
            sys.stdout.write(text + "\n")
            sys.stdout.flush()
    except BaseException:  # noqa: BLE001 (a hook must never fail the turn or print half an answer)
        pass
    sys.exit(0)
