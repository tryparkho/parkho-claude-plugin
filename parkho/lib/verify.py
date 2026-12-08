#!/usr/bin/env python3
"""Checks the store against the original transcripts it was built from (source-to-target reconciliation).

  python3 verify.py                    check every file whose original still exists
  python3 verify.py --session 3fbd2897 one session (and its subagents)

Each check recomputes, straight from the .jsonl, what a layer should contain and compares it with what the
layer holds. It only compares up to the point the last ingest read to (bytes_read), so a session that is
still being written does not fail. Exit code 1 when any check fails.
"""
from __future__ import annotations

import argparse
import json
import sys
import zlib
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from extract import KEEP_TYPES, LIMIT_TOOL_RESULT, SECRET_PATTERNS, _result_text  # noqa: E402
from opportunities import RULES  # noqa: E402
from rollup import UNPROVEN_GROUP  # noqa: E402
from ingest import connect, default_data_dir, head_hash  # noqa: E402
import lessons  # noqa: E402
import nudges  # noqa: E402
import replay  # noqa: E402
import scorecard  # noqa: E402
import setup_changes  # noqa: E402

FAILED_STATUSES = {"error", "blocked", "rejected_by_you", "interrupted"}


class Checks:
    def __init__(self) -> None:
        self.passed: dict[str, int] = defaultdict(int)
        self.failed: dict[str, list[str]] = defaultdict(list)

    def check(self, name: str, ok: bool, example: str = "") -> None:
        if ok:
            self.passed[name] += 1
        else:
            self.failed[name].append(example)

    def report(self) -> bool:
        names = sorted(set(self.passed) | set(self.failed))
        for name in names:
            bad = self.failed.get(name, [])
            mark = "FAIL" if bad else "ok  "
            print(f"{mark} {name:<58} {self.passed.get(name, 0):>7} passed  {len(bad):>5} failed")
            for ex in bad[:5]:
                print(f"       e.g. {ex}")
        return not any(self.failed.values())


def original_lines(path: Path, bytes_read: int) -> list[bytes]:
    with path.open("rb") as fh:
        data = fh.read(bytes_read)
    return data.split(b"\n")[:-1]


