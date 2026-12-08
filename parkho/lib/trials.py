"""Trial mode (#19): try a drafted CLAUDE.md line for 2 weeks without writing it, against sessions left out at random.

  Try for 2 weeks   the second action on a fix offer (/parkho:apply <key> trial, or the band's button), only for a
                    ready CLAUDE.md-style text fix (claude_md, use_what_you_have) of at most 5 lines and room()
                    characters (rule 5 of #1's 600, less the CONTEXT line that labels it), whose opportunity has a
                    repository, and
                    only while no other trial is active there. Nothing is written to a file.
  each session      hooks/offer.py, at every session start in that repository (startup, resume, clear, compact), adds
                    the text to Claude's context (additionalContext), except in 1 session in 5, left out at random by a
                    stable hash of the session id (hook_io.held_back), so a resumed session gets the same answer. Each
                    session's assignment is appended once to pending/trial_assignment.jsonl and imported by the digest.
                    A session whose assignment could not be recorded gets nothing (as with offers).
  the result        at every rollup (score), the runs of the assigned sessions only, with it against left out, on the
                    scorecard's primary measures for the fix's signal and its guards, with sequential.py's always-valid
                    range: Helps, Hurts, No effect or Measuring. Every run of an assigned session counts (intention to
                    treat), never only those a matcher picks, which the fix itself could change.
  the card          due after 14 days, or sooner once the verdict is Helps, Hurts or No effect (due): the session-start
                    line and the band show it once with Keep (applies the stored diff through /parkho:apply: the undo
                    copy, the decision, the scorecard) or Drop (ends it; nothing written, the fix not offered again).
                    The developer can end a trial at any time with Drop. A trial nobody answers ends by itself 14 days
                    after it was due (expired, as Drop).

Hooks import this module: standard library, hook_io and offers only at import time.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import hook_io

TABLE = "trial_assignment"
FIELDS = ("trial_id", "session_id", "included", "ts")
LEAVE_OUT = 0.2                  # 1 session in 5 does without it
DAYS = timedelta(days=14)
EXPIRE_AFTER = timedelta(days=14)  # unanswered this long after it was due: ended as dropped
MAX_LINES, MAX_CHARS = hook_io.CONTEXT_LINES, hook_io.CONTEXT_CHARS  # #1 rule 5, with CONTEXT counted in
TRIAL_TYPES = ("claude_md", "use_what_you_have")
DECIDED = ("Helps", "Hurts", "No effect")
# On the text's first line, so the preamble costs no line of the 5
CONTEXT = "Parkho: a CLAUDE.md line the user is trying here for 2 weeks; follow it as CLAUDE.md: "


def room() -> int:
    """Characters a trial's text may have: rule 5's 600 less the preamble it is added with."""
    return MAX_CHARS - len(CONTEXT)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(t: datetime) -> str:
    return t.isoformat(timespec="seconds")


def _parse(ts) -> datetime | None:
    if not ts:
        return None
    try:
        t = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def over_cap(text: str) -> str | None:
    """Why the text is too long to add at session start, or None."""
    lines = [x for x in str(text).strip("\n").splitlines()]
    if len(lines) > MAX_LINES:
        return f"it has {len(lines)} lines; a trial adds at most {MAX_LINES}"
    if len(str(text).strip("\n")) > room():
        return f"it has {len(str(text).strip())} characters; a trial adds at most {room()}"
    return None


def left_out(trial_id: str, session_id: str) -> bool:
    return hook_io.held_back(session_id, "trial", trial_id, LEAVE_OUT)


def due(t, now: datetime | None = None) -> bool:
    """An active trial whose result card is due: 14 days are over, or the verdict is already clear."""
    if t["status"] != "active":
        return False
    ends = _parse(t["ends"])
    return t["verdict"] in DECIDED or bool(ends and (now or _now()) >= ends)


def _inside(path: str, root: str) -> bool:
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
        return True
    except (ValueError, OSError):
        return False


# ---------------------------------------------------------------- read-only (hooks, the card)


def active(conn) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM trial WHERE status = 'active' ORDER BY started")]


def of_key(conn, key: str) -> dict | None:
    row = conn.execute("SELECT * FROM trial WHERE opportunity_key = ? ORDER BY started DESC LIMIT 1", (key,)).fetchone()
    return dict(row) if row else None


def for_cwd(conn, cwd: str | None) -> dict | None:
    """The active trial of the repository this folder is in, or None."""
    if not cwd:
        return None
    return next((t for t in active(conn) if _inside(cwd, t["repo"])), None)


def why_not(conn, d) -> str | None:
    """Why this draft cannot be tried for 2 weeks, or None when it can."""
    if not d or d["status"] != "ready" or d["applied_ts"] or not d["fix"]:
        return "only a ready fix that is not applied can be tried"
    fix = json.loads(d["fix"])
    if fix.get("fix_type") not in TRIAL_TYPES:
        return "only a CLAUDE.md line can be tried for 2 weeks"
    cap = over_cap(fix.get("text") or "")
    if cap:
        return cap
    repo = (json.loads(d["opportunity"] or "{}") or {}).get("repo")
    if not repo:
        return "a trial runs in one repository, and this fix has none"
    for t in active(conn):
        if t["opportunity_key"] == d["opportunity_key"]:
            return "this fix is already being tried"
        if _inside(repo, t["repo"]) or _inside(t["repo"], repo):
            return f"another fix is already being tried in {Path(t['repo']).name} (one trial at a time per repository)"
    return None


def session_context(conn, data: Path, hook: dict) -> str | None:
    """For hooks/offer.py: the text to add at this session's start, or None (no trial here, left out at random, or
    the assignment could not be recorded). Records the assignment once per session."""
    t = for_cwd(conn, hook.get("cwd"))
    sid = str(hook.get("session_id") or "")
    if t is None or not sid:
        return None
    included = not left_out(t["id"], sid)
    rec = {"trial_id": t["id"], "session_id": sid, "included": int(included), "ts": _iso(_now())}
    known = conn.execute("SELECT 1 FROM trial_assignment WHERE trial_id = ? AND session_id = ?",
                         (t["id"], sid)).fetchone()
    if not known and not hook_io.append_pending(
            data, TABLE, rec, unless=lambda p: any(r.get("trial_id") == t["id"] and r.get("session_id") == sid
                                                   for r in p)):
        if not any(r.get("trial_id") == t["id"] and r.get("session_id") == sid
                   for r in hook_io.pending_records(data, TABLE)):
            return None  # not recorded: the session does without it, and is not counted
    return CONTEXT + t["text"].strip("\n") if included else None


# ---------------------------------------------------------------- writers (/parkho:apply, the band, the digest)


def start(conn, d) -> dict:
    """Starts a trial of a ready draft. Raises ValueError(why) when it cannot be tried."""
    why = why_not(conn, d)
    if why:
        raise ValueError(why)
    t0 = _now()
    row = {"id": f"tr{uuid.uuid4().hex[:10]}", "opportunity_key": d["opportunity_key"], "version": d["version"],
           "repo": json.loads(d["opportunity"])["repo"], "text": json.loads(d["fix"])["text"].strip("\n"),
           "started": _iso(t0), "ends": _iso(t0 + DAYS), "status": "active"}
    conn.execute(f"INSERT INTO trial ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))
    return row


def end(conn, t: dict, status: str) -> None:
    conn.execute("UPDATE trial SET status = ?, ended_ts = ? WHERE id = ?", (status, _iso(_now()), t["id"]))


def record(conn, data: Path) -> int:
    """For the digest: imports the hooks' assignments, and ends trials nobody answered long after they were due."""
    n = hook_io.import_pending(conn, data, TABLE, FIELDS, required=FIELDS)
    now = _now()
    for t in active(conn):
        ends = _parse(t["ends"])
        if ends and now >= ends + EXPIRE_AFTER:
            end(conn, t, "expired")
    return n


