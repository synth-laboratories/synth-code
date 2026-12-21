"""One-shot user submissions. A transport timeout is never permission to submit again."""
from __future__ import annotations

from typing import Literal

from pydantic import Field, model_validator

from .pairing import Id, Sha
from .state import Session
from .storage import Closed, key


class Submission(Closed):
    operation: Id
    epoch: Sha
    thread: Id
    route: Literal["inbox", "turn/start", "turn/steer"]
    expected_turn: Id | None = None
    text: str = Field(min_length=1, max_length=4096)

    @model_validator(mode="after")
    def valid(self):
        if not self.text.strip() or "\0" in self.text or len(self.text.encode()) > 4096:
            raise ValueError("message_invalid")
        if bool(self.expected_turn) != (self.route == "turn/steer"):
            raise ValueError("active_turn_required")
        return self


class Complete(Closed):
    id: Sha
    epoch: Sha
    thread: Id
    turn: Id


def _owner(session, head, thread):
    active = session.client.companion("status")
    if (not head.generation or active.get("generation") != head.generation
            or active.get("thread") != thread or active.get("status") != "active"):
        raise ValueError("destination_changed")


def _receipt(row):
    return {k: v for k, v in row.items() if k not in {"text", "digest"}}


def prepare(session: Session, item: Submission):
    """Enqueue for host pull, or claim the sole attempt on an already attached app-server."""
    identity = key(item.model_dump())
    attempted = False

    def claim(data, head, now):
        nonlocal attempted
        attempted = False
        _owner(session, head, item.thread)
        uid = key([head.scope, item.operation])
        messages = data.setdefault("submissions", {})
        previous = messages.get(uid)
        if previous:
            if previous["digest"] != identity:
                raise ValueError("operation_conflict")
            return _receipt(previous)
        for row in messages.values():
            if row["status"] == "in_doubt" and row["thread"] == item.thread:
                raise ValueError("submission_requires_reconciliation")
        queued = item.route == "inbox"
        row = {"id": uid, "epoch": item.epoch, "thread": item.thread, "route": item.route, "at": now,
               "status": "queued" if queued else "in_doubt", "expected_turn": item.expected_turn,
               "digest": identity}
        if queued:
            row["text"] = item.text
        messages[uid] = row
        attempted = not queued
        return _receipt(row)

    result = session.apply(claim, expected=item.epoch)
    return result | {"dispatch": attempted}


def delivered(session: Session, item: Complete):
    def confirm(data, head, now):
        _owner(session, head, item.thread)
        row = data.get("submissions", {}).get(item.id)
        if (not row or row["route"] == "inbox" or row["thread"] != item.thread or row["epoch"] != item.epoch
                or row.get("turn", item.turn) != item.turn or row["expected_turn"] not in (None, item.turn)):
            raise ValueError("submission_changed")
        if row["status"] == "in_doubt":
            row.update(status="accepted", turn=item.turn, accepted=now)
        return _receipt(row)
    # A real receipt can arrive after the next checkpoint. It can never create a fresh operation.
    return session.apply(confirm)


def inbox(session: Session):
    head, data = session.snapshot()
    return {"epoch": head.epoch, "messages": [
        {"id": row["id"], "text": row["text"], "at": row["at"]}
        for row in data.get("submissions", {}).values()
        if row["status"] == "queued" and row["epoch"] == head.epoch
    ]}


def acknowledge(session: Session, uid: str):
    def ack(data, head, now):
        row = data.get("submissions", {}).get(uid)
        if not row or row["route"] != "inbox" or row["epoch"] != head.epoch:
            raise ValueError("submission_unavailable")
        if row["status"] == "queued":
            row.update(status="acknowledged", accepted=now)
            row.pop("text")
        return _receipt(row)
    return session.apply(ack)


def recent(session: Session):
    head, data = session.snapshot()
    receipts = [_receipt(item) for item in data.get("submissions", {}).values()]
    return sorted([item | {"stale": item["epoch"] != head.epoch} for item in receipts],
                  key=lambda entry: entry["at"], reverse=True)[:8]
