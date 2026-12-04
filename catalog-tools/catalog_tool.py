#!/usr/bin/env python3
"""Maintainer tool that builds the catalog of public skills shipped inside the Parkho plugin.

Nothing here runs on users' machines. A Parkho maintainer runs it before a release; only its output,
parkho/catalog/, ships. Each step is a subcommand:

  fetch   pin a commit SHA for every source and download each item's files at that SHA
  scan    hash the files, read the licence, flag anything that runs code or looks risky, sort into categories
  draft   write the entry fields a person (or a model) fills in: signals, use_when, operations, kind_of_help
  review  list what needs a person's review and record their verdict; code never approves anything
  build   write catalog.json with only the entries approved at their current SHA, and copy licensed text-only skills

  python3 catalog_tool.py fetch  --sources sources.json --work WORK
  python3 catalog_tool.py scan   --work WORK
  python3 catalog_tool.py draft  --work WORK --out drafts.json
  python3 catalog_tool.py review --drafts drafts.json --reviews reviews.json [--approve ID --by NAME]
  python3 catalog_tool.py build  --work WORK --drafts drafts.json --reviews reviews.json --out ../parkho/catalog

Standard library only, Python 3.9+. README.md explains the workflow; ../parkho/catalog/FORMAT.md the output.
"""
from __future__ import annotations

import argparse
import copy
import datetime
import hashlib
import http.client
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tarfile
import textwrap
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

FORMAT = 1
USER_AGENT = "parkho-catalog-tool"
API = "https://api.github.com"

# Licences that let Parkho redistribute a skill's files inside a release (D9). Anything else is linked, not copied.
COPYABLE_LICENCES = {"MIT", "Apache-2.0", "BSD-2-Clause", "BSD-3-Clause", "ISC", "MPL-2.0", "CC0-1.0", "Unlicense"}
COPYLEFT_LICENCES = {"GPL-2.0", "GPL-3.0", "LGPL-2.1", "LGPL-3.0", "AGPL-3.0"}
LICENCE_NAMES = {  # how a `license:` field may spell each licence, mapped to its SPDX id
    "MIT": "MIT", "MIT License": "MIT", "Expat": "MIT",
    "Apache-2.0": "Apache-2.0", "Apache 2.0": "Apache-2.0", "Apache-2": "Apache-2.0",
    "Apache License 2.0": "Apache-2.0", "Apache License, Version 2.0": "Apache-2.0", "Apache License Version 2.0": "Apache-2.0",
    "BSD-2-Clause": "BSD-2-Clause", "BSD-3-Clause": "BSD-3-Clause", "ISC": "ISC",
    "MPL-2.0": "MPL-2.0", "MPL 2.0": "MPL-2.0", "CC0-1.0": "CC0-1.0", "CC0": "CC0-1.0",
    "Unlicense": "Unlicense", "The Unlicense": "Unlicense",
    "GPL-2.0": "GPL-2.0", "GPL-2.0-only": "GPL-2.0", "GPL-2.0-or-later": "GPL-2.0", "GPLv2": "GPL-2.0",
    "GPL-3.0": "GPL-3.0", "GPL-3.0-only": "GPL-3.0", "GPL-3.0-or-later": "GPL-3.0", "GPLv3": "GPL-3.0",
    "LGPL-2.1": "LGPL-2.1", "LGPL-2.1-only": "LGPL-2.1", "LGPL-2.1-or-later": "LGPL-2.1",
    "LGPL-3.0": "LGPL-3.0", "LGPL-3.0-only": "LGPL-3.0", "LGPL-3.0-or-later": "LGPL-3.0",
    "AGPL-3.0": "AGPL-3.0", "AGPL-3.0-only": "AGPL-3.0", "AGPL-3.0-or-later": "AGPL-3.0",
}
LICENCE_FILE = re.compile(r"^(licen[cs]e|copying|unlicense)([.-].*)?$", re.I)
NOTICE_FILE = re.compile(r"^notice([.-].*)?$", re.I)
# The exact names Parkho's installer (public_install) looks for before it copies a skill.
RUNTIME_LICENCE_NAMES = ("LICENSE", "LICENSE.txt", "LICENSE.md", "NOTICE")

KINDS = ("skill", "plugin", "mcp_server")
KINDS_OF_HELP = ("capability", "preference")
# Who published an item. D7: only the first two may ship anything that runs code. anthropic_listed is a plugin
# someone else wrote that an Anthropic marketplace lists (D3 accepts it as a source), so it may ship text only.
PUBLISHER_CLASSES = ("anthropic", "service_own", "anthropic_listed")
CREDIBLE_FOR_CODE = ("anthropic", "service_own")
HIGH_GAIN_CATEGORIES = ("toolchain_service", "domain_tooling", "assets_templates")
CATEGORIES = HIGH_GAIN_CATEGORIES + ("generic_process", "unsorted")
SIGNAL_KEYS = ("commands", "hosts", "manifest_deps", "files")
# Only these show that a user did the work; manifest_deps only rank (the runtime's catalog.py).
MATCHING_SIGNALS = ("commands", "hosts", "files")
ECOSYSTEMS = ("npm", "cargo", "pypi", "go", "swift")

# Flags that mean the item can run something on the user's machine; any of them makes its class runs_code.
CODE_FLAGS = {"scripts_dir", "executable_file", "code_file", "hooks", "mcp_server", "lsp_server", "bash_allowed",
              "command_injection", "curl_pipe_shell"}
# Flags a reviewer must name in --accept-flags when approving, because the report's gates reject them by default.
HARD_FLAGS = {"binary_file", "archive_file", "pyc_file", "office_file", "large_file", "whitespace_padding",
              "invisible_unicode", "base64_blob", "curl_pipe_shell", "symlink"}
# Flags no approval can override.
NEVER_FLAGS = {"unpinned_in_marketplace", "mcp_namespace_mismatch"}
LICENCE_STATE_FLAGS = {"none": "licence_none", "unclear": "licence_unclear", "proprietary": "licence_proprietary",
                       "conflict": "licence_conflict", "copyleft": "licence_copyleft",
                       "not_allowlisted": "licence_not_allowlisted"}

MAX_FILE_BYTES = 256 * 1024
TEXT_SCAN_BYTES = 4 * 1024 * 1024
CODE_EXTENSIONS = {".py", ".sh", ".bash", ".zsh", ".fish", ".js", ".mjs", ".cjs", ".ts", ".mts", ".cts", ".jsx",
                   ".tsx", ".rb", ".pl", ".php", ".go", ".rs", ".ps1", ".psm1", ".bat", ".cmd", ".lua", ".swift",
                   ".java", ".kt", ".kts", ".scala", ".c", ".cc", ".cpp", ".cs", ".r", ".jl", ".ex", ".exs",
                   ".dart", ".groovy", ".applescript", ".scpt", ".vbs", ".wasm", ".exe", ".dll", ".so", ".dylib"}
ARCHIVE_EXTENSIONS = {".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".zst", ".7z", ".rar", ".jar", ".war", ".whl",
                      ".egg", ".dmg", ".pkg", ".deb", ".rpm", ".apk", ".nupkg", ".crx", ".vsix"}
OFFICE_EXTENSIONS = {".doc", ".docx", ".docm", ".dot", ".dotx", ".xls", ".xlsx", ".xlsm", ".xlt", ".xltx", ".ppt",
                     ".pptx", ".pptm", ".pot", ".potx", ".odt", ".ods", ".odp", ".rtf"}
PYC_EXTENSIONS = {".pyc", ".pyo"}
# Images, fonts and media are common in asset skills and cannot run, so they get a soft flag of their own.
MEDIA_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".tif", ".tiff", ".ttf", ".otf",
                    ".woff", ".woff2", ".mp3", ".wav", ".mp4", ".mov", ".webm"}

# Zero-width, bidi, tag and variation-selector characters: they hide text from a reviewer. U+200D (emoji joiner)
# and U+FE0E/U+FE0F (emoji presentation) are left out because ordinary emoji use them.
INVISIBLE = re.compile("[­᠎​‌‎‏‪-‮⁠-⁤⁦-⁩"
                       "︀-︍﻿\U000e0000-\U000e007f\U000e0100-\U000e01ef]")
BASE64_BLOB = re.compile(r"[A-Za-z0-9+/]{200,}={0,2}")
WHITESPACE_RUN = re.compile(r"\s{2000,}")
CURL_PIPE_SHELL = re.compile(
    r"\b(?:curl|wget)\b[^\n|]*\|\s*(?:sudo\s+(?:-\w+\s+)*)?(?:ba|z|da|k|fi)?sh\b"
    r"|\b(?:curl|wget)\b[^\n|]*\|\s*(?:sudo\s+)?(?:python3?|node|perl|ruby)\b"
    r"|\b(?:ba|z)?sh\s+(?:-c\s+)?[\"']?\$\(\s*(?:curl|wget)\b"
    r"|\b(?:ba|z)?sh\s+<\(\s*(?:curl|wget)\b"
    r"|\b(?:iwr|irm|Invoke-WebRequest|Invoke-RestMethod)\b[^\n|]*\|\s*iex\b", re.I)
REMOTE_FETCH = re.compile(
    r"\b(?:curl|wget|Invoke-WebRequest|Invoke-RestMethod|iwr|irm)\b[^\n]{0,200}?\bhttps?://"
    r"|\b(?:requests|httpx)\.(?:get|post)\(\s*[\"']https?://"
    r"|\burlopen\(\s*[\"']https?://"
    r"|\bfetch\(\s*[\"'`]https?://"
    r"|\bWebFetch\b", re.I)
INSTALL_STEP = re.compile(
    r"\b(?:pip3?|pipx|uv\s+pip)\s+install\b|\bnpm\s+(?:i|install)\s+(?:-g|--global)\b"
    r"|\b(?:brew|cargo|gem|go)\s+install\b|\bapt(?:-get)?\s+install\b", re.I)
# Claude Code runs !`command` (and ```! blocks) in skills and slash commands before the model sees the text.
COMMAND_INJECTION = re.compile(r"!`[^`\n]+`|^```!", re.M)

