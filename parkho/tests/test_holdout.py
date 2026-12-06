"""Eval 4 (#8): Parkho holds back 1 in 10 of its own help at random, and the scorecard compares the two arms."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

from tests.helpers import StoreTestCase
from tests.test_lesson import ERROR, FAIL, FIX, PASS
from tests.test_session_note import ago, git

import hook_io
import lessons

HOOKS = Path(__file__).resolve().parent.parent / "hooks"


def sessions(kind: str, key: str, held: bool, n: int = 1) -> list[str]:
    """The first n session ids whose delivery of this help is held back (or not)."""
    out, i = [], 0
    while len(out) < n:
        if hook_io.held_back(f"s{i}", kind, key) == held:
            out.append(f"s{i}")
        i += 1
    return out


class HoldBackChoiceTest(unittest.TestCase):
    def test_about_one_in_ten_of_1000_deliveries_is_held_back(self):
        held = sum(hook_io.held_back(f"session-{i}", "fix_memory", f"key-{i % 7}") for i in range(1000))
        self.assertGreaterEqual(held, 70)
        self.assertLessEqual(held, 130)

    def test_the_choice_is_stable_for_a_session_and_key(self):
        for i in range(200):
            first = hook_io.held_back(f"s{i}", "session_note", "abc")
            self.assertEqual([hook_io.held_back(f"s{i}", "session_note", "abc") for _ in range(3)], [first] * 3)

    def test_the_choice_depends_on_the_session(self):
        choices = {hook_io.held_back(f"s{i}", "fix_memory", "same-key") for i in range(100)}
        self.assertEqual(choices, {True, False})


class HeldBackDeliveryTest(StoreTestCase):
    """The hooks as Claude Code runs them: a held-back delivery prints nothing and is recorded with held_back = 1."""

    def setUp(self) -> None:
        super().setUp()
        self.api = self.repo("api")

    def run_hook(self, name: str, payload: dict) -> str:
        p = subprocess.run([sys.executable, str(HOOKS / name)], input=json.dumps(payload), env=dict(os.environ),
                           capture_output=True, text=True, timeout=10)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout

    # ---- past fixes after a failed command (fix_memory)

    def lesson(self) -> str:
        self.session_of_runs(self.api, [("please run the api tests for me now", [FAIL, FIX, PASS])],
                             ts="2026-11-20T10:00:00Z")
        self.session_of_runs(self.api, [("run the api tests again for the release", [FAIL, FIX, PASS])],
                             ts="2026-11-21T10:00:00Z")
        self.digest()
        return lessons.failure_key(str(self.api), "npm test", f"Exit code 1\n{ERROR}")

    def failed(self, session: str) -> str:
        return self.run_hook("fix_memory.py", {
            "session_id": session, "cwd": str(self.api), "hook_event_name": "PostToolUseFailure", "tool_name": "Bash",
            "tool_input": {"command": "npm test"}, "error": f"Exit code 1\n{ERROR}", "is_interrupt": False})

    def test_a_held_back_past_fix_prints_nothing_and_is_recorded(self):
        key = self.lesson()
        held, shown = sessions("fix_memory", key, True)[0], sessions("fix_memory", key, False)[0]
        self.assertEqual(self.failed(held), "")
        self.assertEqual(self.failed(held), "")  # the same session asks again: the same answer
        self.assertIn("additionalContext", self.failed(shown))
        self.digest()
        rows = self.rows("SELECT session_id, held_back FROM help_delivery WHERE kind = 'fix_memory'")
        self.assertEqual(sorted((r["session_id"], r["held_back"]) for r in rows), sorted([(held, 1), (shown, 0)]))
        self.assertEqual(self.verify().returncode, 0)

    def test_with_holdout_off_a_past_fix_is_never_held_back(self):
        key = self.lesson()
        self.assertIn("holdout: on (default)", self.mcp().tool_settings({}))
        self.assertIn("holdout → off", self.mcp().tool_settings({"holdout": "off"}))
        held = sessions("fix_memory", key, True, 3)
        for s in held:
            self.assertIn("additionalContext", self.failed(s))
        self.digest()
        self.assertEqual({r["held_back"] for r in self.rows("SELECT held_back FROM help_delivery")}, {0})

    # ---- the session-start note (session_note)

    def branch_work(self) -> str:
        git(self.api, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init")
        git(self.api, "branch", "-M", "main")
        git(self.api, "switch", "-q", "-c", "feat/x")
        self.session_of_runs(self.api, [("make the retry test pass again for the upload client", [
            ("Edit", "client.py"), ("Bash", "pnpm test", "Error: expected 3 got 2")])], ts=ago(1), branch="feat/x")
        self.digest()
        return hashlib.sha1(f"{self.api}\0feat/x".encode()).hexdigest()[:16]

    def started(self, session: str, source: str = "startup") -> str:
        return self.run_hook("session_note.py", {"session_id": session, "cwd": str(self.api),
                                                 "hook_event_name": "SessionStart", "source": source})

    def test_a_held_back_session_note_prints_nothing_all_session_and_is_recorded(self):
        key = self.branch_work()
        held, shown = sessions("session_note", key, True)[0], sessions("session_note", key, False)[0]
        self.assertEqual(self.started(held), "")
        self.assertEqual(self.started(held, "compact"), "")  # held back for the whole session
        self.assertIn("additionalContext", self.started(shown))
        self.digest()
        rows = self.rows("SELECT session_id, key, held_back FROM help_delivery WHERE kind = 'session_note'")
        self.assertEqual(sorted((r["session_id"], r["key"], r["held_back"]) for r in rows),
                         sorted([(held, f"{key}:startup", 1), (held, f"{key}:compact", 1), (shown, f"{key}:startup", 0)]))

    def test_with_holdout_off_a_session_note_is_never_held_back(self):
        key = self.branch_work()
        self.mcp().tool_settings({"holdout": "off"})
        for s in sessions("session_note", key, True, 3):
            self.assertIn("additionalContext", self.started(s))


SLOW = [FAIL, ("Bash", "npm ci", None), FAIL, ("Bash", "npm run lint", None), FIX, PASS]  # 5 steps, the error again
QUICK = [FAIL, FIX, PASS]                                                                  # 2 steps


class HelpComparisonTest(StoreTestCase):
    """The scorecard puts runs with Parkho's help beside runs where it was held back."""

    def setUp(self) -> None:
        super().setUp()
        self.api = self.repo("api")
        self.n = 0

    def deliveries(self, kind: str, calls: list, count: int, held: bool, prompt="run the api tests for me now",
                   at_start: bool = False) -> None:
        """`count` sessions of one run each, every one with a delivery of `kind` (held back or not) recorded the way
        the hooks record it: at the first failure's result (fix_memory) or at session start (session_note)."""
        key = lessons.failure_key(str(self.api), "npm test", f"Exit code 1\n{ERROR}")
        self.data.mkdir(parents=True, exist_ok=True)
        for _ in range(count):
            self.n += 1
            day, hour = 1 + self.n // 10, 8 + self.n % 10
            ts = f"2026-11-{day:02d}T{hour:02d}:00:00Z"
            sid = self.session_of_runs(self.api, [(prompt, calls)], ts=ts)
            hook_io.append_pending(self.data, "help_delivery", {
                "ts": ts if at_start else f"2026-11-{day:02d}T{hour:02d}:00:10+00:00", "session_id": sid,
                "kind": kind, "key": "where:startup" if at_start else key, "held_back": int(held), "text_hash": "x"})

    def scorecard(self) -> str:
        self.digest()
        return self.mcp().TOOLS["scorecard"][2]({})

    def test_fewer_than_5_held_back_shows_both_arms_and_not_enough_runs_yet(self):
        self.deliveries("fix_memory", QUICK, 10, held=False)
        self.deliveries("fix_memory", SLOW, 4, held=True)
        out = self.scorecard()
        self.assertIn("Past-fix notes: Not enough runs yet (with the note n=10; held back n=4, needs 5)", out)
        self.assertEqual(self.rows("SELECT * FROM opportunity WHERE signal = 'help_hurts'"), [])

    def test_with_enough_held_back_the_scorecard_compares_the_two_arms(self):
        self.deliveries("fix_memory", QUICK, 10, held=False)
        self.deliveries("fix_memory", SLOW, 6, held=True)
        out = self.scorecard()
        self.assertIn("Past-fix notes: Helps · with the note, the same error was solved in a median of 2 steps "
                      "(n=10); without it (held back, n=6), 5 steps.", out)
        self.assertIn("same error again: with 0, without 1", out)
        self.assertEqual(self.rows("SELECT * FROM opportunity WHERE signal = 'help_hurts'"), [])
        self.assertEqual(self.verify().returncode, 0, self.verify().stdout)

    def test_help_that_makes_runs_worse_becomes_a_row_and_is_never_switched_off(self):
        self.deliveries("fix_memory", SLOW, 10, held=False)
        self.deliveries("fix_memory", QUICK, 6, held=True)
        out = self.scorecard()
        self.assertIn("Past-fix notes: Hurts", out)
        rows = self.rows("SELECT * FROM opportunity WHERE signal = 'help_hurts'")
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["fix_type"], rows[0]["status"]), ("setting", "Qualifies"))
        self.assertIn("past-fix notes", rows[0]["summary"])
        self.assertIn("proactive_help off", rows[0]["fix"])
        self.assertIn("proactive_help: on (default)", self.mcp().tool_settings({}))  # proposed, not done
        self.assertIn("help_hurts", self.mcp().TOOLS["opportunities"][2]({}))
        verified = self.verify()
        self.assertEqual(verified.returncode, 0, verified.stdout)

    def test_session_notes_compare_steps_before_the_first_edit(self):
        explore = [("Read", "a.py"), ("Read", "b.py"), ("Read", "c.py"), ("Edit", "a.py")]
        self.deliveries("session_note", [("Edit", "a.py")], 7, held=False, at_start=True)
        self.deliveries("session_note", explore, 5, held=True, at_start=True)
        out = self.scorecard()
        self.assertIn("Session-start notes: Helps · with the note, Claude took a median of 0 steps before its first "
                      "edit (n=7); without it (held back, n=5), 3 steps.", out)

    def test_upgrading_a_schema_14_store_keeps_deliveries_and_scores_them(self):
        self.deliveries("fix_memory", QUICK, 10, held=False)
        self.deliveries("fix_memory", SLOW, 6, held=True)
        self.digest()
        c = self.conn()  # make it a schema 14 store: no help_score
        c.execute("DROP TABLE help_score")
        c.execute("UPDATE meta SET value = '14' WHERE key = 'schema_version'")
        c.close()
        self._conns.remove(c)
        self.assertIn("Past-fix notes: Helps", self.scorecard())
        self.assertEqual(self.rows("SELECT count(*) n FROM help_delivery")[0]["n"], 16)
        self.assertEqual(self.verify().returncode, 0)

    def test_no_deliveries_no_section(self):
        self.session_of_runs(self.api, [("run the api tests for me now", QUICK)], ts="2026-11-01T08:00:00Z")
        self.assertNotIn("Past-fix notes", self.scorecard())


if __name__ == "__main__":
    unittest.main()
