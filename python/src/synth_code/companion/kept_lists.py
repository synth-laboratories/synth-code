"""The model lists behind the frames of a thread. A frame asks for their revision and reads them only when it is new."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .. import model_refresh
from .picker_bridge import OtherProviders, other_providers

__all__ = ("KeptLists", "ListsKey", "kept_lists")


@dataclass(frozen=True, slots=True)
class ListsKey:
    """What the lists of a frame depend on. An account that signs in or out makes a new key at once."""

    run: str
    provider: str
    providers: tuple[str, ...]
    revision: str
    signed_out: frozenset[str]


@dataclass(frozen=True, slots=True)
class KeptLists:
    key: ListsKey
    details: Mapping[str, Mapping[str, Any]]
    others: OtherProviders


def kept_lists(
    client: Any, target: Mapping[str, Any], signed_out: frozenset[str], known: KeptLists | None,
) -> KeptLists:
    """KNOWN while it still holds. The revision is asked first, so a list that changes meanwhile is read again."""
    provider = str(target["provider"])
    key = ListsKey(client.run, provider, tuple(target.get("supported_by_provider", {})),
                   model_refresh.revision(client, provider), signed_out)
    if known is not None and known.key == key and known.others.complete:
        return known
    return KeptLists(key, model_refresh.kept_models(client, provider),
                     other_providers(client, target, signed_out, model_refresh.kept_models))
