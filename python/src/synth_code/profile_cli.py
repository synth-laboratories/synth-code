"""Workspace profile lifecycle (`init`, `show`, `revert`) and cross-run persistence."""

from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from .limits import LIMITS
from .session import starter
from .side_agents_preference import (
    SideAgentsPreferenceError,
    apply_to_starter_profile,
    preference_state_dir_for,
)

__all__ = [
    "PROFILE_DIR_NAME",
    "PROFILE_FILENAME",
    "PROFILE_PREV_FILENAME",
    "ProfileCliRefused",
    "ProfileMutationReceipt",
    "WorkspaceProfile",
    "backup_path",
    "init_workspace_profile",
    "parsers",
    "profile_path",
    "resolve_initial_profile",
    "revert_workspace_profile",
    "run_cli",
    "save_workspace_profile",
    "show_workspace_profile",
    "starter_workspace_profile",
]

PROFILE_DIR_NAME = ".synth-code"
PROFILE_FILENAME = "profile.json"
PROFILE_PREV_FILENAME = "profile.prev.json"

_VALID_PACK_SWITCHES = frozenset({"on", "off"})
_PROFILE_BYTES_MAX = LIMITS.rex_selection_content_bytes_max


class ProfileCliRefused(ValueError):
    """Fail-closed typed refusal when reading, validating, or persisting workspace profiles."""

    def __init__(
        self,
        code: str,
        stage: str,
        detail: str,
        *,
        ids: dict[str, object] | None = None,
    ) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.stage = stage
        self.detail = detail
        self.ids = ids

    def payload(self) -> dict[str, object]:
        body: dict[str, object] = {
            "service": "synth-code-profile",
            "stage": self.stage,
            "code": self.code,
            "detail": self.detail,
        }
        if self.ids:
            body["ids"] = self.ids
        return body


@dataclass(frozen=True, slots=True)
class WorkspaceProfile:
    """Active profile snapshot inspected for a workspace."""

    source: Literal["workspace", "default"]
    path: Path | None
    backup_path: Path
    has_backup: bool
    profile: dict[str, Any]
    sha256: str

    def to_payload(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "path": None if self.path is None else str(self.path),
            "backup_path": str(self.backup_path),
            "has_backup": self.has_backup,
            "sha256": self.sha256,
            "profile": dict(self.profile),
        }


@dataclass(frozen=True, slots=True)
class ProfileMutationReceipt:
    """Receipt returned after atomically initializing, saving, or reverting a profile."""

    action: Literal["init", "save", "revert"]
    path: Path
    backup_path: Path | None
    backed_up: bool
    sha256: str
    profile: dict[str, Any]

    def to_payload(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "path": str(self.path),
            "backup_path": None if self.backup_path is None else str(self.backup_path),
            "backed_up": self.backed_up,
            "sha256": self.sha256,
            "profile": dict(self.profile),
        }


def profile_path(workspace: Path) -> Path:
    """Canonical workspace profile path: `<workspace>/.synth-code/profile.json`."""
    return Path(workspace) / PROFILE_DIR_NAME / PROFILE_FILENAME


def backup_path(workspace: Path) -> Path:
    """Canonical previous workspace profile backup path."""
    return Path(workspace) / PROFILE_DIR_NAME / PROFILE_PREV_FILENAME


def _reject_json_constant(token: str) -> Any:
    raise ProfileCliRefused("profile_corrupt", "parse", f"disallowed JSON constant {token!r}")


def _encode_profile(profile: Mapping[str, Any]) -> bytes:
    try:
        return (json.dumps(dict(profile), indent=2, allow_nan=False) + "\n").encode("utf-8")
    except (TypeError, ValueError) as error:
        raise ProfileCliRefused("profile_corrupt", "encode", f"profile is not serializable JSON: {error}") from error