# Programs that fetch and run a package at launch time, so the pinned SHA does not pin what runs.
LAUNCHERS = {"npx", "pnpx", "bunx", "uvx", "pipx", "docker", "podman", "deno"}
# Signals so common they would match nearly every user; a reviewer must pick something specific instead.
BROAD_COMMANDS = {"sh", "bash", "zsh", "fish", "cd", "ls", "cat", "echo", "grep", "rg", "find", "sed", "awk", "head",
                  "tail", "python", "python3", "node", "npm", "npx", "uvx", "pip", "pip3", "git", "make", "curl",
                  "wget", "claude"}
BROAD_GLOBS = {"*.md", "*.txt", "*.json"}

# Category seeds. A person decides in the end (category_overrides); these only sort the obvious cases.
GENERIC_PROCESS_WORDS = ("code review", "review code", "reviewing code", "pr review", "pull request review",
                         "review pull requests", "test driven", "tdd", "unit test", "unit tests", "write tests",
                         "writing tests", "testing", "refactor", "refactoring", "debugging", "best practices",
                         "clean code", "code quality", "commit message", "commit messages", "brainstorm",
                         "brainstorming", "planning", "pair programming", "simplify code", "code simplification")
DOMAIN_WORDS = ("pdf", "docx", "xlsx", "pptx", "spreadsheet", "spreadsheets", "word document", "powerpoint",
                "excel", "latex", "jupyter", "notebook", "bioinformatics", "genomics", "chemistry", "molecular",
                "finance", "accounting", "legal", "geospatial", "gis", "audio", "video", "image processing",
                "dicom", "fhir")
ASSET_WORDS = ("template", "templates", "brand", "branding", "theme", "themes", "style guide", "design system",
               "font", "fonts", "icon set", "slides", "logo", "boilerplate", "starter kit")
SERVICE_MARKET_CATEGORIES = {"database", "monitoring", "deployment", "location", "migration"}
FILE_WORDS = {"pdf": "*.pdf", "docx": "*.docx", "xlsx": "*.xlsx", "pptx": "*.pptx", "csv": "*.csv",
              "ipynb": "*.ipynb", "dockerfile": "Dockerfile", "proto": "*.proto"}

# Entry fields the scan decides; a draft must agree with the current scan on all of them before it can ship.
SCAN_FIELDS = ("id", "kind", "name", "source", "content_hash", "files", "licence", "class", "flags", "category",
               "install")
# Entry fields a person (or a model, then a person) writes in drafts.json.
EDITABLE_FIELDS = ("publisher_class", "service", "description", "kind_of_help", "signals", "use_when", "operations")
SEEDED_FIELDS = ("kind_of_help", "signals", "use_when", "operations")


class FetchError(Exception):
    pass


class Unsupported(FetchError):
    """A marketplace entry this tool cannot fetch (npm or command sources, non-GitHub hosts): skipped, not failed."""


# ---------------------------------------------------------------------------------------------------------- helpers

def now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def read_json(path: Path | str):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def write_json(path: Path | str, data) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def read_text(path: Path, limit: int = TEXT_SCAN_BYTES) -> str:
    with open(path, "rb") as fh:
        return fh.read(limit).decode("utf-8", errors="replace")


def repo_key(repo: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", repo.replace("/", "__"))


def safe_id(item_id: str) -> str:
    """Folder name for an entry's files: ids hold slashes, folder names must not."""
    return re.sub(r"[^A-Za-z0-9._-]", "_", item_id.replace("/", "__"))


def item_id(repo: str, path: str) -> str:
    return f"{repo}/{path}" if path else repo


def clean_rel(path: str) -> str:
    """A repository-relative path from a marketplace entry, without ./ and trailing slashes; never escapes the repo."""
    p = posixpath.normpath(path.strip() or ".")
    if p in (".", "./"):
        return ""
    if p.startswith("/") or p == ".." or p.startswith("../"):
        raise Unsupported(f"path {path!r} leaves the repository")
    return p


def github_repo(url: str) -> str | None:
    m = re.match(r"^(?:https://github\.com/|git@github\.com:)([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$", url)
    return f"{m.group(1)}/{m.group(2)}" if m else None


def check_sha(sha: str, where: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha or ""):
        raise FetchError(f"{where}: {sha!r} is not a full commit SHA")
    return sha


def path_order(rel: str) -> list[str]:
    """Sort key that orders relative paths the way Python orders Path objects: folder by folder."""
    return rel.split("/")


def list_files(root: Path) -> list[tuple[str, Path]]:
    """Regular files under root as (POSIX relative path, path), in path_order. .git is skipped; symlinks are skipped
    here because fetch records them as flags instead of following them."""
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d != ".git"]
        for name in filenames:
            path = Path(dirpath) / name
            if path.is_symlink() or not path.is_file():
                continue
            out.append((path.relative_to(root).as_posix(), path))
    out.sort(key=lambda pair: path_order(pair[0]))
    return out


def hash_files(files: list[tuple[str, Path]]) -> str:
    """The content_hash the Parkho runtime recomputes before it copies a skill (catalog.content_hash): sha256 over
    utf8(relative path) + NUL + bytes + NUL for every file, in path_order, as a bare hex digest."""
    h = hashlib.sha256()
    for rel, path in sorted(files, key=lambda pair: path_order(pair[0])):
        h.update(rel.encode("utf-8") + b"\0" + path.read_bytes() + b"\0")
    return h.hexdigest()


def content_hash(root: Path) -> str:
    return hash_files(list_files(root))


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def git_blob_id(data: bytes, id_length: int) -> str:
    algo = hashlib.sha256 if id_length == 64 else hashlib.sha1
    return algo(b"blob %d\0" % len(data) + data).hexdigest()


def line_of(text: str, index: int) -> int:
    return text.count("\n", 0, index) + 1


# -------------------------------------------------------------------------------------------------- repository access

def _open(url: str, accept: str | None = None, token: str | None = None):
    headers = {"User-Agent": USER_AGENT}
    if accept:
        headers["Accept"] = accept
    if token and url.startswith(API + "/"):  # the token goes to the API only, never to raw or codeload hosts
        headers["Authorization"] = f"Bearer {token}"
    try:
        return urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=120)
    except urllib.error.HTTPError as e:
        hint = " (rate limited: set GITHUB_TOKEN)" if e.code in (403, 429) and url.startswith(API) else ""
        raise FetchError(f"GET {url}: HTTP {e.code}{hint}") from None
    except urllib.error.URLError as e:
        raise FetchError(f"GET {url}: {e.reason}") from None


TRIES = 3  # a response cut short or a dropped connection is tried again; HTTP errors are not


def _retrying(do, url: str):
    for attempt in range(1, TRIES + 1):
        try:
            return do()
        except (http.client.HTTPException, OSError) as e:  # FetchError (an HTTP status) passes straight through
            if attempt == TRIES:
                raise FetchError(f"GET {url}: {type(e).__name__} after {TRIES} tries") from None
            time.sleep(2 * attempt)


def http_get(url: str, accept: str | None = None, token: str | None = None) -> bytes:
    def do():
        with _open(url, accept, token) as resp:
            return resp.read()
    return _retrying(do, url)


def http_download(url: str, dest: Path) -> None:
    def do():
        with _open(url) as resp, open(dest, "wb") as out:
            shutil.copyfileobj(resp, out)
    _retrying(do, url)


class LocalRepo:
    """A git repository on this machine: mirrors and test fixtures, so the tool also works offline."""

    def __init__(self, repo: str, location: str):
        self.repo = repo
        self.location = location

    def _git(self, *args: str) -> bytes:
        r = subprocess.run(["git", "-C", self.location, *args], capture_output=True)
        if r.returncode != 0:
            raise FetchError(f"{self.repo} ({self.location}): git {' '.join(args)}: "
                             f"{r.stderr.decode('utf-8', 'replace').strip()}")
        return r.stdout

    def resolve(self, ref: str) -> str:
        return self._git("rev-parse", "--verify", f"{ref}^{{commit}}").decode().strip()

    def download_archive(self, sha: str, dest: Path) -> None:
        dest.write_bytes(self._git("archive", "--format=tar", "--prefix=archive/", sha))

    def listing(self, sha: str) -> list[dict]:
        out = []
        for record in self._git("ls-tree", "-r", "-z", "--full-tree", sha).split(b"\0"):
            if not record:
                continue
            meta, path = record.split(b"\t", 1)
            mode, kind, obj = meta.decode().split(" ")
            out.append({"path": path.decode("utf-8", "surrogateescape"), "mode": mode, "type": kind, "sha": obj})
        return out

    def blob(self, sha: str, path: str) -> bytes:
        return self._git("cat-file", "blob", f"{sha}:{path}")


class GitHubRepo:
    """A public repository on github.com: the REST API pins and lists, codeload serves the archive, raw serves
    single files."""

    def __init__(self, repo: str, token: str | None):
        self.repo = repo
        self.token = token

    def resolve(self, ref: str) -> str:
        url = f"{API}/repos/{self.repo}/commits/{urllib.parse.quote(ref, safe='')}"
        return http_get(url, accept="application/vnd.github.sha", token=self.token).decode().strip()

    def download_archive(self, sha: str, dest: Path) -> None:
        http_download(f"https://codeload.github.com/{self.repo}/tar.gz/{sha}", dest)

    def listing(self, sha: str) -> list[dict]:
        url = f"{API}/repos/{self.repo}/git/trees/{sha}?recursive=1"
        data = json.loads(http_get(url, accept="application/vnd.github+json", token=self.token))
        if data.get("truncated"):
            raise FetchError(f"{self.repo}@{sha}: GitHub truncated the file listing, so the files cannot be checked")
        return [{"path": e["path"], "mode": e["mode"], "type": e["type"], "sha": e["sha"]}
                for e in data["tree"] if e["type"] in ("blob", "commit")]

    def blob(self, sha: str, path: str) -> bytes:
        return http_get(f"https://raw.githubusercontent.com/{self.repo}/{sha}/{urllib.parse.quote(path)}")


