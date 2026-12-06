"""#9: setup that stays true. Stale commands in CLAUDE.md, paths that no longer exist, a package manager switch."""
from __future__ import annotations

import json
import unittest

from tests.helpers import StoreTestCase

FAIL = "npm ERR! Missing script: test"
REQUEST = "run the api tests and fix what fails please"


class StaleCommandTest(StoreTestCase):
    def claude_md(self, repo, text="# API\n\nRun the tests with `npm test`.\n"):
        return self.write(repo / "CLAUDE.md", text)

    def sessions(self, repo, fails: int, passes: int, day: int = 1) -> None:
        """`fails` sessions where `npm test` failed and `pnpm test` then worked, then sessions where only `pnpm test`
        ran, up to `passes` passes in all."""
        for i in range(max(fails, passes)):
            calls = ([("Bash", "npm test", FAIL)] if i < fails else []) + ([("Bash", "pnpm test", None)] if i < passes else [])
            self.session_of_runs(repo, [(f"{REQUEST} ({i})", calls)], ts=f"2026-11-{day + i:02d}T10:00:00Z")

    def stale(self, signal="stale_command") -> list[dict]:
        return self.rows("SELECT * FROM opportunity WHERE signal = ?", signal)

    def test_npm_test_failing_twice_and_pnpm_test_passing_three_times_gives_one_row(self):
        repo = self.repo("api")
        self.claude_md(repo)
        self.sessions(repo, fails=2, passes=3)
        self.digest()
        rows = self.stale()
        self.assertEqual(len(rows), 1)
        o = rows[0]
        self.assertEqual((o["fix_type"], o["qualifies"], o["repo"]), ("claude_md", 1, str(repo)))
        self.assertIn("CLAUDE.md line 3 says `npm test`", o["summary"])
        self.assertIn("`pnpm test` worked in 3 runs", o["summary"])
        self.assertIn("`npm test` failed in 2 runs", o["summary"])
        self.assertIn("change `npm test` to `pnpm test`", o["fix"])
        self.assertEqual(len(json.loads(o["refs"])), 5)  # two failures, three passes
        listing = self.mcp().TOOLS["opportunities"][2]({})
        self.assertIn("change `npm test` to `pnpm test`", listing)
        out = self.verify()
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)

    def test_below_the_thresholds_there_is_no_row(self):
        repo = self.repo("api")
        self.claude_md(repo)
        self.sessions(repo, fails=1, passes=3)
        self.digest()
        self.assertEqual(self.stale(), [])

    def test_one_pass_of_the_replacement_is_not_enough(self):
        repo = self.repo("api")
        self.claude_md(repo)
        self.sessions(repo, fails=2, passes=1)
        self.digest()
        self.assertEqual(self.stale(), [])

    def test_failures_from_before_the_line_was_there_do_not_count(self):
        repo = self.repo("api")
        md = self.claude_md(repo, "# API\n")
        self.sessions(repo, fails=2, passes=3)
        self.digest()
        md.write_text("# API\n\nRun the tests with `npm test`.\n")
        self.digest()
        self.assertEqual(self.stale(), [])
        self.session_of_runs(repo, [("an unrelated request that edits nothing at all", [("Read", "README.md")])],
                             ts="2026-11-20T10:00:00Z")
        self.digest()  # the line now has its own setup_change row; the runs are still before it
        self.assertEqual(self.stale(), [])

    def test_a_line_that_already_names_the_replacement_is_left_alone(self):
        repo = self.repo("api")
        self.claude_md(repo, "# API\n\nUse `pnpm test`, never `npm test`.\n")
        self.sessions(repo, fails=2, passes=3)
        self.digest()
        self.assertEqual(self.stale(), [])


