"""L4 to L6 from L0 to L3, by code only: sessions and tasks, runs, workflows.

    L4 session, task   roll-ups of turns per session, and per repository + branch
    L5 run             one request of yours plus the follow-ups that continue it, with its signature and struggle
    L6 workflow        runs grouped by the same starting skill, a near-identical request, or the same
                       distinctive commands in the same repository; then the qualifying rules and a status

Everything is rebuilt in full after each ingest. That is cheap (hundreds of turns) and keeps global facts,
such as your usual number of errors per run, consistent. The pure functions take plain dicts so they can
be tested without a database; rebuild() reads the rows and writes the tables.

The thresholds are starting values from the Identify report, not validated cut-offs.
"""
from __future__ import annotations

import json
import re
import statistics
import subprocess
from collections import Counter, defaultdict
from datetime import datetime, timezone
from itertools import combinations
from pathlib import Path

import units
import work_profile
import work_type
from extract import opens_pr, server_of_tool, similarity, word_overlap
from lessons import git_root  # noqa: F401 (rollup.git_root: the hook needs it without importing rollup)
from turns import parse_ts

# L5: what starts a run
FOLLOW_UP_MAX_WORDS = 5  # a prompt this short ("yes", "go on", "do it") continues the run before it
# L6: what links two runs
SIMILAR_REQUEST = 0.5    # estimated overlap of the requests' 3-word shingles
SIMILAR_COMMANDS = 0.6   # overlap of the distinctive command classes, same repository
MIN_SHARED_COMMANDS = 2
SIMILAR_WORDS = 0.6      # share of the shorter request's meaningful words found in the other (agent-autolearn's
MIN_SHARED_WORDS = 5     # overlap coefficient), and how many meaningful words the shorter request needs
# A group linked only by the words of its requests must also act alike: a distinctive command, or a file read or
# edited, in this share of its runs. Otherwise it stays "Too early to tell" (talk about one topic is not one task).
SHARED_ACTION_SHARE = 0.5
UNPROVEN_GROUP = "linked only by the words of the requests: no command or file in half the runs"
GENERIC_COMMANDS = frozenset({
    "ls", "cat", "grep", "rg", "find", "head", "tail", "sed", "awk", "wc", "echo", "printf", "pwd", "cd", "for",
    "while", "if", "which", "sort", "uniq", "test", "[", "true", "stat", "file", "date", "sleep", "command", "xargs",
    "cut", "tr", "jq", "du", "df", "mkdir", "cp", "mv", "rm", "touch", "open", "python3", "python", "node",
})
# L6: qualifying rules (Identify report: 3 runs on 2 days, a part that changes, 3+ steps, 30 s+, struggle in 2 runs)
MIN_RUNS = 3
MIN_DAYS = 2
MIN_MEDIAN_STEPS = 3
MIN_MEDIAN_ACTIVE_S = 30
MIN_STRUGGLE_RUNS = 2
ERROR_CHAIN = 3          # this many errors in a row before anything succeeds is a struggle sign (agent-autolearn)
# L6: the repeated-work route (no struggle needed): a repeated request, or a shared procedure, that is worth saving
PROCEDURE_SHARE = 0.6    # share of runs that contain the same sequence of 3+ distinctive commands
MIN_DISCOVERY_STEPS = 3  # median tool calls before the first edit: the agent finding its way each time
MIN_TYPED_WORDS = 15     # median words of the request: you typing it each time
# Commands that check work (tests, lint, format, types, build)
CHECKS = re.compile(r"test|lint|fmt|format|prettier|eslint|ruff|black|mypy|pyright|tsc|typecheck|check|vitest|jest|"
                    r"pytest|build|clippy")
EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})

# The MCP prompts in mcp_server.py (Claude Code shows them as /mcp__<server>__<prompt>); their runs are the agent's
INVESTIGATE_PROMPTS = ("investigate_workflow", "__investigate", "__create_fix",
                       ":check-opportunities", ":apply-fix")  # and the plugin's own commands

STATUS_HAS_SKILL = "Has a skill"
STATUS_WRITING = "Writing a skill"  # qualifies; Create would take it from here (not built)
STATUS_NOT_WORTH = "Not worth a skill"
STATUS_TOO_EARLY = "Too early to tell"


# ---------------------------------------------------------------- helpers


def local_day(ts: str | None) -> str:
    t = parse_ts(ts)
    return t.astimezone().date().isoformat() if t else "unknown"


def jaccard(a: set, b: set) -> float:
    return len(a & b) / len(a | b) if a | b else 0.0


