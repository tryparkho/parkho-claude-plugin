# Parkho for Claude Code

A Claude Code plugin that reads your own Claude Code history, finds the work you repeat and the places Claude struggles, and applies the cheapest fix: a CLAUDE.md line, a permission rule, a script, a hook, a slash command, a subagent, a skill or an MCP server. When Claude keeps doing a public tool's work by hand, it can suggest a reviewed **public skill** (one Anthropic or the tool's own makers published) instead of writing one, or point you to one you already have. You decide every change. Parkho never sends your data: everything stays on your computer.

```
/plugin marketplace add tryparkho/parkho-claude-plugin
/plugin install parkho@parkho
```

Start a new session, then run `/parkho:check-opportunities`. Pick one and run `/parkho:apply-fix <number>`. `/parkho:settings` turns on the daily catalog download and sets how many test sessions a week Parkho may run.

Details, data locations and requirements: [parkho/README.md](parkho/README.md). To get new versions, see [Updating](parkho/README.md#updating): Claude Code does not update this plugin on its own until you turn auto-update on.

MIT licence.
