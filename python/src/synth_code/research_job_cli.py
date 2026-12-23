"""CLI bindings for research jobs (SYN-6271)."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from .research_jobs import Job, ResearchJobUnknown, Runner, encode

__all__ = ["ResearchJobUnknown", "parse_jobs", "run_jobs"]


def parse_jobs(parser: argparse.ArgumentParser, *, omit: frozenset[str] = frozenset()):
    """Register `job` actions; `omit` names actions this edition does not ship."""
    commands = parser.add_subparsers(dest="job_command", required=True)
    local = commands.add_parser("launch", help="Launch a local process")
    local.add_argument("operation")
    local.add_argument("--timeout-seconds", type=int, required=True)
    local.add_argument("argv", nargs="+", help="Executable and arguments after --")
    harbor = commands.add_parser(
        "harbor", help="Launch a single local Docker Harbor task"
    )
    harbor.add_argument("operation")
    harbor.add_argument("--timeout-seconds", type=int, required=True)
    harbor.add_argument("--task", required=True)
    harbor.add_argument("--agent", required=True)
    for launch in (local, harbor):
        launch.add_argument("--turn")
        launch.add_argument("--tool-id")
    modal = commands.add_parser("modal-attach", help="Attach to an existing Modal App")
    modal.add_argument("operation")
    modal.add_argument("--app-id", required=True)
    modal.add_argument("--profile", required=True)
    modal.add_argument("--environment", required=True)
    logs = commands.add_parser(
        "modal-logs", help="Read bounded logs from an attached Modal App"
    )
    logs.add_argument("operation")
    logs.add_argument("--tail", type=int, default=100)
    for name in ("status", "stop", "observe", "follow", "record", "snapshot"):
        command = commands.add_parser(name)
        command.add_argument("operation")
        if name in ("observe", "follow"):
            command.add_argument("--after", type=int, default=0)
        if name == "follow":
            command.add_argument("--wait-seconds", type=int, default=60)
        if name in ("record", "snapshot"):
            command.add_argument("--cause", type=int, required=True)
    for name in omit:
        del commands.choices[name]


def run_jobs(client, workspace: Path, *, job_command: str, operation: str, **arguments):
    job = Job(client.state, client.run, workspace, operation)
    if job_command in {"launch", "harbor"}:
        from .research_job_feed import start

        turn, tool = arguments.get("turn"), arguments.get("tool_id")
        if (turn is None) != (tool is None):
            raise ValueError("Job pins require both --turn and --tool-id")
        _require_workspace(client, workspace)
        runner, argv = ((Runner.LOCAL, arguments["argv"]) if job_command == "launch"
                        else (Runner.HARBOR, [arguments["task"], arguments["agent"]]))
        owner_client = (
            client
            if runner == Runner.LOCAL
            and client.viewer is None
            and "job_launch_custody" in client.capabilities
            else None
        )
        result = job.launch(
            runner, tuple(argv), timeout_seconds=arguments["timeout_seconds"],
            owner_client=owner_client,
        )
        start(client, job, turn, tool)
        return result
    match job_command:
        case "modal-attach":
            from .research_job_modal import attach

            return attach(job, **arguments)
        case "modal-logs":
            from .research_job_modal import logs

            logs(job, **arguments)
            return None
        case "status":
            if job.read("modal") is not None:
                from .research_job_modal import status

                result = status(job)
                if job.read_request(required=False) is not None:
                    result["log_tail"] = job.status()
                return result
            return job.status()
        case "stop":
            request = job.read_request()
            if request.runner == Runner.LOCAL and job.status()["result"] is not None:
                # The job outlived this Stop. Nothing is stopped, so the refusal goes on the journal.
                from .research_job_launch_custody import record_stop_refused

                record_stop_refused(client, job, operation)
            return job.stop()
        case "observe":
            return job.observe(after=arguments["after"])
        case "follow":
            for page in job.follow(**arguments):
                print(json.dumps(page), flush=True)
            return None
        case "snapshot":
            _require_workspace(client, workspace)
            return _snapshot(client, job, arguments["cause"])
        case "record":
            _require_workspace(client, workspace)
            status = job.status()
            result = status["result"]
            if result is None:
                raise ValueError("Research job result is pending")
            # The local ledger retains logs and host paths. Only result identities enter the run.
            summary = {
                "job_id": status["job"],
                "request_sha256": status["request_sha256"],
                "runner": status["runner"],
                "backend_job_id": status["backend"]["job_id"],
                "state": result["state"],
                "exit_code": result["exit_code"],
                "settled_at_ns": result["settled_at_ns"],
                "cleanup": result["cleanup"],
                "output": result.get("output"),
            }
            artifact = result.get("harbor_result")
            if artifact is not None:
                summary["result_sha256"] = artifact["sha256"]
            return client.send(
                "record",
                id="research-job-" + status["job"][:40],
                kind="experiment.observation",
                cause=arguments["cause"],
                summary=json.dumps(summary, sort_keys=True, separators=(",", ":")),
            )
        case _:
            raise ValueError(f"Unknown research job command: {job_command}")


def _snapshot(client, job: Job, cause: int):
    status = job.status()
    state = status["state"]
    categories = {
        "dispatch_pending": "unknown",
        "in_doubt": "unknown",
        "running": "running",
        "stop_requested": "running",
        "succeeded": "completed",
        "failed": "blocked",
        "stopped": "cancelled",
        "timed_out": "blocked",
        "launch_failed": "blocked",
    }
    snapshot = {
        "schema": "synth-code.evidence.v1",
        "panel": status["job"],
        "status": categories[state],
        "label": f"{status['runner']} job {status['operation']}",
        "phase": state.replace("_", " "),
    }
    progress = status.get("progress", {})
    if progress.get("state") == "measured":
        snapshot.update(
            evals=progress["completed_trials"], total=progress["total_trials"]
        )
        if progress["errored_trials"] > 0:
            snapshot["phase"] += f" · {progress['errored_trials']} errored trials"
    result = status["result"]
    if state == "succeeded":
        snapshot["result"] = f"Runner exited {result['exit_code']}"
    body = encode(snapshot)
    identity = (
        "research-job-view-" + hashlib.sha256(encode([cause, snapshot])).hexdigest()
    )
    return client.send("record", id=identity, kind="experiment.observation",
                       cause=cause, summary=body.decode("utf-8"))


def _require_workspace(client, workspace: Path):
    target = client.send("describe")["target"]
    if Path(target).resolve() != workspace.resolve():
        raise ValueError("Research job workspace differs from the attached journal")
