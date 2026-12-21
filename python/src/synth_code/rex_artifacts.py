"""Atomically install an artifact named by a settled job's digest receipt."""

import hashlib
import os
import subprocess
import tempfile
from pathlib import Path

from .limits import LIMITS
from .rex_protocol import OSC7577_TOKEN_ENV
from .rex_view import RexJobRefused


def pull(job, session, artifact, destination):
    receipt = job.read("result")
    if receipt is None:
        raise RexJobRefused("rex_artifact_pending", "pull")
    if artifact == "output":
        source = job.directory / "output"
        digest = (receipt.get("output") or {}).get("sha256")
    elif artifact == "harbor-result":
        result = receipt.get("harbor_result") or {}
        source = Path(result.get("path", ""))
        digest = result.get("sha256")
    else:
        raise RexJobRefused("rex_artifact_unknown", "pull")
    if not digest or not source.is_absolute():
        raise RexJobRefused("rex_artifact_digest_missing", "pull")
    destination = destination.absolute()
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"REX_SERVER", "REX_BLOCK", OSC7577_TOKEN_ENV}
    }
    try:
        with tempfile.TemporaryDirectory(dir=destination.parent) as directory:
            staged = Path(directory) / "download"
            _copy(session, source, staged, env)
            with staged.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                    raise RexJobRefused("rex_artifact_digest_mismatch", "pull")
                os.fsync(stream.fileno())
            os.replace(staged, destination)
    except OSError as error:
        raise RexJobRefused("rex_artifact_install_failed", "pull") from error
    return {"file": str(destination), "sha256": digest}


def _copy(session: str, source: Path, staged: Path, env: dict) -> None:
    try:
        subprocess.run(
            [
                "rex",
                "--autostart=false",
                "cp",
                "-s",
                session,
                "--",
                ":" + str(source),
                str(staged),
            ],
            check=True,
            env=env,
            timeout=LIMITS.rex_artifacts_copy_timeout_seconds,
        )
    except subprocess.TimeoutExpired as error:
        raise RexJobRefused("rex_artifact_copy_timeout", "pull") from error
    except subprocess.CalledProcessError as error:
        raise RexJobRefused("rex_artifact_copy_failed", "pull") from error
    except OSError as error:
        raise RexJobRefused("rex_artifact_transport_unavailable", "pull") from error
