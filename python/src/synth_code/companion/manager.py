"""Direct owner messages. A local action cannot opt the owner into inference."""

from __future__ import annotations

import re
from typing import Literal, Self

from pydantic import Field, model_validator

from .. import installer
from .. import session as runtime
from ..client import Client
from ..review_agents import review_agent
from . import pairing, questions
from .pairing import Count, Id, Sha
from .state import Session
from .storage import Closed, Local, canonical, decode, exclusive, key

CAPABILITY = "side_angel_manager_v1"
ENTRY = "manager-entry"
MODEL = "inkling-2-mini"


def _valid(text: str) -> str:
    if (not text.strip() or "\0" in text or len(text.encode()) > 4096
            or any(ord(ch) < 32 and ch not in "\t\r\n" for ch in text)):
        raise ValueError("invalid_manager_message")
    return text


class PanelReference(Closed):
    panel_id: Id
    target_sha256: Sha | None = None

    def attach(self, client, status: dict, text: str) -> str:
        """Check the visible panel again before adding evidence to a model message."""
        from ..surface_graph import SurfaceGraphStore, SurfaceNotFoundError, SurfaceVisibility
        from ..surface_runtime import refresh_session_panels

        root = refresh_session_panels(client, status)
        if root is None:
            raise ValueError("panel_changed")
        try:
            panel = SurfaceGraphStore(root / "graph.json").get_surface(self.panel_id)
        except SurfaceNotFoundError as exc:
            raise ValueError("panel_changed") from exc
        identity = panel.evidence
        if (panel.intent.visibility is not SurfaceVisibility.VISIBLE or panel.stale or not identity
                or identity.run_id != client.run):
            raise ValueError("panel_changed")
        expected = identity.targets[0].sha256 if identity.targets else None
        if self.target_sha256 != expected:
            raise ValueError("panel_changed")
        # Paths, titles, screenshots and guest content stay on the owner device.
        reference = canonical(self.model_dump(exclude_none=True)).decode("utf-8")
        with_panel = f"{text}\n\nActive panel reference: {reference}"
        return with_panel if len(with_panel.encode()) <= 4096 else text


class Draft(Closed):
    operation: Id
    epoch: Sha
    text: str = Field(min_length=1, max_length=4096)
    # Only the foreground owner may explicitly send an instruction against the
    # roster that was visible when the draft was submitted.
    team_revision: Sha | Literal["empty"] | None = None
    panel: PanelReference | None = None


class Plan(Closed):
    operation: Id
    epoch: Sha | None = None
    goal: str = Field(min_length=1, max_length=4096)
    cap_micros: Count
    send: bool

    @model_validator(mode="after")
    def funding(self) -> Self:
        _valid(self.goal)
        if self.send != (self.cap_micros > 0):
            raise ValueError("manager_allowance_required")
        return self


class Access(Closed):
    action: Literal["enable", "disable", "disconnect"]
    generation: Sha


def change_access(local: Local, request: Access):
    current = local.get(local.binding_name)
    if (current.get("host") != "manager" or request.generation != current.get("generation")
            or current.get("boundary") != local.boundary):
        raise ValueError("manager_session_changed")
    return pairing.lifecycle(local, request.action)


class Start(Closed):
    plan: Plan
    confirmation: Sha


class Proposal(Closed):
    kind: Literal["session"]
    goal: str = Field(min_length=1, max_length=512)
    role: Literal["advisor", "visualizer"] | None = None


class AgentProposal(Closed):
    kind: Literal["agent"]
    number: int = Field(ge=1, le=64)
    action: Literal["message", "pause", "resume", "stop", "status", "result"]
    text: str | None = Field(default=None, min_length=1, max_length=1024)

    @model_validator(mode="after")
    def check_message(self) -> Self:
        if (self.action == "message") != (self.text is not None):
            raise ValueError("invalid_manager_proposal")
        if self.text is not None:
            _valid(self.text)
        return self


class Outline(Closed):
    kind: Literal["outline"]
    title: str = Field(min_length=1, max_length=72)
    items: list[str] = Field(min_length=1, max_length=6)


class Response(Closed):
    reply: str = Field(min_length=1, max_length=4096)
    proposal: Proposal | AgentProposal | Outline | None = None


