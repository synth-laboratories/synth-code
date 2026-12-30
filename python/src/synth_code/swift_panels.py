"""Project owner-visible measurements and committed Core data into the Mac app's sandboxed local panels."""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import time
from dataclasses import dataclass
from html import escape
from typing import Final

from . import block_standing, pill_projection
from .block_store import CORE_PANEL, BlockStore, SurfaceId, block_id, first_payload, is_core_panel, is_current
from .limits import LIMITS
from .paused_measurement import PausedMeasurements, SnapshotReader, inline
from .rex_layers import Bounds
from .source_measurement import SourceMeasurement
from .source_standing import Shown, Standing
from .surface_graph import (
    ActorKind,
    SurfaceGraphStore,
    SurfaceIntent,
    SurfaceKind,
    SurfaceRecord,
    SurfaceRole,
    SurfaceVisibility,
    TrustState,
)

_CHANGED: Final = "agent.ui.changed"

_STYLE = """
html,body{padding:0;margin:0;background:#fff;color:#323836;color-scheme:light}
:root{--muted:#616b76;--line:#e6ebef;--accent:#43877d}
body{font:14px -apple-system,system-ui;padding:16px 20px;overflow-wrap:anywhere}
p{font-size:13px;color:var(--muted);margin:0 0 12px}p:empty{display:none}
dl{margin:0}div{display:grid;grid-template-columns:minmax(0,1fr) auto;
align-items:baseline;gap:8px 16px;padding:10px 0}
dd{margin:0;font-weight:600;font-variant-numeric:tabular-nums;text-align:right}
.table div+div{border-top:1px solid var(--line)}.table div{grid-template-columns:2fr 3fr}
.metrics{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(130px,100%),1fr));gap:14px}
.metrics div{display:block;border-top:2px solid var(--line)}
.metrics dt{font-size:13px;color:var(--muted)}.metrics dd{font-size:23px;text-align:left;margin-top:6px}
i,b{display:block;height:7px;border-radius:6px}i{background:var(--line);grid-column:1/-1}b{background:var(--accent)}
"""


# Points in the Mac panel (BlockPanel.swift): the bars, filter and heading above the first row with the
# edge below the last one, then the height of one row, or of one line of three numbers.
_PANEL_FRAME = 144
_LINE_HEIGHT = {"bars": 50, "table": 36, "metrics": 76}
_NUMBERS_IN_A_LINE = 3
# The runtime does not know the display, so a panel is measured against a small one.
_SMALL_DISPLAY = 870
_SLOT_STEP = .44
_LOWEST, _HIGHEST = .24, .42


def _panel_height(style: str, rows: int) -> float:
    """The part of the display that shows every row, up to the panel below. More rows scroll."""
    lines = math.ceil(rows / _NUMBERS_IN_A_LINE) if style == "metrics" else rows
    return min(_HIGHEST, max(_LOWEST, (_PANEL_FRAME + lines * _LINE_HEIGHT[style]) / _SMALL_DISPLAY))


def read_panels(db: sqlite3.Connection, run: str) -> dict:
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'").fetchone():
        return {}
    row = db.execute(
        "SELECT json_extract(payload,'$.state.presentation.swift_panels') "
        "FROM events WHERE run=? AND kind='agent.ui.changed' ORDER BY seq DESC LIMIT 1",
        (run,),
    ).fetchone()
    if not row or row[0] is None:
        return {}
    panels = json.loads(row[0])
    if not isinstance(panels, dict) or len(panels) > 4 or any(
        not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,48}", key) for key in panels
    ):
        raise ValueError("invalid_swift_panels")
    return panels


@dataclass(frozen=True, slots=True)
class RowsAt:
    """Where `read_journal` finds the rows a panel draws now."""

    seq: int
    name: str

    def to_json(self) -> dict[str, object]:
        return {"tool": "read_journal", "kinds": [_CHANGED], "since": self.seq - 1,
                "at": f"state.presentation.swift_panels.{self.name}.rows"}


