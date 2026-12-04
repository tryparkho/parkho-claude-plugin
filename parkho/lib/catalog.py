"""The public skills Parkho can suggest, and how one is matched to a need.

The catalog is a reviewed list shipped inside each release (parkho/catalog/catalog.json): Anthropic's own skills and
plugins, and each service's own official ones (D3, D7). With internet access on (/parkho:settings), a newer copy
that catalog_update.py downloaded and verified is used instead (D2). Claude Code's bundled skills and agents are
added here too: they cover some needs, and you always have them.

A need starts a suggestion (D4); the profile only filters. This module says which entries a run's work matches,
whether you have an entry (or something of your own that covers the same service), whether you used it, and
whether your skill listing has room for one more description (D10). It never reads the network.
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
from pathlib import Path

import claude_setup
from extract import server_name
from work_profile import normalise_skill

HERE = Path(__file__).resolve().parent
SHIPPED = (HERE.parent / "catalog" / "catalog.json",                         # in the plugin: parkho/lib -> parkho/catalog
           HERE.parents[1] / "plugin" / "parkho" / "catalog" / "catalog.json")  # in the prototype folder
# Claude Code fits skill descriptions into a listing of 1% of the context window and drops the least-used ones
# first (code.claude.com/docs/en/skills). The unit is not documented: 1% of a 200K-token window is about 2K tokens,
# about 8,000 characters. A rough estimate, used only to decide when to suggest a name-only listing.
LISTING_BUDGET_CHARS = 8000
CHARS_PER_FRACTION = 800_000  # skillListingBudgetFraction × 200K tokens × 4 characters
TIGHT_SHARE = 0.9
MANAGED_SETTINGS = (Path("/Library/Application Support/ClaudeCode/managed-settings.json"),
                    Path("/etc/claude-code/managed-settings.json"))
ACCEPTED = {"accepted"}  # the only verdict the catalog tool ships (plugin/catalog-tools)
RUNS_CODE_FROM = {"anthropic", "service_own"}  # D7: code that runs comes only from Anthropic or the service itself
PUBLISHERS = {"anthropic": "Anthropic", "service_own": "the service's own",
              "anthropic_listed": "listed in Anthropic's marketplace"}

# Claude Code's own: no install, no download. Hosts are the documentation and API hosts each one covers.
BUNDLED = [
    {"id": "bundled:claude-api", "kind": "skill", "name": "claude-api", "publisher_class": "anthropic",
     "service": "claude-api", "class": "text_only", "kind_of_help": "capability",
     "description": "Claude Code's built-in reference for the Claude API and Anthropic SDKs.",
     "signals": {"hosts": ["platform.claude.com", "docs.anthropic.com", "docs.claude.com", "api.anthropic.com",
                           "console.anthropic.com", "platform.anthropic.com"],
                 "manifest_deps": ["npm:@anthropic-ai/sdk", "pypi:anthropic", "go:github.com/anthropics/anthropic-sdk-go"]},
     "use_when": ["writing or debugging code that calls the Claude API or an Anthropic SDK"],
     "install": {"bundled": True}},
    {"id": "bundled:claude-code-guide", "kind": "agent", "name": "claude-code-guide", "publisher_class": "anthropic",
     "service": "claude-code", "class": "text_only", "kind_of_help": "capability",
     "description": "Claude Code's built-in subagent that answers questions about Claude Code from its docs.",
     "signals": {"hosts": ["code.claude.com", "docs.claude.com/en/docs/claude-code"]},
     "use_when": ["questions about Claude Code itself: settings, hooks, skills, plugins, MCP servers, slash commands"],
     "install": {"bundled": True}},
]


# ---------------------------------------------------------------- loading


def catalog_dir() -> Path | None:
    """Where a downloaded catalog lives: the plugin's data folder ($PSL_CATALOG_DIR in tests)."""
    if os.environ.get("PSL_CATALOG_DIR"):
        return Path(os.environ["PSL_CATALOG_DIR"])
    if os.environ.get("CLAUDE_PLUGIN_DATA"):
        return Path(os.environ["CLAUDE_PLUGIN_DATA"]) / "catalog"
    return None


