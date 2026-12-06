#!/usr/bin/env python3
"""Drill down through the transcript store, from workflows to the stored record.

  python3 query.py opportunities                L6: every fix code can see (script, CLAUDE.md, MCP, hook, ...)
  python3 query.py opportunity mcp_server       L6: one opportunity, its evidence and the records behind it
  python3 query.py workflows                    L6: workflows with their status, newest evidence first
  python3 query.py workflow skill:/mattpocock   L6: one workflow, its qualifying rules and its runs
  python3 query.py runs --struggle              L5: runs, optionally only those with struggle
  python3 query.py run 3fbd2897@4               L5: one run, its struggle reasons and its turns
  python3 query.py tasks                        L4: repositories and branches
  python3 query.py sessions                     L4: one line per session, newest first
  python3 query.py turns 3fbd2897               L3: one line per turn of a session
  python3 query.py turn 3fbd2897#2              L2: the events of one turn, each with a ref
  python3 query.py event 3fbd2897:14            L1: one event in full (tool input and result)
  python3 query.py raw 3fbd2897:14              L1: the stored record as JSON
  python3 query.py raw 3fbd2897:14 --original   L0: the original transcript line, while it still exists
  python3 query.py errors --min-sessions 2      the same error across sessions
  python3 query.py find --status error --command "git push"
  python3 query.py changes --since 30d          changes to your setup: CLAUDE.md lines, hooks, rules, skills, model

Refs: <session> for a session, <session>@<turn> for a run, <session>#<turn> for a turn, <session>:<line> for a
record. Any unique
prefix of a session id works. A subagent's file is <session>/<agent>, e.g. 486c6138/a5223:12.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from extract import BASH_INPUT, SLASH_ARGS, SLASH_NAME, clean_prompt, summarize  # noqa: E402
from ingest import connect, default_data_dir  # noqa: E402
from turns import parse_ts  # noqa: E402

MARK = {"ok": "✓", "error": "✗", "blocked": "⊗", "rejected_by_you": "⊘", "interrupted": "■", "pending": "·"}


class Fail(Exception):
    pass


def one_line(text: str, width: int) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= width else text[: width - 1] + "…"


def local(ts: str | None, fmt: str = "%H:%M") -> str:
    t = parse_ts(ts)
    return t.astimezone().strftime(fmt) if t else "     "


def short(file_key: str) -> str:
    s, _, a = file_key.partition("/")
    return s[:8] + (f"/{a[:8]}" if a else "")


def resolve(conn, prefix: str) -> str:
    """The one file_key a session prefix (or session/agent prefix) names."""
    if "/" in prefix:
        s, a = prefix.split("/", 1)
        rows = conn.execute("SELECT file_key FROM source_file WHERE session_id LIKE ? AND agent_id LIKE ?",
                            (s + "%", a + "%")).fetchall()
    else:
        rows = conn.execute("SELECT file_key FROM source_file WHERE agent_id IS NULL AND session_id LIKE ?",
                            (prefix + "%",)).fetchall()
    if not rows:
        raise Fail(f"no session starting with {prefix!r}; try: query.py sessions")
    if len(rows) > 1:
        raise Fail(f"{prefix!r} matches {len(rows)}: " + ", ".join(short(r[0]) for r in rows[:8]))
    return rows[0][0]


def split_ref(ref: str, sep: str) -> tuple[str, int]:
    if sep not in ref:
        raise Fail(f"expected <session>{sep}<number>, got {ref!r}")
    prefix, _, n = ref.rpartition(sep)
    if not n.isdigit():
        raise Fail(f"expected a number after {sep!r} in {ref!r}")
    return prefix, int(n)


def record(conn, file_key: str, line_no: int) -> dict | None:
    row = conn.execute("SELECT payload FROM ev.record WHERE file_key = ? AND line_no = ?", (file_key, line_no)).fetchone()
    return json.loads(zlib.decompress(row[0])) if row else None


def blocks(rec: dict | None) -> list[dict]:
    return ((rec or {}).get("message") or {}).get("content") or []


def user_text(rec: dict | None) -> str:
    return "\n".join(b.get("text", "") for b in blocks(rec) if b.get("type") == "text")


def detail(conn, e: dict, width: int, cache: dict) -> str:
    """What an event said or did, read from L1 (L2 keeps no text)."""
    key = (e["file_key"], e["line_no"])
    if key not in cache:
        cache[key] = record(conn, *key)
    rec = cache[key]
    k = e["kind"]
    if k == "prompt":
        text = clean_prompt(user_text(rec))[0]
        extra = " (button)" if e.get("via_button") else ""
        return one_line(extra + " " + text if extra else text, width)
    if k == "slash":
        text = user_text(rec)
        args = SLASH_ARGS.search(text)
        return one_line(SLASH_NAME.search(text).group(1) + (" " + clean_prompt(args.group(1))[0] if args else ""), width)
    if k == "own_command":
        m = BASH_INPUT.search(user_text(rec))
        return "$ " + one_line(m.group(1) if m else "", width - 2)
    if k == "reply":
        b = blocks(rec)[e["block"]] if e["block"] < len(blocks(rec)) else {}
        return one_line(b.get("text", ""), width)
    if k == "tool_call":
        b = next((b for b in blocks(rec) if b.get("id") == e.get("tool_use_id")), {})
        out = one_line(summarize(e["tool"], b.get("input") or {}), width)
        if e.get("status") == "error":
            tmpl = conn.execute("SELECT template FROM error_template WHERE id = ?", (e.get("error_template_id"),)).fetchone()
            code = f"exit {e['exit_code']} · " if e.get("exit_code") is not None else ""
            out += f"\n{'':22}→ {code}{one_line(tmpl[0] if tmpl else '', width - 12)}" + (" (soft)" if e.get("soft_error") else "")
        elif e.get("status") in ("blocked", "rejected_by_you"):
            out += f"   [{e['status']}: {e.get('reason') or e.get('decided_by') or ''}]"
        if e.get("subagent_id"):
            out += f"   → subagent {short(e['file_key'].split('/')[0] + '/' + e['subagent_id'])}#1"
        return out
    if k == "notice":
        return f"[{e.get('origin')}]"
    if k == "interrupt":
        return "[you interrupted]"
    if k == "compaction":
        return f"[context compacted: {e.get('pre_tokens')} → {e.get('post_tokens')} tokens, {e.get('trigger')}]"
    return ""


# ---------------------------------------------------------------- commands


def cmd_sessions(conn, a) -> None:
    rows = conn.execute("SELECT * FROM session WHERE turns > 0 ORDER BY end_ts DESC LIMIT ?", (a.limit,)).fetchall()
    print(f"{'session':<9} {'last active':<16} {'runs':>4} {'turns':>5} {'calls':>5} {'errs':>4} {'soft':>4} {'blk':>3} "
          f"{'intr':>4} {'own':>3} {'subs':>4}  repo · branch · title")
    for r in rows:
        gone = " [original gone]" if r["gone"] else ""
        print(f"{short(r['file_key']):<9} {local(r['end_ts'], '%Y-%m-%d %H:%M'):<16} {r['runs']:>4} {r['turns']:>5} "
              f"{r['tool_calls']:>5} {r['errors']:>4} {r['soft_errors']:>4} {r['blocked']:>3} {r['interrupts']:>4} "
              f"{r['own_commands']:>3} {r['subagent_files']:>4}  {Path(r['repo']).name if r['repo'] else '?'} · "
              f"{r['branch'] or '?'} · {one_line(r['title'] or '', 50)}{gone}")


def cmd_tasks(conn, a) -> None:
    print(f"{'sessions':>8} {'runs':>4} {'active':>7}  {'first':<10} {'last':<10}  repository · branch")
    for r in conn.execute("SELECT * FROM task ORDER BY last_ts DESC"):
        print(f"{r['sessions']:>8} {r['runs']:>4} {r['active_s'] // 60:>5}m  {local(r['first_ts'], '%Y-%m-%d'):<10} "
              f"{local(r['last_ts'], '%Y-%m-%d'):<10}  {r['repo'] or '?'} · {r['branch'] or '?'}")


def since_ts(value: str | None) -> str:
    """A --since value as a UTC time to compare stored times with: a date or time ("2026-12-01"), or "30d"."""
    if not value:
        return ""
    m = re.fullmatch(r"\s*(\d+)\s*d\s*", value)
    if m:
        return (datetime.now(timezone.utc) - timedelta(days=int(m.group(1)))).isoformat(timespec="seconds")
    t = parse_ts(value.strip())
    if not t:
        raise Fail(f"since: {value!r} is not a date (2026-12-01) or a number of days (30d)")
    return t.astimezone(timezone.utc).isoformat(timespec="seconds") if "T" in value else value.strip()


def cmd_changes(conn, a) -> None:
    """Changes to your setup Parkho noticed (setup_change), oldest first."""
    where, params = [], []
    if a.since:
        where.append("ts >= ?")
        params.append(since_ts(a.since))
    if a.kind:
        where.append("kind = ?")
        params.append(a.kind)
    if a.scope:
        where.append("(scope = ? OR scope = ?)")
        params += [a.scope, f"repo {a.scope}"]
    rows = conn.execute("SELECT * FROM setup_change" + (" WHERE " + " AND ".join(where) if where else "")
                        + " ORDER BY ts, kind, name", params).fetchall()
    if not rows:
        print("no setup changes" + (" match" if where else " recorded yet: Parkho records them from the first digest on"))
        return
    print(f"{'when':<16} {'kind':<19} {'action':<8} {'by':<10} {'scope':<14} what")
    for r in rows:
        detail = json.loads(r["detail"] or "{}")
        what = f"{r['name']}  \"{detail['text']}\"" if detail.get("text") else r["name"]
        if r["kind"] in ("model", "claude_code_version") and detail.get("before"):
            what = f"{detail['before']} → {r['name']}"
        fix = f"  [fix {r['opportunity_key']}]" if r["opportunity_key"] else ""
        by = {"parkho_fix": "Parkho fix", "you": "you", "outside": "outside"}.get(r["source"], r["source"])
        print(f"{local(r['ts'], '%Y-%m-%d %H:%M'):<16} {r['kind']:<19} {r['action']:<8} {by:<10} {r['scope']:<14} "
              f"{one_line(what + fix, max(a.width - 72, 40))}")


def cmd_scorecard(conn, a) -> None:
    """Each change to your setup with its verdict (change_score), newest first. A fix's changes, or the lines of one
    edit, are one entry. Then Parkho's own help, with it and held back at random (help_score, holdout.py)."""
    _changes_scored(conn, a)
    if not a.change:
        import holdout
        help_lines = holdout.report(conn)
        if help_lines:
            print("\n" + "\n".join(help_lines))


