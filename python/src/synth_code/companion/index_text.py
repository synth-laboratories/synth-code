"""What the owner reads when Local Index cannot show a record. Codes stay in the headless interface."""
from __future__ import annotations

from collections.abc import Mapping

from .cards import safe

_APPROVE = "Approve it again: /angel index-preview, then /angel index-enable."
_REASONS: Mapping[str, tuple[str, str]] = {
    "index_disabled": ("Off. No research log or ledger is approved in this project.",
                       "Approve one: /angel index-preview, then /angel index-enable."),
    "index_revoked": ("Off. Access was withdrawn during the search.", _APPROVE),
    "source_missing": ("Missing. The approved file is no longer there.", "Restore the file, then search again."),
    "source_inaccessible": ("Inaccessible. The approved file cannot be opened now.",
                            "Check that you can open the file, then search again."),
    "live_ledger": ("Busy. A program is still writing the approved ledger.", "Search again when it has closed the ledger."),
    "source_moved": ("Moved. The same record is still in the approved file, on another line now.", "Search again to open it there."),
    "record_missing": ("Missing. This record is no longer in the approved file.", "Search again."),
    "no_search": ("No earlier search in this session.", "Search first: /angel search WORDS"),
    "query_invalid": ("This search cannot run.", "Use 1 to 12 words."),
    "hit_required": ("No result was named.", "Copy an ID from the results: /angel hit ID"),
    "hit_not_in_result": ("No result has this ID.", "Copy an ID from the results: /angel hit ID"),
}
_EDITED = frozenset({"source_changed", "result_changed", "revision_changed", "reference_out_of_scope"})


def refused(code: str, *, query: str = "", opening: bool = False) -> str | None:
    """Explain a refusal, or return None for a code that is not about Local Index.

    A search holds no old reference, so `source_changed` there means that the approved file itself
    was replaced. When a found record is opened, it means that the record, or one above it,
    was edited since: a reference holds for the file up to its record.
    """
    if code in _EDITED and opening:
        reason = ("Changed. The approved file was edited after the search, so this record is not shown.",
                  f"Find the current text: /angel search {safe(query)}" if query else "Search again.")
    elif code == "source_moved" and query:
        reason = (_REASONS[code][0], f"Open it there: /angel search {safe(query)}")
    elif code in _EDITED:
        reason = ("Changed. The approved file was replaced by another file.", _APPROVE)
    elif code in _REASONS:
        reason = _REASONS[code]
    else:
        return None
    return "\n".join([f"Local Index · {safe(query)}" if query else "Local Index", *reason])
