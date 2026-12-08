"""Read-only adoption of an existing Modal App into a research run (SYN-6271)."""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import asdict, dataclass

from .limits import LIMITS
from .research_jobs import IDENTIFIER, Job, Runner, lock

__all__ = ["attach", "logs", "status"]

APP_ID = re.compile(r"ap-[a-zA-Z0-9]{22}")
TIMEOUT_SECONDS = LIMITS.research_job_modal_timeout_seconds


@dataclass(frozen=True, slots=True)
class Binding:
    schema: str
    app_id: str
    profile: str
    environment: str

    def __post_init__(self):
        if self.schema != "synth-code.research-job.modal.v1":
            raise ValueError("Invalid Modal binding schema")
        if not APP_ID.fullmatch(self.app_id):
            raise ValueError("Modal requires the exact App ID")
        if not IDENTIFIER.fullmatch(self.profile) or not IDENTIFIER.fullmatch(
            self.environment
        ):
            raise ValueError("Modal requires an explicit profile and environment")

    def scoped_environment(self, base) -> dict[str, str]:
        environment = dict(base) | {"MODAL_PROFILE": self.profile}
        for credential_override in (
            "MODAL_TOKEN_ID",
            "MODAL_TOKEN_SECRET",
            "MODAL_SERVER_URL",
        ):
            environment.pop(credential_override, None)
        return environment

    def log_args(self, tail: int | None) -> tuple[str, ...]:
        if tail is None:
            return ("logs", self.app_id, "--follow", "--timestamps")
        if type(tail) is not int or not 1 <= tail <= 1000:
            raise ValueError("Modal log limit must be between 1 and 1000 entries")
        return ("logs", self.app_id, "--tail", str(tail), "--timestamps")

    def command(self, *args: str) -> dict:
        return {
            "args": ["modal", "app", *args, "--env", self.environment],
            "env": self.scoped_environment(os.environ),
            "timeout": TIMEOUT_SECONDS,
            "stdin": subprocess.DEVNULL,
        }


def attach(job: Job, *, app_id: str, profile: str, environment: str) -> dict:
    binding = Binding("synth-code.research-job.modal.v1", app_id, profile, environment)
    job.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with lock(job.directory / "request.lock"):
        request = job.read_request(required=False)
        if request is not None and request.runner != Runner.MODAL_LOGS:
            raise ValueError("Research job operation already belongs to a local runner")
        previous = job.read("modal")
        if previous is not None and previous != asdict(binding):
            raise ValueError(
                "Research job operation already belongs to a different Modal app"
            )
        if previous is None:
            job.write("modal", asdict(binding))
    return status(job)


def status(job: Job) -> dict:
    binding = attached_binding(job)
    try:
        readback = subprocess.run(
            **binding.command("list", "--json"), check=True, capture_output=True
        )
    except subprocess.TimeoutExpired as error:
        raise TimeoutError(
            f"Modal App {binding.app_id} observation timed out"
        ) from error
    except subprocess.CalledProcessError as error:
        raise RuntimeError(
            f"Modal App {binding.app_id} observation failed (CLI exit {error.returncode})"
        ) from error
    rows = json.loads(readback.stdout)
    matches = [row for row in rows if row["app_id"] == binding.app_id]
    if len(matches) > 1:
        raise ValueError("Modal list returned duplicate App IDs")
    backend = {
        "app_id": binding.app_id,
        "profile": binding.profile,
        "environment": binding.environment,
    }
    if not matches:
        return {
            "job": job.identity,
            "runner": "modal",
            "backend": backend,
            "state": "not_listed",
            "stopped_at": None,
            "exit_code": None,
        }
    match = matches[0]
    return {
        "job": job.identity,
        "runner": "modal",
        "backend": backend,
        "state": match["state"],
        "stopped_at": match["stopped_at"],
        "exit_code": None,
    }


def logs(job: Job, *, tail: int):
    binding = attached_binding(job)
    try:
        subprocess.run(**binding.command(*binding.log_args(tail)), check=True)
    except subprocess.TimeoutExpired as error:
        raise TimeoutError(
            f"Modal App {binding.app_id} log observation timed out"
        ) from error
    except subprocess.CalledProcessError as error:
        raise RuntimeError(
            f"Modal App {binding.app_id} log observation failed (CLI exit {error.returncode})"
        ) from error


def attached_binding(job: Job) -> Binding:
    value = job.read("modal")
    if value is None:
        raise ValueError("No Modal app attached to this research job operation")
    return Binding(**value)
