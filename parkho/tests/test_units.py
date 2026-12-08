"""#14: the three units, step-ins first, then cost at API prices, then Claude's time (lib/units.py)."""
from __future__ import annotations

import unittest

from tests import helpers  # noqa: F401  (puts lib on the path)
import units


class PricesTest(unittest.TestCase):
    def test_the_price_table_names_its_date_and_source(self):
        p = units.load_prices()
        self.assertRegex(p["date"], r"^\d{4}-\d{2}-\d{2}$")
        self.assertTrue(p["source"].startswith("https://") and "pricing" in p["source"])
        for model, row in p["models"].items():
            self.assertEqual(set(units.KINDS) - set(row), set(), model)

    def test_a_request_is_priced_by_its_four_kinds_of_tokens(self):
        # Claude Opus 5.5: $4 input, $8 1-hour cache write, $0.20 cache read, $20 output per million tokens
        split = {"input": 2, "cache_write_5m": 0, "cache_write_1h": 4910, "cache_read": 71480, "output": 462}
        self.assertAlmostEqual(units.request_cost("claude-opus-5-5", split), 0.062824)
        # Claude Opus 5: $6.25 for a 5-minute cache write
        self.assertAlmostEqual(units.request_cost("claude-opus-5", {"cache_write_5m": 1_000_000}), 6.25)

    def test_a_dated_or_provider_model_id_finds_its_price(self):
        for model in ("claude-haiku-4-5-20251001", "us.anthropic.claude-haiku-4-5-20251001-v1:0",
                      "claude-haiku-4-5@20251001", "claude-haiku-4-5[1m]"):
            self.assertAlmostEqual(units.request_cost(model, {"output": 1_000_000}), 5, msg=model)

    def test_an_unknown_model_is_never_priced(self):
        self.assertIsNone(units.request_cost("claude-3-5-sonnet-20241022", {"output": 1000}))
        self.assertIsNone(units.request_cost("<synthetic>", {"output": 1000}))
        self.assertIsNone(units.request_cost(None, {"output": 1000}))

    def test_fast_mode_and_other_pricing_is_never_guessed(self):
        self.assertIsNone(units.request_cost("claude-opus-5-5", {"output": 1000}, mode="fast"))

    def test_a_long_haiku_5_5_prompt_takes_the_higher_price(self):
        short = {"input": 50_000, "cache_read": 50_000, "output": 1000}
        long = {"input": 50_000, "cache_read": 50_001, "output": 1000}
        self.assertAlmostEqual(units.request_cost("claude-haiku-5-5", short), (5000 + 500 + 500) / 1e6)
        self.assertAlmostEqual(units.request_cost("claude-haiku-5-5", long), (25000 + 2500.05 + 2500) / 1e6)

    def test_a_usage_block_splits_into_the_four_kinds(self):
        usage = {"input_tokens": 2, "cache_creation_input_tokens": 4910, "cache_read_input_tokens": 71480,
                 "output_tokens": 462, "cache_creation": {"ephemeral_5m_input_tokens": 10,
                                                          "ephemeral_1h_input_tokens": 4900},
                 "speed": "standard", "inference_geo": "global"}
        self.assertEqual(units.split_of(usage), {"input": 2, "cache_write_5m": 10, "cache_write_1h": 4900,
                                                 "cache_read": 71480, "output": 462})
        self.assertIsNone(units.mode_of(usage))
        # without the detail, every cache write is a 5-minute one
        self.assertEqual(units.split_of({"input_tokens": 1, "cache_creation_input_tokens": 7})["cache_write_5m"], 7)
        self.assertEqual(units.mode_of({"speed": "fast"}), "fast")
        self.assertEqual(units.mode_of({"inference_geo": "us"}), "geo us")

    def test_a_tally_keeps_unpriced_tokens_apart(self):
        t = units.tally([("claude-opus-5", {"output": 1_000_000}, None),
                         ("claude-3-opus", {"input": 300, "output": 200}, None),
                         ("<synthetic>", {}, None)])
        self.assertAlmostEqual(t["dollars"], 25)
        self.assertEqual(t["unpriced_tokens"], 500)
        self.assertEqual(t["tokens"], 1_000_500)
        self.assertFalse(t["priced"])
        self.assertTrue(units.tally([("claude-opus-5", {"output": 1}, None)])["priced"])
        self.assertEqual(units.tally([]), {"dollars": 0.0, "tokens": 0, "unpriced_tokens": 0, "priced": True,
                                           "split": dict.fromkeys(units.KINDS, 0)})


