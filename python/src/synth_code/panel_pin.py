"""One-call snapshot pinning of a Glyph panel (SYN-6284 slice 3).

``pin`` binds, in one immutable hosted revision:

- the panel's journaled view spec (``panel.updated``: source, view, stale_after_ms) as of
  the run cursor,
- the panel's own Glyph view state entry at that cursor: the one layout mount drawing the
  panel (mount id == panel id; else the panel's source and view, only if exactly one mount matches) and the cursor channels they
  emit or consume, never the rest of the workspace layout,
- the trial receipt: a journaled ``experiment.trial`` fact at or before the cursor,
  named by its seq and the SHA-256 of its journaled payload,

and renders them as styled, self-contained HTML. The manifest is embedded in the HTML,
so the revision's SHA-256 covers it. Publication goes through ``artifacts.publish_content``,
so the journal record links the notebook's previous publication as its parent.
"""

from __future__ import annotations

import hashlib
import html
import json
from dataclasses import asdict, dataclass
from enum import StrEnum

from . import artifacts
from .history import events
from .rex_canvas import score_canvas, trial_scores
from .share_check import Consent, ShareKind
from .wire import PanelOp

PANEL_UPDATED = "panel.updated"
# Product kind and native journal kind of a trial document revision.
TRIAL_KINDS = frozenset({"experiment.trial", "experiment.trial.revised"})


class PinRefusalCode(StrEnum):
    CURSOR_NOT_IN_RUN = "pin_cursor_not_in_run"
    PANEL_NOT_MOUNTED = "pin_panel_not_mounted"
    RECEIPT_NOT_A_TRIAL = "pin_receipt_not_a_trial"
    RECEIPT_AFTER_CURSOR = "pin_receipt_after_cursor"
    RECEIPT_DIGEST_MISMATCH = "pin_receipt_digest_mismatch"
    VIEW_STATE_MISSING = "pin_view_state_missing"
    TARGET_AMBIGUOUS = "pin_target_ambiguous"


class PinRefused(ValueError):
    service = "synth_code_artifacts"

    def __init__(self, code: PinRefusalCode, stage: str, cause: str) -> None:
        self.code = code
        self.stage = stage
        self.cause = cause
        super().__init__(f"{code.value}: {stage}: {cause}")


@dataclass(frozen=True)
class TrialReceipt:
    """The caller's claim: the trial fact at ``seq`` whose journaled payload hashes to ``sha256``."""

    seq: int
    sha256: str


@dataclass(frozen=True)
class PanelSpec:
    panel_id: str
    source: str
    view: str
    stale_after_ms: int
    revised_at: int


@dataclass(frozen=True)
class PinManifest:
    run: str
    cursor: int
    panel: PanelSpec
    view_state_sha256: str
    trial_seq: int
    trial_sha256: str


def canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def receipt_digest(row: dict) -> str:
    return hashlib.sha256(canonical(row["payload"]).encode()).hexdigest()


def panel_view_state(view_state: dict, panel: PanelSpec) -> dict:
    """The panel's own entry of the Rust ``ProjectedView``: its mounts and their cursor channels."""
    layout = view_state.get("layout") if isinstance(view_state, dict) else None
    if not isinstance(layout, dict) or not isinstance(layout.get("mounts"), list):
        raise PinRefused(PinRefusalCode.VIEW_STATE_MISSING, "read_view_state", "no layout mounts")
    mounts = [mount for mount in layout["mounts"] if mount.get("id") == panel.panel_id]
    if not mounts:
        # Fallback by source and view, only when it names exactly one mount: a pin publishes one panel.
        mounts = [
            mount for mount in layout["mounts"]
            if mount.get("source_id") == panel.source and mount.get("view_id") == panel.view
        ]
        if len(mounts) > 1:
            candidates = ",".join(sorted(str(mount.get("id")) for mount in mounts))
            raise PinRefused(PinRefusalCode.TARGET_AMBIGUOUS, "select_mount", f"candidates={candidates}")
    if not mounts:
        raise PinRefused(PinRefusalCode.VIEW_STATE_MISSING, "select_mount", f"{panel.panel_id} is not mounted")
    channels = {
        binding["channel"] for mount in mounts for binding in (mount.get("emits"), mount.get("consumes")) if binding
    }
    cursors = layout.get("cursors") or {}
    return {
        "revision": view_state.get("revision"),
        "mounts": mounts,
        "cursors": {name: cursors[name] for name in sorted(channels) if name in cursors},
    }


