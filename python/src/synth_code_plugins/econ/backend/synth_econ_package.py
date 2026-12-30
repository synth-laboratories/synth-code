"""Public econ package layouts: find one, verify every byte, and read its Lean sources.

``archive`` is what ``synth-econ preview`` builds: ``result.json`` lists the artifacts.
``published`` is what the public results repository holds: ``SHA256SUMS`` lists the files and
``submission.json`` names the problem. Either way the pin is the SHA-256 of the listing.
"""

from __future__ import annotations

import errno
import json
import os
import re
import stat
import tarfile
import tomllib
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from uuid import uuid4

from .synth_econ_archive import FILES as ARCHIVE_FILES
from .synth_econ_archive import REQUIRED as ARCHIVE_REQUIRED
from .synth_econ_archive import SCHEMA as ARCHIVE_SCHEMA
from .synth_econ_project import MAX_ARTIFACT, SHA, EconError, digest
from .synth_econ_replay import (
    SOLUTION,
    LeanEnvironment,
    LeanPin,
    LeanSources,
    validate_environment,
)

__all__ = [
    "ARCHIVE_EXTRA_FILES",
    "MAX_BUNDLE_MEMBERS",
    "PackageIntegrityError",
    "PackageLayout",
    "PublicPackage",
    "atomic_write_mode",
    "extract_bundle_safely",
    "load_package",
    "locate_package",
    "mkdir_private",
    "package_pin",
    "read_regular_nofollow",
    "validate_rel_path",
]

MAX_MANIFEST_BYTES = 256 * 1024
MAX_BUNDLE_MEMBERS = 512
MAX_BUNDLE_TOTAL_BYTES = 256 * 1024 * 1024

ARCHIVE_EXTRA_FILES: frozenset[str] = frozenset(
    {"CITATION.cff", "verification/README.md", "verification/report.json"}
)
OPTIONAL_PACKAGE_FILES: frozenset[str] = frozenset(
    {"example.json", "figure.json", "problem.md", "recipe.json", "experiment.json"}
)
ALLOWED_PACKAGE_FILES: frozenset[str] = (
    frozenset(ARCHIVE_FILES.values()) | ARCHIVE_EXTRA_FILES | OPTIONAL_PACKAGE_FILES
)
REQUIRED_PACKAGE_FILES: frozenset[str] = (
    frozenset(ARCHIVE_FILES[role] for role in ARCHIVE_REQUIRED) | ARCHIVE_EXTRA_FILES
)
MAX_PROVENANCE_BYTES = 64 * 1024 * 1024

_SUBMISSION, _PROVENANCE = "submission.json", "provenance.json"
_ARCHIVE_IDENTITY = ("id", "title", "version")
_SUMS_LINE = re.compile(r"([0-9a-f]{64})  (\S(?:.*\S)?)")
_HEADING = re.compile(r"(?m)^# (.+)$")
_THEOREM_NAME = re.compile(r"[A-Za-z_][\w']*(?:\.[A-Za-z_][\w']*)*")


class PackageIntegrityError(EconError):
    """Raised when a pinned public package fails digest, manifest, layout, or symlink checks."""


def validate_rel_path(rel_path: str) -> str:
    if type(rel_path) is not str or not rel_path or rel_path.startswith("/") or "\\" in rel_path:
        raise PackageIntegrityError(f"Unsafe relative package path: {rel_path!r}")
    parts = Path(rel_path).parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise PackageIntegrityError(f"Path traversal refused in package path: {rel_path!r}")
    return "/".join(parts)


def ensure_no_symlink_components(base: Path, rel_path: str) -> Path:
    """Walk every component under ``base`` refusing symlinks via ``lstat``."""
    safe_rel = validate_rel_path(rel_path)
    cursor = base
    for part in Path(safe_rel).parts:
        cursor = cursor / part
        try:
            st = os.lstat(cursor)
        except FileNotFoundError as exc:
            raise PackageIntegrityError(f"Missing package entry: {safe_rel}") from exc
        if stat.S_ISLNK(st.st_mode):
            raise PackageIntegrityError(f"Symlink refused inside public package: {safe_rel}")
    return cursor


