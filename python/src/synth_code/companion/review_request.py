"""What the Mac's review sheet is told about a request beside its lines."""

from __future__ import annotations

from enum import StrEnum

from ..approvals import ApprovalCard

__all__ = ["ReviewForm", "review_facts", "review_form"]


class ReviewForm(StrEnum):
    """What the lines of a request are, for a client that draws them."""

    CHANGE = "change"  # a unified diff of one file
    NEW_FILE = "new_file"  # the whole content of a file that does not exist yet
    TEXT = "text"


def review_facts(card: ApprovalCard, others: int) -> dict[str, object]:
    """What the review sheet says beside the lines. OTHERS is how many more requests wait."""
    return {"form": review_form(card).value, "others": others, "control_characters": card.hidden}


def review_form(card: ApprovalCard) -> ReviewForm:
    """The form of `card.body()`."""
    if card.fault is not None or card.source_action not in (None, "create", "replace"):
        return ReviewForm.TEXT
    if card.before is None:
        return ReviewForm.TEXT if card.source_action == "replace" else ReviewForm.NEW_FILE
    return ReviewForm.TEXT if card.before == card.content else ReviewForm.CHANGE
