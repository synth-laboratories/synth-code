"""Build the Harbor panel from the shared Glyph Harbor bridge."""

from __future__ import annotations

import fcntl
import json
import os
import stat
import time
from contextlib import ExitStack
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory

from synth_code.harbor_source import _validate_max_polls, pin_trial_board, publish_state
from synth_glyph.cli import project

from synth_code_plugins._sdk.backend_process import BackendRefused
from synth_code_plugins._sdk.contracts import Health

from synth_code_plugins.harbor.evidence import (
    MAX_PUBLIC_CHECKS_READ,
    _read_root_launch_cost,
    bounded_read,
    fit_payload_budget,
    in_doubt_board,
    open_directory,
    open_regular,
    read_launch_cost,
    read_suite_file_digest,
    read_trial_evidence,
)
from synth_code_plugins.harbor.states import (
    classify_job_status,
    read_directory_stop_marker,
)

__all__ = ["MAX_PUBLIC_CHECKS_READ", "follow", "read_board"]

_STOPPED_TRIAL_STATUSES = frozenset({"interrupted", "cancelled", "stopped"})
_NON_TERMINAL_TRIAL_STATUSES = frozenset({"running", "pending", "queued", "unknown"})
_JOB_RECEIPT_ONLY_KEYS = frozenset({"job_name", "n_total_trials"})
_TRIAL_RECEIPT_KEYS = frozenset(
    {"task_name", "verifier_result", "agent_info", "agent_result", "agent_execution"}
)
_GRADED_DISPOSITIONS = frozenset({None, "measured", "multi_score"})

_JOB_BYTES = 4 * 1024 * 1024
_TRIAL_BYTES = 256 * 1024
_MAX_ENTRIES = 4096
_MAX_RESULT_BYTES = 32 * 1024 * 1024
_MAX_TRIALS_VIEW = 32
_V1_PAYLOAD_KEYS = frozenset(
    {"job", "harbor_job_id", "glyph_run_id", "status", "completed", "total", "judged", "counts", "errored", "trials", "logs"}
)
_open_directory = open_directory
_regular = open_regular
_bounded_read = bounded_read


class RetainedEvidenceRefused(BackendRefused):
    """A verification refusal with the job identity read in the same directory snapshot."""

    def __init__(self, error: BackendRefused, job_id: str):
        super().__init__(error.code, error.stage, error.cause, error.detail, error.next_action)
        self.job_id = job_id


def _is_nested_job_receipt(raw: bytes, job_id: str) -> bool:
    """Return True when a nested result.json matches a Harbor job receipt envelope, not a trial."""
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    if not isinstance(parsed, dict):
        return False
    trial_name = parsed.get("trial_name")
    if isinstance(trial_name, str) and trial_name.strip():
        return False
    if any(key in parsed for key in _JOB_RECEIPT_ONLY_KEYS):
        return True
    if any(key in parsed for key in _TRIAL_RECEIPT_KEYS):
        return False
    return "stats" in parsed or parsed.get("id") == job_id


def _normalize_glyph_trial_result(raw: bytes) -> bytes:
    """Supply exception_type on the scratch copy when a receipt uses Harbor's short type key."""
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return raw
    if not isinstance(parsed, dict):
        return raw
    exc = parsed.get("exception_info")
    if isinstance(exc, dict) and "exception_type" not in exc and exc:
        patched = dict(parsed, exception_info=dict(exc, exception_type=str(exc.get("type") or "UnknownError")))
        return json.dumps(patched).encode("utf-8")
    return raw


