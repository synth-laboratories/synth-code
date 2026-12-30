"""Pinned local tool jobs (SUB-1965). The scheduler retains the input and owns reconciliation.

Use a dedicated host-owned private SQLite connection in explicit transaction
mode. Admission never carries approvals. Unknown calls stay held until the
effect owner reconciles them. This module has no automatic retry or migration.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any, Protocol

from .contracts import (
    ApprovalTier,
    Capability,
    JsonObject,
    PluginManifest,
    PolicyEffect,
    SdkErrorCode,
    SdkValidationError,
    ToolContract,
)
from .schemas import RpcCallReceipt, SchemaCatalog

if TYPE_CHECKING:
    from .runtime import LocalPluginHost

__all__ = ("JobBook", "JobHold", "JobIdentity", "ToolPin")


class ConfirmedEffect(Protocol):
    """Only the trusted effect owner may supply this record."""

    operation: str
    plugin_id: str
    revision: str
    outcome: str
    receipt_id: str
    attempt: int
    reconciled_from_receipt_id: str | None


class JobHold(RuntimeError):
    """The host must recover the original behavior or reconcile an uncertain effect."""


@dataclass(frozen=True, slots=True)
class JobIdentity:
    operation: str
    actor: str
    scope: str
    owner: str
    destination: str
    event_position: int
    producer_contract: str
    rule_revision: str
    checkpoint_schema: str

    def __post_init__(self) -> None:
        if type(self.event_position) is not int or self.event_position < 0:
            raise ValueError("invalid causal position")
        for field, value in asdict(self).items():
            if field != "event_position" and (
                type(value) is not str or not 0 < len(value.strip()) <= 128
            ):
                raise ValueError(f"missing or oversized {field}")


def _fingerprint(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


@dataclass(frozen=True, slots=True)
class ToolPin:
    plugin: str
    tool: str
    effect: str
    input_schema: str
    output_schema: str
    behavior: str
    input_digest: str

    @classmethod
    def capture(
        cls,
        manifest: PluginManifest,
        tool: ToolContract,
        revision: str,
        settings: Mapping[str, Any],
        payload: JsonObject,
    ) -> ToolPin:
        _, data = SchemaCatalog(manifest.id, manifest.schemas).validate_object(
            tool.input_schema_ref, tool.id, payload, error_code=SdkErrorCode.INPUT_INVALID
        )
        return cls(
            manifest.id,
            tool.id,
            tool.approval.value,
            _fingerprint(manifest.schemas[tool.input_schema_ref]),
            _fingerprint(manifest.schemas[tool.output_schema_ref]),
            _fingerprint([revision, settings]),
            hashlib.sha256(data).hexdigest(),
        )


class JobBook:
    """Per-profile admission receipts. One operation may cross the effect boundary once."""

    def __init__(
        self, database: sqlite3.Connection, *, authorized: Callable[[JobIdentity, ToolPin], bool]
    ):
        self._db = database
        self._authorized = authorized
        self._idle()
        self._db.execute("""CREATE TABLE IF NOT EXISTS plugin_jobs(
            operation TEXT PRIMARY KEY, identity TEXT NOT NULL, pin TEXT NOT NULL,
            state TEXT NOT NULL, result TEXT)""")

        # An attempt is bound in the same transaction as the effect fence.
        # The owner supplies service receipts, never a plugin or wire payload.
        self._db.execute("""CREATE TABLE IF NOT EXISTS plugin_job_attempts(
            operation TEXT NOT NULL, attempt INTEGER NOT NULL, receipt_id TEXT UNIQUE NOT NULL,
            parent TEXT, PRIMARY KEY(operation,attempt))""")

    def _idle(self) -> None:
        if (
            self._db.in_transaction
            or self._db.isolation_level is None
            or (
                sys.version_info >= (3, 12)
                and self._db.autocommit != sqlite3.LEGACY_TRANSACTION_CONTROL
            )
        ):
            raise ValueError("expected an idle dedicated transactional connection")

    def _check(self, identity: JobIdentity, pin: ToolPin) -> None:
        if self._authorized(identity, pin) is not True:
            raise PermissionError("job binding denied")

    def admit(self, identity: JobIdentity, pin: ToolPin) -> None:
        self._check(identity, pin)
        self._idle()
        with self._db:
            self._db.execute(
                """INSERT INTO plugin_jobs VALUES(?,?,?,'admitted',NULL)
                               ON CONFLICT(operation) DO NOTHING""",
                (identity.operation, json.dumps(asdict(identity)), json.dumps(asdict(pin))),
            )
        stored, _, _ = self._record(identity)
        if stored != pin:
            raise JobHold("operation already bound to another contract")

    def _record(self, identity: JobIdentity) -> tuple[ToolPin, str, str | None]:
        self._idle()
        row = self._db.execute(
            "SELECT identity,pin,state,result FROM plugin_jobs WHERE operation=?",
            (identity.operation,),
        ).fetchone()
        if row is None:
            raise JobHold("missing admission or legacy version unknown")
        try:
            recorded = JobIdentity(**json.loads(row[0]))
            pin = ToolPin(**json.loads(row[1]))
        except (TypeError, ValueError, RecursionError) as error:
            raise JobHold("malformed or legacy admission; version unknown") from error
        if recorded != identity:
            raise JobHold("authority, rule or event changed; fresh review required")
        self._check(identity, pin)
        return pin, row[2], row[3]

    @staticmethod
    def _effect_key(identity: JobIdentity, pin: ToolPin, effect: ConfirmedEffect) -> tuple:
        if (
            type(effect.receipt_id) is not str
            or not 1 <= len(effect.receipt_id.strip()) <= 160
            or type(effect.attempt) is not int
            or not 1 <= effect.attempt <= 1024
            or (effect.operation, effect.plugin_id, effect.revision)
            != (identity.operation, pin.plugin, pin.behavior)
        ):
            raise JobHold("unrelated effect receipt")
        return effect.attempt, effect.receipt_id, effect.reconciled_from_receipt_id

    def _last_attempt(self, identity: JobIdentity) -> tuple | None:
        row = self._db.execute(
            """SELECT attempt,receipt_id,parent FROM plugin_job_attempts WHERE operation=?
            ORDER BY attempt DESC LIMIT 1""",
            (identity.operation,),
        ).fetchone()
        return tuple(row) if row else None

    def _bind_attempt(
        self,
        identity: JobIdentity,
        pin: ToolPin,
        effect: ConfirmedEffect,
        retry_of: ConfirmedEffect | None,
    ) -> None:
        attempt, receipt_id, parent = self._effect_key(identity, pin, effect)
        previous = self._last_attempt(identity)
        if effect.outcome != "in_flight":
            raise JobHold("expected an in-flight service receipt")
        if retry_of is None:
            if previous is not None or attempt != 1 or parent is not None:
                raise JobHold("unexpected initial attempt")
        elif (
            previous is None
            or previous != self._effect_key(identity, pin, retry_of)
            or retry_of.outcome not in ("failed", "cancelled")
            or (attempt, parent) != (previous[0] + 1, previous[1])
        ):
            raise JobHold("retry needs the exact reconciled unsuccessful attempt")
        try:
            self._db.execute(
                "INSERT INTO plugin_job_attempts VALUES(?,?,?,?)",
                (identity.operation, attempt, receipt_id, parent),
            )
        except sqlite3.IntegrityError as error:
            raise JobHold("effect receipt already used") from error

    def _move(
        self,
        identity: JobIdentity,
        before: str,
        after: str,
        result: str | None = None,
        *,
        pin: ToolPin,
        effect: ConfirmedEffect | None = None,
        retry_of: ConfirmedEffect | None = None,
    ) -> None:
        self._idle()
        with self._db:
            changed = self._db.execute(
                """UPDATE plugin_jobs SET state=?, result=coalesce(result,?)
                                         WHERE operation=? AND state=? AND identity=? AND pin=?""",
                (
                    after,
                    result,
                    identity.operation,
                    before,
                    json.dumps(asdict(identity)),
                    json.dumps(asdict(pin)),
                ),
            ).rowcount
            if changed != 1:
                raise JobHold("job changed; inspect before continuing")
            if after == "in_doubt" and effect is not None:
                self._bind_attempt(identity, pin, effect, retry_of)
            elif after == "saved":
                expected = self._effect_key(identity, pin, effect) if effect is not None else None
                if expected != self._last_attempt(identity):
                    raise JobHold("stale result for another attempt")

    def dispatch(
        self,
        identity: JobIdentity,
        host: LocalPluginHost,
        payload: JsonObject,
        *,
        approved_tiers: frozenset[ApprovalTier],
        recheck: Callable[[], None] | None = None,
        effect: ConfirmedEffect | None = None,
        retry_of: ConfirmedEffect | None = None,
    ) -> RpcCallReceipt:
        """Bind a trusted service attempt at claim time.

        Only the effect owner may supply a pending receipt and its reconciled
        predecessor. Without a receipt, an interrupted dispatch stays held.
        """
        pin, state, _ = self._record(identity)
        if retry_of is not None and (state != "in_doubt" or effect is None):
            raise JobHold("retry requires an uncertain job and a fresh service receipt")
        if state != "admitted" and retry_of is None:
            raise JobHold(
                "reconcile unknown effect" if state == "in_doubt" else "resume finalization"
            )

        def claim(actual: ToolPin) -> None:
            if actual != pin:
                raise JobHold(f"missing pinned behavior {pin.behavior} or changed input")
            self._check(identity, pin)
            if recheck is not None:
                recheck()
            self._move(identity, state, "in_doubt", pin=pin, effect=effect, retry_of=retry_of)

        receipt = host.invoke_tool(
            pin.plugin, pin.tool, payload, approved_tiers=approved_tiers, before_dispatch=claim
        )
        self._save(identity, pin, receipt, effect)
        # Persist acceptance before enforcing delivery rights. Revocation cannot
        # make an already accepted operation eligible for another dispatch.
        self._check(identity, pin)
        return receipt

    def _save(
        self,
        identity: JobIdentity,
        pin: ToolPin,
        receipt: RpcCallReceipt,
        effect: ConfirmedEffect | None,
    ) -> None:
        self._validate(pin, receipt)
        self._move(
            identity,
            "in_doubt",
            "saved",
            json.dumps(asdict(receipt), allow_nan=False),
            pin=pin,
            effect=effect,
        )

    def reconcile(
        self,
        identity: JobIdentity,
        *,
        lookup: Callable[[JobIdentity, ToolPin], tuple[ConfirmedEffect, RpcCallReceipt | None]],
    ) -> RpcCallReceipt:
        """Recover a previously accepted result. Unknown or incomplete effects stay held."""
        pin, state, _ = self._record(identity)
        if state in ("saved", "finalized"):
            return self.replay(identity)
        if state != "in_doubt":
            raise JobHold("no uncertain effect")
        effect, result = lookup(identity, pin)
        if self._last_attempt(identity) != self._effect_key(identity, pin, effect):
            raise JobHold("unbound or stale service attempt")
        if effect.outcome != "confirmed" or result is None:
            raise JobHold("reconciliation incomplete")
        self._check(identity, pin)
        self._save(identity, pin, result, effect)
        return result

    def replay(self, identity: JobIdentity) -> RpcCallReceipt:
        """Return exact old evidence without executing any plugin code."""
        pin, state, result = self._record(identity)
        if result is None or state not in ("saved", "finalized"):
            raise JobHold(
                "reconcile unknown effect" if state == "in_doubt" else "no recorded result"
            )
        try:
            receipt = RpcCallReceipt(**json.loads(result))
            self._validate(pin, receipt)
        except (ValueError, TypeError, RecursionError) as error:
            raise JobHold("invalid recorded result") from error
        return receipt

    @staticmethod
    def _validate(pin: ToolPin, receipt: RpcCallReceipt) -> None:
        output_bytes = json.dumps(
            receipt.output,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        if (
            receipt.input_digest != pin.input_digest
            or receipt.plugin_id != pin.plugin
            or receipt.subject != f"tool:{pin.tool}"
            or hashlib.sha256(output_bytes).hexdigest() != receipt.output_digest
        ):
            raise JobHold("recorded result mismatch")

    def finalize(self, identity: JobIdentity) -> RpcCallReceipt:
        receipt = self.replay(identity)
        pin, state, _ = self._record(identity)
        if state == "saved":
            self._move(identity, "saved", "finalized", pin=pin)
        return receipt


def check_tool_limits(
    manifest: PluginManifest,
    approved_grants: frozenset[Capability],
    tool_spec: ToolContract,
    payload: JsonObject,
) -> None:
    plugin_id = manifest.id
    # Enforce narrowing policy constraints on limits/denials before calling tool handler.
    for policy in manifest.policies:
        if (
            policy.effect is PolicyEffect.DENY
            and policy.target_capability in approved_grants
            and policy.target_capability is Capability.COMPUTE_REQUEST
            and tool_spec.approval is ApprovalTier.PAID_SPEND
        ):
            raise SdkValidationError(
                SdkErrorCode.PERMISSION_DENIED,
                plugin_id,
                f"policies.{policy.id}",
                f"denied by policy constraint: {policy.reason}",
            )
        if policy.effect is not PolicyEffect.LIMIT:
            continue
        seeds, steps = payload.get("seeds"), payload.get("steps")
        for what, asked, allowed in (
            (
                "seed count exceeds",
                len(seeds) if isinstance(seeds, list) else None,
                policy.max_seeds,
            ),
            ("steps exceed", steps if isinstance(steps, int) else None, policy.max_steps),
        ):
            if asked is not None and allowed is not None and asked > allowed:
                raise SdkValidationError(
                    SdkErrorCode.PERMISSION_DENIED,
                    plugin_id,
                    f"policies.{policy.id}",
                    f"{what} policy limit {allowed}",
                    expected=allowed,
                    actual=asked,
                )
