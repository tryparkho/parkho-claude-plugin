"""Eval 2 (#3): the live scorecard. Each setup change gets a verdict from the runs before and after it."""
from __future__ import annotations

import json
import unittest
import uuid
from datetime import datetime, timedelta, timezone

from tests.helpers import StoreTestCase, ingest, record

ERROR = "Error: connect ECONNREFUSED 127.0.0.1:5432"


def at(days: float) -> str:
    """A transcript time `days` from now (negative: in the past), on a whole minute."""
    t = datetime.now(timezone.utc).replace(second=0, microsecond=0) + timedelta(days=days)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


class ScorecardTest(StoreTestCase):
    def runs(self, repo, n: int, start: float, error: str | None = None, **kw) -> None:
        """n one-run sessions, a few hours apart from `start` days from now, each running npm test."""
        for i in range(n):
            self.session(repo, ts=at(start + i / 8), prompt=f"run the api tests please, attempt {start}-{i}",
                         error=error, **kw)

    def fix_recurring_error(self, before: int = 5, **kw) -> tuple:
        """A recurring error in `before` runs, then a CLAUDE.md line applied through apply-fix for it."""
        repo = self.repo("api")
        md = self.write(repo / "CLAUDE.md", "# API\n")
        self.runs(repo, before, -20, error=ERROR, **kw)
        self.digest()
        key = self.rows("SELECT opportunity_key FROM opportunity WHERE signal = 'recurring_error'")[0]["opportunity_key"]
        md.write_text("# API\nStart Postgres with `make db` before the tests.\n")
        self.mcp().tool_decide({"ref": key, "decision": "applied", "fix_type": "claude_md", "target": str(md)})
        self.digest()
        change = self.rows("SELECT * FROM setup_change WHERE opportunity_key = ?", key)[0]
        return repo, key, change

    def scores(self, change_id: str) -> dict[str, dict]:
        return {r["measure"]: r for r in self.rows("SELECT * FROM change_score WHERE change_id = ?", change_id)}

    def scorecard(self, **args) -> str:
        return self.mcp().TOOLS["scorecard"][2](args)

    def test_a_recurring_error_that_stops_after_a_claude_md_line_helps(self):
        repo, key, change = self.fix_recurring_error()
        self.runs(repo, 6, 1)  # the same tests, no error
        self.digest()
        s = self.scores(change["id"])
        self.assertEqual({r["verdict"] for r in s.values()}, {"Helps"})
        primary = s["error_family"]
        self.assertEqual((primary["role"], primary["n_before"], primary["n_after"], primary["broad"]),
                         ("primary", 5, 6, 0))
        self.assertEqual((primary["before"], primary["after"], primary["low"], primary["high"]), (1, 0, -1, -1))
        self.assertEqual(s["done_right"]["role"], "guard")
        text = self.scorecard()
        self.assertIn("Helps", text)
        self.assertIn("5 before, 6 after", text)
        self.assertIn("effect -1, range -1 to -1", text)
        self.assertEqual((primary["method"], primary["effect"], primary["cs_low"], primary["cs_high"]),
                         ("matched", -1, -1, -1))
        one = self.scorecard(change=key)  # apply-fix reads a fix's own entry: every file and line it changed
        self.assertIn(str(repo / "CLAUDE.md"), one)
        self.assertIn("Start Postgres with `make db` before the tests.", one)
        out = self.verify()
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)

    def test_step_ins_are_measured_and_cost_is_guarded_in_dollars_when_priced(self):
        repo, key, change = self.fix_recurring_error()  # claude-opus-5: in prices.json
        self.runs(repo, 6, 1)
        self.digest()
        s = self.scores(change["id"])
        self.assertEqual(s["step_ins"]["role"], "measure")
        self.assertEqual((s["step_ins"]["before"], s["step_ins"]["after"]), (0, 0))
        self.assertEqual(s["dollars"]["role"], "guard")
        self.assertAlmostEqual(s["dollars"]["before"], (10 * 5 + 5 * 25) / 1e6)  # 10 in, 5 out at $5 / $25
        self.assertEqual(s["cost"]["role"], "measure")  # tokens are still shown
        self.assertIn("cost at API prices", self.scorecard())

    def test_cost_is_guarded_in_tokens_when_a_model_has_no_price(self):
        repo, key, change = self.fix_recurring_error(model="claude-2")
        self.runs(repo, 6, 1, model="claude-2")
        self.digest()
        s = self.scores(change["id"])
        self.assertEqual(s["cost"]["role"], "guard")
        self.assertNotIn("dollars", s)

    def test_the_receipt_is_net_of_the_fixs_own_cost(self):
        """The CLAUDE.md line is read in each of the 6 sessions since it was added: 6 x its tokens, at Opus 5's
        cache-read price plus one 5-minute cache write per session."""
        repo, key, change = self.fix_recurring_error(call_at=45)
        self.runs(repo, 6, 1, call_at=5)
        self.digest()
        numbers = json.loads(self.rows("SELECT value FROM meta WHERE key = 'receipt'")[0]["value"])
        line_tokens = 12  # "Start Postgres with `make db` before the tests." is 47 characters
        self.assertEqual(numbers["own_tokens"], 6 * line_tokens)
        self.assertAlmostEqual(numbers["own_dollars"], 6 * line_tokens * (0.5 + 6.25) / 1e6)
        self.assertAlmostEqual(numbers["dollars"], -numbers["own_dollars"])  # the runs cost the same before and after
        self.assertEqual(numbers["tokens"], -6 * line_tokens)
        line = self.mcp().tool_opportunities({})
        self.assertIn("Your fixes saved about 4 min of Claude's time this month", line)
        self.assertNotIn("at API prices", line)  # nothing saved in cost is not shown

    def test_the_receipt_leads_with_step_ins_then_cost_then_claudes_time(self):
        import scorecard
        conn = self.digest() and self.conn()
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('receipt', ?)", (json.dumps(
            {"step_ins": 40, "dollars": 12.3, "tokens": 2_500_000, "seconds": 7200, "runs": 30}),))
        self.assertEqual(scorecard.receipt(conn), "Your fixes spared you 40 step-ins this month, about $12.30 at API "
                                                  "prices and 2 hours of Claude's time")
        conn.execute("INSERT INTO setting (key, value) VALUES ('cost_unit', 'tokens')")
        self.assertEqual(scorecard.receipt(conn), "Your fixes spared you 40 step-ins this month, about 2.5M tokens "
                                                  "and 2 hours of Claude's time")

    def test_three_runs_after_is_not_enough_yet(self):
        repo, key, change = self.fix_recurring_error()
        self.runs(repo, 3, 1)
        self.digest()
        s = self.scores(change["id"])
        self.assertEqual({r["verdict"] for r in s.values()}, {"Measuring"})
        self.assertIsNone(s["error_family"]["cs_low"])  # no range below the minimum sample
        self.assertEqual(s["error_family"]["runs_left"], 2)
        text = self.scorecard()
        self.assertIn("Measuring (5 before, 3 after", text)
        self.assertIn("about 2 more runs", text)

    def test_no_difference_after_15_runs_is_no_effect_and_proposes_an_archive(self):
        repo, key, change = self.fix_recurring_error()
        self.runs(repo, 15, 1, error=ERROR)  # the error goes on just the same
        self.digest()
        s = self.scores(change["id"])
        self.assertEqual({r["verdict"] for r in s.values()}, {"No effect"})
        rows = self.rows("SELECT * FROM opportunity WHERE fix_type = 'archive' AND signal = 'no_effect'")
        self.assertEqual(len(rows), 1)
        self.assertIn(key, rows[0]["summary"])
        self.assertIn("5 before, 15 after", rows[0]["summary"])
        self.assertIn("range 0 to 0", rows[0]["summary"])
        self.assertTrue(rows[0]["qualifies"])
        self.assertIn(rows[0]["opportunity_key"], self.mcp().tool_opportunities({}))
        out = self.verify()
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("Archive and Roll back rows come from a fix's own (not broad) score", out.stdout)

    def twice(self, repo, ts: str, i: int) -> None:
        """A run that hits the error twice: npm test fails, then fails again."""
        sid = str(uuid.uuid4())
        p = record("user", sid, ts, f"run the api tests please, again {i}", repo)
        lines = [p]
        parent = p["uuid"]
        for n, s in ((1, 5), (2, 15)):
            a = record("assistant", sid, ts[:-3] + f"{s:02d}Z",
                       [{"type": "tool_use", "id": f"t{n}", "name": "Bash", "input": {"command": "npm test"}}],
                       repo, parent, requestId=f"req-{sid[:8]}-{n}")
            a["message"].update({"model": "claude-opus-5", "usage": {"input_tokens": 10, "output_tokens": 5}})
            r = record("user", sid, ts[:-3] + f"{s + 5:02d}Z", [{"type": "tool_result", "tool_use_id": f"t{n}",
                                                               "is_error": True, "content": f"Exit code 1\n{ERROR}"}],
                       repo, a["uuid"])
            lines += [a, r]
            parent = r["uuid"]
        proj = self.root / ingest.project_dir_name(repo)
        (proj / f"{sid}.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines))

    def test_a_fix_that_makes_things_worse_hurts_and_proposes_a_roll_back(self):
        repo, key, change = self.fix_recurring_error()
        for i in range(6):
            self.twice(repo, at(1 + i / 8), i)
        self.digest()
        s = self.scores(change["id"])
        self.assertEqual({r["verdict"] for r in s.values()}, {"Hurts"})
        self.assertEqual((s["error_family"]["low"], s["error_family"]["high"]), (1, 1))
        rows = self.rows("SELECT * FROM opportunity WHERE fix_type = 'rollback' AND signal = 'hurts'")
        self.assertEqual(len(rows), 1)
        self.assertIn(key, rows[0]["summary"])
        self.assertIn("Roll back", rows[0]["fix"])

    def test_a_model_switch_inside_the_window_compares_one_model_and_says_so(self):
        repo, key, change = self.fix_recurring_error(before=6, model="claude-opus-5")
        self.runs(repo, 6, 1, model="claude-opus-5")
        self.runs(repo, 3, 3, model="claude-sonnet-5")
        self.digest()
        s = self.scores(change["id"])
        primary = s["error_family"]
        self.assertEqual((primary["model"], primary["n_before"], primary["n_after"]), ("claude-opus-5", 6, 6))
        self.assertIn("claude-opus-5", primary["note"])
        self.assertIn("only runs on claude-opus-5", self.scorecard())

    def test_broad_comparisons_never_create_archive_or_roll_back_rows(self):
        repo = self.repo("api")
        md = self.write(repo / "CLAUDE.md", "# API\n")
        self.runs(repo, 5, -20, error=ERROR)
        self.digest()
        md.write_text("# API\nBe brief.\n")  # your own edit: no opportunity behind it
        self.digest()
        self.runs(repo, 16, 1, error=ERROR)
        self.digest()
        change = self.rows("SELECT * FROM setup_change WHERE kind = 'claude_md_line'")[0]
        s = self.scores(change["id"])
        self.assertEqual({r["broad"] for r in s.values()}, {1})
        self.assertEqual({r["verdict"] for r in s.values()}, {"No effect"})
        self.assertEqual({r["role"] for r in s.values()}, {"primary"})  # broad: every measure, no single primary
        self.assertEqual(self.rows("SELECT * FROM opportunity WHERE signal IN ('no_effect', 'hurts')"), [])
        text = self.scorecard()
        self.assertIn("measured on every run in repo api (5 before, 16 after): numbers only", text)
        for word in ("No effect", "Helps", "Hurts", "Measuring ("):  # broad results never get a verdict word
            self.assertNotIn(word, text.split("\n", 1)[1])

    def test_scores_are_identical_across_reruns(self):
        repo, key, change = self.fix_recurring_error()
        self.runs(repo, 4, 1)
        self.runs(repo, 4, 2, error=ERROR)
        self.digest()
        cols = "change_id, measure, role, n_before, n_after, before, after, low, high, verdict, broad, model, note"
        first = self.rows(f"SELECT {cols} FROM change_score ORDER BY change_id, measure")
        self.conn().execute("UPDATE meta SET value = '' WHERE key = 'rollup_code'")
        self.assertTrue(self.digest()["rolled_up"])
        self.assertEqual(self.rows(f"SELECT {cols} FROM change_score ORDER BY change_id, measure"), first)
        self.assertTrue(first)

    def test_the_receipt_counts_time_saved_by_changes_that_help_once_a_month(self):
        repo, key, change = self.fix_recurring_error(call_at=45)
        self.runs(repo, 6, 1, call_at=5)  # each run 40 seconds shorter
        self.digest()
        first = self.mcp().tool_opportunities({})
        self.assertIn("Your fixes saved about 4 min of Claude's time this month", first)
        self.assertNotIn("Your fixes", self.mcp().tool_opportunities({}))  # at most once a month

    def test_the_receipt_leaves_out_changes_that_were_not_your_fixes(self):
        """Rule 6: "Your fixes saved" counts only fixes applied through Parkho, scored on their matching runs; a
        CLAUDE.md line you added yourself is scored broad (every run in the repository) and is not a fix."""
        repo = self.repo("api")
        md = self.write(repo / "CLAUDE.md", "# API\n")
        self.runs(repo, 5, -20, call_at=45)
        self.digest()
        md.write_text("# API\nRun the tests with `npm test`.\n")
        self.digest()
        self.runs(repo, 6, 1, call_at=5)  # each run 40 seconds shorter
        self.digest()
        self.assertEqual({r["verdict"] for r in self.rows(
            "SELECT s.verdict FROM change_score s JOIN setup_change c ON c.id = s.change_id "
            "WHERE c.source = 'you' AND s.measure = 'time'")}, {"Helps"})
        self.assertNotIn("Your fixes", self.mcp().tool_opportunities({}))

    def test_the_receipt_counts_each_run_once_across_fixes(self):
        """Two fixes whose runs after are the same 6 runs: 6 runs, not 12."""
        repo = self.repo("api")
        md = self.write(repo / "CLAUDE.md", "# API\n")
        lint_error = "Error: No ESLint configuration found in /src"
        slow = [("Bash", "npm test", ERROR), ("Bash", "npm run lint", lint_error)] + [("Read", "README.md")] * 8
        for i in range(5):
            self.session_of_runs(repo, [(f"run the api tests and lint please, attempt {i}", slow)], ts=at(-20 + i / 8))
        self.digest()
        keys = {r["signal_subject"]: r["opportunity_key"] for r in self.rows(
            "SELECT opportunity_key, subject AS signal_subject FROM opportunity WHERE signal = 'recurring_error'")}
        self.assertEqual(len(keys), 2, keys)
        for n, key in enumerate(sorted(keys.values())):
            md.write_text(md.read_text() + f"Fix number {n}: start the services first.\n")
            self.mcp().tool_decide({"ref": key, "decision": "applied", "fix_type": "claude_md", "target": str(md)})
            self.digest()
        fast = [("Bash", "npm test", None), ("Bash", "npm run lint", None)]
        for i in range(6):
            self.session_of_runs(repo, [(f"run the api tests and lint please, again {i}", fast)], ts=at(1 + i / 8))
        self.digest()
        helps = self.rows("SELECT c.opportunity_key FROM change_score s JOIN setup_change c ON c.id = s.change_id "
                          "WHERE c.source = 'parkho_fix' AND s.measure = 'time' AND s.verdict = 'Helps' "
                          "AND s.recent_after = 6")
        self.assertEqual(len({r["opportunity_key"] for r in helps}), 2, helps)
        self.assertEqual(json.loads(self.rows("SELECT value FROM meta WHERE key = 'receipt'")[0]["value"])["runs"], 6)

    def test_the_fix_is_snapshotted_when_you_decide(self):
        repo, key, change = self.fix_recurring_error()
        d = self.rows("SELECT opportunity FROM decision WHERE opportunity_key = ?", key)[0]
        self.assertEqual(json.loads(d["opportunity"])["signal"], "recurring_error")

    def test_upgrading_a_schema_11_store_keeps_decisions_and_scores_them(self):
        repo, key, change = self.fix_recurring_error()
        c = self.conn()  # make it a schema 11 store: no change_score, no decision.opportunity
        c.execute("DROP TABLE change_score")
        c.execute("ALTER TABLE decision DROP COLUMN opportunity")
        c.execute("UPDATE meta SET value = '11' WHERE key = 'schema_version'")
        c.close()
        self._conns.remove(c)
        self.runs(repo, 6, 1)
        self.digest()
        self.assertEqual(self.rows("SELECT decision FROM decision WHERE opportunity_key = ?", key), [{"decision": "applied"}])
        self.assertEqual({r["verdict"] for r in self.scores(change["id"]).values()}, {"Helps"})
        out = self.verify()
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)


if __name__ == "__main__":
    unittest.main()
