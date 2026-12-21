"""The detached worker that owns one approved command's lifetime (SYN-6712).

``python -I -m synth_code.command_supervisor <job root>`` runs ``job.json``'s confined argv in its
own process group with the job's literal environment, kills the whole group at the approved
timeout (``command_timeout``) or on SIGTERM
(lifecycle ``failed``, ending ``command_cancelled``, :func:`synth_code.command_launch.cancel`), and records ``exit.json``: ending, exit status, signal and
duration. stdout and stderr go to their own logs and to ``output.log``. Then it writes the terminal row of the job's
Glyph run (``glyph/``, run ``job.json["run_id"]``), as ``script_supervisor`` does for scripts: the
runtime follows that directory as the receipt's stream, so Core's ``finished``/``failed`` monitor
wakes it once with the ending, exit status and duration.
"""

from __future__ import annotations

import hashlib
import json
import os
import selectors
import signal
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from enum import StrEnum
from pathlib import Path
from typing import BinaryIO, Iterator
from uuid import UUID, uuid5

from .limits import LIMITS

__all__ = ("main", "supervise")

WORKLOAD = "command"
# exit.json ending -> Glyph lifecycle; a clean exit (status 0) is `completed`. A cancel is `failed`
# (ending/reason `command_cancelled`): the bridge reads `failed` as Failed, so Core's `failed`
# monitor wakes; a `cancelled` lifecycle without finalize would never end the stream.
_LIFECYCLE = {"exited": "failed", "signaled": "failed", "timeout": "failed", "cancelled": "failed",
              "output_too_large": "failed"}


class _Cancelled(Exception):
    """The owner or user cancelled the job: SIGTERM reached this supervisor."""


class _OutputTooLarge(Exception):
    """The supervised command filled its allotted output log."""


def _on_cancel(_signum: int, _frame: object) -> None:
    raise _Cancelled


def _kill_group(process: subprocess.Popen, grace_seconds: float) -> None:
    """TERM the whole group, then always KILL it after the grace: a child may outlive its leader."""
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        process.wait(timeout=grace_seconds)
    except subprocess.TimeoutExpired:
        pass
    else:
        time.sleep(0.1)
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()


def _collect_output(
    process: subprocess.Popen[bytes],
    output: BinaryIO,
    stdout: BinaryIO,
    stderr: BinaryIO,
    deadline: float,
    read_chunk_bytes: int,
    output_bytes_max: int,
) -> int:
    assert process.stdout is not None and process.stderr is not None
    written = 0
    with selectors.DefaultSelector() as streams:
        streams.register(process.stdout, selectors.EVENT_READ, stdout)
        streams.register(process.stderr, selectors.EVENT_READ, stderr)
        while streams.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(process.args, 0)
            for source, _ in streams.select(remaining):
                chunk = os.read(source.fd, read_chunk_bytes)
                if not chunk:
                    streams.unregister(source.fd)
                    continue
                room = output_bytes_max - written
                retained = chunk[:room]
                output.write(retained)
                source.data.write(retained)
                written += len(retained)
                if len(retained) != len(chunk):
                    raise _OutputTooLarge
    return process.wait(timeout=max(0.0, deadline - time.monotonic()))


def _open_log(path: Path) -> BinaryIO:
    """Keep the owner's raw command output private."""
    return open(path, "ab", buffering=0, opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW, 0o600))


_OPEN_ENTRY = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
_OPEN_DIRECTORY = _OPEN_ENTRY | os.O_DIRECTORY


class _InventoryIncomplete(Exception):
    """The supervisor cannot attest a complete bounded file inventory."""


