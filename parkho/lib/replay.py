#!/usr/bin/env python3
"""Tests a fix on your own past requests (D8, Eval 3): a load check, one run without a skill, and a paired test.

  python3 replay.py run <test id> --data DIR      the detached job that test_start starts

  load check     the run's opening request, with the public skill's files in the project's skills folder. Stops at
                 the first skill the agent reads. "loaded" when that is the public skill. Only for entries that are
                 text only and whose files ship with Parkho; a code-running entry is never replayed (D7).
  no-skill run   the run's opening request, as it was, without the skill. Graded by code: the run's own last check
                 (its test or lint command) re-run in the replay's folder, and the agent's failed calls. "managed
                 without it" means a skill is not needed for this; "struggled without it" means it may be.
  paired test    a text fix (a public skill, or the drafted skill, CLAUDE.md line, hook or permission rule) on up to
                 3 of the row's runs, those that struggled first, then those with a check. Each runs once without the
                 fix and once with it placed in its own worktree, and once more without it for the noise band: every
                 case when the sessions left allow it (3 x cases), else the first only (2 x cases + 1), and the result
                 says so. Graded by code: the check re-run, failed calls, turns, tokens. "helps" or "hurts" only when
                 the mean with-minus-without difference per case is larger than the mean gap between the two
                 without-runs on the same measure and at least 2 cases move the same way; otherwise "within noise". It
                 stops early once 2 cases are beyond noise the same way. When the sessions left allow it after a noise
                 run per case, each case is tried twice with the fix (REPEAT) and the result says "fixed in 2 of 2
                 tries in k of n cases" (pass^k: every try did better); otherwise "fixed in k of n cases, one try
                 each", never "tries". Only when no case has a check, a blind judge (`claude -p`, the two answers in
                 random order, one session per case) says which better completes the request: weaker evidence.

Each replay runs `claude -p` in a git worktree at the commit the run started from, inside the store's replays/
folder, so your checkout is never touched; the worktree is removed afterwards. Sessions are not saved
(--no-session-persistence), and ingest skips the replays/ folder in any case, so a replay never becomes one of your
runs. Pushing, publishing, deploying and the network clients are denied; the agent may run only the programs the
original run ran. Every replay session runs in Claude Code's sandbox (writes only in its folder and temp folder, no
network), with a budget and turn cap, no web tools, and none of your user or local settings (claude_args); its edits are
allowed only inside its folder. A recorded check is re-run only inside the replay's folder (confine_check: paths into
your checkout point at the folder; a check reaching anywhere else is not re-run), with bash -o pipefail, in an OS
sandbox that can write only there (check_sandbox). Still open: a replay can read files outside its folder (it cannot
send them anywhere), and a fix's own hooks run outside the sandbox (only programs the original run ran). Every session and
check a replay starts has PARKHO_REPLAY=1, so Parkho's own hooks do nothing there. Your weekly limit of test sessions (/parkho:settings) is checked before anything starts: no limit
set, no test. Standard library only.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import uuid
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import catalog  # noqa: E402
from hook_io import REPLAY_ENV  # noqa: E402
from extract import NETWORK_PROGRAMS, clean_prompt  # noqa: E402
from ingest import connect, now  # noqa: E402
from work_profile import normalise_skill, programs  # noqa: E402

LOAD_CHECKS = 3                 # runs a load check is tried on
LOAD_TIMEOUT_S = 180
RUN_TIMEOUT_S = 15 * 60
CHECK_TIMEOUT_S = 10 * 60
STRUGGLE_ERRORS = 2             # failed calls in a replay that count as struggling, as in a run (rollup)
READ_ONLY = ["Read", "Grep", "Glob", "Skill", "TodoWrite"]  # no web tools: a replay never reaches the network
# Never run by a replay, whatever the original run did: they change things outside the worktree.
DENY = ["Bash(git push:*)", "Bash(git remote:*)", "Bash(gh:*)", "Bash(npm publish:*)", "Bash(pnpm publish:*)",
        "Bash(yarn publish:*)", "Bash(cargo publish:*)", "Bash(docker push:*)", "Bash(kubectl:*)", "Bash(helm:*)",
        "Bash(terraform apply:*)", "Bash(terraform destroy:*)", "Bash(vercel:*)", "Bash(netlify:*)",
        "Bash(fly:*)", "Bash(flyctl:*)", "Bash(heroku:*)", "Bash(aws:*)", "Bash(gcloud:*)", "Bash(az:*)",
        "Bash(ssh:*)", "Bash(scp:*)", "Bash(rsync:*)", "Bash(sudo:*)", "Bash(rm -rf /*)"]
NEVER_ALLOWED = NETWORK_PROGRAMS | {"ssh", "scp", "rsync", "sudo", "kubectl", "helm", "aws", "gcloud", "az", "vercel",
                                    "netlify", "fly", "flyctl", "heroku", "rm", "dd", "mkfs", "shutdown", "reboot"}
KINDS = ("load_check", "no_skill", "paired")
PAIRED_CASES = 3                # past requests a paired test replays, each with and without the fix
JUDGE_TIMEOUT_S = 5 * 60
SKILL_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
# What a replay that edits may use, besides the programs the original run ran (edits only inside its folder).
ARM_TOOLS = ["Read", "Grep", "Glob", "Edit", "Write", "TodoWrite", "Skill"]
# Caps on every claude -p a replay starts (#16). Claude Code checks the budget against its own estimate, so a run can
# pass it a little (#13): Settings show the most a test can cost as sessions x the arm cap.
ARM_BUDGET_USD = 1.00
ARM_MAX_TURNS = 30
LOAD_BUDGET_USD, LOAD_MAX_TURNS = 0.30, 8
JUDGE_BUDGET_USD, JUDGE_MAX_TURNS = 0.25, 2
NOISE_MODES = ("every", "first")  # a second run without the fix for every case, or for the first case only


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
    tests = conn.execute("SELECT coalesce(sum(sessions), 0) FROM test_run WHERE started >= ? "
                         "AND json_extract(details, '$.job') IS NULL", (since,)).fetchone()[0]
    jobs = conn.execute("SELECT coalesce(sum(sessions), 0) FROM job WHERE started >= ? AND status != 'queued'",
                        (since,)).fetchone()[0]
    return int(tests) + int(jobs)  # tests you started, and Parkho's own background work (lab.py), counted once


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


PLAN_FOLDER = Path("/parkho-replay-folder")  # stands in for the worktree when the plan checks a command
SAFE_PATHS = {"/dev/null", "/dev/stdout", "/dev/stderr"}
HOME_REF = re.compile(r"(?:^|[\s=:;&|(<>`])~|\$\{?(?:HOME|OLDPWD)\b")


def confine_check(check: str, repo: str | None, folder: Path) -> str:
    """The recorded check as the replay runs it: every path into your checkout (`cd <checkout> && npm test`) points
    at the replay's folder instead. Refused when it still reaches anywhere else: an absolute path outside the folder
    (other than /dev/null), your home folder, or `..` out of the folder."""
    out, where = check, str(folder)
    for root in dict.fromkeys(p.rstrip("/") for p in (repo, os.path.realpath(repo) if repo else None) if p):
        if root:
            pattern = re.compile(re.escape(root) + r"(?=/|$|[\s'\";&|()<>`])")
            if pattern.search(out) and shlex.quote(where) != where:
                raise Refused("the replay folder's path has characters a shell would split, so the check's paths "
                              "into your checkout cannot point at it")
            out = pattern.sub(lambda _: where, out)
    if HOME_REF.search(out):
        raise Refused("the check reaches outside the checkout (your home folder)")
    try:
        lex = shlex.shlex(out, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:
        raise Refused("the check's quoting could not be read") from None
    for tok in tokens:
        for part in [tok, *tok.split("=")[1:]]:
            if part.startswith("/"):
                path = os.path.normpath(part)
            elif ".." in Path(part).parts:
                path = os.path.normpath(os.path.join(where, part))
            else:
                continue
            if part not in SAFE_PATHS and path != where and not path.startswith(where.rstrip("/") + "/"):
                raise Refused(f"the check reaches outside the checkout ({part})")
    return out


def _sbpl(path: str) -> str:
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def check_sandbox(folder: Path, tmp: Path) -> list[str] | None:
    """The command prefix that runs a check in an OS sandbox: it may write only inside the replay's folder and its own
    temp folder, and reach no host but this computer. macOS: sandbox-exec; Linux: bwrap. None when there is neither
    (then the check is not re-run). The check runs the repository's own scripts, which the replay may have edited, so
    confining its command line (confine_check) is not enough on its own."""
    where, temp = os.path.realpath(folder), os.path.realpath(tmp)
    if sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").exists():
        writable = " ".join(f"(subpath {_sbpl(p)})" for p in (where, temp))
        profile = ("(version 1)(allow default)"
                   "(deny network-outbound)(allow network-outbound (remote unix-socket))"
                   '(allow network-outbound (remote ip "localhost:*"))'
                   f"(deny file-write*)(allow file-write* {writable} "
                   '(literal "/dev/null") (literal "/dev/stdout") (literal "/dev/stderr") (literal "/dev/tty") '
                   '(literal "/dev/dtracehelper") (regex #"^/dev/fd/"))')
        return ["/usr/bin/sandbox-exec", "-p", profile]
    bwrap = shutil.which("bwrap")
    if bwrap:
        return [bwrap, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--bind", where, where,
                "--bind", temp, temp, "--unshare-net", "--die-with-parent", "--chdir", where, "--"]
    return None


def run_check(check: str, folder: Path) -> bool:
    """Runs the (confined) check in the folder with bash -o pipefail, so `npm test | tail` fails when the tests fail,
    inside check_sandbox (Refused when this computer has none). On timeout its whole process group is killed, so a
    test runner it started cannot keep the replay waiting."""
    tmp = Path(tempfile.mkdtemp(prefix="parkho-check-"))
    try:
        prefix = check_sandbox(folder, tmp)
        if prefix is None:
            raise Refused("no sandbox on this computer to re-run the check in (macOS sandbox-exec or Linux bwrap)")
        proc = subprocess.Popen([*prefix, "bash", "-o", "pipefail", "-c", check], cwd=folder, stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
                                env={**replay_env(), "TMPDIR": os.path.realpath(tmp)})
        try:
            return proc.wait(timeout=CHECK_TIMEOUT_S) == 0
        except subprocess.TimeoutExpired:
            stop_group(proc, signal.SIGKILL)
            proc.wait()
            return False
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def replay_env() -> dict:
    """The environment of everything a replay starts: it marks the session as a replay, so Parkho's own hooks stay
    silent in it (hook_io.in_replay)."""
    return {**os.environ, REPLAY_ENV: "1"}


def plan_check(check: str | None, repo: str | None) -> tuple[str | None, str | None]:
    """(the check a replay may re-run, why the recorded one was refused)."""
    if not check:
        return None, None
    try:
        confine_check(check, repo, PLAN_FOLDER)
        return check, None
    except Refused as e:
        return None, str(e)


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


def paired_cases(conn, runs: list) -> list[dict]:
    """Up to PAIRED_CASES runs to replay with and without the fix: runs that struggled first (failures become test
    cases), then runs with a check command, then the newest."""
    found = [(r, *plan_check(last_check_command(conn, r), r["repo"])) for r in runs]
    found.sort(key=lambda rc: (not rc[0]["struggle"], not rc[1], -_ts(rc[0]["start_ts"])))
    return [{"run": r["run_key"], "request": request_text(conn, r)[:300], "repo": r["repo"], "commit": r["start_commit"],
             "check": check, "may_run": allowed_programs(conn, r), "struggled": bool(r["struggle"]),
             **({"check_refused": refused} if refused else {})}
            for r, check, refused in found[:PAIRED_CASES]]


def _ts(value) -> float:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def normalise_fix(fix: dict | None) -> dict | None:
    """The fix a paired test places in the worktree: a CLAUDE.md line, a skill (name and SKILL.md text), and/or
    hooks and permission rules for the worktree's .claude/settings.json. Refuses anything else."""
    if not fix:
        return None
    if not isinstance(fix, dict) or set(fix) - {"claude_md", "skill", "settings"}:
        raise Refused("a fix to test is claude_md (text), skill ({name, text}) and/or settings ({hooks, permissions})")
    out: dict = {}
    if fix.get("claude_md"):
        out["claude_md"] = str(fix["claude_md"]).strip("\n")
    if fix.get("skill"):
        sk = fix["skill"]
        name = normalise_skill(sk.get("name")) if isinstance(sk, dict) else None
        if not name or not SKILL_NAME.fullmatch(name) or not str(sk.get("text") or "").strip():
            raise Refused("a skill to test needs a name (letters, digits, - or _) and its SKILL.md text")
        out["skill"] = {"name": name, "text": str(sk["text"])}
    if fix.get("settings"):
        st = fix["settings"]
        if not isinstance(st, dict) or set(st) - {"hooks", "permissions"} or \
                not isinstance(st.get("hooks", {}), dict) or not isinstance(st.get("permissions", {}), dict) or \
                set(st.get("permissions", {})) - {"allow", "deny", "ask"}:
            raise Refused("settings to test are hooks and permissions (allow, deny, ask) only")
        out["settings"] = st
    if not out:
        raise Refused("the fix to test is empty")
    return out