def in_prefix(path: str, prefix: str) -> bool:
    return prefix == "" or path == prefix or path.startswith(prefix + "/")


def extract_archive(archive: Path, dest: Path, wanted: set[str]) -> None:
    """Writes the regular files whose path (after the archive's top folder) git listed. Paths come from git's own
    listing, so a hostile archive member such as ../x or /etc/x can never be written."""
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive, "r:*") as tar:
        for member in tar:
            if not member.isfile():
                continue
            parts = member.name.split("/", 1)
            if len(parts) != 2 or parts[1] not in wanted:
                continue
            source = tar.extractfile(member)
            if source is None:
                continue
            target = dest / parts[1]
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(target, "wb") as out:
                shutil.copyfileobj(source, out)


def tree_meta_path(work: Path, repo: str, sha: str) -> Path:
    return work / "trees" / repo_key(repo) / f"{sha}.json"


def materialise(work: Path, src, sha: str, prefix: str) -> str:
    """Puts repo@sha's files under prefix, plus the files at the repository root (for the licence fallback), into
    WORK/trees/<repo>/<sha>/ byte for byte as git stores them, and returns that folder relative to WORK.

    The archive is only the fast path. Every file is checked against the commit's own tree listing, and anything the
    archive left out or rewrote (export-ignore and export-subst in .gitattributes) is read blob by blob, because
    Claude Code installs from a git clone, which honours neither, and the review must see what users get."""
    rel = Path("trees") / repo_key(src.repo) / sha
    dest = work / rel
    meta_file = tree_meta_path(work, src.repo, sha)
    meta = read_json(meta_file) if meta_file.exists() else {"prefixes": [], "symlinks": [], "submodules": []}
    if any(in_prefix(prefix, done) for done in meta["prefixes"]):
        return rel.as_posix()
    listing = src.listing(sha)
    wanted = {e["path"]: e for e in listing if in_prefix(e["path"], prefix) or "/" not in e["path"]}
    seen = {}
    for path in wanted:
        if path.startswith("/") or ".." in path.split("/") or ".git" in path.split("/"):
            raise FetchError(f"{src.repo}@{sha}: refusing path {path!r}")
        folded = path.casefold()  # macOS folders ignore case, so two such paths would overwrite each other
        if folded in seen:
            raise FetchError(f"{src.repo}@{sha}: {seen[folded]!r} and {path!r} differ only in case")
        seen[folded] = path
    blobs = {p: e for p, e in wanted.items() if e["type"] == "blob" and e["mode"] != "120000"}
    archive = work / "downloads" / f"{repo_key(src.repo)}@{sha}.tar"
    if not archive.exists():
        archive.parent.mkdir(parents=True, exist_ok=True)
        part = archive.with_name(archive.name + ".part")
        src.download_archive(sha, part)
        part.replace(archive)
    extract_archive(archive, dest, set(blobs))
    for path, e in sorted(blobs.items()):
        target = dest / path
        data = target.read_bytes() if target.is_file() else None
        if data is None or git_blob_id(data, len(e["sha"])) != e["sha"]:
            data = src.blob(sha, path)
            if git_blob_id(data, len(e["sha"])) != e["sha"]:
                raise FetchError(f"{src.repo}@{sha}: {path} does not match its git blob")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        os.chmod(target, 0o755 if e["mode"] == "100755" else 0o644)
    for path, e in sorted(wanted.items()):
        if e["mode"] == "120000" and path not in meta["symlinks"]:
            meta["symlinks"].append(path)
        if e["type"] == "commit" and path not in meta["submodules"]:
            meta["submodules"].append(path)
    meta["prefixes"].append(prefix)
    write_json(meta_file, meta)
    return rel.as_posix()


# ------------------------------------------------------------------------------------------------------------ fetch

class Fetcher:
    def __init__(self, work: Path, sources: dict, base_dir: Path, token: str | None, only: list[str]):
        self.work = work
        self.sources = sources
        self.base_dir = base_dir
        self.token = token
        self.only = only
        self.mirrors = sources.get("mirrors") or {}
        self.items: list[dict] = []
        self.skipped: list[dict] = []
        self.failed: list[dict] = []
        self.ids: set[str] = set()

    def source(self, repo: str, location: str | None = None):
        location = location or self.mirrors.get(repo)
        if location:
            path = Path(location).expanduser()
            if not path.is_absolute():
                path = self.base_dir / path
            return LocalRepo(repo, str(path.resolve()))
        return GitHubRepo(repo, self.token)

    def pin(self, src, spec: dict) -> str:
        sha = spec.get("sha") or src.resolve(spec.get("ref", "HEAD"))
        check_sha(sha, src.repo)
        print(f"pinned {src.repo} at {sha}", file=sys.stderr)
        return sha

    def wanted(self, iid: str) -> bool:
        return not self.only or any(o in iid for o in self.only)

    def add(self, item: dict) -> None:
        if item["id"] in self.ids:
            self.skipped.append({"id": item["id"], "reason": "listed by more than one source; kept the first"})
            return
        self.ids.add(item["id"])
        self.items.append(item)

    def run(self, step, spec: dict) -> None:
        try:
            step(spec)
        except FetchError as e:
            self.failed.append({"source": spec.get("repo"), "error": str(e)})
            print(f"failed: {e}", file=sys.stderr)

    def marketplace(self, spec: dict, service: str | None = None) -> None:
        repo = spec["repo"]
        src = self.source(repo, spec.get("location"))
        sha = self.pin(src, spec)
        tree = materialise(self.work, src, sha, "")
        manifest = self.work / tree / ".claude-plugin" / "marketplace.json"
        if not manifest.is_file():
            raise FetchError(f"{repo}@{sha}: no .claude-plugin/marketplace.json")
        market = read_json(manifest)
        for entry in market.get("plugins", []):
            label = f"{market.get('name')}:{entry.get('name')}"
            try:
                self.marketplace_entry(repo, sha, tree, market.get("name"), entry, service)
            except Unsupported as e:
                self.skipped.append({"id": label, "reason": str(e)})
            except FetchError as e:
                self.failed.append({"source": label, "error": str(e)})
                print(f"failed: {label}: {e}", file=sys.stderr)

    def marketplace_entry(self, repo: str, sha: str, tree: str, market_name: str, entry: dict,
                          service: str | None) -> None:
        name = entry.get("name")
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", name):
            raise Unsupported("plugin entry without a usable name")
        origin = {"source": "marketplace", "marketplace": market_name, "marketplace_repo": repo,
                  "marketplace_sha": sha, "entry": entry, "service": service, "unpinned": False,
                  "in_marketplace_repo": False}
        source = entry.get("source")
        if isinstance(source, str):
            path = clean_rel(source)
            item = {"id": item_id(repo, path), "kind": "plugin", "name": name, "repo": repo, "path": path,
                    "sha": sha, "ref": None, "tree": tree, "origin": origin}
            origin["in_marketplace_repo"] = True
            if not self.wanted(item["id"]):
                return
            if not (self.work / tree / path).is_dir():
                raise Unsupported(f"{path or '.'} is missing at {sha}")
            self.add(item)
            return
        kind = source.get("source") if isinstance(source, dict) else None
        if kind == "github":
            other = source.get("repo")
        elif kind in ("url", "git-subdir"):
            other = github_repo(source.get("url", ""))
            if not other:
                raise Unsupported(f"not a GitHub repository: {source.get('url')}")
        else:
            raise Unsupported(f"source type {kind!r} is not supported")
        path = clean_rel(source.get("path", ""))
        item = {"id": item_id(other, path), "kind": "plugin", "name": name, "repo": other, "path": path,
                "sha": source.get("sha"), "ref": source.get("ref"), "origin": origin}
        if not self.wanted(item["id"]):
            return
        other_src = self.source(other)
        if not item["sha"]:
            # Claude Code would install whatever the ref points at, so this entry can never ship (NEVER_FLAGS);
            # it is still fetched so the reviewer can see it.
            origin["unpinned"] = True
            item["sha"] = other_src.resolve(source.get("ref", "HEAD"))
        check_sha(item["sha"], other)
        item["tree"] = materialise(self.work, other_src, item["sha"], path)
        if not (self.work / item["tree"] / path).is_dir():
            raise Unsupported(f"{other}: {path or '.'} is missing at {item['sha']}")
        self.add(item)

    def skill_repo(self, spec: dict, service: str | None = None) -> None:
        repo = spec["repo"]
        src = self.source(repo, spec.get("location"))
        sha = self.pin(src, spec)
        tree = materialise(self.work, src, sha, "")
        root = self.work / tree
        bundles = plugin_bundles(root, repo)
        for skill_md in sorted(root.rglob("SKILL.md")):
            if not skill_md.is_file() or skill_md.is_symlink():
                continue
            path = skill_md.parent.relative_to(root).as_posix()
            path = "" if path == "." else path
            origin = {"source": "service_repo" if service else "skill_repo", "service": service,
                      "bundled_in": bundles.get(path), "unpinned": False}
            item = {"id": item_id(repo, path), "kind": "skill", "name": skill_md.parent.name if path else
                    repo.split("/")[1], "repo": repo, "path": path, "sha": sha, "ref": spec.get("ref"),
                    "tree": tree, "origin": origin}
            if self.wanted(item["id"]):
                self.add(item)

    def service_repo(self, spec: dict) -> None:
        service = spec.get("service")
        if not service:
            raise FetchError(f"{spec.get('repo')}: service_repos entries need a service (domain or GitHub org)")
        take = spec.get("take", "skills")
        if take == "marketplace":
            self.marketplace(spec, service)
        elif take == "skills":
            self.skill_repo(spec, service)
        elif take == "items":
            self.listed_items(spec, service)
        else:
            raise FetchError(f"{spec.get('repo')}: take must be marketplace, skills or items, not {take!r}")

    def listed_items(self, spec: dict, service: str) -> None:
        repo = spec["repo"]
        src = self.source(repo, spec.get("location"))
        sha = self.pin(src, spec)
        for listed in spec.get("items", []):
            kind = listed.get("kind")
            if kind not in ("skill", "mcp_server"):
                raise FetchError(f"{repo}: listed items are skills or mcp_servers; plugins come from a marketplace")
            path = clean_rel(listed.get("path", ""))
            origin = {"source": "service_repo", "service": service, "registry_name": listed.get("registry_name"),
                      "bundled_in": None, "unpinned": False}
            name = listed.get("name") or (path.rsplit("/", 1)[-1] if path else repo.split("/")[1])
            item = {"id": item_id(repo, path), "kind": kind, "name": name, "repo": repo, "path": path, "sha": sha,
                    "ref": spec.get("ref"), "origin": origin}
            if not self.wanted(item["id"]):
                continue
            item["tree"] = materialise(self.work, src, sha, path)
            if not (self.work / item["tree"] / path).is_dir():
                raise FetchError(f"{repo}: {path or '.'} is missing at {sha}")
            self.add(item)


