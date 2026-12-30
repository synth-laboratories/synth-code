"""Desktop bridge for permissioned cross-thread links and peer inbox actions.

Mirrors `desktop_box_workflows.py`: strictly owner-only on mutations/RPC actions, exact argument
key validation, and compact JSON payloads for the macOS sidebar badge and popover.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final

from ..thread_links import (
    ThreadGrant,
    ThreadLinkError,
    ThreadLinkStore,
    ThreadPeerMessage,
    ThreadScope,
    format_peer_delivery,
    normalize_scopes,
    normalize_workspace,
)

__all__ = (
    "THREAD_LINK_ACTIONS",
    "thread_link_action",
    "thread_link_frame",
    "thread_link_summary",
)

_ACTION_LIST: Final = "desktop-thread-links"
_ACTION_GRANT: Final = "desktop-thread-link-grant"
_ACTION_REVOKE: Final = "desktop-thread-link-revoke"
_ACTION_SEND: Final = "desktop-thread-send"
_ACTION_INBOX: Final = "desktop-thread-inbox"

THREAD_LINK_ACTIONS: Final[frozenset[str]] = frozenset({
    _ACTION_LIST,
    _ACTION_GRANT,
    _ACTION_REVOKE,
    _ACTION_SEND,
    _ACTION_INBOX,
})

_ALLOWED_ARGS: Final[Mapping[str, frozenset[str]]] = {
    _ACTION_LIST: frozenset({"epoch", "include_revoked"}),
    _ACTION_GRANT: frozenset({"epoch", "target_run", "scopes", "scope", "bidirectional", "note"}),
    _ACTION_REVOKE: frozenset({"epoch", "target_run", "both_directions"}),
    _ACTION_SEND: frozenset({"epoch", "target_run", "body", "steer", "live_deliver"}),
    _ACTION_INBOX: frozenset({"epoch", "unread_only", "acknowledge"}),
}

_REQUIRED_ARGS: Final[Mapping[str, frozenset[str]]] = {
    _ACTION_LIST: frozenset(),
    _ACTION_GRANT: frozenset({"target_run"}),
    _ACTION_REVOKE: frozenset({"target_run"}),
    _ACTION_SEND: frozenset({"target_run", "body"}),
    _ACTION_INBOX: frozenset(),
}


def _store_for(client: Any) -> ThreadLinkStore | None:
    state_dir = getattr(client, "state", None)
    if state_dir is None:
        return None
    return ThreadLinkStore(Path(state_dir).expanduser())


def _current_run_of(client: Any) -> str:
    raw = getattr(client, "run", None)
    return raw.strip() if isinstance(raw, str) else ""


def _grant_row(grant: ThreadGrant, current_run: str) -> dict[str, Any]:
    is_outbound = grant.source_run == current_run
    return {
        "grant_id": grant.grant_id,
        "direction": "outbound" if is_outbound else "inbound",
        "peer_run": grant.target_run if is_outbound else grant.source_run,
        "scopes": [scope.value for scope in grant.scopes],
        "active": not grant.revoked,
        "granted_at": grant.granted_at,
    }


def _inbox_row(message: ThreadPeerMessage) -> dict[str, Any]:
    return {
        "message_id": message.message_id,
        "source_run": message.source_run,
        "scope": message.scope.value,
        "body": message.body,
        "sent_at": message.sent_at,
        "acknowledged": message.acknowledged,
        "delivered_to_runtime": message.delivered_to_runtime,
        "delivered_seq": message.delivered_seq,
        "delivery_status": message.delivery_status,
    }


def thread_link_summary(
    client: Any,
    workspace: Path | str,
    *,
    include_revoked: bool = False,
) -> dict[str, Any]:
    """Compact Desktop frame payload for the active thread's cross-thread links and peer inbox."""
    return _linked(client, workspace, include_revoked)[0]


def _linked(client: Any, workspace: Path | str, include_revoked: bool) -> tuple[dict[str, Any], tuple[ThreadPeerMessage, ...]]:
    current_run = _current_run_of(client)
    store = _store_for(client)
    if store is None or not current_run:
        return {
            "current_run": current_run,
            "linked_count": 0,
            "unread_count": 0,
            "grants": [],
            "inbox": [],
        }, ()

    ws = normalize_workspace(workspace)
    grants = store.list_grants(current_run, include_revoked=include_revoked, workspace=ws)
    messages = store.inbox(current_run)

    grant_rows = [_grant_row(grant, current_run) for grant in grants]
    inbox_rows = [_inbox_row(message) for message in messages]
    return {
        "current_run": current_run,
        "linked_count": sum(1 for row in grant_rows if row["active"]),
        "unread_count": sum(1 for row in inbox_rows if not row["acknowledged"]),
        "grants": grant_rows,
        "inbox": inbox_rows,
    }, messages


