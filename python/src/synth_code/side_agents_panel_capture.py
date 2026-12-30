"""Panel snapshot and screenshot MCP response builders for side-agent servers."""

from __future__ import annotations

import base64
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from mcp.types import CallToolResult, ImageContent, TextContent

from .limits import LIMITS
from .outside_panel_server import PanelServer
from .panel_mux_runner import PanelMuxError, SupervisedPanelManager
from .panel_screenshot import (
    DEFAULT_MAX_SCREENSHOT_BYTES,
    capture_multiplexer_overview_screenshot,
    capture_panel_screenshot,
    validate_png_bytes,
)


def build_panel_snapshot_result(
    *,
    run_id: str,
    binding_id: str,
    manager: SupervisedPanelManager,
    panel_server: PanelServer,
    panel_id: str,
    include_png: bool,
    include_image: bool,
    require_active: Callable[[], object],
) -> CallToolResult:
    """Capture a redacted panel state snapshot, PNG artifact, and optional MCP image."""
    try:
        snap = manager.snapshot(panel_id, include_png=include_png)
    except PanelMuxError as error:
        raise ValueError(f"{error.code}: {error}") from error
    require_active()
    payload: dict[str, Any] = {
        "run": run_id,
        "binding_id": binding_id,
        **snap,
        "panel": panel_server.published(snap["panel"]),
    }
    content: list[TextContent | ImageContent] = [
        TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))
    ]
    if include_image:
        raw_path = payload.get("screenshot_path") or payload.get("snapshot_png_path")
        if isinstance(raw_path, str) and raw_path:
            png_file = Path(raw_path)
            if png_file.is_file():
                png_bytes = png_file.read_bytes()
                validate_png_bytes(png_bytes, max_bytes=DEFAULT_MAX_SCREENSHOT_BYTES)
                content.append(
                    ImageContent(
                        type="image",
                        mimeType="image/png",
                        data=base64.b64encode(png_bytes).decode("ascii"),
                    )
                )
    return CallToolResult(content=content, structuredContent=payload, isError=False)


def build_panel_screenshot_result(
    *,
    run_id: str,
    binding_id: str,
    manager: SupervisedPanelManager,
    panel_id: str | None,
    overview: bool,
    include_image: bool,
    include_retired: bool,
    max_bytes: int,
    require_active: Callable[[], object],
) -> CallToolResult:
    """Capture a visual PNG screenshot and structured status for one panel or all panels."""
    try:
        use_overview = bool(overview) or panel_id is None or not str(panel_id).strip()
        if use_overview:
            panels = manager.list_panels(include_retired=include_retired)
            shot = capture_multiplexer_overview_screenshot(
                manager.state_dir,
                panels,
                max_bytes=max_bytes,
            )
            any_stale = any(bool(p.get("stale")) for p in panels)
            stale_reason = next(
                (
                    p.get("invalidation_reason")
                    for p in panels
                    if p.get("stale") and p.get("invalidation_reason")
                ),
                "target_changed" if any_stale else None,
            )
            status_payload: dict[str, Any] = {
                "run": run_id,
                "binding_id": binding_id,
                "overview": True,
                "panel_id": None,
                "kind": "overview",
                "visibility": "overview",
                "status": "overview",
                "trust_state": None,
                "stale": any_stale,
                "invalidated_reason": stale_reason,
                "invalidation_reason": stale_reason,
                "panel_count": len(panels),
                "panels": [
                    {
                        "panel_id": p["panel_id"],
                        "title": p["title"],
                        "kind": p["kind"],
                        "visibility": p["visibility"],
                        "status": p["status"],
                        "trust_state": p["trust_state"],
                        "stale": bool(p["stale"]),
                        "invalidated_reason": p.get("invalidation_reason"),
                    }
                    for p in panels
                ],
                "screenshot_path": shot.path,
                "screenshot_sha256": shot.sha256,
                "width": shot.width,
                "height": shot.height,
                "byte_size": shot.byte_size,
                "source_mode": shot.source_mode,
                "derived_local_descriptor": shot.descriptor,
            }
        else:
            clean_id = str(panel_id).strip()
            panel = manager.poll_panel(clean_id)
            child_state: dict[str, Any] | None = None
            if panel["kind"] == "rune_app" and panel["status"] == "active":
                channel = manager.panel_channel(panel["panel_id"])
                if channel is not None:
                    if channel.last_frame_seq == 0:
                        channel.wait_for_frame(min_seq=1, timeout=LIMITS.panel_read_seconds)
                    with channel._lock:
                        child_state = dict(channel.child_state)
            shot = capture_panel_screenshot(
                manager.state_dir,
                panel,
                child_state=child_state,
                composite_header=True,
                max_bytes=max_bytes,
            )
            status_payload = {
                "run": run_id,
                "binding_id": binding_id,
                "overview": False,
                "panel_id": panel["panel_id"],
                "title": panel["title"],
                "kind": panel["kind"],
                "owner_role": panel["owner_role"],
                "visibility": panel["visibility"],
                "status": panel["status"],
                "trust_state": panel["trust_state"],
                "stale": bool(panel["stale"]),
                "invalidated_reason": panel.get("invalidation_reason"),
                "invalidation_reason": panel.get("invalidation_reason"),
                "invalidated_targets": list(panel.get("invalidated_targets") or []),
                "exit_code": panel.get("exit_code"),
                "screenshot_path": shot.path,
                "screenshot_sha256": shot.sha256,
                "width": shot.width,
                "height": shot.height,
                "byte_size": shot.byte_size,
                "source_mode": shot.source_mode,
                "derived_local_descriptor": shot.descriptor,
            }
    except PanelMuxError as error:
        raise ValueError(f"{error.code}: {error}") from error
    require_active()
    content: list[TextContent | ImageContent] = [
        TextContent(type="text", text=json.dumps(status_payload, ensure_ascii=False))
    ]
    if include_image:
        content.append(
            ImageContent(
                type="image",
                mimeType="image/png",
                data=shot.base64_png,
            )
        )
    return CallToolResult(content=content, structuredContent=status_payload, isError=False)
