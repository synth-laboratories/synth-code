"""Publish a read-only Hillclimb Craftax journal to a Glyph source.

See SYN-6309. The adapter reads the supported Hillclimb results command and its committed
result exports and the local read-only visuals endpoint. It never owns scheduling,
credentials, or the run.
"""

from __future__ import annotations

import argparse
import heapq
import json
import math
import os
import re
import stat
import subprocess
import sys
import time
from collections import OrderedDict
from pathlib import Path
from statistics import mean
from uuid import UUID

import httpx
from synth_glyph import Writer

from .hillclimb_failure import failure_evidence
from .limits import LIMITS

__all__ = ["main", "observe", "observe_temper"]

_BOARD_LIMIT = LIMITS.hillclimb_glyph_board_rows
_MAX_RECORD_BYTES = LIMITS.hillclimb_glyph_record_bytes_max
_SENSOR_WINDOW = LIMITS.hillclimb_glyph_sensor_window
_SENSOR_TAIL_BYTES = LIMITS.hillclimb_glyph_sensor_tail_bytes
_TERMINAL = frozenset({"completed", "failed", "cancelled", "in_doubt"})
_RESULTS_SCHEMA = "hillclimb.cli.results.v1"
_RESULTS_RETRYABLE = frozenset({"results_read_failed", "results_timeout"})
_RESULTS_RETRY_SECONDS = LIMITS.hillclimb_glyph_results_retry_seconds
_ROLLOUT_ID = re.compile(r"craftax-[a-f0-9]{64}")
_WINDOW = re.compile(
    r"^USAGE codex: primary (?P<percent>\d{1,3})%[^\n]*?\(resets "
    r"(?P<reset>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}Z),"
)


def _json_file(path: Path) -> dict:
    with path.open("rb") as stream:
        data = stream.read(_MAX_RECORD_BYTES + 1)
    if len(data) > _MAX_RECORD_BYTES:
        raise ValueError(f"Native export exceeds byte limit: {path.name}")
    row = json.loads(data)
    if not isinstance(row, dict):
        raise TypeError(f"Native export must be an object: {path.name}")
    return row


def _window(path: Path | None) -> dict | None:
    if path is None:
        return None
    with path.open("rb") as stream:
        for _ in range(32):
            line = stream.readline(4097)
            if not line:
                return None
            if len(line) > 4096:
                raise ValueError("Subscription receipt line exceeds byte limit")
            match = _WINDOW.match(line.decode())
            if match:
                return {"used_percent": int(match["percent"]), "reset_at": match["reset"]}
    return None


def _paired_result(result: dict | None) -> dict | None:
    if result is None or not isinstance(result.get("held_out"), dict):
        return None
    held = result["held_out"]
    pairs = held["pairs"]
    if not 1 <= len(pairs) <= LIMITS.hillclimb_glyph_heldout_pairs_max or len({row["world"] for row in pairs}) != len(pairs):
        raise ValueError("Held-out result requires bounded distinct worlds")
    interval = held.get("paired_ci_95")
    if held["mean_delta"] is None:
        if (interval is not None or held.get("ci_low") is not None or held.get("ci_high") is not None
                or all(row["delta"] is not None for row in pairs)):
            raise ValueError("Incomplete held-out result contains a completed measurement")
        return None
    deltas = [float(row["delta"]) for row in pairs]
    delta = float(held["mean_delta"])
    if not all(math.isfinite(value) for value in deltas) or not math.isclose(
        mean(deltas), delta, abs_tol=1e-12
    ):
        raise ValueError("Held-out mean disagrees with bound paired world scores")
    low, high = held.get("ci_low"), held.get("ci_high")
    method = held.get("ci_method")
    if interval is not None:
        if (not isinstance(interval, dict)
                or interval.get("method") != "paired_t_95_gepa_live_v1"
                or type(interval.get("n")) is not int or interval["n"] != len(pairs) or len(pairs) < 2
                or any(type(interval.get(k)) not in (int, float) for k in ("lower", "upper"))
                or not interval["lower"] <= delta <= interval["upper"]):
            raise ValueError("Invalid native paired confidence interval")
        if ((low is not None or high is not None) and (low, high) != (interval["lower"], interval["upper"])
                or method is not None and method != interval["method"]):
            raise ValueError("Conflicting confidence interval representations")
        low, high, method = interval["lower"], interval["upper"], interval["method"]
    if (low is None) != (high is None) or (
        low is not None and (type(low) not in (int, float) or type(high) not in (int, float)
            or not math.isfinite(low) or not math.isfinite(high) or low > high
            or (method == "paired_t_95_gepa_live_v1" and (len(pairs) < 2 or not low <= delta <= high)))
    ):
        raise ValueError("Invalid confidence interval in Hillclimb results")
    raw_champions = [row.get("champion") for row in pairs]
    score: float | None = None
    if any(value is not None for value in raw_champions):
        if any(value is not None and not _finite_number(value) for value in raw_champions):
            raise ValueError("Held-out champion score must be a finite number")
        if all(value is not None for value in raw_champions):
            computed = mean(float(value) for value in raw_champions)
            if not math.isfinite(computed):
                raise ValueError("Held-out champion mean must be finite")
            score = computed
    projected = {
        "mean_delta": delta,
        "pairs": len(deltas),
        "ci_low": low,
        "ci_high": high,
        "ci_method": method if low is not None else None,
    }
    if score is not None:
        projected["score"] = score
    return projected


