"""Ask the runtime for its model list (SUB-613, SUB-614).

The runtime keeps the list and is the only one that fetches it; a client asks and shows the reply.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace

from .client import Client
from .model_catalog import MAX_PAGE_LIMIT, CatalogScope, ModelListRequest, ModelListResponse
from .model_list_view import picker_details

__all__ = ["initial_model", "kept_models", "read", "refresh", "selectable_models"]


def read(client: Client, provider: str, *, refresh: bool = False) -> ModelListResponse:
    """The whole list for `provider`. `refresh` has the runtime ask the provider first."""
    request = ModelListRequest(scope=CatalogScope(provider=provider), limit=MAX_PAGE_LIMIT, refresh=refresh)
    first = page = ModelListResponse.from_payload(client.send(request.OP, **request.to_payload()))
    models = list(first.models)
    while page.next_cursor is not None:
        request = replace(request, cursor=page.next_cursor, refresh=False)
        page = ModelListResponse.from_payload(client.send(request.OP, **request.to_payload()))
        models += page.models
    return replace(first, models=tuple(models), next_cursor=None)


def refresh(client: Client, provider: str) -> ModelListResponse:
    """A fresh list, or the one the runtime keeps with the reason in `fault`."""
    listed = read(client, provider, refresh=True)
    client.ensure_model_picker(snapshot=client.send("snapshot"))
    return listed


def kept_models(
    client: Client, provider: str, workspace: str | None = None, reported: list[str] | None = None
) -> Mapping[str, Mapping[str, object]]:
    """The same rows from the list the runtime has now, without asking the provider."""
    return picker_details(read(client, provider))


def initial_model(client: Client, provider: str, wanted: str | None) -> str | None:
    """`wanted`, or the provider's default, when the account can use it now.

    The provider is asked only when the kept list does not offer it.
    """
    for rows in (kept_models, selectable_models):
        offered = [model for model, row in rows(client, provider).items() if row["selectable"]]
        if wanted is None and offered:
            return offered[0]
        if wanted in offered:
            return wanted
    return None


def selectable_models(
    client: Client, provider: str, workspace: str | None = None, reported: list[str] | None = None
) -> Mapping[str, Mapping[str, object]]:
    """Rows for the terminal's `/model`, after a refresh."""
    return picker_details(refresh(client, provider))
