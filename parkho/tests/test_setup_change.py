"""Eval 1 (#2): every change to the setup is recorded in setup_change, at each digest."""
from __future__ import annotations

import json
import unittest

from tests.helpers import StoreTestCase


class SetupChangeTest(StoreTestCase):
    def changes(self, kind: str | None = None) -> list[dict]:
        sql = "SELECT * FROM setup_change" + (" WHERE kind = ?" if kind else "") + " ORDER BY ts, kind, name"
        return self.rows(sql, *([kind] if kind else []))

    def test_claude_md_line_added_then_removed(self):
        repo = self.repo("api")
        md = self.write(repo / "CLAUDE.md", "# API\n\nRun tests with npm test.\n")
        self.session(repo)
        self.digest()
        self.assertEqual(self.changes("claude_md_line"), [])  # already there on the first look

        md.write_text("# API\n\nRun tests with npm test.\nNever push to main.\n")
        self.digest()
        rows = self.changes("claude_md_line")
        self.assertEqual([(r["action"], r["scope"], r["source"]) for r in rows], [("added", "repo api", "you")])
        self.assertTrue(rows[0]["name"].startswith("CLAUDE.md:"))
        self.assertIn("Never push to main.", rows[0]["detail"])

        md.write_text("# API\n\nRun tests with npm test.\n")
        self.digest()
        rows = self.changes("claude_md_line")
        self.assertEqual([r["action"] for r in rows], ["added", "removed"])
        self.assertEqual(rows[0]["name"], rows[1]["name"])

    def test_whitespace_and_blank_lines_are_not_changes(self):
        repo = self.repo("api")
        md = self.write(repo / "CLAUDE.md", "# API\nRun tests with npm test.\n")
        self.session(repo)
        self.digest()
        md.write_text("# API\n\n\n   Run  tests with npm test.   \n")
        self.digest()
        self.assertEqual(self.changes(), [])

    def test_global_claude_md_line_has_global_scope(self):
        md = self.write(self.home / ".claude" / "CLAUDE.md", "Be brief.\n")
        self.session(self.repo("api"))
        self.digest()
        md.write_text("Be brief.\nUse uv, not pip.\n")
        self.digest()
        rows = self.changes()
        self.assertEqual([(r["kind"], r["action"], r["scope"]) for r in rows], [("claude_md_line", "added", "global")])
        self.assertTrue(rows[0]["name"].startswith("~/.claude/CLAUDE.md:"))

    def test_digest_again_with_nothing_changed_adds_no_rows(self):
        repo = self.repo("api")
        md = self.write(repo / "CLAUDE.md", "one\n")
        self.session(repo)
        self.digest()
        md.write_text("one\ntwo\n")
        self.digest()
        self.assertEqual(len(self.changes()), 1)
        self.session(repo)  # a new session: the rollup runs again, the setup is the same
        self.assertTrue(self.digest()["rolled_up"])
        self.digest()
        self.assertEqual(len(self.changes()), 1)

    def test_hooks_and_permission_rules_without_secret_values(self):
        repo = self.repo("api")
        secret = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
        settings = repo / ".claude" / "settings.json"
        self.write_json(settings, {"permissions": {"allow": ["Bash(npm test:*)"]},
                                   "env": {"GITHUB_TOKEN": secret}})
        self.session(repo)
        self.digest()
        self.assertEqual(self.changes(), [])

        self.write_json(settings, {
            "permissions": {"allow": ["Bash(npm test:*)", f"Bash(curl -H 'Authorization: token {secret}':*)"],
                            "deny": ["Bash(rm -rf:*)"]},
            "env": {"GITHUB_TOKEN": secret},
            "hooks": {"PostToolUse": [{"matcher": "Edit|Write",
                                       "hooks": [{"type": "command", "command": f"GH={secret} npm run lint"}]}]}})
        self.digest()
        rows = self.changes()
        self.assertEqual(sorted((r["kind"], r["action"], r["scope"]) for r in rows),
                         [("hook", "added", "repo api"), ("permission", "added", "repo api"),
                          ("permission", "added", "repo api")])
        self.assertIn("deny Bash(rm -rf:*)", [r["name"] for r in rows])
        self.assertTrue([r for r in rows if r["kind"] == "hook"][0]["name"].startswith("PostToolUse "))
        stored = json.dumps(self.rows("SELECT * FROM setup_change")) + json.dumps(self.rows("SELECT * FROM setup_state"))
        self.assertNotIn(secret, stored)
        self.assertNotIn("npm run lint", stored)  # a hook is kept as a hash only

        self.write_json(settings, {"permissions": {"allow": ["Bash(npm test:*)"]}})
        self.digest()
        removed = [r for r in self.changes() if r["action"] == "removed"]
        self.assertEqual(sorted(r["kind"] for r in removed), ["hook", "permission", "permission"])

    def test_switching_model_gives_one_row_not_one_per_session(self):
        repo = self.repo("api")
        self.session(repo, ts="2026-12-01T10:00:00Z", model="claude-opus-5")
        self.digest()
        self.session(repo, ts="2026-12-02T10:00:00Z", model="claude-sonnet-5")
        self.session(repo, ts="2026-12-02T11:00:00Z", model="claude-sonnet-5")
        self.session(repo, ts="2026-12-03T10:00:00Z", model="claude-sonnet-5")
        self.digest()
        rows = self.changes("model")
        self.assertEqual([(r["name"], r["action"], r["source"], r["scope"]) for r in rows],
                         [("claude-sonnet-5", "changed", "outside", "global")])
        self.assertEqual(rows[0]["ts"], "2026-12-02T10:00:05+00:00")  # when the new model was first used
        self.assertIn("claude-opus-5", rows[0]["detail"])

    def test_new_claude_code_version_gives_one_row(self):
        repo = self.repo("api")
        self.session(repo, ts="2026-12-01T10:00:00Z", version="2.1.300")
        self.digest()
        self.session(repo, ts="2026-12-02T10:00:00Z", version="2.1.301")
        self.session(repo, ts="2026-12-03T10:00:00Z", version="2.1.301")
        self.digest()
        rows = self.changes("claude_code_version")
        self.assertEqual([(r["name"], r["action"], r["source"]) for r in rows], [("2.1.301", "changed", "outside")])

    def skill(self, folder, name: str) -> None:
        self.write(folder / name / "SKILL.md", f"---\nname: {name}\ndescription: does {name}\n---\nSteps.\n")

    def plugins(self, **versions) -> None:
        self.write_json(self.home / ".claude" / "plugins" / "installed_plugins.json", {"version": 2, "plugins": {
            name: [{"scope": "user", "installPath": str(self.tmp / name), "version": v,
                    "installedAt": "2026-11-20T08:00:00.000Z", "gitCommitSha": f"sha-{v}"}]
            for name, v in versions.items()}})

    def test_skills_and_plugins_added_changed_removed(self):
        repo = self.repo("api")
        self.session(repo)
        self.digest()
        self.skill(self.home / ".claude" / "skills", "deploy")
        self.skill(repo / ".claude" / "skills", "migrate")
        self.plugins(**{"lint@acme": "1.0.0"})
        self.digest()
        rows = self.changes()
        self.assertEqual(sorted((r["kind"], r["name"], r["action"], r["scope"], r["source"]) for r in rows), [
            ("plugin", "lint@acme", "added", "global", "you"),
            ("skill", "deploy", "added", "global", "you"),
            ("skill", "migrate", "added", "repo api", "you")])
        self.assertEqual([r["ts"] for r in rows if r["kind"] == "plugin"], ["2026-11-20T08:00:00+00:00"])

        self.plugins(**{"lint@acme": "1.1.0"})
        (self.home / ".claude" / "skills" / "deploy" / "SKILL.md").unlink()
        (self.home / ".claude" / "skills" / "deploy").rmdir()
        self.digest()
        later = [r for r in self.changes() if r["action"] != "added"]
        self.assertEqual(sorted((r["kind"], r["name"], r["action"]) for r in later),
                         [("plugin", "lint@acme", "changed"), ("skill", "deploy", "removed")])

    def test_first_run_records_only_what_has_a_known_date(self):
        repo = self.repo("api")
        self.write(repo / "CLAUDE.md", "Use pnpm.\n")
        self.write_json(repo / ".claude" / "settings.json", {"permissions": {"allow": ["Bash(ls)"]}})
        self.skill(self.home / ".claude" / "skills", "deploy")
        self.plugins(**{"lint@acme": "1.0.0"})  # Claude Code's install date is known
        self.session(repo)
        self.digest()
        rows = self.changes()
        self.assertEqual([(r["kind"], r["name"], r["action"], r["ts"]) for r in rows],
                         [("plugin", "lint@acme", "added", "2026-11-20T08:00:00+00:00")])

    def test_public_skill_copy_is_one_row_at_its_copy_time(self):
        repo = self.repo("api")
        self.session(repo)
        self.digest()
        folder = self.home / ".claude" / "skills" / "pdf"
        self.skill(self.home / ".claude" / "skills", "pdf")
        c = self.conn()
        c.execute("INSERT INTO lock (entry_id, path, repo, sha, content_hash, ts) VALUES "
                  "('anthropic/pdf', ?, 'anthropics/skills', 'abc', 'h1', '2026-12-04T09:00:00+00:00')", (str(folder),))
        self.digest()
        rows = self.changes()
        self.assertEqual([(r["kind"], r["name"], r["action"], r["ts"]) for r in rows],
                         [("skill", "pdf", "added", "2026-12-04T09:00:00+00:00")])
        self.assertIn("anthropic/pdf", rows[0]["detail"])

        c.execute("UPDATE lock SET sha = 'def', ts = '2026-12-05T09:00:00+00:00'")
        self.skill(self.home / ".claude" / "skills", "pdf")  # the newer copy, same name
        self.digest()
        self.assertEqual([(r["action"], r["ts"]) for r in self.changes()][1:],
                         [("changed", "2026-12-05T09:00:00+00:00")])

    def recurring_error(self, repo) -> str:
        """Three sessions hitting the same error: one opportunity. Returns its key."""
        for day in (1, 2, 3):
            self.session(repo, ts=f"2026-12-0{day}T10:00:00Z", prompt=f"run the api tests please, attempt {day}",
                         error="Error: connect ECONNREFUSED 127.0.0.1:5432")
        self.digest()
        keys = [r["opportunity_key"] for r in self.rows("SELECT opportunity_key FROM opportunity "
                                                         "WHERE signal = 'recurring_error'")]
        self.assertEqual(len(keys), 1)
        return keys[0]

    def decide(self, **args) -> str:
        server = self.mcp()
        return server.tool_decide(args)

    def test_a_fix_applied_through_apply_fix_is_marked_parkho_fix(self):
        repo = self.repo("api")
        md = self.write(repo / "CLAUDE.md", "# API\n")
        key = self.recurring_error(repo)
        md.write_text("# API\nStart Postgres with `make db` before the tests.\n")  # apply-fix writes, then decides
        self.decide(ref=key, decision="applied", fix_type="claude_md", target=str(md))
        self.digest()
        rows = self.changes("claude_md_line")
        self.assertEqual([(r["action"], r["source"], r["opportunity_key"]) for r in rows], [("added", "parkho_fix", key)])
        detail = json.loads(rows[0]["detail"])
        self.assertEqual(detail["opportunity"]["signal"], "recurring_error")  # kept for Eval 2 after the row is gone
        self.assertTrue(detail["opportunity"]["run_keys"])

    def test_a_change_seen_before_the_decision_is_marked_later(self):
        repo = self.repo("api")
        md = self.write(repo / "CLAUDE.md", "# API\n")
        key = self.recurring_error(repo)
        md.write_text("# API\nStart Postgres with `make db` before the tests.\n")
        self.digest()  # a digest ran between the edit and the decision
        self.decide(ref=key, decision="applied", fix_type="claude_md", target=str(md))
        self.session(repo, ts="2026-12-05T10:00:00Z")
        self.digest()
        rows = self.changes()
        self.assertEqual([(r["kind"], r["source"], r["opportunity_key"]) for r in rows],
                         [("claude_md_line", "parkho_fix", key)])

    def test_an_applied_fix_with_no_change_seen_still_gets_its_row(self):
        repo = self.repo("api")
        key = self.recurring_error(repo)
        self.decide(ref=key, decision="applied", fix_type="script", target=str(repo / "scripts" / "db.sh"))
        self.digest()  # the decision alone is enough for a rollup
        self.digest()
        rows = self.changes()
        self.assertEqual([(r["kind"], r["action"], r["source"], r["opportunity_key"], r["scope"]) for r in rows],
                         [("script", "added", "parkho_fix", key, "repo api")])
        out = self.verify()
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("setup_change has an opportunity key exactly when it is a Parkho fix", out.stdout)

    def test_upgrading_an_existing_store_keeps_its_tables_and_records_only_dated_changes(self):
        repo = self.repo("api")
        self.write(repo / "CLAUDE.md", "Use pnpm.\n")
        self.skill(self.home / ".claude" / "skills", "deploy")
        key = self.recurring_error(repo)
        self.decide(ref=key, decision="dismissed")
        c = self.conn()  # make it a schema 10 store, from before setup changes were kept
        c.execute("INSERT INTO decision (opportunity_key, decision, fix_type, target, ts) VALUES "
                  "('hook:after_edit:00000000', 'applied', 'hook', ?, '2026-11-30T12:00:00+00:00')",
                  (str(repo / ".claude" / "settings.json"),))
        c.execute("DROP TABLE setup_change")
        c.execute("DROP TABLE setup_state")
        c.execute("UPDATE meta SET value = '10' WHERE key = 'schema_version'")
        c.close()
        self._conns.remove(c)

        self.digest()
        self.assertEqual(self.rows("SELECT decision FROM decision WHERE opportunity_key = ?", key),
                         [{"decision": "dismissed"}])
        self.assertEqual([(r["kind"], r["source"], r["ts"]) for r in self.changes()],
                         [("hook", "parkho_fix", "2026-11-30T12:00:00+00:00")])

    def test_changes_tool_lists_and_filters_read_only(self):
        repo = self.repo("api")
        md = self.write(repo / "CLAUDE.md", "one\n")
        self.session(repo, ts="2026-12-01T10:00:00Z", model="claude-opus-5")
        self.digest()
        md.write_text("one\nRun make db first.\n")
        self.session(repo, ts="2026-12-02T10:00:00Z", model="claude-sonnet-5")
        self.digest()
        server = self.mcp()
        changes = server.TOOLS["changes"][2]
        self.assertNotIn("changes", server.WRITES_STORE | server.WRITES_FILES)

        text = changes({})
        self.assertIn("Run make db first.", text)
        self.assertIn("claude-sonnet-5", text)
        only_md = changes({"kind": "claude_md_line"})
        self.assertIn("Run make db first.", only_md)
        self.assertNotIn("claude-sonnet-5", only_md)
        self.assertNotIn("Run make db first.", changes({"scope": "global"}))
        self.assertIn("Run make db first.", changes({"scope": "api"}))
        self.assertIn("claude-sonnet-5", changes({"since": "2026-12-02"}))
        self.assertNotIn("claude-sonnet-5", changes({"since": "2026-12-03"}))
        self.assertIn("no setup changes", changes({"kind": "hook"}))

    def test_a_claude_md_line_with_a_secret_is_kept_redacted(self):
        repo = self.repo("api")
        md = self.write(repo / "CLAUDE.md", "one\n")
        self.session(repo)
        self.digest()
        secret = "sk-ant-api03-" + "x" * 40
        md.write_text(f"one\nThe staging key is {secret}\n")
        self.digest()
        stored = json.dumps(self.rows("SELECT * FROM setup_change")) + json.dumps(self.rows("SELECT * FROM setup_state"))
        self.assertEqual(len(self.changes()), 1)
        self.assertNotIn(secret, stored)

    def test_a_repository_seen_for_the_first_time_is_a_baseline(self):
        self.session(self.repo("api"))
        self.digest()
        web = self.repo("web")
        self.write(web / "CLAUDE.md", "Use pnpm.\n")
        self.session(web)
        self.digest()
        self.assertEqual(self.changes(), [])


if __name__ == "__main__":
    unittest.main()
