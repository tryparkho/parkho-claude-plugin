-- Transcript store, layers L0 to L3. Two SQLite files:
--   index.sqlite     L0 source_file, L2 event, L3 turn, L4 session/task, L5 run, L6 workflow. No prompt, reply or
--                    tool-output text.
--   evidence.sqlite  L1 record (attached as `ev`): the only place text lives, trimmed, redacted and compressed.
-- Every row above L1 points down by (file_key, line_no): the line of the transcript it came from.

CREATE TABLE IF NOT EXISTS meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

-- L0: one row per transcript file (a session's main file, or one of its subagents' files).
CREATE TABLE IF NOT EXISTS source_file (
  file_key     TEXT PRIMARY KEY,   -- "<session_id>", or "<session_id>/<agent_id>" for a subagent
  path         TEXT NOT NULL UNIQUE,
  session_id   TEXT NOT NULL,
  agent_id     TEXT,               -- from the file name agent-<agent_id>.jsonl; NULL for the main file
  project_dir  TEXT NOT NULL,      -- folder name under ~/.claude/projects
  cwd          TEXT,
  git_branch   TEXT,
  entrypoint   TEXT,               -- cli, claude-desktop, sdk-ts, ...
  version      TEXT,               -- Claude Code version that wrote the first record
  title        TEXT,               -- customTitle if set, else aiTitle
  created      REAL,               -- file creation time; decides which copy of a shared record counts
  bytes_read   INTEGER NOT NULL DEFAULT 0,  -- always ends at a line break
  lines_read   INTEGER NOT NULL DEFAULT 0,
  size         INTEGER,
  mtime        REAL,
  head_hash    TEXT,               -- hash of the first 4 KB, to notice a file that was rewritten
  first_seen   TEXT NOT NULL,
  last_read    TEXT,
  gone_at      TEXT,               -- when the original disappeared (Claude Code deletes after 30 days)
  mcp_servers  TEXT                -- JSON list: MCP servers the file's tool lists named (mcp__<server>__ form);
                                   -- NULL until read. Names only, never their settings
);
CREATE INDEX IF NOT EXISTS source_file_session ON source_file(session_id);

-- L1: one row per kept transcript line (user, assistant, system and title records).
-- An ordinary rowid table: payloads average about 1 KB, which WITHOUT ROWID stores poorly (it tripled the file).
CREATE TABLE IF NOT EXISTS ev.record (
  id          INTEGER PRIMARY KEY,
  file_key    TEXT NOT NULL,
  line_no     INTEGER NOT NULL,    -- 1-based, as `sed -n <line_no>p` counts
  uuid        TEXT,
  parent_uuid TEXT,
  type        TEXT NOT NULL,
  ts          TEXT,
  request_id  TEXT,
  prompt_id   TEXT,
  raw_bytes   INTEGER NOT NULL,    -- size of the original line
  payload     BLOB NOT NULL,       -- zlib-compressed JSON: trimmed, secrets redacted
  UNIQUE (file_key, line_no)
);
CREATE INDEX IF NOT EXISTS ev.record_uuid ON record(file_key, uuid);
CREATE INDEX IF NOT EXISTS ev.record_uuid_only ON record(uuid);

-- Errors with paths, numbers, quoted text and hex ids replaced, so the same error can be counted across sessions.
CREATE TABLE IF NOT EXISTS error_template (
  id       INTEGER PRIMARY KEY,
  template TEXT NOT NULL UNIQUE
);

-- Shell commands with their values replaced (URLs keep their host), so the same command can be counted.
CREATE TABLE IF NOT EXISTS command_template (
  id       INTEGER PRIMARY KEY,
  template TEXT NOT NULL UNIQUE
);

