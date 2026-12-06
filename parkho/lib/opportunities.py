"""Opportunities beyond skills, found by code only (part of L6).

Each detector looks for one kind of repeated work or repeated trouble across runs and names the cheapest fix
that would remove it. No transcript text is read here: detectors use L2 facts (command templates, hosts,
paths, error templates, fingerprints, permission decisions) and L5 runs.

| fix_type      | signal               | what code sees                                                              |
|---------------|----------------------|-----------------------------------------------------------------------------|
| script        | same_commands        | the same sequence of distinctive commands (values ignored) in several runs |
| slash_command | same_request         | near-identical requests typed in several runs                               |
| hook          | after_edit           | the same command run after edits in most runs that edit files in a repo     |
| claude_md     | early_read           | the same file read at the start of several runs                             |
| claude_md     | recurring_error      | the same error in several sessions (one global row when in two repos)       |
| claude_md     | repeated_instruction | a similar short instruction typed in several sessions                       |
| claude_md     | blocked_repeatedly   | calls blocked by deny rules that guard one thing, or by the classifier      |
| permission    | you_approved         | the same kind of call approved by you again and again                       |
| mcp_server    | external_host        | the agent works around a missing connection to one service in several runs |
|               |                      | (curl and other HTTP clients, a WebFetch that failed), with no MCP server   |
|               |                      | for that service connected then or now                                     |
| claude_md     | external_host        | the same, while an MCP server for that service was connected: the agent    |
|               |                      | went around it                                                              |
| mcp_server    | pasted_content       | you paste text from outside the session into requests in several runs      |
| subagent      | same_delegation      | the same task handed to the same kind of subagent in several runs           |
| skill         | help_chain           | the agent probes the same program's --help in several sessions              |
| skill         | struggle             | a workflow that qualifies on the struggle route                             |
| skill_edit    | skill_struggles      | a workflow that already has a skill, yet struggles in most runs             |
| claude_md     | use_what_you_have    | the agent did a public tool's work by hand while a skill, agent or server  |
|               |                      | you have covers it, used in under half of those runs                        |
| public_skill  | public_tool_by_hand  | the same, with nothing you have covering it and a reviewed public skill in |
|               |                      | the catalog that does (catalog.py); help_chain and external_host rows for   |
|               |                      | the same tool fold into it                                                  |
| archive       | unused_public_skill  | a public skill you added and have not used in UNUSED_DAYS                    |
| public_skill  | model_changed        | the main model changed since a public skill was added: test it again        |
| public_skill  | public_update        | a newer reviewed version of a public skill you copied                       |
| archive       | no_effect            | a fix you applied made no difference over 15+ runs (scorecard.py)           |
| rollback      | hurts                | a fix you applied made its runs worse (scorecard.py)                        |
| setting       | help_hurts           | Parkho's own help in a session did worse than when held back (holdout.py):  |
|               |                      | turn it off, only through apply-fix                                         |
| claude_md     | stale_command        | a command a CLAUDE.md line names failed in 2+ runs since the line was there, |
|               |                      | while another manager of its family did the same job in 2+ runs            |
| claude_md     | missing_path         | a path a CLAUDE.md file names exists nowhere (one row per file)            |
| skill_edit    | missing_path         | the same, in one of your own skills                                         |
| claude_md     | manager_switch       | the repository's lockfile is another manager's than the one CLAUDE.md names |

A blocked call never becomes a proposal to loosen the rule that blocked it; it becomes a CLAUDE.md line that
tells the agent the allowed way. Blocked calls are grouped by the deny rule that blocked them (read from the
settings files as they are now), so one rule hit through grep, cat and git diff is one row. Thresholds are starting
values, not validated cut-offs.

Rows that share one cause become one row, so each row can be read on its own without opening its runs: a recurring
error that sits in most struggling runs of a workflow is that workflow's struggle (merge_shared_causes).

An MCP server is never proposed for what the agent can already reach: a service's own signed-in command-line tool
(gh for GitHub) or git is a connection; a WebFetch that worked read a public page, which is what WebFetch is for; and
an MCP server or connector for the service, by its name or URL, that a session listed or called, or that the setup
has now, already connects it. Text you paste that repeats the session's own output is the agent's, not another app's.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
from collections import Counter, defaultdict
from itertools import combinations
from pathlib import Path

from extract import SHELL_WORDS, error_family, server_name, similarity
from rollup import CHECKS, FOLLOW_UP_MAX_WORDS, GENERIC_COMMANDS, UnionFind
from turns import parse_ts

# signal: (min runs, min days, min sessions, min occurrences)
RULES = {
    "same_commands": (3, 2, 1, 0),
    "same_request": (3, 2, 1, 0),
    "after_edit": (3, 2, 1, 0),
    "early_read": (3, 2, 1, 0),
    "recurring_error": (2, 1, 2, 0),
    "repeated_instruction": (2, 1, 2, 0),
    "blocked_repeatedly": (2, 1, 2, 0),
    "you_approved": (1, 1, 2, 3),
    "external_host": (3, 2, 1, 0),
    "pasted_content": (3, 2, 1, 0),
    "same_delegation": (3, 2, 1, 0),
    "help_chain": (2, 1, 2, 0),
    "struggle": (3, 2, 1, 0),
    "skill_struggles": (3, 2, 1, 0),
    "repeated_work": (3, 2, 1, 0),
    "use_what_you_have": (2, 1, 1, 0),
    "public_tool_by_hand": (3, 2, 1, 0),
    "unused_public_skill": (1, 1, 1, 0),  # it waited UNUSED_DAYS: time, not runs, qualifies it
    "model_changed": (1, 1, 1, 0),
    "public_update": (1, 1, 1, 0),
    "no_effect": (1, 1, 1, 0),  # the scorecard (scorecard.py) found a fix made no difference: it waited for runs
    "hurts": (1, 1, 1, 0),      # the scorecard found a fix made things worse
    "help_hurts": (1, 1, 1, 0), # Parkho's own help did worse than when it was held back (holdout.py)
    # #9: stale setup. The detectors make no row below their own evidence thresholds (STALE_MIN), so these only
    # need the row to have runs
    "stale_command": (2, 1, 1, 0),
    "missing_path": (1, 1, 1, 0),
    "manager_switch": (1, 1, 1, 0),
}
FIX_FOR = {
    "script": "a script or Makefile target that runs these commands",
    "slash_command": "a slash command you call by name instead of typing the request",
    "hook": "a hook that runs it after every edit",
    "claude_md": "a CLAUDE.md line",
    "permission": "an allow rule in your Claude Code settings",
    "mcp_server": "an MCP server or connector for it",
    "subagent": "a custom subagent with these instructions",
    "skill": "a skill",
    "skill_edit": "an edit to the existing skill",
    "public_skill": "a public skill",
    "archive": "an Archive: switch it off and set it aside (restorable)",
    "rollback": "a Roll back: undo the change (keep a copy to restore)",
    "setting": "a Parkho setting (/parkho:settings)",
}
MAX_CANDIDATES = 3  # public skills shown per row
SAME_REQUEST = 0.8        # requests this similar are "the same request"
SAME_INSTRUCTION = 0.8
SAME_DELEGATION = 0.6
EARLY_STEPS = 5           # a file read within a run's first 5 tool calls counts as an early read
AFTER_EDIT_SHARE = 0.7    # share of a repository's editing runs that run the command after an edit
PASTED_MIN_CHARS = 200
MAX_PER_SIGNAL = 15
EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
ROUTINE = ("git ", "gh ")  # version-control routine is not a script or a hook on its own
# A help probe: `--help`, a `help` subcommand, or `-h` as the only argument. Templates are lowercased, so `-H`
# reads as `-h`; where `-h`/`-H` is a real option it takes a value (`curl -H <str>`, `pg_isready -h localhost`)
# or, on these programs, alone means human-readable sizes (`df -h`, `sort -h`).
HUMAN_READABLE_H = frozenset({"df", "du", "ls", "sort", "free"})
HELP_AS_TEXT = frozenset({"echo", "printf", "grep", "rg", "sed", "awk"})  # `help` here is text, not a subcommand
SEGMENT = re.compile(r"\s*(?:&&|\|\||;|\|)\s*")
REDIRECT = re.compile(r"(?:<n>|&)?>")
ASSIGNMENT = re.compile(r"[a-z_][a-z0-9_]*=\S*")
# Commands that check work (tests, lint, format, types, build): the kind a hook should run after edits
# Tools that ask you something by design; answering them is not approving a permission
ASKS_YOU = {"AskUserQuestion", "ExitPlanMode", "EnterPlanMode"}
# Claude Code's own files (memory, settings); reading them early is Claude's housekeeping, not your project
CLAUDE_OWN = ("~/.claude/",)
# A recurring error and a struggling workflow are one cause when the error is in this share of the workflow's
# struggling runs, and this share of the error's runs are in the workflow
MERGE_STRUGGLE_SHARE = 0.5
MERGE_ERROR_SHARE = 2 / 3
# Which tools a file rule covers: Read(...) also stops Grep, Glob and shell commands reading the file
FILE_RULE_TOOLS = {"Read": {"Read", "Grep", "Glob", "Bash"},
                   "Edit": {"Edit", "Write", "MultiEdit", "NotebookEdit", "Bash"},
                   "Write": {"Write", "Bash"}}
RULE = re.compile(r"^\s*([\w*.-]+)\s*(?:\((.*)\))?\s*$", re.S)


def _ref(e: dict) -> str:
    return f"{e['file_key']}:{e['line_no']}"


def _generic(command_class: str | None) -> bool:
    return not command_class or command_class in GENERIC_COMMANDS or command_class.split(" ")[0] in GENERIC_COMMANDS


class Builder:
    """Turns what a detector found into an opportunity row, with the counts and the qualifying check."""

    def __init__(self, runs_by_key: dict[str, dict]) -> None:
        self.runs_by_key = runs_by_key
        self.rows: dict[str, dict] = {}

    def add(self, fix_type: str, signal: str, subject: str, summary: str, run_keys, refs, *, repo=None,
            scope=None, workflow_key=None, occurrences=None) -> str | None:
        rs = [self.runs_by_key[k] for k in dict.fromkeys(run_keys) if k in self.runs_by_key]
        if not rs:
            return None
        sessions = len({r["session_id"] for r in rs})
        days = len({r["day"] for r in rs})
        repos = {r["repo"] for r in rs if r["repo"]}
        times = sorted(r["start_ts"] for r in rs if r["start_ts"])
        span = (parse_ts(times[-1]) - parse_ts(times[0])).total_seconds() / 86400 if len(times) > 1 else 0
        occurrences = occurrences if occurrences is not None else len(rs)
        min_runs, min_days, min_sessions, min_occ = RULES[signal]
        unmet = [f"{label} {have} < {need}" for label, have, need in (
            ("runs", len(rs), min_runs), ("days", days, min_days), ("sessions", sessions, min_sessions),
            ("occurrences", occurrences, min_occ)) if have < need]
        key = f"{fix_type}:{signal}:{hashlib.sha1(subject.encode()).hexdigest()[:8]}"
        self.rows[key] = {
            "opportunity_key": key, "fix_type": fix_type, "signal": signal,
            "scope": scope or ("workflow" if workflow_key else "global" if len(repos) > 1 else "repo"),
            "repo": repo if repo is not None else (next(iter(repos)) if len(repos) == 1 else None),
            "workflow_key": workflow_key, "subject": subject[:300], "summary": summary[:400],
            "fix": FIX_FOR[fix_type], "runs": len(rs), "sessions": sessions, "days": days,
            "occurrences": occurrences, "first_ts": times[0] if times else None,
            "last_ts": times[-1] if times else None, "runs_per_week": round(len(rs) / max(1.0, span / 7), 2),
            "qualifies": int(not unmet), "unmet": json.dumps(unmet) if unmet else None,
            "run_keys": json.dumps([r["run_key"] for r in rs]),
            "refs": json.dumps(list(dict.fromkeys(refs))[:20]),
            "status": "Qualifies" if not unmet else "Too early to tell", "also": None,
        }
        return key


# ---------------------------------------------------------------- detectors


def same_commands(b: Builder, runs, steps, commands: dict[int, str]) -> None:
    found: dict[tuple, dict[str, str]] = defaultdict(dict)
    for r in runs:
        seq: list[tuple[int, str, str]] = []
        for e in steps.get(r["run_key"], []):
            if e["tool"] != "Bash" or not e["command_template_id"] or _generic(e["command_class"]):
                continue
            if not seq or seq[-1][0] != e["command_template_id"]:
                seq.append((e["command_template_id"], _ref(e), e["command_class"] or ""))
        for n in (2, 3, 4):
            for i in range(len(seq) - n + 1):
                window = seq[i:i + n]
                if all(x[2].startswith(ROUTINE) for x in window):
                    continue
                found[tuple(x[0] for x in window)].setdefault(r["run_key"], window[0][1])
    kept = {g: rs for g, rs in found.items() if len(rs) >= 2}
    by_runs: dict[frozenset, list[tuple]] = defaultdict(list)
    for g, rs in kept.items():
        by_runs[frozenset(rs)].append(g)

    def inside(small: tuple, big: tuple) -> bool:
        return any(big[i:i + len(small)] == small for i in range(len(big) - len(small) + 1))

    maximal = [g for group in by_runs.values() for g in group
               if not any(len(h) > len(g) and inside(g, h) for h in group)]
    for g in sorted(maximal, key=lambda g: (-len(kept[g]), -len(g)))[:MAX_PER_SIGNAL]:
        text = " → ".join(commands.get(i, "?") for i in g)
        b.add("script", "same_commands", text, f"The same {len(g)} commands, values aside, in {len(kept[g])} runs: {text}",
              kept[g].keys(), kept[g].values())


def same_request(b: Builder, runs) -> None:
    asks = [r for r in runs if r["fingerprint"] and not r["entry_skill"]
            and (r["request_words"] or 0) > FOLLOW_UP_MAX_WORDS]
    uf = UnionFind(r["run_key"] for r in asks)
    for x, y in combinations(asks, 2):
        if similarity(x["fingerprint"], y["fingerprint"]) >= SAME_REQUEST:
            uf.union(x["run_key"], y["run_key"])
    groups: dict[str, list[dict]] = defaultdict(list)
    for r in asks:
        groups[uf.find(r["run_key"])].append(r)
    for root, g in sorted(groups.items(), key=lambda kv: -len(kv[1]))[:MAX_PER_SIGNAL]:
        if len(g) >= 2:
            b.add("slash_command", "same_request", f"request:{root}",
                  f"A near-identical request typed in {len(g)} runs (open one to read it)",
                  [r["run_key"] for r in g], [f"{r['file_key']}:{r['opener_line']}" for r in g if r["opener_line"]])


def after_edit(b: Builder, runs, steps) -> None:
    by_repo: dict[str, list[dict]] = defaultdict(list)
    for r in runs:
        if any(e["tool"] in EDIT_TOOLS for e in steps.get(r["run_key"], [])):
            by_repo[r["repo"] or "?"].append(r)
    for repo, edit_runs in by_repo.items():
        seen: dict[str, dict[str, str]] = defaultdict(dict)
        for r in edit_runs:
            edited = False
            for e in steps.get(r["run_key"], []):
                if e["tool"] in EDIT_TOOLS:
                    edited = True
                elif edited and e["tool"] == "Bash" and not _generic(e["command_class"]) \
                        and not (e["command_class"] or "").startswith(ROUTINE) and CHECKS.search(e["command_class"]):
                    seen[e["command_class"]].setdefault(r["run_key"], _ref(e))
        for cls, rs in seen.items():
            if len(rs) >= 2 and len(rs) / len(edit_runs) >= AFTER_EDIT_SHARE:
                b.add("hook", "after_edit", f"{repo}|{cls}",
                      f"In {len(rs)} of {len(edit_runs)} runs that edit files, the agent runs `{cls}` after editing",
                      rs.keys(), rs.values(), repo=None if repo == "?" else repo)


def early_read(b: Builder, runs, steps) -> None:
    seen: dict[tuple[str, str], dict[str, str]] = defaultdict(dict)
    for r in runs:
        calls = [e for e in steps.get(r["run_key"], []) if e["kind"] == "tool_call" and e["file_key"] == r["file_key"]]
        for e in calls[:EARLY_STEPS]:
            if e["tool"] == "Read" and e["paths"] and not e["skill"]:
                for p in json.loads(e["paths"]):
                    if not p.startswith(CLAUDE_OWN):
                        seen[(r["repo"] or "?", p)].setdefault(r["run_key"], _ref(e))
    for (repo, path), rs in sorted(seen.items(), key=lambda kv: -len(kv[1]))[:MAX_PER_SIGNAL * 2]:
        if len(rs) >= 2:
            b.add("claude_md", "early_read", f"{repo}|{path}",
                  f"The agent reads {path} at the start of {len(rs)} runs; a CLAUDE.md line could carry what it needs from it",
                  rs.keys(), rs.values(), repo=None if repo == "?" else repo)


def recurring_error(b: Builder, runs, steps, errors: dict[int, str]) -> None:
    """One error family across every repository: seen in two, it is one row whose fix is global."""
    seen: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    wordings: dict[str, Counter] = defaultdict(Counter)
    for r in runs:
        for e in steps.get(r["run_key"], []):
            if e["status"] == "error" and not e["soft_error"] and e["error_template_id"]:
                text = errors.get(e["error_template_id"], "?")
                family = error_family(text)
                seen[family][r["run_key"]].append(_ref(e))
                wordings[family][text] += 1
    ranked = sorted(seen.items(), key=lambda kv: -len({b.runs_by_key[k]["session_id"] for k in kv[1]}))
    for family, rs in ranked[:MAX_PER_SIGNAL]:
        sessions = len({b.runs_by_key[k]["session_id"] for k in rs})
        if sessions >= 2:
            n = sum(len(v) for v in rs.values())
            repos = {b.runs_by_key[k]["repo"] for k in rs if b.runs_by_key[k]["repo"]}
            common = wordings[family].most_common(1)[0][0]
            more = f" ({len(wordings[family])} wordings)" if len(wordings[family]) > 1 else ""
            across = f" across {len(repos)} repositories" if len(repos) > 1 else ""
            b.add("claude_md", "recurring_error", family,
                  f"The same error {n} times in {sessions} sessions{across}{more}: {common}",
                  rs.keys(), [x for v in rs.values() for x in v], occurrences=n)


def repeated_instruction(b: Builder, runs, steps) -> None:
    said = []
    for r in runs:
        for e in steps.get(r["run_key"], []):
            if e["kind"] == "prompt" and e["origin"] in (None, "human") and not e["via_button"] \
                    and e["fingerprint"] and 4 <= (e["words"] or 0) <= 40 \
                    and not (e["file_key"] == r["file_key"] and e["line_no"] == r["opener_line"]):
                said.append((r, e))
    uf = UnionFind(range(len(said)))
    for i, j in combinations(range(len(said)), 2):
        if said[i][0]["session_id"] != said[j][0]["session_id"] \
                and similarity(said[i][1]["fingerprint"], said[j][1]["fingerprint"]) >= SAME_INSTRUCTION:
            uf.union(i, j)
    groups: dict[int, list[int]] = defaultdict(list)
    for i in range(len(said)):
        groups[uf.find(i)].append(i)
    for root, members in groups.items():
        if len({said[i][0]["session_id"] for i in members}) >= 2:
            b.add("claude_md", "repeated_instruction", f"instruction:{_ref(said[root][1])}",
                  f"A similar instruction typed in {len({said[i][0]['session_id'] for i in members})} sessions (open one to read it)",
                  [said[i][0]["run_key"] for i in members], [_ref(said[i][1]) for i in members],
                  occurrences=len(members))


def settings_files(repo: str | None) -> list[tuple[str, Path, str]]:
    """(rule source, file, how to name it) for every settings file that can hold permission rules."""
    home = Path(os.environ.get("PSL_HOME") or Path.home())
    files = [("userSettings", home / ".claude" / "settings.json", "~/.claude/settings.json")]
    if repo:
        files += [("projectSettings", Path(repo) / ".claude" / "settings.json", ".claude/settings.json"),
                  ("localSettings", Path(repo) / ".claude" / "settings.local.json", ".claude/settings.local.json")]
    return files


def deny_rules(repo: str | None, cache: dict) -> list[tuple[str, str, str]]:
    """(rule source, settings file, rule) for each deny rule that applies in a repository, as the files are now."""
    if repo not in cache:
        found = []
        for source, path, label in settings_files(repo):
            try:
                deny = (json.loads(path.read_text()).get("permissions") or {}).get("deny") or []
            except (OSError, ValueError, AttributeError):
                continue
            found += [(source, label, r) for r in deny if isinstance(r, str)]
        cache[repo] = found
    return cache[repo]


def _file_pattern_hits(pattern: str, files: list[str]) -> list[str]:
    if pattern.startswith("//"):
        pattern = pattern[1:]           # an absolute path
    elif pattern.startswith("./"):
        pattern = pattern[2:]           # relative to the working directory
    elif pattern.startswith("/") and not pattern.startswith("~"):
        pattern = pattern[1:]           # relative to the settings file's project
    bare = "/" not in pattern.rstrip("/")
    return [f for f in files if fnmatch.fnmatchcase(f, pattern) or fnmatch.fnmatchcase(f, f"*/{pattern}")
            or (bare and fnmatch.fnmatchcase(os.path.basename(f), pattern))]


def rule_hits(rule: str, e: dict, template: str) -> list[str]:
    """What a deny rule matches in one call (files, a command, a host); empty when the rule does not cover it."""
    m = RULE.match(rule)
    if not m:
        return []
    tool, spec = m.group(1), m.group(2)
    if tool in FILE_RULE_TOOLS:
        if e["tool"] not in FILE_RULE_TOOLS[tool]:
            return []
        raw = e["arg_files"] if e["tool"] == "Bash" else e["paths"]
        files = json.loads(raw) if raw else []
        if spec is None:  # Read with no pattern blocks the tool itself, not a shell command
            return [] if e["tool"] == "Bash" else (files or [e["tool"]])
        return _file_pattern_hits(spec.strip(), files)
    if tool == "Bash":
        if e["tool"] != "Bash":
            return []
        if spec is None:
            return [e["command_class"] or "Bash"]
        want = spec.strip().lower()
        prefix = want[:-2].rstrip() if want.endswith(":*") else None
        for seg in SEGMENT.split(template):
            seg = seg.strip()
            if (prefix is not None and (seg == prefix or seg.startswith(prefix + " "))) \
                    or (prefix is None and fnmatch.fnmatchcase(seg, want)):
                return [prefix or want]
        return []
    if tool == "WebFetch" and e["tool"] == "WebFetch":
        hosts = json.loads(e["hosts"]) if e["hosts"] else []
        if spec is None:
            return hosts or ["WebFetch"]
        if spec.startswith("domain:"):
            return [h for h in hosts if fnmatch.fnmatchcase(h, spec[len("domain:"):].strip())]
        return []
    return [e["tool"]] if spec is None and fnmatch.fnmatchcase(e["tool"] or "", tool) else []


def guarded(rule: str) -> str:
    """What a deny rule guards, so rules that guard one thing are one cause: Read(./.env) and Read(./.env.*) both
    guard `.env` files; Bash(git push:*) guards `git push`."""
    m = RULE.match(rule)
    tool, spec = m.group(1), (m.group(2) or "").strip()
    if tool in FILE_RULE_TOOLS and spec:
        stem = re.split(r"[*?\[{]", spec.removeprefix("./").lstrip("/"), maxsplit=1)[0].rstrip("./")
        return f"file:{stem or spec}"
    return f"{tool}:{spec}"


def blocked_repeatedly(b: Builder, runs, steps, commands: dict[int, str]) -> None:
    """Blocked calls grouped by what the deny rule that blocked them guards; calls no rule explains, by what was
    tried."""
    by_rule: dict[tuple, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    rules: dict[tuple, Counter] = defaultdict(Counter)
    hit: dict[tuple, Counter] = defaultdict(Counter)
    via: dict[tuple, Counter] = defaultdict(Counter)
    other: dict[tuple, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    cache: dict = {}
    for r in runs:
        for e in steps.get(r["run_key"], []):
            if e["status"] != "blocked":
                continue
            repo = r["repo"] or "?"
            template = commands.get(e["command_template_id"], "") if e["command_template_id"] else ""
            for source, label, rule in deny_rules(r["repo"], cache):
                if e["rule_source"] and source != e["rule_source"]:
                    continue
                hits = rule_hits(rule, e, template)
                if hits:
                    key = (repo, guarded(rule))
                    by_rule[key][r["run_key"]].append(_ref(e))
                    rules[key][(rule, label)] += 1
                    hit[key].update(hits)
                    via[key][f"{e['tool']} {e['command_class'] or ''}".strip()] += 1
                    break
            else:
                other[(repo, e["tool"], e["command_class"] or "", e["reason"] or "a rule")][r["run_key"]].append(_ref(e))
    for key, rs in by_rule.items():
        n = sum(len(v) for v in rs.values())
        if n < 2:
            continue
        repo, what_rule = key
        what = ", ".join(h for h, _ in hit[key].most_common(3))
        kind = what_rule.split(":", 1)[0]
        calls = f"Calls that touch {what}" if kind == "file" else \
            f"Commands that run `{what}`" if kind == "Bash" else f"Calls to {what}"
        named = [f"`{rule}`" for (rule, _), _ in rules[key].most_common()]
        labels = sorted({label if label.startswith("~") else f"this repository's {label}" for rule, label in rules[key]})
        b.add("claude_md", "blocked_repeatedly", f"{repo}|rule|{what_rule}",
              f"{calls} were blocked {n} times by the deny rule{'s' if len(named) > 1 else ''} {', '.join(named)} in "
              f"{' and '.join(labels)} (via {', '.join(v for v, _ in via[key].most_common(4))}); a CLAUDE.md line can "
              "tell the agent the allowed way", rs.keys(), [x for v in rs.values() for x in v],
              repo=None if repo == "?" else repo, occurrences=n)
    for (repo, tool, cls, reason), rs in other.items():
        n = sum(len(v) for v in rs.values())
        if n >= 2:
            what = f"{tool} {cls}".strip()
            b.add("claude_md", "blocked_repeatedly", f"{repo}|{what}|{reason}",
                  f"The agent tried `{what}` {n} times and was blocked ({reason}); a CLAUDE.md line can tell it the allowed way",
                  rs.keys(), [x for v in rs.values() for x in v], repo=None if repo == "?" else repo, occurrences=n)


def you_approved(b: Builder, runs, steps) -> None:
    seen: dict[tuple, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    for r in runs:
        for e in steps.get(r["run_key"], []):
            if e["kind"] == "tool_call" and str(e["decided_by"] or "").startswith("user") and e["status"] == "ok" \
                    and e["tool"] not in ASKS_YOU:
                seen[(e["tool"], e["command_class"] or "")][r["run_key"]].append(_ref(e))
    for (tool, cls), rs in seen.items():
        n = sum(len(v) for v in rs.values())
        if n >= 2:
            what = f"{tool} {cls}".strip()
            b.add("permission", "you_approved", what, f"You approved `{what}` {n} times",
                  rs.keys(), [x for v in rs.values() for x in v], occurrences=n)


# ---------------------------------------------------------------- MCP servers you have

CONNECTED_CLIS = frozenset({"gh", "glab", "git"})  # a service's own signed-in tool, or git: already a connection
NOT_THE_AGENT = frozenset({"open"})                # opens the page in your browser, for you to look at
# Words in server names that say nothing about the service: claude.ai Notion -> notion, github-mcp-server -> github
GENERIC_SERVER_WORDS = frozenset({"mcp", "server", "servers", "remote", "official", "local", "api", "app", "the",
                                  "claude", "ai", "plugin", "connector", "tools"})
SECOND_LEVEL = frozenset({"co", "com", "org", "net", "gov", "ac", "edu"})  # bbc.co.uk -> bbc
HOST_ALIASES = {"githubusercontent": "github", "githubcopilot": "github", "githubassets": "github"}
MANAGED_MCP = (Path("/Library/Application Support/ClaudeCode/managed-mcp.json"), Path("/etc/claude-code/managed-mcp.json"))


def service_of(host: str) -> str:
    """The name a service goes by in its host: github for api.github.com, notion for www.notion.so."""
    labels = [x for x in host.lower().split(".") if x]
    if len(labels) >= 3 and len(labels[-1]) == 2 and labels[-2] in SECOND_LEVEL:
        labels = labels[:-1]
    name = labels[-2] if len(labels) >= 2 else labels[0] if labels else ""
    return HOST_ALIASES.get(name, name)


def serves(server: str, service: str, url_host: str | None = None) -> bool:
    """Whether an MCP server is for a service, by its name ("claude_ai_Notion" serves notion) or by its URL."""
    names = set(re.findall(r"[a-z0-9]+", server.lower())) - GENERIC_SERVER_WORDS
    return bool(service) and (service in names or bool(url_host) and service_of(url_host) == service)


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _servers(block, where: str, prefix: str = "") -> list[dict]:
    """Name, scope and host of each server in an mcpServers block; never its command, arguments, env or headers."""
    found = []
    for name, cfg in (block or {}).items() if isinstance(block, dict) else ():
        cfg = cfg if isinstance(cfg, dict) else {}
        url = cfg.get("url") if isinstance(cfg.get("url"), str) else ""
        host = re.sub(r"^[a-z]+://([^/:]+).*$", r"\1", url) if url else None
        transport = cfg.get("type") or ("http" if url else "stdio")
        command = Path(str(cfg.get("command"))).name if cfg.get("command") else None
        found.append({"name": f"{prefix}{name}", "where": where, "transport": transport, "url_host": host,
                      "command": command})
    return found


def mcp_setup(repo: str | None = None, cfg: dict | None = None) -> list[dict]:
    """The MCP servers and connectors Claude Code is set up with, as the files are now: yours, your claude.ai
    connectors, your enabled plugins' and your organization's, plus, for a repository, its .mcp.json and the servers
    local to it. Connectors are known only by name ("connected at least once"); servers the desktop app adds are
    in no file, so only the transcripts show them."""
    home = Path(os.environ.get("PSL_HOME") or Path.home())
    cfg = _read_json(home / ".claude.json") if cfg is None else cfg  # ~/.claude.json, when the caller read it
    found = _servers(cfg.get("mcpServers"), "user (~/.claude.json)")
    found += [{"name": n, "where": "claude.ai connector (connected at least once)", "transport": "http",
               "url_host": None, "command": None}
              for n in cfg.get("claudeAiMcpEverConnected") or [] if isinstance(n, str)]
    for path in MANAGED_MCP:
        found += _servers(_read_json(path).get("mcpServers"), "managed by your organization")
    settings = [home / ".claude" / "settings.json"] + ([Path(repo) / ".claude" / "settings.json"] if repo else [])
    enabled = {p for f in settings for p, on in (_read_json(f).get("enabledPlugins") or {}).items() if on}
    installed = _read_json(home / ".claude" / "plugins" / "installed_plugins.json").get("plugins") or {}
    for plugin in sorted(enabled):
        entries = installed.get(plugin) or []
        root = Path(entries[0].get("installPath", "")) if entries and isinstance(entries[0], dict) else None
        if not root or not root.is_dir():
            continue
        manifest = _read_json(root / ".claude-plugin" / "plugin.json").get("mcpServers")
        block = _read_json(root / manifest).get("mcpServers") if isinstance(manifest, str) else manifest
        block = block or _read_json(root / ".mcp.json").get("mcpServers")
        found += _servers(block, f"plugin {plugin}", prefix=f"plugin:{plugin.split('@')[0]}:")
    if repo:
        found += _servers(_read_json(Path(repo) / ".mcp.json").get("mcpServers"), "project (.mcp.json)")
        for proj, pc in (cfg.get("projects") or {}).items():
            if proj == repo or proj.startswith(repo.rstrip("/") + "/"):
                found += _servers((pc or {}).get("mcpServers"), f"local to {proj} (~/.claude.json)")
    return found


def reaches_around(e: dict) -> bool:
    """Whether a call that reached a host stands in for a connection the agent lacks: an HTTP client in the shell,
    or a WebFetch that failed (a sign-in wall, a private page). A WebFetch that worked read a public page, which is
    what WebFetch is for; a service's own command-line tool (gh) or git is a connection already; `open` shows you
    the page."""
    if e["tool"] == "WebFetch":
        return e["status"] == "error"
    program = (e["command_class"] or "").split(" ")[0]
    return e["tool"] == "Bash" and program not in CONNECTED_CLIS and program not in NOT_THE_AGENT


def external_host(b: Builder, runs, steps, servers_by_session: dict[str, set[str]]) -> None:
    seen: dict[str, dict[str, str]] = defaultdict(dict)
    how: dict[str, Counter] = defaultdict(Counter)
    for r in runs:
        for e in steps.get(r["run_key"], []):
            if e["kind"] != "tool_call" or not e["hosts"] or not reaches_around(e):
                continue
            for h in json.loads(e["hosts"]):
                seen[h].setdefault(r["run_key"], _ref(e))
                how[h]["WebFetch that failed" if e["tool"] == "WebFetch" else e["command_class"] or e["tool"]] += 1
    setup: dict[str | None, list[dict]] = {}
    for host, rs in sorted(seen.items(), key=lambda kv: -len(kv[1]))[:MAX_PER_SIGNAL]:
        if len(rs) < 2:
            continue
        service, via = service_of(host), ", ".join(c for c, _ in how[host].most_common(3))
        had = {k: sorted(s for s in servers_by_session.get(b.runs_by_key[k]["session_id"], ()) if serves(s, service))
               for k in rs}
        named = sorted({s for v in had.values() for s in v})
        if named:  # connected in those sessions, and the agent went around it
            b.add("claude_md", "external_host", host,
                  f"The agent reached {host} in {len(rs)} runs with {via}, though the MCP server {', '.join(named)} "
                  f"was connected in {sum(1 for v in had.values() if v)} of them; a CLAUDE.md line can tell it to "
                  "use that server", rs.keys(), rs.values())
            continue
        repos = {b.runs_by_key[k]["repo"] for k in rs}
        for repo in repos:
            setup.setdefault(repo, mcp_setup(repo))
        if any(serves(server_name(s["name"]), service, s["url_host"]) for repo in repos for s in setup[repo]):
            continue  # connected since those runs: the setup already has it
        b.add("mcp_server", "external_host", host,
              f"The agent reached {host} in {len(rs)} runs with {via}, and no MCP server or connector for it was "
              "connected", rs.keys(), rs.values())


def pasted_content(b: Builder, runs, steps) -> None:
    seen: dict[str, dict[str, str]] = defaultdict(dict)
    for r in runs:
        for e in steps.get(r["run_key"], []):
            if e["kind"] == "prompt" and (e["pasted_chars"] or 0) - (e["quoted_chars"] or 0) >= PASTED_MIN_CHARS:
                seen[r["repo"] or "?"].setdefault(r["run_key"], _ref(e))
    for repo, rs in seen.items():
        if len(rs) >= 2:
            b.add("mcp_server", "pasted_content", f"pasted|{repo}",
                  f"You pasted text from outside the session ({PASTED_MIN_CHARS}+ characters) into {len(rs)} runs; "
                  "if it comes from the same app each time, a connector could supply it", rs.keys(), rs.values(),
                  repo=None if repo == "?" else repo)


def same_delegation(b: Builder, runs, steps) -> None:
    calls = [(r, e) for r in runs for e in steps.get(r["run_key"], [])
             if e["kind"] == "tool_call" and e["tool"] in ("Agent", "Task") and e["fingerprint"]]
    uf = UnionFind(range(len(calls)))
    for i, j in combinations(range(len(calls)), 2):
        if calls[i][0]["run_key"] != calls[j][0]["run_key"] \
                and calls[i][1]["subagent_type"] == calls[j][1]["subagent_type"] \
                and similarity(calls[i][1]["fingerprint"], calls[j][1]["fingerprint"]) >= SAME_DELEGATION:
            uf.union(i, j)
    groups: dict[int, list[int]] = defaultdict(list)
    for i in range(len(calls)):
        groups[uf.find(i)].append(i)
    for root, members in sorted(groups.items(), key=lambda kv: -len(kv[1]))[:MAX_PER_SIGNAL]:
        run_keys = {calls[i][0]["run_key"] for i in members}
        if len(run_keys) >= 2:
            kind = calls[root][1]["subagent_type"] or "a subagent"
            b.add("subagent", "same_delegation", f"delegation:{_ref(calls[root][1])}",
                  f"A similar task handed to {kind} in {len(run_keys)} runs (open one to read it)",
                  [calls[i][0]["run_key"] for i in members], [_ref(calls[i][1]) for i in members])


def help_probe(template: str) -> str | None:
    """The program a command template asks for help, or None."""
    for segment in SEGMENT.split(template):
        toks = [t for t in segment.split() if not REDIRECT.match(t) and not ASSIGNMENT.fullmatch(t)]
        while toks and toks[0] in SHELL_WORDS:
            toks = toks[1:]
        if not toks or toks[0] in ("cd", "export", "set", "source", "."):
            continue
        program, args = toks[0], toks[1:]
        only = args[-1:] if len(args) == 1 or (len(args) == 2 and not args[0].startswith("-")) else []
        if "--help" in args \
                or (args and args[0] == "help" and len(args) <= 2 and program not in HELP_AS_TEXT) \
                or (only == ["-h"] and program not in HUMAN_READABLE_H):
            return program
    return None


def help_chain(b: Builder, runs, steps, commands: dict[int, str]) -> None:
    seen: dict[str, dict[str, str]] = defaultdict(dict)
    for r in runs:
        chain: list[tuple[str, str]] = []  # (program, ref) of help probes in a row for one program
        for e in steps.get(r["run_key"], []) + [None]:
            program = help_probe(commands.get(e["command_template_id"], "")) \
                if e and e["tool"] == "Bash" and e["command_template_id"] else None
            if program and (not chain or chain[0][0] == program):
                chain.append((program, _ref(e)))
                continue
            if len(chain) >= 2:
                seen[chain[0][0]].setdefault(r["run_key"], chain[0][1])
            chain = [(program, _ref(e))] if program else []
    for program, rs in seen.items():
        if len(rs) < 2:
            continue
        b.add("skill", "help_chain", f"help|{program}",
              f"The agent probed `{program} --help` repeatedly before using it, in {len(rs)} runs",
              rs.keys(), rs.values())


# ---------------------------------------------------------------- setup that stays true (#9)
#
# CLAUDE.md lines and skills go stale without anyone noticing. Three checks, all by code, each row with the exact
# one-line correction in its `fix`:
#   stale_command   a command in backticks in a CLAUDE.md line failed in STALE_MIN runs since the line was there,
#                   while the same purpose through another manager of its family worked in STALE_MIN runs
#   missing_path    a path in backticks (or a link) in your own skill or a CLAUDE.md file that exists nowhere it
#                   could mean: one row per file
#   manager_switch  a repository's lockfile belongs to one manager, the old manager's lockfile is gone, and a
#                   CLAUDE.md line still names the old one
# Below the thresholds there is no row at all: a stale line is a fact or it is not, so "Too early to tell" would
# only be noise.

# Package managers that do one job, by family: a CLAUDE.md command through one, replaced by another of its family
MANAGERS = {"npm": "js", "pnpm": "js", "yarn": "js", "bun": "js",
            "pip": "py", "pip3": "py", "uv": "py", "poetry": "py", "pipenv": "py"}
PURPOSE_ALIASES = {"i": "install", "ci": "install", "add": "install", "sync": "install", "run-script": "run"}
STALE_MIN = 2  # failed runs of the old command, and runs the replacement worked in
BACKTICKS = re.compile(r"(?<!`)`([^`\n]+)`(?!`)")
LINK_TARGET = re.compile(r"\]\(([^)\s]+)\)")
PATH_LIKE = re.compile(r"(?:~/|\.{1,2}/|/)?[\w.@+-]+(?:/[\w.@+-]+)+/?")
EXTENSION = re.compile(r"\.[A-Za-z0-9]{1,8}$")
PLAIN_EXTENSION = re.compile(r"\.[A-Za-z][A-Za-z0-9]{0,7}$")  # outside backticks: a real extension, not a number
PLACEHOLDER = re.compile(r"path/to|example|your[-_]|xxx|foo/|/foo|bar/", re.I)
MAX_FILES_INDEXED = 20000  # files listed per repository to find where a missing file moved


def manager_call(text: str) -> tuple[str, str] | None:
    """(package manager, purpose) of the first package-manager command in a shell command or template:
    `npm run build` -> (npm, build), `pnpm test` -> (pnpm, test), `uv run pytest` -> (uv, run pytest),
    `yarn` -> (yarn, install). None when it runs no package manager."""
    for segment in SEGMENT.split(text.lower()):
        toks = [t for t in segment.split() if not REDIRECT.match(t) and not ASSIGNMENT.fullmatch(t)]
        while toks and toks[0] in SHELL_WORDS:
            toks = toks[1:]
        if not toks or toks[0] not in MANAGERS:
            continue
        manager, args = toks[0], [t for t in toks[1:] if not t.startswith("-")]
        if manager == "uv" and args[:1] == ["pip"]:
            args = args[1:]
        if not args:
            return (manager, "install") if manager in ("yarn", "bun") else None
        word = PURPOSE_ALIASES.get(args[0], args[0])
        if word == "run" and len(args) > 1:
            # npm run build is build; uv run pytest is "run pytest" (only Python managers run other programs)
            return manager, (f"run {args[1]}" if MANAGERS[manager] == "py" else args[1])
        return manager, word
    return None


def _md_label(path: Path, root: str | None) -> str:
    import claude_setup
    home = claude_setup.home()
    if root:
        try:
            return str(path.relative_to(root))
        except ValueError:
            pass
    try:
        return "~/" + str(path.relative_to(home))
    except ValueError:
        return str(path)


def _md_files(repos: list[str]) -> list[tuple[str | None, Path]]:
    """(repository or None for your own, file) for every CLAUDE.md file Claude Code loads, as setup_changes reads them."""
    import claude_setup
    found: list[tuple[str | None, Path]] = [(None, f) for f in claude_setup.claude_md_files(None)]
    home = claude_setup.home().resolve()
    for repo in repos:
        p = Path(repo)
        if p.is_dir() and p.resolve() != home:
            found += [(repo, f) for f in claude_setup.claude_md_files(p, nested=(p / ".git").exists())]
    return found


def _lines(path: Path) -> list[str]:
    try:
        return path.read_text(errors="replace").splitlines()
    except OSError:
        return []


def _runs_in(runs, root: str | None, since: str = "") -> list[dict]:
    return [r for r in runs if (root is None or r["repo"] == root) and (r["start_ts"] or "") >= since]


def _manager_calls(runs, steps, commands: dict[int, str]) -> dict[str, list[tuple[str, str, str, str]]]:
    """{run_key: [(manager, purpose, status, ref)]} for each package-manager call in a run."""
    out: dict[str, list] = defaultdict(list)
    for r in runs:
        for e in steps.get(r["run_key"], []):
            if e["tool"] == "Bash" and e["command_template_id"]:
                call = manager_call(commands.get(e["command_template_id"], ""))
                if call:
                    status = "error" if e["status"] == "error" and not e["soft_error"] else e["status"]
                    out[r["run_key"]].append((*call, status, _ref(e)))
    return out


def stale_command(b: Builder, runs, steps, commands: dict[int, str], md_files, since: dict) -> dict:
    """CLAUDE.md lines whose command stopped working while another manager of its family did the same job. Returns
    {(file, line number): row key}, so a manager_switch row does not name the same line again."""
    from setup_changes import _norm, h
    calls = _manager_calls(runs, steps, commands)
    covered: dict[tuple[str, int], str] = {}
    for root, path in md_files:
        here = _runs_in(runs, root)
        for n, line in enumerate(_lines(path), 1):
            for cmd in BACKTICKS.findall(line):
                call = manager_call(cmd)
                if not call:
                    continue
                old, purpose = call
                t0 = since.get((str(path), h(_norm(line))), "")
                window = [r for r in here if (r["start_ts"] or "") >= t0]
                fails, old_ok, worked = {}, {}, defaultdict(dict)
                for r in window:
                    for m, p, status, ref in calls.get(r["run_key"], []):
                        if p != purpose or MANAGERS[m] != MANAGERS[old]:
                            continue
                        if m == old and status == "error":
                            fails.setdefault(r["run_key"], ref)
                        elif m == old and status == "ok":
                            old_ok.setdefault(r["run_key"], r["start_ts"] or "")
                        elif m != old and status == "ok":
                            worked[m].setdefault(r["run_key"], ref)
                if len(fails) < STALE_MIN or not worked:
                    continue
                new, ok = max(worked.items(), key=lambda kv: (len(kv[1]), kv[0]))
                words = set(re.findall(r"[\w-]+", line.lower()))
                if len(ok) < STALE_MIN or new in words:
                    continue  # too little evidence, or the line already names the replacement ("pnpm, not npm")
                first = min(b.runs_by_key[k]["start_ts"] or "" for k in ok)
                if any(ts >= first for ts in old_ok.values()):
                    continue  # the old command still worked after the replacement did: not stale
                replacement = re.sub(rf"(?<![\w-]){re.escape(old)}(?![\w-])", new, cmd, count=1)
                label = _md_label(path, root)
                day = min(b.runs_by_key[k]["day"] for k in ok)
                key = b.add("claude_md", "stale_command", f"stale|{path}|{cmd}",
                            f"{label} line {n} says `{cmd}`. Since {day}, `{replacement}` worked in {len(ok)} runs, "
                            f"and `{cmd}` failed in {len(fails)} runs. Change it to `{replacement}`.",
                            list(fails) + list(ok), list(fails.values()) + list(ok.values()),
                            repo=root, scope=None if root else "global")
                if key:
                    b.rows[key]["fix"] = f"a CLAUDE.md edit: in {label} line {n}, change `{cmd}` to `{replacement}`"
                    covered[(str(path), n)] = key
    return covered


def _path_tokens(line: str) -> list[str]:
    """Strings in a line that look like file paths: in backticks or a Markdown link, with a folder in them, and a
    file extension or a ./, ../, ~/ or / start; in plain text ("run scripts/release.sh"), with a folder and a file
    extension that starts with a letter. Never a URL, a glob or a placeholder."""
    found = []
    marked = BACKTICKS.findall(line) + LINK_TARGET.findall(line)
    plain = LINK_TARGET.sub(" ", BACKTICKS.sub(" ", line))
    for span, in_marks in [(s, True) for s in marked] + [(plain, False)]:
        if in_marks and "://" in span:
            continue
        for tok in span.split():
            tok = tok.strip("'\"").rstrip(",;:)") if in_marks else tok.strip("'\"()[]<>*_").rstrip(",;:.!?")
            if "://" in tok or not PATH_LIKE.fullmatch(tok) or tok.startswith("@") or PLACEHOLDER.search(tok):
                continue
            first = tok.lstrip("./~").split("/", 1)[0]
            if first in SKIP_PATH_PARTS:
                continue  # build output and dependencies come and go
            name = tok.rstrip("/").rsplit("/", 1)[-1]
            if not in_marks:
                if PLAIN_EXTENSION.search(name):
                    found.append(tok)
            elif EXTENSION.search(name) or tok.startswith(("./", "../", "~/", "/")):
                found.append(tok)
    return list(dict.fromkeys(found))


SKIP_PATH_PARTS = {"node_modules", "dist", "build", "target", ".venv", "venv", "__pycache__", "out", "tmp", "coverage"}


def _exists(tok: str, bases: list[Path]) -> bool | None:
    """Whether a path exists; None when it is not one Parkho can check (an absolute path outside your home)."""
    import claude_setup
    home = claude_setup.home()
    if tok.startswith("~/"):
        return (home / tok[2:]).exists()
    if tok.startswith("/"):
        return Path(tok).exists() if Path(tok).is_relative_to(home) else None
    return any((base / tok).exists() for base in bases)


def _moved_to(name: str, root: str | None, index: dict) -> str | None:
    """Where a file of this name is in the repository now, when exactly one is."""
    if not root:
        return None
    if root not in index:
        import claude_setup
        names: dict[str, list[str]] = defaultdict(list)
        count = 0
        for d, dirs, files in os.walk(root):
            dirs[:] = [x for x in dirs if x not in claude_setup.SKIP_DIRS and not x.startswith(".")]
            for f in files:
                names[f].append(str(Path(d, f).relative_to(root)))
            count += len(files)
            if count > MAX_FILES_INDEXED:
                break
        index[root] = names
    hits = index[root].get(name, [])
    return hits[0] if len(hits) == 1 else None


def missing_path(b: Builder, runs, steps, md_files, since: dict) -> None:
    """Paths your own skills and CLAUDE.md files name that exist nowhere: in the repository, next to the file, or in
    ~/.claude. A skill's row is a skill_edit, with the runs that loaded it; a CLAUDE.md file's, a claude_md row with
    the runs in its place since its lines were there. One row per file."""
    import claude_setup
    from setup_changes import _norm, h
    from work_profile import normalise_skill
    home_claude = claude_setup.home() / ".claude"
    repos = sorted({r["repo"] for r in runs if r["repo"]})
    files: list[tuple[str, str | None, Path]] = [("claude_md", root, f) for root, f in md_files]
    for source, f in claude_setup.skill_files([Path(r) for r in repos if Path(r).is_dir()]):
        if source == "user":
            files.append(("skill", None, f))
        elif source.startswith("project "):
            files.append(("skill", next((r for r in repos if Path(r) in f.parents), None), f))
    index: dict = {}
    for kind, root, path in files:
        bases = [path.parent] + ([Path(root)] if root else [Path(r) for r in repos]) + [home_claude]
        gone, t0 = [], None
        for n, line in enumerate(_lines(path), 1):
            for tok in _path_tokens(line):
                if _exists(tok, bases) is False:
                    gone.append((n, tok, _moved_to(Path(tok.rstrip("/")).name, root, index)))
                    t = since.get((str(path), h(_norm(line))), "")
                    t0 = t if t0 is None else min(t0, t)
        if not gone:
            continue
        label = _md_label(path, root)

        def edit(n, tok, now):
            return f"line {n}, change `{tok}` to `{now}`" if now else f"line {n}, remove or correct `{tok}`"

        if kind == "skill":
            name = normalise_skill(claude_setup.frontmatter(path).get("name") or path.parent.name) or path.parent.name
            used = [r for r in runs if name in {normalise_skill(s) for s in json.loads(r["skills"] or "[]")}
                    | {normalise_skill(r["entry_skill"])}]
            refs = [_ref(e) for r in used for e in steps.get(r["run_key"], [])
                    if e["skill"] and normalise_skill(e["skill"]) == name][:20]
            summary = "; ".join(f"Skill `{name}` refers to `{tok}` (line {n}), which no longer exists"
                                for n, tok, _ in gone[:5])
            key = b.add("skill_edit", "missing_path", f"missing|skill:{name}|{path}", summary,
                        [r["run_key"] for r in used][-20:], refs, repo=root, scope=None if root else "global")
            fix = f"an edit to skill `{name}` ({label}): " + "; ".join(edit(*g) for g in gone[:5])
        else:
            here = _runs_in(runs, root, t0 or "")[-20:]
            summary = "; ".join(f"{label} line {n} refers to `{tok}`, which no longer exists" for n, tok, _ in gone[:5])
            key = b.add("claude_md", "missing_path", f"missing|claude_md|{path}", summary, [r["run_key"] for r in here],
                        [f"{r['file_key']}:{r['opener_line']}" for r in here if r["opener_line"]],
                        repo=root, scope=None if root else "global")
            fix = f"a CLAUDE.md edit: in {label}, " + "; ".join(edit(*g) for g in gone[:5])
        if key:
            b.rows[key]["fix"] = fix
            if not root:
                b.rows[key]["repo"] = None


def manager_switch(b: Builder, runs, steps, commands: dict[int, str], md_files, covered: dict) -> None:
    """A repository whose lockfile belongs to one package manager, without the lockfile of the one its CLAUDE.md
    still names. One row per file and pair of managers; lines a stale_command row already corrects are left to it,
    and a row with none left folds into that row's `also`."""
    import work_profile
    calls = _manager_calls(runs, steps, commands)
    for root, path in md_files:
        if not root:
            continue
        locks = work_profile.lockfiles(root)
        have = set(locks.values())
        found: dict[tuple[str, str], list[tuple[int, str]]] = defaultdict(list)
        for n, line in enumerate(_lines(path), 1):
            words = set(re.findall(r"[\w-]+", line.lower()))
            for cmd in BACKTICKS.findall(line):
                call = manager_call(cmd)
                if not call or call[0] in have or call[0] not in set(work_profile.LOCKFILES.values()):
                    continue  # its own lockfile is still there, or it has none to check (pip)
                new = sorted(m for m in have if MANAGERS.get(m) == MANAGERS[call[0]] and m not in words)
                if len(new) == 1:
                    found[(call[0], new[0])].append((n, cmd))
        for (old, new), hits in found.items():
            owners = [covered[(str(path), n)] for n, _ in hits if (str(path), n) in covered]
            hits = [x for x in hits if (str(path), x[0]) not in covered] or hits
            lock = next(name for name, m in sorted(locks.items()) if m == new)
            added = work_profile.lockfile_added(root, lock)
            here = _runs_in(runs, root, added or "")[-20:]
            refs = [ref for r in here for m, _, _, ref in calls.get(r["run_key"], []) if m in (old, new)] \
                or [f"{r['file_key']}:{r['opener_line']}" for r in here if r["opener_line"]]
            lines = sorted({n for n, _ in hits})
            label = _md_label(path, root)
            where = f"line{'s' if len(lines) > 1 else ''} {', '.join(map(str, lines))}"
            cmds = ", ".join(f"`{c}`" for c in dict.fromkeys(c for _, c in hits))
            since = f" (added {added[:10]})" if added else ""
            key = b.add("claude_md", "manager_switch", f"switch|{path}|{old}>{new}",
                        f"{label} {where} name{'s' if len(lines) == 1 else ''} `{old}` ({cmds}), but the repository's "
                        f"lockfile is {lock}{since} and it has no {old} lockfile. Change `{old}` to `{new}`.",
                        [r["run_key"] for r in here], refs, repo=root)
            if not key:
                continue
            b.rows[key]["fix"] = f"a CLAUDE.md edit: in {label} {where}, change `{old}` to `{new}`"
            if owners and all((str(path), n) in covered for n in lines):
                # every line already has its stale_command row: one cause, one row
                o = b.rows[owners[0]]
                o["also"] = json.dumps(json.loads(o["also"] or "[]") + [{"key": key, "summary": b.rows[key]["summary"]}])
                del b.rows[key]


