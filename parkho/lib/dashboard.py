"""The dashboard (/parkho:dashboard): a local web page over the transcript store, with the chat pane beside it.

    python3 dashboard.py [--data DIR] [--port 0] [--no-browser] [--idle-exit SECONDS]

Serves the page from ../web and a JSON API, on 127.0.0.1 only: nothing leaves the machine. Its first stdout line is
{"url": ..., "pid": ...}. The store is opened read-only for each request (hook_io.open_store), so a refresh or an
upgrade by another process is picked up at once. This server never writes it itself: POST /api/refresh runs
ingest.py, the store's one writer.

API (every answer is JSON):
    GET /api/health                 {"ok": true}; the page calls it now and then, so the idle timer does not run out
    GET /api/freshness              {"updated": UTC ISO or null, "changed": UTC ISO or null}: when the store last
                                    read every transcript, and when that last brought something new (the page
                                    reloads its figures only when "changed" moves)
    POST /api/refresh               reads new transcript lines into the store (the one writer is ingest.py, under its
                                    lock; one refresh at a time), then answers as /api/freshness. The page calls it on
                                    open, every 5 minutes and on a click of "Updated Xm ago"
    GET /api/sessions               one row per Session started in a date range (local dates, both ends included)
        from, to    YYYY-MM-DD; default: the last 30 days up to today
        repo        a repo (git root) to keep; repeat it for several (any of them). Every FILTERS entry works so.
        work_type   code_change | testing | documentation | code_review | question | other (repeatable)
        model       a model id: keeps Sessions with an API request on it, its own or a subagent's
        sort        started | title | cost | tokens | active   (default started)
        order       desc | asc                         (default desc)
        offset, limit                                  (default 0, 50; limit at most 200)
      -> {"from", "to", "total", "offset", "next_offset" (null at the end), "sessions": [row, ...]}
      row: session_id, title, started, ended (UTC ISO), active_s, repo, cost_usd (the priced part, at API prices),
           partly_unpriced (bool), unpriced_tokens, tokens {input, cache_write, cache_read, output, total},
           prs [{repo, number, url}], entrypoint (where it ran: cli, claude-desktop, sdk-ts, sdk-py, ... or null),
           models [{model, cost_usd, tokens, unpriced_tokens}] costliest first; their costs add up to cost_usd,
           work_types (one or two, main first; rules in work_type.py)
    GET /api/daily                  the chart: one value per local day of the range, by each Session's start day
        from, to, repo              as /api/sessions, so the total is the sum of the table's rows
        metric      sessions | cost | active   (default sessions)
      -> {"from", "to", "metric", "total", "days": [{"day": "YYYY-MM-DD", "value"}, ...]} (every day, 0 when none)
    GET /api/filters                the filter menu: {"first_day" (null with no Session), "repo": [{value, label,
                                    sessions}, ...] most sessions first, "model": the same for models, "work_type":
                                    [{value, label, sessions}, ...] in a fixed order, only types some Session has}

The chat pane (chat.py). POSTs send JSON, and only from this server's own page:
    GET  /api/chat                  the current chat: {"chat_id", "busy", "messages": [{"role": "user", "text"},
                                    {"role": "assistant", "text", "seconds", "tools": [...], "error"?}, ...]}
    POST /api/chat {"question", "context"?}
                                    answers it in the current chat; the reply streams as JSON lines
                                    (application/x-ndjson; chat.py lists the event types), "done" last.
                                    409 while another question runs. context (#29): {"filters": the page's
                                    Filters.query(), "session": a session_id}, both optional, {} = all history;
                                    checked here (chat_context) and given to the agent as WHERE conditions; 400 if
                                    it does not check out
    POST /api/chat/new              New chat: forgets the current one; -> the new, empty chat

A Session's cost and tokens are the sums over its Runs (the run table), as everywhere else in Parkho. Its active
time is the store's active_s: the sum over its turns of the gaps between records, a gap over 5 minutes counting as
5 minutes (turns.IDLE_GAP_S); the time between turns, waiting for you, is not in it.

Standard library only. Python 3.9 or newer.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))

import chat  # noqa: E402
import hook_io  # noqa: E402
import units  # noqa: E402
import work_type  # noqa: E402

HOST = "127.0.0.1"
WEB = Path(__file__).resolve().parent.parent / "web"
STATIC = {"/": ("index.html", "text/html; charset=utf-8"),
          "/style.css": ("style.css", "text/css; charset=utf-8"),
          "/sessions.js": ("sessions.js", "text/javascript; charset=utf-8"),
          "/filters.js": ("filters.js", "text/javascript; charset=utf-8"),
          "/overview.js": ("overview.js", "text/javascript; charset=utf-8"),
          "/figures.js": ("figures.js", "text/javascript; charset=utf-8"),
          "/chat.js": ("chat.js", "text/javascript; charset=utf-8"),
          "/freshness.js": ("freshness.js", "text/javascript; charset=utf-8")}
DEFAULT_DAYS = 30
PAGE, MAX_PAGE = 50, 200
IDLE_EXIT_S = 3600          # with no request for this long (the page closed), the server stops

SORTS = {"started": "s.start_ts", "title": "lower(coalesce(s.title, ''))", "cost": "cost_usd", "tokens": "tokens_total",
         "active": "active_s"}


class BadRequest(Exception):
    pass


def _day(value: str | None, default: date) -> date:
    if not value:
        return default
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise BadRequest(f"not a date (YYYY-MM-DD): {value!r}") from None


def _int(value: str | None, default: int, low: int, high: int) -> int:
    if value in (None, ""):
        return default
    try:
        n = int(value)
    except ValueError:
        raise BadRequest(f"not a number: {value!r}") from None
    return max(low, min(high, n))


def date_range(q: dict) -> tuple[date, date]:
    """The query's from/to as local dates; by default the last DEFAULT_DAYS days up to today."""
    today = date.today()
    end = _day(q.get("to"), today)
    start = _day(q.get("from"), end - timedelta(days=DEFAULT_DAYS - 1))
    if start > end:
        raise BadRequest("from is after to")
    return start, end


