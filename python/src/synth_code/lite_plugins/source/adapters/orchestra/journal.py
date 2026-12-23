"""Read-only access to retained local controller journals for Rhodes Lite."""

from __future__ import annotations

import json
import subprocess

import controller
from core import Workspace, check

__all__ = ["OPERATIONS", "verify"]

OPERATIONS = {
    "orchestra_inspect": "Verify a retained local controller journal",
    "orchestra_replay": "Replay a retained local controller journal",
}
TIMEOUT_SECONDS = 15
REPORT_BYTES_MAX = 64 * 1024


def verify(workspace: Workspace, operation: str, arguments: dict) -> dict:
    check(operation in OPERATIONS, "unknown_operation")
    check(
        "journal" in arguments and set(arguments) <= {"journal", "descriptor"},
        "invalid_arguments",
    )
    journal = workspace.source(arguments["journal"])
    check(journal.is_file(), "orchestra_journal_missing")
    command = [controller.executable(), operation.removeprefix("orchestra_"), str(journal)]
    if "descriptor" in arguments:
        descriptor = workspace.source(arguments["descriptor"])
        check(descriptor.is_file(), "orchestra_descriptor_missing")
        command.append(str(descriptor))
    try:
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise ValueError("orchestra_verification_timeout") from error
    except OSError as error:
        raise ValueError("orchestra_cli_unavailable") from error
    check(result.returncode == 0, "orchestra_verification_refused")
    check(len(result.stdout) <= REPORT_BYTES_MAX, "invalid_orchestra_report")
    try:
        report = json.loads(result.stdout)
    except (UnicodeError, ValueError) as error:
        raise ValueError("invalid_orchestra_report") from error
    check(isinstance(report, dict), "invalid_orchestra_report")
    if operation == "orchestra_replay" and "descriptor" not in arguments:
        check(
            report.get("parity") is True
            and type(report.get("external_calls")) is int
            and report["external_calls"] == 0,
            "invalid_orchestra_report",
        )
    else:
        check(report.get("schema") == "orchestra.inspection.v1", "invalid_orchestra_report")
    return report
