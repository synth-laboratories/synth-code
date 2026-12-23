"""One trial: what is asked for, what came back, and the two places that can answer.

A call's key covers everything that could change its result, and nothing else. The evaluator is
not in it: another evaluator reads the same results and pays for nothing again.
"""

from __future__ import annotations

import hashlib
import http.client
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol
from urllib.parse import urlsplit

from .definition import Arm, Cohort
from .errors import ResearchCode, ResearchRefused, Stage
from .fields import NAME, Fields, canonical, digest, load_json

__all__ = (
    "MAX_TRIALS_BYTES",
    "Found",
    "Lookup",
    "LoopbackTrials",
    "NeverReceived",
    "Origin",
    "Outcome",
    "RecordedTrials",
    "TrialAnswerLost",
    "TrialCall",
    "TrialProvider",
    "TrialResult",
    "Unknown",
    "decode_result",
    "trial_call",
)

TRIALS_SCHEMA = "synth.research-trials.v1"
OFFER_SCHEMA = "synth.trial-provider.v1"
MAX_TRIALS_BYTES = 1024 * 1024
_MAX_ANSWER_BYTES = 64 * 1024
_ANSWER_SECONDS = 600.0
_LOOPBACK = frozenset({"127.0.0.1", "::1"})


class Origin(StrEnum):
    RECORDED = "recorded"
    FRESH = "fresh"


class Outcome(StrEnum):
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class TrialCall:
    key: str
    revision: str
    seed: int
    scoring: str
    environment: str
    step_limit: int
    attempt: int

    def wire(self) -> dict[str, object]:
        return {"key": self.key, "revision": self.revision, "seed": self.seed, "scoring": self.scoring,
                "environment": self.environment, "step_limit": self.step_limit, "attempt": self.attempt}


def trial_call(provider: str, cohort: Cohort, arm: Arm, seed: int, attempt: int) -> TrialCall:
    asked = {"revision": cohort.revision(arm), "seed": seed, "scoring": cohort.scoring,
             "environment": cohort.environment, "step_limit": cohort.step_limit, "attempt": attempt}
    return TrialCall(digest({"provider": provider, **asked}), cohort.revision(arm), seed, cohort.scoring,
                     cohort.environment, cohort.step_limit, attempt)


@dataclass(frozen=True, slots=True)
class TrialResult:
    """`None` is a metric that was not measured, and a charge that the provider did not report."""

    outcome: Outcome
    metrics: Mapping[str, float | None]
    charge_microusd: int | None
    detail: str | None

    def wire(self) -> dict[str, object]:
        return {"outcome": self.outcome.value, "metrics": dict(self.metrics),
                "charge_microusd": self.charge_microusd, "detail": self.detail}

    @property
    def digest(self) -> str:
        return digest(self.wire())


def _metrics(fields: Fields, raw: object) -> dict[str, float | None]:
    if not isinstance(raw, Mapping) or len(raw) > 32:
        raise ResearchRefused(ResearchCode.FIELD_INVALID, Stage.DECODE, "metrics is not a table of up to 32 numbers")
    table = Fields(raw, "metrics")
    found: dict[str, float | None] = {}
    for name in raw:
        if type(name) is not str or NAME.fullmatch(name) is None:
            raise ResearchRefused(ResearchCode.FIELD_INVALID, Stage.DECODE, "a metric name is not a short name")
        found[name] = table.optional(name, table.number)
    return found


def _result(fields: Fields) -> TrialResult:
    found = TrialResult(
        fields.choice("outcome", Outcome), _metrics(fields, fields.value("metrics")),
        fields.optional("charge_microusd", lambda name: fields.whole(name, 0, 10**10)),
        fields.optional("detail", fields.text),
    )
    if (found.outcome is Outcome.FAILED) == (found.detail is None):
        raise ResearchRefused(ResearchCode.FIELD_INVALID, Stage.DECODE, "only a failed trial says what failed")
    return found


def decode_result(raw: object) -> TrialResult:
    fields = Fields(raw, "result")
    found = _result(fields)
    fields.done()
    return found


@dataclass(frozen=True, slots=True)
class Found:
    result: TrialResult


@dataclass(frozen=True, slots=True)
class NeverReceived:
    """The provider has no trace of the key, so sending it is the first time."""


@dataclass(frozen=True, slots=True)
class Unknown:
    detail: str


Lookup = Found | NeverReceived | Unknown


class TrialAnswerLost(RuntimeError):
    """The call went out and no answer came back. It may have run, so it is never sent again blindly."""


class TrialProvider(Protocol):
    """`run` may charge. `lookup` never does, and says what became of an earlier `run`."""

    @property
    def name(self) -> str: ...

    @property
    def origin(self) -> Origin: ...

    @property
    def price_microusd(self) -> int: ...

    def run(self, call: TrialCall) -> TrialResult: ...

    def lookup(self, call: TrialCall) -> Lookup: ...


