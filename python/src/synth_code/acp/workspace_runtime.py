"""ACP sessions over the workspace runtime's private socket, the one the terminal uses (SUB-603)."""

from __future__ import annotations

import threading
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any
from uuid import uuid4

from .. import installer, runtimes, session
from ..approvals import ApprovalQueue
from ..client import Client, Rejected
from ..core_accounts import SignInRequired, require_account
from ..profile_cli import resolve_initial_profile
from ..session_client import (
    AttachmentHandle,
    AttachmentScope,
    DiscoveredRun,
    LocalRunDiscovery,
    RunIdentity,
    RunProbeResult,
)
from ..structured_approvals import (
    ApprovalDecision,
    ApprovalPreview,
    SettlementEvent,
    build_effect_preview,
    execute_native_effect,
)
from .extensions import EvidenceArtifact, RoleDescriptor
from .prompt_stream import PromptStream, with_text
from .protocol import AcpErrorCode, AcpProtocolError, AuthorizedRoots, NegotiatedExtensions
from .runtime import ConfigOption, HistoryPage
from .socket_transports import SocketControl, SocketDelivery

__all__ = ["WORKSPACE_EXTENSIONS", "WorkspaceAcpRuntime"]

# The workspace runtime serves no evidence store or role registry over ACP, so none is offered.
WORKSPACE_EXTENSIONS = NegotiatedExtensions()


class _Attachment:
    """One attached run: its command connection and the prompt streams reading beside it."""

    def __init__(self, client: Client) -> None:
        self.client = client
        self._lock = threading.Lock()
        self._streams: set[PromptStream] = set()
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    def add(self, stream: PromptStream) -> None:
        with self._lock:
            if not self._closed:
                self._streams.add(stream)
                return
        stream.close()

    def discard(self, stream: PromptStream) -> None:
        with self._lock:
            self._streams.discard(stream)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            streams, self._streams = self._streams, set()
        for stream in streams:
            stream.close()
        self.client.close()


