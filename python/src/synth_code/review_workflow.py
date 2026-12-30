"""Save an inspected comparison and its Temper trigger as a local, versioned review."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .limits import LIMITS

__all__ = [
    "ARRANGEMENT_SCHEMA",
    "FORMAT",
    "WORKSPACE_WORKFLOWS_DIR",
    "ReviewWorkflowRefused",
    "SavedWorkspaceWorkflow",
    "apply_arrangement",
    "apply_workspace_workflows",
    "build_workflow_from_review",
    "capture",
    "default_workspace_policy",
    "digest",
    "extract_arrangement",
    "load",
    "load_workspace_workflows",
    "parser",
    "portable_title",
    "run",
    "save_workspace_workflow",
    "set_workspace_workflow_enabled",
    "store",
    "workspace_ledger",
    "workspace_workflows_dir",
]

ARRANGEMENT_SCHEMA = "synth.review-arrangement.v1"
FORMAT = "synth.review-workflow.v1"
WORKSPACE_WORKFLOWS_DIR = ".synth-code/review-workflows"
_MOUNT_LAYOUT_FIELDS = ("id", "source_id", "view_id", "slot", "density", "comparison")
_PREDICATE = ("on", "field", "equals")
_WORKFLOW_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_WORKFLOW_ID_MAX_CHARS = LIMITS.hillclimb_glyph_candidate_id_chars_max


class ReviewWorkflowRefused(ValueError):
    """Fail-closed typed refusal for workspace review-workflow persistence and auto-apply."""

    def __init__(self, code: str, stage: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.stage = stage
        self.detail = detail

    def payload(self) -> dict[str, str]:
        return {
            "service": "review-workflow",
            "stage": self.stage,
            "code": self.code,
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class SavedWorkspaceWorkflow:
    """One persisted workspace review workflow discovered for automatic run evaluation."""

    workflow_id: str
    ledger_path: Path
    revision: str
    enabled: bool
    definition: Any

    def to_summary(self) -> dict[str, Any]:
        return {
            "workflow_id": self.workflow_id,
            "ledger": str(self.ledger_path),
            "revision": self.revision,
            "enabled": self.enabled,
            "trigger_on": self.definition.trigger.on,
            "name": self.definition.name,
        }


def parser(command):
    verbs = command.add_subparsers(dest="verb", required=True)
    save = verbs.add_parser("save")
    _save_arguments(save)
    revise = verbs.add_parser("revise")
    revise.add_argument("parent", type=Path)
    revise.add_argument("file", type=Path)
    _edit_arguments(revise, required=True)
    for name in ("preview", "replay", "explain"):
        on_event = verbs.add_parser(name)
        on_event.add_argument("file", type=Path)
        on_event.add_argument("--event", type=int, required=True)
        if name == "preview":
            _edit_arguments(on_event, required=False)
    for name in ("bind", "unbind"):
        binding = verbs.add_parser(name, help=f"{name.title()} a saved review in the attached workspace")
        binding.add_argument("file", type=Path)
    save_wf = verbs.add_parser("save-workflow", help="Save as workflow into a versioned ledger")
    save_wf.add_argument("ledger", type=Path)
    save_wf.add_argument("definition", type=Path, help="Workflow v2 JSON or saved v1 review JSON")
    save_wf.add_argument("--workspace-id", default="default")
    for state_verb in ("pause", "resume"):
        sv = verbs.add_parser(state_verb, help=f"{state_verb.title()} live workflow trigger admissions")
        sv.add_argument("ledger", type=Path)
        sv.add_argument("--reason", default=f"owner_{state_verb}d")
    admit = verbs.add_parser("admit", help="Admit a committed event JSON file idempotently")
    admit.add_argument("ledger", type=Path)
    admit.add_argument("--event-file", type=Path, required=True)
    admit.add_argument("--policy-file", type=Path, required=True)
    admit.add_argument("--revision")
    runs_cmd = verbs.add_parser("runs", help="List or reopen committed workflow runs")
    runs_cmd.add_argument("ledger", type=Path)
    runs_cmd.add_argument("--run-id")
    runs_cmd.add_argument("--workspace-id")
    p_init = verbs.add_parser("promotion-init", help="Save built-in Hillclimb promotion review workflow")
    p_init.add_argument("ledger", type=Path)
    p_init.add_argument("--workspace-id", required=True)
    p_init.add_argument("--cooldown-seconds", type=int, default=0)
    p_run = verbs.add_parser("promotion-run", help="Run saved promotion review on the next candidate")
    p_run.add_argument("ledger", type=Path)
    p_run.add_argument("--bundle", type=Path, required=True)
    p_run.add_argument("--policy-file", type=Path, required=True)
    p_arm = verbs.add_parser("promotion-arm", help="Run the saved review on the next local candidate completion")
    p_arm.add_argument("ledger", type=Path)
    p_arm.add_argument("--policy-file", type=Path, required=True)
    p_arm.add_argument("--cause", type=int, default=1)
    p_arm.add_argument("--replace-arm-seq", type=int)
    p_arm.add_argument("--replace-arm-sha256")
    p_status = verbs.add_parser("promotion-status", help="Inspect the next-candidate arm")
    p_status.add_argument("ledger", type=Path)
    p_deliver = verbs.add_parser("promotion-deliver", help="Resume delivery of an already committed candidate")
    p_deliver.add_argument("ledger", type=Path)
    p_local = verbs.add_parser("promotion-local", help="Evaluate a local Craftax candidate and explicitly admit its receipt")
    p_local.add_argument("--policy-file", type=Path, required=True)
    p_evaluate = verbs.add_parser("promotion-evaluate", help="Evaluate a local Craftax candidate and deliver its completion")
    for evaluation in (p_local, p_evaluate):
        evaluation.add_argument("ledger", type=Path)
        for field in ("task", "candidate", "scenario"):
            evaluation.add_argument(f"--{field}", type=Path, required=True)
        evaluation.add_argument("--scenario-sha256", required=True)
        evaluation.add_argument("--cause", type=int, default=1)
    p_decision = verbs.add_parser("promotion-decision", help="Record an owner decision on a retained local candidate review")
    p_decision.add_argument("ledger", type=Path)
    p_decision.add_argument("--workflow-run-id", required=True)
    p_decision.add_argument("--kind", required=True, choices=("retain_baseline", "record_inconclusive"))
    p_decision.add_argument("--rationale", required=True)
    p_present = verbs.add_parser("promotion-present", help="Open retained development evidence in Glyph")
    p_present.add_argument("ledger", type=Path)
    p_present.add_argument("--workflow-run-id", required=True)
    p_correct = verbs.add_parser("promotion-correct", help="Withdraw a development observation from a retained local review")
    p_correct.add_argument("ledger", type=Path)
    p_correct.add_argument("--workflow-run-id", required=True)
    p_correct.add_argument("--seed", action="append", required=True)
    p_correct.add_argument("--reason", required=True)
    p_diff = verbs.add_parser("preview-diff", help="Side-effect-free dual-revision preview on retained events")
    _preview_diff_arguments(p_diff)
    adopt = verbs.add_parser("adopt", help="Adopt a previewed workflow revision at explicit boundary")
    adopt.add_argument("ledger", type=Path)
    adopt.add_argument("--candidate", type=Path, required=True)
    adopt.add_argument("--expected-active", required=True)
    adopt.add_argument("--reason", default="adopt_previewed_revision")
    revert = verbs.add_parser("revert", help="Revert active workflow revision to a pinned SHA-256")
    revert.add_argument("ledger", type=Path)
    revert.add_argument("--target", required=True)
    revert.add_argument("--expected-active", required=True)
    revert.add_argument("--reason", default="revert_revision")
    why = verbs.add_parser("why", help="Explain why a workflow rule fired or stayed quiet")
    _why_arguments(why)
    listed = verbs.add_parser("list", help="List saved workspace workflows applied to subsequent runs")
    listed.add_argument("--workspace-dir", type=Path, default=None)
    listed.add_argument("--all", dest="include_disabled", action="store_true")
    for toggle in ("enable", "disable"):
        tv = verbs.add_parser(toggle, help=f"{toggle.title()} a saved workspace workflow")
        tv.add_argument("workflow_id")
        tv.add_argument("--workspace-dir", type=Path, default=None)
        tv.add_argument("--reason", default=None)
    applied = verbs.add_parser("apply", help="Evaluate enabled workspace workflows against run events JSON")
    applied.add_argument("--events-file", type=Path, required=True)
    applied.add_argument("--workspace-dir", type=Path, default=None)
    applied.add_argument("--workspace-id", default=None)
    applied.add_argument("--policy-file", type=Path, default=None)


def _preview_diff_arguments(p_diff: argparse.ArgumentParser) -> None:
    p_diff.add_argument("ledger", type=Path)
    p_diff.add_argument("--candidate", type=Path, required=True)
    p_diff.add_argument("--events-file", type=Path, required=True)
    p_diff.add_argument("--policy-file", type=Path, required=True)
    p_diff.add_argument("--base-revision")


def _why_arguments(why: argparse.ArgumentParser) -> None:
    why.add_argument("ledger", type=Path)
    why.add_argument("--run-id", required=True)
    why.add_argument("--event-file", type=Path, required=True)
    why.add_argument("--policy-file", type=Path)
    why.add_argument("--question", default="Why did Advisor interrupt me?")
    why.add_argument("--now-seconds", type=int)


def inspect_from_terminal(client, arguments: list[str], workspace: Path) -> str:
    if client.viewer is not None:
        raise ReviewWorkflowRefused("workflow_owner_required", "inspect", "Attach as the workspace owner to inspect a workflow.")
    parser = TerminalWorkflowParser(prog="/workflow", add_help=False, allow_abbrev=False)
    verbs = parser.add_subparsers(dest="verb", required=True)
    _why_arguments(verbs.add_parser("why", add_help=False, allow_abbrev=False))
    _preview_diff_arguments(verbs.add_parser("preview-diff", add_help=False, allow_abbrev=False))
    args = vars(parser.parse_args(arguments))
    for key, value in args.items():
        if isinstance(value, Path):
            path = (workspace / value).resolve(strict=True)
            if not path.is_relative_to(workspace):
                raise ReviewWorkflowRefused("workflow_workspace_mismatch", "inspect", "Choose files inside the attached workspace.")
            args[key] = path

    result = _run_ledger_verb(args["verb"], args)
    return json.dumps(result, ensure_ascii=False, indent=2)


def _save_arguments(save: argparse.ArgumentParser) -> None:
    save.add_argument("file", type=Path)
    save.add_argument("--name", required=True)
    save.add_argument("--panel", required=True)
    save.add_argument("--episode", required=True)
    save.add_argument("--receipt", required=True, type=int)
    save.add_argument("--include-layout", action="store_true", help="Save the observed panel arrangement with the workflow")
    _edit_arguments(save, required=True)


class TerminalWorkflowParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ValueError(f"{self.prog}: {message}")


def save_from_terminal(client, arguments: list[str], workspace: Path) -> str:
    from .cli import CliInputError

    if client.viewer is not None:
        raise ReviewWorkflowRefused("workflow_owner_required", "save", "Attach as the workspace owner to save a workflow.")
    if "--demonstrated" in arguments:  # what was taught in this session's Rex pane
        from .edition import Feature, feature_available

        if not feature_available(Feature.SIDE_AGENTS_MCP):
            raise ReviewWorkflowRefused("edition_unavailable", "save", "Rex lessons are not in this edition.")
        from .rex_teach import save_from_terminal as save_demonstrated
        return save_demonstrated(client, arguments, workspace)
    parser = TerminalWorkflowParser(prog="/save-workflow", add_help=False, allow_abbrev=False)
    _save_arguments(parser)
    args = vars(parser.parse_args(arguments))
    path = workspace / args["file"]
    resolved = path.resolve()
    if path.is_symlink() or not resolved.is_relative_to(workspace):
        raise ReviewWorkflowRefused("workflow_workspace_mismatch", "save", "Choose a workflow file inside the attached workspace.")
    args["file"] = resolved
    try:
        receipt = run(client, args | {"verb": "save"})
    except CliInputError as error:
        raise ValueError(error.detail) from error
    doc, _ = load(args["file"])
    definition = build_workflow_from_review(doc, workspace_id=str(workspace))
    summary = definition.body_dict()
    fields = (
        ("Name", "name"), ("Inputs", "inputs"), ("Trigger", "trigger"),
        ("Steps", "steps"), ("Stopping conditions", "stopping_conditions"),
        ("Role grants", "role_grants"), ("Effects", "effects"),
    )
    lines = [f"Saved workflow {definition.workflow_id}", f"Revision {receipt['revision']}"]
    for label, key in fields:
        lines.append(f"{label}  {json.dumps(summary[key], ensure_ascii=False)}")
    return "\n".join(lines)


def _edit_arguments(verb, *, required):
    verb.add_argument("--panel-title", help="Comparison title to use when replaying this revision")
    verb.add_argument("--on", required=required, default=argparse.SUPPRESS)
    verb.add_argument("--field", required=required, default=argparse.SUPPRESS)
    verb.add_argument("--equals", required=required, default=argparse.SUPPRESS,
                      type=json.loads, help="JSON string, number or boolean")


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def load(path):
    try:
        raw = Path(path).read_bytes()
    except OSError as error:
        raise ReviewWorkflowRefused(
            "workflow_file_unreadable",
            "load",
            f"Could not read workflow file {path}: {error.strerror or error}",
        ) from error
    try:
        doc = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ReviewWorkflowRefused(
            "workflow_file_invalid_json",
            "load",
            f"Workflow file {path} is not valid JSON: {error}",
        ) from error
    if not isinstance(doc, dict) or "revision" not in doc:
        raise ReviewWorkflowRefused(
            "workflow_file_invalid",
            "load",
            f"Workflow file {path} must be a JSON object with a revision field.",
        )
    revision = doc.pop("revision")
    if doc.get("format") != FORMAT or digest(doc) != revision:
        raise ReviewWorkflowRefused(
            "workflow_revision_mismatch",
            "load",
            "Workflow revision does not match its contents",
        )
    return doc, revision


def store(path, doc):
    revision = digest(doc)
    data = json.dumps(doc | {"revision": revision}, indent=2, allow_nan=False).encode() + b"\n"
    # Publish complete bytes without replacing an existing revision.
    with tempfile.NamedTemporaryFile(dir=path.parent) as tmp:
        tmp.write(data)
        tmp.flush()
        os.fsync(tmp.fileno())
        try:
            os.link(tmp.name, path)
        except FileExistsError:
            if path.read_bytes() != data:
                raise ValueError("Workflow revision path already contains another revision") from None
    return {"path": str(path), "revision": revision, "parent": doc["parent"]}


def portable_title(spec, rows):
    """Keep an authored topic unless its title names an observation from this run."""
    title = spec["title"]
    identity = spec["episode"]
    for row in rows:
        key = row.get(identity) if isinstance(row, dict) else None
        if isinstance(key, str) and key and key in title and re.search(r"(?<!\w)" + re.escape(key) + r"(?!\w)", title):
            subject = spec.get("subject", identity).replace("_", " ")
            metrics = " / ".join(field.replace("_", " ") for field in spec["fields"])
            rebuilt = f"{metrics} by {subject}"
            return rebuilt if len(rebuilt.encode()) <= 96 else f"Observations by {subject}"
    return title


def _validate_arrangement(raw: object, *, stage: str) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise ReviewWorkflowRefused("invalid_arrangement", stage, "Workflow arrangement must be a JSON object")
    mounts_raw = raw.get("mounts")
    if not isinstance(mounts_raw, Sequence) or isinstance(mounts_raw, (str, bytes)) or any(
        not isinstance(item, Mapping) for item in mounts_raw
    ):
        raise ReviewWorkflowRefused("invalid_arrangement", stage, "Workflow arrangement mounts must be a list of objects")
    mounts = [
        {key: item[key] for key in _MOUNT_LAYOUT_FIELDS if key in item}
        for item in mounts_raw
    ]
    pins_raw = raw.get("pins", ())
    if not isinstance(pins_raw, Sequence) or isinstance(pins_raw, (str, bytes)):
        raise ReviewWorkflowRefused("invalid_arrangement", stage, "Workflow arrangement pins must be a list")
    schema = raw.get("schema", ARRANGEMENT_SCHEMA)
    if schema != ARRANGEMENT_SCHEMA:
        raise ReviewWorkflowRefused("invalid_arrangement", stage, f"Unsupported arrangement schema: {schema!r}")
    return {
        "schema": ARRANGEMENT_SCHEMA,
        "layout_revision": raw.get("layout_revision"),
        "mounts": mounts,
        "pins": list(pins_raw),
    }


def _snapshot_arrangement(observed: Mapping[str, Any]) -> dict[str, Any]:
    layout = observed.get("layout") if isinstance(observed.get("layout"), Mapping) else {}
    return _validate_arrangement(
        {
            "schema": ARRANGEMENT_SCHEMA,
            "layout_revision": observed.get("revision"),
            "mounts": layout.get("mounts", ()),
            "pins": layout.get("pins", ()),
        },
        stage="capture",
    )


def extract_arrangement(doc_or_definition: Any) -> dict[str, Any] | None:
    """Return the validated Rex/panel layout arrangement persisted with a workflow, or `None` if absent."""
    raw: object = None
    if isinstance(doc_or_definition, Mapping):
        if "arrangement" in doc_or_definition and doc_or_definition["arrangement"] is not None:
            raw = doc_or_definition["arrangement"]
        elif isinstance(doc_or_definition.get("origin"), Mapping):
            raw = doc_or_definition["origin"].get("arrangement")
    elif hasattr(doc_or_definition, "origin") and isinstance(doc_or_definition.origin, Mapping):
        raw = doc_or_definition.origin.get("arrangement")
    else:
        raise ReviewWorkflowRefused("invalid_arrangement", "arrangement", "Unsupported workflow record type")
    return None if raw is None else _validate_arrangement(raw, stage="arrangement")


def apply_arrangement(
    client: Any,
    doc_or_definition: Any,
    *,
    expected_revision: int | None = None,
) -> dict[str, Any]:
    """Re-apply a workflow's saved layout arrangement through `ui_manage observe`/`apply`."""
    arrangement = extract_arrangement(doc_or_definition)
    if arrangement is None:
        raise ReviewWorkflowRefused("arrangement_missing", "arrangement", "Workflow does not contain a saved arrangement")
    revision = expected_revision
    if revision is None:
        observed = client.send("ui_manage", action="observe", args={})
        if not isinstance(observed, Mapping) or type(observed.get("revision")) is not int:
            raise ReviewWorkflowRefused("invalid_layout_state", "arrangement", "ui_manage observe lacked integer revision")
        revision = observed["revision"]
    changes = [{"change": "mount", "mount": dict(mount)} for mount in arrangement["mounts"]]
    receipt = client.send("ui_manage", action="apply", args={"expected_revision": revision, "changes": changes})
    return {
        "applied": True,
        "schema": ARRANGEMENT_SCHEMA,
        "expected_revision": revision,
        "mounts": len(changes),
        "receipt": receipt,
    }


