"""Slash command routing for `/plugins`, `/experimental`, and `/keys` (SUB-595)."""

from __future__ import annotations

import shlex
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from synth_code_plugins._sdk.backend_process import BackendRefused

from ..labels import code_label
from ..plugin_config import ConfigLayer
from . import plain_words
from .models import BlastRadiusPreview, PluginMutationAction, PluginSourceFilter, PluginsUiError

if TYPE_CHECKING:
    from .controller import PluginsUIController
    from .tui_view import PluginsTuiPanel

__all__ = (
    "SlashCommandResponse",
    "handle_plugins_slash",
)


@dataclass(frozen=True, slots=True)
class SlashCommandResponse:
    """Result of executing `/plugins`, `/experimental`, or `/keys`."""

    command: str
    rendered: str
    panel: PluginsTuiPanel | None = None
    mode: Any = "list"
    plugin_id: str | None = None
    preview: BlastRadiusPreview | None = None
    payload: Mapping[str, Any] | None = None
    error_code: str | None = None

    @property
    def open_panel(self) -> bool:
        return self.panel is not None


def _fit(text: str, width: int) -> str:
    clean = text.replace("\n", " ").replace("\r", " ")
    if len(clean) <= width:
        return clean
    return clean[: width - 1] + "…" if width > 1 else clean[:width]


def _parse_source_filter(raw: str) -> PluginSourceFilter:
    try:
        return PluginSourceFilter(raw.lower())
    except ValueError as exc:
        raise PluginsUiError("invalid_source_filter", "slash", f"unknown plugin source {raw!r}") from exc


def _parse_kv_pairs(tokens: list[str]) -> dict[str, Any]:
    settings: dict[str, Any] = {}
    for token in tokens:
        if "=" not in token:
            raise PluginsUiError("invalid_config_arg", "slash", f"expected key=value, got {token!r}")
        key, raw = token.split("=", 1)
        if raw.lower() == "true":
            val: Any = True
        elif raw.lower() == "false":
            val = False
        elif raw.isdigit():
            val = int(raw)
        else:
            val = raw
        settings[key] = val
    return settings


def _resolve_pending_preview(
    controller: PluginsUIController,
    token: str | None,
) -> BlastRadiusPreview:
    # Two previews of one unchanged change carry one digest; the newer stands for both.
    previews = tuple({preview.confirmation_digest: preview for preview in controller.pending_previews()}.values())
    if not previews:
        raise PluginsUiError("preview_not_found", "commit", "no pending plugin preview to commit")
    if token is None:
        if len(previews) > 1:
            raise PluginsUiError(
                "confirmation_digest_required",
                "commit",
                "multiple pending previews; specify /plugins confirm <digest>",
            )
        return previews[0]
    cleaned = token.strip()
    if not cleaned:
        raise PluginsUiError("confirmation_digest_required", "commit", "confirmation digest is required")
    for preview in previews:
        if cleaned in (preview.preview_id, preview.confirmation_digest):
            return preview
    prefix_matches = [p for p in previews if p.confirmation_digest.startswith(cleaned)]
    if len(prefix_matches) == 1:
        return prefix_matches[0]
    if len(prefix_matches) > 1:
        raise PluginsUiError("preview_digest_ambiguous", "commit", f"ambiguous confirmation digest {cleaned!r}")
    raise PluginsUiError("preview_digest_mismatch", "commit", f"no pending preview matches digest {cleaned!r}")


