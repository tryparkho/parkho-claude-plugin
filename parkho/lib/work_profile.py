"""What your setup has and what your work is about, so public skills are matched to real needs (part of L5).

  installed_snapshot  what is installed now: skills, plugins, MCP servers, agents and commands from Claude Code's
                      files, plus Claude Code's bundled skills and agents seen in your transcripts. Kept in
                      `installed`, so something you removed is noticed.
  manifest_deps       package names from the manifests in a repository (names only: no versions or scripts)
  lockfiles           which package manager's lockfiles are at a repository's top (#9's manager_switch rows)
  run_signals         per run: the programs, hosts, languages, packages, MCP servers and skills it used
  profile_rows        those counted over your runs: the `profile` table

A profile only filters suggestions; a need (an opportunity row) starts them. Names only leave the files read here.
Standard library only.
"""
from __future__ import annotations

import json
import os
import re
from collections import defaultdict
from pathlib import Path

import claude_setup
from extract import SHELL_WORDS, server_of_tool

# Claude Code's own commands. They change settings or the screen and send no prompt, so a run they open is not
# a skill's run. Commands that are prompts (/init, /review, /security-review) are left out: they act like skills.
BUILTIN_COMMANDS = frozenset({
    "add-dir", "agents", "branch", "btw", "bug", "clear", "color", "compact", "config", "context", "copy", "cost",
    "desktop", "doctor", "effort", "exit", "export", "extra-usage", "fast", "feedback", "fork", "help", "hooks", "ide",
    "insights", "install-github-app", "keybindings", "login", "logout", "mcp", "memory", "mobile", "model",
    "output-style", "permissions", "plan", "plugin", "plugins", "privacy-settings", "quit", "release-notes",
    "reload-plugins", "remote-control", "rename", "resume", "rewind", "sandbox", "skills", "stats", "status",
    "statusline", "tasks", "terminal-setup", "theme", "todos", "upgrade", "usage", "vim", "voice",
})
# Skills and agents that come with Claude Code itself, so no file shows them; recorded once a transcript does.
BUNDLED_SKILLS = frozenset({"claude-api", "update-config", "keybindings-help", "simplify", "loop", "schedule",
                            "fewer-permission-prompts", "code-review", "security-review", "init", "review"})
BUNDLED_AGENTS = frozenset({"claude-code-guide", "general-purpose", "explore", "plan", "statusline-setup",
                            "output-style-setup"})

LANGUAGES = {
    ".py": "python", ".ts": "typescript", ".tsx": "typescript", ".mts": "typescript", ".cts": "typescript",
    ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript", ".cjs": "javascript", ".swift": "swift",
    ".rs": "rust", ".go": "go", ".rb": "ruby", ".java": "java", ".kt": "kotlin", ".kts": "kotlin", ".cs": "csharp",
    ".c": "c", ".h": "c", ".cc": "c++", ".cpp": "c++", ".hpp": "c++", ".m": "objective-c", ".mm": "objective-c",
    ".php": "php", ".sql": "sql", ".tf": "terraform", ".sh": "shell", ".bash": "shell", ".zsh": "shell",
    ".dart": "dart", ".scala": "scala", ".ex": "elixir", ".exs": "elixir", ".lua": "lua", ".r": "r",
    ".vue": "vue", ".svelte": "svelte", ".ipynb": "python", ".prisma": "prisma", ".graphql": "graphql",
}
LANGUAGE_FILES = {"dockerfile": "docker", "containerfile": "docker"}
# Commands that run another program: the program is the word after them (npx vitest -> vitest).
RUNNERS = frozenset({"npx", "bunx", "pnpx", "uvx", "sudo", "env", "xargs", "nice", "timeout", "caffeinate"})
RUNNER_SUBS = {"pnpm": {"dlx", "exec"}, "yarn": {"dlx", "exec"}, "npm": {"exec"}, "uv": {"run", "tool"},
               "poetry": {"run"}, "pipx": {"run"}, "bundle": {"exec"}, "python": {"-m"}, "python3": {"-m"},
               "bun": {"x"}, "dotnet": {"tool"}}
SEGMENT = re.compile(r"\s*(?:&&|\|\||;|\||\n)\s*")
PLACEHOLDER = re.compile(r"^<[a-z]+(?::[^>]*)?>$")
PROGRAM = re.compile(r"^[a-z0-9][a-z0-9._+@-]*$")
ASSIGNMENT = re.compile(r"^[a-z_][a-z0-9_]*=\S*$")
PRIVATE_SUFFIXES = (".local", ".internal", ".lan", ".corp", ".home", ".test", ".localhost", ".invalid", ".example")
MAX_REPOS = 300  # repositories whose manifests are read, newest first


