"""Declarative Temper DAG specifications, typed ports, and acyclicity validation (SUB-640)."""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from .errors import (
    TEMPER_LIMITS,
    TemperDagError,
    TemperValidationError,
    normalize_enum,
    validate_non_empty_text,
    validate_positive_int,
    validate_semantic_id,
)
from .machine import ActionSpec

__all__ = [
    "DagEdge",
    "DagNodeSpec",
    "DagResourceLimits",
    "DagRunStatus",
    "DagSpec",
    "DagValidationReport",
    "NodeResourceLimits",
    "NodeStatus",
    "PortSpec",
    "ValueType",
    "matches_value_type",
    "validate_dag_spec",
]


class ValueType(StrEnum):
    """Typed port vocabulary for DAG node inputs and outputs."""

    STRING = "string"
    INT = "int"
    FLOAT = "float"
    BOOL = "bool"
    JSON = "json"
    ARTIFACT_REF = "artifact_ref"


class NodeStatus(StrEnum):
    """Lifecycle status of one node inside a DAG run."""

    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    HELD = "held"
    CANCELLED = "cancelled"


class DagRunStatus(StrEnum):
    """Overall lifecycle status of a DAG run."""

    PENDING = "pending"
    RUNNING = "running"
    PAUSED = "paused"
    SUCCEEDED = "succeeded"
    PARTIALLY_FAILED = "partially_failed"
    FAILED = "failed"
    CANCELLED = "cancelled"


def matches_value_type(value: Any, expected: ValueType) -> bool:
    """Strict runtime port value type check without implicit coercion."""
    if expected is ValueType.ARTIFACT_REF:
        return type(value) is str and bool(value)
    if expected is ValueType.STRING:
        return type(value) is str
    if expected is ValueType.INT:
        return type(value) is int
    if expected is ValueType.FLOAT:
        return type(value) in (int, float) and not isinstance(value, bool)
    if expected is ValueType.BOOL:
        return type(value) is bool
    if expected is ValueType.JSON:
        return True
    return False


@dataclass(frozen=True, slots=True)
class PortSpec:
    """Typed input or output port on a DAG node."""

    name: str
    value_type: ValueType
    required: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", validate_semantic_id(self.name, "port.name"))
        object.__setattr__(
            self, "value_type", normalize_enum(self.value_type, ValueType, "port.value_type")
        )
        if type(self.required) is not bool:
            raise TemperValidationError(
                "invalid_port_required", "validation", "port.required must be a bool."
            )


@dataclass(frozen=True, slots=True)
class NodeResourceLimits:
    """Per-node execution budget."""

    max_attempts: int = 1
    timeout_seconds: int = 300
    max_memory_mb: int = 512

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "max_attempts",
            validate_positive_int(
                self.max_attempts,
                "node.max_attempts",
                maximum=TEMPER_LIMITS.dag_node_attempts_max,
            ),
        )
        object.__setattr__(
            self,
            "timeout_seconds",
            validate_positive_int(self.timeout_seconds, "node.timeout_seconds"),
        )
        object.__setattr__(
            self,
            "max_memory_mb",
            validate_positive_int(self.max_memory_mb, "node.max_memory_mb"),
        )


@dataclass(frozen=True, slots=True)
class DagResourceLimits:
    """Run-wide resource limits for a Temper DAG."""

    max_concurrent_nodes: int = 4
    max_total_attempts: int = 64
    max_wall_seconds: int = 3600

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "max_concurrent_nodes",
            validate_positive_int(
                self.max_concurrent_nodes,
                "dag.max_concurrent_nodes",
                maximum=TEMPER_LIMITS.dag_concurrent_nodes_max,
            ),
        )
        object.__setattr__(
            self,
            "max_total_attempts",
            validate_positive_int(self.max_total_attempts, "dag.max_total_attempts"),
        )
        object.__setattr__(
            self,
            "max_wall_seconds",
            validate_positive_int(self.max_wall_seconds, "dag.max_wall_seconds"),
        )


@dataclass(frozen=True, slots=True)
class DagEdge:
    """Typed dataflow edge from an upstream output port to a downstream input port."""

    from_node: str
    from_output: str
    to_node: str
    to_input: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "from_node", validate_semantic_id(self.from_node, "edge.from_node"))
        object.__setattr__(
            self, "from_output", validate_semantic_id(self.from_output, "edge.from_output")
        )
        object.__setattr__(self, "to_node", validate_semantic_id(self.to_node, "edge.to_node"))
        object.__setattr__(self, "to_input", validate_semantic_id(self.to_input, "edge.to_input"))


