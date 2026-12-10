"""Read and fit the terminal-owned run and accounting footer."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from os import environ
from pathlib import PurePath
from typing import TYPE_CHECKING

from .cells import cell_width, fit_cells, sanitize_text
from .limits import LIMITS
from .model_picker import configured_binding
from .rex_panel_count import RexPanelStatus
from .turn_status import IDLE, TurnStatus

if TYPE_CHECKING:
    from .subscriptions import Allowance

_SEPARATOR = " · "
_REFRESH_SECONDS = LIMITS.footer_accounting_refresh_seconds
_UNKNOWN = "?"


@dataclass(frozen=True, slots=True)
class Accounting:
    settled_micros: int | None = None
    ceiling_micros: int | None = None
    quota: Allowance | None = None


def read_accounting() -> Accounting:
    """Read the verified account and corresponding lease without renewing the lease."""
    from . import enrollment, subscriptions
    from .account_http import AdapterError
    from .synth_authority import AuthorityRefused

    try:
        base, bearer, identity = enrollment.scoped_identity()
    except (AdapterError, AuthorityRefused, ImportError):
        return Accounting()
    reading = subscriptions.allowance(base, bearer, identity["org_id"])
    quota = reading if isinstance(reading, subscriptions.Allowance) else None
    try:
        record, metadata = enrollment.own_record()
        if (record is not None and record.expires_at > datetime.now(UTC).timestamp()
                and metadata.get("binding") == identity):
            budget = enrollment.session_budget(record, metadata)
            ceiling = budget["ceiling_micros"]
            settled = budget.get("settled_micros")
            return Accounting(settled if type(settled) is int and 0 <= settled <= ceiling else None,
                              ceiling, quota)
    except (AdapterError, AuthorityRefused, KeyError, ValueError):
        return Accounting(quota=quota)
    return Accounting(quota=quota)


def accounting_enabled(viewer, profile, connection_status):
    return (
        viewer is None
        and profile.get("core") == "inkling-2-mini"
        and not connection_status
        and environ.get("SYNTH_CODE_FIXTURE") != "1"
    )


class FooterAccounting:
    """One in-flight read per owner terminal, scheduled off the render thread."""

    def __init__(self):
        self.pending = None
        self.reading = Accounting()
        self.refresh_at = 0

    def update(self, submit, now, enabled):
        if not enabled:
            self.reading = Accounting()
            self.pending = None
            self.refresh_at = 0
            return self.reading
        if self.pending is not None and self.pending.done():
            try:
                self.reading = self.pending.result()
            except Exception:  # noqa: BLE001 -- isolate all optional account read failures from the TUI.
                self.reading = Accounting()
            self.pending = None
            self.refresh_at = now + _REFRESH_SECONDS
        if self.pending is None and now >= self.refresh_at:
            self.pending = submit(read_accounting)
        return self.reading

    def wait_ms(self, now, enabled):
        if not enabled or self.pending is not None:
            return None
        return max(0, round((self.refresh_at - now) * 1000))


def _dollars(amount: Decimal | None) -> str:
    if amount is None:
        return _UNKNOWN
    return "$" + (format(amount, "f").rstrip("0").rstrip(".") if amount % 1 else str(int(amount)))


def _micros(amount: int | None) -> str:
    return _dollars(Decimal(amount).scaleb(-6) if amount is not None else None)


@dataclass(frozen=True, slots=True)
class _FactCell:
    """One accounting fact rendered at the wide and the compact footer widths."""

    wide: str
    compact: str


def _lease_cell(budget: Accounting) -> _FactCell | None:
    """Return the lease cell, or None when no lease ceiling applies."""
    if budget.ceiling_micros is None:
        return None
    cap = _micros(budget.ceiling_micros)
    if budget.settled_micros is None:
        # The ceiling is a real fact; only the settled spend is unknown.
        return _FactCell(f"lease spend unavailable / {cap}", f"lease cap {cap}")
    spent = f"{_micros(budget.settled_micros)}/{cap}"
    return _FactCell(f"lease {spent}", spent)


def _quota_cell(quota: Allowance | None) -> _FactCell | None:
    """Return the quota cell, or None when no quota applies."""
    if quota is None:
        return None
    remaining = _dollars(quota.remaining)
    reset = datetime.fromisoformat(quota.reset_at).astimezone(UTC)
    return _FactCell(f"quota {remaining} ({reset:%m-%d %H:%MZ})", f"q {remaining} ({reset:%m-%d})")


@dataclass(frozen=True, slots=True)
class Footer:
    model: str | None = None
    effort: str | None = None
    folder: str | None = None
    approval: str | None = None
    accounting: Accounting = Accounting()
    # The live turn's typed status and the clock it is read at, so the elapsed timer
    # advances on every frame even when no tokens arrive.
    status: TurnStatus = IDLE
    now: float = 0.0
    rex_panels: int | RexPanelStatus | None = None

    @classmethod
    def project(cls, profile, models, turn, workspace, accounting, *, status=IDLE, now=0.0, rex_panels=None):
        provider = profile.get("core") if profile else None
        configured_model, configured_effort, details = configured_binding("core", provider, models)
        if turn and turn["role"] == "core":
            model = turn["model"]
            effort = turn["effort"] or details.get("default")
        else:
            model, effort = configured_model, configured_effort
        permission = profile.get("permissions", "manual") if profile else None
        approval = {"manual": "Manual", "yolo": "YOLO"}.get(permission)
        folder = PurePath(workspace).name if workspace else None
        return cls(model, effort, folder, approval, accounting, status, now, rex_panels)

    def fit(self, width: int) -> str:
        label = self.status.label(self.now)
        if not label:
            return self._fit_detail(width)
        # The status leads and is never squeezed out by the model or accounting cells.
        rest = width - cell_width(label) - len(_SEPARATOR)
        if rest <= 0:
            return fit_cells(label, width)
        return label + _SEPARATOR + self._fit_detail(rest)

    def _fit_detail(self, width: int) -> str:
        approval = self.approval or _UNKNOWN
        # An absent lease or quota is not a blocker: no such limit applies to this
        # route, so the footer shows nothing rather than an alarming "unavailable".
        facts = tuple(cell for cell in (_lease_cell(self.accounting), _quota_cell(self.accounting.quota))
                      if cell is not None)
        panels = self.rex_panels
        if panels is RexPanelStatus.UNAVAILABLE:
            panel_cells = ("Rex panels unavailable",)
            compact_panels = ("Rex unavailable",)
        elif panels is None:
            panel_cells = compact_panels = ()
        else:
            label = "Rex panel" if panels == 1 else "Rex panels"
            panel_cells = (f"{panels} {label}",)
            compact_panels = (f"Rex {panels}",)
        wide = (approval, *panel_cells, *(cell.wide for cell in facts))
        compact = (approval, *compact_panels, *(cell.compact for cell in facts))
        detail = tuple(
            sanitize_text(value)
            for value in (
                self.model or _UNKNOWN,
                *([self.effort] if self.effort else ()),
                self.folder or _UNKNOWN,
            )
        )
        full = _SEPARATOR.join(detail + wide)
        if cell_width(full) <= width:
            return full
        core = _SEPARATOR.join(compact)
        room = width - cell_width(core) - len(_SEPARATOR)
        for count in range(len(detail), 0, -1):
            available = room - len(_SEPARATOR) * (count - 1)
            if available >= count:
                # Share the available cells with short fields first, so long names
                # cannot hide the approval mode or either accounting amount.
                sizes = [min(cell_width(value), available // count) for value in detail[:count]]
                spare = available - sum(sizes)
                shown = []
                for value, size in zip(detail[:count], sizes, strict=True):
                    extra = min(cell_width(value) - size, spare)
                    spare -= extra
                    span = size + extra
                    shown.append(value if value == fit_cells(value, span)
                                 else fit_cells(value, span - 1) + "…")
                return _SEPARATOR.join((*shown, core))
        return fit_cells(core, width)
