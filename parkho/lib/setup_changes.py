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
    "public_skill": ("skill", "plugin", "mcp_server"),
    # an Archive or a Roll back from the scorecard takes a fix out again, whatever it was
    "archive": ("skill", "plugin", "mcp_server", "agent", "command", "claude_md_line", "hook", "permission"),
    "rollback": ("skill", "plugin", "mcp_server", "agent", "command", "claude_md_line", "hook", "permission"),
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


def exact_claude_md(conn, opportunity_key: str) -> str | None:
    """The CLAUDE.md lines a fix applied through /parkho:apply-fix added, when the store knows their exact text: every
    change it made is a CLAUDE.md line added, and each line's kept text (redacted, cut at LINE_CHARS) still hashes to
    the line's own hash, so nothing was masked or cut. None otherwise (#19: such a fix is not tested without it)."""
    rows = conn.execute("SELECT kind, action, name, detail FROM setup_change WHERE opportunity_key = ? AND "
                        "source = 'parkho_fix' ORDER BY ts, name", (opportunity_key,)).fetchall()
    lines = []
    for kind, action, name, detail in rows:
        text = json.loads(detail or "{}").get("text") or ""
        if kind != "claude_md_line" or action != "added" or h(_norm(text)) != name.rpartition(":")[2]:
            return None
        lines.append(text)
    return "\n".join(lines) or None


def line_times(conn, repos, stamp: str) -> dict[tuple[str, str], str]:
    """{(CLAUDE.md file, line hash): since when the line is there} for every line in your CLAUDE.md files now, for
    #9's stale-line checks. "" means there all along (the baseline: on the first look, or with no added row); a line
    the last rollup did not see (this rollup will record it) is there since `stamp`. Call before `record`."""
    added: dict[tuple[str, str], str] = {}
    for name, ts, detail in conn.execute("SELECT name, ts, detail FROM setup_change "
                                         "WHERE kind = 'claude_md_line' AND action = 'added'"):
        key = (json.loads(detail or "{}").get("file"), name.rpartition(":")[2])
        added[key] = max(added.get(key, ""), ts)
    out: dict[tuple[str, str], str] = {}
    for root in roots(repos):
        state = _state(conn, "claude_md_line", root)
        for k in claude_md_lines(root):
            path, _, line = k.partition("\t")
            out[(path, line)] = "" if state is None else stamp if k not in state else added.get((path, line), "")
    return out


# ---------------------------------------------------------------- installed items and public skill copies


def _installed_scope(source: str) -> str:
    if source.startswith("project ") and not source.startswith("project ("):
        return "repo " + source.removeprefix("project ")
    if source.startswith("local to "):
        return "repo " + Path(source.removeprefix("local to ").split(" (")[0]).name
    return GLOBAL


def _installed(conn, stamp: str) -> list[dict]:
    """Skills, plugins, MCP servers, agents and commands from `installed` (work_profile.installed_snapshot), except
    a plugin's own skills and servers (the plugin's row covers them), skills bundled with Claude Code, and public
    skill copies (_locks covers them). On the first look, only items with a known date get a row."""
    locks = {str(Path(p)) for (p,) in conn.execute("SELECT path FROM lock")}
    rows = {}
    for r in map(dict, conn.execute("SELECT * FROM installed")):
        if r["source"].startswith(("plugin ", "bundled")) or (r["kind"] == "skill" and r["path"]
                                                               and str(Path(r["path"])) in locks):
            continue
        rows[f"{r['kind']}\t{r['name']}\t{r['source']}"] = r
    now = {k: json.dumps([r["version"], r["sha"]]) for k, r in rows.items() if not r["removed_at"]}
    first = _state(conn, "installed", GLOBAL) is None
    before = _state(conn, "installed", GLOBAL) or {}
    added, removed, changed = _diff(conn, "installed", GLOBAL, now)
    if first:  # the baseline: only what has a date (Claude Code's install date, or a removal Parkho saw)
        added = [k for k, r in rows.items() if not r["removed_at"] and r["first_seen"]]
        removed = [k for k, r in rows.items() if r["removed_at"] and r["first_seen"]]
    out = []
    for action, keys in (("added", added), ("removed", removed), ("changed", changed)):
        for k in keys:
            r = rows.get(k)
            kind, name, source = k.split("\t", 2)
            if action == "added":  # first_seen is not reset when an item comes back: then it is now
                gone = conn.execute("SELECT max(ts) FROM setup_change WHERE kind = ? AND name = ? AND action = 'removed'",
                                    (kind, name)).fetchone()[0]
                ts = r["first_seen"] if r and r["first_seen"] and r["first_seen"] > (gone or "") else stamp
            elif action == "removed":
                ts = (r or {}).get("removed_at") or stamp
            else:
                ts = stamp
            old = json.loads(before[k]) if k in before else None
            new = json.loads(now[k]) if k in now else None
            detail = {"source": source, "path": (r or {}).get("path"),
                      "before": old and {"version": old[0], "sha": old[1]}, "after": new and {"version": new[0], "sha": new[1]}}
            out.append(change(ts, kind, name, action, _installed_scope(source), detail))
    return out