def verify_file(conn, c: Checks, f) -> None:
    fk, path = f["file_key"], Path(f["path"])
    ref = lambda line: f"{fk[:8]}{'/' + f['agent_id'][:8] if f['agent_id'] else ''}:{line}"
    size = path.stat().st_size

    # ---------------- L0: the read position matches the file
    lines = original_lines(path, f["bytes_read"])
    c.check("L0 lines_read = line breaks up to bytes_read", len(lines) == f["lines_read"],
            f"{fk}: {f['lines_read']} stored, {len(lines)} in file")
    c.check("L0 bytes_read ends at a line break", f["bytes_read"] <= size, f"{fk}: past the end of the file")
    with path.open("rb") as fh:
        fh.seek(f["bytes_read"])
        rest = fh.read()
    c.check("L0 nothing complete left unread (or file grew since)", b"\n" not in rest or size > (f["size"] or 0),
            f"{fk}: {rest.count(b'{newline}')} unread lines".replace("{newline}", "\\n"))
    c.check("L0 head hash still matches (not rewritten)", head_hash(path, f["bytes_read"]) == f["head_hash"], fk)

    # ---------------- L1: exactly the kept lines, faithful to the original
    stored = {r["line_no"]: r for r in conn.execute(
        "SELECT line_no, uuid, type, ts, raw_bytes, payload FROM ev.record WHERE file_key = ?", (fk,))}
    expected_lines: dict[int, dict] = {}
    for i, line in enumerate(lines, 1):
        try:
            raw = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        if isinstance(raw, dict) and raw.get("type") in KEEP_TYPES:
            expected_lines[i] = raw
    missing = sorted(set(expected_lines) - set(stored))
    extra = sorted(set(stored) - set(expected_lines))
    c.check("L1 every kept line is stored, nothing else", not missing and not extra,
            f"{fk}: missing lines {missing[:5]}, extra lines {extra[:5]}")
    for n, raw in expected_lines.items():
        r = stored.get(n)
        if not r:
            continue
        c.check("L1 uuid, type and time match the original line",
                (r["uuid"], r["type"], r["ts"]) == (raw.get("uuid"), raw.get("type"), raw.get("timestamp")), ref(n))
        c.check("L1 raw_bytes = original line length", r["raw_bytes"] == len(lines[n - 1]), ref(n))
        text = zlib.decompress(r["payload"]).decode()
        leaked = [m.group(0)[:12] for p in SECRET_PATTERNS for m in p.finditer(text) if "[REDACTED]" not in m.group(0)]
        c.check("L1 no secret pattern left in the stored record", not leaked, f"{ref(n)} starts {leaked[:1]}")
        payload = json.loads(text)
        orig_content = (raw.get("message") or {}).get("content")
        if isinstance(orig_content, list):
            orig_results = {b.get("tool_use_id"): b for b in orig_content
                            if isinstance(b, dict) and b.get("type") == "tool_result"}
            for b in (payload.get("message") or {}).get("content") or []:
                if b.get("type") == "tool_result":
                    original_len = len(_result_text(orig_results.get(b.get("tool_use_id"), {})))
                    c.check("L1 tool result: _chars = original length", b.get("_chars") == original_len, ref(n))
                    c.check("L1 tool result trimmed to the limit",
                            len(b.get("content") or "") <= LIMIT_TOOL_RESULT + 40, ref(n))

    # ---------------- L2: every tool call, every result, every API request
    events = [dict(e) for e in conn.execute("SELECT * FROM event WHERE file_key = ?", (fk,))]
    calls = {e["tool_use_id"]: e for e in events if e["kind"] == "tool_call"}
    seen_uuid: set[str] = set()
    tool_uses: dict[str, int] = {}
    results: dict[str, tuple[int, dict, dict]] = {}
    requests: set[str] = set()
    for n, raw in expected_lines.items():
        u = raw.get("uuid")
        if u:
            if u in seen_uuid:
                continue  # ingest skips duplicate uuids for L2
            seen_uuid.add(u)
        msg = raw.get("message") or {}
        content = msg.get("content") if isinstance(msg.get("content"), list) else []
        if raw.get("type") == "assistant":
            if raw.get("requestId") and isinstance(msg.get("usage"), dict):
                requests.add(raw["requestId"])
            for b in content:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    tool_uses[b.get("id")] = n
        elif raw.get("type") == "user":
            for b in content:
                if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("tool_use_id") in tool_uses:
                    results[b["tool_use_id"]] = (n, b, raw)
    c.check("L2 one tool_call event per tool_use in the original", set(tool_uses) == set(calls),
            f"{fk}: {len(set(tool_uses) - set(calls))} missing, {len(set(calls) - set(tool_uses))} extra")
    for tid, line in tool_uses.items():
        e = calls.get(tid)
        if not e:
            continue
        c.check("L2 tool_call points at the line of its tool_use", e["line_no"] == line, ref(line))
        if tid in results:
            n, b, raw = results[tid]
            c.check("L2 tool_call with a result is not pending", e["status"] != "pending", ref(line))
            c.check("L2 result_line points at the line of its tool_result", e["result_line"] == n, ref(line))
            pd = raw.get("permissionDecision") if isinstance(raw.get("permissionDecision"), dict) else {}
            if b.get("is_error") or pd.get("decision") == "reject":
                c.check("L2 failed or rejected result → failed status", e["status"] in FAILED_STATUSES,
                        f"{ref(line)} is {e['status']}")
            else:
                c.check("L2 successful result → ok (or interrupted)", e["status"] in ("ok", "interrupted"),
                        f"{ref(line)} is {e['status']}")
        else:
            c.check("L2 tool_call without a result is pending", e["status"] == "pending", ref(line))
    usage = {e["request_id"] for e in events if e["kind"] == "usage"}
    c.check("L2 one usage event per API request", usage == requests,
            f"{fk}: {len(requests - usage)} missing, {len(usage - requests)} extra")
    for e in events:
        c.check("L2 every event points at a stored L1 record", e["line_no"] in stored, ref(e["line_no"]))
        if e["copied_from"]:
            c.check("L2 a copied event belongs to no turn", e["turn_seq"] is None, ref(e["line_no"]))
        else:
            c.check("L2 every counted event belongs to a turn", e["turn_seq"] is not None, ref(e["line_no"]))

    # ---------------- L3: turns add up to their events
    turns = conn.execute("SELECT seq, tool_calls FROM turn WHERE file_key = ? ORDER BY seq", (fk,)).fetchall()
    c.check("L3 turns numbered 1..n without gaps", [t["seq"] for t in turns] == list(range(1, len(turns) + 1)), fk)
    counted = sum(1 for e in calls.values() if not e["copied_from"])
    c.check("L3 sum of turn tool_calls = counted tool_call events", sum(t["tool_calls"] for t in turns) == counted, fk)


