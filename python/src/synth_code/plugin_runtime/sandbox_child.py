"""What every process that runs package code inside the backend sandbox does first and last."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from collections.abc import Callable
from contextlib import redirect_stdout

from ..limits import LIMITS
from ..plugin_sdk.contracts import SdkValidationError

__all__ = ("answer_once",)

_PARENT_POLL_SECONDS = 0.5


def answer_once(answer: Callable[[dict[str, object]], dict[str, object]]) -> None:
    """Read one request, print one reply. A failure crosses back as a code, never as text."""
    if sys.platform == "darwin":  # On Linux Bubblewrap ends this process with its host, and allows it no thread.
        threading.Thread(target=_end_with, args=(os.getppid(),), daemon=True).start()
    raw = sys.stdin.buffer.read(LIMITS.backend_process_bytes_max + 1)
    try:
        with redirect_stdout(sys.stderr):
            encoded = json.dumps({"version": 1, "result": answer(json.loads(raw))}, allow_nan=False)
    except SdkValidationError as error:
        encoded = json.dumps({"version": 1, "error": {"code": error.code.value}})
    except Exception:  # noqa: BLE001 -- package code may raise anything, and its text is untrusted.
        encoded = '{"version":1,"error":{"code":"package_raised"}}'
    sys.stdout.write(encoded + "\n")


def _end_with(parent: int) -> None:
    """A killed host cannot stop this process, so it stops by itself."""
    while os.getppid() == parent:
        time.sleep(_PARENT_POLL_SECONDS)
    os._exit(1)
