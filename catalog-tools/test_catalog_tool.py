"""Offline tests for catalog_tool.py.

Every source is a temporary local git repository standing in for a GitHub repository (sources.json `location` and
`mirrors`), and the HTTP layer is replaced with one that fails, so a test that reached the network would fail.

  cd catalog-tools && python3 -m unittest -v test_catalog_tool
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import catalog_tool as ct

APACHE = """
                                 Apache License
                           Version 2.0, January 2004
                        http://www.apache.org/licenses/

   TERMS AND CONDITIONS FOR USE, REPRODUCTION, AND DISTRIBUTION
"""
MIT = """MIT License

Copyright (c) 2026 Acme

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction.
"""
GPL = "GNU GENERAL PUBLIC LICENSE\nVersion 3, 29 June 2007\n"
PROPRIETARY = "Copyright (c) 2026 Acme. All rights reserved.\nProprietary and confidential.\n"

# Fixture repositories must not pick up the developer's own git settings (signing, hooks, default branch).
GIT_ENV = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_AUTHOR_NAME="Fixture", GIT_AUTHOR_EMAIL="fixture@example.invalid",
               GIT_COMMITTER_NAME="Fixture", GIT_COMMITTER_EMAIL="fixture@example.invalid")


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          env=GIT_ENV).stdout.decode().strip()


def write_files(root: Path, files: dict) -> None:
    """files: relative path -> str, bytes, or (content, mode)."""
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        mode = None
        if isinstance(content, tuple):
            content, mode = content
        if isinstance(content, str):
            path.write_text(content, encoding="utf-8")
        else:
            path.write_bytes(content)
        if mode is not None:
            os.chmod(path, mode)


def commit(repo: Path, files: dict, message: str = "change") -> str:
    if not (repo / ".git").exists():
        repo.mkdir(parents=True, exist_ok=True)
        git(repo, "init", "-q", "-b", "main")
    write_files(repo, files)
    git(repo, "add", "-A")
    git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def skill_md(name: str, description: str, extra: str = "", body: str = "Body text.\n") -> str:
    return f"---\nname: {name}\ndescription: {description}\n{extra}---\n\n{body}"


def run(*argv: str) -> tuple[int, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        code = ct.main(list(argv))
    return code, out.getvalue()


_real_open = ct._open


def setUpModule():
    def no_network(*args, **kwargs):
        raise AssertionError(f"tests must not use the network: {args}")
    ct._open = no_network


def tearDownModule():
    ct._open = _real_open


class TempDirTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="parkho-catalog-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.cases = 0

    def folder(self, files: dict) -> Path:
        self.cases += 1
        root = self.tmp / f"case{self.cases}"
        root.mkdir()
        write_files(root, files)
        return root

    def flags(self, files: dict, entry=None, plugin_json=None, symlinks=()) -> set[str]:
        found, _ = ct.inspect_dir(self.folder(files), list(symlinks), entry, plugin_json)
        return set(found)


# ----------------------------------------------------------------------------------------------------- unit checks

def runtime_content_hash(folder: Path) -> str:
    """The Parkho runtime's own check before it copies a skill (prototype/transcript_store/catalog.py)."""
    h = hashlib.sha256()
    for f in sorted(p for p in folder.rglob("*") if p.is_file()):
        h.update(str(f.relative_to(folder)).encode() + b"\0" + f.read_bytes() + b"\0")
    return h.hexdigest()


class ContentHashTest(TempDirTest):
    def test_hash_is_the_one_the_runtime_recomputes(self):
        root = self.folder({"SKILL.md": "x\n", "sub/y.md": "why\n", "LICENSE": MIT})
        h = hashlib.sha256()
        for rel in ("LICENSE", "SKILL.md", "sub/y.md"):
            h.update(rel.encode() + b"\0" + (root / rel).read_bytes() + b"\0")
        self.assertEqual(ct.content_hash(root), h.hexdigest())
        self.assertEqual(ct.content_hash(root), runtime_content_hash(root))

    def test_path_order_follows_python_path_sorting(self):
        root = self.folder({"ref/a.md": "a\n", "ref-b.md": "b\n", "ref.md": "c\n"})
        self.assertEqual(ct.content_hash(root), runtime_content_hash(root))
        # Sorted as plain strings these come out in another order, which the runtime's download check uses.
        files = [{"path": p} for p in ("SKILL.md", "LICENSE", "ref/a.md", "ref-b.md")]
        self.assertTrue(any("sort differently" in p for p in ct.copy_problems({"files": files})))
        self.assertEqual(ct.copy_problems({"files": [{"path": "SKILL.md"}, {"path": "LICENSE"}]}), [])

    def test_hash_is_stable_and_changes_with_content_names_and_files(self):
        a = self.folder({"SKILL.md": "x\n", "sub/y.md": "why\n"})
        b = self.folder({"sub/y.md": "why\n", "SKILL.md": "x\n"})  # created in another order
        os.utime(b / "SKILL.md", (1, 1))  # timestamps must not matter
        self.assertEqual(ct.content_hash(a), ct.content_hash(b))
        (b / "sub" / "y.md").write_text("why!\n")
        self.assertNotEqual(ct.content_hash(a), ct.content_hash(b))
        c = self.folder({"SKILL.md": "x\n", "sub/z.md": "why\n"})
        self.assertNotEqual(ct.content_hash(a), ct.content_hash(c))
        d = self.folder({"SKILL.md": "x\n", "sub/y.md": "why\n", "empty.md": ""})
        self.assertNotEqual(ct.content_hash(a), ct.content_hash(d))

