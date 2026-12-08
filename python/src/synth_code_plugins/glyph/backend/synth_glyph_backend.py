"""Glyph source projection and isolated version-one pack tool adapter."""

from __future__ import annotations

import json
import os
import re
import stat
import sys
from collections import Counter
from itertools import islice
from pathlib import Path
from subprocess import TimeoutExpired

COUNTS = ("ended", "planned", "judged", "queued", "running")
MAX_REQUEST_BYTES = 65_536
MAX_REPLY_BYTES = 33_280
MAX_SOURCE_BYTES = 64 * 1024 * 1024
MAX_SOURCE_ENTRIES = 4096
_SOURCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


class BackendError(Exception):
    def __init__(self, code: str, stage: str, cause: str):
        super().__init__(code)
        self.detail = {"code": code, "stage": stage, "cause": cause}


_EXTENSION_METRICS = {
    "harbor:step": "recorded steps",
    "containers:rollout": "recorded rollouts",
    "craftax:episode": "recorded episodes",
    "hillclimb:pareto": "pareto records",
}


def _extra_projection(projection):
    counts = Counter(event["kind"] for event in projection["extensions"])
    if "containers:rollout" in counts:
        counts["containers:rollout"] = len({
            event["subject"] for event in projection["extensions"]
            if event["kind"] == "containers:rollout"
        })
    metrics = [
        {"name": label, "value": counts[kind]}
        for kind, label in _EXTENSION_METRICS.items()
        if kind in counts
    ]
    latest_map = max(
        (event for event in projection["extensions"] if event["kind"] == "craftax:map"),
        key=lambda event: (event["seq"], event["event_id"]),
        default=None,
    )
    trial_maps: dict[str, dict] = {}
    for event in sorted(
        (event for event in projection["extensions"] if event["kind"] == "craftax:map"),
        key=lambda event: (event["seq"], event["event_id"]),
    ):
        body = event["body"]
        event_rows = body.get("rows")
        if (
            type(event_rows) is not list
            or not 1 <= len(event_rows) <= 24
            or any(type(row) is not str or not 1 <= len(row) <= 96 for row in event_rows)
            or len({len(row) for row in event_rows}) != 1
        ):
            continue
        event_step = body.get("step")
        if event_step is not None and (type(event_step) is not int or event_step < 0):
            continue
        keys = [
            key
            for key in (
                body.get("trial"),
                body.get("candidate"),
                body.get("rollout"),
                event.get("subject") if event.get("subject") != projection["run_id"] else None,
            )
            if isinstance(key, str) and 1 <= len(key) <= 95 and key.isprintable()
        ]
        for key in keys:
            if len(trial_maps) >= 32 and key not in trial_maps:
                del trial_maps[next(iter(trial_maps))]
            entry = {"rows": event_rows, "step": event_step}
            rollout_id = body.get("rollout")
            if isinstance(rollout_id, str) and 1 <= len(rollout_id) <= 95 and rollout_id.isprintable():
                entry["rollout"] = rollout_id
            trial_maps[key] = entry
    if latest_map is None:
        return metrics, [], None, None, {}
    rows = latest_map["body"].get("rows")
    if (
        type(rows) is not list
        or not 1 <= len(rows) <= 24
        or any(type(row) is not str or not 1 <= len(row) <= 96 for row in rows)
        or len({len(row) for row in rows}) != 1
    ):
        raise ValueError("Malformed Craftax map rows in Glyph projection")
    step = latest_map["body"].get("step")
    if step is not None and (type(step) is not int or step < 0):
        raise ValueError("Malformed Craftax map step")
    map_rollout = (
        latest_map["body"].get("trial")
        or latest_map["body"].get("candidate")
        or latest_map["body"].get("rollout")
    )
    if not (isinstance(map_rollout, str) and 1 <= len(map_rollout) <= 95 and map_rollout.isprintable()):
        map_rollout = None
    return metrics, rows, step, map_rollout, trial_maps


class WorkloadMismatch(ValueError):
    """A Glyph journal does not declare the workload required by its consumer."""


