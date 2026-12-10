"""L3: groups one transcript file's L2 events into turns. Pure: events in, turns out.

A turn opens at each of your prompts or slash commands, or at a notice (Claude Code continuing on its own,
for example when a background task finishes). Everything until the next opener belongs to that turn.
"""
from __future__ import annotations

import json
from collections import Counter
from datetime import datetime

from extract import EXTRACTOR_VERSION, similarity
from units import approved_by_you

OPENERS = ("prompt", "slash", "notice")
IDLE_GAP_S = 300            # a gap longer than this counts as this much active time (capped, not dropped)
ASK_AGAIN_WINDOW_S = 600    # a near-identical request within this window counts as asking again
ASK_AGAIN_SIMILARITY = 0.6
ASK_AGAIN_MIN_WORDS = 4     # "yes", "go on" are never compared
MAX_COMMAND_SEQ = 40

TURN_COLUMNS = (
    "seq", "opened_by", "opener_line", "start_line", "end_line", "start_ts", "end_ts", "duration_ms", "active_s",
    "tool_calls", "errors", "soft_errors", "same_call_failed_again", "same_error_again", "blocked", "rejected_by_you", "interrupts",
    "own_commands", "approved_by_you", "replies", "compactions", "subagents", "files_touched", "skills", "command_seq",
    "tokens_in", "tokens_out", "asked_again_of", "extractor_version",
)


def parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _new(seq: int, opener: str, e: dict) -> dict:
    return {
        "seq": seq, "opened_by": opener, "opener_line": e["line_no"] if opener != "start" else None,
        "start_line": e["line_no"], "end_line": e["line_no"], "duration_ms": None,
        "tool_calls": 0, "errors": 0, "soft_errors": 0, "blocked": 0, "rejected_by_you": 0, "interrupts": 0,
        "own_commands": 0, "approved_by_you": 0, "replies": 0, "compactions": 0, "subagents": 0, "tokens_in": 0,
        "tokens_out": 0,
        "_ts": [], "_paths": set(), "_skills": [], "_cmds": [], "_failed": Counter(), "_templates": Counter(),
        "_fp": e.get("fingerprint") if opener in ("prompt", "slash") else None, "_words": e.get("words") or 0,
    }


def _add(t: dict, e: dict) -> None:
    t["end_line"] = max(t["end_line"], e["line_no"], e.get("result_line") or 0)
    if e.get("ts"):
        t["_ts"].append(e["ts"])
    k = e["kind"]
    for skill in (e.get("skill"), e.get("attribution_skill")):
        if skill and skill not in t["_skills"]:
            t["_skills"].append(skill)
    if k == "tool_call":
        t["tool_calls"] += 1
        status = e.get("status")
        if status == "error":
            t["soft_errors" if e.get("soft_error") else "errors"] += 1
            if e.get("input_hash"):
                t["_failed"][e["input_hash"]] += 1
            if e.get("error_template_id") and not e.get("soft_error"):
                t["_templates"][e["error_template_id"]] += 1
        elif status == "blocked":
            t["blocked"] += 1
        elif status == "rejected_by_you":
            t["rejected_by_you"] += 1
        if approved_by_you(e):
            t["approved_by_you"] += 1
        if e.get("tool") in ("Agent", "Task"):
            t["subagents"] += 1
        if e.get("command_class") and (not t["_cmds"] or t["_cmds"][-1] != e["command_class"]):
            t["_cmds"].append(e["command_class"])
        if e.get("paths"):
            t["_paths"].update(json.loads(e["paths"]))
    elif k == "interrupt":
        t["interrupts"] += 1
    elif k == "own_command":
        t["own_commands"] += 1
    elif k == "reply":
        t["replies"] += 1
    elif k == "compaction":
        t["compactions"] += 1
    elif k == "turn_end":
        t["duration_ms"] = e.get("duration_ms")
    elif k == "usage":
        t["tokens_in"] += e.get("tokens_in") or 0
        t["tokens_out"] += e.get("tokens_out") or 0


def _finish(t: dict) -> None:
    times = sorted(x for x in (parse_ts(s) for s in t["_ts"]) if x)
    t["start_ts"] = times[0].isoformat() if times else None
    t["end_ts"] = times[-1].isoformat() if times else None
    t["active_s"] = round(sum(min((b - a).total_seconds(), IDLE_GAP_S) for a, b in zip(times, times[1:])))
    if t["duration_ms"] is None and times:
        t["duration_ms"] = round((times[-1] - times[0]).total_seconds() * 1000)
    t["same_call_failed_again"] = sum(1 for n in t["_failed"].values() if n >= 2)
    t["same_error_again"] = sum(1 for n in t["_templates"].values() if n >= 2)
    t["files_touched"] = len(t["_paths"])
    t["skills"] = json.dumps(t["_skills"]) if t["_skills"] else None
    t["command_seq"] = json.dumps(t["_cmds"][:MAX_COMMAND_SEQ]) if t["_cmds"] else None
    t["extractor_version"] = EXTRACTOR_VERSION


def _asked_again(turns: list[dict]) -> None:
    asks = [t for t in turns if t["_fp"] and t["_words"] >= ASK_AGAIN_MIN_WORDS]
    for i, t in enumerate(asks):
        t_start = parse_ts(t["start_ts"])
        for prev in reversed(asks[max(0, i - 3):i]):
            p_start = parse_ts(prev["start_ts"])
            if not t_start or not p_start or (t_start - p_start).total_seconds() > ASK_AGAIN_WINDOW_S:
                continue
            if similarity(t["_fp"], prev["_fp"]) >= ASK_AGAIN_SIMILARITY:
                t["asked_again_of"] = prev["seq"]
                break


def build_turns(events: list[dict]) -> tuple[list[dict], list[tuple[int, int, int]]]:
    """Turns for one file's events (ordered by line_no, block), and (turn seq, line_no, block) per event."""
    turns: list[dict] = []
    assign: list[tuple[int, int, int]] = []
    cur: dict | None = None
    for e in events:
        if e["kind"] in OPENERS or cur is None:
            cur = _new(len(turns) + 1, e["kind"] if e["kind"] in OPENERS else "start", e)
            turns.append(cur)
        _add(cur, e)
        assign.append((cur["seq"], e["line_no"], e["block"]))
    for t in turns:
        _finish(t)
        t.setdefault("asked_again_of", None)
    _asked_again(turns)
    return [{k: t.get(k) for k in TURN_COLUMNS} for t in turns], assign
