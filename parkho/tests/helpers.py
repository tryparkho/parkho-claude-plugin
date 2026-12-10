"""Shared test helpers: a temporary store, home folder and transcripts root, and synthetic transcripts.

    from tests.helpers import StoreTestCase

    class MyTest(StoreTestCase):
        def test_x(self):
            repo = self.repo("api")
            self.session(repo, prompt="run the tests", command="npm test", error="Error: boom")
            self.digest()
            rows = self.conn().execute("SELECT * FROM run").fetchall()

Every test gets its own temp folder with PSL_HOME, PSL_DATA, PSL_CATALOG_DIR set to it (CLAUDE_PLUGIN_DATA unset),
so nothing reads or writes the real store or ~/.claude. PSL_CLAUDE_BIN points at a file that does not exist, so no
test can start the real claude (tests that need one write a fake). The environment is restored after each test.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

LIB = Path(__file__).resolve().parent.parent / "lib"
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

import ingest  # noqa: E402

ENV_KEYS = ("PSL_HOME", "PSL_DATA", "PSL_ROOT", "PSL_CATALOG_DIR", "PSL_CLAUDE_BIN", "CLAUDE_PLUGIN_DATA")


def record(kind: str, session: str, ts: str, content, cwd: Path, parent: str | None = None,
           version: str = "2.1.300", branch: str = "main", **extra) -> dict:
    """One transcript line: a user or assistant record as Claude Code writes it."""
    r = {"type": kind, "uuid": str(uuid.uuid4()), "parentUuid": parent, "sessionId": session, "timestamp": ts,
         "cwd": str(cwd), "gitBranch": branch, "version": version, "entrypoint": "cli",
         "message": {"role": kind, "content": content}}
    r.update(extra)
    return r


def session_lines(sid: str, cwd: Path, ts: str = "2026-12-01T10:00:00Z", prompt: str = "please run the tests",
                  command: str | None = "npm test", error: str | None = None, model: str = "claude-opus-5",
                  version: str = "2.1.300", call_at: int = 5, branch: str = "main") -> list[dict]:
    """A one-run session: a prompt, then (optionally) one Bash call `call_at` seconds in (the run's active time;
    under 55) and its result 5 seconds later. Times step by seconds from ts."""
    base = ts[:-3]  # "2026-12-01T10:00:" ; seconds are appended below
    at = lambda s: f"{base}{s:02d}Z"  # noqa: E731
    p = record("user", sid, at(0), prompt, cwd, version=version, branch=branch)
    lines = [p]
    a = record("assistant", sid, at(call_at), [{"type": "text", "text": "ok"}] if not command else
               [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": command}}],
               cwd, p["uuid"], version=version, branch=branch, requestId=f"req-{sid[:8]}")
    a["message"].update({"model": model, "usage": {"input_tokens": 10, "output_tokens": 5}})
    lines.append(a)
    if command:
        lines.append(record("user", sid, at(call_at + 5), [{"type": "tool_result", "tool_use_id": "t1", "is_error": bool(error),
                                                    "content": f"Exit code 1\n{error}" if error else "ok"}],
                            cwd, a["uuid"], version=version, branch=branch))
    return lines


def runs_lines(sid: str, cwd: Path, runs: list[tuple[str, list]], ts: str = "2026-12-01T10:00:00Z",
               model: str = "claude-opus-5", version: str = "2.1.300", branch: str = "main") -> list[dict]:
    """A session of several runs: each (prompt, calls), the prompt over 5 words so it starts a run. A call is
    ("Bash", command, error or None[, output]), ("Skill", name), or (tool, file_path) for Edit/Write/Read. A Bash
    call that succeeds prints its output ("ok" if none given). Records are 5 seconds apart."""
    from datetime import datetime, timedelta
    t0 = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ")
    clock = iter(range(0, 10**6, 5))
    at = lambda: (t0 + timedelta(seconds=next(clock))).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
    lines, parent, n = [], None, 0
    for prompt, calls in runs:
        p = record("user", sid, at(), prompt, cwd, parent, version=version, branch=branch)
        lines.append(p)
        parent = p["uuid"]
        for call in calls:
            n += 1
            tid = f"t{n}"
            output = "ok"
            if call[0] == "Bash":
                inp, error = {"command": call[1]}, call[2]
                output = call[3] if len(call) > 3 else output
            elif call[0] == "Skill":
                inp, error = {"skill": call[1]}, None
            else:
                inp, error = {"file_path": str(cwd / call[1])}, None
            a = record("assistant", sid, at(), [{"type": "tool_use", "id": tid, "name": call[0], "input": inp}],
                       cwd, parent, version=version, branch=branch, requestId=f"req-{sid[:8]}-{n}")
            a["message"].update({"model": model, "usage": {"input_tokens": 10, "output_tokens": 5}})
            r = record("user", sid, at(), [{"type": "tool_result", "tool_use_id": tid, "is_error": bool(error),
                                             "content": f"Exit code 1\n{error}" if error else output}],
                       cwd, a["uuid"], version=version, branch=branch)
            lines += [a, r]
            parent = r["uuid"]
    return lines


class StoreTestCase(unittest.TestCase):
    """A temp home (with ~/.claude), transcripts root and store per test."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="parkho-test-")).resolve()
        self.home = self.tmp / "home"
        (self.home / ".claude").mkdir(parents=True)
        self.root = self.tmp / "projects"
        self.root.mkdir()
        self.data = self.tmp / "data"
        self._env = {k: os.environ.get(k) for k in ENV_KEYS}
        os.environ.pop("CLAUDE_PLUGIN_DATA", None)
        os.environ.update({"PSL_HOME": str(self.home), "PSL_DATA": str(self.data), "PSL_ROOT": str(self.root),
                           "PSL_CATALOG_DIR": str(self.tmp / "catalog"),
                           # never the real claude: background work in a test fails at once unless it sets a fake
                           "PSL_CLAUDE_BIN": str(self.tmp / "no-claude-in-tests")})
        self._conns = []

    def tearDown(self) -> None:
        for c in self._conns:
            c.close()
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ------------------------------------------------------------ building

    def repo(self, name: str = "api") -> Path:
        """A real git repository (git_root and start_commit need one)."""
        path = self.tmp / "repos" / name
        path.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(path)], check=True)
        return path

    def session(self, cwd: Path, sid: str | None = None, **kw) -> str:
        """Writes one session transcript where Claude Code would; kwargs go to session_lines. Returns its id."""
        sid = sid or str(uuid.uuid4())
        proj = self.root / ingest.project_dir_name(cwd)
        proj.mkdir(parents=True, exist_ok=True)
        (proj / f"{sid}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in session_lines(sid, cwd, **kw)))
        return sid

    def session_of_runs(self, cwd: Path, runs: list[tuple[str, list]], sid: str | None = None, **kw) -> str:
        """Writes one session of several runs (see runs_lines). Returns its id."""
        sid = sid or str(uuid.uuid4())
        proj = self.root / ingest.project_dir_name(cwd)
        proj.mkdir(parents=True, exist_ok=True)
        (proj / f"{sid}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in runs_lines(sid, cwd, runs, **kw)))
        return sid

    def write(self, path: Path, text: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def write_json(self, path: Path, data) -> Path:
        return self.write(path, json.dumps(data, indent=2))

    # ------------------------------------------------------------ running

    def digest(self) -> dict:
        """What the hooks run: read new transcript lines, then roll up when anything (or the setup) changed."""
        return ingest.run(self.root, self.data, quiet=True)

    def verify(self) -> subprocess.CompletedProcess:
        """lib/verify.py against this test's store: the store matches its transcripts and its invariants hold."""
        return subprocess.run([sys.executable, str(LIB / "verify.py"), "--data", str(self.data)],
                              capture_output=True, text=True, timeout=60, env=dict(os.environ))

    def conn(self):
        c = ingest.connect(self.data)
        self._conns.append(c)
        return c

    def mcp(self):
        """The MCP server module, pointed at this test's store (call its tool_* functions with an args dict)."""
        import mcp_server
        if mcp_server.STATE["conn"] is not None:
            mcp_server.STATE["conn"].close()
        mcp_server.STATE.update(conn=None, data=self.data)
        self.addCleanup(mcp_server.STATE.update, conn=None)  # cleanups run last first: close, then forget
        self.addCleanup(lambda: mcp_server.STATE["conn"] and mcp_server.STATE["conn"].close())
        return mcp_server

    def rows(self, sql: str, *params) -> list[dict]:
        c = self.conn()
        return [dict(r) for r in c.execute(sql, params)]
