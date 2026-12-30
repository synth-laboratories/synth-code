"""Acting on an agent from the terminal: stop it, put its work right, message it, and keep a message that was not sent."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
from functools import partial
from uuid import uuid4

from .agent_incidents import AgentIncident
from .agent_labels import RECOVERY_KEY, Cause, Recovery
from .agent_panels import AgentPanelView
from .client import Client, Rejected
from .commands import Operate, StatusRow, Steer
from .composer_delivery import AuthoredInput
from .fault_words import failed_line
from .labels import refusal_words
from .live_turns import LiveTurns
from .side_panel import message_name
from .ui_worker import UiWorker
from .unfinished_work import resume_work, send_again

__all__ = [
    "NOT_SENT", "STOP_KEY", "AgentKeyOutcome", "UnsentMessage", "addressed", "agent_key", "message_draft", "message_refused",
    "unsent_message",
]

STOP_KEY = "x"
_ENTER = (10, 13)
# The commands whose text is a message to an agent.
_MESSAGES = ("/ask ", "/manager ")


@dataclass(frozen=True, slots=True)
class AgentKeyOutcome:
    status: str = ""
    # The composer text the key starts, or `None` to leave the composer alone.
    draft: str | None = None
    # What the key asks the daemon to do. It runs off the UI thread and answers on the status line.
    act: Callable[[], StatusRow] | None = None


def recover(client: Client, held: AgentIncident) -> StatusRow:
    """Put right what holds an agent up, as the Mac app's button does."""
    if held.recovery is Recovery.SEND_AGAIN:
        send_again(client, held.subject, uuid4().hex)
        return StatusRow("Sent again")
    resume_work(client, (held.subject,) if held.cause is Cause.PROVIDER_PAUSED else ())
    return StatusRow("Resumed")


def message_draft(agent: str) -> str:
    """The composer command that sends the text typed after it to `agent`."""
    return f"/ask {message_name(agent)} "


def addressed(result: object, live: LiveTurns) -> object:
    """`/ask NAME TEXT` as what it is for a subagent at work: a message into its running turn."""
    if not isinstance(result, Operate):
        return result
    verb, _, rest = result.text.partition(" ")
    agent, _, text = rest.strip().partition(" ")
    turn = live.message_turn(agent) if verb == "ask" else None
    return result if turn is None else Steer(f"--turn {turn} {text}")


# The runtime took nothing: the subagent's only turn is over or has not begun, or a limit was reached.
NOT_SENT = frozenset({
    "subagent_finished", "subagent_input_unsupported", "active_provider_turn_required", "invalid_steer",
    "steering_budget_exhausted",
})


# The runtime takes no message, although the terminal sees the turn open: that agent has not ended.
_NOT_NOW = frozenset({"subagent_input_unsupported", "active_provider_turn_required"})


def message_refused(error: BaseException, *, open_turn: bool = False) -> str | None:
    """The status for a message the runtime did not take; its text stays in the composer."""
    code = error.refusal["code"] if isinstance(error, Rejected) and error.refusal else None
    if open_turn and code in _NOT_NOW:
        return "Not sent · not during this turn"
    return f"Not sent · {refusal_words(code)}" if code in NOT_SENT else None


def addressee(command: str) -> str:
    """The agent that a message command names, or ""."""
    verb, _, rest = command.removeprefix("/").partition(" ")
    return rest.strip().partition(" ")[0] if verb == "ask" else ""


def agent_key(
    key: int | str, panels: AgentPanelView, live: LiveTurns, worker: UiWorker, client: Client, *, draft: str
) -> AgentKeyOutcome | None:
    """Act on the selected agent, or return `None` for a key this panel does not own.

    A draft in the composer owns every key: a letter typed into it must never stop an agent.
    The cancel names the selected agent's own turn, so it can never reach a later one.
    """
    if not panels.focused or panels.group not in ("side", "subagents") or draft:
        return None
    if panels.group == "side" and not panels.detail and key == "u" and panels.selected and client.viewer is None:
        panels.focused = False
        return AgentKeyOutcome(draft=f"/agents disable {message_name(panels.selected)}")
    if panels.group == "side" and not panels.detail and key in ("p", "d"):
        panels.focused = False
        return AgentKeyOutcome(draft="/providers" if key == "p" else "/agents all")
    if key == STOP_KEY and (stop := panels.stoppable()) is not None:
        name, turn = stop
        return AgentKeyOutcome(live.request_cancel(worker, client, turn, None, says=f"Stopping {name}"))
    if key == RECOVERY_KEY and (held := panels.recovery()) is not None:
        return AgentKeyOutcome("Sending…" if held.recovery is Recovery.SEND_AGAIN else "Resuming…",
                               act=partial(recover, client, held))
    if key in _ENTER and panels.detail and (agent := panels.messageable()) is not None:
        panels.focused = False
        return AgentKeyOutcome(draft=message_draft(agent))
    return None


@dataclass(frozen=True, slots=True)
class UnsentMessage:
    # The composer text to put back, under the id the next send must use.
    draft: AuthoredInput
    status: str


def unsent_message(command: str, operation: str, sent: Future, live: LiveTurns | None = None) -> UnsentMessage | None:
    """The message the runtime did not take, or `None` when it did or another command ran.

    A timeout means the message was taken and is still being answered. After a dropped connection
    nobody knows, so the text keeps its id and the runtime's own dedupe decides.
    """
    if not command.startswith(_MESSAGES) or sent.cancelled():
        return None
    error = sent.exception()
    if error is None or isinstance(error, TimeoutError):
        return None
    identity = operation if isinstance(error, ConnectionError) else uuid4().hex
    open_turn = live is not None and live.is_open(addressee(command))
    return UnsentMessage(AuthoredInput(command, identity, None),
                         message_refused(error, open_turn=open_turn) or failed_line("Not sent", error))
