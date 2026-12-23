"""Bounded, passive Lean source navigation for SUB-880."""

from __future__ import annotations

import hashlib
import os
import re
import stat
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from synth_code.notebook_lean_lexer import TheoryError, scan
from synth_code.notebook_lean_outline import DeclarationKind, outline
from synth_code.notebook_lean_screen import DialectError, DialectRefusal, screen
from synth_code.notebook_policy import _read_input

from .limits import LIMITS

__all__ = [
    "Declaration",
    "LocalModules",
    "TheoryError",
    "check_dialect",
    "declarations",
    "import_order",
    "imported_modules",
    "local_modules",
    "locate",
    "module_name",
    "module_root",
    "read_sources",
]

_MAX_BYTES = LIMITS.notebook_theory_source_max_bytes
_MAX_FILES = LIMITS.notebook_theory_source_max_files
_NAME = r"[A-Za-z_][A-Za-z_0-9']*(?:\.[A-Za-z_][A-Za-z_0-9']*)*"
_DECLARED = r"[^\W\d][\w'!?]*(?:\.[^\W\d][\w'!?]*)*"
_IMPORT = re.compile(rf"(?m)^\s*(?:public[ \t]+)?import\s+({_NAME})[ \t\r]*$")
_LAKE_FILES = ("lakefile.toml", "lakefile.lean", "lean-toolchain")
_CORE_LIBRARIES = frozenset({"Init", "Lean", "Std"})
_CORE_NAMES = frozenset({"init", "lean", "std", "lake"})


@dataclass(frozen=True, slots=True)
class Declaration:
    file: str
    name: str
    line: int
    kind: str
    statement: str
    source_digest: str
    dependencies: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class LocalModules:
    """Project files that ``file`` needs, in compile order, without ``file`` itself."""

    file: str
    module_root: str
    dependencies: tuple[str, ...]


def _imports(masked: str) -> tuple[str, ...]:
    return tuple(match.group(1) for match in _IMPORT.finditer(masked))


def imported_modules(data: bytes) -> tuple[str, ...]:
    return _imports(scan(data.decode("utf-8")).masked)


def _is_module_path(path: PurePosixPath) -> bool:
    return path.suffix == ".lean" and all(
        re.fullmatch(_NAME, part) and "." not in part for part in path.with_suffix("").parts
    )


def module_root(root: Path, file: str) -> str:
    """Folder that ``file``'s local imports are relative to, as a project-relative path.

    The nearest folder with a Lake file or toolchain pin decides, else the project root. When
    the path below it has a folder that Lean cannot name, such as ``two-report/``, the file can
    only be a module of its own folder.
    """
    path = PurePosixPath(file)
    if path.is_absolute() or ".." in path.parts:
        raise TheoryError("expected explicit relative Lean source path")
    chosen = PurePosixPath()
    for folder in path.parents:
        if any((root / folder / name).is_file() for name in _LAKE_FILES):
            chosen = folder
            break
    if not _is_module_path(path.relative_to(chosen)):
        chosen = path.parent
    return "" if chosen == PurePosixPath() else str(chosen)


def module_name(folder: str, file: str) -> str:
    path = PurePosixPath(file)
    if not path.is_relative_to(folder) or not _is_module_path(path.relative_to(folder)):
        raise TheoryError("dependency outside the Lean module root")
    return ".".join(path.relative_to(folder).with_suffix("").parts)


def read_sources(root: Path, file: str, dependencies: Sequence[str]) -> dict[str, bytes]:
    paths = [file, *dependencies]
    if (
        len(paths) > _MAX_FILES
        or not all(isinstance(path, str) for path in paths)
        or len({path.casefold() for path in paths}) != len(paths)
    ):
        raise TheoryError("duplicate or excessive selected sources")
    total = 0
    result = {}
    for path in paths:
        if not _is_module_path(PurePosixPath(path.rpartition("/")[2])):
            raise TheoryError(f"file name is not a Lean module name: {path}")
        data = _read_input(root, path)
        try:
            data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise TheoryError("Lean source must be UTF-8") from exc
        total += len(data)
        if total > _MAX_BYTES:
            raise TheoryError("Lean sources exceed byte limit")
        result[path] = data
    return result


