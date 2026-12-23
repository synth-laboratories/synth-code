"""Write one ``agent/trajectory.json``, after checking its final bytes for secrets."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from .synth_econ_trace import (
    TraceSecretLeakError,
    detect_secret_tokens,
    export_atif_trajectory,
    sha256_bytes,
)

__all__ = ["WrittenTrajectory", "refuse_secrets", "write_trajectory"]

# In JSON a key and its value are apart by quotes and backslashes: ``\"api_key\": \"...\"``.
_QUOTING = re.compile(r"\\+[nrt]|[\\\"']+")


@dataclass(frozen=True, slots=True)
class WrittenTrajectory:
    sha256: str
    schema_version: str
    session_id: str
    steps: int
    branches: int


def refuse_secrets(data: bytes) -> None:
    """Refuse ``data`` when it holds a credential, also inside quoted JSON. Name only the rule."""
    text = data.decode("utf-8")
    unquoted = _QUOTING.sub(lambda match: "\n" if match[0][-1] in "nrt" else "", text)
    rules = sorted({*detect_secret_tokens(text), *detect_secret_tokens(unquoted)})
    if rules:
        raise TraceSecretLeakError("secret_token_detected", f"export refused: {', '.join(rules)}")


def _write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.parent / f".{path.name}.{uuid4().hex}"
    fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)


def write_trajectory(bundle: Path, output: Path, *, run_id: str | None = None) -> WrittenTrajectory:
    trajectory = export_atif_trajectory(bundle, run_id=run_id)
    data = (json.dumps(trajectory, ensure_ascii=False, allow_nan=False, sort_keys=True) + "\n").encode()
    refuse_secrets(data)
    _write_private(output, data)
    return WrittenTrajectory(
        sha256=sha256_bytes(data),
        schema_version=trajectory["schema_version"],
        session_id=trajectory["session_id"],
        steps=len(trajectory["steps"]),
        branches=len(trajectory["branches"]),
    )