# A session's API requests (its own and its subagents'), each once, that name a real model ("<synthetic>" does not)
MODEL_REQUESTS = "e.kind = 'usage' AND e.copied_from IS NULL AND e.model IS NOT NULL AND e.model NOT LIKE '<%'"


def _model_options(conn) -> list[dict]:
    rows = conn.execute(f"""SELECT e.model, count(DISTINCT e.session_id) AS n FROM event e
                            JOIN session s ON s.session_id = e.session_id
                            WHERE s.turns > 0 AND {MODEL_REQUESTS} GROUP BY e.model ORDER BY n DESC, e.model""")
    return [{"value": r["model"], "label": r["model"], "sessions": r["n"]} for r in rows]


def _repo_options(conn) -> list[dict]:
    rows = conn.execute("""SELECT s.repo, count(*) AS n FROM session s WHERE s.turns > 0 AND s.repo IS NOT NULL
                           GROUP BY s.repo ORDER BY n DESC, s.repo""").fetchall()
    return [{"value": r["repo"], "label": Path(r["repo"]).name or r["repo"], "sessions": r["n"]} for r in rows]


# The filter button's filters. Each: query parameter -> (SQL over `session s` with {marks} for the chosen values,
# options for the menu). A parameter may repeat (repo=a&repo=b): a Session passes if it matches any value. To add a
# filter, add an entry here: /api/sessions, /api/daily and /api/filters pick it up.
def _work_type_options(conn) -> list[dict]:
    if not _has_work_types(conn):
        return []
    n = dict(conn.execute("""SELECT w.work_type, count(*) FROM session_work_type w
                             JOIN session s ON s.session_id = w.session_id WHERE s.turns > 0
                             GROUP BY w.work_type""").fetchall())
    return [{"value": t, "label": work_type.LABELS[t], "sessions": n[t]} for t in work_type.ORDER if n.get(t)]


FILTERS = {"repo": ("s.repo IN ({marks})", _repo_options),
           "model": (f"s.session_id IN (SELECT e.session_id FROM event e WHERE {MODEL_REQUESTS} "
                     "AND e.model IN ({marks}))", _model_options),
           "work_type": ("s.session_id IN (SELECT session_id FROM session_work_type WHERE work_type IN ({marks}))",
                         _work_type_options)}


