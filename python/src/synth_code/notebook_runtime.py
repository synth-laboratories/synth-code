"""Portable runtime discovery and owner-only toolchain configuration (SUB-1146).

Default storage lives under ``~/Library/Application Support/Synth Code`` with
owner-only permissions (``0700``), UID checks, and symlink refusal. Optional
toolchains (Lean, TeX Live, model providers, local loopback runtimes) are
resolved passively on demand without downloading artifacts or executing hooks.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path

from . import notebook_lean_toolchain as lean_toolchain
from . import notebook_local_runtime as local_runtime
from . import notebook_model_providers as model_providers
from .limits import LIMITS
from .notebook_python_toolchain import probe_python_version

__all__ = (
    "APP_SUPPORT_DIR_NAME", "MIN_PYTHON_VERSION", "TOOLCHAINS_SCHEMA",
    "LeanResolution", "ModelResolution", "PythonRuntime", "ResolvedToolchains",
    "RuntimeConfigError", "RuntimeRefusal", "RuntimeSource", "StoragePaths",
    "TexResolution", "ToolchainConfig", "configure_toolchain", "default_library_dir",
    "default_owner_dir", "ensure_private_dir", "host_home", "load_toolchain_config",
    "resolve_lean", "resolve_library_dir", "resolve_local_runtime", "resolve_model", "resolve_owner_dir",
    "resolve_python", "resolve_storage_paths", "resolve_tex", "resolve_toolchains",
    "save_toolchain_config", "validate_lean_path", "validate_model_path", "validate_tex_paths",
)

APP_SUPPORT_DIR_NAME = "Synth Code"
MIN_PYTHON_VERSION = (3, 11)
TOOLCHAINS_SCHEMA = "synth.notebook.toolchains.v1"

_TOOLCHAINS_FILE = "toolchains.json"
_TOOLCHAINS_MAX_BYTES = LIMITS.notebook_runtime_toolchains_max_bytes
_TEX_TOOLS = ("pdflatex", "bibtex", "synctex", "latexmk")
_MODEL_FILES = ("config.json", "tokenizer.json", "tokenizer_config.json", "model.safetensors")
_SANDBOX_EXEC = Path("/usr/bin/sandbox-exec")
_TRUSTED_PREFIXES = (Path("/opt/homebrew"), Path("/usr/local"), Path("/Library/Frameworks"), Path("/usr"))
_STD_PYTHONS = (
    Path("/opt/homebrew/bin/python3"), Path("/opt/homebrew/bin/python3.13"),
    Path("/opt/homebrew/bin/python3.12"), Path("/opt/homebrew/bin/python3.11"),
    Path("/usr/local/bin/python3"),
    Path("/Library/Frameworks/Python.framework/Versions/Current/bin/python3"),
    Path("/usr/bin/python3"),
)
_STD_TEX_BINS = (Path("/Library/TeX/texbin"),)
_STD_TEXLIVE_ROOT = Path("/usr/local/texlive")
_STD_LEANS = (Path("/opt/homebrew/bin/lean"),)
_SEMVER_RE = re.compile(r"(\d+)")
_TOOL_ENV_KEYS = frozenset({
    "SYNTH_NOTEBOOK_LEAN", "SYNTH_NOTEBOOK_TEX_ROOT", "SYNTH_NOTEBOOK_TEX_BIN",
    "SYNTH_NOTEBOOK_MODEL", "SYNTH_NOTEBOOK_PROVIDER",
})


class RuntimeRefusal(StrEnum):
    INVALID_PATH = "invalid_path"
    UNSAFE_DIRECTORY = "unsafe_directory"
    UNSAFE_CONFIG = "unsafe_config"
    OVERLAPPING_PATHS = "overlapping_paths"
    PROJECT_TOOL_OVERLAP = "project_tool_overlap"
    SYMLINK_ESCAPE = "symlink_escape"
    PYTHON_UNAVAILABLE = "python_unavailable"
    PYTHON_TOO_OLD = "python_too_old"
    PYTHON_ENV_UNAVAILABLE = "python_env_unavailable"
    PYTHON_ENV_LAYOUT = "python_env_invalid_layout"
    PYTHON_ENV_UNREADABLE = "python_env_unreadable"
    PYTHON_ENV_TOO_BROAD = "python_env_prefix_too_broad"
    PYTHON_ENV_TOO_LARGE = "python_env_too_large"
    PYTHON_PROBE_FAILED = "python_probe_failed"
    PYTHON_PROBE_TIMED_OUT = "python_probe_timed_out"
    PYTHON_PROBE_INVALID = "python_probe_invalid"
    PYTHON_RECEIPT_INVALID = "python_receipt_invalid"
    PYTHON_ENV_CHANGED = "python_env_changed"
    PYTHON_PREPARE_FAILED = "python_prepare_failed"
    PYTHON_PREPARE_TIMED_OUT = "python_prepare_timed_out"
    PYTHON_PREPARED_INVALID = "python_prepared_invalid"
    INVALID_EXECUTABLE = "invalid_executable"
    INVALID_TOOLCHAIN = "invalid_toolchain"
    INVALID_MODEL = "invalid_model"
    INVALID_CONFIG = "invalid_config"
    NON_LOOPBACK_REFUSED = "local_runtime_non_loopback_refused"


class RuntimeSource(StrEnum):
    ENV = "env"
    OWNER_CONFIG = "owner_config"
    BUNDLED = "bundled"
    HOMEBREW = "homebrew"
    DETECTED = "detected"
    DISABLED = "disabled"
    MISSING = "missing"


class RuntimeConfigError(ValueError):
    """Typed fail-closed error for runtime and toolchain resolution."""

    def __init__(self, code: RuntimeRefusal, detail: str) -> None:
        self.code, self.detail = code, detail
        super().__init__(f"{code}: {detail}")


@dataclass(frozen=True, slots=True)
class StoragePaths:
    owner: Path
    library: Path

@dataclass(frozen=True, slots=True)
class PythonRuntime:
    executable: Path
    version: str | None
    source: RuntimeSource


@dataclass(frozen=True, slots=True)
class ToolchainConfig:
    lean_bin: str | None = None
    tex_root: str | None = None
    tex_bin: str | None = None
    model_path: str | None = None
    model_runtime: str | None = None
    model_url: str | None = None
    model_name: str | None = None
    model_provider: str | None = None
    lean_project: str | None = None
    python_env: str | None = None

    def to_json_dict(self) -> dict[str, str | None]:
        base: dict[str, str | None] = {
            "schema": TOOLCHAINS_SCHEMA, "lean_bin": self.lean_bin,
            "tex_root": self.tex_root, "tex_bin": self.tex_bin, "model_path": self.model_path,
        }
        extras = (
            ("model_provider", self.model_provider), ("model_runtime", self.model_runtime),
            ("model_url", self.model_url), ("model_name", self.model_name),
            ("lean_project", self.lean_project), ("python_env", self.python_env),
        )
        return {**base, **{k: v for k, v in extras if v is not None}}


@dataclass(frozen=True, slots=True)
class LeanResolution:
    status: str
    state: str
    source: RuntimeSource
    executable: Path | None
    configured_path: str | None
    pinned_by_env: bool
    error: RuntimeRefusal | lean_toolchain.LeanToolchainRefusal | None = None
    display_path: str | None = None


@dataclass(frozen=True, slots=True)
class TexResolution:
    status: str
    state: str
    source: RuntimeSource
    tex_root: Path | None
    tex_bin: Path | None
    tools: dict[str, Path]
    configured_root: str | None
    configured_bin: str | None
    pinned_by_env: bool
    error: RuntimeRefusal | None = None
    display_path: str | None = None


@dataclass(frozen=True, slots=True)
class ModelResolution:
    status: str
    available: bool
    source: RuntimeSource
    path: Path | None
    name: str | None
    identity: str | None
    configured_path: str | None
    pinned_by_env: bool
    error: RuntimeRefusal | None = None
    display_path: str | None = None
    provider_payload: dict[str, object] | None = None

    def to_model_dict(self) -> dict[str, object]:
        if self.provider_payload is not None:
            return dict(self.provider_payload)
        result: dict[str, object] = {
            "available": self.available, "network": False, "source": str(self.source), "status": self.status,
            "runtime": "bundled", "supports_streaming": True, "supports_live_steering": False, "loopback_only": True,
        }
        if self.available and self.path is not None and self.name is not None:
            result.update(path=str(self.path), name=self.name, identity=self.identity, device="CPU")
        elif self.display_path is not None:
            result["path"] = self.display_path
        if self.error is not None:
            result["error"] = str(self.error)
        return result


@dataclass(frozen=True, slots=True)
class ResolvedToolchains:
    lean: LeanResolution
    tex: TexResolution
    model: ModelResolution


def _active_env(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def host_home(env: Mapping[str, str] | None = None, home: Path | None = None) -> Path:
    """The person's home folder. The app's own processes have another HOME."""
    env = _active_env(env)
    if home is not None:
        return home.resolve()
    for key in ("SYNTH_NOTEBOOK_HOST_HOME", "HOME"):
        raw = env.get(key)
        if raw and raw.startswith("/") and "\x00" not in raw and Path(raw).is_dir():
            return Path(raw).resolve()
    return Path.home().resolve()


def _host_search_path(env: Mapping[str, str]) -> str:
    raw = env.get("SYNTH_NOTEBOOK_HOST_PATH", env.get("PATH", ""))
    return os.pathsep.join(p for p in raw.split(os.pathsep) if p.startswith("/") and "\x00" not in p)


def default_owner_dir(*, home: Path | None = None, env: Mapping[str, str] | None = None) -> Path:
    return host_home(env, home) / "Library/Application Support" / APP_SUPPORT_DIR_NAME / "notebook-profile"


def default_library_dir(*, home: Path | None = None, env: Mapping[str, str] | None = None) -> Path:
    return host_home(env, home) / "Library/Application Support" / APP_SUPPORT_DIR_NAME / "notebooks"


def _reject_bad_raw_path(raw: str) -> Path:
    if not isinstance(raw, str) or not raw.startswith("/") or "\x00" in raw or ".." in Path(raw).parts:
        raise RuntimeConfigError(RuntimeRefusal.INVALID_PATH, "canonical absolute path required")
    return Path(raw)


def _overlaps(a: Path, b: Path) -> bool:
    return a.is_relative_to(b) or b.is_relative_to(a)


def _normalize_forbidden(forbidden_roots: Iterable[Path]) -> tuple[Path, ...]:
    roots: list[Path] = []
    for root in forbidden_roots:
        if not root.is_absolute():
            continue
        roots.append(root)
        try:
            if (resolved := root.resolve()) != root:
                roots.append(resolved)
        except OSError:
            continue
    return tuple(roots)


def _check_not_overlapping(candidate: Path, resolved: Path, forbidden: tuple[Path, ...]) -> None:
    lexical = Path(os.path.normpath(str(candidate)))
    for root in forbidden:
        if _overlaps(lexical, root):
            raise RuntimeConfigError(RuntimeRefusal.PROJECT_TOOL_OVERLAP, "tool path overlaps protected directory")
        if _overlaps(resolved, root):
            raise RuntimeConfigError(RuntimeRefusal.SYMLINK_ESCAPE, "tool symlink targets protected directory")


def ensure_private_dir(path: Path, *, create: bool = True) -> Path:
    """Ensure ``path`` is an owner-only (0700), non-symlink directory."""
    if not path.is_absolute() or "\x00" in str(path) or ".." in path.parts:
        raise RuntimeConfigError(RuntimeRefusal.INVALID_PATH, "canonical absolute directory required")
    if os.path.lexists(path):
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            raise RuntimeConfigError(RuntimeRefusal.SYMLINK_ESCAPE, "directory must not be a symlink")
        if not stat.S_ISDIR(info.st_mode):
            raise RuntimeConfigError(RuntimeRefusal.UNSAFE_DIRECTORY, "expected a directory")
    elif create:
        missing, cursor = [], path
        while not os.path.lexists(cursor) and cursor.parent != cursor:
            missing.append(cursor)
            cursor = cursor.parent
        if os.path.lexists(cursor):
            anc = cursor.lstat()
            if stat.S_ISLNK(anc.st_mode) or not stat.S_ISDIR(anc.st_mode) or cursor.resolve() != cursor:
                raise RuntimeConfigError(RuntimeRefusal.SYMLINK_ESCAPE, "ancestor traverses a symlink")
        for directory in reversed(missing):
            os.makedirs(directory, mode=0o700, exist_ok=True)
    else:
        raise RuntimeConfigError(RuntimeRefusal.UNSAFE_DIRECTORY, "directory does not exist")
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or path.resolve() != path:
        raise RuntimeConfigError(RuntimeRefusal.SYMLINK_ESCAPE, "directory traverses a symlink")
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or (info.st_mode & 0o077) != 0:
        raise RuntimeConfigError(RuntimeRefusal.UNSAFE_DIRECTORY, "owner-only 0700 directory required")
    return path


def _resolve_dir(env_key: str, default_fn: Callable[..., Path], *, env: Mapping[str, str] | None, home: Path | None, create: bool) -> Path:
    active = _active_env(env)
    return ensure_private_dir(_reject_bad_raw_path(active[env_key]) if env_key in active else default_fn(home=home, env=active), create=create)

def resolve_owner_dir(*, env: Mapping[str, str] | None = None, home: Path | None = None, create: bool = True) -> Path:
    return _resolve_dir("SYNTH_NOTEBOOK_STATE", default_owner_dir, env=env, home=home, create=create)

def resolve_library_dir(*, env: Mapping[str, str] | None = None, home: Path | None = None, create: bool = True) -> Path:
    return _resolve_dir("SYNTH_NOTEBOOK_LIBRARY", default_library_dir, env=env, home=home, create=create)

def resolve_storage_paths(*, env: Mapping[str, str] | None = None, home: Path | None = None, create: bool = True) -> StoragePaths:
    owner, library = resolve_owner_dir(env=env, home=home, create=create), resolve_library_dir(env=env, home=home, create=create)
    if _overlaps(owner, library):
        raise RuntimeConfigError(RuntimeRefusal.OVERLAPPING_PATHS, "owner profile and notebooks must not overlap")
    return StoragePaths(owner=owner, library=library)


def _check_executable_file(candidate: Path, *, forbidden_roots: tuple[Path, ...], containment_root: Path | None = None, allow_venv_symlink: bool = False, allow_any_safe_symlink: bool = False) -> Path:
    _reject_bad_raw_path(str(candidate))
    if not os.path.lexists(candidate):
        raise RuntimeConfigError(RuntimeRefusal.INVALID_EXECUTABLE, "executable does not exist")
    is_link = candidate.is_symlink()
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise RuntimeConfigError(RuntimeRefusal.SYMLINK_ESCAPE if is_link else RuntimeRefusal.INVALID_EXECUTABLE, "executable unavailable") from exc
    _check_not_overlapping(candidate, resolved, forbidden_roots)
    info = resolved.stat()
    if not stat.S_ISREG(info.st_mode) or not os.access(resolved, os.X_OK):
        raise RuntimeConfigError(RuntimeRefusal.INVALID_EXECUTABLE, "regular executable required")
    if info.st_uid not in (os.getuid(), 0) or (info.st_mode & 0o002):
        raise RuntimeConfigError(RuntimeRefusal.INVALID_EXECUTABLE, "untrusted executable permissions")
    if resolved.parent.stat().st_mode & 0o002:
        raise RuntimeConfigError(RuntimeRefusal.SYMLINK_ESCAPE if is_link else RuntimeRefusal.INVALID_EXECUTABLE, "world-writable directory")
    if containment_root is not None:
        if not resolved.is_relative_to(containment_root.resolve()):
            raise RuntimeConfigError(RuntimeRefusal.SYMLINK_ESCAPE, "executable escapes trusted root")
    elif is_link and not allow_any_safe_symlink:
        same_dir = resolved.parent == candidate.parent.resolve()
        trusted_pair = any(candidate.is_relative_to(p) and resolved.is_relative_to(p) for p in _TRUSTED_PREFIXES)
        if not (same_dir or trusted_pair or (allow_venv_symlink and (candidate.parent.parent / "pyvenv.cfg").is_file())):
            raise RuntimeConfigError(RuntimeRefusal.SYMLINK_ESCAPE, "executable symlink escapes trusted directory")
    return resolved


def _sorted_real_subdirs(parent: Path, *, key: Callable[[Path], object]) -> list[Path]:
    return sorted((e for e in parent.iterdir() if e.is_dir() and not e.is_symlink()), key=key, reverse=True) if parent.is_dir() and not parent.is_symlink() else []

def _semver_key(name: str) -> tuple[tuple[int, ...], str]:
    return (tuple(int(part) for part in _SEMVER_RE.findall(name)), name)


def _bundled_python_candidates(*, bundle_root: Path | None, env: Mapping[str, str], home: Path | None) -> list[tuple[Path, Path | None, bool]]:
    candidates: list[tuple[Path, Path | None, bool]] = []
    inferred = bundle_root or next((p.parent.parent for p in Path(__file__).resolve().parents if p.name == "Resources" and p.parent.name == "Contents"), None)
    if inferred is not None:
        cli_dir = inferred / "Contents/Resources/cli"
        candidates.extend((cli_dir / rel, inferred, False) for rel in ("venv/bin/python3", "venv/bin/python", "bin/python3", "bin/python", "python3", "python") if os.path.lexists(cli_dir / rel))
    xdg = env.get("XDG_DATA_HOME")
    bundled_root = Path(xdg) / "synth-code/bundled" if xdg and xdg.startswith("/") and "\x00" not in xdg else host_home(env, home) / ".local/share/synth-code/bundled"
    for vdir in _sorted_real_subdirs(bundled_root, key=lambda e: _semver_key(e.name)):
        has_cfg = (vdir / "venv/pyvenv.cfg").is_file()
        candidates.extend((vdir / rel, None if has_cfg else vdir, has_cfg) for rel in ("venv/bin/python3", "venv/bin/python") if os.path.lexists(vdir / rel))
    return candidates


def resolve_python(*, env: Mapping[str, str] | None = None, bundle_root: Path | None = None, home: Path | None = None, project_root: Path | None = None, owner: Path | None = None, standard_paths: Iterable[Path] | None = None, probe_version: Callable[[Path], tuple[int, int] | None] | None = None, allow_probe: bool = True) -> PythonRuntime:
    """Resolve Python >= 3.11 portably: env -> bundled CLI venv -> PATH/standard."""
    active = _active_env(env)
    forbidden = _normalize_forbidden(tuple(p for p in (project_root, owner) if p is not None))
    probe = probe_version or probe_python_version

    def _check(candidate: Path, source: RuntimeSource, *, containment: Path | None = None, allow_venv: bool = False, strict: bool = False):
        resolved = _check_executable_file(candidate, forbidden_roots=forbidden, containment_root=containment, allow_venv_symlink=allow_venv)
        if not allow_probe:
            return PythonRuntime(resolved, None, source), None
        version = probe(resolved)
        if version is None:
            if strict:
                raise RuntimeConfigError(RuntimeRefusal.INVALID_EXECUTABLE, "unable to verify Python version")
            return None, None
        if version < MIN_PYTHON_VERSION:
            if strict:
                raise RuntimeConfigError(RuntimeRefusal.PYTHON_TOO_OLD, f"Python {version[0]}.{version[1]} found; >= 3.11 required")
            return None, version
        return PythonRuntime(resolved, f"{version[0]}.{version[1]}", source), version

    if "SYNTH_NOTEBOOK_PYTHON" in active:
        runtime, _ = _check(_reject_bad_raw_path(active["SYNTH_NOTEBOOK_PYTHON"]), RuntimeSource.ENV, allow_venv=True, strict=True)
        assert runtime is not None
        return runtime
    highest_rejected: tuple[int, int] | None = None
    for candidate, containment, allow_venv in _bundled_python_candidates(bundle_root=bundle_root, env=active, home=home):
        runtime, rejected = _check(candidate, RuntimeSource.BUNDLED, containment=containment, allow_venv=allow_venv)
        if runtime is not None:
            return runtime
        if rejected is not None and (highest_rejected is None or rejected > highest_rejected):
            highest_rejected = rejected
    search_path = _host_search_path(active)
    discovered = [Path(p) for name in ("python3", "python3.13", "python3.12", "python3.11") if search_path and (p := shutil.which(name, path=search_path))]
    discovered.extend(_STD_PYTHONS if standard_paths is None else standard_paths)
    seen: set[Path] = set()
    for candidate in discovered:
        if not os.path.lexists(candidate):
            continue
        try:
            if (preview := candidate.resolve(strict=True)) in seen:
                continue
            seen.add(preview)
            runtime, rejected = _check(candidate, RuntimeSource.DETECTED, allow_venv=True)
        except (OSError, RuntimeConfigError):
            continue
        if runtime is not None:
            return runtime
        if rejected is not None and (highest_rejected is None or rejected > highest_rejected):
            highest_rejected = rejected
    if highest_rejected is not None:
        raise RuntimeConfigError(RuntimeRefusal.PYTHON_TOO_OLD, f"Python {highest_rejected[0]}.{highest_rejected[1]} found; >= 3.11 required")
    raise RuntimeConfigError(RuntimeRefusal.PYTHON_UNAVAILABLE, "Python >= 3.11 not found")


def _validate_runtime_fields(model_provider: str | None, model_runtime: str | None, model_url: str | None, model_name: str | None, *, owner: Path | None = None) -> tuple[str | None, str | None, str | None, str | None]:
    try:
        return model_providers.validate_provider_fields(model_provider, model_runtime, model_url, model_name, owner=owner)
    except local_runtime.LocalRuntimeError as exc:
        code = RuntimeRefusal.NON_LOOPBACK_REFUSED if exc.code == local_runtime.LocalRuntimeErrorCode.NON_LOOPBACK_REFUSED else RuntimeRefusal.INVALID_CONFIG
        raise RuntimeConfigError(code, exc.detail) from exc
    except model_providers.ModelProviderError as exc:
        raise RuntimeConfigError(RuntimeRefusal.INVALID_CONFIG, exc.detail or exc.code) from exc


def load_toolchain_config(owner: Path) -> ToolchainConfig:
    """Read and validate ``<owner>/toolchains.json`` strictly."""
    ensure_private_dir(owner, create=False)
    path = owner / _TOOLCHAINS_FILE
    if not os.path.lexists(path):
        return ToolchainConfig()
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode):
        raise RuntimeConfigError(RuntimeRefusal.SYMLINK_ESCAPE, "toolchains.json must not be a symlink")
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or (info.st_mode & 0o077) != 0:
        raise RuntimeConfigError(RuntimeRefusal.UNSAFE_CONFIG, "toolchains.json must be 0600 owner-only")
    if info.st_size > _TOOLCHAINS_MAX_BYTES:
        raise RuntimeConfigError(RuntimeRefusal.INVALID_CONFIG, "toolchains.json exceeds size limit")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeConfigError(RuntimeRefusal.INVALID_CONFIG, "invalid toolchains.json") from exc
    allowed = {"schema", "lean_bin", "tex_root", "tex_bin", "model_path", "model_provider", "model_runtime", "model_url", "model_name", "lean_project", "python_env"}
    if not isinstance(data, dict) or set(data) - allowed or data.get("schema") != TOOLCHAINS_SCHEMA:
        raise RuntimeConfigError(RuntimeRefusal.INVALID_CONFIG, "invalid toolchains.json schema")
    values = {k: (str(_reject_bad_raw_path(data[k])) if data.get(k) is not None else None) for k in ("lean_bin", "tex_root", "tex_bin", "model_path", "lean_project", "python_env")}
    p_kind, rt_kind, rt_url, rt_name = _validate_runtime_fields(data.get("model_provider"), data.get("model_runtime"), data.get("model_url"), data.get("model_name"), owner=owner)
    return ToolchainConfig(**values, model_runtime=rt_kind, model_url=rt_url, model_name=rt_name, model_provider=p_kind)


def _write_toolchain_config_atomic(owner: Path, config: ToolchainConfig) -> Path:
    target = owner / _TOOLCHAINS_FILE
    if os.path.lexists(target) and target.is_symlink():
        raise RuntimeConfigError(RuntimeRefusal.SYMLINK_ESCAPE, "toolchains.json must not be a symlink")
    payload = json.dumps(config.to_json_dict(), indent=2, sort_keys=True, allow_nan=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".toolchains-", dir=owner)
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, target)
        dir_fd = os.open(owner, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return target


def save_toolchain_config(owner: Path, config: ToolchainConfig, *, forbidden_roots: Iterable[Path] = ()) -> Path:
    """Validate all non-null tool paths and atomically persist ``toolchains.json`` (0600)."""
    ensure_private_dir(owner, create=False)
    forbidden = _normalize_forbidden((owner, *forbidden_roots))
    lean_bin, tex_root, tex_bin, model_path = config.lean_bin, config.tex_root, config.tex_bin, config.model_path
    if lean_bin is not None:
        lean_bin = str(validate_lean_path(_reject_bad_raw_path(lean_bin), forbidden_roots=forbidden))
    if tex_root is not None or tex_bin is not None:
        primary = _reject_bad_raw_path(tex_bin if tex_bin is not None else tex_root or "")
        hint = _reject_bad_raw_path(tex_root) if tex_bin is not None and tex_root is not None else None
        r_root, r_bin, _ = validate_tex_paths(primary, tex_root=hint, forbidden_roots=forbidden)
        tex_root, tex_bin = str(r_root), str(r_bin)
    lean_project = None if config.lean_project is None else _validated_lean_project(config.lean_project, forbidden)
    if model_path is not None:
        model_path = str(validate_model_path(_reject_bad_raw_path(model_path), forbidden_roots=forbidden)[0])
    python_env = None if config.python_env is None else _validated_python_env(config.python_env, forbidden)
    p_kind, rt_kind, rt_url, rt_name = _validate_runtime_fields(config.model_provider, config.model_runtime, config.model_url, config.model_name, owner=owner)
    return _write_toolchain_config_atomic(owner, replace(
        config, python_env=python_env, lean_bin=lean_bin, lean_project=lean_project, tex_root=tex_root, tex_bin=tex_bin, model_path=model_path,
        model_runtime=rt_kind, model_url=rt_url, model_name=rt_name, model_provider=p_kind))


def _validated_python_env(raw: str, forbidden: tuple[Path, ...]) -> str:
    # Imported here because the environment module builds on this one.
    from .notebook_python_env import inspect_python_env

    return str(inspect_python_env(_reject_bad_raw_path(raw), forbidden_roots=forbidden).root)


def _validated_lean_project(raw: str, forbidden: tuple[Path, ...]) -> str:
    # Imported here because the setting module builds on this one.
    from .notebook_lean_setting import validate_lean_project

    return str(validate_lean_project(_reject_bad_raw_path(raw), forbidden_roots=forbidden))


def validate_lean_path(path: Path, *, forbidden_roots: Iterable[Path] = ()) -> Path:
    return _check_executable_file(path, forbidden_roots=_normalize_forbidden(forbidden_roots), allow_any_safe_symlink=True)


def _infer_tex_root(bin_dir: Path) -> Path:
    if bin_dir.parent.name == "bin" and len(bin_dir.parent.parent.parts) >= 2:
        return bin_dir.parent.parent
    if bin_dir.name == "bin" and len(bin_dir.parent.parts) >= 2:
        return bin_dir.parent
    raise RuntimeConfigError(RuntimeRefusal.INVALID_TOOLCHAIN, "cannot infer TeX Live installation root")


def _find_tex_bin_under_root(root_dir: Path) -> Path | None:
    bin_base = root_dir / "bin"
    if not bin_base.is_dir() or bin_base.is_symlink():
        return None
    if all((bin_base / name).is_file() for name in _TEX_TOOLS):
        return bin_base
    return next((d for d in _sorted_real_subdirs(bin_base, key=lambda e: e.name) if all((d / n).is_file() for n in _TEX_TOOLS)), None)


def _existing_dir(path: Path, refusal: RuntimeRefusal, label: str, forbidden: tuple[Path, ...]) -> Path:
    _reject_bad_raw_path(str(path))
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise RuntimeConfigError(refusal, f"{label} unavailable") from exc
    if not resolved.is_dir():
        raise RuntimeConfigError(refusal, f"{label} must be a directory")
    _check_not_overlapping(path, resolved, forbidden)
    return resolved


def validate_tex_paths(
    path: Path, *, tex_root: Path | None = None, forbidden_roots: Iterable[Path] = ()
) -> tuple[Path, Path, dict[str, Path]]:
    """Validate a TeX Live bin/root pair and verify all 4 tools stay inside tex_root."""
    forbidden = _normalize_forbidden(forbidden_roots)
    resolved_path = _existing_dir(path, RuntimeRefusal.INVALID_TOOLCHAIN, "TeX directory", forbidden)
    if tex_root is not None:
        installation = _existing_dir(tex_root, RuntimeRefusal.INVALID_TOOLCHAIN, "TeX root", forbidden)
        bin_dir = resolved_path
    elif all(os.path.lexists(resolved_path / name) for name in _TEX_TOOLS):
        bin_dir, installation = resolved_path, _infer_tex_root(resolved_path)
    else:
        found_bin = _find_tex_bin_under_root(resolved_path)
        if found_bin is None:
            raise RuntimeConfigError(RuntimeRefusal.INVALID_TOOLCHAIN, "TeX Live tools not found in directory")
        installation, bin_dir = resolved_path, found_bin.resolve(strict=True)
    _check_not_overlapping(installation, installation, forbidden)
    _check_not_overlapping(bin_dir, bin_dir, forbidden)
    tools = {name: bin_dir / name for name in _TEX_TOOLS}
    for tool_path in tools.values():
        _check_executable_file(tool_path, forbidden_roots=forbidden, containment_root=installation)
    return installation, bin_dir, tools


def validate_model_path(path: Path, *, forbidden_roots: Iterable[Path] = ()) -> tuple[Path, Path, str, str]:
    """Passively verify model snapshot metadata without ever loading weights."""
    forbidden = _normalize_forbidden(forbidden_roots)
    resolved = _existing_dir(path, RuntimeRefusal.INVALID_MODEL, "model directory", forbidden)
    root = resolved.parent.parent if resolved.parent.name == "snapshots" else resolved
    if len(root.parts) < 4:
        raise RuntimeConfigError(RuntimeRefusal.INVALID_MODEL, "invalid model directory")
    _check_not_overlapping(root, root, forbidden)
    pins: dict[str, list[object]] = {}
    for name in _MODEL_FILES:
        try:
            source = (resolved / name).resolve(strict=True)
        except OSError as exc:
            raise RuntimeConfigError(RuntimeRefusal.INVALID_MODEL, f"missing model file: {name}") from exc
        if not source.is_relative_to(root):
            raise RuntimeConfigError(RuntimeRefusal.SYMLINK_ESCAPE, f"model file escapes model root: {name}")
        info = source.stat()
        if not stat.S_ISREG(info.st_mode) or (info.st_mode & 0o002):
            raise RuntimeConfigError(RuntimeRefusal.INVALID_MODEL, f"invalid model file: {name}")
        pins[name] = [str(source), info.st_ino, info.st_size, info.st_mtime_ns]
    return resolved, root, root.name.removeprefix("models--"), hashlib.sha256(json.dumps(pins).encode()).hexdigest()


def _prep_resolution(
    owner: Path | None, env: Mapping[str, str] | None, forbidden_roots: Iterable[Path], ignore_config: bool
) -> tuple[Mapping[str, str], tuple[Path, ...], ToolchainConfig]:
    active = _active_env(env)
    forbidden = _normalize_forbidden((*(p for p in (owner,) if p is not None), *forbidden_roots))
    cfg = load_toolchain_config(owner) if owner is not None and not ignore_config else ToolchainConfig()
    return active, forbidden, cfg


def resolve_lean(
    *, owner: Path | None = None, env: Mapping[str, str] | None = None, home: Path | None = None,
    forbidden_roots: Iterable[Path] = (), ignore_config: bool = False, standard_paths: Iterable[Path] | None = None,
) -> LeanResolution:
    """Resolve Lean: env -> Lean project's elan toolchain -> owner config -> elan -> Homebrew -> PATH."""
    active, forbidden, cfg = _prep_resolution(owner, env, forbidden_roots, ignore_config)
    elan_home = host_home(active, home) / ".elan"
    def _check(raw: str, source: RuntimeSource, pinned: bool) -> LeanResolution:
        try:
            resolved = validate_lean_path(lean_toolchain.installed_lean(_reject_bad_raw_path(raw), elan_home), forbidden_roots=forbidden)
        except (RuntimeConfigError, lean_toolchain.LeanToolchainError) as exc:
            return LeanResolution("Invalid path", "invalid", source, None, cfg.lean_bin, pinned, exc.code, raw)
        return LeanResolution("Available", "unverified", source, resolved, cfg.lean_bin, pinned, None, str(resolved))
    if "SYNTH_NOTEBOOK_LEAN" in active:
        raw = active["SYNTH_NOTEBOOK_LEAN"]
        return LeanResolution("Not configured", "missing", RuntimeSource.DISABLED, None, cfg.lean_bin, True) if raw == "" else _check(raw, RuntimeSource.ENV, True)
    if cfg.lean_project is not None and (pinned := lean_toolchain.project_toolchain(elan_home, Path(cfg.lean_project))) is not None:
        return _check(str(pinned), RuntimeSource.DETECTED, False)
    if not ignore_config and cfg.lean_bin is not None:
        return _check(cfg.lean_bin, RuntimeSource.OWNER_CONFIG, False)
    candidates = [elan_home / "bin/lean", *(_STD_LEANS if standard_paths is None else standard_paths)]
    if (search_path := _host_search_path(active)) and (found := shutil.which("lean", path=search_path)):
        candidates.append(Path(found))
    for candidate in candidates:
        if os.path.lexists(candidate):
            try:
                resolved = validate_lean_path(lean_toolchain.installed_lean(candidate, elan_home), forbidden_roots=forbidden)
            except (RuntimeConfigError, lean_toolchain.LeanToolchainError):
                continue
            return LeanResolution("Available", "unverified", RuntimeSource.DETECTED, resolved, cfg.lean_bin, False, None, str(resolved))
    return LeanResolution("Not configured", "missing", RuntimeSource.MISSING, None, cfg.lean_bin, False)


