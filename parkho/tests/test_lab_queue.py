"""#16: drafted fixes tested in the background: consented, one at a time, only when idle, sandboxed and budgeted.

No test starts the real `claude`: PSL_CLAUDE_BIN is a fake that answers a draft (--json-schema) with a CLAUDE.md line
and a replay with stream-json events (the fix line in the worktree's CLAUDE.md makes `make test` pass). Its mode file
makes it give no effect (`same`) or a usage-limit error (`limit`)."""
from __future__ import annotations

import fcntl
import importlib.util
import io
import json
import os
import subprocess
import sys
import time
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

from tests.helpers import StoreTestCase
from tests.test_replay_paired import git

import lab
import offers
import replay

HOOKS = Path(__file__).resolve().parent.parent / "hooks"
LINE = "Create fixed.txt before running make test."
REQUEST = "please make the upload tests pass again"
FAKE = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
out = os.environ["FAKE_CLAUDE_OUT"]
argv = sys.argv[1:]
cwd = Path(os.getcwd())
with open(out + ".calls", "a") as fh:
    fh.write(json.dumps({"argv": argv, "cwd": str(cwd)}) + "\n")
mode_file = Path(out + ".mode")
mode = mode_file.read_text().strip() if mode_file.exists() else "helps"
if "--json-schema" in argv:
    print(open(out).read())
    sys.exit(0)
if mode == "limit":
    print(json.dumps({"type": "result", "subtype": "success", "is_error": True,
                      "result": "Claude AI usage limit reached|1900000000"}))
    sys.exit(1)
md = cwd / "CLAUDE.md"
fixed = mode == "helps" and LINE in (md.read_text() if md.exists() else "")
if fixed:
    (cwd / "fixed.txt").write_text("ok\n")
failed = 0 if fixed else 3
for i in range(failed + 1):
    print(json.dumps({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": f"u{i}", "name": "Bash", "input": {"command": "make test"}}]}}))
    print(json.dumps({"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": f"u{i}", "is_error": i < failed, "content": "x"}]}}))
print(json.dumps({"type": "result", "subtype": "success", "result": "done", "num_turns": failed + 2,
                  "total_cost_usd": 0.01, "usage": {"input_tokens": 100 * (failed + 1), "output_tokens": 10}}))