def read_regular_nofollow(path: Path, *, limit: int, label: str) -> bytes:
    """Open and read a regular file with ``O_NOFOLLOW``, rejecting symlinks and oversized files."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError as exc:
        raise PackageIntegrityError(f"Missing package file: {label}") from exc
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise PackageIntegrityError(f"Symlink refused while reading {label}") from exc
        raise PackageIntegrityError(f"Unable to read {label}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PackageIntegrityError(f"Expected regular file for {label}")
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            data = stream.read(limit + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if not 0 < len(data) <= limit:
        raise PackageIntegrityError(f"Package file {label} is empty or exceeds {limit} bytes")
    return data


def atomic_write_mode(path: Path, data: bytes, *, mode: int = 0o600) -> None:
    """Atomically write ``data`` to ``path`` with strict permissions and ``O_NOFOLLOW``."""
    if path.is_symlink():
        raise EconError(f"Refusing to overwrite symlink target: {path}")
    parent = path.parent
    tmp_path = parent / f".{path.name}.{uuid4().hex}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp_path, flags, mode)
    try:
        try:
            view = memoryview(data)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])
            os.fchmod(fd, mode)
            os.fsync(fd)
        finally:
            os.close(fd)
        if path.is_symlink():
            raise EconError(f"Refusing to replace symlink target: {path}")
        os.replace(tmp_path, path)
        dir_fd = os.open(parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def mkdir_private(path: Path) -> None:
    """Create a directory tree ensuring the created directory has ``0o700`` permissions."""
    if path.is_symlink():
        raise PackageIntegrityError(f"Refusing symlink directory: {path}")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)


def extract_bundle_safely(bundle_path: Path, target_dir: Path) -> None:
    """Extract a ``.zip`` or ``.tar*`` bundle into ``target_dir``, refusing links and traversal."""
    if bundle_path.is_symlink():
        raise PackageIntegrityError(f"Refusing symlink bundle file: {bundle_path}")
    raw = read_regular_nofollow(bundle_path, limit=MAX_BUNDLE_TOTAL_BYTES, label=bundle_path.name)
    del raw  # Verified regular & bounded without following symlinks.

    suffixes = "".join(bundle_path.suffixes).lower()
    seen_names: set[str] = set()
    total_bytes = 0

    if suffixes.endswith(".zip"):
        try:
            with zipfile.ZipFile(bundle_path, "r") as zf:
                infos = zf.infolist()
                if len(infos) > MAX_BUNDLE_MEMBERS:
                    raise PackageIntegrityError("Bundle archive exceeds maximum member count")
                for info in infos:
                    if info.is_dir():
                        continue
                    unix_mode = info.external_attr >> 16
                    if stat.S_ISLNK(unix_mode):
                        raise PackageIntegrityError(
                            f"Symlink member refused in zip bundle: {info.filename}"
                        )
                    rel = validate_rel_path(info.filename)
                    if rel in seen_names:
                        raise PackageIntegrityError(f"Duplicate bundle entry refused: {rel}")
                    seen_names.add(rel)
                    remaining = MAX_BUNDLE_TOTAL_BYTES - total_bytes
                    member_cap = min(MAX_PROVENANCE_BYTES, remaining)
                    if (
                        info.file_size < 0
                        or info.file_size > MAX_PROVENANCE_BYTES
                        or info.file_size > remaining
                    ):
                        raise PackageIntegrityError(f"Bundle member exceeds size limit: {rel}")
                    chunks: list[bytes] = []
                    member_bytes = 0
                    with zf.open(info, "r") as fp:
                        while True:
                            chunk = fp.read(min(65_536, member_cap - member_bytes + 1))
                            if not chunk:
                                break
                            member_bytes += len(chunk)
                            if member_bytes > member_cap:
                                raise PackageIntegrityError(f"Bundle member exceeds size limit: {rel}")
                            chunks.append(chunk)
                    if member_bytes != info.file_size:
                        raise PackageIntegrityError(
                            f"Bundle member size mismatch for {rel}: declared {info.file_size}, actual {member_bytes}"
                        )
                    data = b"".join(chunks)
                    total_bytes += member_bytes
                    dest = target_dir / rel
                    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    atomic_write_mode(dest, data, mode=0o600)
        except zipfile.BadZipFile as exc:
            raise PackageIntegrityError(f"Corrupt or tampered zip bundle: {exc}") from exc
    elif suffixes.endswith((".tar", ".tar.gz", ".tgz")):
        with tarfile.open(bundle_path, "r:*") as tf:
            members = tf.getmembers()
            if len(members) > MAX_BUNDLE_MEMBERS:
                raise PackageIntegrityError("Bundle archive exceeds maximum member count")
            for member in members:
                if member.issym() or member.islnk() or member.isdev() or member.isfifo():
                    raise PackageIntegrityError(f"Unsafe tar member refused: {member.name}")
                if member.isdir():
                    continue
                if not member.isfile():
                    raise PackageIntegrityError(f"Non-regular tar member refused: {member.name}")
                rel = validate_rel_path(member.name)
                if rel in seen_names:
                    raise PackageIntegrityError(f"Duplicate bundle entry refused: {rel}")
                seen_names.add(rel)
                if (
                    member.size > MAX_PROVENANCE_BYTES
                    or total_bytes + member.size > MAX_BUNDLE_TOTAL_BYTES
                ):
                    raise PackageIntegrityError(f"Bundle member exceeds size limit: {rel}")
                extracted = tf.extractfile(member)
                if extracted is None:
                    raise PackageIntegrityError(f"Unable to read tar member: {rel}")
                data = extracted.read(MAX_PROVENANCE_BYTES + 1)
                if len(data) > MAX_PROVENANCE_BYTES:
                    raise PackageIntegrityError(f"Bundle member exceeds size limit: {rel}")
                total_bytes += len(data)
                dest = target_dir / rel
                dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                atomic_write_mode(dest, data, mode=0o600)
    else:
        raise PackageIntegrityError(f"Unsupported public package bundle format: {bundle_path.name}")


class PackageLayout(StrEnum):
    ARCHIVE = "archive"
    PUBLISHED = "published"

    @property
    def listing(self) -> str:
        return {PackageLayout.ARCHIVE: "result.json", PackageLayout.PUBLISHED: "SHA256SUMS"}[self]

    @property
    def listing_bytes_max(self) -> int:
        return MAX_MANIFEST_BYTES

    def file_bytes_max(self, name: str) -> int:
        """That repository's validator allows a longer provenance record than other files."""
        if self is PackageLayout.PUBLISHED and name == _PROVENANCE:
            return MAX_PROVENANCE_BYTES
        return MAX_ARTIFACT