def resolve_tex(
    *, owner: Path | None = None, env: Mapping[str, str] | None = None, home: Path | None = None,
    forbidden_roots: Iterable[Path] = (), ignore_config: bool = False,
    standard_bins: Iterable[Path] | None = None, texlive_root: Path | None = None,
) -> TexResolution:
    """Resolve TeX Live: env -> owner config -> /Library/TeX/texbin -> texlive/*/bin/* -> PATH."""
    del home
    active, forbidden, cfg = _prep_resolution(owner, env, forbidden_roots, ignore_config)
    def _check(raw_root: str | None, raw_bin: str | None, source: RuntimeSource, pinned: bool) -> TexResolution:
        try:
            primary = _reject_bad_raw_path(raw_bin if raw_bin is not None else raw_root or "")
            hint = _reject_bad_raw_path(raw_root) if raw_bin is not None and raw_root is not None else None
            inst, bdir, tools = validate_tex_paths(primary, tex_root=hint, forbidden_roots=forbidden)
        except RuntimeConfigError as exc:
            return TexResolution("Invalid path", "invalid", source, None, None, {}, cfg.tex_root, cfg.tex_bin, pinned, exc.code, raw_bin or raw_root)
        return TexResolution("Available", "unverified", source, inst, bdir, tools, cfg.tex_root, cfg.tex_bin, pinned, None, str(bdir))
    if "SYNTH_NOTEBOOK_TEX_ROOT" in active or "SYNTH_NOTEBOOK_TEX_BIN" in active:
        raw_root, raw_bin = active.get("SYNTH_NOTEBOOK_TEX_ROOT"), active.get("SYNTH_NOTEBOOK_TEX_BIN")
        if raw_root == "" or raw_bin == "":
            return TexResolution("Not configured", "missing", RuntimeSource.DISABLED, None, None, {}, cfg.tex_root, cfg.tex_bin, True)
        return _check(raw_root, raw_bin, RuntimeSource.ENV, True)
    if not ignore_config and (cfg.tex_root is not None or cfg.tex_bin is not None):
        return _check(cfg.tex_root, cfg.tex_bin, RuntimeSource.OWNER_CONFIG, False)
    candidates: list[tuple[Path, Path | None]] = [(c, None) for c in (_STD_TEX_BINS if standard_bins is None else standard_bins)]
    for year in _sorted_real_subdirs(_STD_TEXLIVE_ROOT if texlive_root is None else texlive_root, key=lambda e: _semver_key(e.name)):
        candidates.extend((arch, year) for arch in _sorted_real_subdirs(year / "bin", key=lambda e: e.name))
    if (search_path := _host_search_path(active)) and (found := shutil.which("pdflatex", path=search_path)):
        candidates.append((Path(found).parent, None))
    for bin_cand, root_hint in candidates:
        if os.path.lexists(bin_cand):
            try:
                inst, bdir, tools = validate_tex_paths(bin_cand, tex_root=root_hint, forbidden_roots=forbidden)
            except RuntimeConfigError:
                continue
            return TexResolution("Available", "unverified", RuntimeSource.DETECTED, inst, bdir, tools, cfg.tex_root, cfg.tex_bin, False, None, str(bdir))
    return TexResolution("Not configured", "missing", RuntimeSource.MISSING, None, None, {}, cfg.tex_root, cfg.tex_bin, False)


