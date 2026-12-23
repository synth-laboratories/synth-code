"""A decision, its answer and its two delivery receipts share a run transaction.

A caller can ask, poll and acknowledge. Only the owner can answer. A reply is
data. It does not imply consent for a provider, a plugin, or a new operation.
"""
from __future__ import annotations

from typing import Literal

from pydantic import Field, model_validator

from . import evidence, preferences
from .pairing import Count, Id, Sha
from .state import Session
from .storage import Closed, canonical, key


class Ask(Closed):
    request: Id
    task: Id
    turn: Id
    epoch: Sha
    ref: dict
    prompt: Id
    consequence: Id
    choices: list[Id] = Field(min_length=2, max_length=6)
    deadline: Count
    blocked: bool = True
    supersedes: Sha | None = None

    @model_validator(mode="after")
    def validate_question(self):
        texts = [self.prompt, self.consequence, *self.choices]
        if (any(not x.strip() or x != x.strip() for x in texts)
                or any(len(x.encode()) > 96 for x in self.choices)
                or len({c.casefold() for c in self.choices}) != len(self.choices)
                or len(canonical(self.ref)) > 2048):
            raise ValueError("invalid_options")
        return self


class Answer(Closed):
    question: Sha
    epoch: Sha
    operation: Id
    choice: Id


def _for_host(session, row):
    """The task and turn come from the journal, never the request alone."""
    active = session.client.companion("status")
    field = "review_turn" if row.get("caller") == "advisor" and "read_seq" in row else "host_turn"
    return (active.get("status") == "active" and active.get("questions") is True
            and active.get("caller_run") == row["task"] and active.get(field) == row["turn"])


def _check(session, row, role):
    if role == "codex" and not _for_host(session, row):
        raise ValueError("question_scope_changed")
    evidence.open_ref(session.local, row["ref"], role)


def state(row, head, now):
    if row["epoch"] != head.epoch:
        return "stale"
    if "answer" in row:
        return "answered"
    if "superseded" in row:
        return "superseded"
    if now >= row["deadline"]:
        return "expired"
    if now < row.get("until", 0):
        return "deferred"
    return "waiting"


def _question(data, uid):
    row = data.get("questions", {}).get(uid)
    if not row:
        raise ValueError("question_missing")
    return row


def describe(session, row, head, now, role="owner"):
    """Return no cached prompt or citation after withdrawal."""
    status = state(row, head, now)
    result = {"id": row["id"], "status": status}
    if status in ("stale", "superseded"):
        return result
    try:
        _check(session, row, role)
    except (ValueError, OSError):
        return result | {"status": "unavailable"}
    public = ("epoch", "task", "turn", "prompt", "choices", "consequence", "caller",
              "deadline", "blocked", "ref", "created", "until", "read_seq")
    result.update({k: row[k] for k in public if k in row})
    result["requests"] = len(row["requests"])
    if "answer" in row:
        result["choice"] = row["answer"]["choice"]
        result["answer_id"] = row["answer"]["id"]
        if role == "owner":
            result["delivery"] = row["delivery"]
    return result


def compact(data):
    """Keep a receipt for the native card, never a second copy of its text.

    Only one native question can be current. A transiently unavailable backing
    grant hides that card without losing its answer or either acknowledgement.
    """
    projected = data.get("questions", {})
    native = [row for row in projected.values() if "read_seq" in row]
    if not native:
        return data
    latest = max(native, key=lambda row: row["read_seq"])
    receipt = {k: latest[k] for k in ("id", "until", "attention", "delivery", "superseded") if k in latest}
    if answer := latest.get("answer"):
        receipt["answer"] = {k: v for k, v in answer.items() if k != "choice"}
        receipt["index"] = latest["choices"].index(answer["choice"])
    return data | {"native_receipt": receipt,
                   "questions": {k: v for k, v in projected.items() if "read_seq" not in v}}


