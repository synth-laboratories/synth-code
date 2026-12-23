"""Bounded Companion RPC bridge for active-run Portals (v0.0.6 Desktop Portals surface)."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Final

from ..labels import refusal_words
from ..limits import LIMITS
from ..portals import SCHEMA, Portal, Refusal, request
from .bridge_stream import BridgeProtocolError

__all__ = ("DEFAULT_PORTAL_MOUNT", "PORTALS_RPC_ACTIONS", "PortalsBridgeError", "dispatch_portals_rpc")

DEFAULT_PORTAL_MOUNT: Final[str] = "desktop"
PORTALS_RPC_ACTIONS: Final[frozenset[str]] = frozenset({
    "portals-list", "portals-frame", "portals-select", "portals-interact", "portals-history",
})
_PORTAL_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_-]{1,48}$")
_UNATTACHED_REFUSALS: Final[frozenset[str]] = frozenset({
    "detached", "disconnected", "missing_run", "not_started", "run_not_found", "unavailable",
})
_LIST_KEYS: Final[frozenset[str]] = frozenset({"query", "mount"})
_FRAME_KEYS: Final[frozenset[str]] = frozenset({"name", "mount", "rev"})
_SELECT_KEYS: Final[frozenset[str]] = frozenset({"name", "mount", "page", "index", "base", "epoch"})
_INTERACT_KEYS: Final[frozenset[str]] = frozenset({
    "name", "mount", "page", "base", "index", "input", "simulate", "mutation",
})
_HISTORY_KEYS: Final[frozenset[str]] = frozenset({"name", "mount", "limit"})


class PortalsBridgeError(BridgeProtocolError):
    """Typed refusal for Desktop Portals companion RPC validation and daemon errors."""


def _is_int(value: Any) -> bool:
    return type(value) is int


def _validate_keys(arguments: Mapping[str, Any], allowed: frozenset[str]) -> None:
    unknown = set(arguments) - allowed
    if unknown:
        raise PortalsBridgeError("invalid_portal_arguments", f"Unexpected arguments: {sorted(unknown)!r}.")


def _validate_id(raw: Any, field: str) -> str:
    if not isinstance(raw, str) or not _PORTAL_ID_RE.fullmatch(raw):
        raise PortalsBridgeError(f"invalid_portal_{field}", f"{field} must be a valid portal identifier.")
    return raw


def _validate_mount(raw: Any) -> str:
    if raw is None:
        return DEFAULT_PORTAL_MOUNT
    mount = _validate_id(raw, "mount")
    if mount.startswith("agent-"):
        raise PortalsBridgeError("invalid_portal_mount", "Owner mount cannot start with agent-.")
    return mount


def _validate_int(raw: Any, field: str, *, minimum: int) -> int | None:
    if raw is None:
        return None
    if not _is_int(raw) or raw < minimum:
        raise PortalsBridgeError("invalid_portal_arguments", f"{field} must be an integer >= {minimum}.")
    return raw


def _active_client(local: Any) -> tuple[Any, str] | None:
    client = getattr(local, "client", None)
    run = getattr(client, "run", None) if client is not None and hasattr(client, "send") else None
    if not isinstance(run, str) or not run:
        return None
    return client, run


def _require_attached(local: Any) -> tuple[Any, str]:
    attached = _active_client(local)
    if attached is None:
        raise PortalsBridgeError("portal_daemon_unattached", "Portal daemon unattached.")
    return attached


def _require_owner(client: Any) -> None:
    if getattr(client, "viewer", None) is not None:
        raise PortalsBridgeError("desktop_owner_required", "Portal controls require an owner session.")


def _validate_interaction_input(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise PortalsBridgeError("invalid_portal_input", "input must be a JSON object.")
    kind = raw.get("kind")
    if not isinstance(kind, str):
        raise PortalsBridgeError("invalid_portal_input", "input.kind must be a string.")
    if kind == "slide":
        if set(raw) != {"kind", "number"} or not _is_int(raw.get("number")):
            raise PortalsBridgeError("invalid_portal_input", "slide requires integer number.")
        return {"kind": "slide", "number": raw["number"]}
    if kind == "choose":
        if set(raw) != {"kind", "selected"} or not _is_int(raw.get("selected")) or raw["selected"] < 0:
            raise PortalsBridgeError("invalid_portal_input", "choose requires non-negative integer selected.")
        return {"kind": "choose", "selected": raw["selected"]}
    if kind == "submit":
        answer = raw.get("answer")
        if set(raw) != {"kind", "answer"} or not isinstance(answer, str) or "\0" in answer or len(answer) > LIMITS.activity_row_chars:
            raise PortalsBridgeError("invalid_portal_input", "submit requires bounded string answer.")
        return {"kind": "submit", "answer": answer}
    if kind == "cell":
        row, col, value = raw.get("row"), raw.get("column"), raw.get("value")
        if (
            set(raw) != {"kind", "row", "column", "value"}
            or not _is_int(row) or row < 0 or not _is_int(col) or col < 0
            or not isinstance(value, str) or "\0" in value or len(value) > LIMITS.activity_row_chars
        ):
            raise PortalsBridgeError("invalid_portal_input", "cell requires row, column, and string value.")
        return {"kind": "cell", "row": row, "column": col, "value": value}
    if kind == "toggle":
        src, dst = raw.get("from"), raw.get("to")
        if set(raw) != {"kind", "from", "to"} or not _is_int(src) or src < 0 or not _is_int(dst) or dst < 0:
            raise PortalsBridgeError("invalid_portal_input", "toggle requires non-negative integer from and to.")
        return {"kind": "toggle", "from": src, "to": dst}
    raise PortalsBridgeError("invalid_portal_input", f"Unsupported portal input kind {kind!r}.")


def _normalize_summary(item: Mapping[str, Any]) -> dict[str, Any]:
    raw_pins = item.get("pins")
    pins = [p for p in raw_pins if _is_int(p) and p >= 1] if isinstance(raw_pins, list) else []
    return {
        "name": str(item.get("name", "")),
        "title": str(item.get("title", "")),
        "revision": int(item.get("revision", 0)),
        "digest": str(item.get("digest", "")),
        "writer": str(item.get("writer", "")),
        "pins": pins,
    }


def _handle_list(local: Any, arguments: Mapping[str, Any]) -> dict[str, Any]:
    _validate_keys(arguments, _LIST_KEYS)
    query = arguments.get("query", "")
    if not isinstance(query, str) or len(query) > LIMITS.activity_row_chars:
        raise PortalsBridgeError("invalid_portal_arguments", "query must be a bounded string.")
    _validate_mount(arguments.get("mount"))

    attached = _active_client(local)
    if attached is None:
        return {"portals": [], "schema": SCHEMA, "run": "", "attached": False}
    client, run = attached
    try:
        reply = request(client, op="list")
    except Refusal as error:
        if str(error) in _UNATTACHED_REFUSALS:
            return {"portals": [], "schema": SCHEMA, "run": run, "attached": False}
        raise PortalsBridgeError(str(error), refusal_words(str(error))) from error
    except (FileNotFoundError, ConnectionError, OSError, TimeoutError):
        return {"portals": [], "schema": SCHEMA, "run": run, "attached": False}

    records = reply.get("items") if isinstance(reply.get("items"), list) else []
    needle = query.casefold().strip()
    portals = []
    for entry in records:
        if not isinstance(entry, Mapping):
            continue
        summary = _normalize_summary(entry)
        if not needle or needle in f"{summary['name']} {summary['title']}".casefold():
            portals.append(summary)
    return {"portals": portals, "schema": str(reply.get("schema") or SCHEMA), "run": run, "attached": True}


def _handle_frame(local: Any, arguments: Mapping[str, Any]) -> dict[str, Any]:
    _validate_keys(arguments, _FRAME_KEYS)
    name = _validate_id(arguments.get("name"), "name")
    mount = _validate_mount(arguments.get("mount"))
    rev = _validate_int(arguments.get("rev"), "rev", minimum=1)
    client, run = _require_attached(local)
    frame = Portal(client, name, mount=mount).frame(rev=rev)
    return {"name": name, "mount": mount, "run": run, "frame": frame}


def _handle_select(local: Any, arguments: Mapping[str, Any]) -> dict[str, Any]:
    _validate_keys(arguments, _SELECT_KEYS)
    name = _validate_id(arguments.get("name"), "name")
    mount = _validate_mount(arguments.get("mount"))
    raw_page = arguments.get("page")
    raw_index = _validate_int(arguments.get("index"), "index", minimum=0)
    base = _validate_int(arguments.get("base"), "base", minimum=1)
    epoch = _validate_int(arguments.get("epoch"), "epoch", minimum=0)
    if raw_page is None and raw_index is None:
        raise PortalsBridgeError("invalid_portal_arguments", "select requires page or index.")
    page = _validate_id(raw_page, "page") if raw_page is not None else None

    client, run = _require_attached(local)
    _require_owner(client)
    portal = Portal(client, name, mount=mount)
    if page is not None and base is not None and epoch is not None:
        receipt = portal.call("select", mount=mount, page=page, base=base, epoch=epoch)
    else:
        current = portal.frame()
        ids = current.get("ids")
        if page is None:
            if not isinstance(ids, list) or raw_index is None or raw_index >= len(ids):
                raise PortalsBridgeError("missing_page", "Page index out of bounds.")
            page = str(ids[raw_index])
        receipt = portal.select(current, page)
    return {"name": name, "mount": mount, "run": run, "selected": receipt, "frame": portal.frame()}


def _handle_interact(local: Any, arguments: Mapping[str, Any]) -> dict[str, Any]:
    _validate_keys(arguments, _INTERACT_KEYS)
    name = _validate_id(arguments.get("name"), "name")
    mount = _validate_mount(arguments.get("mount"))
    index = _validate_int(arguments.get("index"), "index", minimum=0)
    if index is None:
        raise PortalsBridgeError("invalid_portal_arguments", "interact requires non-negative integer index.")
    clean_input = _validate_interaction_input(arguments.get("input"))
    simulate = arguments.get("simulate", False)
    if not isinstance(simulate, bool):
        raise PortalsBridgeError("invalid_portal_arguments", "simulate must be a boolean.")
    page = _validate_id(arguments["page"], "page") if arguments.get("page") is not None else None
    base = _validate_int(arguments.get("base"), "base", minimum=1)
    mutation = _validate_id(arguments["mutation"], "mutation") if arguments.get("mutation") is not None else None

    client, run = _require_attached(local)
    if not simulate:
        _require_owner(client)
    portal = Portal(client, name, mount=mount)
    if page is not None and base is not None:
        if simulate:
            receipt = portal.call("simulate", base=base, page=page, index=index, input=clean_input)
        else:
            receipt = portal.edit(base, {"kind": "interact", "page": page, "index": index, "input": clean_input}, mutation=mutation)
    else:
        receipt = portal.interact(portal.frame(), index, clean_input, simulate=simulate, mutation=mutation)
    if simulate:
        return {"name": name, "mount": mount, "run": run, "simulated": True, "result": receipt}
    return {"name": name, "mount": mount, "run": run, "result": receipt, "frame": portal.frame()}


def _handle_history(local: Any, arguments: Mapping[str, Any]) -> dict[str, Any]:
    _validate_keys(arguments, _HISTORY_KEYS)
    name = _validate_id(arguments.get("name"), "name")
    mount = _validate_mount(arguments.get("mount"))
    requested = _validate_int(arguments.get("limit"), "limit", minimum=1)
    max_entries = LIMITS.client_subscription_batch_events
    effective_limit = max_entries if requested is None else min(requested, max_entries)

    client, run = _require_attached(local)
    portal = Portal(client, name, mount=mount)
    latest = portal.inspect()
    head = int(latest["revision"])

    pins: set[int] = set()
    try:
        for entry in request(client, op="list").get("items", ()):
            if isinstance(entry, Mapping) and entry.get("name") == name and isinstance(entry.get("pins"), list):
                pins = {p for p in entry["pins"] if _is_int(p) and p >= 1}
                break
    except (Refusal, OSError, TimeoutError):
        pins = set()

    revisions: list[dict[str, Any]] = []
    floor = max(1, head - effective_limit + 1)
    for rev in range(head, floor - 1, -1):
        try:
            snap = latest if rev == head else portal.inspect(rev)
        except Refusal as error:
            if str(error) == "missing_revision":
                break
            raise
        doc = snap.get("document") if isinstance(snap.get("document"), Mapping) else {}
        pages = doc.get("pages") if isinstance(doc.get("pages"), list) else []
        revisions.append({
            "revision": int(snap["revision"]),
            "digest": str(snap.get("digest", "")),
            "title": str(doc.get("title", "")),
            "page_count": len(pages),
            "pinned": int(snap["revision"]) in pins,
        })
    return {"name": name, "run": run, "head": head, "revisions": revisions}


def dispatch_portals_rpc(local: Any, action: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and execute one bounded Desktop Portals Companion RPC."""
    if action not in PORTALS_RPC_ACTIONS:
        raise PortalsBridgeError("unknown_portal_rpc_action", f"Unknown RPC {action!r}.")
    if not isinstance(arguments, Mapping):
        raise PortalsBridgeError("invalid_portal_arguments", "Arguments must be a JSON object.")
    handlers = {
        "portals-list": _handle_list,
        "portals-frame": _handle_frame,
        "portals-select": _handle_select,
        "portals-interact": _handle_interact,
        "portals-history": _handle_history,
    }
    try:
        return handlers[action](local, arguments)
    except PortalsBridgeError:
        raise
    except Refusal as error:
        code = str(error)
        raise PortalsBridgeError(code, refusal_words(code)) from error
    except (FileNotFoundError, ConnectionError, OSError, TimeoutError) as error:
        raise PortalsBridgeError("portal_daemon_unattached", "Portal daemon unattached.") from error
