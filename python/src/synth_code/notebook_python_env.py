"""Owner-selected Python environment for notebook cells: validation and identity.

Selecting or describing an environment reads metadata only. The interpreter runs
(isolated, without ``site``) when a cell is previewed or dispatched, never when a
project opens.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from .limits import LIMITS
from .notebook_runtime import (
    MIN_PYTHON_VERSION,
    RuntimeConfigError,
    RuntimeRefusal,
    RuntimeSource,
    _check_executable_file,
    _check_not_overlapping,
    _existing_dir,
    _host_home,
    _normalize_forbidden,
    _reject_bad_raw_path,
    load_toolchain_config,
)

__all__ = (
    "Distribution",
    "DistributionEvidence",
    "EnvironmentLayout",
    "PythonEnvironment",
    "RecordedEnvironment",
    "cell_seconds",
    "describe_python_env",
    "inspect_python_env",
    "own_source",
    "resolve_python_env",
    "selected_python_env",
)

_LIB_DIRECTORY = re.compile(r"python(\d+)\.(\d+)t?")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_METADATA_BYTES_MAX = LIMITS.notebook_python_env_metadata_bytes_max
_ENTRIES_MAX = LIMITS.notebook_python_env_entries_max
_PROBE_SECONDS = LIMITS.notebook_python_env_probe_seconds
# import of numpy, scipy, pandas and matplotlib has taken 26 to 40 seconds.
_BUNDLED_CELL_SECONDS, _SELECTED_CELL_SECONDS = 10, 120
# Bytecode caches and Finder metadata change without any package changing.
_UNTRACKED = frozenset({"__pycache__", ".DS_Store"})
# Granting a cell one of these prefixes would expose far more than an interpreter.
_BROAD_PREFIXES = frozenset(
    Path(p) for p in ("/", "/usr", "/usr/local", "/opt", "/opt/homebrew", "/opt/local", "/Users")
)
_METADATA_NAMES = {".dist-info": "METADATA", ".egg-info": "PKG-INFO"}
_PROBE = """
import json, sys
print(json.dumps({
    "version": sys.version, "major": sys.version_info[0], "minor": sys.version_info[1],
    "free_threaded": "t" in sys.abiflags, "implementation": sys.implementation.name,
    "base_prefix": sys.base_prefix,
}))
"""


class DistributionEvidence(StrEnum):
    """What identifies the content of one installed distribution."""

    RECORD = "record"
    METADATA_ONLY = "metadata_only"


class _EntryKind(StrEnum):
    FILE = "file"
    LINK = "link"
    DANGLING_LINK = "dangling_link"
    OTHER = "other"


@dataclass(frozen=True, slots=True)
class EnvironmentLayout:
    """Files of a selected environment, checked without running anything."""

    root: Path
    interpreter: Path
    library_versions: tuple[tuple[int, int], ...]


@dataclass(frozen=True, slots=True)
class Distribution:
    name: str
    version: str
    evidence: DistributionEvidence
    sha256: str


@dataclass(frozen=True, slots=True)
class _InterpreterProbe:
    version: str
    release: tuple[int, int]
    free_threaded: bool
    implementation: str
    base_prefix: Path

    @classmethod
    def from_json(cls, data: bytes) -> _InterpreterProbe:
        try:
            raw = json.loads(data)
            version, implementation, prefix = raw["version"], raw["implementation"], raw["base_prefix"]
            major, minor, free_threaded = raw["major"], raw["minor"], raw["free_threaded"]
        except (ValueError, TypeError, KeyError) as exc:
            raise RuntimeConfigError(
                RuntimeRefusal.PYTHON_PROBE_INVALID, "interpreter reported no identity"
            ) from exc
        if (
            not all(isinstance(text, str) and text for text in (version, implementation, prefix))
            or type(major) is not int
            or type(minor) is not int
            or type(free_threaded) is not bool
        ):
            raise RuntimeConfigError(
                RuntimeRefusal.PYTHON_PROBE_INVALID, "interpreter reported an invalid identity"
            )
        return cls(version, (major, minor), free_threaded, implementation, Path(prefix))


@dataclass(frozen=True, slots=True)
class PythonEnvironment:
    root: Path
    interpreter: Path
    base_prefix: Path
    site_packages: Path
    version: str
    release: tuple[int, int]
    distributions: tuple[Distribution, ...]
    # Metadata directories that name no distribution, such as an interrupted uninstall.
    unidentified: tuple[str, ...]
    distributions_digest: str
    digest: str

    def to_metadata(self) -> dict[str, str | list[str]]:
        """Identity retained with a run. ``executable`` is its only machine path."""
        return {
            "python": self.version,
            "executable": str(self.interpreter),
            "source": str(RuntimeSource.OWNER_CONFIG),
            "digest": self.digest,
            "distributions_digest": self.distributions_digest,
            "distributions": [f"{d.name}=={d.version}" for d in self.distributions],
            "unidentified": list(self.unidentified),
        }


@dataclass(frozen=True, slots=True)
class RecordedEnvironment:
    """Environment identity decoded from retained run metadata.

    ``digest`` is absent for the bundled interpreter, which older receipts and
    current ones both record by version alone.
    """

    python: str
    digest: str | None
    distributions_digest: str | None

    @classmethod
    def from_metadata(cls, metadata: Mapping[str, object]) -> RecordedEnvironment:
        python = metadata.get("python")
        digest, packages = metadata.get("digest"), metadata.get("distributions_digest")
        if not isinstance(python, str) or (digest is None) != (packages is None):
            raise RuntimeConfigError(
                RuntimeRefusal.PYTHON_RECEIPT_INVALID, "invalid recorded Python environment"
            )
        for value in (digest, packages):
            if value is not None and not (isinstance(value, str) and _SHA256.fullmatch(value)):
                raise RuntimeConfigError(
                    RuntimeRefusal.PYTHON_RECEIPT_INVALID, "invalid recorded Python environment digest"
                )
        return cls(python, digest, packages)

    def to_public(self) -> dict[str, str]:
        """Identity without machine paths, for exports and evidence."""
        public = {"python": self.python}
        if self.digest is not None and self.distributions_digest is not None:
            public.update(digest=self.digest, distributions_digest=self.distributions_digest)
        return public


def _trusted_directory(path: Path, label: str) -> Path:
    """A real directory owned by this user or root that no other user can write."""
    try:
        info = path.lstat()
    except FileNotFoundError as exc:
        raise RuntimeConfigError(RuntimeRefusal.PYTHON_ENV_LAYOUT, f"{label} missing") from exc
    except OSError as exc:
        raise RuntimeConfigError(RuntimeRefusal.PYTHON_ENV_UNREADABLE, f"{label} unreadable") from exc
    if stat.S_ISLNK(info.st_mode):
        raise RuntimeConfigError(RuntimeRefusal.SYMLINK_ESCAPE, f"{label} must not be a symlink")
    if not stat.S_ISDIR(info.st_mode):
        raise RuntimeConfigError(RuntimeRefusal.PYTHON_ENV_LAYOUT, f"{label} must be a directory")
    if info.st_uid not in (os.getuid(), 0) or info.st_mode & 0o002:
        raise RuntimeConfigError(RuntimeRefusal.UNSAFE_DIRECTORY, f"untrusted {label} permissions")
    return path


def _is_virtualenv(root: Path) -> bool:
    config = root / "pyvenv.cfg"
    if not os.path.lexists(config):
        return False
    if not stat.S_ISREG(config.lstat().st_mode):
        raise RuntimeConfigError(RuntimeRefusal.PYTHON_ENV_LAYOUT, "pyvenv.cfg must be a regular file")
    return True


def inspect_python_env(path: Path, *, forbidden_roots: Iterable[Path] = ()) -> EnvironmentLayout:
    """Validate a virtualenv or interpreter directory without executing it."""
    forbidden = _normalize_forbidden(forbidden_roots)
    root = _trusted_directory(
        _existing_dir(path, RuntimeRefusal.PYTHON_ENV_UNAVAILABLE, "Python environment", forbidden),
        "Python environment",
    )
    is_venv = _is_virtualenv(root)
    # Only a virtualenv may reach outside itself, and only through its interpreter link.
    interpreter = _check_executable_file(
        _trusted_directory(root / "bin", "bin directory") / "python3",
        forbidden_roots=forbidden,
        containment_root=None if is_venv else root,
        allow_venv_symlink=is_venv,
    )
    libraries = _trusted_directory(root / "lib", "lib directory")
    try:
        names = [entry.name for entry in libraries.iterdir() if entry.is_dir()]
    except OSError as exc:
        raise RuntimeConfigError(
            RuntimeRefusal.PYTHON_ENV_UNREADABLE, "lib directory unreadable"
        ) from exc
    versions = tuple(
        sorted((int(m.group(1)), int(m.group(2))) for name in names if (m := _LIB_DIRECTORY.fullmatch(name)))
    )
    if not versions:
        raise RuntimeConfigError(RuntimeRefusal.PYTHON_ENV_LAYOUT, "Python library directory missing")
    if versions[-1] < MIN_PYTHON_VERSION:
        raise RuntimeConfigError(RuntimeRefusal.PYTHON_TOO_OLD, "Python 3.11 or newer required")
    return EnvironmentLayout(root, interpreter, versions)


def _probe(interpreter: Path, *, seconds: float = _PROBE_SECONDS) -> _InterpreterProbe:
    try:
        completed = subprocess.run(
            [str(interpreter), "-I", "-S", "-B", "-c", _PROBE],
            cwd=interpreter.parent, env={}, stdin=subprocess.DEVNULL, capture_output=True,
            timeout=seconds, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeConfigError(
            RuntimeRefusal.PYTHON_PROBE_TIMED_OUT, f"interpreter gave no version in {seconds} s"
        ) from exc
    except OSError as exc:
        raise RuntimeConfigError(
            RuntimeRefusal.PYTHON_PROBE_FAILED, f"interpreter did not start, errno {exc.errno}"
        ) from exc
    if completed.returncode != 0:
        raise RuntimeConfigError(
            RuntimeRefusal.PYTHON_PROBE_FAILED, f"interpreter exited with status {completed.returncode}"
        )
    return _InterpreterProbe.from_json(completed.stdout)


def _read_optional(path: Path) -> bytes | None:
    """Return ``None`` only when the file is absent."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise RuntimeConfigError(
                RuntimeRefusal.PYTHON_ENV_LAYOUT, "distribution metadata must be a regular file"
            )
        data = stream.read(_METADATA_BYTES_MAX + 1)
    if len(data) > _METADATA_BYTES_MAX:
        raise RuntimeConfigError(
            RuntimeRefusal.PYTHON_ENV_TOO_LARGE, "distribution metadata exceeds size limit"
        )
    return data


