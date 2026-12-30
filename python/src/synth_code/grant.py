"""Read an explicitly supplied customer grant. Its issuer owns refresh and expiry."""

from __future__ import annotations

import json
import os
import stat
import time
from pathlib import Path

from .edition import beta_env
from .shoal import ShoalError


def read(origin, *, side=False, session_credential=None, force_side_refresh=False):
    """The (token, organization) for `origin`.

    `session_credential` is the renewing lease reader used when no grant file or session
    token is supplied; it defaults to the process-wide renewer (SYN-6704) and tests inject a fake.
    """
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
        if side:
            from . import side_grant

            granted = side_grant.current(origin)
            if granted is not None:
                return granted.token, granted.organization
            if force_side_refresh:
                from .side_enrollment import recover_side_route_credential

                return recover_side_route_credential(force_refresh=True)
            from .side_enrollment import active_side_credential

            return active_side_credential()
        if session_credential is None:
            from .lease_renewal import session_credential

            if enrollment.own_record()[0] is None:
                with enrollment.changing_credentials(create=False):
                    enrollment.inference_record()

        token, lease = session_credential()
        return token, lease["binding"]["org_id"]
    return token, beta_env("SYNTH_CODE_ORG")


def read_side(origin, *, force_refresh: bool = False, seams=None):
    """Resolve a side-route credential with explicit free-only recovery and latching."""
    from . import enrollment

    if beta_env("SYNTH_CODE_INFERENCE_GRANT_FILE") or beta_env("SYNTH_CODE_INFERENCE_SESSION"):
        return read(origin, side=True)
    if origin.rstrip("/") != enrollment.SHOAL:
        raise ShoalError("inference_grant_origin_mismatch", status=403)
    from .side_enrollment import recover_side_route_credential

    return recover_side_route_credential(seams, force_refresh=force_refresh)


def side_renewable(origin):
    """Whether `read(origin, side=True)` hands out a side lease of ours. A side grant ends with its issuer."""
    from . import side_grant

    return renewable(origin) and side_grant.current(origin) is None


def renewable(origin):
    """Whether `read(origin)` hands out the renewing Inkling session lease (SYN-6704).

    Only that lease may be renewed after Shoal refuses it; a grant file or a supplied
    session token is owned by its issuer.
    """
    if beta_env("SYNTH_CODE_INFERENCE_GRANT_FILE") or beta_env("SYNTH_CODE_INFERENCE_SESSION"):
        return False
    from . import enrollment

    return origin.rstrip("/") == enrollment.SHOAL


def _is_private_regular_file(path_str: str) -> bool:
    """True only when `path_str` is an existing non-symlink, owner-only regular file within 16 KiB."""
    try:
        meta = os.lstat(Path(path_str))
    except OSError:
        return False
    return (
        stat.S_ISREG(meta.st_mode)
        and meta.st_uid == os.getuid()
        and not (meta.st_mode & 0o077)
        and meta.st_size <= 16384
    )


def available():
    """Whether a preissued beta inference credential is actually available to `read()` (SYN-6598)."""
    path = beta_env("SYNTH_CODE_INFERENCE_GRANT_FILE")
    if path:
        # `read()` strictly takes `SYNTH_CODE_INFERENCE_GRANT_FILE` over session env without fallback.
        return _is_private_regular_file(path)
    return bool(beta_env("SYNTH_CODE_INFERENCE_SESSION"))