def score(conn, runs: list[dict], steps: dict, commands: dict, errors: dict, stamp: str) -> None:
    """For the rollup: each active trial's result from its random assignments only (see the module's docstring)."""
    import opportunities
    import scorecard as sc
    import sequential as sq
    trials = active(conn)
    if not trials:
        return
    _, tokens = sc.run_models_and_tokens(conn)
    by_key = {r["run_key"]: r for r in runs}
    by_session: dict[str, list[dict]] = {}
    for r in runs:
        by_session.setdefault(r["session_id"], []).append(r)
    for t in trials:
        arms: dict[int, list[dict]] = {0: [], 1: []}
        sessions = {0: 0, 1: 0}
        for a in conn.execute("SELECT session_id, included FROM trial_assignment WHERE trial_id = ?", (t["id"],)):
            mine = [r for r in by_session.get(a["session_id"], []) if r["repo"] and _inside(r["repo"], t["repo"])]
            sessions[int(a["included"])] += 1
            arms[int(a["included"])] += [dict(r, _tokens=tokens.get(r["run_key"], 0)) for r in mine]
        draft = conn.execute("SELECT opportunity FROM fix_draft WHERE opportunity_key = ? AND version = ?",
                             (t["opportunity_key"], t["version"])).fetchone()
        opp = json.loads(draft["opportunity"]) if draft else {}
        signal = opp.get("signal")
        ctx = opportunities.match_context(signal, opp.get("subject") or "", opp.get("repo"), opp.get("run_keys") or [],
                                          by_key, steps, commands, errors) if signal else None
        prim = sc.primaries(signal)
        if ctx is None and set(prim) & {"error_family", "blocked_calls", "typed_again"}:
            prim = ("step_ins", "struggle")
        guards = tuple(g for g in sc.GUARDS if g not in prim)
        # the three units the result is said in are measured too; only the primaries and guards decide the verdict
        measures = list(dict.fromkeys(prim + guards + ("step_ins", "dollars", "time")))
        data = {}
        for m in measures:
            data[m] = tuple([(v, *sc._features(r, steps.get(r["run_key"], [])))
                             for r in arms[k] if (v := sc.run_value(m, r, steps.get(r["run_key"], []), ctx)) is not None]
                            for k in (0, 1)) + ([], [])
        better = {m: sc.MEASURES[m][2] for m in measures}
        shares = {m for m in measures if sc.MEASURES[m][1] == "share"}
        verdict, decided, results, _ = sq.judge(data, better, shares, prim, guards, min_runs=sc.MIN_RUNS,
                                                no_effect_runs=sc.NO_EFFECT_RUNS, n_before=len(arms[0]),
                                                n_after=len(arms[1]))
        rnd = lambda x: None if x is None else round(x, 4)  # noqa: E731
        result = {"sessions_with": sessions[1], "sessions_without": sessions[0], "runs_with": len(arms[1]),
                  "runs_without": len(arms[0]), "decided_by": decided, "primary": list(prim),
                  "measures": {m: {"role": "primary" if m in prim else "guard" if m in guards else "measure",
                                   "with": rnd(results[m]["after"]), "without": rnd(results[m]["before"]),
                                   "effect": rnd(results[m]["effect"]), "low": rnd(results[m]["low"]),
                                   "high": rnd(results[m]["high"])} for m in measures}}
        conn.execute("UPDATE trial SET verdict = ?, result = ?, computed_ts = ? WHERE id = ?",
                     (verdict, json.dumps(result), stamp, t["id"]))


