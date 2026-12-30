"""Bind an owner-confirmed Codex connection to one dedicated Advisor run."""
from __future__ import annotations

import json
import re
from datetime import date, datetime
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, model_validator

from .. import session
from ..agent_accounts import PROVIDER_ROUTES, SYNTH
from ..model_routes import model_route, provider_routes
from ..review_agents import review_agent
from .storage import Closed, Local, digest, key

Id = Annotated[str, Field(min_length=1, max_length=192, pattern=r"^[^\x00-\x1f\x7f]+$")]
Sha = Annotated[str, Field(pattern="^[a-f0-9]{64}$")]
Count = Annotated[int, Field(ge=0, le=2**63-1)]
Checkpoint = Literal["kickoff", "draft_ready"]
READ_TOOLS = ("advisor_read", "advisor_list", "advisor_count")
_REGISTERED_PROVIDERS = frozenset(PROVIDER_ROUTES.values())


class Agreement(Closed):
    thread: Id
    host_session: Id
    caller_run: Id
    attempt: Id
    case_id: Id
    case_revision: Id
    spec_id: Id
    spec_date: Id
    spec_revision: Id
    spec_sha256: Sha
    provider: Literal["inkling-2-mini", "chatgpt-subscription", "morph-subscription", "reflection-subscription", "on-device"]
    model: Id
    roots: list[str] = Field(max_length=8)
    cap_micros: Count
    subscription_steps: int = Field(default=0, ge=0, le=256)
    questions: bool = False
    max_messages: int = Field(ge=1, le=256)
    max_message_bytes: int = Field(ge=1, le=2048)
    checkpoints: list[Checkpoint] = Field(min_length=1, max_length=2)

    @model_validator(mode="after")
    def validate_authority(self):
        if date.fromisoformat(self.spec_date).isoformat() != self.spec_date:
            raise ValueError("spec_date_invalid")
        if len(set(self.checkpoints)) != len(self.checkpoints):
            raise ValueError("checkpoint_duplicated")
        if self.questions and not self.roots:
            raise ValueError("questions_require_evidence")
        if self.provider not in _REGISTERED_PROVIDERS or provider_routes(self.provider) is None:
            raise ValueError("provider_invalid")
        if model_route(self.provider, self.model) is None:
            if self.provider == SYNTH.provider:
                raise ValueError("metered_binding_invalid")
            raise ValueError("model_invalid")
        if self.provider == SYNTH.provider:
            if self.subscription_steps:
                raise ValueError("metered_binding_invalid")
        elif self.cap_micros != 0 or not self.subscription_steps:
            raise ValueError("subscription_quota_required")
        return self


class Outbox(Closed):
    after: Count = 0


class Citation(Closed):
    message: int = Field(gt=0, lt=2**63)
    read_seq: int = Field(gt=0, lt=2**63)


def inspect_outbox(local: Local, request: Outbox | Citation) -> dict:
    """Reopen an existing receipt. This operation cannot acknowledge or post advice."""
    pair = local.get(local.binding_name)
    if not pair.get("generation") or pair.get("revoked"):
        raise ValueError("advisor_disconnected")
    client = local.client
    head = client.companion("status")
    if head.get("status") != "active" or head.get("generation") != pair["generation"]:
        raise ValueError("advisor_disconnected")
    result = client.companion("messages" if isinstance(request, Outbox) else "citation",
                              generation=pair["generation"], **request.model_dump())
    after = client.companion("status")
    if (any(after.get(k) != head.get(k) for k in ("generation", "status", "availability", "position"))
            or local.get(local.binding_name) != pair):
        raise ValueError("advisor_citation_changed")
    return result


class FilePin(Closed):
    root: int = Field(ge=0, le=7)
    path: str = Field(min_length=1, max_length=240)
    sha256: Sha

    @model_validator(mode="after")
    def relative(self):
        if (any(not p or p.startswith(".") for p in self.path.split("/"))
                or len(self.path.encode()) > 240 or any(ord(c) < 32 for c in self.path)):
            raise ValueError("relative_evidence_required")
        return self


