"""Local authoring and independent readback of a declarative Glyph recipe."""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

from ._recipe_eval import _read_regular_file, _resolve_recording, validate_recipe_v1
from .recipe_host import (
    DEFAULT_WIDTHS,
    RecipeHost,
    RecipeHostError,
    load_authored_view,
    read_sidecar_readonly,
    save_authored_view,
)


def _pinned_recording(path: Path, source_path: tuple[str, ...], cursor: int) -> dict:
    latest = read_sidecar_readonly(path, source_path=source_path)
    if type(cursor) is not int or cursor < 0 or cursor > latest["cursor"]:
        raise RecipeHostError("cursor_out_of_range", "cursor is outside the retained recording")
    pinned = read_sidecar_readonly(path, source_path=source_path, cursor=cursor)
    if pinned["source_sha256"] != latest["source_sha256"]:
        raise RecipeHostError("sidecar_mutated", "recording changed during fixed-cursor read")
    return pinned


def _context(envelope: dict) -> dict:
    context = envelope["provenance"].get("authoring")
    if context is None:
        raise RecipeHostError("unpinned_authoring", "saved view has no fixed-cursor authoring context")
    return context


def _check_recording(envelope: dict, preview) -> None:
    context = _context(envelope)
    if (envelope["provenance"]["run"] != preview.recording_id
            or context["cursor"] != preview.cursor
            or context["recording_sha256"] != preview.recording_source_sha256):
        raise RecipeHostError("recording_mismatch", "recording identity or cursor differs from the saved revision")


def run(args: dict[str, Any]) -> str:
    action = args["recipe_action"]
    recording = args["recording"]
    cursor = args["cursor"]
    if action == "schema":
        path = tuple(args["source_path"].split("."))
        pinned = _pinned_recording(recording, path, cursor)
        identity, _, digest, units, rows, fields, _ = _resolve_recording(pinned, source_path=path, cursor=cursor)
        return json.dumps({"recording_id": identity, "recording_sha256": digest, "cursor": cursor,
                           "source_path": path, "fields": sorted(fields), "units": units,
                           "observed_rows": len(rows), "samples": rows[:3]}, ensure_ascii=True)

    selected = args["select"]
    saved = None
    if action == "reopen":
        saved = load_authored_view(args["view"])
        context = _context(saved)
        spec = validate_recipe_v1(saved["view"])
        if args["transfer"]:
            if cursor is None:
                raise RecipeHostError("cursor_required", "transfer requires a cursor from the second recording")
        else:
            cursor = context["cursor"] if cursor is None else cursor
            selected = context["selected_key"] if selected is None else selected
    else:
        raw, _ = _read_regular_file(args["view"])
        spec = validate_recipe_v1(json.loads(raw))
    pinned = _pinned_recording(recording, tuple(spec["source_path"]), cursor)
    plain = args.get("plain", False)
    widths = args["width"] or ((80,) if plain else DEFAULT_WIDTHS)
    if plain and len(widths) != 1:
        raise RecipeHostError("invalid_plain_output", "plain preview requires one width and a read-only action")
    host = RecipeHost()
    preview = host.preview(spec, pinned, cursor=cursor, widths=widths,
                           surface=args["surface"], selected_key=selected)
    if saved is not None:
        if args["transfer"]:
            if context["recording_sha256"] == preview.recording_source_sha256:
                raise RecipeHostError("transfer_requires_second_recording", "transfer requires a different recording")
        else:
            _check_recording(saved, preview)
    if plain:
        if args.get("finding") is not None:
            raise RecipeHostError("invalid_plain_output", "finding verification produces a receipt")
        return preview.plain_by_width[widths[0]].rstrip("\n")

    finding = host.export_finding(preview, selected) if selected is not None else None
    result = {"preview": asdict(preview), "finding": finding}
    if saved is not None:
        result["origin"] = saved["provenance"]
        result["envelope_sha256"] = saved["envelope_sha256"]
        if args["finding"] is not None:
            raw, _ = _read_regular_file(args["finding"])
            result["verified_finding"] = asdict(host.reopen_finding(json.loads(raw), pinned, recipe=spec))
    if action == "save":
        previous = load_authored_view(args["previous"]) if args["previous"] is not None else None
        revision = 1
        if previous is not None:
            _check_recording(previous, preview)
            if previous["view"]["recipe_id"] != spec["recipe_id"]:
                raise RecipeHostError("recipe_identity_mismatch", "a revised recipe must retain its original ID")
            revision = previous["provenance"]["revision"] + 1
        saved_receipt = save_authored_view(
            spec, args["output"], origin_run=preview.recording_id, origin_revision=revision,
            authoring={"question": args["question"], "cursor": preview.cursor,
                       "recording_sha256": preview.recording_source_sha256,
                       "parent_sha256": previous["envelope_sha256"] if previous is not None else None,
                       "selected_key": selected},
        )
        result["saved"] = asdict(saved_receipt)
    return json.dumps(result, ensure_ascii=True, allow_nan=False)
