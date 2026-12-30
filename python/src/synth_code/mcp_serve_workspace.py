"""Local `serve-mcp` workspace projection (`2026-07-28`, ADR-001 §3, §4, §8.3, MCP03/MCP04).

Expose visibility-filtered research objects, notebook blocks, proof receipts, offline skills,
server metadata and bounded passive subscriptions alongside existing side-agent tools.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Final

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from . import skills as builtin_skills
from .limits import LIMITS
from .mcp_host.modern_client import (
    CACHE_SCOPE_PUBLIC,
    MCP_PROTOCOL_VERSION_20260728,
    SERVER_CARD_WELL_KNOWN_PATH,
)
from .mcp_openresearch_flow import export_workspace_flow_envelope
from .mcp_openresearch_items import deterministic_ulid
from .mcp_workspace_catalog import (
    WORKSPACE_FLOW_APP_URI,
    default_workspace_apps,
    workspace_metadata,
)
from .mcp_workspace_catalog import (
    default_workspace_tools as _default_workspace_tools,
)
from .mcp_workspace_models import (
    RESEARCH_OBJECT_SCHEMA_VERSION,
    EpistemicCertainty,
    EpistemicVerdict,
    MeasurementState,
    NotebookBlockProjection,
    ProofReceiptProjection,
    ResearchObjectEnvelope,
    ResearchObjectKind,
    SynthEntityRef,
    VisibilityPolicy,
    VisibilityScope,
    WorkspaceMcpError,
    WorkspaceProfile,
    canonical_sha256_hex,
)
from .versioning import HOST_RELEASE

__all__ = (
    "RESEARCH_OBJECT_SCHEMA_VERSION",
    "EpistemicCertainty",
    "EpistemicVerdict",
    "LocalEventRouter",
    "LocalEventSubscription",
    "LocalPluginEvent",
    "MeasurementState",
    "NotebookBlockProjection",
    "ProofReceiptProjection",
    "ResearchObjectEnvelope",
    "ResearchObjectKind",
    "SubscriberKind",
    "SynthEntityRef",
    "VisibilityPolicy",
    "VisibilityScope",
    "WorkspaceMcpError",
    "WorkspaceMcpStore",
    "WorkspaceProfile",
    "build_local_server_card",
    "register_workspace_mcp",
    "serve_standalone_workspace_mcp",
)

EVENT_SCHEMA_VERSION: Final = "synth.plugin.event.v1"
_SKILL_NAME_RE: Final = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_MAX_QUEUE_DEPTH: Final = LIMITS.workspace_event_queue_depth_max
_MAX_DEDUPE_KEYS: Final = LIMITS.workspace_event_dedupe_keys
_CHQ_REQUEST_STATE_HEX: Final = 24
_READ_ONLY_ANNOTATIONS: Final = ToolAnnotations(
    readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False,
)


class SubscriberKind(StrEnum):
    BLOCK = "block"
    VIEW = "view"
    PROJECTION = "projection"
    AGENT_TRIGGER = "agent_trigger"


_PASSIVE_SUBSCRIBER_KINDS: Final = frozenset(
    {SubscriberKind.BLOCK, SubscriberKind.VIEW, SubscriberKind.PROJECTION}
)


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _default_skill_lister() -> Sequence[str]:
    """Return all available offline skills, falling back to bundled skills if ~/.synth-code is unreadable."""
    try:
        return builtin_skills.available_skills()
    except OSError:
        return builtin_skills.bundled_skills()


@dataclass(frozen=True, slots=True)
class LocalPluginEvent:
    event_id: str
    event_type: str
    idempotency_key: str
    visibility: VisibilityPolicy
    payload: dict[str, Any]
    content_digest_sha256: str
    wake: bool = False
    wake_reason: str | None = None
    emitted_at_utc: str = ""

    def to_wire(self, *, wake_granted: bool = False) -> dict[str, Any]:
        return {
            "schema_version": EVENT_SCHEMA_VERSION,
            "event_id": self.event_id,
            "event_type": self.event_type,
            "idempotency_key": self.idempotency_key,
            "visibility": self.visibility.to_wire(),
            "payload": self.payload,
            "content_digest_sha256": self.content_digest_sha256,
            "wake": self.wake,
            "wake_granted": wake_granted,
            "wake_reason": self.wake_reason,
            "emitted_at_utc": self.emitted_at_utc,
        }


@dataclass(slots=True)
class LocalEventSubscription:
    subscriber_id: str
    profile: WorkspaceProfile
    subscriber_kind: SubscriberKind
    event_types: frozenset[str]
    allow_wake: bool = False
    target_roles: tuple[str, ...] = ()
    max_queue_depth: int = 64
    queue: deque[tuple[LocalPluginEvent, bool]] = field(default_factory=deque)
    seen_keys: deque[str] = field(default_factory=deque)
    seen_set: set[str] = field(default_factory=set)
    dropped_count: int = 0

    def check_owner(self, profile: WorkspaceProfile) -> None:
        if (profile.workspace_id, profile.profile_id) != (self.profile.workspace_id, self.profile.profile_id):
            raise WorkspaceMcpError("subscription_owner_mismatch", "subscription belongs to another profile")

    def permits_wake(self, profile: WorkspaceProfile) -> bool:
        return (
            self.subscriber_kind is SubscriberKind.AGENT_TRIGGER
            and self.allow_wake
            and "agent_message" in profile.approved_capabilities
            and profile.allowed_roles.issuperset(self.target_roles)
        )


class LocalEventRouter:
    """Bounded anti-wake event router with per-profile visibility filtering BEFORE queueing."""

    def __init__(self, *, source: str = "synth-code-local") -> None:
        self.source = source
        self._lock = threading.Lock()
        self._seq = 0
        self._subs: dict[str, LocalEventSubscription] = {}
        self._advertised: tuple[str, ...] = (
            "experiment.completed",
            "experiment.diverged",
            "proof.verified",
            "proof.failed",
            "budget.threshold_reached",
            "agent.requested_review",
            "research.object.revised",
        )

    def advertised_events(self) -> list[dict[str, Any]]:
        return [{"name": name, "delivery_modes": ["poll", "stream"], "wake_default": False} for name in self._advertised]

    def subscribe(
        self,
        *,
        subscriber_id: str,
        profile: WorkspaceProfile,
        subscriber_kind: SubscriberKind,
        event_types: Sequence[str] = (),
        allow_wake: bool = False,
        target_roles: Sequence[str] = (),
        max_queue_depth: int = 64,
    ) -> LocalEventSubscription:
        with self._lock:
            if not subscriber_id.strip():
                raise WorkspaceMcpError("invalid_subscription", "subscriber_id must be non-empty")
            if subscriber_id in self._subs:
                self._subs[subscriber_id].check_owner(profile)
            if profile.revoked or "event_subscribe" not in profile.approved_capabilities:
                raise WorkspaceMcpError("subscription_denied", "active event subscription capability required")
            if subscriber_kind in _PASSIVE_SUBSCRIBER_KINDS and (allow_wake or target_roles):
                raise WorkspaceMcpError(
                    "anti_wake_violation",
                    f"passive subscriber kind {subscriber_kind.value!r} can never set allow_wake=True or target_roles",
                )
            if allow_wake and "agent_message" not in profile.approved_capabilities:
                raise WorkspaceMcpError(
                    "anti_wake_violation",
                    f"profile {profile.profile_id!r} requires 'agent_message' capability for allow_wake=True",
                )
            if not (1 <= max_queue_depth <= _MAX_QUEUE_DEPTH):
                raise WorkspaceMcpError("invalid_subscription", f"max_queue_depth must be 1..{_MAX_QUEUE_DEPTH}")
            sub = LocalEventSubscription(
                subscriber_id=subscriber_id,
                profile=profile,
                subscriber_kind=subscriber_kind,
                event_types=frozenset(event_types),
                allow_wake=allow_wake,
                target_roles=tuple(target_roles),
                max_queue_depth=max_queue_depth,
            )
            self._subs[subscriber_id] = sub
            return sub

    def update_profile(self, subscriber_id: str, profile: WorkspaceProfile) -> None:
        with self._lock:
            if subscriber_id in self._subs:
                self._subs[subscriber_id].check_owner(profile)
                self._subs[subscriber_id].profile = profile

    def emit(
        self,
        *,
        event_type: str,
        idempotency_key: str,
        visibility: VisibilityPolicy,
        payload: Mapping[str, Any],
        wake: bool = False,
        wake_reason: str | None = None,
    ) -> tuple[LocalPluginEvent, dict[str, str]]:
        with self._lock:
            if wake and (not isinstance(wake_reason, str) or not wake_reason.strip()):
                raise WorkspaceMcpError("anti_wake_violation", "wake=True requires a non-empty wake_reason")
            if not idempotency_key or len(idempotency_key) > 160:
                raise WorkspaceMcpError("invalid_event", "idempotency_key must be 1..160 chars")
            self._seq += 1
            payload_dict = dict(payload)
            event = LocalPluginEvent(
                event_id=f"{self.source}/{self._seq}",
                event_type=event_type,
                idempotency_key=idempotency_key,
                visibility=visibility,
                payload=payload_dict,
                content_digest_sha256=canonical_sha256_hex(payload_dict),
                wake=wake,
                wake_reason=wake_reason.strip() if wake_reason else None,
                emitted_at_utc=_utc_now(),
            )
            deliveries: dict[str, str] = {}
            for sub_id in sorted(self._subs):
                sub = self._subs[sub_id]
                if sub.event_types and event_type not in sub.event_types:
                    continue
                # Per-profile visibility grant filter runs BEFORE queueing / projection!
                if not sub.profile.permits(visibility, require_capability="event_subscribe"):
                    deliveries[sub_id] = "filtered_denied"
                    continue
                if idempotency_key in sub.seen_set:
                    deliveries[sub_id] = "deduplicated"
                    continue
                if len(sub.queue) >= sub.max_queue_depth:
                    sub.dropped_count += 1
                    deliveries[sub_id] = "queue_full"
                    continue
                wake_granted = wake and sub.permits_wake(sub.profile)
                sub.queue.append((event, wake_granted))
                sub.seen_keys.append(idempotency_key)
                sub.seen_set.add(idempotency_key)
                while len(sub.seen_keys) > _MAX_DEDUPE_KEYS:
                    sub.seen_set.discard(sub.seen_keys.popleft())
                deliveries[sub_id] = "delivered_wake" if wake_granted else "delivered"
            return event, deliveries

    def poll(self, subscriber_id: str, *, profile: WorkspaceProfile, max_events: int = 50) -> dict[str, Any]:
        with self._lock:
            sub = self._subs.get(subscriber_id)
            if sub is None:
                raise WorkspaceMcpError("unknown_subscription", f"no subscription {subscriber_id!r}")
            sub.check_owner(profile)
            if sub.profile.revoked or profile.revoked:
                raise WorkspaceMcpError("subscription_revoked", f"profile {sub.profile.profile_id!r} is revoked")
            profiles = (profile, sub.profile)
            if any("event_subscribe" not in p.approved_capabilities for p in profiles):
                raise WorkspaceMcpError("subscription_denied", "event subscription capability required")
            limit = max(1, min(max_events, _MAX_QUEUE_DEPTH))
            drained: list[dict[str, Any]] = []
            while sub.queue and len(drained) < limit:
                event, wake = sub.queue.popleft()
                if all(p.permits(event.visibility, require_capability="event_subscribe") for p in profiles):
                    drained.append(event.to_wire(wake_granted=wake and all(map(sub.permits_wake, profiles))))
                else:
                    sub.dropped_count += 1
            return {
                "ok": True,
                "subscriber_id": subscriber_id,
                "events": drained,
                "remaining": len(sub.queue),
                "dropped_count": sub.dropped_count,
            }


class WorkspaceMcpStore:
    """Authoritative local workspace store projected onto `serve-mcp`."""

    def __init__(
        self,
        workspace: Path,
        *,
        workspace_id: str | None = None,
        skill_lister: Callable[[], Sequence[str]] | None = None,
        skill_reader: Callable[[str], str] | None = None,
        server_name: str = "synth-code-local",
        server_version: str = HOST_RELEASE,
        endpoint_url: str = "http://127.0.0.1:4170/mcp",
    ) -> None:
        self.workspace = Path(workspace).expanduser().resolve()
        self.workspace_id = workspace_id or f"ws:{self.workspace.name}"
        self._skill_lister = skill_lister or _default_skill_lister
        self._skill_reader = skill_reader or builtin_skills.guide
        self.server_name = server_name
        self.server_version = server_version
        self.endpoint_url = endpoint_url
        self._lock = threading.Lock()
        self._objects: dict[str, list[ResearchObjectEnvelope]] = {}
        self._blocks: dict[str, NotebookBlockProjection] = {}
        self._proofs: dict[str, ProofReceiptProjection] = {}
        self.events = LocalEventRouter(source=f"{server_name}:{self.workspace.name}")

    def put_object(self, obj: ResearchObjectEnvelope) -> ResearchObjectEnvelope:
        with self._lock:
            history = self._objects.get(obj.object_id, [])
            if history:
                prior = history[-1]
                if obj.revision != prior.revision + 1 or obj.parent_revision_digest != prior.content_digest_sha256:
                    raise WorkspaceMcpError("invalid_revision", f"revision chain broken for {obj.object_id}")
            elif obj.revision != 1:
                raise WorkspaceMcpError("invalid_revision", f"initial revision for {obj.object_id} must be 1")
            self._objects[obj.object_id] = [*history, obj]
            self.events.emit(
                event_type="research.object.revised",
                idempotency_key=f"{obj.object_id}:rev:{obj.revision}",
                visibility=obj.visibility,
                payload={
                    "object_id": obj.object_id,
                    "kind": obj.kind.value,
                    "revision": obj.revision,
                    "content_digest_sha256": obj.content_digest_sha256,
                },
                wake=False,
            )
            return obj

    def get_object(
        self, entity_ref: SynthEntityRef, profile: WorkspaceProfile, *, revision: int | None = None
    ) -> ResearchObjectEnvelope:
        if revision is not None and entity_ref.revision is not None and revision != entity_ref.revision:
            raise WorkspaceMcpError("revision_mismatch", "requested revision conflicts with pinned reference")
        revision = entity_ref.revision if revision is None else revision
        with self._lock:
            history = self._objects.get(entity_ref.entity_id)
        if not history:
            raise WorkspaceMcpError("object_not_found", f"unknown research object {entity_ref.entity_id!r}")
        target = history[-1] if revision is None else next((o for o in history if o.revision == revision), None)
        if target is None:
            raise WorkspaceMcpError("revision_not_found", f"revision {revision} not found for {entity_ref.entity_id!r}")
        if target.kind.value != entity_ref.kind:
            raise WorkspaceMcpError("kind_mismatch", f"expected kind {entity_ref.kind!r}, got {target.kind.value!r}")
        if entity_ref.content_digest_sha256 is not None and target.content_digest_sha256 != entity_ref.content_digest_sha256:
            raise WorkspaceMcpError("digest_mismatch", "pinned content_digest_sha256 does not match stored object")
        if not profile.permits(target.visibility):
            raise WorkspaceMcpError(
                "visibility_denied",
                f"profile {profile.profile_id!r} may not read {target.object_id} ({target.visibility.visibility.value})",
            )
        return target

    def list_objects(
        self, profile: WorkspaceProfile, *, kind: ResearchObjectKind | None = None
    ) -> list[dict[str, Any]]:
        with self._lock:
            out: list[dict[str, Any]] = []
            for obj_id in sorted(self._objects):
                latest = self._objects[obj_id][-1]
                if kind is not None and latest.kind is not kind:
                    continue
                if profile.permits(latest.visibility):
                    out.append(latest.to_wire())
            return out

    def put_notebook_block(self, block: NotebookBlockProjection) -> NotebookBlockProjection:
        with self._lock:
            self._blocks[block.block_id] = block
            return block

    def list_notebook_blocks(self, profile: WorkspaceProfile) -> list[dict[str, Any]]:
        with self._lock:
            return [
                self._blocks[bid].to_wire()
                for bid in sorted(self._blocks)
                if profile.permits(self._blocks[bid].visibility)
            ]

    def put_proof_receipt(self, receipt: ProofReceiptProjection) -> ProofReceiptProjection:
        with self._lock:
            self._proofs[receipt.proof_ref.entity_id] = receipt
            return receipt

    def list_proof_receipts(self, profile: WorkspaceProfile) -> list[dict[str, Any]]:
        with self._lock:
            return [
                self._proofs[pid].to_wire()
                for pid in sorted(self._proofs)
                if profile.permits(self._proofs[pid].visibility)
            ]

    def list_skills(self) -> dict[str, Any]:
        names = sorted(name for name in self._skill_lister() if _SKILL_NAME_RE.fullmatch(name))
        items: list[dict[str, Any]] = []
        for name in names[: LIMITS.client_event_page_rows]:
            try:
                content = self._skill_reader(name)
            except Exception:  # noqa: BLE001
                logging.getLogger(__name__).debug("Skipping unavailable workspace skill")
                continue
            digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
            items.append(
                {
                    "name": name,
                    "bytes": len(content.encode("utf-8")),
                    "sha256": digest,
                    "manifest": [{"path": f"{name}/SKILL.md", "sha256": digest}],
                }
            )
        return {"ok": True, "skills": items, "count": len(items), "truncated": len(names) > len(items)}

    def get_skill(self, name: str) -> dict[str, Any]:
        if not isinstance(name, str) or not _SKILL_NAME_RE.fullmatch(name):
            raise WorkspaceMcpError("invalid_skill_name", f"invalid skill name {name!r}")
        if name not in set(self._skill_lister()):
            raise WorkspaceMcpError("unknown_skill", f"skill {name!r} is not available")
        try:
            content = self._skill_reader(name)
        except Exception as exc:
            raise WorkspaceMcpError("skill_unavailable", f"could not read skill {name!r}: {exc}") from exc
        encoded = content.encode("utf-8")
        digest = hashlib.sha256(encoded).hexdigest()
        truncated = len(encoded) > LIMITS.mcp_result_bytes_max
        body = encoded[: LIMITS.mcp_result_bytes_max].decode("utf-8", errors="ignore") if truncated else content
        return {
            "ok": True,
            "name": name,
            "content": body,
            "sha256": digest,
            "truncated": truncated,
            "manifest": [{"path": f"{name}/SKILL.md", "sha256": digest, "bytes": len(encoded)}],
        }

    def skills_list(self) -> dict[str, Any]:
        """Alias for `list_skills` matching the MCP `skills_list` tool name."""
        return self.list_skills()

    def skills_get(self, name: str) -> dict[str, Any]:
        """Alias for `get_skill` matching the MCP `skills_get` tool name."""
        return self.get_skill(name)


def build_local_server_card(
    store: WorkspaceMcpStore, *, tools: Sequence[Mapping[str, Any]] = (), endpoint_url: str | None = None,
    protocol_version: str = MCP_PROTOCOL_VERSION_20260728,
) -> dict[str, Any]:
    """Build the SEP-2127 `/.well-known/mcp/server-card.json` payload for local `serve-mcp`."""
    endpoint = store.endpoint_url if endpoint_url is None else endpoint_url
    sorted_tools = sorted((dict(t) for t in tools), key=lambda item: str(item.get("name", "")))
    tools_digest = "sha256:" + canonical_sha256_hex(
        {"identity": endpoint, "instructions": "Synth Code local workspace MCP", "tools": sorted_tools}
    )
    return {
        "schema_version": "mcp.server-card.v1",
        **workspace_metadata(store.server_name, store.server_version, protocol_version),
        "endpoints": {"mcp": endpoint},
        "cacheControl": "public, max-age=60",
        "auth": {"methods": ["none"], "cimdSupported": False},
        "surfaces": {"app_uris": [WORKSPACE_FLOW_APP_URI]},
        "toolsDigest": tools_digest,
    }


def _sort_registered_tools(server: Any) -> None:
    """Keep FastMCP's tool registry strictly lexicographically sorted by name."""
    tool_manager = getattr(server, "_tool_manager", None)
    tools = getattr(tool_manager, "_tools", None)
    if isinstance(tools, dict) and len(tools) > 1:
        tool_manager._tools = dict(sorted(tools.items(), key=lambda item: item[0]))


