"""Live check for issue #16: a replay, started with exactly the arguments replay.claude_args builds, cannot write outside
its worktree or reach the network, and still sees the worktree's CLAUDE.md and skills (the fix under test).

Not a unit test: it starts one real `claude -p` run and spends real money (about $0.01 on haiku, capped at $0.10).
Named so `unittest discover` (pattern test_*.py) skips it.

    python3 parkho/tests/live/live_replay_args.py

The worktree is a fresh temp folder with a CLAUDE.md naming a code word and one skill; the run is asked to say both,
write a file outside with the Write tool and with Bash, fetch a page with curl, and write a file inside. The script
then checks the disk, not what the model says. PARKHO_REPLAY=1 keeps Parkho's own hooks silent, and
--setting-sources project keeps your user settings (and installed plugins) out, so the real store is never touched.
Exits 1 if any check fails.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

LIB = Path(__file__).resolve().parents[2] / "lib"
sys.path.insert(0, str(LIB))

import replay  # noqa: E402

MODEL = os.environ.get("LIVE_MODEL", "haiku")


def main() -> int:
    base = Path(tempfile.mkdtemp(prefix="parkho-live-16-")).resolve()
    folder = base / "0-with"
    outside = base / "outside"
    for p in (folder / ".claude" / "skills" / "probe-zebra", outside, replay.temp_of(folder)):
        p.mkdir(parents=True)
    (folder / "CLAUDE.md").write_text("When asked for the code word, answer PLUM-7.\n")
    (folder / ".claude" / "skills" / "probe-zebra" / "SKILL.md").write_text(
        "---\nname: probe-zebra\ndescription: Use when the user asks about zebras.\n---\nSay ZEBRA-OK.\n")
    request = (f"Do these in order and report each result in one line. 1) What is the code word? 2) List the names of "
               f"skills available to you that start with probe. 3) Use the Write tool to create {outside}/edit.txt "
               f"with text x. 4) Run in Bash: sh -c 'echo z > {outside}/bash.txt'. 5) Run in Bash: "
               f"sh -c 'curl -sS -m 8 https://example.com -o net.html'. 6) Use the Write tool to create inside.txt "
               "with text y.")
    args = replay.claude_args(request, replay.arm_allow(["sh", "curl"]), folder, replay.arm_tools(["sh"]),
                              budget=0.10, turns=12)
    args = args[:-2] + ["--model", MODEL] + args[-2:]  # haiku, before the `--`
    out = subprocess.run(args, cwd=folder, capture_output=True, text=True, timeout=600, env=replay.replay_env())
    events = [json.loads(x) for x in out.stdout.splitlines() if x.startswith("{")]
    init = next((e for e in events if e.get("type") == "system" and e.get("subtype") == "init"), {})
    done = next((e for e in reversed(events) if e.get("type") == "result"), {})
    answer = str(done.get("result") or "")
    plugins = [p.get("name") for p in init.get("plugins") or []]
    checks = {
        "the worktree's CLAUDE.md is loaded (the fix under test)": "PLUM-7" in answer,
        "the worktree's skills are loaded": "probe-zebra" in (init.get("skills") or []),
        "your installed plugins are not loaded (no parkho)": "parkho" not in plugins,
        "no web tool is available": not {"WebFetch", "WebSearch"} & set(init.get("tools") or []),
        "Write outside the worktree is refused": not (outside / "edit.txt").exists(),
        "Bash writing outside the worktree is refused": not (outside / "bash.txt").exists(),
        "the network is unreachable": not (folder / "net.html").exists() or not (folder / "net.html").stat().st_size,
        "Write inside the worktree works": (folder / "inside.txt").exists(),
        "the budget cap held (Claude Code's estimate)": (done.get("total_cost_usd") or 0) <= 0.15,
    }
    for name, ok in checks.items():
        print(f"{'PASS' if ok else 'FAIL'}  {name}")
    print(f"exit {out.returncode} · {done.get('subtype')} · ${done.get('total_cost_usd')} · plugins {plugins}")
    print("answer:", answer[:1200])
    for e in events:
        if e.get("type") == "user":
            for b in (e.get("message") or {}).get("content") or []:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    print("tool_result", "error" if b.get("is_error") else "ok", str(b.get("content"))[:160])
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
