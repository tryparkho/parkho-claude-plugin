# Catalog of public skills: file format 1

This folder is the reviewed catalog of public skills that ships inside each Parkho release. A Parkho maintainer
writes it with `catalog-tools/catalog_tool.py build`; nothing in this folder is written on a user's machine.
Parkho reads it on the user's machine (`lib/catalog.py`) to match public skills to opportunity rows, and copies the
files under `files/` when the user applies a text-only public skill.

```
catalog/
  FORMAT.md        this file
  catalog.json     the entries
  files/<folder>/  the files of each text-only skill Parkho may copy, with its licence (only when such entries exist)
```

A **public skill** is a skill, plugin or MCP server someone else wrote and published. The catalog holds only items
from credible sources (Anthropic's own marketplaces and repositories, and a service's own official repository) in
high-gain categories, and only entries a named maintainer accepted at the exact commit the entry records.

## catalog.json

```json
{"format": 1, "generated_at": "2026-12-03T14:08:20Z", "entries": [ ... ]}
```

| Field | Meaning |
|---|---|
| `format` | `1`. Parkho's runtime does not read it today; a future format change bumps it. |
| `generated_at` | UTC time of the build, `YYYY-MM-DDTHH:MM:SSZ`. Always this shape, so comparing two values as strings orders them in time (the runtime uses this to prefer a newer downloaded catalog). |
| `entries` | Entries sorted by `id`. Empty until a maintainer accepts the first entry. |

## Entry fields

| Field | Type | Meaning |
|---|---|---|
| `id` | string | Stable id: `<owner>/<repo>` followed by `/<path>` when the item is a folder inside the repository. Example: `anthropics/skills/skills/pdf`. |
| `kind` | `skill` \| `plugin` \| `mcp_server` | What the item is. |
| `name` | string | Skill name (its `SKILL.md` `name`), or the plugin's name in its marketplace. |
| `publisher_class` | `anthropic` \| `service_own` \| `anthropic_listed` | `anthropic`: code in a repository owned by `anthropics`. `service_own`: the service's own official repository or organisation. `anthropic_listed`: a plugin someone else wrote that an Anthropic marketplace lists; always `text_only`. |
| `service` | string or null | The service the item belongs to, lowercase and spelled the same in every entry for that service (`stripe`). Null for general Anthropic skills. |
| `source` | object | `{"repo": "owner/repo", "path": "folder in the repo, or empty", "reviewed_sha": "<40-hex commit>"}`. The commit the maintainer reviewed. |
| `content_hash` | hex string | sha256 over the item's files; see "content_hash" below. |
| `files` | list | For `copy_path` entries: every shipped file, `[{"path": "LICENSE", "sha256": "<hex>"}, ...]`, in content_hash order. Empty for other entries. |
| `licence` | string or null | SPDX id or expression at `reviewed_sha` (skill folder first, then repository root). Null when there is none, it is unclear, or it is proprietary. |
| `class` | `text_only` \| `runs_code` | `runs_code` when any code flag is set (see Flags). Only `anthropic` and `service_own` items may be `runs_code`. |
| `flags` | list of strings | Every flag the scan raised, sorted. Informational on the device; build already applied the rules. |
| `description` | string | The item's own description (the maintainer may correct it). |
| `description_chars` | integer | `len(description)` in Unicode code points. |
| `kind_of_help` | `capability` \| `preference` | Capability: adds what the model lacks (public tool, service, domain). Preference: encodes how a team works. |
| `category` | `toolchain_service` \| `domain_tooling` \| `assets_templates` | High-gain kind. Generic process skills (review, testing, refactoring) never ship unless a maintainer re-categorised them. |
| `signals` | object | When the item is relevant; see "signals". |
| `use_when` | list of strings | Short example requests, for text search and for the reviewer. |
| `operations` | list of strings | What the item can do, for judging whether it supports the operations a need requires. |
| `install` | object | How the user gets it; see "install". |
| `review` | object | `{"verdict": "accepted", "by": "<maintainer>", "at": "<UTC time>", "sha": "<commit>"}`. `review.sha` always equals `source.reviewed_sha`. The runtime skips entries whose verdict is not accepted. |

Readers should ignore fields they do not know, and skip an entry whose `kind`, `class` or `publisher_class` has a
value they do not know.

## signals

The same grammar as Claude Code's plugin `relevance` block, as Parkho's runtime matches it:

| Key | Values | Matched against |
|---|---|---|
| `commands` | lowercase bare program names: `terraform`, `stripe` | every program in every segment of a command the user's sessions ran |
| `hosts` | lowercase host names or fnmatch globs: `stripe.com`, `*.stripe.com` | hosts reached; a name matches exactly or as a parent domain (`stripe.com` matches `docs.stripe.com`) |
| `files` | fnmatch patterns: `*.tf`, `Dockerfile` | a file's name or its path |
| `manifest_deps` | `ecosystem:package` with ecosystem `npm`, `cargo`, `pypi`, `go` or `swift` (`npm:@anthropic-ai/sdk`, `go:github.com/stripe/stripe-go/v76`), or a bare package name for any ecosystem | package names from manifests; ranks only |

Only `commands`, `hosts` and `files` show that the user did the work, so every entry has at least one of them.
Build refuses signals that would match nearly everyone (`git`, `python`, `*.md`, `*.com` and the like).

## install

Exactly one shape:

