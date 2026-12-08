"""The statistics behind a change's verdict (#17): an effect with a range that stays valid however often it is looked
at. Pure functions, standard library only; scorecard.py calls them at every rollup.

  groups       matched runs before and after the change, and other runs (in the same scope, not matched, the same
               weeks, the same model) before and after: each run one sample (y, x, cats), x numeric inputs and cats
               category keys (repository, workflow) used only by the adjustment.
  cap          each value capped at the 95th percentile of every value compared (not for 0/1 shares), so one runaway
               run cannot decide a verdict.
  adjustment   CUPED (Deng, Xu, Kohavi & Walker, "Improving the sensitivity of online controlled experiments by
               utilizing pre-experiment data", WSDM 2013): least squares of the before-period values on at most 4
               inputs, closed form; the comparison is on what the fit leaves. Categories enter as their before-period
               mean (leave-one-out, shrunk to the overall mean). Skipped below MIN_ADJUST before-runs.
  effect       difference in differences (Card & Krueger, AER 1994): (after - before in matched runs) - (after -
               before in other runs). Without MIN_CONTROL other runs on each side, matched after - before alone.
  range        a normal-mixture confidence sequence, the mixture SPRT's always-valid interval (Johari, Koomen,
               Pekelis & Walsh, "Always Valid Inference", Operations Research 2022, eq. for the normal mSPRT; Howard,
               Ramdas, McAuliffe & Sekhon, Annals of Statistics 2021): with V the effect's variance and tau2 the
               mixture's, radius = sqrt(V (V + tau2) / tau2 * (2 log(1/alpha) + log((V + tau2) / V))). The chance it
               ever leaves out the true effect, at any digest, is at most alpha. V uses the pooled within-group
               variance. alpha is shared (Bonferroni) between the measures a verdict reads.
  verdicts     Hurts / Helps when the range clears 0 (guards first); No effect when the range sits within +-10% of
               the before value (two one-sided tests, Schuirmann 1987, read off the same always-valid range);
               Measuring otherwise.
  runs left    how many more matched runs, at the same effect and spread, until the range would decide.
"""
from __future__ import annotations

import math

ALPHA = 0.10          # at most 1 change in 10 with no effect ever shows Helps or Hurts, checked at every digest
TAU2 = 0.1            # mixture variance per unit of run variance: tightest around 20 runs a side
MIN_ADJUST = 20       # before-runs needed to fit the adjustment
MIN_CONTROL = 5       # other runs needed on each side to compare against them
MAX_INPUTS = 4
SHRINK = 5            # a category's mean counts as this many runs at the overall mean
CAP_Q = 0.95
NO_EFFECT_BAND = 0.10
MAX_RUNS_LEFT = 1000

HELPS, MEASURING, NO_EFFECT, HURTS = "Helps", "Measuring", "No effect", "Hurts"


def mean(xs) -> float | None:
    xs = list(xs)
    return sum(xs) / len(xs) if xs else None


def quantile(xs: list[float], q: float) -> float:
    s = sorted(xs)
    return s[max(0, math.ceil(q * len(s)) - 1)]


def cap_value(values: list[float]) -> float | None:
    """The 95th percentile (nearest rank) of every value, or None when it would wipe out the measure (0 or less)."""
    if not values:
        return None
    c = quantile(values, CAP_Q)
    return c if c > 0 else None


def radius(v: float, s2: float, alpha: float) -> float:
    """The half-width of the normal-mixture confidence sequence at variance v (Johari et al. 2022)."""
    if v <= 0 or s2 <= 0:
        return 0.0
    tau2 = TAU2 * s2
    return math.sqrt(v * (v + tau2) / tau2 * (2 * math.log(1 / alpha) + math.log((v + tau2) / v)))


# ---------------------------------------------------------------- the adjustment (CUPED)


def _solve(a: list[list[float]], b: list[float]) -> list[float] | None:
    """Gaussian elimination with partial pivoting; None when singular."""
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(m[r][c]))
        if abs(m[p][c]) < 1e-12:
            return None
        m[c], m[p] = m[p], m[c]
        for r in range(c + 1, n):
            f = m[r][c] / m[c][c]
            if f:
                for k in range(c, n + 1):
                    m[r][k] -= f * m[c][k]
    out = [0.0] * n
    for r in range(n - 1, -1, -1):
        out[r] = (m[r][n] - sum(m[r][k] * out[k] for k in range(r + 1, n))) / m[r][r]
    return out


