"""MCP client of one workspace daemon, bound to one run for its entire lifetime."""

import asyncio
import difflib
import json
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import Event, Lock
from typing import Annotated, Any, Literal, Protocol

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from . import approvals, skills
from .client import Client, Rejected
from .edition import BUILD_EDITION, Edition, McpApprovals
from .extension_downloads import DownloadRefused
from .limits import LIMITS
from .mcp_answers import AnswerChoice
from .omission import clip_chars
from .session import validate_message
from .visuals_registry import RegistryError

ClientFactory = Callable[[Any, str, int, Any], Any]
SkillLister = Callable[[], Sequence[str]]
SkillReader = Callable[[str], str]

_SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_BOX_PATH_BYTES_MAX = 4096
_GLYPH_STEP_MODE = Literal[
    "delta",
    "absolute",
    "to_step",
    "to_milestone",
    "to_fork",
    "to_disagreement",
    "play",
    "pause",
    "follow",
]
_GLYPH_SNAPSHOT_FORMAT = Literal["summary", "text", "frame_ir", "html", "png"]


class GlyphPanelProxy(Protocol):
    """Minimal read-tier contract matching `synth_code_plugins.glyph.host_proxy.GlyphHostMCPProxy`."""

    def call_tool(
        self,
        name: str,
        args: Mapping[str, Any] | None = None,
        *,
        auth_token: Any,
        workspace_id: str,
        now_ns: int | None = None,
    ) -> dict[str, Any]: ...


@dataclass(frozen=True, slots=True)
class GlyphHostBinding:
    """Explicit owner-session binding to a live read-tier Glyph panel host proxy."""

    proxy: GlyphPanelProxy
    auth_token: str
    workspace_id: str
    max_response_bytes: int = LIMITS.mcp_run_output_bytes_max

    def __post_init__(self) -> None:
        if (
            type(self.max_response_bytes) is not int
            or self.max_response_bytes < 1
            or self.max_response_bytes > LIMITS.mcp_run_output_bytes_max
        ):
            raise ValueError(f"max_response_bytes must be between 1 and {LIMITS.mcp_run_output_bytes_max}")


# The runtime's tool names for an effect that no tool call of an agent proposed: a client did.
CLIENT_PROPOSED_TOOLS = frozenset({"owner_edit", "turn_edit"})
# The wire operations that say yes in a person's place. `deny` and `clear_grants` only take away.
ANSWERING_OPERATIONS = frozenset({"approve", "resolve_provider_approval"})
# What `session_command` may send. Everything else is the person's: their settings, models, folders
# and viewers, an automation's switch, and the inputs that the journal takes for their own words
# (`turn`, `give_input`). A command added to the runtime is refused until it is named here.
CLIENT_OPERATIONS = frozenset({
    # Read.
    "describe", "trace", "read", "read_blob", "get_input", "get_input_result", "events", "snapshot", "composition",
    "owner_view", "approvals.list", "panels.standing", "inline.views", "mcp.results", "documents", "playbook",
    "command_log", "preview", "turn_live", "nodes.active", "extra_folder", "hillclimb.results", "automation.list",
    "monitor.control_status", "monitor.control_identity", "workflow.replay", "workflow.preview_trigger",
    "model/list", "model/inspect", "source.health", "source.events", "source.snapshot",
    "box_changes", "box_change",
    # Speak as an outside agent, or stop what runs.
    "put_input_blob", "submit_input", "steer", "withdraw_input", "cancel", "checkpoint", "acknowledge",
    # Ask for a change that waits on a card, apply an approved one, or take an approval away.
    "propose", "edit_request", "execute", "deny", "defer", "clear_grants", *ANSWERING_OPERATIONS,
    # Evidence, and what a view shows. `source.viewer` lets a key read one view of one source.
    "record", "source.register", "source.fact", "source.frame", "source.viewer", "glyph.register",
    "glyph.view_intent.record", "glyph.view_intent.resolve", "ui_manage",
})


def _scrub_secret(value: Any, secret: str) -> Any:
    if not secret:
        return value
    if isinstance(value, str):
        return value.replace(secret, "[redacted]") if secret in value else value
    if isinstance(value, Mapping):
        return {key: _scrub_secret(item, secret) for key, item in value.items()}
    if isinstance(value, list):
        return [_scrub_secret(item, secret) for item in value]
    return value


def _refusal_error(code: str, stage: str, cause: str, *, secret: str = "") -> ValueError:
    safe_cause = _scrub_secret(cause, secret)
    return ValueError(json.dumps({"code": code, "stage": stage, "cause": safe_cause}))


def _clip_utf8(text: str, max_bytes: int) -> tuple[str, bool]:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text, False
    return encoded[:max_bytes].decode("utf-8", errors="ignore"), True


def _validate_box_path(path: str) -> str:
    if (
        not path
        or len(path.encode("utf-8")) > _BOX_PATH_BYTES_MAX
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in path)
        or any(part in ("", ".", "..") for part in path.split("/"))
    ):
        raise _refusal_error(
            "box_path_invalid",
            "mcp",
            "path must be a relative path inside the box without empty, '.', or '..' segments",
        )
    return path