def session_filter(q: dict) -> tuple[str, tuple, date, date]:
    """The WHERE clause (over `session s`) shared by the table and the chart: Sessions with turns, started in the
    range, passing every filter given. Returns (sql, params, from, to)."""
    start, end = date_range(q)
    sql, params = ["s.turns > 0 AND date(s.start_ts, 'localtime') BETWEEN ? AND ?"], [start.isoformat(),
                                                                                       end.isoformat()]
    for name, (template, _) in FILTERS.items():
        values = q.get(name)
        if isinstance(values, str):
            values = [values]
        values = [v for v in values or [] if v]
        if values:
            sql.append("(" + template.format(marks=", ".join("?" * len(values))) + ")")
            params += values
    return " AND ".join(sql), tuple(params), start, end


def filters(conn, q: dict) -> dict:
    """GET /api/filters: the filter menu's choices (each filter's options) and the first day with a Session (the
    start of "All time")."""
    first = conn.execute("SELECT min(date(start_ts, 'localtime')) FROM session WHERE turns > 0").fetchone()[0]
    return {"first_day": first, **{name: options(conn) for name, (_, options) in FILTERS.items()}}


# GET /api/daily metrics: SQL for one Session's value, summed per day. Cost is the Session's Runs' priced cost.
METRICS = {"sessions": "1",
           "cost": "(SELECT coalesce(sum(r.cost_usd), 0) FROM run r WHERE r.session_id = s.session_id)",
           "active": "coalesce(s.active_s, 0)"}


def daily(conn, q: dict) -> dict:
    """GET /api/daily: one value per local day of the range (days with nothing are 0), by each Session's start day,
    so the total is the sum of the table's rows for the same range and filters."""
    metric = q.get("metric") or "sessions"
    if metric not in METRICS:
        raise BadRequest(f"metric must be one of {', '.join(METRICS)}")
    where, params, start, end = session_filter(q)
    got = {r[0]: r[1] for r in conn.execute(f"""
        SELECT date(s.start_ts, 'localtime') AS day, sum({METRICS[metric]}) FROM session s
        WHERE {where} GROUP BY day""", params)}
    days, d = [], start
    while d <= end:
        v = got.get(d.isoformat(), 0)
        days.append({"day": d.isoformat(), "value": round(v, 6) if metric == "cost" else v})
        d += timedelta(days=1)
    total = sum(got.values())
    return {"from": start.isoformat(), "to": end.isoformat(), "metric": metric,
            "total": round(total, 6) if metric == "cost" else total, "days": days}


def sessions(conn, q: dict) -> dict:
    """GET /api/sessions: one row per Session started in the range, sorted and paged."""
    where, params, start, end = session_filter(q)
    sort = q.get("sort") or "started"
    if sort not in SORTS:
        raise BadRequest(f"sort must be one of {', '.join(SORTS)}")
    order = (q.get("order") or "desc").lower()
    if order not in ("asc", "desc"):
        raise BadRequest("order must be asc or desc")
    offset = _int(q.get("offset"), 0, 0, 10**9)
    limit = _int(q.get("limit"), PAGE, 1, MAX_PAGE)
    total = conn.execute(f"SELECT count(*) FROM session s WHERE {where}", params).fetchone()[0]
    rows = conn.execute(f"""
        SELECT s.session_id, s.title, s.start_ts, s.end_ts, s.repo, s.entrypoint,
               coalesce(s.active_s, 0) AS active_s,
               coalesce(sum(r.cost_usd), 0) AS cost_usd, coalesce(sum(r.unpriced_tokens), 0) AS unpriced_tokens,
               coalesce(sum(r.tokens_input), 0) AS t_in, coalesce(sum(r.tokens_cache_write), 0) AS t_cw,
               coalesce(sum(r.tokens_cache_read), 0) AS t_cr, coalesce(sum(r.tokens_output), 0) AS t_out,
               coalesce(sum(r.tokens_input + r.tokens_cache_write + r.tokens_cache_read + r.tokens_output), 0)
                 AS tokens_total
        FROM session s LEFT JOIN run r ON r.session_id = s.session_id
        WHERE {where}
        GROUP BY s.session_id
        ORDER BY {SORTS[sort]} {order}, s.start_ts {order}, s.session_id {order}
        LIMIT ? OFFSET ?""", (*params, limit, offset)).fetchall()
    out = [{"session_id": r["session_id"], "title": r["title"], "started": r["start_ts"], "ended": r["end_ts"],
            "active_s": r["active_s"], "repo": r["repo"], "entrypoint": r["entrypoint"],
            "cost_usd": round(r["cost_usd"], 6), "partly_unpriced": r["unpriced_tokens"] > 0,
            "unpriced_tokens": r["unpriced_tokens"],
            "tokens": {"input": r["t_in"], "cache_write": r["t_cw"], "cache_read": r["t_cr"], "output": r["t_out"],
                       "total": r["tokens_total"]}} for r in rows]
    prs = pull_requests(conn, [r["session_id"] for r in out])
    types = work_types(conn, [r["session_id"] for r in out])
    models = session_models(conn, [r["session_id"] for r in out])
    for r in out:
        r["prs"] = prs.get(r["session_id"], [])
        r["models"] = models.get(r["session_id"], [])
        r["work_types"] = types.get(r["session_id"], [])
    nxt = offset + len(out)
    return {"from": start.isoformat(), "to": end.isoformat(), "total": total, "offset": offset,
            "next_offset": nxt if nxt < total else None, "sessions": out}


