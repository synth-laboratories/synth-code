"""Phase 1: Conversational brief parsing, public-SDK staging, and zero-execution review packets."""

from __future__ import annotations

import difflib
import re
import shutil
import uuid
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

from synth_code.plugin_sdk import (
    Capability,
    ComputeMode,
    DiscoveredPlugin,
    GrantRequestSpec,
    PluginManifest,
    SdkErrorCode,
    SdkValidationError,
    WorkspaceAccess,
    assert_no_private_sdk_imports,
    compute_plugin_tree_digest,
    discover_plugins,
    load_plugin_manifest,
    scaffold_plugin,
)

from .models import (
    AuthoringError,
    AuthoringErrorCode,
    AuthoringPhase,
    AuthoringReviewPacket,
    AuthoringTemplate,
    BriefIntent,
    ConfiguredLimits,
    DependencySummary,
    PermissionDiffSummary,
    require_plugin_id,
)
from .templates import template_for

__all__ = (
    "CRAFTAX_ACCEPTANCE_PROMPT",
    "build_review_packet",
    "compute_permission_diff",
    "generate_plugin_proposal",
    "parse_conversational_brief",
    "preview_workspace_plugins",
    "stage_revision_files",
)

CRAFTAX_ACCEPTANCE_PROMPT = (
    "Create a plugin that monitors my Craftax experiments, calculates paired "
    "confidence intervals, and wakes Advisor when an improvement appears "
    "statistically meaningful."
)

_SEEDS_RE = re.compile(r"\b(\d{1,5})\s+seeds?\b", re.IGNORECASE)
_STEPS_RE = re.compile(r"\b(\d{1,3}(?:,\d{3})+|\d{3,7})\s+steps?\b", re.IGNORECASE)
_WORKSPACE_ORDER: Mapping[WorkspaceAccess, int] = {
    WorkspaceAccess.NONE: 0,
    WorkspaceAccess.READ_ONLY: 1,
    WorkspaceAccess.READ_WRITE: 2,
}
_COMPUTE_ORDER: Mapping[ComputeMode, int] = {
    ComputeMode.DISABLED: 0,
    ComputeMode.ON_REQUEST: 1,
    ComputeMode.AUTO_BOUNDED: 2,
}


def parse_conversational_brief(
    prompt: str,
    *,
    plugin_id: str | None = None,
    max_seeds: int | None = None,
    max_steps: int | None = None,
    confidence_level: float | None = None,
    min_survival_gain: float | None = None,
    revises: AuthoringTemplate | None = None,
) -> BriefIntent:
    """Parse a natural-language plugin request into a bounded, validated `BriefIntent`.

    ``revises`` is the template of the plugin being changed; a new plugin's comes from its request.
    """
    if type(prompt) is not str or not prompt.strip():
        raise AuthoringError(
            AuthoringErrorCode.INVALID_BRIEF,
            plugin_id or "<unknown>",
            "conversational brief prompt must be a non-empty string",
        )
    cleaned = prompt.strip()
    if plugin_id is not None:
        require_plugin_id(plugin_id)
    if revises is None:
        authored = template_for(cleaned, plugin_id=plugin_id)
        template, default_id = authored.template, authored.plugin_id
    else:
        template, default_id = revises, revises.value

    if max_seeds is None:
        seed_match = _SEEDS_RE.search(cleaned)
        resolved_seeds = int(seed_match.group(1)) if seed_match else 12
    else:
        resolved_seeds = max_seeds

    if max_steps is None:
        step_match = _STEPS_RE.search(cleaned)
        resolved_steps = int(step_match.group(1).replace(",", "")) if step_match else 1200
    else:
        resolved_steps = max_steps

    resolved_confidence = 0.95 if confidence_level is None else confidence_level
    resolved_min_gain = 15.0 if min_survival_gain is None else min_survival_gain

    return BriefIntent(
        prompt=cleaned,
        plugin_id=default_id if plugin_id is None else plugin_id,
        template=template,
        max_seeds=resolved_seeds,
        max_steps=resolved_steps,
        confidence_level=resolved_confidence,
        min_survival_gain=resolved_min_gain,
        target_roles=("advisor", "core", "manager"),
        trigger_events=("evaluation.completed",),
        workspace_access=WorkspaceAccess.READ_ONLY,
        network=False,
        compute_mode=ComputeMode.ON_REQUEST,
        max_compute_usd=0.0,
    )


