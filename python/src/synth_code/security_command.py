"""`/security`: who may get a project's text and how far its commands reach, by a preset or by company (SUB-1533, SUB-1523).

A change that lets nobody new in applies at once. One that lets more in first shows what becomes allowed, and applies
only to exactly that: the person repeats it with `yes`, or presses the button of the app's card, which sends `shown`.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable
from dataclasses import dataclass, fields, replace
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Final, TextIO

from . import model_access, owner_file, project_rules, route_trust_overrides, sent_log
from .model_access import Access, Route
from .off_limits import own_folders
from .plain_file import canonical, decode, read
from .project_rules import Label, Network, ProjectRules, Rule
from .route_trust import COMPANIES, UNKNOWN, Company, Security, Training
from .route_trust_overrides import OverridesUnreadable

__all__ = ("USAGE", "Change", "Preset", "SecurityRefused", "Settings", "apply", "card", "command", "for_app", "plan", "run_cli")

USAGE: Final = (
    "Usage: /security [open-source|standard|no-training|local-only|stop COMPANY|use COMPANY|"
    "label PATH secret|do-not-train|private|public|"
    "rate COMPANY SECURITY TRAINING|endpoint NAME URL SECURITY|"
    "clear-shared-origin PATH]"
)
_YES: Final = "yes"
_OWNER_VERBS: Final = frozenset({"rate", "endpoint", "clear-shared-origin"})
_ORIGIN_SCHEMA: Final = "synth-memory-origin/v1"
_MEMORY_ORIGINS_FOLDER: Final = "memory-origins"


class SecurityRefused(ValueError):
    """The change is not one that can be made."""


@dataclass(frozen=True, slots=True)
class Settings:
    """Everything a preset sets. No setting has a default here: a new one needs a value in each preset."""

    label: Label
    network: Network
    project_only: bool

    @classmethod
    def of(cls, rule: Rule) -> Settings:
        return cls(rule.label, rule.network, rule.project_only)

    def on(self, rule: Rule) -> Rule:
        """RULE with these settings. The companies that the person stopped stay stopped."""
        return replace(rule, label=self.label, network=self.network, project_only=self.project_only)

    def short(self) -> tuple[str, str, str]:
        """The same as :meth:`lines`, in a few words each."""
        return _SAID[self.label], _REACHED[self.network], "off limits" if self.project_only else "readable"

    def lines(self) -> dict[str, str]:
        """Each setting in the person's words, in the order of the fields. More is stricter in each."""
        return {"Project files are": _SAID[self.label], "Commands may reach": _REACH[self.network],
                "Files outside the project": "off limits, but for installed programs and the system" if self.project_only
                else "readable, but for folders you put off limits"}


_LABELS: Final = {Label.PUBLIC: "public", Label.PRIVATE: "private", Label.NO_TRAINING: "do not train", Label.SECRET: "secret"}
# As a sentence says it; a person types the word of `_LABELS`.
_SAID: Final = _LABELS | {Label.NO_TRAINING: "not for training"}
# What the setting was, beside what it becomes.
_REACHED: Final = {Network.ANY: "any site, after a card", Network.LISTED: "listed sites", Network.ASK: "nothing without your own yes",
                   Network.NONE: "nothing"}
_REACH: Final = {
    Network.ANY: "any site, after a card that YOLO can answer for you",
    Network.LISTED: "listed sites, with /sites. The whole network needs your own yes, each time, also in YOLO",
    Network.ASK: "nothing without your own yes, each time, also in YOLO",
    Network.NONE: "nothing, also in YOLO and with your yes",
}


class Preset(Enum):
    OPEN_SOURCE = Settings(label=Label.PUBLIC, network=Network.LISTED, project_only=False)
    STANDARD = Settings(label=Label.PRIVATE, network=Network.LISTED, project_only=False)
    NO_TRAINING = Settings(label=Label.NO_TRAINING, network=Network.ASK, project_only=True)
    LOCAL_ONLY = Settings(label=Label.SECRET, network=Network.NONE, project_only=True)

    @classmethod
    def of(cls, rule: Rule) -> Preset:
        """The preset with the label of RULE, whether the person chose it or not."""
        return next(preset for preset in cls if preset.value.label is rule.label)

    @classmethod
    def chosen(cls, rule: Rule) -> Preset | None:
        """The preset that RULE is, or comes from. None while the settings are those of a project without any choice."""
        return None if Settings.of(rule) == Settings.of(Rule(rule.project)) else cls.of(rule)

    @property
    def word(self) -> str:
        return self.name.lower().replace("_", "-")

    @property
    def title(self) -> str:
        return self.name.capitalize().replace("_", " ")

    @property
    def meaning(self) -> str:
        return _MEANINGS[self]


