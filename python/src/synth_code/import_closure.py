"""The files one part of ``synth_code`` needs, read from its own import statements.

A build that ships a part of the package copies exactly these files. A name that cannot be
resolved, a computed name, or a third-party package the target has no copy of fails the build
and is named with the line that needs it.
"""

from __future__ import annotations

import ast
import re
import sys
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

__all__ = ["COMPUTED", "ClosureRefusal", "ClosureRefused", "ImportSite", "LeftOut", "NeededFile", "resolve"]

# Stands for the module of an import whose name is worked out at run time.
COMPUTED = "<computed name>"
_PACKAGE = "synth_code"
# A child interpreter started with ``-c`` names its module inside a string.
_BOOTSTRAP = re.compile(r"\b(?:from|import)\s+(synth_code(?:\.\w+)+)")


class ClosureRefusal(StrEnum):
    MODULE_MISSING = "import_closure_module_missing"
    THIRD_PARTY = "import_closure_third_party_package"
    LEFT_OUT_UNUSED = "import_closure_left_out_unused"
    DATA_PATH_COMPUTED = "import_closure_data_path_computed"
    MODULE_NAME_COMPUTED = "import_closure_module_name_computed"
    SOURCE_INVALID = "import_closure_source_invalid"


class ClosureRefused(ValueError):
    """The needed files cannot be worked out: code, the site that needs one, and its name."""

    def __init__(self, code: ClosureRefusal, name: str, detail: str) -> None:
        self.code, self.name, self.detail = code, name, detail
        super().__init__(f"{code}: {name}: {detail}")


@dataclass(frozen=True, slots=True)
class ImportSite:
    """The file and line that needs a module."""

    file: str
    line: int

    def __str__(self) -> str:
        return f"{self.file}:{self.line}"


@dataclass(frozen=True, slots=True)
class LeftOut:
    """One import a shared module makes only on a path the shipped part never takes."""

    importer: str
    imported: str
    reason: str


@dataclass(frozen=True, slots=True)
class NeededFile:
    """A file to ship: its place inside the package and who needs it (``None``: a root)."""

    path: Path
    relative: str
    needed_by: ImportSite | None


@dataclass(frozen=True, slots=True)
class _Import:
    module: str
    names: tuple[str, ...]
    line: int


def _is_type_checking(test: ast.expr) -> bool:
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


