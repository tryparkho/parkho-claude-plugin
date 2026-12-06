# Fix types: where each goes and its rules

Scope comes from the opportunity: `repo` means one repository (write inside it), more than one repository means the user's own folder (`~/.claude/`). Paths below are for a repository; the user-level path is in brackets.

## Use what you have
- Goes in: the repository's `CLAUDE.md` [`~/.claude/CLAUDE.md`], like any CLAUDE.md line.
- One line naming the skill, agent or tool the user already has and when to use it, in the words of the runs: "For questions about the Claude API, load the claude-api skill first."
- Fits: `use_what_you_have` rows. Something the user has covers the need, and Claude did the work by hand without it.

## CLAUDE.md line
- Goes in: the repository's `CLAUDE.md` (or the nearest `CLAUDE.md` / `AGENTS.md` already there) [`~/.claude/CLAUDE.md`].
- One or two lines, a fact or a rule the runs show Claude lacked: where things are, which command to run, what to never do. Put it under the heading it belongs to.
- Fits: early reads (Claude hunts for the same files), recurring errors with a known cause, an instruction the user keeps repeating, a tool blocked again and again (say what to do instead).

## Correct a stale line (stale setup rows)
- Comes from: a `stale_command` row (a CLAUDE.md command that now fails while another package manager's works), a `missing_path` row (a CLAUDE.md file or one of the user's skills names a path that no longer exists), or a `manager_switch` row (the repository's lockfile belongs to another package manager than the one CLAUDE.md names). Code found each from the files and the runs; the row's `fix` is the correction, with its file and line.
- Goes in: the file and line the `fix` names, and nowhere else. A `skill_edit` row edits the skill's `SKILL.md` (see Skill edit for a plugin's skill).
- Read the line first. When it still says what the row quotes, the draft is exactly that one-line change, as a diff; keep every other line. When it no longer does (already edited), say so and offer **Dismiss**.
- "Remove or correct `<path>`": ask where it went only when the runs or the repository show no new place; otherwise remove the mention and keep the rest of the line.
- `manager_switch`: change the manager word in the lines named (`npm` → `pnpm`), and its command form when it differs (`npm install <pkg>` → `pnpm add <pkg>`).
- Test: none needed; the evidence is in the row. Then `decide` with decision `applied`, `fix_type` `claude_md` (or `skill_edit`), and `target` the file.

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

## Public skill
- Comes from: the reviewed catalog that ships with Parkho, and only the entries the row's `public` lines name (`public_skill` shows one). Publishers are Anthropic, the service itself, or (text only) a plugin listed in Anthropic's marketplace.
- **A plugin**: Parkho never edits settings to install one. Show the commands, and the user runs them: `/plugin marketplace add <marketplace>` (when that marketplace is not added yet), then `/plugin install <name@marketplace>`. Record `decide applied` with `target` the plugin.
- **An MCP server** (an entry from the MCP Registry): follow the MCP server section above, with the server's registry name.
- **A text-only skill**: after Apply, `public_install` copies its reviewed files byte for byte, with its licence, into `~/.claude/skills/<name>/` and records where they came from. It never overwrites a folder.
- **Adapted**: when the user wants it changed for their requests, copy it with `public_install`, then edit the copy. Keep the licence file and every notice; for Apache-2.0, add a line saying the file was changed.
- **Room in the skill listing**: when the `public` line says the listing is nearly full, add `"<name>": "name-only"` under `skillOverrides` in `~/.claude/settings.json` (the user calls it by name, and its description stays out of the listing), or `"user-invocable-only"` when only the user should start it. Pair the Add with an Archive proposal.
- **Archive** (the pair to an Add, or an `unused_public_skill` row): for a skill in the user's own folder, move its folder to `~/.claude/parkho-archive/<name>`, which Claude Code does not load (restore by moving it back). For a plugin's skill, set it to `"off"` under `skillOverrides`. For a whole plugin, the user runs `/plugin disable <name@marketplace>`.
- **Re-test after a model change** (`model_changed` rows): run `test_plan` / `test_start` with `kinds` `["no_skill"]`. If the agent managed without it, propose an Archive; if it struggled, the skill stays (`decide dismissed`).
- **Update** (`public_update` rows): show what changed between the user's copy (`skill`) and the reviewed version (`public_skill`), then `public_install` with `replace`. When the user changed their copy, ask which version to keep.
- Fits: `public_tool_by_hand` rows. Claude worked with a public tool or service by hand (its CLI, its docs, its files) and a reviewed public skill covers it.
- Never: install anything the catalog does not list, use `npx skills`, or raise the skill listing budget.

## Archive or Roll back a fix (scorecard rows)
- Comes from: a `no_effect` row (the fix made no difference over 15+ runs: Archive) or a `hurts` row (it made things worse: Roll back). Both name the fix's opportunity key; `scorecard` with `change` set to that key lists exactly what it changed, file by file.
- **A CLAUDE.md line, a hook or a permission rule**: remove exactly what the fix added, and keep every other line. Keep a copy: append what you removed, with the date and the row's key, to `~/.claude/parkho-archive/removed.md`, so it can be put back.
- **A skill, slash command or subagent the fix added**: move its folder or file to `~/.claude/parkho-archive/<name>` (restore by moving it back).
- **A script**: move it to `~/.claude/parkho-archive/<name>` and remove the CLAUDE.md line that names it.
- Then `decide` with decision `applied`, `fix_type` `archive` or `rollback`, and `target` the file you changed.
- Never: remove more than the fix added, or act on a broad result (the scorecard never makes a row from one).

## Turn off Parkho's own help (holdout rows)
- Comes from: a `help_hurts` row. Parkho held back 1 in 10 of its past-fix notes or session-start notes at random, and runs with the help did worse than runs without it, beyond the interval. `scorecard` shows both arms under "Parkho's own help".
- Goes in: Parkho's own setting, through the `settings` tool with `proactive_help` `off`, only after **Apply**. Say in the card that this also stops the other help Parkho gives in a session (past fixes, the session-start note and the end-of-task line); there is no switch for one kind alone.
- Then `decide` with decision `applied`, `fix_type` `setting`, and `target` `proactive_help off`.
- Never: change the setting without **Apply**, or edit any file for this row.
