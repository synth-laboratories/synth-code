"""Tie a local GEPA launch to the activation that preceded the owner-approved request."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

from synth_code_plugins._sdk.backend_process import BackendRefused


def _refuse(reason):
    raise BackendRefused("plugin_approval_invalid", "launch", reason)


@dataclass(frozen=True)
class LaunchFence:
    effect: str
    operation: str
    setting: str
    digest: str
    permissions: tuple[str, ...]
    intent: dict

    def check(self, client, envs: Path):
        from synth_code import plugin_commands
        from synth_code.history import events
        from synth_code.research_actions import verify_dispatch

        approved, dispatch = verify_dispatch(client, self.effect, self.operation)
        if approved != self.intent or dispatch != self.operation:
            _refuse("launch_intent_changed")
        committed = plugin_commands._committed(client, "hillclimb")
        if not committed or committed[-1] != self.setting:
            _refuse("activation_changed")
        setting = plugin_commands._setting(client, "hillclimb", self.setting)
        if json.loads(setting["content"]) != {"pack": "hillclimb", "enabled": True, "digest": self.digest}:
            _refuse("activation_changed")
        before = proposed = None
        for event in events(client):
            data = event["payload"]
            if data.get("effect") == self.setting and (
                event["kind"] == "effect.succeeded"
                or event["kind"] == "effect.reconciled" and data.get("result") == "succeeded"
            ):
                before = event["seq"]
            if data.get("effect") == self.effect and event["kind"] == "effect.proposed":
                proposed = event["seq"]
        if not before or not proposed or before >= proposed:
            _refuse("proposal_predates_activation")
        backend = plugin_commands.bundled_backend("hillclimb")
        if (backend.digest != self.digest
                or tuple(sorted(p.value for p in backend.manifest.permissions)) != self.permissions
                or not plugin_commands.verified_environment(backend, envs)):
            _refuse("permissions_or_environment_changed")
        # Observe disable/undo during the potentially slow environment verification.
        if plugin_commands._committed(client, "hillclimb") != committed:
            _refuse("activation_changed")

    def claim(self, claims: Path):
        """Claim before the first possible paid effect. Never authorize a second mint after a crash."""
        claims.mkdir(mode=0o700, parents=True, exist_ok=True)
        marker = claims / self.effect
        try:
            marker.touch(mode=0o600, exist_ok=False)
        except FileExistsError as error:
            raise BackendRefused("plugin_call_in_doubt", "dispatch", "effect_already_claimed") from error
        fd = os.open(claims, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
