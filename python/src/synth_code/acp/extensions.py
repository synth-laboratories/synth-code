"""ACP subagent projection (standard vs legacy fallback) and negotiated ``_synth/*`` extensions (SUB-603).

Standard ``clientCapabilities.subagents`` peers receive child-session announcements on
the true parent before any child traffic, explicit child config, and linked inter-agent
messages (read/inspect and cancel-if-allowed only; direct prompt/load/reconfigure on
children is refused fail-closed).

Legacy peers — including Poolside Assistants advertising only ``_meta["subagent-transcript"]``
without standard ``clientCapabilities.subagents`` — receive readable parent ``tool_call``
and concise ``tool_call_update`` fallbacks on the parent session.

Opted-in ``_synth/roles/list``, ``_synth/roles/send``, and ``_synth/evidence/read`` extensions
operate strictly on root sessions and are gated by both ``initialize`` negotiation and
``PermissionEnforcer`` runtime dispatch checks.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any
from uuid import uuid4

from ..plugin_runtime.permissions import (
    DispatchChannel,
    DispatchRequest,
    PermissionEnforcer,
    redact_detail,
)
from ..session_client.targets import normalize_role_name
from .protocol import (
    AcpErrorCode,
    AcpMethod,
    AcpProtocolError,
    AuthorizedRoots,
    ClientCapabilities,
    SubagentMode,
)

__all__ = [
    "ACP_EXTENSION_PACKAGE_ID",
    "ACP_EXTENSION_PACKAGE_REVISION",
    "ChildSessionRecord",
    "EvidenceArtifact",
    "InterAgentMessage",
    "RoleDescriptor",
    "SubagentProjector",
    "SynthExtensionHandler",
    "make_child_session_id",
]

ACP_EXTENSION_PACKAGE_ID = "synth.acp"
ACP_EXTENSION_PACKAGE_REVISION = "v1"
_MAX_FALLBACK_RESULT_CHARS = 480

_FORBIDDEN_CHILD_METHODS = frozenset(
    {
        AcpMethod.SESSION_PROMPT.value,
        AcpMethod.SESSION_LOAD.value,
        AcpMethod.SESSION_RESUME.value,
        AcpMethod.SESSION_SET_CONFIG_OPTION.value,
        AcpMethod.SYNTH_ROLES_LIST.value,
        AcpMethod.SYNTH_ROLES_SEND.value,
        AcpMethod.SYNTH_EVIDENCE_READ.value,
    }
)


def make_child_session_id(root_session_id: str, node_id: str) -> str:
    """Derive a deterministic opaque ACP child session ID bound to ``(root_session_id, node_id)``."""
    digest = hashlib.sha256(f"{root_session_id}:{node_id}".encode("utf-8")).hexdigest()[:16]
    return f"child-{digest}"


def _concise_text(text: str, *, limit: int = _MAX_FALLBACK_RESULT_CHARS) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


def _node_state_to_tool_status(state: str) -> str:
    lowered = state.strip().lower()
    if lowered in {"completed", "done", "closed", "succeeded"}:
        return "completed"
    if lowered in {"failed", "error", "refused", "timed_out"}:
        return "failed"
    if lowered in {"cancelled", "canceled"}:
        return "cancelled"
    if lowered in {"queued", "pending"}:
        return "pending"
    return "in_progress"


def _redact_mapping(value: Any) -> Any:
    if isinstance(value, str):
        clean, _ = redact_detail(value)
        return clean
    if isinstance(value, Mapping):
        sanitized: dict[str, Any] = {}
        for key, item in value.items():
            key_str = str(key)
            lowered = key_str.lower()
            if any(tok in lowered for tok in ("api_key", "apikey", "secret", "password", "token", "auth_header")):
                sanitized[key_str] = "[REDACTED]"
            else:
                sanitized[key_str] = _redact_mapping(item)
        return sanitized
    if isinstance(value, (list, tuple)):
        return [_redact_mapping(item) for item in value]
    return value


@dataclass(frozen=True, slots=True)
class ChildSessionRecord:
    """Tracked delegated child session attached to a Synth root session."""

    child_session_id: str
    parent_session_id: str
    root_session_id: str
    node_id: str
    node_class: str
    state: str
    assignment: str
    provider: str | None = None
    model: str | None = None
    effort: str | None = None
    service_tier: str | None = None
    result: str | None = None
    can_cancel: bool = True
    source_turn_id: str | None = None

    def config_dict(self) -> dict[str, Any]:
        config: dict[str, Any] = {}
        if self.provider is not None:
            config["provider"] = self.provider
        if self.model is not None:
            config["model"] = self.model
        if self.effort is not None:
            config["effort"] = self.effort
        if self.service_tier is not None:
            config["serviceTier"] = self.service_tier
        return config


@dataclass(frozen=True, slots=True)
class InterAgentMessage:
    """Linked parent<->child inter-agent message event."""

    message_id: str
    from_id: str
    to_id: str
    parent_session_id: str
    child_session_id: str
    summary: str
    seq: int


@dataclass(frozen=True, slots=True)
class RoleDescriptor:
    """Run role metadata exposed through ``_synth/roles/list`` (distinct from ACP children)."""

    role: str
    display_label: str
    provider: str | None
    model: str | None
    effort: str | None
    tier: str | None
    readiness: str
    execution_phase: str
    armed_signals: tuple[str, ...]
    freshness: str
    allowed_actions: tuple[str, ...]
    target_revision: str
    is_run_role: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "displayLabel": self.display_label,
            "provider": self.provider,
            "model": self.model,
            "effort": self.effort,
            "serviceTier": self.tier,
            "readiness": self.readiness,
            "executionPhase": self.execution_phase,
            "armedSignals": list(self.armed_signals),
            "freshness": self.freshness,
            "allowedActions": list(self.allowed_actions),
            "targetRevision": self.target_revision,
            "isRunRole": self.is_run_role,
        }


@dataclass(frozen=True, slots=True)
class EvidenceArtifact:
    """Bounded evidence record exposed through ``_synth/evidence/read``."""

    evidence_id: str
    source_id: str
    view_id: str
    revision: str
    freshness: str
    summary: str
    project_root: str
    data: Mapping[str, Any]
    measured_at: str | None = None
    trial_id: str | None = None
    cohort: str | None = None
    source_paths: tuple[str, ...] = ()

    def to_safe_dict(self) -> dict[str, Any]:
        clean_summary, _ = redact_detail(self.summary)
        return {
            "evidenceId": self.evidence_id,
            "sourceId": self.source_id,
            "viewId": self.view_id,
            "revision": self.revision,
            "measuredAt": self.measured_at,
            "trialId": self.trial_id,
            "cohort": self.cohort,
            "freshness": self.freshness,
            "summary": clean_summary,
            "data": _redact_mapping(self.data),
        }


class SubagentProjector:
    """Projects delegated child nodes onto standard ACP subagent updates or legacy tool fallbacks."""

    def __init__(self, mode: SubagentMode) -> None:
        if not isinstance(mode, SubagentMode):
            raise TypeError("SubagentProjector.mode must be a SubagentMode")
        self._mode = mode
        self._by_child_id: dict[str, ChildSessionRecord] = {}
        self._by_node_key: dict[tuple[str, str], str] = {}
        self._announced: set[str] = set()

    @property
    def mode(self) -> SubagentMode:
        return self._mode

    def is_child_session(self, session_id: str) -> bool:
        return session_id in self._by_child_id

    def get_child(self, child_session_id: str) -> ChildSessionRecord | None:
        return self._by_child_id.get(child_session_id)

    def children_for_root(self, root_session_id: str) -> tuple[ChildSessionRecord, ...]:
        return tuple(
            rec for rec in self._by_child_id.values() if rec.root_session_id == root_session_id
        )

    def active_descendants_for_turn(
        self,
        root_session_id: str,
        turn_id: str | None,
    ) -> tuple[ChildSessionRecord, ...]:
        active_states = {"queued", "pending", "running", "in_progress", "dispatched"}
        result: list[ChildSessionRecord] = []
        for rec in self._by_child_id.values():
            if rec.root_session_id != root_session_id:
                continue
            if rec.state.strip().lower() not in active_states:
                continue
            if turn_id is None or rec.source_turn_id in (None, turn_id):
                result.append(rec)
        return tuple(result)

    def assert_not_child_mutation(self, session_id: str, method: AcpMethod | str) -> None:
        """Fail closed when a client attempts prompt/load/reconfigure/extensions on a child session."""
        method_name = method.value if isinstance(method, AcpMethod) else method
        if session_id in self._by_child_id and method_name in _FORBIDDEN_CHILD_METHODS:
            rec = self._by_child_id[session_id]
            raise AcpProtocolError(
                AcpErrorCode.CHILD_SESSION_FORBIDDEN,
                "child_session_mutation_forbidden",
                f"Method {method_name!r} is forbidden on delegated child session {session_id!r}; "
                "children support inspect and cancel-if-allowed only",
                data={
                    "childSessionId": session_id,
                    "parentSessionId": rec.parent_session_id,
                    "nodeId": rec.node_id,
                    "method": method_name,
                },
            )

    def require_child_cancel_allowed(self, child_session_id: str) -> ChildSessionRecord:
        rec = self._by_child_id.get(child_session_id)
        if rec is None:
            raise AcpProtocolError(
                AcpErrorCode.SESSION_NOT_FOUND,
                "child_session_not_found",
                f"Child session {child_session_id!r} was not found",
                data={"childSessionId": child_session_id},
            )
        if not rec.can_cancel:
            raise AcpProtocolError(
                AcpErrorCode.PERMISSION_DENIED,
                "child_cancel_forbidden",
                f"Cancelling child session {child_session_id!r} is not permitted",
                data={"childSessionId": child_session_id, "nodeId": rec.node_id},
            )
        return rec

    def resolve_parent_session_id(self, root_session_id: str, parent_node_or_role: str) -> str:
        """Resolve the true parent session ID (root session or parent child session)."""
        if parent_node_or_role in {"", "core", root_session_id}:
            return root_session_id
        existing_child = self._by_node_key.get((root_session_id, parent_node_or_role))
        if existing_child is not None:
            return existing_child
        return root_session_id

    def upsert_child(
        self,
        *,
        root_session_id: str,
        node_id: str,
        parent: str = "core",
        state: str = "queued",
        node_class: str = "subagent",
        assignment: str = "",
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        service_tier: str | None = None,
        result: str | None = None,
        can_cancel: bool = True,
        source_turn_id: str | None = None,
    ) -> tuple[ChildSessionRecord, list[dict[str, Any]]]:
        """Register or update a child session and return ordered ``session/update`` payloads.

        In ``SubagentMode.STANDARD``, always emits ``subagent_session_created`` on the true
        parent BEFORE any child-session update. In ``LEGACY_META_FALLBACK`` / ``NONE`` modes,
        emits readable parent ``tool_call`` + concise ``tool_call_update`` fallbacks only.
        """
        key = (root_session_id, node_id)
        child_id = self._by_node_key.get(key) or make_child_session_id(root_session_id, node_id)
        existing = self._by_child_id.get(child_id)
        parent_session_id = (
            existing.parent_session_id
            if existing is not None
            else self.resolve_parent_session_id(root_session_id, parent)
        )
        record = ChildSessionRecord(
            child_session_id=child_id,
            parent_session_id=parent_session_id,
            root_session_id=root_session_id,
            node_id=node_id,
            node_class=node_class,
            state=state,
            assignment=assignment or (existing.assignment if existing else ""),
            provider=provider if provider is not None else (existing.provider if existing else None),
            model=model if model is not None else (existing.model if existing else None),
            effort=effort if effort is not None else (existing.effort if existing else None),
            service_tier=(
                service_tier if service_tier is not None else (existing.service_tier if existing else None)
            ),
            result=result if result is not None else (existing.result if existing else None),
            can_cancel=can_cancel if existing is None else existing.can_cancel,
            source_turn_id=(
                source_turn_id
                if source_turn_id is not None
                else (existing.source_turn_id if existing else None)
            ),
        )
        self._by_node_key[key] = child_id
        self._by_child_id[child_id] = record

        updates: list[dict[str, Any]] = []
        first_announcement = child_id not in self._announced
        if self._mode is SubagentMode.STANDARD:
            if first_announcement:
                self._announced.add(child_id)
                updates.append(
                    {
                        "sessionId": record.parent_session_id,
                        "update": {
                            "sessionUpdate": "subagent_session_created",
                            "childSessionId": record.child_session_id,
                            "parentSessionId": record.parent_session_id,
                            "nodeId": record.node_id,
                            "nodeClass": record.node_class,
                            "assignment": record.assignment,
                            "status": record.state,
                            "config": record.config_dict(),
                            "capabilities": {
                                "inspect": True,
                                "cancel": record.can_cancel,
                                "prompt": False,
                                "load": False,
                                "setConfigOption": False,
                            },
                        },
                    }
                )
            if not first_announcement or record.result is not None:
                status_update: dict[str, Any] = {
                    "sessionUpdate": "subagent_status",
                    "childSessionId": record.child_session_id,
                    "parentSessionId": record.parent_session_id,
                    "nodeId": record.node_id,
                    "status": record.state,
                }
                if record.result is not None:
                    status_update["result"] = _concise_text(record.result)
                updates.append({"sessionId": record.child_session_id, "update": status_update})
            return record, updates

        # Legacy Poolside `_meta["subagent-transcript"]`-only or non-subagent peer fallback.
        tool_call_id = f"subagent:{record.node_id}"
        title = f"Subagent: {_concise_text(record.assignment or record.node_id, limit=96)}"
        tool_status = _node_state_to_tool_status(record.state)
        if first_announcement:
            self._announced.add(child_id)
            updates.append(
                {
                    "sessionId": record.root_session_id,
                    "update": {
                        "sessionUpdate": "tool_call",
                        "toolCallId": tool_call_id,
                        "title": title,
                        "kind": "other",
                        "status": tool_status,
                        "_meta": {
                            "fallback": "parent_tool",
                            "nodeId": record.node_id,
                            "parent": parent,
                            "subagentMode": self._mode.value,
                        },
                    },
                }
            )
        if not first_announcement or record.result is not None:
            summary_text = (
                _concise_text(record.result)
                if record.result is not None
                else f"Subagent {record.node_id} status: {record.state}"
            )
            updates.append(
                {
                    "sessionId": record.root_session_id,
                    "update": {
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": tool_call_id,
                        "status": tool_status,
                        "content": [
                            {"type": "content", "content": {"type": "text", "text": summary_text}}
                        ],
                        "_meta": {
                            "fallback": "parent_tool",
                            "nodeId": record.node_id,
                            "subagentMode": self._mode.value,
                        },
                    },
                }
            )
        return record, updates

    def project_inter_agent_message(
        self,
        *,
        root_session_id: str,
        node_id: str,
        message_id: str,
        from_id: str,
        to_id: str,
        summary: str,
        seq: int,
    ) -> list[dict[str, Any]]:
        """Emit linked inter-agent message update (or concise parent tool update on legacy peers)."""
        key = (root_session_id, node_id)
        child_id = self._by_node_key.get(key)
        updates: list[dict[str, Any]] = []
        if child_id is None:
            rec, announce_updates = self.upsert_child(
                root_session_id=root_session_id,
                node_id=node_id,
                state="running",
            )
            updates.extend(announce_updates)
            child_id = rec.child_session_id
        else:
            rec = self._by_child_id[child_id]

        msg = InterAgentMessage(
            message_id=message_id,
            from_id=from_id,
            to_id=to_id,
            parent_session_id=rec.parent_session_id,
            child_session_id=rec.child_session_id,
            summary=_concise_text(summary),
            seq=seq,
        )
        if self._mode is SubagentMode.STANDARD:
            updates.append(
                {
                    "sessionId": msg.parent_session_id,
                    "update": {
                        "sessionUpdate": "inter_agent_message",
                        "messageId": msg.message_id,
                        "fromId": msg.from_id,
                        "toId": msg.to_id,
                        "parentSessionId": msg.parent_session_id,
                        "childSessionId": msg.child_session_id,
                        "summary": msg.summary,
                        "seq": msg.seq,
                    },
                }
            )
            return updates

        updates.append(
            {
                "sessionId": rec.root_session_id,
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": f"subagent:{rec.node_id}",
                    "status": _node_state_to_tool_status(rec.state),
                    "content": [
                        {
                            "type": "content",
                            "content": {
                                "type": "text",
                                "text": f"[{msg.from_id} -> {msg.to_id}] {msg.summary}",
                            },
                        }
                    ],
                    "_meta": {
                        "fallback": "parent_tool",
                        "nodeId": rec.node_id,
                        "messageId": msg.message_id,
                    },
                },
            }
        )
        return updates

    def mark_child_state(self, child_session_id: str, state: str) -> ChildSessionRecord | None:
        rec = self._by_child_id.get(child_session_id)
        if rec is None:
            return None
        updated = replace(rec, state=state)
        self._by_child_id[child_session_id] = updated
        return updated


class SynthExtensionHandler:
    """Executes negotiated ``_synth/*`` root-session extensions under ``PermissionEnforcer``."""

    def __init__(
        self,
        *,
        capabilities: ClientCapabilities,
        authorized_roots: AuthorizedRoots,
        permissions: PermissionEnforcer,
        subagents: SubagentProjector,
    ) -> None:
        self._capabilities = capabilities
        self._authorized_roots = authorized_roots
        self._permissions = permissions
        self._subagents = subagents

    def _require_negotiated(self, method: AcpMethod, session_id: str) -> None:
        self._subagents.assert_not_child_mutation(session_id, method)
        if not self._capabilities.extensions.supports(method):
            raise AcpProtocolError(
                AcpErrorCode.EXTENSION_NOT_NEGOTIATED,
                "extension_not_negotiated",
                f"Extension {method.value!r} was not negotiated during initialize",
                data={"method": method.value},
            )

    def _dispatch_permission_check(
        self,
        *,
        project_root: str,
        session_id: str,
        action: str,
        effect: Callable[[], Any],
        read_paths: tuple[str, ...] = (),
        message_recipient: str | None = None,
    ) -> Any:
        request = DispatchRequest(
            dispatch_id=f"acp-{uuid4().hex[:12]}",
            channel=DispatchChannel.CLIENT_RPC,
            package_id=ACP_EXTENSION_PACKAGE_ID,
            package_revision=ACP_EXTENSION_PACKAGE_REVISION,
            project_root=project_root,
            role="core",
            session_id=session_id,
            action=action,
            read_paths=read_paths,
            message_recipient=message_recipient,
        )
        result = self._permissions.dispatch(request, effect)
        if not result.receipt.allowed:
            raise AcpProtocolError(
                AcpErrorCode.PERMISSION_DENIED,
                result.receipt.code.value,
                f"Permission denied for {action}: {result.receipt.detail}",
                data={
                    "receiptId": result.receipt.receipt_id,
                    "decisionCode": result.receipt.code.value,
                    "action": action,
                },
            )
        return result.value

    def handle_roles_list(
        self,
        *,
        session_id: str,
        project_root: str,
        list_roles_fn: Callable[[], Sequence[RoleDescriptor]],
    ) -> dict[str, Any]:
        self._require_negotiated(AcpMethod.SYNTH_ROLES_LIST, session_id)
        self._authorized_roots.require_authorized(project_root, field_name="projectRoot")
        roles: Sequence[RoleDescriptor] = self._dispatch_permission_check(
            project_root=project_root,
            session_id=session_id,
            action=AcpMethod.SYNTH_ROLES_LIST.value,
            effect=list_roles_fn,
        )
        return {
            "sessionId": session_id,
            "roles": [role.to_dict() for role in roles],
        }

    def handle_roles_send(
        self,
        *,
        session_id: str,
        project_root: str,
        raw_role: object,
        text: object,
        operation_id: str | None,
        send_role_fn: Callable[[str, str, str | None], Mapping[str, Any]],
    ) -> dict[str, Any]:
        self._require_negotiated(AcpMethod.SYNTH_ROLES_SEND, session_id)
        self._authorized_roots.require_authorized(project_root, field_name="projectRoot")
        if not isinstance(raw_role, str) or not raw_role.strip():
            raise AcpProtocolError(
                AcpErrorCode.INVALID_PARAMS,
                "invalid_role",
                "role must be a non-empty string",
            )
        try:
            canonical_role = normalize_role_name(raw_role)
        except Exception as exc:
            raise AcpProtocolError(
                AcpErrorCode.INVALID_PARAMS,
                "unknown_role",
                str(exc),
                data={"role": raw_role},
            ) from exc
        if not isinstance(text, str) or not text.strip():
            raise AcpProtocolError(
                AcpErrorCode.INVALID_PARAMS,
                "invalid_message_text",
                "text must be a non-empty string",
            )
        receipt = self._dispatch_permission_check(
            project_root=project_root,
            session_id=session_id,
            action=AcpMethod.SYNTH_ROLES_SEND.value,
            message_recipient=canonical_role,
            effect=lambda: send_role_fn(canonical_role, text, operation_id),
        )
        return {
            "sessionId": session_id,
            "role": canonical_role,
            **dict(receipt),
        }

    def handle_evidence_read(
        self,
        *,
        session_id: str,
        project_root: str,
        evidence_id: object,
        read_evidence_fn: Callable[[str], EvidenceArtifact | None],
    ) -> dict[str, Any]:
        self._require_negotiated(AcpMethod.SYNTH_EVIDENCE_READ, session_id)
        self._authorized_roots.require_authorized(project_root, field_name="projectRoot")
        if not isinstance(evidence_id, str) or not evidence_id.strip():
            raise AcpProtocolError(
                AcpErrorCode.INVALID_PARAMS,
                "invalid_evidence_id",
                "evidenceId must be a non-empty string",
            )
        artifact = read_evidence_fn(evidence_id.strip())
        if artifact is None:
            raise AcpProtocolError(
                AcpErrorCode.SESSION_NOT_FOUND,
                "evidence_not_found",
                f"Evidence {evidence_id!r} was not found for session {session_id!r}",
                data={"evidenceId": evidence_id},
            )
        # Fail closed on cross-project evidence reads before dispatching.
        self._authorized_roots.require_authorized(artifact.project_root, field_name="evidenceProjectRoot")
        for path in artifact.source_paths:
            self._authorized_roots.require_authorized(path, field_name="evidenceSourcePath")
        read_paths = artifact.source_paths or (artifact.project_root,)
        safe_payload = self._dispatch_permission_check(
            project_root=project_root,
            session_id=session_id,
            action=AcpMethod.SYNTH_EVIDENCE_READ.value,
            read_paths=read_paths,
            effect=artifact.to_safe_dict,
        )
        return {
            "sessionId": session_id,
            "evidence": safe_payload,
        }
