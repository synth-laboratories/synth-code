"""Strict bounded record helpers shared by bundled pack schemas."""

from __future__ import annotations

from .contracts import JsonObject


def record(required: tuple[str, ...] = (), **properties: JsonObject) -> JsonObject:
    return {
        "type": "object",
        "properties": properties,
        **({"required": list(required)} if required else {}),
        "additionalProperties": False,
    }


def text(limit: int = 256) -> JsonObject:
    return {"type": "string", "maxLength": limit}


def sequence(items: JsonObject, maximum: int = 32) -> JsonObject:
    return {"type": "array", "maxItems": maximum, "items": items}


COUNT: JsonObject = {"type": ["integer", "null"]}
NUMBER: JsonObject = {"type": ["number", "null"]}
