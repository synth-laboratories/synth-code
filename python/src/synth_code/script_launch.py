"""Start an owner-approved, agent-written Python script as a confined background job (SYN-6629).

Delivery of ``script_launch`` calls :func:`start` after the runtime verified Core's proposal and
the owner's approval. It snapshots the approved bytes (each SHA-256 checked as it is copied),
resolves the approved credentials by name, and starts :mod:`synth_code.script_supervisor`
detached. The launcher owns the run identity: the Glyph directory, the stream id
``<name>-<operation[:12]>`` and the run id are derived from the dispatch operation, never chosen
by the script. Credential values travel by pipe and stay in process memory: the receipt, job file,
process environments, logs and Glyph rows never carry them.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from uuid import NAMESPACE_URL, UUID, uuid5

from synth_code_plugins._sdk.backend_process import BackendRefused

from . import credential_pipe
from .command_network import CommandNetwork, Reach, refusal

# The env names live beside the producer that adopts them (glyph_progress ships in both editions).
from .glyph_progress import GLYPH_DIR_ENV, OUTPUT_DIR_ENV, RUN_ENV
from .limits import LIMITS
from .off_limits import OffLimits, OffLimitsUnreadable
from .project_rules import Network, ProjectRules, RulesUnreadable, rules_of

__all__ = (
    "GLYPH_DIR_ENV",
    "OUTPUT_DIR_ENV",
    "RUN_ENV",
    "Launch",
    "dotenv_names",
    "dotenv_values",
    "run_id",
    "start",
    "stream_id",
)

JOB_SCHEMA = "synth-code.script-job.v2"
_STAGE = "launch"
_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_CREDENTIAL = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
_DOTENV_LINE = re.compile(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)")
# Process plumbing, never a secret: refusing these keeps a launch from re-pointing the child.
_SYSTEM_NAMES = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "PWD", "OLDPWD", "TMPDIR", "TEMP", "TMP", "TERM",
    "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "TZ", "DISPLAY", "EDITOR", "VISUAL", "PAGER", "SSH_AUTH_SOCK",
})
_RESERVED_PREFIXES = ("SYNTH_CODE_", "PYTHON", "LD_", "DYLD_", "LC_", "XDG_")
_FIELDS = {"name", "script", "script_sha256", "inputs", "timeout_seconds", "network", "credentials", "packages"}


# Isolated Python ignores the dev launcher's PYTHONPATH. Use the running package's roots.
_SUPERVISOR_BOOTSTRAP = """import runpy, sys
sys.path[0:0] = sys.argv[1:-1]
sys.argv = ["synth_code.script_supervisor", sys.argv[-1]]
runpy.run_module("synth_code.script_supervisor", run_name="__main__", alter_sys=True)
"""


def stream_id(name: str, operation: str) -> str:
    """The Glyph stream one launch registers: unique per dispatch operation."""
    return f"{name}-{operation[:12]}"


def run_id(operation: str) -> UUID:
    """The Glyph run the launched script (and its worker) write."""
    return uuid5(NAMESPACE_URL, "synth-code/script/" + operation)


def _refuse(code: str, cause: str) -> BackendRefused:
    return BackendRefused(code, _STAGE, cause)


def _relative(path: object) -> PurePosixPath:
    if not isinstance(path, str) or not path or "\\" in path or "\x00" in path:
        raise _refuse("script_path_invalid", "workspace_relative_path_required")
    parsed = PurePosixPath(path)
    if parsed.is_absolute() or any(part in ("", ".", "..") for part in path.split("/")):
        raise _refuse("script_path_invalid", f"workspace_relative_path_required:{path}")
    return parsed


def credential_name_refusal(name: object) -> str | None:
    """The refusal code for a credential name, or None when it is admitted."""
    if not isinstance(name, str) or not _CREDENTIAL.fullmatch(name):
        return "credential_name_invalid"
    if name in _SYSTEM_NAMES or name.startswith(_RESERVED_PREFIXES):
        return "credential_name_refused"
    return None


@dataclass(frozen=True, slots=True)
class Credential:
    name: str
    source: str  # "env" or "dotenv"
    path: Path | None

    def label(self) -> str:
        return "env" if self.path is None else f"dotenv {self.path}"


@dataclass(frozen=True, slots=True)
class Launch:
    name: str
    script: PurePosixPath
    script_sha256: str
    inputs: tuple[tuple[PurePosixPath, str], ...]
    timeout_seconds: int
    network: bool
    credentials: tuple[Credential, ...]
    packages: tuple[str, ...]

    @classmethod
    def parse(cls, arguments: Mapping[str, object]) -> Launch:
        if set(arguments) != _FIELDS:
            raise _refuse("script_arguments_invalid", "exact_fields_required")
        name = arguments["name"]
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            raise _refuse("script_arguments_invalid", "name_pattern")
        script = _relative(arguments["script"])
        if script.suffix != ".py":
            raise _refuse("script_arguments_invalid", "script_py_required")
        digest = arguments["script_sha256"]
        if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
            raise _refuse("script_arguments_invalid", "script_sha256")
        raw_inputs = arguments["inputs"]
        if not isinstance(raw_inputs, list) or len(raw_inputs) > LIMITS.script_launch_inputs_max:
            raise _refuse("script_arguments_invalid", "inputs_count")
        inputs = []
        for entry in raw_inputs:
            if not isinstance(entry, dict) or set(entry) != {"path", "sha256"}:
                raise _refuse("script_arguments_invalid", "input_fields")
            if not isinstance(entry["sha256"], str) or not _DIGEST.fullmatch(entry["sha256"]):
                raise _refuse("script_arguments_invalid", "input_sha256")
            inputs.append((_relative(entry["path"]), entry["sha256"]))
        paths = [script, *(path for path, _ in inputs)]
        if len(set(paths)) != len(paths):
            raise _refuse("script_arguments_invalid", "duplicate_path")
        timeout = arguments["timeout_seconds"]
        if type(timeout) is not int or not 1 <= timeout <= LIMITS.script_launch_timeout_seconds_max:
            raise _refuse("script_arguments_invalid", "timeout_seconds")
        network = arguments["network"]
        if type(network) is not bool:
            raise _refuse("script_arguments_invalid", "network")
        return cls(name, script, digest, tuple(inputs), timeout, network,
                   _credentials(arguments["credentials"]), _packages(arguments["packages"]))


def _packages(raw: object) -> tuple[str, ...]:
    """Admitted pins only: a URL, path, extra, marker or flag never reaches uv or pip."""
    from .script_sandbox import requirement_refusal

    if not isinstance(raw, list) or len(raw) > LIMITS.script_launch_packages_max:
        raise _refuse("script_arguments_invalid", "packages_count")
    for requirement in raw:
        if (cause := requirement_refusal(requirement)) is not None:
            raise _refuse("script_arguments_invalid", cause)
    if len(set(raw)) != len(raw):
        raise _refuse("script_arguments_invalid", "duplicate_package")
    return tuple(raw)


def _credentials(raw: object) -> tuple[Credential, ...]:
    if not isinstance(raw, list) or len(raw) > LIMITS.script_launch_credentials_max:
        raise _refuse("script_arguments_invalid", "credentials_count")
    parsed = []
    for entry in raw:
        if not isinstance(entry, dict) or set(entry) != {"name", "source"} or not isinstance(entry["source"], dict):
            raise _refuse("script_arguments_invalid", "credential_fields")
        name, source = entry["name"], entry["source"]
        if (code := credential_name_refusal(name)) is not None:
            raise _refuse(code, str(name) if code == "credential_name_refused" else "credential_name_pattern")
        match source:
            case {"type": "env"}:
                parsed.append(Credential(name, "env", None))
            case {"type": "dotenv", "path": str(path)} if Path(path).is_absolute():
                parsed.append(Credential(name, "dotenv", Path(path)))
            case _:
                raise _refuse("script_arguments_invalid", "credential_source")
    if len({credential.name for credential in parsed}) != len(parsed):
        raise _refuse("script_arguments_invalid", "duplicate_credential")
    return tuple(parsed)


def _parse_dotenv(path: Path) -> dict[str, str]:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("dotenv_not_regular")
        data = stream.read(LIMITS.script_launch_dotenv_bytes_max + 1)
    if len(data) > LIMITS.script_launch_dotenv_bytes_max:
        raise ValueError("dotenv_too_large")
    values = {}
    for line in data.decode("utf-8", "replace").splitlines():
        if line.lstrip().startswith("#") or (match := _DOTENV_LINE.fullmatch(line)) is None:
            continue
        value = match[2].strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[match[1]] = value
    return values


def dotenv_names(path: Path) -> list[str]:
    """The variable names one dotenv file defines, sorted; never their values."""
    return sorted(_parse_dotenv(path))


def dotenv_values(path: Path) -> dict[str, str]:
    return _parse_dotenv(path)


def _resolve(credentials: tuple[Credential, ...], environ: Mapping[str, str]) -> dict[str, str]:
    resolved: dict[str, str] = {}
    files: dict[Path, dict[str, str]] = {}
    for credential in credentials:
        if credential.path is None:
            value = environ.get(credential.name)
        else:
            if credential.path not in files:
                try:
                    files[credential.path] = _parse_dotenv(credential.path)
                except (OSError, ValueError):
                    files[credential.path] = {}
            value = files[credential.path].get(credential.name)
        if not value:
            raise _refuse("credential_missing", f"{credential.name} from {credential.label()}")
        resolved[credential.name] = value
    return resolved


def _read(path: Path, maximum: int) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode):
            raise _refuse("script_input_invalid", "regular_file_required")
        data = stream.read(maximum + 1)
    if len(data) > maximum:
        raise _refuse("script_input_too_large", str(path.name))
    return data


def _snapshot(workspace: Path, launch: Launch, snapshot: Path) -> None:
    """Copy each approved file once: read, hash those bytes, write those bytes."""
    snapshot.mkdir(mode=0o700)
    try:
        closed = OffLimits.here(workspace)
    except OffLimitsUnreadable as error:
        raise _refuse("script_input_invalid", "off_limits_list_unreadable") from error
    total = 0
    for relative, digest in ((launch.script, launch.script_sha256), *launch.inputs):
        source = workspace
        for part in relative.parts:
            source = source / part
            if source.is_symlink():
                raise _refuse("script_input_invalid", f"symlink_refused:{relative}")
        if (why := closed.why(source)) is not None:
            raise _refuse("script_input_invalid", f"off_limits:{relative} is {why}")
        try:
            data = _read(source, LIMITS.script_launch_file_bytes_max)
        except OSError as error:
            raise _refuse("script_input_invalid", f"{type(error).__name__}:{relative}") from error
        total += len(data)
        if total > LIMITS.script_launch_snapshot_bytes_max:
            raise _refuse("script_input_too_large", "snapshot_total")
        if hashlib.sha256(data).hexdigest() != digest:
            raise _refuse("script_input_revision_changed", str(relative))
        target = snapshot.joinpath(*relative.parts)
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with target.open("xb") as stream:
            stream.write(data)
        target.chmod(0o400)


def _source(credential: Credential) -> dict:
    if credential.path is None:
        return {"type": "env"}
    return {"type": "dotenv", "path": str(credential.path)}


def _rules(workspace: Path) -> ProjectRules:
    try:
        return rules_of(workspace)
    except RulesUnreadable as error:
        raise _refuse("project_rules_unreadable", str(error)) from error


def _obey(rules: ProjectRules, launch: Launch, workspace: Path) -> None:
    """Refuse what the person's rule for the project closes. Packages come over the network."""
    if rules.network is Network.NONE and (launch.network or launch.packages):
        raise _refuse("script_network_closed", "network" if launch.network else "packages")
    outside = [credential.path for credential in launch.credentials if rules.project_only and credential.path is not None
               and not credential.path.resolve().is_relative_to(workspace.resolve())]
    if outside:
        raise _refuse("script_input_invalid", f"off_limits:{outside[0]}")


