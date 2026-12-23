"""Project registered native facts into the product's research readers."""

from __future__ import annotations

from .protocol import Event

__all__ = ["research_event"]

# The public journal preserves native source envelopes and sequence numbers.
# Research readers also support the product kinds written before registration.
_RESEARCH_KINDS = {
    ("artifacts", "artifacts.publication.recorded"): "artifacts.publication",
    ("artifacts", "artifacts.share.recorded"): "artifacts.share",
    ("artifacts", "artifacts.revoke.recorded"): "artifacts.revoke",
    ("experiment", "experiment.observation.recorded"): "experiment.observation",
    ("experiment", "experiment.paired_grade.recorded"): "experiment.paired_grade",
    ("research", "research.decision.recorded"): "core.decision",
    ("research", "research.panel.revised"): "research.panel.revised",
    ("research", "research.policy.selected"): "research.policy.selected",
    ("research", "research.recommendation.recorded"): "side.recommendation",
    ("tanha", "tanha.constraint.recorded"): "tanha.constraint",
    ("tanha", "tanha.constraint.revised"): "tanha.constraint.revised",
}


def research_event(event: Event) -> Event:
    if event["kind"] != "source.fact":
        return event

    envelope = event["payload"]
    dialect, kind = envelope.get("dialect"), envelope.get("kind")
    if not isinstance(dialect, str) or not isinstance(kind, str):
        return event
    if (
        envelope.get("source") != f"native-{dialect}"
        or type(envelope.get("dialect_version")) is not int
        or envelope["dialect_version"] != 1
    ):
        return event
    public_kind = _RESEARCH_KINDS.get((dialect, kind))
    if public_kind is None:
        return event
    body = envelope.get("payload")
    if not isinstance(body, dict):
        raise ConnectionError(f"Invalid {kind} payload at event {event['seq']}")
    return {**event, "kind": public_kind, "payload": body}
