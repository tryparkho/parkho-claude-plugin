"""Reading the user's Claude Code setup from its files: skills, plugins, agents and commands.

Shared by the MCP server's setup tools and by the rollup (the installed record), so neither imports the other.
Reads only; never returns environment values, tokens or settings values beyond the keys asked for.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

SKIP_DIRS = {"node_modules", ".git", "worktrees", "dist", "target", ".venv", "venv", "__pycache__", "build"}


def home() -> Path:
    return Path(os.environ.get("PSL_HOME") or Path.home())


def read_json(path: Path, errors: bool = False) -> dict:
    """A JSON object from a file; {} when it is missing or broken, or {"_error": why} when errors is set (a setup
    tool shows the user why a file was skipped)."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        return {"_error": f"{type(e).__name__}: {e}"} if errors else {}
    return data if isinstance(data, dict) else {}


def utc(value) -> str | None:
    """An ISO time from Claude Code's files ("2026-11-18T03:15:45.470Z") as UTC to the second, the form the store
    compares with run times; None when it is missing or not a time."""
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat(timespec="seconds")


def walk_files(root: Path, filename: str, depth: int = 4):
    """Files named `filename` under root, skipping dependency and build folders."""
    if not root.is_dir():
        return
    base = len(root.parts)
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x not in SKIP_DIRS and not x.startswith(".") or x == ".claude"]
        if len(Path(d).parts) - base >= depth:
            dirs[:] = []
        if filename in files:
            yield Path(d) / filename


def frontmatter(path: Path) -> dict:
    """name and description from a markdown file's front matter (folded descriptions joined)."""
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return {}
    m = re.match(r"(?s)^---\n(.*?)\n---", text)
    meta: dict = {}
    if not m:
        return meta
    key = None
    for line in m.group(1).splitlines():
        kv = re.match(r"^([A-Za-z_-]+):\s*(.*)$", line)
        if kv:
            key, value = kv.group(1), kv.group(2).strip()
            meta[key] = "" if value in (">", "|", ">-", "|-") else value.strip("'\"")
        elif key and line.startswith((" ", "\t")):
            meta[key] = (meta[key] + " " + line.strip()).strip()
    return meta


def enabled_plugins(repos: list[Path] = ()) -> set[str]:
    """Plugins switched on in your settings or a project's ("name@marketplace")."""
    files = [home() / ".claude" / "settings.json", home() / ".claude" / "settings.local.json"]
    for repo in repos:
        files += [repo / ".claude" / "settings.json", repo / ".claude" / "settings.local.json"]
    return {p for f in files for p, on in (read_json(f).get("enabledPlugins") or {}).items() if on}


def skill_overrides(repos: list[Path] = ()) -> dict[str, str]:
    """skillOverrides from your settings and your projects': {skill name: on | name-only | user-invocable-only | off}."""
    files = [home() / ".claude" / "settings.json", home() / ".claude" / "settings.local.json"]
    for repo in repos:
        files += [repo / ".claude" / "settings.json", repo / ".claude" / "settings.local.json"]
    out: dict[str, str] = {}
    for f in files:
        block = read_json(f).get("skillOverrides")
        out.update({str(k): str(v) for k, v in block.items()} if isinstance(block, dict) else {})
    return out


def installed_plugins() -> list[dict]:
    """Plugins Claude Code installed (installed_plugins.json) and those synced from claude.ai, newest entry each."""
    base = home() / ".claude" / "plugins"
    found = []
    for name, entries in (read_json(base / "installed_plugins.json").get("plugins") or {}).items():
        e = entries[-1] if isinstance(entries, list) and entries and isinstance(entries[-1], dict) else {}
        dates = [utc(x.get("installedAt")) for x in entries if isinstance(x, dict)] if isinstance(entries, list) else []
        found.append({"name": name, "source": "plugin", "scope": e.get("scope") or "user",
                      "path": e.get("installPath"), "version": e.get("version"), "sha": e.get("gitCommitSha"),
                      "installed_at": min(filter(None, dates), default=None)})
    for manifest in sorted((base / "synced").glob("*/manifest.json")):
        for p in read_json(manifest).get("plugins") or []:
            if isinstance(p, dict) and p.get("name"):
                folder = manifest.parent / p["name"]
                found.append({"name": f"{p['name']}@{p.get('marketplaceName') or 'claude.ai'}", "source": "synced plugin",
                              "scope": "user", "path": str(folder) if folder.is_dir() else None,
                              "version": p.get("version"), "sha": None})
    return found


