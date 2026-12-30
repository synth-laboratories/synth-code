"""Publish an explicit, bounded evidence selection and verify its immutable revision."""

from __future__ import annotations

import base64
import hashlib
import json
import uuid

from .artifact_record import (
    PUBLICATION_KIND,
    REVOKE_KIND,
    SHARE_KIND,
    ArtifactRefusalCode,
    ArtifactRefused,
    ChildRevision,
    PublicationRecord,
    ShareFact,
    ShareState,
    latest_publication,
    lineage_after,
    publication_at,
    share_status,
)
from .history import events
from .hosted_client import customer
from .limits import LIMITS
from .report import report
from .research_events import research_event
from .share_check import Audience, Consent, Piece, ShareCode, ShareKind, ShareRefused, Sharing
from .share_check import require as require_share

_PAIR_IDENTITY = ("metric", "split", "baseline_hash", "candidate_hash")
_PAIR_FIELDS = (*_PAIR_IDENTITY, "seed", "baseline", "candidate", "disposition")
_PANEL_FIELDS = ("choice", "delta", "grade", "visual")
_BRIEF = "Glyph InsightBrief"
_COMPARISON_MAX = LIMITS.artifact_comparison_events_max
STALE_REVISION_HINT = "Publish the selected revision as a new artifact before sharing"


def _at_cursor(client, cursor):
    row = next(events(client, after=cursor - 1, until=cursor), None)
    if row is None or row["seq"] != cursor or row["run"] != client.run:
        return None
    return research_event(row)


def _selection(client, cursor):
    if type(cursor) is not int or cursor < 1:
        raise ValueError("A positive source cursor is required")
    panel = _at_cursor(client, cursor)
    if panel is None or panel["kind"] != "research.panel.revised":
        raise ValueError("Select a research panel revision")
    grade_cursor = panel["payload"].get("grade")
    if type(grade_cursor) is not int or not 0 < grade_cursor < cursor:
        raise ValueError("Missing public grade")
    grade = _at_cursor(client, grade_cursor)
    if grade is None or grade["kind"] != "experiment.paired_grade":
        raise ValueError("Missing public grade")
    pair = grade["payload"]["pair"]
    if pair["split"] != "public":
        raise ValueError("Missing public grade")
    selected = []
    for raw in events(client, until=grade_cursor):
        if raw["run"] != client.run:
            raise ValueError("Comparison event belongs to another run")
        row = research_event(raw)
        if row["kind"] != grade["kind"] or row["cause"] != grade["cause"]:
            continue
        data = row["payload"]
        if data.get("profile") == grade["payload"].get("profile") and all(
            data["pair"][key] == pair[key] for key in _PAIR_IDENTITY
        ):
            selected.append(
                {
                    "run": client.run,
                    "seq": row["seq"],
                    "kind": row["kind"],
                    "cause": None,
                    "payload": {
                        "pair": {key: data["pair"][key] for key in _PAIR_FIELDS}
                    },
                }
            )
            if len(selected) > _COMPARISON_MAX:
                raise ValueError("Selected comparison is too large")
    selected.append(
        {
            "run": client.run,
            "seq": cursor,
            "kind": panel["kind"],
            "cause": grade_cursor,
            "payload": {
                key: panel["payload"][key]
                for key in _PANEL_FIELDS
                if key in panel["payload"]
            },
        }
    )
    return selected, panel["payload"].get("summary")


def selected_events(client, cursor):
    selected, _ = _selection(client, cursor)
    return selected


def public_panel(client, cursor):
    selected = selected_events(client, cursor)
    content = report(selected)
    if len(content.encode()) > 256 * 1024:
        raise ValueError("Panel exceeds the hosted revision limit")
    return content


def panel_view(client, cursor, html=False):
    rows, summary = _selection(client, cursor)
    raw = report(rows)
    if html:
        return raw
    key = hashlib.sha256(raw.encode()).hexdigest()
    panel = rows[-1]["payload"]
    lines = [
        f"{client.run} · event {cursor} · {panel.get('visual') or 'paired_scores'}",
        f"SHA-256 {key}",
    ]
    for e in rows[:-1]:
        pair = e["payload"]["pair"]
        if panel.get("visual") == "measurement_status":
            lines.append(f"{pair['seed']}  {pair['disposition']}")
        else:
            show = lambda v: "not scored" if v is None else f"{v:g}"
            lines.append(
                f"{pair['seed']}  {show(pair['baseline'])} → {show(pair['candidate'])}  {pair['disposition']}"
            )
    if summary:
        lines.append(summary)
    return "\n".join(lines)


