"""#19 trial mode: a drafted CLAUDE.md line tried for 2 weeks, added at session start and left out of 1 session in 5
at random; Keep writes it through Apply, Drop leaves nothing behind. No test starts the real `claude`."""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tests.test_lab import LINE, LabTestCase, tree_hash
from tests.test_lab_queue import load_hook

import hook_io
import trials

HOOK = Path(__file__).resolve().parent.parent / "hooks" / "offer.py"
CARD = Path(__file__).resolve().parent.parent / "lib" / "card.py"


class TrialTestCase(LabTestCase):
    def ready(self) -> str:
        """A qualifying opportunity in the api repository with a ready CLAUDE.md line drafted. Returns its key."""
        key = self.qualifying()
        self.limit(5)
        self.draft()
        return key

    def apply(self, key: str, action: str) -> str:
        return self.mcp().tool_apply({"ref": key, "action": action})

    def start(self, hook: dict) -> dict | None:
        payload = {"hook_event_name": "SessionStart", "source": "startup", "cwd": str(self.api), **hook}
        return load_hook("offer").main(payload)

    def context(self, sid: str, **kw) -> str:
        out = self.start({"session_id": sid, **kw}) or {}
        return (out.get("hookSpecificOutput") or {}).get("additionalContext") or ""


class StartTest(TrialTestCase):
    def test_try_for_2_weeks_writes_no_file_and_records_an_active_trial(self):
        key = self.ready()
        before = tree_hash(self.api, self.home)
        shown = self.apply(key, "show")
        self.assertIn("trial", shown)  # the card offers the second action
        said = self.apply(key, "trial")
        self.assertIn("2 weeks", said)
        self.assertEqual(tree_hash(self.api, self.home), before)
        [t] = self.rows("SELECT * FROM trial")
        self.assertEqual((t["opportunity_key"], t["status"], t["text"]), (key, "active", LINE))
        self.assertEqual(Path(t["repo"]).resolve(), self.api.resolve())
        self.assertEqual(self.rows("SELECT decision FROM decision"), [])
        self.assertEqual(self.rows("SELECT answer FROM offer WHERE answer IS NOT NULL")[0]["answer"], "trial")
        self.assertEqual(self.verify().returncode, 0, self.verify().stdout)

    def test_only_one_trial_at_a_time_per_repository(self):
        key = self.ready()
        self.apply(key, "trial")
        other = dict(self.rows("SELECT * FROM fix_draft")[0])
        conn = self.conn()
        conn.execute("INSERT INTO fix_draft (opportunity_key, version, ts, status, fix, target, diff, conflicts, "
                     "opportunity) VALUES (?, 1, ?, 'ready', ?, ?, ?, '[]', ?)",
                     ("claude_md:other:1234abcd", other["ts"], other["fix"], other["target"], other["diff"],
                      other["opportunity"]))
        conn.commit()
        said = self.apply("claude_md:other:1234abcd", "trial")
        self.assertIn("already", said)
        self.assertEqual(len(self.rows("SELECT * FROM trial")), 1)

    def test_a_fix_over_5_lines_or_600_characters_cannot_be_tried(self):
        for text in ("\n".join(f"line {i}" for i in range(6)), "x" * 601):
            with self.subTest(text=text[:20]):
                self.assertIsNotNone(trials.over_cap(text))
        self.assertIsNone(trials.over_cap(LINE))

    def test_only_claude_md_style_text_fixes_can_be_tried(self):
        key = self.ready()
        conn = self.conn()
        fix = json.loads(self.rows("SELECT fix FROM fix_draft")[0]["fix"])
        conn.execute("UPDATE fix_draft SET fix = ?", (json.dumps({**fix, "fix_type": "script"}),))
        conn.commit()
        said = self.apply(key, "trial")
        self.assertIn("Not started", said)
        self.assertEqual(self.rows("SELECT * FROM trial"), [])


