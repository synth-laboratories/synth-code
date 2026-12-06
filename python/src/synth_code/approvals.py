"""First-class owner approvals for model file writes.

Every pending write is an approval card rebuilt from journal state; approving
re-reads the proposal and refuses when the digest differs from the one shown.
There is no auto-approve: each card needs an explicit owner decision.
"""

from __future__ import annotations

import difflib
from dataclasses import dataclass, replace
from enum import Enum

PREVIEW_LINES = 12
DECISIONS_MAX = 10
OWNER = "local owner"
CARD_TITLE = "Approval required"
_DECISION_KINDS = {"effect.approved": "Approved", "effect.denied": "Denied"}
# `effect.denied` with `cancelled_by` (src/effect_delivery/store.rs) is the engine
# withdrawing a parked edit because its turn was cancelled, not a denial: say so.
CANCELLED_VERDICT = "Cancelled"
TURN_CANCELLED = "turn cancelled"
_LEGACY_KINDS = {
    "approval.requested": "Approval requested",
    "approval.resolved": "Approval resolved",
    "approval.closed": "Approval closed",
}



def pending_ids(view: dict) -> list[str]:
    """Effect ids from `owner_view.pending_effects`, entries or legacy bare ids."""
    return [e if isinstance(e, str) else e["effect_id"] for e in view["pending_effects"]]


def pending_tools(view: dict) -> dict[str, str]:
    """Daemon tool labels by effect id; older daemons sent the placeholder `file`."""
    return {
        e["effect_id"]: e["tool"]
        for e in view["pending_effects"]
        if isinstance(e, dict) and e.get("tool") not in (None, "file")
    }


def pending_actions(view: dict) -> dict[str, str]:
    """Daemon file actions (`create`/`replace`) by effect id, from `file_actions`.

    This is authoritative: the preview's `before_content` is only recorded for
    owner/turn edits, so a model `replace_file` has none and must not read as create.
    """
    return {
        e["effect_id"]: e["action"]
        for e in view["pending_effects"]
        if isinstance(e, dict) and e.get("action") in ("create", "replace")
    }

class ApprovalKey(Enum):
    APPROVE = "a"
    DENY = "d"
    VIEW = "v"


class ApprovalStale(ValueError):
    """The proposal changed after the owner saw it; the new card must be re-shown."""

    code = "approval_stale"

    def __init__(self, card: "ApprovalCard", shown: str):
        super().__init__(
            f"Edit {card.effect} changed since it was shown "
            f"(shown {shown[:12]}, now {card.digest[:12]}); review it again"
        )
        self.card = card
        self.shown = shown


class ApprovalsUnavailable(RuntimeError):
    """The daemon could not serve the approval queue; other surfaces keep working."""

    code = "approvals_unavailable"

    def __init__(self, cause: BaseException):
        super().__init__(f"Approvals unavailable · {type(cause).__name__}: {cause}")
        self.cause = cause


@dataclass(frozen=True, slots=True)
class ApprovalCard:
    effect: str
    path: str
    digest: str
    phase: str
    content: str
    before: str | None
    source_tool: str | None = None
    source_action: str | None = None

    @classmethod
    def from_preview(
        cls,
        effect: str,
        data: dict,
        source_tool: str | None = None,
        source_action: str | None = None,
    ) -> "ApprovalCard":
        return cls(
            effect=effect,
            path=data["name"],
            digest=data["digest"],
            phase=data["phase"],
            content=data["content"],
            before=data["before_content"],
            source_tool=source_tool,
            source_action=source_action,
        )

    @property
    def creates(self) -> bool:
        if self.source_action:
            return self.source_action == "create"
        return self.before is None

    @property
    def tool(self) -> str:
        if self.source_tool:
            return self.source_tool
        return "create_file" if self.creates else "replace_file"

    @property
    def size(self) -> str:
        after = len(self.content.encode())
        if self.before is None:
            return f"{after} B"
        return f"{len(self.before.encode())}→{after} B"

    def body(self) -> list[str]:
        """The complete preview: new file lines, or a unified diff before→after."""
        if self.before is None:
            return self.content.splitlines()
        return list(
            difflib.unified_diff(
                self.before.splitlines(),
                self.content.splitlines(),
                fromfile=f"{self.path} (before)",
                tofile=f"{self.path} (proposed)",
                lineterm="",
            )
        )


