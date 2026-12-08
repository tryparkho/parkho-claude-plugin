"""The live scorecard (Eval 2): does each change to your setup improve your real runs?

At every rollup, each setup_change row (setup_changes.py) is scored into change_score:

  runs like it    method matched: a fix applied through apply-fix, the runs its opportunity's matcher finds
                  (opportunities.MATCHERS), before = the row's own runs plus earlier matches, after = matches since
                  the change. A hand edit that names an open opportunity's subject is scored as its fix (matched too).
                  method inferred: other hand edits, runs inferred from the change (inferred.py). method broad: a
                  change nothing can be inferred from, every run in its scope; shown as numbers only.
                  Matched and inferred runs stay inside the change's scope.
  other runs      runs in the same scope, not matched, in the same weeks (from the first matched run before to the
                  change, and from the change to the last matched run after), on the same model: the control of a
                  difference in differences (sequential.effect).
  one model       when the runs compared were on more than one model, only the runs on the model with the most runs
                  on both sides are compared, and the note says so (a model change itself is not filtered).
  measures        done right (the last check passed; runs with no check left out), your corrections, step-ins,
                  struggle, time, tokens, and cost at API prices when every run compared has a price (units.py),
                  plus the primary measure of the fix's signal (PRIMARY). Done right and cost are guards: cost in
                  dollars when priced, else in tokens. Inferred and broad changes: every measure is a primary.
  statistics      sequential.py: means capped at the 95th percentile, adjusted for difficulty (CUPED), and an
                  always-valid range on the effect, its alpha shared between the measures the verdict reads. The old
                  fixed 90% bootstrap interval of after - before medians stays in low/high for reference only.
  verdict         Measuring below 5 runs before or after. Hurts / Helps when the range clears 0 (guards first); No
                  effect with 15+ runs after and every primary's range within ±10% of before (TOST); else Measuring,
                  with runs_left. Checks first (Kohavi, Tang & Xu, Trustworthy Online Controlled Experiments, 2020):
                  matched runs per week fell by more than half after the change (and their share of your runs too):
                  Matching changed, no verdict; changes whose runs after mostly overlap share the earliest one's
                  verdict and are named together.

"Done right" in the spec also asks that the run's files were not reverted within a day. The store has no such
fact (it would need git history per file after each run), so done right is the last check passing, alone.

A fix (not broad) that has No effect becomes an Archive row, and one that Hurts a Roll back row, in `opportunity`.
Broad results are shown, never turned into rows. Nothing is changed automatically.
"""
from __future__ import annotations

import bisect
import hashlib
import json
import math
import random
from collections import Counter, defaultdict
from datetime import timedelta
from pathlib import Path

import sequential as sq
import units
from turns import parse_ts

HELPS, NOT_ENOUGH, NO_EFFECT, HURTS = "Helps", "Not enough runs yet", "No effect", "Hurts"
VERDICTS = (HELPS, NOT_ENOUGH, NO_EFFECT, HURTS)  # Parkho's own help (holdout.py), a fixed comparison
MEASURING, MATCHING_CHANGED = sq.MEASURING, "Matching changed"
CHANGE_VERDICTS = (HURTS, HELPS, MEASURING, NO_EFFECT, MATCHING_CHANGED)  # change_score, in the order shown
MATCHED, INFERRED, BROAD = "matched", "inferred", "broad"  # change_score.method
MIN_RUNS = 5            # matching runs before and after, each, before any verdict
NO_EFFECT_RUNS = 15     # runs after before "No effect" can be said
NO_EFFECT_BAND = 0.10   # the interval sits within ±10% of the before value
RESAMPLES = 2000
LEVEL = 0.90
RECEIPT_DAYS = 30
AFTER_RUNS = 10         # the newest matched runs after a change kept in change_score.after_runs (an ablation, #19)

# measure: (words, "median" or "share", +1 when higher is better, -1 when lower is)
MEASURES = {
    "done_right": ("done right (last check passed)", "share", +1),
    "corrections": ("your corrections", "median", -1),
    "struggle": ("struggle (errors, repeats, longest error chain)", "median", -1),
    "time": ("time (active seconds)", "median", -1),
    "step_ins": ("step-ins", "median", -1),
    "cost": ("tokens", "median", -1),
    "dollars": ("cost at API prices", "median", -1),
    "error_family": ("that error, per run", "median", -1),
    "same_error_again": ("same error again", "median", -1),
    "blocked_calls": ("those calls blocked, per run", "median", -1),
    "own_commands": ("commands you ran yourself", "median", -1),
    "asked_again": ("asked again", "median", -1),
    "typed_by_hand": ("request typed by hand", "share", -1),
    "typed_again": ("instruction typed again", "median", -1),
}
GENERAL = ("done_right", "corrections", "step_ins", "struggle", "time", "cost")
GUARDS = ("done_right", "cost")  # cost is guarded in dollars when every run compared has a price
PRIMARY = {
    "recurring_error": ("error_family", "same_error_again"),
    "blocked_repeatedly": ("blocked_calls", "same_error_again"),
    "repeated_instruction": ("asked_again", "typed_again"),
    "same_request": ("asked_again", "typed_by_hand"),
    "same_commands": ("own_commands", "time"),
    "after_edit": ("own_commands", "time"),
}
SKILL_SIGNALS = {"struggle", "skill_struggles", "repeated_work", "help_chain", "public_tool_by_hand",
                 "model_changed", "public_update", "unused_public_skill"}
KIND_WORDS = {"claude_md_line": "CLAUDE.md line", "mcp_server": "MCP server", "claude_code_version": "Claude Code version",
              "permission": "permission rule"}


def primaries(signal: str | None) -> tuple[str, ...]:
    if signal in PRIMARY:
        return PRIMARY[signal]
    return ("done_right", "struggle") if signal in SKILL_SIGNALS else ("struggle", "time")


# ---------------------------------------------------------------- per-run values