def capture(
    client,
    args,
    *,
    include_layout: bool = False,
    arrangement: Mapping[str, Any] | None = None,
):
    layout = client.send("ui_manage", action="observe", args={})
    mount = next((m for m in layout["layout"]["mounts"] if m["id"] == args["panel"]), None)
    if not mount or not mount.get("comparison"):
        raise ValueError("Select a mounted episode comparison")
    seq = args["receipt"]
    event = client.event(seq)
    if event["kind"] != "source.fact":
        raise ValueError("Receipt must name a source fact in this run")
    fact = event["payload"]
    if fact["source"] != mount["source_id"]:
        raise ValueError("Receipt and comparison refer to different sources")
    spec = mount["comparison"]
    rows = fact["payload"] if fact["plugin"] == "glyph" else {fact["kind"]: fact["payload"]}
    for key in spec["rows"]:
        rows = rows.get(key) if isinstance(rows, dict) else None
    matches = [row for row in rows if isinstance(row, dict) and row.get(spec["episode"]) == args["episode"]] if isinstance(rows, list) else []
    if len(matches) != 1:
        from .cli import CliInputError
        raise CliInputError("review_episode_unresolved",
            f"Episode {args['episode']!r} matched {len(matches)} rows for {spec['episode']!r} in receipt {seq}.",
            hint="Use the episode identifier displayed in the mounted comparison.",
            ids={"panel": mount["id"], "source": fact["source"], "event": seq})
    origin = {"run": client.run, "event": seq, "source": fact["source"], "panel": mount["id"],
              "layout_revision": layout["revision"], "episode": args["episode"], "row_sha256": digest(matches[0]),
              "fact_sha256": digest(fact)}
    # Cursor channels and panel ownership belong to the source session.
    review = {k: mount[k] for k in ("source_id", "view_id", "slot", "density", "comparison")}
    title = portable_title(spec, rows) if args.get("panel_title") is None else args["panel_title"]
    review["comparison"] = spec | {"title": title}
    review["id"] = "review-" + args["name"]
    machine = {"name": args["name"], "goal": title, "initial": "watching", "limit": 1, "requires": [],
               "transitions": [{"from": "watching", "to": "reviewed", "action": {"kind": "review", "mount": review}}]}
    doc = {"format": FORMAT, "parent": None, "origin": origin, "machine": machine}
    if arrangement is not None:
        doc["arrangement"] = _validate_arrangement(arrangement, stage="capture")
    elif include_layout or args.get("include_layout"):
        doc["arrangement"] = _snapshot_arrangement(layout)
    return doc


