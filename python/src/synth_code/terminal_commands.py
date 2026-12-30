"""Handle command results and run navigation for the interactive terminal."""

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

from . import slash
from .client import Rejected, bound_workspace
from .commands import OpenRun, RunOpening, RunRefusal, RunRefused, StatusRow, SwitchRun
from .fault_words import notice
from .session import configure_new_run, starter


def command_result(client, pending, command):
    """Return the overlay and status produced by a completed background command."""
    try:
        value = pending.result()
        name = command.split(maxsplit=1)[0] if command else ""
        if isinstance(value, dict):
            if name == "/composition":
                value = slash.composition_result(value)
            elif name == "/study" and "effect" not in value:
                value = slash.study_result(value)
        if isinstance(value, str):
            return value, ""
        if isinstance(value, StatusRow):
            return None, value.text
        if isinstance(value, dict) and value.get("effect") and value.get("digest"):
            from .operator import preview

            return preview(client, value["effect"]), f"Approval {value['effect']} {value['digest']}"
        return None, "" if isinstance(value, dict) else str(value)
    except Exception as error:  # noqa: BLE001 - a background provider failure must leave the composer usable.
        return None, notice(error)


def switch_run(opening: OpenRun, client, client_type) -> SwitchRun | RunRefused:
    """Open the run on the worker: a refusal is a typed result, never an exception (SYN-6451)."""
    names = slash.run_names(client)
    if opening.opening is RunOpening.RESUME and opening.run not in names:
        return RunRefused(RunRefusal.UNKNOWN_RUN, opening.run)
    if opening.opening is not RunOpening.RESUME and opening.run in names:
        return RunRefused(RunRefusal.RUN_EXISTS, opening.run)
    if opening.opening is RunOpening.FORK:
        from . import run_reach

        try:
            # First, so that no request of the new run goes out before its notebooks are known.
            run_reach.inherit(run_reach.state_folder(), bound_workspace(client), client.run, opening.run)
            client.send("fork", into=opening.run)
        except Rejected as error:
            if (error.refusal or {}).get("code") != "fork_history_empty":
                raise
            return RunRefused(RunRefusal.NOTHING_TO_FORK, opening.run)
    if opening.opening is RunOpening.NEW:
        from .side_agents_preference import apply_to_starter_profile, preference_state_dir_for

        with client_type(client.state, opening.run, client.version) as fresh:
            fresh.send("start")
            profile = apply_to_starter_profile(
                starter(), state_dir=preference_state_dir_for(client.state)
            )
            configure_new_run(fresh, profile)
    return SwitchRun(opening.run)


def execute(command, client, workspace, operation, operator, submit):
    """Render immediate command output or schedule the headless operator entry point."""
    if command.startswith("review "):
        return operator(client, workspace, command, operation), None, False
    starts_turn = command.partition(" ")[0] in ("ask", "edit", "create")
    return None, submit(operator, client, workspace, command, operation), starts_turn


# The beta campaign handoff reads its three pinned inputs from the launching shell; the CLI
# hands that mapping in explicitly so the terminal never reads the process environment.
TRIAL_INPUTS = ("SYNTH_CODE_INCUMBENT", "SYNTH_CODE_BASELINE", "SYNTH_CODE_PROFILE")
# Named absence: no launch inputs were handed in, so `/trial` refuses as not configured.
NO_TRIAL_INPUTS: Mapping[str, str] = MappingProxyType({})


@dataclass(frozen=True, slots=True)
class TrialInputs:
    incumbent: str
    baseline: str
    profile: str


class TrialNotConfigured(ValueError):
    """`/trial` needs its campaign inputs; names exactly which are missing (SYN-6454)."""

    code = "trial_not_configured"

    def __init__(self, missing: tuple[str, ...]):
        self.missing = missing
        super().__init__("/trial needs " + ", ".join(missing) + " set where Synth Code was launched")


def trial_inputs(environ: Mapping[str, str]) -> TrialInputs:
    missing = tuple(name for name in TRIAL_INPUTS if not environ.get(name))
    if missing:
        raise TrialNotConfigured(missing)
    return TrialInputs(*(environ[name] for name in TRIAL_INPUTS))
