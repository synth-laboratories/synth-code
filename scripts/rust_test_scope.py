"""Locate the Rust test code that SynthStyle source checks exempt.

Tests may use `unwrap`/`expect` and inline lifecycle SQL (docs/engine-v2/STYLE.md). Test code is
every `#[cfg(test)]` item and every file reached through a `#[cfg(test)] mod NAME;` declaration,
with or without `#[path = ...]`, plus the files nested under that module.
"""

from __future__ import annotations

import bisect
import re
import sys
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

if sys.flags.isolated and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from check_engine_core_boundary import COMMENT_EDGE, TOKEN

CFG_OPEN = ["#", "[", "cfg", "("]
PATH_ATTRIBUTE = ["#", "[", "path", "="]
# Crate and directory-owner files declare child modules beside themselves, not in a stem folder.
DIRECTORY_OWNERS = frozenset({"main.rs", "lib.rs", "mod.rs"})
STRING = "<string>"


@dataclass(frozen=True)
class RustToken:
    text: str
    body: str | None  # decoded contents when the token is a string literal
    offset: int


@dataclass(frozen=True)
class RustSource:
    path: Path
    production_strings: tuple[tuple[int, str], ...]  # (line, decoded string) outside tests
    test_spans: tuple[tuple[int, int], ...]  # inclusive 1-based line spans of #[cfg(test)] items
    test_modules: tuple[Path, ...]  # files of out-of-line #[cfg(test)] modules
    path_modules: tuple[Path, ...]  # files of other #[path] modules; test code when this file is

    def in_test_span(self, line: int) -> bool:
        return any(first <= line <= last for first, last in self.test_spans)


@dataclass(frozen=True)
class TestScope:
    sources: dict[Path, RustSource]
    test_roots: frozenset[Path]

    def is_test_file(self, path: Path) -> bool:
        return any(path == root or path.is_relative_to(subtree(root)) for root in self.test_roots)


def subtree(module: Path) -> Path:
    """Directory holding the child modules of a module file."""
    return module.parent if module.name == "mod.rs" else module.with_suffix("")


def rust_tokens(source: str) -> Iterator[RustToken]:
    offset = 0
    while match := TOKEN.search(source, offset):
        head = match.start()
        offset = match.end()
        if match.lastgroup == "block":
            depth = 1
            while depth:
                edge = COMMENT_EDGE.search(source, offset)
                if edge is None:
                    raise ValueError("unterminated Rust block comment")
                depth += 1 if edge[0] == "/*" else -1
                offset = edge.end()
        elif match.lastgroup == "raw":
            close = '"' + match["hash"]
            end = source.find(close, offset)
            if end < 0:
                raise ValueError("unterminated Rust raw string")
            yield RustToken(STRING, source[offset:end], offset)
            offset = end + len(close)
        elif match.lastgroup == "string":
            body = match[0][match[0].index('"') + 1 : -1]
            # Decode Rust line continuation and the escapes used in SQL strings.
            body = re.sub(r"\\\n\s*", "", body)
            body = re.sub(
                r'\\(["\\nrt])',
                lambda m: {"n": "\n", "r": "\r", "t": "\t"}.get(m[1], m[1]),
                body,
            )
            yield RustToken(STRING, body, head)
        elif match.lastgroup in {"token", "char"}:
            yield RustToken(match[0], None, head)


def cfg_test_length(names: list[str], index: int) -> int | None:
    """Token length of a `#[cfg(test)]` or `#[cfg(all(test, ...))]` attribute starting at index.

    `any(test, ...)` also compiles outside tests, so it is production code.
    """
    if names[index : index + len(CFG_OPEN)] != CFG_OPEN:
        return None
    start = index + len(CFG_OPEN)
    depth = 1
    cursor = start
    while depth:
        depth += (names[cursor] == "(") - (names[cursor] == ")")
        cursor += 1
    predicate = names[start : cursor - 1]
    if names[cursor : cursor + 1] != ["]"]:
        return None
    test_only = predicate == ["test"] or (
        predicate[:2] == ["all", "("] and "test" in top_level(predicate[2:-1])
    )
    return cursor + 1 - index if test_only else None


def top_level(tokens: list[str]) -> list[str]:
    depth = 0
    kept = []
    for token in tokens:
        depth += (token == "(") - (token == ")")
        if depth == 0 and token not in {"(", ")"}:
            kept.append(token)
    return kept


def module_files(path: Path, name: str) -> tuple[Path, ...]:
    base = path.parent if path.name in DIRECTORY_OWNERS else path.with_suffix("")
    return (base / f"{name}.rs", base / name / "mod.rs")


def scan(path: Path) -> RustSource:
    source = path.read_text(encoding="utf-8")
    line_starts = [0, *(match.end() for match in re.finditer("\n", source))]

    def line_of(offset: int) -> int:
        return bisect.bisect_right(line_starts, offset)

    items = list(rust_tokens(source))
    names = [item.text for item in items]
    spans: list[tuple[int, int]] = []
    modules: list[Path] = []
    path_modules: list[Path] = []
    strings: list[tuple[int, str]] = []
    index = 0
    while index < len(items):
        attribute = cfg_test_length(names, index)
        if attribute is not None:
            first = line_of(items[index].offset)
            index += attribute
            module_path = None
            if names[index : index + len(PATH_ATTRIBUTE)] == PATH_ATTRIBUTE:
                module_path = items[index + len(PATH_ATTRIBUTE)].body
            while names[index] not in {"{", ";"}:
                index += 1
            if names[index] == ";":
                if module_path is not None:
                    modules.append(path.parent / module_path)
                elif names[index - 2] == "mod":
                    modules.extend(
                        candidate for candidate in module_files(path, names[index - 1]) if candidate.is_file()
                    )
            else:
                depth = 1
                while depth:
                    index += 1
                    depth += (names[index] == "{") - (names[index] == "}")
            spans.append((first, line_of(items[index].offset)))
        elif names[index : index + len(PATH_ATTRIBUTE)] == PATH_ATTRIBUTE:
            index += len(PATH_ATTRIBUTE)
            path_modules.append(path.parent / (items[index].body or ""))
        elif items[index].body is not None:
            strings.append((line_of(items[index].offset), items[index].body or ""))
        index += 1
    return RustSource(path, tuple(strings), tuple(spans), tuple(modules), tuple(path_modules))


def scope_of(paths: Iterable[Path]) -> TestScope:
    sources = {path: scan(path) for path in paths}
    roots = {module for source in sources.values() for module in source.test_modules}
    while True:
        scope = TestScope(sources, frozenset(roots))
        inside = {module for path, source in sources.items() if scope.is_test_file(path) for module in source.path_modules}
        if inside <= roots:
            return scope
        roots |= inside
