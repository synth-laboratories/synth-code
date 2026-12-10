"""Typed journal records for hosted artifacts: immutable revisions and their share history.

A publication is one immutable hosted revision. Its lineage is closed: the first revision
of a notebook in a run is a ``RootRevision``; every later one is a ``ChildRevision`` naming
the publication it supersedes. Share and revoke are journaled facts caused by the
publication, so a restarted daemon reads the same share state from the journal.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from enum import StrEnum
from typing import TypedDict

from .history import events
from .research_events import research_event

PUBLICATION_KIND = "artifacts.publication"
SHARE_KIND = "artifacts.share"
REVOKE_KIND = "artifacts.revoke"


class ArtifactRefusalCode(StrEnum):
    PUBLICATION_MISSING = "artifact_publication_missing"
    PUBLICATION_MALFORMED = "artifact_publication_malformed"
    BRIEF_CUSTODY_INVALID = "artifact_brief_custody_invalid"
    HOSTED_SIGN_IN_REQUIRED = "artifact_hosted_sign_in_required"
    SHARE_FACT_MALFORMED = "artifact_share_fact_malformed"
    # The selected publication is an older revision; only the current one can be shared.
    REVISION_STALE = "artifact_revision_stale"
    LIFECYCLE_STALE = "artifact_lifecycle_stale"
    LIFECYCLE_UNAVAILABLE = "artifact_lifecycle_unavailable"
    LIFECYCLE_RECEIPT_INVALID = "artifact_lifecycle_receipt_invalid"
    SOURCE_GRANT_REQUIRED = "artifact_source_grant_required"
    SOURCE_NOT_IN_WORKSPACE = "artifact_source_not_in_workspace"
    SOURCE_CITATION_INVALID = "artifact_source_citation_invalid"
    SOURCE_ACCESS_DENIED = "artifact_source_access_denied"
    SOURCE_REVALIDATION_UNAVAILABLE = "artifact_source_revalidation_unavailable"


class ArtifactRefusalPayload(TypedDict, total=False):
    code: str
    service: str
    stage: str
    detail: str
    hint: str


class ArtifactRefused(ValueError):
    service = "synth_code_artifacts"

    def __init__(
        self, code: ArtifactRefusalCode, stage: str, cause: str, *, hint: str | None = None
    ) -> None:
        self.code = code
        self.stage = stage
        self.cause = cause
        self.hint = hint
        suffix = f" ({hint})" if hint else ""
        super().__init__(f"{code.value}: {stage}: {cause}{suffix}")

    def payload(self) -> ArtifactRefusalPayload:
        payload: ArtifactRefusalPayload = {
            "code": self.code.value,
            "service": self.service,
            "stage": self.stage,
            "detail": self.cause,
        }
        if self.hint is not None:
            payload["hint"] = self.hint
        return payload


@dataclass(frozen=True)
class RootRevision:
    """The first published revision of this notebook in this run."""


@dataclass(frozen=True)
class ChildRevision:
    parent_seq: int
    parent_revision: str
    parent_sha256: str


Lineage = RootRevision | ChildRevision


@dataclass(frozen=True)
class PublicationRecord:
    notebook: str
    artifact: str
    revision: str
    sha256: str
    cursor: int
    lineage: Lineage

    def summary(self) -> str:
        parent = (
            None
            if isinstance(self.lineage, RootRevision)
            else {
                "seq": self.lineage.parent_seq,
                "revision": self.lineage.parent_revision,
                "sha256": self.lineage.parent_sha256,
            }
        )
        return json.dumps(
            {
                "notebook": self.notebook,
                "artifact": self.artifact,
                "revision": self.revision,
                "sha256": self.sha256,
                "cursor": self.cursor,
                "parent": parent,
            },
            sort_keys=True,
        )

    @classmethod
    def decode(cls, summary: str) -> PublicationRecord:
        try:
            raw = json.loads(summary)
            fields = {key: raw[key] for key in ("notebook", "artifact", "revision", "sha256")}
            cursor = raw["cursor"]
        except (json.JSONDecodeError, KeyError, TypeError) as error:
            raise ArtifactRefused(
                ArtifactRefusalCode.PUBLICATION_MALFORMED, "decode", repr(error)
            ) from error
        if not all(isinstance(value, str) and value for value in fields.values()) or (
            type(cursor) is not int
        ):
            raise ArtifactRefused(
                ArtifactRefusalCode.PUBLICATION_MALFORMED, "decode", "field types"
            )
        # Records written before SYN-6284 carry no "parent"; they are roots.
        parent = raw.get("parent")
        if parent is None:
            lineage: Lineage = RootRevision()
        elif (
            isinstance(parent, dict)
            and type(parent.get("seq")) is int
            and isinstance(parent.get("revision"), str)
            and isinstance(parent.get("sha256"), str)
        ):
            lineage = ChildRevision(parent["seq"], parent["revision"], parent["sha256"])
        else:
            raise ArtifactRefused(
                ArtifactRefusalCode.PUBLICATION_MALFORMED, "decode", "parent"
            )
        return cls(cursor=cursor, lineage=lineage, **fields)


@dataclass(frozen=True)
class JournaledPublication:
    seq: int
    record: PublicationRecord


class ShareState(StrEnum):
    UNSHARED = "unshared"
    SHARED = "shared"
    REVOKED = "revoked"


@dataclass(frozen=True)
class ShareFact:
    """One journaled share or revoke of a publication's org share."""

    publication_seq: int
    share_id: str
    scope: str
    url: str | None

    def summary(self) -> str:
        return json.dumps(
            {"share_id": self.share_id, "scope": self.scope, "url": self.url}, sort_keys=True
        )

    @classmethod
    def decode(cls, publication_seq: int, summary: str) -> ShareFact:
        try:
            raw = json.loads(summary)
            share_id, scope, url = raw["share_id"], raw["scope"], raw["url"]
        except (json.JSONDecodeError, KeyError, TypeError) as error:
            raise ArtifactRefused(
                ArtifactRefusalCode.SHARE_FACT_MALFORMED, "decode", repr(error)
            ) from error
        if not isinstance(share_id, str) or not isinstance(scope, str) or not (
            url is None or isinstance(url, str)
        ):
            raise ArtifactRefused(ArtifactRefusalCode.SHARE_FACT_MALFORMED, "decode", "types")
        return cls(publication_seq, share_id, scope, url)


