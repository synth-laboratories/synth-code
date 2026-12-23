"""ACP runtime transport protocol and config option models (SUB-603)."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from ..native import NativeRuntimeRefused, product_version
from ..plugin_runtime.permissions import redact_detail
from ..session_client import (
    AttachmentChannel,
    AttachmentHandle,
    AttachmentScope,
    ControlTransport,
    DeliveryTransport,
    DiscoveredRun,
    RunIdentity,
    RunProbeResult,
)
from ..structured_approvals import ApprovalDecision, ApprovalPreview, SettlementEvent
from .extensions import EvidenceArtifact, RoleDescriptor
from .host_questions import DecidedElsewhere
from .protocol import AcpErrorCode, AcpProtocolError

__all__ = [
    "AcpSessionRuntime",
    "ClientRequester",
    "ConfigOption",
    "ConfigOptionValue",
    "HistoryPage",
    "NotificationEmitter",
    "agent_version",
    "validate_config_option_change",
]

_SECRET_KEY_MARKERS = ("api_key", "apikey", "secret", "password", "token", "auth_header", "credential")

NotificationEmitter = Callable[[str, Mapping[str, Any]], None]


def agent_version() -> str:
    """The installed version; ``source`` for a checkout, which has no distribution metadata."""
    try:
        return product_version()
    except NativeRuntimeRefused:
        return "source"


class ClientRequester(Protocol):
    """Ask the ACP host and wait for its answer.

    Raises ``Unanswered`` when the question ends without one.
    """

    def __call__(
        self, method: str, params: Mapping[str, Any], *, decided: DecidedElsewhere | None = None
    ) -> Mapping[str, Any]: ...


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
    """Runtime boundary consumed by ``AcpSessionBridge`` (backed by daemon or test twin).

    Calls name the whole run identity: two workspaces can each have a run called ``main``.
    """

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
        run: RunIdentity,
        *,
        at_cursor: int | None,
        before: int | None,
    ) -> HistoryPage: ...

    def fetch_events_after(self, run: RunIdentity, *, after: int) -> Sequence[Mapping[str, Any]]: ...

    def delivery_transport(self, run: RunIdentity) -> DeliveryTransport: ...

    def control_transport(self, run: RunIdentity) -> ControlTransport: ...

    def cancel_prompt(self, run: RunIdentity, operation: str) -> str | None: ...

    def cancel_node(self, run: RunIdentity, node_id: str) -> Mapping[str, Any]: ...

    def get_config_options(self, run: RunIdentity) -> Sequence[ConfigOption]: ...

    def set_config_option(
        self,
        run: RunIdentity,
        *,
        config_id: str,
        value: str,
    ) -> Sequence[ConfigOption]: ...

    def get_approval_preview(self, run: RunIdentity, effect_id: str) -> ApprovalPreview | None: ...

    def settle_approval(
        self,
        run: RunIdentity,
        preview: ApprovalPreview,
        decision: ApprovalDecision,
    ) -> SettlementEvent: ...

    def stream_turn(
        self,
        run: RunIdentity,
        *,
        operation: str,
        turn_id: str | None,
        stop_event: threading.Event,
    ) -> Iterator[Mapping[str, Any]]: ...

    def list_roles(self, run: RunIdentity) -> Sequence[RoleDescriptor]: ...

    def read_evidence(self, run: RunIdentity, evidence_id: str) -> EvidenceArtifact | None: ...