def require_person(workspace: Path, arguments: Mapping[str, object], *, by_person: bool) -> None:
    """Where the network needs the person's own yes, no mode and no standing approval gives it."""
    launch = Launch.parse(arguments)
    if not launch.network and not launch.packages:
        return
    reach = _rules(workspace).network.reach
    if reach is not None and refusal(CommandNetwork.ON, reach, person=by_person) is not None:  # No script has the listed sites alone.
        raise _refuse("script_network_needs_person" if reach is not Reach.NONE else "script_network_closed",
                      "network" if launch.network else "packages")


def _write_json_atomic(path: Path, payload: object) -> None:
    descriptor, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp_name)
        raise


def start(workspace: Path, arguments: Mapping[str, object], root: Path, operation: str, *,
          environ: Mapping[str, str], env_cache: Path | None = None) -> dict:
    """Snapshot, resolve credentials and start the detached worker; return the started receipt.

    ROOT is the dispatch's exclusive retained effect directory. ENVIRON is where ``env``
    credentials resolve (the daemon environment, passed explicitly). ENV_CACHE is where package
    environments are cached (default: the configured first-party plugin environment root).
    """
    if not _DIGEST.fullmatch(operation):
        raise _refuse("script_arguments_invalid", "operation")
    launch = Launch.parse(arguments)
    from .script_sandbox import (
        Confinement,
        builder,
        command,
        default_env_cache,
        host_import_roots,
        package_env,
    )

    _obey(_rules(workspace), launch, workspace)
    tool = None
    env = None
    if launch.packages:
        try:
            tool = builder()
        except ValueError as error:
            raise _refuse("script_env_unavailable", "uv_or_python_venv_required") from error
        cache = env_cache if env_cache is not None else default_env_cache()
        cache.mkdir(mode=0o700, parents=True, exist_ok=True)
        env = package_env(launch.packages, cache.resolve(strict=True))
    _snapshot(workspace, launch, root / "snapshot")
    credentials = _resolve(launch.credentials, environ)
    glyph = root / "glyph"
    glyph.mkdir(mode=0o700)
    output = root / "output"
    output.mkdir(mode=0o700)
    stream = stream_id(launch.name, operation)
    run = run_id(operation)
    confinement = Confinement(snapshot=(root / "snapshot").resolve(), glyph=glyph.resolve(),
                              output=output.resolve(), script=str(launch.script),
                              timeout_seconds=launch.timeout_seconds, network=launch.network,
                              env=env.root if env is not None else None)
    try:
        argv = command(confinement, env.python if env is not None else Path(sys.executable).absolute())
    except ValueError as error:
        raise _refuse(str(error), "host_confinement_required") from error
    job = {
        "schema": JOB_SCHEMA,
        "operation": operation, "stream": stream, "run_id": str(run),
        "glyph": str(confinement.glyph), "output": str(confinement.output),
        "snapshot": str(confinement.snapshot),
        "timeout_seconds": launch.timeout_seconds, "network": launch.network,
        "credentials": [{"name": c.name, "source": _source(c)} for c in launch.credentials],
        "packages": list(launch.packages),
        "env": None if env is None else {"key": env.key, "root": str(env.root),
                                         "requirements": list(env.requirements)},
        "builder": None if tool is None else {"kind": tool.kind, "executable": str(tool.executable)},
        "argv": argv,
    }
    _write_json_atomic(root / "job.json", job)
    with (root / "worker.log").open("ab") as log:
        worker = subprocess.Popen(
            [sys.executable, "-I", "-B", "-c", _SUPERVISOR_BOOTSTRAP,
             *map(str, host_import_roots()), str(root)],
            stdin=subprocess.PIPE, stdout=log, stderr=log, cwd=root,
            env={"LC_ALL": "C"}, start_new_session=True,
        )
    try:
        credential_pipe.send(worker, credentials)
    except BrokenPipeError as error:
        raise _refuse("script_worker_unavailable", "worker_ended_before_credentials") from error
    # The runtime stays up while this worker lives and exit.json is absent (SYN-6658).
    pending = root / "worker.pid.tmp"
    pending.write_text(str(worker.pid), encoding="utf-8")
    pending.replace(root / "worker.pid")
    return {"status": "started", "job": operation, "stream": stream,
            "window_ms": LIMITS.script_launch_window_ms, "run_id": str(run)}
