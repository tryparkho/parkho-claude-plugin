"""The dashboard's chat pane (#27): questions answered by a claude -p agent with one read-only SQL tool.

Tests go through the dashboard server's HTTP API, started as a subprocess on a fixture store, with a scripted fake
`claude` (PSL_CLAUDE_BIN) in place of the real one. The fake follows a script of steps: it starts the real chat tool
server named in its --mcp-config and calls it for each `sql` step, so the tool's refusals are the real ones, and it
prints stream-json events as claude -p does. The page itself is checked by hand in the browser.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tests.test_dashboard import DashboardTestCase

FAKE = r'''#!PYTHON
"""A scripted stand-in for `claude -p --output-format stream-json`."""
import json, os, subprocess, sys
argv = sys.argv[1:]
with open(os.environ["FAKE_CLAUDE_OUT"], "a") as fh:
    fh.write(json.dumps({"argv": argv, "cwd": os.getcwd()}) + "\n")
script = json.load(open(os.environ["FAKE_AGENT_SCRIPT"]))
sid = argv[argv.index("--session-id") + 1] if "--session-id" in argv else argv[argv.index("--resume") + 1]
cfg = json.loads(argv[argv.index("--mcp-config") + 1])
emit = lambda ev: (sys.stdout.write(json.dumps(ev) + "\n"), sys.stdout.flush())
emit({"type": "system", "subtype": "init", "session_id": sid, "tools": [], "mcp_servers": []})
server, last, n = None, "", 0
for step in script:
    n += 1
    if "exit" in step:
        sys.exit(step["exit"])
    if "hang" in step:          # closes its output but keeps running
        sys.stdout.flush(), os.close(1)
        __import__("time").sleep(step["hang"])
    if "wait_for" in step:      # holds the run until the test creates this file
        while not os.path.exists(step["wait_for"]):
            __import__("time").sleep(0.05)
    if "tool" in step:
        if server is None:
            spec = cfg["mcpServers"]["dash"]
            server = subprocess.Popen([spec["command"], *spec.get("args", [])], stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, text=True)
            server.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 0, "method": "initialize",
                                           "params": {"protocolVersion": "2025-06-18"}}) + "\n")
            server.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
            server.stdin.flush()
            server.stdout.readline()
        server.stdin.write(json.dumps({"jsonrpc": "2.0", "id": n, "method": "tools/call",
                                       "params": {"name": step["tool"], "arguments": step["input"]}}) + "\n")
        server.stdin.flush()
        reply = json.loads(server.stdout.readline())
        res = reply.get("result") or {"content": [{"type": "text", "text": reply["error"]["message"]}], "isError": True}
        last = res["content"][0]["text"]
        uid = f"toolu_{n}"
        emit({"type": "assistant", "session_id": sid, "message": {"id": f"msg_{n}", "role": "assistant", "content": [
            {"type": "tool_use", "id": uid, "name": "mcp__dash__" + step["tool"], "input": step["input"]}]}})
        emit({"type": "user", "session_id": sid, "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": uid, "content": res["content"],
             "is_error": bool(res.get("isError"))}]}})
    if "text" in step:
        text = step["text"].replace("{result}", last.splitlines()[-1] if last else "")
        half = len(text) // 2
        for part in (text[:half], text[half:]):
            emit({"type": "stream_event", "session_id": sid, "event": {"type": "content_block_delta", "index": 0,
                                                                       "delta": {"type": "text_delta", "text": part}}})
        emit({"type": "assistant", "session_id": sid, "message": {"id": f"msg_{n}", "role": "assistant",
                                                                  "content": [{"type": "text", "text": text}]}})
if server:
    server.stdin.close()
    server.wait()
emit({"type": "result", "subtype": "success", "is_error": False, "duration_ms": 3400, "session_id": sid,
      "total_cost_usd": 0.01, "result": ""})
'''


class ChatTestCase(DashboardTestCase):
    """The dashboard server with the scripted fake claude on PATH."""

    def setUp(self) -> None:
        super().setUp()
        fake = self.write(self.tmp / "bin" / "claude", FAKE.replace("PYTHON", __import__("sys").executable))
        fake.chmod(0o755)
        self.calls_file = self.tmp / "claude-calls.jsonl"
        self.script_file = self.tmp / "agent-script.json"
        os.environ["PSL_CLAUDE_BIN"] = str(fake)   # restored by StoreTestCase
        for k, v in (("FAKE_CLAUDE_OUT", str(self.calls_file)), ("FAKE_AGENT_SCRIPT", str(self.script_file))):
            os.environ[k] = v
            self.addCleanup(os.environ.pop, k, None)

    def script(self, *steps: dict) -> None:
        """What the fake agent does on the next question."""
        self.script_file.write_text(json.dumps(list(steps)))

    def calls(self) -> list[dict]:
        if not self.calls_file.exists():
            return []
        return [json.loads(x) for x in self.calls_file.read_text().splitlines()]

    def post(self, url: str, body: dict) -> urllib.request.Request:
        return urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                      headers={"Content-Type": "application/json"})

    def ask(self, base: str, question: str) -> list[dict]:
        """POST /api/chat; the answer's stream, one event per line."""
        with urllib.request.urlopen(self.post(f"{base}/api/chat", {"question": question}), timeout=30) as r:
            self.assertEqual(r.headers.get_content_type(), "application/x-ndjson")
            return [json.loads(line) for line in r if line.strip()]

    @staticmethod
    def text(events: list[dict]) -> str:
        return "".join(e["text"] for e in events if e["type"] == "text")


