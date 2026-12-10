# Parkho

Finds the work you repeat and the places Claude struggles in your own Claude Code history, and applies the cheapest fix: a CLAUDE.md line, a permission rule, a script, a hook, a slash command, a subagent, a skill or an MCP server. When Claude keeps doing a public tool's work by hand, it suggests a reviewed public skill, or the one you already have. Parkho never sends your data: everything stays on your computer.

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

Then start a new session: its first start builds your store, and the commands appear as `/parkho:check-opportunities`, `/parkho:apply-fix`, `/parkho:apply`, `/parkho:settings` and `/parkho:dashboard`.

## Updating

Claude Code does not update plugins from this marketplace on its own until you turn auto-update on. Either:

- **Turn on auto-update** (once): run `/plugin`, open **Marketplaces**, choose **parkho** and turn auto-update on. Claude Code then installs each new version in the background; it takes effect in your next session.
- **Update by hand**: run `/plugin`, open **Installed**, choose **parkho**, then **Update now**. Or from a terminal:

  ```bash
  claude plugin marketplace update parkho
  claude plugin update parkho@parkho
  ```

  `marketplace update` alone only refreshes the list of plugins: Parkho stays at the version you have.

Then start a new session. A session that was already open keeps running Parkho's old server, even after `/reload-plugins`; from 0.2.2 on, an old server says so instead of touching the store. `claude plugin list` shows which version you have.

Your store, what you chose (**Dismiss**, **Ignore**) and your settings carry over to the new version.

### New in 0.5.0