class SessionStartTest(TrialTestCase):
    def test_the_fix_is_added_in_about_4_of_5_sessions_and_each_assignment_is_recorded(self):
        key = self.ready()
        self.apply(key, "trial")
        [t] = self.rows("SELECT id FROM trial")
        sids = [f"session-{i:03d}" for i in range(200)]
        got = {sid: LINE in self.context(sid) for sid in sids}
        left = sum(1 for v in got.values() if not v)
        self.assertTrue(20 <= left <= 60, left)  # about 1 in 5 of 200
        for sid in sids[:20]:  # stable: the same session gets the same answer again (resume, compaction)
            self.assertEqual(LINE in self.context(sid, source="resume"), got[sid])
            self.assertEqual(got[sid], not hook_io.held_back(sid, "trial", t["id"], trials.LEAVE_OUT))
        pending = hook_io.pending_records(self.data, trials.TABLE)
        self.assertEqual(len(pending), 200)  # once per session
        self.digest()
        rows = {r["session_id"]: r["included"] for r in self.rows("SELECT * FROM trial_assignment")}
        self.assertEqual(rows, {sid: int(v) for sid, v in got.items()})

    def test_with_a_fix_offered_too_the_whole_context_keeps_rule_5_and_the_trial_text_stays_whole(self):
        key = self.ready()
        long = "\n".join(["Before a release, run the build, then bump the patch version, then publish the package."] * 3
                         + ["Never publish from a branch other than main; ask the user first if you are elsewhere."])
        self.assertIsNone(trials.over_cap(long))
        conn = self.conn()
        fix = json.loads(self.rows("SELECT fix FROM fix_draft")[0]["fix"])
        conn.execute("UPDATE fix_draft SET fix = ?", (json.dumps({**fix, "text": long}),))
        conn.commit()
        self.assertIn("2 weeks", self.apply(key, "trial"))
        # a second qualifying opportunity, so the session start also offers a fix
        other = "script:same_commands:feedbeef"
        for table in ("opportunity", "fix_forecast"):
            row = self.rows(f"SELECT * FROM {table} WHERE opportunity_key = ?", key)[0]
            conn.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                         tuple(dict(row, opportunity_key=other).values()))
        conn.commit()
        (self.data / ".checked").touch()
        t = self.rows("SELECT id FROM trial")[0]
        sid = next(s for s in (f"both-{i}" for i in range(50)) if not trials.left_out(t["id"], s))
        out = self.start({"session_id": sid})
        self.assertIn("fix found", out["systemMessage"])  # the offer is shown to you
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn(long, ctx)                          # the trial you chose comes first, whole
        self.assertLessEqual(len(ctx.splitlines()), 5, ctx)
        self.assertLessEqual(len(ctx), 600, ctx)

    def test_a_trial_text_at_the_cap_still_fits_with_its_preamble(self):
        key = self.ready()
        room = trials.room()
        text = "\n".join(["y" * 40] * 4 + ["z" * (room - 4 * 41)])
        self.assertEqual(len(text), room)
        self.assertIsNone(trials.over_cap(text))
        self.assertIsNotNone(trials.over_cap(text + "z"))
        conn = self.conn()
        fix = json.loads(self.rows("SELECT fix FROM fix_draft")[0]["fix"])
        conn.execute("UPDATE fix_draft SET fix = ?", (json.dumps({**fix, "text": text}),))
        conn.commit()
        self.apply(key, "trial")
        t = self.rows("SELECT id FROM trial")[0]
        sid = next(s for s in (f"cap-{i}" for i in range(50)) if not trials.left_out(t["id"], s))
        ctx = self.context(sid)
        self.assertIn(text, ctx)
        self.assertLessEqual(len(ctx.splitlines()), 5)
        self.assertLessEqual(len(ctx), 600)

    def test_sessions_outside_its_repository_get_nothing(self):
        key = self.ready()
        self.apply(key, "trial")
        other = self.repo("web")
        for i in range(10):
            self.assertNotIn(LINE, self.context(f"w{i}", cwd=str(other)))
        self.assertEqual(hook_io.pending_records(self.data, trials.TABLE), [])


