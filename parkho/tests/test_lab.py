"""#15: fixes drafted in the background (lib/lab.py), with a fake `claude` only."""
from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tests.helpers import StoreTestCase

import lab
import replay

FAKE = r'''#!/usr/bin/env python3
import json, os, sys
out = os.environ["FAKE_CLAUDE_OUT"]
with open(out + ".calls", "a") as fh:
    fh.write(json.dumps({"argv": sys.argv[1:], "replay": os.environ.get("PARKHO_REPLAY"), "cwd": os.getcwd()}) + "\n")
print(open(out).read())
'''
LINE = "Before a release, run `npm run build && npm version patch && npm publish` with `make release`."


def tree_hash(*roots: Path) -> str:
    """Every file under these folders, its path and content, except Parkho's own store."""
    h = hashlib.sha1()
    for root in roots:
        for p in sorted(root.rglob("*")):
            if p.is_file() and ".git" not in p.parts:
                h.update(str(p).encode())
                h.update(p.read_bytes())
    return h.hexdigest()


class LabTestCase(StoreTestCase):
    def setUp(self) -> None:
        super().setUp()
        os.environ["PSL_LAB_NO_SPAWN"] = "1"
        self.addCleanup(os.environ.pop, "PSL_LAB_NO_SPAWN", None)
        self.api = self.repo("api")
        fake = self.tmp / "bin" / "claude"
        self.write(fake, FAKE)
        fake.chmod(0o755)
        os.environ["PSL_CLAUDE_BIN"] = str(fake)
        self.out = self.tmp / "claude-out.json"
        os.environ["FAKE_CLAUDE_OUT"] = str(self.out)
        self.addCleanup(os.environ.pop, "FAKE_CLAUDE_OUT", None)
        self.answer({"fix_type": "claude_md", "target": "CLAUDE.md", "text": LINE, "reason": "the same steps each release"})

    def answer(self, fix: dict | None, subtype: str = "success", cost: float = 0.04) -> None:
        self.out.write_text(json.dumps({"type": "result", "subtype": subtype, "is_error": subtype != "success",
                                        "total_cost_usd": cost, "structured_output": fix, "result": ""}))

    def calls(self) -> list[dict]:
        p = Path(str(self.out) + ".calls")
        return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []

    def qualifying(self) -> str:
        today = datetime.now(timezone.utc)
        for d in (4, 3, 2, 1):
            day = (today - timedelta(days=d)).strftime("%Y-%m-%dT10:00:00Z")
            self.session_of_runs(self.api, [(f"release the package now please {d}", [
                ("Bash", "npm run build", None), ("Bash", "npm version patch", None), ("Bash", "npm publish", None)])],
                ts=day)
        self.digest()
        rows = self.rows("SELECT opportunity_key FROM opportunity WHERE qualifies = 1")
        self.assertEqual(len(rows), 1, rows)
        return rows[0]["opportunity_key"]

    def limit(self, n: int | None) -> None:
        """The background limit (#16): drafting is background work, so it needs background_tests_per_week."""
        if n is not None:
            self.mcp().tool_settings({"background_tests_per_week": n})

    def draft(self) -> dict:
        jid = lab.after_digest(self.data)
        self.assertIsNotNone(jid)
        lab.run_job(self.data, jid)
        return self.rows("SELECT * FROM fix_draft")[0]


