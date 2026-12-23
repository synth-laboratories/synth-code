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
from pathlib import Path
from typing import Any

from synth_code.terminal_output import print_bytes, print_text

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
from .backend.synth_econ_claims import as_text, project_claims
from .backend.synth_econ_package import read_regular_nofollow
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
    RunKind,
    classify_assistance,
    from_site_json,
    parse_cli_prompt_args,
    plan_fresh_retry,
    to_site_json,
)
from .backend.synth_econ_replay import ReplayOutcome
from .backend.synth_econ_reproduce import SubmissionLeakError
from .backend.synth_econ_trace import (
    EconTraceStore,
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
from .catalog_text import catalog_text
from .projection import snapshot
from .reader_server import serve
from .reproduce_cli import (
    REPLAY_EXIT,
    add_lean_arguments,
    add_reproduce_parser,
    is_replay,
    replay_runner,
    run_reproduce,
)
from .skill_install import install_skills
from .trace_cli import add_trace_parser, run_trace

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
    for action in ("resume", "snapshot", "reader", "artifact", "readiness", "claims"):
        command = sub.add_parser(action)
        command.add_argument("project", type=Path)
        if action == "snapshot":
            command.add_argument("output", type=Path)
        if action == "claims":
            command.add_argument("--json", action="store_true")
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
    explore.add_argument("--json", action="store_true")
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
    run.add_argument("--compile-only", action="store_true")
    add_lean_arguments(run)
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

    add_reproduce_parser(sub)
    add_trace_parser(sub)
    _add_prompts_parser(sub)
    _add_disclosure_parser(sub)
    return parser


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
    print_text(text, end="")


def _write_stderr(text: str) -> None:
    if not text.endswith("\n"):
        text += "\n"
    print_text(text, end="", file=sys.stderr)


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


def _dispatch_prompts_build(
    prompt_tokens: Sequence[str], *, output: Path | None
) -> _CliOutcome:
    sequence = parse_cli_prompt_args(prompt_tokens)
    if any(turn.kind is RunKind.RETRY for turn in sequence.turns):
        # No answer exists yet, so a part that rests on one is from the earlier run.
        plan_fresh_retry(sequence)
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
        raw = read_regular_nofollow(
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
        retry_seq = plan.sequence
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
        return _CliOutcome(*run_reproduce(args))
    if action == "trace":
        return _CliOutcome(*run_trace(args))
    if action == "prompts":
        return _dispatch_prompts(args)
    if action == "disclosure":
        return _dispatch_disclosure(args)
    if action == "explore":
        catalog = open_catalog(args.catalog) if args.catalog else PUBLIC_EXAMPLES
        if args.serve:
            return serve(None, catalog, port=args.port)
        return _CliOutcome({**CATALOG, "results": catalog}, text=catalog_text(catalog))
    if action == "skills":
        return install_skills(args.destination)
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
        print_bytes(project.content(state["artifacts"][args.role]["sha256"]))
        return None
    if action == "preview":
        if args.output is None:
            state = project.read()
            release, _ = manifest(project, state, args.include)
            return {"manifest_sha256": digest(encode(release)), "manifest": release}
        return build(project, args.include, args.output)
    if action == "replay":
        receipt = replay_runner(args).verify_project(
            project, expected=args.revision, compile_only=args.compile_only
        )
        return _CliOutcome(
            payload={"ok": receipt.passed, **receipt.to_dict()},
            exit_code=REPLAY_EXIT[receipt.outcome],
        )
    if action == "claims":
        claims = project_claims(project)
        return _CliOutcome({"claims": [item.to_dict() for item in claims]}, text=as_text(claims))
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


def _emit_error(error: BaseException, *, as_json: bool, replaying: bool = False) -> int:
    # A replay that stopped on an error has said nothing about the proof.
    exit_code = REPLAY_EXIT[ReplayOutcome.UNKNOWN] if replaying else 2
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
    return exit_code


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
        return _emit_error(error, as_json=as_json, replaying=is_replay(args))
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
