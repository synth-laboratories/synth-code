"""Prepare the selected Python environment once, apart from any cell (SUB-877).

A cell may not write beside its packages, so each run would compile them again and
rebuild matplotlib's font list. This step does both once in the same confinement and
loads each native library, which is when macOS checks it. Cells read the result and
cannot change it.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import stat
import subprocess
import tempfile
import time
from collections.abc import Iterable
from dataclasses import asdict, dataclass, fields
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

from . import notebook_cell_sandbox as sandbox
from .notebook_python_env import PythonEnvironment, selected_python_env
from .notebook_runtime import RuntimeConfigError, RuntimeRefusal

__all__ = (
    "Preparation",
    "PreparationState",
    "PreparedEnvironment",
    "last_preparation",
    "preparation_state",
    "prepare_selected_env",
    "prepared_environment",
)

_STORE, _RECEIPT = "python-prepared", "prepared.json"
_BYTECODE, _FONTS = "bytecode", "matplotlib"
_SCHEMA = "synth.notebook-python-prepared.v1"
_FONT_LISTS = "fontlist-*.json"
_RECEIPT_BYTES_MAX, _FONT_BYTES_MAX, _DIAGNOSTIC_BYTES = 64 * 1024, 32 * 1024 * 1024, 2000
_SCRIPT = """
import ctypes, importlib, importlib.util, json, os, py_compile, sys
packages, fonts = sys.argv[1:]
library = os.path.dirname(os.__file__)
sys.path.append(packages)
reply = os.dup(1)
silent = os.open(os.devnull, os.O_WRONLY)
os.dup2(silent, 1)
os.dup2(silent, 2)
OTHER = {"__pycache__", "site-packages", "test", "idlelib", "turtledemo", "ensurepip"}

def files(root, omitted, *suffixes):
    for directory, names, found in os.walk(root):
        names[:] = sorted(name for name in names if name not in omitted)
        yield from (os.path.join(directory, name) for name in sorted(found) if name.endswith(suffixes))

def in_child(work, argument):
    # Package code runs in a child, so one that crashes leaves the rest prepared.
    child = os.fork()
    if child == 0:
        status = 1
        try:
            work(argument)
            status = 0
        finally:
            os._exit(status)
    return os.waitpid(child, 0)[1] == 0

def compiled(path):
    try:
        return py_compile.compile(path, doraise=True) is not None
    except (py_compile.PyCompileError, OSError, ValueError):
        return False

def tally(results):
    results = list(results)
    return sum(results), len(results) - sum(results)

roots = ((library, OTHER), (packages, {"__pycache__"}))
modules = tally(compiled(path) for root, omitted in roots for path in files(root, omitted, ".py"))
loaded = tally(
    in_child(ctypes.CDLL, path) for root, omitted in roots for path in files(root, omitted, ".so", ".dylib")
)
fonts_ready = False
if importlib.util.find_spec("matplotlib") is not None:
    os.environ["MPLCONFIGDIR"] = fonts
    fonts_ready = in_child(importlib.import_module, "matplotlib.font_manager")
os.write(reply, json.dumps({
    "modules": modules[0], "modules_failed": modules[1],
    "libraries": loaded[0], "libraries_failed": loaded[1], "fonts": fonts_ready,
}).encode())
"""


class PreparationState(StrEnum):
    BUNDLED = "bundled"
    NOT_PREPARED = "not_prepared"
    PREPARED = "prepared"
    PACKAGES_CHANGED = "packages_changed"


@dataclass(frozen=True, slots=True)
class Preparation:
    """What one preparation did, and for which environment."""

    environment: str
    root: str
    prepared_at: str
    seconds: float
    modules: int
    modules_failed: int
    libraries: int
    libraries_failed: int
    fonts: bool

    def to_json(self) -> bytes:
        return json.dumps({"schema": _SCHEMA, **asdict(self)}, sort_keys=True).encode()

    @classmethod
    def from_json(cls, data: bytes) -> Preparation:
        try:
            raw = json.loads(data)
            if not isinstance(raw, dict) or raw.pop("schema", None) != _SCHEMA:
                raise ValueError("unknown schema")
            receipt = cls(**raw)
        except (ValueError, TypeError) as exc:
            raise _invalid("unreadable receipt") from exc
        expected = {"environment": str, "root": str, "prepared_at": str, "seconds": float, "fonts": bool}
        for field in fields(cls):
            if type(getattr(receipt, field.name)) is not expected.get(field.name, int):
                raise _invalid(f"receipt has an invalid {field.name}")
        return receipt


@dataclass(frozen=True, slots=True)
class PreparedEnvironment:
    receipt: Preparation
    bytecode: Path
    font_lists: tuple[tuple[str, bytes], ...]

    def install_fonts(self, directory: Path) -> None:
        """Give one run its own copy: matplotlib insists on a directory it can write."""
        for name, data in self.font_lists:
            (directory / name).write_bytes(data)


def _invalid(detail: str) -> RuntimeConfigError:
    return RuntimeConfigError(RuntimeRefusal.PYTHON_PREPARED_INVALID, detail)


def _failed(detail: str) -> RuntimeConfigError:
    return RuntimeConfigError(RuntimeRefusal.PYTHON_PREPARE_FAILED, detail)


def _private_directory(path: Path) -> bool:
    """Whether the directory exists. One that others could write is refused."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise _invalid(f"{path.name[:12]} is not a private directory")
    return True


