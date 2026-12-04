#!/usr/bin/env python3
"""Tests a public skill on your own past requests (D8): a load check, and one run without the skill.

  python3 replay.py run <test id> --data DIR      the detached job that test_start starts

  load check     the run's opening request, with the public skill's files in the project's skills folder. Stops at
                 the first skill the agent reads. "loaded" when that is the public skill. Only for entries that are
                 text only and whose files ship with Parkho; a code-running entry is never replayed (D7).
  no-skill run   the run's opening request, as it was, without the skill. Graded by code: the run's own last check
                 (its test or lint command) re-run in the replay's folder, and the agent's failed calls. "managed
                 without it" means a skill is not needed for this; "struggled without it" means it may be.

Each replay runs `claude -p` in a git worktree at the commit the run started from, inside the store's replays/
folder, so your checkout is never touched; the worktree is removed afterwards. Sessions are not saved
(--no-session-persistence), and ingest skips the replays/ folder in any case, so a replay never becomes one of your
runs. Pushing, publishing, deploying and the network clients are denied; the agent may run only the programs the
original run ran. Your weekly limit of test sessions (/parkho:settings) is checked before anything starts: no limit
set, no test. Standard library only.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import uuid
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import catalog  # noqa: E402
from extract import NETWORK_PROGRAMS, clean_prompt  # noqa: E402
from ingest import connect, now  # noqa: E402
from work_profile import normalise_skill, programs  # noqa: E402

LOAD_CHECKS = 3                 # runs a load check is tried on
LOAD_TIMEOUT_S = 180
RUN_TIMEOUT_S = 15 * 60
CHECK_TIMEOUT_S = 10 * 60
STRUGGLE_ERRORS = 2             # failed calls in a replay that count as struggling, as in a run (rollup)
READ_ONLY = ["Read", "Grep", "Glob", "Skill", "WebFetch", "WebSearch", "TodoWrite"]
# Never run by a replay, whatever the original run did: they change things outside the worktree.
DENY = ["Bash(git push:*)", "Bash(git remote:*)", "Bash(gh:*)", "Bash(npm publish:*)", "Bash(pnpm publish:*)",
        "Bash(yarn publish:*)", "Bash(cargo publish:*)", "Bash(docker push:*)", "Bash(kubectl:*)", "Bash(helm:*)",
        "Bash(terraform apply:*)", "Bash(terraform destroy:*)", "Bash(vercel:*)", "Bash(netlify:*)",
        "Bash(fly:*)", "Bash(flyctl:*)", "Bash(heroku:*)", "Bash(aws:*)", "Bash(gcloud:*)", "Bash(az:*)",
        "Bash(ssh:*)", "Bash(scp:*)", "Bash(rsync:*)", "Bash(sudo:*)", "Bash(rm -rf /*)"]
NEVER_ALLOWED = NETWORK_PROGRAMS | {"ssh", "scp", "rsync", "sudo", "kubectl", "helm", "aws", "gcloud", "az", "vercel",
                                    "netlify", "fly", "flyctl", "heroku", "rm", "dd", "mkfs", "shutdown", "reboot"}
KINDS = ("load_check", "no_skill")


class Refused(Exception):
    pass


# ---------------------------------------------------------------- settings and the weekly limit


def setting(conn, key: str) -> str | None:
    row = conn.execute("SELECT value FROM setting WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def weekly_limit(conn) -> int | None:
    v = setting(conn, "weekly_test_sessions")
    return int(v) if v and str(v).isdigit() else None


def used_this_week(conn) -> int:
    since = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat(timespec="seconds")
    return int(conn.execute("SELECT coalesce(sum(sessions), 0) FROM test_run WHERE started >= ?", (since,)).fetchone()[0])


# ---------------------------------------------------------------- what a test needs from the store


def _payload(conn, file_key: str, line_no: int) -> dict:
    row = conn.execute("SELECT payload FROM ev.record WHERE file_key = ? AND line_no = ?", (file_key, line_no)).fetchone()
    return json.loads(zlib.decompress(row[0])) if row else {}


def request_text(conn, run) -> str:
    """The run's opening request as you typed it (text the app injected left out)."""
    if not run["opener_line"]:
        return ""
    content = (_payload(conn, run["file_key"], run["opener_line"]).get("message") or {}).get("content")
    text = content if isinstance(content, str) else "\n".join(
        b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text")
    return clean_prompt(text)[0].strip()


def last_check_command(conn, run) -> str | None:
    """The full command of the run's last check (its test, lint or build), read from the record."""
    if not run["last_check"]:
        return None
    e = conn.execute("SELECT e.file_key, e.line_no, e.tool_use_id FROM run_turn rt JOIN event e ON e.file_key = rt.file_key "
                     "AND e.turn_seq = rt.seq WHERE rt.run_key = ? AND e.kind = 'tool_call' AND e.command_class = ? "
                     "AND e.status IN ('ok', 'error') ORDER BY e.ts DESC, e.line_no DESC LIMIT 1",
                     (run["run_key"], run["last_check"])).fetchone()
    if not e:
        return None
    for b in (_payload(conn, e["file_key"], e["line_no"]).get("message") or {}).get("content") or []:
        if isinstance(b, dict) and b.get("id") == e["tool_use_id"]:
            return str((b.get("input") or {}).get("command") or "") or None
    return None


def allowed_programs(conn, run) -> list[str]:
    """The programs the original run ran, less those a replay never runs."""
    progs: list[str] = []
    for (template,) in conn.execute(
            "SELECT ct.template FROM run_turn rt JOIN event e ON e.file_key = rt.file_key AND e.turn_seq = rt.seq "
            "JOIN command_template ct ON ct.id = e.command_template_id WHERE rt.run_key = ?", (run["run_key"],)):
        progs += [p for p in programs(template) if p not in progs and p not in NEVER_ALLOWED]
    return progs


def row_of(conn, ref: str):
    rows = conn.execute("SELECT * FROM opportunity WHERE opportunity_key LIKE ? OR opportunity_key LIKE ?",
                        (ref + "%", "%" + ref + "%")).fetchall()
    if len(rows) != 1:
        raise Refused(f"{ref!r} matches {len(rows)} opportunities")
    return rows[0]


def test_runs(conn, row) -> list:
    """The row's runs that can be replayed (an opening request you typed), newest first."""
    keys = json.loads(row["run_keys"])
    runs = conn.execute(f"SELECT * FROM run WHERE run_key IN ({', '.join('?' * len(keys))}) ORDER BY start_ts DESC",
                        keys).fetchall()
    return [r for r in runs if r["opened_by"] == "prompt" and request_text(conn, r)]


def entry_of(conn, entry_id: str | None, row) -> dict | None:
    if not entry_id:
        return None
    entries = catalog.by_id(catalog.load(conn))
    if entry_id not in entries:
        raise Refused(f"no catalog entry {entry_id!r}")
    shown = {r[0] for r in conn.execute("SELECT entry_id FROM opportunity_candidate WHERE opportunity_key = ?",
                                        (row["opportunity_key"],))}
    if row["fix_type"] == "public_skill" and entry_id not in shown:
        raise Refused(f"{entry_id} is not one of this row's public skills: {', '.join(sorted(shown))}")
    return entries[entry_id]


def can_load_check(entry: dict | None) -> str | None:
    """Why a load check cannot run for this entry, or None when it can."""
    if not entry:
        return "no public skill named"
    if entry.get("class") != "text_only":
        return "it runs code: Parkho never replays a code-running entry"
    files = catalog.files_dir(entry)
    if not files or not (files / "SKILL.md").is_file():
        return "its files do not ship with Parkho (a plugin: Claude Code installs it)"
    return None


def plan(conn, ref: str, entry_id: str | None = None) -> dict:
    """What a test would do and cost, for the user to agree to before test_start."""
    row = row_of(conn, ref)
    entry = entry_of(conn, entry_id, row)
    runs = test_runs(conn, row)
    if not runs:
        raise Refused("none of this row's runs opened with a request you typed: nothing to replay")
    why_not = can_load_check(entry)
    loads = [] if why_not else runs[:LOAD_CHECKS]
    limit, used = weekly_limit(conn), used_this_week(conn)
    sessions = {"load_check": len(loads), "no_skill": 1}
    first = runs[0]
    return {
        "opportunity_key": row["opportunity_key"], "entry": entry["id"] if entry else None,
        "load_check": {"runs": [r["run_key"] for r in loads], "sessions": len(loads), "not_possible": why_not},
        "no_skill": {"run": first["run_key"], "sessions": 1, "request": request_text(conn, first)[:300],
                     "repo": first["repo"], "commit": first["start_commit"],
                     "check": last_check_command(conn, first), "may_run": allowed_programs(conn, first)},
        "sessions": sum(sessions.values()), "weekly_limit": limit, "used_this_week": used,
        "left_this_week": None if limit is None else max(0, limit - used),
    }


# ---------------------------------------------------------------- starting a test


def replays_dir(data_dir: Path) -> Path:
    return data_dir / "replays"


def start(conn, data_dir: Path, ref: str, entry_id: str | None, kinds: list[str]) -> list[str]:
    """Records one test_run per kind and starts the detached job. Refuses with no weekly limit set, or past it."""
    kinds = [k for k in kinds if k in KINDS] or list(KINDS)
    p = plan(conn, ref, entry_id)
    if p["weekly_limit"] is None:
        raise Refused("no weekly limit of test sessions is set: the user sets one with /parkho:settings first")
    if "load_check" in kinds and p["load_check"]["not_possible"]:
        kinds.remove("load_check")
        if not kinds:
            raise Refused(f"no load check: {p['load_check']['not_possible']}")
    need = sum(p[k]["sessions"] for k in kinds)
    if need > p["left_this_week"]:
        raise Refused(f"this test needs {need} sessions; {p['left_this_week']} of the weekly limit of "
                      f"{p['weekly_limit']} are left")
    ids = []
    for k in kinds:
        tid = f"t{uuid.uuid4().hex[:10]}"
        details = {"runs": p["load_check"]["runs"]} if k == "load_check" else \
            {"runs": [p["no_skill"]["run"]], "check": p["no_skill"]["check"], "may_run": p["no_skill"]["may_run"]}
        conn.execute("INSERT INTO test_run (id, opportunity_key, entry_id, kind, started, sessions, result, details) "
                     "VALUES (?, ?, ?, ?, ?, ?, 'running', ?)",
                     (tid, p["opportunity_key"], p["entry"], k, now(), p[k]["sessions"], json.dumps(details)))
        ids.append(tid)
    log = (replays_dir(data_dir) / "replay.log")
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a") as fh:
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "run", *ids, "--data", str(data_dir)],
                         stdout=fh, stderr=fh, stdin=subprocess.DEVNULL, start_new_session=True)
    return ids