def _authoritative_snapshot(projection, kind: str, label: str):
    """Fold run-scoped authoritative snapshots by the originating monotonic cursor."""
    latest = None
    for event in projection["extensions"]:
        if (
            event["kind"] != kind
            or event["delivery"] != "authoritative"
            or event["subject"] != projection["run_id"]
        ):
            continue
        body = event["body"]
        cursor = body.get("cursor")
        if type(cursor) is not int or cursor < 0:
            raise ValueError(f"Invalid {label} cursor")
        if latest is None or cursor > latest["body"]["cursor"]:
            latest = event
        elif cursor == latest["body"]["cursor"]:
            if event["producer_id"] != latest["producer_id"] and body != latest["body"]:
                raise ValueError(f"Conflicting {label} producers at cursor {cursor}")
            if event["seq"] > latest["seq"]:
                latest = event
    return latest["body"] if latest is not None else None


def _hillclimb_progress(projection):
    """Fold run-scoped authoritative snapshots by the originating Hillclimb cursor."""
    return _authoritative_snapshot(projection, "hillclimb:progress", "Hillclimb progress")


def project_board(
    path: Path, *, required_workload: str | None = None
) -> tuple[str, dict]:
    from synth_glyph.cli import project

    projection = project(path)
    board = projection["board"]
    run = projection["records"].get(projection["run_id"], {}).get("body", {})
    if required_workload is not None and run.get("workload") != required_workload:
        raise WorkloadMismatch(f"Glyph journal does not declare workload {required_workload!r}")
    profile = run.get("workload", run.get("imported", run.get("operation", "job")))
    if profile not in ("gelo", "ohco", "mapo", "gepa", "mipro", "gepa-ai", "ar-single", "ar-swarm"):
        if "containers_target" in run:
            profile = "containers"
        elif profile == "react":
            profile = "harbor"
    profile = profile.lower() if isinstance(profile, str) else "job"
    hillclimb = _hillclimb_progress(projection) if profile in ("gepa", "gepa-ai") else None
    ar_single = (
        _authoritative_snapshot(projection, "hillclimb:ar-single", "AR-single")
        if profile == "ar-single"
        else None
    )
    ar_swarm = (
        _authoritative_snapshot(projection, "hillclimb:ar-swarm", "AR-swarm")
        if profile == "ar-swarm"
        else None
    )
    if profile == "gepa" and (
        hillclimb is not None
        or run.get("target")
        in {
            "craftax",
            "craftax-classic",
            "craftax-full",
        }
    ):
        profile = "craftax-gepa"
    extra_metrics, map_rows, map_step, map_rollout, trial_maps = _extra_projection(projection)
    if profile == "craftax-gepa" and map_step is not None:
        extra_metrics.insert(0, {"name": "craftax map step", "value": map_step})
    metrics = [
        {"name": f"{group} {name}", "value": value}
        for group in ("unavailable", "means", "termination")
        for name, value in sorted(board[group].items())
    ]
    return profile, {
        "run": projection["run_id"],
        **{key: board[key] for key in COUNTS},
        "metrics": [*extra_metrics, *metrics][:64],
        "map": map_rows,
        **({"map_rollout": map_rollout} if profile == "craftax-gepa" and map_rollout is not None else {}),
        **({"trial_maps": trial_maps} if profile == "craftax-gepa" and trial_maps else {}),
        **({"hillclimb": hillclimb} if hillclimb is not None else {}),
        **({"ar_single": ar_single} if ar_single is not None else {}),
        **({"ar_swarm": ar_swarm} if ar_swarm is not None else {}),
        "trials": list(
            islice(
                (
                    {
                        "id": key,
                        "status": item["termination"] or item["execution"] or "unknown",
                    }
                    for key, item in projection["records"].items()
                    if item["kind"] == "attempt"
                ),
                64,
            )
        ),
        "status": "working" if board["running"] or board["queued"] else "idle",
    }


