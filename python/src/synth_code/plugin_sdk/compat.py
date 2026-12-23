"""Plugin compatibility checker and repeatable author behavioral test suite (SUB-605)."""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..versioning import HOST_RELEASE
from .bundle import DEFAULT_HOST_DEPS, verify_bundle
from .bundle_models import BundleFormat, PackageError
from .compat_examples import CompatExampleSet, build_compat_examples
from .compat_suite import run_behavioral_checks, run_plugin_pytest
from .contracts import (
    PUBLIC_SDK_API_VERSION,
    Capability,
    ClientSurface,
    JsonObject,
    PlatformTarget,
    PluginKind,
    PluginManifest,
    SdkValidationError,
    parse_semver,
    version_satisfies,
)
from .manifest import load_plugin_manifest
from .runtime import compute_plugin_tree_digest
from .schemas import SchemaCatalog, assert_no_private_sdk_imports

__all__ = (
    "COMPAT_REPORT_SCHEMA_VERSION",
    "CompatExampleSet",
    "CompatibilityCheckResult",
    "CompatibilityReport",
    "HostCompatibilityProfile",
    "ReportValidityResult",
    "build_compat_examples",
    "check_plugin_compatibility",
    "run_author_suite",
)

COMPAT_REPORT_SCHEMA_VERSION = "synth-plugin-compat-report/v1"


@dataclass(frozen=True, slots=True)
class HostCompatibilityProfile:
    host_version: str = HOST_RELEASE
    sdk_api_version: int = PUBLIC_SDK_API_VERSION
    python_version: str = f"{sys.version_info.major}.{sys.version_info.minor}"
    supported_surfaces: frozenset[ClientSurface] = frozenset(ClientSurface)
    supported_platforms: frozenset[PlatformTarget] = frozenset(
        {PlatformTarget.DARWIN_ARM64, PlatformTarget.LINUX_X86_64, PlatformTarget.ANY}
    )
    available_capabilities: frozenset[Capability] = frozenset(Capability)
    available_dependencies: Mapping[str, str] = ()  # type: ignore[assignment]
    fixture_revisions: Mapping[str, str] = ()  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if not self.available_dependencies:
            object.__setattr__(self, "available_dependencies", dict(DEFAULT_HOST_DEPS))
        if not self.fixture_revisions:
            object.__setattr__(
                self,
                "fixture_revisions",
                {"compat_suite": "v1", "craftax_fixture": "2026-12-18"},
            )

    def host_versions_map(self) -> dict[str, str]:
        return {
            "synth_code": self.host_version,
            "sdk_api": str(self.sdk_api_version),
            "python": self.python_version,
        }


@dataclass(frozen=True, slots=True)
class CompatibilityCheckResult:
    check_id: str
    category: str
    passed: bool
    severity: str
    diagnostic: str
    remediation: str
    surface: str | None = None
    platform: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "check_id": self.check_id,
            "category": self.category,
            "passed": self.passed,
            "severity": self.severity,
            "diagnostic": self.diagnostic,
            "remediation": self.remediation,
            "surface": self.surface,
            "platform": self.platform,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CompatibilityCheckResult:
        return cls(
            check_id=str(data["check_id"]),
            category=str(data["category"]),
            passed=bool(data["passed"]),
            severity=str(data["severity"]),
            diagnostic=str(data["diagnostic"]),
            remediation=str(data["remediation"]),
            surface=str(data["surface"]) if data.get("surface") is not None else None,
            platform=str(data["platform"]) if data.get("platform") is not None else None,
        )


