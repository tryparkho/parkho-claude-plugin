"""The shared in-turn hook helpers (lib/hook_io.py) that every help hook reads its settings through."""
from __future__ import annotations

import sqlite3
import unittest

from tests.helpers import LIB  # noqa: F401 (puts lib on the path)

import hook_io
from extract import one_line


class HelpOnTest(unittest.TestCase):
    def test_only_an_explicit_off_turns_help_off(self):
        """The same rule in fix_memory, session_note and nudge: no setting means on."""
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.execute("CREATE TABLE setting (key TEXT PRIMARY KEY, value TEXT)")
        self.assertTrue(hook_io.help_on(conn))
        for value, on in (("on", True), ("off", False), ("OFF", False), (" off ", False), ("yes", True), ("", True)):
            with self.subTest(value):
                conn.execute("INSERT OR REPLACE INTO setting VALUES ('proactive_help', ?)", (value,))
                self.assertEqual(hook_io.help_on(conn), on)


class AppendPendingTest(unittest.TestCase):
    def test_a_limit_is_checked_under_the_files_lock_so_two_hooks_cannot_both_pass_it(self):
        """Two Stop hooks at once each read "nothing shown today", then both appended. `unless` sees the records
        under the lock, after any other hook's append."""
        import tempfile
        from pathlib import Path
        data = Path(tempfile.mkdtemp(prefix="parkho-pending-"))
        one_a_day = lambda recs: any(r.get("day") == "today" for r in recs)  # noqa: E731
        self.assertTrue(hook_io.append_pending(data, "nudge", {"key": "a", "day": "today"}, unless=one_a_day))
        self.assertFalse(hook_io.append_pending(data, "nudge", {"key": "b", "day": "today"}, unless=one_a_day))
        self.assertEqual([r["key"] for r in hook_io.pending_records(data, "nudge")], ["a"])


class OneLineTest(unittest.TestCase):
    def test_masks_secrets_joins_lines_and_caps(self):
        text = one_line("export  API_KEY=sk-ant-abcdefghijklmnopqrstuvwxyz0123456789\nthen `run` it", 60)
        self.assertNotIn("abcdefghijklmnop", text)
        self.assertNotIn("\n", text)
        self.assertNotIn("`", text)
        self.assertLessEqual(len(one_line("x " * 100, 20)), 20)
        self.assertTrue(one_line("x " * 100, 20).endswith("…"))
        self.assertEqual(one_line("keep `code` here", 80, code=True), "keep `code` here")


if __name__ == "__main__":
    unittest.main()
