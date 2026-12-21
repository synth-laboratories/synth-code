"""Resumable typed research workflow DAGs with swappable matched evaluators.

Implements SUB-599 workflow execution:
- Up-front aggregate validation of inputs, dependencies, output/input artifact
  types, acyclicity, and resource/budget ceilings before execution begins.
- Fan-out, join, pause, retry, resume, and cancellation with durable
  checkpointing (`WorkflowCheckpoint`) and attempt-fenced late-result rejection.
- Partial mid-evaluation recovery that executes ONLY unfinished nodes with zero
  duplicate side effects and zero duplicate spend.
- First-class integration with swappable `MatchedEvaluator`s and `TriggerRouter`.
"""

from __future__ import annotations

import hashlib
import json
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Final

from .evaluators import (
    DecisionRule,
    EvaluationDecision,
    EvaluatorProvenance,
    MatchedEvaluationResult,
    MatchedEvaluator,
    TrialMeasurement,
)
from .events import EventProvenance, PlatformEvent, PlatformEventKind, TriggerRouter, WakeReceipt

__all__ = (
    "WORKFLOW_CHECKPOINT_SCHEMA",
    "ArtifactType",
    "BudgetDecision",
    "LateResultStatus",
    "NodeExecutionContext",
    "NodeReceipt",
    "NodeStatus",
    "WorkflowCheckpoint",
    "WorkflowError",
    "WorkflowGraph",
    "WorkflowInterruptedError",
    "WorkflowManagerSnapshot",
    "WorkflowNodeSpec",
    "WorkflowResourceLimits",
    "WorkflowRunner",
    "WorkflowStatus",
    "WorkflowValidationError",
    "make_evaluator_executor",
    "validate_workflow_graph",
)

WORKFLOW_CHECKPOINT_SCHEMA: Final[str] = "synth.research-workflow-checkpoint.v1"


class ArtifactType(StrEnum):
    """Typed artifact contract flowing between workflow DAG nodes."""

    HYPOTHESIS = "hypothesis"
    TRIAL_BATCH = "trial_batch"
    EVALUATION_RESULT = "evaluation_result"
    DECISION = "decision"
    VIEW_UPDATE = "view_update"
    ADVISOR_WAKE = "advisor_wake"
    JSON_RECORD = "json_record"


class WorkflowStatus(StrEnum):
    """Lifecycle status of an entire workflow execution."""

    PENDING = "pending"
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class NodeStatus(StrEnum):
    """Per-node execution state separating completion, failure, refusal, and skipping."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    SKIPPED_UPSTREAM_FAILED = "skipped_upstream_failed"
    REFUSED_BUDGET = "refused_budget"
    IN_DOUBT = "in_doubt"


class LateResultStatus(StrEnum):
    """Outcome of attempting to apply an asynchronous or late node result."""

    APPLIED = "applied"
    REJECTED_STALE_GENERATION = "rejected_stale_generation"
    REJECTED_STALE_ATTEMPT = "rejected_stale_attempt"
    REJECTED_TERMINAL_STATE = "rejected_terminal_state"
    REJECTED_UNKNOWN_NODE = "rejected_unknown_node"


class WorkflowError(RuntimeError):
    """Base typed error for workflow validation and execution."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


class WorkflowValidationError(WorkflowError, ValueError):
    """Raised when a workflow DAG fails pre-start validation (all errors aggregated)."""

    def __init__(self, errors: Sequence[str]) -> None:
        self.errors = tuple(errors)
        super().__init__("workflow_validation_failed", "; ".join(self.errors))


class WorkflowInterruptedError(WorkflowError):
    """Raised by a node or host signal to simulate/handle mid-run interruption."""

    def __init__(self, node_id: str, detail: str = "interrupted_mid_execution") -> None:
        self.node_id = node_id
        super().__init__("workflow_interrupted", f"node {node_id!r}: {detail}")


def _require_nonempty(value: object, field_name: str) -> str:
    if type(value) is not str or not value.strip() or "\x00" in value:
        raise WorkflowError(f"invalid_{field_name}", f"{field_name} must be a non-empty string.")
    return value.strip()


