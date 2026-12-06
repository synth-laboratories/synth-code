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

__all__ = ["main", "observe"]

_BOARD_LIMIT = 32
_MAX_RECORD_BYTES = 16 * 1024 * 1024
_SENSOR_WINDOW = 16
_SENSOR_TAIL_BYTES = 64 * 1024
_TERMINAL = frozenset({"completed", "failed", "cancelled", "in_doubt"})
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
    if not 1 <= len(pairs) <= 256 or len({row["world"] for row in pairs}) != len(pairs):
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
        low is not None and (not math.isfinite(low) or not math.isfinite(high) or low > high)
    ):
        raise ValueError("Invalid confidence interval in Hillclimb results")
    return {"mean_delta": delta, "pairs": len(deltas), "ci_low": low, "ci_high": high,
            "ci_method": method if low is not None else None}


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
            or not 1 <= len(rows) <= 24
            or any(
                not isinstance(line, str) or not 1 <= len(line) <= 96 or not line.isprintable()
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


def _results(cli: str, root: Path, run_id: UUID, timeout: float) -> dict:
    result = subprocess.run(
        [cli, "results", str(run_id), "--directory", str(root), "--json"],
        capture_output=True, timeout=timeout, check=False,
    )
    if result.returncode:
        raise ValueError(f"Hillclimb results refused the run (exit {result.returncode})")
    if len(result.stdout) > _MAX_RECORD_BYTES:
        raise ValueError("Hillclimb results exceeds byte limit")
    payload = json.loads(result.stdout)
    if payload["schema_version"] != "hillclimb.cli.results.v1" or payload["run_id"] != str(run_id):
        raise ValueError("Hillclimb results schema or run identity mismatch")
    summary = payload["summary"]
    if not isinstance(summary, dict) or summary.get("run_id", str(run_id)) != str(run_id):
        raise ValueError("Hillclimb results summary identity mismatch")
    return summary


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
            or not 1 <= len(pairs) <= 256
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


def _lineage(result: dict | None) -> list[dict] | None:
    if result is None:
        return None
    rows = result["algo"]["decisions"][-_BOARD_LIMIT:]
    return [{
        "parent": row["parent"],
        "candidate": row["child"],
        "disposition": row["decision"],
    } for row in rows]


def _visuals_socket(root: Path, run_id: UUID, configured: Path | None) -> Path | None:
    home = Path(os.environ.get("HILLCLIMB_HOME", Path.home() / ".hillclimb")).expanduser()
    candidates = (
        (configured,)
        if configured is not None
        else (home / "sockets" / f"{run_id}.sock", root / "run.sock")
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


def _live_evidence(bundle: dict | None, run_id: UUID, summary: dict) -> dict | None:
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
            or not 0 <= time.time() - observed_at <= lifetime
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
                or not 1 <= len(parent) <= 95
                or (child is not None and (not isinstance(child, str) or not 1 <= len(child) <= 95))
                or not isinstance(decision, str)
                or not 1 <= len(decision) <= 48
            ):
                return None
            lineage.append({"parent": parent, "candidate": child, "disposition": decision})
    if seed is None and lineage is None:
        return None
    return {
        "event_seq": event_seq,
        "run_id": str(run_id),
        "evidence_schema": algo["evidence_schema"],
        "seed_score": seed,
        "lineage": lineage,
    }


def observe(
    root: Path, output: Path, *, timeout: float, once: bool,
    subscription_log: Path | None, cli: str = "hillclimb",
    visuals_socket: Path | None = None,
) -> None:
    root = root.resolve(strict=True)
    run_id = UUID(_json_file(root / "campaign.json")["run_id"])
    output.mkdir(parents=True)
    window = _window(subscription_log)
    deadline = time.monotonic() + timeout
    observed_dev_curve = []
    sensors = _SensorMaps(root)
    with Writer(output, run_id) as writer:
        writer.run(run_id, {"workload": "gepa", "target": "craftax"})
        previous, previous_map, last_visual = None, None, None
        while (remaining := deadline - time.monotonic()) > 0:
            summary = _results(cli, root, run_id, min(remaining, 10))
            status = summary["status"]
            cursor = summary["epoch"]
            result = _terminal_result(root, summary, run_id)
            native_dev = summary.get("dev")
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
                "spend_micros": summary.get("spent_micros") if summary.get("unknown_cost_ops") == 0 else None,
                "subscription_window": window,
                "held_out": _paired_result(result),
                "failures": summary.get("rollouts_failed"),
                "rollouts_completed": summary.get("rollouts_completed"),
            }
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
                    visual = _live_evidence(bundle, run_id, summary)
                    if visual is not None and (
                        last_visual is None
                        or visual["event_seq"] > last_visual["event_seq"]
                        or visual == last_visual
                    ):
                        last_visual = visual
                        progress["seed_score"] = visual["seed_score"]
                        progress["lineage"] = visual["lineage"]
                        progress["gepa_visual_evidence"] = {
                            key: visual[key] for key in ("run_id", "event_seq", "evidence_schema")
                        }
            native_map = sensors.poll()
            if native_map is not None and native_map != previous_map:
                writer.emit(run_id, "craftax:map", native_map, delivery="observational")
                previous_map = native_map
            if progress != previous:
                writer.emit(run_id, "hillclimb:progress", progress)
                previous = progress
            if once or status in _TERMINAL - {"completed"} or result is not None:
                return
            time.sleep(min(1, max(0, deadline - time.monotonic())))
    raise TimeoutError("Hillclimb Glyph observer reached its deadline")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_directory", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--timeout-seconds", type=float, default=600)
    parser.add_argument("--once", action="store_true", help="publish one bound readback")
    parser.add_argument("--hillclimb-cli", default="hillclimb", help="installed Hillclimb executable")
    parser.add_argument("--visuals-socket", type=Path, help="local Hillclimb run Unix socket")
    parser.add_argument("--subscription-log", type=Path, help="bounded official Codex rate-window receipt")
    args = parser.parse_args()
    if not 0 < args.timeout_seconds <= 3600:
        parser.error("--timeout-seconds must be greater than 0 and no greater than 3600")
    try:
        observe(args.run_directory, args.output, timeout=args.timeout_seconds,
                once=args.once, subscription_log=args.subscription_log, cli=args.hillclimb_cli,
                visuals_socket=args.visuals_socket)
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as error:
        print(json.dumps({"error": {"service": "hillclimb-glyph", "stage": "observe",
                                   "code": "hillclimb_projection_refused", "detail": str(error)}}), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
