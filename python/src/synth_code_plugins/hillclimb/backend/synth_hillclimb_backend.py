"""Scoped, headless Hillclimb actions for the bundled pack."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
import tomllib
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from secrets import randbits
from tempfile import NamedTemporaryFile, TemporaryDirectory
from time import monotonic, time_ns
from uuid import NAMESPACE_URL, UUID, uuid5

__all__ = ["HillclimbRefusal", "dispatch"]

_MAX_FRAME_BYTES = 65_536
_TIMEOUT_SECONDS = 10
# `launch` and `resume --detach` spawn Hillclimb's daemon and wait up to its 15 s readiness
# window (`client.py` START_TIMEOUT_SECONDS). Killing the CLI first leaves the outcome in doubt
# and skips Hillclimb's cleanup of the unready daemon, so these verbs get 20 s.
_DAEMON_SPAWN_TIMEOUT_SECONDS = 20
_DAEMON_SPAWNING_VERBS = frozenset({"launch", "resume"})
_SNAPSHOT_BYTES = 64 * 1024 * 1024
_SNAPSHOT_ENTRIES = 4096
_SNAPSHOT_DEPTH = 24
_SNAPSHOT_SECONDS = 4
# Hillclimb's JSON refusal cause, carried verbatim but bounded and printable.
_CAUSE_CHARS = 240
_UNPRINTABLE = re.compile(r"[^\x20-\x7e]")
_GEPA_MINIMUM = (0, 2, 0)
_OPERATOR_MINIMUM = (0, 3, 0)
_CRAFTAX_AR_VERSIONS = frozenset({"0.3.1.dev2", "0.3.1"})
_OPTIMIZERS = {
    "gepa": ("gepa", "specialty"),
    "ar-single": ("autoresearch", "autoresearch"),
    "ar-swarm": ("autoresearch-swarms", "autoresearch"),
}
# Hillclimb 0.3.0 ships AR-single and AR-swarm as experimental: choosing one is the
# user's explicit opt-in, carried as `--experimental` (else `experimental_opt_in_required`).
_EXPERIMENTAL = frozenset({"ar-single", "ar-swarm"})
_MUTATIONS = frozenset({"launch", "pause", "resume", "cancel", "reply"})
_FIELDS = {
    "launch": frozenset({"algorithm", "request", "request_sha256", "cost_usd_max"}),
    "follow": frozenset({"run_id"}),
    "results": frozenset({"run_id"}),
    "pause": frozenset({"run_id"}),
    "resume": frozenset({"run_id"}),
    "cancel": frozenset({"run_id"}),
    "reply": frozenset({"run_id", "text"}),
}
_EXIT_CODES = {
    2: "hillclimb_usage",
    3: "hillclimb_auth_required",
    4: "hillclimb_quota_exhausted",
    5: "hillclimb_run_failed",
    6: "hillclimb_run_cancelled",
    75: "hillclimb_retry_later",
}
# Hillclimb >= 0.3.0 typed run-state refusals (exit 2), in SC's own vocabulary:
# `daemon_not_running` is the cause the 0.2.x errno text-match reports as daemon-absent.
_RUN_STATE_CODES = {
    "daemon_not_running": "hillclimb_daemon_absent",
    "run_not_found": "hillclimb_run_not_found",
}
# Hillclimb's own fix-it `error.next_action` (>= 0.3.0), bounded and printable.
_NEXT_ACTION_CHARS = 400


@dataclass(frozen=True, slots=True)
class HillclimbRefusal(Exception):
    code: str
    stage: str
    cause: str
    next_action: str | None = None


def _refuse(code: str, stage: str, cause: str, next_action: str | None = None) -> HillclimbRefusal:
    return HillclimbRefusal(code, stage, cause, next_action)


def _version(algorithm: str) -> str:
    try:
        installed = version("synth-hillclimb")
    except PackageNotFoundError as error:
        raise _refuse(
            "hillclimb_absent", "discover", "Install synth-hillclimb"
        ) from error
    # The developer wheel is a separate checksum-qualified input. No other
    # prerelease broadens the locked backend's supported command set.
    if installed in _CRAFTAX_AR_VERSIONS:
        return installed
    minimum = _GEPA_MINIMUM if algorithm == "gepa" else _OPERATOR_MINIMUM
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:\.post\d+)?(?:\+[\w.]+)?", installed)
    installed_version = tuple(map(int, match.groups())) if match is not None else ()
    if installed_version < minimum:
        required = ".".join(map(str, minimum))
        raise _refuse(
            "hillclimb_too_old",
            "discover",
            f"Install synth-hillclimb >= {required}; found {installed}",
        )
    return installed


def _run_id(value: object) -> str:
    if isinstance(value, str):
        try:
            parsed = UUID(value)
            identity = str(parsed)
        except ValueError as error:
            raise _refuse(
                "hillclimb_run_id_invalid",
                "decode",
                "Provide a valid Hillclimb run UUID",
            ) from error
        if identity == value and parsed.version == 7:
            return identity
    raise _refuse(
        "hillclimb_run_id_invalid", "decode", "Provide a canonical Hillclimb run UUID"
    )


def _approved_operation(effect: str) -> str:
    return str(uuid5(NAMESPACE_URL, "synth-code/hillclimb/" + effect))


def _atomic_receipt(path: Path, content: bytes) -> None:
    with NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
        stage = Path(temporary.name)
        try:
            temporary.write(content)
            temporary.flush()
            os.fsync(temporary.fileno())
            try:
                os.link(stage, path)
            except FileExistsError:
                # The preexisting operation file is checked by its reader.
                return
        finally:
            stage.unlink(missing_ok=True)


def _launch_arguments(
    args: dict,
    state: Path,
    effect: str,
    *,
    reserved_run_id=None,
    project_id: str | None = None,
    temper_swarm: bool = False,
) -> list[str]:
    name = args["request"]
    digest = args["request_sha256"]
    if (
        not isinstance(name, str)
        or not name.endswith(".toml")
        or "\0" in name
        or not isinstance(digest, str)
        or re.fullmatch(r"[a-f0-9]{64}", digest) is None
    ):
        raise _refuse("hillclimb_request_invalid", "decode", "Provide a scoped TOML path and SHA-256")
    try:
        path = (state / name).resolve(strict=True)
        if not path.is_relative_to(state) or not path.is_file():
            raise _refuse("hillclimb_request_scope", "decode", "Request must be a file within private state")
        with path.open("rb") as request:
            contents = request.read(_MAX_FRAME_BYTES + 1)
    except (OSError, RuntimeError) as error:
        raise _refuse("hillclimb_request_invalid", "decode", "Scoped request file is unavailable") from error
    if len(contents) > _MAX_FRAME_BYTES or sha256(contents).hexdigest() != digest:
        raise _refuse("hillclimb_request_changed", "launch", "Approved TOML digest no longer matches")
    try:
        document = tomllib.loads(contents.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise _refuse("hillclimb_request_invalid", "launch", "Request must contain valid UTF-8 TOML") from error
    if document.get("schema_version") != "synth.run.request.v2":
        raise _refuse("hillclimb_request_invalid", "launch", "Launch requires synth.run.request.v2")
    optimizer, optimizer_type = _OPTIMIZERS[args["algorithm"]]
    override = document.get("execution_override")
    if (
        not isinstance(override, dict)
        or override.get("algorithm") != optimizer
        or override.get("optimizer_type", optimizer_type) != optimizer_type
        or override.get("engine_family", optimizer_type) != optimizer_type
        or "topology" in override
    ):
        raise _refuse(
            "hillclimb_optimizer_mismatch",
            "launch",
            f"Set execution_override.algorithm to {optimizer} and let it select the topology",
        )
    budget = args["cost_usd_max"]
    if not isinstance(budget, str) or not re.fullmatch(r"\d{1,9}(?:\.\d{1,6})?", budget):
        raise _refuse("hillclimb_budget_required", "decode", "Provide an explicit decimal USD cap")
    try:
        amount = Decimal(budget)
    except InvalidOperation as error:
        raise _refuse("hillclimb_budget_required", "decode", "Provide an explicit decimal USD cap") from error
    if amount <= 0:
        raise _refuse("hillclimb_budget_required", "decode", "Provide a positive decimal USD cap")
    operation = _approved_operation(effect)
    receipt = state / f".hillclimb-{operation}.json"
    config = state / f".hillclimb-{operation}.toml"
    run_id = _run_id(reserved_run_id) if reserved_run_id is not None else str(
        UUID(int=(((time_ns() // 1_000_000) << 80) | (7 << 76) | (randbits(12) << 64) | (2 << 62) | randbits(62)))
    )
    signature = {"digest": digest, "algorithm": args["algorithm"], "budget_usd": budget}
    if temper_swarm:
        from synth_hillclimb_ar import (
            ArAdmissionRefusal,
            temper_project_id,
            temper_wall_seconds,
        )

        try:
            temper_wall_seconds(document)
        except ArAdmissionRefusal as error:
            raise _refuse(error.code, "launch", str(error)) from error
        project_id = temper_project_id(state)
        signature["project_id"] = project_id
    try:
        _atomic_receipt(receipt, json.dumps(signature | {"run_id": run_id}).encode())
        incumbent = json.loads(receipt.read_bytes())
        if not isinstance(incumbent, dict) or incumbent != (signature | {"run_id": incumbent.get("run_id")}):
            raise _refuse("hillclimb_effect_conflict", "launch", "Approved operation already binds a different request")
        run_id = _run_id(incumbent["run_id"])
        if reserved_run_id is not None and run_id != reserved_run_id:
            raise _refuse("hillclimb_effect_conflict", "launch", "Reserved run ID differs")
        _atomic_receipt(config, contents)
        if sha256(config.read_bytes()).hexdigest() != digest:
            raise _refuse("hillclimb_effect_conflict", "launch", "Retained approval input digest disagrees")
    except (OSError, ValueError) as error:
        raise _refuse("hillclimb_effect_state_unavailable", "launch", "Could not retain the scoped launch binding") from error
    if temper_swarm:
        assert project_id is not None
        return [
            "run", str(config), "--experimental", "--project", project_id,
            "--algorithm", args["algorithm"], "--headless", "--cost-usd-max", budget,
            "--directory", str(state / "runs" / run_id), "--run-id", run_id,
        ]
    scope = state / "runs" / run_id if project_id else _run_directory(state, run_id)
    return [
        "run", "--config", str(config), "--algorithm", args["algorithm"],
        *(["--project", project_id] if project_id else ["--detach"]),
        "--headless", "--directory", str(scope), "--run-id", run_id,
        "--cost-usd-max", budget,
        *(["--experimental"] if args["algorithm"] in _EXPERIMENTAL else []),
    ]


def _preflight_arguments(launch: list[str]) -> list[str]:
    """The approved launch's ``hillclimb run`` as a $0 ``--dry-run``: same config, algorithm
    and cap; no detach, run directory or run ID (Hillclimb >= 0.2.1)."""
    if "--config" not in launch:
        return [*(arg for arg in launch[: launch.index("--directory")] if arg != "--detach"), "--dry-run"]
    config = launch[launch.index("--config") + 1]
    algorithm = launch[launch.index("--algorithm") + 1]
    budget = launch[launch.index("--cost-usd-max") + 1]
    return ["run", "--config", config, "--algorithm", algorithm, "--headless", "--dry-run",
            "--cost-usd-max", budget, *(["--experimental"] if "--experimental" in launch else []),
            *(["--project", launch[launch.index("--project") + 1]] if "--project" in launch else [])]


def _run_directory(state: Path, run_id: str) -> Path:
    socket = state / "sockets" / f"{run_id}.sock"
    maximum = 103 if sys.platform == "darwin" else 107
    if len(os.fsencode(socket)) > maximum:
        raise _refuse(
            "hillclimb_scope_path_too_long",
            "discover",
            "Native private state path exceeds the Unix socket budget",
        )
    return state / "runs" / run_id


def _deadline(verb: str) -> int:
    """Seconds the Hillclimb CLI may take for ``verb``: longer only when it spawns a daemon."""
    return _DAEMON_SPAWN_TIMEOUT_SECONDS if verb in _DAEMON_SPAWNING_VERBS else _TIMEOUT_SECONDS


def _invoke(
    arguments: list[str],
    stage: str,
    state: Path,
    *,
    mutates: bool,
    timeout: int = _TIMEOUT_SECONDS,
    foreground: bool = False,
    operator: bool = False,
    terminal_receipt: bool = False,
    program: str | None = None,
) -> dict:
    executable = Path(sys.executable).parent / "hillclimb"
    command = [str(executable), "--non-interactive", "--json"]
    if program is not None:
        command = [sys.executable, "-B", str(Path(__file__).with_name(program))]
    environment = os.environ | {"HILLCLIMB_HOME": str(state)}
    if operator:
        from synth_hillclimb_ar import daemon_path

        environment |= {
            "HILLCLIMB_DAEMON": str(daemon_path()),
            "PATH": os.pathsep.join((str(executable.parent), environment.get("PATH", os.defpath))),
        }
    elif "--project" in arguments or (arguments and arguments[0] == "project"):
        environment["PATH"] = os.pathsep.join((str(executable.parent), environment.get("PATH", os.defpath)))
    if stage == "project":
        environment.pop("SHOAL_API_KEY", None)
    try:
        process = subprocess.run(
            [*command, *arguments],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            cwd=state,
            env=environment,
            # Foreground Craftax AR is owned and bounded by the host supervisor;
            # Hillclimb 0.3.0 Temper swarms pass an explicit bounded wall + drain timeout.
            timeout=None if foreground else timeout,
            check=False,
        )
    except FileNotFoundError as error:
        raise _refuse("hillclimb_absent", stage, "Hillclimb executable is absent from the backend environment") from error
    except subprocess.TimeoutExpired as error:
        code = "hillclimb_outcome_in_doubt" if mutates else "hillclimb_timeout"
        raise _refuse(code, stage, "Hillclimb response exceeded the command deadline") from error
    except OSError as error:
        raise _refuse("hillclimb_transport_unavailable", stage, f"Hillclimb process failed to start ({error.errno})") from error
    if len(process.stdout) > _MAX_FRAME_BYTES:
        raise _refuse("hillclimb_reply_too_large", stage, "Hillclimb response exceeded the JSON budget")
    stderr = process.stderr if process.returncode else b""  # read only for a refusal
    return _receipt(
        process.returncode, process.stdout, stderr, stage,
        foreground=foreground, terminal_receipt=terminal_receipt,
    )


def _receipt(
    returncode: int,
    stdout: bytes,
    stderr: bytes,
    stage: str,
    *,
    foreground: bool = False,
    terminal_receipt: bool = False,
) -> dict:
    """Hillclimb's JSON receipt, or its refusal under its own typed ``error.code``.

    The exit-status table is only the fallback for a reply with no usable code."""
    raw = stdout if stdout or not returncode else stderr
    if len(raw) > _MAX_FRAME_BYTES:
        raise _refuse("hillclimb_reply_too_large", stage, "Hillclimb response exceeded the JSON budget")
    try:
        payload = json.loads(raw)
    except (UnicodeDecodeError, ValueError) as error:
        code = _EXIT_CODES.get(returncode, "hillclimb_invalid_reply")
        raise _refuse(code, stage, f"Hillclimb exited {returncode} without a JSON receipt") from error
    if not isinstance(payload, dict):
        raise _refuse("hillclimb_invalid_reply", stage, "Expected a Hillclimb JSON receipt object")
    if (
        terminal_receipt
        and payload.get("schema_version") == "synth.run.receipt.v2"
        and returncode in {0, 5, 6}
    ):
        return payload
    if returncode and not (foreground and payload.get("schema_version") == "synth.run.receipt.v2"):
        reported = payload.get("error", {})
        code = reported.get("code") if isinstance(reported, dict) else None
        code = _RUN_STATE_CODES.get(code, code) if isinstance(code, str) else code
        if isinstance(reported, str) and (
            "No such file" in reported or "Connection refused" in reported
        ):
            code = "hillclimb_daemon_absent"
        if (
            not isinstance(code, str)
            or re.fullmatch(r"[a-z][a-z0-9_]{0,79}", code) is None
        ):
            code = (
                "hillclimb_legacy_refusal"
                if isinstance(reported, str)
                else _EXIT_CODES.get(returncode, "hillclimb_command_failed")
            )
        raise _refuse(
            code, stage, _reported_cause(reported, returncode), _reported_next_action(reported)
        )
    return payload


def _verify_ar_workspace(state: Path, target: dict, stage: str) -> Path:
    from synth_hillclimb_harbor import HarborBindingError, verify_harbor_workspace

    try:
        return verify_harbor_workspace(state, target)
    except HarborBindingError as error:
        raise _refuse(error.code, stage, str(error)) from error


def _reported_cause(reported: object, exit_code: int) -> str:
    """Hillclimb's own JSON ``error.cause``, else its ``error.message`` (Hillclimb >= 0.3.0
    puts the human-readable refusal there for release, launch and request refusals); the
    exit status only when it names neither."""
    for key in ("cause", "message"):
        text = reported.get(key) if isinstance(reported, dict) else None
        if isinstance(text, str) and text.strip():
            return _UNPRINTABLE.sub("?", text.strip())[:_CAUSE_CHARS]
    return f"Hillclimb exited {exit_code}"


def _reported_next_action(reported: object) -> str | None:
    """Hillclimb's own ``error.next_action`` (>= 0.3.0), bounded and printable; else None."""
    text = reported.get("next_action") if isinstance(reported, dict) else None
    if not isinstance(text, str) or not text.strip():
        return None
    return _UNPRINTABLE.sub("?", text.strip())[:_NEXT_ACTION_CHARS]


