"""One research view with its rows, fixed at one moment. The document, its decoder and its age.

A frozen view carries what a reader saw and nothing that can run: no view definition, action,
grant, marker or selection. A package comes from another machine, so every field is checked.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import TypeAlias

from .limits import LIMITS
from .notebook_views_document import strict_json
from .notebook_views_schema import Column, Mark, Scalar, SourceKind, ViewError, finite
from .notebook_views_sources import Absence, ClaimState, SourceState

__all__ = (
    "FROZEN_PREFIX",
    "FROZEN_SCHEMA",
    "FrozenError",
    "FrozenErrorCode",
    "FrozenStage",
    "FrozenView",
    "ReaderClock",
    "decode_frozen",
    "describe_age",
    "encode_frozen",
    "format_time",
    "frozen_time",
    "markdown_lines",
)

FROZEN_SCHEMA = "synth.notebook-frozen-view.v1"
FROZEN_PREFIX = "notebook/views/"
BYTES_MAX = LIMITS.notebook_frozen_view_bytes_max
_TITLE_MAX = LIMITS.notebook_frozen_view_title_max
_TEXT_MAX = LIMITS.notebook_frozen_view_text_max
_LIST_MAX = LIMITS.notebook_frozen_view_list_max
_ROWS_MAX = LIMITS.notebook_frozen_view_rows_max
_TIME = "%Y-%m-%dT%H:%M:%SZ"
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_REVISION = re.compile(r"[0-9a-f]{64}")
# A colleague's clock may run a little behind the one that froze the view.
_CLOCK_SLACK_SECONDS = LIMITS.notebook_frozen_view_clock_slack_seconds


class FrozenErrorCode(StrEnum):
    INVALID = "frozen_view_invalid"
    TOO_LARGE = "frozen_view_too_large"
    NO_ROWS = "frozen_view_has_no_rows"
    TIME_GIVEN = "frozen_view_time_given"


class FrozenStage(StrEnum):
    FREEZE = "freeze"
    OPEN = "open"


class FrozenError(ValueError):
    service = "notebook_frozen_view"

    def __init__(self, code: FrozenErrorCode, stage: FrozenStage, detail: str, *, cause: str | None = None) -> None:
        self.code, self.stage, self.detail, self.cause = code, stage, detail, cause
        super().__init__(f"{code}: {self.service}/{stage}: {detail}" + (f" (cause: {cause})" if cause else ""))


class ReaderClock(StrEnum):
    """Whether this computer's clock can say how old the view is."""

    USABLE = "usable"
    BEHIND = "behind"


@dataclass(frozen=True, slots=True)
class FrozenView:
    title: str
    frozen_at: datetime
    project_revision: str
    view_revision: str
    controls: tuple[Mapping[str, object], ...]
    sources: tuple[Mapping[str, object], ...]
    blocks: tuple[Mapping[str, object], ...]

    def wire(self) -> dict[str, object]:
        return {
            "schema": FROZEN_SCHEMA, "title": self.title, "frozen_at": format_time(self.frozen_at),
            "project_revision": self.project_revision, "view_revision": self.view_revision,
            "controls": list(self.controls), "sources": list(self.sources), "blocks": list(self.blocks),
        }


def format_time(at: datetime) -> str:
    return at.strftime(_TIME)


def frozen_time(raw: object) -> datetime:
    try:
        if isinstance(raw, str) and format_time(parsed := datetime.strptime(raw, _TIME).replace(tzinfo=UTC)) == raw:
            return parsed
    except ValueError:
        pass
    raise _invalid("frozen_at must be a UTC time")


def _invalid(detail: str, cause: BaseException | None = None) -> FrozenError:
    return FrozenError(
        FrozenErrorCode.INVALID, FrozenStage.OPEN, detail, cause=None if cause is None else type(cause).__name__
    )


Check: TypeAlias = Callable[[object], bool]


def _text(limit: int = _TITLE_MAX) -> Check:
    return lambda value: isinstance(value, str) and len(value) <= limit and "\0" not in value


def _optional(check: Check) -> Check:
    return lambda value: value is None or check(value)


def _one_of(names: type[StrEnum] | tuple[str, ...]) -> Check:
    allowed = frozenset(str(name) for name in names)
    return lambda value: isinstance(value, str) and value in allowed


def _count(value: object) -> bool:
    return type(value) is int and 0 <= value <= 10_000_000


def _scalar(value: object) -> bool:
    return type(value) is bool or finite(value) or _text(_TEXT_MAX)(value)


