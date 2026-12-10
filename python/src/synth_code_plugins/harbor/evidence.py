"""Bounded, fail-closed evidence importer for retained Harbor job directories.

Verifier summaries must carry a bounded JSON object of finite numbers and short
strings; single-level mappings of short bucket keys to finite numeric counts
(such as Rogue's ``worlds_with_depth_ge`` and ``worlds_with_scout_ge``) are
flattened to ``"<field>.<bucket>"``. ``per_world`` rows and world IDs are never
emitted; when no sealed suite file or explicit digest is supplied, sorted world
IDs are hashed locally with a domain prefix solely for comparability checks.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from synth_code_plugins._sdk.backend_process import BackendRefused
from synth_code_plugins.harbor.states import (
    build_trial_states,
    canonical_float,
    classify_trial_status,
    read_directory_stop_marker,
)

__all__ = [
    "MAX_PUBLIC_CHECKS_READ",
    "bounded_read",
    "compare_jobs",
    "estimated",
    "fit_payload_budget",
    "in_doubt_board",
    "measured",
    "open_directory",
    "open_regular",
    "read_launch_cost",
    "read_suite_file_digest",
    "read_trial_evidence",
    "unavailable",
]

MAX_PUBLIC_CHECKS_READ = 256
_MAX_ATTEMPT_DIRS = 4096
_MAX_PUBLIC_CHECK_ERRORS = 16
_MAX_SUMMARY_BYTES = 2 * 1024 * 1024
_MAX_SUITE_BYTES = 4 * 1024 * 1024
_MAX_POLICY_BYTES = 4 * 1024 * 1024
_MAX_LAUNCH_BYTES = 256 * 1024
_MAX_ERROR_BYTES = 8 * 1024
_MAX_REWARD_BYTES = 128
_MAX_REWARD_JSON_BYTES = 64 * 1024
_REPORTED_COST_KINDS = frozenset({"reported", "measured", "provider", "actual"})
_ESTIMATED_COST_KINDS = frozenset({"estimated", "estimate", "inferred", "local_estimate"})
_MAX_SUMMARY_KEYS = 64
_MAX_AGGREGATES = 48
_MAX_BUCKET_KEYS = 32
_MAX_KEY_LEN = 64
_MAX_BUCKET_KEY_LEN = 32
_MAX_TEXT_LEN = 128
_MAX_MESSAGE_LEN = 200
_MAX_GRADE_ERROR_LEN = 200
_MAX_PAYLOAD_BYTES = 32768
_REWARD_TOL = 1e-12
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_PUBLIC_CHECKS_PROVENANCE = "agent_workspace_self_reported"
_INVALID_POLICY_MARKERS = (
    "no submission/",
    "missing policy",
    "policy.rs not found",
    "failed to compile",
    "compile error",
    "compilation failed",
    "invalid policy",
)
_RESERVED_SUMMARY_KEYS = frozenset(
    {"schema", "score", "worlds", "per_world", "sealed_suite_sha256", "metric", "metric_name", "unit", "scale"}
)
_PER_WORLD_HASH_PREFIX = b"harbor-per-world-ids-v1:"


def _refuse(code: str, cause: str, *, stage: str = "evidence") -> BackendRefused:
    return BackendRefused(code, stage, cause)


def measured(value: float) -> dict[str, Any]:
    """Return Glyph's measured quantity shape without coercing types."""
    return {"kind": "measured", "value": value}


def estimated(value: float, *, basis: str | None = None) -> dict[str, Any]:
    """Return an explicitly tagged estimated quantity shape distinct from reported measurements."""
    doc: dict[str, Any] = {"kind": "estimated", "value": value}
    if basis is not None:
        doc["basis"] = basis
    return doc


def unavailable(reason: str) -> dict[str, str]:
    """Return Glyph's unavailable quantity shape."""
    return {"kind": "unavailable", "reason": reason}


@contextmanager
def open_directory(path, *, parent: int | None = None):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def open_regular(directory: int, name: str):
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


def bounded_read(stream, limit: int) -> bytes:
    if os.fstat(stream.fileno()).st_size > limit:
        raise ValueError("Harbor output exceeded its byte budget")
    raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("Harbor output exceeded its byte budget")
    return raw


def _is_finite_number(value: object) -> bool:
    if type(value) is int:
        return value.bit_length() <= 64
    return type(value) is float and math.isfinite(value)


def _is_nonneg_int(value: object) -> bool:
    return type(value) is int and 0 <= value and value.bit_length() <= 64


def _opt_text(value: object, limit: int = _MAX_TEXT_LEN) -> str | None:
    if isinstance(value, str) and value:
        return value[:limit]
    return None