class WorkspaceAcpRuntime:
    """Lists, opens and drives runs of the workspaces under the authorized roots."""

    supports_full_replay = True

    def __init__(self, state_home: Path, roots: AuthorizedRoots, *, state: Path | None = None) -> None:
        """``state`` binds one state folder to the only authorized root, as ``--state`` does elsewhere."""
        if state is not None and len(roots.roots) != 1:
            raise AcpProtocolError(
                AcpErrorCode.INVALID_PARAMS,
                "state_needs_one_root",
                "One state folder serves one workspace; pass exactly one root with it",
                data={"roots": len(roots.roots)},
            )
        self._state_home = state_home
        self._roots = roots
        self._state = state
        self._lock = threading.Lock()
        self._attached: dict[str, _Attachment] = {}

    # ---- discovery ----

    def _state_for(self, workspace: Path) -> Path:
        if self._state is None:
            return self._state_home / session.state_key(workspace)
        if str(workspace) != self._roots.roots[0]:
            raise AcpProtocolError(
                AcpErrorCode.INVALID_PARAMS,
                "state_bound_to_other_workspace",
                f"The given state folder serves {self._roots.roots[0]}, not {workspace}",
                data={"cwd": str(workspace)},
            )
        return self._state

    def _workspaces(self) -> dict[Path, tuple[Path, runtimes.Runtime | None]]:
        """Each known state folder with its workspace, and its runtime when one is serving it.

        A state folder does not record its workspace: a running runtime names it, and an authorized
        root maps to its own folder. A stopped workspace below a root is found only once it runs.
        """
        if self._state is None:
            live = runtimes.running(self._state_home)
        else:
            bound = runtimes.probe(self._state)
            live = [] if bound is None else [bound]
        found: dict[Path, tuple[Path, runtimes.Runtime | None]] = {
            runtime.state: (runtime.workspace.resolve(), runtime)
            for runtime in live
            if self._roots.is_authorized(runtime.workspace)
        }
        for root in map(Path, self._roots.roots):
            if root.is_dir():
                found.setdefault(self._state_for(root), (root, None))
        return found

    def list_runs(self) -> Sequence[DiscoveredRun]:
        return tuple(
            DiscoveredRun(
                identity=RunIdentity.from_parts(workspace, state, run_id),
                live=runtime is not None,
                saved=True,
                busy=() if runtime is None else runtime.busy,
                clients=None if runtime is None else runtime.clients,
            )
            for state, (workspace, runtime) in sorted(self._workspaces().items())
            for run_id in LocalRunDiscovery.saved_run_ids(state)
        )

    def probe_run(self, identity: RunIdentity) -> RunProbeResult:
        runtime = runtimes.probe(identity.state_dir)
        saved = identity.run_id in LocalRunDiscovery.saved_run_ids(identity.state_dir)
        live = runtime is not None and runtime.workspace.resolve() == identity.workspace
        return RunProbeResult(identity=identity, exists=saved, live=live, saved=saved)

    # ---- opening ----

    @staticmethod
    def _connect(client: Client, workspace: Path) -> None:
        with installer.command_guard():
            session.connect(client, workspace, resolve_initial_profile(workspace, state_dir=client.state))

    def create_run(self, *, cwd: Path, title: str | None = None) -> DiscoveredRun:
        if title is not None:
            raise AcpProtocolError(
                AcpErrorCode.INVALID_PARAMS, "title_unsupported", "Synth Code runs have no title"
            )
        if not cwd.is_dir():
            raise AcpProtocolError(
                AcpErrorCode.INVALID_PARAMS,
                "cwd_not_a_folder",
                f"{cwd} is not an existing folder",
                data={"cwd": str(cwd)},
            )
        identity = RunIdentity.from_parts(cwd, self._state_for(cwd), f"run-{uuid4().hex[:12]}")
        try:
            require_account()
        except SignInRequired as error:
            raise AcpProtocolError(AcpErrorCode.PERMISSION_DENIED, error.code, "Sign in required") from error
        with Client(identity.state_dir, identity.run_id) as client:
            self._connect(client, cwd)
        return DiscoveredRun(identity=identity, live=True, saved=True)

    def reopen_saved_run(self, identity: RunIdentity) -> RunProbeResult:
        with Client(identity.state_dir, identity.run_id) as client:
            self._connect(client, identity.workspace)
        return self.probe_run(identity)

    def open_attachment(
        self, identity: RunIdentity, *, scope: AttachmentScope, handle: AttachmentHandle
    ) -> _Attachment:
        del scope, handle
        client = Client(identity.state_dir, identity.run_id)
        try:
            self._connect(client, identity.workspace)
        except BaseException:
            client.close()
            raise
        attachment = _Attachment(client)
        with self._lock:
            replaced = self._attached.get(identity.opaque_handle)
            self._attached[identity.opaque_handle] = attachment
        if replaced is not None:
            replaced.close()
        return attachment

    def close_attachment(self, channel: _Attachment) -> None:
        with self._lock:
            for handle, attachment in tuple(self._attached.items()):
                if attachment is channel:
                    del self._attached[handle]
        channel.close()

    def _attachment(self, run: RunIdentity) -> _Attachment:
        with self._lock:
            attachment = self._attached.get(run.opaque_handle)
        if attachment is None:
            raise AcpProtocolError(
                AcpErrorCode.SESSION_NOT_FOUND,
                "session_not_attached",
                f"Run {run.run_id} is not attached",
                data={"runId": run.run_id},
            )
        return attachment

    # ---- reading ----

    def fetch_history_page(
        self, run: RunIdentity, *, at_cursor: int | None, before: int | None
    ) -> HistoryPage:
        history, state = self._attachment(run).client.history_page(at=at_cursor, before=before)
        return HistoryPage(history=history, state=state)

    def fetch_events_after(self, run: RunIdentity, *, after: int) -> Sequence[Mapping[str, Any]]:
        client = self._attachment(run).client
        events: list[Mapping[str, Any]] = []
        while page := client.page(after):
            events.extend(with_text(client, event) for event in page)
            after = page[-1]["seq"]
        return events

    # ---- prompting ----

    def delivery_transport(self, run: RunIdentity) -> SocketDelivery:
        return SocketDelivery(self._attachment(run).client)

    def control_transport(self, run: RunIdentity) -> SocketControl:
        return SocketControl(self._attachment(run).client)

    def stream_turn(
        self,
        run: RunIdentity,
        *,
        operation: str,
        turn_id: str | None,
        stop_event: threading.Event,
    ) -> Iterator[Mapping[str, Any]]:
        del turn_id, stop_event  # The journal names the turn; closing the attachment ends the stream.
        attachment = self._attachment(run)
        stream = PromptStream(
            Client(run.state_dir, run.run_id),
            operation,
            card=lambda effect: self.get_approval_preview(run, effect),
        )
        attachment.add(stream)
        try:
            yield from stream
        finally:
            attachment.discard(stream)
            stream.close()

    def cancel_prompt(self, run: RunIdentity, operation: str) -> str | None:
        """Withdraw a queued prompt, or cancel the turn it was admitted to; returns that turn."""
        client = self._attachment(run).client
        delivery = SocketDelivery(client)
        try:
            delivery.withdraw_input(0, operation=operation)
        except Rejected:
            receipt = delivery.get_input(0, operation=operation)
            if receipt is None or receipt.get("turn") is None:
                raise
            SocketControl(client).cancel_turn(turn_id=receipt["turn"])
            return receipt["turn"]
        return None

    def cancel_node(self, run: RunIdentity, node_id: str) -> Mapping[str, Any]:
        return self._attachment(run).client.send(
            "close", id=node_id, cancel=True, result="Cancelled by the owner"
        )

    # ---- approvals ----

    def get_approval_preview(self, run: RunIdentity, effect_id: str) -> ApprovalPreview | None:
        """The card as the runtime holds it now; None once the effect no longer waits for the owner."""
        client = self._attachment(run).client
        queue = ApprovalQueue()
        queue.sync(client, run.workspace)
        card = next((card for card in queue.cards if card.effect == effect_id), None)
        return None if card is None else build_effect_preview(card, run_id=run.run_id, edition=client.edition)

    def settle_approval(
        self, run: RunIdentity, preview: ApprovalPreview, decision: ApprovalDecision
    ) -> SettlementEvent:
        return execute_native_effect(self._attachment(run).client, preview, decision)

    # ---- not offered over ACP ----

    def get_config_options(self, run: RunIdentity) -> Sequence[ConfigOption]:
        del run
        return ()

    def set_config_option(self, run: RunIdentity, *, config_id: str, value: str) -> Sequence[ConfigOption]:
        del run, value
        raise _not_offered("config_option_not_offered", f"Config option {config_id!r}")

    def list_roles(self, run: RunIdentity) -> Sequence[RoleDescriptor]:
        del run
        raise _not_offered("roles_not_offered", "The role list")

    def read_evidence(self, run: RunIdentity, evidence_id: str) -> EvidenceArtifact | None:
        del run
        raise _not_offered("evidence_not_offered", f"Evidence {evidence_id!r}")


def _not_offered(code: str, subject: str) -> AcpProtocolError:
    return AcpProtocolError(
        AcpErrorCode.METHOD_NOT_FOUND, code, f"{subject} is not available over ACP; use Synth Code"
    )
