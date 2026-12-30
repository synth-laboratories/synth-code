"""Typed slash-command registry entries, results and the Enter-on-completion rule."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, TypeAlias

from .edition import Edition, SubagentsPack
from .notify import NotifyChange

if TYPE_CHECKING:
    from .composer_failed import FailedAction

__all__ = [
    "INDEX_OPERATIONS",
    "Action",
    "AgentUi",
    "AgentUiPolicy",
    "AskFiles",
    "Cancel",
    "Command",
    "CommandResult",
    "CommandSpec",
    "Dock",
    "EnterCompletion",
    "Failed",
    "Feedback",
    "FollowLink",
    "Layout",
    "Link",
    "OpenRun",
    "Operate",
    "Overlay",
    "Panel",
    "PanelGroup",
    "Research",
    "RunOpening",
    "RunRefusal",
    "RunRefused",
    "SelectEvent",
    "Skills",
    "StatusRow",
    "Steer",
    "SwitchRun",
    "View",
    "Withdraw",
    "destructive_hint",
    "enter_completion",
]


# The words that can follow `/index`.
INDEX_OPERATIONS = ("ask", "reader", "list", "add", "remove", "refresh", "search", "open", "back")


@dataclass(frozen=True, slots=True)
class Command:
    """A resolved slash command: canonical name and its argument text, plus the run's
    subagents pack switch it was resolved under (the help overlay lists by it)."""

    name: str
    rest: str
    pack: SubagentsPack = SubagentsPack.OFF


@dataclass(frozen=True, slots=True)
class Overlay:
    """The command rendered text for the detail overlay."""

    text: str


@dataclass(frozen=True, slots=True)
class WorkflowInspection(Overlay):
    """A workflow detail that the terminal can reopen after leaving the overlay."""


@dataclass(frozen=True, slots=True)
class Dock:
    """The command's answer docks above the composer; the transcript stays in view (`/context`).

    ``render(width)`` lays the answer out for the pane width on every frame: lines of segments
    with ``text``, ``style`` and ``bold`` (`context_panel.Segment`). Esc closes the dock and the
    next submitted input replaces it.
    """

    render: Callable[[int], Sequence[Sequence[object]]]


@dataclass(frozen=True, slots=True)
class StatusRow:
    """The command's answer is one status-row line; the transcript stays as it was."""

    text: str


class View(Enum):
    """The command moves the terminal between its views; the loop owns the view state."""

    TRACE = "trace"  # open the journal timeline
    BACK = "back"  # close every inspection view (overlay, picker, trace) and return to the conversation
    SIDEBAR = "sidebar"  # toggle the side-agent inspector


class Action(Enum):
    """Terminal-owned actions that carry no argument; the loop holds the state each one needs."""

    DETACH = "detach"  # leave the run (/exit)
    RELOAD = "reload"  # restart the terminal on the same run (/layout reload)
    PICKER = "picker"  # open the command's picker (model, service tier, permissions, providers)
    COMPACT = "compact"  # checkpoint under the draft's operation id
    TRIAL = "trial"  # start the public-evidence comparison when no command is pending
    MANAGER = "manager"  # enter the separate Manager composer


class AgentUiPolicy(Enum):
    ON = "on"
    ASK = "ask"
    OFF = "off"


@dataclass(frozen=True, slots=True)
class AgentUi:
    """Store the agent-UI policy, then reload the terminal."""

    policy: AgentUiPolicy


@dataclass(frozen=True, slots=True)
class Layout:
    """Forward a mounted-view action to the terminal surfaces."""

    action: str


class PanelGroup(Enum):
    SIDE = "side"
    SUBAGENTS = "subagents"


@dataclass(frozen=True, slots=True)
class Panel:
    """Open GROUP, or close it when it is the open group."""

    group: PanelGroup
    close: bool


@dataclass(frozen=True, slots=True)
class SwitchRun:
    """The run is ready; the terminal hands it to the caller as the next run."""

    run: str


class RunOpening(Enum):
    """How `/new`, `/resume RUN` and `/fork` open a run; it names the pending row."""

    NEW = "new"
    RESUME = "resume"
    FORK = "fork"


@dataclass(frozen=True, slots=True)
class OpenRun:
    """Open RUN off the UI thread (SYN-6442); the drained answer is `SwitchRun` or `RunRefused`."""

    opening: RunOpening
    run: str


class RunRefusal(Enum):
    UNKNOWN_RUN = "unknown_run"  # /resume names a run the daemon never recorded
    RUN_EXISTS = "run_exists"  # /new or /fork names a run that already exists
    NOTHING_TO_FORK = "nothing_to_fork"  # /fork before Core ended its first answer