def _locks(conn) -> list[dict]:
    """Public skills Parkho copied (lock): added at the copy time, changed when replaced with a newer reviewed copy.
    The copy time is known, so the first look records them too."""
    now = {r["entry_id"]: json.dumps([r["sha"], r["path"], r["ts"]]) for r in conn.execute("SELECT * FROM lock")}
    first = _state(conn, "lock", GLOBAL) is None
    before = _state(conn, "lock", GLOBAL) or {}
    added, _, changed = _diff(conn, "lock", GLOBAL, now)
    out = []
    for action, keys in (("added", list(now) if first else added), ("changed", changed)):
        for k in keys:
            sha, path, ts = json.loads(now[k])
            if action == "changed" and json.loads(before[k])[0] == sha:
                continue  # copied again unchanged
            out.append(change(_ts(ts) or ts, "skill", Path(path).name, action, GLOBAL,
                              {"entry": k, "path": path, "before": json.loads(before[k])[0] if k in before else None,
                               "after": sha}))
    return out


# ---------------------------------------------------------------- hooks and permission rules


def settings_items(root: str) -> tuple[dict[str, str], dict[str, str]]:
    """({"<file>\\t<event>\\t<hash>": its matcher} for each hook, {"<file>\\t<list>\\t<rule>": ""} for each permission
    rule) in one place's settings files. A hook is kept as a hash of its matcher and definition, never its command;
    the matcher (which tools it runs on) is kept so the scorecard can measure it on those runs."""
    hooks, rules = {}, {}
    for f in claude_setup.settings_files(None if root == GLOBAL else Path(root)):
        data = claude_setup.read_json(f)
        for event, groups in (data.get("hooks") or {}).items() if isinstance(data.get("hooks"), dict) else ():
            for g in groups if isinstance(groups, list) else ():
                if not isinstance(g, dict):
                    continue
                for hook in g.get("hooks") or []:
                    key = f"{f}\t{event}\t{h(json.dumps([g.get('matcher'), hook], sort_keys=True))}"
                    hooks[key] = redact(str(g.get("matcher") or ""))[:LINE_CHARS]
        perms = data.get("permissions") if isinstance(data.get("permissions"), dict) else {}
        for kind in ("allow", "deny", "ask"):
            for rule in perms.get(kind) or [] if isinstance(perms.get(kind), list) else []:
                rules[f"{f}\t{kind}\t{redact(str(rule))[:LINE_CHARS]}"] = ""
    return hooks, rules


def _settings(conn, root: str, stamp: str) -> list[dict]:
    hooks, rules = settings_items(root)
    out = []
    for kind, now in (("hook", hooks), ("permission", rules)):
        before = _state(conn, kind, root) or {}
        added, removed, _ = _diff(conn, kind, root, now)
        for action, keys in (("added", added), ("removed", removed)):
            for k in keys:
                path, a, b = k.split("\t", 2)
                detail = {"file": path, "before" if action == "removed" else "after": b if kind == "hook" else h(k)}
                if kind == "hook":
                    detail["matcher"] = (now if action == "added" else before).get(k) or ""
                out.append(change(stamp, kind, f"{a} {b}", action, scope_of(root), detail))
    return out


# ---------------------------------------------------------------- model and Claude Code version


TIMELINES = {  # (ts, value) in time order: the main session's model, and the Claude Code version of each session
    "model": "SELECT ts, model FROM event WHERE kind = 'usage' AND agent_id IS NULL AND model IS NOT NULL "
             "AND model NOT LIKE '<%' AND copied_from IS NULL AND ts > ? ORDER BY ts",
    "claude_code_version": "SELECT start_ts, version FROM session WHERE version IS NOT NULL AND start_ts > ? "
                           "ORDER BY start_ts",
}


def _timeline(conn, kind: str) -> list[dict]:
    """One row per switch to a new value after the last look (not one per session). The first look, and the first
    value ever seen, only set where the timeline stands."""
    before = _state(conn, kind, GLOBAL)
    last = json.loads(before["current"]) if before and before.get("current") else None
    out = []
    for ts, value in conn.execute(TIMELINES[kind], (last["ts"] if last else "",)):
        if last and before is not None and value != last["value"]:
            out.append(change(_ts(ts) or ts, kind, value, "changed", GLOBAL,
                              {"before": last["value"], "after": value}, source="outside"))
        last = {"ts": ts, "value": value}
    _save(conn, kind, GLOBAL, {"current": json.dumps(last)} if last else {})
    return out


