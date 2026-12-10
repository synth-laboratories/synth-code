"""Stage a frozen cohort as a native, read-only Advisor draft."""

from __future__ import annotations

from . import cohort_selection as cohort
from .limits import LIMITS
from .session import validate_message
from .selection_provenance import PacketTargetKind, ProducerRef, SharedSelectionPacket

DIALECT = "advisor-cohort-draft"
SCHEMA = "synth.advisor-cohort-draft.v1"
VIEW = "advisor-draft"


def stage(client, args):
    from synth_glyph.privacy import require_shareable

    if client.viewer is not None:
        raise ValueError("Only the run owner may stage an Advisor draft")
    finding = cohort.load_frozen_finding(args["file"])
    selection = finding.selection
    if (
        not isinstance(selection, cohort.CohortSelection) or selection.run_id != client.run
        or selection.time_anchor.mode is not cohort.TimeAnchorMode.PINNED
        or finding.revision_sha256 != args["revision"]
    ):
        raise ValueError("Expected the exact run-scoped, pinned cohort finding")
    selected_rows = {row.join_key.as_tuple(): row for row in finding.contributors}
    selected_keys = tuple(member.as_tuple() for member in selection.members)
    if not selected_rows or not set(selected_rows) <= set(selected_keys):
        raise ValueError("Frozen contributor rows differ from their pinned selection")
    question = args["question"]
    validate_message(question)
    draft_id = cohort.canonical_digest({
        "run": client.run, "finding": finding.revision_sha256, "question": question,
    })
    source = f"advisor-{draft_id}"
    if len(selected_keys) > LIMITS.sim_output_evidence_refs_max:
        raise ValueError("Select a smaller cohort before drafting an Advisor question")
    # Validate all user-selected bytes before registering any persistent source.
    visible = {
        "audience": "advisor",
        "finding_revision_sha256": finding.revision_sha256,
        "aggregation": finding.definition.to_payload(),
        "coverage": finding.denominators.to_payload(),
        "selected_rows": [selected_rows[key].to_payload() for key in selected_keys if key in selected_rows],
        "missing_members": [member.to_payload() for member in selection.members
                            if member.as_tuple() not in selected_rows],
        "question": question,
    }
    started = client.send("start")
    packet = SharedSelectionPacket.create(
        packet_id=draft_id, run_id=client.run, source_id=selection.source_id,
        trial_id=finding.finding_id, facet=finding.definition.metric, target_kind=PacketTargetKind.COHORT,
        target=selection.to_payload(), time_anchor=selection.time_anchor, question=question,
        requested_by="owner", wake_event_seqs=(started["seq"],),
        producer_refs=tuple(ProducerRef(
            record_id=row.producer_record_id, revision_sha256=row.producer_revision_sha256,
            source_id=selection.source_id,
        ) for row in selected_rows.values()),
    )
    payload = {"schema": SCHEMA, "status": "draft", "packet": packet.to_payload(), **visible}
    raw = cohort.canonical_bytes(payload)
    require_shareable(raw, format="json")
    if len(raw) > LIMITS.paired_review_source_bytes_max:
        raise ValueError("Advisor draft exceeds the retained source byte limit")
    registered = client.send(
        "source.register", source=source, plugin="rex", dialect=DIALECT,
        dialect_version=1, schema_ref=SCHEMA, transport="push",
        bounds={"max_payload_bytes": LIMITS.paired_review_source_bytes_max},
        streams={}, views=[VIEW], facts={DIALECT: {"type": "object"}},
    )
    receipt = client.send(
        "source.fact", source=source, dialect=DIALECT, dialect_version=1,
        id=draft_id, kind=DIALECT, cause=registered["seq"],
        payload=payload,
    )
    return {"source": source, "view": VIEW, "seq": receipt["seq"],
            "packet_revision_sha256": packet.revision_sha256,
            "finding_revision_sha256": finding.revision_sha256, "status": "draft"}


def read(client, args):
    source, seq = args["source"], args["receipt"]
    if seq < 1:
        raise ValueError("Expected a positive draft receipt")
    rows = client.send("source.events", source=source, view_id=VIEW, after=seq - 1, limit=1)["events"]
    if len(rows) != 1 or rows[0]["kind"] != "source.fact" or rows[0]["seq"] != seq:
        raise ValueError("Unknown Advisor draft receipt")
    fact = rows[0]["payload"]
    payload = fact["payload"]
    packet = SharedSelectionPacket.from_payload(payload["packet"])
    if (
        fact["source"] != source or fact["kind"] != DIALECT or payload["schema"] != SCHEMA
        or payload["status"] != "draft" or payload["audience"] != "advisor" or packet.run_id != client.run
        or source != f"advisor-{packet.packet_id}"
        or packet.revision_sha256 != args["packet"]
    ):
        raise ValueError("Advisor draft receipt does not match the requested scope")
    return {"seq": seq, "draft": payload}