def _source_path(root: Path, name: str) -> Path:
    if not root.is_absolute():
        raise BackendError("glyph_invalid_context", "scope", "state_dir must be absolute")
    source = root / name

    def inspect(path: Path) -> os.stat_result:
        info = path.lstat()
        if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
            raise BackendError("glyph_source_refused", "scope", "non-regular source entry")
        return info

    try:
        if not stat.S_ISDIR(inspect(root).st_mode):
            raise BackendError("glyph_invalid_context", "scope", "state_dir is not a directory")
        contents = [source]
        entries = 0
        size = 0
        while contents:
            path = contents.pop()
            entries += 1
            info = inspect(path)
            if stat.S_ISDIR(info.st_mode):
                with os.scandir(path) as children:
                    for child in children:
                        if entries + len(contents) >= MAX_SOURCE_ENTRIES:
                            raise BackendError("glyph_source_limit", "scope", "too many source entries")
                        contents.append(Path(child.path))
            else:
                size += info.st_size
                if size > MAX_SOURCE_BYTES:
                    raise BackendError("glyph_source_limit", "scope", "source exceeds byte limit")
    except FileNotFoundError:
        raise BackendError("glyph_source_missing", "scope", "source is absent from state_dir") from None
    except OSError as error:
        raise BackendError("glyph_source_unavailable", "scope", type(error).__name__) from None
    return source


def handle(request: object) -> dict:
    if (
        not isinstance(request, dict)
        or set(request) != {"version", "pack", "verb", "arguments", "context"}
        or type(request["version"]) is not int
        or request["version"] != 1
        or request["pack"] != "glyph"
    ):
        raise BackendError("glyph_invalid_request", "decode", "expected a version-one Glyph request")
    if request["verb"] != "status":
        raise BackendError("glyph_unknown_verb", "dispatch", "status is the only Glyph backend verb")
    arguments, context = request["arguments"], request["context"]
    if (
        not isinstance(arguments, dict)
        or set(arguments) != {"source"}
        or not isinstance(arguments["source"], str)
        or not _SOURCE.fullmatch(arguments["source"])
    ):
        raise BackendError("glyph_invalid_source", "decode", "source must be one relative name")
    if (
        not isinstance(context, dict)
        or set(context) != {"state_dir", "effect_id"}
        or not isinstance(context["state_dir"], str)
        or not context["state_dir"]
        or "\x00" in context["state_dir"]
        or not (context["effect_id"] is None or isinstance(context["effect_id"], str))
    ):
        raise BackendError("glyph_invalid_context", "decode", "expected state_dir and effect_id")
    source = arguments["source"]
    path = _source_path(Path(context["state_dir"]), source)
    try:
        _, board = project_board(path)
    except ImportError as error:
        raise BackendError("glyph_backend_unavailable", "fold", type(error).__name__) from None
    except TimeoutExpired:
        raise BackendError("glyph_fold_timed_out", "fold", "native fold exceeded its deadline") from None
    except (KeyError, ValueError, TypeError, OSError) as error:
        raise BackendError("glyph_fold_failed", "fold", type(error).__name__) from None
    if not board["run"]:
        raise BackendError("glyph_fold_failed", "fold", "source has no run identity")
    return {"source": source, "state": "connected", "data": board}


def main() -> None:
    # The imported SDK also supports a developer override. Isolated tools use
    # the locked wheel's own executable and its embedded digest.
    os.environ.pop("GLYPH_FOLD", None)
    try:
        data = sys.stdin.buffer.read(MAX_REQUEST_BYTES + 1)
        if len(data) > MAX_REQUEST_BYTES:
            raise BackendError("glyph_request_limit", "decode", "request exceeds byte limit")
        try:
            request = json.loads(data)
        except (ValueError, RecursionError):
            raise BackendError("glyph_invalid_request", "decode", "expected one JSON object") from None
        response = {"version": 1, "result": handle(request)}
        try:
            wire = json.dumps(response, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
        except (TypeError, ValueError):
            raise BackendError("glyph_invalid_projection", "encode", "projection is not JSON") from None
        if len(wire) + 1 > MAX_REPLY_BYTES:
            raise BackendError("glyph_reply_limit", "encode", "fold projection exceeds byte limit")
    except BackendError as error:
        wire = json.dumps({"version": 1, "error": error.detail})
    sys.stdout.write(wire + "\n")


if __name__ == "__main__":
    main()
