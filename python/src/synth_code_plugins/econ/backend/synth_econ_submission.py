"""What a contribution is, and the claim it makes, in the words of its contributor."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from .synth_econ_project import EconError

__all__ = ["CLAIM_CHARACTERS", "Contribution", "ContributionKind"]

CLAIM_CHARACTERS = 2000


class ContributionKind(StrEnum):
    SOLUTION = "solution"
    PARTIAL_RESULT = "partial_result"
    FORMALIZATION = "formalization"
    CORRECTION = "correction"
    OBJECTION = "objection"
    PRIOR_WORK = "prior_work"


@dataclass(frozen=True, slots=True)
class Contribution:
    kind: ContributionKind
    claim: str

    def __post_init__(self) -> None:
        if not self.claim.strip() or len(self.claim) > CLAIM_CHARACTERS:
            raise EconError(f"A claim has 1 to {CLAIM_CHARACTERS} characters")

    def to_dict(self) -> dict[str, str]:
        # Nobody but the contributor stands behind it yet.
        return {"kind": str(self.kind), "claim": self.claim.strip(), "checked": "unchecked"}
