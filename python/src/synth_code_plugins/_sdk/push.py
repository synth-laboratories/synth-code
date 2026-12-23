"""Bounded adapters for event-driven managed plugin sources."""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

from .backend_process import BackendRefused
from .contracts import Health, JsonObject
from .job_binding import JobAnchor
from .pack import Pack, SourcePublisher


class Callback(Protocol):
    def __call__(self, publisher: SourcePublisher, endpoint: str | None) -> None: ...


def publish(
    client,
    pack: Pack,
    identity: str,
    endpoint: str | None,
    adapter: Callback,
    *,
    anchor: JobAnchor | None = None,
    require_enabled: Callable[[], None] | None = None,
) -> None:
    spec = _compatible_source(client, pack, identity)
    source = SourcePublisher(client, pack, spec.id, identity=identity, anchor=anchor, require_enabled=require_enabled)
    source.register()
    try:
        adapter(source, endpoint)
    except KeyboardInterrupt:
        source.health(Health.STALE)
    except BackendRefused:
        if source.last_health is not Health.IN_DOUBT:
            source.health(Health.ERROR)
        raise
    except (OSError, ValueError, TypeError, KeyError):
        source.health(Health.ERROR)
        raise
    finally:
        source.unmount()


def _compatible_source(client, pack: Pack, identity: str):
    preferred, *legacy = pack.manifest.sources
    if not legacy:
        return preferred
    try:
        snapshot = client.send("source.snapshot", source=identity)
    except ValueError as error:
        refusal = getattr(error, "refusal", None)
        if isinstance(refusal, dict) and refusal.get("code") == "unknown_source":
            return preferred
        raise
    declared = snapshot["registration"]
    if declared.get("plugin") == pack.manifest.id:
        for candidate in (preferred, *legacy):
            if (candidate.dialect, candidate.dialect_version, candidate.schema_ref) == (
                declared.get("dialect"),
                declared.get("dialect_version"),
                declared.get("schema_ref"),
            ):
                return candidate
    raise ValueError(
        f"Source {identity} was registered for an unsupported plugin dialect"
    )


def native_changes(
    source: SourcePublisher,
    project: Callable[[dict], JsonObject],
    kinds: frozenset[str],
    *,
    operation: str = "snapshot",
) -> None:
    """Read canonical native projections initially and after relevant pushed commits."""
    snapshot = source.gateway.send("snapshot")
    cursor = snapshot["cursor"]
    if operation != "snapshot":
        snapshot = source.gateway.send(operation)
    source.fact(f"snapshot-{cursor}", project(snapshot))
    source.health(Health.CONNECTED)
    with source.gateway.subscribe(after=cursor) as subscription:
        dirty = False
        for envelope in subscription:
            kind = envelope["type"]
            if kind == "event" and envelope["event"]["kind"] in kinds:
                dirty = True
            elif kind == "caught_up":
                dirty = True
                source.health(Health.CONNECTED)
            elif kind in {"disconnected", "resyncing"}:
                source.health(Health.STALE)
            if dirty:
                fresh = source.gateway.send("snapshot")
                head = fresh["cursor"]
                if operation != "snapshot":
                    fresh = source.gateway.send(operation)
                if head > cursor:
                    source.fact(f"snapshot-{head}", project(fresh))
                    cursor = head
                dirty = False
