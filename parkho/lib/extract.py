"""Deterministic extraction for the transcript store. No model, no network.

    raw transcript line ──to_evidence()──▶ L1 evidence record (trimmed, secrets redacted)
    L1 evidence record ──extract()───────▶ L2 events, plus updates for tool calls whose result arrived

Both are pure functions. Ingest runs them one after the other; re-deriving runs only extract() on stored
L1 records. So extract() may use only what to_evidence() keeps: facts that need the untrimmed original
(the input hash, original sizes) are computed in to_evidence() and stored on the record as `_` fields.

The field names come from Claude Code's transcripts, which are not documented and can change.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
from typing import Any
from urllib.parse import urlsplit

import units

# Bump when extract() changes what it produces; ingest then re-derives L2 and L3 from L1.
EXTRACTOR_VERSION = 13  # 2: heredocs, shell functions; 3: investigation marker; 4: command templates, hosts;
                        # 5: hosts only from network commands, never from heredoc text; 6: hashed request words;
                        # 7: files a shell command names, the settings a blocking rule came from, a Python
                        #    traceback's error named by its last line; 8: "rejected"/"interrupted" wording read
                        #    only in failed results; 9: pasted text that repeats the session's own output;
                        # 10: a WebFetch of an article (blog, news, press, customer stories) reaches no host
                        # 11: the token split per API request (input, cache writes, cache read) and its pricing mode
                        # 12: the pull request a `gh pr create` opened (repo and number only), also when chained
                        # 13: event.opens_pr, read from the whole command (its own line, past 200 characters)

# A prompt carrying this text was written for the investigating agent (mcp_server.py), not by you doing
# your own work; its runs are kept out of workflows so the agent's sessions never count as repeated work.
INVESTIGATION_MARKER = "[parkho-investigation]"

KEEP_TYPES = frozenset({"user", "assistant", "system", "ai-title", "custom-title", "agent-name"})
KEEP_FIELDS = (
    "type", "uuid", "parentUuid", "timestamp", "sessionId", "agentId", "cwd", "gitBranch", "version",
    "entrypoint", "userType", "isSidechain", "isMeta", "isCompactSummary", "origin", "promptSource", "promptId",
    "turnOrigin", "turnPosition", "requestId", "attributionSkill", "attributionPlugin", "attributionMcpServer",
    "attributionMcpTool", "permissionDecision", "sourceToolAssistantUUID", "subtype", "durationMs",
    "messageCount", "aiTitle", "customTitle", "agentName",
)
TOOL_USE_RESULT_KEEP = (
    "interrupted", "userModified", "isImage", "noOutputExpected", "agentId", "status", "success", "type",
    "filePath", "backgroundTaskId", "isAsync", "returnCodeInterpretation",
)

LIMIT_MESSAGE_TEXT = 16384  # your prompts and the agent's replies
LIMIT_TOOL_RESULT = 4096    # tool output: first and last 2 KB
LIMIT_THINKING = 2048
LIMIT_INPUT_VALUE = 4096    # each string inside a tool input (Write content, Edit strings)
LIMIT_SMALL = 300

SECRET_PATTERNS = [
    re.compile(r"sk-ant-[A-Za-z0-9_-]{10,}"),
    re.compile(r"\bsk-[A-Za-z0-9]{20,}"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{16,}"),
    re.compile(r"(?i)\b(password|passwd|secret|token|api[_-]?key)(\s*[=:]\s*)\S+"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
]

INJECTED = re.compile(r"<(system-reminder|[a-z][a-z0-9_-]*-context|ide_[a-z_]+)\b[^>]*>.*?</\1>", re.S)
PASTED = re.compile(r"<pasted_content\b[^>]*>(.*?)</pasted_content\b[^>]*>", re.S)
SLASH_NAME = re.compile(r"<command-name>\s*(/?[^<\s]+)\s*</command-name>")
SLASH_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.S)
BASH_INPUT = re.compile(r"<bash-input>(.*?)</bash-input>", re.S)
SKILL_FILE = re.compile(r"/skills/([^/]+)/SKILL\.md$")
EXIT_LINE = re.compile(r"^(?:error:\s*)?exit code (\d+)\s*$", re.I)
ERROR_WORDS = re.compile(
    r"error|not found|no such file|denied|fatal|fail|cannot|can't|invalid|unknown|usage:|traceback|exception"
    r"|refused|timed out|permission|not permitted|unable",
    re.I,
)
PROGRAMS_WITH_SUB = {
    "git", "gh", "pnpm", "npm", "yarn", "npx", "bun", "cargo", "docker", "kubectl", "uv", "pip", "pip3",
    "make", "go", "swift", "xcodebuild", "brew", "poetry", "deno", "rustup",
}


# ---------------------------------------------------------------- small helpers


def trim(text: str, limit: int) -> str:
    """Keeps the first and last half of `limit` characters, and says how much was cut between them."""
    if len(text) <= limit:
        return text
    half = limit // 2
    return f"{text[:half]}\n…[{len(text) - 2 * half} chars cut]…\n{text[-half:]}"


def redact(value: Any) -> Any:
    """Replaces common secret patterns in every string inside `value`."""
    if isinstance(value, str):
        for p in SECRET_PATTERNS:
            value = p.sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]" if m.re.groups == 2 else "[REDACTED]", value)
        return value
    if isinstance(value, dict):
        return {k: redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    return value


def one_line(text: Any, cap: int, code: bool = False) -> str:
    """Code-written text as a help hook may show it: secrets masked, on one line, cut at `cap` characters. Backticks
    become ' so the text can sit inside `...`, unless `code` (text that already marks its own code with them)."""
    t = " ".join(redact(str(text or "")).split())
    if not code:
        t = t.replace("`", "'")
    return t if len(t) <= cap else t[:cap - 1].rstrip() + "…"