def start_commit(conn, repo: str | None, branch: str | None, ts: str | None) -> tuple[str | None, str | None]:
    """The commit a run most likely started from: the newest commit on its branch (else on any branch) made
    before the run began. Approximate, since a transcript does not record the checked-out commit. Cached in
    git_cache, so git runs once per run."""
    if not repo or not ts or not (Path(repo) / ".git").exists():
        return None, None
    key = f"{repo}|{branch}|{ts}"
    row = conn.execute("SELECT commit_sha, basis FROM git_cache WHERE key = ?", (key,)).fetchone()
    if row:
        return row[0], row[1]
    when = parse_ts(ts).strftime("%Y-%m-%d %H:%M:%S %z")
    sha = basis = None
    for ref, label in ([(branch, "branch")] if branch and branch != "HEAD" else []) + [("--all", "any branch")]:
        try:
            out = subprocess.run(["git", "-C", repo, "rev-list", "-1", f"--before={when}", ref],
                                 capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            break
        if out.returncode == 0 and out.stdout.strip():
            sha, basis = out.stdout.strip()[:40], label
            break
    conn.execute("INSERT OR REPLACE INTO git_cache (key, commit_sha, basis) VALUES (?, ?, ?)", (key, sha, basis))
    return sha, basis


def run_facts(steps: list[dict], main_file: str, commands: dict[int, str]) -> tuple[dict, list[int]]:
    """Facts from a run's tool calls in order: error chains, how it ended, how long before the first edit, and
    its sequence of distinctive commands (for finding a shared procedure)."""
    calls = [e for e in steps if e["kind"] == "tool_call"]
    chains, longest, current = 0, 0, defaultdict(int)
    for e in calls:
        hard = e["status"] == "error" and not e["soft_error"]
        current[e["file_key"]] = current[e["file_key"]] + 1 if hard else 0
        if current[e["file_key"]] == ERROR_CHAIN:
            chains += 1
        longest = max(longest, current[e["file_key"]])
    ok = [e for e in calls if e["status"] == "ok"]
    checks = [e for e in calls if e["tool"] == "Bash" and CHECKS.search(e["command_class"] or "")
              and e["status"] in ("ok", "error")]
    main_calls = [e for e in calls if e["file_key"] == main_file]
    first_edit = next((i for i, e in enumerate(main_calls) if e["tool"] in EDIT_TOOLS), None)
    changed = {p for e in ok if e["tool"] in EDIT_TOOLS for p in (json.loads(e["paths"]) if e["paths"] else [])}
    seq: list[int] = []
    for e in calls:
        if e["tool"] == "Bash" and e["command_template_id"] and e["command_class"] \
                and e["command_class"] not in GENERIC_COMMANDS and e["command_class"].split(" ")[0] not in GENERIC_COMMANDS:
            if not seq or seq[-1] != e["command_template_id"]:
                seq.append(e["command_template_id"])
    facts = {
        "error_chains": chains, "longest_error_chain": longest,
        "steps_before_edit": first_edit,
        "commits_made": sum(1 for e in ok if e["command_class"] == "git commit"),
        "pushed": int(any(e["command_class"] == "git push" for e in ok)),
        "pr_created": int(any(opens_pr(commands.get(e["command_template_id"])) for e in ok)),
        "files_changed": len(changed),
        "last_check": checks[-1]["command_class"] if checks else None,
        "last_check_ok": (int(checks[-1]["status"] == "ok") if checks else None),
    }
    return facts, seq


def shared_procedure(seqs: list[list[int]]) -> tuple[tuple, int]:
    """The sequence of 3 to 5 distinctive commands found in the most runs (longer wins a tie), and in how many."""
    best: tuple = ()
    best_n = 0
    for n in (5, 4, 3):
        counts: Counter = Counter()
        for s in seqs:
            counts.update({tuple(s[i:i + n]) for i in range(len(s) - n + 1)})
        if counts:
            gram, c = max(counts.items(), key=lambda kv: (kv[1], kv[0]))
            if c > best_n:
                best, best_n = gram, c
    return best, best_n


# ---------------------------------------------------------------- L5: runs


def starts_run(turn: dict, opener: dict | None) -> bool:
    """A slash command, or a prompt longer than a follow-up that you typed (not a clicked suggestion)."""
    if turn["opened_by"] == "slash":
        return True
    if turn["opened_by"] != "prompt" or not opener:
        return False
    return not opener.get("via_button") and (opener.get("words") or 0) > FOLLOW_UP_MAX_WORDS


def segment_runs(turns: list[dict], openers: dict) -> list[list[dict]]:
    """Splits one main file's turns (ordered by seq) into runs."""
    runs: list[list[dict]] = []
    for t in turns:
        opener = openers.get((t["file_key"], t["opener_line"]))
        if not runs or starts_run(t, opener):
            runs.append([t])
        else:
            runs[-1].append(t)
    return runs


def build_run(session_id: str, main: list[dict], subs: list[dict], openers: dict, errors: list[dict],
              tool_counts: Counter, areas: set, repo: str | None, facts: dict | None = None) -> dict:
    """One run's row from its main-file turns, the subagent turns it started, and their failed calls."""
    first = main[0]
    opener = openers.get((first["file_key"], first["opener_line"])) or {}
    every = main + subs
    skills: list[str] = []
    for t in every:
        for s in json.loads(t["skills"]) if t["skills"] else []:
            if s not in skills and not work_profile.is_builtin(s):  # /plugin, /model: Claude Code's own commands
                skills.append(s)
    seq: list[str] = []
    for t in main:
        for c in json.loads(t["command_seq"]) if t["command_seq"] else []:
            if not seq or seq[-1] != c:
                seq.append(c)
    commands = {c for t in every for c in (json.loads(t["command_seq"]) if t["command_seq"] else [])}
    hard = [e for e in errors if not e["soft_error"]]
    templates = Counter(e["error_template_id"] for e in hard if e["error_template_id"])
    calls = Counter(e["input_hash"] for e in hard if e["input_hash"])
    run = {
        "run_key": f"{session_id}@{first['seq']}", "session_id": session_id, "file_key": first["file_key"],
        "first_seq": first["seq"], "last_seq": main[-1]["seq"], "opener_line": first["opener_line"],
        "opened_by": first["opened_by"],
        "entry_skill": opener.get("skill") if first["opened_by"] == "slash" and not work_profile.is_builtin(
            opener.get("skill")) else None,
        "skills": json.dumps(skills) if skills else None,
        "fingerprint": opener.get("fingerprint"), "word_hashes": opener.get("word_hashes"),
        "request_words": opener.get("words"),
        # pasted from outside the session: quoting the agent's own replies back to it is not outside help
        "pasted_chars": max(0, (opener.get("pasted_chars") or 0) - (opener.get("quoted_chars") or 0)),
        "day": local_day(first["start_ts"]),
        "start_ts": min((t["start_ts"] for t in main if t["start_ts"]), default=None),
        "end_ts": max((t["end_ts"] for t in main if t["end_ts"]), default=None),
        "active_s": sum(t["active_s"] or 0 for t in main),
        "turns": len(main),
        "tool_calls": sum(t["tool_calls"] for t in every),
        "errors": sum(t["errors"] for t in every),
        "soft_errors": sum(t["soft_errors"] for t in every),
        "same_error_again": sum(1 for n in templates.values() if n >= 2),
        "same_call_failed_again": sum(1 for n in calls.values() if n >= 2),
        "blocked": sum(t["blocked"] for t in every),
        "rejected_by_you": sum(t["rejected_by_you"] for t in main),
        "interrupts": sum(t["interrupts"] for t in main),
        "own_commands": sum(t["own_commands"] for t in main),
        "asked_again": sum(1 for t in main if t["asked_again_of"]),
        "approved_by_you": sum(t["approved_by_you"] for t in every),  # a subagent's prompt asks you too
        **run_cost([]),
        "subagents": sum(t["subagents"] for t in main),
        "subagent_tool_calls": sum(t["tool_calls"] for t in subs),
        "repo": repo,
        "area": json.dumps(sorted(areas)[:10]) if areas else None,
        "command_set": json.dumps(sorted(commands - GENERIC_COMMANDS)) if commands - GENERIC_COMMANDS else None,
        "command_seq": json.dumps(seq[:20]) if seq else None,
        "tools": json.dumps(dict(tool_counts.most_common())) if tool_counts else None,
        "error_templates": json.dumps(sorted(templates)) if templates else None,
        "investigation": int(opener.get("origin") == "investigation"
                             or str(opener.get("skill") or "").endswith(INVESTIGATE_PROMPTS)),
        **(facts or {"error_chains": 0, "longest_error_chain": 0, "steps_before_edit": None, "commits_made": 0,
                     "pushed": 0, "pr_created": 0, "files_changed": 0, "last_check": None, "last_check_ok": None}),
    }
    run["step_ins"] = units.step_ins(run)
    return run


def run_cost(requests: list[tuple], prices: dict | None = None) -> dict:
    """A run's token split and cost at API prices from its (model, split, mode) requests: cost_usd covers the
    requests with a price (None when none has one), unpriced_tokens the rest."""
    t = units.tally(requests, prices)
    s = t["split"]
    priced_any = t["tokens"] > t["unpriced_tokens"]
    return {"tokens_input": s["input"], "tokens_cache_write": s["cache_write_5m"] + s["cache_write_1h"],
            "tokens_cache_read": s["cache_read"], "tokens_output": s["output"],
            "cost_usd": round(t["dollars"], 6) if priced_any or not t["tokens"] else None,
            "unpriced_tokens": t["unpriced_tokens"]}


def mark_struggle(runs: list[dict]) -> float:
    """Sets struggle and its reasons on each run. Errors count when above your usual (the median of runs with
    tool calls), so a run is not marked for the errors every run has. Returns that median."""
    usual = statistics.median([r["errors"] for r in runs if r["tool_calls"] and not r["investigation"]] or [0])
    for r in runs:
        reasons = []
        if r["errors"] > usual and r["errors"] >= 2:
            reasons.append(f"{r['errors']} errors (usual {usual:g})")
        if r.get("error_chains"):
            reasons.append(f"{ERROR_CHAIN}+ errors in a row ×{r['error_chains']}")
        for col, label in (("same_error_again", "same error again"), ("same_call_failed_again", "same call failed again"),
                           ("rejected_by_you", "you said no"), ("interrupts", "you interrupted"),
                           ("own_commands", "you ran commands yourself"), ("asked_again", "you asked again")):
            if r[col]:
                reasons.append(f"{label} ×{r[col]}")
        r["struggle"] = int(bool(reasons))
        r["struggle_reasons"] = json.dumps(reasons) if reasons else None
    return usual


# ---------------------------------------------------------------- L6: workflows


class UnionFind:
    def __init__(self, keys) -> None:
        self.parent = {k: k for k in keys}

    def find(self, k):
        while self.parent[k] != k:
            self.parent[k] = self.parent[self.parent[k]]
            k = self.parent[k]
        return k

    def union(self, a, b) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[max(ra, rb)] = min(ra, rb)


def builtin_run(r: dict) -> bool:
    """A run opened by one of Claude Code's own commands (/plugin, /model): settings, not work for the agent."""
    return r["opened_by"] == "slash" and not r["entry_skill"]


def link_runs(runs: list[dict]) -> tuple[list[list[dict]], dict[str, str]]:
    """Groups runs: the same starting skill; otherwise near-identical requests, or the same distinctive commands
    in the same repository. Returns the groups of 2+ runs and how each run was linked."""
    groups: dict[str, list[dict]] = defaultdict(list)
    how: dict[str, str] = {}
    rest = []
    for r in runs:
        if r["investigation"] or builtin_run(r):
            continue  # the agent's own investigations, and Claude Code's own commands, are never your repeated work
        if r["entry_skill"]:
            groups[f"skill:{r['entry_skill']}"].append(r)
            how[r["run_key"]] = "same skill"
        else:
            rest.append(r)
    uf = UnionFind(r["run_key"] for r in rest)
    for a, b in combinations(rest, 2):
        if (a["request_words"] or 0) > FOLLOW_UP_MAX_WORDS and (b["request_words"] or 0) > FOLLOW_UP_MAX_WORDS \
                and similarity(a["fingerprint"], b["fingerprint"]) >= SIMILAR_REQUEST:
            uf.union(a["run_key"], b["run_key"])
            how.setdefault(a["run_key"], "similar request")
            how.setdefault(b["run_key"], "similar request")
            continue
        overlap, shorter = word_overlap(a.get("word_hashes"), b.get("word_hashes"))
        if shorter >= MIN_SHARED_WORDS and overlap >= SIMILAR_WORDS:
            uf.union(a["run_key"], b["run_key"])
            how.setdefault(a["run_key"], "similar words")
            how.setdefault(b["run_key"], "similar words")
            continue
        ca = set(json.loads(a["command_set"])) if a["command_set"] else set()
        cb = set(json.loads(b["command_set"])) if b["command_set"] else set()
        if a["repo"] and a["repo"] == b["repo"] and len(ca & cb) >= MIN_SHARED_COMMANDS \
                and jaccard(ca, cb) >= SIMILAR_COMMANDS:
            uf.union(a["run_key"], b["run_key"])
            how.setdefault(a["run_key"], "similar commands")
            how.setdefault(b["run_key"], "similar commands")
    for r in rest:
        groups[uf.find(r["run_key"])].append(r)
    result = [sorted(g, key=lambda r: (r["start_ts"] or "", r["run_key"])) for g in groups.values() if len(g) >= 2]
    return result, how


def acts_alike(group: list[dict], touched: dict[str, set[str]] | None, procedure_share: float) -> bool:
    """Whether a group's runs do the same thing: a shared procedure, or a distinctive command or a file in at
    least half of them (and in two runs at least)."""
    if procedure_share >= PROCEDURE_SHARE:
        return True
    need = max(2, SHARED_ACTION_SHARE * len(group))
    cmds = Counter(c for r in group for c in (json.loads(r["command_set"]) if r["command_set"] else []))
    files = Counter(p for r in group for p in (touched or {}).get(r["run_key"], ()))
    return any(n >= need for n in cmds.values()) or any(n >= need for n in files.values())


def build_workflow(group: list[dict], how: dict[str, str], procedures: dict[str, list[int]] | None = None,
                   commands: dict[int, str] | None = None, touched: dict[str, set[str]] | None = None) -> dict:
    first = group[0]
    entry = first["entry_skill"] if all(r["entry_skill"] == first["entry_skill"] for r in group) else None
    kinds = {how.get(r["run_key"], "") for r in group} - {""}
    grouped_by = "same skill" if entry else (
        "mixed" if len(kinds) > 1 else next(iter(kinds), "similar request").replace("request", "requests"))
    times = [parse_ts(r["start_ts"]) for r in group if r["start_ts"]]
    span_days = (max(times) - min(times)).total_seconds() / 86400 if len(times) > 1 else 0
    struggle_runs = sum(r["struggle"] for r in group)
    help_runs = sum(1 for r in group if r["pasted_chars"])
    median_active = statistics.median(r["active_s"] for r in group)
    median_calls = statistics.median(r["tool_calls"] for r in group)
    fps = [r["fingerprint"] for r in group if r["fingerprint"]]
    varies = int(any(similarity(a, b) < 1.0 for a, b in combinations(fps, 2)))
    command_runs = Counter(c for r in group for c in (json.loads(r["command_set"]) if r["command_set"] else []))
    error_runs = Counter(t for r in group for t in (json.loads(r["error_templates"]) if r["error_templates"] else []))
    days = len({r["day"] for r in group})
    unmet = []
    if len(group) < MIN_RUNS:
        unmet.append(f"runs {len(group)} < {MIN_RUNS}")
    if days < MIN_DAYS:
        unmet.append(f"days {days} < {MIN_DAYS}")
    if not varies:
        unmet.append("the request never changes")
    if median_calls < MIN_MEDIAN_STEPS:
        unmet.append(f"median steps {median_calls:g} < {MIN_MEDIAN_STEPS}")
    if median_active < MIN_MEDIAN_ACTIVE_S:
        unmet.append(f"median active {median_active:g}s < {MIN_MEDIAN_ACTIVE_S}s")
    if struggle_runs + help_runs < MIN_STRUGGLE_RUNS:
        unmet.append(f"struggle or pasted help in {struggle_runs + help_runs} runs < {MIN_STRUGGLE_RUNS}")
    # The repeated-work route: worth a fix without struggle when the work repeats and there is effort to save
    proc, proc_runs = shared_procedure([(procedures or {}).get(r["run_key"], []) for r in group])
    procedure_share = proc_runs / len(group) if proc else 0.0
    same_request = bool(kinds & {"similar request", "similar words"})
    explore = [r["steps_before_edit"] for r in group if r.get("steps_before_edit") is not None]
    median_explore = statistics.median(explore) if explore else None
    median_words = statistics.median(r["request_words"] or 0 for r in group)
    unmet_rw = [u for u in unmet if u.startswith(("runs ", "days ", "median steps", "median active"))]
    if not same_request and procedure_share < PROCEDURE_SHARE:
        unmet_rw.append(f"no repeated request, and the shared procedure is in {procedure_share:.0%} of runs "
                        f"< {PROCEDURE_SHARE:.0%}")
    if (median_explore or 0) < MIN_DISCOVERY_STEPS and median_words < MIN_TYPED_WORDS:
        unmet_rw.append(f"little to save: median {median_explore or 0:g} steps before the first edit "
                        f"< {MIN_DISCOVERY_STEPS} and median {median_words:g} words typed < {MIN_TYPED_WORDS}")
    # Linked only by words: a skill needs runs that act alike. Near-identical requests still earn a slash command.
    unproven = not entry and bool(kinds) and kinds <= {"similar words", "similar request"} \
        and not acts_alike(group, touched, procedure_share)
    if unproven:
        unmet.append(UNPROVEN_GROUP)
        if kinds != {"similar request"}:
            unmet_rw.append(UNPROVEN_GROUP)
    if entry:
        status = STATUS_HAS_SKILL
    elif len(group) < MIN_RUNS or days < MIN_DAYS:
        status = STATUS_TOO_EARLY
    elif unmet and unmet_rw:
        status = STATUS_TOO_EARLY if unproven else STATUS_NOT_WORTH
    else:
        status = STATUS_WRITING
    route = "struggle" if not unmet else "repeated_work" if not unmet_rw else None
    runs_per_week = len(group) / max(1.0, span_days / 7)
    repeat_share = 1.0 if same_request else procedure_share
    session, _, seq = first["run_key"].partition("@")
    return {
        "workflow_key": f"skill:{entry}" if entry else f"req:{session[:8]}@{seq}",
        "grouped_by": grouped_by, "entry_skill": entry, "runs": len(group),
        "sessions": len({r["session_id"] for r in group}), "days": days,
        "first_ts": min((r["start_ts"] for r in group if r["start_ts"]), default=None),
        "last_ts": max((r["start_ts"] for r in group if r["start_ts"]), default=None),
        "struggle_runs": struggle_runs, "help_runs": help_runs,
        "median_active_s": round(median_active), "median_tool_calls": float(median_calls),
        "total_active_s": sum(r["active_s"] for r in group), "runs_per_week": round(runs_per_week, 2),
        "varies": varies, "repos": json.dumps(sorted({r["repo"] for r in group if r["repo"]})),
        "top_commands": json.dumps([c for c, _ in command_runs.most_common(5)]) if command_runs else None,
        "shared_errors": json.dumps(shared) if (shared := sorted(t for t, n in error_runs.items() if n >= 2)) else None,
        "qualifies": int(not unmet), "unmet": json.dumps(unmet) if unmet else None,
        "score": round(runs_per_week * (median_active / 60) * (struggle_runs / len(group)), 3),
        "status": status, "route": route,
        "qualifies_repeated": int(not unmet_rw), "unmet_repeated": json.dumps(unmet_rw) if unmet_rw else None,
        "shared_procedure": json.dumps([(commands or {}).get(i, "?") for i in proc]) if proc else None,
        "procedure_share": round(procedure_share, 2),
        "median_steps_before_edit": median_explore, "median_request_words": median_words,
        "savings_score": round(runs_per_week * (median_active / 60) * repeat_share, 3),
    }


# ---------------------------------------------------------------- rebuild from the database


def _insert(conn, table: str, row: dict) -> None:
    cols = list(row)
    conn.execute(f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", list(row.values()))


def rebuild(conn) -> dict:
    """Rebuilds L4 to L6 from the stored L0 to L3. Call inside a transaction."""
    for table in ("help_score", "lesson", "change_score", "opportunity_candidate", "opportunity", "profile", "manifest_dep", "workflow_run", "workflow",
                  "run_turn", "run", "task", "session_work_type", "session"):
        conn.execute(f"DELETE FROM {table}")
    files = {r["file_key"]: dict(r) for r in conn.execute("SELECT * FROM source_file")}
    turns_by_file: dict[str, list[dict]] = defaultdict(list)
    for t in conn.execute("SELECT * FROM turn ORDER BY file_key, seq"):
        turns_by_file[t["file_key"]].append(dict(t))
    openers = {(e["file_key"], e["line_no"]): dict(e) for e in conn.execute(
        "SELECT file_key, line_no, kind, origin, words, via_button, fingerprint, word_hashes, pasted_chars, quoted_chars, "
        "skill FROM event "
        "WHERE kind IN ('prompt', 'slash', 'notice') AND block = 0 AND copied_from IS NULL")}
    errors_by_turn: dict[tuple, list[dict]] = defaultdict(list)
    for e in conn.execute("SELECT file_key, turn_seq, soft_error, error_template_id, input_hash FROM event "
                          "WHERE kind = 'tool_call' AND status = 'error' AND copied_from IS NULL"):
        errors_by_turn[(e["file_key"], e["turn_seq"])].append(dict(e))
    requests_by_turn: dict[tuple, list[tuple]] = defaultdict(list)  # each API request once (deduped at ingest)
    for e in conn.execute("SELECT file_key, turn_seq, model, usage_mode, tokens_input, tokens_cache_write_5m, "
                          "tokens_cache_write_1h, tokens_cache_read, tokens_out FROM event "
                          "WHERE kind = 'usage' AND copied_from IS NULL"):
        requests_by_turn[(e["file_key"], e["turn_seq"])].append(
            (e["model"], {"input": e["tokens_input"] or 0, "cache_write_5m": e["tokens_cache_write_5m"] or 0,
                          "cache_write_1h": e["tokens_cache_write_1h"] or 0, "cache_read": e["tokens_cache_read"] or 0,
                          "output": e["tokens_out"] or 0}, e["usage_mode"]))
    prices = units.load_prices()
    tools_by_turn: dict[tuple, Counter] = defaultdict(Counter)
    areas_by_turn: dict[tuple, set] = defaultdict(set)
    sub_parent: dict[str, tuple[str, int]] = {}
    for e in conn.execute("SELECT file_key, turn_seq, tool, paths, subagent_id, session_id FROM event "
                          "WHERE kind = 'tool_call' AND copied_from IS NULL"):
        key = (e["file_key"], e["turn_seq"])
        tools_by_turn[key][e["tool"]] += 1
        for p in json.loads(e["paths"]) if e["paths"] else []:
            if not p.startswith(("/", "~", "..")) and "/" in p:
                areas_by_turn[key].add(p.split("/", 1)[0])
        if e["subagent_id"]:
            sub_parent[f"{e['session_id']}/{e['subagent_id']}"] = key

    # Every counted tool call and prompt, in order, per turn: for run facts and for opportunities.py
    steps_by_turn: dict[tuple, list[dict]] = defaultdict(list)
    for e in conn.execute("SELECT * FROM event WHERE copied_from IS NULL AND kind IN ('tool_call', 'prompt') "
                          "ORDER BY ts, file_key, line_no, block"):
        steps_by_turn[(e["file_key"], e["turn_seq"])].append(dict(e))
    commands = dict(conn.execute("SELECT id, template FROM command_template").fetchall())

    # MCP servers each session could call: those its tool lists named, and those it called
    servers_by_session: dict[str, set[str]] = defaultdict(set)
    for f in files.values():
        servers_by_session[f["session_id"]] |= set(json.loads(f["mcp_servers"] or "[]"))
    for e in conn.execute("SELECT DISTINCT session_id, tool FROM event WHERE kind = 'tool_call' "
                          "AND substr(tool, 1, 5) = 'mcp__' AND copied_from IS NULL"):
        server = server_of_tool(e["tool"])
        if server:
            servers_by_session[e["session_id"]].add(server)

    roots: dict = {}
    runs: list[dict] = []
    run_turns: list[tuple[str, str, int]] = []
    steps: dict[str, list[dict]] = {}
    procedures: dict[str, list[int]] = {}
    touched: dict[str, set[str]] = {}  # files each run read or edited (Claude Code's own files left out)
    for fk, f in files.items():
        if f["agent_id"] is not None or not turns_by_file.get(fk):
            continue
        repo = git_root(f["cwd"], roots)
        segments = segment_runs(turns_by_file[fk], openers)
        # Each subagent file joins the run holding the turn that started it (by agentId, else by time).
        subs_by_run: dict[int, list[dict]] = defaultdict(list)
        for sk, sf in files.items():
            if sf["session_id"] != f["session_id"] or sf["agent_id"] is None or not turns_by_file.get(sk):
                continue
            parent = sub_parent.get(sk)
            idx = None
            if parent and parent[0] == fk:
                idx = next((i for i, seg in enumerate(segments) if any(t["seq"] == parent[1] for t in seg)), None)
            if idx is None:
                start = turns_by_file[sk][0]["start_ts"] or ""
                idx = max((i for i, seg in enumerate(segments) if (seg[0]["start_ts"] or "") <= start), default=0)
            subs_by_run[idx].extend(turns_by_file[sk])
        investigating = False
        for i, seg in enumerate(segments):
            subs = subs_by_run.get(i, [])
            keys = [(t["file_key"], t["seq"]) for t in seg + subs]
            errors = [e for k in keys for e in errors_by_turn.get(k, [])]
            tools = sum((tools_by_turn.get(k, Counter()) for k in keys), Counter())
            areas = set().union(*(areas_by_turn.get(k, set()) for k in keys))
            ordered = sorted((e for k in keys for e in steps_by_turn.get(k, [])),
                             key=lambda e: (e["ts"] or "", e["file_key"], e["line_no"], e["block"]))
            facts, procedure = run_facts(ordered, fk, commands)
            run = build_run(f["session_id"], seg, subs, openers, errors, tools, areas, repo, facts)
            run.update(run_cost([r for k in keys for r in requests_by_turn.get(k, [])], prices))
            run["start_commit"], run["start_commit_basis"] = start_commit(conn, repo, f["git_branch"], run["start_ts"])
            steps[run["run_key"]] = ordered
            procedures[run["run_key"]] = procedure
            touched[run["run_key"]] = {p for e in ordered if e["kind"] == "tool_call" and e["paths"]
                                       for p in json.loads(e["paths"]) if not p.startswith("~/.claude/")}
            investigating = investigating or bool(run["investigation"])
            run["investigation"] = int(investigating)  # the rest of an investigation session is the agent's too
            runs.append(run)
            run_turns.extend((run["run_key"], t["file_key"], t["seq"]) for t in seg + subs)
    usual_errors = mark_struggle(runs)

    groups, how = link_runs(runs)
    workflows = []
    for g in groups:
        w = build_workflow(g, how, procedures, commands, touched)
        workflows.append(w)
        for r in g:
            r["workflow_key"] = w["workflow_key"]
            conn.execute("INSERT INTO workflow_run (workflow_key, run_key, linked_by) VALUES (?, ?, ?)",
                         (w["workflow_key"], r["run_key"], how.get(r["run_key"], "same skill")))
    for w in workflows:
        _insert(conn, "workflow", w)
    for r in runs:
        r.setdefault("workflow_key", None)
        _insert(conn, "run", r)
    conn.executemany("INSERT INTO run_turn (run_key, file_key, seq) VALUES (?, ?, ?)", run_turns)

    # L5 what your work is about, and what your setup has now (work_profile.py), over the runs that are your own work
    own = [r for r in runs if not r["investigation"] and not builtin_run(r)]
    repos = work_profile.repos_of(own)
    deps = {repo: work_profile.manifest_deps(repo) for repo in repos}
    conn.executemany("INSERT INTO manifest_dep (repo, ecosystem, package) VALUES (?, ?, ?)",
                     [(repo, eco, pkg) for repo, pairs in deps.items() for eco, pkg in sorted(pairs)])
    signals = work_profile.run_signals(own, steps, commands, deps)
    for row in work_profile.profile_rows(own, signals):
        _insert(conn, "profile", row)
    seen_skills = {v for sig in signals.values() for v in sig["skill"]}
    seen_agents = {str(e["subagent_type"]).lower() for es in steps.values() for e in es if e["subagent_type"]}
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")  # UTC, like run times: compared with them
    work_profile.installed_snapshot(conn, work_profile.installed_now(repos, seen_skills, seen_agents), stamp)
    installed = [dict(r) for r in conn.execute("SELECT * FROM installed")]

    # The catalog of public skills, what you said about them, and what you removed (catalog.py)
    import catalog
    entries = catalog.load(conn)
    locks = {r["entry_id"]: dict(r) for r in conn.execute("SELECT * FROM lock")}
    lock_paths = {k: v["path"] for k, v in locks.items()}
    for k, v in locks.items():  # a copy you changed (an adapted one, or your own edits) is no longer the reviewed one
        if not v["adapted"] and Path(v["path"]).is_dir() and catalog.content_hash(Path(v["path"])) != v["content_hash"]:
            conn.execute("UPDATE lock SET adapted = 1 WHERE entry_id = ?", (k,))
            v["adapted"] = 1
    gone = [dict(i, removed_at=None, enabled=1) for i in installed if i["removed_at"]]
    for e in entries:  # a public skill you had and took out is not suggested again (D11)
        if (e.get("install") or {}).get("bundled") or catalog.have(e, installed, lock_paths):
            continue
        item = catalog.have(e, gone, {}) or ({"name": e["name"]} if e["id"] in locks else None)
        if item:
            conn.execute("INSERT OR IGNORE INTO public_decision (entry_id, decision, ts, note) VALUES (?, 'removed', ?, ?)",
                         (e["id"], stamp, f"{item['name']} was removed"))
    public_decisions = dict(conn.execute("SELECT entry_id, decision FROM public_decision").fetchall())

    # L6 opportunities beyond skills (opportunities.py), over the runs that are your own work
    import opportunities  # imported here: it reuses this module's thresholds and helpers
    error_texts = dict(conn.execute("SELECT id, template FROM error_template").fetchall())
    runs_of: dict[str, list[str]] = defaultdict(list)
    for r in runs:
        if r["workflow_key"]:
            runs_of[r["workflow_key"]].append(r["run_key"])
    models = [(r[0], r[1]) for r in conn.execute(  # the main session's model over time, for D12's re-test
        "SELECT ts, model FROM event WHERE kind = 'usage' AND agent_id IS NULL AND model IS NOT NULL "
        "AND model NOT LIKE '<%' AND copied_from IS NULL ORDER BY ts")]
    import setup_changes
    line_times = setup_changes.line_times(conn, repos, stamp)  # since when each CLAUDE.md line is there (#9)
    found, candidates = opportunities.detect(own, steps, commands, error_texts, workflows, runs_of, servers_by_session,
                                             signals=signals, entries=entries, installed=installed, locks=locks,
                                             public_decisions=public_decisions, pol=catalog.policy(), models=models,
                                             today=stamp, line_times=line_times)
    for o in found:
        _insert(conn, "opportunity", o)
    for c in candidates:
        _insert(conn, "opportunity_candidate", c)

    # L6: past fixes for an error, for the fix_memory hook (lessons.py)
    import lessons
    for row in lessons.build(own, steps, commands, error_texts):
        _insert(conn, "lesson", row)

    # L4: sessions and tasks
    runs_per_session = Counter(r["session_id"] for r in runs)
    tasks: dict[str, dict] = {}
    for fk, f in files.items():
        if f["agent_id"] is not None:
            continue
        main = turns_by_file.get(fk, [])
        subs = [t for sk, sf in files.items() if sf["session_id"] == f["session_id"] and sf["agent_id"]
                for t in turns_by_file.get(sk, [])]
        repo = git_root(f["cwd"], roots)
        task_key = f"{repo or '?'}@{f['git_branch'] or '?'}"
        s = {
            "session_id": f["session_id"], "file_key": fk, "cwd": f["cwd"], "repo": repo, "branch": f["git_branch"],
            "task_key": task_key, "entrypoint": f["entrypoint"], "version": f["version"], "title": f["title"],
            "gone": int(bool(f["gone_at"])),
            "start_ts": min((t["start_ts"] for t in main if t["start_ts"]), default=None),
            "end_ts": max((t["end_ts"] for t in main if t["end_ts"]), default=None),
            "active_s": sum(t["active_s"] or 0 for t in main), "turns": len(main),
            "prompts": sum(1 for t in main if t["opened_by"] in ("prompt", "slash")),
            "runs": runs_per_session.get(f["session_id"], 0),
            **{c: sum(t[c] or 0 for t in main) for c in ("tool_calls", "errors", "soft_errors", "blocked",
                                                         "rejected_by_you", "interrupts", "own_commands",
                                                         "compactions", "tokens_in", "tokens_out")},
            "subagent_files": sum(1 for sf in files.values() if sf["session_id"] == f["session_id"] and sf["agent_id"]),
            "subagent_tool_calls": sum(t["tool_calls"] for t in subs),
            "subagent_errors": sum(t["errors"] for t in subs),
            "mcp_servers": json.dumps(sorted(servers_by_session.get(f["session_id"], ()))),
        }
        _insert(conn, "session", s)
        t = tasks.setdefault(task_key, {"task_key": task_key, "repo": repo, "branch": f["git_branch"], "sessions": 0,
                                        "runs": 0, "first_ts": None, "last_ts": None, "active_s": 0})
        t["sessions"] += 1
        t["runs"] += s["runs"]
        t["active_s"] += s["active_s"]
        if s["start_ts"] and (t["first_ts"] is None or s["start_ts"] < t["first_ts"]):
            t["first_ts"] = s["start_ts"]
        if s["end_ts"] and (t["last_ts"] is None or s["end_ts"] > t["last_ts"]):
            t["last_ts"] = s["end_ts"]
    for t in tasks.values():
        _insert(conn, "task", t)
    # L4: each session's work type (work_type.py), from its tool calls and its subagents'
    calls_by_session: dict[str, list[dict]] = defaultdict(list)
    for e in conn.execute("SELECT session_id, tool, paths, status, command_class, command_template_id FROM event "
                          "WHERE kind = 'tool_call' AND copied_from IS NULL"):
        calls_by_session[e["session_id"]].append(dict(e))
    conn.executemany("INSERT INTO session_work_type (session_id, work_type, rank) VALUES (?, ?, ?)",
                     [(sid, wt, i + 1) for (sid,) in conn.execute("SELECT session_id FROM session WHERE turns > 0")
                      for i, wt in enumerate(work_type.classify(calls_by_session.get(sid, []), commands))])

    # Kept: what changed in your setup since the last rollup (setup_changes.py), now that everything above is current
    import setup_changes
    changes = setup_changes.record(conn, [t["repo"] for t in tasks.values()], stamp)

    # L6: the live scorecard (scorecard.py): each change scored on your runs before and after it; a fix with no
    # effect or that hurts becomes an Archive or Roll back opportunity
    import scorecard
    proposals = scorecard.score(conn, own, steps, commands, error_texts, stamp)
    # L6: Parkho's own help, with it and held back at random (holdout.py); help that hurts becomes a row
    import holdout
    proposals += holdout.score(conn, runs, steps, commands, error_texts, stamp)
    for o in proposals:
        _insert(conn, "opportunity", o)
    found = found + proposals
    # Kept: each 2-week trial's result, from the sessions assigned at random only (trials.py, #19)
    import trials
    trials.score(conn, own, steps, commands, error_texts, stamp)
    # L6: what fixing each qualifying opportunity would gain a month, net of the fix's own cost (forecast.py, #15)
    import forecast
    forecast.build(conn, stamp)
    return {"sessions": sum(1 for f in files.values() if f["agent_id"] is None), "tasks": len(tasks),
            "runs": len(runs), "workflows": len(workflows), "usual_errors": usual_errors,
            "opportunities": len(found), "qualifying": sum(o["qualifies"] for o in found), "setup_changes": changes}