def verify_rollup(conn, c: Checks) -> None:
    """Checks that hold across files: copies counted once, and L4 to L6 adding up to the layers below."""
    doubled = conn.execute(
        """SELECT r.uuid FROM ev.record r JOIN event e ON e.file_key = r.file_key AND e.line_no = r.line_no
           WHERE e.copied_from IS NULL AND r.uuid IN (SELECT uuid FROM ev.record WHERE uuid IS NOT NULL
                                                      GROUP BY uuid HAVING count(DISTINCT file_key) > 1)
           GROUP BY r.uuid HAVING count(DISTINCT e.file_key) > 1""").fetchall()
    c.check("L2 a record held by several files is counted in one", not doubled, f"{len(doubled)} uuids, e.g. {doubled[:1]}")

    for s in conn.execute("SELECT * FROM session"):
        t = conn.execute("SELECT count(*) n, coalesce(sum(tool_calls), 0) calls, coalesce(sum(errors), 0) errs "
                         "FROM turn WHERE file_key = ?", (s["file_key"],)).fetchone()
        c.check("L4 session totals = its turns", (s["turns"], s["tool_calls"], s["errors"]) == (t["n"], t["calls"], t["errs"]),
                f"{s['session_id'][:8]}: {(s['turns'], s['tool_calls'], s['errors'])} vs {tuple(t)}")
    sessions = conn.execute("SELECT count(*) FROM session").fetchone()[0]
    c.check("L4 tasks cover every session once", conn.execute("SELECT coalesce(sum(sessions), 0) FROM task").fetchone()[0] == sessions, "")

    unassigned = conn.execute(
        """SELECT t.file_key, t.seq FROM turn t JOIN source_file f ON f.file_key = t.file_key
           LEFT JOIN run_turn rt ON rt.file_key = t.file_key AND rt.seq = t.seq
           WHERE rt.run_key IS NULL AND (f.agent_id IS NULL OR EXISTS
                 (SELECT 1 FROM turn m WHERE m.file_key = f.session_id))""").fetchall()
    c.check("L5 every turn is in a run", not unassigned, f"{len(unassigned)} turns, e.g. {tuple(unassigned[0]) if unassigned else ''}")
    for r in conn.execute("SELECT * FROM run"):
        t = conn.execute("""SELECT sum(CASE WHEN t.agent_id IS NULL THEN 1 ELSE 0 END) main_turns, sum(t.tool_calls) calls,
                                   sum(t.errors) errs
                            FROM run_turn rt JOIN turn t ON t.file_key = rt.file_key AND t.seq = rt.seq
                            WHERE rt.run_key = ?""", (r["run_key"],)).fetchone()
        c.check("L5 run totals = its turns (main and subagent)",
                (r["turns"], r["tool_calls"], r["errors"]) == (t["main_turns"], t["calls"], t["errs"]),
                f"{r['run_key'][:8]}@{r['first_seq']}")
        c.check("L5 struggle flag matches its reasons", bool(r["struggle"]) == bool(r["struggle_reasons"]), r["run_key"][:12])

    for w in conn.execute("SELECT * FROM workflow"):
        linked = conn.execute("SELECT count(*) FROM workflow_run wr JOIN run r ON r.run_key = wr.run_key "
                              "WHERE wr.workflow_key = ? AND r.workflow_key = wr.workflow_key", (w["workflow_key"],)).fetchone()[0]
        c.check("L6 workflow runs = its linked runs", linked == w["runs"] >= 2, w["workflow_key"])
        if w["entry_skill"]:
            expected = "Has a skill"
        elif w["runs"] < 3 or w["days"] < 2:
            expected = "Too early to tell"
        elif w["unmet"] and w["unmet_repeated"]:  # linked only by words, nothing done alike: too early, not "no"
            expected = "Too early to tell" if UNPROVEN_GROUP in w["unmet"] else "Not worth a skill"
        else:
            expected = "Writing a skill"
        route = "struggle" if not w["unmet"] else "repeated_work" if not w["unmet_repeated"] else None
        c.check("L6 status follows the qualifying rules",
                w["status"] == expected and bool(w["qualifies"]) == (not w["unmet"])
                and bool(w["qualifies_repeated"]) == (not w["unmet_repeated"]) and w["route"] == route,
                f"{w['workflow_key']}: {w['status']} (expected {expected}), route {w['route']}")
    c.check("L6 the investigating agent's runs are in no workflow",
            not conn.execute("SELECT 1 FROM run WHERE investigation = 1 AND workflow_key IS NOT NULL").fetchone(), "")

    for o in conn.execute("SELECT * FROM opportunity"):
        keys = json.loads(o["run_keys"])
        found = conn.execute(f"SELECT count(*) FROM run WHERE investigation = 0 AND run_key IN ({','.join('?' * len(keys))})",
                             keys).fetchone()[0]
        c.check("L6 opportunity runs exist and are your own work", found == len(keys) == o["runs"], o["opportunity_key"])
        missing = [r for r in json.loads(o["refs"]) if not conn.execute(
            "SELECT 1 FROM ev.record WHERE file_key = ? AND line_no = ?", (r.rpartition(":")[0], int(r.rpartition(":")[2]))).fetchone()]
        c.check("L6 opportunity refs point at stored records", not missing, f"{o['opportunity_key']}: {missing[:2]}")
        min_runs, min_days, min_sessions, min_occ = RULES[o["signal"]]
        meets = o["runs"] >= min_runs and o["days"] >= min_days and o["sessions"] >= min_sessions and o["occurrences"] >= min_occ
        c.check("L6 opportunity status follows its signal's rules",
                bool(o["qualifies"]) == meets and o["status"] == ("Qualifies" if meets else "Too early to tell"),
                o["opportunity_key"])
        if o["signal"] in ("stale_command", "missing_path", "manager_switch"):  # #9: the one-line correction
            c.check("L6 a stale setup row qualifies and names its correction",
                    bool(o["qualifies"]) and o["fix"].startswith(("a CLAUDE.md edit: in ", "an edit to skill `"))
                    and ("change `" in o["fix"] or "remove or correct `" in o["fix"]), o["opportunity_key"])
    verify_setup_changes(conn, c)
    verify_scorecard(conn, c)
    verify_lessons(conn, c)
    verify_tests(conn, c)


