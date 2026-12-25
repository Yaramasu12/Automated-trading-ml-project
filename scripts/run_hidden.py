"""Run a Python program without opening a console window.

Windows opens a black window for every python.exe that a scheduled task starts. pythonw.exe
opens none, but then each docker or git call inside the program opens one of its own. This
starts python.exe with a hidden console, which everything below it shares, and passes the
exit code on.

    pythonw.exe scripts\\run_hidden.py -m scripts.scheduled_full_sweep
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def main(argv: list[str]) -> int:
    if not argv:
        raise SystemExit("usage: run_hidden.py SCRIPT | -m MODULE [ARGS...]")
    python = Path(sys.executable)
    if python.name.lower() == "pythonw.exe":
        python = python.with_name("python.exe")
    # pythonw.exe has no output to hand down, and a program that cannot write ends with code 120.
    output = subprocess.DEVNULL if sys.stdout is None else None
    done = subprocess.run(
        [str(python), *argv],
        stdin=subprocess.DEVNULL,
        stdout=output,
        stderr=output,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return done.returncode


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