def publish(client, notebook, cursor, consent: Consent):
    return publish_content(client, notebook, cursor, public_panel(client, cursor), "Paired research evidence", consent)


def publish_brief(client, notebook, cursor, consent: Consent):
    """Publish the exact retained brief selected by an owner-only native receipt."""
    from synth_ai.auth import status

    from .brief_store import BriefStore
    from .hosted_client import HostedRoute, hosted_route

    if client.viewer is not None:
        raise ArtifactRefused(ArtifactRefusalCode.BRIEF_CUSTODY_INVALID, "select_brief", "owner_required")
    if not notebook or notebook != notebook.strip() or any(not char.isprintable() for char in notebook):
        raise ArtifactRefused(ArtifactRefusalCode.BRIEF_CUSTODY_INVALID, "select_brief", "notebook_required")
    try:
        event = client.event(cursor)
        intent = event["payload"]
        selected = intent["receipt"]
        if (
            event["kind"] != "glyph.view_intent.resolved"
            or intent["run_id"] != client.run
            or intent["action"] != "export_brief"
            or intent["outcome"] != "dispatched"
        ):
            raise ValueError("not an exported brief")
        stored, brief = BriefStore(client.state / "glyph-briefs").get_by_id(selected["brief_id"])
        if brief.brief_id != intent["intent_id"] or brief.proof_sha256 != selected["brief_sha256"]:
            raise ValueError("brief proof differs from native custody")
    except (KeyError, OSError, ValueError) as error:
        raise ArtifactRefused(
            ArtifactRefusalCode.BRIEF_CUSTODY_INVALID, "select_brief", "retained_export_required"
        ) from error
    if hosted_route() is HostedRoute.SIGNED_IN and not status().authenticated:
        raise ArtifactRefused(
            ArtifactRefusalCode.HOSTED_SIGN_IN_REQUIRED, "authorize_brief", "signed_in_customer_required"
        )
    content = brief.canonical_bytes.decode("utf-8")
    _agree(client, consent, notebook, cursor, content, _BRIEF, None, "markdown", ShareKind.PUBLISH)
    approval = json.dumps(
        {
            "action": "publish_insight_brief",
            "notebook": notebook,
            "brief_id": brief.brief_id,
            "proof_sha256": stored.proof_sha256,
            "content_sha256": stored.content_sha256,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    approval_id = "glyph-brief-approval-" + hashlib.sha256(approval.encode()).hexdigest()
    decision = client.send("record", id=approval_id, kind="core.decision", cause=cursor, summary=approval)
    approved = client.event(decision["seq"])
    if (
        approved["kind"] != "source.fact"
        or approved["actor_ref"] != {"kind": "owner"}
        or approved["cause"] != cursor
        or approved["payload"].get("kind") != "research.decision.recorded"
        or approved["payload"].get("payload", {}).get("summary") != approval
    ):
        raise ArtifactRefused(ArtifactRefusalCode.BRIEF_CUSTODY_INVALID, "authorize_brief", "owner_approval_mismatch")
    return _publish(client, notebook, approved["seq"], content, _BRIEF, None, "markdown") | {"brief_id": brief.brief_id, "brief_proof_sha256": stored.proof_sha256}


def publish_content(client, notebook, cursor, content: str, description: str, consent: Consent, *, kind="html", title=None,
                    shared_as: ShareKind = ShareKind.PUBLISH):
    """Publish ``content`` as one immutable hosted revision and journal it (cause = cursor), once the person agreed to it.

    The journal record links the newest earlier publication of ``notebook`` as its parent.
    """
    _agree(client, consent, notebook, cursor, content, description, title, kind, shared_as)
    return _publish(client, notebook, cursor, content, description, title, kind)


def _heading(client, cursor, title):
    return title or f"Run {client.run} · {cursor}"


def _agree(client, consent: Consent, notebook, cursor, content: str, description: str, title, kind, shared_as: ShareKind) -> None:
    """Return when the person agreed to send exactly this. The service gives a page to whoever holds a key of the
    organization, so that is who can see it before it is shared too."""
    _owner(client)
    details = "\n".join((f"Notebook: {notebook}", f"Title: {_heading(client, cursor, title)}", f"Description: {description}"))
    require_share(Sharing(shared_as, consent.project, Audience.ORGANIZATION, notebook,
                          (Piece("details", details.encode()), Piece(f"page.{kind}", content.encode()))), consent.answer)


def _owner(client) -> None:
    if client.viewer is not None:
        raise ShareRefused(ShareCode.NEEDS_PERSON, "share_approval", "only the owner's own window can share")


def _publish(client, notebook, cursor, content: str, description: str, title, kind):
    digest = hashlib.sha256(content.encode()).hexdigest()
    key = str(
        uuid.uuid5(
            uuid.NAMESPACE_URL, f"synth-code/{notebook}/{client.run}/{cursor}/{digest}"
        )
    )
    latest = latest_publication(client, notebook)
    with customer() as sdk:
        parent = latest if kind == "markdown" else None
        while parent is not None:
            prior = parent.record
            if prior.cursor == cursor and prior.sha256 == digest:
                verify(sdk, prior, content.encode())
                return json.loads(prior.summary()) | {"seq": parent.seq}
            lineage = prior.lineage
            if not isinstance(lineage, ChildRevision):
                break
            if lineage.parent_seq >= parent.seq:
                raise ArtifactRefused(
                    ArtifactRefusalCode.PUBLICATION_MALFORMED, "journal_read", "invalid_parent_sequence"
                )
            parent = publication_at(client, lineage.parent_seq)
        artifact = sdk.artifacts.create_artifact(
            notebook,
            _heading(client, cursor, title),
            kind,
            content,
            description,
            idempotency_key=key,
        )
        revision = next(
            (r for r in artifact.revisions if r.digest_sha256 == digest), None
        )
        if artifact.notebook_id != notebook or revision is None:
            raise ValueError("Hosted revision does not match the selected panel")
        record = PublicationRecord(
            notebook=notebook,
            artifact=artifact.artifact_id,
            revision=revision.revision_id,
            sha256=digest,
            cursor=cursor,
            lineage=lineage_after(latest),
        )
        verify(sdk, record, content.encode())
    summary = record.summary()
    receipt = client.send("record", id=key, kind=PUBLICATION_KIND, cause=cursor, summary=summary)
    return json.loads(summary) | receipt


def verify(sdk, record: PublicationRecord, expected=None):
    body = sdk.artifacts.get_artifact_bytes(
        record.artifact,
        revision_id=record.revision,
        digest_sha256=record.sha256,
    )
    if hashlib.sha256(body).hexdigest() != record.sha256 or (
        expected is not None and body != expected
    ):
        raise ValueError("Hosted panel byte mismatch")
    return body


def fetch(client, seq):
    record = publication_at(client, seq).record
    with customer() as sdk:
        return verify(sdk, record).decode()


def set_archived(client, seq: int, *, archived: bool) -> dict:
    """Condition a catalog change on the owning run's exact hosted publication."""
    from synth_ai.errors import ConflictError, NotFoundError

    record = publication_at(client, seq).record
    with customer() as sdk:
        read = getattr(sdk.artifacts, "get_artifact_lifecycle", None)
        change = getattr(sdk.artifacts, "set_artifact_lifecycle", None)
        if not callable(read) or not callable(change):
            raise ArtifactRefused(
                ArtifactRefusalCode.LIFECYCLE_UNAVAILABLE,
                "artifact_lifecycle",
                "The installed Synth SDK does not expose hosted archive and restore",
            )
        try:
            current = read(record.artifact)
            if current.artifact_id != record.artifact:
                raise ArtifactRefused(
                    ArtifactRefusalCode.LIFECYCLE_RECEIPT_INVALID,
                    "artifact_lifecycle",
                    "Hosted lifecycle belongs to a different artifact",
                )
            if (current.revision_id, current.digest_sha256) != (record.revision, record.sha256):
                raise ArtifactRefused(
                    ArtifactRefusalCode.REVISION_STALE,
                    "artifact_lifecycle",
                    "Select the current hosted publication before changing its catalog state",
                )
            updated = change(
                record.artifact,
                revision_id=record.revision,
                expected_generation=current.generation,
                archived=archived,
            )
        except NotFoundError as refusal:
            if refusal.code == "route_not_found":
                raise ArtifactRefused(
                    ArtifactRefusalCode.LIFECYCLE_UNAVAILABLE,
                    "artifact_lifecycle",
                    "The hosted service has no artifact lifecycle route",
                ) from refusal
            if refusal.code != "artifact_not_found":
                raise
            raise ArtifactRefused(
                ArtifactRefusalCode.PUBLICATION_MISSING,
                "artifact_lifecycle",
                "The selected hosted artifact is unavailable in this scope",
            ) from refusal
        except ConflictError as refusal:
            if refusal.code not in (ArtifactRefusalCode.REVISION_STALE, ArtifactRefusalCode.LIFECYCLE_STALE):
                raise
            raise ArtifactRefused(
                ArtifactRefusalCode(refusal.code),
                "artifact_lifecycle",
                "The hosted revision or catalog state changed before the transition",
                hint="Read the current publication and retry explicitly",
            ) from refusal
    generation = current.generation + (current.archived is not archived)
    if (
        (updated.artifact_id, updated.revision_id, updated.digest_sha256)
        != (record.artifact, record.revision, record.sha256)
        or updated.archived is not archived
        or updated.generation != generation
    ):
        raise ArtifactRefused(
            ArtifactRefusalCode.LIFECYCLE_RECEIPT_INVALID,
            "artifact_lifecycle",
            "Hosted lifecycle receipt differs from the requested transition",
        )
    return updated.model_dump(mode="json")


def share(client, seq, consent: Consent | None = None, *, revoke=False):
    """Grant or revoke the org share of one publication and journal the change. A grant needs the person's consent.

    The journaled ``artifacts.share``/``artifacts.revoke`` fact (cause = the publication) is
    what a restarted daemon reads back through ``share_status``.
    """
    record = publication_at(client, seq).record
    journaled = share_status(client, seq)
    with customer() as sdk:
        artifact = sdk.artifacts.get_artifact(record.artifact)
        selected = next(
            (
                rev
                for rev in artifact.revisions
                if rev.revision_id == record.revision and rev.digest_sha256 == record.sha256
            ),
            None,
        )
        if artifact.notebook_id != record.notebook or selected is None:
            raise ValueError("Scoped artifact revision unavailable")
        if revoke:
            if artifact.share and not artifact.share.revoked:
                grant = sdk.artifacts.revoke_artifact_share(
                    artifact.artifact_id, share_id=artifact.share.share_id
                )
                fact = ShareFact(seq, grant.share_id, str(grant.scope), None)
            elif journaled.state is ShareState.SHARED and journaled.fact is not None:
                # Revoked out of band: record it so the journal matches the hosted state.
                fact = ShareFact(seq, journaled.fact.share_id, journaled.fact.scope, None)
            else:
                return {"scope": "org", "revoked": True, "url": None}
            kind, revoked = REVOKE_KIND, True
        else:
            _owner(client)
            if consent is None:
                raise ShareRefused(ShareCode.NEEDS_PERSON, "share_approval", "only a person can share")
            body = verify(sdk, record)
            require_share(Sharing(ShareKind.SHARE, consent.project, Audience.ORGANIZATION, record.notebook,
                                  (Piece("page", body),)), consent.answer)
            grant = _verified_share(sdk, artifact, selected, record)
            fact = ShareFact(seq, grant.share_id, str(grant.scope), grant.url)
            kind, revoked = SHARE_KIND, grant.revoked
    if journaled.state is not (
        ShareState.REVOKED if kind == REVOKE_KIND else ShareState.SHARED
    ) or journaled.fact != fact:
        client.send(
            "record",
            id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"synth-code/{kind}/{seq}/{fact.share_id}")),
            kind=kind,
            cause=seq,
            summary=fact.summary(),
        )
    return {"scope": fact.scope, "revoked": revoked, "url": fact.url}