def _profile(role: Literal["manager", "advisor", "visualizer"] = "manager"):
    # No tools, cadence, context sources, workspace permissions or cross-agent grants.
    agent = review_agent(role) | {"tools": [], "context": {"items": []}}
    starter = runtime.starter().copy()
    # The public exporter emits an explicit empty machine list. Manager's
    # dedicated profile requires absence and must never inherit real machines.
    if starter.get("machines", []) != []:
        raise ValueError("manager_dedicated_profile_required")
    starter.pop("machines", None)
    return starter | {"wake": "manual", "advisor": False, "agents": [agent],
                      "side": MODEL, "subagents": "on"}


def _target(session: Session, epoch: str):
    head, data = session.snapshot()
    status = session.client.companion("status")
    if (head.epoch != epoch or status.get("status") not in {"unbound", "active"}
            or status.get("generation") != head.generation or status.get("position") != head.position
            or status.get("availability", 0) != head.availability):
        raise ValueError("manager_session_changed")
    return head, data, status


def ensure_plugins_store_root(local: Local):
    """Ensure `local.plugins_store_root` points to a real on-disk PackageManager store."""
    existing = getattr(local, "plugins_store_root", None)
    if existing is not None:
        return existing
    store_root = local.workspace / ".synth" / "plugins"
    local.plugins_store_root = store_root
    return store_root


def preview(local: Local, plan: Plan) -> dict:
    """A deterministic, named new run. No daemon start, model call or workspace scan."""
    ensure_plugins_store_root(local)
    if local.client.viewer is not None:
        raise ValueError("owner_required")
    if plan.epoch is None:
        if local.client.run != ENTRY:
            raise ValueError("manager_origin_required")
    else:
        pairing.attach(local)
        _target(Session(local), plan.epoch)
        if CAPABILITY not in local.client.capabilities:
            raise ValueError("incompatible_runtime")
    seed = [local.boundary, local.client.run, plan.operation]
    manifest = {"project": local.project, "boundary": local.boundary, "run": "mgr-" + key(seed)[:24],
                "runtime": local.runtime_sha256, "profile": key(_profile()), "origin": local.client.run,
                "plan": key(plan.model_dump()), "model": MODEL if plan.send else None,
                "cap_micros": plan.cap_micros, "send": plan.send}
    return manifest | {"confirmation": key(manifest)}


def start(local: Local, request: Start) -> dict:
    """Only an explicit owner confirmation can open a fresh, independent run."""
    plan = request.plan
    offer = preview(local, plan)
    if request.confirmation != offer["confirmation"]:
        raise ValueError("manager_preview_changed")
    return open_run(local, request, offer)


def open_run(local: Local, request: Start, offer: dict, *, assignment: dict | None = None):
    """Bind one private manual run. Only its parent may submit a worker's initial order."""
    plan = request.plan
    role = assignment["role"] if assignment else "manager"
    capability = "side_angel_team_v1" if assignment else CAPABILITY
    with Client(local.client.state, offer["run"]) as child, installer.command_guard():
        target = Local(child, local.workspace)
        target.plugins_store_root = ensure_plugins_store_root(local)
        if child.state.exists() and child.state.stat().st_mode & 0o077:
            raise ValueError("state_directory_must_be_private")
        with exclusive(target.root, "start-" + key(child.run)):
            receipt = target.get(target.binding_name)
            if receipt.get("revoked") or receipt.get("confirmation", request.confirmation) != request.confirmation:
                raise ValueError("manager_session_conflict")
            if target.boundary != offer["boundary"] or target.runtime_sha256 != offer["runtime"]:
                raise ValueError("manager_preview_changed")
            profile = _profile(role)
            runtime.connect(child, target.workspace, profile, require_capability=capability)
            owner = child.send("owner_view")
            if owner.get("profile") != profile or target.boundary != offer["boundary"]:
                raise ValueError("manager_profile_changed")
            access = {"boundary": target.boundary, "confirmation": request.confirmation,
                      "profile_revision": owner["profile_revision"], "cap_micros": plan.cap_micros}
            if assignment is not None:
                access["assignment"] = assignment
            result = child.companion("manager_open", access=access)
            if (result.get("run") != child.run or result.get("profile") != role
                    or result.get("model") != MODEL
                    or receipt.get("generation", result["generation"]) != result["generation"]):
                raise ValueError("manager_session_conflict")
            if not receipt:
                with target.edit(target.binding_name) as lease:
                    if "generation" in lease or lease.get("revoked"):
                        raise ValueError("manager_session_conflict")
                    lease.update(host="manager", thread=child.run, host_session=target.boundary,
                                 run=child.run, boundary=target.boundary, confirmation=request.confirmation,
                                 generation=result["generation"], revoked=False)
                    # No brief in the authorization file, automatic snapshot or another run.
                    with target.edit("brief-" + key(child.run)) as record:
                        record.update(confirmation=request.confirmation, goal=plan.goal)
            elif receipt.get("host") != "manager" or receipt.get("generation") != result["generation"]:
                raise ValueError("manager_session_conflict")
        if assignment is not None:
            return result
        started = {"kind": "started", "run": child.run, "cap_micros": plan.cap_micros}
        if not plan.send:
            return started | {"delivery": "local"}
        # Retrying a lost acknowledgement reuses the initial position and ID.
        # Pausing the session fences even a previously approved first message.
        message = {"generation": result["generation"], "position": -1, "availability": 0,
                   "operation": key([result["generation"], plan.operation]), "text": plan.goal}
        accepted = child.companion("manager_message", message=message)
        return started | {"delivery": "queued", **accepted}


