"""#6: offer a fix at the end of a task (hooks/nudge.py, the `nudge` table, the per-session digest)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tests.helpers import LIB, StoreTestCase, record

import hook_io
import ingest
import nudges

HOOK = LIB.parent / "hooks" / "nudge.py"
RELEASE = ["npm run build", "npm version patch", "npm publish"]


class NudgeTest(StoreTestCase):
    def setUp(self) -> None:
        super().setUp()
        os.environ["PSL_HOOK_NO_SPAWN"] = "1"  # the detached digest is tested on its own below
        self.addCleanup(os.environ.pop, "PSL_HOOK_NO_SPAWN", None)
        self.api = self.repo("api")

    # ------------------------------------------------------------ building

    def work(self, day: int, commands=RELEASE, sid: str | None = None, cwd: Path | None = None) -> str:
        """One session with one run: a request, then these Bash commands, each succeeding."""
        sid = sid or str(uuid.uuid4())
        cwd = cwd or self.api
        at = lambda s: f"2026-12-{day:02d}T10:00:{s:02d}Z"  # noqa: E731
        p = record("user", sid, at(0), f"task {sid.replace('-', ' ')} please", cwd)  # unlike any other request
        lines, parent = [p], p["uuid"]
        for i, c in enumerate(commands):
            a = record("assistant", sid, at(2 + 4 * i), [{"type": "tool_use", "id": f"t{i}", "name": "Bash",
                                                           "input": {"command": c}}], cwd, parent,
                       requestId=f"r{sid[:6]}{i}")
            a["message"].update({"model": "claude-opus-5", "usage": {"input_tokens": 1, "output_tokens": 1}})
            r = record("user", sid, at(3 + 4 * i), [{"type": "tool_result", "tool_use_id": f"t{i}", "is_error": False,
                                                     "content": "ok"}], cwd, a["uuid"])
            lines += [a, r]
            parent = r["uuid"]
        proj = self.root / ingest.project_dir_name(cwd)
        proj.mkdir(parents=True, exist_ok=True)
        (proj / f"{sid}.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines))
        return sid

    def fourth_run(self) -> str:
        """Three past runs of the release steps, then this session's run: the 4th."""
        for day in (1, 2, 3):
            self.work(day)
        sid = self.work(4)
        self.digest()
        return sid

    def stop(self, sid: str, **extra) -> subprocess.CompletedProcess:
        payload = {"session_id": sid, "transcript_path": "", "cwd": str(self.api), "hook_event_name": "Stop",
                   "stop_hook_active": False, "last_assistant_message": "done", "background_tasks": [], **extra}
        return self.hook(payload)

    def hook(self, payload) -> subprocess.CompletedProcess:
        p = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload) if not isinstance(payload, str)
                           else payload, env=dict(os.environ), capture_output=True, text=True, timeout=10)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p

    def line(self, p: subprocess.CompletedProcess) -> str:
        out = json.loads(p.stdout)
        self.assertEqual(set(out), {"systemMessage"})
        return out["systemMessage"]

    def key(self, signal: str = "same_commands") -> str:
        return self.rows("SELECT opportunity_key FROM opportunity WHERE signal = ? AND qualifies = 1", signal)[0][
            "opportunity_key"]

    # ------------------------------------------------------------ the line

    def test_the_fourth_run_of_repeated_commands_shows_one_line_naming_the_fix_and_the_reference(self):
        sid = self.fourth_run()
        msg = self.line(self.stop(sid))
        self.assertTrue(msg.startswith("Parkho: "), msg)
        self.assertIn("in 4 runs", msg)
        self.assertIn("a script or Makefile target", msg)
        self.assertNotIn("\n", msg)
        ref = msg.split("/parkho:apply-fix ")[1].split("`")[0]
        self.assertGreaterEqual(len(ref), 4)
        # /parkho:apply-fix <ref> opens that opportunity
        shown = self.mcp().TOOLS["opportunity"][2]({"ref": ref})
        self.assertTrue(shown.startswith(self.key() + " "), shown)

    def test_a_session_with_no_run_in_the_opportunity_gets_no_line(self):
        self.fourth_run()
        other = self.work(4, commands=["ls"])
        self.digest()
        self.assertEqual(self.stop(other).stdout, "")

    def test_one_line_per_opportunity_ever_and_one_a_day(self):
        sid = self.fourth_run()
        self.line(self.stop(sid))
        self.assertEqual(self.stop(sid).stdout, "", "the same opportunity is offered once")
        # a second qualifying opportunity the same day: no line
        deploy = ["make docker-image", "make deploy-staging"]
        for day in (1, 2):
            self.work(day, commands=deploy)
        again = self.work(4, commands=deploy)
        self.digest()
        self.assertEqual(len(self.rows("SELECT 1 FROM opportunity WHERE qualifies = 1")), 2)
        self.assertEqual(self.stop(again).stdout, "")

    def test_dismissed_or_never_opportunities_get_no_line(self):
        for decision in ("dismissed", "never"):
            with self.subTest(decision):
                self.tearDown()
                self.setUp()
                sid = self.fourth_run()
                self.mcp().tool_decide({"ref": self.key(), "decision": decision})
                self.assertEqual(self.stop(sid).stdout, "")

    def test_no_line_while_claude_keeps_going_or_when_switched_off(self):
        sid = self.fourth_run()
        self.assertEqual(self.stop(sid, stop_hook_active=True).stdout, "")
        self.assertEqual(self.stop(sid, background_tasks=[{"id": "b1"}]).stdout, "")
        server = self.mcp()  # /parkho:settings proactive_help off stops the nudge too
        server.tool_settings({"proactive_help": "off"})
        self.assertEqual(self.stop(sid).stdout, "")
        server.tool_settings({"proactive_help": "on"})
        self.line(self.stop(sid))

    def test_prints_nothing_without_a_store_or_with_bad_input(self):
        self.assertEqual(self.stop("nope").stdout, "")
        self.assertEqual(self.hook("not json").stdout, "")
        sid = self.fourth_run()
        (self.data / "index.sqlite").write_bytes(b"garbage")
        p = self.stop(sid)
        self.assertEqual((p.stdout, p.stderr), ("", ""), "rule 3: nothing at all on an error")

    def test_silent_inside_a_replay_session(self):
        """A replay (replay.py) is a claude -p session with your plugins: nothing is offered, recorded or digested
        there, or a replay would use up the day's line and mark the opportunity as offered."""
        sid = self.fourth_run()
        (self.data / ingest.CHECKED).touch()
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.conn().execute("UPDATE session SET end_ts = ? WHERE session_id = ?", (now, sid))
        os.environ[hook_io.REPLAY_ENV] = "1"
        try:
            start = {"session_id": "replay", "cwd": str(self.api), "hook_event_name": "SessionStart",
                     "source": "startup"}
            for p in (self.hook(start), self.stop(sid)):
                self.assertEqual((p.stdout, p.stderr), ("", ""))
        finally:
            del os.environ[hook_io.REPLAY_ENV]
        self.assertFalse((self.data / "pending" / "nudge.jsonl").exists())
        self.line(self.stop(sid))  # outside a replay it still offers

    # ------------------------------------------------------------ the next session's start

    def test_session_start_belongs_to_the_offer_hook(self):
        # #15: hooks/offer.py shows the one offer at session start; this hook says nothing there
        sid = self.fourth_run()
        (self.data / ingest.CHECKED).touch()
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.conn().execute("UPDATE session SET end_ts = ? WHERE session_id = ?", (now, sid))
        start = {"session_id": "new-one", "cwd": str(self.api), "hook_event_name": "SessionStart", "source": "startup"}
        self.assertEqual(self.hook(start).stdout, "")

    def test_an_offer_shown_at_session_start_today_takes_the_days_line(self):
        sid = self.fourth_run()
        hook_io.append_pending(self.data, "offer", {"opportunity_key": "other", "surface": "session_start",
                                                    "ts": datetime.now(timezone.utc).isoformat(timespec="seconds")})
        self.assertEqual(self.stop(sid).stdout, "")

    # ------------------------------------------------------------ recording

    def test_the_digest_records_nudges_and_their_outcomes(self):
        sid = self.fourth_run()
        self.line(self.stop(sid))
        self.assertTrue((self.data / "pending" / "nudge.jsonl").read_text().strip())
        self.digest()
        rows = self.rows("SELECT * FROM nudge")
        self.assertEqual([(r["opportunity_key"], r["session_id"], r["response"]) for r in rows],
                         [(self.key(), sid, None)])
        self.assertEqual(hook_io.pending_records(self.data, "nudge"), [])
        self.assertEqual(self.stop(sid).stdout, "", "a nudge already in the table is not offered again")
        self.mcp().tool_decide({"ref": self.key(), "decision": "applied", "target": "scripts/release.sh"})
        self.digest()
        self.assertEqual(self.rows("SELECT response FROM nudge")[0]["response"], "applied")
        self.assertEqual(self.verify().returncode, 0, self.verify().stdout)

    def test_a_line_shown_while_a_digest_imports_is_never_lost(self):
        sid = self.fourth_run()
        yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="seconds")
        hook_io.append_pending(self.data, "nudge", {"opportunity_key": "script:old:1", "ts": yesterday})
        during = []

        class ImportingNow:
            """The digest's connection: the hook runs at the moment the import has read the pending file."""
            def __init__(me, conn):
                me.conn = conn

            def execute(me, sql, *args):
                if sql.strip().upper().startswith("BEGIN") and not during:
                    during.append(self.stop(sid))
                return me.conn.execute(sql, *args)

            def __getattr__(me, name):
                return getattr(me.conn, name)

        conn = ingest.connect(self.data)
        self.addCleanup(conn.close)
        nudges.record(ImportingNow(conn), self.data)
        shown = [p.stdout for p in during + [self.stop(sid)] if p.stdout]
        self.assertEqual(len(shown), 1, "one line, and only one a day")
        self.digest()
        self.assertEqual({r["opportunity_key"] for r in self.rows("SELECT opportunity_key FROM nudge")},
                         {"script:old:1", self.key()}, "both the earlier line and the line shown are recorded")

    def test_a_nudge_with_no_answer_for_a_week_is_ignored(self):
        self.fourth_run()
        old = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat(timespec="seconds")
        c = self.conn()
        c.execute("INSERT INTO nudge (opportunity_key, ts, session_id, ref, signal) VALUES ('script:x:1', ?, 's', '1', 'x')",
                  (old,))
        c.execute("INSERT INTO nudge (opportunity_key, ts, session_id, ref, signal) VALUES ('script:y:2', ?, 's', '2', 'y')",
                  (datetime.now(timezone.utc).isoformat(timespec="seconds"),))
        self.digest()
        self.assertEqual({r["opportunity_key"]: r["response"] for r in self.rows("SELECT * FROM nudge")},
                         {"script:x:1": "ignored", "script:y:2": None})

    # ------------------------------------------------------------ getting this session into the store

    def test_the_session_digest_reads_only_that_session(self):
        for day in (1, 2, 3):
            self.work(day)
        self.digest()
        mine, other = self.work(4), self.work(4)
        ingest.run(self.root, self.data, quiet=True, session=mine)
        files = {r["session_id"] for r in self.rows("SELECT session_id FROM source_file")}
        self.assertIn(mine, files)
        self.assertNotIn(other, files)
        self.assertEqual(self.rows("SELECT count(*) n FROM source_file WHERE gone_at IS NOT NULL")[0]["n"], 0)

    def test_stop_starts_the_session_digest_detached(self):
        for day in (1, 2, 3):
            self.work(day)
        self.digest()
        sid = self.work(4)
        os.environ.pop("PSL_HOOK_NO_SPAWN")
        started = time.monotonic()
        self.assertEqual(self.stop(sid).stdout, "", "this turn's run is not in the store yet")
        self.assertLess(time.monotonic() - started, 1.0)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if self.rows("SELECT 1 FROM run WHERE session_id = ?", sid):
                break
            time.sleep(0.1)
        self.assertTrue(self.rows("SELECT 1 FROM run WHERE session_id = ?", sid))
        os.environ["PSL_HOOK_NO_SPAWN"] = "1"
        self.line(self.stop(sid))  # the next Stop offers it

    def test_the_check_is_fast(self):
        sid = self.fourth_run()
        sys.path.insert(0, str(HOOK.parent))
        import nudge
        times = []
        for _ in range(20):
            t = time.perf_counter()
            nudge.check({"session_id": sid, "hook_event_name": "Stop"}, self.data, record=False)
            times.append(time.perf_counter() - t)
        self.assertLess(sorted(times)[18], 0.150)