def from_workflows(b: Builder, workflows, runs_of: dict[str, list[str]]) -> None:
    for w in workflows:
        rks = runs_of.get(w["workflow_key"], [])
        if w["status"] == "Writing a skill" and w.get("route") == "struggle":
            b.add("skill", "struggle", w["workflow_key"],
                  f"A workflow that qualifies: {w['runs']} runs on {w['days']} days, struggle in {w['struggle_runs']}",
                  rks, [], workflow_key=w["workflow_key"])
        elif w["status"] == "Writing a skill" and w.get("route") == "repeated_work":
            same_request = w["grouped_by"] in ("similar requests", "similar words")
            no_edits = all(b.runs_by_key[k]["files_changed"] == 0 for k in rks if k in b.runs_by_key)
            fix_type = "slash_command" if same_request and not w.get("shared_procedure") else \
                "script" if no_edits and w.get("shared_procedure") else "skill"
            b.add(fix_type, "repeated_work", w["workflow_key"],
                  f"Work repeated in {w['runs']} runs on {w['days']} days without struggle"
                  + (f"; shared procedure: {' → '.join(json.loads(w['shared_procedure']))}" if w.get("shared_procedure") else ""),
                  rks, [], workflow_key=w["workflow_key"])
        elif w["status"] == "Has a skill" and w["struggle_runs"] >= 2:
            b.add("skill_edit", "skill_struggles", w["workflow_key"],
                  f"Runs of {w['entry_skill']} struggle in {w['struggle_runs']} of {w['runs']} runs",
                  rks, [], workflow_key=w["workflow_key"])