def _box_side_lines(side: Mapping[str, Any]) -> list[str] | None:
    content = side.get("content")
    if content == "none":
        return []
    if content == "text" and isinstance(side.get("text"), str):
        return side["text"].split("\n")
    return None


def _format_box_diff(path: str, before: Mapping[str, Any], after: Mapping[str, Any]) -> tuple[str | None, bool]:
    before_lines = _box_side_lines(before)
    after_lines = _box_side_lines(after)
    if before_lines is None or after_lines is None:
        return None, False
    diff_text = "\n".join(
        difflib.unified_diff(before_lines, after_lines, f"host/{path}", f"box/{path}", lineterm="")
    )
    return _clip_utf8(diff_text, LIMITS.mcp_result_bytes_max)


def _raise_if_box_refused(reply: Mapping[str, Any], *, default_code: str) -> None:
    if reply.get("result") != "refused":
        return
    raise _refusal_error(
        str(reply.get("code") or default_code),
        str(reply.get("stage") or "box"),
        str(reply.get("cause") or default_code),
    )


def _merge_box_workflow_run(existing: Any, incoming: Any, bw: Any) -> Any:
    """Combine live runtime fields into a stored workflow run purely in memory."""
    files = incoming.files or existing.files
    changed_paths = incoming.changed_paths or existing.changed_paths
    files_changed = max(existing.files_changed, incoming.files_changed, len(files), len(changed_paths))
    image = incoming.image or existing.image
    started_at = existing.started_at or incoming.started_at
    updated_at = incoming.updated_at or existing.updated_at
    state = incoming.state
    if (
        existing.state == bw.BoxWorkflowState.COPIED.value
        and incoming.state == bw.BoxWorkflowState.FINISHED.value
        and incoming.files_changed == 0
    ):
        state = bw.BoxWorkflowState.COPIED.value
    elapsed_s = incoming.elapsed_s if incoming.elapsed_s is not None else existing.elapsed_s
    return bw.BoxWorkflowRun(
        id=existing.id,
        kind=incoming.kind or existing.kind,
        agent=incoming.agent,
        model=incoming.model or existing.model,
        image=image,
        image_short=bw.short_image_digest(image),
        state=state,
        stages=bw.build_stages(state, files_changed),
        files_changed=files_changed,
        changed_paths=changed_paths,
        said=incoming.said or existing.said,
        fault=incoming.fault if incoming.fault is not None else existing.fault,
        security=incoming.security or existing.security,
        workspace=incoming.workspace or existing.workspace,
        started_at=started_at,
        updated_at=updated_at,
        elapsed_s=elapsed_s,
        files=files,
    )


def _load_box_workflow_ledger_readonly(state_dir: Any, bw: Any) -> list[Any]:
    """Read persisted workflow runs without ever creating or modifying the ledger."""
    if state_dir is None:
        return []
    ledger = bw.BoxWorkflowLedger(Path(state_dir).expanduser())
    if not ledger.path.is_file():
        return []
    try:
        return ledger.load()
    except (bw.BoxWorkflowError, OSError, ValueError):
        return []


def _combine_box_workflows_readonly(stored: Sequence[Any], live: Sequence[Any], bw: Any) -> list[Any]:
    """Deduplicate and merge live + persisted workflow runs newest-first without disk writes."""
    by_id = {run.id: run for run in stored}
    merged_live: list[Any] = []
    seen: set[str] = set()
    for incoming in live:
        if incoming.id in seen:
            continue
        seen.add(incoming.id)
        existing = by_id.get(incoming.id)
        merged_live.append(_merge_box_workflow_run(existing, incoming, bw) if existing is not None else incoming)
    combined = [*merged_live, *(run for run in stored if run.id not in seen)]
    return combined[: bw.MAX_LEDGER_RUNS]


def _skill_summary(name: str, reader: SkillReader) -> tuple[str, str | None]:
    if name == "rex" and reader is skills.guide:
        return "Rex terminal session guide (read via rex CLI).", None
    try:
        body = reader(name)
    except skills.RexRefusal:
        return "Rex terminal session guide (unavailable on PATH).", None
    except (skills.EditionUnavailable, ValueError, FileNotFoundError):
        return "", None
    audience = skills.guide_audience(body)
    body_text = body
    if body.startswith("---\n"):
        head, found, rest = body.removeprefix("---\n").partition("\n---")
        if found:
            body_text = rest
            for line in head.splitlines():
                key, colon, value = line.partition(":")
                if colon and key.strip() == "description":
                    desc = value.strip().strip('"').strip("'")
                    if desc:
                        return clip_chars(desc, LIMITS.notice_title_chars), audience
    for line in body_text.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            return clip_chars(stripped, LIMITS.notice_title_chars), audience
    return "", audience