def plugin_bundles(root: Path, repo: str) -> dict[str, dict]:
    """Skill folder -> the plugin of this repository's own marketplace that installs it, so a skill that cannot be
    copied (it runs code, or its licence forbids copying) can still point at /plugin install."""
    manifest = root / ".claude-plugin" / "marketplace.json"
    if not manifest.is_file():
        return {}
    market = read_json(manifest)
    out: dict[str, dict] = {}
    for plugin in market.get("plugins", []):
        source = plugin.get("source")
        if not isinstance(source, str) or not plugin.get("name"):
            continue
        try:
            base = clean_rel(source)
        except Unsupported:
            continue
        listed = plugin.get("skills")
        if isinstance(listed, list):
            paths = [posixpath.normpath(posixpath.join(base, p)) for p in listed if isinstance(p, str)]
        else:
            folder = root / base / "skills"
            paths = [posixpath.join(base, "skills", d.name).lstrip("/") for d in sorted(folder.iterdir())
                     if (d / "SKILL.md").is_file()] if folder.is_dir() else []
        for p in paths:
            out.setdefault(p, {"plugin": f"{plugin['name']}@{market.get('name')}", "marketplace_add": repo})
    return out


def cmd_fetch(args) -> int:
    sources_path = Path(args.sources).resolve()
    sources = read_json(sources_path)
    work = Path(args.work).resolve()
    work.mkdir(parents=True, exist_ok=True)
    f = Fetcher(work, sources, sources_path.parent, os.environ.get("GITHUB_TOKEN"), args.only)
    for spec in sources.get("marketplaces", []):
        f.run(f.marketplace, spec)
    for spec in sources.get("skill_repos", []):
        f.run(f.skill_repo, spec)
    for spec in sources.get("service_repos", []):
        f.run(f.service_repo, spec)
    write_json(work / "fetch.json", {"format": FORMAT, "fetched_at": now_iso(), "sources": sources,
                                     "items": f.items, "skipped": f.skipped, "failed": f.failed})
    print(f"fetched {len(f.items)} items, skipped {len(f.skipped)}, failed {len(f.failed)} -> {work / 'fetch.json'}")
    for s in f.skipped:
        print(f"  skipped {s['id']}: {s['reason']}")
    for s in f.failed:
        print(f"  FAILED {s['source']}: {s['error']}")
    return 1 if f.failed else 0


# ------------------------------------------------------------------------------------------------------------- scan

def parse_frontmatter(text: str) -> dict:
    """Top-level keys of a Markdown file's YAML header. The standard library has no YAML parser, so this reads just
    enough for skill headers: plain, quoted and block scalars and simple lists; nested maps come back as raw text."""
    if text.startswith("﻿"):
        text = text[1:]
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    end = next((i for i in range(1, len(lines)) if lines[i].strip() in ("---", "...")), None)
    if end is None:
        return {}
    body = lines[1:end]
    out: dict = {}
    i = 0
    while i < len(body):
        m = re.match(r"([A-Za-z0-9_.-]+)\s*:(?:\s+(.*?))?\s*$", body[i])
        i += 1
        if not m:
            continue
        key, value = m.group(1), (m.group(2) or "").strip()
        block = []
        while i < len(body) and (not body[i].strip() or body[i][:1] in (" ", "\t")
                                 or (value == "" and body[i].startswith("- "))):
            block.append(body[i])
            i += 1
        out[key] = _yaml_value(value, block)
    return out


def _yaml_value(value: str, block: list[str]):
    if value[:1] in ("|", ">"):
        lines = textwrap.dedent("\n".join(block)).split("\n")
        if value[0] == "|":
            return "\n".join(lines).strip()
        paragraphs, current = [], []
        for line in lines:
            if line.strip():
                current.append(line.strip())
            elif current:
                paragraphs.append(" ".join(current))
                current = []
        if current:
            paragraphs.append(" ".join(current))
        return "\n".join(paragraphs)
    if value == "":
        items = [b.strip()[2:].strip() for b in block if b.strip().startswith("- ")]
        return [_yaml_scalar(x) for x in items] if items else textwrap.dedent("\n".join(block)).strip()
    if block:
        value = " ".join([value] + [b.strip() for b in block if b.strip()])
    return _yaml_scalar(value)


def _yaml_scalar(value: str):
    v = value.strip()
    if len(v) >= 2 and v[0] == v[-1] == '"':
        return v[1:-1].replace('\\"', '"').replace("\\n", "\n").replace("\\\\", "\\")
    if len(v) >= 2 and v[0] == v[-1] == "'":
        return v[1:-1].replace("''", "'")
    if v.startswith("[") and v.endswith("]"):
        return [_yaml_scalar(x) for x in v[1:-1].split(",") if x.strip()]
    return re.sub(r"\s+#.*$", "", v)


def read_json_quiet(path: Path) -> dict:
    try:
        data = read_json(path)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def servers_from(config, kind: str, where: str) -> list[dict]:
    """MCP or LSP server launch settings from .mcp.json, .lsp.json, plugin.json or a marketplace entry."""
    if not isinstance(config, dict):
        return []
    if isinstance(config.get("mcpServers"), dict):
        config = config["mcpServers"]
    out = []
    for name, conf in config.items():
        if isinstance(conf, dict):
            out.append({"kind": kind, "name": name, "where": where, "command": conf.get("command"),
                        "args": conf.get("args") if isinstance(conf.get("args"), list) else [],
                        "url": conf.get("url")})
    return out


def is_launcher(server: dict) -> bool:
    command = os.path.basename(str(server.get("command") or ""))
    args = [str(a) for a in server.get("args") or []]
    return command in LAUNCHERS or (command in ("pnpm", "yarn", "bun") and args[:1] in (["dlx"], ["x"]))


def inspect_dir(root: Path, symlinks: list[str] = (), entry: dict | None = None,
                plugin_json: dict | None = None) -> tuple[dict[str, list[str]], list[dict]]:
    """Flags for every file under root, as {flag: [where, ...]} (where = path or path:line, at most five each), and
    the MCP/LSP servers the item declares. FORMAT.md lists what each flag means."""
    found: dict[str, list[str]] = {}

    def add(flag: str, where: str) -> None:
        places = found.setdefault(flag, [])
        if len(places) < 5 and where not in places:
            places.append(where)

    servers: list[dict] = []
    for rel, path in list_files(root):
        parts = rel.split("/")
        name = parts[-1]
        ext = os.path.splitext(name)[1].lower()
        st = path.stat()
        if any(p in ("scripts", "bin") for p in parts[:-1]):
            add("scripts_dir", rel)
        if st.st_mode & 0o111:
            add("executable_file", rel)
        if ext in CODE_EXTENSIONS:
            add("code_file", rel)
        if parts[-2:] == ["hooks", "hooks.json"]:
            add("hooks", rel)
        if name == ".mcp.json":
            add("mcp_server", rel)
            servers += servers_from(read_json_quiet(path), "mcp", rel)
        if name == ".lsp.json":
            add("lsp_server", rel)
            servers += servers_from(read_json_quiet(path), "lsp", rel)
        if ext in ARCHIVE_EXTENSIONS:
            add("archive_file", rel)
        elif ext in PYC_EXTENSIONS or "__pycache__" in parts:
            add("pyc_file", rel)
        elif ext in OFFICE_EXTENSIONS:
            add("office_file", rel)
        if st.st_size > MAX_FILE_BYTES:
            add("large_file", f"{rel} ({st.st_size} bytes)")
        with open(path, "rb") as fh:
            data = fh.read(TEXT_SCAN_BYTES)
        if b"\0" in data[:8192] or not _decodes(data):
            if ext in MEDIA_EXTENSIONS:
                add("media_file", rel)
            elif ext not in ARCHIVE_EXTENSIONS | OFFICE_EXTENSIONS | PYC_EXTENSIONS:
                add("binary_file", rel)
            continue
        text = data.decode("utf-8", errors="replace")
        if text.startswith("#!"):
            add("executable_file", f"{rel} (shebang)")
        _scan_text(text, rel, add, runs_injection=(name == "SKILL.md" or "commands" in parts[:-1]))
        if ext == ".md":
            fm = parse_frontmatter(text)
            tools = fm.get("allowed-tools")
            if tools and re.search(r"\bBash\b", " ".join(map(str, tools)) if isinstance(tools, list) else str(tools)):
                add("bash_allowed", rel)
            if fm.get("hooks"):
                add("hooks", f"{rel} (frontmatter)")
    for where, conf in (("plugin.json", plugin_json or {}), ("marketplace entry", entry or {})):
        if conf.get("hooks"):
            add("hooks", where)
        if conf.get("mcpServers"):
            add("mcp_server", where)
            servers += servers_from(conf["mcpServers"], "mcp", where)
        if conf.get("lspServers"):
            add("lsp_server", where)
            servers += servers_from(conf["lspServers"], "lsp", where)
    for server in servers:
        if is_launcher(server):
            add("runtime_package", f"{server['where']}: {server['name']} runs {server['command']}")
    for link in symlinks:
        add("symlink", link)
    return found, servers


def _decodes(data: bytes) -> bool:
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as e:
        return e.start >= len(data) - 3  # a multi-byte character cut by the read limit is still text
    return True