# ---------------------------------------------------------------- public tools worked by hand (D5)


def _what(found: dict[str, set[str]]) -> str:
    parts = []
    if found.get("commands"):
        parts.append("ran " + ", ".join(f"`{c}`" for c in sorted(found["commands"])[:3]))
    if found.get("hosts"):
        parts.append("reached " + ", ".join(sorted(found["hosts"])[:3]))
    if found.get("files"):
        parts.append("worked on " + ", ".join(sorted(found["files"])[:3]))
    return "; ".join(parts)


def _first_ref(steps: list[dict], commands: dict[int, str], found: dict[str, set[str]]) -> str | None:
    from work_profile import programs
    for e in steps:
        if e["kind"] != "tool_call":
            continue
        template = commands.get(e["command_template_id"], "") if e["command_template_id"] else ""
        hosts = set(json.loads(e["hosts"])) if e["hosts"] else set()
        files = {Path(p).name for p in (json.loads(e["paths"]) if e["paths"] else [])
                 + (json.loads(e["arg_files"]) if e["arg_files"] else [])}
        if set(programs(template)) & found.get("commands", set()) or hosts & found.get("hosts", set()) \
                or files & found.get("files", set()):
            return _ref(e)
    return None


def by_hand(b: Builder, runs, steps, commands: dict[int, str], signals: dict, entries: list[dict],
            installed: list[dict], locks: dict[str, str], public_decisions: dict[str, str], pol: dict,
            locks_ts: dict | None = None) -> dict:
    """Runs where the agent worked with a public tool or service by hand: ran its command-line tool, reached its docs
    or API, or worked on its files, matched to the catalog's entries. One row per service:
      - you have something that covers it (an entry you installed, Claude Code's bundled skill or agent, or your own
        skill or MCP server named for it) and it was used in at least half the runs: no row;
      - you have it, and it went unused: "use what you have", a CLAUDE.md line saying when to use it;
      - you have nothing for it: a public skill row with up to three reviewed entries (none you said never to, or
        removed, or that your organization's rules forbid).
    Returns the public skills for each public_skill row, best first."""
    import catalog
    paths: dict[str, set[str]] = defaultdict(set)
    for r in runs:
        for e in steps.get(r["run_key"], []):
            if e["kind"] == "tool_call":
                paths[r["run_key"]] |= set(json.loads(e["paths"]) if e["paths"] else []) \
                    | set(json.loads(e["arg_files"]) if e["arg_files"] else [])
    by_service: dict[str, dict[str, dict[str, dict]]] = defaultdict(lambda: defaultdict(dict))
    for r in runs:
        sig = signals.get(r["run_key"])
        for e in entries if sig else []:
            m = catalog.matches(e, sig, paths[r["run_key"]])
            if catalog.is_use(m):
                by_service[str(e.get("service") or e["name"]).lower()][r["run_key"]][e["id"]] = m
    ids = catalog.by_id(entries)
    installed_at = {**{(i["kind"], i["name"]): i.get("first_seen") or "" for i in installed}, **(locks_ts or {})}
    budget, used_chars = catalog.listing_budget(), catalog.listing_chars(installed)
    candidates: dict[str, list[dict]] = {}
    for service, per_run in sorted(by_service.items(), key=lambda kv: -len(kv[1]))[:MAX_PER_SIGNAL]:
        found: dict[str, set[str]] = defaultdict(set)
        for ms in per_run.values():
            for m in ms.values():
                for k in ("commands", "hosts", "files"):
                    found[k] |= set(m.get(k, []))
        refs = {rk: _first_ref(steps.get(rk, []), commands, found) for rk in per_run}
        refs = {rk: ref for rk, ref in refs.items() if ref}
        matched = {eid for ms in per_run.values() for eid in ms}
        covers: dict[tuple, dict] = {}
        for eid in sorted(matched):
            item = catalog.have(ids[eid], installed, locks)
            if item:
                covers[(item["kind"], item["name"])] = dict(item, _since=added_at(ids[eid], item, installed_at))
        for item in catalog.own_covers(service, installed):
            covers.setdefault((item["kind"], item["name"]), dict(item, _since=item.get("first_seen") or ""))
        run_keys = list(per_run)
        if covers:
            since = min(i["_since"] for i in covers.values())  # runs before you had it were not misses
            run_keys = [rk for rk in run_keys if (b.runs_by_key[rk]["start_ts"] or "") >= since]
            if not run_keys:
                continue
            used = [rk for rk in run_keys if any(catalog.used(i, signals[rk], installed) for i in covers.values())]
            if 2 * len(used) >= len(run_keys):
                continue  # covered, and used in those runs
            unused = [rk for rk in run_keys if rk not in used]
            names = ", ".join(f"{i['name']} ({i['kind'].replace('_', ' ')})" for i in covers.values())
            key = b.add("claude_md", "use_what_you_have", f"use:{service}",
                        f"The agent {_what(found)} in {len(unused)} runs without {names}, which you have and which "
                        f"covers it" + (f" (used in {len(used)} of {len(run_keys)})" if used else ""),
                        unused, [refs[k] for k in unused if k in refs])
            if key:
                b.rows[key]["fix"] = f"a CLAUDE.md line saying when to use {names}"
                b.rows[key]["_names"] = found["commands"] | found["hosts"]
            continue
        ranked = []
        for eid in matched:
            e = ids[eid]
            if (e.get("install") or {}).get("bundled") or public_decisions.get(eid) in ("never", "removed") \
                    or catalog.blocked(e, pol):
                continue
            runs_matched = sum(1 for ms in per_run.values() if eid in ms)
            packages = max((len(ms[eid].get("packages", [])) for ms in per_run.values() if eid in ms), default=0)
            ranked.append((-runs_matched, -packages, e.get("class") != "text_only", eid))
        if not ranked:
            continue
        top = [ids[x[-1]] for x in sorted(ranked)[:MAX_CANDIDATES]]
        key = b.add("public_skill", "public_tool_by_hand", f"public:{service}",
                    f"The agent {_what(found)} in {len(run_keys)} runs with no skill for it; reviewed public "
                    f"skills cover it: " + ", ".join(catalog.label(e) for e in top), run_keys, refs.values())
        if key:
            b.rows[key]["fix"] = "a public skill: " + ", ".join(catalog.label(e) for e in top)
            candidates[key] = [{"opportunity_key": key, "rank": i + 1, "entry_id": e["id"],
                                "matched_on": catalog.dumps({k: sorted(set().union(*(ms[e["id"]].get(k, []) for ms in
                                                                                      per_run.values() if e["id"] in ms)))
                                                             for k in ("commands", "hosts", "files", "packages")}),
                                "room": catalog.room(e, used_chars, budget), "class": e.get("class") or "runs_code"}
                               for i, e in enumerate(top)]
            b.rows[key]["_names"] = found["commands"] | found["hosts"]
    return candidates


