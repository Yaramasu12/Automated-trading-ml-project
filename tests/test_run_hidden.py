"""Scheduled tasks must not open a window, and a failing one must still show as failed."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

RUNNER = Path(__file__).resolve().parents[1] / "scripts" / "run_hidden.py"
CONSOLE = (
    "import ctypes, sys\n"
    "window = ctypes.windll.kernel32.GetConsoleWindow()\n"
    "sys.exit(9 if window and ctypes.windll.user32.IsWindowVisible(window) else 7)\n"
)
PLAIN = "import sys\nsys.exit(7)\n"


class RunHiddenTests(unittest.TestCase):
    def test_runs_hidden_and_passes_the_exit_code_on(self):
        with tempfile.TemporaryDirectory() as folder:
            tmp_path = Path(folder)
            script = tmp_path / "job.py"
            # The job starts the same check once more, the way a task starts docker.
            check = CONSOLE if sys.platform == "win32" else PLAIN
            inner = tmp_path / "inner.py"
            inner.write_text(check, encoding="utf-8")
            script.write_text(
                f"import subprocess, sys\n"
                f"code = subprocess.run([sys.executable, {str(inner)!r}]).returncode\n"
                f"assert code == 7, code\nprint('done')\n" + check,
                encoding="utf-8",
            )
            # Scheduled tasks use pythonw.exe, which has no output of its own.
            windowless = Path(sys.executable).with_name("pythonw.exe")
            python = str(windowless) if windowless.is_file() else sys.executable
            done = subprocess.run([python, str(RUNNER), str(script)], timeout=60)
            self.assertEqual(done.returncode, 7)