def _hook_commands(hooks) -> list[str]:
    found: list[str] = []
    if isinstance(hooks, dict):
        if isinstance(hooks.get("command"), str):
            found.append(hooks["command"])
        for v in hooks.values():
            if isinstance(v, (dict, list)):
                found += _hook_commands(v)
    elif isinstance(hooks, list):
        for v in hooks:
            found += _hook_commands(v)
    return found


def unsafe_settings(settings: dict | None, may_run: list[str]) -> str | None:
    """Why the fix's hooks or allow rules would let a replay run more than the original run ran, or None."""
    if not settings:
        return None
    for cmd in _hook_commands(settings.get("hooks", {})):
        progs = programs(cmd)
        extra = [p for p in progs if p not in may_run or p in NEVER_ALLOWED]
        if extra or not progs:
            return f"its hook runs {', '.join(extra) or cmd!r}, which the replayed run never ran"
    for rule in settings.get("permissions", {}).get("allow", []) or []:
        m = re.fullmatch(r"Bash\((.*)\)", str(rule))
        if m:
            progs = programs(m.group(1).replace(":*", " ").replace("*", " "))
            if not progs or any(p not in may_run or p in NEVER_ALLOWED for p in progs):
                return f"its rule {rule} allows more than the replayed run ran"
        elif str(rule).split("(")[0] in ("Edit", "Write"):  # Claude's own edits are outside the Bash sandbox
            m = re.fullmatch(r"(?:Edit|Write)\((\./[^)]*)\)", str(rule))
            if not m or ".." in Path(m.group(1)).parts:
                return f"its rule {rule} would let edits reach outside the replay's folder"
        elif str(rule).split("(")[0] not in ARM_TOOLS:
            return f"its rule {rule} allows a tool a replay never gets"
    return None