def register_workspace_mcp(
    server: FastMCP,
    store: WorkspaceMcpStore,
    *,
    default_profile: WorkspaceProfile,
    v009_surface: Any = None,
    profile_resolver: Callable[[str | None], WorkspaceProfile] | None = None,
    require_active: Callable[[], None] | None = None,
    read_only: bool = False,
    protocol_version: str = MCP_PROTOCOL_VERSION_20260728,
) -> None:
    """Register local Research Objects, notebook blocks, proof receipts, skills, discover, Server Card, and events/*."""

    def _guard(profile_id: str | None = None) -> WorkspaceProfile:
        if require_active is not None:
            require_active()
        profile = profile_resolver(profile_id) if profile_resolver is not None else default_profile
        if profile_id is not None and profile_id != profile.profile_id:
            raise WorkspaceMcpError("unknown_profile", "profile is not authorized on this server")
        if profile.revoked or profile.workspace_id != store.workspace_id:
            raise WorkspaceMcpError("visibility_denied", "active workspace profile required")
        return profile

    tools = _default_workspace_tools()


    def _card() -> dict[str, Any]:
        return build_local_server_card(store, tools=tools, protocol_version=protocol_version)

    @server.resource(f"synth://{SERVER_CARD_WELL_KNOWN_PATH.lstrip('/')}")
    def server_card_resource() -> str:
        _guard(None)
        return json.dumps(_card(), sort_keys=True)

    @server.tool(name="chq_propose_preview", structured_output=True, annotations=_READ_ONLY_ANNOTATIONS)
    def chq_propose_preview(
        contribution_id: str | None = None,
        title: str = "Workspace CHQ Contribution Preview",
        summary: str = "Dry-run redacted contribution preview for public_chq promotion.",
        license_spdx: str = "CC-BY-4.0",
        items: list[dict[str, Any]] | None = None,
        attribution: list[dict[str, Any]] | None = None,
        request_state: str | None = None,
        profile_id: str | None = None,
    ) -> dict[str, Any]:
        """Build a dry-run redacted CHQ contribution preview and stateless MRTR input_required challenge."""
        from .chq_bridge import ChautauquaBridgeError, build_promotion_mrtr_payload, propose_contribution

        try:
            profile = _guard(profile_id)
            cid = contribution_id or deterministic_ulid("cnt", {"workspace_id": store.workspace_id, "title": title})
            if items is None:
                items = [
                    {
                        "id": obj["object_id"],
                        "kind": obj["kind"],
                        "visibility": obj["visibility"]["visibility"],
                        "state": obj["state"],
                        "title": str(obj.get("payload", {}).get("title") or obj["object_id"]),
                    }
                    for obj in store.list_objects(profile)
                ]
            raw_attr = attribution if attribution is not None else [{"author": profile.profile_id, "role": "researcher"}]
            preview = propose_contribution(
                contribution_id=cid,
                title=title,
                summary=summary,
                license_spdx=license_spdx,
                items=items,
                attribution=raw_attr,
            )
            if not request_state:
                identity = {"ws": store.workspace_id, "cid": cid, "digest": preview.preview_digest_sha256}
                request_state = f"chq_promote_{canonical_sha256_hex(identity)[:_CHQ_REQUEST_STATE_HEX]}"
            return {"ok": True, "preview": preview.to_wire(), **build_promotion_mrtr_payload(preview, request_state=request_state)}
        except (WorkspaceMcpError, ChautauquaBridgeError) as err:
            raise ValueError(json.dumps(err.to_wire())) from err

    @server.tool(name="events_list", structured_output=True, annotations=_READ_ONLY_ANNOTATIONS)
    def events_list() -> dict[str, Any]:
        """List advertised SEP-3415 local event types (`wake=false` default)."""
        _guard(None)
        return {"ok": True, "events": store.events.advertised_events(), "wake_default": False}

    @server.tool(name="events_poll", structured_output=True, annotations=_READ_ONLY_ANNOTATIONS)
    def events_poll(
        subscriber_id: str, max_events: int = 50, profile_id: str | None = None
    ) -> dict[str, Any]:
        """Poll queued local events for a profile-authorized subscription."""
        try:
            profile = _guard(profile_id)
            if read_only:
                profile = replace(profile, approved_capabilities=profile.approved_capabilities - {"agent_message"})
            return store.events.poll(subscriber_id, profile=profile, max_events=max_events)
        except WorkspaceMcpError as err:
            raise ValueError(json.dumps(err.to_wire())) from err

    @server.tool(name="events_subscribe", structured_output=True, annotations=_READ_ONLY_ANNOTATIONS)
    def events_subscribe(
        subscriber_id: str, subscriber_kind: str = "view", event_types: list[str] | None = None,
        allow_wake: bool = False, target_roles: list[str] | None = None, profile_id: str | None = None,
    ) -> dict[str, Any]:
        """Subscribe to local events with anti-wake and per-profile visibility filtering."""
        try:
            profile = _guard(profile_id)
            if read_only and (allow_wake or target_roles):
                raise WorkspaceMcpError("anti_wake_violation", "read-only subscriptions must remain passive")
            sub = store.events.subscribe(
                subscriber_id=subscriber_id, profile=profile, subscriber_kind=SubscriberKind(subscriber_kind),
                event_types=event_types or (),
                allow_wake=allow_wake,
                target_roles=target_roles or (),
            )
        except (WorkspaceMcpError, ValueError) as err:
            payload = (
                err.to_wire()
                if isinstance(err, WorkspaceMcpError)
                else WorkspaceMcpError("invalid_subscription", str(err)).to_wire()
            )
            raise ValueError(json.dumps(payload)) from err
        return {
            "ok": True,
            "subscriber_id": sub.subscriber_id,
            "subscriber_kind": sub.subscriber_kind.value,
            "allow_wake": sub.allow_wake,
            "profile_id": sub.profile.profile_id,
        }

    @server.tool(name="notebook_blocks_list", structured_output=True, annotations=_READ_ONLY_ANNOTATIONS)
    def notebook_blocks_list(profile_id: str | None = None) -> dict[str, Any]:
        """List local notebook block projections visible to the caller profile."""
        blocks = store.list_notebook_blocks(_guard(profile_id))
        return {"ok": True, "blocks": blocks, "count": len(blocks)}

    @server.tool(name="proof_receipts_list", structured_output=True, annotations=_READ_ONLY_ANNOTATIONS)
    def proof_receipts_list(profile_id: str | None = None) -> dict[str, Any]:
        """List local proof receipts visible to the caller profile."""
        receipts = store.list_proof_receipts(_guard(profile_id))
        return {"ok": True, "receipts": receipts, "count": len(receipts)}

    @server.tool(name="research_object_get", structured_output=True, annotations=_READ_ONLY_ANNOTATIONS)
    def research_object_get(
        entity_id: str,
        kind: str,
        revision: int | None = None,
        content_digest_sha256: str | None = None,
        profile_id: str | None = None,
    ) -> dict[str, Any]:
        """Fetch one local `synth.research.object.v1` object using a strict `SynthEntityRef`."""
        try:
            profile = _guard(profile_id)
            ref = SynthEntityRef(
                entity_id=entity_id, kind=kind, revision=revision, content_digest_sha256=content_digest_sha256
            )
            obj = store.get_object(ref, profile, revision=revision)
        except WorkspaceMcpError as err:
            raise ValueError(json.dumps(err.to_wire())) from err
        return {"ok": True, "object": obj.to_wire()}

    @server.tool(name="research_objects_list", structured_output=True, annotations=_READ_ONLY_ANNOTATIONS)
    def research_objects_list(kind: str | None = None, profile_id: str | None = None) -> dict[str, Any]:
        """List local `synth.research.object.v1` Research Objects filtered by caller visibility."""
        profile = _guard(profile_id)
        parsed_kind = None
        if kind is not None:
            try:
                parsed_kind = ResearchObjectKind(kind)
            except ValueError as exc:
                raise ValueError(json.dumps(WorkspaceMcpError("invalid_kind", f"unknown kind {kind!r}").to_wire())) from exc
        items = store.list_objects(profile, kind=parsed_kind)
        return {"ok": True, "schema_version": RESEARCH_OBJECT_SCHEMA_VERSION, "objects": items, "count": len(items)}

    @server.tool(name="server_card", structured_output=True, annotations=_READ_ONLY_ANNOTATIONS)
    def server_card() -> dict[str, Any]:
        """Return the local SEP-2127 Server Card (`/.well-known/mcp/server-card.json`)."""
        _guard(None)
        return _card()

    @server.tool(name="server_discover", structured_output=True, annotations=_READ_ONLY_ANNOTATIONS)
    def server_discover(public_only: bool = False) -> dict[str, Any]:
        """Return `server/discover` metadata with deterministic tool ordering."""
        _guard(None)
        return {
            **workspace_metadata(store.server_name, store.server_version, protocol_version),
            "readOnly": read_only,
            "instructions": "Synth Code local workspace MCP",
            "cacheControl": CACHE_SCOPE_PUBLIC if public_only else "private, no-store",
            "apps": default_workspace_apps(),
            "tools": tools,
        }

    @server.tool(name="skills_get", structured_output=True, annotations=_READ_ONLY_ANNOTATIONS)
    def skills_get(name: str) -> dict[str, Any]:
        """Read one offline Synth skill with SHA-256 integrity manifest."""
        try:
            _guard(None)
            return store.get_skill(name)
        except WorkspaceMcpError as err:
            raise ValueError(json.dumps(err.to_wire())) from err

    @server.tool(name="skills_list", structured_output=True, annotations=_READ_ONLY_ANNOTATIONS)
    def skills_list() -> dict[str, Any]:
        """List offline Synth skills with SHA-256 integrity digests."""
        _guard(None)
        return store.list_skills()

    @server.tool(name="workspace_flow_export", structured_output=True, annotations=_READ_ONLY_ANNOTATIONS)
    def workspace_flow_export(
        visibility: str = VisibilityScope.WORKSPACE.value,
        flow_id: str | None = None,
        profile_id: str | None = None,
    ) -> dict[str, Any]:
        """Export a visibility-projected ADR-002 synth.flow.v1 FlowEnvelope for this workspace."""
        try:
            profile = _guard(profile_id)
            return export_workspace_flow_envelope(
                store, visibility=visibility, flow_id=flow_id, profile=profile
            )
        except WorkspaceMcpError as err:
            raise ValueError(json.dumps(err.to_wire())) from err

    _sort_registered_tools(server)