def recent(days: int) -> str:
    return (datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0)
            - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


class Answers(ChatTestCase):

    def test_a_question_gets_a_streamed_answer_from_the_store(self):
        repo = self.repo("shop")
        # last week: $0.035 + $0.0125; three weeks ago: not counted
        self.titled_session(repo, "Billing", ts=recent(2), usage={"input_tokens": 1000, "cache_creation_input_tokens": 2000,
                                                                  "cache_read_input_tokens": 10000, "output_tokens": 500})
        self.titled_session(repo, "Docs", ts=recent(5), usage={"input_tokens": 0, "output_tokens": 500})
        self.titled_session(repo, "Old", ts=recent(21), usage={"input_tokens": 0, "output_tokens": 9000})
        self.digest()
        self.script({"tool": "sql", "input": {"query": "SELECT round(sum(cost_usd), 4) AS spent FROM run "
                                                        "WHERE day >= date('now', 'localtime', '-7 days')"}},
                    {"text": "You spent an estimated ${result} last week."})
        events = self.ask(self.serve(), "how much did we spend last week?")
        self.assertEqual(self.text(events), "You spent an estimated $0.0475 last week.")
        self.assertGreater(len([e for e in events if e["type"] == "text"]), 1)   # streamed in pieces, not doubled
        done = events[-1]
        self.assertEqual(done["type"], "done")
        self.assertEqual(done["seconds"], 3)