_MEANINGS: Final = {
    Preset.OPEN_SOURCE: "Any model may get this project's text, also from companies that train on it",
    Preset.STANDARD: "AI labs such as OpenAI may get its text. Assume that they train on it. Other companies need your yes",
    Preset.NO_TRAINING: "Only models on this Mac",
    Preset.LOCAL_ONLY: "Only models on this Mac, without exception",
}
_NOT_COVERED: Final = ("Not covered: connected tools, the hosted Index, other companies' programs, and what a command, script or extension "
                       "with network sends")
_NONE_CHOSEN: Final = "No preset is chosen"
_NO_WAY_BACK: Final = "Commands then reach listed sites, not any site after a card as before"


@dataclass(frozen=True, slots=True)
class Change:
    """One change, worked out but not made."""

    title: str
    before: ProjectRules
    after: ProjectRules
    company: Company | None = None
    file: Path | None = None  # with its own label
    done: str | None = None  # the title once it is made, where that reads otherwise

    @property
    def looser(self) -> bool:
        return self.after.own.looser_than(self.before.own)


def _company(named: str) -> Company:
    wanted = named.strip().casefold().replace(" ", "-")
    found = next((company for company in COMPANIES if wanted in (company.id, company.name.casefold().replace(" ", "-"))), None)
    if found is None:
        raise SecurityRefused(f"Unknown company · {named} · one of {', '.join(company.name for company in COMPANIES)}")
    return found


def plan(words: str, project: Path) -> Change | None:
    """The change that WORDS ask for, or None when they change nothing. Raises SecurityRefused."""
    before = project_rules.rules_of(project)
    verb, _, rest = words.strip().partition(" ")
    preset = next((preset for preset in Preset if preset.word == verb), None)
    if preset is not None and not rest.strip():
        change = Change(f"Set {before.own.project.name} to {preset.title}", before, replace(before, own=preset.value.on(before.own)),
                        done=f"{before.own.project.name} is on {preset.title} now")
    elif verb in ("stop", "use") and rest.strip():
        company = _company(rest)
        stopped = before.own.stopped | {company.id} if verb == "stop" else before.own.stopped - {company.id}
        title = f"{'Stop' if verb == 'stop' else 'Use'} {company.name} in {before.own.project.name}"
        change = Change(title, before, replace(before, own=replace(before.own, stopped=stopped)), company)
    elif verb == "label" and len(parts := rest.strip().rsplit(" ", 1)) == 2:
        change = _labelled(before, *parts)
    else:
        raise SecurityRefused(USAGE)
    return None if change.after == before else change


def _labelled(before: ProjectRules, named: str, word: str) -> Change:
    """One file or folder of the project gets the label WORD. Public is no label of its own."""
    label = next((label for label, words in _LABELS.items() if words.replace(" ", "-") == word), None)
    if label is None:
        raise SecurityRefused(f"Unknown label · {word} · one of {', '.join(words.replace(' ', '-') for words in _LABELS.values())}")
    project = before.own.project
    try:
        file = (project / Path(named).expanduser()).resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise SecurityRefused(f"Not found · {named}") from error
    if file == project or not file.is_relative_to(project):
        raise SecurityRefused(f"Name a file or folder inside {project.name} · {named}")
    files = {(each, its) for each, its in before.own.files if each != file} | ({(file, label)} if label > Label.PUBLIC else set())
    return Change(f"Label {file.relative_to(project)} {_LABELS[label]}", before,
                  replace(before, own=replace(before.own, files=frozenset(files))), file=file)


_FILE: Final = {
    Label.PUBLIC: "No label of its own. Every model that may get this project's text may get it",
    Label.PRIVATE: "Agents may read it. A session that did sends nothing to a model that needs your yes for private files",
    Label.NO_TRAINING: "No agent reads, searches or changes it, and no card opens it: only a model on this Mac may, and none is set up",
}
_FILE[Label.SECRET] = _FILE[Label.NO_TRAINING]
_FILE_NOT_COVERED: Final = "Not covered: what was read before, and copies in other places, also in the history of git"