# ---------------------------------------------------------------- running one replay


def claude_bin() -> str:
    found = os.environ.get("PSL_CLAUDE_BIN") or shutil.which("claude")
    if not found:
        raise Refused("the claude command is not on PATH")
    return found


def make_folder(run, where: Path) -> tuple[Path, Path | None]:
    """A worktree of the run's repository at the commit it started from, or an empty folder when there is none."""
    where.parent.mkdir(parents=True, exist_ok=True)
    repo = Path(run["repo"]) if run["repo"] else None
    if repo and (repo / ".git").exists():
        commit = run["start_commit"] or "HEAD"
        out = subprocess.run(["git", "-C", str(repo), "worktree", "add", "--detach", str(where), commit],
                             capture_output=True, text=True, timeout=120)
        if out.returncode == 0:
            return where, repo
    where.mkdir(parents=True, exist_ok=True)
    return where, None


def remove_folder(folder: Path, repo: Path | None) -> None:
    if repo:
        subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", str(folder)],
                       capture_output=True, text=True, timeout=120)
    shutil.rmtree(folder, ignore_errors=True)


def claude_args(request: str, allow: list[str]) -> list[str]:
    """claude -p with the request, its events as JSON lines, no saved session, and only the tools allowed."""
    settings = {"permissions": {"deny": DENY}}
    return [claude_bin(), "-p", request, "--output-format", "stream-json", "--verbose", "--no-session-persistence",
            "--permission-mode", "dontAsk", "--settings", json.dumps(settings), "--allowedTools", *allow]


