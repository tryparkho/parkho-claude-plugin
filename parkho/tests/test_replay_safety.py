"""PR #11 review fixes: a replay re-runs the recorded check only inside its own worktree, with pipefail, and never
lets Parkho's own hooks act inside a replay session.

No test starts a real `claude -p`: run_job takes a fake runner (tests/test_replay_paired.py)."""
from __future__ import annotations

import json
import os
import random
import subprocess
import sys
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

    # ------------------------------------------------------------ pipes fail when the tests fail

    def test_a_piped_check_fails_when_its_tests_fail(self):
        repo, key = self.store_with_check("make test | tail -5")
        t = self.run_paired(key, FakeClaude())
        self.assertEqual([c["without"]["check_ok"] for c in t["details"]["results"]], [False, False, False])
        self.assertEqual([c["with"]["check_ok"] for c in t["details"]["results"]], [True, True, True])