# ---------------------------------------------------------------- words


UNIT_TIME = " of Claude's time"
HEADS = {"Helps": "helped", "Hurts": "made things worse", "No effect": "made no difference",
         "Measuring": "is not clear yet"}


def result_text(t: dict, cost_unit: str = "dollars") -> str:
    """The result in two sentences: the verdict, then per run with it and left out, in Parkho's three units in their
    order (units.py): step-ins, then cost at API prices (tokens when unpriced or chosen), then Claude's time."""
    import units
    res = json.loads(t.get("result") or "{}")
    verdict = t.get("verdict") or "Measuring"
    n = (f"{res.get('runs_with', 0)} runs in {res.get('sessions_with', 0)} sessions with it, "
         f"{res.get('runs_without', 0)} runs in {res.get('sessions_without', 0)} sessions left out at random")
    measures = res.get("measures") or {}

    def pair(m: str):
        row = measures.get(m) or {}
        return (row["with"], row["without"]) if row.get("with") is not None and row.get("without") is not None \
            else None
    parts = []
    if (s := pair("step_ins")):
        parts.append(f"{units.fmt_step_ins(round(s[0], 1))} a run with it, {units._num(round(s[1], 1))} without")
    d, tok = pair("dollars"), pair("cost")
    if d and cost_unit != "tokens":
        parts.append(f"{units.fmt_dollars(d[0])} with it, {units.fmt_dollars(d[1]).removesuffix(' at API prices')} "
                     "without")
    elif tok:
        parts.append(f"{units.fmt_tokens(tok[0])} with it, {units.fmt_tokens(tok[1]).removesuffix(' tokens')} without")
    if (sec := pair("time")):
        parts.append(f"{units.fmt_time(sec[0])} with it, "
                     f"{units.fmt_time(sec[1]).removesuffix(UNIT_TIME)} without")
    said = f" Per run: {'; '.join(parts)}." if parts else ""
    return f"The 2-week trial {HEADS.get(verdict, verdict)} ({n}).{said}"
