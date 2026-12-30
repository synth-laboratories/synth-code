"""Fail-closed offline auto-seal bootstrap and receipt store for `default_on` backend packs."""

from __future__ import annotations

import errno
import json
import os
import re
import stat
from collections.abc import Mapping, Sequence
from importlib import metadata
from pathlib import Path
from typing import Any
from uuid import uuid4

from synth_code_plugins._sdk.backend_environment import (
    DEFAULT_ON_PACKS,
    bundled_backend,
    ensure_environment,
    plugin_envs_root,
)
from synth_code_plugins._sdk.backend_process import BackendRefused

from .limits import LIMITS
from .side_agents_preference import (
    SideAgentsPreferenceError,
    load_side_agents_preference,
    preference_state_dir_for,
)

__all__ = [
    "SEALS_FILENAME",
    "SEALS_SCHEMA",
    "bootstrap_again",
    "bootstrap_default_on_packs",
    "read_default_on_seal",
    "remove_default_on_seals",
    "write_default_on_seals",
]

SEALS_FILENAME = "default-on-seals.json"
SEALS_SCHEMA = "synth.default-on-seals.v1"

_SEALS_BYTES_MAX = LIMITS.runtime_registry_credential_bytes_max
_ALLOWED_PACKS = frozenset(DEFAULT_ON_PACKS)
_TOP_KEYS = frozenset({"schema", "packs"})
_SEALED_KEYS = frozenset({"status", "digest"})
_FAILED_REQUIRED_KEYS = frozenset({"status", "code", "stage", "cause"})
_FAILED_ALLOWED_KEYS = _FAILED_REQUIRED_KEYS | frozenset({"detail"})
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}\Z", re.ASCII)


def _reject_json_constant(token: str) -> Any:
    raise BackendRefused("default_on_seals_corrupt", "activate", f"disallowed_json_{token}")


def _validate_state_dir(state_dir: Path, *, stage: str, missing_ok: bool) -> bool:
    try:
        info = os.lstat(state_dir)
    except FileNotFoundError:
        if missing_ok:
            return False
        raise BackendRefused("default_on_seals_invalid", stage, "state_dir_missing") from None
    except OSError as error:
        raise BackendRefused("default_on_seals_unreadable", stage, type(error).__name__) from error
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise BackendRefused("default_on_seals_path_invalid", stage, "state_dir_not_directory")
    return True


def _validate_packs(packs: object, *, stage: str) -> dict[str, dict[str, str]]:
    if not isinstance(packs, Mapping):
        raise BackendRefused("default_on_seals_corrupt", stage, "packs_not_object")
    validated: dict[str, dict[str, str]] = {}
    for pack, raw_entry in packs.items():
        if type(pack) is not str or pack not in _ALLOWED_PACKS:
            raise BackendRefused("default_on_seals_corrupt", stage, "pack_not_default_on")
        if not isinstance(raw_entry, Mapping):
            raise BackendRefused("default_on_seals_corrupt", stage, "entry_not_object")
        status = raw_entry.get("status")
        keys = frozenset(raw_entry.keys())
        if status == "sealed":
            digest = raw_entry.get("digest")
            if keys != _SEALED_KEYS or type(digest) is not str or _DIGEST_RE.fullmatch(digest) is None:
                raise BackendRefused("default_on_seals_corrupt", stage, "invalid_sealed_entry")
            validated[pack] = {"status": "sealed", "digest": digest}
        elif status == "failed":
            if not (_FAILED_REQUIRED_KEYS <= keys <= _FAILED_ALLOWED_KEYS):
                raise BackendRefused("default_on_seals_corrupt", stage, "invalid_failed_keys")
            entry: dict[str, str] = {"status": "failed"}
            for field in ("code", "stage", "cause"):
                value = raw_entry.get(field)
                if type(value) is not str or not value.strip():
                    raise BackendRefused("default_on_seals_corrupt", stage, f"invalid_{field}")
                entry[field] = value
            if "detail" in raw_entry:
                detail = raw_entry["detail"]
                if type(detail) is not str:
                    raise BackendRefused("default_on_seals_corrupt", stage, "invalid_detail")
                entry["detail"] = detail
            validated[pack] = entry
        else:
            raise BackendRefused("default_on_seals_corrupt", stage, "invalid_status")
    return validated


def _check_target_not_special(target: Path, *, stage: str) -> None:
    try:
        info = os.lstat(target)
    except FileNotFoundError:
        return
    except OSError as error:
        raise BackendRefused("default_on_seals_unreadable", stage, type(error).__name__) from error
    if stat.S_ISLNK(info.st_mode):
        raise BackendRefused("default_on_seals_symlink_refused", stage, "symlink_refused")
    if not stat.S_ISREG(info.st_mode):
        raise BackendRefused("default_on_seals_not_regular", stage, "not_regular")