def _require_nonneg_int(value: object, field_name: str) -> int:
    if type(value) is not int or value < 0:
        raise WorkflowError(f"invalid_{field_name}", f"{field_name} must be a non-negative integer.")
    return value


def _stable_digest(obj: Any) -> str:
    def _default(item: Any) -> Any:
        if hasattr(item, "to_dict"):
            return item.to_dict()
        if isinstance(item, Mapping):
            return dict(item)
        if isinstance(item, (set, frozenset)):
            return sorted(item)
        return repr(item)

    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), default=_default)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class WorkflowResourceLimits:
    """Explicit compute, spend, retry, and concurrency limits validated before start."""

    max_cost_usd_micros: int = 50_000_000
    node_cost_cap_usd_micros: int = 10_000_000
    max_concurrency: int = 4
    max_retries_per_node: int = 2
    max_total_nodes: int = 64

    def __post_init__(self) -> None:
        object.__setattr__(self, "max_cost_usd_micros", _require_nonneg_int(self.max_cost_usd_micros, "max_cost_usd_micros"))
        object.__setattr__(self, "node_cost_cap_usd_micros", _require_nonneg_int(self.node_cost_cap_usd_micros, "node_cost_cap_usd_micros"))
        if type(self.max_concurrency) is not int or self.max_concurrency < 1:
            raise WorkflowError("invalid_max_concurrency", "max_concurrency must be >= 1.")
        object.__setattr__(self, "max_retries_per_node", _require_nonneg_int(self.max_retries_per_node, "max_retries_per_node"))
        if type(self.max_total_nodes) is not int or self.max_total_nodes < 1:
            raise WorkflowError("invalid_max_total_nodes", "max_total_nodes must be >= 1.")

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_cost_usd_micros": self.max_cost_usd_micros,
            "node_cost_cap_usd_micros": self.node_cost_cap_usd_micros,
            "max_concurrency": self.max_concurrency,
            "max_retries_per_node": self.max_retries_per_node,
            "max_total_nodes": self.max_total_nodes,
        }


@dataclass(frozen=True, slots=True)
class WorkflowNodeSpec:
    """Typed node declaration inside a research workflow DAG."""

    node_id: str
    kind: str
    output_type: ArtifactType
    depends_on: tuple[str, ...] = ()
    input_types: Mapping[str, ArtifactType] = field(default_factory=dict)
    estimated_cost_usd_micros: int = 0
    max_retries: int = 1
    required_grants: frozenset[str] = frozenset()
    allow_partial_upstream: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "node_id", _require_nonempty(self.node_id, "node_id"))
        object.__setattr__(self, "kind", _require_nonempty(self.kind, "kind"))
        object.__setattr__(
            self,
            "output_type",
            self.output_type if isinstance(self.output_type, ArtifactType) else ArtifactType(str(self.output_type)),
        )
        object.__setattr__(self, "depends_on", tuple(_require_nonempty(d, "depends_on") for d in self.depends_on))
        in_map = {
            _require_nonempty(k, "input_types.key"): (
                v if isinstance(v, ArtifactType) else ArtifactType(str(v))
            )
            for k, v in self.input_types.items()
        }
        object.__setattr__(self, "input_types", MappingProxyType(in_map))
        object.__setattr__(self, "estimated_cost_usd_micros", _require_nonneg_int(self.estimated_cost_usd_micros, "estimated_cost_usd_micros"))
        object.__setattr__(self, "max_retries", _require_nonneg_int(self.max_retries, "max_retries"))
        object.__setattr__(self, "required_grants", frozenset(self.required_grants))

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "kind": self.kind,
            "output_type": self.output_type.value,
            "depends_on": list(self.depends_on),
            "input_types": {k: v.value for k, v in sorted(self.input_types.items())},
            "estimated_cost_usd_micros": self.estimated_cost_usd_micros,
            "max_retries": self.max_retries,
            "required_grants": sorted(self.required_grants),
            "allow_partial_upstream": self.allow_partial_upstream,
        }