def shipped_path() -> Path | None:
    if os.environ.get("PSL_CATALOG"):
        return Path(os.environ["PSL_CATALOG"])
    return next((p for p in SHIPPED if p.is_file()), None)


def paths() -> list[Path]:
    """The catalog files whose change should rebuild the rows (ingest's setup fingerprint)."""
    d = catalog_dir()
    return [p for p in (shipped_path(), d / "catalog.json" if d else None) if p]


def _read(path: Path | None) -> dict:
    data = claude_setup.read_json(path) if path else {}
    return data if isinstance(data.get("entries"), list) else {}


def internet_on(conn) -> bool:
    if conn is None:
        return False
    try:
        row = conn.execute("SELECT value FROM setting WHERE key = 'internet'").fetchone()
    except Exception:  # an older store without the table
        return False
    return bool(row) and row[0] == "on"


def usable(entry: dict) -> bool:
    """A reviewed entry from a publisher it may come from. Claude Code's bundled entries need no review."""
    if not isinstance(entry, dict) or not entry.get("id") or entry.get("kind") not in ("skill", "plugin", "mcp_server", "agent"):
        return False
    if (entry.get("install") or {}).get("bundled"):
        return True
    if entry.get("publisher_class") not in PUBLISHERS:
        return False
    if entry.get("class") != "text_only" and entry.get("publisher_class") not in RUNS_CODE_FROM:
        return False
    return str((entry.get("review") or {}).get("verdict", "")).lower() in ACCEPTED


def publisher(entry: dict) -> str:
    """Who an entry comes from, in words: "Anthropic", "the service's own", "listed in Anthropic's marketplace"."""
    return PUBLISHERS.get(entry.get("publisher_class"), "unknown")


def load(conn=None) -> list[dict]:
    """The reviewed entries, then Claude Code's bundled ones. The downloaded copy is used only with internet access
    on, and only when it is newer than the one shipped in this release. Each entry carries `_dir`, the folder its
    catalog file is in, where its shipped files are."""
    path = shipped_path()
    data = _read(path)
    d = catalog_dir()
    if d and internet_on(conn):
        newer = _read(d / "catalog.json")
        if newer and str(newer.get("generated_at", "")) > str(data.get("generated_at", "")):
            data, path = newer, d / "catalog.json"
    return [dict(e, _dir=str(path.parent)) for e in data.get("entries", []) if usable(e)] + BUNDLED


def files_dir(entry: dict) -> Path | None:
    """The folder of an entry's shipped files (its SKILL.md and licence), or None. Never outside the catalog's folder."""
    copy = (entry.get("install") or {}).get("copy_path")
    if not copy or not entry.get("_dir"):
        return None
    base = Path(entry["_dir"]).resolve()
    folder = (base / str(copy)).resolve()
    return folder if base in folder.parents and folder.is_dir() else None


def by_id(entries: list[dict]) -> dict[str, dict]:
    return {e["id"]: e for e in entries}


# ---------------------------------------------------------------- matching a run's work


def host_matches(host: str, pattern: str) -> bool:
    pattern = pattern.lower().split("/", 1)[0]  # docs.claude.com/en/docs/claude-code: the host is what is stored
    return host == pattern or host.endswith("." + pattern) or fnmatch.fnmatch(host, pattern)


def dep_matches(dep: str, wanted) -> bool:
    """dep is "ecosystem:package"; wanted holds "ecosystem:package" or a bare package name."""
    dep = dep.lower()
    eco, _, pkg = dep.partition(":")
    for w in wanted or []:
        w = str(w).lower()
        if w == dep or (":" not in w and w == pkg):
            return True
    return False


def matches(entry: dict, sig: dict[str, dict[str, bool]], paths: set[str]) -> dict[str, list[str]]:
    """What in a run's work matched an entry's signals: commands it ran, hosts it reached, files it touched, and the
    repository's packages. Only the first three show the work was done; packages only rank."""
    s = entry.get("signals") or {}
    got = {
        "commands": sorted({str(c).lower() for c in s.get("commands") or []} & set(sig.get("program", {}))),
        "hosts": sorted({h for h in sig.get("host", {}) for p in s.get("hosts") or [] if host_matches(h, str(p))}),
        "files": sorted({Path(p).name for p in paths for pat in s.get("files") or []
                         if fnmatch.fnmatch(Path(p).name, pat) or fnmatch.fnmatch(p, pat)})[:5],
        "packages": sorted(d for d in sig.get("package", {}) if dep_matches(d, s.get("manifest_deps"))),
    }
    return {k: v for k, v in got.items() if v}