def _encode(before: list[tuple], groups: list[list[tuple]], ys_before: list[float]) -> list[list[list[float]]]:
    """Each run's inputs: its numeric x, then each category as the before-period mean of y in that category
    (leave-one-out for before-runs, shrunk towards the overall mean)."""
    overall = mean(ys_before) or 0.0
    ncat = len(before[0][2]) if before else 0
    sums: list[dict] = [{} for _ in range(ncat)]
    for (y, _, cats) in before:
        for i, key in enumerate(cats):
            s, n = sums[i].get(key, (0.0, 0))
            sums[i][key] = (s + y, n + 1)
    out = []
    for g, rows in enumerate(groups):
        enc = []
        for (y, x, cats) in rows:
            row = list(x)
            for i, key in enumerate(cats[:ncat]):
                s, n = sums[i].get(key, (0.0, 0))
                if g in (0, 2):  # before: leave this run out
                    s, n = s - y, n - 1
                row.append((s + SHRINK * overall) / (n + SHRINK))
            enc.append(row[:MAX_INPUTS])
        out.append(enc)
    return out


def adjust(groups: list[list[tuple]], ys: list[list[float]]) -> list[list[float]] | None:
    """CUPED: fits the before-period values (groups 0 and 2) on the runs' inputs, and returns what the fit leaves for
    every run (the intercept kept, so means stay on the measure's scale). None when there are too few before-runs, no
    inputs, or the fit is singular."""
    before = groups[0] + groups[2]
    yb = ys[0] + ys[2]
    if len(before) < MIN_ADJUST or not before or (not before[0][1] and not before[0][2]):
        return None
    enc = _encode(before, groups, yb)
    xb = enc[0] + enc[2]
    k = len(xb[0])
    if k == 0:
        return None
    mx = [sum(r[j] for r in xb) / len(xb) for j in range(k)]
    my = sum(yb) / len(yb)
    a = [[sum((r[i] - mx[i]) * (r[j] - mx[j]) for r in xb) for j in range(k)] for i in range(k)]
    for i in range(k):
        a[i][i] += 1e-9 * (a[i][i] + 1)
    b = [sum((r[i] - mx[i]) * (y - my) for r, y in zip(xb, yb)) for i in range(k)]
    beta = _solve(a, b)
    if beta is None:
        return None
    return [[y - sum(bj * (xj - mj) for bj, xj, mj in zip(beta, x, mx)) for y, x in zip(ys[g], enc[g])]
            for g in range(4)]


# ---------------------------------------------------------------- the effect and its range


def effect(mb: list[tuple], ma: list[tuple], cb: list[tuple] = (), ca: list[tuple] = (), share: bool = False,
           alpha: float = ALPHA, adjusted: bool = True) -> dict:
    """The effect of a change on one measure, with its always-valid range. Each group is a list of (y, x, cats).
    Returns before/after (matched, capped means), control_before/control_after (other runs; None when not used),
    effect, low, high (None when either matched side is empty), v and s2 (for runs_left), and how it was made."""
    groups = [list(mb), list(ma), list(cb), list(ca)]
    controlled = len(groups[2]) >= MIN_CONTROL and len(groups[3]) >= MIN_CONTROL
    if not controlled:
        groups[2], groups[3] = [], []
    raw = [[r[0] for r in g] for g in groups]
    c = None if share else cap_value([y for g in raw for y in g])
    ys = [[min(y, c) for y in g] for g in raw] if c is not None else raw
    out = {"before": mean(ys[0]), "after": mean(ys[1]), "control_before": mean(ys[2]) if controlled else None,
           "control_after": mean(ys[3]) if controlled else None, "controlled": controlled, "adjusted": False,
           "effect": None, "low": None, "high": None, "v": None, "s2": None,
           "n": [len(g) for g in groups]}
    if not ys[0] or not ys[1]:
        return out
    vals = adjust(groups, ys) if adjusted else None
    if vals is not None:
        out["adjusted"] = True
    else:
        vals = ys
    used = [g for g in vals if g]
    d = mean(vals[1]) - mean(vals[0])
    if controlled:
        d -= mean(vals[3]) - mean(vals[2])
    dof = sum(len(g) for g in used) - len(used)
    ss = sum((y - m) ** 2 for g in used for m in (mean(g),) for y in g)
    s2 = ss / dof if dof > 0 else 0.0
    v = s2 * sum(1 / len(g) for g in used)
    r = radius(v, s2, alpha)
    out.update(effect=d, low=d - r, high=d + r, v=v, s2=s2)
    return out


