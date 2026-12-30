"""One retained passage or result per file. Content identity grants no access."""

from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any, Literal

from .limits_python import LIMITS as PY_LIMITS

__all__ = ["decode_pack", "encode_pack", "result_pack"]

_MAX_BYTES = PY_LIMITS.question_exchange_bytes
_ENVELOPE = {"version", "id", "project_id", "kind", "question", "open_check", "item"}
_PASSAGE = {
    "revision",
    "work_sha256",
    "edition_sha256",
    "paragraph_sha256",
    "para_index",
    "quote",
    "start_byte",
    "end_byte",
    "title",
    "author",
}
_RESULT = {"revision", "run_id", "attempt_id", "author", "value", "unit", "measurement_id"}
_IDENTIFIER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:-]{0,127}")
_VALUE = re.compile(r"-?(0|[1-9][0-9]*)(\.[0-9]+)?([eE][+-]?[0-9]{1,3})?")
_CONTROLS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_Pack = dict[str, Any]


def result_pack(
    project_id: str,
    question: str,
    open_check: str,
    *,
    revision: str,
    run_id: str,
    attempt_id: str,
    author: str,
    value: str,
    unit: str,
) -> _Pack:
    """Construct a preview from a single measured scalar and its recorded provenance."""
    identity = [project_id, run_id, attempt_id, revision]
    for part in identity:
        _identifier(part)
    item = {
        "revision": revision,
        "run_id": run_id,
        "attempt_id": attempt_id,
        "author": author,
        "value": value,
        "unit": unit,
        "measurement_id": _digest(identity),
    }
    body = {
        "version": 1,
        "kind": "result",
        "project_id": project_id,
        "question": question,
        "open_check": open_check,
        "item": item,
    }
    _validate(body)
    pack = {**body, "id": _digest(body)}
    encode_pack(pack)
    return pack


def encode_pack(pack: _Pack) -> str:
    """Serialize exactly the reviewed copy, without adding a newline."""
    _check(type(pack) is dict and pack.keys() == _ENVELOPE, "fields")
    body = pack.copy()
    identifier = body.pop("id")
    _validate(body)
    _check(identifier == _digest(body), "identity")
    encoded = _canonical(pack)
    _check(len(encoded.encode()) <= _MAX_BYTES, "size")
    return encoded


def decode_pack(text: str | bytes, project_id: str, kind: Literal["passage", "result"]) -> _Pack:
    """Require external destination and direction, even for previously reviewed bytes."""
    _check(isinstance(text, (str, bytes)) and len(text) <= _MAX_BYTES, "input")
    if isinstance(text, bytes):
        text = text.decode("utf-8")
    _check(len(text.encode()) <= _MAX_BYTES, "size")
    try:
        pack = json.loads(text)
    except (ValueError, RecursionError) as error:
        raise ValueError("Invalid question copy JSON") from error
    # Reject duplicate keys, alternate number spellings and any unreviewed extra bytes.
    _check(encode_pack(pack) == text, "encoding")
    _check(pack["project_id"] == project_id and pack["kind"] == kind, "destination")
    return pack


def _validate(body: _Pack) -> None:
    _check(type(body["version"]) is int and body["version"] == 1, "version")
    _identifier(body["project_id"])
    _text(body["question"], 4096)
    _text(body["open_check"], 4096, optional=True)
    item = body["item"]
    _check(type(item) is dict, "item")
    if body["kind"] == "passage":
        _check(item.keys() == _PASSAGE, "passage fields")
        _text(item["title"], 1024)
        _text(item["quote"], 32768)
        for key in ("work_sha256", "edition_sha256", "paragraph_sha256"):
            value = item[key]
            _check(isinstance(value, str) and bool(re.fullmatch("[a-f0-9]{64}", value)), "source digest")
        for key in ("revision", "para_index", "start_byte", "end_byte"):
            number = item[key]
            _check(type(number) is int and 0 <= number < 2**53, "position")
        _check(item["revision"] > 0, "revision")
        _check(item["para_index"] > 0 and item["end_byte"] <= 131072, "paragraph position")
        _check(item["end_byte"] - item["start_byte"] == len(item["quote"].encode()), "quote range")
    else:
        _check(body["kind"] == "result" and item.keys() == _RESULT, "result fields")
        identity = [body["project_id"], item["run_id"], item["attempt_id"], item["revision"]]
        for part in identity:
            _identifier(part)
        _text(item["unit"], 64)
        _text(item["value"], 64)
        _check(bool(_VALUE.fullmatch(item["value"])) and math.isfinite(float(item["value"])), "value")
        _check(item["measurement_id"] == _digest(identity), "measurement")
    _text(item["author"], 512, optional=True)


def _check(valid: bool, reason: str) -> None:
    if not valid:
        raise ValueError(f"Invalid question copy {reason}")


def _identifier(value: str) -> None:
    _check(isinstance(value, str) and bool(_IDENTIFIER.fullmatch(value)), "identifier")


def _text(value: str, limit: int, *, optional: bool = False) -> None:
    _check(isinstance(value, str) and len(value.encode()) <= limit, "text size")
    _check(not _CONTROLS.search(value), "text")
    _check((optional and value == "") or bool(value.replace("\ufeff", "").strip()), "empty text")


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _digest(value: object) -> str:
    return hashlib.sha256(_canonical(value).encode()).hexdigest()