def _clip(line: str, width: int) -> str:
    return line if len(line) <= width else line[: max(width - 1, 0)] + "…"


def render_card(
    card: ApprovalCard,
    width: int,
    height: int,
    *,
    position: tuple[int, int] = (1, 1),
    full: bool = False,
) -> list[str]:
    """Render CARD into at most HEIGHT rows of at most WIDTH columns."""
    index, total = position
    action = "create" if card.creates else "replace"
    digest = card.digest[:12]
    effect_room = width - len(digest) - 3
    identity = f"{_clip(card.effect, effect_room)} · {digest}" if effect_room > 0 else digest
    header = [
        f"{CARD_TITLE} · {card.tool} · {action} · {index}/{total}",
        f"{card.path} · {card.size}",
        identity,
    ]
    hint = "a approve · d deny · v full diff"
    room = max(height - len(header) - 1, 0)
    lines = card.body()
    if not full:
        room = min(room, PREVIEW_LINES)
    shown = lines if len(lines) <= room else lines[: max(room - 1, 0)]
    if len(shown) < len(lines):
        shown = [*shown, f"… {len(lines) - len(shown)} more lines · v to view full diff"]
    rows = [*header, *shown, hint][: max(height, 0)]
    if height and rows[-1] != hint:
        rows[-1] = hint
    return [_clip(row, width) for row in rows]


class ApprovalQueue:
    """Pending cards in journal order, rebuilt from the daemon on every sync."""

    def __init__(self) -> None:
        self.cards: list[ApprovalCard] = []
        self.full = False

    def sync(self, client) -> None:
        """Rebuild the queue; raise ApprovalsUnavailable and keep the old cards on failure."""
        try:
            view = client.send("owner_view")
            tools, actions = pending_tools(view), pending_actions(view)
            cards = []
            for effect in pending_ids(view):
                data = client.send("preview", effect=effect)
                if data["phase"] in ("proposed", "approved"):
                    cards.append(ApprovalCard.from_preview(
                        effect, data, tools.get(effect), actions.get(effect)))
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise ApprovalsUnavailable(error) from error
        self.cards = cards
        self.full = False

    @property
    def focused(self) -> ApprovalCard | None:
        return self.cards[0] if self.cards else None

    @property
    def status(self) -> str:
        if not self.cards:
            return ""
        return f"waiting for your approval (1 of {len(self.cards)})"

    def render(self, width: int, height: int) -> list[str]:
        card = self.focused
        if card is None:
            return []
        return render_card(
            card, width, height, position=(1, len(self.cards)), full=self.full
        )

    def handle_key(self, client, key: str) -> str | None:
        """Apply a card key; return a status line, or None when the key is not ours."""
        card = self.focused
        if card is None:
            return None
        try:
            choice = ApprovalKey(key)
        except ValueError:
            return None
        if choice is ApprovalKey.VIEW:
            self.full = not self.full
            return None
        try:
            if choice is ApprovalKey.APPROVE:
                message = approve(client, card.effect, card.digest)
            else:
                message = deny(client, card.effect, card.digest)
        except ApprovalStale as stale:
            # The preview alone cannot say create vs replace; keep the daemon's labels.
            self.cards[0] = replace(
                stale.card, source_tool=card.source_tool, source_action=card.source_action
            )
            self.full = False
            return str(stale)
        self.cards.pop(0)
        self.full = False
        return message


def _current(client, effect: str, shown: str) -> ApprovalCard:
    card = ApprovalCard.from_preview(effect, client.send("preview", effect=effect))
    if card.digest != shown:
        raise ApprovalStale(card, shown)
    return card


def approve(client, effect: str, shown: str) -> str:
    """Approve EFFECT only if its digest still matches SHOWN, then apply it."""
    card = _current(client, effect, shown)
    client.send("approve", effect=effect, digest=shown)
    client.send("execute", effect=effect)
    return f"Approved · {card.path} · by {OWNER}"


def deny(client, effect: str, shown: str) -> str:
    card = _current(client, effect, shown)
    client.send("deny", effect=effect, digest=shown)
    return f"Denied · {card.path} · by {OWNER}"


