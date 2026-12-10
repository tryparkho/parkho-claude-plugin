#!/usr/bin/env python3
"""Builds layers L0 to L3 from Claude Code transcripts, reading only what is new since the last run.

  python3 ingest.py                 read new lines from every transcript
  python3 ingest.py --rederive      rebuild L2 and L3 from the stored evidence (L1); no transcript is read
  python3 ingest.py --data DIR      where the two databases live (default below)
  python3 ingest.py --quiet         for a hook: one line when something changed, nothing otherwise
  python3 ingest.py --session ID    read only that session's transcripts (the end-of-turn digest, hooks/nudge.py)

Default data folder: ~/Library/Application Support/parkho-self-lr on macOS, ~/.local/share/parkho-self-lr
elsewhere, or $PSL_DATA. It holds index.sqlite (L0, L2, L3) and evidence.sqlite (L1).
Reads transcripts only; never writes to ~/.claude. Standard library only. Python 3.9 or newer.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
import zlib
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import claude_setup  # noqa: E402
import hook_io  # noqa: E402
import rollup  # noqa: E402
from extract import EXTRACTOR_VERSION, SessionText, extract, mcp_servers_listed, to_evidence  # noqa: E402
from turns import build_turns, parse_ts  # noqa: E402

SCHEMA = (Path(__file__).resolve().parent / "schema.sql").read_text()
# Bump when the event, turn or error_template tables change. Those tables are then dropped and re-derived
# from L1; source_file (L0) and record (L1) are never dropped.
SCHEMA_VERSION = 22  # 4: event.copied_from; 5: run.investigation; 6: command templates, hosts, opportunity;
                     # 7: word hashes, error chains, run endings and starting commit, repeated-work route
                     # 8: event.arg_files and rule_source, opportunity.also; 9: event.quoted_chars,
                     # session.mcp_servers; 10: public skills (profile, manifest_dep, opportunity_candidate, and the
                     # kept tables installed, public_decision, lock, test_run, setting)
                     # 11: the kept tables setup_change and setup_state (every change to your setup)
                     # 12: change_score (the live scorecard), decision.opportunity
                     # 13: the kept table nudge (fixes offered at the end of a task)
                     # 14: lesson (past fixes for an error), the kept table help_delivery
                     # 15: help_score (Parkho's own help, with and held back)
                     # 16: units (#14): the token split per request, approved_by_you, step-ins and cost per run
                     # 17: change_score method, other runs, always-valid range, runs left (#17); kept verdict_seen
                     # 18: fix offers (#15): fix_forecast, and the kept tables job, fix_draft and offer
                     # 19: change_score.after_runs; the kept tables trial and trial_assignment (#19)
                     # 20: event.pr_repo, pr_number (the pull request a run opened, #24)
                     # 21: session_work_type (each session's work type, #25)
                     # 22: event.opens_pr (read from the whole command, not its template)
DERIVED_TABLES = ("event", "turn", "error_template", "command_template", "session", "task", "run", "run_turn",
                  "workflow", "workflow_run", "opportunity", "opportunity_candidate", "profile", "manifest_dep", "change_score",
                  "lesson", "help_score", "fix_forecast", "session_work_type")
# The code that builds L4 to L6: a change to any of it rebuilds them on the next run (rollup_code).
ROLLUP_MODULES = ("rollup.py", "opportunities.py", "work_profile.py", "catalog.py", "claude_setup.py",
                  "setup_changes.py", "scorecard.py", "lessons.py",
                  "holdout.py", "units.py", "prices.json", "sequential.py", "inferred.py", "forecast.py", "trials.py",
                  "work_type.py")
DEFAULT_ROOT = Path(os.environ.get("PSL_ROOT") or "~/.claude/projects").expanduser()
# Files in the data folder that the plugin's welcome reads (hooks/digest.py; hooks.json names CHECKED too):
CHECKED = ".checked"    # the user has listed opportunities once: the welcome stops for good
WELCOMED = ".welcomed"  # sessions already welcomed, one id per line: one welcome per session until then
EVENT_COLUMNS = (
    "origin", "words", "pasted_chars", "images", "via_button", "fingerprint", "tool", "tool_use_id", "input_hash",
    "input_chars", "command_class", "skill", "subagent_type", "paths", "status", "attribution_skill", "chars",
    "stop_reason", "request_id", "model", "tokens_in", "tokens_out", "trigger", "pre_tokens", "post_tokens",
    "duration_ms", "hosts", "word_hashes", "arg_files", "quoted_chars", "tokens_input", "tokens_cache_write_5m",
    "tokens_cache_write_1h", "tokens_cache_read", "usage_mode", "opens_pr",
)


default_data_dir = hook_io.default_data_dir  # $PSL_DATA, else the plugin's data folder, else a per-user folder
HELP_DELIVERY_COLUMNS = ("ts", "session_id", "kind", "key", "held_back", "text_hash")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class NewerStore(RuntimeError):
    """The store was built by a newer Parkho than this code. This code must not touch it: rebuilding it in an older
    shape would break the newer code that reads it (a session still running the version from before an update)."""


class StoreNeedsUpgrade(RuntimeError):
    """The store is older than this code, or its derived tables do not match this code's schema."""


