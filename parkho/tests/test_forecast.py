"""#15: forecast what a fix would gain a month (lib/forecast.py), from synthetic runs."""
from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from tests.helpers import StoreTestCase

import forecast

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)


def run(days_ago: float, step_ins: int = 0, dollars: float | None = 0.10, active_s: int = 60, tokens: int = 1000,
        key: str | None = None) -> dict:
    t = NOW - timedelta(days=days_ago)
    return {"run_key": key or f"r{days_ago}-{step_ins}", "start_ts": t.isoformat(), "step_ins": step_ins,
            "cost_usd": dollars, "unpriced_tokens": 0 if dollars is not None else tokens, "active_s": active_s,
            "tokens_input": tokens, "tokens_cache_write": 0, "tokens_cache_read": 0, "tokens_output": 0}


class PoissonRangeTest(unittest.TestCase):
    def test_nine_runs_in_four_weeks_is_about_ten_a_month_with_the_exact_90_percent_range(self):
        # Garwood's exact interval for 9 events at 90%: 4.70 to 15.71 per 28 days (chi-square tables)
        rate, low, high = forecast.runs_a_month(9, 28)
        self.assertAlmostEqual(rate, 9 * 30 / 28, places=2)
        self.assertAlmostEqual(low, 4.695 * 30 / 28, places=1)
        self.assertAlmostEqual(high, 15.705 * 30 / 28, places=1)

    def test_no_runs_has_a_range_from_zero(self):
        rate, low, high = forecast.runs_a_month(0, 28)
        self.assertEqual((rate, low), (0, 0))
        self.assertAlmostEqual(high, 2.996 * 30 / 28, places=1)  # -ln(0.05)


class ChanceTest(unittest.TestCase):
    def test_no_past_fixes_is_an_even_chance(self):
        self.assertEqual(forecast.chance_from(0, 0), 0.5)

    def test_three_helps_of_four_scored_is_shrunk_towards_even(self):
        self.assertAlmostEqual(forecast.chance_from(3, 4), 4 / 6)


class EstimateTest(unittest.TestCase):
    def affected(self, n: int = 9, step_ins: int = 3, dollars: float | None = 0.50, active_s: int = 300):
        return [run(2 + 2.5 * i, step_ins, dollars, active_s, key=f"a{i}") for i in range(n)]

    def similar(self, n: int = 20):
        return [run(1 + i, 1, 0.10, 60, key=f"s{i}") for i in range(n)]

    def test_costs_per_run_are_over_similar_runs_without_the_problem(self):
        f = forecast.estimate(self.affected(), self.similar(), NOW, helps=0, scored=0)
        self.assertAlmostEqual(f["runs_month"], 9 * 30 / 28, places=2)
        self.assertAlmostEqual(f["step_ins_run"], 2.0)       # 3 against the usual 1
        self.assertAlmostEqual(f["dollars_run"], 0.40)       # $0.50 against $0.10
        self.assertAlmostEqual(f["seconds_run"], 240)        # 5 min against 1 min
        self.assertEqual((f["chance"], f["chance_basis"]), (0.5, "even chance"))

    def test_the_gain_is_a_range_around_runs_times_cost_times_chance(self):
        f = forecast.estimate(self.affected(), self.similar(), NOW, helps=0, scored=0)
        expected = 9 * 30 / 28 * 2.0 * 0.5   # about 9.6 step-ins a month
        self.assertLess(f["step_ins_low"], f["step_ins_mid"])
        self.assertLess(f["step_ins_mid"], f["step_ins_high"])
        self.assertLess(abs(f["step_ins_mid"] - expected), 2.0, f)
        self.assertLess(f["step_ins_low"], expected * 0.75)
        self.assertGreater(f["step_ins_high"], expected * 1.25)

    def test_the_same_inputs_give_the_same_numbers(self):
        a = forecast.estimate(self.affected(), self.similar(), NOW, helps=1, scored=3)
        b = forecast.estimate(self.affected(), self.similar(), NOW, helps=1, scored=3)
        self.assertEqual(a, b)

    def test_runs_older_than_four_weeks_do_not_count_towards_the_rate(self):
        old = [run(40 + i, 3, key=f"o{i}") for i in range(5)]
        f = forecast.estimate(self.affected(3) + old, self.similar(), NOW, helps=0, scored=0)
        self.assertAlmostEqual(f["runs_month"], 3 * 30 / 28, places=2)

    def test_every_gain_is_net_of_the_fixes_own_cost(self):
        base = forecast.estimate(self.affected(), self.similar(), NOW, helps=0, scored=0)
        own = {"tokens": 5000, "dollars": 0.75}
        net = forecast.estimate(self.affected(), self.similar(), NOW, helps=0, scored=0, own=own)
        self.assertEqual((net["own_tokens_month"], net["own_dollars_month"]), (5000, 0.75))
        for p in ("low", "mid", "high"):
            self.assertAlmostEqual(net[f"tokens_{p}"], base[f"tokens_{p}"] - 5000)
            self.assertAlmostEqual(net[f"dollars_{p}"], base[f"dollars_{p}"] - 0.75)
            self.assertEqual(net[f"step_ins_{p}"], base[f"step_ins_{p}"])

    def test_with_a_run_that_has_no_price_the_cost_is_in_tokens_only(self):
        affected = self.affected()
        affected[0] = run(2, 3, None, 300, key="unpriced")
        f = forecast.estimate(affected, self.similar(), NOW, helps=0, scored=0)
        self.assertIsNone(f["dollars_run"])
        self.assertIsNone(f["dollars_mid"])
        self.assertGreater(f["tokens_run"], -1)

    def test_a_paired_test_sets_the_chance(self):
        f = forecast.estimate(self.affected(), self.similar(), NOW, helps=0, scored=0,
                              tested={"helped": 3, "cases": 3, "test_id": "t1"})
        self.assertEqual((f["chance_basis"], f["chance_n"], f["test_id"]), ("paired test", 3, "t1"))
        self.assertAlmostEqual(f["chance"], 4 / 5)

    def test_affected_runs_no_worse_than_usual_gain_nothing(self):
        f = forecast.estimate(self.affected(step_ins=1, dollars=0.10, active_s=60), self.similar(), NOW,
                              helps=0, scored=0)
        self.assertEqual((f["step_ins_run"], f["step_ins_high"]), (0, 0))