def default_kinds(entry: dict | None, fix: dict | None) -> list[str]:
    if fix:
        return ["paired"]
    return ["load_check", "paired"] if entry else ["no_skill"]


REPEAT = 2  # tries with the fix per case when the sessions left allow it (pass^k); else 1


def paired_sessions(cases: int, judge: bool, noise: str, repeat: int = 1) -> int:
    """Sessions a paired test may use: without and `repeat` tries with the fix per case, a noise run per case (or the
    first only), a judge per case when no case has a check. Stopping early (stop_early) uses fewer; only those run are
    counted."""
    return (1 + repeat) * cases + (cases if noise == "every" else min(cases, 1)) + (cases if judge else 0)


def plan(conn, ref: str, entry_id: str | None = None, fix: dict | None = None, kinds: list[str] | None = None,
         left: int | None = None) -> dict:
    """What a test would do and cost, for the user to agree to before test_start. `left`: the sessions it may use
    (Parkho's background tests pass their own; else what the weekly limit leaves). A noise run for every case when that
    fits, else for the first case only (said in the result)."""
    row = row_of(conn, ref)
    entry = entry_of(conn, entry_id, row)
    fix = normalise_fix(fix)
    runs = test_runs(conn, row)
    if not runs:
        raise Refused("none of this row's runs opened with a request you typed: nothing to replay")
    why_not = can_load_check(entry)
    loads = [] if why_not else runs[:LOAD_CHECKS]
    limit, used = weekly_limit(conn), used_this_week(conn)
    first = runs[0]
    cases = paired_cases(conn, runs)
    judge = not any(c["check"] for c in cases)
    paired_not = None
    if fix and entry:
        paired_not = "test a public skill or a fix of your own, not both at once"
    elif not fix:
        paired_not = "no fix to place: pass the drafted fix, or name a text-only public skill" if not entry \
            else (f"the public skill can't be placed in the worktree: {why_not}" if why_not else None)
    else:
        paired_not = next((f"not safe to replay: {u}" for c in cases
                           for u in [unsafe_settings(fix.get("settings"), c["may_run"])] if u), None)
    kinds = [k for k in (kinds or default_kinds(entry, fix)) if k in KINDS]
    if left is None:
        left = None if limit is None else max(0, limit - used)
    others = (len(loads) if "load_check" in kinds else 0) + (1 if "no_skill" in kinds else 0)
    noise = "every" if left is None or others + paired_sessions(len(cases), judge, "every") <= left else "first"
    # a second try with the fix per case only once a noise run per case fits, and only within a known limit
    repeat = REPEAT if noise == "every" and left is not None and \
        others + paired_sessions(len(cases), judge, "every", REPEAT) <= left else 1
    per = {"load_check": len(loads), "no_skill": 1, "paired": paired_sessions(len(cases), judge, noise, repeat)}
    first_check, first_refused = plan_check(last_check_command(conn, first), first["repo"])
    sessions = sum(per[k] for k in kinds)
    return {
        "opportunity_key": row["opportunity_key"], "entry": entry["id"] if entry else None, "kinds": kinds,
        "load_check": {"runs": [r["run_key"] for r in loads], "sessions": len(loads), "not_possible": why_not},
        "no_skill": {"run": first["run_key"], "sessions": 1, "request": request_text(conn, first)[:300],
                     "repo": first["repo"], "commit": first["start_commit"],
                     "check": first_check, "may_run": allowed_programs(conn, first),
                     **({"check_refused": first_refused} if first_refused else {})},
        "paired": {"cases": cases, "sessions": per["paired"], "judge": judge, "fix": fix, "not_possible": paired_not,
                   "noise": noise, "repeat": repeat},
        "sessions": sessions, "weekly_limit": limit, "used_this_week": used, "left_this_week": left,
        "fits": left is not None and sessions <= left,
    }


def plan_ablate(conn, key: str, run_keys: list[str], fix: dict, left: int, change_id: str | None = None) -> dict:
    """A test without an applied fix (#19): the paired test's plan on requests made after the fix (run_keys), each
    replayed with the fix and with it removed (remove_fix), plus the noise band; `left`: the sessions it may use.
    Recorded as a test_run of kind ablate."""
    fix = normalise_fix(fix)
    keys = list(run_keys or [])
    rows = conn.execute(f"SELECT * FROM run WHERE run_key IN ({', '.join('?' * len(keys))}) ORDER BY start_ts DESC",
                        keys).fetchall() if keys else []
    runs = [r for r in rows if r["opened_by"] == "prompt" and request_text(conn, r)]
    cases = paired_cases(conn, runs)
    judge = not any(c["check"] for c in cases)
    not_possible = None if runs else "none of the requests made after the fix can be replayed"
    if not not_possible:
        not_possible = next((f"not safe to replay: {u}" for c in cases
                             for u in [unsafe_settings(fix.get("settings"), c["may_run"])] if u), None)
    noise = "every" if paired_sessions(len(cases), judge, "every") <= left else "first"
    sessions = paired_sessions(len(cases), judge, noise)
    part = {"cases": cases, "sessions": sessions, "judge": judge, "fix": fix, "not_possible": not_possible,
            "noise": noise, "change_id": change_id}
    return {"opportunity_key": key, "entry": None, "kinds": ["ablate"], "ablate": part, "sessions": sessions,
            "left_this_week": left, "fits": sessions <= left}


