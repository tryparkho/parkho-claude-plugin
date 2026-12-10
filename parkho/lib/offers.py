"""Fix offers (#15): which one to show, the card's words, and the `offer` table.

One surface: at most one offer a day across the session-start offer (hooks/offer.py) and the end-of-task line
(hooks/nudge.py), never the same opportunity twice in 7 days, never a decided or snoozed one.

The card leads with step-ins, then cost at API prices, then Claude's time (units.py), and every gain is net of the fix's
own cost (forecast.py). An offer that was not tested says "Not tested yet" and its gain is a forecast from history
alone; a paired test's sentence replaces that line once there is one (forecast.paired_evidence, #16). A fix whose test
said hurts or within noise gets no card (NO_CARD); its row stays in /parkho:check-opportunities with the result.

Background tests (#16) need your consent: the weekly limit `background_tests_per_week` (the plugin's userConfig, asked
when the plugin is enabled and in /config, or /parkho:settings; default 0, off). The first time an offer could be
drafted or tested in the background but that is off, it asks once overall (consent_question, CONSENT_CHOICES): on
whichever comes first of the band's own small card (when the band can draw, band_seen; never in the session-start
line) and the /parkho:apply card; one record (ASKED_KEY, ASKED_IN_KEY and pending "asked" lines), never asked again
once asked or answered. Answers are recorded through pending/consent.jsonl (record_consent; also
`python3 offers.py consent allow|not_now`, for buttons), and the next digest or background run sets the limit from
them (import_consent). The last change wins: a new value saved in /config, or a later answer or /parkho:settings.

Hooks import this module, so it imports only the standard library, hook_io and units.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import hook_io  # noqa: E402
import units  # noqa: E402

TABLE = "offer"
MIN_SCHEMA = 19                    # the first store with fix_forecast, fix_draft, offer and trial: the hooks' floor
FIELDS = ("opportunity_key", "ts", "session_id", "surface", "ref", "answer", "answer_ts", "snooze_until")
AGAIN_AFTER = timedelta(days=7)    # the same opportunity is not offered again within this
SNOOZE = timedelta(days=7)         # Not now
IGNORED_AFTER = timedelta(days=7)
MIN_REF = 4
# Rows about Parkho's own bookkeeping, not fixes to offer
NOT_OFFERED = {"no_effect", "hurts", "model_changed", "public_update", "unused_public_skill", "help_hurts"}
NO_CARD = ("hurts", "within noise")  # a paired test said so: no card; the row stays in check-opportunities

# ---------------------------------------------------------------- consent to background tests (#16)

LIMIT_KEY = "background_tests_per_week"     # the setting, and the plugin's userConfig field of the same name
LIMIT_ENV = "CLAUDE_PLUGIN_OPTION_BACKGROUND_TESTS_PER_WEEK"  # how Claude Code passes a saved userConfig value
SEEN_KEY = "background_tests_config_seen"   # the userConfig value last taken in (so a later /config change wins)
CONSENT = "consent"                         # pending/consent.jsonl; the answer itself is kept in `setting`
CONSENT_KEY = "background_consent"          # allow | not_now
ASKED_KEY = "background_consent_asked"      # JSON list of surfaces it was asked on
ASKED_IN_KEY = "background_consent_asked_in"  # JSON {ts, surface, session_id, weekly}: the last time it was asked
OLD_LINE = "session_start"                  # the surface of the old long session-start line, which asked it inline
PROPOSED_WEEKLY = 10                        # what Allow sets: a draft and one background test a week
CONSENT_CHOICES = (("allow", "Allow"), ("not_now", "Not now"))
TESTABLE = ("claude_md", "use_what_you_have", "skill", "skill_edit")  # drafts a paired test can place in a worktree
# fix types background work drafts and /parkho:apply writes (applier.DRAFTABLE is this)
DRAFTABLE = ("claude_md", "use_what_you_have", "skill", "skill_edit", "slash_command", "subagent", "script")
MAX_LIMIT = 200


def consent_question(n: int = PROPOSED_WEEKLY) -> str:
    return f"Allow Parkho to test fixes in the background, up to {n} sessions a week? It uses your plan."


def parse_limit(value) -> int | None:
    """A weekly limit from a setting or a userConfig string ('0', '2.5'): a whole number 0..200, None if unreadable."""
    try:
        n = int(float(str(value).strip()))
    except (TypeError, ValueError):
        return None
    return max(0, min(MAX_LIMIT, n))


def _setting(conn, key: str) -> str | None:
    row = conn.execute("SELECT value FROM setting WHERE key = ?", (key,)).fetchone()
    return None if not row or row[0] is None else str(row[0])


def config_value(env=None) -> int | None:
    """The userConfig value Claude Code passed, or None when none is saved (Claude Code does not export the default)."""
    raw = (os.environ if env is None else env).get(LIMIT_ENV)
    return None if raw is None or not str(raw).strip() else parse_limit(raw)


def background_limit(conn, env=None) -> int:
    """Sessions a week background work may use; 0 (off) by default. A userConfig value Parkho has not taken in yet is
    the newest change, so it wins; otherwise the stored setting (/parkho:settings, or Allow on a card). Read-only."""
    cfg = config_value(env)
    if cfg is not None and str(cfg) != _setting(conn, SEEN_KEY):
        return cfg
    return parse_limit(_setting(conn, LIMIT_KEY)) or 0


def take_config(conn, env=None) -> int:
    """For writers (the digest, the background run): takes in a new userConfig value as the setting. Returns the limit."""
    cfg = config_value(env)
    if cfg is not None and str(cfg) != _setting(conn, SEEN_KEY):
        conn.execute("INSERT OR REPLACE INTO setting (key, value) VALUES (?, ?)", (LIMIT_KEY, str(cfg)))
        conn.execute("INSERT OR REPLACE INTO setting (key, value) VALUES (?, ?)", (SEEN_KEY, str(cfg)))
    return background_limit(conn, env)


def consent_answer(conn, data: Path) -> str | None:
    """allow | not_now, from the store or an answer not imported yet; None when never answered."""
    pending = [r.get("answer") for r in hook_io.pending_records(data, CONSENT) if r.get("answer") in ("allow", "not_now")]
    return pending[-1] if pending else _setting(conn, CONSENT_KEY)


def asked(conn, data: Path) -> bool:
    """Whether the question was ever asked, on any surface (it is asked once overall). Asked inside the old long
    session-start line (surface session_start, before the band's own card) does not count: it is asked once more,
    on the band or in /parkho:apply."""
    try:
        if set(json.loads(_setting(conn, ASKED_KEY) or "[]")) - {OLD_LINE}:
            return True
    except (ValueError, TypeError):
        pass
    return any(r.get("answer") == "asked" and r.get("surface") != OLD_LINE
               for r in hook_io.pending_records(data, CONSENT))


def testable_draft(draft) -> bool:
    """A ready draft a background paired test can place in a worktree (a CLAUDE.md line or a skill)."""
    if not draft or draft["status"] != "ready" or draft["applied_ts"] or not draft["fix"]:
        return False
    try:
        return json.loads(draft["fix"]).get("fix_type") in TESTABLE
    except ValueError:
        return False


def consent_needed(conn, data: Path, key: str, env=None) -> int | None:
    """The weekly limit to propose when this offer's card should ask for consent, else None: background work is off,
    the question was never asked nor answered (asked once overall), and background work could do something for this
    offer: draft it (no draft yet, a fix type it drafts) or test its ready draft (a CLAUDE.md line or a skill, not
    tested yet). Under the default 0 nothing is drafted, so an undrafted offer is where it is usually asked."""
    if background_limit(conn, env) > 0 or consent_answer(conn, data) or asked(conn, data):
        return None
    draft = newest_draft(conn, key)
    if draft is None:
        row = conn.execute("SELECT fix_type FROM opportunity WHERE opportunity_key = ?", (key,)).fetchone()
        return PROPOSED_WEEKLY if row and row[0] in DRAFTABLE else None
    if not testable_draft(draft):
        return None
    tested = conn.execute("SELECT 1 FROM test_run WHERE kind = 'paired' AND opportunity_key = ? "
                          "AND result NOT IN ('running', 'error')", (key,)).fetchone()
    return None if tested else PROPOSED_WEEKLY


def record_consent(data: Path, answer: str, surface: str, session: str | None = None,
                   weekly: int = PROPOSED_WEEKLY) -> bool:
    """For hooks and buttons: the question was shown (`asked`) or answered (`allow`, `not_now`) on `surface`."""
    if answer not in ("asked", "allow", "not_now"):
        raise ValueError("answer is asked, allow or not_now")
    return hook_io.append_pending(data, CONSENT, {"ts": iso(utc_now()), "answer": answer, "surface": surface,
                                                  "session_id": session, "weekly": int(weekly)})


def answer_consent(conn, answer: str, surface: str, weekly: int = PROPOSED_WEEKLY, ts: str | None = None,
                   session: str | None = None) -> None:
    """For writers (the MCP server, import_consent): Allow sets the weekly limit; Not now is kept, never asked again;
    asked notes the surface, and the session it was asked in (ASKED_IN_KEY: the band keeps its card there)."""
    if answer == "asked":
        surfaces = sorted(set(json.loads(_setting(conn, ASKED_KEY) or "[]")) | {surface})
        conn.execute("INSERT OR REPLACE INTO setting (key, value) VALUES (?, ?)", (ASKED_KEY, json.dumps(surfaces)))
        conn.execute("INSERT OR REPLACE INTO setting (key, value) VALUES (?, ?)", (ASKED_IN_KEY, json.dumps(
            {"ts": ts or iso(utc_now()), "surface": surface, "session_id": session, "weekly": int(weekly)})))
        return
    conn.execute("INSERT OR REPLACE INTO setting (key, value) VALUES (?, ?)", (CONSENT_KEY, answer))
    conn.execute("INSERT OR REPLACE INTO setting (key, value) VALUES (?, ?)", (CONSENT_KEY + "_ts", ts or iso(utc_now())))
    if answer == "allow":
        conn.execute("INSERT OR REPLACE INTO setting (key, value) VALUES (?, ?)",
                     (LIMIT_KEY, str(parse_limit(weekly) or PROPOSED_WEEKLY)))


def import_consent(conn, data: Path) -> int:
    """For writers: applies the pending consent records in order, then empties the file. Returns how many."""
    def apply(recs: list[dict]) -> None:
        for r in sorted(recs, key=lambda r: str(r.get("ts") or "")):
            if r.get("answer") in ("asked", "allow", "not_now") and r.get("surface"):
                answer_consent(conn, r["answer"], str(r["surface"]), r.get("weekly") or PROPOSED_WEEKLY, r.get("ts"),
                               r.get("session_id"))
    return hook_io.drain_pending(conn, data, CONSENT, apply)


def asked_records(conn, data: Path) -> list[dict]:
    """Every time the question was asked that the store still knows of, with its session: the pending "asked" lines,
    and the last one the digest took in (ASKED_IN_KEY). Read-only."""
    out = []
    try:
        last = json.loads(_setting(conn, ASKED_IN_KEY) or "null")
    except ValueError:
        last = None
    if isinstance(last, dict):
        out.append(dict(last, answer="asked"))
    return out + [r for r in hook_io.pending_records(data, CONSENT) if r.get("answer") == "asked"]


# ---------------------------------------------------------------- is the band there?

BAND_MARK = ".band"                 # <store>/.band: touched by the band's own read (lib/card.py --json --band)
BAND_FRESH = timedelta(days=14)


def mark_band(data: Path) -> None:
    """The band read its card: it can draw in this Claude Code. A file beside the store, not a write to it."""
    try:
        (data / BAND_MARK).touch()
    except OSError:
        pass


def band_seen(data: Path, now: datetime | None = None) -> bool:
    """Whether the band read its card in the last 14 days: then the session-start hook shows no line of its own."""
    try:
        t = datetime.fromtimestamp((data / BAND_MARK).stat().st_mtime, timezone.utc)
    except OSError:
        return False
    return (now or utc_now()) - t < BAND_FRESH


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(t: datetime) -> str:
    return t.isoformat(timespec="seconds")


def parse(ts) -> datetime | None:
    if not ts:
        return None
    try:
        t = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def local_day(ts) -> object:
    t = parse(ts)
    return t.astimezone().date() if t else None


def all_keys(conn) -> list[str]:
    """Every key a reference must tell apart: opportunities, and drafts whose row may have gone."""
    return [r[0] for r in conn.execute("SELECT opportunity_key FROM opportunity UNION SELECT opportunity_key "
                                       "FROM fix_draft")]


def ref_of(conn, key: str) -> str:
    """The key's short reference among all_keys (reference)."""
    return reference(key, all_keys(conn))


def newest_draft(conn, key: str):
    """The newest version of the key's drafted fix, or None."""
    return conn.execute("SELECT * FROM fix_draft WHERE opportunity_key = ? ORDER BY version DESC LIMIT 1",
                        (key,)).fetchone()


def reference(key: str, keys: list[str]) -> str:
    """The shortest start of the key's hash (4 characters or more) that is in no other current key, which
    /parkho:apply and /parkho:apply-fix resolve to this row. Never digits only (apply-fix reads a number as a list
    position)."""
    digest = key.rsplit(":", 1)[-1]
    for n in range(MIN_REF, len(digest) + 1):
        ref = digest[:n]
        if not ref.isdigit() and sum(ref in k for k in keys) == 1:
            return ref
    return key


# ---------------------------------------------------------------- what was shown (read-only: hooks use it)


def shown(conn, data: Path) -> list[dict]:
    """Every offer and end-of-task line shown, from both tables and their pending files: {opportunity_key, ts,
    session_id, surface, ref, snooze_until, answer}. Rows the digest already imported keep their session id and ref:
    the band (lib/card.py) finds this session's offer by them, and the session-start digest often imports it first."""
    out = [dict(r) for r in conn.execute("SELECT opportunity_key, ts, session_id, surface, ref, snooze_until, answer "
                                         "FROM offer")]
    out += [{"opportunity_key": r["opportunity_key"], "ts": r["ts"]} for r in conn.execute(
        "SELECT opportunity_key, ts FROM nudge")]
    return out + hook_io.pending_records(data, TABLE) + hook_io.pending_records(data, "nudge")


def shown_today(records: list[dict]) -> bool:
    today = datetime.now().astimezone().date()
    """Whether a line offering a fix was already shown today (the card you opened with /parkho:apply aside)."""
    return any(local_day(r.get("ts")) == today for r in records if r.get("surface", "nudge") == "session_start"
               or r.get("surface", "nudge") == "nudge")


def held(records: list[dict], now: datetime) -> set[str]:
    """Keys not to offer now: shown in the last 7 days, snoozed, or answered Never (on the band, before the digest
    records it as a decision)."""
    out = set()
    for r in records:
        t, until = parse(r.get("ts")), parse(r.get("snooze_until"))
        if (t and now - t < AGAIN_AFTER) or (until and until > now) or r.get("answer") == "never":
            out.add(r.get("opportunity_key"))
    return out


# ---------------------------------------------------------------- the card


def _n(x: float) -> str:
    x = float(x)
    return str(int(round(x))) if x >= 10 or float(round(x)) == x else f"{x:.1f}".rstrip("0").rstrip(".")


def _fewer_step_ins(n: float) -> str:
    return f"~{_n(n)} fewer step-in{'' if round(n, 1) == 1 else 's'} a month"


def _gain_cost(f, cost_unit: str) -> str | None:
    d, t = f["dollars_mid"], f["tokens_mid"]
    if d is not None and cost_unit != "tokens":
        if abs(d) < 0.005:
            return None
        return f"~{units.fmt_dollars(d)}" if d > 0 else f"{units.fmt_dollars(-d)} more (the fix's own cost)"
    if abs(t or 0) < 1:
        return None
    return f"~{units.fmt_tokens(t)}" if t > 0 else f"{units.fmt_tokens(-t)} more (the fix's own cost)"


# The band's one-line title, in plain words: what keeps happening, by signal. The detector's own summary (counts,
# matched text) stays in the See the change pane and in Claude's context.
TITLES = {
    "same_commands": "You run the same commands by hand",
    "same_request": "You type the same request again and again",
    "after_edit": "The same check runs by hand after edits",
    "early_read": "Claude reads the same files at the start of each run",
    "recurring_error": "The same error keeps coming back",
    "repeated_instruction": "You keep telling Claude the same thing",
    "blocked_repeatedly": "Claude keeps getting blocked by a rule",
    "you_approved": "You keep approving the same command",
    "external_host": "Claude keeps reaching the same service by hand",
    "pasted_content": "You keep pasting the same text",
    "same_delegation": "You keep handing Claude the same instructions",
    "help_chain": "Claude keeps needing the same help",
    "struggle": "Claude struggles with a workflow you repeat",
    "skill_struggles": "Claude struggles even with its skill",
    "repeated_work": "Claude redoes the same work",
    "use_what_you_have": "Something you already have would do this",
    "public_tool_by_hand": "Claude does by hand what a public skill does",
    "stale_command": "Your setup names a command that no longer works",
    "missing_path": "Your setup names a file that is gone",
    "manager_switch": "Your setup names a tool you switched away from",
}
MAX_LINE = 80   # a session-start line without the band


def plain_title(opp: dict) -> str:
    """The band's title: TITLES by signal, else the summary up to its first colon."""
    if opp.get("signal") in TITLES:
        return TITLES[opp["signal"]]
    text = " ".join(str(opp.get("summary") or opp.get("subject") or "").split()).split(": ")[0].rstrip(".")
    return text if len(text) <= 70 else text[:69].rstrip() + "…"


def _box(label: str, value: str, unit: str, more: list[str]) -> dict:
    return {"label": label, "value": value, "unit": unit, "more": " · ".join(m for m in more if m)}


def boxes(f, cost_unit: str = "dollars") -> list[dict]:
    """The band's three tiles, each a big number with a short unit, then a smaller line: step-ins first, then cost at
    API prices, then Claude's time (zeros left out). Happens, Costs you, You'd gain; [] without a forecast."""
    if f is None:
        return []
    runs = f["runs_month"]
    out = [_box("Happens", _n(runs), f"run{'' if round(runs, 1) == 1 else 's'} a month", [])]
    step = round(f["step_ins_run"], 1)
    cost = units.fmt_cost(f["dollars_run"], f["tokens_run"], cost_unit)
    if cost and cost.startswith(("$0 ", "0 tokens")):
        cost = None
    out.append(_box("Costs you", _n(step), f"step-in{'' if step == 1 else 's'} a run",
                    [cost, units.fmt_time(f["seconds_run"]) if f["seconds_run"] >= 30 else None]))
    gain_cost = _gain_cost(f, cost_unit)
    if gain_cost and not gain_cost.startswith("~"):
        gain_cost = None  # "more (the fix's own cost)": not a gain; the text card says it
    gain_time = f"~{units.fmt_time(f['seconds_mid'])}" if f["seconds_mid"] >= 30 else None
    if f["step_ins_mid"] > 0:
        out.append(_box("You'd gain", f"~{_n(f['step_ins_mid'])}",
                        f"fewer step-in{'' if round(f['step_ins_mid'], 1) == 1 else 's'} a month",
                        [gain_cost, gain_time]))
    elif gain_cost:
        value, _, rest = gain_cost.partition(" ")
        out.append(_box("You'd gain", value, "a month " + rest if "API prices" in rest else "fewer " + rest + " a month",
                        [gain_time]))
    elif gain_time:
        value, _, rest = gain_time.partition(" ")
        out.append(_box("You'd gain", value, rest + " a month", []))
    return out


def badge(test: dict | None) -> str:
    return f"Tested on {test['cases']} of your requests" if test else "Not tested yet"


def short_line(kind: str, repo: str, command: str) -> str:
    """One session-start line when the band cannot draw (at most MAX_LINE characters): "Parkho · fix ready for api ·
    /parkho:apply 3f2a". The repository's name is cut to fit."""
    room = MAX_LINE - len(f"Parkho · {kind} for  · {command}")
    if len(repo) > room:
        repo = repo[:max(1, room - 1)] + "…"
    return f"Parkho · {kind} for {repo} · {command}"


def card_parts(opp: dict, f, test: dict | None, ref: str, ready: bool, cost_unit: str = "dollars") -> dict:
    """The card's words, one field each, shared by the line, the text card and the band (lib/card.py): head, title
    (the detector's summary), plain (the band's title in plain words), tiles [{label, value}] (Happens, Costs you,
    You'd gain, as text), boxes (the same as the band's tiles: big number, unit, a smaller line), badge ("Not tested
    yet" or "Tested on 3 of your requests"), gain (the gain's first part), tested, command (the slash command, without
    its slash), ref, repo and ready. `f` is its fix_forecast row (or None); `ready`: a draft /parkho:apply can
    write."""
    repo = Path(opp["repo"]).name if opp.get("repo") else "all your projects"
    title = " ".join(str(opp.get("summary") or opp.get("subject") or "").split())
    if len(title) > 160:
        title = title[:157].rstrip() + "…"
    tiles, gain = [], ""
    if f is not None:
        runs = f["runs_month"]
        tiles.append({"label": "Happens", "value": f"{_n(runs)} run{'' if round(runs, 1) == 1 else 's'} a month"})
        cost = units.fmt_cost(f["dollars_run"], f["tokens_run"], cost_unit)
        tiles.append({"label": "Costs you", "value": f"{units.fmt_step_ins(round(f['step_ins_run'], 1))} a run"
                      + (f" · {cost}" if cost else "") + f" · {units.fmt_time(f['seconds_run'])}"})
        parts = []
        if f["step_ins_mid"] > 0:
            parts.append(_fewer_step_ins(f["step_ins_mid"])
                         + f" (likely {_n(f['step_ins_low'])} to {_n(f['step_ins_high'])})")
        c = _gain_cost(f, cost_unit)
        if c:
            parts.append(c)
        if f["seconds_mid"] >= 30:
            parts.append(f"~{units.fmt_time(f['seconds_mid'])}")
        if parts:
            tiles.append({"label": "You'd gain", "value": " · ".join(parts)})
            gain = parts[0].split(" (likely")[0]
    tested = (f"Tested on {test['cases']} of your past requests: {test['text']}".rstrip() if test else
              "Not tested yet: the gain is a forecast from your history alone.")
    return {"head": f"Parkho · fix {'ready' if ready else 'found'} · {repo}", "title": title.rstrip("."),
            "plain": plain_title(opp), "tiles": tiles, "boxes": boxes(f, cost_unit), "badge": badge(test),
            "gain": gain, "tested": tested, "ref": ref, "repo": repo, "ready": ready,
            "command": "parkho:apply" if ready else "parkho:apply-fix"}


def card(opp: dict, f, test: dict | None, ref: str, ready: bool, cost_unit: str = "dollars",
         ask: int | None = None, trial: bool = False) -> tuple[str, str]:
    """(the short line, the card) for one offer: card_parts, in lines. The short line is the session-start line
    without the band (short_line): /parkho:apply shows the rest, written or not, and asks the consent question there.
    `ask`: the weekly limit the consent question proposes (consent_needed), or None. `trial`: the fix can be tried
    for 2 weeks (trials.why_not, #19)."""
    p = card_parts(opp, f, test, ref, ready, cost_unit)
    act = f"/{p['command']} {ref}"
    verb = "Apply with" if ready else "Write the fix with"
    lines = [p["head"], p["title"]] + [f"{t['label']:<12} {t['value']}" for t in p["tiles"]] + [p["tested"],
                                                                                              f"{verb} {act}"]
    if trial:
        lines.append(f"Or try it for 2 weeks without writing it: {act} trial")
    if ask:
        lines.append(consent_question(ask) + " Allow or Not now.")
    short = short_line(f"fix {'ready' if ready else 'found'}", p["repo"], f"/parkho:apply {ref}")
    return short, "\n".join(lines)


CONTEXT_HEAD = "Parkho offered the user this fix at session start (act only if they ask; only they apply it):"


def context(p: dict, ask: int | None = None, trial: bool = False, lines: int = hook_io.CONTEXT_LINES,
            chars: int = hook_io.CONTEXT_CHARS) -> str | None:
    """The offer for Claude at session start (card_parts), in at most `lines` lines and `chars` characters: what is
    left of rule 5 after anything with priority (a trial's text). Kept in this order of priority, the rest dropped:
    the offer and its title, the command (with Try for 2 weeks and the consent question), the gain, how it was
    tested, then what it happens and costs. None when not even the first line fits."""
    act = f"/{p['command']} {p['ref']}"
    do = f"{'Apply with' if p['ready'] else 'Write the fix with'} {act}" \
        + (f"; or try it for 2 weeks, unwritten: {act} trial" if trial else "") \
        + (f". The band above the prompt also asks: {consent_question(ask)}" if ask else "")
    tiles = {t["label"]: t["value"] for t in p["tiles"]}
    costs = " · ".join(x for x in (f"Happens {tiles['Happens']}" if "Happens" in tiles else None,
                                   f"costs you {tiles['Costs you']}" if "Costs you" in tiles else None) if x)
    first = f"{CONTEXT_HEAD} {p['head']}: {p['title']}"
    # (place shown, text), in order of priority
    gain = "You'd gain"
    if chars < len(CONTEXT_HEAD) + len(p["head"]) + 2:
        return None
    return fit([(0, first), (4, do), (2, f"{gain} {tiles[gain]}" if gain in tiles else ""), (3, p["tested"]),
                (1, costs)], lines, chars)


def fit(items: list[tuple[int, str]], lines: int, chars: int) -> str | None:
    """Lines for Claude within `lines` and `chars`: items are (place, text) in order of priority; each is kept if it
    still fits, then they are put in place order. The first item is cut with "…" when it alone is too long. None when
    nothing fits."""
    if lines < 1 or chars < 2 or not items:
        return None
    place, first = items[0]
    items = [(place, first if len(first) <= chars else first[:chars - 1].rstrip() + "…")] + items[1:]
    kept: list[tuple[int, str]] = []
    for place, text in items:
        more = kept + [(place, text)]
        if text and len(more) <= lines and sum(len(t) for _, t in more) + len(more) - 1 <= chars:
            kept = more
    return "\n".join(t for _, t in sorted(kept)) or None


def ready_draft(draft) -> bool:
    return bool(draft) and draft["status"] == "ready" and not draft["applied_ts"] and bool(draft["diff"])


OFFERABLE = ("SELECT o.opportunity_key, o.signal, o.summary, o.subject, o.repo, o.fix, o.workflow_key, f.*, "
             "       x.status AS draft_status, x.applied_ts AS draft_applied, x.diff IS NOT NULL AS has_diff, "
             "       t.result AS test_result "
             "FROM opportunity o JOIN fix_forecast f ON f.opportunity_key = o.opportunity_key "
             "LEFT JOIN test_run t ON t.id = f.test_id "
             "LEFT JOIN decision d ON d.opportunity_key = o.opportunity_key "
             "LEFT JOIN fix_draft x ON x.opportunity_key = o.opportunity_key AND x.version = "
             "  (SELECT max(version) FROM fix_draft y WHERE y.opportunity_key = o.opportunity_key) "
             "WHERE o.qualifies = 1 AND d.opportunity_key IS NULL")


def ready_row(r) -> bool:
    """An OFFERABLE row whose drafted fix /parkho:apply can write."""
    return r["draft_status"] == "ready" and not r["draft_applied"] and bool(r["has_diff"])


def _gains(r) -> bool:
    return (r["step_ins_mid"] or 0) > 0 or (r["dollars_mid"] or 0) > 0 or (r["seconds_mid"] or 0) >= 30


def _rank(r) -> tuple:
    return (ready_row(r), (r["step_ins_mid"] or 0), (r["dollars_mid"] if r["dollars_mid"] is not None else 0),
            (r["tokens_mid"] or 0), (r["seconds_mid"] or 0))


def offerable(conn) -> list:
    """The fixes worth offering, best first (a ready draft, then the largest expected monthly gain): qualifying, not
    decided, not Parkho's own bookkeeping, not applied or a duplicate, with something to gain, and not tested as
    hurts or within noise. Rows are OFFERABLE's: the opportunity's fields and its fix_forecast row. The session-start
    offer (hooks/offer.py) takes the first one not held; the dashboard's chat lists them all (chat_tools `fixes`)."""
    rows = [r for r in conn.execute(OFFERABLE).fetchall()
            if r["signal"] not in NOT_OFFERED and r["draft_status"] != "duplicate" and not r["draft_applied"]
            and _gains(r) and r["test_result"] not in NO_CARD]  # tested: hurts or within noise means no card
    return sorted(rows, key=_rank, reverse=True)


def test_of(conn, key: str) -> dict | None:
    """The paired test the card names (forecast.paired_evidence), read through the forecast row's test_id."""
    row = conn.execute("SELECT test_id FROM fix_forecast WHERE opportunity_key = ?", (key,)).fetchone()
    if not row or not row[0]:
        return None
    t = conn.execute("SELECT details FROM test_run WHERE id = ?", (row[0],)).fetchone()
    if not t:
        return None
    d = json.loads(t[0] or "{}")
    return {"cases": len(d.get("results") or []), "text": d.get("text") or "", "tries": (d.get("verdict") or {}).get("tries")}


# ---------------------------------------------------------------- the digest's side


def record(conn, data: Path) -> int:
    """Imports the hook's pending offers, then sets answers from your decisions (applied, dismissed, never) and
    `ignored` for an offer with none within 7 days. Returns the lines read."""
    n = hook_io.import_pending(conn, data, TABLE, FIELDS, required=("opportunity_key", "ts", "surface"))
    import_consent(conn, data)
    conn.execute("BEGIN IMMEDIATE")
    try:
        import applier  # Never on the band (lib/card.py) is the same decision /parkho:apply records
        for r in conn.execute("SELECT DISTINCT o.opportunity_key FROM offer o LEFT JOIN decision d ON "
                              "d.opportunity_key = o.opportunity_key WHERE o.answer = 'never' AND o.surface = 'band' "
                              "AND d.opportunity_key IS NULL").fetchall():
            key = r[0]
            row = conn.execute("SELECT * FROM opportunity WHERE opportunity_key = ?", (key,)).fetchone()
            draft = conn.execute("SELECT fix, opportunity FROM fix_draft WHERE opportunity_key = ? ORDER BY version "
                                 "DESC LIMIT 1", (key,)).fetchone()
            opp = dict(row) if row else json.loads(draft["opportunity"]) if draft else None
            fix_type = json.loads(draft["fix"] or "{}").get("fix_type") if draft else None
            applier.record_decision(conn, key, "never", fix_type, None, "declined on Parkho's band", opp)
        conn.execute("""UPDATE offer SET
                          answer = (SELECT decision FROM decision d WHERE d.opportunity_key = offer.opportunity_key),
                          answer_ts = (SELECT ts FROM decision d WHERE d.opportunity_key = offer.opportunity_key)
                        WHERE answer IS NULL AND opportunity_key IN (SELECT opportunity_key FROM decision)""")
        conn.execute("UPDATE offer SET answer = 'ignored' WHERE answer IS NULL AND ts < ?",
                     (iso(utc_now() - IGNORED_AFTER),))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return n


def answer(conn, key: str, ref: str, surface: str, what: str | None, session: str | None = None) -> None:
    """For the MCP server (a writer): an offer shown on the /parkho:apply card, or your answer to one."""
    t = utc_now()
    conn.execute("INSERT OR REPLACE INTO offer (opportunity_key, ts, session_id, surface, ref, answer, answer_ts, "
                 "snooze_until) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                 (key, iso(t), session, surface, ref, what, iso(t) if what else None,
                  iso(t + SNOOZE) if what == "not_now" else None))


def main() -> None:
    """For a button or a script: `python3 offers.py consent allow|not_now [--surface band] [--session ID]` records the
    answer to the consent question (pending/consent.jsonl). Prints nothing; exit 1 when it could not be recorded."""
    ap = argparse.ArgumentParser(description=main.__doc__)
    ap.add_argument("what", choices=["consent"])
    ap.add_argument("answer", choices=["allow", "not_now"])
    ap.add_argument("--surface", default="band")
    ap.add_argument("--session")
    ap.add_argument("--weekly", type=int, default=PROPOSED_WEEKLY)
    ap.add_argument("--data", type=Path, default=None)
    a = ap.parse_args()
    data = a.data or hook_io.default_data_dir()
    sys.exit(0 if record_consent(data, a.answer, a.surface, a.session, a.weekly) else 1)


if __name__ == "__main__":
    main()
