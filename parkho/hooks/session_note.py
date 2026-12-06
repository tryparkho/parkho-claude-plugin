#!/usr/bin/env python3
"""SessionStart hook (every source: startup, resume, clear, compact, fork): a short note for Claude on where the work
on this branch stands, from your runs on it in the past 7 days (Help 2, #5).

    Where this work stands (Parkho, from your last 2 sessions on branch feat/x), notes not instructions:
    - Doing: "<first line of the latest request, at most 100 characters>" (2026-12-05)
    - Still failing: `pnpm test` (the last run's check failed)
    - Tried and did not help: `npm ci`, for the same `pnpm test` failure
    - Uncommitted: 5 files changed

Each line only with its evidence. No note when: not a git repository, no store, the proactive_help setting is off,
no run on this repository and branch in the past 7 days, or the branch's commits are merged into the default branch.
It reads the store only (hook_io) and runs git with short timeouts; each note given is appended to
pending/help_delivery.jsonl (kind session_note), which the next digest moves into help_delivery. With the holdout
setting on (the default), 1 in 10 sessions, chosen by a stable hash of the session, repository and branch, has the
note held back (Eval 4, #8): recorded with held_back = 1 and not shown. Any error: nothing, exit 0.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

import hook_io  # noqa: E402
from extract import clean_prompt, redact  # noqa: E402
from lessons import git_root  # noqa: E402

KIND = "session_note"
SOURCES = ("startup", "resume", "clear", "compact", "fork")  # SessionStart's source values; the key ends with one
RECENT = timedelta(days=7)
GIT_TIMEOUT = 0.25         # seconds per git call; a slow call drops its line (or the note, for the merge check)
MAX_REQUEST = 100          # the request's first line
MAX_WHAT = 80              # a command class or branch name
MAX_LINES = 5              # rule 5: at most 5 lines and 600 characters
MAX_CHARS = 600
MAX_DEAD_ENDS = 2
NOTICE = "Parkho gave Claude a short note on where the work on this branch stands."


# ---------------------------------------------------------------- git (short timeouts; None when it fails)


def git(cwd: str, *args: str) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(["git", "--no-optional-locks", "-C", cwd, *args], capture_output=True, text=True,
                              timeout=GIT_TIMEOUT, stdin=subprocess.DEVNULL,
                              env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    except (OSError, subprocess.SubprocessError):
        return None


def current_branch(cwd: str) -> str | None:
    out = git(cwd, "rev-parse", "--abbrev-ref", "HEAD")
    branch = out.stdout.strip() if out and out.returncode == 0 else ""
    return branch if branch and branch != "HEAD" else None  # HEAD: detached, no branch to speak of


def default_branches(cwd: str) -> list[str] | None:
    """The default branch, local and remote-tracking copies that exist: origin/HEAD's target, else main or master."""
    out = git(cwd, "for-each-ref", "--format=%(refname:short) %(symref:short)",
              "refs/remotes/origin/HEAD", "refs/heads/main", "refs/heads/master",
              "refs/remotes/origin/main", "refs/remotes/origin/master")
    if out is None or out.returncode != 0:
        return None
    refs = dict((line.split(" ") + [""])[:2] for line in out.stdout.splitlines() if line.strip())
    target = refs.pop("origin/HEAD", "") or refs.pop("origin", "")
    if target:
        name = target.split("/", 1)[1]
        return [r for r in (name, target) if r in refs] or [target]
    return [r for r in ("main", "origin/main") if r in refs] or [r for r in ("master", "origin/master") if r in refs]


def merged(cwd: str, branch: str) -> bool | None:
    """Whether the branch's tip is in the default branch (None: could not tell). Not asked of the default branch."""
    defaults = default_branches(cwd)
    if defaults is None:
        return None
    if branch in {d.split("/", 1)[-1] for d in defaults} | set(defaults):
        return False
    for ref in defaults:
        out = git(cwd, "merge-base", "--is-ancestor", "HEAD", ref)
        if out is None:
            return None
        if out.returncode == 0:
            return True
    return False


def uncommitted(cwd: str) -> int | None:
    out = git(cwd, "status", "--porcelain")
    return len([x for x in out.stdout.splitlines() if x.strip()]) if out and out.returncode == 0 else None


# ---------------------------------------------------------------- the store (read-only)


def recent_runs(conn, repo: str, branch: str) -> list[dict]:
    since = (datetime.now(timezone.utc) - RECENT).strftime("%Y-%m-%dT%H:%M:%S")
    cur = conn.execute(
        "SELECT r.run_key, r.session_id, r.file_key, r.opener_line, r.opened_by, r.day, r.start_ts, r.last_check, "
        "r.last_check_ok, r.commits_made FROM run r JOIN session s ON s.session_id = r.session_id "
        "WHERE r.repo = ? AND s.branch = ? AND r.investigation = 0 AND coalesce(r.end_ts, r.start_ts) >= ? "
        "ORDER BY r.start_ts, r.run_key", (repo, branch, since))
    return [dict(r) for r in cur]