def _snapshot(
    root: Path,
    target: Path,
    *,
    suite_override: tuple[str, str] | None = None,
    launch_cost_override: dict | None = None,
    max_public_checks: int = MAX_PUBLIC_CHECKS_READ,
) -> tuple[dict, list[tuple[str, dict]], str | None]:
    collected: list[tuple[str, dict]] = []
    with _open_directory(root) as directory:
        with _regular(directory, "result.json") as stream:
            job_raw = _bounded_read(stream, _JOB_BYTES)
        job = json.loads(job_raw)
        job_id = job.get("id") if isinstance(job, dict) else None
        if not isinstance(job_id, str) or not 0 < len(job_id) <= 128:
            raise ValueError("Harbor result is missing a bounded job identity")
        complete = bool(job.get("finished_at"))
        job_stop_marker = read_directory_stop_marker(directory)
        if launch_cost_override is not None:
            launch_cost = launch_cost_override
        else:
            try:
                launch_cost = _read_root_launch_cost(directory)
            except BackendRefused as error:
                raise RetainedEvidenceRefused(error, job_id) from error
        (target / "result.json").write_bytes(job_raw)
        total = len(job_raw)
        with os.scandir(directory) as entries:
            ordered = []
            for index, entry in enumerate(entries):
                if index >= _MAX_ENTRIES:
                    raise ValueError("Harbor job exceeded its output directory bound")
                if entry.is_dir(follow_symlinks=False):
                    ordered.append(entry.name)
        for dir_name in sorted(ordered):
            try:
                trial_fd = os.open(dir_name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            except FileNotFoundError:
                continue  # Harbor removed this trial directory during the snapshot.
            try:
                captured: dict[str, bytes] = {}
                for name in ("result.json", "config.json"):
                    try:
                        with _regular(trial_fd, name) as stream:
                            raw = _bounded_read(stream, _TRIAL_BYTES)
                    except FileNotFoundError:
                        continue
                    total += len(raw)
                    if total > _MAX_RESULT_BYTES:
                        raise ValueError("Harbor job exceeded its result byte budget")
                    captured[name] = raw
                result_raw = captured.get("result.json")
                if result_raw is not None and _is_nested_job_receipt(result_raw, job_id):
                    continue
                if captured:
                    target_trial = target / dir_name
                    target_trial.mkdir(exist_ok=True)
                    for name, raw in captured.items():
                        scratch_raw = _normalize_glyph_trial_result(raw) if name == "result.json" else raw
                        (target_trial / name).write_bytes(scratch_raw)
                try:
                    entry_evidence = read_trial_evidence(
                        trial_fd,
                        dir_name,
                        captured.get("result.json"),
                        captured.get("config.json"),
                        complete=complete,
                        suite_override=suite_override,
                        launch_cost=launch_cost,
                        max_public_checks=max_public_checks,
                    )
                except BackendRefused as error:
                    raise RetainedEvidenceRefused(error, job_id) from error
                if entry_evidence is not None:
                    collected.append((dir_name, entry_evidence))
            finally:
                os.close(trial_fd)
    return job, collected, job_stop_marker


def _bind_evidence(
    collected: list[tuple[str, dict]],
    folded: dict,
    trials: list[dict],
    *,
    job_id: str,
) -> tuple[list[dict], int]:
    by_harbor_id: dict[str, str] = {}
    by_trial_name: dict[str, str] = {}
    for event in folded.get("extensions", ()):
        if event.get("kind") != "harbor:trial_lifecycle":
            continue
        body = event.get("body") or {}
        attempt = body.get("attempt")
        if not isinstance(attempt, str):
            continue
        if isinstance(body.get("harbor_trial_id"), str):
            by_harbor_id[body["harbor_trial_id"]] = attempt
        if isinstance(body.get("trial_name"), str):
            by_trial_name[body["trial_name"]] = attempt
    trial_ids = [row["id"] for row in trials]
    trial_id_set = set(trial_ids)
    mapped: dict[str, dict] = {}
    for dir_name, item in collected:
        identity = item.get("identity") or {}
        attempt_id = (
            by_harbor_id.get(identity.get("id", ""))
            or by_trial_name.get(identity.get("trial_name", ""))
            or by_trial_name.get(dir_name)
            or (dir_name if dir_name in trial_id_set else None)
            or (trial_ids[0] if len(collected) == 1 and len(trial_ids) == 1 else None)
            or identity.get("id")
            or dir_name
        )
        bound = dict(item, attempt_id=attempt_id)
        if isinstance(bound.get("states"), dict):
            states = dict(bound["states"])
            states["binding"] = {"attempt_id": attempt_id, "job_id": job_id}
            bound["states"] = states
        mapped[attempt_id] = bound
    ordered = [mapped[key] for key in trial_ids if key in mapped]
    omitted = max(0, len(collected) - len(ordered))
    return ordered, omitted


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


def read_board(
    path: Path,
    *,
    sealed_suite_path: Path | None = None,
    launch_request_path: Path | None = None,
    max_public_checks: int = MAX_PUBLIC_CHECKS_READ,
) -> dict:
    """Read a Harbor job directory or a shared Glyph run explicitly attributed to Harbor."""
    suite_override = None if sealed_suite_path is None else read_suite_file_digest(sealed_suite_path)
    launch_cost = None if launch_request_path is None else read_launch_cost(launch_request_path)
    mode = path.lstat().st_mode
    collected: list[tuple[str, dict]] = []
    job: dict = {}
    job_stop_marker: str | None = None
    with TemporaryDirectory(prefix="synth-harbor-fold-") as scratch:
        snapshot = Path(scratch)
        native = stat.S_ISREG(mode) or (stat.S_ISDIR(mode) and os.path.lexists(path / "producers"))
        if native:
            folded = _native_projection(path, snapshot, mode)
            run = folded["records"].get(folded["run_id"], {}).get("body", {})
            job = run if isinstance(run, dict) else {}
            identity = run.get("harbor_job_id")
            glyph_run_id = folded["run_id"] if run.get("workload") == "containers" else None
            if identity is None:
                raise ValueError("Glyph run does not declare a Harbor job identity")
            board = folded["board"]
            complete = board["planned"] > 0 and board["ended"] == board["planned"]
        else:
            job, collected, job_stop_marker = _snapshot(
                path,
                snapshot,
                suite_override=suite_override,
                launch_cost_override=launch_cost,
                max_public_checks=max_public_checks,
            )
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
    evidence: list[dict] = []
    omitted = 0
    if collected:
        evidence, omitted = _bind_evidence(collected, folded, trials, job_id=identity)
        if evidence:
            by_id = {item["attempt_id"]: item for item in evidence}
            ungraded_ids: set[str] = set()
            multi_score_ids: set[str] = set()
            for item in evidence:
                aid = item["attempt_id"]
                disp = (item.get("sealed") or {}).get("grade_disposition")
                reward_kind = ((item.get("outcome") or {}).get("reward") or {}).get("kind")
                if disp not in _GRADED_DISPOSITIONS:
                    ungraded_ids.add(aid)
                elif disp == "multi_score" or reward_kind == "multi_score":
                    multi_score_ids.add(aid)
            for row in trials:
                ev = by_id.get(row["id"])
                exec_status = ((ev or {}).get("states") or {}).get("execution", {}).get("status")
                if exec_status in _STOPPED_TRIAL_STATUSES:
                    row["status"] = exec_status
                if row["id"] in ungraded_ids or row["id"] in multi_score_ids:
                    row["reward"] = None
            if ungraded_ids or multi_score_ids:
                judged_count = sum(
                    row["reward"] is not None or row["id"] in multi_score_ids for row in trials
                )
            else:
                judged_count = board["judged"]
        else:
            judged_count = board["judged"]
    else:
        judged_count = board["judged"]
    planned = board["planned"] if board["planned"] > 0 else None
    job_status = (
        "completed"
        if native and complete and classify_job_status(job) == "running"
        else classify_job_status(
            job,
            stop_marker=job_stop_marker,
            trial_statuses=tuple(row["status"] for row in trials),
            planned_trials=planned,
        )
    )
    if job_status in _STOPPED_TRIAL_STATUSES:
        evidence_by_id = {item["attempt_id"]: item for item in evidence}
        for row in trials:
            if row["status"] in _NON_TERMINAL_TRIAL_STATUSES:
                row["status"] = job_status
                ev = evidence_by_id.get(row["id"])
                states = ev.get("states") if isinstance(ev, dict) else None
                execution = states.get("execution") if isinstance(states, dict) else None
                if (
                    isinstance(execution, dict)
                    and execution.get("status") in _NON_TERMINAL_TRIAL_STATUSES
                ):
                    ev["states"] = {
                        **states,
                        "execution": {**execution, "status": job_status},
                    }
    payload: dict = {
        "job": path.name[:128],
        "harbor_job_id": identity,
        **({"glyph_run_id": glyph_run_id} if glyph_run_id is not None else {}),
        "status": job_status,
        "completed": board["ended"],
        "total": board["planned"],
        "judged": judged_count,
        "errored": board["termination"].get("error", 0),
        "trials": trials,
    }
    if evidence:
        payload["evidence"] = evidence
    if omitted:
        payload["evidence_omitted"] = omitted
    return fit_payload_budget(payload)


def follow(
    source,
    endpoint,
    *,
    reader=None,
    clock=None,
    sleep=None,
    stop_event=None,
    max_polls: int | None = None,
    trial_id: str | None = None,
):
    if not endpoint:
        raise ValueError("Harbor requires a retained job directory")
    _validate_max_polls(max_polls)
    read = read_board if reader is None else reader
    now = time.monotonic if clock is None else clock
    wait = time.sleep if sleep is None else sleep
    path = Path(endpoint).absolute()
    v1_only = getattr(getattr(source, "spec", None), "dialect_version", 2) == 1
    previous = None
    bound_job_id: str | None = None
    pinned_trial = trial_id
    explicit_trial = trial_id is not None
    heard_at: float | None = None
    health = Health.UNAVAILABLE
    polls = 0
    while True:
        if stop_event is not None and stop_event.is_set():
            return
        job_id = None
        try:
            payload = read(path)
            job_id = payload["harbor_job_id"]
            payload, pinned_trial = pin_trial_board(
                payload, pinned_trial, explicit=explicit_trial
            )
        except BackendRefused as error:
            if isinstance(error, RetainedEvidenceRefused):
                job_id = error.job_id
            elif job_id is None:
                job_id = bound_job_id
            refusal = in_doubt_board(path, error, v1=v1_only)
            if job_id is None:
                source.health(Health.IN_DOUBT)
                source.update(refusal)
            else:
                identity = {"harbor_job_id": job_id}
                try:
                    source.bind_job(job_id, identity)
                    publish_state(
                        source,
                        refusal | identity,
                        None,
                        None,
                        health=Health.UNAVAILABLE,
                        observed_health=Health.IN_DOUBT,
                        clock=now,
                    )
                except Exception as pub_error:
                    if getattr(source, "last_health", None) is not Health.IN_DOUBT:
                        source.health(Health.IN_DOUBT)
                    raise error from pub_error
            raise
        except (FileNotFoundError, UnicodeDecodeError, json.JSONDecodeError):
            if health is not Health.IN_DOUBT:
                source.health(Health.IN_DOUBT)
                health = Health.IN_DOUBT
            heard_at = None
            polls += 1
            if (max_polls is not None and polls >= max_polls) or (
                stop_event is not None and stop_event.is_set()
            ):
                return
            wait(1)
            continue
        if bound_job_id is None:
            bound_job_id = payload["harbor_job_id"]
            source.bind_job(bound_job_id, {"harbor_job_id": bound_job_id})
        elif bound_job_id != payload["harbor_job_id"]:
            raise ValueError("Harbor job identity changed while following its source")
        if v1_only:
            payload = {key: val for key, val in payload.items() if key in _V1_PAYLOAD_KEYS}
        previous, heard_at, health = publish_state(
            source, payload, previous, heard_at, health=health, clock=now
        )
        polls += 1
        if (max_polls is not None and polls >= max_polls) or (
            stop_event is not None and stop_event.is_set()
        ):
            return
        wait(1)
