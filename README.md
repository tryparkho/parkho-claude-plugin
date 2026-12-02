# Parkho for Claude Code

A Claude Code plugin that reads your own Claude Code history, finds the work you repeat and the places Claude struggles, and applies the cheapest fix: a CLAUDE.md line, a permission rule, a script, a hook, a slash command, a subagent, a skill or an MCP server. You decide every change. Everything stays on your computer.

```
/plugin marketplace add tryparkho/parkho-claude-plugin
/plugin install parkho@parkho
```

Start a new session, then run `/parkho:check-opportunities`. Pick one and run `/parkho:apply-fix <number>`.

Details, data locations and requirements: [parkho/README.md](parkho/README.md).

MIT licence.
