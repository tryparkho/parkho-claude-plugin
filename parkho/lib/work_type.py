"""Work type (glossary): the kind of work a Session did, judged by fixed rules from its tool calls (its subagents'
included). A Session gets one or two; the same calls always give the same answer.

    Testing        ran test commands or edited test files
    Documentation  mostly edited .md or docs files, or README/CHANGELOG/LICENSE/NOTICE (at least half of its edits)
    Code change    edited source files (any other file it edited)
    Code review    read diffs or pull requests (git diff/show, gh pr diff/view/review) without editing
    Question       none of the above, and its calls were mostly reading (or it only answered)
    Other          none of the above

Testing, Documentation, Code change and Code review each score the calls that earned them; a Session keeps the two
with the highest scores (ties in the order above, Code change first). Question and Other are only given alone.
Only edits that succeeded count; Claude Code's own files (~/.claude/: plans, memory) are not edits to your work.

rollup.py stores the answer in the table session_work_type (session_id, work_type, rank), so SQL can group by it.
Standard library only. Python 3.9 or newer.
"""
from __future__ import annotations

import json
import re

ORDER = ("code_change", "testing", "documentation", "code_review", "question", "other")
LABELS = {"code_change": "Code change", "testing": "Testing", "documentation": "Documentation",
          "code_review": "Code review", "question": "Question", "other": "Other"}
MAX_TYPES = 2

EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})
READ_TOOLS = frozenset({"Read", "Grep", "Glob", "LS", "WebFetch", "WebSearch", "NotebookRead"})
# Calls that neither read nor act on their own: delegating, planning, asking you
NEUTRAL_TOOLS = frozenset({"Agent", "Task", "TodoWrite", "TaskCreate", "TaskUpdate", "Skill", "ToolSearch",
                           "AskUserQuestion", "EnterPlanMode", "ExitPlanMode"})
READ_COMMANDS = frozenset({"ls", "cat", "grep", "rg", "find", "head", "tail", "wc", "pwd", "which", "stat", "file",
                           "tree", "less", "git log", "git status", "git blame", "gh issue", "gh repo"})

# Docs by extension, by folder, or by a known name (a .txt file is a doc only by name: requirements.txt is not)
DOC_FILE = re.compile(r"\.(md|mdx|markdown|rst|adoc)$|(^|/)docs?/"
                      r"|(^|/)(readme|changelog|changes|history|license|licence|notice|authors|contributors|"
                      r"contributing|copying|code_of_conduct|security)(\.txt)?$", re.I)
TEST_FILE = re.compile(r"(^|/)(tests?|__tests__|spec)/|(^|/)test_[^/]*$|_test\.[^/]+$|\.(test|spec)\.[^/]+$", re.I)
TEST_COMMAND = re.compile(r"\b(pytest|unittest|jest|vitest|mocha|rspec|phpunit|playwright test|tox|nox)\b"
                          r"|\b(npm|pnpm|yarn|bun|cargo|go|deno|mix|dotnet|swift|mvn|gradle|make|uv run|poetry run)"
                          r"\s+(run\s+)?test\b")
REVIEW_COMMAND = re.compile(r"\bgit\s+(diff|show)\b|\bgh\s+pr\s+(diff|view|review|checks)\b")


def _paths(call: dict) -> list[str]:
    return [p for p in (json.loads(call["paths"]) if call.get("paths") else []) if not p.startswith("~/.claude/")]


def classify(calls: list[dict], commands: dict[int, str]) -> list[str]:
    """A Session's work types, highest score first. `calls`: its tool_call events (tool, paths, status,
    command_class, command_template_id); `commands`: command_template id -> template."""
    tests = docs = source = reviews = reads = acts = 0
    for c in calls:
        tool = c["tool"]
        if tool in EDIT_TOOLS:
            if c["status"] != "ok":
                continue
            for p in _paths(c):
                if DOC_FILE.search(p):
                    docs += 1
                elif TEST_FILE.search(p):
                    tests += 1
                else:
                    source += 1
        elif tool == "Bash":
            text = commands.get(c["command_template_id"]) or c["command_class"] or ""
            if TEST_COMMAND.search(text) and c["status"] in ("ok", "error"):
                tests += 1
            elif REVIEW_COMMAND.search(text):
                reviews += 1
            elif (c["command_class"] or "") in READ_COMMANDS:
                reads += 1
            else:
                acts += 1
        elif tool in READ_TOOLS:
            reads += 1
        elif tool not in NEUTRAL_TOOLS:
            acts += 1
    edits = docs + tests + source
    scores = {"code_change": source, "testing": tests,
              "documentation": docs if docs and docs * 2 >= edits else 0,
              "code_review": reviews if not edits else 0}
    found = sorted((t for t, n in scores.items() if n), key=lambda t: (-scores[t], ORDER.index(t)))
    if found:
        return found[:MAX_TYPES]
    return ["question"] if reads >= acts else ["other"]
