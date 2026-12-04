# Catalog tools (for Parkho maintainers)

`catalog_tool.py` builds the reviewed catalog of public skills that ships inside the Parkho plugin, in
`parkho/catalog/`. **Nothing in this folder runs on users' machines, and this folder is not part of the
plugin:** a maintainer runs it before a release, and only its output ships. The output format is in
[`../parkho/catalog/FORMAT.md`](../parkho/catalog/FORMAT.md).

The rules it enforces come from `reports/Recommending open source skills.md` (decisions D2, D3, D7 and D9):

- Credible sources only: Anthropic's marketplaces and repositories, and a service's own official repository. MCP
  servers only inside those plugins, or from the MCP Registry under a namespace verified to the service's own domain
  or GitHub org.
- High-gain kinds only: public toolchains and services, domain tooling, assets and templates. Generic process skills
  (code review, testing, TDD, refactoring) stay out unless you override their category.
- Items that run code (scripts, hooks, MCP or LSP servers) ship only from `anthropic` or `service_own` publishers.
- A person reviews every entry, and reviews it again whenever its commit changes. An entry not accepted at its current
  commit, or changed in any way since it was accepted, never ships. Code never approves anything.

Standard library only, Python 3.9 or newer.

## The workflow

Keep a work folder outside the repository (it holds downloaded repositories), and keep `drafts.json` and
`reviews.json` in this folder under version control, so the review history travels with the code.

```sh
cd catalog-tools
W=~/parkho-catalog-work

# 1. Pin a commit for every source and download each item's files at that commit.
GITHUB_TOKEN=$(gh auth token) python3 catalog_tool.py fetch --sources sources.json --work $W

# 2. Hash the files, read licences, raise flags, decide class and category.
python3 catalog_tool.py scan --work $W

# 3. Write drafts.json: the entry fields with machine guesses for the parts a person writes.
python3 catalog_tool.py draft --work $W --out drafts.json

#    Edit drafts.json (or have a model propose edits, then read them): signals, use_when, operations,
#    kind_of_help, and confirm publisher_class and service.

# 4. See what needs review, then record verdicts.
python3 catalog_tool.py review --drafts drafts.json --reviews reviews.json
python3 catalog_tool.py review --drafts drafts.json --reviews reviews.json --approve <id> --by <your name>
python3 catalog_tool.py review --drafts drafts.json --reviews reviews.json --reject <id> --by <your name>

# 5. Write the shipped catalog from accepted entries only.
python3 catalog_tool.py build --work $W --drafts drafts.json --reviews reviews.json --out ../parkho/catalog
```

### 1. fetch

For each source, `fetch` pins a commit SHA (the `sha` you give in `sources.json`, or what `ref` points at now), and
downloads the files at that commit into `$W/trees/`. Official marketplace entries already carry `source.sha`; that is
the commit used. An entry without one is fetched so you can see it, but flagged `unpinned_in_marketplace` and never
ships, because users would get whatever its branch holds.

Downloads use GitHub's API (pinning and file listings), `codeload.github.com` (one archive per repository and commit)
and `raw.githubusercontent.com` (single files). Every file is checked against git's own listing for that commit, and
files the archive leaves out or rewrites (`export-ignore`, `export-subst`) are fetched one by one, because Claude Code
installs from a git clone and the review must see what users get. Symlinks are recorded, never followed.

Without a token GitHub allows 60 API calls an hour, and `fetch` makes one or two per repository and commit, so the
full official marketplace (about 160 repositories) needs `GITHUB_TOKEN` (any read-only token; it is sent to
`api.github.com` only). To try a few items without one, narrow a run with
`--only <text>` (repeatable), which keeps items whose id contains the text. `fetch` writes `$W/fetch.json`; items
it skipped (npm or command sources, non-GitHub hosts) and failures are listed there and printed.

### 2. scan

`scan` writes `$W/scan.json`. Per item:

- **content_hash**: sha256 over the files the user receives (FORMAT.md spells it out).
- **licence**: the skill's own LICENSE files and its `license:` header first, then the repository's. Allowlist: MIT,
  Apache-2.0, BSD-2-Clause, BSD-3-Clause, ISC, MPL-2.0, CC0-1.0, Unlicense. None, unclear, proprietary, copyleft or
  conflicting licences make an item not copyable; it can still be a plugin, which the user installs from its author.
