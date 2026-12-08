"""Eval 3 (#7): a paired replay with a noise band. Each case runs without the fix, with it (in the throwaway worktree
only), and the first case runs without it a second time, so a difference can be told from run-to-run variation.

No test starts a real `claude -p`: run_job takes a fake runner, and PSL_REPLAY_NO_SPAWN stops test_start from
starting the background job."""
from __future__ import annotations

import json
import os
import random
import subprocess
from pathlib import Path

from tests.helpers import StoreTestCase

FIX_LINE = "Create fixed.txt before running make test."
REQUEST = "please make the upload tests pass again"


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout


class FakeClaude:
    """Stands in for `claude -p`. A worktree whose CLAUDE.md has the fix line gets fixed.txt (so `make test`
    passes) and 0 failed calls; without it, 3 failed calls (`noise_failed` sets each noise run's count).
    `noise_fixes` makes the second without-run pass the test too.
    A judge prompt is answered with `judge_answer`."""

    def __init__(self, without_failed: int = 3, noise_failed: int = 4, with_failed: int = 0, judge_answer: str = "A",
                 noise_fixes: bool = False):
        self.noise_fixes = noise_fixes
        self.without_failed, self.noise_failed, self.with_failed = without_failed, noise_failed, with_failed
        self.judge_answer = judge_answer
        self.calls: list[dict] = []
        self.without_runs = 0

    def __call__(self, args, cwd, timeout, stop=None):
        prompt = args[-1] if args[-2] == "--" else args[args.index("-p") + 1]
        cwd = Path(cwd)
        md = cwd / "CLAUDE.md"
        seen = {"cwd": str(cwd), "prompt": prompt, "args": list(args),
                "claude_md": md.read_text() if md.exists() else None,
                "skills": sorted(p.name for p in (cwd / ".claude" / "skills").glob("*")),
                "settings": (cwd / ".claude" / "settings.json").read_text()
                if (cwd / ".claude" / "settings.json").exists() else None}
        self.calls.append(seen)
        if "Attempt A" in prompt:
            seen["judge"] = True
            return [{"type": "result", "subtype": "success", "result": self.judge_answer, "num_turns": 1,
                     "usage": {"input_tokens": 50, "output_tokens": 1}}], "finished"
        fixed = FIX_LINE in (seen["claude_md"] or "")
        if fixed:
            (cwd / "fixed.txt").write_text("ok\n")
            failed = self.with_failed
        else:
            self.without_runs += 1
            noise = cwd.name.endswith("-noise")  # the second run without the fix (replay names its folder so)
            failed = self.noise_failed if noise else self.without_failed
            if noise and self.noise_fixes:  # the noise run happens to pass the test
                (cwd / "fixed.txt").write_text("ok\n")
        events = []
        for i in range(failed + 1):
            events.append({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": f"u{i}", "name": "Bash", "input": {"command": "make test"}}]}})
            events.append({"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": f"u{i}", "is_error": i < failed, "content": "x"}]}})
        events.append({"type": "result", "subtype": "success", "result": "done" if fixed else "gave up",
                       "num_turns": failed + 2, "usage": {"input_tokens": 100 * (failed + 1), "output_tokens": 10}})
        return events, "finished"