# ---------------------------------------------------------------- skill names


def normalise_skill(name: str | None) -> str | None:
    """One name for a skill however it was called (/plugin:x, plugin:x, x), or None for Claude Code's own
    commands (/plugin, /model), which are not skills."""
    n = str(name or "").strip().lstrip("/").lower()
    if not n or (":" not in n and n in BUILTIN_COMMANDS):
        return None
    return n.rsplit(":", 1)[-1] or None


def is_builtin(name: str | None) -> bool:
    return bool(name) and normalise_skill(name) is None


# ---------------------------------------------------------------- programs in a command


def programs(template: str) -> list[str]:
    """Every program a command template runs, in order: `cd <path> && npx vitest run | tee x` -> [vitest, tee].
    Works on the stored templates (extract.normalize_command), which keep program names and drop values."""
    found: list[str] = []
    for seg in SEGMENT.split(template or ""):
        toks = [t.strip("'\"()") for t in seg.split()]
        toks = [t for t in toks if t and not ASSIGNMENT.match(t)]
        while toks and (toks[0] in SHELL_WORDS or re.fullmatch(r"[\w.-]+\(\)\{?", toks[0])):
            toks = toks[1:]
        while toks and toks[0] in ("if", "while", "until", "!", "elif"):
            toks = toks[1:]  # the test a condition runs is a program: `if grep -q x f` runs grep
        if not toks or toks[0] in ("cd", "export", "set", "source", ".", "unset", "for", "case", "select", "[", "[[",
                                   "test", "local", "declare", "return", "exit", "break", "continue", "true", "false") \
                or toks[0].startswith("#"):
            continue
        i = 0
        while i < len(toks):
            prog = Path(toks[i]).name
            if prog in RUNNERS:
                i += 1
            elif prog in RUNNER_SUBS and i + 1 < len(toks) and toks[i + 1] in RUNNER_SUBS[prog]:
                i += 2
            else:
                break
            while i < len(toks) and toks[i].startswith("-"):
                i += 1  # the runner's own options: npx --yes vitest
        if i < len(toks):
            prog = Path(toks[i]).name
            if PROGRAM.match(prog) and not PLACEHOLDER.match(prog) and prog not in found:
                found.append(prog)
    return found


def public_host(host: str) -> bool:
    h = host.lower()
    return "." in h and not re.fullmatch(r"[\d.]+|\[?[0-9a-f:]+\]?", h) and not h.endswith(PRIVATE_SUFFIXES)


# ---------------------------------------------------------------- manifests


def _strip_comment(line: str) -> str:
    quote = None
    for i, ch in enumerate(line):
        if ch in "\"'" and (quote is None or quote == ch):
            quote = None if quote else ch
        elif ch == "#" and quote is None:
            return line[:i]
    return line


def toml_tables(text: str) -> dict[str, dict[str, str]]:
    """{table: {key: raw value}} from a TOML file's tables, multi-line arrays joined. A small subset of TOML, enough
    to read dependency names (Python 3.9 has no tomllib)."""
    tables: dict[str, dict[str, str]] = {"": {}}
    table, key, buf, depth = "", None, "", 0
    for raw in text.splitlines():
        line = _strip_comment(raw).strip()
        if depth > 0:
            buf += " " + line
            depth += line.count("[") - line.count("]")
            if depth <= 0:
                tables[table][key] = buf
            continue
        if not line:
            continue
        m = re.match(r"^\[\[?\s*(.+?)\s*\]\]?$", line)
        if m:
            table = re.sub(r"\s*\.\s*", ".", m.group(1).replace('"', "").replace("'", ""))
            tables.setdefault(table, {})
            continue
        m = re.match(r"^(\"[^\"]+\"|'[^']+'|[\w.-]+)\s*=\s*(.*)$", line)
        if m:
            key, value = m.group(1).strip("\"'"), m.group(2)
            depth = value.count("[") - value.count("]") if value.startswith("[") else 0
            if depth > 0:
                buf = value
            else:
                tables[table][key] = value
    return tables


def _strings(value: str) -> list[str]:
    return [a or b for a, b in re.findall(r"\"([^\"]*)\"|'([^']*)'", value or "")]


def _pep508(spec: str) -> str | None:
    m = re.match(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)", spec)
    return m.group(1).lower().replace("_", "-") if m else None


def _cargo(text: str) -> set[str]:
    names = set()
    for table, keys in toml_tables(text).items():
        parts = table.split(".")
        if parts[-1].endswith("dependencies"):  # [dependencies], [dev-dependencies], [target.x.dependencies]
            names |= {k.split(".")[0] for k in keys}  # serde.workspace = true names serde
        elif len(parts) >= 2 and parts[-2].endswith("dependencies"):
            names.add(parts[-1])  # [dependencies.serde]
    return names