@dataclass(frozen=True, slots=True)
class PublicPackage:
    """A package whose files all match the listing it was pinned by."""

    layout: PackageLayout
    listing: bytes
    problem_id: str
    title: str
    version: str
    # ``result.json`` as decoded; None for a published package, which declares no rerun recipe.
    archive_manifest: Mapping[str, object] | None
    artifacts: Mapping[str, bytes]

    @property
    def digests(self) -> dict[str, str]:
        return {name: digest(data) for name, data in sorted(self.artifacts.items())}

    def declared_environment(self) -> LeanEnvironment | None:
        data = self.artifacts.get("lean/environment.json")
        return None if data is None else validate_environment(json.loads(data))

    def claimed_by(self) -> str:
        """Who the package says did the work, in its own words."""
        if self.archive_manifest is not None:
            return _names(self.archive_manifest.get("authors"))
        record = _object(self.artifacts[_SUBMISSION], _SUBMISSION)
        credits = record.get("credits")
        named = _names(credits.get("model_design") if isinstance(credits, dict) else None)
        authorship = record.get("authorship")
        return f"{authorship}, {named}" if isinstance(authorship, str) else named

    def lean_sources(self) -> LeanSources | None:
        """The proof with its pins, or None when the package has none."""
        files = {
            name.removeprefix("lean/"): data
            for name, data in self.artifacts.items()
            if name.startswith("lean/") and name.endswith(".lean")
        }
        if SOLUTION not in files:
            return None
        if self.layout is PackageLayout.PUBLISHED:
            return _published_sources(self.artifacts, files)
        environment = self.declared_environment()
        if environment is None:
            raise PackageIntegrityError("Archive package has no lean/environment.json")
        return LeanSources(files, LeanPin(environment.lean, None))


_NOT_NAMED = "not named in the package"


def _names(value: object) -> str:
    named = value if isinstance(value, list) else []
    return ", ".join(item for item in named if isinstance(item, str)) or _NOT_NAMED


def _object(data: bytes, label: str) -> dict[str, object]:
    try:
        decoded = json.loads(data)
    except ValueError as exc:
        raise PackageIntegrityError(f"Invalid JSON in {label}: {exc}") from exc
    if not isinstance(decoded, dict):
        raise PackageIntegrityError(f"{label} must be a JSON object")
    return decoded


def _text(record: Mapping[str, object], key: str, label: str) -> str:
    value = record.get(key)
    if not isinstance(value, str) or not value.strip():
        raise PackageIntegrityError(f"{label} has no {key}")
    return value.strip()


