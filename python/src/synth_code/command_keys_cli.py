"""`synth-code command-keys`: the keys that a command may use without seeing them (SUB-1526).

Only a person at a terminal adds or removes one. No agent, tool or MCP client has this.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Final, TextIO

from .key_services import SERVICES, Service
from .key_store import KeyInvalid, KeyStore, StoreFailed, check_key

__all__ = ("KeysRefused", "run")

_USAGE: Final = "Usage: synth-code command-keys [add SERVICE|remove SERVICE]"
_COVERED: Final = (
    "A command uses one only when its card says so, and gets a stand-in in its place\n"
    "Your project's rule and your blocks hold for it too: /security and /leak\n"
    "Not covered: keys that a script, a panel, a connected tool or a command with the whole network gets in another way, "
    "SSH keys, database passwords, and `git` and `gh`\n"
    "A program that you start yourself, outside Synth Code, can ask the Keychain for these keys"
)


class KeysRefused(ValueError):
    """The keys do not change this way."""


def _service(name: str) -> Service:
    if (service := SERVICES.get(name.lower())) is None:
        raise KeysRefused(f"Unknown service · {name} · one of {', '.join(SERVICES)}")
    return service


def _listing(store: KeyStore) -> str:
    rows = [f"  {service.id} · {'kept in the Keychain' if store.holds(service.id) else 'none'}" for service in SERVICES.values()]
    return "\n".join(("Keys that commands may use", *rows, _COVERED))


def run(words: list[str], store: KeyStore, answers: TextIO, shown: TextIO, ask: Callable[[str], str]) -> None:
    """ASK reads a line that is not shown. Raises KeysRefused."""
    try:
        if not words:
            shown.write(f"{_listing(store)}\n")
            return
        if len(words) != 2 or words[0] not in ("add", "remove"):
            raise KeysRefused(_USAGE)
        service = _service(words[1])
        if not (answers.isatty() and shown.isatty()):
            raise KeysRefused("Change a key in a terminal")
        if words[0] == "remove":
            gone = store.remove(service.id)
            shown.write(f"{f'Removed. No command uses your {service.name} key from the next request on' if gone else 'No such key'}\n"
                        f"To end the key itself, revoke it at {service.name}\n")
            return
        store.put(service.id, check_key(ask(f"{service.name} key (not shown): ").strip()))
        shown.write(f"Kept in the Keychain · {service.name}\nTake it away with synth-code command-keys remove {service.id}\n")
    except (KeyInvalid, StoreFailed) as error:
        raise KeysRefused(str(error)) from None