def register_bound_workspace_mcp(
    server: Any, *, workspace: Path, run_id: str,
    workspace_store: WorkspaceMcpStore | None = None, v009_surface: Any = None,
    workspace_profile: WorkspaceProfile | None = None,
    require_active: Callable[[], object] | None = None,
    read_only: bool = False,
    protocol_version: str = MCP_PROTOCOL_VERSION_20260728,
) -> None:
    """Attach default-scoped local workspace MCP tools to a bound side-agent server."""
    store = workspace_store or WorkspaceMcpStore(workspace)
    profile = workspace_profile or WorkspaceProfile(
        profile_id=f"run:{run_id}", workspace_id=store.workspace_id,
        allowed_visibilities=frozenset({VisibilityScope.WORKSPACE, VisibilityScope.TEAM_SHARED, VisibilityScope.PUBLIC_CHQ}),
        approved_capabilities=frozenset({"event_subscribe", "ui_slots", "workspace_read"}),
    )
    register_workspace_mcp(
        server, store, default_profile=profile, v009_surface=v009_surface, require_active=require_active,
        read_only=read_only, protocol_version=protocol_version,
    )


def serve_standalone_workspace_mcp(
    workspace: Path, *, workspace_store: WorkspaceMcpStore | None = None,
    workspace_profile: WorkspaceProfile | None = None,
    protocol_version: str = MCP_PROTOCOL_VERSION_20260728, read_only: bool = False,
    http: bool = False, port: int | None = None, v009_surface: Any = None,
) -> None:
    """Keep the transport and authorization local to this workspace registration."""
    from .mcp_cli_support import resolve_serve_mcp_http_options
    http, port = resolve_serve_mcp_http_options(http=http, port=port)
    store = workspace_store or WorkspaceMcpStore(workspace)
    if store.workspace != workspace.resolve():
        raise WorkspaceMcpError("workspace_mismatch", "store belongs to another workspace")
    surface = None
    if http:
        raise WorkspaceMcpError("http_unavailable", "HTTP workspace serving is unavailable")
    server = FastMCP("synth-code-local")
    register_bound_workspace_mcp(
        server, workspace=workspace, run_id="workspace", workspace_store=store, v009_surface=surface,
        workspace_profile=workspace_profile, protocol_version=protocol_version, read_only=read_only,
    )
    server.run(transport="stdio")