STALE_CODE = ("this session still runs the Parkho code from before an update, and the store was built by the newer "
              "code. Start a new Claude Code session, then run the command again")


def _version(conn: sqlite3.Connection, key: str) -> int | None:
    if not conn.execute("SELECT 1 FROM main.sqlite_master WHERE type = 'table' AND name = 'meta'").fetchone():
        return None
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return int(row[0]) if row and str(row[0]).isdigit() else None


def _statements(script: str):
    """A script's statements one at a time: executescript() commits first, so DDL run with it cannot be rolled back."""
    buf = ""
    for line in script.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            yield buf
            buf = ""


def _expected_columns() -> dict[str, set[str]]:
    mem = sqlite3.connect(":memory:")
    mem.execute("ATTACH DATABASE ':memory:' AS ev")
    mem.executescript(SCHEMA)
    cols = {t: {r[1] for r in mem.execute(f"PRAGMA main.table_info({t})")} for t in DERIVED_TABLES}
    mem.close()
    return cols


def _tables_match(conn: sqlite3.Connection) -> bool:
    """Whether every derived table has the columns this code's schema gives it (a half-done rebuild by other code
    can leave the version stamp right and the tables wrong)."""
    return all({r[1] for r in conn.execute(f"PRAGMA main.table_info({t})")} == cols
               for t, cols in _expected_columns().items())


# Tables never dropped: L0, and what you decided or set. A column this code adds to one is added in place.
KEPT_TABLES = ("source_file", "decision", "git_cache", "installed", "public_decision", "lock", "test_run", "setting",
               "setup_change", "setup_state", "nudge", "help_delivery", "verdict_seen", "job", "fix_draft", "offer",
               "trial", "trial_assignment")


def _add_kept_columns(conn: sqlite3.Connection) -> None:
    mem = sqlite3.connect(":memory:")
    mem.execute("ATTACH DATABASE ':memory:' AS ev")
    mem.executescript(SCHEMA)
    for table in KEPT_TABLES:
        have = {r[1] for r in conn.execute(f"PRAGMA main.table_info({table})")}
        for _, name, kind, notnull, default, _ in mem.execute(f"PRAGMA main.table_info({table})"):
            if have and name not in have:  # NOT NULL needs a default to be added; without one it is added nullable
                extra = f" NOT NULL DEFAULT {default}" if notnull and default is not None else \
                    f" DEFAULT {default}" if default is not None else ""
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}{extra}")
    mem.close()