def thread_link_frame(
    client: Any, workspace: Path | str, items: list[dict[str, Any]],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Join deliveries before split_queue removes the input id. Keep a missing or stale receipt as plain text."""
    summary, inbox = _linked(client, workspace, False)
    delivered = {
        message.operation_id: message for message in inbox
        if message.target_run == summary["current_run"] and message.delivered_to_runtime and message.delivered_seq
    }
    if not delivered:
        return summary, items
    result = items.copy()
    for index, row in enumerate(items):
        if row.get("role") != "user" or row.get("recipient") != "core":
            continue
        match = delivered.get(row.get("input_id", ""))
        if match is None:
            continue
        framed = format_peer_delivery(match.source_run, match.grant_id, match.scope, match.body)
        if row.get("whole", row["text"]) != framed:
            continue
        # No permanent annotation in the backfill cache. Revocation does not change a historical delivery.
        result[index] = row | {"peer": {
            "source_run": match.source_run, "scope": match.scope.value,
            "grant_id": match.grant_id, "delivered_seq": match.delivered_seq,
        }}
    return summary, result


def _require_bool_arg(args: Mapping[str, Any], key: str, default: bool) -> bool:
    if key not in args:
        return default
    value = args[key]
    if not isinstance(value, bool):
        raise ThreadLinkError("thread_invalid_input", f"{key} must be a bool")
    return value


def _require_str_arg(args: Mapping[str, Any], key: str) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ThreadLinkError("thread_invalid_input", f"{key} must be a non-empty string")
    return value.strip()


def _parse_grant_scopes(args: Mapping[str, Any]) -> tuple[ThreadScope, ...]:
    has_scopes = "scopes" in args
    has_scope = "scope" in args
    if has_scopes and has_scope:
        raise ThreadLinkError("thread_invalid_input", "pass either scopes or scope, not both")
    if has_scopes:
        raw_scopes = args["scopes"]
        if not isinstance(raw_scopes, Sequence) or isinstance(raw_scopes, (str, bytes)):
            raise ThreadLinkError("thread_invalid_input", "scopes must be a list of scope names")
        return normalize_scopes(raw_scopes)
    if has_scope:
        return normalize_scopes(args["scope"])
    return (ThreadScope.READ,)


def thread_link_action(
    client: Any,
    workspace: Path | str,
    action: str,
    args: Mapping[str, Any],
) -> dict[str, Any]:
    """Handle owner-only Desktop RPC actions for cross-thread links and peer messages."""
    if getattr(client, "viewer", None) is not None:
        raise ThreadLinkError("thread_owner_required", "desktop_owner_required")
    if action not in THREAD_LINK_ACTIONS or not isinstance(args, Mapping):
        raise ThreadLinkError("thread_invalid_input", "invalid_arguments")

    provided = set(args)
    missing = _REQUIRED_ARGS[action] - provided
    extra = provided - _ALLOWED_ARGS[action]
    if missing or extra:
        raise ThreadLinkError("thread_invalid_input", "invalid_arguments")

    if "epoch" in args:
        epoch_val = args["epoch"]
        if isinstance(epoch_val, bool) or not isinstance(epoch_val, (int, str)) or (
            isinstance(epoch_val, str) and not epoch_val.strip()
        ):
            raise ThreadLinkError("thread_invalid_input", "epoch must be an integer or non-empty string")

    current_run = _current_run_of(client)
    store = _store_for(client)
    if store is None or not current_run:
        raise ThreadLinkError("thread_invalid_input", "active_run_and_state_required")

    ws = normalize_workspace(workspace)

    if action == _ACTION_LIST:
        include_revoked = _require_bool_arg(args, "include_revoked", False)
        return thread_link_summary(client, ws, include_revoked=include_revoked)

    if action == _ACTION_GRANT:
        target_run = _require_str_arg(args, "target_run")
        scopes = _parse_grant_scopes(args)
        bidirectional = _require_bool_arg(args, "bidirectional", False)
        note_raw = args.get("note", "")
        if not isinstance(note_raw, str):
            raise ThreadLinkError("thread_invalid_input", "note must be a string")
        created = store.grant(
            current_run,
            target_run,
            ws,
            scopes,
            note=note_raw,
            bidirectional=bidirectional,
        )
        return {
            "grants": [_grant_row(grant, current_run) for grant in created],
            "thread_links": thread_link_summary(client, ws),
        }

    if action == _ACTION_REVOKE:
        target_run = _require_str_arg(args, "target_run")
        both_directions = _require_bool_arg(args, "both_directions", True)
        revoked = store.revoke(current_run, target_run, both_directions=both_directions, workspace=ws)
        return {
            "target_run": target_run,
            "revoked": revoked,
            "thread_links": thread_link_summary(client, ws),
        }

    if action == _ACTION_SEND:
        target_run = _require_str_arg(args, "target_run")
        body = args.get("body")
        if not isinstance(body, str) or not body.strip():
            raise ThreadLinkError("thread_invalid_input", "body must be a non-empty string")
        steer = _require_bool_arg(args, "steer", False)
        live = _require_bool_arg(args, "live_deliver", True)
        if steer and not live:
            raise ThreadLinkError("thread_invalid_input", "Inbox messages cannot steer a turn")
        message = store.thread_send(current_run, target_run, ws, body, steer=steer, live_deliver=live)
        return {
            "message": message.to_dict(),
            "delivered_to_runtime": message.delivered_to_runtime,
            "delivered_seq": message.delivered_seq,
            "delivery_status": message.delivery_status,
            "thread_links": thread_link_summary(client, ws),
        }

    # action == _ACTION_INBOX
    unread_only = _require_bool_arg(args, "unread_only", False)
    acked = 0
    if "acknowledge" in args:
        raw_ack = args["acknowledge"]
        if not isinstance(raw_ack, Sequence) or isinstance(raw_ack, (str, bytes)):
            raise ThreadLinkError("thread_invalid_input", "acknowledge must be a list of message IDs")
        acked = store.acknowledge(current_run, list(raw_ack))

    messages = store.inbox(current_run, unread_only=unread_only)
    inbox_rows = [_inbox_row(message) for message in messages]
    summary = thread_link_summary(client, ws)
    return {
        "acknowledged": acked,
        "inbox": inbox_rows,
        "unread_count": summary["unread_count"],
        "thread_links": summary,
    }