@dataclass(frozen=True, slots=True)
class ReportValidityResult:
    valid: bool
    reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class CompatibilityReport:
    schema: str
    plugin_id: str
    plugin_version: str
    plugin_kind: PluginKind
    package_digest: str
    host_versions: Mapping[str, str]
    tested_surfaces: tuple[ClientSurface, ...]
    tested_platforms: tuple[PlatformTarget, ...]
    fixture_revisions: Mapping[str, str]
    compatible: bool
    checks: tuple[CompatibilityCheckResult, ...]
    report_digest: str

    def to_dict(self) -> dict[str, object]:
        return {
            "schema": self.schema,
            "plugin_id": self.plugin_id,
            "plugin_version": self.plugin_version,
            "plugin_kind": self.plugin_kind.value,
            "package_digest": self.package_digest,
            "host_versions": dict(sorted(self.host_versions.items())),
            "tested_surfaces": [s.value for s in self.tested_surfaces],
            "tested_platforms": [p.value for p in self.tested_platforms],
            "fixture_revisions": dict(sorted(self.fixture_revisions.items())),
            "compatible": self.compatible,
            "checks": [c.to_dict() for c in self.checks],
            "report_digest": self.report_digest,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, sort_keys=True)

    @classmethod
    def from_json(cls, raw: str) -> CompatibilityReport:
        data = json.loads(raw)
        if data.get("schema") != COMPAT_REPORT_SCHEMA_VERSION:
            raise ValueError(f"unsupported compatibility report schema {data.get('schema')!r}")
        return cls(
            schema=str(data["schema"]),
            plugin_id=str(data["plugin_id"]),
            plugin_version=str(data["plugin_version"]),
            plugin_kind=PluginKind(data["plugin_kind"]),
            package_digest=str(data["package_digest"]),
            host_versions=dict(data["host_versions"]),
            tested_surfaces=tuple(ClientSurface(s) for s in data["tested_surfaces"]),
            tested_platforms=tuple(PlatformTarget(p) for p in data["tested_platforms"]),
            fixture_revisions=dict(data["fixture_revisions"]),
            compatible=bool(data["compatible"]),
            checks=tuple(CompatibilityCheckResult.from_dict(c) for c in data["checks"]),
            report_digest=str(data["report_digest"]),
        )

    def format_summary(self) -> str:
        verdict = "COMPATIBLE" if self.compatible else "INCOMPATIBLE"
        passed = sum(1 for c in self.checks if c.passed)
        failed = [c for c in self.checks if not c.passed]
        surfaces = ", ".join(s.value for s in self.tested_surfaces) or "none"
        platforms = ", ".join(p.value for p in self.tested_platforms) or "none"
        lines = [
            f"{self.plugin_id}@{self.plugin_version} [{self.plugin_kind.value}] -> {verdict}",
            f"  digest:    {self.package_digest[:16]}...",
            f"  host:      synth_code={self.host_versions.get('synth_code')} sdk_api={self.host_versions.get('sdk_api')} python={self.host_versions.get('python')}",
            f"  surfaces:  {surfaces}",
            f"  platforms: {platforms}",
            f"  checks:    {passed}/{len(self.checks)} passed",
        ]
        for item in failed:
            lines.append(f"  FAIL [{item.check_id}] {item.diagnostic}")
            lines.append(f"       fix: {item.remediation}")
        return "\n".join(lines)

    def is_valid_for(
        self,
        *,
        package_digest: str,
        host_versions: Mapping[str, str],
        tested_surfaces: Sequence[ClientSurface] | None = None,
        fixture_revisions: Mapping[str, str] | None = None,
    ) -> ReportValidityResult:
        """Return whether this report remains valid for the exact build/host/surface/fixture tuple."""
        reasons: list[str] = []
        if package_digest != self.package_digest:
            reasons.append(
                f"package_digest changed ({self.package_digest[:12]} -> {package_digest[:12]})"
            )
        if dict(host_versions) != dict(self.host_versions):
            reasons.append(
                f"host_versions changed ({dict(self.host_versions)} -> {dict(host_versions)})"
            )
        if tested_surfaces is not None and tuple(tested_surfaces) != self.tested_surfaces:
            reasons.append(
                f"tested_surfaces changed ({[s.value for s in self.tested_surfaces]} -> {[s.value for s in tested_surfaces]})"
            )
        if fixture_revisions is not None and dict(fixture_revisions) != dict(self.fixture_revisions):
            reasons.append(
                f"fixture_revisions changed ({dict(self.fixture_revisions)} -> {dict(fixture_revisions)})"
            )
        return ReportValidityResult(valid=not reasons, reasons=tuple(reasons))