def pull_requests(conn, session_ids: list[str]) -> dict[str, list[dict]]:
    """The pull requests each session opened (its own and its subagents' `gh pr create`), oldest first: repo,
    number and link. A store from before #24 (schema < 20) has none until it is refreshed."""
    if not session_ids or "pr_number" not in {c[1] for c in conn.execute("PRAGMA table_info(event)")}:
        return {}
    marks = ",".join("?" * len(session_ids))
    out: dict[str, list[dict]] = {}
    for r in conn.execute(f"""
            SELECT session_id, pr_repo, pr_number, min(ts) AS first FROM event
            WHERE session_id IN ({marks}) AND pr_number IS NOT NULL AND copied_from IS NULL
            GROUP BY session_id, pr_repo, pr_number ORDER BY first, pr_number""", session_ids):
        out.setdefault(r["session_id"], []).append({
            "repo": r["pr_repo"], "number": r["pr_number"],
            "url": f"https://github.com/{r['pr_repo']}/pull/{r['pr_number']}"})
    return out


def _has_work_types(conn) -> bool:
    """A store from before #25 (schema < 21) has no work types until it is refreshed."""
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'session_work_type'")
                .fetchone())


def work_types(conn, session_ids: list[str]) -> dict[str, list[str]]:
    """Each session's work types (the table session_work_type; rules in work_type.py), main type first."""
    if not session_ids or not _has_work_types(conn):
        return {}
    out: dict[str, list[str]] = {}
    for r in conn.execute(f"""SELECT session_id, work_type FROM session_work_type
                              WHERE session_id IN ({",".join("?" * len(session_ids))}) ORDER BY session_id, rank""",
                          session_ids):
        out.setdefault(r["session_id"], []).append(r["work_type"])
    return out


def _literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _inline(sql: str, params: tuple) -> str:
    """The clause with its ? marks replaced by SQL string literals, for the agent to paste into its queries."""
    values = iter(params)
    return re.sub(r"\?", lambda _: _literal(str(next(values))), sql)


ISO_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")


