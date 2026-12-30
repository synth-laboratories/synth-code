"""Local authority for a Core package. Never hand account identifiers to the worker."""

from __future__ import annotations

import hashlib
from pathlib import Path

from ..companion.storage import canonical

__all__ = ("core_authority",)


def _stamp(path: Path | None) -> tuple[int, int, int] | None:
    if path is None:
        return None
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino, info.st_ctime_ns


def _generation() -> tuple:
    from ..auth_session.profiles import synth_code_config_root
    from ..codex_sub import auth_path
    from ..edition import beta_env
    from ..synth_authority import default_credential_file

    configured = beta_env("SYNTH_AUTH_FILE")
    credentials = Path(configured).expanduser() if configured else default_credential_file()
    return (
        _stamp(synth_code_config_root() / "chatgpt-profile.json"),
        _stamp(auth_path()),
        _stamp(credentials),
    )


def core_authority(store: Path) -> str | None:
    """Empty means the original offline owner. Unreadable or changing identity never matches.

    Return to the same account after a profile replacement still requires fresh review.
    The private approval covers the current generation of the local sign-in files.
    """
    from ..manager_drafts import account_scope

    try:
        generation = _generation()
        owner = account_scope(f"core-tool.v1:{store.resolve()}")
        if generation != _generation():
            return None
    except (OSError, ValueError):
        return None
    if not owner and not any(generation):
        return ""
    return hashlib.sha256(canonical([owner, generation])).hexdigest()
