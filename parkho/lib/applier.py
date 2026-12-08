"""Drafted fixes as exact changes to one file (#15): where a draft may go, its diff, and applying or undoing it.

A draft (lab.py) names a fix type, a target and the text. Parkho writes only text files of your setup or your
repository, and never a Claude Code settings file:
  claude_md, use_what_you_have   a CLAUDE.md, CLAUDE.local.md or AGENTS.md in the repository or ~/.claude: the text is
                                 appended
  skill, skill_edit              <repo or ~/.claude>/.claude/skills/<name>/SKILL.md (in ~/.claude: skills/<name>/...)
  slash_command                  .../commands/<name>.md
  subagent                       .../agents/<name>.md
  script                         a file inside the repository, outside .git and .claude
Anything else is refused, and the developer uses /parkho:apply-fix as before.

`/parkho:apply <key>` (the MCP tool `apply`) writes exactly the stored diff: no model is called at that point. Before it
writes, the target's content is kept under <store>/undo/, so `/parkho:apply <key> undo` puts it back. If the file
changed since drafting and the diff no longer applies, nothing is written and the developer is sent to
/parkho:apply-fix. The decision is recorded as apply-fix records it (record_decision, shared with the MCP `decide`).
Standard library only.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

import claude_setup
from offers import DRAFTABLE  # noqa: F401 (the fix types it writes; offers.py keeps the list for hooks)

APPEND_TYPES = {"claude_md", "use_what_you_have"}
INSTRUCTION_FILES = {"CLAUDE.md", "CLAUDE.local.md", "AGENTS.md"}
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


class Refused(Exception):
    """A draft Parkho will not write, or a change it cannot make now. The message says why, in plain words."""


class Stale(Refused):
    """The file changed since drafting and the diff no longer applies."""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sha(text: str | None) -> str | None:
    return None if text is None else hashlib.sha1(text.encode()).hexdigest()


# ---------------------------------------------------------------- where a draft may go


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def resolve_target(fix_type: str, target: str, repo: str | None) -> Path:
    """The absolute path a draft writes, or Refused."""
    if fix_type not in DRAFTABLE:
        raise Refused(f"a {fix_type or 'fix'} is not written by /parkho:apply; use /parkho:apply-fix")
    raw = str(target or "").strip()
    if not raw:
        raise Refused("the draft names no file")
    home = claude_setup.home()
    p = Path(raw)
    if raw.startswith("~"):
        p = home / raw.lstrip("~").lstrip("/")
    elif not p.is_absolute():
        if not repo:
            raise Refused("the draft names a relative path and the opportunity has no repository")
        p = Path(repo) / p
    p = Path(_norm(p))
    roots = [Path(_norm(Path(repo)))] if repo else []
    user = Path(_norm(home / ".claude"))
    if not any(_inside(p, r) for r in roots + [user]):
        raise Refused(f"{p} is outside the repository and ~/.claude")
    parts = p.parts
    if ".git" in parts or (_inside(p, user) and "plugins" in p.relative_to(user).parts):
        raise Refused(f"{p} is inside .git or a plugin's folder")
    if p.suffix == ".json" or p.name.startswith("settings"):
        raise Refused(f"{p.name}: Parkho never edits Claude Code settings files; use /parkho:apply-fix")
    if fix_type in APPEND_TYPES:
        ok = p.name in INSTRUCTION_FILES
    elif fix_type in ("skill", "skill_edit"):
        ok = p.name == "SKILL.md" and len(parts) >= 3 and parts[-3] == "skills" and bool(NAME.fullmatch(parts[-2]))
    elif fix_type == "slash_command":
        ok = p.suffix == ".md" and parts[-2] == "commands" and bool(NAME.fullmatch(p.stem))
    elif fix_type == "subagent":
        ok = p.suffix == ".md" and parts[-2] == "agents" and bool(NAME.fullmatch(p.stem))
    else:  # script
        ok = bool(roots) and _inside(p, roots[0]) and ".claude" not in p.relative_to(roots[0]).parts
    if not ok:
        raise Refused(f"{p} is not where a {fix_type} goes")
    return p


def _norm(p: Path) -> str:
    """The path with .. resolved and symlinks of its existing part followed (/var and /private/var agree)."""
    import os
    p = Path(os.path.normpath(str(p)))
    existing = p
    rest: list[str] = []
    while not existing.exists() and existing != existing.parent:
        rest.insert(0, existing.name)
        existing = existing.parent
    return str(existing.resolve().joinpath(*rest))


def read(path: Path) -> str | None:
    return path.read_text(errors="replace") if path.is_file() else None


def new_content(fix_type: str, before: str | None, text: str) -> str:
    text = text.strip("\n") + "\n"
    if fix_type in APPEND_TYPES and before:
        return before.rstrip("\n") + "\n\n" + text if before.strip() else text
    return text


# ---------------------------------------------------------------- what the draft repeats or contradicts


def _key(line: str) -> str:
    return " ".join(line.lower().split()).strip("-*• ")


def _tokens(line: str) -> set[str]:
    """The code a line names: its `backticked` spans, each command's first two words."""
    out = set()
    for span in re.findall(r"`([^`]+)`", line):
        for part in re.split(r"&&|\|\||;|\|", span):
            words = part.split()
            if words:
                out.add(" ".join(words[:2]).lower())
    return out


