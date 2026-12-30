"""Run an owner-approved training evaluator against an immutable input snapshot."""

from __future__ import annotations

import hashlib
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

from synth_code_plugins._sdk.backend_process import BackendRefused

from . import bubblewrap, bubblewrap_filter
from .limits import LIMITS
from .process_group import signal_group
from .seatbelt import HOMEBREW_LIBRARIES

_INPUTS = (("evaluate.py", "evaluator_sha256"), ("policy.py", "policy_sha256"), ("task.json", "task_sha256"))
_MAC_PROFILE = """(version 1)
(deny default)
(allow process-fork process-exec)
(allow sysctl-read)
(allow file-read* (subpath "/System") (subpath "/usr/lib")
  (subpath (param "python")) (subpath (param "snapshot"))
  (literal "/") (literal "/dev/null") (literal "/dev/urandom"))
(allow file-read-metadata)
"""
_BOOTSTRAP = """import resource, runpy, sys
resource.setrlimit(resource.RLIMIT_FSIZE, (8192, 8192))
resource.setrlimit(resource.RLIMIT_CPU, (25, 25))
sys.argv = ["evaluate.py", "--split", sys.argv[1]]
runpy.run_path("evaluate.py", run_name="__main__")
"""


def _read(path: Path, maximum: int) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > maximum:
            raise ValueError("evaluator_input_type_or_size")
        data = stream.read(maximum + 1)
        if len(data) > maximum:
            raise ValueError("evaluator_input_grew")
        return data


def _command(snapshot: Path, split: str) -> list[str]:
    python = Path(sys.executable).resolve(strict=True)
    prefix = Path(sys.base_prefix).resolve(strict=True)
    snapshot_real = snapshot.resolve()
    entrypoint = [str(python), "-I", "-S", "-B", "-c", _BOOTSTRAP, split]
    if sys.platform == "darwin":
        return ["/usr/bin/sandbox-exec", "-D", f"python={prefix}", "-D", f"snapshot={snapshot_real}",
                "-p", _MAC_PROFILE + HOMEBREW_LIBRARIES, *entrypoint]
    if sys.platform == "linux":
        command = [bubblewrap.require(), "--unshare-all", "--die-with-parent", "--cap-drop", "ALL",
                   "--dev", "/dev", "--proc", "/proc", "--ro-bind", str(snapshot_real), "/eval",
                   "--chdir", "/eval", "--clearenv", "--setenv", "LC_ALL", "C"]
        system = ("/usr", "/bin", "/lib", "/lib64")
        for path in system:
            if Path(path).exists():
                command.extend(("--ro-bind", path, path))
        if not any(prefix.is_relative_to(path) for path in system):
            command.extend(("--ro-bind", str(prefix), str(prefix)))
        return bubblewrap_filter.closed([*command, "--", *entrypoint])
    raise ValueError("evaluator_sandbox_platform_unsupported")


def run_evaluator(workspace: Path, arguments: dict, receipt_root: Path, *,
                  owner_grader: Path | None = None, owner_heldout: bool = False,
                  comparison_split: tuple[str, tuple[int, ...]] | None = None,
                  baseline: bool = False) -> dict:
    """Copy the approved inputs and execute them with filesystem and network isolation."""
    try:
        snapshot = receipt_root / "inputs"
        snapshot.mkdir(mode=0o700)
        for filename, field in _INPUTS:
            source = "baseline.py" if baseline and filename == "policy.py" else filename
            contents = _read(workspace / source, LIMITS.workspace_evaluator_input_bytes_max)
            if hashlib.sha256(contents).hexdigest() != arguments[field]:
                raise ValueError(f"evaluator_input_revision_changed:{filename}")
            if filename == "task.json" and not owner_heldout:
                task = json.loads(contents)
                if not isinstance(task, dict):
                    raise ValueError("evaluator_task_not_object")
                seeds = task.get("seeds")
                if comparison_split is not None:
                    role, approved_seeds = comparison_split
                    if not isinstance(seeds, dict) or set(seeds) != {"train"}:
                        raise ValueError("comparison_task_requires_training_seeds_only")
                    training = seeds["train"]
                    if role == "train" and (
                        not isinstance(training, list)
                        or any(type(seed) is not int for seed in training)
                        or sorted(training) != list(approved_seeds)
                    ):
                        raise ValueError("comparison_training_seeds_changed")
                    task["seeds"] = {role: approved_seeds}
                elif isinstance(seeds, dict):
                    seeds.pop("heldout", None)
                contents = json.dumps(task, allow_nan=False).encode()
            (snapshot / filename).write_bytes(contents)
        grader = owner_grader if owner_heldout else os.environ.get("SYNTH_CODE_WORKSPACE_GRADER")
        if comparison_split is not None:
            grader = None
        if grader:
            # The daemon operator supplies this dependency; model arguments carry no executable paths.
            source = Path(grader)
            if not source.is_absolute():
                raise ValueError("evaluator_grader_path_not_absolute")
            target = snapshot / "grader" / "scenario"
            target.parent.mkdir(mode=0o700)
            target.write_bytes(_read(source, LIMITS.workspace_evaluator_grader_bytes_max))
            target.chmod(0o500)
        split = "both" if owner_heldout else "train"
        if comparison_split is not None:
            split = comparison_split[0]
        snapshot_real = snapshot.resolve()
        with tempfile.TemporaryFile(dir=receipt_root) as output, tempfile.TemporaryFile(dir=receipt_root) as errors:
            with subprocess.Popen(_command(snapshot_real, split), cwd=snapshot_real, env={"LC_ALL": "C"},
                                  stdin=subprocess.DEVNULL, stdout=output, stderr=errors, start_new_session=comparison_split is None) as process:
                try:
                    status = process.wait(timeout=LIMITS.workspace_evaluator_timeout_seconds)
                except subprocess.TimeoutExpired:
                    if comparison_split is None:
                        signal_group(process.pid, signal.SIGKILL)
                    else:
                        process.kill()
                    raise ValueError("evaluator_timeout") from None
            output.seek(0)
            data = output.read(LIMITS.workspace_evaluator_output_bytes_max + 1)
            if status != 0:
                errors.seek(max(0, errors.tell() - 512))
                # The last line names the failure (a traceback ends with the exception); core and the
                # TUI show one line of it (lane:refusecause; the runtime bounds it again).
                lines = errors.read(512).decode(errors="replace").strip().splitlines()
                raise ValueError(f"evaluator_exit_{status}: {lines[-1].strip() if lines else 'no stderr'}")
            if len(data) > LIMITS.workspace_evaluator_output_bytes_max:
                raise ValueError("evaluator_output_too_large")
            result = json.loads(data)
            if not isinstance(result, dict) or not isinstance(result.get("train" if owner_heldout else split), dict):
                raise ValueError("evaluator_training_result_missing")  # noqa: TRY004 - a malformed payload is a ValueError the except below maps to its typed refusal
        if owner_heldout:
            if not isinstance(result.get("heldout"), dict):
                raise ValueError("evaluator_heldout_result_missing")
            return result
        return {"policy_sha256": arguments["policy_sha256"], "split": split, "result": result[split]}
    except (OSError, ValueError) as error:
        raise BackendRefused("workspace_evaluator_refused", "evaluate", str(error)) from error