def _changes_scored(conn, a) -> None:
    import scorecard
    changes = [dict(r) for r in conn.execute("SELECT * FROM setup_change ORDER BY ts DESC, id")]
    if a.change:
        changes = [c for c in changes if c["id"].startswith(a.change) or (c["opportunity_key"] or "").find(a.change) >= 0]
    groups: dict[str, list[dict]] = {}
    for c in changes:
        groups.setdefault(c["opportunity_key"] or f"{c['ts']}|{c['scope']}|{c['kind']}", []).append(c)
    if not groups:
        print("no setup changes" + (" match" if a.change else " recorded yet: Parkho records them from the first digest on"))
        return
    print("Your changes, each scored on your runs before and after it (newest first)")
    for i, (_, cs) in enumerate(groups.items()):
        if i >= a.limit:
            print(f"… {len(groups) - a.limit} older changes (scorecard with limit, or change <id>)")
            break
        c = cs[0]
        rows = {r["measure"]: dict(r) for r in conn.execute("SELECT * FROM change_score WHERE change_id = ?", (c["id"],))}
        detail = json.loads(c["detail"] or "{}")
        name = f"\"{detail['text']}\"" if detail.get("text") else c["name"]
        if c["kind"] in ("model", "claude_code_version") and detail.get("before"):
            name = f"{detail['before']} → {c['name']}"
        kind = scorecard.KIND_WORDS.get(c["kind"], c["kind"].replace("_", " "))
        head = f"{len(cs)} {kind}s {c['action']}" if len(cs) > 1 else f"{kind} {c['action']} {name}"
        by = f"Parkho fix {c['opportunity_key']}" if c["opportunity_key"] else {"you": "you", "outside": "outside"}.get(
            c["source"], c["source"])
        print(f"{local(c['ts'], '%Y-%m-%d')} · {one_line(head, 90)} · {c['scope']} · by {by} · change {c['id'][:8]}")
        if a.change:  # one fix or edit asked for: every file and line it changed
            for x in cs:
                d = json.loads(x["detail"] or "{}")
                where = d.get("file") or d.get("path") or d.get("target") or ""
                print(f"    {x['action']} {x['kind']} {x['name']}" + (f" in {where}" if where else "")
                      + (f": \"{d['text']}\"" if d.get("text") else ""))
        if c["opportunity_key"]:  # Eval 3: what the paired replay showed before the fix shipped
            import replay
            t = replay.latest_paired(conn, c["opportunity_key"])
            if t:
                print(f"    paired test before it shipped: {t['result']}: {json.loads(t['details'] or '{}').get('text', '')}")
        if not rows:
            print("    not scored yet (scored at the next refresh)")
            continue
        any_row = next(iter(rows.values()))
        nb, na = any_row["n_before"], any_row["n_after"]
        verdict = any_row["verdict"]
        broad = " · broad: every run in " + (c["scope"] if c["scope"] != "global" else "every repository") + \
            ", not only runs like the fix's" if any_row["broad"] else ""
        print(f"    {verdict} ({nb} before, {na} after){broad}")
        if any_row["note"]:
            print(f"    note: {any_row['note']}")
        for m, r in sorted(rows.items(), key=lambda kv: (kv[1]["role"] != "primary", kv[1]["role"] != "guard")):
            if r["role"] in ("primary", "guard") and (verdict != scorecard.NOT_ENOUGH or r["before"] is not None):
                label = "guard" if r["role"] == "guard" else "measure"
                print(f"    {label:<8} {scorecard.numbers(m, r, nb, na)}")


