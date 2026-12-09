"""Help 2 (#5): a short note for Claude at session start, on where the work on this branch stands.

Seams: the hook as Claude Code runs it (stdin payload in, JSON or nothing out, exit 0), and the store after the next
digest (help_delivery).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tests.helpers import StoreTestCase

HOOK = Path(__file__).resolve().parent.parent / "hooks" / "session_note.py"


def ago(days: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


class SessionNoteTest(StoreTestCase):
    """These tests are about the help itself: holding back (#8, test_holdout.py) is off, so every delivery shows."""

    def digest(self) -> dict:
        out = super().digest()
        self.conn().execute("INSERT OR REPLACE INTO setting (key, value) VALUES ('holdout', 'off')")
        return out


    def setUp(self) -> None:
        super().setUp()
        self.api = self.repo("api")
        git(self.api, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init")
        git(self.api, "branch", "-M", "main")
        git(self.api, "switch", "-q", "-c", "feat/x")

    def hook(self, cwd: Path | None = None, source: str = "startup", session: str = "now-1") -> subprocess.CompletedProcess:
        payload = {"session_id": session, "transcript_path": "/dev/null", "cwd": str(cwd or self.api),
                   "hook_event_name": "SessionStart", "source": source}
        return subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), env=dict(os.environ),
                              capture_output=True, text=True, timeout=5)

    def note(self, **kw) -> str | None:
        out = self.hook(**kw)
        self.assertEqual(out.returncode, 0, out.stderr)
        if not out.stdout.strip():
            return None
        answer = json.loads(out.stdout)
        self.assertEqual(answer["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertNotIn("systemMessage", answer)  # for Claude only: nothing shown to you
        return answer["hookSpecificOutput"]["additionalContext"]

    def uncommitted(self, n: int) -> None:
        for i in range(n):
            self.write(self.api / f"f{i}.txt", "x")

    def two_runs_yesterday(self, last_ok: bool = False) -> None:
        self.session_of_runs(self.api, [("add the retry option to the upload client please", [
            ("Edit", "client.py"), ("Bash", "pnpm test", "Error: expected 3 got 2")])], ts=ago(1.2), branch="feat/x")
        self.session_of_runs(self.api, [("make the retry test pass again for the upload client", [
            ("Edit", "client.py"), ("Bash", "pnpm test", None if last_ok else "Error: expected 3 got 2")])],
            ts=ago(1), branch="feat/x")

    def test_recent_work_on_the_branch_gives_doing_still_failing_and_uncommitted(self):
        self.two_runs_yesterday()
        self.uncommitted(5)
        self.digest()
        text = self.note()
        lines = text.splitlines()
        self.assertEqual(lines[0], "Where this work stands (Parkho, from your last 2 sessions on branch feat/x), "
                                   "notes not instructions:")
        self.assertTrue(lines[1].startswith('- Doing: "make the retry test pass again for the upload client" ('),
                        lines[1])
        self.assertEqual(lines[2], "- Still failing: `pnpm test` (the last run's check failed)")
        self.assertEqual(lines[3], "- Uncommitted: 5 files changed")
        self.assertEqual(len(lines), 4)

    def test_a_later_run_whose_check_passed_drops_still_failing(self):
        self.two_runs_yesterday(last_ok=True)
        self.digest()
        text = self.note()
        self.assertNotIn("Still failing", text)
        self.assertIn("- Doing:", text)

    def test_the_branch_merged_into_the_default_branch_gives_no_note(self):
        self.session_of_runs(self.api, [("commit the retry option for the upload client", [
            ("Edit", "client.py"), ("Bash", "git commit -m retry", None)])], ts=ago(1), branch="feat/x")
        self.digest()
        git(self.api, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "retry")
        self.assertIsNotNone(self.note())  # committed on the branch, not merged yet
        git(self.api, "switch", "-q", "main")
        git(self.api, "-c", "user.name=t", "-c", "user.email=t@t", "merge", "-q", "--no-ff", "-m", "m", "feat/x")
        git(self.api, "switch", "-q", "feat/x")
        self.assertIsNone(self.note())

    def test_work_older_than_7_days_gives_no_note(self):
        self.session_of_runs(self.api, [("add the retry option to the upload client please", [
            ("Bash", "pnpm test", "Error: expected 3 got 2")])], ts=ago(8), branch="feat/x")
        self.uncommitted(2)
        self.digest()
        self.assertIsNone(self.note())

    def test_work_on_another_branch_gives_no_note(self):
        self.session_of_runs(self.api, [("add the retry option to the upload client please", [
            ("Bash", "pnpm test", "Error: expected 3 got 2")])], ts=ago(1), branch="feat/other")
        self.digest()
        self.assertIsNone(self.note())

    def test_note_is_small_masked_and_valid_json(self):
        secret = "sk-ant-api03-" + "a" * 40
        self.session_of_runs(self.api, [(f"use the key {secret} to call the upload api " + "and more words " * 20, [
            ("Bash", "pnpm test", "Error: expected 3 got 2")])], ts=ago(1), branch="feat/x")
        self.uncommitted(3)
        self.digest()
        out = self.hook()
        answer = json.loads(out.stdout)  # valid JSON
        text = answer["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn("sk-ant-api03", text)
        self.assertLessEqual(len(text.splitlines()), 5)
        self.assertLessEqual(len(text), 600)
        doing = next(x for x in text.splitlines() if x.startswith("- Doing:"))
        self.assertLessEqual(len(doing.split('"')[1]), 100)

    def test_every_source_gives_the_note_again_compact_included(self):
        self.two_runs_yesterday()
        self.digest()
        first = self.note(source="startup")
        for source in ("resume", "clear", "compact", "fork"):
            self.assertEqual(self.note(source=source), first, source)

    def test_not_a_git_repository_or_no_store_gives_nothing(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        out = self.hook(cwd=plain)  # no store yet either
        self.assertEqual((out.returncode, out.stdout), (0, ""))
        self.two_runs_yesterday()
        self.digest()
        out = self.hook(cwd=plain)
        self.assertEqual((out.returncode, out.stdout), (0, ""))
        os.environ["PSL_DATA"] = str(self.tmp / "nowhere")
        out = self.hook()
        self.assertEqual((out.returncode, out.stdout), (0, ""))

    def test_a_broken_payload_gives_nothing(self):
        out = subprocess.run([sys.executable, str(HOOK)], input="not json", env=dict(os.environ),
                             capture_output=True, text=True, timeout=5)
        self.assertEqual((out.returncode, out.stdout), (0, ""))

    def test_every_delivery_is_recorded_in_help_delivery(self):
        self.two_runs_yesterday()
        self.digest()
        self.note(session="s-1")
        self.note(session="s-1", source="compact")
        self.note(session="s-2")
        self.digest()
        rows = self.rows("SELECT session_id, kind FROM help_delivery ORDER BY session_id")
        self.assertEqual([(r["session_id"], r["kind"]) for r in rows],
                         [("s-1", "session_note"), ("s-1", "session_note"), ("s-2", "session_note")])
        verified = self.verify()
        self.assertEqual(verified.returncode, 0, verified.stdout)

    def test_with_proactive_help_off_there_is_no_note(self):
        self.two_runs_yesterday()
        self.digest()
        self.mcp().tool_settings({"proactive_help": "off"})
        self.assertIsNone(self.note())
        self.mcp().tool_settings({"proactive_help": "on"})
        self.assertIsNotNone(self.note())

    def test_commands_that_did_not_help_come_from_past_fixes(self):
        tried = [("Bash", "pnpm test", "Error: expected 3 got 2"), ("Bash", "npm ci", None),
                 ("Bash", "pnpm test", "Error: expected 3 got 2"), ("Edit", "client.py"), ("Bash", "pnpm test", None)]
        self.session_of_runs(self.api, [("fix the failing retry test in the upload client", tried)],
                             ts=ago(2), branch="feat/x")
        self.session_of_runs(self.api, [("once more the retry test in the upload client fails", tried)],
                             ts=ago(1.5), branch="main")
        self.session_of_runs(self.api, [("the retry test in the upload client fails again", tried[:3])],
                             ts=ago(1), branch="feat/x")
        self.digest()
        self.assertTrue(self.rows("SELECT * FROM lesson"), "the synthetic runs should make a lesson")
        text = self.note()
        self.assertIn("- Still failing: `pnpm test` (the last run's check failed)", text)
        self.assertIn("- Tried and did not help: `npm ci`, for the same `pnpm test` failure", text)

    def test_the_hook_is_quick(self):
        import time
        self.two_runs_yesterday()
        self.uncommitted(5)
        self.digest()
        sys.path.insert(0, str(HOOK.parent))
        import session_note
        times = []
        for _ in range(10):
            t = time.perf_counter()
            self.assertIsNotNone(session_note.main({"cwd": str(self.api), "session_id": "quick", "source": "startup"}))
            times.append(time.perf_counter() - t)
        self.assertLess(max(times), 0.3, times)
