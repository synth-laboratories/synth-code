"""The plugins the author command can write by itself. It calls no model, so the set is closed."""

from __future__ import annotations

import re
from dataclasses import dataclass

from .models import AuthoringError, AuthoringErrorCode, AuthoringTemplate

__all__ = ("AUTHORED", "AuthoredTemplate", "template_for")


@dataclass(frozen=True, slots=True)
class AuthoredTemplate:
    """What a request has to name for this template to be its answer, and what it writes."""

    template: AuthoringTemplate
    plugin_id: str
    writes: str
    subject: re.Pattern[str]
    work: re.Pattern[str]

    def answers(self, request: str) -> bool:
        return self.subject.search(request) is not None and self.work.search(request) is not None


AUTHORED: tuple[AuthoredTemplate, ...] = (
    AuthoredTemplate(
        AuthoringTemplate.CRAFTAX_PAIRED_MONITOR,
        "craftax",
        "compares paired Craftax runs by seed and wakes Advisor on a gain",
        re.compile(r"\bcraftax\b", re.IGNORECASE),
        re.compile(r"\b(experiment|trial|run|seed|evaluat|surviv|achievement|compar|paired|confidence)", re.IGNORECASE),
    ),
)


def template_for(request: str, *, plugin_id: str | None) -> AuthoredTemplate:
    """The one template that does what the request names, or a refusal that lists them all."""
    for authored in AUTHORED:
        if authored.answers(request):
            return authored
    offered = "; ".join(f"{authored.template.value} ({authored.writes})" for authored in AUTHORED)
    raise AuthoringError(
        AuthoringErrorCode.TEMPLATE_UNAVAILABLE,
        plugin_id or "<unnamed>",
        f"no template writes this plugin, and this command calls no model; templates: {offered}",
        expected=", ".join(authored.template.value for authored in AUTHORED),
        actual=request[:200],
    )
