"""Host authority for the owner-approved native Craftax launch (SYN-6413)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import time
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryFile

from synth_code_plugins._sdk.backend_process import BackendRefused
from synth_code_plugins.hillclimb.backend.synth_hillclimb_backend import (
    HillclimbRefusal,
    _launch_arguments,
)

from . import enrollment
from .account_http import AdapterError, INKLING
from .limits import LIMITS

__all__ = ["NativeCraftax", "launch", "select"]

_SUITE = "craftax-classic-rust-policy-v1"
_POLICY = "submission/policy.rs"
_INPUT_BYTES_MAX = LIMITS.craftax_host_input_bytes_max
_OUTPUT_BYTES_MAX = LIMITS.craftax_host_output_bytes_max
_HOST_PATH = "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin"
_DIGEST = re.compile(r"[a-f0-9]{64}")
_BUDGET = re.compile(r"[0-9]{1,9}(?:\.[0-9]{1,6})?")


@dataclass(frozen=True, slots=True)
class NativeCraftax:
    request_sha256: str
    seed_sha256: str
    cap_micros: int


def select(state: Path, workspace: Path, arguments: dict) -> NativeCraftax | None:
    """Classify the digest-bound request before selecting a host execution route."""
    if arguments.get("algorithm") != "gepa":
        return None
    name, digest = arguments.get("request"), arguments.get("request_sha256")
    if not isinstance(name, str) or not name.endswith(".toml") or "\0" in name:
        raise _refuse("hillclimb_request_invalid", "scoped_request_required")
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        raise _refuse("hillclimb_request_invalid", "request_sha256_required")
    try:
        supplied = state / name
        request = supplied.resolve(strict=True)
        if not request.is_relative_to(state.resolve()) or supplied.is_symlink():
            raise _refuse("hillclimb_request_scope", "scoped_request_required")
        contents, mode = _read_file(request)
    except OSError as error:
        raise _refuse("hillclimb_request_invalid", "scoped_request_unavailable") from error
    if hashlib.sha256(contents).hexdigest() != digest:
        raise _refuse("hillclimb_request_changed", "approved_request_sha256_mismatch")
    try:
        document = tomllib.loads(contents.decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError) as error:
        raise _refuse("hillclimb_request_invalid", "approved_request_toml") from error
    affordances = document.get("affordances")
    target = affordances.get("target") if isinstance(affordances, dict) else None
    if not isinstance(target, dict) or target.get("suite") != _SUITE:
        return None
    if mode & 0o077:
        raise _refuse("hillclimb_request_scope", "private_craftax_request_required")
    if target.get("workspace") != str(workspace) or target.get("provider") != "synth":
        raise _refuse("hillclimb_request_scope", "approved_craftax_workspace_and_route_required")
    seed = target.get("seed_policy")
    if not isinstance(seed, dict) or seed.get("path") != _POLICY or not isinstance(seed.get("source"), str):
        raise _refuse("hillclimb_request_invalid", "approved_craftax_seed_required")
    seed_bytes = seed["source"].encode("utf-8")
    try:
        policy = workspace / _POLICY
        if policy.resolve(strict=True) != policy:
            raise _refuse("hillclimb_request_scope", "regular_craftax_policy_required")
        current, _ = _read_file(policy)
    except OSError as error:
        raise _refuse("hillclimb_request_scope", "craftax_policy_unavailable") from error
    if seed_bytes != current:
        raise _refuse("hillclimb_request_changed", "approved_craftax_seed_changed")
    cap = arguments.get("cost_usd_max")
    limits = document.get("limits")
    if not isinstance(cap, str) or not _BUDGET.fullmatch(cap):
        raise _refuse("hillclimb_budget_required", "approved_craftax_cap_required")
    cap_micros = int(Decimal(cap) * 1_000_000)
    if not isinstance(limits, dict) or limits.get("cost_usd_max") != cap or cap_micros <= 0:
        raise _refuse("hillclimb_budget_required", "craftax_request_and_approval_caps_differ")
    return NativeCraftax(digest, hashlib.sha256(seed_bytes).hexdigest(), cap_micros)


def launch(
    selected: NativeCraftax,
    *,
    executable: Path,
    scope: Path,
    arguments: dict,
    effect: str,
    run_id: str,
    reconfirm: Callable[[], None],
) -> dict:
    """Dispatch through the installed CLI and reconcile a lost response by status only."""
    try:
        argv = _launch_arguments(arguments, scope, effect, reserved_run_id=run_id)
    except HillclimbRefusal as error:
        raise _refuse(error.code, "craftax_launch_binding") from error
    environment = {"HOME": str(Path.home()), "PATH": _HOST_PATH, "HILLCLIMB_HOME": str(scope)}
    command = [str(executable), "--non-interactive", "--json"]
    output = _command(
        command + argv + ["--dry-run"], scope, environment,
        timeout=LIMITS.craftax_host_dry_run_timeout_seconds,
    )
    receipt = output.get("native_campaign")
    limits = output.get("limits")
    wall_seconds = limits.get("wall_time_seconds_max") if isinstance(limits, dict) else None
    if (
        output.get("algorithm") != "gepa"
        or receipt != {"target": _SUITE, "proposer": "synth-inference", "cap_micros": selected.cap_micros}
        or type(wall_seconds) is not int
        or wall_seconds <= 0
    ):
        raise _refuse("hillclimb_request_invalid", "compiled_craftax_launch_mismatch")
    environment["DOCKER_HOST"] = _docker(scope, environment)
    grant = _grant(selected.cap_micros, wall_seconds)
    reconfirm()
    try:
        output = _command(
            command + argv, scope, environment | {"SHOAL_API_KEY": grant},
            timeout=LIMITS.craftax_host_launch_timeout_seconds,
        )
        _verify_acceptance(output, scope, run_id, selected)
    except BackendRefused:
        try:
            output = _command(
                command + ["status", "--directory", str(scope / "runs" / run_id), run_id],
                scope, environment, timeout=LIMITS.craftax_host_status_timeout_seconds,
            )
            _verify_acceptance(output, scope, run_id, selected)
        except BackendRefused as error:
            raise _refuse("hillclimb_outcome_in_doubt", "craftax_acceptance_unconfirmed") from error
    return {
        "schema": "hillclimb.cli.run.v1",
        "run_id": run_id,
        "status": output["status"],
        "request_sha256": selected.request_sha256,
        "seed_sha256": selected.seed_sha256,
        "cap_micros": selected.cap_micros,
    }


def _refuse(code: str, cause: str) -> BackendRefused:
    return BackendRefused(code, "launch", cause)


def _read_file(path: Path, maximum: int = _INPUT_BYTES_MAX) -> tuple[bytes, int]:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        mode = os.fstat(stream.fileno()).st_mode
        if not stat.S_ISREG(mode):
            raise OSError("Expected a regular Craftax file")
        data = stream.read(maximum + 1)
        if len(data) > maximum:
            raise OSError("Craftax file exceeds its bound")
    return data, mode


def _run(argv, scope, environment, *, timeout: int) -> bytes:
    try:
        with TemporaryFile(dir=scope) as reply:
            completed = subprocess.run(
                argv, stdin=subprocess.DEVNULL, stdout=reply, stderr=subprocess.DEVNULL,
                cwd=scope, env=environment, timeout=timeout, check=False,
            )
            reply.seek(0)
            data = reply.read(_OUTPUT_BYTES_MAX + 1)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise _refuse("hillclimb_host_unavailable", "craftax_host_command_unconfirmed") from error
    if completed.returncode or len(data) > _OUTPUT_BYTES_MAX:
        raise _refuse("hillclimb_host_unavailable", "craftax_host_reply_unconfirmed")
    return data


def _command(argv, scope, environment, *, timeout: int) -> dict:
    try:
        result = json.loads(_run(argv, scope, environment, timeout=timeout))
    except (UnicodeError, ValueError) as error:
        raise _refuse("hillclimb_host_unavailable", "craftax_host_reply_invalid") from error
    if not isinstance(result, dict):
        raise _refuse("hillclimb_host_unavailable", "craftax_host_reply_invalid")
    return result


def _docker(scope: Path, environment: dict) -> str:
    docker = shutil.which("docker", path=_HOST_PATH)
    if docker is None:
        raise _refuse("hillclimb_host_unavailable", "host_docker_absent")
    endpoint = _run(
        [docker, "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
        scope, environment, timeout=LIMITS.craftax_host_docker_timeout_seconds,
    ).strip()
    if not endpoint.startswith(b"unix:///") or b"\n" in endpoint:
        raise _refuse("hillclimb_host_unavailable", "local_docker_context_required")
    try:
        local_host = endpoint.decode("utf-8")
    except UnicodeError as error:
        raise _refuse("hillclimb_host_unavailable", "local_docker_context_required") from error
    _run(
        [docker, "version", "--format", "{{.Server.Version}}"],
        scope, environment | {"DOCKER_HOST": local_host},
        timeout=LIMITS.craftax_host_docker_timeout_seconds,
    )
    return local_host


def _grant(cap_micros: int, wall_seconds: int) -> str:
    try:
        token, lease = enrollment.active()
        expiry = enrollment.seconds(lease["expires_at"])
    except (AdapterError, OSError, ValueError, TypeError, KeyError) as error:
        raise _refuse("hillclimb_grant_unavailable", "enrolled_shoal_grant_required") from error
    if (
        type(lease.get("remaining_micros")) is not int
        or lease["remaining_micros"] < cap_micros
        or not isinstance(token, str)
        or not token
        or lease.get("model") != INKLING
        or expiry <= time.time() + wall_seconds
    ):
        raise _refuse("hillclimb_grant_unavailable", "shoal_grant_must_cover_craftax_cap_and_deadline")
    return token


def _verify_acceptance(output: dict, scope: Path, run_id: str, selected: NativeCraftax) -> None:
    try:
        data, _ = _read_file(scope / "runs" / run_id / "campaign.json", _OUTPUT_BYTES_MAX)
        campaign = json.loads(data)
        runtime = campaign["runtime"]["craftax"]
        role = runtime["role"]
        seed = runtime["seed_policy"]["harness"][_POLICY]
        valid = (
            output["run_id"] == campaign["run_id"] == run_id
            and output["status"] in {"running", "paused", "completed", "failed", "cancelled"}
            and campaign["algorithm_id"] == "gepa"
            and type(campaign["cap_micros"]) is int
            and campaign["cap_micros"] == selected.cap_micros
            and hashlib.sha256(seed.encode("utf-8")).hexdigest() == selected.seed_sha256
            and role["proxy"]["upstream_origin"] == enrollment.SHOAL
            and role["proxy"]["upstream_authorization_env"] == "SHOAL_API_KEY"
            and role["agent"]["model"] == INKLING
            and runtime["replay_edit"] is None
        )
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
        raise _refuse("hillclimb_outcome_in_doubt", "craftax_campaign_readback_invalid") from error
    if not valid:
        raise _refuse("hillclimb_outcome_in_doubt", "craftax_campaign_readback_mismatch")
