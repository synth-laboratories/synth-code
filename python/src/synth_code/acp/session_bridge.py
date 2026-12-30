"""ACP session bridge over Synth's shared session_client, ApprovalCoordinator, and permissions (SUB-603).

Implements:
- Authorized-root scoping for ``session/list``, ``session/new``, ``session/load``, and ``session/resume``
- Full permitted transcript replay on ``session/load`` via internal pagination (never a 180-event tail)
- Stable ``InputTracker`` operation IDs on ``session/prompt`` with reconnect deduplication
- Foreground-scoped ``session/cancel`` preserving unrelated background monitors
- Non-destructive detach on stdio EOF (leaving the Synth run alive)
- Eligible-only ``session/set_config_option`` without invented values, exported secrets, or
  auto-authorized paid use
"""

from __future__ import annotations

import threading
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from ..edition import BUILD_EDITION, Edition
from ..plugin_runtime.permissions import PermissionEnforcer
from ..session_client import (
    AttachmentHandle,
    AttachmentScope,
    AuthoredDraft,
    ChangeBatch,
    DeliveryReconciliationError,
    DiscoveredRun,
    InputTracker,
    OperationConflictError,
    RunIdentity,
    SessionAttachError,
    SessionAttachmentManager,
    SessionNotFoundError,
    SessionStateReducer,
    TurnController,
)
from ..structured_approvals import ApprovalCoordinator, ApprovalPreview
from .approvals_bridge import AcpApprovalBridge
from .extensions import SubagentProjector, SynthExtensionHandler
from .prompt_admission import Admission, find_delivered, submit_prompt
from .protocol import (
    ACP_PROTOCOL_VERSION,
    SYNTH_ACP_AGENT_NAME,
    SYNTH_ACP_AGENT_TITLE,
    AcpErrorCode,
    AcpMethod,
    AcpProtocolError,
    AgentCapabilities,
    AuthorizedRoots,
    ClientCapabilities,
    NegotiatedExtensions,
    StopReason,
)
from .runtime import (
    AcpSessionRuntime,
    ClientRequester,
    ConfigOption,
    ConfigOptionValue,
    HistoryPage,
    NotificationEmitter,
    agent_version,
    validate_config_option_change,
)
from .translation import (
    derive_operation_id,
    emit_live_frame,
    extract_prompt_text,
    forward_mcp_servers,
    ignored_mcp_servers,
    phase_to_stop_reason,
    project_turn_event,
    transcript_entry_to_update,
)

if TYPE_CHECKING:
    from ..mcp_host.registry import Home as McpHome

__all__ = [
    "MAX_REPLAY_PAGES",
    "AcpSessionBridge",
    "AcpSessionRuntime",
    "ConfigOption",
    "ConfigOptionValue",
    "HistoryPage",
]

MAX_REPLAY_PAGES = 10_000


@dataclass(slots=True)
class _ForegroundPrompt:
    """The one prompt this connection is waiting on."""

    operation: str
    turn_id: str | None = None
    submitted: bool = False
    cancel_asked: bool = False


@dataclass(slots=True)
class _AttachedSession:
    session_id: str
    identity: RunIdentity
    attachment_manager: SessionAttachmentManager
    handle: AttachmentHandle
    reducer: SessionStateReducer
    input_tracker: InputTracker
    turn_controller: TurnController
    prompt_stop_event: threading.Event
    forwarded_mcp_servers: tuple[dict[str, Any], ...] = ()
    prompt: _ForegroundPrompt | None = None
    detached: bool = False