HELP_KINDS = {"fix_memory", "session_note"}


def verify_tests(conn, c: Checks) -> None:
    """test_run: known kinds; a paired test counts at most its plan's sessions (with, without and noise per case, or
    noise on the first only; plus its judge runs) and, once finished, exactly the arms that ran; a finished one has a
    with and a without arm per case and the noise arm on every case (or the first only), and fewer cases only when it
    stopped early."""
    for t in conn.execute("SELECT * FROM test_run"):
        c.check("test_run kind is a known value", t["kind"] in replay.KINDS + ("ablate",), t["id"])
        if t["kind"] not in ("paired", "ablate"):  # ablate (#19): the paired test of an applied fix, without it
            continue
        d = json.loads(t["details"] or "{}")
        n = len(d.get("cases", []))
        every = d.get("noise", "first") == "every"
        repeat = int(d.get("repeat") or 1)  # tries with the fix per case (#16 pass^k)
        c.check("paired test sessions are at most its plan's (without, each try with, noise; + 1 per case judged)",
                0 <= t["sessions"] <= replay.paired_sessions(n, bool(d.get("use_judge")), d.get("noise", "first"),
                                                             repeat), t["id"])
        if t["result"] in ("running", "error"):
            continue
        res = d.get("results", [])
        c.check("paired test result is a known value", t["result"] in replay.PAIRED_RESULTS, t["id"])
        c.check("paired test has without and each try with per case, and noise on every case or the first",
                (len(res) == n or (d.get("stopped_early") and len(res) < n))
                and all("with" in r and "without" in r and (("noise" in r) == (every or i == 0))
                        and len(r.get("with_again") or []) == repeat - 1 for i, r in enumerate(res)), t["id"])
        if "sessions" in d:
            c.check("paired test counts the sessions that ran",
                    t["sessions"] == sum(len([a for a in ("with", "without", "noise") if a in r])
                                         + len(r.get("with_again") or []) for r in res)
                    + len((d.get("judge") or {}).get("cases", [])), t["id"])
        c.check("paired test uses the judge only when no case has a check",
                not d.get("judge") or not any(x.get("check") for x in d.get("cases", [])), t["id"])


