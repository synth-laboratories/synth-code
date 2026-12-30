"""Strict TOML manifest loader for public Synth Code plugins."""

from __future__ import annotations

import math
import re
import tomllib
from collections.abc import Callable, Mapping, Sequence
from enum import StrEnum
from pathlib import Path
from typing import TypeVar, cast

from ..limits import LIMITS
from ..project_file import ProjectFileRefused, read_text
from .contracts import (
    MAX_DECLARATIONS,
    MAX_MANIFEST_BYTES,
    MAX_PAYLOAD_BYTES,
    PUBLIC_SDK_API_VERSION,
    ActivationMode,
    AgentDiscoveryContract,
    AgentRoleContract,
    ApprovalTier,
    Capability,
    ClientSurface,
    ComputeMode,
    DataSourceContract,
    DependencySpec,
    EvaluatorContract,
    GrantRequestSpec,
    JsonObject,
    McpSurfaceContract,
    PlatformTarget,
    PluginKind,
    PluginManifest,
    PolicyConstraintContract,
    PolicyEffect,
    ProjectionContract,
    SdkErrorCode,
    SdkValidationError,
    ServiceContract,
    ServiceRequirementContract,
    SettingsSchemaSpec,
    SkillContract,
    ToolContract,
    TransportMode,
    TriggerContract,
    ViewContract,
    ViewDensity,
    ViewPrimitive,
    WorkflowContract,
    WorkspaceAccess,
    parse_semver,
    validate_version_range,
)
from .schemas import validate_manifest_semantics, verify_skill_integrity

__all__ = (
    "load_plugin_manifest",
    "parse_plugin_manifest",
)

_IDENTIFIER_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_TOML_LINE_RE = re.compile(r"at line (\d+)")
_WIDENING_POLICY_EFFECTS = frozenset({"allow", "grant", "permit", "widen", "elevate"})

T = TypeVar("T")
E = TypeVar("E", bound=StrEnum)