# ---------------------------------------------------------------- starting a test


def replays_dir(data_dir: Path) -> Path:
    return data_dir / "replays"


def start(conn, data_dir: Path, ref: str, entry_id: str | None, kinds: list[str] | None,
          fix: dict | None = None) -> list[str]:
    """Records one test_run per kind and starts the detached job. Refuses with no weekly limit set, or past it."""
    p = plan(conn, ref, entry_id, fix, kinds)
    kinds = list(p["kinds"])
    if p["weekly_limit"] is None:
        raise Refused("no weekly limit of test sessions is set: the user sets one with /parkho:settings first")
    for k, why in (("load_check", p["load_check"]["not_possible"]), ("paired", p["paired"]["not_possible"])):
        if k in kinds and why:
            kinds.remove(k)
            if not kinds:
                raise Refused(f"no {k.replace('_', ' ')} test: {why}")
    need = sum(p[k]["sessions"] for k in kinds)
    if need > p["left_this_week"]:
        raise Refused(f"this test needs {need} sessions; {p['left_this_week']} of the weekly limit of "
                      f"{p['weekly_limit']} are left")
    ids = record(conn, p, kinds)
    if os.environ.get("PSL_REPLAY_NO_SPAWN"):  # tests run the job themselves, with a fake claude
        return ids
    log = (replays_dir(data_dir) / "replay.log")
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a") as fh:
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "run", *ids, "--data", str(data_dir)],
                         stdout=fh, stderr=fh, stdin=subprocess.DEVNULL, start_new_session=True)
    return ids


def record(conn, p: dict, kinds: list[str], job: str | None = None) -> list[str]:
    """One running test_run per kind of the plan; `job`: the background job (lab.py) whose sessions count them."""
    ids = []
    for k in kinds:
        tid = f"t{uuid.uuid4().hex[:10]}"
        if k == "load_check":
            details = {"runs": p["load_check"]["runs"]}
        elif k == "no_skill":
            details = {"runs": [p["no_skill"]["run"]], "check": p["no_skill"]["check"], "may_run": p["no_skill"]["may_run"]}
        else:  # paired, or ablate (#19): the same plan, an applied fix removed in the arms without it
            details = {"cases": p[k]["cases"], "fix": p[k]["fix"], "use_judge": p[k]["judge"], "noise": p[k]["noise"],
                       "repeat": p[k].get("repeat", 1)}
            if k == "ablate":
                details.update(ablate=True, change_id=p[k].get("change_id"))
        if job:
            details["job"] = job
        conn.execute("INSERT INTO test_run (id, opportunity_key, entry_id, kind, started, sessions, result, details) "
                     "VALUES (?, ?, ?, ?, ?, ?, 'running', ?)",
                     (tid, p["opportunity_key"], p["entry"], k, now(), p[k]["sessions"], json.dumps(details)))
        ids.append(tid)
    return ids


# ---------------------------------------------------------------- running one replay


def claude_bin() -> str:
    found = os.environ.get("PSL_CLAUDE_BIN") or shutil.which("claude")
    if not found:
        raise Refused("the claude command is not on PATH")
    return found


def make_folder(run, where: Path) -> tuple[Path, Path | None]:
    """A worktree of the run's repository at the commit it started from, or an empty folder when there is none, with
    its temp folder beside it (temp_of). The repository's own Claude Code settings files are taken out of the
    worktree: they could widen what a replay may do (allow rules, sandbox exclusions), and both arms run without them."""
    where.parent.mkdir(parents=True, exist_ok=True)
    temp_of(where).mkdir(parents=True, exist_ok=True)
    repo = Path(run["repo"]) if run["repo"] else None
    if repo and (repo / ".git").exists():
        commit = run["start_commit"] or "HEAD"
        out = subprocess.run(["git", "-C", str(repo), "worktree", "add", "--detach", str(where), commit],
                             capture_output=True, text=True, timeout=120)
        if out.returncode != 0:
            raise Refused(f"could not check out {commit[:10]} of {repo.name}: {out.stderr.strip()[:200]}")
        for name in ("settings.json", "settings.local.json"):
            f = where / ".claude" / name
            if f.is_file() or f.is_symlink():
                f.unlink()
        return where, repo
    where.mkdir(parents=True, exist_ok=True)
    return where, None


def temp_of(folder: Path) -> Path:
    """The replay's own temp folder, beside its worktree: the sandbox lets nothing else outside the folder be written."""
    return folder.with_name(folder.name + ".tmp")


def remove_folder(folder: Path, repo: Path | None) -> None:
    if repo:
        subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", str(folder)],
                       capture_output=True, text=True, timeout=120)
    shutil.rmtree(folder, ignore_errors=True)
    shutil.rmtree(temp_of(folder), ignore_errors=True)


def sandbox_settings(folder: Path) -> dict:
    """Claude Code's sandbox for every Bash command of a replay (#13, checked live): writes only inside the replay's
    folder and its temp folder, no network at all (strictAllowlist with no domain), and no command outside it."""
    where, temp = os.path.realpath(folder), os.path.realpath(temp_of(folder))
    return {"enabled": True, "failIfUnavailable": True, "allowUnsandboxedCommands": False,
            "filesystem": {"allowWrite": [where, temp]},
            "network": {"allowedDomains": [], "strictAllowlist": True}}


def claude_args(request: str, allow: list[str], folder: Path, tools: list[str], budget: float = ARM_BUDGET_USD,
                turns: int = ARM_MAX_TURNS) -> list[str]:
    """claude -p for one replay: its events as JSON lines, no saved session, none of your MCP servers, Claude Code's
    sandbox, a budget and turn cap, only `tools` (no web tools) and only `allow`ed without asking.

    Settings come from the worktree (project) and --settings only: your user and local settings, with their allow
    rules, plugins and sandbox exclusions, are not read (--setting-sources project). Not --safe-mode, --restricted or
    --setting-sources "": all three also turn off the worktree's CLAUDE.md and skills, the fix under test (checked live
    on 2.1.339). The fix's own .claude/settings.json is project settings, so it still applies."""
    settings = {"permissions": {"deny": DENY}, "sandbox": sandbox_settings(folder),
                "env": {"TMPDIR": os.path.realpath(temp_of(folder))}}
    return [claude_bin(), "-p", "--output-format", "stream-json", "--verbose", "--no-session-persistence",
            "--strict-mcp-config", "--setting-sources", "project", "--permission-mode", "dontAsk",
            "--settings", json.dumps(settings), "--tools", ",".join(tools),
            "--max-budget-usd", f"{budget:.2f}", "--max-turns", str(turns), "--allowedTools", *allow, "--", request]