def verify_lessons(conn, c: Checks) -> None:
    """lesson rows qualify and cite stored records; help_delivery rows are known kinds; the note keeps its limits."""
    for r in conn.execute("SELECT * FROM lesson"):
        ref = f"{r['lesson_key']} {r['command_class']}"
        c.check("lesson key is its repo, family and command class",
                r["lesson_key"] == lessons.key(r["repo"], r["family"], r["command_class"]), ref)
        c.check("lesson qualifies: 2+ runs in 2+ sessions, fixed in 1+",
                r["runs"] >= 2 and r["sessions"] >= 2 and 1 <= r["fixed_runs"] <= r["runs"]
                and 1 <= len(json.loads(r["fix_steps"])) <= lessons.MAX_STEPS, ref)
        refs = json.loads(r["refs"])
        c.check("lesson refs point at stored records", bool(refs) and all(conn.execute(
            "SELECT 1 FROM ev.record WHERE file_key = ? AND line_no = ?",
            (x.rsplit(":", 1)[0], int(x.rsplit(":", 1)[1]))).fetchone()
            for x in refs), ref)
        c.check("lesson runs exist", all(conn.execute("SELECT 1 FROM run WHERE run_key = ?", (k,)).fetchone()
                                         for k in json.loads(r["run_keys"])), ref)
        text = lessons.note(dict(r))
        c.check("lesson note is at most 4 lines and 600 characters, with no secret",
                len(text.splitlines()) <= 1 + lessons.MAX_LINES and len(text) <= lessons.MAX_CHARS
                and not any(p.search(text) for p in SECRET_PATTERNS), ref)
    bad = conn.execute(f"SELECT count(*) FROM help_delivery WHERE kind NOT IN ({','.join('?' * len(HELP_KINDS))}) "
                       "OR held_back NOT IN (0, 1)", tuple(HELP_KINDS)).fetchone()[0]
    c.check("help_delivery kind and held_back are known values", not bad, f"{bad} rows")
    verify_help_score(conn, c)
    verify_nudges(conn, c)
    verify_offers(conn, c)
    verify_trials(conn, c)
    verify_verdict_seen(conn, c)


