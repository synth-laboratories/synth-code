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
_SNAPSHOT_BYTES = 64 * 1024 * 1024
_SNAPSHOT_ENTRIES = 4096
_SNAPSHOT_DEPTH = 24
_SNAPSHOT_SECONDS = 4
# Hillclimb's JSON refusal cause, carried verbatim but bounded and printable.
_CAUSE_CHARS = 240
_UNPRINTABLE = re.compile(r"[^\x20-\x7e]")
_GEPA_MINIMUM = (0, 2, 0)
_OPERATOR_MINIMUM = (0, 3, 0)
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


@dataclass(frozen=True, slots=True)
class HillclimbRefusal(Exception):
    code: str
    stage: str
    cause: str


def _refuse(code: str, stage: str, cause: str) -> HillclimbRefusal:
    return HillclimbRefusal(code, stage, cause)


def _version(algorithm: str) -> None:
    try:
        installed = version("synth-hillclimb")
    except PackageNotFoundError as error:
        raise _refuse(
            "hillclimb_absent", "discover", "Install synth-hillclimb"
        ) from error
    minimum = _GEPA_MINIMUM if algorithm == "gepa" else _OPERATOR_MINIMUM
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:\.post\d+)?(?:\+[\w.]+)?", installed)
    if match is None or tuple(map(int, match.groups())) < minimum:
        required = ".".join(map(str, minimum))
        raise _refuse(
            "hillclimb_too_old",
            "discover",
            f"Install synth-hillclimb >= {required}; found {installed}",
        )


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


