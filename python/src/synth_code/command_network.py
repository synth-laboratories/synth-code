"""What one command may reach: nothing, the listed sites, or everything (SUB-1525).

The card of a command names one of the three. A project's rule says how far any command of it may go, and
:func:`refusal` is where the two meet: the launcher asks it before a command starts.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Final

__all__ = ("CommandNetwork", "Reach", "refusal")


class CommandNetwork(StrEnum):
    """The network of one command, as its card says it (`Network` in src/command_run.rs)."""

    OFF = "off"
    LISTED = "listed"  # only the listed sites, through the proxy (`egress_proxy`)
    ON = "on"

    @property
    def words(self) -> str:
        return _WORDS[self]


_WORDS: Final = {CommandNetwork.OFF: "Network off", CommandNetwork.LISTED: "Network: listed sites only",
                 CommandNetwork.ON: "Network on"}


class Reach(StrEnum):
    """What a project's rule lets its commands reach."""

    LISTED = "listed"  # listed sites; the whole network with a person's yes on the card
    ASK = "ask"  # nothing without a person's yes on the card
    NONE = "none"  # nothing, whatever a card says


def refusal(asked: CommandNetwork, reach: Reach, *, person: bool) -> str | None:
    """Why a command that ASKED for a network does not start under the project's REACH, or None.

    PERSON: a person approved this one card, not a standing approval or an automatic one.
    """
    if asked is CommandNetwork.OFF:
        return None
    if reach is Reach.NONE:
        return "This project's rule keeps the network off for every command"
    if person or (reach is Reach.LISTED and asked is CommandNetwork.LISTED):
        return None
    return "This project's rule asks you before a command uses this network"