def run_value(measure: str, run: dict, es: list[dict], ctx: dict | None) -> float | None:
    """One run's value of a measure; None leaves the run out of that measure (done right with no check)."""
    import opportunities as o
    if measure == "done_right":
        return None if run["last_check_ok"] is None else float(run["last_check_ok"])
    if measure == "corrections":
        return run["asked_again"] + run["rejected_by_you"] + run["interrupts"]
    if measure == "struggle":
        return run["struggle"] + run["errors"] + run["same_error_again"] + run["longest_error_chain"]
    if measure == "time":
        return run["active_s"]
    if measure == "cost":
        return run["_tokens"]
    if measure == "dollars":
        return units.run_cost(run)
    if measure == "step_ins":
        return run["step_ins"]
    if measure in ("same_error_again", "own_commands", "asked_again"):
        return run[measure]
    if measure == "error_family":
        return sum(1 for e in es if o._is_family(e, ctx["family"], ctx["errors"]))
    if measure == "blocked_calls":
        return sum(1 for e in es if e["status"] == "blocked" and (e["tool"] or "", e["command_class"] or "") in ctx["calls"])
    if measure == "typed_by_hand":
        return 0.0 if run["entry_skill"] else 1.0
    if measure == "typed_again":
        return sum(1 for e in es if e["kind"] == "prompt" and o._similar(e["fingerprint"], ctx["said"], o.SAME_INSTRUCTION))
    raise KeyError(measure)


# ---------------------------------------------------------------- statistics


def median(xs: list[float]) -> float:
    s = sorted(xs)
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


def _median_draw(s: list[float], rng: random.Random) -> float:
    """The median of one bootstrap resample of sorted `s`: the k-th of n uniforms is Beta(k, n-k+1), and the
    resample's k-th value is s[floor(u * n)]; for an even n, the next one up is u + (1-u) * Beta(1, n-k)."""
    n = len(s)
    k = (n + 1) // 2
    u = rng.betavariate(k, n - k + 1)
    lo = s[min(n - 1, int(u * n))]
    if n % 2:
        return lo
    v = u + (1 - u) * rng.betavariate(1, n - k)
    return (lo + s[min(n - 1, int(v * n))]) / 2


def _share_sampler(xs: list[float]):
    """Draws a bootstrap resample's share of 1s: Binomial(n, p) / n, by its cumulative distribution."""
    n, p = len(xs), sum(xs) / len(xs)
    if p in (0.0, 1.0):
        return lambda rng: p
    cdf, total = [], 0.0
    for k in range(n + 1):
        total += math.exp(math.lgamma(n + 1) - math.lgamma(k + 1) - math.lgamma(n - k + 1)
                          + k * math.log(p) + (n - k) * math.log(1 - p))
        cdf.append(total)
    return lambda rng: min(bisect.bisect_left(cdf, rng.random() * total), n) / n


def compare(before: list[float], after: list[float], kind: str, seed: int) -> tuple:
    """(before, after, low, high): the two medians (or shares) and the 90% bootstrap interval of after - before.
    The interval is None when either side has fewer than 2 values."""
    if not before or not after:
        return (median(before) if before else None, median(after) if after else None, None, None)
    stat = (lambda xs: sum(xs) / len(xs)) if kind == "share" else median
    b, a = stat(before), stat(after)
    if len(before) < 2 or len(after) < 2:
        return b, a, None, None
    if min(before) == max(before) and min(after) == max(after):  # every resample is the same: no need to draw
        return b, a, round(a - b, 4), round(a - b, 4)
    rng = random.Random(seed)
    if kind == "share":
        db, da = _share_sampler(before), _share_sampler(after)
        draws = sorted(da(rng) - db(rng) for _ in range(RESAMPLES))
    else:
        sb, sa = sorted(before), sorted(after)
        draws = sorted(_median_draw(sa, rng) - _median_draw(sb, rng) for _ in range(RESAMPLES))
    tail = (1 - LEVEL) / 2
    low, high = draws[int(tail * RESAMPLES)], draws[int((1 - tail) * RESAMPLES) - 1]
    return b, a, round(low, 4), round(high, 4)


def _direction(measure: str, low, high, measures: dict = MEASURES) -> int:
    """+1 better, -1 worse, 0 when the interval holds 0 (or there is none)."""
    if low is None:
        return 0
    better = measures[measure][2]
    if low > 0 or high < 0:
        return better if low > 0 else -better
    return 0


def verdict(n_before: int, n_after: int, results: dict[str, tuple], prim: tuple, guards: tuple,
            measures: dict = MEASURES) -> tuple[str, str | None]:
    """(verdict, the measure that decided it). `measures` gives each measure's direction (MEASURES' shape); Eval 4
    (holdout.py) passes its own, with "without" as before and "with" as after."""
    if n_before < MIN_RUNS or n_after < MIN_RUNS:
        return NOT_ENOUGH, None
    for m in tuple(prim) + tuple(guards):
        if _direction(m, *results[m][2:], measures) < 0:
            return HURTS, m
    for m in prim:
        if _direction(m, *results[m][2:], measures) > 0:
            return HELPS, m
    if n_after >= NO_EFFECT_RUNS and all(_within(*results[m]) for m in prim):
        return NO_EFFECT, prim[0]
    return NOT_ENOUGH, None


def _within(before, after, low, high) -> bool:
    if low is None or before is None:
        return False
    band = NO_EFFECT_BAND * abs(before)
    return low >= -band and high <= band


# ---------------------------------------------------------------- scoring every change


def _seed(text: str) -> int:
    return int(hashlib.sha1(text.encode()).hexdigest()[:16], 16)