# ---------------------------------------------------------------- fixes applied through apply-fix


def _when(ts: str | None) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _targets(target: str | None, row: dict) -> bool:
    """Whether a change is in the place apply-fix named: the file, the folder, or the name."""
    if not target:
        return True
    t = Path(target.strip()).expanduser()
    detail = json.loads(row["detail"] or "{}")
    for c in (detail.get("file"), detail.get("path"), detail.get("entry"), row["name"]):
        if not c:
            continue
        if target.strip() == c or t == Path(c).expanduser():
            return True
        p = Path(c).expanduser()
        if p.is_absolute() and (p in t.parents or t in p.parents):
            return True
    return row["kind"] in ("skill", "agent", "command", "mcp_server", "plugin") and row["name"] in t.parts


def _scope_of_target(target: str | None, repos: list[str]) -> str:
    if target:
        t = Path(target).expanduser()
        for r in sorted(repos, key=len, reverse=True):
            if r != GLOBAL and (t == Path(r) or Path(r) in t.parents):
                return scope_of(r)
    return GLOBAL


def _opportunity(conn, key: str) -> dict | None:
    """What Eval 2 needs to find runs like the fix's after the opportunity row is gone."""
    o = conn.execute("SELECT signal, subject, repo, run_keys FROM opportunity WHERE opportunity_key = ?", (key,)).fetchone()
    return {"signal": o["signal"], "subject": o["subject"], "repo": o["repo"], "run_keys": json.loads(o["run_keys"])} \
        if o else None


def _link_fixes(conn, repos: list[str]) -> list[dict]:
    """Applied decisions not yet tied to a change: the changes of the fix's kind in its target, within a day of the
    decision, become source parkho_fix. A fix with no such change (a script, a skill edit, or one applied before
    Parkho kept changes) gets a row of its own at the decision's time."""
    out = []
    for d in conn.execute("SELECT * FROM decision WHERE decision = 'applied' AND opportunity_key NOT IN "
                          "(SELECT opportunity_key FROM setup_change WHERE opportunity_key IS NOT NULL)").fetchall():
        when = _when(d["ts"])
        kinds = FIX_KINDS.get(d["fix_type"] or "", ())
        near = [dict(r) for r in conn.execute(
            f"SELECT * FROM setup_change WHERE source = 'you' AND kind IN ({','.join('?' * len(kinds))})", kinds)
            if when and _when(r["ts"]) and abs(_when(r["ts"]) - when) <= MATCH_WINDOW] if kinds else []
        matched = [r for r in near if _targets(d["target"], r)]
        opp = json.loads(d["opportunity"]) if d["opportunity"] else _opportunity(conn, d["opportunity_key"])
        for r in matched:
            detail = json.loads(r["detail"] or "{}")
            detail["opportunity"] = opp
            conn.execute("UPDATE setup_change SET source = 'parkho_fix', opportunity_key = ?, detail = ? WHERE id = ?",
                         (d["opportunity_key"], json.dumps(detail, sort_keys=True), r["id"]))
        if not matched:
            kind = kinds[0] if kinds and d["fix_type"] not in ("script", "skill_edit", "archive", "rollback") else d["fix_type"] or "fix"
            action = "removed" if d["fix_type"] in ("archive", "rollback") else "changed" if d["fix_type"] in ("skill_edit", "setting") else "added"
            c = change(_ts(d["ts"]) or d["ts"], kind, d["target"] or d["opportunity_key"], action,
                       _scope_of_target(d["target"], repos), {"target": d["target"], "opportunity": opp},
                       source="parkho_fix")
            c["opportunity_key"] = d["opportunity_key"]
            out.append(c)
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
    found: list[dict] = _timeline(conn, "model") + _timeline(conn, "claude_code_version") + _locks(conn)
    if (claude_setup.home() / ".claude").is_dir():  # a moved or unreadable home folder is not everything removed
        found += _installed(conn, stamp)
        for root in roots(repos):
            found += _claude_md(conn, root, stamp) + _settings(conn, root, stamp)
    added = _insert(conn, found)
    return added + _insert(conn, _link_fixes(conn, roots(repos)))


def _insert(conn, rows: list[dict]) -> int:
    before = conn.total_changes
    for c in rows:
        conn.execute("INSERT OR IGNORE INTO setup_change (id, ts, kind, name, action, source, opportunity_key, scope, "
                     "detail) VALUES (:id, :ts, :kind, :name, :action, :source, :opportunity_key, :scope, :detail)", c)
    return conn.total_changes - before