def _scan_text(text: str, rel: str, add, runs_injection: bool) -> None:
    body = text[1:] if text.startswith("﻿") else text
    for flag, pattern in (("invisible_unicode", INVISIBLE), ("base64_blob", BASE64_BLOB),
                          ("whitespace_padding", WHITESPACE_RUN), ("curl_pipe_shell", CURL_PIPE_SHELL),
                          ("remote_fetch", REMOTE_FETCH), ("install_instruction", INSTALL_STEP)):
        m = pattern.search(body)
        if m:
            add(flag, f"{rel}:{line_of(body, m.start())}")
    if len(body) > 16384 and len(re.sub(r"\s+", "", body)) < 0.2 * len(body):
        add("whitespace_padding", rel)
    if runs_injection:
        m = COMMAND_INJECTION.search(body)
        if m:
            add("command_injection", f"{rel}:{line_of(body, m.start())}")


def classify_licence_text(text: str) -> str:
    """SPDX id, "proprietary" or "unclear" from a LICENSE file's text, by phrases each licence's text must contain."""
    t = " ".join(text.split()).lower()
    if "apache license" in t and "version 2.0" in t:
        return "Apache-2.0"
    if "mozilla public license" in t and ("version 2.0" in t or "v. 2.0" in t):
        return "MPL-2.0"
    if "gnu affero general public license" in t:
        return "AGPL-3.0"
    if "gnu lesser general public license" in t:
        return "LGPL-3.0" if "version 3" in t else "LGPL-2.1"
    if "gnu general public license" in t:
        return "GPL-3.0" if "version 3" in t else "GPL-2.0"
    if "this is free and unencumbered software released into the public domain" in t:
        return "Unlicense"
    if "cc0 1.0 universal" in t:
        return "CC0-1.0"
    if re.search(r"permission to use, copy, modify, and(/or)? distribute this software for any purpose with or "
                 r"without fee is hereby granted", t):
        return "ISC"
    if "permission is hereby granted, free of charge, to any person obtaining a copy" in t:
        return "MIT"
    if "redistribution and use in source and binary forms" in t:
        return "BSD-3-Clause" if ("neither the name" in t or "endorse or promote" in t) else "BSD-2-Clause"
    if "proprietary" in t or "all rights reserved" in t or "confidential" in t:
        return "proprietary"
    return "unclear"


def classify_licence_field(value: str) -> str:
    """SPDX id or expression, "proprietary", "pointer" (the field only points at a LICENSE file) or "unclear"."""
    v = " ".join(str(value).split())
    lower = {k.lower(): c for k, c in LICENCE_NAMES.items()}
    if re.search(r"\s(OR|AND)\s", v):
        tokens = [t for t in re.split(r"\s+(?:OR|AND)\s+|[()]", v) if t.strip()]
        if tokens and all(t.strip().lower() in lower for t in tokens):
            return re.sub(r"[A-Za-z0-9.+-]+", lambda m: lower.get(m.group(0).lower(), m.group(0)), v)
    if "proprietary" in v.lower():
        return "proprietary"
    hits = {canon for name, canon in LICENCE_NAMES.items()
            if re.search(r"(?<![\w.-])" + re.escape(name) + r"(?![\w.-])", v, re.I)}
    if len(hits) == 1:
        return hits.pop()
    if not hits and re.search(r"licen[cs]e|copying", v, re.I):
        return "pointer"
    return "unclear"


def licence_ids(expression: str) -> list[str]:
    return [t for t in re.findall(r"[A-Za-z0-9.+-]+", expression) if t not in ("OR", "AND", "WITH")]


def licence_copyable(expression: str | None) -> bool:
    """Every licence named must be on the allowlist; an OR choice is treated like AND, which is stricter."""
    ids = licence_ids(expression or "")
    return bool(ids) and all(i in COPYABLE_LICENCES for i in ids)


def matching_files(folder: Path, pattern: re.Pattern) -> list[Path]:
    if not folder.is_dir():
        return []
    return [p for p in sorted(folder.iterdir()) if p.is_file() and not p.is_symlink() and pattern.match(p.name)]


def detect_licence(item_root: Path, repo_root: Path, declared=None) -> dict:
    """The item's own licence wins: its LICENSE files and its declared `license` field. The repository's licence
    applies only when the item says nothing, because licences are set skill by skill (anthropics/skills has no root
    licence and one skill there has none)."""
    found = [classify_licence_text(read_text(p)) for p in matching_files(item_root, LICENCE_FILE)]
    if declared:
        value = classify_licence_field(" ".join(map(str, declared)) if isinstance(declared, list) else declared)
        if value != "pointer":
            found.append(value)
    source = "item"
    if not found and item_root != repo_root:
        found = [classify_licence_text(read_text(p)) for p in matching_files(repo_root, LICENCE_FILE)]
        source = "repo"
    if not found:
        return {"licence": None, "state": "none", "from": None}
    distinct = sorted(set(found))
    if len(distinct) > 1:
        return {"licence": None, "state": "conflict", "from": source, "seen": distinct}
    value = distinct[0]
    if value in ("proprietary", "unclear"):
        return {"licence": None, "state": value, "from": source}
    ids = licence_ids(value)
    if licence_copyable(value):
        state = "allowed"
    elif any(i in COPYLEFT_LICENCES for i in ids):
        state = "copyleft"
    else:
        state = "not_allowlisted"
    return {"licence": value, "state": state, "from": source}


def licence_carry(item_root: Path, repo_root: Path, lic: dict) -> list[list[str]] | None:
    """Files to add to a copied skill so it ships with its licence, as [repo path, name in the copy]; None when there
    is no licence text to ship (a `license: MIT` line alone cannot carry MIT's notice), so it cannot be copied.

    Repository-root LICENSE files come along when the licence is the repository's, and root NOTICE files when the
    skill has none of its own (Apache-2.0 asks for them). Parkho's installer looks for the exact names LICENSE,
    LICENSE.txt, LICENSE.md or NOTICE, so a licence kept only as COPYING or LICENCE is also added as LICENSE.
    A name the skill already uses gets a REPO- prefix, so nothing of the skill's own is overwritten."""
    own_texts = matching_files(item_root, LICENCE_FILE)
    root_texts = matching_files(repo_root, LICENCE_FILE) if item_root != repo_root else []
    if lic["from"] == "repo":
        from_root = root_texts
    elif own_texts:
        from_root = []
    else:  # declared in the skill's header: ship the repository's text only if it is the same licence
        from_root = [p for p in root_texts if classify_licence_text(read_text(p)) == lic["licence"]]
    if not own_texts and not from_root:
        return None
    taken = {p.name.casefold() for p in item_root.iterdir()}
    picks: list[list[str]] = []

    def take(path: Path, names: list[str]) -> bool:
        for name in names:
            if name.casefold() not in taken:
                taken.add(name.casefold())
                picks.append([path.relative_to(repo_root).as_posix(), name])
                return True
        return False

    for p in from_root:
        take(p, [p.name, f"REPO-{p.name}"])
    if item_root != repo_root and not matching_files(item_root, NOTICE_FILE):
        for p in matching_files(repo_root, NOTICE_FILE):
            take(p, [p.name, f"REPO-{p.name}"])
    names = {p.name for p in item_root.iterdir() if p.is_file()} | {name for _, name in picks}
    if not names & set(RUNTIME_LICENCE_NAMES):
        if not take((own_texts or from_root)[0], ["LICENSE", "LICENSE.txt", "LICENSE.md"]):
            return None
    return picks


def namespace_matches_service(registry_name: str | None, service: str | None, service_orgs: dict,
                              service_domains: dict | None = None) -> bool:
    """An MCP Registry name is verified to its namespace: io.github.<user>/ by GitHub sign-in, reversed domains such
    as com.stripe/ by DNS or HTTP. D3 accepts a registry server only when that namespace is the service's own: its
    GitHub org (service itself, or service_orgs), or its domain (service when it is a domain, or service_domains)."""
    if not registry_name or not service or "/" not in registry_name:
        return False
    namespace = registry_name.split("/", 1)[0].lower()
    service = service.lower()
    orgs_for_service = {org.lower() for org, svc in service_orgs.items() if str(svc).lower() == service}
    if namespace.startswith("io.github."):
        owner = namespace[len("io.github."):]
        return owner == service or owner in orgs_for_service
    domain = ".".join(reversed(namespace.split(".")))
    domains = {d.lower() for d in (service_domains or {}).get(service, [])} | ({service} if "." in service else set())
    return any(domain == d or domain.endswith("." + d) for d in domains)


def seed_publisher(item: dict, sources: dict) -> tuple[str | None, str | None]:
    """A first guess at who published the item; the reviewer confirms it in the draft and build re-checks it."""
    origin = item["origin"]
    owner = item["repo"].split("/")[0].lower()
    # The runtime groups entries by service, so one service is always spelled one way: lowercase.
    service_orgs = {k.lower(): str(v).lower() for k, v in (sources.get("service_orgs") or {}).items()}
    if origin.get("service"):
        return "service_own", str(origin["service"]).lower()
    if owner == "anthropics":
        author = (origin.get("entry") or {}).get("author") or ""
        author = author.get("name", "") if isinstance(author, dict) else str(author)
        # external_plugins/ in claude-plugins-official holds plugins other companies wrote.
        if item["path"].startswith("external_plugins/") or (author and "anthropic" not in author.lower()):
            return "anthropic_listed", None
        return "anthropic", None
    if owner in service_orgs:
        return "service_own", service_orgs[owner]
    if origin.get("source") == "marketplace" and origin["marketplace_repo"].split("/")[0].lower() == "anthropics":
        return "anthropic_listed", None
    return None, None


def _has_word(text: str, words) -> bool:
    return any(re.search(r"(?<![a-z0-9])" + re.escape(w) + r"(?![a-z0-9])", text) for w in words)