def _columns(value: object) -> bool:
    return isinstance(value, list) and 0 < len(value) <= _LIST_MAX and all(map(_one_of(Column), value))


_absent = _one_of(Absence)


def _cell(value: object) -> bool:
    match value:
        case {"value": held, **rest} if not rest:
            return _scalar(held)
        case {"absent": why, **rest} if not rest:
            return _absent(why)
    return False


def _rows(value: object) -> bool:
    return isinstance(value, list) and len(value) <= _ROWS_MAX and all(
        isinstance(row, dict) and row.keys() == {"key", "cells", "opens"} and _text()(row["key"])
        and row["opens"] is None and isinstance(row["cells"], dict)
        and all(map(_one_of(Column), row["cells"])) and all(map(_cell, row["cells"].values()))
        for row in value
    )


def _outcomes(value: object) -> bool:
    return isinstance(value, dict) and len(value) <= _LIST_MAX and all(map(_text(), value)) and all(
        map(_count, value.values())
    )


def _claim(value: object) -> bool:
    return (
        isinstance(value, dict) and value.keys() == {"state", "pairs", "complete", "mean_delta"}
        and _one_of(ClaimState)(value["state"]) and _count(value["pairs"]) and _count(value["complete"])
        and _optional(finite)(value["mean_delta"])
    )


_COUNTS: Mapping[str, Check] = {
    "shown": _count, "matched": _count, "total": _count, "undecided": _count, "split": _optional(_text()),
}
_TABLE: Mapping[str, Check] = {"source": _text(), "columns": _columns, "rows": _rows, **_COUNTS}
_BLOCKS: Mapping[str, Mapping[str, Check]] = {
    "text": {"text": _text(_TEXT_MAX)},
    "metric": {
        "source": _text(), "label": _text(), "value": _optional(finite), "reason": _optional(_text()), "used": _count,
        **_COUNTS,
    },
    "table": _TABLE,
    "lean": _TABLE,
    "plot": {
        "source": _text(), "mark": _one_of(Mark), "x": _one_of(Column), "y": _one_of(Column), "rows": _rows,
        "absent": _count, **_COUNTS,
    },
    "comparison": {
        "source": _text(), "split": _optional(_text()), "total": _count, "claim": _claim, "outcomes": _outcomes,
    },
}
_SOURCE: Mapping[str, Check] = {
    "id": _text(), "kind": _one_of(SourceKind), "from": _text(),
    "digest": lambda value: isinstance(value, str) and _DIGEST.fullmatch(value) is not None,
    "state": _one_of(SourceState), "split": _optional(_text()), "count": _count,
}
_CONTROL: Mapping[str, Check] = {"label": _text(), "value": _optional(_scalar)}


def _record(raw: object, fields: Mapping[str, Check], what: str) -> Mapping[str, object]:
    if not isinstance(raw, dict) or raw.keys() != fields.keys():
        raise _invalid(f"a {what} has the wrong fields")
    for name, check in fields.items():
        if not check(raw[name]):
            raise _invalid(f"a {what} has a bad {name}")
    return raw


def _block(raw: object) -> Mapping[str, object]:
    kind = raw.get("kind") if isinstance(raw, dict) else None
    if not isinstance(kind, str) or kind not in _BLOCKS:
        raise _invalid("unknown block kind")
    checked = _record(raw, {"kind": lambda value: value == kind, **_BLOCKS[kind]}, f"{kind} block")
    if "rows" in raw:
        columns = {raw["x"], raw["y"]} if kind == "plot" else set(raw["columns"])
        if any(row["cells"].keys() != columns for row in raw["rows"]):
            raise _invalid(f"a {kind} row does not match its columns")
    return checked