def _published_sources(artifacts: Mapping[str, bytes], files: Mapping[str, bytes]) -> LeanSources:
    """The pins of the build, and the theorem that the author's own check named."""
    for name in ("lean/lean-toolchain", "lean/lakefile.toml", _PROVENANCE):
        if name not in artifacts:
            raise PackageIntegrityError(f"Published package has no {name}")
    try:
        lean = artifacts["lean/lean-toolchain"].decode("utf-8").strip()
        required = tomllib.loads(artifacts["lean/lakefile.toml"].decode("utf-8")).get("require")
    except ValueError as exc:
        raise PackageIntegrityError(f"Unreadable Lean build pins: {exc}") from exc
    packages = required if isinstance(required, list) else []
    mathlib = next(
        (item for item in packages if isinstance(item, dict) and item.get("name") == "mathlib"), {}
    )
    recorded = _object(artifacts[_PROVENANCE], _PROVENANCE).get("check")
    if not isinstance(recorded, dict):
        raise PackageIntegrityError(f"{_PROVENANCE} records no Lean check")
    if _text(recorded, "sha256", "Recorded Lean check") != digest(files[SOLUTION]):
        raise PackageIntegrityError("The recorded Lean check is for a different Solution.lean")
    # `theorem` is the name as written in the file, which a namespace can enclose.
    key = "qualified_name" if "qualified_name" in recorded else "theorem"
    theorem = _text(recorded, key, "Recorded Lean check")
    if not _THEOREM_NAME.fullmatch(theorem):
        raise PackageIntegrityError(f"Unsupported theorem name in Lean check: {theorem!r}")
    pin = LeanPin(lean, _text(mathlib, "rev", "lean/lakefile.toml mathlib requirement"))
    return LeanSources(files, pin, theorem)


def _is_listed(folder: Path) -> PackageLayout | None:
    """The layout whose listing ``folder`` holds directly."""
    for layout in PackageLayout:
        listing = folder / layout.listing
        if listing.is_symlink():
            raise PackageIntegrityError(f"Symlink refused for {layout.listing}")
        if listing.exists():
            return layout
    return None


def locate_package(candidate: Path) -> tuple[Path, PackageLayout]:
    """Find the one package at ``candidate`` or below an archive preview tree."""
    if candidate.is_symlink():
        raise PackageIntegrityError(f"Refusing symlink public package path: {candidate}")
    if not candidate.is_dir():
        raise PackageIntegrityError(f"Public package path is not a directory: {candidate}")
    if (layout := _is_listed(candidate)) is not None:
        return candidate, layout
    found: list[tuple[Path, PackageLayout]] = []
    for base in (candidate / "archive" / "results", candidate / "results", candidate):
        if base.is_symlink() or not base.is_dir():
            continue
        for root, dirs, _files in os.walk(base, followlinks=False):
            folder = Path(root)
            for name in dirs:
                if (folder / name).is_symlink():
                    raise PackageIntegrityError(
                        f"Symlink directory refused in package bundle: {name}"
                    )
            if (folder / "lean").is_dir() and (layout := _is_listed(folder)) is not None:
                found.append((folder, layout))
        if found:
            break
    if len(found) == 1:
        return found[0]
    if found:
        raise PackageIntegrityError(
            "Bundle contains multiple result versions; pass the exact version directory"
        )
    raise PackageIntegrityError("Public package contains neither result.json nor SHA256SUMS")


def _read_listing(folder: Path, layout: PackageLayout) -> bytes:
    path = ensure_no_symlink_components(folder, layout.listing)
    return read_regular_nofollow(path, limit=layout.listing_bytes_max, label=layout.listing)


def package_pin(folder: Path, layout: PackageLayout) -> str:
    return digest(_read_listing(folder, layout))


def _published_listing(listing: bytes) -> dict[str, str]:
    try:
        lines = listing.decode("utf-8").splitlines()
    except UnicodeDecodeError as exc:
        raise PackageIntegrityError("SHA256SUMS is not UTF-8") from exc
    listed: dict[str, str] = {}
    for number, line in enumerate(lines, 1):
        match = _SUMS_LINE.fullmatch(line)
        if match is None:
            raise PackageIntegrityError(f"Malformed SHA256SUMS line {number}")
        name = validate_rel_path(match.group(2))
        if name in listed or name == PackageLayout.PUBLISHED.listing:
            raise PackageIntegrityError(f"SHA256SUMS lists {name} twice or lists itself")
        listed[name] = match.group(1)
    if len(listed) > MAX_BUNDLE_MEMBERS:
        raise PackageIntegrityError("Published package lists too many files")
    if _SUBMISSION not in listed:
        raise PackageIntegrityError(f"Published package has no {_SUBMISSION}")
    return listed