def _trim_values(value: Any) -> Any:
    if isinstance(value, str):
        return trim(value, LIMIT_INPUT_VALUE)
    if isinstance(value, dict):
        return {k: _trim_values(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_trim_values(v) for v in value]
    return value


def _result_text(block: dict) -> str:
    c = block.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        parts = []
        for b in c:
            if isinstance(b, dict) and b.get("type") == "text":
                parts.append(b.get("text", ""))
            elif isinstance(b, dict) and b.get("type") == "image":
                parts.append("[image]")
        return "\n".join(parts)
    return ""


HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1[^\n]*\n.*?\n\s*\2\b", re.S)
SHELL_WORDS = {"{", "}", "(", ")", "do", "done", "then", "fi", "else", "time", "!", "nohup", "exec"}


def command_class(cmd: str) -> str:
    """The program a shell command runs, with its subcommand for tools like git: "git push", "pnpm test".

    Heredoc bodies (a Python script fed to `python3 - <<EOF`) and shell function definitions are skipped,
    so their lines are not mistaken for commands.
    """
    cmd = HEREDOC.sub("", cmd)
    for seg in re.split(r"\s*(?:&&|\|\||;|\||\n)\s*", cmd.strip()):
        toks = [t for t in seg.split() if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=\S*", t)]
        while toks and (toks[0] in SHELL_WORDS or re.fullmatch(r"[\w.-]+\(\)\{?", toks[0])):
            toks = toks[1:]  # "{", "do", or a function definition such as sz(){
        if not toks or toks[0] in ("cd", "export", "set", "source", ".", "#") or toks[0].startswith("#"):
            continue
        prog = os.path.basename(toks[0].strip("'\"()"))
        if prog in PROGRAMS_WITH_SUB and len(toks) > 1 and not toks[1].startswith("-"):
            return f"{prog} {toks[1]}"
        return prog
    return "cd"


# `gh pr create` anywhere in a command, also after `git push &&`; the URL it prints names the new pull request
# (the "/pull/new/<branch>" hint git push prints has no number, so it never matches).
OPENS_PR = re.compile(r"(?:^|[;&|(\n])\s*gh\s+pr\s+create\b")
PR_URL = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/(\d+)\b")


def opens_pr(command: str | None) -> bool:
    """Whether a shell command runs `gh pr create`: read from the whole command, never its normalized template (which
    joins lines and keeps only 200 characters). A new line separates commands, as `;` does."""
    return bool(command and OPENS_PR.search(HEREDOC.sub("", command)))


def pr_opened(output: str) -> tuple[str, int] | None:
    """The pull request a successful `gh pr create` printed: (owner/name, number), the last URL in its output.
    Nothing else of the output is kept."""
    found = PR_URL.findall(output or "")
    return (found[-1][0], int(found[-1][1])) if found else None


def summarize(name: str, inp: dict) -> str:
    """One line saying what a tool call did, for showing a timeline (read from L1, never stored in L2)."""
    def s(key: str) -> str:
        v = inp.get(key)
        return v if isinstance(v, str) else ""

    if name == "Bash":
        cmd = s("command").strip()
        return cmd.splitlines()[0] if cmd else s("description")
    if name in ("Read", "Write", "Edit", "MultiEdit", "NotebookEdit"):
        return s("file_path") or s("notebook_path")
    if name in ("Grep", "Glob"):
        return s("pattern") + (f"  in {s('path')}" if s("path") else "")
    if name == "WebSearch":
        return s("query")
    if name == "WebFetch":
        return s("url")
    if name == "Skill":
        return s("skill") + (f" {s('args')}" if s("args") else "")
    if name in ("Agent", "Task"):
        return " · ".join(x for x in (s("subagent_type"), s("description")) if x)
    for v in inp.values():
        if isinstance(v, str) and v.strip():
            return v
    return ""


def clean_prompt(text: str) -> tuple[str, int]:
    """Your message without text the app injected; pasted blocks are unwrapped. Returns (text, pasted chars)."""
    text = INJECTED.sub("", text)
    pasted = 0

    def unwrap(m: re.Match) -> str:
        nonlocal pasted
        pasted += len(m.group(1).strip())
        return m.group(1)

    return PASTED.sub(unwrap, text).strip(), pasted


def words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


# ---------------------------------------------------------------- pasted text the session already holds

QUOTE_GRAM = 5       # word 5-grams: long enough that shared ones mean copied text, not common phrasing
QUOTE_SHARE = 0.5    # a paste whose 5-grams are mostly in the session's earlier output repeats that output
COMMAND_OUTPUT = ("<bash-stdout>", "<bash-stderr>", "<local-command-stdout>", "<local-command-stderr>")


def _grams(text: str) -> set[int]:
    w = words(text)
    return {hash(" ".join(w[i:i + QUOTE_GRAM])) for i in range(len(w) - QUOTE_GRAM + 1)}


class SessionText:
    """What a transcript showed you so far (the agent's replies, tool output, your own commands' output), as word
    5-grams, so a paste that repeats it (you quoting the agent back to itself) is told apart from text you brought
    from another app. Earlier records are loaded only when a paste needs checking."""

    def __init__(self, load_earlier=None) -> None:
        self._load = load_earlier
        self._grams: set[int] = set()

    def add(self, ev: dict) -> None:
        role = ev.get("type")
        for b in (ev.get("message") or {}).get("content") or []:
            if not isinstance(b, dict):
                continue
            if role == "assistant" and b.get("type") == "text":
                self._grams |= _grams(b.get("text") or "")
            elif role == "user" and b.get("type") == "tool_result":
                self._grams |= _grams(b.get("content") if isinstance(b.get("content"), str) else "")
            elif role == "user" and b.get("type") == "text" and (b.get("text") or "").lstrip().startswith(COMMAND_OUTPUT):
                self._grams |= _grams(b["text"])

    def repeats(self, text: str) -> bool:
        if self._load:
            load, self._load = self._load, None
            for ev in load():
                self.add(ev)
        g = _grams(text)
        return bool(g) and len(g & self._grams) >= QUOTE_SHARE * len(g)


def quoted_chars(text: str, said: SessionText | None) -> int:
    """Characters of the pasted blocks in a message that repeat what the session already showed."""
    if said is None:
        return 0
    return sum(len(m.group(1).strip()) for m in PASTED.finditer(INJECTED.sub("", text)) if said.repeats(m.group(1)))


# ---------------------------------------------------------------- MCP servers a session had

# Claude Code lists the tools a session can call in attachment lines: tool names (mcp__<server>__<tool>) when MCP
# tools are loaded on demand, and server names for servers that give instructions.
MCP_LISTS = frozenset({"deferred_tools_delta", "deferred_tools_record", "mcp_instructions_delta"})


def server_name(name: str) -> str:
    """A server's name as its tool names carry it: "claude.ai Notion" -> "claude_ai_Notion"."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", name)


def server_of_tool(tool: str | None) -> str | None:
    """The MCP server a tool belongs to: mcp__github__create_issue -> github."""
    parts = (tool or "").split("__")
    return parts[1] if len(parts) >= 3 and parts[0] == "mcp" and parts[1] else None


def mcp_servers_listed(raw: dict) -> set[str]:
    """MCP servers named in one transcript line that lists the session's tools (an empty set for other lines).
    Only names: never a tool's description, arguments or settings."""
    a = raw.get("attachment") if isinstance(raw, dict) and raw.get("type") == "attachment" else None
    if not isinstance(a, dict) or a.get("type") not in MCP_LISTS:
        return set()
    names = [n for n in a.get("addedNames") or [] if isinstance(n, str)]
    names += [e.get("name") for e in a.get("entries") or [] if isinstance(e, dict) and isinstance(e.get("name"), str)]
    if a["type"] == "mcp_instructions_delta":
        return {server_name(n) for n in names if n}
    return {s for s in map(server_of_tool, names) if s}


URL_HOST = re.compile(r"https?://([A-Za-z0-9.-]+)")
LOCAL_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0"}
# An article about a company (its blog, news, press or customer stories) is reading, not work with its service, so
# a WebFetch of one reaches no host. Its docs, API reference and every other page still count.
ARTICLE_HOST = re.compile(r"(?:blog|blogs|news|newsroom|press)\.", re.I)
ARTICLE_PATH = re.compile(r"/(?:[a-z]{2}(?:-[a-z]{2})?/)?(?:blog|blogs|news|newsroom|press|stories|customers|"
                          r"case-studies)(?:/|$)", re.I)
# Programs that reach the network; a URL elsewhere in a command (echo, a heredoc) is text, not a visit.
NETWORK_PROGRAMS = {"curl", "wget", "http", "https", "xh", "httpie", "aria2c", "gh", "git", "open"}


def normalize_command(cmd: str) -> str:
    """A shell command with its values replaced, so the same command run with other values matches:
    `make deploy ENV=2` and `make deploy ENV=7` both become `make deploy env=<n>`. URLs keep only their host."""
    t = HEREDOC.sub("<<heredoc", cmd)
    t = re.sub(r"\s+", " ", t.strip())
    t = re.sub(r"https?://([A-Za-z0-9.-]+)[^\s'\"]*", lambda m: f"<url:{m.group(1).lower()}>", t)
    t = re.sub(r"(['\"`]).*?\1", "<str>", t)
    # A program run by its path keeps its name: ./harness/check.sh -> check.sh
    t = re.sub(r"(^|[;|&(]\s*)(?:~|\.{1,2})?/?(?:[\w.@+-]+/)+([\w.@+-]+)", r"\1\2", t)
    t = re.sub(r"(?:[\w.~@+-]+)?(?:/[\w.~@+*-]+)+/?", "<path>", t)
    t = re.sub(r"\b[0-9a-f]{7,}\b", "<hex>", t)
    t = re.sub(r"\b\d+\b", "<n>", t)  # whole numbers only: python3 stays python3
    return t.lower()[:200]


def hosts_of(name: str, inp: dict) -> list[str]:
    """External hosts a tool call reaches: a WebFetch URL, URLs in a shell command, GitHub for `gh`."""
    text = inp.get("url") if name == "WebFetch" else inp.get("command") if name == "Bash" else None
    if not isinstance(text, str):
        return []
    if name == "WebFetch":
        url = urlsplit(text.strip())
        if ARTICLE_HOST.match(url.hostname or "") or ARTICLE_PATH.match(url.path or ""):
            return []
    if name == "Bash":
        text = HEREDOC.sub("", text)
        if command_class(text).split(" ")[0] not in NETWORK_PROGRAMS:
            return []
    hosts = {h.lower() for h in URL_HOST.findall(text)}
    if name == "Bash" and re.search(r"(?:^|[;&|(]\s*)gh\s+(?!auth\b)", text):
        hosts.add("github.com")
    return sorted(h for h in hosts if h not in LOCAL_HOSTS)


SHELL_OPERATORS = frozenset({"&&", "||", ";", "|", "&", "(", ")", ";;", "|&"})
REDIRECTS = frozenset({">", ">>", "<", "&>", ">&", "&>>", ">|"})
LOOKS_LIKE_FILE = re.compile(r"/|^\.[\w-]|^[\w@+-]+\.[A-Za-z][\w.-]*$")  # a path, a dotfile, or name.ext
NOT_A_FILE = re.compile(r"[\s^$\\*?\[\]{}<>|'\"`]")
MAX_ARG_FILES = 12


def file_args(cmd: str, cwd: str | None) -> list[str]:
    """Files a shell command names: arguments that look like paths and redirect targets, relative to cwd like the
    paths of Read and Edit calls. Lets a blocked command be matched to the deny rule that blocked it."""
    text = HEREDOC.sub("", cmd)
    try:
        lex = shlex.shlex(text, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:  # an unclosed quote: fall back to plain words
        tokens = text.split()
    out: list[str] = []
    program, redirect_next = None, False
    for tok in tokens:
        if tok in SHELL_OPERATORS:
            program, redirect_next = None, False
            continue
        if tok in REDIRECTS:
            redirect_next = True
            continue
        if program is None:
            if tok in SHELL_WORDS or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=\S*", tok):
                continue  # `time`, `do`, or an assignment before the program
            program = os.path.basename(tok)
            continue
        target, redirect_next = redirect_next, False
        if not tok or program in ("cd", "pushd") or tok.startswith(("-", "/dev/")) or "://" in tok or "=" in tok \
                or tok.isdigit() or NOT_A_FILE.search(tok) or not (target or LOOKS_LIKE_FILE.search(tok)):
            continue  # options, URLs, numbers, patterns and scripts (sed -e '/^x$/d', python3 -c '...')
        p = tok
        if cwd and (p == cwd or p.startswith(cwd.rstrip("/") + "/")):
            p = os.path.relpath(p, cwd)
        else:
            p = p.replace(os.path.expanduser("~"), "~", 1)
        if p not in out:
            out.append(p[:200])
        if len(out) >= MAX_ARG_FILES:
            break
    return out


def normalize_error(line: str) -> str:
    t = line.lower()
    t = re.sub(r"(['\"`]).*?\1", "<str>", t)
    t = re.sub(r"(?:[\w.~@+-]+)?(?:/[\w.~@+-]+)+/?", "<path>", t)
    t = re.sub(r"\b[0-9a-f]{7,}\b", "<hex>", t)
    t = re.sub(r"\d+", "<n>", t)
    return re.sub(r"\s+", " ", t).strip()[:160]


TRACEBACK = re.compile(r"traceback \(most recent call last\)", re.I)
EXCEPTION_LINE = re.compile(r"[A-Za-z_][\w.]*(?:Error|Exception|Interrupt|Exit|Warning)\b")


def error_facts(text: str) -> tuple[int | None, str, bool]:
    """(exit code, error template, soft) for a failed tool call's output.

    Soft: exit code 1 and no error words in the output. Usually grep finding nothing or a loop whose last
    command returned 1, not a failure. A heuristic, so soft errors are counted apart rather than dropped.
    """
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    exit_code = None
    rest = []
    for l in lines:
        m = EXIT_LINE.match(l)
        if m and exit_code is None:
            exit_code = int(m.group(1))
            continue
        rest.append(l)
    first = rest[0] if rest else (lines[0] if lines else "")
    if TRACEBACK.match(first):  # a Python traceback says what went wrong in its last line, not its first
        first = next((l for l in reversed(rest) if EXCEPTION_LINE.match(l)), rest[-1])
    soft = exit_code == 1 and not ERROR_WORDS.search(" ".join(rest))
    return exit_code, normalize_error(first), soft


ERROR_FAMILY_WORDS = 8  # errors whose first 8 words match are one family (one guard, several wordings)


def error_family(template: str) -> str:
    """An error template's family: its first 8 words. The recurring_error row, the lessons and the fix_memory hook
    group errors by it."""
    return " ".join(template.split()[:ERROR_FAMILY_WORDS])


# ---------------------------------------------------------------- MinHash fingerprint

_P = (1 << 61) - 1
_N_HASHES = 32
_COEFFS = [
    (int.from_bytes(hashlib.blake2b(f"a{i}".encode(), digest_size=8).digest(), "big") % (_P - 1) + 1,
     int.from_bytes(hashlib.blake2b(f"b{i}".encode(), digest_size=8).digest(), "big") % _P)
    for i in range(_N_HASHES)
]


def fingerprint(text: str) -> str | None:
    """MinHash of the text's 3-word shingles: similar requests get similar fingerprints; no text is kept."""
    w = words(text)
    if not w:
        return None
    shingles = {" ".join(w[i:i + 3]) for i in range(max(1, len(w) - 2))}
    hashes = [int.from_bytes(hashlib.blake2b(s.encode(), digest_size=8).digest(), "big") for s in shingles]
    return "".join(f"{min((a * h + b) % _P for h in hashes):016x}" for a, b in _COEFFS)


STOPWORDS = frozenset(
    "about after all also and any are because been before but can could did does doing done for from get got had has "
    "have how into its just let like make need not now one our out please should some than that the their them then "
    "there these they this those too use using via want was way what when where which while who why will with would "
    "you your yes".split())


def _stem(word: str) -> str:
    """Light plural folding only (skills -> skill, sessions -> session); deliberately tiny."""
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def word_hashes(text: str) -> str | None:
    """The request's meaningful words (stemmed, stopwords out), each hashed: a JSON list that lets two requests
    be compared by the words they share, the way agent-autolearn does, while keeping no text."""
    words_ = {_stem(w) for w in re.findall(r"[a-z][a-z0-9]+", text.lower()) if len(w) > 2 and w not in STOPWORDS}
    if not words_:
        return None
    return json.dumps(sorted(hashlib.blake2b(w.encode(), digest_size=4).hexdigest() for w in words_))


def word_overlap(a: str | None, b: str | None) -> tuple[float, int]:
    """(shared words / words in the shorter request, words in the shorter request): high when a short request's
    words all appear in a longer one, which plain similarity misses."""
    if not a or not b:
        return 0.0, 0
    sa, sb = set(json.loads(a)), set(json.loads(b))
    small = min(len(sa), len(sb))
    return (len(sa & sb) / small if small else 0.0), small


def similarity(fp_a: str | None, fp_b: str | None) -> float:
    """Estimated Jaccard similarity of two fingerprints' shingle sets."""
    if not fp_a or not fp_b or len(fp_a) != len(fp_b):
        return 0.0
    chunks = len(fp_a) // 16
    return sum(fp_a[i * 16:(i + 1) * 16] == fp_b[i * 16:(i + 1) * 16] for i in range(chunks)) / chunks


# ---------------------------------------------------------------- L1: raw line -> evidence record


def _block(b: dict) -> dict:
    t = b.get("type")
    if t == "text":
        text = b.get("text") or ""
        return {"type": "text", "text": trim(text, LIMIT_MESSAGE_TEXT), "_chars": len(text)}
    if t == "thinking":
        text = b.get("thinking") or ""
        return {"type": "thinking", "thinking": trim(text, LIMIT_THINKING), "_chars": len(text)}
    if t == "tool_use":
        name = str(b.get("name", "?"))
        inp = b.get("input") if isinstance(b.get("input"), dict) else {}
        canonical = json.dumps(inp, sort_keys=True, ensure_ascii=False)
        return {
            "type": "tool_use", "id": b.get("id"), "name": name, "input": _trim_values(inp),
            "_input_hash": hashlib.sha1((name + canonical).encode("utf-8", "replace")).hexdigest()[:16],
            "_input_chars": len(canonical),
        }
    if t == "tool_result":
        text = _result_text(b)
        return {
            "type": "tool_result", "tool_use_id": b.get("tool_use_id"), "is_error": bool(b.get("is_error")),
            "content": trim(text, LIMIT_TOOL_RESULT), "_chars": len(text),
        }
    return {"type": t}  # image, document, ...: kept as a marker only


def _slim_tool_use_result(tu: Any) -> Any:
    if isinstance(tu, str):
        return trim(tu, LIMIT_SMALL)
    if isinstance(tu, dict):
        out = {k: tu[k] for k in TOOL_USE_RESULT_KEEP
               if k in tu and isinstance(tu[k], (bool, int, float, type(None)))
               or k in tu and isinstance(tu[k], str) and len(tu[k]) <= LIMIT_SMALL}
        for k in ("stdout", "stderr"):
            if isinstance(tu.get(k), str):
                out[f"_{k}_chars"] = len(tu[k])
        return out
    if isinstance(tu, list):
        return {"_items": len(tu)}
    return None


def to_evidence(raw: dict) -> dict | None:
    """The L1 copy of one transcript line, or None for records the store does not keep."""
    if not isinstance(raw, dict) or raw.get("type") not in KEEP_TYPES:
        return None
    out = {k: raw[k] for k in KEEP_FIELDS if k in raw}
    msg = raw.get("message")
    if isinstance(msg, dict):
        m = {k: msg[k] for k in ("role", "model", "stop_reason", "usage") if k in msg}
        content = msg.get("content")
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        if isinstance(content, list):
            m["content"] = [_block(b) for b in content if isinstance(b, dict)]
        out["message"] = m
    if "toolUseResult" in raw:
        out["toolUseResult"] = _slim_tool_use_result(raw["toolUseResult"])
    cm = raw.get("compactMetadata")
    if isinstance(cm, dict):
        out["compactMetadata"] = {k: cm[k] for k in ("trigger", "preTokens", "postTokens", "durationMs") if k in cm}
    return redact(out)


# ---------------------------------------------------------------- L2: evidence record -> events


def _paths(name: str, inp: dict, cwd: str | None) -> list[str]:
    out = []
    for key in ("file_path", "notebook_path", "path"):
        p = inp.get(key)
        if not isinstance(p, str) or not p:
            continue
        if cwd and (p == cwd or p.startswith(cwd.rstrip("/") + "/")):
            p = os.path.relpath(p, cwd)
        else:
            p = p.replace(os.path.expanduser("~"), "~", 1)
        out.append(p)
    return out


def _tool_call(ev: dict, b: dict, base: dict, i: int) -> dict:
    name = b.get("name") or "?"
    inp = b.get("input") or {}
    e = {**base, "block": i, "kind": "tool_call", "tool": name, "tool_use_id": b.get("id"),
         "input_hash": b.get("_input_hash"), "input_chars": b.get("_input_chars"), "status": "pending",
         "attribution_skill": ev.get("attributionSkill")}
    if name == "Bash" and isinstance(inp.get("command"), str):
        e["command_class"] = command_class(inp["command"])
        e["command_template"] = normalize_command(inp["command"])
        if opens_pr(inp["command"]):
            e["opens_pr"] = 1
        files = file_args(inp["command"], ev.get("cwd"))
        if files:
            e["arg_files"] = json.dumps(files)
    elif name == "Skill" and isinstance(inp.get("skill"), str):
        e["skill"] = inp["skill"]
    elif name == "Read":
        m = SKILL_FILE.search(str(inp.get("file_path", "")))
        if m:
            e["skill"] = m.group(1)
    elif name in ("Agent", "Task") and isinstance(inp.get("subagent_type"), str):
        e["subagent_type"] = inp["subagent_type"]
    if name in ("Agent", "Task"):
        # What was delegated, so the same delegation can be matched across runs (no text is kept)
        e["fingerprint"] = fingerprint(f"{inp.get('description', '')} {str(inp.get('prompt', ''))[:400]}")
    hosts = hosts_of(name, inp)
    if hosts:
        e["hosts"] = json.dumps(hosts)
    paths = _paths(name, inp, ev.get("cwd"))
    if paths:
        e["paths"] = json.dumps(paths)
    return e


def _result_update(ev: dict, b: dict, line_no: int) -> dict:
    text = b.get("content") or ""
    pd = ev.get("permissionDecision") if isinstance(ev.get("permissionDecision"), dict) else {}
    tu = ev.get("toolUseResult")
    tu_text = tu if isinstance(tu, str) else ""
    low = f"{text}\n{tu_text}".lower()
    upd: dict[str, Any] = {
        "tool_use_id": b.get("tool_use_id"), "result_line": line_no, "result_ts": ev.get("timestamp"),
        "result_chars": b.get("_chars"), "decided_by": pd.get("source"),
    }
    if isinstance(tu, dict):
        if "userModified" in tu:
            upd["user_modified"] = int(bool(tu["userModified"]))
        if isinstance(tu.get("agentId"), str):
            upd["subagent_id"] = tu["agentId"]
    if pd.get("decision") == "reject":
        upd["status"] = "rejected_by_you" if str(pd.get("source", "")).startswith("user") else "blocked"
        upd["reason"] = pd.get("classifierCategory") or pd.get("reasonType")
        upd["rule_source"] = pd.get("ruleSource")
    # The wording checks read only failed results: a successful call can print these words (a file or log that
    # contains them) without anything being rejected or interrupted.
    elif b.get("is_error") and ("user rejected" in low or "doesn't want to proceed" in low
                                or "doesn't want to take this action" in low):
        upd["status"], upd["decided_by"] = "rejected_by_you", upd["decided_by"] or "user"
    elif (isinstance(tu, dict) and tu.get("interrupted")) or (b.get("is_error") and "interrupted by user" in low):
        upd["status"] = "interrupted"
    elif b.get("is_error"):
        if "permission" in low and "denied" in low:
            upd["status"] = "blocked"
        else:
            upd["status"] = "error"
            upd["exit_code"], upd["error_template"], soft = error_facts(text)
            upd["soft_error"] = int(soft)
    else:
        upd["status"] = "ok"
        pr = pr_opened(text)  # the kept result holds its last 2 KB, where the URL is
        if pr:  # kept only when the call ran `gh pr create` (ingest.apply_events checks the command)
            upd["pr_repo"], upd["pr_number"] = pr
    return upd


def extract(ev: dict, line_no: int, said: SessionText | None = None) -> tuple[list[dict], list[dict]]:
    """L2 events from one L1 record, and updates for earlier tool calls whose results this record holds. `said` is
    what the transcript showed before this record, to tell a paste of the session's own output from new text."""
    t = ev.get("type")
    base = {"line_no": line_no, "ts": ev.get("timestamp")}
    events: list[dict] = []
    results: list[dict] = []

    if t == "system":
        sub = ev.get("subtype")
        if sub == "compact_boundary":
            cm = ev.get("compactMetadata") or {}
            events.append({**base, "block": 0, "kind": "compaction", "trigger": cm.get("trigger"),
                           "pre_tokens": cm.get("preTokens"), "post_tokens": cm.get("postTokens")})
        elif sub == "turn_duration" and isinstance(ev.get("durationMs"), int):
            events.append({**base, "block": 0, "kind": "turn_end", "duration_ms": ev["durationMs"]})
        return events, results

    msg = ev.get("message") or {}
    content = [b for b in (msg.get("content") or []) if isinstance(b, dict)]

    if t == "assistant":
        usage = msg.get("usage")
        if ev.get("requestId") and isinstance(usage, dict):
            split = units.split_of(usage)
            tin = sum(v for k, v in split.items() if k != "output")
            events.append({**base, "block": -1, "kind": "usage", "request_id": ev["requestId"],
                           "model": msg.get("model"), "tokens_in": tin, "tokens_out": usage.get("output_tokens"),
                           "tokens_input": split["input"], "tokens_cache_write_5m": split["cache_write_5m"],
                           "tokens_cache_write_1h": split["cache_write_1h"], "tokens_cache_read": split["cache_read"],
                           "usage_mode": units.mode_of(usage)})
        for i, b in enumerate(content):
            if b.get("type") == "text" and (b.get("text") or "").strip():
                events.append({**base, "block": i, "kind": "reply", "chars": b.get("_chars"),
                               "stop_reason": msg.get("stop_reason"), "attribution_skill": ev.get("attributionSkill")})
            elif b.get("type") == "tool_use":
                events.append(_tool_call(ev, b, base, i))
        return events, results

    if t != "user":
        return events, results

    for b in content:
        if b.get("type") == "tool_result":
            results.append(_result_update(ev, b, line_no))
    if ev.get("isMeta") or ev.get("isCompactSummary"):
        return events, results
    typed = [b for b in content if b.get("type") in ("text", "image")]
    if not typed:
        return events, results
    text = "\n".join(b.get("text", "") for b in typed if b.get("type") == "text").strip()
    images = sum(1 for b in typed if b.get("type") == "image")
    origin = ev.get("origin")
    origin = origin.get("kind") if isinstance(origin, dict) else None
    origin = origin or ev.get("turnOrigin")
    if ev.get("isSidechain") and origin is None:
        origin = "parent_agent"  # a subagent's task, written by the agent that started it
    e = {**base, "block": 0, "origin": origin}

    if origin not in (None, "human", "parent_agent"):
        events.append({**e, "kind": "notice"})  # Claude Code wrote it (a task finishing, another session)
    elif SLASH_NAME.search(text):
        name = SLASH_NAME.search(text).group(1)
        args = SLASH_ARGS.search(text)
        args_text = clean_prompt(args.group(1))[0] if args else ""
        events.append({**e, "kind": "slash", "skill": name, "words": len(words(args_text)),
                       "fingerprint": fingerprint(f"{name} {args_text}"), "word_hashes": word_hashes(args_text)})
    elif text.startswith("[Request interrupted by user"):
        events.append({**e, "kind": "interrupt"})
    elif text.startswith("<bash-input>"):
        m = BASH_INPUT.search(text)
        events.append({**e, "kind": "own_command", "command_class": command_class(m.group(1) if m else "")})
    elif text.startswith(("<bash-stdout>", "<bash-stderr>", "<local-command", "<command-message")):
        pass  # output of your own command, or Claude Code's command bookkeeping
    else:
        cleaned, pasted = clean_prompt(text)
        if INVESTIGATION_MARKER in cleaned:
            e["origin"] = "investigation"
        if cleaned or images:
            events.append({**e, "kind": "prompt", "words": len(words(cleaned)), "pasted_chars": pasted,
                           "quoted_chars": quoted_chars(text, said) if pasted else 0,
                           "images": images, "via_button": int(ev.get("promptSource") == "suggestion_accepted"),
                           "fingerprint": fingerprint(cleaned), "word_hashes": word_hashes(cleaned)})
    return events, results
