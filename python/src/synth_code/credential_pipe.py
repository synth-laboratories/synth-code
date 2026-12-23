"""Hand credential values to a child on its standard input, never in its environment.

Any program of the same user can read the environment another process started with. The child reads
the values once, then its input becomes ``/dev/null``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Mapping

__all__ = ("receive", "send")


def send(process: subprocess.Popen[bytes], credentials: Mapping[str, str]) -> None:
    """Write CREDENTIALS to PROCESS and close its input. Raises BrokenPipeError when it already ended."""
    if process.stdin is None:
        raise ValueError("credential_pipe_missing")
    with process.stdin as stream:
        stream.write(json.dumps(dict(credentials)).encode())


def receive() -> dict[str, str]:
    """The credentials this process was started with; its input is ``/dev/null`` afterwards."""
    values = json.loads(sys.stdin.buffer.read())
    empty = os.open(os.devnull, os.O_RDONLY)
    os.dup2(empty, 0)
    os.close(empty)
    if not isinstance(values, dict) or not all(isinstance(value, str) for value in values.values()):
        raise ValueError("credential_pipe_invalid")
    return values
