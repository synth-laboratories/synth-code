"""``synth-econ reproduce run``: show a fresh trial, start it once it is approved, stop it, compare its number."""

from __future__ import annotations

import argparse
import shlex
from collections.abc import Mapping
from pathlib import Path

from .backend.synth_econ_reproduce import LaunchPreflightDiff, PinnedPublicWorkspace, preflight_fresh_discovery
from .backend.synth_econ_trial import (
    Incomparable,
    Launcher,
    Measure,
    TrialOutcome,
    TrialPlan,
    TrialRecord,
    TrialRefusal,
    TrialRefused,
    TrialState,
    find,
    plan_trial,
    start,
    stop,
)
from .trial_program import local_program

__all__ = ["add_preflight_arguments", "add_run_parser", "preflight_of", "run_trial", "trial_outcome"]

# Payload, exit code and text.
Outcome = tuple[dict[str, object], int, str]

_OUTCOME = {
    TrialOutcome.REPRODUCED: ("Reproduced", 0),
    TrialOutcome.NOT_REPRODUCED: ("Not reproduced", 2),
    TrialOutcome.NOT_COMPARABLE: ("Not comparable", 3),
}
_REASON = {
    Incomparable.NO_PUBLISHED_NUMBER: "the package publishes no number for a trial",
    Incomparable.NO_NEW_NUMBER: "the program gave no number",
    Incomparable.OTHER_MEASURE: "the program measured something else",
    Incomparable.FAILED: "the program failed",
    Incomparable.STOPPED: "the trial was stopped",
    Incomparable.TIME_LIMIT: "the time limit ended the trial",
}
_LABEL_CELLS = 14


def add_preflight_arguments(command: argparse.ArgumentParser, *, required: bool) -> None:
    command.add_argument("--workspace", type=Path, required=True)
    command.add_argument("--available-model", dest="available_models", action="extend", nargs="+", required=required)
    command.add_argument("--max-cost-usd", type=float)
    command.add_argument("--granted-permission", dest="granted_permissions", action="extend", nargs="+")
    command.add_argument("--allow-network", action="store_true")
    command.add_argument("--json", action="store_true")


def add_run_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    run = sub.add_parser("run", help="Start a fresh trial, after you approve what it runs and costs")
    add_preflight_arguments(run, required=False)
    run.add_argument("--program", type=Path, help="The program that runs the trial")
    run.add_argument("--trial", type=int, default=1, help="The number of the trial (default: 1)")
    run.add_argument("--minutes", type=int, default=30, help="The longest it may run (default: 30)")
    run.add_argument("--variable", dest="variables", action="append", default=[], metavar="NAME",
                     help="A variable of this shell that the program gets")
    run.add_argument("--approve", metavar="DIGEST", help="The digest of the trial you were shown")
    run.add_argument("--by", metavar="NAME", help="Who approves")
    run.add_argument("--stop", action="store_true", help="Stop the running trial")


def preflight_of(args: argparse.Namespace, workspace: PinnedPublicWorkspace) -> LaunchPreflightDiff:
    recipe = workspace.recipe
    return preflight_fresh_discovery(
        workspace,
        available_models=args.available_models or (),
        granted_permissions=recipe.required_permissions
        if args.granted_permissions is None
        else args.granted_permissions,
        max_cost_usd=max(recipe.estimated_cost_usd, 0.0) if args.max_cost_usd is None else args.max_cost_usd,
        allow_network=args.allow_network,
    )


def _rows(rows: Mapping[str, str]) -> list[str]:
    return [f"  {label.ljust(_LABEL_CELLS)}{value}" for label, value in rows.items() if value]


def _plan_text(plan: TrialPlan) -> list[str]:
    preflight, facts = plan.preflight, plan.launcher
    names = facts.get("variables")
    given = f" · gets {', '.join(names)}" if isinstance(names, list) and names else ""
    return [f"Trial {plan.number} of {plan.problem} {plan.version}", *_rows({
        "Runs": f"{facts['program']}{given}",
        "Where": str(facts["place"]),
        "Model": preflight.declared_model + ("" if preflight.model_available else " · not available"),
        "Longest": f"{facts['minutes']} min",
        "Highest cost": f"${preflight.max_cost_usd:.2f} · expected ${preflight.estimated_cost_usd:.2f}",
        "Reads": ", ".join(("question.json", *(f"inputs/{name}" for name in preflight.authorized_inputs)))
        + " · not the opened package or your sign-ins",
        "Writes": plan.writes,
        "Network": "on" if facts["network"] else "off",
        "Published": _number(plan.published),
        "Blocked": "; ".join(preflight.blocking_reasons),
    })]