def _build_report(
    *,
    plugin_id: str,
    plugin_version: str,
    plugin_kind: PluginKind,
    package_digest: str,
    profile: HostCompatibilityProfile,
    tested_surfaces: tuple[ClientSurface, ...],
    tested_platforms: tuple[PlatformTarget, ...],
    checks: list[CompatibilityCheckResult],
) -> CompatibilityReport:
    compatible = all(c.passed for c in checks if c.severity == "error")
    host_versions = profile.host_versions_map()
    fixture_revs = dict(profile.fixture_revisions)
    canonical = {
        "schema": COMPAT_REPORT_SCHEMA_VERSION,
        "plugin_id": plugin_id,
        "plugin_version": plugin_version,
        "plugin_kind": plugin_kind.value,
        "package_digest": package_digest,
        "host_versions": host_versions,
        "tested_surfaces": [s.value for s in tested_surfaces],
        "tested_platforms": [p.value for p in tested_platforms],
        "fixture_revisions": fixture_revs,
        "compatible": compatible,
        "checks": [c.to_dict() for c in checks],
    }
    report_digest = hashlib.sha256(
        json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return CompatibilityReport(
        schema=COMPAT_REPORT_SCHEMA_VERSION,
        plugin_id=plugin_id,
        plugin_version=plugin_version,
        plugin_kind=plugin_kind,
        package_digest=package_digest,
        host_versions=host_versions,
        tested_surfaces=tested_surfaces,
        tested_platforms=tested_platforms,
        fixture_revisions=fixture_revs,
        compatible=compatible,
        checks=tuple(checks),
        report_digest=report_digest,
    )


def _check_static_manifest(
    plugin_dir: Path,
    manifest: PluginManifest,
    profile: HostCompatibilityProfile,
    checks: list[CompatibilityCheckResult],
) -> tuple[tuple[ClientSurface, ...], tuple[PlatformTarget, ...]]:
    # 1. Host API & version checks
    api_ok = manifest.sdk_api == profile.sdk_api_version
    checks.append(
        CompatibilityCheckResult(
            check_id="host_api.sdk_version",
            category="host_api",
            passed=api_ok,
            severity="error",
            diagnostic=(
                f"sdk_api={manifest.sdk_api} matches host sdk_api={profile.sdk_api_version}"
                if api_ok
                else f"plugin targets sdk_api={manifest.sdk_api}, host requires {profile.sdk_api_version}"
            ),
            remediation="Update sdk_api in plugin.toml to match the supported public SDK version.",
        )
    )
    host_ver_ok = parse_semver(profile.host_version) >= parse_semver(manifest.min_host_version)
    checks.append(
        CompatibilityCheckResult(
            check_id="host_api.min_host_version",
            category="host_api",
            passed=host_ver_ok,
            severity="error",
            diagnostic=(
                f"host {profile.host_version} satisfies min_host_version={manifest.min_host_version}"
                if host_ver_ok
                else f"plugin requires host >= {manifest.min_host_version}, host is {profile.host_version}"
            ),
            remediation="Lower min_host_version or upgrade Synth Code host.",
        )
    )

    # 2. Private _sdk import prohibition
    try:
        assert_no_private_sdk_imports(plugin_dir, plugin_id=manifest.id)
        checks.append(
            CompatibilityCheckResult(
                check_id="manifest.no_private_sdk",
                category="manifest",
                passed=True,
                severity="error",
                diagnostic="zero private _sdk imports detected",
                remediation="none",
            )
        )
    except SdkValidationError as exc:
        checks.append(
            CompatibilityCheckResult(
                check_id="manifest.no_private_sdk",
                category="manifest",
                passed=False,
                severity="error",
                diagnostic=str(exc),
                remediation="Replace private synth_code_plugins._sdk imports with synth_code.plugin_sdk.",
            )
        )

    # 3. Plugin kind classification consistency
    if manifest.kind is PluginKind.DATA_ONLY:
        kind_ok = not manifest.executable
        diag = (
            "data_only plugin declares no executable entrypoint"
            if kind_ok
            else "data_only plugin cannot declare an executable entrypoint"
        )
    elif manifest.kind is PluginKind.BACKEND_ONLY:
        kind_ok = (not manifest.views) and (ClientSurface.HEADLESS in manifest.surfaces)
        diag = (
            "backend_only plugin operates headless with no UI views"
            if kind_ok
            else "backend_only plugin must target headless surface and declare no UI views"
        )
    else:
        kind_ok = bool(manifest.views) and len(manifest.surfaces) >= 2
        diag = (
            f"multi_client plugin declares {len(manifest.views)} views across {len(manifest.surfaces)} surfaces"
            if kind_ok
            else "multi_client plugin must declare at least one view and multiple client surfaces"
        )
    checks.append(
        CompatibilityCheckResult(
            check_id="classification.kind_contract",
            category="classification",
            passed=kind_ok,
            severity="error",
            diagnostic=diag,
            remediation="Align plugin kind (data_only, backend_only, multi_client) with declared contributions.",
        )
    )

    # 4. Dependency version checks
    for dep in manifest.dependencies:
        avail = profile.available_dependencies.get(dep.package_id)
        if avail is None:
            passed = dep.optional
            diag = (
                f"optional dependency {dep.package_id} absent"
                if dep.optional
                else f"required dependency {dep.package_id} ({dep.version_range}) is missing from host"
            )
        else:
            passed = version_satisfies(avail, dep.version_range)
            diag = (
                f"dependency {dep.package_id}=={avail} satisfies {dep.version_range}"
                if passed
                else f"dependency {dep.package_id}=={avail} violates constraint {dep.version_range}"
            )
        checks.append(
            CompatibilityCheckResult(
                check_id=f"dependency.{dep.package_id}",
                category="dependency",
                passed=passed,
                severity="error",
                diagnostic=diag,
                remediation=f"Adjust dependency version_range for {dep.package_id} or provide compatible package.",
            )
        )

    # 5. Capability availability
    unsupported_caps = manifest.grants.capabilities - profile.available_capabilities
    checks.append(
        CompatibilityCheckResult(
            check_id="capability.declared_grants",
            category="capability",
            passed=not unsupported_caps,
            severity="error",
            diagnostic=(
                f"all {len(manifest.grants.capabilities)} declared capabilities are supported"
                if not unsupported_caps
                else f"host does not support capabilities {sorted(c.value for c in unsupported_caps)}"
            ),
            remediation="Remove unsupported capabilities or target a host profile that provides them.",
        )
    )

    # 6. RPC schema validation
    try:
        catalog = SchemaCatalog(manifest.id, manifest.schemas)
        rpc_refs = [
            *(t.input_schema_ref for t in manifest.tools),
            *(t.output_schema_ref for t in manifest.tools),
            *(s.input_schema_ref for s in manifest.services),
            *(s.output_schema_ref for s in manifest.services),
            *(e.input_schema_ref for e in manifest.evaluators),
            *(e.output_schema_ref for e in manifest.evaluators),
        ]
        for ref in rpc_refs:
            catalog.require(ref, f"rpc.{ref}")
        checks.append(
            CompatibilityCheckResult(
                check_id="rpc.schemas",
                category="rpc",
                passed=True,
                severity="error",
                diagnostic=f"validated {len(manifest.schemas)} bounded Draft 2020-12 RPC schemas",
                remediation="none",
            )
        )
    except SdkValidationError as exc:
        checks.append(
            CompatibilityCheckResult(
                check_id="rpc.schemas",
                category="rpc",
                passed=False,
                severity="error",
                diagnostic=str(exc),
                remediation="Fix invalid or unbounded JSON Schema definitions in [schemas].",
            )
        )

    # 7. View fallback checks
    for view in manifest.views:
        has_text = bool(view.text_fallback.strip())
        pill_ok = (ClientSurface.PILL not in view.surfaces) or bool(
            view.pill_summary_template and view.pill_summary_template.strip()
        )
        passed = has_text and pill_ok
        diag = (
            f"view {view.id!r} provides text_fallback and required surface fallbacks"
            if passed
            else f"view {view.id!r} missing required text_fallback or pill_summary_template for pill surface"
        )
        checks.append(
            CompatibilityCheckResult(
                check_id=f"view_fallback.{view.id}",
                category="view_fallback",
                passed=passed,
                severity="error",
                diagnostic=diag,
                remediation="Declare non-empty text_fallback and pill_summary_template when targeting pill surface.",
                surface=",".join(s.value for s in view.surfaces),
            )
        )

    # 8. Surface & platform matrix checks
    tested_surfaces = tuple(s for s in manifest.surfaces if s in profile.supported_surfaces)
    unsupported_surfaces = [s for s in manifest.surfaces if s not in profile.supported_surfaces]
    checks.append(
        CompatibilityCheckResult(
            check_id="surface.matrix",
            category="platform",
            passed=bool(tested_surfaces) and not unsupported_surfaces,
            severity="error",
            diagnostic=(
                f"all declared surfaces {[s.value for s in manifest.surfaces]} supported"
                if not unsupported_surfaces
                else f"unsupported surfaces declared: {[s.value for s in unsupported_surfaces]}"
            ),
            remediation="Declare only surfaces supported by the target host profile.",
        )
    )
    platform_intersection = tuple(
        p for p in manifest.platforms if p in profile.supported_platforms or p is PlatformTarget.ANY
    )
    platform_ok = bool(platform_intersection)
    checks.append(
        CompatibilityCheckResult(
            check_id="platform.matrix",
            category="platform",
            passed=platform_ok,
            severity="error",
            diagnostic=(
                f"supported platform match: {[p.value for p in platform_intersection]}"
                if platform_ok
                else f"declared platforms {[p.value for p in manifest.platforms]} do not match host {[p.value for p in sorted(profile.supported_platforms)]}"
            ),
            remediation="Add a compatible platform target or 'any' for pure-Python plugins.",
            platform=",".join(p.value for p in manifest.platforms),
        )
    )
    return tested_surfaces, platform_intersection


def check_plugin_compatibility(
    target: Path,
    *,
    profile: HostCompatibilityProfile | None = None,
    authorized: bool = False,
    run_behavioral_suite: bool = False,
    run_plugin_tests: bool = False,
    behavioral_sample_inputs: Mapping[str, JsonObject] | None = None,
) -> CompatibilityReport:
    """Inspect a plugin directory or bundle and produce a bound compatibility report."""
    prof = profile or HostCompatibilityProfile()
    checks: list[CompatibilityCheckResult] = []
    target = target.resolve()

    # Handle archive bundles by verifying & extracting into a clean temporary dir first.
    if target.is_file():
        try:
            verified = verify_bundle(
                target,
                host_api_version=prof.sdk_api_version,
                host_version=prof.host_version,
                available_dependencies=prof.available_dependencies,
            )
        except PackageError as exc:
            digest = hashlib.sha256(target.read_bytes()).hexdigest() if target.is_file() else "0" * 64
            checks.append(
                CompatibilityCheckResult(
                    check_id=f"bundle.{exc.code.value}",
                    category="manifest",
                    passed=False,
                    severity="error",
                    diagnostic=str(exc),
                    remediation="Rebuild bundle cleanly and verify SHA-256 lock, paths, capabilities, and dependencies.",
                )
            )
            return _build_report(
                plugin_id=target.stem,
                plugin_version="0.0.0",
                plugin_kind=PluginKind.DATA_ONLY,
                package_digest=digest,
                profile=prof,
                tested_surfaces=(),
                tested_platforms=(),
                checks=checks,
            )
        if verified.source_format is BundleFormat.DATA_ONLY_PACK:
            checks.append(
                CompatibilityCheckResult(
                    check_id="classification.data_only_pack",
                    category="classification",
                    passed=True,
                    severity="error",
                    diagnostic="verified data-only pack envelope with zero executable capabilities",
                    remediation="none",
                )
            )
            return _build_report(
                plugin_id=verified.metadata.plugin_id,
                plugin_version=verified.metadata.version,
                plugin_kind=PluginKind.DATA_ONLY,
                package_digest=verified.metadata.content_digest,
                profile=prof,
                tested_surfaces=verified.metadata.compatibility.surfaces,
                tested_platforms=verified.metadata.compatibility.platforms,
                checks=checks,
            )
        with tempfile.TemporaryDirectory(prefix="synth_compat_extract_") as tmp:
            extracted = Path(tmp)
            for rel, content in sorted(verified.payload_files.items()):
                dest = extracted / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(content)
            return check_plugin_compatibility(
                extracted,
                profile=prof,
                authorized=authorized,
                run_behavioral_suite=run_behavioral_suite,
                run_plugin_tests=run_plugin_tests,
                behavioral_sample_inputs=behavioral_sample_inputs,
            )

    digest = compute_plugin_tree_digest(target) if target.is_dir() else "0" * 64
    try:
        manifest = load_plugin_manifest(target, enforce_current_api=False)
    except SdkValidationError as exc:
        checks.append(
            CompatibilityCheckResult(
                check_id=f"manifest.{exc.code.value}",
                category="manifest",
                passed=False,
                severity="error",
                diagnostic=str(exc),
                remediation="Fix the manifest schema, capability declaration, or policy constraint error.",
            )
        )
        return _build_report(
            plugin_id=exc.plugin_id,
            plugin_version="0.0.0",
            plugin_kind=PluginKind.BACKEND_ONLY,
            package_digest=digest,
            profile=prof,
            tested_surfaces=(),
            tested_platforms=(),
            checks=checks,
        )

    tested_surfaces, tested_platforms = _check_static_manifest(target, manifest, prof, checks)

    if run_behavioral_suite:
        if not authorized:
            checks.append(
                CompatibilityCheckResult(
                    check_id="behavior.authorization_required",
                    category="behavior",
                    passed=False,
                    severity="error",
                    diagnostic="behavioral tests for third-party plugins require explicit authorized=True",
                    remediation="Review the plugin's code and grants, then re-run with authorized=True. It runs as you, without a sandbox.",
                )
            )
        elif all(c.passed for c in checks if c.severity == "error"):
            run_behavioral_checks(target, manifest, prof, checks, behavioral_sample_inputs)
            if run_plugin_tests:
                run_plugin_pytest(target, checks)

    return _build_report(
        plugin_id=manifest.id,
        plugin_version=manifest.version,
        plugin_kind=manifest.kind,
        package_digest=digest,
        profile=prof,
        tested_surfaces=tested_surfaces,
        tested_platforms=tested_platforms,
        checks=checks,
    )


def run_author_suite(
    target: Path,
    *,
    profile: HostCompatibilityProfile | None = None,
    authorized: bool = False,
    run_plugin_tests: bool = True,
    behavioral_sample_inputs: Mapping[str, JsonObject] | None = None,
) -> CompatibilityReport:
    """Convenience entrypoint running static compatibility + repeatable author behavioral suite."""
    return check_plugin_compatibility(
        target,
        profile=profile,
        authorized=authorized,
        run_behavioral_suite=True,
        run_plugin_tests=run_plugin_tests,
        behavioral_sample_inputs=behavioral_sample_inputs,
    )
