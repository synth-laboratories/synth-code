"""SYN-6385 S2b: the host runtime broker.

The worker never touches the network. It plans one typed ``runtime_ops.Operation``; this broker
resolves identity only from the host ``RuntimeRegistry``, enforces the fixed verb -> op mapping,
ownership of resource ids and owner-effect custody, speaks the real Harbor 0.26 / Counter wire
(design 5.5), and returns a validated 5.3 ``operation_result`` dict.

Custody: mutating ops are recorded in a host SQLite ledger (0600) as claimed -> dispatched ->
receipted. A receipted effect is never re-sent (``effect: replayed``). An unreceipted one is
recovered only where the service makes that safe (Harbor submit by Idempotency-Key, Counter start
by GET of the derived rollout id); otherwise it is ``runtime_effect_in_doubt`` with zero sends.

No endpoint, credential or service text ever enters a cause, result, receipt or ledger row.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import math
import sqlite3
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Protocol
from urllib.parse import quote
from uuid import UUID

from synth_code_plugins._sdk import runtime_ops
from synth_code_plugins._sdk.backend_process import BackendRefused
from synth_code_plugins._sdk.runtime_ops import (
    Operation,
    RuntimeOpRefused,
)
from synth_code_plugins._sdk.runtime_ops import (
    RuntimeRefusalCode as Code,
)

from .limits import LIMITS
from .runtime_registry import (
    Endpoint,
    RuntimeRecord,
    RuntimeRegistry,
    open_private_sqlite,
)
from .runtime_registry import Transport as EndpointTransport

__all__ = ("HttpTransport", "Reply", "RuntimeBroker", "Transport")

HARBOR_API_VERSION = "2026-10-30"
_TIMEOUT_SECONDS = LIMITS.runtime_broker_timeout_seconds
# Live macOS (2026-12-05): a cold Harbor submit resolves its registry dataset inline and took
# longer than 5 s; a timeout there is a lost reply (recoverable, but avoidable).
_SUBMIT_TIMEOUT_SECONDS = LIMITS.runtime_broker_submit_timeout_seconds
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1"})
_EVENTS_LIMIT = LIMITS.runtime_broker_events_page
_HARBOR_PAGE_SIZE = LIMITS.runtime_broker_harbor_page_size

_CLAIMED = "claimed"
_DISPATCHED = "dispatched"
_RECEIPTED = "receipted"

# Harbor 0.26 job/rollout state -> 5.3 state; ``finished`` splits on errors (5.5).
_HARBOR_STATE = {
    "queued": "queued",
    "paused": "queued",
    "running": "running",
    "cancelling": "cancel_requested",
    "cancelled": "cancelled",
}


class Reply:
    """One HTTP reply: status and at most ``MAX_REPLY_BYTES`` of body."""

    __slots__ = ("body", "status")

    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self.body = body


class Transport(Protocol):
    def send(
        self,
        endpoint: Endpoint,
        method: str,
        path: str,
        headers: Mapping[str, str],
        body: bytes | None,
        *,
        stage: str,
    ) -> Reply: ...


class HttpTransport:
    """stdlib http.client: no proxy env, no redirects, literal loopback, 5 s, 256 KiB cap."""

    def send(
        self,
        endpoint: Endpoint,
        method: str,
        path: str,
        headers: Mapping[str, str],
        body: bytes | None,
        *,
        stage: str,
    ) -> Reply:
        # Only literal-loopback TCP: neither Harbor 0.26 nor Counter serves AF_UNIX.
        if (
            endpoint.transport is not EndpointTransport.LOOPBACK_HTTP
            or endpoint.host not in _LOOPBACK_HOSTS
            or not endpoint.port
        ):
            raise RuntimeOpRefused(Code.IDENTITY_FORGED, stage, "endpoint_not_loopback")
        timeout = _SUBMIT_TIMEOUT_SECONDS if stage == "harbor.submit" else _TIMEOUT_SECONDS
        connection = http.client.HTTPConnection(endpoint.host, endpoint.port, timeout=timeout)
        try:
            connection.request(method, path, body=body, headers=dict(headers))
            response = connection.getresponse()
            data = response.read(runtime_ops.MAX_REPLY_BYTES + 1)
            status = response.status
        except (OSError, http.client.HTTPException):
            raise RuntimeOpRefused(Code.UNAVAILABLE, stage, "transport") from None
        finally:
            connection.close()
        if len(data) > runtime_ops.MAX_REPLY_BYTES:
            raise RuntimeOpRefused(Code.REPLY_TOO_LARGE, stage, "reply_exceeds_cap")
        return Reply(status, data)


_LEDGER_SCHEMA = """
CREATE TABLE IF NOT EXISTS effects (
    effect TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    op TEXT NOT NULL,
    state TEXT NOT NULL,
    receipt TEXT,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS resources (
    runtime_id TEXT NOT NULL,
    scope TEXT NOT NULL,
    pack TEXT NOT NULL,
    resource_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (runtime_id, scope, pack, resource_id)
);
"""


def _digest(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()


def derived_rollout_id(runtime_id: str, scope: str, effect: str) -> str:
    return "sc-" + _digest("rollout", runtime_id, scope, effect)[:40]


def derived_job_name(runtime_id: str, scope: str, effect: str) -> str:
    return "sc-" + _digest("job_name", runtime_id, scope, effect)[:40]


def derived_idempotency_key(runtime_id: str, scope: str, effect: str) -> str:
    return "sc-" + _digest("idempotency", runtime_id, scope, effect)[:60]


class _Ledger:
    def __init__(self, path: Path) -> None:
        self.path = path

    def connect(self, stage: str) -> sqlite3.Connection:
        # C4: private root/parent checks and no check-then-reopen gap live in the registry.
        try:
            # Creating a missing parent 0700 is safe; open_private_sqlite then verifies it.
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            return open_private_sqlite(
                self.path, stage, schema=_LEDGER_SCHEMA, isolation_level=None
            )
        except BackendRefused:
            raise RuntimeOpRefused(Code.LEDGER_UNAVAILABLE, stage, "ledger") from None
        except (OSError, sqlite3.Error):
            raise RuntimeOpRefused(Code.LEDGER_UNAVAILABLE, stage, "ledger") from None

    def run(self, stage: str, sql: str, args: tuple = ()) -> list[tuple]:
        db = self.connect(stage)
        try:
            return db.execute(sql, args).fetchall()
        except sqlite3.Error:
            raise RuntimeOpRefused(Code.LEDGER_UNAVAILABLE, stage, "ledger") from None
        finally:
            db.close()

    def effect(self, stage: str, effect: str) -> tuple | None:
        rows = self.run(
            stage,
            "SELECT fingerprint, state, receipt FROM effects WHERE effect=?",
            (effect,),
        )
        return rows[0] if rows else None

    def claim(self, stage: str, effect: str, fingerprint: str, op: str) -> bool:
        db = self.connect(stage)
        try:
            cursor = db.execute(
                "INSERT OR IGNORE INTO effects VALUES (?,?,?,?,NULL,?)",
                (effect, fingerprint, op, _CLAIMED, time.time()),
            )
            return cursor.rowcount == 1
        except sqlite3.Error:
            raise RuntimeOpRefused(Code.LEDGER_UNAVAILABLE, stage, "ledger") from None
        finally:
            db.close()

    def set_state(self, stage: str, effect: str, state: str, receipt: str | None) -> None:
        self.run(
            stage,
            "UPDATE effects SET state=?, receipt=?, updated_at=? WHERE effect=?",
            (state, receipt, time.time(), effect),
        )

    def release(self, stage: str, effect: str) -> None:
        self.run(stage, "DELETE FROM effects WHERE effect=? AND receipt IS NULL", (effect,))

    def own(self, stage: str, record: RuntimeRecord, pack: str, resource_id: str) -> None:
        self.run(
            stage,
            "INSERT OR IGNORE INTO resources VALUES (?,?,?,?,?)",
            (record.runtime_id, record.scope, pack, resource_id, time.time()),
        )

    def owns(self, stage: str, record: RuntimeRecord, pack: str, resource_id: str) -> bool:
        return bool(
            self.run(
                stage,
                "SELECT 1 FROM resources WHERE runtime_id=? AND scope=? AND pack=?"
                " AND resource_id=?",
                (record.runtime_id, record.scope, pack, resource_id),
            )
        )


def _json_object(reply: Reply, stage: str) -> dict:
    try:
        value = json.loads(reply.body)
    except (ValueError, UnicodeDecodeError, RecursionError):
        # json.JSONDecodeError is a ValueError; deep nesting raises RecursionError.
        raise RuntimeOpRefused(Code.REPLY_INVALID, stage, "reply_not_json") from None
    if type(value) is not dict:
        raise RuntimeOpRefused(Code.REPLY_INVALID, stage, "reply_not_object")
    return value


def _check_status(reply: Reply, stage: str) -> None:
    if 200 <= reply.status < 300:
        return
    if reply.status in (401, 403):
        raise RuntimeOpRefused(Code.UNAUTHORIZED, stage, f"http_{reply.status}")
    if reply.status == 404:
        raise RuntimeOpRefused(Code.NOT_FOUND, stage, "http_404")
    raise RuntimeOpRefused(Code.REFUSED, stage, f"http_{reply.status}")


def _int(value: object, stage: str, where: str) -> int:
    if type(value) is not int or value < 0:
        raise RuntimeOpRefused(Code.REPLY_INVALID, stage, f"{where}_not_count")
    return value


def _service_job(value: object, stage: str) -> UUID:
    if type(value) is str:
        try:
            parsed = UUID(value)
        except ValueError:
            pass
        else:
            if str(parsed) == value:
                return parsed
    raise RuntimeOpRefused(Code.REPLY_INVALID, stage, "service_job_id")


def harbor_job_value(detail: object, stage: str, rows: list[dict]) -> dict:
    """Map a Harbor 0.26 ``JobDetail`` into the 5.3 ``{job, state, counts}`` value."""
    if type(detail) is not dict or type(detail.get("rollouts")) is not dict:
        raise RuntimeOpRefused(Code.REPLY_INVALID, stage, "job_detail_shape")
    rollouts = detail["rollouts"]
    n = {
        key: _int(rollouts.get(key, 0), stage, key)
        for key in (
            "n_total",
            "n_queued",
            "n_running",
            "n_paused",
            "n_cancelling",
            "n_cancelled",
            "n_finished",
        )
    }
    total = n["n_total"]
    finished = n["n_finished"]
    # Errored rollouts are a subset of finished ones: split, never overlap (C3).
    errored = min(sum(row["state"] == "failed" for row in rows), finished)
    completed = finished - errored
    state = detail.get("state")
    if state == "finished":
        mapped = "failed" if errored > 0 else "succeeded"
    elif type(state) is str and state in _HARBOR_STATE:
        mapped = _HARBOR_STATE[state]
    else:
        raise RuntimeOpRefused(Code.REPLY_INVALID, stage, "job_state_unknown")
    return {
        "job": _service_job(detail.get("id"), stage).hex,
        "state": mapped,
        "counts": {
            "total": total,
            "completed": completed,
            "errored": errored,
            "cancelled": n["n_cancelled"],
            "running": n["n_running"] + n["n_cancelling"],
            "pending": n["n_queued"] + n["n_paused"],
        },
    }


def _harbor_rollout(item: object, stage: str) -> dict:
    if type(item) is not dict:
        raise RuntimeOpRefused(Code.REPLY_INVALID, stage, "rollout_shape")
    state = item.get("state")
    if state == "finished":
        mapped = "failed" if item.get("error_type") else "succeeded"
    elif type(state) is str and state in _HARBOR_STATE:
        mapped = _HARBOR_STATE[state]
    else:
        raise RuntimeOpRefused(Code.REPLY_INVALID, stage, "rollout_state_unknown")
    trial = item.get("name") or item.get("id")
    out: dict = {"trial": trial, "state": mapped}
    rewards = item.get("rewards")
    if type(rewards) is dict:
        numbers = [
            v for v in rewards.values() if type(v) is int or (type(v) is float and not math.isnan(v))
        ]
        reward = rewards.get("reward")
        if type(reward) in (int, float):
            out["reward"] = reward
        elif len(numbers) == 1:
            out["reward"] = numbers[0]
    return out


class RuntimeBroker:
    """Host-side executor of one planned operation per dispatch."""

    def __init__(
        self,
        registry: RuntimeRegistry,
        ledger_path: Path,
        *,
        transport: Transport | None = None,
    ) -> None:
        self._registry = registry
        self._ledger = _Ledger(Path(ledger_path))
        self._transport: Transport = transport or HttpTransport()

    # -- public -------------------------------------------------------------------------------

    def execute(
        self,
        *,
        scope: str,
        pack: str,
        pack_digest: str,
        verb: str,
        operation: Operation,
        owner_effect: str | None,
        approved_arguments: Mapping[str, object] | None,
    ) -> dict:
        """Run one op; return a 5.3 ``operation_result`` validated by ``parse_operation_result``.

        ``approved_arguments`` are the verb arguments of the owner-approved (or, for reads, the
        requested) call. They alone determine the operation: a planned operation whose
        canonical form differs is refused ``runtime_op_invalid`` before any send.

        Op-level refusals come back as ``status: refused`` results. Registry refusals
        (``runtime_unregistered`` / ``runtime_revoked``) and ledger failures raise.
        """
        try:
            # Re-validate the whole op (closed args, forbidden identity fields, verb mapping).
            op = runtime_ops.parse_operation(operation.to_json(), pack=pack, verb=verb)
        except RuntimeOpRefused as refusal:
            if operation.op not in runtime_ops.OPS:
                raise
            return self._refused(operation, refusal.refusal_code)
        bound = self._bound_to_approval(op, approved_arguments)
        if bound is not None:
            return self._refused(op, bound)
        record = self._registry.resolve(scope, pack, pack_digest, stage=op.op)
        if record.pack != pack or record.scope != scope:
            return self._refused(op, Code.IDENTITY_FORGED)
        try:
            return self._validated(self._execute(record, pack, op, owner_effect), op)
        except RuntimeOpRefused as refusal:
            if refusal.refusal_code is Code.LEDGER_UNAVAILABLE:
                raise
            return self._refused(op, refusal.refusal_code)

    @staticmethod
    def _bound_to_approval(
        op: Operation, approved_arguments: Mapping[str, object] | None
    ) -> Code | None:
        """None when ``op`` is exactly the op the approved arguments determine (C1)."""
        if approved_arguments is None:
            return Code.APPROVAL_REQUIRED if op.spec.effectful else Code.OP_INVALID
        try:
            expected = runtime_ops.parse_operation(
                {"op": op.op, "args": dict(approved_arguments)}
            )
        except RuntimeOpRefused:
            return Code.OP_INVALID
        if runtime_ops.canonical_json(expected.to_json()) != runtime_ops.canonical_json(
            op.to_json()
        ):
            return Code.OP_INVALID
        return None

    # -- dispatch ------------------------------------------------------------------------------

    def _execute(
        self, record: RuntimeRecord, pack: str, op: Operation, owner_effect: str | None
    ) -> dict:
        spec = op.spec
        stage = op.op
        for name in ("rollout_id", "job"):
            if name in op.args and not self._ledger.owns(
                stage, record, pack, str(op.args[name])
            ):
                raise RuntimeOpRefused(Code.RESOURCE_NOT_OWNED, stage, "resource_not_owned")
        if not spec.effectful:
            return self._read(record, op)
        if not isinstance(owner_effect, str) or not owner_effect or len(owner_effect) > 512:
            raise RuntimeOpRefused(Code.APPROVAL_REQUIRED, stage, "owner_effect_missing")
        fingerprint = _digest(
            "fingerprint",
            record.runtime_id,
            record.scope,
            pack,
            record.pack_digest,
            runtime_ops.canonical_json(op.to_json()).decode(),
        )
        existing = self._ledger.effect(stage, owner_effect)
        if existing is not None:
            return self._resume(record, pack, op, owner_effect, fingerprint, existing)
        if op.op == "counter.fork":
            self._check_fork(record)
        if not self._ledger.claim(stage, owner_effect, fingerprint, op.op):
            existing = self._ledger.effect(stage, owner_effect)
            if existing is None:
                raise RuntimeOpRefused(Code.LEDGER_UNAVAILABLE, stage, "claim_lost")
            return self._resume(record, pack, op, owner_effect, fingerprint, existing)
        self._ledger.set_state(stage, owner_effect, _DISPATCHED, None)
        try:
            raw = self._mutate(record, op, owner_effect)
        except RuntimeOpRefused as refusal:
            # A definitive 4xx answer means nothing was applied: free the effect.
            if refusal.refusal_code in (Code.REFUSED, Code.NOT_FOUND, Code.UNAUTHORIZED) and (
                refusal.payload().get("cause", "").startswith("http_4")
            ):
                self._ledger.release(stage, owner_effect)
            raise
        return self._receipt(record, pack, op, owner_effect, raw, "receipted")

    def _resume(
        self,
        record: RuntimeRecord,
        pack: str,
        op: Operation,
        effect: str,
        fingerprint: str,
        existing: tuple,
    ) -> dict:
        stage = op.op
        stored_fingerprint, state, receipt = existing
        if stored_fingerprint != fingerprint:
            raise RuntimeOpRefused(Code.EFFECT_CONFLICT, stage, "fingerprint_differs")
        if state == _RECEIPTED and receipt:
            return {**json.loads(receipt), "effect": "replayed"}
        # Claimed or dispatched with no receipt: recover only where the service makes it safe.
        try:
            if op.op == "harbor.submit":
                raw = self._mutate(record, op, effect, recovering=True)
            elif op.op == "counter.start":
                rollout_id = derived_rollout_id(record.runtime_id, record.scope, effect)
                raw = self._counter_rollout(record, op, "GET", rollout_id, None, rollout_id)
            else:
                raise RuntimeOpRefused(Code.EFFECT_IN_DOUBT, stage, "no_verifiable_receipt")
        except RuntimeOpRefused as refusal:
            if refusal.refusal_code in (Code.EFFECT_IN_DOUBT, Code.IDENTITY_FORGED):
                raise
            raise RuntimeOpRefused(Code.EFFECT_IN_DOUBT, stage, "recovery_failed") from None
        return self._receipt(record, pack, op, effect, raw, "replayed")

    def _receipt(
        self,
        record: RuntimeRecord,
        pack: str,
        op: Operation,
        effect: str,
        raw: dict,
        kind: str,
    ) -> dict:
        result = {**raw, "effect": "receipted"}
        self._validated(result, op)
        resource = result.get("resource")
        if isinstance(resource, dict):
            self._ledger.own(op.op, record, pack, resource["id"])
        self._ledger.set_state(
            op.op, effect, _RECEIPTED, runtime_ops.canonical_json(result).decode()
        )
        return {**result, "effect": kind}

    # -- wire ----------------------------------------------------------------------------------

    def _headers(self, record: RuntimeRecord, extra: Mapping[str, str] = {}) -> dict:
        headers = {"Accept": "application/json", **extra}
        if record.kind.value == "harbor":
            headers["Harbor-API-Version"] = HARBOR_API_VERSION
            credential = self._registry.credential(record)
            if credential:
                headers["Authorization"] = f"Bearer {credential.strip()}"
        return headers

    def _send(
        self,
        record: RuntimeRecord,
        stage: str,
        method: str,
        path: str,
        body: object | None = None,
        extra: Mapping[str, str] = {},
    ) -> Reply:
        payload = None
        headers = self._headers(record, extra)
        if body is not None:
            payload = runtime_ops.canonical_json(body)
            headers["Content-Type"] = "application/json"
        return self._transport.send(
            record.endpoint, method, path, headers, payload, stage=stage
        )

    def _call(
        self,
        record: RuntimeRecord,
        stage: str,
        method: str,
        path: str,
        body: object | None = None,
    ) -> dict:
        reply = self._send(record, stage, method, path, body)
        _check_status(reply, stage)
        return _json_object(reply, stage)

    def _read(self, record: RuntimeRecord, op: Operation) -> dict:
        args = op.args
        if op.op == "counter.get":
            rid = str(args["rollout_id"])
            return {**self._counter_rollout(record, op, "GET", rid, None, rid), "effect": "none"}
        if op.op == "counter.events":
            return self._counter_events(record, op)
        if op.op == "counter.checkpoints":
            return self._counter_checkpoints(record, op)
        job = str(args["job"])
        value, rows = self._harbor_snapshot(record, op.op, job)
        if op.op == "harbor.get":
            return self._harbor_result(op.op, job, value, "none")
        return {
            "op": op.op,
            "status": "ok",
            "effect": "none",
            "resource": {"kind": "job", "id": job},
            "value": {
                "job": job,
                "rollouts": rows,
                "counts": value["counts"],
            },
        }

    def _mutate(
        self, record: RuntimeRecord, op: Operation, effect: str, *, recovering: bool = False
    ) -> dict:
        args = op.args
        stage = op.op
        if op.op == "counter.start":
            rid = derived_rollout_id(record.runtime_id, record.scope, effect)
            body: dict = {
                "rollout_id": rid,
                "trace_correlation_id": rid,
                "submission_mode": "async",
                "task_instance_id": args["task_instance_id"],
                "telemetry": {"enabled": True, "transport": "poll", "retention": "run"},
            }
            if "seed" in args:
                body["seed"] = args["seed"]
            return self._counter_rollout(record, op, "POST", "", body, rid)
        if op.op == "counter.terminate":
            rid = str(args["rollout_id"])
            return self._counter_rollout(record, op, "POST", rid, {}, rid, suffix="/terminate")
        if op.op == "counter.fork":
            source = str(args["rollout_id"])
            target = derived_rollout_id(record.runtime_id, record.scope, effect)
            body = {
                "checkpoint_id": args["checkpoint_id"],
                "target_rollout_id": target,
                "submission_mode": "async",
            }
            return self._counter_rollout(record, op, "POST", source, body, target, suffix="/fork")
        if op.op == "harbor.submit":
            return self._harbor_submit(record, op, effect, recovering=recovering)
        job = str(args["job"])
        self._call(record, stage, "POST", f"/jobs/{UUID(hex=job)}/cancel", {"force": True})
        return self._harbor_result(stage, job, self._harbor_get(record, stage, job), "receipted")

    def _check_fork(self, record: RuntimeRecord) -> None:
        stage = "counter.fork"
        meta = self._call(record, stage, "GET", "/metadata")
        caps = meta.get("capabilities")
        if (
            type(caps) is not dict
            or caps.get("true_environment_snapshot") is not True
            or caps.get("supports_branching") is not True
            or caps.get("resume_semantics") != "true_environment_snapshot"
        ):
            raise RuntimeOpRefused(Code.FORK_UNSUPPORTED, stage, "no_true_snapshot")

    def _counter_rollout(
        self,
        record: RuntimeRecord,
        op: Operation,
        method: str,
        path_id: str,
        body: object | None,
        rollout_id: str,
        *,
        suffix: str = "",
    ) -> dict:
        path = "/rollouts" + (f"/{quote(path_id)}" if path_id else "") + suffix
        reply = self._call(record, op.op, method, path, body)
        reported = reply.get("rollout_id", rollout_id)
        if reported != rollout_id:
            raise RuntimeOpRefused(Code.REPLY_INVALID, op.op, "rollout_id_mismatch")
        job_id = runtime_ops.rollout_job_id(rollout_id)
        return {
            "op": op.op,
            "status": "ok",
            "effect": "receipted",
            "resource": {"kind": "rollout", "id": rollout_id, "job_id": job_id},
            "value": {"rollout_id": rollout_id, "job_id": job_id, "status": reply.get("status")},
        }

    def _counter_events(self, record: RuntimeRecord, op: Operation) -> dict:
        rid = str(op.args["rollout_id"])
        after = int(op.args.get("after", 0))  # type: ignore[arg-type]
        reply = self._call(
            record,
            op.op,
            "GET",
            f"/rollouts/{quote(rid)}/events?after={after}&limit={_EVENTS_LIMIT}",
        )
        cursor = reply.get("cursor")
        events = reply.get("events")
        if type(cursor) is not dict or type(events) is not list:
            raise RuntimeOpRefused(Code.REPLY_INVALID, op.op, "events_shape")
        mapped = []
        for event in events:
            if type(event) is not dict:
                raise RuntimeOpRefused(Code.REPLY_INVALID, op.op, "event_shape")
            mapped.append({"sequence": event.get("sequence"), "kind": event.get("kind")})
        return {
            "op": op.op,
            "status": "ok",
            "effect": "none",
            "value": {
                "rollout_id": rid,
                "events": mapped,
                "next": cursor.get("next"),
                "has_more": cursor.get("has_more"),
            },
        }

    def _counter_checkpoints(self, record: RuntimeRecord, op: Operation) -> dict:
        rid = str(op.args["rollout_id"])
        reply = self._call(record, op.op, "GET", f"/rollouts/{quote(rid)}/checkpoints")
        rows = reply.get("checkpoints")
        if reply.get("rollout_id", rid) != rid:
            raise RuntimeOpRefused(Code.REPLY_INVALID, op.op, "rollout_id_mismatch")
        if type(rows) is not list:
            raise RuntimeOpRefused(Code.REPLY_INVALID, op.op, "checkpoints_shape")
        ids = []
        for row in rows:
            if type(row) is not dict:
                raise RuntimeOpRefused(Code.REPLY_INVALID, op.op, "checkpoint_shape")
            # Only restorable checkpoints can seed a fork.
            if row.get("restore_eligible") is True:
                ids.append(row.get("checkpoint_id"))
        return {
            "op": op.op,
            "status": "ok",
            "effect": "none",
            # Newest last on the wire; keep the newest within the contract cap.
            "value": {"rollout_id": rid, "checkpoints": ids[-runtime_ops.MAX_CHECKPOINTS :]},
        }

    def _harbor_snapshot(
        self, record: RuntimeRecord, stage: str, job: str, *, expected_name: str | None = None
    ) -> tuple[dict, list]:
        wire_id = str(UUID(hex=job))
        reply = self._call(record, stage, "GET", f"/jobs/{wire_id}")
        detail = reply.get("job")
        if type(detail) is not dict or detail.get("id") != wire_id:
            raise RuntimeOpRefused(Code.REPLY_INVALID, stage, "job_id_mismatch")
        if expected_name is not None and detail.get("name") != expected_name:
            # The service named a job this effect did not create: never record it owned (C2).
            raise RuntimeOpRefused(Code.IDENTITY_FORGED, stage, "job_name_mismatch")
        listing = self._call(record, stage, "GET", f"/rollouts?job_ids={wire_id}&page_size={_HARBOR_PAGE_SIZE}")
        items = listing.get("items")
        if type(items) is not list or len(items) > _HARBOR_PAGE_SIZE or listing.get("next_page_token"):
            raise RuntimeOpRefused(Code.REPLY_INVALID, stage, "rollouts_items")
        seen = set()
        rows = []
        for item in items:
            if type(item) is not dict or item.get("job_id") != wire_id:
                raise RuntimeOpRefused(Code.REPLY_INVALID, stage, "rollout_job_mismatch")
            identity = item.get("id")
            if type(identity) is not str or not identity or identity in seen:
                raise RuntimeOpRefused(Code.REPLY_INVALID, stage, "rollout_identity")
            seen.add(identity)
            rows.append(_harbor_rollout(item, stage))
        return harbor_job_value(detail, stage, rows), rows

    def _harbor_get(
        self, record: RuntimeRecord, stage: str, job: str, *, expected_name: str | None = None
    ) -> dict:
        value, _ = self._harbor_snapshot(record, stage, job, expected_name=expected_name)
        return value

    def _harbor_result(self, stage: str, job: str, value: dict, effect: str) -> dict:
        return {
            "op": stage,
            "status": "ok",
            "effect": effect,
            "resource": {"kind": "job", "id": job},
            "value": value,
        }

    def _harbor_submit(
        self, record: RuntimeRecord, op: Operation, effect: str, *, recovering: bool
    ) -> dict:
        stage = op.op
        args = op.args
        # Harbor 0.26 ``DatasetConfig`` has separate ``name`` and ``version`` fields; the arg
        # regex guarantees exactly one ``@`` (live-verified: dry run admits this shape).
        name, version = str(args["dataset"]).split("@", 1)
        job_name = derived_job_name(record.runtime_id, record.scope, effect)
        body = {
            "config": {
                "job_name": job_name,
                "datasets": [{"name": name, "version": version, "n_tasks": args["tasks"]}],
                "agents": [{"name": args["agent"]}],
                "environment": {"type": "docker"},
            }
        }
        key = derived_idempotency_key(record.runtime_id, record.scope, effect)
        reply = self._send(
            record, stage, "POST", "/jobs/submit", body, {"Idempotency-Key": key}
        )
        if reply.status == 409 and recovering:
            payload = _json_object(reply, stage)
        else:
            _check_status(reply, stage)
            payload = _json_object(reply, stage)
        job = payload.get("job_id")
        if type(job) is not str:
            raise RuntimeOpRefused(Code.REPLY_INVALID, stage, "job_id_missing")
        job = _service_job(job, stage).hex
        if reply.status == 409:
            # A 409 names the job only by its body; confirm by name before owning it (C2).
            self._harbor_confirm_named(record, stage, job, job_name)
        value = self._harbor_get(record, stage, job, expected_name=job_name)
        return self._harbor_result(stage, job, value, "receipted")

    def _harbor_confirm_named(
        self, record: RuntimeRecord, stage: str, job: str, job_name: str
    ) -> None:
        """Design 5.5: exactly one job carries the derived name, and it is the 409's job."""
        listing = self._call(
            record, stage, "GET", f"/jobs?name={job_name}&page_size={_HARBOR_PAGE_SIZE}"
        )
        items = listing.get("items")
        if type(items) is not list or len(items) > _HARBOR_PAGE_SIZE:
            raise RuntimeOpRefused(Code.REPLY_INVALID, stage, "jobs_items")
        named = [row for row in items if type(row) is dict and row.get("name") == job_name]
        if (
            len(named) != 1
            or listing.get("next_page_token")
            or named[0].get("id") != str(UUID(hex=job))
        ):
            raise RuntimeOpRefused(Code.IDENTITY_FORGED, stage, "job_name_cross_check")

    # -- results -------------------------------------------------------------------------------

    @staticmethod
    def _validated(result: dict, op: Operation) -> dict:
        runtime_ops.parse_operation_result(result, op)
        return result

    @staticmethod
    def _refused(op: Operation, code: Code) -> dict:
        result = {"op": op.op, "status": "refused", "code": code.value, "stage": op.op}
        runtime_ops.parse_operation_result(result, op)
        return result
