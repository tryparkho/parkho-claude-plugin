"""#17: runs like a change you made by hand, one kind of change at a time."""
from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone

from tests.helpers import LIB  # noqa: F401  (puts lib/ on the path)

import inferred

T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)


def call(tool: str, command_class: str | None = None, paths=(), hosts=(), subagent_type=None) -> dict:
    return {"kind": "tool_call", "tool": tool, "command_class": command_class, "paths": json.dumps(list(paths)),
            "hosts": json.dumps(list(hosts)) if hosts else None, "subagent_type": subagent_type, "status": "ok"}


def run(key: str, days: float = 1, **kw) -> dict:
    r = {"run_key": key, "_t": T0 + timedelta(days=days), "entry_skill": None, "skills": "[]", "fingerprint": None,
         "workflow_key": None, "repo": "/r/api"}
    r.update(kw)
    return r


def change(kind: str, name: str, **detail) -> dict:
    return {"kind": kind, "name": name, "scope": "repo api", "detail": json.dumps(detail)}


class InferredTest(unittest.TestCase):
    def like(self, c: dict, r: dict, es: list[dict], ordered=None) -> bool:
        ctx = inferred.infer(c, ordered or [r], {r["run_key"]: es}, T0)
        self.assertIsNotNone(ctx, c)
        return inferred.matches(r, es, ctx)

    def test_a_claude_md_line_matches_the_commands_paths_and_tools_it_names(self):
        c = change("claude_md_line", "CLAUDE.md:abc", text="Run `npm test` after editing src/api/routes.ts")
        self.assertTrue(self.like(c, run("a"), [call("Bash", "npm test")]))
        self.assertTrue(self.like(c, run("b"), [call("Edit", paths=["src/api/routes.ts"])]))
        self.assertFalse(self.like(c, run("c"), [call("Bash", "cargo build"), call("Read", paths=["README.md"])]))
        tool = change("claude_md_line", "CLAUDE.md:def", text="Never use WebSearch for internal docs.")
        self.assertTrue(self.like(tool, run("d"), [call("WebSearch")]))

    def test_a_claude_md_line_that_names_nothing_stays_broad(self):
        c = change("claude_md_line", "CLAUDE.md:abc", text="Be brief and kind.")
        self.assertIsNone(inferred.infer(c, [], {}, T0))

    def test_a_skill_matches_runs_that_used_it_and_earlier_runs_with_the_same_request(self):
        from extract import fingerprint as minhash
        fp = minhash("release the macos app to the store please")
        used = run("u", entry_skill="release", fingerprint=fp)
        earlier = run("e", days=-3, fingerprint=fp)
        other = run("o", days=-3, fingerprint=minhash("fix the flaky login test in the api"))
        ctx = inferred.infer(change("skill", "release"), [used, earlier, other], {}, T0)
        self.assertTrue(inferred.matches(used, [], ctx))
        self.assertTrue(inferred.matches(earlier, [], ctx))
        self.assertFalse(inferred.matches(other, [], ctx))

    def test_a_permission_rule_matches_runs_that_made_that_kind_of_call(self):
        c = change("permission", "allow Bash(npm test:*)")
        self.assertTrue(self.like(c, run("a"), [call("Bash", "npm test")]))
        self.assertFalse(self.like(c, run("b"), [call("Bash", "npm publish")]))
        web = change("permission", "allow WebFetch(domain:docs.stripe.com)")
        self.assertTrue(self.like(web, run("c"), [call("WebFetch", hosts=["docs.stripe.com"])]))
        self.assertFalse(self.like(web, run("d"), [call("WebFetch", hosts=["example.com"])]))
        self.assertTrue(self.like(change("permission", "allow Edit"), run("e"), [call("Edit", paths=["x.py"])]))

    def test_a_hook_matches_runs_that_used_the_tools_its_matcher_names(self):
        c = change("hook", "PostToolUse 1a2b", matcher="Edit|Write")
        self.assertTrue(self.like(c, run("a"), [call("Write", paths=["x.py"])]))
        self.assertFalse(self.like(c, run("b"), [call("Bash", "ls")]))
        self.assertIsNone(inferred.infer(change("hook", "SessionStart 1a2b", matcher=""), [], {}, T0))
        self.assertIsNone(inferred.infer(change("hook", "PreToolUse 1a2b", matcher="*"), [], {}, T0))

    def test_an_mcp_server_matches_runs_that_used_it_or_reached_its_service_by_hand(self):
        c = change("mcp_server", "github")
        self.assertTrue(self.like(c, run("a"), [call("mcp__github__create_issue")]))
        self.assertTrue(self.like(c, run("b"), [call("Bash", "curl", hosts=["api.github.com"])]))
        self.assertFalse(self.like(c, run("c"), [call("Bash", "curl", hosts=["api.notion.com"])]))

    def test_a_subagent_matches_runs_that_handed_work_to_it(self):
        c = change("agent", "reviewer")
        self.assertTrue(self.like(c, run("a"), [call("Agent", subagent_type="reviewer")]))
        self.assertFalse(self.like(c, run("b"), [call("Agent", subagent_type="explorer")]))

    def test_a_model_or_version_matches_the_workflows_seen_before_and_after(self):
        before = run("b", days=-2, workflow_key="w1")
        after = run("a", days=2, workflow_key="w1")
        only_after = run("x", days=2, workflow_key="w2")
        ctx = inferred.infer(change("model", "claude-opus-6"), [before, after, only_after], {}, T0)
        self.assertTrue(inferred.matches(after, [], ctx))
        self.assertFalse(inferred.matches(only_after, [], ctx))
        self.assertIsNone(inferred.infer(change("claude_code_version", "2.2"), [only_after], {}, T0))

    def test_a_hand_edit_that_names_an_open_opportunitys_subject_is_scored_as_its_fix(self):
        from setup_changes import FIX_KINDS
        c = change("claude_md_line", "CLAUDE.md:abc", text="Start Postgres with `make db` before `npm test`.")
        ctx = inferred.infer(c, [], {}, T0)
        opp = {"opportunity_key": "claude_md:recurring_error:1", "fix_type": "claude_md", "repo": "/r/api",
               "subject": "error: connect econnrefused", "_names": ["npm test"]}
        unrelated = dict(opp, opportunity_key="k2", _names=["cargo build"])
        self.assertIs(inferred.opportunity_for(c, ctx, [unrelated, opp], FIX_KINDS), opp)
        self.assertIsNone(inferred.opportunity_for(c, ctx, [unrelated], FIX_KINDS))
        hook_opp = dict(opp, fix_type="hook")  # a CLAUDE.md line is not a hook fix
        self.assertIsNone(inferred.opportunity_for(c, ctx, [hook_opp], FIX_KINDS))


if __name__ == "__main__":
    unittest.main()