@dataclass(frozen=True, slots=True)
class WorkflowGraph:
    """Validated research workflow DAG with deterministic topological order and digest."""

    workflow_id: str
    nodes: tuple[WorkflowNodeSpec, ...]
    limits: WorkflowResourceLimits = field(default_factory=WorkflowResourceLimits)

    def node_map(self) -> dict[str, WorkflowNodeSpec]:
        return {node.node_id: node for node in self.nodes}

    def graph_sha256(self) -> str:
        return _stable_digest(
            {"workflow_id": self.workflow_id, "nodes": [n.to_dict() for n in self.nodes], "limits": self.limits.to_dict()}
        )


def validate_workflow_graph(graph: WorkflowGraph) -> tuple[str, ...]:
    """Validate DAG structure, types, acyclicity, and limits in one pass; return topo order."""
    errors: list[str] = []
    if not graph.workflow_id or not graph.workflow_id.strip():
        errors.append("workflow_id must be non-empty")
    if not graph.nodes:
        errors.append("workflow graph must contain at least one node")
    if len(graph.nodes) > graph.limits.max_total_nodes:
        errors.append(f"node count {len(graph.nodes)} exceeds max_total_nodes={graph.limits.max_total_nodes}")

    by_id: dict[str, WorkflowNodeSpec] = {}
    for node in graph.nodes:
        if node.node_id in by_id:
            errors.append(f"duplicate node_id {node.node_id!r}")
        else:
            by_id[node.node_id] = node

    total_cost = 0
    for node in graph.nodes:
        total_cost += node.estimated_cost_usd_micros
        if node.estimated_cost_usd_micros > graph.limits.node_cost_cap_usd_micros:
            errors.append(
                f"node {node.node_id!r} cost {node.estimated_cost_usd_micros} exceeds node_cost_cap_usd_micros={graph.limits.node_cost_cap_usd_micros}"
            )
        if node.max_retries > graph.limits.max_retries_per_node:
            errors.append(
                f"node {node.node_id!r} max_retries={node.max_retries} exceeds max_retries_per_node={graph.limits.max_retries_per_node}"
            )
        if node.node_id in node.depends_on:
            errors.append(f"node {node.node_id!r} cannot depend on itself")
        for dep in node.depends_on:
            if dep not in by_id:
                errors.append(f"node {node.node_id!r} depends on unknown node {dep!r}")
        for dep_id, expected_type in node.input_types.items():
            if dep_id not in node.depends_on:
                errors.append(f"node {node.node_id!r} declares input_type for {dep_id!r} not in depends_on")
            elif dep_id in by_id and by_id[dep_id].output_type is not expected_type:
                errors.append(
                    f"type mismatch at {node.node_id!r}<-{dep_id!r}: expected {expected_type.value!r}, got {by_id[dep_id].output_type.value!r}"
                )

    if total_cost > graph.limits.max_cost_usd_micros:
        errors.append(f"aggregate estimated cost {total_cost} exceeds max_cost_usd_micros={graph.limits.max_cost_usd_micros}")

    in_degree = {nid: 0 for nid in by_id}
    children: dict[str, list[str]] = {nid: [] for nid in by_id}
    for node in by_id.values():
        for dep in node.depends_on:
            if dep in by_id:
                in_degree[node.node_id] += 1
                children[dep].append(node.node_id)

    queue: deque[str] = deque(sorted(nid for nid, deg in in_degree.items() if deg == 0))
    topo: list[str] = []
    while queue:
        cur = queue.popleft()
        topo.append(cur)
        for child in sorted(children[cur]):
            in_degree[child] -= 1
            if in_degree[child] == 0:
                queue.append(child)

    if len(topo) != len(by_id):
        errors.append(f"workflow graph contains a cycle involving nodes: {sorted(n for n, d in in_degree.items() if d > 0)}")
    if errors:
        raise WorkflowValidationError(errors)
    return tuple(topo)


@dataclass(frozen=True, slots=True)
class BudgetDecision:
    approved: bool
    reason: str
    charged_usd_micros: int = 0