def categorise(iid: str, name: str, description: str, service: str | None, servers: list[dict],
               market_category: str | None, overrides: dict) -> tuple[str, str]:
    """(category, "override" or "rule"). Generic process skills (review, testing, refactoring) stay out unless a
    maintainer overrides, because 92 of 98 public software-engineering skills showed no effect."""
    if iid in overrides:
        return overrides[iid], "override"
    text = re.sub(r"[-_/]", " ", f"{name} {description}".lower())
    # What an item is for sits in its name and first sentence; long descriptions also list incidental activities
    # (claude-api mentions "debugging refusals"), which must not make it a process skill.
    first = re.split(r"(?<=[.!?])\s|\n", description.strip(), maxsplit=1)[0]
    lead = re.sub(r"[-_/]", " ", f"{name} {first}".lower())
    connects = bool(service) or bool(servers)
    if not connects and _has_word(lead, GENERIC_PROCESS_WORDS):
        return "generic_process", "rule"
    if connects or (market_category or "").lower() in SERVICE_MARKET_CATEGORIES:
        return "toolchain_service", "rule"
    if _has_word(text, DOMAIN_WORDS):
        return "domain_tooling", "rule"
    if _has_word(text, ASSET_WORDS):
        return "assets_templates", "rule"
    return "unsorted", "rule"


def install_for(item: dict, cls: str, copyable: bool) -> dict | None:
    """How a user gets the item (D9): /plugin install for plugins, a copy for licensed text-only skills, else the
    plugin that bundles the skill; None when there is no allowed way."""
    origin = item["origin"]
    if item["kind"] == "plugin":
        return {"plugin": f"{item['name']}@{origin['marketplace']}", "marketplace_add": origin["marketplace_repo"]}
    if item["kind"] == "mcp_server":
        return {"mcp_registry_name": origin["registry_name"]} if origin.get("registry_name") else None
    if cls == "text_only" and copyable:
        return {"copy_path": f"files/{safe_id(item['id'])}"}
    if origin.get("bundled_in"):
        return dict(origin["bundled_in"])
    return None


def scan_item(work: Path, item: dict, sources: dict) -> dict:
    tree_root = work / item["tree"]
    root = tree_root / item["path"] if item["path"] else tree_root
    origin = item["origin"]
    entry = origin.get("entry") or {}
    meta_file = tree_meta_path(work, item["repo"], item["sha"])
    meta = read_json(meta_file) if meta_file.exists() else {"symlinks": [], "submodules": []}
    inside = [p for p in meta.get("symlinks", []) if in_prefix(p, item["path"])]
    plugin_json = read_json_quiet(root / ".claude-plugin" / "plugin.json")
    frontmatter = parse_frontmatter(read_text(root / "SKILL.md")) if (root / "SKILL.md").is_file() else {}
    found, servers = inspect_dir(root, inside, entry if item["kind"] == "plugin" else None, plugin_json)
    declared = frontmatter.get("license") if item["kind"] == "skill" else plugin_json.get("license")
    lic = detect_licence(root, tree_root, declared)
    if lic["state"] in LICENCE_STATE_FLAGS:
        found.setdefault(LICENCE_STATE_FLAGS[lic["state"]], []).append(f"licence from {lic['from'] or 'nowhere'}")
    if origin.get("unpinned"):
        found["unpinned_in_marketplace"] = ["the marketplace entry names no sha"]
    submodules = [p for p in meta.get("submodules", []) if in_prefix(p, item["path"])]
    if submodules:
        found["submodule"] = submodules[:5]
    if item["kind"] == "mcp_server":
        found.setdefault("mcp_server", []).append(f"registry {origin.get('registry_name')}")
        if not namespace_matches_service(origin.get("registry_name"), origin.get("service"),
                                         sources.get("service_orgs") or {}, sources.get("service_domains") or {}):
            found["mcp_namespace_mismatch"] = [f"{origin.get('registry_name')} is not under {origin.get('service')}"]
    carry = licence_carry(root, tree_root, lic) if item["kind"] == "skill" and lic["state"] == "allowed" else None
    if item["kind"] == "skill" and lic["state"] == "allowed" and carry is None:
        found["licence_text_missing"] = ["the licence is named but no licence file can ship with a copy"]
    flags = sorted(found)
    cls = "runs_code" if CODE_FLAGS & set(flags) else "text_only"
    install = install_for(item, cls, carry is not None)
    # What the user receives: for a copy, the skill's files plus the licence files added to it; otherwise the folder
    # Claude Code installs. content_hash covers exactly that, and files lists it for the opt-in download.
    shipped = list_files(root)
    if install and install.get("copy_path"):
        shipped += [(name, tree_root / repo_path) for repo_path, name in carry]
    shipped.sort(key=lambda pair: path_order(pair[0]))
    files = [{"path": rel, "sha256": file_sha256(path)} for rel, path in shipped] \
        if install and install.get("copy_path") else []

    if item["kind"] == "plugin":
        description = entry.get("description") or plugin_json.get("description") or ""
        name = item["name"]
    elif item["kind"] == "skill":
        description = frontmatter.get("description") or ""
        name = frontmatter.get("name") if isinstance(frontmatter.get("name"), str) else item["name"]
    else:
        server_json = read_json_quiet(root / "server.json")
        description = server_json.get("description") or ""
        name = item["name"]
    description = " ".join(description) if isinstance(description, list) else str(description)
    publisher_class, service = seed_publisher(item, sources)
    category, category_from = categorise(item["id"], name, description, service, servers, entry.get("category"),
                                         sources.get("category_overrides") or {})
    author = entry.get("author") or {}
    return {
        "id": item["id"], "kind": item["kind"], "name": name, "description": description,
        "repo": item["repo"], "path": item["path"], "sha": item["sha"], "tree": item["tree"],
        "content_hash": hash_files(shipped), "files": files, "file_count": len(shipped),
        "licence": lic["licence"], "licence_state": lic["state"], "licence_from": lic["from"],
        "copyable": carry is not None, "licence_carry": carry or [],
        "flags": flags, "flag_details": found, "class": cls, "servers": servers,
        "publisher_class": publisher_class, "service": service,
        "category": category, "category_from": category_from, "high_gain": category in HIGH_GAIN_CATEGORIES,
        "install": install,
        "author": author.get("name") if isinstance(author, dict) else author or None,
        "homepage": entry.get("homepage"), "market_category": entry.get("category"),
    }


def cmd_scan(args) -> int:
    work = Path(args.work).resolve()
    fetched = read_json(work / "fetch.json")
    sources = read_json(args.sources) if args.sources else fetched["sources"]
    for key, value in (sources.get("category_overrides") or {}).items():
        if value not in CATEGORIES:
            raise SystemExit(f"category_overrides[{key!r}] = {value!r}; use one of {', '.join(CATEGORIES)}")
    items = [scan_item(work, item, sources) for item in fetched["items"]]
    write_json(work / "scan.json", {"format": FORMAT, "scanned_at": now_iso(), "items": items})
    runs = sum(1 for s in items if s["class"] == "runs_code")
    gain = sum(1 for s in items if s["high_gain"])
    print(f"scanned {len(items)} items: {runs} run code, {len(items) - runs} text only; {gain} in high-gain "
          f"categories -> {work / 'scan.json'}")
    return 0


# ------------------------------------------------------------------------------------------------------------ draft

def seed_signals(scan: dict) -> dict:
    description = scan["description"]
    hosts = {h.lower() for h in re.findall(r"https?://([A-Za-z0-9.-]+\.[A-Za-z]{2,})", description)}
    hosts |= {urllib.parse.urlparse(s["url"]).hostname or "" for s in scan["servers"] if s.get("url")}
    commands = {os.path.basename(str(s["command"])).lower() for s in scan["servers"] if s.get("command")}
    commands = {c for c in commands if c and c not in LAUNCHERS and c not in BROAD_COMMANDS}
    words = set(re.findall(r"[a-z0-9]+", description.lower()))
    files = {glob for word, glob in FILE_WORDS.items() if word in words}
    return {"commands": sorted(commands), "hosts": sorted(h for h in hosts if h), "manifest_deps": [],
            "files": sorted(files)}


def seed_use_when(description: str) -> list[str]:
    out = []
    for m in re.finditer(r"\b(?:use (?:this skill |this |it )?(?:when(?:ever)?|if)|trigger when|whenever)\s+(.+?)"
                         r"(?:\.(?:\s|$)|$)", description, re.I | re.S):
        clause = " ".join(m.group(1).split()).rstrip(".")
        if clause:
            out.append(clause[:120])
    return out[:3]


def seed_kind_of_help(description: str) -> str:
    """Anthropic's split: capability skills add what the model lacks; preference skills encode how a team works."""
    if re.search(r"\b(guidelines?|conventions?|style|standards?|brand|workflow|process)\b", description, re.I):
        return "preference"
    return "capability"


def seed_entry(scan: dict) -> dict:
    """The catalog entry for a scanned item, with machine guesses in the fields a person writes."""
    return {
        "id": scan["id"], "kind": scan["kind"], "name": scan["name"],
        "publisher_class": scan["publisher_class"], "service": scan["service"],
        "source": {"repo": scan["repo"], "path": scan["path"], "reviewed_sha": scan["sha"]},
        "content_hash": scan["content_hash"], "files": scan["files"], "licence": scan["licence"],
        "class": scan["class"],
        "flags": scan["flags"], "description": scan["description"],
        "description_chars": len(scan["description"]),
        "kind_of_help": seed_kind_of_help(scan["description"]), "category": scan["category"],
        "signals": seed_signals(scan), "use_when": seed_use_when(scan["description"]), "operations": [],
        "install": scan["install"],
    }


def finalise(draft: dict) -> dict:
    """The entry as it would ship: helper keys (leading _) dropped, description_chars recounted."""
    entry = {k: copy.deepcopy(v) for k, v in draft.items() if not k.startswith("_")}
    entry["description_chars"] = len(entry.get("description") or "")
    return entry


