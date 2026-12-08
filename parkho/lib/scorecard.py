"""The live scorecard (Eval 2): does each change to your setup improve your real runs?

At every rollup, each setup_change row (setup_changes.py) is scored into change_score:

  matching runs   a fix applied through apply-fix: the runs its opportunity's matcher finds (opportunities.MATCHERS),
                  before = the row's own runs plus earlier matches, after = matches since the change.
                  Any other change (yours, a new model or Claude Code version), or a fix whose signal has no matcher:
                  every run in the change's scope, labelled broad.
  one model       when the runs compared were on more than one model, only the runs on the model with the most runs
                  on both sides are compared, and the note says so (a model change itself is not filtered).
  measures        done right (the last check passed; runs with no check left out), your corrections, step-ins,
                  struggle, time, tokens, and cost at API prices when every run compared has a price (units.py),
                  plus the primary measure of the fix's signal (PRIMARY). Done right and cost are guards: cost in
                  dollars when priced, else in tokens.
  statistics      the difference in medians (in the share, for done right), after - before, with a 90% bootstrap
                  interval from 2,000 resamples of a random.Random seeded by the change, so reruns give the same
                  numbers. Each resample's median is drawn straight from its order statistic (the same distribution
                  as resampling every run and taking the median), so 2,000 resamples cost milliseconds.
  verdict         Not enough runs yet below 5 runs before or after. Hurts: a primary or a guard got worse, its
                  interval excluding 0. Helps: a primary improved, its interval excluding 0. No effect: 15+ runs after
                  and every primary's interval within ±10% of its before value. Otherwise Not enough runs yet.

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

import units
from turns import parse_ts

HELPS, NOT_ENOUGH, NO_EFFECT, HURTS = "Helps", "Not enough runs yet", "No effect", "Hurts"
VERDICTS = (HELPS, NOT_ENOUGH, NO_EFFECT, HURTS)
MIN_RUNS = 5            # matching runs before and after, each, before any verdict
NO_EFFECT_RUNS = 15     # runs after before "No effect" can be said
NO_EFFECT_BAND = 0.10   # the interval sits within ±10% of the before value
RESAMPLES = 2000
LEVEL = 0.90
RECEIPT_DAYS = 30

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


def score(conn, runs: list[dict], steps: dict[str, list[dict]], commands: dict[int, str], errors: dict[int, str],
          stamp: str) -> list[dict]:
    """Scores every setup change into change_score (call inside the rollup, after setup_changes.record). Returns the
    Archive and Roll back opportunity rows for fixes with No effect or that Hurt."""
    import opportunities
    models, tokens = run_models_and_tokens(conn)
    by_key = {}
    for r in runs:
        r = dict(r, _model=models.get(r["run_key"]), _tokens=tokens.get(r["run_key"], 0), _t=parse_ts(r["start_ts"]))
        if r["_t"]:
            by_key[r["run_key"]] = r
    ordered = sorted(by_key.values(), key=lambda r: r["_t"])
    now = parse_ts(stamp)
    recent = now - timedelta(days=RECEIPT_DAYS) if now else None
    cache: dict = {}
    found: list[tuple[dict, dict]] = []  # (change, its result) for fixes, for the Archive and Roll back rows
    changes = [dict(c) for c in conn.execute("SELECT * FROM setup_change ORDER BY ts, id")]
    for c in changes:
        t0 = parse_ts(c["ts"])
        if not t0:
            continue
        detail = json.loads(c["detail"] or "{}")
        opp = detail.get("opportunity") if c["source"] == "parkho_fix" else None
        ctx = opportunities.match_context(opp["signal"], opp["subject"], opp.get("repo"), opp.get("run_keys") or [],
                                          by_key, steps, commands, errors) if opp else None
        broad = ctx is None
        if broad:
            key = (c["scope"], c["ts"], c["kind"] == "model")
            if key not in cache:
                scoped = [r for r in ordered if _in_scope(r, c["scope"])]
                after = [r for r in scoped if r["_t"] >= t0 or _started_with(r, c, t0)]
                before = [r for r in scoped if r["_t"] < t0 and not _started_with(r, c, t0)]
                cache[key] = _score_runs(before, after, GENERAL, (), "|".join(map(str, key)),
                                         c["kind"] != "model", None, steps, recent)
            result = cache[key]
        else:
            match = opportunities.MATCHERS[opp["signal"]]
            own = set(opp.get("run_keys") or [])
            hits = [r for r in ordered if match(r, steps.get(r["run_key"], []), ctx)
                    or (r["run_key"] in own and r["_t"] < t0) or _used_fix(r, c)]
            before = [r for r in hits if r["_t"] < t0]
            after = [r for r in hits if r["_t"] >= t0]
            prim = primaries(opp["signal"])
            result = _score_runs(before, after, prim, tuple(g for g in GUARDS if g not in prim), c["id"],
                                 c["kind"] != "model", ctx, steps, recent)
            found.append((c, result))
        for m, row in result["rows"].items():
            conn.execute("INSERT INTO change_score (change_id, measure, role, n_before, n_after, before, after, low, high, "
                         "verdict, broad, model, note, recent_after, computed_ts) VALUES "
                         "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                         (c["id"], m, row["role"], result["n_before"], result["n_after"], row["before"], row["after"],
                          row["low"], row["high"], result["verdict"], int(broad), result["model"], result["note"],
                          len(result["recent_keys"]), stamp))
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('receipt', ?)", (json.dumps(_saved(found, ordered, conn, recent)),))
    return _proposals(found, changes, by_key)


def _started_with(run: dict, change: dict, t0) -> bool:
    """A new model's time is its first API request, seconds after the run that made it started: that run is after."""
    return change["kind"] == "model" and run["_model"] == change["name"] and t0 - run["_t"] <= timedelta(hours=1)


