#!/usr/bin/env python3
"""Require typed lifecycle bindings in native SQLite queries and mutations."""

from __future__ import annotations

import re
import sys
from pathlib import Path

if sys.flags.isolated and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from rust_test_scope import scope_of

ROOT = Path(__file__).resolve().parents[1]
PHASE_COLUMNS = {"phase", "state", "status", "steer_phase"}
# SQLite allows INSERT without a column list. These are the lifecycle columns
# in those tables' on-disk layouts, including historical layouts.
POSITIONAL_COLUMNS = {
    "advice": {"state": 5},
    "effects": {"phase": 5},
    "endings": {"phase": 2},
    "jobs": {"phase": 5},
    "machines": {"state": 3},
    "module_jobs": {"state": 5},
    "nodes": {"state": 6},
    "provider_approvals": {"phase": 6},
    "rex_effects": {"phase": 7},
    "run_state": {"phase": 1},
    "steering": {"phase": 5},
}
SQL_TOKEN = re.compile(
    r"(?P<comment>--[^\n]*|/\*.*?\*/)"
    r"|(?P<literal>'(?:[^']|'')*')"
    r'|(?P<quoted>"(?:[^"]|"")*"|`[^`]*`|\[[^\]]*\])'
    r"|(?P<parameter>\?\d*|[:@$][a-z_]\w*)"
    r"|(?:!=|<>|<=|>=|==|[a-z_]\w*|[^\s])",
    re.IGNORECASE | re.DOTALL,
)
SQL_START = {
    "create", "delete", "insert", "pragma", "replace", "select", "update", "with",
}
COMPARE = {"=", "==", "!=", "<>", "<", ">", "<=", ">=", "is", "in", "like", "glob"}
def groups(tokens, index):
    """Split the expressions in a parenthesized SQL list at top-level commas."""
    depth = 1
    start = index + 1
    for cursor in range(start, len(tokens)):
        value = tokens[cursor][0]
        if depth == 1 and value in {",", ")"}:
            yield tokens[start:cursor]
            if value == ")":
                return
            start = cursor + 1
        depth += (value == "(") - (value == ")")


def name(token):
    return token[0].strip('"`[]').lower()


def phase_literals(sql: str):
    tokens = [
        (match[0], match.lastgroup)
        for match in SQL_TOKEN.finditer(sql)
        if match.lastgroup != "comment"
    ]
    start = 0
    for end, token in enumerate(tokens):
        if token[0] == ";":
            yield from statement_literals(tokens[start:end])
            start = end + 1
    yield from statement_literals(tokens[start:])


def statement_literals(tokens):
    if not tokens or name(tokens[0]) not in SQL_START:
        return
    values = [name(token) for token in tokens]

    def literal(token):
        if token[1] == "literal":
            # SQLite cannot bind in DDL. Partial indexes format a typed phase
            # at schema installation.
            return not (
                values[0] == "create"
                and re.fullmatch(r"'\{[a-z_]\w*\}'", token[0])
            )
        return token[1] == "quoted" and token[0].startswith('"')

    def row_literals(row, target_columns):
        for column, position in target_columns.items():
            if position >= len(row):
                continue
            for token in row[position]:
                if literal(token):
                    yield column, token[0]

    for index, column in enumerate(values):
        if column not in PHASE_COLUMNS:
            continue
        start = index + 1
        if start < len(tokens) and values[start] == "not":
            start += 1
        if start + 1 < len(tokens) and values[start] in COMPARE | {"between"}:
            operator = values[start]
            start += 1
            if values[start] == "not":
                start += 1
            if start < len(tokens) and literal(tokens[start]):
                yield column, tokens[start][0]
            elif start < len(tokens) and values[start] == "(" and operator in {"in", "="}:
                for expression in groups(tokens, start):
                    if len(expression) == 1 and literal(expression[0]):
                        yield column, expression[0][0]
            if operator == "between" and start + 2 < len(tokens) and literal(tokens[start + 2]):
                yield column, tokens[start + 2][0]
        elif index >= 2 and values[index - 1] in COMPARE and literal(tokens[index - 2]):
            yield column, tokens[index - 2][0]

    for index, value in enumerate(values[:-2]):
        if value != "json_extract" or values[index + 1] != "(":
            continue
        arguments = list(groups(tokens, index + 1))
        if len(arguments) != 2 or len(arguments[1]) != 1:
            continue
        key = arguments[1][0][0].strip("'").split(".")[-1]
        end = index + 2 + len(arguments[0]) + 1 + len(arguments[1])
        if (
            key in PHASE_COLUMNS
            and end + 2 < len(tokens)
            and values[end + 1] in COMPARE
            and literal(tokens[end + 2])
        ):
            yield key, tokens[end + 2][0]

    for index, value in enumerate(values[:-2]):
        if value != "into":
            continue
        table, cursor = values[index + 1], index + 2
        columns = POSITIONAL_COLUMNS.get(table, {})
        if values[cursor] == "(":
            column_list = list(groups(tokens, cursor))
            columns = {
                name(item[0]): position
                for position, item in enumerate(column_list)
                if len(item) == 1 and name(item[0]) in PHASE_COLUMNS
            }
            cursor += 1 + sum(len(item) + 1 for item in column_list)

        if values[cursor : cursor + 1] == ["select"]:
            depth = 0
            for end in range(cursor + 1, len(tokens)):
                if values[end] == "from" and depth == 0:
                    break
                depth += (values[end] == "(") - (values[end] == ")")
            else:
                end = len(tokens)
            projection = [("(", None), *tokens[cursor + 1 : end], (")", None)]
            yield from row_literals(list(groups(projection, 0)), columns)
        if values[cursor : cursor + 2] == ["values", "("]:
            while values[cursor + 1 : cursor + 2] == ["("]:
                row = list(groups(tokens, cursor + 1))
                yield from row_literals(row, columns)
                cursor += 2 + sum(len(item) + 1 for item in row)
                if values[cursor : cursor + 1] != [","]:
                    break


def main() -> int:
    paths = sorted((ROOT / "src").rglob("*.rs"))
    if not paths or not (ROOT / "src" / "main.rs").is_file():
        raise RuntimeError("missing native source tree")
    for path in paths:
        if path.is_symlink():
            raise RuntimeError(f"native source symlink: {path.relative_to(ROOT)}")
    scope = scope_of(paths)
    errors = []
    for path, source in scope.sources.items():
        if scope.is_test_file(path):
            continue
        for line, statement in source.production_strings:
            for column, value in phase_literals(statement):
                errors.append(f"{path.relative_to(ROOT)}:{line}: {column} uses {value}; bind a typed lifecycle value")
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    print("Phase SQL passed: native lifecycle queries use typed bindings")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
