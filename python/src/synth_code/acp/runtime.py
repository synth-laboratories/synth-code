"""ACP runtime transport protocol, config option models, and passive local fallback (SUB-603)."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from ..plugin_runtime.permissions import redact_detail
from ..session_client import (
    AttachmentChannel,
    AttachmentHandle,
    AttachmentScope,
    ControlTransport,
    DeliveryTransport,
    DiscoveredRun,
    LocalRunDiscovery,
    RunIdentity,
    RunProbeResult,
)
from ..structured_approvals import ApprovalDecision, ApprovalPreview, SettlementEvent
from .extensions import EvidenceArtifact, RoleDescriptor
from .protocol import AcpErrorCode, AcpProtocolError

__all__ = [
    "AcpSessionRuntime",
    "ClientRequester",
    "ConfigOption",
    "ConfigOptionValue",
    "HistoryPage",
    "LocalAcpRuntime",
    "NotificationEmitter",
    "validate_config_option_change",
]

_SECRET_KEY_MARKERS = ("api_key", "apikey", "secret", "password", "token", "auth_header", "credential")

NotificationEmitter = Callable[[str, Mapping[str, Any]], None]
ClientRequester = Callable[[str, Mapping[str, Any]], Mapping[str, Any]]


@dataclass(frozen=True, slots=True)
class ConfigOptionValue:
    """One eligible value advertised by a Synth session config option."""

    value: str
    name: str
    description: str = ""
    paid: bool = False
    authorized: bool = True

    def to_acp_dict(self) -> dict[str, Any]:
        entry: dict[str, Any] = {"value": self.value, "name": self.name}
        if self.description:
            clean_desc, _ = redact_detail(self.description)
            entry["description"] = clean_desc
        return entry


@dataclass(frozen=True, slots=True)
class ConfigOption:
    """One eligible session config option (e.g., model, effort, service_tier)."""

    id: str
    name: str
    category: str
    current_value: str
    options: tuple[ConfigOptionValue, ...]

    def to_acp_dict(self) -> dict[str, Any]:
        # Only advertise selectable authorized options; never export secrets or invent values.
        eligible = [opt.to_acp_dict() for opt in self.options if opt.authorized or not opt.paid]
        return {
            "id": self.id,
            "name": self.name,
            "category": self.category,
            "type": "select",
            "currentValue": self.current_value,
            "options": eligible,
        }


@dataclass(frozen=True, slots=True)
class HistoryPage:
    """One paginated runtime history slice returned by ``fetch_history_page``."""

    history: Mapping[str, Any]
    state: Mapping[str, Any] | None = None


def validate_config_option_change(
    current_options: Sequence[ConfigOption],
    *,
    config_id: object,
    value: object,
) -> tuple[str, str]:
    """Fail-closed validation of ``session/set_config_option`` against eligible options."""
    if not isinstance(config_id, str) or not config_id:
        raise AcpProtocolError(AcpErrorCode.INVALID_PARAMS, "invalid_config_id", "configId must be a string")
    if not isinstance(value, str) or not value:
        raise AcpProtocolError(AcpErrorCode.INVALID_PARAMS, "invalid_config_value", "value must be a string")
    if any(marker in config_id.lower() for marker in _SECRET_KEY_MARKERS):
        raise AcpProtocolError(
            AcpErrorCode.PERMISSION_DENIED,
            "secret_config_forbidden",
            f"Config option {config_id!r} cannot be mutated over ACP",
        )
    matching_opt = next((opt for opt in current_options if opt.id == config_id), None)
    if matching_opt is None:
        raise AcpProtocolError(
            AcpErrorCode.CONFIG_OPTION_INVALID,
            "unknown_config_option",
            f"Config option {config_id!r} is not eligible for this session",
            data={"configId": config_id},
        )
    matching_val = next((opt for opt in matching_opt.options if opt.value == value), None)
    if matching_val is None:
        raise AcpProtocolError(
            AcpErrorCode.CONFIG_OPTION_INVALID,
            "ineligible_config_value",
            f"Value {value!r} is not eligible for config option {config_id!r}",
            data={"configId": config_id, "value": value},
        )
    if matching_val.paid and not matching_val.authorized:
        raise AcpProtocolError(
            AcpErrorCode.PERMISSION_DENIED,
            "paid_use_not_authorized",
            f"Value {value!r} requires explicit paid authorization; ACP never auto-authorizes paid use",
            data={"configId": config_id, "value": value},
        )
    return config_id, value


class AcpSessionRuntime(Protocol):
    """Runtime boundary consumed by ``AcpSessionBridge`` (backed by daemon or test twin)."""

    @property
    def supports_full_replay(self) -> bool: ...

    def list_runs(self) -> Sequence[DiscoveredRun]: ...

    def probe_run(self, identity: RunIdentity) -> RunProbeResult: ...

    def create_run(self, *, cwd: Path, title: str | None = None) -> DiscoveredRun: ...

    def open_attachment(
        self,
        identity: RunIdentity,
        *,
        scope: AttachmentScope,
        handle: AttachmentHandle,
    ) -> AttachmentChannel: ...

    def reopen_saved_run(self, identity: RunIdentity) -> RunProbeResult: ...

    def close_attachment(self, channel: AttachmentChannel) -> None: ...

    def fetch_history_page(
        self,
        run_id: str,
        *,
        at_cursor: int | None,
        before: int | None,
    ) -> HistoryPage: ...

    def fetch_events_after(self, run_id: str, *, after: int) -> Sequence[Mapping[str, Any]]: ...

    def delivery_transport(self, run_id: str) -> DeliveryTransport: ...

    def control_transport(self, run_id: str) -> ControlTransport: ...

    def cancel_node(self, run_id: str, node_id: str) -> Mapping[str, Any]: ...

    def get_config_options(self, run_id: str) -> Sequence[ConfigOption]: ...

    def set_config_option(
        self,
        run_id: str,
        *,
        config_id: str,
        value: str,
    ) -> Sequence[ConfigOption]: ...

    def get_approval_preview(self, run_id: str, effect_id: str) -> ApprovalPreview | None: ...

    def settle_approval(
        self,
        run_id: str,
        preview: ApprovalPreview,
        decision: ApprovalDecision,
    ) -> SettlementEvent: ...

    def stream_turn(
        self,
        run_id: str,
        *,
        operation: str,
        turn_id: str | None,
        stop_event: threading.Event,
    ) -> Iterator[Mapping[str, Any]]: ...

    def list_roles(self, run_id: str) -> Sequence[RoleDescriptor]: ...

    def read_evidence(self, run_id: str, evidence_id: str) -> EvidenceArtifact | None: ...


class LocalAcpRuntime:
    """Passive local fallback runtime backed by ``LocalRunDiscovery`` (fail-closed without daemon)."""

    supports_full_replay: bool = False

    def __init__(self, state_home: Path) -> None:
        self._discovery = LocalRunDiscovery(state_home)

    def list_runs(self) -> Sequence[DiscoveredRun]:
        return self._discovery.list_runs()

    def probe_run(self, identity: RunIdentity) -> RunProbeResult:
        for run in self._discovery.list_runs():
            if run.identity == identity:
                return RunProbeResult(identity=identity, exists=True, live=run.live, saved=run.saved)
        return RunProbeResult(identity=identity, exists=False, live=False, saved=False)

    def create_run(self, *, cwd: Path, title: str | None = None) -> DiscoveredRun:
        del cwd, title
        raise AcpProtocolError(
            AcpErrorCode.INTERNAL_ERROR,
            "runtime_daemon_unavailable",
            "No live Synth Code runtime daemon is connected for session/new",
        )

    def open_attachment(
        self,
        identity: RunIdentity,
        *,
        scope: AttachmentScope,
        handle: AttachmentHandle,
    ) -> AttachmentChannel:
        del identity, scope, handle
        raise AcpProtocolError(
            AcpErrorCode.INTERNAL_ERROR,
            "runtime_daemon_unavailable",
            "No live Synth Code runtime daemon is connected for attachment",
        )

    def reopen_saved_run(self, identity: RunIdentity) -> RunProbeResult:
        return RunProbeResult(identity=identity, exists=False, live=False, saved=False)

    def close_attachment(self, channel: AttachmentChannel) -> None:
        channel.close()

    def fetch_history_page(
        self,
        run_id: str,
        *,
        at_cursor: int | None,
        before: int | None,
    ) -> HistoryPage:
        del run_id, at_cursor, before
        raise AcpProtocolError(
            AcpErrorCode.FULL_REPLAY_UNAVAILABLE,
            "full_replay_unavailable",
            "Full transcript replay requires an attached live Synth runtime",
        )

    def fetch_events_after(self, run_id: str, *, after: int) -> Sequence[Mapping[str, Any]]:
        del run_id, after
        return ()

    def delivery_transport(self, run_id: str) -> DeliveryTransport:
        del run_id
        raise AcpProtocolError(
            AcpErrorCode.INTERNAL_ERROR,
            "runtime_daemon_unavailable",
            "No live Synth runtime delivery transport connected",
        )

    def control_transport(self, run_id: str) -> ControlTransport:
        del run_id
        raise AcpProtocolError(
            AcpErrorCode.INTERNAL_ERROR,
            "runtime_daemon_unavailable",
            "No live Synth runtime control transport connected",
        )

    def cancel_node(self, run_id: str, node_id: str) -> Mapping[str, Any]:
        del run_id, node_id
        return {"cancelled": False}

    def get_config_options(self, run_id: str) -> Sequence[ConfigOption]:
        del run_id
        return ()

    def set_config_option(
        self,
        run_id: str,
        *,
        config_id: str,
        value: str,
    ) -> Sequence[ConfigOption]:
        del run_id, config_id, value
        raise AcpProtocolError(
            AcpErrorCode.CONFIG_OPTION_INVALID,
            "config_unavailable",
            "No live Synth runtime connected for config changes",
        )

    def get_approval_preview(self, run_id: str, effect_id: str) -> ApprovalPreview | None:
        del run_id, effect_id
        return None

    def settle_approval(
        self,
        run_id: str,
        preview: ApprovalPreview,
        decision: ApprovalDecision,
    ) -> SettlementEvent:
        del run_id, preview, decision
        raise AcpProtocolError(
            AcpErrorCode.APPROVAL_AUTHORITY_DENIED,
            "runtime_daemon_unavailable",
            "No live Synth runtime connected for approval settlement",
        )

    def stream_turn(
        self,
        run_id: str,
        *,
        operation: str,
        turn_id: str | None,
        stop_event: threading.Event,
    ) -> Iterator[Mapping[str, Any]]:
        del run_id, operation, turn_id, stop_event
        return iter(())

    def list_roles(self, run_id: str) -> Sequence[RoleDescriptor]:
        del run_id
        return ()

    def read_evidence(self, run_id: str, evidence_id: str) -> EvidenceArtifact | None:
        del run_id, evidence_id
        return None
