"""#18: lib/card.py, the band's data (--json, read-only) and its buttons (--act), run as the mod runs it."""
from __future__ import annotations

import json
import os
import subprocess
import sys

from tests.helpers import LIB, StoreTestCase
from tests import test_benefits  # its helpers (not its tests, which would run here again)
from tests.test_lab import LINE, LabTestCase
from tests.test_offer import HOOK

import hook_io

CARD = LIB / "card.py"


class CardTestCase(LabTestCase):
    def setUp(self) -> None:
        super().setUp()
        os.environ["PSL_HOOK_NO_SPAWN"] = "1"
        self.addCleanup(os.environ.pop, "PSL_HOOK_NO_SPAWN", None)
        self.claude_md = self.write(self.api / "CLAUDE.md", "# api\n\nUse pnpm, not npm, for installs.\n")
        self.key = self.qualifying()
        (self.data / ".checked").touch()
        import offers  # the one-time background question answered, so the offer card is next (ConsentQuestionTest)
        offers.record_consent(self.data, "not_now", "band")

    def start(self, sid: str = "s1") -> dict | None:
        """The session-start hook, as Claude Code runs it."""
        payload = {"session_id": sid, "cwd": str(self.api), "hook_event_name": "SessionStart", "source": "startup",
                   "transcript_path": ""}
        p = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), env=dict(os.environ),
                           capture_output=True, text=True, timeout=10)
        return json.loads(p.stdout) if p.stdout.strip() else None

    def card(self, *args: str, sid: str | None = "s1") -> dict:
        """card.py as the mod runs it: the session's id in the environment, as $.process.hookEnv gives it."""
        env = dict(os.environ)
        if sid:
            env["CLAUDE_CODE_SESSION_ID"] = sid
        p = subprocess.run([sys.executable, str(CARD), *args], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def view(self, sid: str | None = "s1") -> dict:
        return self.card("--json", sid=sid)

    def act(self, action: str, key: str | None = None, sid: str | None = "s1") -> dict:
        return self.card("--act", action, "--key", key or self.key, sid=sid)


class OfferCardTest(CardTestCase):
    def test_nothing_is_drawn_when_there_is_no_offer_or_verdict(self):
        self.assertEqual(self.view()["card"], None)

    def test_nothing_is_drawn_without_a_store(self):
        os.environ["PSL_DATA"] = str(self.tmp / "no-store")
        self.assertEqual(self.view(), {"card": None, "changes": []})

    def test_the_offer_the_session_start_line_showed_is_the_card(self):
        self.limit(5)
        self.draft()
        line = self.start()["systemMessage"]
        card = self.view()["card"]
        self.assertEqual(card["kind"], "offer")
        self.assertEqual(card["key"], self.key)
        self.assertTrue(card["ready"])
        self.assertEqual(card["head"], "Parkho · fix ready · api")
        self.assertIn(card["title"], line)
        self.assertEqual([t["label"] for t in card["tiles"]], ["Happens", "Costs you", "You'd gain"])
        self.assertTrue(card["tiles"][0]["value"].endswith("runs a month"))
        self.assertIn("step-in", card["tiles"][1]["value"])
        self.assertEqual(card["tested"], "Not tested yet: the gain is a forecast from your history alone.")
        self.assertIn(f"/parkho:apply {card['ref']}", line)
        change = card["change"]
        self.assertEqual((change["fix_type"], change["target"]), ("claude_md", str(self.claude_md)))
        self.assertIn("+" + LINE, change["diff"])
        self.assertTrue(card["cases"], "the evidence: the runs it rests on")
        self.assertEqual(hook_io.pending_records(self.data, "offer")[0]["surface"], "session_start")  # unchanged

    def test_an_offer_with_no_draft_is_drawn_to_draft_with_apply_fix(self):
        self.start()
        card = self.view()["card"]
        self.assertFalse(card["ready"])
        self.assertEqual(card["head"], "Parkho · fix found · api")
        self.assertIsNone(card["change"])

    def test_the_card_is_still_drawn_once_the_digest_has_imported_the_offer(self):
        # The owner's first live test: the session-start digest imported pending/offer.jsonl into the `offer` table
        # before the band's first read, and offers.shown dropped the row's session id and ref there: no card.
        self.start(sid="s1")
        self.digest()
        self.assertEqual(hook_io.pending_records(self.data, "offer"), [])
        card = self.view(sid="s1")["card"]
        self.assertIsNotNone(card, "the offer shown in this session, read from the offer table")
        self.assertEqual(card["key"], self.key)
        self.assertNotEqual(card["ref"], self.key, "the short ref the line named, not the whole key")
        self.assertIsNone(self.view(sid="s2")["card"])

    def test_another_session_does_not_draw_it(self):
        self.limit(5)
        self.draft()
        self.start(sid="s1")
        self.assertIsNone(self.view(sid="s2")["card"])

    def test_the_view_writes_nothing(self):
        self.limit(5)
        self.draft()
        self.start()
        before = (self.data / "index.sqlite").read_bytes(), hook_io.pending_records(self.data, "offer")
        self.view()
        self.assertEqual(((self.data / "index.sqlite").read_bytes(), hook_io.pending_records(self.data, "offer")),
                         before)


class ButtonsTest(CardTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.limit(5)
        self.draft()
        self.start()

    def test_apply_writes_exactly_the_diff_shown_and_undo_restores_it(self):
        import applier
        before = self.claude_md.read_text()
        shown = self.view()["card"]["change"]["diff"]
        out = self.act("apply")
        self.assertEqual(out, {"ok": True, "text": "Applied. Parkho measures it on your next runs like these.",
                               "path": str(self.claude_md)})
        self.assertEqual(self.claude_md.read_text(), applier.patch(before, shown))
        self.assertEqual(self.claude_md.read_text(), before + "\n" + LINE + "\n")
        self.assertEqual(self.rows("SELECT decision FROM decision")[0]["decision"], "applied")
        self.assertEqual(self.rows("SELECT surface, answer FROM offer"), [{"surface": "band", "answer": "applied"}])
        self.assertIsNone(self.view()["card"])
        out = self.act("undo")
        self.assertTrue(out["ok"], out)
        self.assertEqual(self.claude_md.read_text(), before)
        self.assertEqual(self.verify().returncode, 0, self.verify().stdout)

    def test_a_stale_diff_writes_nothing(self):
        self.write(self.claude_md, "# api, rewritten\n")
        out = self.act("apply")
        self.assertFalse(out["ok"])
        self.assertIn("/parkho:apply-fix", out["text"])
        self.assertEqual(self.claude_md.read_text(), "# api, rewritten\n")

    def test_not_now_goes_to_the_pending_file_and_holds_the_offer_7_days(self):
        out = self.act("not_now")
        self.assertTrue(out["ok"])
        self.assertIn("7 days", out["text"])
        rec = hook_io.pending_records(self.data, "offer")[-1]
        self.assertEqual((rec["surface"], rec["answer"], rec["session_id"]), ("band", "not_now", "s1"))
        self.assertEqual(self.rows("SELECT * FROM offer"), [])   # the store is not written: the digest records it
        self.assertIsNone(self.view()["card"])
        self.digest()
        self.assertEqual(self.rows("SELECT answer FROM offer WHERE surface = 'band'"), [{"answer": "not_now"}])
        self.assertEqual(self.rows("SELECT * FROM decision"), [])

    def test_never_is_recorded_as_a_decision_by_the_next_digest_and_never_offered_again(self):
        import offers
        self.assertTrue(self.act("never")["ok"])
        self.assertEqual(self.rows("SELECT * FROM decision"), [])
        held = offers.held(hook_io.pending_records(self.data, "offer"), offers.utc_now() + offers.AGAIN_AFTER * 3)
        self.assertIn(self.key, held)     # before the digest too, past 7 days
        self.digest()
        dec = self.rows("SELECT decision, note FROM decision")[0]
        self.assertEqual(dec["decision"], "never")
        self.assertIn("band", dec["note"])

    def test_an_answer_ends_the_card_in_every_session(self):
        self.act("not_now")
        self.assertIsNone(self.view(sid=None)["card"])


class NoNetworkTest(StoreTestCase):
    def test_the_band_and_its_script_use_no_network(self):
        import re
        mod = (LIB.parent / "hooks" / "register.tsx").read_text()
        self.assertIsNone(re.search(r"\$\.network|fetch\(|WebSocket|XMLHttpRequest", mod))
        script = CARD.read_text()
        self.assertIsNone(re.search(r"^\s*(import|from)\s+(urllib|http|socket|ssl|requests)\b", script, re.M))


class VerdictCardTest(StoreTestCase):
    """The verdict the session-start line told is the card when there is no offer, and Your changes is the pane."""

    def setUp(self) -> None:
        super().setUp()
        os.environ["PSL_HOOK_NO_SPAWN"] = "1"
        self.addCleanup(os.environ.pop, "PSL_HOOK_NO_SPAWN", None)

    def view(self, sid: str | None = "s-new") -> dict:
        return CardTestCase.card(self, "--json", sid=sid)

    def test_the_verdict_told_at_session_start_is_the_card(self):
        test_benefits.VerdictLineTest.two_verdicts(self)
        self.assertIsNone(self.view()["card"])        # nothing told yet
        told = test_benefits.VerdictLineTest.session_start(self)
        card = self.view()["card"]
        if card["kind"] == "consent":                  # one card at a time: the one-time question first
            self.assertTrue(CardTestCase.card(self, "--act", "not_now", "--key", "consent", sid="s-new")["ok"])
            card = self.view()["card"]
        if card["kind"] == "offer":                    # then the offer, then the verdict
            self.assertTrue(CardTestCase.card(self, "--act", "not_now", "--key", card["key"], sid="s-new")["ok"])
            card = self.view()["card"]
        self.assertEqual(card["kind"], "verdict")
        self.assertEqual(card["verdict"], "Helps")
        self.assertEqual(card["head"], "Parkho · your change helps")
        self.assertTrue(card["title"].startswith("Your change helps: your CLAUDE.md line \"Run the tests"), card)
        self.assertIn(card["title"].split(": ", 1)[1], told)
        self.assertEqual(card["per_run"], "per run: 1 min less of Claude's time")
        self.assertEqual(card["runs"], "5 runs before, 6 after")
        self.assertIsNone(self.view(sid="another")["card"])

    def test_your_changes_lists_hurts_then_helps_with_their_lines(self):
        repo, web = self.repo("api"), self.repo("web")
        md, wmd = self.write(repo / "CLAUDE.md", "# API\n"), self.write(web / "CLAUDE.md", "# Web\n")
        test_benefits.BenefitsTest.runs(self, repo, 5, -10, call_at=45)
        test_benefits.BenefitsTest.runs(self, web, 5, -10, command="make lint", call_at=5)
        self.digest()
        md.write_text("# API\nRun the tests with `npm test`.\n")
        wmd.write_text("# Web\nLint with `make lint`.\n")
        self.digest()
        test_benefits.BenefitsTest.runs(self, repo, 6, 1, call_at=5)
        test_benefits.BenefitsTest.runs(self, web, 6, 1, command="make lint", call_at=45)
        self.digest()
        changes = self.view()["changes"]
        self.assertEqual([c["verdict"] for c in changes], ["Hurts", "Helps"])
        self.assertEqual(changes[1]["head"], "CLAUDE.md line added \"Run the tests with `npm test`.\"")
        self.assertIn("per run: 1 min less of Claude's time", changes[1]["lines"])
        self.assertIsNone(changes[0]["progress"])

    def test_a_change_still_measuring_has_a_progress_figure(self):
        repo = self.repo("api")
        md = self.write(repo / "CLAUDE.md", "# API\n")
        test_benefits.BenefitsTest.runs(self, repo, 5, -10, call_at=45)
        self.digest()
        md.write_text("# API\nRun the tests with `npm test`.\n")
        self.digest()
        test_benefits.BenefitsTest.runs(self, repo, 2, 1, call_at=5)
        self.digest()
        [c] = self.view()["changes"]
        self.assertEqual(c["verdict"], "Measuring")
        self.assertEqual(c["progress"]["value"], 2)
        self.assertGreater(c["progress"]["max"], 2)
        self.assertIsNone(self.view()["card"])        # Measuring: no card
