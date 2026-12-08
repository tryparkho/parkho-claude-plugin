"""Rule 3 for every hook: any error, an import that fails included, means no output and exit 0."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PARKHO = Path(__file__).resolve().parent.parent
HOOKS = ("fix_memory.py", "nudge.py", "session_note.py", "digest.py", "offer.py")


class HookImportTest(unittest.TestCase):
    def test_a_hook_whose_library_fails_to_import_prints_nothing_and_exits_0(self):
        tmp = Path(tempfile.mkdtemp(prefix="parkho-hooks-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        shutil.copytree(PARKHO / "hooks", tmp / "hooks")
        shutil.copytree(PARKHO / "lib", tmp / "lib")
        for broken in ("extract.py", "units.py"):  # units.py: offer.py imports no extract
            (tmp / "lib" / broken).write_text("raise ImportError('broken on purpose')\n")
        env = {**os.environ, "PSL_DATA": str(tmp / "data"), "PSL_HOOK_NO_SPAWN": "1"}
        payload = json.dumps({"session_id": "s1", "cwd": str(tmp), "hook_event_name": "Stop", "tool_name": "Bash",
                              "tool_input": {"command": "npm test"}, "error": "boom"})
        for hook in HOOKS:
            with self.subTest(hook=hook):
                p = subprocess.run([sys.executable, str(tmp / "hooks" / hook)], input=payload, env=env,
                                   capture_output=True, text=True, timeout=10)
                self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))


if __name__ == "__main__":
    unittest.main()
