"""The keys and sign-ins that Synth Code holds for a company, by name, and how one is removed (SUB-1548).

Nothing here reads, returns or shows a key. A key in the person's shell, in a file of another program or in a project
is not on the list. Authority: the person, who said yes to the removal of exactly this one.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Final

from .company_blocks import companies_at
from .edition import Feature, feature_available

if TYPE_CHECKING:
    from .key_store import KeyStore

__all__ = ("KEY_PAGES", "HeldKey", "HeldKeysUnreadable", "held")

# Where the person ends an old key and makes a new one. No program opens or asks these pages.
KEY_PAGES: Final = MappingProxyType({
    "openai": "https://platform.openai.com/api-keys",
    "anthropic": "https://platform.claude.com/settings/keys",
    "openrouter": "https://openrouter.ai/settings/keys",
    "morph": "https://morphllm.com/dashboard/api-keys",
})

_GLOBAL_SECRET_FILES: Final[MappingProxyType[str, tuple[tuple[str, str], ...]]] = MappingProxyType({
    "morph": (
        ("Morph API key (provider-secrets)", "morph.secret"),
        ("Morph API key (provider-secrets)", "morph.key"),
    ),
    "reflection": (
        ("Reflection AI API key (provider-secrets)", "reflection.key"),
        ("Reflection AI API key (provider-secrets)", "reflection.secret"),
    ),
})

_COMMAND_KEY_SERVICES: Final[MappingProxyType[str, tuple[tuple[str, str], ...]]] = MappingProxyType({
    "openai": (("OpenAI command key", "openai"),),
    "anthropic": (("Anthropic command key", "anthropic"),),
    "openrouter": (("OpenRouter command key", "openrouter"),),
    "reflection": (("Reflection AI command key", "reflection"),),
})


class HeldKeysUnreadable(ValueError):
    """What is stored cannot be read, so the list would not be whole."""


@dataclass(frozen=True, slots=True)
class HeldKey:
    name: str
    renew: str  # what the person does to have a new one
    remove: Callable[[], bool] | None = None  # says whether it is gone; None for one that another program holds


def held(company: str, *, key_store: KeyStore | None = None) -> tuple[HeldKey, ...]:
    """Every key and sign-in for COMPANY, an id of `route_trust`. Raises HeldKeysUnreadable."""
    return (
        *_sign_ins(company),
        *_provider_secret_files(company),
        *_command_keys(company, key_store),
        *(_notebook_keys(company) if feature_available(Feature.NOTEBOOK) else ()),
    )


def _sign_ins(company: str) -> Iterator[HeldKey]:
    if company == "synth":
        from .subscriptions import synth_signed_in

        if synth_signed_in():
            yield HeldKey("Synth sign-in", "Sign in again with /login synth", _sign_out_of_synth)
    if company == "openai":
        from . import codex_sub
        from .auth_session.profiles import external_codex_dir, synth_chatgpt_dir

        synth_dir = synth_chatgpt_dir()
        ext_dir = external_codex_dir()
        if (synth_dir / "auth.json").exists():
            yield HeldKey("ChatGPT sign-in", "Sign out of all devices in the settings at https://chatgpt.com, then use /login codex",
                          partial(codex_sub.logout, codex_dir=synth_dir))
        configured_home = (os.environ.get("CODEX_HOME") or "").strip()
        if configured_home:
            env_dir = Path(configured_home).expanduser()
            if (
                (env_dir / "auth.json").exists()
                and env_dir.resolve() not in {synth_dir.resolve(), ext_dir.resolve()}
            ):
                yield HeldKey("ChatGPT sign-in in CODEX_HOME", "Unset CODEX_HOME or run codex logout in that folder")
        if (ext_dir / "auth.json").exists():
            yield HeldKey("ChatGPT sign-in of the codex program", "Run codex logout, then codex login")


def _unlink_secret_file(path: Path) -> bool:
    if path.is_symlink():
        return False
    path.unlink(missing_ok=True)
    return not path.exists()


def _provider_secret_files(company: str) -> Iterator[HeldKey]:
    entries = _GLOBAL_SECRET_FILES.get(company, ())
    if not entries:
        return
    secrets_dir = Path.home() / ".synth-code" / "provider-secrets"
    page = KEY_PAGES.get(company)
    for label, filename in entries:
        path = secrets_dir / filename
        if path.exists() and not path.is_symlink():
            renew = f"End the old key and make a new one at {page}" if page else f"End the old key where {label} came from"
            yield HeldKey(label, renew, partial(_unlink_secret_file, path))


def _command_keys(company: str, key_store: KeyStore | None) -> Iterator[HeldKey]:
    if key_store is None:
        return
    from .key_store import StoreFailed

    page = KEY_PAGES.get(company)
    for label, service in _COMMAND_KEY_SERVICES.get(company, ()):
        try:
            present = key_store.holds(service)
        except StoreFailed as error:
            raise HeldKeysUnreadable(f"The stored command keys cannot be read · {service}") from error
        if present:
            renew = f"End the old key and make a new one at {page}" if page else f"End the old key where {label} came from"
            yield HeldKey(label, renew, partial(key_store.remove, service))


def _sign_out_of_synth() -> bool:
    from .account import lifecycle
    from .subscriptions import synth_signed_in

    lifecycle("logout")
    return not synth_signed_in()


def _owners() -> tuple[Path, ...]:
    """The private folders in which the notebook and the agents' accounts keep keys."""
    from .known_notebooks import notebook_places

    data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share").expanduser()
    places = (*notebook_places(Path.home(), os.environ).owners, data / "synth-code" / "notebook" / "state")
    return tuple(dict.fromkeys(place.resolve() for place in places if place.is_dir()))


def _notebook_keys(company: str) -> Iterator[HeldKey]:
    from .notebook_provider_registry import (
        ProviderRegistryError,
        delete_provider_secret,
        has_stored_key,
        is_loopback_url,
        list_providers,
    )

    for owner in _owners():
        try:
            profiles = [profile for profile in list_providers(owner) if has_stored_key(owner, profile.id)]
        except (ProviderRegistryError, OSError, ValueError) as error:
            raise HeldKeysUnreadable(f"The stored keys cannot be read · {owner}") from error
        for profile in profiles:
            if not is_loopback_url(profile.base_url) and any(
                cid == company for cid, _ in companies_at(profile.base_url)
            ):
                page = KEY_PAGES.get(company)
                renew = f"End the old key and make a new one at {page}" if page else f"End the old key where {profile.label} gave it to you"
                yield HeldKey(f"{profile.label} API key", renew,
                              lambda owner=owner, name=profile.id: bool(delete_provider_secret(owner, name)["secret_removed"]))
