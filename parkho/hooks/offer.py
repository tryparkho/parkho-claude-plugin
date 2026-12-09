#!/usr/bin/env python3
"""Parkho hook: what Parkho shows when a session starts: at most one fix offer (source `startup` only), then the
verdict (lib/verdicts.py, #17; also after resume and clear, not after compaction): the first time a change's verdict
became Helps, Hurts or No effect, once per change ever and at most one a day.

Where it shows. When Parkho's band above the prompt can draw (it read its card in the last 14 days:
offers.band_seen), the band shows the offer, the verdict or a trial's result as a card with buttons, and this hook
prints no line for you at all: it only records what it chose, for the band to draw. Without the band, one short
line (at most 80 characters) names it and the one command that shows the rest:

    Parkho · fix ready for myapp · /parkho:apply 3f2a

Claude gets the offer itself in `additionalContext` either way, so it can answer "what's that?".

Which one (choose): a trial you started whose result is due (#19: Keep or Drop; shown even with proactive_help off,
since you chose the trial); else a qualifying opportunity you have not decided, not snoozed (Not now), not offered in
the last 7 days, with something to gain, and not tested as hurts or within noise (#16); a fix drafted in the
background and ready to apply first (lab.py), then the largest expected monthly gain (fix_forecast). One without a
proposal yet is a "fix found" (Write the fix). At most one offer a day, counting the end-of-task line
(hooks/nudge.py): one surface. Only once /parkho:check-opportunities has been run (the welcome line has the first
starts), and not with proactive_help off.

Consent to background tests is never in the line. With the band, when background work could draft or test the offer
but is off and the question was never asked, the hook notes it as asked on the band (pending/consent.jsonl, once
overall) and the band draws it as its own small card (Allow / Not now). Without the band, /parkho:apply asks it.

Claude's context (#1 rule 5): at most 5 lines and 600 characters in all. A fix on trial in this repository (#19) comes
first and whole, since you chose it; the offer is shortened to what is left (offers.context), or left out.

It reads the store only (read-only, a short timeout) and records the offer by appending to pending/offer.jsonl under
the file's lock (hook_io); the next digest moves it into the `offer` table (offers.py). An offer that could not be
recorded is not shown. Any error: prints nothing, exits 0. Standard library only; imports hook_io, offers, trials and
units.
"""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

LIB = Path(__file__).resolve().parent.parent / "lib"
sys.path.insert(0, str(LIB))

try:
    import hook_io  # noqa: E402
    import offers  # noqa: E402
    import trials  # noqa: E402
    import units  # noqa: E402
except Exception:  # noqa: BLE001 (rule 3: an import that fails is an error too: nothing printed, exit 0)
    if __name__ == "__main__":
        sys.exit(0)
    raise

CHECKED = ".checked"   # ingest.CHECKED (not imported: ingest is heavy)
QUERY = ("SELECT o.opportunity_key, o.signal, o.summary, o.subject, o.repo, f.*, "
         "       x.status AS draft_status, x.applied_ts AS draft_applied, x.diff IS NOT NULL AS has_diff, "
         "       t.result AS test_result "
         "FROM opportunity o JOIN fix_forecast f ON f.opportunity_key = o.opportunity_key "
         "LEFT JOIN test_run t ON t.id = f.test_id "
         "LEFT JOIN decision d ON d.opportunity_key = o.opportunity_key "
         "LEFT JOIN fix_draft x ON x.opportunity_key = o.opportunity_key AND x.version = "
         "  (SELECT max(version) FROM fix_draft y WHERE y.opportunity_key = o.opportunity_key) "
         "WHERE o.qualifies = 1 AND d.opportunity_key IS NULL")


def _ready(r) -> bool:
    return r["draft_status"] == "ready" and not r["draft_applied"] and bool(r["has_diff"])


def _gains(r) -> bool:
    return (r["step_ins_mid"] or 0) > 0 or (r["dollars_mid"] or 0) > 0 or (r["seconds_mid"] or 0) >= 30


def offers_rank(r) -> tuple:
    return ((r["step_ins_mid"] or 0), (r["dollars_mid"] if r["dollars_mid"] is not None else 0),
            (r["tokens_mid"] or 0), (r["seconds_mid"] or 0))


# ---------------------------------------------------------------- choose, render, record


def choose(conn, data: Path, now: datetime) -> tuple[str, object] | None:
    """("trial", the trial whose result is due) or ("offer", the opportunity row to offer), or None."""
    records = offers.shown(conn, data)
    if offers.shown_today(records):
        return None
    held = offers.held(records, now)
    on_trial = trials.active(conn)
    due = next((t for t in on_trial if trials.due(t, now) and t["opportunity_key"] not in held), None)
    if due is not None:  # a trial you started: its result is shown even with proactive help off
        return "trial", due
    if not hook_io.help_on(conn):
        return None
    held |= {t["opportunity_key"] for t in on_trial}  # a fix on trial is not offered again meanwhile
    rows = [r for r in conn.execute(QUERY).fetchall()
            if r["opportunity_key"] not in held and r["signal"] not in offers.NOT_OFFERED
            and r["draft_status"] != "duplicate" and not r["draft_applied"] and _gains(r)
            and r["test_result"] not in offers.NO_CARD]  # tested: hurts or within noise means no card
    if not rows:
        return None
    return "offer", max(rows, key=lambda r: (_ready(r), offers_rank(r)))