def _file_becomes(change: Change) -> list[str]:
    old, new = (rules.own.label_of(change.file) for rules in (change.before, change.after))
    lines = [f"{_FILE[new]} · {'looser' if new < old else 'stricter'}, was: {_LABELS[old]}"]
    above = max((label for rule in change.after.all for file, label in rule.files
                 if file != change.file and change.file.is_relative_to(file)), default=Label.PUBLIC)
    if (holds := max(above, change.after.label)) > new:
        lines.append(f"The {'folder around it' if above == holds else 'project'} is {_LABELS[holds]}, which is stricter and holds")
    return [*lines, _FILE_NOT_COVERED]


def _becomes(change: Change, project: Path, routes: tuple[Route, ...]) -> list[str]:
    """What is different for each model of the session, and for the companies that no model here belongs to."""
    words = {Access.OPEN: "may get this project's text", Access.ASK: "needs your yes", Access.CLOSED: "gets nothing"}
    if change.file is not None:
        return _file_becomes(change)
    lines = []
    for route in dict.fromkeys(routes):
        old, new = (model_access.access(project, route, rules) for rules in (change.before, change.after))
        lines.append(f"{route.label} · {words[new]}" + ("" if old is not new else " · as before"))
    if change.company is None:
        lines[:0] = [Preset.of(change.after.own).meaning, *_settings(change),
                     *([f"Still stopped · {_names(change.after.own.stopped)}"] if change.after.own.stopped else ()),
                     *(f"Its own label · {line} · as before" for line in _files(change.after.own))]
    if _stricter(change.after):
        lines.append(f"A stricter rule still holds · {_stricter(change.after)}")
    return lines


def _settings(change: Change) -> list[str]:
    """Every setting: what becomes allowed, what stops, and what stays."""
    old, new = Settings.of(change.before.own), Settings.of(change.after.own)
    lines = []
    for field, was, (name, words) in zip(fields(Settings), old.short(), new.lines().items(), strict=True):
        before, after = getattr(old, field.name), getattr(new, field.name)
        turn = "as before" if after == before else f"{'looser' if after < before else 'stricter'}, was: {was}"
        lines.append(f"{name} · {words} · {turn}")
    return lines


def _files(rule: Rule) -> list[str]:
    return [f"{file.relative_to(rule.project) if file.is_relative_to(rule.project) else file} · {_LABELS[label]}"
            for file, label in sorted(rule.files)]


def _names(stopped: frozenset[str]) -> str:
    names = {company.id: company.name for company in COMPANIES}
    return ", ".join(names.get(name, name) for name in sorted(stopped))


def _stricter(rules: ProjectRules) -> str:
    return ", ".join(str(rule.project) for rule in rules.others
                     if rules.own.looser_than(rule))


def card(change: Change, project: Path, routes: tuple[Route, ...]) -> dict[str, str]:
    """What the person reads before a looser change. `shown` names exactly this change of exactly these rules."""
    text = "\n".join((*_becomes(change, project, routes), _NOT_COVERED))
    exact = {"title": change.title, "text": text, "project": str(change.before.own.project),
             "rules": [[str(rule.project), rule.label.name, sorted(rule.stopped), rule.network.name, rule.project_only,
                       sorted([str(file), label.name] for file, label in rule.files)] for rule in (*change.before.all, change.after.own)]}
    return {"title": change.title, "text": text, "shown": hashlib.sha256(canonical(exact)).hexdigest()}


def apply(change: Change, project: Path, routes: tuple[Route, ...]) -> str:
    """Make CHANGE; the caller has the person's yes if it is looser. Returns what is different now."""
    if project_rules.rules_of(project) != change.before:
        raise SecurityRefused("The rules of this project changed meanwhile. Look again with /security")
    project_rules.keep(change.after.own)
    lines = [change.done or change.title, *(f"  {line}" for line in _becomes(change, project, routes))]
    if change.file is not None:
        was = _LABELS[change.before.own.label_of(change.file)].replace(" ", "-")
        lines.append(f"Take it back with /security label {change.file.relative_to(change.before.own.project)} {was}")
    elif not change.looser:
        lines += _got(project, None if change.company is None else change.company.id)
        lines.append(_back(change))
    return "\n".join(lines)