class KeepAndDropTest(TrialTestCase):
    def test_keep_writes_the_fix_through_apply(self):
        key = self.ready()
        self.apply(key, "trial")
        said = self.apply(key, "keep")
        self.assertIn("applied", said)
        self.assertIn(LINE, (self.api / "CLAUDE.md").read_text())
        self.assertEqual(self.rows("SELECT decision FROM decision")[0]["decision"], "applied")
        self.assertEqual(self.rows("SELECT status FROM trial")[0]["status"], "kept")
        self.assertNotIn(LINE, self.context("after-keep"))  # the file has it now; the hook adds nothing

    def test_drop_leaves_nothing_behind(self):
        key = self.ready()
        before = tree_hash(self.api, self.home)
        self.apply(key, "trial")
        said = self.apply(key, "drop")
        self.assertIn("dropped", said.lower())
        self.assertEqual(tree_hash(self.api, self.home), before)
        self.assertFalse((self.data / "undo").exists())
        self.assertEqual(self.rows("SELECT status FROM trial")[0]["status"], "dropped")
        for i in range(10):
            self.assertNotIn(LINE, self.context(f"after-drop-{i}"))

    def test_the_developer_can_end_a_trial_at_any_time_from_the_band(self):
        key = self.ready()
        self.apply(key, "trial")
        out = subprocess.run([sys.executable, str(CARD), "--act", "drop", "--key", key, "--data", str(self.data)],
                             capture_output=True, text=True, timeout=20)
        self.assertTrue(json.loads(out.stdout)["ok"], out.stdout)
        self.assertEqual(self.rows("SELECT status FROM trial")[0]["status"], "dropped")


class ResultTest(TrialTestCase):
    def sessions(self, n: int, included: bool, t: dict, step_ins: int, start: datetime) -> None:
        """n sessions in the api repository after the trial started, each recorded as included or left out, each run
        with `step_ins` commands typed by hand (! mode stands in: own_commands are step-ins)."""
        for i in range(n):
            sid = f"{'in' if included else 'out'}-{i:02d}-{t['id']}"
            ts = (start + timedelta(hours=i + (100 if included else 0))).strftime("%Y-%m-%dT%H:%M:%SZ")
            calls = [("Bash", "npm run build", None)] + [("Bash", "npm test", "Error: boom")] * step_ins
            self.session_of_runs(self.api, [("release the package now please again", calls)], ts=ts, sid=sid)
            hook_io.append_pending(self.data, trials.TABLE, {"trial_id": t["id"], "session_id": sid,
                                                              "included": int(included), "ts": ts})

    def test_the_result_uses_only_the_random_assignments(self):
        key = self.ready()
        self.apply(key, "trial")
        t = self.rows("SELECT * FROM trial")[0]
        start = datetime.fromisoformat(t["started"]) - timedelta(days=0)
        # sessions before the trial (not assigned) were worse; they must not count
        self.sessions(8, True, t, 0, start)
        self.sessions(6, False, t, 3, start)
        self.digest()
        t = self.rows("SELECT * FROM trial")[0]
        res = json.loads(t["result"])
        self.assertEqual((res["sessions_with"], res["sessions_without"]), (8, 6))
        self.assertEqual((res["runs_with"], res["runs_without"]), (8, 6))
        self.assertEqual(t["verdict"], "Helps")

    def test_the_result_names_step_ins_then_cost_at_api_prices_then_claudes_time(self):
        res = {"sessions_with": 8, "sessions_without": 6, "runs_with": 8, "runs_without": 6, "decided_by": "own_commands",
               "primary": ["own_commands", "time"],
               "measures": {"own_commands": {"with": 0.0, "without": 3.0}, "step_ins": {"with": 0.5, "without": 3.0},
                            "dollars": {"with": 0.12, "without": 0.4}, "time": {"with": 60.0, "without": 240.0},
                            "cost": {"with": 1000.0, "without": 4000.0}}}
        text = trials.result_text({"verdict": "Helps", "result": json.dumps(res)})
        for label in ("active seconds", "Cost at API prices:", "Commands you ran yourself"):
            self.assertNotIn(label, text)
        self.assertIn("0.5 step-ins a run with it, 3 without", text)
        self.assertIn("$0.12 at API prices with it, $0.40 without", text)
        self.assertIn("1 min of Claude's time with it, 4 min without", text)
        self.assertLess(text.index("step-in"), text.index("$"))
        self.assertLess(text.index("$"), text.index("Claude's time"))
        tokens = trials.result_text({"verdict": "Helps", "result": json.dumps(res)}, cost_unit="tokens")
        self.assertIn("1k tokens with it, 4k without", tokens)

    def test_the_trial_measures_step_ins_dollars_and_claudes_time(self):
        key = self.ready()
        self.apply(key, "trial")
        t = self.rows("SELECT * FROM trial")[0]
        start = datetime.fromisoformat(t["started"])
        self.sessions(6, True, t, 0, start)
        self.sessions(6, False, t, 2, start)
        self.digest()
        res = json.loads(self.rows("SELECT result FROM trial")[0]["result"])
        self.assertTrue({"step_ins", "time", "dollars"} <= set(res["measures"]), res["measures"].keys())

    def test_the_result_card_comes_after_2_weeks_or_sooner_once_clear(self):
        key = self.ready()
        self.apply(key, "trial")
        t = self.rows("SELECT * FROM trial")[0]
        now = datetime.now(timezone.utc)
        self.assertFalse(trials.due(t, now))
        self.assertTrue(trials.due(t, now + timedelta(days=15)))
        self.assertTrue(trials.due(dict(t, verdict="Helps"), now))
        self.assertFalse(trials.due(dict(t, verdict="Measuring"), now))


