"""Read retained managed-run receipts and publish safe Glyph monitor fields."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from .glyph_progress import OptimizerRun
from .limits import LIMITS
from .managed_runs import (
    ManagedRunError,
    ManagedRunErrorCode,
    ManagedRunRecord,
    ManagedRunState,
    discover_river_readonly,
)

__all__ = (
    "RunObservation",
    "load_receipt",
    "observe",
    "observe_river_discovery",
    "publish",
)

_RECEIPT_BYTES_MAX = LIMITS.mcp_result_bytes_max
_EXACT_GLYPH_INTEGER_MAX = 2**53
_WORKLOAD = "managed-run"


@dataclass(frozen=True, slots=True)
class RunObservation:
    record: ManagedRunRecord
    sha256: str


def load_receipt(path: Path, sha256: str) -> RunObservation:
    """Read an owner-selected regular file and verify its bytes against the retained pin."""
    return RunObservation(
        ManagedRunRecord.from_dict(_load_object(path, sha256)), sha256
    )


def observe_river_discovery(path: Path, sha256: str) -> dict:
    """Read retained provider identity and credential availability without provider I/O."""
    discovery = discover_river_readonly(_load_object(path, sha256))
    return {
        "provider_id": discovery.provider_id,
        "observed_at_utc": discovery.discovered_at_utc,
        "credential_availability_at_discovery": discovery.credential_availability.value,
        "run_count": len(discovery.run_ids),
        "stream_count": len(discovery.stream_refs),
        "checkpoint_count": len(discovery.checkpoint_refs),
        "access_mode": discovery.access_mode.value,
        "receipt_sha256": sha256,
    }


def _load_object(path: Path, sha256: str) -> object:
    if re.fullmatch(r"[0-9a-f]{64}", sha256) is None:
        raise ManagedRunError(
            ManagedRunErrorCode.INVALID_DIGEST, "receipt pin requires SHA-256"
        )
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ManagedRunError(
                    ManagedRunErrorCode.INVALID_FIELD, "receipt must be a regular file"
                )
            raw = stream.read(_RECEIPT_BYTES_MAX + 1)
    except OSError as error:
        raise ManagedRunError(
            ManagedRunErrorCode.INVALID_FIELD, "cannot open managed-run receipt"
        ) from error
    if len(raw) > _RECEIPT_BYTES_MAX:
        raise ManagedRunError(
            ManagedRunErrorCode.INVALID_FIELD, "receipt exceeds its byte limit"
        )
    if not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), sha256):
        raise ManagedRunError(
            ManagedRunErrorCode.INVALID_DIGEST, "receipt differs from its SHA-256 pin"
        )
    try:
        payload = json.loads(raw, object_pairs_hook=_unique_fields)
    except (ValueError, UnicodeError, RecursionError) as error:
        raise ManagedRunError(
            ManagedRunErrorCode.INVALID_FIELD,
            "receipt is not a valid managed-run JSON record",
        ) from error
    return payload


def observe(observation: RunObservation) -> dict:
    """Display known measurements without publishing provider URLs or credential fields."""
    record = observation.record
    units = set()
    measurements = []
    for measurement in record.measurements:
        identity = (measurement.name, measurement.unit)
        if identity in units:
            raise ManagedRunError(
                ManagedRunErrorCode.DUPLICATE_ID, "duplicate managed-run measurement"
            )
        units.add(identity)
        measurements.append(
            {
                "name": measurement.name,
                "unit": measurement.unit.value,
                "value": measurement.value,
                "cap": measurement.cap,
                "unavailable_reason": measurement.unavailable_reason,
            }
        )
    return {
        "provider": record.provider.value,
        "access_mode": record.access_mode.value,
        "run_kind": record.run_kind.value,
        "state": record.state.value,
        "generation": record.generation,
        "receipt_sha256": observation.sha256,
        "cost_usd_micros": record.cost_usd_micros,
        "cost_cap_usd_micros": record.cost_cap_usd_micros,
        "unavailable_cost_reason": record.unavailable_cost_reason,
        "settlement": record.settlement_receipt.status.value
        if record.settlement_receipt
        else None,
        "cancel_confirmed": record.cancel_receipt.terminal_confirmed
        if record.cancel_receipt
        else None,
        "checkpoints": [item.checkpoint_type.value for item in record.checkpoints],
        "artifacts": len(record.artifacts),
        "measurements": measurements,
    }


def publish(observation: RunObservation, glyph: Path | None = None) -> dict:
    """Publish a verified receipt in an approved script's Glyph run or an explicit directory."""
    data = observe(observation)
    record = observation.record
    producer = OptimizerRun.at(
        glyph, _WORKLOAD, run_body={"provider": record.provider.value}
    )
    try:
        producer.start(data)
        for measurement in record.measurements:
            if (
                measurement.value is not None
                and measurement.value <= _EXACT_GLYPH_INTEGER_MAX
            ):
                producer.measure(
                    f"{record.provider.value}.{measurement.unit.value}.{measurement.name}",
                    measurement.value,
                    measurement.unit.value,
                )
        if (
            record.cost_usd_micros is not None
            and record.cost_usd_micros <= _EXACT_GLYPH_INTEGER_MAX
        ):
            producer.measure(
                f"{record.provider.value}.cost_usd_micros",
                record.cost_usd_micros,
                "usd_micros",
            )
        if record.state is ManagedRunState.COMPLETED:
            producer.complete(data)
        elif record.state is ManagedRunState.FAILED:
            producer.fail(data, "provider_reported_failure")
    finally:
        producer.close()
    return {"glyph_run": str(producer.run_id), **data}


def _unique_fields(items: list[tuple[str, object]]) -> dict:
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("duplicate JSON field")
    return result
