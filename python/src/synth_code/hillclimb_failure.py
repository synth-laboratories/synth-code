"""Project safe terminal diagnostics from Hillclimb's content-addressed effect receipts."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
from contextlib import closing
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from uuid import UUID

from zstandard import ZstdDecompressor, ZstdError

from .limits import LIMITS

__all__ = ["failure_evidence"]

_EFFECT_SUFFIX = re.compile(r"[0-9]{1,20}/[0-9]{1,20}")
_DIGEST = re.compile(r"[a-f0-9]{64}")
_LABEL = re.compile(r"[a-z_]{1,64}")
_TRANSPORT_STATUS = re.compile(r"HTTP status [1-5][0-9]{2} [A-Za-z -]{1,64}: upstream transport failed")
_REASON_PREFIX = "wire cost unavailable for "
_RECEIPT_BYTES_MAX = LIMITS.hillclimb_failure_receipt_bytes_max
_ZSTD_WINDOW_BYTES_MAX = LIMITS.hillclimb_failure_zstd_window_bytes_max
_SQLITE_TIMEOUT_SECONDS = LIMITS.hillclimb_failure_sqlite_timeout_seconds


def failure_evidence(root: Path, producer_run: UUID, lifecycle: str, reason: str | None) -> dict:
    """Return a verified proposal failure for the committed in-doubt operation, if available."""
    if lifecycle != "in_doubt" or reason is None or not reason.startswith(_REASON_PREFIX):
        return {}
    effect = reason.removeprefix(_REASON_PREFIX)
    prefix = f"{producer_run}/"
    if not effect.startswith(prefix) or not _EFFECT_SUFFIX.fullmatch(effect.removeprefix(prefix)):
        return {"failure_receipt_refusal": "operation_identity_mismatch"}

    ledger = root / "ledger.sqlite"
    try:
        if not stat.S_ISREG(ledger.lstat().st_mode):
            return {"failure_receipt_refusal": "ledger_unavailable"}
        with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True, timeout=_SQLITE_TIMEOUT_SECONDS)) as db:
            row = db.execute(
                "SELECT e.request_sha256, e.receipt_cas_sha256 FROM effects e, runs r "
                "WHERE e.effect_id=? AND r.run_id=? AND r.status=?",
                (effect, str(producer_run), lifecycle),
            ).fetchone()
    except FileNotFoundError:
        return {}
    except (OSError, sqlite3.Error):
        return {"failure_receipt_refusal": "ledger_unavailable"}
    if row is None or row[1] is None:
        return {}
    request_digest, digest = row
    if not all(isinstance(value, str) and _DIGEST.fullmatch(value) for value in row):
        return {"failure_receipt_refusal": "receipt_invalid"}

    path = root / "cas" / "sha256" / digest[:2] / f"{digest}.zst"
    try:
        if path.parent.resolve(strict=True) != path.parent:
            return {"failure_receipt_refusal": "receipt_unavailable"}
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                return {"failure_receipt_refusal": "receipt_unavailable"}
            compressed = file.read(_RECEIPT_BYTES_MAX + 1)
        if len(compressed) > _RECEIPT_BYTES_MAX:
            return {"failure_receipt_refusal": "receipt_invalid"}
        with ZstdDecompressor(max_window_size=_ZSTD_WINDOW_BYTES_MAX).stream_reader(BytesIO(compressed)) as stream:
            encoded = stream.read(_RECEIPT_BYTES_MAX + 1)
    except OSError:
        return {"failure_receipt_refusal": "receipt_unavailable"}
    except ZstdError:
        return {"failure_receipt_refusal": "receipt_invalid"}
    if len(encoded) > _RECEIPT_BYTES_MAX:
        return {"failure_receipt_refusal": "receipt_invalid"}
    if sha256(encoded).hexdigest() != digest:
        return {"failure_receipt_refusal": "receipt_hash_mismatch"}

    try:
        receipt = json.loads(encoded)
    except (ValueError, RecursionError):
        return {"failure_receipt_refusal": "receipt_invalid"}
    if not isinstance(receipt, dict) or len(receipt) != 1:
        return {"failure_receipt_refusal": "receipt_invalid"}
    if "proposal_failed" not in receipt:
        return {}
    failed = receipt["proposal_failed"]
    failure = failed.get("failure") if isinstance(failed, dict) else None
    if not isinstance(failure, dict) or failed.get("cost") != "absent":
        return {"failure_receipt_refusal": "receipt_invalid"}
    role, failure_class, attempts, detail = (
        failure.get(key) for key in ("role", "class", "attempts", "detail")
    )
    if (
        not isinstance(role, str) or not _LABEL.fullmatch(role)
        or not isinstance(failure_class, str) or not _LABEL.fullmatch(failure_class)
        or type(attempts) is not int or not 1 <= attempts <= 2**32 - 1
    ):
        return {"failure_receipt_refusal": "receipt_invalid"}
    return {"failure_receipt": {
        "producer_run": str(producer_run),
        "effect_id": effect,
        "request_sha256": request_digest,
        "receipt_sha256": digest,
        "role": role,
        "failure_class": failure_class,
        "attempts": attempts,
        # Arbitrary provider bodies can contain request data. Keep only the transport status line.
        "detail": detail if isinstance(detail, str) and _TRANSPORT_STATUS.fullmatch(detail) else None,
    }}