def project(data, head, proposal):
    """Merge a native question into the same state the Manager and mirrors read.

    The native request remains durable before any display attaches. A first
    answer, deferral or alert adopts the row as part of the run's CAS write.
    """
    if (not head.generation or proposal.get("generation") != head.generation
            or proposal.get("position") != head.position or proposal.get("epoch") != head.epoch):
        raise ValueError("revision_changed")
    accepted = Ask.model_validate({k: proposal[k] for k in (
        "task", "turn", "epoch", "ref", "prompt", "consequence", "choices", "deadline"
    )} | {"request": proposal["id"]})
    if (accepted.ref.get("sha256") != proposal["sha256"] or accepted.ref.get("project") != head.project
            or accepted.ref.get("authority") != "comparison"):
        raise ValueError("question_reference_changed")
    uid = accepted.request
    row = accepted.model_dump(exclude={"request"}) | {"caller": "advisor", "id": uid,
            "read_seq": proposal["read_seq"], "created": proposal["created"], "requests": [key(["advisor", uid])]}
    receipt = data.get("native_receipt", {})
    if receipt.get("id") == uid:
        row.update({k: receipt[k] for k in ("until", "attention", "delivery", "superseded") if k in receipt})
        if "answer" in receipt:
            index = receipt.get("index")
            if type(index) is not int or not 0 <= index < len(row["choices"]):
                raise ValueError("question_changed")
            row["answer"] = receipt["answer"] | {"choice": row["choices"][index]}
    active = data.setdefault("questions", {}).setdefault(uid, row)
    if any(active[k] != v for k, v in row.items() if k != "requests"):
        raise ValueError("question_changed")


def ask(session: Session, request: Ask, *, caller: Literal["advisor", "codex", "manager"]):
    if caller not in ("advisor", "codex", "manager"):
        raise ValueError("unknown_caller")
    role = "codex" if caller == "codex" else "owner"
    body = request.model_dump(exclude={"request"}) | {"caller": caller}
    uid = key(body)
    token = key([caller, request.request])

    def receive(data, head, now):
        _check(session, body, role)
        questions = data.setdefault("questions", {})
        for previous in questions.values():
            if token in previous["requests"]:
                if uid != previous.get("variants", {}).get(token, previous["id"]):
                    raise ValueError("request_conflict")
                return describe(session, previous, head, now, role)
        if not now < request.deadline <= now + 7 * 86400:
            raise ValueError("deadline_invalid")
        selected = data.get("selected", {})
        if selected.get("ref") != request.ref or selected.get("epoch") != head.epoch:
            raise ValueError("selection_changed")
        # A later retry can carry a fresh clock reading. Coalesce the same
        # open decision without extending its deadline or resetting attention.
        if uid not in questions and not request.supersedes:
            for prior in questions.values():
                if ("read_seq" in prior or state(prior, head, now) not in ("waiting", "deferred")
                        or any(prior.get(k) != v for k, v in body.items() if k != "deadline")):
                    continue
                if len(prior["requests"]) >= 32:
                    raise ValueError("request_group_full")
                prior["requests"].append(token)
                prior.setdefault("variants", {})[token] = uid
                prior["deadline"] = min(prior["deadline"], request.deadline)
                return describe(session, prior, head, now, role)
        if uid not in questions:
            if request.supersedes:
                old = _question(data, request.supersedes)
                if (old["caller"] != caller or old["task"] != request.task or
                        state(old, head, now) not in ("waiting", "deferred")):
                    raise ValueError("cannot_supersede")
                old["superseded"] = uid
            questions[uid] = body | {"id": uid, "created": now, "requests": []}
        row = questions[uid]
        if len(row["requests"]) >= 32:
            raise ValueError("request_group_full")
        row["requests"].append(token)
        return describe(session, row, head, now, role)

    return session.apply(receive, expected=request.epoch)


def answer(session: Session, reply: Answer):
    def accept(data, head, now):
        row = _question(data, reply.question)
        _check(session, row, "owner")
        uid = key([head.scope, reply.model_dump()])
        existing = row.get("answer")
        if existing:
            if existing["id"] != uid:
                raise ValueError("answer_conflict")
            return existing
        if any(q.get("answer", {}).get("operation") == reply.operation for q in data["questions"].values()):
            raise ValueError("operation_reused")
        status = state(row, head, now)
        if status not in ("waiting", "deferred"):
            raise ValueError("question_" + status)
        if reply.choice not in row["choices"]:
            raise ValueError("choice_not_offered")
        row["answer"] = reply.model_dump() | {"id": uid, "accepted": now}
        row["delivery"] = {"task": None}
        if head.generation and _for_host(session, row):
            row["delivery"]["host"] = None
        return row["answer"]

    return session.apply(accept, expected=reply.epoch)


