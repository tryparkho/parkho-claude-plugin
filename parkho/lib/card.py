#!/usr/bin/env python3
"""Parkho's band above the prompt (#18): what it draws, read from the store, and what its buttons do.

The band is a mod (hooks/register.tsx, Claude Code 2.1.287+) that runs this script with $.process.run:

  card.py --json [--band]
      One card, the consent card and Your changes, as JSON, read-only (the store opened read-only, nothing written
      to it): {"card": <card or null>, "consent": <consent card or null>, "changes": [<entry>, ...]}. With --band
      (the mod passes it), it also touches <store>/.band, a file beside the store (offers.mark_band): the
      session-start hook then knows the band can draw and prints no line of its own (offers.band_seen).
      The card is the fix offer the session-start line showed in this session (hooks/offer.py), while it has no
      answer; else the verdict the session-start line told in this session (lib/verdicts.py); else null, and the
      band draws nothing. The band never picks an offer of its own, so the limits on offers (one a day, never the
      same one twice in 7 days) stay where they are. The session is $CLAUDE_CODE_SESSION_ID, which the mod passes
      from $.process.hookEnv(); without it, the last day's.
  card.py --act apply|undo|not_now|never|trial|keep|drop --key <opportunity key>
      A button: {"ok": bool, "text": <what to tell you>, "path": <the file written, for apply and undo>}.
      Apply and Undo run exactly what /parkho:apply runs (applier.act): the stored diff, an undo copy, the
      decision. Not now and Ignore (action never) append your answer to <store>/pending/offer.jsonl, as hooks do, and the next
      digest records it (offers.record); the band and the session-start hook read the pending file meanwhile.
      Try for 2 weeks (trial), Keep and Drop (#19) also run applier.act: a trial writes no file (trials.py); Keep
      applies the stored diff as Apply does; Drop ends the trial and writes nothing.

A fix on trial has no card while it runs; once its result is due (trials.due) and the session-start line showed it,
the card is {"kind": "trial", "key", "ref", "head", "title" (the result), "text" (the line tried), "verdict"} with
Keep / Drop. An offer card says "trial": true when the fix can be tried for 2 weeks (trials.why_not); its band
fields are "plain" (the title in plain words), "boxes" (Happens, Costs you, You'd gain: a big number, its unit and a
smaller line) and "badge" ("Not tested yet" or "Tested on 3 of your requests"); the rest is for the pane.

"consent" is a small card of its own {"kind": "consent", "key": "consent", "head", "title", "weekly"} with Allow /
Not now, which run --act allow / --act not_now --key consent: #16's one-time "Allow Parkho to test fixes in the
background?" question (offers.consent_question). It is drawn while the session-start hook asked it on the band in
this session (offers.asked_records: the pending file, or the store once the digest took it in) and nobody has
answered; the answer goes to <store>/pending/consent.jsonl (offers.record_consent), and the next digest or
background run sets the weekly limit from it (offers.import_consent).

Without mod support (an older Claude Code, another host) none of this runs, and the session-start line and
/parkho:apply do the same work. Any error in --json: no card and no changes (nothing drawn), exit 0. Standard
library only.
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
import offers  # noqa: E402
import trials  # noqa: E402
import units  # noqa: E402

MIN_SCHEMA = offers.MIN_SCHEMA
RECENT = timedelta(days=1)     # without a session id: what the last day showed
MAX_CASES = 5
MAX_CHANGES = 10               # as check-opportunities shows Your changes
ACTIONS = ("apply", "undo", "not_now", "never", "allow", "trial", "keep", "drop")
CONSENT_KEY = "consent"        # the key of the consent card's buttons
EMPTY = {"card": None, "consent": None, "changes": []}


def session_id() -> str | None:
    return os.environ.get("CLAUDE_CODE_SESSION_ID") or None


def _this_session(records: list[dict], session: str | None, now: datetime) -> list[dict]:
    """Records made in this session; without its id, in the last day."""
    if session:
        return [r for r in records if r.get("session_id") == session]
    return [r for r in records if (t := offers.parse(r.get("ts"))) and now - t < RECENT]


# ---------------------------------------------------------------- the offer card


def _answered(conn, records: list[dict], key: str, since: str) -> bool:
    if conn.execute("SELECT 1 FROM decision WHERE opportunity_key = ?", (key,)).fetchone():
        return True
    t0 = offers.parse(since)
    return any(r.get("opportunity_key") == key and r.get("answer") and (offers.parse(r.get("ts")) or t0) >= t0
               for r in records)


def _cases(conn, key: str, opp: dict) -> tuple[list[dict], str | None]:
    """The evidence for each case, and how it was tested: a paired test's cases (each request replayed without the
    fix and with it), else the runs the opportunity rests on, newest first."""
    t = conn.execute("SELECT * FROM test_run WHERE kind = 'paired' AND opportunity_key = ? AND result NOT IN "
                     "('running', 'error') ORDER BY started DESC LIMIT 1", (key,)).fetchone()
    if t:
        d = json.loads(t["details"] or "{}")
        out = []
        for c in (d.get("results") or [])[:MAX_CASES]:
            def said(arm: dict) -> str:
                parts = [f"{arm['failed_calls']:g} failed calls" if arm.get("failed_calls") is not None else None,
                         f"{arm['turns']:g} turns" if arm.get("turns") is not None else None,
                         {True: "test passed", False: "test failed"}.get(arm.get("check_ok"))]
                return ", ".join(p for p in parts if p) or "-"
            out.append({"ref": str(c.get("run") or ""), "when": "",
                        "text": f"without the fix: {said(c.get('without') or {})} · with it: {said(c.get('with') or {})}"})
        how = (f"Replayed {len(d.get('results') or [])} of your past requests in a copy of the repository, each without "
               f"the fix and with it, on {(t['started'] or '')[:10]}: {d.get('text') or t['result']}")
        return out, how
    keys = opp.get("run_keys") or []
    keys = json.loads(keys) if isinstance(keys, str) else keys
    if not keys:
        return [], None
    marks = ",".join("?" for _ in keys)
    rows = conn.execute(f"SELECT run_key, day, step_ins, active_s, errors FROM run WHERE run_key IN ({marks}) "
                        "ORDER BY start_ts DESC LIMIT ?", (*keys, MAX_CASES)).fetchall()
    return [{"ref": r["run_key"], "when": r["day"],
             "text": f"{units.fmt_step_ins(r['step_ins'])} · {r['errors']} error{'' if r['errors'] == 1 else 's'} · "
                     f"{units.fmt_time(r['active_s'])}"} for r in rows], None


def offer_card(conn, data: Path, session: str | None, now: datetime) -> dict | None:
    records = offers.shown(conn, data)
    started = sorted(_this_session([r for r in records if r.get("surface") == "session_start"], session, now),
                     key=lambda r: str(r.get("ts")))
    if not started:
        return None
    shown = started[-1]
    key = shown["opportunity_key"]
    if _answered(conn, records, key, shown["ts"]):
        return None
    draft = offers.newest_draft(conn, key)
    if draft is not None and draft["applied_ts"]:
        return None
    t = trials.of_key(conn, key)
    if t is not None and t["status"] == "active":
        return trial_card(t, shown.get("ref") or key, now, units.cost_unit(conn))
    row = conn.execute("SELECT * FROM opportunity WHERE opportunity_key = ?", (key,)).fetchone()
    opp = dict(row) if row else json.loads(draft["opportunity"]) if draft is not None else None
    if opp is None:
        return None
    f = conn.execute("SELECT * FROM fix_forecast WHERE opportunity_key = ?", (key,)).fetchone()
    ready = offers.ready_draft(draft)
    ref = shown.get("ref") or key
    parts = offers.card_parts(opp, f, offers.test_of(conn, key), ref, ready, units.cost_unit(conn))
    change = None
    if ready:
        fix = json.loads(draft["fix"] or "{}")
        change = {"fix_type": fix.get("fix_type"), "target": draft["target"], "reason": fix.get("reason") or "",
                  "diff": draft["diff"], "conflicts": json.loads(draft["conflicts"] or "[]")}
    cases, how = _cases(conn, key, opp)
    return {"kind": "offer", "key": key, **parts, "change": change, "cases": cases, "how_tested": how,
            "trial": ready and trials.why_not(conn, draft) is None}


def trial_card(t: dict, ref: str, now: datetime, cost_unit: str = "dollars") -> dict | None:
    """The result of a 2-week trial (#19) once it is due, with Keep and Drop; nothing while it runs."""
    if not trials.due(t, now):
        return None
    return {"kind": "trial", "key": t["opportunity_key"], "ref": ref,
            "head": f"Parkho · trial result · {Path(t['repo']).name}", "title": trials.result_text(t, cost_unit),
            "text": t["text"], "verdict": t["verdict"] or "Measuring"}


def consent_card(conn, data: Path, session: str | None, now: datetime) -> dict | None:
    """The one-time question about background tests, as its own small card: while the session-start hook asked it on
    the band in this session, it is unanswered and background tests are still off."""
    if offers.consent_answer(conn, data) or offers.background_limit(conn) > 0:
        return None
    asked = _this_session([r for r in offers.asked_records(conn, data) if r.get("surface") == "band"], session, now)
    if not asked:
        return None
    n = int(asked[-1].get("weekly") or offers.PROPOSED_WEEKLY)
    return {"kind": "consent", "key": CONSENT_KEY, "head": "Parkho · test fixes in the background?",
            "title": offers.consent_question(n), "weekly": n}


# ---------------------------------------------------------------- the verdict card ("Your fix helps")


HEADS = {"Helps": "helps", "Hurts": "makes things worse", "No effect": "made no difference"}


def _a_month(n: float) -> str:
    return f"~{offers._n(abs(n))} {'fewer' if n >= 0 else 'more'} step-in{'' if round(abs(n), 1) == 1 else 's'} a month"


def verdict_card(conn, data: Path, session: str | None, now: datetime) -> dict | None:
    import scorecard
    import verdicts
    told = _this_session([dict(r) for r in conn.execute("SELECT change_id, verdict, ts, session_id FROM verdict_seen")]
                         + hook_io.pending_records(data, verdicts.TABLE), session, now)
    told = [r for r in told if r.get("verdict") in HEADS]
    if not told:
        return None
    newest = max(str(r.get("ts")) for r in told)
    seen = next(r for r in told if str(r.get("ts")) == newest)
    c = conn.execute("SELECT * FROM setup_change WHERE id = ?", (seen["change_id"],)).fetchone()
    rows = {r["measure"]: dict(r) for r in conn.execute("SELECT * FROM change_score WHERE change_id = ?",
                                                        (seen["change_id"],))}
    if c is None or not rows:
        return None
    verdict = next(iter(rows.values()))["verdict"]
    if verdict not in HEADS:
        return None
    step = rows.get("step_ins") or {}
    tiles = []
    if step.get("actual") is not None:
        tiles.append({"label": "So far", "value": _a_month(step["actual"])})
    if step.get("predicted") is not None:
        tiles.append({"label": "Predicted", "value": _a_month(step["predicted"])})
    if step.get("control_before") is not None and step.get("control_after") is not None:
        tiles.append({"label": "Other runs", "value": f"{scorecard.num(round(step['control_before'], 1))} → "
                                                      f"{scorecard.num(round(step['control_after'], 1))} step-ins a run"})
    who = "Your fix" if c["source"] == "parkho_fix" else "Your change"
    any_row = next(iter(rows.values()))
    return {"kind": "verdict", "verdict": verdict, "change_id": c["id"],
            "head": f"Parkho · {who.lower()} {HEADS[verdict]}",
            "title": f"{who} {HEADS[verdict]}: {verdicts._name(c)}",
            "tiles": tiles, "per_run": scorecard.per_run(rows, units.cost_unit(conn)),
            "runs": f"{any_row['n_before']} runs before, {any_row['n_after']} after"}


# ---------------------------------------------------------------- Your changes


def changes(conn) -> list[dict]:
    """Your changes in the scorecard's order (Hurts, Helps by benefit, Measuring, No effect, ...), at most 10, each
    with a progress figure while Measuring and the Roll back or Archive row the scorecard proposed, if any."""
    import scorecard
    proposals = {r["subject"][len("score:"):]: (r["opportunity_key"], r["fix_type"]) for r in conn.execute(
        "SELECT opportunity_key, fix_type, subject FROM opportunity WHERE fix_type IN ('archive', 'rollback') "
        "AND subject LIKE 'score:%'")}
    cu = units.cost_unit(conn)
    out = []
    for cs, rows in scorecard.your_changes(conn)[:MAX_CHANGES]:
        c = cs[0]
        head, by = scorecard.heading(cs)
        any_row = next(iter(rows.values()), None)
        verdict = None if any_row is None or any_row["broad"] else any_row["verdict"]
        progress = None
        if verdict == scorecard.MEASURING:
            left, done = any_row["runs_left"], any_row["n_after"]
            progress = {"value": done, "max": done + left, "text": f"{done} of about {done + left} runs"} \
                if left is not None else {"value": None, "max": None, "text": f"{done} runs after so far"}
        action = None
        if c["opportunity_key"] in proposals:
            key, kind = proposals[c["opportunity_key"]]
            action = {"label": "Roll back" if kind == "rollback" else "Archive", "key": key}
        out.append({"id": c["id"][:8], "when": str(c["ts"])[:10], "head": head, "scope": c["scope"], "by": by,
                    "verdict": verdict, "lines": (scorecard.entry_lines(rows, c["scope"], cu) if rows else
                    ["not scored yet (scored at the next digest)"])
                    + [x for x in [scorecard.tested_without(conn, c["opportunity_key"])] if x],
                    "progress": progress, "action": action})
    return out


# ---------------------------------------------------------------- the view


def view(data: Path, session: str | None) -> dict:
    conn = hook_io.open_store(data, min_schema=MIN_SCHEMA)
    if conn is None:
        return dict(EMPTY)
    try:
        now = offers.utc_now()
        card = consent = None
        if hook_io.help_on(conn):
            card = offer_card(conn, data, session, now) or verdict_card(conn, data, session, now)
            consent = consent_card(conn, data, session, now)
        return {"card": card, "consent": consent, "changes": changes(conn)}
    finally:
        conn.close()


# ---------------------------------------------------------------- the buttons


def act(data: Path, action: str, key: str, session: str | None) -> dict:
    if key == CONSENT_KEY:
        if action not in ("allow", "not_now"):
            return {"ok": False, "text": "The consent card answers Allow or Not now."}
        conn = hook_io.open_store(data, min_schema=MIN_SCHEMA)
        try:
            asked = offers.asked_records(conn, data) if conn is not None else []
        finally:
            if conn is not None:
                conn.close()
        weekly = next((int(r.get("weekly") or 0) for r in reversed(asked)), 0) or offers.PROPOSED_WEEKLY
        if not offers.record_consent(data, action, "band", session, weekly):
            return {"ok": False, "text": "Parkho is busy updating its store; try again in a moment."}
        return {"ok": True, "text": f"Allowed: Parkho tests fixes in the background, up to {weekly} sessions a week. "
                                    "/parkho:settings changes it." if action == "allow" else
                "Not now: Parkho won't ask again. /parkho:settings turns background tests on."}
    if action == "allow":
        return {"ok": False, "text": "Allow answers the consent card only."}
    if action in ("not_now", "never"):
        t = offers.utc_now()
        # A row's key is (opportunity, second): the answer goes after the offer it answers, even within its second
        prior = [p for r in hook_io.pending_records(data, offers.TABLE)
                 if r.get("opportunity_key") == key and (p := offers.parse(r.get("ts")))]
        if prior and max(prior) >= t.replace(microsecond=0):
            t = max(prior) + timedelta(seconds=1)
        rec = {"opportunity_key": key, "ts": offers.iso(t), "session_id": session, "surface": "band",
               "answer": action, "answer_ts": offers.iso(t),
               "snooze_until": offers.iso(t + offers.SNOOZE) if action == "not_now" else None}
        if not hook_io.append_pending(data, offers.TABLE, rec):
            return {"ok": False, "text": "Parkho is busy updating its store; try again in a moment."}
        return {"ok": True, "text": "Not now: Parkho won't offer this again for 7 days." if action == "not_now" else
                "Ignored: Parkho won't suggest this again."}
    import applier
    from ingest import NewerStore, StoreNeedsUpgrade, connect
    try:
        conn = connect(data, upgrade=False)
    except (NewerStore, StoreNeedsUpgrade) as e:
        return {"ok": False, "text": f"Parkho's store needs a digest first ({e}); /parkho:apply works meanwhile."}
    try:
        d = offers.newest_draft(conn, key)
        if d is None:
            return {"ok": False, "text": "Parkho has no proposed fix for this yet; /parkho:apply-fix writes one with you."}
        ok, text, path = applier.act(conn, data, d, offers.ref_of(conn, key), action, "band")
    finally:
        conn.close()
    if ok and action in ("apply", "keep"):
        text = "Applied. Parkho measures it on your next runs like these."
    elif ok and action == "undo":
        text = f"Undone: {path} is back as it was."
    elif ok and action == "trial":
        text = ("Trying it for 2 weeks: added at session start in this repository, left out of 1 session in 5 at "
                "random. No file written.")
    elif ok and action == "drop":
        text = "Dropped: the trial ended and nothing was written."
    return {"ok": ok, "text": text, "path": path}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--json", action="store_true", help="print the card and Your changes")
    ap.add_argument("--band", action="store_true", help="with --json: the band reads it (touches <store>/.band)")
    ap.add_argument("--act", choices=ACTIONS)
    ap.add_argument("--key")
    ap.add_argument("--data", type=Path, default=None)
    a = ap.parse_args(argv)
    data = a.data or hook_io.default_data_dir()
    if a.act:
        if not a.key:
            ap.error("--act needs --key")
        try:
            out = act(data, a.act, a.key, session_id())
        except Exception as e:  # noqa: BLE001 (said on the band, never a traceback)
            out = {"ok": False, "text": f"Parkho could not do that: {type(e).__name__}: {e}"}
    else:
        if a.band:
            offers.mark_band(data)
        try:
            out = view(data, session_id())
        except Exception:  # noqa: BLE001 (a store being rebuilt, a locked file: nothing drawn)
            out = dict(EMPTY)
    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