@contextmanager
def _open_directory(path: Path) -> Iterator[int]:
    fd = os.open("/", _OPEN_DIRECTORY)
    try:
        for part in path.parts[1:]:
            child = os.open(part, _OPEN_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _stamp(entry: os.stat_result) -> tuple[int, int, int, int, int]:
    return (entry.st_dev, entry.st_ino, entry.st_ctime_ns, entry.st_mtime_ns, entry.st_size)


def _inventory(writes: list[str]) -> dict[Path, tuple[int, int, int, int, int]]:
    found = {}
    entries = 0

    def visit(parent: int, name: str, path: Path, depth: int) -> None:
        nonlocal entries
        entries += 1
        if (
            entries > LIMITS.command_inventory_entries_max
            or depth > LIMITS.command_inventory_depth_max
        ):
            raise _InventoryIncomplete("entry_limit")
        try:
            entry = os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            if depth == 0:
                return
            raise _InventoryIncomplete("path_changed") from None
        if stat.S_ISREG(entry.st_mode):
            found[path] = _stamp(entry)
        elif stat.S_ISDIR(entry.st_mode):
            child = os.open(name, _OPEN_DIRECTORY, dir_fd=parent)
            try:
                with os.scandir(child) as names:
                    for item in names:
                        visit(child, item.name, path / item.name, depth + 1)
            finally:
                os.close(child)

    for path in sorted({Path(write) for write in writes}):
        if not path.is_absolute() or path == Path("/") or ".." in path.parts:
            raise _InventoryIncomplete("path_unavailable")
        try:
            with _open_directory(path.parent) as parent:
                try:
                    visit(parent, path.name, path, 0)
                except FileNotFoundError:
                    raise _InventoryIncomplete("path_changed") from None
        except FileNotFoundError:
            # A missing approved ancestor is empty; nested traversal failures are explicit.
            continue
    return found


def _digest(path: Path, expected: tuple[int, int, int, int, int], chunk_bytes: int) -> str:
    with _open_directory(path.parent) as parent:
        fd = os.open(path.name, _OPEN_ENTRY, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            entry = os.fstat(stream.fileno())
            if not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1 or _stamp(entry) != expected:
                raise _InventoryIncomplete("path_changed")
            remaining = expected[-1]
            sha256 = hashlib.sha256()
            while remaining:
                data = stream.read(min(remaining, chunk_bytes))
                if not data:
                    raise _InventoryIncomplete("path_changed")
                sha256.update(data)
                remaining -= len(data)
            if _stamp(os.fstat(stream.fileno())) != expected:
                raise _InventoryIncomplete("path_changed")
            return sha256.hexdigest()


def _baseline(writes: list[str]) -> tuple[dict | None, str | None]:
    try:
        return _inventory(writes), None
    except _InventoryIncomplete as error:
        return None, str(error)
    except OSError:
        return None, "path_unavailable"


class _ManifestLimit(StrEnum):
    FILES = "file_limit"
    BYTES = "byte_limit"


def _select_files(
    changed: list[Path], after: dict, remaining_bytes: int,
) -> tuple[list[Path], _ManifestLimit | None]:
    """Prefer shallow results over nested traces when inventory exceeds a bound."""
    selected = []
    limit = None
    for path in sorted(changed, key=lambda item: (len(item.parts), item)):
        if len(selected) == LIMITS.command_result_files_max:
            limit = _ManifestLimit.FILES
            break
        size = after[path][-1]
        if size > remaining_bytes:
            limit = _ManifestLimit.BYTES
            continue
        selected.append(path)
        remaining_bytes -= size
    return sorted(selected), limit


def _file_manifest(job: dict, before: dict | None, cause: str | None) -> dict:
    result = {"status": "incomplete", "reason": cause, "files": [], "omitted": None}
    if before is None:
        return result
    try:
        after = _inventory(job.get("writes", []))
        changed = [path for path, stamp in after.items() if before.get(path) != stamp]
        result["omitted"] = len(changed)
        selected, limit = _select_files(changed, after, job["output_bytes_max"])
        for path in selected:
            # An escaped surrogate cannot be read back by serde_json.
            try:
                str(path).encode("utf-8")
            except UnicodeEncodeError:
                raise _InventoryIncomplete("path_unavailable") from None
        files = [
            {"path": str(path), "bytes": after[path][-1],
             "sha256": _digest(path, after[path], job["read_chunk_bytes"])}
            for path in selected
        ]
    except _InventoryIncomplete as error:
        result["reason"] = str(error)
    except OSError:
        result["reason"] = "path_unavailable"
    else:
        result.update(reason=limit, files=files, omitted=len(changed) - len(files))
        if limit is None:
            result["status"] = "complete"
    return result


def supervise(root: Path) -> dict:
    job = json.loads((root / "job.json").read_text(encoding="utf-8"))
    before, inventory_cause = _baseline(job.get("writes", []))
    began = time.monotonic()
    grace_seconds = job["stop_grace_seconds"]
    signal.signal(signal.SIGTERM, _on_cancel)
    with (
        _open_log(root / "output.log") as log,
        _open_log(root / "stdout.log") as stdout,
        _open_log(root / "stderr.log") as stderr,
    ):
        child_env = {k: v for k, v in job["env"].items() if k != "OSC7577_TOKEN"}
        process = subprocess.Popen(job["argv"], cwd=job["cwd"], env=child_env, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        try:
            (root / "command.pid").write_text(str(process.pid), encoding="utf-8")
            status = _collect_output(process, log, stdout, stderr, began + job["timeout_seconds"],
                                     job["read_chunk_bytes"], job["output_bytes_max"])
            ending, code = ("exited", None) if status >= 0 else ("signaled", f"command_signal_{-status}")
        except subprocess.TimeoutExpired:
            _kill_group(process, grace_seconds)
            status, ending, code = process.returncode, "timeout", "command_timeout"
        except _Cancelled:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            _kill_group(process, grace_seconds)
            status, ending, code = process.returncode, "cancelled", "command_cancelled"
        except _OutputTooLarge:
            _kill_group(process, grace_seconds)
            status, ending, code = process.returncode, "output_too_large", "command_output_too_large"
        except OSError:
            _kill_group(process, grace_seconds)
            raise
        finally:
            if process.stdout is not None:
                process.stdout.close()
            if process.stderr is not None:
                process.stderr.close()
    exit_record = {"ending": ending, "status": status, "code": code,
                   "duration_ms": int((time.monotonic() - began) * 1000)}
    exit_record["file_manifest"] = _file_manifest(job, before, inventory_cause)
    staged = root / "exit.json.tmp"
    staged.write_text(json.dumps(exit_record), encoding="utf-8")
    staged.replace(root / "exit.json")
    try:
        close_run(root / "glyph", UUID(job["run_id"]), exit_record)
    except (OSError, ValueError) as error:  # exit.json stands; the wake is lost, not the record.
        print(f"command_glyph_close_failed stage=close cause={type(error).__name__}: {error}", file=sys.stderr)
    return exit_record


def close_run(glyph: Path, run: UUID, exit_record: dict) -> str:
    """Write the run's terminal row (and ``finalize`` on success); return the lifecycle written."""
    from synth_glyph import Writer

    clean = exit_record["ending"] == "exited" and exit_record["status"] == 0
    lifecycle = "completed" if clean else _LIFECYCLE[exit_record["ending"]]
    # ending: `completed` (any exit status), or command_timeout / command_cancelled / command_signal_N.
    ending = exit_record["code"] or "completed"
    body = {"lifecycle": lifecycle, "ending": ending, "exit_status": exit_record["status"],
            "duration_ms": exit_record["duration_ms"], "closed_by": "worker"}
    if not clean:
        body["reason"] = exit_record["code"] or f"command_exit_{exit_record['status']}"
    writer = Writer(glyph, run, producer_id=uuid5(run, "command-supervisor"))
    try:
        writer.emit(run, f"{WORKLOAD}:progress", body)
        if clean:
            writer.finalize(run, {"finality": "sealed"})
    finally:
        writer.__exit__(None, None, None)
    return lifecycle


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        raise ValueError("usage: command_supervisor <job root>")
    supervise(Path(argv[0]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