def skill_files(repos: list[Path] = ()) -> list[tuple[str, Path]]:
    """(source, SKILL.md path) for your skills, skills synced from claude.ai, your projects' skills and plugin skills
    (the newest version of each)."""
    user = home() / ".claude" / "skills"
    found: list[tuple[str, Path]] = [
        ("synced from claude.ai" if "synced" in f.relative_to(user).parts[:1] else "user", f)
        for f in walk_files(user, "SKILL.md", 4)]  # skills/synced/<bucket>/<skill>/SKILL.md is within depth 4
    for repo in repos:
        found += [(f"project {repo.name}", f) for f in walk_files(repo / ".claude" / "skills", "SKILL.md", 3)]
    enabled = enabled_plugins(repos)
    cache = home() / ".claude" / "plugins" / "cache"
    latest: dict[tuple, tuple[str, Path]] = {}
    for f in sorted(walk_files(cache, "SKILL.md", 8)):
        parts = f.relative_to(cache).parts  # marketplace/plugin/version/...
        if len(parts) < 4:
            continue
        plugin = f"{parts[1]}@{parts[0]}"
        source = f"plugin {plugin}" + ("" if plugin in enabled else " (not enabled)")
        latest[(plugin, "/".join(parts[3:]))] = (source, f)  # sorted paths: the last version wins
    for p in installed_plugins():
        if p["source"] == "synced plugin" and p["path"]:
            found += [(f"plugin {p['name']} (synced)", f) for f in walk_files(Path(p["path"]), "SKILL.md", 5)]
    return found + list(latest.values())


def markdown_items(kind: str, repos: list[Path] = ()) -> list[tuple[str, Path]]:
    """(source, file) for your custom agents or commands ("agents" or "commands")."""
    dirs = [("user", home() / ".claude" / kind)] + [(f"project {r.name}", r / ".claude" / kind) for r in repos]
    return [(source, f) for source, d in dirs if d.is_dir() for f in sorted(d.glob("*.md"))]


def claude_md_files(repo: Path | None = None, nested: bool = True) -> list[Path]:
    """Instruction files Claude Code loads: your global CLAUDE.md, or a repository's CLAUDE.md, AGENTS.md,
    CLAUDE.local.md, .claude/CLAUDE.md and (nested) CLAUDE.md files in its folders. Those that exist, each once."""
    if repo is None:
        files = [home() / ".claude" / "CLAUDE.md"]
    else:
        files = [repo / "CLAUDE.md", repo / "AGENTS.md", repo / "CLAUDE.local.md", repo / ".claude" / "CLAUDE.md"]
        if nested:
            files += [f for f in walk_files(repo, "CLAUDE.md") if f.parent != repo]
    return [f for f in dict.fromkeys(files) if f.is_file()]


def settings_files(repo: Path | None = None) -> list[Path]:
    """Your settings files, or a repository's (settings.json and settings.local.json), whether they exist or not."""
    base = home() / ".claude" if repo is None else repo / ".claude"
    return [base / "settings.json", base / "settings.local.json"]


def fingerprint(extra: list[Path] = (), repos: list[Path] = ()) -> str:
    """When the setup files that decide what is installed last changed: plugins, settings, your skills, agents and
    commands, synced items, your CLAUDE.md, each repository's top-level CLAUDE.md files and settings files, and any
    extra files (the catalog). Not ~/.claude.json: Claude Code rewrites it every session, and the MCP servers in it
    are read again whenever a transcript changes anyway. Nested CLAUDE.md files are left out (a walk on every
    digest): an edit to one alone is picked up at the next rollup."""
    c = home() / ".claude"
    project = [f for r in repos for f in (r / "CLAUDE.md", r / "AGENTS.md", r / "CLAUDE.local.md",
                                          r / ".claude" / "CLAUDE.md", *settings_files(r))]
    paths = [c / "plugins" / "installed_plugins.json", c / "settings.json", c / "settings.local.json",
             c / "CLAUDE.md", c / "skills", c / "agents", c / "commands",
             *sorted((c / "plugins" / "synced").glob("*/manifest.json")),
             *walk_files(c / "skills", "SKILL.md", 4), *project, *extra]
    out = []
    for p in paths:
        try:
            st = p.stat()
            out.append(f"{p}:{st.st_mtime_ns}:{st.st_size}")
        except OSError:
            out.append(f"{p}:-")
    return "|".join(out)
