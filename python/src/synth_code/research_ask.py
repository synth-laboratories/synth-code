"""Ask Index Lite a question about local files and read its reply as closed, typed values.

Three replies are results: an answer with quotes, "your files do not state this", and
"no file shares a word with it". Everything else is a refusal with its own next step. A
refusal is never shown as a result, and a failed question never becomes a search.
"""

from __future__ import annotations

import shlex
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import Any

from .commands import AskFiles
from .research_index_text import place
from .research_lite import ResearchLiteClient, ResearchLiteError, ResearchRefusalCode
from .research_process import StoppableCall, StopUnconfirmed

__all__ = [
    "AskOutcome", "AskRefusal", "AskResult", "ClosestPassage", "Quote", "Reader", "RefusalText",
    "ask", "ask_command", "ask_rpc", "place", "reader", "reader_command", "refusal_text", "set_reader",
]

# Index Lite reads at most twice, asks its model at most twice each time, and stops each
# model call after 120 seconds. Waiting a little longer lets its own typed timeout arrive.
RESEARCH_ASK_TIMEOUT_SECONDS = 495.0

_SOURCES = ("file", "forge", "rhodes")
_ASK_USAGE = "Usage: /index ask [--source file|forge|rhodes] QUESTION"
_READER_USAGE = "Usage: /index reader [off | PROVIDER MODEL [EFFORT]]"


class AskOutcome(StrEnum):
    ANSWERED = "answered"
    NO_ANSWER = "no_answer"
    NO_MATCH = "no_match"


class AskRefusal(StrEnum):
    """Why a question got no result. Values are the codes Index Lite and its bridge send."""

    NOT_INSTALLED = "not_installed"
    PLUGIN_DISABLED = "plugin_disabled"
    ASK_UNSUPPORTED = "unknown_operation"
    NO_READER = "no_reader"
    INVALID_READER = "invalid_reader"
    INVALID_QUERY = "invalid_query"
    INVALID_SOURCE = "invalid_source"
    CHANGED = "changed"
    MISSING = "missing"
    WITHDRAWN = "withdrawn"
    WITHDRAWN_OR_MISSING = "withdrawn_or_missing"
    INACCESSIBLE = "inaccessible"
    DENIED = "denied"
    UNVERIFIED_ANSWER = "unverified_answer"
    READER_NOT_INSTALLED = "synth_code_unavailable"
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    PROVIDER_REFUSED = "provider_refused"
    PROVIDER_TIMED_OUT = "provider_timed_out"
    PROVIDER_EXITED = "provider_exit"
    CLI_TIMEOUT = "cli_timeout"
    CLI_FAILED = "cli_failed"
    STOP_UNCONFIRMED = "stop_unconfirmed"
    MALFORMED_RESPONSE = "malformed_response"


@dataclass(frozen=True, slots=True)
class RefusalText:
    """What a person reads: what happened, then what to do about it."""

    code: str
    happened: str
    next_step: str


