"""Owner-private research thread delivery and decision inbox (SUB-874, SUB-1019)."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import notebook_tool_journal as tool_journal
from . import notebook_workspace_git as workspace_git
from .limits import LIMITS
from .notebook_project import NotebookProject, ProjectSnapshot, new_id
from .notebook_thread_schema import ThreadError, database as _database

__all__ = ["ThreadError", "check_codex_binding", "codex_target", "handle", "has_codex_binding", "queue_codex_steer", "thread_store"]

_MAX_TEXT = ANSWER_MAX = LIMITS.notebook_threads_max_text
_MAX_THREADS = LIMITS.notebook_threads_max_threads
_MAX_TURNS = LIMITS.notebook_threads_max_turns
_MAX_PAUSE_RECEIPTS = LIMITS.notebook_threads_max_pause_receipts
_MAX_FILTER_BYTES = LIMITS.notebook_threads_max_filter_bytes
_MAX_CITATIONS = LIMITS.notebook_threads_max_citations
_MAX_BRANCH_ITEMS = LIMITS.notebook_threads_max_branch_items
_ACTIVE = ("claimed", "delivered")

_SELECT = "SELECT *, EXISTS(SELECT 1 FROM question_thread WHERE thread_id=thread.id) AS reviewed_question FROM thread"


def _json(value: Any) -> str:
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, RecursionError) as exc:
        raise ThreadError("invalid_input", "expected JSON value") from exc


def _text(value: Any, field: str, *, maximum: int = _MAX_TEXT) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value or len(value) > maximum:
        raise ThreadError("invalid_input", field)
    return value


def _optional_text(value: Any, field: str, *, maximum: int = 256) -> str | None:
    return None if value is None else _text(value, field, maximum=maximum)


def _boolean(value: Any, field: str) -> bool:
    if type(value) is not bool:
        raise ThreadError("invalid_input", field)
    return value


def _selection(value: Any, snapshot: ProjectSnapshot) -> str | None:
    if value is None:
        return None
    if not isinstance(value, dict) or not set(value) <= {
        "kind",
        "revision",
        "target_id",
        "excerpt",
        "start",
        "end",
        "filters",
    }:
        raise ThreadError("invalid_selection", "unexpected selection fields")
    kind = value.get("kind")
    if kind not in ("block", "thread", "source", "theorem", "trial", "plot", "scratch", "view"):
        raise ThreadError("invalid_selection", "kind")
    if snapshot.revision != value.get("revision"):
        raise ThreadError("stale_selection", "project revision changed")
    target = _text(value.get("target_id"), "target_id", maximum=1024)
    excerpt = _text(value.get("excerpt"), "excerpt")
    if kind == "block":
        matches = [block for page in snapshot.pages for block in page.blocks if block.id == target]
        if len(matches) != 1:
            raise ThreadError("invalid_selection", "block unavailable")
        content = matches[0].text
        start, end = value.get("start", 0), value.get("end", len(content))
        if type(start) is not int or type(end) is not int or not 0 <= start < end <= len(content):
            raise ThreadError("invalid_selection", "range")
        if content[start:end] != excerpt:
            raise ThreadError("stale_selection", "excerpt changed")
    if "filters" in value and len(_json(value["filters"]).encode()) > _MAX_FILTER_BYTES:
        raise ThreadError("invalid_selection", "filter size")
    return _json(value)


_READ_ONLY_ACTIONS = frozenset({"list", "get", "branch", "inbox", "paused_groups", "plan_get"})


def has_codex_binding(project: NotebookProject, owner: Path, thread_id: str) -> bool:
    with _database(owner, project, write=False) as db:
        return db.execute("SELECT 1 FROM thread_codex_binding WHERE thread_id=?", (thread_id,)).fetchone() is not None


def codex_target(project: NotebookProject, owner: Path, thread_id: str, model: str) -> str:
    """An approval is valid only for the exact answer shown during review."""
    with _database(owner, project, write=False) as db:
        row = db.execute(
            "SELECT t.id FROM turn t JOIN codex_steer_target c ON t.id=c.turn_id "
            "WHERE t.thread_id=? AND c.model=? AND t.state='delivered'", (thread_id, model),
        ).fetchone()
        if row is None:
            raise ThreadError("unsupported_steer", "No matching Codex answer")
        return row["id"]


def queue_codex_steer(project: NotebookProject, owner: Path, params: dict, target: str) -> dict:
    snapshot = project.read()
    with _database(owner, project, write=True) as db:
        return _Store(db, snapshot).queue(params, reviewed_target=target)


def check_codex_binding(
    project: NotebookProject, owner: Path, thread_id: str, binding: str, *, claim: bool,
) -> None:
    """Only an approved turn can make the first binding. Serialize concurrent claims."""
    snapshot = project.read()
    with _database(owner, project, write=claim) as db:
        _Store(db, snapshot).thread(thread_id)
        if claim:
            db.execute(
                "INSERT INTO thread_codex_binding VALUES (?, ?) ON CONFLICT(thread_id) DO NOTHING",
                (thread_id, binding),
            )
        row = db.execute("SELECT binding FROM thread_codex_binding WHERE thread_id=?", (thread_id,)).fetchone()
        if row is not None and row["binding"] != binding:
            raise ThreadError("codex_account_changed", "This thread belongs to another Codex account")


def _record(row: sqlite3.Row, *, omit: tuple[str, ...] = ()) -> dict:
    result = {key: row[key] for key in row.keys() if key not in omit}  # noqa: SIM118
    for key in ("selection", "fork_selection", "citations"):
        if result.get(key) is not None:
            result[key] = json.loads(result[key])
    for key in ("manual_pause", "supports_steer", "reviewed_question"):
        if key in result:
            result[key] = bool(result[key])
    if "manual_pause" in result:
        result["paused"] = bool(result["manual_pause"] or result["pause_id"])
    if "request_json" in row.keys():  # noqa: SIM118 - sqlite3.Row iterates values
        # This is the request's proposed scope, never stored authorization.
        result["preferences"] = json.loads(row["request_json"]).get("preferences", {})
    return result


@dataclass(frozen=True, slots=True)
class _Store:
    db: sqlite3.Connection
    snapshot: ProjectSnapshot

    @property
    def project_id(self) -> str:
        return self.snapshot.project_id

    def thread(self, identity: Any, *, allow_reviewed: bool = False) -> sqlite3.Row:
        identity = _text(identity, "thread_id", maximum=128)
        row = self.db.execute(
            _SELECT + " WHERE id=? AND project_id=?",
            (identity, self.project_id),
        ).fetchone()
        if row is None:
            raise ThreadError("missing_thread", "thread unavailable in this project")
        if row["reviewed_question"] and not allow_reviewed:
            raise ThreadError("restricted_thread", "reviewed evidence only")
        return row

    def turn(self, identity: Any) -> sqlite3.Row:
        identity = _text(identity, "turn_id", maximum=128)
        row = self.db.execute(
            "SELECT turn.* FROM turn JOIN thread ON thread.id=turn.thread_id WHERE turn.id=? AND thread.project_id=?",
            (identity, self.project_id),
        ).fetchone()
        if row is None:
            raise ThreadError("missing_turn", "turn unavailable in this project")
        return row

    def create(self, params: dict, *, parent: sqlite3.Row | None = None) -> dict:
        if self.db.execute("SELECT count(*) FROM thread").fetchone()[0] >= _MAX_THREADS:
            raise ThreadError("thread_limit", "thread capacity")
        title = _text(params.get("title"), "title", maximum=256)
        analyst = _optional_text(params.get("analyst"), "analyst")
        steer = _boolean(params.get("supports_steer", False), "supports_steer")
        parent_turn = None
        selection = None
        base_revision = self.snapshot.revision
        if parent is not None:
            if params.get("turn_id") is not None:
                turn = self.turn(params["turn_id"])
                if turn["thread_id"] != parent["id"] or turn["state"] != "completed":
                    raise ThreadError("invalid_fork", "completed parent turn required")
                parent_turn = turn["id"]
                base_revision = turn["revision"]
            selection = _selection(params.get("selection"), self.snapshot)
            if parent_turn is None and selection is None:
                raise ThreadError("invalid_fork", "parent turn or selection required")
            if parent_turn is not None and selection is not None:
                raise ThreadError("invalid_fork", "choose a turn or a selection")
        identity = new_id()
        self.db.execute(
            "INSERT INTO thread(id,project_id,title,analyst,supports_steer,base_revision,parent_id,parent_turn_id,fork_selection) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                identity,
                self.project_id,
                title,
                analyst,
                steer,
                base_revision,
                parent["id"] if parent else None,
                parent_turn,
                selection,
            ),
        )
        if parent is not None:
            self.db.execute(
                "INSERT INTO thread_codex_binding SELECT ?, binding FROM thread_codex_binding WHERE thread_id=?",
                (identity, parent["id"]),
            )
        return {"thread": _record(self.thread(identity))}

    def list_threads(self, all_projects: bool) -> list[sqlite3.Row]:
        if all_projects:
            return list(self.db.execute(_SELECT + " ORDER BY rowid"))
        return list(
            self.db.execute(
                _SELECT + " WHERE project_id=? ORDER BY rowid",
                (self.project_id,),
            )
        )

    def list(self, params: dict) -> dict:
        all_projects = _boolean(params.get("all_projects", False), "all_projects")
        result = []
        for row in self.list_threads(all_projects):
            counts = dict(
                self.db.execute(
                    "SELECT state,count(*) FROM turn WHERE thread_id=? GROUP BY state",
                    (row["id"],),
                )
            )
            record = _record(row)
            record["turn_counts"] = counts
            result.append(record)
        return {"threads": result}

    def get(self, params: dict) -> dict:
        thread = self.thread(params.get("thread_id"), allow_reviewed=True)
        rows = self.db.execute(
            "SELECT turn.*,started AS started_at FROM turn LEFT JOIN turn_clock ON turn_id=turn.id WHERE thread_id=? ORDER BY turn.rowid", (thread["id"],))
        turns = [
            {**_record(row, omit=("request_json", "completion_json")), "tool_calls": tool_journal.calls(self.db, row["id"])}
            for row in rows
        ]
        decisions = [
            _record(row)
            for row in self.db.execute(
                "SELECT decision.* FROM decision JOIN turn ON turn.id=decision.turn_id WHERE turn.thread_id=? ORDER BY decision.rowid",
                (thread["id"],),
            )
        ]
        return {"thread": _record(thread), "turns": turns, "decisions": decisions}

    def branch(self, params: dict) -> dict:
        """Describe completed work at a fork without copying messages, authority or local jobs."""
        thread = self.thread(params.get("thread_id"))
        shared: dict[str, dict] = {}
        local: dict[str, dict] = {}
        proposals = []
        incomplete = False

        def files(rows, index):
            nonlocal incomplete
            for row in rows:
                selected = json.loads(row["selection"]) if row["selection"] else {}
                if selected.get("kind") not in ("theorem", "source", "trial"):
                    continue
                filters = selected.get("filters")
                if not isinstance(filters, dict):
                    continue
                digest = filters.get("sha256") or filters.get("source_digest")
                if (
                    not isinstance(digest, str)
                    or len(digest) != 64
                    or not set(digest) <= set("0123456789abcdef")
                ):
                    continue
                path = selected["target_id"]
                if path in index:
                    continue
                if len(index) == _MAX_BRANCH_ITEMS:
                    incomplete = True
                    break
                index[path] = {"path": path, "sha256": digest, "turn_id": row["id"]}

        # Stop each ancestor at the selected completed message. Later work in
        # the same conversation belongs to the other side of the fork.
        cursor = thread
        visited = set()
        while cursor["parent_turn_id"]:
            if len(visited) == _MAX_BRANCH_ITEMS:
                incomplete = True
                break
            parent = self.thread(cursor["parent_id"])
            common = self.turn(cursor["parent_turn_id"])
            if (
                parent["id"] in visited
                or common["thread_id"] != parent["id"]
                or common["state"] != "completed"
            ):
                raise ThreadError("invalid_branch", "invalid common turn")
            visited.add(parent["id"])
            files(
                self.db.execute(
                    """SELECT id,selection FROM turn WHERE thread_id=? AND state='completed'
                   AND rowid <= (SELECT rowid FROM turn WHERE id=?) AND selection IS NOT NULL
                   ORDER BY rowid DESC""",
                    (parent["id"], common["id"]),
                ),
                shared,
            )
            cursor = parent
        files(
            self.db.execute(
                """SELECT id,selection FROM turn WHERE thread_id=? AND state='completed'
               AND selection IS NOT NULL ORDER BY rowid DESC""",
                (thread["id"],),
            ),
            local,
        )
        for row in self.db.execute(
            """SELECT id,citations FROM turn WHERE thread_id=? AND state='completed'
               AND citations IS NOT NULL ORDER BY rowid DESC""",
            (thread["id"],),
        ):
            for citation in json.loads(row["citations"]):
                if isinstance(citation, dict) and isinstance(citation.get("proposal_id"), str):
                    if len(proposals) == _MAX_BRANCH_ITEMS:
                        incomplete = True
                        break
                    proposals.append({"proposal_id": citation["proposal_id"], "turn_id": row["id"]})
            if len(proposals) == _MAX_BRANCH_ITEMS:
                incomplete = True
                break
        return {
            "thread_id": thread["id"],
            "base_revision": thread["base_revision"],
            "parent_id": thread["parent_id"],
            "parent_turn_id": thread["parent_turn_id"],
            "shared_files": list(shared.values()),
            "local_files": list(local.values()),
            "proposals": proposals,
            "limited": incomplete,
        }

    def queue(self, params: dict, *, reviewed_target: str | None = None) -> dict:
        thread = self.thread(params.get("thread_id"))
        key = _text(params.get("idempotency_key"), "idempotency_key", maximum=128)
        instruction = _text(params.get("instruction"), "instruction")
        mode = params.get("mode", "queue")
        if mode not in ("queue", "steer"):
            raise ThreadError("invalid_input", "mode")
        request = {"instruction": instruction, "mode": mode, "selection": params.get("selection")}
        intent = params.get("intent", "answer")
        history = _boolean(params.get("include_history", False), "include_history")
        # No limit asks for the most the model can write. The preview checks a chosen one.
        limit = params.get("limit")
        chosen = limit is None or (type(limit) is int and limit >= 32)
        if intent not in ("answer", "edit", "scratch") or not chosen:
            raise ThreadError("invalid_input", "message options")
        context_selection = params.get("context_selection")
        if context_selection is not None and not isinstance(context_selection, dict):
            raise ThreadError("invalid_input", "context_selection")
        # Leave the default request unchanged for keys written before these options existed.
        if intent != "answer" or history or limit is not None or context_selection is not None:
            prefs = {"intent": intent, "include_history": history} | ({} if limit is None else {"limit": limit})
            if context_selection is not None:
                prefs["context_selection"] = context_selection
            request["preferences"] = prefs
        if "codex_route" in params:
            route = params["codex_route"]
            if not isinstance(route, dict) or set(route) != {"model", "effort", "service_tier"}:
                raise ThreadError("invalid_input", "Codex selection")
            prefs = request.setdefault("preferences", {})
            for name, value in route.items():
                prefs[name] = _text(value, name, maximum=256)
            prefs["provider"] = "codex"
        requested = _json(request)
        previous = self.db.execute(
            "SELECT * FROM turn WHERE thread_id=? AND idempotency_key=?",
            (thread["id"], key),
        ).fetchone()
        if previous is not None:
            if previous["request_json"] != requested:
                raise ThreadError("idempotency_conflict", "delivery key already used")
            return {"turn": _record(previous, omit=("request_json", "completion_json"))}
        selection = _selection(params.get("selection"), self.snapshot)
        if self.db.execute("SELECT count(*) FROM turn").fetchone()[0] >= _MAX_TURNS:
            raise ThreadError("turn_limit", "turn capacity")
        active = None
        if mode == "steer":
            if not thread["supports_steer"]:
                raise ThreadError("unsupported_steer", "thread does not support steering")
            active = self.db.execute(
                "SELECT id FROM turn WHERE thread_id=? AND mode='queue' AND state='delivered' ORDER BY rowid LIMIT 1",
                (thread["id"],),
            ).fetchone()
            if active is None:
                raise ThreadError("unsupported_steer", "no acknowledged active turn")
            current = self.db.execute(
                "SELECT turn_id FROM codex_steer_target WHERE turn_id=?", (active["id"],),
            ).fetchone()
            if reviewed_target != (current["turn_id"] if current else None):
                raise ThreadError("approval_changed", "The running answer changed")
        identity = new_id()
        self.db.execute(
            "INSERT INTO turn(id,thread_id,instruction,idempotency_key,request_json,revision,selection,mode,active_turn_id,state) VALUES(?,?,?,?,?,?,?,?,?,'queued')",
            (
                identity,
                thread["id"],
                instruction,
                key,
                requested,
                self.snapshot.revision,
                selection,
                mode,
                active["id"] if active else None,
            ),
        )
        return self.result(identity)

    def result(self, identity: str) -> dict:
        return {"turn": _record(self.turn(identity), omit=("request_json", "completion_json"))}

    def edit(self, params: dict, *, cancel: bool = False) -> dict:
        turn = self.turn(params.get("turn_id"))
        if cancel and turn["state"] == "canceled":
            return self.result(turn["id"])
        if turn["state"] != "queued":
            raise ThreadError("not_queued", "delivery already reserved")
        if not cancel and turn["mode"] == "steer" and self.db.execute(
            "SELECT 1 FROM codex_steer_target WHERE turn_id=?", (turn["active_turn_id"],)
        ).fetchone():
            raise ThreadError("approval_changed", "A changed message needs a new review")
        if cancel:
            self.db.execute("UPDATE turn SET state='canceled' WHERE id=?", (turn["id"],))
        else:
            self.db.execute(
                "UPDATE turn SET instruction=? WHERE id=?",
                (_text(params.get("instruction"), "instruction"), turn["id"]),
            )
        return self.result(turn["id"])

    def claim(self, params: dict) -> dict:
        thread = self.thread(params.get("thread_id"))
        if thread["manual_pause"] or thread["pause_id"]:
            return {"turn": None, "reason": "paused"}
        active = self.db.execute(
            "SELECT id, state FROM turn WHERE thread_id=? AND mode='queue' AND state IN ('claimed','delivered') ORDER BY rowid LIMIT 1",
            (thread["id"],),
        ).fetchone()
        if active is None:
            candidate = self.db.execute(
                "SELECT * FROM turn WHERE thread_id=? AND state='queued' ORDER BY rowid LIMIT 1",
                (thread["id"],),
            ).fetchone()
        else:
            steering = self.db.execute(
                "SELECT id FROM turn WHERE thread_id=? AND mode='steer' AND state IN ('claimed','delivered')",
                (thread["id"],),
            ).fetchone()
            if active["state"] != "delivered" or steering:
                return {"turn": None, "reason": "busy"}
            candidate = self.db.execute(
                "SELECT * FROM turn WHERE thread_id=? AND mode='steer' AND state='queued' ORDER BY rowid LIMIT 1",
                (thread["id"],),
            ).fetchone()
        if candidate is None:
            return {"turn": None}
        if "expected_id" in params and (
            candidate["id"] != params["expected_id"]
            or candidate["instruction"] != params.get("expected_instruction")
        ):
            return {"turn": None, "reason": "queue_changed"}
        if candidate["mode"] == "steer" and (
            active is None or candidate["active_turn_id"] != active["id"]
        ):
            self.db.execute(
                "UPDATE turn SET state='failed',error='steer_target_finished' WHERE id=?",
                (candidate["id"],),
            )
            return {"turn": None, "reason": "steer_target_finished"}
        if candidate["selection"] is not None and candidate["revision"] != self.snapshot.revision:
            self.db.execute(
                "UPDATE turn SET state='failed',error='stale_selection' WHERE id=?",
                (candidate["id"],),
            )
            return {"turn": None, "reason": "stale_selection"}
        self.db.execute("UPDATE turn SET state='claimed',claim_token=? WHERE id=?", (new_id(), candidate["id"]))
        self.db.execute("INSERT OR REPLACE INTO turn_clock VALUES(?,?)", (candidate["id"], time.time()))
        return self.result(candidate["id"])

    def delivery(self, action: str, params: dict) -> dict:
        turn = self.turn(params.get("turn_id"))
        token = _text(params.get("claim_token"), "claim_token", maximum=128)
        if token != turn["claim_token"]:
            raise ThreadError("delivery_fence", "claim token mismatch")
        if action == "ack":
            if turn["state"] in ("delivered", "completed", "failed"):
                return self.result(turn["id"])
            if turn["state"] != "claimed":
                raise ThreadError("delivery_fence", "turn not reserved")
            self.db.execute("UPDATE turn SET state='delivered' WHERE id=?", (turn["id"],))
            return self.result(turn["id"])
        if action == "complete":
            answer = _text(params.get("answer"), "answer")
            citations = params.get("citations", [])
            if (
                not isinstance(citations, list)
                or len(citations) > _MAX_CITATIONS
                or len(_json(citations).encode()) > _MAX_TEXT
            ):
                raise ThreadError("invalid_input", "citations")
            review = _boolean(params.get("review_required", False), "review_required")
            payload = _json(
                {
                    "action": action,
                    "answer": answer,
                    "citations": citations,
                    "review_required": review,
                }
            )
            state = "completed"
            error = None
        else:
            answer, citations, review = None, [], False
            error = _text(params.get("error"), "error", maximum=1024)
            payload = _json({"action": action, "error": error})
            state = "failed"
        if turn["state"] in ("completed", "failed"):
            if turn["completion_json"] != payload:
                raise ThreadError("delivery_conflict", "outcome already recorded")
            return self.result(turn["id"])
        if turn["state"] not in _ACTIVE:
            raise ThreadError("delivery_fence", "turn not reserved")
        self.db.execute(
            "UPDATE turn SET state=?,answer=?,citations=?,error=?,completion_json=? WHERE id=?",
            (state, answer, _json(citations), error, payload, turn["id"]),
        )
        if review:
            self.review({"turn_id": turn["id"], "description": "Review completed answer"})
        return self.result(turn["id"])

    def review(self, params: dict) -> dict:
        turn = self.turn(params.get("turn_id"))
        description = _text(params.get("description"), "description", maximum=4096)
        if turn["state"] != "completed":
            raise ThreadError("invalid_review", "completed turn required")
        existing = self.db.execute(
            "SELECT * FROM decision WHERE turn_id=?", (turn["id"],)
        ).fetchone()
        if existing:
            if existing["description"] != description:
                raise ThreadError("decision_conflict", "review already exists")
            return {"decision": _record(existing)}
        identity = new_id()
        self.db.execute(
            "INSERT INTO decision(id,turn_id,description,state) VALUES(?,?,?,'pending')",
            (identity, turn["id"], description),
        )
        return {
            "decision": _record(
                self.db.execute("SELECT * FROM decision WHERE id=?", (identity,)).fetchone()
            )
        }

    def decide(self, params: dict) -> dict:
        identity = _text(params.get("decision_id"), "decision_id", maximum=128)
        row = self.db.execute(
            "SELECT decision.* FROM decision JOIN turn ON turn.id=decision.turn_id JOIN thread ON thread.id=turn.thread_id WHERE decision.id=? AND thread.project_id=?",
            (identity, self.project_id),
        ).fetchone()
        if row is None:
            raise ThreadError("missing_decision", "decision unavailable")
        decision = params.get("decision")
        if decision not in ("accept", "reject"):
            raise ThreadError("invalid_input", "decision")
        if row["state"] not in ("pending", decision):
            raise ThreadError("decision_conflict", "decision already resolved")
        self.db.execute("UPDATE decision SET state=? WHERE id=?", (decision, identity))
        return {
            "decision": _record(
                self.db.execute("SELECT * FROM decision WHERE id=?", (identity,)).fetchone()
            )
        }

    def inbox(self, params: dict) -> dict:
        all_projects = _boolean(params.get("all_projects", False), "all_projects")
        sql = """SELECT decision.*,thread.project_id,thread.id AS thread_id,thread.title AS thread_title,
                 turn.revision,turn.citations FROM decision JOIN turn ON turn.id=decision.turn_id
                 JOIN thread ON thread.id=turn.thread_id WHERE decision.state='pending'"""
        args = ()
        if not all_projects:
            sql += " AND thread.project_id=?"
            args = (self.project_id,)
        decisions = [
            _record(row) for row in self.db.execute(sql + " ORDER BY decision.rowid", args)
        ]
        groups: dict[str, dict] = {}
        for decision in decisions:
            group = groups.setdefault(
                decision["thread_id"],
                {
                    "thread_id": decision["thread_id"],
                    "project_id": decision["project_id"],
                    "thread_title": decision["thread_title"],
                    "decision_ids": [],
                },
            )
            group["decision_ids"].append(decision["id"])
        return {
            "decisions": decisions,
            "pending_count": len(decisions),
            "groups": [
                {**group, "pending_count": len(group["decision_ids"])} for group in groups.values()
            ],
        }

    def paused_groups(self, params: dict) -> dict:
        """Recover this project's applied receipts without resuming work."""
        rows = self.db.execute(
            """SELECT r.id, r.all_projects, count(t.id) AS held
                 FROM pause_receipt AS r JOIN thread AS t ON t.pause_id=r.id
                WHERE r.project_id=? AND r.state='paused'
                GROUP BY r.id ORDER BY r.rowid DESC""",
            (self.project_id,),
        )
        return {
            "groups": [
                {
                    "pause_id": row["id"],
                    "all_projects": bool(row["all_projects"]),
                    "held": row["held"],
                }
                for row in rows
            ]
        }

    def pause_preview(self, params: dict) -> dict:
        if (
            self.db.execute("SELECT count(*) FROM pause_receipt").fetchone()[0]
            >= _MAX_PAUSE_RECEIPTS
        ):
            raise ThreadError("pause_limit", "pause receipt capacity")
        all_projects = _boolean(params.get("all_projects", False), "all_projects")
        rows = self.list_threads(all_projects)
        targets = [
            {"id": row["id"], "epoch": row["pause_epoch"]}
            for row in rows
            if not row["manual_pause"] and not row["pause_id"]
        ]
        continuing = []
        for row in rows:
            for turn in self.db.execute(
                "SELECT id,state FROM turn WHERE thread_id=? AND state IN ('claimed','delivered')",
                (row["id"],),
            ):
                continuing.append(
                    {
                        "thread_id": row["id"],
                        "turn_id": turn["id"],
                        "state": turn["state"],
                    }
                )
        identity = new_id()
        self.db.execute(
            "INSERT INTO pause_receipt VALUES(?,?,?,?,'preview')",
            (identity, self.project_id, all_projects, _json(targets)),
        )
        return {
            "preview_id": identity,
            "targets": targets,
            "continuing": continuing,
            "unsupported_controls": [
                "external jobs",
                "timers",
                "active execution cancellation",
            ],
        }

    def pause(self, action: str, params: dict) -> dict:
        identity = _text(
            params.get("preview_id" if action == "pause" else "pause_id"),
            "pause_id",
            maximum=128,
        )
        row = self.db.execute(
            "SELECT * FROM pause_receipt WHERE id=? AND project_id=?",
            (identity, self.project_id),
        ).fetchone()
        if row is None:
            raise ThreadError("missing_pause", "pause receipt unavailable")
        targets = json.loads(row["targets"])
        if action == "pause":
            if row["state"] == "paused":
                return {"pause_id": identity, "state": "paused"}
            if row["state"] != "preview":
                raise ThreadError("stale_pause", "preview no longer active")
            for target in targets:
                changed = self.db.execute(
                    "UPDATE thread SET pause_id=?,pause_epoch=pause_epoch+1 WHERE id=? AND pause_epoch=? AND manual_pause=0 AND pause_id IS NULL",
                    (identity, target["id"], target["epoch"]),
                ).rowcount
                if changed != 1:
                    raise ThreadError("stale_pause", "thread changed after preview")
            self.db.execute("UPDATE pause_receipt SET state='paused' WHERE id=?", (identity,))
            return {
                "pause_id": identity,
                "state": "paused",
                "paused": [target["id"] for target in targets],
            }
        if row["state"] == "resumed":
            return {"pause_id": identity, "state": "resumed"}
        if row["state"] != "paused":
            raise ThreadError("stale_pause", "pause not applied")
        resumed, preserved = [], []
        for target in targets:
            changed = self.db.execute(
                "UPDATE thread SET pause_id=NULL,pause_epoch=pause_epoch+1 WHERE id=? AND pause_id=?",
                (target["id"], identity),
            ).rowcount
            current = self.db.execute(
                "SELECT manual_pause FROM thread WHERE id=?", (target["id"],)
            ).fetchone()
            (resumed if changed and current and not current["manual_pause"] else preserved).append(
                target["id"]
            )
        self.db.execute("UPDATE pause_receipt SET state='resumed' WHERE id=?", (identity,))
        return {
            "pause_id": identity,
            "state": "resumed",
            "resumed": resumed,
            "preserved": preserved,
        }

    def set_paused(self, params: dict) -> dict:
        thread = self.thread(params.get("thread_id"), allow_reviewed=True)
        paused = _boolean(params.get("paused"), "paused")
        self.db.execute(
            "UPDATE thread SET manual_pause=?,pause_epoch=pause_epoch+1 WHERE id=?",
            (paused, thread["id"]),
        )
        return {"thread": _record(self.thread(thread["id"], allow_reviewed=True))}