@dataclass(frozen=True, slots=True)
class NodeExecutionContext:
    workflow_id: str
    node: WorkflowNodeSpec
    attempt: int
    generation: int
    idempotency_key: str
    upstream_outputs: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class NodeReceipt:
    node_id: str
    status: NodeStatus
    attempt: int
    generation: int
    idempotency_key: str
    output: Any = None
    output_sha256: str | None = None
    cost_usd_micros: int = 0
    error_code: str | None = None
    error_detail: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "status": self.status.value,
            "attempt": self.attempt,
            "generation": self.generation,
            "idempotency_key": self.idempotency_key,
            "output_sha256": self.output_sha256,
            "cost_usd_micros": self.cost_usd_micros,
            "error_code": self.error_code,
            "error_detail": self.error_detail,
        }


@dataclass(frozen=True, slots=True)
class WorkflowCheckpoint:
    workflow_id: str
    graph_sha256: str
    status: WorkflowStatus
    generation: int
    spent_usd_micros: int
    receipts: Mapping[str, NodeReceipt]
    completed_side_effect_keys: tuple[str, ...]
    schema_version: str = WORKFLOW_CHECKPOINT_SCHEMA

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "workflow_id": self.workflow_id,
            "graph_sha256": self.graph_sha256,
            "status": self.status.value,
            "generation": self.generation,
            "spent_usd_micros": self.spent_usd_micros,
            "receipts": {k: v.to_dict() for k, v in sorted(self.receipts.items())},
            "completed_side_effect_keys": list(self.completed_side_effect_keys),
        }


@dataclass(frozen=True, slots=True)
class WorkflowManagerSnapshot:
    workflow_id: str
    status: WorkflowStatus
    generation: int
    spent_usd_micros: int
    budget_limit_usd_micros: int
    node_statuses: Mapping[str, NodeStatus]
    dependencies: Mapping[str, tuple[str, ...]]
    required_grants: tuple[str, ...]
    final_decision: EvaluationDecision | None
    decision_sha256: str | None


NodeExecutor = Callable[[NodeExecutionContext], Any]
BudgetGate = Callable[[WorkflowNodeSpec, int], BudgetDecision]