class MissingPathTest(StoreTestCase):
    SKILL = ("---\nname: release\ndescription: Cut a release\n---\n\n# Release\n\n"
             "1. Run `scripts/check.sh` first.\n"
             "2. Then run `./scripts/release.sh --dry-run`.\n"
             "See https://example.com/docs/release.md and [the guide](https://example.com/guide/a.md).\n"
             "Edit only `src/**/*.ts` files.\n")

    def setup_repo(self):
        repo = self.repo("api")
        self.write(repo / "scripts" / "check.sh", "#!/bin/sh\n")
        self.write(repo / ".claude" / "skills" / "release" / "SKILL.md", self.SKILL)
        self.session_of_runs(repo, [("cut a release of the api please now", [("Skill", "release"),
                                                                           ("Bash", "scripts/check.sh", None)])],
                             ts="2026-11-03T10:00:00Z")
        return repo

    def missing(self) -> list[dict]:
        return self.rows("SELECT * FROM opportunity WHERE signal = 'missing_path'")

    def test_a_skill_referencing_a_missing_script_gives_one_row(self):
        repo = self.setup_repo()
        self.digest()
        rows = self.missing()
        self.assertEqual(len(rows), 1)
        o = rows[0]
        self.assertEqual((o["fix_type"], o["qualifies"]), ("skill_edit", 1))
        self.assertIn("Skill `release` refers to `./scripts/release.sh` (line 9), which no longer exists", o["summary"])
        self.assertNotIn("check.sh", o["summary"])
        self.assertNotIn("example.com", o["summary"])
        self.assertNotIn("src/", o["summary"])
        self.assertIn("`./scripts/release.sh`", o["fix"])
        self.assertTrue(json.loads(o["refs"]))  # the run that loaded the skill
        out = self.verify()
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)

    def test_a_moved_script_names_where_it_is_now(self):
        repo = self.setup_repo()
        self.write(repo / "tools" / "release.sh", "#!/bin/sh\n")
        self.digest()
        o = self.missing()[0]
        self.assertIn("change `./scripts/release.sh` to `tools/release.sh`", o["fix"])

    def test_existing_paths_and_urls_give_no_row(self):
        repo = self.setup_repo()
        self.write(repo / "scripts" / "release.sh", "#!/bin/sh\n")
        self.write(repo / "CLAUDE.md", "# API\n\nDocs at https://example.com/a/b.md; config in `config/app.json`, "
                                       "`~/.claude/settings.json` and `src/*.ts`.\n")
        self.write(repo / "config" / "app.json", "{}")
        self.write_json(self.home / ".claude" / "settings.json", {})
        self.digest()
        self.assertEqual(self.missing(), [])

    def test_a_missing_script_named_in_plain_text_gives_a_row(self):
        repo = self.setup_repo()
        self.write(repo / "scripts" / "release.sh", "#!/bin/sh\n")
        self.write(repo / "CLAUDE.md", "# API\n\nBefore a deploy, run scripts/smoke.sh.\n")
        self.digest()
        rows = self.missing()
        self.assertEqual(len(rows), 1)
        self.assertIn("CLAUDE.md line 3 refers to `scripts/smoke.sh`, which no longer exists", rows[0]["summary"])

    def test_prose_without_paths_gives_no_row(self):
        repo = self.setup_repo()
        self.write(repo / "scripts" / "release.sh", "#!/bin/sh\n")
        self.write(repo / "CLAUDE.md", "# API\n\nKeep CI/CD green and/or ask first. Use Node.js 22, not 1/2.5 of it.\n"
                                       "Read/write access is fine; see https://example.com/docs/a.md, path/to/file.txt, "
                                       "your-repo/x.py and src/**/*.ts. The 3.5/4.0 split, e.g. TCP/IP.\n")
        self.digest()
        self.assertEqual(self.missing(), [])

    def test_a_claude_md_path_that_is_gone_gives_a_claude_md_row(self):
        repo = self.setup_repo()
        self.write(repo / "scripts" / "release.sh", "#!/bin/sh\n")
        self.write(repo / "CLAUDE.md", "# API\n\nThe schema lives in `db/schema.sql`.\n")
        self.digest()
        rows = self.missing()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["fix_type"], "claude_md")
        self.assertIn("CLAUDE.md line 3 refers to `db/schema.sql`, which no longer exists", rows[0]["summary"])


class ManagerSwitchTest(StoreTestCase):
    def test_a_pnpm_lockfile_with_claude_md_still_naming_npm_gives_a_row(self):
        repo = self.repo("web")
        self.write(repo / "pnpm-lock.yaml", "lockfileVersion: 9\n")
        self.write(repo / "CLAUDE.md", "# Web\n\nInstall with `npm install`.\nBuild with `npm run build`.\n")
        self.session_of_runs(repo, [("build the web app and check it works", [("Bash", "pnpm run build", None)])],
                             ts="2026-11-03T10:00:00Z")
        self.digest()
        rows = self.rows("SELECT * FROM opportunity WHERE signal = 'manager_switch'")
        self.assertEqual(len(rows), 1)
        o = rows[0]
        self.assertEqual((o["fix_type"], o["qualifies"]), ("claude_md", 1))
        self.assertIn("pnpm-lock.yaml", o["summary"])
        self.assertIn("lines 3, 4", o["summary"])
        self.assertIn("change `npm` to `pnpm`", o["fix"])

    def test_no_row_while_the_old_lockfile_is_still_there(self):
        repo = self.repo("web")
        self.write(repo / "pnpm-lock.yaml", "lockfileVersion: 9\n")
        self.write(repo / "package-lock.json", "{}")
        self.write(repo / "CLAUDE.md", "# Web\n\nInstall with `npm install`.\n")
        self.session_of_runs(repo, [("build the web app and check it works", [("Bash", "pnpm run build", None)])],
                             ts="2026-11-03T10:00:00Z")
        self.digest()
        self.assertEqual(self.rows("SELECT * FROM opportunity WHERE signal = 'manager_switch'"), [])

    def test_a_stale_command_row_covers_its_line_so_the_switch_row_does_not_repeat_it(self):
        repo = self.repo("api")
        self.write(repo / "pnpm-lock.yaml", "lockfileVersion: 9\n")
        self.write(repo / "CLAUDE.md", "# API\n\nRun the tests with `npm test`.\n")
        for i in range(3):
            calls = ([("Bash", "npm test", FAIL)] if i < 2 else []) + [("Bash", "pnpm test", None)]
            self.session_of_runs(repo, [(f"{REQUEST} ({i})", calls)], ts=f"2026-11-{1 + i:02d}T10:00:00Z")
        self.digest()
        signals = [r["signal"] for r in self.rows("SELECT signal FROM opportunity WHERE signal IN "
                                                   "('stale_command', 'manager_switch')")]
        self.assertEqual(signals, ["stale_command"])
        also = json.loads(self.rows("SELECT also FROM opportunity WHERE signal = 'stale_command'")[0]["also"])
        self.assertTrue(also[0]["key"].startswith("claude_md:manager_switch:"))


class MatchersTest(StoreTestCase):
    def test_every_new_signal_has_a_matcher_for_the_scorecard(self):
        import opportunities
        for signal in ("stale_command", "missing_path", "manager_switch"):
            self.assertIn(signal, opportunities.MATCHERS)
            self.assertIn(signal, opportunities.RULES)


if __name__ == "__main__":
    unittest.main()