def _read(path: Path, limit: int) -> bytes:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            data = stream.read(limit + 1)
    except OSError as exc:
        raise _invalid(f"{path.name} unreadable, errno {exc.errno}") from exc
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or len(data) > limit:
        raise _invalid(f"{path.name} is not a private regular file")
    return data


def prepared_environment(owner: Path, environment: PythonEnvironment) -> PreparedEnvironment | None:
    """The preparation of exactly these packages, or ``None`` when there is none."""
    folder = owner / _STORE / environment.digest
    if not _private_directory(folder.parent) or not _private_directory(folder):
        return None
    receipt = Preparation.from_json(_read(folder / _RECEIPT, _RECEIPT_BYTES_MAX))
    if receipt.environment != environment.digest or not _private_directory(folder / _BYTECODE):
        raise _invalid("receipt names another environment")
    lists = tuple(
        (path.name, _read(path, _FONT_BYTES_MAX)) for path in sorted((folder / _FONTS).glob(_FONT_LISTS))
    )
    return PreparedEnvironment(receipt, folder / _BYTECODE, lists)


def last_preparation(owner: Path, root: Path) -> Preparation | None:
    """Passive settings entry. Its packages may have changed since."""
    store = owner / _STORE
    if not _private_directory(store):
        return None
    receipts = [
        Preparation.from_json(_read(path, _RECEIPT_BYTES_MAX)) for path in store.glob(f"*/{_RECEIPT}")
    ]
    return max(
        (receipt for receipt in receipts if receipt.root == str(root)),
        key=lambda receipt: receipt.prepared_at, default=None,
    )


def preparation_state(owner: Path, environment: PythonEnvironment | None) -> PreparationState:
    if environment is None:
        return PreparationState.BUNDLED
    if prepared_environment(owner, environment) is not None:
        return PreparationState.PREPARED
    earlier = last_preparation(owner, environment.root)
    return PreparationState.NOT_PREPARED if earlier is None else PreparationState.PACKAGES_CHANGED


def prepare_selected_env(owner: Path, *, seconds: int, forbidden_roots: Iterable[Path]) -> Preparation:
    """Compile, load and index the selected environment, then publish the result whole."""
    roots = tuple(forbidden_roots)
    environment = selected_python_env(owner, forbidden_roots=roots)
    if environment is None:
        raise RuntimeConfigError(RuntimeRefusal.PYTHON_ENV_UNAVAILABLE, "no Python environment selected")
    if not sandbox.available():
        raise _failed("environment cannot be isolated")
    interpreter = sandbox.CellInterpreter.select(environment)
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="notebook-prepare-", dir=owner) as temporary:
        folder = sandbox.RunFolder.create(Path(temporary))
        for name in (_BYTECODE, _FONTS):
            (folder.outputs / name).mkdir(mode=0o700)
        counts = _run(interpreter, folder, seconds)
        after = selected_python_env(owner, forbidden_roots=roots)
        if after is None or after.digest != environment.digest:
            raise RuntimeConfigError(
                RuntimeRefusal.PYTHON_ENV_CHANGED, "packages changed while they were prepared"
            )
        receipt = Preparation.from_json(json.dumps({
            **counts,
            "schema": _SCHEMA, "environment": environment.digest, "root": str(environment.root),
            "prepared_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "seconds": round(time.monotonic() - started, 3),
        }).encode())
        (folder.outputs / _RECEIPT).write_bytes(receipt.to_json())
        _publish(folder.outputs, owner / _STORE, environment.digest)
    return receipt


def _run(interpreter: sandbox.CellInterpreter, folder: sandbox.RunFolder, seconds: int) -> dict[str, object]:
    program = sandbox.ConfinedProgram(
        _SCRIPT, (str(interpreter.packages), str(folder.outputs / _FONTS)), folder.inputs, seconds,
        bytecode=folder.outputs / _BYTECODE, workers=True,
    )
    try:
        process = sandbox.start(interpreter, folder, program)
    except OSError as exc:
        raise _failed(f"sandbox did not start, errno {exc.errno}") from exc
    try:
        output, _ = process.communicate(timeout=seconds)
    except subprocess.TimeoutExpired as exc:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.communicate()
        raise RuntimeConfigError(
            RuntimeRefusal.PYTHON_PREPARE_TIMED_OUT, f"environment not ready in {seconds} s"
        ) from exc
    if process.returncode != 0:
        detail = output[-_DIAGNOSTIC_BYTES:].decode("utf-8", errors="replace").strip()
        raise _failed(f"exited with status {process.returncode}: {detail}")
    try:
        return dict(json.loads(output))
    except (ValueError, TypeError) as exc:
        raise _failed("preparation reported no result") from exc


def _publish(built: Path, store: Path, digest: str) -> None:
    """Replace every earlier preparation. A running cell only loses its shortcut."""
    try:
        store.mkdir(mode=0o700, exist_ok=True)
        _private_directory(store)
        for earlier in store.iterdir():
            shutil.rmtree(earlier)
        built.rename(store / digest)
    except OSError as exc:
        raise _failed(f"result not stored, errno {exc.errno}") from exc
