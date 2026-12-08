"""#17 in the store: changes measured on runs like them, against your other runs, with the checks before a verdict."""
from __future__ import annotations

import unittest

from tests.helpers import StoreTestCase
from tests.test_scorecard import ERROR, at


class BenefitsTest(StoreTestCase):
    def runs(self, repo, n: int, start: float, command: str = "npm test", error: str | None = None,
             step: float = 1 / 8, **kw) -> None:
        for i in range(n):
            self.session(repo, ts=at(start + i * step), prompt=f"please run {command} for me, attempt {start}-{i}",
                         command=command, error=error, **kw)

    def change(self, kind: str = "claude_md_line", **where) -> dict:
        sql = "SELECT * FROM setup_change WHERE kind = ?" + "".join(f" AND {k} = ?" for k in where) + " ORDER BY ts"
        return self.rows(sql, kind, *where.values())

    def score(self, change_id: str) -> dict[str, dict]:
        return {r["measure"]: r for r in self.rows("SELECT * FROM change_score WHERE change_id = ?", change_id)}

    def scorecard(self) -> str:
        return self.mcp().TOOLS["scorecard"][2]({})

    def test_a_hand_edit_is_measured_on_the_runs_that_ran_the_command_it_names(self):
        repo = self.repo("api")
        md = self.write(repo / "CLAUDE.md", "# API\n")
        self.runs(repo, 5, -10)
        self.runs(repo, 7, -10, command="make lint")
        self.digest()
        md.write_text("# API\nRun the tests with `npm test`.\n")
        self.digest()
        self.runs(repo, 6, 1)
        self.digest()
        s = self.score(self.change()[0]["id"])
        self.assertEqual({r["method"] for r in s.values()}, {"inferred"})
        self.assertEqual((s["time"]["n_before"], s["time"]["n_after"], s["time"]["broad"]), (5, 6, 0))
        self.assertIn("on runs like the change", self.scorecard())

    def test_a_week_in_which_every_run_improves_gives_the_change_no_credit(self):
        repo = self.repo("api")
        md = self.write(repo / "CLAUDE.md", "# API\n")
        self.runs(repo, 6, -6, call_at=45)
        self.runs(repo, 6, -6, command="make lint", call_at=45)
        self.digest()
        md.write_text("# API\nRun the tests with `npm test`.\n")
        self.digest()
        self.runs(repo, 6, 1, call_at=5)  # every run, matched or not, is 40 seconds shorter
        self.runs(repo, 6, 1, command="make lint", call_at=5)
        self.digest()
        s = self.score(self.change()[0]["id"])
        t = s["time"]
        self.assertEqual((t["before"], t["after"], t["control_before"], t["control_after"]), (45, 5, 45, 5))
        self.assertEqual(t["effect"], 0)
        self.assertNotEqual(t["verdict"], "Helps")

    def test_a_hand_edit_that_names_an_open_opportunitys_commands_is_scored_as_its_fix(self):
        repo = self.repo("api")
        md = self.write(repo / "CLAUDE.md", "# API\n")
        self.runs(repo, 5, -20, error=ERROR)
        self.digest()
        self.assertTrue(self.rows("SELECT 1 FROM opportunity WHERE signal = 'recurring_error'"))
        md.write_text("# API\nStart Postgres with `make db` before `npm test`.\n")  # no apply-fix: your own edit
        self.digest()
        self.runs(repo, 6, 1)
        self.digest()
        c = self.change()[0]
        self.assertEqual(c["source"], "you")
        s = self.score(c["id"])
        self.assertEqual(s["error_family"]["method"], "matched")
        self.assertEqual(s["error_family"]["role"], "primary")
        self.assertEqual(s["error_family"]["verdict"], "Helps")

    def test_matching_that_drops_by_more_than_half_gives_no_verdict(self):
        """The fix stopped the very calls the matcher looks for: 5 matched runs in the 3 weeks before, 1 in the 9
        days after while 10 other runs went on."""
        from tests.test_scorecard import ScorecardTest
        repo, key, change = ScorecardTest.fix_recurring_error(self)
        self.runs(repo, 1, 1)
        self.runs(repo, 10, 1, command="make lint", step=0.9)
        self.digest()
        s = self.score(change["id"])
        self.assertEqual({r["verdict"] for r in s.values()}, {"Matching changed"})
        self.assertIn("matching changed", s["error_family"]["note"])
        self.assertEqual(self.rows("SELECT * FROM opportunity WHERE signal IN ('no_effect', 'hurts')"), [])

    def test_two_changes_over_the_same_runs_share_one_verdict_and_are_named_together(self):
        repo = self.repo("api")
        md = self.write(repo / "CLAUDE.md", "# API\n")
        self.runs(repo, 5, -10, call_at=45)
        self.digest()
        md.write_text("# API\nRun the tests with `npm test`.\n")
        self.digest()
        self.runs(repo, 2, 1, call_at=5)
        self.digest()
        md.write_text("# API\nRun the tests with `npm test`.\nAlways run `npm test` before a commit.\n")
        self.digest()
        self.runs(repo, 6, 2, call_at=5)
        self.digest()
        first, second = self.change()
        a, b = self.score(first["id"]), self.score(second["id"])
        self.assertEqual(a["time"]["verdict"], b["time"]["verdict"])
        self.assertEqual((a["time"]["n_before"], a["time"]["n_after"]), (b["time"]["n_before"], b["time"]["n_after"]))
        self.assertIn(f"measured together with CLAUDE.md line in repo api ({second['id'][:8]})", a["time"]["note"])
        self.assertIn(f"({first['id'][:8]})", b["time"]["note"])
        out = self.verify()
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)

    def test_your_changes_lists_hurts_then_helps_then_measuring(self):
        repo = self.repo("api")
        web = self.repo("web")
        md, wmd = self.write(repo / "CLAUDE.md", "# API\n"), self.write(web / "CLAUDE.md", "# Web\n")
        self.runs(repo, 5, -10, call_at=45)
        self.runs(web, 5, -10, command="make lint", call_at=5)
        self.digest()
        md.write_text("# API\nRun the tests with `npm test`.\n")
        wmd.write_text("# Web\nLint with `make lint`.\n")
        self.digest()
        self.runs(repo, 6, 1, call_at=5)  # helps: 40 seconds shorter
        self.runs(web, 6, 1, command="make lint", call_at=45)  # hurts: 40 seconds longer
        self.digest()
        text = self.scorecard()
        self.assertLess(text.index("\n    Hurts ("), text.index("\n    Helps ("), text)
        self.assertIn("per run: 1 min less of Claude's time", text)  # in the units: step-ins, cost, Claude's time
        self.assertIn("per run: 1 min more of Claude's time", text)


if __name__ == "__main__":
    unittest.main()
