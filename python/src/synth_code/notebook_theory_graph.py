"""Which Lean statements a project has, what each rests on, and what is still open.

The files are the only source. A note, a ticked box or a page never changes a state here, and no
state here says "proved": ``no_hole`` means that nobody can see a ``sorry``. The digests in the answer
name the exact bytes that were read, so ``graph_freshness`` can say when they are no longer the bytes
on disk.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import Any

from synth_code.notebook_lean_outline import DeclarationKind, Outline, Outlined, outline
from synth_code.notebook_policy import PolicyError, _read_input
from synth_code.notebook_project import NotebookProject
from synth_code.notebook_theory_source import TheoryError, module_root

from .limits import LIMITS

__all__ = (
    "MAX_WALK_DEPTH", "Freshness", "ProofState", "graph_freshness", "project_dependency_graph", "safe_read_text",
    "transitive_dependents", "walk_project_files",
)

MAX_WALK_DEPTH = LIMITS.notebook_theory_graph_max_walk_depth
_MAX_LEAN_FILES = LIMITS.notebook_theory_graph_max_lean_files
_MAX_FILE_BYTES = LIMITS.notebook_theory_graph_max_file_bytes
_MAX_TOTAL_BYTES = LIMITS.notebook_theory_graph_max_total_bytes
_MAX_WALK_ENTRIES = LIMITS.notebook_theory_graph_max_walk_entries
_SKIP_DIRS = frozenset({".git", ".lake", ".synth-notebook", "build", "node_modules", "__pycache__"})
_DIGEST = re.compile(r"[a-f0-9]{64}")


class ProofState(StrEnum):
    """What the source shows about one declaration. The first that applies, in this order."""

    OPEN = "open"
    RESTS_ON_OPEN = "rests_on_open"
    UNKNOWN = "unknown"
    ASSUMED = "assumed"
    RESTS_ON_ASSUMED = "rests_on_assumed"
    NO_HOLE = "no_hole"


class Freshness(StrEnum):
    CURRENT = "current"
    STALE = "stale"


class _ReadFailure(StrEnum):
    UNREADABLE = "unreadable_or_oversized"
    NOT_READ = "project_limit_reached"


_Key = tuple[str, str]


@dataclass(frozen=True, slots=True)
class _Node:
    file: str
    name: str
    item: Outlined

    @property
    def key(self) -> _Key:
        return self.file, self.name


@dataclass(frozen=True, slots=True)
class Walk:
    files: tuple[str, ...]
    complete: bool


def _walk(root: Path, suffix: str, max_files: int, exclude: frozenset[str]) -> Walk:
    found: list[str] = []
    visited = 0
    complete = True
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        rel_dir = Path(dirpath).relative_to(root)
        kept = [
            name for name in sorted(dirnames)
            if name not in _SKIP_DIRS and not name.startswith(".") and not (Path(dirpath) / name).is_symlink()
        ]
        if kept and len(rel_dir.parts) >= MAX_WALK_DEPTH:
            kept, complete = [], False
        visited += len(dirnames)
        dirnames[:] = kept
        for name in sorted(filenames):
            visited += 1
            if visited > _MAX_WALK_ENTRIES:
                return Walk(tuple(found), False)
            if not name.endswith(suffix) or name in exclude:
                continue
            try:
                info = (Path(dirpath) / name).lstat()
            except OSError:
                complete = False
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            if len(found) >= max_files:
                return Walk(tuple(found), False)
            found.append((rel_dir / name).as_posix())
    return Walk(tuple(found), complete)


def walk_project_files(
    root: Path, suffix: str, *, max_files: int, exclude_names: frozenset[str] = frozenset()
) -> Walk:
    return _walk(root, suffix, max_files, exclude_names)


def safe_read_text(root: Path, rel_path: str) -> tuple[str, str] | None:
    try:
        raw = _read_input(root, rel_path)
    except (PolicyError, OSError):
        return None
    if len(raw) > _MAX_FILE_BYTES:
        return None
    try:
        return raw.decode("utf-8"), hashlib.sha256(raw).hexdigest()
    except UnicodeDecodeError:
        return None


@dataclass(frozen=True, slots=True)
class _Corpus:
    """Every Lean file that was read, and the ones that were not."""

    files: tuple[str, ...]
    outlines: Mapping[str, Outline]
    digests: Mapping[str, str]
    unread: Mapping[str, str]
    complete: bool

    @classmethod
    def read(cls, root: Path) -> _Corpus:
        walked = _walk(root, ".lean", _MAX_LEAN_FILES, frozenset({"lakefile.lean"}))
        outlines, digests, unread = {}, {}, {}
        total = 0
        for path in walked.files:
            loaded = safe_read_text(root, path)
            if loaded is None:
                unread[path] = str(_ReadFailure.UNREADABLE)
                continue
            text, digest = loaded
            total += len(text.encode())
            if total > _MAX_TOTAL_BYTES:
                unread[path] = str(_ReadFailure.NOT_READ)
                continue
            digests[path] = digest
            try:
                outlines[path] = outline(text)
            except TheoryError as exc:
                unread[path] = str(exc)
        return cls(walked.files, outlines, digests, unread, walked.complete)


def _import_targets(root: Path, corpus: _Corpus) -> dict[str, dict[str, str | None]]:
    """For each file, the project file each import names, or None for a library module."""
    known = set(corpus.files)
    targets: dict[str, dict[str, str | None]] = {}
    for path, item in corpus.outlines.items():
        folder = module_root(root, path)
        targets[path] = {}
        for module in item.imports:
            file = str(PurePosixPath(folder, *module.split(".")).with_suffix(".lean"))
            targets[path][module] = file if file in known else None
    return targets


def _reachable(path: str, targets: Mapping[str, Mapping[str, str | None]]) -> frozenset[str]:
    """The file and every project file it imports, directly or not."""
    seen = {path}
    waiting = [path]
    while waiting:
        for file in targets.get(waiting.pop(), {}).values():
            if file is not None and file not in seen:
                seen.add(file)
                waiting.append(file)
    return frozenset(seen)


def _candidates(node: _Node, reference: str) -> Iterable[str]:
    """The full names one reference can mean, in Lean's order: inside out, then what is open."""
    parts = node.item.namespace.split(".") if node.item.namespace else []
    # `foo.trans` uses `foo`: a dotted name can end in fields of the declaration it names.
    pieces = reference.removeprefix("_root_.").split(".")
    for length in range(len(pieces), 0, -1):
        name = ".".join(pieces[:length])
        for depth in range(len(parts), 0, -1):
            yield ".".join([*parts[:depth], name])
        yield name
        for opened in node.item.opened:
            yield f"{opened}.{name}"
            for depth in range(len(parts), 0, -1):
                yield ".".join([*parts[:depth], opened, name])


