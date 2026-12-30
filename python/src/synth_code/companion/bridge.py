"""Project-registered Codex stdio tools. There is no general owner-command proxy."""
from __future__ import annotations

import re
from threading import Lock
from types import SimpleNamespace
from typing import Literal

import anyio
from pydantic import Field, ValidationError

from ..client import Client, Rejected
from . import (
    SOURCE_CONTEXT,
    catalog,
    evidence,
    pairing,
    panels,
    preferences,
    questions,
    registration,
)
from .pairing import Count, Id, Sha
from .state import Session, summarize
from .storage import Closed, Local, canonical


class Empty(Closed):
    pass


class After(Closed):
    after: Count = 0


class Acknowledge(Closed):
    message: int = Field(gt=0, lt=2**63)


class Claim(Acknowledge):
    claim: Literal["applied", "ignored", "deferred"]


class AnswerAck(Closed):
    uid: Sha


class Query(Closed):
    query: Id
    limit: int = Field(ge=1, le=10, default=10)


class Reference(Closed):
    ref: dict


class Select(Reference):
    query: Id | None = None
    peer: dict | None = None
    epoch: Sha


class Preferences(Closed):
    """Empty reads. Settings apply to this interaction only and expire with it."""

    settings: dict[str, str] | None = None
    expected: int | None = None
    epoch: Sha | None = None


class Transport(Closed):
    thread: Id
    host_session: Id


def identity(request):
    meta = request.meta
    fields = meta.model_dump(by_alias=True) if hasattr(meta, "model_dump") else meta
    if not isinstance(fields, dict):
        raise ValueError("transport_metadata_required")  # noqa: TRY004 - missing host metadata
    return Transport(thread=fields.get("threadId"), host_session=fields.get("sessionId")).model_dump()


# The fixed discovery schema contains neither local data nor an authority selector.
_TOOLS = {
    "advisor_identity": (Empty, "Show only this request's Codex transport identity for owner pairing."),
    "advisor_status": (Empty, "Read the current checkpoint, limits and shared selection."),
    "advisor_checkpoint": (pairing.Event, "Commit one granted kickoff or draft-ready checkpoint for review."),
    "advisor_messages": (After, "Read pending advice. Stale revisions have no advice body."),
    "advisor_acknowledge": (Acknowledge, "Acknowledge receipt of one advice message."),
    "advisor_disposition": (Claim, "Record the host's claim for an acknowledged current message."),
    "advisor_ask": (questions.Ask, "Request one human decision about the selected revision."),
    "advisor_answers": (Empty, "Read undelivered answers in this host inbox."),
    "advisor_answer_ack": (AnswerAck, "Acknowledge one human answer in the host inbox."),
    "advisor_panels": (panels.Command, "Inspect and request named views without moving human focus."),
    "advisor_evidence": (Reference, "Resolve a shared comparison or explicitly granted local citation."),
    "advisor_select": (Select, "Show a shared citation on the current session when the owner is not focused."),
    "advisor_preferences": (Preferences, "Read how the owner wants results shown, or record it for this interaction."),
    "advisor_catalog": (Empty, "Inspect integration availability without installing or authorizing anything."),
    "advisor_index_search": (Query, "Search the granted read-only project index."),
    "advisor_index_return": (Empty, "Reopen results around the selected search hit."),
    "advisor_input": (Empty, "Read pending explicit user submissions for this thread."),
    "advisor_input_ack": (AnswerAck, "Acknowledge receipt of a foreground user submission by ID."),
}

if SOURCE_CONTEXT:
    from . import guidance

    _TOOLS["read_project_guidance"] = (Empty, "Read one shared statement for this thread. Advisory only.")


def tools(local: Local):
    try:
        registration.registration(local)
    except (OSError, ValueError):
        return {}
    binding = local.get(local.binding_name)
    if not binding:
        return {"advisor_identity": _TOOLS["advisor_identity"]}
    if binding.get("revoked") or binding.get("host") == "manager":
        return {}
    try:
        pairing.verify_runtime(local)
        active = local.client.companion("status")
        if active.get("status") != "active" or active.get("generation") != binding.get("generation"):
            return {}
    except (OSError, ValueError, EOFError, RuntimeError, KeyError, TypeError):
        return {}
    allowed = _TOOLS.copy()
    if active.get("questions") is not True:
        for name in ("advisor_ask", "advisor_answers", "advisor_answer_ack"):
            allowed.pop(name)
    if SOURCE_CONTEXT and not guidance.available(local, active["generation"]):
        allowed.pop("read_project_guidance")
    if catalog.index_grant(local, "codex"):
        return allowed
    return {name: tool for name, tool in allowed.items() if not name.startswith("advisor_index_")}