def connect(data_dir: Path, upgrade: bool = True) -> sqlite3.Connection:
    """Opens the store. A store older than this code (or with tables that do not match it) is upgraded in one
    transaction: if the rebuild fails, the store stays as it was. With upgrade=False (the MCP server, whose code may be
    older than the code on disk) it raises StoreNeedsUpgrade instead; a newer store always raises NewerStore."""
    data_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(data_dir / "index.sqlite", isolation_level=None, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("ATTACH DATABASE ? AS ev", (str(data_dir / "evidence.sqlite"),))
    for db in ("main", "ev"):
        conn.execute(f"PRAGMA {db}.journal_mode=WAL")  # readers (an agent's queries) never block the ingest
        conn.execute(f"PRAGMA {db}.synchronous=NORMAL")
    stored = _version(conn, "schema_version")
    if stored is not None and stored > SCHEMA_VERSION:
        conn.close()
        raise NewerStore(f"{STALE_CODE} (store schema {stored}, this code {SCHEMA_VERSION})")
    if stored is None or (stored == SCHEMA_VERSION and _tables_match(conn)):
        conn.executescript(SCHEMA)  # a new store: create it; a current one: nothing to do
        _add_kept_columns(conn)
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
        return conn
    if not upgrade:
        conn.close()
        raise StoreNeedsUpgrade(f"the store (schema {stored}) needs an upgrade to schema {SCHEMA_VERSION}")
    conn.execute("BEGIN IMMEDIATE")
    try:
        for table in DERIVED_TABLES:
            conn.execute(f"DROP TABLE IF EXISTS {table}")
        for statement in _statements(SCHEMA):
            conn.execute(statement)
        _add_kept_columns(conn)
        rederive(conn, in_transaction=True)
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        conn.close()
        raise
    return conn


# ---------------------------------------------------------------- L0: finding files


def project_dir_name(folder: Path) -> str:
    """The folder name Claude Code keeps a working directory's transcripts in: every other character becomes -."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(folder))


def discover(root: Path, skip: tuple[str, ...] = ()):
    """(path, file_key, session_id, agent_id, project_dir) for every main and subagent transcript, except those in
    project folders whose names start with one of `skip` (Parkho's own replays)."""
    for proj in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith(skip or ("\0",))):
        for f in sorted(proj.glob("*.jsonl")):
            yield f, f.stem, f.stem, None, proj.name
        for f in sorted(proj.glob("*/subagents/*.jsonl")):
            session = f.parent.parent.name
            agent = f.stem[len("agent-"):] if f.stem.startswith("agent-") else f.stem
            yield f, f"{session}/{agent}", session, agent, proj.name


def birthtime(st: os.stat_result) -> float | None:
    return getattr(st, "st_birthtime", None)  # macOS and Windows; None elsewhere


def head_hash(path: Path, length: int) -> str:
    """Hash of the file's first `length` bytes (at most 4 KB) of what was already read: an append never changes it."""
    with path.open("rb") as fh:
        return hashlib.sha1(fh.read(min(length, 4096))).hexdigest()


def forget_file(conn: sqlite3.Connection, file_key: str) -> None:
    for table in ("ev.record", "event", "turn"):
        conn.execute(f"DELETE FROM {table} WHERE file_key = ?", (file_key,))


# ---------------------------------------------------------------- L2: writing events


def template_id(conn: sqlite3.Connection, table: str, template: str | None) -> int | None:
    """The id of a template in a lookup table (error_template or command_template), added if new."""
    if not template:
        return None
    conn.execute(f"INSERT OR IGNORE INTO {table}(template) VALUES (?)", (template,))
    return conn.execute(f"SELECT id FROM {table} WHERE template = ?", (template,)).fetchone()[0]


def error_template_id(conn: sqlite3.Connection, template: str | None) -> int | None:
    return template_id(conn, "error_template", template)


def apply_events(conn, file_key, session_id, agent_id, events, results) -> int:
    added = 0
    for e in events:
        if e["kind"] == "usage" and conn.execute(
            "SELECT 1 FROM event WHERE file_key = ? AND request_id = ?", (file_key, e["request_id"])
        ).fetchone():
            continue  # one API response is split over several lines that repeat its usage
        cols = ["file_key", "line_no", "block", "session_id", "agent_id", "ts", "kind", "extractor_version"]
        vals = [file_key, e["line_no"], e["block"], session_id, agent_id, e.get("ts"), e["kind"], EXTRACTOR_VERSION]
        for c in EVENT_COLUMNS:
            if e.get(c) is not None:
                cols.append(c)
                vals.append(e[c])
        if e.get("command_template"):
            cols.append("command_template_id")
            vals.append(template_id(conn, "command_template", e["command_template"]))
        conn.execute(
            f"INSERT OR REPLACE INTO event ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", vals
        )
        added += 1
    for r in results:
        call = conn.execute(
            """SELECT e.line_no, e.block, e.ts, e.opens_pr FROM event e
               WHERE e.file_key = ? AND e.tool_use_id = ? AND e.kind = 'tool_call'""",
            (file_key, r["tool_use_id"]),
        ).fetchone()
        if not call:
            continue
        pr = (r.get("pr_repo"), r.get("pr_number")) if call["opens_pr"] else (None, None)
        started, ended = parse_ts(call["ts"]), parse_ts(r.get("result_ts"))
        duration = round((ended - started).total_seconds() * 1000) if started and ended else None
        conn.execute(
            """UPDATE event SET status = ?, soft_error = ?, decided_by = ?, reason = ?, rule_source = ?, exit_code = ?,
                   error_template_id = ?, result_line = ?, result_chars = ?, duration_ms = ?, user_modified = ?,
                   subagent_id = COALESCE(?, subagent_id), pr_repo = ?, pr_number = ?
               WHERE file_key = ? AND line_no = ? AND block = ?""",
            (r.get("status"), r.get("soft_error"), r.get("decided_by"), r.get("reason"), r.get("rule_source"),
             r.get("exit_code"),
             error_template_id(conn, r.get("error_template")), r.get("result_line"), r.get("result_chars"),
             duration, r.get("user_modified"), r.get("subagent_id"), *pr, file_key, call["line_no"], call["block"]),
        )
    return added


# ---------------------------------------------------------------- L3: rebuilding a file's turns


def rebuild_turns(conn: sqlite3.Connection, file_key: str, session_id: str, agent_id: str | None) -> int:
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM event WHERE file_key = ? AND copied_from IS NULL ORDER BY line_no, block", (file_key,))]
    conn.execute("UPDATE event SET turn_seq = NULL WHERE file_key = ? AND copied_from IS NOT NULL", (file_key,))
    turns, assign = build_turns(rows)
    conn.execute("DELETE FROM turn WHERE file_key = ?", (file_key,))
    for t in turns:
        cols = ["file_key", "session_id", "agent_id", *t.keys()]
        conn.execute(
            f"INSERT INTO turn ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
            [file_key, session_id, agent_id, *t.values()],
        )
    conn.executemany(
        "UPDATE event SET turn_seq = ? WHERE file_key = ? AND line_no = ? AND block = ?",
        [(seq, file_key, line, block) for seq, line, block in assign],
    )
    return len(turns)


# ---------------------------------------------------------------- one file


def mcp_servers_in(path: Path, upto: int) -> set[str]:
    """MCP servers named in the tool lists of a file's first `upto` bytes (for files read before L0 kept them)."""
    found: set[str] = set()
    with path.open("rb") as fh:
        for line in fh.read(upto).split(b"\n"):
            if b'"attachment"' in line and (b"deferred_tools" in line or b"mcp_instructions" in line):
                try:
                    found |= mcp_servers_listed(json.loads(line))
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
    return found


def ingest_file(conn, path: Path, file_key: str, session_id: str, agent_id: str | None, project_dir: str) -> dict:
    st = path.stat()
    row = conn.execute("SELECT * FROM source_file WHERE file_key = ?", (file_key,)).fetchone()
    offset, lines_read = (row["bytes_read"], row["lines_read"]) if row else (0, 0)
    conn.execute("BEGIN")
    try:
        servers = set(json.loads(row["mcp_servers"])) if row and row["mcp_servers"] is not None else None
        if row is None:
            conn.execute(
                "INSERT INTO source_file (file_key, path, session_id, agent_id, project_dir, first_seen, created) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)", (file_key, str(path), session_id, agent_id, project_dir, now(), birthtime(st)))
        elif st.st_size < offset or (offset and row["head_hash"] != head_hash(path, offset)):
            forget_file(conn, file_key)  # rewritten, not appended to: read it again from the start
            offset, lines_read, servers = 0, 0, set()
        elif st.st_size == offset:
            backfilled = servers is None  # read before L0 kept MCP servers: look once at what was read
            if backfilled:
                servers = mcp_servers_in(path, offset)
            conn.execute("UPDATE source_file SET gone_at = NULL, mcp_servers = ? WHERE file_key = ?",
                         (json.dumps(sorted(servers)), file_key))
            conn.execute("COMMIT")
            return {"lines": 0, "records": 0, "events": 0, "changed": backfilled}
        if servers is None:
            servers = mcp_servers_in(path, offset) if offset else set()
        # Text the file showed before this read, loaded only if a new message pastes something
        said = SessionText((lambda: [json.loads(zlib.decompress(r[0])) for r in conn.execute(
            "SELECT payload FROM ev.record WHERE file_key = ? AND line_no <= ? ORDER BY line_no",
            (file_key, lines_read)).fetchall()]) if lines_read else None)

        with path.open("rb") as fh:
            fh.seek(offset)
            data = fh.read()
        complete = data[: data.rfind(b"\n") + 1]  # a line still being written waits for the next run
        info: dict = {}
        custom_title = ai_title = None
        records = events = 0
        for i, line in enumerate(complete.split(b"\n")[:-1]):
            line_no = lines_read + i + 1
            try:
                raw = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            servers |= mcp_servers_listed(raw)
            ev = to_evidence(raw)
            if ev is None:
                continue
            for src, dst in (("cwd", "cwd"), ("gitBranch", "git_branch"), ("entrypoint", "entrypoint"),
                             ("version", "version")):
                if ev.get(src) and dst not in info:
                    info[dst] = ev[src]  # first value seen; kept if already set (COALESCE below)
            if ev.get("customTitle"):
                custom_title = ev["customTitle"]
            elif ev.get("aiTitle"):
                ai_title = ev["aiTitle"]
            duplicate = ev.get("uuid") and conn.execute(
                "SELECT 1 FROM ev.record WHERE file_key = ? AND uuid = ? AND line_no < ?",
                (file_key, ev["uuid"], line_no)).fetchone()
            conn.execute(
                "INSERT OR REPLACE INTO ev.record (file_key, line_no, uuid, parent_uuid, type, ts, request_id, "
                "prompt_id, raw_bytes, payload) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (file_key, line_no, ev.get("uuid"), ev.get("parentUuid"), ev["type"], ev.get("timestamp"),
                 ev.get("requestId"), ev.get("promptId"), len(line),
                 zlib.compress(json.dumps(ev, ensure_ascii=False).encode(), 6)))
            records += 1
            if not duplicate:
                events += apply_events(conn, file_key, session_id, agent_id, *extract(ev, line_no, said))
            said.add(ev)
        sets = "".join(f", {k} = COALESCE({k}, ?)" for k in info)
        conn.execute(
            f"UPDATE source_file SET bytes_read = ?, lines_read = ?, size = ?, mtime = ?, head_hash = ?, "
            f"last_read = ?, gone_at = NULL, title = COALESCE(?, title), mcp_servers = ?{sets} WHERE file_key = ?",
            (offset + len(complete), lines_read + complete.count(b"\n"), st.st_size, st.st_mtime,
             head_hash(path, offset + len(complete)), now(),
             custom_title or ai_title, json.dumps(sorted(servers)), *info.values(), file_key))
        rebuild_turns(conn, file_key, session_id, agent_id)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return {"lines": complete.count(b"\n"), "records": records, "events": events, "changed": True}