def _apply_brief_limits_to_toml(toml_text: str, brief: BriefIntent) -> str:
    """Update bounded Craftax template defaults when the brief specifies custom limits."""
    updated = toml_text
    if brief.max_seeds != 12:
        updated = re.sub(r"(?m)^max_seeds\s*=\s*\d+$", f"max_seeds = {brief.max_seeds}", updated)
        updated = re.sub(
            r"(\[settings\.schema\.properties\.max_seeds\][^\[]*?maximum\s*=\s*)\d+",
            rf"\g<1>{brief.max_seeds}",
            updated,
            count=1,
            flags=re.DOTALL,
        )
    if brief.max_steps != 1200:
        updated = re.sub(r"(?m)^max_steps\s*=\s*\d+$", f"max_steps = {brief.max_steps}", updated)
        updated = re.sub(
            r"(\[settings\.schema\.properties\.max_steps\][^\[]*?maximum\s*=\s*)\d+",
            rf"\g<1>{brief.max_steps}",
            updated,
            count=1,
            flags=re.DOTALL,
        )
    if brief.min_survival_gain != 15.0:
        updated = re.sub(
            r"(?m)^min_survival_gain\s*=\s*[0-9.]+$",
            f"min_survival_gain = {brief.min_survival_gain}",
            updated,
        )
    if brief.confidence_level != 0.95:
        updated = re.sub(
            r"(?m)^confidence_level\s*=\s*[0-9.]+$",
            f"confidence_level = {brief.confidence_level}",
            updated,
        )
    return updated


def compute_permission_diff(
    before: GrantRequestSpec | None,
    after: GrantRequestSpec,
    *,
    before_approved_capabilities: frozenset[Capability] | None = None,
) -> PermissionDiffSummary:
    """Compute exact capability and resource widening diff between two grant specs."""
    prior_caps = (
        before_approved_capabilities
        if before_approved_capabilities is not None
        else (before.capabilities if before is not None else frozenset())
    )
    ws_before = before.workspace_access if before is not None else WorkspaceAccess.NONE
    net_before = before.network if before is not None else False
    comp_before = before.compute_mode if before is not None else ComputeMode.DISABLED
    usd_before = before.max_compute_usd if before is not None else 0.0
    seeds_before = before.max_seeds if before is not None else None
    steps_before = before.max_steps if before is not None else None

    added = after.capabilities - prior_caps
    removed = prior_caps - after.capabilities
    reasons: list[str] = []

    if before is not None:
        for cap in sorted(added, key=lambda c: c.value):
            reasons.append(f"capability_added:{cap.value}")
        if _WORKSPACE_ORDER[after.workspace_access] > _WORKSPACE_ORDER[ws_before]:
            reasons.append(f"workspace_access:{ws_before.value}->{after.workspace_access.value}")
        if after.network and not net_before:
            reasons.append("network:false->true")
        if _COMPUTE_ORDER[after.compute_mode] > _COMPUTE_ORDER[comp_before]:
            reasons.append(f"compute_mode:{comp_before.value}->{after.compute_mode.value}")
        if (after.max_compute_usd or 0.0) > (usd_before or 0.0):
            reasons.append(f"max_compute_usd:{usd_before or 0.0:.2f}->{after.max_compute_usd or 0.0:.2f}")
        if (after.max_seeds or 0) > (seeds_before or 0):
            reasons.append(f"max_seeds:{seeds_before}->{after.max_seeds}")
        if (after.max_steps or 0) > (steps_before or 0):
            reasons.append(f"max_steps:{steps_before}->{after.max_steps}")

    return PermissionDiffSummary(
        requested_capabilities=after.capabilities,
        added_capabilities=added,
        removed_capabilities=removed,
        workspace_access_before=ws_before,
        workspace_access_after=after.workspace_access,
        network_before=net_before,
        network_after=after.network,
        compute_mode_before=comp_before,
        compute_mode_after=after.compute_mode,
        max_compute_usd_before=usd_before,
        max_compute_usd_after=after.max_compute_usd,
        max_seeds_before=seeds_before,
        max_seeds_after=after.max_seeds,
        max_steps_before=steps_before,
        max_steps_after=after.max_steps,
        widens_grants=bool(reasons),
        widening_reasons=tuple(reasons),
    )