def _file_identity(metadata: os.stat_result) -> tuple[int, ...]:
    return (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_mode,
        metadata.st_nlink,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    )


def _scan_retained_run(
    state: Path, run_id: str, destination: Path | None, deadline: float
) -> dict[tuple[str, ...], tuple[int | bytes, ...]]:
    inventory: dict[tuple[str, ...], tuple[int | bytes, ...]] = {}
    bytes_seen = 0
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    changed = _refuse("hillclimb_snapshot_changed", "results", "Retained run changed while taking its snapshot")
    too_large = _refuse("hillclimb_snapshot_too_large", "results", "Retained run exceeded the snapshot budget")

    def record(path: tuple[str, ...], metadata: os.stat_result) -> None:
        if len(inventory) >= _SNAPSHOT_ENTRIES or len(path) > _SNAPSHOT_DEPTH:
            raise too_large
        if monotonic() >= deadline:
            raise _refuse("hillclimb_snapshot_timeout", "results", "Retained run snapshot deadline expired")
        inventory[path] = _file_identity(metadata)

    def scan(directory: int, path: tuple[str, ...]) -> None:
        nonlocal bytes_seen
        record(path, os.fstat(directory))
        if destination is not None:
            destination.joinpath(*path).mkdir(mode=0o700)
        with os.scandir(directory) as entries:
            for entry in entries:
                relative = (*path, entry.name)
                metadata = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(metadata.st_mode):
                    child = os.open(entry.name, directory_flags, dir_fd=directory)
                    try:
                        if _file_identity(os.fstat(child)) != _file_identity(metadata):
                            raise changed
                        scan(child, relative)
                    finally:
                        os.close(child)
                    continue
                if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                    raise _refuse(
                        "hillclimb_snapshot_unsafe",
                        "results",
                        "Retained run contains a link or special file",
                    )
                record(relative, metadata)
                bytes_seen += metadata.st_size
                if bytes_seen > _SNAPSHOT_BYTES:
                    raise too_large
                descriptor = os.open(
                    entry.name,
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                    dir_fd=directory,
                )
                digest = sha256()
                with os.fdopen(descriptor, "rb") as original:
                    if _file_identity(os.fstat(descriptor)) != inventory[relative]:
                        raise changed
                    target = (
                        destination.joinpath(*relative).open("xb")
                        if destination is not None
                        else nullcontext()
                    )
                    with target as copy:
                        remaining = metadata.st_size
                        while remaining:
                            if monotonic() >= deadline:
                                raise _refuse(
                                    "hillclimb_snapshot_timeout",
                                    "results",
                                    "Retained run snapshot deadline expired",
                                )
                            block = original.read(min(remaining, 128 * 1024))
                            if not block:
                                raise changed
                            digest.update(block)
                            if copy is not None:
                                copy.write(block)
                            remaining -= len(block)
                    if (
                        original.read(1)
                        or _file_identity(os.fstat(descriptor)) != inventory[relative]
                    ):
                        raise changed
                inventory[relative] += (digest.digest(),)
        if _file_identity(os.fstat(directory)) != inventory[path]:
            raise changed

    with ExitStack() as directories:
        parent = os.open(state, directory_flags)
        directories.callback(os.close, parent)
        runs = os.open("runs", directory_flags, dir_fd=parent)
        directories.callback(os.close, runs)
        directory = os.open(run_id, directory_flags, dir_fd=runs)
        directories.callback(os.close, directory)
        scan(directory, ())
    return inventory


