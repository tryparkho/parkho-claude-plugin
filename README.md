# Parkho for Claude Code

A Claude Code plugin that reads your own Claude Code history, finds the work you repeat and the places Claude struggles, and applies the cheapest fix: a CLAUDE.md line, a permission rule, a script, a hook, a slash command, a subagent, a skill or an MCP server. When Claude keeps doing a public tool's work by hand, it can suggest a reviewed **public skill** (one Anthropic or the tool's own makers published) instead of writing one, or point you to one you already have. You decide every change, and Parkho then measures whether it helped. Parkho never sends your data: everything stays on your computer.

```
/plugin marketplace add tryparkho/parkho-claude-plugin
/plugin install parkho@parkho
```

Start a new session, then run `/parkho:check-opportunities`. Pick one and run `/parkho:apply-fix <number>`.

From then on, a session can start with one fix ready, as a card above the prompt (Claude Code 2.1.287 or later):

| Happens | Costs you | You'd gain |
|---|---|---|
| 9 runs a month | 2 step-ins a run | ~18 fewer step-ins a month |

with **Apply**, **See the change** and **Not now**. Without the card, one short line names `/parkho:apply <key>`. `/parkho:settings` sets how many sessions a week Parkho may use to test fixes, in the background too (off until you allow it), and turns on the daily catalog download.

What's new in 0.5.0 (a dashboard of your sessions, `/parkho:dashboard`), details, data locations and requirements: [parkho/README.md](parkho/README.md). To get new versions, see [Updating](parkho/README.md#updating): Claude Code does not update this plugin on its own until you turn auto-update on.

MIT licence.