def receipt_for(client, seq: int) -> TrialReceipt:
    """The trial receipt for the journaled trial fact at ``seq``, for callers of ``pin``."""
    row = next((row for row in events(client, until=seq) if row["seq"] == seq and row["run"] == client.run), None)
    if row is None or _kind(row) not in TRIAL_KINDS:
        raise PinRefused(PinRefusalCode.RECEIPT_NOT_A_TRIAL, "compute_receipt", f"event {seq}")
    return TrialReceipt(seq, receipt_digest(row))


def _kind(row: dict) -> str:
    if row["kind"] == "source.fact" and isinstance(row["payload"], dict):
        native = row["payload"].get("kind")
        if isinstance(native, str):
            return native
    return row["kind"]


def _rows_until(client, cursor: int) -> list[dict]:
    if type(cursor) is not int or cursor < 1:
        raise PinRefused(PinRefusalCode.CURSOR_NOT_IN_RUN, "select_cursor", repr(cursor))
    rows = [row for row in events(client, until=cursor) if row["run"] == client.run]
    if not rows or rows[-1]["seq"] != cursor:
        raise PinRefused(PinRefusalCode.CURSOR_NOT_IN_RUN, "select_cursor", f"no event {cursor} in {client.run}")
    return rows


def panel_at(rows: list[dict], panel_id: str) -> PanelSpec:
    spec: PanelSpec | None = None
    for row in rows:
        payload = row["payload"]
        if row["kind"] != PANEL_UPDATED or payload.get("panel_id") != panel_id:
            continue
        if PanelOp(payload["op"]) is PanelOp.RETIRED:
            spec = None
            continue
        view = payload["view_spec"]
        spec = PanelSpec(panel_id, payload["source"], view["view"], view["stale_after_ms"], row["seq"])
    if spec is None:
        raise PinRefused(PinRefusalCode.PANEL_NOT_MOUNTED, "select_panel", f"{panel_id} at this cursor")
    return spec


def trial_at(rows: list[dict], receipt: TrialReceipt, cursor: int) -> dict:
    if receipt.seq > cursor:
        raise PinRefused(
            PinRefusalCode.RECEIPT_AFTER_CURSOR, "bind_receipt", f"trial {receipt.seq} after cursor {cursor}"
        )
    row = next((row for row in rows if row["seq"] == receipt.seq), None)
    if row is None or _kind(row) not in TRIAL_KINDS:
        raise PinRefused(PinRefusalCode.RECEIPT_NOT_A_TRIAL, "bind_receipt", f"event {receipt.seq}")
    if receipt_digest(row) != receipt.sha256:
        raise PinRefused(PinRefusalCode.RECEIPT_DIGEST_MISMATCH, "bind_receipt", f"event {receipt.seq}")
    return row


_STYLE = """
body{margin:0;background:#0f1115;color:#e6e6e6;font:14px/1.5 ui-monospace,SFMono-Regular,Menlo,monospace}
main{max-width:960px;margin:32px auto;padding:0 24px}
h1{font-size:18px;margin:0 0 4px}
.meta{color:#9aa4b2;margin:0 0 20px}
section{border:1px solid #2a2f3a;border-radius:6px;padding:12px 16px;margin:0 0 16px;background:#151922}
h2{font-size:13px;text-transform:uppercase;letter-spacing:.06em;color:#9aa4b2;margin:0 0 8px}
pre{margin:0;white-space:pre-wrap;word-break:break-word}
"""