def _apply_edits(doc, args):
    """Apply one complete predicate or a title edit to a freshly loaded document."""
    selected = [key for key in _PREDICATE if key in args]
    if selected and len(selected) != len(_PREDICATE):
        from .cli import CliInputError

        raise CliInputError("review_predicate_incomplete", "Supply --on, --field and --equals together.")
    title = args.get("panel_title")
    transition = doc["machine"]["transitions"][0]
    if title is not None:
        comparison = transition["action"]["mount"]["comparison"]
        transition["action"]["mount"]["comparison"] = comparison | {"title": title}
        doc["machine"]["goal"] = title
    transition.update({key: args[key] for key in selected})
    return bool(selected or title is not None)


def _explain(client, doc, revision, event):
    """Look up the applied result for this exact run, revision and input cursor."""
    from .history import events

    trigger = client.event(event)
    predicate = doc["machine"]["transitions"][0]
    detail = {
        "event": event,
        "event_kind": trigger["kind"],
        "parent": doc["parent"],
        "revision_state": "committed",
        "predicate": {key: predicate[key] for key in _PREDICATE},
        "receipt": None,
        "outcome": "not_replayed",
        "reason": "no_retained_replay",
    }
    for row in events(client, after=event):
        if row["kind"] != "workflow.reviewed" or row["run"] != client.run:
            continue
        payload = row["payload"]
        if payload["revision"] != revision or payload["event"] != event:
            continue
        reason = payload["reason"]
        return detail | {
            "receipt": row["seq"],
            "outcome": "fired" if reason == "mounted" else "silent",
            "reason": reason,
            "trigger_reason": payload["trigger"]["reason"],
        }
    return detail


