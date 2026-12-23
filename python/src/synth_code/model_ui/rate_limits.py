"""Provider/account-scoped rate-limit tracker, Core ring summary, and popover state machine (SUB-616).

Drives the Desktop Core sidebar ring solely from the active Core subscription while
allowing hover-preview and click-pinned inspection of all connected subscriptions
without switching sessions or initiating inference, grants, or paid reservations.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from typing import Any

from ..account_summary import parse_instant
from ..fault_words import failed_line
from .rate_limits_schema import (
    CHATGPT_5H_WINDOW_SECONDS,
    CHATGPT_WEEKLY_WINDOW_SECONDS,
    RATE_LIMITS_SCHEMA_MAJOR,
    RATE_LIMITS_SCHEMA_VERSION,
    AccountUsageState,
    PopoverState,
    RateLimitError,
    RateLimitErrorCode,
    RateLimitScope,
    RateLimitSnapshot,
    RateLimitSource,
    RateLimitsReadRequest,
    RateLimitsReadResponse,
    RateLimitsUpdatedEvent,
    RateLimitUpdateReason,
    RingState,
    SynthAllowanceSummary,
    UpdateDisposition,
    UsageWindow,
    format_fraction_left,
    format_fraction_used,
    format_micros_usd,
    format_reset_timestamp,
    source_display_label,
)

__all__ = [
    "CHATGPT_5H_WINDOW_SECONDS",
    "CHATGPT_WEEKLY_WINDOW_SECONDS",
    "RATE_LIMITS_SCHEMA_MAJOR",
    "RATE_LIMITS_SCHEMA_VERSION",
    "AccountUsageState",
    "AccountUsageSummary",
    "PopoverState",
    "RateLimitError",
    "RateLimitErrorCode",
    "RateLimitScope",
    "RateLimitSnapshot",
    "RateLimitSource",
    "RateLimitTracker",
    "RateLimitUpdateReason",
    "RateLimitsReadRequest",
    "RateLimitsReadResponse",
    "RateLimitsUpdatedEvent",
    "RingState",
    "SideEffectCounters",
    "SynthAllowanceSummary",
    "UpdateDisposition",
    "UsagePopoverController",
    "UsageWindow",
    "format_fraction_left",
    "format_fraction_used",
    "format_micros_usd",
]


@dataclass(frozen=True, slots=True)
class SideEffectCounters:
    """Audit counters proving limit reads/inspections never trigger mutations."""

    inference_calls: int = 0
    grant_requests: int = 0
    paid_reservations: int = 0
    provider_switches: int = 0

    @property
    def is_clean(self) -> bool:
        return (
            self.inference_calls == 0
            and self.grant_requests == 0
            and self.paid_reservations == 0
            and self.provider_switches == 0
        )


@dataclass(frozen=True, slots=True)
class AccountUsageSummary:
    """Unified usage projection driving Core sidebar ring, popover, and TUI status."""

    active_core_scope: RateLimitScope
    core_snapshot: RateLimitSnapshot | None
    connected_subscriptions: tuple[RateLimitSnapshot, ...]
    core_ring_remaining_fraction: float | None
    core_ring_used_fraction: float | None
    core_ring_state: RingState
    core_reset_at: str | None
    account_epoch: int | None = None

    @staticmethod
    def _visible_windows(windows: tuple[UsageWindow, ...]) -> tuple[UsageWindow, ...]:
        """Omit unmeasured secondary windows when at least one window reports live remaining usage."""
        measured = tuple(w for w in windows if w.remaining_fraction is not None)
        return measured if measured else windows

    def format_core_reset_label(self, tz: tzinfo | None = None) -> str:
        return format_reset_timestamp(self.core_reset_at, tz)

    def tui_status_line(self, tz: tzinfo | None = None) -> str:
        """TUI status mirroring the exact active Core source, remaining fraction, and reset time."""
        if self.core_snapshot is None:
            return f"{self.active_core_scope.provider} · Usage unavailable"
        source_label = source_display_label(self.core_snapshot.source)
        if self.core_ring_state is RingState.SIGNED_OUT:
            return f"{source_label} · Signed out"
        if self.core_ring_state is RingState.UNAVAILABLE:
            return failed_line(source_label, self.core_snapshot.unavailable_reason or "Usage unavailable")
        left = format_fraction_left(self.core_ring_remaining_fraction)
        reset = self.format_core_reset_label(tz)
        visible_windows = self._visible_windows(self.core_snapshot.windows)
        if visible_windows:
            win_parts = " · ".join(
                f"{w.label} {w.format_remaining_label()}" for w in visible_windows
            )
            return f"{source_label} · {win_parts} · {reset}"
        if self.core_snapshot.synth_allowance and self.core_snapshot.synth_allowance.plan:
            return f"{source_label} ({self.core_snapshot.synth_allowance.plan}) · {left} · {reset}"
        return f"{source_label} · {left} · {reset}"

    def to_desktop_payload(self, tz: tzinfo | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "active_core_scope": self.active_core_scope.to_payload(),
            "core_ring": {
                "state": self.core_ring_state.value,
                "remaining_fraction": self.core_ring_remaining_fraction,
                "used_fraction": self.core_ring_used_fraction,
                "remaining_label": format_fraction_left(self.core_ring_remaining_fraction),
                "used_label": format_fraction_used(self.core_ring_used_fraction),
                "reset_at": self.core_reset_at,
                "reset_label": self.format_core_reset_label(tz),
            },
            "connected_subscriptions": [
                {
                    "source": snap.source.value,
                    "source_label": source_display_label(snap.source),
                    "scope": snap.scope.to_payload(),
                    "is_active_core": snap.scope.subscription_key == self.active_core_scope.subscription_key,
                    "state": snap.state.value,
                    "remaining_fraction": snap.effective_remaining_fraction,
                    "used_fraction": snap.effective_used_fraction,
                    "remaining_label": format_fraction_left(snap.effective_remaining_fraction),
                    "reset_at": snap.effective_reset_at,
                    "reset_label": snap.format_reset_label(tz),
                    "windows": [
                        {
                            "window_id": w.window_id,
                            "label": w.label,
                            "duration_seconds": w.duration_seconds,
                            "remaining_fraction": w.remaining_fraction,
                            "used_fraction": w.used_fraction,
                            "remaining_label": w.format_remaining_label(),
                            "reset_at": w.reset_at,
                            "reset_label": w.format_reset_label(tz),
                        }
                        for w in self._visible_windows(snap.windows)
                    ],
                    "synth_allowance": (
                        snap.synth_allowance.to_payload() if snap.synth_allowance else None
                    ),
                    "unavailable_reason": snap.unavailable_reason,
                }
                for snap in self.connected_subscriptions
            ],
            "tui_status": self.tui_status_line(tz),
        }
        if self.account_epoch is not None:
            payload["account_epoch"] = self.account_epoch
        return payload


class RateLimitTracker:
    """Authoritative tracker fencing delayed account updates and isolating the Core ring."""

    def __init__(
        self,
        initial_core_scope: RateLimitScope,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._active_core_scope: RateLimitScope = initial_core_scope
        self._core_epoch: int = 1
        self._clock = clock
        self._snapshots: dict[tuple[str, str | None], RateLimitSnapshot] = {}
        self._min_accepted_epoch: dict[tuple[str, str | None], int] = {
            initial_core_scope.subscription_key: self._core_epoch
        }
        self._retired_account_epochs: dict[tuple[str, str | None], int] = {}
        self._side_agent_scopes: dict[str, RateLimitScope] = {}
        self._side_effects = SideEffectCounters()

    @property
    def active_core_scope(self) -> RateLimitScope:
        return self._active_core_scope

    @property
    def core_epoch(self) -> int:
        return self._core_epoch

    @property
    def side_effects(self) -> SideEffectCounters:
        return self._side_effects

    def set_side_agent_scope(self, role: str, scope: RateLimitScope) -> None:
        """Track a side-agent's provider/account separately; never feeds the Core ring."""
        self._side_agent_scopes[role] = scope

    def switch_core_session(self, new_scope: RateLimitScope) -> int:
        """Switch the active Core subscription (e.g. Synth -> ChatGPT, or Account A -> Account B)."""
        previous_scope = self._active_core_scope
        self._core_epoch += 1
        self._active_core_scope = new_scope
        self._min_accepted_epoch[new_scope.subscription_key] = self._core_epoch
        self._retired_account_epochs.pop(new_scope.subscription_key, None)
        # Same-provider account switch retires the previous account so delayed replies never pollute
        # the new account's ring or popover.
        if (
            previous_scope.provider == new_scope.provider
            and previous_scope.account_id != new_scope.account_id
        ):
            self._retired_account_epochs[previous_scope.subscription_key] = self._core_epoch
            self._min_accepted_epoch[previous_scope.subscription_key] = self._core_epoch
            self._snapshots.pop(previous_scope.subscription_key, None)
        return self._core_epoch

    def apply_update(self, event: RateLimitsUpdatedEvent) -> UpdateDisposition:
        """Apply a scoped `account/rateLimits/updated` event, fencing stale/delayed replies."""
        snap = event.snapshot
        key = snap.scope.subscription_key
        is_core = key == self._active_core_scope.subscription_key

        retired_epoch = self._retired_account_epochs.get(key)
        if retired_epoch is not None and snap.epoch < retired_epoch:
            return UpdateDisposition.DISCARDED_STALE_EPOCH

        min_epoch = self._min_accepted_epoch.get(key, 0)
        if snap.epoch > 0 and snap.epoch < min_epoch:
            return UpdateDisposition.DISCARDED_STALE_EPOCH
        if is_core and snap.epoch > 0 and snap.epoch < self._core_epoch:
            return UpdateDisposition.DISCARDED_STALE_EPOCH

        existing = self._snapshots.get(key)
        if existing is not None:
            if snap.epoch > 0 and existing.epoch > 0 and snap.epoch < existing.epoch:
                return UpdateDisposition.DISCARDED_STALE_EPOCH
            if snap.epoch == existing.epoch and snap.sequence > 0 and existing.sequence > 0:
                if snap.sequence < existing.sequence:
                    return UpdateDisposition.DISCARDED_STALE_SEQUENCE
            new_ts = parse_instant(snap.observed_at)
            old_ts = parse_instant(existing.observed_at)
            if (
                new_ts is not None
                and old_ts is not None
                and new_ts < old_ts
                and snap.epoch <= existing.epoch
            ):
                return UpdateDisposition.DISCARDED_STALE_TIMESTAMP

        self._snapshots[key] = snap
        return UpdateDisposition.APPLIED_CORE if is_core else UpdateDisposition.APPLIED_CONNECTED

    def mark_signed_out(
        self,
        scope: RateLimitScope,
        *,
        source: RateLimitSource,
        observed_at: str | None = None,
        sequence: int = 0,
    ) -> RateLimitsUpdatedEvent:
        """Record account sign-out; remaining fraction becomes `None`, never `0.0`."""
        ts = observed_at or self._clock().isoformat()
        existing = self._snapshots.get(scope.subscription_key)
        next_seq = max(sequence, (existing.sequence + 1) if existing else 1)
        next_epoch = max(self._core_epoch, (existing.epoch + 1) if existing else self._core_epoch)
        snap = RateLimitSnapshot(
            source=source,
            scope=scope,
            observed_at=ts,
            state=AccountUsageState.SIGNED_OUT,
            remaining_fraction=None,
            reset_at=None,
            windows=(),
            synth_allowance=None,
            unavailable_reason="Signed out",
            sequence=next_seq,
            epoch=next_epoch,
        )
        event = RateLimitsUpdatedEvent(snapshot=snap, reason=RateLimitUpdateReason.SIGNED_OUT)
        self._min_accepted_epoch[scope.subscription_key] = next_epoch
        self.apply_update(event)
        return event

    def read_rate_limits(self, request: RateLimitsReadRequest) -> RateLimitsReadResponse:
        """Serve `account/rateLimits/read` purely from tracked state without side effects."""
        summary = self.summary()
        if request.include_connected:
            snaps = summary.connected_subscriptions
        else:
            snaps = (summary.core_snapshot,) if summary.core_snapshot is not None else ()
        return RateLimitsReadResponse(
            active_core_scope=self._active_core_scope,
            snapshots=snaps,
            observed_at=self._clock().isoformat(),
        )

    def summary(self) -> AccountUsageSummary:
        """Build `AccountUsageSummary` with Core ring strictly isolated to active Core account."""
        core_key = self._active_core_scope.subscription_key
        core_snap = self._snapshots.get(core_key)

        if core_snap is None:
            ring_rem: float | None = None
            ring_used: float | None = None
            ring_state = RingState.UNAVAILABLE
            core_reset: str | None = None
        elif core_snap.state is AccountUsageState.SIGNED_OUT:
            ring_rem = None
            ring_used = None
            ring_state = RingState.SIGNED_OUT
            core_reset = None
        else:
            ring_rem = core_snap.effective_remaining_fraction
            ring_used = core_snap.effective_used_fraction
            core_reset = core_snap.effective_reset_at
            if ring_rem is None:
                ring_state = RingState.UNAVAILABLE
            elif core_snap.is_exhausted:
                ring_state = RingState.EXHAUSTED
            else:
                ring_state = RingState.MEASURED

        ordered: list[RateLimitSnapshot] = []
        if core_snap is not None:
            ordered.append(core_snap)
        for key in sorted(self._snapshots, key=lambda k: (k[0], k[1] or "")):
            if key != core_key:
                ordered.append(self._snapshots[key])

        return AccountUsageSummary(
            active_core_scope=self._active_core_scope,
            core_snapshot=core_snap,
            connected_subscriptions=tuple(ordered),
            core_ring_remaining_fraction=ring_rem,
            core_ring_used_fraction=ring_used,
            core_ring_state=ring_state,
            core_reset_at=core_reset,
            account_epoch=self._core_epoch,
        )


