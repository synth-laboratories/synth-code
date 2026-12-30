"""One JSON Schema as nested Python calls, for documents that are checked thousands of rows at a time.

`jsonschema` walks the schema again for every value and tries each branch of a `oneOf` in turn. Opening a long
thread spent most of its time there. `compile_check` walks the schema once. It decides the same thing for the
keywords it knows and refuses to compile any other keyword, so no rule is ever left out.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Final

__all__ = ["Check", "UnsupportedSchema", "compile_check"]

Check = Callable[[object], bool]

# `format` is a note in draft 7: a validator without a format checker asserts nothing for it.
_NOTES: Final = frozenset({"$schema", "title", "description", "definitions", "default", "format"})
_KNOWN: Final = _NOTES | {
    "$ref", "type", "enum", "minimum", "required", "properties", "additionalProperties", "items", "oneOf", "anyOf",
}
_TYPES: Final[Mapping[str, Check]] = {
    "null": lambda value: value is None,
    "boolean": lambda value: isinstance(value, bool),
    "string": lambda value: isinstance(value, str),
    "object": lambda value: isinstance(value, dict),
    "array": lambda value: isinstance(value, list),
    "integer": lambda value: (isinstance(value, int) and not isinstance(value, bool))
    or (isinstance(value, float) and value.is_integer()),
    "number": lambda value: isinstance(value, int | float) and not isinstance(value, bool),
}


class UnsupportedSchema(ValueError):
    """The schema uses a rule that this module does not check."""


def compile_check(root: Mapping) -> Check:
    """Whether a document is valid under `root`, a draft 7 schema with local definitions."""
    return _Compiler(root).schema(root)


def _all(checks: list[Check]) -> Check:
    match checks:
        case []:
            return lambda value: True
        case [only]:
            return only
        case [first, second]:
            return lambda value: first(value) and second(value)
    return lambda value: all(check(value) for check in checks)


class _Compiler:
    def __init__(self, root: Mapping) -> None:
        self._definitions: Mapping = root.get("definitions", {})
        self._compiled: dict[str, Check] = {}

    def schema(self, schema: object) -> Check:
        if isinstance(schema, bool):
            return lambda value: schema
        if not isinstance(schema, Mapping) or (unknown := schema.keys() - _KNOWN):
            raise UnsupportedSchema(f"schema_rule_unsupported: {sorted(unknown) if isinstance(schema, Mapping) else schema!r}")
        if "$ref" in schema:
            # Draft 7 ignores the neighbours of a reference.
            return self._reference(schema["$ref"])
        checks: list[Check] = []
        if "type" in schema:
            checks.append(_types(schema["type"]))
        if "enum" in schema:
            checks.append(_enum(schema["enum"]))
        if "minimum" in schema:
            checks.append(_minimum(schema["minimum"]))
        if schema.keys() & {"required", "properties", "additionalProperties"}:
            checks.append(self._object(schema))
        if "items" in schema:
            checks.append(self._items(schema["items"]))
        if "anyOf" in schema:
            branches = [self.schema(branch) for branch in schema["anyOf"]]
            checks.append(lambda value: any(branch(value) for branch in branches))
        if "oneOf" in schema:
            checks.append(self._one_of(schema["oneOf"]))
        return _all(checks)

    def _reference(self, reference: str) -> Check:
        name = reference.removeprefix("#/definitions/")
        if name not in self._definitions:
            raise UnsupportedSchema(f"schema_reference_unsupported: {reference}")
        if name not in self._compiled:
            # A definition may hold itself, so its name resolves before its body is compiled.
            self._compiled[name] = lambda value: self._compiled[name](value)
            self._compiled[name] = self.schema(self._definitions[name])
        return self._compiled[name]

    def _object(self, schema: Mapping) -> Check:
        required = tuple(schema.get("required", ()))
        properties = {name: self.schema(rule) for name, rule in schema.get("properties", {}).items()}
        other = self.schema(schema.get("additionalProperties", True))

        def check(value: object) -> bool:
            if not isinstance(value, dict):
                return True
            for name in required:
                if name not in value:
                    return False
            for name, held in value.items():
                if not properties.get(name, other)(held):
                    return False
            return True

        return check

    def _items(self, rule: object) -> Check:
        if isinstance(rule, list):
            raise UnsupportedSchema("schema_rule_unsupported: items as a list")
        item = self.schema(rule)
        return lambda value: not isinstance(value, list) or all(map(item, value))

    def _one_of(self, branches: list[Mapping]) -> Check:
        checks = [self.schema(branch) for branch in branches]
        kinds = [_kinds(branch) for branch in branches]
        named = {kind: check for own, check in zip(kinds, checks, strict=True) for kind in own}
        if all(kinds) and len(named) == sum(map(len, kinds)):
            # Each branch needs a `kind` of its own, so no other branch can hold.
            def tagged(value: object) -> bool:
                kind = value.get("kind") if isinstance(value, dict) else None
                return isinstance(kind, str) and kind in named and named[kind](value)

            return tagged
        return lambda value: sum(check(value) for check in checks) == 1


def _kinds(branch: Mapping) -> tuple[str, ...]:
    """The kinds a branch is limited to, or none when it takes a value without a known kind."""
    if "$ref" in branch or branch.get("type") != "object" or "kind" not in branch.get("required", ()):
        return ()
    return tuple(branch.get("properties", {}).get("kind", {}).get("enum", ()))


def _types(names: str | list[str]) -> Check:
    checks = [_TYPES[name] for name in ([names] if isinstance(names, str) else names)]
    return checks[0] if len(checks) == 1 else lambda value: any(check(value) for check in checks)


def _enum(values: list[object]) -> Check:
    if not all(isinstance(value, str) for value in values):
        raise UnsupportedSchema(f"schema_rule_unsupported: enum {values!r}")
    words = frozenset(values)
    return lambda value: isinstance(value, str) and value in words


def _minimum(least: float) -> Check:
    return lambda value: not isinstance(value, int | float) or isinstance(value, bool) or value >= least
