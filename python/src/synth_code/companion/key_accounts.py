"""The accounts that a stored key opens, for the app: their rows, and the person's own act of connecting one.

Actor: the person at the app, over the pipe that only the app holds; a viewer is refused. The key travels one
way: an answer, a refusal and a frame name the state and never the key.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import Any

from pydantic import Field, ValidationError

from .. import subscriptions
from ..agent_accounts import AgentAccount, key_accounts
from .storage import Closed

__all__ = ("KeyAccountAct", "act", "local_state", "rows")


class KeyAccountAct(StrEnum):
    CONNECT = "connect"
    DISCONNECT = "disconnect"


class _Request(Closed):
    provider: str
    act: KeyAccountAct = Field(strict=False)
    key: str | None = None  # None connects with the key that is stored already


def _row(account: AgentAccount) -> dict[str, object]:
    from ..notebook_agent_keys import AgentUse, agent_use

    stored = AgentUse.OFF, AgentUse.ELSEWHERE, AgentUse.PERMISSION_UNREADABLE
    use, state = agent_use(account), subscriptions.key_account(account).state
    return {"provider": account.wire, "provider_id": account.provider, "label": account.label, "state": state,
            "connected": use is AgentUse.ON, "saved": use in stored}


def rows() -> list[dict[str, object]]:
    """Every key account with its state. Reads files only."""
    return [_row(account) for account in key_accounts()]


def local_state(supported: Mapping[str, object]) -> dict[str, object] | None:
    """The switch is an owner's choice, independent of the engine being reachable."""
    from .. import on_device

    offered = supported.get(on_device.PROVIDER_ID)
    if not isinstance(offered, (list, tuple)):
        return None
    # An older runtime may still advertise draft weights as a separate chat model.
    models = [model for model in on_device.MODELS if model in offered]
    return {"on": subscriptions.on_device_on(), "models": models} if models else None


def act(client: Any, arguments: Mapping[str, object]) -> dict[str, object]:
    """Connect or disconnect one account. A refusal is a code, and the place of a key that is in the way."""
    if getattr(client, "viewer", None) is not None:
        raise ValueError("desktop_owner_required")
    try:
        request = _Request.model_validate(arguments)
    except ValidationError:  # its text repeats what was sent
        raise ValueError("invalid_arguments") from None
    if request.provider == "on-device":
        if "key" in arguments:
            raise ValueError("invalid_arguments")
        from .. import on_device

        enabled = on_device.switch(request.act is KeyAccountAct.CONNECT)
        if enabled:
            on_device.ensure_engine_started()
        return {"on_device": {"on": enabled, "models": list(on_device.MODELS)}}
    account = next((found for found in key_accounts() if found.wire == request.provider), None)
    if account is None:
        raise ValueError("provider_unavailable")
    from ..notebook_agent_keys import AgentKeyRefused, connect, granted_in, switch_off
    from ..notebook_provider_registry import ProviderRegistryError

    ended: list[str] = []
    try:
        if request.act is KeyAccountAct.CONNECT:
            connect(account, request.key)
        else:
            ended = granted_in(account.key)
            switch_off(account)
    except AgentKeyRefused as refused:
        raise ValueError(" · ".join(filter(None, (refused.code, refused.place)))) from None
    except ProviderRegistryError as refused:
        raise ValueError(refused.code) from None
    return {"key_accounts": rows(), "ended": ended}
