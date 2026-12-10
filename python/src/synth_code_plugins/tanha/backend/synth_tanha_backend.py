"""Tanha's isolated backend: validate a proposal envelope with no host access.

The host owns the memory repo and the approval path; the backend never touches either.
It checks the proposal shape in the scrubbed environment and returns it normalized, or a
typed refusal.
"""

from __future__ import annotations

import json
import re
import sys

__all__ = ["dispatch", "main"]

_MAX_WIRE = 32 * 1024
_FAMILIES = frozenset({"standard", "contract", "taste"})
_SCOPES = frozenset({"project", "user"})
_ID = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,127}$")
_TITLE_MAX = 200


class Refusal(ValueError):
    def __init__(self, code: str, stage: str, cause: str):
        super().__init__(code)
        self.error = {"code": code, "stage": stage, "cause": cause}


def _proposal(args: object) -> dict:
    required = {"family", "id", "title", "body", "scope"}
    if not isinstance(args, dict) or not required <= args.keys():
        raise Refusal("tanha_entry_invalid", "validate", "missing_fields")
    if not args.keys() <= required | {"supersedes"}:
        raise Refusal("tanha_entry_invalid", "validate", "unknown_field")
    if args["family"] not in _FAMILIES:
        raise Refusal("tanha_entry_invalid", "validate", "family")
    if args["scope"] not in _SCOPES:
        raise Refusal("tanha_entry_invalid", "validate", "scope")
    for key in ("id", "supersedes"):
        value = args.get(key)
        if (key == "id" or value is not None) and (
                not isinstance(value, str) or not _ID.match(value) or ".." in value):
            raise Refusal("tanha_entry_invalid", "validate", key)
    title, body = args["title"], args["body"]
    if not isinstance(title, str) or not title.strip() or "\n" in title or len(title) > _TITLE_MAX:
        raise Refusal("tanha_entry_invalid", "validate", "title")
    if not isinstance(body, str):
        raise Refusal("tanha_entry_invalid", "validate", "body")
    return {**{key: args[key] for key in required}, "title": title.strip(),
            "supersedes": args.get("supersedes")}


def dispatch(request: object) -> dict:
    if (
        not isinstance(request, dict)
        or request.get("version") != 1
        or request.get("pack") != "tanha"
        or not isinstance(request.get("verb"), str)
    ):
        raise Refusal("backend_request_invalid", "decode", "invalid_backend_envelope")
    if request["verb"] != "validate":
        raise Refusal("backend_request_invalid", "admission", "unknown_verb")
    return {"result": _proposal(request.get("arguments"))}


def main() -> None:
    try:
        raw = sys.stdin.buffer.read(_MAX_WIRE + 1)
        if len(raw) > _MAX_WIRE:
            raise Refusal("backend_request_invalid", "decode", "request_too_large")
        try:
            request = json.loads(raw)
        except ValueError as error:
            raise Refusal("backend_request_invalid", "decode", "invalid_json") from error
        result = {"version": 1, **dispatch(request)}
    except Refusal as refusal:
        result = {"version": 1, "error": refusal.error}
    json.dump(result, sys.stdout, sort_keys=True, separators=(",", ":"))
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
