"""Locate and verify the native runtime a wheel ships under ``synth_code/native``."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path

from . import edition, versioning

DISTRIBUTION = "synth-code"
NATIVE_ROOT = Path(__file__).with_name("native")
RUNTIME_NAME = "synth-code-runtime"
MANIFEST_NAME = "manifest.json"


_WORDS = {
    "package_metadata_missing": "The installed Synth Code package is incomplete",
    "native_runtime_missing": "The Synth Code runtime is missing",
    "native_manifest_missing": "The record of the Synth Code runtime is missing",
    "native_manifest_invalid": "The record of the Synth Code runtime is damaged",
    "native_version_mismatch": "The Synth Code runtime is from another version",
    "native_runtime_tampered": "The Synth Code runtime is not the one that was installed",
}


class NativeRuntimeRefused(RuntimeError):
    """The runtime bytes cannot be trusted as the ones this package shipped."""

    def __init__(self, code: str, path: Path, *, expected: str | None = None, actual: str | None = None):
        self.code = code
        self.path = path
        self.expected = expected
        self.actual = actual
        detail = f" (expected {expected}, found {actual})" if expected or actual else ""
        super().__init__(f"{code}: {path}{detail}")

    def payload(self) -> dict[str, str]:
        """The command line's refusal: `cause` keeps the code, `detail` is for a person."""
        return {"code": "native_runtime_refused", "service": "synth-code-runtime", "stage": "cli", "cause": str(self),
                "detail": f"{_WORDS[self.code]}: {self.path}", "hint": "Install Synth Code again"}


@dataclass(frozen=True)
class NativeRuntime:
    path: Path
    sha256: str
    version: str | None
    """The manifest version; ``None`` for an explicitly selected source-tree runtime."""


def product_version() -> str:
    try:
        return metadata.version(DISTRIBUTION)
    except metadata.PackageNotFoundError as exc:
        raise NativeRuntimeRefused("package_metadata_missing", Path(__file__).parent) from exc


def channel(version: str) -> str:
    """Beta builds report the beta channel; public builds the kind of build their version names."""
    if edition.BUILD_EDITION is edition.Edition.BETA:
        return "beta"
    return versioning.build_kind(version).value


def version_line() -> str:
    version = product_version()
    return f"Synth Code {version} · {channel(version)}"


def file_sha256(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError as exc:
        raise NativeRuntimeRefused("native_runtime_missing", path) from exc


def installed_runtime(root: Path = NATIVE_ROOT, *, version: str | None = None) -> NativeRuntime:
    """Return the packaged runtime only when its bytes and version match the manifest."""
    manifest_path = root / MANIFEST_NAME
    try:
        manifest = json.loads(manifest_path.read_text())
    except FileNotFoundError as exc:
        raise NativeRuntimeRefused("native_manifest_missing", manifest_path) from exc
    except json.JSONDecodeError as exc:
        raise NativeRuntimeRefused("native_manifest_invalid", manifest_path) from exc
    if not isinstance(manifest, dict) or not all(
        isinstance(manifest.get(key), str) for key in ("version", "sha256")
    ):
        raise NativeRuntimeRefused("native_manifest_invalid", manifest_path)
    expected_version = version if version is not None else product_version()
    if manifest["version"] != expected_version:
        raise NativeRuntimeRefused(
            "native_version_mismatch", manifest_path, expected=expected_version, actual=manifest["version"]
        )
    binary = root / RUNTIME_NAME
    digest = file_sha256(binary)
    if digest != manifest["sha256"]:
        raise NativeRuntimeRefused("native_runtime_tampered", binary, expected=manifest["sha256"], actual=digest)
    return NativeRuntime(binary, digest, manifest["version"])


def source_runtime(path: Path) -> NativeRuntime:
    """Accept an explicitly named runtime from a checkout; its identity is its own bytes."""
    binary = Path(path).resolve()
    if not binary.is_file():
        raise NativeRuntimeRefused("native_runtime_missing", binary)
    return NativeRuntime(binary, file_sha256(binary), None)
