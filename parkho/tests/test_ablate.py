"""#19: an applied fix still Measuring 14 days on is tested without it in the background: up to 3 requests made after
it, replayed with the fix and with it removed (plus noise), sandboxed, within the weekly limit. Its result is shown
next to the live verdict and never changes it. A fake `claude` only (test_lab_queue.FAKE)."""
from __future__ import annotations

import io
import json
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tests.test_lab_queue import LINE, REQUEST, QueueTestCase
from tests.test_replay_paired import git

import lab
import replay


class AblateTestCase(QueueTestCase):
    def applied(self, days_ago: int) -> str:
        """A fix drafted, tested and applied with /parkho:apply (its line uncommitted in CLAUDE.md), dated days_ago,
        with one more run of the same request since. Returns its key."""
        key = self.store()
        self.allow(40)
        self.work()
        self.mcp().tool_apply({"ref": key, "action": "apply"})
        self.assertIn(LINE, (self.repo_path / "CLAUDE.md").read_text())
        self.digest()
        when = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat(timespec="seconds")
        conn = self.conn()
        self.assertEqual(conn.execute("UPDATE setup_change SET ts = ? WHERE opportunity_key = ?", (when, key)).rowcount, 1)
        conn.execute("UPDATE decision SET ts = ? WHERE opportunity_key = ?", (when, key))
        conn.commit()
        today = datetime.now(timezone.utc)
        self.session(self.repo_path, ts=today.strftime("%Y-%m-%dT08:00:00Z"), prompt=REQUEST, command="make test",
                     error="Error: missing fixed.txt")
        self.digest()
        return key

    def applied_with_apply_fix(self, days_ago: int, line: str = LINE) -> str:
        """A fix applied through /parkho:apply-fix (no stored draft): the line written to CLAUDE.md and `decide`
        applied, dated days_ago, with one more run of the same request since. Returns its key."""
        key = self.store()
        md = self.repo_path / "CLAUDE.md"
        md.write_text(md.read_text() + line + "\n")
        self.mcp().tool_decide({"ref": key, "decision": "applied", "fix_type": "claude_md", "target": str(md)})
        self.digest()
        when = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat(timespec="seconds")
        conn = self.conn()
        self.assertEqual(conn.execute("UPDATE setup_change SET ts = ? WHERE opportunity_key = ? AND source = "
                                      "'parkho_fix'", (when, key)).rowcount, 1)
        conn.execute("UPDATE decision SET ts = ? WHERE opportunity_key = ?", (when, key))
        conn.commit()
        today = datetime.now(timezone.utc)
        self.session(self.repo_path, ts=today.strftime("%Y-%m-%dT08:00:00Z"), prompt=REQUEST, command="make test",
                     error="Error: missing fixed.txt")
        self.digest()
        self.allow(40)
        return key

    def score(self, key: str) -> dict:
        return self.rows("SELECT s.* FROM change_score s JOIN setup_change c ON c.id = s.change_id "
                         "WHERE c.opportunity_key = ? AND s.measure = 'step_ins'", key)[0]

    def ablations(self) -> list[dict]:
        return self.rows("SELECT * FROM test_run WHERE kind = 'ablate'")


class WhenTest(AblateTestCase):
    def test_a_fix_applied_less_than_14_days_ago_is_not_tested_without_it(self):
        key = self.applied(days_ago=5)
        self.assertEqual(self.score(key)["verdict"], "Measuring")
        self.work()
        self.assertEqual(self.ablations(), [])
        self.assertEqual(self.rows("SELECT * FROM job WHERE kind = 'ablate'"), [])

    def test_a_fix_with_a_verdict_is_not_tested_without_it(self):
        key = self.applied(days_ago=20)
        conn = self.conn()
        conn.execute("UPDATE change_score SET verdict = 'Helps' WHERE change_id IN "
                     "(SELECT id FROM setup_change WHERE opportunity_key = ?)", (key,))
        conn.commit()
        self.work()
        self.assertEqual(self.ablations(), [])

    def test_a_fix_with_5_runs_or_fewer_left_is_not_tested_without_it(self):
        key = self.applied(days_ago=20)
        conn = self.conn()
        conn.execute("UPDATE change_score SET runs_left = 5 WHERE change_id IN "
                     "(SELECT id FROM setup_change WHERE opportunity_key = ?)", (key,))
        conn.commit()
        self.work()
        self.assertEqual(self.ablations(), [])

    def test_with_background_tests_off_nothing_runs(self):
        self.applied(days_ago=20)
        self.allow(0)
        calls = len(self.calls())
        self.work()
        self.assertEqual(self.ablations(), [])
        self.assertEqual(len(self.calls()), calls)