def _parse_json_object(raw: bytes, code: str, cause: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise _refuse(code, cause) from error
    if not isinstance(parsed, dict):
        raise _refuse(code, cause)
    return parsed


def _read_optional_file(directory: int, name: str, limit: int) -> bytes | None:
    try:
        with open_regular(directory, name) as stream:
            return bounded_read(stream, limit)
    except FileNotFoundError:
        return None


def read_suite_file_digest(path: Path) -> tuple[str, str]:
    """Hash an explicit sealed suite file without following a leaf symlink."""
    with open_directory(path.parent) as directory, open_regular(directory, path.name) as stream:
        raw = bounded_read(stream, _MAX_SUITE_BYTES)
    return hashlib.sha256(raw).hexdigest(), "sealed_suite_file"


def read_launch_cost(path: Path) -> dict[str, Any]:
    """Read optional incremental cost bounds from a launch-request JSON file."""
    with open_directory(path.parent) as directory, open_regular(directory, path.name) as stream:
        raw = bounded_read(stream, _MAX_LAUNCH_BYTES)
    return _extract_launch_cost(raw)


def _extract_launch_cost(raw: bytes) -> dict[str, Any]:
    doc = _parse_json_object(raw, "harbor_launch_request_invalid", "expected_json_object")
    cost: dict[str, Any] = {}
    expected = doc.get("expected_incremental_usd")
    if expected is not None:
        if not _is_finite_number(expected) or expected < 0:
            raise _refuse("harbor_cost_invalid", "expected_incremental_usd_invalid")
        cost["expected_incremental_usd"] = measured(expected)
    cap = doc.get("cap_incremental_usd")
    if cap is None:
        cap = doc.get("max_incremental_usd")
    if cap is not None:
        if not _is_finite_number(cap) or cap < 0:
            raise _refuse("harbor_cost_invalid", "cap_incremental_usd_invalid")
        cost["cap_incremental_usd"] = measured(cap)
    return cost


def _read_root_launch_cost(directory: int) -> dict[str, Any] | None:
    raw = _read_optional_file(directory, "launch-request.json", _MAX_LAUNCH_BYTES)
    return None if raw is None else _extract_launch_cost(raw)


def _parse_iso(value: object) -> datetime:
    if not isinstance(value, str) or not value:
        raise _refuse("harbor_timing_invalid", "invalid_iso_timestamp")
    try:
        return datetime.fromisoformat(value)
    except ValueError as error:
        raise _refuse("harbor_timing_invalid", "invalid_iso_timestamp") from error


def _span_seconds(section: object) -> dict[str, Any]:
    if not isinstance(section, dict):
        return unavailable("not_measured")
    started = section.get("started_at")
    finished = section.get("finished_at")
    if started is None or finished is None:
        return unavailable("not_measured")
    start_dt = _parse_iso(started)
    end_dt = _parse_iso(finished)
    if (start_dt.tzinfo is None) != (end_dt.tzinfo is None):
        raise _refuse("harbor_timing_invalid", "mixed_timestamp_timezone")
    elapsed = (end_dt - start_dt).total_seconds()
    if not math.isfinite(elapsed) or elapsed < 0:
        raise _refuse("harbor_timing_invalid", "negative_duration")
    return measured(round(elapsed, 6))


def _extract_identity(result: dict[str, Any], config: dict[str, Any] | None) -> dict[str, str]:
    agent_info = result.get("agent_info") if isinstance(result.get("agent_info"), dict) else {}
    model_info = agent_info.get("model_info") if isinstance(agent_info.get("model_info"), dict) else {}
    res_cfg = result.get("config") if isinstance(result.get("config"), dict) else {}
    cfg_agent = res_cfg.get("agent") if isinstance(res_cfg.get("agent"), dict) else {}
    kwargs = cfg_agent.get("kwargs") if isinstance(cfg_agent.get("kwargs"), dict) else {}
    effort = kwargs.get("reasoning_effort")
    if effort is None and isinstance(config, dict):
        file_agent = config.get("agent") if isinstance(config.get("agent"), dict) else {}
        file_kwargs = file_agent.get("kwargs") if isinstance(file_agent.get("kwargs"), dict) else {}
        effort = file_kwargs.get("reasoning_effort")
    candidates = {
        "id": _opt_text(result.get("id")),
        "task_name": _opt_text(result.get("task_name")),
        "trial_name": _opt_text(result.get("trial_name")),
        "agent_name": _opt_text(agent_info.get("name")),
        "agent_version": _opt_text(agent_info.get("version")),
        "model_name": _opt_text(model_info.get("name")),
        "reasoning_effort": _opt_text(effort, 32),
    }
    return {key: val for key, val in candidates.items() if val is not None}


def _extract_named_scores(
    mapping: dict[str, Any],
    *,
    cause: str,
) -> dict[str, int | float]:
    if not mapping or len(mapping) > _MAX_AGGREGATES:
        raise _refuse("harbor_reward_invalid", cause)
    scores: dict[str, int | float] = {}
    for key in sorted(mapping):
        lowered = key.lower() if type(key) is str else ""
        if (
            type(key) is not str
            or not 0 < len(key) <= _MAX_KEY_LEN
            or "world_id" in lowered
            or lowered.startswith("per_world")
        ):
            raise _refuse("harbor_reward_invalid", cause)
        val = mapping[key]
        if not _is_finite_number(val):
            raise _refuse("harbor_reward_invalid", cause)
        scores[key] = val
    return scores


def _extract_result_rewards(
    result: dict[str, Any],
) -> tuple[int | float | None, dict[str, int | float] | None]:
    verifier_result = result.get("verifier_result")
    if verifier_result is None:
        return None, None
    if not isinstance(verifier_result, dict):
        raise _refuse("harbor_reward_invalid", "verifier_result_not_object")
    rewards = verifier_result.get("rewards")
    if rewards is None:
        return None, None
    if not isinstance(rewards, dict):
        raise _refuse("harbor_reward_invalid", "rewards_not_object")
    if "reward" in rewards:
        reward = rewards["reward"]
        if reward is None:
            return None, None
        if not _is_finite_number(reward):
            raise _refuse("harbor_reward_invalid", "result_reward_not_finite_number")
        return reward, None
    if not rewards:
        return None, None
    return None, _extract_named_scores(rewards, cause="result_reward_not_finite_number")


def _extract_outcome(
    result: dict[str, Any],
    raw_reward: float | None,
    named_scores: dict[str, int | float] | None = None,
) -> tuple[dict[str, Any], bool]:
    exc = result.get("exception_info")
    failed = exc is not None
    outcome: dict[str, Any] = {}
    reward_valid = result.get("reward_valid")
    if type(reward_valid) is bool:
        outcome["reward_valid"] = reward_valid
    elif failed:
        outcome["reward_valid"] = False
    if isinstance(exc, dict):
        exc_type = _opt_text(exc.get("exception_type") or exc.get("type")) or "UnknownError"
        outcome["exception_type"] = exc_type
        exc_msg = _opt_text(exc.get("exception_message") or exc.get("message"), _MAX_MESSAGE_LEN)
        if exc_msg is not None:
            outcome["exception_message"] = exc_msg
    elif failed:
        outcome["exception_type"] = _opt_text(exc) or "UnknownError"
    if failed:
        outcome["reward"] = unavailable("trial_failed")
    elif outcome.get("reward_valid") is False:
        outcome["reward"] = unavailable("reward_invalid")
    elif raw_reward is not None:
        outcome["reward"] = measured(raw_reward)
    elif named_scores:
        outcome["reward"] = {"kind": "multi_score", "scores": dict(named_scores)}
        outcome["scores"] = dict(named_scores)
    else:
        outcome["reward"] = unavailable("not_measured")
    return outcome, failed


def _extract_usage(result: dict[str, Any]) -> dict[str, Any]:
    agent_result = result.get("agent_result")
    if agent_result is not None and not isinstance(agent_result, dict):
        raise _refuse("harbor_usage_invalid", "agent_result_not_object")
    section = agent_result or {}
    usage: dict[str, Any] = {"source": "harbor_result"}
    # Keep cache tokens separate from input tokens; never sum them.
    for field in ("n_input_tokens", "n_output_tokens", "n_cache_tokens"):
        raw = section.get(field)
        if raw is None:
            usage[field] = unavailable("not_reported")
        elif _is_nonneg_int(raw):
            usage[field] = measured(raw)
        else:
            raise _refuse("harbor_usage_invalid", f"{field}_not_nonnegative_int")
    return usage


def _validate_nonneg_cost(value: object, cause: str) -> int | float:
    if not _is_finite_number(value) or value < 0:
        raise _refuse("harbor_cost_invalid", cause)
    return value


def _extract_cost(result: dict[str, Any], launch_cost: dict[str, Any] | None) -> dict[str, Any]:
    agent_result = result.get("agent_result") if isinstance(result.get("agent_result"), dict) else {}
    raw_kind = (
        agent_result.get("cost_status")
        or agent_result.get("cost_kind")
        or agent_result.get("cost_source")
        or agent_result.get("cost_basis")
    )
    marked_estimated = agent_result.get("cost_is_estimated") is True or agent_result.get("cost_estimated") is True
    basis: str | None = None
    if raw_kind is not None:
        if not isinstance(raw_kind, str) or not raw_kind.strip():
            raise _refuse("harbor_cost_invalid", "cost_status_invalid")
        normalized_kind = raw_kind.strip().lower()
        if normalized_kind in _ESTIMATED_COST_KINDS:
            marked_estimated = True
            basis = _opt_text(normalized_kind, 64)
        elif normalized_kind not in _REPORTED_COST_KINDS:
            raise _refuse("harbor_cost_invalid", "cost_status_invalid")
    raw_cost = agent_result.get("cost_usd")
    raw_estimated = agent_result.get("estimated_cost_usd")
    if raw_estimated is None:
        raw_estimated = agent_result.get("cost_estimate_usd")
    cost: dict[str, Any] = {}
    if isinstance(raw_cost, dict):
        kind = raw_cost.get("kind")
        val = raw_cost.get("value")
        entry_basis = _opt_text(raw_cost.get("basis"), 64) or basis
        if kind == "estimated":
            cost["reported_usd"] = unavailable("estimated_only")
            cost["estimated_usd"] = estimated(
                _validate_nonneg_cost(val, "estimated_cost_usd_invalid"),
                basis=entry_basis,
            )
        elif kind in _REPORTED_COST_KINDS:
            cost["reported_usd"] = measured(_validate_nonneg_cost(val, "reported_cost_usd_invalid"))
        elif kind == "unavailable":
            reason = _opt_text(raw_cost.get("reason"), 64) or "not_reported_by_harbor"
            cost["reported_usd"] = unavailable(reason)
        else:
            raise _refuse("harbor_cost_invalid", "cost_status_invalid")
    elif raw_cost is not None:
        if marked_estimated:
            cost["reported_usd"] = unavailable("estimated_only")
            cost["estimated_usd"] = estimated(
                _validate_nonneg_cost(raw_cost, "estimated_cost_usd_invalid"),
                basis=basis,
            )
        else:
            cost["reported_usd"] = measured(_validate_nonneg_cost(raw_cost, "reported_cost_usd_invalid"))
    if raw_estimated is not None and "estimated_usd" not in cost:
        cost["estimated_usd"] = estimated(
            _validate_nonneg_cost(raw_estimated, "estimated_cost_usd_invalid"),
            basis=basis,
        )
    if "reported_usd" not in cost:
        reason = "estimated_only" if "estimated_usd" in cost else "not_reported_by_harbor"
        cost["reported_usd"] = unavailable(reason)
    if launch_cost:
        cost.update(launch_cost)
    return cost


def _hash_per_world_ids(per_world: object) -> tuple[str, str] | None:
    if per_world is None:
        return None
    if not isinstance(per_world, list):
        raise _refuse("harbor_verifier_summary_invalid", "per_world_must_be_list")
    if not per_world:
        return None
    ids: list[str] = []
    for row in per_world:
        if not isinstance(row, dict):
            return None
        wid = row.get("world_id")
        if isinstance(wid, str) and wid:
            ids.append(wid)
        elif type(wid) is int:
            ids.append(str(wid))
        else:
            return None
    encoded = json.dumps(sorted(ids), separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(_PER_WORLD_HASH_PREFIX + encoded).hexdigest(), "world_set_digest"


def _extract_aggregates(summary: dict[str, Any]) -> dict[str, int | float | str]:
    if len(summary) > _MAX_SUMMARY_KEYS:
        raise _refuse("harbor_verifier_summary_invalid", "too_many_summary_keys")
    aggregates: dict[str, int | float | str] = {}
    for key in sorted(summary):
        if key in _RESERVED_SUMMARY_KEYS:
            continue
        if not key or len(key) > _MAX_KEY_LEN:
            raise _refuse("harbor_verifier_summary_invalid", "summary_key_length_invalid")
        lowered = key.lower()
        if "world_id" in lowered or lowered.startswith("per_world"):
            raise _refuse("harbor_verifier_summary_invalid", "forbidden_per_world_key")
        val = summary[key]
        if _is_finite_number(val) or type(val) is str and len(val) <= _MAX_TEXT_LEN:
            aggregates[key] = val
        elif type(val) is dict:
            if len(val) > _MAX_BUCKET_KEYS:
                raise _refuse("harbor_verifier_summary_invalid", "too_many_bucket_keys")
            for subkey in sorted(val):
                if (
                    type(subkey) is not str
                    or not 0 < len(subkey) <= _MAX_BUCKET_KEY_LEN
                    or "world_id" in subkey.lower()
                ):
                    raise _refuse("harbor_verifier_summary_invalid", "bucket_key_invalid")
                flat_key = f"{key}.{subkey}"
                if len(flat_key) > _MAX_KEY_LEN:
                    raise _refuse("harbor_verifier_summary_invalid", "bucket_key_invalid")
                subval = val[subkey]
                if not _is_finite_number(subval):
                    raise _refuse("harbor_verifier_summary_invalid", "nested_aggregate_not_allowed")
                aggregates[flat_key] = subval
        else:
            raise _refuse("harbor_verifier_summary_invalid", "aggregate_value_not_allowed")
        if len(aggregates) > _MAX_AGGREGATES:
            raise _refuse("harbor_verifier_summary_invalid", "too_many_aggregate_entries")
    return aggregates


def _parse_reward_txt(raw: bytes) -> float:
    try:
        token = raw.decode("utf-8").strip()
    except UnicodeDecodeError as error:
        raise _refuse("harbor_reward_invalid", "reward_txt_not_utf8") from error
    if not token or token.lower() in {"nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity"}:
        raise _refuse("harbor_reward_invalid", "reward_txt_not_finite_number")
    try:
        number = float(token)
    except ValueError as error:
        raise _refuse("harbor_reward_invalid", "reward_txt_not_finite_number") from error
    if not math.isfinite(number):
        raise _refuse("harbor_reward_invalid", "reward_txt_not_finite_number")
    return number


def _parse_reward_json(
    raw: bytes,
) -> tuple[int | float | None, dict[str, int | float] | None]:
    doc = _parse_json_object(raw, "harbor_reward_invalid", "reward_json_malformed")
    if "reward" in doc:
        reward = doc["reward"]
        if not _is_finite_number(reward):
            raise _refuse("harbor_reward_invalid", "reward_json_not_finite_number")
        return reward, None
    return None, _extract_named_scores(doc, cause="reward_json_scores_invalid")


def _verify_named_scores(
    left: dict[str, int | float],
    right: dict[str, int | float],
    cause: str,
) -> None:
    if left.keys() != right.keys():
        raise _refuse("harbor_receipt_mismatch", cause)
    for key in left:
        if not math.isclose(float(left[key]), float(right[key]), rel_tol=_REWARD_TOL, abs_tol=_REWARD_TOL):
            raise _refuse("harbor_receipt_mismatch", cause)


def _extract_metric_meta(doc: dict[str, Any], target: dict[str, Any]) -> None:
    metric = _opt_text(doc.get("metric") if doc.get("metric") is not None else doc.get("metric_name"))
    unit = _opt_text(doc.get("unit") if doc.get("unit") is not None else doc.get("scale"), 64)
    if metric is not None:
        target["metric"] = metric
    if unit is not None:
        target["unit"] = unit


def _parse_public_check(number: int, raw: bytes) -> dict[str, Any]:
    doc = _parse_json_object(raw, "harbor_public_check_invalid", f"check_{number}_malformed")
    score = doc.get("score")
    worlds = doc.get("worlds")
    if not _is_finite_number(score):
        raise _refuse("harbor_public_check_invalid", f"check_{number}_score_invalid")
    if not _is_nonneg_int(worlds):
        raise _refuse("harbor_public_check_invalid", f"check_{number}_worlds_invalid")
    raw_digest = doc.get("policy_sha256")
    digest = (
        raw_digest
        if isinstance(raw_digest, str) and _SHA256_RE.fullmatch(raw_digest)
        else None
    )
    entry_doc: dict[str, Any] = {
        "name": f"public check {number}",
        "check_number": number,
        "score": measured(score),
        "worlds": worlds,
        "policy_sha256_known": digest is not None,
        **({"policy_sha256": digest} if digest is not None else {}),
    }
    _extract_metric_meta(doc, entry_doc)
    return entry_doc


def _read_public_checks(verifier_fd: int, cap: int) -> dict[str, Any] | None:
    try:
        attempts_fd = os.open("attempts", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=verifier_fd)
    except FileNotFoundError:
        return None
    numbered: list[tuple[int, str]] = []
    errors: list[dict[str, Any]] = []
    invalid_count = 0
    try:
        with os.scandir(attempts_fd) as entries:
            for index, entry in enumerate(entries):
                if index >= _MAX_ATTEMPT_DIRS:
                    raise _refuse("harbor_attempts_limit", "too_many_attempt_directories")
                if entry.name.isascii() and entry.name.isdigit():
                    if entry.is_symlink():
                        raise OSError("Harbor attempt entry must not be a symlink")
                    if entry.is_dir(follow_symlinks=False):
                        numbered.append((int(entry.name), entry.name))
        numbered.sort()
        omitted = max(0, len(numbered) - cap)
        selected = numbered[omitted:]
        count = 0
        worlds_seen: set[int] = set()
        all_digests_known = True
        latest: dict[str, Any] | None = None
        best: dict[str, Any] | None = None
        for number, name in selected:
            try:
                with open_directory(name, parent=attempts_fd) as attempt_fd:
                    raw = _read_optional_file(attempt_fd, "summary.json", _MAX_SUMMARY_BYTES)
                if raw is None:
                    continue
                entry_doc = _parse_public_check(number, raw)
            except (BackendRefused, ValueError) as error:
                code = error.code if isinstance(error, BackendRefused) else "harbor_public_check_invalid"
                cause = error.cause if isinstance(error, BackendRefused) else f"check_{number}_unreadable"
                invalid_count += 1
                if len(errors) < _MAX_PUBLIC_CHECK_ERRORS:
                    errors.append(
                        {
                            "name": f"public check {number}",
                            "check_number": number,
                            "disposition": "invalid",
                            "code": code[:64],
                            "cause": cause[:_MAX_TEXT_LEN],
                        }
                    )
                continue
            if not entry_doc["policy_sha256_known"]:
                all_digests_known = False
            count += 1
            worlds_seen.add(entry_doc["worlds"])
            latest = entry_doc
            if best is None or entry_doc["score"]["value"] > best["score"]["value"]:
                best = entry_doc
    finally:
        os.close(attempts_fd)
    if count == 0 and omitted == 0 and invalid_count == 0:
        return None
    summary_doc: dict[str, Any] = {
        "count": count,
        "omitted_count": omitted,
        "cap": cap,
        "worlds_per_check": next(iter(worlds_seen)) if len(worlds_seen) == 1 else None,
        "policy_digest_recorded": count > 0 and all_digests_known,
        "provenance": _PUBLIC_CHECKS_PROVENANCE,
    }
    if omitted > 0 and selected:
        summary_doc["inspected_range"] = [selected[0][0], selected[-1][0]]
    if invalid_count > 0:
        summary_doc["disposition"] = "partial" if count > 0 else "invalid"
        summary_doc["invalid_count"] = invalid_count
        summary_doc["errors"] = errors
    if latest is not None:
        summary_doc["latest"] = latest
    if best is not None:
        summary_doc["best"] = best
    return summary_doc


def _verify_receipts(receipts: list[tuple[str, float]]) -> None:
    for index, (left_name, left_val) in enumerate(receipts):
        for right_name, right_val in receipts[index + 1 :]:
            if not math.isclose(left_val, right_val, rel_tol=_REWARD_TOL, abs_tol=_REWARD_TOL):
                raise _refuse("harbor_receipt_mismatch", f"{left_name}_disagrees_with_{right_name}")


def _parse_grade_error(raw: bytes) -> tuple[str, str]:
    decoded = raw.decode("utf-8", errors="replace")
    printable = "".join(ch if ch.isprintable() else " " for ch in decoded)
    collapsed = " ".join(printable.split())
    if not collapsed:
        return "not_graded", "verifier error.txt present"
    bounded = collapsed[:_MAX_GRADE_ERROR_LEN]
    lowered = bounded.lower()
    if any(marker in lowered for marker in _INVALID_POLICY_MARKERS):
        return "invalid_policy", bounded
    return "not_graded", bounded


def _valid_sha256(value: object) -> str | None:
    return value if isinstance(value, str) and _SHA256_RE.fullmatch(value) else None


def _incomparable_reason(
    sealed: dict[str, Any],
    check: dict[str, Any],
    sealed_val: float,
    pub_val: float,
) -> str | None:
    sealed_digest = _valid_sha256(sealed.get("policy_sha256"))
    if sealed_digest is None:
        return "sealed_policy_digest_missing"
    pub_digest = _valid_sha256(check.get("policy_sha256"))
    if pub_digest is None:
        return "policy_digest_missing"
    if pub_digest != sealed_digest:
        return "policy_digest_mismatch"
    if sealed.get("metric") != check.get("metric"):
        return "metric_mismatch"
    if sealed.get("unit") != check.get("unit"):
        return "scale_mismatch"
    if sealed.get("metric") is None and sealed.get("unit") is None:
        sealed_unit = 0.0 <= sealed_val <= 1.0
        pub_unit = 0.0 <= pub_val <= 1.0
        if sealed_unit != pub_unit:
            return "scale_mismatch"
    return None


def _compute_gap(sealed: dict[str, Any] | None, public_checks: dict[str, Any] | None) -> dict[str, Any] | None:
    if not sealed or not public_checks:
        return None
    disposition = sealed.get("grade_disposition")
    sealed_worlds = sealed.get("worlds")
    if disposition in {"invalid_policy", "not_graded"}:
        gap: dict[str, Any] = {}
        for slot in ("latest", "best"):
            check = public_checks.get(slot)
            if not isinstance(check, dict):
                continue
            slot_doc: dict[str, Any] = {
                "disposition": "unavailable",
                "reason": disposition,
                "public_minus_sealed": unavailable(disposition),
                "public_check_number": check["check_number"],
                "public_worlds": check["worlds"],
            }
            if _is_nonneg_int(sealed_worlds):
                slot_doc["sealed_worlds"] = sealed_worlds
            gap[slot] = slot_doc
        return gap or None
    sealed_score = sealed.get("score", {})
    if sealed_score.get("kind") == "multi_score":
        gap = {}
        for slot in ("latest", "best"):
            check = public_checks.get(slot)
            if not isinstance(check, dict):
                continue
            slot_doc = {
                "disposition": "incomparable",
                "reason": "multi_score_not_scalar",
                "public_minus_sealed": unavailable("multi_score_not_scalar"),
                "public_check_number": check["check_number"],
                "public_worlds": check["worlds"],
                "public_score": check.get("score"),
                "sealed_score": sealed_score,
            }
            if _is_nonneg_int(sealed_worlds):
                slot_doc["sealed_worlds"] = sealed_worlds
            gap[slot] = slot_doc
        return gap or None
    if sealed_score.get("kind") != "measured" or not _is_nonneg_int(sealed_worlds):
        return None
    gap = {}
    for slot in ("latest", "best"):
        check = public_checks.get(slot)
        if not isinstance(check, dict):
            continue
        pub_score = check.get("score", {})
        if pub_score.get("kind") != "measured":
            continue
        reason = _incomparable_reason(sealed, check, float(sealed_score["value"]), float(pub_score["value"]))
        if reason is not None:
            slot_doc = {
                "disposition": "incomparable",
                "reason": reason,
                "public_minus_sealed": unavailable(reason),
                "public_check_number": check["check_number"],
                "public_worlds": check["worlds"],
                "sealed_worlds": sealed_worlds,
                "public_score": pub_score,
                "sealed_score": sealed_score,
            }
        else:
            slot_doc = {
                "disposition": "comparable",
                "policy_sha256": sealed["policy_sha256"],
                "public_minus_sealed": measured(canonical_float(float(pub_score["value"]) - float(sealed_score["value"]))),
                "public_check_number": check["check_number"],
                "public_worlds": check["worlds"],
                "sealed_worlds": sealed_worlds,
            }
        gap[slot] = slot_doc
    return gap or None


def _attach_ungraded_summary_metadata(
    sealed: dict[str, Any],
    summary_raw: bytes,
    suite_info: tuple[str, str] | None,
) -> tuple[str, str] | None:
    """Keep only non-score schema/world/suite metadata when error.txt overrides a leftover summary."""
    try:
        summary = _parse_json_object(summary_raw, "harbor_verifier_summary_invalid", "summary_json_malformed")
    except BackendRefused:
        return suite_info  # A grader aborting mid-write may leave a truncated summary behind.
    schema_name = summary.get("schema")
    if type(schema_name) is str and 0 < len(schema_name) <= _MAX_TEXT_LEN:
        sealed["schema"] = schema_name
    worlds = summary.get("worlds")
    if _is_nonneg_int(worlds):
        sealed["worlds"] = worlds
    if suite_info is None:
        explicit_digest = summary.get("sealed_suite_sha256")
        if isinstance(explicit_digest, str) and _SHA256_RE.fullmatch(explicit_digest):
            return explicit_digest, "verifier_summary"
        try:
            return _hash_per_world_ids(summary.get("per_world"))
        except BackendRefused:
            return None
    return suite_info


def _read_sealed(
    verifier_fd: int,
    *,
    failed: bool,
    raw_reward: float | None,
    result_named_scores: dict[str, int | float] | None,
    suite_override: tuple[str, str] | None,
) -> tuple[dict[str, Any] | None, float | None, float | None, float | None, dict[str, int | float] | None]:
    error_raw = _read_optional_file(verifier_fd, "error.txt", _MAX_ERROR_BYTES)
    summary_raw = _read_optional_file(verifier_fd, "summary.json", _MAX_SUMMARY_BYTES)
    policy_raw = _read_optional_file(verifier_fd, "policy.rs", _MAX_POLICY_BYTES)
    policy_sha = None if policy_raw is None else hashlib.sha256(policy_raw).hexdigest()
    suite_raw = None if suite_override is not None else _read_optional_file(
        verifier_fd, "sealed_suite.json", _MAX_SUITE_BYTES
    )
    suite_info = (
        suite_override
        if suite_override is not None
        else ((hashlib.sha256(suite_raw).hexdigest(), "sealed_suite_file") if suite_raw is not None else None)
    )
    if error_raw is not None:
        disposition, grade_error = _parse_grade_error(error_raw)
        sealed: dict[str, Any] = {
            "grade_disposition": disposition,
            "grade_error": grade_error,
            "score": unavailable(disposition),
        }
        if summary_raw is not None:
            suite_info = _attach_ungraded_summary_metadata(sealed, summary_raw, suite_info)
        if policy_sha is not None:
            sealed["policy_sha256"] = policy_sha
        if suite_info is not None:
            sealed["sealed_suite_sha256"], sealed["sealed_suite_basis"] = suite_info
        return sealed, None, None, None, None

    reward_raw = _read_optional_file(verifier_fd, "reward.txt", _MAX_REWARD_BYTES)
    reward_txt = None if reward_raw is None else _parse_reward_txt(reward_raw)
    reward_json_raw = _read_optional_file(verifier_fd, "reward.json", _MAX_REWARD_JSON_BYTES)
    reward_json_scalar: int | float | None = None
    reward_json_scores: dict[str, int | float] | None = None
    if reward_json_raw is not None:
        reward_json_scalar, reward_json_scores = _parse_reward_json(reward_json_raw)
    effective_named = reward_json_scores if reward_json_scores is not None else result_named_scores
    if summary_raw is None:
        if reward_txt is None and reward_json_scalar is None and effective_named is None and policy_sha is None and suite_info is None:
            return None, reward_txt, None, None, None
        sealed = {}
        scalar_source = raw_reward if raw_reward is not None else (
            reward_txt if reward_txt is not None else reward_json_scalar
        )
        if scalar_source is not None and not failed:
            sealed["grade_disposition"] = "measured"
            sealed["score"] = measured(scalar_source)
        elif effective_named and not failed:
            sealed["grade_disposition"] = "multi_score"
            sealed["score"] = {"kind": "multi_score", "scores": dict(effective_named)}
            sealed["scores"] = dict(effective_named)
        if policy_sha is not None:
            sealed["policy_sha256"] = policy_sha
        if suite_info is not None:
            sealed["sealed_suite_sha256"], sealed["sealed_suite_basis"] = suite_info
        return (
            sealed,
            reward_txt,
            None if reward_json_scalar is None else float(reward_json_scalar),
            None,
            reward_json_scores,
        )

    summary = _parse_json_object(summary_raw, "harbor_verifier_summary_invalid", "summary_json_malformed")
    sealed = {}
    if "schema" in summary:
        schema_name = summary["schema"]
        if type(schema_name) is not str or not 0 < len(schema_name) <= _MAX_TEXT_LEN:
            raise _refuse("harbor_verifier_summary_invalid", "schema_name_invalid")
        sealed["schema"] = schema_name
    _extract_metric_meta(summary, sealed)
    raw_score = summary.get("score")
    summary_score: float | None = None
    if raw_score is None and failed:
        sealed["grade_disposition"] = "not_graded"
        sealed["score"] = unavailable("trial_failed")
    elif raw_score is None and effective_named:
        sealed["grade_disposition"] = "multi_score"
        sealed["score"] = {"kind": "multi_score", "scores": dict(effective_named)}
        sealed["scores"] = dict(effective_named)
    elif _is_finite_number(raw_score):
        summary_score = float(raw_score)
        sealed["grade_disposition"] = "measured"
        sealed["score"] = measured(raw_score)
    else:
        raise _refuse("harbor_verifier_summary_invalid", "score_not_finite_number")
    worlds = summary.get("worlds")
    if worlds is not None or summary_score is not None:
        if not _is_nonneg_int(worlds):
            raise _refuse("harbor_verifier_summary_invalid", "worlds_not_nonnegative_int")
        sealed["worlds"] = worlds
    per_world_digest = _hash_per_world_ids(summary.get("per_world"))
    explicit_digest = summary.get("sealed_suite_sha256")
    if explicit_digest is not None and not (
        isinstance(explicit_digest, str) and _SHA256_RE.fullmatch(explicit_digest)
    ):
        raise _refuse("harbor_verifier_summary_invalid", "sealed_suite_sha256_invalid")
    if suite_info is None:
        if explicit_digest is not None:
            suite_info = (explicit_digest, "verifier_summary")
        elif per_world_digest is not None:
            suite_info = per_world_digest
    aggregates = _extract_aggregates(summary)
    if aggregates:
        sealed["aggregates"] = aggregates
    if policy_sha is not None:
        sealed["policy_sha256"] = policy_sha
    if suite_info is not None:
        sealed["sealed_suite_sha256"], sealed["sealed_suite_basis"] = suite_info
    return (
        sealed,
        reward_txt,
        None if reward_json_scalar is None else float(reward_json_scalar),
        summary_score,
        reward_json_scores,
    )


def read_trial_evidence(
    trial_fd: int,
    dir_name: str,
    result_raw: bytes | None,
    config_raw: bytes | None,
    *,
    complete: bool,
    suite_override: tuple[str, str] | None = None,
    launch_cost: dict[str, Any] | None = None,
    max_public_checks: int = MAX_PUBLIC_CHECKS_READ,
) -> dict[str, Any] | None:
    """Extract typed, sealed-row-free evidence from one opened trial directory."""
    if result_raw is None:
        return None
    try:
        result = json.loads(result_raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        if not complete:
            return None  # Harbor can still be rewriting an active trial's result.
        raise _refuse("harbor_trial_result_invalid", "trial_result_json_invalid") from error
    if not isinstance(result, dict):
        raise _refuse("harbor_trial_result_invalid", "trial_result_not_object")
    config = None
    if config_raw is not None:
        try:
            parsed_cfg = json.loads(config_raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            parsed_cfg = None
        if isinstance(parsed_cfg, dict):
            config = parsed_cfg

    raw_reward, result_named_scores = _extract_result_rewards(result)
    stop_marker = read_directory_stop_marker(trial_fd)
    execution_status = classify_trial_status(result, stop_marker=stop_marker)
    sealed: dict[str, Any] | None = None
    public_checks: dict[str, Any] | None = None
    reward_txt: float | None = None
    reward_json_scalar: float | None = None
    summary_score: float | None = None
    reward_json_scores: dict[str, int | float] | None = None
    failed = result.get("exception_info") is not None
    try:
        verifier_fd = os.open("verifier", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=trial_fd)
    except FileNotFoundError:
        verifier_fd = None
    if verifier_fd is not None:
        try:
            sealed, reward_txt, reward_json_scalar, summary_score, reward_json_scores = _read_sealed(
                verifier_fd,
                failed=failed,
                raw_reward=raw_reward,
                result_named_scores=result_named_scores,
                suite_override=suite_override,
            )
            try:
                public_checks = _read_public_checks(verifier_fd, max_public_checks)
            except BackendRefused as pub_error:
                public_checks = {
                    "count": 0,
                    "omitted_count": 0,
                    "cap": max_public_checks,
                    "worlds_per_check": None,
                    "policy_digest_recorded": False,
                    "provenance": _PUBLIC_CHECKS_PROVENANCE,
                    "disposition": "invalid",
                    "invalid_count": 1,
                    "errors": [
                        {
                            "disposition": "invalid",
                            "code": pub_error.code[:64],
                            "cause": pub_error.cause[:_MAX_TEXT_LEN],
                        }
                    ],
                }
        finally:
            os.close(verifier_fd)

    effective_named = reward_json_scores if reward_json_scores is not None else result_named_scores
    if result_named_scores is not None and reward_json_scores is not None and not failed:
        disposition_now = sealed.get("grade_disposition") if isinstance(sealed, dict) else None
        if disposition_now not in {"invalid_policy", "not_graded"}:
            _verify_named_scores(
                result_named_scores,
                reward_json_scores,
                "result_rewards_disagrees_with_reward_json",
            )
    outcome, failed = _extract_outcome(result, raw_reward, effective_named)
    if sealed is None and effective_named and not failed and outcome.get("reward_valid") is not False:
        sealed = {
            "grade_disposition": "multi_score",
            "score": {"kind": "multi_score", "scores": dict(effective_named)},
            "scores": dict(effective_named),
        }

    disposition = sealed.get("grade_disposition") if isinstance(sealed, dict) else None
    if disposition in {"invalid_policy", "not_graded"} and "grade_error" in (sealed or {}):
        outcome["reward"] = unavailable(disposition)
        outcome["reward_valid"] = False
        outcome.pop("scores", None)
    else:
        receipts: list[tuple[str, float]] = []
        if not failed and outcome.get("reward_valid") is not False:
            if raw_reward is not None:
                receipts.append(("result_reward", float(raw_reward)))
            elif complete and (reward_txt is not None or reward_json_scalar is not None or summary_score is not None):
                raise _refuse("harbor_receipt_mismatch", "result_reward_missing")
        if reward_txt is not None:
            receipts.append(("reward_txt", reward_txt))
        if reward_json_scalar is not None:
            receipts.append(("reward_json", reward_json_scalar))
        if summary_score is not None:
            receipts.append(("summary_score", summary_score))
        _verify_receipts(receipts)

    cost = _extract_cost(result, launch_cost)
    entry: dict[str, Any] = {
        "attempt_id": dir_name,
        "identity": _extract_identity(result, config),
        "outcome": outcome,
        "timing": {
            "total_s": _span_seconds(result),
            "authoring_s": _span_seconds(result.get("agent_execution")),
            "grading_s": _span_seconds(result.get("verifier")),
        },
        "usage": _extract_usage(result),
        "cost": cost,
        "states": build_trial_states(
            dir_name,
            execution_status=execution_status,
            outcome=outcome,
            sealed=sealed,
            cost=cost,
        ),
    }
    if sealed:
        entry["sealed"] = sealed
    if public_checks is not None:
        entry["public_checks"] = public_checks
    gap = _compute_gap(sealed, public_checks)
    if gap is not None:
        entry["public_vs_sealed"] = gap
    return entry


def _wire_size(payload: dict[str, Any]) -> int:
    return len(json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8"))


def fit_payload_budget(payload: dict[str, Any], max_bytes: int = _MAX_PAYLOAD_BYTES) -> dict[str, Any]:
    """Keep a multi-trial board within max_payload_bytes, recording any omission explicitly."""
    if _wire_size(payload) <= max_bytes or "evidence" not in payload:
        return payload
    trimmed = dict(payload)
    entries = []
    for item in payload["evidence"]:
        copy = dict(item)
        sealed = copy.get("sealed")
        if isinstance(sealed, dict) and "aggregates" in sealed:
            sealed_copy = {k: v for k, v in sealed.items() if k != "aggregates"}
            sealed_copy["aggregates_omitted"] = len(sealed["aggregates"])
            copy["sealed"] = sealed_copy
        entries.append(copy)
    trimmed["evidence"] = entries
    if _wire_size(trimmed) <= max_bytes:
        return trimmed
    omitted = trimmed.get("evidence_omitted", 0)
    while entries and _wire_size(trimmed) > max_bytes:
        entries.pop()
        omitted += 1
        trimmed["evidence_omitted"] = omitted
    if not entries:
        trimmed.pop("evidence", None)
    return trimmed


def in_doubt_board(path: Path, error: BackendRefused, *, v1: bool = False) -> dict[str, Any]:
    """Build a score-free live frame when retained receipt verification fails."""
    frame: dict[str, Any] = {
        "job": path.name[:_MAX_TEXT_LEN],
        "status": "in_doubt",
        "trials": [],
    }
    if not v1:
        frame["evidence"] = []
        frame["refusal"] = {
            "code": error.code[:64],
            "stage": error.stage[:32],
            "cause": error.cause[:_MAX_TEXT_LEN],
        }
    return frame


def _select_evidence(board: dict[str, Any], trial_id: str | None) -> dict[str, Any]:
    entries = board.get("evidence")
    if not isinstance(entries, list) or not entries:
        raise _refuse("harbor_compare_missing_evidence", "sealed_result_required", stage="compare")
    if trial_id is not None:
        for entry in entries:
            identity = entry.get("identity", {})
            if trial_id in {entry.get("attempt_id"), identity.get("trial_name"), identity.get("id")}:
                return entry
        raise _refuse("harbor_compare_trial_not_found", "selected_trial_missing", stage="compare")
    if len(entries) != 1:
        raise _refuse("harbor_compare_trial_ambiguous", "trial_selector_required", stage="compare")
    return entries[0]


def compare_jobs(
    candidate: dict[str, Any],
    reference: dict[str, Any],
    *,
    candidate_trial: str | None = None,
    reference_trial: str | None = None,
) -> dict[str, Any]:
    """Compare two Harbor job boards only when their sealed suite digests and bases match."""
    left = _select_evidence(candidate, candidate_trial)
    right = _select_evidence(reference, reference_trial)
    left_sealed = left.get("sealed")
    right_sealed = right.get("sealed")
    if not isinstance(left_sealed, dict) or not isinstance(right_sealed, dict):
        raise _refuse("harbor_compare_missing_evidence", "sealed_result_required", stage="compare")
    left_digest = left_sealed.get("sealed_suite_sha256")
    right_digest = right_sealed.get("sealed_suite_sha256")
    left_basis = left_sealed.get("sealed_suite_basis")
    right_basis = right_sealed.get("sealed_suite_basis")
    if not left_digest or not right_digest or not left_basis or not right_basis:
        raise _refuse("harbor_compare_suite_missing", "sealed_suite_sha256_required", stage="compare")
    if left_basis != right_basis:
        raise _refuse("harbor_compare_suite_basis_mismatch", "sealed_suite_basis_differs", stage="compare")
    if left_digest != right_digest:
        raise _refuse("harbor_compare_suite_mismatch", "sealed_suite_sha256_differs", stage="compare")
    left_score = left_sealed.get("score", {})
    right_score = right_sealed.get("score", {})
    if (
        left_sealed.get("grade_disposition", "measured") != "measured"
        or right_sealed.get("grade_disposition", "measured") != "measured"
        or left_score.get("kind") != "measured"
        or right_score.get("kind") != "measured"
    ):
        raise _refuse("harbor_compare_score_unavailable", "measured_sealed_score_required", stage="compare")
    return {
        "sealed_suite_sha256": left_digest,
        "sealed_suite_basis": left_basis,
        "candidate_job": candidate.get("job") or candidate.get("harbor_job_id"),
        "reference_job": reference.get("job") or reference.get("harbor_job_id"),
        "candidate_score": left_score,
        "reference_score": right_score,
        "candidate_worlds": left_sealed.get("worlds"),
        "reference_worlds": right_sealed.get("worlds"),
        "delta": measured(left_score["value"] - right_score["value"]),
    }