def build_workflow_from_review(
    doc: dict,
    *,
    workspace_id: str,
    cooldown_seconds: int = 0,
    max_runs_per_workspace: int | None = None,
):
    """Promote an inspected v1 review comparison document into a versioned v2 WorkflowDefinition."""
    from .limits import LIMITS
    from .workflow_runtime import (
        RoleGrant,
        ScalarPredicate,
        StoppingConditions,
        TriggerSpec,
        WorkflowDefinition,
        WorkflowEffect,
        WorkflowInputSpec,
        WorkflowStep,
    )

    if doc.get("format") != FORMAT:
        raise ValueError("Expected a synth.review-workflow.v1 document")
    machine = doc["machine"]
    transition = machine["transitions"][0]
    action = transition["action"]
    if action.get("kind") != "review":
        raise ValueError("Saved review workflow only permits review mount actions")
    predicates = (
        (ScalarPredicate(field=transition["field"], value=transition["equals"]),)
        if "field" in transition and "equals" in transition
        else ()
    )
    origin = dict(doc["origin"]) | {"workspace_id": workspace_id}
    if doc.get("arrangement") is not None:
        origin["arrangement"] = _validate_arrangement(doc["arrangement"], stage="build")
    run_cap = LIMITS.artifact_comparison_events_max if max_runs_per_workspace is None else max_runs_per_workspace
    return WorkflowDefinition(
        workflow_id=machine["name"],
        name=machine["goal"],
        goal=machine["goal"],
        inputs=(
            WorkflowInputSpec("source_fact", "source.fact"),
            WorkflowInputSpec("episode", "episode_id"),
        ),
        trigger=TriggerSpec(on=transition["on"], predicates=predicates, require_approved_probe=True),
        steps=(
            WorkflowStep("capture_evidence", "Read matching committed event fact", "core"),
            WorkflowStep("mount_comparison", "Mount pinned episode comparison", "visualizer", ("capture_evidence",)),
        ),
        stopping_conditions=StoppingConditions(
            max_runs_per_workspace=run_cap,
            max_effects_per_run=max(1, machine.get("limit", 1)),
            cooldown_seconds=cooldown_seconds,
        ),
        role_grants=(
            RoleGrant("core", ("read_source_fact",)),
            RoleGrant("visualizer", ("mount_review_panel",)),
        ),
        effects=(
            WorkflowEffect("mount_review", "review_mount", "visualizer", dict(action["mount"])),
        ),
        origin=origin,
    )


