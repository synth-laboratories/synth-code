"""Bounded JSON Schema Draft 2020-12 catalog, typed RPC boundary, and static AST import guard."""

from __future__ import annotations

import ast
import hashlib
import hmac
import json
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from jsonschema import Draft202012Validator, SchemaError, ValidationError

from ..project_file import ProjectFileRefused, read
from .contracts import (
    MAX_PAYLOAD_BYTES,
    ApprovalTier,
    Capability,
    JsonObject,
    PluginKind,
    PluginManifest,
    SdkErrorCode,
    SdkValidationError,
    ServiceContract,
)
from .harness_interfaces import HARNESS_PREFIX, StepInterface, step_interface

__all__ = (
    "RpcCallReceipt",
    "SchemaCatalog",
    "TypedRpcBoundary",
    "assert_no_private_sdk_imports",
    "validate_manifest_semantics",
    "verify_skill_integrity",
)

_JSON_MAX_DEPTH = 24
_JSON_MAX_NODES = 4096
_SCHEMA_MAX_NODES = 384
_SCHEMA_MAX_BYTES = 32768
_SCHEMA_MAX_COUNT = 64
_DRAFT_2020_12 = "https://json-schema.org/draft/2020-12/schema"
_UNBOUNDED_SCHEMA_KEYWORDS = frozenset(
    {
        "$ref",
        "$dynamicRef",
        "pattern",
        "patternProperties",
        "uniqueItems",
        "contains",
        "unevaluatedItems",
        "unevaluatedProperties",
    }
)
_SCHEMA_MAPPINGS = frozenset({"properties", "dependentSchemas", "$defs"})
_SCHEMA_ARRAYS = frozenset({"allOf", "anyOf", "oneOf", "prefixItems"})
_SCHEMA_CHILDREN = frozenset(
    {"additionalProperties", "items", "propertyNames", "not", "if", "then", "else"}
)

class _JsonByteBudgetError(ValueError):
    def __init__(self, lower_bound: int) -> None:
        self.lower_bound = lower_bound
        super().__init__(f"JSON text exceeds byte budget ({lower_bound} bytes)")


def _check_json_bounds(value: object, *, max_chars: int, max_nodes: int) -> None:
    nodes = 0
    text_chars = 0

    def walk(node: object, depth: int) -> None:
        nonlocal nodes, text_chars
        nodes += 1
        if depth > _JSON_MAX_DEPTH or nodes > max_nodes:
            raise ValueError(f"JSON exceeds depth {_JSON_MAX_DEPTH} or {max_nodes} nodes")
        if type(node) is str:
            text_chars += len(node)
            if text_chars > max_chars:
                raise _JsonByteBudgetError(text_chars)
            return
        if node is None or type(node) is bool:
            return
        if type(node) is int and node.bit_length() <= 4096:
            return
        if type(node) is float and math.isfinite(node):
            return
        if type(node) is list:
            for item in node:
                walk(item, depth + 1)
            return
        if type(node) is dict:
            for key, item in node.items():
                if type(key) is not str:
                    raise ValueError("JSON object keys must be strings")
                walk(key, depth + 1)
                walk(item, depth + 1)
            return
        raise ValueError(f"unsupported JSON value type {type(node).__name__}")

    walk(value, 0)


def _check_schema_vocabulary(schema: object) -> None:
    if not isinstance(schema, dict):
        return
    blocked = _UNBOUNDED_SCHEMA_KEYWORDS.intersection(schema)
    if blocked:
        raise ValueError(f"schema uses disallowed unbounded keywords {sorted(blocked)}")
    if "$schema" in schema and schema["$schema"] != _DRAFT_2020_12:
        raise ValueError(f"expected JSON Schema dialect {_DRAFT_2020_12}")
    for key, child in schema.items():
        if key in _SCHEMA_MAPPINGS and isinstance(child, dict):
            for nested in child.values():
                _check_schema_vocabulary(nested)
        elif key in _SCHEMA_ARRAYS and isinstance(child, list):
            for nested in child:
                _check_schema_vocabulary(nested)
        elif key in _SCHEMA_CHILDREN:
            _check_schema_vocabulary(child)