def verify_help_score(conn, c: Checks) -> None:
    """help_score (Eval 4): one verdict per kind, no verdict below 5 cases in either arm, a turn-it-off row only from
    a kind that Hurts."""
    import holdout
    import scorecard
    for kind, n in conn.execute("SELECT kind, count(DISTINCT verdict || n_with || '/' || n_without) FROM help_score "
                                "GROUP BY kind"):
        c.check("help_score: one verdict and one n per kind of help", n == 1 and kind in holdout.KINDS, kind)
    for r in conn.execute("SELECT * FROM help_score"):
        ref = f"{r['kind']} {r['measure']}"
        c.check("help_score verdict is known; Not enough runs yet below 5 cases in either arm",
                r["verdict"] in scorecard.VERDICTS and (r["verdict"] == scorecard.NOT_ENOUGH
                                                        or min(r["n_with"], r["n_without"]) >= scorecard.MIN_RUNS), ref)
        c.check("help_score interval only with 5+ cases in each arm, low <= high",
                r["low"] is None or (min(r["n_with"], r["n_without"]) >= scorecard.MIN_RUNS and r["low"] <= r["high"]),
                ref)
    hurting = {r[0] for r in conn.execute("SELECT DISTINCT kind FROM help_score WHERE verdict = ?", (scorecard.HURTS,))}
    for o in conn.execute("SELECT opportunity_key, subject FROM opportunity WHERE signal = 'help_hurts'"):
        c.check("a help_hurts row only for help that Hurts", o["subject"].removeprefix("help:") in hurting,
                o["opportunity_key"])


def verify_nudges(conn, c: Checks) -> None:
    """nudge: known outcomes, an outcome from a decision only where one exists, at most one line a day."""
    for n in conn.execute("SELECT n.*, d.decision FROM nudge n LEFT JOIN decision d USING (opportunity_key)"):
        k = n["opportunity_key"]
        c.check("nudge response is a known value", n["response"] is None or n["response"] in nudges.RESPONSES, k)
        c.check("nudge response follows the decision", n["decision"] is None and n["response"] in (None, "ignored")
                or n["decision"] is not None and n["response"] == n["decision"], k)
    per_day = conn.execute("SELECT substr(ts, 1, 10) day, count(*) n FROM nudge GROUP BY day HAVING n > 2").fetchall()
    c.check("nudge at most one a day (two where UTC and local days differ)", not per_day, [tuple(r) for r in per_day])


def verify_verdict_seen(conn, c: Checks) -> None:
    """verdict_seen: a known verdict on a known change, at most one line a day (a line names every change measured
    with it, so they share its time)."""
    import verdicts
    for r in conn.execute("SELECT * FROM verdict_seen"):
        c.check("verdict_seen is a Helps, Hurts or No effect on a recorded change",
                r["verdict"] in verdicts.SHOWN
                and bool(conn.execute("SELECT 1 FROM setup_change WHERE id = ?", (r["change_id"],)).fetchone()),
                r["change_id"])
    per_day = conn.execute("SELECT substr(ts, 1, 10) day, count(DISTINCT ts) n FROM verdict_seen GROUP BY day "
                           "HAVING n > 2").fetchall()
    c.check("verdict lines at most one a day (two where UTC and local days differ)", not per_day,
            [tuple(r) for r in per_day])


OFFER_ANSWERS = (None, "applied", "dismissed", "never", "not_now", "ignored", "trial")
DRAFT_STATUSES = ("ready", "duplicate", "refused", "error")


