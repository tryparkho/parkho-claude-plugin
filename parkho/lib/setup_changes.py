"""Every change to your setup, and when: the setup_change table (Eval 1).

At each rollup, what your setup has now is compared with what the last rollup saw (setup_state), and each
difference becomes one setup_change row:

  installed            a skill, plugin, MCP server, agent or command added, removed, or changed (version or sha)
  lock                 a public skill Parkho copied, or replaced with a newer reviewed copy
  CLAUDE.md files      a line added or removed (blank lines and whitespace-only edits ignored)
  settings files       a hook or a permission rule added or removed (hashes and rule text only)
  your sessions        a new main-session model, or a new Claude Code version (source "outside")
  applied fixes        decision rows: the matching change gets source parkho_fix and the opportunity key

The first look at any place (the store's first rollup, or a repository seen for the first time) is the baseline:
what is there was there all along, and gets no rows, except what has a known date (a plugin's install date, a
public skill's copy time, a fix you applied). Nothing here stores a settings value: hooks are hashed, and rule text
and CLAUDE.md lines are redacted.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import claude_setup
from extract import redact

KINDS = ("skill", "plugin", "mcp_server", "agent", "command", "claude_md_line", "hook", "permission", "model",
         "claude_code_version")
ACTIONS = ("added", "changed", "removed")
SOURCES = ("parkho_fix", "you", "outside")
GLOBAL = "global"
MARK = ""  # setup_state key that marks a place as looked at, so an empty one is not looked at "for the first time"
LINE_CHARS = 300  # a CLAUDE.md line's text kept in detail, at most
MATCH_WINDOW = timedelta(days=1)  # an applied fix matches a change within a day of it
# Where each fix type shows up as a change (apply-fix's fix types, opportunities.FIX_FOR)
FIX_KINDS = {
    "claude_md": ("claude_md_line",), "use_what_you_have": ("claude_md_line",), "script": ("claude_md_line",),
    "hook": ("hook",), "permission": ("permission",), "mcp_server": ("mcp_server",), "subagent": ("agent",),
    "skill": ("skill",), "slash_command": ("skill", "command"), "skill_edit": ("skill",),
    "public_skill": ("skill", "plugin", "mcp_server"), "archive": ("skill", "plugin", "mcp_server", "agent", "command"),
}


def h(text: str, n: int = 12) -> str:
    return hashlib.sha1(text.encode()).hexdigest()[:n]


def scope_of(root: str) -> str:
    return GLOBAL if root == GLOBAL else f"repo {Path(root).name}"


def _ts(value) -> str | None:
    return claude_setup.utc(value)


# ---------------------------------------------------------------- state


def _state(conn, kind: str, root: str) -> dict[str, str] | None:
    """What the last rollup saw of one kind in one place; None when it never looked there."""
    rows = dict(conn.execute("SELECT key, value FROM setup_state WHERE kind = ? AND root = ?", (kind, root)).fetchall())
    return None if MARK not in rows else {k: v for k, v in rows.items() if k != MARK}


def _save(conn, kind: str, root: str, now: dict[str, str]) -> None:
    conn.execute("DELETE FROM setup_state WHERE kind = ? AND root = ?", (kind, root))
    conn.executemany("INSERT INTO setup_state (kind, root, key, value) VALUES (?, ?, ?, ?)",
                     [(kind, root, MARK, "")] + [(kind, root, k, v) for k, v in now.items()])


def _diff(conn, kind: str, root: str, now: dict[str, str]):
    """(added, removed, changed) keys against the last look, and saves `now`. All empty on the first look."""
    before = _state(conn, kind, root)
    _save(conn, kind, root, now)
    if before is None:
        return [], [], []
    return ([k for k in now if k not in before], [k for k in before if k not in now],
            [k for k in now if k in before and before[k] != now[k]])


def change(ts: str, kind: str, name: str, action: str, scope: str, detail: dict, source: str = "you") -> dict:
    return {"id": h(f"{kind}\0{name}\0{action}\0{scope}\0{ts}", 16), "ts": ts, "kind": kind, "name": name,
            "action": action, "source": source, "opportunity_key": None, "scope": scope,
            "detail": json.dumps(detail, sort_keys=True)}


# ---------------------------------------------------------------- CLAUDE.md lines


def _norm(line: str) -> str:
    return " ".join(line.split())


def claude_md_lines(root: str) -> dict[str, str]:
    """{"<file>\\t<line hash>": the line's text, redacted} for one place's CLAUDE.md files."""
    repo = None if root == GLOBAL else Path(root)
    out = {}
    for f in claude_setup.claude_md_files(repo, nested=repo is not None and (repo / ".git").exists()):
        try:
            text = f.read_text(errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            norm = _norm(line)
            if norm:
                out[f"{f}\t{h(norm)}"] = redact(norm)[:LINE_CHARS]
    return out


def _file_name(path: str, root: str) -> str:
    if root == GLOBAL:
        return "~/" + str(Path(path).relative_to(claude_setup.home())) if path.startswith(str(claude_setup.home())) else path
    try:
        return str(Path(path).relative_to(root))
    except ValueError:
        return path


def _claude_md(conn, root: str, stamp: str) -> list[dict]:
    now = claude_md_lines(root)
    before = _state(conn, "claude_md_line", root) or {}
    added, removed, _ = _diff(conn, "claude_md_line", root, now)
    out = []
    for action, keys, texts in (("added", added, now), ("removed", removed, before)):
        for k in keys:
            path, _, line = k.partition("\t")
            out.append(change(stamp, "claude_md_line", f"{_file_name(path, root)}:{line}", action, scope_of(root),
                              {"file": path, "before" if action == "removed" else "after": line, "text": texts[k]}))
    return out


# ---------------------------------------------------------------- hooks and permission rules


def settings_items(root: str) -> tuple[dict[str, str], dict[str, str]]:
    """({"<file>\\t<event>\\t<hash>": ""} for each hook, {"<file>\\t<list>\\t<rule>": ""} for each permission rule)
    in one place's settings files. A hook is kept as a hash of its matcher and definition, never its command."""
    hooks, rules = {}, {}
    for f in claude_setup.settings_files(None if root == GLOBAL else Path(root)):
        data = claude_setup.read_json(f)
        for event, groups in (data.get("hooks") or {}).items() if isinstance(data.get("hooks"), dict) else ():
            for g in groups if isinstance(groups, list) else ():
                if not isinstance(g, dict):
                    continue
                for hook in g.get("hooks") or []:
                    hooks[f"{f}\t{event}\t{h(json.dumps([g.get('matcher'), hook], sort_keys=True))}"] = ""
        perms = data.get("permissions") if isinstance(data.get("permissions"), dict) else {}
        for kind in ("allow", "deny", "ask"):
            for rule in perms.get(kind) or [] if isinstance(perms.get(kind), list) else []:
                rules[f"{f}\t{kind}\t{redact(str(rule))[:LINE_CHARS]}"] = ""
    return hooks, rules


def _settings(conn, root: str, stamp: str) -> list[dict]:
    hooks, rules = settings_items(root)
    out = []
    for kind, now in (("hook", hooks), ("permission", rules)):
        added, removed, _ = _diff(conn, kind, root, now)
        for action, keys in (("added", added), ("removed", removed)):
            for k in keys:
                path, a, b = k.split("\t", 2)
                detail = {"file": path, "before" if action == "removed" else "after": b if kind == "hook" else h(k)}
                out.append(change(stamp, kind, f"{a} {b}", action, scope_of(root), detail))
    return out


# ---------------------------------------------------------------- all of it


def roots(repos) -> list[str]:
    """global, then each repository folder that exists (your home folder is not one: its .claude is global)."""
    home = claude_setup.home().resolve()
    found = [GLOBAL]
    for r in sorted({str(r) for r in repos if r}):
        p = Path(r)
        if p.is_dir() and p.resolve() != home:
            found.append(r)
    return found


def record(conn, repos, stamp: str) -> int:
    """Compares your setup with the last rollup's look and adds a setup_change row per difference. Call inside the
    rollup's transaction, after `installed`, `lock`, the events and the sessions are current. Returns rows added."""
    if not (claude_setup.home() / ".claude").is_dir():
        return 0  # a moved or unreadable home folder is not every line removed
    found: list[dict] = []
    for root in roots(repos):
        found += _claude_md(conn, root, stamp) + _settings(conn, root, stamp)
    before = conn.total_changes
    for c in found:
        conn.execute("INSERT OR IGNORE INTO setup_change (id, ts, kind, name, action, source, opportunity_key, scope, "
                     "detail) VALUES (:id, :ts, :kind, :name, :action, :source, :opportunity_key, :scope, :detail)", c)
    return conn.total_changes - before
