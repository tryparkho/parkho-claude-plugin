"""The dashboard server (#21): its local HTTP API, started as a subprocess on a fixture home and store.

Each test writes fixture transcripts, digests them into the store, starts lib/dashboard.py on a free port bound to
127.0.0.1 and calls its JSON endpoints. The page itself is checked by hand in the browser.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tests.helpers import LIB, StoreTestCase, ingest, record, session_lines

PRICE = {"input": 5, "cache_write_5m": 6.25, "cache_read": 0.5, "output": 25}   # claude-opus-5, $ per million


class DashboardTestCase(StoreTestCase):
    """A store built from fixture transcripts and the dashboard server running on it."""

    def titled_session(self, cwd: Path, title: str, ts: str = "2026-12-01T10:00:00Z", usage: dict | None = None,
                       model: str = "claude-opus-5", sid: str | None = None, entrypoint: str = "cli") -> str:
        """One one-run session with an AI title and the given usage on its one API request. With the sid of an
        existing session, appends one more run to it."""
        sid = sid or str(uuid.uuid4())
        lines = session_lines(sid, cwd, ts=ts, model=model)
        for line in lines:
            line["entrypoint"] = entrypoint
        lines[1]["message"]["usage"] = usage or {"input_tokens": 10, "output_tokens": 5}
        lines[1]["requestId"] = f"req-{uuid.uuid4()}"
        lines.append({"type": "ai-title", "aiTitle": title, "sessionId": sid})
        proj = self.root / ingest.project_dir_name(cwd)
        proj.mkdir(parents=True, exist_ok=True)
        with (proj / f"{sid}.jsonl").open("a") as f:
            f.write("".join(json.dumps(r) + "\n" for r in lines))
        return sid

    def serve(self, *extra: str) -> str:
        """Starts the dashboard server on this test's store; returns its base URL."""
        proc = subprocess.Popen([sys.executable, str(LIB / "dashboard.py"), "--data", str(self.data), "--port", "0",
                                 "--no-browser", *extra],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=dict(os.environ))
        self.addCleanup(self._stop, proc)
        line = proc.stdout.readline()
        if not line:
            self.fail(f"dashboard did not start: {proc.stderr.read()}")
        return json.loads(line)["url"].rstrip("/")

    @staticmethod
    def _stop(proc: subprocess.Popen) -> None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        for f in (proc.stdout, proc.stderr):
            f.close()

    def get(self, url: str) -> dict:
        with urllib.request.urlopen(url, timeout=10) as r:
            return json.loads(r.read())


def cost(input=0, cache_write=0, cache_read=0, output=0) -> float:
    return (input * PRICE["input"] + cache_write * PRICE["cache_write_5m"] + cache_read * PRICE["cache_read"]
            + output * PRICE["output"]) / 1_000_000


