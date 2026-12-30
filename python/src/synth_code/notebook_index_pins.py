"""What may be shown, given to an agent or exported from a pinned Index citation.

Every reader passes the account that is signed in now, or why that is not known. Nothing here
reaches the network: a reader that does not know the account gets the reference and no text.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from .notebook_index_bridge import (
    IndexAudienceScope,
    PinnedIndexCitation,
    list_pinned_index_citations,
    update_pin_custody,
)
from .notebook_index_custody import (
    AccountGap,
    PinAccess,
    PinCustody,
    PinReader,
    PinRetention,
    UnknownAccount,
)
from .notebook_project import NotebookProject

__all__ = (
    "PinExport", "PinView", "Withheld", "account_matters", "export_pins", "record_access", "record_withheld",
    "release_pin", "view_pin", "view_pins",
)

_PUBLIC = frozenset({IndexAudienceScope.PUBLIC, IndexAudienceScope.PUBLIC_REVIEWED})


class Withheld(StrEnum):
    """Why the text of a pin is not shown."""

    REVOKED = "revoked"
    ACCOUNT_UNKNOWN = "account_unknown"
    UNCONFIRMED = "unconfirmed"
    OTHER_ACCOUNT = "other_account"
    NOT_KEPT = "not_kept"


_WHY = {
    Withheld.REVOKED: "access to this source was revoked",
    Withheld.ACCOUNT_UNKNOWN: "no Synth account is signed in, or it could not be checked",
    Withheld.UNCONFIRMED: "access was not confirmed since this was pinned",
    Withheld.OTHER_ACCOUNT: "this was pinned with another Synth account",
    Withheld.NOT_KEPT: "the source gave no permission to keep its text here",
}


@dataclass(frozen=True, slots=True)
class PinView:
    """One pin as this account may see it. The private fields are ``None`` while it is withheld."""

    pin_id: str
    anchor_block_id: str | None
    contribution_id: str
    revision_id: str
    revision_digest_sha256: str
    audience_scope: str
    restricted: bool
    released: bool
    withheld: Withheld | None
    title: str | None
    excerpt: str | None
    asset_id: str | None
    clickable_uri: str | None
    gap: AccountGap | None = None

    @property
    def readable(self) -> bool:
        """This account may read the source, also when no text was kept."""
        return self.withheld in (None, Withheld.NOT_KEPT)

    @property
    def why(self) -> str | None:
        if self.withheld is Withheld.ACCOUNT_UNKNOWN and self.gap is not None:
            return self.gap.why
        return None if self.withheld is None else _WHY[self.withheld]

    @property
    def reference(self) -> str:
        return f"{self.contribution_id} revision {self.revision_id} sha256 {self.revision_digest_sha256}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "pin_id": self.pin_id, "anchor_block_id": self.anchor_block_id,
            "contribution_id": self.contribution_id, "revision_id": self.revision_id,
            "revision_digest_sha256": self.revision_digest_sha256, "audience_scope": self.audience_scope,
            "restricted": self.restricted, "released": self.released,
            "withheld": None if self.withheld is None else self.withheld.value, "why": self.why,
            "title": self.title, "excerpt": self.excerpt, "asset_id": self.asset_id, "clickable_uri": self.clickable_uri,
        }


@dataclass(frozen=True, slots=True)
class PinExport:
    """What leaves with an export, and what the export says was left out."""

    citations: tuple[dict[str, str], ...]
    omissions: tuple[dict[str, str], ...]


def _withheld(pin: PinnedIndexCitation, account: PinReader) -> Withheld | None:
    custody = pin.custody
    if custody.access is PinAccess.REVOKED:
        return Withheld.REVOKED
    if not isinstance(account, str):
        return Withheld.ACCOUNT_UNKNOWN
    if custody.access is not PinAccess.CONFIRMED:
        return Withheld.UNCONFIRMED
    if custody.account != account:
        return Withheld.OTHER_ACCOUNT
    if custody.retention is PinRetention.NOT_PERMITTED:
        return Withheld.NOT_KEPT
    return None


def view_pin(pin: PinnedIndexCitation, account: PinReader) -> PinView:
    withheld = _withheld(pin, account)
    readable = withheld in (None, Withheld.NOT_KEPT)
    return PinView(
        pin_id=pin.pin_id,
        anchor_block_id=pin.anchor_block_id,
        contribution_id=pin.contribution_id,
        revision_id=pin.revision_id,
        revision_digest_sha256=pin.revision_digest_sha256,
        audience_scope=pin.audience_scope.value,
        restricted=pin.audience_scope not in _PUBLIC,
        released=pin.custody.released_at is not None,
        withheld=withheld,
        title=pin.title if withheld is None else None,
        excerpt=pin.excerpt if withheld is None else None,
        asset_id=pin.asset_id if readable else None,
        clickable_uri=pin.clickable_uri if readable else None,
        gap=account.gap if isinstance(account, UnknownAccount) else None,
    )


def view_pins(project: NotebookProject, account: PinReader) -> tuple[PinView, ...]:
    """Every pin of the notebook. Reading them starts no job, costs nothing and fetches nothing."""
    return tuple(view_pin(pin, account) for pin in list_pinned_index_citations(project))


def account_matters(project: NotebookProject) -> bool:
    """Whether any pin could show more to its own account. A revoked pin shows nothing to anyone."""
    return any(pin.custody.access is not PinAccess.REVOKED for pin in list_pinned_index_citations(project))


def record_access(
    project: NotebookProject, account: str, seen: Mapping[tuple[str, str, str], PinAccess]
) -> int:
    """Save what Synth Index just said to ``account`` about exact revisions. Returns the pins changed.

    A pin of another account keeps its state. A pin from before accounts were saved becomes this one's.
    """
    return _record(project, account, lambda pin: seen.get((pin.contribution_id, pin.revision_id, pin.revision_digest_sha256)))


def record_withheld(project: NotebookProject, account: str, revisions: Collection[tuple[str, str]]) -> int:
    """Save that Synth Index withholds these revisions from ``account`` now. Returns the pins changed.

    It names each by contribution and revision, without a digest.
    """
    return _record(
        project, account, lambda pin: PinAccess.REVOKED if (pin.contribution_id, pin.revision_id) in revisions else None
    )


def _record(
    project: NotebookProject, account: str, said: Callable[[PinnedIndexCitation], PinAccess | None]
) -> int:
    def change(pin: PinnedIndexCitation) -> PinCustody:
        access = said(pin)
        if access is None or pin.custody.account not in (None, account):
            return pin.custody
        # An approval given before a revocation does not come back with the access.
        released = None if access is PinAccess.REVOKED else pin.custody.released_at
        return replace(pin.custody, account=account, access=access, released_at=released)

    return update_pin_custody(project, change)


def release_pin(project: NotebookProject, pin_id: str, account: PinReader) -> bool:
    """Record the owner's approval to export one restricted pin. Only its own account can release it."""

    def change(pin: PinnedIndexCitation) -> PinCustody:
        if pin.pin_id != pin_id or not view_pin(pin, account).readable:
            return pin.custody
        return replace(pin.custody, released_at=datetime.now(UTC).isoformat())

    return update_pin_custody(project, change) == 1


def export_pins(project: NotebookProject, block_ids: Collection[str], account: PinReader) -> PinExport:
    """The pins of the exported notes that may leave, and one omission for each thing that may not."""
    citations: list[dict[str, str]] = []
    omissions: list[dict[str, str]] = []
    for view in view_pins(project, account):
        if view.anchor_block_id not in block_ids:
            continue
        omission = "index-" + hashlib.sha256(view.pin_id.encode()).hexdigest()[:32]
        if view.withheld is Withheld.REVOKED or (view.restricted and not (view.released and view.readable)):
            # The reason names neither the source nor why it is private.
            omissions.append({"id": omission, "reason": "an Index citation of this note may not be released"})
            continue
        entry = {
            "contribution_id": view.contribution_id,
            "revision_id": view.revision_id,
            "revision_digest_sha256": view.revision_digest_sha256,
        }
        if view.excerpt:
            entry |= {"title": view.title or "", "excerpt": view.excerpt}
        else:
            omissions.append({"id": omission, "reason": "the text of an Index citation is not included"})
        citations.append(entry)
    return PinExport(tuple(citations), tuple(omissions))
