"""Run one approved Temper swarm with Hillclimb's stop and pause events wired to the owner.

``hillclimb run`` 0.3.0 passes neither event, so nothing outside could stop a running swarm.
This makes the same calls as that command's autoresearch branch and adds the two events.
"""

from __future__ import annotations

import argparse
import json
import sys
from enum import Enum
from pathlib import Path
from uuid import UUID

__all__ = ["main"]

_REFUSED = 2


def _arguments(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("run",))
    parser.add_argument("config", type=Path)
    parser.add_argument("--experimental", action="store_true", required=True)
    parser.add_argument("--project", type=UUID, required=True)
    parser.add_argument("--algorithm", required=True)
    parser.add_argument("--headless", action="store_true", required=True)
    parser.add_argument("--cost-usd-max", required=True)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--run-id", type=UUID, required=True)
    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    # Hillclimb and the flat companion module resolve only in the sealed worker environment.
    from hillclimb.autoresearch.plan_runner import run_plan_autoresearch
    from hillclimb.cli.v2_commands import apply_cli_v2_overrides
    from hillclimb.client import HillclimbError
    from hillclimb.logs import PreflightCode, exit_code_for_status
    from hillclimb.operator_glyph import OperatorError
    from hillclimb.request import load_run_request, plan_run
    from synth_hillclimb_temper_control import OwnerControls

    arguments = _arguments(argv)
    try:
        plan = plan_run(
            apply_cli_v2_overrides(load_run_request(arguments.config), arguments),
            base_dir=arguments.config.resolve().parent,
            interactive_tty=False,
        )
        with OwnerControls(arguments.directory, str(arguments.run_id)) as controls:
            receipt, _ = run_plan_autoresearch(
                plan,
                output_dir=arguments.directory,
                run_id=str(arguments.run_id),
                project_id=arguments.project,
                stop_event=controls.stop,
                pause_event=controls.pause,
            )
    except (HillclimbError, OperatorError, ValueError) as error:
        code = getattr(error, "code", PreflightCode.INVALID_REQUEST)
        refusal = {
            "code": code.value if isinstance(code, Enum) else code,
            "message": str(error),
            "next_action": getattr(error, "next_action", None),
        }
        print(json.dumps({"error": refusal}), file=sys.stderr)
        return _REFUSED
    print(json.dumps(receipt.to_dict(), sort_keys=True))
    return exit_code_for_status({"status": receipt.status})


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