def resolve_model(*, owner: Path | None = None, env: Mapping[str, str] | None = None, home: Path | None = None, forbidden_roots: Iterable[Path] = (), ignore_config: bool = False, require_sandbox: bool = True) -> ModelResolution:
    """Passively resolve notebook model: explicit path if pinned, else Codex/Inkling/local catalog."""
    active, forbidden, cfg = _prep_resolution(owner, env, forbidden_roots, ignore_config)
    sandbox_ok = (not require_sandbox) or (sys.platform == "darwin" and _SANDBOX_EXEC.is_file())
    def _check(raw: str, source: RuntimeSource, pinned: bool) -> ModelResolution:
        try:
            resolved, _, name, digest = validate_model_path(_reject_bad_raw_path(raw), forbidden_roots=forbidden)
        except RuntimeConfigError as exc:
            return ModelResolution("Invalid path", False, source, None, None, None, cfg.model_path, pinned, exc.code, raw)
        if not sandbox_ok:
            return ModelResolution("Invalid path", False, source, resolved, name, digest, cfg.model_path, pinned, RuntimeRefusal.INVALID_MODEL, str(resolved))
        return ModelResolution("Available", True, source, resolved, name, digest, cfg.model_path, pinned, None, str(resolved))
    if "SYNTH_NOTEBOOK_MODEL" in active and "SYNTH_NOTEBOOK_PROVIDER" not in active:
        raw = active["SYNTH_NOTEBOOK_MODEL"]
        return ModelResolution("Not configured", False, RuntimeSource.DISABLED, None, None, None, cfg.model_path, True) if raw == "" else _check(raw, RuntimeSource.ENV, True)
    if not ignore_config and cfg.model_path is not None and cfg.model_provider not in ("codex", "inkling") and "SYNTH_NOTEBOOK_PROVIDER" not in active:
        return _check(cfg.model_path, RuntimeSource.OWNER_CONFIG, False)
    try:
        catalog = model_providers.describe_catalog(owner=owner, owner_config=ToolchainConfig() if ignore_config else cfg, env=active, home=home)
    except model_providers.ModelProviderError as exc:
        return ModelResolution("Invalid path", False, RuntimeSource.ENV if "SYNTH_NOTEBOOK_PROVIDER" in active else RuntimeSource.OWNER_CONFIG, None, None, None, cfg.model_path, "SYNTH_NOTEBOOK_PROVIDER" in active, RuntimeRefusal.INVALID_MODEL, str(exc.code))
    src_map = {"env": RuntimeSource.ENV, "owner_config": RuntimeSource.OWNER_CONFIG, "auto": RuntimeSource.DETECTED}
    avail = bool(catalog["available"])
    source = src_map.get(str(catalog.get("source")), RuntimeSource.DETECTED) if avail else RuntimeSource.MISSING
    return ModelResolution("Available" if avail else "Not configured", avail, source, None, str(catalog["selected_model"]) if avail else None, str(catalog["identity"]) if avail else None, cfg.model_path, "SYNTH_NOTEBOOK_PROVIDER" in active, None, None, catalog)