# ---------------------------------------------------------------- L5 and L6


def short_run(key: str) -> str:
    s, _, n = key.partition("@")
    return f"{s[:8]}@{n}"


def run_key_of(conn, ref: str) -> str:
    prefix, seq = split_ref(ref, "@")
    fk = resolve(conn, prefix)
    row = conn.execute("SELECT run_key FROM run_turn WHERE file_key = ? AND seq = ?", (fk, seq)).fetchone()
    if not row:
        raise Fail(f"turn {seq} of {short(fk)} is in no run (a copy of another session, or no such turn)")
    return row[0]


def request_of(conn, file_key: str, opener_line: int | None, width: int, cache: dict) -> str:
    if not opener_line:
        return ""
    e = conn.execute("SELECT * FROM event WHERE file_key = ? AND line_no = ? AND block = 0", (file_key, opener_line)).fetchone()
    return detail(conn, dict(e), width, cache) if e else ""


def reasons(text: str | None) -> str:
    return ", ".join(json.loads(text)) if text else ""


def cmd_runs(conn, a) -> None:
    where, args = [], []
    if a.session:
        where.append("session_id = ?")
        args.append(resolve(conn, a.session))
    if a.struggle:
        where.append("struggle = 1")
    rows = conn.execute(f"SELECT * FROM run {'WHERE ' + ' AND '.join(where) if where else ''} "
                        "ORDER BY start_ts DESC LIMIT ?", (*args, a.limit)).fetchall()
    cache: dict = {}
    print(f"{'run':<12} {'day':<10} {'turns':>5} {'calls':>5} {'errs':>4}  {'workflow':<16} request · struggle")
    for r in rows:
        tail = " · ".join(x for x in (request_of(conn, r["file_key"], r["opener_line"], 60, cache), reasons(r["struggle_reasons"])) if x)
        print(f"{short_run(r['run_key']):<12} {r['day']:<10} {r['turns']:>5} {r['tool_calls']:>5} {r['errors']:>4}  "
              f"{one_line(r['workflow_key'] or '-', 16):<16} {tail}")