def render(manifest: PinManifest, view_state: object, trial: dict) -> str:
    def block(title: str, value: object) -> str:
        body = html.escape(json.dumps(value, sort_keys=True, indent=2))
        return f"<section><h2>{html.escape(title)}</h2><pre>{body}</pre></section>"

    panel = manifest.panel
    # Raw JSON (script data is not entity-decoded); "</" is escaped so it cannot close the tag.
    embedded = canonical(asdict(manifest)).replace("</", "<\\/")
    # Views that outgrow terminal cells get the Rex trial-score canvas (SYN-6297). The nonce is
    # derived from the manifest so the pinned bytes, and their revision sha256, are deterministic.
    body = trial["payload"].get("body") if isinstance(trial["payload"], dict) else None
    scores = trial_scores(body)
    nonce = hashlib.sha256(embedded.encode()).hexdigest()[:32]
    canvas = f"<section><h2>Trial scores</h2>{score_canvas(scores, nonce)}</section>" if scores else ""
    return (
        "<!DOCTYPE html><html><head><meta charset=\"utf-8\">"
        f"<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; "
        f"style-src 'unsafe-inline'; script-src 'nonce-{nonce}'\">"
        f"<title>{html.escape(panel.panel_id)} · {html.escape(manifest.run)} · {manifest.cursor}</title>"
        f"<style>{_STYLE}</style>"
        f"<script type=\"application/json\" id=\"synth-pin\">{embedded}</script>"
        "</head><body><main>"
        f"<h1>{html.escape(panel.panel_id)} · {html.escape(panel.view)}</h1>"
        f"<p class=\"meta\">run {html.escape(manifest.run)} · cursor {manifest.cursor} · "
        f"trial {manifest.trial_seq} · view state {manifest.view_state_sha256[:12]}</p>"
        + canvas
        + block("Panel", asdict(panel))
        + block("Glyph view state", view_state)
        + block("Trial receipt", trial["payload"])
        + "</main></body></html>"
    )


def snapshot(client, panel_id: str, cursor: int, receipt: TrialReceipt) -> tuple[PinManifest, str]:
    rows = _rows_until(client, cursor)
    panel = panel_at(rows, panel_id)
    trial = trial_at(rows, receipt, cursor)
    _, state = client.history_page(at=cursor)
    view_state = panel_view_state(state.get("view_state"), panel)
    manifest = PinManifest(
        run=client.run,
        cursor=cursor,
        panel=panel,
        view_state_sha256=hashlib.sha256(canonical(view_state).encode()).hexdigest(),
        trial_seq=receipt.seq,
        trial_sha256=receipt.sha256,
    )
    return manifest, render(manifest, view_state, trial)


def pin(client, notebook: str, panel_id: str, consent: Consent, *, cursor: int, receipt: TrialReceipt) -> dict:
    """Pin one panel at ``cursor`` with its trial receipt as an immutable, parent-linked revision."""
    manifest, content = snapshot(client, panel_id, cursor, receipt)
    published = artifacts.publish_content(client, notebook, cursor, content, f"Pinned panel {panel_id}", consent,
                                          shared_as=ShareKind.PIN)
    return published | {"pin": asdict(manifest)}


def pin_panel(client, notebook: str, panel_id: str, cursor: int, trial_seq: int, trial_sha256: str | None = None, *,
              consent: Consent) -> dict:
    """The user entry point (CLI ``pin``, ``/pin``): a given digest is checked, an omitted one computed."""
    receipt = receipt_for(client, trial_seq) if trial_sha256 is None else TrialReceipt(trial_seq, trial_sha256)
    return pin(client, notebook, panel_id, consent, cursor=cursor, receipt=receipt)
