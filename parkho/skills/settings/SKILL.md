---
name: settings
description: Show or change Parkho's settings, internet access for the public skill catalog, the weekly limit on test sessions, background tests of drafted fixes, proactive help (past fixes for Claude after a failed command), holding back 1 in 10 of that help to measure it, and whether cost is shown in dollars at API prices or in tokens.
argument-hint: "[internet on|off] [tests <sessions per week>] [background <sessions per week>] [background_on_battery on|off] [proactive_help on|off] [holdout on|off] [cost_unit dollars|tokens]"
disable-model-invocation: true
allowed-tools: mcp__plugin_parkho_transcript-store
---

# Parkho settings

Show Parkho's settings and change one when the user asks: **$ARGUMENTS**

Every tool named here belongs to the `transcript-store` MCP server of this plugin. If it returns an error, show the error in one line and stop.

## Steps

1. **Show.** Call `settings` with no arguments. Show each setting in one line: its value and what it means, in the tool's words. The settings are:
   - **Internet access** (off by default). Off: Parkho suggests public skills only from the reviewed catalog in this release. On: once a day it downloads the newer reviewed catalog and the files of text-only public skills from raw.githubusercontent.com. Nothing about the user is ever sent; matching happens on this computer.
   - **Weekly test limit** (not set by default). This is how many Claude Code sessions tests the user starts on their own past requests may use in 7 days. With no limit set, no test runs. Parkho's background work counts on the same counter.
   - **Background tests** (`background_tests_per_week`, 0 by default: off). How many sessions a week Parkho may use, from the user's plan, to write proposed fixes and test them on past requests by itself: only when no Claude Code session has been active for 5 minutes, one at a time, at low priority, in Claude Code's sandbox (a throwaway copy of the repository, no network), each session capped at $1.00 at API prices. Writing a proposed fix uses 1 session, a test up to 12 (each case run twice with the fix when the limit allows). It is also the plugin's option in `/config`; the last change wins. Show the budget line the tool gives.
   - **Background on battery** (off by default). Off: background work waits while the computer is on battery.
   - **Proactive help** (on by default). On: when a command fails with an error the user hit before in that repository, Parkho gives Claude up to 3 lines from their past runs (what fixed it, what did not help), once per session for each error; at each session start, Claude gets up to 5 lines on where the work on the current branch stands (from the past 7 days); when a new session starts, the user sees at most one fix offer with what it would gain; and when Claude finishes a task that is a qualifying opportunity, the user sees one line offering its fix (offers: at most one a day, and the same one at most once in 7 days). Off: none of these.
   - **Holding back** (on by default). On: 1 in 10 of those past fixes and session-start notes, chosen at random, is held back and only recorded, so the scorecard can compare the user's runs with and without it. Off: every one is given.
   - **Cost unit** (dollars by default). Dollars: cost is shown in dollars "at API prices"; on a subscription plan that is what the same tokens would cost on the API, not a bill. A model with no known price is shown in tokens. Tokens: cost is always shown in tokens.
2. **Change** only what the user asked for, in $ARGUMENTS or in their reply: `internet on` / `internet off`, `tests <n>`, `background <n>`, `background_on_battery on` / `background_on_battery off`, `proactive_help on` / `proactive_help off`, `holdout on` / `holdout off`, or `cost_unit dollars` / `cost_unit tokens`. With no change asked, ask with AskUserQuestion which one to change, with **Leave as is** as an option. Call `settings` with only that value (`internet`, `weekly_test_sessions`, `background_tests_per_week`, `background_on_battery`, `proactive_help`, `holdout` or `cost_unit`).
3. **Confirm** in one line what changed. After a change to internet access, add that the next session's background refresh uses it. A change to proactive help or holding back applies from the next failed command or session start.