@dataclass(frozen=True, slots=True)
class DagNodeSpec:
    """Declarative node inside a Temper DAG."""

    node_id: str
    label: str
    action: ActionSpec
    depends_on: tuple[str, ...] = ()
    inputs: tuple[PortSpec, ...] = ()
    outputs: tuple[PortSpec, ...] = ()
    resources: NodeResourceLimits = field(default_factory=NodeResourceLimits)

    def __post_init__(self) -> None:
        object.__setattr__(self, "node_id", validate_semantic_id(self.node_id, "node_id"))
        object.__setattr__(
            self,
            "label",
            validate_non_empty_text(
                self.label, "node.label", max_chars=TEMPER_LIMITS.label_chars_max
            ),
        )
        if not isinstance(self.action, ActionSpec):
            raise TemperValidationError(
                "invalid_node_action", "validation", "node.action must be ActionSpec."
            )
        object.__setattr__(
            self, "depends_on", tuple(validate_semantic_id(d, "depends_on") for d in self.depends_on)
        )
        clean_inputs = tuple(self.inputs)
        clean_outputs = tuple(self.outputs)
        if any(not isinstance(p, PortSpec) for p in clean_inputs):
            raise TemperValidationError("invalid_inputs", "validation", "inputs must be PortSpec items.")
        if any(not isinstance(p, PortSpec) for p in clean_outputs):
            raise TemperValidationError("invalid_outputs", "validation", "outputs must be PortSpec items.")
        if len({p.name for p in clean_inputs}) != len(clean_inputs):
            raise TemperValidationError(
                "duplicate_input_port", "validation", f"Duplicate input port on {self.node_id!r}."
            )
        if len({p.name for p in clean_outputs}) != len(clean_outputs):
            raise TemperValidationError(
                "duplicate_output_port", "validation", f"Duplicate output port on {self.node_id!r}."
            )
        if not isinstance(self.resources, NodeResourceLimits):
            raise TemperValidationError(
                "invalid_node_resources", "validation", "resources must be NodeResourceLimits."
            )
        object.__setattr__(self, "inputs", clean_inputs)
        object.__setattr__(self, "outputs", clean_outputs)


@dataclass(frozen=True, slots=True)
class DagSpec:
    """Declarative acyclic workflow specification with typed edges and resource caps."""

    dag_id: str
    label: str
    nodes: tuple[DagNodeSpec, ...]
    edges: tuple[DagEdge, ...] = ()
    resources: DagResourceLimits = field(default_factory=DagResourceLimits)
    owner_role: str = "owner"
    target_summary: str = ""
    linked_panels: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "dag_id", validate_semantic_id(self.dag_id, "dag_id"))
        object.__setattr__(
            self,
            "label",
            validate_non_empty_text(
                self.label, "dag.label", max_chars=TEMPER_LIMITS.label_chars_max
            ),
        )
        clean_nodes = tuple(self.nodes)
        clean_edges = tuple(self.edges)
        if any(not isinstance(n, DagNodeSpec) for n in clean_nodes):
            raise TemperValidationError("invalid_nodes", "validation", "nodes must be DagNodeSpec items.")
        if any(not isinstance(e, DagEdge) for e in clean_edges):
            raise TemperValidationError("invalid_edges", "validation", "edges must be DagEdge items.")
        if not isinstance(self.resources, DagResourceLimits):
            raise TemperValidationError(
                "invalid_resources", "validation", "resources must be DagResourceLimits."
            )
        object.__setattr__(self, "nodes", clean_nodes)
        object.__setattr__(self, "edges", clean_edges)
        object.__setattr__(self, "owner_role", validate_semantic_id(self.owner_role, "owner_role"))
        object.__setattr__(
            self,
            "target_summary",
            validate_non_empty_text(self.target_summary, "target_summary", allow_empty=True),
        )
        object.__setattr__(
            self,
            "linked_panels",
            tuple(validate_semantic_id(p, "linked_panels") for p in self.linked_panels),
        )


@dataclass(frozen=True, slots=True)
class DagValidationReport:
    """Deterministic topological and type-validation report for a DagSpec."""

    dag_id: str
    topological_order: tuple[str, ...]
    dependencies: Mapping[str, tuple[str, ...]]
    dependents: Mapping[str, tuple[str, ...]]