def _canonical_json_bytes(
    value: object, *, plugin_id: str, subject: str, code: SdkErrorCode, max_bytes: int
) -> bytes:
    try:
        if type(value) is not dict:
            raise ValueError("expected a JSON object")
        _check_json_bounds(value, max_chars=max_bytes, max_nodes=_JSON_MAX_NODES)
        encoded = json.dumps(
            value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    except _JsonByteBudgetError as exc:
        raise SdkValidationError(
            code,
            plugin_id,
            subject,
            "JSON payload exceeds byte budget",
            expected=max_bytes,
            actual=exc.lower_bound,
        ) from exc
    except (ValueError, TypeError) as exc:
        raise SdkValidationError(code, plugin_id, subject, str(exc)) from exc
    if len(encoded) > max_bytes:
        raise SdkValidationError(
            code,
            plugin_id,
            subject,
            "encoded JSON payload exceeds byte budget",
            expected=max_bytes,
            actual=len(encoded),
        )
    return encoded


class SchemaCatalog:
    """Bounded Draft 2020-12 JSON Schema registry for public plugin contracts."""

    def __init__(self, plugin_id: str, schemas: Mapping[str, JsonObject]) -> None:
        self._plugin_id = plugin_id
        self._validators: dict[str, Draft202012Validator] = {}
        self._raw: dict[str, JsonObject] = {}
        if len(schemas) > _SCHEMA_MAX_COUNT:
            raise SdkValidationError(
                SdkErrorCode.SCHEMA_INVALID,
                plugin_id,
                "schemas",
                f"declared schema count exceeds {_SCHEMA_MAX_COUNT}",
                expected=_SCHEMA_MAX_COUNT,
                actual=len(schemas),
            )
        for ref, schema in schemas.items():
            try:
                if type(schema) is not dict:
                    raise ValueError("expected JSON Schema object")
                _check_json_bounds(schema, max_chars=_SCHEMA_MAX_BYTES, max_nodes=_SCHEMA_MAX_NODES)
                _check_schema_vocabulary(schema)
                encoded = json.dumps(
                    schema, ensure_ascii=False, allow_nan=False, separators=(",", ":")
                ).encode("utf-8")
                if len(encoded) > _SCHEMA_MAX_BYTES:
                    raise _JsonByteBudgetError(len(encoded))
                cloned = json.loads(encoded)
                Draft202012Validator.check_schema(cloned)
            except (SchemaError, ValueError) as exc:
                detail = exc.message if isinstance(exc, SchemaError) else str(exc)
                raise SdkValidationError(
                    SdkErrorCode.SCHEMA_INVALID, plugin_id, f"schemas.{ref}", detail
                ) from exc
            self._raw[ref] = cloned
            self._validators[ref] = Draft202012Validator(cloned)

    @property
    def refs(self) -> frozenset[str]:
        return frozenset(self._validators)

    def require(self, ref: str, subject: str) -> None:
        if ref not in self._validators:
            raise SdkValidationError(
                SdkErrorCode.SCHEMA_INVALID,
                self._plugin_id,
                subject,
                f"unknown schema reference {ref!r}",
                actual=ref,
            )

    def validate_object(
        self,
        ref: str,
        subject: str,
        value: object,
        *,
        error_code: SdkErrorCode,
        max_bytes: int = MAX_PAYLOAD_BYTES,
    ) -> tuple[JsonObject, bytes]:
        self.require(ref, subject)
        encoded = _canonical_json_bytes(
            value,
            plugin_id=self._plugin_id,
            subject=subject,
            code=error_code,
            max_bytes=max_bytes,
        )
        decoded = cast(JsonObject, json.loads(encoded.decode("utf-8")))
        try:
            self._validators[ref].validate(decoded)
        except ValidationError as exc:
            path = ".".join(str(part) for part in exc.absolute_path) or "<root>"
            raise SdkValidationError(
                error_code,
                self._plugin_id,
                f"{subject}.{path}",
                f"schema {ref!r} violation ({exc.validator}): {exc.message}",
                expected=ref,
            ) from exc
        return decoded, encoded


@dataclass(frozen=True, slots=True)
class RpcCallReceipt:
    """Immutable receipt proving both request and response schemas were checked."""

    call_id: str
    plugin_id: str
    subject: str
    input_schema_ref: str
    output_schema_ref: str
    input_digest: str
    output_digest: str
    output: JsonObject


class TypedRpcBoundary:
    """Enforces schema validation and defensive copying at both ends of typed calls."""

    def __init__(self, plugin_id: str, catalog: SchemaCatalog) -> None:
        self._plugin_id = plugin_id
        self._catalog = catalog
        self._seq = 0

    def call(
        self,
        *,
        subject: str,
        input_schema_ref: str,
        output_schema_ref: str,
        payload: JsonObject,
        handler: Callable[[JsonObject], JsonObject],
        max_bytes: int = MAX_PAYLOAD_BYTES,
    ) -> RpcCallReceipt:
        validated_in, in_bytes = self._catalog.validate_object(
            input_schema_ref,
            f"{subject}.input",
            payload,
            error_code=SdkErrorCode.INPUT_INVALID,
            max_bytes=max_bytes,
        )
        raw_out = handler(validated_in)
        validated_out, out_bytes = self._catalog.validate_object(
            output_schema_ref,
            f"{subject}.output",
            raw_out,
            error_code=SdkErrorCode.OUTPUT_INVALID,
            max_bytes=max_bytes,
        )
        self._seq += 1
        in_digest = hashlib.sha256(in_bytes).hexdigest()
        out_digest = hashlib.sha256(out_bytes).hexdigest()
        call_id = f"{self._plugin_id}:{subject}:{self._seq}:{in_digest[:12]}"
        return RpcCallReceipt(
            call_id=call_id,
            plugin_id=self._plugin_id,
            subject=subject,
            input_schema_ref=input_schema_ref,
            output_schema_ref=output_schema_ref,
            input_digest=in_digest,
            output_digest=out_digest,
            output=validated_out,
        )


# ---------------------------------------------------------------------------
# Static AST private-SDK import ban
# ---------------------------------------------------------------------------


def _is_private_sdk_module(name: str | None) -> bool:
    if not name:
        return False
    parts = [part for part in name.split(".") if part]
    return "_sdk" in parts or "synth_code_plugins._sdk" in name


def assert_no_private_sdk_imports(plugin_dir: Path, *, plugin_id: str = "<unknown>") -> None:
    """Statically verify zero Python files under `plugin_dir` import private `_sdk`."""
    if not plugin_dir.is_dir():
        return
    for py_path in sorted(plugin_dir.rglob("*.py")):
        if "__pycache__" in py_path.parts:
            continue
        rel = py_path.relative_to(plugin_dir).as_posix()
        try:
            source = py_path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=rel)
        except (OSError, UnicodeDecodeError, SyntaxError) as exc:
            line = exc.lineno if isinstance(exc, SyntaxError) else None
            raise SdkValidationError(
                SdkErrorCode.MANIFEST_INVALID,
                plugin_id,
                rel,
                f"unable to parse Python source: {exc}",
                line=line,
            ) from exc
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if _is_private_sdk_module(alias.name):
                        raise SdkValidationError(
                            SdkErrorCode.PRIVATE_SDK_FORBIDDEN,
                            plugin_id,
                            rel,
                            f"private SDK import {alias.name!r} is forbidden in public plugins",
                            line=node.lineno,
                            actual=alias.name,
                        )
            elif isinstance(node, ast.ImportFrom):
                if _is_private_sdk_module(node.module) or any(
                    _is_private_sdk_module(alias.name) for alias in node.names
                ):
                    target = node.module or ",".join(a.name for a in node.names)
                    raise SdkValidationError(
                        SdkErrorCode.PRIVATE_SDK_FORBIDDEN,
                        plugin_id,
                        rel,
                        f"private SDK import from {target!r} is forbidden in public plugins",
                        line=node.lineno,
                        actual=target,
                    )
            elif isinstance(node, ast.Call):
                callee = None
                if isinstance(node.func, ast.Name) and node.func.id == "__import__":
                    callee = "__import__"
                elif isinstance(node.func, ast.Attribute) and node.func.attr == "import_module":
                    callee = "import_module"
                if callee and node.args and isinstance(node.args[0], ast.Constant):
                    arg_val = node.args[0].value
                    if isinstance(arg_val, str) and _is_private_sdk_module(arg_val):
                        raise SdkValidationError(
                            SdkErrorCode.PRIVATE_SDK_FORBIDDEN,
                            plugin_id,
                            rel,
                            f"dynamic private SDK import {arg_val!r} is forbidden",
                            line=node.lineno,
                            actual=arg_val,
                        )