def rows_at(db: sqlite3.Connection, run: str, record: SurfaceRecord) -> RowsAt | None:
    """The event `read_panels` draws RECORD from, or None for a panel whose rows are not in the journal."""
    name = block_id(SurfaceId(record.surface_id))
    if not is_core_panel(record) or record.payload["managed_by"] != CORE_PANEL or name not in read_panels(db, run):
        return None
    (seq,) = db.execute("SELECT max(seq) FROM events WHERE run=? AND kind=?", (run, _CHANGED)).fetchone()
    return RowsAt(seq, name)


def read_owner_measurement_mounts(db: sqlite3.Connection, run: str) -> list[dict]:
    """Read measurement mounts from the same run-owned layout Rex uses."""
    tables = db.execute(
        "SELECT count(*) FROM sqlite_master WHERE type='table' "
        "AND name IN ('run_view_state', 'surface_sources')"
    ).fetchone()[0]
    if tables != 2:
        return []
    return [
        json.loads(raw)
        for (raw,) in db.execute(
            """
            SELECT mount.value
            FROM run_view_state AS layout
            JOIN json_each(layout.layout,'$.mounts') AS mount
            JOIN surface_sources AS source ON source.run=layout.run
                AND source.source=json_extract(mount.value,'$.source_id')
            WHERE layout.run=? AND json_extract(mount.value,'$.mounted_by') IS NULL
                AND json_type(source.registration,'$.facts.state.properties.measurement')='object'
            """,
            (run,),
        )
    ]


def sync_owner_measurement_mounts(store: SurfaceGraphStore, run: str, mounts: list[dict]) -> None:
    records = {record.surface_id: record for record in store.list_surfaces(include_retired=True)}
    owned = {
        key: record
        for key, record in records.items()
        if record.payload.get("managed_by") == "owner_measurement"
        and record.payload.get("daemon_run_id") == run
    }
    represented = {
        (record.payload.get("source"), record.payload.get("view"))
        for record in records.values()
        if record.is_live and record.payload.get("managed_by") == "daemon_sqlite"
        and record.payload.get("daemon_run_id") == run
    }
    desired = {}
    for mount in mounts:
        key, source, view = mount["id"], mount["source_id"], mount["view_id"]
        if (key in records and key not in owned) or (source, view) in represented:
            continue
        desired[key] = {
            "managed_by": "owner_measurement",
            "daemon_run_id": run,
            "source": source,
            "view": view,
            "comparison": mount.get("comparison"),
        }
        represented.add((source, view))
    for key, record in owned.items():
        if key not in desired and record.is_live:
            store.retire_surface(key, reason="owner_measurement_unmounted")
    for key, payload in desired.items():
        old = owned.get(key)
        if old and old.is_live:
            if old.to_dict()["payload"] != payload:
                store.update_surface(key, expected=old, payload=payload, actor_kind=ActorKind.SYSTEM)
        elif old is None or "retired:owner_measurement_unmounted" in old.diagnostics:
            store.register_surface(
                surface_id=key,
                title="Measurements",
                kind=SurfaceKind.GLYPH,
                owner_role="owner",
                active_host="mac_pill",
                actor_kind=ActorKind.SYSTEM,
                trust_state=TrustState.COMPILED_ONLY,
                payload=payload,
                replace_retired=old is not None,
                intent=SurfaceIntent(
                    visibility=SurfaceVisibility.VISIBLE,
                    role=SurfaceRole.POPUP,
                    anchor="beside_pill",
                ),
            )