def decode_frozen(data: bytes) -> FrozenView:
    """The one decoder, used for a view just frozen and for one from another machine."""
    if len(data) > BYTES_MAX:
        raise FrozenError(FrozenErrorCode.TOO_LARGE, FrozenStage.OPEN, f"a frozen view holds {BYTES_MAX} bytes at most")
    try:
        raw = strict_json(data.decode("utf-8"))
    except (UnicodeDecodeError, ViewError) as exc:
        raise _invalid("a frozen view is not JSON", exc) from exc
    fields = {"schema", "title", "frozen_at", "project_revision", "view_revision", "controls", "sources", "blocks"}
    if not isinstance(raw, dict) or raw.keys() != fields or raw["schema"] != FROZEN_SCHEMA:
        raise _invalid(f"expected {FROZEN_SCHEMA}")
    lists = [raw[name] for name in ("controls", "sources", "blocks")]
    if not _text()(raw["title"]) or any(not isinstance(item, list) or len(item) > _LIST_MAX for item in lists):
        raise _invalid("title, controls, sources or blocks has the wrong type")
    if any(
        not isinstance(raw[name], str) or not _REVISION.fullmatch(raw[name].removeprefix("sha256:"))
        for name in ("project_revision", "view_revision")
    ):
        raise _invalid("a revision is not a digest")
    sources = tuple(_record(item, _SOURCE, "source") for item in raw["sources"])
    blocks = tuple(map(_block, raw["blocks"]))
    if any("source" in item and item["source"] not in {source["id"] for source in sources} for item in blocks):
        raise _invalid("a block names an unknown source")
    return FrozenView(
        raw["title"], frozen_time(raw["frozen_at"]), raw["project_revision"], raw["view_revision"],
        tuple(_record(item, _CONTROL, "control") for item in raw["controls"]), sources, blocks,
    )


def describe_age(view: FrozenView, now: datetime) -> dict[str, object]:
    """How long ago the rows were true. Null with a reason when this clock cannot tell."""
    seconds = int((now - view.frozen_at).total_seconds())
    if seconds < -_CLOCK_SLACK_SECONDS:
        return {"frozen_at": format_time(view.frozen_at), "age_seconds": None, "clock": str(ReaderClock.BEHIND)}
    return {
        "frozen_at": format_time(view.frozen_at), "age_seconds": max(0, seconds), "clock": str(ReaderClock.USABLE),
    }


def _shown(value: object) -> str:
    text = "All" if value is None else ("yes" if value else "no") if type(value) is bool else str(value)
    # Row text comes from a file. Nothing in it may start a table cell, a link or an image.
    return re.sub(r"([\\|\[\]<>`!])", r"\\\1", " ".join(text.split()))


def _cell_text(cell: Mapping[str, Scalar | str]) -> str:
    return f"*{cell['absent']}*" if "absent" in cell else _shown(cell["value"])


def _table(columns: Sequence[str], rows: Sequence[Mapping[str, Mapping[str, Mapping[str, Scalar]]]]) -> list[str]:
    return [
        "| " + " | ".join(columns) + " |", "|" + " --- |" * len(columns),
        *("| " + " | ".join(_cell_text(row["cells"][column]) for column in columns) + " |" for row in rows), "",
    ]


def _counted(block: Mapping[str, object]) -> str:
    split = f" · {_shown(block['split'])}" if block["split"] else ""
    undecided = f" · {block['undecided']} without a value" if block["undecided"] else ""
    return f"{block['shown']} of {block['total']} rows{split}{undecided}"


def _block_lines(block: Mapping[str, object]) -> list[str]:
    match block["kind"]:
        case "text":
            return [_shown(block["text"]), ""]
        case "metric":
            value = f"*{block['reason']}*" if block["value"] is None else _shown(block["value"])
            return [f"**{_shown(block['label'])}** {value} · {_counted(block)}", ""]
        case "comparison":
            claim = block["claim"]
            assert isinstance(claim, dict)
            mean = "" if claim["mean_delta"] is None else f" · mean change {claim['mean_delta']}"
            label = "Observed mean only" if mean else claim["state"]
            return [f"**{label}** · {claim['complete']} of {claim['pairs']} pairs complete{mean}", ""]
        case "plot":
            columns = list(dict.fromkeys((str(block["x"]), str(block["y"]))))
        case _:
            columns = list(block["columns"])  # type: ignore[call-overload]
    return [_counted(block), "", *_table(columns, block["rows"])]  # type: ignore[arg-type]


def markdown_lines(view: FrozenView) -> list[str]:
    """The same rows as plain Markdown, for a reader without Synth Code."""
    lines = [f"## {_shown(view.title)}", "", f"Frozen {view.frozen_at:%Y-%m-%d %H:%M} UTC", ""]
    lines += [f"- {_shown(item['label'])}: {_shown(item['value'])}" for item in view.controls]
    lines += [
        f"- {_shown(item['from'])} · {item['state']} when frozen · {item['digest']}" for item in view.sources
    ]
    return [*lines, "", *(line for block in view.blocks for line in _block_lines(block))]


def encode_frozen(view: FrozenView) -> bytes:
    return json.dumps(view.wire(), ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