def _distribution(entry: Path) -> Distribution | None:
    """Identify one metadata entry, or ``None`` when it names no distribution."""
    single_file = not entry.is_dir()
    metadata = _read_optional(entry if single_file else entry / _METADATA_NAMES[entry.suffix])
    if metadata is None:
        return None
    fields: dict[str, str] = {}
    for line in metadata.decode("utf-8", errors="replace").splitlines():
        if not line.strip():
            break
        key, separator, value = line.partition(":")
        if separator and key in {"Name", "Version"}:
            fields.setdefault(key, value.strip())
    if not fields.get("Name") or not fields.get("Version"):
        return None
    record = None if single_file else _read_optional(entry / "RECORD")
    if record is None:
        evidence, content = DistributionEvidence.METADATA_ONLY, metadata
    else:
        evidence, content = DistributionEvidence.RECORD, record
    return Distribution(
        fields["Name"], fields["Version"], evidence, hashlib.sha256(content).hexdigest()
    )


def _distributions(site_packages: Path) -> tuple[tuple[Distribution, ...], tuple[str, ...]]:
    found: list[Distribution] = []
    unidentified: list[str] = []
    for entry in site_packages.iterdir():
        if entry.suffix not in _METADATA_NAMES:
            continue
        distribution = _distribution(entry)
        if distribution is None:
            unidentified.append(entry.name)
        else:
            found.append(distribution)
    found.sort(key=lambda d: (d.name.lower(), d.version, d.sha256))
    return tuple(found), tuple(sorted(unidentified))