def _validate_profile(document: object, *, stage: str) -> dict[str, Any]:
    if not isinstance(document, dict):
        raise ProfileCliRefused("profile_corrupt", stage, "profile root must be a JSON object")
    protocol = document.get("protocol")
    if type(protocol) is not int or protocol != 1:
        raise ProfileCliRefused("profile_corrupt", stage, "profile `protocol` must equal 1")
    if "subagents" in document:
        switch = document["subagents"]
        if type(switch) is not str or switch not in _VALID_PACK_SWITCHES:
            raise ProfileCliRefused(
                "profile_subagents_invalid",
                stage,
                "profile `subagents` must be 'on' or 'off'",
            )
    if "advisor" in document and type(document["advisor"]) is not bool:
        raise ProfileCliRefused("profile_advisor_invalid", stage, "profile `advisor` must be a boolean")
    return dict(document)


def _parse_profile_bytes(raw: bytes, *, stage: str, path: Path) -> dict[str, Any]:
    try:
        document = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
    except ProfileCliRefused as error:
        raise ProfileCliRefused(error.code, stage, error.detail, ids={"path": str(path)}) from error
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ProfileCliRefused("profile_corrupt", stage, f"invalid JSON: {error}", ids={"path": str(path)}) from error
    return _validate_profile(document, stage=stage)


def _validate_profile_dir(directory: Path, *, create: bool, stage: str) -> Path:
    try:
        info = os.lstat(directory)
    except FileNotFoundError:
        if not create:
            raise
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = os.lstat(directory)
    except OSError as error:
        raise ProfileCliRefused(
            "profile_unreadable",
            stage,
            f"unable to inspect profile directory: {error}",
            ids={"path": str(directory)},
        ) from error
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise ProfileCliRefused(
            "profile_dir_invalid",
            stage,
            "profile directory must be a real directory",
            ids={"path": str(directory)},
        )
    return directory


def _read_regular_bytes(path: Path, *, missing_code: str, stage: str) -> bytes:
    # Without O_NONBLOCK, opening a named pipe waits for a writer.
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        fd = os.open(path, flags)
    except FileNotFoundError as error:
        raise ProfileCliRefused(missing_code, stage, f"profile file not found: {path}", ids={"path": str(path)}) from error
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise ProfileCliRefused(
                "profile_symlink_refused",
                stage,
                f"profile path must not be a symlink: {path}",
                ids={"path": str(path)},
            ) from error
        raise ProfileCliRefused(
            "profile_unreadable",
            stage,
            f"unable to open profile file: {error}",
            ids={"path": str(path)},
        ) from error
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ProfileCliRefused(
                "profile_not_regular",
                stage,
                f"profile path must be a regular file: {path}",
                ids={"path": str(path)},
            )
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            raw = stream.read(_PROFILE_BYTES_MAX + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > _PROFILE_BYTES_MAX:
        raise ProfileCliRefused(
            "profile_too_large",
            stage,
            "profile file exceeds byte limit",
            ids={"path": str(path)},
        )
    return raw


def _fsync_directory(directory: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
    dir_fd = os.open(directory, flags)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _assert_not_symlink_or_special(path: Path, *, stage: str) -> bool:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError as error:
        raise ProfileCliRefused(
            "profile_unreadable",
            stage,
            f"unable to inspect profile file: {error}",
            ids={"path": str(path)},
        ) from error
    if stat.S_ISLNK(info.st_mode):
        raise ProfileCliRefused(
            "profile_symlink_refused",
            stage,
            f"profile path must not be a symlink: {path}",
            ids={"path": str(path)},
        )
    if not stat.S_ISREG(info.st_mode):
        raise ProfileCliRefused(
            "profile_not_regular",
            stage,
            f"profile path must be a regular file: {path}",
            ids={"path": str(path)},
        )
    return True


def _atomic_write_private(target: Path, encoded: bytes, *, stage: str) -> None:
    if len(encoded) > _PROFILE_BYTES_MAX:
        raise ProfileCliRefused(
            "profile_too_large",
            stage,
            "encoded profile exceeds byte limit",
            ids={"path": str(target)},
        )
    _assert_not_symlink_or_special(target, stage=stage)
    parent = target.parent
    tmp_path = parent / f".{target.name}.{uuid4().hex}.tmp"
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = -1
    try:
        fd = os.open(tmp_path, flags, 0o600)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            fd = -1
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, target)
        _fsync_directory(parent)
    except ProfileCliRefused:
        raise
    except OSError as error:
        raise ProfileCliRefused(
            "profile_write_failed",
            stage,
            f"unable to write profile atomically: {error}",
            ids={"path": str(target)},
        ) from error
    finally:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp_path)
        except FileNotFoundError:
            pass