class Conversation(ChatTestCase):

    def flag(self, call: dict, name: str) -> str | None:
        argv = call["argv"]
        return argv[argv.index(name) + 1] if name in argv else None

    def test_a_follow_up_continues_the_same_claude_session(self):
        base = self.serve()
        self.script({"text": "First answer."})
        self.ask(base, "how much did we spend?")
        self.script({"text": "Second answer."})
        self.ask(base, "and the week before?")
        first, second = self.calls()
        chat_id = self.flag(first, "--session-id")
        self.assertIsNotNone(chat_id)
        self.assertIsNone(self.flag(first, "--resume"))
        self.assertEqual(self.flag(second, "--resume"), chat_id)
        self.assertIsNone(self.flag(second, "--session-id"))
        self.assertEqual(second["cwd"], first["cwd"])        # --resume finds the session from the same folder
        self.assertEqual(first["argv"][-1], "how much did we spend?")
        self.assertEqual(second["argv"][-1], "and the week before?")

    def test_new_chat_starts_a_fresh_session(self):
        base = self.serve()
        self.script({"text": "First answer."})
        self.ask(base, "how much did we spend?")
        with urllib.request.urlopen(self.post(f"{base}/api/chat/new", {}), timeout=10) as r:
            fresh = json.loads(r.read())
        self.assertEqual(fresh["messages"], [])
        self.assertEqual(self.get(f"{base}/api/chat")["messages"], [])
        self.ask(base, "a new question")
        first, second = self.calls()
        self.assertIsNone(self.flag(second, "--resume"))
        self.assertEqual(self.flag(second, "--session-id"), fresh["chat_id"])
        self.assertNotEqual(fresh["chat_id"], self.flag(first, "--session-id"))

    def test_the_current_chat_survives_a_reload_and_a_server_restart(self):
        base = self.serve()
        self.script({"tool": "sql", "input": {"query": "SELECT 1"}}, {"text": "The answer."})
        self.ask(base, "how much did we spend?")
        for url in (base, self.serve()):
            chat = self.get(f"{url}/api/chat")
            self.assertFalse(chat["busy"])
            self.assertEqual([(m["role"], m["text"]) for m in chat["messages"]],
                             [("user", "how much did we spend?"), ("assistant", "The answer.")])
            self.assertEqual(chat["messages"][1]["seconds"], 3)
            self.assertEqual(self.flag(self.calls()[0], "--session-id"), chat["chat_id"])

    def test_chat_runs_work_where_ingest_never_reads(self):
        base = self.serve()
        self.script({"text": "ok"})
        self.ask(base, "hello")
        cwd = Path(self.calls()[0]["cwd"])
        self.assertTrue(str(cwd).startswith(str(self.data / "replays") + os.sep), cwd)


class Agent(ChatTestCase):
    """How the agent is started: on the user's plan, with the chat tool server only."""

    def test_the_agent_gets_only_the_chat_tools_and_none_of_the_users_setup(self):
        base = self.serve()
        self.script({"text": "ok"})
        self.ask(base, "hello")
        argv = self.calls()[0]["argv"]
        at = lambda flag: argv[argv.index(flag) + 1]  # noqa: E731
        self.assertNotIn("--bare", argv)              # --bare needs an API key; the plan's login is used
        self.assertEqual(at("--setting-sources"), "")
        self.assertIn("--strict-mcp-config", argv)
        self.assertEqual(at("--tools"), "")
        allowed = argv[argv.index("--allowedTools") + 1:argv.index("--permission-mode")]
        self.assertEqual(allowed, ["mcp__dash__sql", "mcp__dash__figure", "mcp__dash__fixes", "mcp__dash__recommend"])
        self.assertEqual(at("--output-format"), "stream-json")
        servers = json.loads(at("--mcp-config"))["mcpServers"]
        self.assertEqual(list(servers), ["dash"])
        self.assertTrue(servers["dash"]["args"][0].endswith("chat_tools.py"))
        self.assertEqual(servers["dash"]["args"][1:], ["--data", str(self.data)])

    def test_the_agent_is_told_the_words_the_tables_and_to_say_estimated(self):
        base = self.serve()
        self.script({"text": "ok"})
        self.ask(base, "hello")
        argv = self.calls()[0]["argv"]
        prompt = argv[argv.index("--system-prompt") + 1]
        self.assertIn('"estimated"', prompt)
        for word in ("Session:", "Run:", "Workflow:", "Step-ins:"):
            self.assertIn(word, prompt)
        for table in ("CREATE TABLE session (", "CREATE TABLE run (", "CREATE TABLE fix_forecast ("):
            self.assertIn(table, prompt)
        self.assertNotIn("ev.record", prompt)


