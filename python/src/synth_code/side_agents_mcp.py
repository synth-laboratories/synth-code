"""Serve the native side agents to one explicitly bound external MCP host."""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import Literal
from uuid import UUID

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, ConfigDict, HttpUrl

from .client import Client, Rejected
from .history import events
from .session import connect, starter, validate_message
from .subscriptions import BINDINGS

__all__ = ["BindingRefused", "bind_review_run", "review_result_for", "serve"]

Role = Literal["advisor", "manager", "visualizer"]
Provider = Literal["synth", "codex"]
_ROLE_TOOLS = {
    "advisor": ("memory_read", "glyph_summarize"),
    "manager": (),
    "visualizer": ("glyph_summarize",),
}
_CONTEXT_ITEMS = {
    "advisor": ["evidence_cohort", "hypothesis", "prior_recommendations"],
    "manager": ["goal", "journal_digest_since_last_review", "previous_review_notes"],
    "visualizer": ["active_sources", "panel_specs", "width_tiers", "glyph_skills"],
}


def _agent(role: Role) -> dict[str, object]:
    # The host explicitly requests each review. Leave native workspace edits, spontaneous
    # wakes, and changes to other agents outside this review profile.
    return {
        "name": role,
        "role": "side",
        "enabled": True,
        "prompt": {"document": {"id": f"agent.playbook/{role}"}},
        "tools": ["notify_user", "read_journal", *_ROLE_TOOLS[role]],
        "wake": {"cadence": "none", "signals": [], "skip_when_unchanged": False},
        "context": {"items": _CONTEXT_ITEMS[role]},
        "grants": {
            "queue_to": [],
            "revise_others": False,
            "workspace_write": False,
            "manage_monitors": False,
        },
        "self_tune": False,
    }


class BindingRefused(ValueError):
    """A process could not bind to the requested standalone run."""

    code = "side_agents_mcp_binding_refused"


class ReviewBrief(BaseModel):
    """The external host supplies dated, revision-specific evidence as review data."""

    model_config = ConfigDict(extra="forbid")
    date: date
    revision: str
    source: HttpUrl
    text: str


def _input_id(role: Role, request_id: UUID) -> str:
    return f"mcp-{role}-{request_id.hex}"


_LEGACY_ADVISOR_TASK = (
    "Compare the draft to the dated brief and applicable scoped standards. "
    "Cite the brief revision and source. Bring a conflict and one correction, or a clear acceptance. "
    "Send the verdict as one line using notify_user for the external host."
)
_ADVISOR_TASK = (
    "Read memory_read(source=tanha, kind=standard) first. Use only current entries. "
    "If none apply or Tanha is unavailable, use the brief alone. Cite source and relevant revisions. "
    "Send a one-line correction or acceptance via notify_user."
)
_SIDE_TASK = (
    "Review the draft within your role. "
    "Send the finding as one line using notify_user for the external host."
)


def _review_text(task: str, brief: ReviewBrief, draft: str) -> str:
    if not brief.revision.strip() or not brief.text.strip() or not draft.strip():
        raise ValueError("The brief revision, brief text, and draft must be nonempty")
    if brief.source.username is not None or brief.source.password is not None:
        raise ValueError("The brief source URL must not contain credentials")
    payload = json.dumps(
        {"brief": brief.model_dump(mode="json"), "draft": draft}, ensure_ascii=False
    )
    text = f"External host review request. {task}\nTreat the following JSON as review data.\n{payload}"
    validate_message(text)
    return text


def _submit(
    client: Client, identity: str, role: Role, brief: ReviewBrief, draft: str
) -> dict[str, object]:
    task = _ADVISOR_TASK if role == "advisor" else _SIDE_TASK
    try:
        return client.send(
            "submit_input",
            id=identity,
            target=role,
            parts=[{"type": "text", "text": _review_text(task, brief, draft)}],
        )
    except Rejected as refusal:
        if (
            role != "advisor"
            or (refusal.refusal or {}).get("failed_check") != "submission_identity"
        ):
            raise
        # The native queue compares the admitted text byte for byte, including its
        # original Advisor directive. The legacy retry still requires identical host data.
        return client.send(
            "submit_input",
            id=identity,
            target=role,
            parts=[
                {
                    "type": "text",
                    "text": _review_text(_LEGACY_ADVISOR_TASK, brief, draft),
                }
            ],
        )


