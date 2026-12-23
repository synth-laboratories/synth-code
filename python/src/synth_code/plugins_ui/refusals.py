"""Why a plugin change was refused, in plain words, with the way on where there is one."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final

from synth_code_plugins._sdk.backend_process import BackendRefused

from ..labels import REFUSAL_WORDS, refusal_words
from ..plugin_packages import ACCESS_REVOKED, NOT_APPROVED, NOT_INSTALLED
from ..plugin_registry_types import PluginRegistryError
from ..plugin_sdk.bundle_models import PackageErrorCode
from .models import PluginsUiError

__all__ = ("CHANGE_ERRORS", "NOT_SWITCHED_HERE", "blocker_text", "cause_address", "refusal_code", "refusal_line")

# What a read or a change of the plugin page can fail with. `BackendRefused` is a `ValueError`.
CHANGE_ERRORS: Final = (PluginsUiError, PluginRegistryError, OSError, ValueError, KeyError)
# MCP servers and the Codex registration are turned on at their own place.
NOT_SWITCHED_HERE: Final = "plugin_switched_elsewhere"
_UV_ADDRESS: Final = "https://docs.astral.sh/uv/"


@dataclass(frozen=True, slots=True)
class _Cause:
    words: str
    way_on: str = ""
    address: str | None = None

    def text(self) -> str:
        return f"{self.words} · {self.way_on}" if self.way_on else self.words


_CAUSES: Mapping[str, _Cause] = MappingProxyType({
    "plugin_backend_absent": _Cause("Its program is not in this install", "reinstall Synth Code"),
    "plugin_uv_missing": _Cause("cannot find uv", f"install it from {_UV_ADDRESS}", _UV_ADDRESS),
    "plugin_integrity_failed": _Cause("Its files are not the ones shipped", "reinstall Synth Code"),
    "plugin_not_bundled": _Cause("Not in this build"),
    "edition_unavailable": _Cause("Not in this edition"),
    "registration_absent": _Cause("Codex is not connected here"),
    "plugin_cannot_disable": _Cause("Always on"),
    "plugin_not_removable": _Cause("Part of Synth Code", "e turns it off"),
    "plugin_config_invalid": _Cause("Its settings are not valid", "correct .synth/plugins.toml"),
    "plugin_manifest_missing": _Cause("No plugin.toml in this folder"),
    ACCESS_REVOKED: _Cause("Its access was removed", "turning it on asks again"),
    NOT_APPROVED: _Cause("Not approved yet", "turning it on asks"),
    "client_required": _Cause("No session is open"),
    "preview_stale": _Cause("It changed since it was shown", "open the change again"),
    "nothing_to_undo": _Cause("No earlier version"),
    "alpha_sign_in_required": _Cause("Sign in required", "/login"),
    "alpha_locked": _Cause("Closed to your organization", "/experimental request"),
    "alpha_approval_pending": _Cause("Asked for, not approved yet"),
    "alpha_revoked": _Cause("Access withdrawn from your organization"),
    "alpha_expired": _Cause("Access of your organization has ended", "/experimental request"),
    "alpha_policy_unreachable": _Cause("Synth did not answer", "open /plugins again"),
    "alpha_policy_not_offered": _Cause("This Synth server does not offer it"),
    "alpha_policy_refused": _Cause("Synth refused to say who may use it", "/login synth"),
    "alpha_policy_reply_invalid": _Cause("Synth sent an answer this version cannot read"),
    "alpha_policy_wrong_organization": _Cause("The answer was for another organization", "/login synth"),
    "alpha_policy_not_read": _Cause("Access not checked yet", "open /plugins again"),
    PackageErrorCode.UNSAFE_PATH: _Cause("It has a file outside its own folder"),
    PackageErrorCode.DIGEST_MISMATCH: _Cause("Its files changed since they were packed"),
    PackageErrorCode.BUNDLE_INVALID: _Cause("Not a plugin package"),
    PackageErrorCode.HOST_INCOMPATIBLE: _Cause("Made for another Synth Code version"),
    PackageErrorCode.DEPENDENCY_INCOMPATIBLE: _Cause("Needs another version of a plugin"),
    PackageErrorCode.RELEASE_REVOKED: _Cause("This release was withdrawn"),
    PackageErrorCode.PRIVATE_SDK_FORBIDDEN: _Cause("It uses code that plugins may not use"),
    PackageErrorCode.CAPABILITY_UNKNOWN: _Cause("It asks for access this version does not know"),
})


def blocker_text(reason: str | None, plugin_id: str) -> str:
    """A preview's `code` or `code: detail` as the page shows it."""
    code, _, detail = (reason or "plugin_unavailable").partition(":")
    detail = detail.strip()
    match code:
        case "no_matching_active_grant":
            return f"{plugin_id} has no access to revoke"
        case "dependency_missing":
            return f"Needs {detail} · install it first"
        case _ if code == NOT_INSTALLED:
            return f"Not installed · /plugins install .synth/plugins/{plugin_id}"
        case _ if code == NOT_SWITCHED_HERE:
            return _switched_at(plugin_id)
    known = _CAUSES.get(code)
    if known is None:
        known = _Cause(_sentence(refusal_words(code))) if code in REFUSAL_WORDS or not detail else None
    if known is None:
        return detail
    return f"{known.text()} · {detail}" if detail else known.text()


def cause_address(code: str) -> str | None:
    """The web address that the words of CODE name, so that an app can make it a link."""
    known = _CAUSES.get(code)
    return None if known is None else known.address


def _switched_at(plugin_id: str) -> str:
    server = plugin_id.removeprefix("mcp:")
    if server != plugin_id:
        return f"An MCP server · /mcp enable {server}, /mcp disable {server}"
    return "Not turned on or off here"


def refusal_code(error: Exception) -> str:
    if isinstance(error, (PluginsUiError, PluginRegistryError, BackendRefused)):
        return error.code
    return "plugin_files_unreadable" if isinstance(error, OSError) else "plugin_change_failed"


def refusal_line(error: Exception) -> str:
    """The one line under the list. It never names a class or a stage of this program."""
    match error:
        case PluginsUiError(code="mutation_blocked"):
            return f"Refused · {blocker_text(error.detail, '')}"
        case PluginsUiError() if error.code not in _CAUSES and error.code not in REFUSAL_WORDS:
            return _sentence(error.detail)
        case PluginsUiError() | PluginRegistryError() | BackendRefused():
            return f"Refused · {blocker_text(error.code, '')}"
        case OSError():
            return f"Files not readable · {error.strerror or 'try again'}"
        case _:
            return f"Not changed · {error}"


def _sentence(words: str) -> str:
    return words[:1].upper() + words[1:]