def _number(measure: Measure | None) -> str:
    if measure is None:
        return "no number"
    spread = f" ± {measure.tolerance:g}" if measure.tolerance else ""
    return f"{measure.name} {measure.value:g}{spread}"


def trial_outcome(record: TrialRecord, *, limit: float | None = None) -> Outcome:
    """One trial as it stands, with the published and the new number under each other."""
    payload: dict[str, object] = {"ok": record.state is not TrialState.INTERRUPTED, **record.to_dict()}
    head = f"Trial {record.number}"
    since = f"approved by {record.approved_by} · started {record.started_at}"
    if record.state is TrialState.RUNNING:
        return payload, 0, f"{head} is running · {since}"
    result = record.result
    if result is None:
        return payload, 3, f"{head} was cut off before it had a result · {since}"
    words, code = _OUTCOME[result.outcome]
    why = f": {_REASON[result.reason]}" if result.reason is not None else ""
    cost = "not reported" if result.cost_usd is None else f"${result.cost_usd:.2f}"
    if limit is not None and result.cost_usd is not None and result.cost_usd > limit:
        cost += f" · over the ${limit:.2f} you approved"
    return payload | {"ok": code == 0}, code, "\n".join([f"{head} · {words}{why}", *_rows({
        "Published": _number(result.published), "New": _number(result.new), "Cost": cost,
        "Time": f"{result.seconds:.0f} s", "Detail": result.detail, "Approved": since,
    })])


def _limit(record: TrialRecord) -> float | None:
    preflight = record.plan.get("preflight")
    highest = preflight.get("max_cost_usd") if isinstance(preflight, Mapping) else None
    return float(highest) if isinstance(highest, (int, float)) else None


def _again(args: argparse.Namespace, plan: TrialPlan) -> str:
    """The command that starts exactly this plan."""
    words = ["synth-econ", "reproduce", "run", "--workspace", str(args.workspace), "--program", str(args.program),
             "--trial", str(plan.number), "--minutes", str(args.minutes)]
    words += ["--available-model", *plan.preflight.available_models]
    words += ["--max-cost-usd", repr(plan.preflight.max_cost_usd)]
    if args.granted_permissions:
        words += ["--granted-permission", *args.granted_permissions]
    if args.allow_network:
        words.append("--allow-network")
    for name in args.variables:
        words += ["--variable", name]
    return shlex.join([*words, "--approve", plan.approval, "--by"]) + " YOUR_NAME"


def run_trial(
    args: argparse.Namespace, workspace: PinnedPublicWorkspace, launcher: Launcher | None = None
) -> Outcome:
    if args.stop:
        return stop(workspace, args.trial).to_dict() | {"ok": True, "stopping": True}, 0, f"Stopping trial {args.trial}"
    if (seen := find(workspace, args.trial)) is not None:
        return trial_outcome(seen, limit=_limit(seen))
    preflight = preflight_of(args, workspace)
    if launcher is None:
        if args.program is None:
            raise TrialRefused(TrialRefusal.NOT_STARTED, "Name the program that runs the trial: --program PATH")
        launcher = local_program(
            args.program, minutes=args.minutes, network=args.allow_network, names=tuple(args.variables),
            hidden=(workspace.package_dir, workspace.root / "trials"),
        )
    plan = plan_trial(workspace, args.trial, preflight, launcher)
    shown = _plan_text(plan)
    payload: dict[str, object] = {"ok": False, **plan.shown(), "approval": plan.approval}
    if not preflight.can_launch:
        return payload | {"status": TrialRefusal.PREFLIGHT_BLOCKED.value}, 2, "\n".join([*shown, "", "Not started"])
    if args.approve is None:
        waiting = [*shown, "", "Not started · approve and start:", f"  {_again(args, plan)}"]
        return payload | {"ok": True, "status": TrialRefusal.APPROVAL_REQUIRED.value}, 0, "\n".join(waiting)
    if not args.by:
        raise TrialRefused(TrialRefusal.APPROVAL_REQUIRED, "Name who approves: --by NAME")
    ended = start(workspace, plan, launcher, approval=args.approve, approved_by=args.by)
    payload, code, text = trial_outcome(ended, limit=preflight.max_cost_usd)
    return payload, code, "\n".join([*shown, "", text])