class OwnCostWithoutADraftTest(unittest.TestCase):
    """An offer with no draft yet still shows its gain net of an own cost: estimated from the fix type's usual size."""

    def test_a_claude_md_line_not_drafted_yet_costs_a_typical_lines_tokens_every_session(self):
        own = forecast.own_cost(None, None, 30, "claude-sonnet-4-5", "5m", fix_type="claude_md")
        typical = forecast.TYPICAL_CHARS["text"]
        self.assertEqual(own["tokens"], -(-typical // 4) * 30)
        self.assertGreater(own["dollars"], 0)

    def test_a_skill_not_drafted_yet_costs_a_typical_listing(self):
        own = forecast.own_cost(None, None, 30, "claude-sonnet-4-5", "5m", fix_type="skill")
        self.assertEqual(own["tokens"], -(-forecast.TYPICAL_CHARS["listing"] // 4) * 30)

    def test_a_script_loads_nothing_so_it_costs_nothing(self):
        self.assertEqual(forecast.own_cost(None, None, 30, "claude-sonnet-4-5", "5m", fix_type="script"),
                         {"tokens": 0, "dollars": 0.0})


class BuildTest(StoreTestCase):
    """The rollup fills fix_forecast for each qualifying opportunity."""

    def test_a_qualifying_opportunity_gets_a_forecast_after_a_digest(self):
        api = self.repo("api")
        today = datetime.now(timezone.utc)
        for d in (4, 3, 2, 1):
            day = (today - timedelta(days=d)).strftime("%Y-%m-%dT10:00:00Z")
            self.session_of_runs(api, [(f"release the package now please {d}", [
                ("Bash", "npm run build", None), ("Bash", "npm version patch", None), ("Bash", "npm publish", None)])],
                ts=day)
        self.digest()
        q = self.rows("SELECT opportunity_key FROM opportunity WHERE qualifies = 1")
        self.assertTrue(q)
        f = self.rows("SELECT * FROM fix_forecast")
        self.assertEqual({r["opportunity_key"] for r in f}, {r["opportunity_key"] for r in q})
        self.assertAlmostEqual(f[0]["runs_month"], 4 * 30 / 28, places=2)
        self.assertEqual(f[0]["chance_basis"], "even chance")
        self.assertIsNone(f[0]["test_id"])


if __name__ == "__main__":
    unittest.main()