def _files_digest(site_packages: Path, readable: tuple[Path, ...]) -> str:
    """Digest every package file's path, size and modification time.

    RECORD hashes describe what was installed. This also notices a file edited,
    added or removed afterwards, without reading gigabytes of libraries.
    """
    digest = hashlib.sha256()
    pending, count = [(site_packages, "")], 0
    while pending:
        directory, prefix = pending.pop()
        with os.scandir(directory) as entries:
            ordered = sorted(entries, key=lambda entry: entry.name)
        for entry in ordered:
            if entry.name in _UNTRACKED:
                continue
            count += 1
            if count > _ENTRIES_MAX:
                raise RuntimeConfigError(
                    RuntimeRefusal.PYTHON_ENV_TOO_LARGE, "Python environment has too many files"
                )
            relative, info, link = prefix + entry.name, entry.stat(follow_symlinks=False), ""
            if stat.S_ISDIR(info.st_mode):
                pending.append((Path(entry.path), relative + "/"))
                continue
            if stat.S_ISLNK(info.st_mode):
                target, link = Path(entry.path).resolve(), os.readlink(entry.path)
                if not any(target.is_relative_to(root) for root in readable):
                    raise RuntimeConfigError(
                        RuntimeRefusal.SYMLINK_ESCAPE, "package files link outside the Python environment"
                    )
                kind = _EntryKind.LINK if target.exists() else _EntryKind.DANGLING_LINK
                info = target.stat() if kind is _EntryKind.LINK else info
            else:
                kind = _EntryKind.FILE if stat.S_ISREG(info.st_mode) else _EntryKind.OTHER
            digest.update(json.dumps((relative, kind, link, info.st_size, info.st_mtime_ns)).encode() + b"\n")
    return digest.hexdigest()