def _status(session, active):
    head, data = session.snapshot()
    result = {k: active[k] for k in ("model", "provider", "position", "checkpoints", "budget") if k in active}
    progress = summarize(session.client, session.client.send("owner_view"), active)
    result.update(phase=progress["phase"], cursor=progress["cursor"], recovery=progress["recovery"],
                  activity=[row for row in progress["activity"] if row["role"] == "advisor"])
    selected = data.get("selected", {})
    if selected.get("epoch") == head.epoch:
        try:
            evidence.open_ref(session.local, selected["ref"], "codex")
            result["selected"] = selected["ref"]
        except (OSError, ValueError):
            pass
    if active.get("questions") is True:
        result.update(caller_run=active.get("caller_run"), host_turn=active.get("host_turn"))
        result["questions"] = [
            card for row in data.get("questions", {}).values()
            if (card := questions.describe(session, row, head, int(session.clock()), "codex"))["status"]
            in ("waiting", "deferred")
        ]
    return result | {"epoch": head.epoch, "session": head.scope}


def _dispatch(session, active, name, value):
    local, generation = session.local, active["generation"]
    if name == "advisor_status":
        return _status(session, active)
    if SOURCE_CONTEXT and name == "read_project_guidance":
        return guidance.read(session)
    if name == "advisor_checkpoint":
        from .review_context import for_checkpoint
        event = value.packet(active["thread"])
        with for_checkpoint(session, event) as prior:
            if not SOURCE_CONTEXT:
                return local.client.companion("checkpoint", generation=generation, event=event, prior=prior)
            with guidance.for_checkpoint(session, event, prior) as pointer:
                extra = {"guidance": pointer} if pointer else {}
                return local.client.companion("checkpoint", generation=generation, event=event, prior=prior, **extra)
    if name in ("advisor_messages", "advisor_acknowledge", "advisor_disposition"):
        return local.client.companion(name.removeprefix("advisor_"), generation=generation, **value.model_dump())
    if name == "advisor_ask":
        return questions.ask(session, value, caller="codex")
    if name == "advisor_answers":
        return questions.inbox(session, "host")
    if name == "advisor_answer_ack":
        return questions.acknowledge(session, "host", value.uid)
    if name == "advisor_panels":
        from .display import control
        return control(session, value, role="codex")
    if name == "advisor_preferences":
        shown = (
            preferences.current(session) if value.settings is None
            else preferences.choose(session, preferences.PreferenceAction.INTERACTION, settings=value.settings,
                                    expected=value.expected, epoch=value.epoch)
        )
        return {name: shown[name] for name in ("effective", "scope", "why", "interaction_revision", "epoch")}
    if name == "advisor_catalog":
        return {"standard": catalog.catalog(local, False, agent=True),
                "experimental": catalog.catalog(local, True, agent=True)}
    if name == "advisor_evidence":
        return evidence.open_ref(local, value.ref, "codex")
    if name == "advisor_select":
        return evidence.show(session, value.ref, query=value.query, peer=value.peer,
                             role="codex", expected=value.epoch)
    if name == "advisor_index_search":
        return {"hits": catalog.index(local, "codex").search(value.query, limit=value.limit)}
    if name == "advisor_index_return":
        return evidence.return_to_results(session, "codex")
    if name in ("advisor_input", "advisor_input_ack"):
        from . import foreground
        return foreground.inbox(session) if name == "advisor_input" else foreground.acknowledge(session, value.uid)
    raise ValueError("tool_unavailable")