def _retained_results(state: Path, run_id: str) -> dict:
    deadline = monotonic() + _SNAPSHOT_SECONDS
    try:
        with TemporaryDirectory(prefix="hillclimb-results-") as temporary:
            scratch = Path(temporary).resolve()
            copy = scratch / "run"
            # The two observations bracket one stable interval for every entry.
            # Run the CLI only after verifying the copy against the named source.
            inventory = _scan_retained_run(state, run_id, copy, deadline)
            if inventory != _scan_retained_run(state, run_id, None, deadline):
                raise _refuse("hillclimb_snapshot_changed", "results", "Retained run changed while taking its snapshot")
            result = _invoke(["results", "--directory", str(copy), "--", run_id], "results", scratch, mutates=False)
    except OSError as error:
        raise _refuse(
            "hillclimb_snapshot_unavailable", "results", "Could not copy the retained run to private scratch",
        ) from error
    summary = result.get("summary")
    if (
        result.get("schema_version") != "hillclimb.cli.results.v1"
        or result.get("run_id") != run_id
        or not isinstance(summary, dict)
        or summary.get("run_id") != run_id
        or not isinstance(summary.get("status"), str)
    ):
        raise _refuse("hillclimb_invalid_reply", "results", "Hillclimb results did not bind the requested run")
    if summary["status"] not in {"completed", "cancelled"}:
        raise _refuse(
            "hillclimb_results_unsettled", "results",
            "Retained results require a terminal run. Use follow for live status.",
        )
    # Native receipt paths refer to the temporary snapshot, which is already gone.
    # The installed plugin returns only the portable result, not private worker paths.
    return {key: value for key, value in result.items() if key != "receipt_paths"}