def _is_project_file(root: Path, path: str) -> bool:
    try:
        return stat.S_ISREG(os.lstat(root / path).st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False


def import_order(file: str, folder: str, read: Callable[[str], bytes | None]) -> tuple[str, ...]:
    """``file`` last, after the sources it needs. ``read`` returns None for a library module."""
    order: list[str] = []
    active: list[str] = []

    def visit(path: str, data: bytes) -> None:
        if path in active:
            raise TheoryError("Lean modules import each other")
        if path in order:
            return
        if len(order) + len(active) >= _MAX_FILES:
            raise TheoryError("too many local Lean modules")
        active.append(path)
        for module in imported_modules(data):
            imported = str(PurePosixPath(folder, *module.split(".")).with_suffix(".lean"))
            if (found := read(imported)) is not None:
                visit(imported, found)
        active.pop()
        order.append(path)

    if (data := read(file)) is None:
        raise TheoryError(f"missing Lean source {file}")
    visit(file, data)
    return tuple(order)


def local_modules(root: Path, file: str) -> LocalModules:
    """Follow imports through project files only. Reads source; never runs Lean or Lake."""
    folder = module_root(root, file)

    def read(path: str) -> bytes | None:
        # The selected file is read even when missing, so that its own error is reported.
        if path != file and not _is_project_file(root, path):
            return None
        return read_sources(root, path, ())[path]

    return LocalModules(file, folder, import_order(file, folder, read)[:-1])


# What a paper or a note can link to by name. ``notebook_theory_graph`` lists every kind.
_LINKED = frozenset({
    DeclarationKind.THEOREM, DeclarationKind.LEMMA, DeclarationKind.AXIOM, DeclarationKind.DEF, DeclarationKind.ABBREV,
    DeclarationKind.OPAQUE,
})


def declarations(file: str, data: bytes) -> tuple[Declaration, ...]:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise TheoryError("Lean source must be UTF-8") from exc
    found = outline(text)
    digest = hashlib.sha256(data).hexdigest()
    return tuple(
        Declaration(file, item.name, item.line, str(item.kind), item.statement, digest, found.imports)
        for item in found.declarations if item.kind in _LINKED and item.name is not None
    )


def locate(file: str, data: bytes, name: str) -> Declaration:
    if not re.fullmatch(_DECLARED, name):
        raise TheoryError("expected fully qualified Lean declaration name")
    matches = [item for item in declarations(file, data) if item.name == name]
    if len(matches) != 1:
        raise TheoryError("missing declaration" if not matches else "ambiguous declaration")
    return matches[0]


def _is_core(module: str) -> bool:
    return module in _CORE_LIBRARIES or module.startswith(("Init.", "Std."))


def check_dialect(
    modules: Mapping[str, tuple[str, bytes]], *, compiled: Callable[[str], bool]
) -> None:
    """Refuse source that Lean must not elaborate here.

    ``modules`` maps each staged module name to its file and bytes. ``compiled`` tells whether
    the selected Lean project provides a module.
    """
    for module, (file, _) in modules.items():
        # macOS file names ignore case, so `init.lean` would replace `Init`.
        if module.partition(".")[0].casefold() in _CORE_NAMES:
            raise DialectError(
                DialectRefusal.SHADOWED_LIBRARY,
                f"module {module} shadows the Lean library",
                file=file,
                line=1,
                column=0,
            )
    for file, data in modules.values():
        for item in screen(file, data.decode("utf-8")):
            if item.module in modules or _is_core(item.module) or compiled(item.module):
                continue
            raise DialectError(
                DialectRefusal.IMPORT_UNAVAILABLE,
                f"unavailable or unselected Lean dependency {item.module}",
                file=file,
                line=item.line,
                column=0,
            )
