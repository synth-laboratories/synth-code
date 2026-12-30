"""Where a machine path ends when its folders have spaces in their names.

A path without quotes and the prose behind it look alike. The path goes on only where the text shows it: a closing quote or
bracket, a file ending, a folder name before a separator, or names up to the end of the line. In doubt the prose stays.
"""

from __future__ import annotations

import re

from .limits import LIMITS

__all__ = ["path_end"]

_CLOSED = {
    '"': re.compile(r'[^"\n]*"'), "'": re.compile(r"[^'\n]*'"), "`": re.compile(r"[^`\n]*`"),
    "<": re.compile(r"[^<>\n]*>"), "(": re.compile(r"[^()\[\]\"',;<>{}\n]*\)"),
    "[": re.compile(r"[^()\[\]\"',;<>{}\n]*\]"), "{": re.compile(r"[^()\[\]\"',;<>{}\n]*\}"),
}
_BRACKETS = frozenset("([{")
_NEXT_WORD = re.compile(r" (?P<word>(?:\([^()\s]+\)|[\w&])[^\s\"'<>()\[\]{},;$=|*`]*)")
_LINE_ENDS = re.compile(r"[.:!?]?(?:[\r\n\"'<>)\]}`]|\Z)")
_FILE = re.compile(r".*\w\.[A-Za-z][A-Za-z0-9]{0,4}", re.DOTALL)
_SEPARATOR = re.compile(r"[/\\]")
_HOME_FOLDER = re.compile(r"(?i)(?:/|[A-Z]:[/\\]+)(?:Users|home)[/\\]+[^/\\]+")
_STOPS = ".:!?"
# Small words inside a person's or a folder's name.
_IN_NAMES = frozenset("al bin da de del den der di du la le of ten ter van von & -".split())
_PROSE = frozenset(
    "a about after also an and are as at be because been before but by can contains did do does each for from gives had has "
    "have he her here his holds how i if in into is it its keeps like may more must no not now on once only or our out "
    "over read reads run runs same see she should shows since so than that the their then there they this to under until use "
    "used uses using via was we were what when where which while who why will with without write writes you your".split()
)


def path_end(text: str, start: int, end: int) -> int:
    """The end of the path at START, whose part without spaces ends at END."""
    opener = text[start - 1:start]
    if (closed := _CLOSED.get(opener)) and opener not in _BRACKETS and (found := closed.match(text, start)):
        return start + len(found[0][:-1].rstrip("\\"))
    if text[end - 1:end] in _STOPS or _FILE.fullmatch(text, _last_name(text, start, end), end):
        return end
    if opener in _BRACKETS and closed and (found := closed.match(text, end)) and not _is_prose(found[0][:-1]):
        return found.end() - 1
    at_home = _HOME_FOLDER.fullmatch(text, start, end) is not None
    while (further := _one_step(text, end, at_home=at_home)) > end:
        end, at_home = further, False
    return end


def _last_name(text: str, start: int, end: int) -> int:
    return max(start, text.rfind("/", start, end) + 1, text.rfind("\\", start, end) + 1)


def _is_prose(words: str) -> bool:
    return any(_SEPARATOR.split(word, maxsplit=1)[0] in _PROSE for word in words.split())


def _is_name(word: str) -> bool:
    return not word.lstrip("(")[0].islower() or word in _IN_NAMES


def _one_step(text: str, end: int, *, at_home: bool) -> int:
    """The next place up to which the words behind END surely belong to the path, or END."""
    words: list[str] = []
    at = stop = end
    separated = 0
    while len(words) < LIMITS.notebook_path_words_max and (found := _NEXT_WORD.match(text, at)):
        word = found["word"].rstrip(_STOPS)
        if not word or _is_prose(word):
            break
        before_all_names = all(map(_is_name, words))
        words.append(word)
        at = found.end("word")
        stop = found.start("word") + len(word)
        pieces = _SEPARATOR.split(word, maxsplit=1)
        if len(pieces) > 1 and not separated and before_all_names and (_is_name(word) or (at_home and len(words) == 1)):
            separated = stop
        if _FILE.fullmatch(word):
            return stop
        if stop != at:
            break
    if separated:
        return separated
    if words and all(map(_is_name, words)) and _LINE_ENDS.match(text, stop):
        return stop
    if at_home and words and len(words[0]) > 1 and words[0][0].isupper() and not _is_prose(words[0].casefold()):
        return end + 1 + len(words[0])
    return end
