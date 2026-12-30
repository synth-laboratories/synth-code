"""Ask one reviewer model whether a waiting action may run (SUB-1539). The answer format is that of OpenAI Codex.

The runtime (``src/auto_approve.rs``) decides which actions may be reviewed and what the reviewer reads, runs this as a
process of its own, and decides what an answer is good for. There are two backends: a lab's model over the person's
account, and a server on this Mac. The person names one. When it is closed to the project, down, late or unclear, the
action waits; no other one is asked.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path
from typing import Final, Protocol, assert_never

from . import checked_text, outgoing, run_reach
from . import notebook_model_providers as providers
from .auto_approve_policy import instructions
from .auto_approve_settings import LabModel, LocalModel, Mode, Reviewer, SettingUnreadable, setting_of
from .limits import LIMITS
from .loopback_url import LocalRuntimeError
from .model_request import RequestRefused
from .notebook_local_runtime import LocalRuntimeKind, validate_runtime_config
from .notebook_provider_registry import ProviderRegistryError
from .project_file import ProjectFileRefused

__all__ = ("Backend", "Review", "ReviewFailed", "answer", "backend", "judge", "main", "parse")

_ROLE: Final = "reviewer"
_THINK_OPEN: Final = "<think>"
_THINK_CLOSE: Final = "</think>"


class Risk(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class Authorization(StrEnum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    UNKNOWN = "unknown"


class Outcome(StrEnum):
    ALLOW = "allow"
    DENY = "deny"


@dataclass(frozen=True, slots=True)
class Review:
    risk_level: Risk
    user_authorization: Authorization
    outcome: Outcome
    rationale: str


class ReviewFailed(ValueError):
    """There is no answer, so the action waits."""

    def __init__(self, code: str, cause: str) -> None:
        self.code, self.cause = code, cause
        super().__init__(f"{code}: {cause}")


def _once(pairs: Sequence[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("a key twice")
    return fields


def _strip_leading_think(text: str) -> str:
    """Strip one well-formed leading `<think>...</think>` block, or fail closed if unclosed."""
    bare = text.strip()
    if not bare.startswith(_THINK_OPEN):
        return bare
    thought, close, rest = bare[len(_THINK_OPEN):].partition(_THINK_CLOSE)
    if not close or _THINK_OPEN in thought:
        raise ReviewFailed("reviewer_answer_invalid", "The reviewer's answer is not in the agreed form")
    return rest.strip()


def parse(text: str) -> Review:
    """The one JSON object that TEXT is. Anything beside a leading `<think>...</think>` block or code fence is no answer."""
    bare = _strip_leading_think(text)
    if bare.startswith("```") and bare.endswith("```") and "\n" in bare:
        bare = bare.partition("\n")[2].removesuffix("```")
    try:
        fields = json.loads(bare, object_pairs_hook=_once)
        if not isinstance(fields, dict) or set(fields) != {"risk_level", "user_authorization", "outcome", "rationale"}:
            raise ValueError("not the four keys")
        why = fields["rationale"]
        if not isinstance(why, str) or not why.strip():
            raise ValueError("no rationale")
        why, most = " ".join(why.split()), LIMITS.auto_approve_rationale_chars_max
        return Review(Risk(fields["risk_level"]), Authorization(fields["user_authorization"]), Outcome(fields["outcome"]),
                      why if len(why) <= most else f"{why[:most - 1]}…")
    except (ValueError, TypeError, RecursionError) as error:
        raise ReviewFailed("reviewer_answer_invalid", "The reviewer's answer is not in the agreed form") from error


class Backend(Protocol):
    """One reviewer model. `ask` returns its whole answer as text, or raises ReviewFailed."""

    stays_here: bool

    def ask(self, project: Path, instructions: str, request: str) -> str: ...


def _whole(events: Iterator[Mapping[str, object]]) -> str:
    """The text of a finished answer. A cut one is none."""
    for event in events:
        if event["event"] == "done":
            text = event["answer"]
            if not isinstance(text, str) or event["limit_reached"]:
                break
            return text
    raise ReviewFailed("reviewer_answer_cut", "The reviewer's answer did not end")


def _messages(instructions: str, request: str) -> list[dict[str, str]]:
    return [{"role": "system", "content": instructions}, {"role": "user", "content": request}]


@dataclass(frozen=True, slots=True)
class _Lab:
    reviewer: LabModel
    run: str
    read_projects: tuple[str, ...]
    stays_here: bool = False

    def ask(self, project: Path, instructions: str, request: str) -> str:
        provider, model = self.reviewer.provider.value, self.reviewer.model
        # The person's messages and the action can hold text of the other projects that the run read.
        run_reach.admit_request(run_reach.state_folder(), project, self.run, _ROLE, self.reviewer.route, self.read_projects)
        return _whole(providers.stream_provider_generate(
            _messages(instructions, request), project=project, provider=provider, model_id=model,
            limit=providers.output_limit(provider, model), timeout_seconds=LIMITS.auto_approve_answer_seconds))


@dataclass(frozen=True, slots=True)
class _Local:
    reviewer: LocalModel
    stays_here: bool = True

    def ask(self, project: Path, instructions: str, request: str) -> str:
        name = providers.ProviderKind.LOCAL_LOOPBACK.value
        config = validate_runtime_config(LocalRuntimeKind.LOOPBACK_CUSTOM, base_url=self.reviewer.url, model_name=self.reviewer.model)
        return _whole(providers.stream_provider_generate(
            _messages(instructions, request), project=project, provider=name, model_id=self.reviewer.model, runtime_config=config,
            limit=providers.output_limit(name, self.reviewer.model), timeout_seconds=LIMITS.auto_approve_answer_seconds))


def backend(reviewer: Reviewer, run: str, read_projects: tuple[str, ...]) -> Backend:
    match reviewer:
        case LabModel():
            return _Lab(reviewer, run, read_projects)
        case LocalModel():
            return _Local(reviewer)
        case _:
            assert_never(reviewer)


def judge(reviewer: Reviewer, project: Path, request: Mapping[str, object]) -> Review:
    """What REVIEWER says about one request of the runtime. Raises ReviewFailed."""
    try:
        asked = backend(reviewer, str(request["run"]), tuple(request["read_projects"]))
        outgoing.keep_here(request["this_mac_only"], leaves=not asked.stays_here)
        # Exactly what the runtime chose, and nothing else.
        shown = json.dumps({"person": request["person"], "action": request["action"], "changed": request["changed"],
                            "waiting": request["waiting"]}, ensure_ascii=False, indent=1)
        return parse(asked.ask(project, instructions(stays_here=asked.stays_here), shown))
    except RequestRefused as error:
        raise ReviewFailed(error.code, error.detail) from error
    except (providers.ModelProviderError, LocalRuntimeError) as error:
        raise ReviewFailed(str(error.code), error.detail) from error
    except ProviderRegistryError as error:
        raise ReviewFailed("reviewer_unknown", str(error)) from error
    except ProjectFileRefused as error:
        raise ReviewFailed(error.code.value, str(error)) from error


def answer(request: Mapping[str, object]) -> dict[str, object]:
    """The reply to one request of the runtime, from the reviewer that the person named. Raises ReviewFailed."""
    project = Path(str(request["workspace"]))
    try:
        setting = setting_of(project)
    except SettingUnreadable as error:
        raise ReviewFailed("reviewer_setting_unreadable", str(error)) from error
    if setting.mode is Mode.OFF or setting.reviewer is None:
        raise ReviewFailed("reviewer_off", "Auto-approve is off for this project")
    return {"result": "judged", "reviewer": setting.reviewer.label, **asdict(judge(setting.reviewer, project, request))}


def main() -> None:
    try:
        outgoing.remember(checked_text.saved())
        reply = answer(json.loads(sys.stdin.buffer.read()))
    except ReviewFailed as failed:
        reply = {"result": "failed", "code": failed.code, "cause": failed.cause}
    except Exception as error:  # noqa: BLE001 -- the process boundary: whatever breaks, the action waits
        reply = {"result": "failed", "code": "reviewer_failed", "cause": type(error).__name__}
    sys.stdout.write(json.dumps(reply))


if __name__ == "__main__":
    main()
