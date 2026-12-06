"""Build the Harbor panel from the shared Glyph Harbor bridge."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import stat
import time
from contextlib import ExitStack, contextmanager
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory

from synth_glyph.cli import project

from synth_code_plugins._sdk.contracts import Health

__all__ = ["follow", "read_board"]

_JOB_BYTES = 4 * 1024 * 1024
_TRIAL_BYTES = 256 * 1024
_MAX_ENTRIES = 4096
_MAX_RESULT_BYTES = 32 * 1024 * 1024
_MAX_TRIALS_VIEW = 32


@contextmanager
def _open_directory(path, *, parent=None):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _regular(directory: int, name: str):
    fd = os.open(
        name,
        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
        dir_fd=directory,
    )
    stream = os.fdopen(fd, "rb")
    if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
        stream.close()
        raise ValueError("Harbor output must be a regular file")
    return stream


def _bounded_read(stream, limit: int) -> bytes:
    if os.fstat(stream.fileno()).st_size > limit:
        raise ValueError("Harbor output exceeded its byte budget")
    raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("Harbor output exceeded its byte budget")
    return raw


def _snapshot(root: Path, target: Path) -> dict:
    with _open_directory(root) as directory:
        with _regular(directory, "result.json") as stream:
            job_raw = _bounded_read(stream, _JOB_BYTES)
        job = json.loads(job_raw)
        (target / "result.json").write_bytes(job_raw)
        total = len(job_raw)
        with os.scandir(directory) as entries:
            for index, entry in enumerate(entries):
                if index >= _MAX_ENTRIES:
                    raise ValueError("Harbor job exceeded its output directory bound")
                if not entry.is_dir(follow_symlinks=False):
                    continue
                try:
                    with _open_directory(entry.name, parent=directory) as trial:
                        for name in ("result.json", "config.json"):
                            try:
                                with _regular(trial, name) as stream:
                                    raw = _bounded_read(stream, _TRIAL_BYTES)
                            except FileNotFoundError:
                                continue
                            total += len(raw)
                            if total > _MAX_RESULT_BYTES:
                                raise ValueError("Harbor job exceeded its result byte budget")
                            target_trial = target / entry.name
                            target_trial.mkdir(exist_ok=True)
                            (target_trial / name).write_bytes(raw)
                except FileNotFoundError:
                    continue  # Harbor removed this trial directory during the snapshot.
    return job


def _native_projection(path: Path, output: Path, source_mode: int) -> dict:
    if stat.S_ISREG(source_mode):
        with (
            _open_directory(path.parent) as directory,
            _regular(directory, path.name) as producer,
        ):
            local = output / "shared.ndjson"
            local.write_bytes(_bounded_read(producer, _MAX_RESULT_BYTES))
        return project(local)

    with (
        _open_directory(path) as root,
        _open_directory("producers", parent=root) as producers,
        ExitStack() as retained_locks,
    ):
        destination = output / "producers"
        destination.mkdir()
        remaining = _MAX_RESULT_BYTES
        segments = 0
        with os.scandir(producers) as producer_dirs:
            for index, entry in enumerate(producer_dirs):
                if index >= _MAX_ENTRIES:
                    raise ValueError("Glyph producer directory exceeded its entry bound")
                with _open_directory(entry.name, parent=producers) as producer:
                    output_producer = destination / entry.name
                    output_producer.mkdir()
                    with os.scandir(producer) as files:
                        for file in files:
                            segments += 1
                            if segments > _MAX_ENTRIES:
                                raise ValueError("Glyph producer segments exceeded the entry bound")
                            if not file.name.endswith(".ndjson"):
                                continue
                            with _regular(producer, file.name) as stream:
                                try:
                                    fcntl.flock(stream.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
                                except BlockingIOError:
                                    live = True
                                else:
                                    live = False
                                wire = _bounded_read(stream, remaining)
                            retained = output_producer / file.name
                            retained.write_bytes(wire)
                            remaining -= len(wire)
                            if live:
                                handle = retained_locks.enter_context(retained.open("rb"))
                                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        return project(output)


def read_board(path: Path) -> dict:
    """Read a Harbor job directory or a shared Glyph run explicitly attributed to Harbor."""
    mode = path.lstat().st_mode
    with TemporaryDirectory(prefix="synth-harbor-fold-") as scratch:
        snapshot = Path(scratch)
        native = stat.S_ISREG(mode) or (stat.S_ISDIR(mode) and os.path.lexists(path / "producers"))
        if native:
            folded = _native_projection(path, snapshot, mode)
            run = folded["records"].get(folded["run_id"], {}).get("body", {})
            identity = run.get("harbor_job_id")
            glyph_run_id = folded["run_id"] if run.get("workload") == "containers" else None
            if identity is None:
                raise ValueError("Glyph run does not declare a Harbor job identity")
            board = folded["board"]
            complete = board["planned"] > 0 and board["ended"] == board["planned"]
        else:
            job = _snapshot(path, snapshot)
            folded = project(snapshot)
            identity = job["id"]
            glyph_run_id = None
            complete = bool(job.get("finished_at"))
            board = folded["board"]
    if not isinstance(identity, str) or not 0 < len(identity) <= 128:
        raise ValueError("Harbor result is missing a bounded job identity")
    records = folded["records"]
    values = {
        record["body"]["attempt"]: record["body"]["value"]
        for record in records.values()
        if record["kind"] == "judgment"
    }
    trials = []
    attempts = ((key, row) for key, row in records.items() if row["kind"] == "attempt")
    for key, row in islice(attempts, _MAX_TRIALS_VIEW):
        quantity = values.get(key, {})
        trials.append(
            {
                "id": key,
                "status": row["termination"] or row["execution"] or "unknown",
                "reward": quantity["value"] if quantity.get("kind") == "measured" else None,
            }
        )
    return {
        "job": path.name[:128],
        "harbor_job_id": identity,
        **({"glyph_run_id": glyph_run_id} if glyph_run_id is not None else {}),
        "status": "completed" if complete else "running",
        "completed": board["ended"],
        "total": board["planned"],
        "judged": board["judged"],
        "errored": board["termination"].get("error", 0),
        "trials": trials,
    }


def follow(source, endpoint):
    if not endpoint:
        raise ValueError("Harbor requires a retained job directory")
    path = Path(endpoint).absolute()
    previous = None
    health = Health.UNAVAILABLE
    while True:
        try:
            payload = read_board(path)
        except (FileNotFoundError, UnicodeDecodeError, json.JSONDecodeError):
            if health is not Health.IN_DOUBT:
                source.health(Health.IN_DOUBT)
                health = Health.IN_DOUBT
            time.sleep(1)
            continue
        if previous is None:
            source.bind_job(payload["harbor_job_id"], {"harbor_job_id": payload["harbor_job_id"]})
        elif previous["harbor_job_id"] != payload["harbor_job_id"]:
            raise ValueError("Harbor job identity changed while following its source")
        if health is not Health.CONNECTED:
            source.health(Health.CONNECTED)
            health = Health.CONNECTED
        if payload != previous:
            retained = source.gateway.send("source.snapshot", source=source.identity)
            latest = retained.get("facts", {}).get("state", {}).get("fact", {})
            if latest.get("payload") != payload:
                identity = json.dumps([latest.get("id"), payload], sort_keys=True).encode()
                source.fact(
                    f"{source.job_key}-{hashlib.sha256(identity).hexdigest()[:32]}", payload
                )
            source.update(payload)
            previous = payload
        if payload["status"] == "completed":
            return
        time.sleep(1)