def _sensor_identity(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _sensor_tail(path: Path, identity: tuple[int, ...]) -> dict | None:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or _sensor_identity(info) != identity:
            raise OSError("Craftax sensor changed before reading")
        start = max(0, info.st_size - _SENSOR_TAIL_BYTES)
        offset = start - 1 if start else 0
        raw = os.pread(fd, info.st_size - offset, offset)
        if len(raw) != info.st_size - offset or _sensor_identity(os.fstat(fd)) != identity:
            raise OSError("Craftax sensor changed while reading")
    finally:
        os.close(fd)
    if start:
        _, _, raw = raw.partition(b"\n")  # The tail may start mid-record.
    for line in reversed(raw.split(b"\n")[:-1]):  # An unfinished append is not evidence.
        if not line:
            continue
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(row, dict) or row.get("rollout") != path.stem:
            continue
        decision = row.get("decision")
        payload = decision.get("payload") if isinstance(decision, dict) else None
        step = payload.get("step") if isinstance(payload, dict) else None
        rows = row.get("local_map")
        if (
            type(step) is not int
            or not 0 <= step < 2**64
            or not isinstance(rows, list)
            or not 1 <= len(rows) <= LIMITS.hillclimb_glyph_sensor_map_rows_max
            or any(
                not isinstance(line, str) or not 1 <= len(line) <= LIMITS.hillclimb_glyph_sensor_map_row_chars_max or not line.isprintable()
                for line in rows
            )
            or len({len(line) for line in rows}) != 1
        ):
            continue
        return {"rows": rows, "rollout": path.stem, "step": step}
    return None


def _keep_recent(window: list, entry: tuple) -> None:
    if len(window) < _SENSOR_WINDOW:
        heapq.heappush(window, entry)
    elif entry > window[0]:
        heapq.heapreplace(window, entry)


class _SensorMaps:
    def __init__(self, root: Path) -> None:
        self.directory = root / "craftax" / "training-sensors"
        self.last_order: tuple[int, str] | None = None
        self.last_map: dict | None = None
        self.older_than: tuple[int, str] | None = None
        self.tails: OrderedDict[tuple, dict | None] = OrderedDict()

    def poll(self) -> dict | None:
        newest, older = [], []
        try:
            with os.scandir(self.directory) as entries:
                for entry in entries:
                    if not entry.name.endswith(".jsonl") or not _ROLLOUT_ID.fullmatch(entry.name[:-6]):
                        continue
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if not stat.S_ISREG(info.st_mode):
                        continue
                    order = (info.st_mtime_ns, entry.name)
                    if self.last_order is not None and order < self.last_order:
                        continue
                    candidate = (*order, _sensor_identity(info))
                    _keep_recent(newest, candidate)
                    if self.older_than is not None and order < self.older_than:
                        _keep_recent(older, candidate)
        except OSError:
            return None

        # Always revisit the newest changed logs. If no valid map is there,
        # inspect another bounded page of older logs on subsequent polls.
        for candidate in sorted(set(newest + older), reverse=True):
            mtime, name, identity = candidate
            if candidate not in self.tails:
                try:
                    self.tails[candidate] = _sensor_tail(self.directory / name, identity)
                except OSError:
                    continue
                if len(self.tails) > _SENSOR_WINDOW * 3:
                    self.tails.popitem(last=False)
            frame = self.tails[candidate]
            self.tails.move_to_end(candidate)
            if frame is None:
                continue
            if (
                self.last_map is not None
                and frame["rollout"] == self.last_map["rollout"]
                and frame["step"] < self.last_map["step"]
            ):
                continue
            self.last_order, self.last_map = (mtime, name), frame
            self.older_than = None
            return frame

        page = older if self.older_than is not None else newest
        self.older_than = (page[0][0], page[0][1]) if len(page) == _SENSOR_WINDOW else None
        return None


def _latest_map(root: Path) -> dict | None:
    return _SensorMaps(root).poll()


class _ResultsReadRefused(ValueError):
    def __init__(self, run_id: UUID, code: str, exit_code: int):
        super().__init__(f"Hillclimb results refused run {run_id}: {code} (exit {exit_code})")
        self.code = code


def _read_results(cli: str, root: Path, run_id: UUID, timeout: float) -> dict:
    result = subprocess.run(
        [cli, "results", str(run_id), "--directory", str(root), "--json"],
        capture_output=True, timeout=timeout, check=False,
    )
    if len(result.stdout) > _MAX_RECORD_BYTES:
        raise ValueError("Hillclimb results exceeds byte limit")
    try:
        payload = json.loads(result.stdout)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"Hillclimb results returned invalid JSON (exit {result.returncode})") from error
    if not isinstance(payload, dict) or payload["schema_version"] != _RESULTS_SCHEMA or payload["run_id"] != str(run_id):
        raise ValueError("Hillclimb results schema or run identity mismatch")
    if result.returncode:
        error = payload.get("error")
        if not isinstance(error, dict) or not isinstance(error.get("code"), str):
            raise ValueError(f"Hillclimb results returned an invalid refusal (exit {result.returncode})")
        raise _ResultsReadRefused(run_id, error["code"], result.returncode)
    summary = payload["summary"]
    if not isinstance(summary, dict) or summary.get("run_id", str(run_id)) != str(run_id):
        raise ValueError("Hillclimb results summary identity mismatch")
    return summary


def _results(cli: str, root: Path, run_id: UUID, timeout: float) -> dict:
    # Campaign identity can be visible before the first checkpoint is readable.
    read_deadline = time.monotonic() + timeout
    remaining = timeout
    while True:
        try:
            return _read_results(cli, root, run_id, remaining)
        except _ResultsReadRefused as error:
            remaining = read_deadline - time.monotonic()
            if error.code not in _RESULTS_RETRYABLE or remaining <= 0:
                raise
            time.sleep(min(_RESULTS_RETRY_SECONDS, remaining))
            remaining = read_deadline - time.monotonic()
            if remaining <= 0:
                raise