def cmd_run(conn, a) -> None:
    key = run_key_of(conn, a.ref)
    r = conn.execute("SELECT * FROM run WHERE run_key = ?", (key,)).fetchone()
    cache: dict = {}
    print(f"run {short_run(key)} · {r['day']} · {r['active_s']}s active · {r['turns']} turn(s) · "
          f"workflow {r['workflow_key'] or 'none'}")
    print(f"  request    {request_of(conn, r['file_key'], r['opener_line'], a.width - 13, cache)}")
    print(f"  struggle   {reasons(r['struggle_reasons']) or 'none'}")
    print(f"  counts     {r['tool_calls']} calls ({r['subagent_tool_calls']} by subagents) · {r['errors']} errors "
          f"(+{r['soft_errors']} soft) · {r['blocked']} blocked · {r['rejected_by_you']} you said no · "
          f"{r['interrupts']} interrupts · {r['own_commands']} own commands · {r['asked_again']} asked again")
    for label, col, sep in (("skills", "skills", ", "), ("commands", "command_seq", " → "), ("area", "area", ", ")):
        if r[col]:
            print(f"  {label:<10} {one_line(sep.join(json.loads(r[col])), a.width - 13)}")
    if r["tools"]:
        print(f"  tools      {', '.join(f'{k} {v}' for k, v in json.loads(r['tools']).items())}")
    for tid in json.loads(r["error_templates"]) if r["error_templates"] else []:
        tmpl = conn.execute("SELECT template FROM error_template WHERE id = ?", (tid,)).fetchone()
        print(f"  error      {one_line(tmpl[0] if tmpl else '?', a.width - 13)}")
    print("  turns      (open one with: query.py turn <ref>)")
    for t in conn.execute("SELECT t.* FROM run_turn rt JOIN turn t ON t.file_key = rt.file_key AND t.seq = rt.seq "
                          "WHERE rt.run_key = ? ORDER BY t.agent_id IS NOT NULL, t.file_key, t.seq", (key,)):
        ref = f"{short(t['file_key'])}#{t['seq']}"
        who = "subagent" if t["agent_id"] else t["opened_by"]
        req = request_of(conn, t["file_key"], t["opener_line"], 60, cache)
        print(f"    {ref:<22} {local(t['start_ts'])}  {who:<8} {t['tool_calls']:>3} calls {t['errors']:>2} errors  {req}")


def workflow_key_of(conn, ref: str) -> str:
    rows = conn.execute("SELECT workflow_key FROM workflow WHERE workflow_key LIKE ? OR workflow_key LIKE ?",
                        (ref + "%", "%:" + ref + "%")).fetchall()
    if len(rows) != 1:
        raise Fail(f"{ref!r} matches {len(rows)} workflows" + (": " + ", ".join(r[0] for r in rows[:8]) if rows else ""))
    return rows[0][0]


ORDER = {"Writing a skill": 0, "Has a skill": 1, "Not worth a skill": 2, "Too early to tell": 3}


def cmd_workflows(conn, a) -> None:
    rows = sorted(conn.execute("SELECT * FROM workflow").fetchall(),
                  key=lambda w: (ORDER.get(w["status"], 9), -w["score"], -w["runs"]))
    cache: dict = {}
    print(f"{'status':<18} {'runs':>4} {'days':>4} {'strug':>5} {'med.active':>10} {'score':>6}  workflow · first request")
    for w in rows:
        first = conn.execute("SELECT r.file_key, r.opener_line FROM workflow_run wr JOIN run r ON r.run_key = wr.run_key "
                             "WHERE wr.workflow_key = ? ORDER BY r.start_ts LIMIT 1", (w["workflow_key"],)).fetchone()
        req = request_of(conn, first["file_key"], first["opener_line"], 50, cache) if first else ""
        print(f"{w['status']:<18} {w['runs']:>4} {w['days']:>4} {w['struggle_runs']:>5} {w['median_active_s']:>9}s "
              f"{w['score']:>6.2f}  {w['workflow_key']} · {req}")


