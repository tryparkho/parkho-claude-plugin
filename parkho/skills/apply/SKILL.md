---
name: apply
description: Show a fix Parkho offered and apply one it wrote in the background, after showing its exact change and what it would gain; try a CLAUDE.md fix for 2 weeks first; keep or drop a trial; or undo one applied this way.
argument-hint: <key> [undo | trial | keep | drop]
disable-model-invocation: true
allowed-tools: mcp__plugin_parkho_transcript-store, AskUserQuestion
---

# Apply a proposed fix

Arguments: **$ARGUMENTS**: a key (or the short key the offer named), optionally followed by `undo`, `trial`, `keep` or `drop`.

Every tool named here belongs to the `transcript-store` MCP server of this plugin. You do not write or edit any file yourself: the `apply` tool writes exactly the change it shows. If a tool returns an error, show it in one line and stop.

## Steps

1. **Undo, trial, keep, drop.** If the arguments end with `undo`, `trial`, `keep` or `drop`, call `apply` with the key and that `action`, show its answer in one or two lines, and stop. (`trial` tries the fix for 2 weeks without writing it; `keep` writes a fix on trial; `drop` ends a trial and writes nothing.)
2. **Show.** Call `apply` with the key (`action` `show`). Show its answer as it is: the card (what keeps happening, what it costs, what the user would gain, and how it was tested or "Not tested yet") and the exact change. Do not add numbers of your own and never call an untested gain tested. If the answer says the proposed fix cannot be applied, say so in one line and offer `/parkho:apply-fix <key>`; stop. If the answer has a `NOT WRITTEN:` line (no fix is written yet), do step 3, then ask with AskUserQuestion, options **Write the fix**, **Not now** and **Ignore**: for Write the fix, tell the user to run `/parkho:apply-fix <key>`, which writes it with them; for Not now and Ignore call `apply` with `not_now` or `never`; then stop.
3. **Background tests, once.** Only if the answer ends with a `CONSENT:` line (Parkho asks it once overall, wherever it is first asked): ask its question first, word for word, with AskUserQuestion, options **Allow** and **Not now**. Call `apply` with the same key and `action` `allow_tests` (Allow) or `tests_not_now` (Not now), and show its answer in one line. Never answer it for the user.
4. **Ask** with AskUserQuestion, one question, options: **Apply**, **Not now** (not offered again for 7 days), **Ignore** (Parkho won't suggest it again). Only if the answer has a `TRIAL:` line about trying it, add **Try for 2 weeks** (nothing is written; Parkho adds the line at session start in that repository and leaves it out of 1 session in 5 to compare). If the answer's `TRIAL:` line says a trial is running, ask instead with options **Keep** (writes it), **Drop** (ends it, writes nothing) and **Not yet**; Not yet does nothing.
5. **Act.** Call `apply` with the same key and `action` `apply`, `not_now`, `never` (for Ignore), `trial`, `keep` or `drop`. Show its answer in one or two lines. If it says the change no longer fits the file, tell the user that nothing was written and that `/parkho:apply-fix <key>` writes it again with them.
