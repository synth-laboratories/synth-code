"""Read an explicitly supplied customer grant. Its issuer owns refresh and expiry."""

from __future__ import annotations

import json
import os
import stat
import time
from pathlib import Path

from .edition import beta_env
from .shoal import ShoalError


def read(origin):
    path = beta_env("SYNTH_CODE_INFERENCE_GRANT_FILE")
    if path:
        fd = os.open(Path(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd) as f:
            meta = os.fstat(f.fileno())
            if (
                not stat.S_ISREG(meta.st_mode)
                or meta.st_uid != os.getuid()
                or meta.st_mode & 0o077
                or meta.st_size > 16384
            ):
                raise ValueError("Expected a private customer grant file")
            value = json.load(f)
        if (
            value["origin"].rstrip("/") != origin.rstrip("/")
            or value.get("model") != "inkling-2-mini"
            or not value.get("organization")
        ):
            raise ShoalError("inference_grant_scope_mismatch", status=403)
        if (
            beta_env("SYNTH_CODE_ORG")
            and beta_env("SYNTH_CODE_ORG") != value["organization"]
        ):
            raise ShoalError("inference_grant_organization_mismatch", status=403)
        expiry = value.get("expires_at")
        if type(expiry) not in (int, float) or expiry <= time.time():
            raise ShoalError("inference_grant_expired", status=401)
        return value["token"], value["organization"]
    token = beta_env("SYNTH_CODE_INFERENCE_SESSION")
    from . import enrollment

    if origin.rstrip("/") != enrollment.SHOAL:
        raise ShoalError("inference_grant_origin_mismatch", status=403)
    if not token:
        token, lease = enrollment.active()
        return token, lease["binding"]["org_id"]
    return token, beta_env("SYNTH_CODE_ORG")


def available():
    return bool(
        beta_env("SYNTH_CODE_INFERENCE_SESSION")
        or beta_env("SYNTH_CODE_INFERENCE_GRANT_FILE")
    )