def cmd_opportunities(conn, a) -> None:
    where, args = [], []
    if a.type:
        where.append("fix_type = ?")
        args.append(a.type)
    if a.qualifying:
        where.append("o.qualifies = 1")
    if not getattr(a, "include_decided", False):
        where.append("(d.decision IS NULL OR d.decision = 'dismissed')")  # applied and "never" stay out
    rows = conn.execute(f"SELECT o.*, d.decision FROM opportunity o LEFT JOIN decision d USING (opportunity_key) "
                        f"{'WHERE ' + ' AND '.join(where) if where else ''} "
                        "ORDER BY o.qualifies DESC, o.runs DESC, o.occurrences DESC", args).fetchall()
    print(f"{'#':>2} {'status':<18} {'fix':<14} {'signal':<21} {'repo':<18} {'runs':>4} {'sess':>4} {'days':>4} "
          f"{'times':>5}  key · what code saw")
    for i, o in enumerate(rows, 1):
        decided = f" [{o['decision']}]" if o["decision"] else ""
        print(f"{i:>2} {o['status']:<18} {o['fix_type']:<14} {o['signal']:<21} {repo_of(conn, o)[:18]:<18} {o['runs']:>4} "
              f"{o['sessions']:>4} {o['days']:>4} {o['occurrences']:>5}  {o['opportunity_key']}{decided} · "
              f"{one_line(o['summary'], a.width - 109)}")
        if o["qualifies"]:  # enough to show the row without opening it
            print(f"{'':>6}saw    {one_line(o['summary'], 400)}")
            print(f"{'':>6}fix    {o['fix']} · {where_of(conn, o)}")
            for m in json.loads(o["also"]) if o["also"] else []:
                print(f"{'':>6}also   {m['key']} · {one_line(m['summary'], 200)}")
            for c in candidates_of(conn, o):
                print(f"{'':>6}public {c}")


def candidates_of(conn, o) -> list[str]:
    """A public_skill row's public skills, best first: name, kind, whether it runs code, room in your listing."""
    if o["fix_type"] != "public_skill":
        return []
    import catalog
    entries = catalog.by_id(catalog.load(conn))
    out = []
    for c in conn.execute("SELECT * FROM opportunity_candidate WHERE opportunity_key = ? ORDER BY rank",
                          (o["opportunity_key"],)):
        e = entries.get(c["entry_id"])
        if not e:
            continue  # gone from the catalog since the rows were built
        runs_code = "runs code" if c["class"] == "runs_code" else "text only"
        tight = " · your skill listing is nearly full: add it name-only" if c["room"] == "tight" else ""
        out.append(f"{c['rank']}. {catalog.label(e)} [{c['entry_id']}] · {catalog.publisher(e)} · {runs_code}"
                   f" · matched {', '.join(v for vs in json.loads(c['matched_on']).values() for v in vs)}{tight}")
    return out


def repos_of(conn, o) -> list[str]:
    """The repositories a row's runs happened in (runs outside any repository leave none)."""
    keys = json.loads(o["run_keys"])
    return sorted({r[0] for r in conn.execute(
        f"SELECT DISTINCT repo FROM run WHERE repo IS NOT NULL AND run_key IN ({', '.join('?' * len(keys))})", keys)})


def repo_of(conn, o) -> str:
    """The repository a row's fix belongs to: its folder name; "global" when the fix goes in your own ~/.claude
    because the row was seen in more than one repository; "-" when its runs were in no repository."""
    if o["scope"] == "repo":
        return Path(o["repo"]).name if o["repo"] else "-"
    repos = repos_of(conn, o)
    return Path(repos[0]).name if len(repos) == 1 else ("global" if repos else "-")


def where_of(conn, o) -> str:
    """Where a row's fix goes, in words: a repository, every repository it was seen in, or a workflow."""
    if o["scope"] == "workflow" and o["workflow_key"]:
        return f"workflow {o['workflow_key']}"
    if o["scope"] == "repo":
        return f"repo {Path(o['repo']).name} ({o['repo']})" if o["repo"] else "repo unknown"
    repos = repos_of(conn, o)
    return f"global: seen in {', '.join(Path(r).name for r in repos)}" if repos else "global"