def render_offer(conn, data: Path, row, lines: int, chars: int, band: bool = False) -> dict:
    """The offer's line, its text for Claude within `lines` and `chars`, and the consent question if the band asks it
    (without the band, /parkho:apply asks it)."""
    key = row["opportunity_key"]
    ref = offers.ref_of(conn, key)
    ready = _ready(row)
    ask = offers.consent_needed(conn, data, key) if band else None
    trial = ready and trials.why_not(conn, offers.newest_draft(conn, key)) is None
    line, _ = offers.card(dict(row), row, offers.test_of(conn, key), ref, ready, units.cost_unit(conn), ask=ask,
                          trial=trial)
    p = offers.card_parts(dict(row), row, offers.test_of(conn, key), ref, ready, units.cost_unit(conn))
    return {"key": key, "ref": ref, "ask": ask, "line": line,
            "context": offers.context(p, ask=ask, trial=trial, lines=lines, chars=chars)}


def render_trial(conn, t: dict, lines: int, chars: int) -> dict:
    """A due trial's result: the line, and for Claude the result, how to keep or drop it, and the line tried."""
    key = t["opportunity_key"]
    ref = offers.ref_of(conn, key)
    where = Path(t["repo"]).name
    said = trials.result_text(t, units.cost_unit(conn))
    line = offers.short_line("trial result", where, f"/parkho:apply {ref}")
    text = " ".join(t["text"].split())
    context = offers.fit([(0, f"{offers.CONTEXT_HEAD} Parkho · trial result · {where}: {said}"),
                          (2, f"Keep with /parkho:apply {ref} keep, or drop with /parkho:apply {ref} drop"),
                          (1, f"The line tried: {text}")], lines, chars)
    return {"key": key, "ref": ref, "ask": None, "line": line, "context": context}


def record_shown(data: Path, hook: dict, shown: dict, now: datetime) -> bool:
    """Notes the offer in pending/offer.jsonl, unless another start just showed one (re-checked under the file's lock),
    and the consent question if it was asked (once overall; the band draws its buttons from it)."""
    key = shown["key"]
    note = {"opportunity_key": key, "ts": offers.iso(now), "session_id": str(hook.get("session_id") or ""),
            "surface": "session_start", "ref": shown["ref"]}
    if not hook_io.append_pending(data, offers.TABLE, note,
                                  unless=lambda p: offers.shown_today(p) or key in offers.held(p, now)):
        return False
    if shown["ask"]:
        offers.record_consent(data, "asked", "band", note["session_id"] or None, shown["ask"])
    return True


def check(hook: dict, data: Path, record: bool = True, lines: int = hook_io.CONTEXT_LINES,
          chars: int = hook_io.CONTEXT_CHARS, band: bool = False) -> tuple[str, str | None] | None:
    """(the line, the text for Claude within `lines` and `chars`, or None when none fits), or None. With record,
    notes the offer in pending/offer.jsonl. `band`: the band draws it (and asks the consent question)."""
    if hook.get("hook_event_name") != "SessionStart" or hook.get("source") != "startup":
        return None
    if not (data / CHECKED).exists():
        return None
    conn = hook_io.open_store(data, min_schema=offers.MIN_SCHEMA)
    if conn is None:
        return None
    try:
        now = offers.utc_now()
        chosen = choose(conn, data, now)
        if chosen is None:
            return None
        kind, it = chosen
        shown = render_trial(conn, it, lines, chars) if kind == "trial" else render_offer(conn, data, it, lines, chars, band)
    finally:
        conn.close()
    if record and not record_shown(data, hook, shown, now):
        return None
    return shown["line"], shown["context"]


def trial_context(hook: dict, data: Path) -> str | None:
    """At every session start in a repository with a fix on trial (#19): its text for Claude, except in the sessions
    left out at random (trials.session_context records each assignment)."""
    if hook.get("hook_event_name") != "SessionStart":
        return None
    conn = hook_io.open_store(data, min_schema=offers.MIN_SCHEMA)
    if conn is None:
        return None
    try:
        return trials.session_context(conn, data, hook)
    finally:
        conn.close()


def verdict(hook: dict, data: Path) -> str | None:
    """At a session's start (not after a compaction, and once /parkho:check-opportunities has been run): the first
    verdict on a change you have not been told about, at most one a day (lib/verdicts.py, #17)."""
    if hook.get("hook_event_name") != "SessionStart" or hook.get("source") == "compact" or not (data / CHECKED).exists():
        return None
    import verdicts
    return verdicts.show(data, str(hook.get("session_id") or "") or None)


def main(hook: dict) -> dict | None:
    data = hook_io.default_data_dir()
    try:
        tried = trial_context(hook, data)  # a fix on trial: added for Claude first, nothing shown to you
    except Exception:  # noqa: BLE001
        tried = None
    lines, chars = hook_io.CONTEXT_LINES, hook_io.CONTEXT_CHARS
    if tried:  # what is left of rule 5 for the offer
        lines, chars = lines - len(tried.splitlines()), chars - len(tried) - 1
    band = offers.band_seen(data)  # the band draws the offer, verdict or trial result: no line from here
    try:
        shown = check(hook, data, lines=lines, chars=chars, band=band)
    except Exception:  # noqa: BLE001 (a store being rebuilt, a locked file: no offer this time, and nothing said)
        shown = None
    try:
        told = verdict(hook, data)  # after the fix offer, if there is one
    except Exception:  # noqa: BLE001
        told = None
    line = "" if band else "\n".join(x for x in (shown[0] if shown else None, told) if x)
    context = "\n".join(x for x in (tried, shown[1] if shown else None) if x)
    if not line and not context:
        return None
    out: dict = {"systemMessage": line} if line else {}
    if context:
        out["hookSpecificOutput"] = {"hookEventName": "SessionStart",
                                     "additionalContext": hook_io.fit_context(context)}
    return out


if __name__ == "__main__":
    hook_io.answer(main)
