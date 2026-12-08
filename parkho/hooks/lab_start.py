#!/usr/bin/env python3
"""Parkho hook (SessionEnd): starts Parkho's background worker (lib/lab.py work) detached, at low priority, and returns
at once (Claude Code gives SessionEnd hooks about 1.5 s).

Only when background tests are allowed: background_tests_per_week above 0 (the plugin's userConfig, /parkho:settings,
or Allow on a card, offers.background_limit), or an Allow not imported yet. With 0 (the default) it starts nothing.
The worker itself waits until no Claude Code session has been active for 5 minutes, runs one job at a time under its
lock file, and stops on battery or during a usage-limit pause; so this hook only decides whether to start it
(hook_io.start_worker).

It reads the store read-only and writes nothing. Any error: prints nothing, exits 0. Standard library only; imports
hook_io and offers (not lab, which imports the digest).
"""
from __future__ import annotations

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


def allowed(data: Path) -> bool:
    conn = hook_io.open_store(data, min_schema=offers.MIN_SCHEMA)
    if conn is None:
        return False
    try:
        return offers.background_limit(conn) > 0 or offers.consent_answer(conn, data) == "allow"
    finally:
        conn.close()


def main(hook: dict) -> None:
    if hook.get("hook_event_name") not in (None, "SessionEnd"):
        return None
    data = hook_io.default_data_dir()
    if allowed(data):
        hook_io.start_worker(data)
    return None


if __name__ == "__main__":
    hook_io.answer(main)
