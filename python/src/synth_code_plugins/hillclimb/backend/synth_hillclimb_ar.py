"""Verify one checksum-locked Craftax AR preflight projection."""

from __future__ import annotations

import json
import os
import re
import stat
import sys
from contextlib import ExitStack
from decimal import Decimal
from importlib.metadata import distribution
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

__all__ = [
    "TEMPER_DRAIN_SECONDS",
    "TEMPER_WALL_SECONDS_MAX",
    "ArAdmissionRefusal",
    "admit",
    "daemon_path",
    "temper_backend_identity",
    "temper_claim_directory",
    "temper_project_id",
    "temper_read",
    "temper_verify_receipt",
    "temper_wall_seconds",
]

_AR_WALL_SECONDS_MAX = 3600
TEMPER_DRAIN_SECONDS = 30
TEMPER_WALL_SECONDS_MAX = 3540  # One-hour Shoal grant, with time to settle.
_TERMINAL_TEMPER_STATUSES = frozenset({"completed", "cancelled", "failed", "in_doubt"})
_TEMPER_ALGORITHMS = frozenset({"autoresearch", "autoresearch-swarms"})
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


class ArAdmissionRefusal(ValueError):
    def __init__(self, code: str, cause: str) -> None:
        super().__init__(cause)
        self.code = code


def daemon_path() -> Path:
    return Path(distribution("synth-hillclimb").locate_file("hillclimb/native/hillclimb-daemon"))


def admit(
    plan: dict, state: Path, *, run_id: str, project_id: str,
    optimizer: str, topology: str, budget: str,
) -> dict:
    """Check the pinned producer plan before the host exchanges the spend grant."""
    # These flat companion modules are installed only in the sealed worker environment.
    from synth_hillclimb_harbor import verify_harbor_workspace

    limits, sandbox, target, roles = (plan.get(key) for key in ("limits", "sandbox", "target", "role_models"))
    if not all(isinstance(section, dict) for section in (limits, sandbox, target, roles)):
        raise ArAdmissionRefusal("hillclimb_ar_plan_unsupported", "The Craftax AR plan is incomplete.")
    matches = (
        plan.get("schema_version") == "synth.run.resolved-plan.v2"
        and plan.get("plan_digest_sha256")
        and re.fullmatch(r"sha256:[a-f0-9]{64}", plan["plan_digest_sha256"])
        and plan.get("algorithm") == optimizer
        and plan.get("topology") == topology
        and sandbox.get("backend") == "docker"
        and sandbox.get("placement", {}).get("topology") == "isolated"
        and sandbox.get("network") == "proxy_only"
        and type(limits.get("wall_time_seconds_max")) is int
        and 0 < limits["wall_time_seconds_max"] <= _AR_WALL_SECONDS_MAX
        and type(limits.get("evaluations_max")) is int
        and limits["evaluations_max"] > 0
        and type(limits.get("cost_usd_max_micros")) is int
        and limits.get("cost_usd_max_micros") == Decimal(budget) * 1_000_000
    )
    if not matches:
        raise ArAdmissionRefusal(
            "hillclimb_ar_plan_unsupported",
            "Use the selected Craftax AR topology, isolated Docker and positive wall, evaluation and spend limits.",
        )
    models = roles.get("model_pool")
    if not isinstance(models, list) or not models or any(
        not isinstance(model, str) or not model.startswith("synth/inkling-") for model in models
    ):
        raise ArAdmissionRefusal(
            "hillclimb_ar_actor_unsupported",
            "The local pack's scoped Shoal grant requires an explicit synth/inkling actor model.",
        )
    workspace = verify_harbor_workspace(state, target)
    image_digest = target.get("pins", {}).get("image_digest")
    if not isinstance(image_digest, str) or re.fullmatch(r"sha256:[a-f0-9]{64}", image_digest) is None:
        raise ArAdmissionRefusal(
            "hillclimb_ar_image_pin_required", "Pin the staged Craftax Docker image ID in target.pins."
        )
    if (state / "runs" / run_id).exists():
        raise ArAdmissionRefusal("hillclimb_ar_run_exists", "Craftax AR requires a fresh run directory.")
    executable_dir = Path(sys.executable).parent
    if not os.access(executable_dir / "glyph", os.X_OK) or not os.access(daemon_path(), os.X_OK):
        raise ArAdmissionRefusal(
            "hillclimb_ar_operator_unavailable", "The locked operator needs the Glyph and Hillclimb binaries."
        )
    from hillclimb.autoresearch.sandboxes.docker_sb import task_image_tag

    return {
        "run_id": run_id, "project_id": project_id,
        "image_digest": image_digest,
        "image_tag": task_image_tag(workspace.name, workspace / "environment"),
        **{key: plan[key] for key in ("plan_digest_sha256", "algorithm", "topology")},
        **{key: limits[key] for key in (
            "cost_usd_max_micros", "wall_time_seconds_max", "evaluations_max"
        )},
    }


def temper_wall_seconds(document: dict) -> int:
    """Validate bounded foreground Temper wall limit (Hillclimb 0.3.0, SYN-6606)."""
    limits = document.get("limits")
    wall = limits.get("wall_time_seconds_max") if isinstance(limits, dict) else None
    if type(wall) is not int or not 0 < wall <= TEMPER_WALL_SECONDS_MAX:
        raise ArAdmissionRefusal(
            "hillclimb_wall_limit_invalid",
            f"Specify a Temper wall limit up to {TEMPER_WALL_SECONDS_MAX} seconds",
        )
    return wall