def _fsync_directory(directory: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
    dir_fd = os.open(directory, flags)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def read_default_on_seal(state_dir: Path, pack: str) -> dict[str, str] | None:
    """Return the validated bootstrap seal record for `default_on` `pack`, or `None` when absent."""
    if pack not in _ALLOWED_PACKS:
        return None
    root = Path(state_dir)
    if not _validate_state_dir(root, stage="activate", missing_ok=True):
        return None
    path = root / SEALS_FILENAME
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise BackendRefused("default_on_seals_symlink_refused", "activate", "symlink_refused") from error
        raise BackendRefused("default_on_seals_unreadable", "activate", type(error).__name__) from error
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise BackendRefused("default_on_seals_not_regular", "activate", "not_regular")
        if info.st_size > _SEALS_BYTES_MAX:
            raise BackendRefused("default_on_seals_corrupt", "activate", "exceeds_byte_limit")
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            raw = stream.read(_SEALS_BYTES_MAX + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > _SEALS_BYTES_MAX:
        raise BackendRefused("default_on_seals_corrupt", "activate", "exceeds_byte_limit")
    try:
        document = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
    except BackendRefused:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise BackendRefused("default_on_seals_corrupt", "activate", "invalid_json") from error
    if not isinstance(document, dict) or frozenset(document.keys()) != _TOP_KEYS:
        raise BackendRefused("default_on_seals_corrupt", "activate", "invalid_keys")
    if document["schema"] != SEALS_SCHEMA:
        raise BackendRefused("default_on_seals_schema_invalid", "activate", "unsupported_schema")
    packs = _validate_packs(document["packs"], stage="activate")
    entry = packs.get(pack)
    return dict(entry) if entry is not None else None


def write_default_on_seals(state_dir: Path, packs: Mapping[str, Mapping[str, str]]) -> None:
    """Atomically write `state_dir/default-on-seals.json` with mode `0o600` (`O_NOFOLLOW`)."""
    root = Path(state_dir)
    _validate_state_dir(root, stage="bootstrap", missing_ok=False)
    validated = _validate_packs(packs, stage="bootstrap")
    target = root / SEALS_FILENAME
    _check_target_not_special(target, stage="bootstrap")
    payload = {"schema": SEALS_SCHEMA, "packs": validated}
    encoded = (json.dumps(payload, sort_keys=True, indent=2, allow_nan=False) + "\n").encode("utf-8")
    tmp_path = root / f".{SEALS_FILENAME}.{uuid4().hex}.tmp"
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = os.open(tmp_path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            fd = -1
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, target)
        _fsync_directory(root)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp_path)
        except FileNotFoundError:
            pass
        raise


def remove_default_on_seals(state_dir: Path) -> None:
    """Remove `state_dir/default-on-seals.json` if it is a regular file; refuse symlinks."""
    root = Path(state_dir)
    if not _validate_state_dir(root, stage="bootstrap", missing_ok=True):
        return
    target = root / SEALS_FILENAME
    _check_target_not_special(target, stage="bootstrap")
    try:
        os.unlink(target)
    except FileNotFoundError:
        return


def bootstrap_default_on_packs(
    state_dir: Path,
    *,
    envs_root: Path | None = None,
    packs: Sequence[str] | None = None,
) -> dict[str, dict[str, str]]:
    """Seal preference-enabled `default_on` backend packs strictly offline and persist receipts."""
    root = Path(state_dir)
    _validate_state_dir(root, stage="bootstrap", missing_ok=False)
    requested = DEFAULT_ON_PACKS if packs is None else tuple(dict.fromkeys(packs))
    for pack in requested:
        if pack not in _ALLOWED_PACKS:
            raise BackendRefused("plugin_not_allowed", "bootstrap", "default_on_pack_required")
    try:
        preference = load_side_agents_preference(preference_state_dir_for(root))
    except SideAgentsPreferenceError as error:
        remove_default_on_seals(root)
        raise BackendRefused(error.code, "bootstrap", error.detail) from error
    allowed = tuple(pack for pack in requested if preference.pack_enabled(pack))
    if not allowed:
        remove_default_on_seals(root)
        return {}
    target_envs = plugin_envs_root(envs_root)
    results: dict[str, dict[str, str]] = {}
    for pack in allowed:
        try:
            backend = bundled_backend(pack)
            ensure_environment(backend, target_envs, offline=True)
        except metadata.PackageNotFoundError:
            results[pack] = {
                "status": "failed",
                "code": "plugin_backend_absent",
                "stage": "discover",
                "cause": "package_metadata_missing",
            }
        except BackendRefused as refusal:
            entry: dict[str, str] = {
                "status": "failed",
                "code": refusal.code,
                "stage": refusal.stage,
                "cause": refusal.cause,
            }
            if refusal.detail:
                entry["detail"] = refusal.detail
            results[pack] = entry
        else:
            if _DIGEST_RE.fullmatch(backend.digest) is None:
                raise BackendRefused("plugin_integrity_failed", "bootstrap", "invalid_digest")
            results[pack] = {"status": "sealed", "digest": backend.digest}
    write_default_on_seals(root, results)
    return results


def bootstrap_again(state_dir: Path, pack: str, *, envs_root: Path | None = None) -> dict[str, str] | None:
    """Ask for PACK once more. None: the person switched it off.

    The receipts are written as one file, so the packs that already have one are asked for with it.
    """
    root = Path(state_dir)
    packs = [each for each in DEFAULT_ON_PACKS if each == pack or read_default_on_seal(root, each) is not None]
    return bootstrap_default_on_packs(root, envs_root=envs_root, packs=packs).get(pack)
