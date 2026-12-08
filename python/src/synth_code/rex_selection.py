"""Bounded selection staging for the gated Rex research-memory action."""

import json
import os
import tempfile
from pathlib import Path
from time import time
from uuid import uuid4

from .limits import LIMITS
from .rex_lua import RexLuaRefused

# SYN-6297 keeps this action hidden until the SYN-6247 memory backend ships.
ENABLED = False
CONTENT_BYTES_MAX = LIMITS.rex_selection_content_bytes_max
REQUEST_BYTES_MAX = LIMITS.rex_selection_request_bytes_max
EXPIRY_SECONDS = LIMITS.rex_selection_expiry_seconds
CATEGORIES = frozenset({"finding", "hypothesis", "preference", "bug"})
ACTIONS = frozenset({"stage_selection", "get_selection", "record_selection"})


def selection_path(binding_path, token):
    assert len(token) == 32 and all(char in "0123456789abcdef" for char in token)
    return binding_path.with_suffix(f".{token}.selection")


def _text(value, limit, name, *, required=False):
    if value is None and not required:
        return None
    if (
        not isinstance(value, str)
        or (required and not value.strip())
        or len(value.encode("utf-8", errors="replace")) > limit
        or "\0" in value
    ):
        raise RexLuaRefused("invalid_selection", "memory", f"Invalid selection {name}")
    return value


def _stage(client, path, session, block, binding, request):
    if request.keys() - {"action", "token", "text", "pwd", "foreground"}:
        raise RexLuaRefused(
            "invalid_selection", "memory", "Unexpected selection fields"
        )
    if request.get("token") != binding["token"]:
        raise RexLuaRefused("stale_listener", "scope", "Stale Rex listener binding")

    text = _text(request.get("text"), CONTENT_BYTES_MAX, "text", required=True)
    pwd = _text(request.get("pwd"), 4096, "working directory")
    foreground = _text(request.get("foreground"), 256, "foreground process")
    capture = {
        "id": uuid4().hex,
        "expires_at": time() + EXPIRY_SECONDS,
        "text": text,
        "provenance": {
            "session_id": session,
            "block_id": block,
            "pwd": pwd,
            "foreground": foreground,
            "run_id": client.run,
            "source_cursor": client.snapshot()["cursor"],
        },
    }
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as staged:
        try:
            json.dump(capture, staged)
            staged.flush()
            os.replace(staged.name, path)
        finally:
            Path(staged.name).unlink(missing_ok=True)
    return {"selection_id": capture["id"]}


def dispatch(client, path, session, block, binding, request):
    if binding.get("selection_capture") is not True:
        raise RexLuaRefused(
            "selection_capture_disabled",
            "memory",
            "This Rex listener did not opt in to capturing selections",
        )
    if request["action"] == "stage_selection":
        return _stage(client, path, session, block, binding, request)
    if not ENABLED:
        raise RexLuaRefused(
            "memory_unavailable",
            "memory",
            "Research Memory is unavailable in this release",
        )
    try:
        capture = json.loads(path.read_bytes())
    except FileNotFoundError as error:
        raise RexLuaRefused(
            "selection_missing", "memory", "Copy a selection in this Rex block first"
        ) from error
    if capture["expires_at"] <= time():
        path.unlink(missing_ok=True)
        raise RexLuaRefused(
            "selection_expired", "memory", "The copied selection expired"
        )
    if request == {"action": "get_selection"}:
        return {"selection_id": capture["id"]}
    if request.keys() - {"action", "selection_id", "category", "note", "html"}:
        raise RexLuaRefused(
            "invalid_selection", "memory", "Unexpected selection fields"
        )
    if request.get("selection_id") != capture["id"]:
        raise RexLuaRefused(
            "selection_changed",
            "memory",
            "The copied selection changed while the prompt was open",
        )
    category = request.get("category")
    if not isinstance(category, str) or category not in CATEGORIES:
        raise RexLuaRefused(
            "invalid_selection", "memory", "Choose a research memory category"
        )
    note = _text(request.get("note"), 512, "note", required=True)
    if "\n" in note or "\r" in note:
        raise RexLuaRefused("invalid_selection", "memory", "Use a single-line note")
    html = _text(request.get("html"), CONTENT_BYTES_MAX, "HTML snapshot")
    return client.send(
        "memory.record",
        operation=capture["id"],
        category=category,
        note=note,
        text=capture["text"],
        html=html,
        provenance=capture["provenance"],
    )
