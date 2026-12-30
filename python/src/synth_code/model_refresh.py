"""Ask the runtime for its model list (SUB-613, SUB-614).

The runtime keeps the list and is the only one that fetches it; a client asks and shows the reply.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from .client import Client
from .model_list_view import picker_details
from .model_routes import CHATGPT, provider_routes

if TYPE_CHECKING:
    from .model_catalog import ModelListResponse

__all__ = ["initial_model", "initial_selection", "kept_models", "read", "refresh", "revision", "selectable_models", "unasked"]


def __getattr__(name: str) -> Any:
    """Preserve attribute access to deferred model_catalog symbols without eager attach imports."""
    if name in {"MAX_PAGE_LIMIT", "CatalogOrigin", "CatalogScope", "ModelListRequest", "ModelListResponse"}:
        from . import model_catalog

        return getattr(model_catalog, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def read(client: Client, provider: str, *, refresh: bool = False) -> ModelListResponse:
    """The whole list for `provider`. `refresh` has the runtime ask the provider first."""
    from .model_catalog import (
        MAX_PAGE_LIMIT,
        CatalogScope,
        ModelCatalogError,
        ModelCatalogErrorCode,
        ModelListRequest,
        ModelListResponse,
    )

    request = ModelListRequest(scope=CatalogScope(provider=provider), limit=MAX_PAGE_LIMIT, refresh=refresh)
    first = page = ModelListResponse.from_payload(client.send(request.OP, **request.to_payload()))
    # The runtime supplies the session and an optional account. Pin both from its first reply.
    models = []
    seen: set[str] = set()
    while True:
        if page.scope.provider != provider or page.scope != first.scope:
            raise ModelCatalogError(ModelCatalogErrorCode.INVALID_VALUE, "scope", "model list scope changed")
        if page.revision != first.revision or page.total_count != first.total_count:
            raise ModelCatalogError(ModelCatalogErrorCode.REVISION_MISMATCH, "revision", "model list changed")
        if page.origin != first.origin or page.fault != first.fault:
            raise ModelCatalogError(ModelCatalogErrorCode.INVALID_VALUE, "origin", "model list status changed")
        if any(entry.identity.provider_id != provider for entry in page.models):
            raise ModelCatalogError(ModelCatalogErrorCode.INVALID_VALUE, "models", "unexpected model provider")
        models.extend(page.models)
        cursor = page.next_cursor
        if cursor is None:
            if len(models) != first.total_count:
                raise ModelCatalogError(ModelCatalogErrorCode.INVALID_VALUE, "total_count", "incomplete model list")
            break
        if not page.models or len(models) >= first.total_count or cursor in seen:
            raise ModelCatalogError(ModelCatalogErrorCode.INVALID_CURSOR, "next_cursor", "model list did not advance")
        seen.add(cursor)
        request = replace(request, cursor=cursor, refresh=False)
        page = ModelListResponse.from_payload(client.send(request.OP, **request.to_payload()))
    return replace(first, models=tuple(models), next_cursor=None)


def revision(client: Client, provider: str) -> str:
    """Names the lists the runtime has now. It changes with any of them."""
    from .model_catalog import CatalogScope, ModelListRequest, ModelListResponse

    request = ModelListRequest(scope=CatalogScope(provider=provider), limit=1)
    return ModelListResponse.from_payload(client.send(request.OP, **request.to_payload())).revision


def unasked(client: Client, provider: str) -> bool:
    """Whether the runtime shows its built-in list, because the provider never gave this thread one."""
    from .model_catalog import CatalogOrigin, CatalogScope, ModelListRequest, ModelListResponse

    request = ModelListRequest(scope=CatalogScope(provider=provider), limit=1)
    return ModelListResponse.from_payload(client.send(request.OP, **request.to_payload())).origin is CatalogOrigin.BUNDLED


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
    """A selectable model, with one refresh if the kept list lacks it."""
    selection = initial_selection(client, provider, wanted, None)
    return selection[0] if selection else None


def initial_selection(
    client: Client, provider: str, wanted: str | None, effort: str | None,
) -> tuple[str, str | None] | None:
    """Codex defaults come from the route. Account list order never chooses its model."""
    if provider == CHATGPT:
        route = provider_routes(CHATGPT)
        if route is None:
            return None
        if wanted is None:
            wanted = route.default_model
        if effort is None and wanted == route.default_model:
            if route.efforts.default is None:
                return None
            effort = route.efforts.default.value
    for rows in (kept_models, selectable_models):
        for model, row in rows(client, provider).items():
            if not row["selectable"] or (wanted is not None and model != wanted):
                continue
            if provider == CHATGPT and effort is not None and effort not in row["efforts"]:
                continue
            return model, effort
    return None


def selectable_models(
    client: Client, provider: str, workspace: str | None = None, reported: list[str] | None = None
) -> Mapping[str, Mapping[str, object]]:
    """Rows for the terminal's `/model`, after a refresh."""
    return picker_details(refresh(client, provider))