class WorkflowRunner:
    """Resumable DAG executor with fan-out, join, pause, retry, cancel, and fencing."""

    def __init__(
        self,
        graph: WorkflowGraph,
        executors: Mapping[str, NodeExecutor],
        *,
        budget_gate: BudgetGate | None = None,
        checkpoint: WorkflowCheckpoint | None = None,
    ) -> None:
        self._topo_order = validate_workflow_graph(graph)
        self._graph = graph
        self._nodes = graph.node_map()
        missing = [nid for nid in self._nodes if nid not in executors]
        if missing:
            raise WorkflowValidationError([f"missing executor for node(s): {sorted(missing)}"])
        self._executors = dict(executors)
        self._budget_gate = budget_gate
        self._status = WorkflowStatus.PENDING
        self._generation = 1
        self._spent_usd_micros = 0
        self._receipts: dict[str, NodeReceipt] = {}
        self._completed_keys: set[str] = set()
        self._pause_requested = False
        self._cancel_requested = False
        if checkpoint is not None:
            self._restore_checkpoint(checkpoint)

    @property
    def status(self) -> WorkflowStatus:
        return self._status

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def spent_usd_micros(self) -> int:
        return self._spent_usd_micros

    @property
    def receipts(self) -> Mapping[str, NodeReceipt]:
        return MappingProxyType(dict(self._receipts))

    def _restore_checkpoint(self, checkpoint: WorkflowCheckpoint) -> None:
        if checkpoint.workflow_id != self._graph.workflow_id:
            raise WorkflowError("checkpoint_workflow_mismatch", "Checkpoint workflow_id mismatch.")
        if checkpoint.graph_sha256 != self._graph.graph_sha256():
            raise WorkflowError("checkpoint_graph_mismatch", "Checkpoint graph digest mismatch.")
        self._status = checkpoint.status
        self._generation = checkpoint.generation + 1
        self._spent_usd_micros = checkpoint.spent_usd_micros
        self._receipts = dict(checkpoint.receipts)
        self._completed_keys = set(checkpoint.completed_side_effect_keys)

    def checkpoint(self) -> WorkflowCheckpoint:
        return WorkflowCheckpoint(
            workflow_id=self._graph.workflow_id,
            graph_sha256=self._graph.graph_sha256(),
            status=self._status,
            generation=self._generation,
            spent_usd_micros=self._spent_usd_micros,
            receipts=MappingProxyType(dict(self._receipts)),
            completed_side_effect_keys=tuple(sorted(self._completed_keys)),
        )

    def pause(self) -> None:
        if self._status not in {WorkflowStatus.COMPLETED, WorkflowStatus.CANCELLED}:
            self._pause_requested = True
            self._status = WorkflowStatus.PAUSED

    def cancel(self) -> None:
        if self._status is WorkflowStatus.COMPLETED:
            return
        self._cancel_requested = True
        self._status = WorkflowStatus.CANCELLED
        for nid in self._topo_order:
            existing = self._receipts.get(nid)
            if existing is None or existing.status in {NodeStatus.PENDING, NodeStatus.RUNNING, NodeStatus.IN_DOUBT}:
                self._receipts[nid] = NodeReceipt(
                    nid, NodeStatus.CANCELLED, existing.attempt if existing else 0, self._generation,
                    f"{self._graph.workflow_id}:{nid}", error_code="workflow_cancelled",
                    error_detail="cancelled before node completion",
                )

    def retry_node(self, node_id: str) -> None:
        """Reset a FAILED or IN_DOUBT node back to PENDING for bounded retry."""
        if node_id not in self._nodes:
            raise WorkflowError("unknown_node", f"Node {node_id!r} is not in workflow.")
        existing = self._receipts.get(node_id)
        if existing is None or existing.status not in {NodeStatus.FAILED, NodeStatus.IN_DOUBT}:
            raise WorkflowError("node_not_retryable", f"Node {node_id!r} cannot be retried.")
        if existing.attempt >= self._nodes[node_id].max_retries + 1:
            raise WorkflowError("retry_limit_exhausted", f"Node {node_id!r} exhausted max retries.")
        self._receipts[node_id] = replace(existing, status=NodeStatus.PENDING)
        for nid in self._topo_order:
            rec = self._receipts.get(nid)
            if rec is not None and rec.status is NodeStatus.SKIPPED_UPSTREAM_FAILED:
                del self._receipts[nid]
        if self._status is WorkflowStatus.FAILED:
            self._status = WorkflowStatus.PAUSED

    def apply_late_result(self, node_id: str, *, attempt: int, generation: int, output: Any) -> LateResultStatus:
        """Fence late async results against current workflow generation, attempt, and terminal state."""
        if node_id not in self._nodes:
            return LateResultStatus.REJECTED_UNKNOWN_NODE
        if self._status in {WorkflowStatus.COMPLETED, WorkflowStatus.CANCELLED}:
            return LateResultStatus.REJECTED_TERMINAL_STATE
        if generation != self._generation:
            return LateResultStatus.REJECTED_STALE_GENERATION
        existing = self._receipts.get(node_id)
        if existing is None:
            return LateResultStatus.REJECTED_STALE_ATTEMPT
        if existing.status in {NodeStatus.COMPLETED, NodeStatus.CANCELLED, NodeStatus.REFUSED_BUDGET}:
            return LateResultStatus.REJECTED_TERMINAL_STATE
        if attempt != existing.attempt:
            return LateResultStatus.REJECTED_STALE_ATTEMPT
        self._receipts[node_id] = NodeReceipt(
            node_id, NodeStatus.COMPLETED, attempt, generation, existing.idempotency_key,
            output=output, output_sha256=_stable_digest(output), cost_usd_micros=existing.cost_usd_micros,
        )
        self._completed_keys.add(existing.idempotency_key)
        return LateResultStatus.APPLIED

    def run(self, *, stop_after_nodes: int | None = None) -> WorkflowCheckpoint:
        """Execute unfinished nodes in topological order; pause/interrupt cleanly."""
        if self._status is WorkflowStatus.CANCELLED:
            return self.checkpoint()
        self._pause_requested = False
        self._status = WorkflowStatus.RUNNING
        executed = 0

        for node_id in self._topo_order:
            if self._cancel_requested:
                self.cancel()
                return self.checkpoint()
            if self._pause_requested or (stop_after_nodes is not None and executed >= stop_after_nodes):
                self._status = WorkflowStatus.PAUSED
                return self.checkpoint()

            node = self._nodes[node_id]
            idem_key = f"{self._graph.workflow_id}:{node_id}"
            existing = self._receipts.get(node_id)
            if existing is not None and (existing.status is NodeStatus.COMPLETED or idem_key in self._completed_keys):
                continue

            failed_up = [
                d for d in node.depends_on
                if self._receipts.get(d) is None or self._receipts[d].status is not NodeStatus.COMPLETED
            ]
            if failed_up and not node.allow_partial_upstream:
                self._receipts[node_id] = NodeReceipt(
                    node_id, NodeStatus.SKIPPED_UPSTREAM_FAILED, existing.attempt if existing else 0,
                    self._generation, idem_key, error_code="upstream_incomplete",
                    error_detail=f"upstream node(s) not completed: {failed_up}",
                )
                continue

            charged = self._authorize_budget(node, existing, idem_key)
            if charged is None:
                continue

            attempt = (existing.attempt if existing is not None else 0) + 1
            upstream_outputs = MappingProxyType(
                {d: self._receipts[d].output for d in node.depends_on if d in self._receipts and self._receipts[d].status is NodeStatus.COMPLETED}
            )
            ctx = NodeExecutionContext(self._graph.workflow_id, node, attempt, self._generation, idem_key, upstream_outputs)
            self._receipts[node_id] = NodeReceipt(node_id, NodeStatus.RUNNING, attempt, self._generation, idem_key)

            try:
                output = self._executors[node_id](ctx)
            except WorkflowInterruptedError as exc:
                self._receipts[node_id] = NodeReceipt(
                    node_id, NodeStatus.IN_DOUBT, attempt, self._generation, idem_key,
                    error_code=exc.code, error_detail=exc.detail,
                )
                self._status = WorkflowStatus.PAUSED
                return self.checkpoint()
            except Exception as exc:
                self._receipts[node_id] = NodeReceipt(
                    node_id, NodeStatus.FAILED, attempt, self._generation, idem_key,
                    error_code=type(exc).__name__, error_detail=str(exc),
                )
                executed += 1
                continue

            self._spent_usd_micros += charged
            self._completed_keys.add(idem_key)
            self._receipts[node_id] = NodeReceipt(
                node_id, NodeStatus.COMPLETED, attempt, self._generation, idem_key,
                output=output, output_sha256=_stable_digest(output), cost_usd_micros=charged,
            )
            executed += 1

        statuses = [self._receipts[nid].status for nid in self._topo_order if nid in self._receipts]
        if any(s in {NodeStatus.FAILED, NodeStatus.REFUSED_BUDGET, NodeStatus.SKIPPED_UPSTREAM_FAILED} for s in statuses):
            self._status = WorkflowStatus.FAILED
        elif all(s is NodeStatus.COMPLETED for s in statuses) and len(statuses) == len(self._topo_order):
            self._status = WorkflowStatus.COMPLETED
        else:
            self._status = WorkflowStatus.PAUSED
        return self.checkpoint()

    def _authorize_budget(
        self, node: WorkflowNodeSpec, existing: NodeReceipt | None, idem_key: str
    ) -> int | None:
        if node.estimated_cost_usd_micros == 0:
            return 0
        if self._spent_usd_micros + node.estimated_cost_usd_micros > self._graph.limits.max_cost_usd_micros:
            self._receipts[node.node_id] = NodeReceipt(
                node.node_id, NodeStatus.REFUSED_BUDGET, existing.attempt if existing else 0,
                self._generation, idem_key, cost_usd_micros=0,
                error_code="workflow_budget_exceeded", error_detail="exceeds workflow max_cost_usd_micros",
            )
            return None
        if self._budget_gate is not None:
            decision = self._budget_gate(node, self._spent_usd_micros)
            if not decision.approved:
                self._receipts[node.node_id] = NodeReceipt(
                    node.node_id, NodeStatus.REFUSED_BUDGET, existing.attempt if existing else 0,
                    self._generation, idem_key, cost_usd_micros=0,
                    error_code="spend_request_denied", error_detail=decision.reason,
                )
                return None
            return decision.charged_usd_micros
        return node.estimated_cost_usd_micros

    def resume(self) -> WorkflowCheckpoint:
        """Resume from PAUSED state, executing only unfinished nodes."""
        if self._status is WorkflowStatus.CANCELLED:
            raise WorkflowError("cannot_resume_cancelled", "Cancelled workflow cannot be resumed.")
        for nid, rec in list(self._receipts.items()):
            if rec.status is NodeStatus.IN_DOUBT:
                self._receipts[nid] = replace(rec, status=NodeStatus.PENDING)
        self._generation += 1
        return self.run()

    def manager_summary(self) -> WorkflowManagerSnapshot:
        """Build Manager-facing view of tasks, dependencies, grants, spend, and decision."""
        node_statuses: dict[str, NodeStatus] = {}
        grants: set[str] = set()
        final_decision: EvaluationDecision | None = None
        decision_sha: str | None = None
        for nid in self._topo_order:
            grants.update(self._nodes[nid].required_grants)
            rec = self._receipts.get(nid)
            node_statuses[nid] = rec.status if rec is not None else NodeStatus.PENDING
            if rec is not None and rec.status is NodeStatus.COMPLETED and isinstance(rec.output, MatchedEvaluationResult):
                final_decision = rec.output.decision
                decision_sha = rec.output.result_sha256
        return WorkflowManagerSnapshot(
            workflow_id=self._graph.workflow_id,
            status=self._status,
            generation=self._generation,
            spent_usd_micros=self._spent_usd_micros,
            budget_limit_usd_micros=self._graph.limits.max_cost_usd_micros,
            node_statuses=MappingProxyType(node_statuses),
            dependencies=MappingProxyType({n.node_id: n.depends_on for n in self._graph.nodes}),
            required_grants=tuple(sorted(grants)),
            final_decision=final_decision,
            decision_sha256=decision_sha,
        )