def run_models_and_tokens(conn) -> tuple[dict[str, str | None], dict[str, int]]:
    """Each run's main-session model (the one most of its API requests used) and its tokens in + out."""
    counts: dict[str, Counter] = defaultdict(Counter)
    for rk, model, n in conn.execute(
            "SELECT rt.run_key, e.model, count(*) FROM run_turn rt JOIN event e ON e.file_key = rt.file_key "
            "AND e.turn_seq = rt.seq WHERE e.kind = 'usage' AND e.agent_id IS NULL AND e.model IS NOT NULL "
            "AND e.model NOT LIKE '<%' AND e.copied_from IS NULL GROUP BY rt.run_key, e.model"):
        counts[rk][model] = n
    models = {rk: sorted(c.items(), key=lambda kv: (-kv[1], kv[0]))[0][0] for rk, c in counts.items()}
    tokens = dict(conn.execute(
        "SELECT rt.run_key, coalesce(sum(coalesce(t.tokens_in, 0) + coalesce(t.tokens_out, 0)), 0) FROM run_turn rt "
        "JOIN turn t ON t.file_key = rt.file_key AND t.seq = rt.seq GROUP BY rt.run_key").fetchall())
    return models, tokens


def _in_scope(run: dict, scope: str) -> bool:
    return scope == "global" or bool(run["repo"]) and f"repo {Path(run['repo']).name}" == scope


def _one_model(before: list[dict], after: list[dict]) -> tuple[list[dict], list[dict], str | None, str | None]:
    """Keeps the runs on one model: the one with the most runs on both sides. Returns the note when it filtered."""
    models = sorted({r["_model"] for r in before + after}, key=lambda m: m or "")
    if len(models) <= 1:
        return before, after, models[0] if models else None, None
    best = max(models, key=lambda m: (min(sum(r["_model"] == m for r in before), sum(r["_model"] == m for r in after)),
                                      sum(r["_model"] == m for r in before + after), m or ""))
    others = ", ".join(m or "unknown" for m in models if m != best)
    return ([r for r in before if r["_model"] == best], [r for r in after if r["_model"] == best], best,
            f"the model changed inside the window ({others}): only runs on {best or 'an unknown model'} compared")


def _open_opportunities(conn, by_key, steps, commands, errors) -> list[dict]:
    """Opportunities with no decision yet, each with `_ctx` (its matcher's context) and `_names` (the command classes
    its runs' calls stand for), for hand edits that fix one (inferred.opportunity_for)."""
    import opportunities
    out = []
    for o in conn.execute("SELECT o.* FROM opportunity o LEFT JOIN decision d ON d.opportunity_key = o.opportunity_key "
                          "WHERE d.opportunity_key IS NULL AND o.signal IN (%s) ORDER BY o.runs DESC, o.opportunity_key"
                          % ",".join("?" * len(opportunities.MATCHERS)), tuple(opportunities.MATCHERS)):
        o = dict(o)
        ctx = opportunities.match_context(o["signal"], o["subject"], o["repo"], json.loads(o["run_keys"] or "[]"),
                                          by_key, steps, commands, errors)
        if ctx is None:
            continue
        o["_ctx"] = ctx
        o["_names"] = sorted({cls for _, cls in ctx.get("calls", ()) if cls})
        out.append(o)
    return out


def _features(run: dict, es: list[dict]) -> tuple[tuple, tuple]:
    """A run's inputs for the adjustment (sequential.adjust): request words and files touched (logged), and its
    repository and workflow as categories."""
    files = {p for e in es if e.get("kind") == "tool_call" and e.get("paths") for p in json.loads(e["paths"])}
    return ((math.log1p(run.get("request_words") or 0), math.log1p(len(files))),
            (run.get("repo") or "", run.get("workflow_key") or ""))