@contextmanager
def thread_store(project: NotebookProject, owner: Path):
    """Use one private transaction for thread creation and its reviewed binding."""
    with _database(owner, project) as db:
        yield _Store(db, project.read())


def handle(project: NotebookProject, owner: Path, action: str, params: dict) -> dict:
    """Trusted local bridge for durable delivery and decision state."""
    if not isinstance(params, dict):
        raise ThreadError("invalid_input", "params")
    if action == "git_status":
        return workspace_git.git_status(project, owner, params)
    if action == "git_diff":
        return workspace_git.git_diff(project, owner, params)
    with _database(owner, project, write=action not in _READ_ONLY_ACTIONS) as db:
        store = _Store(db, project.read())
        if action == "plan_get":
            return workspace_git.plan_get(db, store.snapshot, store.thread, params)
        if action == "plan_update":
            return workspace_git.plan_update(db, store.snapshot, store.thread, params)
        if action == "fork":
            return store.create(params, parent=store.thread(params.get("thread_id")))
        if action in ("ack", "complete", "fail"):
            return store.delivery(action, params)
        if action == "cancel":
            return store.edit(params, cancel=True)
        if action in ("pause", "resume"):
            return store.pause(action, params)
        routes = {
            "create": store.create, "list": store.list, "get": store.get, "branch": store.branch,
            "queue": store.queue, "edit": store.edit, "claim": store.claim, "review": store.review,
            "decide": store.decide, "inbox": store.inbox, "pause_preview": store.pause_preview,
            "paused_groups": store.paused_groups, "set_paused": store.set_paused,
        }
        operation = routes.get(action)
        if operation is None:
            raise ThreadError("invalid_action", "unknown thread action")
        return operation(params)