class LicenceTest(TempDirTest):
    def licence(self, item_files: dict, repo_files: dict | None = None, declared=None) -> dict:
        repo = self.folder(repo_files or {})
        item = repo / "skills" / "x"
        item.mkdir(parents=True)
        write_files(item, item_files)
        self.item, self.repo = item, repo
        return ct.detect_licence(item, repo, declared)

    def carry(self, item_files: dict, repo_files: dict | None = None, declared=None):
        lic = self.licence(item_files, repo_files, declared)
        return ct.licence_carry(self.item, self.repo, lic)

    def test_a_copy_always_ships_a_licence_file_the_installer_recognises(self):
        self.assertEqual(self.carry({"SKILL.md": "x", "LICENSE.txt": APACHE}), [])
        self.assertEqual(self.carry({"SKILL.md": "x"}, {"LICENSE": MIT, "NOTICE": "n\n"}),
                         [["LICENSE", "LICENSE"], ["NOTICE", "NOTICE"]])
        self.assertEqual(self.carry({"SKILL.md": "x", "COPYING": MIT}), [["skills/x/COPYING", "LICENSE"]])
        # A licence named only in the header has no text to ship, so the skill cannot be copied.
        self.assertIsNone(self.carry({"SKILL.md": "x"}, declared="MIT"))
        self.assertEqual(self.carry({"SKILL.md": "x"}, {"LICENSE": MIT}, declared="MIT"), [["LICENSE", "LICENSE"]])

    def test_allowed_licence_from_the_skill_itself(self):
        lic = self.licence({"LICENSE.txt": APACHE}, declared="Complete terms in LICENSE.txt")
        self.assertEqual((lic["licence"], lic["state"], lic["from"]), ("Apache-2.0", "allowed", "item"))
        lic = self.licence({}, declared="MIT")
        self.assertEqual((lic["licence"], lic["state"]), ("MIT", "allowed"))

    def test_no_licence_anywhere_is_not_copyable(self):
        lic = self.licence({"SKILL.md": "x"})
        self.assertEqual((lic["licence"], lic["state"]), (None, "none"))
        self.assertFalse(ct.licence_copyable(lic["licence"]))

    def test_proprietary_is_not_copyable(self):
        lic = self.licence({"LICENSE.txt": PROPRIETARY}, declared="Proprietary. LICENSE.txt has complete terms")
        self.assertEqual((lic["licence"], lic["state"]), (None, "proprietary"))

    def test_repository_licence_applies_only_when_the_skill_says_nothing(self):
        lic = self.licence({}, repo_files={"LICENSE": MIT})
        self.assertEqual((lic["licence"], lic["from"]), ("MIT", "repo"))
        lic = self.licence({"LICENSE.txt": APACHE}, repo_files={"LICENSE": MIT})
        self.assertEqual((lic["licence"], lic["from"]), ("Apache-2.0", "item"))

    def test_copyleft_conflict_and_expressions(self):
        self.assertEqual(self.licence({"COPYING": GPL})["state"], "copyleft")
        self.assertEqual(self.licence({"LICENSE": APACHE}, declared="MIT")["state"], "conflict")
        self.assertTrue(ct.licence_copyable(self.licence({}, declared="MIT OR Apache-2.0")["licence"]))
        self.assertFalse(ct.licence_copyable(self.licence({}, declared="MIT OR GPL-3.0")["licence"]))
        self.assertEqual(self.licence({}, declared="whatever terms apply")["state"], "unclear")


