"""The per-step `project_context` receipt field: which preference and recall entries a step used.

Ids and revisions only: never an entry's text. The runtime journals it as `context.selected`.
"""

from __future__ import annotations

from typing import Any

from .provider_runtime_hooks import ResolvedProjectContext

__all__ = ["project_context_receipt"]

UNITS_KEY = "reporting_units"


def _entry_revision(version_tag: str) -> int:
    # `/memory remember` stamps the store revision of the add into the entry's version tag.
    return int(version_tag) if version_tag.isdigit() else 0


def project_context_receipt(context: ResolvedProjectContext | None) -> dict[str, Any] | None:
    """The receipt object for a prepared step, or None when no project context was bound."""
    if context is None:
        return None
    units = context.preferences[UNITS_KEY]
    selection = context.recall_selection if context.recall_opt_in else None
    selected = () if selection is None else selection.selected
    return {
        "project_id": context.project_id,
        "preferences": {
            UNITS_KEY: {"value": units.value, "source": units.source_layer.value, "revision": units.revision}
        },
        "recall_enabled": context.recall_opt_in,
        "selected": [{"id": entry.entry_id, "revision": _entry_revision(entry.version_tag)} for entry in selected],
        "omitted": 0 if selection is None else selection.omitted_count,
    }
