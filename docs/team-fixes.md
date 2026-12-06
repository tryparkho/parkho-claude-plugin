# Design: your team's fixes find you

Design note for issue #10 (part of the roadmap, #1). Nothing here is built. It ends with the decisions the owner
needs to make. It is written against the `roadmap` branch as it stands after #2 to #8.

## The idea in one paragraph

A developer applies a fix (a skill, a CLAUDE.md line, a script), and Parkho's scorecard says it **Helps**. With one
keystroke they can share that fix with their team. Parkho writes it into a folder of the team's own git repository,
and the developer opens a pull request the way they do for code. When a teammate's runs show the same struggle,
Parkho offers that fix in `/parkho:check-opportunities` and `/parkho:apply-fix`, with the author's measured result.
The fix is then scored again on the teammate's own runs. Parkho itself still opens no connection: git moves the files,
and only when the developer runs it.

## What already exists that this builds on

| Piece | Where | What it gives team sharing |
|---|---|---|
| `setup_change` (#2) | `lib/setup_changes.py`, schema | Each applied fix is a row with its kind, name, scope and `opportunity_key`. This is the thing that gets shared. |
| `change_score` (#3) | `lib/scorecard.py` | One verdict per change (Helps, No effect, Hurts, Not enough runs yet) with `n_before`, `n_after` and a 90% interval. These are the numbers that get shared. |
| `lesson` (#4) | `lib/lessons.py`, `extract.error_family`, `extract.command_class` | An error family (the first 8 words of a normalised error template: paths, strings, numbers and hex already replaced) and a command class (`npm test`). Hashed together they make the error fingerprint. |
| Paired test (#7) | `lib/replay.py`, `test_plan` / `test_start` | Lets the receiver test a teammate's text fix on their own past requests before Apply. |
| Public catalog | `parkho/catalog/`, `lib/catalog.py`, `catalog-tools/` | A file format, `content_hash` pinning, `signals` matching (`commands`, `hosts`, `files`) and review by a named person at an exact commit. The catalog bot (built 2026-12-05, not committed yet) shows the review rule: code re-records an approval only when the files are identical, and never approves anything new. |
| `decision`, `nudge`, apply-fix | schema, `skills/apply-fix` | The one place where a developer acts: **Apply**, **Change it first**, **Dismiss**, **Never**. |

So most of the parts exist. What is new is a second source of fixes (the team folder) next to the public catalog,
and an export step.

## 1. What leaves a machine, and how the developer sees and approves it

**Nothing leaves on its own.** Parkho writes files into a local clone of the team repository, and only when the
developer asks. The developer commits and pushes, or Parkho prints the git commands for them. Parkho never runs
`git push` and never runs `git fetch` (see decision D3). Rule 1 of the roadmap stays true word for word: Parkho's
only network use is the opt-in catalog download.

**A shared fix is one folder**, `fixes/<id>/` in the team repository:

```
fixes/<id>/
  fix.json        what it is, what it is for, its verdict numbers
  files/...       the fix's own files, exactly as applied (a SKILL.md, or a CLAUDE.md line in a .md file)
```

`fix.json` holds only:

| Field | Example | Source |
|---|---|---|
| `kind` | `skill` \| `claude_md_line` | `setup_change.kind` |
| `title` | "Run migrations before the API tests" | written by the developer when sharing; Claude drafts, the developer edits |
| `for` | `{"fingerprints": ["9f3c…"], "signals": {"commands": ["alembic"], "files": ["*.sql"]}}` | the fingerprint of the lesson or `recurring_error` row behind the fix, and catalog-style signals |
| `verdict` | `{"verdict": "Helps", "measure": "struggle", "n_before": 7, "n_after": 9, "low": -4, "high": -1}` | the primary row of `change_score` for this change; nothing else |
| `content_hash` | `sha256…` | computed as in `catalog/FORMAT.md` |
| `author`, `shared_at` | git user name, UTC day | the commit already says who; the file says it plainly |

What never goes in: transcripts, prompts, file contents other than the fix's own files, tool output, command lines,
run keys, session ids, `refs`, repository paths, medians of time or tokens, and the lesson's `fix_steps` and
`dead_ends` (they are command templates taken from tool calls; see D5).

**How the developer sees it.** Sharing is one more option on the result card in `/parkho:apply-fix`, shown only
for a fix whose verdict is **Helps** and only when a team folder is set:

1. Parkho shows the whole folder it will write: `fix.json` as plain lines and the fix's files in full.
2. Secrets are removed with `extract.SECRET_PATTERNS`, and the card says when something was removed.
3. One question: **Share**, **Change it first**, **Not this one**.
4. On Share, Parkho writes the folder on a new branch of the clone and prints `git push` plus the pull request
   command. The pull request is the second look, and the team's normal review is the gate.

The team folder is a setting, `team_folder <path>` in `/parkho:settings`, off by default. Until it is set, nothing
in this design runs.

## 2. Matching a fix to a teammate's struggle without sharing their runs

Matching happens **on the receiver's machine**, against the receiver's own store. The only thing that crosses
between machines is the shared fix, so nobody's runs are sent anywhere.

- **Error fingerprint.** `sha256(team_salt + error_family + "\0" + command_class)`, first 16 hex characters.
  `team_salt` is a random value in the team repository's `team.json`, so fingerprints from two teams cannot be
  linked. The repository path is left out (today's `lessons.key` includes it), so the same error in two clones on
  two machines matches. When the rollup builds `lesson` and `recurring_error` rows, it also computes this fingerprint.
  A team fix whose `for.fingerprints` holds it matches.
- **Signals.** For fixes not tied to an error (a skill for a workflow, a CLAUDE.md line for a repeated instruction),
  the fix carries catalog `signals`. Parkho reuses `catalog.matches()` against the receiver's commands, hosts and
  files, with the same rules that refuse signals matching almost everyone (`git`, `*.md`).
- **Where the match shows.** As a line on the matching opportunity row, beside any `public` lines: "Your team: *Run
  migrations before the API tests* (Asha; Helps on her runs: 9 after, struggle down 1 to 4)". apply-fix then treats
  it like a text-only public skill. The receiver reads it, can test it with the paired test (#7), and applies it with
  **Apply**. Applying it records a `setup_change` with `source = team` and the fix id. The receiver's own scorecard
  then measures it on their own runs, exactly as it measures any other change.
- **Not in the turn.** The `fix_memory` and `nudge` hooks may say that a team fix exists ("a teammate's fix
  matches this error: /parkho:apply-fix 3"). They never put the teammate's text into Claude's context. Rule 2 lets
  help reach Claude without approval only when code extracted it from the developer's *own* runs, and a teammate's
  file is not that.

A note on hashing: a hash hides an error family only from people who cannot guess it. Teammates who hit the same
error can guess it, which is the point. That is why the salt is per team, and why the family's text itself is never
written to the team repository (see D6 for the one exception).

## 3. Trusting a teammate's fix before it reaches others

The trust comes in four layers. Each one is cheap, and none of them depends on Parkho running a server.

1. **Measured before sharing.** Only a fix with a **Helps** verdict can be shared. Rule 6 still applies: below 5 runs
   on either side the verdict is "Not enough runs yet", and the share option does not appear.
2. **Reviewed like code.** A fix reaches others only once it is merged into the team repository's main branch, so
   the team's branch protection and pull request review decide. This is the catalog's rule ("a person reviews
   every entry") with the team as reviewer. Parkho reads only the clone's main branch and skips any folder whose
   files do not match its `content_hash`.
3. **Shown as the author's numbers, never pooled.** The card says "Helps on Asha's runs (9 after)". It does not merge
   numbers across people: different people's runs are not comparable samples, and the author's numbers are
   self-reported and cannot be checked from another machine. They are a reason to look, not proof.
4. **Measured again on yours.** After Apply, the receiver's scorecard decides. A team fix with **No effect** or
   **Hurts** turns into an Archive or Roll back row, like any applied fix. Optionally (D4), the receiver's verdict
   can be added back as one line in `fixes/<id>/verdicts/<name>.json`, so the card can say "Helps for 3 of 4 people
   who measured it".

**Text only at first.** Scripts, hooks, slash commands and MCP servers run code. The public catalog lets code ship
only from Anthropic or the service itself (D7 in the catalog research). The first version shares only skills and
CLAUDE.md lines (the `text_only` class). Code fixes wait for D2.

Outside evidence for building it this way: curated skills helped by 16.2 points on average in SkillsBench, while
skills a model wrote for itself scored 1.3 points worse ([arXiv 2602.12670](https://arxiv.org/abs/2602.12670)).
In SWE-Skills-Bench, 92 of 98 public skills had no significant effect
([arXiv 2603.15401](https://arxiv.org/abs/2603.15401)). So a fix that a person reviewed and that was measured on
real runs is worth sharing, and an unmeasured one is mostly noise.

## 4. A team of 1 or 2

- **Team of 1.** The team repository is the developer's own private repository. Sharing becomes "keep my fixes
  across my machines and reinstalls". Fingerprint matching still works between their laptop and their desktop.
  Review is the developer alone, which is the same trust as applying the fix in the first place. Lead counts make
  no sense here and are not shown.
- **Team of 2.** Fixes work as designed: the other person reviews the pull request. Counts cannot be anonymous:
  "2 people hit this" means "you and the other one". k-anonymity needs at least k people behind every released
  count ([Sweeney 2002](https://doi.org/10.1142/S0218488502001648)), and here k
  is at most 2. So counts stay off below 3 members (D6), and the setting says why.
- **Any size.** Nothing changes for a developer who never sets `team_folder`. Everything above is opt-in per
  developer, inside a repository the team chose to create.

## The lead's view ("5 people hit this deploy error this week")

This is the part with the most privacy weight, so it comes after fixes and is a separate opt-in (D6).

- Each developer who turns on `team_counts` adds one file per week, `counts/<ISO week>/<random member id>.json`:
  `{"fingerprint": runs}` for fingerprints with 2+ runs that week, and nothing else. Parkho writes it, and the
  developer pushes it like any other change, so they can read it first.
- A weekly view (`/parkho:team`, or a section of check-opportunities) adds up the files: "people per fingerprint
  this week". It shows a fingerprint only when 3 or more people have it. It labels a fingerprint with the title of
  a shared fix that matches it. When none does, it says "no team fix yet", plus the error family text if a member
  chose to name it (D6).
- **Honest limits.** In a repository reviewed by pull request, the commit author is known, so the random member id
  hides nothing from someone who reads git history. These counts are private from everyone outside the team, not
  from the team. The setting has to say this in one sentence before it can be turned on.

## 5. Cost, and the smallest useful version

**Smallest useful version (v0): share a measured text fix; have it offered on a matching struggle.**

| Part | Work | Reuses |
|---|---|---|
| `team_folder` setting; read `team.json` and `fixes/*/fix.json` from the clone's main branch, check hashes | small | `catalog.load`, `catalog.content_hash` |
| Team fingerprint on `lesson` and `recurring_error` rows at rollup | small | `error_family`, `command_class` |
| Match team fixes to opportunity rows (fingerprints, then signals) | small | `catalog.matches` |
| apply-fix: a "Your team" line and option; `setup_change.source = team` | medium (skill text and one tool field) | public skill path in apply-fix, `public_install` |
| apply-fix: **Share** on a Helps fix; write the folder on a branch; print git commands | medium | `change_score`, `SECRET_PATTERNS` |
| `docs`: team repository layout (`team.json`, `fixes/`), README section, verify.py checks, unit tests | small | `tests/helpers.py` |

That is about the size of the public-skill runtime path in 0.3.0, because it is the same shape: read a reviewed
folder, match by signals, offer through apply-fix. It needs **no schema change** apart from allowing `team` as a
`setup_change.source` value and keeping the fix id in `detail`. It needs no new hook and no network code.

v0 leaves out code fixes, verdicts sent back, counts and the lead's view, in-turn mentions, and any automatic
`git pull`. Each of these can be added later without changing the v0 format, because `fix.json` carries a `format`
number and readers ignore fields they do not know, as in the catalog.

**v1:** adopters' verdicts sent back (D4); a mention in the `fix_memory`/`nudge` line that a team fix exists.
**v2:** counts and the lead's view (D6); code fixes behind stricter review (D2).

**Ongoing cost.**
- The team repository's format becomes a public contract. Version it from day one.
- Fingerprints change if `normalize_error` or `ERROR_FAMILY_WORDS` change. A change there must bump a
  `fingerprint_version` field, or matches across versions of Parkho silently stop working.
- A shared fix goes stale as the code changes. The receiver's own scorecard is the guard. An author's later
  **No effect** or **Hurts** verdict should prompt them to Archive the shared folder too, through a pull request
  like any other change.
- Support load: git conflicts are avoided because each fix and each weekly counts file is its own file.

## Decisions for the owner

Each has a recommended default.

- **D1. Ship v0 at all, and when.** Recommended: after the scorecard has a few weeks of real verdicts on the owner's
  own machine. Sharing depends on Helps verdicts that people believe.
- **D2. Which fix types can be shared.** Recommended: v0 skills and CLAUDE.md lines only. Scripts, hooks and
  permission rules come later, and only after the team repository requires a second reviewer for them.
- **D3. Who moves the files.** Recommended: the developer runs git; Parkho never fetches or pushes. Alternative: the
  background digest runs `git pull --ff-only` in the team folder once a day, behind its own switch. That would be
  Parkho's second network use and would change rule 1's wording.
- **D4. Send adopters' verdicts back.** Recommended: yes in v1, verdict and run counts only, written by Parkho and
  pushed by the developer.
- **D5. Share a lesson's fix steps** (command templates and file names, not a file the developer wrote). Recommended:
  no. They come from tool calls, and a teammate can turn a lesson into a CLAUDE.md line or skill and share that.
- **D6. Counts and the lead's view.** Recommended: v2, a separate `team_counts` switch, off by default, shown only
  for 3+ people. The error family text is written only when a member chooses to name it. The setting states plainly
  that teammates can see who pushed which counts file.
- **D7. Where the team folder lives in the repository.** Recommended: its own small repository (`<team>/parkho-team`),
  not a folder inside a product repository. That keeps reviews and permissions separate.
- **D8. Words.** Recommended: "team fix" for a fix shared through the team folder, and "Share" for the action. Both
  need adding to `GLOSSARY.md`. "Team" alone is too vague, and "publish" belongs to public skills.