def stream(args: list[str], cwd: Path, timeout: int, stop=None) -> tuple[list[dict], str]:
    """Runs claude, reading its stream-json events; `stop(event)` true ends it early. Returns (events, how it ended)."""
    proc = subprocess.Popen(args, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                            text=True, start_new_session=True)
    events: list[dict] = []
    timed_out = threading.Event()

    def kill() -> None:
        timed_out.set()
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)
    timer = threading.Timer(timeout, kill)  # a silent hang still ends: reading a line would wait forever
    timer.start()
    ended = "finished"
    try:
        for line in proc.stdout:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            events.append(ev)
            if stop and stop(ev):
                ended = "stopped"
                break
    finally:
        timer.cancel()
        if proc.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
    if timed_out.is_set() and ended == "finished":
        ended = "timed out"
    elif ended == "finished" and proc.returncode not in (0, None):
        ended = f"exit {proc.returncode}"
    return events, ended


def tool_uses(events: list[dict]) -> list[dict]:
    return [b for ev in events if ev.get("type") == "assistant"
            for b in (ev.get("message") or {}).get("content") or [] if isinstance(b, dict) and b.get("type") == "tool_use"]


def failed_calls(events: list[dict]) -> int:
    return sum(1 for ev in events if ev.get("type") == "user"
               for b in (ev.get("message") or {}).get("content") or []
               if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("is_error"))


