"""Distinguish file generation from its separate approval and delivery effect."""

from .protocol import Event


def is_file_edit(event: Event) -> bool:
    return (
        event["kind"] in {"effect.proposed", "effect.refused"}
        and event["payload"].get("kind") == "file_edit"
    )