def _launch_arguments(args: dict, state: Path, effect: str, *, reserved_run_id=None) -> list[str]:
    name = args["request"]
    digest = args["request_sha256"]
    if (
        not isinstance(name, str)
        or not name.endswith(".toml")
        or "\0" in name
        or not isinstance(digest, str)
        or re.fullmatch(r"[a-f0-9]{64}", digest) is None
    ):
        raise _refuse(
            "hillclimb_request_invalid",
            "decode",
            "Provide a scoped TOML path and SHA-256",
        )
    try:
        path = (state / name).resolve(strict=True)
        if not path.is_relative_to(state) or not path.is_file():
            raise _refuse(
                "hillclimb_request_scope",
                "decode",
                "Request must be a file within private state",
            )
        with path.open("rb") as request:
            contents = request.read(_MAX_FRAME_BYTES + 1)
    except (OSError, RuntimeError) as error:
        raise _refuse(
            "hillclimb_request_invalid", "decode", "Scoped request file is unavailable"
        ) from error
    if len(contents) > _MAX_FRAME_BYTES or sha256(contents).hexdigest() != digest:
        raise _refuse(
            "hillclimb_request_changed",
            "launch",
            "Approved TOML digest no longer matches",
        )
    try:
        document = tomllib.loads(contents.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise _refuse(
            "hillclimb_request_invalid",
            "launch",
            "Request must contain valid UTF-8 TOML",
        ) from error
    if document.get("schema_version") != "synth.run.request.v2":
        raise _refuse(
            "hillclimb_request_invalid",
            "launch",
            "Launch requires synth.run.request.v2",
        )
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
    if not isinstance(budget, str) or not re.fullmatch(
        r"\d{1,9}(?:\.\d{1,6})?", budget
    ):
        raise _refuse(
            "hillclimb_budget_required", "decode", "Provide an explicit decimal USD cap"
        )
    try:
        amount = Decimal(budget)
    except InvalidOperation as error:
        raise _refuse(
            "hillclimb_budget_required", "decode", "Provide an explicit decimal USD cap"
        ) from error
    if amount <= 0:
        raise _refuse(
            "hillclimb_budget_required", "decode", "Provide a positive decimal USD cap"
        )
    operation = _approved_operation(effect)
    receipt = state / f".hillclimb-{operation}.json"
    config = state / f".hillclimb-{operation}.toml"
    run_id = _run_id(reserved_run_id) if reserved_run_id is not None else str(
        UUID(
            int=(
                ((time_ns() // 1_000_000) << 80)
                | (7 << 76)
                | (randbits(12) << 64)
                | (2 << 62)
                | randbits(62)
            )
        )
    )
    signature = {"digest": digest, "algorithm": args["algorithm"], "budget_usd": budget}
    try:
        _atomic_receipt(receipt, json.dumps(signature | {"run_id": run_id}).encode())
        incumbent = json.loads(receipt.read_bytes())
        if not isinstance(incumbent, dict) or incumbent != (
            signature | {"run_id": incumbent.get("run_id")}
        ):
            raise _refuse(
                "hillclimb_effect_conflict",
                "launch",
                "Approved operation already binds a different request",
            )
        run_id = _run_id(incumbent["run_id"])
        if reserved_run_id is not None and run_id != reserved_run_id:
            raise _refuse("hillclimb_effect_conflict", "launch", "Reserved run ID differs")
        _atomic_receipt(config, contents)
        if sha256(config.read_bytes()).hexdigest() != digest:
            raise _refuse(
                "hillclimb_effect_conflict",
                "launch",
                "Retained approval input digest disagrees",
            )
    except (OSError, ValueError) as error:
        raise _refuse(
            "hillclimb_effect_state_unavailable",
            "launch",
            "Could not retain the scoped launch binding",
        ) from error
    scope = _run_directory(state, run_id)
    return [
        "run",
        "--config",
        str(config),
        "--algorithm",
        args["algorithm"],
        "--detach",
        "--headless",
        "--directory",
        str(scope),
        "--run-id",
        run_id,
        "--cost-usd-max",
        budget,
        *(["--experimental"] if args["algorithm"] in _EXPERIMENTAL else []),
    ]


def _preflight_arguments(launch: list[str]) -> list[str]:
    """The approved launch's ``hillclimb run`` as a $0 ``--dry-run``: same config, algorithm
    and cap; no detach, run directory or run ID (Hillclimb >= 0.2.1)."""
    config = launch[launch.index("--config") + 1]
    algorithm = launch[launch.index("--algorithm") + 1]
    budget = launch[launch.index("--cost-usd-max") + 1]
    return ["run", "--config", config, "--algorithm", algorithm, "--headless", "--dry-run",
            "--cost-usd-max", budget, *(["--experimental"] if "--experimental" in launch else [])]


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


def _invoke(arguments: list[str], stage: str, state: Path, *, mutates: bool) -> dict:
    executable = Path(sys.executable).parent / "hillclimb"
    try:
        process = subprocess.run(
            [str(executable), "--non-interactive", "--json", *arguments],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            cwd=state,
            env=os.environ | {"HILLCLIMB_HOME": str(state)},
            timeout=_TIMEOUT_SECONDS,
            check=False,
        )
    except FileNotFoundError as error:
        raise _refuse(
            "hillclimb_absent",
            stage,
            "Hillclimb executable is absent from the backend environment",
        ) from error
    except subprocess.TimeoutExpired as error:
        code = "hillclimb_outcome_in_doubt" if mutates else "hillclimb_timeout"
        raise _refuse(
            code, stage, "Hillclimb response exceeded the command deadline"
        ) from error
    except OSError as error:
        raise _refuse(
            "hillclimb_transport_unavailable",
            stage,
            f"Hillclimb process failed to start ({error.errno})",
        ) from error
    if len(process.stdout) > _MAX_FRAME_BYTES:
        raise _refuse(
            "hillclimb_reply_too_large",
            stage,
            "Hillclimb response exceeded the JSON budget",
        )
    raw = process.stdout if process.stdout or not process.returncode else process.stderr
    if len(raw) > _MAX_FRAME_BYTES:
        raise _refuse(
            "hillclimb_reply_too_large",
            stage,
            "Hillclimb response exceeded the JSON budget",
        )
    try:
        payload = json.loads(raw)
    except (UnicodeDecodeError, ValueError) as error:
        code = _EXIT_CODES.get(process.returncode, "hillclimb_invalid_reply")
        raise _refuse(
            code, stage, f"Hillclimb exited {process.returncode} without a JSON receipt"
        ) from error
    if not isinstance(payload, dict):
        raise _refuse(
            "hillclimb_invalid_reply", stage, "Expected a Hillclimb JSON receipt object"
        )
    if process.returncode:
        reported = payload.get("error", {})
        code = reported.get("code") if isinstance(reported, dict) else None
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
                else _EXIT_CODES.get(process.returncode, "hillclimb_command_failed")
            )
        raise _refuse(code, stage, _reported_cause(reported, process.returncode))
    return payload


def _reported_cause(reported: object, exit_code: int) -> str:
    """Hillclimb's own JSON ``error.cause``; the exit status only when it names none."""
    cause = reported.get("cause") if isinstance(reported, dict) else None
    if not isinstance(cause, str) or not cause.strip():
        return f"Hillclimb exited {exit_code}"
    return _UNPRINTABLE.sub("?", cause.strip())[:_CAUSE_CHARS]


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
    changed = _refuse(
        "hillclimb_snapshot_changed",
        "results",
        "Retained run changed while taking its snapshot",
    )
    too_large = _refuse(
        "hillclimb_snapshot_too_large",
        "results",
        "Retained run exceeded the snapshot budget",
    )

    def record(path: tuple[str, ...], metadata: os.stat_result) -> None:
        if len(inventory) >= _SNAPSHOT_ENTRIES or len(path) > _SNAPSHOT_DEPTH:
            raise too_large
        if monotonic() >= deadline:
            raise _refuse(
                "hillclimb_snapshot_timeout",
                "results",
                "Retained run snapshot deadline expired",
            )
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
                raise _refuse(
                    "hillclimb_snapshot_changed",
                    "results",
                    "Retained run changed while taking its snapshot",
                )
            result = _invoke(
                ["results", "--directory", str(copy), "--", run_id],
                "results",
                scratch,
                mutates=False,
            )
    except OSError as error:
        raise _refuse(
            "hillclimb_snapshot_unavailable",
            "results",
            "Could not copy the retained run to private scratch",
        ) from error
    summary = result.get("summary")
    if (
        result.get("schema_version") != "hillclimb.cli.results.v1"
        or result.get("run_id") != run_id
        or not isinstance(summary, dict)
        or summary.get("run_id") != run_id
        or not isinstance(summary.get("status"), str)
    ):
        raise _refuse(
            "hillclimb_invalid_reply",
            "results",
            "Hillclimb results did not bind the requested run",
        )
    if summary["status"] not in {"completed", "cancelled"}:
        raise _refuse(
            "hillclimb_results_unsettled",
            "results",
            "Retained results require a terminal run. Use follow for live status.",
        )
    # Native receipt paths refer to the temporary snapshot, which is already gone.
    # The installed plugin returns only the portable result, not private worker paths.
    return {key: value for key, value in result.items() if key != "receipt_paths"}


def dispatch(request: object) -> dict:
    """Run a headless command within the native backend runner's scoped state."""
    if (
        not isinstance(request, dict)
        or request.keys() != {"version", "pack", "verb", "arguments", "context"}
        or type(request["version"]) is not int
        or request["version"] != 1
        or request["pack"] != "hillclimb"
    ):
        raise _refuse(
            "hillclimb_request_invalid", "decode", "Invalid backend protocol envelope"
        )
    verb, args, context = request["verb"], request["arguments"], request["context"]
    if (
        not isinstance(verb, str)
        or verb not in _FIELDS
        or not isinstance(args, dict)
        or args.keys() != _FIELDS[verb]
    ):
        raise _refuse(
            "hillclimb_request_invalid",
            "decode",
            "Unknown verb or unexpected argument fields",
        )
    core_fields = {"state_dir", "effect_id"}
    valid_context = isinstance(context, dict) and (
        context.keys() == core_fields
        or (verb == "launch" and context.keys() == core_fields | {"reserved_run_id"})
        or (verb == "launch" and context.keys() == core_fields | {"reserved_run_id", "preflight"})
    )
    if not valid_context:
        raise _refuse(
            "hillclimb_context_invalid", "decode", "Native effect context is required"
        )
    directory, effect = context["state_dir"], context["effect_id"]
    if not isinstance(directory, str) or not Path(directory).is_absolute():
        raise _refuse(
            "hillclimb_context_invalid",
            "decode",
            "Native state directory must be absolute",
        )
    try:
        state = Path(directory).resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise _refuse(
            "hillclimb_context_invalid",
            "decode",
            "Native state directory is unavailable",
        ) from error
    mutates = verb in _MUTATIONS
    if mutates and (not isinstance(effect, str) or not effect or len(effect) > 256):
        raise _refuse(
            "hillclimb_approval_required",
            verb,
            "A committed native effect must authorize this action",
        )
    if not mutates and effect is not None:
        raise _refuse(
            "hillclimb_context_invalid",
            verb,
            "Read-only operations require an empty effect ID",
        )
    algorithm = args["algorithm"] if verb == "launch" else "gepa"
    if not isinstance(algorithm, str) or algorithm not in _OPTIMIZERS:
        raise _refuse(
            "hillclimb_algorithm_unshipped",
            "discover",
            "GEPA and AR are the supported release tracks; other releases are unannounced",
        )
    _version(algorithm)
    if verb == "launch":
        arguments = _launch_arguments(args, state, effect, reserved_run_id=context.get("reserved_run_id"))
        if "preflight" in context:
            if context["preflight"] is not True:
                raise _refuse("hillclimb_context_invalid", "decode", "preflight must be true")
            # SYN-6431: Hillclimb's own $0 checks (plan + daemon manifest compile), with no
            # grant, no daemon and no run, before the host mints the launch's grant.
            _invoke(_preflight_arguments(arguments), "preflight", state, mutates=False)
            return {"preflight": "passed"}
    else:
        command = "status" if verb == "follow" else verb
        identity = _run_id(args["run_id"])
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
    return _invoke(arguments, verb, state, mutates=mutates)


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
        result = {
            "error": {"code": error.code, "stage": error.stage, "cause": error.cause}
        }
    print(json.dumps({"version": 1, **result}, separators=(",", ":")))


if __name__ == "__main__":
    main()
