"""Follow one optimizer run's Glyph directory as a pack source (SYN-6629, SYN-6630).

A producer written through ``synth_code.glyph_progress.OptimizerRun`` keeps its displayed state
in ``<workload>:progress`` snapshots on the run subject. ``latest_run_snapshot`` reads the newest
one from a Glyph projection; ``follow_glyph`` re-projects the directory whenever its producer
files change, validates, binds the run once, refuses a run swap and publishes only on change.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from typing import Any

from synth_code.limits import LIMITS

from .contracts import Health

__all__ = ("GlyphSourceError", "follow_glyph", "latest_run_snapshot", "producer_signature")

_POLL_SECONDS = LIMITS.source_heartbeat_seconds / 10
_DECLARATION_WAIT_SECONDS = (
    LIMITS.script_launch_env_install_seconds_max + LIMITS.script_launch_timeout_seconds_max
)
_SCRIPT_TERMINAL = frozenset({"completed", "failed", "in_doubt", "cancelled"})


class GlyphSourceError(ValueError):
    """The Glyph directory is not one bounded run of the pack's workload."""


def latest_run_snapshot(fold: dict[str, Any], workload: str, label: str) -> dict[str, Any] | None:
    """The run's newest ``<workload>:progress`` body, or ``None`` before the first snapshot."""
    run = fold.get("run_id")
    if run is None:
        return None
    kind = f"{workload}:progress"
    rows = [extension for extension in fold["extensions"] if extension["subject"] == run]
    snapshots = [extension for extension in rows if extension["kind"] == kind]
    record = fold["records"].get(run)
    if record is None:
        # script_launch's supervisor may publish preparation before the optimizer declares the run.
        preparing = all(
            extension["kind"] == "script:progress"
            and extension["body"].get("lifecycle") not in _SCRIPT_TERMINAL
            for extension in rows
        )
        if preparing and rows and not fold["records"]:
            return None
        raise GlyphSourceError(f"{label} Glyph run declaration is missing")
    if record["body"].get("workload") != workload:
        raise GlyphSourceError(f"Glyph run is not a {label}")
    if not snapshots:
        return None
    # The fold does not keep write order; the one producer's seq does.
    if len({(extension["producer_id"], extension["epoch"]) for extension in snapshots}) != 1:
        raise GlyphSourceError(f"{label} has more than one Glyph producer")
    return max(snapshots, key=lambda extension: extension["seq"])["body"]


def producer_signature(path: Path) -> tuple[tuple[str, int], ...]:
    """Producer files and their sizes: the fold only changes when this does."""
    return tuple((str(file), file.stat().st_size) for file in sorted(path.glob("producers/*/*.ndjson")))


def follow_glyph(
    source: Any,
    endpoint: str | None,
    project_state: Callable[[Path], dict[str, Any] | None],
    *,
    label: str,
    payload_max: int,
    polls: int | None = None,
) -> None:
    """Publish ``project_state(directory)`` while it changes. ``polls`` bounds the loop (tests)."""
    if not endpoint:
        raise GlyphSourceError(f"{label} requires the run's Glyph directory")
    require_enabled = getattr(source, "require_enabled", None)
    if require_enabled:
        require_enabled()
    path = Path(endpoint).resolve(strict=True)
    if not path.is_dir():
        raise GlyphSourceError(f"{label} endpoint must be a Glyph directory")
    run = previous = signature = waiting_since = None
    heartbeat = 0.0
    remaining = polls
    while remaining is None or remaining > 0:
        if require_enabled:
            require_enabled()
        current = producer_signature(path)
        # No producer file yet: the producer has not started its run.
        data = None
        if current and current != signature:
            data = project_state(path)
            if require_enabled:
                require_enabled()
            signature = current
            if run is None and waiting_since is None:
                waiting_since = time.monotonic()
        if data is not None:
            raw = json.dumps(data, sort_keys=True, allow_nan=False).encode()
            if len(raw) > payload_max:
                raise GlyphSourceError(f"{label} snapshot exceeds the source byte bound")
            source.validate(data)
            if run is None:
                run = data["run"]
                source.bind_job(run, data)
            elif run != data["run"]:
                raise GlyphSourceError(f"{label} run identity changed")
            if raw != previous:
                source.fact(f"{source.job_key}-{sha256(raw).hexdigest()[:32]}", data)
                source.update(data)
                previous = raw
        if run is None and waiting_since is not None and time.monotonic() - waiting_since >= _DECLARATION_WAIT_SECONDS:
            raise GlyphSourceError(f"{label} Glyph run declaration timed out")
        if run is not None and time.monotonic() >= heartbeat:
            source.health(Health.CONNECTED)
            heartbeat = time.monotonic() + LIMITS.source_heartbeat_seconds
        if remaining is not None:
            remaining -= 1
            if remaining == 0:
                return
        time.sleep(_POLL_SECONDS)