def cmd_opportunity(conn, a) -> None:
    rows = conn.execute("SELECT * FROM opportunity WHERE opportunity_key LIKE ? OR opportunity_key LIKE ?",
                        (a.ref + "%", "%" + a.ref + "%")).fetchall()
    if len(rows) != 1:
        raise Fail(f"{a.ref!r} matches {len(rows)} opportunities" + (": " + ", ".join(r[0] for r in rows[:8]) if rows else ""))
    o = rows[0]
    print(f"{o['opportunity_key']} · {o['fix_type']} · {o['status']}")
    print(f"  saw        {o['summary']}")
    print(f"  fix        {o['fix']}")
    print(f"  where      {where_of(conn, o)}")
    if o["workflow_key"] and o["scope"] != "workflow":
        print(f"  workflow   {o['workflow_key']}")
    for m in json.loads(o["also"]) if o["also"] else []:
        print(f"  also       {m['key']} · {m['summary']}  (same runs, same cause: merged into this row)")
    for c in candidates_of(conn, o):
        print(f"  public     {c}")
    print(f"  evidence   {o['runs']} runs in {o['sessions']} sessions on {o['days']} days · {o['occurrences']} times · "
          f"{local(o['first_ts'], '%Y-%m-%d')} to {local(o['last_ts'], '%Y-%m-%d')}")
    print(f"  rules      {'all met' if o['qualifies'] else 'not met: ' + reasons(o['unmet'])}")
    cache: dict = {}
    print("  runs       (open one with: query.py run <ref>)")
    for rk in json.loads(o["run_keys"]):
        r = conn.execute("SELECT * FROM run WHERE run_key = ?", (rk,)).fetchone()
        if r:
            print(f"    {short_run(rk):<12} {r['day']}  {request_of(conn, r['file_key'], r['opener_line'], 70, cache)}")
    print("  records    (open one with: query.py event <ref>)")
    for ref in json.loads(o["refs"])[:10]:
        fk, _, line = ref.rpartition(":")
        e = conn.execute("SELECT * FROM event WHERE file_key = ? AND line_no = ? AND kind != 'usage' ORDER BY block LIMIT 1",
                         (fk, int(line))).fetchone()
        text = detail(conn, dict(e), a.width - 30, cache) if e else ""
        print(f"    {short(fk) + ':' + line:<22} {text}")


def cmd_workflow(conn, a) -> None:
    key = workflow_key_of(conn, a.ref)
    w = conn.execute("SELECT * FROM workflow WHERE workflow_key = ?", (key,)).fetchone()
    print(f"workflow {key} · {w['status']} · grouped by {w['grouped_by']}")
    print(f"  evidence   {w['runs']} runs in {w['sessions']} sessions on {w['days']} days · "
          f"{local(w['first_ts'], '%Y-%m-%d')} to {local(w['last_ts'], '%Y-%m-%d')}")
    print(f"  struggle   {w['struggle_runs']} of {w['runs']} runs · pasted help in {w['help_runs']}")
    print(f"  size       median {w['median_active_s']}s active, {w['median_tool_calls']:g} tool calls per run · "
          f"{w['runs_per_week']:g} runs a week · score {w['score']:g}")
    if w["top_commands"]:
        print(f"  commands   {', '.join(json.loads(w['top_commands']))}")
    for tid in json.loads(w["shared_errors"]) if w["shared_errors"] else []:
        tmpl = conn.execute("SELECT template FROM error_template WHERE id = ?", (tid,)).fetchone()
        print(f"  error      in 2+ runs: {one_line(tmpl[0] if tmpl else '?', a.width - 24)}")
    print(f"  rules      {'all met' if w['qualifies'] else 'not met: ' + reasons(w['unmet'])}")
    print("  runs       (open one with: query.py run <ref>)")
    cache: dict = {}
    for r in conn.execute("SELECT r.*, wr.linked_by FROM workflow_run wr JOIN run r ON r.run_key = wr.run_key "
                          "WHERE wr.workflow_key = ? ORDER BY r.start_ts", (key,)):
        req = request_of(conn, r["file_key"], r["opener_line"], 50, cache)
        print(f"    {short_run(r['run_key']):<12} {r['day']}  {r['tool_calls']:>4} calls {r['errors']:>3} errors  "
              f"{'struggle' if r['struggle'] else '        '}  {req}")


def cmd_turns(conn, a) -> None:
    fk = resolve(conn, a.ref)
    cache: dict = {}
    print(f"{'turn':<12} {'time':<5} {'opened':<7} {'calls':>5} {'errs':>4} {'soft':>4} {'blk':>3} {'intr':>4} "
          f"{'own':>3}  request · skills · commands")
    for t in conn.execute("SELECT * FROM turn WHERE file_key = ? ORDER BY seq", (fk,)).fetchall():
        opener = conn.execute("SELECT * FROM event WHERE file_key = ? AND line_no = ? AND block = 0",
                              (fk, t["opener_line"])).fetchone() if t["opener_line"] else None
        request = detail(conn, dict(opener), 60, cache) if opener else ""
        skills = ", ".join(json.loads(t["skills"])) if t["skills"] else ""
        cmds = " → ".join(json.loads(t["command_seq"])[:6]) if t["command_seq"] else ""
        again = f" [asked again, like #{t['asked_again_of']}]" if t["asked_again_of"] else ""
        tail = " · ".join(x for x in (request + again, skills, cmds) if x)
        print(f"{short(fk) + '#' + str(t['seq']):<12} {local(t['start_ts']):<5} {t['opened_by']:<7} {t['tool_calls']:>5} "
              f"{t['errors']:>4} {t['soft_errors']:>4} {t['blocked']:>3} {t['interrupts']:>4} {t['own_commands']:>3}  {tail}")