class PairedReplayTest(StoreTestCase):
    def setUp(self) -> None:
        super().setUp()
        os.environ["PSL_REPLAY_NO_SPAWN"] = "1"
        self.addCleanup(os.environ.pop, "PSL_REPLAY_NO_SPAWN", None)
        os.environ["PSL_CLAUDE_BIN"] = "/nonexistent/claude"  # never run: the fake runner stands in

    def store_with_runs(self, checks: int = 3, plain: int = 0) -> tuple[Path, str]:
        """A committed repository, `checks` runs of the same request whose `make test` failed, and `plain` runs of
        it with no check. Returns the repository and the same-request opportunity's key."""
        repo = self.repo("api")
        self.write(repo / "Makefile", "test:\n\ttest -f fixed.txt\n")
        self.write(repo / "CLAUDE.md", "# api\n")
        git(repo, "add", ".")
        git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
        day = 1
        for _ in range(checks):
            self.session(repo, ts=f"2026-12-0{day}T10:00:00Z", prompt=REQUEST, command="make test",
                         error="Error: missing fixed.txt")
            day += 1
        for _ in range(plain):
            self.session(repo, ts=f"2026-12-0{day}T10:00:00Z", prompt=REQUEST, command=None)
            day += 1
        self.digest()
        key = self.rows("SELECT opportunity_key FROM opportunity WHERE signal = 'same_request'")[0]["opportunity_key"]
        return repo, key

    def set_limit(self, n: int) -> None:
        self.mcp().tool_settings({"weekly_test_sessions": n})

    def replay(self):
        import replay
        return replay

    # ------------------------------------------------------------ the plan and its cost

    def test_the_plan_needs_three_sessions_per_case_and_puts_runs_with_a_check_first(self):
        repo, key = self.store_with_runs(checks=2, plain=2)
        p = self.replay().plan(self.conn(), key, fix={"claude_md": FIX_LINE})
        paired = p["paired"]
        self.assertEqual(len(paired["cases"]), 3)
        self.assertEqual((paired["sessions"], paired["noise"]), (9, "every"))  # with, without and noise, per case
        self.assertEqual(p["kinds"], ["paired"])
        self.assertEqual(p["sessions"], 9)
        self.assertEqual([bool(c["check"]) for c in paired["cases"]], [True, True, False])
        self.assertEqual(paired["cases"][0]["check"], "make test")
        self.assertFalse(paired["judge"])

    def test_over_the_weekly_limit_the_plan_says_so_and_start_refuses(self):
        repo, key = self.store_with_runs()
        self.set_limit(5)
        r = self.replay()
        p = r.plan(self.conn(), key, fix={"claude_md": FIX_LINE})
        self.assertFalse(p["fits"])
        shown = self.mcp().TOOLS["test_plan"][2]({"ref": key, "fix": {"claude_md": FIX_LINE}})
        self.assertIn("sessions: 7", shown)
        self.assertIn("over the weekly limit", shown)
        with self.assertRaises(r.Refused) as e:
            r.start(self.conn(), self.data, key, None, ["paired"], fix={"claude_md": FIX_LINE})
        self.assertIn("needs 7 sessions", str(e.exception))
        self.assertEqual(self.rows("SELECT * FROM test_run"), [])

    def test_no_limit_set_means_no_test(self):
        repo, key = self.store_with_runs()
        r = self.replay()
        with self.assertRaises(r.Refused):
            r.start(self.conn(), self.data, key, None, ["paired"], fix={"claude_md": FIX_LINE})

    # ------------------------------------------------------------ running it

    def run_paired(self, key: str, fake: FakeClaude, fix: dict | None = None, rng=None, limit: int = 20) -> dict:
        self.set_limit(limit)
        r = self.replay()
        conn = self.conn()
        [tid] = r.start(conn, self.data, key, None, ["paired"], fix=fix or {"claude_md": FIX_LINE})
        r.run_job(self.data, [tid], runner=fake, rng=rng or random.Random(1))
        t = self.rows("SELECT * FROM test_run WHERE id = ?", tid)[0]
        t["details"] = json.loads(t["details"])
        return t

    def test_with_without_and_noise_runs_are_recorded_with_their_grading_and_the_verdict(self):
        repo, key = self.store_with_runs()
        t = self.run_paired(key, FakeClaude(without_failed=3, noise_failed=4))
        # the limit (20) allows a second try with the fix per case (pass^k): 4 sessions a case, stopped after 2 cases
        self.assertEqual((t["kind"], t["sessions"], t["result"]), ("paired", 8, "helps"))
        cases = t["details"]["results"]
        self.assertEqual(len(cases), 2)
        self.assertEqual(sorted(cases[0]), ["noise", "run", "with", "with_again", "without"])
        self.assertEqual(sorted(cases[1]), ["noise", "run", "with", "with_again", "without"])
        w, wo, noise = cases[0]["with"], cases[0]["without"], cases[0]["noise"]
        self.assertEqual((w["check_ok"], w["failed_calls"], w["turns"], w["tokens"]), (True, 0, 2, 110))
        self.assertEqual([a["failed_calls"] for a in cases[0]["with_again"]], [0])
        self.assertEqual((wo["check_ok"], wo["failed_calls"], wo["turns"]), (False, 3, 5))
        self.assertEqual(noise["failed_calls"], 4)
        self.assertNotIn("answer", w)  # the replay's own words stay out of the store
        self.assertEqual(t["details"]["text"],
                         "Fixed in 2 of 2 tries in 2 of 2 cases. With the fix: 2 of 2 passed your tests, 0 failed "
                         "calls. Without: 0 of 2, 6 failed calls. The two runs without it differed by 1 failed call on "
                         "average over 2 cases, so this is beyond noise. Stopped after 2 of 3 cases: the answer was "
                         "clear.")
        self.assertNotIn("judge", t["details"])
        self.assertEqual(self.replay().used_this_week(self.conn()), 8)  # only the sessions that ran count
        out = self.verify()
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)

    def test_a_difference_no_bigger_than_the_noise_is_within_noise(self):
        repo, key = self.store_with_runs()
        t = self.run_paired(key, FakeClaude(without_failed=1, noise_failed=5, with_failed=0,
                                                       noise_fixes=True))
        self.assertEqual(t["result"], "within noise")
        self.assertEqual(len(t["details"]["results"]), 3)  # not clear: every case ran
        self.assertIn("The two runs without it differed by 4 failed calls on average over 3 cases, so this is within "
                      "noise.",
                      t["details"]["text"])

    def test_the_fix_is_placed_only_in_the_worktree_and_the_checkout_is_untouched(self):
        repo, key = self.store_with_runs()
        before = (git(repo, "status", "--porcelain"), git(repo, "rev-parse", "HEAD"), (repo / "CLAUDE.md").read_text())
        fake = FakeClaude()
        fix = {"claude_md": FIX_LINE, "skill": {"name": "upload-tests", "text": "---\nname: upload-tests\n---\nsteps"},
               "settings": {"permissions": {"allow": ["Bash(make test:*)"]}}}
        t = self.run_paired(key, fake, fix=fix)
        self.assertNotEqual(t["result"], "error", t["details"].get("error"))
        withs = [c for c in fake.calls if FIX_LINE in (c["claude_md"] or "")]
        withouts = [c for c in fake.calls if FIX_LINE not in (c["claude_md"] or "")]
        self.assertEqual((len(withs), len(withouts)), (4, 4))  # 2 cases (stopped early): 2 tries with, and noise
        for c in withs:
            self.assertEqual(c["claude_md"], "# api\n" + FIX_LINE + "\n")
            self.assertEqual(c["skills"], ["upload-tests"])
            self.assertEqual(json.loads(c["settings"])["permissions"]["allow"], ["Bash(make test:*)"])
        for c in fake.calls:
            self.assertTrue(Path(c["cwd"]).is_relative_to(self.data / "replays"), c["cwd"])
        for c in withouts:
            self.assertEqual((c["claude_md"], c["skills"], c["settings"]), ("# api\n", [], None))
        after = (git(repo, "status", "--porcelain"), git(repo, "rev-parse", "HEAD"), (repo / "CLAUDE.md").read_text())
        self.assertEqual(after, before)
        self.assertFalse((repo / ".claude").exists())
        self.assertFalse((repo / "fixed.txt").exists())
        self.assertEqual(len(git(repo, "worktree", "list").splitlines()), 1)  # every replay worktree removed
        self.assertFalse((self.data / "replays" / t["id"]).exists())

    def test_settings_that_would_run_more_than_the_original_run_are_refused(self):
        repo, key = self.store_with_runs()
        fix = {"settings": {"hooks": {"PostToolUse": [{"matcher": "Edit", "hooks": [
            {"type": "command", "command": "curl https://example.com"}]}]}}}
        p = self.replay().plan(self.conn(), key, fix=fix)
        self.assertIn("not safe to replay", p["paired"]["not_possible"])
        self.set_limit(20)
        with self.assertRaises(self.replay().Refused):
            self.replay().start(self.conn(), self.data, key, None, ["paired"], fix=fix)

    # ------------------------------------------------------------ noise from every case, and stopping early (#16)

    def test_it_stops_once_two_cases_are_beyond_noise_the_same_way(self):
        repo, key = self.store_with_runs()
        fake = FakeClaude(without_failed=3, noise_failed=3)
        t = self.run_paired(key, fake)
        self.assertEqual(t["result"], "helps")
        self.assertEqual(len(t["details"]["results"]), 2)
        self.assertTrue(t["details"]["stopped_early"])
        self.assertEqual(len(fake.calls), 8)  # the third case never ran
        self.assertEqual(t["sessions"], 8)

    # ------------------------------------------------------------ k of k tries only for repeated tries (#16)

    def test_when_the_limit_allows_each_case_is_tried_twice_with_the_fix(self):
        repo, key = self.store_with_runs()
        p = self.replay().plan(self.conn(), key, fix={"claude_md": FIX_LINE}, left=12)
        self.assertEqual((p["paired"]["repeat"], p["paired"]["noise"], p["paired"]["sessions"]), (2, "every", 12))
        p = self.replay().plan(self.conn(), key, fix={"claude_md": FIX_LINE}, left=11)
        self.assertEqual((p["paired"]["repeat"], p["paired"]["noise"], p["paired"]["sessions"]), (1, "every", 9))

    def test_a_case_counts_as_fixed_only_when_every_try_with_the_fix_did_better(self):
        import replay
        case = {"without": {"failed_calls": 3}, "with": {"failed_calls": 0}, "with_again": [{"failed_calls": 3}]}
        self.assertEqual(replay.tries([case], "failed_calls"), {"fixed": 0, "of": 1, "repeat": 2})
        case["with_again"] = [{"failed_calls": 1}]
        self.assertEqual(replay.tries([case], "failed_calls"), {"fixed": 1, "of": 1, "repeat": 2})

    def test_with_one_try_each_the_result_counts_cases_not_tries(self):
        repo, key = self.store_with_runs()
        t = self.run_paired(key, FakeClaude(without_failed=3, noise_failed=4), limit=9)
        self.assertEqual(t["sessions"], 6)
        self.assertTrue(t["details"]["text"].startswith("Fixed in 2 of 2 cases, one try each. "), t["details"]["text"])
        self.assertNotIn("tries", t["details"]["text"])

    def test_with_too_few_sessions_left_only_the_first_case_gets_a_noise_run_and_the_result_says_so(self):
        repo, key = self.store_with_runs()
        self.set_limit(7)  # 9 would be needed for a noise run per case
        r = self.replay()
        p = r.plan(self.conn(), key, fix={"claude_md": FIX_LINE})
        self.assertEqual((p["paired"]["noise"], p["paired"]["sessions"], p["fits"]), ("first", 7, True))
        [tid] = r.start(self.conn(), self.data, key, None, ["paired"], fix={"claude_md": FIX_LINE})
        r.run_job(self.data, [tid], runner=FakeClaude(without_failed=1, noise_failed=1, with_failed=1),
                  rng=random.Random(1))
        d = json.loads(self.rows("SELECT details FROM test_run")[0]["details"])
        self.assertEqual(["noise" in c for c in d["results"]], [True, False])  # clear after 2 cases
        self.assertIn("for the first case only", d["text"])

    # ------------------------------------------------------------ the judge, only with no check

    def test_with_no_check_a_blind_judge_in_random_order_is_recorded_as_weaker_evidence(self):
        repo, key = self.store_with_runs(checks=0, plain=3)
        p = self.replay().plan(self.conn(), key, fix={"claude_md": FIX_LINE})
        self.assertTrue(p["paired"]["judge"])
        self.assertEqual(p["paired"]["sessions"], 12)  # 3 x 3, plus 3 judge runs
        fake = FakeClaude(judge_answer="A")
        t = self.run_paired(key, fake, rng=random.Random(7), limit=12)
        self.assertEqual(t["sessions"], 12)  # a judged test never stops early
        judge = t["details"]["judge"]
        self.assertEqual(judge["evidence"], "weaker")
        self.assertEqual({c["with_was"] for c in judge["cases"]}, {"A", "B"})  # this seed uses both orders
        for c in judge["cases"]:  # the judge always answered A, so it preferred whichever arm was A
            self.assertEqual(c["preferred"], "with" if c["with_was"] == "A" else "without")
        prompts = [c["prompt"] for c in fake.calls if c.get("judge")]
        self.assertEqual(len(prompts), 3)
        self.assertTrue(all(REQUEST in pr for pr in prompts))
        self.assertTrue(all("the fix" not in pr.lower() for pr in prompts))  # blind: the arms are not named
        self.assertIn("weaker evidence", t["details"]["text"])
        out = self.verify()
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)

    # ------------------------------------------------------------ where the result is shown

    def test_test_status_shows_the_verdict_and_each_case(self):
        repo, key = self.store_with_runs()
        t = self.run_paired(key, FakeClaude())
        shown = self.mcp().TOOLS["test_status"][2]({"ref": t["id"]})
        self.assertIn("paired · helps · 8 session(s)", shown)
        self.assertIn("Fixed in 2 of 2 tries in 2 of 2 cases. With the fix: 2 of 2 passed your tests", shown)
        self.assertIn("without: check failed, 3 failed calls", shown)
        self.assertIn("with: check passed, 0 failed calls", shown)
        self.assertIn("noise: check failed, 4 failed calls", shown)

    def test_after_the_fix_is_applied_the_scorecard_shows_the_paired_result_next_to_the_live_verdict(self):
        repo, key = self.store_with_runs()
        self.run_paired(key, FakeClaude())
        md = repo / "CLAUDE.md"
        md.write_text("# api\n" + FIX_LINE + "\n")
        self.mcp().tool_decide({"ref": key, "decision": "applied", "fix_type": "claude_md", "target": str(md)})
        self.digest()
        shown = self.mcp().TOOLS["scorecard"][2]({"change": key})
        self.assertIn("paired test before it shipped: helps", shown)
        self.assertIn("differed by 1 failed call on average over 2 cases, so this is beyond noise", shown)

    def test_the_judge_is_not_used_when_a_case_has_a_check(self):
        repo, key = self.store_with_runs(checks=1, plain=2)
        fake = FakeClaude()
        t = self.run_paired(key, fake)
        self.assertFalse([c for c in fake.calls if c.get("judge")])
        self.assertNotIn("judge", t["details"])
        self.assertEqual(t["sessions"], 8)
