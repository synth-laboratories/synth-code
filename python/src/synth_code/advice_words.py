"""An agent's advice as a person reads it: its words, whether it is stale, and why none came.

The runtime decides that a review is about an earlier result, from what it was asked about
(`src/advice/newer.rs`). Both clients read that here, beside the sender's name.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from .agent_labels import INCIDENT_LABELS, Cause
from .codex_turn_notes import STALE
from .labels import known_refusal

__all__ = ["advice_text", "job_row", "stale_mark"]

# Journals up to v0.0.7 rc1 open the sentence with the review's id.
_REVIEW_ID = re.compile(r"\AAdvisor review \S+: ")
_FAILED = "failed"
# The stopped turn and the incomplete review have rows of their own.
_SHOWN_ELSEWHERE = frozenset({"cancel_requested", "advisor_review_incomplete"})


class NotRun(StrEnum):
    """Why the runtime took a waiting job back (`Cancellation` in `src/advice/jobs.rs`). None is a fault."""

    NEWER_RESULT = "grade_superseded"
    PROFILE_CHANGED = "profile_superseded"
    RUN_ENDED = "run_cancelled"
    DELIVERED = "delivered_at_step"
    DELIVERED_TO_TURN = "delivered_to_turn"


_NOT_RUN_WORDS: Mapping[NotRun, str] = MappingProxyType({
    NotRun.NEWER_RESULT: INCIDENT_LABELS[Cause.EVIDENCE_REPLACED],
    NotRun.PROFILE_CHANGED: "Not run · settings changed",
    NotRun.RUN_ENDED: "Not run · session ended",
    # A step that ran already carried what the job would have brought.
    NotRun.DELIVERED: "",
    NotRun.DELIVERED_TO_TURN: "",
})


def advice_text(message: Mapping[str, Any]) -> str:
    """The words of an `agent.message`, without the id of its review."""
    return _REVIEW_ID.sub("", message["summary"])


def stale_mark(message: Mapping[str, Any]) -> str:
    """` · Stale` when a newer result had arrived before this message about an earlier one, else nothing."""
    return f" · {STALE}" if message.get("newer_result_seq") is not None else ""


def job_row(job: Mapping[str, Any], style: str, name: str) -> tuple[str, str, str] | None:
    """The transcript row (style, speaker, text) of an `advice.completed` job of the agent NAME.

    Only a side agent advises. What became of a subagent's or Core's own job is in the rows of its turn.
    """
    reason = job.get("reason")
    if job["state"] != _FAILED or reason in _SHOWN_ELSEWHERE or style != "side":
        return None
    if reason in frozenset(NotRun):
        words = _NOT_RUN_WORDS[NotRun(reason)]
        return ("status", name, words) if words else None
    failure = f"{name} recommendation not delivered"
    why = known_refusal(reason) if isinstance(reason, str) else None
    return ("error", failure, why) if why else ("error", "", failure)