class AcpSessionBridge:
    """Bridges ACP v1 requests onto Synth's shared session client and runtime authorities."""

    def __init__(
        self,
        runtime: AcpSessionRuntime,
        *,
        authorized_roots: AuthorizedRoots,
        approval_coordinator: ApprovalCoordinator | None = None,
        permissions: PermissionEnforcer | None = None,
        edition: Edition = BUILD_EDITION,
        allow_host_approvals: bool = False,
        server_extensions: NegotiatedExtensions | None = None,
        mcp_home: McpHome | None = None,
        allowed_mcp_identities: frozenset[str] | None = None,
    ) -> None:
        self._runtime = runtime
        self._authorized_roots = authorized_roots
        self._approvals = AcpApprovalBridge(
            runtime,
            approval_coordinator or ApprovalCoordinator(),
            edition=edition,
        )
        self._permissions = permissions or PermissionEnforcer()
        self._edition = edition
        self._allow_host_approvals = allow_host_approvals
        self._server_extensions = server_extensions or NegotiatedExtensions(
            roles_list=True,
            roles_send=True,
            evidence_read=True,
        )
        self._mcp_home = mcp_home
        self._allowed_mcp_identities = allowed_mcp_identities
        self._lock = threading.RLock()
        self._capabilities: ClientCapabilities | None = None
        self._subagents: SubagentProjector | None = None
        self._extensions: SynthExtensionHandler | None = None
        self._sessions: dict[str, _AttachedSession] = {}
        self._detached_connection = False

    @property
    def capabilities(self) -> ClientCapabilities | None:
        return self._capabilities

    @property
    def subagents(self) -> SubagentProjector | None:
        return self._subagents

    def initialize(self, params: Mapping[str, Any]) -> dict[str, Any]:
        caps = ClientCapabilities.from_initialize_params(
            params,
            server_allow_host_approvals=self._allow_host_approvals,
            server_extensions=self._server_extensions,
        )
        projector = SubagentProjector(caps.subagent_mode)
        ext_handler = SynthExtensionHandler(
            capabilities=caps,
            authorized_roots=self._authorized_roots,
            permissions=self._permissions,
            subagents=projector,
        )
        with self._lock:
            self._capabilities = caps
            self._subagents = projector
            self._extensions = ext_handler

        agent_caps = AgentCapabilities(
            load_session=bool(self._runtime.supports_full_replay),
            resume_session=True,
            list_sessions=True,
            subagents=True,
            subagent_mode=caps.subagent_mode,
            permission_authority=caps.permission_authority,
            extensions=caps.extensions,
        )
        return {
            "protocolVersion": ACP_PROTOCOL_VERSION,
            "agentInfo": {
                "name": SYNTH_ACP_AGENT_NAME,
                "title": SYNTH_ACP_AGENT_TITLE,
                "version": agent_version(),
            },
            "agentCapabilities": agent_caps.to_dict(),
            "authMethods": [],
        }

    def list_sessions(self, params: Mapping[str, Any]) -> dict[str, Any]:
        self._require_initialized()
        raw_cwd = params.get("cwd")
        filter_cwd: Path | None = (
            self._authorized_roots.require_authorized(raw_cwd, field_name="cwd")
            if raw_cwd is not None
            else None
        )
        sessions_out: list[dict[str, Any]] = []
        for run in self._runtime.list_runs():
            if not self._authorized_roots.is_authorized(run.identity.workspace):
                continue
            ws_resolved = Path(run.identity.workspace).expanduser().resolve(strict=False)
            if filter_cwd is not None and ws_resolved != filter_cwd:
                continue
            sessions_out.append(
                {
                    "sessionId": run.identity.opaque_handle,
                    "cwd": str(ws_resolved),
                    "title": run.title or run.identity.run_id,
                    "_meta": {"runId": run.identity.run_id, "live": run.live, "saved": run.saved},
                }
            )
        return {"sessions": sessions_out}

    def _mcp_metadata(self, params: Mapping[str, Any]) -> dict[str, Any]:
        # An unconfigured bridge has no authority to accept a host's server definitions.
        if self._mcp_home is None and self._allowed_mcp_identities is None:
            return {"ignoredMcpServers": ignored_mcp_servers(params)}
        servers = forward_mcp_servers(
            params, mcp_home=self._mcp_home, allowed_identities=self._allowed_mcp_identities
        )
        return {"forwardedMcpServers": servers}

    def new_session(self, params: Mapping[str, Any]) -> dict[str, Any]:
        self._require_initialized()
        cwd = self._authorized_roots.require_authorized(params.get("cwd"), field_name="cwd")
        raw_title = params.get("title")
        if raw_title is not None and not isinstance(raw_title, str):
            raise AcpProtocolError(AcpErrorCode.INVALID_PARAMS, "invalid_title", "title must be a string")
        mcp_metadata = self._mcp_metadata(params)
        created = self._runtime.create_run(cwd=cwd, title=raw_title)
        attached = self._attach_run(created.identity, allow_reopen=False)
        attached.forwarded_mcp_servers = tuple(mcp_metadata.get("forwardedMcpServers", ()))
        return {
            "sessionId": attached.session_id,
            "configOptions": self._serialize_config_options(created.identity),
            "_meta": {
                "runId": created.identity.run_id,
                "cwd": str(cwd),
                **mcp_metadata,
            },
        }

    def load_session(
        self,
        params: Mapping[str, Any],
        *,
        emit_notification: NotificationEmitter,
    ) -> dict[str, Any]:
        caps = self._require_initialized()
        if not self._runtime.supports_full_replay:
            raise AcpProtocolError(
                AcpErrorCode.FULL_REPLAY_UNAVAILABLE,
                "full_replay_unavailable",
                "session/load is unavailable because full transcript paging is not supported",
            )
        session_id = self._require_session_id(params)
        self._require_subagents().assert_not_child_mutation(session_id, AcpMethod.SESSION_LOAD)
        mcp_metadata = self._mcp_metadata(params)
        discovered = self._resolve_authorized_run(session_id, raw_cwd=params.get("cwd"))
        attached = self._attach_run(discovered.identity, allow_reopen=True)
        attached.forwarded_mcp_servers = tuple(mcp_metadata.get("forwardedMcpServers", ()))
        run_id = attached.identity.run_id

        initial = self._runtime.fetch_history_page(attached.identity, at_cursor=None, before=None)
        attached.reducer.apply_snapshot(initial.history, initial.state)
        anchor_cursor = attached.reducer.history_cursor
        pages_fetched = 1
        while attached.reducer.history_before is not None and attached.reducer.history_before > 0:
            if pages_fetched >= MAX_REPLAY_PAGES:
                raise AcpProtocolError(
                    AcpErrorCode.FULL_REPLAY_UNAVAILABLE,
                    "replay_page_limit_exceeded",
                    f"Transcript replay exceeded {MAX_REPLAY_PAGES} pages without reaching origin",
                )
            older = self._runtime.fetch_history_page(
                attached.identity, at_cursor=anchor_cursor, before=attached.reducer.history_before
            )
            attached.reducer.apply_older_page(older.history, older.state)
            pages_fetched += 1

        tail_events = tuple(self._runtime.fetch_events_after(attached.identity, after=attached.reducer.cursor))
        if tail_events:
            max_seq = max(int(ev["seq"]) for ev in tail_events)
            attached.reducer.apply_changes(
                ChangeBatch(after=attached.reducer.cursor, through=max_seq, events=tail_events),
                strict=True,
            )
        attached.reducer.mark_caught_up()

        view = attached.reducer.view()
        replayed_count = 0
        for entry in view.transcript:
            update = transcript_entry_to_update(attached.session_id, entry)
            if update is not None:
                emit_notification(AcpMethod.SESSION_UPDATE.value, update)
                replayed_count += 1

        projector = self._require_subagents()
        for node in view.nodes:
            _, updates = projector.upsert_child(
                root_session_id=attached.session_id,
                node_id=node.node_id,
                parent=node.parent,
                state=node.state,
                node_class=node.node_class,
                assignment=node.assignment,
                result=node.result,
            )
            for upd in updates:
                emit_notification(AcpMethod.SESSION_UPDATE.value, upd)

        return {
            "configOptions": self._serialize_config_options(attached.identity),
            "_meta": {
                "sessionId": attached.session_id,
                "runId": run_id,
                "cursor": view.cursor,
                "replayedEvents": replayed_count,
                "pagesFetched": pages_fetched,
                "fullReplay": True,
                "subagentMode": caps.subagent_mode.value,
                **mcp_metadata,
            },
        }

    def resume_session(self, params: Mapping[str, Any]) -> dict[str, Any]:
        self._require_initialized()
        session_id = self._require_session_id(params)
        self._require_subagents().assert_not_child_mutation(session_id, AcpMethod.SESSION_RESUME)
        mcp_metadata = self._mcp_metadata(params)
        discovered = self._resolve_authorized_run(session_id, raw_cwd=params.get("cwd"))
        attached = self._attach_run(discovered.identity, allow_reopen=True)
        attached.forwarded_mcp_servers = tuple(mcp_metadata.get("forwardedMcpServers", ()))
        run_id = attached.identity.run_id

        if self._runtime.supports_full_replay:
            initial = self._runtime.fetch_history_page(attached.identity, at_cursor=None, before=None)
            attached.reducer.apply_snapshot(initial.history, initial.state)
            attached.reducer.mark_caught_up()

        active_core = next(
            (t.turn_id for t in attached.reducer.active_turns.values() if t.role == "core"),
            None,
        )
        return {
            "configOptions": self._serialize_config_options(attached.identity),
            "_meta": {
                "sessionId": attached.session_id,
                "runId": run_id,
                "cursor": attached.reducer.cursor,
                "activeTurnId": active_core,
                **mcp_metadata,
            },
        }

    def prompt_session(
        self,
        params: Mapping[str, Any],
        *,
        emit_notification: NotificationEmitter,
        request_client: ClientRequester,
    ) -> dict[str, Any]:
        caps = self._require_initialized()
        session_id = self._require_session_id(params)
        self._require_subagents().assert_not_child_mutation(session_id, AcpMethod.SESSION_PROMPT)
        attached = self._require_attached(session_id)
        text = extract_prompt_text(params.get("prompt"))
        operation_id, _ = derive_operation_id(session_id, params)
        run = attached.identity

        admission = find_delivered(self._runtime.delivery_transport(run), operation=operation_id, text=text)
        if admission is not None and admission.stop is not None:
            return self._prompt_result(operation_id, admission)

        prompt = self._begin_prompt(attached, operation_id)
        stop_reason: StopReason | None = None
        try:
            if admission is None:
                admission = submit_prompt(attached.input_tracker, operation=operation_id, text=text)
                if admission.stop is not None:
                    return self._prompt_result(operation_id, admission)
            turn_id = admission.turn_id
            with self._lock:
                prompt.submitted, prompt.turn_id = True, turn_id
                cancel_asked = prompt.cancel_asked
            if cancel_asked:
                self._runtime.cancel_prompt(run, operation_id)
            for item in self._runtime.stream_turn(
                run,
                operation=operation_id,
                turn_id=turn_id,
                stop_event=attached.prompt_stop_event,
            ):
                if attached.detached or self._detached_connection:
                    return {
                        "stopReason": StopReason.CANCELLED.value,
                        "_meta": {
                            "operation": operation_id,
                            "turnId": turn_id,
                            "detached": True,
                            "runLeftAlive": True,
                        },
                    }
                item_type = item.get("type")
                if item_type == "live":
                    frame = item.get("frame")
                    if isinstance(frame, Mapping):
                        attached.reducer.apply_live_chunk(frame)
                        emit_live_frame(attached.session_id, frame, emit_notification)
                elif item_type == "event":
                    event = item.get("event")
                    if isinstance(event, Mapping):
                        turn_id, maybe_stop = self._process_turn_event(
                            attached,
                            event,
                            operation_id=operation_id,
                            current_turn_id=turn_id,
                            emit_notification=emit_notification,
                        )
                        if maybe_stop is not None:
                            stop_reason = maybe_stop
                            break
                elif item_type == "approval":
                    preview = item.get("preview")
                    if isinstance(preview, ApprovalPreview):
                        self._approvals.handle_proposal(
                            session_id=attached.session_id,
                            run=run,
                            preview=preview,
                            decided=item.get("decided"),
                            capabilities=caps,
                            emit_notification=emit_notification,
                            request_client=request_client,
                        )
                elif item_type == "decision":
                    self._approvals.close_card(
                        session_id=attached.session_id,
                        effect_id=item["effect"],
                        approved=item["approved"],
                        emit_notification=emit_notification,
                    )
                elif item_type == "inter_agent_message":
                    updates = self._require_subagents().project_inter_agent_message(
                        root_session_id=attached.session_id,
                        node_id=str(item.get("nodeId") or ""),
                        message_id=str(item.get("messageId") or uuid4().hex[:12]),
                        from_id=str(item.get("fromId") or "subagent"),
                        to_id=str(item.get("toId") or "core"),
                        summary=str(item.get("summary") or ""),
                        seq=int(item.get("seq") or 0),
                    )
                    for upd in updates:
                        emit_notification(AcpMethod.SESSION_UPDATE.value, upd)

            if stop_reason is None:
                tracked = attached.input_tracker.get(operation_id)
                if tracked is not None and tracked.phase.is_terminal:
                    stop_reason = phase_to_stop_reason(tracked.phase)
                else:
                    raise AcpProtocolError(
                        AcpErrorCode.DELIVERY_IN_DOUBT,
                        "turn_stream_ended_before_terminal_outcome",
                        f"Stream ended before foreground turn reached terminal outcome for {operation_id}",
                        data={"operation": operation_id, "turnId": turn_id},
                    )
            return self._prompt_result(operation_id, replace(admission, turn_id=turn_id, stop=stop_reason))
        finally:
            with self._lock:
                if attached.prompt is prompt:
                    attached.prompt = None

    def cancel_session(self, params: Mapping[str, Any]) -> dict[str, Any]:
        self._require_initialized()
        session_id = self._require_session_id(params)
        projector = self._require_subagents()

        if projector.is_child_session(session_id):
            child = projector.require_child_cancel_allowed(session_id)
            root = self._require_attached(child.root_session_id)
            self._runtime.cancel_node(root.identity, child.node_id)
            projector.mark_child_state(child.child_session_id, "cancelled")
            return {"cancelled": True, "childSessionId": child.child_session_id, "nodeId": child.node_id}

        attached = self._require_attached(session_id)
        run = attached.identity
        with self._lock:
            prompt = attached.prompt
            if prompt is not None:
                prompt.cancel_asked = True  # A prompt not submitted yet is cancelled as soon as it is.
                fg_turn_id = prompt.turn_id
            else:
                fg_turn_id = next(
                    (t.turn_id for t in attached.reducer.active_turns.values() if t.role == "core"), None
                )
        self._approvals.cancel_session_pending(attached.session_id)

        cancelled_turns: list[str] = []
        if fg_turn_id is not None:
            self._runtime.control_transport(run).cancel_turn(turn_id=fg_turn_id)
        elif prompt is not None and prompt.submitted:
            fg_turn_id = self._runtime.cancel_prompt(run, prompt.operation)
        if fg_turn_id is not None:
            cancelled_turns.append(fg_turn_id)

        # Cancel required descendants of the foreground turn ONLY — never unrelated background monitors!
        cancelled_nodes: list[str] = []
        for child in projector.active_descendants_for_turn(attached.session_id, fg_turn_id):
            self._runtime.cancel_node(run, child.node_id)
            projector.mark_child_state(child.child_session_id, "cancelled")
            cancelled_nodes.append(child.node_id)

        return {
            "cancelled": True,
            "sessionId": attached.session_id,
            "cancelledTurns": cancelled_turns,
            "cancelledDescendants": cancelled_nodes,
        }

    def set_config_option(
        self,
        params: Mapping[str, Any],
        *,
        emit_notification: NotificationEmitter,
    ) -> dict[str, Any]:
        self._require_initialized()
        session_id = self._require_session_id(params)
        self._require_subagents().assert_not_child_mutation(session_id, AcpMethod.SESSION_SET_CONFIG_OPTION)
        attached = self._require_attached(session_id)
        config_id, value = validate_config_option_change(
            tuple(self._runtime.get_config_options(attached.identity)),
            config_id=params.get("configId"),
            value=params.get("value"),
        )
        updated = self._runtime.set_config_option(attached.identity, config_id=config_id, value=value)
        serialized = [opt.to_acp_dict() for opt in updated]
        emit_notification(
            AcpMethod.SESSION_UPDATE.value,
            {
                "sessionId": attached.session_id,
                "update": {"sessionUpdate": "config_option_update", "configOptions": serialized},
            },
        )
        return {"configOptions": serialized}

    def handle_extension(self, method: AcpMethod, params: Mapping[str, Any]) -> dict[str, Any]:
        self._require_initialized()
        session_id = self._require_session_id(params)
        ext = self._require_extensions()
        ext._require_negotiated(method, session_id)
        attached = self._require_attached(session_id)
        run = attached.identity
        project_root = str(run.workspace)

        if method is AcpMethod.SYNTH_ROLES_LIST:
            return ext.handle_roles_list(
                session_id=session_id,
                project_root=project_root,
                list_roles_fn=lambda: self._runtime.list_roles(run),
            )
        if method is AcpMethod.SYNTH_ROLES_SEND:
            meta = params.get("_meta") if isinstance(params.get("_meta"), Mapping) else {}
            raw_op = params.get("operationId") or meta.get("operationId")
            op_id = raw_op if isinstance(raw_op, str) and raw_op else None
            return ext.handle_roles_send(
                session_id=session_id,
                project_root=project_root,
                raw_role=params.get("role"),
                text=params.get("text"),
                operation_id=op_id,
                send_role_fn=lambda role, text, op: self._send_role_message(attached, role, text, op),
            )
        if method is AcpMethod.SYNTH_EVIDENCE_READ:
            return ext.handle_evidence_read(
                session_id=session_id,
                project_root=project_root,
                evidence_id=params.get("evidenceId"),
                read_evidence_fn=lambda ev_id: self._runtime.read_evidence(run, ev_id),
            )
        raise AcpProtocolError(AcpErrorCode.METHOD_NOT_FOUND, "unknown_extension", f"Unknown method {method.value}")

    def detach_all(self) -> None:
        """Detach every local ACP attachment without stopping or cancelling any Synth run."""
        with self._lock:
            self._detached_connection = True
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for attached in sessions:
            attached.detached = True
            attached.prompt_stop_event.set()
            attached.attachment_manager.detach(attached.handle)

    # ---- internal helpers -------------------------------------------------------------

    def _require_initialized(self) -> ClientCapabilities:
        if self._capabilities is None:
            raise AcpProtocolError(
                AcpErrorCode.NOT_INITIALIZED,
                "not_initialized",
                "ACP initialize handshake must complete before calling session methods",
            )
        return self._capabilities

    def _require_subagents(self) -> SubagentProjector:
        assert self._subagents is not None
        return self._subagents

    def _require_extensions(self) -> SynthExtensionHandler:
        assert self._extensions is not None
        return self._extensions

    @staticmethod
    def _require_session_id(params: Mapping[str, Any]) -> str:
        session_id = params.get("sessionId")
        if not isinstance(session_id, str) or not session_id.strip():
            raise AcpProtocolError(
                AcpErrorCode.INVALID_PARAMS,
                "invalid_session_id",
                "sessionId must be a non-empty string",
            )
        return session_id.strip()

    def _require_attached(self, session_id: str) -> _AttachedSession:
        with self._lock:
            attached = self._sessions.get(session_id)
        if attached is None:
            raise AcpProtocolError(
                AcpErrorCode.SESSION_NOT_FOUND,
                "session_not_attached",
                f"Session {session_id!r} is not attached; call session/new, session/load, or session/resume first",
                data={"sessionId": session_id},
            )
        return attached

    def _resolve_authorized_run(self, session_id: str, *, raw_cwd: object) -> DiscoveredRun:
        requested_cwd: Path | None = (
            self._authorized_roots.require_authorized(raw_cwd, field_name="cwd")
            if raw_cwd is not None
            else None
        )
        matched = next(
            (
                run
                for run in self._runtime.list_runs()
                if run.identity.opaque_handle == session_id or run.identity.run_id == session_id
            ),
            None,
        )
        if matched is None:
            raise AcpProtocolError(
                AcpErrorCode.SESSION_NOT_FOUND,
                "session_not_found",
                f"Session {session_id!r} was not found",
                data={"sessionId": session_id},
            )
        ws_path = self._authorized_roots.require_authorized(matched.identity.workspace, field_name="workspace")
        if requested_cwd is not None and ws_path != requested_cwd:
            raise AcpProtocolError(
                AcpErrorCode.UNAUTHORIZED_ROOT,
                "workspace_cwd_mismatch",
                f"Requested cwd {str(requested_cwd)!r} does not match session workspace {str(ws_path)!r}",
                data={"sessionId": session_id},
            )
        return matched

    def _attach_run(self, identity: RunIdentity, *, allow_reopen: bool) -> _AttachedSession:
        session_id = identity.opaque_handle
        with self._lock:
            existing = self._sessions.get(session_id)
            if existing is not None and not existing.detached:
                return existing
        manager = SessionAttachmentManager(self._runtime)
        try:
            probe = self._runtime.probe_run(identity)
            if not probe.exists:
                raise SessionNotFoundError(f"Run {identity.run_id!r} not found")
            if not probe.live:
                if not allow_reopen:
                    raise SessionAttachError("run_not_running", f"Run {identity.run_id!r} is not live")
                reopened = self._runtime.reopen_saved_run(identity)
                if not reopened.exists or not reopened.live:
                    raise SessionAttachError("resume_unconfirmed", f"Failed to reopen {identity.run_id!r}")
            handle = manager.attach(identity, scope=AttachmentScope.ACP_RESTRICTED)
        except SessionNotFoundError as exc:
            raise AcpProtocolError(AcpErrorCode.SESSION_NOT_FOUND, "session_not_found", str(exc)) from exc
        except SessionAttachError as exc:
            raise AcpProtocolError(AcpErrorCode.INTERNAL_ERROR, exc.code, exc.detail) from exc

        reducer = SessionStateReducer(identity.run_id)
        tracker = InputTracker(self._runtime.delivery_transport(identity))
        controller = TurnController(reducer, manager, self._runtime.control_transport(identity))
        attached = _AttachedSession(
            session_id=session_id,
            identity=identity,
            attachment_manager=manager,
            handle=handle,
            reducer=reducer,
            input_tracker=tracker,
            turn_controller=controller,
            prompt_stop_event=threading.Event(),
        )
        with self._lock:
            self._sessions[session_id] = attached
        return attached

    def _serialize_config_options(self, run: RunIdentity) -> list[dict[str, Any]]:
        return [opt.to_acp_dict() for opt in self._runtime.get_config_options(run)]

    def _begin_prompt(self, attached: _AttachedSession, operation: str) -> _ForegroundPrompt:
        with self._lock:
            active = attached.prompt
            if active is not None and active.operation != operation:
                raise AcpProtocolError(
                    AcpErrorCode.TURN_IN_FLIGHT_CONFLICT,
                    "foreground_turn_in_flight",
                    f"Foreground prompt {active.operation} is already active on {attached.session_id}",
                    data={"activeOperation": active.operation},
                )
            attached.prompt = _ForegroundPrompt(operation)
            attached.prompt_stop_event.clear()
            return attached.prompt

    @staticmethod
    def _prompt_result(operation: str, admission: Admission) -> dict[str, Any]:
        return {
            "stopReason": admission.stop.value,
            "_meta": {
                "operation": operation,
                "turnId": admission.turn_id,
                "deduplicated": admission.deduplicated,
            },
        }

    def _send_role_message(
        self,
        attached: _AttachedSession,
        canonical_role: str,
        text: str,
        operation_id: str | None,
    ) -> dict[str, Any]:
        draft = AuthoredDraft(operation=operation_id or uuid4().hex, target=canonical_role, text=text)
        try:
            tracked = attached.input_tracker.submit(draft)
        except (OperationConflictError, DeliveryReconciliationError) as exc:
            raise AcpProtocolError(
                AcpErrorCode.DELIVERY_IN_DOUBT if exc.in_doubt else AcpErrorCode.TURN_IN_FLIGHT_CONFLICT,
                exc.code,
                exc.detail,
                data=dict(exc.ids),
            ) from exc
        return {
            "operation": tracked.operation,
            "phase": tracked.phase.value,
            "receiptSeq": tracked.receipt_seq,
            "turnId": tracked.turn_id,
        }

    def _process_turn_event(
        self,
        attached: _AttachedSession,
        event: Mapping[str, Any],
        *,
        operation_id: str,
        current_turn_id: str | None,
        emit_notification: NotificationEmitter,
    ) -> tuple[str | None, StopReason | None]:
        seq = event.get("seq")
        if type(seq) is int and seq > attached.reducer.cursor:
            attached.reducer.apply_changes(
                ChangeBatch(after=attached.reducer.cursor, through=seq, events=(event,)), strict=False
            )
        attached.input_tracker.observe_event(event)
        turn_id, stop_reason = project_turn_event(
            session_id=attached.session_id,
            event=event,
            current_turn_id=current_turn_id,
            subagents=self._require_subagents(),
            emit_notification=emit_notification,
        )
        if turn_id != current_turn_id and turn_id is not None:
            with self._lock:
                if attached.prompt is not None:
                    attached.prompt.turn_id = turn_id
        if stop_reason is not None:
            return turn_id, stop_reason
        tracked = attached.input_tracker.get(operation_id)
        if tracked is not None and tracked.phase.is_terminal and event.get("kind") == "turn.finished":
            return turn_id, phase_to_stop_reason(tracked.phase)
        return turn_id, None