def _read_json(path: Path) -> dict:
    return json.loads(path.read_bytes().decode("utf-8"))


def _parse_policy(raw: dict):
    from .workflow_runtime import WorkspacePolicy

    return WorkspacePolicy(
        workspace_id=raw["workspace_id"],
        granted_roles={role: frozenset(caps) for role, caps in raw["granted_roles"].items()},
        max_runs_per_workflow=raw["max_runs_per_workflow"],
        max_effects_per_run=raw["max_effects_per_run"],
        allowed_sources=frozenset(raw.get("allowed_sources", ())),
        approved_probe_digests=frozenset(raw.get("approved_probe_digests", ())),
        allow_experimental_ar_swarm=bool(raw.get("allow_experimental_ar_swarm", False)),
    )


def _parse_event(raw: dict):
    from .workflow_runtime import CommittedEvent, ProbeApproval

    ap_raw = raw.get("probe_approval")
    approval = None if ap_raw is None else ProbeApproval(**ap_raw)
    return CommittedEvent(
        workspace_id=raw["workspace_id"],
        run_id=raw["run_id"],
        seq=raw["seq"],
        kind=raw["kind"],
        source=raw["source"],
        payload=raw["payload"],
        timestamp_seconds=raw["timestamp_seconds"],
        source_is_probe=bool(raw.get("source_is_probe", False)),
        probe_approval=approval,
        grant_workspace_id=raw.get("grant_workspace_id"),
        read_by_role=bool(raw.get("read_by_role", True)),
        delivery_confirmed=bool(raw.get("delivery_confirmed", True)),
        delivery_sent_at_seconds=raw.get("delivery_sent_at_seconds"),
        delivery_deadline_seconds=raw.get("delivery_deadline_seconds"),
        retracted=bool(raw.get("retracted", False)),
        retraction_reason=raw.get("retraction_reason"),
        superseded_by_seq=raw.get("superseded_by_seq"),
        idempotency_key=raw.get("idempotency_key"),
    )


def _run_ledger_verb(verb: str, args: dict) -> dict:
    from .promotion_review import (
        PromotionReviewExecutor,
        RunnerCapabilities,
        SeedEvaluation,
        build_promotion_workflow_definition,
    )
    from .workflow_explain import (
        adopt_previewed_revision,
        explain_run_record,
        preview_revision_pair,
        revert_to_revision,
    )
    from .workflow_runtime import (
        WORKFLOW_FORMAT,
        WorkflowDefinition,
        WorkflowLedger,
        WorkflowRuntime,
    )

    ledger = WorkflowLedger(args["ledger"])
    runtime = WorkflowRuntime(ledger)
    if verb == "save-workflow":
        raw = _read_json(args["definition"])
        if raw.get("format") == FORMAT:
            body, _ = load(args["definition"])
            definition = build_workflow_from_review(body, workspace_id=args["workspace_id"])
        elif raw.get("format") == WORKFLOW_FORMAT:
            definition = WorkflowDefinition.from_document(raw, verify_revision="revision" in raw)
        else:
            raise ValueError(f"Unsupported workflow definition format: {raw.get('format')!r}")
        return ledger.save_revision(definition)
    if verb == "pause":
        return runtime.pause(reason=args["reason"])
    if verb == "resume":
        return runtime.resume(reason=args["reason"])
    if verb == "admit":
        event = _parse_event(_read_json(args["event_file"]))
        policy = _parse_policy(_read_json(args["policy_file"]))
        return runtime.admit_event(event, policy, revision=args.get("revision")).to_dict()
    if verb == "runs":
        if args.get("run_id"):
            return ledger.open_run(args["run_id"]).to_dict()
        return {
            "active_revision": ledger.active_revision(),
            "trigger_state": ledger.trigger_state().value,
            "runs": [row.to_dict() for row in ledger.list_runs(workspace_id=args.get("workspace_id"))],
        }
    if verb == "promotion-init":
        definition = build_promotion_workflow_definition(
            workspace_id=args["workspace_id"], cooldown_seconds=args["cooldown_seconds"]
        )
        return ledger.save_revision(definition)
    if verb == "promotion-run":
        bundle = _read_json(args["bundle"])
        policy = _parse_policy(_read_json(args["policy_file"]))
        caps = RunnerCapabilities(supports_ar_swarm=policy.allow_experimental_ar_swarm)
        executor = PromotionReviewExecutor(ledger)
        return executor.run_on_next_candidate(
            event=_parse_event(bundle["event"]),
            baseline=[SeedEvaluation.from_payload(x) for x in bundle["baseline"]],
            candidate=[SeedEvaluation.from_payload(x) for x in bundle["candidate"]],
            policy=policy,
            sealed_confirmation=bundle.get("sealed_confirmation"),
            runner_capabilities=caps,
        )
    if verb == "preview-diff":
        base_rev = args.get("base_revision") or ledger.active_revision()
        base = ledger.get_revision(base_rev)
        cand_raw = _read_json(args["candidate"])
        cand = WorkflowDefinition.from_document(cand_raw, verify_revision="revision" in cand_raw)
        ev_raw = json.loads(args["events_file"].read_bytes().decode("utf-8"))
        events_seq = [_parse_event(item) for item in ev_raw]
        policy = _parse_policy(_read_json(args["policy_file"]))
        return preview_revision_pair(base, cand, events_seq, policy, ledger=ledger).to_dict()
    if verb == "adopt":
        cand_raw = _read_json(args["candidate"])
        cand = WorkflowDefinition.from_document(cand_raw, verify_revision="revision" in cand_raw)
        return adopt_previewed_revision(
            ledger, cand, expected_active_revision=args["expected_active"], reason=args["reason"]
        )
    if verb == "revert":
        return revert_to_revision(
            ledger, args["target"], expected_active_revision=args["expected_active"], reason=args["reason"]
        )
    policy = None if args.get("policy_file") is None else _parse_policy(_read_json(args["policy_file"]))
    event = _parse_event(_read_json(args["event_file"]))
    return explain_run_record(
        ledger, args["run_id"], event, policy=policy, question=args["question"],
        now_seconds=args.get("now_seconds"),
    ).to_dict()