def _paginate_approvals(response: dict[str, Any], *, after: int, limit: int) -> dict[str, Any]:
    raw_pending = response.get("pending", [])
    if not isinstance(raw_pending, list) or not all(
        isinstance(item, dict) and type(item.get("proposed_seq")) is int for item in raw_pending
    ):
        raise _refusal_error(
            "approvals_cursor_missing",
            "mcp",
            "pending approval entry missing integer proposed_seq",
        )
    remaining = [item for item in raw_pending if item["proposed_seq"] > after]
    page = remaining[:limit]
    pending_has_more = len(remaining) > limit
    pending_next = page[-1]["proposed_seq"] if pending_has_more else None
    daemon_next = response.get("next_after")
    decisions_has_more = type(daemon_next) is int
    has_more = pending_has_more or decisions_has_more
    next_cursor: int | None
    if pending_has_more:
        next_cursor = pending_next
    elif decisions_has_more:
        next_cursor = daemon_next
    else:
        next_cursor = None
    return {**response, "pending": page, "next_cursor": next_cursor, "has_more": has_more}


class _WaitCancellation:
    """Coordinate immediate teardown of one `_wait_events` call's listener."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._cancelled = False
        self._wake: Callable[[], None] | None = None
        self._listener: Any = None
        self._closed_listener = False

    @property
    def cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    def bind(self, listener: Any, wake: Callable[[], None]) -> bool:
        """Bind one call's listener and wake callback; close immediately if already cancelled."""
        with self._lock:
            if self._cancelled:
                close_now = not self._closed_listener
                self._closed_listener = True
                listener_to_close = listener if close_now else None
            else:
                self._listener = listener
                self._wake = wake
                return True
        if listener_to_close is not None:
            listener_to_close.close()
        return False

    def cancel(self) -> None:
        """Wake the wait loop and close the bound listener once."""
        with self._lock:
            self._cancelled = True
            wake = self._wake
            listener = None if self._closed_listener else self._listener
            if listener is not None:
                self._closed_listener = True
        if wake is not None:
            wake()
        if listener is not None:
            listener.close()

    def release(self) -> None:
        """Drop references once `_wait_events` exits its listener context."""
        with self._lock:
            self._wake = None
            self._listener = None


def _wait_events(
    client: Client,
    after: int,
    limit: int,
    wait_ms: int,
    *,
    client_factory: ClientFactory = Client,
    monotonic: Callable[[], float] = time.monotonic,
    cancel: _WaitCancellation | None = None,
) -> dict[str, Any]:
    # A subscription owns its socket. Closing it must never interrupt another MCP call.
    if cancel is not None and cancel.cancelled:
        return {}
    wake = Event()
    deadline = monotonic() + wait_ms / 1000
    try:
        with client_factory(client.state, client.run, client.version, client.viewer) as listener:
            if cancel is not None and not cancel.bind(listener, wake.set):
                return {}
            with listener.subscribe(after=after, wake=wake.set) as stream:
                while True:
                    if cancel is not None and cancel.cancelled:
                        return {}
                    wake.clear()
                    woke = False
                    for frame in stream.drain():
                        if frame["type"] == "refused":
                            raise frame["error"]
                        if frame["type"] == "event":
                            woke = True
                    if cancel is not None and cancel.cancelled:
                        return {}
                    if woke:
                        # Re-read the daemon page from the caller's original cursor so wake-up
                        # returns the same EventPage shape as immediate and timeout reads.
                        return listener.send("events", after=after, limit=limit)
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        # An unavailable subscriber must not masquerade as an idle session.
                        return listener.send("events", after=after, limit=limit)
                    wake.wait(remaining)
    except (OSError, ValueError):
        if cancel is not None and cancel.cancelled:
            return {}
        raise
    finally:
        if cancel is not None:
            cancel.release()


