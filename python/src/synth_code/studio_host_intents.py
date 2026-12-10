"""Owner custody for the intent keys in a hosted read-only Glyph Studio pane."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shlex
from datetime import datetime

from . import rex_view
from .blobs import read_blob
from .brief_store import BriefStore, to_memory_research_entry
from .paste_blob import BlobPart, upload_blob
from .view_intent import (
    CustodyContext,
    IntentAction,
    IntentTarget,
    ViewIntent,
    ViewIntentRouter,
    build_handoff_packet,
    compute_intent_idempotency_key,
)

HOTKEYS = {
    "a": IntentAction.ASK_AGENT,
    "b": IntentAction.EXPORT_BRIEF,
    "p": IntentAction.RECORD_PRESSURE,
    "f": IntentAction.FORK_FROM_STATE,
}


def begin(client, workspace_id, panel, revision, evidence, action):
    active_turn = None
    if action is IntentAction.ASK_AGENT:
        core_turns = [
            turn["turn"]
            for turn in client.snapshot()["active_turns"]
            if turn["payload"].get("role") == "core" and turn.get("turn")
        ]
        if len(core_turns) == 1:
            active_turn = core_turns[0]
            evidence = evidence | {"handoff_turn": active_turn}
    session = hashlib.sha256(
        f"{workspace_id}:{client.run}:{panel}:{evidence['event_id']}:{revision}:{active_turn or ''}".encode()
        if action is IntentAction.ASK_AGENT
        else f"{workspace_id}:{client.run}:{panel}:{evidence['event_id']}:{revision}".encode()
    ).hexdigest()
    target = IntentTarget(
        run_id=client.run,
        attempt_id=evidence["attempt_id"],
        state_id=evidence["state_id"] or "",
        step_index=evidence["step"],
        checkpoint_sha256=evidence.get("fork_quote", {}).get("quote", {}).get("checkpoint_sha256", ""),
    )
    key = compute_intent_idempotency_key(session, action, target)
    intent = ViewIntent.create(
        session_id=session,
        action=action,
        target=target,
        intent_id=f"hosted-{key}",
        workspace_id=workspace_id,
        source_revision=revision,
        payload=evidence,
    )
    context = CustodyContext(workspace_id, session, revision)
    fact = rex_view.record_view_intent(client, intent, panel_id=panel)
    if fact["idempotency_key"] != key or fact["intent_id"] != intent.intent_id:
        raise ValueError("hosted_intent_native_receipt_mismatch")
    return intent, context, fact


def _approval(client, fact):
    digest = hashlib.sha256(
        f"glyph-view-intent-approval-v1:{fact['payload_sha256']}:{fact['seq']}".encode()
    ).hexdigest()
    decision = client.send(
        "record",
        id=f"glyph-approval-{digest}",
        kind="core.decision",
        cause=fact["seq"],
        summary=digest,
    )
    return {"approval_digest": digest, "approval_seq": decision["seq"]}


def pressure_frame(root, db_path, evidence):
    from uuid import UUID

    from synth_glyph.artifacts import ArtifactFetcher, ArtifactPayload, ArtifactRef
    from synth_glyph.studio.store import StoreError, query_readonly_sql

    try:
        rows = query_readonly_sql(
            db_path,
            """SELECT artifact_sha256, artifact_relative_path FROM milestones
               WHERE event_id = ? AND is_superseded = 0
                 AND (audience IS NULL OR audience = 'optimizer')
                 AND (leaks_ground_truth IS NULL OR leaks_ground_truth = 0)""",
            (str(UUID(evidence["event_id"])),),
            max_rows=2,
        ).rows
        if len(rows) != 1:
            return None
        digest, relative = rows[0]
        ref = ArtifactRef(digest, relative, media_type="image/png")
        frame = ArtifactFetcher(root).fetch(ref, verify_privacy=True)
        if isinstance(frame, ArtifactPayload):
            return {"sha256": frame.content_sha256, "relative_path": relative}
    except (OSError, ValueError, StoreError):
        return None
    return None


def _record_pressure(client, workspace, root, db_path, intent, approval):
    from synth_code_plugins.pressure.book import PressureBook
    from synth_code_plugins.pressure.records import FeedbackKind, FeedbackScope, PressureRecord

    from .memory import Scope, memory_home, open_store
    from .plugin_commands import run as plugin_command

    frame = pressure_frame(root, db_path, intent.payload)
    if frame is None or frame != intent.payload.get("pressure_frame"):
        raise ValueError("pressure_frame_changed")
    if not plugin_command(client, workspace, plugin_action="status", pack="pressure")["enabled"]:
        raise ValueError("pressure_disabled")
    home = memory_home(workspace)
    if home.root.resolve().is_relative_to(root.resolve()):
        raise ValueError("pressure_destination_inside_producer")
    record = PressureRecord(
        FeedbackKind.LEARNING,
        f"Glyph milestone {intent.payload['milestone']}",
        "\n".join((
            f"Native run {client.run}, ViewIntent {intent.intent_id}.",
            f"Owner approval event {approval['approval_seq']}.",
            f"Milestone event {intent.payload['event_id']} at step {intent.payload['step']}.",
            f"Frame SHA-256 {frame['sha256']}.",
        )),
        ("glyph", "milestone"),
    )
    entry = record.entry()
    store = open_store(home, "pressure", owner="pressure")
    existing = store.get(entry.id, scope=Scope.PROJECT)
    if existing is None:
        PressureBook(home).record(record, FeedbackScope.PROJECT)
        existing = store.get(entry.id, scope=Scope.PROJECT)
    if (
        existing is None or existing.entry != entry
        or existing.scope is not Scope.PROJECT or not existing.commit
    ):
        raise ValueError("pressure_receipt_mismatch")
    return {
        "pressure_record_id": str(entry.id),
        "pressure_entry": existing.key,
        "pressure_commit": str(existing.commit),
        "frame_sha256": frame["sha256"],
    }


def _save_brief(client, workspace, panel, root, db_path, intent, fact):
    from synth_glyph.brief import (
        Audience,
        AuthorKind,
        BriefAuthor,
        BriefClaim,
        BriefCoverage,
        BriefSource,
        EvidenceKind,
        EvidenceRef,
        InsightBrief,
        PinnedCursor,
        hash_query_result,
    )
    from synth_glyph.index import inspect_run_dir, resolve_run_db_relative_path
    from synth_glyph.studio.store import query_readonly_sql

    from .memory import MemoryRefusal

    indexed = inspect_run_dir(root)
    if (root / resolve_run_db_relative_path(root)).resolve() != db_path.resolve():
        raise ValueError("brief_source_database_mismatch")
    evidence = intent.payload
    # The event ID is canonical UUID text from the visible, privacy-filtered milestone fold.
    from uuid import UUID

    event_id = str(UUID(evidence["event_id"]))
    query = (
        "SELECT event_id, attempt_id, milestone_name, step_index, state_id FROM milestones "
        f"WHERE event_id = '{event_id}' AND is_superseded = 0 "
        "AND (audience IS NULL OR audience = 'optimizer') "
        "AND (leaks_ground_truth IS NULL OR leaks_ground_truth = 0)"
    )
    result = query_readonly_sql(db_path, query, max_rows=2)
    if list(result.rows) != [
        (
            event_id,
            evidence["attempt_id"],
            evidence["milestone"],
            evidence["step"],
            evidence["state_id"],
        )
    ]:
        raise ValueError("brief_source_evidence_changed")
    source = BriefSource(
        indexed.run_id,
        indexed.source_sha256,
        BriefCoverage(
            indexed.planned, indexed.ended, indexed.judged, indexed.unavailable
        ),
        indexed.cost_usd_micros,
        indexed.cost_basis,
        manifest_sha256=indexed.manifest_sha256,
        stream_sha256=indexed.stream_sha256,
        engine_sha256=indexed.engine_sha256,
        restore_semantics=indexed.restore_semantics,
        model_requested=indexed.model_requested,
        model_returned=indexed.model_returned,
    )
    title = f"Milestone {evidence['milestone']}"
    item = EvidenceRef(
        "milestone",
        source.run_id,
        source.source_sha256,
        EvidenceKind.TABLE_ROW,
        "count",
        "steps",
        evidence["step"],
        table="milestones",
        event_id=event_id,
        column="step_index",
        finality="provisional",
    )
    cursor = PinnedCursor(
        attempt_id=intent.target.attempt_id,
        state_id=intent.target.state_id or None,
        step=evidence["step"],
        panel_id=panel,
    )
    claim = BriefClaim(
        "milestone",
        f"{title} at step {evidence['step']}.",
        query,
        hash_query_result(result.columns, result.rows),
        cursor,
        (item,),
        Audience.OPTIMIZER,
        finality="provisional",
    )
    at = datetime.fromisoformat(client.event(fact["seq"])["at"])
    brief = InsightBrief(
        intent.intent_id,
        title,
        int(at.timestamp() * 1_000_000_000),
        BriefAuthor(AuthorKind.HUMAN, "owner"),
        (source,),
        (claim,),
        f"glyph open {shlex.quote(root.name)} --rex",
        Audience.OPTIMIZER,
    )
    investigation = f"glyph-{hashlib.sha256(client.run.encode()).hexdigest()[:24]}"
    store = BriefStore(client.state / "glyph-briefs", sealed_run_dirs=(root,))
    indexed_receipt = store.put(brief.to_dict(), investigation=investigation)
    retained, parsed = store.get_by_id(indexed_receipt.brief_id)
    local = {
        "brief_sha256": parsed.proof_sha256,
        "brief_id": parsed.brief_id,
        "artifactory": "not_published",
    }
    try:
        return local | _persist_memory(
            workspace, root, investigation, retained, parsed, at
        )
    except (OSError, ValueError, MemoryRefusal):
        return local | {"memory_status": "unavailable"}


def _persist_memory(workspace, root, investigation, retained, parsed, at):
    from .memory import Entry, EntryId, ExpectAbsent, Scope, memory_home, open_store
    from .memory.research import append_log

    memory = to_memory_research_entry(retained, parsed, investigation=investigation)
    home = memory_home(workspace)
    if home.root.resolve().is_relative_to(root.resolve()):
        raise ValueError("brief_memory_destination_inside_producer")
    research = open_store(home, "research", owner="research", folder=investigation)
    entry = Entry(
        EntryId(memory.entry_id), memory.kind, memory.title, memory.body, memory.tags
    )
    existing = research.get(entry.id, scope=Scope.PROJECT)
    if existing is None:
        research.write(entry, ExpectAbsent(), scope=Scope.PROJECT)
        existing = research.get(entry.id, scope=Scope.PROJECT)
    if (
        existing is None
        or existing.entry != entry
        or existing.scope is not Scope.PROJECT
        or not existing.commit
    ):
        raise ValueError("brief_memory_receipt_mismatch")
    log_id = EntryId("log")
    log = research.get(log_id, scope=Scope.PROJECT)
    if log is None or memory.log_section not in log.entry.body.splitlines():
        append_log(home, investigation, memory.log_section, now=at, scope=Scope.PROJECT)
        log = research.get(log_id, scope=Scope.PROJECT)
    if log is None or log.scope is not Scope.PROJECT or not log.commit:
        raise ValueError("brief_memory_log_receipt_mismatch")
    return {
        "memory_status": "stored",
        "memory_entry": existing.key,
        "memory_commit": str(existing.commit),
        "memory_log": log.key,
        "memory_log_commit": str(log.commit),
    }


def finish(client, workspace, panel, source_root, db_path, request, *, approve=False):
    intent, context, _ = request
    directory = client.state / "glyph-intent-locks"
    directory.mkdir(mode=0o700, exist_ok=True)
    root = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        descriptor = os.open(
            intent.idempotency_key,
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600,
            dir_fd=root,
        )
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fact = rex_view.record_view_intent(client, intent, panel_id=panel)
            return _finish(
                client,
                workspace,
                panel,
                source_root,
                db_path,
                (intent, context, fact),
                approve,
            )
        finally:
            os.close(descriptor)
    finally:
        os.close(root)


def _finish(client, workspace, panel, source_root, db_path, request, approve):
    from .memory import MemoryRefusal

    intent, context, fact = request
    if (resolved := fact.get("resolved_seq")) is not None:
        event = client.event(resolved)
        result = event["payload"] | {"seq": resolved}
        if intent.action is IntentAction.EXPORT_BRIEF and result["outcome"] == "dispatched":
            receipt = result["receipt"]
            store = BriefStore(client.state / "glyph-briefs", sealed_run_dirs=(source_root,))
            _, brief = store.get_by_id(receipt["brief_id"])
            if (
                event["kind"] != "glyph.view_intent.resolved"
                or result["run_id"] != client.run
                or brief.brief_id != intent.intent_id
                or brief.proof_sha256 != receipt["brief_sha256"]
                or len(brief.claims) != 1
            ):
                raise ValueError("brief_custody_readback_mismatch")
            result["brief_claim"] = brief.claims[0]["summary"]
        return result
    approval = {}
    receipt = {}
    refusal = None
    outcome = "refused"
    if intent.action is IntentAction.RECORD_PRESSURE:
        if approve and not intent.payload.get("pressure_frame"):
            refusal = "pressure_frame_required"
        elif approve:
            approval = _approval(client, fact)
            try:
                receipt = _record_pressure(client, workspace, source_root, db_path, intent, approval)
            except (OSError, ValueError, MemoryRefusal):
                refusal = "pressure_evidence_or_store_unavailable"
            else:
                outcome = "dispatched"
        else:
            refusal = "approval_required"
    elif intent.action is IntentAction.FORK_FROM_STATE:
        if "fork_quote" not in intent.payload:
            refusal = "paired_control_fork_required"
        elif not approve:
            refusal = "approval_required"
        else:
            from . import studio_counter_fork

            approval = _approval(client, fact)
            try:
                receipt = studio_counter_fork.execute(client, workspace, panel, intent, fact, approval)
            except ValueError:
                refusal = "restored_pair_authority_refused"
            else:
                outcome = "dispatched"
    else:
        ViewIntentRouter().admit(intent, context)
        if intent.action is IntentAction.ASK_AGENT:
            packet = build_handoff_packet(intent)
            stored = upload_blob(client, packet.decode())
            try:
                stored_exactly = (
                    isinstance(stored, BlobPart)
                    and stored.sha256 == hashlib.sha256(packet).hexdigest()
                    and read_blob(client, stored.wire()) == packet
                )
            except (OSError, ValueError):
                stored_exactly = False
            if stored_exactly:
                receipt = {
                    "staged_input_sha256": stored.sha256,
                    "bytes": stored.bytes,
                    "attachment_status": "staged",
                }
                if intent.payload.get("handoff_turn") is not None:
                    receipt["attachment_status"] = "queued_for_active_turn"
                    receipt["turn_attachment"] = json.loads(packet)
                outcome = "admitted"
            else:
                refusal = "handoff_storage_unavailable"
        elif intent.action is IntentAction.EXPORT_BRIEF:
            try:
                receipt = _save_brief(
                    client, workspace, panel, source_root, db_path, intent, fact
                )
            except (OSError, ValueError, MemoryRefusal):
                refusal = "brief_evidence_or_store_unavailable"
            else:
                outcome = "dispatched"
    resolved = rex_view.resolve_view_intent(
        client,
        intent_id=intent.intent_id,
        idempotency_key=intent.idempotency_key,
        action=intent.action.value,
        panel_id=panel,
        outcome=outcome,
        refusal_code=refusal,
        receipt=receipt,
        **approval,
    )
    return client.event(resolved["seq"])["payload"] | {"seq": resolved["seq"]}