def stream(args: list[str], cwd: Path, timeout: int, stop=None) -> tuple[list[dict], str]:
    """Runs claude, reading its stream-json events; `stop(event)` true ends it early. Returns (events, how it ended)."""
    proc = subprocess.Popen(args, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                            text=True, start_new_session=True, env=replay_env())
    events: list[dict] = []
    timed_out = threading.Event()

    def kill() -> None:
        timed_out.set()
        stop_group(proc, signal.SIGTERM)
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
            stop_group(proc, signal.SIGTERM)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                stop_group(proc, signal.SIGKILL)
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


def load_check(conn, run, entry: dict, folder: Path, runner=None) -> dict:
    target = folder / ".claude" / "skills" / normalise_skill(entry["name"])
    shutil.copytree(catalog.files_dir(entry), target, dirs_exist_ok=True)

    def first_skill(ev: dict) -> bool:
        return any(skill_read(b) for b in tool_uses([ev]))
    events, ended = (runner or stream)(claude_args(request_text(conn, run), READ_ONLY, folder, READ_ONLY,
                                                   LOAD_BUDGET_USD, LOAD_MAX_TURNS), folder, LOAD_TIMEOUT_S, first_skill)
    read = next((s for b in tool_uses(events) for s in [skill_read(b)] if s), None)
    loaded = read == normalise_skill(entry["name"])
    before = json.loads(run["skills"]) if run["skills"] else []
    return {"run": run["run_key"], "loaded": loaded, "first_skill": read, "ended": ended,
            "original_skills": before, "displaced": [s for s in before if loaded and normalise_skill(s) != read]}


def arm_tools(may_run: list[str]) -> list[str]:
    return ARM_TOOLS + (["Bash"] if may_run else [])


def arm_allow(may_run: list[str]) -> list[str]:
    """What a replay that edits may do without asking: read, edit only inside its folder, and run the programs the
    original run ran (in the sandbox)."""
    return [t for t in ARM_TOOLS if t not in ("Edit", "Write")] + ["Edit(./**)", "Write(./**)"] + \
        [f"Bash({p}:*)" for p in may_run]


def no_skill_run(conn, run, folder: Path, check: str | None, may_run: list[str], runner=None) -> dict:
    events, ended = (runner or stream)(claude_args(request_text(conn, run), arm_allow(may_run), folder,
                                                   arm_tools(may_run)), folder, RUN_TIMEOUT_S)
    failed = failed_calls(events)
    result = {"run": run["run_key"], "ended": ended, "tool_calls": len(tool_uses(events)), "failed_calls": failed,
              "check": check, "check_ok": None}
    if check and ended == "finished":
        result.update(_checked(check, run["repo"], folder))
    result["managed"] = ended == "finished" and failed < STRUGGLE_ERRORS and result["check_ok"] is not False
    return result


def _checked(check: str, repo: str | None, folder: Path) -> dict:
    """{check_ok} after re-running the check confined to the folder; {check_ok: None, check_refused} when it reaches
    outside it."""
    try:
        return {"check_ok": run_check(confine_check(check, repo, folder), folder)}
    except Refused as e:
        return {"check_ok": None, "check_refused": str(e)}


# ---------------------------------------------------------------- the paired test: with, without, and the noise band


def _write_inside(folder: Path, rel: str, text: str) -> None:
    """Writes folder/rel as a plain file. A symlink on the way (the repository's own) is never followed out."""
    target = folder / rel
    for parent in list(target.relative_to(folder).parents)[:-1]:
        if (folder / parent).is_symlink():
            raise Refused(f"{parent} is a link in the repository: the fix is not placed through it")
    if target.is_symlink():
        target.unlink()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)


def place_fix(folder: Path, fix: dict | None, entry: dict | None) -> None:
    """Puts the fix in the replay's worktree only: a public skill's or the drafted skill's files in its
    .claude/skills/, the CLAUDE.md line appended to its CLAUDE.md, hooks and rules merged into its .claude/settings.json."""
    fix = fix or {}
    if entry:
        name = normalise_skill(entry["name"])
        for f in sorted(catalog.files_dir(entry).rglob("*")):
            if f.is_file() and not f.is_symlink():
                _write_inside(folder, str(Path(".claude/skills", name, f.relative_to(catalog.files_dir(entry)))),
                              f.read_text())
    if fix.get("claude_md"):
        md = folder / "CLAUDE.md"
        old = md.read_text() if md.is_file() and not md.is_symlink() else ""
        _write_inside(folder, "CLAUDE.md", old + ("\n" if old and not old.endswith("\n") else "") + fix["claude_md"] + "\n")
    if fix.get("skill"):
        _write_inside(folder, f".claude/skills/{fix['skill']['name']}/SKILL.md", fix["skill"]["text"])
    if fix.get("settings"):
        path = folder / ".claude" / "settings.json"
        try:
            current = json.loads(path.read_text()) if path.is_file() and not path.is_symlink() else {}
        except ValueError:
            current = {}
        for event, groups in (fix["settings"].get("hooks") or {}).items():
            current.setdefault("hooks", {}).setdefault(event, []).extend(groups)
        for k, rules in (fix["settings"].get("permissions") or {}).items():
            current.setdefault("permissions", {}).setdefault(k, []).extend(rules)
        _write_inside(folder, ".claude/settings.json", json.dumps(current, indent=2) + "\n")


def remove_fix(folder: Path, fix: dict | None) -> None:
    """Takes an applied fix out of the replay's worktree (#19, a test without it): its CLAUDE.md lines from the
    instruction files at the top of the worktree, its skill's folder. Nothing outside the folder is touched."""
    import applier
    fix = fix or {}
    if fix.get("claude_md"):
        drop = {applier._key(x) for x in fix["claude_md"].splitlines() if x.strip()}
        for rel in ("CLAUDE.md", "CLAUDE.local.md", "AGENTS.md", ".claude/CLAUDE.md"):
            f = folder / rel
            if not f.is_file() or f.is_symlink():
                continue
            old = f.read_text(errors="replace").splitlines(keepends=True)
            new = [x for x in old if not x.strip() or applier._key(x) not in drop]
            if new != old:
                _write_inside(folder, rel, "".join(new))
    if fix.get("skill"):
        d = folder / ".claude" / "skills" / fix["skill"]["name"]
        if d.is_symlink():
            d.unlink()
        elif d.is_dir():
            shutil.rmtree(d)


def without_it_text(details: dict) -> str | None:
    """A test without an applied fix in one sentence, shown next to its live verdict: "Removing it brings the problem
    back in 3 of 3 tries"."""
    g = details.get("verdict") or {}
    cases = details.get("results") or []
    name = g.get("deciding")
    if not cases or not name:
        return None
    higher = next(h for n, h, _ in MEASURES if n == name)
    pairs = [(float(c["with"][name]), float(c["without"][name])) for c in cases
             if (c.get("with") or {}).get(name) is not None and (c.get("without") or {}).get(name) is not None]
    worse = sum(1 for w, wo in pairs if (wo < w if higher else wo > w))
    better = sum(1 for w, wo in pairs if (wo > w if higher else wo < w))
    n = len(pairs)
    of = f"{n} case{'' if n == 1 else 's'}, one try each"  # never "tries": each case ran once each way
    if g.get("result") == "helps":
        return f"Removing it brings the problem back in {worse} of {of}."
    if g.get("result") == "hurts":
        return f"Removing it made runs go better in {better} of {of}."
    return f"Removing it made no difference beyond noise ({worse} of {of} worse without it)."


