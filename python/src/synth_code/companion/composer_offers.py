"""What the message box of the Mac app offers after a slash and an at sign, by the rules of the terminal.

A file that is offered here is a name in the message and nothing more: what an agent may read is decided elsewhere.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from pydantic import Field

from ..command_menu import IN_THE_APP, ONLY_IN_THE_APP, Moment
from ..edition import SubagentsPack
from ..limits import LIMITS
from ..mention_completion import WorkspacePaths, accept_mention, mention_choices, mention_query
from ..slash import offered
from .storage import Closed

__all__ = ("composer_offers",)


class OffersFor(Closed):
    workspace: str = Field(pattern=r"^/[^\x00]*$", max_length=4096)
    draft: str = Field(max_length=LIMITS.composer_offer_draft_chars)
    """The text before the caret, or the end of it."""
    open: bool
    """A thread is open, and its runtime can be asked."""
    working: bool


def _commands(local, ask: OffersFor) -> list[dict[str, str]]:
    pack = SubagentsPack.of(local.client.send("owner_view")["profile"]) if ask.open else SubagentsPack.OFF
    menu = offered(ask.draft, local.client.edition, pack, Path(ask.workspace),
                   moments=(Moment.WORKING,) if ask.working else (), among=IN_THE_APP)
    rows = [{"name": spelling, "help": spec.help, "does": IN_THE_APP[spec.name].value}
            | ({"heading": menu.headings[at]} if at in menu.headings else {})
            for at, (spelling, spec) in enumerate(menu.choices)]
    typed = ask.draft.removeprefix("/")
    own = [{"name": "/" + name, "help": words, "does": does.value}
           for name, (does, words) in ONLY_IN_THE_APP.items() if name.startswith(typed)]
    if own and not typed:
        own[0]["heading"] = "App"
    return rows + own


def _paths(local, workspace: str, fresh: bool) -> WorkspacePaths:
    """The files are listed again each time an at sign is typed."""
    held = getattr(local, "offered_paths", None)
    if fresh or held is None or held[0] != workspace:
        held = local.offered_paths = (workspace, WorkspacePaths(Path(workspace)))
    return held[1]


def composer_offers(local, arguments: Mapping[str, object]) -> dict[str, object]:
    ask = OffersFor.model_validate(arguments)
    if ask.draft.startswith("/"):
        return {"commands": _commands(local, ask)}
    query = mention_query(ask.draft)
    if query is None:
        return {}
    found = mention_choices(ask.draft, _paths(local, ask.workspace, fresh=not query))
    return {"mention": {
        "query": query, "head": ask.draft.removesuffix("@" + query),
        "files": [{"name": path, "draft": accept_mention(ask.draft, path)}
                  for path, _ in found[: LIMITS.composer_offer_files]]}}
