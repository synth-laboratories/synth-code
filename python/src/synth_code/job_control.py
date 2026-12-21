"""Job tray controls whose refusals name the action, the job and the reason in words."""

from __future__ import annotations

from .job_tray import stop_owned_job
from .labels import code_label, refused_control_line

STOP_ACTION = "Stop"


class JobControlRefused(ValueError):
    """A refused tray control; its text is the one line the terminal shows."""

    def __init__(self, action: str, job: str, reason: str):
        self.action, self.job, self.reason = action, job, reason
        super().__init__(refused_control_line(action, job, reason))


# The local `terminal.command` record of a refusal carries this key; the Core
# transcript shows its summary as one lasting line.
REFUSAL_KEY = "control_refused"


def refusal_record(refusal: JobControlRefused, sequence: int) -> dict:
    """A local transcript record of REFUSAL placed after journal event SEQUENCE."""
    return {
        "seq": sequence, "kind": "terminal.command",
        "payload": {
            "summary": str(refusal),
            REFUSAL_KEY: {"action": refusal.action, "job": refusal.job, "reason": refusal.reason},
        },
    }


def _reason(error: ValueError) -> str:
    text = str(error).strip()
    if not text:
        return code_label("")
    # A bare code (`job_stop_read_only`) becomes words; a sentence stays as written.
    return code_label(text) if " " not in text else text.rstrip(".")


def stop_job(client, row) -> str:
    """Stop ROW; a refusal raises `JobControlRefused` naming the job by its title."""
    try:
        return stop_owned_job(client, row)
    except ValueError as error:
        raise JobControlRefused(STOP_ACTION, row.title, _reason(error)) from error