def _answer(events: list[dict]) -> str:
    done = next((ev for ev in reversed(events) if ev.get("type") == "result"), None)
    if done and isinstance(done.get("result"), str):
        return done["result"]
    texts = [b.get("text", "") for ev in events if ev.get("type") == "assistant"
             for b in (ev.get("message") or {}).get("content") or [] if isinstance(b, dict) and b.get("type") == "text"]
    return texts[-1] if texts else ""


def _turns_tokens(events: list[dict]) -> tuple[int, int]:
    done = next((ev for ev in reversed(events) if ev.get("type") == "result"), None)
    if done and isinstance(done.get("usage"), dict):
        u = done["usage"]
        return int(done.get("num_turns") or 0), int(u.get("input_tokens") or 0) + int(u.get("output_tokens") or 0)
    msgs = [ev.get("message") or {} for ev in events if ev.get("type") == "assistant"]
    return len(msgs), sum(int((m.get("usage") or {}).get("input_tokens") or 0)
                          + int((m.get("usage") or {}).get("output_tokens") or 0) for m in msgs)


def _changes(folder: Path) -> str:
    """What the replay changed in its worktree, the placed fix left out (so a judge can't tell the arms apart). Only
    in a worktree of its own: in a plain folder git would find, and change, a repository around the store."""
    if not (folder / ".git").exists():
        return ""
    try:
        subprocess.run(["git", "-C", str(folder), "add", "-A", "-N", "."], capture_output=True, timeout=60)
        out = subprocess.run(["git", "-C", str(folder), "diff", "--", ".", ":(exclude)CLAUDE.md", ":(exclude).claude"],
                             capture_output=True, text=True, timeout=60)
        return out.stdout if out.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def arm_run(conn, run, folder: Path, case: dict, runner) -> dict:
    """One replay of a case's request, graded by code: its check re-run in the folder, failed calls, turns, tokens.
    `answer` and `changes` are for the judge only, and are dropped before anything is stored."""
    may_run = case.get("may_run", [])
    events, ended = runner(claude_args(request_text(conn, run), arm_allow(may_run), folder, arm_tools(may_run)),
                           folder, RUN_TIMEOUT_S)
    limit = usage_limit(events)
    if limit:
        raise limit
    turns, tokens = _turns_tokens(events)
    result = {"ended": ended, "tool_calls": len(tool_uses(events)), "failed_calls": failed_calls(events),
              "turns": turns, "tokens": tokens, "check_ok": None}
    if case.get("check"):  # the folder's state is what counts, however the run ended
        result.update(_checked(case["check"], case.get("repo"), folder))
    result["answer"], result["changes"] = _answer(events)[:8000], _changes(folder)[:20000]
    return result


def judge_args(prompt: str) -> list[str]:
    """claude -p for the judge: no tools at all (its prompt holds the replays' own words and diffs, so nothing in them
    can make it act), none of your MCP servers, no saved session."""
    return [claude_bin(), "-p", "--output-format", "stream-json", "--verbose", "--no-session-persistence",
            "--tools", "", "--strict-mcp-config", "--safe-mode", "--permission-mode", "dontAsk",
            "--settings", json.dumps({"permissions": {"deny": DENY}}), "--max-budget-usd", f"{JUDGE_BUDGET_USD:.2f}",
            "--max-turns", str(JUDGE_MAX_TURNS), "--", prompt]


def judge_prompt(request: str, a: dict, b: dict) -> str:
    def show(arm: dict) -> str:
        return f"Final message:\n{arm.get('answer') or '(none)'}\n\nChanges to the files:\n{arm.get('changes') or '(none)'}"
    return ("Two attempts were made at the same request, each in its own copy of the same repository.\n\n"
            f"The request:\n<<<\n{request}\n>>>\n\nAttempt A\n{show(a)}\n\nAttempt B\n{show(b)}\n\n"
            "Which attempt better completes the request? Answer with exactly one letter: A or B.")


def judge_case(conn, run, arms: dict, folder: Path, runner, rng) -> dict:
    """A blind, pairwise judge: the two answers in random order. Records which arm was A and which it preferred."""
    with_first = rng.random() < 0.5
    a, b = (arms["with"], arms["without"]) if with_first else (arms["without"], arms["with"])
    folder.mkdir(parents=True, exist_ok=True)
    events, ended = runner(judge_args(judge_prompt(request_text(conn, run), a, b)), folder, JUDGE_TIMEOUT_S)
    m = re.search(r"\b([AB])\b", _answer(events).strip())
    choice = m.group(1) if m else None
    preferred = None if not choice else ("with" if (choice == "A") == with_first else "without")
    return {"run": run["run_key"], "with_was": "A" if with_first else "B", "choice": choice, "preferred": preferred,
            "ended": ended}


# (measure, higher is better, how the noise sentence names a difference of k)
MEASURES = (("failed_calls", False, lambda k: f"differed by {_num(k)} failed call{'' if k == 1 else 's'}"),
            ("check_ok", True, lambda k: "gave the same test result" if k == 0 else
             ("differed in their test result" if k == 1 else f"differed in their test result in {_num(k * 100)}% of cases")),
            ("turns", False, lambda k: f"differed by {_num(k)} turn{'' if k == 1 else 's'}"),
            ("tokens", False, lambda k: f"differed by {_num(round(k))} tokens"))
WORDS = {"failed_calls": ("fewer failed calls", "more failed calls"), "check_ok": ("more tests passed", "fewer tests passed"),
         "turns": ("fewer turns", "more turns"), "tokens": ("fewer tokens", "more tokens")}
AGREE = 2  # cases whose direction must agree
PAIRED_RESULTS = ("helps", "hurts", "mixed", "within noise", "too few cases")


