"""Pressure's isolated backend: validate a record envelope with no host access.

The host owns the memory repo (writes are git commits under the owner's home), so the
backend never touches it. It checks the typed record shape in the scrubbed environment and
returns the normalized record, or a typed refusal.
"""

from __future__ import annotations

import json
import sys

__all__ = ["dispatch", "main"]

_MAX_WIRE = 32 * 1024
_KINDS = frozenset({"mistake", "learning", "desire", "papercut", "decision"})
_SCOPES = frozenset({"project", "user"})
_TITLE_MAX = 200


class Refusal(ValueError):
    def __init__(self, code: str, stage: str, cause: str):
        super().__init__(code)
        self.error = {"code": code, "stage": stage, "cause": cause}


def _record(args: object) -> dict:
    if not isinstance(args, dict) or not {"kind", "title", "body", "scope"} <= args.keys():
        raise Refusal("pressure_record_invalid", "validate", "missing_fields")
    if not args.keys() <= {"kind", "title", "body", "scope", "tags", "supersedes"}:
        raise Refusal("pressure_record_invalid", "validate", "unknown_field")
    kind, title, body, scope = args["kind"], args["title"], args["body"], args["scope"]
    if kind not in _KINDS:
        raise Refusal("pressure_record_invalid", "validate", "kind")
    if scope not in _SCOPES:
        raise Refusal("pressure_record_invalid", "validate", "scope")
    if not isinstance(title, str) or not title.strip() or "\n" in title or len(title) > _TITLE_MAX:
        raise Refusal("pressure_record_invalid", "validate", "title")
    if not isinstance(body, str):
        raise Refusal("pressure_record_invalid", "validate", "body")
    supersedes = args.get("supersedes")
    if supersedes is not None and kind != "decision":
        raise Refusal("pressure_record_invalid", "validate", "supersedes_requires_decision")
    return {"kind": kind, "title": title.strip(), "body": body, "scope": scope,
            "tags": list(args.get("tags", [])), "supersedes": supersedes}


def dispatch(request: object) -> dict:
    if (
        not isinstance(request, dict)
        or request.get("version") != 1
        or request.get("pack") != "pressure"
        or not isinstance(request.get("verb"), str)
    ):
        raise Refusal("backend_request_invalid", "decode", "invalid_backend_envelope")
    if request["verb"] != "validate":
        raise Refusal("backend_request_invalid", "admission", "unknown_verb")
    return {"result": _record(request.get("arguments"))}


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
