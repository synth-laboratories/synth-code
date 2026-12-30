"""The one check before a project's text leaves in a model request: may this route get it, and the record that it did.

Actor: whoever asks a model, an agent or the notebook. Operation: one request. Resource: the project's text. Authority:
the person's rule and yes (`model_access`). `provider.adapter` and `notebook_model_access` call it right before a
request, so a rule that changes during a task holds from the next request on. When the rules or the record cannot be
used, nothing is sent. It needs the standard library alone, because the app's own Python has no more.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Final

from . import lab_package_approvals, model_access, sent_log
from .lab_package import Package, PackageCode, PackageRefused
from .model_access import Route
from .project_rules import Label, RulesUnreadable, rules_of

__all__ = ("MODEL_RULE_UNREADABLE", "SENT_LOG_UNUSABLE", "RequestRefused", "admit", "admit_all", "admit_package", "check_all")

MODEL_RULE_UNREADABLE: Final = "model_rule_unreadable"
SENT_LOG_UNUSABLE: Final = "sent_log_unusable"


class RequestRefused(ValueError):
    """Nothing was sent. `code` says which part refused, `detail` why, in the person's words."""

    def __init__(self, code: str, detail: str) -> None:
        self.code, self.detail = code, detail
        super().__init__(f"{code}: {detail}")


def admit(project: Path, route: Route, home: Path | None = None, environ: Mapping[str, str] | None = None, *,
          read: Label | None = None) -> None:
    """Let one request with PROJECT's text go to ROUTE and note it. READ as in :func:`admit_all`. Raises RequestRefused."""
    admit_all(project, (route,), home, environ, read=read)


def _decide_all(project: Path, routes: tuple[Route, ...], home: Path | None = None,
                environ: Mapping[str, str] | None = None, *,
                read: Label | None = None) -> tuple[Label, tuple[tuple[Route, model_access.AccessDecision], ...]]:
    try:
        rules, decisions = model_access.decide_routes(project, routes, home, environ, read=read)
        return rules.label, decisions
    except model_access.ModelClosed as error:
        raise RequestRefused(error.code, f"{error.reason} · {error.route.line}") from error
    except model_access.ModelAccessRequired as error:
        lines = "; ".join(route.line for route in error.routes)
        raise RequestRefused(error.code, f"{_why(project, home, environ, read)}{lines}") from error
    except (model_access.ModelAccessRefused, RulesUnreadable) as error:
        raise RequestRefused(MODEL_RULE_UNREADABLE, str(error)) from error


def admit_all(project: Path, routes: tuple[Route, ...], home: Path | None = None, environ: Mapping[str, str] | None = None, *,
              read: Label | None = None) -> None:
    """Let one request go that any of ROUTES may answer, and note each. One that is closed closes the request.

    READ is the strictest file that the text may come from: a session knows it. The notebook, a program with a key and
    what a run read in another project's notebook do not, so any labelled file that a program can open there counts.
    """
    label, decisions = _decide_all(project, routes, home, environ, read=read)
    try:
        for route, decision in decisions:
            sent_log.record(project, "request", route.provider, route.model, label,
                            tuple(company.id for company in route.trust.companies), home, environ,
                            rule=decision.allowed_rule)
    except sent_log.SentLogUnusable as error:
        raise RequestRefused(SENT_LOG_UNUSABLE, str(error)) from error


def check_all(project: Path, routes: tuple[Route, ...], home: Path | None = None, environ: Mapping[str, str] | None = None, *,
              read: Label | None = None) -> Label:
    """The question of :func:`admit_all` alone: nothing goes out by it and nothing is noted. Gives the label of the text."""
    return _decide_all(project, routes, home, environ, read=read)[0]


def admit_package(project: Path, route: Route, digest: str, holds_only: Callable[[Package], None]) -> None:
    """Let one request go to ROUTE with the text of one package of PROJECT, and note which files the lab has by it.

    The reason is the person's yes to the package named DIGEST: it opens this package for this model, also when the
    project is No training, and nothing else. HOLDS_ONLY refuses a request with anything more. Raises RequestRefused.
    """
    try:
        package = lab_package_approvals.require(project, digest)
        if (route.provider, route.model) != (package.lab.provider, package.lab.model):
            raise PackageRefused(PackageCode.LAB, "package_request", f"The package is for {package.lab.label}, not for {route.label}")
        holds_only(package)
        got = sent_log.PackageSent(digest, tuple((file.path, file.sha256, file.size) for file in package.files))
        sent_log.record(package.project, "request", route.provider, route.model, package.label,
                        tuple(company.id for company in route.trust.companies), package=got,
                        rule=f"lab-package:{digest[:12]}")
    except PackageRefused as refused:
        raise RequestRefused(refused.code.value, refused.cause) from refused
    except sent_log.SentLogUnusable as error:
        raise RequestRefused(SENT_LOG_UNUSABLE, str(error)) from error


def _why(project: Path, home: Path | None, environ: Mapping[str, str] | None, read: Label | None) -> str:
    """What a person needs to know when it is a labelled file, and not the project, that asks for their yes."""
    rules = rules_of(project, home, environ)
    if rules.with_text_of(read).label is rules.label:
        return ""
    return ("Files in this project have a stricter label · " if read is None else
            "This session read a file with a stricter label. Start a new session, or use another model · ")
