"""Workspace-scoped citations whose source access is revalidated on every read."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

from ..artifact_record import (
    ArtifactRefusalCode,
    ArtifactRefused,
    ShareState,
    publication_at,
    share_status,
)
from ..client import Client, bound_workspace
from ..hosted_client import HostedBindingInvalid, customer
from .entry import Entry, EntryId
from .paths import Scope, memory_home
from .store import ExpectAbsent, open_store

__all__ = ["SourceClassification", "cite", "retrieve"]

_STORE = "research-sources"


class SourceClassification(StrEnum):
    PERSONAL_PREFERENCE = "personal-preference"
    COMPANY_PRIORITY = "company-priority"


@dataclass(frozen=True, slots=True)
class _Citation:
    workspace_key: str
    notebook: str
    artifact: str
    revision: str
    sha256: str
    grant_sha256: str
    cited_at: str
    classification: str

    def receipt(self, citation_id: str, access: str) -> dict[str, str]:
        return {
            "citation_id": citation_id,
            "cited_at": self.cited_at,
            "classification": self.classification,
            "source_sha256": self.sha256,
            "access": access,
        }


def cite(
    client: Client, workspace: Path, seq: int, citation_id: str,
    classification: SourceClassification,
) -> dict[str, str]:
    """Record a dated citation once the workspace's journaled org grant resolves."""
    workspace = _require_workspace(client, workspace)
    entry_id = EntryId(citation_id)
    publication = publication_at(client, seq).record
    status = share_status(client, seq)
    if status.state is not ShareState.SHARED or status.fact is None or status.fact.scope != "org":
        raise ArtifactRefused(
            ArtifactRefusalCode.SOURCE_GRANT_REQUIRED, "journal_grant",
            "Share this publication with the organization before citing it.",
        )
    citation = _Citation(
        workspace_key=_sha256(str(workspace)),
        notebook=publication.notebook,
        artifact=publication.artifact,
        revision=publication.revision,
        sha256=publication.sha256,
        grant_sha256=_sha256(status.fact.share_id),
        cited_at=datetime.now(UTC).isoformat(timespec="seconds"),
        classification=classification.value,
    )
    _read_current(citation)
    store = open_store(memory_home(workspace), _STORE, owner=_STORE)
    receipt = store.write(
        Entry(entry_id, "hosted-source-citation", f"Hosted source ({classification.value})",
              json.dumps(asdict(citation), sort_keys=True)),
        ExpectAbsent(),
        scope=Scope.PROJECT,
    )
    return citation.receipt(citation_id, "permitted") | {"commit": str(receipt.commit)}


def retrieve(client: Client, workspace: Path, citation_id: str) -> dict[str, str]:
    """Resolve current cited bytes through the hosted grant; memory holds only metadata."""
    workspace = _require_workspace(client, workspace)
    store = open_store(memory_home(workspace), _STORE, owner=_STORE)
    entry = store.get(EntryId(citation_id), scope=Scope.PROJECT)
    if entry is None:
        raise _outside_workspace()
    try:
        citation = _Citation(**json.loads(entry.entry.body))
        SourceClassification(citation.classification)
        if entry.entry.kind != "hosted-source-citation" or not all(
            isinstance(value, str) and value for value in asdict(citation).values()
        ):
            raise ValueError("invalid citation fields")
    except (TypeError, ValueError) as error:
        raise ArtifactRefused(
            ArtifactRefusalCode.SOURCE_CITATION_INVALID, "citation_read",
            "This workspace citation has invalid metadata.",
        ) from error
    if citation.workspace_key != _sha256(str(workspace)):
        raise _outside_workspace()
    source = _read_current(citation)
    return citation.receipt(citation_id, "permitted") | {"content": source}


def _require_workspace(client: Client, workspace: Path) -> Path:
    workspace = workspace.resolve()
    if workspace != bound_workspace(client).resolve():
        raise _outside_workspace()
    return workspace


def _outside_workspace() -> ArtifactRefused:
    return ArtifactRefused(
        ArtifactRefusalCode.SOURCE_NOT_IN_WORKSPACE, "workspace_lookup",
        "The citation is unavailable in this workspace.",
    )


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _read_current(citation: _Citation) -> str:
    from synth_ai.errors import ForbiddenError, NotFoundError, SynthError, UnauthenticatedError

    denied = ArtifactRefused(
        ArtifactRefusalCode.SOURCE_ACCESS_DENIED, "hosted_grant",
        "The cited revision no longer has its authorized organization share.",
    )
    try:
        with customer() as sdk:
            artifact = sdk.artifacts.get_artifact(citation.artifact)
            grant = artifact.share
            if (
                artifact.artifact_id != citation.artifact
                or artifact.notebook_id != citation.notebook
                or grant is None
                or grant.revoked
                or str(grant.scope) != "org"
                or _sha256(grant.share_id) != citation.grant_sha256
            ):
                raise denied
            asset = sdk.artifacts.resolve_artifact_share(grant.share_id)
    except (ForbiddenError, NotFoundError, UnauthenticatedError) as error:
        raise denied from error
    except (HostedBindingInvalid, SynthError) as error:
        raise ArtifactRefused(
            ArtifactRefusalCode.SOURCE_REVALIDATION_UNAVAILABLE, "hosted_grant",
            "Could not verify the cited source's hosted access.",
        ) from error
    try:
        body = base64.b64decode(asset.content_b64, validate=True)
        if (
            asset.artifact_id != citation.artifact
            or asset.revision_id != citation.revision
            or asset.digest_sha256 != citation.sha256
            or hashlib.sha256(body).hexdigest() != citation.sha256
        ):
            raise denied
        return body.decode("utf-8")
    except (binascii.Error, UnicodeError) as error:
        raise ArtifactRefused(
            ArtifactRefusalCode.SOURCE_CITATION_INVALID, "hosted_content",
            "The hosted revision did not return valid text.",
        ) from error
