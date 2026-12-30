"""Local JSON Schema validation and immutable boundary payload copies."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping

from .contracts import ContractError, JsonObject, JsonValue, Refusal, RefusalCode

_DRAFT = "https://json-schema.org/draft/2020-12/schema"
_JSON_MAX_DEPTH = 24
_JSON_MAX_NODES = 4096
# Typed operator evidence adds receipt identity and matched limits to its dashboard.
_SCHEMA_MAX_NODES = 384
_SCHEMA_MAX_BYTES = 32768
_SCHEMA_MAX_COUNT = 64
_UNBOUNDED_SCHEMA_KEYWORDS = frozenset(
    {
        "$ref",
        "$dynamicRef",
        "pattern",
        "patternProperties",
        "uniqueItems",
        "contains",
        "unevaluatedItems",
        "unevaluatedProperties",
    }
)
_SCHEMA_MAPPINGS = frozenset({"properties", "dependentSchemas", "$defs"})
_SCHEMA_ARRAYS = frozenset({"allOf", "anyOf", "oneOf", "prefixItems"})
_SCHEMA_CHILDREN = frozenset(
    {
        "additionalProperties",
        "items",
        "propertyNames",
        "not",
        "if",
        "then",
        "else",
    }
)


class _JsonByteBudget(ValueError):
    def __init__(self, lower_bound: int) -> None:
        self.lower_bound = lower_bound


def _check_json(value: object, *, max_chars: int, max_nodes: int) -> None:
    nodes = 0
    text_chars = 0

    def check(node: object, depth: int) -> None:
        nonlocal nodes, text_chars
        nodes += 1
        if depth > _JSON_MAX_DEPTH or nodes > max_nodes:
            raise ValueError(f"JSON exceeds depth {_JSON_MAX_DEPTH} or {max_nodes} nodes")
        if type(node) is str:
            text_chars += len(node)
            if text_chars > max_chars:
                raise _JsonByteBudget(text_chars)
            return
        if node is None or type(node) is bool:
            return
        if type(node) is int and node.bit_length() <= 4096:
            return
        if type(node) is float and math.isfinite(node):
            return
        if type(node) is list:
            for item in node:
                check(item, depth + 1)
            return
        if type(node) is dict:
            for key, item in node.items():
                if type(key) is not str:
                    raise ValueError("JSON object keys must be strings")
                check(key, depth + 1)
                check(item, depth + 1)
            return
        raise ValueError(f"invalid or oversized JSON value of type {type(node).__name__}")

    check(value, 0)


def _check_schema_vocabulary(schema: JsonValue) -> None:
    if not isinstance(schema, dict):
        return  # The meta-schema checks validity of child shape and boolean schemas.
    blocked = _UNBOUNDED_SCHEMA_KEYWORDS.intersection(schema)
    if blocked:
        raise ValueError(f"fixture schema uses unsupported keywords {sorted(blocked)}")
    if "$schema" in schema and schema["$schema"] != _DRAFT:
        raise ValueError(f"expected JSON Schema dialect {_DRAFT}")
    for key, child in schema.items():
        if key in _SCHEMA_MAPPINGS and isinstance(child, dict):
            for nested in child.values():
                _check_schema_vocabulary(nested)
        elif key in _SCHEMA_ARRAYS and isinstance(child, list):
            for nested in child:
                _check_schema_vocabulary(nested)
        elif key in _SCHEMA_CHILDREN:
            _check_schema_vocabulary(child)


def encode_object(
    value: object,
    *,
    plugin: str,
    subject: str,
    max_bytes: int,
) -> bytes:
    try:
        if type(value) is not dict:
            raise ValueError("expected a JSON object")
        _check_json(value, max_chars=max_bytes, max_nodes=_JSON_MAX_NODES)
        encoded = json.dumps(
            value, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode("utf-8")
    except _JsonByteBudget as error:
        raise ContractError(
            Refusal(
                RefusalCode.PAYLOAD_TOO_LARGE,
                plugin,
                subject,
                "JSON text already exceeds its byte budget",
                expected=max_bytes,
                actual=error.lower_bound,
            )
        ) from error
    except (ValueError, TypeError, RuntimeError) as error:
        raise ContractError(
            Refusal(RefusalCode.PAYLOAD_INVALID, plugin, subject, str(error))
        ) from error
    if len(encoded) > max_bytes:
        raise ContractError(
            Refusal(
                RefusalCode.PAYLOAD_TOO_LARGE,
                plugin,
                subject,
                "JSON payload exceeds its byte budget",
                expected=max_bytes,
                actual=len(encoded),
            )
        )
    return encoded


class SchemaCatalog:
    def __init__(self, plugin: str, schemas: Mapping[str, JsonObject]) -> None:
        from jsonschema import Draft202012Validator, SchemaError

        self._plugin = plugin
        self._validators: dict[str, Draft202012Validator] = {}
        if len(schemas) > _SCHEMA_MAX_COUNT:
            raise ContractError(
                Refusal(
                    RefusalCode.SCHEMA_INVALID,
                    plugin,
                    "schemas",
                    "too many fixture schemas",
                    expected=_SCHEMA_MAX_COUNT,
                    actual=len(schemas),
                )
            )
        for schema_ref, schema in schemas.items():
            try:
                _check_json(schema, max_chars=_SCHEMA_MAX_BYTES, max_nodes=_SCHEMA_MAX_NODES)
                if type(schema) is not dict:
                    raise ValueError("expected a JSON Schema object")
                _check_schema_vocabulary(schema)
                frozen_copy = json.loads(json.dumps(schema, allow_nan=False))
                Draft202012Validator.check_schema(frozen_copy)
            except (SchemaError, ValueError) as error:
                detail = error.message if isinstance(error, SchemaError) else str(error)
                if isinstance(error, _JsonByteBudget):
                    detail = f"schema exceeds the {_SCHEMA_MAX_BYTES} byte text budget"
                raise ContractError(
                    Refusal(RefusalCode.SCHEMA_INVALID, plugin, schema_ref, detail)
                ) from error
            self._validators[schema_ref] = Draft202012Validator(frozen_copy)

    def require(self, schema_ref: str, subject: str) -> None:
        if schema_ref not in self._validators:
            raise ContractError(
                Refusal(
                    RefusalCode.SCHEMA_INVALID,
                    self._plugin,
                    subject,
                    "unknown schema reference",
                    actual=schema_ref,
                )
            )

    def encode(self, schema_ref: str, subject: str, value: object, max_bytes: int) -> bytes:
        from jsonschema import ValidationError

        self.require(schema_ref, subject)
        encoded = encode_object(value, plugin=self._plugin, subject=subject, max_bytes=max_bytes)
        try:
            self._validators[schema_ref].validate(json.loads(encoded))
        except ValidationError as error:
            path = ".".join(str(part) for part in error.absolute_path)
            rule = error.validator
            raise ContractError(
                Refusal(
                    RefusalCode.PAYLOAD_INVALID,
                    self._plugin,
                    subject,
                    f"payload violates {rule} at {path or '<root>'}",
                    expected=schema_ref,
                )
            ) from error
        return encoded
