"""Keep the approved sandbox alive for a foreground Hillclimb AR run."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Thread
from uuid import UUID

from synth_code_plugins._sdk.backend_environment import bundled_backend, verified_environment
from synth_code_plugins._sdk.backend_process import BackendRefused, DockerAccess, invoke_backend

from .limits import LIMITS
from .research_jobs import directory_descriptor, lock

__all__ = ["launch", "require_admission", "status", "worker_directory"]

_MAX_BYTES = LIMITS.hillclimb_manifest_bytes_max
_START_SECONDS = LIMITS.hillclimb_ar_worker_start_seconds
_SHUTDOWN_SECONDS = LIMITS.hillclimb_ar_worker_shutdown_seconds
_POLL_SECONDS = LIMITS.hillclimb_ar_worker_poll_seconds
_ACCEPTED = "hillclimb.ar-launch.v1"
_WORKER = "synth-code.hillclimb-ar-worker.v1"
_ADMISSION_KEYS = {
    "algorithm", "topology", "plan_digest_sha256", "run_id", "project_id",
    "cost_usd_max_micros", "wall_time_seconds_max", "evaluations_max",
    "image_tag", "image_digest",
}
_IMAGE_FIELDS = {"image_tag", "image_digest"}


def worker_directory(root: Path, scope: str, run_id: str) -> Path:
    if not re.fullmatch(r"[a-f0-9]{64}", scope) or str(UUID(run_id)) != run_id:
        raise ValueError("Invalid Hillclimb AR worker scope")
    return root / "hillclimb-ar" / scope / run_id


def _read(path: Path) -> dict | None:
    try:
        with path.open("rb") as stream:
            data = stream.read(_MAX_BYTES + 1)
    except FileNotFoundError:
        return None
    if len(data) > _MAX_BYTES:
        raise ValueError("Hillclimb AR receipt is too large")
    value = json.loads(data)
    if not isinstance(value, dict):
        raise ValueError("Hillclimb AR receipt must be an object")
    return value


def _write(directory: Path, name: str, value: dict) -> None:
    with NamedTemporaryFile(dir=directory, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(json.dumps(value, allow_nan=False, separators=(",", ":")).encode())
            stream.flush()
            os.fsync(stream.fileno())
            os.link(temporary, directory / name)
            with directory_descriptor(directory) as descriptor:
                os.fsync(descriptor)
        finally:
            temporary.unlink(missing_ok=True)


def _startup(directory: Path, admission: dict) -> dict | None:
    try:
        accepted = _read(directory / "launch.json")
    except (OSError, ValueError) as error:
        raise BackendRefused(
            "hillclimb_outcome_in_doubt", "launch", "ar_start_receipt_unreadable"
        ) from error
    if accepted is None:
        return None
    identity = accepted.get("target_identity")
    if (
        accepted.get("schema_version") != _ACCEPTED
        or accepted.get("status") != "accepted"
        or any(accepted.get(key) != admission[key] for key in _ADMISSION_KEYS - _IMAGE_FIELDS)
        or not isinstance(identity, dict)
        or identity.get("schema_version") != "hillclimb.target-identity.v1"
        or identity.get("kind") != "harbor"
        or identity.get("image_digest") != admission["image_digest"]
    ):
        raise BackendRefused(
            "hillclimb_outcome_in_doubt", "launch", "ar_start_receipt_binding"
        )
    return accepted


def require_admission(value: object, run_id: str) -> dict:
    if (
        not isinstance(value, dict)
        or set(value) != _ADMISSION_KEYS
        or value["run_id"] != run_id
        or type(value["wall_time_seconds_max"]) is not int
        or not 1 <= value["wall_time_seconds_max"] <= LIMITS.launch_grant_session_seconds_max
        or not isinstance(value["image_tag"], str)
        or not re.fullmatch(r"hc-ar-craftax-classic-rust-policy-v1:[a-f0-9]{10}", value["image_tag"])
        or not isinstance(value["image_digest"], str)
        or not re.fullmatch(r"sha256:[a-f0-9]{64}", value["image_digest"])
    ):
        raise BackendRefused("hillclimb_ar_admission_invalid", "preflight", "exact_admission_required")
    return value


def launch(
    root: Path,
    scope: str,
    state: Path,
    backend_digest: str,
    request: dict,
    admission: dict,
    *,
    scoped_grant: str,
    docker: DockerAccess,
    envs_root: Path | None = None,
) -> dict:
    """Launch only after Core approval and keep the scoped grant in the private pipe."""
    run = admission["run_id"]
    directory = state / "runs" / run
    supervision = worker_directory(root, scope, run)
    supervision.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        supervision.mkdir(mode=0o700)
    except FileExistsError as error:
        raise BackendRefused(
            "hillclimb_outcome_in_doubt", "launch", "ar_worker_already_claimed"
        ) from error
    intent = {
        "schema_version": _WORKER,
        "backend_digest": backend_digest,
        "request": request,
        "admission": admission,
        "docker": {key: str(value) for key, value in asdict(docker).items()},
    }
    _write(supervision, "intent.json", intent)
    command = [
        sys.executable, "-I", "-m", "synth_code.hillclimb_ar_worker",
        str(root), scope, run,
    ]
    if envs_root is not None and envs_root != root / "envs":
        command.append(str(envs_root))
    try:
        child = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as error:
        raise BackendRefused(
            "plugin_sandbox_unavailable", "launch", "ar_worker_spawn"
        ) from error

    Thread(target=child.wait, daemon=True, name="hillclimb-ar-worker-reaper").start()
    try:
        with child.stdin as pipe:
            pipe.write(scoped_grant.encode("ascii"))
    except OSError as error:
        raise BackendRefused(
            "hillclimb_outcome_in_doubt", "launch", "ar_worker_handoff"
        ) from error
    deadline = time.monotonic() + _START_SECONDS
    while time.monotonic() < deadline:
        accepted = _startup(directory, admission)
        if accepted is not None:
            return {"status": "started", "run_id": run, "launch": accepted}
        if child.poll() is not None:
            _raise_before_acceptance(supervision)
        time.sleep(_POLL_SECONDS)
    raise BackendRefused("hillclimb_outcome_in_doubt", "launch", "ar_start_deadline")


def _raise_before_acceptance(supervision: Path) -> None:
    receipt = _read(supervision / "result.json")
    if receipt is None or not isinstance(receipt.get("refusal"), dict):
        raise BackendRefused("hillclimb_outcome_in_doubt", "launch", "ar_worker_exited")
    refusal = receipt["refusal"]
    raise BackendRefused(
        refusal["code"], refusal["stage"], refusal["cause"], refusal.get("detail")
    )


def status(supervision: Path, state: Path, run: str) -> dict:
    """Read the exact worker's live lock, accepted receipt and terminal disposition."""
    intent = _read(supervision / "intent.json")
    if intent is None or intent.get("admission", {}).get("run_id") != run:
        raise BackendRefused("hillclimb_outcome_in_doubt", "follow", "ar_worker_intent")
    with lock(supervision / "worker.lock", wait=False, exclusive=False) as inactive:
        result = _read(supervision / "result.json")
        accepted = _startup(state / "runs" / run, intent["admission"])
    if result is not None:
        return {"run_id": run, "launch": accepted} | result
    if inactive:
        lifecycle = "in_doubt"
    else:
        lifecycle = "running" if accepted is not None else "starting"
    return {"run_id": run, "status": lifecycle, "launch": accepted}


