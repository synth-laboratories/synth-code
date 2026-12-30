"""The process that prepares, makes and looks for one outside write (SUB-1527).

`src/outside_write.rs` runs it with a request on standard input and reads one reply. It alone holds the permission: no
agent has the key, and nothing is written before the runtime saw the person's yes to exactly this request.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path

from . import outside_post, outside_push
from .key_refusal import KeyRefused
from .key_rule import KeyRule
from .key_store import StoreFailed, keychain
from .off_limits import own_folders
from .outside_write import Exact, Kind, NotKnown, Permission, WriteCode, WriteRefused, write_of
from .project_git import GitRefused
from .share_check import ShareRefused

__all__ = ("answer", "main")

_CLAIMS = "outside-writes"


def answer(asked: Mapping[str, object], permission: Permission) -> dict[str, object]:
    """One reply: `card`, `applied`, `refused` or `unknown`."""
    try:
        if asked["op"] == "prepare":
            write = write_of(asked["write"])
            ready = _way(write.kind).prepare(write, permission)
            return {"result": "card", "exact": ready.exact.wire(), "title": ready.title, "text": "\n".join(ready.lines)}
        exact = Exact.of_wire(asked["exact"])
        way = _way(exact.write.kind)
        return {"result": "applied", "text": (way.apply if asked["op"] == "apply" else way.look)(exact, permission)}
    except NotKnown as unknown:
        return {"result": "unknown", "cause": str(unknown)}
    except (WriteRefused, KeyRefused, ShareRefused, GitRefused, OSError) as refused:
        if asked["op"] == "look" and not isinstance(refused, WriteRefused):
            return {"result": "unknown", "cause": str(refused)}  # Whether it arrived is still open.
        return _refused(refused)


def _way(kind: Kind):
    return outside_push if kind is Kind.PUSH else outside_post


def _refused(refused: Exception) -> dict[str, object]:
    match refused:
        case WriteRefused(code=code, cause=cause) | ShareRefused(code=code, cause=cause):
            return {"result": "refused", "code": code.value, "cause": cause}
        case KeyRefused(fault=fault):
            return {"result": "refused", "code": fault.value, "cause": str(refused)}
        case GitRefused(code=code):
            return {"result": "refused", "code": code.value, "cause": str(refused)}
        case _:
            return {"result": "refused", "code": WriteCode.UNREADABLE.value, "cause": type(refused).__name__}


def main() -> None:
    asked = json.load(sys.stdin)
    try:
        home = Path.home()
        permission = Permission(KeyRule.here(Path(asked["workspace"]), home), keychain(),
                                own_folders(home, os.environ)[-1] / _CLAIMS)
    except StoreFailed as failed:
        reply = {"result": "unknown" if asked["op"] == "look" else "refused", "code": "key_store_failed", "cause": str(failed)}
    else:
        reply = answer(asked, permission)
    json.dump(reply, sys.stdout)


if __name__ == "__main__":
    main()
