"""#15: /parkho:apply <key> (the MCP tool `apply`): the card, exactly the stored diff, undo, stale diffs."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from tests.test_lab import LINE, LabTestCase

import lab


class ApplyTest(LabTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.claude_md = self.write(self.api / "CLAUDE.md", "# api\n\nUse pnpm, not npm, for installs.\n")
        self.key = self.qualifying()
        self.limit(5)
        self.d = self.draft()
        self.ref = self.key.rsplit(":", 1)[-1][:6]

    def apply(self, action: str, ref: str | None = None) -> str:
        return self.mcp().TOOLS["apply"][2]({"ref": ref or self.ref, "action": action})

    def test_the_card_shows_the_numbers_the_change_and_that_it_is_not_tested(self):
        text = self.apply("show")
        self.assertIn("Parkho · fix ready · api", text)
        self.assertIn("runs a month", text)
        self.assertIn("step-in", text)
        self.assertIn("of Claude's time", text)
        self.assertIn("Not tested yet", text)
        self.assertNotIn("Tested on", text)
        self.assertIn("+" + LINE, text)           # the exact change
        self.assertEqual(self.claude_md.read_text(), "# api\n\nUse pnpm, not npm, for installs.\n")
        self.assertEqual(self.rows("SELECT surface FROM offer")[0]["surface"], "apply")

    def test_apply_writes_exactly_the_shown_diff_and_undo_restores_it(self):
        before = self.claude_md.read_text()
        out = self.apply("apply")
        self.assertIn("applied", out)
        self.assertEqual(self.claude_md.read_text(), before + "\n" + LINE + "\n")
        dec = self.rows("SELECT * FROM decision")[0]
        self.assertEqual((dec["opportunity_key"], dec["decision"], dec["fix_type"], dec["target"]),
                         (self.key, "applied", "claude_md", str(self.claude_md)))
        self.assertEqual(json.loads(dec["opportunity"])["signal"], "same_commands")
        # the forecast at the time of applying, which the scorecard sets beside what happened (#17)
        mid = self.rows("SELECT step_ins_mid FROM fix_forecast WHERE opportunity_key = ?", self.key)[0]["step_ins_mid"]
        self.assertEqual(json.loads(dec["opportunity"])["forecast_step_ins_month"], mid)
        import scorecard
        self.assertEqual(scorecard._predicted(self.conn(), self.key), mid)
        self.assertIn("already applied", self.apply("apply"))
        self.assertIn("restored", self.apply("undo"))
        self.assertEqual(self.claude_md.read_text(), before)
        self.assertEqual(self.rows("SELECT decision FROM decision")[0]["decision"], "dismissed")
        self.assertEqual(self.verify().returncode, 0, self.verify().stdout)

    def test_a_new_file_is_removed_again_by_undo(self):
        self.claude_md.unlink()
        self.conn().execute("DELETE FROM fix_draft")
        self.conn().execute("DELETE FROM job")
        self.draft()
        self.apply("apply")
        self.assertEqual(self.claude_md.read_text(), LINE + "\n")
        self.apply("undo")
        self.assertFalse(self.claude_md.exists())

    def test_apply_works_after_the_opportunity_row_was_rebuilt_away(self):
        self.conn().execute("DELETE FROM opportunity")
        self.assertIn("applied", self.apply("apply"))
        self.assertEqual(self.rows("SELECT decision FROM decision")[0]["decision"], "applied")

    def test_a_stale_diff_writes_nothing_and_falls_back_to_apply_fix(self):
        self.write(self.claude_md, "# api, rewritten\n")
        out = self.apply("apply")
        self.assertIn(f"/parkho:apply-fix {self.ref[:4]}", out)
        self.assertEqual(self.claude_md.read_text(), "# api, rewritten\n")
        self.assertEqual(self.rows("SELECT * FROM decision"), [])

    def test_an_edit_elsewhere_in_the_file_still_applies(self):
        self.write(self.claude_md, "A new first line.\n# api\n\nUse pnpm, not npm, for installs.\n")
        self.apply("apply")
        self.assertTrue(self.claude_md.read_text().endswith("installs.\n\n" + LINE + "\n"))

    def test_not_now_snoozes_for_seven_days_and_never_declines(self):
        self.assertIn("7 days", self.apply("not_now"))
        snooze = self.rows("SELECT * FROM offer WHERE answer = 'not_now'")[0]["snooze_until"]
        until = datetime.fromisoformat(snooze)
        self.assertLess(abs(until - (datetime.now(timezone.utc) + timedelta(days=7))), timedelta(minutes=1))
        self.assertEqual(self.rows("SELECT * FROM decision"), [])
        self.apply("never")
        self.assertEqual(self.rows("SELECT decision FROM decision")[0]["decision"], "never")

    def test_a_tested_offer_says_how_it_was_tested(self):
        details = {"results": [{"with": {"failed_calls": 0}, "without": {"failed_calls": 3}}] * 3,
                   "verdict": {"deciding": "failed_calls"}, "text": "With the fix: 0 failed calls. Without: 9."}
        self.conn().execute("INSERT INTO test_run (id, opportunity_key, kind, started, ended, sessions, result, "
                            "details) VALUES ('t1', ?, 'paired', '2026-12-01', '2026-12-01', 7, 'helps', ?)",
                            (self.key, json.dumps(details)))
        self.digest_forecast()
        text = self.apply("show")
        self.assertIn("Tested on 3 of your past requests: With the fix: 0 failed calls. Without: 9.", text)
        self.assertNotIn("Not tested yet", text)

    def digest_forecast(self) -> None:
        import forecast
        forecast.build(self.conn(), lab.now(), keys=[self.key])