class RecordedTrials:
    """Replay the trials of one checked file. It costs nothing and can always be asked again."""

    origin = Origin.RECORDED
    price_microusd = 0

    def __init__(self, raw: bytes, sha256: str, cohort: Cohort) -> None:
        if len(raw) > MAX_TRIALS_BYTES:
            raise ResearchRefused(ResearchCode.FILE_TOO_LARGE, Stage.DECODE, f"trials are over {MAX_TRIALS_BYTES} bytes")
        actual = hashlib.sha256(raw).hexdigest()
        if actual != sha256:
            raise ResearchRefused(ResearchCode.DATASET_CHANGED, Stage.ADMIT,
                                  f"the trials file is {actual}, and the workflow names {sha256}")
        self.name = f"recorded-{actual[:16]}"
        fields = Fields(load_json(raw, "trials"), "trials")
        if fields.value("schema") != TRIALS_SCHEMA:
            raise ResearchRefused(ResearchCode.VERSION_UNKNOWN, Stage.DECODE, f"trials.schema is not {TRIALS_SCHEMA}")
        made = (fields.digest("scoring"), fields.digest("environment"), fields.whole("step_limit", 1, 10**7))
        rows = fields.rows("trials", self._row, low=1, high=10_000)
        fields.done()
        if made != (cohort.scoring, cohort.environment, cohort.step_limit):
            raise ResearchRefused(ResearchCode.COHORT_MISMATCH, Stage.ADMIT,
                                  "the recorded trials used another scoring, environment or step limit")
        self._rows = dict(rows)
        if len(self._rows) != len(rows):
            raise ResearchRefused(ResearchCode.NAME_REPEATED, Stage.DECODE, "one trial is recorded twice")

    @staticmethod
    def _row(raw: object, where: str) -> tuple[tuple[str, int], TrialResult]:
        fields = Fields(raw, where)
        found = (fields.digest("revision"), fields.whole("seed", 0, 2**53)), _result(fields)
        fields.done()
        return found

    def run(self, call: TrialCall) -> TrialResult:
        found = self._rows.get((call.revision, call.seed))
        return found or TrialResult(Outcome.FAILED, {}, 0, "this trial was not recorded")

    def lookup(self, call: TrialCall) -> Lookup:
        return NeverReceived()


class LoopbackTrials:
    """Ask a program on this computer to run trials. No other host is ever contacted."""

    origin = Origin.FRESH

    def __init__(self, url: str) -> None:
        parts = urlsplit(url)
        if parts.scheme != "http" or parts.hostname not in _LOOPBACK or parts.port is None or parts.path not in ("", "/"):
            raise ResearchRefused(ResearchCode.PROVIDER_NOT_LOCAL, Stage.ADMIT,
                                  "a trial provider is http://127.0.0.1 or http://[::1] with a port")
        self._host, self._port = parts.hostname, parts.port
        try:
            status, raw = self._ask("GET", "/offer", None, None)
        except OSError as error:
            raise ResearchRefused(ResearchCode.PROVIDER_UNREACHABLE, Stage.ADMIT, f"no trial provider: {error}") from error
        if status != 200:
            raise ResearchRefused(ResearchCode.PROVIDER_ANSWER, Stage.ADMIT, f"the trial provider answered {status}")
        fields = Fields(load_json(raw, "offer", code=ResearchCode.PROVIDER_ANSWER), "offer")
        if fields.value("schema") != OFFER_SCHEMA:
            raise ResearchRefused(ResearchCode.VERSION_UNKNOWN, Stage.ADMIT, f"offer.schema is not {OFFER_SCHEMA}")
        self.name, self.price_microusd = fields.name("name"), fields.whole("price_microusd", 0, 10**9)
        fields.done()

    def _ask(self, method: str, path: str, body: bytes | None, key: str | None) -> tuple[int, bytes]:
        connection = http.client.HTTPConnection(self._host, self._port, timeout=_ANSWER_SECONDS)
        headers = {} if key is None else {"Idempotency-Key": key, "Content-Type": "application/json"}
        try:
            connection.request(method, path, body=body, headers=headers)
            answer = connection.getresponse()
            raw = answer.read(_MAX_ANSWER_BYTES + 1)
        except http.client.HTTPException as error:
            raise ConnectionError(f"broken answer: {type(error).__name__}") from error
        finally:
            connection.close()
        if len(raw) > _MAX_ANSWER_BYTES:
            raise ConnectionError(f"the answer is over {_MAX_ANSWER_BYTES} bytes")
        return answer.status, raw

    def run(self, call: TrialCall) -> TrialResult:
        try:
            status, raw = self._ask("POST", "/trials", canonical(call.wire()), call.key)
        except ConnectionRefusedError as error:
            raise ResearchRefused(ResearchCode.PROVIDER_UNREACHABLE, Stage.TRIAL, f"no trial provider: {error}") from error
        except OSError as error:
            raise TrialAnswerLost(str(error) or type(error).__name__) from error
        if status == 200:
            return self._decoded(raw)
        if 400 <= status < 500:
            return TrialResult(Outcome.FAILED, {}, 0, f"the trial provider refused with {status}")
        raise TrialAnswerLost(f"the trial provider answered {status}")

    def lookup(self, call: TrialCall) -> Lookup:
        try:
            status, raw = self._ask("GET", f"/trials/{call.key}", None, None)
        except OSError as error:
            return Unknown(str(error) or type(error).__name__)
        if status == 200:
            try:
                return Found(self._decoded(raw))
            except TrialAnswerLost as error:
                return Unknown(str(error))
        return NeverReceived() if status == 404 else Unknown(f"the trial provider answered {status}")

    @staticmethod
    def _decoded(raw: bytes) -> TrialResult:
        try:
            return decode_result(load_json(raw, "answer"))
        except ResearchRefused as error:
            # It answered, so it ran. What it said cannot be read, so the result stays unknown.
            raise TrialAnswerLost(f"unreadable answer: {error}") from error
