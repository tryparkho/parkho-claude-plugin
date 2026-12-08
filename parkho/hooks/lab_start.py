#!/usr/bin/env python3
"""Parkho hook (SessionEnd): starts Parkho's background worker (lib/lab.py work) detached, at low priority, and returns
at once (Claude Code gives SessionEnd hooks about 1.5 s).

Only when background tests are allowed: background_tests_per_week above 0 (the plugin's userConfig, /parkho:settings,
or Allow on a card, offers.background_limit), or an Allow not imported yet. With 0 (the default) it starts nothing.
The worker itself waits until no Claude Code session has been active for 5 minutes, runs one job at a time under its
lock file, and stops on battery or during a usage-limit pause; so this hook only decides whether to start it.

It reads the store read-only and writes nothing. Any error: prints nothing, exits 0. Standard library only; imports
hook_io and offers (not lab, which imports the digest).
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

LIB = Path(__file__).resolve().parent.parent / "lib"
sys.path.insert(0, str(LIB))

try:
    import hook_io  # noqa: E402
    import offers  # noqa: E402
except Exception:  # noqa: BLE001 (rule 3: an import that fails is an error too: nothing printed, exit 0)
    if __name__ == "__main__":
        sys.exit(0)
    raise

MIN_SCHEMA = 18
NO_SPAWN = "PSL_LAB_NO_SPAWN"


def allowed(data: Path) -> bool:
    conn = hook_io.open_store(data, min_schema=MIN_SCHEMA)
    if conn is None:
        return False
    try:
        return offers.background_limit(conn) > 0 or offers.consent_answer(conn, data) == "allow"
    finally:
        conn.close()


def command(data: Path) -> list[str]:
    """lab.py work at low priority: macOS background QoS (taskpolicy -b), else nice 10 (lab.low_priority)."""
    if sys.platform == "darwin" and Path("/usr/sbin/taskpolicy").exists():
        prefix = ["/usr/sbin/taskpolicy", "-b"]
    else:
        nice = shutil.which("nice")
        prefix = [nice, "-n", "10"] if nice else []
    return [*prefix, sys.executable, str(LIB / "lab.py"), "work", "--data", str(data)]


def main(hook: dict) -> None:
    if hook.get("hook_event_name") not in (None, "SessionEnd"):
        return None
    data = hook_io.default_data_dir()
    if not allowed(data) or os.environ.get(NO_SPAWN):
        return None
    folder = data / "lab"
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "lab.log").open("a") as log:
        subprocess.Popen(command(data), stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
                         cwd=str(folder))
    return None


if __name__ == "__main__":
    hook_io.answer(main)