_REFUSALS: Mapping[AskRefusal, tuple[str, str]] = {
    AskRefusal.NOT_INSTALLED: ("Index is not installed.", "Install Index, then ask again."),
    AskRefusal.PLUGIN_DISABLED: ("Index is off in this workspace.", "Run /research enable index, then ask again."),
    AskRefusal.ASK_UNSUPPORTED: ("This Index is too old to answer questions.", "Update Index, then ask again. /index search still works."),
    AskRefusal.NO_READER: ("No model may read your files yet, so nothing was read.", "Choose one with /index reader PROVIDER MODEL (provider: synth or codex), then ask again."),
    AskRefusal.INVALID_READER: ("Index does not accept this reader.", "Use provider synth or codex, a model name, and effort minimal, low, medium, high or xhigh."),
    AskRefusal.INVALID_QUERY: ("Index cannot search for this question.", "Use a shorter question that names what you are looking for."),
    AskRefusal.INVALID_SOURCE: ("This is not a kind of source.", "Use --source file, forge or rhodes."),
    AskRefusal.CHANGED: ("A file changed while it was being read, so the answer was dropped.", "Ask again to read the current text."),
    AskRefusal.MISSING: ("A file that was read is no longer there, so the answer was dropped.", "Restore the file or run /index refresh, then ask again."),
    AskRefusal.WITHDRAWN: ("A file that was read is no longer shared with Index.", "Run /index add PATH to share it again, then ask again."),
    AskRefusal.WITHDRAWN_OR_MISSING: ("A saved record that was read is no longer available.", "Turn its plugin on with /research enable forge or rhodes, then ask again."),
    AskRefusal.INACCESSIBLE: ("A file that was read cannot be opened now.", "Check that you can open the file, then ask again."),
    AskRefusal.DENIED: ("Index may not read one of these paths.", "Share a normal file or folder inside this workspace with /index add PATH."),
    AskRefusal.UNVERIFIED_ANSWER: ("The model misquoted your files twice, so its answer is not shown.", "Ask again, or choose another model with /index reader PROVIDER MODEL."),
    AskRefusal.READER_NOT_INSTALLED: ("Index cannot find an installed Synth Code to reach the model.", "Install Synth Code, then ask again."),
    AskRefusal.PROVIDER_UNAVAILABLE: ("The model gave no reply.", "Check your sign-in for that provider, then ask again."),
    AskRefusal.PROVIDER_REFUSED: ("The model provider refused the request.", "Check your sign-in and limits, or choose another model with /index reader PROVIDER MODEL."),
    AskRefusal.PROVIDER_TIMED_OUT: ("The model took too long to reply.", "Ask again, or choose a faster model with /index reader PROVIDER MODEL."),
    AskRefusal.PROVIDER_EXITED: ("The program that reaches the model stopped early.", "Ask again. If it repeats, choose another model with /index reader PROVIDER MODEL."),
    AskRefusal.CLI_TIMEOUT: ("Index did not finish in time and was stopped.", "Ask again."),
    AskRefusal.CLI_FAILED: ("Index could not run.", "Reinstall Index, then ask again."),
    AskRefusal.STOP_UNCONFIRMED: ("Index was told to stop but did not confirm it.", "A model may still be reading. Look for a running synth-research process before you ask again."),
    AskRefusal.MALFORMED_RESPONSE: ("Index sent a reply this version cannot read, so it is not shown.", "Update Synth Code and Index to matching versions."),
}


def refusal_text(error: ResearchLiteError) -> RefusalText:
    """Explain a refusal. A code this version does not know is still a refusal, not a result."""
    code = str(error.code)
    if code in set(AskRefusal):
        return RefusalText(code, *_REFUSALS[AskRefusal(code)])
    shown = code if code.isidentifier() else ResearchRefusalCode.CLI_FAILED.value
    if shown.startswith("provider_"):
        happened, next_step = _REFUSALS[AskRefusal.PROVIDER_REFUSED]
        return RefusalText(shown, f"{happened[:-1]} ({shown}).", next_step)
    return RefusalText(shown, f"Index stopped before it had a result ({shown}).", "Ask again. If it repeats, report this code.")


@dataclass(frozen=True, slots=True)
class Quote:
    """Text copied from a source, and where it starts."""

    ref: str
    sha: str
    offset: int
    line: int
    quote: str
    shows: str = ""  # The part of the source it is from, such as "Result".


@dataclass(frozen=True, slots=True)
class ClosestPassage:
    """A passage that was read and does not state the answer."""

    ref: str
    sha: str
    offset: int
    line: int
    heading: str
    shows: str = ""


@dataclass(frozen=True, slots=True)
class AskResult:
    question: str
    outcome: AskOutcome
    answer: str | None
    evidence: tuple[Quote, ...]
    closest: tuple[ClosestPassage, ...]
    passages_read: int
    passages_unread: int = 0  # Index Lite before 2026-12-22 does not send it.

    def __post_init__(self) -> None:
        """Refuse a reply whose parts disagree, such as an answer without a quote."""
        match self.outcome:
            case AskOutcome.ANSWERED:
                agrees = bool(self.answer and self.answer.strip()) and bool(self.evidence) and self.passages_read > 0
            case AskOutcome.NO_ANSWER:
                agrees = self.answer is None and not self.evidence and self.passages_read > 0
            case AskOutcome.NO_MATCH:
                agrees = self.answer is None and not self.evidence and not self.closest and self.passages_read == 0
        if not agrees:
            raise _malformed()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class Reader:
    """The model the owner lets read passages from approved sources."""

    provider: str
    model: str
    effort: str


def _malformed() -> ResearchLiteError:
    return ResearchLiteError(ResearchRefusalCode.MALFORMED_RESPONSE, plugin="index")


def _count(value: Any) -> int:
    if type(value) is not int or value < 0:
        raise _malformed()
    return value


def _quote(raw: Any) -> Quote:
    match raw:
        case {"ref": str(ref), "sha": str(sha), "offset": offset, "line": line, "quote": str(quote), **rest} if ref and sha and quote.strip():
            return Quote(ref, sha, _count(offset), _count(line), quote, str(rest.get("shows") or ""))
    raise _malformed()