def _check_harness_service(manifest: PluginManifest, service: ServiceContract) -> None:
    """A ``harness.*`` service replaces a part of the agent, so it is named, whole and asked for."""
    if not service.interface.startswith(HARNESS_PREFIX):
        return
    field = f"services.{service.id}"
    interface = step_interface(service.interface)
    if interface is None:
        raise SdkValidationError(
            SdkErrorCode.MANIFEST_INVALID, manifest.id, f"{field}.interface",
            f"unknown harness interface {service.interface!r}; expected one of {', '.join(StepInterface)}",
            actual=service.interface,
        )
    if service.methods != (interface.method,):
        raise SdkValidationError(
            SdkErrorCode.MANIFEST_INVALID, manifest.id, f"{field}.methods",
            f"{service.interface} has the one method {interface.method!r}",
        )
    if Capability.HARNESS_SERVICE not in manifest.grants.capabilities:
        raise SdkValidationError(
            SdkErrorCode.MANIFEST_INVALID, manifest.id, "grants.capabilities",
            f"{service.interface} must request the harness_service capability",
        )


def validate_manifest_semantics(manifest: PluginManifest) -> None:
    pid = manifest.id
    catalog = SchemaCatalog(pid, manifest.schemas)
    source_ids = {s.id for s in manifest.data_sources}

    def _check_unique(items: Sequence[str], field: str) -> None:
        if len(items) != len(set(items)):
            raise SdkValidationError(
                SdkErrorCode.MANIFEST_INVALID, pid, field, "duplicate contract IDs"
            )

    _check_unique([d.package_id for d in manifest.dependencies], "dependencies")
    _check_unique([s.id for s in manifest.services], "services")
    _check_unique([a.id for a in manifest.agents], "agents")
    _check_unique([t.id for t in manifest.tools], "tools")
    _check_unique([k.id for k in manifest.skills], "skills")
    _check_unique([s.id for s in manifest.data_sources], "data_sources")
    _check_unique([v.id for v in manifest.views], "views")
    _check_unique([t.id for t in manifest.triggers], "triggers")
    _check_unique([w.id for w in manifest.workflows], "workflows")
    _check_unique([e.id for e in manifest.evaluators], "evaluators")
    _check_unique([p.id for p in manifest.projections], "projections")
    _check_unique([p.id for p in manifest.policies], "policies")

    for svc in manifest.services:
        catalog.require(svc.input_schema_ref, f"services.{svc.id}.input_schema_ref")
        catalog.require(svc.output_schema_ref, f"services.{svc.id}.output_schema_ref")
        _check_harness_service(manifest, svc)
    for tool in manifest.tools:
        catalog.require(tool.input_schema_ref, f"tools.{tool.id}.input_schema_ref")
        catalog.require(tool.output_schema_ref, f"tools.{tool.id}.output_schema_ref")
        if (
            tool.approval is ApprovalTier.PAID_SPEND
            and Capability.COMPUTE_REQUEST not in manifest.grants.capabilities
        ):
            raise SdkValidationError(
                SdkErrorCode.MANIFEST_INVALID,
                pid,
                f"tools.{tool.id}.approval",
                "paid_spend tool requires compute_request capability",
            )
    for src in manifest.data_sources:
        catalog.require(src.schema_ref, f"data_sources.{src.id}.schema_ref")
    for view in manifest.views:
        if view.source_id not in source_ids:
            raise SdkValidationError(
                SdkErrorCode.MANIFEST_INVALID,
                pid,
                f"views.{view.id}.source_id",
                f"references undeclared data source {view.source_id!r}",
                actual=view.source_id,
            )
    for wf in manifest.workflows:
        catalog.require(wf.input_schema_ref, f"workflows.{wf.id}.input_schema_ref")
        catalog.require(wf.output_schema_ref, f"workflows.{wf.id}.output_schema_ref")
    for ev in manifest.evaluators:
        catalog.require(ev.input_schema_ref, f"evaluators.{ev.id}.input_schema_ref")
        catalog.require(ev.output_schema_ref, f"evaluators.{ev.id}.output_schema_ref")
    for proj in manifest.projections:
        catalog.require(proj.state_schema_ref, f"projections.{proj.id}.state_schema_ref")

    if manifest.settings is not None:
        settings_cat = SchemaCatalog(pid, {"settings": manifest.settings.schema})
        settings_cat.validate_object(
            "settings",
            "settings.defaults",
            dict(manifest.settings.defaults),
            error_code=SdkErrorCode.MANIFEST_INVALID,
        )

    if manifest.kind is PluginKind.DATA_ONLY:
        if manifest.entrypoint is not None:
            raise SdkValidationError(
                SdkErrorCode.MANIFEST_INVALID,
                pid,
                "entrypoint",
                "data_only plugins cannot declare an executable Python entrypoint",
            )
        forbidden = manifest.grants.capabilities & {
            Capability.SUBPROCESS,
            Capability.COMPUTE_REQUEST,
            Capability.WORKSPACE_WRITE,
            Capability.NETWORK,
        }
        if forbidden:
            raise SdkValidationError(
                SdkErrorCode.PERMISSION_DENIED,
                pid,
                "grants.capabilities",
                f"data_only plugin cannot request executable capabilities {sorted(c.value for c in forbidden)}",
            )
    if manifest.views and Capability.UI_SLOTS not in manifest.grants.capabilities:
        raise SdkValidationError(
            SdkErrorCode.MANIFEST_INVALID,
            pid,
            "grants.capabilities",
            "plugins declaring views must request the ui_slots capability",
        )
    if manifest.kind is PluginKind.BACKEND_ONLY and manifest.views:
        raise SdkValidationError(
            SdkErrorCode.MANIFEST_INVALID,
            pid,
            "views",
            "backend_only plugins cannot declare UI views; use multi_client or data_only",
        )
    if manifest.grants.network and Capability.NETWORK not in manifest.grants.capabilities:
        raise SdkValidationError(
            SdkErrorCode.MANIFEST_INVALID,
            pid,
            "grants.network",
            "network=true requires the network capability",
        )
    skill_ids = {s.id for s in manifest.skills}
    if (
        manifest.agent is not None
        and manifest.agent.default_skill is not None
        and manifest.agent.default_skill not in skill_ids
    ):
        raise SdkValidationError(
            SdkErrorCode.MANIFEST_INVALID,
            pid,
            "agent.default_skill",
            f"references undeclared skill {manifest.agent.default_skill!r}",
            actual=manifest.agent.default_skill,
        )
    if manifest.mcp is not None:
        tool_ids = {t.id for t in manifest.tools} | {t.name for t in manifest.tools}
        for exported_tool in manifest.mcp.tools:
            if exported_tool not in tool_ids:
                raise SdkValidationError(
                    SdkErrorCode.MANIFEST_INVALID,
                    pid,
                    "mcp.tools",
                    f"references undeclared tool {exported_tool!r}",
                    actual=exported_tool,
                )
        for exported_skill in manifest.mcp.skills:
            if exported_skill not in skill_ids:
                raise SdkValidationError(
                    SdkErrorCode.MANIFEST_INVALID,
                    pid,
                    "mcp.skills",
                    f"references undeclared skill {exported_skill!r}",
                    actual=exported_skill,
                )


