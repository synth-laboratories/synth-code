"""Interactive TUI `/model` picker with live-refresh resilience and narrow Rex layout (SUB-615).

Consumes `UnifiedModelPicker` directly so TUI, Desktop, and Pill always reflect
the exact same live catalog, capability intersection, pending effort state, and
disabled reasons. Renders cleanly at 42, 56, and 84 columns without instructional copy.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from ..model_catalog import (
    ModelListResponse,
    ServiceTier,
)
from ..model_runtime.reasoning_policy import (
    ReasoningEffort,
    format_effort_label,
)
from .picker import (
    PickerError,
    PickerErrorCode,
    PickerModelOption,
    PickerProjection,
    SelectionReceipt,
    UnifiedModelPicker,
    format_service_tier_label,
)

__all__ = [
    "MIN_RENDER_WIDTH",
    "REX_LAYOUT_WIDTHS",
    "TuiActionResult",
    "TuiFocusRegion",
    "TuiModelPicker",
    "truncate_cell",
]

MIN_RENDER_WIDTH = 20
REX_LAYOUT_WIDTHS: tuple[int, ...] = (42, 56, 84)


class TuiFocusRegion(StrEnum):
    """Keyboard focus region preserved across live refreshes and reconnects."""

    CLOSED = "closed"
    ROLE_LIST = "role_list"
    MODEL_LIST = "model_list"
    EFFORT_LIST = "effort_list"
    SPEED_LIST = "speed_list"
    PENDING_ACTIONS = "pending_actions"


@dataclass(frozen=True, slots=True)
class TuiActionResult:
    """Typed result from an interactive TUI picker action."""

    accepted: bool
    closed: bool = False
    receipt: SelectionReceipt | None = None
    error_code: PickerErrorCode | None = None
    message: str | None = None


def truncate_cell(text: str, width: int) -> str:
    """Clip a single rendered line to at most `width` visible columns."""
    clean = text.replace("\n", " ").replace("\r", " ")
    if width <= 0:
        return ""
    if len(clean) <= width:
        return clean
    if width == 1:
        return "…"
    return clean[: width - 1] + "…"


class TuiModelPicker:
    """Interactive `/model` picker wrapping `UnifiedModelPicker`."""

    def __init__(
        self,
        picker: UnifiedModelPicker,
        *,
        active_role: str = "core",
        draft_text: str = "",
    ) -> None:
        if active_role not in picker.roles:
            raise PickerError(PickerErrorCode.UNKNOWN_ROLE, f"unknown role {active_role!r}")
        self._picker = picker
        self._active_role: str = active_role
        self._draft_text: str = draft_text
        self._is_open: bool = False
        self._focus_region: TuiFocusRegion = TuiFocusRegion.CLOSED
        self._highlighted_key: tuple[str, str] | None = None
        self._highlighted_index: int = 0
        self._preview_revision: str | None = None
        self._preview_effort: ReasoningEffort | None = None
        self._preview_persistent: bool = False
        self._preview_tier: ServiceTier | None = None
        self._preview_disappeared: bool = False
        self._last_notice: str | None = None

    @property
    def picker(self) -> UnifiedModelPicker:
        return self._picker

    @property
    def is_open(self) -> bool:
        return self._is_open

    @property
    def active_role(self) -> str:
        return self._active_role

    @property
    def draft_text(self) -> str:
        return self._draft_text

    @property
    def focus_region(self) -> TuiFocusRegion:
        return self._focus_region

    @property
    def highlighted_model_key(self) -> tuple[str, str] | None:
        return self._highlighted_key

    @property
    def highlighted_index(self) -> int:
        return self._highlighted_index

    @property
    def preview_effort(self) -> ReasoningEffort | None:
        return self._preview_effort

    @property
    def preview_persistent(self) -> bool:
        return self._preview_persistent

    @property
    def preview_tier(self) -> ServiceTier | None:
        return self._preview_tier

    @property
    def last_notice(self) -> str | None:
        return self._last_notice

    def set_draft_text(self, text: str) -> None:
        """Update composer unsent text; preserved untouched across picker operations."""
        self._draft_text = text

    def open(self, *, role: str | None = None) -> PickerProjection:
        """Open `/model` for `role` while preserving unsent draft text."""
        target_role = role or self._active_role
        if target_role not in self._picker.roles:
            raise PickerError(PickerErrorCode.UNKNOWN_ROLE, f"unknown role {target_role!r}")
        self._active_role = target_role
        self._is_open = True
        self._focus_region = TuiFocusRegion.MODEL_LIST
        self._preview_disappeared = False
        self._last_notice = None
        proj = self._picker.projection(target_role)
        self._preview_revision = proj.catalog_revision
        self._sync_highlight_to_current(proj)
        return proj

    def set_focus_region(self, region: TuiFocusRegion) -> None:
        if not self._is_open and region is not TuiFocusRegion.CLOSED:
            self.open()
        self._focus_region = region

    def switch_role(self, role: str) -> PickerProjection:
        """Switch which role `/model` is configuring without modifying `+` role selector."""
        if role not in self._picker.roles:
            raise PickerError(PickerErrorCode.UNKNOWN_ROLE, f"unknown role {role!r}")
        self._active_role = role
        self._preview_disappeared = False
        self._last_notice = None
        proj = self._picker.projection(role)
        self._preview_revision = proj.catalog_revision
        self._sync_highlight_to_current(proj)
        return proj

    def highlighted_option(self) -> PickerModelOption | None:
        proj = self._picker.projection(self._active_role)
        if not proj.options:
            return None
        if self._highlighted_key is not None:
            for opt in proj.options:
                if opt.canonical_key == self._highlighted_key:
                    return opt
        if 0 <= self._highlighted_index < len(proj.options):
            return proj.options[self._highlighted_index]
        return None

    def move(self, delta: int) -> None:
        """Move keyboard highlight within the active focus region; safe on empty catalogs."""
        if not self._is_open:
            return
        proj = self._picker.projection(self._active_role)
        if self._focus_region is TuiFocusRegion.ROLE_LIST:
            roles = self._picker.roles
            if not roles:
                return
            idx = (roles.index(self._active_role) + delta) % len(roles)
            self.switch_role(roles[idx])
            return

        if self._focus_region is TuiFocusRegion.EFFORT_LIST:
            opt = self.highlighted_option()
            if opt is None or not opt.supported_efforts or self._preview_persistent:
                return
            cur = (
                opt.supported_efforts.index(self._preview_effort)
                if self._preview_effort in opt.supported_efforts
                else 0
            )
            self._preview_effort = opt.supported_efforts[(cur + delta) % len(opt.supported_efforts)]
            return

        if self._focus_region is TuiFocusRegion.SPEED_LIST:
            opt = self.highlighted_option()
            if opt is None or not opt.supported_tiers:
                return
            cur = (
                opt.supported_tiers.index(self._preview_tier)
                if self._preview_tier in opt.supported_tiers
                else 0
            )
            self._preview_tier = opt.supported_tiers[(cur + delta) % len(opt.supported_tiers)]
            return

        # MODEL_LIST
        if not proj.options:
            self._highlighted_index = 0
            self._highlighted_key = None
            return
        self._preview_disappeared = False
        self._highlighted_index = (self._highlighted_index + delta) % len(proj.options)
        selected = proj.options[self._highlighted_index]
        self._highlighted_key = selected.canonical_key
        self._seed_preview_for_option(selected, proj)

    def select_effort_preview(self, effort: ReasoningEffort | str) -> TuiActionResult:
        """Preview a supported effort level; rejects unsupported levels explicitly."""
        opt = self.highlighted_option()
        if opt is None:
            return TuiActionResult(
                accepted=False,
                error_code=PickerErrorCode.MODEL_NOT_FOUND,
                message="No model highlighted",
            )
        try:
            parsed = effort if isinstance(effort, ReasoningEffort) else ReasoningEffort(effort)
        except ValueError:
            self._last_notice = f"Unsupported effort: {effort}"
            return TuiActionResult(
                accepted=False,
                error_code=PickerErrorCode.UNSUPPORTED_EFFORT,
                message=self._last_notice,
            )
        if parsed in opt.rejected_efforts:
            self._last_notice = f"{format_effort_label(parsed)} rejected by {opt.display_name}"
            return TuiActionResult(
                accepted=False,
                error_code=PickerErrorCode.REJECTED_EFFORT,
                message=self._last_notice,
            )
        if opt.supported_efforts and parsed not in opt.supported_efforts:
            self._last_notice = f"{format_effort_label(parsed)} unsupported by {opt.display_name}"
            return TuiActionResult(
                accepted=False,
                error_code=PickerErrorCode.UNSUPPORTED_EFFORT,
                message=self._last_notice,
            )
        self._preview_persistent = False
        self._preview_effort = parsed
        self._last_notice = None
        return TuiActionResult(accepted=True)

    def toggle_persistent_preview(self) -> TuiActionResult:
        """Toggle Persistent mode strictly on verified `gpt-6.3-astra` routes."""
        opt = self.highlighted_option()
        if opt is None:
            return TuiActionResult(
                accepted=False,
                error_code=PickerErrorCode.MODEL_NOT_FOUND,
                message="No model highlighted",
            )
        if self._preview_persistent:
            self._preview_persistent = False
            self._preview_effort = opt.default_effort or (
                opt.supported_efforts[0] if opt.supported_efforts else None
            )
            self._last_notice = None
            return TuiActionResult(accepted=True)
        if not opt.persistent_mode_available:
            self._last_notice = opt.persistent_mode_disabled_reason or "Persistent mode unavailable"
            return TuiActionResult(
                accepted=False,
                error_code=PickerErrorCode.PERSISTENT_MODE_UNAVAILABLE,
                message=self._last_notice,
            )
        self._preview_persistent = True
        self._preview_effort = None
        self._last_notice = None
        return TuiActionResult(accepted=True)

    def select_tier_preview(self, tier: ServiceTier | str) -> TuiActionResult:
        """Preview a supported service tier; rejects unsupported tiers explicitly."""
        opt = self.highlighted_option()
        if opt is None:
            return TuiActionResult(
                accepted=False,
                error_code=PickerErrorCode.MODEL_NOT_FOUND,
                message="No model highlighted",
            )
        try:
            parsed = tier if isinstance(tier, ServiceTier) else ServiceTier(tier)
        except ValueError:
            self._last_notice = f"Unsupported speed: {tier}"
            return TuiActionResult(
                accepted=False,
                error_code=PickerErrorCode.UNSUPPORTED_SERVICE_TIER,
                message=self._last_notice,
            )
        if parsed not in opt.supported_tiers:
            self._last_notice = f"{format_service_tier_label(parsed)} unavailable for {opt.display_name}"
            return TuiActionResult(
                accepted=False,
                error_code=PickerErrorCode.UNSUPPORTED_SERVICE_TIER,
                message=self._last_notice,
            )
        self._preview_tier = parsed
        self._last_notice = None
        return TuiActionResult(accepted=True)

    def cancel_pending_effort(self) -> TuiActionResult:
        """Cancel a pending deferred effort change for the active role."""
        try:
            self._picker.cancel_pending_effort(self._active_role)
        except PickerError as exc:
            self._last_notice = exc.detail
            return TuiActionResult(accepted=False, error_code=exc.code, message=exc.detail)
        self._last_notice = None
        return TuiActionResult(accepted=True, message="Pending effort canceled")

    def revise_pending_effort(self, new_effort: ReasoningEffort | str) -> TuiActionResult:
        """Revise a pending deferred effort change for the active role."""
        try:
            binding = self._picker.revise_pending_effort(self._active_role, new_effort)
        except PickerError as exc:
            self._last_notice = exc.detail
            return TuiActionResult(accepted=False, error_code=exc.code, message=exc.detail)
        self._last_notice = None
        return TuiActionResult(accepted=True, message=binding.effort_display)

    def confirm(self) -> TuiActionResult:
        """Commit the highlighted preview against the live catalog; never silently reroutes."""
        if not self._is_open:
            return TuiActionResult(accepted=False, error_code=PickerErrorCode.MODEL_NOT_FOUND)
        if self._preview_disappeared or self._highlighted_key is None:
            self._last_notice = "Highlighted model no longer available"
            return TuiActionResult(
                accepted=False,
                closed=False,
                error_code=PickerErrorCode.MODEL_DISAPPEARED,
                message=self._last_notice,
            )
        provider_id, model_id = self._highlighted_key
        proj = self._picker.projection(self._active_role)
        live_opt = next((o for o in proj.options if o.canonical_key == self._highlighted_key), None)
        if live_opt is None:
            self._preview_disappeared = True
            self._last_notice = f"{model_id} removed from live catalog"
            return TuiActionResult(
                accepted=False,
                closed=False,
                error_code=PickerErrorCode.MODEL_DISAPPEARED,
                message=self._last_notice,
            )
        if not live_opt.selectable:
            self._last_notice = live_opt.disabled_reason or "Model unavailable"
            return TuiActionResult(
                accepted=False,
                closed=False,
                error_code=PickerErrorCode.MODEL_UNAVAILABLE,
                message=self._last_notice,
            )
        try:
            receipt = self._picker.select(
                self._active_role,
                provider_id=provider_id,
                model_id=model_id,
                effort=None if self._preview_persistent else self._preview_effort,
                persistent_mode=self._preview_persistent,
                service_tier=self._preview_tier,
                expected_revision=proj.catalog_revision,
            )
        except PickerError as exc:
            self._last_notice = exc.detail
            return TuiActionResult(accepted=False, closed=False, error_code=exc.code, message=exc.detail)
        self._is_open = False
        self._focus_region = TuiFocusRegion.CLOSED
        self._last_notice = None
        return TuiActionResult(accepted=True, closed=True, receipt=receipt)

    def escape(self, *, close_all: bool = False) -> TuiActionResult:
        """Cancel cleanly without mutating committed bindings or unsent draft text."""
        if not self._is_open:
            return TuiActionResult(accepted=True, closed=True)
        if not close_all and self._focus_region in (
            TuiFocusRegion.EFFORT_LIST,
            TuiFocusRegion.SPEED_LIST,
            TuiFocusRegion.PENDING_ACTIONS,
        ):
            self._focus_region = TuiFocusRegion.MODEL_LIST
            self._last_notice = None
            return TuiActionResult(accepted=True, closed=False)
        self._is_open = False
        self._focus_region = TuiFocusRegion.CLOSED
        self._preview_disappeared = False
        self._last_notice = None
        return TuiActionResult(accepted=True, closed=True)

    def on_catalog_refreshed(
        self,
        role: str,
        response: ModelListResponse,
        *,
        expected_epoch: int | None = None,
    ) -> bool:
        """Handle live catalog refresh while open: preserve highlighted ID, focus, and draft."""
        applied = self._picker.apply_catalog(role, response, expected_epoch=expected_epoch)
        if not applied or role != self._active_role:
            return applied
        proj = self._picker.projection(role)
        self._preview_revision = proj.catalog_revision
        if not self._is_open:
            return True
        self._reanchor_highlight_preserving_focus(proj)
        return True

    def on_account_switched(
        self,
        role: str,
        *,
        new_account_id: str | None,
        new_catalog: ModelListResponse | None = None,
    ) -> int:
        """Switch account while preserving unsent draft text and keyboard focus."""
        epoch = self._picker.switch_account(role, new_account_id=new_account_id)
        if new_catalog is not None:
            self._picker.apply_catalog(role, new_catalog, expected_epoch=epoch)
        if role == self._active_role and self._is_open:
            proj = self._picker.projection(role)
            self._preview_revision = proj.catalog_revision
            self._reanchor_highlight_preserving_focus(proj)
        return epoch

    def on_reconnect(
        self,
        role: str,
        response: ModelListResponse,
        *,
        effort_snapshot: Mapping[str, Any] | None = None,
    ) -> PickerProjection:
        """Reconnect with a pending draft: restore effort state, preserve draft and focus."""
        if effort_snapshot is not None:
            self._picker.restore_role_effort(role, effort_snapshot, response=response)
        else:
            self._picker.apply_catalog(role, response)
        proj = self._picker.projection(role)
        if role == self._active_role and self._is_open:
            self._preview_revision = proj.catalog_revision
            self._reanchor_highlight_preserving_focus(proj)
        return proj

    def render_lines(self, width: int = 84) -> tuple[str, ...]:
        """Render concise picker lines strictly bounded to `width` columns (42, 56, 84, ...)."""
        w = max(MIN_RENDER_WIDTH, width)
        proj = self._picker.projection(self._active_role)
        lines: list[str] = []

        origin_tag = proj.catalog_origin.value if proj.catalog_origin else "none"
        header = (
            f"{proj.target_label} · Models ({origin_tag})"
            if w >= 56
            else f"{proj.target_label} · Models"
        )
        lines.append(truncate_cell(header, w))

        if proj.binding.pending_effort is not None:
            pending_text = (
                f"{proj.binding.pending_effort.display_state} [Cancel] [Revise]"
                if w >= 56
                else f"{proj.binding.pending_effort.display_state}"
            )
            lines.append(truncate_cell(pending_text, w))

        if not proj.options:
            empty_msg = proj.empty_state_reason or "No models available"
            lines.append(truncate_cell(empty_msg, w))
            if self._last_notice:
                lines.append(truncate_cell(self._last_notice, w))
            return tuple(lines)

        for idx, opt in enumerate(proj.options):
            marker = "› " if (self._highlighted_key == opt.canonical_key) else "  "
            current_tag = " *" if opt.is_current else (" · default" if opt.is_default and w >= 56 else "")
            if w >= 84:
                caps = " ".join(opt.capabilities.summary_tokens())
                state = f" [{opt.disabled_reason}]" if not opt.selectable and opt.disabled_reason else ""
                row = f"{marker}{opt.display_name}{current_tag} · {opt.provider_label} · {opt.cost_basis}"
                if caps:
                    row += f" · {caps}"
                row += state
            elif w >= 56:
                state = f" [{opt.disabled_reason}]" if not opt.selectable and opt.disabled_reason else ""
                row = f"{marker}{opt.display_name}{current_tag} · {opt.provider_label}{state}"
            else:
                state = " !" if not opt.selectable else ""
                row = f"{marker}{opt.display_name}{current_tag}{state}"
            lines.append(truncate_cell(row, w))

        focused = self.highlighted_option()
        if focused is not None:
            if focused.supported_efforts:
                eff_items = " ".join(
                    f"[{format_effort_label(e)}]"
                    if (not self._preview_persistent and e == self._preview_effort)
                    else format_effort_label(e)
                    for e in focused.supported_efforts
                )
                lines.append(truncate_cell(f"Effort: {eff_items}", w))
            if focused.model_id == "gpt-6.3-astra" or focused.persistent_mode_available:
                if focused.persistent_mode_available:
                    state_txt = "On" if self._preview_persistent else "Off"
                    lines.append(truncate_cell(f"Persistent: [{state_txt}]", w))
                elif focused.persistent_mode_disabled_reason:
                    lines.append(
                        truncate_cell(f"Persistent: {focused.persistent_mode_disabled_reason}", w)
                    )
            if focused.supported_tiers:
                tier_items = " ".join(
                    f"[{format_service_tier_label(t)}]"
                    if t == self._preview_tier
                    else format_service_tier_label(t)
                    for t in focused.supported_tiers
                )
                lines.append(truncate_cell(f"Speed: {tier_items}", w))
            if not focused.selectable and focused.disabled_reason:
                lines.append(truncate_cell(f"Unavailable: {focused.disabled_reason}", w))
            elif w >= 56 and focused.cost_basis:
                lines.append(truncate_cell(f"Cost: {focused.cost_basis}", w))

        if self._last_notice:
            lines.append(truncate_cell(self._last_notice, w))
        return tuple(lines)

    def _sync_highlight_to_current(self, proj: PickerProjection) -> None:
        if not proj.options:
            self._highlighted_index = 0
            self._highlighted_key = None
            self._preview_effort = None
            self._preview_persistent = False
            self._preview_tier = None
            return
        current_idx = next((i for i, o in enumerate(proj.options) if o.is_current), 0)
        self._highlighted_index = current_idx
        opt = proj.options[current_idx]
        self._highlighted_key = opt.canonical_key
        self._seed_preview_for_option(opt, proj)

    def _reanchor_highlight_preserving_focus(self, proj: PickerProjection) -> None:
        if not proj.options:
            if self._highlighted_key is not None:
                self._preview_disappeared = True
                self._last_notice = "Highlighted model no longer available"
            self._highlighted_index = 0
            return
        if self._highlighted_key is not None:
            for idx, opt in enumerate(proj.options):
                if opt.canonical_key == self._highlighted_key:
                    self._highlighted_index = idx
                    self._preview_disappeared = False
                    if (
                        not self._preview_persistent
                        and self._preview_effort is not None
                        and opt.supported_efforts
                        and self._preview_effort not in opt.supported_efforts
                    ):
                        self._preview_effort = opt.default_effort or opt.supported_efforts[0]
                    if (
                        self._preview_persistent
                        and not opt.persistent_mode_available
                    ):
                        self._preview_persistent = False
                    if (
                        self._preview_tier is not None
                        and opt.supported_tiers
                        and self._preview_tier not in opt.supported_tiers
                    ):
                        self._preview_tier = opt.default_tier or opt.supported_tiers[0]
                    return
            # Highlighted model vanished while picker was open: keep preview_disappeared
            # so confirming fails closed instead of silently picking a different model!
            self._preview_disappeared = True
            self._last_notice = "Highlighted model no longer available"
            return
        self._sync_highlight_to_current(proj)

    def _seed_preview_for_option(
        self, opt: PickerModelOption, proj: PickerProjection
    ) -> None:
        if opt.is_current:
            self._preview_persistent = proj.binding.persistent_mode
            self._preview_effort = (
                None
                if self._preview_persistent
                else (proj.binding.effort or opt.default_effort or (opt.supported_efforts[0] if opt.supported_efforts else None))
            )
            self._preview_tier = proj.binding.service_tier or opt.default_tier
        else:
            self._preview_persistent = False
            self._preview_effort = opt.default_effort or (
                opt.supported_efforts[0] if opt.supported_efforts else None
            )
            self._preview_tier = opt.default_tier or (
                opt.supported_tiers[0] if opt.supported_tiers else None
            )