def skill_read(block: dict) -> str | None:
    inp = block.get("input") or {}
    if block.get("name") == "Skill":
        return normalise_skill(inp.get("skill"))
    if block.get("name") == "Read" and str(inp.get("file_path", "")).endswith("/SKILL.md"):
        return normalise_skill(Path(inp["file_path"]).parent.name)
    return None


def load_check(conn, run, entry: dict, folder: Path) -> dict:
    target = folder / ".claude" / "skills" / normalise_skill(entry["name"])
    shutil.copytree(catalog.files_dir(entry), target, dirs_exist_ok=True)

    def first_skill(ev: dict) -> bool:
        return any(skill_read(b) for b in tool_uses([ev]))
    events, ended = stream(claude_args(request_text(conn, run), READ_ONLY), folder, LOAD_TIMEOUT_S, first_skill)
    read = next((s for b in tool_uses(events) for s in [skill_read(b)] if s), None)
    loaded = read == normalise_skill(entry["name"])
    before = json.loads(run["skills"]) if run["skills"] else []
    return {"run": run["run_key"], "loaded": loaded, "first_skill": read, "ended": ended,
            "original_skills": before, "displaced": [s for s in before if loaded and normalise_skill(s) != read]}


def no_skill_run(conn, run, folder: Path, check: str | None, may_run: list[str]) -> dict:
    allow = ["Read", "Grep", "Glob", "Edit(./**)", "Write(./**)", "WebFetch", "WebSearch", "TodoWrite"] + \
        [f"Bash({p}:*)" for p in may_run]  # edits only inside the replay's folder
    events, ended = stream(claude_args(request_text(conn, run), allow), folder, RUN_TIMEOUT_S)
    failed = failed_calls(events)
    result = {"run": run["run_key"], "ended": ended, "tool_calls": len(tool_uses(events)), "failed_calls": failed,
              "check": check, "check_ok": None}
    if check and ended == "finished":
        out = subprocess.run(check, shell=True, cwd=folder, capture_output=True, text=True, timeout=CHECK_TIMEOUT_S)
        result["check_ok"] = out.returncode == 0
    result["managed"] = ended == "finished" and failed < STRUGGLE_ERRORS and result["check_ok"] is not False
    return result


def run_job(data_dir: Path, ids: list[str]) -> None:
    conn = connect(data_dir)
    for tid in ids:
        t = conn.execute("SELECT * FROM test_run WHERE id = ?", (tid,)).fetchone()
        if not t or t["result"] != "running":
            continue
        details = json.loads(t["details"] or "{}")
        entry = catalog.by_id(catalog.load(conn)).get(t["entry_id"]) if t["entry_id"] else None
        results, error = [], None
        for n, key in enumerate(details.get("runs", [])):
            run = conn.execute("SELECT * FROM run WHERE run_key = ?", (key,)).fetchone()
            folder, repo = make_folder(run, replays_dir(data_dir) / tid / str(n))
            try:
                if t["kind"] == "load_check":
                    results.append(load_check(conn, run, entry, folder))
                else:
                    results.append(no_skill_run(conn, run, folder, details.get("check"), details.get("may_run", [])))
            except Exception as e:  # recorded, so test_status can say what went wrong
                error = f"{type(e).__name__}: {e}"
            finally:
                remove_folder(folder, repo)
        shutil.rmtree(replays_dir(data_dir) / tid, ignore_errors=True)
        if error:
            result = "error"
        elif t["kind"] == "load_check":
            result = "loaded" if results and all(r["loaded"] for r in results) else "not loaded"
        else:
            result = "managed without it" if results and all(r["managed"] for r in results) else "struggled without it"
        conn.execute("UPDATE test_run SET ended = ?, result = ?, details = ? WHERE id = ?",
                     (now(), result, json.dumps({**details, "results": results, "error": error}), tid))
    conn.close()


def status(conn, ref: str | None = None) -> list[dict]:
    rows = conn.execute("SELECT * FROM test_run WHERE ? IS NULL OR id = ? OR opportunity_key LIKE ? "
                        "ORDER BY started DESC LIMIT 20", (ref, ref, f"%{ref or ''}%")).fetchall()
    return [dict(r) for r in rows]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=["run"])
    ap.add_argument("ids", nargs="+")
    ap.add_argument("--data", type=Path, required=True)
    a = ap.parse_args()
    run_job(a.data, a.ids)


if __name__ == "__main__":
    main()