def _pyproject(text: str) -> set[str]:
    t = toml_tables(text)
    specs = _strings(t.get("project", {}).get("dependencies", ""))
    for group in ("project.optional-dependencies", "dependency-groups"):
        for value in t.get(group, {}).values():
            specs += _strings(value)
    names = {_pep508(s) for s in specs}
    for table, keys in t.items():
        if table.startswith("tool.poetry") and table.endswith("dependencies"):
            names |= {k.lower() for k in keys if k.lower() != "python"}
    return {n for n in names if n}


def _requirements(text: str) -> set[str]:
    return {n for line in text.splitlines() if not line.strip().startswith(("-", "#"))
            for n in [_pep508(_strip_comment(line))] if n}


def _package_json(text: str) -> set[str]:
    try:
        data = json.loads(text)
    except ValueError:
        return set()
    if not isinstance(data, dict):
        return set()
    return {k for field in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies")
            for k in (data.get(field) or {} if isinstance(data.get(field), dict) else {})}


def _go_mod(text: str) -> set[str]:
    names, block = set(), False
    for line in text.splitlines():
        line = line.split("//", 1)[0].strip()
        if line.startswith("require ("):
            block = True
        elif block and line == ")":
            block = False
        elif block and line:
            names.add(line.split()[0])
        elif line.startswith("require "):
            names.add(line.split()[1])
    return names


def _package_swift(text: str) -> set[str]:
    """Packages a Package.swift depends on, by their repository: github.com/stripe/stripe-ios."""
    names = set()
    for url in re.findall(r"\.package\s*\([^)]*?url:\s*\"([^\"]+)\"", text, re.S):
        names.add(re.sub(r"^(?:https?://|git@)|\.git$", "", url).replace(":", "/").lower())
    for name in re.findall(r"\.package\s*\(\s*name:\s*\"([^\"]+)\"", text):
        names.add(name.lower())
    return names


PARSERS = {"package.json": ("npm", _package_json), "Cargo.toml": ("cargo", _cargo),
           "pyproject.toml": ("pypi", _pyproject), "requirements.txt": ("pypi", _requirements),
           "go.mod": ("go", _go_mod), "Package.swift": ("swift", _package_swift)}


def manifest_deps(repo: str | Path, depth: int = 3) -> set[tuple[str, str]]:
    """(ecosystem, package) for each dependency named in the repository's manifests, its own and its packages' (two
    folders down), skipping dependency, build and hidden folders."""
    found: set[tuple[str, str]] = set()
    root = Path(repo)
    if not root.is_dir():
        return found
    base = len(root.parts)
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x not in claude_setup.SKIP_DIRS and not x.startswith(".")]
        if len(Path(d).parts) - base >= depth - 1:
            dirs[:] = []
        for filename in PARSERS.keys() & set(files):
            ecosystem, parse = PARSERS[filename]
            f = Path(d) / filename
            try:
                if f.stat().st_size > 1_000_000:
                    continue
                text = f.read_text(errors="replace")
            except OSError:
                continue
            found |= {(ecosystem, n[:200]) for n in parse(text) if n}
    return found


# Which package manager a lockfile at a repository's top belongs to (#9: CLAUDE.md naming another one is stale)
LOCKFILES = {"package-lock.json": "npm", "npm-shrinkwrap.json": "npm", "pnpm-lock.yaml": "pnpm", "yarn.lock": "yarn",
             "bun.lockb": "bun", "bun.lock": "bun", "uv.lock": "uv", "poetry.lock": "poetry", "Pipfile.lock": "pipenv"}


def lockfiles(repo: str | Path) -> dict[str, str]:
    """{lockfile name: its package manager} for the lockfiles at the top of a repository."""
    root = Path(repo)
    return {name: manager for name, manager in LOCKFILES.items() if (root / name).is_file()}


def lockfile_added(repo: str | Path, name: str) -> str | None:
    """When git first saw a lockfile (its committer date, UTC ISO), or None: not committed, or no git."""
    import subprocess
    try:
        out = subprocess.run(["git", "-C", str(repo), "log", "--diff-filter=A", "--format=%cI", "--", name],
                             capture_output=True, text=True, timeout=2).stdout.split()
    except (OSError, subprocess.SubprocessError):
        return None
    return claude_setup.utc(out[-1]) if out else None


# ---------------------------------------------------------------- what is installed


