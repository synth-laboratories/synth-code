"""Resumable Temper DAG runner with branch isolation and receipt-backed recovery (SUB-640)."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from .dag_spec import (
    DagEdge,
    DagNodeSpec,
    DagResourceLimits,
    DagRunStatus,
    DagSpec,
    DagValidationReport,
    NodeResourceLimits,
    NodeStatus,
    PortSpec,
    ValueType,
    matches_value_type,
    validate_dag_spec,
)
from .errors import (
    TEMPER_LIMITS,
    TemperDagError,
    TemperValidationError,
    freeze_json_value,
    normalize_enum,
    sha256_digest,
    thaw_json_value,
    validate_non_empty_text,
    validate_non_negative_int,
    validate_positive_int,
    validate_semantic_id,
    validate_sha256,
    validate_timestamp_ms,
)

__all__ = [
    "DagEdge",
    "DagNodeSpec",
    "DagResourceLimits",
    "DagRunStatus",
    "DagRunner",
    "DagSpec",
    "DagValidationReport",
    "NodeExecutionResult",
    "NodeReceipt",
    "NodeResourceLimits",
    "NodeStatus",
    "PortSpec",
    "RecoveryReport",
    "ValueType",
    "validate_dag_spec",
]


@dataclass(frozen=True, slots=True)
class NodeExecutionResult:
    """Result returned by a node executor callback."""

    succeeded: bool
    outputs: Mapping[str, Any] = field(default_factory=dict)
    error_code: str | None = None
    error_detail: str | None = None
    retryable: bool = True

    def __post_init__(self) -> None:
        if type(self.succeeded) is not bool:
            raise TemperValidationError("invalid_succeeded", "validation", "succeeded must be bool.")
        if type(self.retryable) is not bool:
            raise TemperValidationError("invalid_retryable", "validation", "retryable must be bool.")
        if not isinstance(self.outputs, Mapping):
            raise TemperValidationError("invalid_outputs", "validation", "outputs must be mapping.")
        object.__setattr__(self, "outputs", freeze_json_value(self.outputs, field_name="outputs"))
        if not self.succeeded:
            object.__setattr__(
                self,
                "error_code",
                validate_semantic_id(self.error_code or "node_execution_failed", "error_code"),
            )
            object.__setattr__(
                self,
                "error_detail",
                validate_non_empty_text(
                    self.error_detail or "Node execution failed.", "error_detail"
                ),
            )


@dataclass(frozen=True, slots=True)
class NodeReceipt:
    """Durable execution receipt binding a node attempt to its exact hashed outputs."""

    receipt_id: str
    run_id: str
    dag_id: str
    node_id: str
    attempt: int
    status: NodeStatus
    outputs: Mapping[str, Any]
    output_digest: str
    started_at_ms: int
    finished_at_ms: int
    error_code: str | None = None
    error_detail: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "receipt_id", validate_semantic_id(self.receipt_id, "receipt_id"))
        object.__setattr__(self, "run_id", validate_semantic_id(self.run_id, "run_id"))
        object.__setattr__(self, "dag_id", validate_semantic_id(self.dag_id, "dag_id"))
        object.__setattr__(self, "node_id", validate_semantic_id(self.node_id, "node_id"))
        object.__setattr__(self, "attempt", validate_positive_int(self.attempt, "attempt"))
        object.__setattr__(self, "status", normalize_enum(self.status, NodeStatus, "status"))
        object.__setattr__(self, "outputs", freeze_json_value(self.outputs, field_name="outputs"))
        object.__setattr__(
            self, "output_digest", validate_sha256(self.output_digest, "output_digest")
        )
        object.__setattr__(
            self, "started_at_ms", validate_timestamp_ms(self.started_at_ms, "started_at_ms")
        )
        object.__setattr__(
            self, "finished_at_ms", validate_timestamp_ms(self.finished_at_ms, "finished_at_ms")
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "run_id": self.run_id,
            "dag_id": self.dag_id,
            "node_id": self.node_id,
            "attempt": self.attempt,
            "status": self.status.value,
            "outputs": thaw_json_value(self.outputs),
            "output_digest": self.output_digest,
            "started_at_ms": self.started_at_ms,
            "finished_at_ms": self.finished_at_ms,
            "error_code": self.error_code,
            "error_detail": self.error_detail,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> NodeReceipt:
        return cls(
            receipt_id=raw["receipt_id"],
            run_id=raw["run_id"],
            dag_id=raw["dag_id"],
            node_id=raw["node_id"],
            attempt=raw["attempt"],
            status=raw["status"],
            outputs=raw.get("outputs", {}),
            output_digest=raw["output_digest"],
            started_at_ms=raw["started_at_ms"],
            finished_at_ms=raw["finished_at_ms"],
            error_code=raw.get("error_code"),
            error_detail=raw.get("error_detail"),
        )


@dataclass(frozen=True, slots=True)
class RecoveryReport:
    """Summary of receipt-backed recovery showing exactly which nodes were skipped vs resumed."""

    run_id: str
    dag_id: str
    skipped_succeeded_nodes: tuple[str, ...]
    resumed_pending_nodes: tuple[str, ...]
    failed_nodes: tuple[str, ...]
    held_nodes: tuple[str, ...]


NodeExecutor = Callable[[DagNodeSpec, Mapping[str, Any], int], NodeExecutionResult]


class DagRunner:
    """Resumable DAG execution engine isolating failed prerequisites from independent branches."""

    def __init__(
        self,
        spec: DagSpec,
        *,
        run_id: str,
        initial_inputs: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> None:
        self._validation = validate_dag_spec(spec)
        self._spec = spec
        self._run_id = validate_semantic_id(run_id, "run_id")
        self._nodes_by_id: dict[str, DagNodeSpec] = {n.node_id: n for n in spec.nodes}
        self._edges_by_target: dict[str, list[DagEdge]] = {n.node_id: [] for n in spec.nodes}
        for edge in spec.edges:
            self._edges_by_target[edge.to_node].append(edge)
        self._initial_inputs: dict[str, Mapping[str, Any]] = {
            validate_semantic_id(nid, "initial_inputs.node_id"): freeze_json_value(
                vals, field_name=f"initial_inputs.{nid}"
            )
            for nid, vals in (initial_inputs or {}).items()
        }
        self._status = DagRunStatus.PENDING
        self._node_status: dict[str, NodeStatus] = {
            nid: NodeStatus.PENDING for nid in self._validation.topological_order
        }
        self._attempts: dict[str, int] = {nid: 0 for nid in self._validation.topological_order}
        self._attempt_allowances: dict[str, int] = {
            n.node_id: n.resources.max_attempts for n in spec.nodes
        }
        self._total_attempts = 0
        self._receipts: dict[str, list[NodeReceipt]] = {
            nid: [] for nid in self._validation.topological_order
        }
        self._succeeded_receipt: dict[str, NodeReceipt] = {}
        self._held_by: dict[str, tuple[str, ...]] = {}
        self._pause_reason: str | None = None
        self._cancel_reason: str | None = None

    @property
    def spec(self) -> DagSpec:
        return self._spec

    @property
    def run_id(self) -> str:
        return self._run_id

    @property
    def status(self) -> DagRunStatus:
        return self._status

    @property
    def node_statuses(self) -> Mapping[str, NodeStatus]:
        return MappingProxyType(dict(self._node_status))

    @property
    def held_by(self) -> Mapping[str, tuple[str, ...]]:
        return MappingProxyType(dict(self._held_by))

    @property
    def total_attempts(self) -> int:
        return self._total_attempts

    def receipt_for(self, node_id: str) -> NodeReceipt | None:
        return self._succeeded_receipt.get(node_id)

    def all_receipts(self) -> tuple[NodeReceipt, ...]:
        combined: list[NodeReceipt] = []
        for nid in self._validation.topological_order:
            combined.extend(self._receipts[nid])
        return tuple(combined)

    def _descendants(self, node_id: str) -> tuple[str, ...]:
        seen: set[str] = set()
        queue: deque[str] = deque(self._validation.dependents[node_id])
        while queue:
            cur = queue.popleft()
            if cur not in seen:
                seen.add(cur)
                for nxt in self._validation.dependents[cur]:
                    if nxt not in seen:
                        queue.append(nxt)
        return tuple(nid for nid in self._validation.topological_order if nid in seen)

    def _hold_downstream(self, failed_node_id: str) -> None:
        for downstream_id in self._descendants(failed_node_id):
            if self._node_status[downstream_id] in {NodeStatus.PENDING, NodeStatus.HELD}:
                self._node_status[downstream_id] = NodeStatus.HELD
                existing = set(self._held_by.get(downstream_id, ()))
                existing.add(failed_node_id)
                self._held_by[downstream_id] = tuple(sorted(existing))

    def _resolve_node_inputs(self, node_id: str) -> dict[str, Any]:
        node = self._nodes_by_id[node_id]
        resolved: dict[str, Any] = dict(thaw_json_value(self._initial_inputs.get(node_id, {})))
        for edge in self._edges_by_target[node_id]:
            upstream = self._succeeded_receipt.get(edge.from_node)
            if upstream is None:
                raise TemperDagError(
                    "missing_upstream_receipt",
                    "execution",
                    f"Node {node_id!r} requires committed output from {edge.from_node!r}.",
                )
            if edge.from_output not in upstream.outputs:
                raise TemperDagError(
                    "missing_upstream_output",
                    "execution",
                    f"Upstream node {edge.from_node!r} receipt lacks output {edge.from_output!r}.",
                )
            resolved[edge.to_input] = thaw_json_value(upstream.outputs[edge.from_output])
        for port in node.inputs:
            if port.name in resolved:
                if not matches_value_type(resolved[port.name], port.value_type):
                    raise TemperDagError(
                        "input_type_mismatch",
                        "execution",
                        f"Node {node_id!r} input {port.name!r} expected {port.value_type.value}.",
                    )
            elif port.required:
                raise TemperDagError(
                    "missing_required_input",
                    "execution",
                    f"Node {node_id!r} is missing required input {port.name!r}.",
                )
        return resolved

    def _validate_node_outputs(self, node: DagNodeSpec, outputs: Mapping[str, Any]) -> None:
        for port in node.outputs:
            if port.name not in outputs:
                if port.required:
                    raise TemperDagError(
                        "missing_required_output",
                        "execution",
                        f"Node {node.node_id!r} did not emit required output {port.name!r}.",
                    )
                continue
            if not matches_value_type(outputs[port.name], port.value_type):
                raise TemperDagError(
                    "output_type_mismatch",
                    "execution",
                    f"Node {node.node_id!r} output {port.name!r} expected {port.value_type.value}.",
                )

    def ready_nodes(self) -> tuple[str, ...]:
        """Return runnable nodes whose prerequisites all have committed SUCCEEDED receipts."""
        if self._status in {DagRunStatus.PAUSED, DagRunStatus.CANCELLED}:
            return ()
        ready: list[str] = []
        for nid in self._validation.topological_order:
            if self._node_status[nid] is not NodeStatus.PENDING:
                continue
            deps = self._validation.dependencies[nid]
            if all(self._node_status[dep] is NodeStatus.SUCCEEDED for dep in deps):
                ready.append(nid)
        return tuple(ready)

    def _refresh_run_status(self) -> DagRunStatus:
        if self._status in {DagRunStatus.PAUSED, DagRunStatus.CANCELLED}:
            return self._status
        statuses = set(self._node_status.values())
        if NodeStatus.RUNNING in statuses or self.ready_nodes():
            self._status = DagRunStatus.RUNNING
            return self._status
        if all(s is NodeStatus.SUCCEEDED for s in statuses):
            self._status = DagRunStatus.SUCCEEDED
            return self._status
        if NodeStatus.FAILED in statuses:
            self._status = (
                DagRunStatus.PARTIALLY_FAILED
                if NodeStatus.SUCCEEDED in statuses
                else DagRunStatus.FAILED
            )
            return self._status
        self._status = DagRunStatus.PENDING
        return self._status

    def step(
        self,
        executor: NodeExecutor,
        *,
        timestamp_ms: int,
        max_dispatch: int | None = None,
    ) -> tuple[NodeReceipt, ...]:
        """Execute up to one bounded wave of ready nodes (respecting concurrency & attempt caps)."""
        clean_ts = validate_timestamp_ms(timestamp_ms, "timestamp_ms")
        if self._status in {DagRunStatus.PAUSED, DagRunStatus.CANCELLED}:
            return ()
        batch_cap = self._spec.resources.max_concurrent_nodes
        if max_dispatch is not None:
            batch_cap = min(batch_cap, validate_positive_int(max_dispatch, "max_dispatch"))

        ready = self.ready_nodes()[:batch_cap]
        if not ready:
            self._refresh_run_status()
            return ()

        self._status = DagRunStatus.RUNNING
        emitted: list[NodeReceipt] = []
        for nid in ready:
            if self._total_attempts >= self._spec.resources.max_total_attempts:
                raise TemperDagError(
                    "dag_total_attempts_exceeded",
                    "execution",
                    f"DAG {self._spec.dag_id!r} reached max_total_attempts ({self._spec.resources.max_total_attempts}).",
                )
            node = self._nodes_by_id[nid]
            self._node_status[nid] = NodeStatus.RUNNING
            self._attempts[nid] += 1
            self._total_attempts += 1
            attempt = self._attempts[nid]
            inputs = self._resolve_node_inputs(nid)

            result = executor(node, MappingProxyType(inputs), attempt)
            if not isinstance(result, NodeExecutionResult):
                raise TemperDagError(
                    "invalid_executor_result",
                    "execution",
                    f"Executor for node {nid!r} must return NodeExecutionResult.",
                )
            if result.succeeded:
                self._validate_node_outputs(node, result.outputs)
                receipt = NodeReceipt(
                    receipt_id=f"{self._run_id}:{nid}:a{attempt}",
                    run_id=self._run_id,
                    dag_id=self._spec.dag_id,
                    node_id=nid,
                    attempt=attempt,
                    status=NodeStatus.SUCCEEDED,
                    outputs=result.outputs,
                    output_digest=sha256_digest(result.outputs),
                    started_at_ms=clean_ts,
                    finished_at_ms=clean_ts,
                )
                self._node_status[nid] = NodeStatus.SUCCEEDED
                self._succeeded_receipt[nid] = receipt
                self._receipts[nid].append(receipt)
                emitted.append(receipt)
            else:
                exhausted = (not result.retryable) or (attempt >= self._attempt_allowances[nid])
                receipt = NodeReceipt(
                    receipt_id=f"{self._run_id}:{nid}:a{attempt}",
                    run_id=self._run_id,
                    dag_id=self._spec.dag_id,
                    node_id=nid,
                    attempt=attempt,
                    status=NodeStatus.FAILED,
                    outputs={},
                    output_digest=sha256_digest({}),
                    started_at_ms=clean_ts,
                    finished_at_ms=clean_ts,
                    error_code=result.error_code,
                    error_detail=result.error_detail,
                )
                self._receipts[nid].append(receipt)
                self._node_status[nid] = NodeStatus.FAILED if exhausted else NodeStatus.PENDING
                if exhausted:
                    self._hold_downstream(nid)
                emitted.append(receipt)

        self._refresh_run_status()
        return tuple(emitted)

    def run_until_settled(
        self,
        executor: NodeExecutor,
        *,
        timestamp_ms: int,
    ) -> tuple[NodeReceipt, ...]:
        """Run all runnable waves until every node is settled (succeeded, failed, held, or paused)."""
        all_emitted: list[NodeReceipt] = []
        while self.ready_nodes():
            wave = self.step(executor, timestamp_ms=timestamp_ms)
            if not wave:
                break
            all_emitted.extend(wave)
        self._refresh_run_status()
        return tuple(all_emitted)

    def pause(self, *, reason: str = "owner_paused", timestamp_ms: int) -> None:
        validate_timestamp_ms(timestamp_ms, "timestamp_ms")
        clean_reason = validate_non_empty_text(reason, "pause.reason")
        if self._status in {DagRunStatus.SUCCEEDED, DagRunStatus.CANCELLED}:
            raise TemperDagError(
                "cannot_pause_dag",
                "lifecycle",
                f"Cannot pause DAG run {self._run_id!r} in status {self._status.value!r}.",
            )
        self._status = DagRunStatus.PAUSED
        self._pause_reason = clean_reason

    def resume(self, *, timestamp_ms: int) -> None:
        validate_timestamp_ms(timestamp_ms, "timestamp_ms")
        if self._status is not DagRunStatus.PAUSED:
            raise TemperDagError(
                "cannot_resume_dag",
                "lifecycle",
                f"Cannot resume DAG run {self._run_id!r} from status {self._status.value!r}.",
            )
        self._pause_reason = None
        self._status = DagRunStatus.RUNNING
        self._refresh_run_status()

    def retry_node(self, node_id: str, *, timestamp_ms: int) -> tuple[str, ...]:
        """Retry a failed node and un-hold downstream nodes blocked only by it."""
        validate_timestamp_ms(timestamp_ms, "timestamp_ms")
        if node_id not in self._nodes_by_id:
            raise TemperDagError("unknown_dag_node", "retry", f"Unknown node {node_id!r}.")
        if self._node_status[node_id] is not NodeStatus.FAILED:
            raise TemperDagError(
                "node_not_failed",
                "retry",
                f"Node {node_id!r} is in status {self._node_status[node_id].value!r}, not failed.",
            )
        if self._attempts[node_id] >= TEMPER_LIMITS.dag_node_attempts_max:
            raise TemperDagError(
                "node_retry_ceiling_reached",
                "retry",
                f"Node {node_id!r} reached max attempt ceiling ({TEMPER_LIMITS.dag_node_attempts_max}).",
            )
        self._attempt_allowances[node_id] = max(
            self._attempt_allowances[node_id], self._attempts[node_id] + 1
        )
        self._node_status[node_id] = NodeStatus.PENDING

        released: list[str] = []
        for downstream_id in self._descendants(node_id):
            if self._node_status[downstream_id] is NodeStatus.HELD:
                blockers = tuple(b for b in self._held_by.get(downstream_id, ()) if b != node_id)
                if blockers:
                    self._held_by[downstream_id] = blockers
                else:
                    self._held_by.pop(downstream_id, None)
                    self._node_status[downstream_id] = NodeStatus.PENDING
                    released.append(downstream_id)

        if self._status in {DagRunStatus.FAILED, DagRunStatus.PARTIALLY_FAILED}:
            self._status = DagRunStatus.RUNNING
        self._refresh_run_status()
        return tuple(released)

    def cancel(self, *, reason: str = "owner_cancelled", timestamp_ms: int) -> None:
        validate_timestamp_ms(timestamp_ms, "timestamp_ms")
        clean_reason = validate_non_empty_text(reason, "cancel.reason")
        if self._status in {DagRunStatus.SUCCEEDED, DagRunStatus.CANCELLED}:
            raise TemperDagError(
                "cannot_cancel_dag",
                "lifecycle",
                f"DAG run {self._run_id!r} is already {self._status.value!r}.",
            )
        for nid, st in list(self._node_status.items()):
            if st in {NodeStatus.PENDING, NodeStatus.RUNNING, NodeStatus.HELD}:
                self._node_status[nid] = NodeStatus.CANCELLED
        self._status = DagRunStatus.CANCELLED
        self._cancel_reason = clean_reason

    def snapshot(self) -> dict[str, Any]:
        """Serialize durable run state and receipts for crash/restart recovery."""
        return {
            "run_id": self._run_id,
            "dag_id": self._spec.dag_id,
            "status": self._status.value,
            "node_status": {nid: st.value for nid, st in self._node_status.items()},
            "attempts": dict(self._attempts),
            "attempt_allowances": dict(self._attempt_allowances),
            "total_attempts": self._total_attempts,
            "receipts": {
                nid: [r.to_dict() for r in rows] for nid, rows in self._receipts.items()
            },
            "held_by": {nid: list(blockers) for nid, blockers in self._held_by.items()},
            "initial_inputs": {
                nid: thaw_json_value(vals) for nid, vals in self._initial_inputs.items()
            },
            "pause_reason": self._pause_reason,
            "cancel_reason": self._cancel_reason,
        }

    @classmethod
    def recover_from_snapshot(
        cls,
        spec: DagSpec,
        snapshot: Mapping[str, Any],
    ) -> tuple[DagRunner, RecoveryReport]:
        """Recover a DAG run from durable receipts, scheduling ONLY unfinished work."""
        if snapshot.get("dag_id") != spec.dag_id:
            raise TemperDagError(
                "recovery_dag_mismatch",
                "recovery",
                f"Snapshot dag_id {snapshot.get('dag_id')!r} does not match spec {spec.dag_id!r}.",
            )
        runner = cls(
            spec,
            run_id=snapshot["run_id"],
            initial_inputs=snapshot.get("initial_inputs"),
        )
        runner._total_attempts = validate_non_negative_int(
            snapshot["total_attempts"], "total_attempts"
        )
        runner._pause_reason = snapshot.get("pause_reason")
        runner._cancel_reason = snapshot.get("cancel_reason")

        skipped_succeeded: list[str] = []
        resumed_pending: list[str] = []
        failed_nodes: list[str] = []
        held_nodes: list[str] = []

        raw_statuses = snapshot["node_status"]
        raw_receipts = snapshot["receipts"]
        raw_attempts = snapshot["attempts"]
        raw_allowances = snapshot["attempt_allowances"]

        for nid in runner._validation.topological_order:
            status = normalize_enum(raw_statuses[nid], NodeStatus, f"node_status.{nid}")
            runner._attempts[nid] = validate_non_negative_int(raw_attempts[nid], f"attempts.{nid}")
            runner._attempt_allowances[nid] = validate_positive_int(
                raw_allowances[nid], f"attempt_allowances.{nid}"
            )
            node_receipts = [NodeReceipt.from_dict(r) for r in raw_receipts.get(nid, ())]
            runner._receipts[nid] = node_receipts

            if status is NodeStatus.SUCCEEDED:
                terminal = [r for r in node_receipts if r.status is NodeStatus.SUCCEEDED]
                if not terminal:
                    raise TemperDagError(
                        "missing_succeeded_receipt",
                        "recovery",
                        f"Node {nid!r} is marked succeeded without a committed NodeReceipt.",
                    )
                receipt = terminal[-1]
                if receipt.run_id != runner._run_id or receipt.dag_id != spec.dag_id:
                    raise TemperDagError(
                        "receipt_identity_mismatch",
                        "recovery",
                        f"Node {nid!r} receipt does not match run_id/dag_id.",
                    )
                if sha256_digest(receipt.outputs) != receipt.output_digest:
                    raise TemperDagError(
                        "receipt_digest_mismatch",
                        "recovery",
                        f"Node {nid!r} receipt output digest verification failed.",
                    )
                runner._node_status[nid] = NodeStatus.SUCCEEDED
                runner._succeeded_receipt[nid] = receipt
                skipped_succeeded.append(nid)
            elif status in {NodeStatus.RUNNING, NodeStatus.PENDING}:
                runner._node_status[nid] = NodeStatus.PENDING
                resumed_pending.append(nid)
            elif status is NodeStatus.FAILED:
                runner._node_status[nid] = NodeStatus.FAILED
                failed_nodes.append(nid)
            elif status is NodeStatus.HELD:
                runner._node_status[nid] = NodeStatus.HELD
                held_nodes.append(nid)
            else:
                runner._node_status[nid] = status

        for nid, blockers in snapshot.get("held_by", {}).items():
            if nid in runner._nodes_by_id:
                runner._held_by[nid] = tuple(blockers)

        persisted_status = normalize_enum(snapshot["status"], DagRunStatus, "status")
        if persisted_status in {DagRunStatus.PAUSED, DagRunStatus.CANCELLED}:
            runner._status = persisted_status
        else:
            runner._status = DagRunStatus.RUNNING
            runner._refresh_run_status()

        report = RecoveryReport(
            run_id=runner._run_id,
            dag_id=spec.dag_id,
            skipped_succeeded_nodes=tuple(skipped_succeeded),
            resumed_pending_nodes=tuple(resumed_pending),
            failed_nodes=tuple(failed_nodes),
            held_nodes=tuple(held_nodes),
        )
        return runner, report