def added_at(entry: dict, item: dict, installed_at: dict) -> str:
    """When you got an entry: "" for Claude Code's bundled ones (always there), else when Parkho copied it or first saw
    it installed."""
    if (entry.get("install") or {}).get("bundled"):
        return ""
    return installed_at.get(("lock", entry["id"])) or installed_at.get((item["kind"], item["name"])) or ""


UNUSED_DAYS = 30  # a public skill you added and the agent never used in this many days: an Archive proposal


def after_install(b: Builder, runs, steps, signals: dict, entries: list[dict], installed: list[dict],
                  locks: dict[str, dict], models: list[tuple[str, str]], today: str) -> dict:
    """For each public skill you added (not Claude Code's bundled ones):
      - unused for UNUSED_DAYS since you added it: an Archive proposal (it costs listing room and routing);
      - the main model changed since you added it: a re-test, one run without it, to see whether it is still needed
        (D12), capability skills named first;
      - a newer reviewed version than the one Parkho copied: an update.
    Returns the public skill each of these rows is about, as candidates."""
    import catalog
    from turns import parse_ts
    paths = {r["run_key"]: set() for r in runs}
    for r in runs:
        for e in steps.get(r["run_key"], []):
            if e["kind"] == "tool_call":
                paths[r["run_key"]] |= set(json.loads(e["paths"]) if e["paths"] else [])
    installed_at = {**{(i["kind"], i["name"]): i.get("first_seen") or "" for i in installed},
                    **{("lock", k): v["ts"] for k, v in locks.items()}}
    lock_paths = {k: v["path"] for k, v in locks.items()}
    candidates: dict[str, list[dict]] = {}
    model_now = models[-1][1] if models else None
    for e in entries:
        if (e.get("install") or {}).get("bundled"):
            continue
        item = catalog.have(e, installed, lock_paths)
        if not item:
            continue
        since = added_at(e, item, installed_at)
        need = [r["run_key"] for r in runs if catalog.is_use(catalog.matches(e, signals.get(r["run_key"], {}),
                                                                           paths.get(r["run_key"], set())))]
        after = [k for k in need if (b.runs_by_key[k]["start_ts"] or "") >= since]
        uses = [r["run_key"] for r in runs if (r["start_ts"] or "") >= since
                and catalog.used(item, signals.get(r["run_key"], {}), installed)]
        evidence = after or need
        name = catalog.label(e)
        cap = "a capability skill" if e.get("kind_of_help") == "capability" else "a preference skill"
        days = (parse_ts(today) - parse_ts(since)).days if since and parse_ts(since) else 0
        keys = []
        if not uses and days >= UNUSED_DAYS and evidence:
            keys.append(b.add("archive", "unused_public_skill", f"unused:{e['id']}",
                              f"You added {name} {days} days ago and the agent has not used it since; its need came up "
                              f"in {len(after)} runs since", evidence, []))
        before = [m for ts, m in models if ts < since][-200:]
        # the model you used most just before adding it; a tie goes to the later one, so the result never depends
        # on set order
        model_then = max(before, key=lambda m: (before.count(m), len(before) - before[::-1].index(m))) if before else None
        if model_now and model_then and model_now != model_then and evidence:
            keys.append(b.add("public_skill", "model_changed", f"model:{e['id']}:{model_now}",
                              f"The model changed from {model_then} to {model_now} since you added {name} ({cap}): "
                              "one run without it shows whether it is still needed", evidence, []))
        lock = locks.get(e["id"])
        reviewed = str((e.get("source") or {}).get("reviewed_sha") or "")
        if lock and reviewed and lock["sha"] and reviewed != lock["sha"] and evidence:
            keys.append(b.add("public_skill", "public_update", f"update:{e['id']}:{reviewed}",
                              f"A newer reviewed version of {name} is in the catalog ({reviewed[:10]}; yours is "
                              f"{lock['sha'][:10]})" + (": you changed your copy, so compare first" if lock["adapted"]
                                                        else ""), evidence, []))
        for key in filter(None, keys):
            b.rows[key]["fix"] = {"unused_public_skill": f"an Archive of {name}: switch it off and set it aside (restorable)",
                                  "model_changed": f"a re-test of {name}: one run without it",
                                  "public_update": f"an update of {name} to the reviewed version"}[b.rows[key]["signal"]]
            candidates[key] = [{"opportunity_key": key, "rank": 1, "entry_id": e["id"], "matched_on": "{}",
                                "room": "ok", "class": e.get("class") or "runs_code"}]
    return candidates


