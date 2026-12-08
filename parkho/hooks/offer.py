#!/usr/bin/env python3
"""Parkho hook: the lines Parkho shows when a session starts: at most one fix offer (source `startup` only), then
the verdict line (lib/verdicts.py, #17; also after resume and clear, not after compaction): the first time a change's
verdict became Helps, Hurts or No effect, once per change ever and at most one a day.

It prints, as JSON, a short line for you (`systemMessage`) and the card for Claude (`additionalContext`), so Claude can
answer "what's that?":

    Parkho · fix ready · myapp
    Jest "cannot find module" keeps coming back
    Happens      9 runs a month
    Costs you    2 step-ins a run · $0.40 at API prices · 4 min of Claude's time
    You'd gain   ~18 fewer step-ins a month (likely 12 to 25) · ~$3.00 at API prices · ~35 min of Claude's time
    Not tested yet: the gain is a forecast from your history alone.
    Apply with /parkho:apply 3f2a

Which one: a qualifying opportunity you have not decided, not snoozed (Not now), not offered in the last 7 days, with
something to gain, and not tested as hurts or within noise (#16); a fix drafted in the background and ready to apply first (lab.py), then the largest expected
monthly gain (fix_forecast). One without a draft is offered as "fix found", to draft with /parkho:apply-fix. At most
one offer a day, counting the end-of-task line (hooks/nudge.py): one surface. Only once /parkho:check-opportunities
has been run (the welcome line has the first starts), and not with proactive_help off. When a ready draft could be
tested but background tests are off and nobody answered, the line also asks once "Allow Parkho to test fixes in the
background, up to 10 sessions a week? It uses your plan." (offers.consent_needed; noted in pending/consent.jsonl).

It reads the store only (read-only, a short timeout) and records the offer by appending to pending/offer.jsonl under
the file's lock (hook_io); the next digest moves it into the `offer` table (offers.py). An offer that could not be
recorded is not shown. Any error: prints nothing, exits 0. Standard library only; imports hook_io, units and offers.
"""
from __future__ import annotations

import sys
from pathlib import Path

LIB = Path(__file__).resolve().parent.parent / "lib"
sys.path.insert(0, str(LIB))

try:
    import hook_io  # noqa: E402
    import offers  # noqa: E402
    import trials  # noqa: E402
except Exception:  # noqa: BLE001 (rule 3: an import that fails is an error too: nothing printed, exit 0)
    if __name__ == "__main__":
        sys.exit(0)
    raise

CHECKED = ".checked"   # ingest.CHECKED (not imported: ingest is heavy)
MIN_SCHEMA = 19        # the first store with fix_forecast, fix_draft, offer and trial
CONTEXT = ("Parkho showed the user this offer as their session started. It is for your information: do not act on it "
           "unless the user asks about it. Only the user applies it, by typing the command it names.\n\n")


def check(hook: dict, data: Path, record: bool = True) -> tuple[str, str] | None:
    """(the line, the card) to show, or None. With record, notes the offer in pending/offer.jsonl."""
    if hook.get("hook_event_name") != "SessionStart" or hook.get("source") != "startup":
        return None
    if not (data / CHECKED).exists():
        return None
    conn = hook_io.open_store(data, min_schema=MIN_SCHEMA)
    if conn is None:
        return None
    try:
        records = offers.shown(conn, data)
        if offers.shown_today(records):
            return None
        now = offers.utc_now()
        held = offers.held(records, now)
        on_trial = trials.active(conn)
        result = next((t for t in on_trial if trials.due(t, now) and t["opportunity_key"] not in held), None)
        if result is not None:  # a trial you started: its result is shown even with proactive help off
            return _trial_result(conn, data, hook, result, now, record)
        if not hook_io.help_on(conn):
            return None
        held |= {t["opportunity_key"] for t in on_trial}  # a fix on trial is not offered again meanwhile
        rows = conn.execute(
            "SELECT o.opportunity_key, o.signal, o.summary, o.subject, o.repo, f.*, "
            "       x.status AS draft_status, x.applied_ts AS draft_applied, x.diff IS NOT NULL AS has_diff, "
            "       t.result AS test_result "
            "FROM opportunity o JOIN fix_forecast f ON f.opportunity_key = o.opportunity_key "
            "LEFT JOIN test_run t ON t.id = f.test_id "
            "LEFT JOIN decision d ON d.opportunity_key = o.opportunity_key "
            "LEFT JOIN fix_draft x ON x.opportunity_key = o.opportunity_key AND x.version = "
            "  (SELECT max(version) FROM fix_draft y WHERE y.opportunity_key = o.opportunity_key) "
            "WHERE o.qualifies = 1 AND d.opportunity_key IS NULL").fetchall()

        def ready(r) -> bool:
            return r["draft_status"] == "ready" and not r["draft_applied"] and bool(r["has_diff"])

        def gains(r) -> bool:
            return (r["step_ins_mid"] or 0) > 0 or (r["dollars_mid"] or 0) > 0 or (r["seconds_mid"] or 0) >= 30

        rows = [r for r in rows if r["opportunity_key"] not in held and r["signal"] not in offers.NOT_OFFERED
                and r["draft_status"] not in ("duplicate",) and not r["draft_applied"] and gains(r)
                and r["test_result"] not in offers.NO_CARD]  # tested: hurts or within noise means no card
        if not rows:
            return None
        row = max(rows, key=lambda r: (ready(r), offers_rank(r)))
        key = row["opportunity_key"]
        keys = [r[0] for r in conn.execute("SELECT opportunity_key FROM opportunity UNION SELECT opportunity_key "
                                           "FROM fix_draft")]
        ref = offers.reference(key, keys)
        ask = offers.consent_needed(conn, data, key, "session_start") if ready(row) else None
        draft = conn.execute("SELECT * FROM fix_draft WHERE opportunity_key = ? ORDER BY version DESC LIMIT 1",
                             (key,)).fetchone()
        line, card = offers.card(dict(row), row, offers.test_of(conn, key), ref, ready(row),
                                 hook_io.setting(conn, "cost_unit", "dollars"), ask=ask,
                                 trial=ready(row) and trials.why_not(conn, draft) is None)
    finally:
        conn.close()
    if record:
        note = {"opportunity_key": key, "ts": offers.iso(now), "session_id": str(hook.get("session_id") or ""),
                "surface": "session_start", "ref": ref}

        def taken(pending: list[dict]) -> bool:  # re-checked under the file's lock: another start may have just shown one
            return offers.shown_today(pending) or key in offers.held(pending, now)
        if not hook_io.append_pending(data, offers.TABLE, note, unless=taken):
            return None
        if ask:  # asked once on this surface; the band draws its buttons from this record (lib/card.py)
            offers.record_consent(data, "asked", "session_start", note["session_id"] or None, ask)
    return line, card


