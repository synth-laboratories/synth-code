"""Unified live session state reducer and journal recovery (SUB-619).

One authoritative projection shared by TUI, Desktop, Pill, and ACP adapters.
Consumes durable snapshots, contiguous change batches, transient live chunks,
and historical older pages while keeping execution, automation, and data freshness
strictly independent per role.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from ..turn_status import JournalConnection
from ..wire import FrameType, WireRefusal, decode_frame, history_rows
from .errors import CursorDiscontinuityError, HistoryCursorMismatchError
from .reducer_events import (
    dispatch_durable_event,
    restore_automation_state,
    restore_nodes_state,
    restore_pending_effects_state,
    restore_settings_state,
    restore_side_activity_state,
)
from .state_types import (
    ActiveTurnRecord,
    BatchApplyResult,
    BatchStatus,
    ChangeBatch,
    DelegatedNodeState,
    ExecutionPhase,
    FreshnessStatus,
    LiveChunkState,
    MachineSnapshot,
    ObservedInputRecord,
    PendingApproval,
    RoleAutomationState,
    RoleDimensionState,
    RoleExecutionState,
    RoleFreshnessState,
    SessionSettings,
    SessionStateView,
    TranscriptEntry,
    build_transcript_entry,
    build_transcript_entry_from_block,
)

__all__ = [
    "ActiveTurnRecord",
    "BatchApplyResult",
    "BatchStatus",
    "ChangeBatch",
    "DelegatedNodeState",
    "ExecutionPhase",
    "FreshnessStatus",
    "LiveChunkState",
    "MachineSnapshot",
    "ObservedInputRecord",
    "PendingApproval",
    "RoleAutomationState",
    "RoleDimensionState",
    "RoleExecutionState",
    "RoleFreshnessState",
    "SessionSettings",
    "SessionStateReducer",
    "SessionStateView",
    "TranscriptEntry",
]


class SessionStateReducer:
    """Authoritative live state reducer with strict cursor continuity and history isolation."""

    def __init__(self, run_id: str) -> None:
        if not isinstance(run_id, str) or not run_id:
            raise ValueError("SessionStateReducer.run_id must be a non-empty string")
        self.run_id = run_id
        self.cursor: int = 0
        self.history_cursor: int | None = None
        self.history_before: int | None = None
        self.connection: JournalConnection = JournalConnection.CONNECTING
        self.resync_count: int = 0
        self.last_gap_after: int | None = None

        self._active_turns: dict[str, ActiveTurnRecord] = {}
        self._completed_turns: dict[str, tuple[str, str]] = {}
        self._pending_approvals: dict[str, PendingApproval] = {}
        self._roles: dict[str, RoleDimensionState] = {"core": RoleDimensionState(role="core")}
        self._nodes: dict[str, DelegatedNodeState] = {}
        self._profile: dict[str, Any] = {}
        self._profile_revision: str | None = None
        self._models: dict[tuple[str, str], dict[str, Any]] = {}
        self._service_tiers: dict[tuple[str, str, str], str] = {}
        self._provider_pauses: dict[str, str] = {}
        self._transcript_by_seq: dict[int, TranscriptEntry] = {}
        self._live_chunks: dict[tuple[str, str], LiveChunkState] = {}
        self._inputs: dict[str, ObservedInputRecord] = {}
        self._wire_refusals: list[WireRefusal] = []
        self._panel_owners: dict[str, str] = {}

    @property
    def active_turns(self) -> Mapping[str, ActiveTurnRecord]:
        return dict(self._active_turns)

    @property
    def completed_turns(self) -> Mapping[str, tuple[str, str]]:
        return dict(self._completed_turns)

    @property
    def pending_approvals(self) -> Mapping[str, PendingApproval]:
        return dict(self._pending_approvals)

    @property
    def roles(self) -> Mapping[str, RoleDimensionState]:
        return dict(self._roles)

    def apply_snapshot(
        self,
        history: Mapping[str, Any],
        state: Mapping[str, Any] | None = None,
    ) -> SessionStateView:
        """Seed authoritative state from a runtime snapshot at cursor ``S``."""
        state_map = state if state is not None else {}
        decoded = decode_frame({"type": FrameType.HISTORY.value, "history": history, "state": state_map})
        if isinstance(decoded, WireRefusal):
            self._wire_refusals.append(decoded)
            raise ValueError(decoded.label)
        snapshot_run = history["run"]
        if snapshot_run != self.run_id:
            raise ValueError(f"Snapshot run {snapshot_run!r} does not match reducer run {self.run_id!r}")

        snapshot_cursor = history["cursor"]
        before = history.get("before")
        if before is not None and (type(before) is not int or before < 0):
            raise ValueError("Snapshot history.before must be a non-negative integer or None")

        self._live_chunks.clear()
        self._active_turns.clear()
        self._pending_approvals.clear()
        self._nodes.clear()
        self._transcript_by_seq.clear()
        self._inputs.clear()
        self._provider_pauses.clear()

        self.history_cursor = snapshot_cursor
        self.history_before = before

        restore_settings_state(self, state_map)
        restore_nodes_state(self, state_map)

        seeded = history_rows(history, state_map)
        self._wire_refusals.extend(seeded.refused)

        for seq in sorted(seeded.events.keys() | seeded.blocks.keys()):
            event = seeded.events.get(seq)
            block = seeded.blocks.get(seq)
            if event is not None:
                merged = (
                    {**event, "history_change": {"cursor": seq, "display": True, "upsert": block}}
                    if block is not None
                    else event
                )
                self._apply_single_event(merged, update_cursor=False)
            elif block is not None:
                entry = build_transcript_entry_from_block(block)
                if entry is not None:
                    self._transcript_by_seq[entry.seq] = entry

        restore_side_activity_state(self, state_map)
        restore_pending_effects_state(self, state_map)
        restore_automation_state(self, state_map)

        self.cursor = snapshot_cursor
        self._set_all_roles_freshness(
            FreshnessStatus.LIVE if self.connection is JournalConnection.LIVE else FreshnessStatus.CONNECTING,
            fresh_seq=snapshot_cursor,
        )
        return self.view()

    def apply_changes(self, batch: ChangeBatch, *, strict: bool = False) -> BatchApplyResult:
        """Apply one contiguous live change batch with strict cursor continuity checks.

        - Applies only when ``self.cursor == batch.after``.
        - Ignores duplicate batches where ``batch.through <= self.cursor``.
        - Triggers resync on gaps or partial overlaps.
        """
        if not isinstance(batch, ChangeBatch):
            raise TypeError("batch must be a ChangeBatch")
        if batch.through <= self.cursor:
            return BatchApplyResult(status=BatchStatus.DUPLICATE_IGNORED, cursor=self.cursor)
        if batch.after != self.cursor:
            return self._trigger_discontinuity(batch, expected_after=self.cursor, strict=strict)

        prev_seq = batch.after
        for event in batch.events:
            seq = event.get("seq") if isinstance(event, Mapping) else None
            if type(seq) is not int or not (prev_seq < seq <= batch.through):
                return self._trigger_discontinuity(batch, expected_after=prev_seq, strict=strict)
            prev_seq = seq

        applied = 0
        refused_before = len(self._wire_refusals)
        for event in batch.events:
            if self._apply_single_event(event, update_cursor=True):
                applied += 1
        self.cursor = batch.through
        if self.connection is JournalConnection.LIVE:
            self._set_all_roles_freshness(FreshnessStatus.LIVE, fresh_seq=self.cursor)
        return BatchApplyResult(
            status=BatchStatus.APPLIED,
            cursor=self.cursor,
            applied_count=applied,
            refused_count=len(self._wire_refusals) - refused_before,
        )

    def apply_event(self, event: Mapping[str, Any], *, strict: bool = False) -> BatchApplyResult:
        """Apply one durable event as a contiguous single-step batch."""
        seq = event.get("seq") if isinstance(event, Mapping) else None
        if type(seq) is not int or seq < 1:
            raise ValueError("Durable event requires a positive integer seq")
        return self.apply_changes(ChangeBatch(after=seq - 1, through=seq, events=(event,)), strict=strict)

    def apply_live_chunk(self, chunk: Mapping[str, Any]) -> bool:
        """Apply one transient live chunk. Never advances the durable cursor."""
        parsed = self._parse_live_chunk(chunk)
        if parsed is None:
            return False
        turn_id, stream_id, kind, offset, text, phase = parsed
        key = (turn_id, stream_id)
        if kind == "turn.progress":
            self._live_chunks[key] = LiveChunkState(
                turn_id=turn_id, stream_id=stream_id, kind=kind, offset=0, text=text, phase=None
            )
            return True
        existing = self._live_chunks.get(key)
        if existing is None:
            if offset != 0:
                return False
            self._live_chunks[key] = LiveChunkState(
                turn_id=turn_id,
                stream_id=stream_id,
                kind=kind,
                offset=len(text.encode("utf-8")),
                text=text,
                phase=phase,
            )
            return True
        if offset != existing.offset:
            return False
        self._live_chunks[key] = LiveChunkState(
            turn_id=turn_id,
            stream_id=stream_id,
            kind=kind,
            offset=existing.offset + len(text.encode("utf-8")),
            text=existing.text + text,
            phase=phase or existing.phase,
        )
        return True

    def apply_older_page(
        self,
        history: Mapping[str, Any],
        state: Mapping[str, Any] | None = None,
    ) -> int:
        """Prepend historical display rows scoped strictly to the original history cursor.

        CRITICAL INVARIANT: Historical pagination NEVER overwrites live active turns,
        pending approvals, settings, automation state, live chunks, or durable cursor.
        """
        del state
        if self.history_cursor is None:
            raise HistoryCursorMismatchError(
                "Cannot apply an older history page before seeding an initial snapshot",
                ids={"run_id": self.run_id},
            )
        page_cursor = history.get("cursor")
        if page_cursor != self.history_cursor:
            raise HistoryCursorMismatchError(
                f"Older history page cursor {page_cursor!r} does not match original cursor {self.history_cursor}",
                ids={"run_id": self.run_id, "expected_cursor": self.history_cursor, "actual_cursor": page_cursor},
            )
        page_run = history.get("run")
        if page_run is not None and page_run != self.run_id:
            raise HistoryCursorMismatchError(
                f"Older history page run {page_run!r} does not match reducer run {self.run_id!r}",
                ids={"run_id": self.run_id, "page_run": page_run},
            )
        next_before = history.get("before")
        if next_before is not None:
            if type(next_before) is not int or next_before < 0:
                raise HistoryCursorMismatchError(
                    f"Older history page has invalid before anchor {next_before!r}",
                    ids={"run_id": self.run_id},
                )
            if self.history_before is not None and next_before >= self.history_before:
                raise HistoryCursorMismatchError(
                    f"Older history before anchor {next_before} did not advance below {self.history_before}",
                    ids={"run_id": self.run_id, "previous_before": self.history_before, "actual_before": next_before},
                )
        self.history_before = next_before

        blocks = {
            block["seq"]: block
            for block in history.get("transcript", ())
            if isinstance(block, Mapping) and type(block.get("seq")) is int
        }
        inserted = 0
        for row in history.get("rows", ()):
            if not isinstance(row, Mapping):
                continue
            seq = row.get("seq")
            if type(seq) is not int or seq in self._transcript_by_seq:
                continue
            block = blocks.get(seq)
            merged = (
                {**row, "history_change": {"cursor": seq, "display": True, "upsert": block}}
                if block is not None
                else row
            )
            entry = build_transcript_entry(merged, self._active_turns)
            if entry is not None:
                self._transcript_by_seq[seq] = entry
                inserted += 1
        for seq, block in blocks.items():
            if seq in self._transcript_by_seq:
                continue
            entry = build_transcript_entry_from_block(block)
            if entry is not None:
                self._transcript_by_seq[seq] = entry
                inserted += 1
        return inserted

    def mark_caught_up(self, seq: int | None = None) -> None:
        if seq is not None and seq != self.cursor:
            raise CursorDiscontinuityError(
                f"Catch-up cursor {seq} does not match reducer cursor {self.cursor}",
                expected_after=self.cursor,
                actual_after=seq,
                actual_through=seq,
                ids={"run_id": self.run_id},
            )
        self.connection = JournalConnection.LIVE
        self._set_all_roles_freshness(FreshnessStatus.LIVE, fresh_seq=self.cursor)

    def mark_resyncing(self, gap_after: int | None = None) -> None:
        if not self.connection.reconnecting:
            self.resync_count += 1
            self.last_gap_after = gap_after if gap_after is not None else self.cursor
        self.connection = JournalConnection.RESYNCING
        self._live_chunks.clear()
        self._set_all_roles_freshness(FreshnessStatus.RESYNCING, reason="journal_gap_resync")

    def mark_disconnected(self, reason: str = "disconnected") -> None:
        if not self.connection.reconnecting:
            self.resync_count += 1
            self.last_gap_after = self.cursor
        self.connection = JournalConnection.DISCONNECTED
        self._live_chunks.clear()
        self._set_all_roles_freshness(FreshnessStatus.DISCONNECTED, reason=reason)

    def view(self) -> SessionStateView:
        """Return an immutable normalized snapshot of the current reduced session state."""
        return SessionStateView(
            run_id=self.run_id,
            cursor=self.cursor,
            history_cursor=self.history_cursor,
            history_before=self.history_before,
            connection=self.connection,
            resync_count=self.resync_count,
            last_gap_after=self.last_gap_after,
            active_turns=tuple(sorted(self._active_turns.values(), key=lambda t: (t.reserved_seq, t.turn_id))),
            pending_approvals=tuple(sorted(self._pending_approvals.values(), key=lambda a: (a.seq, a.approval_id))),
            roles=tuple(self._roles[name] for name in sorted(self._roles)),
            nodes=tuple(self._nodes[nid] for nid in sorted(self._nodes)),
            settings=SessionSettings(
                profile=dict(self._profile),
                profile_revision=self._profile_revision,
                models={k: dict(v) for k, v in self._models.items()},
                service_tiers=dict(self._service_tiers),
                provider_pauses=dict(self._provider_pauses),
            ),
            transcript=tuple(self._transcript_by_seq[seq] for seq in sorted(self._transcript_by_seq)),
            live_chunks=tuple(self._live_chunks[key] for key in sorted(self._live_chunks)),
            inputs=tuple(sorted(self._inputs.values(), key=lambda item: (item.seq, item.operation))),
            wire_refusals=tuple(self._wire_refusals),
        )

    # ---- internal helpers -------------------------------------------------------------

    def _trigger_discontinuity(
        self, batch: ChangeBatch, *, expected_after: int, strict: bool
    ) -> BatchApplyResult:
        gap_after = self.cursor
        self.mark_resyncing(gap_after)
        if strict:
            raise CursorDiscontinuityError(
                f"Batch [{batch.after}, {batch.through}] is discontinuous with cursor {expected_after}",
                expected_after=expected_after,
                actual_after=batch.after,
                actual_through=batch.through,
                ids={"run_id": self.run_id},
            )
        return BatchApplyResult(status=BatchStatus.RESYNC_REQUIRED, cursor=self.cursor, gap_after=gap_after)

    def _ensure_role(self, role: str) -> RoleDimensionState:
        existing = self._roles.get(role)
        if existing is not None:
            return existing
        status_map = {
            JournalConnection.LIVE: FreshnessStatus.LIVE,
            JournalConnection.RESYNCING: FreshnessStatus.RESYNCING,
            JournalConnection.DISCONNECTED: FreshnessStatus.DISCONNECTED,
            JournalConnection.CONNECTING: FreshnessStatus.CONNECTING,
        }
        created = RoleDimensionState(
            role=role,
            data_freshness=RoleFreshnessState(status=status_map[self.connection]),
        )
        self._roles[role] = created
        return created

    def _update_role(
        self,
        role: str,
        *,
        execution: RoleExecutionState | None = None,
        automation: RoleAutomationState | None = None,
        data_freshness: RoleFreshnessState | None = None,
    ) -> None:
        current = self._ensure_role(role)
        self._roles[role] = RoleDimensionState(
            role=role,
            execution=execution if execution is not None else current.execution,
            automation=automation if automation is not None else current.automation,
            data_freshness=data_freshness if data_freshness is not None else current.data_freshness,
        )

    def _set_all_roles_freshness(
        self,
        status: FreshnessStatus,
        *,
        fresh_seq: int | None = None,
        reason: str | None = None,
    ) -> None:
        for role, state in list(self._roles.items()):
            effective_status = (
                FreshnessStatus.STALE
                if status is FreshnessStatus.LIVE and state.data_freshness.stale_panels
                else status
            )
            effective_reason = (
                state.data_freshness.stale_reason
                if effective_status is FreshnessStatus.STALE and reason is None
                else reason
            )
            self._roles[role] = replace(
                state,
                data_freshness=replace(
                    state.data_freshness,
                    status=effective_status,
                    stale_reason=effective_reason,
                    last_fresh_seq=fresh_seq if fresh_seq is not None else state.data_freshness.last_fresh_seq,
                ),
            )

    def _apply_single_event(self, event: Mapping[str, Any], *, update_cursor: bool) -> bool:
        decoded = decode_frame({"type": FrameType.EVENT.value, "event": event})
        if isinstance(decoded, WireRefusal):
            self._wire_refusals.append(decoded)
            return False
        seq = int(event["seq"])
        kind = str(event["kind"])
        payload = event["payload"]
        turn_id = event.get("turn") if isinstance(event.get("turn"), str) else payload.get("id")
        at = event.get("at") if isinstance(event.get("at"), str) else None
        if update_cursor:
            self.cursor = max(self.cursor, seq)
        entry = build_transcript_entry(event, self._active_turns)
        if entry is not None:
            self._transcript_by_seq[seq] = entry
        dispatch_durable_event(self, seq=seq, kind=kind, turn_id=turn_id, payload=payload, at=at)
        return True

    def _parse_live_chunk(
        self, chunk: Mapping[str, Any]
    ) -> tuple[str, str, str, int, str, str | None] | None:
        if not isinstance(chunk, Mapping):
            return None
        if "kind" in chunk:
            decoded = decode_frame({"type": FrameType.LIVE.value, "frame": chunk})
            if isinstance(decoded, WireRefusal):
                self._wire_refusals.append(decoded)
                self._live_chunks.clear()
                return None
            kind = str(chunk["kind"])
            turn_id = chunk.get("turn")
            if kind == "message.delta":
                stream_id, text, offset = chunk.get("message_id"), chunk.get("text"), chunk.get("offset")
                phase = chunk.get("phase") if isinstance(chunk.get("phase"), str) else None
            elif kind == "reasoning.delta":
                stream_id, text, offset, phase = chunk.get("item"), chunk.get("text"), chunk.get("offset"), None
            elif kind == "tool.output":
                stream_id, text, offset, phase = chunk.get("tool_id"), chunk.get("chunk"), chunk.get("offset"), None
            elif kind == "turn.progress":
                stream_id, text, offset, phase = "progress", chunk.get("label"), 0, None
            else:
                return None
        else:
            turn_id, stream_id = chunk.get("turn"), chunk.get("message")
            text, offset, kind = chunk.get("text"), chunk.get("offset", 0), "message.delta"
            phase = chunk.get("phase") if isinstance(chunk.get("phase"), str) else None
        if (
            not isinstance(turn_id, str)
            or not turn_id
            or not isinstance(stream_id, str)
            or not stream_id
            or not isinstance(text, str)
            or type(offset) is not int
            or offset < 0
        ):
            return None
        return turn_id, stream_id, kind, offset, text, phase