def installed_now(repos: list[str], seen_skills: set[str], seen_agents: set[str]) -> list[dict]:
    """Everything your setup has now, one dict per item: name, kind, source, scope, path, version, sha, enabled."""
    import opportunities  # here: it imports rollup, which imports this module
    paths = [Path(r) for r in repos if Path(r).is_dir()]
    items: list[dict] = []

    def add(name, kind, source, scope=None, path=None, version=None, sha=None, enabled=True, listing=0,
            installed_at=None):
        items.append({"name": str(name), "kind": kind, "source": source, "scope": scope,
                      "path": str(path) if path else None, "version": version, "sha": sha, "enabled": int(enabled),
                      "listing_chars": listing, "installed_at": installed_at})

    plugins = claude_setup.installed_plugins()
    installed_at = {p["name"]: p.get("installed_at") for p in plugins}  # a plugin's skills date from the plugin
    overrides = claude_setup.skill_overrides(paths)
    for source, f in claude_setup.skill_files(paths):
        meta = claude_setup.frontmatter(f)
        name = meta.get("name") or f.parent.name
        off = source.endswith(" (not enabled)")
        how = overrides.get(name) or overrides.get(normalise_skill(name) or "")
        listed = 0 if off or how in ("off", "user-invocable-only") or meta.get("disable-model-invocation") == "true" \
            else len(name) if how == "name-only" else len(name) + len(meta.get("description", ""))
        source = source.removesuffix(" (not enabled)")
        plugin = source.removeprefix("plugin ").removesuffix(" (synced)") if source.startswith("plugin ") else None
        add(name, "skill", source, path=f.parent, enabled=not off, listing=listed,
            installed_at=installed_at.get(plugin) if plugin else None)
    enabled = claude_setup.enabled_plugins(paths)
    for p in plugins:
        add(p["name"], "plugin", p["source"], p["scope"], p["path"], p["version"], p["sha"],
            enabled=p["source"] == "synced plugin" or p["name"] in enabled, installed_at=p.get("installed_at"))
    for kind in ("agents", "commands"):
        for source, f in claude_setup.markdown_items(kind, paths):
            add(f.stem, kind[:-1], source, path=f)
    servers = {}
    cfg = claude_setup.read_json(claude_setup.home() / ".claude.json")  # read once: it can be large
    for repo in [None] + [str(p) for p in paths]:
        for s in opportunities.mcp_setup(repo, cfg):
            servers.setdefault((s["name"], s["where"]), s)
    for (name, where), s in sorted(servers.items()):
        add(name, "mcp_server", where, scope=s["transport"])
    on_disk = {i["name"].lower() for i in items if i["kind"] in ("skill", "agent")}
    for name in sorted(seen_skills & BUNDLED_SKILLS - on_disk):
        add(name, "skill", "bundled with Claude Code", listing=len(name) + 100)  # its description: about 100 chars
    for name in sorted(seen_agents & BUNDLED_AGENTS - on_disk):
        add(name, "agent", "bundled with Claude Code")
    return items


FIRST_LOOK = "setup_first_look"  # meta key: when Parkho first recorded your setup


def installed_snapshot(conn, items: list[dict], ts: str) -> list[dict]:
    """Records what is installed now in `installed` and returns the items that were there before and are gone now.
    Nothing is marked gone when Claude Code's folder cannot be read (a moved home folder is not a removal).

    first_seen is when you got an item, as far as Parkho can tell: Claude Code's install date for a plugin and its
    skills; otherwise "" (there all along) for what Parkho finds on its first look, and the time it first saw it for
    anything after. Runs before first_seen are not counted as missing the item."""
    first_look = conn.execute("SELECT 1 FROM meta WHERE key = ?", (FIRST_LOOK,)).fetchone() is None
    seen = set()
    for i in items:
        seen.add((i["kind"], i["name"], i["source"]))
        since = i.get("installed_at") or ("" if first_look else ts)
        conn.execute(
            "INSERT INTO installed (name, kind, source, scope, path, version, sha, enabled, listing_chars, first_seen, "
            "last_seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (kind, name, source) DO UPDATE SET "
            "scope = excluded.scope, path = excluded.path, version = excluded.version, sha = excluded.sha, "
            "enabled = excluded.enabled, listing_chars = excluded.listing_chars, last_seen = excluded.last_seen, "
            "removed_at = NULL" + (", first_seen = excluded.first_seen" if first_look else ""),
            (i["name"], i["kind"], i["source"], i["scope"], i["path"], i["version"], i["sha"], i["enabled"],
             i.get("listing_chars") or 0, since, ts))
    if first_look:
        conn.execute("INSERT INTO meta (key, value) VALUES (?, ?)", (FIRST_LOOK, ts))
    if not (claude_setup.home() / ".claude").is_dir():
        return []
    gone = [dict(r) for r in conn.execute("SELECT * FROM installed WHERE removed_at IS NULL")
            if (r["kind"], r["name"], r["source"]) not in seen]
    for g in gone:
        conn.execute("UPDATE installed SET removed_at = ? WHERE kind = ? AND name = ? AND source = ?",
                     (ts, g["kind"], g["name"], g["source"]))
    return gone


