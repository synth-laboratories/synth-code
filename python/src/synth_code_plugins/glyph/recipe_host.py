"""Host recipe apply/undo, side-effect-free preview, transfer, and authoring verification.

Implements the ``synth-code`` host-side authoring contract for ``SYN-6522`` and
``SYN-6504`` against the ``synth.glyph-recipe.v1`` and ``synth.glyph-finding.v1``
wire schemas while staying strictly import-safe against bundled ``synth-glyph==0.0.2``.
"""

from __future__ import annotations

import json
import math
import os
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from ._recipe_eval import (
    _ANSI_CHARS,
    _FINDING_KEYS,
    _MAX_UNDO_DEPTH,
    DEFAULT_SURFACES,
    DEFAULT_WIDTHS,
    EVIDENCE_MODES,
    FINDING_SCHEMA,
    LOCAL_STATE_KEYS,
    RECIPE_SCHEMA,
    STUDIO_VIEW_SCHEMA,
    VERIFICATION_SCHEMA,
    AuthoredView,
    ForgedReferenceError,
    HostPreviewReceipt,
    IncompatibleUnitsError,
    RecipeHostError,
    RecipeUndoError,
    StudioView,
    _canon,
    _cell,
    _check_keys,
    _clean_text,
    _evaluate_authored_preview,
    _evaluate_preview,
    _read_regular_file,
    _resolve_recording,
    _sha256,
    is_studio_view,
    read_sidecar_readonly,
    sha256_file_readonly,
    validate_authored_view,
    validate_recipe_v1,
    validate_studio_view,
)

SAVED_VIEW_SCHEMA = "synth.glyph-saved-view.v1"
_SAVED_VIEW_KEYS = frozenset({"schema", "view", "view_sha256", "provenance", "envelope_sha256"})
_PROVENANCE_KEYS = frozenset({"run", "seed", "revision"})
_OPTIONAL_PROVENANCE_KEYS = frozenset({"panel", "authoring"})
_AUTHORING_KEYS = frozenset({"question", "cursor", "recording_sha256", "parent_sha256", "selected_key"})


def _authoring_provenance(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, Mapping) or set(raw) != _AUTHORING_KEYS:
        raise RecipeHostError("invalid_authoring_provenance", "invalid recipe authoring context")
    cursor = raw["cursor"]
    if type(cursor) is not int or cursor < 0:
        raise RecipeHostError("invalid_cursor", "authoring cursor must be non-negative")
    result = {"question": _clean_text(raw["question"], "question"),
              "cursor": cursor, "selected_key": raw["selected_key"]}
    if result["selected_key"] is not None:
        result["selected_key"] = _clean_text(result["selected_key"], "selected_key")
    for key in ("recording_sha256", "parent_sha256"):
        value = raw[key]
        if key == "parent_sha256" and value is None:
            result[key] = None
            continue
        if not isinstance(value, str) or len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
            raise RecipeHostError("invalid_authoring_provenance", f"invalid {key}")
        result[key] = value
    return result


__all__ = [
    "DEFAULT_SURFACES",
    "DEFAULT_WIDTHS",
    "EVIDENCE_MODES",
    "FINDING_SCHEMA",
    "LOCAL_STATE_KEYS",
    "RECIPE_SCHEMA",
    "SAVED_VIEW_SCHEMA",
    "STUDIO_VIEW_SCHEMA",
    "VERIFICATION_SCHEMA",
    "ApplyReceipt",
    "AuthoredView",
    "AuthoredViewVerificationReport",
    "BlindReaderClaim",
    "CandidateApplyReceipt",
    "FindingReopenReceipt",
    "ForgedReferenceError",
    "HostMountSnapshot",
    "HostPreviewReceipt",
    "IncompatibleUnitsError",
    "RecipeHost",
    "RecipeHostError",
    "RecipeUndoError",
    "SavedViewReceipt",
    "StudioView",
    "TransferReceipt",
    "VerificationCheck",
    "ViewRevisionRecord",
    "apply_authored_view_to_candidate",
    "is_studio_view",
    "load_authored_view",
    "read_sidecar_readonly",
    "save_authored_view",
    "sha256_file_readonly",
    "validate_authored_view",
    "validate_recipe_v1",
    "validate_studio_view",
    "verify_authored_view",
]


def _spec_id(spec: Mapping[str, Any]) -> str:
    return str(spec["view_id"]) if spec.get("schema") == STUDIO_VIEW_SCHEMA else str(spec["recipe_id"])


def _spec_kind(spec: Mapping[str, Any]) -> str:
    return str(spec["kind"]) if spec.get("schema") == STUDIO_VIEW_SCHEMA else "recipe"