# ---------------------------------------------------------------- copies across files


def mark_copies(conn: sqlite3.Connection) -> int:
    """Counts each record once when several transcripts hold it (a forked or resumed session copies earlier
    records with their uuid). The copy that counts is in the file whose session id the record carries, else
    in the file created first. The others get copied_from and their files' turns are rebuilt without them.
    Returns the number of files whose turns were rebuilt."""
    files = {r["file_key"]: dict(r) for r in conn.execute(
        "SELECT file_key, path, session_id, agent_id, created, first_seen FROM source_file")}
    for fk, f in files.items():
        if f["created"] is None and Path(f["path"]).exists():
            f["created"] = birthtime(Path(f["path"]).stat())
            conn.execute("UPDATE source_file SET created = ? WHERE file_key = ?", (f["created"], fk))
    copies: dict[str, list[tuple[str, int, str | None]]] = {}
    for r in conn.execute("SELECT file_key, line_no, uuid, payload FROM ev.record WHERE uuid IN "
                          "(SELECT uuid FROM ev.record WHERE uuid IS NOT NULL GROUP BY uuid "
                          " HAVING count(DISTINCT file_key) > 1)"):
        sid = json.loads(zlib.decompress(r["payload"])).get("sessionId")
        copies.setdefault(r["uuid"], []).append((r["file_key"], r["line_no"], sid))

    def rank(item: tuple[str, int, str | None]) -> tuple:
        f = files[item[0]]
        return (item[2] != f["session_id"], f["created"] if f["created"] is not None else float("inf"),
                f["first_seen"] or "", item[0])

    want: dict[tuple[str, int], str] = {}
    for items in copies.values():
        owner = min(items, key=rank)[0]
        for fk, line, _ in items:
            if fk != owner:
                want[(fk, line)] = owner
    have = {(r["file_key"], r["line_no"]): r["copied_from"] for r in conn.execute(
        "SELECT DISTINCT file_key, line_no, copied_from FROM event WHERE copied_from IS NOT NULL")}
    changed = set()
    for key in set(have) | set(want):
        if have.get(key) != want.get(key):
            conn.execute("UPDATE event SET copied_from = ? WHERE file_key = ? AND line_no = ?", (want.get(key), *key))
            changed.add(key[0])
    for fk in changed:
        rebuild_turns(conn, fk, files[fk]["session_id"], files[fk]["agent_id"])
    return len(changed)