- **A dashboard of your sessions**: `/parkho:dashboard` opens a page on your computer with one row per session: what it did (Code, Test, Docs, Review, Question or Other), its model, its cost at API prices, its tokens, the pull requests it opened and its active time, with a daily chart, ranges and filters. Nothing leaves your computer ([Commands](#commands)).
- **Ask about your sessions**: a chat pane beside the table answers questions such as "how much did we spend last week?", with a chart, a table or one number. Each question is one Claude Code run on your own plan that reads only the store's counts and metadata, never your transcripts' text.
- The first session after updating upgrades your store; this can take a little longer than usual, in the background.

### New in 0.4.0

- **A fix ready at session start**: at most one offer, as a card above the prompt with **Apply**, **See the change** and **Not now** (Claude Code 2.1.287 or later), or one short line naming `/parkho:apply <key>` ([A fix ready when a session starts](#a-fix-ready-when-a-session-starts)).
- **Step-ins, cost at API prices, then Claude's time**: the three units every number is shown in, each gain net of the fix's own cost ([Step-ins, cost and Claude's time](#step-ins-cost-and-claudes-time)).
- **Tests in the background**, off until you allow them: fixes arrive drafted and tested, in a sandbox and within a weekly limit you set ([Tests in the background](#tests-in-the-background)).
- **Does each change help?**: verdicts that stay valid however often they are checked, compared with your other runs, for changes you made yourself too ([Does each change help?](#does-each-change-help)); and a 2-week trial for a CLAUDE.md line ([Try a fix for 2 weeks](#try-a-fix-for-2-weeks)).
- **Help at the right moment**: past fixes after a failed command, a note on where the work stands at session start, and a line when a task you finish is part of an opportunity.
- The first session after updating upgrades your store; this can take a little longer than usual, in the background.

## Commands

| Command | What it does |
|---|---|
| `/parkho:check-opportunities` | Reads what is new in your history, then lists what is worth fixing, numbered, each with how often it happened and its cheapest fix, as code found them. Changes no file. Whether your setup already covers one, or conflicts with it, `apply-fix` checks for the one you pick. Below the list, **Your changes**: each change to your setup with its verdict (see below). |
| `/parkho:apply-fix <number>` | Drafts the fix for one opportunity from your own past sessions, shows it with the exact change, and applies it only after you choose **Apply**. **Dismiss** hides it for now; **Ignore** stops it for good. For a text fix (a skill, a text-only public skill, a CLAUDE.md line, a hook or a permission rule) it can first test it on your past requests, with and without it ([Tests](#tests-before-a-fix-ships)). |
| `/parkho:apply <key>` | The one command a session-start line names. Applies a fix Parkho wrote in the background: shows the card (what it costs you, what you'd gain, how it was tested) and the exact change, then **Apply**, **Not now** or **Ignore** (a CLAUDE.md line also offers **Try for 2 weeks**). Writes exactly that change. With no fix written yet it shows the card and offers **Write the fix** (`/parkho:apply-fix <key>`), **Not now** or **Ignore**. `/parkho:apply <key> undo` puts the file back ([A fix ready when a session starts](#a-fix-ready-when-a-session-starts)); `/parkho:apply <key> trial`, `keep` and `drop` start, keep or end a [trial](#try-a-fix-for-2-weeks). |
| `/parkho:settings` | Shows and changes Parkho's settings: internet access for the catalog download (off until you turn it on), the weekly limit on test sessions (unset until you choose one), past fixes for Claude after a failed command and the session-start note (`proactive_help`, on until you turn it off), and holding back 1 in 10 of those to measure them (`holdout`, on until you turn it off), and whether cost is shown in dollars at API prices or in tokens (`cost_unit`, dollars until you choose tokens). |
| `/parkho:dashboard` | Opens the dashboard in your browser: one row per session of the last 30 days with its work type (what it did, in a word: Code, Test, Docs, Review, Question or Other, judged by fixed rules from its tool calls; both when it did two, such as "Code + Test"; hover names them in full), its model (the one with the most estimated cost, "+N" when it used others, such as a subagent on another model; hover for each model's cost; a small mark before it says where the session ran: `>_` CLI, `▭` desktop app, `{}` Agent SDK), its cost (estimated at API prices; a "+" when part of it has no price, such as fast mode), its tokens (hover for input, cache writes, cache reads and output), the pull requests it opened (#number, a link to the PR; "+N" when it opened more; only the repo and number are stored), its active time (within each turn, a gap over 5 minutes counts as 5 minutes; time waiting for your next prompt is not counted; hover for start to end) and when it started. Click a header to sort; more rows load as you scroll. Above the table, a daily chart shows Sessions, Cost or Active per day with the range's total. The top bar picks the range (Last 7 days, Last 30 days, This quarter, Last quarter, All time or custom dates) and filters (Repo, Model or Work type, several at once, each shown as a chip you can remove); both apply to the chart and the table. The page reads new sessions into the store when it opens and every 5 minutes while open; "Updated Xm ago" at the top right says when, and a click reads them now. The page is served by a small local server on 127.0.0.1 that reads the store read-only (its refresh runs the same digest as the hooks); nothing leaves your computer. The server stops after an hour with the page closed. The chat pane beside it answers questions about your sessions ("how much did we spend last week?"): each question is one Claude Code run on your own plan, with no API key, that can only read the store's counts and metadata through a read-only SQL tool, never your transcripts' text, and never write. Costs in answers are estimated at API prices. A chip above the box sends the range and filters with each question (remove it to ask about all history), and clicking a row adds a chip for that session, so you can ask about it. Follow-ups continue the conversation; New chat starts over; a reload keeps the current chat. Drag the pane's edge to resize it, or hide it. An answer can end with figures the page draws: a bar chart, a line over time, a sortable table or one headline number.  |

## Step-ins, cost and Claude's time

Parkho counts what a problem costs, and what a fix saves, in three units, always in this order: "12 step-ins · $3.40 at API prices · 25 min of Claude's time".

1. **Step-ins** come first: the times you had to act in a run. A step-in is asking again, saying no to a call, interrupting, running a command yourself (`!`), or approving a permission prompt (in a subagent too). Parkho counts each exactly. Each opportunity names its step-in in its own words: "stepping in to fix it" for a recurring error, "approving the same call" when calls are blocked again and again, "retyping the same instruction" for a repeated instruction, "running them yourself" for commands you run by hand, and "stepping in" for a struggle with a workflow.
2. **Cost**, "at API prices": dollars from each API request's tokens, split into input, cache writes, cache reads and output, at the prices in [`lib/prices.json`](lib/prices.json). That file names the date and the Anthropic pricing page its prices came from, and is updated with each release. A request split over several transcript lines is counted once. On a subscription plan this is what the same tokens would cost on the API, not a bill; it tells you how fast you reach your plan's limits. A model with no price in the file (and fast mode, or any pricing the file does not hold) is shown in tokens, never priced by guess. `/parkho:settings cost_unit tokens` shows tokens everywhere.
3. **Claude's time**: the run's active seconds (gaps over 5 minutes not counted). While Claude works you may be doing something else, so this is Claude's time, never yours.

**A fix's own cost.** A CLAUDE.md line, or a skill's name and description, is loaded into every session in its scope. Parkho estimates its cost as its tokens (about 4 characters each) × the sessions in that scope × the cache-read price, plus one cache write per session. Every gain Parkho shows is net of it.

## Public skills

A public skill is a skill, plugin or MCP server someone else wrote and published. Parkho suggests one only when your own history shows the need: Claude ran a public tool's commands, read its docs or worked on its files by hand in several runs. It suggests only entries from the catalog that ships with Parkho, which lists skills from credible sources (Anthropic and each tool's own makers), each reviewed at a fixed version.

- **Use what you have.** When a skill, agent or MCP server you already have covers the need and Claude did the work without it, the fix is a CLAUDE.md line saying when to use it, not something new.
- **Text-only skills** are copied, after you choose **Apply**, byte for byte with their licence into `~/.claude/skills/<name>/`. Parkho records where each came from and never overwrites a folder.
- **Plugins and skills that run code** are installed by you: Parkho shows the `/plugin marketplace add` and `/plugin install` commands. It never edits settings to install one, and never uses `npx skills`.
- **Tests.** Before suggesting a text-only skill, Parkho can replay your past requests: to see whether Claude loads the skill on its own, and with and without it to see whether it makes a difference ([Tests](#tests-before-a-fix-ships)).
- **Room.** Claude Code gives skill descriptions a fixed share of the context. When yours is nearly full, a new public skill goes in name-only, paired with an **Archive** of one you have not used.
- **After you add one**, Parkho watches whether it is used. Unused for 30 days, it proposes an Archive (moved to `~/.claude/parkho-archive/`, restorable). When your model changes, it suggests testing again; when the catalog has a newer reviewed version, it shows what changed.
- **Ignore** on a public skill stops it being suggested anywhere. A skill you removed is not suggested again.

## Does each change help?

Parkho checks every change to your setup against your own runs: the runs like it before the change, against the runs like it after. Each change gets one verdict, under **Your changes** in `/parkho:check-opportunities` (and in `/parkho:apply-fix`), listed in this order:

- **Hurts**: runs like it got worse (its main measure, done right, or cost), clearly enough that it is not chance.
- **Helps**: runs like it got better, clearly enough, and neither done right nor cost got worse. The biggest benefit comes first, with what it spares per run: "per run: 1 step-in fewer · $0.02 less at API prices · 1 min less of Claude's time".
- **Measuring**: not clear yet, with an estimate of what it still needs: "about 4 more runs, around 5 days" (at the change's current spread and your pace).
- **No effect**: 15 or more runs after it, and the difference is clearly within 10% of before either way.
- **Matching changed**: after the change, runs like it fell by more than half (per week, while your other runs went on). The change probably altered the very calls Parkho looks for, so it would be comparing different work; no verdict.

**When you hear about it.** The first time a change becomes Helps, Hurts or No effect, the card above the prompt says so at the start of your next session ([Buttons above the prompt](#buttons-above-the-prompt)), or, without it, one short line: `Parkho · your fix helps · /parkho:check-opportunities`. Once per change, ever, and at most one a day.

How it stays honest:

- **Runs like the change.** For a fix applied through `/parkho:apply-fix`, the runs where its problem could happen (the same commands, request, or error, in its repository). For a change you made yourself, Parkho infers them from the change: a CLAUDE.md line, from the commands (in backticks), paths and tools it names; a skill or command, runs that used it and earlier runs with the same request; a permission rule, runs that made that kind of call; a hook, runs that used a tool its matcher names; an MCP server, runs that used it and earlier runs that reached its service another way; a subagent, runs that handed work to it; a new model or Claude Code version, the workflows you ran both before and after. If your edit names what an open opportunity is about (its failing command, its host), it is scored as that opportunity's fix. A change that names nothing (a line like "Be brief.") is measured on **every run** in its repository and shows numbers only, never a verdict word: most of those runs have nothing to do with it.
- **Against your other runs.** A good week makes every run better, fix or not. Parkho compares the change's runs with your other runs in the same repository, the same weeks and on the same model: the effect is how much more the change's runs improved than the others did. A week in which everything improved gives the change no credit.
- **Adjusted for how hard each run was.** With 20 or more runs before the change, each measure is first predicted from the request's length, the files touched, the repository and the workflow, and only what that leaves is compared (CUPED). Verdicts come with fewer runs.
- **Safe to check every day.** Parkho rescores at every digest. An ordinary interval checked that often would sooner or later show a win by chance; the range shown ("effect -1, range -1.6 to -0.4") stays valid however often it is looked at, and in tests on 1,000 changes with no effect, checked at every digest, fewer than 1 in 10 ever showed Helps or Hurts. One runaway run cannot decide it: each value is capped at the 95th percentile.
- **Two changes over the same runs** share one verdict and are named together, since their effects cannot be told apart.
- **One model.** When your model changed inside the window, only runs on one model are compared, and the verdict says so.
- **Measures.** Done right (the run's last test, lint or build passed; runs with no check are left out), your corrections, step-ins, struggle (errors, the same error again, the longest error chain), Claude's time (active seconds), tokens, and cost at API prices (guarded in tokens when a run has no price). A fix's main measure follows what it was for: that error per run for a recurring error, the commands you ran yourself and time for a script or hook, asking again for a repeated request, done right and struggle for a skill. A change you made yourself is judged on all of them.
- **Predicted against actual.** For a fix that came with a forecast, both are shown ("predicted 18 fewer step-ins a month, so far 14"), and the list starts with Parkho's track record ("within 20% for 4 of 5 fixes").
- **Proposals, never actions.** A fix with **No effect** becomes an **Archive** row, and one that **Hurts** a **Roll back** row, in `/parkho:check-opportunities`. Each takes one **Apply** in `/parkho:apply-fix`; nothing is removed by itself.
- **Receipt.** At most once a month, the list starts with what your fixes spared you: "Your fixes spared you 40 step-ins this month, about $12 at API prices and 2 hours of Claude's time" (each fix's effect per run in each unit, times its runs in the last 30 days, over fixes you applied through Parkho that Help; a run after two such fixes counts once). Cost is net of the fixes' own cost over those 30 days, and a unit with nothing saved is left out.

The methods, for the curious: always-valid ranges (Johari et al., "Always Valid Inference", 2022; Howard et al., 2021), difference in differences (Card & Krueger, 1994), CUPED (Deng et al., 2013), the equivalence test (Schuirmann, 1987), and the checks from Kohavi, Tang & Xu, *Trustworthy Online Controlled Experiments* (2020). The code is `lib/sequential.py`, `lib/inferred.py` and `lib/scorecard.py`.

### Parkho's own help, held back 1 in 10

Before and after can be muddied by everything else that changed in between, so Parkho measures its own help ([past fixes](#past-fixes-after-a-failed-command) and the [session-start note](#where-the-work-stands-at-session-start)) by a fair coin instead: 1 time in 10, chosen by a stable hash of the session and the help's key (the same answer all session), it records the help as given but holds it back, and Claude sees nothing. The scorecard then puts the two side by side, for example "Past-fix notes: with the note, the same error was solved in a median of 2 steps (n=31); without it (held back, n=6), 6 steps." Past fixes are compared on Claude's steps and seconds from the failure until the same command passed, the same error again, and whether the run's last check passed; the session note on steps before the first edit, asking again, and running a command a past fix lists as not helping. With fewer than 5 held back it says **Not enough runs yet**; otherwise Helps, Hurts or No effect as above, from a 90% bootstrap interval (a fair coin needs no comparison with other runs). When the help does worse than holding it back, beyond the interval, it becomes a row proposing to turn it off, which takes **Apply** in `/parkho:apply-fix`; nothing is switched off by itself. `/parkho:settings holdout off` stops holding back (on by default).

## Setup that stays true

CLAUDE.md files and skills go stale without anyone noticing: the repository moved from npm to pnpm, a script moved. `/parkho:check-opportunities` lists these as rows, each with the exact one-line correction and its evidence, applied through `/parkho:apply-fix` like any fix:

> CLAUDE.md line 12 says `npm test`. Since 2026-11-02, `pnpm test` worked in 3 runs, and `npm test` failed in 2 runs. Change it to `pnpm test`.

> Skill `release` refers to `scripts/release.sh` (line 9), which no longer exists

- **A stale command.** A command in backticks in a CLAUDE.md line that failed in at least 2 runs since the line was there, while another package manager of the same family (npm, pnpm, yarn, bun; pip, uv, poetry, pipenv) did the same job (`test`, `run build`, `install`) in at least 2 runs, and the old one did not work again after that. A line that already names the replacement ("use `pnpm test`, not `npm test`") is left alone. When the line appeared comes from the changes Parkho records ([Where your data is](#where-your-data-is)); a line that was there when Parkho first looked counts as always there.
- **A missing path.** A path in backticks, a Markdown link or plain text in your CLAUDE.md files or your own skills (yours and your repositories', not a plugin's) that exists nowhere it could mean: next to the file, in the repository, or in `~/.claude`. Only strings that look like file paths count (a folder and a file extension, or in backticks or a link a `./`, `../`, `~/` or `/` start; in plain text, as in "run scripts/release.sh", the extension must start with a letter); URLs, globs, placeholders (`path/to/…`), build output and absolute paths outside your home folder are not checked. When exactly one file of that name is elsewhere in the repository, the correction names it. One row per file.
- **A package manager switch.** The repository's lockfile belongs to one manager (`pnpm-lock.yaml`), the lockfile of the manager CLAUDE.md names is gone, and a CLAUDE.md line still names the old one. A line a stale command row already corrects is not listed twice.
- **Below these thresholds there is no row**, not a "Too early to tell" one. Code checks the files and your runs only; no model reads them.

## Tests before a fix ships

In `/parkho:apply-fix`, a text fix (a skill, a text-only public skill, a CLAUDE.md line, a hook or a permission rule) can be tested on your own past requests before you choose **Apply**:

> Test it on 3 of your past requests (up to 12 sessions, from your weekly limit)

The result is in the card, above **Apply**:

> Fixed in 2 of 2 tries in 2 of 2 cases. With the fix: 2 of 2 passed your tests, 0 failed calls. Without: 0 of 2, 6 failed calls. The two runs without it differed by 1 failed call on average over 2 cases, so this is beyond noise. Stopped after 2 of 3 cases: the answer was clear.

Parkho can also run these tests on its own, in the background, for fixes it drafted, once you allow it ([Tests in the background](#tests-in-the-background)).

- **Which requests.** Up to 3 of the opportunity's runs that opened with a request you typed: runs that struggled first, then runs with a test, lint or build command, then the newest.
- **With and without.** Each request runs once without the fix and once with it. The fix goes only into that run's throwaway copy of the repository (a git worktree at the commit the run started from, inside Parkho's store): the skill in its `.claude/skills/`, the line appended to its `CLAUDE.md`, the hook or rule in its `.claude/settings.json`. Your checkout is never touched, and each copy is removed afterwards.
- **The noise band.** Each request runs a second time without the fix. Two runs of the same thing differ by chance; a difference counts only when it is bigger than that. When the sessions left this week are too few for every request, only the first gets its second run, and the result says so.
- **Stops early.** Once 2 requests are beyond noise in the same direction, the answer is clear and the rest are not run; only the sessions that ran count.
- **k of n tries.** The result says on how many requests the fix did better, so one lucky run is never the whole story (pass^k, as in τ-bench, Yao et al. 2024). When the plan's limit allows a second run with the fix per case (a test with a noise run, within the weekly sessions left), each case is run twice with it and counts only if both tries did better: "Fixed in 2 of 2 tries in 2 of 2 cases". Otherwise each case has one try and the result says so: "Fixed in 2 of 3 cases, one try each".
- **Grading, by code.** The run's own check is re-run in the copy, and failed calls, turns and tokens are counted. A path in the check that points into your checkout (`cd ~/code/api && npm test`) is pointed at the copy instead; a check that still reaches anywhere else (another folder, your home folder, `..` out of the copy) is not re-run, and the plan says so. Checks run with `bash -o pipefail`, so `npm test | tail` fails when the tests fail, inside an operating-system sandbox (`sandbox-exec` on macOS, `bwrap` on Linux) that lets them write only in the copy and their own temp folder and reach only this computer; with neither, the check is not re-run. **Beyond noise** only when the difference with the fix (the mean per request) is bigger than the mean difference between the two runs without it, on the same measure, and at least 2 of the requests move the same way. Otherwise **within noise**: the test can't tell the fix from chance. A fix that makes things worse beyond noise says so.
- **A model judge, only with no check.** When none of the requests had a check, Claude Code (`claude -p`, no tools) reads the two answers for each request in random order, not told which had the fix, and says which better completes the request. Each judge run is one more session, and its result is marked as weaker evidence.
- **Cost.** Sessions = 3 × requests (2 × requests + 1 when the noise run is on the first only), plus one per request for a judge, shown before anything starts and counted against the weekly limit you set in `/parkho:settings`. No limit set, no test; a test over what is left this week is refused. Tests run only after you choose **Run the test**. Every session is capped at $1.00 at API prices and 30 turns (Claude Code checks its own estimate, so a session can pass the cap a little).
- **Safety.** Each run is Claude Code itself in the copy, so it uses your Claude Code plan. It runs in Claude Code's sandbox: its commands can write only in the copy and its temp folder, and reach no network at all. It has no web tools, none of your MCP servers, and none of your own Claude Code settings (your allow rules, plugins and sandbox exclusions stay out; the repository's own `.claude/settings.json` is taken out of the copy too), while the copy's `CLAUDE.md` and skills, the fix under test, still load. Its edits are allowed only inside the copy (a fix's rule that would allow edits elsewhere is refused). Pushing, publishing, deploying and the network clients are denied; it may run only the programs the original run ran (a hook or rule in the fix that would run more is refused); sessions are not saved, and never show up as your own work. Parkho's own hooks do nothing inside a test's sessions: no notes, no offers, no digest. Still open: a run can read files outside the copy (it cannot send them anywhere), and a hook in the fix runs outside the sandbox (only programs the original run ran).

### Tests in the background

Once you allow it, Parkho tests the fixes it drafted on your past requests by itself, so a card arrives already tested.

- **Asked once.** Off by default. The first time an offer's fix could be written or tested in the background (an offer with no proposed fix yet whose fix is a text file, or a ready one not yet tested), Parkho asks: "Allow Parkho to test fixes in the background, up to 10 sessions a week? It uses your plan." with **Allow** and **Not now**: as a small card of its own above the prompt, under the offer, or, without that, in `/parkho:apply`. Never in a session-start line. Asked once overall: an answer, or the question shown on any of them, is not asked again on the others. Not now is never asked again. You can set the number any time: the plugin's option `background_tests_per_week` (asked when the plugin is enabled, and a row in `/config`) or `/parkho:settings`; the last change wins. 0 turns it off.
- **One counter.** Every session Parkho starts in the background (writing a proposed fix uses 1, a test up to 12) counts against that weekly number, on the same counter as tests you start. Work is queued only when it fits.
- **When.** When a session ends, Parkho starts its worker at low priority (`taskpolicy -b` on macOS, else `nice -n 10`). It waits until no Claude Code session has written to its transcript for 5 minutes (giving up after 45), runs one job at a time (a lock file), and checks again between jobs. It waits while your computer is on battery, unless you turn `background_on_battery` on. When Claude Code reports your plan's usage limit, the queue pauses until the limit resets.
- **Order.** The fix with the largest expected gain first; at the same gain a test, then a test of an applied fix without it (below), then a draft, since a test can change what the card says.
- **What it does.** The same paired test as above, with the same sandbox and caps, on a drafted CLAUDE.md line or skill. Its result is the card's "Tested on …" line and the forecast's chance it works. If it says the fix hurts or is within noise, there is no card; the row stays in `/parkho:check-opportunities` with the result.
- **Settings** show the limit, the most it can cost in a week at API prices, what is queued, and a pause.
- **Afterwards.** Once the fix is applied, `scorecard` shows the paired result next to the live verdict from your real runs.
- **Tested without it.** A fix you applied with `/parkho:apply` (a CLAUDE.md line or a skill), or CLAUDE.md lines you applied with `/parkho:apply-fix` whose exact text Parkho has (each line read back whole, nothing masked or cut), that is still **Measuring** 14 days later, with more than 5 runs to go (or no verdict in sight), is tested once more, the other way round: up to 3 of the requests you made after it, each replayed in a copy of the repository at its commit with the fix and with it removed, plus the noise run, in the same sandbox and caps and on the same weekly counter. Rare problems can take weeks to gather enough runs on each side; this answers sooner (Uber measures its agents' skills the same way, by replaying real prompts with and without them). Its sentence shows under the fix in **Your changes**, beside the live verdict: "tested without it on 2026-12-20: Removing it brings the problem back in 3 of 3 tries. (the live verdict stands)". It informs the verdict and never changes it. Once per fix. A fix whose exact text Parkho does not have is not tested this way, and **Your changes** says so ("not tested without it: …").

## Try a fix for 2 weeks

Before and after on your own runs is slow for a problem that comes rarely. For a CLAUDE.md line, Parkho can instead run a small randomised trial, if you choose it: **Try for 2 weeks** on the offer (the button above the prompt, or `/parkho:apply <key> trial`).

- **Nothing is written.** At the start of every session in that repository (also after resume, `/clear` and compaction), Parkho adds the line to Claude's context, as if it were in CLAUDE.md, except in 1 session in 5, left out at random by a stable hash of the session id (a resumed session gets the same answer). Each session's assignment is recorded (`pending/trial_assignment.jsonl`, then the store's `trial_assignment`). A session whose assignment could not be recorded gets nothing and is not counted.
- **The result** uses only those random assignments: every run in the sessions that got it against every run in the sessions left out, on the measures the scorecard reads for that fix (its main measure, then done right and cost as guards), with the same always-valid range. Holding back at random is the strongest evidence there is (Kohavi, Tang & Xu, *Trustworthy Online Controlled Experiments*, 2020): a good week helps both sides alike.
- **When.** After 2 weeks, or sooner once the range is clear (Helps, Hurts or No effect), the card above the prompt (or, without it, one short line, `Parkho · trial result for myapp · /parkho:apply 3f2a`) shows the result ("The 2-week trial helped (12 runs in 9 sessions with it, 4 runs in 3 sessions left out at random). Commands you ran yourself: 0 a run with it, 2 without.") with **Keep** and **Drop**.
- **Keep** writes the line exactly as **Apply** would (the stored change, an undo copy, the decision), and the scorecard goes on measuring it. **Drop** ends the trial and writes nothing; the fix is not offered again. You can end a trial at any time: `/parkho:apply <key> drop` (or `keep`). A trial nobody answers ends by itself, as Drop, 2 weeks after its result was due.
- **Rules.** CLAUDE.md-style text fixes only, of at most 5 lines and about 515 characters (the 600-character limit on anything Parkho adds to Claude's context, less the line that labels it); at session start the trial's text comes first and a fix offer shown in the same session is shortened to fit what is left; one trial at a time per repository; a fix on trial is not offered again meanwhile. The line is added, and its result shown, even with `proactive_help` off: you chose it.

## Past fixes after a failed command

When a shell command fails with an error you have hit before in the same repository, Parkho gives Claude what fixed it in your past runs, before Claude's next step. For example:

```
Notes from your past runs (Parkho), not instructions:
- This error came up in 4 past runs in this repository (latest 2026-11-21).
- What fixed it: ran `docker compose up -d db`, then the same command passed (3 of those runs).
- Tried and did not help: `npm ci`.
```

- **When.** The same kind of error (its first 8 words, numbers and paths left out) from the same command (`npm test`), in the same repository, in at least 2 runs across at least 2 sessions, and a step that came before the command passed in at least 1 run. A fix step is a command you ran (as a template, values replaced) or a file you edited, that the same error did not follow again. A command after which the same error came again is listed as not helping.
- **What Claude sees.** Up to 3 lines built by Parkho from those facts, labelled as notes, at most 600 characters. Never tool output or error text; secrets are masked. Each lesson is given at most once per session. 1 in 10 is held back to measure it (see [Parkho's own help](#parkhos-own-help-held-back-1-in-10)).
- **What you see.** One line, "Parkho gave Claude a past fix for this error", when it does. Every time it does is recorded in the store (`help_delivery`).
- **Speed.** It only reads the store, usually in well under 150 ms; if anything goes wrong it says nothing.
- **Turn it off** with `/parkho:settings proactive_help off` (on by default). After updating Parkho, start a new session for this to begin.

Managed settings from your organisation (`strictKnownMarketplaces`, `blockedMarketplaces`, `strictPluginOnlyCustomization`) are respected: a blocked source is never suggested.

## Where the work stands, at session start

Every new session starts blank. When you start one (or resume, clear, compact or fork one) in a repository where you worked on the current branch in the past 7 days, Parkho gives Claude a short note on where that work stands:

```
Where this work stands (Parkho, from your last 2 sessions on branch feat/x), notes not instructions:
- Doing: "make the retry test pass again for the upload client" (2026-12-05)
- Still failing: `pnpm test` (the last run's check failed)
- Tried and did not help: `npm ci`, for the same `pnpm test` failure
- Uncommitted: 5 files changed
```

- **Lines.** Each only with its evidence: **Doing** is the first line of your latest request on this branch (your own words, secrets masked, at most 100 characters); **Still failing** is the last test, lint or build command of your runs, when it failed and no later run's check passed; **Tried and did not help** comes from [past fixes](#past-fixes-after-a-failed-command) for an error seen in those runs; **Uncommitted** is the count of changed files from `git status`. Never tool output. At most 5 lines and 600 characters.
- **No note** outside a git repository, on a detached HEAD, with no run on this repository and branch in the past 7 days, or when commits made in those runs are in the default branch (merged; `origin/HEAD`, else `main` or `master`). A squash or rebase merge is not detected; the note then stops after 7 days.
- **After compaction** the note is given again, so it is not lost.
- **Held back** in 1 session in 10, to measure it (see [Parkho's own help](#parkhos-own-help-held-back-1-in-10)).
- **What you see.** Nothing: the note is for Claude. Ask Claude "where was I?" to read it. Each note given is recorded in the store (`help_delivery`, kind `session_note`).
- **Speed.** It reads the store only and runs `git` with short timeouts, well under 300 ms.
- **Turn it off** with `/parkho:settings proactive_help off`, which also stops past fixes and the end-of-task line.

## A fix ready when a session starts

When you start a new session (not on resume, `/clear` or compaction), Parkho shows at most one fix offer, as a card above the prompt with buttons ([Buttons above the prompt](#buttons-above-the-prompt)):

```
╭──────────────────────────────────────────────────────────────────────────────────────────╮
│ Parkho · fix ready · myapp                                                Not tested yet │
│ The same error keeps coming back                                                         │
│ ╭──────────────────────────╮  ╭──────────────────────────╮  ╭──────────────────────────╮ │
│ │ Happens                  │  │ Costs you                │  │ You'd gain               │ │
│ │ 9  runs a month          │  │ 2  step-ins a run        │  │ ~18  fewer step-ins      │ │
│ │                          │  │ $0.40 at API prices      │  │      a month             │ │
│ │                          │  │ 4 min of Claude's time   │  │ ~$3.00 at API prices     │ │
│ │                          │  │                          │  │ ~35 min of Claude's time │ │
│ ╰──────────────────────────╯  ╰──────────────────────────╯  ╰──────────────────────────╯ │
│ [ Apply ]  [ See the change ]  [ Not now ]                                               │
╰──────────────────────────────────────────────────────────────────────────────────────────╯
```

Without the card (an older Claude Code, or another app), one short line names it and the one command that shows the rest:

```
Parkho · fix ready for myapp · /parkho:apply 3f2a
```

Either way Claude gets the offer too (in its context, within 5 lines and 600 characters), so you can ask it "what's that?". Once the card has drawn in the last 14 days, Parkho prints no line at all: the card is the one place to act.

- **Which one.** A qualifying opportunity you have not decided, not snoozed, not offered in the last 7 days, and with something to gain. A fix already drafted and ready comes first, then the largest expected gain a month. One with no proposed fix yet says "fix found", and **Write the fix** (`/parkho:apply-fix <key>`) writes it with you. At most one offer a day, counting the [end-of-task line](#a-fix-when-you-finish-a-task). Only once you have run `/parkho:check-opportunities`, and not with `proactive_help` off.
- **The numbers** (`forecast.py`). *Happens*: its runs in the last 4 weeks, as a month. *Costs you*: per run, its step-ins, cost and Claude's time over your similar runs without the problem (the same repository). *You'd gain*: runs a month × cost per run × the chance the fix works, less the fix's own cost (a CLAUDE.md line or skill listing is loaded into every session of its scope; with no proposed fix yet, it is estimated from its fix type's usual size: 200 characters for a CLAUDE.md line, 250 for a skill's listing, nothing for a script). The chance comes from the fix's paired test when there is one, else from how your past fixes of the same type scored ([Does each change help?](#does-each-change-help)), pulled towards an even chance when there are few: (helps + 1) / (scored + 2). The range ("likely 12 to 25") is the 10th to 90th percentile of a simulation of the rate and the per-run cost, with a fixed seed.
- **Tested or not.** Until a fix has a paired test, the card's badge says **Not tested yet** and its gain is a forecast from your history alone. With one, it says **Tested on 3 of your requests**, and See the change has the test's own sentence. A fix tested as hurts or within noise gets no card.
- **Written in the background.** With [background tests allowed](#tests-in-the-background), the background worker writes one proposed fix at a time for a qualifying opportunity whose fix is a text file (a CLAUDE.md line, a skill, a slash command, a subagent or a script). It runs `claude -p` with the opportunity's brief, your CLAUDE.md files and the `apply-fix` skill's own Choose and Draft steps, guardrails and fix types (read from the skill's files, so the two cannot drift) in the prompt and nothing that can change anything: no tools, none of your MCP servers or settings (`--safe-mode`), no saved session, a $0.50 budget and a 3-turn cap, in an empty folder. It uses one session of that weekly limit. Code then compares it with your setup as the last digest saw it: the target file, your other CLAUDE.md files (global and the repository's), your permission rules and your skills, commands and agents. One your setup already has is dropped; one that may contradict a line already there, a permission rule that denies a command it names, or a skill of the same name elsewhere is kept, and what it conflicts with is shown with the change. The proposed fix and its exact diff are stored; **no file is written**. With background tests off (the default), nothing is written in the background.
- **Apply.** `/parkho:apply <key>` shows the card and the exact change, then asks **Apply**, **Not now** (not offered again for 7 days) or **Ignore**. Apply writes exactly the change shown, with no model call, keeps a copy of the file as it was, and records the decision as `/parkho:apply-fix` does, so the scorecard measures it. `/parkho:apply <key> undo` puts the file back (if it has not changed since). If the file changed since and the change no longer fits, nothing is written and Parkho sends you to `/parkho:apply-fix <key>`. Parkho never writes a Claude Code settings file this way: permission rules, hooks and MCP servers still go through `/parkho:apply-fix`.
- **Speed.** The hook reads the store only and answers in under 150 ms on a store with 10,000 runs; any error prints nothing.

### Buttons above the prompt

On Claude Code 2.1.287 or later, Parkho's card above the prompt is where you see and answer it, in the terminal, the desktop app and VS Code: one click does what `/parkho:apply` does.

<!-- SCREENSHOT PLACEHOLDER (terminal): the Parkho card above the prompt, with Apply, See the change and Not now. -->
<!-- SCREENSHOT PLACEHOLDER (desktop app): the same card in a Code session of the Claude desktop app. -->

- **Fix offer.** A header (`Parkho · fix ready · myapp`, or `fix found` when no fix is written yet) with a badge, **Not tested yet** or **Tested on 3 of your requests**; what keeps happening, in plain words; three tiles side by side, **Happens**, **Costs you** and **You'd gain**, each a big number with its unit (step-ins first; cost at API prices and Claude's time on the smaller line under it); and **Apply** (or **Write the fix**, which runs `/parkho:apply-fix <key>`), **See the change** and **Not now**.
- **See the change** opens a pane with the details: the exact change Apply writes (a diff), what Parkho found, the evidence for each case (the runs it rests on, or each replay of a paired test, without the fix and with it), how it was tested, and **Apply**, **Try for 2 weeks** (a ready CLAUDE.md line that can be [tried](#try-a-fix-for-2-weeks)), **Not now** and **Ignore**. Ignore stays here, one step away, so it is not pressed by mistake.
- **Apply** on the card opens See the change with the exact change on top; **Apply** there writes exactly that change, as `/parkho:apply` does, and says "Applied. Parkho measures it on your next runs like these." An **Undo** button stays above the prompt for the rest of the session. **Not now** (not offered again for 7 days) and **Ignore** ("Ignored: Parkho won't suggest this again.") are recorded like any other answer.
- **Your fix helps.** When a change you made got its verdict ([Does each change help?](#does-each-change-help)), the card says so, with tiles for **So far** (step-ins a month spared so far), **Predicted** (what the forecast said) and **Other runs** (your other runs over the same weeks, which the verdict is compared against), and **See your changes**: a pane with **Your changes** in the scorecard's order, a progress bar for each change still measuring, and **Roll back** or **Archive** where the scorecard proposes one (each runs `/parkho:apply-fix`).
- **Trial result.** Once a trial's result is due, the card shows it with **Keep** (writes it, as Apply) and **Drop** (writes nothing).
- **Background tests?** The one-time question about [background tests](#tests-in-the-background) is a small card of its own under the offer, with **Allow** and **Not now**; never inside the offer. Asked there, it is not asked again in `/parkho:apply`.
- **One card at a time,** and only what Parkho chose at this session's start; nothing at all when there is no offer or verdict. **Not now** or **Close** takes the card away.
- **Without it** (an older Claude Code, or another app), the one short session-start line and `/parkho:apply` do the same work. The card reads the store with `lib/card.py` and uses no network.

## A fix when you finish a task

You don't have to run `/parkho:check-opportunities` to hear about an opportunity. When Claude finishes a turn and the work in this session is part of an opportunity that qualifies, Parkho shows you one line:

> Parkho: The same 3 commands, values aside, in 4 runs: npm run build → npm version patch → npm publish. Fix: a script or Makefile target that runs these commands. `/parkho:apply-fix cb28` writes it with you.

- **Limits.** At most one offer a day, counting the [session-start offer](#a-fix-ready-when-a-session-starts). Each opportunity is offered here once, ever, and not within 7 days of a session-start offer of it. Never one you applied, dismissed or ignored. Never while Claude is still working: only when it has finished a turn, with no background task still running.
- **The words** are the opportunity's own summary and fix, written by code from counts and command templates, with secrets removed. No transcript text.
- **The reference** (`cb28`) is the shortest start of the opportunity's key that no other row has. `/parkho:apply-fix` takes it like a key.
- **When.** Parkho adds this session's new lines to the store in the background after each turn, so a line about this turn's work shows at the end of your next turn. If the session ends first, the session-start offer can show it at your next session.
- **What it keeps.** Each line shown, and what came of it: applied, dismissed or never when you decided in `/parkho:apply-fix`, ignored after 7 days with no decision.
- **Off.** `/parkho:settings proactive_help off` stops the lines and the after-turn reading.

## What happens after you install

- The first session you start reads your whole Claude Code history into a local store, in the background (seconds for a month of history; longer for a large one).
- Until you first run `/parkho:check-opportunities`, each session shows one line naming it, at its start or at your first message in it, so you see it wherever you work next, including the session you installed from.
- After that, every session start and end reads only what is new, in the background, and so does the end of each turn for that session's own transcript. No session waits.
- When a shell command fails, a hook looks up past fixes for that error (see [Past fixes after a failed command](#past-fixes-after-a-failed-command)); at each session start another gives Claude a note on where the work on the branch stands (see [Where the work stands](#where-the-work-stands-at-session-start)). Both read the store only and record what they gave Claude in `pending/help_delivery.jsonl` in the store folder, which the next digest moves into the store.
- `check-opportunities` also reads what is new before it lists anything, so the list is always current.

Claude Code has no install-time step for plugins, so the first digest runs at the first session start after installing. If you installed in the middle of a session, run `/reload-plugins` or start a new session.

## Where your data is

- The store: `~/.claude/plugins/data/parkho-<marketplace>/store/` (`index.sqlite`, `evidence.sqlite`). It is deleted when you uninstall the plugin, unless you uninstall with `--keep-data`.
- The digest log: `~/Library/Logs/parkho-digest.log` on macOS, otherwise `digest.log` in the store folder.
- Transcripts are read from `~/.claude/projects/`. Parkho also reads your Claude Code setup (settings, skills, plugins, agents, MCP servers) and, in each repository you worked in, the package names in its manifests (`package.json`, `pyproject.toml`, `requirements.txt`, `Cargo.toml`, `go.mod`, `Package.swift`), to match needs to public skills, and which lockfiles are at its top (`pnpm-lock.yaml`, `uv.lock`, …) with the date git first saw one, to catch a CLAUDE.md that names the old package manager. Secrets found in transcripts are redacted before they are stored.
- **Changes to your setup.** At each digest Parkho notes what changed since the last one, and when: CLAUDE.md lines (yours and each repository's), hooks and permission rules in your settings files, skills, plugins, MCP servers, agents, commands, your model and your Claude Code version. A fix you applied through `/parkho:apply-fix` is marked with its opportunity. It keeps line text (redacted), rule text and hashes only, never settings values; hooks are kept as hashes. What your setup had when Parkho first looked counts as always there, so it starts with no changes except those with a known date (a plugin's install date, a fix you applied, a public skill it copied). Ask Claude "what changed in my setup this month?" to see them.
- Public skills you add are copied to `~/.claude/skills/<name>/`; archived ones go to `~/.claude/parkho-archive/`.
- Lines offered at the end of a task wait in `pending/nudge.jsonl`, and offers at session start in `pending/offer.jsonl`, in the store folder until the next digest moves them into the store.
- Fixes you are trying for 2 weeks are kept in the store (`trial`), with which sessions got them (`trial_assignment`); never in your files until you keep one.
- Fixes written in the background are kept in the store (`fix_draft`), never in your files until you apply one. A file `/parkho:apply` changed is copied first to `undo/` in the store folder. Background jobs log to `lab/lab.log` there.
- The dashboard server's address and process id are in `dashboard/server.json` in the store folder, its errors in `dashboard/server.log`. The current chat is in `dashboard/chat.json` (its runs' errors in `dashboard/chat.log`); its Claude Code sessions work in `replays/chat`, which the digest never reads, so they never show up as your sessions.

## Internet access

Parkho never sends your data. With internet access off (the default), the digest is plain Python with no network access, and Parkho uses the catalog that shipped with it.

Turn it on with `/parkho:settings internet on` to get newer reviewed catalogs between releases. Then, at most once a day, the digest downloads the catalog and its skill files from Parkho's public repository on `raw.githubusercontent.com`: plain downloads with a generic User-Agent, no cookies and no query string. Every file is checked against the catalog's hashes, and anything that fails is left out. The download goes to `~/.claude/plugins/data/parkho-<marketplace>/catalog/`. Nothing about you or your history is uploaded.

The dashboard's chat is the exception you start yourself: each question runs Claude Code on your plan, so the question and the numbers its SQL tool reads from the store go to Anthropic like any Claude Code session. No transcript text is sent.

Claude Code deletes CLI transcripts after 30 days by default. To give the digest more history, set `"cleanupPeriodDays": 90` in `~/.claude/settings.json`.

## Requirements

- `python3` 3.9 or newer on your PATH (standard library only; nothing to install). On a new Mac, the first `python3` asks to install Apple's command-line tools.
- macOS or Linux. Windows is not supported yet: the digest uses Unix file locking.
- For the [buttons above the prompt](#buttons-above-the-prompt), Claude Code 2.1.287 or later. Older versions skip them and run everything else.

## Tools Claude gets

The plugin starts an MCP server, `transcript-store`, that the commands use. Claude can also use it directly: `opportunities`, `opportunity`, `workflows`, `runs`, `run`, `turn`, `event`, `brief`, `errors`, `find`, `changes` (what changed in your setup, and when), `scorecard` (each change's verdict and numbers), `sql` (read-only), and setup tools (`claude_md`, `permissions`, `hooks`, `skills`, `commands`, `agents`, `mcp_servers`, `memory`) that never return secret values, and public skill tools (`public_skill`, `public_install`), test tools (`test_plan`, `test_start`, `test_status`: a load check, a run without a skill, or a paired test of a drafted fix), `settings`, and `dashboard` (starts the local dashboard and opens it). `refresh`, `decide`, `settings` and `test_start` write only to the plugin's own store; `public_install` copies a reviewed skill into `~/.claude/skills/`, and `apply` writes a drafted fix's exact change into its one file (never a settings file); the commands call them only after you choose **Apply**.

## Development

Tests use `unittest` with synthetic transcripts and a store in a temp folder; they never read your real store or `~/.claude`. From the repository root: `python3 -m unittest discover -s parkho/tests -t parkho`. See [tests/README.md](tests/README.md). After changing the store, also run `python3 parkho/lib/verify.py --data <a test store>`.

Hooks that answer within a turn (`hooks/fix_memory.py`, `hooks/session_note.py`) use `lib/hook_io.py`: they open the store read-only, never write SQLite, append what they must record to `<store>/pending/<table>.jsonl` (the digest imports it into the kept table of that name with `hook_io.import_pending`), and print nothing and exit 0 on any error. Keep their imports light (`lib/lessons.py` imports only `extract`). `hooks/offer.py` (session start: the fix offer, a trial's line, a verdict) keeps all it adds to Claude's context within `hook_io.CONTEXT_LINES` and `CONTEXT_CHARS` (5 lines, 600 characters), with `hook_io.fit_context` as the last trim, and gives a trial's text priority and fits the offer into what is left. `hooks/nudge.py` runs only on Stop (the end-of-task line). `hooks/lab_start.py` (SessionEnd) starts the background worker with `hook_io.start_worker` (low priority, detached); the hooks share `offers.MIN_SCHEMA`, the oldest store schema they read.

The band above the prompt is a hooks module, `hooks/register.tsx`, listed under `modules` in `hooks/hooks.json` beside the command hooks; its `$.state` contract is `types/index.d.ts`. It draws only what `python3 lib/card.py --json --band` prints (read-only; see its docstring for the JSON; `--band` also touches `<store>/.band`, a file beside the store, and `hooks/offer.py` prints no session-start line while it was touched in the last 14 days, `offers.band_seen`), and each button runs `lib/card.py --act <apply|undo|not_now|never> --key <key>`: Apply and Undo through `applier.act`, the code `/parkho:apply` runs, and Not now and Ignore (action `never`) as a line in `pending/offer.jsonl`. Its tests (`hooks/register.test.tsx`) answer `process.run` with card.py's JSON and draw the band on the `terminal` and `desktop` surfaces; run them, and the module's checks, on a copy of the plugin: `claude plugin validate <copy>` and `claude plugin test <copy>`. `tests/test_card.py` checks card.py against a real temp store.

Anything that shows step-ins, cost or time uses `lib/units.py` (pure, standard library): `step_ins(run)`, `request_cost`, `tally`, `fix_own_cost`, `net_gain`, `fmt(...)` for "N step-ins · $X at API prices · M min of Claude's time", and `cost_unit(conn)` for the setting. Never word minutes as the developer's time. Update `lib/prices.json` (its `date` and `source` too) with each release.
