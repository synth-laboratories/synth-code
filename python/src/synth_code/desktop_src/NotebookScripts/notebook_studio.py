"""One framed owner request for the private desktop. No project import paths."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "python"))

from synth_code.notebook_project import _loads_strict_json
from synth_code.notebook_refusal_frame import refusal_body
from synth_code.notebook_studio import respond
from synth_code.notebook_transport import offline

__all__ = ("main",)

_REQUEST_BYTES_MAX = 8 * 1024 * 1024
_REPLY_BYTES_MAX = 48 * 1024 * 1024


def main() -> int:
    offline()
    os.umask(0o077)
    try:
        if len(sys.argv) != 3:
            raise ValueError("invalid_arguments")
        raw = sys.stdin.buffer.read(_REQUEST_BYTES_MAX + 1)
        if len(raw) > _REQUEST_BYTES_MAX:
            raise ValueError("request_too_large")
        request = _loads_strict_json(raw.decode("utf-8"))
        if sys.argv[1] == "--community-local":
            from synth_code.notebook_community import local

            result = local(Path(sys.argv[2]), request)
        elif sys.argv[1] == "--repository-local":
            from synth_code.notebook_repository import local

            result = local(Path(sys.argv[2]), request)
        else:
            result = respond(
                Path(sys.argv[1]), Path(sys.argv[2]), request, assets=_ROOT / "tests" / "fixtures"
            )
        encoded = json.dumps(result, separators=(",", ":"), allow_nan=False).encode()
        if len(encoded) > _REPLY_BYTES_MAX:
            raise ValueError("reply_too_large")
    except (
        ValueError,
        OSError,
        KeyError,
        TypeError,
        IndexError,
        OverflowError,
        RecursionError,
        sqlite3.Error,
    ) as error:
        print(json.dumps(refusal_body(error)))
        return 1
    sys.stdout.buffer.write(encoded)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
