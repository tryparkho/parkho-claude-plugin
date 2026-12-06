"""Eval 1 (#2): every change to the setup is recorded in setup_change, at each digest."""
from __future__ import annotations

import unittest

from tests.helpers import StoreTestCase


class SetupChangeTest(StoreTestCase):
    def changes(self, kind: str | None = None) -> list[dict]:
        sql = "SELECT * FROM setup_change" + (" WHERE kind = ?" if kind else "") + " ORDER BY ts, kind, name"
        return self.rows(sql, *([kind] if kind else []))

    def test_claude_md_line_added_then_removed(self):
        repo = self.repo("api")
        md = self.write(repo / "CLAUDE.md", "# API\n\nRun tests with npm test.\n")
        self.session(repo)
        self.digest()
        self.assertEqual(self.changes("claude_md_line"), [])  # already there on the first look

        md.write_text("# API\n\nRun tests with npm test.\nNever push to main.\n")
        self.digest()
        rows = self.changes("claude_md_line")
        self.assertEqual([(r["action"], r["scope"], r["source"]) for r in rows], [("added", "repo api", "you")])
        self.assertTrue(rows[0]["name"].startswith("CLAUDE.md:"))
        self.assertIn("Never push to main.", rows[0]["detail"])

        md.write_text("# API\n\nRun tests with npm test.\n")
        self.digest()
        rows = self.changes("claude_md_line")
        self.assertEqual([r["action"] for r in rows], ["added", "removed"])
        self.assertEqual(rows[0]["name"], rows[1]["name"])


if __name__ == "__main__":
    unittest.main()
