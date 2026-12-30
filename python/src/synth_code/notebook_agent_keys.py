"""Which stored provider keys a person has switched on for agents, and the key itself for a model step.

Actor: the person, in the app's provider screen or with `/login` in the terminal; no agent tool leads here and
an agent's command cannot open the owner's folder. Operation: switch on, switch off, read. Resource: the key in
the owner's private folder (0600). Authority: a grant in the person's one file of grants (`notebook_key_folders`), for
this key in this folder at this address only. Without one there is no use, and each model step reads it again.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from .agent_accounts import AgentAccount, key_accounts
from .notebook_key_folders import (
    _grants_path,
    allow_use,
    allowed,
    carried_from,
    end_every_use,
    folder_in_force,
    folder_to_read,
    granted_in,
    grants_are_readable,
    is_linked,
    key_folders,
    old_word,
    put_key,
    shown,
    take_over,
    use_had_ended,
)
from .notebook_provider_registry import (
    _MAX_PROVIDERS,
    KEY_ADDRESS_UNKNOWN,
    KEY_ELSEWHERE,
    PROVIDER_PRESETS,
    ProviderProfile,
    ProviderRegistryError,
    _holds_key,
    _key_address,
    _key_place,
    _make_room,
    _owner_lock,
    _read_private_file,
    _read_store,
    _secret_file_path,
    _validate_profile,
    _write_store_verified,
    checked_secret,
)
from .notebook_runtime import RuntimeConfigError, ensure_private_dir

__all__ = ("AgentKey", "AgentKeyRefused", "AgentUse", "agent_key", "agent_use", "any_connected", "connect", "found_in",
           "granted_in", "switch_off", "switch_on")


class AgentUse(StrEnum):
    """Whether agents may use a provider's stored key. Only ON is an account."""

    ON = "on"
    OFF = "off"
    NO_KEY = "no_key"
    ELSEWHERE = "elsewhere"  # no key here, and one in another folder of the person (`found_in`)
    DISABLED = "disabled"
    OTHER_ADDRESS = "other_address"  # the key was given for another address than the account's
    UNKNOWN_ADDRESS = "unknown_address"  # nothing says which address it was given for
    PERMISSION_UNREADABLE = "permission_unreadable"  # the file of the grants
    UNREADABLE = "unreadable"  # a file or folder that others can read or change, or a damaged one


class AgentKeyRefused(ValueError):
    """The key cannot be used by agents now. Names the state, never the key."""

    def __init__(self, account: AgentAccount, use: AgentUse, place: str = "") -> None:
        self.use, self.code, self.place = use, f"agent_key_{use}", place
        super().__init__(f"{self.code}: {account.label}" + (f" · delete its key in {place} first" if place else ""))


@dataclass(frozen=True, slots=True, repr=False)
class AgentKey:
    """A key for one address. Its text never shows the key."""

    secret: str
    digest: str
    place: tuple[object, ...] = ()  # where it is sent, and how

    def __repr__(self) -> str:
        return "AgentKey(…)"


def _old_record(account: AgentAccount, key: AgentKey) -> dict[str, str]:
    """The word of an earlier version for this key."""
    return {"schema": "synth.agent-key-use.v1", "provider": account.provider, "origin": account.origin,
            "key_sha256": key.digest}


def _profile(store: Mapping[str, object], account: AgentAccount) -> ProviderProfile | None:
    providers = store["providers"]
    if not isinstance(providers, Mapping) or account.key not in providers:
        return None
    return _validate_profile(providers[account.key])


def _record(store: Mapping[str, object], account: AgentAccount) -> object:
    providers = store["providers"]
    return providers.get(account.key) if isinstance(providers, Mapping) else None


def _preset(account: AgentAccount) -> ProviderProfile:
    return _validate_profile(PROVIDER_PRESETS[account.key], preset_name=account.key)


def _stored(owner: Path, account: AgentAccount, store: Mapping[str, object]) -> AgentKey | AgentUse:
    """The stored key for the account's own address, or why there is none."""
    profile = _profile(store, account)
    if profile is not None and not profile.enabled:
        return AgentUse.DISABLED
    if profile is not None and profile.base_url != account.origin:
        return AgentUse.OTHER_ADDRESS
    if is_linked(owner):
        return AgentUse.NO_KEY if profile is None else AgentUse.UNREADABLE
    text, fault = _read_private_file(_secret_file_path(owner, account.key))
    if fault not in (None, "missing"):
        return AgentUse.UNREADABLE
    secret = (text or "").strip()
    if not secret:
        return AgentUse.NO_KEY
    place = _key_address(owner, account.key, _record(store, account), secret)
    if place is None:
        return AgentUse.UNKNOWN_ADDRESS
    if place != _key_place((profile or _preset(account)).to_dict()):
        return AgentUse.OTHER_ADDRESS
    if profile is None:
        return AgentUse.NO_KEY  # The person removed the provider. Its key was kept.
    return AgentKey(secret, hashlib.sha256(secret.encode()).hexdigest(), tuple(place))


def _state(owner: Path, account: AgentAccount) -> AgentKey | AgentUse:
    """The key in OWNER, switched on or not, or why there is none."""
    if not os.path.lexists(owner):
        return AgentUse.NO_KEY
    try:
        with _owner_lock(ensure_private_dir(owner, create=False), exclusive=False) as directory:
            return _stored(owner, account, _read_store(directory))
    except (RuntimeConfigError, ProviderRegistryError, OSError):
        # The folder is not private or cannot be opened, or its records are damaged: no answer from it is an account.
        return AgentUse.UNREADABLE


