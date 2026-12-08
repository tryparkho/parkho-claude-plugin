"""#17: the statistics behind a change's verdict, by simulation (fixed seeds, standard library only)."""
from __future__ import annotations

import math
import random
import unittest

from tests.helpers import LIB  # noqa: F401  (puts lib/ on the path)

import sequential as sq

BETTER = {"step_ins": -1, "time": -1, "done_right": +1}
SHARES = {"done_right"}
PRIM, GUARDS = ("step_ins", "time"), ("done_right",)


def run(rng: random.Random, after: bool, effect: float = 0.0, repo: str = "api") -> dict[str, tuple]:
    """One run's values: step-ins (counts), time (skewed), done right (0/1), with a request length that predicts
    step-ins."""
    words = rng.randint(3, 40)
    x = (math.log1p(words),)
    lam = max(0.05, 0.4 * math.log1p(words) + (effect if after else 0))
    k, p, t = 0, math.exp(-lam), rng.random()
    while t > p:  # Poisson draw
        k += 1
        t *= rng.random()
    return {"step_ins": (float(k), x, (repo,)), "time": (rng.lognormvariate(4, 0.8), x, (repo,)),
            "done_right": (float(rng.random() < 0.7), x, (repo,))}


def data(groups: list[list[dict]]) -> dict[str, tuple]:
    return {m: tuple([r[m] for r in g] for g in groups) for m in BETTER}


class NoEffectTest(unittest.TestCase):
    def test_changes_with_no_effect_checked_at_every_digest_rarely_get_a_verdict(self):
        """1,000 changes with no effect, each checked at 8 digests (2 to 16 matched runs after, other runs alongside):
        false Helps or Hurts at most 10% of the time, ever."""
        rng = random.Random(17)
        false = 0
        for _ in range(1000):
            mb = [run(rng, False) for _ in range(8)]
            cb = [run(rng, False, repo="web") for _ in range(16)]
            ma, ca = [], []
            for _digest in range(8):
                ma += [run(rng, True) for _ in range(2)]
                ca += [run(rng, True, repo="web") for _ in range(2)]
                v, *_ = sq.judge(data([mb, ma, cb, ca]), BETTER, SHARES, PRIM, GUARDS)
                if v in (sq.HELPS, sq.HURTS):
                    false += 1
                    break
        self.assertLessEqual(false, 100, f"{false} of 1,000 changes with no effect got Helps or Hurts")


class AdjustmentTest(unittest.TestCase):
    def runs_to_helps(self, seed: int, adjusted: bool) -> int:
        rng = random.Random(seed)
        mb = []
        for _ in range(30):
            words = rng.randint(1, 60)
            mb.append((words / 4 + rng.gauss(0, 1), (float(words),), ()))
        ma = []
        for n in range(1, 201):
            words = rng.randint(1, 60)
            ma.append((words / 4 - 1.5 + rng.gauss(0, 1), (float(words),), ()))
            v, *_ = sq.judge({"step_ins": (mb, ma, [], [])}, BETTER, set(), ("step_ins",), (), adjusted=adjusted)
            if v == sq.HELPS:
                return n
        return 201

    def test_the_adjustment_finds_a_real_effect_with_fewer_runs(self):
        """Request length explains most of the spread: adjusting for it reaches Helps in fewer runs after."""
        with_ = sorted(self.runs_to_helps(s, True) for s in range(20))
        without = sorted(self.runs_to_helps(s, False) for s in range(20))
        self.assertLess(with_[10] * 2, without[10], (with_, without))

    def test_fewer_than_20_before_runs_are_not_adjusted(self):
        rng = random.Random(3)
        mb = [(rng.random(), (rng.random(),), ()) for _ in range(19)]
        ma = [(rng.random(), (rng.random(),), ()) for _ in range(10)]
        self.assertFalse(sq.effect(mb, ma)["adjusted"])
        self.assertTrue(sq.effect(mb + [(0.5, (0.5,), ())], ma)["adjusted"])


class OtherRunsTest(unittest.TestCase):
    def test_a_week_in_which_every_run_improves_gives_the_change_no_credit(self):
        rng = random.Random(5)
        before = lambda: (rng.gauss(10, 1), (), ())  # noqa: E731
        better = lambda: (rng.gauss(6, 1), (), ())  # noqa: E731
        mb, cb = [before() for _ in range(20)], [before() for _ in range(40)]
        ma, ca = [better() for _ in range(20)], [better() for _ in range(40)]
        alone = sq.effect(mb, ma)
        self.assertLess(alone["high"], 0)  # before and after alone: a clear win
        res = sq.effect(mb, ma, cb, ca)
        self.assertTrue(res["controlled"])
        self.assertLess(res["low"], 0)
        self.assertGreater(res["high"], 0)  # against other runs in the same weeks: nothing to credit
        self.assertAlmostEqual(res["control_after"] - res["control_before"], -4, delta=0.7)


class RangeTest(unittest.TestCase):
    def test_runs_left_shrinks_as_runs_come_in(self):
        rng = random.Random(9)
        mb = [(rng.gauss(10, 2), (), ()) for _ in range(10)]
        ma = [(rng.gauss(8, 2), (), ()) for _ in range(4)]
        first = sq.runs_left(sq.effect(mb, ma))
        self.assertIsNotNone(first)
        ma += [(rng.gauss(8, 2), (), ()) for _ in range(6)]
        later = sq.runs_left(sq.effect(mb, ma))
        self.assertIsNotNone(later)
        self.assertLess(later, first + 4)

    def test_one_runaway_run_is_capped(self):
        mb = [(1.0, (), ())] * 30
        ma = [(1.0, (), ())] * 29 + [(500.0, (), ())]
        self.assertEqual(sq.effect(mb, ma)["after"], 1.0)


if __name__ == "__main__":
    unittest.main()