def score(conn, runs: list[dict], steps: dict[str, list[dict]], commands: dict[int, str], errors: dict[int, str],
          stamp: str) -> list[dict]:
    """Scores every setup change into change_score (call inside the rollup, after setup_changes.record). Returns the
    Archive and Roll back opportunity rows for fixes with No effect or that Hurt."""
    import inferred
    import opportunities
    from setup_changes import FIX_KINDS
    models, tokens = run_models_and_tokens(conn)
    by_key = {}
    for r in runs:
        r = dict(r, _model=models.get(r["run_key"]), _tokens=tokens.get(r["run_key"], 0), _t=parse_ts(r["start_ts"]))
        if r["_t"]:
            r["_x"] = _features(r, steps.get(r["run_key"], []))
            by_key[r["run_key"]] = r
    ordered = sorted(by_key.values(), key=lambda r: r["_t"])
    now = parse_ts(stamp)
    recent = now - timedelta(days=RECEIPT_DAYS) if now else None
    if now and ordered and ordered[-1]["_t"] > now:  # a clock ahead of this machine's: the newest run is "now"
        now = ordered[-1]["_t"]
    cache: dict = {}
    found: list[tuple[dict, dict]] = []  # (change, its result) for fixes, for the Archive and Roll back rows
    scored: list[tuple[dict, dict]] = []  # every change and its result
    open_opps = None
    changes = [dict(c) for c in conn.execute("SELECT * FROM setup_change ORDER BY ts, id")]
    for c in changes:
        t0 = parse_ts(c["ts"])
        if not t0:
            continue
        detail = json.loads(c["detail"] or "{}")
        opp = detail.get("opportunity") if c["source"] == "parkho_fix" else None
        ctx = opportunities.match_context(opp["signal"], opp["subject"], opp.get("repo"), opp.get("run_keys") or [],
                                          by_key, steps, commands, errors) if opp else None
        match, method, signal, own = None, BROAD, None, set()
        if ctx is not None:
            match, method, signal, own = opportunities.MATCHERS[opp["signal"]], MATCHED, opp["signal"], \
                set(opp.get("run_keys") or [])
        elif c["source"] != "parkho_fix":
            guess = inferred.infer(c, ordered, steps, t0)
            if c["source"] == "you":
                if open_opps is None:
                    open_opps = _open_opportunities(conn, by_key, steps, commands, errors)
                hit = inferred.opportunity_for(c, guess, open_opps, FIX_KINDS)
                if hit:
                    ctx, match, method, signal = hit["_ctx"], opportunities.MATCHERS[hit["signal"]], MATCHED, hit["signal"]
                    own = set(json.loads(hit["run_keys"] or "[]"))
            if match is None and guess is not None:
                ctx, match, method = guess, inferred.matches, INFERRED
        if method == BROAD:
            key = (c["scope"], c["ts"], c["kind"] == "model")
            if key not in cache:
                scoped = [r for r in ordered if _in_scope(r, c["scope"])]
                after = [r for r in scoped if r["_t"] >= t0 or _started_with(r, c, t0)]
                before = [r for r in scoped if r["_t"] < t0 and not _started_with(r, c, t0)]
                cache[key] = _score_runs(before, after, GENERAL, (), "|".join(map(str, key)),
                                         c["kind"] != "model", None, steps, recent, [], now, t0)
            result = dict(cache[key], method=BROAD)
        else:
            hit_keys = set()
            for r in ordered:
                if not _in_scope(r, c["scope"]):  # a repository's CLAUDE.md line or setting acts only there
                    continue
                if match(r, steps.get(r["run_key"], []), ctx) or (r["run_key"] in own and r["_t"] < t0) \
                        or _used_fix(r, c):
                    hit_keys.add(r["run_key"])
            hits = [r for r in ordered if r["run_key"] in hit_keys]
            before = [r for r in hits if r["_t"] < t0]
            after = [r for r in hits if r["_t"] >= t0]
            others = [r for r in ordered if r["run_key"] not in hit_keys and _in_scope(r, c["scope"])]
            # inferred: nothing says which measure the change is for, so every measure is a primary, as for broad
            prim = primaries(signal) if signal else GENERAL
            result = _score_runs(before, after, prim, tuple(g for g in GUARDS if g not in prim), c["id"],
                                 c["kind"] != "model", ctx, steps, recent, others, now, t0)
            result["method"] = method
            dropped = _matching_dropped(before, after, others, t0, now)
            if dropped:
                result.update(verdict=MATCHING_CHANGED, decided_by=None, note=_join(result["note"], dropped))
            if c["source"] == "parkho_fix":
                found.append((c, result))
        scored.append((c, result))
    _overlaps(scored)
    for c, result in scored:
        predicted = _predicted(conn, c["opportunity_key"]) if c["opportunity_key"] else None
        for m, row in result["rows"].items():
            conn.execute("INSERT INTO change_score (change_id, measure, role, n_before, n_after, before, after, low, high, "
                         "verdict, broad, model, note, recent_after, computed_ts, method, control_before, control_after, "
                         "effect, cs_low, cs_high, runs_left, days_left, predicted, actual, after_runs) VALUES "
                         "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                         (c["id"], m, row["role"], result["n_before"], result["n_after"], row["before"], row["after"],
                          row["low"], row["high"], result["verdict"], int(result["method"] == BROAD), result["model"],
                          result["note"], len(result["recent_keys"]), stamp, result["method"], row["control_before"],
                          row["control_after"], row["effect"], row["cs_low"], row["cs_high"], result["runs_left"],
                          result["days_left"], predicted if m == "step_ins" else None,
                          result["actual"] if m == "step_ins" else None,
                          None if result["method"] == BROAD else json.dumps(result["after_keys"][-AFTER_RUNS:])))
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('receipt', ?)", (json.dumps(_saved(found, ordered, conn, recent)),))
    return _proposals(found, changes, by_key)


def _join(*notes) -> str | None:
    return "; ".join(n for n in notes if n) or None


DROP_WINDOW = timedelta(days=28)  # matched runs per week before the change are counted over the 4 weeks before it
DROP_AFTER = timedelta(days=7)    # and after it once a week has passed


def _matching_dropped(before: list[dict], after: list[dict], others: list[dict], t0, now) -> str | None:
    """Matched runs fell by more than half after the change, relative to your other runs in the same weeks: the fix
    likely changed the very calls the matcher looks for, so a verdict would compare different work."""
    if now is None or now - t0 < DROP_AFTER:
        return None
    nb = sum(1 for r in before if r["_t"] >= t0 - DROP_WINDOW)
    ob = sum(1 for r in others if t0 - DROP_WINDOW <= r["_t"] < t0)
    na, oa = len(after), sum(1 for r in others if r["_t"] >= t0)
    if nb < MIN_RUNS or not na + oa:
        return None
    days_b = max(1.0, min(DROP_WINDOW, t0 - min(r["_t"] for r in before)).total_seconds() / 86400)
    days_a = max(1.0, (now - t0).total_seconds() / 86400)
    rate_b, rate_a = nb / days_b * 7, na / days_a * 7
    share_b, share_a = nb / (nb + ob), na / (na + oa)
    if rate_a < rate_b / 2 and share_a < share_b / 2:
        return (f"matching changed: {rate_b:.1f} matched runs a week before, {rate_a:.1f} after; the change may have "
                "changed the very calls Parkho looks for, so no verdict")
    return None


def _overlaps(scored: list[tuple[dict, dict]]) -> None:
    """Changes (not broad) whose runs after are mostly the same runs share one verdict: the earliest one's numbers,
    named together in each one's note."""
    items = [(c, r) for c, r in scored if r["method"] != BROAD and r["after_keys"]]
    parent = list(range(len(items)))

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    sets = [set(r["after_keys"]) for _, r in items]
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            if len(sets[i] & sets[j]) * 2 >= min(len(sets[i]), len(sets[j])):
                parent[root(j)] = root(i)
    groups: dict[int, list[int]] = defaultdict(list)
    for i in range(len(items)):
        groups[root(i)].append(i)
    for members in groups.values():
        if len(members) < 2:
            continue
        first = min(members, key=lambda i: (items[i][0]["ts"], items[i][0]["id"]))
        names = [what(items[i][0]) + f" ({items[i][0]['id'][:8]})" for i in members]
        shared = items[first][1]
        for i in members:
            c, r = items[i]
            together = "measured together with " + ", ".join(n for k, n in zip(members, names) if k != i) + \
                ": their runs overlap, so they share one verdict"
            keep = {k: r[k] for k in ("method", "recent_keys", "after_keys")}
            r.update({k: v for k, v in shared.items() if k not in keep})
            r["note"] = _join(shared["note"] if i != first else r["note"], together)
            r["together"] = [items[k][0]["id"] for k in members]