def message_recipients(manifest: PluginManifest) -> frozenset[str]:
    """All destinations enabled by this revision's triggers and agents."""
    recipients: set[str] = set()
    for trig in manifest.triggers:
        recipients.update(trig.target_roles)
    for agent in manifest.agents:
        recipients.update(agent.message_targets)
    return frozenset(recipients)


def manifest_permission_diff(
    before: PluginManifest | None,
    after: PluginManifest,
    *,
    before_approved_capabilities: frozenset[Capability] | None,
) -> PermissionDiffSummary:
    """Compare the grant and the named resources included in the runtime scope."""
    change = compute_permission_diff(
        before.grants if before is not None else None,
        after.grants,
        before_approved_capabilities=before_approved_capabilities,
    )
    if before is None:
        return change
    tools = {tool.id for tool in after.tools} - {tool.id for tool in before.tools}
    recipients = message_recipients(after) - message_recipients(before)
    reasons = (
        *change.widening_reasons,
        *(f"tool_added:{tool}" for tool in sorted(tools)),
        *(f"recipient_added:{role}" for role in sorted(recipients)),
    )
    return replace(change, widens_grants=bool(reasons), widening_reasons=reasons)


def _read_regular_tree(root: Path) -> dict[str, str]:
    files: dict[str, str] = {}
    if not root.is_dir():
        return files
    resolved = root.resolve()
    for path in sorted(resolved.rglob("*")):
        if "__pycache__" in path.parts or path.suffix == ".pyc":
            continue
        if path.is_symlink() or not path.is_file():
            continue
        rel = path.relative_to(resolved).as_posix()
        files[rel] = path.read_text(encoding="utf-8")
    return files


def _build_unified_diffs(
    before_files: Mapping[str, str], after_files: Mapping[str, str]
) -> dict[str, str]:
    diffs: dict[str, str] = {}
    for rel in sorted(set(before_files) | set(after_files)):
        old_text = before_files.get(rel, "")
        new_text = after_files.get(rel, "")
        if old_text == new_text:
            continue
        from_name = "/dev/null" if rel not in before_files else f"a/{rel}"
        to_name = "/dev/null" if rel not in after_files else f"b/{rel}"
        diff_lines = list(
            difflib.unified_diff(
                old_text.splitlines(keepends=True),
                new_text.splitlines(keepends=True),
                fromfile=from_name,
                tofile=to_name,
            )
        )
        diffs[rel] = "".join(diff_lines)
    return diffs


def _format_compute_exposure(manifest: PluginManifest) -> str:
    g = manifest.grants
    tool_exposures = sorted({t.compute_exposure for t in manifest.tools if t.compute_exposure})
    tool_note = ",".join(tool_exposures) if tool_exposures else "none"
    usd = "unspecified" if g.max_compute_usd is None else f"{g.max_compute_usd:.2f}"
    return (
        f"{g.compute_mode.value} "
        f"(max_usd={usd}, max_seeds={g.max_seeds}, max_steps={g.max_steps}, tools={tool_note})"
    )


