"""Structured Decision Cards for the Needs You inbox.

Converts drifted Chautauqua Lite statement locks, pending edit proposals, thread
approvals, delegated agent reviews, failed turns, and registered downstream gate
providers into typed, digest-bound Decision Cards with fail-closed resolution and
immutable audit receipts in the private `0700` owner directory.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from . import notebook_access as access
from . import notebook_chautauqua as chautauqua
from . import notebook_review as review
from . import notebook_threads as threads
from . import notebook_workspace as workspace
from .limits import LIMITS
from .notebook_agent_names import agent_names
from .notebook_lock import let_go
from .notebook_project import NotebookProject, _read, _write
from .notebook_theory_source import TheoryError

__all__ = (
    "CardAction", "CardActionStyle", "CardFact", "CardKind", "CardProvider",
    "CardResolver", "CardSeverity", "CardTarget", "DecisionCard", "DecisionCardError",
    "build_cards", "read_decision_log", "register_provider", "registered_providers",
    "resolve_card", "unregister_provider",
)

_LOG_FILE, _LOG_SCHEMA = "decision-card-log.json", "synth.decision-card-log.v1"
_DIGEST_RE = re.compile(r"^[a-f0-9]{64}\Z")
_MAX_TITLE_CHARS = LIMITS.notebook_attention_max_title_chars
_MAX_DIFF_LINES, _MAX_DIFF_CHARS, _MAX_RECEIPTS = 48, 3200, 1024
_MAX_RATIONALE_CHARS = LIMITS.notebook_decision_card_rationale_chars_max


class DecisionCardError(ValueError):
    """Fail-closed typed refusal for Decision Card operations."""

    def __init__(self, code: str, detail: str | None = None) -> None:
        self.code, self.detail = code, detail
        super().__init__(f"{code}: {detail}" if detail else code)


class CardKind(StrEnum):
    CHAUTAUQUA_DRIFT = "chautauqua_drift"
    PROPOSAL_APPROVAL = "proposal_approval"
    PAPER_GATE = "paper_gate"
    EXPERIMENT_GATE = "experiment_gate"
    WORKFLOW_GATE = "workflow_gate"
    OUTBOUND_GATE = "outbound_gate"
    GENERAL = "general"


class CardSeverity(StrEnum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    INFO = "info"


class CardActionStyle(StrEnum):
    PRIMARY = "primary"
    DANGER = "danger"
    SECONDARY = "secondary"


_SEVERITY_ORDER = {s: i for i, s in enumerate(CardSeverity)}
_KIND_ORDER = {k: i for i, k in enumerate(CardKind)}
_VALID_STYLES = frozenset(style.value for style in CardActionStyle)


@dataclass(frozen=True, slots=True)
class CardFact:
    label: str
    value: str
    def to_dict(self) -> dict[str, str]: return {"label": self.label, "value": self.value}


@dataclass(frozen=True, slots=True)
class CardTarget:
    panel: str
    params: Mapping[str, Any] = field(default_factory=dict)
    def to_dict(self) -> dict[str, Any]: return {"panel": self.panel, "params": dict(self.params)}


@dataclass(frozen=True, slots=True)
class CardAction:
    id: str
    label: str
    style: str
    rpc_method: str
    rpc_params: Mapping[str, Any] = field(default_factory=dict)
    requires_digest: str | None = None

    def __post_init__(self) -> None:
        if not self.id or not self.label or not self.rpc_method:
            raise DecisionCardError("card_invalid_params", "action requires id, label, rpc_method")
        if self.style not in _VALID_STYLES:
            raise DecisionCardError("card_invalid_params", f"invalid action style {self.style!r}")
        if self.requires_digest is not None and not _DIGEST_RE.fullmatch(self.requires_digest):
            raise DecisionCardError("card_invalid_params", "invalid requires_digest")

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "label": self.label, "style": self.style,
            "rpc_method": self.rpc_method, "rpc_params": dict(self.rpc_params),
            "requires_digest": self.requires_digest,
        }


@dataclass(frozen=True, slots=True)
class DecisionCard:
    id: str
    kind: CardKind
    severity: CardSeverity
    title: str
    subject: str
    status_label: str
    summary_facts: tuple[CardFact, ...]
    diff_preview: str
    target: CardTarget
    actions: tuple[CardAction, ...]
    target_digest: str
    created_at: str
    project_id: str = ""

    def __post_init__(self) -> None:
        if not self.id or not self.title:
            raise DecisionCardError("card_invalid_params", "card requires id and title")
        if not _DIGEST_RE.fullmatch(self.target_digest):
            raise DecisionCardError("card_invalid_params", "card target_digest must be sha256 hex")

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "kind": self.kind.value, "severity": self.severity.value,
            "title": self.title, "subject": self.subject, "status_label": self.status_label,
            "summary_facts": [fact.to_dict() for fact in self.summary_facts],
            "diff_preview": self.diff_preview, "target": self.target.to_dict(),
            "actions": [action.to_dict() for action in self.actions],
            "target_digest": self.target_digest, "created_at": self.created_at,
            "project_id": self.project_id,
        }


CardProvider = Callable[[NotebookProject, NotebookProject, Path, str, bool], Sequence[DecisionCard]]
CardResolver = Callable[
    [NotebookProject, NotebookProject, Path, DecisionCard, CardAction, Mapping[str, Any]],
    dict[str, Any] | None,
]
_PROVIDERS: dict[str, tuple[CardProvider, CardResolver | None]] = {}


def register_provider(
    name: str, builder: CardProvider, *, resolver: CardResolver | None = None
) -> None:
    """Register an extensible Decision Card provider (and optional domain resolver)."""
    if not isinstance(name, str) or not name.strip() or len(name) > 64:
        raise DecisionCardError("card_invalid_params", "invalid provider name")
    _PROVIDERS[name.strip()] = (builder, resolver)


def unregister_provider(name: str) -> None: _PROVIDERS.pop(name, None)
def registered_providers() -> tuple[str, ...]: return tuple(sorted(_PROVIDERS))
def _json_bytes(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _digest_payload(payload: object) -> str:
    digest = hashlib.sha256(_json_bytes(payload)).hexdigest()
    assert _DIGEST_RE.fullmatch(digest)
    return digest


def _clip(text: str, maximum: int = _MAX_TITLE_CHARS) -> str:
    clean = " ".join(str(text or "").split())
    return clean if len(clean) <= maximum else clean[: maximum - 1] + "…"


def _bound_diff(diff_text: str) -> str:
    if not diff_text:
        return ""
    lines = diff_text.splitlines()
    clipped = len(lines) > _MAX_DIFF_LINES
    joined = "\n".join(lines[:_MAX_DIFF_LINES])
    if len(joined) > _MAX_DIFF_CHARS:
        joined, clipped = joined[: _MAX_DIFF_CHARS - 1].rstrip(), True
    return f"{joined}\n…" if clipped else joined


def _show_action(action_id: str, label: str, panel: str, patch: Mapping[str, Any]) -> CardAction:
    return CardAction(action_id, label, CardActionStyle.SECONDARY.value, "ui/show",
                      {"panel": panel, "patch": dict(patch)})


def _resolve_action(
    card_id: str, action_id: str, label: str, digest: str,
    *, style: str = CardActionStyle.SECONDARY.value, extra: Mapping[str, Any] | None = None,
) -> CardAction:
    params = {"card_id": card_id, "action_id": action_id, "expected_digest": digest, **(extra or {})}
    return CardAction(action_id, label, style, "attention/resolve_card", params, requires_digest=digest)


def _open_owner_dir(owner: Path) -> int:
    try:
        info = owner.lstat()
    except OSError as exc:
        raise DecisionCardError("unsafe_owner", "owner directory unavailable") from exc
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise DecisionCardError("unsafe_owner", "owner directory must be private 0700")
    try:
        return os.open(owner, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise DecisionCardError("unsafe_owner", "failed to open owner directory") from exc


def _load_log(descriptor: int, owner: Path) -> dict[str, Any]:
    if not (owner / _LOG_FILE).is_file():
        return {"schema": _LOG_SCHEMA, "receipts": [], "dismissals": {}}
    try:
        parsed = json.loads(_read(descriptor, _LOG_FILE))
    except (json.JSONDecodeError, ValueError, OSError) as exc:
        raise DecisionCardError("card_store_corrupt", "unreadable decision-card-log.json") from exc
    if (
        not isinstance(parsed, dict) or parsed.get("schema") != _LOG_SCHEMA
        or not isinstance(parsed.get("receipts"), list)
        or not isinstance(parsed.get("dismissals"), dict)
    ):
        raise DecisionCardError("card_store_corrupt", "invalid decision-card-log.json shape")
    return parsed


def read_decision_log(owner: Path) -> dict[str, Any]:
    """Read the private owner decision-card receipt and dismissal log."""
    descriptor = _open_owner_dir(owner)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH)
        return _load_log(descriptor, owner)
    finally:
        let_go(descriptor)


def _append_receipt(
    owner: Path, receipt: dict[str, Any], *, dismissal: dict[str, Any] | None = None
) -> dict[str, Any]:
    descriptor = _open_owner_dir(owner)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        store = _load_log(descriptor, owner)
        store["receipts"].append(receipt)
        if len(store["receipts"]) > _MAX_RECEIPTS:
            store["receipts"] = store["receipts"][-_MAX_RECEIPTS:]
        if dismissal is not None:
            store["dismissals"][str(dismissal["card_id"])] = dismissal
        _write(descriptor, _LOG_FILE, _json_bytes(store))
        persisted = _load_log(descriptor, owner)
        if not persisted["receipts"] or persisted["receipts"][-1].get("receipt_id") != receipt["receipt_id"]:
            raise DecisionCardError("card_store_corrupt", "receipt readback mismatch")
        return receipt
    finally:
        let_go(descriptor)


def _block_excerpt(project: NotebookProject, block_id: str) -> str:
    for page in project.read().pages:
        for block in page.blocks:
            if block.id == block_id:
                return _clip(block.text, 96)
    return "Notebook block"


def _chautauqua_cards(source: NotebookProject, owner: Path, project_id: str) -> list[DecisionCard]:
    cards: list[DecisionCard] = []
    for drifted in chautauqua.drifted_locks(source, owner):
        lock_id, file, name = str(drifted["lock_id"]), str(drifted["file"]), str(drifted["name"])
        locked_sha, current_sha = str(drifted.get("statement_sha256") or ""), str(drifted.get("current_statement_sha256") or "")
        card_id = f"chautauqua:{lock_id}"
        digest = _digest_payload({"kind": CardKind.CHAUTAUQUA_DRIFT.value, "lock_id": lock_id, "file": file,
                                  "name": name, "locked_sha256": locked_sha, "current_sha256": current_sha or "missing"})
        raw_diff = str(drifted.get("statement_diff") or "")
        if not raw_diff and drifted.get("state") == chautauqua.LockState.LOCKED_MISSING.value:
            stmt = str(drifted.get("locked_statement") or "").strip()
            raw_diff = f"--- locked\n+++ missing\n-{stmt}" if stmt else ""
        nav = {"file": file, "name": name, "reveal": "chautauqua"}
        cards.append(DecisionCard(
            id=card_id, kind=CardKind.CHAUTAUQUA_DRIFT, severity=CardSeverity.CRITICAL,
            title=_clip(f"Statement drifted · {name}"), subject=f"{file} · {name}",
            status_label="Chautauqua Lite",
            summary_facts=(CardFact("File", file), CardFact("Locked SHA-256", locked_sha),
                           CardFact("Current SHA-256", current_sha or "Missing")),
            diff_preview=_bound_diff(raw_diff), target=CardTarget("theory", nav),
            actions=(
                _show_action("open_proof", "Open in Proof", "theory", nav),
                _resolve_action(card_id, "unlock", "Unlock statement", digest, style=CardActionStyle.DANGER.value,
                                extra={"file": file, "name": name, "expected_statement_sha256": locked_sha}),
                _resolve_action(card_id, "dismiss", "Dismiss / keep locked", digest),
            ),
            target_digest=digest, created_at=str(drifted.get("locked_at") or ""), project_id=project_id,
        ))
    return cards


def _proposal_cards(
    project: NotebookProject, source: NotebookProject, owner: Path, project_id: str, all_projects: bool
) -> list[DecisionCard]:
    edits, _ = review.ReviewStore(source, owner).pending(all_projects=all_projects)
    names, cards = agent_names(source, owner), []
    for edit in edits:
        proposal_id, pending_n = str(edit["proposal_id"]), int(edit.get("pending_count", 1))
        kind_raw, author_raw = str(edit.get("kind") or "block"), str(edit.get("agent_id") or edit.get("author") or "Reviewer")
        author = str(names.get(author_raw, author_raw))
        title = (_clip(str(edit.get("target") or "File edit")) if kind_raw == "file"
                 else "Notebook promotion" if kind_raw == "promote"
                 else _block_excerpt(project, str(edit.get("target") or "")))
        prefix = "Interrupted edit" if edit.get("interrupted") else "Proposed edit"
        digest = _digest_payload({"kind": CardKind.PROPOSAL_APPROVAL.value, "proposal_id": proposal_id,
                                  "pending_count": pending_n, "target": edit.get("target"), "interrupted": bool(edit.get("interrupted"))})
        patch = {"proposal_id": proposal_id, "promotion": None}
        cards.append(DecisionCard(
            id=f"proposal:{proposal_id}", kind=CardKind.PROPOSAL_APPROVAL, severity=CardSeverity.HIGH,
            title=title, subject=author, status_label=f"{prefix} · {pending_n}" if pending_n > 1 else prefix,
            summary_facts=(CardFact("Author", author), CardFact("Pending", str(pending_n))),
            diff_preview="", target=CardTarget("review", patch),
            actions=(_show_action("review_changes", "Review changes", "review", patch),),
            target_digest=digest, created_at=str(edit.get("created_at") or ""), project_id=project_id,
        ))
    return cards


def _decision_cards(
    project: NotebookProject, owner: Path, project_id: str, all_projects: bool
) -> list[DecisionCard]:
    inbox = threads.handle(project, owner, "inbox", {"all_projects": all_projects})
    cards: list[DecisionCard] = []
    for decision in inbox.get("decisions", []):
        did, tid, turn_id = str(decision["id"]), str(decision["thread_id"]), str(decision["turn_id"])
        d_proj, citations = str(decision["project_id"]), decision.get("citations") or []
        linked = (
            str(citations[0].get("proposal_id"))
            if citations and isinstance(citations[0], dict) and citations[0].get("proposal_id") else None
        )
        card_id = f"decision:{did}"
        digest = _digest_payload({
            "kind": "decision", "id": did, "thread_id": tid,
            "turn_id": turn_id, "description": decision.get("description"),
        })
        thread_title = _clip(decision.get("thread_title") or "Thread")
        facts = [CardFact("Thread", thread_title)]
        if citations:
            facts.append(CardFact("Evidence", str(len(citations))))
        if d_proj == project_id:
            actions = [CardAction("open_thread", "Open thread", CardActionStyle.SECONDARY.value,
                                  "ui/open_thread", {"thread_id": tid, "turn_id": turn_id})]
            if linked:
                actions.append(_show_action("review_edit", "Review edit", "review",
                                            {"proposal_id": linked, "promotion": None}))
            actions.extend((_resolve_action(card_id, "accept", "Acknowledge", digest),
                            _resolve_action(card_id, "reject", "Dismiss", digest)))
        else:
            actions = [CardAction("open_other_thread", "Open thread", CardActionStyle.SECONDARY.value,
                                  "ui/recent_thread", {"project_id": d_proj, "thread_id": tid})]
        panel = "review" if linked else "ask"
        patch = {"proposal_id": linked, "promotion": None} if linked else {"thread_id": tid, "focusTurn": turn_id}
        cards.append(DecisionCard(
            id=card_id, kind=CardKind.PROPOSAL_APPROVAL if linked else CardKind.GENERAL,
            severity=CardSeverity.HIGH, title=_clip(decision.get("description") or thread_title or "Decision"),
            subject=thread_title, status_label="Approval", summary_facts=tuple(facts), diff_preview="",
            target=CardTarget(panel, patch), actions=tuple(actions),
            target_digest=digest, created_at=str(decision.get("created_at") or ""), project_id=d_proj,
        ))
    return cards


def _access_cards(source: NotebookProject, owner: Path, project_id: str) -> list[DecisionCard]:
    delegated = access.handle(source, owner, "review/list", {})
    names = agent_names(source, owner)
    cards: list[DecisionCard] = []
    for entry in delegated.get("reviews", []):
        if entry.get("decision") != "pending":
            continue
        event_id, agent_id = str(entry["event_id"]), str(entry.get("agent_id") or "")
        agent_name = str(names.get(agent_id, agent_id or "Agent"))
        payload, is_scratch = entry.get("payload") or {}, entry.get("kind") == "complete"
        card_id = f"access:{event_id}"
        digest = _digest_payload({
            "kind": "access", "event_id": event_id, "agent_id": agent_id, "text": payload.get("text"),
        })
        patch = {"tab": "scratch", "scratchID": payload.get("target")} if is_scratch else {"tab": "inbox", "offset": 0}
        extra = {"event_id": event_id, "agent_id": agent_id}
        cards.append(DecisionCard(
            id=card_id, kind=CardKind.GENERAL, severity=CardSeverity.MEDIUM,
            title=_clip(payload.get("text") or agent_name), subject=agent_name,
            status_label="Scratchpad" if is_scratch else "Approval",
            summary_facts=(CardFact("Agent", agent_name),), diff_preview="",
            target=CardTarget("access", patch),
            actions=(
                _show_action("open_access", "Open scratchpad" if is_scratch else "Review details", "access", patch),
                _resolve_action(card_id, "acknowledge", "Acknowledge", digest, extra=extra),
                _resolve_action(card_id, "dismiss", "Dismiss", digest, extra=extra),
            ),
            target_digest=digest, created_at=str(entry.get("created_at") or ""), project_id=project_id,
        ))
    return cards


def _error_cards(
    project: NotebookProject, owner: Path, project_id: str, all_projects: bool
) -> list[DecisionCard]:
    cards: list[DecisionCard] = []
    with threads._database(owner, project) as db:
        sql = ("SELECT turn.id, turn.thread_id, turn.instruction, turn.error, "
               "thread.title AS thread_title, thread.project_id "
               "FROM turn JOIN thread ON thread.id = turn.thread_id WHERE turn.state = 'failed'")
        rows = (
            db.execute(sql + " ORDER BY turn.rowid DESC LIMIT 128").fetchall() if all_projects
            else db.execute(sql + " AND thread.project_id = ? ORDER BY turn.rowid DESC LIMIT 128", (project_id,)).fetchall()
        )
    for row in rows:
        turn_id, tid, t_proj = str(row["id"]), str(row["thread_id"]), str(row["project_id"])
        err_raw = str(row["error"] or "").replace("_", " ").strip()
        digest = _digest_payload({"kind": "error", "turn_id": turn_id, "thread_id": tid, "error": row["error"]})
        patch = {"thread_id": tid, "focusTurn": turn_id, "follow": False}
        action = (
            _show_action("inspect_turn", "Inspect", "ask", patch) if t_proj == project_id
            else CardAction("open_other_thread", "Open", CardActionStyle.SECONDARY.value,
                            "ui/recent_thread", {"project_id": t_proj, "thread_id": tid})
        )
        cards.append(DecisionCard(
            id=f"error:{turn_id}", kind=CardKind.GENERAL, severity=CardSeverity.HIGH,
            title=_clip(row["thread_title"] or row["instruction"] or "Thread"),
            subject=_clip(row["instruction"] or ""),
            status_label=_clip(f"Failed · {err_raw}" if err_raw else "Failed", 48),
            summary_facts=(), diff_preview="", target=CardTarget("ask", patch),
            actions=(action,), target_digest=digest, created_at="", project_id=t_proj,
        ))
    return cards


def build_cards(
    project: NotebookProject, owner: Path, *,
    all_projects: bool = False, order_ids: Sequence[str] | None = None, include_dismissed: bool = False,
) -> list[DecisionCard]:
    """Build structured Decision Cards for every pending Needs You item and registered provider."""
    project_id = project.read().project_id
    source = workspace.source_project(project, owner)
    cards: list[DecisionCard] = [
        *_chautauqua_cards(source, owner, project_id),
        *_proposal_cards(project, source, owner, project_id, all_projects),
        *_decision_cards(project, owner, project_id, all_projects),
        *_access_cards(source, owner, project_id),
        *_error_cards(project, owner, project_id, all_projects),
    ]
    for name in sorted(_PROVIDERS):
        cards.extend(_PROVIDERS[name][0](project, source, owner, project_id, all_projects))
    if not include_dismissed:
        dismissals = read_decision_log(owner).get("dismissals", {})
        cards = [c for c in cards if not (isinstance(dismissals.get(c.id), dict)
                                          and dismissals[c.id].get("target_digest") == c.target_digest)]
    if order_ids is not None:
        rank = {card_id: idx for idx, card_id in enumerate(order_ids)}
        cards.sort(key=lambda c: (0 if c.id in rank else 1, rank.get(c.id, 0),
                                  _SEVERITY_ORDER[c.severity], _KIND_ORDER[c.kind], c.id))
    else:
        cards.sort(key=lambda c: (_SEVERITY_ORDER[c.severity], _KIND_ORDER[c.kind], c.id))
    return cards


def _optional_text(value: Any, name: str, *, max_length: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, str) or len(value.strip()) > max_length:
        raise DecisionCardError("card_invalid_params", f"invalid {name}")
    return value.strip()


def _require_id(params: Mapping[str, Any], key: str, *, max_length: int = 256) -> str:
    value = params.get(key)
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > max_length:
        raise DecisionCardError("card_invalid_params", f"missing or invalid {key}")
    return value.strip()


def _dismissal_entry(
    card: DecisionCard, action: CardAction, project_id: str, author: str, rationale: str, now: str
) -> dict[str, Any]:
    return {"card_id": card.id, "project_id": project_id, "target_digest": card.target_digest,
            "action_id": action.id, "author": author, "rationale": rationale, "recorded_at": now}


def _execute_domain_action(
    project: NotebookProject, source: NotebookProject, owner: Path, project_id: str,
    card: DecisionCard, action: CardAction, params: Mapping[str, Any],
    *, author: str, rationale: str, now: str,
) -> tuple[dict[str, Any], str, dict[str, Any] | None]:
    if card.kind is CardKind.CHAUTAUQUA_DRIFT and action.id == "unlock":
        try:
            res = chautauqua.unlock_statement(source, owner, {
                "file": action.rpc_params["file"], "name": action.rpc_params["name"],
                "author": author, "rationale": rationale or "Unlocked via Needs you decision card",
                "expected_statement_sha256": action.rpc_params["expected_statement_sha256"],
            })
        except TheoryError as exc:
            raise DecisionCardError("card_stale_digest", str(exc)) from exc
        return res, "unlocked", None
    if card.kind is CardKind.CHAUTAUQUA_DRIFT and action.id == "dismiss":
        entry = _dismissal_entry(card, action, project_id, author, rationale or "Dismissed while keeping lock active", now)
        return {"kept_locked": True, "dismissed": True}, "dismissed_kept_locked", entry
    if card.id.startswith("decision:") and action.id in {"accept", "reject"}:
        res = threads.handle(project, owner, "decide", {"decision_id": card.id.removeprefix("decision:"), "decision": action.id})
        return res, action.id, None
    if card.id.startswith("access:") and action.id in {"acknowledge", "dismiss"}:
        decision = "acknowledged" if action.id == "acknowledge" else "dismissed"
        res = access.handle(source, owner, "review/decide", {
            "event_id": action.rpc_params["event_id"], "agent_id": action.rpc_params["agent_id"], "decision": decision})
        return res, decision, None
    for name in sorted(_PROVIDERS):
        resolver = _PROVIDERS[name][1]
        if resolver is not None and (maybe := resolver(project, source, owner, card, action, params)) is not None:
            return dict(maybe), str(maybe.get("outcome") or action.id), None
    if action.rpc_method.startswith("ui/"):
        return {"target": card.target.to_dict()}, "inspected", None
    if action.id == "dismiss":
        return {"dismissed": True}, "dismissed", _dismissal_entry(card, action, project_id, author, rationale or "Dismissed via decision card", now)
    raise DecisionCardError("card_action_unsupported", f"unsupported action {action.id}")


def resolve_card(
    project: NotebookProject, owner: Path, params: Mapping[str, Any]
) -> dict[str, Any]:
    """Validate card, action, and digest precondition; execute action and record immutable receipt."""
    if not isinstance(params, Mapping):
        raise DecisionCardError("card_invalid_params", "params must be a mapping")
    card_id = _require_id(params, "card_id")
    action_id = _require_id(params, "action_id", max_length=128)
    raw_all = params.get("all_projects", False)
    if type(raw_all) is not bool:
        raise DecisionCardError("card_invalid_params", "invalid all_projects")
    expected_digest = params.get("expected_digest")
    if expected_digest is not None and not isinstance(expected_digest, str):
        raise DecisionCardError("card_stale_digest", "invalid expected_digest type")
    if "author" in params:
        raise DecisionCardError("card_invalid_params", "a card is answered by the owner, not in a given name")
    author = "Owner"
    rationale = _optional_text(params.get("rationale"), "rationale", max_length=_MAX_RATIONALE_CHARS)

    project_id = project.read().project_id
    source = workspace.source_project(project, owner)
    card = next((c for c in build_cards(project, owner, all_projects=raw_all) if c.id == card_id), None)
    if card is None:
        raise DecisionCardError("card_not_found", f"unknown card {card_id}")
    action = next((a for a in card.actions if a.id == action_id), None)
    if action is None:
        raise DecisionCardError("card_action_not_found", f"unknown action {action_id}")
    if action.requires_digest is not None:
        if (
            not isinstance(expected_digest, str) or not _DIGEST_RE.fullmatch(expected_digest)
            or expected_digest != card.target_digest or expected_digest != action.requires_digest
        ):
            raise DecisionCardError("card_stale_digest", "target changed since card was rendered")
    elif expected_digest is not None and expected_digest != card.target_digest:
        raise DecisionCardError("card_stale_digest", "target changed since card was rendered")

    now = datetime.now(UTC).isoformat()
    domain_result, outcome, dismissal = _execute_domain_action(
        project, source, owner, project_id, card, action, params,
        author=author, rationale=rationale, now=now,
    )
    receipt_id = hashlib.sha256(
        _json_bytes([project_id, card.id, action.id, card.target_digest, now, outcome])
    ).hexdigest()[:16]
    receipt = {
        "receipt_id": receipt_id, "card_id": card.id, "kind": card.kind.value,
        "action_id": action.id, "project_id": project_id, "target_digest": card.target_digest,
        "expected_digest": expected_digest, "author": author, "rationale": rationale,
        "outcome": outcome, "recorded_at": now,
    }
    persisted = _append_receipt(owner, receipt, dismissal=dismissal)
    return {
        "resolved": True, "card_id": card.id, "action_id": action.id, "kind": card.kind.value,
        "target_digest": card.target_digest, "receipt": persisted, "result": domain_result,
    }