def _predicted(conn, opportunity_key: str) -> float | None:
    """The step-ins a month #15's forecast predicted the fix would spare (fix_forecast.step_ins_mid, net gain a month):
    as it stood when the fix was applied (kept in decision.opportunity), else the latest forecast; else None."""
    try:
        d = conn.execute("SELECT opportunity FROM decision WHERE opportunity_key = ? AND decision = 'applied'",
                         (opportunity_key,)).fetchone()
        kept = json.loads(d[0]).get("forecast_step_ins_month") if d and d[0] else None
        if kept is not None:
            return float(kept)
        row = conn.execute("SELECT step_ins_mid FROM fix_forecast WHERE opportunity_key = ?",
                           (opportunity_key,)).fetchone()
        return float(row[0]) if row and row[0] is not None else None
    except Exception:  # noqa: BLE001 (an older store: no prediction shown)
        return None


def _started_with(run: dict, change: dict, t0) -> bool:
    """A new model's time is its first API request, seconds after the run that made it started: that run is after."""
    return change["kind"] == "model" and run["_model"] == change["name"] and t0 - run["_t"] <= timedelta(hours=1)


def _used_fix(run: dict, change: dict) -> bool:
    """A run that started with the fix itself (the slash command or skill it added) is one it should affect."""
    return change["kind"] in ("skill", "command") and (run["entry_skill"] == change["name"]
                                                       or change["name"] in json.loads(run["skills"] or "[]"))


def _score_runs(before, after, prim, guards, seed_key, one_model, ctx, steps, recent, others, now, t0) -> dict:
    """One change's numbers and verdict (sequential.judge): matched runs before and after, against other runs in
    the same scope, weeks and model."""
    model, note = None, None
    if one_model:
        before, after, model, note = _one_model(before, after)
        if model is not None or note:
            others = [r for r in others if r["_model"] == model]
    cb = [r for r in others if before and before[0]["_t"] <= r["_t"] < t0]
    ca = [r for r in others if after and t0 <= r["_t"] <= after[-1]["_t"]]
    priced = bool(before or after) and all(units.run_cost(r) is not None for r in before + after + cb + ca)
    if priced:
        guards = tuple("dollars" if g == "cost" else g for g in guards)
        prim = tuple(prim) + (("dollars",) if "cost" in prim else ())  # broad: every measure is a primary
    measures = list(dict.fromkeys(tuple(prim) + tuple(guards) + GENERAL + (("dollars",) if priced else ())))
    data = {}
    for m in measures:
        data[m] = tuple([(v, r["_x"][0], r["_x"][1]) for r in g
                         if (v := run_value(m, r, steps.get(r["run_key"], []), ctx)) is not None]
                        for g in (before, after, cb, ca))
    better = {m: MEASURES[m][2] for m in measures}
    shares = {m for m in measures if MEASURES[m][1] == "share"}
    v, decided, results, alpha = sq.judge(data, better, shares, tuple(prim), tuple(guards),
                                          min_runs=MIN_RUNS, no_effect_runs=NO_EFFECT_RUNS,
                                          n_before=len(before), n_after=len(after))
    enough = len(before) >= MIN_RUNS and len(after) >= MIN_RUNS
    rows = {}
    for m in measures:
        res = results[m]
        vb, va = [x[0] for x in data[m][0]], [x[0] for x in data[m][1]]
        low = high = None
        if enough:  # the fixed 90% interval of before and after alone, kept for reference (not for the verdict)
            _, _, low, high = compare(vb, va, MEASURES[m][1], _seed(f"{seed_key}\0{m}"))
        places = 6 if m == "dollars" else 4  # a run costs fractions of a cent
        rnd = lambda x: None if x is None else round(x, places)  # noqa: E731
        decides = enough and res["low"] is not None
        rows[m] = {"role": "primary" if m in prim else "guard" if m in guards else "measure",
                   "before": rnd(res["before"]), "after": rnd(res["after"]), "low": low, "high": high,
                   "control_before": rnd(res["control_before"]), "control_after": rnd(res["control_after"]),
                   "effect": rnd(res["effect"]), "cs_low": rnd(res["low"]) if decides else None,
                   "cs_high": rnd(res["high"]) if decides else None}
    left = None
    if v == sq.MEASURING:
        found_left = [n for m in prim if (n := sq.runs_left(results[m], alpha, MIN_RUNS, NO_EFFECT_RUNS)) is not None]
        left = max(min(found_left), MIN_RUNS - len(after), 1) if found_left else None
    pace = _pace(before, after, t0, now)
    step = results.get("step_ins") or {}
    actual = None if step.get("effect") is None or pace is None else round(-step["effect"] * pace * 30, 2)
    if cb or ca:
        note = _join(note, None if results[prim[0]]["controlled"] else
                     f"too few other runs to compare against ({len(cb)} before, {len(ca)} after)")
    return {"rows": rows, "verdict": v, "decided_by": decided, "n_before": len(before), "n_after": len(after),
            "model": model, "note": note, "after_keys": [r["run_key"] for r in after],
            "recent_keys": [r["run_key"] for r in after if recent and r["_t"] >= recent],
            "runs_left": left, "days_left": None if left is None or not pace else round(left / pace, 1),
            "actual": actual}