class Failures(ChatTestCase):

    def test_a_run_that_stops_early_says_so_and_keeps_what_it_said(self):
        base = self.serve()
        self.script({"text": "Part of an answer"}, {"exit": 1})
        events = self.ask(base, "how much did we spend?")
        self.assertEqual(self.text(events), "Part of an answer")
        self.assertEqual([e["type"] for e in events[-2:]], ["error", "done"])
        [_, answer] = self.get(f"{base}/api/chat")["messages"]
        self.assertEqual(answer["text"], "Part of an answer")
        self.assertIn("stopped", answer["error"])

    def test_a_run_that_closes_its_output_but_never_exits_is_stopped_and_says_so(self):
        base = self.serve()
        self.script({"text": "Part of an answer"}, {"hang": 60})
        events = self.ask(base, "how much did we spend?")
        self.assertEqual(self.text(events), "Part of an answer")
        self.assertEqual([e["type"] for e in events[-2:]], ["error", "done"])
        [_, answer] = self.get(f"{base}/api/chat")["messages"]
        self.assertIn("stopped", answer["error"])
        self.assertFalse(self.get(f"{base}/api/chat")["busy"])

    def test_with_no_claude_command_it_says_so(self):
        os.environ["PSL_CLAUDE_BIN"] = ""
        self.addCleanup(os.environ.__setitem__, "PATH", os.environ["PATH"])
        os.environ["PATH"] = str(self.tmp / "empty")
        base = self.serve()
        events = self.ask(base, "hello")
        self.assertEqual([e["type"] for e in events], ["error", "done"])
        self.assertIn("claude", events[0]["error"])

    def test_one_question_at_a_time(self):
        base = self.serve()
        go = self.tmp / "go"
        self.script({"text": "Slow answer"}, {"wait_for": str(go)})
        import threading
        first: list = []
        t = threading.Thread(target=lambda: first.extend(self.ask(base, "first")))
        t.start()
        try:
            for _ in range(200):
                if self.get(f"{base}/api/chat")["busy"]:
                    break
                __import__("time").sleep(0.05)
            self.assertTrue(self.get(f"{base}/api/chat")["busy"])
            for path, body in (("/api/chat", {"question": "second"}), ("/api/chat/new", {})):
                with self.assertRaises(urllib.error.HTTPError) as e:
                    urllib.request.urlopen(self.post(f"{base}{path}", body), timeout=10)
                self.assertEqual(e.exception.code, 409, path)
                e.exception.close()
        finally:
            go.write_text("")
            t.join(timeout=30)
        self.assertEqual(self.text(first), "Slow answer")
        self.assertEqual(len(self.calls()), 1)

    def test_a_post_from_another_site_is_refused(self):
        base = self.serve()
        self.script({"text": "ok"})
        for headers in ({"Content-Type": "text/plain"},
                        {"Content-Type": "application/json", "Origin": "http://evil.example"},
                        {"Content-Type": "application/json", "Origin": "http://127.0.0.1:1"}):
            req = urllib.request.Request(f"{base}/api/chat", data=b'{"question": "hi"}', method="POST",
                                         headers=headers)
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(req, timeout=10)
            self.assertEqual(e.exception.code, 403, headers)
            e.exception.close()
        self.assertEqual(self.calls(), [])

    def test_a_negative_body_length_is_refused_at_once(self):
        import http.client
        host, port = urllib.parse.urlsplit(self.serve()).netloc.split(":")
        conn = http.client.HTTPConnection(host, int(port), timeout=10)
        self.addCleanup(conn.close)
        conn.putrequest("POST", "/api/chat/new")
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Content-Length", "-1")
        conn.endheaders()
        r = conn.getresponse()      # the connection stays open: a server reading to its end would never answer
        self.assertEqual(r.status, 400)
        r.read()

    def test_an_empty_question_is_refused(self):
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(self.post(f"{self.serve()}/api/chat", {"question": "  "}), timeout=10)
        self.assertEqual(e.exception.code, 400)
        e.exception.close()


