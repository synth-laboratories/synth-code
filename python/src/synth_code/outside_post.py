"""Open an issue or a pull request, or comment, as the person allowed (SUB-1527).

GitHub has no way to say `do this once`. So the text ends with a mark that readers do not see, and a request that was
cut off is looked for by its mark and never sent again.
"""

from __future__ import annotations

import http.client
import json
import re
import secrets
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import Final

from .key_host import connect, request
from .key_refusal import KeyRefused
from .key_scrub import Scrubber
from .limits import LIMITS
from .outside_claim import claim, first_time, over, withdraw
from .outside_write import GITHUB, Exact, Kind, NotKnown, Permission, Prepared, Write, WriteCode, WriteRefused
from .share_check import Piece, check_content

__all__ = ("apply", "look", "prepare")

_PAGE: Final = 100  # the most that GitHub lists at once
_CAUSE_LETTERS: Final = 200
_PLACE: Final = re.compile(r"https://github\.com/[\w./#-]+", re.ASCII)
_HEADERS: Final = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "synth-code",
                   "Accept-Encoding": "identity", "Connection": "close", "Host": GITHUB.host}


def _where(write: Write) -> str:
    match write.kind:
        case Kind.ISSUE:
            return "a new issue"
        case Kind.COMMENT:
            return f"a comment on #{write.number}"
        case _:
            return f"a new pull request · {write.branch} into {write.base}"


def _check(write: Write, permission: Permission) -> None:
    permission.rule.may_write(GITHUB)
    check_content(permission.rule.project, tuple(Piece(name, text.encode()) for name, text in (
        ("The title", write.title), ("The text", write.body)) if text is not None))


def prepare(write: Write, permission: Permission) -> Prepared:
    """Raises WriteRefused, KeyRefused or ShareRefused."""
    _check(write, permission)
    permission.key()
    verb = {Kind.ISSUE: "Open an issue in", Kind.COMMENT: "Comment in", Kind.PULL: "Open a pull request in"}[write.kind]
    return Prepared(Exact(write, secrets.token_hex(16)), f"{verb} {write.repo}?", (
        f"Where · {write.repo} on GitHub · {_where(write)}", *([] if write.title is None else [f"Title · {write.title}"]),
        "Text", *(f"  {line}" for line in (write.body or "").splitlines()),
        "A mark that readers do not see is added at the end",
        "Who can read the repository can read this. It cannot be called back"))


def _body(exact: Exact) -> dict[str, str]:
    write = exact.write
    body = {"body": f"{write.body}\n\n{_mark(exact)}"}
    if write.title is not None:
        body["title"] = write.title
    return body if write.kind is not Kind.PULL else body | {"head": str(write.branch), "base": str(write.base)}


def _mark(exact: Exact) -> str:
    return f"<!-- synth-code {exact.mark} -->"


def _path(write: Write) -> str:
    place = {Kind.ISSUE: "issues", Kind.PULL: "pulls", Kind.COMMENT: f"issues/{write.number}/comments"}[write.kind]
    return f"/repos/{write.repo}/{place}"


def _ask(far, key: str, method: str, path: str, body: dict[str, str] | None = None) -> tuple[int, object]:
    """The status and the JSON of one request. Raises KeyRefused when no whole answer came."""
    sent = None if body is None else json.dumps(body).encode()
    headers = {**_HEADERS, GITHUB.header: f"{GITHUB.prefix}{key}"}
    if sent is not None:
        headers |= {"Content-Type": "application/json", "Content-Length": str(len(sent))}
    reply = request(far, GITHUB.host, method, path, headers, sent)
    try:
        raw = reply.read(LIMITS.outside_write_reply_bytes_max)
        return reply.status, json.loads(raw)
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        return reply.status, None


def apply(exact: Exact, permission: Permission) -> str:
    """Send exactly what the person allowed, once. Raises what :func:`prepare` raises, and NotKnown."""
    write = exact.write
    first_time(permission.claims, exact.mark)
    _check(write, permission)
    with connect(GITHUB.host, permission.dial, permission.tls) as far:
        key = permission.key()
        permission.rule.write(GITHUB, f"{write.kind.value} · {write.repo}")
        claim(permission.claims, exact.mark)
        try:
            status, said = _ask(far, key, "POST", _path(write), _body(exact))
        except KeyRefused as refused:
            raise NotKnown("GitHub gave no answer") from refused
    if status == HTTPStatus.CREATED:
        return _told(exact, said)
    if HTTPStatus.MULTIPLE_CHOICES <= status < HTTPStatus.INTERNAL_SERVER_ERROR:
        cause = said.get("message") if isinstance(said, dict) else None
        words = Scrubber(key).whole(cause)[:_CAUSE_LETTERS] if isinstance(cause, str) else "no reason given"
        raise WriteRefused(WriteCode.REFUSED, f"GitHub did not take it · {status} · {words}")
    raise NotKnown(f"GitHub answered {status}")


def look(exact: Exact, permission: Permission) -> str:
    """How a request that was cut off ended. Raises WriteRefused when it is not there, and NotKnown."""
    if withdraw(permission.claims, exact.mark):
        raise WriteRefused(WriteCode.NOT_SENT, "It was cut off before anything was sent. Ask again")
    permission.rule.read(GITHUB)
    finished = over(permission.claims, exact.mark)  # asked first: what is missing afterwards does not come any more
    status, listed = _listed(exact, permission)
    if status != HTTPStatus.OK or not isinstance(listed, list):
        raise NotKnown(f"GitHub answered {status}")
    for row in listed:
        if isinstance(row, dict) and _mark(exact) in str(row.get("body")):
            return _told(exact, row)
    if finished and len(listed) < _PAGE:
        raise WriteRefused(WriteCode.NOT_SENT, "It was cut off, and it is not on GitHub. Ask again")
    raise NotKnown(f"Look for it in {exact.write.repo}")


def _listed(exact: Exact, permission: Permission) -> tuple[int, object]:
    """The newest of its kind. GitHub lists comments with the oldest first, so those are asked for by time."""
    write = exact.write
    if write.kind is Kind.COMMENT:
        query = f"since={_since(exact, permission)}&per_page={_PAGE}"
    else:
        query = f"state=all&sort=created&direction=desc&per_page={_PAGE}"
    with connect(GITHUB.host, permission.dial, permission.tls) as far:
        return _ask(far, permission.key(), "GET", f"{_path(write)}?{query}")


def _since(exact: Exact, permission: Permission) -> str:
    made = datetime.fromtimestamp((permission.claims / exact.mark).stat().st_mtime, UTC)
    return (made - timedelta(seconds=LIMITS.outside_write_over_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _told(exact: Exact, row: object) -> str:
    place = row.get("html_url") if isinstance(row, dict) else None
    known = f" · {place}" if isinstance(place, str) and _PLACE.fullmatch(place) else ""
    return f"Sent to {exact.write.repo} · {_where(exact.write)}{known}"
