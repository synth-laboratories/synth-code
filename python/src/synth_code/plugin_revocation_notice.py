"""Tell the runtime a plugin's access was revoked, so its undelivered reads are invalidated at once.

The grant lives in the plugin host; the runtime learns of a revoke only through the owner
command `plugin.access.revoked {package}`, which writes `effect.invalidated` for every pending
or approved-but-unstarted `plugin_read` of that package. Best effort: the revoke stands whether
or not the notice lands, but a failed notice is reported as one typed warning, never silence.
With no attached run there is nothing to notify, so the notice is skipped quietly.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

__all__ = [
    "PLUGIN_ACCESS_REVOKED",
    "RevocationNotice",
    "RevocationNoticeWarning",
    "notify_access_revoked",
]

PLUGIN_ACCESS_REVOKED = "plugin.access.revoked"


class OwnerSender(Protocol):
    def send(self, op: str, **fields: object) -> object: ...


@dataclass(frozen=True, slots=True)
class RevocationNoticeWarning:
    """The revoke is saved but the runtime was not told: pending reads stay until refused."""

    package: str
    cause: str
    code: str = "plugin_revocation_not_recorded"
    stage: str = "notify"

    @property
    def line(self) -> str:
        return f"Access revoked · {self.package} · runtime not notified ({self.cause})"


@dataclass(frozen=True, slots=True)
class RevocationNotice:
    package: str
    sent: bool
    invalidated: tuple[str, ...] = ()
    warning: RevocationNoticeWarning | None = None


def notify_access_revoked(client: OwnerSender | None, package: str) -> RevocationNotice:
    """Send one `plugin.access.revoked` after a successful revoke; never raises."""
    if client is None or not callable(getattr(client, "send", None)):
        return RevocationNotice(package, sent=False)
    try:
        reply = client.send(PLUGIN_ACCESS_REVOKED, package=package)
    except Exception as error:  # noqa: BLE001 - the revoke stands; the warning reports the miss
        return RevocationNotice(package, sent=False, warning=RevocationNoticeWarning(package, type(error).__name__))
    invalidated = reply.get("invalidated") if isinstance(reply, dict) else None
    if not isinstance(invalidated, list) or not all(isinstance(effect, str) for effect in invalidated):
        return RevocationNotice(package, sent=False, warning=RevocationNoticeWarning(package, "invalid_reply"))
    return RevocationNotice(package, sent=True, invalidated=tuple(invalidated))
