"""The arguments of every operation, and the one check of them.

The CLI and MCP both call `Workspace.call`, which calls `require_arguments`. Neither has a
second reading of these names.
"""

from __future__ import annotations

TRIAL = (
    "id model cases orchestrator? provider? effort? candidate? dataset? evaluator? seed? "
    "budget_usd? stand_in? token_limit?"
)
FIELDS = {
    "research": {"list": "", "enable": "plugin", "disable": "plugin"},
    "forge": {
        "list": "",
        "graph": "",
        "lineage": "id",
        "create": "kind title id? body? author? links? path?",
        "revise": "id revision title? body? author? links? path?",
        "open": "id revision?",
        "history": "id",
    },
    "index": {
        "list": "",
        "refresh": "",
        "add": "path",
        "remove": "path",
        "reader": "provider? model? effort? off?",
        "search": "query source?",
        "ask": "query source?",
        "open": "ref sha offset?",
    },
    "rhodes": {
        "list": "",
        "orchestra_inspect": "journal descriptor?",
        "orchestra_replay": "journal descriptor?",
        "replay": "id",
        "preflight": TRIAL,
        "submit": TRIAL,
        "compare": "id baseline",
        "status": "id",
        "trace": "id",
        "export": "id",
        "reconcile": "id",
        "cancel": "id",
        "stream": "after?",
    },
}
EVENTS = "after?"
STRING = {"type": "string"}
SPECIAL = {
    "query": {
        "type": "string",
        "description": "A question or search words, at most 1024 characters.",
    },
    "ref": {
        "type": "string",
        "description": "The `ref` of a hit, such as file:notes/rl.md. Copy it unchanged.",
    },
    "sha": {
        "type": "string",
        "description": "The `sha` of the same hit. It names the exact version you found.",
    },
    "orchestrator": {"const": "orchestra"},
    "source": {
        "enum": ["file", "forge", "rhodes"],
        "description": "Search only files, Forge records or Rhodes traces. Leave out for all.",
    },
    "provider": {"enum": ["synth", "codex"]},
    "effort": {"enum": ["minimal", "low", "medium", "high", "xhigh"]},
    "off": {"const": True},
    "evaluator": {"const": "exact"},
    "seed": {"const": 0},
    "budget_usd": {"const": 0},
    "stand_in": {"const": True},
    "token_limit": {
        "type": "integer",
        "minimum": 1,
        "description": "Start no further case once the answers have used this many tokens.",
    },
    "links": {
        "type": "array",
        "items": {
            "type": "object",
            "required": ["relation", "id", "revision"],
            "properties": {
                "id": STRING,
                "revision": {"type": "integer"},
                "relation": {
                    "enum": [
                        "supports",
                        "contradicts",
                        "derived_from",
                        "tests",
                        "reports",
                    ]
                },
            },
        },
    },
    "cases": {
        "type": "array",
        "minItems": 1,
        "maxItems": 100,
        "items": {
            "type": "object",
            "properties": {"prompt": STRING, "expected": STRING, "prediction": STRING},
            "required": ["prompt", "expected"],
        },
    },
    **{key: {"type": "integer", "minimum": 0} for key in ("after", "revision")},
    "offset": {
        "type": "integer",
        "minimum": 0,
        "description": "The character to start at. Use the `offset` of the hit; 0 if left out.",
    },
}


class InvalidArguments(ValueError):
    """Names or types an operation does not take. `usage` says what it takes, not what was sent."""

    def __init__(self, usage):
        super().__init__("invalid_arguments")
        self.usage = usage


def schema(plugin, op):
    fields = (EVENTS if op == "events" else FIELDS[plugin][op]).split()
    names = [f.rstrip("?") for f in fields]
    props = {n: SPECIAL.get(n, STRING) for n in names}
    if "kind" in props:
        from forge_lite import KINDS

        props["kind"] = {"enum": sorted(KINDS)}
    return {
        "type": "object",
        "properties": props,
        "required": [f for f in fields if not f.endswith("?")],
        "additionalProperties": False,
    }


def require_arguments(plugin, op, arguments):
    """Refuse arguments whose names or simple types this operation does not take."""
    contract = schema(plugin, op)
    properties = contract["properties"]
    kinds = {"string": str, "integer": int}
    if set(contract["required"]) <= set(arguments) <= set(properties) and all(
        type(value) is kinds[properties[name]["type"]]
        for name, value in arguments.items()
        if properties[name].get("type") in kinds
    ):
        return
    fields = [
        f"{field} ({'required' if field in contract['required'] else 'optional'})"
        for field in properties
    ]
    takes = ", ".join(fields) or "no arguments"
    raise InvalidArguments(f"{plugin} {op} takes {takes}. Check their names and types.")
