"""The chat agent's tools (#27): a small stdio MCP server that the dashboard's chat agent gets, and nothing else.

    python3 chat_tools.py --data DIR

chat.py names it in the agent's --mcp-config as server "dash", so its tools reach the agent as mcp__dash__<name>.

Tools:
    sql     one read-only SELECT over the store's metadata (index.sqlite): only the tables in TABLES, never the
            transcript text (evidence.sqlite is never opened), never a write.
    figure  shows one figure under the answer (#28): bar, line, table or number. figure_spec checks the spec and
            the agent gets the reason when it is refused; chat.py sends the checked spec to the page as a
            {"type": "figure"} event. The agent never sends HTML or SVG: the page draws the spec itself.

To add a tool (#30 fixes): put `name: (description, input schema, fn(args) -> str)` in TOOLS and its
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
TABLES = ("session", "run", "task", "turn", "event", "workflow", "workflow_run", "opportunity", "fix_forecast",
          "decision")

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


FIGURE_TYPES = ("bar", "line", "table", "number")
UNITS = ("usd", "count", "seconds", "percent", "tokens")
MAX_FIGURES = 4             # per answer: one chat_tools process serves one question
MAX_BARS, MAX_POINTS, MAX_ROWS, MAX_COLUMNS = 8, 120, 20, 6
_shown = [0]


def _text(v, what: str, most: int = 60) -> str:
    if not isinstance(v, str) or not v.strip():
        raise ToolError(f"{what} must be a non-empty string")
    if len(v) > most:
        raise ToolError(f"{what} is longer than {most} characters; shorten it")
    return v.strip()


def _number(v, what: str) -> int | float:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or v in (float("inf"), float("-inf")):
        raise ToolError(f"{what} must be a number (got {json.dumps(v)})")
    return v


def _unit(v, what: str = "unit") -> str:
    if v not in UNITS:
        raise ToolError(f"{what} must be one of {', '.join(UNITS)} (got {json.dumps(v)})")
    return v


def _list(v, what: str, least: int, most: int) -> list:
    if not isinstance(v, list) or len(v) < least:
        raise ToolError(f"{what} must be a list of at least {least}")
    if len(v) > most:
        raise ToolError(f"{what} has {len(v)} items; at most {most}: keep the top ones and fold the rest into "
                        "one \"Other\" item, or aggregate")
    return v


def figure_spec(args: dict) -> dict:
    """A figure spec the page can draw, rebuilt from only the fields it knows; ToolError says what is wrong.

        bar     {"type": "bar", "title", "unit", "bars": [{"label", "value"}, ...]}          1-8 bars
        line    {"type": "line", "title", "unit", "points": [{"x", "y"}, ...]}              2-120 points, x a
                                                                                            YYYY-MM-DD day or a label
        table   {"type": "table", "title", "columns": [{"label", "unit"?}, ...], "rows": [[cell, ...], ...]}
                                                                                            1-6 columns, 0-20 rows
        number  {"type": "number", "label", "value", "unit", "note"?}                       one headline figure
    Units: usd (estimated cost), count, seconds, percent (0-100), tokens; a table column with no unit is text."""
    if not isinstance(args, dict):
        raise ToolError("send the figure as an object")
    kind = args.get("type")
    if kind not in FIGURE_TYPES:
        raise ToolError(f"type must be one of {', '.join(FIGURE_TYPES)} (got {json.dumps(kind)})")
    if kind == "number":
        out = {"type": kind, "label": _text(args.get("label"), "label"), "value": _number(args.get("value"), "value"),
               "unit": _unit(args.get("unit"))}
        if args.get("note") is not None:
            out["note"] = _text(args.get("note"), "note", 120)
        return out
    out = {"type": kind, "title": _text(args.get("title"), "title", 80)}
    if kind == "bar":
        out["unit"] = _unit(args.get("unit"))
        bars = _list(args.get("bars"), "bars", 1, MAX_BARS)
        out["bars"] = [{"label": _text((b or {}).get("label") if isinstance(b, dict) else None, f"bars[{i}].label"),
                        "value": _number(b.get("value"), f"bars[{i}].value")} for i, b in enumerate(bars)]
        if any(b["value"] < 0 for b in out["bars"]):
            raise ToolError("bar values must be 0 or more; use a table for signed values")
    elif kind == "line":
        out["unit"] = _unit(args.get("unit"))
        points = _list(args.get("points"), "points", 2, MAX_POINTS)
        out["points"] = [{"x": _text(p.get("x") if isinstance(p, dict) else None, f"points[{i}].x", 40),
                          "y": _number(p.get("y"), f"points[{i}].y")} for i, p in enumerate(points)]
    else:
        columns = _list(args.get("columns"), "columns", 1, MAX_COLUMNS)
        out["columns"] = []
        for i, c in enumerate(columns):
            col = {"label": _text(c.get("label") if isinstance(c, dict) else None, f"columns[{i}].label", 40)}
            if c.get("unit") is not None:
                col["unit"] = _unit(c.get("unit"), f"columns[{i}].unit")
            out["columns"].append(col)
        rows = _list(args.get("rows"), "rows", 0, MAX_ROWS)
        out["rows"] = []
        for r, row in enumerate(rows):
            if not isinstance(row, list) or len(row) != len(columns):
                raise ToolError(f"rows[{r}] must be a list of {len(columns)} cells, one per column")
            cells = []
            for c, (v, col) in enumerate(zip(row, out["columns"])):
                where = f"rows[{r}][{c}] ({col['label']})"
                if v is None:
                    cells.append(None)
                elif "unit" in col:
                    cells.append(_number(v, where))
                elif isinstance(v, bool) or not isinstance(v, (str, int, float)):
                    raise ToolError(f"{where} must be text, a number or null")
                elif isinstance(v, str) and len(v) > 120:
                    raise ToolError(f"{where} is longer than 120 characters; shorten it")
                else:
                    cells.append(v if isinstance(v, str) else _number(v, where))
            out["rows"].append(cells)
    return out


def tool_figure(args: dict) -> str:
    figure_spec(args)
    if _shown[0] >= MAX_FIGURES:
        raise ToolError(f"at most {MAX_FIGURES} figures per answer; this one was not shown")
    _shown[0] += 1
    return "Shown to the user below your text. Do not repeat its numbers in a list; say what it shows in a sentence."


TOOLS = {
    "sql":("Run one read-only SQLite SELECT over the Parkho store and get tab-separated rows (at most "
            f"{ROWS}). Tables: {', '.join(TABLES)}. Costs are at API prices: call them estimated.",
            {"type": "object", "properties": {"query": {"type": "string", "description": "one SELECT or WITH … SELECT"}},
             "required": ["query"]},
            tool_sql),
    "figure": ("Show the user one figure under your text, drawn by the dashboard in its own style. Types: bar "
               f"(compare up to {MAX_BARS} categories: title, unit, bars [{{label, value}}], largest first), line (a "
               f"value over time: title, unit, points [{{x: 'YYYY-MM-DD', y}}], 2 to {MAX_POINTS}, oldest first), "
               f"table (title, columns [{{label, unit?}}] up to {MAX_COLUMNS}, rows [[cell, ...]] up to {MAX_ROWS}), "
               "number (one headline figure: label, value, unit, note?). Units: " + ", ".join(UNITS)
               + "; usd is an estimated cost at API prices, percent is 0-100. Every number must come from the sql "
               f"tool. At most {MAX_FIGURES} figures per answer.",
               {"type": "object",
                "properties": {
                    "type": {"type": "string", "enum": list(FIGURE_TYPES)},
                    "title": {"type": "string", "description": "bar, line, table: what it shows, e.g. 'Estimated cost "
                                                               "by workflow, last 7 days'"},
                    "unit": {"type": "string", "enum": list(UNITS), "description": "bar, line, number"},
                    "bars": {"type": "array", "items": {"type": "object", "properties": {
                        "label": {"type": "string"}, "value": {"type": "number"}}, "required": ["label", "value"]}},
                    "points": {"type": "array", "items": {"type": "object", "properties": {
                        "x": {"type": "string"}, "y": {"type": "number"}}, "required": ["x", "y"]}},
                    "columns": {"type": "array", "items": {"type": "object", "properties": {
                        "label": {"type": "string"}, "unit": {"type": "string", "enum": list(UNITS)}},
                        "required": ["label"]}},
                    "rows": {"type": "array", "items": {"type": "array"}},
                    "label": {"type": "string", "description": "number: what the figure is"},
                    "value": {"type": "number", "description": "number: the figure"},
                    "note": {"type": "string", "description": "number: optional context, e.g. 'last 7 days'"}},
                "required": ["type"]},
               tool_figure),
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