class UsagePopoverController:
    """Hover-preview / click-pin / click-dismiss state machine for the sidebar usage ring.

    Inspecting limits never initiates inference, grants, paid reservations, or
    automatic provider switches.
    """

    def __init__(self) -> None:
        self._state: PopoverState = PopoverState.CLOSED
        self._instance_id: int = 0
        self._summary: AccountUsageSummary | None = None

    @property
    def state(self) -> PopoverState:
        return self._state

    @property
    def is_open(self) -> bool:
        return self._state is not PopoverState.CLOSED

    @property
    def is_pinned(self) -> bool:
        return self._state is PopoverState.PINNED

    @property
    def popover_instance_id(self) -> int:
        """Monotonic ID proving hover -> click pins the exact same popover instance."""
        return self._instance_id

    @property
    def summary(self) -> AccountUsageSummary | None:
        return self._summary

    def on_hover_enter(self, tracker: RateLimitTracker) -> AccountUsageSummary:
        """Hover previews all connected subscriptions without switching sessions."""
        self._summary = tracker.summary()
        if self._state is PopoverState.CLOSED:
            self._instance_id += 1
            self._state = PopoverState.HOVER_PREVIEW
        return self._summary

    def on_hover_exit(self) -> PopoverState:
        """Leaving hover dismisses preview, but never dismisses a pinned popover."""
        if self._state is PopoverState.HOVER_PREVIEW:
            self._state = PopoverState.CLOSED
        return self._state

    def on_click(self, tracker: RateLimitTracker) -> PopoverState:
        """Click pins an open hover preview in place, opens pinned if closed, or dismisses if pinned."""
        if self._state is PopoverState.PINNED:
            self._state = PopoverState.CLOSED
            return self._state
        self._summary = tracker.summary()
        if self._state is PopoverState.CLOSED:
            self._instance_id += 1
        self._state = PopoverState.PINNED
        return self._state

    def on_escape(self) -> PopoverState:
        self._state = PopoverState.CLOSED
        return self._state

    def on_click_outside(self) -> PopoverState:
        self._state = PopoverState.CLOSED
        return self._state

    def on_app_resign(self) -> PopoverState:
        self._state = PopoverState.CLOSED
        return self._state

    def refresh_if_open(self, tracker: RateLimitTracker) -> AccountUsageSummary | None:
        if not self.is_open:
            return None
        self._summary = tracker.summary()
        return self._summary
