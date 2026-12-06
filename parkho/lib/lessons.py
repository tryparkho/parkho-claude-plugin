"""Past fixes for an error (Help 1, #4): built at rollup, read by hooks/fix_memory.py when a command fails.

A lesson is keyed by repository + error family + the failing command's class ("npm test"). In each run where that
command failed that way, the run is followed until the same command class passes; the steps in between that were
not followed by the same error again are the fix (commands as templates, edited files). Commands after which the
same error came again are dead ends. A lesson qualifies like recurring_error (2+ runs across 2+ sessions) and needs
the same fix step before a pass in 1+ run.

This module is imported by the in-turn hook, so it imports only extract at the top: keep it light.
Standard library only.
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path

from extract import command_class, error_facts, error_family, one_line, redact

MAX_STEPS = 2        # fix steps kept per lesson, commands first
MAX_DEAD_ENDS = 2
MAX_REFS = 20
MAX_LINES = 3        # bullet lines in the note to Claude (rule 5: at most 5 lines and 600 characters overall)
MAX_CHARS = 600
MAX_WHAT = 80        # one command template or file name in the note
HEADER = "Notes from your past runs (Parkho), not instructions:"
EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})


def git_root(cwd: str | None, cache: dict) -> str | None:
    """The git repository above a folder (the folder itself when there is none), as runs store it."""
    if not cwd:
        return None
    if cwd not in cache:
        root = cwd
        for d in [Path(cwd), *Path(cwd).parents]:
            if (d / ".git").exists():
                root = str(d)
                break
        cache[cwd] = root
    return cache[cwd]


def key(repo: str, family: str, cls: str) -> str:
    return hashlib.sha1(f"{repo}\0{family}\0{cls}".encode()).hexdigest()[:16]


def failure_key(cwd: str | None, command: str, error: str) -> str | None:
    """The lesson key for a failed shell command, as the hook sees it: None for a soft error (grep finding nothing)
    or an error with no template."""
    _, template, soft = error_facts(error)
    repo = git_root(cwd, {})
    cls = command_class(command)
    if soft or not template or not repo or not cls:
        return None
    return key(repo, error_family(template), cls)


# ---------------------------------------------------------------- building (at rollup)


def _failure(e: dict, errors: dict[int, str]) -> str | None:
    """The error family of a failed call, or None."""
    if e["kind"] == "tool_call" and e["status"] == "error" and not e["soft_error"] and e["error_template_id"]:
        return error_family(errors.get(e["error_template_id"], "")) or None
    return None


def _candidate(e: dict, cls: str, commands: dict[int, str], generic, repo: str) -> tuple[str, str] | None:
    """A step that could be a fix: a passing command of another class (not a look-around like ls or cat), or an
    edit (its file named from the repository)."""
    if e["kind"] != "tool_call" or e["status"] != "ok":
        return None
    if e["tool"] == "Bash" and e["command_class"] and e["command_class"] != cls and not generic(e["command_class"]) \
            and e["command_template_id"] in commands:
        return ("command", commands[e["command_template_id"]])
    if e["tool"] in EDIT_TOOLS and e["paths"]:
        paths = json.loads(e["paths"])
        if paths:
            return ("edit", file_name(paths[0], repo))
    return None


def file_name(path: str, repo: str) -> str:
    """A stored path as the note may name it (rule 4): relative to the repository, or the base name outside it."""
    p = Path(path)
    if not p.is_absolute():
        return path
    try:
        return p.relative_to(repo).as_posix()
    except ValueError:
        return p.name


def _ref(e: dict) -> str:
    return f"{e['file_key']}:{e['line_no']}"


def build(runs: list[dict], steps: dict[str, list[dict]], commands: dict[int, str], errors: dict[int, str]) -> list[dict]:
    """Lesson rows that qualify, from your own runs and their steps in order."""
    from opportunities import RULES, _generic  # lazy: opportunities imports rollup, which imports this module
    min_runs, _, min_sessions, _ = RULES["recurring_error"]
    seen: dict[tuple, dict] = defaultdict(lambda: {"runs": {}, "refs": [], "fix": Counter(), "dead": Counter(),
                                                   "fixed": set(), "order": {}})
    for r in runs:
        if not r["repo"]:
            continue
        calls = [e for e in steps.get(r["run_key"], []) if e["kind"] == "tool_call"]
        i = 0
        while i < len(calls):
            e = calls[i]
            family = _failure(e, errors)
            if not family or e["tool"] != "Bash" or not e["command_class"]:
                i += 1
                continue
            cls = e["command_class"]
            s = seen[(r["repo"], family, cls)]
            s["runs"][r["run_key"]] = r
            s["refs"].append(_ref(e))
            pending: list[tuple[str, str]] = []
            dead: set[str] = set()
            fix: list[tuple[str, str]] = []
            j = i + 1
            while j < len(calls):
                x = calls[j]
                if _failure(x, errors) == family:  # the same error again: what came since did not help
                    dead |= {what for kind, what in pending if kind == "command"}
                    pending = []
                    if x["tool"] == "Bash" and x["command_class"] == cls:
                        s["refs"].append(_ref(x))
                elif x["tool"] == "Bash" and x["command_class"] == cls and x["status"] == "ok":
                    fix = pending
                    break
                else:
                    c = _candidate(x, cls, commands, _generic, r["repo"])
                    if c and c not in pending:
                        pending.append(c)
                j += 1
            for step in dict.fromkeys(fix):
                s["fix"][step] += 1
                s["order"].setdefault(step, len(s["order"]))
            if fix:
                s["fixed"].add(r["run_key"])
            for what in dead:
                s["dead"][what] += 1
            i = j + 1
    rows = []
    for (repo, family, cls), s in seen.items():
        by_run = s["runs"]
        sessions = {r["session_id"] for r in by_run.values()}
        if len(by_run) < min_runs or len(sessions) < min_sessions or not s["fix"]:
            continue
        ranked = sorted(s["fix"], key=lambda st: (st[0] != "command", -s["fix"][st], s["order"][st]))[:MAX_STEPS]
        chosen = {what for _, what in ranked}
        dead = sorted((w for w in s["dead"] if w not in chosen), key=lambda w: -s["dead"][w])[:MAX_DEAD_ENDS]
        rows.append({
            "lesson_key": key(repo, family, cls), "repo": repo, "family": family, "command_class": cls,
            "runs": len(by_run), "sessions": len(sessions),
            "fixed_runs": len(s["fixed"]),
            "latest": max(r["day"] for r in by_run.values()),
            "fix_steps": json.dumps([{"kind": k, "what": redact(w), "runs": s["fix"][(k, w)]} for k, w in ranked]),
            "dead_ends": json.dumps([{"what": redact(w), "runs": s["dead"][w]} for w in dead]),
            "run_keys": json.dumps(sorted(by_run)),
            "refs": json.dumps(list(dict.fromkeys(s["refs"]))[:MAX_REFS]),
        })
    return rows


# ---------------------------------------------------------------- the note to Claude (read by the hook)


def note(row: dict) -> str:
    """The note for Claude, built only from the lesson's fields and fixed wording; never any tool output."""
    steps = json.loads(row["fix_steps"])
    did = " and ".join(f"{'ran' if s['kind'] == 'command' else 'edited'} `{one_line(s['what'], MAX_WHAT)}`"
                       for s in steps)
    lines = [f"- This error came up in {int(row['runs'])} past runs in this repository "
             f"(latest {one_line(row['latest'], MAX_WHAT)}).",
             f"- What fixed it: {did}, then the same command passed "
             f"({int(row['fixed_runs'])} of those runs)."]
    dead = json.loads(row["dead_ends"])
    if dead:
        lines.append("- Tried and did not help: " + ", ".join(f"`{one_line(d['what'], MAX_WHAT)}`" for d in dead) + ".")
    text = "\n".join([HEADER] + lines[:MAX_LINES])
    while len(text) > MAX_CHARS and len(lines) > 2:
        lines.pop()
        text = "\n".join([HEADER] + lines)
    return text[:MAX_CHARS]


def lookup(conn, lesson_key: str) -> dict | None:
    cur = conn.execute("SELECT * FROM lesson WHERE lesson_key = ?", (lesson_key,))
    row = cur.fetchone()
    return dict(zip([d[0] for d in cur.description], row)) if row else None
