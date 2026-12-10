"""Pure-stdlib recipe v1 validation, ``O_NOFOLLOW`` sidecar loading, and preview evaluation.

Internal helper re-exported publicly by ``synth_code_plugins.glyph.recipe_host`` to stay
under the 800-line SynthStyle module ceiling while remaining import-safe against bundled
``synth-glyph==0.0.2``.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from statistics import median as _median
from typing import Any

from synth_code.views import Style, StyledLine

from .eval_schemas import MAX_STEP_REF_CHARS
from .studio_views import (
    DOMAIN_MARK_KINDS,
    STUDIO_MARK_KINDS,
    STUDIO_VIEW_KINDS,
    STUDIO_VIEW_SCHEMA,
    SUPPORTED_MARK_KINDS,
    StudioUnavailable,
    render_studio_mark,
    render_studio_view_spec,
)

RECIPE_SCHEMA = "synth.glyph-recipe.v1"
FINDING_SCHEMA = "synth.glyph-finding.v1"
VERIFICATION_SCHEMA = "synth.glyph-authored-view-verification.v1"
DEFAULT_WIDTHS: tuple[int, ...] = (48, 80, 96, 120)
DEFAULT_SURFACES: tuple[str, ...] = ("shell", "synth_code", "rex")
EVIDENCE_MODES = frozenset({"deterministic_replay", "live_beam_qualification"})
LOCAL_STATE_KEYS = frozenset({
    "placement", "pane_id", "split_ratio", "scroll_offset", "draft",
    "draft_text", "window_bounds", "focus_pane", "selected_key", "local_layout",
})
_RECIPE_KEYS = frozenset({
    "schema", "recipe_id", "version", "title", "source_path", "key_field",
    "reference_field", "select", "filters", "group_by", "order_by", "paired",
    "presentation", "mark_kind", "max_rows", "description",
})
_FINDING_KEYS = frozenset({
    "schema", "finding_id", "recipe_id", "recipe_sha256", "recording_id",
    "recording_source_sha256", "cursor", "record_key", "source_ref",
    "claimed_values", "summary", "preview_receipt_sha256", "finding_sha256",
})
_FILTER_OPS = frozenset({"eq", "ne", "gt", "ge", "lt", "le", "in", "present", "missing"})
_AGG_OPS = frozenset({"mean", "min", "max", "sum", "median", "count"})
_PRESENTATIONS = frozenset({"table", "paired", "grouped", "summary"})
_STUDIO_VIEW_KEYS = frozenset({"schema", "view_id", "title", "kind", "params", "version", "description"})
_STUDIO_PARAM_KEYS = frozenset({
    "baseline_source", "candidate_source", "baseline_arm", "candidate_arm",
    "seed", "seeds", "achievements", "rollout_refs", "step", "window", "columns",
    "filter_expr", "link_group", "mark_kind", "storyboard_id", "beats",
})
_BEAT_KEYS = frozenset({
    "step", "trial", "milestone", "ghost", "saliency",
    "viewport_mode", "filter_expr", "label", "hold_ms",
})
_VIEWPORT_MODES = frozenset({"tactical", "minimap", "raster", "wall_5x2"})
_MAX_STUDIO_STEP = 100_000
_MAX_STUDIO_ITEMS = 64
_MAX_BEAT_HOLD_MS = 60_000
_ANSI_CHARS = ("\x1b", "\x9b", "\x9d")
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_MAX_SIDECAR_BYTES = 16_777_216
_MAX_ROWS = 4096
_MAX_UNDO_DEPTH = 64


class RecipeHostError(ValueError):
    """Typed fail-closed error for host recipe operations."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


class IncompatibleUnitsError(RecipeHostError):
    """Raised when paired or grouped measurements declare conflicting or missing units."""


class ForgedReferenceError(RecipeHostError):
    """Raised when an evidence reference, digest, or claimed value cannot be verified."""


class RecipeUndoError(RecipeHostError):
    """Raised when undo cannot restore a verified prior host mount snapshot."""