def direction(res: dict, better: int) -> int:
    """+1 better, -1 worse, 0 when the range holds 0 (or there is none)."""
    if res.get("low") is None:
        return 0
    if res["low"] > 0:
        return better
    if res["high"] < 0:
        return -better
    return 0


def within(res: dict, band: float = NO_EFFECT_BAND) -> bool:
    """The range sits within +-band of the before value: equivalent (TOST, Schuirmann 1987)."""
    if res.get("low") is None or res.get("before") is None:
        return False
    b = band * abs(res["before"])
    return res["low"] >= -b and res["high"] <= b


def decide(results: dict[str, dict], better: dict[str, int], prim: tuple, guards: tuple, n_before: int,
           n_after: int, min_runs: int = 5, no_effect_runs: int = 15) -> tuple[str, str | None]:
    """(verdict, the measure that decided it): Hurts (a primary or guard worse), Helps (a primary better), No effect
    (every primary equivalent, with no_effect_runs after), else Measuring."""
    if n_before < min_runs or n_after < min_runs:
        return MEASURING, None
    for m in tuple(prim) + tuple(guards):
        if m in results and direction(results[m], better[m]) < 0:
            return HURTS, m
    for m in prim:
        if m in results and direction(results[m], better[m]) > 0:
            return HELPS, m
    if n_after >= no_effect_runs and prim and all(m in results and within(results[m]) for m in prim):
        return NO_EFFECT, prim[0]
    return MEASURING, None


def judge(data: dict[str, tuple], better: dict[str, int], shares: set, prim: tuple, guards: tuple,
          adjusted: bool = True, min_runs: int = 5, no_effect_runs: int = 15, n_before: int | None = None,
          n_after: int | None = None) -> tuple[str, str | None, dict, float]:
    """One verdict over several measures: data[m] = (mb, ma, cb, ca). alpha is split evenly (Bonferroni) between the
    measures the verdict reads, so the chance of any false Helps or Hurts stays at most ALPHA. Returns (verdict, the
    measure that decided it, each measure's effect, the alpha each range used)."""
    read = list(dict.fromkeys(tuple(prim) + tuple(guards)))
    alpha = ALPHA / max(1, len(read))
    results = {m: effect(*groups, share=m in shares, alpha=alpha, adjusted=adjusted) for m, groups in data.items()}
    nb = n_before if n_before is not None else max((len(g[0]) for g in data.values()), default=0)
    na = n_after if n_after is not None else max((len(g[1]) for g in data.values()), default=0)
    v, m = decide(results, better, prim, guards, nb, na, min_runs, no_effect_runs)
    return v, m, results, alpha


def runs_left(res: dict, alpha: float = ALPHA, min_runs: int = 5, no_effect_runs: int = 15) -> int | None:
    """More matched runs after the change until the range decides (clears 0, or sits within the band), if the effect
    and spread stay as they are now; other runs after grow in step. None when not in sight (over MAX_RUNS_LEFT)."""
    if res.get("effect") is None:
        return None
    nb, na, ncb, nca = res["n"]
    d, s2 = abs(res["effect"]), res["s2"] or 0.0
    band = NO_EFFECT_BAND * abs(res["before"] or 0)
    if s2 == 0:  # every run alike: only the minimum runs stand in the way
        return max(0, min_runs - na) if d > 0 else max(0, no_effect_runs - na) if band > 0 else None
    ratio = nca / na if res["controlled"] and na else 0

    def decided(k: int) -> bool:
        a = na + k
        v = s2 * (1 / nb + 1 / a + ((1 / ncb + 1 / max(1, round(nca + ratio * k))) if res["controlled"] else 0))
        r = radius(v, s2, alpha)
        return (a >= min_runs and r < d) or (a >= no_effect_runs and d + r <= band)

    if decided(0):
        return 0
    hi = 1
    while not decided(hi):
        hi *= 2
        if hi > MAX_RUNS_LEFT:
            return None
    lo = hi // 2
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        lo, hi = (lo, mid) if decided(mid) else (mid, hi)
    return hi