def entry_hash(entry: dict) -> str:
    """What a reviewer approved. Any later change to the entry, from signals to flags, needs a new review."""
    data = json.dumps(entry, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(data.encode("utf-8")).hexdigest()


def load_drafts(path: str) -> dict:
    p = Path(path)
    if not p.exists():
        raise SystemExit(f"{p}: no drafts; run draft first")
    return read_json(p).get("items", {})


def cmd_draft(args) -> int:
    work = Path(args.work).resolve()
    scan = read_json(work / "scan.json")
    out = Path(args.out)
    previous = read_json(out).get("items", {}) if out.exists() else {}
    items, kept, changed = {}, 0, 0
    for s in sorted(scan["items"], key=lambda s: s["id"]):
        seed = seed_entry(s)
        entry = dict(seed)
        before = previous.get(s["id"])
        if before:
            kept += 1
            old_seed = before.get("_seed") or {}
            for field in EDITABLE_FIELDS:
                # Keep what a person wrote; where the old value was only the old guess, take the new guess, so a
                # changed service_orgs or description reaches the draft.
                if field in before and (field not in old_seed or before[field] != old_seed[field]):
                    entry[field] = before[field]
            old_sha = (before.get("source") or {}).get("reviewed_sha")
            if old_sha and old_sha != s["sha"]:
                changed += 1
                entry["_previous_sha"] = old_sha
        entry["description_chars"] = len(entry.get("description") or "")
        entry["_seed"] = {f: seed[f] for f in EDITABLE_FIELDS}
        entry["_seeded"] = [f for f in SEEDED_FIELDS if entry[f] == seed[f]]
        entry["_hard_flags"] = sorted(set(s["flags"]) & HARD_FLAGS)
        entry["_flag_details"] = s["flag_details"]
        entry["_licence_state"] = s["licence_state"]
        entry["_category_from"] = s["category_from"]
        entry["_author"] = s["author"]
        entry["_homepage"] = s["homepage"]
        items[s["id"]] = entry
    # A partial fetch (--only) or a failed download must not throw away what a person wrote, so drafts for items
    # missing from this scan are kept as they were, marked, and ignored by review and build.
    missing = sorted(set(previous) - set(items))
    for iid in missing:
        items[iid] = dict(previous[iid], _not_in_scan=True)
    items = dict(sorted(items.items()))
    write_json(out, {
        "format": FORMAT, "drafted_at": now_iso(),
        "note": ("Fill in signals, use_when, operations and kind_of_help, and confirm publisher_class and service. "
                 "draft keeps every field you changed and refreshes fields still equal to _seed. Keys starting "
                 "with _ are hints and never ship. Nothing here is approved: run review."),
        "items": items,
    })
    print(f"drafted {len(items) - len(missing)} items ({kept} carried over, {changed} at a new SHA); kept "
          f"{len(missing)} drafts not in this scan -> {out}")
    return 0


# ----------------------------------------------------------------------------------------------------------- review

def valid_service(service) -> bool:
    """A lowercase service name ("stripe") or domain ("stripe.com"); entries for one service must share it."""
    return isinstance(service, str) and bool(re.fullmatch(r"[a-z0-9][a-z0-9-]*(\.[a-z0-9-]+)*", service))


def signal_problems(signals) -> list[str]:
    """Checks signals against the grammar the runtime matches with (catalog.py): lowercase program names; host
    names or fnmatch globs, matched exactly or as a parent domain; fnmatch patterns on a file's name or path; and
    "ecosystem:package" or a bare package name. Signals that would match nearly every user are refused, because an
    entry suggested everywhere is the failure the report warns about."""
    if not isinstance(signals, dict) or sorted(signals) != sorted(SIGNAL_KEYS):
        return ["signals must have exactly: " + ", ".join(SIGNAL_KEYS)]
    out = []
    for key in SIGNAL_KEYS:
        values = signals[key]
        if not isinstance(values, list) or not all(isinstance(v, str) and v.strip() for v in values):
            out.append(f"signals.{key} must be a list of non-empty strings")
            continue
        for v in values:
            if key == "commands":
                if not re.fullmatch(r"[a-z0-9][a-z0-9._+-]*", v):
                    out.append(f"command {v!r} is not a lowercase bare program name")
                elif v in BROAD_COMMANDS:
                    out.append(f"command {v!r} is too broad to mean anything")
            elif key == "hosts":
                if not re.fullmatch(r"[a-z0-9*?\[\]-]+(\.[a-z0-9*?\[\]-]+)+", v):
                    out.append(f"host {v!r} is not a lowercase host name or glob")
                elif "." not in v.rsplit("*", 1)[-1].strip("."):
                    out.append(f"host {v!r} is too broad to mean anything")
            elif key == "manifest_deps":
                ecosystem, colon, package = v.partition(":")
                if re.search(r"\s", v) or (colon and (ecosystem not in ECOSYSTEMS or not package)):
                    out.append(f"package {v!r} must be ecosystem:package ({'|'.join(ECOSYSTEMS)}) or a bare name")
            elif key == "files":
                if not re.sub(r"[*?/.\[\]!]", "", v) or v.split("/")[-1] in BROAD_GLOBS:
                    out.append(f"file pattern {v!r} is too broad to mean anything")
    return out


def copy_problems(entry: dict) -> list[str]:
    """What Parkho's installer and its opt-in download need from a copied skill's files."""
    paths = [f.get("path") for f in entry.get("files") or [] if isinstance(f, dict)]
    out = []
    if "SKILL.md" not in paths:
        out.append("a copied skill must ship SKILL.md")
    if not set(paths) & set(RUNTIME_LICENCE_NAMES):
        out.append("a copied skill must ship LICENSE, LICENSE.txt, LICENSE.md or NOTICE")
    # The runtime hashes in two places, one sorting Path objects (folder by folder) and one sorting plain strings;
    # they agree only when both orders agree (they differ for names like "ref/a.md" beside "ref-b.md").
    if sorted(paths) != sorted(paths, key=path_order):
        out.append("file names sort differently as strings and folder by folder, so the runtime's two content "
                   "hashes would disagree; ask the runtime to sort one way")
    return out


def refusals(entry: dict) -> list[str]:
    """Policy reasons an entry can never ship as it stands, whoever approves it."""
    out = []
    kind, pc, cls = entry.get("kind"), entry.get("publisher_class"), entry.get("class")
    install = entry.get("install") or {}
    owner = str((entry.get("source") or {}).get("repo", "")).split("/")[0].lower()
    if kind not in KINDS:
        out.append(f"unknown kind {kind!r}")
    if pc not in PUBLISHER_CLASSES:
        out.append("publisher is not a credible source (anthropic, service_own or anthropic_listed)")
    elif pc == "anthropic" and owner != "anthropics":
        out.append("publisher_class anthropic needs a repository owned by anthropics")
    elif pc == "service_own" and not valid_service(entry.get("service")):
        out.append("publisher_class service_own needs the service's domain or GitHub org in service")
    elif pc == "anthropic_listed" and not (
            kind == "plugin" and str(install.get("marketplace_add", "")).lower().startswith("anthropics/")):
        out.append("anthropic_listed applies only to plugins listed in an Anthropic marketplace")
    if cls == "runs_code" and pc not in CREDIBLE_FOR_CODE:
        out.append("runs code, and its publisher is neither Anthropic nor the service itself (D7)")
    category = entry.get("category")
    if category == "generic_process":
        out.append("generic process skill; excluded unless a maintainer adds it to category_overrides")
    elif category not in HIGH_GAIN_CATEGORIES:
        out.append("category not decided; set it in category_overrides")
    never = sorted(set(entry.get("flags") or []) & NEVER_FLAGS)
    if never:
        out.append("never shipped with: " + ", ".join(never))
    if not install:
        out.append("no install path: it runs code or has no copyable licence, and no plugin installs it")
    elif install.get("copy_path"):
        if kind != "skill" or cls != "text_only" or not licence_copyable(entry.get("licence")):
            out.append("copy_path needs a text-only skill with an allowlisted licence")
        out += copy_problems(entry)
    if entry.get("kind_of_help") not in KINDS_OF_HELP:
        out.append("kind_of_help must be capability or preference")
    if not isinstance(entry.get("description"), str) or not entry["description"].strip():
        out.append("description is empty")
    problems = signal_problems(entry.get("signals"))
    out += problems
    for key in ("use_when", "operations"):
        values = entry.get(key)
        if not isinstance(values, list) or not all(isinstance(v, str) and v.strip() for v in values):
            out.append(f"{key} must be a list of non-empty strings")
    if not problems and not any(entry["signals"][k] for k in MATCHING_SIGNALS):
        out.append("no commands, hosts or files signal, so Parkho could never match it (manifest_deps only rank)")
    return out


def load_reviews(path: str) -> dict:
    p = Path(path)
    data = read_json(p) if p.exists() else {"format": FORMAT, "history": []}
    data.setdefault("history", [])
    return data


def review_status(entry: dict, history: list[dict]) -> tuple[str, dict | None]:
    """new | approved | rejected | entry_changed | sha_changed | sha_changed_same_content, with the record behind it.
    Only the latest verdict at the current SHA counts; older SHAs only say whether anything changed since."""
    sha = entry["source"]["reviewed_sha"]
    mine = [r for r in history if r["id"] == entry["id"]]
    at_sha = [r for r in mine if r["sha"] == sha]
    if at_sha:
        last = at_sha[-1]
        if last["verdict"] == "rejected":
            return "rejected", last
        return ("approved" if last["entry_hash"] == entry_hash(entry) else "entry_changed"), last
    approved = [r for r in mine if r["verdict"] == "approved"]
    if approved:
        last = approved[-1]
        same = copy.deepcopy(entry)
        same["source"]["reviewed_sha"] = last["sha"]
        if entry_hash(same) == last["entry_hash"]:
            return "sha_changed_same_content", last
        return "sha_changed", last
    if mine:
        return "sha_changed", mine[-1]
    return "new", None


STATUS_TEXT = {
    "new": "not reviewed yet",
    "rejected": "rejected at this SHA",
    "entry_changed": "entry edited since it was approved at this SHA",
    "sha_changed": "SHA changed since the last review at {sha}",
    "sha_changed_same_content": "SHA changed since approval at {sha}, entry otherwise identical "
                                "(review --approve-unchanged)",
}


def describe_status(status: str, record: dict | None) -> str:
    return STATUS_TEXT[status].format(sha=(record or {}).get("sha", "")[:12])


def record_verdict(reviews: dict, entry: dict, verdict: str, by: str | None, accepted: list[str],
                   note: str | None) -> None:
    reviews["history"].append({
        "id": entry["id"], "verdict": verdict, "by": by, "at": now_iso(), "sha": entry["source"]["reviewed_sha"],
        "content_hash": entry["content_hash"], "entry_hash": entry_hash(entry), "accepted_flags": sorted(accepted),
        "note": note,
    })


def cmd_review(args) -> int:
    drafts = load_drafts(args.drafts)
    reviews = load_reviews(args.reviews)
    accepted = [f.strip() for f in (args.accept_flags or "").split(",") if f.strip()]
    if (args.approve or args.approve_unchanged) and not args.by:
        raise SystemExit("--by NAME is required to approve")
    for iid in args.approve + args.reject:
        if iid not in drafts:
            raise SystemExit(f"{iid}: not in {args.drafts}")
    for iid in args.approve:
        entry = finalise(drafts[iid])
        record_verdict(reviews, entry, "approved", args.by, accepted, args.note)
        print(f"approved {iid} at {entry['source']['reviewed_sha'][:12]} by {args.by}")
        for reason in refusals(entry):
            print(f"  note: it still will not ship: {reason}")
        missing = sorted(set(entry["flags"]) & HARD_FLAGS - set(accepted))
        if missing:
            print(f"  note: held until approved with --accept-flags {','.join(missing)}")
    for iid in args.reject:
        entry = finalise(drafts[iid])
        record_verdict(reviews, entry, "rejected", args.by, [], args.note)
        print(f"rejected {iid} at {entry['source']['reviewed_sha'][:12]}")
    if args.approve_unchanged:
        for iid, draft in sorted(drafts.items()):
            entry = finalise(draft)
            status, last = review_status(entry, reviews["history"])
            if status == "sha_changed_same_content":
                note = args.note or f"same entry and files as the approval at {last['sha'][:12]}"
                record_verdict(reviews, entry, "approved", args.by, last.get("accepted_flags", []), note)
                print(f"approved unchanged {iid} at {entry['source']['reviewed_sha'][:12]} by {args.by}")
    if args.approve or args.reject or args.approve_unchanged:
        write_json(args.reviews, reviews)
    print_review_list(drafts, reviews)
    return 0


def print_review_list(drafts: dict, reviews: dict) -> None:
    needs, unchanged, blocked, approved, rejected, absent = [], [], [], [], [], []
    for iid, draft in sorted(drafts.items()):
        if draft.get("_not_in_scan"):
            absent.append(iid)
            continue
        entry = finalise(draft)
        status, record = review_status(entry, reviews["history"])
        reasons = refusals(entry)
        if status == "rejected":
            rejected.append(iid)
        elif reasons:
            blocked.append((iid, reasons))
        elif status == "approved":
            approved.append(iid)
        elif status == "sha_changed_same_content":
            unchanged.append((iid, record))
        else:
            needs.append((iid, draft, entry, status, record))
    print(f"\nNeeds review ({len(needs)}):")
    for iid, draft, entry, status, record in needs:
        print(f"  {iid}  [{describe_status(status, record)}]")
        print(f"      {entry['kind']}, {entry['class']}, publisher {entry['publisher_class']}"
              f"{' (' + entry['service'] + ')' if entry.get('service') else ''}, licence {entry['licence'] or 'none'}, "
              f"category {entry['category']}, sha {entry['source']['reviewed_sha'][:12]}")
        if entry["flags"]:
            print(f"      flags: {', '.join(entry['flags'])}")
        hard = sorted(set(entry["flags"]) & HARD_FLAGS)
        if hard:
            print(f"      approve with --accept-flags {','.join(hard)}")
        seeded = draft.get("_seeded") or []
        if seeded:
            print(f"      still as machine-seeded: {', '.join(seeded)}")
    if unchanged:
        print(f"\nNew SHA, same entry and files ({len(unchanged)}); approve all with --approve-unchanged --by NAME:")
        for iid, record in unchanged:
            print(f"  {iid}  (approved at {record['sha'][:12]} by {record['by']})")
    if blocked:
        print(f"\nWill not ship whatever the verdict ({len(blocked)}); fix these first:")
        for iid, reasons in blocked:
            print(f"  {iid}: {reasons[0]}" + (f" (+{len(reasons) - 1} more)" if len(reasons) > 1 else ""))
    print(f"\nApproved at current SHA: {len(approved)}   Rejected at current SHA: {len(rejected)}   "
          f"Drafts not in the latest scan: {len(absent)}")


# ------------------------------------------------------------------------------------------------------------ build

def cmd_build(args) -> int:
    work = Path(args.work).resolve()
    scan = read_json(work / "scan.json")
    drafts = load_drafts(args.drafts)
    history = load_reviews(args.reviews)["history"]
    out = Path(args.out)
    shipped, held, refused, copies = [], [], [], []
    folders: dict[str, str] = {}
    for s in sorted(scan["items"], key=lambda s: s["id"]):
        iid = s["id"]
        draft = drafts.get(iid)
        if draft is None:
            held.append((iid, "no draft; run draft"))
            continue
        entry = finalise(draft)
        fresh = seed_entry(s)
        stale = [k for k in SCAN_FIELDS if entry.get(k) != fresh[k]]
        if stale:
            held.append((iid, f"draft is older than the scan ({', '.join(stale)}); run draft"))
            continue
        reasons = refusals(entry)
        if reasons:
            refused.append((iid, "; ".join(reasons)))
            continue
        status, record = review_status(entry, history)
        if status != "approved":
            held.append((iid, describe_status(status, record)))
            continue
        missing = sorted(set(entry["flags"]) & HARD_FLAGS - set(record.get("accepted_flags") or []))
        if missing:
            held.append((iid, f"approval did not accept flags: {', '.join(missing)}"))
            continue
        if entry["install"].get("copy_path"):
            folder = safe_id(iid)
            if folder in folders:
                refused.append((iid, f"folder name {folder} clashes with {folders[folder]}"))
                continue
            root = work / s["tree"] / s["path"] if s["path"] else work / s["tree"]
            if not root.is_dir():
                held.append((iid, "files are missing from the work folder; run fetch"))
                continue
            folders[folder] = iid
            copies.append((entry, s, root))
        # The runtime reads "accepted"; reviews.json keeps the tool's own approved/rejected history.
        entry["review"] = {"verdict": "accepted", "by": record["by"], "at": record["at"], "sha": record["sha"]}
        shipped.append(entry)

    out.mkdir(parents=True, exist_ok=True)
    staging = out / ".files.new"
    if staging.exists():
        shutil.rmtree(staging)
    for entry, s, root in copies:
        copy_skill(work, s, root, staging / safe_id(entry["id"]), entry)
    if (out / "files").exists():
        shutil.rmtree(out / "files")  # entries that no longer ship must not leave their files behind
    if staging.exists():
        staging.rename(out / "files")
    write_json(out / "catalog.json", {"format": FORMAT, "generated_at": now_iso(), "entries": shipped})
    write_json(work / "build_report.json", {"built_at": now_iso(), "shipped": [e["id"] for e in shipped],
                                            "held": dict(held), "refused": dict(refused)})
    print(f"shipped {len(shipped)} entries ({len(copies)} with files), held {len(held)}, refused {len(refused)} "
          f"-> {out / 'catalog.json'}")
    for iid, reason in held:
        print(f"  held {iid}: {reason}")
    for iid, reason in refused:
        print(f"  refused {iid}: {reason}")
    return 0


def copy_skill(work: Path, scan: dict, root: Path, dest: Path, entry: dict) -> None:
    """Copies a text-only skill with the licence and notice files its licence requires, then re-hashes the copy so a
    file changed in the work folder after scan cannot slip into a release."""
    dest.mkdir(parents=True)
    for rel, path in list_files(root):
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
    tree_root = work / scan["tree"]
    for repo_path, name in scan["licence_carry"]:
        shutil.copyfile(tree_root / repo_path, dest / name)
    copied = list_files(dest)
    listed = [(f["path"], f["sha256"]) for f in entry["files"]]
    if hash_files(copied) != entry["content_hash"] or [(r, file_sha256(p)) for r, p in copied] != listed:
        raise SystemExit(f"{entry['id']}: copied files do not match content_hash; run fetch and scan again")


# ------------------------------------------------------------------------------------------------------------- main

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="catalog_tool.py",
                                     description="Builds Parkho's reviewed catalog of public skills.")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("fetch", help="pin a SHA per source and download each item's files")
    p.add_argument("--sources", required=True)
    p.add_argument("--work", required=True)
    p.add_argument("--only", action="append", default=[], help="only items whose id contains this text (repeatable)")
    p = sub.add_parser("scan", help="hash, licence, flags, class and category for every fetched item")
    p.add_argument("--work", required=True)
    p.add_argument("--sources", help="read category_overrides and service_orgs from here instead of the fetch copy")
    p = sub.add_parser("draft", help="write or refresh drafts.json; keeps the fields a person already wrote")
    p.add_argument("--work", required=True)
    p.add_argument("--out", required=True)
    p = sub.add_parser("review", help="list what needs review, and record verdicts")
    p.add_argument("--drafts", required=True)
    p.add_argument("--reviews", required=True)
    p.add_argument("--approve", action="append", default=[], metavar="ID")
    p.add_argument("--reject", action="append", default=[], metavar="ID")
    p.add_argument("--approve-unchanged", action="store_true",
                   help="approve every item whose SHA moved while its entry and files stayed identical")
    p.add_argument("--by", help="who reviewed")
    p.add_argument("--accept-flags", help="comma-separated hard flags the reviewer accepts for --approve")
    p.add_argument("--note")
    p = sub.add_parser("build", help="write catalog.json and files/ from approved entries only")
    p.add_argument("--work", required=True)
    p.add_argument("--drafts", required=True)
    p.add_argument("--reviews", required=True)
    p.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    return {"fetch": cmd_fetch, "scan": cmd_scan, "draft": cmd_draft, "review": cmd_review,
            "build": cmd_build}[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