def chat_context(conn, context) -> str | None:
    """POST /api/chat's `context` -> the text put before the question for the agent; None when the page sent none.
    Every part is checked first, and what reaches the agent is built here, never copied from the page:
        {"filters": Filters.query() (from, to and any FILTERS name with its chosen values),
         "session": a session_id picked from the table}
    Both are optional; {} (the chip removed) means all history. Each part becomes a line with a WHERE condition over
    `session s`. Raises BadRequest for anything it cannot check."""
    if context is None:
        return None
    if not isinstance(context, dict) or set(context) - {"filters", "session"}:
        raise BadRequest("context must be an object with filters and/or session")
    lines = []
    picked = context.get("filters")
    if picked is not None:
        if not isinstance(picked, dict):
            raise BadRequest("context filters must be an object")
        unknown = set(picked) - {"from", "to"} - set(FILTERS)
        if unknown:
            raise BadRequest(f"unknown filter: {', '.join(sorted(unknown))}")
        for end in ("from", "to"):
            if not isinstance(picked.get(end), str) or not ISO_DAY.fullmatch(picked[end]):
                raise BadRequest(f"context {end} must be a date (YYYY-MM-DD)")
        q: dict = {"from": picked["from"], "to": picked["to"]}
        start, stop = date_range(q)
        words = [f"Sessions started {start.isoformat()} to {stop.isoformat()} (local dates)"]
        for name, (_, options) in FILTERS.items():
            values = picked.get(name)
            if values is None:
                continue
            if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
                raise BadRequest(f"context {name} must be a list of values")
            labels = {o["value"]: o["label"] for o in options(conn)}
            for v in values:
                if v not in labels:
                    raise BadRequest(f"unknown {name}: {v}")
            if values:
                q[name] = values
                words.append(f"{name}: " + ", ".join(" ".join(labels[v].split()) for v in values))
        where, params, _, _ = session_filter(q)
        lines.append(f"- Range and filters: {'; '.join(words)}. WHERE {_inline(where, params)}")
    sid = context.get("session")
    if sid is not None:
        if not isinstance(sid, str) or not conn.execute("SELECT 1 FROM session WHERE session_id = ?",
                                                        (sid,)).fetchone():
            raise BadRequest("context session is not a Session in the store")
        lines.append(f"- One Session, picked from the table: {sid}. WHERE s.session_id = {_literal(sid)}")
    if not lines:
        return "Dashboard context: none; the question covers all history."
    return "Dashboard context (set on the dashboard, checked by it; each condition is over `session s`):\n" + "\n".join(lines)


def session_models(conn, session_ids: list[str]) -> dict[str, list[dict]]:
    """Every model each session's API requests used (its own and its subagents'), costliest first, with the cost
    at API prices, the tokens, and the tokens no price covers. Only the requests of its Runs count, as for the
    session's cost, so the models' costs add up to it."""
    if not session_ids:
        return {}
    marks = ",".join("?" * len(session_ids))
    prices = units.load_prices()
    got: dict[str, dict[str, dict]] = {}
    for e in conn.execute(f"""
            SELECT e.session_id, e.model, e.usage_mode, e.tokens_input, e.tokens_cache_write_5m,
                   e.tokens_cache_write_1h, e.tokens_cache_read, e.tokens_out
            FROM event e JOIN run_turn rt ON rt.file_key = e.file_key AND rt.seq = e.turn_seq
            WHERE e.session_id IN ({marks}) AND {MODEL_REQUESTS}""", session_ids):
        split = {"input": e["tokens_input"] or 0, "cache_write_5m": e["tokens_cache_write_5m"] or 0,
                 "cache_write_1h": e["tokens_cache_write_1h"] or 0, "cache_read": e["tokens_cache_read"] or 0,
                 "output": e["tokens_out"] or 0}
        n = sum(split.values())
        m = got.setdefault(e["session_id"], {}).setdefault(
            e["model"], {"model": e["model"], "cost_usd": 0.0, "tokens": 0, "unpriced_tokens": 0})
        m["tokens"] += n
        dollars = units.request_cost(e["model"], split, e["usage_mode"], prices) if n else 0.0
        if dollars is None:
            m["unpriced_tokens"] += n
        else:
            m["cost_usd"] += dollars
    out = {}
    for sid, by_model in got.items():
        for m in by_model.values():
            m["cost_usd"] = round(m["cost_usd"], 6)
        out[sid] = sorted(by_model.values(), key=lambda m: (-m["cost_usd"], -m["tokens"], m["model"]))
    return out


def freshness(data: Path) -> dict:
    """GET /api/freshness: when the store last read every transcript (a hook's digest or a refresh), and when a read
    last changed what the store holds (rolled it up); UTC ISO, null before the first."""
    conn = hook_io.open_store(data)
    if conn is None:
        return {"updated": None, "changed": None}
    try:
        meta = dict(conn.execute("SELECT key, value FROM meta WHERE key IN ('read_at', 'changed_at')").fetchall())
    finally:
        conn.close()
    return {"updated": meta.get("read_at"), "changed": meta.get("changed_at")}


API = {"/api/sessions": sessions, "/api/daily": daily, "/api/filters": filters}

REFRESH_TIMEOUT_S = 600
_refresh_lock = threading.Lock()
_refreshes = [0, None]      # refreshes finished by this server, and the last one's error (None: it worked)