def _response(text: str) -> dict:
    """A reply may suggest inert data. It cannot supply a run, route, cost or tool."""
    try:
        parsed = Response.model_validate(decode(text.encode()))
        _valid(parsed.reply)
        if isinstance(parsed.proposal, Proposal):
            _valid(parsed.proposal.goal)
        elif isinstance(parsed.proposal, Outline):
            _valid(parsed.proposal.title)
            for line in parsed.proposal.items:
                if len(_valid(line)) > 160:
                    raise ValueError("invalid_outline")
        return parsed.model_dump(exclude_none=True)
    except (TypeError, ValueError, RecursionError):
        return {"reply": text}


def _thread_item(row: dict) -> dict:
    view = {k: row[k] for k in ("turn", "text", "status", "seq")}
    if row["status"] == "answered":
        if row.get("model") != MODEL or not isinstance(row.get("reply"), str):
            raise ValueError("manager_model_unverified")
        view.update(_response(_valid(row["reply"])), role="manager", model=MODEL)
    return view


def thread(session: Session, *, epoch: str) -> dict:
    head, _, status = _target(session, epoch)
    if status.get("host") != "manager":
        raise ValueError("manager_session_required")
    client, local = session.client, session.local
    lease = local.get(local.binding_name)
    brief = local.get("brief-" + key(client.run))
    if (lease.get("host") != "manager" or lease.get("boundary") != local.boundary
            or lease.get("generation") != head.generation or lease.get("revoked")
            or brief.get("confirmation") != lease.get("confirmation")):
        raise ValueError("manager_session_changed")
    history = client.companion("manager_thread", generation=head.generation)
    if (history["position"] != head.position or history["availability"] != head.availability
            or local.get(local.binding_name) != lease):
        raise ValueError("manager_session_changed")
    items = [_thread_item(row) for row in history["items"]]
    return {"goal": brief["goal"], "items": items, "epoch": epoch, "budget": history["budget"]}


# Only whole, unambiguous local requests are intercepted. A message is never
# a session proposal just because a model is unavailable.
_START = re.compile(
    r"(?:(?:please\s+)?(?:open|launch|begin|start|create|kick off|spin up)\s+)?"
    r"(?:(?:a|another|the)\s+)?(?:new\s+)?(?:manager\s+)?session"
    r"(?:\s*(?:[,:-]\s*|\s+(?:for|to|about|called|named|on)\s+)(.+))?", re.IGNORECASE | re.DOTALL,
)
_VISUAL = re.compile(
    r"(?:(?:show|display|open|bring up|pull up|see)\s+(?:me\s+)?(?:the\s+|my\s+|our\s+)?(?:current\s+)?)?"
    r"(comparison|results?|evidence|visuals?|review|(?:pending )?questions?|(?:pending )?decisions?|"
    r"status|progress|overview|budget|usage|costs?|sessions?)", re.IGNORECASE,
)
# A named project or an additional task is not a request about this session.
_PROGRESS = re.compile(
    r"(?:check(?: on| out)?(?: (?:our|my|the|this))?(?: current)?"
    r"(?: (?:project|session|task)(?:'s)?)? (?:progress|status)"
    r"|how(?:'s| is) (?:this|our|the) (?:project|session|task) (?:going|coming along)"
    r"|how are we (?:doing|progressing))"
)


