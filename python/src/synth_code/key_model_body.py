"""A question to a model may not send the company's own servers out to the web (SUB-1526).

Such a search runs at the company, so no block on this computer sees it. The body has to be JSON that reads in one
way. Only tools that the asking program runs itself are let through: a kind of tool that is not known here is refused.
The service gets the JSON that was checked, written anew.
"""

from __future__ import annotations

import json
import re
from codecs import getincrementaldecoder
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Final

from .egress_http import CHUNK
from .key_refusal import KeyFault, KeyRefused
from .limits import LIMITS
from .plain_file import decode

__all__ = ("Question", "checked")

_OWN_TOOLS: Final = frozenset({"function", "custom", "local_shell", "apply_patch"})
# Anthropic dates these; the program runs them, not the company.
_OWN_DATED: Final = ("bash_", "text_editor_", "computer_", "memory_")
# Each asks the company to search, to reach another server, or to run a stored request that may do so.
_CLOSED_FIELDS: Final = ("web_search_options", "plugins", "mcp_servers", "container", "prompt", "preset", "search_parameters")
# With these the company keeps a question or an answer longer, or goes on with one that it kept.
_KEPT_FIELDS: Final = ("previous_response_id", "conversation", "background", "prompt_cache_retention")
# About the computer and the session of the agent. No answer needs it.
_ABOUT_THE_AGENT: Final = "client_metadata"
_MODEL_FIELDS: Final = ("model", "models", "fallbacks")
_SEARCHING: Final = re.compile("search|:online|sonar|@preset", re.IGNORECASE)
_FETCHED: Final = ("image_url", "file_url", "video_url", "audio_url")


_NAME: Final = re.compile(r"[A-Za-z0-9._:/@-]{1,200}")
# A string as one, also one without its end, so that each character is looked at once.
_PART: Final = re.compile(r'"[^"\\]*+(?:\\.[^"\\]*+)*+"?+|[\[{,]', re.DOTALL)
_PAST_ASCII: Final = re.compile(r"[^\x00-\x7f]+")
# One character makes its whole string this wide in Python's memory: 4 bytes each past U+FFFF, 2 past U+00FF.
_WIDEST: Final = re.compile(r"\\u[dD][89abAB]")
_WIDER: Final = re.compile(r"\\u(?!00)")


@dataclass(frozen=True, slots=True)
class Question:
    """MODELS are all that may answer it: the one asked and those in its place."""

    body: bytes
    models: tuple[str, ...]


def checked(body: bytearray, *, keeps_nothing: bool = False) -> Question:
    """BODY is empty afterwards: only one form of the question is in memory at a time. With KEEPS_NOTHING the company is
    asked to store neither question nor answer. Raises KeyRefused."""
    try:
        text = _ascii(body)
        _bound(text)
        asked = decode(text)
        del text
    except ValueError:
        raise KeyRefused(KeyFault.BODY_UNREADABLE) from None
    if keeps_nothing:
        # Chat-completions clients such as Mirror 0.1.4 omit `store`; inject `store: false` explicitly so the company
        # is still asked to keep nothing, while refusing any explicit non-false value or Responses-API omission.
        if "store" not in asked and isinstance(asked.get("messages"), list) and "input" not in asked:
            asked["store"] = False
        if asked.get("store") is not False or any(asked.get(name) for name in _KEPT_FIELDS):
            raise KeyRefused(KeyFault.ACTION_NOT_ALLOWED, detail="the company would keep the question")
        asked.pop(_ABOUT_THE_AGENT, None)
    if (field := next((name for name in _CLOSED_FIELDS if asked.get(name)), None)) is not None:
        raise KeyRefused(KeyFault.VENDOR_SEARCH, detail=field)
    try:
        for name in _MODEL_FIELDS:
            if any(map(_SEARCHING.search, json.JSONEncoder().iterencode(asked.get(name)))):
                raise KeyRefused(KeyFault.VENDOR_SEARCH, detail=name)
        if not all(map(_is_own, _tools(asked))):
            raise KeyRefused(KeyFault.VENDOR_SEARCH, detail="tools")
        if any(map(_is_fetched, _objects(asked))):
            raise KeyRefused(KeyFault.VENDOR_SEARCH, detail="an address to open")
        models = _models(asked)
        text = json.dumps(asked, allow_nan=False)
        asked.clear()
        return Question(text.encode("ascii"), models)
    except (RecursionError, ValueError):
        raise KeyRefused(KeyFault.BODY_UNREADABLE) from None