def _runtime_nodes(node: ast.AST) -> Iterator[ast.AST]:
    """Every node that can run; the body of ``if TYPE_CHECKING:`` cannot."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.If) and _is_type_checking(child.test):
            for other in child.orelse:
                yield other
                yield from _runtime_nodes(other)
            continue
        yield child
        yield from _runtime_nodes(child)


def _callee(node: ast.Call) -> str:
    if isinstance(node.func, ast.Name):
        return node.func.id
    return node.func.attr if isinstance(node.func, ast.Attribute) else ""


def _text(node: ast.expr | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


class _Source:
    """One parsed file: what it imports and which package data it reads."""

    def __init__(self, path: Path, package: str) -> None:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (OSError, SyntaxError, UnicodeDecodeError) as error:
            raise ClosureRefused(ClosureRefusal.SOURCE_INVALID, path.name, str(error)) from error
        self.path = path
        self.imports: list[_Import] = []
        self.data: list[tuple[str, int]] = []
        for node in _runtime_nodes(tree):
            self._read(node, package)

    def _read(self, node: ast.AST, package: str) -> None:
        if isinstance(node, ast.Import):
            self.imports += [_Import(alias.name, (), node.lineno) for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = package.split(".")[: len(package.split(".")) - node.level + 1] if node.level else []
            module = ".".join([*base, *([node.module] if node.module else [])])
            self.imports.append(_Import(module, tuple(alias.name for alias in node.names), node.lineno))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            self.imports += [_Import(name, (), node.lineno) for name in _BOOTSTRAP.findall(node.value)]
        elif isinstance(node, ast.Call):
            self._read_call(node)

    def _read_call(self, node: ast.Call) -> None:
        first = _text(node.args[0]) if node.args else None
        if _callee(node) in ("import_module", "__import__"):
            self.imports.append(_Import(first or COMPUTED, (), node.lineno))
        if (
            _callee(node) == "joinpath"
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Call)
            and _callee(node.func.value) in ("files", "package_files")
            and [_text(argument) for argument in node.func.value.args] == [_PACKAGE]
        ):
            if first is None or len(node.args) != 1:
                raise ClosureRefused(
                    ClosureRefusal.DATA_PATH_COMPUTED, f"{self.path.name}:{node.lineno}",
                    "package data must be named by one literal path",
                )
            self.data.append((first, node.lineno))


class _Resolver:
    def __init__(self, package: Path, left_out: Sequence[LeftOut], external: Mapping[str, str]) -> None:
        self.package = package
        self.left_out = {(item.importer, item.imported) for item in left_out}
        self.external = external
        self.used: set[tuple[str, str]] = set()
        self.found: dict[str, NeededFile] = {}
        self.pending: list[tuple[Path, str, str]] = []

    def module_path(self, name: str) -> Path | None:
        parts = name.split(".")[1:]
        base = self.package.joinpath(*parts)
        for candidate in (base / "__init__.py", *((base.with_suffix(".py"),) if parts else ())):
            if candidate.is_file():
                return candidate
        return None

    def add_file(self, path: Path, needed_by: ImportSite | None) -> bool:
        relative = path.relative_to(self.package).as_posix()
        if relative in self.found:
            return False
        self.found[relative] = NeededFile(path, relative, needed_by)
        return True

    def add_module(self, name: str, needed_by: ImportSite | None) -> None:
        path = self.module_path(name)
        if path is None:
            raise ClosureRefused(
                ClosureRefusal.MODULE_MISSING, name, f"needed by {needed_by}, and not in {self.package}"
            )
        if self.add_file(path, needed_by):
            is_package = path.name == "__init__.py"
            self.pending.append((path, name, name if is_package else name.rpartition(".")[0]))
        if parent := name.rpartition(".")[0]:
            # Python runs a package's own __init__ before any module inside it.
            self.add_module(parent, needed_by)

    def excluded(self, importer: str, module: str) -> bool:
        edge = (importer, module)
        if edge in self.left_out:
            self.used.add(edge)
            return True
        return False

    def follow(self, source: _Source, importer: str) -> None:
        for item in source.imports:
            site = ImportSite(source.path.name, item.line)
            if self.excluded(importer, item.module):
                continue
            if item.module == COMPUTED:
                raise ClosureRefused(
                    ClosureRefusal.MODULE_NAME_COMPUTED, str(site),
                    "import a shipped module by a literal name",
                )
            root = item.module.partition(".")[0]
            if root != _PACKAGE:
                if root not in sys.stdlib_module_names and root not in self.external:
                    raise ClosureRefused(
                        ClosureRefusal.THIRD_PARTY, root, f"imported at {site}; the target has only the standard library"
                    )
                continue
            self.add_module(item.module, site)
            self._follow_names(item, importer, site)
        for relative, line in source.data:
            path = self.package / relative
            site = ImportSite(source.path.name, line)
            if not path.is_file():
                raise ClosureRefused(ClosureRefusal.MODULE_MISSING, relative, f"read at {site}, and not in {self.package}")
            self.add_file(path, site)

    def _follow_names(self, item: _Import, importer: str, site: ImportSite) -> None:
        """``from package import name`` needs a file when the package does not define the name."""
        origin = self.module_path(item.module)
        if origin is None or origin.name != "__init__.py":
            return
        defined = _defined_names(origin)
        for name in item.names:
            child = f"{item.module}.{name}"
            if self.excluded(importer, child):
                continue
            if self.module_path(child) is not None or name not in defined:
                self.add_module(child, site)


def _defined_names(init: Path) -> frozenset[str]:
    names: set[str] = {"*"}
    for node in ast.walk(ast.parse(init.read_text(encoding="utf-8"))):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names.add(node.id)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update((alias.asname or alias.name).partition(".")[0] for alias in node.names)
    return frozenset(names)


def resolve(
    package: Path,
    *,
    modules: Sequence[str],
    scripts: Sequence[Path],
    left_out: Sequence[LeftOut],
    external: Mapping[str, str],
) -> tuple[NeededFile, ...]:
    """Return every package file ``modules`` and ``scripts`` need, in path order.

    ``package`` is the ``synth_code`` folder. ``external`` maps each third-party package that
    may be imported to the reason the target copes without installing it. A ``left_out`` entry
    that matches no import is refused, so the list cannot outlive its cause.
    """
    resolver = _Resolver(package, left_out, external)
    for name in modules:
        resolver.add_module(name, None)
    for script in scripts:
        resolver.follow(_Source(script, ""), script.name)
    while resolver.pending:
        path, name, parent = resolver.pending.pop()
        resolver.follow(_Source(path, parent), name)
    for item in left_out:
        if (item.importer, item.imported) not in resolver.used:
            raise ClosureRefused(
                ClosureRefusal.LEFT_OUT_UNUSED, item.imported, f"{item.importer} no longer imports it; drop the entry"
            )
    return tuple(resolver.found[key] for key in sorted(resolver.found))