def validate_dag_spec(spec: DagSpec) -> DagValidationReport:
    """Validate acyclicity, typed port compatibility, and resource caps before execution."""
    if not isinstance(spec, DagSpec):
        raise TemperDagError("invalid_dag_spec", "validation", "Expected a DagSpec instance.")
    if not spec.nodes:
        raise TemperDagError(
            "empty_dag", "validation", f"DAG {spec.dag_id!r} must declare at least one node."
        )
    if len(spec.nodes) > TEMPER_LIMITS.dag_nodes_max:
        raise TemperDagError(
            "too_many_dag_nodes",
            "validation",
            f"DAG {spec.dag_id!r} exceeds max nodes ({TEMPER_LIMITS.dag_nodes_max}).",
        )
    if len(spec.edges) > TEMPER_LIMITS.dag_edges_max:
        raise TemperDagError(
            "too_many_dag_edges",
            "validation",
            f"DAG {spec.dag_id!r} exceeds max edges ({TEMPER_LIMITS.dag_edges_max}).",
        )

    nodes_by_id: dict[str, DagNodeSpec] = {}
    for node in spec.nodes:
        if node.node_id in nodes_by_id:
            raise TemperDagError(
                "duplicate_dag_node",
                "validation",
                f"Duplicate node_id {node.node_id!r} in DAG {spec.dag_id!r}.",
            )
        nodes_by_id[node.node_id] = node

    deps: dict[str, set[str]] = {nid: set() for nid in nodes_by_id}
    children: dict[str, set[str]] = {nid: set() for nid in nodes_by_id}

    for node in spec.nodes:
        for dep in node.depends_on:
            if dep not in nodes_by_id:
                raise TemperDagError(
                    "unknown_dependency",
                    "validation",
                    f"Node {node.node_id!r} depends on unknown node {dep!r}.",
                )
            if dep == node.node_id:
                raise TemperDagError(
                    "dag_cycle_detected",
                    "validation",
                    f"Node {node.node_id!r} has a self-dependency cycle.",
                )
            deps[node.node_id].add(dep)
            children[dep].add(node.node_id)

    wired_inputs: set[tuple[str, str]] = set()
    for edge in spec.edges:
        if edge.from_node not in nodes_by_id:
            raise TemperDagError(
                "unknown_edge_source",
                "validation",
                f"Edge references unknown from_node {edge.from_node!r}.",
            )
        if edge.to_node not in nodes_by_id:
            raise TemperDagError(
                "unknown_edge_target",
                "validation",
                f"Edge references unknown to_node {edge.to_node!r}.",
            )
        if edge.from_node == edge.to_node:
            raise TemperDagError(
                "dag_cycle_detected",
                "validation",
                f"Edge creates a self-loop on node {edge.from_node!r}.",
            )
        src_ports = {p.name: p for p in nodes_by_id[edge.from_node].outputs}
        dst_ports = {p.name: p for p in nodes_by_id[edge.to_node].inputs}
        if edge.from_output not in src_ports:
            raise TemperDagError(
                "unknown_output_port",
                "validation",
                f"Node {edge.from_node!r} has no output port {edge.from_output!r}.",
            )
        if edge.to_input not in dst_ports:
            raise TemperDagError(
                "unknown_input_port",
                "validation",
                f"Node {edge.to_node!r} has no input port {edge.to_input!r}.",
            )
        src_type = src_ports[edge.from_output].value_type
        dst_type = dst_ports[edge.to_input].value_type
        if src_type is not dst_type:
            raise TemperDagError(
                "port_type_mismatch",
                "validation",
                f"Edge {edge.from_node}.{edge.from_output} ({src_type.value}) -> "
                f"{edge.to_node}.{edge.to_input} ({dst_type.value}) has incompatible types.",
            )
        input_key = (edge.to_node, edge.to_input)
        if input_key in wired_inputs:
            raise TemperDagError(
                "duplicate_input_wiring",
                "validation",
                f"Input port {edge.to_node}.{edge.to_input} is wired by multiple edges.",
            )
        wired_inputs.add(input_key)
        deps[edge.to_node].add(edge.from_node)
        children[edge.from_node].add(edge.to_node)

    in_degree = {nid: len(deps[nid]) for nid in nodes_by_id}
    ready = deque(sorted(nid for nid, deg in in_degree.items() if deg == 0))
    order: list[str] = []
    while ready:
        current = ready.popleft()
        order.append(current)
        for child in sorted(children[current]):
            in_degree[child] -= 1
            if in_degree[child] == 0:
                ready.append(child)

    if len(order) != len(nodes_by_id):
        cycle_nodes = sorted(nid for nid, deg in in_degree.items() if deg > 0)
        raise TemperDagError(
            "dag_cycle_detected",
            "validation",
            f"DAG {spec.dag_id!r} contains a cycle involving nodes: {cycle_nodes}.",
            context={"cycle_nodes": cycle_nodes},
        )

    return DagValidationReport(
        dag_id=spec.dag_id,
        topological_order=tuple(order),
        dependencies=MappingProxyType({nid: tuple(sorted(deps[nid])) for nid in order}),
        dependents=MappingProxyType({nid: tuple(sorted(children[nid])) for nid in order}),
    )