def _used_fix(run: dict, change: dict) -> bool:
    """A run that started with the fix itself (the slash command or skill it added) is one it should affect."""
    return change["kind"] in ("skill", "command") and (run["entry_skill"] == change["name"]
                                                       or change["name"] in json.loads(run["skills"] or "[]"))


def _score_runs(before, after, prim, guards, seed_key, one_model, ctx, steps, recent) -> dict:
    model, note = None, None
    if one_model:
        before, after, model, note = _one_model(before, after)
    priced = bool(before or after) and all(units.run_cost(r) is not None for r in before + after)
    if priced:
        guards = tuple("dollars" if g == "cost" else g for g in guards)
        prim = tuple(prim) + (("dollars",) if "cost" in prim else ())  # broad: every measure is a primary
    measures = list(dict.fromkeys(tuple(prim) + tuple(guards) + GENERAL + (("dollars",) if priced else ())))
    results, rows = {}, {}
    for m in measures:
        vb = [v for r in before if (v := run_value(m, r, steps.get(r["run_key"], []), ctx)) is not None]
        va = [v for r in after if (v := run_value(m, r, steps.get(r["run_key"], []), ctx)) is not None]
        enough = len(before) >= MIN_RUNS and len(after) >= MIN_RUNS
        b, a, low, high = compare(vb, va, MEASURES[m][1], _seed(f"{seed_key}\0{m}")) if enough else \
            (median(vb) if vb and MEASURES[m][1] == "median" else (sum(vb) / len(vb) if vb else None),
             median(va) if va and MEASURES[m][1] == "median" else (sum(va) / len(va) if va else None), None, None)
        results[m] = (b, a, low, high)
        places = 6 if m == "dollars" else 4  # a run costs fractions of a cent
        rows[m] = {"role": "primary" if m in prim else "guard" if m in guards else "measure",
                   "before": None if b is None else round(b, places), "after": None if a is None else round(a, places),
                   "low": low, "high": high}
    v, decided = verdict(len(before), len(after), results, tuple(prim), tuple(guards))
    return {"rows": rows, "verdict": v, "decided_by": decided, "n_before": len(before), "n_after": len(after),
            "model": model, "note": note, "after_keys": [r["run_key"] for r in after],
            "recent_keys": [r["run_key"] for r in after if recent and r["_t"] >= recent]}


def _gain(row: dict | None, runs: int) -> float | None:
    if not row or row["before"] is None or row["after"] is None:
        return None
    return (row["before"] - row["after"]) * runs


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
    interval = f"; 90% interval {f(row['low'])} to {f(row['high'])}" if row["low"] is not None else ""
    return f"{MEASURES[measure][0]} {f(row['before'])} before, {f(row['after'])} after ({n_before} before, {n_after} after{interval})"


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