def _pace(before: list[dict], after: list[dict], t0, now) -> float | None:
    """Matched runs a day: since the change when it has 2+ runs after, else over the 4 weeks before it."""
    if now and len(after) >= 2:
        return len(after) / max(1.0, (now - t0).total_seconds() / 86400)
    recent = [r for r in before if r["_t"] >= t0 - DROP_WINDOW]
    if len(recent) >= 2:
        return len(recent) / max(1.0, (t0 - recent[0]["_t"]).total_seconds() / 86400)
    return None


def _gain(row: dict | None, runs: int) -> float | None:
    """What a fix spared over `runs` runs: minus its effect (after other runs and the adjustment) per run."""
    if not row or row.get("effect") is None:
        return None
    return -row["effect"] * runs


def fix_tokens(conn, change: dict) -> int:
    """The tokens a change loads into every session of its scope: a CLAUDE.md line's text, or a skill's or
    command's listing (its name and description); 0 for anything else (a hook, a permission rule)."""
    if change["kind"] == "claude_md_line":
        return units.text_tokens(json.loads(change["detail"] or "{}").get("text") or "")
    if change["kind"] in ("skill", "command"):
        row = conn.execute("SELECT max(listing_chars) FROM installed WHERE kind = ? AND name = ?",
                           (change["kind"], change["name"])).fetchone()
        return units.text_tokens(int(row[0] or 0))
    return 0


def write_kind(conn) -> str:
    """The cache write your sessions use most: Claude Code writes 1-hour cache entries in some setups."""
    one_hour, five = conn.execute("SELECT coalesce(sum(tokens_cache_write_1h), 0), coalesce(sum(tokens_cache_write_5m), 0) "
                                  "FROM event WHERE kind = 'usage' AND copied_from IS NULL").fetchone()
    return "1h" if one_hour > five else "5m"


def own_cost(conn, change: dict, ordered: list[dict], recent, write: str) -> dict:
    """A fix's own cost over the last 30 days: its tokens in every session of its scope since it was added, at the
    price of the model most of those runs used (units.fix_own_cost)."""
    tokens = fix_tokens(conn, change)
    t0 = parse_ts(change["ts"])
    since = max(t0, recent) if t0 and recent else t0 or recent
    runs = [r for r in ordered if _in_scope(r, change["scope"]) and (since is None or r["_t"] >= since)]
    sessions = len({r["session_id"] for r in runs})
    model = Counter(r["_model"] for r in runs).most_common(1)[0][0] if runs else None
    return units.fix_own_cost(tokens, sessions, model, write)


def _saved(found: list[tuple[dict, dict]], ordered: list[dict], conn, recent) -> dict:
    """The receipt's numbers: over your fixes (scored on their matching runs, never broad) whose verdict is Helps,
    (before - after median) x their runs after in the last 30 days, for step-ins, time, tokens and dollars at API
    prices, less each fix's own cost (tokens and dollars) over those 30 days. Each run counts once, for the first
    fix it came after, so two fixes over the same runs (or one edit's lines) do not count them twice. Dollars are
    None when a fix's runs or its own cost have no price."""
    counted: set[str] = set()
    out = {"step_ins": 0.0, "seconds": 0.0, "tokens": 0.0, "dollars": 0.0, "own_tokens": 0, "own_dollars": 0.0}
    write = write_kind(conn)
    for c, res in found:
        rows = res["rows"]
        if res["verdict"] != HELPS or _gain(rows["time"], 1) is None:
            continue
        new = [k for k in res["recent_keys"] if k not in counted]
        counted.update(new)
        own = own_cost(conn, c, ordered, recent, write)
        for key, row in (("step_ins", "step_ins"), ("seconds", "time"), ("tokens", "cost"), ("dollars", "dollars")):
            g = _gain(rows.get(row), len(new))
            if out[key] is not None:
                out[key] = None if g is None and key == "dollars" else out[key] + (g or 0)
        out["own_tokens"] += own["tokens"]
        out["own_dollars"] = None if own["dollars"] is None or out["own_dollars"] is None \
            else out["own_dollars"] + own["dollars"]
    out["tokens"] -= out["own_tokens"]
    out["dollars"] = None if out["dollars"] is None or out["own_dollars"] is None else out["dollars"] - out["own_dollars"]
    return {**{k: (round(v, 6) if isinstance(v, float) else v) for k, v in out.items()}, "runs": len(counted)}


# ---------------------------------------------------------------- Archive and Roll back proposals


def num(x) -> str:
    if x is None:
        return "-"
    return str(int(x)) if float(x).is_integer() else f"{x:.2f}".rstrip("0").rstrip(".")


def what(c: dict) -> str:
    kind = KIND_WORDS.get(c["kind"], c["kind"].replace("_", " "))
    return f"{kind} in {c['scope']}" if c["scope"] != "global" else f"{kind}, global"


def numbers(measure: str, row: dict, n_before: int, n_after: int) -> str:
    unit = "%" if MEASURES[measure][1] == "share" else ""
    scale = 100 if unit else 1
    f = lambda x: "-" if x is None else num(round(x * scale, 2)) + unit  # noqa: E731
    if measure == "dollars":
        f = lambda x: "-" if x is None else units.fmt_dollars(x).removesuffix(" at API prices")  # noqa: E731
    others = f"; other runs {f(row['control_before'])} → {f(row['control_after'])}" \
        if row.get("control_before") is not None else ""
    effect = f"; effect {f(row['effect'])}, range {f(row['cs_low'])} to {f(row['cs_high'])}" \
        if row.get("cs_low") is not None else ""
    return (f"{MEASURES[measure][0]} {f(row['before'])} before, {f(row['after'])} after ({n_before} before, "
            f"{n_after} after{others}{effect})")


# ---------------------------------------------------------------- "Your changes", in your words