class SessionsEndpoint(DashboardTestCase):

    def test_a_session_shows_its_title_start_cost_and_tokens(self):
        repo = self.repo("shop")
        sid = self.titled_session(repo, "Fix the billing script", ts="2026-12-01T10:00:00Z",
                                  usage={"input_tokens": 1000, "cache_creation_input_tokens": 2000,
                                         "cache_read_input_tokens": 10000, "output_tokens": 500})
        self.digest()
        base = self.serve()
        page = self.get(f"{base}/api/sessions?from=2026-11-15&to=2026-12-05")
        self.assertEqual(page["total"], 1)
        [row] = page["sessions"]
        self.assertEqual(row["session_id"], sid)
        self.assertEqual(row["title"], "Fix the billing script")
        self.assertEqual(datetime.fromisoformat(row["started"]), datetime(2026, 12, 1, 10, tzinfo=timezone.utc))
        self.assertAlmostEqual(row["cost_usd"], 0.035)   # 0.005 + 0.0125 + 0.005 + 0.0125
        self.assertFalse(row["partly_unpriced"])
        self.assertEqual(row["tokens"], {"input": 1000, "cache_write": 2000, "cache_read": 10000, "output": 500,
                                         "total": 13500})

    def test_the_default_range_is_the_last_30_days_newest_first(self):
        repo = self.repo("shop")
        now = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0)
        at = lambda days: (now - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
        recent = self.titled_session(repo, "Two days ago", ts=at(2))
        older = self.titled_session(repo, "Four weeks ago", ts=at(28))
        self.titled_session(repo, "Six weeks ago", ts=at(42))
        self.digest()
        page = self.get(f"{self.serve()}/api/sessions")
        self.assertEqual([r["session_id"] for r in page["sessions"]], [recent, older])
        self.assertEqual(page["total"], 2)
        self.assertEqual(page["to"], datetime.now().date().isoformat())

    def test_a_range_keeps_only_sessions_started_in_it(self):
        repo = self.repo("shop")
        self.titled_session(repo, "Before", ts="2026-11-01T12:00:00Z")
        inside = self.titled_session(repo, "Inside", ts="2026-11-10T12:00:00Z")
        self.titled_session(repo, "After", ts="2026-11-20T12:00:00Z")
        self.digest()
        page = self.get(f"{self.serve()}/api/sessions?from=2026-11-05&to=2026-11-15")
        self.assertEqual([r["session_id"] for r in page["sessions"]], [inside])

    def test_cost_and_tokens_add_up_every_run_and_subagent_of_the_session(self):
        repo = self.repo("shop")
        sid = self.session_of_runs(repo, [("please fix the billing script now", [("Bash", "npm test", None)]),
                                          ("now please update the docs page too", [("Edit", "README.md")])],
                                   ts="2026-12-01T10:00:00Z")
        sub = record("assistant", sid, "2026-12-01T10:00:07Z", [{"type": "text", "text": "done"}], repo,
                     isSidechain=True, agentId="a1", requestId="req-sub-1")
        sub["message"].update({"model": "claude-sonnet-5", "usage": {"input_tokens": 1000, "output_tokens": 100}})
        self.write(self.root / ingest.project_dir_name(repo) / sid / "subagents" / "agent-a1.jsonl",
                   json.dumps(sub) + "\n")
        self.digest()
        [row] = self.get(f"{self.serve()}/api/sessions?from=2026-12-01&to=2026-12-01")["sessions"]
        # two opus-5 requests of 10 in + 5 out ($0.000175 each), one sonnet-5 of 1000 in + 100 out ($0.003)
        self.assertAlmostEqual(row["cost_usd"], 0.00335)
        self.assertEqual(row["tokens"], {"input": 1020, "cache_write": 0, "cache_read": 0, "output": 110,
                                         "total": 1130})
        self.assertFalse(row["partly_unpriced"])

    def test_a_session_with_unpriced_requests_shows_its_priced_part_and_flags_the_rest(self):
        repo = self.repo("shop")
        fast = self.titled_session(repo, "Fast mode", ts="2026-12-01T10:00:00Z",
                                   usage={"input_tokens": 100, "output_tokens": 40, "speed": "fast"})
        unknown = self.titled_session(repo, "Unknown model", ts="2026-12-01T11:00:00Z", model="claude-nova-9",
                                      usage={"input_tokens": 100, "output_tokens": 40})
        mixed = self.titled_session(repo, "Partly fast", ts="2026-12-01T12:00:00Z",
                                    usage={"input_tokens": 1000, "output_tokens": 100})
        self.titled_session(repo, "Partly fast", ts="2026-12-01T12:00:30Z", sid=mixed,
                            usage={"input_tokens": 100, "output_tokens": 40, "speed": "fast"})
        self.digest()
        rows = {r["session_id"]: r for r in
                self.get(f"{self.serve()}/api/sessions?from=2026-12-01&to=2026-12-01")["sessions"]}
        for sid in (fast, unknown):
            self.assertEqual(rows[sid]["cost_usd"], 0)
            self.assertTrue(rows[sid]["partly_unpriced"])
            self.assertEqual(rows[sid]["unpriced_tokens"], 140)
        self.assertAlmostEqual(rows[mixed]["cost_usd"], cost(input=1000, output=100))
        self.assertTrue(rows[mixed]["partly_unpriced"])
        self.assertEqual(rows[mixed]["unpriced_tokens"], 140)
        self.assertEqual(rows[mixed]["tokens"]["total"], 1240)

    def test_every_column_sorts_both_ways(self):
        repo = self.repo("shop")
        # title, started, cost order and tokens order all differ
        a = self.titled_session(repo, "alpha", ts="2026-12-01T09:00:00Z", usage={"input_tokens": 9000, "output_tokens": 0})
        b = self.titled_session(repo, "Bravo", ts="2026-12-01T10:00:00Z", usage={"input_tokens": 10, "output_tokens": 400})
        c = self.titled_session(repo, "charlie", ts="2026-12-01T11:00:00Z", usage={"input_tokens": 100, "output_tokens": 100})
        self.digest()
        base = self.serve()
        expect = {"started": [c, b, a],     # 11:00, 10:00, 09:00
                  "title": [c, b, a],       # case-insensitive: charlie, Bravo, alpha
                  "cost": [a, b, c],        # $0.045, $0.01005, $0.003
                  "tokens": [a, b, c]}      # 9000, 410, 200
        for sort, desc in expect.items():
            got = [r["session_id"] for r in
                   self.get(f"{base}/api/sessions?from=2026-12-01&to=2026-12-01&sort={sort}")["sessions"]]
            self.assertEqual(got, desc, sort)
            got = [r["session_id"] for r in
                   self.get(f"{base}/api/sessions?from=2026-12-01&to=2026-12-01&sort={sort}&order=asc")["sessions"]]
            self.assertEqual(got, desc[::-1], f"{sort} asc")

    def test_pages_cover_every_session_once(self):
        repo = self.repo("shop")
        sids = [self.titled_session(repo, f"Session {i}", ts=f"2026-12-01T1{i}:00:00Z") for i in range(5)]
        self.digest()
        base, seen, offset = self.serve(), [], 0
        while offset is not None:
            page = self.get(f"{base}/api/sessions?from=2026-12-01&to=2026-12-01&limit=2&offset={offset}")
            self.assertEqual(page["total"], 5)
            self.assertLessEqual(len(page["sessions"]), 2)
            seen += [r["session_id"] for r in page["sessions"]]
            offset = page["next_offset"]
        self.assertEqual(seen, sids[::-1])

    def test_a_bad_query_is_refused_with_the_reason(self):
        self.titled_session(self.repo("shop"), "One")
        self.digest()
        base = self.serve()
        for query, word in (("sort=colour", "sort"), ("from=yesterday", "date"), ("order=up", "order"),
                            ("from=2026-12-05&to=2026-12-01", "after")):
            with self.assertRaises(urllib.error.HTTPError) as e:
                self.get(f"{base}/api/sessions?{query}")
            self.assertEqual(e.exception.code, 400)
            self.assertIn(word, json.loads(e.exception.read())["error"])
            e.exception.close()


# What `git push && gh pr create` prints: the push's own "create a pull request" hint, then the new PR's URL.
PR_CREATE_OUTPUT = """remote: Create a pull request for 'fix-billing' on GitHub by visiting:
remote:      https://github.com/acme/shop/pull/new/fix-billing
To github.com:acme/shop.git
 * [new branch]      fix-billing -> fix-billing

Creating pull request for fix-billing into main in acme/shop

https://github.com/acme/shop/pull/42
"""


class PullRequests(DashboardTestCase):
    """The PRs a session opened: number and repo, read from the result of `gh pr create`."""

    RANGE = "from=2026-11-15&to=2026-12-05"

    def prs(self, base: str) -> dict:
        return {r["session_id"]: r["prs"] for r in self.get(f"{base}/api/sessions?{self.RANGE}")["sessions"]}

    def test_a_pr_opened_by_a_chained_command_shows_its_number_repo_and_link(self):
        repo = self.repo("shop")
        sid = self.session_of_runs(repo, [("please push this branch and open a pull request", [
            ("Bash", "git push -u origin fix-billing && gh pr create --fill", None, PR_CREATE_OUTPUT)])])
        self.digest()
        self.assertEqual(self.prs(self.serve())[sid],
                         [{"repo": "acme/shop", "number": 42, "url": "https://github.com/acme/shop/pull/42"}])

    def test_the_run_records_that_it_opened_a_pr_and_keeps_only_its_repo_and_number(self):
        repo = self.repo("shop")
        self.session_of_runs(repo, [("please push this branch and open a pull request", [
            ("Bash", "git push -u origin fix-billing && gh pr create --fill", None, PR_CREATE_OUTPUT)])])
        self.digest()
        self.assertEqual([r["pr_created"] for r in self.rows("SELECT pr_created FROM run")], [1])
        self.assertEqual(self.rows("SELECT pr_repo, pr_number FROM event WHERE pr_number IS NOT NULL"),
                         [{"pr_repo": "acme/shop", "pr_number": 42}])

    def test_a_pr_opened_on_its_own_line_of_a_multi_line_command_counts(self):
        repo = self.repo("shop")
        sid = self.session_of_runs(repo, [("please push this branch and open a pull request", [
            ("Bash", "git push -u origin fix-billing\ngh pr create --fill", None, PR_CREATE_OUTPUT)])])
        self.digest()
        self.assertEqual([(p["repo"], p["number"]) for p in self.prs(self.serve())[sid]], [("acme/shop", 42)])
        self.assertEqual([r["pr_created"] for r in self.rows("SELECT pr_created FROM run")], [1])

    def test_a_pr_opened_past_the_first_200_characters_of_a_command_counts(self):
        repo = self.repo("shop")
        files = " ".join(f"billing_part_{i}.py" for i in range(15))   # names stay words in the template
        sid = self.session_of_runs(repo, [("please push this branch and open a pull request", [
            ("Bash", f"git add {files} && git push -u origin fix-billing && gh pr create --fill", None,
             PR_CREATE_OUTPUT)])])
        self.digest()
        self.assertEqual([(p["repo"], p["number"]) for p in self.prs(self.serve())[sid]], [("acme/shop", 42)])
        self.assertEqual([r["pr_created"] for r in self.rows("SELECT pr_created FROM run")], [1])

    def test_a_session_that_opened_two_prs_lists_both_oldest_first(self):
        repo = self.repo("shop")
        sid = self.session_of_runs(repo, [
            ("please open a pull request for the billing fix", [
                ("Bash", "gh pr create --title 'Fix billing' --body 'x'", None, "https://github.com/acme/shop/pull/42\n")]),
            ("now open another pull request for the docs", [
                ("Bash", "gh pr create -R acme/docs --fill", None, "https://github.com/acme/docs/pull/7\n")])])
        self.digest()
        self.assertEqual([(p["repo"], p["number"]) for p in self.prs(self.serve())[sid]],
                         [("acme/shop", 42), ("acme/docs", 7)])

    def test_only_a_successful_gh_pr_create_counts(self):
        repo = self.repo("shop")
        sid = self.session_of_runs(repo, [("please look at the open pull request now", [
            ("Bash", "gh pr view 42", None, "Fix billing #42\nhttps://github.com/acme/shop/pull/42\n"),
            ("Bash", "gh pr create --fill", "a pull request for branch \"fix\" into branch \"main\" already exists:\n"
                                            "https://github.com/acme/shop/pull/42")])])
        self.digest()
        self.assertEqual(self.prs(self.serve())[sid], [])

    def test_a_store_read_by_the_previous_extractor_gets_pr_numbers_after_a_refresh(self):
        repo = self.repo("shop")
        sid = self.session_of_runs(repo, [("please open a pull request for the billing fix", [
            ("Bash", "gh pr create --fill", None, "https://github.com/acme/shop/pull/42\n")])])
        self.digest()
        with self.conn() as c:   # as a store from before #24 would be: no PR read, and an older extractor
            c.execute("UPDATE event SET pr_repo = NULL, pr_number = NULL")
            c.execute("UPDATE meta SET value = '11' WHERE key = 'extractor_version'")
        self.digest()
        self.assertEqual([p["number"] for p in self.prs(self.serve())[sid]], [42])


class DailyEndpoint(DashboardTestCase):
    """The daily chart: one value per local day of the range, by the day each Session started."""

    def test_sessions_per_day_cover_every_day_of_the_range(self):
        repo = self.repo("shop")
        self.titled_session(repo, "One", ts="2026-12-01T12:00:00Z")
        self.titled_session(repo, "Two", ts="2026-12-01T13:00:00Z")
        self.titled_session(repo, "Three", ts="2026-12-03T12:00:00Z")
        self.titled_session(repo, "Outside", ts="2026-12-05T12:00:00Z")
        self.digest()
        chart = self.get(f"{self.serve()}/api/daily?metric=sessions&from=2026-12-01&to=2026-12-04")
        self.assertEqual(chart["metric"], "sessions")
        self.assertEqual(chart["days"], [{"day": "2026-12-01", "value": 2}, {"day": "2026-12-02", "value": 0},
                                         {"day": "2026-12-03", "value": 1}, {"day": "2026-12-04", "value": 0}])
        self.assertEqual(chart["total"], 3)

    def test_cost_per_day_adds_up_the_sessions_started_that_day_and_matches_the_table(self):
        repo = self.repo("shop")
        self.titled_session(repo, "Small", ts="2026-12-01T12:00:00Z", usage={"input_tokens": 1000, "output_tokens": 0})
        self.titled_session(repo, "Big", ts="2026-12-01T13:00:00Z", usage={"input_tokens": 0, "output_tokens": 1000})
        self.titled_session(repo, "Next day", ts="2026-12-02T12:00:00Z",
                            usage={"input_tokens": 2000, "output_tokens": 0})
        self.digest()
        base = self.serve()
        chart = self.get(f"{base}/api/daily?metric=cost&from=2026-12-01&to=2026-12-02")
        self.assertEqual([d["day"] for d in chart["days"]], ["2026-12-01", "2026-12-02"])
        self.assertAlmostEqual(chart["days"][0]["value"], 0.005 + 0.025)
        self.assertAlmostEqual(chart["days"][1]["value"], 0.01)
        self.assertAlmostEqual(chart["total"], 0.04)
        table = self.get(f"{base}/api/sessions?from=2026-12-01&to=2026-12-02")["sessions"]
        self.assertAlmostEqual(sum(r["cost_usd"] for r in table), chart["total"])

    def test_active_time_per_day_counts_a_long_gap_as_five_minutes(self):
        repo = self.repo("shop")
        # prompt 10:00:00, Bash call 10:00:05, Claude's reply 20 minutes later: 5 s + 300 s (the gap, capped)
        sid = str(uuid.uuid4())
        lines = session_lines(sid, repo, ts="2026-12-01T10:00:00Z")
        lines.append(record("assistant", sid, "2026-12-01T10:20:05Z", [{"type": "text", "text": "done"}], repo,
                            lines[-1]["uuid"]))
        self.write(self.root / ingest.project_dir_name(repo) / f"{sid}.jsonl",
                   "".join(json.dumps(r) + "\n" for r in lines))
        short = self.titled_session(repo, "Short", ts="2026-12-01T12:00:00Z")
        self.digest()
        base = self.serve()
        rows = {r["session_id"]: r for r in self.get(f"{base}/api/sessions?from=2026-12-01&to=2026-12-01")["sessions"]}
        self.assertEqual(rows[sid]["active_s"], 305)
        self.assertEqual(datetime.fromisoformat(rows[sid]["ended"]),
                         datetime(2026, 12, 1, 10, 20, 5, tzinfo=timezone.utc))
        self.assertEqual(rows[short]["active_s"], 5)     # prompt to the Bash call; the tool result has no time
        chart = self.get(f"{base}/api/daily?metric=active&from=2026-12-01&to=2026-12-01")
        self.assertEqual(chart["days"], [{"day": "2026-12-01", "value": 310}])

    def test_an_unknown_metric_is_refused(self):
        self.titled_session(self.repo("shop"), "One")
        self.digest()
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.get(f"{self.serve()}/api/daily?metric=tokens")
        self.assertEqual(e.exception.code, 400)
        self.assertIn("metric", json.loads(e.exception.read())["error"])
        e.exception.close()


class RepoFilter(DashboardTestCase):
    """The filter button's first filter: one or more repos, applied to the table and the chart alike."""

    def setUp(self) -> None:
        super().setUp()
        self.shop, self.blog, self.docs = self.repo("shop"), self.repo("blog"), self.repo("docs")
        self.s1 = self.titled_session(self.shop, "Shop one", ts="2026-12-01T12:00:00Z")
        self.s2 = self.titled_session(self.shop, "Shop two", ts="2026-12-02T12:00:00Z")
        self.b1 = self.titled_session(self.blog, "Blog one", ts="2026-12-02T13:00:00Z")
        self.d1 = self.titled_session(self.docs, "Docs one", ts="2026-12-02T14:00:00Z")
        self.digest()
        self.base = self.serve()

    def query(self, *repos: Path) -> str:
        return "from=2026-12-01&to=2026-12-02&" + urllib.parse.urlencode([("repo", str(r)) for r in repos])

    def test_one_repo_keeps_only_its_sessions_in_the_table_and_the_chart(self):
        page = self.get(f"{self.base}/api/sessions?{self.query(self.shop)}")
        self.assertEqual({r["session_id"] for r in page["sessions"]}, {self.s1, self.s2})
        self.assertEqual(page["total"], 2)
        chart = self.get(f"{self.base}/api/daily?metric=sessions&{self.query(self.shop)}")
        self.assertEqual([d["value"] for d in chart["days"]], [1, 1])

    def test_several_repos_keep_the_sessions_of_any_of_them(self):
        page = self.get(f"{self.base}/api/sessions?{self.query(self.shop, self.blog)}")
        self.assertEqual({r["session_id"] for r in page["sessions"]}, {self.s1, self.s2, self.b1})
        chart = self.get(f"{self.base}/api/daily?metric=sessions&{self.query(self.shop, self.blog)}")
        self.assertEqual(chart["total"], 3)

    def test_rows_name_their_repo(self):
        [row] = self.get(f"{self.base}/api/sessions?{self.query(self.docs)}")["sessions"]
        self.assertEqual(Path(row["repo"]).resolve(), self.docs.resolve())

    def test_the_filter_menu_lists_every_repo_with_its_sessions_and_the_first_day(self):
        menu = self.get(f"{self.base}/api/filters")
        self.assertEqual(menu["first_day"], "2026-12-01")
        repos = {Path(o["value"]).resolve(): o for o in menu["repo"]}
        self.assertEqual(set(repos), {self.shop.resolve(), self.blog.resolve(), self.docs.resolve()})
        self.assertEqual(repos[self.shop.resolve()]["label"], "shop")
        self.assertEqual(repos[self.shop.resolve()]["sessions"], 2)
        self.assertEqual(menu["repo"][0]["label"], "shop")     # most sessions first


class WorkTypes(DashboardTestCase):
    """Each Session's work type (glossary), from fixed rules over what it did: one fixture session per work type and
    one with two."""

    SESSIONS = {
        "testing": [("Please run the whole test suite now", [("Read", "src/app.py"),
                                                              ("Bash", "python3 -m unittest discover -s tests", None)])],
        "documentation": [("Please update the readme and the guide", [("Edit", "README.md"),
                                                                      ("Write", "docs/guide.md")])],
        "code_change": [("Please rename the helper in the app", [("Read", "src/app.py"), ("Edit", "src/app.py"),
                                                                 ("Edit", "src/util.py")])],
        "code_review": [("Please review pull request twelve for me", [("Bash", "gh pr diff 12", None),
                                                                      ("Bash", "git diff main", None),
                                                                      ("Read", "src/app.py")])],
        "question": [("How does the app load its config", [("Read", "src/app.py"), ("Read", "src/config.py")])],
        "other": [("Please push the branch and start the stack", [("Bash", "git push", None),
                                                                  ("Bash", "docker compose up -d", None)])],
        "two": [("Please fix the bug and run the tests", [("Edit", "src/app.py"), ("Edit", "src/util.py"),
                                                          ("Bash", "pytest -q", None)])],
    }

    def setUp(self) -> None:
        super().setUp()
        repo = self.repo("shop")
        self.ids = {name: self.session_of_runs(repo, runs, ts=f"2026-12-01T1{i}:00:00Z")
                    for i, (name, runs) in enumerate(self.SESSIONS.items())}
        self.digest()
        self.base = self.serve()

    def page(self, query: str = "") -> dict:
        return self.get(f"{self.base}/api/sessions?from=2026-12-01&to=2026-12-01&{query}")

    def test_each_session_gets_its_work_type_and_one_can_get_two(self):
        got = {r["session_id"]: r["work_types"] for r in self.page()["sessions"]}
        self.assertEqual({name: got[sid] for name, sid in self.ids.items()},
                         {"testing": ["testing"], "documentation": ["documentation"], "code_change": ["code_change"],
                          "code_review": ["code_review"], "question": ["question"], "other": ["other"],
                          "two": ["code_change", "testing"]})

    def test_the_work_type_filter_keeps_sessions_of_any_chosen_type_in_the_table_and_the_chart(self):
        page = self.page("work_type=testing")
        self.assertEqual({r["session_id"] for r in page["sessions"]}, {self.ids["testing"], self.ids["two"]})
        chart = self.get(f"{self.base}/api/daily?metric=sessions&from=2026-12-01&to=2026-12-01"
                         "&work_type=documentation&work_type=question")
        self.assertEqual(chart["total"], 2)

    def test_the_filter_menu_lists_each_work_type_with_its_sessions(self):
        menu = self.get(f"{self.base}/api/filters")["work_type"]
        self.assertEqual([(o["value"], o["label"], o["sessions"]) for o in menu],
                         [("code_change", "Code change", 2), ("testing", "Testing", 2),
                          ("documentation", "Documentation", 1), ("code_review", "Code review", 1),
                          ("question", "Question", 1), ("other", "Other", 1)])

    def test_a_rebuild_gives_every_session_the_same_answer(self):
        before = {r["session_id"]: r["work_types"] for r in self.page()["sessions"]}
        conn = self.conn()
        conn.execute("BEGIN IMMEDIATE")
        ingest.rederive(conn, in_transaction=True)
        conn.execute("COMMIT")
        self.assertEqual({r["session_id"]: r["work_types"] for r in self.page()["sessions"]}, before)


class WorkTypeOfTextFiles(DashboardTestCase):
    """A .txt file is documentation only when it is a known doc (README, CHANGELOG, LICENSE, NOTICE...)."""

    def work_types(self, edits: list[str]) -> list[str]:
        sid = self.session_of_runs(self.repo("shop"), [("Please update these files for me now",
                                                        [("Edit", p) for p in edits])])
        self.digest()
        [row] = self.get(f"{self.serve()}/api/sessions?from=2026-12-01&to=2026-12-01")["sessions"]
        self.assertEqual(row["session_id"], sid)
        return row["work_types"]

    def test_editing_build_and_dependency_txt_files_is_a_code_change(self):
        self.assertEqual(self.work_types(["requirements.txt", "CMakeLists.txt"]), ["code_change"])

    def test_editing_known_doc_files_is_documentation(self):
        self.assertEqual(self.work_types(["LICENSE", "NOTICE.txt", "README.txt", "CHANGELOG"]), ["documentation"])


class Launch(DashboardTestCase):
    """/parkho:dashboard calls the MCP tool `dashboard`: it starts the server once and gives its address."""

    def setUp(self) -> None:
        super().setUp()
        os.environ["PSL_DASHBOARD_NO_BROWSER"] = "1"
        self.addCleanup(os.environ.pop, "PSL_DASHBOARD_NO_BROWSER", None)

    def _kill_started_server(self) -> None:
        state = self.data / "dashboard" / "server.json"
        if state.exists():
            try:
                os.kill(json.loads(state.read_text())["pid"], 15)
            except (OSError, KeyError, ValueError):
                pass

    def test_the_tool_starts_the_server_once_and_returns_its_address(self):
        self.titled_session(self.repo("shop"), "One", ts=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
        self.digest()
        server = self.mcp()
        self.addCleanup(self._kill_started_server)
        first = server.TOOLS["dashboard"][2]({})
        url = first.split()[-1] if "http" in first else self.fail(first)
        self.assertTrue(url.startswith("http://127.0.0.1:"), first)
        self.assertEqual(self.get(f"{url.rstrip('/')}/api/sessions")["total"], 1)
        again = server.TOOLS["dashboard"][2]({})
        self.assertIn(url, again)   # the running server is reused, not a second one


class Server(DashboardTestCase):

    def test_it_listens_on_the_loopback_address_only(self):
        self.assertTrue(self.serve().startswith("http://127.0.0.1:"))

    def test_it_serves_the_page_with_the_sessions_table_and_the_chat_pane(self):
        base = self.serve()
        with urllib.request.urlopen(f"{base}/", timeout=10) as r:
            html = r.read().decode()
        self.assertIn('id="sessions"', html)
        self.assertIn('id="chat"', html)
        self.assertIn('id="overview"', html)
        for asset in ("/style.css", "/sessions.js", "/filters.js", "/overview.js", "/chat.js"):
            with urllib.request.urlopen(f"{base}{asset}", timeout=10) as r:
                self.assertEqual(r.status, 200)

    def test_a_request_naming_another_host_is_refused(self):
        base = self.serve()
        req = urllib.request.Request(f"{base}/api/health", headers={"Host": "evil.example:80"})
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req, timeout=10)
        self.assertEqual(e.exception.code, 403)
        e.exception.close()

    def test_with_no_store_yet_it_says_so(self):
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.get(f"{self.serve()}/api/sessions")
        self.assertEqual(e.exception.code, 503)
        self.assertIn("No store yet", json.loads(e.exception.read())["error"])
        e.exception.close()


class Freshness(DashboardTestCase):
    """#26: the page refreshes the store on open, every 5 minutes and on a click of "Updated Xm ago"."""

    def post(self, url: str) -> dict:
        req = urllib.request.Request(url, data=b"", method="POST")
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read())

    def test_a_new_session_appears_after_a_refresh(self):
        repo = self.repo("shop")
        old = self.titled_session(repo, "Already read", ts="2026-12-01T10:00:00Z")
        self.digest()
        base = self.serve()
        new = self.titled_session(repo, "Written since", ts="2026-12-01T11:00:00Z")
        url = f"{base}/api/sessions?from=2026-12-01&to=2026-12-01"
        self.assertEqual([r["session_id"] for r in self.get(url)["sessions"]], [old])
        self.post(f"{base}/api/refresh")
        self.assertEqual([r["session_id"] for r in self.get(url)["sessions"]], [new, old])

    def test_updated_is_when_the_store_last_read_the_transcripts(self):
        self.titled_session(self.repo("shop"), "One")
        before = datetime.now(timezone.utc).replace(microsecond=0)
        self.digest()                       # a hook's digest counts too, not only the page's refreshes
        base = self.serve()
        updated = datetime.fromisoformat(self.get(f"{base}/api/freshness")["updated"])
        self.assertLessEqual(before, updated)
        self.assertLess(updated - before, timedelta(seconds=30))
        time.sleep(1.1)                     # the time is kept to the second
        answer = self.post(f"{base}/api/refresh")
        self.assertLess(updated, datetime.fromisoformat(answer["updated"]))
        self.assertEqual(self.get(f"{base}/api/freshness"), answer)

    def test_a_store_never_read_has_no_updated_time(self):
        self.assertEqual(self.get(f"{self.serve()}/api/freshness"), {"updated": None, "changed": None})

    def test_changed_moves_only_when_a_refresh_read_something_new(self):
        # The page reloads its table and chart only when `changed` moves, so a refresh with nothing new keeps the
        # table where it was scrolled; `updated` moves on every read.
        repo = self.repo("shop")
        self.titled_session(repo, "One")
        self.digest()
        base = self.serve()
        first = self.get(f"{base}/api/freshness")
        self.assertIsNotNone(first["changed"])
        time.sleep(1.1)                     # the times are kept to the second
        same = self.post(f"{base}/api/refresh")
        self.assertNotEqual(same["updated"], first["updated"])
        self.assertEqual(same["changed"], first["changed"])
        self.titled_session(repo, "Two", ts="2026-12-01T11:00:00Z")
        time.sleep(1.1)
        moved = self.post(f"{base}/api/refresh")
        self.assertLess(datetime.fromisoformat(first["changed"]), datetime.fromisoformat(moved["changed"]))

    def test_clicks_at_once_all_get_the_new_session(self):
        repo = self.repo("shop")
        self.titled_session(repo, "Already read")
        self.digest()
        base = self.serve()
        new = self.titled_session(repo, "Written since", ts="2026-12-01T11:00:00Z")
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            answers = list(pool.map(lambda _: self.post(f"{base}/api/refresh"), range(4)))
        self.assertTrue(all(a["updated"] for a in answers))
        ids = [r["session_id"] for r in self.get(f"{base}/api/sessions?from=2026-12-01&to=2026-12-01")["sessions"]]
        self.assertEqual(ids[0], new)

    def test_the_page_loads_the_updated_button_script(self):
        base = self.serve()
        with urllib.request.urlopen(f"{base}/", timeout=10) as r:
            self.assertIn('src="/freshness.js"', r.read().decode())
        with urllib.request.urlopen(f"{base}/freshness.js", timeout=10) as r:
            self.assertIn("/api/refresh", r.read().decode())

    def test_a_refresh_from_another_site_is_refused(self):
        base = self.serve()
        # another site, a sandboxed frame or file page ("null"), and another local server
        for origin in ("https://evil.example", "null", "http://127.0.0.1:1"):
            req = urllib.request.Request(f"{base}/api/refresh", data=b"", method="POST", headers={"Origin": origin})
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(req, timeout=10)
            self.assertEqual(e.exception.code, 403, origin)
            e.exception.close()

    def test_a_refresh_from_the_dashboard_page_itself_runs(self):
        base = self.serve()
        req = urllib.request.Request(f"{base}/api/refresh", data=b"", method="POST", headers={"Origin": base})
        with urllib.request.urlopen(req, timeout=60) as r:
            self.assertEqual(r.status, 200)

    def test_clicks_that_waited_for_a_failed_refresh_get_its_error(self):
        import concurrent.futures
        import fcntl
        import sqlite3
        self.titled_session(self.repo("shop"), "One")
        self.digest()
        base = self.serve()
        with sqlite3.connect(self.data / "index.sqlite") as c:   # a store from a newer Parkho: ingest refuses it
            c.execute("UPDATE meta SET value = '999' WHERE key = 'schema_version'")
        c.close()

        def click(_):
            try:
                self.post(f"{base}/api/refresh")
                return 200
            except urllib.error.HTTPError as e:
                e.close()
                return e.code
        with (self.data / ".ingest.lock").open("w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)    # a hook's digest is running: the first refresh waits for it
            with concurrent.futures.ThreadPoolExecutor(3) as pool:
                codes = pool.map(click, range(3))
                time.sleep(1)                   # all three clicks arrive while the first refresh waits
                fcntl.flock(held, fcntl.LOCK_UN)
                self.assertEqual(list(codes), [500, 500, 500])


class ModelColumn(DashboardTestCase):
    """The Model column (#23): every model a session used with its cost, costliest first, where the session ran,
    and the model filter on the table and the chart."""

    def setUp(self) -> None:
        super().setUp()
        repo = self.repo("shop")
        # Two runs on opus-5 (10 in + 5 out each, $0.000175 each), and a subagent on sonnet-5 (1000 in + 100 out,
        # $0.003): sonnet-5 is the costliest model of this session.
        self.mixed = self.session_of_runs(repo, [("please fix the billing script now", [("Bash", "npm test", None)]),
                                                 ("now please update the docs page too", [("Edit", "README.md")])],
                                          ts="2026-12-01T10:00:00Z")
        sub = record("assistant", self.mixed, "2026-12-01T10:00:07Z", [{"type": "text", "text": "done"}], repo,
                     isSidechain=True, agentId="a1", requestId="req-sub-1")
        sub["message"].update({"model": "claude-sonnet-5", "usage": {"input_tokens": 1000, "output_tokens": 100}})
        self.write(self.root / ingest.project_dir_name(repo) / self.mixed / "subagents" / "agent-a1.jsonl",
                   json.dumps(sub) + "\n")
        self.haiku = self.titled_session(repo, "Quick look", ts="2026-12-02T10:00:00Z", model="claude-haiku-4-5",
                                         entrypoint="sdk-py")
        self.digest()
        self.base = self.serve()

    def rows(self, query: str = "") -> dict:
        page = self.get(f"{self.base}/api/sessions?from=2026-12-01&to=2026-12-02{query}")
        return {r["session_id"]: r for r in page["sessions"]}

    def test_a_session_lists_every_model_costliest_first_with_its_cost(self):
        row = self.rows()[self.mixed]
        self.assertEqual([m["model"] for m in row["models"]], ["claude-sonnet-5", "claude-opus-5"])
        self.assertAlmostEqual(row["models"][0]["cost_usd"], 0.003)
        self.assertAlmostEqual(row["models"][1]["cost_usd"], 0.00035)
        self.assertAlmostEqual(sum(m["cost_usd"] for m in row["models"]), row["cost_usd"])

    def test_a_session_on_one_model_lists_just_that_one(self):
        self.assertEqual([m["model"] for m in self.rows()[self.haiku]["models"]], ["claude-haiku-4-5"])

    def test_each_row_says_where_the_session_ran(self):
        rows = self.rows()
        self.assertEqual(rows[self.mixed]["entrypoint"], "cli")
        self.assertEqual(rows[self.haiku]["entrypoint"], "sdk-py")

    def test_the_model_filter_keeps_sessions_that_used_it_even_only_in_a_subagent(self):
        self.assertEqual(set(self.rows("&model=claude-sonnet-5")), {self.mixed})
        chart = self.get(f"{self.base}/api/daily?metric=sessions&from=2026-12-01&to=2026-12-02&model=claude-sonnet-5")
        self.assertEqual([d["value"] for d in chart["days"]], [1, 0])

    def test_several_models_keep_the_sessions_of_any_of_them(self):
        self.assertEqual(set(self.rows("&model=claude-sonnet-5&model=claude-haiku-4-5")), {self.mixed, self.haiku})
        chart = self.get(f"{self.base}/api/daily?metric=sessions&from=2026-12-01&to=2026-12-02"
                         "&model=claude-opus-5&model=claude-haiku-4-5")
        self.assertEqual(chart["total"], 2)

    def test_the_filter_menu_lists_every_model_with_its_sessions(self):
        menu = {o["value"]: o for o in self.get(f"{self.base}/api/filters")["model"]}
        self.assertEqual(set(menu), {"claude-opus-5", "claude-sonnet-5", "claude-haiku-4-5"})
        self.assertEqual(menu["claude-sonnet-5"]["sessions"], 1)
        self.assertEqual(menu["claude-sonnet-5"]["label"], "claude-sonnet-5")