def resolve_toolchains(owner: Path | None = None, *, env: Mapping[str, str] | None = None, home: Path | None = None, forbidden_roots: Iterable[Path] = (), require_model_sandbox: bool = True) -> ResolvedToolchains:
    return ResolvedToolchains(lean=resolve_lean(owner=owner, env=env, home=home, forbidden_roots=forbidden_roots), tex=resolve_tex(owner=owner, env=env, home=home, forbidden_roots=forbidden_roots), model=resolve_model(owner=owner, env=env, home=home, forbidden_roots=forbidden_roots, require_sandbox=require_model_sandbox))


def resolve_local_runtime(owner: Path | None = None, *, env: Mapping[str, str] | None = None, ignore_config: bool = False) -> local_runtime.LocalRuntimeConfig:
    """Passively resolve owner/env loopback model runtime config (zero network I/O)."""
    active = _active_env(env)
    if (active.get("SYNTH_NOTEBOOK_PROVIDER") or "").strip().lower() in ("codex", "inkling"):
        return local_runtime.LocalRuntimeConfig(local_runtime.LocalRuntimeKind.BUNDLED)
    stored = (cfg.model_runtime, cfg.model_url, cfg.model_name) if owner is not None and not ignore_config and (cfg := load_toolchain_config(owner)) else None
    try:
        return local_runtime.resolve_stored_runtime(active, stored)
    except local_runtime.LocalRuntimeError as exc:
        code = RuntimeRefusal.NON_LOOPBACK_REFUSED if exc.code == local_runtime.LocalRuntimeErrorCode.NON_LOOPBACK_REFUSED else RuntimeRefusal.INVALID_CONFIG
        raise RuntimeConfigError(code, exc.detail) from exc