def _canon(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _clean_text(val: Any, label: str, *, max_len: int = 512, allow_empty: bool = False) -> str:
    if not isinstance(val, str) or (not allow_empty and not val):
        raise RecipeHostError("invalid_text", f"{label} must be a non-empty string")
    if len(val) > max_len:
        raise RecipeHostError("text_too_long", f"{label} exceeds {max_len} chars")
    if any(c in val for c in _ANSI_CHARS):
        raise RecipeHostError("raw_ansi_forbidden", f"raw ANSI escape forbidden in {label}")
    if any((ord(c) < 32 and c != "\t") or 127 <= ord(c) <= 159 for c in val):
        raise RecipeHostError("control_char_forbidden", f"control char forbidden in {label}")
    return val


def _ident(val: Any, label: str) -> str:
    text = _clean_text(val, label, max_len=64)
    if not text.isidentifier():
        raise RecipeHostError("invalid_fields", f"{label} must be a valid identifier, got {text!r}")
    return text


def _finite(val: Any, label: str) -> float:
    if type(val) not in (int, float) or not math.isfinite(val) or abs(val) > 1e308:
        raise RecipeHostError("invalid_measurement", f"{label} requires a finite number")
    return float(val)


def _check_keys(raw: Mapping[str, Any], allowed: frozenset[str], label: str) -> None:
    leaked = sorted(set(raw) & LOCAL_STATE_KEYS)
    if leaked:
        raise RecipeHostError("local_state_forbidden", f"{label} must not contain local keys: {leaked}")
    extra = sorted(set(raw) - allowed)
    if extra:
        raise RecipeHostError("unknown_schema_fields", f"{label} has unexpected keys: {extra}")


def _read_regular_file(path: Path, max_bytes: int = _MAX_SIDECAR_BYTES) -> tuple[bytes, str]:
    flags = os.O_RDONLY | os.O_CLOEXEC | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(os.fspath(path), flags)
    except OSError as exc:
        raise RecipeHostError("sidecar_open_refused", f"{path}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise RecipeHostError("sidecar_not_regular", f"{path} is not a regular file")
        if st.st_size > max_bytes:
            raise RecipeHostError("sidecar_too_large", f"{path} exceeds {max_bytes} bytes")
        chunks: list[bytes] = []
        hasher = hashlib.sha256()
        total = 0
        while chunk := os.read(fd, 65_536):
            total += len(chunk)
            if total > max_bytes:
                raise RecipeHostError("sidecar_too_large", f"{path} exceeds {max_bytes} bytes")
            hasher.update(chunk)
            chunks.append(chunk)
        return b"".join(chunks), hasher.hexdigest()
    finally:
        os.close(fd)


def sha256_file_readonly(path: Path) -> str:
    """Return SHA-256 hex digest of a regular file opened with ``O_NOFOLLOW``."""
    return _read_regular_file(Path(path))[1]


def read_sidecar_readonly(
    path: Path,
    *,
    source_path: Sequence[str] = ("rows",),
    cursor: int | None = None,
) -> dict[str, Any]:
    """Load a JSON or NDJSON producer sidecar read-only via ``O_NOFOLLOW``."""
    target = Path(path)
    raw_bytes, digest = _read_regular_file(target)
    text = raw_bytes.decode("utf-8").strip()
    if not text:
        raise RecipeHostError("empty_sidecar", f"{target} is empty")
    if target.suffix.lower() in (".jsonl", ".ndjson"):
        rows: list[dict[str, Any]] = []
        units: dict[str, str] = {}
        schema_fields: set[str] = set()
        rec_id = f"rec-{digest[:12]}"
        max_cur = 0
        for line_no, line in enumerate(text.splitlines(), 1):
            ln = line.strip()
            if not ln:
                continue
            ev = json.loads(ln)
            if not isinstance(ev, Mapping):
                raise RecipeHostError("invalid_ndjson", f"{target}:{line_no}: expected object")
            ev_cur = ev.get("cursor", ev.get("seq", line_no))
            if type(ev_cur) is not int or ev_cur < 0:
                raise RecipeHostError("invalid_cursor", f"{target}:{line_no}: invalid cursor")
            if cursor is not None and ev_cur > cursor:
                continue
            max_cur = max(max_cur, ev_cur)
            if isinstance(ev.get("recording_id"), str) and ev["recording_id"]:
                rec_id = ev["recording_id"]
            if isinstance(ev.get("units"), Mapping):
                units.update({str(k): _clean_text(v, f"units[{k}]", allow_empty=True) for k, v in ev["units"].items()})
            if ev.get("kind") == "schema":
                declared = ev.get("schema_fields", [])
                if not isinstance(declared, list) or len(declared) > 256:
                    raise RecipeHostError("invalid_schema_fields", f"{target}:{line_no}: invalid schema fields")
                schema_fields.update(_ident(field, "schema_fields") for field in declared)
                if len(schema_fields) > 256:
                    raise RecipeHostError("invalid_schema_fields", "too many schema fields")
                continue
            body = ev["body"] if isinstance(ev.get("body"), Mapping) else ev
            rows.append({k: v for k, v in body.items() if k != "units"})
        return {
            "recording_id": rec_id,
            "cursor": max_cur if cursor is None else cursor,
            "units": units,
            "schema_fields": sorted(schema_fields),
            "rows": rows,
            "source_sha256": digest,
            "source_file": os.fspath(target),
        }
    doc = json.loads(text)
    if not isinstance(doc, Mapping):
        raise RecipeHostError("invalid_recording", f"{target}: expected JSON object")
    out = dict(doc)
    out["source_sha256"] = digest
    out["source_file"] = os.fspath(target)
    if cursor is not None:
        out["requested_cursor"] = cursor
    # Verify requested source_path exists when loading strictly
    _resolve_recording(out, source_path=source_path, cursor=cursor)
    return out


def validate_recipe_v1(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and normalize a ``synth.glyph-recipe.v1`` dict fail-closed."""
    if not isinstance(raw, Mapping):
        raise RecipeHostError("invalid_recipe", "recipe must be a JSON object")
    _check_keys(raw, _RECIPE_KEYS, "recipe")
    req = ("schema", "recipe_id", "title", "source_path", "key_field", "reference_field", "select")
    missing = [k for k in req if k not in raw]
    if missing:
        raise RecipeHostError("missing_recipe_fields", f"missing keys: {missing}")
    if raw["schema"] != RECIPE_SCHEMA:
        raise RecipeHostError("recipe_schema", f"expected {RECIPE_SCHEMA}, got {raw['schema']!r}")
    rid = raw["recipe_id"]
    if not isinstance(rid, str) or not _ID_RE.fullmatch(rid):
        raise RecipeHostError("invalid_recipe_id", f"invalid recipe_id {rid!r}")
    ver = raw.get("version", 1)
    if type(ver) is not int or ver < 1:
        raise RecipeHostError("recipe_version", "version must be a positive integer")
    title = _clean_text(raw["title"], "title", max_len=96)
    path = raw["source_path"]
    if not isinstance(path, (list, tuple)) or not 1 <= len(path) <= 6:
        raise RecipeHostError("invalid_path", "source_path depth must be 1..6")
    norm_path = [_ident(seg, "source_path") for seg in path]
    key_f = _ident(raw["key_field"], "key_field")
    ref_f = _ident(raw["reference_field"], "reference_field")
    if key_f == ref_f:
        raise RecipeHostError("invalid_fields", "key_field and reference_field must differ")
    sel = raw["select"]
    if not isinstance(sel, (list, tuple)) or not 1 <= len(sel) <= 32:
        raise RecipeHostError("invalid_fields", "select requires 1..32 fields")
    norm_sel = [_ident(f, "select") for f in sel]
    if len(set(norm_sel)) != len(norm_sel) or key_f in norm_sel or ref_f in norm_sel:
        raise RecipeHostError("invalid_fields", "select entries must be distinct from key/reference")
    filters = raw.get("filters", [])
    if not isinstance(filters, list) or len(filters) > 16:
        raise RecipeHostError("invalid_filter", "filters must be a list of <= 16 ops")
    norm_filters: list[dict[str, Any]] = []
    for f in filters:
        if not isinstance(f, Mapping):
            raise RecipeHostError("invalid_filter", "filter entry must be an object")
        _check_keys(f, frozenset({"field", "op", "value"}), "filter")
        op = f.get("op")
        fld = _ident(f.get("field"), "filter.field")
        if op not in _FILTER_OPS:
            raise RecipeHostError("invalid_filter_op", f"unsupported filter op {op!r}")
        entry: dict[str, Any] = {"field": fld, "op": op}
        if op in ("gt", "ge", "lt", "le"):
            entry["value"] = _finite(f.get("value"), "filter.value")
        elif op == "in":
            vals = f.get("value")
            if not isinstance(vals, list) or not vals:
                raise RecipeHostError("invalid_filter_value", "'in' requires a non-empty list")
            entry["value"] = list(vals)
        elif op in ("eq", "ne"):
            val = f.get("value")
            if isinstance(val, str):
                _clean_text(val, "filter.value", allow_empty=True)
            entry["value"] = val
        elif f.get("value") is not None:
            raise RecipeHostError("invalid_filter_value", f"{op} takes no value")
        norm_filters.append(entry)
    gb_raw = raw.get("group_by")
    norm_gb: dict[str, Any] | None = None
    if gb_raw is not None:
        if not isinstance(gb_raw, Mapping):
            raise RecipeHostError("invalid_group_by", "group_by must be an object")
        _check_keys(gb_raw, frozenset({"field", "agg", "max_groups"}), "group_by")
        agg = gb_raw.get("agg", "mean")
        if agg not in _AGG_OPS:
            raise RecipeHostError("invalid_agg", f"unsupported aggregation {agg!r}")
        norm_gb = {"field": _ident(gb_raw.get("field"), "group_by.field"), "agg": agg}
        if gb_raw.get("max_groups") is not None:
            mg = gb_raw["max_groups"]
            if type(mg) is not int or not 1 <= mg <= 256:
                raise RecipeHostError("invalid_max_groups", "max_groups must be 1..256")
            norm_gb["max_groups"] = mg
    paired_raw = raw.get("paired")
    norm_paired: dict[str, Any] | None = None
    if paired_raw is not None:
        if not isinstance(paired_raw, Mapping):
            raise RecipeHostError("invalid_paired", "paired must be an object")
        _check_keys(paired_raw, frozenset({"baseline_field", "candidate_field", "unit", "max_drop"}), "paired")
        bf = _ident(paired_raw.get("baseline_field"), "paired.baseline_field")
        cf = _ident(paired_raw.get("candidate_field"), "paired.candidate_field")
        if bf == cf or bf not in norm_sel or cf not in norm_sel:
            raise RecipeHostError("invalid_paired", "paired fields must be distinct selected fields")
        norm_paired = {"baseline_field": bf, "candidate_field": cf}
        if paired_raw.get("unit") is not None:
            norm_paired["unit"] = _clean_text(paired_raw["unit"], "paired.unit", max_len=32, allow_empty=True)
        if paired_raw.get("max_drop") is not None:
            md = _finite(paired_raw["max_drop"], "paired.max_drop")
            if md < 0:
                raise RecipeHostError("invalid_paired", "max_drop must be non-negative")
            norm_paired["max_drop"] = md
    allowed_order = set(norm_sel) | {key_f} | ({"delta"} if norm_paired else set())
    if norm_gb:
        allowed_order |= {norm_gb["field"], "count"}
    orders_raw = raw.get("order_by", [])
    if not isinstance(orders_raw, list) or len(orders_raw) > 8:
        raise RecipeHostError("invalid_order_by", "order_by must be a list of <= 8 ops")
    norm_orders: list[dict[str, str]] = []
    for o in orders_raw:
        if not isinstance(o, Mapping):
            raise RecipeHostError("invalid_order_by", "order_by entry must be an object")
        _check_keys(o, frozenset({"field", "direction"}), "order_by")
        of = _ident(o.get("field"), "order_by.field")
        od = o.get("direction", "desc")
        if of not in allowed_order or od not in ("asc", "desc"):
            raise RecipeHostError("invalid_order_by", f"invalid order_by ({of!r}, {od!r})")
        norm_orders.append({"field": of, "direction": od})
    pres = raw.get("presentation", "table")
    if pres not in _PRESENTATIONS:
        raise RecipeHostError("invalid_presentation", f"unsupported presentation {pres!r}")
    mark_kind = raw.get("mark_kind")
    if mark_kind is not None:
        _clean_text(mark_kind, "mark_kind", max_len=64)
        if mark_kind not in SUPPORTED_MARK_KINDS:
            raise RecipeHostError("unknown_mark_kind", f"unsupported mark_kind {mark_kind!r}")
    max_rows = raw.get("max_rows", 64)
    if type(max_rows) is not int or not 1 <= max_rows <= _MAX_ROWS:
        raise RecipeHostError("row_limit", f"max_rows must be 1..{_MAX_ROWS}")
    desc = _clean_text(raw.get("description", ""), "description", allow_empty=True)
    return {
        "schema": RECIPE_SCHEMA, "recipe_id": rid, "version": ver, "title": title,
        "source_path": norm_path, "key_field": key_f, "reference_field": ref_f,
        "select": norm_sel, "filters": norm_filters, "group_by": norm_gb,
        "order_by": norm_orders, "paired": norm_paired, "presentation": pres,
        "mark_kind": mark_kind, "max_rows": max_rows, "description": desc,
    }


@dataclass(frozen=True, slots=True)
class StudioView:
    """Tagged declarative Studio view pairing a supported ``kind`` with bounded ``params``."""

    kind: str
    params: Mapping[str, Any]
    view_id: str = "studio-view"
    title: str = "Studio view"
    schema: str = STUDIO_VIEW_SCHEMA
    version: int = 1
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "view_id": self.view_id,
            "version": self.version,
            "title": self.title,
            "kind": self.kind,
            "params": dict(self.params),
            "description": self.description,
        }


AuthoredView = dict[str, Any] | StudioView


def is_studio_view(raw: Any) -> bool:
    """Return True when ``raw`` represents a tagged ``StudioView`` definition."""
    if isinstance(raw, StudioView):
        return True
    if not isinstance(raw, Mapping):
        return False
    return raw.get("schema") == STUDIO_VIEW_SCHEMA or ("kind" in raw and "params" in raw and raw.get("schema") != RECIPE_SCHEMA)


def _norm_str_list(val: Any, label: str, *, max_len: int) -> list[str]:
    if not isinstance(val, (list, tuple)) or not 1 <= len(val) <= _MAX_STUDIO_ITEMS:
        raise RecipeHostError("param_out_of_bounds", f"{label} must contain 1..{_MAX_STUDIO_ITEMS} entries")
    items = [_clean_text(v, label, max_len=max_len) for v in val]
    if len(set(items)) != len(items):
        raise RecipeHostError("invalid_fields", f"{label} entries must be distinct")
    return items


def _norm_int_bound(val: Any, label: str, lo: int, hi: int) -> int:
    if type(val) is not int or not lo <= val <= hi:
        raise RecipeHostError("param_out_of_bounds", f"{label} must be an integer in {lo}..{hi}")
    return val


def validate_studio_view(raw: Mapping[str, Any] | StudioView) -> dict[str, Any]:
    """Validate and normalize a ``synth.glyph-studio-view.v1`` spec fail-closed."""
    doc = raw.to_dict() if isinstance(raw, StudioView) else raw
    if not isinstance(doc, Mapping):
        raise RecipeHostError("invalid_studio_view", "studio view must be a JSON object")
    _check_keys(doc, _STUDIO_VIEW_KEYS, "studio_view")
    schema = doc.get("schema", STUDIO_VIEW_SCHEMA)
    if schema != STUDIO_VIEW_SCHEMA:
        raise RecipeHostError("studio_view_schema", f"expected {STUDIO_VIEW_SCHEMA}, got {schema!r}")
    missing = [k for k in ("view_id", "title", "kind", "params") if k not in doc]
    if missing:
        raise RecipeHostError("missing_studio_view_fields", f"missing keys: {missing}")
    vid = doc["view_id"]
    if not isinstance(vid, str) or not _ID_RE.fullmatch(vid):
        raise RecipeHostError("invalid_view_id", f"invalid view_id {vid!r}")
    ver = _norm_int_bound(doc.get("version", 1), "version", 1, _MAX_STUDIO_STEP)
    title = _clean_text(doc["title"], "title", max_len=96)
    kind = doc["kind"]
    if not isinstance(kind, str) or kind not in STUDIO_VIEW_KINDS:
        raise RecipeHostError("unknown_studio_view_kind", f"unsupported studio view kind {kind!r}")
    raw_params = doc["params"]
    if not isinstance(raw_params, Mapping):
        raise RecipeHostError("invalid_studio_params", "params must be a JSON object")
    _check_keys(raw_params, _STUDIO_PARAM_KEYS, "studio_view.params")
    params: dict[str, Any] = {}
    str_limits = {
        "baseline_source": 128, "candidate_source": 128, "baseline_arm": 80,
        "candidate_arm": 80, "seed": 95, "filter_expr": 128, "link_group": 64,
    }
    for key, limit in str_limits.items():
        if raw_params.get(key) is not None:
            params[key] = _clean_text(raw_params[key], f"params.{key}", max_len=limit)
    if raw_params.get("seeds") is not None:
        params["seeds"] = _norm_str_list(raw_params["seeds"], "params.seeds", max_len=95)
    if raw_params.get("achievements") is not None:
        params["achievements"] = _norm_str_list(raw_params["achievements"], "params.achievements", max_len=64)
    if raw_params.get("rollout_refs") is not None:
        raw_refs = raw_params["rollout_refs"]
        if not isinstance(raw_refs, Mapping) or len(raw_refs) > _MAX_STUDIO_ITEMS:
            raise RecipeHostError(
                "param_out_of_bounds",
                f"params.rollout_refs must be an object with at most {_MAX_STUDIO_ITEMS} entries",
            )
        norm_refs: dict[str, list[str]] = {}
        for raw_seed, raw_pair in raw_refs.items():
            if type(raw_seed) is int:
                seed_key = str(raw_seed)
            elif type(raw_seed) is str:
                seed_key = _clean_text(raw_seed, "params.rollout_refs.seed", max_len=95)
            else:
                raise RecipeHostError("invalid_studio_params", f"invalid rollout_refs seed key {raw_seed!r}")
            if not isinstance(raw_pair, (list, tuple)) or len(raw_pair) != 2:
                raise RecipeHostError("invalid_studio_params", f"params.rollout_refs[{seed_key}] must be a 2-element pair")
            b_ref = _clean_text(raw_pair[0], f"params.rollout_refs[{seed_key}][0]", max_len=MAX_STEP_REF_CHARS)
            c_ref = _clean_text(raw_pair[1], f"params.rollout_refs[{seed_key}][1]", max_len=MAX_STEP_REF_CHARS)
            if not b_ref.strip() or not c_ref.strip():
                raise RecipeHostError("invalid_studio_params", f"params.rollout_refs[{seed_key}] entries must not be blank")
            if seed_key in norm_refs and norm_refs[seed_key] != [b_ref, c_ref]:
                raise RecipeHostError("invalid_studio_params", f"conflicting rollout_refs for seed {seed_key!r}")
            norm_refs[seed_key] = [b_ref, c_ref]
        params["rollout_refs"] = norm_refs
    for key, (lo, hi) in (("step", (0, _MAX_STUDIO_STEP)), ("window", (1, 64)), ("columns", (1, 12))):
        if raw_params.get(key) is not None:
            params[key] = _norm_int_bound(raw_params[key], f"params.{key}", lo, hi)
    if raw_params.get("mark_kind") is not None:
        mk = _clean_text(raw_params["mark_kind"], "params.mark_kind", max_len=64)
        if mk not in SUPPORTED_MARK_KINDS:
            raise RecipeHostError("unknown_mark_kind", f"unsupported mark_kind {mk!r}")
        params["mark_kind"] = mk
    if raw_params.get("storyboard_id") is not None:
        sbid = raw_params["storyboard_id"]
        if not isinstance(sbid, str) or not _ID_RE.fullmatch(sbid):
            raise RecipeHostError("invalid_view_id", f"invalid storyboard_id {sbid!r}")
        params["storyboard_id"] = sbid
    if raw_params.get("beats") is not None:
        raw_beats = raw_params["beats"]
        if not isinstance(raw_beats, (list, tuple)) or not 1 <= len(raw_beats) <= _MAX_STUDIO_ITEMS:
            raise RecipeHostError("param_out_of_bounds", f"params.beats must contain 1..{_MAX_STUDIO_ITEMS} items")
        norm_beats: list[dict[str, Any]] = []
        for idx, beat in enumerate(raw_beats):
            if not isinstance(beat, Mapping):
                raise RecipeHostError("invalid_studio_params", f"params.beats[{idx}] must be an object")
            _check_keys(beat, _BEAT_KEYS, f"params.beats[{idx}]")
            nb: dict[str, Any] = {}
            if beat.get("step") is not None:
                nb["step"] = _norm_int_bound(beat["step"], f"beats[{idx}].step", 0, _MAX_STUDIO_STEP)
            for bstr in ("trial", "milestone", "ghost", "filter_expr"):
                if beat.get(bstr) is not None:
                    nb[bstr] = _clean_text(beat[bstr], f"beats[{idx}].{bstr}", max_len=128)
            if beat.get("saliency") is not None:
                if type(beat["saliency"]) is not bool:
                    raise RecipeHostError("invalid_studio_params", f"beats[{idx}].saliency must be bool")
                nb["saliency"] = beat["saliency"]
            if beat.get("viewport_mode") is not None:
                vm = beat["viewport_mode"]
                if vm not in _VIEWPORT_MODES:
                    raise RecipeHostError("invalid_studio_params", f"beats[{idx}].viewport_mode invalid: {vm!r}")
                nb["viewport_mode"] = vm
            if "label" in beat and beat["label"] is not None:
                nb["label"] = _clean_text(beat["label"], f"beats[{idx}].label", max_len=128, allow_empty=True)
            if beat.get("hold_ms") is not None:
                nb["hold_ms"] = _norm_int_bound(beat["hold_ms"], f"beats[{idx}].hold_ms", 0, _MAX_BEAT_HOLD_MS)
            norm_beats.append(nb)
        params["beats"] = norm_beats
    if kind in ("aligned_rollouts", "step_scrubber") and "seed" not in params:
        raise RecipeHostError("missing_studio_params", f"{kind} requires params.seed")
    if kind == "storyboard" and "beats" not in params:
        raise RecipeHostError("missing_studio_params", "storyboard requires params.beats")
    desc = _clean_text(doc.get("description", ""), "description", allow_empty=True)
    return {
        "schema": STUDIO_VIEW_SCHEMA, "view_id": vid, "version": ver,
        "title": title, "kind": kind, "params": params, "description": desc,
    }


def validate_authored_view(raw: Mapping[str, Any] | StudioView) -> dict[str, Any]:
    """Validate either a ``Recipe`` (v1) or a tagged ``StudioView`` definition."""
    return validate_studio_view(raw) if is_studio_view(raw) else validate_recipe_v1(raw)


def _render_recipe_mark_line(mark_kind: str, vis: Sequence[Mapping[str, Any]], display_fields: Sequence[str], width: int) -> str:
    target_field = next((f for f in display_fields if any(r["values"][f]["kind"] == "measured" for r in vis)), None)
    if mark_kind in DOMAIN_MARK_KINDS:
        unav = sum(1 for r in vis for f in display_fields if r["values"][f]["kind"] == "unavailable")
        return f"mark {mark_kind} | rows={len(vis)} | unavailable={unav}"
    if target_field is None:
        return f"mark {mark_kind} | Unavailable"
    vals = [None if r["values"][target_field]["kind"] != "measured" else float(r["values"][target_field]["value"]) for r in vis]
    labels = [str(r["key"]) for r in vis]
    unav = sum(1 for v in vals if v is None)
    rendered = render_studio_mark(mark_kind, vals, labels=labels, width=max(20, min(width, 120)), height=8)
    if isinstance(rendered, StudioUnavailable):
        return f"mark {mark_kind} ({target_field}) | measured={len(vals) - unav} | unavailable={unav}"
    glyph_line = next((ln.strip() for ln in rendered.plain_lines if ln.strip() and any(ch not in "─│┌┐└┘├┤┬┴┼ " for ch in ln)), "")
    safe = "".join(ch for ch in glyph_line if ch not in _ANSI_CHARS and ord(ch) >= 32)
    return f"mark {mark_kind} ({target_field}) | {safe or f'measured={len(vals) - unav}'}"


def _evaluate_studio_preview(
    spec: dict[str, Any],
    recording: Mapping[str, Any] | Path,
    *,
    cursor: int | None,
    widths: Sequence[int],
    surface: str,
    selected_key: str | None,
    studio_loader: Any = None,
) -> HostPreviewReceipt:
    if surface not in DEFAULT_SURFACES:
        raise RecipeHostError("invalid_surface", f"surface must be one of {DEFAULT_SURFACES}")
    if not widths or any(type(w) is not int or not 20 <= w <= 512 for w in widths):
        raise RecipeHostError("invalid_width", "widths must be integers in 20..512")
    src_file: Path | None = None
    if isinstance(recording, Path):
        src_file = recording
        raw_bytes, src_sha = _read_regular_file(recording)
        doc = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(doc, Mapping):
            raise RecipeHostError("invalid_recording", f"{recording}: expected JSON object")
    else:
        doc = dict(recording)
        cand_sha = doc.get("source_sha256")
        basis_doc = {k: v for k, v in doc.items() if k not in ("source_sha256", "source_file", "requested_cursor")}
        src_sha = cand_sha if isinstance(cand_sha, str) and _HEX64_RE.fullmatch(cand_sha) else _sha256(_canon(basis_doc))
    rec_cur = doc.get("cursor", 0)
    eff_cur = _norm_int_bound(rec_cur if cursor is None else cursor, "cursor", 0, _MAX_STUDIO_STEP)
    rec_id = _clean_text(str(doc.get("recording_id") or doc.get("run") or f"rec-{src_sha[:12]}"), "recording_id", max_len=128)
    plain_by_width: dict[int, str] = {}
    styled_by_width: dict[int, tuple[StyledLine, ...]] = {}
    clipped: list[str] = []
    vis: list[dict[str, Any]] = []
    refs: list[str] = []
    for idx, w in enumerate(widths):
        if len(spec["title"]) > w:
            clipped.append(f"title@{w}:{spec['title']}")
        try:
            frame = render_studio_view_spec(spec, doc, width=w, revision=eff_cur, selected_key=selected_key, studio_loader=studio_loader)
        except (TypeError, ValueError) as exc:
            raise RecipeHostError("invalid_studio_recording", str(exc)) from exc
        if isinstance(frame, StudioUnavailable):
            plines = list(frame.to_plain_lines(w))
            slines = [StyledLine(ln, Style.WARNING) for ln in plines]
        else:
            plines = [ln.text for ln in frame.styled_lines] or list(frame.plain_lines)
            slines = list(frame.styled_lines)
            if idx == 0:
                rows_by_id = {
                    str(row["row_id"]): row
                    for row in frame.summary.get("rows", ())
                    if isinstance(row, Mapping) and "row_id" in row
                }
                for rid in frame.row_ids:
                    row_meta = rows_by_id.get(rid)
                    b_ref = None if row_meta is None else row_meta.get("baseline_ref")
                    c_ref = None if row_meta is None else row_meta.get("candidate_ref")
                    if isinstance(b_ref, str) and b_ref and isinstance(c_ref, str) and c_ref:
                        ref = f"{b_ref} vs {c_ref}"
                        refs.append(ref)
                        vis.append({
                            "key": rid,
                            "source_ref": ref,
                            "baseline_ref": b_ref,
                            "candidate_ref": c_ref,
                            "values": {},
                            "formatted": {},
                        })
                    else:
                        ref = f"studio://{rec_id}/{spec['kind']}/{rid}"
                        refs.append(ref)
                        vis.append({"key": rid, "source_ref": ref, "values": {}, "formatted": {}})
        text_w = "\n".join(plines) + "\n"
        if any(c in text_w for c in _ANSI_CHARS):
            raise RecipeHostError("raw_ansi_forbidden", "rendered plain text contained ANSI escape")
        plain_by_width[w] = text_w
        styled_by_width[w] = tuple(slines)
    if src_file is not None and sha256_file_readonly(src_file) != src_sha:
        raise RecipeHostError("sidecar_mutated", f"{src_file} changed during read-only preview")
    rsha = _sha256(_canon(spec))
    basis = {"view_sha256": rsha, "kind": spec["kind"], "recording_id": rec_id, "cursor": eff_cur, "surface": surface, "plain_sha256": {str(k): _sha256(v) for k, v in sorted(plain_by_width.items())}}
    return HostPreviewReceipt(
        recipe_id=spec["view_id"], recipe_sha256=rsha, recording_id=rec_id,
        recording_source_sha256=src_sha, cursor=eff_cur, surface=surface,
        units={}, visible_rows=tuple(vis), omitted_rows=0, omitted_row_keys=(),
        omitted_groups=0, omitted_group_names=(), evidence_targets=tuple(refs),
        plain_by_width=plain_by_width, styled_by_width=styled_by_width,
        clipped_labels=tuple(clipped), receipt_sha256=_sha256(_canon(basis)),
        mark_kind=spec["params"].get("mark_kind"), view_kind=spec["kind"],
    )


def _evaluate_authored_preview(
    spec: dict[str, Any],
    recording: Mapping[str, Any] | Path,
    *,
    cursor: int | None,
    widths: Sequence[int],
    surface: str,
    selected_key: str | None,
    studio_loader: Any = None,
) -> HostPreviewReceipt:
    if spec.get("schema") == STUDIO_VIEW_SCHEMA:
        return _evaluate_studio_preview(spec, recording, cursor=cursor, widths=widths, surface=surface, selected_key=selected_key, studio_loader=studio_loader)
    return _evaluate_preview(spec, recording, cursor=cursor, widths=widths, surface=surface, selected_key=selected_key)


def _resolve_recording(
    recording: Mapping[str, Any] | Path,
    *,
    source_path: Sequence[str],
    cursor: int | None = None,
) -> tuple[str, int, str, dict[str, str], list[dict[str, Any]], set[str], Path | None]:
    source_file: Path | None = None
    if isinstance(recording, Path):
        source_file = recording
        doc = read_sidecar_readonly(recording, source_path=source_path, cursor=cursor)
    else:
        doc = dict(recording)
        if isinstance(doc.get("source_file"), str):
            source_file = Path(doc["source_file"])
    rec_cur = doc.get("cursor", 0)
    if type(rec_cur) is not int or rec_cur < 0:
        raise RecipeHostError("invalid_cursor", f"invalid cursor {rec_cur!r}")
    eff_cur = rec_cur if cursor is None else cursor
    if type(eff_cur) is not int or eff_cur < 0:
        raise RecipeHostError("invalid_cursor", f"invalid requested cursor {eff_cur!r}")
    units: dict[str, str] = {}
    if isinstance(doc.get("units"), Mapping):
        for k, v in doc["units"].items():
            units[_ident(k, "units.key")] = _clean_text(v, f"units[{k}]", max_len=32, allow_empty=True)
    container: Any = doc
    for seg in source_path:
        if not isinstance(container, Mapping) or seg not in container:
            raise RecipeHostError("missing_source_path", f"source_path {'.'.join(source_path)!r} not found")
        container = container[seg]
        if isinstance(container, Mapping) and isinstance(container.get("units"), Mapping):
            for k, v in container["units"].items():
                units[_ident(k, "units.key")] = _clean_text(v, f"units[{k}]", max_len=32, allow_empty=True)
    if not isinstance(container, list) or len(container) > _MAX_ROWS:
        raise RecipeHostError("invalid_rows", "resolved source_path must be a bounded list of rows")
    fields_set = set(units)
    if isinstance(doc.get("schema_fields"), list):
        fields_set.update(str(f) for f in doc["schema_fields"])
    rows: list[dict[str, Any]] = []
    for idx, r in enumerate(container):
        if not isinstance(r, Mapping):
            raise RecipeHostError("invalid_row", f"row {idx} must be an object")
        rc = r.get("cursor", r.get("seq"))
        if type(rc) is int and rc > eff_cur:
            continue
        rcopy = dict(r)
        fields_set.update(rcopy)
        rows.append(rcopy)
    src_sha = doc.get("source_sha256")
    if not isinstance(src_sha, str) or not _HEX64_RE.fullmatch(src_sha):
        basis = {k: v for k, v in doc.items() if k not in ("source_sha256", "source_file", "requested_cursor")}
        src_sha = _sha256(_canon(basis))
    rec_id = _clean_text(str(doc.get("recording_id") or f"rec-{src_sha[:12]}"), "recording_id", max_len=128)
    return rec_id, eff_cur, src_sha, units, rows, fields_set, source_file


def _match_filter(row: Mapping[str, Any], f: Mapping[str, Any]) -> bool:
    v, op = row.get(f["field"]), f["op"]
    if op == "present":
        return v is not None
    if op == "missing":
        return v is None
    if v is None:
        return False
    if op == "eq":
        return v == f["value"]
    if op == "ne":
        return v != f["value"]
    if op == "in":
        return v in f["value"]
    if type(v) not in (int, float) or not math.isfinite(v):
        return False
    tv = f["value"]
    return (op == "gt" and v > tv) or (op == "ge" and v >= tv) or (op == "lt" and v < tv) or (op == "le" and v <= tv)


def _cell(val: Any, unit: str | None, label: str) -> dict[str, Any]:
    if val is None:
        return {"kind": "unavailable", "reason": "missing", "blame": "missing"}
    if isinstance(val, bool):
        raise RecipeHostError("invalid_measurement", f"{label} boolean is not a measurement")
    if type(val) in (int, float):
        return {"kind": "measured", "value": _finite(val, label), "unit": unit or ""}
    if isinstance(val, str):
        return {"kind": "text", "value": _clean_text(val, label, max_len=256, allow_empty=True)}
    raise RecipeHostError("invalid_measurement", f"{label} unsupported type {type(val).__name__}")


def _fmt_cell(cell: Mapping[str, Any]) -> str:
    if cell["kind"] == "unavailable":
        return "Unavailable"
    if cell["kind"] == "text":
        return str(cell["value"])
    v = float(cell["value"])
    num = f"{int(v)}" if v.is_integer() and abs(v) < 1e12 else f"{v:.4g}"
    return f"{num} {cell['unit']}".strip()


def _agg_cells(cells: Sequence[Mapping[str, Any]], agg: str, unit: str) -> dict[str, Any]:
    if agg == "count":
        return {"kind": "measured", "value": float(sum(1 for c in cells if c["kind"] != "unavailable")), "unit": "count"}
    nums = [c for c in cells if c["kind"] == "measured"]
    if not nums:
        return {"kind": "unavailable", "reason": "no_measured_samples", "blame": "missing"}
    if len({c["unit"] for c in nums}) > 1:
        raise IncompatibleUnitsError("incompatible_units", "mixed units inside grouped field")
    u = nums[0]["unit"] or unit
    vals = [float(c["value"]) for c in nums]
    if agg == "mean":
        out = sum(vals) / len(vals)
    elif agg == "min":
        out = min(vals)
    elif agg == "max":
        out = max(vals)
    elif agg == "sum":
        out = sum(vals)
    else:
        out = float(_median(vals))
    return {"kind": "measured", "value": out, "unit": u}


def _wrap_segments(line: str, width: int) -> list[str]:
    if len(line) <= width:
        return [line]
    parts = [p.strip() for p in line.split(" | ")]
    if len(parts) == 1:
        return [line[i : i + width] for i in range(0, len(line), width)]
    out: list[str] = []
    cur = parts[0]
    for piece in parts[1:]:
        cand = f"{cur} | {piece}"
        if len(cand) <= width:
            cur = cand
        else:
            out.append(cur)
            cur = f"  {piece}"
    out.append(cur)
    return out


def _evaluate_preview(
    spec: dict[str, Any],
    recording: Mapping[str, Any] | Path,
    *,
    cursor: int | None,
    widths: Sequence[int],
    surface: str,
    selected_key: str | None,
) -> HostPreviewReceipt:
    if surface not in DEFAULT_SURFACES:
        raise RecipeHostError("invalid_surface", f"surface must be one of {DEFAULT_SURFACES}")
    if not widths or any(type(w) is not int or not 20 <= w <= 512 for w in widths):
        raise RecipeHostError("invalid_width", "widths must be integers in 20..512")
    rec_id, eff_cur, src_sha, units, raw_rows, fields_set, src_file = _resolve_recording(
        recording, source_path=spec["source_path"], cursor=cursor
    )
    needed = {spec["key_field"], spec["reference_field"], *spec["select"]}
    needed.update(f["field"] for f in spec["filters"])
    if spec["group_by"] is not None:
        needed.add(spec["group_by"]["field"])
    missing_f = sorted(f for f in needed if f not in fields_set)
    if missing_f:
        raise RecipeHostError("unknown_field", f"absent schema fields: {missing_f}")
    resolved_units = {f: units[f] for f in spec["select"] if f in units}
    paired = spec["paired"]
    if paired is not None:
        bf, cf = paired["baseline_field"], paired["candidate_field"]
        if bf not in units or cf not in units:
            raise IncompatibleUnitsError("unknown_field", f"paired fields {bf!r}, {cf!r} need declared units")
        if units[bf] != units[cf]:
            raise IncompatibleUnitsError("incompatible_units", f"{bf} [{units[bf]}] vs {cf} [{units[cf]}]")
        if "unit" in paired and units[bf] != paired["unit"]:
            raise IncompatibleUnitsError("incompatible_units", f"expected [{paired['unit']}], got [{units[bf]}]")
        resolved_units["delta"] = units[bf]
    gb = spec["group_by"]
    if gb is not None and gb["agg"] != "count":
        for f in spec["select"]:
            if any(type(r.get(f)) in (int, float) for r in raw_rows) and f not in units:
                raise IncompatibleUnitsError("unknown_field", f"grouped numeric field {f!r} needs declared unit")

    seen: set[str] = set()
    projected: list[dict[str, Any]] = []
    for idx, row in enumerate(raw_rows):
        if not all(_match_filter(row, flt) for flt in spec["filters"]):
            continue
        key = _clean_text(row.get(spec["key_field"]), f"row[{idx}].{spec['key_field']}", max_len=128)
        if key in seen:
            raise RecipeHostError("invalid_key", f"duplicate observation key {key!r}")
        seen.add(key)
        ref = _clean_text(row.get(spec["reference_field"]), f"{key}.{spec['reference_field']}", max_len=256)
        vals = {f: _cell(row.get(f), resolved_units.get(f), f"{key}.{f}") for f in spec["select"]}
        if paired is not None:
            bv, cv = vals[paired["baseline_field"]], vals[paired["candidate_field"]]
            if bv["kind"] == "measured" and cv["kind"] == "measured":
                vals["delta"] = {"kind": "measured", "value": cv["value"] - bv["value"], "unit": resolved_units["delta"]}
            else:
                vals["delta"] = {"kind": "unavailable", "reason": "incomplete_pair", "blame": "missing"}
        gv = None
        if gb is not None:
            raw_g = row.get(gb["field"])
            gv = "Unavailable" if raw_g is None else _clean_text(str(raw_g), f"{key}.{gb['field']}")
        projected.append({"key": key, "source_ref": ref, "values": vals, "_group": gv})

    display_fields = list(spec["select"]) + (["delta"] if paired else [])
    omitted_groups: list[str] = []
    if gb is not None:
        buckets: OrderedDict[str, list[dict[str, Any]]] = OrderedDict()
        for item in projected:
            buckets.setdefault(str(item["_group"]), []).append(item)
        grouped: list[dict[str, Any]] = []
        for gk, items in buckets.items():
            gvals = {"count": {"kind": "measured", "value": float(len(items)), "unit": "rows"}}
            for f in display_fields:
                gvals[f] = _agg_cells([it["values"][f] for it in items], gb["agg"], resolved_units.get(f, ""))
            grouped.append({
                "key": gk, "source_ref": items[0]["source_ref"], "values": gvals,
                "member_refs": sorted({it["source_ref"] for it in items}),
            })
        display_fields = ["count", *display_fields]
        working = grouped
    else:
        working = [{"key": p["key"], "source_ref": p["source_ref"], "values": p["values"]} for p in projected]

    def _skey(entry: Mapping[str, Any]) -> tuple[Any, ...]:
        parts: list[Any] = []
        for o in spec["order_by"]:
            fld, d = o["field"], o["direction"]
            if fld == spec["key_field"] or (gb and fld == gb["field"]):
                s = str(entry["key"])
                parts.append((0, 0, s if d == "asc" else "".join(chr(0x10FFFF - ord(c)) for c in s[:32])))
                continue
            c = entry["values"].get(fld)
            if not c or c["kind"] == "unavailable":
                parts.append((1, 0, ""))
            elif c["kind"] == "measured":
                parts.append((0, -c["value"] if d == "desc" else c["value"], ""))
            else:
                s = str(c["value"])
                parts.append((0, 0, s if d == "asc" else "".join(chr(0x10FFFF - ord(c)) for c in s[:32])))
        parts.append(str(entry["key"]))
        return tuple(parts)

    if spec["order_by"]:
        working.sort(key=_skey)
    elif gb is not None:
        working.sort(key=lambda e: str(e["key"]))
    if gb is not None and "max_groups" in gb and len(working) > gb["max_groups"]:
        omitted_groups = [str(r["key"]) for r in working[gb["max_groups"] :]]
        working = working[: gb["max_groups"]]
    omitted_rows: list[str] = []
    if len(working) > spec["max_rows"]:
        omitted_rows = [str(r["key"]) for r in working[spec["max_rows"] :]]
        working = working[: spec["max_rows"]]

    vis: list[dict[str, Any]] = []
    refs: list[str] = []
    for item in working:
        if item["source_ref"] not in refs:
            refs.append(item["source_ref"])
        fmt = {f: _fmt_cell(item["values"][f]) for f in display_fields}
        row_rec = {"key": item["key"], "source_ref": item["source_ref"], "values": item["values"], "formatted": fmt}
        if "member_refs" in item:
            row_rec["member_refs"] = item["member_refs"]
        vis.append(row_rec)

    plain_by_width: dict[int, str] = {}
    styled_by_width: dict[int, tuple[StyledLine, ...]] = {}
    clipped: list[str] = []
    for w in widths:
        if len(spec["title"]) > w:
            clipped.append(f"title@{w}:{spec['title']}")
        hdr = f"{spec['title']} | surface={surface} | recording={rec_id} | cursor={eff_cur}"
        if spec["mark_kind"] is not None:
            hdr = f"{hdr} | mark={spec['mark_kind']}"
        plines: list[str] = _wrap_segments(hdr, w)
        slines: list[StyledLine] = [StyledLine(ln, Style.HEADING) for ln in plines]
        if spec["mark_kind"] is not None:
            mark_wrapped = _wrap_segments(_render_recipe_mark_line(spec["mark_kind"], vis, display_fields, w), w)
            plines.extend(mark_wrapped)
            slines.extend(StyledLine(ln, Style.MUTED) for ln in mark_wrapped)
        for row in vis:
            sel = selected_key == row["key"]
            mark = "▸ " if sel else "  "
            bits = " | ".join(f"{f} {row['formatted'][f]}" for f in display_fields)
            wrapped = _wrap_segments(f"{mark}{row['key']} | {bits} | {row['source_ref']}", w)
            plines.extend(wrapped)
            st = Style.ADDED if sel else Style.NORMAL
            slines.extend(StyledLine(ln, st, key=row["key"]) for ln in wrapped)
        if omitted_rows:
            note = f"Omitted rows: {len(omitted_rows)} ({', '.join(omitted_rows[:6])})"
            plines.append(note)
            slines.append(StyledLine(note, Style.WARNING))
        if omitted_groups:
            note = f"Omitted groups: {len(omitted_groups)} ({', '.join(omitted_groups[:6])})"
            plines.append(note)
            slines.append(StyledLine(note, Style.WARNING))
        text_w = "\n".join(plines) + "\n"
        if any(c in text_w for c in _ANSI_CHARS):
            raise RecipeHostError("raw_ansi_forbidden", "rendered plain text contained ANSI escape")
        plain_by_width[w] = text_w
        styled_by_width[w] = tuple(slines)

    if src_file is not None and sha256_file_readonly(src_file) != src_sha:
        raise RecipeHostError("sidecar_mutated", f"{src_file} changed during read-only preview")

    rsha = _sha256(_canon(spec))
    receipt_basis = {
        "recipe_sha256": rsha, "recording_id": rec_id, "recording_source_sha256": src_sha,
        "cursor": eff_cur, "surface": surface, "widths": list(widths),
        "mark_kind": spec["mark_kind"],
        "visible_rows": vis, "omitted_rows": len(omitted_rows),
        "omitted_groups": len(omitted_groups), "evidence_targets": refs,
        "plain_sha256": {str(k): _sha256(v) for k, v in sorted(plain_by_width.items())},
    }
    return HostPreviewReceipt(
        recipe_id=spec["recipe_id"], recipe_sha256=rsha, recording_id=rec_id,
        recording_source_sha256=src_sha, cursor=eff_cur, surface=surface,
        units=resolved_units, visible_rows=tuple(vis),
        omitted_rows=len(omitted_rows), omitted_row_keys=tuple(omitted_rows),
        omitted_groups=len(omitted_groups), omitted_group_names=tuple(omitted_groups),
        evidence_targets=tuple(refs), plain_by_width=plain_by_width,
        styled_by_width=styled_by_width, clipped_labels=tuple(clipped),
        receipt_sha256=_sha256(_canon(receipt_basis)),
        mark_kind=spec["mark_kind"],
    )




@dataclass(frozen=True, slots=True)
class HostPreviewReceipt:
    recipe_id: str
    recipe_sha256: str
    recording_id: str
    recording_source_sha256: str
    cursor: int
    surface: str
    units: Mapping[str, str]
    visible_rows: tuple[Mapping[str, Any], ...]
    omitted_rows: int
    omitted_row_keys: tuple[str, ...]
    omitted_groups: int
    omitted_group_names: tuple[str, ...]
    evidence_targets: tuple[str, ...]
    plain_by_width: Mapping[int, str]
    styled_by_width: Mapping[int, tuple[StyledLine, ...]]
    clipped_labels: tuple[str, ...]
    receipt_sha256: str
    mark_kind: str | None = None
    view_kind: str = "recipe"
