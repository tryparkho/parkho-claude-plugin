"""#14: each run's step-ins and its cost at API prices, from the transcripts, through a digest."""
from __future__ import annotations

import json
import uuid

from tests.helpers import StoreTestCase, ingest, record

USAGE = {"input_tokens": 2, "cache_creation_input_tokens": 4910, "cache_read_input_tokens": 71480,
         "output_tokens": 462, "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 4910},
         "speed": "standard", "inference_geo": "global", "service_tier": "standard"}


class Transcript:
    """Builds one session's lines, 5 seconds apart, each line's parent the one before."""

    def __init__(self, cwd, sid=None):
        self.cwd, self.sid, self.lines, self.s, self.n = cwd, sid or str(uuid.uuid4()), [], 0, 0

    def _add(self, kind, content, **extra):
        self.s += 5
        ts = f"2026-12-01T10:{self.s // 60:02d}:{self.s % 60:02d}Z"
        r = record(kind, self.sid, ts, content, self.cwd, self.lines[-1]["uuid"] if self.lines else None, **extra)
        self.lines.append(r)
        return r

    def prompt(self, text):
        return self._add("user", text)

    def reply(self, content, request_id=None, model="claude-opus-5-5", usage=None):
        r = self._add("assistant", content, requestId=request_id or f"req-{uuid.uuid4().hex[:8]}")
        r["message"].update({"model": model, "usage": usage or {"input_tokens": 10, "output_tokens": 5}})
        return r

    def call(self, command="npm test", decision=None, error=None, request_id=None, usage=None, model="claude-opus-5-5"):
        self.n += 1
        tid = f"t{self.n}"
        self.reply([{"type": "tool_use", "id": tid, "name": "Bash", "input": {"command": command}}],
                   request_id, model, usage)
        extra = {"permissionDecision": decision} if decision else {}
        self._add("user", [{"type": "tool_result", "tool_use_id": tid, "is_error": bool(error),
                            "content": error or "ok"}], **extra)

    def write(self, root):
        proj = root / ingest.project_dir_name(self.cwd)
        proj.mkdir(parents=True, exist_ok=True)
        (proj / f"{self.sid}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in self.lines))
        return self.sid


class RunUnitsTest(StoreTestCase):
    def run_row(self, t: Transcript) -> dict:
        t.write(self.root)
        self.digest()
        rows = self.rows("SELECT * FROM run WHERE session_id = ? ORDER BY first_seq", t.sid)
        self.assertTrue(rows)
        return rows[0] if len(rows) == 1 else rows

    # ------------------------------------------------------------ cost

    def test_a_response_split_over_lines_is_counted_once_with_its_token_split(self):
        t = Transcript(self.repo())
        t.prompt("please run the api tests for me")
        # one API response written as three lines (thinking, text, a tool call), each repeating its usage
        t.reply([{"type": "thinking", "thinking": "hmm"}], "req-1", usage=USAGE)
        t.reply([{"type": "text", "text": "Running them."}], "req-1", usage=USAGE)
        t.call(request_id="req-1", usage=USAGE)
        run = self.run_row(t)
        self.assertEqual((run["tokens_input"], run["tokens_cache_write"], run["tokens_cache_read"], run["tokens_output"]),
                         (2, 4910, 71480, 462))
        # Claude Opus 5.5: 2 x $4 + 4,910 x $8 (1-hour write) + 71,480 x $0.20 + 462 x $20, per million
        self.assertAlmostEqual(run["cost_usd"], 0.062824)
        self.assertEqual(run["unpriced_tokens"], 0)
        e = self.rows("SELECT * FROM event WHERE kind = 'usage' AND session_id = ?", t.sid)
        self.assertEqual(len(e), 1)
        self.assertEqual((e[0]["tokens_input"], e[0]["tokens_cache_write_5m"], e[0]["tokens_cache_write_1h"],
                          e[0]["tokens_cache_read"], e[0]["tokens_out"], e[0]["tokens_in"]), (2, 0, 4910, 71480, 462, 76392))
        self.assertEqual(self.verify().returncode, 0, self.verify().stdout)

    def test_an_unknown_model_leaves_its_tokens_unpriced(self):
        t = Transcript(self.repo())
        t.prompt("please run the api tests for me")
        t.call(model="claude-3-5-sonnet-20241022", usage={"input_tokens": 100, "output_tokens": 50})
        t.call(usage={"input_tokens": 1_000_000, "output_tokens": 0})
        run = self.run_row(t)
        self.assertAlmostEqual(run["cost_usd"], 4.0)  # the Opus 5.5 request
        self.assertEqual(run["unpriced_tokens"], 150)

    def test_fast_mode_is_not_priced(self):
        t = Transcript(self.repo())
        t.prompt("please run the api tests for me")
        t.call(usage={"input_tokens": 100, "output_tokens": 50, "speed": "fast"})
        run = self.run_row(t)
        self.assertEqual((run["cost_usd"], run["unpriced_tokens"]), (None, 150))

    # ------------------------------------------------------------ step-ins

    def test_a_permission_prompt_you_approved_is_a_step_in(self):
        t = Transcript(self.repo())
        t.prompt("please run the api tests for me")
        t.call(decision={"decision": "accept", "source": "user_temporary", "grantScope": "once"})
        t.call(decision={"decision": "accept", "source": "config", "reasonType": "rule"})  # a rule let it through
        run = self.run_row(t)
        self.assertEqual((run["approved_by_you"], run["step_ins"]), (1, 1))

    def test_a_call_you_said_no_to_is_a_step_in(self):
        t = Transcript(self.repo())
        t.prompt("please run the api tests for me")
        t.call(decision={"decision": "reject", "source": "user_temporary"}, error="The user doesn't want to proceed")
        run = self.run_row(t)
        self.assertEqual((run["rejected_by_you"], run["approved_by_you"], run["step_ins"]), (1, 0, 1))

    def test_an_interrupt_is_a_step_in(self):
        t = Transcript(self.repo())
        t.prompt("please run the api tests for me")
        t.call()
        t.prompt("[Request interrupted by user]")
        run = self.run_row(t)
        self.assertEqual((run["interrupts"], run["step_ins"]), (1, 1))

    def test_a_command_you_ran_yourself_is_a_step_in(self):
        t = Transcript(self.repo())
        t.prompt("please run the api tests for me")
        t.call()
        t.prompt("<bash-input>npm test</bash-input>")
        run = self.run_row(t)
        self.assertEqual((run["own_commands"], run["step_ins"]), (1, 1))

    def test_asking_again_is_a_step_in(self):
        t = Transcript(self.repo())
        t.prompt("please run the api tests for me")
        t.call()
        t.prompt("please run the api tests for me again")
        t.call()
        first, again = self.run_row(t)
        self.assertEqual((first["step_ins"], again["asked_again"], again["step_ins"]), (0, 1, 1))

    # ------------------------------------------------------------ the cost_unit setting

    def test_cost_is_shown_in_dollars_unless_you_choose_tokens(self):
        import units
        self.digest()
        mcp = self.mcp()
        self.assertIn("cost_unit: dollars (default)", mcp.tool_settings({}))
        self.assertEqual(units.cost_unit(mcp.store()), "dollars")
        self.assertIn("cost_unit → tokens", mcp.tool_settings({"cost_unit": "tokens"}))
        self.assertEqual(units.cost_unit(mcp.store()), "tokens")
        with self.assertRaises(mcp.ToolError):
            mcp.tool_settings({"cost_unit": "euros"})
        self.assertIn("cost_unit", mcp.TOOLS["settings"][1]["properties"])