def _isolated_prefix(probe: _InterpreterProbe, interpreter: Path, forbidden: tuple[Path, ...]) -> Path:
    """The base interpreter tree a cell may read, refused when it covers private state."""
    try:
        prefix = probe.base_prefix.resolve(strict=True)
    except OSError as exc:
        raise RuntimeConfigError(
            RuntimeRefusal.PYTHON_ENV_UNREADABLE, "interpreter prefix unreadable"
        ) from exc
    _check_not_overlapping(prefix, prefix, forbidden)
    if prefix in _BROAD_PREFIXES or _host_home(os.environ, None).is_relative_to(prefix):
        raise RuntimeConfigError(
            RuntimeRefusal.PYTHON_ENV_TOO_BROAD, "interpreter prefix too broad to isolate"
        )
    if not interpreter.is_relative_to(prefix):
        raise RuntimeConfigError(RuntimeRefusal.SYMLINK_ESCAPE, "interpreter outside its own prefix")
    return _trusted_directory(prefix, "interpreter prefix")


def resolve_python_env(path: Path, *, forbidden_roots: Iterable[Path] = ()) -> PythonEnvironment:
    """Validate, run the interpreter for its version, and fingerprint its packages."""
    forbidden = _normalize_forbidden(forbidden_roots)
    layout = inspect_python_env(path, forbidden_roots=forbidden)
    probe = _probe(layout.interpreter)
    if probe.release < MIN_PYTHON_VERSION:
        raise RuntimeConfigError(RuntimeRefusal.PYTHON_TOO_OLD, "Python 3.11 or newer required")
    base_prefix = _isolated_prefix(probe, layout.interpreter, forbidden)
    suffix = "t" if probe.free_threaded else ""
    library = _trusted_directory(
        layout.root / "lib" / f"python{probe.release[0]}.{probe.release[1]}{suffix}",
        "library directory of this interpreter",
    )
    site_packages = _trusted_directory(library / "site-packages", "site-packages")
    try:
        distributions, unidentified = _distributions(site_packages)
        files_digest = _files_digest(site_packages, (site_packages, base_prefix))
        binary = layout.interpreter.stat()
    except OSError as exc:
        raise RuntimeConfigError(
            RuntimeRefusal.PYTHON_ENV_UNREADABLE, f"package files unreadable, errno {exc.errno}"
        ) from exc
    distributions_digest = _digest({
        "distributions": [[d.name, d.version, d.evidence, d.sha256] for d in distributions],
        "unidentified": unidentified,
    })
    digest = _digest({
        "interpreter": [str(layout.interpreter), binary.st_size, binary.st_mtime_ns],
        "implementation": probe.implementation, "version": probe.version,
        "base_prefix": str(base_prefix), "site_packages": str(site_packages),
        "distributions": distributions_digest, "files": files_digest,
    })
    return PythonEnvironment(
        layout.root, layout.interpreter, base_prefix, site_packages, probe.version, probe.release,
        distributions, unidentified, distributions_digest, digest,
    )


