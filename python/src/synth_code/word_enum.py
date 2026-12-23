"""A closed set whose members are named by the words a person reads."""

from __future__ import annotations

from enum import StrEnum

__all__ = ["WordEnum"]


class WordEnum(StrEnum):
    """The value is the text on the screen, so it holds no code; every other enum needs a words table."""

    @property
    def words(self) -> str:
        return self.value