def build_review_packet(
    project_root: Path,
    staged_dir: Path,
    *,
    proposal_id: str,
    brief: BriefIntent,
    active_dir: Path | None = None,
    active_manifest: PluginManifest | None = None,
    active_approved_capabilities: frozenset[Capability] | None = None,
) -> AuthoringReviewPacket:
    """Build a complete, metadata-only `AuthoringReviewPacket` (zero code execution)."""
    try:
        manifest = load_plugin_manifest(staged_dir)
        assert_no_private_sdk_imports(staged_dir, plugin_id=manifest.id)
    except SdkValidationError as exc:
        code = (
            AuthoringErrorCode.PRIVATE_SDK_FORBIDDEN
            if exc.code is SdkErrorCode.PRIVATE_SDK_FORBIDDEN
            else AuthoringErrorCode.VALIDATION_FAILED
        )
        raise AuthoringError(
            code,
            exc.plugin_id,
            str(exc),
            expected=exc.expected,
            actual=exc.actual,
        ) from exc

    resolved_project = project_root.resolve()
    target_dir = resolved_project / ".synth" / "plugins" / manifest.id
    resolved_active = active_dir.resolve() if active_dir is not None else target_dir

    prior_manifest = active_manifest
    prior_digest: str | None = None
    before_files: dict[str, str] = {}
    if resolved_active.is_dir() and (resolved_active / "plugin.toml").is_file():
        before_files = _read_regular_tree(resolved_active)
        prior_digest = compute_plugin_tree_digest(resolved_active)
        if prior_manifest is None:
            prior_manifest = load_plugin_manifest(resolved_active)

    after_files = _read_regular_tree(staged_dir)
    unified_diffs = _build_unified_diffs(before_files, after_files)
    revision_digest = compute_plugin_tree_digest(staged_dir)

    view_files = tuple(sorted(rel for rel in after_files if rel.startswith("views/") and rel.endswith(".toml")))
    settings_defaults = manifest.settings.defaults if manifest.settings is not None else {}
    raw_conf = settings_defaults.get("confidence_level")
    raw_gain = settings_defaults.get("min_survival_gain")
    limits = ConfiguredLimits(
        max_seeds=manifest.grants.max_seeds,
        max_steps=manifest.grants.max_steps,
        workspace_access=manifest.grants.workspace_access,
        network=manifest.grants.network,
        compute_mode=manifest.grants.compute_mode,
        max_compute_usd=manifest.grants.max_compute_usd,
        confidence_level=float(raw_conf) if isinstance(raw_conf, (int, float)) else None,
        min_survival_gain=float(raw_gain) if isinstance(raw_gain, (int, float)) else None,
    )
    perm_diff = manifest_permission_diff(
        prior_manifest,
        manifest,
        before_approved_capabilities=active_approved_capabilities,
    )

    return AuthoringReviewPacket(
        proposal_id=proposal_id,
        plugin_id=manifest.id,
        version=manifest.version,
        phase=AuthoringPhase.GENERATION,
        brief=brief,
        target_dir=target_dir,
        staged_dir=staged_dir.resolve(),
        staged_files=tuple(sorted(after_files)),
        unified_diffs=unified_diffs,
        dependencies=tuple(
            DependencySummary(
                package_id=d.package_id,
                version_range=d.version_range,
                optional=d.optional,
                interface_version=d.interface_version,
            )
            for d in manifest.dependencies
        ),
        configured_limits=limits,
        tools=tuple(t.id for t in manifest.tools),
        skills=tuple(s.id for s in manifest.skills),
        views=view_files,
        view_ids=tuple(v.id for v in manifest.views),
        triggers=tuple(sorted({t.event_type for t in manifest.triggers})),
        trigger_ids=tuple(t.id for t in manifest.triggers),
        intended_recipients=tuple(sorted(message_recipients(manifest))),
        requested_permissions=perm_diff,
        max_compute_exposure=_format_compute_exposure(manifest),
        max_compute_usd=manifest.grants.max_compute_usd,
        revision_digest=revision_digest,
        prior_revision_digest=prior_digest,
        manifest=manifest,
        executed_plugin_code=False,
        paid_work_initiated=False,
        private_sdk_imports_checked=True,
    )