class DraftTest(LabTestCase):
    def test_a_new_qualifying_opportunity_has_a_stored_draft_after_the_next_digest_and_no_file_was_written(self):
        key = self.qualifying()
        self.limit(5)
        before = tree_hash(self.api, self.home)
        d = self.draft()
        self.assertEqual(tree_hash(self.api, self.home), before)
        self.assertFalse((self.api / "CLAUDE.md").exists())
        self.assertEqual((d["opportunity_key"], d["version"], d["status"]), (key, 1, "ready"))
        self.assertEqual(json.loads(d["fix"])["text"], LINE)
        self.assertEqual(d["target"], str(self.api / "CLAUDE.md"))
        self.assertIn("+" + LINE, d["diff"])
        self.assertEqual(d["cost_usd"], 0.04)
        self.assertEqual(json.loads(d["opportunity"])["signal"], "same_commands")
        job = self.rows("SELECT * FROM job")[0]
        self.assertEqual((job["kind"], job["status"], job["sessions"], job["cost_usd"]), ("draft", "done", 1, 0.04))
        self.assertEqual(replay.used_this_week(self.conn()), 1)  # one session from the weekly limit
        self.assertEqual(self.verify().returncode, 0, self.verify().stdout)

    def test_drafting_runs_with_nothing_that_can_change_anything(self):
        key = self.qualifying()
        self.limit(5)
        self.draft()
        [call] = self.calls()
        argv = call["argv"]
        self.assertEqual(argv[argv.index("--tools") + 1], "")
        for flag in ("--strict-mcp-config", "--no-session-persistence", "--json-schema", "--max-budget-usd",
                     "--max-turns"):
            self.assertIn(flag, argv)
        self.assertEqual(call["replay"], "1")
        self.assertEqual(argv[-2], "--")
        self.assertIn(key, argv[-1])                   # the brief is in the prompt
        self.assertIn("LEARN FROM", argv[-1])
        self.assertNotEqual(Path(call["cwd"]).resolve(), self.api.resolve())

    def test_the_draft_prompt_is_the_apply_fix_skills_own_steps_draft_only(self):
        self.qualifying()
        self.limit(5)
        self.draft()
        prompt = self.calls()[0]["argv"][-1]
        skill = (Path(lab.__file__).resolve().parent.parent / "skills" / "apply-fix" / "SKILL.md").read_text()
        for step in ("4. **Choose**", "5. **Draft**"):  # the skill's own words, so the two cannot drift
            start = skill.index(step)
            self.assertIn(skill[start:skill.index("\n", start)], prompt)
        self.assertIn("Secrets stay out of every file you write", prompt)  # its guardrails too
        types = (Path(lab.__file__).resolve().parent.parent / "skills" / "apply-fix" / "fix-types.md").read_text()
        self.assertIn(types.strip().splitlines()[-1], prompt)
        self.assertIn("Draft only", prompt)
        self.assertIn("write nothing", prompt)

    def test_with_no_background_limit_drafting_does_not_run(self):
        self.qualifying()
        self.mcp().tool_settings({"weekly_test_sessions": 20})  # tests you start are not consent to background work
        self.assertIsNone(lab.after_digest(self.data))
        self.assertEqual(self.rows("SELECT * FROM job"), [])
        self.assertEqual(self.calls(), [])

    def test_with_the_weekly_limit_used_up_drafting_does_not_run(self):
        self.qualifying()
        self.limit(1)
        self.draft()
        self.conn().execute("DELETE FROM fix_draft")
        self.assertIsNone(lab.after_digest(self.data))

    def test_an_opportunity_is_drafted_once(self):
        self.qualifying()
        self.limit(5)
        self.draft()
        self.assertIsNone(lab.after_digest(self.data))

    def test_a_line_already_in_claude_md_is_a_duplicate(self):
        self.write(self.api / "CLAUDE.md", "# api\n" + LINE + "\n")
        self.qualifying()
        self.limit(5)
        d = self.draft()
        self.assertEqual(d["status"], "duplicate")
        self.assertIsNone(d["diff"])

    def test_a_conflicting_line_is_kept_and_marked(self):
        self.write(self.api / "CLAUDE.md", "# api\nNever run `npm publish` yourself; ask me.\n")
        self.qualifying()
        self.limit(5)
        d = self.draft()
        self.assertEqual(d["status"], "ready")
        conflicts = json.loads(d["conflicts"])
        self.assertEqual(len(conflicts), 1)
        self.assertIn("Never run `npm publish` yourself", conflicts[0])

    # ------------------------------------------------------------ the rest of your setup, not only the target file (P2)

    def test_a_line_already_in_your_global_claude_md_is_a_duplicate(self):
        self.write(self.home / ".claude" / "CLAUDE.md", "# me\n" + LINE + "\n")
        self.qualifying()
        self.limit(5)
        d = self.draft()
        self.assertEqual(d["status"], "duplicate", d["note"])
        self.assertIn(".claude/CLAUDE.md", d["note"])
        self.assertIsNone(d["diff"])

    def test_a_line_elsewhere_that_names_the_same_command_is_a_conflict(self):
        self.write(self.home / ".claude" / "CLAUDE.md", "# me\nNever run `npm publish` yourself; ask me.\n")
        self.qualifying()
        self.limit(5)
        d = self.draft()
        self.assertEqual(d["status"], "ready")
        self.assertTrue(any("Never run `npm publish` yourself" in c for c in json.loads(d["conflicts"])), d["conflicts"])

    def test_a_permission_rule_that_denies_a_command_the_line_names_is_a_conflict(self):
        self.write_json(self.api / ".claude" / "settings.json", {"permissions": {"deny": ["Bash(npm publish:*)"]}})
        self.qualifying()
        self.limit(5)
        d = self.draft()
        self.assertEqual(d["status"], "ready")
        conflicts = json.loads(d["conflicts"])
        self.assertTrue(any("Bash(npm publish:*)" in c and "denies" in c for c in conflicts), conflicts)

    def test_a_skill_of_the_same_name_elsewhere_is_a_conflict(self):
        self.write(self.home / ".claude" / "skills" / "release" / "SKILL.md",
                   "---\nname: release\ndescription: Release the package.\n---\nRun make release.\n")
        self.qualifying()
        self.limit(5)
        self.answer({"fix_type": "skill", "target": ".claude/skills/release/SKILL.md",
                     "text": "---\nname: release\ndescription: Release it.\n---\nSteps.\n", "reason": "x"})
        d = self.draft()
        self.assertEqual(d["status"], "ready")
        conflicts = json.loads(d["conflicts"])
        self.assertTrue(any("skill named release already exists" in c for c in conflicts), conflicts)

    def test_a_settings_file_or_a_path_outside_the_repository_is_refused(self):
        self.qualifying()
        self.limit(5)
        self.answer({"fix_type": "claude_md", "target": ".claude/settings.json", "text": "{}", "reason": "x"})
        self.assertEqual(self.draft()["status"], "refused")
        self.conn().execute("DELETE FROM fix_draft")
        self.conn().execute("DELETE FROM job")
        self.answer({"fix_type": "script", "target": "../../elsewhere.sh", "text": "echo", "reason": "x"})
        self.assertEqual(self.draft()["status"], "refused")

    def test_a_run_stopped_by_its_budget_is_an_error_and_writes_no_draft(self):
        self.qualifying()
        self.limit(5)
        self.answer(None, subtype="error_max_budget_usd", cost=0.51)
        jid = lab.after_digest(self.data)
        lab.run_job(self.data, jid)
        job = self.rows("SELECT * FROM job")[0]
        self.assertEqual((job["status"], job["cost_usd"]), ("error", 0.51))
        self.assertIn("error_max_budget_usd", job["details"])
        self.assertEqual(self.rows("SELECT * FROM fix_draft"), [])

    def test_the_draft_lands_in_the_forecast_as_its_own_cost(self):
        key = self.qualifying()
        self.limit(5)
        self.assertEqual(self.rows("SELECT own_tokens_month FROM fix_forecast")[0]["own_tokens_month"], 0)
        self.draft()
        f = self.rows("SELECT * FROM fix_forecast WHERE opportunity_key = ?", key)[0]
        self.assertGreater(f["own_tokens_month"], 0)


class SpawnTest(LabTestCase):
    def test_the_worker_runs_detached_and_stores_the_draft(self):
        self.qualifying()
        self.limit(5)
        self.assertIsNotNone(lab.after_digest(self.data))  # queued only
        self.assertEqual(self.rows("SELECT status FROM job")[0]["status"], "queued")
        os.environ.pop("PSL_LAB_NO_SPAWN")
        os.environ["PSL_LAB_IDLE_S"] = "0"  # the transcripts were just written: count them as old
        self.addCleanup(os.environ.pop, "PSL_LAB_IDLE_S", None)
        import hook_io  # what the SessionEnd hook calls (hooks/lab_start.py)
        self.assertTrue(hook_io.start_worker(self.data))
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and not self.rows("SELECT 1 FROM job WHERE status IN ('done', 'error')"):
            time.sleep(0.2)
        self.assertEqual(self.rows("SELECT status FROM job")[0]["status"], "done",
                         (self.data / "lab" / "lab.log").read_text())
        self.assertEqual(self.rows("SELECT status FROM fix_draft")[0]["status"], "ready")


if __name__ == "__main__":
    import unittest
    unittest.main()