def _back(change: Change) -> str:
    """How the person undoes a stricter change. No word sets the network of a project without a choice again."""
    if change.company is not None:
        return f"Take it back with /security use {change.company.id}"
    if (chosen := Preset.chosen(change.before.own)) is not None:
        return f"Take it back with /security {chosen.word}"
    if change.after.own.label is change.before.own.label:
        return f"Before, no preset was chosen. {_NO_WAY_BACK}"
    return f"Loosen it with /security {Preset.of(change.before.own).word}. {_NO_WAY_BACK}"


def _got(project: Path, company: str | None) -> list[str]:
    """What was already sent; it cannot be called back."""
    try:
        rows = [row for row in sent_log.sent(project) if company is None or company in row.companies]
    except sent_log.SentLogUnusable as refused:
        return [str(refused)]
    if not rows:
        return ["Nothing sent since Synth Code keeps a record"]
    names = {known.id: known.name for known in (*COMPANIES, UNKNOWN)}
    units = {"request": ("request", "requests"), "swarm": ("swarm", "swarms")}
    return ["Already sent, and it cannot be called back", *(
        f"  {', '.join(names.get(name, name) for name in row.companies)} · {Route(row.provider, row.model).label} · "
        f"{row.count:,} {units[row.kind][row.count != 1]} · {_days(row)}{sent_log.secrets_out(row)}" for row in rows)]


def _days(row: sent_log.Sent) -> str:
    """The first and the last day in the person's own time zone."""
    first, last = (datetime.fromisoformat(at).astimezone().date().isoformat() for at in (row.first, row.last))
    return first if first == last else f"{first} to {last}"


def _listing(project: Path, routes: tuple[Route, ...], *, typed: bool = True) -> str:
    """The state. TYPED adds the words that a terminal takes; the app has its list of presets."""
    rules = project_rules.rules_of(project)
    preset, chosen, now = Preset.of(rules.own), Preset.chosen(rules.own), Settings.of(rules.own)
    lines = [f"{rules.own.project.name} · {_NONE_CHOSEN if chosen is None else chosen.title}", f"  {preset.meaning}"]
    lines += [f"  {name} · {words}" for name, words in now.lines().items()]
    if chosen is None:
        lines.append(f"  {preset.title} limits commands to listed sites" + (f" · set it with /security {preset.word}" if typed else ""))
    elif now != preset.value:
        lines.append(f"  Not all of {preset.title}" + (f" · set it all with /security {preset.word}" if typed else " · choose it below to set it all"))
    if rules.own.stopped:
        lines.append(f"  Stopped · {_names(rules.own.stopped)}")
    lines += [f"  Its own label · {line}" for line in _files(rules.own)]
    if stricter := _stricter(rules):
        lines.append(f"  A stricter rule holds · {stricter}")
    lines += [f"  {line}" for line in model_access.standing(project, routes)]
    lines += _overrides_lines()
    if not typed:
        lines = [line.lstrip() for line in lines]
    lines += [*_got(project, None), _NOT_COVERED,
              f"Change it with /security {'|'.join(each.word for each in Preset)}, stop COMPANY, use COMPANY or label PATH secret"
              if typed else "To stop one company, type /security stop COMPANY. To label one file, type /security label PATH secret"]
    return "\n".join(lines)


def _overrides_lines() -> list[str]:
    """Owner-recorded company ratings and own endpoints, when any are set."""
    try:
        overrides = route_trust_overrides.load()
    except OverridesUnreadable as refused:
        return [f"  {refused}"]
    lines = [
        f"  Owner rating · {item.name} · {route_trust_overrides.security_words(item.security)} · "
        f"{route_trust_overrides.training_words(item.training)}"
        for item in overrides.companies
    ]
    lines += [
        f"  Own endpoint · {ep.name} · {ep.url} · {route_trust_overrides.security_words(ep.security)} · "
        f"{route_trust_overrides.training_words(ep.training)}"
        for ep in overrides.endpoints
    ]
    return lines


@dataclass(frozen=True, slots=True)
class _OwnerAction:
    """An owner-only `/security` action outside per-project rules (`rate`, `endpoint`, `clear-shared-origin`)."""

    title: str
    text: str
    shown: str
    looser: bool
    apply: Callable[[], str]

    def as_card(self) -> dict[str, str]:
        return {"title": self.title, "text": self.text, "shown": self.shown}