def defer(session: Session, question, epoch, until: int | None):
    def delay(data, head, now):
        row = _question(data, question)
        _check(session, row, "owner")
        if state(row, head, now) not in ("waiting", "deferred"):
            raise ValueError("question_closed")
        if until is not None and (type(until) is not int or not now < until < row["deadline"]):
            raise ValueError("invalid_deferral")
        if row.get("until") != until:
            row["until"] = until or 0
            row.pop("attention", None)
        return describe(session, row, head, now)
    return session.apply(delay, expected=epoch)


def manage(session: Session, *, take=False, recap=False, surface="tui"):
    """At most one alert across mirrors. Polling without take never consumes one."""
    if surface not in {"tui", "floating", "rex", "text"}:
        raise ValueError("invalid_surface")
    def schedule(data, head, now):
        timing = preferences.current(session, head, data)["effective"]["timing"]
        rows = sorted(data.get("questions", {}).values(),
                      key=lambda x: (not x["blocked"], x["deadline"], x["created"], x["id"]))
        cards, available = [], []
        focused = data.get("blocks", {}).get(data.get("focus"), {}).get("epoch") == head.epoch
        blocked, continuing = set(), set()
        for row in rows:
            card = describe(session, row, head, now)
            cards.append(card)
            if card["status"] in ("waiting", "deferred"):
                (blocked if card["blocked"] else continuing).add(card["task"])
            if focused or card["status"] != "waiting" or row.get("attention"):
                continue
            if timing == "ask_now" and row["blocked"] or timing == "batch" and recap:
                available.append(row)
        if timing == "ask_now":
            available = available[:1]
        alert = None
        if take and available:
            ids = [row["id"] for row in available]
            alert = {"ids": ids, "at": now, "surface": surface, "timing": timing,
                     "id": key([head.scope, ids, head.revision, surface])}
            for row in available:
                row["attention"] = alert["id"]
        return {"epoch": head.epoch, "timing": timing, "questions": cards, "alert": alert,
                "focused": focused, "blocked_tasks": sorted(blocked), "continuing_tasks": sorted(continuing - blocked),
                "deferred": sum(card["status"] == "deferred" for card in cards),
                "waiting": sum(card["status"] == "waiting" for card in cards),
                "eligible": len(available), "pending_action": "owner_decision" if available else None}

    return session.apply(schedule)


def _authorized(session, row, head, recipient, task):
    if recipient == "task" and row["task"] == task:
        role = "owner"
    elif recipient == "host" and head.generation and task is None:
        role = "codex"
    else:
        return False
    if row["epoch"] != head.epoch or recipient not in row.get("delivery", {}):
        return False
    try:
        _check(session, row, role)
    except (OSError, ValueError):
        return False
    return True


def inbox(session: Session, recipient: str, task=None):
    head, data = session.snapshot()
    result = []
    for row in data.get("questions", {}).values():
        if (_authorized(session, row, head, recipient, task)
                and row["delivery"][recipient] is None):
            result.append({"id": row["answer"]["id"], "question": row["id"], "choice": row["answer"]["choice"],
                           **{k: row[k] for k in ("epoch", "task", "turn", "caller", "ref")}})
    return {"epoch": head.epoch, "answers": result}


def acknowledge(session: Session, recipient: str, uid: str, task=None):
    def ack(data, head, now):
        for row in data.get("questions", {}).values():
            if row.get("answer", {}).get("id") != uid or not _authorized(session, row, head, recipient, task):
                continue
            if row["delivery"][recipient] is None:
                row["delivery"][recipient] = now
            return {"answer": uid, "recipient": recipient, "acknowledged": row["delivery"][recipient]}
        raise ValueError("answer_unavailable")
    return session.apply(ack)