# ---------------------------------------------------------------- re-deriving from L1


def rederive(conn: sqlite3.Connection, in_transaction: bool = False) -> dict:
    """Rebuilds L2 and L3 from L1 with the current extractor. Works after the originals are gone. In its own
    transaction, unless the caller already holds one (an upgrade that must succeed or change nothing)."""
    files = conn.execute("SELECT file_key, session_id, agent_id FROM source_file ORDER BY file_key").fetchall()
    if not in_transaction:
        conn.execute("BEGIN")
    try:
        conn.execute("DELETE FROM event")
        conn.execute("DELETE FROM turn")
        conn.execute("DELETE FROM error_template")
        conn.execute("DELETE FROM command_template")
        events = 0
        for f in files:
            seen: set[str] = set()
            said = SessionText()
            for r in conn.execute("SELECT line_no, uuid, payload FROM ev.record WHERE file_key = ? ORDER BY line_no",
                                  (f["file_key"],)).fetchall():
                ev = json.loads(zlib.decompress(r["payload"]))
                if r["uuid"]:
                    if r["uuid"] in seen:
                        continue
                    seen.add(r["uuid"])
                events += apply_events(conn, f["file_key"], f["session_id"], f["agent_id"],
                                       *extract(ev, r["line_no"], said))
                said.add(ev)
            rebuild_turns(conn, f["file_key"], f["session_id"], f["agent_id"])
        mark_copies(conn)
        rollup.rebuild(conn)
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('extractor_version', ?)", (str(EXTRACTOR_VERSION),))
        if not in_transaction:
            conn.execute("COMMIT")
    except BaseException:
        if not in_transaction:
            conn.execute("ROLLBACK")
        raise
    return {"files": len(files), "events": events}


