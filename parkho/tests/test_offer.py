"""#15: one offer at session start (hooks/offer.py), and nudge.py leaving session start to it."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

from tests.helpers import LIB
from tests.test_lab import LabTestCase

import hook_io

HOOK = LIB.parent / "hooks" / "offer.py"
NUDGE = LIB.parent / "hooks" / "nudge.py"


class OfferTest(LabTestCase):
    def setUp(self) -> None:
        super().setUp()
        os.environ["PSL_HOOK_NO_SPAWN"] = "1"
        self.addCleanup(os.environ.pop, "PSL_HOOK_NO_SPAWN", None)
        self.key = self.qualifying()
        (self.data / ".checked").touch()

    def start(self, source: str = "startup", sid: str = "new-session", hook=HOOK) -> dict | None:
        payload = {"session_id": sid, "cwd": str(self.api), "hook_event_name": "SessionStart", "source": source,
                   "transcript_path": ""}
        p = subprocess.run([sys.executable, str(hook)], input=json.dumps(payload), env=dict(os.environ),
                           capture_output=True, text=True, timeout=10)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout) if p.stdout.strip() else None

    def age_pending(self, days: float) -> None:
        """Moves every offer shown so far `days` back in time."""
        path = hook_io.pending_path(self.data, "offer")
        recs = hook_io.pending_records(self.data, "offer")
        for r in recs:
            r["ts"] = (datetime.fromisoformat(r["ts"]) - timedelta(days=days)).isoformat(timespec="seconds")
        path.write_text("".join(json.dumps(r) + "\n" for r in recs))

    def test_a_ready_draft_is_offered_at_startup_as_one_line_and_a_card_for_claude(self):
        self.limit(5)
        self.draft()
        out = self.start()
        line = out["systemMessage"]
        import offers
        # without the band: one short line, the one command that shows the rest
        self.assertEqual(line, f"Parkho · fix ready for api · /parkho:apply {offers.ref_of(self.conn(), self.key)}")
        self.assertLessEqual(len(line), 80)
        ctx = out["hookSpecificOutput"]
        self.assertEqual(ctx["hookEventName"], "SessionStart")
        card = ctx["additionalContext"]
        for words in ("Parkho · fix ready · api", "Happens", "costs you", "You'd gain", "Not tested yet",
                      "Apply with /parkho:apply "):
            self.assertIn(words, card)
        # #1 rule 5: whatever Parkho adds to Claude's context, at most 5 lines and 600 characters
        self.assertLessEqual(len(card.splitlines()), 5, card)
        self.assertLessEqual(len(card), 600, card)
        [rec] = hook_io.pending_records(self.data, "offer")
        self.assertEqual((rec["opportunity_key"], rec["surface"], rec["session_id"]),
                         (self.key, "session_start", "new-session"))

    def test_an_opportunity_with_no_draft_is_offered_to_draft_with_apply_fix(self):
        out = self.start()
        self.assertTrue(out["systemMessage"].startswith("Parkho · fix found for api · /parkho:apply "), out)
        self.assertIn("Write the fix with /parkho:apply-fix ", out["hookSpecificOutput"]["additionalContext"])

    def test_a_long_repository_name_is_cut_to_keep_the_line_short(self):
        import offers
        line = offers.short_line("fix found", "a-very-long-repository-name-" * 4, "/parkho:apply 3f2a")
        self.assertEqual(len(line), 80)
        self.assertTrue(line.endswith("… · /parkho:apply 3f2a"), line)

    def test_the_band_tiles_lead_with_step_ins_then_cost_then_claudes_time(self):
        import offers
        f = {"runs_month": 9, "step_ins_run": 2, "dollars_run": 0.4, "tokens_run": 1000, "seconds_run": 240,
             "step_ins_mid": 18, "dollars_mid": 3.6, "tokens_mid": 9000, "seconds_mid": 2160}
        happens, costs, gain = offers.boxes(f)
        self.assertEqual((happens["value"], happens["unit"], happens["more"]), ("9", "runs a month", ""))
        self.assertEqual((costs["value"], costs["unit"], costs["more"]),
                         ("2", "step-ins a run", "$0.40 at API prices · 4 min of Claude's time"))
        self.assertEqual((gain["value"], gain["unit"], gain["more"]),
                         ("~18", "fewer step-ins a month", "~$3.60 at API prices · ~36 min of Claude's time"))
        self.assertEqual(offers.badge(None), "Not tested yet")
        self.assertEqual(offers.badge({"cases": 3, "text": ""}), "Tested on 3 of your requests")
        self.assertEqual(offers.plain_title({"signal": "struggle",
                                             "summary": "A workflow that qualifies: 3 runs on 2 days, struggle in 2"}),
                         "Claude struggles with a workflow you repeat")

    def test_under_the_default_0_an_offer_with_no_draft_asks_about_background_work_once_overall(self):
        import offers
        question = "Allow Parkho to test fixes in the background, up to 10 sessions a week? It uses your plan."
        self.assertEqual(offers.background_limit(self.conn()), 0)  # the default: nothing is ever drafted
        (self.data / offers.BAND_MARK).touch()  # the band asks it, as its own card; the line never does
        out = self.start(sid="s1")
        self.assertNotIn("systemMessage", out)
        self.assertIn(question, out["hookSpecificOutput"]["additionalContext"])
        [asked] = hook_io.pending_records(self.data, "consent")
        self.assertEqual((asked["answer"], asked["surface"], asked["session_id"]), ("asked", "band", "s1"))
        self.assertIsNone(offers.consent_needed(self.conn(), self.data, self.key))  # asked: never again anywhere
        self.limit(5)  # later a draft exists: /parkho:apply does not ask again (one record across surfaces)
        self.draft()
        self.limit(0)
        self.assertNotIn("CONSENT:", self.mcp().tool_apply({"ref": self.key, "action": "show"}))
        self.age_pending(8)
        again = self.start(sid="s2")
        self.assertNotIn(question, (again or {}).get("systemMessage", ""))

    def test_only_at_startup(self):
        for source in ("resume", "compact", "clear"):
            self.assertIsNone(self.start(source))

    def test_never_the_same_one_twice_in_7_days_and_one_a_day(self):
        self.assertIsNotNone(self.start())
        self.assertIsNone(self.start(sid="second"))       # one a day
        self.age_pending(3)
        self.assertIsNone(self.start(sid="third"))        # the same one, 3 days later
        self.age_pending(5)
        self.assertIsNotNone(self.start(sid="fourth"))    # 8 days later

    def test_never_a_decided_or_snoozed_one(self):
        self.mcp().tool_decide({"ref": self.key, "decision": "dismissed"})
        self.assertIsNone(self.start())
        self.conn().execute("DELETE FROM decision")
        self.limit(5)
        self.draft()
        self.mcp().TOOLS["apply"][2]({"ref": self.key, "action": "not_now"})
        self.conn().execute("UPDATE offer SET ts = '2026-01-01T00:00:00+00:00'")  # shown long ago, still snoozed
        self.conn().execute("UPDATE offer SET snooze_until = ?",
                            ((datetime.now(timezone.utc) + timedelta(days=2)).isoformat(),))
        self.assertIsNone(self.start())

    def test_a_line_from_the_end_of_a_task_today_counts_as_todays_offer(self):
        hook_io.append_pending(self.data, "nudge", {"opportunity_key": "other", "ts":
                                                    datetime.now(timezone.utc).isoformat(timespec="seconds")})
        self.assertIsNone(self.start())

    def test_silent_before_the_first_list_with_help_off_in_a_replay_or_on_bad_input(self):
        (self.data / ".checked").unlink()
        self.assertIsNone(self.start())
        (self.data / ".checked").touch()
        self.mcp().tool_settings({"proactive_help": "off"})
        self.assertIsNone(self.start())
        self.mcp().tool_settings({"proactive_help": "on"})
        os.environ["PARKHO_REPLAY"] = "1"
        try:
            self.assertIsNone(self.start())
        finally:
            os.environ.pop("PARKHO_REPLAY")
        p = subprocess.run([sys.executable, str(HOOK)], input="not json", capture_output=True, text=True, timeout=10)
        self.assertEqual((p.returncode, p.stdout), (0, ""))

    def test_the_digest_moves_offers_into_the_table(self):
        self.start()
        self.digest()
        [row] = self.rows("SELECT * FROM offer")
        self.assertEqual((row["opportunity_key"], row["surface"], row["answer"]), (self.key, "session_start", None))
        self.mcp().tool_decide({"ref": self.key, "decision": "never"})
        self.digest()
        self.assertEqual(self.rows("SELECT answer FROM offer")[0]["answer"], "never")
        self.assertEqual(self.verify().returncode, 0, self.verify().stdout)

    def test_the_end_of_task_hook_no_longer_speaks_at_session_start(self):
        self.assertIsNone(self.start(hook=NUDGE))

    def test_p95_is_under_150_ms_on_a_store_with_10000_runs(self):
        self.limit(5)
        self.draft()
        conn = self.conn()
        run = self.rows("SELECT * FROM run LIMIT 1")[0]
        opp = self.rows("SELECT * FROM opportunity LIMIT 1")[0]
        fc = self.rows("SELECT * FROM fix_forecast LIMIT 1")[0]
        conn.execute("BEGIN")
        for i in range(10000):
            conn.execute(f"INSERT INTO run ({', '.join(run)}) VALUES ({', '.join('?' * len(run))})",
                         tuple(dict(run, run_key=f"bulk-{i}@1", session_id=f"bulk-{i}").values()))
        for i in range(300):
            k = f"script:same_commands:bulk{i:04d}"
            conn.execute(f"INSERT INTO opportunity ({', '.join(opp)}) VALUES ({', '.join('?' * len(opp))})",
                         tuple(dict(opp, opportunity_key=k).values()))
            conn.execute(f"INSERT INTO fix_forecast ({', '.join(fc)}) VALUES ({', '.join('?' * len(fc))})",
                         tuple(dict(fc, opportunity_key=k, step_ins_mid=i / 100).values()))
            conn.execute("INSERT INTO nudge (opportunity_key, ts) VALUES (?, '2026-01-01T00:00:00+00:00')", (k,))
        conn.execute("COMMIT")
        self.assertEqual(self.rows("SELECT count(*) n FROM run")[0]["n"], 10004)

        spec = importlib.util.spec_from_file_location("offer_hook", HOOK)
        hook = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hook)
        times = []
        for i in range(40):
            t = time.perf_counter()
            out = hook.check({"session_id": f"perf-{i}", "hook_event_name": "SessionStart", "source": "startup"},
                             self.data, record=False)
            times.append(time.perf_counter() - t)
            self.assertIsNotNone(out)
        p95 = sorted(times)[int(len(times) * 0.95) - 1]
        self.assertLess(p95, 0.150, f"p95 {p95 * 1000:.1f} ms")
