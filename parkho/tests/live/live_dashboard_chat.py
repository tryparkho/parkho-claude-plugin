"""Live check for issue #27: the dashboard chat's claude -p arguments (chat.claude_args) work with the real CLI on
the user's plan: the chat tool server connects and is the only tool, the sql tool answers, and a follow-up started
with --resume in the same folder keeps the conversation (it is not run with --setting-sources "" anywhere else).

Not a unit test: it starts two real `claude -p` runs and spends real money (a few cents on haiku, each capped at
chat.MAX_BUDGET_USD). Named so `unittest discover` (pattern test_*.py) skips it.

    python3 parkho/tests/live/live_dashboard_chat.py

It uses a fresh temp store (an empty transcripts folder digested), and removes the two runs' transcripts from
~/.claude/projects afterwards, so your own store never reads them as Sessions. Exits 1 if any check fails.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

LIB = Path(__file__).resolve().parents[2] / "lib"
sys.path.insert(0, str(LIB))

import chat  # noqa: E402
import ingest  # noqa: E402
import replay  # noqa: E402

MODEL = os.environ.get("LIVE_MODEL", "haiku")


def run(data: Path, chat_id: str, resume: bool, question: str) -> list[dict]:
    args = chat.claude_args(data, chat_id, resume, question)
    args = args[:-2] + ["--model", MODEL] + args[-2:]  # haiku, before the `--`
    cwd = chat.workdir(data)
    cwd.mkdir(parents=True, exist_ok=True)
    out = subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=600, env=replay.replay_env())
    return [json.loads(x) for x in out.stdout.splitlines() if x.startswith("{")]


def main() -> int:
    base = Path(tempfile.mkdtemp(prefix="parkho-live-27-")).resolve()
    data, root = base / "data", base / "projects"
    root.mkdir()
    ingest.run(root, data, quiet=True)          # an empty store: the sql tool can open it
    chat_id = str(uuid.uuid4())
    try:
        first = run(data, chat_id, False, "Remember the code word PLUM-7. Then use the sql tool to count the rows "
                                          "of the session table and tell me the number.")
        second = run(data, chat_id, True, "What was the code word I gave you? Answer with the code word only.")
    finally:
        shutil.rmtree(Path.home() / ".claude" / "projects" / ingest.project_dir_name(chat.workdir(data)),
                      ignore_errors=True)
    init = next((e for e in first if e.get("type") == "system" and e.get("subtype") == "init"), {})
    done1 = next((e for e in reversed(first) if e.get("type") == "result"), {})
    done2 = next((e for e in reversed(second) if e.get("type") == "result"), {})
    sql_calls = [b for e in first if e.get("type") == "assistant"
                 for b in (e.get("message") or {}).get("content") or [] if b.get("type") == "tool_use"]
    sql_results = [b for e in first if e.get("type") == "user"
                   for b in (e.get("message") or {}).get("content") or [] if isinstance(b, dict)
                   and b.get("type") == "tool_result"]
    checks = {
        "the chat tool server connects": any(s.get("name") == "dash" and s.get("status") == "connected"
                                             for s in init.get("mcp_servers") or []),
        "its sql tool is the only tool": init.get("tools") == ["mcp__dash__sql"],
        "your installed plugins are not loaded (no parkho)": "parkho" not in [p.get("name")
                                                                              for p in init.get("plugins") or []],
        "the agent called the sql tool": any(b.get("name") == "mcp__dash__sql" for b in sql_calls),
        "the sql tool answered": bool(sql_results) and not any(b.get("is_error") for b in sql_results),
        "the first question finished": done1.get("subtype") == "success" and not done1.get("is_error"),
        "the follow-up continued the same session": done2.get("session_id") == chat_id,
        "the follow-up remembers the first question (--resume)": "PLUM-7" in str(done2.get("result") or ""),
    }
    for name, ok in checks.items():
        print(("PASS " if ok else "FAIL ") + name)
    print(f"cost: ${(done1.get('total_cost_usd') or 0) + (done2.get('total_cost_usd') or 0):.4f}; "
          f"answers: {done1.get('result')!r} / {done2.get('result')!r}")
    shutil.rmtree(base, ignore_errors=True)
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
