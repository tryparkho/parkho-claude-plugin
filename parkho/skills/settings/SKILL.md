---
name: settings
description: Show or change Parkho's settings, internet access for the public skill catalog and the weekly limit on test sessions.
argument-hint: "[internet on|off] [tests <sessions per week>]"
disable-model-invocation: true
allowed-tools: mcp__plugin_parkho_transcript-store
---

# Parkho settings

Show Parkho's settings and change one when the user asks: **$ARGUMENTS**

Every tool named here belongs to the `transcript-store` MCP server of this plugin. If it returns an error, show the error in one line and stop.

## Steps

1. **Show.** Call `settings` with no arguments. Show each setting in one line: its value and what it means, in the tool's words. The two settings are:
   - **Internet access** (off by default). Off: Parkho suggests public skills only from the reviewed catalog in this release. On: once a day it downloads the newer reviewed catalog and the files of text-only public skills from raw.githubusercontent.com. Nothing about the user is ever sent; matching happens on this computer.
   - **Weekly test limit** (not set by default). This is how many Claude Code sessions tests on the user's own past requests may use in 7 days. With no limit set, no test runs. Each test uses 1 to 4 sessions from the user's plan.
2. **Change** only what the user asked for, in $ARGUMENTS or in their reply: `internet on` / `internet off`, or `tests <n>`. With no change asked, ask with AskUserQuestion which one to change, with **Leave as is** as an option. Call `settings` with only that value (`internet`, or `weekly_test_sessions`).
3. **Confirm** in one line what changed. After a change to internet access, add that the next session's background refresh uses it.