def _found(account: AgentAccount, place: Path) -> tuple[Path, AgentKey] | None:
    """The key in another folder that Synth Code knows of. Nothing uses it until the person connects it.

    None if PLACE holds a key itself, one that is not used now: a copy would take its place.
    """
    if _holds_key(place, account.key):
        return None
    states = ((folder, _state(folder, account)) for folder in key_folders(place) if folder != place)
    return next(((folder, state) for folder, state in states if isinstance(state, AgentKey)), None)


def _take_over() -> None:
    """The permissions that an earlier version kept beside the keys, from the folder in force alone, or from the one
    whose key is carried there. The first look decides, also when it finds none.
    """
    if os.path.lexists(_grants_path()):
        return
    found = []
    for account in key_accounts():
        owner = carried_from(account.key) or folder_in_force()
        word, key = old_word(owner, account.key), _state(owner, account)
        text, _ = _read_private_file(word)
        with suppress(ValueError, RecursionError):
            if (isinstance(key, AgentKey) and json.loads(text or "") == _old_record(account, key)
                    and not use_had_ended(owner, account.key)):
                found.append((owner, account.key, key.place, key.secret))
    with suppress(ProviderRegistryError):  # Not written: no permission, and the person switches it on.
        take_over(found)


def _place_for(account: AgentAccount, owner: Path | None) -> Path:
    """The folder whose key is read: OWNER, or the one in force. What an earlier folder held is there by then."""
    _take_over()
    return folder_to_read(account.key, owner)


def _find(account: AgentAccount, owner: Path | None) -> AgentKey | AgentUse:
    place = _place_for(account, owner)
    found = _state(place, account)
    if found is AgentUse.NO_KEY and _found(account, place):
        return AgentUse.ELSEWHERE
    if isinstance(found, AgentUse):
        return found
    if not grants_are_readable():
        return AgentUse.PERMISSION_UNREADABLE
    return found if allowed(place, account.key, found.place, found.secret) else AgentUse.OFF


def agent_use(account: AgentAccount, owner: Path | None = None) -> AgentUse:
    """The state that a screen shows. Says nothing about the key."""
    found = _find(account, owner)
    return AgentUse.ON if isinstance(found, AgentKey) else found


def found_in(account: AgentAccount, owner: Path | None = None) -> str:
    """The other place that holds a key, for the state ELSEWHERE."""
    found = _found(account, owner or folder_in_force())
    return shown(found[0]) if found else ""


def any_connected(owner: Path | None = None) -> bool:
    """Whether a key in OWNER is an account: stored for its own address, and switched on by the person."""
    return any(agent_use(account, owner) is AgentUse.ON for account in key_accounts())


def agent_key(account: AgentAccount, owner: Path | None = None) -> AgentKey:
    """The key for `account.origin`, and for no other address. Raises `AgentKeyRefused`."""
    found = _find(account, owner)
    if isinstance(found, AgentUse):
        raise AgentKeyRefused(account, found)
    return found


def switch_on(owner: Path, account: AgentAccount) -> AgentUse:
    """The person lets agents use the key that is stored in OWNER."""
    _place_for(account, owner)
    with _owner_lock(owner, exclusive=True) as directory:
        found = _stored(owner, account, _read_store(directory))
        if isinstance(found, AgentUse):
            raise AgentKeyRefused(account, found)
        allow_use(owner, account.key, found.place, found.secret)
    return agent_use(account, owner)


def switch_off(account: AgentAccount, owner: Path | None = None) -> AgentUse:
    """The person ends it, for the keys in every folder. They stay there; the next model step finds no account."""
    _take_over()
    end_every_use(account.key)
    return agent_use(account, owner)


def connect(account: AgentAccount, secret: str | None, owner: Path | None = None) -> AgentUse:
    """`/login KEY`: store SECRET for the account's address and switch it on. None: the key that is stored, or else a
    copy of the one that was found in another folder, which stays as it is."""
    place = _place_for(account, owner)
    if secret is None:
        state = _state(place, account)
        if state is AgentUse.NO_KEY and (found := _found(account, place)):
            secret = found[1].secret
        elif isinstance(state, AgentUse):
            raise AgentKeyRefused(account, state)
    if secret is not None:
        checked_secret(secret)
        _store(ensure_private_dir(place), account, secret)
    return switch_on(place, account)


def _store(owner: Path, account: AgentAccount, secret: str) -> None:
    """The person's new key, with the record of its account where that is missing, unreadable, or for no key."""
    profile = _preset(account)
    with _owner_lock(owner, exclusive=True) as directory:
        store = _read_store(directory)
        records = store["providers"]
        stored, record = records.get(account.key), None
        if account.key not in records and len(records) >= _MAX_PROVIDERS:
            raise ProviderRegistryError("provider_limit_reached", "maximum configured providers reached")
        with suppress(ProviderRegistryError):
            record = _profile(store, account)
        if _read_private_file(_secret_file_path(owner, account.key))[1] not in (None, "missing"):
            raise ProviderRegistryError("stored_key_unreadable", f"{account.key}: its stored key was kept")
        if record is not None and record.enabled and record.base_url == account.origin:
            profile = record
        try:
            _make_room(owner, profile, stored)
        except ProviderRegistryError as error:
            uses = {KEY_ELSEWHERE: AgentUse.OTHER_ADDRESS, KEY_ADDRESS_UNKNOWN: AgentUse.UNKNOWN_ADDRESS}
            if error.code not in uses:
                raise
            raise AgentKeyRefused(account, uses[error.code], shown(owner)) from error

        def write_record() -> None:
            records[account.key] = profile.to_dict()
            if isinstance(store.get("confirmed_keys"), dict) and profile is not record:
                store["confirmed_keys"].pop(account.key, None)
            _write_store_verified(directory, store)

        put_key(owner, account.key, checked_secret(secret) + b"\n", _key_place(profile.to_dict()) or (), write_record)