def _ascii(body: bytearray) -> str:
    """The same JSON with `\\u` for all past ASCII, as it is sent on: one such character would else widen all of the text."""
    if not body.isascii():
        plain, reader = bytearray(), getincrementaldecoder("utf-8")()
        for start in range(0, len(body), CHUNK):
            piece = reader.decode(body[start:start + CHUNK], final=start + CHUNK >= len(body))
            plain += _PAST_ASCII.sub(lambda found: json.dumps(found[0])[1:-1], piece).encode("ascii")
            if len(plain) > LIMITS.key_request_bytes_max:
                raise KeyRefused(KeyFault.BODY_TOO_LARGE, detail="written in ASCII")
        body.clear()
        body = plain
    text = body.decode("ascii")
    body.clear()
    return text


def _bound(text: str) -> None:
    """Refuse what would take far more memory than its length, before any of it is read as JSON."""
    wide, size = "\\u" in text, 0
    for count, part in enumerate(_PART.finditer(text), 1):
        if count > LIMITS.key_request_parts_max:
            raise KeyRefused(KeyFault.BODY_TOO_COMPLEX)
        if wide:
            start, end = part.span()
            size += (end - start) * (4 if _WIDEST.search(text, start, end) else 2 if _WIDER.search(text, start, end) else 1)
            if size > LIMITS.key_request_bytes_max:
                raise KeyRefused(KeyFault.BODY_TOO_LARGE, detail="with its wide characters")


def _models(asked: dict) -> tuple[str, ...]:
    """Each model that the question names. One without a model would get whichever the company picks."""
    named = [asked.get("model")]
    for field in ("models", "fallbacks"):
        if not isinstance(others := asked.get(field) or [], list):
            raise KeyRefused(KeyFault.BODY_UNREADABLE, detail=field)
        named += [other.get("model") if isinstance(other, dict) else other for other in others]
    if not all(isinstance(name, str) and _NAME.fullmatch(name) for name in named):
        raise KeyRefused(KeyFault.BODY_UNREADABLE, detail="name the model")
    return tuple(dict.fromkeys(named))


def _tools(asked: dict) -> Iterator[object]:
    """Those of the question, and every list of tools inside it: a message can bring some along."""
    if not isinstance(asked.get("tools") or [], list):
        yield asked["tools"]
    for part in _objects(asked):
        if isinstance(tools := part.get("tools"), list):
            yield from tools


def _is_own(tool: object) -> bool:
    if not isinstance(tool, dict):
        return False
    kind = tool.get("type")
    if kind == "namespace":  # A name for a group. `_tools` finds each tool in it.
        return isinstance(tool.get("tools"), list)
    if kind is None:  # Anthropic's plain form: a name and the shape of its input.
        return "input_schema" in tool
    return isinstance(kind, str) and (kind in _OWN_TOOLS or kind.startswith(_OWN_DATED))


def _objects(value: object) -> Iterator[dict]:
    if isinstance(value, dict):
        yield value
        for each in value.values():
            yield from _objects(each)
    elif isinstance(value, list):
        for each in value:
            yield from _objects(each)


def _is_fetched(part: dict) -> bool:
    """`{"image_url": "https://…"}`, `{"image_url": {"url": "https://…"}}` or `{"type": "url", "url": …}`."""
    if part.get("type") == "url":
        return True
    for name in _FETCHED:
        place = part.get(name)
        place = place.get("url") if isinstance(place, dict) else place
        if isinstance(place, str) and not place.lower().startswith("data:"):
            return True
    data = part.get("file_data")  # Base64, but some companies open an address here too.
    return isinstance(data, str) and "://" in data