def _is_safe_rel_path(rel_path: str) -> bool:
    return bool(rel_path) and "\x00" not in rel_path and not rel_path.startswith("/") and "\\" not in rel_path and ".." not in Path(rel_path).parts


def _skill_bytes(plugin_dir: Path, name: str, plugin_id: str, field: str) -> bytes:
    try:
        data = read(plugin_dir, name, limit=MAX_PAYLOAD_BYTES)
    except ProjectFileRefused as error:
        raise SdkValidationError(
            SdkErrorCode.MANIFEST_INVALID, plugin_id, field, error.code.words
        ) from error
    if data is None:
        raise SdkValidationError(
            SdkErrorCode.MANIFEST_INVALID, plugin_id, field, f"file {name!r} is missing"
        )
    return data


def verify_skill_integrity(manifest: PluginManifest, plugin_dir: Path) -> dict[str, str]:
    """Verify declared `[[skills]]` SHA-256 and byte-size digests and safe containment fail-closed."""
    root = plugin_dir.resolve()
    verified: dict[str, str] = {}
    for skill in manifest.skills:
        if not _is_safe_rel_path(skill.path):
            raise SdkValidationError(
                SdkErrorCode.MANIFEST_INVALID,
                manifest.id,
                f"skills.{skill.id}.path",
                f"skill file {skill.path!r} must be a safe relative POSIX path",
            )
        target = plugin_dir / skill.path
        if target.is_symlink():
            raise SdkValidationError(
                SdkErrorCode.MANIFEST_INVALID,
                manifest.id,
                f"skills.{skill.id}.path",
                f"skill file {skill.path!r} cannot be a symlink",
            )
        ref_set = set(skill.references)
        extra_digests = sorted(set(skill.reference_digests) - ref_set)
        if extra_digests:
            raise SdkValidationError(
                SdkErrorCode.MANIFEST_INVALID,
                manifest.id,
                f"skills.{skill.id}.reference_digests",
                f"undeclared skill reference digest entries: {', '.join(extra_digests)}",
            )
        extra_sizes = sorted(set(skill.reference_sizes) - ref_set)
        if extra_sizes:
            raise SdkValidationError(
                SdkErrorCode.MANIFEST_INVALID,
                manifest.id,
                f"skills.{skill.id}.reference_sizes",
                f"undeclared skill reference size entries: {', '.join(extra_sizes)}",
            )
        needs_digest = skill.sha256 is not None or skill.size_bytes is not None
        if not target.exists():
            if needs_digest or skill.references or skill.reference_digests or skill.reference_sizes:
                raise SdkValidationError(
                    SdkErrorCode.MANIFEST_INVALID,
                    manifest.id,
                    f"skills.{skill.id}.path",
                    f"pinned skill file {skill.path!r} is missing",
                )
            continue
        if not target.is_file() or not target.resolve().is_relative_to(root):
            raise SdkValidationError(
                SdkErrorCode.MANIFEST_INVALID,
                manifest.id,
                f"skills.{skill.id}.path",
                f"skill file {skill.path!r} must be a regular file inside plugin root",
            )
        data = _skill_bytes(plugin_dir, skill.path, manifest.id, f"skills.{skill.id}.path")
        actual_size = len(data)
        actual_sha = hashlib.sha256(data).hexdigest()
        if skill.size_bytes is not None and actual_size != skill.size_bytes:
            raise SdkValidationError(
                SdkErrorCode.MANIFEST_INVALID,
                manifest.id,
                f"skills.{skill.id}.size_bytes",
                f"skill file {skill.path!r} size mismatch",
                expected=skill.size_bytes,
                actual=actual_size,
            )
        if skill.sha256 is not None and not hmac.compare_digest(actual_sha, skill.sha256):
            raise SdkValidationError(
                SdkErrorCode.MANIFEST_INVALID,
                manifest.id,
                f"skills.{skill.id}.sha256",
                f"skill file {skill.path!r} SHA-256 digest mismatch",
                expected=skill.sha256,
                actual=actual_sha,
            )
        verified[skill.path] = actual_sha
        for ref_rel in sorted(skill.references):
            if not _is_safe_rel_path(ref_rel):
                raise SdkValidationError(
                    SdkErrorCode.MANIFEST_INVALID,
                    manifest.id,
                    f"skills.{skill.id}.references",
                    f"skill reference {ref_rel!r} must be a safe relative POSIX path",
                )
            ref_target = plugin_dir / ref_rel
            if ref_target.is_symlink() or not ref_target.is_file() or not ref_target.resolve().is_relative_to(root):
                raise SdkValidationError(
                    SdkErrorCode.MANIFEST_INVALID,
                    manifest.id,
                    f"skills.{skill.id}.references",
                    f"skill reference {ref_rel!r} must be a regular file inside plugin root",
                )
            expected_ref_sha = skill.reference_digests.get(ref_rel)
            if skill.sha256 is not None and expected_ref_sha is None:
                raise SdkValidationError(
                    SdkErrorCode.MANIFEST_INVALID,
                    manifest.id,
                    f"skills.{skill.id}.reference_digests",
                    f"pinned skill reference {ref_rel!r} must declare a sha256 digest",
                )
            ref_data = _skill_bytes(plugin_dir, ref_rel, manifest.id, f"skills.{skill.id}.references")
            ref_size = len(ref_data)
            ref_sha = hashlib.sha256(ref_data).hexdigest()
            expected_ref_size = skill.reference_sizes.get(ref_rel)
            if expected_ref_size is not None and ref_size != expected_ref_size:
                raise SdkValidationError(
                    SdkErrorCode.MANIFEST_INVALID,
                    manifest.id,
                    f"skills.{skill.id}.reference_sizes",
                    f"skill reference {ref_rel!r} size mismatch",
                    expected=expected_ref_size,
                    actual=ref_size,
                )
            if expected_ref_sha is not None and not hmac.compare_digest(ref_sha, expected_ref_sha):
                raise SdkValidationError(
                    SdkErrorCode.MANIFEST_INVALID,
                    manifest.id,
                    f"skills.{skill.id}.reference_digests",
                    f"skill reference {ref_rel!r} SHA-256 digest mismatch",
                    expected=expected_ref_sha,
                    actual=ref_sha,
                )
            verified[ref_rel] = ref_sha
    if manifest.mcp is not None:
        for doc_rel in manifest.mcp.docs:
            doc_target = plugin_dir / doc_rel
            if not _is_safe_rel_path(doc_rel) or doc_target.is_symlink():
                raise SdkValidationError(
                    SdkErrorCode.MANIFEST_INVALID,
                    manifest.id,
                    "mcp.docs",
                    f"declared doc {doc_rel!r} must be a safe relative path without symlinks",
                )
            if manifest.mcp.expose and (
                not doc_target.is_file() or not doc_target.resolve().is_relative_to(root)
            ):
                raise SdkValidationError(
                    SdkErrorCode.MANIFEST_INVALID,
                    manifest.id,
                    "mcp.docs",
                    f"exposed MCP doc {doc_rel!r} must be a regular file inside plugin root",
                )
    return verified

