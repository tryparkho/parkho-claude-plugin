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