def _uses(node: _Node, by_name: Mapping[str, list[_Node]], reachable: frozenset[str]) -> set[_Key]:
    used: set[_Key] = set()
    for reference in node.item.references:
        for name in _candidates(node, reference):
            hits = [other.key for other in by_name.get(name, []) if other.file in reachable and other.key != node.key]
            if hits:
                used.update(hits)
                break
    return used


def _closure(start: _Key, edges: Mapping[_Key, set[_Key]]) -> dict[_Key, _Key]:
    """Everything ``start`` rests on, each with the declaration that led to it."""
    came: dict[_Key, _Key] = {}
    waiting = deque([start])
    while waiting:
        current = waiting.popleft()
        for used in sorted(edges[current]):
            if used not in came and used != start:
                came[used] = current
                waiting.append(used)
    return came


def _path(target: _Key, came: Mapping[_Key, _Key]) -> list[str]:
    path = [target[1]]
    while (target := came[target]) in came:
        path.append(target[1])
    return path[::-1]


def _state(
    node: _Node, nodes: Mapping[_Key, _Node], edges: Mapping[_Key, set[_Key]], blind: bool
) -> tuple[ProofState, list[str]]:
    """The state, and the shortest way to what it rests on."""
    if node.item.holes:
        return ProofState.OPEN, []
    came = _closure(node.key, edges)
    for key in came:
        if nodes[key].item.holes:
            return ProofState.RESTS_ON_OPEN, _path(key, came)
    if blind:
        return ProofState.UNKNOWN, []
    if node.item.kind is DeclarationKind.AXIOM:
        return ProofState.ASSUMED, []
    for key in came:
        if nodes[key].item.kind is DeclarationKind.AXIOM:
            return ProofState.RESTS_ON_ASSUMED, _path(key, came)
    return ProofState.NO_HOLE, []