def cmd_turn(conn, a) -> None:
    prefix, seq = split_ref(a.ref, "#")
    fk = resolve(conn, prefix)
    t = conn.execute("SELECT * FROM turn WHERE file_key = ? AND seq = ?", (fk, seq)).fetchone()
    if not t:
        raise Fail(f"no turn {seq} in {short(fk)}")
    print(f"turn {short(fk)}#{seq} · {local(t['start_ts'], '%Y-%m-%d %H:%M')} · {t['active_s']}s active · "
          f"{t['tool_calls']} calls, {t['errors']} errors (+{t['soft_errors']} soft), "
          f"{t['same_call_failed_again']} same call failed again, {t['same_error_again']} same error again, "
          f"{t['blocked']} blocked, {t['interrupts']} interrupts, {t['own_commands']} own commands")
    print("✓ ok  ✗ error  ⊗ blocked by a rule  ⊘ you said no  ■ interrupted  · no result yet\n")
    cache: dict = {}
    for e in conn.execute("SELECT * FROM event WHERE file_key = ? AND turn_seq = ? AND kind NOT IN ('usage', 'turn_end') "
                          "ORDER BY line_no, block", (fk, seq)).fetchall():
        e = dict(e)
        who = {"prompt": "you", "slash": "you", "own_command": "you", "interrupt": "you", "reply": "agent",
               "notice": "notice", "compaction": "—"}.get(e["kind"], f"{MARK.get(e.get('status'), '?')} {e.get('tool')}")
        ref = f"{short(fk)}:{e['line_no']}"
        print(f"{ref:<14} {local(e['ts'])}  {one_line(who, 14):<14} {detail(conn, e, a.width, cache)}")


def cmd_event(conn, a) -> None:
    prefix, line = split_ref(a.ref, ":")
    fk = resolve(conn, prefix)
    events = conn.execute("SELECT * FROM event WHERE file_key = ? AND line_no = ? AND kind != 'usage' ORDER BY block",
                          (fk, line)).fetchall()
    if not events:
        rec = record(conn, fk, line)
        raise Fail(f"no event at {short(fk)}:{line}" + (f" (the record is a {rec.get('type')}; try raw)" if rec else ""))
    rec = record(conn, fk, line)
    for e in map(dict, events):
        where = f"copy of {short(e['copied_from'])}, not counted here" if e.get("copied_from") else f"turn #{e['turn_seq']}"
        print(f"{short(fk)}:{line} · {e['kind']}{' · ' + e['tool'] if e.get('tool') else ''} · {where} · "
              f"{local(e['ts'], '%Y-%m-%d %H:%M:%S')}")
        if e["kind"] == "tool_call":
            b = next((b for b in blocks(rec) if b.get("id") == e.get("tool_use_id")), {})
            status = e.get("status") + (f" (exit {e['exit_code']})" if e.get("exit_code") is not None else "")
            status += " · soft: exit 1 with no error words" if e.get("soft_error") else ""
            who = "blocked by" if e.get("status") in ("blocked", "rejected_by_you") else "allowed by"
            print(f"  status     {status}" + (f" · {who} {e['decided_by']}" if e.get("decided_by") else "")
                  + (f" · reason {e['reason']}" if e.get("reason") else ""))
            if e.get("error_template_id"):
                tmpl, n = conn.execute(
                    "SELECT et.template, count(DISTINCT x.session_id) FROM error_template et "
                    "JOIN event x ON x.error_template_id = et.id WHERE et.id = ?", (e["error_template_id"],)).fetchone()
                print(f"  error      {tmpl}   (this error appears in {n} session(s))")
            if e.get("duration_ms") is not None:
                print(f"  duration   {e['duration_ms'] / 1000:.1f}s")
            if e.get("paths"):
                print(f"  paths      {', '.join(json.loads(e['paths']))}")
            print(f"  input      (L1 line {line}, {b.get('_input_chars')} chars originally)")
            print("    " + json.dumps(b.get("input"), indent=2, ensure_ascii=False).replace("\n", "\n    "))
            if e.get("result_line"):
                res = next((x for x in blocks(record(conn, fk, e["result_line"]))
                            if x.get("tool_use_id") == e.get("tool_use_id")), {})
                print(f"  result     (L1 line {e['result_line']}, {res.get('_chars')} chars originally)")
                print("    " + (res.get("content") or "").replace("\n", "\n    "))
            if e.get("subagent_id"):
                print(f"  subagent   query.py turns {short(fk.split('/')[0] + '/' + e['subagent_id'])}")
        elif e["kind"] in ("prompt", "slash", "own_command"):
            print("  " + user_text(rec).replace("\n", "\n  "))
        elif e["kind"] == "reply":
            print("  " + (blocks(rec)[e["block"]].get("text") or "").replace("\n", "\n  "))
        print()
    print(f"next: query.py raw {short(fk)}:{line}   (stored record)   ·   add --original for the transcript line")


