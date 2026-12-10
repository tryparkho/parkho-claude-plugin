---
name: dashboard
description: Open Parkho's dashboard in the browser, a page served on this computer only with one row per Claude Code session of the last 30 days, its cost at API prices, tokens and start time.
disable-model-invocation: true
allowed-tools: mcp__plugin_parkho_transcript-store
---

# Parkho dashboard

Every tool named here belongs to the `transcript-store` MCP server of this plugin. If it returns an error, show the error in one line and stop.

1. Call `dashboard`. It starts the local server (or reuses the one running) and opens the page in the browser.
2. Reply in one line with the address it returns, and say the page is served on this computer only: nothing leaves the machine.
