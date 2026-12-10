# Parkho tests

Standard library `unittest`. Each test builds its own store from synthetic transcripts in a temp folder.

## Run

From the repository root:

```
python3 -m unittest discover -s parkho/tests -t parkho        # all
python3 -m unittest discover -s parkho/tests -t parkho -v     # with names
python3 -m unittest discover -s parkho/tests -t parkho -p 'test_setup_change.py'
```

Or from `parkho/`: `python3 -m unittest discover -s tests -t .`

`-t parkho` matters: the tests import `tests.helpers`, so the top-level folder is `parkho/`, not the repository root.

## Helpers (`helpers.py`)

`StoreTestCase` gives each test a temp folder with:

- `self.home`: a home folder with `.claude/` (`PSL_HOME`), so setup files are read from here, not `~/.claude`;
- `self.root`: the transcripts root (`PSL_ROOT`); `self.data`: the store (`PSL_DATA`); `PSL_CATALOG_DIR` points into the temp folder and `CLAUDE_PLUGIN_DATA` is unset. The environment is restored after each test.

Building:

- `self.repo("api")`: a real `git init` repository (runs need a git root).
- `self.session(repo, ts=..., prompt=..., command="npm test", error="Error: ...", model=..., version=..., call_at=5)`: writes one session transcript (a prompt, one Bash call `call_at` seconds in, which is the run's active time, and its result) where Claude Code would. Returns the session id. For other shapes, write lines from `helpers.record(...)` yourself.
- `self.session_of_runs(repo, [(prompt, calls), ...], ts=...)`: one session of several runs; a call is `("Bash", command, error or None)` or `(tool, file)` for Edit, Write or Read. Records are 5 seconds apart.
- `self.write(path, text)`, `self.write_json(path, data)`: setup files (CLAUDE.md, settings, skills).

Running and reading:

- `self.digest()`: what the hooks run (`ingest.run`): reads new lines, rolls up when anything or the setup changed.
- `self.rows(sql, *params)`: rows as dicts; `self.conn()`: an open store connection (closed after the test).
- `self.mcp()`: the MCP server module pointed at this store; call `server.tool_decide({...})` or `server.TOOLS[name][2]({...})`.
- `self.verify()`: runs `lib/verify.py` on the store; assert `returncode == 0`.

Hooks: set `PSL_HOOK_NO_SPAWN=1` so `hooks/nudge.py` does not start its background digest (test_nudge.py does, except where it tests that digest). Run them with `subprocess.run([sys.executable, "parkho/hooks/<hook>.py"], input=json.dumps(payload), env=dict(os.environ), capture_output=True, timeout=5)` inside a test, so they see the temp store.

Replays: no test starts a real `claude -p`. Set `PSL_REPLAY_NO_SPAWN=1` so `replay.start` records the test without starting its background job, then call `replay.run_job(data, ids, runner=fake, rng=random.Random(seed))`; the fake runner takes `(args, cwd, timeout, stop=None)` and returns `(stream-json events, how it ended)` (see `test_replay_paired.py`).

Background drafts (`lab.py`): `StoreTestCase` points `PSL_CLAUDE_BIN` at a file that does not exist, so nothing can reach the real `claude`. `test_lab.py` writes a fake `claude` script that prints a `result` JSON and records its arguments; `lab.after_digest` only queues jobs (the SessionEnd hook starts the worker through `hook_io.start_worker`, which `PSL_LAB_NO_SPAWN=1` stops); call `lab.run_job(data, job_id)` to run one.

## Live checks (not run in CI)

`tests/live/` holds scripts that start real `claude -p` runs and spend a few cents; `unittest discover` skips them (they are not named `test_*.py`). `python3 parkho/tests/live/live_sandbox_budget.py` repeats issue #13 checks 2 and 3: the sandbox settings background runs use (no writes outside the worktree, no network, writes inside work, plus a control run with the sandbox off) and how `--max-budget-usd` and `--max-turns` stop a run (exit 1; json `subtype` `error_max_budget_usd` / `error_max_turns`). Runs use `--safe-mode --no-session-persistence`, so no plugin hook or transcript touches your store.

`python3 parkho/tests/live/live_replay_args.py` (#16) starts one replay with exactly the arguments `replay.claude_args` builds (about $0.01 on haiku, capped at $0.10) and checks the disk: the worktree's CLAUDE.md and skills load, your installed plugins do not, no web tool is offered, Write and Bash cannot write outside the worktree, the network is unreachable, and a write inside works. Last run 2026-12-08 on Claude Code 2.1.339: all pass.

`python3 parkho/tests/live/live_dashboard_chat.py` (#27) asks two questions with exactly the arguments `chat.claude_args` builds (a few cents on haiku) in a fresh temp store: the chat tool server connects and its `sql` tool is the only tool, your plugins are not loaded, the sql tool answers, and a follow-up started with `--resume` remembers the first question. It removes the two runs' transcripts from `~/.claude/projects` afterwards. Last run 2026-12-10 on Claude Code 2.1.341: all pass ($0.004).

Background work in unit tests: `tests/test_lab_queue.py` puts a fake `claude` on `PSL_CLAUDE_BIN` (it answers a draft and stream-json replays; a mode file makes it show no effect or a usage limit) and drives `lab.work(wait=False)`. `PSL_LAB_NO_SPAWN=1` stops any process from starting; `PSL_LAB_IDLE_S`, `PSL_LAB_MAX_WAIT_S` and `PSL_LAB_POWER` (ac | battery) stand in for the idle wait and the power source.