def handle_plugins_slash(
    controller: PluginsUIController,
    command_text: str,
    *,
    client_id: str = "tui",
    width: int = 84,
    keys_inspector: Callable[[bool], Mapping[str, Any]] | None = None,
) -> SlashCommandResponse:
    """Handle `/plugins`, `/experimental`, and `/keys` slash commands cleanly."""
    from .tui_view import PluginsTuiPanel, TuiPanelMode, outcome_word

    try:
        parts = shlex.split(command_text.strip())
    except ValueError as exc:
        raise PluginsUiError("invalid_command_syntax", "slash", str(exc)) from exc
    if not parts:
        raise PluginsUiError("empty_command", "slash", "empty slash command")
    head = parts[0].lstrip("/").lower()
    rest = parts[1:]

    if head == "keys":
        refresh = bool(rest and rest[0].lower() == "refresh")
        data = dict(keys_inspector(refresh)) if keys_inspector is not None else {"refresh": refresh, "status": "ok"}
        lines = ["Keys"] + [f"  {k}: {v}" for k, v in sorted(data.items())]
        return SlashCommandResponse(
            command="keys",
            rendered="\n".join(_fit(line, width) for line in lines),
            mode=TuiPanelMode.LIST,
            payload=data,
        )

    if head == "experimental":
        if len(rest) == 2 and rest[0].lower() == "request":
            try:
                access = controller.access.request(rest[1])
            except BackendRefused as error:
                raise PluginsUiError(error.code, error.stage, error.cause) from error
            return SlashCommandResponse(
                command="experimental",
                rendered=_fit(f"{rest[1]} · {access.state.label}", width),
                mode=TuiPanelMode.LIST,
                plugin_id=rest[1],
                payload=access.wire(),
            )
        controller.access.refresh()
        panel = PluginsTuiPanel(controller, client_id=client_id, experimental_only=True)
        if not rest:
            return SlashCommandResponse(
                command="experimental",
                rendered=panel.render(width=width).text(),
                panel=panel,
                mode=TuiPanelMode.LIST,
            )
        rest = list(rest)
        head = "plugins"

    if head != "plugins":
        raise PluginsUiError("unsupported_command", "slash", f"unsupported command /{head}")

    if not rest or rest[0] == "list":
        controller.access.refresh()
    panel = PluginsTuiPanel(controller, client_id=client_id)
    if not rest or rest[0] == "list":
        if len(rest) >= 2:
            panel.set_source_filter(_parse_source_filter(rest[1]))
        return SlashCommandResponse(
            command="plugins",
            rendered=panel.render(width=width).text(),
            panel=panel,
            mode=TuiPanelMode.LIST,
        )

    sub = rest[0].lower()
    if sub == "filter" and len(rest) >= 2:
        panel.set_source_filter(_parse_source_filter(rest[1]))
        return SlashCommandResponse("plugins", panel.render(width=width).text(), panel, TuiPanelMode.LIST)
    if sub == "search" and len(rest) >= 2:
        panel.set_search_query(" ".join(rest[1:]))
        return SlashCommandResponse("plugins", panel.render(width=width).text(), panel, TuiPanelMode.LIST)
    if sub in ("inspect", "permissions", "activity") and len(rest) >= 2:
        pid = rest[1]
        panel.controller.update_client_state(client_id, focused_plugin_id=pid)
        panel.refresh()
        panel.mode = {"inspect": TuiPanelMode.INSPECT, "permissions": TuiPanelMode.PERMISSIONS, "activity": TuiPanelMode.ACTIVITY}[sub]
        return SlashCommandResponse("plugins", panel.render(width=width).text(), panel, panel.mode, plugin_id=pid)
    if sub in ("enable", "disable", "remove", "undo") and len(rest) >= 2:
        pid = rest[1]
        preview = controller.preview_mutation(PluginMutationAction(sub), pid)
        panel.ask(preview, confirming=True)
        return SlashCommandResponse("plugins", panel.render(width=width).text(), panel, TuiPanelMode.CONFIRM, plugin_id=pid, preview=preview)
    if sub in ("install", "upgrade") and len(rest) >= 2:
        source_path = rest[1]
        preview = controller.preview_mutation(PluginMutationAction.INSTALL_LOCAL, source_path, params={"source": source_path})
        panel.ask(preview, confirming=True)
        return SlashCommandResponse("plugins", panel.render(width=width).text(), panel, TuiPanelMode.CONFIRM, plugin_id=preview.plugin_id, preview=preview)
    if sub == "revoke" and len(rest) >= 2:
        pid = rest[1]
        revoke_params = _parse_kv_pairs(rest[2:]) if len(rest) >= 3 else {}
        preview = controller.preview_mutation(PluginMutationAction.REVOKE_PERMISSION, pid, params=revoke_params)
        panel.ask(preview, confirming=True)
        return SlashCommandResponse("plugins", panel.render(width=width).text(), panel, TuiPanelMode.CONFIRM, plugin_id=pid, preview=preview)
    if sub in ("decline", "cancel"):
        token = rest[1] if len(rest) >= 2 else None
        preview = _resolve_pending_preview(controller, token)
        declined = controller.decline_mutation(preview.preview_id, reason="owner_declined")
        panel.refresh()
        verb = plain_words.action(preview.action, installed=preview.current_revision is not None)
        summary = f"Declined {verb} {preview.plugin_id} (r{declined['revision']})"
        rendered = "\n".join([_fit(summary, width), panel.render(width=width).text()])
        panel.status_label = summary
        return SlashCommandResponse(
            "plugins",
            rendered,
            panel,
            TuiPanelMode.LIST,
            plugin_id=preview.plugin_id,
            payload=declined,
        )
    if sub == "configure" and len(rest) >= 3:
        pid = rest[1]
        settings = _parse_kv_pairs(rest[2:])
        preview = controller.preview_mutation(
            PluginMutationAction.CONFIGURE, pid, params={"layer": ConfigLayer.PROJECT.value, "settings": settings}
        )
        panel.ask(preview, confirming=True)
        return SlashCommandResponse("plugins", panel.render(width=width).text(), panel, TuiPanelMode.CONFIRM, plugin_id=pid, preview=preview)
    if sub in ("confirm", "apply"):
        if sub == "confirm" and len(rest) < 2:
            raise PluginsUiError("confirmation_digest_required", "commit", "Usage: /plugins confirm <digest>")
        token = rest[1] if len(rest) >= 2 else None
        preview = _resolve_pending_preview(controller, token)
        result = controller.commit_mutation(
            preview.preview_id,
            confirmation_digest=preview.confirmation_digest,
            confirm=True,
            source_client=client_id,
        )
        panel.refresh()
        summary = f"Committed {code_label(result.action.value).lower()} {result.plugin_id} · {outcome_word(result.status)} (r{result.revision})"
        rendered = "\n".join([_fit(summary, width), panel.render(width=width).text()])
        panel.status_label = summary
        return SlashCommandResponse(
            "plugins",
            rendered,
            panel,
            TuiPanelMode.LIST,
            plugin_id=result.plugin_id,
            payload=result.to_dict(),
        )

    raise PluginsUiError("invalid_plugins_subcommand", "slash", f"unknown /plugins subcommand: {rest[0]!r}")