class FlagTest(TempDirTest):
    PLAIN = skill_md("plain", "Plain skill. Use when testing flags.")

    def test_text_only_skill_has_no_flags(self):
        self.assertEqual(self.flags({"SKILL.md": self.PLAIN, "reference/notes.md": "Read this.\n"}), set())

    def test_scripts_and_bin_folders(self):
        self.assertIn("scripts_dir", self.flags({"SKILL.md": self.PLAIN, "scripts/notes.txt": "x\n"}))
        self.assertIn("scripts_dir", self.flags({"SKILL.md": self.PLAIN, "bin/tool.txt": "x\n"}))

    def test_executable_and_code_files(self):
        self.assertIn("executable_file", self.flags({"tool": ("echo hi\n", 0o755)}))
        self.assertIn("executable_file", self.flags({"run": "#!/bin/sh\necho hi\n"}))
        self.assertIn("code_file", self.flags({"helper.py": "print(1)\n"}))

    def test_hooks(self):
        self.assertIn("hooks", self.flags({"hooks/hooks.json": "{}"}))
        self.assertIn("hooks", self.flags({"SKILL.md": skill_md("h", "d", extra="hooks:\n  Stop: []\n")}))
        self.assertIn("hooks", self.flags({"README.md": "x"}, plugin_json={"hooks": "./config/hooks.json"}))

    def test_mcp_and_lsp_servers(self):
        mcp = json.dumps({"mcpServers": {"db": {"command": "npx", "args": ["-y", "db-mcp"]}}})
        self.assertTrue({"mcp_server", "runtime_package"} <= self.flags({".mcp.json": mcp}))
        self.assertIn("mcp_server", self.flags({"README.md": "x"}, plugin_json={"mcpServers": {"x": {"url": "u"}}}))
        self.assertIn("mcp_server", self.flags({"README.md": "x"}, entry={"mcpServers": {"x": {"command": "x"}}}))
        self.assertIn("lsp_server", self.flags({"README.md": "x"}, entry={"lspServers": {"c": {"command": "clangd"}}}))

    def test_allowed_tools_granting_bash(self):
        self.assertIn("bash_allowed", self.flags(
            {"SKILL.md": skill_md("b", "d", extra="allowed-tools: Bash(git status:*), Read\n")}))
        self.assertIn("bash_allowed", self.flags(
            {"SKILL.md": skill_md("b", "d", extra="allowed-tools:\n  - Read\n  - Bash\n")}))
        self.assertNotIn("bash_allowed", self.flags({"SKILL.md": skill_md("b", "d", extra="allowed-tools: Read\n")}))

    def test_command_injection_only_where_claude_code_runs_it(self):
        text = "Current branch: !`git branch --show-current`\n"
        self.assertIn("command_injection", self.flags({"SKILL.md": skill_md("c", "d", body=text)}))
        self.assertIn("command_injection", self.flags({"commands/go.md": text}))
        self.assertNotIn("command_injection", self.flags({"README.md": text}))

    def test_remote_fetch_and_pipe_to_shell(self):
        fetch = self.flags({"SKILL.md": skill_md("r", "d", body="curl -s https://api.example.com/x.json\n")})
        self.assertIn("remote_fetch", fetch)
        self.assertNotIn("curl_pipe_shell", fetch)
        for line in ("curl -fsSL https://get.example.com | sh", "wget -qO- https://x.example.com/i | sudo bash",
                     'sh -c "$(curl -fsSL https://x.example.com/i)"', "irm https://x.example.com/i.ps1 | iex"):
            self.assertIn("curl_pipe_shell", self.flags({"README.md": line + "\n"}), line)

    def test_base64_blobs(self):
        blob = base64.b64encode(os.urandom(300)).decode()
        self.assertIn("base64_blob", self.flags({"SKILL.md": self.PLAIN + f"![x](data:image/png;base64,{blob})\n"}))
        short = base64.b64encode(os.urandom(60)).decode()
        self.assertNotIn("base64_blob", self.flags({"SKILL.md": self.PLAIN + short + "\n"}))

    def test_invisible_and_bidi_unicode(self):
        self.assertIn("invisible_unicode", self.flags({"SKILL.md": self.PLAIN + "ignore​previous\n"}))
        self.assertIn("invisible_unicode", self.flags({"SKILL.md": self.PLAIN + "abc‮dcba\n"}))
        self.assertIn("invisible_unicode", self.flags({"SKILL.md": self.PLAIN + "x\U000e0041\n"}))
        ordinary = "﻿" + self.PLAIN + "Family \U0001f468‍\U0001f469 ❤️\n"
        self.assertNotIn("invisible_unicode", self.flags({"SKILL.md": ordinary}))

    def test_binaries_archives_pyc_and_office_files(self):
        self.assertIn("binary_file", self.flags({"blob.bin": b"\x00\x01\x02"}))
        archive = self.flags({"bundle.zip": b"PK\x03\x04\x00\x00"})
        self.assertIn("archive_file", archive)
        self.assertNotIn("binary_file", archive)
        self.assertIn("pyc_file", self.flags({"__pycache__/x.cpython-311.pyc": b"\x00\x0d"}))
        self.assertIn("office_file", self.flags({"report.docx": b"PK\x03\x04\x00"}))
        image = self.flags({"logo.png": b"\x89PNG\r\n\x1a\n\x00\x00"})
        self.assertEqual(image, {"media_file"})

    def test_large_files_and_whitespace_padding(self):
        self.assertIn("large_file", self.flags({"big.md": "x" * (300 * 1024)}))
        self.assertIn("whitespace_padding", self.flags({"SKILL.md": self.PLAIN + " " * 3000 + "hidden\n"}))
        self.assertNotIn("whitespace_padding", self.flags({"SKILL.md": self.PLAIN}))

    def test_symlinks_recorded_by_fetch(self):
        self.assertIn("symlink", self.flags({"SKILL.md": self.PLAIN}, symlinks=["link.md"]))

    def test_code_flags_decide_the_class(self):
        self.assertFalse(ct.CODE_FLAGS & self.flags({"SKILL.md": self.PLAIN, "logo.png": b"\x89PNG\x00"}))
        self.assertTrue(ct.CODE_FLAGS & self.flags({"SKILL.md": self.PLAIN, "scripts/run.py": "print(1)\n"}))