def merge_into_public(b: Builder) -> None:
    """A help chain for a program, or a host reached around a missing connection, that a public tool row already
    names is that row's need: fold it in and name it in `also`, so the cheaper, broader fix is read once."""
    public = {k: r for k, r in b.rows.items() if r["signal"] in ("public_tool_by_hand", "use_what_you_have")}
    for key, row in list(b.rows.items()):
        if row["signal"] not in ("help_chain", "external_host"):
            continue
        subject = row["subject"].split("|", 1)[-1]
        mine = set(json.loads(row["run_keys"]))
        for pkey, p in public.items():
            names = p.get("_names") or set()
            if subject in names and mine & set(json.loads(p["run_keys"])):
                p["also"] = json.dumps(json.loads(p["also"] or "[]") + [{"key": key, "summary": row["summary"]}])
                del b.rows[key]
                break


def merge_shared_causes(b: Builder) -> None:
    """A struggling workflow and a recurring error that sits in most of its struggling runs are one cause. The error's
    row stays (a CLAUDE.md line is cheaper than a skill or a skill edit, and outlives a plugin update); the workflow
    row folds into it and is named in `also`."""
    for wkey, w in list(b.rows.items()):
        if w["signal"] not in ("skill_struggles", "struggle"):
            continue
        struggling = {k for k in json.loads(w["run_keys"]) if b.runs_by_key[k].get("struggle")}
        best = None
        for ekey, e in b.rows.items():
            if e["signal"] != "recurring_error":
                continue
            e_runs = set(json.loads(e["run_keys"]))
            inside = len(e_runs & struggling)
            if inside >= 2 and inside >= MERGE_STRUGGLE_SHARE * len(struggling) \
                    and inside >= MERGE_ERROR_SHARE * len(e_runs) and (best is None or inside > best[1]):
                best = (ekey, inside)
        if not best:
            continue
        e = b.rows[best[0]]
        name = w["workflow_key"][len("skill:"):] if w["workflow_key"].startswith("skill:") else "one workflow"
        e["workflow_key"] = w["workflow_key"]
        e["summary"] = (f"In {best[1]} of the {len(struggling)} struggling runs of {name}: "
                        f"{e['summary'][:1].lower()}{e['summary'][1:]}")[:400]
        e["also"] = json.dumps(json.loads(e["also"] or "[]") + [{"key": wkey, "summary": w["summary"]}])
        del b.rows[wkey]