def _trial_result(conn, data: Path, hook: dict, t: dict, now, record: bool) -> tuple[str, str] | None:
    """The line and card for a trial whose result is due (trials.due), recorded as a session-start showing of its
    fix (pending/offer.jsonl), so the band draws its Keep / Drop card and it counts as the day's line."""
    key = t["opportunity_key"]
    keys = [r[0] for r in conn.execute("SELECT opportunity_key FROM opportunity UNION SELECT opportunity_key "
                                       "FROM fix_draft")]
    ref = offers.reference(key, keys)
    where = Path(t["repo"]).name
    said = trials.result_text(t)
    line = (f"Parkho · your 2-week trial in {where}: {said} Keep it with `/parkho:apply {ref} keep` (writes it), or "
            f"`/parkho:apply {ref} drop` (writes nothing).")
    card = "\n".join([f"Parkho · trial result · {where}", said, "The line tried:", t["text"],
                      f"Keep with /parkho:apply {ref} keep, or drop with /parkho:apply {ref} drop"])
    if record:
        note = {"opportunity_key": key, "ts": offers.iso(now), "session_id": str(hook.get("session_id") or ""),
                "surface": "session_start", "ref": ref}
        if not hook_io.append_pending(data, offers.TABLE, note,
                                      unless=lambda p: offers.shown_today(p) or key in offers.held(p, now)):
            return None
    return line, card


def trial_context(hook: dict, data: Path) -> str | None:
    """At every session start in a repository with a fix on trial (#19): its text for Claude, except in the sessions
    left out at random (trials.session_context records each assignment)."""
    if hook.get("hook_event_name") != "SessionStart":
        return None
    conn = hook_io.open_store(data, min_schema=MIN_SCHEMA)
    if conn is None:
        return None
    try:
        return trials.session_context(conn, data, hook)
    finally:
        conn.close()


def offers_rank(r) -> tuple:
    return ((r["step_ins_mid"] or 0), (r["dollars_mid"] if r["dollars_mid"] is not None else 0),
            (r["tokens_mid"] or 0), (r["seconds_mid"] or 0))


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
        shown = check(hook, data)
    except Exception:  # noqa: BLE001 (a store being rebuilt, a locked file: no offer this time, and nothing said)
        shown = None
    try:
        told = verdict(hook, data)  # after the fix offer, if there is one
    except Exception:  # noqa: BLE001
        told = None
    try:
        tried = trial_context(hook, data)  # a fix on trial: added for Claude, nothing shown to you
    except Exception:  # noqa: BLE001
        tried = None
    line = "\n".join(x for x in (shown[0] if shown else None, told) if x)
    context = "\n\n".join(x for x in (tried, CONTEXT + shown[1] if shown else None) if x)
    if not line and not context:
        return None
    out: dict = {"systemMessage": line} if line else {}
    if context:
        out["hookSpecificOutput"] = {"hookEventName": "SessionStart", "additionalContext": context}
    return out


if __name__ == "__main__":
    hook_io.answer(main)
