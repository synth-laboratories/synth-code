"""Cursor inspection, correlated evidence and metadata-only exports."""

from __future__ import annotations

import json

from .blobs import read_blob
from .history_wire import read_event, read_scoped_event, steering_receipt
from .limits import LIMITS
from .research_trace import PolicyTrace, seed_lines

__all__ = [
    "EVENT_PAGE_MAX",
    "HistoryPagerRefused",
    "completed_receipt",
    "events",
    "explain_seed",
    "explain_turn",
    "export",
    "paired_grade_events",
    "query",
    "seed_lines",
]


# Client pages hold 50 events; 200k pages cover 10M events, far beyond any run journal.
EVENT_PAGE_MAX = LIMITS.history_event_pages_max


class HistoryPagerRefused(ValueError):
    """The event pager stopped because the journal did not make forward progress."""

    def __init__(self, code: str, cursor: int):
        super().__init__(f"history.events: {code} at cursor {cursor}")
        self.code = code
        self.cursor = cursor


def _cli_value_error(code: str, detail: str) -> ValueError:
    """Raise a typed CliInputError (exit 2) that remains a ValueError for library callers."""
    import sys

    main_cls = getattr(sys.modules.get("__main__"), "CliInputError", None)
    if isinstance(main_cls, type) and hasattr(main_cls, "payload"):
        cli_error_cls = main_cls
    else:
        from .cli_refusal import CliInputError

        cli_error_cls = CliInputError

    class _HistoryCliError(cli_error_cls, ValueError):  # type: ignore[misc,valid-type]
        pass

    return _HistoryCliError(code, detail)


def events(client, after=0, until=None, *, page_max: int = EVENT_PAGE_MAX):
    if after < 0 or (until is not None and until < after):
        raise _cli_value_error("invalid_cursor", "Invalid cursor")
    for _ in range(page_max):
        page = client.page(after)
        if not page:
            return
        for event in page:
            if event["seq"] <= after:
                # A page that does not advance the cursor would repeat forever.
                raise HistoryPagerRefused("history_cursor_stalled", after)
            if until is not None and event["seq"] > until:
                return
            after = event["seq"]
            yield event
    raise HistoryPagerRefused("history_page_limit", after)


def query(client, *, after=0, actor=None, turn=None, cause=None, until=None):
    decode = read_event if client.viewer is None else read_scoped_event
    for event in events(client, after=after, until=until):
        durable = decode(event, client.run)
        role, operation = durable["actor"], durable["turn"]
        if (
            (actor is not None and actor != role)
            or (turn is not None and turn != operation)
            or (cause is not None and durable["cause"] != cause)
        ):
            continue
        yield durable | {"operation": operation}


def export(client, after=0, until=None):
    # Deliberately omit free text, context, IDs supplied by the user and provider payloads.
    for e in events(client, after, until):
        yield {key: e[key] for key in ("version", "seq", "kind", "cause")}


def completed_receipt(client, event: dict) -> dict:
    """Load the normalized provider receipt for an authoritative completed turn."""
    payload = event["payload"]
    if event["kind"] != "turn.finished" or payload["outcome"]["kind"] != "completed":
        raise ValueError("Provider receipt requires a completed turn")
    reference = payload["receipt_ref"]
    if type(reference["bytes"]) is not int or not 0 < reference["bytes"] <= 2_097_152:
        raise ValueError("Provider receipt exceeds the Engine v2 receipt budget")
    parsed = json.loads(read_blob(client, reference))
    if not isinstance(parsed, dict) or parsed.get("provider") != payload["provider"]:
        raise ValueError(f"Provider receipt disagrees with turn {event['turn']}")
    return parsed


def explain_turn(client, turn_id):
    """Return committed evidence for one turn, including late steering receipts."""
    reservation = None
    outcome = None
    steering = []
    for event in events(client):
        data = event["payload"]
        if event["turn"] != turn_id:
            continue
        kind = event["kind"]
        if kind == "turn.reserved":
            reservation = event
        elif steering_receipt(event):
            steering.append(
                {
                    "event": event["seq"],
                    "operation": data["operation"],
                    "outcome": data["outcome"],
                }
            )
        elif kind == "turn.finished":
            outcome = event
    if reservation is None:
        raise ValueError(f"Unknown turn {turn_id!r} in run {client.run!r}")

    def source(seq):
        return client.event(seq)

    data = reservation["payload"]
    messages = []
    for entry in data["inbox"]:
        message = source(entry["event"])
        messages.append({"message": message, "trigger": source(message["cause"])})
    return {
        "run": client.run,
        "turn": turn_id,
        "actor": data["role"],
        "profile": data["profile"],
        "reservation": reservation["seq"],
        "input": source(reservation["cause"]),
        "checkpoint": data["checkpoint"],
        "documents": data["documents"],
        "inbox": messages,
        "steering": steering,
        "outcome": outcome,
    }


def explain_seed(client, turn_id, seed):
    """Explain a seed comparison using committed policy-turn evidence."""
    trace = PolicyTrace.from_events(
        events(client),
        client.run,
        turn_id,
        edit_content=lambda reference: _edit_content(client, reference),
    )
    return trace.for_seed(client.run, turn_id, seed)


def paired_grade_events(client, turn_id):
    """Return committed grades matched to the verified, applied policy edit."""
    return PolicyTrace.from_events(
        events(client),
        client.run,
        turn_id,
        edit_content=lambda reference: _edit_content(client, reference),
    ).grades


def _edit_content(client, reference: dict) -> str:
    if type(reference["bytes"]) is not int or not 0 <= reference["bytes"] <= 24_576:
        raise ValueError("Generated edit reference exceeds the Engine v2 file limit")
    return read_blob(client, reference).decode("utf-8")