class CardTest(TrialTestCase):
    def offer(self, sid: str = "s-offer"):
        (self.data / ".checked").touch()
        return load_hook("offer").check({"hook_event_name": "SessionStart", "source": "startup", "session_id": sid,
                                         "cwd": str(self.api)}, self.data)

    def band(self, sid: str) -> dict:
        import os
        out = subprocess.run([sys.executable, str(CARD), "--json", "--data", str(self.data)], capture_output=True,
                             text=True, timeout=20, env={**os.environ, "CLAUDE_CODE_SESSION_ID": sid})
        return json.loads(out.stdout)

    def test_the_offer_names_try_for_2_weeks_as_a_second_action(self):
        key = self.ready()
        line, card = self.offer()
        self.assertIn(f"/parkho:apply {key.rsplit(':', 1)[-1][:4]}", card)
        self.assertIn("trial", card)
        self.assertTrue(self.band("s-offer")["card"]["trial"])

    def test_a_fix_on_trial_is_not_offered_meanwhile(self):
        key = self.ready()
        self.apply(key, "trial")
        conn = self.conn()
        conn.execute("UPDATE offer SET ts = '2020-01-01T00:00:00+00:00'")  # shown long ago
        conn.commit()
        self.assertIsNone(self.offer())

    def test_once_due_the_result_card_has_keep_and_drop(self):
        key = self.ready()
        self.apply(key, "trial")
        conn = self.conn()
        conn.execute("UPDATE trial SET ends = '2020-01-01T00:00:00+00:00', verdict = 'Helps', result = ?",
                     (json.dumps({"sessions_with": 8, "sessions_without": 2, "runs_with": 9, "runs_without": 3}),))
        conn.execute("UPDATE offer SET ts = '2020-01-01T00:00:00+00:00'")
        conn.commit()
        line, card = self.offer("s-result")
        self.assertEqual(line, f"Parkho · trial result for api · /parkho:apply {key.rsplit(':', 1)[-1][:4]}")
        self.assertIn("keep", card)
        self.assertIn(LINE, card)
        shown = self.band("s-result")["card"]
        self.assertEqual((shown["kind"], shown["key"], shown["verdict"]), ("trial", key, "Helps"))
        self.assertIn("helped", shown["title"])