def grade(cases: list[dict]) -> dict:
    """The verdict, by code. A measure is beyond noise when the mean with-minus-without difference per case is larger
    than the mean difference between the two without-runs of the cases that have both, and at least 2 cases move the
    same way."""
    measures: dict[str, dict] = {}
    for name, higher, _ in MEASURES:
        pairs = [(c["with"].get(name), c["without"].get(name)) for c in cases]
        pairs = [(float(w), float(wo)) for w, wo in pairs if w is not None and wo is not None]
        gaps = [abs(float(c["without"][name]) - float(c["noise"][name])) for c in cases
                if "noise" in c and c["without"].get(name) is not None and c["noise"].get(name) is not None]
        if not pairs or not gaps:
            continue
        diffs = [w - wo for w, wo in pairs]
        mean = sum(diffs) / len(diffs)
        noise = sum(gaps) / len(gaps)  # the mean gap between two runs without the fix, over the cases that have one
        agree = sum(1 for d in diffs if d and (d > 0) == (mean > 0)) if mean else 0
        measures[name] = {"with": sum(w for w, _ in pairs), "without": sum(wo for _, wo in pairs), "cases": len(pairs),
                          "mean_difference": round(mean, 3), "noise": round(noise, 3), "noise_cases": len(gaps),
                          "agree": agree,
                          "beyond_noise": bool(mean) and abs(mean) > noise and agree >= AGREE,
                          "better": None if not mean else (mean > 0) == higher}
    beyond = [n for n, *_ in MEASURES if measures.get(n, {}).get("beyond_noise")]
    if len(cases) < AGREE:
        result = "too few cases"
    elif not beyond:
        result = "within noise"
    elif len({measures[n]["better"] for n in beyond}) > 1:
        result = "mixed"
    else:
        result = "helps" if measures[beyond[0]]["better"] else "hurts"
    deciding = beyond[0] if beyond else next((n for n, *_ in MEASURES if n in measures), None)
    return {"result": result, "measures": measures, "deciding": deciding, "tries": tries(cases, deciding)}


def tries(cases: list[dict], name: str | None) -> dict | None:
    """The cases fixed on the deciding measure: {fixed, of (cases), repeat (tries with the fix per case)}. With
    repeated tries (pass^k, as in tau-bench, Yao et al. 2024) a case is fixed only when every try with the fix did
    better than the run without it, so one lucky run is never the whole story; with one try each, it counts cases."""
    if not name:
        return None
    higher = next(h for n, h, _ in MEASURES if n == name)

    def better(w, wo) -> bool:
        return float(w) > float(wo) if higher else float(w) < float(wo)
    fixed = of = 0
    repeat = 1
    for c in cases:
        wo = (c.get("without") or {}).get(name)
        withs = [(a or {}).get(name) for a in [c.get("with"), *(c.get("with_again") or [])]]
        if wo is None or withs[0] is None:
            continue
        repeat = max(repeat, len(withs))
        of += 1
        fixed += all(w is not None and better(w, wo) for w in withs)
    return {"fixed": fixed, "of": of, "repeat": repeat}


def stop_early(cases: list[dict], planned: int) -> bool:
    """Whether the answer is already clear: 2 cases beyond noise in the same direction (helps or hurts), with cases
    still to run."""
    return len(cases) < planned and len(cases) >= AGREE and grade(cases)["result"] in ("helps", "hurts")


def _num(k: float) -> str:
    return f"{k:.1f}".rstrip("0").rstrip(".") if k != int(k) else f"{int(k):,}"


def stop_group(proc, sig: int) -> None:
    """Signal a replay's process group. A group that is already gone is fine: Linux says ESRCH, and macOS says EPERM
    when the group's leader has exited but is not reaped yet."""
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def tries_text(t: dict | None) -> str:
    """"Fixed in 2 of 2 tries in 3 of 3 cases. " only when each case was tried more than once with the fix; else
    "Fixed in 3 of 3 cases, one try each. "; "Fixed in 0 of 3 cases. " when it fixed none."""
    if not t or not t.get("of"):
        return ""
    cases = f"{t['fixed']} of {t['of']} case{'' if t['of'] == 1 else 's'}"
    k = int(t.get("repeat") or 1)
    if not t["fixed"]:
        return f"Fixed in {cases}. "
    return f"Fixed in {k} of {k} tries in {cases}. " if k > 1 else f"Fixed in {cases}, one try each. "


def verdict_text(cases: list[dict], g: dict, judge: dict | None, notes: list[str] | None = None) -> str:
    def total(arm: str, name: str) -> float:
        return sum(c[arm][name] or 0 for c in cases)
    checked = [c for c in cases if c["with"]["check_ok"] is not None and c["without"]["check_ok"] is not None]

    def fc(k: float) -> str:
        return f"{k:g} failed call{'' if k == 1 else 's'}"
    if checked:
        w = f"{sum(c['with']['check_ok'] for c in checked)} of {len(checked)} passed your tests, {fc(total('with', 'failed_calls'))}"
        wo = f"{sum(c['without']['check_ok'] for c in checked)} of {len(checked)}, {fc(total('without', 'failed_calls'))}"
    else:
        w, wo = fc(total("with", "failed_calls")), fc(total("without", "failed_calls"))
    text = tries_text(g.get("tries")) + f"With the fix: {w}. Without: {wo}."
    name = g["deciding"]
    if g["result"] == "too few cases":
        text += " One case is too few to tell a real effect from noise."
    elif name:
        m = g["measures"][name]
        k = m["noise"]
        phrase = next(f(k) for n, _, f in MEASURES if n == name)
        if m.get("noise_cases", 1) > 1:
            phrase += f" on average over {m['noise_cases']} cases"
        tail = {"helps": "so this is beyond noise.", "within noise": "so this is within noise.",
                "hurts": "so this is beyond noise, and worse with the fix."}.get(g["result"])
        if g["result"] == "mixed":
            better = [WORDS[n][0] for n, m in g["measures"].items() if m["beyond_noise"] and m["better"]]
            worse = [WORDS[n][1] for n, m in g["measures"].items() if m["beyond_noise"] and not m["better"]]
            tail = f"so this is beyond noise but mixed: {', '.join(better)}, and {', '.join(worse)}."
        text += f" The two runs without it {phrase}, {tail}"
    for note in notes or []:
        text += f" {note}"
    if judge:
        k = sum(1 for c in judge["cases"] if c["preferred"] == "with")
        text += (f" A blind model judge preferred the run with the fix in {k} of {len(judge['cases'])} cases "
                 "(weaker evidence: no case had a check).")
    return text


def arm_words(arm: dict) -> str:
    """One arm of a case in words: `check passed, 0 failed calls, 2 turns, 110 tokens`."""
    check = {True: "check passed, ", False: "check failed, "}.get(arm.get("check_ok"), "")
    fc = arm.get("failed_calls", 0)
    ended = "" if arm.get("ended") == "finished" else f" ({arm.get('ended')})"
    return (f"{check}{fc} failed call{'' if fc == 1 else 's'}, {arm.get('turns', 0)} turns, "
            f"{arm.get('tokens', 0):,} tokens{ended}")


def latest_paired(conn, opportunity_key: str):
    """The newest finished paired test of a fix, or None."""
    return conn.execute("SELECT * FROM test_run WHERE kind = 'paired' AND opportunity_key = ? AND result != 'running' "
                        "ORDER BY started DESC LIMIT 1", (opportunity_key,)).fetchone()


