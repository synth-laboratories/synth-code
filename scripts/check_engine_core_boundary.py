#!/usr/bin/env python3
"""Enforce the engine-core I/O, wall clock, and randomness boundary (P12)."""

from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CRATE = ROOT / "crates" / "engine-core"
# Explicit leaves avoid bringing new ambient capabilities into core by glob or re-export.
STD_PATHS = {
    ("collections", "BTreeMap"),
    ("collections", "BTreeSet"),
    ("error", "Error"),
    ("num", "NonZeroU32"),
}
MACROS = {
    "assert",
    "assert_eq",
    "assert_ne",
    "cfg",
    "debug_assert",
    "debug_assert_eq",
    "debug_assert_ne",
    "identifier",
    "macro_rules",
    "matches",
    "transition_table",
    "unreachable",
    "vec",
}
DEPENDENCIES = {
    "serde": {"version": "1", "features": ["derive"]},
    "thiserror": "2",
    "sha2": {"version": "0.10", "default-features": False, "features": ["force-soft"]},
}
TOKEN = re.compile(
    r'(?P<line>//[^\n]*)|(?P<block>/\*)|(?P<raw>(?:br|cr|r)(?P<hash>\#*)")'
    r'|(?P<string>(?:b|c)?"(?:\\.|[^"\\])*")'
    r"|(?P<char>b?'(?:\\.|[^'\\\n])')"
    r"|(?P<token>(?:r\#)?[^\W\d]\w*|::|!=|[^\s])",
    re.DOTALL,
)
COMMENT_EDGE = re.compile(r"/\*|\*/")
KANI_MODULE = ["#", "[", "cfg", "(", "kani", ")", "]", "mod"]
DELIMITERS = {"(": ")", "[": "]", "{": "}"}


def tokens(source: str) -> list[tuple[str, int]]:
    items = []
    offset = 0
    line = 1
    while match := TOKEN.search(source, offset):
        line += source.count("\n", offset, match.start())
        end = match.end()
        if match.lastgroup == "block":
            depth = 1
            while depth:
                edge = COMMENT_EDGE.search(source, end)
                if edge is None:
                    raise ValueError(f"line {line}: unterminated block comment")
                depth += 1 if edge[0] == "/*" else -1
                end = edge.end()
        elif match.lastgroup == "raw":
            close = '"' + match["hash"]
            close_position = source.find(close, end)
            if close_position < 0:
                raise ValueError(f"line {line}: unterminated raw string")
            end = close_position + len(close)
        elif match.lastgroup == "token":
            items.append((match[0].removeprefix("r#"), line))
        line += source.count("\n", match.start(), end)
        offset = end
    return items


def kani_module_bodies(names: list[str]) -> list[range]:
    """Find inline top-level module bodies compiled only for Kani."""
    bodies = []
    closing = []
    body_start = None
    for index, name in enumerate(names):
        if not closing and names[index : index + len(KANI_MODULE)] == KANI_MODULE:
            declaration = index + len(KANI_MODULE)
            if (
                declaration + 1 < len(names)
                and names[declaration].isidentifier()
                and names[declaration + 1] == "{"
            ):
                body_start = declaration + 1
        if name in DELIMITERS:
            closing.append(DELIMITERS[name])
        elif name in DELIMITERS.values():
            if not closing or name != closing.pop():
                raise ValueError("unbalanced Rust delimiters")
            if not closing and body_start is not None and index > body_start:
                bodies.append(range(body_start + 1, index))
                body_start = None
    if closing:
        raise ValueError("unbalanced Rust delimiters")
    return bodies


def source_errors(source: str, relative: Path) -> list[str]:
    items = tokens(source)
    names = [name for name, _ in items]
    kani_bodies = kani_module_bodies(names)
    errors = []
    for index, (name, line) in enumerate(items):
        following = names[index + 1 : index + 5]
        reason = None
        if name == "std":
            path_segments = tuple(following[1::2])
            if (
                len(following) < 4
                or following[0::2] != ["::", "::"]
                or path_segments not in STD_PATHS
            ):
                reason = "std path is outside the explicit pure allowlist"
        elif name in {"extern", "core", "alloc"}:
            reason = "external or alternate standard library namespace"
        elif (
            following[:1] == ["!"]
            and following[1:2] in [["("], ["{"], ["["]]
            and name.isidentifier()
            and name not in MACROS | {"if", "return", "while"}
            and not (
                any(index in body for body in kani_bodies)
                and (
                    (name == "panic" and names[index - 1 : index] != ["::"])
                    or (name == "cover" and names[index - 2 : index] == ["kani", "::"])
                )
            )
        ):
            reason = f"macro {name}! is outside the pure allowlist"
        elif name == "path" and following[:1] == ["="]:
            reason = "module path override bypasses source inventory"
        elif name == "Value" and names[max(0, index - 2) : index] == [
            "serde_json",
            "::",
        ]:
            reason = "domain states require typed values"
        if reason:
            errors.append(f"{relative}:{line}: {reason}")
    return errors


def check_source(path: Path) -> list[str]:
    return source_errors(path.read_text(), path.relative_to(ROOT))


def check_manifest() -> list[str]:
    manifest = tomllib.loads((CRATE / "Cargo.toml").read_text())
    errors = []
    if manifest["package"].get("build") is not False:
        errors.append("engine-core/Cargo.toml: build scripts must be disabled")
    if set(manifest) != {"package", "dependencies", "lints"}:
        errors.append("engine-core/Cargo.toml: unexpected manifest section")
    if manifest.get("dependencies") != DEPENDENCIES:
        errors.append("engine-core/Cargo.toml: dependency outside audited pure set")
    if manifest.get("lints") != {"workspace": True}:
        errors.append("engine-core/Cargo.toml: requires workspace lints")
    return errors


def main() -> int:
    errors = check_manifest()
    source_paths = sorted((CRATE / "src").rglob("*"))
    if not (CRATE / "src" / "lib.rs").is_file():
        errors.append("engine-core: missing src/lib.rs")
    for path in source_paths:
        if path.is_symlink():
            errors.append(f"{path.relative_to(ROOT)}: source symlinks are forbidden")
        elif path.is_file() and path.suffix == ".rs":
            errors.extend(check_source(path))
    if errors:
        for error in errors:
            print(f"P12: {error}", file=sys.stderr)
        return 1
    print("P12 passed: engine-core source and dependency boundaries")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