def _text(value: str, limit: int, *, optional: bool = False) -> str:
    if (not isinstance(value, str) or len(value.encode()) > limit
            or not (optional and value == "" or value.strip())
            or re.search(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]", value)):
        raise ValueError("invalid_panel_text")
    return escape(value)


def render_panel(panel: dict) -> str:
    """All markup is client-owned. Only validated numbers enter a CSS declaration."""
    title = _text(panel["title"], 96)
    subtitle = _text(panel["subtitle"], 160, optional=True)
    unit = _text(panel["unit"], 16, optional=True)
    style, rows = panel["style"], panel["rows"]
    if style not in ("bars", "metrics", "table") or not isinstance(rows, list) or not 1 <= len(rows) <= LIMITS.swift_panel_rows:
        raise ValueError("invalid_panel_layout")
    values = []
    for row in rows:
        value = row["value"]
        if type(value) in (float, int) and abs(value) <= 1e15 and math.isfinite(value):
            if style == "bars" and (value < 0 or unit == "%" and value > 100):
                raise ValueError("invalid_panel_bar")
            values.append(value)
        elif style != "bars":
            values.append(_text(value, 160))
        else:
            raise ValueError("invalid_panel_value")
    scale = (100 if unit == "%" else max(values) or 1) if style == "bars" else None
    suffix = unit if unit in ("", "%", "°") else "&nbsp;" + unit
    body = []
    for row, value in zip(rows, values, strict=True):
        label = _text(row["label"], 80)
        number = str(int(value)) if isinstance(value, float) and value.is_integer() else str(value)
        bar = f'<i><b style="width:{value / scale * 100:.4f}%"></b></i>' if scale else ""
        body.append(f"<div><dt>{label}</dt><dd>{number}{suffix}</dd>{bar}</div>")
    return (
        f'<style>{_STYLE}</style><p>{subtitle}</p><dl class="{style}" aria-label="{title}">'
        + "".join(body) + "</dl>"
    )


def sync_panels(blocks: BlockStore, panels: dict) -> None:
    store = blocks.graph
    desired = {f"swift-{key}": (panel, render_panel(panel)) for key, panel in panels.items()}
    records = {r.surface_id: r for r in store.list_surfaces(include_retired=True)}
    owned = {sid: r for sid, r in records.items() if is_core_panel(r) and r.payload["managed_by"] == CORE_PANEL}
    for sid, record in owned.items():
        if sid not in desired and record.is_live:
            store.retire_surface(sid, reason="core_swift_removed")
    taken = {r.payload.get("slot") for sid, r in owned.items() if r.is_live and sid in desired}
    for sid, (panel, markup) in desired.items():
        old = owned.get(sid)
        if old is None and sid in records:
            continue
        if old and not old.is_live and "retired:core_swift_removed" not in old.diagnostics:
            continue
        native = {k: v for k, v in panel.items() if k != "title"}
        # The drawing shows label and value only, so a change in a named column has to count by itself.
        seen = markup if "columns" not in panel else json.dumps([markup, native], sort_keys=True)
        digest = hashlib.sha256(seen.encode()).hexdigest()
        if old and old.is_live and old.payload.get("digest") == digest and is_current(old):
            continue
        slot = old.payload["slot"] if old and old.is_live else next(i for i in range(4) if i not in taken)
        taken.add(slot)
        payload = {
            "managed_by": CORE_PANEL, "inline_html": markup, "digest": digest, "slot": slot,
            "native_panel": native,
        }
        if old and old.is_live:
            blocks.replace_panel(SurfaceId(sid), title=panel["title"], summary=panel["subtitle"], payload=payload)
        else:
            blocks.opened(store.register_surface(
                surface_id=sid, title=panel["title"], summary=panel["subtitle"], kind=SurfaceKind.LOCAL_APP,
                owner_role="core", active_host="mac_pill", replace_retired=old is not None,
                payload=first_payload(SurfaceId(sid), panel["title"], payload),
                actor_kind=ActorKind.AGENT, trust_state=TrustState.COMPILED_ONLY,
                intent=SurfaceIntent(
                    visibility=SurfaceVisibility.VISIBLE, role=SurfaceRole.POPUP, anchor="floating",
                    bounds=Bounds(
                        .17 + .35 * (slot % 2), .09 + _SLOT_STEP * (slot // 2), .31,
                        _panel_height(panel["style"], len(panel["rows"])),
                    ),
                ),
            ))


# The colours of the app's own panels (WorkspaceType and StateTone in macos/SideAngel, studio.css).
_MEASUREMENT_STYLE = """
:root{color-scheme:light dark;--surface:#fffefc;--text:#202422;--muted:#626c69;--warn:#925611;--line:#e2e6e3}
@media(prefers-color-scheme:dark){
:root{--surface:#191c20;--text:#f1f4f6;--muted:#b2bec6;--warn:#f0ba78;--line:#373f45}}
html,body{margin:0;padding:0;background:var(--surface);color:var(--text)}
body{padding:20px;font:14px -apple-system,system-ui;overflow-wrap:anywhere}
header,footer{color:var(--muted);font-size:12px;line-height:1.5}
header{display:flex;justify-content:space-between;gap:10px;flex-wrap:wrap}
strong{font-weight:500;color:var(--warn)}
dl{margin:16px 0;font-variant-numeric:tabular-nums}
div{display:flex;justify-content:space-between;align-items:baseline;gap:14px;
padding:11px 0;border-bottom:1px solid var(--line)}
dt{color:var(--muted)}dd{margin:0;font-weight:500;text-align:right}
div:first-child{display:block;padding:8px 0 18px}
div:first-child dd{font-size:27px;font-weight:500;text-align:left;margin-top:5px}
pre{white-space:pre-wrap;font:13px/1.6 ui-monospace,monospace}
summary{cursor:pointer;white-space:pre-wrap;padding:4px 0;font:13px/1.6 ui-monospace,monospace}
details{border-bottom:1px solid var(--line)}details pre{margin:4px 0 14px 14px;color:var(--muted)}
"""


def _measurements(board, comparison):
    """Render one list of named measurements, preserving zero and input order."""
    from collections import Counter

    rows = board.get("metrics") or []
    if not rows:
        rows = [{"name": key.title(), "value": board[key]}
                for key in ("planned", "ended", "judged", "running", "queued") if key in board]
    names = Counter(row["name"] for row in rows)
    if not names or any(n != 1 for n in names.values()):
        raise ValueError("ambiguous_measurements")
    order = comparison.get("order_by")
    if order:
        rows = sorted(rows, key=lambda row: row[order["field"]], reverse=order["direction"] == "descending")
    parts = ["<dl>"]
    for row in rows[:LIMITS.swift_panel_rows]:
        label = _text(row["name"], 256)
        value = row["value"]
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError("invalid_measurement")
        parts.append(f"<div><dt>{label}</dt><dd>{value:,.6g}</dd></div>")
    parts.append("</dl>")
    if len(rows) > LIMITS.swift_panel_rows:
        parts.append(f"<footer>{len(rows) - LIMITS.swift_panel_rows} more</footer>")
    return "".join(parts)


def _glyph_document(client, window, payload, paused_measurements=None):
    """Use the same scoped snapshot and declared fields as the terminal."""
    from types import SimpleNamespace

    from . import pack_view_document
    from .views.comparison import comparison_lines

    source, view = payload["source"], payload["view"]
    if payload["daemon_run_id"] != client.run:
        raise ValueError("panel_run_changed")
    # Manager can resolve a local panel reference with only a journal reader.
    # Missing live transport must not block ownership and evidence validation.
    if not callable(getattr(client, "send", None)):
        raise ValueError("panel_source_unavailable")  # noqa: TRY004 - the panel maps a ValueError's code to its refusal
    snapshot = client.send("source.snapshot", source=source, view_id=view)
    mount = next((m for m in snapshot["view"]["mounts"] if m["id"] == window["surface_id"]), None)
    if (not mount or mount["source_id"] != source or mount["view_id"] != view
            or mount.get("comparison") != payload.get("comparison")):
        raise ValueError("panel_mount_changed")
    live = snapshot.get("live") or {}
    # A runtime older than 0.0.7 sends only the feed's health.
    shown = Shown.decode(snapshot) or Shown(Standing.LIVE if live.get("health") == "connected" else Standing.STALE)
    if shown.standing is Standing.UNAVAILABLE:
        return f"<header>{_text(source, 256)}<strong>Unavailable</strong></header>", True
    head = snapshot["facts"]["state"]
    board = head["fact"]["payload"]
    if "measurement" in board:
        if paused_measurements is not None:
            paused = paused_measurements().get(window["surface_id"], source, view)
            if paused is not None:
                return _paused_document(source, payload, paused), False
        measurement = SourceMeasurement.from_fact(board["measurement"])
        fresh = measurement.is_fresh(
            connected=(
                shown.standing is Standing.LIVE
                and not window["header"].get("stale")
                and payload.get("stalled_at_seq") is None
            ),
            now_ms=time.time_ns() // 1_000_000,
        )
        payload["source_measurement"] = {
            "project": measurement.project,
            "value": measurement.value,
            "source_cursor": measurement.source_cursor,
            "source_time_ms": measurement.source_time_ms,
            "valid_until_ms": measurement.valid_until_ms,
            "freshness": "fresh" if fresh else "stale",
            "journal_seq": int(head["seq"]),
        }
        rows = "".join(
            f"<div><dt>{escape(label)}</dt><dd>{escape(str(value))}</dd></div>"
            for label, value in measurement.rows(fresh=fresh)
        )
        return (
            f"<header>{_text(source, 256)}</header><dl>{rows}</dl><footer>Journal #{int(head['seq'])}</footer>",
            not fresh,
        )
    frame = live.get("streams", {}).get("status", {}).get("payload")
    if isinstance(frame, dict):
        board = board | frame
    stalled = bool(window["header"].get("stale")) or payload.get("stalled_at_seq") is not None
    stale = shown.standing is not Standing.FINISHED and (stalled or shown.standing is not Standing.LIVE)
    if stale:
        recorded = shown.recorded()
        badge = f"<strong>Last reported · Stale{'' if recorded is None else f' · {recorded}'}</strong>"
    else:
        badge = "<span>Finished</span>" if shown.standing is Standing.FINISHED else "<span>Connected</span>"
    comparison = mount.get("comparison") or {}
    title = _text(source, 256)
    if not comparison and pack_view_document.draws_itself(snapshot.get("registration") or {}):
        body = pack_view_document.body(snapshot, source, view, window["surface_id"])
    elif not comparison or (comparison["rows"] == ["metrics"] and comparison["episode"] == "name"
                          and comparison["fields"] == ["value"] and not comparison.get("paired")):
        body = _measurements(board, comparison)
    else:
        context = SimpleNamespace(columns=LIMITS.swift_panel_columns, rows=LIMITS.swift_panel_rows, selected_key=None)
        lines = list(comparison_lines(board, comparison, context))
        body = "<pre>" + "\n".join(escape(line.text) for line in lines[:context.rows]) + "</pre>"
        if len(lines) > context.rows:
            body += f"<footer>{len(lines) - context.rows} more lines</footer>"
    return f"<header>{title}{badge}</header>{body}<footer>Journal #{int(head['seq'])}</footer>", stale


def _paused_document(source, payload, paused):
    payload["source_stream_phase"] = "paused"
    measurement = paused.measurement
    if measurement is not None:
        payload["source_measurement"] = {
            "project": measurement.project,
            "value": measurement.value,
            "source_cursor": measurement.source_cursor,
            "source_time_ms": measurement.source_time_ms,
            "valid_until_ms": measurement.valid_until_ms,
            "freshness": "paused",
            "journal_seq": paused.journal_seq,
        }
    rows = "".join(f"<div><dt>{escape(label)}</dt><dd>{escape(str(value))}</dd></div>"
                   for label, value in paused.rows())
    cursor = f"<footer>Journal #{paused.journal_seq}</footer>" if paused.journal_seq else ""
    return f"<header>{_text(source, 256)}<strong>Paused</strong></header><dl>{rows}</dl>{cursor}"


def measurement_title(project: str) -> str:
    return f"Measurements · {project}"


def _closed_measurement_project(client, surface_id: str, payload: dict) -> str | None:
    """Read only the project of a closed owner-measurement panel from its source fact."""
    if payload.get("daemon_run_id") != client.run or not callable(getattr(client, "send", None)):
        return None
    snapshot = client.send("source.snapshot", source=payload["source"], view_id=payload["view"])
    if not any(mount["id"] == surface_id for mount in snapshot["view"]["mounts"]):
        return None
    board = snapshot["facts"]["state"]["fact"]["payload"]
    if "measurement" not in board:
        return None
    return SourceMeasurement.from_fact(board["measurement"]).project


def _title_closed_measurements(client, projection, store: SurfaceGraphStore) -> None:
    open_ids = {window.get("surface_id") for window in projection.get("windows", ())}
    chips = {chip["surface_id"]: chip for chip in projection.get("chips", ()) if chip["surface_id"] not in open_ids}
    if not chips:
        return
    for record in store.list_surfaces():
        chip = chips.get(record.surface_id)
        payload = record.to_dict()["payload"]
        if chip is None or payload.get("managed_by") != "owner_measurement":
            continue
        try:
            project = _closed_measurement_project(client, record.surface_id, payload)
        except (OSError, EOFError, ValueError, KeyError, TypeError):
            project = None
        if project is not None:
            chip["title"] = measurement_title(project)


_JOB_SOURCE = re.compile(r"job-[0-9a-f]{32}")


def job_panel_title(board: dict) -> str | None:
    """Title a jobs-source panel by its workflow node, as the terminal job tray does."""
    from .job_tray import job_title

    identity, operation = board.get("job"), board.get("operation")
    if not isinstance(identity, str) or not isinstance(operation, str):
        return None
    node_id, attempt = board.get("node_id"), board.get("attempt")
    return job_title(operation, identity, node_id if isinstance(node_id, str) else None,
                     attempt if type(attempt) is int else None)


def _title_job_panels(client, projection, store: SurfaceGraphStore) -> None:
    """Name every job panel, open or closed, once here; the app shows the title as sent."""
    if not callable(getattr(client, "send", None)):
        return
    chips = {chip["surface_id"]: chip for chip in projection.get("chips", ())}
    windows = {window.get("surface_id"): window for window in projection.get("windows", ())}
    for record in store.list_surfaces():
        chip = chips.get(record.surface_id)
        payload = record.to_dict()["payload"]
        source = payload.get("source") if isinstance(payload, dict) else None
        if (chip is None or payload.get("managed_by") != "daemon_sqlite"
                or payload.get("daemon_run_id") != client.run
                or not isinstance(source, str) or not _JOB_SOURCE.fullmatch(source)):
            continue
        try:
            snapshot = client.send("source.snapshot", source=source, view_id=payload["view"])
            title = job_panel_title(snapshot["facts"]["state"]["fact"]["payload"])
        except (OSError, EOFError, ValueError, KeyError, TypeError):
            title = None
        if title is None:
            continue
        chip["title"] = title
        window = windows.get(record.surface_id)
        if window is not None and isinstance(window.get("header"), dict):
            window["header"]["title"] = title


def render_sources(
    client, projection, store: SurfaceGraphStore | None = None, *, scripts: bool = False,
) -> dict[str, block_standing.BlockState]:
    """Decorate only the disposable Mac projection. Never persist source values in the graph.

    With ``store``, closed owner-measurement panels get the same project title
    as open ones, so the Panels list can tell projects apart, and job panels
    are named by their workflow node instead of the job hash. The answer is
    the state of each block that is open or kept as a pill.
    """
    # Manager resolves panels with only a journal reader, which cannot ask the runtime.
    states = block_standing.decorate(client if callable(getattr(client, "send", None)) else None, projection,
                                     closed=None if store is None else pill_projection.closed_blocks(store, scripts=scripts))
    if store is not None:
        _title_closed_measurements(client, projection, store)
        _title_job_panels(client, projection, store)
    chips = {chip["surface_id"]: chip for chip in projection.get("chips", ())}
    paused = None

    def paused_measurements():
        nonlocal paused
        if paused is None:
            paused = PausedMeasurements(client, SnapshotReader(client), inline)
        return paused

    for window in projection.get("windows", ()):
        content = window.get("content") or {}
        payload = content.get("payload") or {}
        if (content.get("kind") != "glyph" or payload.get("managed_by") not in ("daemon_sqlite", "owner_measurement")
                or content.get("local_url") or content.get("shm_path") or payload.get("shm_path")
                or payload.get("inline_html") or payload.get("html")):
            continue
        try:
            body, stale = _glyph_document(client, window, payload, paused_measurements)
        except (OSError, EOFError, ValueError, KeyError, TypeError, OverflowError):
            body, stale = "<header>Measurements unavailable</header>", True
        payload["inline_html"] = f"<!--synth-measurements--><style>{_MEASUREMENT_STYLE}</style>{body}"
        measurement = payload.get("source_measurement")
        if measurement is not None and payload.get("managed_by") == "owner_measurement":
            title = measurement_title(measurement["project"])
            window["header"]["title"] = title
            chip = chips.get(window["surface_id"])
            if chip is not None:
                chip["title"] = title
        if payload.get("source_stream_phase") == "paused":
            window["header"]["freshness"] = "paused"
        elif stale:
            window["header"]["stale"] = True
            window["header"]["freshness"] = "stale"
    return states