def _closest(raw: Any) -> ClosestPassage:
    match raw:
        case {"ref": str(ref), "sha": str(sha), "offset": offset, "line": line, "heading": str(heading), **rest} if ref and sha:
            return ClosestPassage(ref, sha, _count(offset), _count(line), heading, str(rest.get("shows") or ""))
    raise _malformed()


def _result(question: str, raw: Any) -> AskResult:
    match raw:
        case {
            "outcome": str(outcome), "answer": (str() | None) as answer, "evidence": [*evidence],
            "closest": [*closest], "passages_read": passages_read, **rest,
        } if outcome in set(AskOutcome):
            return AskResult(
                question, AskOutcome(outcome), answer, tuple(map(_quote, evidence)),
                tuple(map(_closest, closest)), _count(passages_read), _count(rest.get("passages_unread", 0)),
            )
    raise _malformed()


def _reader(raw: Any) -> Reader | None:
    match raw:
        case None:
            return None
        case {"provider": str(provider), "model": str(model), "effort": str(effort)}:
            return Reader(provider, model, effort)
    raise _malformed()


def ask(client: ResearchLiteClient, question: str, source: str | None = None, *, call: StoppableCall | None = None) -> AskResult:
    """Have the owner's reader answer from approved sources. This can take minutes.

    Raises `CallStopped` when another thread stops `call`.
    """
    payload = {"query": question} | ({"source": source} if source is not None else {})
    run = (call or StoppableCall()).run
    try:
        raw = client.invoke("index", "ask", payload, timeout_seconds=RESEARCH_ASK_TIMEOUT_SECONDS, run=run)
    except OSError as error:
        raise ResearchLiteError(ResearchRefusalCode.CLI_FAILED, plugin="index") from error
    except StopUnconfirmed as error:
        raise ResearchLiteError(AskRefusal.STOP_UNCONFIRMED, plugin="index") from error
    return _result(question, raw)


def reader(client: ResearchLiteClient) -> Reader | None:
    return _reader(client.invoke("index", "reader", {}))


def set_reader(client: ResearchLiteClient, chosen: Reader | None) -> Reader | None:
    """Choose the model that may read approved passages, or None to stop all reading."""
    current = _reader(client.invoke("index", "reader", {"off": True} if chosen is None else asdict(chosen)))
    if current != chosen:
        raise _malformed()
    return current


def ask_command(rest: str) -> AskFiles:
    """Parse the text after `/index ask`."""
    question, source = rest.strip(), None
    if question.startswith("--source"):
        words = question.split(maxsplit=2)
        if len(words) != 3 or words[0] != "--source" or words[1] not in _SOURCES:
            raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, _ASK_USAGE)
        _, source, question = words
    if not question:
        raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, _ASK_USAGE)
    return AskFiles(question, source)


def reader_command(client: ResearchLiteClient, rest: str) -> str:
    """Run `/index reader` and say plainly what the choice sends to a model."""
    try:
        words: Sequence[str] = shlex.split(rest)
    except ValueError as error:
        raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, _READER_USAGE) from error
    try:
        match words:
            case []:
                current = reader(client)
            case ["off"]:
                current = set_reader(client, None)
            case [provider, model]:
                current = set_reader(client, Reader(provider, model, "low"))
            case [provider, model, effort]:
                current = set_reader(client, Reader(provider, model, effort))
            case _:
                raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, _READER_USAGE)
    except ResearchLiteError as error:
        if error.code == ResearchRefusalCode.INVALID_ARGUMENTS:
            raise
        refused = refusal_text(error)
        return f"Index · Reader\n{refused.happened}\n{refused.next_step}"
    if current is None:
        return "Index · Reader\nNo model may read your files.\nChoose one with /index reader PROVIDER MODEL (provider: synth or codex)."
    return (
        f"Index · Reader\n{current.provider} · {current.model} · {current.effort} effort\n"
        "Each question sends its text and the passages it reads to this model, and nothing else. It may use paid tokens.\n"
        "/index reader off stops this."
    )


def ask_rpc(client: ResearchLiteClient, payload: Mapping[str, Any]) -> dict[str, Any]:
    """Answer the Mac app: a result, or a refusal with its next step, never one as the other."""
    question, source = payload.get("query"), payload.get("source")
    if not isinstance(question, str) or not question.strip() or not (source is None or source in _SOURCES):
        raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, plugin="index")
    try:
        return {"result": ask(client, question, source).to_dict(), "refusal": None}
    except ResearchLiteError as error:
        return {"result": None, "refusal": asdict(refusal_text(error))}
