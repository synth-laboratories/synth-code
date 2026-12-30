"""Run one command and end every process it started when Synth Code lets go of it.

Started by `research_process` as a script with the standard library only. Its first argument
names a pipe that Synth Code holds open and never writes to. The pipe closes when a person stops
the question, and also when Synth Code quits, crashes or loses its window. The command reads
this script's standard input, which carries the question.
"""

from __future__ import annotations

import os
import select
import signal
import subprocess
import sys
import time
from collections.abc import Sequence

__all__ = ["CANCEL_SECONDS", "KILL_SECONDS", "STOPPED_STATUS", "STOP_FAILED_STATUS", "main"]

STOPPED_STATUS = 75
STOP_FAILED_STATUS = 76
# A provider step answers SIGUSR1 by cancelling its response at the model service, so that no
# more tokens are used. Every other process ends on that signal.
CANCEL_SECONDS = 5.0
KILL_SECONDS = 2.0
_CHECK_SECONDS = 0.05


def _ended(child: subprocess.Popen[bytes]) -> bool:
    child.poll()  # An unread exit status keeps the group alive.
    try:
        os.killpg(child.pid, 0)
    except (ProcessLookupError, PermissionError):  # macOS refuses when only dead processes remain.
        return True
    return False


def _end_group(child: subprocess.Popen[bytes]) -> bool:
    """Ask the group to cancel, then kill what is left; return whether nothing is left."""
    for signum, seconds in ((signal.SIGUSR1, CANCEL_SECONDS), (signal.SIGKILL, KILL_SECONDS)):
        deadline = time.monotonic() + seconds
        if _ended(child):
            return True
        os.killpg(child.pid, signum)
        while time.monotonic() < deadline:
            if _ended(child):
                return True
            time.sleep(_CHECK_SECONDS)
    return _ended(child)


def main(arguments: Sequence[str]) -> int:
    held, *command = arguments
    child = subprocess.Popen(command, process_group=0)
    while child.poll() is None and not select.select([int(held)], [], [], _CHECK_SECONDS)[0]:
        pass
    status = child.returncode
    if not _end_group(child):  # Also after a normal end: a model can outlive a failed command.
        return STOP_FAILED_STATUS
    return STOPPED_STATUS if status is None else abs(status)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
