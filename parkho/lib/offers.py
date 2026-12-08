"""Fix offers (#15): which one to show, the card's words, and the `offer` table.

One surface: at most one offer a day across the session-start offer (hooks/offer.py) and the end-of-task line
(hooks/nudge.py), never the same opportunity twice in 7 days, never a decided or snoozed one.

The card leads with step-ins, then cost at API prices, then Claude's time (units.py), and every gain is net of the fix's
own cost (forecast.py). An offer that was not tested says "Not tested yet" and its gain is a forecast from history
alone; a paired test's sentence replaces that line once there is one (forecast.paired_evidence, #16).

Hooks import this module, so it imports only the standard library, hook_io and units.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import hook_io
import units

TABLE = "offer"
FIELDS = ("opportunity_key", "ts", "session_id", "surface", "ref", "answer", "answer_ts", "snooze_until")
AGAIN_AFTER = timedelta(days=7)    # the same opportunity is not offered again within this
SNOOZE = timedelta(days=7)         # Not now
IGNORED_AFTER = timedelta(days=7)
MIN_REF = 4
# Rows about Parkho's own bookkeeping, not fixes to offer
NOT_OFFERED = {"no_effect", "hurts", "model_changed", "public_update", "unused_public_skill", "help_hurts"}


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
    snooze_until, answer}."""
    out = [dict(r) for r in conn.execute("SELECT opportunity_key, ts, surface, snooze_until, answer FROM offer")]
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


def card_parts(opp: dict, f, test: dict | None, ref: str, ready: bool, cost_unit: str = "dollars") -> dict:
    """The card's words, one field each, shared by the line, the text card and the band (lib/card.py): head, title,
    tiles [{label, value}] (Happens, Costs you, You'd gain), gain (the gain's first part, for the line), tested,
    command (the slash command, without its slash), ref and ready. `f` is its fix_forecast row (or None); `ready`: a
    draft /parkho:apply can write."""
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
            "tiles": tiles, "gain": gain, "tested": tested, "ref": ref, "ready": ready,
            "command": "parkho:apply" if ready else "parkho:apply-fix"}


def card(opp: dict, f, test: dict | None, ref: str, ready: bool, cost_unit: str = "dollars") -> tuple[str, str]:
    """(the short line, the card) for one offer: card_parts, in lines."""
    p = card_parts(opp, f, test, ref, ready, cost_unit)
    act = f"/{p['command']} {ref}"
    verb = "Apply with" if ready else "Draft it with"
    lines = [p["head"], p["title"]] + [f"{t['label']:<12} {t['value']}" for t in p["tiles"]] + [p["tested"],
                                                                                              f"{verb} {act}"]
    short = f"{p['head']}: {p['title']}." + (f" {p['gain']}{'' if test else ' (not tested yet)'}." if p["gain"] else "") \
        + f" {verb} `{act}`."
    return short, "\n".join(lines)


def ready_draft(draft) -> bool:
    return bool(draft) and draft["status"] == "ready" and not draft["applied_ts"] and bool(draft["diff"])


def test_of(conn, key: str) -> dict | None:
    """The paired test the card names (forecast.paired_evidence), read through the forecast row's test_id."""
    row = conn.execute("SELECT test_id FROM fix_forecast WHERE opportunity_key = ?", (key,)).fetchone()
    if not row or not row[0]:
        return None
    t = conn.execute("SELECT details FROM test_run WHERE id = ?", (row[0],)).fetchone()
    if not t:
        return None
    d = json.loads(t[0] or "{}")
    return {"cases": len(d.get("results") or []), "text": d.get("text") or ""}


# ---------------------------------------------------------------- the digest's side


def record(conn, data: Path) -> int:
    """Imports the hook's pending offers, then sets answers from your decisions (applied, dismissed, never) and
    `ignored` for an offer with none within 7 days. Returns the lines read."""
    n = hook_io.import_pending(conn, data, TABLE, FIELDS, required=("opportunity_key", "ts", "surface"))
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
