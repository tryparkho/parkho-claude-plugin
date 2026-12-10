"""The chat agent's tools (#27): a small stdio MCP server that the dashboard's chat agent gets, and nothing else.

    python3 chat_tools.py --data DIR

chat.py names it in the agent's --mcp-config as server "dash", so its tools reach the agent as mcp__dash__<name>.

Tools:
    sql     one read-only SELECT over the store's metadata (index.sqlite): only the tables in TABLES, never the
            transcript text (evidence.sqlite is never opened), never a write.
    fixes   the fixes Parkho already found and would offer (offers.offerable, the session-start offer's choice), one
            JSON row each in the band's words: id (what /parkho:apply-fix takes), title, saving, command (#30).
    recommend  the answer's Recommendation: a fix from `fixes` by its id (an id it never found is refused), or
            general advice, labelled as such; chat.py shows it as a "recommendation" event (#30).

To add a tool (#28 figure): put `name: (description, input schema, fn(args) -> str)` in TOOLS and its
name in chat.TOOLS. Raise ToolError with a one-line reason the agent can act on; it reaches the agent as an error
result, and the dashboard's stream shows it as {"type": "tool", "ok": false, "error": reason}.

Standard library only. Python 3.9 or newer.
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import hook_io  # noqa: E402

NAME, VERSION = "parkho-dashboard-chat", "1"
PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
ROWS = 200                  # at most this many rows back from one query
SQL_TIMEOUT_S = 10          # a query still running after this is stopped

# The tables the agent may read: the store's metadata, written by code. Text-like tables (error and command
# templates, lessons) and the evidence store are left out on purpose.
TABLES = ("session", "session_work_type", "run", "task", "turn", "event", "workflow", "workflow_run", "opportunity",
          "fix_forecast", "decision")

DATA = [hook_io.default_data_dir()]


class ToolError(Exception):
    pass


def _authorizer(action, arg1, arg2, db, trigger):
    """Only reads of the allowed tables, and plain functions; everything else (writes, ATTACH, PRAGMA, other tables,
    load_extension) is refused by SQLite before the query runs."""
    if action == sqlite3.SQLITE_SELECT or action == getattr(sqlite3, "SQLITE_RECURSIVE", -1):
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_READ:
        # arg1 is the table; CTE and subquery columns come with no table; json_each/json_tree read JSON columns
        return sqlite3.SQLITE_OK if (not arg1 or arg1 in TABLES or arg1 in ("json_each", "json_tree")) \
            and db in (None, "main") else sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_FUNCTION:
        return sqlite3.SQLITE_DENY if (arg2 or "").lower() in ("load_extension", "readfile", "writefile") \
            else sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def tool_sql(args: dict) -> str:
    q = str(args.get("query", "")).strip().rstrip(";").strip()
    if not re.match(r"(?is)^(select|with)\b", q):
        raise ToolError("only one SELECT (or WITH … SELECT) is allowed: this tool reads, it never writes")
    conn = hook_io.open_store(DATA[0])
    if conn is None:
        raise ToolError("there is no store yet: no Claude Code sessions have been read")
    conn.row_factory = None
    conn.set_authorizer(_authorizer)
    deadline = time.monotonic() + SQL_TIMEOUT_S
    conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10000)
    try:
        cur = conn.execute(q)
        cols = [d[0] for d in cur.description or []]
        rows = cur.fetchmany(ROWS + 1)
    except sqlite3.Warning:
        raise ToolError("send one statement only") from None
    except sqlite3.DatabaseError as e:
        if "not authorized" in str(e) or "prohibited" in str(e):
            raise ToolError("refused: this tool reads only the tables " + ", ".join(TABLES)
                            + " (no transcript text, no writes)") from None
        if "interrupted" in str(e):
            raise ToolError(f"the query ran over {SQL_TIMEOUT_S} s; narrow it") from None
        raise ToolError(f"sqlite: {e}") from None
    finally:
        conn.close()
    cell = lambda v: f"<blob {len(v)} bytes>" if isinstance(v, (bytes, bytearray)) else "" if v is None else str(v)  # noqa: E731
    lines = ["\t".join(cols)] + ["\t".join(cell(v) for v in r) for r in rows[:ROWS]]
    if len(rows) > ROWS:
        lines.append(f"…[more than {ROWS} rows; add LIMIT or aggregate]")
    return "\n".join(lines)


def _fix_rows(conn) -> list[dict]:
    """Each fix Parkho found and would offer (offers.offerable), in the band's words: id (the short id
    /parkho:apply-fix takes), title, what code saw, the fix, its repository and workflow, the saving (the band's
    You'd gain tile), the command, and whether it was tested."""
    import offers
    import units
    unit = units.cost_unit(conn)
    out = []
    for r in offers.offerable(conn):
        key = r["opportunity_key"]
        ref, ready, test = offers.ref_of(conn, key), offers.ready_row(r), offers.test_of(conn, key)
        p = offers.card_parts(dict(r), r, test, ref, ready, unit)
        gain = next((b for b in p["boxes"] if b["label"] == "You'd gain"), None)
        out.append({"id": ref, "title": p["plain"], "saw": p["title"], "fix": r["fix"],
                    "repo": p["repo"], "workflow": r["workflow_key"],
                    "saving": " · ".join(x for x in (f"{gain['value']} {gain['unit']}", gain["more"]) if x)
                    if gain else None,
                    "command": f"/{p['command']} {ref}", "tested": p["badge"]})
    return out


def _open() -> sqlite3.Connection:
    conn = hook_io.open_store(DATA[0])
    if conn is None:
        raise ToolError("there is no store yet: no Claude Code sessions have been read")
    return conn


def tool_fixes(args: dict) -> str:
    conn = _open()
    try:
        rows = _fix_rows(conn)
    finally:
        conn.close()
    if not rows:
        return "No fixes found yet: Parkho has no open fix with something to gain. Any advice is general advice."
    return "\n".join(json.dumps(r, ensure_ascii=False) for r in rows)


FROM_FIX = "From a fix Parkho found"
GENERAL = "General advice: not from a fix Parkho found"


def tool_recommend(args: dict) -> str:
    """The answer's Recommendation, as JSON the dashboard shows at the end of the answer (chat.page_events turns it
    into a "recommendation" event): with `fix`, that fix's row from `fixes`, so its title, saving and command are
    Parkho's own words; without, general advice, labelled as such."""
    text = " ".join(str(args.get("text") or "").split())
    if not text:
        raise ToolError("give the recommendation's text: one or two sentences")
    ref = str(args.get("fix") or "").strip()
    fix = None
    if ref:
        conn = _open()
        try:
            rows = _fix_rows(conn)
        finally:
            conn.close()
        fix = next((r for r in rows if r["id"] == ref), None)
        if fix is None:
            raise ToolError(f"{ref!r} is not the id of a fix Parkho found: take an id from the fixes tool, or leave "
                            "fix out to give general advice")
        fix = {k: fix[k] for k in ("id", "title", "saving", "command", "repo", "workflow", "tested")}
    return json.dumps({"kind": "fix" if fix else "general", "label": FROM_FIX if fix else GENERAL, "text": text,
                       "fix": fix}, ensure_ascii=False)


TOOLS = {
    "sql": ("Run one read-only SQLite SELECT over the Parkho store and get tab-separated rows (at most "
            f"{ROWS}). Tables: {', '.join(TABLES)}. Costs are at API prices: call them estimated.",
            {"type": "object", "properties": {"query": {"type": "string", "description": "one SELECT or WITH … SELECT"}},
             "required": ["query"]},
            tool_sql),
    "fixes": ("The fixes Parkho already found for the user (from its opportunities and workflows), best first, one "
              "JSON object per line: id (what /parkho:apply-fix takes), title, saw (what code saw), fix, repo, "
              "workflow, saving (the estimated monthly gain, already in words), command, tested. Read this before "
              "recommending anything.",
              {"type": "object", "properties": {}},
              tool_fixes),
    "recommend": ("End an answer with a Recommendation, shown under your text as its own block. Give `fix`, a fix's "
                  "id from the fixes tool, when the advice is that fix: the block then shows the fix, its estimated "
                  "saving and its /parkho:apply-fix command, so do not repeat them in your text. Leave `fix` out only "
                  "when no fix Parkho found matches: the block is then labelled general advice. Call it at most once, "
                  "last.",
                  {"type": "object", "properties": {
                      "text": {"type": "string", "description": "the recommendation, one or two sentences"},
                      "fix": {"type": "string", "description": "the id of a fix from the fixes tool, if it is one"}},
                   "required": ["text"]},
                  tool_recommend),
}


def handle(msg: dict) -> dict | None:
    method, mid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if mid is None:
        return None  # a notification
    ok = lambda result: {"jsonrpc": "2.0", "id": mid, "result": result}  # noqa: E731
    err = lambda code, text: {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": text}}  # noqa: E731
    if method == "initialize":
        wanted = params.get("protocolVersion")
        return ok({"protocolVersion": wanted if wanted in PROTOCOLS else PROTOCOLS[0],
                   "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": {"name": NAME, "version": VERSION}})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": [{"name": n, "description": d, "inputSchema": s,
                              "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}}
                             for n, (d, s, _) in TOOLS.items()]})
    if method == "tools/call":
        name = params.get("name")
        if name not in TOOLS:
            return err(-32602, f"unknown tool {name!r}")
        try:
            text, is_error = TOOLS[name][2](params.get("arguments") or {}), False
        except ToolError as e:
            text, is_error = str(e), True
        except Exception as e:  # a bug must not take the server down
            text, is_error = f"{type(e).__name__}: {e}", True
        return ok({"content": [{"type": "text", "text": text}], "isError": is_error})
    return err(-32601, f"method not found: {method}")


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--data", type=Path, default=hook_io.default_data_dir())
    DATA[0] = ap.parse_args(argv).data
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            reply = [r for r in map(handle, msg) if r] if isinstance(msg, list) else handle(msg)
        if reply:
            sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