class SqlTool(ChatTestCase):
    """The agent's one tool reads the store's metadata only: no writes, no transcript text."""

    def tool_results(self, *queries: str) -> list[dict]:
        self.script(*[{"tool": "sql", "input": {"query": q}} for q in queries], {"text": "done"})
        events = self.ask(self.serve(), "try these")
        return [e for e in events if e["type"] == "tool"]

    def test_it_reads_the_metadata_tables(self):
        self.titled_session(self.repo("shop"), "Billing", ts=recent(1))
        self.digest()
        [res] = self.tool_results("WITH s AS (SELECT session_id FROM session) "
                                  "SELECT count(*) AS n, sum(r.tokens_output) AS out FROM s JOIN run r USING (session_id)")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["name"], "sql")

    def test_it_reads_json_columns_with_json_each(self):
        self.titled_session(self.repo("shop"), "Billing", ts=recent(1))
        self.digest()
        [res] = self.tool_results("SELECT j.value, count(*) FROM run, json_each(run.tools) j GROUP BY 1")
        self.assertTrue(res["ok"], res)

    def test_it_groups_cost_by_work_type(self):
        self.titled_session(self.repo("shop"), "Billing", ts=recent(1))
        self.digest()
        [res] = self.tool_results("SELECT w.work_type, count(DISTINCT w.session_id) AS n, sum(r.cost_usd) AS cost "
                                  "FROM session_work_type w JOIN run r USING (session_id) GROUP BY w.work_type")
        self.assertTrue(res["ok"], res)

    def test_it_refuses_writes_and_transcript_text(self):
        sid = self.titled_session(self.repo("shop"), "Billing", ts=recent(1))
        self.digest()
        evidence = self.data / "evidence.sqlite"
        refused = ["DELETE FROM session",
                   "UPDATE session SET title = 'x'",
                   "WITH x AS (SELECT 1) INSERT INTO setting (key, value) SELECT 'a', 'b' FROM x",
                   f"ATTACH DATABASE '{evidence}' AS ev",
                   f"SELECT * FROM (SELECT 1) WHERE 0 UNION SELECT count(*) FROM pragma_database_list",
                   "SELECT * FROM ev.record",
                   "SELECT template FROM error_template",
                   "SELECT template FROM command_template",
                   "SELECT name FROM sqlite_master",
                   "SELECT load_extension('x')",
                   "SELECT 1; DROP TABLE session",
                   "PRAGMA query_only = OFF"]
        results = self.tool_results(*refused)
        self.assertEqual(len(results), len(refused))
        for q, res in zip(refused, results):
            self.assertFalse(res["ok"], q)
            self.assertTrue(res["error"], q)
        self.assertEqual(self.rows("SELECT session_id, title FROM session"), [{"session_id": sid, "title": "Billing"}])
        self.assertEqual(self.rows("SELECT count(*) AS n FROM setting WHERE key = 'a'"), [{"n": 0}])

    def test_a_refusal_says_why_so_the_agent_can_change_its_query(self):
        self.titled_session(self.repo("shop"), "Billing", ts=recent(1))
        self.digest()
        write, text = self.tool_results("DELETE FROM session", "SELECT template FROM error_template")
        self.assertIn("SELECT", write["error"])
        self.assertIn("transcript text", text["error"])


