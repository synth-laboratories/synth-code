"""What `/keys` and `/experimental` say, in words; the typed states stay in `--json`."""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Final

from .approval_marks import local_clock
from .labels import code_label, is_code, known_refusal

if TYPE_CHECKING:
    from .readiness_snapshot import (
        AccountRouteReadiness,
        ExperimentalCatalog,
        ReadinessSnapshot,
    )

__all__ = ["STATE_WORDS", "experimental_lines", "readiness_lines"]

# The states of all sections; a state has one meaning in each.
STATE_WORDS: Final[Mapping[str, str]] = MappingProxyType({
    "ready": "Ready",
    "exhausted": "Used up",
    "revoked": "Access removed",
    "unauthenticated": "Sign in required",
    "unavailable": "Unavailable",
    "missing_customer_key": "No provider key",
    "docker_unavailable": "Docker not available",
    "consent_required": "Needs your approval",
    "unregistered": "Not connected",
    "stale": "Out of date",
    "on_device_only": "On this Mac",
    "granted": "Microphone allowed",
    "denied": "Microphone not allowed",
    "not_determined": "Microphone not asked yet",
    "unsupported": "No microphone",
    "partial": "Partly supported",
    "not_installed": "Not installed",
    "disabled": "Off",
    "missing": "Not installed",
    "incompatible": "Not supported here",
    "enabled": "On",
})
_SIGN_IN: Final = "Run `synth-code login`."
# A command in a sentence of the snapshot. A bare `/keys` or `/experimental` names a page, not a step.
_COMMAND: Final = re.compile(r"`((?:synth-code|/experimental) [^`]+)`")


def _state(state: StrEnum) -> str:
    return STATE_WORDS.get(state.value, "Unavailable")


def _usd(micros: int | None) -> str:
    return "" if micros is None else f"${micros / 1_000_000:,.2f} left"


def _line(*parts: str | None) -> str:
    return " · ".join(filter(None, parts))


def _said(text: str | None) -> str:
    """TEXT, unless it is a code that nobody gave words."""
    if not text:
        return ""
    return known_refusal(text) or ("" if is_code(text) else text)


def _cause(reason: str | None) -> str:
    """The words of a reported refusal code. The snapshot's own sentences only say the state again."""
    return (known_refusal(reason) or "") if reason else ""


def _why(reason: str | None, action: str | None) -> Iterator[str]:
    yield from (f"  {said}" for said in (_said(reason), _said(action)) if said)


def _account(account: AccountRouteReadiness) -> str:
    """Who is signed in, or why that is not known. A saved sign-in that nobody checked is not signed out."""
    if account.verified_principal:
        return account.verified_principal
    return "Not checked" if account.credential_present or account.stale_or_unavailable else STATE_WORDS["unauthenticated"]


def _items(snapshot: ReadinessSnapshot) -> Iterator[tuple[str, str | None]]:
    """One row per item, and the sentence that may hold its command."""
    from .readiness_snapshot import AdvisorFundingStatus  # Lazy: the snapshot imports this module.

    account, advisor, optimizer = snapshot.account_route, snapshot.advisor_funding, snapshot.optimizer_launch
    host, speech, rex = snapshot.external_host, snapshot.local_speech, snapshot.rex_integration
    who = _account(account)
    reset = local_clock(account.reset_at) if advisor.status is AdvisorFundingStatus.EXHAUSTED else ""
    yield _line(
        "Account", who, account.plan, _usd(account.allowance_remaining_micros),
        "Not up to date" if account.verified_principal and account.stale_or_unavailable else "",
    ), _SIGN_IN if who == STATE_WORDS["unauthenticated"] else None
    yield _line(
        "Advisor", _state(advisor.status), advisor.served_model, _usd(advisor.remaining_cap_micros),
        f"Resets {reset}" if reset else "", _cause(advisor.reason),
    ), advisor.next_action
    yield _line("Optimizer launch", _state(optimizer.status), _cause(optimizer.reason)), optimizer.next_action
    yield _line(code_label(host.host_kind), _state(host.status), _cause(host.reason)), host.next_action
    yield _line(
        "Speech", _state(speech.route), _state(speech.microphone_permission), _cause(speech.reason),
    ), speech.next_action
    yield _line("Rex", _state(rex.status), _cause(rex.reason)), rex.next_action
    if not snapshot.plugins:
        yield "Plugins · None", None
    for plugin in snapshot.plugins:
        yield _line(
            "Plugin", plugin.name, _state(plugin.status), "Experimental" if plugin.experimental else "",
        ), plugin.next_action


def readiness_lines(snapshot: ReadinessSnapshot) -> Iterator[str]:
    """Each item with its state, and below it the one command that changes it. The sentences stay in `--json`."""
    yield "Readiness"
    shown: set[str] = set()
    for row, action in _items(snapshot):
        yield row
        if (found := _COMMAND.search(action or "")) is not None and found[1] not in shown:
            shown.add(found[1])
            yield f"  {found[1]}"


def experimental_lines(catalog: ExperimentalCatalog) -> Iterator[str]:
    yield _line("Local experiments", "On" if catalog.experiments_enabled else "Off")
    yield _line("Plugins", ", ".join(plugin.plugin_id for plugin in catalog.standard_plugins) or "None")
    for entry in catalog.experiments:
        yield _line(entry.experiment_id, _state(entry.state))
        yield from _why(entry.why, entry.next_action)