def _terminal_result(root: Path, summary: dict, run_id: UUID) -> dict | None:
    if summary["status"] != "completed":
        return None
    try:
        data = _json_file(root / "result.json")
    except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError):
        return None  # The producer may still be replacing the terminal export.
    termination = data.get("termination")
    if not isinstance(termination, dict):
        return None
    if "run_id" in termination and termination["run_id"] != str(run_id):
        raise ValueError("Terminal export belongs to another Hillclimb run")
    checkpoint_fields = ("step", "algorithm_id", "frozen_policy", "final_tasks", "rollouts_completed")
    if summary.get("event_seq") is not None:
        checkpoint_fields += ("event_seq",)
    if (
        summary.get("event_seq") is not None
        and (type(summary["event_seq"]) is not int or summary["event_seq"] < 0)
    ):
        return None
    if (
        termination.get("run_id") != str(run_id)
        or termination.get("status") != "completed"
        or type(summary.get("epoch")) is not int
        or type(termination.get("epoch")) is not int
        or termination["epoch"] != summary["epoch"]
        or any(
            field in summary
            and (
                type(termination.get(field)) is not type(summary[field])
                or termination.get(field) != summary[field]
            )
            for field in checkpoint_fields
        )
    ):
        return None

    if "core" in data:
        core = data["core"]
        embedded = core.get("summary_metrics") if isinstance(core, dict) else None
        if not isinstance(embedded, dict) or any(
            type(embedded.get(field)) is not type(termination[field])
            or embedded.get(field) != termination[field]
            for field in ("run_id", "status", "epoch", *checkpoint_fields)
            if field in termination and field != "event_seq"
        ):
            return None
        if "heldout" in summary and not _same_measurement(embedded.get("heldout"), summary["heldout"]):
            return None

    algo = data.get("algo")
    if not isinstance(algo, dict) or not isinstance(algo.get("decisions"), list):
        return None
    if algo.get("algorithm") is not None and algo["algorithm"] != termination.get("algorithm_id"):
        return None
    if algo.get("selected_policy") is not None and algo["selected_policy"] != termination.get("frozen_policy"):
        return None

    held = data.get("held_out")
    if isinstance(held, dict) and held.get("mean_delta") is not None:
        pairs = held.get("pairs")
        if (
            not _finite_number(held["mean_delta"])
            or not isinstance(pairs, list)
            or not 1 <= len(pairs) <= LIMITS.hillclimb_glyph_heldout_pairs_max
            or type(summary.get("final_tasks")) is not int
            or len(pairs) != summary["final_tasks"]
        ):
            return None
        champions = []
        for row in pairs:
            if not isinstance(row, dict):
                return None
            champion, seed, delta = row.get("champion"), row.get("seed"), row.get("delta")
            if (
                not _finite_number(champion)
                or not _finite_number(seed)
                or not _same_measurement(champion - seed, delta)
            ):
                return None
            champions.append(champion)
        # The CLI's heldout is the champion mean. The export's paired uplift
        # is a different measurement and has no independent CLI counterpart.
        if not _same_measurement(mean(champions), summary.get("heldout")):
            return None
    return data


def _same_measurement(left: object, right: object) -> bool:
    if left is None or right is None:
        return left is right
    return (
        _finite_number(left)
        and _finite_number(right)
        and math.isclose(left, right, rel_tol=1e-12, abs_tol=1e-12)
    )


