"""The dashboard's chat agent (#27): each question is one `claude -p` run on the user's own Claude Code plan (no API
key), with one read-only tool server (chat_tools.py) and no other tool, setting or plugin.

The conversation is kept by Claude Code's session id: the first question starts it with --session-id, follow-ups
continue it with --resume, New chat picks a new id. The current chat (its id and the messages the page shows) is kept
in <data>/dashboard/chat.json, so a page reload shows it again; there is no list of past chats. The runs work in
<data>/replays/chat, a folder ingest never reads (ingest.run skips <data>/replays), so chat sessions never become
Sessions in the store.

ask() turns claude's stream-json into the page's stream, one JSON object per line:
    {"type": "text", "text": "..."}                         a piece of the answer; pieces are appended in order
    {"type": "tool", "name": "sql", "input": {...}, "ok": true}
    {"type": "tool", "name": "sql", "input": {...}, "ok": false, "error": "refused: ..."}
    {"type": "figure", "figure": {...}}                     a figure the agent showed (#28): a spec checked by
                                                            chat_tools.figure_spec, drawn under the answer's text
    {"type": "recommendation", "kind": "fix", "label": "From a fix Parkho found", "text": "...",
     "fix": {"id", "title", "saving", "command", "repo", "workflow", "tested"}}
    {"type": "recommendation", "kind": "general", "label": "General advice: ...", "text": "...", "fix": null}
                                                            the answer's Recommendation (#30), from the recommend tool;
                                                            shown after the text, kept as the answer's "recommendation"
    {"type": "error", "error": "..."}                       the run failed; the answer so far stays
    {"type": "done", "seconds": 3, "chat_id": "..."}        always last: "Worked for 3s"
Later kinds are added here as new "type"s; the page ignores types it does not know. A saved answer keeps its figures
in "figures" (absent when it has none).

Standard library only. Python 3.9 or newer.
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Iterator

sys.path.insert(0, str(Path(__file__).resolve().parent))

import chat_tools  # noqa: E402
import hook_io  # noqa: E402

SERVER = "dash"                     # the tool server's name in --mcp-config: tools are mcp__dash__<name>
TOOLS = tuple(chat_tools.TOOLS)     # every tool chat_tools serves is allowed, and no other
TIMEOUT_S = 300                     # a run still going after this is stopped
MAX_TURNS = 20
MAX_BUDGET_USD = "1.00"             # a cap on one question, at API prices
LIB = Path(__file__).resolve().parent

RULES = """You answer questions about the user's Claude Code history in the chat pane of the Parkho dashboard.

How to answer
- Get every number from the sql tool; never guess one. If the data cannot answer, say what is missing.
- Lead with the answer in one or two sentences. Add a few short lines only if they help. Plain text, no headings.
- Every cost is at API prices: what the tokens would cost through the API, not what the user's plan bills. Always
  call a cost "estimated" (for example "an estimated $4.20").
- You see counts and metadata only: never what was typed, replied or shown on screen. If asked for that, say so.
- Dates: run.day is the local date a run started. session.start_ts is UTC; use date(start_ts, 'localtime') for its
  local day. "Last week" means the last 7 days up to today unless the user says otherwise.

Figures (the figure tool)
- Answer shape: your text first, then figures (then a Recommendation, if any). The page draws each figure under
  your text, in its own style.
- Show a figure when it says more than a sentence: a comparison, a trend, or several rows. A question with one
  number as its answer needs no figure, or a number figure only when it is the headline. One or two figures is
  usually enough (at most 4). Do not repeat a figure's values as a list in your text; say what it shows.
- Pick the type by the job:
  - bar: compare a few categories on one measure (cost by workflow, sessions by repository). Largest first, at most
    8 bars; fold the rest into one "Other" bar. Values 0 or more.
  - line: one measure over time (cost per day, sessions per week). x is a YYYY-MM-DD day, oldest first; include the
    days with 0 so gaps are not hidden.
  - table: several measures per item, or items the user will want to look up (the costliest sessions with their
    runs and step-ins). At most 6 columns and 20 rows; give number columns a unit so they sort and format.
  - number: one headline figure with a label (estimated spend this week), with an optional note for its context.