# ---------------------------------------------------------------- what each run used


KINDS = ("language", "program", "package", "host", "mcp_server", "skill", "agent", "help")


def run_signals(runs: list[dict], steps: dict[str, list[dict]], commands: dict[int, str],
                deps_by_repo: dict[str, set[tuple[str, str]]]) -> dict[str, dict[str, dict[str, bool]]]:
    """{run_key: {kind: {value: seen in your own session (not only a subagent)}}} for each of KINDS.
    Packages are those of the run's repository; languages come from the files its tools read and edited."""
    import opportunities
    out: dict[str, dict[str, dict[str, bool]]] = {}
    for r in runs:
        sig: dict[str, dict[str, bool]] = {k: {} for k in KINDS}

        def mark(kind: str, value: str | None, main: bool) -> None:
            if value:
                sig[kind][value] = sig[kind].get(value, False) or main

        for e in steps.get(r["run_key"], []):
            if e["kind"] != "tool_call":
                continue
            main = e["agent_id"] is None
            template = commands.get(e["command_template_id"], "") if e["command_template_id"] else ""
            for p in programs(template):
                mark("program", p, main)
            if template:
                mark("help", opportunities.help_probe(template), main)
            for h in json.loads(e["hosts"]) if e["hosts"] else []:
                if public_host(h):
                    mark("host", h.lower(), main)
            for p in (json.loads(e["paths"]) if e["paths"] else []) + (json.loads(e["arg_files"]) if e["arg_files"] else []):
                name = Path(p).name.lower()
                mark("language", LANGUAGE_FILES.get(name) or LANGUAGES.get(Path(name).suffix), main)
            mark("mcp_server", server_of_tool(e["tool"]), main)
            mark("skill", normalise_skill(e["skill"]), main)
            mark("agent", str(e["subagent_type"]).lower() if e["subagent_type"] else None, main)
        for s in json.loads(r["skills"]) if r["skills"] else []:
            mark("skill", normalise_skill(s), True)
        for ecosystem, package in deps_by_repo.get(r["repo"] or "", ()):
            mark("package", f"{ecosystem}:{package}", True)
        out[r["run_key"]] = sig
    return out


def profile_rows(runs: list[dict], signals: dict[str, dict[str, dict[str, bool]]]) -> list[dict]:
    """The `profile` table: each value with the runs, sessions, repositories and days it was seen in."""
    acc: dict[tuple[str, str], dict] = {}
    for r in runs:
        for kind, values in signals.get(r["run_key"], {}).items():
            for value, main in values.items():
                a = acc.setdefault((kind, value), {"runs": set(), "sessions": set(), "repos": set(), "days": set(),
                                                   "main": 0, "struggle": 0, "first": None, "last": None})
                a["runs"].add(r["run_key"])
                a["sessions"].add(r["session_id"])
                if r["repo"]:
                    a["repos"].add(r["repo"])
                a["days"].add(r["day"])
                a["main"] += int(main)
                a["struggle"] += int(bool(r["struggle"]))
                start, end = r["start_ts"], r["end_ts"] or r["start_ts"]
                if start and (a["first"] is None or start < a["first"]):
                    a["first"] = start
                if end and (a["last"] is None or end > a["last"]):
                    a["last"] = end
    return [{"kind": k, "value": v[:200], "runs": len(a["runs"]), "sessions": len(a["sessions"]),
             "repos": len(a["repos"]), "days": len(a["days"]), "main_runs": a["main"], "struggle_runs": a["struggle"],
             "first_ts": a["first"], "last_ts": a["last"]} for (k, v), a in sorted(acc.items())]


def repos_of(runs: list[dict]) -> list[str]:
    """Repositories in your history that still exist, the most recently worked in first, at most MAX_REPOS."""
    last: dict[str, str] = {}
    for r in runs:
        if r["repo"] and (r["start_ts"] or "") > last.get(r["repo"], ""):
            last[r["repo"]] = r["start_ts"] or ""
    ordered = sorted(last, key=lambda k: last[k], reverse=True)
    return [r for r in ordered if (Path(r) / ".git").exists()][:MAX_REPOS]