def _verified_share(sdk, artifact, selected, record):
    """Return an org share that resolves to the selected revision's exact bytes.

    An existing share is reused only when it still resolves to those bytes. A new
    share is minted only for the current revision; one that does not resolve is
    revoked and refused rather than handed out.
    """
    from synth_ai.errors import NotFoundError

    def resolves(grant):
        try:
            asset = sdk.artifacts.resolve_artifact_share(grant.share_id)
        except NotFoundError:
            return False
        return (
            asset.artifact_id == artifact.artifact_id
            and asset.revision_id == record.revision
            and asset.digest_sha256 == record.sha256
            and hashlib.sha256(
                base64.b64decode(asset.content_b64, validate=True)
            ).hexdigest()
            == record.sha256
        )

    previous = artifact.share
    if (
        previous
        and not previous.revoked
        and str(previous.scope) == "org"
        and resolves(previous)
    ):
        return previous
    if selected.revision != artifact.current_revision:
        raise ArtifactRefused(
            ArtifactRefusalCode.REVISION_STALE,
            "share_select_revision",
            f"revision {selected.revision} is not current revision {artifact.current_revision}",
            hint=STALE_REVISION_HINT,
        )
    previous_id = previous.share_id if previous else "first"
    key = str(
        uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"{artifact.artifact_id}/{record.revision}/verified-org/{previous_id}",
        )
    )
    grant = sdk.artifacts.share_artifact(
        artifact.artifact_id, scope="org", idempotency_key=key
    )
    if grant.revoked or not resolves(grant):
        if not grant.revoked and grant.share_id != previous_id:
            sdk.artifacts.revoke_artifact_share(
                artifact.artifact_id, share_id=grant.share_id
            )
        raise ValueError("Share did not resolve the published revision")
    return grant