def generate_plugin_proposal(
    project_root: Path,
    prompt: str,
    *,
    staging_root: Path | None = None,
    plugin_id: str | None = None,
    proposal_id: str | None = None,
    max_seeds: int | None = None,
    max_steps: int | None = None,
    confidence_level: float | None = None,
    min_survival_gain: float | None = None,
) -> AuthoringReviewPacket:
    """Phase 1: Generate a staged local plugin project from a conversational brief.

    Never executes plugin code, never mutates `.synth/plugins/<plugin_id>/`,
    and never initiates scoring or paid compute.
    """
    brief = parse_conversational_brief(
        prompt,
        plugin_id=plugin_id,
        max_seeds=max_seeds,
        max_steps=max_steps,
        confidence_level=confidence_level,
        min_survival_gain=min_survival_gain,
    )
    pid = proposal_id or f"prop-{uuid.uuid4().hex[:12]}"
    resolved_project = project_root.resolve()
    base_staging = (
        staging_root.resolve()
        if staging_root is not None
        else resolved_project / ".synth" / ".staging" / "plugins"
    )
    scratch_project = base_staging / brief.plugin_id / pid
    if scratch_project.exists():
        shutil.rmtree(scratch_project)
    scratch_project.mkdir(parents=True, exist_ok=True)

    try:
        scaffold_res = scaffold_plugin(scratch_project, plugin_id=brief.plugin_id, overwrite=True)
    except SdkValidationError as exc:
        shutil.rmtree(scratch_project, ignore_errors=True)
        raise AuthoringError(
            AuthoringErrorCode.STAGING_FAILED,
            brief.plugin_id,
            f"failed to scaffold staged plugin: {exc}",
        ) from exc

    staged_dir = scaffold_res.plugin_dir
    toml_path = staged_dir / "plugin.toml"
    updated_toml = _apply_brief_limits_to_toml(toml_path.read_text(encoding="utf-8"), brief)
    toml_path.write_text(updated_toml, encoding="utf-8")

    return build_review_packet(
        resolved_project,
        staged_dir,
        proposal_id=pid,
        brief=brief,
    )


def stage_revision_files(
    project_root: Path,
    active_dir: Path,
    *,
    brief: BriefIntent,
    updated_files: Mapping[str, str],
    staging_root: Path | None = None,
    proposal_id: str | None = None,
    active_manifest: PluginManifest | None = None,
    active_approved_capabilities: frozenset[Capability] | None = None,
) -> AuthoringReviewPacket:
    """Stage a revised copy of an active plugin without touching active files or hooks."""
    resolved_active = active_dir.resolve()
    if not (resolved_active / "plugin.toml").is_file():
        raise AuthoringError(
            AuthoringErrorCode.NOT_ACTIVE,
            brief.plugin_id,
            f"active plugin directory {resolved_active} does not contain plugin.toml",
        )
    pid = proposal_id or f"prop-{uuid.uuid4().hex[:12]}"
    resolved_project = project_root.resolve()
    base_staging = (
        staging_root.resolve()
        if staging_root is not None
        else resolved_project / ".synth" / ".staging" / "plugins"
    )
    staged_dir = base_staging / brief.plugin_id / pid / ".synth" / "plugins" / brief.plugin_id
    if staged_dir.exists():
        shutil.rmtree(staged_dir)
    staged_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(resolved_active, staged_dir, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))

    for rel, content in sorted(updated_files.items()):
        rel_path = Path(rel)
        if rel_path.is_absolute() or ".." in rel_path.parts:
            shutil.rmtree(staged_dir, ignore_errors=True)
            raise AuthoringError(
                AuthoringErrorCode.VALIDATION_FAILED,
                brief.plugin_id,
                f"updated file path {rel!r} escapes plugin directory",
            )
        dest = staged_dir / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")

    try:
        return build_review_packet(
            resolved_project,
            staged_dir,
            proposal_id=pid,
            brief=brief,
            active_dir=resolved_active,
            active_manifest=active_manifest,
            active_approved_capabilities=active_approved_capabilities,
        )
    except AuthoringError:
        shutil.rmtree(staged_dir, ignore_errors=True)
        raise


def preview_workspace_plugins(
    project_root: Path, *, user_root: Path | None = None
) -> tuple[DiscoveredPlugin, ...]:
    """Discover installed user/project plugins via metadata only (zero execution or paid work)."""
    return discover_plugins(project_root, user_root=user_root)
