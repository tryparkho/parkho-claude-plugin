"""The three units Parkho shows, in this order: step-ins, then cost at API prices, then Claude's time.

  step-ins       the times you had to act in a run: asked again, said no to a call, interrupted, ran a command
                 yourself, approved a permission prompt (STEP_IN_PARTS). The headline.
  cost           dollars at API prices, from each API request's tokens split four ways (input, cache write,
                 cache read, output) and prices.json. On a plan it is the API equivalent, not a bill. A model not
                 in prices.json, fast mode, or other pricing the table does not hold is shown in tokens, never
                 priced by guess.
  Claude's time  active seconds (gaps over turns.IDLE_GAP_S not counted). Always "Claude's time", never "your time".

A fix's own cost: a CLAUDE.md line, or a skill's listing (its name and description), is loaded into every session in
its scope: its tokens x sessions x the cache-read price, plus one cache write per session. Gains are shown net of it.

Pure functions, standard library only: the rollup, the scorecard and the cards (#15, #17) all use them.
"""
from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

PRICES_FILE = Path(__file__).resolve().parent / "prices.json"
KINDS = ("input", "cache_write_5m", "cache_write_1h", "cache_read", "output")
COST_UNITS = ("dollars", "tokens")
STEP_IN_PARTS = ("asked_again", "rejected_by_you", "interrupts", "own_commands", "approved_by_you")
# Claude asking you something (a question, a plan to approve) is its own tool, not a permission prompt
ASKS_YOU = frozenset({"AskUserQuestion", "ExitPlanMode", "EnterPlanMode"})
# Each opportunity names its step-in in its own words; anything else is "stepping in"
STEP_IN_WORDS = {
    "recurring_error": "stepping in to fix it",
    "blocked_repeatedly": "approving the same call",
    "you_approved": "approving the same call",
    "repeated_instruction": "retyping the same instruction",
    "same_commands": "running them yourself",
    "after_edit": "running them yourself",
}
CHARS_PER_TOKEN = 4  # an estimate for English text and code; no tokenizer in the standard library


# ---------------------------------------------------------------- step-ins


def step_ins(run: dict) -> int:
    """The step-ins in one run (a run row, or any dict with STEP_IN_PARTS; missing parts count 0)."""
    return sum(int(run.get(p) or 0) for p in STEP_IN_PARTS)


def step_in_words(signal: str | None) -> str:
    """The step-in an opportunity spares you, in its own words: "approving the same call"."""
    return STEP_IN_WORDS.get(signal or "", "stepping in")


def approved_by_you(event: dict) -> bool:
    """A tool call you let through at a permission prompt (Claude Code's permissionDecision source user_*)."""
    return (event.get("kind") == "tool_call" and str(event.get("decided_by") or "").startswith("user")
            and event.get("status") not in ("rejected_by_you", "pending") and event.get("tool") not in ASKS_YOU)


# ---------------------------------------------------------------- tokens and prices


def split_of(usage: dict) -> dict[str, int]:
    """An API response's usage block as KINDS. Without Claude Code's cache_creation detail, a cache write is
    taken as a 5-minute one."""
    def n(d, k):
        v = (d or {}).get(k)
        return v if isinstance(v, int) else 0
    writes = n(usage, "cache_creation_input_tokens")
    detail = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), dict) else None
    one_hour = min(n(detail, "ephemeral_1h_input_tokens"), writes)
    return {"input": n(usage, "input_tokens"), "cache_write_5m": writes - one_hour, "cache_write_1h": one_hour,
            "cache_read": n(usage, "cache_read_input_tokens"), "output": n(usage, "output_tokens")}


def mode_of(usage: dict) -> str | None:
    """None for standard pricing; otherwise what makes the request's price differ from prices.json ("fast",
    "geo us"), so it is shown in tokens."""
    parts = []
    if usage.get("speed") not in (None, "", "standard"):
        parts.append(str(usage["speed"]))
    if usage.get("inference_geo") not in (None, "", "global", "not_available"):
        parts.append(f"geo {usage['inference_geo']}")
    return " ".join(parts) or None


