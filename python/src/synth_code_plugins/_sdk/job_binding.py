"""Publish a stable typed pin for a backend job observed after an authorized launch."""

from __future__ import annotations

from dataclasses import dataclass

from .contracts import Pin

_ATTEMPTS_MAX = 4


@dataclass(frozen=True, slots=True)
class JobAnchor:
    run: str
    turn: str
    tool_id: str

    def __post_init__(self) -> None:
        for identity in (self.run, self.turn, self.tool_id):
            if not isinstance(identity, str) or not 0 < len(identity) <= 128:
                raise ValueError(
                    "A job anchor requires a bounded run, turn, and tool identity"
                )


def install(gateway, anchor: JobAnchor, pin: Pin) -> None:
    """Preserve workspace layout while admitting the exact source and native tool tuple."""
    binding = {
        "run": anchor.run,
        "turn": anchor.turn,
        "tool_id": anchor.tool_id,
        "source_id": pin.source_id,
        "view_id": pin.view_id,
    }
    for _ in range(_ATTEMPTS_MAX):
        state = gateway.send("ui_manage", action="observe", args={})
        if not isinstance(state, dict) or type(state.get("revision")) is not int:
            raise ValueError("Invalid layout observation for plugin job pin")
        layout = state["layout"]
        pins = layout["pins"]
        if binding in pins:
            return
        if any(
            all(
                existing.get(field) == binding[field]
                for field in ("run", "turn", "tool_id")
            )
            for existing in pins
        ):
            raise ValueError("The native tool already has a different source pin")
        try:
            gateway.send(
                "ui_manage",
                action="author",
                args={
                    "expected_revision": state["revision"],
                    "layout": {**layout, "pins": [*pins, binding]},
                },
            )
        except ValueError as error:
            refusal = getattr(error, "refusal", None)
            if (
                not isinstance(refusal, dict)
                or refusal.get("code") != "view_revision_conflict"
            ):
                raise
        else:
            return
    raise ValueError(
        "Workspace layout changed before the plugin job pin could be bound"
    )