_LEDGER_VERBS = frozenset({
    "save-workflow", "pause", "resume", "admit", "runs",
    "promotion-init", "promotion-run", "preview-diff", "adopt", "revert", "why",
})
_WORKSPACE_VERBS = frozenset({"list", "enable", "disable", "apply"})


def workspace_workflows_dir(workspace: Path) -> Path:
    """Canonical workspace root holding persisted auto-applied review workflow ledgers."""
    return Path(workspace) / WORKSPACE_WORKFLOWS_DIR


def _validate_workflow_id(workflow_id: object, *, stage: str) -> str:
    if (
        type(workflow_id) is not str
        or _WORKFLOW_ID_RE.fullmatch(workflow_id) is None
        or len(workflow_id) > _WORKFLOW_ID_MAX_CHARS
    ):
        raise ReviewWorkflowRefused(
            "invalid_workflow_id",
            stage,
            f"Workflow id {workflow_id!r} must be a lowercase slug within {_WORKFLOW_ID_MAX_CHARS} chars",
        )
    return workflow_id


def _ensure_real_dir(path: Path, *, create: bool, stage: str) -> Path | None:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        if not create:
            return None
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = os.lstat(path)
    except OSError as exc:
        raise ReviewWorkflowRefused("workflow_dir_unreadable", stage, f"Cannot inspect {path}: {exc}") from exc
    if stat.S_ISLNK(info.st_mode):
        raise ReviewWorkflowRefused("workflow_symlink_refused", stage, f"Workflow path must not be a symlink: {path}")
    if not stat.S_ISDIR(info.st_mode):
        raise ReviewWorkflowRefused("workflow_dir_invalid", stage, f"Workflow path must be a directory: {path}")
    return path


def _workflows_root(workspace: Path, *, create: bool, stage: str) -> Path | None:
    parent = Path(workspace) / ".synth-code"
    if _ensure_real_dir(parent, create=create, stage=stage) is None:
        return None
    return _ensure_real_dir(parent / "review-workflows", create=create, stage=stage)


def save_workspace_workflow(
    workspace: Path,
    definition_or_review: Any,
    *,
    workspace_id: str | None = None,
    enabled: bool = True,
) -> dict[str, Any]:
    """Persist a v1 review document or v2 workflow definition under the workspace for subsequent runs."""
    from .workflow_runtime import WORKFLOW_FORMAT, TriggerState, WorkflowDefinition, WorkflowLedger, WorkflowRuntime

    if isinstance(definition_or_review, WorkflowDefinition):
        definition = definition_or_review
    elif isinstance(definition_or_review, Mapping):
        fmt = definition_or_review.get("format")
        if fmt == FORMAT:
            body = dict(definition_or_review)
            revision = body.pop("revision", None)
            if revision is not None and digest(body) != revision:
                raise ReviewWorkflowRefused("workflow_revision_mismatch", "save", "Review workflow digest mismatch")
            origin_ws = body.get("origin", {}).get("workspace_id") if isinstance(body.get("origin"), Mapping) else None
            resolved_ws = workspace_id or (origin_ws if isinstance(origin_ws, str) and origin_ws.strip() else "default")
            definition = build_workflow_from_review(body, workspace_id=resolved_ws)
        elif fmt == WORKFLOW_FORMAT:
            definition = WorkflowDefinition.from_document(definition_or_review, verify_revision="revision" in definition_or_review)
        else:
            raise ReviewWorkflowRefused("unsupported_workflow_format", "save", f"Unsupported workflow format: {fmt!r}")
    else:
        raise ReviewWorkflowRefused("unsupported_workflow_format", "save", "Workflow definition must be a mapping or WorkflowDefinition")

    workflow_id = _validate_workflow_id(definition.workflow_id, stage="save")
    root = _workflows_root(workspace, create=True, stage="save")
    assert root is not None
    ledger_dir = _ensure_real_dir(root / workflow_id, create=True, stage="save")
    assert ledger_dir is not None
    ledger = WorkflowLedger(ledger_dir)
    runtime = WorkflowRuntime(ledger)
    saved = ledger.save_revision(definition, activate=True)
    current_state = ledger.trigger_state()
    if not enabled and current_state is TriggerState.ACTIVE:
        runtime.pause(reason="owner_disabled")
    elif enabled and current_state is TriggerState.PAUSED:
        runtime.resume(reason="owner_enabled")
    final_state = ledger.trigger_state()
    return {
        "workflow_id": workflow_id,
        "ledger": str(ledger_dir),
        "revision": saved["revision"],
        "enabled": final_state is TriggerState.ACTIVE,
        "trigger_state": final_state.value,
    }