def _temper(state: Path, run_id: str, verb: str, effect: str | None) -> dict | None:
    """Read or steer a foreground Temper run; ``None`` when a daemon serves this run."""
    from synth_hillclimb_ar import ArAdmissionRefusal, temper_read
    from synth_hillclimb_temper_control import CONTROL_VERBS, is_temper_run, steer

    try:
        if verb in ("follow", "results"):
            return temper_read(state, run_id, verb, max_frame_bytes=_MAX_FRAME_BYTES)
        if verb in CONTROL_VERBS and is_temper_run(state, run_id):
            return steer(state, run_id, verb, _approved_operation(effect))
    except ArAdmissionRefusal as error:
        raise _refuse(error.code, verb, str(error)) from error
    return None


def dispatch(request: object) -> dict:
    """Run a headless command within the native backend runner's scoped state."""
    if (
        not isinstance(request, dict)
        or request.keys() != {"version", "pack", "verb", "arguments", "context"}
        or type(request["version"]) is not int
        or request["version"] != 1
        or request["pack"] != "hillclimb"
    ):
        raise _refuse("hillclimb_request_invalid", "decode", "Invalid backend protocol envelope")
    verb, args, context = request["verb"], request["arguments"], request["context"]
    if not isinstance(verb, str) or verb not in _FIELDS or not isinstance(args, dict) or args.keys() != _FIELDS[verb]:
        raise _refuse("hillclimb_request_invalid", "decode", "Unknown verb or unexpected argument fields")
    core_fields = {"state_dir", "effect_id"}
    valid_context = isinstance(context, dict) and (
        context.keys() == core_fields
        or (verb == "launch" and context.keys() == core_fields | {"reserved_run_id"})
        or (verb == "launch" and context.keys() == core_fields | {"reserved_run_id", "preflight"})
        or (verb == "launch" and context.keys() == core_fields | {"reserved_run_id", "foreground"})
    )
    if not valid_context:
        raise _refuse("hillclimb_context_invalid", "decode", "Native effect context is required")
    directory, effect = context["state_dir"], context["effect_id"]
    if not isinstance(directory, str) or not Path(directory).is_absolute():
        raise _refuse("hillclimb_context_invalid", "decode", "Native state directory must be absolute")
    try:
        state = Path(directory).resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise _refuse("hillclimb_context_invalid", "decode", "Native state directory is unavailable") from error
    mutates = verb in _MUTATIONS
    if mutates and (not isinstance(effect, str) or not effect or len(effect) > 256):
        raise _refuse("hillclimb_approval_required", verb, "A committed native effect must authorize this action")
    if not mutates and effect is not None:
        raise _refuse("hillclimb_context_invalid", verb, "Read-only operations require an empty effect ID")
    algorithm = args["algorithm"] if verb == "launch" else "gepa"
    if not isinstance(algorithm, str) or algorithm not in _OPTIMIZERS:
        raise _refuse(
            "hillclimb_algorithm_unshipped", "discover",
            "GEPA and AR are the supported release tracks; other releases are unannounced",
        )
    installed_version = _version(algorithm)
    if verb == "launch":
        preflight = "preflight" in context
        foreground = "foreground" in context
        if preflight and context["preflight"] is not True:
            raise _refuse("hillclimb_context_invalid", "decode", "preflight must be true")
        craftax_ar = algorithm in _EXPERIMENTAL and installed_version in _CRAFTAX_AR_VERSIONS
        temper_swarm = algorithm == "ar-swarm" and not craftax_ar
        if foreground and (context["foreground"] is not True or not craftax_ar):
            raise _refuse("hillclimb_context_invalid", "decode", "A supervised Craftax AR launch is required")
        reserved = context.get("reserved_run_id")
        project = str(uuid5(NAMESPACE_URL, "synth-code/hillclimb/ar-project/" + effect)) if craftax_ar else None
        if craftax_ar and not (reserved and (preflight or foreground)):
            raise _refuse("hillclimb_ar_supervisor_required", "launch", "Use the owner-approved Craftax research launch.")
        arguments = _launch_arguments(
            args, state, effect, reserved_run_id=reserved, project_id=project, temper_swarm=temper_swarm,
        )
        if preflight:
            # SYN-6431: Hillclimb's own $0 checks (plan + daemon manifest compile), with no
            # grant, no daemon and no run, before the host mints the launch's grant.
            result = _invoke(_preflight_arguments(arguments), "preflight", state, mutates=False)
            if craftax_ar:
                from synth_hillclimb_ar import ArAdmissionRefusal, admit
                from synth_hillclimb_harbor import HarborBindingError

                try:
                    admission = admit(
                        result, state, run_id=reserved, project_id=project,
                        optimizer=_OPTIMIZERS[algorithm][0],
                        topology="single" if algorithm == "ar-single" else "agy-inspired",
                        budget=args["cost_usd_max"],
                    )
                except (ArAdmissionRefusal, HarborBindingError) as error:
                    raise _refuse(error.code, "preflight", str(error)) from error
                return {"ar_admission": admission}
        if algorithm in _EXPERIMENTAL and not craftax_ar and not temper_swarm:
            # Hillclimb 0.3.0 can resolve an ar-single plan in dry-run mode; live ar-single
            # stays refused until qualified on the Craftax AR companion release.
            raise _refuse(
                "hillclimb_ar_launch_unavailable",
                "preflight" if preflight else "launch",
                "Hillclimb 0.3.2 can plan AR runs. Live local AR-single requires project and target execution support.",
            )
        if preflight:
            return {"preflight": "passed"}
        if temper_swarm:
            from synth_hillclimb_ar import (
                TEMPER_DRAIN_SECONDS,
                ArAdmissionRefusal,
                temper_claim_directory,
                temper_verify_receipt,
                temper_wall_seconds,
            )

            project_id = arguments[arguments.index("--project") + 1]
            _invoke(
                ["project", "new", "Synth Code research", "--project-id", project_id],
                "project", state, mutates=True,
            )
            run_dir = Path(arguments[arguments.index("--directory") + 1])
            bound_run_id = arguments[arguments.index("--run-id") + 1]
            try:
                temper_claim_directory(run_dir)
                document = tomllib.loads(Path(arguments[1]).read_text(encoding="utf-8"))
                wall = temper_wall_seconds(document)
            except ArAdmissionRefusal as error:
                raise _refuse(error.code, verb, str(error)) from error
            result = _invoke(
                arguments, verb, state, mutates=True,
                timeout=wall + TEMPER_DRAIN_SECONDS, terminal_receipt=True,
                program="synth_hillclimb_temper_run.py",
            )
            try:
                return temper_verify_receipt(
                    result, run_id=bound_run_id, project_id=project_id,
                    algorithm=algorithm, expected_optimizer=_OPTIMIZERS[algorithm][0], state=state,
                )
            except ArAdmissionRefusal as error:
                raise _refuse(error.code, verb, str(error)) from error
        if foreground:
            if not os.environ.get("SHOAL_API_KEY"):
                raise _refuse("shoal_grant_missing", "launch", "Supervised Craftax AR requires the scoped Shoal grant")
            retained = Path(arguments[arguments.index("--config") + 1])
            document = tomllib.loads(retained.read_text(encoding="utf-8"))
            _verify_ar_workspace(state, document["affordances"]["target"], "launch")
            name = f"Synth Code run {reserved}"
            created = _invoke(
                ["project", "new", name, "--project-id", project],
                "project", state, mutates=True, operator=True,
            )
            project_receipt = created.get("project")
            if (
                created.get("schema_version") != "hillclimb.cli.project.v1"
                or not isinstance(project_receipt, dict)
                or project_receipt.get("project_id") != project
                or project_receipt.get("name") != name
                or project_receipt.get("status") != "active"
            ):
                raise _refuse(
                    "hillclimb_ar_project_invalid", "project",
                    "The private project receipt did not bind the approved run.",
                )
            result = _invoke(arguments, verb, state, mutates=True, foreground=True, operator=True)
            if (
                result.get("schema_version") != "synth.run.receipt.v2"
                or result.get("run_id") != reserved
                or result.get("algorithm") != _OPTIMIZERS[algorithm][0]
                or result.get("status") not in {"completed", "failed", "cancelled"}
            ):
                raise _refuse("hillclimb_invalid_reply", "launch", "Craftax AR terminal receipt did not bind the run.")
            return {key: result[key] for key in ("schema_version", "run_id", "algorithm", "status", "plan_digest_sha256")}
    else:
        command = "status" if verb == "follow" else verb
        identity = _run_id(args["run_id"])
        if (temper := _temper(state, identity, verb, effect)) is not None:
            return temper
        if verb == "results":
            return _retained_results(state, identity)
        directory = _run_directory(state, identity)
        arguments = [command, "--directory", str(directory)]
        if mutates:
            arguments += ["--op-id", _approved_operation(effect)]
        if verb == "resume":
            arguments += ["--detach"]
        arguments += ["--", identity]
        if verb == "reply":
            text = args["text"]
            if (
                not isinstance(text, str)
                or not 1 <= len(text.encode()) <= 4096
                or not text.strip()
                or "\0" in text
            ):
                raise _refuse(
                    "hillclimb_reply_invalid",
                    "decode",
                    "Provide a nonempty reply of at most 4096 bytes",
                )
            arguments.append(text)
    return _invoke(arguments, verb, state, mutates=mutates, timeout=_deadline(verb))


def main() -> None:
    try:
        raw = sys.stdin.buffer.read(_MAX_FRAME_BYTES + 1)
        if len(raw) > _MAX_FRAME_BYTES:
            raise HillclimbRefusal(
                "hillclimb_request_too_large",
                "decode",
                "Backend request exceeded its JSON budget",
            )
        try:
            request = json.loads(raw)
        except (UnicodeDecodeError, ValueError) as error:
            raise HillclimbRefusal(
                "hillclimb_invalid_json", "decode", "Expected a UTF-8 JSON request"
            ) from error
        result = {"result": dispatch(request)}
    except HillclimbRefusal as error:
        refusal = {"code": error.code, "stage": error.stage, "cause": error.cause}
        if error.next_action is not None:
            refusal["next_action"] = error.next_action
        result = {"error": refusal}
    print(json.dumps({"version": 1, **result}, separators=(",", ":")))


if __name__ == "__main__":
    main()
