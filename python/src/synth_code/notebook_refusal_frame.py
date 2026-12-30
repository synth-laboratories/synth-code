"""What a refused notebook request tells the page: a code, and a sentence only where it is safe."""

from __future__ import annotations

import errno
import re
import sqlite3

from .notebook_access_refusal import AccessError
from .share_check import ShareRefused

__all__ = ("refusal_body", "system_code")

_CODE = re.compile(r"[a-z][a-z_0-9]{1,64}")
_PLAIN = re.compile(r"[a-zA-Z0-9 ,.;_+-]{1,150}")


def system_code(error: OSError | sqlite3.Error) -> str:
    """``io_enospc`` and ``sqlite_busy`` tell a full disk from a lock, and both from a refusal."""
    if isinstance(error, sqlite3.Error):
        # SQLite's own name is set only on errors that come from the library itself.
        return str(vars(error).get("sqlite_errorname", "sqlite_error")).lower()
    return f"io_{errno.errorcode.get(error.errno or 0, type(error).__name__).lower()}"


def refusal_body(error: Exception) -> dict[str, str]:
    """Source paths, user prose and parser input never enter it. An access refusal's sentence is constant."""
    if isinstance(error, AccessError):
        return {"error": error.code.value, "detail": error.explanation}
    if isinstance(error, ShareRefused):  # It names a file and a line, and never what stands there.
        return {"error": error.code.value, "detail": str(error)}
    # Notebook errors have no shared base class yet, so their code is read by name.
    if code := getattr(error, "code", None):
        return {"error": str(code)}
    if isinstance(error, OSError | sqlite3.Error):
        return {"error": system_code(error)}
    description = str(error)
    if isinstance(error, ValueError) and _CODE.fullmatch(description):
        body = {"error": description}
    else:
        name = type(error).__name__.removesuffix("Error")
        body = {"error": re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower() + "_refused"}
    if type(error).__module__.startswith("synth_code.") and _PLAIN.fullmatch(description):
        body["detail"] = description
    return body
