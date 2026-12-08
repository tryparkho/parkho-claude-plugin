"""Runs like a change you made by hand (#17): which runs a change should affect, inferred from the change itself, so
it is measured on those runs rather than on every run in the repository ("broad").

  CLAUDE.md line     runs that ran the commands (in backticks), touched the paths, or used the tools the line names.
                     A line that names none stays broad.
  skill or command   runs that used it, and earlier runs with requests like theirs (opportunities.SAME_REQUEST).
  permission rule    runs that made that kind of call: the rule's tool, and for Bash its command prefix, for WebFetch
                     its domain.
  hook               runs that used a tool its matcher names. A hook on every tool, or on no tool (SessionStart,
                     Stop, ...), stays broad.
  MCP server         runs that used it, and runs that reached its service by hand (opportunities.external_host).
  subagent           runs that handed work to it.
  model or version   runs of the workflows seen both before and after the change.

A hand edit that touches an open opportunity's subject (it names the error's command, the host, the commands) is
scored as that opportunity's fix instead (opportunity_for). Standard library only.
"""
from __future__ import annotations

import json
import re
from datetime import datetime

TOOLS = ("Bash", "Read", "Edit", "Write", "MultiEdit", "Grep", "Glob", "WebFetch", "WebSearch", "NotebookEdit",
         "Agent", "Task", "TodoWrite")
TOOL_EVENTS = ("PreToolUse", "PostToolUse", "PostToolUseFailure", "PermissionRequest")
PATH = re.compile(r"(?:^|\s)((?:\.{0,2}/)?[\w.-]+(?:/[\w.-]+)+/?|[\w-]+\.(?:md|py|js|ts|tsx|json|toml|ya?ml|sh|go|rs|"
                  r"swift|rb|java|kt|sql|txt|lock|cfg|ini))(?=$|[\s,.;:)])")
MIN_TOKEN = 3


def _commands(text: str) -> list[str]:
    """Commands in backticks: `npm test`, `make db`. A single word with a dot or slash in it is a path, not one."""
    out = []
    for span in re.findall(r"`([^`]+)`", text):
        span = " ".join(span.split()).strip()
        if span and not (" " not in span and ("/" in span or "." in span)):
            out.append(span.lower())
    return out


def _paths(text: str) -> list[str]:
    spans = [s for s in re.findall(r"`([^`]+)`", text) if " " not in s.strip() and ("/" in s or "." in s)]
    found = spans + [m.group(1) for m in PATH.finditer(re.sub(r"`[^`]*`", " ", text))]
    return sorted({p.strip().strip("./") or p for p in found if len(p.strip("./")) >= MIN_TOKEN and "://" not in p})


def _tools(text: str) -> list[str]:
    return [t for t in TOOLS if re.search(rf"\b{t}\b", text)] + sorted(set(re.findall(r"\bmcp__[\w-]+", text)))


def _command_hit(e: dict, commands: list[str]) -> bool:
    cls = (e.get("command_class") or "").lower()
    if e.get("tool") != "Bash" or not cls:
        return False
    return any(cls == c or cls.startswith(c + " ") or c.startswith(cls + " ") or cls.split(" ")[0] == c
               for c in commands)


def _paths_of(e: dict) -> list[str]:
    try:
        return json.loads(e.get("paths") or "[]")
    except ValueError:
        return []


def _rule(rule: str) -> tuple[str, str | None]:
    """"Bash(npm test:*)" -> ("Bash", "npm test"); "WebFetch(domain:x.com)" -> ("WebFetch", "domain:x.com")."""
    m = re.match(r"^\s*([\w-]+)\s*(?:\((.*)\))?\s*$", rule)
    if not m:
        return rule.strip(), None
    spec = (m.group(2) or "").strip()
    spec = re.sub(r":?\*+$", "", spec).strip() or None
    return m.group(1), spec


def infer(change: dict, ordered: list[dict], steps: dict[str, list[dict]], t0: datetime) -> dict | None:
    """What runs like this change look like, or None: measure it broad."""
    kind, name = change["kind"], change["name"]
    detail = json.loads(change.get("detail") or "{}")
    if kind == "claude_md_line":
        text = detail.get("text") or ""
        ctx = {"kind": kind, "commands": _commands(text), "paths": _paths(text), "tools": _tools(text)}
        return ctx if ctx["commands"] or ctx["paths"] or ctx["tools"] else None
    if kind in ("skill", "command"):
        import opportunities
        used = [r for r in ordered if _used(r, name)]
        return {"kind": kind, "skill": name, "fingerprints": [r["fingerprint"] for r in used if r["fingerprint"]],
                "at": opportunities.SAME_REQUEST}
    if kind == "permission":
        _, _, rule = name.partition(" ")
        tool, spec = _rule(rule)
        return {"kind": kind, "tool": tool, "spec": spec}
    if kind == "hook":
        event = name.split(" ", 1)[0]
        matcher = detail.get("matcher")
        if event not in TOOL_EVENTS or not matcher or matcher.strip() in ("*", ".*"):
            return None
        try:
            return {"kind": kind, "pattern": re.compile(matcher)}
        except re.error:
            return None
    if kind == "mcp_server":
        import opportunities
        return {"kind": kind, "server": name, "opportunities": opportunities}
    if kind == "agent":
        return {"kind": kind, "subagent_type": name}
    if kind in ("model", "claude_code_version"):
        before = {r["workflow_key"] for r in ordered if r["_t"] < t0 and r.get("workflow_key")}
        after = {r["workflow_key"] for r in ordered if r["_t"] >= t0 and r.get("workflow_key")}
        both = before & after
        return {"kind": kind, "workflows": both} if both else None
    return None