class _StrictReader:
    def __init__(self) -> None:
        self.plugin_id = "<unknown>"

    def fail(
        self,
        field: str,
        detail: str,
        *,
        code: SdkErrorCode = SdkErrorCode.MANIFEST_INVALID,
        line: int | None = None,
        expected: str | int | None = None,
        actual: str | int | None = None,
    ) -> SdkValidationError:
        return SdkValidationError(
            code, self.plugin_id, field, detail, line=line, expected=expected, actual=actual
        )

    def table(
        self, value: object, field: str, required: Sequence[str], optional: Sequence[str] = ()
    ) -> dict[str, object]:
        if not isinstance(value, dict):
            raise self.fail(field, f"expected TOML table, got {type(value).__name__}")
        result = cast(dict[str, object], value)
        req_set = set(required)
        allowed = req_set | set(optional)
        missing = sorted(req_set - result.keys())
        unknown = sorted(result.keys() - allowed)
        if missing or unknown:
            raise self.fail(
                field, f"missing fields {missing}, unknown fields {unknown}"
            )
        return result

    def identifier(self, value: object, field: str) -> str:
        if not isinstance(value, str) or _IDENTIFIER_RE.fullmatch(value) is None:
            raise self.fail(
                field, "expected lowercase identifier matching ^[a-z][a-z0-9_.-]{0,63}$"
            )
        return value

    def non_empty_str(self, value: object, field: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise self.fail(field, "expected non-empty string")
        return value

    def boolean(self, value: object, field: str) -> bool:
        if type(value) is not bool:
            raise self.fail(field, f"expected boolean, got {type(value).__name__}")
        return value

    def integer(self, value: object, field: str, *, minimum: int = 1, maximum: int = 2**31 - 1) -> int:
        if type(value) is not int or not (minimum <= value <= maximum):
            raise self.fail(field, f"expected integer in {minimum}..{maximum}")
        return value

    def number(self, value: object, field: str, *, minimum: float = 0.0, maximum: float = 1e9) -> float:
        if type(value) not in (int, float) or not math.isfinite(float(value)):
            raise self.fail(field, "expected finite number")
        num = float(value)
        if not (minimum <= num <= maximum):
            raise self.fail(field, f"expected number in {minimum}..{maximum}")
        return num

    def choice(
        self,
        value: object,
        field: str,
        enum_cls: type[E],
        *,
        error_code: SdkErrorCode = SdkErrorCode.MANIFEST_INVALID,
    ) -> E:
        if not isinstance(value, str):
            raise self.fail(field, f"expected {enum_cls.__name__} string", code=error_code)
        try:
            return enum_cls(value)
        except ValueError as exc:
            raise self.fail(
                field,
                f"unknown {enum_cls.__name__} value {value!r}",
                code=error_code,
                actual=value,
            ) from exc

    def array(self, value: object, field: str, parse: Callable[[object, str], T]) -> tuple[T, ...]:
        if not isinstance(value, list):
            raise self.fail(field, "expected array")
        if len(value) > MAX_DECLARATIONS:
            raise self.fail(field, f"array exceeds {MAX_DECLARATIONS} declarations")
        return tuple(parse(item, f"{field}[{idx}]") for idx, item in enumerate(value))

    def unique(self, values: tuple[T, ...], field: str) -> tuple[T, ...]:
        if len(values) != len(set(values)):
            raise self.fail(field, "duplicate entries are not allowed")
        return values

    def identifiers(self, value: object, field: str) -> tuple[str, ...]:
        return self.unique(self.array(value, field, self.identifier), field)

    def strings(self, value: object, field: str) -> tuple[str, ...]:
        return self.array(value, field, self.non_empty_str)

    def parse_dependency(self, value: object, field: str) -> DependencySpec:
        tbl = self.table(
            value, field, ("package_id", "version_range"), ("optional", "interface_version")
        )
        pkg_id = self.identifier(tbl["package_id"], f"{field}.package_id")
        ver_range = self.non_empty_str(tbl["version_range"], f"{field}.version_range")
        validate_version_range(ver_range, plugin_id=self.plugin_id, field=f"{field}.version_range")
        optional = (
            self.boolean(tbl["optional"], f"{field}.optional") if "optional" in tbl else False
        )
        iface = (
            self.integer(tbl["interface_version"], f"{field}.interface_version")
            if "interface_version" in tbl
            else None
        )
        return DependencySpec(pkg_id, ver_range, optional, iface)

    def parse_grants(self, value: object, field: str) -> GrantRequestSpec:
        tbl = self.table(
            value,
            field,
            ("capabilities",),
            ("workspace_access", "network", "compute_mode", "max_seeds", "max_steps", "max_compute_usd"),
        )
        caps = self.unique(
            self.array(
                tbl["capabilities"],
                f"{field}.capabilities",
                lambda item, f: self.choice(
                    item, f, Capability, error_code=SdkErrorCode.CAPABILITY_UNKNOWN
                ),
            ),
            f"{field}.capabilities",
        )
        ws = (
            self.choice(tbl["workspace_access"], f"{field}.workspace_access", WorkspaceAccess)
            if "workspace_access" in tbl
            else WorkspaceAccess.NONE
        )
        network = self.boolean(tbl["network"], f"{field}.network") if "network" in tbl else False
        compute = (
            self.choice(tbl["compute_mode"], f"{field}.compute_mode", ComputeMode)
            if "compute_mode" in tbl
            else ComputeMode.DISABLED
        )
        max_seeds = (
            self.integer(tbl["max_seeds"], f"{field}.max_seeds", minimum=1, maximum=100_000)
            if "max_seeds" in tbl
            else None
        )
        max_steps = (
            self.integer(tbl["max_steps"], f"{field}.max_steps", minimum=1, maximum=10_000_000)
            if "max_steps" in tbl
            else None
        )
        max_usd = (
            self.number(tbl["max_compute_usd"], f"{field}.max_compute_usd", minimum=0.0, maximum=1000.0)
            if "max_compute_usd" in tbl
            else None
        )
        return GrantRequestSpec(
            capabilities=frozenset(caps),
            workspace_access=ws,
            network=network,
            compute_mode=compute,
            max_seeds=max_seeds,
            max_steps=max_steps,
            max_compute_usd=max_usd,
        )

    def parse_service(self, value: object, field: str) -> ServiceContract:
        tbl = self.table(
            value,
            field,
            ("id", "interface", "version", "methods", "input_schema_ref", "output_schema_ref"),
            ("scope", "optional"),
        )
        methods = self.identifiers(tbl["methods"], f"{field}.methods")
        if not methods:
            raise self.fail(f"{field}.methods", "service must declare at least one method")
        return ServiceContract(
            id=self.identifier(tbl["id"], f"{field}.id"),
            interface=self.identifier(tbl["interface"], f"{field}.interface"),
            version=self.integer(tbl["version"], f"{field}.version"),
            methods=methods,
            input_schema_ref=self.identifier(tbl["input_schema_ref"], f"{field}.input_schema_ref"),
            output_schema_ref=self.identifier(
                tbl["output_schema_ref"], f"{field}.output_schema_ref"
            ),
            scope=self.non_empty_str(tbl["scope"], f"{field}.scope") if "scope" in tbl else "project",
            optional=self.boolean(tbl["optional"], f"{field}.optional") if "optional" in tbl else False,
        )

    def parse_requirement(self, value: object, field: str) -> ServiceRequirementContract:
        tbl = self.table(
            value, field, ("interface", "version_range"), ("scope", "optional", "provider")
        )
        version_range = self.non_empty_str(tbl["version_range"], f"{field}.version_range")
        validate_version_range(version_range, plugin_id=self.plugin_id, field=f"{field}.version_range")
        return ServiceRequirementContract(
            interface=self.identifier(tbl["interface"], f"{field}.interface"),
            version_range=version_range,
            scope=self.non_empty_str(tbl["scope"], f"{field}.scope") if "scope" in tbl else "project",
            optional=self.boolean(tbl["optional"], f"{field}.optional") if "optional" in tbl else False,
            provider=self.identifier(tbl["provider"], f"{field}.provider") if "provider" in tbl else None,
        )

    def parse_agent(self, value: object, field: str) -> AgentRoleContract:
        tbl = self.table(
            value,
            field,
            (
                "id",
                "display_name",
                "purpose",
                "context_sources",
                "context_budget_tokens",
                "skills",
                "wake_conditions",
                "allowed_tools",
                "message_targets",
            ),
            ("denied_actions", "delegation_limit"),
        )
        return AgentRoleContract(
            id=self.identifier(tbl["id"], f"{field}.id"),
            display_name=self.non_empty_str(tbl["display_name"], f"{field}.display_name"),
            purpose=self.non_empty_str(tbl["purpose"], f"{field}.purpose"),
            context_sources=self.identifiers(tbl["context_sources"], f"{field}.context_sources"),
            context_budget_tokens=self.integer(
                tbl["context_budget_tokens"], f"{field}.context_budget_tokens", minimum=128, maximum=500_000
            ),
            skills=self.identifiers(tbl["skills"], f"{field}.skills"),
            wake_conditions=self.strings(tbl["wake_conditions"], f"{field}.wake_conditions"),
            allowed_tools=self.identifiers(tbl["allowed_tools"], f"{field}.allowed_tools"),
            message_targets=self.identifiers(tbl["message_targets"], f"{field}.message_targets"),
            denied_actions=(
                self.identifiers(tbl["denied_actions"], f"{field}.denied_actions")
                if "denied_actions" in tbl
                else ()
            ),
            delegation_limit=(
                self.integer(tbl["delegation_limit"], f"{field}.delegation_limit", minimum=0, maximum=16)
                if "delegation_limit" in tbl
                else 0
            ),
        )

    def parse_tool(self, value: object, field: str) -> ToolContract:
        tbl = self.table(
            value, field,
            ("id", "name", "description", "approval", "input_schema_ref", "output_schema_ref"),
            ("compute_exposure", "aliases", "intents"),
        )
        return ToolContract(
            id=self.identifier(tbl["id"], f"{field}.id"),
            name=self.identifier(tbl["name"], f"{field}.name"),
            description=self.non_empty_str(tbl["description"], f"{field}.description"),
            approval=self.choice(tbl["approval"], f"{field}.approval", ApprovalTier),
            input_schema_ref=self.identifier(tbl["input_schema_ref"], f"{field}.input_schema_ref"),
            output_schema_ref=self.identifier(tbl["output_schema_ref"], f"{field}.output_schema_ref"),
            compute_exposure=self.non_empty_str(tbl["compute_exposure"], f"{field}.compute_exposure") if "compute_exposure" in tbl else "none",
            aliases=self.strings(tbl["aliases"], f"{field}.aliases") if "aliases" in tbl else (),
            intents=self.strings(tbl["intents"], f"{field}.intents") if "intents" in tbl else (),
        )

    def _safe_rel_path(self, value: object, field: str) -> str:
        path = self.non_empty_str(value, field)
        if "\x00" in path or path.startswith("/") or "\\" in path or ".." in Path(path).parts:
            raise self.fail(field, "path must be a safe relative POSIX path")
        return path

    def parse_skill(self, value: object, field: str) -> SkillContract:
        tbl = self.table(
            value, field, ("id", "path", "audience", "description"),
            ("uri", "sha256", "size_bytes", "references", "reference_digests", "reference_sizes"),
        )
        path = self._safe_rel_path(tbl["path"], f"{field}.path")
        uri = self.non_empty_str(tbl["uri"], f"{field}.uri") if "uri" in tbl else None
        if uri is not None and not uri.startswith("skill://"):
            raise self.fail(f"{field}.uri", "skill uri must start with skill://")
        sha = self.non_empty_str(tbl["sha256"], f"{field}.sha256") if "sha256" in tbl else None
        if sha is not None and _SHA256_RE.fullmatch(sha) is None:
            raise self.fail(f"{field}.sha256", "skill sha256 must be 64 lowercase hex characters")
        size = self.integer(tbl["size_bytes"], f"{field}.size_bytes", minimum=1, maximum=MAX_PAYLOAD_BYTES) if "size_bytes" in tbl else None
        refs = tuple(self._safe_rel_path(r, f"{field}.references") for r in self.strings(tbl["references"], f"{field}.references")) if "references" in tbl else ()
        ref_set, ref_digests, ref_sizes = set(refs), {}, {}
        for key, raw_map, is_digest in (("reference_digests", tbl.get("reference_digests"), True), ("reference_sizes", tbl.get("reference_sizes"), False)):
            if raw_map is None:
                continue
            if not isinstance(raw_map, dict):
                raise self.fail(f"{field}.{key}", f"{key} must be a table")
            for rk, rv in raw_map.items():
                rpath = self._safe_rel_path(rk, f"{field}.{key}")
                if rpath not in ref_set:
                    raise self.fail(f"{field}.{key}", f"undeclared skill reference {rpath!r}")
                if is_digest:
                    dval = self.non_empty_str(rv, f"{field}.{key}.{rpath}")
                    if _SHA256_RE.fullmatch(dval) is None:
                        raise self.fail(f"{field}.{key}.{rpath}", "reference sha256 must be 64 lowercase hex characters")
                    ref_digests[rpath] = dval
                else:
                    ref_sizes[rpath] = self.integer(rv, f"{field}.{key}.{rpath}", minimum=1, maximum=MAX_PAYLOAD_BYTES)
        return SkillContract(
            id=self.identifier(tbl["id"], f"{field}.id"), path=path,
            audience=self.non_empty_str(tbl["audience"], f"{field}.audience"),
            description=self.non_empty_str(tbl["description"], f"{field}.description"),
            uri=uri, sha256=sha, size_bytes=size, references=refs,
            reference_digests=ref_digests, reference_sizes=ref_sizes,
        )

    def parse_agent_discovery(self, value: object, field: str) -> AgentDiscoveryContract:
        tbl = self.table(value, field, ("summary",), ("intents", "aliases", "limitations", "default_skill"))
        return AgentDiscoveryContract(
            summary=self.non_empty_str(tbl["summary"], f"{field}.summary"),
            intents=self.strings(tbl["intents"], f"{field}.intents") if "intents" in tbl else (),
            aliases=self.strings(tbl["aliases"], f"{field}.aliases") if "aliases" in tbl else (),
            limitations=self.strings(tbl["limitations"], f"{field}.limitations") if "limitations" in tbl else (),
            default_skill=self.identifier(tbl["default_skill"], f"{field}.default_skill") if "default_skill" in tbl else None,
        )

    def parse_mcp_surface(self, value: object, field: str) -> McpSurfaceContract:
        tbl = self.table(value, field, (), ("expose", "tools", "docs", "skills", "ui_apps", "resources"))
        tools = self.identifiers(tbl["tools"], f"{field}.tools") if "tools" in tbl else ()
        docs = tuple(self._safe_rel_path(p, f"{field}.docs") for p in self.strings(tbl["docs"], f"{field}.docs")) if "docs" in tbl else ()
        skills = self.identifiers(tbl["skills"], f"{field}.skills") if "skills" in tbl else ()
        ui_apps = self.strings(tbl["ui_apps"], f"{field}.ui_apps") if "ui_apps" in tbl else ()
        resources = self.strings(tbl["resources"], f"{field}.resources") if "resources" in tbl else ()
        expose = (
            self.boolean(tbl["expose"], f"{field}.expose")
            if "expose" in tbl
            else bool(tools or docs or skills or ui_apps or resources)
        )
        return McpSurfaceContract(
            tools=tools, docs=docs, skills=skills, ui_apps=ui_apps, resources=resources, expose=expose,
        )

    def parse_source(self, value: object, field: str) -> DataSourceContract:
        tbl = self.table(
            value,
            field,
            ("id", "dialect", "dialect_version", "schema_ref", "transport", "max_payload_bytes"),
            ("max_tail_bytes",),
        )
        transport = self.choice(tbl["transport"], f"{field}.transport", TransportMode)
        max_payload = self.integer(
            tbl["max_payload_bytes"], f"{field}.max_payload_bytes", maximum=MAX_PAYLOAD_BYTES
        )
        max_tail = (
            self.integer(tbl["max_tail_bytes"], f"{field}.max_tail_bytes", maximum=MAX_PAYLOAD_BYTES)
            if "max_tail_bytes" in tbl
            else None
        )
        if transport is TransportMode.OFFSET_APPEND and max_tail is None:
            raise self.fail(
                f"{field}.max_tail_bytes", "offset_append sources must declare max_tail_bytes"
            )
        return DataSourceContract(
            id=self.identifier(tbl["id"], f"{field}.id"),
            dialect=self.identifier(tbl["dialect"], f"{field}.dialect"),
            dialect_version=self.integer(tbl["dialect_version"], f"{field}.dialect_version"),
            schema_ref=self.identifier(tbl["schema_ref"], f"{field}.schema_ref"),
            transport=transport,
            max_payload_bytes=max_payload,
            max_tail_bytes=max_tail,
        )

    def parse_view(self, value: object, field: str) -> ViewContract:
        tbl = self.table(
            value,
            field,
            ("id", "title", "source_id", "primitive", "density", "surfaces", "text_fallback"),
            ("pill_summary_template", "fields", "units"),
        )
        surfaces = self.unique(
            self.array(
                tbl["surfaces"],
                f"{field}.surfaces",
                lambda item, f: self.choice(item, f, ClientSurface),
            ),
            f"{field}.surfaces",
        )
        if not surfaces:
            raise self.fail(f"{field}.surfaces", "view must declare at least one surface")
        units_raw = tbl.get("units", {})
        if not isinstance(units_raw, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in units_raw.items()
        ):
            raise self.fail(f"{field}.units", "units must be a string-to-string table")
        return ViewContract(
            id=self.identifier(tbl["id"], f"{field}.id"),
            title=self.non_empty_str(tbl["title"], f"{field}.title"),
            source_id=self.identifier(tbl["source_id"], f"{field}.source_id"),
            primitive=self.choice(tbl["primitive"], f"{field}.primitive", ViewPrimitive),
            density=self.choice(tbl["density"], f"{field}.density", ViewDensity),
            surfaces=surfaces,
            text_fallback=self.non_empty_str(tbl["text_fallback"], f"{field}.text_fallback"),
            pill_summary_template=(
                self.non_empty_str(tbl["pill_summary_template"], f"{field}.pill_summary_template")
                if "pill_summary_template" in tbl
                else None
            ),
            fields=self.identifiers(tbl["fields"], f"{field}.fields") if "fields" in tbl else (),
            units=dict(units_raw),
        )

    def parse_trigger(self, value: object, field: str) -> TriggerContract:
        tbl = self.table(
            value,
            field,
            ("id", "event_type", "target_roles"),
            ("filter_fields", "cooldown_seconds", "max_concurrency", "dedupe_key_fields"),
        )
        roles = self.identifiers(tbl["target_roles"], f"{field}.target_roles")
        if not roles:
            raise self.fail(f"{field}.target_roles", "trigger must declare at least one target role")
        dedupe = (
            self.identifiers(tbl["dedupe_key_fields"], f"{field}.dedupe_key_fields")
            if "dedupe_key_fields" in tbl
            else ("event_id",)
        )
        if not dedupe:
            raise self.fail(f"{field}.dedupe_key_fields", "dedupe_key_fields cannot be empty")
        return TriggerContract(
            id=self.identifier(tbl["id"], f"{field}.id"),
            event_type=self.identifier(tbl["event_type"], f"{field}.event_type"),
            target_roles=roles,
            filter_fields=(
                self.identifiers(tbl["filter_fields"], f"{field}.filter_fields")
                if "filter_fields" in tbl
                else ()
            ),
            cooldown_seconds=(
                self.integer(tbl["cooldown_seconds"], f"{field}.cooldown_seconds", minimum=0, maximum=86400)
                if "cooldown_seconds" in tbl
                else 0
            ),
            max_concurrency=(
                self.integer(tbl["max_concurrency"], f"{field}.max_concurrency", minimum=1, maximum=64)
                if "max_concurrency" in tbl
                else 1
            ),
            dedupe_key_fields=dedupe,
        )

    def parse_workflow(self, value: object, field: str) -> WorkflowContract:
        tbl = self.table(
            value,
            field,
            ("id", "steps", "input_schema_ref", "output_schema_ref"),
            ("max_steps", "max_seeds", "resumable"),
        )
        steps = self.identifiers(tbl["steps"], f"{field}.steps")
        if not steps:
            raise self.fail(f"{field}.steps", "workflow must declare at least one step")
        return WorkflowContract(
            id=self.identifier(tbl["id"], f"{field}.id"),
            steps=steps,
            input_schema_ref=self.identifier(tbl["input_schema_ref"], f"{field}.input_schema_ref"),
            output_schema_ref=self.identifier(
                tbl["output_schema_ref"], f"{field}.output_schema_ref"
            ),
            max_steps=(
                self.integer(tbl["max_steps"], f"{field}.max_steps", minimum=1, maximum=10_000_000)
                if "max_steps" in tbl
                else 100
            ),
            max_seeds=(
                self.integer(tbl["max_seeds"], f"{field}.max_seeds", minimum=1, maximum=100_000)
                if "max_seeds" in tbl
                else 12
            ),
            resumable=self.boolean(tbl["resumable"], f"{field}.resumable") if "resumable" in tbl else True,
        )

    def parse_evaluator(self, value: object, field: str) -> EvaluatorContract:
        tbl = self.table(
            value,
            field,
            (
                "id",
                "metric_names",
                "pairing_keys",
                "estimator",
                "confidence_level",
                "min_pairs",
                "input_schema_ref",
                "output_schema_ref",
            ),
        )
        metrics = self.identifiers(tbl["metric_names"], f"{field}.metric_names")
        pairing = self.identifiers(tbl["pairing_keys"], f"{field}.pairing_keys")
        if not metrics or not pairing:
            raise self.fail(field, "evaluator requires non-empty metric_names and pairing_keys")
        conf = self.number(tbl["confidence_level"], f"{field}.confidence_level", minimum=0.5, maximum=0.999)
        return EvaluatorContract(
            id=self.identifier(tbl["id"], f"{field}.id"),
            metric_names=metrics,
            pairing_keys=pairing,
            estimator=self.non_empty_str(tbl["estimator"], f"{field}.estimator"),
            confidence_level=conf,
            min_pairs=self.integer(tbl["min_pairs"], f"{field}.min_pairs", minimum=1, maximum=100_000),
            input_schema_ref=self.identifier(tbl["input_schema_ref"], f"{field}.input_schema_ref"),
            output_schema_ref=self.identifier(
                tbl["output_schema_ref"], f"{field}.output_schema_ref"
            ),
        )

    def parse_projection(self, value: object, field: str) -> ProjectionContract:
        tbl = self.table(
            value, field, ("id", "source_events", "state_schema_ref"), ("deterministic_replay",)
        )
        events = self.identifiers(tbl["source_events"], f"{field}.source_events")
        if not events:
            raise self.fail(f"{field}.source_events", "projection requires at least one source event")
        return ProjectionContract(
            id=self.identifier(tbl["id"], f"{field}.id"),
            source_events=events,
            state_schema_ref=self.identifier(tbl["state_schema_ref"], f"{field}.state_schema_ref"),
            deterministic_replay=(
                self.boolean(tbl["deterministic_replay"], f"{field}.deterministic_replay")
                if "deterministic_replay" in tbl
                else True
            ),
        )

    def parse_policy(self, value: object, field: str) -> PolicyConstraintContract:
        tbl = self.table(
            value,
            field,
            ("id", "target_capability", "effect", "reason"),
            ("max_budget_usd", "max_seeds", "max_steps"),
        )
        raw_effect = tbl["effect"]
        if isinstance(raw_effect, str) and raw_effect.lower() in _WIDENING_POLICY_EFFECTS:
            raise self.fail(
                f"{field}.effect",
                f"policy constraint cannot widen grants with effect {raw_effect!r}; only deny/require_approval/limit are allowed",
                code=SdkErrorCode.POLICY_WIDENING_FORBIDDEN,
                actual=raw_effect,
            )
        return PolicyConstraintContract(
            id=self.identifier(tbl["id"], f"{field}.id"),
            target_capability=self.choice(
                tbl["target_capability"],
                f"{field}.target_capability",
                Capability,
                error_code=SdkErrorCode.CAPABILITY_UNKNOWN,
            ),
            effect=self.choice(raw_effect, f"{field}.effect", PolicyEffect),
            reason=self.non_empty_str(tbl["reason"], f"{field}.reason"),
            max_budget_usd=(
                self.number(tbl["max_budget_usd"], f"{field}.max_budget_usd", minimum=0.0, maximum=1000.0)
                if "max_budget_usd" in tbl
                else None
            ),
            max_seeds=(
                self.integer(tbl["max_seeds"], f"{field}.max_seeds", minimum=1, maximum=100_000)
                if "max_seeds" in tbl
                else None
            ),
            max_steps=(
                self.integer(tbl["max_steps"], f"{field}.max_steps", minimum=1, maximum=10_000_000)
                if "max_steps" in tbl
                else None
            ),
        )


def _decode_toml(text: str, plugin_id: str, field: str) -> dict[str, object]:
    if len(text.encode("utf-8")) > MAX_MANIFEST_BYTES:
        raise SdkValidationError(
            SdkErrorCode.MANIFEST_INVALID,
            plugin_id,
            field,
            f"TOML exceeds {MAX_MANIFEST_BYTES} bytes",
        )
    try:
        loaded = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        match = _TOML_LINE_RE.search(str(exc))
        if match:
            line: int | None = int(match.group(1))
        elif "at end of document" in str(exc):
            line = max(1, len(text.splitlines()))
        else:
            line = None
        raise SdkValidationError(
            SdkErrorCode.MANIFEST_INVALID, plugin_id, field, str(exc), line=line
        ) from exc
    return cast(dict[str, object], loaded)


def parse_plugin_manifest(
    toml_text: str,
    *,
    views_toml: Mapping[str, str] | None = None,
    enforce_current_api: bool = True,
) -> PluginManifest:
    """Parse and strictly validate a public SDK `plugin.toml` plus optional `views/*.toml`."""
    reader = _StrictReader()
    doc = _decode_toml(toml_text, "<unknown>", "plugin.toml")
    reader.plugin_id = reader.identifier(doc.get("id"), "id")
    root = reader.table(
        doc,
        "plugin.toml",
        ("id", "version", "sdk_api", "min_host_version", "kind", "activation", "grants"),
        (
            "description",
            "author",
            "entrypoint",
            "surfaces",
            "platforms",
            "dependencies",
            "settings",
            "services",
            "requires",
            "agent",
            "agents",
            "mcp",
            "tools",
            "skills",
            "data_sources",
            "views",
            "triggers",
            "workflows",
            "evaluators",
            "projections",
            "policies",
            "schemas",
        ),
    )
    version = str(parse_semver(str(root["version"]), plugin_id=reader.plugin_id, field="version"))
    min_host = str(
        parse_semver(
            str(root["min_host_version"]), plugin_id=reader.plugin_id, field="min_host_version"
        )
    )
    sdk_api = reader.integer(root["sdk_api"], "sdk_api", minimum=1, maximum=1000)
    if enforce_current_api and sdk_api != PUBLIC_SDK_API_VERSION:
        raise reader.fail(
            "sdk_api",
            f"unsupported public SDK API version {sdk_api}",
            code=SdkErrorCode.API_INCOMPATIBLE,
            expected=PUBLIC_SDK_API_VERSION,
            actual=sdk_api,
        )
    kind = reader.choice(root["kind"], "kind", PluginKind)
    activation = reader.choice(root["activation"], "activation", ActivationMode)
    description = (
        reader.non_empty_str(root["description"], "description")
        if "description" in root
        else ""
    )
    author = reader.non_empty_str(root["author"], "author") if "author" in root else "local"
    entrypoint = (
        reader.non_empty_str(root["entrypoint"], "entrypoint") if "entrypoint" in root else None
    )
    if entrypoint is not None and ":" not in entrypoint:
        raise reader.fail("entrypoint", "expected 'module.py:register' entrypoint format")
    surfaces = (
        reader.unique(
            reader.array(
                root["surfaces"], "surfaces", lambda item, f: reader.choice(item, f, ClientSurface)
            ),
            "surfaces",
        )
        if "surfaces" in root
        else (ClientSurface.HEADLESS,)
    )
    platforms = (
        reader.unique(
            reader.array(
                root["platforms"],
                "platforms",
                lambda item, f: reader.choice(item, f, PlatformTarget),
            ),
            "platforms",
        )
        if "platforms" in root
        else (PlatformTarget.ANY,)
    )
    grants = reader.parse_grants(root["grants"], "grants")
    settings: SettingsSchemaSpec | None = None
    if "settings" in root:
        stbl = reader.table(root["settings"], "settings", ("defaults", "schema"))
        if not isinstance(stbl["defaults"], dict) or not isinstance(stbl["schema"], dict):
            raise reader.fail("settings", "settings.defaults and settings.schema must be tables")
        settings = SettingsSchemaSpec(
            defaults=cast(JsonObject, stbl["defaults"]),
            schema=cast(JsonObject, stbl["schema"]),
        )
    raw_schemas = root.get("schemas", {})
    if not isinstance(raw_schemas, dict):
        raise reader.fail("schemas", "expected [schemas] table")
    schemas: dict[str, JsonObject] = {}
    for ref, schema_val in raw_schemas.items():
        reader.identifier(ref, f"schemas.{ref}")
        if not isinstance(schema_val, dict):
            raise reader.fail(f"schemas.{ref}", "schema entry must be a table")
        schemas[ref] = cast(JsonObject, schema_val)

    views_list = list(reader.array(root.get("views", []), "views", reader.parse_view))
    if views_toml:
        for rel_name, view_text in sorted(views_toml.items()):
            vdoc = _decode_toml(view_text, reader.plugin_id, rel_name)
            views_list.append(reader.parse_view(vdoc, rel_name))

    manifest = PluginManifest(
        id=reader.plugin_id,
        version=version,
        sdk_api=sdk_api,
        min_host_version=min_host,
        kind=kind,
        activation=activation,
        description=description,
        author=author,
        entrypoint=entrypoint,
        surfaces=surfaces,
        platforms=platforms,
        dependencies=reader.array(root.get("dependencies", []), "dependencies", reader.parse_dependency),
        grants=grants,
        settings=settings,
        services=reader.array(root.get("services", []), "services", reader.parse_service),
        requires=reader.array(root.get("requires", []), "requires", reader.parse_requirement),
        agents=reader.array(root.get("agents", []), "agents", reader.parse_agent),
        tools=reader.array(root.get("tools", []), "tools", reader.parse_tool),
        skills=reader.array(root.get("skills", []), "skills", reader.parse_skill),
        data_sources=reader.array(root.get("data_sources", []), "data_sources", reader.parse_source),
        views=tuple(views_list),
        triggers=reader.array(root.get("triggers", []), "triggers", reader.parse_trigger),
        workflows=reader.array(root.get("workflows", []), "workflows", reader.parse_workflow),
        evaluators=reader.array(root.get("evaluators", []), "evaluators", reader.parse_evaluator),
        projections=reader.array(root.get("projections", []), "projections", reader.parse_projection),
        policies=reader.array(root.get("policies", []), "policies", reader.parse_policy),
        schemas=schemas,
        agent=reader.parse_agent_discovery(root["agent"], "agent") if "agent" in root else None,
        mcp=reader.parse_mcp_surface(root["mcp"], "mcp") if "mcp" in root else None,
    )
    validate_manifest_semantics(manifest)
    return manifest


def load_plugin_manifest(
    plugin_dir: Path, *, enforce_current_api: bool = True
) -> PluginManifest:
    """Load a plugin manifest and any declarative `views/*.toml` without executing code."""
    manifest_path = plugin_dir / "plugin.toml"
    if not manifest_path.is_file() or manifest_path.is_symlink():
        raise SdkValidationError(
            SdkErrorCode.MANIFEST_INVALID,
            plugin_dir.name,
            "plugin.toml",
            "missing regular plugin.toml file",
        )
    views_toml: dict[str, str] = {}
    views_dir = plugin_dir / "views"
    if views_dir.is_dir() and not views_dir.is_symlink():
        for view_file in sorted(views_dir.glob("*.toml")):
            if view_file.is_symlink():
                raise SdkValidationError(
                    SdkErrorCode.MANIFEST_INVALID,
                    plugin_dir.name,
                    f"views/{view_file.name}",
                    "view file cannot be a symlink",
                )
            views_toml[f"views/{view_file.name}"] = _package_text(plugin_dir, f"views/{view_file.name}")
    manifest = parse_plugin_manifest(
        _package_text(plugin_dir, "plugin.toml"),
        views_toml=views_toml,
        enforce_current_api=enforce_current_api,
    )
    verify_skill_integrity(manifest, plugin_dir)
    return manifest


def _package_text(plugin_dir: Path, name: str) -> str:
    try:
        text = read_text(plugin_dir, name, limit=LIMITS.context_config_bytes)
    except ProjectFileRefused as error:
        raise SdkValidationError(
            SdkErrorCode.MANIFEST_INVALID, plugin_dir.name, name, error.code.words
        ) from error
    if text is None:
        raise SdkValidationError(SdkErrorCode.MANIFEST_INVALID, plugin_dir.name, name, "file is gone")
    return text