def check(fix_type: str, before: str | None, after: str, text: str, path: Path) -> tuple[str, list[str], str | None]:
    """(status, conflicts, note): duplicate when the setup has it already; a conflict is a line already there that
    names the same code but says something else."""
    if before == after:
        return "duplicate", [], f"{path} already has it"
    if fix_type in APPEND_TYPES:
        have = {_key(x) for x in (before or "").splitlines() if x.strip()}
        new = [x for x in text.splitlines() if x.strip()]
        if new and all(_key(x) in have for x in new):
            return "duplicate", [], f"{path} already has these lines"
        names = set().union(*(_tokens(x) for x in new)) if new else set()
        conflicts = [f"{path.name}:{i}: {x.strip()}" for i, x in enumerate((before or "").splitlines(), 1)
                     if x.strip() and _key(x) not in {_key(y) for y in new} and _tokens(x) & names]
        return "ready", conflicts, None
    if before is not None:
        return "ready", [f"replaces what is in {path} now"], None
    return "ready", [], None


ITEM_KINDS = {"skill": ("skill",), "skill_edit": ("skill",), "slash_command": ("skill", "command"),
              "subagent": ("agent",)}


def _item_name(fix_type: str, path: Path) -> str:
    return path.parent.name if path.name == "SKILL.md" else path.stem


def setup_check(conn, fix_type: str, text: str, path: Path, repo: str | None) -> tuple[str | None, list[str]]:
    """Beyond the target file, the rest of your setup as the last digest saw it (setup_state, installed): (why it is a
    duplicate, or None; conflicts). A CLAUDE.md line already in another CLAUDE.md of its scope or your global one is a
    duplicate; a line there naming the same code, or a permission rule that denies a command the line names, is a
    conflict; a skill, command or agent of the same name somewhere else is a conflict (one would shadow the other)."""
    import setup_changes as sc
    roots = [sc.GLOBAL] + ([str(repo)] if repo else [])
    marks = ",".join("?" * len(roots))
    target = _norm(path)
    conflicts: list[str] = []
    if fix_type in APPEND_TYPES:
        new = [x for x in text.splitlines() if x.strip()]
        mine = {sc.h(sc._norm(x)) for x in new}
        names = set().union(*(_tokens(x) for x in new)) if new else set()
        have: dict[str, list[str]] = {}
        for key, value in conn.execute(f"SELECT key, value FROM setup_state WHERE kind = 'claude_md_line' AND key != '' "
                                       f"AND root IN ({marks})", roots):
            file, _, line = key.partition("\t")
            if _norm(Path(file)) == target:
                continue  # the target file itself: check() above
            have.setdefault(line, []).append(file)
            if line not in mine and value and _tokens(value) & names:
                conflicts.append(f"{_short(file)}: {value}")
        if mine and all(h in have for h in mine):
            return f"{', '.join(sorted({_short(f) for h in mine for f in have[h]}))} already has it", []
        for key in (r[0] for r in conn.execute(f"SELECT key FROM setup_state WHERE kind = 'permission' "
                                               f"AND root IN ({marks})", roots)):
            file, kind, rule = (key.split("\t", 2) + ["", ""])[:3]
            if kind != "deny" or not (rule.startswith("Bash(") and rule.endswith(")")):
                continue
            denied = " ".join(rule[5:-1].removesuffix("*").removesuffix(":").split()).lower()
            if denied and any(n.startswith(denied) or denied.startswith(n) for n in names):
                conflicts.append(f"{_short(file)}: your permission rule denies {rule}, which this line asks Claude "
                                 "to run")
    kinds = ITEM_KINDS.get(fix_type)
    if kinds and fix_type != "skill_edit":
        name = _item_name(fix_type, path)
        for r in conn.execute(f"SELECT kind, source, path FROM installed WHERE name = ? AND removed_at IS NULL AND kind "
                              f"IN ({','.join('?' * len(kinds))})", (name, *kinds)):
            if not r["path"] or _norm(Path(r["path"])) not in (target, _norm(path.parent)):
                conflicts.append(f"a {r['kind']} named {name} already exists ({r['source']}): one would hide the other")
    return None, conflicts