def _archive_listing(manifest: Mapping[str, object]) -> dict[str, str]:
    if manifest.get("schema") != ARCHIVE_SCHEMA:
        raise PackageIntegrityError("Unsupported or invalid public package schema in result.json")
    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, dict) or not artifacts:
        raise PackageIntegrityError("Manifest result.json must declare a non-empty artifacts map")
    listed: dict[str, str] = {}
    for name, sha in artifacts.items():
        rel = validate_rel_path(name)
        if rel not in ALLOWED_PACKAGE_FILES:
            raise PackageIntegrityError(f"Unallowlisted artifact in public package manifest: {rel}")
        if not isinstance(sha, str) or not SHA.fullmatch(sha):
            raise PackageIntegrityError(f"Invalid SHA-256 entry for artifact {rel}")
        listed[rel] = sha
    if missing := sorted(REQUIRED_PACKAGE_FILES - listed.keys()):
        raise PackageIntegrityError(
            f"Public package manifest missing required artifacts: {', '.join(missing)}"
        )
    return listed


def _check_tree(folder: Path, expected: set[str]) -> None:
    """Refuse links, unlisted files and folders, and missing files."""
    expected_dirs = {
        str(parent) for name in expected for parent in Path(name).parents if parent != Path(".")
    }
    seen: set[str] = set()
    for root, dirs, files in os.walk(folder, followlinks=False):
        base = Path(root)
        for name in [*dirs, *files]:
            rel = (base / name).relative_to(folder).as_posix()
            kind = "directory" if name in dirs else "file"
            if (base / name).is_symlink():
                raise PackageIntegrityError(f"Symlink {kind} refused in public package: {rel}")
            if kind == "directory" and rel not in expected_dirs:
                raise PackageIntegrityError(f"Unexpected directory in public package: {rel}")
            if kind == "file" and rel not in expected:
                raise PackageIntegrityError(f"Unexpected extra file in public package: {rel}")
        seen.update((base / name).relative_to(folder).as_posix() for name in files)
    if missing := sorted(expected - seen):
        raise PackageIntegrityError(
            f"Missing artifacts in public package directory: {', '.join(missing)}"
        )


def _published_title(artifacts: Mapping[str, bytes], problem: str) -> str:
    readme = artifacts.get("README.md", b"").decode("utf-8", errors="replace")
    match = _HEADING.search(readme)
    return match.group(1).strip() if match else problem


def load_package(
    folder: Path, layout: PackageLayout, *, expected_manifest_sha256: str
) -> PublicPackage:
    """Verify the pinned listing, the exact file tree and every file's SHA-256."""
    if not isinstance(expected_manifest_sha256, str) or not SHA.fullmatch(expected_manifest_sha256):
        raise PackageIntegrityError("Expected a 64-character lowercase hex manifest SHA-256")
    if folder.is_symlink() or not folder.is_dir():
        raise PackageIntegrityError(f"Package source must be a real directory: {folder}")
    listing = _read_listing(folder, layout)
    if (found := digest(listing)) != expected_manifest_sha256:
        raise PackageIntegrityError(
            f"Manifest SHA-256 mismatch: expected {expected_manifest_sha256}, got {found}"
        )
    manifest = _object(listing, layout.listing) if layout is PackageLayout.ARCHIVE else None
    listed = _published_listing(listing) if manifest is None else _archive_listing(manifest)
    _check_tree(folder, {*listed, layout.listing})
    artifacts: dict[str, bytes] = {}
    total = 0
    for name, sha in sorted(listed.items()):
        path = ensure_no_symlink_components(folder, name)
        data = read_regular_nofollow(path, limit=layout.file_bytes_max(name), label=name)
        if (found := digest(data)) != sha:
            raise PackageIntegrityError(
                f"Tampered artifact digest mismatch for {name}: expected {sha}, got {found}"
            )
        total += len(data)
        if total > MAX_BUNDLE_TOTAL_BYTES:
            raise PackageIntegrityError(f"Public package exceeds {MAX_BUNDLE_TOTAL_BYTES} bytes")
        artifacts[name] = data
    if manifest is None:
        record = _object(artifacts[_SUBMISSION], _SUBMISSION)
        problem = _text(record, "problem", _SUBMISSION)
        title, version = _published_title(artifacts, problem), _text(record, "version", _SUBMISSION)
    else:
        problem, title, version = (_text(manifest, key, "result.json") for key in _ARCHIVE_IDENTITY)
        validate_environment(json.loads(artifacts["lean/environment.json"]))
    return PublicPackage(layout, listing, problem, title, version, manifest, artifacts)
