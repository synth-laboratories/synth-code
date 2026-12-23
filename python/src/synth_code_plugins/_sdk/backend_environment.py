"""Materialize the installed distribution's pinned backend in an owner-only cache."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path

from synth_code.plugin_envs import plugin_envs_root as plugin_envs_root  # re-exported; core owns the path

from .backend_process import BackendRefused
from .contracts import Activation
from .manifest import load_manifest
from .release_gate import gate_manifest

PUBLIC_PACKS = ("glyph", "econ", "harbor", "hillclimb", "containers", "pressure", "tanha")
INLINE_APPROVAL_PACKS = ("dspy", "gepa-ai", "tracepress")
DEFAULT_ON_PACKS = ("glyph", "pressure", "tanha")


@dataclass(frozen=True)
class Backend:
    pack: str
    digest: str
    module: str
    manifest: object
    files: dict[str, Path]


def _identity(path: Path) -> tuple[int, ...]:
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode):
        raise BackendRefused("plugin_integrity_failed", "discover", "non_regular_input")
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


@dataclass(frozen=True)
class InlinePack:
    digest: str
    manifest: Path
    inputs: tuple[tuple[Path, tuple[int, ...]], ...]

    def require_current(self) -> None:
        for path, recorded in self.inputs:
            if _identity(path) != recorded:
                raise BackendRefused("plugin_integrity_failed", "dispatch", "installed_input_changed")


def inline_pack_digest(pack: str) -> str:
    return inline_pack(pack).digest


def inline_pack(pack: str) -> InlinePack:
    """Bind the approved code and permissions to the wheel that provides this SDK."""
    if pack not in INLINE_APPROVAL_PACKS:
        raise BackendRefused("plugin_not_bundled", "discover", "inline_pack_id")
    package = ("synth_code_plugins", pack.replace("-", "_"))
    try:
        entries = distribution("synth-code").files or ()
    except PackageNotFoundError as error:
        raise BackendRefused("plugin_not_bundled", "discover", "missing_wheel") from error
    digest = hashlib.sha256()
    root = Path(__file__).resolve().parents[1] / package[1]
    inputs = {}
    for item in sorted(entries, key=str):
        if tuple(item.parts[:2]) != package or item.suffix == ".pyc":
            continue
        path = Path(item.locate())
        if ".." in item.parts or path.is_symlink() or not path.is_file() or not item.hash or item.hash.mode != "sha256":
            raise BackendRefused("plugin_integrity_failed", "discover", "unverified_inline_input")
        expected = root.joinpath(*item.parts[2:])
        if path.resolve() != expected or expected in inputs:
            raise BackendRefused("plugin_integrity_failed", "discover", "unexpected_inline_location")
        inputs[expected] = _identity(expected)
        with expected.open("rb") as stream:
            checksum = base64.urlsafe_b64encode(hashlib.file_digest(stream, "sha256").digest()).rstrip(b"=").decode()
        if checksum != item.hash.value:
            raise BackendRefused("plugin_integrity_failed", "discover", "record_hash")
        digest.update(str(item).encode() + b"\0" + checksum.encode() + b"\0")
    manifest = root / "plugin.toml"
    if manifest not in inputs or root / "__init__.py" not in inputs:
        raise BackendRefused("plugin_not_bundled", "discover", "inline_manifest")
    installed = InlinePack(digest.hexdigest(), manifest, tuple(inputs.items()))
    installed.require_current()
    return installed


def bundled_backend(pack: str) -> Backend:
    if pack not in PUBLIC_PACKS:
        raise BackendRefused("plugin_not_bundled", "discover", "pack_id")
    try:
        dist = distribution("synth-code")
    except PackageNotFoundError as error:
        raise BackendRefused("plugin_not_bundled", "discover", "distribution") from error
    prefix = f"synth_code_plugins/{pack}/"
    files = {}
    digest = hashlib.sha256()
    entries = list(dist.files or ())
    if pack == "econ":
        from .discovery import optional_econ_files

        entries.extend(optional_econ_files())
    for item in sorted(entries, key=str):
        name = str(item).removeprefix(prefix)
        # Packs share projection code. Bind every bundled adapter to approval,
        # including the helpers imported by a sibling pack, as well as this lock.
        shared_adapter = (
            len(item.parts) >= 3
            and item.parts[0] == "synth_code_plugins"
            and item.parts[1] in PUBLIC_PACKS
            and (item.parts[1] != "econ" or pack == "econ")
            and item.parts[2:4] != ("backend", "wheelhouse")
            and (
                str(item).endswith(".py")
                or (pack == item.parts[1] == "econ" and item.parts[2] == "reader")
                or item.parts[-1] in {"views.toml", "SKILL.md"}
            )
        )
        if not shared_adapter and (
            name == str(item)
            or not (name == "plugin.toml" or name.startswith("backend/"))
        ):
            continue
        if "__pycache__" in item.parts or name.endswith(".pyc"):
            continue
        if ".." in item.parts or not item.hash or item.hash.mode != "sha256":
            raise BackendRefused(
                "plugin_integrity_failed", "discover", "unverified_input"
            )
        path = Path(item.locate())
        if path.is_symlink() or not path.is_file():
            raise BackendRefused("plugin_integrity_failed", "discover", "missing_input")
        with path.open("rb") as stream:
            checksum = (
                base64.urlsafe_b64encode(hashlib.file_digest(stream, "sha256").digest())
                .rstrip(b"=")
                .decode()
            )
        if checksum != item.hash.value:
            raise BackendRefused("plugin_integrity_failed", "discover", "record_hash")
        digest.update(str(item).encode() + b"\0" + checksum.encode() + b"\0")
        if str(item).startswith(prefix):
            files[name] = path
    for name in ("plugin.toml", "backend/pyproject.toml", "backend/uv.lock"):
        if name not in files:
            raise BackendRefused("plugin_backend_absent", "discover", f"{pack}/{name}")
    # The host lists what the isolated adapter's pack declares: release-gated panels withheld.
    # Bundled side-agent companion backends may declare disableable `default_on` once their
    # locked backend spec passes integrity verification above; `always` is always refused so no
    # isolated backend pack becomes un-disableable (SYN-6645).
    manifest = gate_manifest(load_manifest(files["plugin.toml"].read_text())).manifest
    allowed_activations = (
        frozenset({Activation.EXPLICIT, Activation.DEFAULT_ON})
        if pack in DEFAULT_ON_PACKS
        else frozenset({Activation.EXPLICIT})
    )
    if manifest.id != pack or manifest.activation not in allowed_activations:
        raise BackendRefused("plugin_manifest_invalid", "discover", "activation")
    project = tomllib.loads(files["backend/pyproject.toml"].read_text())
    module = (
        project.get("tool", {}).get("synth-code", {}).get("backend", {}).get("module")
    )
    if not isinstance(module, str) or not re.fullmatch(
        r"[a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)*", module, re.ASCII
    ):
        raise BackendRefused("plugin_backend_absent", "discover", "backend_module")
    digest.update(
        f"{sys.implementation.cache_tag}:{sys.platform}:{os.uname().machine}:{sys.base_prefix}".encode()
    )
    return Backend(pack, digest.hexdigest(), module, manifest, files)


# CPython's bytecode cache: running the env's interpreter writes `__pycache__/*.pyc`
# atomically via `__pycache__/*.pyc.<id>` temp files (live14-gepa2 finding 2, SYN-6594).
# The seal ignores exactly these regular files; the worker never reads them
# (`-X pycache_prefix`, backend_process). A sourceless `.pyc` elsewhere is an importable
# module and stays sealed, as does anything else in a cache dir.
_BYTECODE_CACHE_DIR = "__pycache__"
_BYTECODE_CACHE_RE = re.compile(r".+\.pyc(?:\.[0-9]+)?\Z")
_BYTECODE_TEMP_RE = re.compile(r".+\.pyc\.[0-9]+\Z")


def _bytecode_cache(entry, root) -> bool:
    if (
        entry.parent.name != _BYTECODE_CACHE_DIR
        or _BYTECODE_CACHE_DIR not in entry.relative_to(root).parts[:-1]
        or _BYTECODE_CACHE_RE.fullmatch(entry.name) is None
    ):
        return False
    try:
        mode = entry.lstat().st_mode
    except FileNotFoundError:
        # CPython's atomic replace removes the transient `.pyc.<digits>` between rglob and lstat.
        return _BYTECODE_TEMP_RE.fullmatch(entry.name) is not None
    return stat.S_ISREG(mode)


def _tree_hash(root):
    result = hashlib.sha256()
    for entry in sorted(root.rglob("*")):
        if _bytecode_cache(entry, root):
            continue
        if entry.is_symlink():
            value = os.readlink(entry).encode()
            kind = b"link"
        elif entry.is_file():
            with entry.open("rb") as stream:
                value = hashlib.file_digest(stream, "sha256").digest()
            kind = b"file"
        elif entry.is_dir():
            continue
        else:
            raise BackendRefused(
                "plugin_integrity_failed", "verify", "unexpected_file_type"
            )
        result.update(
            os.fsencode(entry.relative_to(root)) + b"\0" + kind + b"\0" + value + b"\0"
        )
    return result.hexdigest()


def verified_environment(backend, root):
    seal = root / (backend.digest + ".sha256")
    if seal.is_symlink():
        raise BackendRefused("plugin_integrity_failed", "verify", "seal_link")
    if not seal.is_file():
        return False
    env = root / backend.digest
    if (
        env.is_symlink()
        or not env.is_dir()
        or _tree_hash(env) != seal.read_text().strip()
    ):
        raise BackendRefused("plugin_integrity_failed", "verify", "environment_digest")
    return True


def _stage_companions(project: Path, wheelhouse: Path) -> None:
    lock = tomllib.loads((project / "uv.lock").read_text())
    for package in lock.get("package", []):
        source = package.get("source", {})
        if source.get("registry") != "wheelhouse" and not source.get(
            "path", ""
        ).startswith("wheelhouse/"):
            continue
        matched = False
        for wheel in package.get("wheels", []):
            name = wheel.get("filename") or wheel.get("path")
            if not name or Path(name).name != name or not name.endswith(".whl"):
                raise BackendRefused(
                    "plugin_integrity_failed", "build", "companion_name"
                )
            dest = project / "wheelhouse" / name
            path = dest if dest.exists() else wheelhouse / name
            if not path.is_file():
                continue
            if path.is_symlink():
                raise BackendRefused(
                    "plugin_integrity_failed", "build", "companion_link"
                )
            with path.open("rb") as stream:
                checksum = hashlib.file_digest(stream, "sha256").hexdigest()
            if wheel.get("hash") != "sha256:" + checksum:
                raise BackendRefused(
                    "plugin_integrity_failed", "build", "companion_hash"
                )
            if path != dest:
                dest.parent.mkdir(exist_ok=True)
                shutil.copyfile(path, dest)
            matched = True
        if not matched:
            raise BackendRefused(
                "plugin_backend_absent", "build", "locked_companion_missing"
            )


UV_MISSING, UV_STEP = "plugin_uv_missing", "Install uv: https://docs.astral.sh/uv/"


def builder_missing() -> BackendRefused | None:
    """Why no pack with a program of its own can be installed on this computer, or None."""
    if shutil.which("uv"):
        return None
    return BackendRefused(UV_MISSING, "build", "uv", next_action=UV_STEP)


def _python_requirement(project: Path) -> str:
    return tomllib.loads(project.read_text())["project"]["requires-python"]


def _python_path() -> str:
    return str(Path(sys.executable).resolve().parent) + ":/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin"


def _find_python(uv: str, requirement: str, scratch: Path) -> Path:
    """The Python of this computer that meets REQUIREMENT. Nothing is downloaded."""
    # Discovery may inspect the operator's uv interpreter inventory. The
    # subsequent sync uses only the private HOME and the selected path.
    located = subprocess.run(
        [uv, "python", "find", "--system", "--no-config", "--no-project", "--no-python-downloads", requirement],
        env={"HOME": str(Path.home()), "PATH": _python_path(), "UV_CACHE_DIR": str(scratch / "cache")},
        cwd=scratch,
        capture_output=True,
        timeout=10,
        check=False,
    )
    interpreter = Path(os.fsdecode(located.stdout).strip())
    if located.returncode or not interpreter.is_absolute() or not interpreter.is_file():
        raise BackendRefused(
            "plugin_python_unavailable", "build", requirement,
            next_action=f"Install Python {requirement}: uv python install '{requirement}'",
        )
    return interpreter


def cannot_start(backend: Backend) -> BackendRefused | None:
    """What this computer lacks to install BACKEND, or None. Installs nothing."""
    if (missing := builder_missing()) is not None:
        return missing
    try:
        with tempfile.TemporaryDirectory() as scratch:
            _find_python(shutil.which("uv"), _python_requirement(backend.files["backend/pyproject.toml"]), Path(scratch))
    except BackendRefused as refusal:
        return refusal
    except (OSError, subprocess.TimeoutExpired) as error:
        return BackendRefused("plugin_backend_unavailable", "build", type(error).__name__)
    return None


def ensure_environment(backend, root, *, offline: bool = False):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    env = root / backend.digest
    seal = root / (backend.digest + ".sha256")
    with (root / (backend.digest + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if verified_environment(backend, root):
            return env
        if env.exists():
            # An interrupted build never becomes a valid environment.
            shutil.rmtree(env)
        if (missing := builder_missing()) is not None:
            raise missing
        uv = shutil.which("uv")
        try:
            with tempfile.TemporaryDirectory(dir=root) as staging:
                stage = Path(staging)
                project = stage / "project"
                project.mkdir()
                for name, source in backend.files.items():
                    if name.startswith("backend/"):
                        dest = project / name.removeprefix("backend/")
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(source, dest)
                _stage_companions(
                    project, Path(sys.prefix) / "share/synth-code/wheelhouse"
                )
                clean = {
                    "HOME": staging,
                    "XDG_CACHE_HOME": str(stage / "cache"),
                    "UV_CACHE_DIR": str(stage / "cache"),
                    "PATH": _python_path(),
                    "UV_PROJECT_ENVIRONMENT": str(env),
                    "UV_PYTHON_DOWNLOADS": "never",
                    "UV_LINK_MODE": "copy",
                }
                requirement = _python_requirement(project / "pyproject.toml")
                interpreter = _find_python(uv, requirement, stage)
                sync_command = [
                    uv,
                    "sync",
                    "--frozen",
                    "--no-dev",
                    "--no-build",
                    "--no-install-project",
                ]
                if offline:
                    sync_command.append("--offline")
                sync_command.extend(
                    [
                        "--python",
                        str(interpreter),
                        "--project",
                        str(project),
                    ]
                )
                built = subprocess.run(
                    sync_command,
                    cwd=stage,
                    env=clean,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=110,
                    check=False,
                )
                if built.returncode:
                    raise BackendRefused(
                        "plugin_backend_absent", "build", "locked_sync_failed"
                    )
                sites = list((env / "lib").glob("python*/site-packages"))
                if len(sites) != 1:
                    raise BackendRefused(
                        "plugin_backend_unavailable", "build", "python_site_missing"
                    )
                (site,) = sites
                adapter = project / (backend.module + ".py")
                if adapter.is_file():
                    shutil.copyfile(adapter, site / adapter.name)
                # The wheel RECORD and backend digest already bind these pack-local
                # companion modules. Install them with the entry point before sealing.
                for source in sorted(project.glob(f"synth_{backend.pack}_*.py")):
                    if source != adapter:
                        with (
                            source.open("rb") as contents,
                            (site / source.name).open("xb") as companion,
                        ):
                            shutil.copyfileobj(contents, companion)
                module_path = site.joinpath(*backend.module.split("."))
                if (
                    not module_path.with_suffix(".py").is_file()
                    and not (module_path / "__main__.py").is_file()
                ):
                    raise BackendRefused(
                        "plugin_backend_absent", "build", "module_missing"
                    )
                staged_seal = stage / "verified"
                staged_seal.write_text(_tree_hash(env))
                staged_seal.replace(seal)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise BackendRefused(
                "plugin_backend_unavailable", "build", type(error).__name__
            ) from error
        finally:
            if not seal.exists() and env.exists():
                shutil.rmtree(env)
    return env
