"""Read archived evidence without granting authority to an imported record."""

from __future__ import annotations

import hashlib
import json
import re

from .limits import LIMITS

__all__ = ("summaries", "trace")

_RECEIPT = re.compile(r"notebook/evidence/([0-9a-f]{64})\.receipt\.json")
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")


def _json(data):
    if not data or len(data) > 2 * 1024 * 1024:
        return {}
    try:
        decoded = json.loads(data)
    except (ValueError, RecursionError):
        return {}
    return decoded if isinstance(decoded, dict) else {}


def _figure(value):
    if not isinstance(value, str):
        return {}
    data = _json(value)
    if data.get("format") != "synth.figure.v1" or not isinstance(data.get("selection"), dict):
        return {}
    rows = data["selection"].get("rows")
    if not isinstance(rows, list) or not rows or len(rows) > 2048:
        return {}
    if any(
        not isinstance(r, dict)
        or not isinstance(r.get("id"), str)
        or type(r.get("x")) not in (int, float)
        or type(r.get("y")) not in (int, float)
        for r in rows
    ):
        return {}
    return data


def summaries(manifest: dict, files: dict[str, bytes]) -> dict:
    """Only present receipts that are actually cited and match the archive."""
    artifacts = {a["id"]: a for a in manifest["artifacts"]}
    result = {}
    for claim in manifest["claims"]:
        for key in claim["required_evidence"]:
            artifact = artifacts[key]
            path = artifact["path"]
            match = _RECEIPT.fullmatch(path)
            if not match or path not in files:
                continue
            data = files[path]
            if hashlib.sha256(data).hexdigest() != artifact["sha256"]:
                continue
            item = _json(data)
            block = item.get("block_id")
            if (
                not isinstance(block, str)
                or not _IDENTIFIER.fullmatch(block)
                or item.get("revision") != match.group(1)
            ):
                continue
            source = next(
                (
                    artifacts[k]
                    for k in claim["required_evidence"]
                    if artifacts[k]["sha256"] == item.get("source_digest")
                ),
                None,
            )
            row = {
                "block_id": block,
                "path": path,
                "revision": match.group(1),
                "payload": source["path"] if source else None,
            }
            for name in (
                "kind",
                "method",
                "status",
                "locator",
                "decision",
                "empirical_grade",
                "scope_digest",
                "review",
            ):
                if isinstance(item.get(name), str):
                    row[name] = item[name]
            if claim["status"] == "checker_receipt" and isinstance(
                item.get("historical_check"), dict
            ):
                row["historical_check"] = item["historical_check"]
            plot = _figure(item.get("outcome"))
            if plot and plot.get("figure_digest") == item.get("source_digest"):
                row["points"] = plot["selection"]["rows"]
                row["caption"] = plot.get("caption")
            result[claim["id"]] = row
            break
    return result


def trace(manifest: dict, files: dict[str, bytes], claim: str, point: str) -> dict:
    """Resolve a brushed point only in digest-matched inputs of that exact figure."""
    receipt = summaries(manifest, files).get(claim)
    if not receipt or not receipt.get("points") or not receipt.get("payload"):
        raise ValueError("figure_unavailable")
    if len([row for row in receipt["points"] if row["id"] == point]) != 1:
        raise ValueError("point_unavailable")
    plot = _figure(_json(files[receipt["path"]])["outcome"])
    run = plot.get("run")
    if not isinstance(run, dict) or not isinstance(run.get("inputs"), list):
        raise TypeError("invalid_figure_inputs")
    matches = []
    for pin in run["inputs"][:LIMITS.notebook_policy_input_count_max]:
        if not isinstance(pin, dict) or not isinstance(pin.get("relative_path"), str):
            continue
        name = pin["relative_path"]
        data = files.get(name)
        if (
            not data
            or not name.endswith(".json")
            or hashlib.sha256(data).hexdigest() != pin.get("sha256")
        ):
            continue
        rows = _json(data).get("rows")
        if not isinstance(rows, list):
            continue
        for index, row in enumerate(rows):
            if isinstance(row, dict) and row.get("world", row.get("id")) == point:
                matches.append({"path": name, "sha256": pin["sha256"], "row": row, "index": index})
                if len(matches) > 1:
                    raise ValueError("ambiguous_data_point")
    if not matches:
        raise ValueError("input_unavailable")
    return {**matches[0], "revision": manifest["revision"], "point": point, "read_only": True}