| Shape | For | The user does |
|---|---|---|
| `{"plugin": "name@marketplace", "marketplace_add": "owner/repo"}` | plugins, and skills that run code or cannot be copied but are bundled in a plugin of their repository's marketplace | `/plugin marketplace add owner/repo` (when that marketplace is new to them), then `/plugin install name@marketplace`. Parkho never edits settings to do this. |
| `{"copy_path": "files/<folder>"}` | `kind: skill`, `class: text_only`, an allowlisted licence | Parkho copies the folder into `~/.claude/skills/<name>` after the user accepts. `copy_path` is relative to the folder holding `catalog.json`. |
| `{"mcp_registry_name": "com.example/server"}` | `kind: mcp_server`, from the MCP Registry, namespace verified to the service's own domain or GitHub org | shown as a pointer; nothing is installed by Parkho. |

`<folder>` is the entry `id` with `/` replaced by `__` and any character outside `A-Za-z0-9._-` replaced by `_`
(`files/anthropics__skills__skills__brand-guidelines`). Use `copy_path` as given rather than rebuilding it.

Licences that allow copying: MIT, Apache-2.0, BSD-2-Clause, BSD-3-Clause, ISC, MPL-2.0, CC0-1.0, Unlicense. Every
`copy_path` folder holds `SKILL.md` and at least one file named exactly `LICENSE`, `LICENSE.txt`, `LICENSE.md` or
`NOTICE`. When the licence text lives only at the repository root, build adds it (and the root `NOTICE`); when a
skill keeps its licence as `COPYING` or `LICENCE`, build adds a copy named `LICENSE`. A name the skill already uses is
added with a `REPO-` prefix. A skill whose licence is only named in its header, with no licence text anywhere, is
not copied. Those added files are part of `files` and `content_hash`.

## content_hash

sha256 over the files the user receives, as a bare lowercase hex digest. For a `copy_path` entry that is exactly the
shipped folder, including added licence files. For a plugin it is the plugin's folder at `reviewed_sha`; for a skill
installed through a plugin, the skill's folder.

For every regular file, in path order, feed `utf8(relative path) + b"\0" + file bytes + b"\0"`, with `/` as the
separator. Path order is the order Python gives `Path` objects, folder by folder:

```python
h = hashlib.sha256()
for f in sorted(p for p in folder.rglob("*") if p.is_file()):
    h.update(str(f.relative_to(folder)).encode() + b"\0" + f.read_bytes() + b"\0")
content_hash = h.hexdigest()
```

Ordering folder by folder differs from ordering whole path strings only when a folder name is a prefix of a sibling
name followed by a character that sorts before `/` (`ref/a.md` beside `ref-b.md`). Build refuses a `copy_path` entry
whose files would sort differently under the two orders, so either order gives the same hash for every shipped entry.

## Flags

Code flags (any of them makes `class` `runs_code`):

| Flag | Raised when |
|---|---|
| `scripts_dir` | a file inside a `scripts/` or `bin/` folder |
| `executable_file` | a file with an executable bit or a `#!` line |
| `code_file` | a file with a program extension (`.py`, `.sh`, `.js`, `.ts`, ...) or a native binary extension |
| `hooks` | `hooks/hooks.json`, `hooks` in `plugin.json` or the marketplace entry, or `hooks:` in a Markdown header |
| `mcp_server` | `.mcp.json`, `mcpServers` in `plugin.json` or the marketplace entry, or an MCP Registry item |
| `lsp_server` | `.lsp.json`, or `lspServers` in `plugin.json` or the marketplace entry |
| `bash_allowed` | `allowed-tools` grants Bash |
| `command_injection` | ``!`command` `` or a ` ```! ` block in a `SKILL.md` or a slash command |
| `curl_pipe_shell` | a download piped into a shell or interpreter (`curl ... \| sh`, `irm ... \| iex`) |

Flags a maintainer must accept by name when approving (build holds the entry otherwise): `binary_file`,
`archive_file`, `pyc_file`, `office_file`, `large_file` (over 256 KB), `whitespace_padding`, `invisible_unicode`
(zero-width, bidi, tag or variation-selector characters), `base64_blob` (200 or more base64 characters),
`curl_pipe_shell`, `symlink`.

Flags that never ship: `unpinned_in_marketplace` (the marketplace entry names no commit, so users would get whatever
its branch holds), `mcp_namespace_mismatch` (the registry namespace is not the service's own).

Other flags, for the reviewer: `remote_fetch` (fetches a URL at run time, which pinning cannot cover),
`runtime_package` (an MCP or LSP server launched through `npx`, `uvx`, `docker` and the like),
`install_instruction`, `media_file`, `submodule`, `licence_none`, `licence_unclear`, `licence_proprietary`,
`licence_conflict`, `licence_copyleft`, `licence_not_allowlisted`, `licence_text_missing`.

## What build guarantees, and what the device still checks

Every shipped entry was accepted by a named maintainer at `source.reviewed_sha`, and nothing in it changed after that
review. Entries that run code come only from `anthropic` or `service_own` publishers. Every entry is in a high-gain
category, has an install path, and has at least one `commands`, `hosts` or `files` signal.

On the device, Parkho still:

- recomputes `content_hash` over `files/<folder>` (and each file's `sha256` for a downloaded catalog) before copying,
  and refuses on any mismatch;
- for a plugin, compares against Claude Code's own marketplace data: when the plugin's files live in another
  repository, the marketplace entry's `source.sha` must equal `reviewed_sha`; when they live in the marketplace's own
  repository (`source.repo` equals `install.marketplace_add`), that repository's commit moves with every unrelated
  change, so compare `content_hash` with the plugin folder in Claude Code's marketplace copy instead. Either way, a
  difference means "changed since review" and the entry is held.
