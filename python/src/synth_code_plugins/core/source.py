"""Core state sourced from the authenticated engine snapshot and journal edges."""

from synth_code_plugins._sdk.push import native_changes

_KINDS = frozenset({"run.opened", "run.finished", "core.profile.active"})


def follow(source, endpoint):
    if endpoint is not None:
        raise ValueError("Core uses the active gateway")
    native_changes(
        source,
        lambda snapshot: {
            "label": "Core",
            "status": snapshot["phase"],
        },
        _KINDS,
    )