# ---------------------------------------------------------------- whole run


def rollup_code(conn=None) -> str:
    """A hash of the code that builds L4 to L6 and of your setup's files, so a change to its rules, a skill or plugin
    you installed or removed, or a newer catalog rebuilds them on the next run, even when no transcript changed."""
    here = Path(__file__).resolve().parent
    h = hashlib.sha1()
    for f in ROLLUP_MODULES:
        if (here / f).exists():
            h.update((here / f).read_bytes())
    import catalog
    repos = [Path(r[0]) for r in conn.execute("SELECT DISTINCT repo FROM session WHERE repo IS NOT NULL")] if conn else []
    h.update(claude_setup.fingerprint(catalog.paths(), sorted(repos)).encode())
    h.update(str(catalog.internet_on(conn)).encode())  # internet on uses a downloaded catalog: another list
    if conn:  # a fix applied through apply-fix is a setup change (setup_changes.py)
        h.update(str(conn.execute("SELECT count(*), max(ts) FROM decision WHERE decision = 'applied'").fetchone()[:]).encode())
    return h.hexdigest()[:16]


def _mark_read(conn, read_at: str, session: str | None) -> None:
    if not session:
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('read_at', ?)", (read_at,))


def run(root: Path, data_dir: Path, quiet: bool = False, session: str | None = None) -> dict:
    """Reads what is new in every transcript, or with `session` only that session's own files (hooks/nudge.py runs
    this at the end of each turn so the session is in the store before it ends), then rolls up if anything changed."""
    conn = connect(data_dir)
    stored = _version(conn, "extractor_version")
    if stored is not None and stored > EXTRACTOR_VERSION:
        conn.close()
        raise NewerStore(f"{STALE_CODE} (store extractor {stored}, this code {EXTRACTOR_VERSION})")
    if stored is not None and stored != EXTRACTOR_VERSION:
        if not quiet:
            print(f"extractor changed ({stored} → {EXTRACTOR_VERSION}): re-deriving L2 and L3 from L1 first")
        rederive(conn)
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('extractor_version', ?)", (str(EXTRACTOR_VERSION),))
    import nudges
    nudges.record(conn, data_dir)  # fixes offered at the end of a task: what the hook left, and their outcomes
    import offers
    offers.record(conn, data_dir)  # fixes offered at session start (hooks/offer.py), and their answers
    import verdicts
    verdicts.record(conn, data_dir)  # verdict lines shown at a session's start (#17)
    import trials
    trials.record(conn, data_dir)  # which sessions of a 2-week trial got the fix (hooks/offer.py, #19)

    totals = {"files": 0, "changed": 0, "lines": 0, "records": 0, "events": 0, "gone": 0}
    seen = set()
    read_at = now()  # with every transcript read (not one session's), the dashboard's "Updated Xm ago"
    replays = data_dir / "replays"  # replay.py's worktrees: never your runs
    skip = tuple({project_dir_name(replays), project_dir_name(replays.resolve())})
    for path, file_key, session_id, agent_id, project_dir in discover(root, skip):
        if session and session_id != session:
            continue
        seen.add(file_key)
        r = ingest_file(conn, path, file_key, session_id, agent_id, project_dir)
        totals["files"] += 1
        totals["changed"] += int(r["changed"])
        for k in ("lines", "records", "events"):
            totals[k] += r[k]
    for row in [] if session else conn.execute("SELECT file_key, path FROM source_file WHERE gone_at IS NULL").fetchall():
        # Only files under this run's root can be gone: another --root's files were simply not looked at.
        if row["file_key"] not in seen and row["path"].startswith(str(root).rstrip("/") + "/"):
            conn.execute("UPDATE source_file SET gone_at = ? WHERE file_key = ?", (now(), row["file_key"]))
            totals["gone"] += 1
    # Help hooks gave within turns since the last digest (they never write the store themselves; hook_io.py)
    totals["help_delivered"] = hook_io.import_pending(conn, data_dir, "help_delivery", HELP_DELIVERY_COLUMNS,
                                                      required=HELP_DELIVERY_COLUMNS[:4], defaults={"held_back": 0})
    stored_code = conn.execute("SELECT value FROM meta WHERE key = 'rollup_code'").fetchone()
    if not totals["changed"] and not totals["gone"] and not totals["help_delivered"] and stored_code and stored_code[0] == rollup_code(conn):
        totals["rolled_up"] = False  # nothing new: L4 to L6 are already current
        _mark_read(conn, read_at, session)
        conn.close()
        return totals
    conn.execute("BEGIN")
    try:
        totals["copies_changed"] = mark_copies(conn)
        totals.update(rollup.rebuild(conn))  # L4 to L6, in full: cheap, and keeps global facts consistent
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('rollup_code', ?)", (rollup_code(conn),))
        # the dashboard reloads its figures only when this moves
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('changed_at', ?)", (read_at,))
        _mark_read(conn, read_at, session)  # in the same commit: a reader never sees the time before the sessions
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    totals["rolled_up"] = True
    for db in ("main", "ev"):
        conn.execute(f"PRAGMA {db}.wal_checkpoint(TRUNCATE)")
    conn.close()
    return totals


