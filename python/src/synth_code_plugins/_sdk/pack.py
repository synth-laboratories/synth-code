"""Trusted bundled pack declarations and the authenticated source publisher."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from hashlib import sha256
from importlib.resources import files
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from collections.abc import Iterable

    from synth_code.views import RenderContext, StyledLine

from .contracts import (
    ApprovalTier,
    Health,
    JsonObject,
    Lifecycle,
    Manifest,
    Pin,
    ToolReceipt,
)
from .job_binding import JobAnchor, install
from .lifecycle import Action, PluginLifecycle
from .manifest import load_manifest
from .records import record, text
from .schemas import SchemaCatalog
from .surfaces import display_line

Adapter = Callable[[str, JsonObject, JsonObject, str | None], object]
ResponsiveAdapter = Callable[
    [str, JsonObject, JsonObject, "RenderContext"], "Iterable[StyledLine]"
]


class Gateway(Protocol):
    def send(self, op: str, **fields: object) -> object: ...


@dataclass(frozen=True, slots=True)
class Pack:
    manifest: Manifest
    schemas: Mapping[str, JsonObject]
    present: Adapter
    skill: str
    default_tiling: str
    follow: Callable[[SourcePublisher, str | None], None]
    launch_receipts: bool
    responsive: ResponsiveAdapter | None = None
    source_wire_schemas: Mapping[str, JsonObject] = field(default_factory=dict)

    def manage(self, gateway: Gateway, operation: str, source: str) -> ToolReceipt:
        if operation != "status":
            raise ValueError(f"Unknown {self.manifest.id} tool action")
        reply = gateway.send("source.snapshot", source=source)
        if (
            not isinstance(reply, dict)
            or reply.get("registration", {}).get("plugin") != self.manifest.id
        ):
            raise ValueError(f"Source {source} is outside {self.manifest.id}")
        live = reply["live"]
        fact_entry = reply.get("facts", {}).get("state", {})
        fact_seq = fact_entry.get("seq")
        fact = fact_entry.get("fact", {}).get("payload", {})
        frame = live.get("streams", {}).get("status", {}).get("payload", {})
        frame_seq = frame.get("observed_fact_seq") if isinstance(frame, dict) else None
        merged = (
            frame | fact
            if fact and type(fact_seq) is int and type(frame_seq) is int and frame_seq < fact_seq
            else fact | frame
        )
        result = {"source": source, "state": live["health"], "data": merged}
        tool = self.manifest.tool
        assert tool is not None
        status = next(verb for verb in tool.verbs if verb.id == "status")
        schemas = SchemaCatalog(self.manifest.id, self.schemas)
        binding = reply["registration"]
        source_spec = next(
            (
                spec
                for spec in self.manifest.sources
                if (spec.dialect, spec.dialect_version, spec.schema_ref)
                == (
                    binding.get("dialect"),
                    binding.get("dialect_version"),
                    binding.get("schema_ref"),
                )
            ),
            None,
        )
        if source_spec is None:
            raise ValueError("Plugin status receipt has an unsupported source dialect")
        payload_max = 2 * source_spec.bounds.max_payload_bytes
        schemas.encode(source_spec.schema_ref, source, result["data"], payload_max)
        schemas.encode(status.output_schema_ref, source, result, payload_max + 512)
        return ToolReceipt(result)

    def context(self, health: Health, payload: JsonObject | None) -> str:
        state = payload.get("status") if payload is not None else None
        suffix = f" · {state}" if isinstance(state, str) else ""
        return display_line(f"{self.manifest.id} · {health.value}{suffix}"[:512])


def load_pack(
    package: str,
    schemas: Mapping[str, JsonObject],
    present: Adapter,
    follow: Callable[[SourcePublisher, str | None], None],
    *,
    tiling: str = "balanced",
    launch_receipts: bool = False,
    responsive: ResponsiveAdapter | None = None,
    source_wire_schemas: Mapping[str, JsonObject] | None = None,
) -> Pack:
    root = files(package)
    manifest = load_manifest(root.joinpath("plugin.toml").read_text(encoding="utf-8"))
    schemas = dict(schemas)
    if manifest.tool is not None:
        for verb in manifest.tool.verbs:
            schemas.setdefault(verb.input_schema_ref, record())
            schemas.setdefault(
                verb.output_schema_ref,
                record(
                    ("source", "state", "data"),
                    source=text(128),
                    state=text(32),
                    data={"type": "object"},
                ),
            )
    catalog = SchemaCatalog(manifest.id, schemas)
    wire_schemas = dict(source_wire_schemas or {})
    if not wire_schemas.keys() <= {source.schema_ref for source in manifest.sources}:
        raise ValueError("Wire schema override must reference a declared source schema")
    for source in manifest.sources:
        catalog.require(source.schema_ref, source.id)
    for cursor in manifest.cursors:
        catalog.require(cursor.schema_ref, cursor.id)
    return Pack(
        manifest,
        schemas,
        present,
        root.joinpath("SKILL.md").read_text(encoding="utf-8"),
        tiling,
        follow,
        launch_receipts,
        responsive,
        wire_schemas,
    )


def job_receipt(pack: Pack, source_id: str, job_id: str) -> ToolReceipt:
    """Convert a backend-issued job id into a stable view pin."""
    pill = next(
        view.id for view in pack.manifest.views if view.density.value == "compact"
    )
    return ToolReceipt({"job_id": job_id}, Pin(source_id, pill))


class SourcePublisher:
    """Publish a plugin-owned push feed. The gateway checks authentication and schemas."""

    def __init__(
        self,
        gateway: Gateway,
        pack: Pack,
        source: str,
        *,
        identity: str | None = None,
        anchor: JobAnchor | None = None,
        require_enabled: Callable[[], None] | None = None,
    ) -> None:
        self.require_enabled = require_enabled
        self.gateway = gateway
        self.pack = pack
        self.spec = next(spec for spec in pack.manifest.sources if spec.id == source)
        self.identity = identity or source
        self.catalog = SchemaCatalog(pack.manifest.id, pack.schemas)
        self.registration = None
        self.generation: int | None = None
        self.anchor = anchor
        self.bound_job: str | None = None
        self.job_key: str | None = None
        self.latest_revision: int | None = None
        self.last_health: Health | None = None
        self._lifecycle = PluginLifecycle()
        self._lifecycle.advance(Action.VALIDATE)

    @property
    def lifecycle(self) -> Lifecycle:
        return self._lifecycle.phase

    @property
    def binding(self) -> JsonObject:
        return {
            "source": self.identity,
            "dialect": self.spec.dialect,
            "dialect_version": self.spec.dialect_version,
        }

    def register(self) -> int:
        if self._lifecycle.permits(Action.MOUNT):
            self._lifecycle.advance(Action.MOUNT)
        schema_ref = self.spec.schema_ref
        # The gateway accepts a closed subset of JSON Schema. Publishers and
        # consumers still validate the pack's stricter application schema.
        schema = self.pack.source_wire_schemas.get(
            schema_ref, self.pack.schemas[schema_ref]
        )
        # Registering starts a new incarnation and the gateway drops the previous one's
        # live revision, so read it first: the coalesced stream keeps advancing.
        self._prior_revision()
        streams = {"status": {"mode": "latest_value", "schema": schema}}
        bounds = {"max_payload_bytes": self.spec.bounds.max_payload_bytes}
        if self.spec.bounds.max_tail_bytes is not None:
            bounds["max_tail_bytes"] = self.spec.bounds.max_tail_bytes
            streams["logs"] = {
                "mode": "offset_append",
                "schema": {"type": "string", "maxLength": 4096},
            }
        status_tool = {}
        tool = self.pack.manifest.tool
        if tool is not None and any(
            verb.id == "status" and verb.approval is ApprovalTier.READ
            for verb in tool.verbs
        ):
            status_tool = {
                "status_tool": {
                    "name": tool.name,
                    "operation": "status",
                    "approval": "read",
                }
            }
        if self.require_enabled:
            self.require_enabled()
        reply = self.gateway.send(
            "source.register",
            **self.binding,
            **status_tool,
            plugin=self.pack.manifest.id,
            schema_ref=self.spec.schema_ref,
            transport="push",
            bounds=bounds,
            views=[
                view.id
                for view in self.pack.manifest.views
                if any(
                    panel.id == view.panel and self.spec.id in panel.sources
                    for panel in self.pack.manifest.panels
                )
            ],
            facts={"state": schema},
            streams=streams,
        )
        if not isinstance(reply, dict) or type(reply.get("seq")) is not int:
            raise ValueError(f"Invalid registration receipt for {self.identity}")
        self.registration = reply["seq"]
        generation = reply.get("generation")
        if generation is not None:
            if type(generation) is not int or generation < 1:
                raise ValueError(f"Invalid registration generation for {self.identity}")
            self.generation = generation
        if self._lifecycle.permits(Action.ACTIVATE):
            self._lifecycle.advance(Action.ACTIVATE)
        return self.registration

    @property
    def _generation_field(self) -> JsonObject:
        return {} if self.generation is None else {"generation": self.generation}

    def unmount(self) -> None:
        self._lifecycle.advance(Action.UNMOUNT)
        self.registration = None
        self.generation = None

    def _required_registration(self) -> int:
        if self.registration is None or not self._lifecycle.serving:
            raise ValueError(f"Source {self.identity} requires active registration")
        return self.registration

    def bind_job(self, job_id: str, identity: JsonObject) -> ToolReceipt:
        """Record launch custody before pinning, so replay cannot undo an owner's unpin."""
        if not isinstance(job_id, str) or not 0 < len(job_id) <= 128:
            raise ValueError("Verified job identity is required")
        if self.bound_job is not None and job_id != self.bound_job:
            raise ValueError("Source is already bound to a different backend job")
        if self.bound_job == job_id:
            return ToolReceipt({"job_id": job_id})
        key = f"job-{sha256(job_id.encode()).hexdigest()[:32]}"
        snapshot = self._snapshot()
        state = snapshot.get("facts", {}).get("state", {}).get("fact")
        self.job_key = key
        if state is not None:
            previous = state.get("id", "")
            if previous.startswith("job-") and not previous.startswith(key + "-"):
                raise ValueError("Source is already bound to a different backend job")
            if not previous.startswith("job-") and any(
                state.get("payload", {}).get(field) != value
                for field, value in identity.items()
            ):
                raise ValueError("Legacy source receipt disagrees with the backend job")
            if not previous.startswith("job-"):
                self.fact(f"{key}-identity", identity)
            self.bound_job = job_id
            return ToolReceipt({"job_id": job_id})
        self.fact(f"{key}-identity", identity)
        self.bound_job = job_id
        if self.anchor is None:
            return ToolReceipt({"job_id": job_id})
        receipt = job_receipt(self.pack, self.identity, job_id)
        assert receipt.pin is not None
        install(self.gateway, self.anchor, receipt.pin)
        return receipt

    def _snapshot(self) -> dict:
        snapshot = self.gateway.send("source.snapshot", source=self.identity)
        if not isinstance(snapshot, dict):
            raise TypeError("Invalid gateway source snapshot")
        revision = (
            snapshot.get("live", {})
            .get("streams", {})
            .get("status", {})
            .get("revision")
        )
        if revision is not None:
            if type(revision) is not int or not 0 <= revision < 2**64:
                raise ValueError("Invalid gateway source revision")
            self.latest_revision = max(self.latest_revision or 0, revision)
        return snapshot

    def _prior_revision(self) -> None:
        """Learn the last incarnation's revision; a never-registered source has none."""
        try:
            self._snapshot()
        except ValueError as error:
            refusal = getattr(error, "refusal", None)
            if not (isinstance(refusal, dict) and refusal.get("code") == "unknown_source"):
                raise

    def update(self, payload: JsonObject) -> object:
        """Advance the coalesced stream across foreground adapter restarts."""
        if self.latest_revision is None:
            self._snapshot()
        revision = (self.latest_revision or 0) + 1
        if revision >= 2**64:
            raise ValueError("Plugin source revision exhausted")
        receipt = self.tick(revision, payload)
        self.latest_revision = revision
        return receipt

    def fact(
        self, operation: str, payload: JsonObject, *, cause: int | None = None
    ) -> object:
        registered = self._required_registration()
        self.validate(payload)
        if self.require_enabled:
            self.require_enabled()
        return self.gateway.send(
            "source.fact",
            **self.binding,
            id=operation,
            kind="state",
            payload=payload,
            cause=registered if cause is None else cause,
        )

    def tick(self, revision: int, payload: JsonObject) -> object:
        self._required_registration()
        self.validate(payload)
        if self.require_enabled:
            self.require_enabled()
        return self.gateway.send(
            "source.frame",
            **self.binding,
            **self._generation_field,
            stream="status",
            frame={"mode": "latest_value", "revision": revision, "payload": payload},
        )

    def append(self, offset: int, text: str) -> object:
        self._required_registration()
        if self.spec.bounds.max_tail_bytes is None:
            raise ValueError(f"Source {self.identity} has no append stream")
        if self.require_enabled:
            self.require_enabled()
        return self.gateway.send(
            "source.frame",
            **self.binding,
            **self._generation_field,
            stream="logs",
            frame={"mode": "offset_append", "offset": offset, "payload": text},
        )

    def health(self, state: Health) -> object:
        self._required_registration()
        if self.require_enabled and state is Health.CONNECTED:
            self.require_enabled()
        reply = self.gateway.send(
            "source.health", **self.binding, **self._generation_field, state=state.value
        )
        self.last_health = state
        self._lifecycle.observe_health(degraded=state is not Health.CONNECTED)
        return reply

    def validate(self, payload: JsonObject) -> None:
        self.catalog.encode(
            self.spec.schema_ref,
            self.spec.id,
            payload,
            self.spec.bounds.max_payload_bytes,
        )
