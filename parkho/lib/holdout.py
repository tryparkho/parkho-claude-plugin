"""Eval 4 (#8): Parkho's own help, measured by holding it back at random.

The in-turn hooks (fix_memory.py, session_note.py) hold back 1 in 10 deliveries while the holdout setting is on
(hook_io.held_back: a stable hash of session, kind and key). A held-back delivery is recorded in help_delivery with
held_back = 1 and Claude sees nothing. At every rollup this module compares the runs that got the help with the runs
where it was held back, into help_score:

  past-fix notes (fix_memory), one case per session and lesson: the run holding the failure the note was for
    steps_to_fix     Claude's tool calls from the failure until the same command class passed in that run
                     (a run where it never passed is left out of this measure; fixed_in_run counts it)
    seconds_to_fix   seconds from the failure to that pass
    fixed_in_run     share of cases where the same command class passed later in that run
    same_error_again the same error (its family) again later in that run
    done_right       the run's last check passed
  session-start notes (session_note), one case per session: the session's first run that started after the note
    steps_before_edit, asked_again, and dead_end_again (that run ran a command a past fix in this repository lists
    as tried and did not help)

Spec note: "turns" in the ticket are counted as Claude's steps (tool calls). In this store a turn opens at your
prompt, so Claude fixing an error on its own takes 0 turns, which would compare nothing.

Statistics and thresholds are the scorecard's (scorecard.compare and scorecard.verdict): the difference with - without
in medians (or shares), a 90% bootstrap interval, and Not enough runs yet below 5 cases in either arm. Hurts (a
primary or a guard worse beyond its interval) becomes one opportunity row proposing to turn that help off, through
/parkho:apply-fix. Nothing is ever switched off here.
"""
from __future__ import annotations

import json
from collections import defaultdict

import hook_io
import scorecard as sc
from extract import redact
from lessons import _failure, key as lesson_key
from turns import parse_ts

# kind: (words, the sentence's primary measure, guards)
KINDS = {
    "fix_memory": ("Past-fix notes", ("steps_to_fix",), ("fixed_in_run", "same_error_again", "done_right")),
    "session_note": ("Session-start notes", ("steps_before_edit",), ("asked_again", "dead_end_again")),
}
MEASURES = {  # (words, "median" or "share", +1 when higher is better, -1 when lower is)
    "steps_to_fix": ("steps to fix", "median", -1),
    "seconds_to_fix": ("seconds to fix", "median", -1),
    "fixed_in_run": ("fixed in that run", "share", +1),
    "same_error_again": ("same error again", "median", -1),
    "done_right": ("done right (last check passed)", "share", +1),
    "steps_before_edit": ("steps before the first edit", "median", -1),
    "asked_again": ("asked again", "median", -1),
    "dead_end_again": ("ran a command that did not help before", "share", -1),
}
ORDER = {"fix_memory": ("steps_to_fix", "seconds_to_fix", "fixed_in_run", "same_error_again", "done_right"),
         "session_note": ("steps_before_edit", "asked_again", "dead_end_again")}
SLACK_S = 5  # a failure's tool call is logged a few seconds before the hook that answered it ran


# ---------------------------------------------------------------- one case per delivery


def _cases(conn) -> dict[str, dict[tuple, dict]]:
    """The first delivery per session and key (fix_memory) or per session (session_note)."""
    out: dict[str, dict[tuple, dict]] = defaultdict(dict)
    for d in conn.execute("SELECT * FROM help_delivery ORDER BY ts"):
        unit = (d["session_id"], d["key"]) if d["kind"] == "fix_memory" else (d["session_id"],)
        if d["kind"] in KINDS and unit not in out[d["kind"]]:
            out[d["kind"]][unit] = dict(d)
    return out


def fix_values(d: dict, runs: list[dict], steps: dict, errors: dict[int, str]) -> tuple[str, dict] | None:
    """(run_key, values) for a past-fix delivery, given its session's runs: the failure it answered, found by its
    lesson key and time."""
    at = parse_ts(d["ts"])
    best = None
    for r in runs:  # the session's own runs
        calls = [e for e in steps.get(r["run_key"], []) if e["kind"] == "tool_call" and e["agent_id"] is None]
        for i, e in enumerate(calls):
            family = _failure(e, errors)
            t = parse_ts(e["ts"])
            if not family or e["tool"] != "Bash" or not e["command_class"] or not t or not r["repo"]:
                continue
            if lesson_key(r["repo"], family, e["command_class"]) != d["key"]:
                continue
            late = (t - at).total_seconds()
            if late <= SLACK_S and (best is None or t > best[0]):
                best = (t, r, calls, i, family)
    if best is None:
        return None
    t, r, calls, i, family = best
    cls = calls[i]["command_class"]
    passed = next((j for j in range(i + 1, len(calls)) if calls[j]["tool"] == "Bash"
                   and calls[j]["command_class"] == cls and calls[j]["status"] == "ok"), None)
    later = calls[i + 1:passed + 1 if passed is not None else None]
    pass_t = parse_ts(calls[passed]["ts"]) if passed is not None else None
    return r["run_key"], {
        "steps_to_fix": float(passed - i) if passed is not None else None,
        "seconds_to_fix": (pass_t - t).total_seconds() if pass_t else None,
        "fixed_in_run": float(passed is not None),
        "same_error_again": float(sum(1 for e in later if _failure(e, errors) == family)),
        "done_right": None if r["last_check_ok"] is None else float(r["last_check_ok"]),
    }


