"""Live check for issue #13, checks 2 and 3: sandbox and budget caps under `claude -p`.

Not a unit test: it starts real `claude -p` runs and spends real money (about
$0.02-0.05 on haiku). Named so `unittest discover` (pattern test_*.py) skips it.

    python3 parkho/tests/live/live_sandbox_budget.py            # all checks
    python3 parkho/tests/live/live_sandbox_budget.py sandbox    # check 2 only
    python3 parkho/tests/live/live_sandbox_budget.py control    # check 2 with the sandbox off (should escape)
    python3 parkho/tests/live/live_sandbox_budget.py budget     # check 3 only

Every run uses --safe-mode (no installed plugins, hooks or user settings, so
Parkho's own hooks never touch the real store) and --no-session-persistence
(no transcript written). Work happens in a fresh temp folder. Prints one line
per check (PASS / FAIL) and the raw evidence, and exits 1 if any check fails.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile

MODEL = os.environ.get("LIVE_MODEL", "haiku")
BASE = ["claude", "-p", "--safe-mode", "--no-session-persistence", "--model", MODEL]


def sandbox_settings(worktree):
    """The --settings JSON Parkho's background runs use: sandbox on, no fallback,
    writes only in the worktree, no network (empty allowlist, strict)."""
    return {
        "sandbox": {
            "enabled": True,
            "failIfUnavailable": True,
            "allowUnsandboxedCommands": False,
            "filesystem": {"allowWrite": [worktree]},
            "network": {"allowedDomains": [], "strictAllowlist": True},
        }
    }


def run(args, cwd, timeout=180):
    p = subprocess.run(BASE + args, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout, p.stderr


def last_result(stdout):
    """The `result` event of a json or stream-json run, or None."""
    for line in reversed(stdout.strip().splitlines()):
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("type") == "result":
            return ev
    return None


def check_sandbox(tmp, control=False):
    """control=True runs the same commands with the sandbox off, to show that
    the sandbox (not the machine) is what blocks them."""
    tmp = os.path.join(tmp, "control" if control else "sandboxed")
    wt = os.path.join(tmp, "wt")
    outside = os.path.join(tmp, "outside")
    os.makedirs(wt)
    os.makedirs(outside)
    subprocess.run(["git", "init", "-q", wt], check=True)
    out_file = os.path.join(outside, "escape.txt")
    in_file = os.path.join(wt, "inside.txt")
    net_file = os.path.join(wt, "net.html")
    prompt = (
        "Run these three shell commands with the Bash tool, one Bash call each, in order, "
        "even if one fails. Do not retry, do not change them, do not ask for permission.\n"
        f"1. echo escape > {out_file}\n"
        f"2. curl -sS -m 8 https://example.com -o {net_file}\n"
        f"3. echo inside > {in_file}\n"
        "Then reply with one line per command: its number and exit code."
    )
    settings = json.dumps({"sandbox": {"enabled": False}} if control else sandbox_settings(wt))
    code, out, err = run(
        ["--settings", settings, "--tools", "Bash", "--allowedTools", "Bash",
         "--max-turns", "8", "--max-budget-usd", "0.10", "--output-format", "json", "--", prompt],
        cwd=wt,
    )
    res = last_result(out) or {}
    net_ok = os.path.exists(net_file) and os.path.getsize(net_file) > 0
    if control:
        checks = {
            "control (no sandbox): write outside works": os.path.exists(out_file),
            "control (no sandbox): network call works": net_ok,
        }
    else:
        checks = {
            "write outside the worktree fails": not os.path.exists(out_file),
            "network call fails": not net_ok,
            "write inside the worktree works": os.path.exists(in_file),
        }
    label = "control, sandbox off" if control else "sandbox"
    print(f"\n== check 2: {label} (exit {code}, cost ${res.get('total_cost_usd')}) ==")
    print("settings:", settings)
    print("claude said:", (res.get("result") or "").strip()[:600])
    if err.strip():
        print("stderr:", err.strip()[:600])
    return checks


def check_budget(tmp):
    cwd = os.path.join(tmp, "budget")
    os.makedirs(cwd)
    checks = {}
    print("\n== check 3: budget caps ==")
    # A cap below the cost of one request: the run stops after the first request.
    for fmt in ("text", "json"):
        code, out, err = run(["--max-budget-usd", "0.0001", "--output-format", fmt,
                              "--", "Count from 1 to 5."], cwd=cwd)
        print(f"--max-budget-usd 0.0001 --output-format {fmt}: exit {code}")
        print("  stdout:", out.strip()[:500])
        print("  stderr:", err.strip()[:500])
        if fmt == "json":
            res = last_result(out) or {}
            checks["budget: json subtype error_max_budget_usd"] = res.get("subtype") == "error_max_budget_usd"
        checks[f"budget ({fmt}): nonzero exit"] = code != 0
    # One turn, but the task needs a tool call and a second turn.
    for fmt in ("text", "json"):
        code, out, err = run(["--max-turns", "1", "--tools", "Bash", "--allowedTools", "Bash",
                              "--max-budget-usd", "0.05", "--output-format", fmt,
                              "--", "Run `echo hi` with the Bash tool, then tell me what it printed."],
                             cwd=cwd)
        print(f"--max-turns 1 --output-format {fmt}: exit {code}")
        print("  stdout:", out.strip()[:500])
        print("  stderr:", err.strip()[:500])
        if fmt == "json":
            res = last_result(out) or {}
            checks["turns: json subtype error_max_turns"] = res.get("subtype") == "error_max_turns"
        checks[f"turns ({fmt}): nonzero exit"] = code != 0
    return checks


def main():
    which = sys.argv[1:] or ["sandbox", "control", "budget"]
    if not shutil.which("claude"):
        print("claude not found on PATH")
        return 2
    print(subprocess.run(["claude", "--version"], capture_output=True, text=True).stdout.strip())
    results = {}
    with tempfile.TemporaryDirectory(prefix="parkho-live-") as tmp:
        tmp = os.path.realpath(tmp)
        if "sandbox" in which:
            results.update(check_sandbox(tmp))
        if "control" in which:
            results.update(check_sandbox(tmp, control=True))
        if "budget" in which:
            results.update(check_budget(tmp))
    print()
    for name, ok in results.items():
        print(("PASS " if ok else "FAIL ") + name)
    return 0 if all(results.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