def your_changes(conn, change: str | None = None) -> list[tuple[list[dict], dict[str, dict]]]:
    """Your changes in the order shown (show_order): (the changes of one fix or edit, newest first; its change_score
    rows by measure). `change`: only those whose id starts with it or whose fix's key contains it."""
    changes = [dict(r) for r in conn.execute("SELECT * FROM setup_change ORDER BY ts DESC, id")]
    if change:
        changes = [c for c in changes if c["id"].startswith(change) or (c["opportunity_key"] or "").find(change) >= 0]
    groups: dict[str, list[dict]] = {}
    for c in changes:
        groups.setdefault(c["opportunity_key"] or f"{c['ts']}|{c['scope']}|{c['kind']}", []).append(c)
    entries = []
    for n, cs in enumerate(groups.values()):
        rows = {r["measure"]: dict(r) for r in conn.execute("SELECT * FROM change_score WHERE change_id = ?",
                                                             (cs[0]["id"],))}
        entries.append((show_order(rows, n), cs, rows))
    entries.sort(key=lambda e: e[0])
    return [(cs, rows) for _, cs, rows in entries]


def heading(cs: list[dict]) -> tuple[str, str]:
    """(what changed, by whom) for one entry of Your changes: `CLAUDE.md line added "..."`, `Parkho fix <key>`."""
    c = cs[0]
    detail = json.loads(c["detail"] or "{}")
    name = f"\"{detail['text']}\"" if detail.get("text") else c["name"]
    if c["kind"] in ("model", "claude_code_version") and detail.get("before"):
        name = f"{detail['before']} → {c['name']}"
    kind = KIND_WORDS.get(c["kind"], c["kind"].replace("_", " "))
    head = f"{len(cs)} {kind}s {c['action']}" if len(cs) > 1 else f"{kind} {c['action']} {name}"
    by = f"Parkho fix {c['opportunity_key']}" if c["opportunity_key"] else {"you": "you", "outside": "outside"}.get(
        c["source"], c["source"])
    return head, by


def show_order(rows: dict[str, dict], n: int) -> tuple:
    """Where a change goes in Your changes: Hurts, Helps (most step-ins spared first, then cost, then time), Measuring,
    No effect, Matching changed, then broad ones (numbers only), then those not scored yet; newest first within."""
    if not rows:
        return (7, 0, n)
    any_row = next(iter(rows.values()))
    if any_row["broad"]:
        return (6, 0, n)
    rank = CHANGE_VERDICTS.index(any_row["verdict"]) if any_row["verdict"] in CHANGE_VERDICTS else 5
    benefit = (0.0, 0.0, 0.0)
    if any_row["verdict"] == HELPS:
        benefit = tuple(-((rows.get(m) or {}).get("effect") or 0) * max(1, any_row["recent_after"])
                        for m in ("step_ins", "dollars" if "dollars" in rows else "cost", "time"))
    return (rank, tuple(-b for b in benefit), n)


def per_run(rows: dict[str, dict], cost_unit: str) -> str | None:
    """The effect per run in the three units: "per run: 1.5 fewer step-ins · $0.02 less at API prices · 1 min less of
    Claude's time". None when there is no effect to show."""
    def eff(m):
        return (rows.get(m) or {}).get("effect")
    parts = []
    s = eff("step_ins")
    if s:
        parts.append(f"{units.fmt_step_ins(abs(s))} {'fewer' if s < 0 else 'more'}")
    d, t = eff("dollars"), eff("cost")
    if d and cost_unit != "tokens":
        parts.append(f"{units.fmt_dollars(abs(d)).removesuffix(' at API prices')} {'less' if d < 0 else 'more'} "
                     "at API prices")
    elif t:
        parts.append(f"{units.fmt_tokens(abs(t))} {'fewer' if t < 0 else 'more'}")
    sec = eff("time")
    if sec and abs(sec) >= 1:
        parts.append(units.fmt_time(abs(sec)).replace(" of Claude's time", f" {'less' if sec < 0 else 'more'} of "
                                                                          "Claude's time"))
    return "per run: " + " · ".join(parts) if parts else None


def entry_lines(rows: dict[str, dict], scope: str, cost_unit: str = "dollars") -> list[str]:
    """A change's lines under its heading in Your changes. Broad results show numbers only, never a verdict word."""
    any_row = next(iter(rows.values()))
    nb, na, verdict = any_row["n_before"], any_row["n_after"], any_row["verdict"]
    out = []
    if any_row["broad"]:
        where = scope if scope != "global" else "every repository"
        out.append(f"measured on every run in {where} ({nb} before, {na} after): numbers only, no verdict, since "
                   "most of those runs have nothing to do with the change")
    else:
        how = "runs like the change" if any_row["method"] == INFERRED else "runs like the fix's"
        head = f"{verdict} ({nb} before, {na} after, on {how})"
        if verdict == MEASURING and any_row["runs_left"] is not None:
            n = any_row["runs_left"]
            days = any_row["days_left"]
            head += f" · about {n} more run{'' if n == 1 else 's'}" + \
                (f", around {max(1, round(days))} day{'' if round(days) <= 1 else 's'}" if days is not None else "")
        elif verdict == MEASURING:
            head += " · no verdict in sight at this spread"
        out.append(head)
        if verdict in (HELPS, HURTS):
            line = per_run(rows, cost_unit)
            if line:
                out.append(line)
        step = rows.get("step_ins") or {}
        if step.get("predicted") is not None and step.get("actual") is not None:
            out.append(f"predicted {num(round(step['predicted']))} fewer step-ins a month, so far {num(round(step['actual']))}")
    if any_row["note"]:
        out.append(f"note: {any_row['note']}")
    for m, r in sorted(rows.items(), key=lambda kv: (kv[1]["role"] != "primary", kv[1]["role"] != "guard")):
        if r["role"] in ("primary", "guard") and r["before"] is not None:
            label = "guard" if r["role"] == "guard" else "measure"
            out.append(f"{label:<8} {numbers(m, r, nb, na)}")
    return out