class StepInsTest(unittest.TestCase):
    def test_step_ins_add_up_every_time_you_had_to_act(self):
        run = {"asked_again": 1, "rejected_by_you": 2, "interrupts": 3, "own_commands": 4, "approved_by_you": 5}
        self.assertEqual(units.step_ins(run), 15)
        self.assertEqual(units.step_ins({}), 0)

    def test_each_opportunity_names_its_step_in(self):
        self.assertEqual(units.step_in_words("recurring_error"), "stepping in to fix it")
        self.assertEqual(units.step_in_words("blocked_repeatedly"), "approving the same call")
        self.assertEqual(units.step_in_words("repeated_instruction"), "retyping the same instruction")
        self.assertEqual(units.step_in_words("same_commands"), "running them yourself")
        self.assertEqual(units.step_in_words("struggle"), "stepping in")
        self.assertEqual(units.step_in_words("anything_else"), "stepping in")


class FormatTest(unittest.TestCase):
    def test_step_ins_come_first_then_cost_then_claudes_time(self):
        self.assertEqual(units.fmt(12, 3.4, 1500), "12 step-ins · $3.40 at API prices · 25 min of Claude's time")
        self.assertEqual(units.fmt(1, 0.004, 30), "1 step-in · $0.004 at API prices · 1 min of Claude's time")
        self.assertEqual(units.fmt(0, 120.0, 7200), "0 step-ins · $120 at API prices · 2 hours of Claude's time")

    def test_tokens_stand_in_when_there_is_no_price_or_you_chose_tokens(self):
        self.assertEqual(units.fmt(2, None, 60, tokens=1_234_567), "2 step-ins · 1.2M tokens · 1 min of Claude's time")
        self.assertEqual(units.fmt(2, 5.0, 60, tokens=45_000, cost_unit="tokens"),
                         "2 step-ins · 45k tokens · 1 min of Claude's time")
        self.assertEqual(units.fmt(2, None, 60), "2 step-ins · 1 min of Claude's time")


class SparedTest(unittest.TestCase):
    def test_the_receipt_names_only_what_was_saved(self):
        self.assertEqual(units.spared(40, 12.3, 2e6, 7200), "Your fixes spared you 40 step-ins this month, about "
                                                            "$12.30 at API prices and 2 hours of Claude's time")
        self.assertEqual(units.spared(0, -0.2, -72, 240), "Your fixes saved about 4 min of Claude's time this month")
        self.assertEqual(units.spared(1, None, 45_000, 0), "Your fixes spared you 1 step-in this month, about 45k tokens")
        self.assertEqual(units.spared(3, 1.0, 45_000, 0, cost_unit="tokens"),
                         "Your fixes spared you 3 step-ins this month, about 45k tokens")
        self.assertIsNone(units.spared(0, 0.0, 0, 0))
        self.assertIsNone(units.spared(-2, -1.0, -5, -60))


class FixCostTest(unittest.TestCase):
    def test_a_claude_md_line_costs_its_tokens_in_every_session_of_its_scope(self):
        line = "x" * 400  # about 100 tokens
        self.assertEqual(units.text_tokens(line), 100)
        cost = units.fix_own_cost(units.text_tokens(line), sessions=60, model="claude-opus-5")
        # 100 tokens x 60 sessions x ($0.50 cache read + $6.25 one 5-minute cache write) per million
        self.assertEqual(cost["tokens"], 6000)
        self.assertAlmostEqual(cost["dollars"], 0.0405)
        hour = units.fix_own_cost(100, sessions=60, model="claude-opus-5", write="1h")
        self.assertAlmostEqual(hour["dollars"], 100 * 60 * (0.5 + 10) / 1e6)

    def test_a_fix_on_an_unknown_model_costs_tokens_only(self):
        self.assertEqual(units.fix_own_cost(100, sessions=3, model="claude-2"), {"tokens": 300, "dollars": None})

    def test_gains_are_shown_net_of_the_fixs_own_cost(self):
        gain = {"step_ins": 10, "dollars": 2.0, "tokens": 50_000, "seconds": 600}
        net = units.net_gain(gain, {"tokens": 6000, "dollars": 0.5})
        self.assertEqual(net, {"step_ins": 10, "dollars": 1.5, "tokens": 44_000, "seconds": 600})
        self.assertIsNone(units.net_gain(dict(gain, dollars=None), {"tokens": 1, "dollars": 0.5})["dollars"])
        self.assertIsNone(units.net_gain(gain, {"tokens": 1, "dollars": None})["dollars"])


if __name__ == "__main__":
    unittest.main()