def workspace_ledger(workspace: Path, workflow_id: str, *, stage: str):
    """The ledger of one saved workflow. A link anywhere on the way is refused."""
    from .workflow_runtime import WorkflowLedger

    checked_id = _validate_workflow_id(workflow_id, stage=stage)
    root = _workflows_root(workspace, create=False, stage=stage)
    ledger_dir = None if root is None else _ensure_real_dir(root / checked_id, create=False, stage=stage)
    if ledger_dir is None:
        raise ReviewWorkflowRefused("workflow_not_found", stage, f"Saved workflow {checked_id!r} was not found")
    return WorkflowLedger(ledger_dir)


def set_workspace_workflow_enabled(
    workspace: Path,
    workflow_id: str,
    *,
    enabled: bool,
    reason: str | None = None,
) -> dict[str, Any]:
    """Enable or pause (disable/undo auto-apply for) a persisted workspace workflow without erasing history."""
    from .workflow_runtime import TriggerState, WorkflowRuntime

    ledger = workspace_ledger(workspace, workflow_id, stage="toggle")
    runtime = WorkflowRuntime(ledger)
    if enabled:
        if ledger.trigger_state() is TriggerState.PAUSED:
            runtime.resume(reason=reason or "owner_enabled")
    elif ledger.trigger_state() is TriggerState.ACTIVE:
        runtime.pause(reason=reason or "owner_disabled")
    final_state = ledger.trigger_state()
    return {
        "workflow_id": workflow_id,
        "revision": ledger.active_revision(),
        "enabled": final_state is TriggerState.ACTIVE,
        "trigger_state": final_state.value,
    }


def load_workspace_workflows(workspace: Path, *, include_disabled: bool = False) -> tuple[SavedWorkspaceWorkflow, ...]:
    """Discover saved workspace review workflows in deterministic sorted `workflow_id` order."""
    from .workflow_runtime import TriggerState, WorkflowLedger

    root = _workflows_root(workspace, create=False, stage="load")
    if root is None:
        return ()
    entries: list[SavedWorkspaceWorkflow] = []
    for child in sorted(root.iterdir(), key=lambda item: item.name):
        checked_id = _validate_workflow_id(child.name, stage="load")
        ledger_dir = _ensure_real_dir(child, create=False, stage="load")
        assert ledger_dir is not None
        ledger = WorkflowLedger(ledger_dir)
        revision = ledger.active_revision()
        definition = ledger.get_revision(revision)
        enabled = ledger.trigger_state() is TriggerState.ACTIVE
        if enabled or include_disabled:
            entries.append(
                SavedWorkspaceWorkflow(
                    workflow_id=checked_id,
                    ledger_path=ledger_dir,
                    revision=revision,
                    enabled=enabled,
                    definition=definition,
                )
            )
    return tuple(entries)


def default_workspace_policy(
    workspace_id: str,
    definition: Any,
    *,
    allowed_sources: Sequence[str] = (),
    approved_probe_digests: Sequence[str] = (),
):
    """Build the minimal scoped `WorkspacePolicy` matching a saved workflow's declared grants and caps."""
    from .workflow_runtime import WorkspacePolicy

    granted: dict[str, set[str]] = {}
    for grant in definition.role_grants:
        granted.setdefault(grant.role, set()).update(grant.capabilities)
    return WorkspacePolicy(
        workspace_id=workspace_id,
        granted_roles={role: frozenset(caps) for role, caps in sorted(granted.items())},
        max_runs_per_workflow=definition.stopping_conditions.max_runs_per_workspace,
        max_effects_per_run=definition.stopping_conditions.max_effects_per_run,
        allowed_sources=frozenset(allowed_sources),
        approved_probe_digests=frozenset(approved_probe_digests),
    )


def apply_workspace_workflows(
    workspace: Path,
    events: Sequence[Any],
    *,
    workspace_id: str | None = None,
    policy: Any | None = None,
    allowed_sources: Sequence[str] = (),
    approved_probe_digests: Sequence[str] = (),
) -> tuple[dict[str, Any], ...]:
    """Automatically load enabled workspace workflows and evaluate `events` in deterministic order."""
    from .workflow_runtime import CommittedEvent, WorkflowLedger, WorkflowRuntime

    workflows = load_workspace_workflows(workspace, include_disabled=False)
    if not workflows or not events:
        return ()
    committed_events = []
    for item in events:
        if isinstance(item, CommittedEvent):
            committed_events.append(item)
        elif isinstance(item, Mapping):
            committed_events.append(_parse_event(dict(item)))
        else:
            raise ReviewWorkflowRefused("invalid_event", "apply", "Event must be a CommittedEvent or mapping")
    results: list[dict[str, Any]] = []
    for entry in workflows:
        runtime = WorkflowRuntime(WorkflowLedger(entry.ledger_path))
        for event in committed_events:
            effective_ws = event.workspace_id if workspace_id is None else workspace_id
            effective_policy = (
                default_workspace_policy(
                    effective_ws,
                    entry.definition,
                    allowed_sources=allowed_sources,
                    approved_probe_digests=approved_probe_digests,
                )
                if policy is None
                else policy
            )
            decision = runtime.admit_event(event, effective_policy, revision=entry.revision)
            results.append(
                {
                    "workflow_id": entry.workflow_id,
                    "revision": entry.revision,
                    "run_id": event.run_id,
                    "seq": event.seq,
                    "decision": decision.to_dict(),
                }
            )
    return tuple(results)