def refresh(data: Path) -> None:
    """POST /api/refresh: reads new transcript lines into the store, as /parkho's refresh tool does (ingest.py --wait,
    which holds <data>/.ingest.lock, so it never runs beside a hook's digest). Clicks that arrive while a refresh runs
    wait for that one instead of starting another, and get its outcome (its error when it failed). Page requests are
    not held up: they read the store meanwhile."""
    seen = _refreshes[0]
    with _refresh_lock:
        if _refreshes[0] == seen:   # else one finished while this request waited: it read everything new already
            error = None
            try:
                out = subprocess.run([sys.executable, str(Path(__file__).resolve().parent / "ingest.py"), "--data",
                                      str(data), "--wait"], capture_output=True, text=True,
                                     timeout=REFRESH_TIMEOUT_S, stdin=subprocess.DEVNULL)
                if out.returncode != 0:
                    error = f"refresh failed: {(out.stderr or out.stdout).strip()[-800:]}"
            except (OSError, subprocess.SubprocessError) as e:
                error = f"refresh failed: {e}"
            _refreshes[0], _refreshes[1] = _refreshes[0] + 1, error
        error = _refreshes[1]
    if error:
        raise RuntimeError(error)


class Handler(BaseHTTPRequestHandler):
    server_version = "parkho-dashboard"
    data: Path = hook_io.default_data_dir()
    touched = [time.monotonic()]

    def log_message(self, fmt, *args) -> None:  # quiet: the server's output is its first line only
        pass

    def _send(self, status: int, body: bytes, ctype: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, obj) -> None:
        self._send(status, json.dumps(obj).encode(), "application/json")

    def _local_host(self) -> bool:
        """Only pages on this server may call it: a Host header naming another site (DNS rebinding) is refused."""
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]")
        return host in ("127.0.0.1", "localhost")

    def do_GET(self) -> None:  # noqa: N802
        Handler.touched[0] = time.monotonic()
        if not self._local_host():
            return self._json(403, {"error": "local requests only"})
        url = urlparse(self.path)
        if url.path == "/api/health":
            return self._json(200, {"ok": True})
        if url.path == "/api/chat":
            return self._json(200, {**chat.current(self.data), "busy": chat.busy()})
        if url.path == "/api/freshness":
            return self._json(200, freshness(self.data))
        if url.path in API:
            q = {k: v if k in FILTERS else v[-1] for k, v in parse_qs(url.query).items()}
            conn = hook_io.open_store(self.data)
            if conn is None:
                return self._json(503, {"error": "No store yet: start a Claude Code session, then reload."})
            try:
                return self._json(200, API[url.path](conn, q))
            except BadRequest as e:
                return self._json(400, {"error": str(e)})
            finally:
                conn.close()
        if url.path in STATIC:
            name, ctype = STATIC[url.path]
            return self._send(200, (WEB / name).read_bytes(), ctype)
        return self._json(404, {"error": "not found"})

    def _own_page(self) -> bool:
        """A POST must come from this server's page: JSON (a cross-site form cannot send it without a preflight,
        which this server never answers) and, when the browser names an Origin, this server's own."""
        return self.headers.get_content_type() == "application/json" and self._own_origin()

    def _own_origin(self) -> bool:
        """No Origin (a request not from a browser page), or this server's own page. "null" (a sandboxed frame, a
        file page) and other local servers are refused."""
        origin = self.headers.get("Origin")
        if origin is None:
            return True
        o = urlparse(origin)
        return o.hostname in ("127.0.0.1", "localhost") and o.port == self.server.server_address[1]

    def _body(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise BadRequest("the request length is not a number") from None
        if n < 0:       # read(-1) would wait for the connection to close
            raise BadRequest("the request length is negative")
        if n > MAX_BODY:
            raise BadRequest("the request is too long")
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            raise BadRequest("the body is not JSON") from None
        if not isinstance(body, dict):
            raise BadRequest("the body must be a JSON object")
        return body

    def do_POST(self) -> None:  # noqa: N802
        Handler.touched[0] = time.monotonic()
        url = urlparse(self.path)
        if url.path == "/api/refresh":
            if not self._local_host() or not self._own_origin():
                return self._json(403, {"error": "local requests only"})
            try:
                refresh(self.data)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as e:
                return self._json(500, {"error": str(e)})
            return self._json(200, freshness(self.data))
        if not self._local_host() or not self._own_page():
            return self._json(403, {"error": "local requests from the dashboard page only"})
        try:
            body = self._body()
            if url.path == "/api/chat/new":
                return self._json(200, {**chat.new_chat(self.data), "busy": False})
            if url.path == "/api/chat":
                return self._chat(body)
        except BadRequest as e:
            return self._json(400, {"error": str(e)})
        except chat.Busy as e:
            return self._json(409, {"error": str(e)})
        return self._json(404, {"error": "not found"})

    def _chat(self, body: dict) -> None:
        """POST /api/chat: the answer streams as JSON lines while claude works."""
        question = body.get("question")
        if not isinstance(question, str) or not question.strip():
            raise BadRequest("question is empty")
        if len(question) > MAX_QUESTION:
            raise BadRequest(f"question is longer than {MAX_QUESTION} characters")
        context = None
        if body.get("context") is not None:
            conn = hook_io.open_store(self.data)
            if conn is None:
                raise BadRequest("No store yet: start a Claude Code session, then reload.")
            try:
                context = chat_context(conn, body["context"])
            finally:
                conn.close()
        stream = chat.ask(self.data, question.strip(), context)
        first = next(stream)            # raises chat.Busy before any reply is sent
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.close_connection = True    # no length: the stream ends when the connection does
        try:
            ev = first
            while True:
                self.wfile.write(json.dumps(ev).encode() + b"\n")
                self.wfile.flush()
                Handler.touched[0] = time.monotonic()
                ev = next(stream)
        except StopIteration:
            pass
        except OSError:                 # the page went away: stop the run, keep what was said
            stream.close()


MAX_BODY = 64 * 1024
MAX_QUESTION = 4000

NO_BROWSER = "PSL_DASHBOARD_NO_BROWSER"   # tests: start the server, never open a browser


def _alive(url: str) -> bool:
    import urllib.request
    try:
        with urllib.request.urlopen(f"{url.rstrip('/')}/api/health", timeout=1) as r:
            return r.status == 200
    except OSError:
        return False


def launch(data: Path, browser: bool = True) -> str:
    """/parkho:dashboard: reuses this store's running server (<data>/dashboard/server.json) or starts one detached,
    opens the browser on it unless PSL_DASHBOARD_NO_BROWSER, and returns its address."""
    folder = data / "dashboard"
    folder.mkdir(parents=True, exist_ok=True)
    state = folder / "server.json"
    url = None
    if state.exists():
        try:
            url = json.loads(state.read_text()).get("url")
        except (OSError, ValueError):
            url = None
    if not url or not _alive(url):
        with (folder / "server.log").open("a") as log:
            proc = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--data", str(data), "--port", "0",
                                     "--no-browser"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=log,
                                    start_new_session=True, cwd=str(folder), text=True)
        line = proc.stdout.readline()
        proc.stdout.close()     # the server prints one line only
        if not line:
            raise RuntimeError(f"the dashboard server did not start; see {folder / 'server.log'}")
        started = json.loads(line)
        state.write_text(json.dumps(started))
        url = started["url"]
    if browser and not os.environ.get(NO_BROWSER):
        webbrowser.open(url)
    return url


def _idle_watch(server: ThreadingHTTPServer, idle_s: float) -> None:
    while True:
        time.sleep(min(30.0, idle_s / 4))
        if time.monotonic() - Handler.touched[0] > idle_s:
            server.shutdown()
            return


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--data", type=Path, default=hook_io.default_data_dir())
    p.add_argument("--port", type=int, default=0, help="0: any free port")
    p.add_argument("--no-browser", action="store_true")
    p.add_argument("--idle-exit", type=float, default=IDLE_EXIT_S)
    a = p.parse_args(argv)
    Handler.data = a.data.expanduser()
    server = ThreadingHTTPServer((HOST, a.port), Handler)
    url = f"http://{HOST}:{server.server_address[1]}/"
    print(json.dumps({"url": url, "pid": os.getpid()}), flush=True)
    if a.idle_exit > 0:
        threading.Thread(target=_idle_watch, args=(server, a.idle_exit), daemon=True).start()
    if not a.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
