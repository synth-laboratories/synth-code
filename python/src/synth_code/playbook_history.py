"""The typed reply of the ``{"op":"playbook","agent"}`` read (SYN-6432).

Mirrors the runtime's ``playbooks::read::PlaybookHistory``: one agent's
``agent.playbook`` revisions, oldest first. An agent whose first turn has not
seeded revision 1 yet has no revisions (``PlaybookHistory.current`` is ``None``).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class PlaybookRevision:
    revision: int
    author: str
    operation: str
    body: str


@dataclass(frozen=True)
class PlaybookHistory:
    agent: str
    document: str
    revisions: tuple[PlaybookRevision, ...]

    @property
    def current(self) -> PlaybookRevision | None:
        return self.revisions[-1] if self.revisions else None


def _field(record: dict, name: str, kind: type):
    value = record.get(name)
    if type(value) is not kind:
        raise ConnectionError(f"Invalid playbook reply: {name} is not {kind.__name__}")
    return value


def read_playbook_history(reply) -> PlaybookHistory:
    """Parse the daemon reply; a malformed reply is a ConnectionError, never a partial view."""
    if not isinstance(reply, dict) or not isinstance(reply.get("revisions"), list):
        raise ConnectionError("Invalid playbook reply from the local engine")
    revisions = []
    for record in reply["revisions"]:
        if not isinstance(record, dict):
            raise ConnectionError("Invalid playbook reply: revision is not an object")
        revisions.append(
            PlaybookRevision(
                _field(record, "revision", int),
                _field(record, "author", str),
                _field(record, "operation", str),
                _field(record, "body", str),
            )
        )
    numbers = [revision.revision for revision in revisions]
    if numbers != sorted(set(numbers)):
        raise ConnectionError("Invalid playbook reply: revisions are not ascending")
    return PlaybookHistory(
        _field(reply, "agent", str), _field(reply, "document", str), tuple(revisions)
    )