def _run_workspace_verb(verb: str, args: Mapping[str, Any]) -> dict[str, Any]:
    workspace = Path(args["workspace_dir"]) if args.get("workspace_dir") is not None else Path.cwd()
    if verb == "list":
        rows = load_workspace_workflows(workspace, include_disabled=bool(args.get("include_disabled")))
        return {"workspace": str(workspace), "workflows": [row.to_summary() for row in rows]}
    if verb in ("enable", "disable"):
        return set_workspace_workflow_enabled(
            workspace,
            args["workflow_id"],
            enabled=verb == "enable",
            reason=args.get("reason"),
        )
    raw_events = json.loads(Path(args["events_file"]).read_bytes().decode("utf-8"))
    if not isinstance(raw_events, list):
        raise ReviewWorkflowRefused("invalid_event", "apply", "Events file must contain a JSON array")
    policy = None if args.get("policy_file") is None else _parse_policy(_read_json(args["policy_file"]))
    outcomes = apply_workspace_workflows(
        workspace,
        raw_events,
        workspace_id=args.get("workspace_id"),
        policy=policy,
    )
    return {"workspace": str(workspace), "results": list(outcomes)}


def run(client, args, *, workspace: Path | None = None):
    verb = args["verb"]
    if verb in {
        "promotion-arm", "promotion-status", "promotion-evaluate", "promotion-deliver", "promotion-local",
        "promotion-decision", "promotion-present", "promotion-correct",
    }:
        if workspace is None:
            raise ReviewWorkflowRefused("workflow_workspace_required", verb, "An attached workspace is required.")
        from .promotion_admission import (
            arm_next_candidate,
            deliver_candidate,
            promotion_guard,
            promotion_status,
            routing_key,
        )
        from .promotion_local import (
            LocalPromotionRefused,
            _require_workspace,
            correct_local_review,
            present_local_review,
            record_local_review_decision,
            run_local_promotion,
        )
        from .promotion_review import OwnerDecisionKind
        from .workflow_runtime import WorkflowLedger

        ledger = WorkflowLedger(args["ledger"])
        try:
            if verb == "promotion-present":
                return present_local_review(client, workspace, ledger, args["workflow_run_id"])
            if verb == "promotion-correct":
                return correct_local_review(
                    client, workspace, ledger, workflow_run_id=args["workflow_run_id"],
                    seed_ids=args["seed"], reason=args["reason"],
                )
            if verb == "promotion-decision":
                return record_local_review_decision(
                    client, workspace, ledger, workflow_run_id=args["workflow_run_id"],
                    kind=OwnerDecisionKind(args["kind"]), rationale=args["rationale"],
                )
            _require_workspace(client, workspace)
            if verb == "promotion-status":
                return promotion_status(client, ledger)
            with promotion_guard(ledger):
                if verb == "promotion-deliver":
                    return deliver_candidate(client, ledger)
                policy = None
                if verb != "promotion-evaluate":
                    policy = _parse_policy(_read_json(args["policy_file"]))
                if verb == "promotion-arm":
                    return arm_next_candidate(
                        client, workspace, ledger, policy, cause=args["cause"],
                        replace_seq=args["replace_arm_seq"], replace_sha256=args["replace_arm_sha256"],
                    )
                automatic = verb == "promotion-evaluate"
                completion = run_local_promotion(
                    client, workspace, ledger, policy,
                    task=args["task"], candidate=args["candidate"], scenario=args["scenario"],
                    scenario_sha256=args["scenario_sha256"], cause=args["cause"],
                    route=routing_key(ledger) if automatic else None,
                )
                if automatic:
                    return completion | deliver_candidate(client, ledger)
                return completion
        except LocalPromotionRefused as error:
            raise ReviewWorkflowRefused(error.code, verb, str(error)) from error
    if verb in _LEDGER_VERBS:
        if verb in {"save-workflow", "pause", "resume", "admit", "promotion-init", "promotion-run", "adopt", "revert"}:
            from .promotion_admission import promotion_guard
            from .workflow_runtime import WorkflowLedger

            with promotion_guard(WorkflowLedger(args["ledger"])):
                return _run_ledger_verb(verb, args)
        return _run_ledger_verb(verb, args)
    if verb in _WORKSPACE_VERBS:
        return _run_workspace_verb(verb, args)
    path = args["file"]
    if verb in ("bind", "unbind"):
        if workspace is None:
            raise ReviewWorkflowRefused("workflow_workspace_required", verb, "An attached workspace is required.")
        doc, revision = load(path)
        return client.send(
            "workflow.bind", workspace=str(workspace), machine=doc["machine"], revision=revision,
            active=verb == "bind",
        )
    if verb in ("preview", "replay", "explain"):
        doc, revision = load(path)
        if verb == "explain":
            result = _explain(client, doc, revision, args["event"])
        elif verb == "replay":
            receipt = client.send("workflow.replay", machine=doc["machine"], revision=revision, event=args["event"])
            result = client.event(receipt["seq"])["payload"] | receipt
        else:
            edited = _apply_edits(doc, args)
            if edited:
                doc["parent"] = revision
                revision = digest(doc)
            result = client.send("workflow.preview_trigger", machine=doc["machine"], event=args["event"])
            if edited:
                result |= {"revision_state": "proposed", "parent": doc["parent"]}
        return {"run": client.run, "revision": revision, "origin": doc["origin"], **result}
    if verb == "save":
        doc = capture(client, args)
    else:
        doc, parent = load(args["parent"])
        doc["parent"] = parent
    _apply_edits(doc, args)
    if doc["origin"]["run"] != client.run:
        raise ValueError("Revise the workflow in its originating run")
    client.send("workflow.preview_trigger", machine=doc["machine"], event=doc["origin"]["event"])
    receipt = store(path, doc)
    origin = doc["origin"]
    spec = doc["machine"]["transitions"][0]["action"]["mount"]["comparison"]
    receipt["launch_evidence"] = {k: origin[k] for k in ("run", "source", "event", "episode")}
    receipt["launch_evidence"].update(rows=spec["rows"], identity=spec["episode"])
    return receipt