def server(
    client: Client,
    *,
    client_factory: ClientFactory = Client,
    monotonic: Callable[[], float] = time.monotonic,
    skill_lister: SkillLister = skills.available_skills,
    skill_reader: SkillReader = skills.guide,
    glyph_host: GlyphHostBinding | None = None,
    glyph_binding: Callable[[], GlyphHostBinding | None] | None = None,
    build_edition: Edition | None = None,
    answers: AnswerChoice | None = None,
) -> FastMCP:
    active_edition = BUILD_EDITION if build_edition is None else build_edition
    api = FastMCP("Synth Code", log_level="WARNING", instructions=(
        "Tools operate on the run selected at launch. Read session events from the last "
        "sequence to resume. Reuse the submission ID when retrying the same input."
    ))
    read = ToolAnnotations(readOnlyHint=True)

    async def run_checked(call: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
        try:
            return await asyncio.to_thread(call, *args, **kwargs)
        except Rejected as error:
            # Preserve the daemon's machine-readable refusal in the MCP tool error.
            raise ValueError(json.dumps(error.refusal or error.fault or {"error": str(error)})) from error

    def require_scope(scope: object) -> None:
        """An approval of everything would also answer what a client asks for next, so only the
        person gives one. In the public edition that holds for every standing approval."""
        allowed = {approvals.ApprovalScope.ONCE.value}
        if active_edition is not Edition.PUBLIC:
            allowed.add(approvals.ApprovalScope.TOOL.value)
        if scope not in allowed:
            raise _refusal_error("approval_grant_unavailable", "mcp", "an MCP client approves one card at a time")

    def choice() -> AnswerChoice:
        return AnswerChoice.of_person(client.state, client.run, active_edition) if answers is None else answers

    async def require_agents_card(effect: object) -> None:
        """What a client asked for waits for the person in Synth Code. Otherwise an outside agent
        could ask through one connection and answer itself through this one."""
        pending = approvals.read_pending(await run_checked(client.send, "owner_view"))
        card = next((card for card in pending if card.effect == effect), None)
        if card is None:
            raise _refusal_error("approval_not_pending", "mcp", "this request is not among the pending ones")
        if card.persons_alone or card.tool is None or card.tool in CLIENT_PROPOSED_TOOLS or card.action in approvals.PERSONS_ACTIONS:
            raise _refusal_error("approval_person_required", "mcp", "a person answers this request in Synth Code")
        preview = await run_checked(client.send, "preview", effect=card.effect)
        request = approvals.ApprovalCard.from_preview(
            card.effect, preview, card.tool, card.action, card.turn, card.fault, card.operation)
        if approvals.index_charge(request) is not None:
            raise _refusal_error("approval_person_required", "mcp", "a person answers this request in Synth Code")
        fault = request.fault
        if fault is not None:
            raise _refusal_error(fault.value, "mcp", "this request cannot be read here; it can only be denied")

    async def require_choice() -> None:
        """Read for each answer, so that turning it off holds from the next one on."""
        if (await asyncio.to_thread(lambda: choice().answers)).setting is McpApprovals.OFF:
            raise _refusal_error(
                "approval_over_mcp_off", "mcp",
                f"a person answers in Synth Code, or turns this on with: synth-code --run {client.run} mcp approvals on",
            )

    async def require_may_answer(operation: str, fields: Mapping[str, Any]) -> None:
        if operation == "approve":
            require_scope(fields.get("scope", approvals.ApprovalScope.ONCE.value))
            await require_agents_card(fields.get("effect"))
        if operation in ANSWERING_OPERATIONS:
            await require_choice()

    async def request(operation: str, /, **fields: Any) -> Any:
        await require_may_answer(operation, fields)
        if operation in {"steer", "submit_input"}:
            return await run_checked(client.send_for_agent, operation, **fields)
        return await run_checked(client.send, operation, **fields)

    @api.tool(annotations=read)
    async def session_events(
        after: Annotated[int, Field(ge=0)] = 0,
        limit: Annotated[int, Field(ge=1, le=LIMITS.client_event_page_rows)] = 16,
        wait_ms: Annotated[int, Field(ge=0, le=8000)] = 0,
    ) -> dict[str, Any]:
        """Read durable events in sequence order. Resume after the last returned seq."""
        if wait_ms:
            cancel = _WaitCancellation()
            try:
                return await run_checked(
                    _wait_events,
                    client,
                    after,
                    limit,
                    wait_ms,
                    client_factory=client_factory,
                    monotonic=monotonic,
                    cancel=cancel,
                )
            except asyncio.CancelledError:
                cancel.cancel()
                raise
        return await request("events", after=after, limit=limit)

    @api.tool(annotations=read)
    async def source_snapshot(source: str, view_id: str | None = None) -> dict[str, Any]:
        """Read the current Glyph source and optional view from the daemon."""
        return await request("source.snapshot", source=source, view_id=view_id)

    @api.tool(annotations=read)
    async def source_events(
        source: Annotated[str, Field(strict=True, min_length=1, pattern=r"^[A-Za-z0-9_.-]+$")],
        view_id: Annotated[str, Field(strict=True, min_length=1, pattern=r"^[A-Za-z0-9_.-]+$")],
        after: Annotated[int, Field(strict=True, ge=0, le=(1 << 64) - 1)] = 0,
        limit: Annotated[int, Field(strict=True, ge=1, le=LIMITS.client_event_page_rows)] = 16,
    ) -> dict[str, Any]:
        """Read durable events for one scoped source and view in sequence order."""
        return await request(
            "source.events",
            source=source,
            view_id=view_id,
            after=after,
            limit=limit,
        )

    if client.viewer is not None:
        return api

    @api.tool(annotations=read)
    async def session_info() -> dict[str, Any]:
        """Get the bound run, workspace, supported native operations and server identity.

        ``approvals`` says whether a client may approve what the agent asks for in this run, and
        how a person changes that.
        """
        words = await asyncio.to_thread(lambda: choice().words)
        return {"run": client.run, "wire_version": client.version, "server": await request("describe"), "approvals": words}

    @api.tool(annotations=read)
    async def session_state() -> dict[str, Any]:
        """Read the server's durable owner view including session and agent profile state."""
        return await request("owner_view")

    @api.tool(annotations=read)
    async def box_status() -> dict[str, Any]:
        """Report whether the bound run is inside a Docker proof sandbox and outside-agent state."""
        owner = await request("owner_view")
        raw_box = owner.get("agent_box")
        box = raw_box if isinstance(raw_box, Mapping) else None
        outside_agent: dict[str, Any] | None = None
        try:
            agent_reply = await request("box_agent", step="state")
        except ValueError:
            agent_reply = None
        if isinstance(agent_reply, Mapping) and agent_reply.get("result") == "done":
            raw_agent = agent_reply.get("agent")
            if isinstance(raw_agent, Mapping):
                outside_agent = dict(raw_agent)
        return {
            "in_box": box is not None,
            "state": box.get("state") if box is not None else None,
            "image": box.get("image") if box is not None else None,
            "folder": box.get("package") if box is not None else None,
            "approved": box.get("approved") if box is not None else None,
            "fault": box.get("fault") if box is not None else None,
            "changes": box.get("changes") if box is not None else None,
            "left_out": list(box.get("left_out", [])) if box is not None else [],
            "outside_agent": outside_agent,
            "outside_agent_running": (
                isinstance(outside_agent, Mapping) and outside_agent.get("state") == "working"
            ),
        }

    @api.tool(annotations=read)
    async def box_changes(
        path: Annotated[str, Field(strict=True, min_length=1)] | None = None,
    ) -> dict[str, Any]:
        """Read-only view of files changed inside the sandbox, or the diff for one relative path.

        Never copies changes back to the host workspace.
        """
        if path is None:
            reply = await request("box_changes")
            _raise_if_box_refused(reply, default_code="box_changes_refused")
            return {
                "folder": reply.get("folder"),
                "changes": list(reply.get("changes", [])),
                "refused": list(reply.get("refused", [])),
                "shown": reply.get("shown"),
            }
        clean_path = _validate_box_path(path)
        sides = await request("box_change", path=clean_path)
        _raise_if_box_refused(sides, default_code="box_change_refused")
        before = sides.get("before")
        after = sides.get("after")
        if not isinstance(before, Mapping) or not isinstance(after, Mapping):
            raise _refusal_error("box_change_invalid_response", "mcp", "box_change reply missing before/after sides")
        diff, truncated = _format_box_diff(clean_path, before, after)
        return {
            "path": clean_path,
            "before": dict(before),
            "after": dict(after),
            "diff": diff,
            "truncated": truncated,
        }

    @api.tool(annotations=read)
    async def box_workflows(
        workflow_id: Annotated[str, Field(strict=True, min_length=1)] | None = None,
    ) -> dict[str, Any]:
        """Read-only view of containerized proof workflow runs, or full detail for one workflow ID.

        Combines live outside-agent state with persisted workflow ledger history without mutating
        the ledger or sandbox state.
        """
        try:
            from . import box_workflow as bw
        except ImportError as error:
            raise _refusal_error(
                "box_workflows_unavailable",
                "mcp",
                "box workflows are not available in this edition",
            ) from error

        agent_reply: Any = None
        try:
            agent_reply = await request("box_agent", step="state")
        except (ValueError, OSError):
            agent_reply = None

        live_runs: list[Any] = []
        if isinstance(agent_reply, Mapping):
            try:
                live_runs = bw.from_runtime_state(
                    agent_reply,
                    None,
                    run_id=str(getattr(client, "run", "") or ""),
                    now=datetime.now(UTC),
                )
            except bw.BoxWorkflowError:
                live_runs = []

        stored_runs = await asyncio.to_thread(
            _load_box_workflow_ledger_readonly, getattr(client, "state", None), bw
        )
        runs = _combine_box_workflows_readonly(stored_runs, live_runs, bw)

        if workflow_id is not None:
            found = next((run for run in runs if run.id == workflow_id), None)
            if found is None:
                raise _refusal_error(
                    "workflow_not_found",
                    "mcp",
                    f"workflow {clip_chars(workflow_id, 64)!r} not found",
                )
            return bw.to_desktop_detail(found)

        return {
            "workflows": [bw.to_desktop_row(run) for run in runs],
            "count": len(runs),
            "running": sum(1 for run in runs if run.running),
        }

    @api.tool(annotations=read)
    async def thread_list() -> dict[str, Any]:
        """List active permissioned cross-thread links and unread peer inbox counts."""
        try:
            from .thread_links import ThreadLinkStore
        except ImportError as error:
            raise _refusal_error("thread_links_unavailable", "mcp", "thread links unavailable") from error

        store = ThreadLinkStore(Path(client.state).expanduser())
        owner_view = await request("owner_view")
        ws = Path(str(owner_view.get("workspace") or owner_view.get("target") or ".")).expanduser()
        runs = [{"run": r} for r in (owner_view.get("runs") or ())]
        summaries = await asyncio.to_thread(store.summarize_threads, client.run, ws, runs)
        grants = await asyncio.to_thread(store.list_grants, client.run, workspace=ws)
        return {
            "current_run": client.run,
            "grants": [g.to_dict() for g in grants],
            "threads": [s.to_dict() for s in summaries],
        }

    @api.tool(annotations=read)
    async def thread_read(
        target_run: Annotated[str, Field(strict=True, min_length=1, max_length=128)],
    ) -> dict[str, Any]:
        """Read a linked peer thread's bounded summary and inbox (requires active `read` grant)."""
        try:
            from .thread_links import ThreadLinkError, ThreadLinkStore
        except ImportError as error:
            raise _refusal_error("thread_links_unavailable", "mcp", "thread links unavailable") from error

        store = ThreadLinkStore(Path(client.state).expanduser())
        owner_view = await request("owner_view")
        ws = Path(str(owner_view.get("workspace") or owner_view.get("target") or ".")).expanduser()
        try:
            return await asyncio.to_thread(store.thread_read, client.run, target_run, ws)
        except ThreadLinkError as error:
            raise _refusal_error(error.code, "mcp", str(error)) from error

    @api.tool()
    async def thread_send(
        target_run: Annotated[str, Field(strict=True, min_length=1, max_length=128)],
        body: Annotated[str, Field(strict=True, min_length=1, max_length=2000)],
        steer: bool = False,
    ) -> dict[str, Any]:
        """Send a framed peer message to a linked thread (requires active `message` or `steer` grant)."""
        try:
            from .thread_links import ThreadLinkError, ThreadLinkStore
        except ImportError as error:
            raise _refusal_error("thread_links_unavailable", "mcp", "thread links unavailable") from error

        store = ThreadLinkStore(Path(client.state).expanduser())
        owner_view = await request("owner_view")
        ws = Path(str(owner_view.get("workspace") or owner_view.get("target") or ".")).expanduser()
        try:
            receipt = await asyncio.to_thread(
                store.thread_send, client.run, target_run, ws, body, steer=steer
            )
        except ThreadLinkError as error:
            raise _refusal_error(error.code, "mcp", str(error)) from error
        return receipt.to_dict()

    @api.tool(annotations=read)
    async def session_history(before: int | None = None, at: int | None = None) -> dict[str, Any]:
        """Read a bounded transcript snapshot. Use before to page back and at to pin its revision."""
        return await request("snapshot", at=at, before=before)

    @api.resource("synth://session/state")
    async def state_resource() -> str:
        """Current owner view of the bound session."""
        return json.dumps(await session_state())

    @api.tool(annotations=read)
    async def session_panels() -> dict[str, Any]:
        """List mounted panels and their source/view IDs from the shared session layout."""
        return await request("ui_manage", action="observe", args={})

    @api.tool(annotations=read)
    async def hillclimb_results(producer_run: str | None = None) -> dict[str, Any]:
        """Read this session's Hillclimb campaigns, optionally filtered by producer UUID."""
        return await request("hillclimb.results", producer_run=producer_run)

    @api.tool(annotations=read)
    async def active_nodes() -> dict[str, Any]:
        """List current active execution nodes. Configured agents may be idle."""
        return await request("nodes.active")

    @api.tool()
    async def send_message(input_id: str, text: str, target: str = "core") -> dict[str, Any]:
        """Submit a message and return its durable admission receipt. Use a stable input_id."""
        validate_message(text)
        return await request("submit_input", id=input_id, target=target, parts=[{"type": "text", "text": text}])

    @api.tool(annotations=read)
    async def input_result(input_id: str) -> dict[str, Any]:
        """Read a submitted message's disposition and available result."""
        return await request("get_input_result", id=input_id)

    @api.tool()
    async def withdraw_input(input_id: str) -> dict[str, Any]:
        """Withdraw a queued input by its submission ID. Retry with the same input ID."""
        return await request("withdraw_input", id=input_id)

    @api.tool(annotations=read)
    async def pending_approvals(
        after: Annotated[int, Field(strict=True)] = 0,
        limit: Annotated[int, Field(strict=True)] = 16,
    ) -> dict[str, Any]:
        """List pending effects and recent decisions with cursor pagination (`after`, `limit`)."""
        if type(after) is not int or after < 0 or after > (1 << 64) - 1:
            raise _refusal_error("invalid_cursor", "mcp", "after must be a non-negative 64-bit integer")
        if type(limit) is not int or limit < 1 or limit > LIMITS.client_event_page_rows:
            raise _refusal_error(
                "invalid_page_limit",
                "mcp",
                f"limit must be between 1 and {LIMITS.client_event_page_rows}",
            )
        response = await request("approvals.list", after=after, limit=limit)
        return _paginate_approvals(response, after=after, limit=limit)

    @api.tool()
    async def decide_effect(
        effect: str,
        digest: str,
        decision: Literal["approve", "deny", "later"],
        scope: Literal["once", "tool", "all"] = "once",
    ) -> dict[str, Any]:
        """Deny a pending effect, or approve one while this run allows that.

        `session_info` shows under ``approvals`` whether it does. A person changes it with
        `synth-code --run RUN mcp approvals on` or `off`. An effect that an MCP client proposed
        itself is always answered by a person.

        Approve re-checks the digest, records the approval and applies the effect (an effect
        already approved only retries the apply); deny re-checks and records the denial; later
        leaves an offered pack off without denying it, and no other effect takes it. A
        stale digest or a refused stage comes back as a typed error naming the stage.

        ``scope`` widens an approval, as the card's `t` and `!` keys do: ``tool`` also approves
        later cards from the same tool until it expires, where the card's ``standing`` is
        ``allowed``: those of the card's ``asker``, of the agents above it and, from Core or below
        Core, of the side agents. The grant shows in session_state.approval_grants and the event feed;
        clear_approval_grants ends it. ``all`` is the person's alone, and the public edition
        accepts only ``once`` here.
        """
        if decision != "approve" and scope != "once":
            raise ValueError(json.dumps({"code": "approval_scope_requires_approve", "scope": scope}))
        try:
            if decision == "approve":
                await require_may_answer("approve", {"effect": effect, "scope": scope})
                outcome = await asyncio.to_thread(
                    approvals.approve_with_receipt, client, effect, digest, approvals.ApprovalScope(scope)
                )
                reply: dict[str, Any] = {"decision": decision, "scope": scope, "result": outcome.message}
                if outcome.receipt is not None:
                    reply["receipt"] = outcome.receipt.to_dict()
                return reply
            answer = approvals.deny if decision == "deny" else approvals.put_off
            result = await asyncio.to_thread(answer, client, effect, digest)
            return {"decision": decision, "scope": scope, "result": result}
        except approvals.ApprovalStale as stale:
            raise ValueError(json.dumps({"code": "approval_stale", "effect": effect, "shown": digest,
                                         "current": stale.card.digest})) from stale
        except approvals.ApprovalFailed as failed:
            payload: dict[str, Any] = {
                "code": failed.code,
                "stage": failed.stage.name.lower(),
                "delivery_state": failed.delivery_state.value,
                "retryable": failed.retryable,
                "effect_id": failed.effect_id or effect,
                "detail": str(failed),
            }
            if failed.operation_id is not None:
                payload["operation_id"] = failed.operation_id
            if failed.cursor is not None:
                payload["cursor"] = failed.cursor
            if failed.recovery is not None:
                payload["recovery"] = failed.recovery
            raise ValueError(json.dumps(payload)) from failed

    if active_edition is not Edition.PUBLIC:
        @api.tool()
        async def clear_approval_grants() -> dict[str, Any]:
            """End every session approval grant; later cards wait for a decision again."""
            return await request("clear_grants")

    @api.tool()
    async def cancel_turn(turn_id: str) -> dict[str, Any]:
        """Cancel an admitted turn. Use withdraw_input for an input that is still queued."""
        return await request("cancel", id=turn_id)

    @api.tool()
    async def steer_turn(turn_id: str, operation_id: str, message: str) -> dict[str, Any]:
        """Steer a running turn. Reuse the same operation_id on retry."""
        validate_message(message)
        return await request("steer", id=turn_id, operation=operation_id, message=message)

    @api.tool()
    async def session_command(operation: str, arguments: dict[str, Any]) -> Any:
        """Execute a native run command with its wire fields, including steer, cancel and ui_manage.
        Native policy and digest checks apply, and an approval here needs what decide_effect needs.
        Settings, models, folders and other choices of the person are refused.
        Use session_events for journal replay. Streaming transport handshakes are reserved.
        """
        if operation in {"initialize", "subscribe", "source.subscribe", "watch"}:
            raise ValueError("Use session_events for cursor-based replay")
        if "op" in arguments:
            raise ValueError("Pass the command name as operation")
        if operation not in CLIENT_OPERATIONS:
            raise _refusal_error("person_command_required", "mcp", "a person does this in Synth Code")
        return await request(operation, **arguments)

    @api.tool(annotations=read)
    async def list_skills() -> dict[str, Any]:
        """List bounded read-only Synth Code skills offered by this edition."""
        names = tuple(await asyncio.to_thread(skill_lister))
        cap = LIMITS.client_event_page_rows
        selected = names[:cap]
        entries: list[dict[str, Any]] = []
        for skill_name in selected:
            summary, audience = await asyncio.to_thread(_skill_summary, skill_name, skill_reader)
            entries.append({"name": skill_name, "summary": summary, "audience": audience})
        return {"skills": entries, "count": len(entries), "truncated": len(names) > cap}

    @api.tool(annotations=read)
    async def read_skill(
        name: Annotated[str, Field(strict=True, min_length=1)],
    ) -> dict[str, Any]:
        """Read one skill's bounded markdown body by exact validated name."""
        if _SKILL_NAME_RE.fullmatch(name) is None:
            raise _refusal_error(
                "invalid_skill_name",
                "mcp",
                "skill name must match ^[a-z0-9][a-z0-9_-]{0,63}$",
            )
        available = tuple(await asyncio.to_thread(skill_lister))
        if name not in available:
            raise _refusal_error("unknown_skill", "mcp", f"skill {name!r} is not available")
        try:
            body = await asyncio.to_thread(skill_reader, name)
        except DownloadRefused as error:
            raise _refusal_error(error.code, "mcp", str(error)) from error
        except skills.EditionUnavailable as error:
            raise _refusal_error("unknown_skill", "mcp", f"skill {name!r} is not available in this edition") from error
        except skills.RexRefusal as error:
            raise _refusal_error(error.code, error.stage, str(error)) from error
        except (ValueError, FileNotFoundError) as error:
            raise _refusal_error("unknown_skill", "mcp", f"skill {name!r} is not available") from error
        content, truncated = _clip_utf8(body, LIMITS.mcp_result_bytes_max)
        return {
            "name": name,
            "sha256": skills.revision(body),
            "audience": skills.guide_audience(body),
            "content": content,
            "truncated": truncated,
        }

    async def call_glyph(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            host = glyph_host if glyph_binding is None else await asyncio.to_thread(glyph_binding)
        except RegistryError as error:
            raise _refusal_error(error.code.value, "mcp", str(error)) from error
        except OSError as error:
            raise _refusal_error(
                "glyph_host_socket_inspection_failed", "mcp", "Could not inspect the bound socket directory",
            ) from error
        if host is None:
            if glyph_binding is not None and tool_name == "panel_list":
                return {"ok": True, "panels": [], "count": 0}
            raise _refusal_error(
                "glyph_host_unavailable",
                "mcp",
                "no live Glyph panel host proxy is connected to this session",
            )
        raw = await asyncio.to_thread(
            host.proxy.call_tool,
            tool_name,
            arguments,
            auth_token=host.auth_token,
            workspace_id=host.workspace_id,
        )
        if not isinstance(raw, dict):
            raise _refusal_error(
                "glyph_host_invalid_response",
                "mcp",
                "Glyph panel host proxy returned a non-object response",
                secret=host.auth_token,
            )
        scrubbed = _scrub_secret(raw, host.auth_token)
        try:
            encoded = json.dumps(scrubbed, separators=(",", ":"), allow_nan=False).encode("utf-8")
        except (TypeError, ValueError) as error:
            raise _refusal_error(
                "glyph_host_invalid_response",
                "mcp",
                "Glyph panel host proxy returned non-JSON payload",
                secret=host.auth_token,
            ) from error
        if len(encoded) > host.max_response_bytes:
            raise _refusal_error(
                "glyph_snapshot_too_large",
                "mcp",
                f"Glyph panel host response exceeded {host.max_response_bytes} bytes",
            )
        if scrubbed.get("ok") is False:
            code = str(scrubbed.get("code") or scrubbed.get("error") or "glyph_proxy_refused")
            cause = str(scrubbed.get("detail") or scrubbed.get("error") or code)
            raise _refusal_error(code, "mcp", cause, secret=host.auth_token)
        return scrubbed

    @api.tool(annotations=read)
    async def glyph_panels_list() -> dict[str, Any]:
        """List live Glyph panels exposed by the bound session panel proxy."""
        return await call_glyph("panel_list", {})

    @api.tool()
    async def glyph_panel_set_params(
        patch: dict[str, Any],
        panel_id: Annotated[str, Field(strict=True, min_length=1)] | None = None,
        expected_revision: Annotated[int, Field(strict=True, ge=0)] | None = None,
        force: Annotated[bool, Field(strict=True)] = False,
    ) -> dict[str, Any]:
        """Update ephemeral read-tier parameters on a bound live Glyph panel."""
        arguments: dict[str, Any] = {"patch": patch, "force": force}
        if panel_id is not None:
            arguments["panel_id"] = panel_id
        if expected_revision is not None:
            arguments["expected_revision"] = expected_revision
        return await call_glyph("panel_set_params", arguments)

    @api.tool()
    async def glyph_panel_step(
        mode: _GLYPH_STEP_MODE,
        value: Any = None,
        panel_id: Annotated[str, Field(strict=True, min_length=1)] | None = None,
        expected_revision: Annotated[int, Field(strict=True, ge=0)] | None = None,
        force: Annotated[bool, Field(strict=True)] = False,
    ) -> dict[str, Any]:
        """Step or reposition the cursor on a bound live Glyph panel."""
        arguments: dict[str, Any] = {"mode": mode, "force": force}
        if panel_id is not None:
            arguments["panel_id"] = panel_id
        if value is not None:
            arguments["value"] = value
        if expected_revision is not None:
            arguments["expected_revision"] = expected_revision
        return await call_glyph("panel_step", arguments)

    @api.tool(annotations=read)
    async def glyph_panel_snapshot(
        panel_id: Annotated[str, Field(strict=True, min_length=1)] | None = None,
        format: _GLYPH_SNAPSHOT_FORMAT = "summary",
        width: Annotated[int, Field(strict=True, ge=20, le=512)] | None = None,
        height: Annotated[int, Field(strict=True, ge=6, le=256)] | None = None,
        png_size: Annotated[int, Field(strict=True, ge=64, le=4096)] | None = None,
    ) -> dict[str, Any]:
        """Capture a bounded read-tier snapshot from a bound live Glyph panel."""
        arguments: dict[str, Any] = {"format": format}
        if panel_id is not None:
            arguments["panel_id"] = panel_id
        if width is not None:
            arguments["width"] = width
        if height is not None:
            arguments["height"] = height
        if png_size is not None:
            arguments["png_size"] = png_size
        return await call_glyph("panel_snapshot", arguments)

    return api
