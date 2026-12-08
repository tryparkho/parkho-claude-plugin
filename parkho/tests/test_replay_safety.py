"""PR #11 review fixes: a replay re-runs the recorded check only inside its own worktree, with pipefail, and never
lets Parkho's own hooks act inside a replay session.

No test starts a real `claude -p`: run_job takes a fake runner (tests/test_replay_paired.py)."""
from __future__ import annotations

import json
import os
import random
import subprocess
import sys
import time
from pathlib import Path

from tests.helpers import StoreTestCase
from tests.test_replay_paired import FIX_LINE, REQUEST, FakeClaude, git

HOOKS = Path(__file__).resolve().parent.parent / "hooks"


class ReplaySafetyTest(StoreTestCase):
    def setUp(self) -> None:
        super().setUp()
        os.environ["PSL_REPLAY_NO_SPAWN"] = "1"
        self.addCleanup(os.environ.pop, "PSL_REPLAY_NO_SPAWN", None)
        os.environ["PSL_CLAUDE_BIN"] = "/nonexistent/claude"

    def store_with_check(self, check: str) -> tuple[Path, str]:
        """A committed repository whose `make test` leaves ran.txt where it runs and passes only with fixed.txt, and 3
        runs of the same request whose last check was `check` ({repo} is the checkout's path)."""
        repo = self.repo("api")
        self.write(repo / "Makefile", "test:\n\ttouch ran.txt\n\ttest -f fixed.txt\n")
        self.write(repo / "CLAUDE.md", "# api\n")
        git(repo, "add", ".")
        git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
        for day in (1, 2, 3):
            self.session(repo, ts=f"2026-12-0{day}T10:00:00Z", prompt=REQUEST, command=check.format(repo=repo),
                         error="Error: missing fixed.txt")
        self.digest()
        key = self.rows("SELECT opportunity_key FROM opportunity WHERE signal = 'same_request'")[0]["opportunity_key"]
        return repo, key

    def run_paired(self, key: str, fake: FakeClaude) -> dict:
        import replay
        self.mcp().tool_settings({"weekly_test_sessions": 20})
        [tid] = replay.start(self.conn(), self.data, key, None, ["paired"], fix={"claude_md": FIX_LINE})
        replay.run_job(self.data, [tid], runner=fake, rng=random.Random(1))
        t = self.rows("SELECT * FROM test_run WHERE id = ?", tid)[0]
        t["details"] = json.loads(t["details"])
        return t

    # ------------------------------------------------------------ the check runs in the worktree

    def test_a_check_that_cds_into_the_checkout_runs_in_the_worktree_instead(self):
        repo, key = self.store_with_check("cd {repo} && make test")
        t = self.run_paired(key, FakeClaude())
        self.assertEqual(t["result"], "helps", t["details"].get("error"))
        self.assertEqual([c["with"]["check_ok"] for c in t["details"]["results"]], [True, True, True])
        self.assertFalse((repo / "ran.txt").exists(), "the check ran in your checkout")
        self.assertEqual(git(repo, "status", "--porcelain"), "")

    def test_a_check_reaching_outside_the_checkout_is_refused_and_never_run(self):
        elsewhere = self.repo("other")
        self.write(elsewhere / "Makefile", "test:\n\ttouch ran.txt\n")
        repo, key = self.store_with_check(f"cd {elsewhere} && make test")
        import replay
        p = replay.plan(self.conn(), key, fix={"claude_md": FIX_LINE})
        case = p["paired"]["cases"][0]
        self.assertIsNone(case["check"])
        self.assertIn("outside", case["check_refused"])
        self.assertTrue(p["paired"]["judge"])  # no case has a check it may run
        shown = self.mcp().TOOLS["test_plan"][2]({"ref": key, "fix": {"claude_md": FIX_LINE}})
        self.assertIn("check: (not re-run: the check reaches outside the checkout", shown)
        self.run_paired(key, FakeClaude())
        self.assertFalse((elsewhere / "ran.txt").exists(), "the check ran outside the worktree")

    def test_home_and_parent_paths_are_refused(self):
        import replay
        for check in ("cd ~/other && make test", "cd $HOME/x && make test", "cd ../other && make test",
                      "make test > /tmp/out.txt"):
            with self.subTest(check=check), self.assertRaises(replay.Refused):
                replay.confine_check(check, "/r/api", Path("/store/replays/t1/0-with"))

    def test_paths_into_the_checkout_are_rewritten_and_dev_null_is_fine(self):
        import replay
        folder = Path("/store/replays/t1/0-with")
        self.assertEqual(replay.confine_check("cd /r/api/web && npm test 2>/dev/null", "/r/api", folder),
                         "cd /store/replays/t1/0-with/web && npm test 2>/dev/null")
        with self.assertRaises(replay.Refused):  # a sibling folder whose name starts the same is outside
            replay.confine_check("cd /r/api-old && npm test", "/r/api", folder)

    # ------------------------------------------------------------ replay sessions are marked, so Parkho's hooks stay silent

    def test_every_session_a_replay_starts_is_marked_as_a_replay(self):
        import hook_io
        import replay
        fake = self.write(self.tmp / "fake-claude", "#!/bin/sh\nprintf '{\"type\":\"result\",\"marked\":\"%s\"}\\n' "
                                                    f"\"${hook_io.REPLAY_ENV}\"\n")
        fake.chmod(0o755)
        events, ended = replay.stream([str(fake)], self.tmp, 10)
        self.assertEqual((ended, events[0]["marked"]), ("finished", "1"))

    def test_the_digest_hook_does_nothing_in_a_replay_session(self):
        import hook_io
        env = {**os.environ, hook_io.REPLAY_ENV: "1"}
        p = subprocess.run([sys.executable, str(HOOKS / "digest.py")], input=json.dumps(
            {"session_id": "replay", "hook_event_name": "SessionStart", "cwd": str(self.tmp)}), env=env,
            capture_output=True, text=True, timeout=10)
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))  # outside a replay: the welcome line
        self.assertFalse(self.data.exists(), "no digest started, no welcome recorded")

    def test_a_check_that_hangs_is_stopped_with_everything_it_started(self):
        import replay
        old = replay.CHECK_TIMEOUT_S
        replay.CHECK_TIMEOUT_S = 1
        self.addCleanup(setattr, replay, "CHECK_TIMEOUT_S", old)
        started = time.monotonic()
        self.assertFalse(replay.run_check("sleep 30 | cat", self.tmp))
        self.assertLess(time.monotonic() - started, 10)

    # ------------------------------------------------------------ git runs only in the replay's own worktree

    def test_a_replay_in_a_folder_with_no_repository_never_runs_git_in_one_around_the_store(self):
        plain = self.tmp / "notes"
        plain.mkdir()
        for day in (1, 2, 3):
            self.session(plain, ts=f"2026-12-0{day}T10:00:00Z", prompt=REQUEST, command=None)
        self.digest()
        key = self.rows("SELECT opportunity_key FROM opportunity WHERE signal = 'same_request'")[0]["opportunity_key"]
        git(self.tmp, "init", "-q")  # the store sits inside a repository (a home folder kept in git, say)
        t = self.run_paired(key, FakeClaude(judge_answer="A"))
        self.assertNotEqual(t["result"], "error", t["details"].get("error"))
        self.assertEqual(git(self.tmp, "ls-files"), "", "git add ran in the repository around the store")

    def test_a_commit_that_cannot_be_checked_out_is_an_error_not_an_empty_folder(self):
        repo, key = self.store_with_check("make test")
        self.conn().execute("UPDATE run SET start_commit = ?", ("0" * 40,))
        t = self.run_paired(key, FakeClaude())
        self.assertEqual(t["result"], "error")
        self.assertIn("could not check out", t["details"]["error"])

    def test_a_no_skill_run_that_cannot_start_is_recorded_as_an_error_and_the_job_goes_on(self):
        import replay
        repo, key = self.store_with_check("make test")
        self.mcp().tool_settings({"weekly_test_sessions": 20})
        first = replay.start(self.conn(), self.data, key, None, ["no_skill"])
        second = replay.start(self.conn(), self.data, key, None, ["no_skill"])
        self.conn().execute("UPDATE run SET start_commit = ?", ("0" * 40,))
        replay.run_job(self.data, first + second, runner=FakeClaude())
        results = [r["result"] for r in self.rows("SELECT result FROM test_run ORDER BY started")]
        self.assertEqual(results, ["error", "error"])
        self.assertIn("could not check out", json.loads(self.rows("SELECT details FROM test_run")[0]["details"])["error"])

    def test_the_judge_gets_no_tools_and_no_replay_gets_your_mcp_servers(self):
        repo, key = self.store_with_check("echo no check here")  # no case has a check: the judge runs
        fake = FakeClaude()
        self.run_paired(key, fake)
        judges = [c["args"] for c in fake.calls if c.get("judge")]
        self.assertTrue(judges)
        for args in judges:
            self.assertEqual(args[args.index("--tools") + 1], "", "the judge reads two answers; it needs no tool")
        for c in fake.calls:
            self.assertIn("--strict-mcp-config", c["args"])

    # ------------------------------------------------------------ pipes fail when the tests fail

    def test_a_piped_check_fails_when_its_tests_fail(self):
        repo, key = self.store_with_check("make test | tail -5")
        t = self.run_paired(key, FakeClaude())
        self.assertEqual([c["without"]["check_ok"] for c in t["details"]["results"]], [False, False, False])
        self.assertEqual([c["with"]["check_ok"] for c in t["details"]["results"]], [True, True, True])