def _short(file: str) -> str:
    home = str(claude_setup.home())
    return "~" + file[len(home):] if file.startswith(home + "/") else file


# ---------------------------------------------------------------- the diff


def make_diff(path: Path, before: str | None, after: str) -> str:
    a = (before or "").splitlines()
    return "\n".join(difflib.unified_diff(a, after.splitlines(), "/dev/null" if before is None else str(path),
                                          str(path), lineterm="")) + "\n"


def patch(current: str | None, diff: str) -> str:
    """The file after the stored diff, applied to what is there now, or Stale."""
    lines = diff.splitlines()
    new_file = bool(lines) and lines[0] == "--- /dev/null"
    if new_file and current is not None:
        raise Stale("the file now exists, and the draft was for a new file")
    if not new_file and current is None:
        raise Stale("the file is gone")
    cur = (current or "").splitlines()
    hunks: list[tuple[int, list[str]]] = []
    for line in lines[2:]:
        m = HUNK.match(line)
        if m:
            hunks.append((int(m.group(1)), []))
        elif hunks and line[:1] in (" ", "-", "+"):
            hunks[-1][1].append(line)
        elif hunks and line == "":
            hunks[-1][1].append(" ")
    shift = 0
    for start, body in hunks:
        old = [x[1:] for x in body if x[0] in " -"]
        new = [x[1:] for x in body if x[0] in " +"]
        at = max(0, start - 1 + shift) if old else max(0, start + shift)
        if cur[at:at + len(old)] != old:
            found = [i for i in range(len(cur) - len(old) + 1) if cur[i:i + len(old)] == old] if old else []
            if len(found) != 1:
                raise Stale("the lines around the change are no longer there")
            at = found[0]
        cur[at:at + len(old)] = new
        shift += len(new) - len(old)
    return "\n".join(cur) + "\n"


# ---------------------------------------------------------------- decisions (shared with the MCP `decide`)


def snapshot(row, predicted: float | None = None) -> str:
    """What the scorecard needs to find runs like these after the fix, when the row itself is long gone, and the
    step-ins a month the forecast said it would spare (scorecard compares it with what happened, #17)."""
    out = {"signal": row["signal"], "subject": row["subject"], "repo": row["repo"],
           "run_keys": json.loads(row["run_keys"]) if isinstance(row["run_keys"], str) else row["run_keys"]}
    if predicted is not None:
        out["forecast_step_ins_month"] = predicted
    return json.dumps(out)


def forecast_step_ins(conn, key: str) -> float | None:
    """The forecast's middle step-ins gain a month for an opportunity, when there is one (forecast.py)."""
    try:
        row = conn.execute("SELECT step_ins_mid FROM fix_forecast WHERE opportunity_key = ?", (key,)).fetchone()
    except Exception:  # noqa: BLE001 (an older store)
        return None
    return float(row[0]) if row and row[0] is not None else None


def record_decision(conn, key: str, decision: str, fix_type: str | None, target: str | None, note: str | None,
                    opportunity: dict | None) -> None:
    """Records what you decided about an opportunity, as apply-fix does; `opportunity` is the row (or the draft's
    copy of it), snapshotted when applied."""
    conn.execute("INSERT OR REPLACE INTO decision (opportunity_key, decision, fix_type, target, note, ts, opportunity) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?)",
                 (key, decision, fix_type or (opportunity or {}).get("fix_type"), target, note, now(),
                  snapshot(opportunity, forecast_step_ins(conn, key))
                  if decision == "applied" and opportunity else None))