def note_values(d: dict, runs: list[dict], steps: dict, commands: dict[int, str],
                dead_ends: dict[str, set[str]]) -> tuple[str, dict] | None:
    """(run_key, values) for a session-start note, given its session's runs: the first that started after it."""
    at = parse_ts(d["ts"])
    after = sorted((r for r in runs if parse_ts(r["start_ts"])
                    and (parse_ts(r["start_ts"]) - at).total_seconds() >= -SLACK_S), key=lambda r: r["start_ts"])
    if not after:
        return None
    r = after[0]
    dead = dead_ends.get(r["repo"] or "", set())
    ran = {redact(commands.get(e["command_template_id"], "")) for e in steps.get(r["run_key"], [])
           if e["kind"] == "tool_call" and e["tool"] == "Bash" and e["command_template_id"]}
    return r["run_key"], {
        "steps_before_edit": None if r["steps_before_edit"] is None else float(r["steps_before_edit"]),
        "asked_again": float(r["asked_again"]),
        "dead_end_again": float(bool(ran & dead)),
    }


# ---------------------------------------------------------------- scoring


def score(conn, runs: list[dict], steps: dict, commands: dict[int, str], errors: dict[int, str],
          stamp: str) -> list[dict]:
    """Fills help_score (call inside the rollup, after lessons). Returns a turn-it-off opportunity row for each help
    that Hurts, unless proactive help is already off."""
    dead_ends: dict[str, set[str]] = defaultdict(set)
    for row in conn.execute("SELECT repo, dead_ends FROM lesson"):
        dead_ends[row["repo"]] |= {d["what"] for d in json.loads(row["dead_ends"])}
    by_session: dict[str, list[dict]] = defaultdict(list)
    for r in runs:
        by_session[r["session_id"]].append(r)
    hurts = []
    for kind, cases in _cases(conn).items():
        arms: dict[int, list[tuple[str, dict]]] = {0: [], 1: []}
        for d in cases.values():
            mine = by_session.get(d["session_id"], [])
            got = fix_values(d, mine, steps, errors) if kind == "fix_memory" else \
                note_values(d, mine, steps, commands, dead_ends)
            if got:
                arms[int(d["held_back"])].append(got)
        with_, without = arms[0], arms[1]
        _, prim, guards = KINDS[kind]
        results = {}
        enough = len(with_) >= sc.MIN_RUNS and len(without) >= sc.MIN_RUNS
        for m in ORDER[kind]:
            vw = [v[m] for _, v in with_ if v[m] is not None]
            vo = [v[m] for _, v in without if v[m] is not None]
            if enough:
                results[m] = sc.compare(vo, vw, MEASURES[m][1], sc._seed(f"help\0{kind}\0{m}"))
            else:
                results[m] = (_stat(vo, m), _stat(vw, m), None, None)
        verdict, decided = _verdict(len(without), len(with_), results, prim, guards)
        for m in ORDER[kind]:
            b, a, low, high = results[m]
            conn.execute("INSERT INTO help_score (kind, measure, role, n_with, n_without, with_value, without_value, "
                         "low, high, verdict, decided_by, computed_ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                         (kind, m, "primary" if m in prim else "guard" if m in guards else "measure", len(with_),
                          len(without), _round(a), _round(b), low, high, verdict, decided, stamp))
        if verdict == sc.HURTS:
            hurts.append((kind, decided, results[decided], len(with_), len(without),
                          [k for k, _ in with_ + without]))
    off = conn.execute("SELECT value FROM setting WHERE key = 'proactive_help'").fetchone()
    return [] if off and off[0] == "off" else _proposals(hurts, runs)


def _stat(xs: list[float], m: str):
    if not xs:
        return None
    return sc.median(xs) if MEASURES[m][1] == "median" else sum(xs) / len(xs)