def _is_origin_damaged(path: Path) -> bool:
    """Whether an existing shared-memory origin record at PATH is unreadable or malformed."""
    if path.is_symlink():
        return True
    if path.is_dir():
        raise SecurityRefused(f"Not a shared-memory origin record file · {path}")
    try:
        raw = read(path)
        if raw is None:
            return False
        document = decode(raw)
        projects = document["projects"]
        if document["schema"] != _ORIGIN_SCHEMA or set(document) != {"schema", "projects"} or not isinstance(projects, list):
            return True
        if not projects or not all(isinstance(project, str) and Path(project).is_absolute() for project in projects):
            return True
    except (OSError, ValueError, KeyError, TypeError):
        return True
    return False


def _origin_fingerprint(path: Path) -> str:
    if path.is_symlink():
        return f"symlink:{os.readlink(path)}"
    st = path.lstat()
    return f"{st.st_dev}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}"


def _resolve_origin_record(target: str) -> Path:
    """Resolve TARGET strictly to an origin record under `<synth-code-home>/memory-origins/*.json`."""
    raw = target.strip()
    if not raw or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise SecurityRefused(USAGE)
    roots = tuple(reversed(own_folders(Path.home(), os.environ)))
    candidate = Path(raw).expanduser()
    if candidate.is_absolute():
        for folder in roots:
            origins_dir = folder / _MEMORY_ORIGINS_FOLDER
            memory_dir = folder / "memory"
            if (
                origins_dir.exists()
                and candidate.parent.resolve() == origins_dir.resolve()
                and candidate.name.endswith(".json")
                and candidate.name not in (".", "..")
            ):
                return origins_dir / candidate.name
            if memory_dir.exists():
                entry = candidate
                if not entry.exists() and entry.suffix != ".md":
                    alt = entry.with_suffix(".md")
                    if alt.exists():
                        entry = alt
                if entry.is_file() and not entry.is_symlink():
                    resolved = entry.resolve()
                    if resolved.is_relative_to(memory_dir.resolve()):
                        digest = hashlib.sha256(resolved.read_bytes()).hexdigest()
                        return origins_dir / f"{digest}.json"
        raise SecurityRefused(f"Path must name a shared-memory entry or origin record under {_MEMORY_ORIGINS_FOLDER} · {raw}")
    if ".." in candidate.parts:
        raise SecurityRefused(f"Path must name a shared-memory entry or origin record under {_MEMORY_ORIGINS_FOLDER} · {raw}")
    for folder in roots:
        origins_dir = folder / _MEMORY_ORIGINS_FOLDER
        memory_dir = folder / "memory"
        if (len(candidate.parts) == 1 or (len(candidate.parts) == 2 and candidate.parts[0] == _MEMORY_ORIGINS_FOLDER)) and candidate.name.endswith(".json"):
            direct = origins_dir / candidate.name
            if direct.exists() or direct.is_symlink():
                return direct
        if memory_dir.exists():
            entry = memory_dir / candidate
            if not entry.exists() and entry.suffix != ".md":
                alt = entry.with_suffix(".md")
                if alt.exists():
                    entry = alt
            if entry.is_file() and not entry.is_symlink():
                resolved = entry.resolve()
                if resolved.is_relative_to(memory_dir.resolve()):
                    digest = hashlib.sha256(resolved.read_bytes()).hexdigest()
                    return origins_dir / f"{digest}.json"
    raise SecurityRefused(f"No shared-memory origin record found · {raw}")