- **flags** and **class**: see FORMAT.md. Any code flag makes the class `runs_code`.
- **publisher_class** and **service**: a first guess. A repository owned by `anthropics` is `anthropic`, except
  `external_plugins/` and entries whose author is someone else, which are `anthropic_listed`. An owner listed in
  `service_orgs` is that service's own.
- **category**: `category_overrides` first; otherwise generic process words with no service connection make it
  `generic_process`; a service, an MCP or LSP server, or a database, monitoring, deployment, location or migration
  marketplace category make it `toolchain_service`; then domain words (`domain_tooling`) and asset words
  (`assets_templates`); anything else is `unsorted` and needs your decision.
- **install**: `/plugin install` for plugins; a copy for text-only skills with an allowlisted licence and a licence
  file that can ship; otherwise the plugin of the repository's marketplace that bundles the skill; otherwise none.

`scan --sources sources.json` re-reads `category_overrides`, `service_orgs` and `service_domains` without fetching
again.

### 3. draft

`draft` writes the full entry for every scanned item, with guesses in the fields a person writes: `signals` from MCP
and LSP server commands and URLs and file types named in the description, `use_when` from "Use when ..." sentences,
`kind_of_help` from words like "guidelines" or "workflow". `operations` starts empty. Keys starting with `_` are hints
for you (flag locations, licence state, author, the seed values) and never ship.

Running `draft` again keeps every field you changed and refreshes only fields still equal to their machine guess
(`_seed`). Drafts for items missing from the latest scan (after `fetch --only`, say) are kept and marked
`_not_in_scan`.

Signals follow the runtime's grammar (FORMAT.md): lowercase program names, host names or globs, fnmatch file
patterns, `ecosystem:package` names. Every entry needs at least one `commands`, `hosts` or `files` signal, because only
those show that a user did the work.

### 4. review

Without a verdict, `review` lists:

- **Needs review**: new items, items whose commit changed since their last review, and items edited since they were
  approved, with their class, publisher, licence, category, flags, and which fields are still machine guesses.
- **New SHA, same entry and files**: the commit moved (any commit to a monorepo moves it) but nothing in the entry or
  its files changed. `--approve-unchanged --by NAME` approves all of them at the new commit, keeping the flags you
  accepted before.
- **Will not ship whatever the verdict**, with the first reason: wrong publisher for code, generic category, no install
  path, a never-ship flag, malformed or too-broad signals.

`--approve ID` (repeatable) needs `--by NAME`. Flags such as `binary_file`, `invisible_unicode` or `base64_blob` must
be accepted by name: `--accept-flags base64_blob,large_file`. `--reject ID` and `--note TEXT` are also available.
`reviews.json` is an append-only history; each record holds the commit, the content hash and a hash of the whole
entry, so any later change to the entry needs a new review.

### 5. build

`build` writes `catalog.json` with only the entries accepted at their current commit and unchanged since, and copies
each text-only skill with a copy install into `files/<folder>/` with its licence and notice files. It rebuilds
`files/` from scratch, so an entry that stops shipping leaves nothing behind. Everything held or refused is printed and
saved in `$W/build_report.json`.

## sources.json

| Key | What it holds |
|---|---|
| `marketplaces` | `{"repo", "ref" or "sha"}` for each Anthropic marketplace. Each plugin entry becomes a `plugin` item. |
| `skill_repos` | `{"repo", "ref" or "sha"}` for Anthropic skill repositories. Every folder with a `SKILL.md` becomes a `skill` item. |
| `service_repos` | A service's own repositories: `{"service": "stripe", "repo", "ref", "take": "skills" \| "marketplace" \| "items"}`. `take: items` lists `{"kind": "skill" \| "mcp_server", "path", "registry_name"}`. Empty until you add one. |
| `service_orgs` | GitHub org to service (`{"stripe": "stripe"}`), so marketplace plugins from that org count as the service's own. |
| `service_domains` | Service to its domains (`{"stripe": ["stripe.com"]}`), for checking MCP Registry namespaces like `com.stripe/...`. |
| `mirrors` | `owner/repo` to a local git repository used instead of GitHub. Any source can also take `location`. |
| `category_overrides` | Entry id to category, your decision over the scan's guess. |

Service names are lowercase and spelled one way for every entry of that service (`stripe`), because Parkho groups
entries by service.

## Tests

Fully offline: every source is a temporary local git repository, and the HTTP layer fails if anything reaches for the
network.

```sh
cd catalog-tools && python3 -m unittest -v test_catalog_tool
```