def cmd_raw(conn, a) -> None:
    prefix, line = split_ref(a.ref, ":")
    fk = resolve(conn, prefix)
    if not a.original:
        rec = record(conn, fk, line)
        if rec is None:
            raise Fail(f"no stored record at {short(fk)}:{line} (only user, assistant, system and title records are kept)")
        print(json.dumps(rec, indent=2, ensure_ascii=False))
        return
    src = conn.execute("SELECT path, gone_at FROM source_file WHERE file_key = ?", (fk,)).fetchone()
    path = Path(src["path"])
    if src["gone_at"] or not path.exists():
        raise Fail(f"the original is gone ({src['gone_at'] or 'file missing'}); the stored record is all that is left")
    with path.open("rb") as fh:
        for i, raw in enumerate(fh, 1):
            if i == line:
                print("# original transcript line: not trimmed and not redacted", file=sys.stderr)
                print(json.dumps(json.loads(raw), indent=2, ensure_ascii=False))
                return
    raise Fail(f"{path} has fewer than {line} lines")


def cmd_errors(conn, a) -> None:
    rows = conn.execute(
        """SELECT et.id, et.template, count(*) AS n, count(DISTINCT e.session_id) AS sessions,
                  sum(CASE WHEN e.soft_error = 1 THEN 1 ELSE 0 END) AS soft, max(e.ts) AS last,
                  min(e.file_key || ':' || e.line_no) AS example
           FROM event e JOIN error_template et ON et.id = e.error_template_id
           WHERE e.copied_from IS NULL
           GROUP BY et.id HAVING sessions >= ? ORDER BY sessions DESC, n DESC LIMIT ?""",
        (a.min_sessions, a.limit)).fetchall()
    print(f"{'sessions':>8} {'times':>5} {'soft':>4}  {'last seen':<16} {'example':<14} error")
    for r in rows:
        fk, _, ln = r["example"].rpartition(":")
        print(f"{r['sessions']:>8} {r['n']:>5} {r['soft']:>4}  {local(r['last'], '%Y-%m-%d %H:%M'):<16} "
              f"{short(fk) + ':' + ln:<14} {one_line(r['template'], a.width - 52)}")


def cmd_find(conn, a) -> None:
    where, args = ["kind = 'tool_call'", "copied_from IS NULL"], []
    for col, val, op in (("tool", a.tool, "="), ("status", a.status, "="), ("skill", a.skill, "="),
                         ("command_class", a.command, "LIKE")):
        if val:
            where.append(f"{col} {op} ?")
            args.append(val if op == "=" else f"%{val}%")
    if a.session:
        where.append("file_key = ?")
        args.append(resolve(conn, a.session))
    rows = conn.execute(f"SELECT * FROM event WHERE {' AND '.join(where)} ORDER BY ts DESC LIMIT ?",
                        (*args, a.limit)).fetchall()
    cache: dict = {}
    for e in map(dict, rows):
        ref = f"{short(e['file_key'])}:{e['line_no']}"
        print(f"{ref:<14} {local(e['ts'], '%m-%d %H:%M')}  {MARK.get(e['status'], '?')} {e['tool']:<10} "
              f"{detail(conn, e, a.width - 40, cache)}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", type=Path, default=default_data_dir())
    ap.add_argument("--width", type=int, default=140)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("opportunities"); p.add_argument("--type"); p.add_argument("--qualifying", action="store_true")
    p.add_argument("--include-decided", action="store_true", dest="include_decided")
    p = sub.add_parser("opportunity"); p.add_argument("ref")
    p = sub.add_parser("workflows")
    p = sub.add_parser("workflow"); p.add_argument("ref")
    p = sub.add_parser("runs"); p.add_argument("--session"); p.add_argument("--struggle", action="store_true")
    p.add_argument("--limit", type=int, default=30)
    p = sub.add_parser("run"); p.add_argument("ref")
    p = sub.add_parser("tasks")
    p = sub.add_parser("sessions"); p.add_argument("--limit", type=int, default=25)
    p = sub.add_parser("turns"); p.add_argument("ref")
    p = sub.add_parser("turn"); p.add_argument("ref")
    p = sub.add_parser("event"); p.add_argument("ref")
    p = sub.add_parser("raw"); p.add_argument("ref"); p.add_argument("--original", action="store_true")
    p = sub.add_parser("errors"); p.add_argument("--min-sessions", type=int, default=1); p.add_argument("--limit", type=int, default=30)
    p = sub.add_parser("changes"); p.add_argument("--since"); p.add_argument("--kind"); p.add_argument("--scope")
    p = sub.add_parser("scorecard"); p.add_argument("--change"); p.add_argument("--limit", type=int, default=20)
    p = sub.add_parser("find")
    for flag in ("--tool", "--status", "--skill", "--command", "--session"):
        p.add_argument(flag)
    p.add_argument("--limit", type=int, default=30)
    a = ap.parse_args()
    if not (a.data / "index.sqlite").exists():
        sys.exit(f"no store in {a.data}; run ingest.py first")
    conn = connect(a.data)
    try:
        globals()[f"cmd_{a.cmd}"](conn, a)
    except Fail as e:
        sys.exit(str(e))
    except BrokenPipeError:
        pass


if __name__ == "__main__":
    main()
