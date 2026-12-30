"""Offline search over approved files and local Forge and Rhodes records.

A search ranks passages and returns the best one from each document. It cannot
tell whether a passage answers the question, so each hit lists the words its
document lacks. `ask` can: a model the owner chose reads the passages and either
quotes the answer or says they do not state it. Only `ask` uses the network.

Every hit names an exact document digest. `open` reads the source again and
refuses when that digest no longer matches.
"""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

import core
from core import Workspace, check
from index_answer import answer, set_reader
from index_files import SUFFIXES, root_of
from index_labels import SHOWS_HELP, describe_excerpt
from index_limits import FILE_BYTES_MAX, OPEN_CHARS, QUERY_CHARS_MAX, RESULTS_MAX
from index_search import rank
from index_store import (
    Kind,
    Original,
    Refusal,
    found_lines,
    prepare,
    read_original,
    reconcile,
    report,
)
from index_text import moved_to, terms

__all__ = ["OPS", "execute"]

# Agents read these over MCP to choose a tool, so each says what its result means.
OPS = {
    "add": "Grant a file or folder for local search",
    "remove": "Withdraw a granted path",
    "list": (
        "List the files and folders the owner approved for search. An empty list means none "
        "is approved, and only the owner can add one."
    ),
    "search": (
        "Find passages that share words with a question. Works offline and costs nothing. "
        f"{SHOWS_HELP} "
        f"Returns the best passage of up to {RESULTS_MAX} documents, best first. A hit does not "
        "prove that its passage answers the question: `missing` lists question words the document "
        "lacks, and `weak` marks a document that shares only a few of them. `excerpt` is "
        "shortened and marks matches with [ ], so read the passage with index_open before you "
        "quote it. If the results do not state the answer, search again with 3 to 5 short "
        "searches in the words a technical report would use before you say that nothing is "
        "known. An empty list only means that the words did not match. Check index_list in case "
        "nothing is approved."
    ),
    "ask": (
        "Have the model the owner chose read approved passages and answer a question. This sends "
        "the passages to its provider, may use paid tokens and can take minutes. Use index_search "
        "when you can read them yourself. `outcome` is `answered`, with word-for-word quotes in "
        "`evidence`; `no_answer`, when the passages were read and do not state it, with the "
        "nearest in `closest`; or `no_match`, when no approved text shares a word with the "
        "question and nothing was read. `answer` is null for the last two. After `no_answer`, say "
        "that the sources do not state it, never that the answer is no. When `passages_unread` is "
        "above 0, that many more passages share a word with the search and were not read, so say "
        "only that the passages read do not state it, and look further with index_search. After "
        "`no_match`, try other words, and check index_list in case nothing is approved. "
        f"{SHOWS_HELP}"
    ),
    "reader": "Choose the model that may read approved passages for `ask`",
    "open": (
        "Read the exact source text of a hit. Pass the `ref`, `sha` and `offset` that index_search "
        f"or index_ask returned. Returns up to {OPEN_CHARS} characters. `length` is the size of "
        f"the whole document, so add {OPEN_CHARS} to `offset` to read on. Refuses with `moved` "
        "when the document was edited and the text you found is unchanged on another `line`, and "
        "with `changed` when it is no longer the version you found."
    ),
    "refresh": (
        "Count the searchable documents and what was left out, by reason. You do not need this "
        "before a search, which picks up changes itself."
    ),
}


def is_trace(ref: str) -> bool:
    return ref.startswith(f"{Kind.RHODES}:")


def add(w: Workspace, a: dict[str, Any]) -> dict[str, Any]:
    path = root_of(w, a["path"])
    is_text = path.is_file() and path.suffix.lower() in SUFFIXES
    check(path.is_dir() or is_text, Refusal.INVALID_SOURCE)
    name = str(path.relative_to(w.root))
    w.db.execute("INSERT OR IGNORE INTO sources VALUES(?)", (name,))
    return report(w, reconcile(w))


def list_sources(w: Workspace) -> list[dict[str, Any]]:
    return w.rows("SELECT path FROM sources ORDER BY path")


def remove(w: Workspace, a: dict[str, Any]) -> list[dict[str, Any]]:
    w.db.execute("DELETE FROM sources WHERE path=?", (a["path"],))
    reconcile(w)
    return list_sources(w)


def parse_query(a: dict[str, Any]) -> tuple[list[str], Kind | None]:
    source = a.get("source")
    check(source is None or source in set(Kind), Refusal.INVALID_SOURCE)
    check(len(a["query"]) <= QUERY_CHARS_MAX, Refusal.INVALID_QUERY)
    words = terms(a["query"])
    check(words, Refusal.INVALID_QUERY)
    return words, Kind(source) if source else None


def search(w: Workspace, a: dict[str, Any]) -> list[dict[str, Any]]:
    words, kind = parse_query(a)
    reconcile(w)
    hits = [asdict(hit) for hit in rank(w, words, kind)]
    for hit in hits:
        hit |= describe_excerpt(w, hit["ref"], hit["offset"], hit["excerpt"])
        if is_trace(hit["ref"]):
            hit["excerpt"] = read_original(w, hit["ref"]).summary
    return hits


def line_now(w: Workspace, a: dict[str, Any], original: Original) -> int | None:
    """The line that the found text moved to. None if it was edited, did not move or is not known."""
    if a.get("offset") is None or len(original.data) > FILE_BYTES_MAX:
        return None
    was = found_lines(w, a["ref"], a["sha"], int(a["offset"]))
    if was is None:
        return None
    try:
        return moved_to(original.data.decode("utf8"), was)
    except UnicodeDecodeError:  # No longer a text, so no search can find the passage again.
        return None


def check_version(w: Workspace, a: dict[str, Any], original: Original) -> None:
    """Refuse any other version than the one found, and say so when its text only moved."""
    if original.sha == a["sha"]:
        return
    line = line_now(w, a, original)
    check(line is not None, Refusal.CHANGED)
    # Older cores can refuse the read but cannot attach the new line number.
    check(hasattr(core, "RefusalError"), Refusal.MOVED)
    raise core.RefusalError(Refusal.MOVED, line=line)


def open_exact(w: Workspace, a: dict[str, Any]) -> dict[str, Any]:
    original = read_original(w, a["ref"])
    check_version(w, a, original)
    body = original.data.decode("utf8")
    offset = int(a.get("offset", 0))
    check(0 <= offset <= len(body), Refusal.INVALID_OFFSET)
    opened = {
        "ref": a["ref"],
        "sha": original.sha,
        "body": body[offset : offset + OPEN_CHARS],
        "offset": offset,
        "length": len(body),
    }
    return opened | ({"summary": original.summary} if is_trace(a["ref"]) else {})


def execute(w: Workspace, op: str, a: dict[str, Any]) -> Any:
    if op == "ask":  # Opens its own transactions around the model's reply.
        return answer(w, a["query"], *parse_query(a))
    prepare(w)
    match op:
        case "reader":
            return set_reader(w, a)
        case "add":
            return add(w, a)
        case "remove":
            return remove(w, a)
        case "list":
            return list_sources(w)
        case "search":
            return search(w, a)
        case "open":
            return open_exact(w, a)
        case "refresh":
            return report(w, reconcile(w))
        case _:
            raise ValueError("unknown_operation")