class Event(Closed):
    event_id: Id
    position: Count
    kind: Checkpoint
    turn: Id | None = None
    revision: Id
    emitted_at: Id
    brief: str = Field(min_length=1, max_length=3072)
    files: list[FilePin] = Field(max_length=64)

    def packet(self, thread: str) -> dict:
        when = datetime.fromisoformat(self.emitted_at)
        if not when.tzinfo or not self.brief.strip() or len(self.brief.encode()) > 3072:
            raise ValueError("invalid_checkpoint")
        if self.kind == "draft_ready" and not self.turn:
            raise ValueError("host_turn_required")
        files = sorted(self.files, key=lambda f: (f.root, f.path))
        if len({(p.root, p.path) for p in files}) != len(files):
            raise ValueError("duplicate_evidence")
        pins = [pin.model_dump() for pin in files]
        # Match the pinned Rust struct's field order, including unicode filenames.
        raw = json.dumps(pins, ensure_ascii=False, separators=(",", ":")).encode()
        return self.model_dump() | {
            "origin": "codex", "thread": thread, "files": pins,
            "tree_sha256": digest(raw), "file_count": len(pins),
        }


def profile(agreement: Agreement) -> dict:
    advisor = review_agent("advisor")
    advisor["tools"] = ["notify_user", *(READ_TOOLS if agreement.roots else ())]
    if agreement.questions:
        advisor["tools"].append("advisor_ask_owner")
    advisor["context"] = {"items": []}
    return session.starter() | {
        "wake": "manual", "advisor": False, "side": agreement.provider,
        "subagents": "on", "agents": [advisor],
    }


def named_run(client) -> None:
    if (client.viewer is not None or client.run == "main"
            or not re.fullmatch(r"[a-zA-Z0-9_-]{1,96}", client.run)):
        raise ValueError("named_owner_run_required")


def verify_runtime(local: Local) -> None:
    """Check the active connection against the process pin, including after reconnect."""
    client = local.client
    if client.viewer is not None:
        raise ValueError("owner_required")
    status = client.send("describe")
    if Path(status["target"]).resolve(strict=True) != local.workspace:
        raise ValueError("workspace_changed")
    session.check_runtime_identity(client.state, status, local.runtime_sha256)
    if "side_angel_v1" not in client.capabilities:
        raise ValueError("incompatible_runtime")


def attach(local: Local) -> dict:
    """No start, configure, fallback runtime, automatic upgrade or replacement job."""
    verify_runtime(local)
    return local.client.send("owner_view")


def preview(local: Local, agreement: Agreement) -> dict:
    named_run(local.client)
    roots = []
    for raw in agreement.roots:
        path = Path(raw)
        if not path.is_absolute() or path == Path("/") or path.resolve(strict=True) != path or not path.is_dir():
            raise ValueError("absolute_real_directory_required")
        st = path.stat()
        pinned = {"path": str(path), "device": st.st_dev, "inode": st.st_ino}
        if pinned in roots:
            raise ValueError("duplicate_root")
        roots.append(pinned)
    claims = agreement.model_dump() | {"host": "codex", "roots": roots}
    binding = {"project": local.project, "boundary": local.boundary, "run": local.client.run, "binding": claims}
    return binding | {"confirmation": key(binding)}


def bind(local: Local, agreement: Agreement, confirmation: str) -> dict:
    snapshot = preview(local, agreement)
    if confirmation != snapshot["confirmation"]:
        raise ValueError("binding_preview_changed")
    client = local.client
    with local.edit(local.binding_name) as pairing:
        if pairing.get("confirmation") not in (None, confirmation):
            raise ValueError("binding_conflict")
        if pairing.get("revoked"):
            raise ValueError("binding_revoked")
        expected = profile(agreement)
        session.connect(client, local.workspace, expected, require_capability="side_angel_v1")
        current = client.send("owner_view")
        if current.get("profile") != expected:
            raise ValueError("advisor_profile_changed")
        receipt = client.companion(
            "bind", binding=snapshot["binding"] | {"profile_revision": current["profile_revision"]},
        )
        if receipt.get("run") != client.run or receipt.get("model") != agreement.model:
            raise ValueError("binding_identity_changed")
        if local.boundary != snapshot["boundary"]:
            raise ValueError("workspace_changed")
        keep_roots(local, snapshot)
        pairing.update(confirmation=confirmation, generation=receipt["generation"], boundary=snapshot["boundary"],
                       thread=agreement.thread, host_session=agreement.host_session,
                       run=client.run, revoked=False)
        return receipt