def is_use(m: dict) -> bool:
    return bool(m.get("commands") or m.get("hosts") or m.get("files"))


# ---------------------------------------------------------------- what you have


def _live(items: list[dict]) -> list[dict]:
    return [i for i in items if not i.get("removed_at") and i.get("enabled", 1)]


def plugin_of(entry: dict) -> str | None:
    p = (entry.get("install") or {}).get("plugin")
    return str(p) if p else None


def have(entry: dict, items: list[dict], locks: dict[str, str]) -> dict | None:
    """The installed item that is this entry, or None. Bundled entries are always there; a copy Parkho made counts
    while its folder is there (locks: entry id -> folder)."""
    if (entry.get("install") or {}).get("bundled"):
        return {"name": entry["name"], "kind": "agent" if entry.get("kind") == "agent" else "skill",
                "source": "bundled with Claude Code"}
    if entry["id"] in locks and Path(locks[entry["id"]]).is_dir():
        return {"name": entry["name"], "kind": "skill", "source": "user (copied by Parkho)", "path": locks[entry["id"]]}
    live = _live(items)
    if entry["kind"] == "plugin":
        want = (plugin_of(entry) or entry["name"]).lower()
        for i in live:
            if i["kind"] == "plugin" and (i["name"].lower() == want or i["name"].lower().split("@")[0] == want.split("@")[0]):
                return i
    elif entry["kind"] == "skill":
        for i in live:
            if i["kind"] == "skill" and normalise_skill(i["name"]) == normalise_skill(entry["name"]):
                return i
    elif entry["kind"] == "mcp_server":
        for i in live:
            if i["kind"] == "mcp_server" and _serves(i["name"], entry.get("service") or entry["name"]):
                return i
    return None


GENERIC_WORDS = frozenset({"mcp", "server", "servers", "remote", "official", "local", "api", "app", "the", "claude",
                           "ai", "plugin", "connector", "tools", "skill", "skills", "helper", "helpers", "docs", "cli"})


def _serves(name: str, service: str) -> bool:
    """Whether a name is for the service: every word of the service's name is in it (stripe-webhooks is for stripe)."""
    words = set(re.findall(r"[a-z0-9]+", str(name).lower()))
    parts = set(re.findall(r"[a-z0-9]+", str(service).lower())) - {"mcp", "server", "official", "the"}
    return bool(parts - GENERIC_WORDS) and parts <= words


def own_covers(service: str, items: list[dict]) -> list[dict]:
    """Your own skills, agents and MCP servers named for the service (a skill called stripe-webhooks covers stripe).
    Not for Claude Code's own services, which its bundled skill and agent cover: a skill named for Claude Code is
    usually about something else."""
    if service in {e["service"] for e in BUNDLED}:
        return []
    return [i for i in _live(items) if i["kind"] in ("skill", "agent", "mcp_server") and _serves(i["name"], service)]


def used(item: dict, sig: dict[str, dict[str, bool]], items: list[dict]) -> bool:
    """Whether a run used an item you have: loaded the skill, started the agent, called the server, or used any
    skill or server of the plugin."""
    name = str(item["name"])
    if item["kind"] == "skill":
        return normalise_skill(name) in sig.get("skill", {})
    if item["kind"] == "agent":
        return name.lower() in sig.get("agent", {})
    if item["kind"] == "mcp_server":
        return server_name(name) in sig.get("mcp_server", {})
    if item["kind"] == "plugin":
        base = name.split("@")[0]
        skills = {normalise_skill(i["name"]) for i in items if i["kind"] == "skill" and i["source"] == f"plugin {name}"}
        servers = set(sig.get("mcp_server", {}))
        return bool(skills & set(sig.get("skill", {}))) or any(s.startswith(f"plugin_{base}_") for s in servers)
    return False


# ---------------------------------------------------------------- room in the listing, and your organization's rules