@dataclass(frozen=True)
class ShareStatus:
    state: ShareState
    fact: ShareFact | None


def _run_rows(client):
    for raw in events(client):
        if raw["run"] == client.run:
            yield research_event(raw)


def publication_at(client, seq: int) -> JournaledPublication:
    for row in _run_rows(client):
        if row["seq"] == seq:
            if row["kind"] != PUBLICATION_KIND:
                break
            return JournaledPublication(seq, PublicationRecord.decode(row["payload"]["summary"]))
    raise ArtifactRefused(
        ArtifactRefusalCode.PUBLICATION_MISSING, "journal_read", f"no publication at {seq}"
    )


def latest_publication(client, notebook: str) -> JournaledPublication | None:
    """The newest publication of ``notebook`` in this run: the parent of the next revision."""
    latest = None
    for row in _run_rows(client):
        if row["kind"] == PUBLICATION_KIND:
            record = PublicationRecord.decode(row["payload"]["summary"])
            if record.notebook == notebook:
                latest = JournaledPublication(row["seq"], record)
    return latest


def lineage_after(parent: JournaledPublication | None) -> Lineage:
    if parent is None:
        return RootRevision()
    return ChildRevision(parent.seq, parent.record.revision, parent.record.sha256)


def share_status(client, publication_seq: int) -> ShareStatus:
    """Fold the journaled share/revoke facts caused by one publication; the last one wins."""
    status = ShareStatus(ShareState.UNSHARED, None)
    for row in _run_rows(client):
        if row["cause"] != publication_seq or row["kind"] not in (SHARE_KIND, REVOKE_KIND):
            continue
        fact = ShareFact.decode(publication_seq, row["payload"]["summary"])
        state = ShareState.SHARED if row["kind"] == SHARE_KIND else ShareState.REVOKED
        status = ShareStatus(state, fact)
    return status
