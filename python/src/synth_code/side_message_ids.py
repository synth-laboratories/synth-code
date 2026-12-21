"""A side agent's message as the transcript shows it: its own words, a known job id read as its name.

Cutting tokens out of model-written prose broke it (qib35: removing `seq 4` left `consistent with
the known schema fault in.`). Only a whole value is replaced, and only by the name of the job it
identifies: a full 64-hex job id or a `temper-dag-…` operation id the transcript has named
(`east`). Nothing is deleted. Inline markdown reads as it does in a streaming reply (`plain_inline`):
`` `retry_on: null` `` shows as retry_on: null, without backticks. The Manager's guidance keeps ids
out of its prose in the first place (`agents/manager.md`).
"""

from __future__ import annotations

import re
from collections.abc import Mapping

from .live_markdown import plain_inline

__all__ = ["plain_side_message"]

_ID = re.compile(r"\btemper-dag-[0-9a-f]{48}\b|\b[0-9a-f]{64}\b")


def plain_side_message(text: str, job_names: Mapping[str, str]) -> str:
    """Known job and operation ids read as the job's name; every other word stays as written."""
    named = _ID.sub(lambda match: job_names.get(match[0], match[0]), text)
    return plain_inline(named)