def _round(x):
    return None if x is None else round(x, 4)


def _direction(m: str, low, high) -> int:
    if low is None or not (low > 0 or high < 0):
        return 0
    better = MEASURES[m][2]
    return better if low > 0 else -better


def _verdict(n_without: int, n_with: int, results: dict, prim: tuple, guards: tuple) -> tuple[str, str | None]:
    """The scorecard's verdict rules, on these measures: without = before, with = after."""
    if n_without < sc.MIN_RUNS or n_with < sc.MIN_RUNS:
        return sc.NOT_ENOUGH, None
    for m in prim + guards:
        if _direction(m, *results[m][2:]) < 0:
            return sc.HURTS, m
    for m in prim:
        if _direction(m, *results[m][2:]) > 0:
            return sc.HELPS, m
    if n_with >= sc.NO_EFFECT_RUNS and all(sc._within(*results[m]) for m in prim):
        return sc.NO_EFFECT, prim[0]
    return sc.NOT_ENOUGH, None


def _proposals(hurts: list, runs: list[dict]) -> list[dict]:
    import opportunities
    b = opportunities.Builder({r["run_key"]: r for r in runs})
    for kind, m, res, n_with, n_without, run_keys in hurts:
        words = KINDS[kind][0].lower()
        summary = f"Parkho's own {words} made your runs worse: {line(m, res)} ({n_with} with, {n_without} held back)"
        key = b.add("setting", "help_hurts", f"help:{kind}", summary, run_keys, [], scope="global", repo="")
        if key:
            b.rows[key]["fix"] = (f"turn the {words} off: /parkho:settings proactive_help off (it also stops the other "
                                  "help Parkho gives Claude in a session); applied only through /parkho:apply-fix")
    return list(b.rows.values())


# ---------------------------------------------------------------- words (the scorecard tool)


def _num(m: str, x) -> str:
    if x is None:
        return "-"
    return f"{sc.num(round(x * 100, 1))}%" if MEASURES[m][1] == "share" else sc.num(round(x, 2))


def line(m: str, row) -> str:
    """"steps to fix: with 2, without 5 (90% interval of the difference -4 to -2)"."""
    if isinstance(row, tuple):
        without, with_, low, high = row
    else:
        without, with_, low, high = row["without_value"], row["with_value"], row["low"], row["high"]
    interval = f" (90% interval of the difference {_num(m, low)} to {_num(m, high)})" if low is not None else ""
    return f"{MEASURES[m][0]}: with {_num(m, with_)}, without {_num(m, without)}{interval}"


def headline(kind: str, rows: dict[str, dict]) -> str:
    """The one line per help: the verdict, and its primary measure with and without, with n."""
    words, prim, _ = KINDS[kind]
    r = rows[prim[0]]
    nw, nh, verdict = r["n_with"], r["n_without"], r["verdict"]
    if verdict == sc.NOT_ENOUGH:
        return f"{words}: {verdict} (with the note n={nw}; held back n={nh}, needs {sc.MIN_RUNS})" \
            if nh < sc.MIN_RUNS or nw < sc.MIN_RUNS else f"{words}: {verdict} (with the note n={nw}; held back n={nh})"
    w, h = _num(prim[0], r["with_value"]), _num(prim[0], r["without_value"])
    if kind == "fix_memory":
        said = (f"with the note, the same error was solved in a median of {w} steps (n={nw}); "
                f"without it (held back, n={nh}), {h} steps.")
    else:
        said = (f"with the note, Claude took a median of {w} steps before its first edit (n={nw}); "
                f"without it (held back, n={nh}), {h} steps.")
    return f"{words}: {verdict} · {said}"


def report(conn) -> list[str]:
    """The scorecard's section on Parkho's own help; empty when nothing was ever delivered."""
    rows: dict[str, dict[str, dict]] = defaultdict(dict)
    for r in conn.execute("SELECT * FROM help_score"):
        rows[r["kind"]][r["measure"]] = dict(r)
    if not rows:
        return []
    on = conn.execute("SELECT value FROM setting WHERE key = 'holdout'").fetchone()
    state = "on" if not on or on[0] != "off" else "off: nothing is held back now"
    out = [f"Parkho's own help, with it and held back at random (1 in {round(1 / hook_io.HOLD_BACK)}; holdout {state})"]
    for kind in KINDS:
        if kind not in rows:
            continue
        out.append(headline(kind, rows[kind]))
        for m in ORDER[kind]:
            r = rows[kind][m]
            if r["with_value"] is not None or r["without_value"] is not None:
                out.append(f"    {r['role']:<8} {line(m, r)}")
    return out
