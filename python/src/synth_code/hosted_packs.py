"""Packs that need a hosted service this build has no route to, and why each one refuses."""

from __future__ import annotations

from enum import StrEnum

from synth_code_plugins._sdk.backend_process import BackendRefused

from .edition import BUILD_EDITION, Edition

__all__ = ["WITHOUT_DATA", "HostedPack", "action_refusal", "data_refusal"]


class HostedPack(StrEnum):
    CLOUD_SWARMS = "cloud-swarms"
    REMOTE_COMPUTE = "remote-compute"
    SYNTH_INDEX = "synth-index"

    @property
    def label(self) -> str:
        return _LABELS[self]


_LABELS = {
    HostedPack.CLOUD_SWARMS: "Cloud Swarms",
    HostedPack.REMOTE_COMPUTE: "Remote Compute",
    HostedPack.SYNTH_INDEX: "Hosted Index",
}

# Their panel shows a saved run or search, and no part of this build saves one.
WITHOUT_DATA = frozenset({HostedPack.CLOUD_SWARMS, HostedPack.SYNTH_INDEX})


def action_refusal(pack: HostedPack, action: str, *, build: Edition = BUILD_EDITION) -> BackendRefused:
    """Why the pack's action cannot run here; no request leaves this machine."""
    if build is Edition.PUBLIC:
        return BackendRefused(
            "plugin_edition_unavailable", action, f"{pack.label} is not part of the public edition",
        )
    return BackendRefused(
        "hosted_action_unavailable", action, f"{pack.label} actions are not connected in this build",
        detail=f"{pack.label} is Alpha: a Synth admin must also approve your organization. Nothing was sent.",
    )


def data_refusal(pack: HostedPack) -> BackendRefused:
    """Why switching the pack on would show nothing."""
    return BackendRefused(
        "hosted_data_unavailable", "activate", f"Nothing in this build saves data for the {pack.label} panel",
        detail=f"{pack.label} cannot be switched on in this build.",
    )