def _plan_rate(rest: str) -> _OwnerAction | None:
    parts = rest.split()
    if len(parts) != 3:
        raise SecurityRefused(USAGE)
    try:
        company_id, display_name = route_trust_overrides.normalize_company(parts[0])
        security = route_trust_overrides.parse_security(parts[1])
        training = route_trust_overrides.parse_training(parts[2])
        overrides = route_trust_overrides.load()
    except (ValueError, OverridesUnreadable) as error:
        raise SecurityRefused(str(error)) from error
    existing = overrides.company(company_id)
    builtin = next((company for company in COMPANIES if company.id == company_id), None)
    if existing is not None:
        old_sec, old_train = existing.security, existing.training
    elif builtin is not None:
        old_sec, old_train = builtin.security, builtin.training
    else:
        old_sec, old_train = Security.UNKNOWN, Training.UNKNOWN
    if (security, training) == (old_sec, old_train):
        return None
    looser = security > old_sec or training > old_train
    sec_text = route_trust_overrides.security_words(security)
    train_text = route_trust_overrides.training_words(training)
    old_text = f"{route_trust_overrides.security_words(old_sec)} · {route_trust_overrides.training_words(old_train)}"
    title = f"Rate {display_name} · {sec_text} · {train_text}"
    text = "\n".join((
        f"{display_name} · {sec_text} · {train_text} · was: {old_text}",
        "Applies to every project that uses routes through this company",
        _NOT_COVERED,
    ))
    shown = hashlib.sha256(canonical({
        "kind": "rate",
        "id": company_id,
        "security": security.name,
        "training": training.name,
        "before": [old_sec.name, old_train.name],
    })).hexdigest()

    def do_rate() -> str:
        saved = route_trust_overrides.set_company_rating(company_id, security, training)
        return (
            f"Rated {saved.name} · {route_trust_overrides.security_words(saved.security)} · "
            f"{route_trust_overrides.training_words(saved.training)}"
        )

    return _OwnerAction(title=title, text=text, shown=shown, looser=looser, apply=do_rate)


def _plan_endpoint(rest: str) -> _OwnerAction | None:
    parts = rest.split()
    if len(parts) not in (3, 4):
        raise SecurityRefused(USAGE)
    try:
        name, url, security, training = route_trust_overrides.validate_endpoint(
            parts[0], parts[1], parts[2], parts[3] if len(parts) == 4 else Training.NEVER,
        )
        overrides = route_trust_overrides.load()
    except (ValueError, OverridesUnreadable) as error:
        raise SecurityRefused(str(error)) from error
    existing = overrides.endpoint(name)
    if existing is not None and (existing.url, existing.security, existing.training) == (url, security, training):
        return None
    looser = existing is None or existing.url != url or security > existing.security or training > existing.training
    sec_text = route_trust_overrides.security_words(security)
    train_text = route_trust_overrides.training_words(training)
    title = f"Record own endpoint {name} ({url})"
    details = [f"{name} · {url} · {sec_text} · {train_text}"]
    if existing is not None:
        details.append(
            f"Was · {existing.url} · {route_trust_overrides.security_words(existing.security)} · "
            f"{route_trust_overrides.training_words(existing.training)}",
        )
    details.append(_NOT_COVERED)
    text = "\n".join(details)
    shown = hashlib.sha256(canonical({
        "kind": "endpoint",
        "name": name,
        "url": url,
        "security": security.name,
        "training": training.name,
        "before": None if existing is None else [existing.url, existing.security.name, existing.training.name],
    })).hexdigest()

    def do_endpoint() -> str:
        saved = route_trust_overrides.set_endpoint(name, url, security, training)
        return (
            f"Recorded own endpoint {saved.name} · {saved.url} · "
            f"{route_trust_overrides.security_words(saved.security)} · "
            f"{route_trust_overrides.training_words(saved.training)}"
        )

    return _OwnerAction(title=title, text=text, shown=shown, looser=looser, apply=do_endpoint)


def _plan_clear_shared_origin(rest: str) -> _OwnerAction:
    origin_path = _resolve_origin_record(rest)
    if not (origin_path.exists() or origin_path.is_symlink()):
        raise SecurityRefused(f"No shared-memory origin record found · {origin_path}")
    if not _is_origin_damaged(origin_path):
        raise SecurityRefused(f"Shared-memory origin record is valid and readable, not damaged · {origin_path}")
    fingerprint = _origin_fingerprint(origin_path)
    title = f"Clear damaged shared-memory origin record · {origin_path.name}"
    text = "\n".join((
        f"Record · {origin_path}",
        "Clearing this damaged record removes its Local only fallback; the entry will follow the strictest project rule",
        _NOT_COVERED,
    ))
    shown = hashlib.sha256(canonical({
        "kind": "clear-shared-origin",
        "path": str(origin_path),
        "fingerprint": fingerprint,
    })).hexdigest()

    def do_clear() -> str:
        with owner_file.exclusive(origin_path.parent, "origins"):
            if not (origin_path.exists() or origin_path.is_symlink()):
                raise SecurityRefused(f"No shared-memory origin record found · {origin_path}")
            if not _is_origin_damaged(origin_path):
                raise SecurityRefused(f"Shared-memory origin record is valid and readable, not damaged · {origin_path}")
            origin_path.unlink()
            owner_file.sync(origin_path.parent)
        return f"Cleared damaged shared-memory origin record · {origin_path}"

    return _OwnerAction(title=title, text=text, shown=shown, looser=True, apply=do_clear)