def update_catalog(data_dir: Path) -> None:
    """The opt-in catalog download (catalog_update.py): only with internet access on, at most once a day."""
    import catalog_update
    conn = connect(data_dir)
    try:
        said = catalog_update.update(conn)
        if said.startswith("downloaded"):
            print(f"{datetime.now().astimezone():%Y-%m-%d %H:%M} {said}")
    except Exception as e:  # a failed download keeps the catalog you have; the digest itself already finished
        print(f"{datetime.now().astimezone():%Y-%m-%d %H:%M} catalog update failed: {type(e).__name__}: {e}")
    finally:
        conn.close()


def start_background(data_dir: Path) -> None:
    """Queues background work (lab.py: drafts and tests) when background tests are allowed and the weekly limit has
    room. Nothing starts here: the SessionEnd hook starts the worker, which waits until no session is active."""
    try:
        import lab
        jid = lab.after_digest(data_dir)
        if jid:
            print(f"{datetime.now().astimezone():%Y-%m-%d %H:%M} queued background work ({jid})")
    except Exception as e:  # the digest itself already finished
        print(f"{datetime.now().astimezone():%Y-%m-%d %H:%M} background work not queued: {type(e).__name__}: {e}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", type=Path, default=DEFAULT_ROOT, help=f"transcripts folder (default {DEFAULT_ROOT})")
    ap.add_argument("--data", type=Path, default=default_data_dir(), help="folder for index.sqlite and evidence.sqlite")
    ap.add_argument("--rederive", action="store_true", help="rebuild L2 and L3 from L1 only")
    ap.add_argument("--quiet", action="store_true", help="one line when something changed, nothing otherwise")
    ap.add_argument("--wait", action="store_true", help="if another ingest is running, wait for it, then read what is still new")
    ap.add_argument("--session", help="read only this session's transcripts (the end-of-turn digest, hooks/nudge.py)")
    a = ap.parse_args()
    started = time.monotonic()
    a.data.mkdir(parents=True, exist_ok=True)
    lock = (a.data / ".ingest.lock").open("w")
    try:
        # two sessions ending together: one ingest runs; --wait (a command about to read the store) waits for it
        fcntl.flock(lock, fcntl.LOCK_EX | (0 if a.wait else fcntl.LOCK_NB))
    except BlockingIOError:
        if not a.quiet:
            print("another ingest is running; it will pick up the new lines")
        return
    if a.quiet and not a.rederive:
        t = run(a.root.expanduser(), a.data, quiet=True, session=a.session)
        if t["rolled_up"]:
            print(f"{datetime.now().astimezone():%Y-%m-%d %H:%M} {'session ' + a.session[:8] + ' · ' if a.session else ''}"
                  f"files changed {t['changed']} · new lines "
                  f"{t['lines']:,} · runs {t['runs']} · opportunities {t['opportunities']} ({t['qualifying']} qualify) "
                  f"· {time.monotonic() - started:.1f}s")
        if not a.session:  # the end-of-turn digest stays short; session start and end check the catalog
            update_catalog(a.data)
            start_background(a.data)
        return
    if a.rederive:
        conn = connect(a.data)
        r = rederive(conn)
        conn.close()
        print(f"re-derived {r['events']:,} events from L1 for {r['files']} files")
    else:
        t = run(a.root.expanduser(), a.data, session=a.session)
        print(f"files {t['files']} ({t['changed']} changed, {t['gone']} newly gone) · new lines {t['lines']:,} "
              f"· records kept {t['records']:,} · events {t['events']:,}")
    if not a.rederive and not t["rolled_up"]:
        print("nothing new since the last run; L4 to L6 are current")
    elif not a.rederive:
        print(f"rolled up: sessions {t['sessions']} · tasks {t['tasks']} · runs {t['runs']} · workflows {t['workflows']} "
              f"· usual errors per run {t['usual_errors']:g} · opportunities {t['opportunities']} "
              f"({t['qualifying']} qualify)")
    conn = connect(a.data)
    counts = {name: conn.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
              for name in ("source_file", "ev.record", "event", "turn", "session", "run", "workflow", "opportunity")}
    conn.close()
    sizes = {f: (a.data / f).stat().st_size for f in ("index.sqlite", "evidence.sqlite") if (a.data / f).exists()}
    print("rows: " + " · ".join(f"{k} {v:,}" for k, v in counts.items()))
    print("size: " + " · ".join(f"{k} {v / 1e6:.1f} MB" for k, v in sizes.items())
          + f" · {time.monotonic() - started:.1f}s · data in {a.data}")


if __name__ == "__main__":
    try:
        main()
    except NewerStore as e:
        sys.exit(f"parkho: {e}")
