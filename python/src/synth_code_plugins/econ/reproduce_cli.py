"""``synth-econ reproduce``: open, study and replay digest-pinned public packages."""

from __future__ import annotations

import argparse
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path

from synth_code.credential_files import credential_directory, credential_file

from .backend.synth_econ_claims import as_text, package_claims
from .backend.synth_econ_investigation import start_investigation
from .backend.synth_econ_package import (
    PackageIntegrityError,
    extract_bundle_safely,
    locate_package,
    package_pin,
)
from .backend.synth_econ_replay import (
    IsolatedReplayRunner,
    ReplayOutcome,
    ReplayReceipt,
    ReplayVerdict,
)
from .backend.synth_econ_reproduce import (
    CredentialNames,
    PinnedPublicWorkspace,
    build_submission_preview,
    load_pinned_workspace,
    open_pinned_public_package,
    reproduce_replay,
)
from .backend.synth_econ_submission import Contribution, ContributionKind
from .replay_checker import replay_checker
from .trial_cli import add_preflight_arguments, add_run_parser, preflight_of, run_trial

__all__ = [
    "CREDENTIAL_NAMES",
    "REPLAY_EXIT",
    "add_lean_arguments",
    "add_reproduce_parser",
    "is_replay",
    "replay_runner",
    "run_reproduce",
]

CREDENTIAL_NAMES = CredentialNames(
    file=lambda name: credential_file(name) is not None, directory=credential_directory
)

# Payload, exit code and text.
Outcome = tuple[dict[str, object], int, str]


def add_lean_arguments(command: argparse.ArgumentParser) -> None:
    command.add_argument("--lean", type=Path, help="Lean executable (default: Notebook settings)")
    command.add_argument(
        "--lean-project", type=Path, help="Built Lake project (default: Notebook settings)"
    )


def add_reproduce_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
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
        help="Check the package's proof with Lean, offline (replication_eligible: false)",
    )
    rep_replay.add_argument("--workspace", type=Path, required=True)
    add_lean_arguments(rep_replay)
    rep_replay.add_argument("--json", action="store_true")

    rep_start = rep_sub.add_parser(
        "investigate", help="Start a private project from an opened package"
    )
    rep_start.add_argument("--workspace", type=Path, required=True)
    rep_start.add_argument("--project", type=Path, required=True, help="A new folder")
    rep_start.add_argument("--id", required=True)
    rep_start.add_argument("--actor", required=True)
    rep_start.add_argument(
        "--with-proof", action="store_true", help="Copy the published proof as the first draft"
    )
    rep_start.add_argument("--json", action="store_true")

    rep_claims = rep_sub.add_parser(
        "claims", help="Show what the package claims, by whom, and how it was checked"
    )
    rep_claims.add_argument("--workspace", type=Path, required=True)
    rep_claims.add_argument("--json", action="store_true")

    rep_preflight = rep_sub.add_parser(
        "preflight",
        help="Check model availability, permissions, network policy, and budget before launch",
    )
    add_preflight_arguments(rep_preflight, required=True)
    add_run_parser(rep_sub)

    rep_preview = rep_sub.add_parser(
        "preview-submission",
        help="Build a local-only sanitized submission preview (refuses private/secret leaks)",
    )
    rep_preview.add_argument("--workspace", type=Path, required=True)
    rep_preview.add_argument("--contributor", required=True)
    rep_preview.add_argument(
        "--kind",
        type=ContributionKind,
        choices=list(ContributionKind),
        required=True,
        help="What is being contributed",
    )
    rep_preview.add_argument("--claim", required=True, help="What it claims, and its scope")
    scope_group = rep_preview.add_mutually_exclusive_group()
    scope_group.add_argument("--confidential", action="store_true", default=False)
    scope_group.add_argument("--public", action="store_true", default=False)
    rep_preview.add_argument("--sharing-consent", action="store_true", default=False)
    rep_preview.add_argument("--ai-role", dest="ai_roles", action="append")
    rep_preview.add_argument("--output", type=Path)
    rep_preview.add_argument("--json", action="store_true")


def _source_pin(source: Path) -> str:
    if source.is_symlink():
        raise PackageIntegrityError(f"Refusing symlink source package path: {source}")
    if not source.exists():
        raise PackageIntegrityError(f"Public package source does not exist: {source}")
    if source.is_file():
        with tempfile.TemporaryDirectory(prefix=".econ-hash-") as tmp:
            extract_bundle_safely(source, Path(tmp))
            return package_pin(*locate_package(Path(tmp)))
    return package_pin(*locate_package(source))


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
    return load_pinned_workspace(_resolve_pinned_workspace_dir(workspace_path))


# 1 is Python's own failure.
REPLAY_EXIT = {
    ReplayOutcome.PROVED: 0,
    ReplayOutcome.REFUSED: 2,
    ReplayOutcome.UNKNOWN: 3,
}
_REPLAY_LABEL = {
    ReplayVerdict.ACCEPTED: "accepted",
    ReplayVerdict.COMPILED_ONLY: "compiled only (no separate target statement in this package)",
    ReplayVerdict.REJECTED: "rejected",
    ReplayVerdict.NOT_REPLAYED: "none (not replayed)",
}


def replay_runner(args: argparse.Namespace) -> IsolatedReplayRunner:
    return IsolatedReplayRunner(replay_checker(args.lean, args.lean_project))