# ---------------------------------------------------------------- apply and undo


def latest(conn, ref: str):
    """The newest draft whose key matches ref (a key or any part of it), or Refused."""
    ref = str(ref or "").strip()
    if not ref:
        raise Refused("name a fix: /parkho:apply <key>")
    keys = [r[0] for r in conn.execute("SELECT DISTINCT opportunity_key FROM fix_draft WHERE opportunity_key LIKE ?",
                                       (f"%{ref}%",))]
    if len(keys) != 1:
        raise Refused(f"{ref!r} matches {len(keys)} drafted fixes" + (": " + ", ".join(keys[:8]) if keys else
                      f"; /parkho:apply-fix {ref} drafts one now"))
    return conn.execute("SELECT * FROM fix_draft WHERE opportunity_key = ? ORDER BY version DESC LIMIT 1",
                        (keys[0],)).fetchone()


def undo_dir(data: Path, d) -> Path:
    return data / "undo" / f"{hashlib.sha1(d['opportunity_key'].encode()).hexdigest()[:12]}-v{d['version']}"


def apply(conn, data: Path, d) -> str:
    """Writes the draft's stored diff to its target, keeping an undo copy, and records the decision. Returns the
    path written. Refused / Stale when it cannot."""
    if d["status"] != "ready" or not d["diff"]:
        raise Refused(f"this draft is {d['status']}: {d['note'] or 'nothing to apply'}")
    if d["applied_ts"]:
        raise Refused(f"already applied on {d['applied_ts'][:10]}; /parkho:apply {d['opportunity_key']} undo takes it out")
    opp = json.loads(d["opportunity"])
    fix = json.loads(d["fix"])
    path = resolve_target(fix.get("fix_type"), d["target"], opp.get("repo"))  # checked again: never trust the row
    if str(path) != d["target"]:
        raise Refused("the stored target does not match the draft")
    before = read(path)
    after = patch(before, d["diff"])
    keep = undo_dir(data, d)
    keep.mkdir(parents=True, exist_ok=True)
    (keep / "meta.json").write_text(json.dumps({"path": str(path), "existed": before is not None,
                                                "after_sha": sha(after), "ts": now()}))
    if before is not None:
        (keep / "before").write_text(before)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(after)
    if fix.get("fix_type") == "script" and after.startswith("#!"):
        path.chmod(0o755)
    conn.execute("UPDATE fix_draft SET applied_ts = ?, undo = ? WHERE opportunity_key = ? AND version = ?",
                 (now(), str(keep), d["opportunity_key"], d["version"]))
    record_decision(conn, d["opportunity_key"], "applied", fix.get("fix_type"), str(path),
                    "applied with /parkho:apply", opp)
    return str(path)


def act(conn, data: Path, d, ref: str, action: str, surface: str) -> tuple[bool, str, str | None]:
    """Your answer to a drafted fix, as /parkho:apply (surface "apply") and the band's buttons (surface "band", via
    lib/card.py) both make it: apply, not_now, never, undo, or a 2-week trial (#19): trial, keep, drop. Returns (done,
    what to tell you, the path written)."""
    import offers
    import trials
    key = d["opportunity_key"]
    t = trials.of_key(conn, key)
    if t and t["status"] == "active" and action in ("apply", "never"):
        action = "keep" if action == "apply" else "drop"  # a fix on trial: Apply keeps it, Never drops it
    if action == "apply":
        try:
            path = apply(conn, data, d)
        except Stale as e:
            return False, (f"Not applied: {e}. The file changed since the fix was drafted and the change no longer "
                           f"fits, so nothing was written. Run /parkho:apply-fix {ref} to draft it again with you."), None
        except Refused as e:
            return False, f"Not applied: {e}.", None
        offers.answer(conn, key, ref, surface, "applied")
        return True, (f"applied: {path} (the exact change shown). Undo with /parkho:apply {ref} undo. Parkho scores it "
                      "on your next runs like these; check-opportunities shows its verdict under Your changes."), path
    if action == "not_now":
        offers.answer(conn, key, ref, surface, "not_now")
        return True, f"not now: {key} is not offered again for 7 days. /parkho:apply {ref} still works meanwhile.", None
    if action == "never":
        row = conn.execute("SELECT * FROM opportunity WHERE opportunity_key = ?", (key,)).fetchone()
        record_decision(conn, key, "never", json.loads(d["fix"] or "{}").get("fix_type"), None,
                        "declined with /parkho:apply" if surface == "apply" else "declined on Parkho's band",
                        dict(row) if row else json.loads(d["opportunity"]))
        offers.answer(conn, key, ref, surface, "never")
        return True, f"recorded: {key} → never; it is not suggested again.", None
    if action in ("trial", "keep", "drop"):
        return trial_act(conn, data, d, ref, action, surface)
    if action == "undo":
        try:
            path = undo(conn, d)
        except Refused as e:
            return False, f"Not undone: {e}.", None
        return True, f"restored {path} to what it was before the fix was applied.", path
    raise Refused(f"unknown action {action!r}")