def local_request(text: str):
    clean = re.sub(r"^(?:hey\s+)?manager\b[,:\s]*", "", text.strip(), flags=re.IGNORECASE)
    clean = re.sub(r"^(?:(?:hey[, ]+)?(?:can|could|would) you\s+)?(?:please\s+)?", "", clean,
                   flags=re.IGNORECASE)
    clean = re.sub(r"[, ]+please[.!?]*$", "", clean, flags=re.IGNORECASE).strip().rstrip("!?.")
    if match := _START.fullmatch(clean):
        return "start", (match[1] or "").strip()
    name = clean.casefold().replace("’", "'")
    if _PROGRESS.fullmatch(" ".join(name.split())):
        return "summary", ""
    if name in {"hi", "hey", "hello", "what's up", "whats up", "what is up", "what's going on",
                "any updates", "how are things", "what's new", "catch me up"}:
        return "summary", ""
    if name in {"what's running", "how's it going", "what is running", "where are we", "what's the status"}:
        return "summary", ""
    if name in {"what needs my attention", "what's waiting", "any questions", "what do you need from me"}:
        return "question", ""
    if match := _VISUAL.fullmatch(name):
        topic = match[1].split()[-1]
        if topic in {"cost", "costs", "budget", "usage"}:
            return "budget", ""
        if topic in {"status", "progress", "overview"}:
            return "summary", ""
        if topic.startswith(("question", "decision")):
            return "question", ""
        if topic.startswith("session"):
            return "sessions", ""
        return "comparison", ""
    return None, ""


def _visual(session, owner, topic, head, data, status):
    if topic == "sessions":
        return {"kind": "sessions"}
    if topic == "budget":
        return {"kind": "budget", "budget": status.get("budget"), "host": status.get("host", "advisor")}
    if topic == "comparison":
        selected = data.get("selected", {})
        if selected.get("epoch") != head.epoch or not selected.get("ref"):
            return {"kind": "reply", "reply": "There’s no selected comparison in this session."}
        return {"kind": "comparison", "epoch": head.epoch, "selection": key(selected["ref"])}
    schedule = questions.manage(session)
    if topic == "question":
        pending = [q["id"] for q in schedule["questions"] if q["status"] in {"waiting", "deferred"}]
        if not pending:
            return {"kind": "reply", "reply": "No decisions are waiting on you."}
        return {"kind": "question", "epoch": head.epoch, "questions": pending}
    running = sum(row["phase"] == "running" for row in owner.get("side_activity", []))
    return {"kind": "summary", "phase": owner["phase"], "running": running,
            "waiting": schedule["waiting"], "deferred": schedule["deferred"]}


def send(session: Session, owner, draft: Draft):
    text = _valid(draft.text)
    head, data, status = _target(session, draft.epoch)
    topic, goal = local_request(text)
    # Address conversational greetings to a connected Manager. Explicit
    # controls (including status and usage) remain local at every limit.
    if status.get("host") == "manager" and re.fullmatch(
        r"(?:(?:hey )?manager[, ]+)?(?:hi|hello|hey|what['’]?s up|what is up)(?: manager)?[.?! ]*",
        text.strip(), re.IGNORECASE,
    ):
        topic = None
    if draft.team_revision is not None and status.get("host") == "manager":
        from . import team

        result = team.dispatch(session, head, status, draft)
        if result is not None:
            return result
    if topic == "start":
        return {"kind": "suggest", "goal": goal}
    if topic:
        return _visual(session, owner, topic, head, data, status)
    if status.get("host") != "manager":
        return {"kind": "unavailable", "reason": "not_connected", "model": MODEL}
    if status.get("model") != MODEL or status.get("provider") != MODEL:
        raise ValueError("manager_model_unverified")
    budget = status["budget"]
    if budget["held_micros"] > 0 and not status.get("team_revision"):
        raise ValueError("manager_settlement_pending")
    if budget["cap_micros"] == 0:
        return {"kind": "unavailable", "reason": "zero_cap", "model": MODEL}
    if budget["remaining_micros"] <= 0:
        raise ValueError("manager_cap_exhausted")
    # User controls and direct worker instructions must parse the original draft.
    if draft.panel is not None:
        text = draft.panel.attach(session.client, status, text)
    message = {"generation": head.generation, "availability": head.availability, "position": head.position,
               "operation": key([head.generation, draft.operation]), "text": text}
    accepted = session.client.companion("manager_message", message=message)
    return {"kind": "queued", **accepted, "role": "manager", "model": MODEL}