class Figures(ChatTestCase):
    """The figure tool (#28): the agent sends a figure spec, the server checks it and the page draws it."""

    def figures(self, *specs: dict, text: str = "Here it is.") -> tuple[list[dict], list[dict], str]:
        """One question whose agent writes text, then calls the figure tool with each spec;
        -> (the figures streamed, the tool events, the server's base URL)."""
        self.script({"text": text}, *[{"tool": "figure", "input": s} for s in specs])
        base = self.serve()
        events = self.ask(base, "show me")
        return ([e["figure"] for e in events if e["type"] == "figure"],
                [e for e in events if e["type"] == "tool"], base)

    def test_a_bar_figure_reaches_the_page(self):
        spec = {"type": "bar", "title": "Cost by work type", "unit": "usd",
                "bars": [{"label": "Documentation", "value": 102.56}, {"label": "Testing", "value": 70.85}]}
        [figure], [tool], _ = self.figures(spec)
        self.assertTrue(tool["ok"], tool)
        self.assertEqual(tool["name"], "figure")
        self.assertEqual(figure, spec)

    def test_a_line_figure_reaches_the_page(self):
        spec = {"type": "line", "title": "Sessions per day", "unit": "count",
                "points": [{"x": "2026-12-01", "y": 3}, {"x": "2026-12-02", "y": 0}, {"x": "2026-12-03", "y": 5}]}
        [figure], _, _ = self.figures(spec)
        self.assertEqual(figure, spec)

    def test_a_table_figure_reaches_the_page(self):
        spec = {"type": "table", "title": "Costliest sessions",
                "columns": [{"label": "Session"}, {"label": "Cost", "unit": "usd"}, {"label": "Runs", "unit": "count"}],
                "rows": [["Billing", 4.2, 3], ["Docs", 1.05, 1], [None, 0.5, 2]]}
        [figure], _, _ = self.figures(spec)
        self.assertEqual(figure, spec)

    def test_a_number_figure_reaches_the_page(self):
        spec = {"type": "number", "label": "Estimated spend, last 7 days", "value": 42.1, "unit": "usd",
                "note": "at API prices"}
        [figure], _, _ = self.figures(spec)
        self.assertEqual(figure, spec)

    def test_fields_the_page_does_not_draw_are_dropped(self):
        [figure], _, _ = self.figures({"type": "number", "label": "Sessions", "value": 7, "unit": "count",
                                       "html": "<img src=x onerror=alert(1)>", "bars": []})
        self.assertEqual(figure, {"type": "number", "label": "Sessions", "value": 7, "unit": "count"})

    def test_an_invalid_spec_is_refused_and_the_agent_is_told_why(self):
        bad = [({"type": "pie", "title": "x"}, "type must be one of"),
               ({"type": "bar", "title": "x", "unit": "usd", "bars": [{"label": "a", "value": "12"}]}, "number"),
               ({"type": "bar", "title": "x", "unit": "usd",
                 "bars": [{"label": str(i), "value": i} for i in range(9)]}, "Other"),
               ({"type": "bar", "title": "x", "unit": "dollars", "bars": [{"label": "a", "value": 1}]}, "unit"),
               ({"type": "line", "title": "x", "unit": "count", "points": [{"x": "2026-12-01", "y": 1}]}, "at least 2"),
               ({"type": "table", "title": "x", "columns": [{"label": "a"}, {"label": "b"}], "rows": [["only one"]]},
                "2 cells"),
               ({"type": "table", "title": "x", "columns": [{"label": "a", "unit": "usd"}], "rows": [["$4"]]},
                "number"),
               ({"type": "table", "title": "x", "columns": [{"label": "a"}], "rows": [[str(i)] for i in range(21)]},
                "at most 20"),
               ({"type": "number", "label": "Spend", "unit": "usd"}, "value")]
        figures, tools, _ = self.figures(*[spec for spec, _ in bad])
        self.assertEqual(figures, [])
        self.assertEqual(len(tools), len(bad))
        for (spec, why), tool in zip(bad, tools):
            self.assertFalse(tool["ok"], spec)
            self.assertIn(why, tool["error"], spec)

    def test_at_most_four_figures_per_answer(self):
        spec = {"type": "number", "label": "Sessions", "value": 7, "unit": "count"}
        figures, tools, _ = self.figures(*[spec] * 5)
        self.assertEqual(len(figures), 4)
        self.assertFalse(tools[-1]["ok"])
        self.assertIn("at most 4", tools[-1]["error"])

    def test_figures_are_kept_with_the_answer(self):
        spec = {"type": "bar", "title": "Cost by work type", "unit": "usd", "bars": [{"label": "Testing", "value": 1}]}
        _, _, base = self.figures(spec, text="Testing costs the most.")
        [_, answer] = self.get(f"{base}/api/chat")["messages"]
        self.assertEqual(answer["text"], "Testing costs the most.")
        self.assertEqual(answer["figures"], [spec])

    def test_the_agent_may_use_the_figure_tool_and_is_told_when(self):
        self.figures()
        argv = self.calls()[0]["argv"]
        allowed = argv[argv.index("--allowedTools") + 1:argv.index("--permission-mode")]
        self.assertIn("mcp__dash__figure", allowed)
        prompt = argv[argv.index("--system-prompt") + 1]
        for kind in ("bar", "line", "table", "number"):
            self.assertIn(f"- {kind}:", prompt)

    def test_the_page_loads_the_figure_drawing_script(self):
        base = self.serve()
        with urllib.request.urlopen(f"{base}/", timeout=10) as r:
            self.assertIn('src="/figures.js"', r.read().decode())
        with urllib.request.urlopen(f"{base}/figures.js", timeout=10) as r:
            self.assertIn("Figures", r.read().decode())