class SmallPartsTest(unittest.TestCase):
    def test_frontmatter_block_scalars_and_lists(self):
        fm = ct.parse_frontmatter('---\nname: "x"\ndescription: |-\n  Line one.\n  Line two.\n'
                                  "license: Complete terms in LICENSE.txt\nallowed-tools:\n- Read\n- Bash\n---\nbody")
        self.assertEqual(fm["name"], "x")
        self.assertEqual(fm["description"], "Line one.\nLine two.")
        self.assertEqual(fm["allowed-tools"], ["Read", "Bash"])
        self.assertEqual(ct.parse_frontmatter("no header"), {})

    def test_registry_namespace_must_belong_to_the_service(self):
        self.assertTrue(ct.namespace_matches_service("io.github.acme/server", "acme", {}))
        self.assertTrue(ct.namespace_matches_service("io.github.acme-inc/server", "acme", {"acme-inc": "acme"}))
        self.assertTrue(ct.namespace_matches_service("com.acme/server", "acme", {}, {"acme": ["acme.com"]}))
        self.assertTrue(ct.namespace_matches_service("com.acme.mcp/server", "acme.com", {}))
        # A short service name says nothing about domains: io.acme could belong to anyone.
        self.assertFalse(ct.namespace_matches_service("io.acme/server", "acme", {}, {"acme": ["acme.com"]}))
        self.assertFalse(ct.namespace_matches_service("io.github.someone/acme", "acme", {}))
        self.assertFalse(ct.namespace_matches_service("com.notacme/server", "acme", {}, {"acme": ["acme.com"]}))

    def test_signals_follow_the_runtime_grammar(self):
        ok = {"commands": ["terraform"], "hosts": ["stripe.com", "*.stripe.com"], "files": ["*.tf", "Dockerfile"],
              "manifest_deps": ["npm:@anthropic-ai/sdk", "go:github.com/stripe/stripe-go/v76", "anthropic"]}
        self.assertEqual(ct.signal_problems(ok), [])
        for key, bad in (("commands", "Terraform"), ("commands", "git"), ("hosts", "*.com"), ("hosts", "Stripe.com"),
                         ("files", "*"), ("files", "*.md"), ("manifest_deps", "maven:junit")):
            self.assertTrue(ct.signal_problems(dict(ok, **{key: [bad]})), bad)

    def test_generic_process_category(self):
        self.assertEqual(ct.categorise("i", "tdd", "Test-driven development coach.", None, [], None, {})[0],
                         "generic_process")
        # The same words with a connection to a service are a toolchain, not a process skill.
        self.assertEqual(ct.categorise("i", "playwright", "Browser testing.", None, [{"name": "pw"}], None, {})[0],
                         "toolchain_service")
        self.assertEqual(ct.categorise("i", "tdd", "Test-driven.", None, [], None, {"i": "domain_tooling"}),
                         ("domain_tooling", "override"))


# ------------------------------------------------------------------------------------------------ whole pipeline