# ---------------------------------------------------------------- matchers: runs a fix should affect (Eval 2)
#
# After a fix, the rows' own evidence often stops (the error no longer happens), so a matcher finds the runs where
# the problem *could* happen: the same commands, the same request, the same calls in the same repository. Each
# matcher is `MATCHERS[signal](run, run_steps, ctx) -> bool`, with ctx built once per fix by `match_context` from
# the opportunity's subject and the runs it was seen in. Signals with no matcher (the catalog's public tool rows,
# after-install rows, the scorecard's own rows) are compared broadly, on every run in the scope.


def _calls(es: list[dict]) -> set[tuple[str, str]]:
    return {(e["tool"] or "", e["command_class"] or "") for e in es}


def _is_family(e: dict, family: str, errors: dict[int, str]) -> bool:
    return e["status"] == "error" and not e["soft_error"] and bool(e["error_template_id"]) \
        and error_family(errors.get(e["error_template_id"], "")) == family


def match_context(signal: str, subject: str, repo: str | None, run_keys: list[str], runs_by_key: dict[str, dict],
                  steps: dict[str, list[dict]], commands: dict[int, str], errors: dict[int, str]) -> dict | None:
    """What a signal's matcher needs, from the opportunity's subject and the runs it was seen in. None when the
    signal has no matcher."""
    if signal not in MATCHERS:
        return None
    seen = [runs_by_key[k] for k in run_keys if k in runs_by_key]
    ctx: dict = {"signal": signal, "subject": subject, "errors": errors,
                 "repos": {r["repo"] for r in seen} | ({repo} if repo else set()),
                 "fingerprints": [r["fingerprint"] for r in seen if r["fingerprint"]]}
    evs = [e for r in seen for e in steps.get(r["run_key"], [])]
    if signal == "recurring_error":
        ctx["family"] = subject
        ctx["calls"] = _calls(e for e in evs if _is_family(e, subject, errors))
    elif signal == "blocked_repeatedly":
        ctx["calls"] = _calls(e for e in evs if e["status"] == "blocked")
    elif signal == "same_commands":
        ids = {t: i for i, t in commands.items()}
        ctx["templates"] = {ids[t] for t in subject.split(" → ") if t in ids}
    elif signal in ("after_edit", "early_read", "pasted_content"):
        head = subject.removeprefix("pasted|").split("|", 1)[0]
        ctx["repos"] = {None if head == "?" else head}
    elif signal in ("repeated_instruction", "same_delegation"):
        ref = subject.split(":", 1)[1]
        root = next((e for e in evs if _ref(e) == ref), None)
        ctx["said"] = [root["fingerprint"]] if root and root["fingerprint"] else []
        ctx["subagent_type"] = root["subagent_type"] if root else None
    elif signal == "you_approved":
        tool, _, cls = subject.partition(" ")
        ctx["calls"] = {(tool, cls)}
    elif signal == "external_host":
        ctx["host"], ctx["service"] = subject, service_of(subject)
    elif signal == "help_chain":
        ctx["program"] = subject.removeprefix("help|")
    elif signal in ("struggle", "repeated_work", "skill_struggles"):
        ctx["skill"] = subject[len("skill:"):] if subject.startswith("skill:") else None
    elif signal in ("stale_command", "manager_switch"):
        # stale|<file>|<command>: that job through any manager of its family; switch|<file>|<old>><new>: any call
        # of the family
        tail = subject.split("|", 2)[2]
        call = manager_call(tail) if signal == "stale_command" else (tail.split(">", 1)[0], None)
        family = MANAGERS.get(call[0]) if call else None
        ctx["templates"] = {i for i, t in commands.items()
                            for c in [manager_call(t)] if c and family and MANAGERS[c[0]] == family
                            and (call[1] is None or c[1] == call[1])}
    elif signal == "missing_path":
        what = subject.split("|", 2)[1]
        ctx["skill"] = what[len("skill:"):] if what.startswith("skill:") else None
    return ctx