def _roots_name(run: str) -> str:
    return "roots-" + key(run)


def keep_roots(local: Local, snapshot: dict) -> None:
    """Keep the confirmed folders beside the pairing: the runtime reads that file whole and bounds it at 8 KiB."""
    with local.edit(_roots_name(local.client.run)) as granted:
        granted.update(confirmation=snapshot["confirmation"], roots=[pin["path"] for pin in snapshot["binding"]["roots"]])


def granted_roots(local: Local) -> tuple[Path, ...] | None:
    """The folders of the confirmed agreement. None: this pairing was made before they were kept."""
    granted = local.get(_roots_name(local.client.run))
    if granted.get("confirmation") != local.get(local.binding_name).get("confirmation"):
        return None
    return tuple(Path(path) for path in granted["roots"])


def host(local: Local, context) -> dict:
    """Only transport metadata can select a host. Tool arguments contain no thread or run selector."""
    pairing = local.get(local.binding_name)
    if not pairing or pairing.get("revoked") or pairing.get("host") == "manager":
        raise ValueError("advisor_disconnected")
    if pairing.get("boundary") != local.boundary:
        raise ValueError("workspace_changed")
    request = context.request_context
    meta = request.meta
    fields = meta.model_dump(by_alias=True) if hasattr(meta, "model_dump") else meta
    if (not isinstance(fields, dict) or fields.get("threadId") != pairing["thread"]
            or fields.get("sessionId") != pairing["host_session"]):
        raise ValueError("foreign_host_connection")
    verify_runtime(local)
    active = local.client.companion("status")
    if active.get("status") != "active" or any(
        active.get(k) != pairing.get(k) for k in ("run", "generation", "thread", "host_session")
    ):
        raise ValueError("advisor_disconnected")
    return active


def revocation(binding: dict) -> dict | None:
    if not binding.get("revoked"):
        return None
    seq = binding.get("revoked_seq")
    if type(seq) is int and seq > 0:
        return {"status": "revoked", "seq": seq}
    return {"status": "revocation_pending", "local_access": False, "runtime_confirmed": False}


def lifecycle(local: Local, action: Literal["disable", "enable", "disconnect"]) -> dict:
    """Fence local access before attempting the idempotent runtime revocation."""
    if local.client.viewer is not None:
        raise ValueError("owner_required")
    with local.edit(local.binding_name) as pairing:
        if not pairing.get("generation"):
            raise ValueError("advisor_unbound")
        generation = pairing["generation"]
        if action != "disconnect":
            if action not in {"disable", "enable"}:
                raise ValueError("invalid_lifecycle")
            if pairing.get("revoked"):
                raise ValueError("binding_revoked")
            verify_runtime(local)
            return local.client.companion("pause", generation=generation, paused=action == "disable")
        pairing["revoked"] = True
        pending = revocation(pairing)
        if pending["status"] == "revoked":
            return pending
    # The local denial is durable before the first socket read. A lost reply
    # cannot admit another host operation. A retry uses the same generation.
    try:
        verify_runtime(local)
        result = local.client.companion("revoke", generation=generation)
    except (OSError, EOFError, RuntimeError, KeyError, TypeError, ValueError):
        return pending
    if (not isinstance(result, dict) or result.get("status") != "revoked"
            or type(result.get("seq")) is not int or result["seq"] <= 0):
        return pending
    with local.edit(local.binding_name) as pairing:
        if (pairing.get("generation") != generation or not pairing.get("revoked")
                or pairing.get("revoked_seq", result["seq"]) != result["seq"]):
            raise ValueError("binding_conflict")
        pairing["revoked_seq"] = result["seq"]
        return revocation(pairing)