def _used(run: dict, name: str) -> bool:
    return run.get("entry_skill") == name or name in json.loads(run.get("skills") or "[]")


def matches(run: dict, es: list[dict], ctx: dict) -> bool:
    """Whether a run is like the change (infer's context)."""
    kind = ctx["kind"]
    calls = [e for e in es if e.get("kind") == "tool_call"]
    if kind == "claude_md_line":
        return any(_command_hit(e, ctx["commands"]) for e in calls) \
            or any(p in q for e in calls for q in _paths_of(e) for p in ctx["paths"]) \
            or any(e.get("tool") == t or str(e.get("tool") or "").startswith(t + "__") for e in calls
                   for t in ctx["tools"])
    if kind in ("skill", "command"):
        if _used(run, ctx["skill"]):
            return True
        from opportunities import _similar
        return _similar(run.get("fingerprint"), ctx["fingerprints"], ctx["at"])
    if kind == "permission":
        for e in calls:
            tool = e.get("tool") or ""
            if not (tool == ctx["tool"] or ctx["tool"].startswith("mcp__") and tool.startswith(ctx["tool"])):
                continue
            spec = ctx["spec"]
            if not spec or tool != "Bash" and tool != "WebFetch":
                return True
            if tool == "Bash" and _command_hit(e, [spec.lower()]):
                return True
            if tool == "WebFetch" and spec.startswith("domain:"):
                hosts = json.loads(e.get("hosts") or "[]")
                if any(h == spec[7:] or h.endswith("." + spec[7:]) for h in hosts):
                    return True
        return False
    if kind == "hook":
        return any(ctx["pattern"].fullmatch(e.get("tool") or "") for e in calls)
    if kind == "mcp_server":
        o = ctx["opportunities"]
        from extract import server_of_tool
        if any(server_of_tool(e.get("tool")) == ctx["server"] for e in calls):
            return True
        return any(o.reaches_around(e) and o.serves(ctx["server"], o.service_of(h))
                   for e in calls if e.get("hosts") for h in json.loads(e["hosts"]))
    if kind == "agent":
        return any(e.get("tool") in ("Agent", "Task") and e.get("subagent_type") == ctx["subagent_type"] for e in calls)
    if kind in ("model", "claude_code_version"):
        return run.get("workflow_key") in ctx["workflows"]
    return False


def _tokens(change: dict, ctx: dict | None) -> list[str]:
    """What a change names, lowercased: its commands, paths, tools, rule, skill or server."""
    out = [change["name"].lower()] if change["kind"] in ("skill", "command", "mcp_server") else []
    if ctx:
        out += ctx.get("commands", []) + [p.lower() for p in ctx.get("paths", [])]
        if ctx.get("spec"):
            out.append(ctx["spec"].lower().removeprefix("domain:"))
    return [t for t in out if len(t) >= MIN_TOKEN]


def opportunity_for(change: dict, ctx: dict | None, opportunities: list[dict], fix_kinds: dict) -> dict | None:
    """An open opportunity (undecided, in the change's repository) whose subject this hand edit names, and whose fix
    is this kind of change: the edit is scored as its fix. An opportunity may carry `_names`, more things its subject
    stands for (the command classes of the calls that hit an error)."""
    tokens = _tokens(change, ctx)
    text = (json.loads(change.get("detail") or "{}").get("text") or "").lower()
    for o in opportunities:
        if change["kind"] not in fix_kinds.get(o["fix_type"], ()):
            continue
        if change["scope"] != "global" and o.get("repo") and f"repo {o['repo'].rsplit('/', 1)[-1]}" != change["scope"]:
            continue
        subject = (o["subject"] or "").lower()
        named = {t for t in re.split(r"\s*(?:→|\|)\s*", subject) if len(t) >= MIN_TOKEN}
        named |= {n.lower() for n in o.get("_names", ()) if len(n) >= MIN_TOKEN}  # e.g. the commands that failed
        if any(t in subject or t in named for t in tokens) or (text and any(n in text for n in named)):
            return o
    return None