def _non_negative_int(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _short_reason(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = " ".join("".join(ch if ch.isprintable() else " " for ch in value).split())
    if not cleaned:
        return None
    return cleaned[:LIMITS.provider_fault_cause_chars]


def _short_phase(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = " ".join("".join(ch if ch.isprintable() else " " for ch in value).split())
    if not cleaned:
        return None
    return cleaned[:LIMITS.hillclimb_glyph_decision_chars_max]


def _diff_lines(raw: object) -> list[str] | None:
    if isinstance(raw, str):
        items = raw.splitlines()
    elif isinstance(raw, list):
        items = raw
    else:
        return None
    lines: list[str] = []
    for item in items:
        if isinstance(item, str):
            line = item.replace("\r", "")
        elif isinstance(item, dict) and isinstance(item.get("text"), str):
            kind = item.get("kind")
            prefix = "+" if kind == "add" else "-" if kind == "remove" else " "
            line = prefix + item["text"].replace("\r", "")
        else:
            continue
        if line:
            lines.append(line[:LIMITS.activity_row_chars])
        if len(lines) >= LIMITS.plugin_host_log_lines:
            break
    return lines or None


def _lineage_row(row: dict) -> dict:
    entry: dict = {
        "parent": row["parent"],
        "candidate": row["child"],
        "disposition": row["decision"],
    }
    reason = _short_reason(row.get("rejection_reason") or row.get("reason") or row.get("error"))
    if reason is not None:
        entry["reason"] = reason
    for source_key, dest_key in (("parent_score", "parent_score"), ("child_score", "candidate_score"), ("candidate_score", "candidate_score")):
        if dest_key not in entry and _finite_number(row.get(source_key)):
            entry[dest_key] = float(row[source_key])
    for id_key in ("rollout", "trial_id"):
        if _candidate_id(row.get(id_key)):
            entry[id_key] = row[id_key]
    diff = _diff_lines(row.get("diff"))
    if diff is not None:
        entry["diff"] = diff
    return entry


def _lineage(result: dict | None) -> list[dict] | None:
    if result is None:
        return None
    rows = result["algo"]["decisions"][-_BOARD_LIMIT:]
    return [_lineage_row(row) for row in rows]


def _candidate_id(value: object) -> bool:
    return (isinstance(value, str) and 1 <= len(value) <= LIMITS.hillclimb_glyph_candidate_id_chars_max
            and value.isprintable())


def _candidate_summary(
    raw: object, fallback_id: object = None, fallback_score: object = None
) -> dict | None:
    candidate_id = fallback_id
    score = fallback_score
    if isinstance(raw, dict):
        candidate_id = raw.get("id") or raw.get("policy") or candidate_id
        for key in ("score", "validation_score", "dev"):
            if _finite_number(raw.get(key)):
                score = float(raw[key])
                break
    elif isinstance(raw, str):
        candidate_id = raw
    if not _candidate_id(candidate_id):
        return None
    result: dict = {"id": candidate_id}
    if _finite_number(score):
        result["score"] = float(score)
    return result


def _incumbent_challenger(summary: dict, algo: dict | None) -> tuple[dict | None, dict | None]:
    algo_map = algo if isinstance(algo, dict) else {}
    incumbent = _candidate_summary(
        algo_map.get("incumbent") if algo_map.get("incumbent") is not None else summary.get("incumbent"),
        algo_map.get("incumbent_policy") or summary.get("incumbent_policy") or summary.get("incumbent_id"),
        algo_map.get("incumbent_score") if algo_map.get("incumbent_score") is not None else summary.get("incumbent_score"),
    )
    challenger = _candidate_summary(
        algo_map.get("challenger") if algo_map.get("challenger") is not None else summary.get("challenger"),
        (
            algo_map.get("challenger_policy")
            or summary.get("challenger_policy")
            or summary.get("challenger_id")
            or algo_map.get("candidate_policy")
            or summary.get("candidate_policy")
        ),
        (
            algo_map.get("challenger_score")
            if algo_map.get("challenger_score") is not None
            else (
                summary.get("challenger_score")
                if summary.get("challenger_score") is not None
                else (
                    algo_map.get("candidate_score")
                    if algo_map.get("candidate_score") is not None
                    else summary.get("candidate_score")
                )
            )
        ),
    )
    return incumbent, challenger


def _in_flight(summary: dict, embedded: dict | None = None) -> int | None:
    sources = (summary, embedded) if isinstance(embedded, dict) else (summary,)
    for source in sources:
        for key in ("rollouts_in_flight", "in_flight", "running"):
            count = _non_negative_int(source.get(key))
            if count is not None:
                return count
    return None


def _spend_projection(summary: dict, status: str) -> dict:
    unknown_ops = _non_negative_int(summary.get("unknown_cost_ops"))
    spent = _non_negative_int(summary.get("spent_micros"))
    cost_status = summary.get("cost_status")
    in_doubt = (
        summary.get("spend_in_doubt") is True
        or cost_status == "in_doubt"
        or (status == "in_doubt" and spent is None)
    )
    if in_doubt:
        return {"spend_micros": None, "spend_state": "in_doubt"}
    if unknown_ops is not None and unknown_ops > 0:
        return {"spend_micros": None, "spend_state": "unknown", "unpriced_ops": unknown_ops}
    if cost_status == "unknown":
        return {"spend_micros": None, "spend_state": "unknown"}
    if spent is not None and unknown_ops == 0:
        return {"spend_micros": spent}
    return {"spend_micros": None}


def _paired_worlds(result: dict | None) -> list[dict] | None:
    if result is None or not isinstance(result.get("held_out"), dict):
        return None
    pairs = result["held_out"].get("pairs")
    if not isinstance(pairs, list) or not pairs:
        return None
    rows: list[dict] = []
    for row in pairs:
        if not isinstance(row, dict) or not _candidate_id(row.get("world")):
            continue
        delta = row.get("delta")
        entry: dict = {
            "world": row["world"],
            "delta": float(delta) if _finite_number(delta) else None,
        }
        if _finite_number(row.get("champion")):
            entry["champion"] = float(row["champion"])
        if _finite_number(row.get("seed")):
            entry["seed"] = float(row["seed"])
        if _candidate_id(row.get("rollout")):
            entry["rollout"] = row["rollout"]
        for side in ("seed", "champion"):
            receipt = row.get(f"{side}_rollout")
            if _candidate_id(receipt):
                entry[f"{side}_rollout"] = receipt
            names = row.get(f"{side}_achievements")
            if isinstance(names, list) and len(names) <= 67 and all(_candidate_id(name) for name in names):
                entry[f"{side}_achievements"] = names
        rows.append(entry)
    if len(rows) > _BOARD_LIMIT:
        lowest = min((row for row in rows if row["delta"] is not None),
                     key=lambda row: row["delta"], default=None)
        rows = rows[:_BOARD_LIMIT]
        if lowest and lowest not in rows:
            rows[-1] = lowest
    return rows or None


def _failed_attempts(
    summary: dict, result: dict | None, bundle_algo: dict | None = None
) -> list[dict] | None:
    raw = None
    if isinstance(result, dict):
        algo = result.get("algo")
        if isinstance(algo, dict) and isinstance(algo.get("failed_attempts"), list):
            raw = algo["failed_attempts"]
        elif isinstance(result.get("failed_attempts"), list):
            raw = result["failed_attempts"]
    if raw is None and isinstance(bundle_algo, dict) and isinstance(bundle_algo.get("failed_attempts"), list):
        raw = bundle_algo["failed_attempts"]
    if raw is None and isinstance(summary.get("failed_attempts"), list):
        raw = summary["failed_attempts"]
    if not raw:
        return None
    receipts: list[dict] = []
    for row in raw[-_BOARD_LIMIT:]:
        if not isinstance(row, dict):
            continue
        reason = _short_reason(row.get("reason") or row.get("error") or row.get("detail"))
        if reason is None:
            continue
        entry: dict = {"reason": reason}
        candidate = row.get("candidate") or row.get("policy") or row.get("trial_id") or row.get("id")
        if _candidate_id(candidate):
            entry["candidate"] = candidate
        if _candidate_id(row.get("world")):
            entry["world"] = row["world"]
        if _candidate_id(row.get("rollout")):
            entry["rollout"] = row["rollout"]
        receipts.append(entry)
    return receipts or None


def _paired_policies(selected: object, seed_policy: object) -> dict | None:
    """The selected and seed policy labels of a paired held-out result; an invalid label shows neither."""
    if not (_candidate_id(selected) and _candidate_id(seed_policy)):
        return None
    return {"selected": selected, "seed": seed_policy}


def _visuals_socket(root: Path, run_id: UUID, configured: Path | None) -> Path | None:
    home = Path(os.environ.get("HILLCLIMB_HOME", Path.home() / ".hillclimb")).expanduser()
    scoped = (root.parent.parent / "sockets" / f"{run_id}.sock",) if root.parent.name == "runs" and root.name == str(run_id) else ()
    candidates = (
        (configured,)
        if configured is not None
        else (*scoped, home / "sockets" / f"{run_id}.sock", root / "run.sock")
    )
    for candidate in candidates:
        try:
            if not stat.S_ISSOCK(candidate.lstat().st_mode):
                continue
        except OSError:
            continue
        # A short relative spelling is equivalent for the kernel on both platforms.
        relative = Path(os.path.relpath(candidate))
        socket_path = min((candidate, relative), key=lambda path: len(os.fsencode(path)))
        if len(os.fsencode(socket_path)) <= 103:
            return socket_path
    return None


def _read_visuals(socket_path: Path, timeout: float) -> dict | None:
    deadline = time.monotonic() + timeout
    try:
        transport = httpx.HTTPTransport(uds=str(socket_path))
        with (
            httpx.Client(transport=transport, timeout=timeout, trust_env=False) as client,
            client.stream(
                "GET",
                "http://localhost/v1/visuals",
                headers={"Accept-Encoding": "identity"},
            ) as response,
        ):
            response.raise_for_status()
            if response.headers.get("Content-Encoding", "identity") != "identity":
                return None
            raw = bytearray()
            for chunk in response.iter_raw():
                if len(raw) + len(chunk) > _MAX_RECORD_BYTES or time.monotonic() >= deadline:
                    return None
                raw.extend(chunk)
        bundle = json.loads(raw)
    except (OSError, httpx.HTTPError, ValueError):
        return None
    return bundle if isinstance(bundle, dict) else None


def _finite_number(value: object) -> bool:
    return type(value) in (int, float) and -sys.float_info.max <= value <= sys.float_info.max


def _live_evidence(bundle: dict | None, run_id: UUID, summary: dict, *, include_expired=False) -> dict | None:
    if bundle is None:
        return None
    core, algo = bundle.get("core"), bundle.get("algo")
    if not isinstance(core, dict) or not isinstance(algo, dict):
        return None
    embedded = core.get("summary_metrics")
    event_seq = core.get("event_seq")
    if (
        algo.get("algorithm") != "gepa"
        or algo.get("evidence_schema") != "hillclimb.gepa-evidence.v1"
        or not isinstance(embedded, dict)
        or embedded.get("run_id") != str(run_id)
        or type(event_seq) is not int
        or not 0 <= event_seq < 2**64
        or type(embedded.get("epoch")) is not int
        or type(summary.get("epoch")) is not int
        or embedded["epoch"] != summary["epoch"]
        or embedded.get("status") != summary["status"]
        or (summary.get("event_seq") is not None and event_seq != summary["event_seq"])
    ):
        return None
    # Compare checkpoint fields that are also available on the results poll.
    for field in ("step", "dev", "rollouts_completed"):
        if field in summary and field in embedded and summary[field] != embedded[field]:
            return None
    observation = core.get("observation")
    if observation is not None:
        if not isinstance(observation, dict) or observation.get("terminal") is not False:
            return None
        observed_at, lifetime = observation.get("observedAt"), observation.get("staleAfterSeconds")
        if (
            not _finite_number(observed_at)
            or not _finite_number(lifetime)
            or lifetime < 0 or observed_at > time.time()
            or (not include_expired and time.time() - observed_at > lifetime)
        ):
            return None

    seed = algo.get("seed_validation_score")
    if seed is not None and not _finite_number(seed):
        return None
    decisions = algo.get("decisions")
    if decisions is not None and not isinstance(decisions, list):
        return None
    lineage = [] if decisions is not None else None
    if lineage is not None:
        for row in decisions[-_BOARD_LIMIT:]:
            if not isinstance(row, dict):
                return None
            parent, child, decision = row.get("parent"), row.get("child"), row.get("decision")
            if (
                not isinstance(parent, str)
                or not 1 <= len(parent) <= LIMITS.hillclimb_glyph_candidate_id_chars_max
                or (child is not None and (not isinstance(child, str) or not 1 <= len(child) <= LIMITS.hillclimb_glyph_candidate_id_chars_max))
                or not isinstance(decision, str)
                or not 1 <= len(decision) <= LIMITS.hillclimb_glyph_decision_chars_max
            ):
                return None
            lineage.append(_lineage_row(row))
    phase = _short_phase(algo.get("phase") or embedded.get("phase") or embedded.get("lifecycle_phase"))
    reason = _short_reason(core.get("reason") or embedded.get("reason"))
    failures = _non_negative_int(embedded.get("rollouts_failed"))
    if seed is None and lineage is None and phase is None and reason is None:
        return None
    incumbent, challenger = _incumbent_challenger(summary, algo)
    failed = _failed_attempts(summary, None, algo)
    in_flight = _in_flight(summary, embedded)
    return {
        "event_seq": event_seq,
        "run_id": str(run_id),
        "evidence_schema": algo["evidence_schema"],
        "seed_score": seed,
        "lineage": lineage,
        **({"phase": phase} if phase is not None else {}),
        **({"reason": reason} if reason is not None else {}),
        **({"failures": failures} if failures is not None else {}),
        **({"incumbent": incumbent} if incumbent is not None else {}),
        **({"challenger": challenger} if challenger is not None else {}),
        **({"failed_attempts": failed} if failed is not None else {}),
        **({"in_flight": in_flight} if in_flight is not None else {}),
    }


def _wait_campaign_run_id(campaign: Path, deadline: float) -> UUID:
    """Wait for campaign.json to appear and finish flushing before reading run_id."""
    parse_deadline: float | None = None
    while True:
        if not campaign.is_file():
            if time.monotonic() >= deadline:
                raise TimeoutError("Approved Glyph source waited for a Hillclimb launch")
            time.sleep(0.2)
            continue
        try:
            return UUID(_json_file(campaign)["run_id"])
        except (json.JSONDecodeError, OSError):
            now = time.monotonic()
            if parse_deadline is None:
                parse_deadline = min(deadline, now + LIMITS.source_heartbeat_seconds)
            if now >= parse_deadline:
                raise
            time.sleep(0.1)


def observe(
    root: Path, output: Path, *, timeout: float, once: bool,
    subscription_log: Path | None, cli: str = "hillclimb",
    visuals_socket: Path | None = None, expected_run: UUID | None = None, resume: bool = False,
) -> None:
    root = root.resolve(strict=expected_run is None)
    campaign = root / "campaign.json"
    run_id = expected_run if expected_run is not None else UUID(_json_file(campaign)["run_id"])
    output.mkdir(parents=True, exist_ok=expected_run is not None)
    window = _window(subscription_log)
    deadline = time.monotonic() + timeout
    observed_dev_curve = []
    previous = None
    if resume:
        from synth_code_plugins.glyph import read_board

        board = read_board(output, required_workload="gepa")
        if board["run"] != str(run_id):
            raise ValueError("Retained Glyph board belongs to another Hillclimb run")
        previous = board.get("hillclimb")
        if previous is not None:
            if previous["lifecycle"] == "completed" and previous.get("held_out") is not None:
                return
            observed_dev_curve = previous.get("observed_dev_curve") or []
    last_observation = (previous or {}).get("last_observation")
    resume_cursor = previous["cursor"] if previous is not None else None
    sensors = _SensorMaps(root)
    with Writer(output, run_id) as writer:
        if not resume:
            writer.run(run_id, {"workload": "gepa", "target": "craftax"})
        if expected_run is not None:
            # The owner may approve the launch long after the mount: waiting for it has its
            # own bound, and the campaign clock (`timeout`) starts once the campaign exists.
            launch_deadline = time.monotonic() + LIMITS.hillclimb_glyph_launch_wait_seconds
            if _wait_campaign_run_id(campaign, launch_deadline) != run_id:
                raise ValueError("Hillclimb campaign differs from the approved Glyph run")
            deadline = time.monotonic() + timeout
        previous_map, last_visual = None, None
        last_emit = time.monotonic()
        while (remaining := deadline - time.monotonic()) > 0:
            summary = _results(cli, root, run_id, min(remaining, LIMITS.hillclimb_glyph_results_timeout_seconds))
            status = summary["status"]
            cursor = summary["epoch"]
            result = _terminal_result(root, summary, run_id)
            native_dev = summary.get("dev")
            spend = _spend_projection(summary, status)
            held_out = _paired_result(result)
            failures = _non_negative_int(summary.get("rollouts_failed"))
            if failures is None and result is not None:
                failures = _non_negative_int(result["termination"].get("rollouts_failed"))
                if failures is None and isinstance(result.get("core"), dict):
                    embedded_summary = result["core"].get("summary_metrics")
                    if isinstance(embedded_summary, dict):
                        failures = _non_negative_int(embedded_summary.get("rollouts_failed"))
            progress = {
                "cursor": cursor,
                "lifecycle": status,
                "seed_score": result["algo"].get("seed_validation_score") if result else None,
                # The v1 visual frontier encodes positional values without their
                # registered validation keys, so it cannot establish a best score.
                "best_score": None,
                "score_curve_kind": "completed_validation",
                "score_curve": [],
                "observed_dev_curve": observed_dev_curve,
                "lineage": _lineage(result),
                **spend,
                "subscription_window": window,
                "held_out": held_out,
                "failures": failures,
                "rollouts_completed": summary.get("rollouts_completed"),
            }
            reason = _short_reason(summary.get("reason"))
            if reason is None and result is not None:
                reason = _short_reason(result["termination"].get("reason"))
            if reason is not None:
                progress["reason"] = reason
            progress.update(failure_evidence(root, run_id, status, reason))
            phase = _short_phase(summary.get("phase") or summary.get("lifecycle_phase"))
            if phase is not None and phase != status:
                progress["phase"] = phase
            in_flight = _in_flight(summary)
            if in_flight is not None:
                progress["in_flight"] = in_flight
            incumbent, challenger = _incumbent_challenger(summary, result.get("algo") if result else None)
            if incumbent is not None:
                progress["incumbent"] = incumbent
            if challenger is not None:
                progress["challenger"] = challenger
            if held_out is not None:
                paired_worlds = _paired_worlds(result)
                if paired_worlds is not None:
                    progress["paired_worlds"] = paired_worlds
            failed_attempts = _failed_attempts(summary, result)
            if failed_attempts is not None:
                progress["failed_attempts"] = failed_attempts
            selected = summary.get("frozen_policy")
            retained_selection = result["algo"].get("selected_policy") if result else None
            if (
                status == "completed"
                and isinstance(selected, str)
                and selected
                and retained_selection in (None, selected)
                and _finite_number(native_dev)
            ):
                progress["selected_dev"] = native_dev
            if result is not None and progress["held_out"] is not None:
                seed_policy = result["algo"].get("seed_policy")
                paired = _paired_policies(selected, seed_policy)
                if paired is not None and retained_selection == selected:
                    progress["paired_policies"] = paired
            if status not in _TERMINAL:
                if _finite_number(native_dev):
                    progress["observed_dev"] = native_dev
                    if not observed_dev_curve or observed_dev_curve[-1]["score"] != native_dev:
                        observed_dev_curve = [
                            *observed_dev_curve[-(_BOARD_LIMIT - 1):],
                            {"seq": cursor, "score": native_dev},
                        ]
                        progress["observed_dev_curve"] = observed_dev_curve
                visual_budget = min(1.0, deadline - time.monotonic())
                socket_path = _visuals_socket(root, run_id, visuals_socket)
                if socket_path is not None and visual_budget > 0:
                    bundle = _read_visuals(socket_path, visual_budget)
                    checked = _live_evidence(bundle, run_id, summary, include_expired=True)
                    observation = bundle["core"].get("observation") if checked else None
                    if observation is not None and (
                        last_observation is None or checked["event_seq"] > last_observation["event_seq"]
                    ):
                        decision = (checked["lineage"] or [{}])[-1]
                        last_observation = {
                            "event_seq": checked["event_seq"],
                            "observed_at": observation["observedAt"],
                            "phase": checked.get("phase"),
                            "candidate": decision.get("candidate"),
                            "disposition": decision.get("disposition"),
                        }
                    visual = _live_evidence(bundle, run_id, summary)
                    if visual is not None and (
                        last_visual is None
                        or visual["event_seq"] > last_visual["event_seq"]
                        or visual == last_visual
                    ):
                        last_visual = visual
                        progress["seed_score"] = visual["seed_score"]
                        progress["lineage"] = visual["lineage"]
                        for extra_key in ("incumbent", "challenger", "failed_attempts", "in_flight"):
                            if extra_key in visual and extra_key not in progress:
                                progress[extra_key] = visual[extra_key]
                        if "failures" in visual and progress.get("failures") is None:
                            progress["failures"] = visual["failures"]
                        if "reason" in visual and "reason" not in progress:
                            progress["reason"] = visual["reason"]
                        if "phase" in visual and visual["phase"] != status:
                            progress["phase"] = visual["phase"]
                        progress["gepa_visual_evidence"] = {
                            key: visual[key] for key in ("run_id", "event_seq", "evidence_schema")
                        }
            if last_observation is not None:
                progress["last_observation"] = last_observation
            if status in _TERMINAL and "failed_attempts" not in progress:
                prior_failures = (previous or {}).get("failed_attempts")
                if prior_failures is not None:
                    progress["failed_attempts"] = prior_failures
            if result is not None:
                decisions = result["algo"].get("decisions") or []
                progress["decision_counts"] = {
                    name: sum(row.get("decision") == name for row in decisions)
                    for name in ("frontier_accepted", "minibatch_rejected", "preparation_rejected")
                }
            native_map = sensors.poll()
            if native_map is not None and native_map != previous_map:
                writer.emit(run_id, "craftax:map", native_map, delivery="observational")
                previous_map = native_map
                last_emit = time.monotonic()
            # A resumed writer has a new producer identity. Only a newer checkpoint can
            # establish its authority without conflicting with the retained snapshot.
            emitted_progress = (resume_cursor is None or cursor > resume_cursor) and progress != previous
            if emitted_progress:
                writer.emit(run_id, "hillclimb:progress", progress)
                previous = progress
                last_emit = time.monotonic()
            if once or status in _TERMINAL - {"completed"} or result is not None:
                return
            now = time.monotonic()
            if not emitted_progress and now - last_emit >= LIMITS.source_heartbeat_seconds:
                writer.emit(
                    run_id,
                    "hillclimb:heartbeat",
                    {"cursor": cursor, "lifecycle": status},
                    delivery="observational",
                )
                last_emit = now
            time.sleep(min(1, max(0, deadline - time.monotonic())))
    raise TimeoutError("Hillclimb Glyph observer reached its deadline")


def _enrich_temper_snapshot(
    snapshot: dict,
    root: Path,
    source_id: str,
    run_id: str,
    harbor_records,
    container_records,
) -> dict:
    enriched = snapshot
    from synth_code_plugins.glyph.ar_evidence_join import (  # release:autoresearch
        attach_evidence_to_snapshot,  # release:autoresearch
        join_ar_run_evidence,  # release:autoresearch
    )  # release:autoresearch
    enriched = attach_evidence_to_snapshot(snapshot, join_ar_run_evidence(root, source_id=source_id, harbor_records=harbor_records, container_records=container_records, expected_run_id=run_id))  # release:autoresearch
    return enriched


def _temper_spend(receipt: dict, summary: dict) -> dict:
    spent_obj = receipt.get("spent_usd_micros")
    if isinstance(spent_obj, dict):
        state = spent_obj.get("state")
        value = spent_obj.get("value")
        if state == "measured" and type(value) is int and value >= 0:
            return {"state": "measured", "receipt_micros": value}
        if state in {"unknown", "in_doubt", "unavailable"}:
            return {"state": state, "receipt_micros": None}
    combined = summary.get("combined_spend_usd")
    if _finite_number(combined) and combined >= 0:
        return {"state": "measured", "receipt_micros": round(combined * 1_000_000)}
    return {"state": "unavailable", "receipt_micros": None}


def observe_temper(
    root: Path,
    output: Path,
    run_id: UUID,
    timeout: float,
    *,
    resume: bool = False,
    source_id: str = "hillclimb-ar",
    harbor_records: tuple[dict, ...] = (),
    container_records: tuple[dict, ...] = (),
) -> dict:
    """Project the pinned Temper AR-swarm runner's checkpoint and settled summary into Glyph."""
    deadline = time.monotonic() + LIMITS.hillclimb_glyph_launch_wait_seconds
    previous = None
    run_text = str(run_id)
    with Writer(output, run_id) as writer:
        if not resume:
            writer.run(run_id, {"workload": "ar-swarm"})
        while time.monotonic() < deadline:
            try:
                checkpoint = _json_file(root / "temper_checkpoint.json")
                if (
                    checkpoint.get("schema") != "hillclimb.temper-checkpoint.v1"
                    or checkpoint.get("run_id") != run_text
                ):
                    raise ValueError("Temper checkpoint differs from the mounted run")
                if previous is None:
                    deadline = time.monotonic() + timeout
                machine = checkpoint["machine"]
                version = _non_negative_int(machine["version"])
                if version is None:
                    raise ValueError("Invalid Temper checkpoint version")
                champ_id = checkpoint.get("champion_id")
                champ_score = checkpoint.get("champion_score")
                incumbent = (
                    {
                        "id": str(champ_id),
                        "score": float(champ_score) if _finite_number(champ_score) else None,
                        "split": "validation",
                    }
                    if isinstance(champ_id, str) and champ_id
                    else None
                )
                snapshot: dict = {
                    "cursor": version + version,
                    "lifecycle": "running",
                    "shared_incumbent": incumbent,
                    "spend": {"state": "unavailable", "receipt_micros": None},
                    "held_out": None,
                    "workers": [],
                }
                if (root / "receipt.json").is_file():
                    receipt = _json_file(root / "receipt.json")
                    summary = _json_file(root / "summary.json")
                    if (
                        receipt.get("schema_version") != "synth.run.receipt.v2"
                        or receipt.get("run_id") != run_text
                        or receipt.get("algorithm") != "autoresearch-swarms"
                        or summary.get("run_id") != run_text
                        or summary.get("algorithm") != "autoresearch-swarms"
                        or summary.get("status") not in _TERMINAL
                    ):
                        raise ValueError("Temper settlement differs from the mounted run")
                    snapshot["cursor"] += 1
                    snapshot["lifecycle"] = summary["status"]
                    snapshot["spend"] = _temper_spend(receipt, summary)
                    best = summary.get("best_score")
                    final_champ = receipt.get("champion_policy_id") or champ_id
                    if isinstance(final_champ, str) and final_champ:
                        snapshot["shared_incumbent"] = {
                            "id": final_champ,
                            "score": float(best) if _finite_number(best) else (
                                float(champ_score) if _finite_number(champ_score) else None
                            ),
                            "split": "validation",
                        }
                    elif _finite_number(best):
                        snapshot["shared_incumbent"] = {"id": "best", "score": float(best), "split": "validation"}
                snapshot = _enrich_temper_snapshot(
                    snapshot, root, source_id, run_text, harbor_records, container_records
                )
                if snapshot != previous:
                    writer.emit(run_id, "hillclimb:ar-swarm", snapshot, delivery="authoritative")
                    previous = snapshot
                if snapshot["lifecycle"] in _TERMINAL:
                    return snapshot
            except (FileNotFoundError, json.JSONDecodeError):
                # The runner may have just opened a new file for its settlement.
                pass
            time.sleep(LIMITS.temper_glyph_follow_interval_seconds)
    raise TimeoutError("Temper Glyph observer reached its deadline")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_directory", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--timeout-seconds", type=float, default=600)
    parser.add_argument("--once", action="store_true", help="publish one bound readback")
    parser.add_argument("--expected-run", type=UUID, help="reserved Hillclimb run UUID")
    parser.add_argument("--temper-swarm", action="store_true", help="follow a Temper AR-swarm run")
    parser.add_argument("--resume", action="store_true", help="continue an existing Glyph producer directory")
    parser.add_argument("--hillclimb-cli", default="hillclimb", help="installed Hillclimb executable")
    parser.add_argument("--visuals-socket", type=Path, help="local Hillclimb run Unix socket")
    parser.add_argument("--subscription-log", type=Path, help="bounded official Codex rate-window receipt")
    args = parser.parse_args()
    if not 0 < args.timeout_seconds <= LIMITS.hillclimb_glyph_observer_timeout_max_seconds:
        parser.error("--timeout-seconds must be greater than 0 and no greater than "
                     f"{LIMITS.hillclimb_glyph_observer_timeout_max_seconds}")
    if args.resume and (args.expected_run is None or not any(args.output.glob("producers/*/*.ndjson"))):
        parser.error("--resume requires an expected run and existing Glyph producer records")
    if args.temper_swarm and args.expected_run is None:
        parser.error("--temper-swarm requires --expected-run")
    try:
        if args.temper_swarm:
            observe_temper(
                args.run_directory, args.output, args.expected_run,
                args.timeout_seconds, resume=args.resume,
            )
        else:
            observe(args.run_directory, args.output, timeout=args.timeout_seconds,
                    once=args.once, subscription_log=args.subscription_log, cli=args.hillclimb_cli,
                    visuals_socket=args.visuals_socket, expected_run=args.expected_run, resume=args.resume)
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as error:
        print(json.dumps({"error": {"service": "hillclimb-glyph", "stage": "observe",
                                   "code": "hillclimb_projection_refused", "detail": str(error)}}), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
