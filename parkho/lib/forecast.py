"""What fixing an opportunity would gain you in a month (#15), net of the fix's own cost (#14 units).

For each qualifying opportunity:
  runs a month     its runs in the last 4 weeks, scaled to 30 days, with Garwood's exact 90% Poisson range;
  cost per run     step-ins, dollars at API prices (tokens when a run has no price) and Claude's time: the mean of
                   its runs less the mean of your similar runs without the problem (the same repository, else all
                   your other runs); never below 0;
  chance it works  from the paired test of its fix when there is one (paired_evidence: #16 supplies these in the
                   background; a test run through apply-fix counts too); else from how your past fixes of the same
                   fix type scored on the scorecard, shrunk towards an even chance: (helps + 1) / (scored + 2);
  own cost         a drafted CLAUDE.md line or skill listing loaded into every session of its scope (units.py); before
                   there is a draft, the fix type's usual size (TYPICAL_CHARS), so every gain shown is net of it.

The gain is runs a month x cost per run x chance, less the own cost. Its low, middle and high are the 10th, 50th and
90th percentiles of SIMULATIONS draws (the rate from its Gamma posterior, the per-run cost by bootstrap), with a fixed
seed, so the same store gives the same numbers. Stored in the derived table fix_forecast. Standard library only.
"""
from __future__ import annotations

import json
import math
import random
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import units

WINDOW_DAYS = 28        # the rate is read from the last 4 weeks
MONTH_DAYS = 30
SIMULATIONS = 2000
SEED = 15
LEVEL = 0.90
PERCENTILES = (("low", 0.10), ("mid", 0.50), ("high", 0.90))
SCORED = ("Helps", "No effect", "Hurts")  # scorecard verdicts that say something (not "Not enough runs yet")
OWN_COST_TYPES = {"claude_md": "text", "use_what_you_have": "text", "skill": "listing", "slash_command": "listing",
                  "subagent": "listing"}
# A fix not drafted yet: its usual size in characters (a one- or two-sentence CLAUDE.md line; a skill's name and
# description), so its forecast is net of an own cost before the draft gives the exact one
TYPICAL_CHARS = {"text": 200, "listing": 250}


def _ts(value) -> datetime | None:
    if not value:
        return None
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------- pieces


def _poisson_cdf(k: int, mu: float) -> float:
    term = total = math.exp(-mu)
    for i in range(1, k + 1):
        term *= mu / i
        total += term
    return total


def _solve(f, lo: float, hi: float) -> float:
    for _ in range(100):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if f(mid) > 0 else (lo, mid)
    return (lo + hi) / 2


def runs_a_month(k: int, days: float = WINDOW_DAYS) -> tuple[float, float, float]:
    """k runs in `days` as a monthly rate, with the exact (Garwood) 90% Poisson range."""
    a = (1 - LEVEL) / 2
    scale = MONTH_DAYS / days
    low = 0.0 if k == 0 else _solve(lambda mu: _poisson_cdf(k - 1, mu) - (1 - a), 0, k + 50)
    high = _solve(lambda mu: _poisson_cdf(k, mu) - a, 0, k * 3 + 50)
    return k * scale, low * scale, high * scale


def chance_from(helps: int, scored: int) -> float:
    """The chance a fix works from helps of scored, shrunk towards an even chance when there are few."""
    return (helps + 1) / (scored + 2)


def _tokens(r: dict) -> int:
    return sum(int(r.get(c) or 0) for c in ("tokens_input", "tokens_cache_write", "tokens_cache_read", "tokens_output"))


def _measures(r: dict) -> dict:
    return {"step_ins": float(units.step_ins(r) if "step_ins" not in r else r["step_ins"] or 0),
            "dollars": units.run_cost(r), "tokens": float(_tokens(r)), "seconds": float(r.get("active_s") or 0)}


def _mean(xs: list[float]) -> float:
    return sum(xs) / len(xs) if xs else 0.0


def _pct(xs: list[float], q: float) -> float:
    s = sorted(xs)
    return s[min(len(s) - 1, max(0, int(round(q * (len(s) - 1)))))]


