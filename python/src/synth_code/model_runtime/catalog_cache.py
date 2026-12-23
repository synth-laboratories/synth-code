"""Partitioned model catalog cache, ETag revalidation, and scope-fenced refresh (SUB-613)."""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path

from .catalog_types import (
    _SCHEMA_VERSION,
    AuthorizationState,
    CatalogAuthorizationError,
    CatalogCacheError,
    CatalogCacheLimits,
    CatalogFreshness,
    CatalogModelEntry,
    CatalogOrigin,
    CatalogPage,
    CatalogPageOrderError,
    CatalogPartitionKey,
    CatalogRefreshOutcome,
    CatalogSecretError,
    CatalogSnapshot,
    CatalogUpdateEvent,
    FetchResponse,
    FetchStatus,
    PickerDraftState,
    RefreshDisposition,
    _assemble_pages,
    _assert_no_secrets,
)

__all__ = [
    "AuthorizationState",
    "CatalogAuthorizationError",
    "CatalogCacheError",
    "CatalogCacheLimits",
    "CatalogFreshness",
    "CatalogModelEntry",
    "CatalogOrigin",
    "CatalogPage",
    "CatalogPageOrderError",
    "CatalogPartitionKey",
    "CatalogRefreshOutcome",
    "CatalogSecretError",
    "CatalogSnapshot",
    "CatalogUpdateEvent",
    "FetchResponse",
    "FetchStatus",
    "ModelCatalogCache",
    "PickerDraftState",
    "RefreshDisposition",
]


@dataclass(slots=True)
class _InFlightFetch:
    future: Future[CatalogRefreshOutcome]
    scope_epoch: int


