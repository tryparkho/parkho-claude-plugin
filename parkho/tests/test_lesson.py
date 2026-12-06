"""Help 1 (#4): lessons. A recurring error's past fix, found by code in the runs where it came up."""
from __future__ import annotations

import json
import unittest

from tests.helpers import StoreTestCase

ERROR = "Error: connect ECONNREFUSED 127.0.0.1:5432"
FAIL = ("Bash", "npm test", ERROR)
PASS = ("Bash", "npm test", None)
FIX = ("Bash", "docker compose up -d db", None)


class LessonTest(StoreTestCase):
    def three_runs(self, repo):
        """The error in 3 runs across 2 sessions; `docker compose up -d db` fixed it twice, `npm ci` never did."""
        self.session_of_runs(repo, [
            ("please run the api tests for me now", [FAIL, ("Bash", "npm ci", None), FAIL, FIX, PASS]),
            ("run the api tests again for the release", [FAIL, FIX, PASS]),
        ], ts="2026-11-20T10:00:00Z")
        self.session_of_runs(repo, [
            ("run the api tests before i push please", [FAIL, ("Read", "README.md")]),
        ], ts="2026-11-21T10:00:00Z")

    def test_a_fix_that_worked_twice_is_a_lesson_with_its_refs(self):
        repo = self.repo("api")
        self.three_runs(repo)
        self.digest()
        rows = self.rows("SELECT * FROM lesson")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row["repo"], row["command_class"]), (str(repo), "npm test"))
        self.assertTrue(row["family"].startswith("error: connect econnrefused"))
        self.assertEqual((row["runs"], row["sessions"], row["fixed_runs"]), (3, 2, 2))
        steps = json.loads(row["fix_steps"])
        self.assertEqual(steps[0], {"kind": "command", "what": "docker compose up -d db", "runs": 2})
        self.assertEqual([d["what"] for d in json.loads(row["dead_ends"])], ["npm ci"])
        self.assertEqual(len(json.loads(row["run_keys"])), 3)
        refs = json.loads(row["refs"])
        self.assertTrue(refs and all(":" in r for r in refs))
        self.assertEqual(row["latest"], "2026-11-21")
        self.assertEqual(self.verify().returncode, 0, self.verify().stdout)

    def test_an_edited_file_is_named_from_the_repository_never_by_full_path(self):
        """Rule 4: file names, not where they live on your disk. Outside the repository: the base name only."""
        repo = self.repo("api")
        outside = self.tmp / "elsewhere" / "hosts.yml"
        fix = [FAIL, ("Edit", "config/db.yml"), ("Edit", str(outside)), PASS]
        for day in ("20", "21"):
            self.session_of_runs(repo, [("please run the api tests for me now", fix)], ts=f"2026-11-{day}T10:00:00Z")
        self.digest()
        row = self.rows("SELECT * FROM lesson")[0]
        self.assertEqual([s["what"] for s in json.loads(row["fix_steps"])], ["config/db.yml", "hosts.yml"])
        import lessons
        note = lessons.note(row)
        self.assertIn("edited `config/db.yml` and edited `hosts.yml`", note)
        self.assertNotIn(str(self.tmp), note)

    def test_one_session_is_not_enough(self):
        repo = self.repo("api")
        self.session_of_runs(repo, [
            ("please run the api tests for me now", [FAIL, FIX, PASS]),
            ("run the api tests again for the release", [FAIL, FIX, PASS]),
        ])
        self.digest()
        self.assertEqual(self.rows("SELECT * FROM lesson"), [])

    def test_no_fix_seen_is_no_lesson(self):
        repo = self.repo("api")
        for day in ("20", "21"):
            self.session_of_runs(repo, [("please run the api tests for me now", [FAIL, FIX])],
                                 ts=f"2026-11-{day}T10:00:00Z")
        self.digest()
        self.assertEqual(self.rows("SELECT * FROM lesson"), [])


if __name__ == "__main__":
    unittest.main()