def temper_project_id(state: Path) -> str:
    """Deterministic private project UUID scoped to one backend state directory."""
    return str(uuid5(NAMESPACE_URL, f"synth-code/hillclimb/project/{state.name}"))


def temper_claim_directory(directory: Path) -> None:
    """Claim one foreground Temper run directory exclusively before launch."""
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        (directory / ".temper-launch").touch(mode=0o600, exist_ok=False)
    except OSError as error:
        raise ArAdmissionRefusal(
            "hillclimb_outcome_in_doubt",
            "Temper launch was already claimed or is unavailable",
        ) from error


def temper_backend_identity(state: Path, run_id: str, *, max_bytes: int = 65_536) -> dict | None:
    """Read the pinned Temper machine definition header from ``temper_transitions.jsonl`` if recorded."""
    try:
        with ExitStack() as stack:
            directory = os.open(state, _DIR_FLAGS)
            stack.callback(os.close, directory)
            for name in ("runs", run_id):
                directory = os.open(name, _DIR_FLAGS, dir_fd=directory)
                stack.callback(os.close, directory)
            fd = os.open("temper_transitions.jsonl", _FILE_FLAGS, dir_fd=directory)
            with os.fdopen(fd, "rb") as stream:
                meta = os.fstat(stream.fileno())
                if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1:
                    return None
                first_line = stream.readline(max_bytes + 1)
            if not first_line or len(first_line) > max_bytes:
                return None
            event = json.loads(first_line)
            definition = event.get("definition") if isinstance(event, dict) else None
            if isinstance(definition, dict) and isinstance(definition.get("digest"), str):
                return {
                    key: definition[key]
                    for key in ("family", "digest", "source_sha256")
                    if isinstance(definition.get(key), str)
                }
    except (OSError, ValueError):
        return None
    return None


def temper_verify_receipt(
    result: dict,
    *,
    run_id: str,
    project_id: str,
    algorithm: str,
    expected_optimizer: str,
    state: Path,
) -> dict:
    """Verify foreground Temper terminal receipt binds the approved run identity."""
    topology = result.get("topology")
    if (
        result.get("schema_version") != "synth.run.receipt.v2"
        or result.get("run_id") != run_id
        or result.get("algorithm") != expected_optimizer
        or result.get("status") not in _TERMINAL_TEMPER_STATUSES
        or not isinstance(topology, str)
        or not topology
    ):
        raise ArAdmissionRefusal("hillclimb_outcome_in_doubt", "Temper receipt identity differs")
    payload: dict = {
        "run_id": result["run_id"],
        "project_id": project_id,
        "algorithm": algorithm,
        "topology": topology,
        "status": result["status"],
    }
    if isinstance(result.get("plan_digest_sha256"), str):
        payload["plan_digest_sha256"] = result["plan_digest_sha256"]
    backend_id = temper_backend_identity(state, run_id)
    if backend_id is not None:
        payload["temper_backend"] = backend_id
    return payload


def temper_read(state: Path, run_id: str, verb: str, *, max_frame_bytes: int = 65_536) -> dict | None:
    """Read a bounded Temper checkpoint or settled summary without opening its workspace."""
    try:
        with ExitStack() as stack:
            directory = os.open(state, _DIR_FLAGS)
            stack.callback(os.close, directory)
            for name in ("runs", run_id):
                directory = os.open(name, _DIR_FLAGS, dir_fd=directory)
                stack.callback(os.close, directory)
            try:
                os.stat("temper_checkpoint.json", dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                return None

            def read(name: str) -> dict:
                with os.fdopen(os.open(name, _FILE_FLAGS, dir_fd=directory), "rb") as stream:
                    meta = os.fstat(stream.fileno())
                    if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1:
                        raise ValueError("Temper evidence is not a private regular file")
                    data = stream.read(max_frame_bytes + 1)
                if len(data) > max_frame_bytes:
                    raise ValueError("Temper evidence exceeds the response budget")
                payload = json.loads(data)
                if not isinstance(payload, dict) or payload.get("run_id") != run_id:
                    raise ValueError("Temper evidence belongs to another run")
                return payload

            try:
                receipt = read("receipt.json")
            except FileNotFoundError:
                if verb == "results":
                    raise ArAdmissionRefusal(
                        "hillclimb_results_unsettled",
                        "Temper is still running. Use follow.",
                    ) from None
                checkpoint = read("temper_checkpoint.json")
                machine = checkpoint["machine"]
                if not isinstance(machine, dict):
                    raise TypeError("Invalid Temper checkpoint machine state")
                return {"run_id": run_id, "status": "running", "temper": machine}
            if (
                receipt.get("schema_version") != "synth.run.receipt.v2"
                or receipt.get("algorithm") not in _TEMPER_ALGORITHMS
            ):
                raise ValueError("Unexpected Temper receipt")
            summary = read("summary.json")
            if (
                summary.get("algorithm") != receipt["algorithm"]
                or summary.get("status") != receipt.get("status")
            ):
                raise ValueError("Temper summary disagrees with settlement")
            out = {**summary, "schema_version": "hillclimb.temper.summary.v1"}
            backend_id = temper_backend_identity(state, run_id, max_bytes=max_frame_bytes)
            if backend_id is not None and "temper_backend" not in out:
                out["temper_backend"] = backend_id
            return out
    except ArAdmissionRefusal:
        raise
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError, KeyError) as error:
        raise ArAdmissionRefusal(
            "hillclimb_snapshot_unavailable",
            "Could not read bounded Temper evidence",
        ) from error