def _replay_text(receipt: ReplayReceipt) -> str:
    finding = receipt.finding
    lines = [f"Outcome: {receipt.outcome}", f"Replay verdict: {_REPLAY_LABEL[receipt.verdict]}"]
    if not receipt.compiled:
        lines.append(f"reason: {finding.code}")
        if finding.detail:
            lines.append(finding.detail)
    if finding.statement is not None:
        lines.append(f"checked statement: {finding.statement}")
        lines.append(f"axioms: {', '.join(finding.axioms) or 'none'}")
    if finding.target_statement is not None and not receipt.compiled:
        lines.append(f"target statement: {finding.target_statement}")
    if finding.lean is not None:
        mathlib = finding.lean.mathlib_revision
        lines.append(f"lean: {finding.lean.version}" + (f", mathlib {mathlib}" if mathlib else ""))
    return "\n".join(lines)


def is_replay(args: argparse.Namespace) -> bool:
    return args.action == "replay" or (
        args.action == "reproduce" and args.reproduce_action == "replay"
    )


def _open(args: argparse.Namespace) -> Outcome:
    given = args.expected_manifest_sha256
    pin = _source_pin(args.source) if given is None else given
    workspace = open_pinned_public_package(
        args.source, args.workspace, expected_manifest_sha256=pin
    )
    package, recipe = workspace.package, workspace.declared_recipe
    payload: dict[str, object] = {
        "ok": True,
        "layout": str(package.layout),
        "pin_source": "computed" if given is None else "given",
        "workspace_dir": str(workspace.root),
        "package_dir": str(workspace.package_dir),
        "metadata_path": str(workspace.metadata_path),
        "manifest_sha256": workspace.manifest_sha256,
        "problem_id": package.problem_id,
        "title": package.title,
        "version": package.version,
        "recipe_sha256": None if recipe is None else recipe.recipe_sha256,
        "declared_model": None if recipe is None else recipe.model_snapshot,
        "artifact_count": len(workspace.artifact_digests),
        "credentials_required": workspace.credentials_required,
        "offline_readable": workspace.offline_readable,
        "inherited_approvals": list(workspace.inherited_approvals),
    }
    lines = [
        f"Opened package {package.problem_id} {package.version}",
        f"sha256: {workspace.manifest_sha256}"
        + (" (computed from this copy)" if given is None else ""),
        f"workspace: {workspace.root}",
    ]
    if recipe is not None:
        lines.append(f"declared_model: {recipe.model_snapshot}")
    return payload, 0, "\n".join(lines)


def _replay(args: argparse.Namespace, workspace: PinnedPublicWorkspace) -> Outcome:
    receipt = reproduce_replay(workspace, runner=replay_runner(args))
    text = (
        f"{_replay_text(receipt.replay_receipt)}\n"
        f"replication_eligible: {str(receipt.replication_eligible).lower()}\n"
        f"claim_type: {receipt.claim_type}\n"
        f"inference_calls: {receipt.inference_calls}"
    )
    return {"ok": receipt.passed, **receipt.to_dict()}, REPLAY_EXIT[receipt.outcome], text


def _investigate(args: argparse.Namespace, workspace: PinnedPublicWorkspace) -> Outcome:
    project = start_investigation(
        workspace, args.project, key=args.id, actor=args.actor, with_proof=args.with_proof
    )
    state = project.read()
    payload: dict[str, object] = {
        "ok": True,
        "project_dir": str(project.root),
        "revision": state["revision"],
        "question": state["question"],
        "origin": state["origin"],
        "artifacts": sorted(state["artifacts"]),
    }
    text = (
        f"Project: {project.root}\nquestion: {state['question']}\n"
        f"revision: {state['revision']}\nartifacts: {', '.join(sorted(state['artifacts']))}"
    )
    return payload, 0, text


def _claims(args: argparse.Namespace, workspace: PinnedPublicWorkspace) -> Outcome:
    claims = package_claims(workspace)
    return {"claims": [item.to_dict() for item in claims]}, 0, as_text(claims)


def _preflight(args: argparse.Namespace, workspace: PinnedPublicWorkspace) -> Outcome:
    diff = preflight_of(args, workspace)
    lines = [
        f"Preflight can_launch: {str(diff.can_launch).lower()}",
        f"declared_model: {diff.declared_model} ({diff.model_diff})",
        f"budget_ok: {str(diff.budget_ok).lower()} "
        f"(estimated={diff.estimated_cost_usd:.4f}, max={diff.max_cost_usd:.4f})",
    ]
    if diff.blocking_reasons:
        lines.append("blocking_reasons: " + "; ".join(diff.blocking_reasons))
    return {"ok": diff.can_launch, **diff.to_dict()}, 0 if diff.can_launch else 2, "\n".join(lines)


def _preview(args: argparse.Namespace, workspace: PinnedPublicWorkspace) -> Outcome:
    preview = build_submission_preview(
        workspace,
        credentials=CREDENTIAL_NAMES,
        contributor=args.contributor,
        contribution=Contribution(args.kind, args.claim),
        ai_roles=tuple(args.ai_roles) if args.ai_roles else ("none",),
        sharing_consent=args.sharing_consent,
        confidential=not args.public,
        output_dir=args.output,
    )
    payload: dict[str, object] = {
        "ok": True,
        "preview_id": preview.preview_id,
        "preview_dir": str(preview.preview_dir),
        "preview_manifest_path": str(preview.preview_manifest_path),
        "preview_sha256": preview.preview_sha256,
        "source_manifest_sha256": preview.source_manifest_sha256,
        "contributor": preview.contributor,
        "kind": str(args.kind),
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
    return payload, 0, text


_ACTIONS: Mapping[str, Callable[[argparse.Namespace, PinnedPublicWorkspace], Outcome]] = {
    "replay": _replay,
    "investigate": _investigate,
    "claims": _claims,
    "preflight": _preflight,
    "run": run_trial,
    "preview-submission": _preview,
}


def run_reproduce(args: argparse.Namespace) -> Outcome:
    if args.reproduce_action == "open":
        return _open(args)
    return _ACTIONS[args.reproduce_action](args, _load_pinned_workspace(args.workspace))