def make_evaluator_executor(
    evaluator: MatchedEvaluator,
    *,
    baseline_node_id: str,
    candidate_node_id: str,
    provenance: EvaluatorProvenance,
    rule: DecisionRule | None = None,
    trigger_router: TriggerRouter | None = None,
    event_source_id: str = "research.evaluator",
    session_id: str = "sess-default",
    plugin_id: str = "craftax",
    plugin_revision: str = "0.1.0",
    event_seq: int = 1,
    now: float = 1_700_000_000.0,
    wake_sink: list[WakeReceipt] | None = None,
) -> NodeExecutor:
    """Create a join-node executor plugging any swappable MatchedEvaluator into a workflow."""

    def _execute(ctx: NodeExecutionContext) -> MatchedEvaluationResult:
        baseline: Sequence[TrialMeasurement] = ctx.upstream_outputs[baseline_node_id]
        candidate: Sequence[TrialMeasurement] = ctx.upstream_outputs[candidate_node_id]
        result = evaluator.evaluate(
            baseline, candidate, provenance=provenance, rule=rule,
            evaluation_id=f"{ctx.workflow_id}:{ctx.node.node_id}",
        )
        if trigger_router is not None:
            event = PlatformEvent(
                source_id=event_source_id,
                seq=event_seq,
                cursor=f"eval:{result.evaluation_id}:{result.result_sha256[:12]}",
                dedup_key=f"eval-done:{result.evaluation_id}:{result.result_sha256[:16]}",
                provenance=EventProvenance(
                    plugin_id=plugin_id,
                    plugin_revision=plugin_revision,
                    session_id=session_id,
                    run_id=ctx.workflow_id,
                    actor_role="statistician",
                    emitted_at=now,
                ),
                kind=PlatformEventKind.EVALUATION_COMPLETED,
                payload={
                    "evaluation_id": result.evaluation_id,
                    "evaluator_name": result.evaluator_name,
                    "decision": result.decision.value,
                    "cohort_compatible": result.cohort_compatible,
                    "wake_advisor": result.wake_advisor,
                    "mean_step_delta": result.mean_step_delta,
                    "mean_achievement_delta": result.mean_achievement_delta,
                    "is_synthetic": result.provenance.is_synthetic,
                    "result_sha256": result.result_sha256,
                },
            )
            receipts = trigger_router.route_event(event, now=now)
            if wake_sink is not None:
                wake_sink.extend(receipts)
        return result

    return _execute