class Recommendations(ChatTestCase):
    """#30: an answer may end with a Recommendation, drawn first from the fixes Parkho already found."""

    SAVING = "~18 fewer step-ins a month · ~$3.60 at API prices · ~36 min of Claude's time"

    def fixture_opportunity(self) -> str:
        """One qualifying opportunity (the same release commands by hand on 4 days) with a known forecast; returns
        its short id, the one /parkho:apply-fix takes."""
        api = self.repo("api")
        for d in (4, 3, 2, 1):
            self.session_of_runs(api, [(f"release the package now please {d}", [
                ("Bash", "npm run build", None), ("Bash", "npm version patch", None), ("Bash", "npm publish", None)])],
                ts=recent(d))
        self.digest()
        [row] = self.rows("SELECT opportunity_key FROM opportunity WHERE qualifies = 1")
        key = row["opportunity_key"]
        conn = self.conn()
        conn.execute("UPDATE fix_forecast SET step_ins_mid = 18, step_ins_low = 9, step_ins_high = 27, "
                     "dollars_mid = 3.6, seconds_mid = 2160 WHERE opportunity_key = ?", (key,))
        conn.commit()
        import offers
        return offers.ref_of(conn, key)

    @staticmethod
    def recommendations(events: list[dict]) -> list[dict]:
        return [e for e in events if e["type"] == "recommendation"]

    def test_the_fixes_tool_lists_each_fix_with_its_id_saving_and_apply_command(self):
        ref = self.fixture_opportunity()
        self.script({"tool": "fixes", "input": {}}, {"text": "{result}"})
        fix = json.loads(self.text(self.ask(self.serve(), "what should I fix?")))
        self.assertEqual(fix["id"], ref)
        self.assertEqual(fix["title"], "You run the same commands by hand")
        self.assertEqual(fix["saving"], self.SAVING)
        self.assertEqual(fix["command"], f"/parkho:apply-fix {ref}")
        self.assertEqual(fix["repo"], "api")

    def test_a_recommendation_that_matches_a_fix_names_it_its_saving_and_its_apply_command(self):
        ref = self.fixture_opportunity()
        self.script({"tool": "fixes", "input": {}},
                    {"text": "Releases are your most repeated work."},
                    {"tool": "recommend", "input": {"fix": ref, "text": "Make the release one command."}})
        base = self.serve()
        events = self.ask(base, "what should I fix?")
        [rec] = self.recommendations(events)
        self.assertEqual(rec["kind"], "fix")
        self.assertEqual(rec["text"], "Make the release one command.")
        self.assertEqual(rec["fix"]["id"], ref)
        self.assertEqual(rec["fix"]["title"], "You run the same commands by hand")
        self.assertEqual(rec["fix"]["saving"], self.SAVING)
        self.assertEqual(rec["fix"]["command"], f"/parkho:apply-fix {ref}")
        self.assertEqual(events[-1]["type"], "done")
        # kept with the answer, so a reload shows it again
        [_, answer] = self.get(f"{base}/api/chat")["messages"]
        self.assertEqual(answer["recommendation"], rec)

    def test_advice_with_no_matching_fix_is_labelled_general_advice(self):
        self.fixture_opportunity()
        self.script({"tool": "recommend", "input": {"text": "Start a new session for each separate task."}})
        [rec] = self.recommendations(self.ask(self.serve(), "how do I keep sessions cheap?"))
        self.assertEqual(rec["kind"], "general")
        self.assertIsNone(rec["fix"])
        self.assertEqual(rec["label"], "General advice: not from a fix Parkho found")
        self.assertEqual(rec["text"], "Start a new session for each separate task.")

    def test_a_fix_id_parkho_never_found_is_refused_so_the_agent_cannot_invent_one(self):
        self.fixture_opportunity()
        self.script({"tool": "recommend", "input": {"fix": "zzzz", "text": "Apply it."}}, {"text": "ok"})
        events = self.ask(self.serve(), "what should I fix?")
        [tool] = [e for e in events if e["type"] == "tool"]
        self.assertFalse(tool["ok"])
        self.assertIn("fixes", tool["error"])
        self.assertEqual(self.recommendations(events), [])