def listing_budget() -> int:
    """Characters your skill listing holds: your settings' SLASH_COMMAND_TOOL_CHAR_BUDGET or skillListingBudgetFraction
    if set, else the rough default."""
    settings = claude_setup.read_json(claude_setup.home() / ".claude" / "settings.json")
    env = settings.get("env") if isinstance(settings.get("env"), dict) else {}
    for value in (os.environ.get("SLASH_COMMAND_TOOL_CHAR_BUDGET"), env.get("SLASH_COMMAND_TOOL_CHAR_BUDGET")):
        if str(value or "").isdigit():
            return int(value)
    fraction = settings.get("skillListingBudgetFraction")
    if isinstance(fraction, (int, float)) and 0 < fraction < 1:
        return int(fraction * CHARS_PER_FRACTION)
    return LISTING_BUDGET_CHARS


def listing_chars(items: list[dict]) -> int:
    return sum(int(i.get("listing_chars") or 0) for i in _live(items) if i["kind"] == "skill")


def room(entry: dict, used_chars: int, budget: int) -> str:
    """ok, or tight: adding this entry's description would fill your skill listing, so Claude Code would start
    dropping descriptions (the least-used first, which a new skill is)."""
    if entry["kind"] not in ("skill", "plugin"):
        return "ok"
    need = int(entry.get("description_chars") or len(str(entry.get("description") or ""))) + len(str(entry["name"]))
    return "tight" if used_chars + need > TIGHT_SHARE * budget else "ok"


def policy() -> dict:
    """Your organization's managed settings, if any (they win over yours)."""
    merged: dict = {}
    for p in MANAGED_SETTINGS:
        merged.update(claude_setup.read_json(p))
    return merged


def _repo_of(marketplace: str | None) -> str:
    m = re.search(r"(?:github\.com[/:])?([\w.-]+/[\w.-]+?)(?:\.git)?$", str(marketplace or ""))
    return m.group(1).lower() if m else ""


def _listed(repo: str, allow) -> bool:
    for a in allow if isinstance(allow, list) else []:
        r = str(a.get("repo") or a.get("url") or "") if isinstance(a, dict) else str(a)
        r = _repo_of(r) or r.lower()
        if r and (r == repo or (r.endswith("/*") and repo.startswith(r[:-1]))):
            return True
    return False


def blocked(entry: dict, pol: dict) -> bool:
    """Whether your organization's rules forbid what installing this entry would take: a skill copied into your
    skills folder under strictPluginOnlyCustomization, or a plugin from a marketplace not on its allowlist."""
    install = entry.get("install") or {}
    if install.get("bundled"):
        return False
    if pol.get("strictPluginOnlyCustomization") and not install.get("plugin"):
        return True
    if install.get("plugin"):
        repo = _repo_of(install.get("marketplace_add"))
        allow = pol.get("strictKnownMarketplaces", pol.get("allowedMarketplaces"))
        if allow is not None and not _listed(repo, allow):
            return True
        if _listed(repo, pol.get("blockedMarketplaces")):
            return True
        if (pol.get("enabledPlugins") or {}).get(plugin_of(entry)) is False:
            return True
    return False


def hash_files(files: dict) -> str:
    """The content_hash of an entry's files ({POSIX relative path: bytes}): sha256 over each path, NUL, its bytes, NUL,
    with paths in folder-by-folder order (rel.split("/")), the order the catalog tool (plugin/catalog-tools) uses.
    The one hash for the shipped copy, the downloaded copy and your copy."""
    import hashlib
    h = hashlib.sha256()
    for rel in sorted(files, key=lambda r: r.split("/")):
        h.update(rel.encode() + b"\0" + files[rel] + b"\0")
    return h.hexdigest()


def content_hash(folder: Path) -> str:
    """hash_files over every file in a folder."""
    return hash_files({p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()})


def label(entry: dict) -> str:
    """How a row names an entry: "stripe (plugin)"."""
    kind = {"skill": "skill", "plugin": "plugin", "mcp_server": "MCP server", "agent": "agent"}.get(entry.get("kind"), "")
    return f"{entry['name']} ({kind})" if kind else entry["name"]


def dumps(value) -> str:
    return json.dumps(value, sort_keys=True)