def cell_seconds(requested: int | None, environment: PythonEnvironment | None) -> int:
    """The owner's time limit, or the default of the environment the cell runs in."""
    if requested is not None:
        return requested
    return _BUNDLED_CELL_SECONDS if environment is None else _SELECTED_CELL_SECONDS


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def selected_python_env(owner: Path, *, forbidden_roots: Iterable[Path] = ()) -> PythonEnvironment | None:
    """Resolve the owner's selection, or ``None`` for the bundled interpreter."""
    selected = load_toolchain_config(owner).python_env
    if selected is None:
        return None
    return resolve_python_env(_reject_bad_raw_path(selected), forbidden_roots=(owner, *forbidden_roots))


@dataclass(frozen=True, slots=True)
class PythonEnvStatus:
    """Settings entry. ``version`` is absent until an ambiguous environment is probed."""

    status: str
    source: RuntimeSource
    path: Path
    version: str | None
    configured_path: str | None
    error: RuntimeRefusal | None = None

    def to_json_dict(self) -> dict[str, str | bool | None]:
        return {
            "status": self.status, "source": str(self.source), "path": str(self.path),
            "version": self.version, "configured_path": self.configured_path,
            "pinned_by_env": False, "error": None if self.error is None else str(self.error),
        }


def own_source(interpreter: Path) -> RuntimeSource:
    """Whose Python runs Synth Code, by its real place: an app can carry one or run on Homebrew's."""
    parts = interpreter.parts
    if "Cellar" in parts:
        return RuntimeSource.HOMEBREW
    carried = (("Contents", "Resources", "cli"), ("synth-code", "bundled"))
    if any(parts[at:at + len(place)] == place for place in carried for at in range(len(parts))):
        return RuntimeSource.BUNDLED
    return RuntimeSource.DETECTED


def describe_python_env(owner: Path, *, forbidden_roots: Iterable[Path] = ()) -> PythonEnvStatus:
    """Passive settings entry. Neither the environment nor its interpreter runs."""
    selected = load_toolchain_config(owner).python_env
    if selected is None:
        interpreter = Path(sys.executable).resolve()
        return PythonEnvStatus(
            "Available", own_source(interpreter), interpreter,
            "{}.{}.{}".format(*sys.version_info[:3]), None,
        )
    path = _reject_bad_raw_path(selected)
    try:
        layout = inspect_python_env(path, forbidden_roots=(owner, *forbidden_roots))
    except RuntimeConfigError as exc:
        return PythonEnvStatus("Invalid path", RuntimeSource.OWNER_CONFIG, path, None, selected, exc.code)
    versions = layout.library_versions
    version = "{}.{}".format(*versions[0]) if len(versions) == 1 else None
    return PythonEnvStatus("Available", RuntimeSource.OWNER_CONFIG, path, version, selected)