def verify_offers(conn, c: Checks) -> None:
    """#15: offers, drafts, background jobs and forecasts hold known values; a draft never names a settings file;
    a forecast's range is ordered, and only qualifying opportunities have one."""
    for o in conn.execute("SELECT * FROM offer"):
        k = o["opportunity_key"]
        c.check("offer surface and answer are known values", o["surface"] in ("session_start", "apply", "band")
                and o["answer"] in OFFER_ANSWERS, k)
        c.check("offer snooze only for Not now", (o["snooze_until"] is None) == (o["answer"] != "not_now"), k)
    for d in conn.execute("SELECT * FROM fix_draft"):
        k = f"{d['opportunity_key']} v{d['version']}"
        c.check("fix_draft status is known; a ready draft has a diff and a target", d["status"] in DRAFT_STATUSES
                and (d["status"] != "ready" or (d["diff"] and d["target"])), k)
        c.check("fix_draft never targets a settings file", not d["target"] or not Path(d["target"]).name.endswith(".json"), k)
        c.check("fix_draft keeps its opportunity's copy", bool(json.loads(d["opportunity"]).get("signal")), k)
    for j in conn.execute("SELECT * FROM job"):
        import lab
        c.check("job kind and status are known", j["kind"] in lab.KINDS and j["status"] in lab.STATUSES
                and j["sessions"] >= 0, j["id"])
        c.check("a cancelled job used no session", j["status"] != "cancelled" or j["sessions"] == 0, j["id"])
        if j["kind"] in ("test", "ablate") and j["status"] == "done":
            tid = json.loads(j["details"] or "{}").get("test_id")
            t = conn.execute("SELECT sessions, details FROM test_run WHERE id = ?", (tid,)).fetchone()
            c.check("a done test job has its test_run, whose sessions it counts once",
                    t is not None and t["sessions"] == j["sessions"]
                    and json.loads(t["details"] or "{}").get("job") == j["id"], j["id"])
    for f in conn.execute("SELECT f.*, o.qualifies FROM fix_forecast f LEFT JOIN opportunity o USING (opportunity_key)"):
        k = f["opportunity_key"]
        c.check("fix_forecast only for a qualifying opportunity", f["qualifies"] == 1, k)
        c.check("fix_forecast ranges are ordered", f["runs_low"] <= f["runs_month"] <= f["runs_high"]
                and f["step_ins_low"] <= f["step_ins_mid"] <= f["step_ins_high"]
                and f["seconds_low"] <= f["seconds_mid"] <= f["seconds_high"] and 0 <= f["chance"] <= 1, k)
        c.check("fix_forecast is tested only with a test", (f["chance_basis"] == "paired test") == bool(f["test_id"]), k)


def verify_trials(conn, c: Checks) -> None:
    """#19: trials hold known values, at most one is active per repository, their text keeps rule 5 (5 lines, 600
    characters), and every assignment belongs to a trial."""
    import trials
    active: dict[str, int] = {}
    for t in conn.execute("SELECT * FROM trial"):
        c.check("trial status and verdict are known values", t["status"] in ("active", "kept", "dropped", "expired")
                and t["verdict"] in (None, "Helps", "Hurts", "No effect", "Measuring"), t["id"])
        c.check("trial text is at most 5 lines and 600 characters", trials.over_cap(t["text"]) is None, t["id"])
        c.check("an ended trial has its end time", (t["status"] == "active") == (t["ended_ts"] is None), t["id"])
        if t["status"] == "active":
            active[t["repo"]] = active.get(t["repo"], 0) + 1
    for repo, n in active.items():
        c.check("at most one active trial per repository", n == 1, repo)
    for a in conn.execute("SELECT a.*, t.id AS known FROM trial_assignment a LEFT JOIN trial t ON t.id = a.trial_id"):
        c.check("a trial assignment belongs to a trial and is 0 or 1", a["known"] is not None and a["included"] in (0, 1),
                a["session_id"])