def estimate(affected: list[dict], similar: list[dict], now: datetime, helps: int, scored: int,
             own: dict | None = None, tested: dict | None = None, window_days: int = WINDOW_DAYS) -> dict:
    """The forecast for one opportunity from its runs (`affected`) and your similar runs without it. `own`: the
    fix's own cost a month ({tokens, dollars}); `tested`: {helped, cases, test_id} from a paired test."""
    since = now - timedelta(days=window_days)
    k = sum(1 for r in affected if (_ts(r.get("start_ts")) or since) > since)
    rate, low, high = runs_a_month(k, window_days)
    a = [_measures(r) for r in affected]
    s = [_measures(r) for r in similar]
    priced = all(m["dollars"] is not None for m in a)
    names = ("step_ins", "tokens", "seconds") + (("dollars",) if priced else ())
    vals = {n: ([m[n] for m in a], [m[n] for m in s if m[n] is not None]) for n in names}
    per_run = {n: max(0.0, _mean(x) - _mean(y)) for n, (x, y) in vals.items()}
    if tested:
        chance, basis, n_basis = chance_from(tested["helped"], tested["cases"]), "paired test", tested["cases"]
    elif scored:
        chance, basis, n_basis = chance_from(helps, scored), "past fixes", scored
    else:
        chance, basis, n_basis = 0.5, "even chance", 0
    rng = random.Random(SEED)
    draws: dict[str, list[float]] = {n: [] for n in names}
    for _ in range(SIMULATIONS):
        lam = rng.gammavariate(k + 0.5, 1.0) * MONTH_DAYS / window_days  # Jeffreys posterior of the rate
        for n, (x, y) in vals.items():
            bx = _mean([x[rng.randrange(len(x))] for _ in x]) if x else 0.0
            by = _mean([y[rng.randrange(len(y))] for _ in y]) if y else 0.0
            draws[n].append(lam * max(0.0, bx - by) * chance)
    own = own or {"tokens": 0, "dollars": 0.0}
    out = {"runs_month": round(rate, 3), "runs_low": round(low, 3), "runs_high": round(high, 3),
           "step_ins_run": round(per_run["step_ins"], 3), "dollars_run": round(per_run["dollars"], 6) if priced else None,
           "tokens_run": round(per_run["tokens"], 1), "seconds_run": round(per_run["seconds"], 1),
           "chance": round(chance, 4), "chance_basis": basis, "chance_n": n_basis,
           "own_tokens_month": int(own.get("tokens") or 0), "own_dollars_month": own.get("dollars"),
           "test_id": (tested or {}).get("test_id")}
    for p, q in PERCENTILES:
        out[f"step_ins_{p}"] = round(_pct(draws["step_ins"], q), 2)
        out[f"seconds_{p}"] = round(_pct(draws["seconds"], q), 1)
        out[f"tokens_{p}"] = round(_pct(draws["tokens"], q), 1) - out["own_tokens_month"]
        out[f"dollars_{p}"] = None if not priced or own.get("dollars") is None else \
            round(_pct(draws["dollars"], q) - own["dollars"], 6)
    return out


# ---------------------------------------------------------------- the seam for tests (#16)


def paired_evidence(conn, opportunity_key: str) -> dict | None:
    """The newest finished paired test of this opportunity's fix: {helped, cases, test_id, text}, or None (not tested
    yet). helped counts the cases where the deciding measure was better with the fix."""
    try:
        t = conn.execute("SELECT * FROM test_run WHERE kind = 'paired' AND opportunity_key = ? "
                         "AND result NOT IN ('running', 'error') ORDER BY started DESC LIMIT 1",
                         (opportunity_key,)).fetchone()
    except Exception:  # noqa: BLE001 (an older store)
        return None
    if not t:
        return None
    d = json.loads(t["details"] or "{}")
    cases = d.get("results") or []
    name = (d.get("verdict") or {}).get("deciding")
    if not cases or not name:
        return None
    higher = name == "check_ok"
    helped = 0
    for c in cases:
        w, wo = (c.get("with") or {}).get(name), (c.get("without") or {}).get(name)
        if w is not None and wo is not None and (float(w) > float(wo) if higher else float(w) < float(wo)):
            helped += 1
    return {"helped": helped, "cases": len(cases), "test_id": t["id"], "text": d.get("text") or "",
            "result": t["result"]}


# ---------------------------------------------------------------- from the store


def past_fixes(conn) -> dict[str, tuple[int, int]]:
    """Per fix type: (helps, scored) over your applied fixes the scorecard has a verdict for."""
    rows = conn.execute(
        "SELECT d.fix_type, cs.change_id, max(cs.verdict) verdict FROM decision d "
        "JOIN setup_change sc ON sc.opportunity_key = d.opportunity_key "
        "JOIN change_score cs ON cs.change_id = sc.id WHERE d.decision = 'applied' GROUP BY d.fix_type, cs.change_id")
    out: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for r in rows:
        if r["verdict"] in SCORED:
            out[r["fix_type"] or ""][1] += 1
            out[r["fix_type"] or ""][0] += r["verdict"] == "Helps"
    return {k: (v[0], v[1]) for k, v in out.items()}


def latest_draft(conn, opportunity_key: str):
    return conn.execute("SELECT * FROM fix_draft WHERE opportunity_key = ? ORDER BY version DESC LIMIT 1",
                        (opportunity_key,)).fetchone()


