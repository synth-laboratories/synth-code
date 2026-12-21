"""Credential-free entry points for the Synth Econ research workspace."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path
from typing import Any

from .backend.synth_econ_archive import (
    approve,
    build,
    initialize_archive,
    manifest,
    open_catalog,
    release_readiness,
    verify_archive,
)
from .backend.synth_econ_backend import CATALOG, PUBLIC_EXAMPLES
from .backend.synth_econ_project import (
    ARTIFACTS,
    AUDITS,
    MAX_ARTIFACT,
    SHA,
    EconError,
    Project,
    Role,
    digest,
    encode,
    private_write,
)
from .backend.synth_econ_prompts import (
    SITE_SCHEMA,
    PromptOrigin,
    PromptPart,
    PromptRole,
    PromptSequence,
    PromptTurn,
    classify_assistance,
    from_site_json,
    parse_cli_prompt_args,
    plan_fresh_retry,
    prepare_fresh_retry,
    to_site_json,
)
from .backend.synth_econ_replay import replay
from .backend.synth_econ_reproduce import (
    MAX_MANIFEST_BYTES,
    WORKSPACE_SCHEMA,
    ExperimentRecipe,
    PackageIntegrityError,
    PinnedPublicWorkspace,
    SubmissionLeakError,
    _extract_bundle_safely,
    _locate_package_root,
    _read_regular_nofollow,
    build_submission_preview,
    open_pinned_public_package,
    preflight_fresh_discovery,
    reproduce_replay,
)
from .backend.synth_econ_trace import (
    Coverage,
    EconTraceStore,
    Visibility,
    export_atif_trajectory,
    import_harbor_trial,
    sha256_bytes,
    validate_trace_bundle,
)
from .backend.synth_econ_trace_disclosure import (
    DisclosureMode,
    SubmissionSource,
    TraceReleaseApproval,
    TraceReleaseApprovalError,
    compute_bundle_sha256,
    intake_trace_submission,
    load_trace_intake,
    publish_trace_disclosure,
    render_contributor_trace_guidance,
    render_stage_timeline_html,
    render_stage_timeline_markdown,
    withdraw_trace_disclosure,
)
from .projection import snapshot
from .reader_server import serve

__all__ = ["main", "snapshot"]


def _edit(command, *, actor: bool = True) -> None:
    command.add_argument("project", type=Path)
    command.add_argument("--revision", type=int, required=True)
    if actor:
        command.add_argument("--actor", required=True)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="synth-econ")
    sub = parser.add_subparsers(dest="action", required=True)
    new = sub.add_parser("bring", help="Create a private research project")
    new.add_argument("project", type=Path)
    new.add_argument("--id", required=True)
    new.add_argument("--question", required=True)
    new.add_argument("--actor", required=True)
    for action in ("resume", "snapshot", "reader", "artifact", "readiness"):
        command = sub.add_parser(action)
        command.add_argument("project", type=Path)
        if action == "snapshot":
            command.add_argument("output", type=Path)
        if action == "reader":
            command.add_argument("--port", type=int, default=0)
        if action == "artifact":
            command.add_argument("role", choices=sorted(ARTIFACTS))
    studio = sub.add_parser("studio", help="Attach live panels and open the private reader")
    studio.add_argument("project", type=Path)
    studio.add_argument("--state", type=Path, required=True)
    studio.add_argument("--workspace", type=Path, required=True)
    studio.add_argument("--run", required=True)
    studio.add_argument("--no-browser", action="store_true")
    explore = sub.add_parser("explore", help="Read the public catalog without an account")
    explore.add_argument("--catalog", type=Path)
    explore.add_argument("--serve", action="store_true")
    explore.add_argument("--port", type=int, default=0)
    skills = sub.add_parser("skills", help="Install the eight study and research skills")
    skills.add_argument("destination", type=Path)
    put = sub.add_parser("put", help="Add a revision of an artifact")
    _edit(put)
    put.add_argument("role", choices=sorted(ARTIFACTS))
    put.add_argument("file", type=Path)
    checkpoint = sub.add_parser("checkpoint")
    _edit(checkpoint)
    checkpoint.add_argument(
        "--verdict",
        required=True,
        choices=("open", "partial", "proof", "disproof", "failed"),
    )
    checkpoint.add_argument("--note", required=True)
    review = sub.add_parser("review")
    _edit(review)
    review.add_argument("gate", choices=sorted(AUDITS.keys() - {"publication", "replay"}))
    review.add_argument("verdict", choices=("accepted", "rejected"))
    review.add_argument("--role", type=Role, choices=list(Role), required=True)
    review.add_argument("--note", required=True)
    review.add_argument("--evidence", type=Path)
    run = sub.add_parser("replay")
    _edit(run, actor=False)
    run.add_argument("--docker", required=True, type=Path)
    run.add_argument("--socket", required=True, type=Path)
    objection = sub.add_parser("object")
    _edit(objection)
    objection.add_argument("affected", choices=sorted(ARTIFACTS))
    objection.add_argument("--note", required=True)
    resolve = sub.add_parser("resolve")
    _edit(resolve)
    resolve.add_argument("objection", type=int)
    resolve.add_argument("--note", required=True)
    timed = sub.add_parser("import-credit")
    _edit(timed)
    timed.add_argument("receipt", type=Path)
    lesson = sub.add_parser("lesson")
    _edit(lesson)
    turn = sub.add_parser("turn")
    _edit(turn)
    turn.add_argument("lesson")
    turn.add_argument("operation")
    turn.add_argument("--body", required=True)
    for action in ("preview", "release-approve"):
        command = sub.add_parser(action)
        command.add_argument("--include", action="append", required=True)
        if action == "preview":
            command.add_argument("project", type=Path)
            command.add_argument("--output", type=Path)
        else:
            _edit(command)
            command.add_argument("--manifest", required=True)
            command.add_argument("--note", required=True)
    skeleton = sub.add_parser("archive-init", help="Create a local empty results archive")
    skeleton.add_argument("output", type=Path)
    verify = sub.add_parser(
        "verify-archive", help="Check the artifact hashes in one result version"
    )
    verify.add_argument("result", type=Path)

    _add_reproduce_parser(sub)
    _add_trace_parser(sub)
    _add_prompts_parser(sub)
    _add_disclosure_parser(sub)
    return parser


def _add_reproduce_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    rep = sub.add_parser(
        "reproduce", help="Open digest-pinned public packages, replay, preflight, and preview"
    )
    rep_sub = rep.add_subparsers(dest="reproduce_action", required=True)

    rep_open = rep_sub.add_parser(
        "open", help="Verify and unpack a digest-pinned public package into an isolated workspace"
    )
    rep_open.add_argument("--source", type=Path, required=True)
    rep_open.add_argument("--workspace", type=Path, required=True)
    rep_open.add_argument("--expected-manifest-sha256", dest="expected_manifest_sha256")
    rep_open.add_argument("--json", action="store_true")

    rep_replay = rep_sub.add_parser(
        "replay",
        help="Run deterministic offline replay verification (replication_eligible: false)",
    )
    rep_replay.add_argument("--workspace", type=Path, required=True)
    rep_replay.add_argument("--json", action="store_true")

    rep_preflight = rep_sub.add_parser(
        "preflight",
        help="Check model availability, permissions, network policy, and budget before launch",
    )
    rep_preflight.add_argument("--workspace", type=Path, required=True)
    rep_preflight.add_argument(
        "--available-model",
        dest="available_models",
        action="extend",
        nargs="+",
        required=True,
    )
    rep_preflight.add_argument("--max-cost-usd", type=float)
    rep_preflight.add_argument(
        "--granted-permission",
        dest="granted_permissions",
        action="extend",
        nargs="+",
    )
    rep_preflight.add_argument("--allow-network", action="store_true")
    rep_preflight.add_argument("--json", action="store_true")

    rep_preview = rep_sub.add_parser(
        "preview-submission",
        help="Build a local-only sanitized submission preview (refuses private/secret leaks)",
    )
    rep_preview.add_argument("--workspace", type=Path, required=True)
    rep_preview.add_argument("--contributor", required=True)
    scope_group = rep_preview.add_mutually_exclusive_group()
    scope_group.add_argument("--confidential", action="store_true", default=False)
    scope_group.add_argument("--public", action="store_true", default=False)
    rep_preview.add_argument("--sharing-consent", action="store_true", default=False)
    rep_preview.add_argument("--ai-role", dest="ai_roles", action="append")
    rep_preview.add_argument("--output", type=Path)
    rep_preview.add_argument("--json", action="store_true")


def _add_trace_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    tr = sub.add_parser(
        "trace", help="Validate econ-trace/1 bundles, import Harbor trials, and export ATIF v2"
    )
    tr_sub = tr.add_subparsers(dest="trace_action", required=True)

    tr_validate = tr_sub.add_parser("validate", help="Validate an econ-trace/1 bundle directory")
    tr_validate.add_argument("--bundle", type=Path, required=True)
    tr_validate.add_argument("--controller-journal", type=Path)
    tr_validate.add_argument("--json", action="store_true")

    tr_harbor = tr_sub.add_parser(
        "import-harbor", help="Import a Harbor trial directory into an econ-trace/1 bundle"
    )
    tr_harbor.add_argument("--trial-dir", type=Path, required=True)
    tr_harbor.add_argument("--output", type=Path, required=True)
    tr_harbor.add_argument("--problem")
    tr_harbor.add_argument("--run-id")
    tr_harbor.add_argument("--stage", default="discovery")
    tr_harbor.add_argument("--require-complete", action="store_true")
    tr_harbor.add_argument("--json", action="store_true")

    tr_atif = tr_sub.add_parser(
        "export-atif", help="Export an econ-trace/1 bundle to canonical ATIF v2 JSON"
    )
    tr_atif.add_argument("--bundle", type=Path, required=True)
    tr_atif.add_argument("--output", type=Path, required=True)
    tr_atif.add_argument("--run-id")
    tr_atif.add_argument("--json", action="store_true")


def _prompts_build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="synth-econ prompts build",
        description=(
            "Build a canonical ordered prompt sequence via parse_cli_prompt_args and "
            "freeze its deterministic rendered-request SHA-256."
        ),
        epilog=(
            "Ordered prompt flags delegated to parse_cli_prompt_args: "
            "--problem <id>, --prompt-file <path>, --attachment <path>, "
            "--role <role>, --origin <origin>, --author-role <author>, "
            "--triggering-evidence <sha256>, --timestamp <iso8601>, "
            "--next-turn [name], --kind root|retry|resume|follow-up|downstream, "
            "--parent-run <id>, --parent-artifact <sha256>, --parent-manifest <sha256>, "
            "--model <name>, --task-file <path>."
        ),
    )
    parser.add_argument("--output", type=Path, help="Write canonical site JSON sequence to file")
    parser.add_argument("--json", action="store_true", help="Emit structured JSON summary")
    return parser


def _add_prompts_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    pr = sub.add_parser(
        "prompts", help="Build canonical ordered prompt sequences and verify fresh-retry hygiene"
    )
    pr_sub = pr.add_subparsers(dest="prompts_action", required=True)

    pr_build = pr_sub.add_parser(
        "build",
        help="Build an ordered prompt & attachment sequence with frozen rendered-request SHA-256",
    )
    pr_build.add_argument("--problem")
    pr_build.add_argument("--prompt-file", action="append")
    pr_build.add_argument("--attachment", action="append")
    pr_build.add_argument("--next-turn", nargs="?", const="")
    pr_build.add_argument("--kind", choices=("root", "retry", "resume", "follow-up", "downstream"))
    pr_build.add_argument("--parent-run")
    pr_build.add_argument("--parent-artifact")
    pr_build.add_argument("--parent-manifest")
    pr_build.add_argument("--output", type=Path)
    pr_build.add_argument("--json", action="store_true")

    pr_retry = pr_sub.add_parser(
        "check-retry",
        help="Verify prepare_fresh_retry hygiene and reject stale answer-dependent hints",
    )
    pr_retry.add_argument("--sequence-json", type=Path, required=True)
    pr_retry.add_argument("--force-inject-stale-hint", action="store_true")
    pr_retry.add_argument("--current-first-answer-sha256")
    pr_retry.add_argument("--parent-run")
    pr_retry.add_argument("--on-stale", choices=("raise", "strip"), default="raise")
    pr_retry.add_argument("--json", action="store_true")


def _add_disclosure_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    disc = sub.add_parser(
        "disclosure",
        help="Contributor privacy guidance, stage timelines, reviewed publication, and withdrawal",
    )
    disc_sub = disc.add_subparsers(dest="disclosure_action", required=True)

    disc_guidance = disc_sub.add_parser(
        "guidance", help="Print or write contributor trace privacy & redaction guidance"
    )
    disc_guidance.add_argument("--output", type=Path)
    disc_guidance.add_argument("--json", action="store_true")

    disc_timeline = disc_sub.add_parser(
        "render-timeline", help="Render chronological stage timeline HTML or Markdown"
    )
    disc_timeline.add_argument("--bundle", type=Path, required=True)
    disc_timeline.add_argument("--format", choices=("html", "markdown"), required=True)
    disc_timeline.add_argument("--output", type=Path, required=True)
    disc_timeline.add_argument("--json", action="store_true")

    disc_publish = disc_sub.add_parser(
        "publish",
        help="Publish a reviewed public disclosure and sanctioned bundle (fail-closed on consent/approval)",
    )
    disc_publish.add_argument("--bundle", type=Path, required=True)
    disc_publish.add_argument("--output", type=Path, required=True)
    disc_publish.add_argument("--approved-by")
    disc_publish.add_argument("--bundle-sha256")
    disc_publish.add_argument("--public-release-consent", action="store_true", default=False)
    disc_publish.add_argument(
        "--disclosure-mode",
        choices=("public_full", "public_redacted", "disclosure_only"),
        default=DisclosureMode.PUBLIC_FULL.value,
    )
    disc_publish.add_argument("--submitter")
    disc_publish.add_argument(
        "--source",
        choices=(SubmissionSource.FIRST_PARTY.value, SubmissionSource.CONTRIBUTOR.value),
        default=SubmissionSource.CONTRIBUTOR.value,
    )
    disc_publish.add_argument("--strip-secrets", action="store_true", default=False)
    disc_publish.add_argument("--strip-private-paths", action="store_true", default=False)
    disc_publish.add_argument("--notes")
    disc_publish.add_argument("--json", action="store_true")

    disc_withdraw = disc_sub.add_parser(
        "withdraw", help="Withdraw a published trace disclosure while preserving its tombstone"
    )
    disc_withdraw.add_argument("--disclosure-dir", type=Path, required=True)
    disc_withdraw.add_argument("--reason", required=True)
    disc_withdraw.add_argument("--withdrawn-by", required=True)
    disc_withdraw.add_argument("--json", action="store_true")


def _skills(destination: Path) -> dict:
    root = files("synth_code_plugins.econ").joinpath("skills")
    sources = sorted(root.iterdir(), key=lambda p: p.name)
    folders = [item for item in sources if item.is_dir() and item.name.startswith("econ-")]
    if len(folders) != 8:
        raise EconError("Installed pack is missing one or more workflow skills")
    contents = {item.name: item.joinpath("SKILL.md").read_bytes() for item in folders}
    destination.mkdir(parents=True, exist_ok=True)
    for name, data in contents.items():
        target = destination / name / "SKILL.md"
        if (
            target.parent.is_symlink()
            or target.is_symlink()
            or (target.exists() and target.read_bytes() != data)
        ):
            raise EconError(f"Skill differs at {target}")
    for name, data in contents.items():
        folder = destination / name
        folder.mkdir(exist_ok=True)
        target = folder / "SKILL.md"
        if not target.exists():
            private_write(target, data)
    return {"skills": sorted(contents), "destination": str(destination)}


@dataclass(frozen=True, slots=True)
class _CliOutcome:
    payload: dict[str, Any] | None = None
    exit_code: int = 0
    text: str | None = None


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _write_stdout(text: str) -> None:
    if not text.endswith("\n"):
        text += "\n"
    sys.stdout.write(text)


def _write_stderr(text: str) -> None:
    if not text.endswith("\n"):
        text += "\n"
    sys.stderr.write(text)


def _write_safe_output(path: Path, data: bytes) -> None:
    target = Path(path)
    if target.is_symlink():
        raise EconError(f"Refusing to overwrite symlink output: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.parent / f".{target.name}.{os.getpid()}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp_path, flags, 0o644)
    try:
        try:
            view = memoryview(data)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])
            os.fsync(fd)
        finally:
            os.close(fd)
        if target.is_symlink():
            raise EconError(f"Refusing to replace symlink output: {target}")
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _compute_source_manifest_sha256(source: Path) -> str:
    if source.is_symlink():
        raise PackageIntegrityError(f"Refusing symlink source package path: {source}")
    if not source.exists():
        raise PackageIntegrityError(f"Public package source does not exist: {source}")
    if source.is_file():
        with tempfile.TemporaryDirectory(prefix=".econ-hash-") as tmp:
            pkg_root = _extract_bundle_safely(source, Path(tmp))
            raw = _read_regular_nofollow(
                pkg_root / "result.json", limit=MAX_MANIFEST_BYTES, label="result.json"
            )
            return digest(raw)
    pkg_root = _locate_package_root(source)
    raw = _read_regular_nofollow(
        pkg_root / "result.json", limit=MAX_MANIFEST_BYTES, label="result.json"
    )
    return digest(raw)


def _resolve_pinned_workspace_dir(workspace_path: Path) -> Path:
    if workspace_path.is_symlink():
        raise PackageIntegrityError(f"Refusing symlink workspace path: {workspace_path}")
    if not workspace_path.is_dir():
        raise PackageIntegrityError(f"Reproduce workspace directory not found: {workspace_path}")
    direct = workspace_path / "workspace.json"
    if direct.exists() or direct.is_symlink():
        if direct.is_symlink():
            raise PackageIntegrityError(f"Refusing symlink workspace metadata: {direct}")
        return workspace_path
    candidates: list[Path] = []
    for child in sorted(workspace_path.iterdir(), key=lambda p: p.name):
        if not child.name.startswith("package-"):
            continue
        if child.is_symlink():
            raise PackageIntegrityError(f"Refusing symlink workspace directory: {child}")
        if child.is_dir() and (child / "workspace.json").exists():
            candidates.append(child)
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        raise PackageIntegrityError(
            "Workspace root contains multiple opened packages; pass the specific package-* directory"
        )
    raise PackageIntegrityError(f"No opened reproduce workspace found at: {workspace_path}")


def _load_pinned_workspace(workspace_path: Path) -> PinnedPublicWorkspace:
    ws_dir = _resolve_pinned_workspace_dir(workspace_path)
    meta_path = ws_dir / "workspace.json"
    meta_raw = _read_regular_nofollow(meta_path, limit=MAX_MANIFEST_BYTES, label="workspace.json")
    try:
        metadata = json.loads(meta_raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PackageIntegrityError(f"Invalid workspace.json metadata: {exc}") from exc
    if not isinstance(metadata, dict) or metadata.get("schema") != WORKSPACE_SCHEMA:
        raise PackageIntegrityError("Unsupported or invalid reproduce workspace metadata schema")

    manifest_sha = metadata.get("manifest_sha256")
    if type(manifest_sha) is not str or not SHA.fullmatch(manifest_sha):
        raise PackageIntegrityError("Invalid manifest_sha256 in workspace.json")

    raw_digests = metadata.get("artifact_digests")
    if not isinstance(raw_digests, dict) or not raw_digests:
        raise PackageIntegrityError("Missing artifact_digests in workspace.json")
    artifact_digests: dict[str, str] = {}
    for rel, sha_val in raw_digests.items():
        if type(rel) is not str or type(sha_val) is not str or not SHA.fullmatch(sha_val):
            raise PackageIntegrityError(f"Invalid artifact digest entry in workspace.json: {rel!r}")
        artifact_digests[rel] = sha_val

    package_dir = ws_dir / "package"
    if package_dir.is_symlink() or not package_dir.is_dir():
        raise PackageIntegrityError("Workspace package directory is missing or symlinked")

    manifest_bytes = _read_regular_nofollow(
        package_dir / "result.json", limit=MAX_MANIFEST_BYTES, label="result.json"
    )
    if digest(manifest_bytes) != manifest_sha:
        raise PackageIntegrityError(
            f"Workspace manifest tampered: expected {manifest_sha}, got {digest(manifest_bytes)}"
        )
    try:
        manifest_obj = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PackageIntegrityError(f"Invalid result.json in workspace package: {exc}") from exc
    if not isinstance(manifest_obj, dict):
        raise PackageIntegrityError("Workspace result.json root must be a JSON object")

    artifact_bytes: dict[str, bytes] = {}
    for rel, expected_sha in sorted(artifact_digests.items()):
        raw = _read_regular_nofollow(package_dir / rel, limit=MAX_ARTIFACT, label=rel)
        if digest(raw) != expected_sha:
            raise PackageIntegrityError(
                f"Workspace package artifact tampered: {rel} (expected {expected_sha}, got {digest(raw)})"
            )
        artifact_bytes[rel] = raw

    recipe = ExperimentRecipe.from_manifest(manifest_obj, manifest_sha, artifact_bytes)
    workspace = PinnedPublicWorkspace(
        root=ws_dir,
        package_dir=package_dir,
        metadata_path=meta_path,
        attempts_path=ws_dir / "attempts.jsonl",
        manifest_sha256=manifest_sha,
        manifest=manifest_obj,
        artifact_digests=artifact_digests,
        recipe=recipe,
        credentials_required=bool(metadata.get("credentials_required", False)),
        offline_readable=bool(metadata.get("offline_readable", True)),
        inherited_approvals=tuple(str(x) for x in metadata.get("inherited_approvals", ())),
    )
    workspace.verify_original_unchanged()
    return workspace


def _dispatch_reproduce(args: argparse.Namespace) -> _CliOutcome:
    sub = args.reproduce_action
    if sub == "open":
        expected_sha = args.expected_manifest_sha256
        if expected_sha is None:
            expected_sha = _compute_source_manifest_sha256(args.source)
        workspace = open_pinned_public_package(
            args.source,
            args.workspace,
            expected_manifest_sha256=expected_sha,
        )
        payload = {
            "ok": True,
            "workspace_dir": str(workspace.root),
            "package_dir": str(workspace.package_dir),
            "metadata_path": str(workspace.metadata_path),
            "manifest_sha256": workspace.manifest_sha256,
            "problem_id": workspace.manifest.get("id"),
            "title": workspace.manifest.get("title"),
            "version": workspace.manifest.get("version"),
            "recipe_sha256": workspace.recipe.recipe_sha256,
            "declared_model": workspace.recipe.model_snapshot,
            "artifact_count": len(workspace.artifact_digests),
            "credentials_required": workspace.credentials_required,
            "offline_readable": workspace.offline_readable,
            "inherited_approvals": list(workspace.inherited_approvals),
        }
        text = (
            f"Opened pinned package {payload['problem_id']} ({payload['manifest_sha256'][:12]})\n"
            f"workspace: {workspace.root}\n"
            f"declared_model: {workspace.recipe.model_snapshot}"
        )
        return _CliOutcome(payload=payload, exit_code=0, text=text)

    workspace = _load_pinned_workspace(args.workspace)

    if sub == "replay":
        receipt = reproduce_replay(workspace)
        payload = {"ok": receipt.passed, **receipt.to_dict()}
        text = (
            f"Replay verdict: {receipt.verdict} (passed={receipt.passed})\n"
            f"replication_eligible: {str(receipt.replication_eligible).lower()}\n"
            f"claim_type: {receipt.claim_type}\n"
            f"inference_calls: {receipt.inference_calls}"
        )
        return _CliOutcome(payload=payload, exit_code=0 if receipt.passed else 2, text=text)

    if sub == "preflight":
        granted = (
            args.granted_permissions
            if args.granted_permissions is not None
            else workspace.recipe.required_permissions
        )
        max_cost = (
            args.max_cost_usd
            if args.max_cost_usd is not None
            else max(workspace.recipe.estimated_cost_usd, 0.0)
        )
        diff = preflight_fresh_discovery(
            workspace,
            available_models=args.available_models,
            granted_permissions=granted,
            max_cost_usd=max_cost,
            allow_network=args.allow_network,
        )
        payload = {"ok": diff.can_launch, **diff.to_dict()}
        lines = [
            f"Preflight can_launch: {str(diff.can_launch).lower()}",
            f"declared_model: {diff.declared_model} ({diff.model_diff})",
            f"budget_ok: {str(diff.budget_ok).lower()} (estimated={diff.estimated_cost_usd:.4f}, max={diff.max_cost_usd:.4f})",
        ]
        if diff.blocking_reasons:
            lines.append("blocking_reasons: " + "; ".join(diff.blocking_reasons))
        return _CliOutcome(
            payload=payload,
            exit_code=0 if diff.can_launch else 2,
            text="\n".join(lines),
        )

    if sub == "preview-submission":
        confidential = not args.public
        ai_roles = tuple(args.ai_roles) if args.ai_roles else ("none",)
        preview = build_submission_preview(
            workspace,
            contributor=args.contributor,
            ai_roles=ai_roles,
            sharing_consent=bool(args.sharing_consent),
            confidential=confidential,
            output_dir=args.output,
        )
        payload = {
            "ok": True,
            "preview_id": preview.preview_id,
            "preview_dir": str(preview.preview_dir),
            "preview_manifest_path": str(preview.preview_manifest_path),
            "preview_sha256": preview.preview_sha256,
            "source_manifest_sha256": preview.source_manifest_sha256,
            "contributor": preview.contributor,
            "ai_roles": list(preview.ai_roles),
            "scope": preview.scope,
            "confidential": preview.confidential,
            "sharing_consent": preview.sharing_consent,
            "included_files": preview.included_files,
            "campaign_stats": preview.campaign_stats.to_dict(),
            "auto_submitted": preview.auto_submitted,
            "network_calls": preview.network_calls,
            "scan_clean": preview.scan_clean,
            "created_at": preview.created_at,
        }
        text = (
            f"Submission preview created: {preview.preview_id}\n"
            f"preview_dir: {preview.preview_dir}\n"
            f"scope: {preview.scope} (auto_submitted=false, scan_clean=true)"
        )
        return _CliOutcome(payload=payload, exit_code=0, text=text)

    raise EconError(f"Unsupported reproduce action: {sub}")


def _infer_harbor_metadata(
    trial_dir: Path, *, problem_override: str | None
) -> tuple[str, str | Path]:
    question: str | Path
    instruction = trial_dir / "instruction.md"
    task_toml = trial_dir / "task.toml"
    if instruction.is_file() and not instruction.is_symlink():
        question = instruction
    elif task_toml.is_file() and not task_toml.is_symlink():
        question = task_toml
    else:
        question = f"Harbor trial {trial_dir.name}"

    if problem_override and problem_override.strip():
        return problem_override.strip(), question

    result_path = trial_dir / "result.json"
    if result_path.is_file() and not result_path.is_symlink():
        try:
            parsed = json.loads(result_path.read_bytes().decode("utf-8"))
            if isinstance(parsed, dict):
                for key in ("problem", "task_name", "task_id", "id"):
                    val = parsed.get(key)
                    if isinstance(val, str) and val.strip():
                        return val.strip(), question
        except (UnicodeDecodeError, json.JSONDecodeError, OSError):
            pass
    return trial_dir.name or "harbor-trial", question


def _dispatch_trace(args: argparse.Namespace) -> _CliOutcome:
    sub = args.trace_action
    if sub == "validate":
        report = validate_trace_bundle(
            args.bundle,
            controller_journal=args.controller_journal,
        )
        payload = {
            "ok": report.ok,
            "version": report.version,
            "problem": report.problem,
            "coverage": report.coverage,
            "visibility": report.visibility,
            "manifest_sha256": report.manifest_sha256,
            "run_count": report.run_count,
            "call_count": report.call_count,
            "object_count": report.object_count,
            "gap_count": report.gap_count,
            "verified_digests": list(report.verified_digests),
            "journal_checked": report.journal_checked,
        }
        text = (
            f"Trace bundle valid ({report.version}): problem={report.problem} "
            f"runs={report.run_count} calls={report.call_count} objects={report.object_count} "
            f"coverage={report.coverage}"
        )
        return _CliOutcome(payload=payload, exit_code=0, text=text)

    if sub == "import-harbor":
        problem, question = _infer_harbor_metadata(args.trial_dir, problem_override=args.problem)
        run_id = args.run_id or f"harbor-{args.trial_dir.name or 'run-01'}"
        out_dir = args.output
        if (out_dir / "manifest.json").exists():
            store = EconTraceStore.open(out_dir)
        else:
            store = EconTraceStore.create(
                out_dir,
                problem=problem,
                question=question,
                coverage=Coverage.COMPLETE.value,
                visibility=Visibility.PRIVATE.value,
            )
        run = import_harbor_trial(
            args.trial_dir,
            store,
            run_id=run_id,
            stage=args.stage,
            require_complete=bool(args.require_complete),
        )
        report = validate_trace_bundle(out_dir)
        bundle_sha = compute_bundle_sha256(out_dir)
        payload = {
            "ok": True,
            "output": str(out_dir),
            "problem": report.problem,
            "run_id": run.id,
            "stage": run.stage,
            "coverage": report.coverage,
            "visibility": report.visibility,
            "run_count": report.run_count,
            "call_count": report.call_count,
            "gap_count": report.gap_count,
            "manifest_sha256": report.manifest_sha256,
            "bundle_sha256": bundle_sha,
        }
        text = (
            f"Imported Harbor trial {args.trial_dir.name} -> {out_dir}\n"
            f"run_id: {run.id} calls={report.call_count} coverage={report.coverage}"
        )
        return _CliOutcome(payload=payload, exit_code=0, text=text)

    if sub == "export-atif":
        trajectory = export_atif_trajectory(args.bundle, run_id=args.run_id)
        raw = encode(trajectory)
        _write_safe_output(args.output, raw)
        payload = {
            "ok": True,
            "bundle": str(args.bundle),
            "output": str(args.output),
            "schema_version": trajectory["schema_version"],
            "session_id": trajectory["session_id"],
            "step_count": len(trajectory["steps"]),
            "branch_count": len(trajectory.get("branches", ())),
            "sha256": sha256_bytes(raw),
        }
        text = (
            f"Exported {trajectory['schema_version']} trajectory ({len(trajectory['steps'])} steps) "
            f"to {args.output}"
        )
        return _CliOutcome(payload=payload, exit_code=0, text=text)

    raise EconError(f"Unsupported trace action: {sub}")


def _dispatch_prompts_build(
    prompt_tokens: Sequence[str], *, output: Path | None
) -> _CliOutcome:
    sequence = parse_cli_prompt_args(prompt_tokens)
    frozen = sequence.freeze_rendered_request()
    assistance = classify_assistance(sequence)
    site_payload = to_site_json(sequence)
    if output is not None:
        _write_safe_output(output, encode(site_payload))
    payload = {
        "ok": True,
        "schema": SITE_SCHEMA,
        "problem_id": sequence.problem_id,
        "rendered_request_sha256": frozen.sha256,
        "turn_digests": list(frozen.turn_digests),
        "turn_count": len(sequence.turns),
        "part_count": frozen.part_count,
        "attachment_count": frozen.attachment_count,
        "assistance": assistance.to_dict(),
        "output": str(output) if output is not None else None,
        "sequence": site_payload,
    }
    text = (
        f"Built prompt sequence (turns={len(sequence.turns)}, parts={frozen.part_count}, "
        f"attachments={frozen.attachment_count})\n"
        f"rendered_request_sha256: {frozen.sha256}\n"
        f"assistance: {assistance.label}"
    )
    return _CliOutcome(payload=payload, exit_code=0, text=text)


def _dispatch_prompts(args: argparse.Namespace) -> _CliOutcome:
    sub = args.prompts_action
    if sub == "check-retry":
        raw = _read_regular_nofollow(
            args.sequence_json, limit=MAX_ARTIFACT, label=str(args.sequence_json)
        )
        try:
            loaded = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise EconError(f"Invalid prompt sequence JSON: {exc}") from exc
        sequence = from_site_json(loaded)
        if args.force_inject_stale_hint:
            stale_part = PromptPart.from_text(
                b"Stale historical answer-dependent hint injected for verification",
                role=PromptRole.USER,
                origin=PromptOrigin.PREDETERMINED,
                triggering_evidence_sha256=digest(b"stale-historical-answer-evidence"),
                source_label="injected-stale-hint.txt",
            )
            first = sequence.turns[0]
            injected_first = PromptTurn(
                name=first.name,
                parts=(*first.parts, stale_part),
                kind=first.kind,
                parent_run_id=first.parent_run_id,
                parent_artifact_sha256=first.parent_artifact_sha256,
                parent_manifest_sha256=first.parent_manifest_sha256,
                model=first.model,
            )
            sequence = PromptSequence(
                turns=(injected_first, *sequence.turns[1:]),
                task_bytes=sequence.task_bytes,
                task_sha256=sequence.task_sha256,
                problem_id=sequence.problem_id,
            )

        plan = plan_fresh_retry(
            sequence,
            current_first_answer_sha256=args.current_first_answer_sha256,
            parent_run_id=args.parent_run,
            on_stale=args.on_stale,
        )
        retry_seq = prepare_fresh_retry(
            sequence,
            current_first_answer_sha256=args.current_first_answer_sha256,
            parent_run_id=args.parent_run,
            on_stale=args.on_stale,
        )
        frozen = retry_seq.freeze_rendered_request()
        payload = {
            "ok": True,
            "problem_id": retry_seq.problem_id,
            "rendered_request_sha256": frozen.sha256,
            "turn_digests": list(frozen.turn_digests),
            "turn_count": len(retry_seq.turns),
            "part_count": frozen.part_count,
            "stripped_part_count": len(plan.stripped_parts),
            "assistance": plan.assistance.to_dict(),
        }
        text = (
            f"Fresh retry verified: turns={len(retry_seq.turns)} parts={frozen.part_count} "
            f"stripped={len(plan.stripped_parts)} assistance={plan.assistance.label}\n"
            f"rendered_request_sha256: {frozen.sha256}"
        )
        return _CliOutcome(payload=payload, exit_code=0, text=text)

    raise EconError(f"Unsupported prompts action: {sub}")


def _dispatch_disclosure(args: argparse.Namespace) -> _CliOutcome:
    sub = args.disclosure_action
    if sub == "guidance":
        guidance = render_contributor_trace_guidance()
        raw = guidance.encode("utf-8")
        if args.output is not None:
            _write_safe_output(args.output, raw)
            payload = {
                "ok": True,
                "output": str(args.output),
                "bytes": len(raw),
                "sha256": sha256_bytes(raw),
            }
            return _CliOutcome(
                payload=payload,
                exit_code=0,
                text=f"Wrote contributor trace guidance to {args.output}",
            )
        payload = {
            "ok": True,
            "bytes": len(raw),
            "sha256": sha256_bytes(raw),
            "guidance": guidance,
        }
        return _CliOutcome(payload=payload, exit_code=0, text=guidance)

    if sub == "render-timeline":
        validate_trace_bundle(args.bundle)
        if args.format == "html":
            rendered = render_stage_timeline_html(args.bundle)
        else:
            rendered = render_stage_timeline_markdown(args.bundle)
        raw = rendered.encode("utf-8")
        _write_safe_output(args.output, raw)
        payload = {
            "ok": True,
            "bundle": str(args.bundle),
            "format": args.format,
            "output": str(args.output),
            "bytes": len(raw),
            "sha256": sha256_bytes(raw),
        }
        return _CliOutcome(
            payload=payload,
            exit_code=0,
            text=f"Rendered {args.format} timeline ({len(raw)} bytes) to {args.output}",
        )

    if sub == "publish":
        if not args.approved_by or not str(args.approved_by).strip():
            raise TraceReleaseApprovalError(
                "missing_release_approval",
                "public trace disclosure requires --approved-by with a non-empty human approver",
            )
        if not args.bundle_sha256 or not str(args.bundle_sha256).strip():
            raise TraceReleaseApprovalError(
                "missing_bundle_sha256",
                "public trace disclosure requires --bundle-sha256 matching the live bundle digest",
            )

        bundle_path = args.bundle
        if (bundle_path / "intake_record.json").is_file():
            intake = load_trace_intake(bundle_path)
            approval = TraceReleaseApproval(
                approved_by=str(args.approved_by).strip(),
                bundle_sha256=str(args.bundle_sha256).strip(),
                approved_at=_utc_now(),
                disclosure_mode=args.disclosure_mode,
                notes=args.notes,
            )
            record = publish_trace_disclosure(
                intake,
                args.output,
                approval=approval,
                strip_secrets=bool(args.strip_secrets),
                strip_private_paths=bool(args.strip_private_paths),
            )
        else:
            live_source_sha = compute_bundle_sha256(bundle_path)
            provided_sha = str(args.bundle_sha256).strip()
            if not SHA.fullmatch(provided_sha):
                raise TraceReleaseApprovalError(
                    "invalid_bundle_sha256",
                    f"bundle_sha256 must be 64-hex lowercase sha256, got {provided_sha!r}",
                )
            if provided_sha != live_source_sha:
                raise TraceReleaseApprovalError(
                    "approval_bundle_sha256_mismatch",
                    f"TraceReleaseApproval digest {provided_sha} does not match live bundle {live_source_sha}",
                )
            validate_trace_bundle(bundle_path)
            store = EconTraceStore.open(bundle_path)
            with tempfile.TemporaryDirectory(prefix="synth-econ-intake-") as tmp_root:
                intake = intake_trace_submission(
                    Path(tmp_root) / "intake",
                    problem=store.problem,
                    submitter=(args.submitter or str(args.approved_by).strip()),
                    source=args.source,
                    bundle_dir=bundle_path,
                    public_release_consent=bool(args.public_release_consent),
                )
                approval = TraceReleaseApproval(
                    approved_by=str(args.approved_by).strip(),
                    bundle_sha256=intake.bundle_sha256,
                    approved_at=_utc_now(),
                    disclosure_mode=args.disclosure_mode,
                    notes=args.notes,
                )
                record = publish_trace_disclosure(
                    intake,
                    args.output,
                    approval=approval,
                    strip_secrets=bool(args.strip_secrets),
                    strip_private_paths=bool(args.strip_private_paths),
                )

        payload = {"ok": True, **record.to_dict()}
        text = (
            f"Published trace disclosure ({record.status}) for {record.problem} -> {args.output}\n"
            f"source_bundle_sha256: {record.source_bundle_sha256}\n"
            f"public_trace_alone_is_not_replication: true"
        )
        return _CliOutcome(payload=payload, exit_code=0, text=text)

    if sub == "withdraw":
        tombstone = withdraw_trace_disclosure(
            args.disclosure_dir,
            withdrawn_by=args.withdrawn_by,
            reason=args.reason,
        )
        payload = {"ok": True, **tombstone.to_dict()}
        text = (
            f"Withdrew trace disclosure for {tombstone.problem} at {args.disclosure_dir}\n"
            f"status: {tombstone.status} (withdrawn_by={tombstone.withdrawn_by})"
        )
        return _CliOutcome(payload=payload, exit_code=0, text=text)

    raise EconError(f"Unsupported disclosure action: {sub}")


def _dispatch(args):
    action = args.action
    if action == "reproduce":
        return _dispatch_reproduce(args)
    if action == "trace":
        return _dispatch_trace(args)
    if action == "prompts":
        return _dispatch_prompts(args)
    if action == "disclosure":
        return _dispatch_disclosure(args)
    if action == "explore":
        catalog = open_catalog(args.catalog) if args.catalog else PUBLIC_EXAMPLES
        if args.serve:
            return serve(None, catalog, port=args.port)
        return {**CATALOG, "results": catalog}
    if action == "skills":
        return _skills(args.destination)
    if action == "archive-init":
        return initialize_archive(args.output)
    if action == "verify-archive":
        return verify_archive(args.result)
    if action == "bring":
        return Project.create(args.project, args.id, args.question, args.actor).status()
    project = Project(args.project)
    if action == "readiness":
        return release_readiness(project)
    if action == "resume":
        state = project.read()
        return {
            **project.status(state),
            "question": state["question"],
            "artifacts": state["artifacts"],
            "latest_checkpoint": state["checkpoints"][-1] if state["checkpoints"] else None,
        }
    if action == "studio":
        from .studio import launch

        return launch(
            project,
            state=args.state,
            workspace=args.workspace,
            run=args.run,
            open_browser=not args.no_browser,
        )
    if action == "reader":
        return serve(project, [], port=args.port)
    if action == "snapshot":
        state = snapshot(project)
        data = encode(state)
        if len(data) > 16384:
            raise EconError("Dashboard exceeds 16 KiB")
        output = args.output.absolute()
        if (
            output.is_symlink()
            or output.resolve().is_relative_to(project.root)
            or output.name != "econ-dashboard.json"
        ):
            raise EconError(
                "Write the dashboard outside the private project as econ-dashboard.json"
            )
        if output.is_file():
            recorded = json.loads(output.read_bytes())
            if (
                recorded.get("schema") != "synth.econ.status.v1"
                or recorded.get("project") != state["project"]
            ):
                raise EconError("Dashboard is owned by another source")
        private_write(output, data)
        return {"dashboard": str(output), "revision": state["revision"]}
    if action == "artifact":
        state = project.read()
        if args.role not in state["artifacts"]:
            raise EconError(f"Missing artifact {args.role}")
        sys.stdout.buffer.write(project.content(state["artifacts"][args.role]["sha256"]))
        return None
    if action == "preview":
        if args.output is None:
            state = project.read()
            release, _ = manifest(project, state, args.include)
            return {"manifest_sha256": digest(encode(release)), "manifest": release}
        return build(project, args.include, args.output)
    if action == "replay":
        return {"verdict": replay(project, args.docker, args.socket, expected=args.revision)}
    if action == "put":
        return {"sha256": project.put(args.role, args.file, args.actor, expected=args.revision)}
    if action == "checkpoint":
        project.checkpoint(args.verdict, args.note, args.actor, expected=args.revision)
    if action == "review":
        evidence = None
        if args.evidence is not None:
            with args.evidence.open("rb") as stream:
                evidence = stream.read(16 * 1024 * 1024 + 1)
        project.review(
            args.gate,
            args.verdict,
            args.actor,
            args.role,
            args.note,
            expected=args.revision,
            evidence=evidence,
        )
    if action == "object":
        project.objection(args.actor, args.note, args.affected, expected=args.revision)
    if action == "resolve":
        project.resolve_objection(args.objection, args.actor, args.note, expected=args.revision)
    if action == "import-credit":
        project.import_timed_credit(args.receipt, args.actor, expected=args.revision)
    if action == "lesson":
        return {"lesson": project.lesson(args.actor, expected=args.revision, independent=True)}
    if action == "turn":
        project.lesson_turn(
            args.lesson, args.actor, args.operation, args.body, expected=args.revision
        )
    if action == "release-approve":
        approve(
            project,
            args.include,
            args.actor,
            args.note,
            expected=args.revision,
            sha=args.manifest,
        )
    return project.status()


def _emit_outcome(outcome: _CliOutcome, *, as_json: bool) -> int:
    if as_json and outcome.payload is not None:
        _write_stdout(encode(outcome.payload).decode("utf-8"))
    elif outcome.text is not None:
        _write_stdout(outcome.text)
    elif outcome.payload is not None:
        _write_stdout(encode(outcome.payload).decode("utf-8"))
    return outcome.exit_code


def _emit_error(error: BaseException, *, as_json: bool) -> int:
    if as_json:
        err_payload: dict[str, Any] = {
            "ok": False,
            "error": type(error).__name__,
            "message": str(error),
        }
        code = getattr(error, "code", None)
        if code is not None:
            err_payload["code"] = str(code)
        if isinstance(error, SubmissionLeakError):
            err_payload["violations"] = list(error.violations)
        _write_stderr(encode(err_payload).decode("utf-8"))
    else:
        _write_stderr(f"synth-econ: {error}")
    return 2


def main(argv: Sequence[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if len(raw_argv) >= 2 and raw_argv[0] == "prompts" and raw_argv[1] == "build":
        build_parser = _prompts_build_parser()
        parsed, remaining = build_parser.parse_known_args(raw_argv[2:])
        as_json = bool(parsed.json)
        try:
            outcome = _dispatch_prompts_build(remaining, output=parsed.output)
        except (ValueError, OSError, KeyError) as error:
            return _emit_error(error, as_json=as_json)
        except KeyboardInterrupt:
            _write_stderr("Reader stopped")
            return 130
        return _emit_outcome(outcome, as_json=as_json)

    parser = _parser()
    args = parser.parse_args(raw_argv)
    as_json = bool(getattr(args, "json", False))
    try:
        result = _dispatch(args)
    except (ValueError, OSError, KeyError) as error:
        return _emit_error(error, as_json=as_json)
    except KeyboardInterrupt:
        _write_stderr("Reader stopped")
        return 130
    if isinstance(result, _CliOutcome):
        return _emit_outcome(result, as_json=as_json)
    if result is not None:
        _write_stdout(encode(result).decode("utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