def configure_toolchain(owner: Path, *, tool: str, mode: str, path: str | None = None, tex_root: str | None = None, runtime_kind: str | None = None, url: str | None = None, model_name: str | None = None, forbidden_roots: Iterable[Path] = (), env: Mapping[str, str] | None = None, home: Path | None = None) -> tuple[ToolchainConfig, bool]:
    """Update ``<owner>/toolchains.json`` for ``set``, ``clear``, or ``detect``."""
    if tool not in {"lean", "lean_project", "tex", "model", "local_runtime", "model_provider", "python_env"} or mode not in {"set", "clear", "detect"}:
        raise RuntimeConfigError(RuntimeRefusal.INVALID_CONFIG, f"unknown configure request: {tool}/{mode}")
    cur = load_toolchain_config(owner)
    forbidden = _normalize_forbidden((owner, *forbidden_roots))
    detected = False
    if mode == "clear":
        patch = {
            "lean": {"lean_bin": None}, "lean_project": {"lean_project": None}, "tex": {"tex_root": None, "tex_bin": None},
            "model": {"model_path": None},
            "python_env": {"python_env": None},
            "local_runtime": {"model_provider": None, "model_runtime": None, "model_url": None, "model_name": None},
            "model_provider": {"model_provider": None, "model_runtime": None, "model_url": None, "model_name": None},
        }[tool]
        updated = replace(cur, **patch)
        _write_toolchain_config_atomic(owner, updated)
        return updated, False
    if mode == "set":
        if tool == "model_provider":
            chosen = runtime_kind if runtime_kind is not None else (path or "")
            if not isinstance(chosen, str) or not chosen:
                raise RuntimeConfigError(RuntimeRefusal.INVALID_CONFIG, "provider is required")
            p_k, rt_k, rt_u, rt_n = _validate_runtime_fields(chosen, None, url, model_name, owner=owner)
            updated = replace(cur, model_path=None, model_provider=p_k, model_runtime=rt_k, model_url=rt_u, model_name=rt_n)
        elif tool == "local_runtime":
            chosen = runtime_kind if runtime_kind is not None else (path or "")
            if not isinstance(chosen, str) or not chosen:
                raise RuntimeConfigError(RuntimeRefusal.INVALID_CONFIG, "runtime kind is required")
            prov = None if chosen.strip().lower() == "bundled" else "local_loopback"
            p_k, rt_k, rt_u, rt_n = _validate_runtime_fields(prov, chosen, url, model_name, owner=owner)
            updated = replace(cur, model_provider=p_k, model_runtime=rt_k, model_url=rt_u, model_name=rt_n)
        elif not isinstance(path, str) or not path:
            raise RuntimeConfigError(RuntimeRefusal.INVALID_PATH, "path is required")
        elif tool == "lean":
            updated = replace(cur, lean_bin=str(validate_lean_path(_reject_bad_raw_path(path), forbidden_roots=forbidden)))
        elif tool == "lean_project":
            updated = replace(cur, lean_project=_validated_lean_project(path, forbidden))
        elif tool == "tex":
            r_root, r_bin, _ = validate_tex_paths(_reject_bad_raw_path(path), tex_root=_reject_bad_raw_path(tex_root) if tex_root else None, forbidden_roots=forbidden)
            updated = replace(cur, tex_root=str(r_root), tex_bin=str(r_bin))
        elif tool == "python_env":
            updated = replace(cur, python_env=_validated_python_env(path, forbidden))
        else:
            updated = replace(cur, model_path=str(validate_model_path(_reject_bad_raw_path(path), forbidden_roots=forbidden)[0]))
    else:
        clean_env = {k: v for k, v in _active_env(env).items() if k not in _TOOL_ENV_KEYS}
        updated = cur
        if tool == "lean" and (found := resolve_lean(owner=owner, env=clean_env, home=home, forbidden_roots=forbidden, ignore_config=True)).executable is not None:
            updated, detected = replace(cur, lean_bin=str(found.executable)), True
        elif tool == "tex" and (found_t := resolve_tex(owner=owner, env=clean_env, home=home, forbidden_roots=forbidden, ignore_config=True)).tex_root is not None and found_t.tex_bin is not None:
            updated, detected = replace(cur, tex_root=str(found_t.tex_root), tex_bin=str(found_t.tex_bin)), True
        elif tool == "model_provider":
            cat = model_providers.describe_catalog(owner=owner, owner_config=ToolchainConfig(), env=clean_env, home=home)
            if cat["available"]:
                p_k, rt_k, rt_u, rt_n = _validate_runtime_fields(str(cat["selected_provider"]), None, cat.get("base_url"), str(cat["selected_model"]), owner=owner)
                updated, detected = replace(cur, model_path=None, model_provider=p_k, model_runtime=rt_k, model_url=rt_u, model_name=rt_n), True
        elif tool in {"local_runtime", "lean_project", "python_env"}:
            raise RuntimeConfigError(RuntimeRefusal.INVALID_CONFIG, f"{tool} requires explicit set or clear")
    if mode == "set" or detected:
        _write_toolchain_config_atomic(owner, updated)
    return updated, detected
