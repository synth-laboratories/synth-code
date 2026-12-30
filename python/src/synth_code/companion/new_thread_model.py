"""The model a new thread will start with and the menu beside it, before there is a runtime to ask."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from .. import subscriptions
from ..core_accounts import signed_out_providers
from ..model_list_view import built_in_details
from ..model_routes import all_provider_routes, provider_routes
from ..profile_cli import resolve_initial_profile
from .picker_bridge import OtherProviders, build_picker_snapshot, option_rows
from .session_save_state import desktop_chatgpt_target
from .storage import Closed

__all__ = ("new_thread_model",)


class _NoArguments(Closed):
    pass


def new_thread_model(
    arguments: Mapping[str, object], workspace: Path | None = None, state: Path | None = None,
) -> dict[str, Any]:
    """The menu of a thread's first frame. It has no revision: there is nothing to change yet."""
    _NoArguments.model_validate(arguments)
    profile = subscriptions.starting_profile(resolve_initial_profile(workspace, state_dir=state))
    routes = provider_routes(profile["core"])
    if routes is None:
        raise ValueError("desktop_model_unavailable")
    signed_out = signed_out_providers()
    target: dict[str, Any] = {
        "role": "core", "provider": routes.id, "model": routes.default_model, "service_tier": "default",
        "supported_by_provider": {provider.id: list(provider.models) for provider in all_provider_routes()},
    }
    if routes.efforts.default is not None:
        target["effort"] = routes.efforts.default.value
    if routes.id not in signed_out:
        saved = desktop_chatgpt_target(workspace, routes.id)
        if saved is not None:
            target["model"], target["effort"] = saved
    details = built_in_details(routes)
    others = tuple(
        row for provider in all_provider_routes()
        if provider.id != routes.id
        and provider.id not in signed_out
        and (provider.id != "on-device" or subscriptions.on_device_on())
        and (provider.id != "reflection-subscription" or subscriptions.reflection_signed_in())
        for row in option_rows(provider.id, built_in_details(provider))
    )
    return build_picker_snapshot(
        SimpleNamespace(client=None), {"profile": profile}, target, "", details, list(details),
        provider_key=next((key for key, name in subscriptions.ROUTE_BINDINGS.items() if name == routes.id), None),
        signed_out=signed_out, others=OtherProviders(others),
        draft_choice=lambda provider: desktop_chatgpt_target(workspace, provider),
    )