@lru_cache(maxsize=4)
def _load(path: str) -> dict:
    return json.loads(Path(path).read_text())


def load_prices(path: Path | None = None) -> dict:
    """prices.json: {"date", "source", "models": {model id: {kind: dollars per million tokens}}}."""
    return _load(str(path or PRICES_FILE))


def model_key(model: str | None) -> str | None:
    """A model id as prices.json keys it: provider prefix, date suffix, "@version" and "[1m]" taken off."""
    if not model or model.startswith("<"):
        return None
    m = model.lower()
    m = m[m.find("claude-"):] if "claude-" in m else m
    m = re.sub(r"\[.*?\]$", "", m).split("@")[0]
    m = re.sub(r"-v\d+(:\d+)?$", "", m)
    return re.sub(r"-\d{8}$", "", m)


def prices_for(model: str | None, prompt_tokens: int = 0, prices: dict | None = None) -> dict | None:
    """Dollars per million tokens of each kind for a model (the long-prompt row when the prompt is over its
    threshold), or None when prices.json does not list it."""
    row = (prices or load_prices())["models"].get(model_key(model) or "")
    if not row:
        return None
    long = row.get("long_prompt")
    if long and prompt_tokens > long["over"]:
        return {k: long[k] for k in KINDS}
    return {k: row[k] for k in KINDS}


def request_cost(model: str | None, split: dict, mode: str | None = None, prices: dict | None = None) -> float | None:
    """One API request's dollars at API prices; None when its model or pricing mode is not in prices.json."""
    if mode:
        return None
    prompt = sum(split.get(k) or 0 for k in KINDS if k != "output")
    p = prices_for(model, prompt, prices)
    if p is None:
        return None
    return sum((split.get(k) or 0) * p[k] for k in KINDS) / 1_000_000


def tally(requests, prices: dict | None = None) -> dict:
    """Totals over (model, split, mode) requests: dollars of the priced ones, all tokens, the tokens no price
    covers, whether every request was priced, and the split summed."""
    out = {"dollars": 0.0, "tokens": 0, "unpriced_tokens": 0, "priced": True, "split": dict.fromkeys(KINDS, 0)}
    for model, split, mode in requests:
        n = sum(split.get(k) or 0 for k in KINDS)
        for k in KINDS:
            out["split"][k] += split.get(k) or 0
        out["tokens"] += n
        if not n:
            continue
        cost = request_cost(model, split, mode, prices)
        if cost is None:
            out["unpriced_tokens"] += n
            out["priced"] = False
        else:
            out["dollars"] += cost
    return out


def run_cost(row: dict) -> float | None:
    """A run row's dollars at API prices, or None when some of its tokens have no price (show tokens then)."""
    return row.get("cost_usd") if not row.get("unpriced_tokens") else None


# ---------------------------------------------------------------- a fix's own cost