def _atomic_write_json(path: Path, payload: Mapping[str, Any], *, exclusive: bool = False) -> str:
    target = Path(path)
    try:
        st = target.lstat()
    except FileNotFoundError:
        pass
    else:
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise RecipeHostError("save_target_refused", f"{target} must be a regular file path")
    target.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
    tmp_path = target.parent / f".{target.name}.{uuid4().hex[:12]}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(os.fspath(tmp_path), flags, 0o600)
        try:
            view = memoryview(raw)
            written = 0
            while written < len(raw):
                written += os.write(fd, view[written:])
            os.fsync(fd)
        finally:
            os.close(fd)
        if exclusive:
            try:
                os.link(tmp_path, target)
            except FileExistsError as error:
                raise RecipeHostError("recipe_revision_exists", f"{target} already exists") from error
            tmp_path.unlink()
        else:
            os.replace(tmp_path, target)
        try:
            dir_fd = os.open(os.fspath(target.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    except Exception:
        try:
            os.unlink(os.fspath(tmp_path))
        except OSError:
            pass
        raise
    return _sha256(raw.decode("utf-8"))


@dataclass(frozen=True, slots=True)
class HostMountSnapshot:
    revision: int
    active_recipe_id: str | None
    active_recipe_sha256: str | None
    active_recipe: Mapping[str, Any] | None
    layout_spec: Mapping[str, Any]
    mounted_views: tuple[str, ...]
    selection_key: str | None
    scroll_offset: int
    draft_text: str
    snapshot_sha256: str


def _make_snapshot(
    *, revision: int, active_recipe: dict[str, Any] | None, layout_spec: Mapping[str, Any],
    mounted_views: tuple[str, ...], selection_key: str | None, scroll_offset: int, draft_text: str,
) -> HostMountSnapshot:
    rid = None if active_recipe is None else _spec_id(active_recipe)
    rsha = None if active_recipe is None else _sha256(_canon(active_recipe))
    basis = {
        "revision": revision, "active_recipe_id": rid, "active_recipe_sha256": rsha,
        "layout_spec": dict(layout_spec), "mounted_views": list(mounted_views),
        "selection_key": selection_key, "scroll_offset": scroll_offset, "draft_text": draft_text,
    }
    return HostMountSnapshot(
        revision=revision, active_recipe_id=rid, active_recipe_sha256=rsha,
        active_recipe=None if active_recipe is None else dict(active_recipe),
        layout_spec=dict(layout_spec), mounted_views=mounted_views,
        selection_key=selection_key, scroll_offset=scroll_offset, draft_text=draft_text,
        snapshot_sha256=_sha256(_canon(basis)),
    )




@dataclass(frozen=True, slots=True)
class ViewRevisionRecord:
    revision: int
    question: str
    author: str
    reason: str
    recipe_id: str
    recipe_sha256: str
    source_fields: tuple[str, ...]
    aggregation: str | None
    cursor: int
    preview_receipt_sha256: str
    prior_snapshot_sha256: str
    new_snapshot_sha256: str


@dataclass(frozen=True, slots=True)
class ApplyReceipt:
    revision: int
    recipe_id: str
    recipe_sha256: str
    prior_snapshot_sha256: str
    new_snapshot_sha256: str
    preview_receipt_sha256: str
    undo_depth: int


@dataclass(frozen=True, slots=True)
class UndoReceipt:
    restored_revision: int
    restored_snapshot_sha256: str
    expected_snapshot_sha256: str
    remaining_undo_depth: int


@dataclass(frozen=True, slots=True)
class FindingReopenReceipt:
    ok: bool
    finding_id: str
    recording_id: str
    cursor: int
    record_key: str
    source_ref: str
    verified_fields: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class TransferReceipt:
    recipe_id: str
    recipe_sha256: str
    target_recording_id: str
    overlap_keys: tuple[str, ...]
    disjoint_entities: bool
    preview: HostPreviewReceipt
    origin_finding_reopen: FindingReopenReceipt | None = None


@dataclass(frozen=True, slots=True)
class SavedViewReceipt:
    path: str
    view_id: str
    view_kind: str
    view_sha256: str
    origin_run: str
    origin_seed: str
    origin_revision: int
    envelope_sha256: str
    origin_panel: str | None = None


@dataclass(frozen=True, slots=True)
class CandidateApplyReceipt:
    view_id: str
    view_kind: str
    view_sha256: str
    origin_run: str
    origin_seed: str
    origin_revision: int
    candidate_run: str
    candidate_arm: str | None
    transfer: TransferReceipt
    applied: ApplyReceipt


class RecipeHost:
    """Authoritative host controller for recipe preview, apply, undo, transfer, and reopen."""

    def __init__(
        self,
        *,
        layout_spec: Mapping[str, Any] | None = None,
        mounted_views: Sequence[str] = ("glyph-job",),
    ) -> None:
        self._current = _make_snapshot(
            revision=0, active_recipe=None, layout_spec=layout_spec or {"mode": "split", "ratio": 0.5},
            mounted_views=tuple(mounted_views), selection_key=None, scroll_offset=0, draft_text="",
        )
        self._undo_stack: list[HostMountSnapshot] = []
        self._revisions: list[ViewRevisionRecord] = []

    def snapshot(self) -> HostMountSnapshot:
        return self._current

    def revisions(self) -> tuple[ViewRevisionRecord, ...]:
        return tuple(self._revisions)

    def set_local_state(
        self, *, selection_key: str | None = None, scroll_offset: int | None = None, draft_text: str | None = None,
    ) -> HostMountSnapshot:
        sel = self._current.selection_key if selection_key is None else _clean_text(selection_key, "selection_key")
        scr = self._current.scroll_offset if scroll_offset is None else scroll_offset
        if type(scr) is not int or scr < 0:
            raise RecipeHostError("invalid_scroll", "scroll_offset must be non-negative int")
        dft = self._current.draft_text if draft_text is None else _clean_text(draft_text, "draft_text", allow_empty=True)
        self._current = _make_snapshot(
            revision=self._current.revision,
            active_recipe=None if self._current.active_recipe is None else dict(self._current.active_recipe),
            layout_spec=self._current.layout_spec, mounted_views=self._current.mounted_views,
            selection_key=sel, scroll_offset=scr, draft_text=dft,
        )
        return self._current

    def on_unrelated_episode_complete(self, completed_episode_id: str) -> HostMountSnapshot:
        """Record an unrelated episode settling while strictly preserving selection, scroll, and draft."""
        _clean_text(completed_episode_id, "completed_episode_id")
        return self._current

    def preview(
        self,
        recipe: Mapping[str, Any] | StudioView,
        recording: Mapping[str, Any] | Path,
        *,
        cursor: int | None = None,
        widths: Sequence[int] = DEFAULT_WIDTHS,
        surface: str = "synth_code",
        selected_key: str | None = None,
        studio_loader: Any = None,
    ) -> HostPreviewReceipt:
        """Side-effect-free preview across requested widths; asserts host snapshot unchanged."""
        before_sha = self._current.snapshot_sha256
        spec = validate_authored_view(recipe)
        receipt = _evaluate_authored_preview(
            spec, recording, cursor=cursor, widths=widths, surface=surface,
            selected_key=selected_key if selected_key is not None else self._current.selection_key,
            studio_loader=studio_loader,
        )
        if self._current.snapshot_sha256 != before_sha:
            raise RecipeHostError("preview_side_effect", "preview mutated host snapshot")
        return receipt

    def apply(
        self,
        recipe: Mapping[str, Any] | StudioView,
        recording: Mapping[str, Any] | Path,
        *,
        cursor: int | None = None,
        width: int = 80,
        reason: str = "",
        author: str = "human",
        question: str = "",
        layout_spec: Mapping[str, Any] | None = None,
        studio_loader: Any = None,
    ) -> ApplyReceipt:
        """Validate, preview, and atomically apply a Recipe or StudioView revision with undo."""
        spec = validate_authored_view(recipe)
        sid = _spec_id(spec)
        _clean_text(reason, "reason", allow_empty=True)
        _clean_text(author, "author", max_len=64)
        _clean_text(question, "question", allow_empty=True)
        prev = _evaluate_authored_preview(
            spec, recording, cursor=cursor, widths=(width,), surface="synth_code",
            selected_key=self._current.selection_key, studio_loader=studio_loader,
        )
        prior = self._current
        prefix = "studio" if spec.get("schema") == STUDIO_VIEW_SCHEMA else "recipe"
        new_views = tuple(dict.fromkeys((*prior.mounted_views, f"{prefix}:{sid}")))
        nxt = _make_snapshot(
            revision=prior.revision + 1, active_recipe=spec,
            layout_spec=prior.layout_spec if layout_spec is None else dict(layout_spec),
            mounted_views=new_views, selection_key=prior.selection_key,
            scroll_offset=prior.scroll_offset, draft_text=prior.draft_text,
        )
        self._undo_stack.append(prior)
        if len(self._undo_stack) > _MAX_UNDO_DEPTH:
            self._undo_stack = self._undo_stack[-_MAX_UNDO_DEPTH:]
        self._current = nxt
        source_fields = (spec["kind"],) if spec.get("schema") == STUDIO_VIEW_SCHEMA else tuple(spec["select"])
        agg = None if spec.get("schema") == STUDIO_VIEW_SCHEMA or spec["group_by"] is None else spec["group_by"]["agg"]
        self._revisions.append(ViewRevisionRecord(
            revision=nxt.revision, question=question, author=author, reason=reason,
            recipe_id=sid, recipe_sha256=prev.recipe_sha256,
            source_fields=source_fields, aggregation=agg,
            cursor=prev.cursor, preview_receipt_sha256=prev.receipt_sha256,
            prior_snapshot_sha256=prior.snapshot_sha256, new_snapshot_sha256=nxt.snapshot_sha256,
        ))
        return ApplyReceipt(
            revision=nxt.revision, recipe_id=sid, recipe_sha256=prev.recipe_sha256,
            prior_snapshot_sha256=prior.snapshot_sha256, new_snapshot_sha256=nxt.snapshot_sha256,
            preview_receipt_sha256=prev.receipt_sha256, undo_depth=len(self._undo_stack),
        )

    def undo(self) -> UndoReceipt:
        """Restore the exact prior mount/layout snapshot and verify its SHA-256."""
        if not self._undo_stack:
            raise RecipeUndoError("nothing_to_undo", "undo stack is empty")
        expected = self._undo_stack.pop()
        rebuilt = _make_snapshot(
            revision=expected.revision,
            active_recipe=None if expected.active_recipe is None else dict(expected.active_recipe),
            layout_spec=expected.layout_spec, mounted_views=expected.mounted_views,
            selection_key=expected.selection_key, scroll_offset=expected.scroll_offset,
            draft_text=expected.draft_text,
        )
        if rebuilt.snapshot_sha256 != expected.snapshot_sha256:
            raise RecipeUndoError("undo_digest_mismatch", "restored snapshot SHA-256 mismatch")
        self._current = rebuilt
        return UndoReceipt(
            restored_revision=rebuilt.revision, restored_snapshot_sha256=rebuilt.snapshot_sha256,
            expected_snapshot_sha256=expected.snapshot_sha256, remaining_undo_depth=len(self._undo_stack),
        )

    def export_recipe(self) -> dict[str, Any]:
        """Export the active Recipe or StudioView stripped of local placement, focus, scroll, and draft."""
        if self._current.active_recipe is None:
            raise RecipeHostError("no_active_recipe", "no recipe is currently applied")
        return validate_authored_view(self._current.active_recipe)

    def export_finding(
        self, preview: HostPreviewReceipt, record_key: str, *, summary: str = "", finding_id: str | None = None,
    ) -> dict[str, Any]:
        """Export a standalone ``synth.glyph-finding.v1`` anchored to recording 1 (no local state)."""
        row = next((r for r in preview.visible_rows if r["key"] == record_key), None)
        if row is None:
            raise ForgedReferenceError("forged_reference", f"{record_key!r} is absent from preview")
        _clean_text(summary, "summary", allow_empty=True)
        fid = finding_id or f"find-{preview.recording_id[:12]}-{record_key[:20]}"
        unsigned = {
            "schema": FINDING_SCHEMA, "finding_id": _clean_text(fid, "finding_id", max_len=128),
            "recipe_id": preview.recipe_id, "recipe_sha256": preview.recipe_sha256,
            "recording_id": preview.recording_id, "recording_source_sha256": preview.recording_source_sha256,
            "cursor": preview.cursor, "record_key": record_key, "source_ref": str(row["source_ref"]),
            "claimed_values": {k: dict(v) for k, v in row["values"].items()},
            "summary": summary, "preview_receipt_sha256": preview.receipt_sha256,
        }
        return {**unsigned, "finding_sha256": _sha256(_canon(unsigned))}

    def reopen_finding(
        self, finding: Mapping[str, Any], recording: Mapping[str, Any] | Path, *, recipe: Mapping[str, Any] | None = None,
    ) -> FindingReopenReceipt:
        """Reopen a finding against its exact origin recording and verify digest, ref, and values."""
        if not isinstance(finding, Mapping):
            raise RecipeHostError("invalid_finding", "finding must be an object")
        _check_keys(finding, _FINDING_KEYS, "finding")
        if set(finding) != _FINDING_KEYS or finding["schema"] != FINDING_SCHEMA:
            raise RecipeHostError("invalid_finding", "finding schema or keys invalid")
        unsigned = {k: v for k, v in finding.items() if k != "finding_sha256"}
        if finding["finding_sha256"] != _sha256(_canon(unsigned)):
            raise ForgedReferenceError("finding_digest_mismatch", f"tampered finding {finding['finding_id']!r}")
        spec = validate_recipe_v1(recipe) if recipe is not None else None
        spath = spec["source_path"] if spec is not None else ("rows",)
        rec_id, _, src_sha, units, rows, _, _ = _resolve_recording(recording, source_path=spath, cursor=finding["cursor"])
        if rec_id != finding["recording_id"] or src_sha != finding["recording_source_sha256"]:
            raise ForgedReferenceError("recording_mismatch", f"finding targets {finding['recording_id']}, got {rec_id}")
        if spec is not None:
            if _sha256(_canon(spec)) != finding["recipe_sha256"]:
                raise ForgedReferenceError("recipe_digest_mismatch", "recipe digest differs from finding")
            prev = _evaluate_preview(spec, recording, cursor=finding["cursor"], widths=(80,), surface="synth_code", selected_key=None)
            matched = next((r for r in prev.visible_rows if r["key"] == finding["record_key"]), None)
            if matched is None or matched["source_ref"] != finding["source_ref"]:
                raise ForgedReferenceError("forged_reference", "record_key/source_ref absent from reopened preview")
            for fld, claimed in finding["claimed_values"].items():
                if matched["values"].get(fld) != dict(claimed):
                    raise ForgedReferenceError("value_mismatch", f"{fld}: claimed {claimed!r} != actual {matched['values'].get(fld)!r}")
        else:
            mrow = next((r for r in rows if finding["record_key"] in r.values() and finding["source_ref"] in r.values()), None)
            if mrow is None:
                raise ForgedReferenceError("forged_reference", "record_key/source_ref absent from recording")
            for fld, claimed in finding["claimed_values"].items():
                if fld in ("delta", "count") and fld not in mrow:
                    continue
                actual = _cell(mrow.get(fld), units.get(fld), f"{finding['record_key']}.{fld}")
                if actual != dict(claimed):
                    raise ForgedReferenceError("value_mismatch", f"{fld}: claimed {claimed!r} != actual {actual!r}")
        return FindingReopenReceipt(
            ok=True, finding_id=str(finding["finding_id"]), recording_id=rec_id,
            cursor=int(finding["cursor"]), record_key=str(finding["record_key"]),
            source_ref=str(finding["source_ref"]), verified_fields=tuple(sorted(finding["claimed_values"])),
        )

    def transfer_to_recording(
        self,
        recipe: Mapping[str, Any] | StudioView,
        target_recording: Mapping[str, Any] | Path,
        *,
        origin_keys: Sequence[str] = (),
        origin_finding: Mapping[str, Any] | None = None,
        origin_recording: Mapping[str, Any] | Path | None = None,
        cursor: int | None = None,
        width: int = 80,
        studio_loader: Any = None,
    ) -> TransferReceipt:
        """Apply a saved Recipe or StudioView to a second recording and optionally reopen finding."""
        spec = validate_authored_view(recipe)
        prev = _evaluate_authored_preview(
            spec, target_recording, cursor=cursor, widths=(width,), surface="synth_code",
            selected_key=None, studio_loader=studio_loader,
        )
        target_tokens = {str(r["key"]) for r in prev.visible_rows} | set(prev.evidence_targets)
        for row in prev.visible_rows:
            for field in ("source_ref", "baseline_ref", "candidate_ref"):
                val = row.get(field)
                if isinstance(val, str) and val:
                    target_tokens.add(val)
        overlap = tuple(sorted(set(origin_keys) & target_tokens))
        reopened = None
        if origin_finding is not None:
            if origin_recording is None:
                raise RecipeHostError("missing_origin_recording", "origin_recording is required to reopen finding")
            reopened = self.reopen_finding(origin_finding, origin_recording, recipe=spec)
        return TransferReceipt(
            recipe_id=_spec_id(spec), recipe_sha256=prev.recipe_sha256,
            target_recording_id=prev.recording_id, overlap_keys=overlap,
            disjoint_entities=(len(overlap) == 0), preview=prev, origin_finding_reopen=reopened,
        )

    def save_view(
        self,
        path: Path,
        *,
        origin_run: str,
        origin_seed: str = "",
        origin_revision: int | None = None,
        panel: str | None = None,
    ) -> SavedViewReceipt:
        """Export the active authored view atomically to disk with origin provenance."""
        return save_authored_view(
            self,
            path,
            origin_run=origin_run,
            origin_seed=origin_seed,
            origin_revision=origin_revision,
            panel=panel,
        )

    def apply_saved_view(
        self,
        saved: Path | Mapping[str, Any],
        candidate_recording: Mapping[str, Any] | Path,
        *,
        candidate_run: str,
        baseline_source: str | None = None,
        candidate_arm: str | None = None,
        candidate_source: str | None = None,
        origin_keys: Sequence[str] = (),
        origin_refs: Sequence[str] = (),
        strict_disjoint: bool = True,
        origin_finding: Mapping[str, Any] | None = None,
        origin_recording: Mapping[str, Any] | Path | None = None,
        cursor: int | None = None,
        width: int = 80,
        author: str = "human",
        reason: str = "apply_saved_view",
        question: str = "",
        studio_loader: Any = None,
    ) -> CandidateApplyReceipt:
        """Load a saved view, rebind it to a new candidate, verify transfer, and apply preserving draft."""
        return apply_authored_view_to_candidate(
            self, saved, candidate_recording, candidate_run=candidate_run, baseline_source=baseline_source,
            candidate_arm=candidate_arm, candidate_source=candidate_source, origin_keys=origin_keys,
            origin_refs=origin_refs, strict_disjoint=strict_disjoint, origin_finding=origin_finding,
            origin_recording=origin_recording, cursor=cursor, width=width, author=author,
            reason=reason, question=question, studio_loader=studio_loader,
        )


def _declared_recording_ids(recording: Mapping[str, Any] | Path) -> tuple[Any, Any]:
    if isinstance(recording, Mapping):
        return recording.get("run"), recording.get("recording_id")
    target = Path(recording)
    raw_bytes, _ = _read_regular_file(target)
    text = raw_bytes.decode("utf-8").strip()
    if not text:
        return None, None
    first_chunk = text.splitlines()[0] if target.suffix.lower() in (".jsonl", ".ndjson") else text
    try:
        doc = json.loads(first_chunk)
    except json.JSONDecodeError:
        return None, None
    if not isinstance(doc, Mapping):
        return None, None
    return doc.get("run"), doc.get("recording_id")


def _collect_step_rollout_refs(recording: Mapping[str, Any] | Path) -> set[str]:
    if not isinstance(recording, Mapping):
        return set()
    found: set[str] = set()
    for key in ("episode_steps", "baseline_steps", "candidate_steps"):
        items = recording.get(key)
        if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
            continue
        for item in items:
            ref = item.get("rollout_ref") if isinstance(item, Mapping) else getattr(item, "rollout_ref", None)
            if isinstance(ref, str) and ref:
                found.add(ref)
    return found


def save_authored_view(
    source: RecipeHost | Mapping[str, Any] | StudioView,
    path: Path,
    *,
    origin_run: str,
    origin_seed: str = "",
    origin_revision: int | None = None,
    panel: str | None = None,
    authoring: Mapping[str, Any] | None = None,
) -> SavedViewReceipt:
    """Atomically persist a validated Recipe or StudioView with origin run/seed/revision provenance."""
    if isinstance(source, RecipeHost):
        spec = source.export_recipe()
        rev = source.snapshot().revision if origin_revision is None else origin_revision
    else:
        spec = validate_authored_view(source)
        rev = 0 if origin_revision is None else origin_revision
    run_clean = _clean_text(origin_run, "origin_run", max_len=128)
    seed_clean = _clean_text(origin_seed, "origin_seed", max_len=95, allow_empty=True)
    panel_clean = None if panel is None else _clean_text(panel, "panel", max_len=128)
    if type(rev) is not int or rev < 0:
        raise RecipeHostError("invalid_revision", "origin_revision must be a non-negative integer")
    provenance: dict[str, Any] = {"run": run_clean, "seed": seed_clean, "revision": rev}
    if panel_clean is not None:
        provenance["panel"] = panel_clean
    if authoring is not None:
        provenance["authoring"] = _authoring_provenance(authoring)
    vsha = _sha256(_canon(spec))
    unsigned = {
        "schema": SAVED_VIEW_SCHEMA,
        "view": spec,
        "view_sha256": vsha,
        "provenance": provenance,
    }
    env_sha = _sha256(_canon(unsigned))
    envelope = {**unsigned, "envelope_sha256": env_sha}
    _atomic_write_json(Path(path), envelope, exclusive=authoring is not None)
    return SavedViewReceipt(
        path=os.fspath(Path(path)),
        view_id=_spec_id(spec),
        view_kind=_spec_kind(spec),
        view_sha256=vsha,
        origin_run=run_clean,
        origin_seed=seed_clean,
        origin_revision=rev,
        envelope_sha256=env_sha,
        origin_panel=panel_clean,
    )


def load_authored_view(path: Path) -> dict[str, Any]:
    """Read a saved authored view via ``O_NOFOLLOW`` and verify schema and SHA-256 digests."""
    raw_bytes, _ = _read_regular_file(Path(path))
    doc = json.loads(raw_bytes.decode("utf-8"))
    return _validate_saved_envelope(doc)


def _validate_saved_envelope(doc: Any) -> dict[str, Any]:
    if not isinstance(doc, Mapping):
        raise RecipeHostError("invalid_saved_view", "saved view envelope must be an object")
    _check_keys(doc, _SAVED_VIEW_KEYS, "saved_view")
    if set(doc) != _SAVED_VIEW_KEYS or doc["schema"] != SAVED_VIEW_SCHEMA:
        raise RecipeHostError("invalid_saved_view", "saved view schema or keys invalid")
    prov = doc["provenance"]
    if not isinstance(prov, Mapping) or not (_PROVENANCE_KEYS <= set(prov) <= (_PROVENANCE_KEYS | _OPTIONAL_PROVENANCE_KEYS)):
        raise RecipeHostError("invalid_saved_view", "saved view provenance invalid")
    run_clean = _clean_text(prov["run"], "provenance.run", max_len=128)
    seed_clean = _clean_text(prov["seed"], "provenance.seed", max_len=95, allow_empty=True)
    norm_prov: dict[str, Any] = {"run": run_clean, "seed": seed_clean}
    rev = prov["revision"]
    if type(rev) is not int or rev < 0:
        raise RecipeHostError("invalid_saved_view", "provenance.revision must be non-negative int")
    norm_prov["revision"] = rev
    if "panel" in prov:
        norm_prov["panel"] = _clean_text(prov["panel"], "provenance.panel", max_len=128)
    if "authoring" in prov:
        norm_prov["authoring"] = _authoring_provenance(prov["authoring"])
    spec = validate_authored_view(doc["view"])
    vsha = _sha256(_canon(spec))
    if doc["view_sha256"] != vsha:
        raise ForgedReferenceError("view_digest_mismatch", "saved view payload digest mismatch")
    unsigned = {k: v for k, v in doc.items() if k != "envelope_sha256"}
    if doc["envelope_sha256"] != _sha256(_canon(unsigned)):
        raise ForgedReferenceError("envelope_digest_mismatch", "saved view envelope digest mismatch")
    return {
        "schema": SAVED_VIEW_SCHEMA,
        "view": spec,
        "view_sha256": vsha,
        "provenance": norm_prov,
        "envelope_sha256": str(doc["envelope_sha256"]),
    }


def apply_authored_view_to_candidate(
    host: RecipeHost,
    saved: Path | Mapping[str, Any],
    candidate_recording: Mapping[str, Any] | Path,
    *,
    candidate_run: str,
    baseline_source: str | None = None,
    candidate_arm: str | None = None,
    candidate_source: str | None = None,
    origin_keys: Sequence[str] = (),
    origin_refs: Sequence[str] = (),
    strict_disjoint: bool = True,
    origin_finding: Mapping[str, Any] | None = None,
    origin_recording: Mapping[str, Any] | Path | None = None,
    cursor: int | None = None,
    width: int = 80,
    author: str = "human",
    reason: str = "apply_saved_view",
    question: str = "",
    studio_loader: Any = None,
) -> CandidateApplyReceipt:
    """Transfer a saved view onto a new candidate recording and apply it on ``host``."""
    if type(strict_disjoint) is not bool:
        raise RecipeHostError("invalid_argument", "strict_disjoint must be a boolean")
    cand_run_clean = _clean_text(candidate_run, "candidate_run", max_len=128)
    base_src_clean = None if baseline_source is None else _clean_text(baseline_source, "baseline_source", max_len=128)
    cand_arm_clean = None if candidate_arm is None else _clean_text(candidate_arm, "candidate_arm", max_len=80)
    cand_src_clean = None if candidate_source is None else _clean_text(candidate_source, "candidate_source", max_len=128)
    decl_run, decl_rec_id = _declared_recording_ids(candidate_recording)
    if decl_run is not None and (type(decl_run) is not str or decl_run != cand_run_clean):
        raise ForgedReferenceError(
            "candidate_run_mismatch",
            f"candidate recording run {decl_run!r} does not match candidate_run {cand_run_clean!r}",
        )
    if decl_rec_id is not None and (type(decl_rec_id) is not str or decl_rec_id != cand_run_clean):
        raise ForgedReferenceError(
            "candidate_run_mismatch",
            f"candidate recording recording_id {decl_rec_id!r} does not match candidate_run {cand_run_clean!r}",
        )
    envelope = load_authored_view(saved) if isinstance(saved, Path) else _validate_saved_envelope(saved)
    spec = dict(envelope["view"])
    if spec.get("schema") == STUDIO_VIEW_SCHEMA:
        params = dict(spec["params"])
        if base_src_clean is not None:
            params["baseline_source"] = base_src_clean
        if cand_arm_clean is not None:
            params["candidate_arm"] = cand_arm_clean
        params["candidate_source"] = cand_src_clean if cand_src_clean is not None else cand_run_clean
        spec["params"] = params
        spec = validate_studio_view(spec)
    transfer = host.transfer_to_recording(
        spec, candidate_recording, origin_keys=origin_keys, origin_finding=origin_finding,
        origin_recording=origin_recording, cursor=cursor, width=width, studio_loader=studio_loader,
    )
    prov = envelope["provenance"]
    origin_run = str(prov["run"])
    if strict_disjoint:
        forbidden_refs = {str(ref) for ref in origin_refs if ref}
        forbidden_all = {str(key) for key in origin_keys if key} | forbidden_refs
        target_refs = set(transfer.preview.evidence_targets) | _collect_step_rollout_refs(candidate_recording)
        for row in transfer.preview.visible_rows:
            for field in ("source_ref", "baseline_ref", "candidate_ref"):
                val = row.get(field)
                if isinstance(val, str) and val:
                    target_refs.add(val)
        bleed = set(transfer.overlap_keys) | (forbidden_all & target_refs)
        if forbidden_refs:
            rendered = transfer.preview.plain_by_width.get(width, "")
            bleed |= {ref for ref in forbidden_refs if ref in rendered}
        if origin_run != cand_run_clean:
            stale_prefix = f"studio://{origin_run}/"
            bleed |= {ref for ref in transfer.preview.evidence_targets if ref.startswith(stale_prefix)}
        if bleed:
            raise ForgedReferenceError(
                "origin_entity_bleed",
                f"candidate {cand_run_clean!r} contains origin entities or rollout refs: {sorted(bleed)}",
            )
    applied = host.apply(
        spec, candidate_recording, cursor=cursor, width=width, author=author,
        reason=reason, question=question, studio_loader=studio_loader,
    )
    return CandidateApplyReceipt(
        view_id=_spec_id(spec),
        view_kind=_spec_kind(spec),
        view_sha256=_sha256(_canon(spec)),
        origin_run=origin_run,
        origin_seed=str(prov["seed"]),
        origin_revision=int(prov["revision"]),
        candidate_run=cand_run_clean,
        candidate_arm=cand_arm_clean,
        transfer=transfer,
        applied=applied,
    )


@dataclass(frozen=True, slots=True)
class BlindReaderClaim:
    """Claim produced by a blind reader who inspected rendered output without authoring the view."""

    record_key: str
    source_ref: str
    field_values: Mapping[str, float | int | str | None]
    notes: str = ""


@dataclass(frozen=True, slots=True)
class VerificationCheck:
    name: str
    passed: bool
    code: str
    detail: str


@dataclass(frozen=True, slots=True)
class AuthoredViewVerificationReport:
    schema: str
    ok: bool
    question: str
    evidence_mode: str
    recipe_id: str
    recipe_sha256: str
    recording_id: str
    recording_source_sha256: str
    cursor: int
    checks: tuple[VerificationCheck, ...]
    widths_checked: tuple[int, ...]
    surfaces_checked: tuple[str, ...]
    clipped_labels: tuple[str, ...]
    revision_count: int
    report_sha256: str

    def failed_codes(self) -> tuple[str, ...]:
        return tuple(c.code for c in self.checks if not c.passed)


def verify_authored_view(
    question: str,
    recipe: Mapping[str, Any] | StudioView,
    recording: Mapping[str, Any] | Path,
    blind_reader_claims: Sequence[BlindReaderClaim],
    *,
    cursor: int | None = None,
    widths: Sequence[int] = DEFAULT_WIDTHS,
    surfaces: Sequence[str] = DEFAULT_SURFACES,
    evidence_mode: str = "deterministic_replay",
    require_unclipped: bool = True,
    revision_history: Sequence[ViewRevisionRecord] = (),
    studio_loader: Any = None,
) -> AuthoredViewVerificationReport:
    """Verify an authored ``recipe.v1`` or ``studio-view.v1`` contract fail-closed."""
    checks: list[VerificationCheck] = []
    q_clean = question.strip() if isinstance(question, str) else ""
    if evidence_mode not in EVIDENCE_MODES:
        checks.append(VerificationCheck("evidence_mode_labeling", False, "invalid_evidence_mode", f"got {evidence_mode!r}"))
    else:
        checks.append(VerificationCheck("evidence_mode_labeling", True, "ok", evidence_mode))

    try:
        _clean_text(q_clean, "question")
        spec = validate_authored_view(recipe)
        sid = _spec_id(spec)
        studio_spec = spec.get("schema") == STUDIO_VIEW_SCHEMA
        checks.append(VerificationCheck("recipe_schema_and_hygiene", True, "ok", sid))
    except RecipeHostError as exc:
        checks.append(VerificationCheck("recipe_schema_and_hygiene", False, exc.code, exc.detail))
        basis = {"q": q_clean, "mode": evidence_mode, "checks": [(c.name, c.passed, c.code) for c in checks]}
        return AuthoredViewVerificationReport(
            VERIFICATION_SCHEMA, False, q_clean, evidence_mode, "", "", "", "", 0,
            tuple(checks), tuple(widths), tuple(surfaces), (), len(revision_history), _sha256(_canon(basis)),
        )

    rsha = _sha256(_canon(spec))
    anchor: HostPreviewReceipt | None = None
    all_clipped: list[str] = []
    try:
        anchor = _evaluate_authored_preview(
            spec, recording, cursor=cursor, widths=widths, surface=surfaces[0],
            selected_key=None, studio_loader=studio_loader,
        )
        if studio_spec and not anchor.visible_rows and any("studio_unavailable" in txt for txt in anchor.plain_by_width.values()):
            raise RecipeHostError("studio_unavailable", "synth_glyph.studio unavailable")
        checks.append(VerificationCheck("unit_safety", True, "ok", f"units={dict(anchor.units)}"))
    except RecipeHostError as exc:
        checks.append(VerificationCheck("unit_safety", False, exc.code, exc.detail))
        basis = {"r": rsha, "mode": evidence_mode, "checks": [(c.name, c.passed, c.code) for c in checks]}
        return AuthoredViewVerificationReport(
            VERIFICATION_SCHEMA, False, q_clean, evidence_mode, sid, rsha, "", "", 0,
            tuple(checks), tuple(widths), tuple(surfaces), (), len(revision_history), _sha256(_canon(basis)),
        )

    # Check missing-value honesty: any Unavailable cell must render as "Unavailable", never 0
    unav_ok = True
    unav_detail = "all missing cells labeled Unavailable"
    for row in anchor.visible_rows:
        for fld, cell in row["values"].items():
            if cell["kind"] == "unavailable" and row["formatted"].get(fld) != "Unavailable":
                unav_ok = False
                unav_detail = f"{row['key']}.{fld} formatted as {row['formatted'].get(fld)!r}"
    checks.append(VerificationCheck("missing_value_honesty", unav_ok, "ok" if unav_ok else "missing_coerced", unav_detail))

    # Narrow/wide plain-text parity + ANSI freedom + label clipping
    nw_ok = True
    nw_detail = f"widths={list(widths)}"
    all_clipped.extend(anchor.clipped_labels)
    synthetic_prefix = f"studio://{anchor.recording_id}/"
    anchor_plain = anchor.plain_by_width[widths[0]]
    for w, txt in anchor.plain_by_width.items():
        if any(ch in txt for ch in _ANSI_CHARS):
            nw_ok, nw_detail = False, f"raw ANSI at width {w}"
        if studio_spec and txt != anchor_plain:
            nw_ok, nw_detail = False, f"studio plain text diverged at width {w}"
        for ref in anchor.evidence_targets:
            if studio_spec and ref.startswith(synthetic_prefix):
                continue
            if ref not in txt:
                nw_ok, nw_detail = False, f"missing ref {ref!r} at width {w}"
    checks.append(VerificationCheck("narrow_wide_parity", nw_ok, "ok" if nw_ok else "width_parity_mismatch", nw_detail))
    clip_ok = (not all_clipped) or (not require_unclipped)
    checks.append(VerificationCheck(
        "label_clipping", clip_ok, "ok" if clip_ok else "clipped_label",
        "none" if not all_clipped else ", ".join(all_clipped),
    ))

    # Cross-surface parity
    surf_ok = True
    surf_detail = f"surfaces={list(surfaces)}"
    anchor_keys = tuple(r["key"] for r in anchor.visible_rows)
    for surf in surfaces[1:]:
        sp = _evaluate_authored_preview(
            spec, recording, cursor=cursor, widths=widths, surface=surf,
            selected_key=None, studio_loader=studio_loader,
        )
        if tuple(r["key"] for r in sp.visible_rows) != anchor_keys or sp.evidence_targets != anchor.evidence_targets:
            surf_ok, surf_detail = False, f"mismatch on surface {surf}"
            break
    checks.append(VerificationCheck("cross_surface_parity", surf_ok, "ok" if surf_ok else "surface_parity_mismatch", surf_detail))

    # Blind-reader citation verification against both visible readback and authoritative producer rows
    if not blind_reader_claims:
        checks.append(VerificationCheck("blind_reader_citation", False, "missing_blind_reader_claims", "at least one claim required"))
    else:
        row_map = {str(r["key"]): r for r in anchor.visible_rows}
        c_code, c_detail, c_ok = "ok", f"verified {len(blind_reader_claims)} claim(s)", True
        narrow_text = anchor.plain_by_width[min(widths)]
        for claim in blind_reader_claims:
            row = row_map.get(claim.record_key)
            if row is None:
                c_ok, c_code, c_detail = False, "forged_reference", f"unverified {claim.record_key}/{claim.source_ref}"
                break
            allowed_refs = {row["source_ref"]}
            if studio_spec:
                for field in ("baseline_ref", "candidate_ref"):
                    if isinstance(row.get(field), str) and row[field]:
                        allowed_refs.add(row[field])
            is_synthetic_studio = studio_spec and claim.source_ref.startswith(synthetic_prefix)
            if claim.source_ref not in allowed_refs or (not is_synthetic_studio and claim.source_ref not in narrow_text):
                c_ok, c_code, c_detail = False, "forged_reference", f"unverified {claim.record_key}/{claim.source_ref}"
                break
            for fld, claimed_val in claim.field_values.items():
                actual = row["values"].get(fld)
                if actual is None:
                    c_ok, c_code, c_detail = False, "unknown_field", f"field {fld!r} not in visible row"
                    break
                if actual["kind"] == "unavailable":
                    if claimed_val is not None:
                        c_code = "missing_coerced_to_zero" if claimed_val in (0, 0.0) else "value_mismatch"
                        c_ok, c_detail = False, f"{claim.record_key}.{fld} is Unavailable, reader cited {claimed_val!r}"
                        break
                elif actual["kind"] == "measured":
                    if type(claimed_val) not in (int, float) or not math.isclose(float(claimed_val), float(actual["value"]), rel_tol=1e-9, abs_tol=1e-9):
                        c_ok, c_code, c_detail = False, "value_mismatch", f"{claim.record_key}.{fld}: cited {claimed_val!r} != {actual['value']!r}"
                        break
                elif claimed_val != actual["value"]:
                    c_ok, c_code, c_detail = False, "value_mismatch", f"{claim.record_key}.{fld}: cited {claimed_val!r} != {actual['value']!r}"
                    break
            if not c_ok:
                break
        checks.append(VerificationCheck("blind_reader_citation", c_ok, c_code, c_detail))

    all_ok = all(c.passed for c in checks)
    report_basis = {
        "schema": VERIFICATION_SCHEMA, "ok": all_ok, "question": q_clean, "evidence_mode": evidence_mode,
        "recipe_sha256": rsha, "recording_id": anchor.recording_id, "recording_source_sha256": anchor.recording_source_sha256,
        "cursor": anchor.cursor, "checks": [(c.name, c.passed, c.code, c.detail) for c in checks],
    }
    return AuthoredViewVerificationReport(
        schema=VERIFICATION_SCHEMA, ok=all_ok, question=q_clean, evidence_mode=evidence_mode,
        recipe_id=sid, recipe_sha256=rsha, recording_id=anchor.recording_id,
        recording_source_sha256=anchor.recording_source_sha256, cursor=anchor.cursor,
        checks=tuple(checks), widths_checked=tuple(widths), surfaces_checked=tuple(surfaces),
        clipped_labels=tuple(all_clipped), revision_count=len(revision_history),
        report_sha256=_sha256(_canon(report_basis)),
    )
