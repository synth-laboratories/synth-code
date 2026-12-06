"""Read and fit the terminal-owned run and accounting footer."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from os import environ
from pathlib import PurePath
from typing import TYPE_CHECKING

from .cells import cell_width, fit_cells, sanitize_text

if TYPE_CHECKING:
    from .subscriptions import Allowance

_SEPARATOR = " · "
_REFRESH_SECONDS = 30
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
        if (record is not None and record.expires_at > datetime.now(timezone.utc).timestamp()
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
class Footer:
    model: str | None = None
    effort: str | None = None
    folder: str | None = None
    approval: str | None = None
    accounting: Accounting = Accounting()

    @classmethod
    def project(cls, profile, models, turn, workspace, accounting):
        provider = profile.get("core") if profile else None
        selected = models.get(("core", provider), {})
        if turn and turn["role"] == "core":
            model, effort = turn["model"], turn["effort"]
        else:
            model = selected.get("model") or (provider if provider == "inkling-2-mini" else None)
            effort = selected.get("effort")
        permission = profile.get("permissions", "manual") if profile else None
        approval = {"manual": "Manual", "yolo": "YOLO"}.get(permission)
        folder = PurePath(workspace).name if workspace else None
        return cls(model, effort, folder, approval, accounting)

    def fit(self, width: int) -> str:
        budget = self.accounting
        lease = f"{_micros(budget.settled_micros)}/{_micros(budget.ceiling_micros)}"
        quota = budget.quota
        remaining = _dollars(quota.remaining) if quota else _UNKNOWN
        reset = datetime.fromisoformat(quota.reset_at).astimezone(timezone.utc) if quota else None
        approval = self.approval or _UNKNOWN
        wide = (approval, f"lease {lease}", f"quota {remaining} ({reset:%m-%d %H:%MZ})"
                if reset else f"quota {remaining} (?)")
        compact = (approval, lease, f"q {remaining} ({reset:%m-%d})" if reset else f"q {remaining} (?)")
        detail = tuple(sanitize_text(value or _UNKNOWN) for value in (self.model, self.effort, self.folder))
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