class PipelineTest(TempDirTest):
    def setUp(self):
        super().setUp()
        repos = self.tmp / "repos"
        self.hooks_repo = repos / "acme-hooks"
        self.hooks_v1 = commit(self.hooks_repo, {
            ".claude-plugin/plugin.json": json.dumps({"name": "acme-hooks"}),
            "hooks/hooks.json": json.dumps({"hooks": {"PostToolUse": []}}),
            "README.md": "v1\n"})
        self.hooks_v2 = commit(self.hooks_repo, {"README.md": "v2\n"})
        self.mono_repo = repos / "mono"
        self.mono_sha = commit(self.mono_repo, {
            "LICENSE": MIT,
            "plugins/sub/.claude-plugin/plugin.json": json.dumps({"name": "acme-sub"}),
            "plugins/sub/skills/deploy/SKILL.md": skill_md("deploy", "Deploys to Acme Cloud."),
            "other/stuff.md": "not part of the plugin\n"})
        self.market_repo = repos / "claude-plugins-official"
        plugins = [
            {"name": "sqlite-tools", "description": "Query SQLite databases with the sqlite3 CLI.",
             "author": {"name": "Anthropic"}, "category": "database", "source": "./plugins/sqlite-tools"},
            {"name": "code-review", "description": "Automated code review for pull requests.",
             "author": {"name": "Anthropic"}, "category": "productivity", "source": "./plugins/code-review"},
            {"name": "acme-hooks", "description": "Formats Acme config files on save.", "author": {"name": "Acme"},
             "category": "development",
             "source": {"source": "url", "url": "https://github.com/acme/acme-hooks.git", "sha": self.hooks_v1}},
            {"name": "acme-sub", "description": "Acme deploy helpers.", "category": "deployment",
             "source": {"source": "git-subdir", "url": "https://github.com/acme/mono.git", "path": "plugins/sub",
                        "ref": "main", "sha": self.mono_sha}},
            {"name": "acme-unpinned", "description": "Acme hooks at whatever main is.", "category": "deployment",
             "source": {"source": "github", "repo": "acme/acme-hooks", "path": "hooks", "ref": "main"}},
            {"name": "xcode", "description": "Runs a local command.",
             "source": {"source": "command", "command": "xcrun agent plugin path"}},
        ]
        self.market_sha = commit(self.market_repo, {
            ".claude-plugin/marketplace.json": json.dumps({"name": "claude-plugins-official", "plugins": plugins}),
            "plugins/sqlite-tools/.claude-plugin/plugin.json": json.dumps({"name": "sqlite-tools"}),
            "plugins/sqlite-tools/.mcp.json": json.dumps(
                {"mcpServers": {"sqlite": {"command": "npx", "args": ["-y", "mcp-sqlite"]}}}),
            "plugins/sqlite-tools/skills/sqlite/SKILL.md": skill_md("sqlite", "Use sqlite3."),
            "plugins/code-review/commands/review.md": "Review the diff.\n"})
        self.skills_repo = repos / "skills"
        self.skills_sha = commit(self.skills_repo, {
            ".claude-plugin/marketplace.json": json.dumps({"name": "anthropic-agent-skills", "plugins": [
                {"name": "document-skills", "source": "./", "strict": False, "skills": ["./skills/pdf-tools"]}]}),
            "skills/brand-kit/SKILL.md": skill_md(
                "brand-kit", "Applies the Acme brand colours and fonts to slides. Use when the user asks for "
                "on-brand slides.", extra="license: Complete terms in LICENSE.txt\n"),
            "skills/brand-kit/LICENSE.txt": APACHE,
            "skills/brand-kit/palette.md": "# Palette\n\n- Ink: #111111\n",
            "skills/pdf-tools/SKILL.md": skill_md(
                "pdf-tools", "Fill and merge PDF forms. Use when the user works with PDF files.",
                extra="license: Complete terms in LICENSE.txt\n"),
            "skills/pdf-tools/LICENSE.txt": APACHE,
            "skills/pdf-tools/scripts/merge.py": "print('merge')\n",
            "skills/no-licence/SKILL.md": skill_md(
                "no-licence", "Explains Terraform plan output. Use when a plan is hard to read."),
            "skills/closed/SKILL.md": skill_md(
                "closed", "Builds Acme spreadsheets. Use when the user needs an Acme report.",
                extra="license: Proprietary. LICENSE.txt has complete terms\n"),
            "skills/closed/LICENSE.txt": PROPRIETARY,
            "skills/tdd-coach/SKILL.md": skill_md(
                "tdd-coach", "Coaches test-driven development, one failing unit test first. Use when the user "
                "starts a feature.", extra="license: MIT\n"),
            "skills/tdd-coach/LICENSE": MIT,
            "skills/mit-header/SKILL.md": skill_md(
                "mit-header", "Formats Acme invoices. Use when the user invoices a customer.",
                extra="license: MIT\n")})
        self.service_repo = repos / "acme-skills"
        blob = base64.b64encode(os.urandom(300)).decode()
        commit(self.service_repo, {
            "LICENSE": MIT, "NOTICE": "Acme notice.\n",
            "skills/acme-cli/SKILL.md": skill_md(
                "acme-cli", "Drives the acme CLI for Acme Cloud. Use when the user deploys to Acme Cloud."),
            "skills/acme-logo/SKILL.md": skill_md(
                "acme-logo", "Adds the Acme logo to documents. Use when a page needs the Acme logo.",
                body=f"![logo](data:image/png;base64,{blob})\n")})
        self.work = self.tmp / "work"
        self.drafts = self.tmp / "drafts.json"
        self.reviews = self.tmp / "reviews.json"
        self.out = self.tmp / "catalog"
        self.sources_file = self.tmp / "sources.json"
        self.sources = {
            "format": 1,
            "marketplaces": [{"repo": "anthropics/claude-plugins-official", "ref": "main",
                              "location": str(self.market_repo)}],
            "skill_repos": [{"repo": "anthropics/skills", "ref": "main", "location": str(self.skills_repo)}],
            "service_repos": [{"service": "acme", "repo": "acme/acme-skills", "ref": "main", "take": "skills",
                               "location": str(self.service_repo)}],
            "service_orgs": {},
            "mirrors": {"acme/acme-hooks": str(self.hooks_repo), "acme/mono": str(self.mono_repo)},
            "category_overrides": {},
        }

    # -- helpers

    def pipeline(self) -> None:
        self.sources_file.write_text(json.dumps(self.sources))
        code, out = run("fetch", "--sources", str(self.sources_file), "--work", str(self.work))
        self.assertEqual(code, 0, out)
        run("scan", "--work", str(self.work))
        run("draft", "--work", str(self.work), "--out", str(self.drafts))

    def fetched(self) -> dict:
        return ct.read_json(self.work / "fetch.json")

    def scanned(self) -> dict:
        return {s["id"]: s for s in ct.read_json(self.work / "scan.json")["items"]}

    def edit_draft(self, iid: str, **fields) -> None:
        data = ct.read_json(self.drafts)
        data["items"][iid].update(fields)
        ct.write_json(self.drafts, data)

    def review(self, *args: str) -> str:
        return run("review", "--drafts", str(self.drafts), "--reviews", str(self.reviews), *args)[1]

    def approve(self, *ids: str, extra: tuple = ()) -> str:
        """Approves as a maintainer would after writing signals: an entry needs a command, host or file signal."""
        data = ct.read_json(self.drafts)
        for iid in ids:
            signals = data["items"][iid]["signals"]
            if not any(signals[k] for k in ct.MATCHING_SIGNALS):
                signals["commands"] = [iid.rsplit("/", 1)[-1]]
        ct.write_json(self.drafts, data)
        args = [a for iid in ids for a in ("--approve", iid)]
        return self.review(*args, "--by", "maintainer", *extra)

    def build(self) -> tuple[dict, dict]:
        run("build", "--work", str(self.work), "--drafts", str(self.drafts), "--reviews", str(self.reviews),
            "--out", str(self.out))
        return ct.read_json(self.out / "catalog.json"), ct.read_json(self.work / "build_report.json")

    def shipped_ids(self) -> list[str]:
        return [e["id"] for e in self.build()[0]["entries"]]

    BRAND = "anthropics/skills/skills/brand-kit"
    PDF = "anthropics/skills/skills/pdf-tools"
    TDD = "anthropics/skills/skills/tdd-coach"
    ACME_CLI = "acme/acme-skills/skills/acme-cli"
    ACME_LOGO = "acme/acme-skills/skills/acme-logo"
    HOOKS = "acme/acme-hooks"
    SQLITE = "anthropics/claude-plugins-official/plugins/sqlite-tools"

    # -- fetch

    def test_fetch_pins_a_sha_for_every_item(self):
        self.pipeline()
        fetched = self.fetched()
        items = {i["id"]: i for i in fetched["items"]}
        self.assertEqual(items[self.BRAND]["sha"], self.skills_sha)
        self.assertEqual(items[self.SQLITE]["sha"], self.market_sha)
        # The marketplace pins acme-hooks to v1; main has moved on to v2 and must not be what was fetched.
        self.assertEqual(items[self.HOOKS]["sha"], self.hooks_v1)
        self.assertEqual((self.work / items[self.HOOKS]["tree"] / "README.md").read_text(), "v1\n")
        mono = self.work / items["acme/mono/plugins/sub"]["tree"]
        self.assertTrue((mono / "plugins/sub/skills/deploy/SKILL.md").is_file())
        self.assertTrue((mono / "LICENSE").is_file())
        self.assertFalse((mono / "other").exists())
        self.assertIn("claude-plugins-official:xcode", [s["id"] for s in fetched["skipped"]])

    def test_fetch_uses_a_sha_given_in_sources_over_the_ref(self):
        commit(self.skills_repo, {"skills/brand-kit/palette.md": "# Palette\n\n- Ink: #222222\n"})
        self.sources["skill_repos"][0]["sha"] = self.skills_sha
        self.pipeline()
        items = {i["id"]: i for i in self.fetched()["items"]}
        self.assertEqual(items[self.BRAND]["sha"], self.skills_sha)
        palette = self.work / items[self.BRAND]["tree"] / "skills/brand-kit/palette.md"
        self.assertIn("#111111", palette.read_text())

    def test_fetch_includes_files_the_archive_leaves_out_and_records_symlinks(self):
        repo = self.tmp / "repos" / "attr"
        write_files(repo, {".gitattributes": "skills/x/hidden.md export-ignore\n",
                           "skills/x/SKILL.md": skill_md("x", "X skill."), "skills/x/hidden.md": "seen by users\n"})
        repo.joinpath("skills/x/link.md").symlink_to("SKILL.md")
        commit(repo, {})
        self.sources.update(marketplaces=[], service_repos=[],
                            skill_repos=[{"repo": "anthropics/attr", "ref": "main", "location": str(repo)}])
        self.pipeline()
        item = self.fetched()["items"][0]
        self.assertTrue((self.work / item["tree"] / "skills/x/hidden.md").is_file())
        self.assertIn("symlink", self.scanned()["anthropics/attr/skills/x"]["flags"])

    # -- scan

    def test_scan_licence_gate(self):
        self.pipeline()
        s = self.scanned()
        self.assertEqual((s[self.BRAND]["licence"], s[self.BRAND]["copyable"]), ("Apache-2.0", True))
        none = s["anthropics/skills/skills/no-licence"]
        self.assertEqual((none["licence"], none["copyable"]), (None, False))
        self.assertIn("licence_none", none["flags"])
        closed = s["anthropics/skills/skills/closed"]
        self.assertEqual((closed["licence"], closed["copyable"]), (None, False))
        self.assertIn("licence_proprietary", closed["flags"])
        self.assertEqual((s[self.ACME_CLI]["licence"], s[self.ACME_CLI]["licence_from"]), ("MIT", "repo"))
        header_only = s["anthropics/skills/skills/mit-header"]
        self.assertEqual((header_only["licence"], header_only["copyable"]), ("MIT", False))
        self.assertIn("licence_text_missing", header_only["flags"])
        self.assertIsNone(header_only["install"])

    def test_scan_assigns_class_publisher_and_install(self):
        self.pipeline()
        s = self.scanned()
        self.assertEqual(s[self.BRAND]["class"], "text_only")
        self.assertEqual(s[self.BRAND]["install"], {"copy_path": "files/anthropics__skills__skills__brand-kit"})
        self.assertEqual(s[self.PDF]["class"], "runs_code")
        self.assertEqual(s[self.PDF]["install"], {"plugin": "document-skills@anthropic-agent-skills",
                                                  "marketplace_add": "anthropics/skills"})
        self.assertEqual(s[self.PDF]["files"], [])
        self.assertEqual(s[self.SQLITE]["class"], "runs_code")
        self.assertIn("runtime_package", s[self.SQLITE]["flags"])
        self.assertEqual((s[self.SQLITE]["publisher_class"], s[self.SQLITE]["category"]),
                         ("anthropic", "toolchain_service"))
        self.assertEqual(s[self.HOOKS]["class"], "runs_code")
        self.assertEqual(s[self.HOOKS]["publisher_class"], "anthropic_listed")
        self.assertEqual(s["acme/mono/plugins/sub"]["class"], "text_only")
        self.assertEqual((s[self.ACME_CLI]["publisher_class"], s[self.ACME_CLI]["service"]), ("service_own", "acme"))
        self.assertIn("unpinned_in_marketplace", s["acme/acme-hooks/hooks"]["flags"])

    # -- draft and review

    def test_draft_never_approves_and_keeps_what_a_person_wrote(self):
        self.pipeline()
        self.assertFalse(self.reviews.exists())
        self.assertEqual(self.shipped_ids(), [])
        self.edit_draft(self.BRAND, use_when=["make slides on brand"])
        run("draft", "--work", str(self.work), "--out", str(self.drafts))
        draft = ct.read_json(self.drafts)["items"][self.BRAND]
        self.assertEqual(draft["use_when"], ["make slides on brand"])
        self.assertNotIn("use_when", draft["_seeded"])
        self.assertIn("not reviewed yet", self.review())

    # -- build

    def test_unreviewed_entry_is_not_shipped(self):
        self.pipeline()
        catalog, report = self.build()
        self.assertEqual(catalog["entries"], [])
        self.assertEqual(report["held"][self.PDF], "not reviewed yet")
        self.assertFalse((self.out / "files").exists())

    def test_approved_text_only_skill_ships_with_its_files_and_licence(self):
        self.pipeline()
        self.approve(self.BRAND, self.ACME_CLI, self.PDF)
        catalog, _ = self.build()
        entries = {e["id"]: e for e in catalog["entries"]}
        self.assertEqual(sorted(entries), sorted([self.BRAND, self.ACME_CLI, self.PDF]))
        brand = entries[self.BRAND]
        self.assertEqual(brand["review"]["sha"], self.skills_sha)
        self.assertEqual(brand["review"]["verdict"], "accepted")
        folder = self.out / brand["install"]["copy_path"]
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["LICENSE.txt", "SKILL.md", "palette.md"])
        self.assertEqual(runtime_content_hash(folder), brand["content_hash"])
        self.assertEqual([f["path"] for f in brand["files"]], ["LICENSE.txt", "SKILL.md", "palette.md"])
        for f in brand["files"]:
            self.assertEqual(hashlib.sha256((folder / f["path"]).read_bytes()).hexdigest(), f["sha256"])
        # The repository's licence and notice travel with a skill that has none of its own.
        cli = entries[self.ACME_CLI]
        cli_folder = self.out / cli["install"]["copy_path"]
        self.assertEqual([f["path"] for f in cli["files"]], ["LICENSE", "NOTICE", "SKILL.md"])
        self.assertIn("Permission is hereby granted", (cli_folder / "LICENSE").read_text())
        self.assertEqual(runtime_content_hash(cli_folder), cli["content_hash"])
        self.assertEqual(cli["service"], "acme")
        # A skill that runs code is never copied; it points at the plugin that installs it.
        self.assertEqual(entries[self.PDF]["install"], {"plugin": "document-skills@anthropic-agent-skills",
                                                        "marketplace_add": "anthropics/skills"})
        self.assertEqual(sorted(p.name for p in (self.out / "files").iterdir()),
                         sorted(ct.safe_id(i) for i in (self.BRAND, self.ACME_CLI)))

    def test_entry_is_held_when_its_sha_changes_after_approval(self):
        self.pipeline()
        self.approve(self.BRAND)
        self.assertEqual(self.shipped_ids(), [self.BRAND])
        commit(self.skills_repo, {"skills/brand-kit/palette.md": "# Palette\n\n- Ink: #222222\n"})
        self.pipeline()
        catalog, report = self.build()
        self.assertEqual(catalog["entries"], [])
        self.assertIn("SHA changed since the last review", report["held"][self.BRAND])
        self.assertFalse((self.out / "files").exists())  # its old files must not linger in the release
        self.assertIn(self.BRAND, self.review().split("Needs review")[1].split("\n\n")[0])

    def test_approve_unchanged_when_only_the_sha_moved(self):
        self.pipeline()
        self.approve(self.BRAND)
        commit(self.skills_repo, {"skills/tdd-coach/SKILL.md": skill_md("tdd-coach", "Changed. Use when x.")})
        self.pipeline()
        _, report = self.build()
        self.assertIn("review --approve-unchanged", report["held"][self.BRAND])
        listing = self.review("--approve-unchanged", "--by", "maintainer")
        self.assertIn(f"approved unchanged {self.BRAND}", listing)
        catalog, _ = self.build()
        self.assertEqual([e["id"] for e in catalog["entries"]], [self.BRAND])
        self.assertNotEqual(catalog["entries"][0]["review"]["sha"], self.skills_sha)

    def test_entry_edited_after_approval_is_held(self):
        self.pipeline()
        self.approve(self.BRAND)
        draft = ct.read_json(self.drafts)["items"][self.BRAND]
        self.edit_draft(self.BRAND, signals=dict(draft["signals"], commands=["acme-brand"]))
        _, report = self.build()
        self.assertIn("entry edited since it was approved", report["held"][self.BRAND])

    def test_entry_without_a_matching_signal_is_refused(self):
        self.pipeline()
        self.review("--approve", self.BRAND, "--by", "maintainer")
        _, report = self.build()
        self.assertIn("no commands, hosts or files signal", report["refused"][self.BRAND])

    def test_runs_code_from_a_non_credible_publisher_is_refused(self):
        self.pipeline()
        self.approve(self.HOOKS)
        _, report = self.build()
        self.assertIn("neither Anthropic nor the service itself", report["refused"][self.HOOKS])
        # Once the maintainer records that the acme org is Acme's own, the same plugin may ship after review.
        self.sources["service_orgs"] = {"acme": "acme"}
        self.pipeline()
        draft = ct.read_json(self.drafts)["items"][self.HOOKS]
        self.assertEqual((draft["publisher_class"], draft["service"]), ("service_own", "acme"))
        self.approve(self.HOOKS)
        self.assertIn(self.HOOKS, self.shipped_ids())

    def test_generic_process_skill_is_excluded_unless_overridden(self):
        self.pipeline()
        self.assertEqual(self.scanned()[self.TDD]["category"], "generic_process")
        self.approve(self.TDD)
        _, report = self.build()
        self.assertIn("generic process", report["refused"][self.TDD])
        self.sources["category_overrides"] = {self.TDD: "domain_tooling"}
        self.pipeline()
        self.approve(self.TDD)
        self.assertIn(self.TDD, self.shipped_ids())

    def test_hard_flags_need_explicit_acceptance(self):
        self.pipeline()
        self.approve(self.ACME_LOGO)
        _, report = self.build()
        self.assertIn("base64_blob", report["held"][self.ACME_LOGO])
        self.approve(self.ACME_LOGO, extra=("--accept-flags", "base64_blob"))
        self.assertIn(self.ACME_LOGO, self.shipped_ids())

    def test_never_flags_and_missing_install_paths_are_refused(self):
        self.pipeline()
        self.approve("acme/acme-hooks/hooks", "anthropics/skills/skills/no-licence")
        _, report = self.build()
        self.assertIn("unpinned_in_marketplace", report["refused"]["acme/acme-hooks/hooks"])
        self.assertIn("no install path", report["refused"]["anthropics/skills/skills/no-licence"])

    def test_rejected_entry_is_not_shipped(self):
        self.pipeline()
        self.approve(self.BRAND)
        self.review("--reject", self.BRAND, "--by", "maintainer")
        _, report = self.build()
        self.assertEqual(report["held"][self.BRAND], "rejected at this SHA")
        history = ct.read_json(self.reviews)["history"]
        self.assertEqual([r["verdict"] for r in history], ["approved", "rejected"])

if __name__ == "__main__":
    unittest.main()