-- L2: one row per prompt, reply, tool call (joined with its result), compaction, turn end or API request.
CREATE TABLE IF NOT EXISTS event (
  file_key          TEXT NOT NULL,
  line_no           INTEGER NOT NULL,   -- the L1 record this event came from
  block             INTEGER NOT NULL,   -- content block index in that record (-1 for usage)
  session_id        TEXT NOT NULL,
  agent_id          TEXT,
  copied_from       TEXT,               -- set when this record is a copy (same uuid) of one in that file, as
                                        -- in a forked or resumed session; copies are left out of L3 and up
  turn_seq          INTEGER,            -- the L3 turn it belongs to (NULL for copies)
  ts                TEXT,
  kind              TEXT NOT NULL,      -- prompt | slash | own_command | interrupt | notice | reply
                                        -- | tool_call | compaction | turn_end | usage
  -- prompt, slash, notice
  origin            TEXT,               -- human, task-notification, peer, scheduled, ...
  words             INTEGER,
  pasted_chars      INTEGER,
  quoted_chars      INTEGER,            -- of pasted_chars: text that repeats what the session already showed
                                        -- (the agent's replies, tool output), so not brought from another app
  images            INTEGER,
  via_button        INTEGER,            -- 1: you clicked a suggested reply
  fingerprint       TEXT,               -- MinHash of the request's 3-word shingles (or, for an Agent call, of
                                        -- what was delegated); no text
  word_hashes       TEXT,               -- JSON: the request's meaningful words, hashed (compared by overlap)
  -- tool_call
  tool              TEXT,
  tool_use_id       TEXT,
  input_hash        TEXT,               -- hash of the full input: equal hashes = the identical call
  input_chars       INTEGER,
  command_class     TEXT,               -- Bash only: "git push", "pnpm test", "ls"
  command_template_id INTEGER REFERENCES command_template(id),  -- Bash only: the command with values replaced
  hosts             TEXT,               -- JSON list: external hosts reached (WebFetch URL, URLs in a command, gh)
  skill             TEXT,               -- Skill tool, a SKILL.md read, or a slash command
  subagent_type     TEXT,
  subagent_id       TEXT,               -- links an Agent call to the file_key "<session>/<subagent_id>"
  paths             TEXT,               -- JSON list, relative to cwd where possible
  arg_files         TEXT,               -- Bash only, JSON list: files the command names (arguments, redirect
                                        -- targets), relative to cwd, so a blocked command can be matched to a
                                        -- deny rule such as Read(./.env.*)
  status            TEXT,               -- pending | ok | error | blocked | rejected_by_you | interrupted
  soft_error        INTEGER,            -- 1: exit code 1 and no error words in the output
  decided_by        TEXT,               -- permissionDecision.source: config, user_temporary, ...
  reason            TEXT,               -- why it was blocked: classifier category or rule type
  rule_source       TEXT,               -- the settings a blocking rule came from: projectSettings, userSettings, ...
  exit_code         INTEGER,
  error_template_id INTEGER REFERENCES error_template(id),
  result_line       INTEGER,            -- the L1 record holding the tool result
  result_chars      INTEGER,
  duration_ms       INTEGER,
  user_modified     INTEGER,            -- 1: you changed the agent's proposed edit
  opens_pr          INTEGER,            -- 1: a Bash command that runs `gh pr create` (read from the whole command)
  pr_repo           TEXT,               -- Bash `gh pr create` that succeeded: the pull request it opened, as
  pr_number         INTEGER,            -- owner/name and number (no other text from its output)
  -- reply
  chars             INTEGER,
  stop_reason       TEXT,
  attribution_skill TEXT,               -- the skill that drove this step (attributionSkill)
  -- usage: one row per API request
  request_id        TEXT,
  model             TEXT,
  tokens_in         INTEGER,            -- input + cache writes + cache reads
  tokens_out        INTEGER,
  tokens_input      INTEGER,            -- the split, priced with prices.json (units.py): uncached input,
  tokens_cache_write_5m INTEGER,        -- cache writes (5-minute and 1-hour) and cache reads
  tokens_cache_write_1h INTEGER,
  tokens_cache_read INTEGER,
  usage_mode        TEXT,               -- NULL: standard pricing; else what prices.json does not hold ("fast")
  -- compaction
  trigger           TEXT,
  pre_tokens        INTEGER,
  post_tokens       INTEGER,
  extractor_version INTEGER NOT NULL,
  PRIMARY KEY (file_key, line_no, block)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS event_tool_use ON event(file_key, tool_use_id) WHERE tool_use_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS event_request  ON event(file_key, request_id)  WHERE request_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS event_error    ON event(error_template_id)     WHERE error_template_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS event_session  ON event(session_id, kind);
CREATE INDEX IF NOT EXISTS event_turn     ON event(file_key, turn_seq);

-- L3: one row per turn: from one of your prompts (or a notice) up to the next one.
CREATE TABLE IF NOT EXISTS turn (
  file_key               TEXT NOT NULL,
  seq                    INTEGER NOT NULL,  -- 1-based within the file
  session_id             TEXT NOT NULL,
  agent_id               TEXT,
  opened_by              TEXT NOT NULL,     -- prompt | slash | notice | start
  opener_line            INTEGER,           -- the opening message's L1 line (its text is there)
  start_line             INTEGER NOT NULL,
  end_line               INTEGER NOT NULL,
  start_ts               TEXT,
  end_ts                 TEXT,
  duration_ms            INTEGER,           -- Claude Code's own turn_duration when present
  active_s               INTEGER,           -- time between records, each gap over 5 minutes counted as 5 minutes
  tool_calls             INTEGER NOT NULL,
  errors                 INTEGER NOT NULL,  -- not counting soft errors
  soft_errors            INTEGER NOT NULL,
  same_call_failed_again INTEGER NOT NULL,  -- identical calls (same input_hash) that failed 2+ times
  same_error_again       INTEGER NOT NULL,  -- error templates hit 2+ times, whatever the calls were
  blocked                INTEGER NOT NULL,  -- by a rule, the classifier or a hook
  rejected_by_you        INTEGER NOT NULL,
  interrupts             INTEGER NOT NULL,
  own_commands           INTEGER NOT NULL,  -- commands you ran yourself with !
  approved_by_you        INTEGER NOT NULL,  -- permission prompts you answered yes
  replies                INTEGER NOT NULL,
  compactions            INTEGER NOT NULL,
  subagents              INTEGER NOT NULL,
  files_touched          INTEGER NOT NULL,
  skills                 TEXT,              -- JSON list, in order of first use
  command_seq            TEXT,              -- JSON list of command classes, repeats in a row collapsed
  tokens_in              INTEGER,
  tokens_out             INTEGER,
  asked_again_of         INTEGER,           -- seq of an earlier turn with a near-identical request
  extractor_version      INTEGER NOT NULL,
  PRIMARY KEY (file_key, seq)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS turn_session ON turn(session_id);

-- ============================================================ L4 to L6
-- Rebuilt in full from L0 to L3 after every ingest (they are global: baselines and grouping span all sessions).

-- L4: one row per session (main file plus its subagents).
CREATE TABLE IF NOT EXISTS session (
  session_id          TEXT PRIMARY KEY,
  file_key            TEXT NOT NULL,      -- the main transcript's L0 row
  cwd                 TEXT,
  repo                TEXT,               -- git root above cwd (cwd when there is none)
  branch              TEXT,
  task_key            TEXT,               -- repo + branch
  entrypoint          TEXT,
  version             TEXT,
  title               TEXT,
  gone                INTEGER NOT NULL,   -- 1: Claude Code deleted the original
  start_ts            TEXT,
  end_ts              TEXT,
  active_s            INTEGER NOT NULL,
  turns               INTEGER NOT NULL,
  prompts             INTEGER NOT NULL,   -- turns you opened (prompt or slash command)
  runs                INTEGER NOT NULL,
  tool_calls          INTEGER NOT NULL,   -- main file only
  errors              INTEGER NOT NULL,
  soft_errors         INTEGER NOT NULL,
  blocked             INTEGER NOT NULL,
  rejected_by_you     INTEGER NOT NULL,
  interrupts          INTEGER NOT NULL,
  own_commands        INTEGER NOT NULL,
  compactions         INTEGER NOT NULL,
  tokens_in           INTEGER NOT NULL,
  tokens_out          INTEGER NOT NULL,
  subagent_files      INTEGER NOT NULL,
  subagent_tool_calls INTEGER NOT NULL,
  subagent_errors     INTEGER NOT NULL,
  mcp_servers         TEXT                -- JSON list: MCP servers the session could call (its tool lists, its calls)
);

-- L4: each session's work type (glossary; rules in work_type.py), one row per type: every session with turns has
-- one or two. To group cost by work type: JOIN run ON run.session_id; a session with two types counts under both
-- (rank = 1 only gives each session once, by its main type).
CREATE TABLE IF NOT EXISTS session_work_type (
  session_id TEXT NOT NULL,
  work_type  TEXT NOT NULL,           -- code_change | testing | documentation | code_review | question | other
  rank       INTEGER NOT NULL,        -- 1: the main type (the highest score), 2: the second
  PRIMARY KEY (session_id, work_type)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS session_work_type_type ON session_work_type(work_type);

-- L4: one row per repository + branch: the sessions that worked on it.
CREATE TABLE IF NOT EXISTS task (
  task_key  TEXT PRIMARY KEY,
  repo      TEXT,
  branch    TEXT,
  sessions  INTEGER NOT NULL,
  runs      INTEGER NOT NULL,
  first_ts  TEXT,
  last_ts   TEXT,
  active_s  INTEGER NOT NULL
);

-- L5: one row per run: a request of yours and the follow-ups that continue it ("yes", a clicked suggestion).
CREATE TABLE IF NOT EXISTS run (
  run_key                TEXT PRIMARY KEY,  -- "<session_id>@<first turn seq>"
  session_id             TEXT NOT NULL,
  file_key               TEXT NOT NULL,
  first_seq              INTEGER NOT NULL,
  last_seq               INTEGER NOT NULL,
  opener_line            INTEGER,           -- the request's L1 line (its text is there)
  opened_by              TEXT NOT NULL,
  entry_skill            TEXT,              -- the slash command the run started with
  skills                 TEXT,              -- JSON: every skill used in the run
  fingerprint            TEXT,              -- MinHash of the request
  request_words          INTEGER,
  pasted_chars           INTEGER,           -- text you pasted into the request from outside the session
  day                    TEXT NOT NULL,     -- local date of the start
  start_ts               TEXT,
  end_ts                 TEXT,
  active_s               INTEGER NOT NULL,
  turns                  INTEGER NOT NULL,
  tool_calls             INTEGER NOT NULL,  -- including subagents
  errors                 INTEGER NOT NULL,  -- including subagents, not counting soft errors
  soft_errors            INTEGER NOT NULL,
  same_error_again       INTEGER NOT NULL,
  same_call_failed_again INTEGER NOT NULL,
  blocked                INTEGER NOT NULL,
  rejected_by_you        INTEGER NOT NULL,
  interrupts             INTEGER NOT NULL,
  own_commands           INTEGER NOT NULL,
  asked_again            INTEGER NOT NULL,
  approved_by_you        INTEGER NOT NULL,  -- permission prompts you answered yes, including subagents'
  step_ins               INTEGER NOT NULL,  -- asked_again + rejected_by_you + interrupts + own_commands + approved_by_you
  tokens_input           INTEGER NOT NULL,  -- the run's API requests (subagents too), each counted once
  tokens_cache_write     INTEGER NOT NULL,
  tokens_cache_read      INTEGER NOT NULL,
  tokens_output          INTEGER NOT NULL,
  cost_usd               REAL,              -- at API prices (prices.json), the requests that have a price
  unpriced_tokens        INTEGER NOT NULL,  -- tokens of requests with no price (unknown model, fast mode)
  subagents              INTEGER NOT NULL,
  subagent_tool_calls    INTEGER NOT NULL,
  repo                   TEXT,
  area                   TEXT,              -- JSON: top-level folders touched
  command_set            TEXT,              -- JSON: distinctive command classes (not ls, cat, grep, ...)
  command_seq            TEXT,              -- JSON: command classes in order, main file
  tools                  TEXT,              -- JSON: calls per tool
  error_templates        TEXT,              -- JSON: error_template ids hit
  struggle               INTEGER NOT NULL,  -- 1: at least one struggle reason
  struggle_reasons       TEXT,              -- JSON list, e.g. "same error again ×2"
  investigation          INTEGER NOT NULL,  -- 1: the investigating agent's own work; never part of a workflow
  word_hashes            TEXT,              -- JSON: the request's meaningful words, hashed
  error_chains           INTEGER NOT NULL,  -- times 3+ errors came in a row before anything succeeded
  longest_error_chain    INTEGER NOT NULL,
  steps_before_edit      INTEGER,           -- tool calls before the first edit (NULL: no edit): finding its way
  commits_made           INTEGER NOT NULL,  -- how it ended: commits, push, pull request, files changed
  pushed                 INTEGER NOT NULL,
  pr_created             INTEGER NOT NULL,
  files_changed          INTEGER NOT NULL,
  last_check             TEXT,              -- the last test, lint, build or check command run
  last_check_ok          INTEGER,           -- 1 passed, 0 failed, NULL none ran
  start_commit           TEXT,              -- approximate: newest commit on the branch before the run began
  start_commit_basis     TEXT,              -- branch | any branch
  workflow_key           TEXT
);
CREATE INDEX IF NOT EXISTS run_session ON run(session_id);

CREATE TABLE IF NOT EXISTS run_turn (
  run_key  TEXT NOT NULL,
  file_key TEXT NOT NULL,   -- the main file, or a subagent's file
  seq      INTEGER NOT NULL,
  PRIMARY KEY (file_key, seq)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS run_turn_run ON run_turn(run_key);

-- L6: one row per workflow: runs grouped because they started with the same skill, or have near-identical
-- requests, or run the same distinctive commands in the same repository.
CREATE TABLE IF NOT EXISTS workflow (
  workflow_key        TEXT PRIMARY KEY,  -- "skill:<name>" or "req:<first run>"
  grouped_by          TEXT NOT NULL,     -- same skill | similar requests | similar words | similar commands | mixed
  entry_skill         TEXT,
  runs                INTEGER NOT NULL,
  sessions            INTEGER NOT NULL,
  days                INTEGER NOT NULL,
  first_ts            TEXT,
  last_ts             TEXT,
  struggle_runs       INTEGER NOT NULL,
  help_runs           INTEGER NOT NULL,  -- runs whose request carried pasted text
  median_active_s     INTEGER NOT NULL,
  median_tool_calls   REAL NOT NULL,
  total_active_s      INTEGER NOT NULL,
  runs_per_week       REAL NOT NULL,
  varies              INTEGER NOT NULL,  -- 1: the requests differ between runs
  repos               TEXT,              -- JSON
  top_commands        TEXT,              -- JSON: distinctive command classes by number of runs
  shared_errors       TEXT,              -- JSON: error_template ids hit in 2+ runs
  qualifies           INTEGER NOT NULL,
  unmet               TEXT,              -- JSON: the qualifying rules it fails
  score               REAL NOT NULL,     -- runs per week × median active minutes × share of runs with struggle
  status              TEXT NOT NULL,     -- Has a skill | Writing a skill | Not worth a skill | Too early to tell
  route               TEXT,              -- how it qualifies: struggle | repeated_work | NULL
  qualifies_repeated  INTEGER NOT NULL,  -- the repeated-work route's rules all met
  unmet_repeated      TEXT,              -- JSON: the repeated-work rules it fails
  shared_procedure    TEXT,              -- JSON: the 3-5 distinctive commands found in the most runs
  procedure_share     REAL NOT NULL,     -- share of runs containing that procedure
  median_steps_before_edit REAL,         -- the agent finding its way each run
  median_request_words REAL NOT NULL,    -- you typing the request each run
  savings_score       REAL NOT NULL      -- runs per week × median active minutes × share of runs that repeat
);

CREATE TABLE IF NOT EXISTS workflow_run (
  workflow_key TEXT NOT NULL,
  run_key      TEXT NOT NULL PRIMARY KEY,
  linked_by    TEXT NOT NULL             -- same skill | similar request | similar commands
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS workflow_run_workflow ON workflow_run(workflow_key);

-- L6: opportunities beyond skills, found by code (opportunities.py). One row per thing worth fixing, with the
-- cheapest fix that would remove it. No transcript text: subjects are command templates, paths, hosts or
-- error templates; refs point at the L1 records behind each one.
CREATE TABLE IF NOT EXISTS opportunity (
  opportunity_key TEXT PRIMARY KEY,   -- "<fix_type>:<signal>:<hash of subject>"
  fix_type        TEXT NOT NULL,      -- script | slash_command | hook | claude_md | permission | mcp_server
                                      -- | subagent | skill | skill_edit | public_skill | archive
  signal          TEXT NOT NULL,      -- what code saw, e.g. same_commands, early_read, external_host
  scope           TEXT NOT NULL,      -- workflow | repo | global (seen in more than one repository)
  repo            TEXT,
  workflow_key    TEXT,
  subject         TEXT NOT NULL,      -- what it is about: commands, a file, a host, an error template
  summary         TEXT NOT NULL,      -- one line, written by code
  fix             TEXT NOT NULL,      -- the cheapest fix, in words
  runs            INTEGER NOT NULL,
  sessions        INTEGER NOT NULL,
  days            INTEGER NOT NULL,
  occurrences     INTEGER NOT NULL,
  first_ts        TEXT,
  last_ts         TEXT,
  runs_per_week   REAL NOT NULL,
  qualifies       INTEGER NOT NULL,
  unmet           TEXT,               -- JSON: thresholds not met (opportunities.RULES)
  run_keys        TEXT NOT NULL,      -- JSON
  refs            TEXT NOT NULL,      -- JSON: up to 20 "<file_key>:<line>" refs into L1
  status          TEXT NOT NULL,      -- Qualifies | Too early to tell
  also            TEXT                -- JSON: rows merged into this one because they share its runs and cause,
                                      -- [{"key", "summary"}]
);
CREATE INDEX IF NOT EXISTS opportunity_type ON opportunity(fix_type, qualifies);

-- L6: public skills that could meet a public_skill opportunity, best first, at most 3 per row (catalog.py).
CREATE TABLE IF NOT EXISTS opportunity_candidate (
  opportunity_key TEXT NOT NULL,
  rank            INTEGER NOT NULL,   -- 1 is the best fit
  entry_id        TEXT NOT NULL,      -- the catalog entry
  matched_on      TEXT NOT NULL,      -- JSON: the signals that matched, e.g. {"commands": ["stripe"]}
  room            TEXT NOT NULL,      -- ok | tight: whether your skill listing has room for its description
  class           TEXT NOT NULL,      -- text_only | runs_code
  PRIMARY KEY (opportunity_key, rank)
) WITHOUT ROWID;

-- L5: what your work is about, counted from your runs (profile.py). It only filters suggestions; a need starts them.
CREATE TABLE IF NOT EXISTS profile (
  kind          TEXT NOT NULL,     -- language | program | package | host | mcp_server | skill | agent | help
  value         TEXT NOT NULL,     -- e.g. swift, terraform, stripe (an npm package), api.stripe.com
  runs          INTEGER NOT NULL,
  sessions      INTEGER NOT NULL,
  repos         INTEGER NOT NULL,
  days          INTEGER NOT NULL,
  main_runs     INTEGER NOT NULL,  -- runs where it was seen in your own session, not only in a subagent
  struggle_runs INTEGER NOT NULL,
  first_ts      TEXT,
  last_ts       TEXT,
  PRIMARY KEY (kind, value)
) WITHOUT ROWID;

-- L5: package names from the manifests of repositories in your history (package.json, Cargo.toml, go.mod,
-- pyproject.toml, Package.swift). Names only: no versions, scripts or other file content.
CREATE TABLE IF NOT EXISTS manifest_dep (
  repo      TEXT NOT NULL,
  ecosystem TEXT NOT NULL,   -- npm | cargo | pypi | go | swift
  package   TEXT NOT NULL,
  PRIMARY KEY (repo, ecosystem, package)
) WITHOUT ROWID;

-- L6: the live scorecard (scorecard.py): for each setup change, each measure on the runs before and after it.
-- One row per change and measure; every row of a change carries the change's verdict.
CREATE TABLE IF NOT EXISTS change_score (
  change_id    TEXT NOT NULL,      -- setup_change.id
  measure      TEXT NOT NULL,      -- done_right | corrections | struggle | time | cost | error_family | ...
  role         TEXT NOT NULL,      -- primary (decides the verdict) | guard (can stop a Helps) | measure (shown)
  n_before     INTEGER NOT NULL,   -- matching runs before the change (on the one model compared)
  n_after      INTEGER NOT NULL,   -- matching runs after it
  before       REAL,               -- mean before, capped at the 95th percentile (the share, for done_right); NULL
                                   -- with no runs to measure
  after        REAL,
  low          REAL,               -- fixed 90% bootstrap interval of after - before medians, for reference only
  high         REAL,               -- (looked at every digest it is not fit for a verdict); NULL below 5 a side
  verdict      TEXT NOT NULL,      -- Hurts | Helps | Measuring | No effect | Matching changed (sequential.py)
  broad        INTEGER NOT NULL,   -- 1: method broad
  model        TEXT,               -- the model the runs compared were on
  note         TEXT,               -- e.g. the model changed inside the window; measured together with ...
  recent_after INTEGER NOT NULL,   -- runs after the change in the 30 days before this rollup (the receipt)
  computed_ts  TEXT NOT NULL,
  method       TEXT,               -- matched (an opportunity's matcher) | inferred (from the change) | broad
  control_before REAL,             -- other runs (same scope, weeks and model, not matched): mean before, after;
  control_after  REAL,             -- NULL when too few to compare against
  effect       REAL,               -- (after - before) - (control_after - control_before), on adjusted values
  cs_low       REAL,               -- always-valid range of the effect (the verdict's); NULL below 5 a side
  cs_high      REAL,
  runs_left    INTEGER,            -- Measuring: about this many more matched runs until a verdict; NULL not in sight
  days_left    REAL,               -- the same at your pace of matched runs
  predicted    REAL,               -- step_ins row: step-ins a month the fix's forecast predicted (#15), else NULL
  actual       REAL,               -- step_ins row: step-ins a month spared so far (-effect x matched runs a month)
  after_runs   TEXT,               -- JSON: the newest matched runs after the change (up to 10, oldest first), which a
                                   -- test without the fix replays (lab.py ablate, #19)
  PRIMARY KEY (change_id, measure)
) WITHOUT ROWID;

-- L6: Parkho's own help measured (holdout.py, Eval 4): runs that got a past-fix note or a session-start note beside
-- runs where it was held back at random (help_delivery.held_back). One row per kind of help and measure; every row
-- of a kind carries its verdict.
CREATE TABLE IF NOT EXISTS help_score (
  kind          TEXT NOT NULL,      -- fix_memory | session_note
  measure       TEXT NOT NULL,      -- steps_to_fix | seconds_to_fix | fixed_in_run | same_error_again | done_right |
                                    -- steps_before_edit | asked_again | dead_end_again
  role          TEXT NOT NULL,      -- primary | guard | measure, as in change_score
  n_with        INTEGER NOT NULL,   -- cases that got the help (one per session and lesson, or per session)
  n_without     INTEGER NOT NULL,   -- cases where it was held back
  with_value    REAL,               -- median (or share) with the help; NULL with nothing to measure
  without_value REAL,
  low           REAL,               -- 90% bootstrap interval of with - without; NULL below 5 cases in either arm
  high          REAL,
  verdict       TEXT NOT NULL,      -- Helps | Not enough runs yet | No effect | Hurts
  decided_by    TEXT,               -- the measure that decided it
  computed_ts   TEXT NOT NULL,
  PRIMARY KEY (kind, measure)
) WITHOUT ROWID;

-- L6: past fixes for an error (lessons.py): in one repository, a command class that failed with an error family in
-- 2+ runs across 2+ sessions, and what came before the same command class passed. Only rows that qualify (a fix
-- step seen before a pass in 1+ run). hooks/fix_memory.py reads one row by key when a command fails.
CREATE TABLE IF NOT EXISTS lesson (
  lesson_key    TEXT PRIMARY KEY,  -- lessons.key(repo, family, command_class)
  repo          TEXT NOT NULL,
  family        TEXT NOT NULL,     -- the error family: the first 8 words of the error template
  command_class TEXT NOT NULL,     -- the failing command's class ("npm test")
  runs          INTEGER NOT NULL,  -- runs where it failed this way
  sessions      INTEGER NOT NULL,
  fixed_runs    INTEGER NOT NULL,  -- runs where the top fix step came before the same command class passed
  latest        TEXT NOT NULL,     -- local day of the latest such run
  fix_steps     TEXT NOT NULL,     -- JSON [{kind: command|edit, what: template or file, runs}], at most 2, commands first
  dead_ends     TEXT NOT NULL,     -- JSON [{what: template, runs}]: commands after which the same error came again
  run_keys      TEXT NOT NULL,     -- JSON
  refs          TEXT NOT NULL      -- JSON, <file_key>:<line> of the failures (at most 20)
) WITHOUT ROWID;

-- Not rebuilt: the commit each run most likely started from, found once with git (rollup.start_commit).
CREATE TABLE IF NOT EXISTS git_cache (
  key        TEXT PRIMARY KEY,   -- "<repo>|<branch>|<run start time>"
  commit_sha TEXT,               -- NULL: no commit found (repository gone, or none before that time)
  basis      TEXT                -- branch | any branch
);

-- Not rebuilt: what you decided about each opportunity (the plugin's apply-fix records it), so an applied or
-- "never" fix is not suggested again and a dismissed one comes back only as a new opportunity.
CREATE TABLE IF NOT EXISTS decision (
  opportunity_key TEXT PRIMARY KEY,
  decision        TEXT NOT NULL,   -- applied | dismissed | never
  fix_type        TEXT,            -- what was applied: skill, claude_md, script, hook, ...
  target          TEXT,            -- where: a file path, a settings file, an MCP server name
  note            TEXT,
  ts              TEXT NOT NULL,
  opportunity     TEXT             -- JSON: the row's signal, subject, repo and runs when applied (the row is
                                   -- rebuilt and goes away; the scorecard finds runs like these after the fix)
);

-- Not rebuilt: what your Claude Code setup has, seen at each rollup (profile.installed_snapshot), so a skill you
-- removed is noticed and not suggested again.
CREATE TABLE IF NOT EXISTS installed (
  name       TEXT NOT NULL,    -- a skill's name, "plugin@marketplace", or an MCP server's name
  kind       TEXT NOT NULL,    -- skill | plugin | mcp_server | agent | command
  source     TEXT NOT NULL,    -- user | project <repo> | plugin <name> | synced from claude.ai | bundled | ...
  scope      TEXT,
  path       TEXT,
  version    TEXT,
  sha        TEXT,
  enabled    INTEGER NOT NULL DEFAULT 1,  -- 0: installed but switched off (a plugin, or a plugin's skill)
  listing_chars INTEGER NOT NULL DEFAULT 0,  -- a skill's share of your skill listing: its name and description,
                                             -- or less when skillOverrides or disable-model-invocation trim it
  first_seen TEXT NOT NULL,
  last_seen  TEXT NOT NULL,
  removed_at TEXT,             -- gone at a later look; cleared if it comes back
  PRIMARY KEY (kind, name, source)
);

-- Not rebuilt: your decisions about a public skill itself, which apply to every row (apply-fix records them).
CREATE TABLE IF NOT EXISTS public_decision (
  entry_id TEXT PRIMARY KEY,   -- the catalog entry
  decision TEXT NOT NULL,      -- never | removed (you added it, then took it out)
  ts       TEXT NOT NULL,
  note     TEXT
);

-- Not rebuilt: public skill files Parkho copied into your skills folder, and where they came from.
CREATE TABLE IF NOT EXISTS lock (
  entry_id     TEXT PRIMARY KEY,
  path         TEXT NOT NULL,    -- the folder the copy lives in
  repo         TEXT NOT NULL,    -- the repository it was published in
  sha          TEXT NOT NULL,    -- the reviewed commit the copy came from
  content_hash TEXT NOT NULL,    -- sha256 over the copied files, as copied
  licence      TEXT,
  adapted      INTEGER NOT NULL DEFAULT 0,  -- 1: you accepted an adapted copy, so it differs from the reviewed one
  ts           TEXT NOT NULL
);

-- Not rebuilt: tests run on your past requests (replay.py). The weekly limit counts their sessions.
CREATE TABLE IF NOT EXISTS test_run (
  id              TEXT PRIMARY KEY,
  opportunity_key TEXT,
  entry_id        TEXT,
  kind            TEXT NOT NULL,     -- load_check | no_skill | paired | ablate (an applied fix, replayed
                                     -- with it and with it removed, on requests made after it; #19)
  started         TEXT NOT NULL,
  ended           TEXT,
  sessions        INTEGER NOT NULL,  -- Claude Code sessions it started
  result          TEXT NOT NULL,     -- running | error | loaded | not loaded | managed without it | struggled without it | helps | hurts | mixed | within noise | too few cases
  details         TEXT               -- JSON: per run (paired: per case and arm), what was checked and what happened
);

-- Not rebuilt: your Parkho settings (/parkho:settings).
CREATE TABLE IF NOT EXISTS setting (
  key   TEXT PRIMARY KEY,   -- internet (on | off) | weekly_test_sessions (a number) | proactive_help (on | off)
                          -- | holdout (on | off) | cost_unit (dollars | tokens)
                          -- | background_tests_per_week (a number; 0 off) | background_tests_config_seen (the
                          -- userConfig value last taken in) | background_consent (allow | not_now) and its _ts
                          -- | background_consent_asked (JSON surfaces) | background_on_battery (on | off)
                          -- | lab_paused_until (UTC: a usage limit pauses background work)
  value TEXT
);

-- Not rebuilt: every change to your setup Parkho noticed, one row per change (setup_changes.py, at each rollup).
-- What was there on the first look is the baseline and has no rows, except what has a known date (a plugin's
-- install date, a fix you applied, a public skill Parkho copied).
CREATE TABLE IF NOT EXISTS setup_change (
  id              TEXT PRIMARY KEY,  -- hash of kind, name, action, scope and ts
  ts              TEXT NOT NULL,     -- UTC: when it changed, or when Parkho first saw it changed
  kind            TEXT NOT NULL,     -- skill | plugin | mcp_server | agent | command | claude_md_line | hook
                                     -- | permission | model | claude_code_version; for an applied fix no change
                                     -- shows (a script, a skill edit): its fix type
  name            TEXT NOT NULL,     -- skill/server/agent/command name | plugin@marketplace | <file>:<line hash>
                                     -- | <event> <hash of the hook> | <allow|deny|ask> <rule> | model id | version
  action          TEXT NOT NULL,     -- added | changed | removed
  source          TEXT NOT NULL,     -- parkho_fix (applied through apply-fix) | you | outside (model, version)
  opportunity_key TEXT,              -- the fix's opportunity, when source is parkho_fix
  scope           TEXT NOT NULL,     -- global | repo <name>
  detail          TEXT               -- JSON: hashes before and after, the file; a CLAUDE.md line's text (redacted);
                                     -- for a fix, its opportunity's signal, subject, repo and runs
);
CREATE INDEX IF NOT EXISTS setup_change_ts ON setup_change(ts);

-- Not rebuilt: what the last rollup saw of your setup, to compare with the next (setup_changes.py). Hashes, rule
-- text and CLAUDE.md lines (redacted) only, never settings values. Key '' marks a place already looked at.
CREATE TABLE IF NOT EXISTS setup_state (
  kind  TEXT NOT NULL,   -- claude_md_line | hook | permission | installed | lock | model | claude_code_version
  root  TEXT NOT NULL,   -- global, or a repository's path
  key   TEXT NOT NULL,
  value TEXT,
  PRIMARY KEY (kind, root, key)
) WITHOUT ROWID;

-- Not rebuilt: help Parkho gave Claude within a turn, one row per delivery. Hooks never write the store: they append
-- a line to <store>/pending/help_delivery.jsonl (hook_io.py) and the next digest imports it here.
CREATE TABLE IF NOT EXISTS help_delivery (
  ts         TEXT NOT NULL,              -- UTC, when the hook gave it
  session_id TEXT NOT NULL,
  kind       TEXT NOT NULL,              -- fix_memory (a past fix after a failed command) | session_note (#5)
  key        TEXT NOT NULL,              -- for fix_memory, the lesson_key; for session_note, sha1(repo, branch):source
  held_back  INTEGER NOT NULL DEFAULT 0, -- 1: chosen for the comparison and not shown to Claude (#8)
  text_hash  TEXT,                       -- sha1 of the text given, first 16 hex
  PRIMARY KEY (session_id, kind, key, ts)
) WITHOUT ROWID;
-- Not rebuilt: verdicts Parkho told you about at a session's start (verdicts.py), one row per change, ever. The
-- hook appends to pending/verdict_seen.jsonl; each digest imports those lines here.
CREATE TABLE IF NOT EXISTS verdict_seen (
  change_id  TEXT PRIMARY KEY,    -- setup_change.id (each change of a group measured together gets a row)
  verdict    TEXT NOT NULL,       -- Helps | Hurts | No effect, as shown
  ts         TEXT NOT NULL,       -- UTC: when the line was shown
  session_id TEXT
) WITHOUT ROWID;
-- Not rebuilt: fixes Parkho offered at the end of a task (hooks/nudge.py), one row per opportunity, ever. The hook
-- only appends to pending/nudge.jsonl in the data folder; each digest imports those lines here (nudges.py) and
-- sets the outcome from your decision.
CREATE TABLE IF NOT EXISTS nudge (
  opportunity_key TEXT PRIMARY KEY,
  ts              TEXT NOT NULL,     -- UTC: when the line was shown
  session_id      TEXT,              -- the session it was shown in
  event           TEXT,              -- Stop | SessionStart
  ref             TEXT,              -- the key prefix the line named (/parkho:apply-fix <ref>)
  signal          TEXT,
  response        TEXT,              -- applied | dismissed | never (your decision) | ignored (no decision within
                                     -- 7 days) | NULL (still open)
  response_ts     TEXT
);

-- L6: what fixing each qualifying opportunity would gain you in a month (forecast.py), net of the fix's own cost.
-- Rebuilt at every rollup, and for one row when its draft lands (lab.py). Gains are low / middle / high: the 10th,
-- 50th and 90th percentiles of a simulation with a fixed seed.
CREATE TABLE IF NOT EXISTS fix_forecast (
  opportunity_key   TEXT PRIMARY KEY,
  runs_month        REAL NOT NULL,     -- affected runs a month, from the last 4 weeks
  runs_low          REAL NOT NULL,     -- 90% Poisson range of that rate
  runs_high         REAL NOT NULL,
  step_ins_run      REAL NOT NULL,     -- per affected run, over your similar runs without the problem (0 or more)
  dollars_run       REAL,              -- NULL: some of these runs have no price (cost in tokens then)
  tokens_run        REAL NOT NULL,
  seconds_run       REAL NOT NULL,     -- Claude's time
  chance            REAL NOT NULL,     -- the chance the fix works
  chance_basis      TEXT NOT NULL,     -- paired test | past fixes | even chance
  chance_n          INTEGER NOT NULL,  -- cases tested, or past fixes of this type scored
  own_tokens_month  INTEGER NOT NULL,  -- the fix's own cost a month (a CLAUDE.md line or a skill listing loaded
  own_dollars_month REAL,              -- into every session of its scope); 0 with no draft yet
  step_ins_low      REAL NOT NULL,
  step_ins_mid      REAL NOT NULL,
  step_ins_high     REAL NOT NULL,
  dollars_low       REAL,              -- net of own cost; NULL with no price
  dollars_mid       REAL,
  dollars_high      REAL,
  tokens_low        REAL NOT NULL,     -- net of own cost
  tokens_mid        REAL NOT NULL,
  tokens_high       REAL NOT NULL,
  seconds_low       REAL NOT NULL,
  seconds_mid       REAL NOT NULL,
  seconds_high      REAL NOT NULL,
  test_id           TEXT,              -- the paired test the chance came from (NULL: not tested yet)
  computed_ts       TEXT NOT NULL
) WITHOUT ROWID;

-- Not rebuilt: background work Parkho starts on its own (lab.py), a queue: drafting a fix (#15), testing a drafted fix
-- (#16), testing an applied fix without it (#19). Each job counts its sessions once against the weekly counter, with
-- test_run (a test job's own test_run, details.job, is not counted again); a queued job only reserves them.
CREATE TABLE IF NOT EXISTS job (
  id              TEXT PRIMARY KEY,
  kind            TEXT NOT NULL,     -- draft | test | ablate
  opportunity_key TEXT,
  started         TEXT NOT NULL,     -- when queued; when it started running, once it does
  ended           TEXT,
  sessions        INTEGER NOT NULL,  -- Claude Code sessions it started (queued: the most it may use; cancelled: 0)
  status          TEXT NOT NULL,     -- queued | running | done | error | cancelled
  cost_usd        REAL,              -- total_cost_usd that claude -p reported
  details         TEXT               -- JSON: how it ended, an error; test: fix, test_id, result; usage_limit 1
);

-- Not rebuilt: fixes drafted in the background (lab.py), one row per version. Never written to a file until you
-- apply one with /parkho:apply (applier.py). The opportunity row is rebuilt and may go away; `opportunity` keeps
-- what applying and decide need.
CREATE TABLE IF NOT EXISTS fix_draft (
  opportunity_key TEXT NOT NULL,
  version         INTEGER NOT NULL,  -- 1, 2, ...
  ts              TEXT NOT NULL,
  status          TEXT NOT NULL,     -- ready | duplicate (your setup has it already) | refused (a target Parkho does
                                     -- not write) | error
  fix             TEXT,              -- JSON: {fix_type, target, text, reason}
  target          TEXT,              -- the absolute path the diff changes
  diff            TEXT,              -- unified diff of target: exactly what /parkho:apply writes
  conflicts       TEXT,              -- JSON list: lines in your setup it may contradict (shown with the change)
  cost_usd        REAL,              -- what drafting cost, at API prices
  job_id          TEXT,
  opportunity     TEXT NOT NULL,     -- JSON: fix_type, signal, subject, summary, fix, repo, scope, run_keys
  note            TEXT,              -- why it is a duplicate, refused or an error
  applied_ts      TEXT,              -- set by /parkho:apply; cleared by undo
  undo            TEXT,              -- the undo copy's folder (<store>/undo/...)
  PRIMARY KEY (opportunity_key, version)
);

-- Not rebuilt: fixes offered to you (hooks/offer.py at session start, the /parkho:apply card), one row per showing.
-- The hook appends to pending/offer.jsonl; each digest imports those lines here (offers.py) and sets answers from
-- your decisions. /parkho:apply records Not now and Never itself; the band appends them to pending/offer.jsonl, and the
-- digest turns a band Never into a decision.
CREATE TABLE IF NOT EXISTS offer (
  opportunity_key TEXT NOT NULL,
  ts              TEXT NOT NULL,     -- UTC: when it was shown or answered
  session_id      TEXT,
  surface         TEXT NOT NULL,     -- session_start | apply | band (the card above the prompt, lib/card.py)
  ref             TEXT,              -- the key prefix it named
  answer          TEXT,              -- applied | not_now | never | dismissed | trial (Try for 2 weeks) | ignored
                                     -- (none within 7 days) | NULL
  answer_ts       TEXT,
  snooze_until    TEXT,              -- not offered again before this (Not now: 7 days)
  PRIMARY KEY (opportunity_key, ts)
) WITHOUT ROWID;

-- Not rebuilt: fixes you chose to try for 2 weeks (#19, trials.py). A CLAUDE.md-style line Parkho adds at session start
-- (hooks/offer.py, additionalContext) in sessions in its repository instead of writing it to a file, left out of 1
-- session in 5 at random. Keep writes it through /parkho:apply; Drop writes nothing. One active trial per repository.
CREATE TABLE IF NOT EXISTS trial (
  id              TEXT PRIMARY KEY,
  opportunity_key TEXT NOT NULL,
  version         INTEGER NOT NULL,  -- the fix_draft version tried
  repo            TEXT NOT NULL,     -- sessions whose folder is in this repository get it
  text            TEXT NOT NULL,     -- the lines added (at most 5 lines and 600 characters)
  started         TEXT NOT NULL,     -- UTC
  ends            TEXT NOT NULL,     -- started + 14 days: the result is shown then, or sooner once it is clear
  status          TEXT NOT NULL,     -- active | kept (applied with /parkho:apply) | dropped | expired (no answer
                                     -- 14 days after it ended: dropped by Parkho)
  ended_ts        TEXT,
  verdict         TEXT,              -- Helps | Hurts | No effect | Measuring, from the random assignments only
  result          TEXT,              -- JSON: sessions and runs with and without it, each measure's effect and range
  computed_ts     TEXT
);

-- Not rebuilt: which sessions of a trial got the fix and which were left out at random (a stable hash of the session
-- id). The hook appends to pending/trial_assignment.jsonl; each digest imports the lines here.
CREATE TABLE IF NOT EXISTS trial_assignment (
  trial_id   TEXT NOT NULL,
  session_id TEXT NOT NULL,
  included   INTEGER NOT NULL,      -- 1: the fix was added; 0: left out at random
  ts         TEXT NOT NULL,
  PRIMARY KEY (trial_id, session_id)
) WITHOUT ROWID;