'''.replace("LINE in", f"{LINE!r} in")


def load_hook(name: str):
    spec = importlib.util.spec_from_file_location(f"hook_{name}", HOOKS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class QueueTestCase(StoreTestCase):
    def setUp(self) -> None:
        super().setUp()
        for k, v in {"PSL_LAB_NO_SPAWN": "1", "PSL_LAB_IDLE_S": "0", "PSL_LAB_POWER": "ac"}.items():
            os.environ[k] = v
            self.addCleanup(os.environ.pop, k, None)
        os.environ.pop(offers.LIMIT_ENV, None)
        self.addCleanup(os.environ.pop, offers.LIMIT_ENV, None)
        fake = self.write(self.tmp / "bin" / "claude", FAKE)
        fake.chmod(0o755)
        os.environ["PSL_CLAUDE_BIN"] = str(fake)
        self.out = self.tmp / "claude-out.json"
        os.environ["FAKE_CLAUDE_OUT"] = str(self.out)
        self.addCleanup(os.environ.pop, "FAKE_CLAUDE_OUT", None)
        self.out.write_text(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                                        "total_cost_usd": 0.04, "result": "", "structured_output": {
                                            "fix_type": "claude_md", "target": "CLAUDE.md", "text": LINE,
                                            "reason": "the tests need fixed.txt"}}))

    def mode(self, m: str) -> None:
        Path(str(self.out) + ".mode").write_text(m)

    def calls(self) -> list[dict]:
        p = Path(str(self.out) + ".calls")
        return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []

    def store(self) -> str:
        """A committed repository whose `make test` passes only with fixed.txt, and 3 runs of one request that failed
        it. Returns the qualifying opportunity's key."""
        self.repo_path = repo = self.repo("api")
        self.write(repo / "Makefile", "test:\n\ttest -f fixed.txt\n")
        self.write(repo / "CLAUDE.md", "# api\n")
        git(repo, "add", ".")
        git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
        today = datetime.now(timezone.utc)
        for d in (3, 2, 1):
            self.session(repo, ts=f"{today.year}-{today.month:02d}-{max(1, today.day - d):02d}T1{d}:00:00Z",
                         prompt=REQUEST, command="make test", error="Error: missing fixed.txt")
        self.digest()
        rows = self.rows("SELECT opportunity_key FROM opportunity WHERE qualifies = 1 AND signal = 'same_request'")
        self.assertEqual(len(rows), 1, self.rows("SELECT opportunity_key, qualifies FROM opportunity"))
        return rows[0]["opportunity_key"]

    def allow(self, n: int) -> None:
        self.mcp().tool_settings({"background_tests_per_week": n})

    def work(self, **kw) -> str:
        with redirect_stdout(io.StringIO()):
            return lab.work(self.data, wait=kw.pop("wait", False), **kw)

    def offer(self, session: str = "s-new", band: bool = False):
        (self.data / ".checked").touch()
        return load_hook("offer").check({"hook_event_name": "SessionStart", "source": "startup",
                                         "session_id": session}, self.data, band=band)


class ConsentAndCounterTest(QueueTestCase):
    def test_no_background_session_runs_while_background_tests_per_week_is_0(self):
        self.store()
        self.mcp().tool_settings({"weekly_test_sessions": 50})  # a limit for tests you start is not consent
        for env in (None, "0"):
            with self.subTest(userconfig=env):
                if env is not None:
                    os.environ[offers.LIMIT_ENV] = env
                self.assertIsNone(lab.after_digest(self.data))
                self.assertEqual(self.work(), "background tests are off (background_tests_per_week is 0)")
                self.assertEqual(self.calls(), [])
                self.assertEqual(self.rows("SELECT * FROM job"), [])
                self.assertEqual(replay.used_this_week(self.conn()), 0)

    def test_the_plugin_option_turns_it_on_and_the_last_change_wins(self):
        self.store()
        conn = self.conn()
        self.assertEqual(offers.background_limit(conn), 0)  # nothing saved: Claude Code exports no default
        os.environ[offers.LIMIT_ENV] = "5"
        self.assertEqual(offers.background_limit(conn), 5)
        self.allow(0)  # later, /parkho:settings turns it off: that wins while /config still says 5
        self.assertEqual(offers.background_limit(self.conn()), 0)
        os.environ[offers.LIMIT_ENV] = "7.0"  # then a new value in /config wins again
        self.assertEqual(offers.background_limit(self.conn()), 7)
        self.assertIn("background_tests_per_week: 7", self.mcp().tool_settings({}))

    def test_every_background_session_counts_once_on_the_weekly_counter(self):
        self.store()  # two qualifying rows on the same runs: each is drafted, then tested
        self.allow(30)
        self.assertEqual(self.work(), "done: 4 job(s) ran")
        jobs = self.rows("SELECT * FROM job ORDER BY started")
        self.assertEqual(sorted((j["kind"], j["status"]) for j in jobs),
                         [("draft", "done"), ("draft", "done"), ("test", "done"), ("test", "done")])
        for j in jobs:
            if j["kind"] == "test":
                t = self.rows("SELECT * FROM test_run WHERE id = ?", json.loads(j["details"])["test_id"])[0]
                self.assertEqual(json.loads(t["details"])["job"], j["id"])
                self.assertEqual(t["sessions"], j["sessions"])
        used = sum(j["sessions"] for j in jobs)
        self.assertEqual(replay.used_this_week(self.conn()), used)
        self.assertEqual(len(self.calls()), used)  # every session claude started is counted, once
        out = self.verify()
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)

    def test_nothing_is_queued_past_the_weekly_limit(self):
        self.store()
        self.allow(6)  # the drafts fit (1 each); a test needs at least 5 (2 cases, noise on the first)
        self.work()
        self.assertEqual(sorted(j["kind"] for j in self.rows("SELECT kind FROM job")), ["draft", "draft"])
        self.assertEqual(replay.used_this_week(self.conn()), 2)


class BackgroundTestTest(QueueTestCase):
    def test_a_drafted_fix_is_tested_and_its_card_says_how_it_did(self):
        key = self.store()
        self.allow(20)
        self.work()
        t = self.rows("SELECT * FROM test_run WHERE opportunity_key = ?", key)[0]
        self.assertEqual((t["kind"], t["result"]), ("paired", "helps"))
        d = json.loads(t["details"])
        self.assertTrue(d["stopped_early"])  # 2 cases beyond noise the same way
        f = self.rows("SELECT * FROM fix_forecast WHERE opportunity_key = ?", key)[0]
        self.assertEqual((f["chance_basis"], f["test_id"]), ("paired test", t["id"]))
        line, card = self.offer()
        self.assertIn("Tested on 2 of your past requests: Fixed in 2 of 2 ", card)
        self.assertNotIn("Not tested yet", card)
        self.assertNotIn("(not tested yet)", line)

    def test_every_replay_is_sandboxed_capped_and_in_a_throwaway_worktree(self):
        self.store()
        self.allow(20)
        before = (git(self.repo_path, "status", "--porcelain"), (self.repo_path / "CLAUDE.md").read_text())
        self.work()
        arms = [c for c in self.calls() if "--json-schema" not in c["argv"]]
        self.assertTrue(arms)
        for c in arms:
            argv = c["argv"]
            sandbox = json.loads(argv[argv.index("--settings") + 1])["sandbox"]
            self.assertEqual(sandbox["network"], {"allowedDomains": [], "strictAllowlist": True})
            self.assertTrue(sandbox["failIfUnavailable"])
            self.assertIn("--max-budget-usd", argv)
            self.assertIn("--max-turns", argv)
            self.assertTrue(Path(c["cwd"]).resolve().is_relative_to((self.data / "replays").resolve()))
        self.assertEqual((git(self.repo_path, "status", "--porcelain"), (self.repo_path / "CLAUDE.md").read_text()),
                         before)
        self.assertEqual(len(git(self.repo_path, "worktree", "list").splitlines()), 1)

    def test_within_noise_means_no_card_and_the_row_keeps_the_result(self):
        key = self.store()
        self.allow(60)  # room for both rows to be drafted and tested in full, whatever order they run in
        self.mode("same")  # the fix changes nothing
        self.work()
        runs = self.rows("SELECT result, details FROM test_run")
        self.assertEqual([r["result"] for r in runs], ["within noise"] * 2, [r["details"] for r in runs])
        self.assertIsNone(self.offer())
        out = io.StringIO()
        with redirect_stdout(out):
            import query
            query.cmd_opportunities(self.conn(), type("A", (), {"type": None, "qualifying": True, "width": 200})())
        self.assertIn("tested within noise", out.getvalue())
        self.assertIn(key, out.getvalue())


class WhenJobsRunTest(QueueTestCase):
    def test_jobs_never_start_while_a_session_is_active(self):
        self.store()
        self.allow(20)
        os.environ.pop("PSL_LAB_IDLE_S")  # the transcripts were just written: a session is active
        self.assertEqual(self.work(), "a Claude Code session is active")
        os.environ["PSL_LAB_MAX_WAIT_S"] = "0.3"
        self.addCleanup(os.environ.pop, "PSL_LAB_MAX_WAIT_S", None)
        started = time.monotonic()
        self.assertEqual(self.work(wait=True), "a Claude Code session is active")  # waited, then gave up
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(self.calls(), [])
        self.assertTrue(lab.idle(self.root, at=time.time() + 301))  # 5 minutes later it would start

    def test_one_worker_at_a_time(self):
        self.store()
        self.allow(20)
        (self.data / "lab").mkdir(parents=True, exist_ok=True)
        with (self.data / "lab" / ".lab.lock").open("w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertEqual(self.work(), "another worker is running")
        self.assertEqual(self.calls(), [])

    def test_on_battery_it_waits_unless_allowed(self):
        self.store()
        self.allow(20)
        os.environ["PSL_LAB_POWER"] = "battery"
        self.assertEqual(self.work(), "on battery (background_on_battery is off)")
        self.mcp().tool_settings({"background_on_battery": "on"})
        self.assertTrue(self.work().startswith("done"))

    def test_a_usage_limit_pauses_the_queue_until_it_resets(self):
        self.store()
        self.allow(20)
        self.mode("limit")  # the draft is answered; the first replay hits the plan's limit
        self.work()
        [test] = self.rows("SELECT * FROM job WHERE kind = 'test' AND status != 'queued'")  # the next one waits
        self.assertEqual(test["status"], "error")
        self.assertEqual(json.loads(test["details"])["usage_limit"], 1)
        self.assertEqual(test["sessions"], 1)  # the session that ran still counts
        until = lab.paused_until(self.conn())
        self.assertEqual(until, datetime.fromtimestamp(1900000000, timezone.utc))
        n = len(self.calls())
        self.mode("helps")
        self.assertTrue(self.work().startswith("paused until 2030-03-17"))
        self.assertEqual(len(self.calls()), n)
        self.assertIn("paused until", self.mcp().tool_settings({}))

    def test_the_largest_gain_runs_first_and_a_test_before_a_draft_at_the_same_gain(self):
        key = self.store()
        conn = self.conn()
        conn.execute("INSERT INTO fix_forecast SELECT 'big' || opportunity_key, runs_month, runs_low, runs_high, "
                     "step_ins_run, dollars_run, tokens_run, seconds_run, chance, chance_basis, chance_n, "
                     "own_tokens_month, own_dollars_month, step_ins_low, step_ins_mid + 100, step_ins_high + 100, "
                     "dollars_low, dollars_mid, dollars_high, tokens_low, tokens_mid, tokens_high, seconds_low, "
                     "seconds_mid, seconds_high, test_id, computed_ts FROM fix_forecast WHERE opportunity_key = ?", (key,))
        for jid, kind, k in (("j1", "draft", key), ("j2", "test", key), ("j3", "draft", "big" + key)):
            conn.execute("INSERT INTO job (id, kind, opportunity_key, started, sessions, status) "
                         "VALUES (?, ?, ?, '2026-12-08T00:00:00+00:00', 1, 'queued')", (jid, kind, k))
        self.assertEqual(lab.next_job(conn)["id"], "j3")
        conn.execute("DELETE FROM job WHERE id = 'j3'")
        self.assertEqual(lab.next_job(conn)["id"], "j2")

    def test_at_the_same_priority_jobs_run_in_the_order_they_were_queued(self):
        self.store()
        conn = self.conn()
        for jid in ("jz", "ja", "jm"):  # ids are random: never the order
            conn.execute("INSERT INTO job (id, kind, opportunity_key, started, sessions, status) "
                         "VALUES (?, 'draft', 'k-' || ?, '2026-12-08T00:00:00+00:00', 1, 'queued')", (jid, jid))
        order = []
        while (j := lab.next_job(conn)) is not None:
            order.append(j["id"])
            conn.execute("DELETE FROM job WHERE id = ?", (j["id"],))
        self.assertEqual(order, ["jz", "ja", "jm"])

    def test_the_worker_runs_at_low_priority(self):
        import hook_io  # the SessionEnd hook and lab.py share it
        cmd = hook_io.worker_command(self.data)
        if sys.platform == "darwin" and Path("/usr/sbin/taskpolicy").exists():
            self.assertEqual(cmd[:2], ["/usr/sbin/taskpolicy", "-b"])
        else:
            self.assertEqual(cmd[1:3], ["-n", "10"])
        self.assertEqual(Path(cmd[-4]).resolve(), Path(lab.__file__).resolve())
        self.assertEqual(cmd[-3:], ["work", "--data", str(self.data)])


class SessionEndHookTest(QueueTestCase):
    def run_hook(self, extra_env: dict | None = None) -> subprocess.CompletedProcess:
        env = {**os.environ, **(extra_env or {})}
        env.pop("PSL_LAB_NO_SPAWN", None)
        return subprocess.run([sys.executable, str(HOOKS / "lab_start.py")], input=json.dumps(
            {"hook_event_name": "SessionEnd", "session_id": "s1", "reason": "exit"}), capture_output=True, text=True,
            timeout=10, env=env)

    def test_with_background_tests_off_the_hook_starts_nothing(self):
        self.store()
        p = self.run_hook()
        self.assertEqual((p.returncode, p.stdout), (0, ""))
        self.assertFalse((self.data / "lab" / "lab.log").exists())

    def test_the_hook_starts_the_worker_detached_and_returns_at_once(self):
        self.store()
        self.allow(20)
        started = time.monotonic()
        p = self.run_hook({"PSL_LAB_IDLE_S": "100000", "PSL_LAB_MAX_WAIT_S": "0.5"})  # active: the worker waits
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertEqual((p.returncode, p.stdout), (0, ""))
        log = self.data / "lab" / "lab.log"
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and "worker ended" not in (log.read_text() if log.exists() else ""):
            time.sleep(0.2)
        text = log.read_text()
        self.assertIn("worker started", text)
        self.assertIn("worker ended: a Claude Code session is active", text)
        self.assertEqual(self.calls(), [])


class ConsentQuestionTest(QueueTestCase):
    def drafted_but_off(self) -> str:
        self.store()
        self.allow(1)
        self.work()  # one draft (1 session), no room for a test
        self.allow(0)
        [d] = self.rows("SELECT opportunity_key FROM fix_draft")
        return d["opportunity_key"]

    QUESTION = "Allow Parkho to test fixes in the background, up to 10 sessions a week? It uses your plan."

    def test_asked_first_on_parkho_apply_it_is_not_asked_at_session_start(self):
        key = self.drafted_but_off()
        self.assertIn("CONSENT:", self.mcp().tool_apply({"ref": key, "action": "show"}))
        self.assertNotIn("CONSENT:", self.mcp().tool_apply({"ref": key, "action": "show"}))  # asked once
        shown = self.offer("s1")
        self.assertTrue(shown is None or self.QUESTION not in shown[0], shown)

    def test_the_card_asks_once_and_allow_turns_background_tests_on(self):
        key = self.drafted_but_off()
        line, card = self.offer("s1", band=True)  # the band asks it, on its own small card
        question = self.QUESTION
        self.assertNotIn(question, line)
        self.assertIn(question, card)
        conn = self.conn()
        self.assertIsNone(offers.consent_needed(conn, self.data, key))  # asked once
        self.assertNotIn("CONSENT:", self.mcp().tool_apply({"ref": key, "action": "show"}))  # once overall
        # the band draws it from the same records (lib/card.py), and its Allow is recorded through the pending file
        sys.path.insert(0, str(Path(lab.__file__).parent))
        import card
        os.environ["CLAUDE_CODE_SESSION_ID"] = "s1"
        self.addCleanup(os.environ.pop, "CLAUDE_CODE_SESSION_ID", None)
        view = card.view(self.data, "s1")
        self.assertEqual((view["consent"]["kind"], view["consent"]["key"], view["consent"]["title"]),
                         ("consent", "consent", question))
        self.assertTrue(card.act(self.data, "allow", "consent", "s1")["ok"])
        self.assertIsNone(card.view(self.data, "s1")["consent"])  # answered: the band moves on
        lab.after_digest(self.data)  # the next digest takes the answer in
        self.assertEqual(offers.background_limit(self.conn()), 10)
        self.assertNotIn("CONSENT:", self.mcp().tool_apply({"ref": key, "action": "show"}))

    def test_not_now_is_never_asked_again(self):
        key = self.drafted_but_off()
        shown = self.mcp().tool_apply({"ref": key, "action": "show"})
        self.assertIn("CONSENT:", shown)
        self.assertIn("not now", self.mcp().tool_apply({"ref": key, "action": "tests_not_now"}))
        self.assertNotIn("CONSENT:", self.mcp().tool_apply({"ref": key, "action": "show"}))
        shown = self.offer("s2")
        self.assertTrue(shown is None or "Allow Parkho" not in shown[0], shown)
        self.assertEqual(offers.background_limit(self.conn()), 0)

    def test_a_button_script_records_the_answer(self):
        self.drafted_but_off()
        p = subprocess.run([sys.executable, str(Path(offers.__file__)), "consent", "allow", "--surface", "band",
                            "--data", str(self.data)], capture_output=True, text=True, timeout=10)
        self.assertEqual((p.returncode, p.stdout), (0, ""))
        lab.after_digest(self.data)
        self.assertEqual(offers.background_limit(self.conn()), offers.PROPOSED_WEEKLY)


if __name__ == "__main__":
    import unittest
    unittest.main()