def _verify_payload(session, name, value, result):
    """Recheck response data without repeating the operation that produced it."""
    local = session.local
    if SOURCE_CONTEXT and name == "read_project_guidance":
        if guidance.read(session) != result:
            raise ValueError("guidance_changed")
        return
    if name == "advisor_messages":
        current = local.client.companion("messages", generation=session.generation, **value.model_dump())
        if current != result:
            raise ValueError("response_changed")
        return
    if name == "advisor_answers" and questions.inbox(session, "host") != result:
        raise ValueError("response_changed")
    if name == "advisor_input":
        from . import foreground
        if foreground.inbox(session) != result:
            raise ValueError("response_changed")
        return
    if name == "advisor_index_search":
        current = catalog.index(local, "codex").search(value.query, limit=value.limit)
        if result["hits"] != current:
            raise ValueError("response_changed")
        return
    if name == "advisor_index_return":
        if result != evidence.return_to_results(session, "codex"):
            raise ValueError("response_changed")
        return
    if name not in {"advisor_status", "advisor_select", "advisor_ask", "advisor_answers",
                    "advisor_evidence", "advisor_panels"}:
        return
    cards = list(result.get("questions", []))
    if "question" in result and isinstance(result["question"], dict):
        cards.append(result["question"])
    if cards:
        head, data = session.snapshot()
        for card in cards:
            row = data.get("questions", {}).get(card["id"])
            if not row or questions.describe(session, row, head, int(session.clock()), "codex") != card:
                raise ValueError("response_changed")
    references = [result.get("ref"), result.get("selected")]
    references.extend(row.get("ref") for row in result.get("blocks", []))
    if isinstance(result.get("peer"), dict):
        references.append(result["peer"].get("ref"))
    for group in ("questions", "answers"):
        references.extend(row.get("ref") for row in result.get(group, []))
    unique = {canonical(ref): ref for ref in references if isinstance(ref, dict)}
    for ref in unique.values():
        live = evidence.open_ref(local, ref, "codex")
        if result.get("ref") == ref and any(k in result and result[k] != v for k, v in live.items()):
            raise ValueError("response_changed")


def call(local: Local, request, name: str, arguments: dict):
    registration.registration(local)
    if len(canonical(arguments)) > 32768 or name not in _TOOLS:
        raise ValueError("tool_unavailable")
    if name == "advisor_identity":
        Empty.model_validate(arguments)
        return identity(request)
    context = SimpleNamespace(request_context=request)
    active = pairing.host(local, context)
    if name not in tools(local):
        raise ValueError("tool_unavailable")
    value = _TOOLS[name][0].model_validate(arguments)
    session = Session(local, generation=active["generation"])
    result = _dispatch(session, active, name, value)
    if len(canonical(result)) > 65536:
        raise ValueError("response_limit")
    if local.get(local.binding_name).get("revoked"):
        raise ValueError("advisor_disconnected")
    _verify_payload(session, name, value, result)
    # Reopening evidence can take time. Check the owner and runtime after that
    # read, including on the response path of a connection that was removed.
    registration.registration(local)
    current = pairing.host(local, context)
    if current["generation"] != active["generation"] or current.get("availability") != active.get("availability"):
        raise ValueError("advisor_disconnected")
    if name != "advisor_checkpoint" and current["position"] != active["position"]:
        raise ValueError("revision_changed")
    return result


def refusal(error):
    if isinstance(error, ValidationError):
        return "invalid_arguments"
    if isinstance(error, OSError | EOFError):
        return "local_unavailable"
    code = getattr(error, "code", str(error))
    if isinstance(error, Rejected) and isinstance(error.refusal, dict):
        check = error.refusal.get("failed_check")
        if isinstance(check, str) and check.startswith("manager_"):
            code = check
    if isinstance(code, str):
        code = code.partition(":")[0]  # `guidance_text_refused: <why>` keeps its code.
    return code if isinstance(code, str) and re.fullmatch(r"[a-z][a-z0-9_]{2,90}", code) else "request_refused"


def server(local: Local):
    from mcp import types
    from mcp.server.lowlevel import Server

    rpc = Server("synth-advisor", version="1")
    lock = Lock()

    def invoke(request, name, arguments):
        with lock:
            try:
                return call(local, request, name, arguments)
            except (OSError, EOFError, ValueError, TypeError, KeyError, RuntimeError) as error:
                return types.CallToolResult(isError=True, content=[types.TextContent(type="text", text=refusal(error))])

    @rpc.list_tools()
    async def available():
        catalog_now = await anyio.to_thread.run_sync(tools, local)
        return [types.Tool(name=name, description=description, inputSchema=model.model_json_schema())
                for name, (model, description) in catalog_now.items()]

    @rpc.call_tool(validate_input=False)
    async def handle(name: str, arguments: dict):
        return await anyio.to_thread.run_sync(invoke, rpc.request_context, name, arguments)

    return rpc


def serve(local: Local):
    from mcp.server.stdio import stdio_server

    from .codex_turns import following  # It calls `call` above, so it cannot be imported with this module.

    registration.registration(local)
    rpc = server(local)
    async def run():
        async with stdio_server() as (reader, writer):
            await rpc.run(reader, writer, rpc.create_initialization_options())
    # Codex starts this server with the thread and ends it with the thread, so the reader lives as long.
    with Client(local.client.state, local.client.run) as own, following(Local(own, local.workspace)):
        anyio.run(run)