def tested_without(conn, opportunity_key: str | None) -> str | None:
    """The newest test of an applied fix without it (#19, lab.py ablate), in words, for Your changes beside the live
    verdict, which it never changes: "tested without it on 2026-12-20: Removing it brings the problem back in 3 of 3
    tries."."""
    if not opportunity_key:
        return None
    t = conn.execute("SELECT started, details FROM test_run WHERE kind = 'ablate' AND opportunity_key = ? "
                     "AND result NOT IN ('running', 'error') ORDER BY started DESC LIMIT 1", (opportunity_key,)).fetchone()
    said = json.loads(t["details"] or "{}").get("without_it") if t else None
    if said:
        return f"tested without it on {str(t['started'])[:10]}: {said} (the live verdict stands)"
    if ablate_due(conn, opportunity_key) and not ablatable(conn, opportunity_key):
        return ("not tested without it: Parkho replays a fix without it only when it knows the fix's exact text (a "
                "fix applied with /parkho:apply, or CLAUDE.md lines it can read back whole)")
    return None


ABLATE_AFTER = timedelta(days=14)   # an applied fix still Measuring this long after it was applied (#19)
ABLATE_RUNS_LEFT = 5                # ... with more runs than this left (or none in sight)


def ablate_due(conn, opportunity_key: str, now=None) -> bool:
    """Whether a fix you applied is due a test without it (#19): still Measuring 14 days after it was applied, on runs
    like it, with more than 5 runs left or none in sight."""
    from datetime import datetime, timezone
    r = conn.execute("SELECT min(c.ts) AS ts FROM setup_change c JOIN change_score s ON s.change_id = c.id AND "
                     "s.measure = 'step_ins' WHERE c.source = 'parkho_fix' AND c.opportunity_key = ? AND s.broad = 0 "
                     "AND s.verdict = ? AND (s.runs_left IS NULL OR s.runs_left > ?)",
                     (opportunity_key, MEASURING, ABLATE_RUNS_LEFT)).fetchone()
    when = parse_ts(r["ts"]) if r and r["ts"] else None
    return bool(when) and (now or datetime.now(timezone.utc)) - when >= ABLATE_AFTER


def ablatable(conn, opportunity_key: str) -> dict | None:
    """The fix a test without it removes and places again: the applied draft's CLAUDE.md line or skill (/parkho:apply),
    else CLAUDE.md lines applied with /parkho:apply-fix whose exact text the store has (setup_changes.exact_claude_md).
    None when Parkho does not know it exactly."""
    draft = conn.execute("SELECT * FROM fix_draft WHERE opportunity_key = ? AND applied_ts IS NOT NULL "
                         "ORDER BY version DESC LIMIT 1", (opportunity_key,)).fetchone()
    if draft is not None and draft["fix"]:
        fix = json.loads(draft["fix"])
        if fix.get("fix_type") in ("claude_md", "use_what_you_have"):
            return {"claude_md": fix["text"]}
        if fix.get("fix_type") in ("skill", "skill_edit"):
            name = Path(draft["target"] or fix["target"]).parent.name
            return {"skill": {"name": name, "text": fix["text"]}} if name else None
        return None
    import setup_changes
    text = setup_changes.exact_claude_md(conn, opportunity_key)
    return {"claude_md": text} if text else None


def track_record(conn) -> str | None:
    """"Parkho's forecasts: within 20% for 4 of 5 fixes", over fixes with a forecast and a verdict."""
    rows = conn.execute("SELECT predicted, actual FROM change_score WHERE measure = 'step_ins' AND predicted IS NOT NULL "
                        "AND actual IS NOT NULL AND verdict IN (?, ?, ?) AND broad = 0",
                        (HELPS, HURTS, NO_EFFECT)).fetchall()
    if not rows:
        return None
    close = sum(1 for p, a in rows if abs(a - p) <= 0.2 * abs(p) if p) + sum(1 for p, a in rows if not p and not a)
    return f"Parkho's forecasts: within 20% for {close} of {len(rows)} fix{'' if len(rows) == 1 else 'es'}"


def _proposals(found: list[tuple[dict, dict]], changes: list[dict], by_key: dict) -> list[dict]:
    """One Archive (No effect) or Roll back (Hurts) row per fix, from its first change; never for broad results,
    for an Archive or Roll back itself, or for a fix already taken out."""
    import opportunities
    b = opportunities.Builder(by_key)
    done = set()
    for c, res in found:
        key = c["opportunity_key"]
        if key in done or c["kind"] in ("archive", "rollback") or res["verdict"] not in (NO_EFFECT, HURTS):
            continue
        if any(x["kind"] == c["kind"] and x["name"] == c["name"] and x["action"] == "removed" and x["ts"] > c["ts"]
               for x in changes):
            continue
        done.add(key)
        m = res["decided_by"]
        said = numbers(m, res["rows"][m], res["n_before"], res["n_after"])
        if res["verdict"] == NO_EFFECT:
            fix_type, signal = "archive", "no_effect"
            summary = f"Your fix {key} ({what(c)}) made no difference: {said}"
            fix = f"an Archive of the fix ({what(c)}): take it out and keep a copy (restorable)"
        else:
            fix_type, signal = "rollback", "hurts"
            summary = f"Your fix {key} ({what(c)}) made things worse: {said}"
            fix = f"a Roll back of the fix ({what(c)}): undo it and keep a copy (restorable)"
        row_key = b.add(fix_type, signal, f"score:{key}", summary, res["after_keys"], [])
        if row_key:
            b.rows[row_key]["fix"] = fix
    return list(b.rows.values())


# ---------------------------------------------------------------- the receipt




def receipt(conn) -> str | None:
    """"Your fixes spared you 40 step-ins this month, about $12.30 at API prices and 2 hours of Claude's time",
    from the last rollup's numbers (_saved), net of the fixes' own cost. None when nothing was saved."""
    row = conn.execute("SELECT value FROM meta WHERE key = 'receipt'").fetchone()
    n = json.loads(row[0]) if row and row[0] else {}
    return units.spared(n.get("step_ins", 0), n.get("dollars"), n.get("tokens"), n.get("seconds", 0),
                        units.cost_unit(conn))
