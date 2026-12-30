"""The project's rule for a request that uses a key (SUB-1526).

A key opens a company's door; it does not say that the project's text may go through it. So the broker asks here before
each request, and a rule that changes while a command runs holds from the next one. A question to a model passes the
same check as an agent's own (`model_request`). What a command writes to GitHub is the project's text too: the person's
card is the yes, and a rule that keeps the text in, or a block, is above it. Each of these is in the record of what was
sent. A read is not a send, so it is not in the record. It is refused under Local only and for a company that is stopped or
blocked. Under No training its query may hold only the usual words for pages and order. The path and the values of
those words can still carry a little text.
"""

from __future__ import annotations

import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from . import company_blocks, model_access, sent_log
from .key_refusal import KeyFault, KeyRefused
from .key_services import Grant, Service
from .model_access import Route
from .model_request import MODEL_RULE_UNREADABLE, SENT_LOG_UNUSABLE, RequestRefused, admit_all, check_all
from .off_limits import HOME_ENV
from .project_rules import Label, ProjectRules, RulesUnreadable, rules_of

__all__ = ("KeyRule",)

_FAULTS: Final = {model_access.MODEL_CLOSED: KeyFault.RULE_CLOSED, model_access.MODEL_ACCESS_REQUIRED: KeyFault.RULE_ASKS,
                  MODEL_RULE_UNREADABLE: KeyFault.RULE_UNREADABLE, SENT_LOG_UNUSABLE: KeyFault.RECORD_FAILED}
_PAGING: Final = frozenset({"page", "per_page", "ref", "state", "sort", "direction", "since"})
_KEEPS_IN: Final = {Label.NO_TRAINING: "This project is No training", Label.SECRET: "This project is Local only"}


@dataclass(frozen=True, slots=True)
class KeyRule:
    """PROJECT is the one whose text the command has. HOME and ENVIRON say where the person's decisions are kept."""

    project: Path
    home: Path
    environ: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def here(cls, project: Path, home: Path) -> KeyRule:
        """With the decisions that this process follows."""
        return cls(project, home, {HOME_ENV: moved} if (moved := os.environ.get(HOME_ENV)) else {})

    def job(self) -> dict[str, object]:
        """For the supervisor, which has another folder and other variables."""
        return {"project": str(self.project), "home": str(self.home), "environ": dict(self.environ)}

    @classmethod
    def of_job(cls, job: Mapping[str, object]) -> KeyRule:
        return cls(Path(str(job["project"])), Path(str(job["home"])), dict(job["environ"]))

    def check(self, grant: Grant, method: str, models: tuple[str, ...] = (), query: str = "") -> None:
        """The question of :meth:`admit` alone, before the company is called. Nothing is noted. Raises KeyRefused."""
        if method == "GET":
            self.read(grant.service, query)
        elif grant.action.body.asks_a_model:
            self._check(grant.service, models)
        else:
            self.may_write(grant.service)

    def admit(self, grant: Grant, method: str, models: tuple[str, ...] = (), query: str = "") -> None:
        """Let one request go and note it when it carries text: the last step before it is sent. MODELS are all that the
        body names. Raises KeyRefused."""
        if method == "GET":
            self.read(grant.service, query)
        elif grant.action.body.asks_a_model:
            with _told():
                admit_all(self.project, tuple(Route(grant.service.id, model) for model in models), self.home, self.environ)
        else:
            self.write(grant.service, f"{grant.action.id} · {grant.repo}", rule=f"key_grant:{grant.action.id}")

    def may_ask(self, grant: Grant) -> None:
        """Whether the models of GRANT may get the project's text now, for a card. Nothing is noted. Raises KeyRefused."""
        self._check(grant.service, tuple(sorted(grant.models)))

    def _check(self, service: Service, models: tuple[str, ...]) -> None:
        with _told():
            check_all(self.project, tuple(Route(service.id, model) for model in models), self.home, self.environ)

    def read(self, service: Service, query: str = "") -> None:
        """Let one read go. Raises KeyRefused."""
        with _told():
            label = self._open(service).label
        if label is Label.SECRET:
            raise KeyRefused(KeyFault.RULE_CLOSED, detail=_KEEPS_IN[label])
        names = {pair.partition("=")[0] for pair in query.split("&")} if query else set()
        if label is Label.NO_TRAINING and (";" in query or not names <= _PAGING):
            raise KeyRefused(KeyFault.RULE_CLOSED, detail=f"{_KEEPS_IN[label]}. A query may hold only {', '.join(sorted(_PAGING))}")

    def may_write(self, service: Service) -> Label:
        """The project's label, when its text may go to SERVICE. Raises KeyRefused."""
        with _told():
            label = self._open(service).label
        if (kept_in := _KEEPS_IN.get(label)) is not None:
            raise KeyRefused(KeyFault.RULE_CLOSED, detail=kept_in)
        return label

    def write(self, service: Service, what: str, *, rule: str | None = None) -> None:
        """Let one write go and note it as WHAT. Raises KeyRefused."""
        label = self.may_write(service)
        with _told():
            sent_log.record(self.project, "request", service.id, what, label, (service.id,), self.home, self.environ,
                            rule=rule or f"project_rule:{label.name.lower()}")

    def _open(self, service: Service) -> ProjectRules:
        """The project's rules, when neither they nor a block close the company of SERVICE."""
        if (blocked := company_blocks.reason(((service.id, service.name),), self.home, self.environ)) is not None:
            raise KeyRefused(KeyFault.RULE_CLOSED, detail=blocked)
        rules = rules_of(self.project, self.home, self.environ)
        if service.id in rules.stopped:
            raise KeyRefused(KeyFault.RULE_CLOSED, detail=f"You stopped {service.name} here")
        return rules


@contextmanager
def _told() -> Iterator[None]:
    """Each way in which the rules or the record refuse, as the broker says it."""
    try:
        yield
    except RequestRefused as refused:
        raise KeyRefused(_FAULTS[refused.code], detail=refused.detail) from refused
    except RulesUnreadable as error:
        raise KeyRefused(KeyFault.RULE_UNREADABLE, detail=str(error)) from error
    except sent_log.SentLogUnusable as error:
        raise KeyRefused(KeyFault.RECORD_FAILED, detail=str(error)) from error
