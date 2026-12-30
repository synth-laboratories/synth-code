"""Private reviewed threads store references without inherited turns or tool access."""

from __future__ import annotations

from pathlib import Path

from . import notebook_question_handoff as review
from . import notebook_threads as threads
from .notebook_project import NotebookProject
from .notebook_question_records import scope_id
from .notebook_selection import LOCAL_AGENT

__all__ = ("handle", "read", "read_for_recipient")

_BINDING = ("citation_id", "agent_id", "grant_id", "approval_digest")


def _fields(params: dict, *extra: str) -> str:
    if not isinstance(params, dict) or params.keys() != {"thread_id", *extra}:
        raise ValueError("Invalid reviewed thread fields")
    if any(
        not isinstance(v, str) or not v.strip() or "\0" in v or len(v) > 256
        for k, v in params.items()
        if k != "instruction"
    ):
        raise ValueError("Invalid reviewed thread identity")
    return params["thread_id"]


def _deliver(project: NotebookProject, owner: Path, params: dict) -> dict:
    scope = scope_id(project, owner)
    revision = project.read().revision
    opened = review.handle(project, owner, "question_handoff_open", params)
    if opened["status"] != "opened":
        return opened
    # Concurrent approvals and a lost response must yield the same thread.
    with threads.thread_store(project, owner) as store:
        if store.snapshot.revision != revision or scope_id(project, owner) != scope:
            return {"status": "changed"}
        row = store.db.execute(
            "SELECT thread_id FROM question_thread WHERE scope_id=? AND approval_digest=?",
            (scope, opened["approval_digest"]),
        ).fetchone()
        if row is not None:
            thread_id = row["thread_id"]
        else:
            thread_id = store.create({"title": "Reviewed evidence"})["thread"]["id"]
            # Keep multiple reviews distinguishable without leaking a question or recipient.
            store.db.execute("UPDATE thread SET title=title || ' · ' || substr(id,1,6) WHERE id=?", (thread_id,))
            store.db.execute(
                """INSERT INTO question_thread(thread_id,scope_id,citation_id,agent_id,grant_id,approval_digest)
                   VALUES (?,?,?,?,?,?)""",
                (thread_id, scope, *(params[k] for k in _BINDING)),
            )
    packet = read(project, owner, thread_id)
    if packet["status"] != "opened":
        return packet
    return {"status": "delivered", "thread_id": thread_id}


def _lookup(project: NotebookProject, owner: Path, thread_id: str):
    scope = scope_id(project, owner)
    with threads.thread_store(project, owner) as store:
        row = store.db.execute(
            """SELECT q.*,t.pause_epoch FROM question_thread q JOIN thread t ON q.thread_id=t.id
               WHERE q.thread_id=? AND q.scope_id=? AND t.project_id=? AND t.manual_pause=0 AND t.pause_id IS NULL""",
            (thread_id, scope, store.project_id),
        ).fetchone()
        return dict(row) if row is not None else None


def read(project: NotebookProject, owner: Path, thread_id: str, *, recipient: dict | None = None) -> dict:
    """Only the approved excerpt set crosses the recipient boundary."""
    binding = _lookup(project, owner, thread_id)
    if not binding or (recipient is not None and any(binding[key] != value for key, value in recipient.items())):
        return {"status": "restricted"}
    params = {k: binding[k] for k in _BINDING}
    opened = review.handle(project, owner, "question_handoff_open", params)
    if opened["status"] != "opened":
        return opened
    if _lookup(project, owner, thread_id) != binding:
        return {"status": "restricted"}
    if recipient is not None:
        return {"status": "opened", "excerpts": opened["excerpts"]}
    with threads.thread_store(project, owner) as store:
        reply = store.db.execute(
            "SELECT instruction,model,answer FROM question_answer WHERE thread_id=? AND answer IS NOT NULL",
            (thread_id,),
        ).fetchone()
    if reply is not None:
        opened["reply"] = dict(reply)
    return {**opened, "can_answer": reply is None and binding["agent_id"] == LOCAL_AGENT}


def read_for_recipient(project: NotebookProject, owner: Path, params: dict) -> dict:
    thread_id = _fields(params, "agent_id", "grant_id")
    recipient = {k: params[k] for k in ("agent_id", "grant_id")}
    return read(project, owner, thread_id, recipient=recipient)


def handle(project: NotebookProject, owner: Path, action: str, params: dict) -> dict:
    if action == "question_handoff_deliver":
        return _deliver(project, owner, params)
    if action == "question_handoff_read":
        return read(project, owner, _fields(params))
    if action in ("question_handoff_answer_preview", "question_handoff_answer"):
        from . import notebook_question_answer as answer

        # The owner chooses the check explicitly. Never infer intent from arbitrary prose.
        if not isinstance(params, dict):
            raise ValueError("Invalid reviewed thread fields")
        values = dict(params)
        replication = "check" in values
        if replication and values.pop("check") != "replication":
            raise ValueError("Unknown evidence check")
        preview = action == "question_handoff_answer_preview"
        fields = ("instruction",) if preview else ("instruction", "approval_digest")
        thread_id = _fields(values, *fields)
        if preview:
            return answer.preview(project, owner, thread_id, values["instruction"], replication=replication)
        return answer.run(
            project, owner, thread_id, values["instruction"], values["approval_digest"], replication=replication
        )
    raise ValueError("Unknown citation review action")