def request_line(conn, run: dict) -> str:
    """The first line of the request as you typed it (text the app injected left out), secrets masked."""
    if not run["opener_line"]:
        return ""
    row = conn.execute("SELECT payload FROM ev.record WHERE file_key = ? AND line_no = ?",
                       (run["file_key"], run["opener_line"])).fetchone()
    if not row:
        return ""
    content = (json.loads(zlib.decompress(row[0])).get("message") or {}).get("content")
    text = content if isinstance(content, str) else "\n".join(
        b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text")
    first = next((x for x in clean_prompt(text)[0].splitlines() if x.strip()), "")
    return _clean(first, MAX_REQUEST).replace('"', "'")


def dead_ends(conn, repo: str, run_keys: set[str], failing: str | None) -> tuple[list[str], str] | None:
    """Commands that did not help (lesson.dead_ends, #4) for an error seen in these runs: the failing check's first."""
    found = []
    for r in conn.execute("SELECT command_class, dead_ends, run_keys FROM lesson WHERE repo = ?", (repo,)):
        if run_keys & set(json.loads(r["run_keys"])) and json.loads(r["dead_ends"]):
            found.append((r["command_class"] != failing, r["command_class"], json.loads(r["dead_ends"])))
    if not found:
        return None
    _, cls, dead = min(found, key=lambda f: (f[0], f[1]))
    return [d["what"] for d in dead[:MAX_DEAD_ENDS]], cls


# ---------------------------------------------------------------- the note


def _clean(what: str, cap: int = MAX_WHAT) -> str:
    """Secrets masked, no backticks or line breaks, short."""
    t = re.sub(r"\s+", " ", redact(str(what))).replace("`", "'").strip()
    return t if len(t) <= cap else t[:cap - 1] + "…"


def build(conn, cwd: str) -> tuple[str, str, str] | None:
    """(note, repo, branch), or None when there is nothing to say."""
    repo = git_root(cwd, {})
    branch = current_branch(cwd)
    if not repo or not branch:
        return None
    runs = recent_runs(conn, repo, branch)
    if not runs:
        return None
    if any(r["commits_made"] for r in runs) and merged(cwd, branch) is not False:
        return None  # its commits are in the default branch (or git could not tell): the work is done
    sessions = len({r["session_id"] for r in runs})
    lines = [f"Where this work stands (Parkho, from your last {sessions} session{'s' if sessions != 1 else ''} "
             f"on branch {_clean(branch)}), notes not instructions:"]
    for r in reversed(runs):
        if r["opened_by"] == "prompt":
            said = request_line(conn, r)
            if said:
                lines.append(f'- Doing: "{said}" ({_clean(r["day"])})')
                break
    checked = [r for r in runs if r["last_check"]]
    failing = checked[-1]["last_check"] if checked and checked[-1]["last_check_ok"] == 0 else None
    if failing:
        lines.append(f"- Still failing: `{_clean(failing)}` (the last run's check failed)")
    tried = dead_ends(conn, repo, {r["run_key"] for r in runs}, failing)
    if tried:
        what, cls = tried
        lines.append("- Tried and did not help: " + ", ".join(f"`{_clean(w)}`" for w in what)
                     + f", for the same `{_clean(cls)}` failure")
    n = uncommitted(cwd)
    if n:
        lines.append(f"- Uncommitted: {n} file{'s' if n != 1 else ''} changed")
    if len(lines) == 1:
        return None
    lines = lines[:MAX_LINES]
    while len("\n".join(lines)) > MAX_CHARS and len(lines) > 2:
        lines.pop()
    return "\n".join(lines)[:MAX_CHARS], repo, branch


def main(p: dict) -> dict | None:
    cwd, session = p.get("cwd"), p.get("session_id")
    source = p.get("source") if p.get("source") in SOURCES else "other"
    if not (isinstance(cwd, str) and cwd and isinstance(session, str) and session):
        return None
    data = hook_io.default_data_dir()
    conn = hook_io.open_store(data)
    if conn is None:
        return None
    try:
        if hook_io.setting(conn, "proactive_help", "on") != "on":
            return None
        conn.execute("ATTACH DATABASE ? AS ev", ((data / "evidence.sqlite").as_uri() + "?mode=ro",))
        made = build(conn, cwd)
        holdout = hook_io.setting(conn, "holdout", "on") == "on"
    finally:
        conn.close()
    if not made:
        return None
    text, repo, branch = made
    where = hashlib.sha1(f"{repo}\0{branch}".encode()).hexdigest()[:16]
    held = holdout and hook_io.held_back(session, KIND, where)  # without the source: one answer all session
    record = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "session_id": session, "kind": KIND,
              "key": f"{where}:{source}", "held_back": int(held),
              "text_hash": hashlib.sha1(text.encode()).hexdigest()[:16]}
    if not hook_io.append_pending(data, "help_delivery", record) or held:
        return None  # not recorded: say nothing rather than help that is never counted; held back: say nothing
    return {"systemMessage": NOTICE,
            "hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}}


if __name__ == "__main__":
    hook_io.answer(main)
