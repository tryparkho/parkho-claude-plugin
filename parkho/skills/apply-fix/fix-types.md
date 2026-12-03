# Fix types: where each goes and its rules

Scope comes from the opportunity: `repo` means one repository (write inside it), more than one repository means the user's own folder (`~/.claude/`). Paths below are for a repository; the user-level path is in brackets.

## CLAUDE.md line
- Goes in: the repository's `CLAUDE.md` (or the nearest `CLAUDE.md` / `AGENTS.md` already there) [`~/.claude/CLAUDE.md`].
- One or two lines, a fact or a rule the runs show Claude lacked: where things are, which command to run, what to never do. Put it under the heading it belongs to.
- Fits: early reads (Claude hunts for the same files), recurring errors with a known cause, an instruction the user keeps repeating, a tool blocked again and again (say what to do instead).

## Permission rule
- Goes in: `.claude/settings.json` → `permissions.allow` [`~/.claude/settings.json`].
- Only the pattern the user approved in the runs, as narrow as the runs show (`Bash(pnpm test:*)`, not `Bash(*)`). Read-only commands are the best fit.
- Fits: the user approved the same command three or more times.

## Script
- Goes in: `scripts/<name>` in the repository, executable, plus a CLAUDE.md line that says when to run it (Claude finds a script only through that line).
- The exact commands the runs repeated, with the values that changed as arguments.
- Fits: the same commands in the same order across runs.

## Hook
- Goes in: `.claude/settings.json` → `hooks` [`~/.claude/settings.json`]; merge into the hooks already there.
- `PostToolUse` with matcher `Edit|Write|MultiEdit` for a check that should run after edits (tests, lint, type check). Use the command the runs ran, scoped to what is fast.
- Fits: Claude ran the same check after editing in run after run.

## Slash command
- Goes in: `.claude/skills/<name>/SKILL.md` with `disable-model-invocation: true` [`~/.claude/skills/<name>/SKILL.md`]; the user types `/<name>`.
- The request the user keeps typing, with `$ARGUMENTS` for the part that changes.
- Fits: the same request typed again and again.

## Subagent
- Goes in: `.claude/agents/<name>.md` [`~/.claude/agents/<name>.md`], with `name`, `description` and `tools` in its frontmatter.
- Fits: the same kind of task delegated to an agent in run after run.

## Skill
- Goes in: `.claude/skills/<name>/SKILL.md` [`~/.claude/skills/<name>/SKILL.md`].
- The description says when to use it, in the words the user's requests use. The body is the steps that worked in the LEARN FROM runs, the user's corrections as rules, and where the files are.
- Fits: a job that needs judgment across several steps (struggle, or repeated work with many steps before the first edit).

## Skill edit
- Goes in: the existing skill's `SKILL.md`, through the `skill` tool's path. A skill under `~/.claude/plugins/` belongs to a plugin: put the change in a CLAUDE.md line or a user-level skill instead.
- Change only what the runs show goes wrong with the skill, and keep the rest word for word.

## MCP server
- Goes in: the user's Claude Code config through `claude mcp add`. Show the command and run it after **Apply**; for a server that needs a token, leave the token for the user to add.
- Prefer an official server for the host the runs reached (the service's own, or one listed in the MCP registry).
- Fits: Claude worked around a missing connection to the same outside service again and again (curl or another HTTP client, a WebFetch that failed, text from the same app pasted in).
- Not when `mcp_servers` lists a server or connector for that service, set up now or seen in the user's sessions: then a CLAUDE.md line telling Claude to use it is the fix. Not for a service Claude already reaches through its own signed-in command-line tool (`gh` for GitHub).
