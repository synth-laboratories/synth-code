"""Typed contracts, schemas, and serialization models for `.synth-env` research environment bundles (SUB-602)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final

from synth_code.plugin_sdk.bundle_models import LockedDependency
from synth_code.plugin_sdk.contracts import (
    AgentRoleContract,
    Capability,
    ClientSurface,
    ComputeMode,
    GrantRequestSpec,
    PluginKind,
    WorkspaceAccess,
    parse_semver,
)
from synth_code.research_platform.evaluators import DecisionRule
from synth_code.research_platform.workflows import (
    ArtifactType,
    WorkflowGraph,
    WorkflowNodeSpec,
    WorkflowResourceLimits,
    validate_workflow_graph,
)

from .scrub import SCRUB_POLICY_VERSION, ScrubReport

__all__ = (
    "ENV_ARCHIVE_SUFFIX",
    "ENV_BUNDLE_SCHEMA",
    "ENV_LOCK_FILENAME",
    "ENV_LOCK_SCHEMA",
    "ENV_MANIFEST_FILENAME",
    "EnvDefaultsSpec",
    "EnvErrorCode",
    "EnvEvaluatorSpec",
    "EnvLockfile",
    "EnvManifest",
    "EnvPluginRef",
    "EnvRoleSpec",
    "EnvSkillSpec",
    "EnvViewSpec",
    "EnvWorkflowSpec",
    "ExecutionMode",
    "PublicDatasetRef",
    "ResearchEnvError",
    "ResearchEnvSpec",
    "VerifiedEnvBundle",
    "canonical_json_bytes",
    "validate_relpath",
)

ENV_BUNDLE_SCHEMA: Final[str] = "synth.research-env.v1"
ENV_LOCK_SCHEMA: Final[str] = "synth.research-env-lock.v1"
ENV_MANIFEST_FILENAME: Final[str] = "env.manifest.json"
ENV_LOCK_FILENAME: Final[str] = "env.lock.json"
ENV_ARCHIVE_SUFFIX: Final[str] = ".synth-env"


class ExecutionMode(StrEnum):
    """Explicitly separates deterministic recorded replay from live fresh scoring."""

    RECORDED_REPLAY = "recorded_replay"
    FRESH_SCORING = "fresh_scoring"


class EnvErrorCode(StrEnum):
    """Typed fail-closed error codes for environment packaging, verification, and activation."""

    BUNDLE_INVALID = "bundle_invalid"
    UNSAFE_PATH = "unsafe_path"
    DIGEST_MISMATCH = "digest_mismatch"
    TAMPERED_INPUT = "tampered_input"
    SCRUB_FAILED = "scrub_failed"
    DEPENDENCY_UNSUPPORTED = "dependency_unsupported"
    HOST_INCOMPATIBLE = "host_incompatible"
    CAPABILITY_UNKNOWN = "capability_unknown"
    GRANT_REQUIRED = "grant_required"
    GRANT_INHERITANCE_FORBIDDEN = "grant_inheritance_forbidden"
    FRESH_SCORING_NOT_AUTHORIZED = "fresh_scoring_not_authorized"
    NOT_INSTALLED = "not_installed"
    ALREADY_INSTALLED = "already_installed"
    ROLLBACK_UNAVAILABLE = "rollback_unavailable"
    REPRODUCTION_MISMATCH = "reproduction_mismatch"


class ResearchEnvError(ValueError):
    """Structured boundary error raised on invalid, tampered, or unauthorized environments."""

    def __init__(
        self,
        code: EnvErrorCode,
        subject: str,
        detail: str,
        *,
        expected: str | None = None,
        actual: str | None = None,
    ) -> None:
        self.code = code
        self.subject = subject
        self.detail = detail
        self.expected = expected
        self.actual = actual
        super().__init__(f"[{code.value}] {subject}: {detail}")


def canonical_json_bytes(data: Mapping[str, Any]) -> bytes:
    """Serialize a mapping into canonical deterministic UTF-8 JSON bytes."""
    return (json.dumps(data, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")


def validate_relpath(raw: str, subject: str) -> str:
    """Reject absolute paths, Windows drives, null bytes, backslashes, and `..` traversal."""
    if not raw or "\x00" in raw or "\\" in raw:
        raise ResearchEnvError(EnvErrorCode.UNSAFE_PATH, subject, f"unsafe path {raw!r}")
    normalized = raw[2:] if raw.startswith("./") else raw
    if normalized.startswith("/") or (len(normalized) >= 2 and normalized[1] == ":"):
        raise ResearchEnvError(
            EnvErrorCode.UNSAFE_PATH, subject, f"absolute path {raw!r} is forbidden"
        )
    parts = Path(normalized).parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise ResearchEnvError(
            EnvErrorCode.UNSAFE_PATH, subject, f"path traversal {raw!r} is forbidden"
        )
    return "/".join(parts)


def _grants_to_dict(grants: GrantRequestSpec) -> dict[str, Any]:
    return {
        "capabilities": sorted(c.value for c in grants.capabilities),
        "workspace_access": grants.workspace_access.value,
        "network": grants.network,
        "compute_mode": grants.compute_mode.value,
        "max_seeds": grants.max_seeds,
        "max_steps": grants.max_steps,
        "max_compute_usd": grants.max_compute_usd,
    }


def _grants_from_dict(data: Mapping[str, Any], subject: str) -> GrantRequestSpec:
    caps: set[Capability] = set()
    for raw_cap in data["capabilities"]:
        try:
            caps.add(Capability(raw_cap))
        except ValueError as exc:
            raise ResearchEnvError(
                EnvErrorCode.CAPABILITY_UNKNOWN,
                subject,
                f"unknown capability {raw_cap!r}",
                actual=str(raw_cap),
            ) from exc
    return GrantRequestSpec(
        capabilities=frozenset(caps),
        workspace_access=WorkspaceAccess(str(data["workspace_access"])),
        network=bool(data["network"]),
        compute_mode=ComputeMode(str(data["compute_mode"])),
        max_seeds=int(data["max_seeds"]) if data.get("max_seeds") is not None else None,
        max_steps=int(data["max_steps"]) if data.get("max_steps") is not None else None,
        max_compute_usd=(
            float(data["max_compute_usd"]) if data.get("max_compute_usd") is not None else None
        ),
    )


@dataclass(frozen=True, slots=True)
class EnvPluginRef:
    """Bundled compatible plugin entry pinned by content SHA-256."""

    plugin_id: str
    version: str
    root_relpath: str
    content_digest: str
    kind: PluginKind
    executable: bool
    dependencies: tuple[LockedDependency, ...]
    requested_grants: GrantRequestSpec

    def to_dict(self) -> dict[str, Any]:
        return {
            "plugin_id": self.plugin_id,
            "version": self.version,
            "root_relpath": self.root_relpath,
            "content_digest": self.content_digest,
            "kind": self.kind.value,
            "executable": self.executable,
            "dependencies": [d.to_dict() for d in self.dependencies],
            "requested_grants": _grants_to_dict(self.requested_grants),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EnvPluginRef:
        pid = str(data["plugin_id"])
        return cls(
            plugin_id=pid,
            version=str(data["version"]),
            root_relpath=validate_relpath(str(data["root_relpath"]), pid),
            content_digest=str(data["content_digest"]),
            kind=PluginKind(str(data["kind"])),
            executable=bool(data["executable"]),
            dependencies=tuple(LockedDependency.from_dict(d) for d in data["dependencies"]),
            requested_grants=_grants_from_dict(data["requested_grants"], pid),
        )


@dataclass(frozen=True, slots=True)
class EnvRoleSpec:
    """Portable agent role definition (e.g. Statistician, Advisor)."""

    id: str
    display_name: str
    purpose: str
    context_sources: tuple[str, ...]
    context_budget_tokens: int
    skills: tuple[str, ...]
    wake_conditions: tuple[str, ...]
    allowed_tools: tuple[str, ...]
    message_targets: tuple[str, ...]
    denied_actions: tuple[str, ...] = ()
    delegation_limit: int = 0

    def to_contract(self) -> AgentRoleContract:
        return AgentRoleContract(
            id=self.id,
            display_name=self.display_name,
            purpose=self.purpose,
            context_sources=self.context_sources,
            context_budget_tokens=self.context_budget_tokens,
            skills=self.skills,
            wake_conditions=self.wake_conditions,
            allowed_tools=self.allowed_tools,
            message_targets=self.message_targets,
            denied_actions=self.denied_actions,
            delegation_limit=self.delegation_limit,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "display_name": self.display_name,
            "purpose": self.purpose,
            "context_sources": list(self.context_sources),
            "context_budget_tokens": self.context_budget_tokens,
            "skills": list(self.skills),
            "wake_conditions": list(self.wake_conditions),
            "allowed_tools": list(self.allowed_tools),
            "message_targets": list(self.message_targets),
            "denied_actions": list(self.denied_actions),
            "delegation_limit": self.delegation_limit,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EnvRoleSpec:
        return cls(
            id=str(data["id"]),
            display_name=str(data["display_name"]),
            purpose=str(data["purpose"]),
            context_sources=tuple(str(x) for x in data["context_sources"]),
            context_budget_tokens=int(data["context_budget_tokens"]),
            skills=tuple(str(x) for x in data["skills"]),
            wake_conditions=tuple(str(x) for x in data["wake_conditions"]),
            allowed_tools=tuple(str(x) for x in data["allowed_tools"]),
            message_targets=tuple(str(x) for x in data["message_targets"]),
            denied_actions=tuple(str(x) for x in data.get("denied_actions", ())),
            delegation_limit=int(data.get("delegation_limit", 0)),
        )


@dataclass(frozen=True, slots=True)
class EnvSkillSpec:
    """Bundled agent skill document pinned by SHA-256."""

    id: str
    relpath: str
    audience: str
    description: str
    sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "relpath": self.relpath,
            "audience": self.audience,
            "description": self.description,
            "sha256": self.sha256,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EnvSkillSpec:
        sid = str(data["id"])
        return cls(
            id=sid,
            relpath=validate_relpath(str(data["relpath"]), sid),
            audience=str(data["audience"]),
            description=str(data["description"]),
            sha256=str(data["sha256"]),
        )


@dataclass(frozen=True, slots=True)
class EnvViewSpec:
    """Declarative multi-surface evidence view packaged with the environment."""

    view_id: str
    title: str
    view_kind: str
    source_id: str
    relpath: str
    primary_metric_key: str
    surfaces: tuple[ClientSurface, ...]
    units: Mapping[str, str]

    def __post_init__(self) -> None:
        object.__setattr__(self, "units", MappingProxyType(dict(self.units)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "view_id": self.view_id,
            "title": self.title,
            "view_kind": self.view_kind,
            "source_id": self.source_id,
            "relpath": self.relpath,
            "primary_metric_key": self.primary_metric_key,
            "surfaces": [s.value for s in self.surfaces],
            "units": dict(sorted(self.units.items())),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EnvViewSpec:
        vid = str(data["view_id"])
        return cls(
            view_id=vid,
            title=str(data["title"]),
            view_kind=str(data["view_kind"]),
            source_id=str(data["source_id"]),
            relpath=validate_relpath(str(data["relpath"]), vid),
            primary_metric_key=str(data["primary_metric_key"]),
            surfaces=tuple(ClientSurface(str(s)) for s in data["surfaces"]),
            units={str(k): str(v) for k, v in data["units"].items()},
        )


@dataclass(frozen=True, slots=True)
class EnvWorkflowSpec:
    """Serialized validated research workflow DAG definition."""

    workflow_id: str
    graph: WorkflowGraph
    graph_sha256: str

    def __post_init__(self) -> None:
        validate_workflow_graph(self.graph)
        actual = self.graph.graph_sha256()
        if self.graph_sha256 != actual:
            raise ResearchEnvError(
                EnvErrorCode.DIGEST_MISMATCH,
                self.workflow_id,
                "workflow graph_sha256 does not match serialized DAG",
                expected=self.graph_sha256,
                actual=actual,
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "workflow_id": self.workflow_id,
            "nodes": [n.to_dict() for n in self.graph.nodes],
            "limits": self.graph.limits.to_dict(),
            "graph_sha256": self.graph_sha256,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EnvWorkflowSpec:
        nodes = tuple(
            WorkflowNodeSpec(
                node_id=str(n["node_id"]),
                kind=str(n["kind"]),
                output_type=ArtifactType(str(n["output_type"])),
                depends_on=tuple(str(d) for d in n.get("depends_on", ())),
                input_types={
                    str(k): ArtifactType(str(v)) for k, v in n.get("input_types", {}).items()
                },
                estimated_cost_usd_micros=int(n.get("estimated_cost_usd_micros", 0)),
                max_retries=int(n.get("max_retries", 1)),
                required_grants=frozenset(str(g) for g in n.get("required_grants", ())),
                allow_partial_upstream=bool(n.get("allow_partial_upstream", False)),
            )
            for n in data["nodes"]
        )
        lim = data["limits"]
        limits = WorkflowResourceLimits(
            max_cost_usd_micros=int(lim["max_cost_usd_micros"]),
            node_cost_cap_usd_micros=int(lim["node_cost_cap_usd_micros"]),
            max_concurrency=int(lim["max_concurrency"]),
            max_retries_per_node=int(lim["max_retries_per_node"]),
            max_total_nodes=int(lim["max_total_nodes"]),
        )
        graph = WorkflowGraph(workflow_id=str(data["workflow_id"]), nodes=nodes, limits=limits)
        return cls(
            workflow_id=graph.workflow_id,
            graph=graph,
            graph_sha256=str(data["graph_sha256"]),
        )


@dataclass(frozen=True, slots=True)
class EnvEvaluatorSpec:
    """Pinned evaluator configuration and pre-declared decision rule."""

    evaluator_id: str
    evaluator_name: str
    scoring_version: str
    evaluator_digest: str
    decision_rule: DecisionRule
    pairing_keys: tuple[str, ...]
    metric_names: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "evaluator_id": self.evaluator_id,
            "evaluator_name": self.evaluator_name,
            "scoring_version": self.scoring_version,
            "evaluator_digest": self.evaluator_digest,
            "decision_rule": self.decision_rule.to_dict(),
            "pairing_keys": list(self.pairing_keys),
            "metric_names": list(self.metric_names),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EnvEvaluatorSpec:
        rd = data["decision_rule"]
        rule = DecisionRule(
            min_mean_step_delta=float(rd["min_mean_step_delta"]),
            require_ci_lower_above=(
                float(rd["require_ci_lower_above"])
                if rd.get("require_ci_lower_above") is not None
                else None
            ),
            confidence_level=float(rd["confidence_level"]),
            preserve_achievements=bool(rd["preserve_achievements"]),
            min_achievement_delta=float(rd["min_achievement_delta"]),
            require_no_per_seed_achievement_loss=bool(rd["require_no_per_seed_achievement_loss"]),
            require_score_non_decreasing=bool(rd["require_score_non_decreasing"]),
            min_matched_pairs=int(rd["min_matched_pairs"]),
            estimator=str(rd["estimator"]),
        )
        return cls(
            evaluator_id=str(data["evaluator_id"]),
            evaluator_name=str(data["evaluator_name"]),
            scoring_version=str(data["scoring_version"]),
            evaluator_digest=str(data["evaluator_digest"]),
            decision_rule=rule,
            pairing_keys=tuple(str(k) for k in data["pairing_keys"]),
            metric_names=tuple(str(m) for m in data["metric_names"]),
        )


@dataclass(frozen=True, slots=True)
class PublicDatasetRef:
    """Content-addressed public dataset or fixture reference bundled with the environment."""

    dataset_id: str
    relpath: str
    sha256: str
    split: str
    seed_count: int
    max_steps: int
    is_synthetic: bool = False
    description: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "relpath", validate_relpath(self.relpath, self.dataset_id))
        if self.seed_count <= 0 or self.max_steps <= 0:
            raise ResearchEnvError(
                EnvErrorCode.BUNDLE_INVALID,
                self.dataset_id,
                "seed_count and max_steps must be positive integers",
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "dataset_id": self.dataset_id,
            "relpath": self.relpath,
            "sha256": self.sha256,
            "split": self.split,
            "seed_count": self.seed_count,
            "max_steps": self.max_steps,
            "is_synthetic": self.is_synthetic,
            "description": self.description,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PublicDatasetRef:
        return cls(
            dataset_id=str(data["dataset_id"]),
            relpath=str(data["relpath"]),
            sha256=str(data["sha256"]),
            split=str(data["split"]),
            seed_count=int(data["seed_count"]),
            max_steps=int(data["max_steps"]),
            is_synthetic=bool(data.get("is_synthetic", False)),
            description=str(data.get("description", "")),
        )


@dataclass(frozen=True, slots=True)
class EnvDefaultsSpec:
    """Versioned environment execution defaults (locked workspace, network, compute, and limits)."""

    defaults_version: str
    execution_mode: ExecutionMode
    workspace_access: WorkspaceAccess
    network: bool
    compute_mode: ComputeMode
    seeds: int
    max_steps: int
    max_compute_usd: float = 0.0
    extra: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        parse_semver(self.defaults_version, plugin_id="env_defaults", field="defaults_version")
        if self.seeds <= 0 or self.max_steps <= 0:
            raise ResearchEnvError(
                EnvErrorCode.BUNDLE_INVALID,
                "env_defaults",
                "seeds and max_steps must be positive integers",
            )
        if self.max_compute_usd < 0.0:
            raise ResearchEnvError(
                EnvErrorCode.BUNDLE_INVALID,
                "env_defaults",
                "max_compute_usd must be non-negative",
            )
        object.__setattr__(self, "extra", MappingProxyType(dict(self.extra)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "defaults_version": self.defaults_version,
            "execution_mode": self.execution_mode.value,
            "workspace_access": self.workspace_access.value,
            "network": self.network,
            "compute_mode": self.compute_mode.value,
            "seeds": self.seeds,
            "max_steps": self.max_steps,
            "max_compute_usd": self.max_compute_usd,
            "extra": dict(sorted(self.extra.items())),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EnvDefaultsSpec:
        return cls(
            defaults_version=str(data["defaults_version"]),
            execution_mode=ExecutionMode(str(data["execution_mode"])),
            workspace_access=WorkspaceAccess(str(data["workspace_access"])),
            network=bool(data["network"]),
            compute_mode=ComputeMode(str(data["compute_mode"])),
            seeds=int(data["seeds"]),
            max_steps=int(data["max_steps"]),
            max_compute_usd=float(data.get("max_compute_usd", 0.0)),
            extra=dict(data.get("extra", {})),
        )


@dataclass(frozen=True, slots=True)
class EnvManifest:
    """Complete portable manifest of a reproducible research environment."""

    schema: str
    env_id: str
    version: str
    title: str
    description: str
    sdk_api: int
    min_host_version: str
    defaults: EnvDefaultsSpec
    requested_grants: GrantRequestSpec
    dependencies: tuple[LockedDependency, ...]
    plugins: tuple[EnvPluginRef, ...]
    roles: tuple[EnvRoleSpec, ...]
    skills: tuple[EnvSkillSpec, ...]
    views: tuple[EnvViewSpec, ...]
    workflows: tuple[EnvWorkflowSpec, ...]
    evaluator: EnvEvaluatorSpec
    datasets: tuple[PublicDatasetRef, ...]

    def __post_init__(self) -> None:
        if self.schema != ENV_BUNDLE_SCHEMA:
            raise ResearchEnvError(
                EnvErrorCode.BUNDLE_INVALID,
                self.env_id,
                f"unsupported env schema {self.schema!r}",
                expected=ENV_BUNDLE_SCHEMA,
                actual=self.schema,
            )
        parse_semver(self.version, plugin_id=self.env_id, field="version")
        parse_semver(self.min_host_version, plugin_id=self.env_id, field="min_host_version")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "env_id": self.env_id,
            "version": self.version,
            "title": self.title,
            "description": self.description,
            "sdk_api": self.sdk_api,
            "min_host_version": self.min_host_version,
            "defaults": self.defaults.to_dict(),
            "requested_grants": _grants_to_dict(self.requested_grants),
            "dependencies": [d.to_dict() for d in self.dependencies],
            "plugins": [p.to_dict() for p in self.plugins],
            "roles": [r.to_dict() for r in self.roles],
            "skills": [s.to_dict() for s in self.skills],
            "views": [v.to_dict() for v in self.views],
            "workflows": [w.to_dict() for w in self.workflows],
            "evaluator": self.evaluator.to_dict(),
            "datasets": [d.to_dict() for d in self.datasets],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EnvManifest:
        env_id = str(data["env_id"])
        return cls(
            schema=str(data["schema"]),
            env_id=env_id,
            version=str(data["version"]),
            title=str(data["title"]),
            description=str(data["description"]),
            sdk_api=int(data["sdk_api"]),
            min_host_version=str(data["min_host_version"]),
            defaults=EnvDefaultsSpec.from_dict(data["defaults"]),
            requested_grants=_grants_from_dict(data["requested_grants"], env_id),
            dependencies=tuple(LockedDependency.from_dict(d) for d in data["dependencies"]),
            plugins=tuple(EnvPluginRef.from_dict(p) for p in data["plugins"]),
            roles=tuple(EnvRoleSpec.from_dict(r) for r in data["roles"]),
            skills=tuple(EnvSkillSpec.from_dict(s) for s in data["skills"]),
            views=tuple(EnvViewSpec.from_dict(v) for v in data["views"]),
            workflows=tuple(EnvWorkflowSpec.from_dict(w) for w in data["workflows"]),
            evaluator=EnvEvaluatorSpec.from_dict(data["evaluator"]),
            datasets=tuple(PublicDatasetRef.from_dict(d) for d in data["datasets"]),
        )


@dataclass(frozen=True, slots=True)
class EnvLockfile:
    """Content-addressed SHA-256 lockfile pinning every file, dataset, and dependency."""

    schema: str
    env_id: str
    version: str
    bundle_digest: str
    manifest_digest: str
    file_digests: Mapping[str, str]
    dataset_digests: Mapping[str, str]
    dependency_lock: tuple[LockedDependency, ...]
    scrub_policy_version: str = SCRUB_POLICY_VERSION
    created_at: str = ""

    def __post_init__(self) -> None:
        if self.schema != ENV_LOCK_SCHEMA:
            raise ResearchEnvError(
                EnvErrorCode.BUNDLE_INVALID,
                self.env_id,
                f"unsupported lockfile schema {self.schema!r}",
                expected=ENV_LOCK_SCHEMA,
                actual=self.schema,
            )
        object.__setattr__(
            self, "file_digests", MappingProxyType(dict(sorted(self.file_digests.items())))
        )
        object.__setattr__(
            self, "dataset_digests", MappingProxyType(dict(sorted(self.dataset_digests.items())))
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "env_id": self.env_id,
            "version": self.version,
            "bundle_digest": self.bundle_digest,
            "manifest_digest": self.manifest_digest,
            "file_digests": dict(sorted(self.file_digests.items())),
            "dataset_digests": dict(sorted(self.dataset_digests.items())),
            "dependency_lock": [d.to_dict() for d in self.dependency_lock],
            "scrub_policy_version": self.scrub_policy_version,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EnvLockfile:
        return cls(
            schema=str(data["schema"]),
            env_id=str(data["env_id"]),
            version=str(data["version"]),
            bundle_digest=str(data["bundle_digest"]),
            manifest_digest=str(data["manifest_digest"]),
            file_digests={str(k): str(v) for k, v in data["file_digests"].items()},
            dataset_digests={str(k): str(v) for k, v in data["dataset_digests"].items()},
            dependency_lock=tuple(LockedDependency.from_dict(d) for d in data["dependency_lock"]),
            scrub_policy_version=str(data.get("scrub_policy_version", SCRUB_POLICY_VERSION)),
            created_at=str(data.get("created_at", "")),
        )


@dataclass(frozen=True, slots=True)
class ResearchEnvSpec:
    """In-memory assembly spec passed to `export_environment_bundle`."""

    manifest: EnvManifest
    payload_files: Mapping[str, bytes]


@dataclass(frozen=True, slots=True)
class VerifiedEnvBundle:
    """Verified, content-addressed, scrub-clean `.synth-env` bundle ready for preview/import."""

    manifest: EnvManifest
    lockfile: EnvLockfile
    archive_path: Path
    payload_files: Mapping[str, bytes]
    scrub_report: ScrubReport
