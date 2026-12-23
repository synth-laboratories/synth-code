from __future__ import annotations

"""Offline research exchange contract (SUB-1012). See docs/notebook-package.md."""

import hashlib
import json
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .credential_files import project_credential
from .limits import LIMITS

__all__ = ["PackageValidationError", "ValidatedPackage", "revision_digest", "validate_package"]

SCHEMA_VERSION = 1
MANIFEST_BYTES_MAX = LIMITS.notebook_package_manifest_bytes_max
ARTIFACT_BYTES_MAX = LIMITS.notebook_package_artifact_bytes_max
PACKAGE_BYTES_MAX = LIMITS.notebook_package_package_bytes_max
ENTRIES_MAX = LIMITS.notebook_package_entries_max
PATH_DEPTH_MAX = LIMITS.notebook_package_path_depth_max
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_DIGEST = re.compile(r"[a-f0-9]{64}")
_COMPONENT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
_FIELDS = {
    "schema_version",
    "project_id",
    "revision",
    "parent_revision",
    "authors",
    "rights",
    "artifacts",
    "claims",
    "omissions",
    "tool_requirements",
}


class PackageValidationError(ValueError):
    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        super().__init__(f"{code}: {detail}")


@dataclass(frozen=True, slots=True)
class ValidatedPackage:
    revision: str
    parent_revision: str | None
    project_id: str
    artifact_ids: frozenset[str]
    claim_ids: frozenset[str]
    omitted_ids: frozenset[str]


