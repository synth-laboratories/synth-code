"""Durable behavior snapshots for subscribed trial jobs. See SUB-1965.

The host owns the service registry, provider receipts and current permissions.
The original job input is a bounded trial projection, never a transcript.
Replay evaluates only the built-in decision contract and cannot dispatch.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import project_file
from ..companion.storage import decode
from .approvals import ApprovalBook, approves
from .bundle import verify_bundle
from .bundle_models import InstalledPackageRecord, PackageError
from .contracts import ApprovalTier, SdkValidationError
from .job_contracts import (
    ConfirmedEffect,
    JobBook,
    JobHold,
    JobIdentity,
    ToolPin,
    _fingerprint,
)
from .job_rules import Binding, Conversion, Decision, Subscription, TrialRule
from .manifest import load_plugin_manifest
from .schemas import RpcCallReceipt
from .store_layout import STATE_FILE, StoreLayout

if TYPE_CHECKING:
    from .runtime import LocalPluginHost

__all__ = ("Checkpoint", "Migration", "TrialJobs")

_MAX_VERSIONS = 32
_STORE_SCHEMA = "synth-plugin-store/v1"
_STATE_BYTES_MAX = 256 * 1024


def _digest(body: object) -> str:
    return hashlib.sha256(
        json.dumps(
            body, sort_keys=True, allow_nan=False, ensure_ascii=False, separators=(",", ":")
        ).encode()
    ).hexdigest()


@dataclass(frozen=True, slots=True)
class Checkpoint:
    identity: JobIdentity
    rule: TrialRule
    pin: ToolPin
    run_id: str
    baseline: int
    candidate: int
    version: int

    def __post_init__(self) -> None:
        if (
            self.identity.rule_revision != self.rule.revision
            or self.identity.actor != self.rule.binding.consumer
        ):
            raise JobHold("rule or consumer identity changed")
        if type(self.version) is not int or not 1 <= self.version <= _MAX_VERSIONS:
            raise JobHold("unsupported checkpoint generation")
        self.rule.decide(self.event)
        if self.pin.input_digest != _digest(self.event):
            raise JobHold("projected event differs from admitted input")

    @property
    def event(self) -> dict:
        return {"run_id": self.run_id, "baseline": self.baseline, self.rule.field: self.candidate}

    @property
    def digest(self) -> str:
        return _digest(asdict(self))

    @classmethod
    def decode(cls, text: str, digest: str) -> Checkpoint:
        if len(text) > 16384:
            raise JobHold("oversized checkpoint")
        try:
            value = json.loads(text)
            value["identity"] = JobIdentity(**value["identity"])
            value["pin"] = ToolPin(**value["pin"])
            value["rule"]["binding"] = Binding(**value["rule"]["binding"])
            value["rule"] = TrialRule(**value["rule"])
            snapshot = cls(**value)
        except (TypeError, ValueError, KeyError, RecursionError) as error:
            raise JobHold("invalid checkpoint") from error
        if snapshot.digest != digest:
            raise JobHold("checkpoint digest mismatch")
        return snapshot


@dataclass(frozen=True, slots=True)
class Migration:
    before: Checkpoint
    after: Checkpoint
    adapter: Conversion

    @property
    def review_digest(self) -> str:
        packet = asdict(self)
        if self.adapter.minimum_delta is None:
            # Keep previous explicit rename and unit reviews stable.
            del packet["adapter"]["minimum_delta"]
        return _digest(packet)


def _verify_output(
    before: ToolPin, after: ToolPin, adapter: Conversion, host: LocalPluginHost
) -> None:
    """The only supported output refinement is a new minimum on a required numeric delta.

    No prior result is recast. The pending operation still runs under the SDK's
    validated output schema. Removing only that bound must recover the exact old
    schema, including its other constraints and required fields.
    """
    if before.output_schema == after.output_schema:
        if adapter.minimum_delta is not None:
            raise JobHold("no matching output minimum change")
        return
    if adapter.minimum_delta is None:
        raise JobHold("output contract changed; explicit output compatibility required")
    manifest = host.get_manifest(after.plugin)
    tool = next((item for item in manifest.tools if item.id == after.tool), None)
    if tool is None:
        raise JobHold("missing pinned tool")
    schema = manifest.schemas[tool.output_schema_ref]
    properties = schema.get("properties", {})
    delta = properties.get("delta", {})
    if (
        not isinstance(delta, dict)
        or delta.get("type") not in ("number", "integer")
        or "delta" not in schema.get("required", ())
        or type(delta.get("minimum")) is not int
        or delta["minimum"] != adapter.minimum_delta
        or _fingerprint(schema) != after.output_schema
    ):
        raise JobHold("different output minimum or field")
    original_delta = {key: value for key, value in delta.items() if key != "minimum"}
    original = {**schema, "properties": {**properties, "delta": original_delta}}
    if _fingerprint(original) != before.output_schema:
        raise JobHold("unreviewed output schema changes")


def _resolve_historical_revision(
    store_root: Path,
    plugin_id: str,
    pin: ToolPin,
    event: dict,
    *,
    approvals: ApprovalBook | None = None,
    expected_digest: str | None = None,
    settings: Mapping[str, Any] | None = None,
) -> tuple[InstalledPackageRecord, Path, ApprovalBook, bytes | None, tuple[int, int, int] | None]:
    """Resolve a retained, still-approved historical revision matching ``pin`` from ``StoreLayout``.

    Survives deletion or disabling of the active revision while strictly refusing revoked or
    unapproved revisions and verifying bundle digest, grants, manifest, and pinned tool schemas.
    """
    from .runtime import compute_plugin_tree_digest

    layout = StoreLayout(store_root)
    try:
        layout.require_own()
        raw = project_file.read(layout.root, STATE_FILE, limit=_STATE_BYTES_MAX)
    except (OSError, ValueError, PackageError) as error:
        raise JobHold("historical plugin store unavailable") from error
    if raw is None:
        raise JobHold(f"no retained historical revision for {plugin_id}")
    try:
        state = decode(raw)
    except ValueError as error:
        raise JobHold("historical plugin store unreadable") from error
    if state.get("schema") != _STORE_SCHEMA or not isinstance(state.get("history"), dict):
        raise JobHold("historical plugin store invalid")

    entries = state["history"].get(plugin_id)
    if not isinstance(entries, list) or not entries:
        raise JobHold(f"no retained historical revision for {plugin_id}")

    book = ApprovalBook.of_person() if approvals is None else approvals
    try:
        raw_approvals, stamp = book.capture(layout.root)
        store_approvals = book.of(layout.root, raw_approvals)
    except ValueError as error:
        raise JobHold("historical plugin approvals unavailable") from error

    saw_revoked_or_unapproved = False
    for entry in reversed(entries):
        if not isinstance(entry, dict):
            continue
        try:
            record = store_approvals.applied(layout.record(plugin_id, entry))
        except (PackageError, ValueError):
            continue
        if expected_digest is not None and not hmac.compare_digest(
            record.content_digest, expected_digest
        ):
            continue
        trust = record.trust_decision
        if (
            trust is None
            or not trust.approved
            or not hmac.compare_digest(trust.expected_digest, record.content_digest)
        ):
            if expected_digest is not None:
                raise JobHold("historical revision revoked or unapproved")
            saw_revoked_or_unapproved = True
            continue
        try:
            install_dir = layout.confined(Path(record.install_dir))
            verified = verify_bundle(install_dir, expected_digest=record.content_digest)
        except (OSError, PackageError, ValueError) as error:
            if expected_digest is not None:
                raise JobHold("historical revision verification failed") from error
            continue
        if not approves(record, *verified.metadata.requested_grants.capabilities):
            if expected_digest is not None:
                raise JobHold("historical revision grants not approved")
            saw_revoked_or_unapproved = True
            continue
        try:
            manifest = load_plugin_manifest(install_dir)
            tool_spec = next((item for item in manifest.tools if item.id == pin.tool), None)
            if tool_spec is None:
                if expected_digest is not None:
                    raise JobHold("historical revision missing pinned tool")
                continue
            effective_settings: dict[str, Any] = {}
            if manifest.settings is not None:
                effective_settings.update(manifest.settings.defaults)
                if settings:
                    effective_settings.update(settings)
            candidate_pin = ToolPin.capture(
                manifest,
                tool_spec,
                compute_plugin_tree_digest(install_dir),
                effective_settings,
                event,
            )
        except (OSError, ValueError, SdkValidationError) as error:
            if expected_digest is not None:
                raise JobHold("historical revision schema mismatch") from error
            continue
        if candidate_pin == pin:
            return record, install_dir, book, raw_approvals, stamp
        if expected_digest is not None:
            raise JobHold(f"historical revision does not match pinned behavior {pin.behavior}")

    if saw_revoked_or_unapproved:
        raise JobHold("historical revision revoked or unapproved")
    raise JobHold(f"missing pinned historical behavior {pin.behavior}")


class TrialJobs:
    """One durable operation and effect fence across an append-only version history."""

    def __init__(
        self,
        database: sqlite3.Connection,
        *,
        authorized: Callable[[JobIdentity, ToolPin], bool],
        subscription: Subscription,
        store_root: Path | None = None,
        approvals: ApprovalBook | None = None,
    ):
        self._jobs = JobBook(database, authorized=authorized)
        self._db = database
        self._subscription = subscription
        self._store_root = store_root
        self._approvals = approvals
        self._db.execute("""CREATE TABLE IF NOT EXISTS plugin_job_versions(
            operation TEXT NOT NULL, generation INTEGER NOT NULL, checkpoint TEXT NOT NULL,
            digest TEXT NOT NULL, review TEXT, PRIMARY KEY(operation,generation))""")

    def _active(self, rule: TrialRule) -> None:
        if self._subscription(rule.binding.consumer) != rule:
            raise JobHold(
                f"missing subscribed behavior {rule.binding.provider_revision}/{rule.binding.consumer_revision}"
            )

    def _append(self, checkpoint: Checkpoint, review: str | None) -> None:
        self._db.execute(
            "INSERT INTO plugin_job_versions VALUES(?,?,?,?,?)",
            (
                checkpoint.identity.operation,
                checkpoint.version,
                json.dumps(asdict(checkpoint)),
                checkpoint.digest,
                review,
            ),
        )

    def admit(
        self,
        identity: JobIdentity,
        rule: TrialRule,
        host: LocalPluginHost,
        *,
        plugin: str,
        tool: str,
        event: dict,
    ) -> Checkpoint:
        self._active(rule)
        rule.decide(event)
        pin = host.pin_tool(plugin, tool, event)
        checkpoint = Checkpoint(
            identity, rule, pin, event["run_id"], event["baseline"], event[rule.field], 1
        )
        self._jobs._check(identity, pin)
        self._jobs._idle()
        with self._db:
            inserted = self._db.execute(
                """INSERT INTO plugin_jobs VALUES(?,?,?,'admitted',NULL)
                ON CONFLICT(operation) DO NOTHING""",
                (identity.operation, json.dumps(asdict(identity)), json.dumps(asdict(pin))),
            ).rowcount
            if inserted:
                self._append(checkpoint, None)
        if self.current(identity) != checkpoint:
            raise JobHold("operation already bound to another trial")
        return checkpoint

    def _read(self, operation: str, version: int | None) -> Checkpoint:
        row = self._db.execute(
            """SELECT checkpoint,digest,generation FROM plugin_job_versions
            WHERE operation=? AND (? IS NULL OR generation=?) ORDER BY generation DESC LIMIT 1""",
            (operation, version, version),
        ).fetchone()
        if row is None:
            raise JobHold("legacy or unavailable checkpoint; version unknown")
        snapshot = Checkpoint.decode(row[0], row[1])
        if snapshot.version != row[2] or snapshot.identity.operation != operation:
            raise JobHold("checkpoint identity mismatch")
        return snapshot

    def current(self, identity: JobIdentity) -> Checkpoint:
        pin, _, _ = self._jobs._record(identity)
        snapshot = self._read(identity.operation, None)
        if snapshot.identity != identity or snapshot.pin != pin:
            raise JobHold("checkpoint changed during recovery")
        return snapshot

    def replay(self, identity: JobIdentity, *, version: int | None = None) -> Decision:
        snapshot = self.current(identity)
        if version is not None:
            snapshot = self._read(identity.operation, version)
            self._jobs._check(snapshot.identity, snapshot.pin)
        return snapshot.rule.decide(snapshot.event)

    def preview(
        self,
        identity: JobIdentity,
        updated: JobIdentity,
        rule: TrialRule,
        adapter: Conversion,
        host: LocalPluginHost,
    ) -> Migration:
        before = self.current(identity)
        if self._jobs._record(identity)[1] != "admitted":
            raise JobHold("migration requires an undispatched job")
        if type(adapter) is not Conversion:
            raise JobHold("unsupported adapter implementation")
        event = adapter.apply(before.event, before.rule, rule, identity, updated)
        self._active(rule)
        old = before.pin
        new = host.pin_tool(old.plugin, old.tool, event)
        if (old.plugin, old.tool, old.effect) != (new.plugin, new.tool, new.effect):
            raise JobHold("different handler or effect requires fresh review")
        _verify_output(old, new, adapter, host)
        self._jobs._check(updated, new)
        after = Checkpoint(
            updated,
            rule,
            new,
            event["run_id"],
            event["baseline"],
            event[rule.field],
            before.version + 1,
        )
        return Migration(before, after, adapter)

    def migrate(
        self, plan: Migration, host: LocalPluginHost, *, approved_digest: str
    ) -> Checkpoint:
        old, new = plan.before, plan.after
        live = self.preview(old.identity, new.identity, new.rule, plan.adapter, host)
        if plan != live or live.review_digest != approved_digest:
            raise JobHold("stale migration review")
        self._jobs._idle()
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            if self._read(old.identity.operation, None) != old:
                raise JobHold("another handler already migrated this job")
            changed = self._db.execute(
                """UPDATE plugin_jobs SET identity=?,pin=?
                WHERE operation=? AND state='admitted' AND identity=? AND pin=?""",
                (
                    json.dumps(asdict(new.identity)),
                    json.dumps(asdict(new.pin)),
                    old.identity.operation,
                    json.dumps(asdict(old.identity)),
                    json.dumps(asdict(old.pin)),
                ),
            ).rowcount
            if changed != 1:
                raise JobHold("job changed before migration")
            self._append(new, approved_digest)
        return new

    def resolve_historical(
        self,
        identity: JobIdentity,
        *,
        store_root: Path | None = None,
        approvals: ApprovalBook | None = None,
        expected_digest: str | None = None,
        settings: Mapping[str, Any] | None = None,
    ) -> InstalledPackageRecord:
        """Resolve and verify a retained historical revision matching ``identity``'s pinned tool."""
        effective_store = store_root if store_root is not None else self._store_root
        if effective_store is None:
            raise JobHold("historical plugin store required")
        snapshot = self.current(identity)
        record, _, _, _, _ = _resolve_historical_revision(
            effective_store,
            snapshot.pin.plugin,
            snapshot.pin,
            snapshot.event,
            approvals=approvals if approvals is not None else self._approvals,
            expected_digest=expected_digest,
            settings=settings,
        )
        return record

    def _host_matches_pin(self, host: LocalPluginHost, snapshot: Checkpoint) -> bool:
        try:
            return host.pin_tool(snapshot.pin.plugin, snapshot.pin.tool, snapshot.event) == snapshot.pin
        except (SdkValidationError, ValueError, KeyError):
            return False

    def dispatch(
        self,
        identity: JobIdentity,
        host: LocalPluginHost | None = None,
        *,
        approved_tiers: frozenset[ApprovalTier],
        effect: ConfirmedEffect | None = None,
        retry_of: ConfirmedEffect | None = None,
        store_root: Path | None = None,
        approvals: ApprovalBook | None = None,
        expected_digest: str | None = None,
        settings: Mapping[str, Any] | None = None,
    ) -> RpcCallReceipt:
        snapshot = self.current(identity)
        self._active(snapshot.rule)
        if not snapshot.rule.decide(snapshot.event).selected:
            raise JobHold("recorded rule did not select this event")

        effective_store = store_root if store_root is not None else self._store_root
        effective_approvals = approvals if approvals is not None else self._approvals
        use_historical = effective_store is not None and (
            expected_digest is not None
            or host is None
            or not self._host_matches_pin(host, snapshot)
        )
        if not use_historical:
            if host is None:
                raise JobHold("missing plugin host or historical store")
            return self._jobs.dispatch(
                identity,
                host,
                snapshot.event,
                approved_tiers=approved_tiers,
                recheck=lambda: self._active(snapshot.rule),
                effect=effect,
                retry_of=retry_of,
            )

        assert effective_store is not None
        from .runtime import LocalPluginHost as RuntimeLocalPluginHost

        record, install_dir, book, raw_approvals, stamp = _resolve_historical_revision(
            effective_store,
            snapshot.pin.plugin,
            snapshot.pin,
            snapshot.event,
            approvals=effective_approvals,
            expected_digest=expected_digest,
            settings=settings,
        )
        layout = StoreLayout(effective_store)

        def recheck_historical() -> None:
            self._active(snapshot.rule)
            try:
                live_raw, live_stamp = book.capture(layout.root)
            except ValueError as error:
                raise JobHold("historical plugin approvals changed") from error
            if (live_raw, live_stamp) != (raw_approvals, stamp):
                raise JobHold("historical revision approval changed")
            try:
                verified = verify_bundle(
                    layout.confined(install_dir), expected_digest=record.content_digest
                )
            except (OSError, PackageError, ValueError) as error:
                raise JobHold("historical revision verification failed") from error
            if not approves(record, *verified.metadata.requested_grants.capabilities):
                raise JobHold("historical revision revoked or unapproved")

        replay_host = RuntimeLocalPluginHost()
        replay_host.load(
            install_dir,
            approved_grants=record.approved_grants,
            settings_override=settings,
        )
        try:
            return self._jobs.dispatch(
                identity,
                replay_host,
                snapshot.event,
                approved_tiers=approved_tiers,
                recheck=recheck_historical,
                effect=effect,
                retry_of=retry_of,
            )
        finally:
            replay_host.unload(record.plugin_id)

    def reconcile(
        self,
        identity: JobIdentity,
        *,
        lookup: Callable[[JobIdentity, ToolPin], tuple[ConfirmedEffect, RpcCallReceipt | None]],
    ) -> RpcCallReceipt:
        self.current(identity)
        return self._jobs.reconcile(identity, lookup=lookup)

    def finalize(self, identity: JobIdentity) -> RpcCallReceipt:
        self.current(identity)
        return self._jobs.finalize(identity)