def starter_workspace_profile(base_profile: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Return the starter profile with `subagents` explicitly kept `"on"` (and `advisor` `True`).

    Rust's `profiles::PackSwitch` uses `"on"` / `"off"`, and omits-means-off; writing `"subagents": "on"`
    ensures applying the generated template mid-run never silently disables side agents.
    """
    raw = dict(starter() if base_profile is None else base_profile)
    validated = _validate_profile(raw, stage="init")
    if "subagents" not in validated:
        validated["subagents"] = "on"
    if "advisor" not in validated:
        validated["advisor"] = validated["subagents"] == "on"
    return validated


def _write_with_backup(
    workspace: Path,
    profile: Mapping[str, Any],
    *,
    action: Literal["init", "save"],
) -> ProfileMutationReceipt:
    validated = _validate_profile(profile, stage=action)
    target = profile_path(workspace)
    backup = backup_path(workspace)
    _validate_profile_dir(target.parent, create=True, stage=action)
    backed_up = False
    if _assert_not_symlink_or_special(target, stage=action):
        existing = _read_regular_bytes(target, missing_code="profile_missing", stage=action)
        _atomic_write_private(backup, existing, stage=action)
        backed_up = True
    encoded = _encode_profile(validated)
    _atomic_write_private(target, encoded, stage=action)
    return ProfileMutationReceipt(
        action=action,
        path=target,
        backup_path=backup if backed_up else None,
        backed_up=backed_up,
        sha256=hashlib.sha256(encoded).hexdigest(),
        profile=validated,
    )


def init_workspace_profile(
    workspace: Path,
    *,
    base_profile: Mapping[str, Any] | None = None,
) -> ProfileMutationReceipt:
    """Atomically write the workspace starter profile, backing up any prior file."""
    return _write_with_backup(workspace, starter_workspace_profile(base_profile), action="init")


def save_workspace_profile(workspace: Path, profile: Mapping[str, Any]) -> ProfileMutationReceipt:
    """Atomically persist a validated workspace profile, backing up any prior file."""
    return _write_with_backup(workspace, profile, action="save")


def _apply_preference(profile: Mapping[str, Any], *, state_dir: Path | None, stage: str) -> dict[str, Any]:
    try:
        resolved_state = preference_state_dir_for(state_dir)
        return apply_to_starter_profile(profile, state_dir=resolved_state)
    except SideAgentsPreferenceError as error:
        raise ProfileCliRefused(error.code, stage, error.detail) from error


def show_workspace_profile(workspace: Path, *, state_dir: Path | None = None) -> WorkspaceProfile:
    """Return the persisted workspace profile or the effective packaged default when absent."""
    target = profile_path(workspace)
    backup = backup_path(workspace)
    try:
        _validate_profile_dir(target.parent, create=False, stage="show")
    except FileNotFoundError:
        default_profile = _apply_preference(starter(), state_dir=state_dir, stage="show")
        encoded = _encode_profile(default_profile)
        return WorkspaceProfile(
            source="default",
            path=None,
            backup_path=backup,
            has_backup=False,
            profile=default_profile,
            sha256=hashlib.sha256(encoded).hexdigest(),
        )
    has_backup = _assert_not_symlink_or_special(backup, stage="show")
    if not _assert_not_symlink_or_special(target, stage="show"):
        default_profile = _apply_preference(starter(), state_dir=state_dir, stage="show")
        encoded = _encode_profile(default_profile)
        return WorkspaceProfile(
            source="default",
            path=None,
            backup_path=backup,
            has_backup=has_backup,
            profile=default_profile,
            sha256=hashlib.sha256(encoded).hexdigest(),
        )
    raw = _read_regular_bytes(target, missing_code="profile_missing", stage="show")
    parsed = _parse_profile_bytes(raw, stage="show", path=target)
    return WorkspaceProfile(
        source="workspace",
        path=target,
        backup_path=backup,
        has_backup=has_backup,
        profile=parsed,
        sha256=hashlib.sha256(raw).hexdigest(),
    )


def revert_workspace_profile(workspace: Path) -> ProfileMutationReceipt:
    """Atomically restore `.synth-code/profile.prev.json` over `.synth-code/profile.json`."""
    target = profile_path(workspace)
    backup = backup_path(workspace)
    try:
        _validate_profile_dir(target.parent, create=False, stage="revert")
    except FileNotFoundError as error:
        raise ProfileCliRefused(
            "profile_backup_missing",
            "revert",
            f"no previous profile backup exists at {backup}",
            ids={"path": str(backup)},
        ) from error
    raw = _read_regular_bytes(backup, missing_code="profile_backup_missing", stage="revert")
    parsed = _parse_profile_bytes(raw, stage="revert", path=backup)
    _atomic_write_private(target, raw, stage="revert")
    try:
        os.unlink(backup)
        _fsync_directory(target.parent)
    except OSError as error:
        raise ProfileCliRefused(
            "profile_write_failed",
            "revert",
            f"restored profile but failed to clear backup: {error}",
            ids={"path": str(backup)},
        ) from error
    return ProfileMutationReceipt(
        action="revert",
        path=target,
        backup_path=backup,
        backed_up=False,
        sha256=hashlib.sha256(raw).hexdigest(),
        profile=parsed,
    )


def resolve_initial_profile(
    workspace: Path | None,
    *,
    state_dir: Path | None = None,
    override_path: Path | None = None,
) -> dict[str, Any]:
    """Resolve the startup profile: explicit override, else workspace file, else packaged default."""
    if override_path is not None:
        raw = _read_regular_bytes(Path(override_path), missing_code="profile_override_missing", stage="load")
        parsed = _parse_profile_bytes(raw, stage="load", path=Path(override_path))
        return _apply_preference(parsed, state_dir=state_dir, stage="load")
    if workspace is not None:
        target = profile_path(workspace)
        try:
            _validate_profile_dir(target.parent, create=False, stage="load")
        except FileNotFoundError:
            return _apply_preference(starter(), state_dir=state_dir, stage="load")
        if _assert_not_symlink_or_special(target, stage="load"):
            raw = _read_regular_bytes(target, missing_code="profile_missing", stage="load")
            parsed = _parse_profile_bytes(raw, stage="load", path=target)
            return _apply_preference(parsed, state_dir=state_dir, stage="load")
    return _apply_preference(starter(), state_dir=state_dir, stage="load")


def parsers(command: argparse.ArgumentParser) -> None:
    """Register `synth-code profile init|show|revert` subcommands."""
    verbs = command.add_subparsers(dest="profile_action", required=True)
    for verb, help_text in (
        ("init", "Write a starter workspace profile under .synth-code/profile.json"),
        ("show", "Show the active workspace profile or packaged default"),
        ("revert", "Restore the previous workspace profile backup"),
    ):
        sub = verbs.add_parser(verb, help=help_text)
        sub.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON output")


def run_cli(args: Mapping[str, Any], *, workspace: Path, state_dir: Path | None = None) -> str:
    """Execute a parsed `profile` subcommand and return rendered stdout text."""
    action = args["profile_action"]
    as_json = bool(args.get("as_json"))
    if action == "init":
        receipt = init_workspace_profile(workspace)
        if as_json:
            return json.dumps(receipt.to_payload(), allow_nan=False)
        suffix = f" (backup: {receipt.backup_path})" if receipt.backed_up else ""
        return f"profile: initialized {receipt.path}{suffix}"
    if action == "show":
        view = show_workspace_profile(workspace, state_dir=state_dir)
        if as_json:
            return json.dumps(view.to_payload(), allow_nan=False)
        header = (
            f"source: workspace ({view.path})"
            if view.source == "workspace"
            else "source: packaged default"
        )
        return f"{header}\n{json.dumps(view.profile, indent=2, allow_nan=False)}"
    if action == "revert":
        receipt = revert_workspace_profile(workspace)
        if as_json:
            return json.dumps(receipt.to_payload(), allow_nan=False)
        return f"profile: reverted {receipt.path}"
    raise ProfileCliRefused("profile_action_unknown", "cli", f"unknown profile action: {action!r}")