def revision_digest(manifest: Mapping[str, Any]) -> str:
    """Hash the canonical manifest, which contains the digests of payload bytes."""
    content = {key: value for key, value in manifest.items() if key != "revision"}
    try:
        encoded = json.dumps(
            content, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("ascii")
    except (TypeError, ValueError, RecursionError) as error:
        raise PackageValidationError("invalid_manifest", "canonical JSON required") from error
    return hashlib.sha256(encoded).hexdigest()


def validate_package(directory: Path) -> ValidatedPackage:
    """Read a materialized exchange directory without importing or executing its content."""
    try:
        root = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            return _validate_directory(root, directory)
        finally:
            os.close(root)
    except OSError as error:
        raise PackageValidationError(
            "package_io", f"filesystem refused read ({error.errno})"
        ) from error


def _validate_directory(root: int, folder: Path) -> ValidatedPackage:
    try:
        raw = json.loads(
            _read(root, folder, "manifest.json", MANIFEST_BYTES_MAX), object_pairs_hook=_unique_object
        )
    except PackageValidationError:
        raise
    except (ValueError, RecursionError) as error:
        raise PackageValidationError("invalid_manifest", "invalid JSON") from error
    if not isinstance(raw, dict) or "schema_version" not in raw:
        raise PackageValidationError("invalid_manifest", "missing schema version")
    if type(raw["schema_version"]) is not int or raw["schema_version"] != SCHEMA_VERSION:
        raise PackageValidationError("unsupported_version", "expected schema version 1")
    manifest = _object(raw, _FIELDS)
    project_id = _identifier(manifest["project_id"])
    revision = _digest(manifest["revision"])
    parent = manifest["parent_revision"]
    if parent is not None:
        _digest(parent)
    if parent == revision or revision_digest(manifest) != revision:
        raise PackageValidationError("revision_mismatch", "manifest digest differs")
    authors = _unique_strings(manifest["authors"])
    if not authors:
        raise PackageValidationError("invalid_manifest", "attribution required")
    _text(manifest["rights"])
    tools = _list(manifest["tool_requirements"])
    tool_names: set[str] = set()
    for item in tools:
        tool = _object(item, {"name", "version"})
        name = _identifier(tool["name"])
        _insert(tool_names, name)
        _text(tool["version"])

    all_ids: set[str] = set()
    omitted: set[str] = set()
    for item in _list(manifest["omissions"]):
        omission = _object(item, {"id", "reason"})
        identifier = _identifier(omission["id"])
        _insert(all_ids, identifier)
        omitted.add(identifier)
        _text(omission["reason"])

    artifacts: set[str] = set()
    paths: set[str] = {"manifest.json"}
    total_bytes = 0
    for item in _list(manifest["artifacts"]):
        artifact = _object(item, {"id", "path", "sha256"})
        identifier = _identifier(artifact["id"])
        _insert(all_ids, identifier)
        artifacts.add(identifier)
        path = _path(artifact["path"])
        _insert(paths, path)
        data = _read(root, folder, path, min(ARTIFACT_BYTES_MAX, PACKAGE_BYTES_MAX - total_bytes))
        total_bytes += len(data)
        if hashlib.sha256(data).hexdigest() != _digest(artifact["sha256"]):
            raise PackageValidationError("artifact_mismatch", identifier)

    claims: set[str] = set()
    for item in _list(manifest["claims"]):
        claim = _object(
            item, {"id", "statement", "status", "required_evidence", "omitted_evidence"}
        )
        identifier = _identifier(claim["id"])
        _insert(all_ids, identifier)
        claims.add(identifier)
        _text(claim["statement"])
        if claim["status"] not in ("author_statement", "checker_receipt", "independent_review"):
            raise PackageValidationError("invalid_manifest", "unknown evidence status")
        required = _unique_strings(claim["required_evidence"], identifiers=True)
        unavailable = _unique_strings(claim["omitted_evidence"], identifiers=True)
        if not required <= artifacts or not unavailable <= omitted:
            raise PackageValidationError("dangling_evidence", identifier)
        if claim["status"] != "author_statement" and not required:
            raise PackageValidationError("dangling_evidence", identifier)

    _verify_inventory(root, paths)
    return ValidatedPackage(
        revision, parent, project_id, frozenset(artifacts), frozenset(claims), frozenset(omitted)
    )


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise PackageValidationError("duplicate_id", "duplicate JSON member")
        result[key] = value
    return result


def _object(value: Any, fields: set[str]) -> dict[str, Any]:
    if not isinstance(value, dict) or value.keys() != fields:
        raise PackageValidationError("invalid_manifest", "unexpected or missing fields")
    return value


def _list(value: Any) -> list[Any]:
    if not isinstance(value, list) or len(value) > ENTRIES_MAX:
        raise PackageValidationError("invalid_manifest", "expected bounded list")
    return value


def _text(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 8192:
        raise PackageValidationError("invalid_manifest", "expected bounded nonempty text")
    return value


def _identifier(value: Any) -> str:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise PackageValidationError("invalid_manifest", "invalid identifier")
    return value


def _digest(value: Any) -> str:
    if not isinstance(value, str) or not _DIGEST.fullmatch(value):
        raise PackageValidationError("invalid_manifest", "invalid SHA-256 digest")
    return value


def _insert(values: set[str], value: str) -> None:
    if value in values:
        raise PackageValidationError("duplicate_id", "repeated identifier or path")
    values.add(value)


def _unique_strings(value: Any, *, identifiers: bool = False) -> set[str]:
    result: set[str] = set()
    for item in _list(value):
        _insert(result, _identifier(item) if identifiers else _text(item))
    return result


def _path(value: Any) -> str:
    if not isinstance(value, str):
        raise PackageValidationError("invalid_path", "expected portable path")
    components = value.split("/")
    if len(components) > PATH_DEPTH_MAX or not all(_COMPONENT.fullmatch(c) for c in components):
        raise PackageValidationError("invalid_path", "expected visible package-relative path")
    for component in components:
        if component.endswith("."):
            raise PackageValidationError("invalid_path", "trailing dot")
        stem = component.split(".")[0].upper()
        if stem in {"CON", "PRN", "AUX", "NUL"} or re.fullmatch(r"(COM|LPT)[1-9]", stem):
            raise PackageValidationError("invalid_path", "reserved device name")
    return value


def _read(root: int, folder: Path, path: str, limit: int) -> bytes:
    # Open each component relative to its already opened parent to prevent symlink traversal.
    components = _path(path).split("/")
    if project_credential(folder, path) is not None:
        raise PackageValidationError("invalid_path", "a credential file is never packaged")
    descriptor = os.dup(root)
    try:
        for component in components[:-1]:
            child = os.open(
                component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor
            )
            os.close(descriptor)
            descriptor = child
        file_descriptor = os.open(
            components[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=descriptor
        )
        with os.fdopen(file_descriptor, "rb") as stream:
            metadata = os.fstat(stream.fileno())
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                raise PackageValidationError(
                    "invalid_path", "expected regular file without additional hard links"
                )
            if metadata.st_size > limit:
                raise PackageValidationError("package_limit", "payload size exceeds limit")
            content = stream.read(limit + 1)
            if len(content) > limit:
                raise PackageValidationError("package_limit", "payload size exceeds limit")
            return content
    finally:
        os.close(descriptor)


def _verify_inventory(root: int, paths: set[str]) -> None:
    directories = {
        "/".join(path.split("/")[:index])
        for path in paths
        for index in range(1, len(path.split("/")))
    }
    if paths & directories:
        raise PackageValidationError("invalid_path", "file and directory collide")
    entries_expected = paths | directories
    if len({path.lower() for path in entries_expected}) != len(entries_expected):
        raise PackageValidationError("invalid_path", "case-insensitive path collision")
    seen: set[str] = set()
    count = 0

    def visit(descriptor: int, prefix: str) -> None:
        nonlocal count
        with os.scandir(descriptor) as entries:
            for entry in entries:
                count += 1
                if count > ENTRIES_MAX:
                    raise PackageValidationError("package_limit", "too many entries")
                path = prefix + entry.name
                if path in directories and entry.is_dir(follow_symlinks=False):
                    child = os.open(
                        entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor
                    )
                    try:
                        visit(child, path + "/")
                    finally:
                        os.close(child)
                elif path in paths and entry.is_file(follow_symlinks=False):
                    seen.add(path)
                else:
                    raise PackageValidationError("unexpected_file", "unlisted or unsafe entry")

    visit(root, "")
    if seen != paths:
        raise PackageValidationError("unexpected_file", "listed entry missing")
