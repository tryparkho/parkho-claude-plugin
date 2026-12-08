---
name: apply
description: Apply a fix Parkho drafted in the background, after showing its exact change and what it would gain; or undo one applied this way.
argument-hint: <key> [undo]
disable-model-invocation: true
allowed-tools: mcp__plugin_parkho_transcript-store, AskUserQuestion
---

# Apply a drafted fix

Arguments: **$ARGUMENTS**: a key (or the short key the offer named), optionally followed by `undo`.

Every tool named here belongs to the `transcript-store` MCP server of this plugin. You do not write or edit any file yourself: the `apply` tool writes exactly the change it shows. If a tool returns an error, show it in one line and stop.

## Steps

1. **Undo.** If the arguments end with `undo`, call `apply` with the key and `action` `undo`, show its answer in one line, and stop.
2. **Show.** Call `apply` with the key (`action` `show`). Show its answer as it is: the card (what keeps happening, what it costs, what the user would gain, and how it was tested or "Not tested yet") and the exact change. Do not add numbers of your own and never call an untested gain tested. If the answer says the draft cannot be applied, say so in one line and offer `/parkho:apply-fix <key>`; stop.
3. **Background tests, once.** Only if the answer ends with a `CONSENT:` line: ask its question first, word for word, with AskUserQuestion, options **Allow** and **Not now**. Call `apply` with the same key and `action` `allow_tests` (Allow) or `tests_not_now` (Not now), and show its answer in one line. Never answer it for the user.
4. **Ask** with AskUserQuestion, one question, options: **Apply**, **Not now** (not offered again for 7 days), **Never** (stop suggesting it).
5. **Act.** Call `apply` with the same key and `action` `apply`, `not_now` or `never`. Show its answer in one or two lines. If it says the change no longer fits the file, tell the user that nothing was written and that `/parkho:apply-fix <key>` drafts it again with them.