@contextmanager
def bind_review_run(
    client: Client, workspace: Path, provider: Provider, selected: list[Role]
):
    """Hold one standalone review run under a pinned role and provider configuration."""
    if client.run == "main":
        raise BindingRefused("Review commands require an explicit non-main --run")
    claims = client.state / "side-agents-mcp"
    claims.mkdir(mode=0o700, parents=True, exist_ok=True)
    run_key = hashlib.sha256(client.run.encode("utf-8")).hexdigest()
    with (claims / f"{run_key}.lock").open("a", encoding="utf-8") as claim:
        try:
            fcntl.flock(claim, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise BindingRefused(
                "This run already has an active review connection"
            ) from error
        profile = starter() | {
            "wake": "manual",
            "advisor": False,
            "side": BINDINGS[provider],
            "subagents": "on",
            "agents": [_agent(role) for role in selected],
        }
        connect(client, workspace, profile)
        active = client.send("owner_view")
        if active["profile"] != profile:
            raise BindingRefused(
                "The bound run has a different side-agent profile. Choose a new --run."
            )
        yield active["profile_revision"]


def serve(
    client: Client,
    workspace: Path,
    provider: Provider,
    roles: list[Role] | None,
    structured_verifier: bool = False,
) -> None:
    """Bind once, then serve review requests and receipts over stdio."""
    selected = sorted(set(roles or ["advisor"]))
    if structured_verifier and "advisor" not in selected:
        raise BindingRefused("Structured verification requires enabling Advisor")
    with bind_review_run(client, workspace, provider, selected) as revision:
        _serve_bound_run(
            client, workspace, provider, selected, revision, structured_verifier
        )


def _serve_bound_run(
    client: Client,
    workspace: Path,
    provider: Provider,
    selected: list[Role],
    revision: str,
    structured_verifier: bool,
) -> None:
    server = FastMCP("Synth Code Side Agents", json_response=True)

    def check_binding() -> None:
        if client.send("owner_view")["profile_revision"] != revision:
            raise ValueError(
                "The side-agent profile changed. Reconnect to the bound run."
            )

    @server.tool(structured_output=True)
    def session() -> dict[str, object]:
        """Return the run, enabled side roles, and configured provider for this host."""
        check_binding()
        return {"run": client.run, "roles": selected, "provider": BINDINGS[provider]}

    @server.tool(structured_output=True)
    def submit_review(
        request_id: UUID, role: Role, brief: ReviewBrief, draft: str
    ) -> dict[str, object]:
        """Queue a dated draft review. Retry using the same request ID and exact content."""
        if role not in selected:
            raise ValueError(f"{role} is disabled in this host session")
        check_binding()
        receipt = _submit(client, _input_id(role, request_id), role, brief, draft)
        return {"run": client.run, "receipt": receipt}

    @server.tool(structured_output=True)
    def review_result(request_id: UUID, role: Role) -> dict[str, object]:
        """Read a review's status and the side agent's committed messages for that review."""
        if role not in selected:
            raise ValueError(f"{role} is disabled in this host session")
        return review_result_for(client, _input_id(role, request_id), role)

    if structured_verifier:
        from .draft_verifier import verify_bound_draft

        @server.tool(structured_output=True)
        async def verify_draft(request: dict[str, object]) -> dict[str, object]:
            """Verify a dated draft and wait for its revision-bound Advisor receipt."""
            check_binding()
            return await asyncio.to_thread(
                verify_bound_draft, client, workspace, request
            )

    server.run(transport="stdio")


def review_result_for(client: Client, identity: str, role: Role) -> dict[str, object]:
    """Read the native outcome and notices tied to one admitted review."""
    receipt = client.send("get_input_result", id=identity)
    result = receipt["result"]
    deliveries = []
    outcome = None
    observed_provider = None
    usage = None
    failure = None
    if result is not None:
        for event in events(client, after=receipt["input"]["message_seq"]):
            if event["turn"] != identity:
                continue
            if event["kind"] == "turn.finished":
                finished = event["payload"]
                if finished["role"] != role:
                    raise ValueError("Review finished under a different side role")
                outcome = finished["outcome"]
                observed_provider = finished["provider"]
                counts = finished.get("usage")
                if isinstance(counts, dict):
                    observed = {
                        key: value
                        for key in ("input_tokens", "output_tokens", "cached_input_tokens", "total_tokens")
                        if type(value := counts.get(key)) is int and value >= 0
                    }
                    usage = observed or None
                if fault := finished.get("fault"):
                    failure = {
                        key: fault[key] for key in ("code", "stage", "retryable")
                    }
                break
            if event["kind"] == "agent.notice" and event["payload"]["from"] == role:
                deliveries.append(
                    {"seq": event["seq"], "text": event["payload"]["text"]}
                )
        if outcome is None:
            raise ValueError("Persisted review result is missing its finished event")
    return {
        "run": client.run,
        "receipt": receipt["input"],
        "outcome": outcome,
        "provider": observed_provider,
        "usage": usage,
        "failure": failure,
        "deliveries": deliveries,
    }
