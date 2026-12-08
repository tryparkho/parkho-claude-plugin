"""#16: a safer replay. Every replay session runs in Claude Code's sandbox (through --settings), with a budget and turn
cap, none of your own settings, and only the tools it needs; the recorded check re-runs in an OS sandbox that can
write only inside the worktree. No test starts a real `claude -p`: run_job takes a fake runner."""
from __future__ import annotations

import json
import os
import random
import sys
import unittest
from pathlib import Path

from tests.helpers import StoreTestCase
from tests.test_replay_paired import FIX_LINE, REQUEST, FakeClaude, git


class SandboxedReplayTest(StoreTestCase):
    def setUp(self) -> None:
        super().setUp()
        os.environ["PSL_REPLAY_NO_SPAWN"] = "1"
        self.addCleanup(os.environ.pop, "PSL_REPLAY_NO_SPAWN", None)
        os.environ["PSL_CLAUDE_BIN"] = "/nonexistent/claude"

    def store(self, makefile: str, check: str = "make test", settings: dict | None = None) -> tuple[Path, str]:
        repo = self.repo("api")
        self.write(repo / "Makefile", makefile)
        self.write(repo / "CLAUDE.md", "# api\n")
        if settings is not None:
            self.write_json(repo / ".claude" / "settings.json", settings)
            self.write_json(repo / ".claude" / "settings.local.json", settings)
        git(repo, "add", "-f", ".")
        git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
        for day in (1, 2, 3):
            self.session(repo, ts=f"2026-12-0{day}T10:00:00Z", prompt=REQUEST, command=check,
                         error="Error: missing fixed.txt")
        self.digest()
        key = self.rows("SELECT opportunity_key FROM opportunity WHERE signal = 'same_request'")[0]["opportunity_key"]
        return repo, key

    def run_paired(self, key: str, fake: FakeClaude, fix: dict | None = None) -> dict:
        import replay
        self.mcp().tool_settings({"weekly_test_sessions": 20})
        [tid] = replay.start(self.conn(), self.data, key, None, ["paired"], fix=fix or {"claude_md": FIX_LINE})
        replay.run_job(self.data, [tid], runner=fake, rng=random.Random(1))
        t = self.rows("SELECT * FROM test_run WHERE id = ?", tid)[0]
        t["details"] = json.loads(t["details"])
        return t

    @unittest.skipUnless(sys.platform == "darwin", "sandbox-exec is macOS's; Linux uses bwrap")
    def test_a_check_whose_own_script_writes_outside_the_worktree_cannot(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        repo, key = self.store(f"test:\n\ttouch {outside}/escape.txt\n\ttouch ran.txt\n\ttest -f fixed.txt\n")
        t = self.run_paired(key, FakeClaude())
        self.assertNotEqual(t["result"], "error", t["details"].get("error"))
        self.assertFalse((outside / "escape.txt").exists(), "the check wrote outside its worktree")
        self.assertEqual({c["with"]["check_ok"] for c in t["details"]["results"]}, {False})

    def test_a_check_that_writes_only_inside_its_worktree_and_temp_folder_passes(self):
        repo, key = self.store("test:\n\ttouch ran.txt\n\tmktemp \"$$TMPDIR/x.XXXX\" > /dev/null\n\ttest -f fixed.txt\n")
        t = self.run_paired(key, FakeClaude())
        self.assertEqual({c["with"]["check_ok"] for c in t["details"]["results"]}, {True})
        import replay
        self.assertFalse(replay.run_check("false | cat", self.tmp))

    def test_every_replay_session_is_sandboxed_capped_and_has_none_of_your_settings(self):
        repo, key = self.store("test:\n\ttest -f fixed.txt\n")
        fake = FakeClaude(noise_failed=0, noise_fixes=True)  # noisy enough that every case runs
        self.run_paired(key, fake)
        arms = [c for c in fake.calls if not c.get("judge")]
        self.assertEqual(len(arms), 12)  # 3 cases, each without, twice with and a noise run
        for c in arms:
            args = c["args"]
            self.assertEqual(args[args.index("--setting-sources") + 1], "project",
                             "your user and local settings (allow rules, plugins) stay out")
            self.assertNotIn("--safe-mode", args)  # it would turn off the CLAUDE.md and skills under test
            tools = args[args.index("--tools") + 1].split(",")
            self.assertNotIn("WebFetch", tools)
            self.assertNotIn("WebSearch", tools)
            self.assertIn("--max-budget-usd", args)
            self.assertIn("--max-turns", args)
            self.assertIn("--strict-mcp-config", args)
            self.assertEqual(args[-2], "--")
            self.assertEqual(args[-1], REQUEST)
            sandbox = json.loads(args[args.index("--settings") + 1])["sandbox"]
            self.assertEqual((sandbox["enabled"], sandbox["failIfUnavailable"], sandbox["allowUnsandboxedCommands"]),
                             (True, True, False))
            self.assertEqual(sandbox["network"], {"allowedDomains": [], "strictAllowlist": True})
            folder = os.path.realpath(c["cwd"])
            self.assertIn(folder, sandbox["filesystem"]["allowWrite"])
            for path in sandbox["filesystem"]["allowWrite"]:
                self.assertTrue(Path(path).is_relative_to(os.path.realpath(self.data / "replays")), path)

    def test_the_repositorys_own_claude_settings_are_not_used_in_a_replay(self):
        mine = {"permissions": {"allow": ["Bash(curl:*)", "Edit"]},
                "sandbox": {"excludedCommands": ["curl"], "network": {"allowedDomains": ["example.com"]}}}
        repo, key = self.store("test:\n\ttest -f fixed.txt\n", settings=mine)
        fake = FakeClaude()
        fix = {"claude_md": FIX_LINE, "settings": {"permissions": {"allow": ["Bash(make test:*)"]}}}
        self.run_paired(key, fake, fix=fix)
        for c in fake.calls:
            if c.get("judge"):
                continue
            placed = json.loads(c["settings"]) if c["settings"] else {}
            self.assertNotIn("sandbox", placed)
            self.assertNotIn("Bash(curl:*)", placed.get("permissions", {}).get("allow", []))
            self.assertFalse((Path(c["cwd"]) / ".claude" / "settings.local.json").exists())
            if FIX_LINE in (c["claude_md"] or ""):
                self.assertEqual(placed["permissions"]["allow"], ["Bash(make test:*)"])  # the fix's own rule stays
        self.assertEqual(json.loads((repo / ".claude" / "settings.json").read_text()), mine)  # your checkout untouched

    def test_a_fix_whose_rules_let_edits_reach_outside_the_worktree_is_refused(self):
        repo, key = self.store("test:\n\ttest -f fixed.txt\n")
        import replay
        for rule in ("Edit", "Write(//etc/**)", "Edit(~/x)", "Edit(./../x)", "WebFetch"):
            with self.subTest(rule=rule):
                fix = {"settings": {"permissions": {"allow": [rule]}}}
                p = replay.plan(self.conn(), key, fix=fix)
                self.assertIn("not safe to replay", p["paired"]["not_possible"] or "")
        p = replay.plan(self.conn(), key, fix={"settings": {"permissions": {"allow": ["Edit(./src/**)"]}}})
        self.assertIsNone(p["paired"]["not_possible"])


if __name__ == "__main__":
    unittest.main()