def _similar(fp: str | None, fps: list[str], at: float) -> bool:
    return bool(fp) and any(similarity(fp, f) >= at for f in fps)


def _in_repos(run: dict, ctx: dict) -> bool:
    return run["repo"] in ctx["repos"]


def _match_repo(run, es, ctx) -> bool:
    return _in_repos(run, ctx)


def _match_calls(run, es, ctx) -> bool:
    return _in_repos(run, ctx) and bool(_calls(es) & ctx["calls"])


def _match_error(run, es, ctx) -> bool:
    return _in_repos(run, ctx) and (bool(_calls(es) & ctx["calls"])
                                    or any(_is_family(e, ctx["family"], ctx["errors"]) for e in es))


def _match_commands(run, es, ctx) -> bool:
    return any(e["tool"] == "Bash" and e["command_template_id"] in ctx["templates"] for e in es)


def _match_request(run, es, ctx) -> bool:
    return _similar(run["fingerprint"], ctx["fingerprints"], SAME_REQUEST)


def _match_edit(run, es, ctx) -> bool:
    return _in_repos(run, ctx) and any(e["tool"] in EDIT_TOOLS for e in es)


def _match_approved(run, es, ctx) -> bool:
    return bool(_calls(es) & ctx["calls"])


def _match_host(run, es, ctx) -> bool:
    return any(ctx["host"] in (json.loads(e["hosts"]) if e["hosts"] else []) for e in es) \
        or any(str(e["tool"] or "").startswith("mcp__") and serves(server_name(e["tool"].split("__")[1]), ctx["service"])
               for e in es)