def verify_scorecard(conn, c: Checks) -> None:
    """change_score: one verdict per change from known values, honest intervals, and proposals only from fixes."""
    for r in conn.execute("SELECT * FROM change_score"):
        ref = f"{r['change_id']} {r['measure']}"
        c.check("change_score rows belong to a setup change",
                bool(conn.execute("SELECT 1 FROM setup_change WHERE id = ?", (r["change_id"],)).fetchone()), ref)
        c.check("change_score measure, role and verdict are known values",
                r["measure"] in scorecard.MEASURES and r["role"] in ("primary", "guard", "measure")
                and r["verdict"] in scorecard.CHANGE_VERDICTS
                and r["method"] in (scorecard.MATCHED, scorecard.INFERRED, scorecard.BROAD), ref)
        c.check("change_score broad is method broad", bool(r["broad"]) == (r["method"] == scorecard.BROAD), ref)
        c.check("change_score n before and after are 0 or more", r["n_before"] >= 0 and r["n_after"] >= 0, ref)
        for lo, hi in (("low", "high"), ("cs_low", "cs_high")):
            c.check("change_score intervals and ranges are low <= high, and none below the minimum sample",
                    (r[lo] is None) == (r[hi] is None) and (r[lo] is None or r[lo] <= r[hi])
                    and (r[lo] is None or min(r["n_before"], r["n_after"]) >= scorecard.MIN_RUNS), ref)
        c.check("change_score range holds its effect",
                r["cs_low"] is None or r["cs_low"] - 1e-6 <= r["effect"] <= r["cs_high"] + 1e-6, ref)
        c.check("change_score gives a verdict only with enough runs",
                r["verdict"] in (scorecard.MEASURING, scorecard.MATCHING_CHANGED)
                or min(r["n_before"], r["n_after"]) >= scorecard.MIN_RUNS, ref)
        c.check("change_score runs left only while Measuring",
                r["runs_left"] is None or r["verdict"] == scorecard.MEASURING and r["runs_left"] >= 1, ref)
    split = conn.execute("SELECT change_id FROM change_score GROUP BY change_id HAVING count(DISTINCT verdict) > 1").fetchall()
    c.check("change_score has one verdict per change", not split, f"{len(split)} changes")
    for o in conn.execute("SELECT * FROM opportunity WHERE signal IN ('no_effect', 'hurts')"):
        fix = o["subject"].removeprefix("score:")
        ok = conn.execute("SELECT 1 FROM setup_change c JOIN change_score s ON s.change_id = c.id WHERE c.opportunity_key = ? "
                          "AND s.broad = 0 AND s.verdict = ?",
                          (fix, scorecard.NO_EFFECT if o["signal"] == "no_effect" else scorecard.HURTS)).fetchone()
        c.check("Archive and Roll back rows come from a fix's own (not broad) score", bool(ok), o["opportunity_key"])


def verify_setup_changes(conn, c: Checks) -> None:
    """The kept setup_change rows: known values, a fix's key exactly when Parkho applied it, and no secret."""
    kinds = set(setup_changes.KINDS) | set(setup_changes.FIX_KINDS)
    for r in conn.execute("SELECT * FROM setup_change"):
        ref = f"{r['id']} {r['kind']} {r['name'][:40]}"
        c.check("setup_change kind, action, source and scope are known values",
                r["kind"] in kinds and r["action"] in setup_changes.ACTIONS and r["source"] in setup_changes.SOURCES
                and (r["scope"] == setup_changes.GLOBAL or r["scope"].startswith("repo ")), ref)
        c.check("setup_change has an opportunity key exactly when it is a Parkho fix",
                (r["source"] == "parkho_fix") == bool(r["opportunity_key"]), ref)
        try:
            ok = isinstance(json.loads(r["detail"] or "{}"), dict)
        except ValueError:
            ok = False
        c.check("setup_change detail is a JSON object", ok, ref)
        text = " ".join(str(r[k] or "") for k in ("name", "detail"))
        c.check("setup_change holds no secret", not any(p.search(text) for p in SECRET_PATTERNS), ref)
    for r in conn.execute("SELECT * FROM setup_state"):
        text = f"{r['key']} {r['value'] or ''}"
        c.check("setup_state holds no secret", not any(p.search(text) for p in SECRET_PATTERNS), f"{r['kind']} {r['root']}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", type=Path, default=default_data_dir())
    ap.add_argument("--session", help="a session id prefix: check only that session and its subagents")
    a = ap.parse_args()
    if not (a.data / "index.sqlite").exists():
        sys.exit(f"no store in {a.data}; run ingest.py first")
    conn = connect(a.data)
    files = conn.execute(
        "SELECT * FROM source_file WHERE gone_at IS NULL AND session_id LIKE ? ORDER BY file_key",
        ((a.session or "") + "%",)).fetchall()
    c = Checks()
    skipped = 0
    for f in files:
        if not Path(f["path"]).exists():
            skipped += 1
            continue
        verify_file(conn, c, f)
    if not a.session:
        verify_rollup(conn, c)
    conn.close()
    print(f"checked {len(files) - skipped} files against their originals" + (f" ({skipped} missing)" if skipped else ""))
    sys.exit(0 if c.report() else 1)


if __name__ == "__main__":
    main()
