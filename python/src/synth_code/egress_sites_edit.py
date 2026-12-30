"""The person's own changes to the sites that commands may reach: `/sites` and `synth-code sites` (SUB-1525).

To take a site off applies at once. To add one lets text of the project out to it, so the person first reads what
that opens and says yes to exactly that.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Final, TextIO

from .egress_sites import Site, SiteInvalid, Sites, keep, sites_of
from .plain_file import canonical

__all__ = ("USAGE", "SitesRefused", "command", "for_app", "question", "run_cli")

USAGE: Final = "Usage: /sites [add SITE|remove SITE]"
_YES: Final = "yes"


class SitesRefused(ValueError):
    """The list does not change this way."""


def _site(text: str) -> Site:
    try:
        return Site.parse(text)
    except SiteInvalid as error:
        raise SitesRefused(str(error)) from error


def question(site: Site, project: Path) -> str:
    """What the person reads before SITE opens."""
    return (f"Let commands in {project.name} reach {site}?\n"
            "They can load from it and send to it, also text of this project\n"
            "It counts for commands that ask for listed sites, in this project only")


def _add(site: Site, project: Path) -> str:
    keep(project, site, opened=True)
    held = next((shut for shut in sites_of(project).closed if shut.covers(site)), None)
    if held is not None:
        raise SitesRefused(f"Still closed · {held} is taken off, here or in a folder around or inside this one")
    return f"Commands may reach it now · {site}\nTake it back with /sites remove {site}"


def _remove(site: Site, project: Path) -> str:
    keep(project, site, opened=False)
    return (f"Commands no longer reach it · {site}\nConnections that are open now last until they end\n"
            f"Take it back with /sites add {site}")


def _listing(project: Path, sites: Sites) -> str:
    lines = [f"Listed sites that commands may reach in {project.name}", *(f"  {site}" for site in sites.listed)]
    if sites.closed:
        lines += ["Taken off", *(f"  {site}" for site in sorted(sites.closed))]
    lines += ["Not covered: commands with the whole network, scripts, connected tools",
              "Add one with /sites add SITE. Take one off with /sites remove SITE"]
    return "\n".join(lines)


def _allowed(site: Site, project: Path) -> bool:
    sites = sites_of(project)
    return any(listed.covers(site) for listed in sites.listed) and not any(shut.covers(site) for shut in sites.closed)


def command(rest: str, project: Path) -> str:
    """`/sites …`, typed by the person."""
    match rest.split():
        case []:
            return _listing(project, sites_of(project))
        case ["remove", name]:
            return _remove(_site(name), project)
        case ["add", name, *agreed] if agreed in ([], [_YES]):
            site = _site(name)
            if _allowed(site, project):
                return f"Commands may reach it already · {site}"
            if agreed:
                return _add(site, project)
            return f"{question(site, project)}\nTo allow it, type /sites add {site} {_YES}"
    raise SitesRefused(USAGE)


def for_app(words: str, project: Path, allow: str | None) -> dict[str, object]:
    """The app's `/sites WORDS`: the text to show, or a card. ALLOW answers exactly the card that `shown` names."""
    match words.split():
        case ["add", name] if not _allowed(site := _site(name), project):
            title, _, text = question(site, project).partition("?\n")
            shown = hashlib.sha256(canonical({"title": title, "text": text, "project": str(project.resolve())})).hexdigest()
            if allow is None:
                return {"question": {"title": title, "text": text, "shown": shown}}
            if allow != shown:
                raise SitesRefused("This is not what the card showed. Look again with /sites")
            return {"text": _add(site, project)}
        case ["add", _, *more] if more:
            raise SitesRefused(USAGE)
    return {"text": command(words, project)}


def run_cli(words: list[str], project: Path, answers: TextIO, shown: TextIO) -> None:
    """`synth-code sites …`. Only a person at a terminal opens a site."""
    if words[:1] == ["add"] and len(words) == 2 and not _allowed(site := _site(words[1]), project):
        if not (answers.isatty() and shown.isatty()):
            raise SitesRefused("Add a site from a terminal")
        shown.write(f"{question(site, project)}\nType {_YES} to allow it: ")
        shown.flush()
        said = answers.readline().strip().lower() == _YES
        shown.write(f"{_add(site, project) if said else 'Not changed'}\n")
        return
    if len(words) > 2:
        raise SitesRefused(USAGE)
    shown.write(f"{command(' '.join(words), project)}\n")