def _match_delegation(run, es, ctx) -> bool:
    return any(e["tool"] in ("Agent", "Task") and e["subagent_type"] == ctx["subagent_type"]
               and _similar(e["fingerprint"], ctx["said"], SAME_DELEGATION) for e in es)


def _match_help(run, es, ctx) -> bool:
    return any(e["tool"] == "Bash" and (e["command_class"] or "").split(" ")[0] == ctx["program"] for e in es)


def _match_workflow(run, es, ctx) -> bool:
    skill = ctx.get("skill")
    return run.get("workflow_key") == ctx["subject"] \
        or bool(skill) and (run["entry_skill"] == skill or skill in json.loads(run["skills"] or "[]")) \
        or _similar(run["fingerprint"], ctx["fingerprints"], SAME_REQUEST)


def _match_manager(run, es, ctx) -> bool:
    return _in_repos(run, ctx) and any(e["tool"] == "Bash" and e["command_template_id"] in ctx["templates"] for e in es)


def _match_missing(run, es, ctx) -> bool:
    from work_profile import normalise_skill
    if ctx["skill"]:
        return ctx["skill"] in {normalise_skill(s) for s in json.loads(run["skills"] or "[]")} \
            | {normalise_skill(run["entry_skill"])}
    return _in_repos(run, ctx)


MATCHERS = {
    "recurring_error": _match_error,       # ran the calls that hit the error, in its repositories
    "blocked_repeatedly": _match_calls,    # tried the calls that were blocked, in its repositories
    "same_commands": _match_commands,      # ran any of the commands
    "same_request": _match_request,        # the same request
    "after_edit": _match_edit,             # edited files in the repository
    "early_read": _match_repo,             # worked in the repository
    "pasted_content": _match_repo,
    "repeated_instruction": _match_repo,
    "you_approved": _match_approved,       # made the same kind of call
    "external_host": _match_host,          # reached the host, or used an MCP server for its service
    "same_delegation": _match_delegation,  # handed the same task to the same kind of subagent
    "help_chain": _match_help,             # ran the program
    "struggle": _match_workflow,           # the workflow: its skill, or its request
    "repeated_work": _match_workflow,
    "skill_struggles": _match_workflow,
    "stale_command": _match_manager,       # ran that command's job through any manager of its family, in its places
    "manager_switch": _match_manager,      # ran any manager of the family in the repository
    "missing_path": _match_missing,        # loaded the skill; for a CLAUDE.md file, worked in its repository
}


def detect(runs: list[dict], steps: dict[str, list[dict]], commands: dict[int, str], errors: dict[int, str],
           workflows: list[dict], runs_of: dict[str, list[str]],
           servers_by_session: dict[str, set[str]] | None = None, *, signals: dict | None = None,
           entries: list[dict] | None = None, installed: list[dict] | None = None, locks: dict | None = None,
           public_decisions: dict[str, str] | None = None, pol: dict | None = None,
           models: list[tuple[str, str]] | None = None, today: str = "",
           line_times: dict | None = None) -> tuple[list[dict], list[dict]]:
    """Every opportunity code can see, and the public skills for each public_skill row. `runs` exclude the
    investigating agent's own runs and Claude Code's own commands; `servers_by_session` holds the MCP servers each
    session could call; `signals` what each run used (work_profile.run_signals); `entries` the catalog;
    `line_times` since when each CLAUDE.md line is there (setup_changes.line_times): with it, the stale setup checks
    (#9) run."""
    b = Builder({r["run_key"]: r for r in runs})
    same_commands(b, runs, steps, commands)
    same_request(b, runs)
    after_edit(b, runs, steps)
    early_read(b, runs, steps)
    recurring_error(b, runs, steps, errors)
    repeated_instruction(b, runs, steps)
    blocked_repeatedly(b, runs, steps, commands)
    you_approved(b, runs, steps)
    external_host(b, runs, steps, servers_by_session or {})
    pasted_content(b, runs, steps)
    same_delegation(b, runs, steps)
    help_chain(b, runs, steps, commands)
    if line_times is not None:
        md_files = _md_files(sorted({r["repo"] for r in runs if r["repo"]}))
        covered = stale_command(b, runs, steps, commands, md_files, line_times)
        missing_path(b, runs, steps, md_files, line_times)
        manager_switch(b, runs, steps, commands, md_files, covered)
    candidates: dict[str, list[dict]] = {}
    if signals is not None:  # locks: entry id -> its lock row
        lock_rows = locks or {}
        candidates = by_hand(b, runs, steps, commands, signals, entries or [], installed or [],
                             {k: v["path"] for k, v in lock_rows.items()}, public_decisions or {}, pol or {},
                             {("lock", k): v["ts"] for k, v in lock_rows.items()})
        candidates.update(after_install(b, runs, steps, signals, entries or [], installed or [], lock_rows,
                                        models or [], today))
    merge_into_public(b)
    from_workflows(b, workflows, runs_of)
    merge_shared_causes(b)
    rows = list(b.rows.values())
    for r in rows:
        r.pop("_names", None)
    return rows, [c for key, cs in candidates.items() if key in b.rows for c in cs]