def _cleanup(run_directory: Path, result: dict) -> bool | None:
    try:
        summary = _read(run_directory / "summary.json")
    except (OSError, ValueError):
        return None
    if summary is not None and all(
        summary.get(key) == result[key] for key in ("run_id", "algorithm", "status")
    ):
        confirmed = summary.get("cleanup_confirmed")
        if type(confirmed) is bool:
            return confirmed
    return None


def _run(
    root: Path, scope: str, run: str, grant: str, *, envs_root: Path | None = None,
) -> None:
    supervision = worker_directory(root, scope, run)
    with lock(supervision / "worker.lock"):
        if (supervision / "claim").exists():
            raise ValueError("Hillclimb AR worker already claimed")
        _write(supervision, "claim", {"run_id": run})
        intent = _read(supervision / "intent.json")
        if intent is None or intent["schema_version"] != _WORKER:
            raise ValueError("Hillclimb AR worker intent is unavailable")
        request = intent["request"]
        context = request["context"]
        admission = require_admission(intent["admission"], run)
        if (
            request.get("pack") != "hillclimb"
            or request.get("verb") != "launch"
            or context.get("foreground") is not True
            or context.get("reserved_run_id") != run
        ):
            raise ValueError("Hillclimb AR worker intent does not match its run")
        state = Path(context["state_dir"])
        try:
            backend = bundled_backend("hillclimb")
            envs = root / "envs" if envs_root is None else envs_root
            if backend.digest != intent["backend_digest"] or not verified_environment(backend, envs):
                raise BackendRefused("plugin_backend_invalid", "launch", "ar_worker_environment")
            python = envs / backend.digest / "bin/python"
            response = invoke_backend(
                python, python.resolve().parent.parent, backend.module, state,
                backend.manifest.permissions, request,
                scoped_grant=grant,
                docker=DockerAccess(**{key: Path(value) for key, value in intent["docker"].items()}),
                timeout=admission["wall_time_seconds_max"] + _START_SECONDS + _SHUTDOWN_SECONDS,
            )
            if (
                response.get("run_id") != run
                or response.get("algorithm") != admission["algorithm"]
                or response.get("plan_digest_sha256") != admission["plan_digest_sha256"]
                or response.get("status") not in {"completed", "failed", "cancelled"}
                or _startup(state / "runs" / run, admission) is None
            ):
                raise BackendRefused(
                    "hillclimb_outcome_in_doubt", "settle", "ar_terminal_receipt_binding"
                )
            result = {
                "status": response["status"],
                "cleanup_confirmed": _cleanup(state / "runs" / run, response),
                "result": response,
            }
        except BackendRefused as error:
            # Worker failure alone gives no evidence that its provider/Docker work settled.
            result = {"status": "in_doubt", "cleanup_confirmed": None, "refusal": error.payload()}
        _write(supervision, "result.json", result)


def main() -> None:
    root, scope, run, *cache = sys.argv[1:]
    if len(cache) > 1:
        raise ValueError("Hillclimb AR worker accepts one environment cache root")
    grant = sys.stdin.buffer.read(LIMITS.launch_grant_token_chars_max + 1)
    if not 0 < len(grant) <= LIMITS.launch_grant_token_chars_max:
        raise ValueError("Hillclimb AR worker requires a bounded scoped grant")
    envs_root = Path(cache[0]) if cache else None
    _run(Path(root), scope, run, grant.decode("ascii"), envs_root=envs_root)


if __name__ == "__main__":
    main()
