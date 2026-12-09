"""A replay process that exits just as Parkho stops it, and the tries wording."""
from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import replay  # noqa: E402


class StopRaceTest(unittest.TestCase):
    def test_a_group_already_gone_on_macos_is_not_an_error(self):
        # macOS answers EPERM, not ESRCH, when the group's leader has exited but is not reaped yet
        with mock.patch.object(os, "killpg", side_effect=PermissionError(1, "Operation not permitted")):
            replay.stop_group(subprocess.Popen(["true"]), 15)

    def test_other_errors_still_raise(self):
        with mock.patch.object(os, "killpg", side_effect=OSError(22, "Invalid argument")):
            with self.assertRaises(OSError):
                replay.stop_group(subprocess.Popen(["true"]), 15)


class TriesTextTest(unittest.TestCase):
    def test_tries_are_claimed_only_for_cases_it_fixed(self):
        self.assertEqual(replay.tries_text({"fixed": 0, "of": 3, "repeat": 2}), "Fixed in 0 of 3 cases. ")
        self.assertEqual(replay.tries_text({"fixed": 2, "of": 3, "repeat": 2}), "Fixed in 2 of 2 tries in 2 of 3 cases. ")
        self.assertEqual(replay.tries_text({"fixed": 3, "of": 3, "repeat": 1}), "Fixed in 3 of 3 cases, one try each. ")


if __name__ == "__main__":
    unittest.main()