def project_dependency_graph(project: NotebookProject) -> dict[str, Any]:
    """Every declaration with its statement, proof state and dependencies. Lean does not run."""
    corpus = _Corpus.read(project.root)
    targets = _import_targets(project.root, corpus)
    nodes: dict[_Key, _Node] = {}
    for path, item in corpus.outlines.items():
        for found in item.declarations:
            # Lean names an example or a plain instance by itself, so its line identifies it here.
            name = found.name or f"{found.kind}@{found.line}"
            nodes.setdefault((path, name), _Node(path, name, found))
    by_name: dict[str, list[_Node]] = {}
    for node in nodes.values():
        by_name.setdefault(node.name, []).append(node)
    reach = {path: _reachable(path, targets) for path in corpus.outlines}
    edges = {key: _uses(node, by_name, reach[node.file]) for key, node in nodes.items()}
    used_by: dict[_Key, set[_Key]] = {key: set() for key in nodes}
    for key, used in edges.items():
        for other in used:
            used_by[other].add(key)

    declarations = []
    for node in sorted(nodes.values(), key=lambda n: (n.file, n.item.line, n.name)):
        item, imports = node.item, targets[node.file]
        blind = bool(reach[node.file] & corpus.unread.keys()) or not corpus.complete
        state, via = _state(node, nodes, edges, blind)
        declarations.append({
            "name": node.name, "short_name": item.short_name or node.name, "file": node.file,
            "module": node.file.removesuffix(".lean").replace("/", "."),
            "line": item.line, "end_line": item.end_line, "kind": str(item.kind), "statement": item.statement,
            "source_digest": corpus.digests[node.file],
            "imports": list(imports),
            "local_imports": [module for module, file in imports.items() if file is not None],
            "external_imports": [module for module, file in imports.items() if file is None],
            "depends_on": sorted({name for _, name in edges[node.key]}),
            "depended_by": sorted({name for _, name in used_by[node.key]}),
            "has_sorry": bool(item.holes), "sorry_lines": list(item.holes),
            "proof_state": str(state), "via": via,
        })
    holes = [
        {"file": node.file, "line": line, "declaration": node.name}
        for node in nodes.values() for line in node.item.holes
    ] + [
        {"file": path, "line": line, "declaration": None}
        for path, item in corpus.outlines.items() for line in item.loose_holes
    ]
    errors = [{"file": path, "error": error} for path, error in sorted(corpus.unread.items())]
    return {
        "files": list(corpus.files), "digests": dict(corpus.digests),
        "complete": corpus.complete and not corpus.unread,
        "declarations": declarations,
        "import_edges": [
            {
                "file": path, "module": path.removesuffix(".lean").replace("/", "."), "target_module": module,
                "target_file": file, "local": file is not None,
            }
            for path, imports in sorted(targets.items()) for module, file in imports.items()
        ],
        "sorry_locations": sorted(holes, key=lambda hole: (hole["file"], hole["line"])),
        "parse_errors": errors,
        "counts": {
            "files": len(corpus.files), "declarations": len(declarations), "sorry_count": len(holes),
            "parse_errors": len(errors),
            "proof_states": {
                str(state): sum(item["proof_state"] == state for item in declarations) for state in ProofState
            },
        },
    }


def graph_freshness(project: NotebookProject, shown: object) -> dict[str, Any]:
    """Whether the graph someone is looking at still describes the files. ``shown`` is its ``digests``."""
    if not isinstance(shown, dict) or not all(
        isinstance(path, str) and isinstance(digest, str) and _DIGEST.fullmatch(digest)
        for path, digest in shown.items()
    ):
        raise TheoryError("expected the digests of the shown graph")
    walked = _walk(project.root, ".lean", _MAX_LEAN_FILES, frozenset({"lakefile.lean"}))
    live = {
        path: loaded[1] for path in walked.files if (loaded := safe_read_text(project.root, path)) is not None
    }
    changed = sorted(path for path in shown.keys() & live.keys() if shown[path] != live[path])
    added, removed = sorted(live.keys() - shown.keys()), sorted(shown.keys() - live.keys())
    stale = bool(changed or added or removed)
    return {
        "state": str(Freshness.STALE if stale else Freshness.CURRENT),
        "changed": changed, "added": added, "removed": removed,
    }


def transitive_dependents(graph: dict[str, Any], seeds: set[str]) -> dict[str, list[str]]:
    """Everything that rests on the seeds, with the way to it. Two files may use one name; both count."""
    children: dict[str, set[str]] = {}
    for node in graph.get("declarations", []):
        children.setdefault(node["name"], set()).update(node["depended_by"])
    visited: dict[str, list[str]] = {}
    queue = deque((seed, [seed]) for seed in sorted(seeds) if seed in children)
    while queue:
        current, path = queue.popleft()
        for child in sorted(children[current]):
            if child in seeds or child in visited or child not in children:
                continue
            visited[child] = [*path, child]
            queue.append((child, visited[child]))
    return visited
