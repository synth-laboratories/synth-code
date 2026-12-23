"""Why the notebook refuses access: one code for each cause, with the sentence a person reads.

Actor: the owner, or an agent under the owner's grant. Operation: a read, a proposal or a change of a
grant. Resource: one notebook project and its owner store. Authority: the owner's grant. The sentences
are constants, so a refusal never carries a path, a note or a token.
"""

from __future__ import annotations

from enum import StrEnum

__all__ = ("AccessCode", "AccessError", "AccessKind")


class AccessKind(StrEnum):
    """What the caller can do about a refusal."""

    DENIED = "denied"
    STALE = "stale"
    LIMIT = "limit"
    INVALID = "invalid"
    PAUSED = "paused"


class AccessCode(StrEnum):
    ACTION_OUTSIDE_GRANT = "action_outside_grant"
    REVISION_OUTSIDE_GRANT = "revision_outside_grant"
    GRANT_UNKNOWN = "grant_unknown"
    GRANT_EXPIRED = "grant_expired"
    GRANT_REVOKED = "grant_revoked"
    OWNER_STORE_LINKED = "owner_store_linked"
    OWNER_STORE_IN_PROJECT = "owner_store_in_project"
    OWNER_STORE_NOT_PRIVATE = "owner_store_not_private"
    OWNER_STORE_FILE_UNSAFE = "owner_store_file_unsafe"
    BLOCK_UNAVAILABLE = "block_unavailable"
    EVIDENCE_UNAVAILABLE = "evidence_unavailable"
    SCRATCHPAD_UNAVAILABLE = "scratchpad_unavailable"
    SCRATCH_BLOCK_UNAVAILABLE = "scratch_block_unavailable"
    REVIEW_TARGET_UNAVAILABLE = "review_target_unavailable"
    COMPLETION_NEEDS_SCRATCHPAD = "completion_needs_scratchpad"
    FILE_PRIVATE = "file_private"
    FILE_UNAVAILABLE = "file_unavailable"
    REVIEW_NOT_PENDING = "review_not_pending"
    GRANT_BEHIND_PROJECT = "grant_behind_project"
    SELECTION_CHANGED = "selection_changed"
    PROJECT_CHANGED = "project_changed"
    SCRATCHPAD_CHANGED = "scratchpad_changed"
    EVENT_CONFLICT = "event_conflict"
    TEXT_TOO_LARGE = "text_too_large"
    SCRATCHPAD_BLOCKS_FULL = "scratchpad_blocks_full"
    SCRATCHPAD_HISTORY_FULL = "scratchpad_history_full"
    SCRATCHPAD_TOO_LARGE = "scratchpad_too_large"
    OWNER_STORE_FULL = "owner_store_full"
    REVIEW_HISTORY_FULL = "review_history_full"
    FIELD_INVALID = "field_invalid"
    ACTION_UNKNOWN = "action_unknown"
    GRANT_EMPTY = "grant_empty"
    FILE_NOT_TEXT = "file_not_text"
    AGENT_PAUSED = "agent_paused"


_MEANING: dict[AccessCode, tuple[AccessKind, str]] = {
    AccessCode.ACTION_OUTSIDE_GRANT: (AccessKind.DENIED, "The grant does not cover this action"),
    AccessCode.REVISION_OUTSIDE_GRANT: (AccessKind.DENIED, "The grant does not cover this older revision"),
    AccessCode.GRANT_UNKNOWN: (AccessKind.DENIED, "No such grant for this agent and project"),
    AccessCode.GRANT_EXPIRED: (AccessKind.DENIED, "The grant expired"),
    AccessCode.GRANT_REVOKED: (AccessKind.DENIED, "The grant was revoked"),
    AccessCode.OWNER_STORE_LINKED: (AccessKind.DENIED, "The owner folder is reached through a link"),
    AccessCode.OWNER_STORE_IN_PROJECT: (AccessKind.DENIED, "The owner folder overlaps the project"),
    AccessCode.OWNER_STORE_NOT_PRIVATE: (AccessKind.DENIED, "Other accounts can open the owner folder"),
    AccessCode.OWNER_STORE_FILE_UNSAFE: (AccessKind.DENIED, "The access database is not a private regular file"),
    AccessCode.BLOCK_UNAVAILABLE: (AccessKind.DENIED, "The note is not in this notebook"),
    AccessCode.EVIDENCE_UNAVAILABLE: (AccessKind.DENIED, "The evidence is missing or withdrawn"),
    AccessCode.SCRATCHPAD_UNAVAILABLE: (AccessKind.DENIED, "The scratchpad is not in this notebook"),
    AccessCode.SCRATCH_BLOCK_UNAVAILABLE: (AccessKind.DENIED, "The note is not in this scratchpad"),
    AccessCode.REVIEW_TARGET_UNAVAILABLE: (AccessKind.DENIED, "This target takes no review"),
    AccessCode.COMPLETION_NEEDS_SCRATCHPAD: (AccessKind.DENIED, "Only a scratchpad can be completed"),
    AccessCode.FILE_PRIVATE: (AccessKind.DENIED, "Hidden files are private"),
    AccessCode.FILE_UNAVAILABLE: (AccessKind.DENIED, "The file cannot be read safely"),
    AccessCode.REVIEW_NOT_PENDING: (AccessKind.STALE, "The review is missing or already decided"),
    AccessCode.GRANT_BEHIND_PROJECT: (AccessKind.STALE, "The notebook changed after the grant"),
    AccessCode.SELECTION_CHANGED: (AccessKind.STALE, "The notebook changed after the selection"),
    AccessCode.PROJECT_CHANGED: (AccessKind.STALE, "The notebook changed"),
    AccessCode.SCRATCHPAD_CHANGED: (AccessKind.STALE, "The scratchpad changed"),
    AccessCode.EVENT_CONFLICT: (AccessKind.STALE, "The same event was recorded with other content"),
    AccessCode.TEXT_TOO_LARGE: (AccessKind.LIMIT, "The text is too large for an agent"),
    AccessCode.SCRATCHPAD_BLOCKS_FULL: (AccessKind.LIMIT, "The scratchpad holds no more notes"),
    AccessCode.SCRATCHPAD_HISTORY_FULL: (AccessKind.LIMIT, "The scratchpad keeps no more revisions"),
    AccessCode.SCRATCHPAD_TOO_LARGE: (AccessKind.LIMIT, "The scratchpad is too large"),
    AccessCode.OWNER_STORE_FULL: (AccessKind.LIMIT, "The project has too many grants or scratchpads"),
    AccessCode.REVIEW_HISTORY_FULL: (AccessKind.LIMIT, "The review history is full"),
    AccessCode.FIELD_INVALID: (AccessKind.INVALID, "A field is missing or invalid"),
    AccessCode.ACTION_UNKNOWN: (AccessKind.INVALID, "The action is unknown"),
    AccessCode.GRANT_EMPTY: (AccessKind.INVALID, "A grant needs targets and permissions"),
    AccessCode.FILE_NOT_TEXT: (AccessKind.INVALID, "The file is not UTF-8 text"),
    AccessCode.AGENT_PAUSED: (AccessKind.PAUSED, "The agent is paused"),
}


class AccessError(ValueError):
    """A refusal with its own cause. ``field`` names a request field and never holds its value."""

    def __init__(self, code: AccessCode, *, field: str = "") -> None:
        self.code = code
        self.kind, meaning = _MEANING[code]
        self.explanation = f"{meaning}: {field}" if field else meaning
        super().__init__(f"{code}: {self.explanation}")