def _plan_owner_action(words: str) -> _OwnerAction | None:
    verb, _, rest = words.strip().partition(" ")
    if verb == "rate":
        return _plan_rate(rest)
    if verb == "endpoint":
        return _plan_endpoint(rest)
    if verb == "clear-shared-origin":
        return _plan_clear_shared_origin(rest)
    raise SecurityRefused(USAGE)


def command(rest: str, project: Path, routes: tuple[Route, ...]) -> str:
    """`/security …`, typed by the person."""
    words = rest.strip()
    if not words:
        return _listing(project, routes)
    asked, agreed = (words.removesuffix(f" {_YES}"), words.endswith(f" {_YES}"))
    if asked.partition(" ")[0] in _OWNER_VERBS:
        action = _plan_owner_action(asked)
        if action is None:
            return "Nothing changes"
        if action.looser and not agreed:
            return f"{action.title}?\n{action.text}\nTo allow it, type /security {asked} {_YES}"
        return action.apply()
    change = plan(asked, project)
    if change is None:
        return "Nothing changes"
    if change.looser and not agreed:
        shown = card(change, project, routes)
        return f"{shown['title']}?\n{shown['text']}\nTo allow it, type /security {asked} {_YES}"
    return apply(change, project, routes)


def for_app(words: str, project: Path, routes: tuple[Route, ...], allow: str | None) -> dict[str, object]:
    """The app's `/security WORDS`: the state and the presets, a card to answer, or what is different now."""
    stripped = words.strip()
    if not stripped:
        chosen = Preset.chosen(project_rules.rules_of(project).own)
        return {"text": _listing(project, routes, typed=False), "current": None if chosen is None else chosen.word,
                "presets": [{"word": each.word, "title": each.title} for each in Preset]}
    if stripped.partition(" ")[0] in _OWNER_VERBS:
        action = _plan_owner_action(stripped)
        if action is None:
            return {"text": "Nothing changes"}
        if action.looser:
            if allow is None:
                return {"question": action.as_card()}
            if allow != action.shown:
                raise SecurityRefused("The rules of this project changed meanwhile. Look again with /security")
        return {"text": action.apply()}
    change = plan(stripped, project)
    if change is None:
        return {"text": "Nothing changes"}
    if change.looser:
        asked = card(change, project, routes)
        if allow is None:
            return {"question": asked}
        if allow != asked["shown"]:
            raise SecurityRefused("The rules of this project changed meanwhile. Look again with /security")
    return {"text": apply(change, project, routes)}


def run_cli(words: str, project: Path, routes: tuple[Route, ...], answers: TextIO, shown: TextIO) -> None:
    """`synth-code security …`. Only a person at a terminal lets more in."""
    from .terminal_output import print_text

    stripped = words.strip()
    if not stripped:
        print_text(_listing(project, routes), file=shown)
        return
    if stripped.partition(" ")[0] in _OWNER_VERBS:
        action = _plan_owner_action(stripped)
        if action is None:
            print_text("Nothing changes", file=shown)
            return
        if action.looser and not _agrees(action.as_card(), answers, shown):
            return
        print_text(action.apply(), file=shown)
        return
    change = plan(stripped, project)
    if change is None:
        print_text("Nothing changes", file=shown)
        return
    if change.looser and not _agrees(card(change, project, routes), answers, shown):
        return
    print_text(apply(change, project, routes), file=shown)


def _agrees(asked: dict[str, str], answers: TextIO, shown: TextIO) -> bool:
    from .terminal_output import print_text

    if not (answers.isatty() and shown.isatty()):
        raise SecurityRefused("Let more in from a terminal")
    print_text(f"{asked['title']}?\n{asked['text']}\nType {_YES} to allow it: ", end="", file=shown)
    shown.flush()
    if answers.readline().strip().lower() == _YES:
        return True
    print_text("Not changed", file=shown)
    return False