class ModelCatalogCache:
    """Partitioned memory + persistent JSON catalog cache with ETag & scope fencing."""

    def __init__(
        self,
        *,
        cache_dir: Path | None = None,
        limits: CatalogCacheLimits | None = None,
        bundled_models: Mapping[str, Sequence[CatalogModelEntry]] | None = None,
        clock: Callable[[], float] = time.time,
        on_updated: Callable[[CatalogUpdateEvent], None] | None = None,
    ) -> None:
        self._cache_dir = cache_dir
        self._limits = limits or CatalogCacheLimits()
        self._clock = clock
        self._on_updated = on_updated
        self._bundled: dict[str, tuple[CatalogModelEntry, ...]] = {
            provider: tuple(entries) for provider, entries in (bundled_models or {}).items()
        }
        self._lock = threading.RLock()
        self._memory: dict[CatalogPartitionKey, CatalogSnapshot] = {}
        self._in_flight: dict[tuple[CatalogPartitionKey, int], _InFlightFetch] = {}
        self._active_partition: CatalogPartitionKey | None = None
        self._scope_epoch: int = 0
        self._draft_state = PickerDraftState()
        self._revoked_partitions: dict[CatalogPartitionKey, str] = {}
        self._corrupt_cache_count: int = 0
        self._last_corrupt_reason: str | None = None
        self._emitted_events: list[CatalogUpdateEvent] = []

    @property
    def active_partition(self) -> CatalogPartitionKey | None:
        with self._lock:
            return self._active_partition

    @property
    def scope_epoch(self) -> int:
        with self._lock:
            return self._scope_epoch

    @property
    def draft_state(self) -> PickerDraftState:
        with self._lock:
            return self._draft_state

    @property
    def corrupt_cache_count(self) -> int:
        with self._lock:
            return self._corrupt_cache_count

    @property
    def last_corrupt_reason(self) -> str | None:
        with self._lock:
            return self._last_corrupt_reason

    @property
    def emitted_events(self) -> tuple[CatalogUpdateEvent, ...]:
        with self._lock:
            return tuple(self._emitted_events)

    def update_draft_state(
        self, *, focused_model_id: str | None = None, unsent_draft: str | None = None
    ) -> PickerDraftState:
        with self._lock:
            self._draft_state = PickerDraftState(
                focused_model_id=focused_model_id,
                unsent_draft=unsent_draft,
            )
            return self._draft_state

    def activate_scope(self, partition: CatalogPartitionKey) -> int:
        """Switch active scope, advancing the fence epoch while preserving focus and draft."""
        with self._lock:
            self._active_partition = partition
            self._scope_epoch += 1
            return self._scope_epoch

    def revoke_grant(
        self,
        partition: CatalogPartitionKey,
        *,
        reason: str = "grant_revoked",
        model_ids: Sequence[str] | None = None,
    ) -> int:
        """Revoke authorization for a partition (or subset of models) without losing drafts."""
        with self._lock:
            self._scope_epoch += 1
            if model_ids is None:
                self._revoked_partitions[partition] = reason
                existing = self._memory.get(partition)
                if existing is not None:
                    self._memory[partition] = CatalogSnapshot(
                        partition=existing.partition,
                        origin=existing.origin,
                        freshness=CatalogFreshness.STALE,
                        models=existing.models,
                        catalog_revision=existing.catalog_revision,
                        etag=existing.etag,
                        fetched_at=existing.fetched_at,
                        expires_at=existing.expires_at,
                        authorization=AuthorizationState.REVOKED,
                        scope_epoch=self._scope_epoch,
                        revoked_model_ids=frozenset(m.model_id for m in existing.models),
                        stale_reason=reason,
                    )
            else:
                existing = self._memory.get(partition)
                revoked_set = frozenset(model_ids)
                if existing is not None:
                    self._memory[partition] = CatalogSnapshot(
                        partition=existing.partition,
                        origin=existing.origin,
                        freshness=existing.freshness,
                        models=existing.models,
                        catalog_revision=existing.catalog_revision,
                        etag=existing.etag,
                        fetched_at=existing.fetched_at,
                        expires_at=existing.expires_at,
                        authorization=existing.authorization,
                        scope_epoch=self._scope_epoch,
                        revoked_model_ids=existing.revoked_model_ids | revoked_set,
                        stale_reason=reason,
                    )
            return self._scope_epoch

    def get(
        self,
        partition: CatalogPartitionKey,
        *,
        allow_bundled: bool = True,
        now: float | None = None,
    ) -> CatalogSnapshot | None:
        """Read the best available snapshot for one partition without crossing partitions."""
        current_time = self._clock() if now is None else now
        with self._lock:
            mem = self._memory.get(partition)
            if mem is not None:
                return self._apply_freshness(mem, current_time)
            disk = self._load_from_disk(partition, current_time)
            if disk is not None:
                self._store_memory_bounded(partition, disk)
                return self._apply_freshness(disk, current_time)
            if allow_bundled and partition.provider in self._bundled:
                return CatalogSnapshot(
                    partition=partition,
                    origin=CatalogOrigin.BUNDLED,
                    freshness=CatalogFreshness.STALE,
                    models=self._bundled[partition.provider],
                    catalog_revision="bundled",
                    etag=None,
                    fetched_at=0.0,
                    expires_at=0.0,
                    authorization=AuthorizationState.UNVERIFIED_DISPLAY_ONLY,
                    scope_epoch=self._scope_epoch,
                    stale_reason="bundled_display_only",
                )
            return None

    def refresh(
        self,
        partition: CatalogPartitionKey,
        fetcher: Callable[[CatalogPartitionKey, str | None], FetchResponse],
        *,
        force: bool = False,
        now: float | None = None,
    ) -> CatalogRefreshOutcome:
        """Refresh a partition with concurrent-read coalescing, ETag revalidation, and fencing."""
        with self._lock:
            if self._active_partition is None:
                self._active_partition = partition
                self._scope_epoch += 1
            captured_epoch = self._scope_epoch
            if self._active_partition != partition:
                return CatalogRefreshOutcome(
                    disposition=RefreshDisposition.DISCARDED_STALE,
                    snapshot=None,
                    discarded_reason="partition_not_active",
                )
            key = (partition, captured_epoch)
            in_flight = self._in_flight.get(key)
            if in_flight is not None:
                shared_future = in_flight.future
                is_owner = False
            else:
                existing = self._memory.get(partition)
                if existing is None:
                    existing = self._load_from_disk(
                        partition, self._clock() if now is None else now
                    )
                if (
                    not force
                    and existing is not None
                    and existing.origin == CatalogOrigin.LIVE
                    and existing.authorization == AuthorizationState.AUTHORIZED
                    and (self._clock() if now is None else now) < existing.expires_at
                ):
                    return CatalogRefreshOutcome(
                        disposition=RefreshDisposition.REVALIDATED,
                        snapshot=self._apply_freshness(
                            existing, self._clock() if now is None else now
                        ),
                    )
                shared_future = Future()
                self._in_flight[key] = _InFlightFetch(
                    future=shared_future, scope_epoch=captured_epoch
                )
                etag = None if existing is None else existing.etag
                is_owner = True

        if not is_owner:
            result = shared_future.result()
            return CatalogRefreshOutcome(
                disposition=result.disposition,
                snapshot=result.snapshot,
                coalesced=True,
                discarded_reason=result.discarded_reason,
                emitted_event=result.emitted_event,
            )

        try:
            response = fetcher(partition, etag)
            outcome = self._commit_fetch_response(
                partition,
                captured_epoch,
                response,
                now=now,
            )
            shared_future.set_result(outcome)
            return outcome
        except Exception as exc:
            shared_future.set_exception(exc)
            raise
        finally:
            with self._lock:
                current = self._in_flight.get(key)
                if current is not None and current.future is shared_future:
                    del self._in_flight[key]

    def require_dispatch_authorization(
        self,
        partition: CatalogPartitionKey,
        model_id: str,
        *,
        paid_or_restricted: bool = True,
        now: float | None = None,
    ) -> CatalogModelEntry:
        """Fail-closed authorization gate before paid or restricted model dispatch."""
        current_time = self._clock() if now is None else now
        with self._lock:
            if self._active_partition != partition:
                raise CatalogAuthorizationError(
                    "scope_mismatch",
                    "Catalog partition does not match active scope",
                    partition=partition,
                    model_id=model_id,
                )
            if partition in self._revoked_partitions:
                raise CatalogAuthorizationError(
                    "grant_revoked",
                    f"Grant revoked for partition: {self._revoked_partitions[partition]}",
                    partition=partition,
                    model_id=model_id,
                )
            snapshot = self.get(partition, allow_bundled=True, now=current_time)
            if snapshot is None:
                raise CatalogAuthorizationError(
                    "catalog_unavailable",
                    "No catalog snapshot available for active partition",
                    partition=partition,
                    model_id=model_id,
                )
            entry = snapshot.model_by_id(model_id)
            if entry is None:
                raise CatalogAuthorizationError(
                    "model_not_in_catalog",
                    f"Model {model_id!r} is not present in active catalog partition",
                    partition=partition,
                    model_id=model_id,
                )
            requires_fresh = paid_or_restricted or entry.requires_paid_or_restricted_auth
            if model_id in snapshot.revoked_model_ids:
                raise CatalogAuthorizationError(
                    "model_grant_revoked",
                    f"Model {model_id!r} grant has been revoked",
                    partition=partition,
                    model_id=model_id,
                )
            if requires_fresh:
                if snapshot.origin != CatalogOrigin.LIVE:
                    raise CatalogAuthorizationError(
                        "fresh_authorization_required",
                        f"Origin {snapshot.origin!r} is display-only; fresh live authorization is required",
                        partition=partition,
                        model_id=model_id,
                    )
                if snapshot.freshness == CatalogFreshness.EXPIRED:
                    raise CatalogAuthorizationError(
                        "catalog_expired",
                        f"Catalog snapshot is {snapshot.freshness!r}; refresh required before dispatch",
                        partition=partition,
                        model_id=model_id,
                    )
                if snapshot.authorization != AuthorizationState.AUTHORIZED:
                    raise CatalogAuthorizationError(
                        "authorization_not_verified",
                        f"Catalog authorization state is {snapshot.authorization!r}",
                        partition=partition,
                        model_id=model_id,
                    )
                if snapshot.freshness != CatalogFreshness.FRESH:
                    raise CatalogAuthorizationError(
                        "catalog_not_fresh",
                        f"Catalog snapshot is {snapshot.freshness!r}; refresh required before dispatch",
                        partition=partition,
                        model_id=model_id,
                    )
                if snapshot.scope_epoch != self._scope_epoch:
                    raise CatalogAuthorizationError(
                        "stale_scope_epoch",
                        "Catalog snapshot belongs to a superseded scope epoch",
                        partition=partition,
                        model_id=model_id,
                    )
            if not entry.eligible:
                raise CatalogAuthorizationError(
                    "model_not_eligible",
                    entry.availability_reason or f"Model {model_id!r} is not eligible for this account",
                    partition=partition,
                    model_id=model_id,
                )
            return entry

    def _commit_fetch_response(
        self,
        partition: CatalogPartitionKey,
        captured_epoch: int,
        response: FetchResponse,
        *,
        now: float | None,
    ) -> CatalogRefreshOutcome:
        current_time = self._clock() if now is None else now
        with self._lock:
            if self._active_partition != partition or self._scope_epoch != captured_epoch:
                return CatalogRefreshOutcome(
                    disposition=RefreshDisposition.DISCARDED_STALE,
                    snapshot=None,
                    discarded_reason="scope_changed_during_fetch",
                )
            if response.status == FetchStatus.OFFLINE:
                fallback = self.get(partition, allow_bundled=True, now=current_time)
                return CatalogRefreshOutcome(
                    disposition=RefreshDisposition.OFFLINE_DEGRADED,
                    snapshot=fallback,
                    discarded_reason=response.error_detail or "offline",
                )
            if response.status in (FetchStatus.UNAUTHORIZED, FetchStatus.REVOKED):
                reason = response.error_detail or str(response.status)
                self._revoked_partitions[partition] = reason
                existing = self._memory.get(partition)
                revoked_snapshot = (
                    CatalogSnapshot(
                        partition=partition,
                        origin=existing.origin,
                        freshness=CatalogFreshness.STALE,
                        models=existing.models,
                        catalog_revision=existing.catalog_revision,
                        etag=existing.etag,
                        fetched_at=existing.fetched_at,
                        expires_at=existing.expires_at,
                        authorization=AuthorizationState.REVOKED,
                        scope_epoch=captured_epoch,
                        revoked_model_ids=frozenset(m.model_id for m in existing.models),
                        stale_reason=reason,
                    )
                    if existing is not None
                    else None
                )
                if revoked_snapshot is not None:
                    self._memory[partition] = revoked_snapshot
                return CatalogRefreshOutcome(
                    disposition=RefreshDisposition.REVOKED,
                    snapshot=revoked_snapshot,
                    discarded_reason=reason,
                )

            ttl = (
                self._limits.default_ttl_seconds
                if response.ttl_seconds is None
                else min(response.ttl_seconds, self._limits.max_ttl_seconds)
            )
            if ttl <= 0:
                raise CatalogCacheError("invalid_ttl", f"TTL must be positive, got {ttl}")

            if response.status == FetchStatus.NOT_MODIFIED:
                existing = self._memory.get(partition)
                if existing is None:
                    existing = self._load_from_disk(partition, current_time)
                if existing is None:
                    raise CatalogCacheError(
                        "not_modified_without_prior_entry",
                        "Received 304 Not Modified with no cached entry to revalidate",
                    )
                self._revoked_partitions.pop(partition, None)
                revalidated = CatalogSnapshot(
                    partition=partition,
                    origin=CatalogOrigin.LIVE,
                    freshness=CatalogFreshness.FRESH,
                    models=existing.models,
                    catalog_revision=response.catalog_revision or existing.catalog_revision,
                    etag=response.etag or existing.etag,
                    fetched_at=current_time,
                    expires_at=current_time + ttl,
                    authorization=AuthorizationState.AUTHORIZED,
                    scope_epoch=captured_epoch,
                )
                self._store_memory_bounded(partition, revalidated)
                self._persist_to_disk(revalidated)
                return CatalogRefreshOutcome(
                    disposition=RefreshDisposition.REVALIDATED,
                    snapshot=revalidated,
                )

            models, revision, etag = _assemble_pages(response.pages, limits=self._limits)
            final_etag = response.etag if response.etag is not None else etag
            final_rev = response.catalog_revision if response.catalog_revision is not None else revision
            self._revoked_partitions.pop(partition, None)
            snapshot = CatalogSnapshot(
                partition=partition,
                origin=CatalogOrigin.LIVE,
                freshness=CatalogFreshness.FRESH,
                models=models,
                catalog_revision=final_rev,
                etag=final_etag,
                fetched_at=current_time,
                expires_at=current_time + ttl,
                authorization=AuthorizationState.AUTHORIZED,
                scope_epoch=captured_epoch,
            )
            self._persist_to_disk(snapshot)
            self._store_memory_bounded(partition, snapshot)
            event = CatalogUpdateEvent(
                partition=partition,
                scope_epoch=captured_epoch,
                catalog_revision=final_rev,
                origin=CatalogOrigin.LIVE,
                model_ids=tuple(m.model_id for m in models),
                emitted_at=current_time,
            )
            self._emitted_events.append(event)
            if self._on_updated is not None:
                self._on_updated(event)
            return CatalogRefreshOutcome(
                disposition=RefreshDisposition.UPDATED,
                snapshot=snapshot,
                emitted_event=event,
            )

    def _apply_freshness(self, snapshot: CatalogSnapshot, now: float) -> CatalogSnapshot:
        if snapshot.authorization == AuthorizationState.REVOKED:
            return snapshot
        if now >= snapshot.expires_at and snapshot.freshness != CatalogFreshness.EXPIRED:
            return CatalogSnapshot(
                partition=snapshot.partition,
                origin=snapshot.origin,
                freshness=CatalogFreshness.EXPIRED,
                models=snapshot.models,
                catalog_revision=snapshot.catalog_revision,
                etag=snapshot.etag,
                fetched_at=snapshot.fetched_at,
                expires_at=snapshot.expires_at,
                authorization=(
                    AuthorizationState.REAUTH_REQUIRED
                    if snapshot.authorization == AuthorizationState.AUTHORIZED
                    else snapshot.authorization
                ),
                scope_epoch=snapshot.scope_epoch,
                revoked_model_ids=snapshot.revoked_model_ids,
                stale_reason="ttl_expired",
            )
        return snapshot

    def _store_memory_bounded(
        self, partition: CatalogPartitionKey, snapshot: CatalogSnapshot
    ) -> None:
        if partition not in self._memory and len(self._memory) >= self._limits.max_entries:
            oldest_key = min(self._memory, key=lambda k: self._memory[k].fetched_at)
            del self._memory[oldest_key]
        self._memory[partition] = snapshot

    def _entry_path(self, partition: CatalogPartitionKey) -> Path | None:
        if self._cache_dir is None:
            return None
        return self._cache_dir / f"{partition.digest()}.json"

    def _persist_to_disk(self, snapshot: CatalogSnapshot) -> None:
        path = self._entry_path(snapshot.partition)
        if path is None:
            return
        payload = {
            "schema_version": _SCHEMA_VERSION,
            "partition": snapshot.partition.to_dict(),
            "partition_digest": snapshot.partition.digest(),
            "catalog_revision": snapshot.catalog_revision,
            "etag": snapshot.etag,
            "fetched_at": snapshot.fetched_at,
            "expires_at": snapshot.expires_at,
            "models": [m.to_dict() for m in snapshot.models],
        }
        _assert_no_secrets(payload, path="persist")
        encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        if len(encoded) > self._limits.max_entry_bytes:
            raise CatalogCacheError(
                "catalog_entry_bytes_exceeded",
                f"Serialized catalog entry is {len(encoded)} bytes, max is {self._limits.max_entry_bytes}",
            )
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".catalog-", suffix=".tmp")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, path)
        except Exception:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp_name)
            raise

    def _load_from_disk(
        self, partition: CatalogPartitionKey, now: float
    ) -> CatalogSnapshot | None:
        path = self._entry_path(partition)
        if path is None or not path.exists():
            return None
        try:
            raw = path.read_bytes()
            if len(raw) > self._limits.max_entry_bytes:
                raise CatalogCacheError("corrupt_cache_oversized", "Cached entry exceeds byte limit")
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, Mapping) or data.get("schema_version") != _SCHEMA_VERSION:
                raise CatalogCacheError("corrupt_cache_schema", "Unsupported or invalid cache schema")
            _assert_no_secrets(data, path="disk_cache")
            stored_partition = CatalogPartitionKey.from_dict(data["partition"])
            if stored_partition != partition or data.get("partition_digest") != partition.digest():
                raise CatalogCacheError("corrupt_cache_partition", "Partition mismatch in cache file")
            models_raw = data.get("models")
            if not isinstance(models_raw, list) or len(models_raw) > self._limits.max_models_per_entry:
                raise CatalogCacheError("corrupt_cache_models", "Invalid models array in cache file")
            models = tuple(CatalogModelEntry.from_dict(item) for item in models_raw)
            fetched_at = float(data["fetched_at"])
            expires_at = float(data["expires_at"])
            freshness = CatalogFreshness.FRESH if now < expires_at else CatalogFreshness.EXPIRED
            return CatalogSnapshot(
                partition=partition,
                origin=CatalogOrigin.CACHED,
                freshness=freshness,
                models=models,
                catalog_revision=str(data["catalog_revision"]),
                etag=None if data.get("etag") is None else str(data["etag"]),
                fetched_at=fetched_at,
                expires_at=expires_at,
                authorization=AuthorizationState.UNVERIFIED_DISPLAY_ONLY,
                scope_epoch=self._scope_epoch,
                stale_reason=None if freshness == CatalogFreshness.FRESH else "ttl_expired",
            )
        except (OSError, ValueError, KeyError, TypeError, CatalogCacheError) as exc:
            self._corrupt_cache_count += 1
            self._last_corrupt_reason = f"{type(exc).__name__}: {exc}"
            return None
