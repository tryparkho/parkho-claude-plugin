# Parkho

Finds the work you repeat and the places Claude struggles in your own Claude Code history, and applies the cheapest fix: a CLAUDE.md line, a permission rule, a script, a hook, a slash command, a subagent, a skill or an MCP server. Everything stays on your computer.

## Install

Inside Claude Code:

```
/plugin marketplace add tryparkho/parkho-claude-plugin
/plugin install parkho@parkho
```

Or from a terminal:

```bash
claude plugin marketplace add tryparkho/parkho-claude-plugin
claude plugin install parkho@parkho
```

Then start a new session: its first start builds your store, and the two commands appear as `/parkho:check-opportunities` and `/parkho:apply-fix`.

To update: `/plugin marketplace update parkho`, then start a new session.

## Commands

| Command | What it does |
|---|---|
| `/parkho:check-opportunities` | Reads what is new in your history, then lists what is worth fixing, numbered, each with how often it happened and its cheapest fix, as code found them. Changes no file. Whether your setup already covers one, or conflicts with it, `apply-fix` checks for the one you pick. |
| `/parkho:apply-fix <number>` | Drafts the fix for one opportunity from your own past sessions, shows it with the exact change, and applies it only after you choose **Apply**. **Dismiss** hides it for now; **Never** stops it for good. |

## What happens after you install

- The first session you start reads your whole Claude Code history into a local store, in the background (seconds for a month of history; longer for a large one).
- Until you first run `/parkho:check-opportunities`, each session shows one line naming it, at its start or at your first message in it, so you see it wherever you work next, including the session you installed from.
- After that, every session start and end reads only what is new, in the background. No session waits.
- `check-opportunities` also reads what is new before it lists anything, so the list is always current.

Claude Code has no install-time step for plugins, so the first digest runs at the first session start after installing. If you installed in the middle of a session, run `/reload-plugins` or start a new session.

After you update Parkho, start new sessions. A session that was open keeps running Parkho's old server even after `/reload-plugins`. From 0.2.2 on, an old server says so instead of touching the store, which only the newest code changes.

## Where your data is

- The store: `~/.claude/plugins/data/parkho-<marketplace>/store/` (`index.sqlite`, `evidence.sqlite`). It is deleted when you uninstall the plugin, unless you uninstall with `--keep-data`.
- The digest log: `~/Library/Logs/parkho-digest.log` on macOS, otherwise `digest.log` in the store folder.
- Transcripts are read from `~/.claude/projects/`. Nothing is sent anywhere: the digest is plain Python with no network access, and secrets found in transcripts are redacted before they are stored.

Claude Code deletes CLI transcripts after 30 days by default. To give the digest more history, set `"cleanupPeriodDays": 90` in `~/.claude/settings.json`.

## Requirements

- `python3` 3.9 or newer on your PATH (standard library only; nothing to install). On a new Mac, the first `python3` asks to install Apple's command-line tools.
- macOS or Linux. Windows is not supported yet: the digest uses Unix file locking.

## Tools Claude gets

The plugin starts an MCP server, `transcript-store`, that the two commands use. Claude can also use it directly: `opportunities`, `opportunity`, `workflows`, `runs`, `run`, `turn`, `event`, `brief`, `errors`, `find`, `sql` (read-only), and setup tools (`claude_md`, `permissions`, `hooks`, `skills`, `commands`, `agents`, `mcp_servers`, `memory`) that never return secret values. Only `refresh` and `decide` write, and only to the plugin's own store.