def _listing(text: str) -> str:
    """A skill's listing: its name and description from the frontmatter (the whole text when it has none)."""
    if text.startswith("---"):
        head = text.split("---", 2)[1] if text.count("---") >= 2 else ""
        return " ".join(line.split(":", 1)[1].strip() for line in head.splitlines()
                        if line.split(":", 1)[0].strip() in ("name", "description") and ":" in line)
    return text


def own_cost(conn, draft, sessions_month: float, model: str | None, write: str, fix_type: str | None = None) -> dict:
    """A fix's own cost a month: a ready draft's text (or skill listing); with no ready draft yet, an estimate from
    the opportunity's `fix_type` at its usual size (TYPICAL_CHARS), so an undrafted offer's gain is net of it too.
    0 when the fix loads nothing into sessions (a script)."""
    if draft and draft["status"] == "ready" and draft["fix"]:
        fix = json.loads(draft["fix"])
        how = OWN_COST_TYPES.get(fix.get("fix_type") or "")
        text = str(fix.get("text") or "")
        size: str | int = text if how == "text" else _listing(text)
    else:
        how = OWN_COST_TYPES.get(fix_type or "")
        size = TYPICAL_CHARS.get(how or "", 0)
    if not how:
        return {"tokens": 0, "dollars": 0.0}
    tokens = units.text_tokens(size)
    cost = units.fix_own_cost(tokens, 1, model, write)
    return {"tokens": round(cost["tokens"] * sessions_month),
            "dollars": None if cost["dollars"] is None else round(cost["dollars"] * sessions_month, 6)}


RUN_COLUMNS = ("run_key", "session_id", "repo", "start_ts", "step_ins", "cost_usd", "unpriced_tokens", "active_s",
               "tokens_input", "tokens_cache_write", "tokens_cache_read", "tokens_output")


def build(conn, stamp: str, keys: list[str] | None = None) -> int:
    """Fills fix_forecast for every qualifying opportunity (or only `keys`, replacing their rows). Returns rows."""
    now = _ts(stamp) or datetime.now(timezone.utc)
    where = "qualifies = 1" + (f" AND opportunity_key IN ({','.join('?' * len(keys))})" if keys else "")
    opps = conn.execute(f"SELECT * FROM opportunity WHERE {where}", tuple(keys or ())).fetchall()
    if keys:
        conn.execute(f"DELETE FROM fix_forecast WHERE opportunity_key IN ({','.join('?' * len(keys))})", tuple(keys))
    else:
        conn.execute("DELETE FROM fix_forecast")  # rebuilt in full: a row that no longer qualifies goes
    if not opps:
        return 0
    runs = [dict(r) for r in conn.execute(f"SELECT {', '.join(RUN_COLUMNS)} FROM run WHERE investigation = 0")]
    by_key = {r["run_key"]: r for r in runs}
    by_repo: dict[str | None, list[dict]] = defaultdict(list)
    for r in runs:
        by_repo[r["repo"]].append(r)
    since = now - timedelta(days=WINDOW_DAYS)
    sessions_in: dict[str | None, set] = defaultdict(set)
    for r in runs:
        if (_ts(r["start_ts"]) or since) > since:
            sessions_in[r["repo"]].add(r["session_id"])
            sessions_in[None].add(r["session_id"])
    model = conn.execute("SELECT model FROM event WHERE kind = 'usage' AND agent_id IS NULL AND model IS NOT NULL "
                         "AND model NOT LIKE '<%' AND copied_from IS NULL AND ts >= ? GROUP BY model "
                         "ORDER BY count(*) DESC LIMIT 1", (since.isoformat(),)).fetchone()
    model = model[0] if model else None
    import scorecard
    write = scorecard.write_kind(conn)
    past = past_fixes(conn)
    n = 0
    for o in opps:
        mine = set(json.loads(o["run_keys"] or "[]"))
        affected = [by_key[k] for k in mine if k in by_key]
        if not affected:
            continue
        repo = o["repo"] if o["scope"] != "global" else None
        pool = by_repo.get(repo, []) if repo else runs
        similar = [r for r in pool if r["run_key"] not in mine]
        if len(similar) < 3:
            similar = [r for r in runs if r["run_key"] not in mine]
        scope_sessions = len(sessions_in[repo]) * MONTH_DAYS / WINDOW_DAYS
        own = own_cost(conn, latest_draft(conn, o["opportunity_key"]), scope_sessions, model, write, o["fix_type"])
        helps, scored = past.get(o["fix_type"], (0, 0))
        tested = paired_evidence(conn, o["opportunity_key"])
        f = estimate(affected, similar, now, helps, scored, own=own, tested=tested)
        row = {"opportunity_key": o["opportunity_key"], **f, "computed_ts": stamp}
        conn.execute(f"INSERT OR REPLACE INTO fix_forecast ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                     tuple(row.values()))
        n += 1
    return n