def text_tokens(text: str | int) -> int:
    """An estimate of the tokens in a text (or a count of characters)."""
    chars = text if isinstance(text, int) else len(text)
    return -(-chars // CHARS_PER_TOKEN) if chars > 0 else 0


def fix_own_cost(tokens: int, sessions: int, model: str | None, write: str = "5m",
                 prices: dict | None = None) -> dict:
    """What a fix loaded into every session of its scope costs over `sessions` sessions: its tokens read from
    the cache each session plus one cache write (`write`: "5m" or "1h") per session. Dollars None for a model with
    no price."""
    total = tokens * sessions
    p = prices_for(model, 0, prices)
    dollars = None if p is None else total * (p["cache_read"] + p[f"cache_write_{write}"]) / 1_000_000
    return {"tokens": total, "dollars": dollars}


def net_gain(gain: dict, own: dict) -> dict:
    """A gain ({step_ins, dollars, tokens, seconds}) less a fix's own cost ({tokens, dollars}). Dollars None when
    either side has none."""
    out = dict(gain)
    out["tokens"] = (gain.get("tokens") or 0) - (own.get("tokens") or 0)
    out["dollars"] = None if gain.get("dollars") is None or own.get("dollars") is None \
        else round(gain["dollars"] - own["dollars"], 6)
    return out


# ---------------------------------------------------------------- words


def _num(x: float) -> str:
    return str(int(x)) if float(x).is_integer() else f"{x:.1f}".rstrip("0").rstrip(".")


def fmt_step_ins(n: float) -> str:
    return f"{_num(n)} step-in{'' if n == 1 else 's'}"


def fmt_dollars(d: float) -> str:
    sign, d = ("-" if d < 0 else ""), abs(d)
    if d >= 100:
        text = f"{d:,.0f}"
    elif d >= 0.01 or d == 0:
        text = f"{d:.2f}" if d else "0"
    else:
        text = f"{d:.1g}"
    return f"{sign}${text} at API prices"


def fmt_tokens(n: float) -> str:
    sign, n = ("-" if n < 0 else ""), abs(n)
    if n >= 1_000_000:
        text = f"{_num(round(n / 1_000_000, 1))}M"
    elif n >= 1000:
        text = f"{_num(round(n / 1000))}k"
    else:
        text = _num(round(n))
    return f"{sign}{text} tokens"


def fmt_time(seconds: float) -> str:
    minutes = seconds / 60
    if minutes >= 90:
        hours = round(minutes / 60, 1)
        return f"{_num(hours)} hour{'' if hours == 1 else 's'} of Claude's time"
    return f"{max(1, round(minutes)) if seconds > 0 else 0} min of Claude's time"


def fmt_cost(dollars: float | None, tokens: float | None = None, cost_unit: str = "dollars") -> str | None:
    """Cost in the unit you chose: dollars at API prices when known, else tokens; None when neither is known."""
    if dollars is not None and cost_unit != "tokens":
        return fmt_dollars(dollars)
    return fmt_tokens(tokens) if tokens is not None else None


def fmt(step_ins_n: float, dollars: float | None, seconds: float, tokens: float | None = None,
        cost_unit: str = "dollars") -> str:
    """ "12 step-ins · $3.40 at API prices · 25 min of Claude's time": step-ins, then cost, then Claude's time."""
    parts = [fmt_step_ins(step_ins_n), fmt_cost(dollars, tokens, cost_unit), fmt_time(seconds)]
    return " · ".join(p for p in parts if p)


def spared(step_ins_n: float, dollars: float | None, tokens: float | None, seconds: float,
           cost_unit: str = "dollars") -> str | None:
    """The receipt sentence for gains already net of the fixes' own cost: "Your fixes spared you 40 step-ins this
    month, about $12.30 at API prices and 2 hours of Claude's time". Only gains above 0 are named; cost in tokens
    when there is no price or you chose tokens. None when nothing was saved."""
    n = round(step_ins_n or 0)
    if cost_unit != "tokens" and dollars is not None:
        cost = fmt_dollars(dollars) if dollars >= 0.005 else None
    else:
        cost = fmt_tokens(tokens) if tokens and tokens >= 1 else None
    rest = [p for p in (cost, fmt_time(seconds) if seconds and seconds >= 30 else None) if p]
    about = f"about {' and '.join(rest)}" if rest else ""
    if n >= 1:
        return f"Your fixes spared you {fmt_step_ins(n)} this month" + (f", {about}" if about else "")
    return f"Your fixes saved {about} this month" if about else None


def cost_unit(conn) -> str:
    """The cost_unit setting: dollars (the default) or tokens."""
    try:
        row = conn.execute("SELECT value FROM setting WHERE key = 'cost_unit'").fetchone()
    except Exception:
        return "dollars"
    return row[0] if row and row[0] in COST_UNITS else "dollars"