- Units: usd (an estimated cost at API prices), count, seconds (Claude's time and other durations), percent (0-100),
  tokens. Put the unit in the spec, not in labels. Every value comes from a sql result.
- If the tool refuses a figure, it says why: fix the spec and call it again.
Recommendations
- When the user asks what to do (what to fix, how to spend less, where to start), end with one Recommendation through
  the recommend tool, after your text. Draw it first from the fixes Parkho already found: call the fixes tool, and if
  one fits, pass its id as `fix`; the dashboard then shows that fix, its estimated saving and its /parkho:apply-fix
  command, so never write a saving or a command yourself. Only when no fix fits, leave `fix` out: it is shown as
  general advice. A plain question of fact gets no Recommendation.

Words (use these, not their synonyms)
- Session: one Claude Code conversation, start to end, holding one or more runs (not "trace" or "chat").
- Run: one request of the user's and the follow-ups that continue it.
- Work type: the kind of work a session did (session_work_type): code change, testing, documentation, code review,
  question or other. A session can have two, so a sum over all types counts it twice; rank = 1 counts it once.
- Workflow: a job the user does again and again; its runs are grouped in workflow_run.
- Struggle: signs the agent had a hard time in a run (tool errors, retries, the user's corrections).
- Step-ins: times the user had to step in during a run (run.step_ins).
- Claude's time: active time, gaps over 5 minutes counted as 5 minutes (active_s, in seconds).

How things are counted
- A Session's cost and tokens are the sums over its runs: SUM(run.cost_usd), SUM(run.tokens_*) by session_id.
- run.unpriced_tokens > 0 means some requests have no API price (fast mode or an unknown model): that cost is
  partly unknown, so say "at least".
- Count only sessions with turns > 0, as the dashboard does.

Dashboard context
- A question may start with "Dashboard context": the date range and filters set on the dashboard, and a Session the
  user picked from its table. Each line ends with a WHERE condition over `session s`; apply every one to your
  queries (join run, workflow_run and the rest on session_id) unless the question plainly asks about something else.
  Say the range you answered for. "none" means the question covers all history.
- A picked Session is what "this session" means; the dashboard has no other view of a Session's detail.

The tables you can read (SQLite)
"""


def schema_text() -> str:
    """The CREATE TABLE statements, with their comments, of the tables the sql tool may read."""
    text = (LIB / "schema.sql").read_text()
    blocks = []
    for table in chat_tools.TABLES:
        m = re.search(rf"(?s)((?:--[^\n]*\n)*CREATE TABLE IF NOT EXISTS {table} \(.*?\n\)[^;]*;)", text)
        if m:
            blocks.append(m.group(1).replace("CREATE TABLE IF NOT EXISTS ", "CREATE TABLE "))
    return "\n\n".join(blocks)


def system_prompt() -> str:
    return RULES + "\n" + schema_text() + "\n"


def workdir(data: Path) -> Path:
    """Where chat runs work: under <data>/replays, which ingest skips, so they never become Sessions."""
    return data / "replays" / "chat"


def _state_file(data: Path) -> Path:
    return data / "dashboard" / "chat.json"


def current(data: Path) -> dict:
    """The current chat: {"chat_id", "started" (claude has the session), "messages": [...]}; a new one if none."""
    try:
        state = json.loads(_state_file(data).read_text())
        if isinstance(state.get("chat_id"), str) and isinstance(state.get("messages"), list):
            return state
    except (OSError, ValueError):
        pass
    return {"chat_id": str(uuid.uuid4()), "started": False, "messages": []}


def _save(data: Path, state: dict) -> None:
    path = _state_file(data)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(path)


def new_chat(data: Path) -> dict:
    """New chat: forgets the current conversation and starts a fresh one. Raises Busy while a question runs."""
    if not _LOCK.acquire(blocking=False):   # held while saving, so a question cannot start in between
        raise Busy("A question is still being answered.")
    try:
        state = {"chat_id": str(uuid.uuid4()), "started": False, "messages": []}
        _save(data, state)
    finally:
        _LOCK.release()
    return state


def claude_args(data: Path, chat_id: str, resume: bool, question: str, context: str | None = None) -> list[str]:
    """One question's claude -p run: stream-json with partial messages, only the chat tool server, no built-in tool,
    none of the user's settings, plugins, hooks or MCP servers. Not --bare: it would need an API key. The dashboard's
    context (already checked by dashboard.chat_context) goes before the question, so each question carries its own."""
    prompt = f"{context}\n\nQuestion: {question}" if context else question
    import replay
    cfg = {"mcpServers": {SERVER: {"command": sys.executable,
                                   "args": [str(LIB / "chat_tools.py"), "--data", str(data)]}}}
    return [replay.claude_bin(), "-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages",
            "--setting-sources", "", "--strict-mcp-config", "--mcp-config", json.dumps(cfg), "--tools", "",
            "--allowedTools", *[f"mcp__{SERVER}__{t}" for t in TOOLS], "--permission-mode", "dontAsk",
            "--system-prompt", system_prompt(), "--max-turns", str(MAX_TURNS), "--max-budget-usd", MAX_BUDGET_USD,
            "--resume" if resume else "--session-id", chat_id, "--", prompt]


def _claude_events(args: list[str], cwd: Path, log: Path) -> Iterator[dict]:
    """claude's stream-json events as they come. The run is stopped (its whole process group) when it overruns
    TIMEOUT_S or when the caller stops reading (the page went away)."""
    import replay
    with log.open("a") as err:
        proc = subprocess.Popen(args, cwd=cwd, stdout=subprocess.PIPE, stderr=err, stdin=subprocess.DEVNULL,
                                text=True, start_new_session=True, env=replay.replay_env())
    timer = threading.Timer(TIMEOUT_S, replay.stop_group, (proc, signal.SIGTERM))
    timer.start()
    try:
        for line in proc.stdout:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if isinstance(ev, dict):
                yield ev
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass    # its output closed but it kept running: stopped below, and its exit code reports it
    finally:
        timer.cancel()
        if proc.poll() is None:
            replay.stop_group(proc, signal.SIGTERM)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                replay.stop_group(proc, signal.SIGKILL)
                proc.wait()
        proc.stdout.close()
    if proc.returncode not in (0, None):
        yield {"type": "_exit", "code": proc.returncode}


def _tool_text(content) -> str:
    if isinstance(content, str):
        return content
    return "".join(b.get("text", "") for b in content or [] if isinstance(b, dict))


def page_events(events: Iterator[dict]) -> Iterator[dict]:
    """claude's stream-json -> the page's stream (module docstring). Text comes from the partial-message deltas; a
    finished assistant message adds its text only when no delta carried it. Texts of separate messages are kept
    apart by a blank line. Ends with an error event when the run did not finish well; the caller adds "done"."""
    calls: dict[str, tuple[str, dict]] = {}
    streamed = False        # text deltas seen since the last finished assistant message
    wrote = False           # any text sent yet
    gap = False             # the next text starts a new message
    result = None
    for ev in events:
        kind = ev.get("type")
        if kind == "stream_event":
            delta = (ev.get("event") or {}).get("delta") or {}
            if delta.get("type") == "text_delta" and delta.get("text"):
                text = ("\n\n" if gap else "") + delta["text"]
                gap, streamed, wrote = False, True, True
                yield {"type": "text", "text": text}
        elif kind == "assistant":
            blocks = (ev.get("message") or {}).get("content") or []
            texts = [b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text"]
            if texts and not streamed:
                yield {"type": "text", "text": ("\n\n" if gap else "") + "\n\n".join(texts)}
                wrote = True
            for b in blocks:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    calls[b.get("id")] = (str(b.get("name", "")), b.get("input") or {})
            if texts or streamed:
                gap = wrote
            streamed = False
        elif kind == "user":
            for b in (ev.get("message") or {}).get("content") or []:
                if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("tool_use_id") in calls:
                    name, given = calls.pop(b["tool_use_id"])
                    out = {"type": "tool", "name": name.replace(f"mcp__{SERVER}__", ""), "input": given,
                           "ok": not b.get("is_error")}
                    if b.get("is_error"):
                        out["error"] = _tool_text(b.get("content"))
                    yield out
                    if out["name"] == "figure" and out["ok"]:
                        try:    # the tool server checked it; checked again here so only a clean spec is sent
                            yield {"type": "figure", "figure": chat_tools.figure_spec(given)}
                        except chat_tools.ToolError:
                            pass
                    if out["name"] == "recommend" and out["ok"]:
                        try:
                            rec = json.loads(_tool_text(b.get("content")))
                        except ValueError:
                            continue
                        if isinstance(rec, dict):
                            yield {"type": "recommendation", **rec}
        elif kind == "result":
            result = ev
        elif kind == "_exit" and result is None:
            yield {"type": "error", "error": f"Claude stopped before answering (exit {ev['code']})."}
            return
    if result is None:
        yield {"type": "error", "error": "Claude stopped before answering."}
    elif result.get("is_error") or result.get("subtype") != "success":
        why = {"error_max_turns": "it took too many steps", "error_max_budget_usd": "it reached its cost cap"}
        yield {"type": "error", "error": "Claude could not finish: "
               + why.get(result.get("subtype"), str(result.get("result") or result.get("subtype") or "an error"))}
    else:
        yield {"type": "_result", "duration_ms": result.get("duration_ms")}


class Busy(Exception):
    pass


_LOCK = threading.Lock()   # one question at a time per server


def busy() -> bool:
    """Whether a question is being answered now."""
    return _LOCK.locked()


def ask(data: Path, question: str, context: str | None = None) -> Iterator[dict]:
    """Answers one question in the current chat, as the page's stream (module docstring). The question and the
    answer (even a partial one) are saved to the current chat. The first next() raises Busy while another question
    is running, so the caller can refuse before it starts its reply. context: text from dashboard.chat_context, sent
    to the agent with the question; the chat shows the question only."""
    if not _LOCK.acquire(blocking=False):
        raise Busy("A question is still being answered.")
    began = time.monotonic()
    answer = {"role": "assistant", "text": "", "tools": []}
    state = current(data)
    try:
        state["messages"].append({"role": "user", "text": question})
        _save(data, state)
        cwd = workdir(data)
        cwd.mkdir(parents=True, exist_ok=True)
        try:
            args = claude_args(data, state["chat_id"], bool(state.get("started")), question, context)
        except Exception as e:  # replay.Refused: no claude command
            events: Iterator[dict] = iter([{"type": "error", "error": f"Cannot start Claude: {e}."}])
        else:
            events = page_events(_watch(state, _claude_events(args, cwd, data / "dashboard" / "chat.log")))
        duration_ms = None
        for ev in events:
            if ev["type"] == "_result":
                duration_ms = ev.get("duration_ms")
                continue
            if ev["type"] == "text":
                answer["text"] += ev["text"]
            elif ev["type"] == "tool":
                answer["tools"].append(ev)
            elif ev["type"] == "figure":
                answer.setdefault("figures", []).append(ev["figure"])
            elif ev["type"] == "recommendation":
                answer["recommendation"] = ev
            elif ev["type"] == "error":
                answer["error"] = ev["error"]
            yield ev
        seconds = (duration_ms / 1000) if isinstance(duration_ms, (int, float)) else time.monotonic() - began
        answer["seconds"] = max(1, round(seconds))
        yield {"type": "done", "seconds": answer["seconds"], "chat_id": state["chat_id"]}
    finally:
        if "seconds" not in answer:
            answer["seconds"] = max(1, round(time.monotonic() - began))
            answer.setdefault("error", "Stopped: the page went away before the answer finished.")
        state["messages"].append(answer)
        _save(data, state)
        _LOCK.release()


def _watch(state: dict, events: Iterator[dict]) -> Iterator[dict]:
    """Passes events on; once claude has made the session (its init event), follow-ups --resume it."""
    for ev in events:
        if ev.get("type") == "system" and ev.get("session_id") and not state.get("started"):
            state["started"] = True
        yield ev
