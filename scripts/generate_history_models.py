#!/usr/bin/env python3
"""Generate Python history models from the daemon's exported JSON Schema."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

__all__ = ["generate", "main"]


def annotation(schema: dict | bool) -> str:
    if schema is True:
        return "Any"
    if schema is False:
        return "Never"
    if "$ref" in schema:
        return schema["$ref"].rsplit("/", 1)[1]
    if "enum" in schema:
        return "Literal[" + ", ".join(map(repr, schema["enum"])) + "]"
    for union in ("oneOf", "anyOf"):
        if union in schema:
            return " | ".join(annotation(member) for member in schema[union])
    if "allOf" in schema:
        (definition,) = schema["allOf"]
        return annotation(definition)
    kind = schema.get("type")
    if isinstance(kind, list):
        return " | ".join(annotation(schema | {"type": member}) for member in kind)
    if kind == "array":
        return f"list[{annotation(schema['items'])}]"
    if kind == "object":
        fields = schema.get("additionalProperties")
        return f"dict[str, {annotation(fields) if isinstance(fields, dict) else 'Any'}]"
    return {
        "boolean": "bool",
        "integer": "int",
        "number": "float",
        "string": "str",
        "null": "None",
        None: "Any",
    }[kind]


def model(name: str, schema: dict) -> list[str]:
    alternatives = schema.get("oneOf")
    if alternatives is not None:
        variants = [f"{name}{index}" for index in range(1, len(alternatives) + 1)]
        lines = []
        common = schema.get("properties", {})
        for variant, definition in zip(variants, alternatives, strict=True):
            lines.extend(
                model(
                    variant,
                    definition
                    | {
                        "properties": common | definition.get("properties", {}),
                        "required": schema.get("required", []) + definition.get("required", []),
                    },
                )
            )
        return [*lines, f"{name} = {' | '.join(variants)}", ""]
    if "properties" not in schema:
        return [f"{name} = {annotation(schema)}", ""]
    properties = schema["properties"]
    required = set(schema.get("required", ()))
    lines = [f"class {name}(TypedDict):"]
    for key, value in properties.items():
        hint = annotation(value)
        if key not in required:
            hint = f"NotRequired[{hint}]"
        lines.append(f"    {key}: {hint}")
    return [*lines, ""]


def generate(raw: bytes) -> str:
    schema = json.loads(raw)
    root = schema["title"]
    definitions = schema["definitions"] | {root: schema}
    models = [line for name, definition in definitions.items() for line in model(name, definition)]
    imports = ["Any", "Literal", "NotRequired", "TypedDict"]
    if any("Never" in line for line in models):
        imports.insert(2, "Never")
    lines = [
        '"""Generated from schema/history-v2.json. Do not edit."""',
        "",
        "from __future__ import annotations",
        "",
        "from typing import " + ", ".join(imports),
        "",
        f"SCHEMA_SHA256 = {hashlib.sha256(raw).hexdigest()!r}",
        f"__all__ = {sorted(definitions)!r}",
        "",
    ]
    return "\n".join(lines + models)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("schema", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--check", action="store_true")
    arguments = parser.parse_args()
    generated = generate(arguments.schema.read_bytes())
    if arguments.check:
        if arguments.output.read_text(encoding="utf-8") != generated:
            parser.exit(1, f"Generated history models drifted: {arguments.output}\n")
    else:
        arguments.output.write_text(generated, encoding="utf-8")


if __name__ == "__main__":
    main()