class RunTest(AblateTestCase):
    def test_measuring_after_14_days_it_is_replayed_with_and_without_the_fix_sandboxed_and_counted(self):
        key = self.applied(days_ago=20)
        live = self.score(key)
        self.assertEqual(live["verdict"], "Measuring")
        after = json.loads(live["after_runs"])
        self.assertGreaterEqual(len(after), 3)
        before = (git(self.repo_path, "status", "--porcelain"), (self.repo_path / "CLAUDE.md").read_text())
        used, calls = replay.used_this_week(self.conn()), len(self.calls())
        before_jobs = {j["id"] for j in self.rows("SELECT id FROM job")}
        self.work()
        [t] = self.ablations()
        self.assertEqual(t["result"], "helps")
        d = json.loads(t["details"])
        self.assertTrue({c["run"] for c in d["results"]} <= set(after))  # requests made after the fix only
        for c in d["results"]:  # removed: the error is back; with it: fixed; and a noise run without it
            self.assertEqual((c["without"]["failed_calls"], c["with"]["failed_calls"]), (3, 0))
            self.assertIn("noise", c)
        [job] = self.rows("SELECT * FROM job WHERE kind = 'ablate'")
        self.assertEqual((job["status"], job["sessions"], job["opportunity_key"]), ("done", t["sessions"], key))
        # the worker may also run other jobs it found (a draft of another row): each session counts once, on one counter
        ran = [j for j in self.rows("SELECT * FROM job") if j["id"] not in before_jobs]
        self.assertEqual(replay.used_this_week(self.conn()), used + sum(j["sessions"] for j in ran))
        self.assertEqual(len(self.calls()) - calls, sum(j["sessions"] for j in ran))
        arms = [c for c in self.calls()[calls:] if "--json-schema" not in c["argv"]]  # replays, not drafts
        self.assertEqual(len(arms), sum(j["sessions"] for j in ran if j["kind"] != "draft"))
        for c in arms:
            argv = c["argv"]
            sandbox = json.loads(argv[argv.index("--settings") + 1])["sandbox"]
            self.assertEqual(sandbox["network"], {"allowedDomains": [], "strictAllowlist": True})
            self.assertEqual(argv[argv.index("--setting-sources") + 1], "project")
            self.assertIn("--max-budget-usd", argv)
            self.assertTrue(Path(c["cwd"]).resolve().is_relative_to((self.data / "replays").resolve()))
        self.assertEqual((git(self.repo_path, "status", "--porcelain"), (self.repo_path / "CLAUDE.md").read_text()),
                         before)
        out = self.verify()
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)

    def test_its_result_is_shown_next_to_the_live_verdict_and_never_changes_it(self):
        key = self.applied(days_ago=20)
        self.work()
        self.digest()
        self.assertEqual(self.score(key)["verdict"], "Measuring")
        out = io.StringIO()
        with redirect_stdout(out):
            import query
            query.cmd_scorecard(self.conn(), type("A", (), {"change": None, "limit": 20})())
        text = out.getvalue()
        self.assertIn("Measuring", text)
        self.assertIn("Removing it brings the problem back in 2 of 2 cases, one try each", text)
        import card
        [entry] = [c for c in card.changes(self.conn()) if c["verdict"] == "Measuring"]
        self.assertTrue(any("Removing it brings the problem back" in x for x in entry["lines"]), entry["lines"])

    def test_a_claude_md_line_applied_with_apply_fix_is_tested_without_it_when_its_exact_text_is_known(self):
        key = self.applied_with_apply_fix(days_ago=20)
        self.assertEqual(self.score(key)["verdict"], "Measuring")
        self.assertEqual(self.rows("SELECT * FROM fix_draft WHERE applied_ts IS NOT NULL"), [])  # no draft applied
        self.work()
        [t] = self.ablations()
        self.assertEqual((t["opportunity_key"], t["result"]), (key, "helps"))
        self.assertEqual(json.loads(t["details"])["fix"], {"claude_md": LINE})

    def test_an_apply_fix_line_whose_exact_text_is_not_known_is_skipped_and_your_changes_says_so(self):
        long = "Create fixed.txt before running make test; " + "keep the release notes short and plain. " * 8
        self.assertGreater(len(long), 300)  # the store keeps 300 characters of a line: not its exact text
        key = self.applied_with_apply_fix(days_ago=20, line=long)
        self.work()
        self.assertEqual(self.ablations(), [])
        self.assertEqual(self.rows("SELECT * FROM job WHERE kind = 'ablate'"), [])
        import card
        [entry] = [c for c in card.changes(self.conn()) if c["verdict"] == "Measuring"]
        self.assertTrue(any(x.startswith("not tested without it:") for x in entry["lines"]), entry["lines"])

    def test_it_runs_once_per_fix(self):
        self.applied(days_ago=20)
        self.work()
        self.work()
        self.assertEqual(len(self.ablations()), 1)

    def test_it_does_not_run_past_the_weekly_limit(self):
        self.applied(days_ago=20)
        self.allow(replay.used_this_week(self.conn()) + 2)  # an ablation needs at least 5
        self.work()
        self.assertEqual(self.ablations(), [])
        self.assertEqual(self.rows("SELECT * FROM job WHERE kind = 'ablate'"), [])
        self.assertLessEqual(replay.used_this_week(self.conn()) + lab.reserved(self.conn()),
                             lab.offers.background_limit(self.conn()))