def resolve_target(client, words: list[str]) -> tuple[str, str]:
    """Resolve `[EFFECT] [DIGEST]` against the pending queue."""
    if len(words) == 2:
        return words[0], words[1]
    pending = pending_ids(client.send("owner_view"))
    if len(words) == 1 and words[0] in pending:
        effect = words[0]
    elif len(words) == 1 and len(pending) == 1:
        return pending[0], words[0]
    elif not words and pending:
        effect = pending[0]
    else:
        raise ValueError("Usage: /approve [EFFECT] [DIGEST] · see /approvals")
    data = client.send("preview", effect=effect)
    return effect, data["digest"]


@dataclass(frozen=True, slots=True)
class Decision:
    verdict: str
    effect: str
    path: str
    at: str | None
    actor: str
    # Set when the effect was withdrawn by a turn cancel (`cancelled_by` turn id).
    cancelled_by: str | None = None

    def detail(self) -> str:
        """Everything after the verdict: `path · by actor[ · at]`, or
        `path · turn cancelled[ · at]` for an edit withdrawn by a turn cancel."""
        when = f" · {self.at}" if self.at else ""
        cause = TURN_CANCELLED if self.cancelled_by else f"by {self.actor}"
        return f"{self.path} · {cause}{when}"

    def line(self) -> str:
        return f"{self.verdict} · {self.detail()}"


DECISION_EVENT_KINDS = frozenset(_DECISION_KINDS) | frozenset(_LEGACY_KINDS)


def decision(event, targets: dict[str, str]) -> Decision | None:
    """The owner decision EVENT records, or None; remembers proposal targets in TARGETS.

    Daemon decisions may carry `{actor, at, digest, path}`; when absent the path
    falls back to the proposal's target and the time is omitted.
    """
    kind = event.get("kind")
    data = event.get("payload") or event.get("data") or {}
    effect = data.get("effect")
    if kind == "effect.proposed" and effect and data.get("target"):
        targets[effect] = data["target"]
    if kind in _DECISION_KINDS:
        cancelled_by = data.get("cancelled_by") if kind == "effect.denied" else None
        return Decision(
            verdict=CANCELLED_VERDICT if cancelled_by else _DECISION_KINDS[kind],
            effect=effect or "",
            path=data.get("path") or data.get("target") or targets.get(effect, effect or ""),
            at=data.get("at") or event.get("at"),
            actor=_actor(data.get("actor")) or OWNER,
            cancelled_by=cancelled_by,
        )
    if kind in _LEGACY_KINDS:
        return Decision(
            verdict=_LEGACY_KINDS[kind] + " (read-only)",
            effect=effect or "",
            path=data.get("method") or effect or "",
            at=event.get("at"),
            actor=data.get("actor") or "codex",
        )
    return None


def _actor(actor: str | None) -> str | None:
    """Wire actor ids read as people: `local_owner` → `local owner`."""
    return actor.replace("_", " ") if actor else None


def decisions(events, targets: dict[str, str] | None = None) -> list[Decision]:
    """Owner decisions in journal order, including read-only Codex-era approvals."""
    targets = dict(targets or {})
    return [found for event in events if (found := decision(event, targets))]


def listing(client, events=()) -> dict:
    """Pending cards plus recent decisions, as plain data for text or JSON."""
    queue = ApprovalQueue()
    queue.sync(client)
    return {
        "pending": [
            {
                "effect": card.effect,
                "tool": card.tool,
                "path": card.path,
                "action": "create" if card.creates else "replace",
                "size": card.size,
                "digest": card.digest,
                "phase": card.phase,
            }
            for card in queue.cards
        ],
        "decisions": [
            {"verdict": d.verdict, "effect": d.effect, "path": d.path, "at": d.at, "actor": d.actor,
             "cancelled_by": d.cancelled_by}
            for d in decisions(events)[-DECISIONS_MAX:]
        ],
    }


def format_listing(data: dict, *, full_digest: bool = False) -> str:
    pending = data["pending"]
    lines = [f"Pending approvals ({len(pending)})"]
    if not pending:
        lines.append("  none")
    for item in pending:
        description = f"  {item['effect']} · {item['tool']} · {item['path']} · {item['size']}"
        digest = item["digest"]
        if full_digest:
            lines.extend((description, f"    Digest: {digest}"))
        else:
            lines.append(f"{description} · {digest[:12]}")
    lines.append("Recent decisions")
    lines += [
        "  " + Decision(d["verdict"], d["effect"], d["path"], d["at"], d["actor"],
                        d.get("cancelled_by")).line()
        for d in data["decisions"]
    ] or ["  none"]
    return "\n".join(lines)
