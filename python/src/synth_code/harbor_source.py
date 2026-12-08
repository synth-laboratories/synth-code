"""Follow Harbor jobs through the owning run's trusted plugin dispatcher."""

from __future__ import annotations

import json
import re
import time
from hashlib import sha256

from synth_code_plugins._sdk.backend_process import BackendRefused
from synth_code_plugins._sdk.contracts import Health

from . import plugin_commands
from .client import bound_workspace
from .harbor_runtime_projection import project_runtime_board
from .limits import LIMITS

JOB_REFERENCE = "harbor-job:"
_JOB = re.compile(r"[a-f0-9]{32}")
_TERMINAL = frozenset({"succeeded", "failed", "cancelled"})
_REPLY_FIELDS = {
    "reattach": {"job", "state", "counts"},
    "follow": {"job", "rollouts", "counts"},
}
_SNAPSHOT_ATTEMPTS = LIMITS.harbor_source_snapshot_attempts


def live_feed(client, endpoint: str):
    """Prepare a trusted publisher callback after confirming job ownership."""
    job = endpoint.removeprefix(JOB_REFERENCE)
    if not _JOB.fullmatch(job):
        raise BackendRefused(
            "harbor_job_reference_invalid", "source", "expected_32_lowercase_hex"
        )
    if client.viewer is not None:
        raise BackendRefused("plugin_not_allowed", "source", "owner_required")
    try:
        workspace = bound_workspace(client)
    except (KeyError, TypeError) as error:
        raise BackendRefused(
            "harbor_source_unbound", "source", "original_workspace_required"
        ) from error
    if not workspace.is_absolute():
        raise BackendRefused(
            "harbor_source_unbound", "source", "original_workspace_required"
        )

    arguments = json.dumps({"job": job})

    def read(verb):
        reply = plugin_commands.run(
            client,
            workspace,
            plugin_action="call",
            pack="harbor",
            verb=verb,
            arguments=arguments,
        )
        if (
            not isinstance(reply, dict)
            or reply.keys() != _REPLY_FIELDS[verb]
            or reply["job"] != job
            or not isinstance(reply["counts"], dict)
        ):
            raise BackendRefused(
                "runtime_reply_invalid", "source", "unbound_harbor_job_receipt"
            )
        return reply

    def snapshot():
        # Separate service reads can straddle a transition. Only publish a
        # coherent observation, and never wait indefinitely for agreement.
        for _ in range(_SNAPSHOT_ATTEMPTS):
            state = read("reattach")
            rollouts = read("follow")
            counts = state["counts"]
            if counts == rollouts["counts"] and (
                state["state"] not in _TERMINAL
                or (counts.get("running") == 0 and counts.get("pending") == 0)
            ):
                return project_runtime_board(state, rollouts)
        raise BackendRefused(
            "harbor_source_counts_mismatch", "source", "inconsistent_runtime_snapshot"
        )

    initial = snapshot()

    def follow(source, _endpoint):
        source.bind_job(job, {"harbor_job_id": job})
        source.health(Health.CONNECTED)
        payload, previous = initial, None
        while True:
            if payload != previous:
                retained = source.gateway.send(
                    "source.snapshot", source=source.identity
                )
                latest = retained.get("facts", {}).get("state", {}).get("fact", {})
                if latest.get("payload") != payload:
                    encoded = json.dumps(
                        [latest.get("id"), payload], sort_keys=True
                    ).encode()
                    source.fact(
                        f"{source.job_key}-{sha256(encoded).hexdigest()[:32]}", payload
                    )
                source.update(payload)
                previous = payload
            if payload["status"] in _TERMINAL:
                return
            time.sleep(1)
            payload = snapshot()

    return follow