def undo(conn, d) -> str:
    """Puts the target back as it was before apply. Refused when it was not applied, or the file changed since."""
    if not d["applied_ts"] or not d["undo"]:
        raise Refused("this fix was not applied with /parkho:apply, so there is no copy to restore")
    keep = Path(d["undo"])
    meta = json.loads((keep / "meta.json").read_text())
    path = Path(meta["path"])
    if sha(read(path)) != meta["after_sha"]:
        raise Refused(f"{path} changed since the fix was applied; the copy from before is in {keep}")
    if meta["existed"]:
        path.write_text((keep / "before").read_text())
    else:
        path.unlink()
    conn.execute("UPDATE fix_draft SET applied_ts = NULL WHERE opportunity_key = ? AND version = ?",
                 (d["opportunity_key"], d["version"]))
    fix = json.loads(d["fix"])
    record_decision(conn, d["opportunity_key"], "dismissed", fix.get("fix_type"), str(path),
                    "undone with /parkho:apply undo", None)
    return str(path)


# ---------------------------------------------------------------- Try for 2 weeks (#19, trials.py)


def trial_act(conn, data: Path, d, ref: str, action: str, surface: str) -> tuple[bool, str, str | None]:
    """trial: starts one (nothing written); keep: applies the stored diff, exactly as Apply; drop: ends it, writes
    nothing, and records the fix as dismissed so it is not offered again."""
    import offers
    import trials
    key = d["opportunity_key"]
    if action == "trial":
        try:
            t = trials.start(conn, d)
        except ValueError as e:
            return False, f"Not started: {e}.", None
        offers.answer(conn, key, ref, surface, "trial")
        return True, (f"trying it for 2 weeks in {Path(t['repo']).name}: Parkho adds the line at the start of your "
                      "sessions there, and leaves it out of 1 in 5 at random to compare; no file is written. "
                      f"End it any time with /parkho:apply {ref} drop; /parkho:apply {ref} keep writes it."), None
    t = trials.of_key(conn, key)
    if t is None or t["status"] != "active":
        return False, f"No trial of {key} is running.", None
    if action == "keep":
        try:
            path = apply(conn, data, d)
        except Stale as e:
            return False, (f"Not kept: {e}. The file changed since the fix was drafted, so nothing was written; the "
                           f"trial goes on. Run /parkho:apply-fix {ref} to draft it again with you."), None
        except Refused as e:
            return False, f"Not kept: {e}.", None
        trials.end(conn, t, "kept")
        offers.answer(conn, key, ref, surface, "applied")
        return True, (f"kept and applied: {path} (the exact change shown). Undo with /parkho:apply {ref} undo. "
                      "Parkho goes on scoring it on your runs."), path
    trials.end(conn, t, "dropped")
    row = conn.execute("SELECT * FROM opportunity WHERE opportunity_key = ?", (key,)).fetchone()
    record_decision(conn, key, "dismissed", json.loads(d["fix"] or "{}").get("fix_type"), None,
                    "dropped after a 2-week trial", dict(row) if row else json.loads(d["opportunity"]))
    offers.answer(conn, key, ref, surface, "dismissed")
    return True, "dropped: the trial ended and nothing was written; Parkho no longer adds the line.", None