@dataclass(frozen=True, slots=True)
class RunRefused:
    """The daemon's run list refused the switch; the current run stays attached."""

    refusal: RunRefusal
    run: str

    def __str__(self) -> str:
        match self.refusal:
            case RunRefusal.UNKNOWN_RUN:
                return f"Unknown run · {self.run}"
            case RunRefusal.RUN_EXISTS:
                return f"Run already exists · {self.run}"
            case RunRefusal.NOTHING_TO_FORK:
                return "Nothing to fork yet"


@dataclass(frozen=True, slots=True)
class SelectEvent:
    """Inspect journal event SEQ; the terminal checks it against its cursor."""

    seq: int


@dataclass(frozen=True, slots=True)
class AskFiles:
    """Ask Index Lite QUESTION in the Research panel; a model reads, so it runs on a worker."""

    question: str
    source: str | None = None


class Link(Enum):
    CAUSE = "cause"
    GRADE = "grade"
    CONSTRAINT = "constraint"


@dataclass(frozen=True, slots=True)
class FollowLink:
    """Follow the shown event's LINK; with no event shown, run TEXT through the operator."""

    link: Link
    text: str


@dataclass(frozen=True, slots=True)
class Research:
    """Hand TEXT to the research feature's terminal handoff."""

    text: str


@dataclass(frozen=True, slots=True)
class Cancel:
    turn: str


@dataclass(frozen=True, slots=True)
class Steer:
    text: str


@dataclass(frozen=True, slots=True)
class Withdraw:
    position: str


@dataclass(frozen=True, slots=True)
class FillDraft:
    """Put `text` in the composer as a new request. The person sends it, or not."""

    text: str
    status: str
    overlay: str


@dataclass(frozen=True, slots=True)
class Failed:
    action: FailedAction


@dataclass(frozen=True, slots=True)
class Skills:
    """Run `/skills` TEXT on the worker (it may wait on `rex`); its answer opens the overlay."""

    text: str


@dataclass(frozen=True, slots=True)
class Operate:
    """Run TEXT through the headless operator (`terminal_commands.execute`)."""

    text: str


@dataclass(frozen=True, slots=True)
class Feedback:
    message: str


CommandResult: TypeAlias = (
    Overlay | Dock | StatusRow | View | Action | AgentUi | Layout | Panel | OpenRun | SelectEvent
    | FollowLink | Research | Cancel | Steer | Withdraw | Failed | Skills | Operate | NotifyChange | Feedback | AskFiles
    | FillDraft
)
# The client is the attached `client.Client`; typed loosely here to keep this module import-light.
Handler: TypeAlias = Callable[[Command, object], CommandResult]


@dataclass(frozen=True, slots=True)
class CommandSpec:
    """One registry entry. `arguments` is the usage schema: empty takes none, `[X]` is optional."""

    name: str
    arguments: str
    help: str
    aliases: tuple[str, ...] = ()
    # Destructive commands leave the run or open another one; they never run from a prefix.
    destructive: bool = False
    # Arguments the single-agent public edition offers, where they differ from beta's.
    public_arguments: str | None = None
    retain_draft: bool = True
    # First words that run another entry: `/approvals approve E` is `/approve E`.
    verbs: tuple[tuple[str, str], ...] = ()
    # Every entry names its handler: no slash command is dispatched outside the registry.
    handler: Handler = field(kw_only=True)

    @property
    def spellings(self) -> tuple[str, ...]:
        return (self.name, *self.aliases)

    @property
    def requires_argument(self) -> bool:
        return bool(self.arguments) and not self.arguments.startswith("[")

    def usage(self, name: str, edition: Edition = Edition.BETA) -> str:
        arguments = self.arguments
        if edition is Edition.PUBLIC and self.public_arguments is not None:
            arguments = self.public_arguments
        return f"/{name} {arguments}" if arguments else f"/{name}"


class EnterCompletion(Enum):
    """What Enter does with the highlighted completion."""

    RUN = "run"  # the draft becomes the completion and runs now
    FILL = "fill"  # the draft becomes the completion and waits for the owner


def enter_completion(draft: str, spelling: str, spec: CommandSpec) -> EnterCompletion:
    """Enter runs a completion only if it cannot surprise: an exact or harmless spelling."""
    if spelling == draft:
        return EnterCompletion.RUN
    # A match by description has not been spelled at all, so it runs only once the owner sees its name.
    if spec.destructive or spec.requires_argument or not spelling.startswith(draft):
        return EnterCompletion.FILL
    return EnterCompletion.RUN


def destructive_hint(spelling: str) -> str:
    return f"Enter again runs {spelling}"