class UsageLimit(Exception):
    """claude -p said the plan's usage limit is reached: stop, and wait for the next window (lab.py)."""

    def __init__(self, message: str, resets: datetime | None = None):
        super().__init__(message)
        self.resets = resets
        self.sessions: int | None = None


USAGE_LIMIT = re.compile(r"usage limit|limit reached|hit your (?:\w+ )?limit|rate[ _]limit|limit will reset|"
                         r"resets? (?:at|in) ", re.I)


def usage_limit(events: list[dict]) -> UsageLimit | None:
    """The usage limit a claude -p run stopped at, from its result event, or None. Claude Code words it as text (for
    example `Claude AI usage limit reached|1765400000` or `You've hit your limit · resets 3pm`); a trailing |epoch is
    read as the reset time. Not confirmed live: the wording is matched loosely."""
    done = next((ev for ev in reversed(events) if ev.get("type") == "result"), None)
    if not done or not (done.get("is_error") or done.get("subtype") not in (None, "success")):
        return None
    text = " ".join(str(x) for x in [done.get("result"), *(done.get("errors") or [])] if x)
    if done.get("subtype") in ("error_max_budget_usd", "error_max_turns") or not USAGE_LIMIT.search(text):
        return None
    m = re.search(r"\|(\d{9,11})\b", text)
    resets = datetime.fromtimestamp(int(m.group(1)), timezone.utc) if m else None
    return UsageLimit(text[:200], resets)


def paired_test(conn, t, details: dict, data_dir: Path, runner, rng) -> tuple[str, dict]:
    """Each case without the fix, then with it, then once more without it for the noise band (every case, or the first
    only when the plan said so). Stops early once 2 cases are beyond noise the same way. Then the judge, only when no
    case has a check. Returns (result, details to store); details["sessions"] is how many sessions ran. A usage limit
    raises UsageLimit."""
    entry = catalog.by_id(catalog.load(conn)).get(t["entry_id"]) if t["entry_id"] else None
    ablate = bool(details.get("ablate"))  # an applied fix (#19): removed first in every arm, placed again for "with"
    every = details.get("noise", "first") == "every"
    again = [f"with_{i}" for i in range(2, int(details.get("repeat") or 1) + 1)]  # more tries with the fix (pass^k)
    planned = details.get("cases", [])
    cases, judged, error, sessions = [], [], None, 0
    for n, case in enumerate(planned):
        run = conn.execute("SELECT * FROM run WHERE run_key = ?", (case["run"],)).fetchone()
        if not run:
            error = f"run {case['run']} is no longer in the store"
            break
        arms = {}
        for arm in ["without", "with", *again] + (["noise"] if n == 0 or every else []):
            folder, repo = make_folder(run, replays_dir(data_dir) / t["id"] / f"{n}-{arm}")
            try:
                if ablate:
                    remove_fix(folder, details.get("fix"))
                if arm == "with" or arm in again:
                    place_fix(folder, details.get("fix"), entry)
                sessions += 1
                arms[arm] = arm_run(conn, run, folder, case, runner)
            except UsageLimit as e:
                e.sessions = sessions  # they ran, so they count
                raise
            except Exception as e:  # recorded, so test_status can say what went wrong
                error = f"{type(e).__name__}: {e}"
            finally:
                remove_folder(folder, repo)
            if error:
                break
        if error:
            break
        if details.get("use_judge"):
            sessions += 1
            judged.append(judge_case(conn, run, arms, replays_dir(data_dir) / t["id"] / f"{n}-judge", runner, rng))
        def kept(a: dict) -> dict:
            return {f: v for f, v in a.items() if f not in ("answer", "changes", "limit")}
        cases.append({"run": case["run"], **{k: kept(a) for k, a in arms.items() if k not in again},
                      **({"with_again": [kept(arms[k]) for k in again]} if again else {})})
        if not judged and stop_early(cases, len(planned)):
            break
    out = {**details, "results": cases, "error": error, "sessions": sessions}
    if error:
        return "error", out
    g = grade(cases)
    judge = {"cases": judged, "evidence": "weaker"} if judged else None
    notes = []
    if len(cases) < len(planned):
        out["stopped_early"] = True
        notes.append(f"Stopped after {len(cases)} of {len(planned)} cases: the answer was clear.")
    if not every and len(cases) > 1:
        notes.append("The second run without the fix was made for the first case only: the weekly limit left too "
                     "few sessions for every case.")
    out.update(verdict=g, text=verdict_text(cases, g, judge, notes), **({"judge": judge} if judge else {}))
    if ablate:
        out["without_it"] = without_it_text(out)
    return g["result"], out


def run_job(data_dir: Path, ids: list[str], runner=None, rng=None) -> None:
    """Runs the tests test_start recorded. `runner` stands in for stream() (tests pass a fake claude)."""
    runner, rng = runner or stream, rng or random.Random()
    conn = connect(data_dir)
    for tid in ids:
        t = conn.execute("SELECT * FROM test_run WHERE id = ?", (tid,)).fetchone()
        if not t or t["result"] != "running":
            continue
        details = json.loads(t["details"] or "{}")
        if t["kind"] in ("paired", "ablate"):
            try:
                result, stored = paired_test(conn, t, details, data_dir, runner, rng)
            except UsageLimit as e:
                ran = getattr(e, "sessions", None)
                conn.execute("UPDATE test_run SET ended = ?, result = 'error', details = ?, "
                             "sessions = coalesce(?, sessions) WHERE id = ?",
                             (now(), json.dumps({**details, "error": f"usage limit: {e}", "sessions": ran}), ran, tid))
                shutil.rmtree(replays_dir(data_dir) / tid, ignore_errors=True)
                conn.close()
                raise
            except Exception as e:
                result, stored = "error", {**details, "error": f"{type(e).__name__}: {e}"}
            finally:
                shutil.rmtree(replays_dir(data_dir) / tid, ignore_errors=True)
            conn.execute("UPDATE test_run SET ended = ?, result = ?, details = ?, sessions = coalesce(?, sessions) "
                         "WHERE id = ?", (now(), result, json.dumps(stored), stored.get("sessions"), tid))
            continue
        entry = catalog.by_id(catalog.load(conn)).get(t["entry_id"]) if t["entry_id"] else None
        results, error = [], None
        for n, key in enumerate(details.get("runs", [])):
            run = conn.execute("SELECT * FROM run WHERE run_key = ?", (key,)).fetchone()
            if not run:
                error = f"run {key} is no longer in the store"
                break
            try:
                folder, repo = make_folder(run, replays_dir(data_dir) / tid / str(n))
            except Exception as e:  # recorded, so the test does not stay running and the next one still runs
                error = f"{type(e).__name__}: {e}"
                break
            try:
                if t["kind"] == "load_check":
                    results.append(load_check(conn, run, entry, folder, runner))
                else:
                    results.append(no_skill_run(conn, run, folder, details.get("check"), details.get("may_run", []),
                                                runner))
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
