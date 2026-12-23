"""What is claimed, by whom, and how it was checked.

A label is derived from recorded evidence each time it is read. Nobody can set one, and a claim
without evidence for its current files is ``unchecked``.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from enum import StrEnum

from .synth_econ_project import EconError, Project
from .synth_econ_replay import SOLUTION, ReplayVerdict
from .synth_econ_reproduce import PinnedPublicWorkspace

__all__ = [
    "Basis",
    "Claim",
    "ClaimKind",
    "ProofBadge",
    "as_text",
    "package_claims",
    "project_claims",
    "proof_badge",
]


class ClaimKind(StrEnum):
    ANSWER = "answer"
    FORMAL_PROOF = "formal_proof"
    CORRESPONDENCE = "correspondence"


class Basis(StrEnum):
    """How the claim was checked, from the strongest to none."""

    # Lean checked a proof of the approved statement.
    LEAN_PROVED = "lean_proved"
    # Lean checked a proof. Its statement was compared with nothing.
    LEAN_COMPILED = "lean_compiled"
    READER_ACCEPTED = "reader_accepted"
    # The package says so. Nothing here has looked.
    AUTHOR_RECORD = "author_record"
    UNCHECKED = "unchecked"
    READER_REJECTED = "reader_rejected"
    LEAN_REFUSED = "lean_refused"


class ProofBadge(StrEnum):
    VERIFIED = "VERIFIED"
    PROOF_CHECKED = "PROOF CHECKED"
    COMPILED_ONLY = "COMPILED ONLY"
    REFUSED = "REFUSED"
    NOT_CHECKED = "NOT CHECKED"


def proof_badge(checks: Mapping[str, str]) -> ProofBadge:
    """One label for a project's gates. A gate that is pending or stale supports nothing."""
    replay, compiled = checks.get("replay"), checks.get("compile")
    if replay == "accepted":
        readers = (checks.get(gate) for gate in ("statement", "economic", "mathematical"))
        verified = all(reader == "accepted" for reader in readers)
        return ProofBadge.VERIFIED if verified else ProofBadge.PROOF_CHECKED
    if "rejected" in (replay, compiled):
        return ProofBadge.REFUSED
    return ProofBadge.COMPILED_ONLY if compiled == "accepted" else ProofBadge.NOT_CHECKED


@dataclass(frozen=True, slots=True)
class Claim:
    kind: ClaimKind
    text: str
    claimed_by: str
    basis: Basis
    # None when nobody has checked it.
    checked_by: str | None = None
    evidence_sha256: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {**asdict(self), "kind": str(self.kind), "basis": str(self.basis)}


_VERDICT_BASIS: Mapping[ReplayVerdict, Basis] = {
    ReplayVerdict.ACCEPTED: Basis.LEAN_PROVED,
    ReplayVerdict.COMPILED_ONLY: Basis.LEAN_COMPILED,
    ReplayVerdict.REJECTED: Basis.LEAN_REFUSED,
    ReplayVerdict.NOT_REPLAYED: Basis.UNCHECKED,
}
# A package without any of these asks a question and answers nothing.
_ANSWER_FILES = frozenset({"manuscript.md", "paper.md", "paper.pdf", f"lean/{SOLUTION}"})
_READER_BASIS = {"accepted": Basis.READER_ACCEPTED, "rejected": Basis.READER_REJECTED}


def _evidence(data: bytes, label: str) -> tuple[ReplayVerdict, str | None]:
    """The verdict and the statement of one stored replay receipt."""
    receipt = json.loads(data)
    if not isinstance(receipt, dict):
        raise EconError(f"{label} is not a replay receipt")
    statement = receipt.get("statement")
    if not isinstance(statement, str | None):
        raise EconError(f"{label} has an unreadable statement")
    return ReplayVerdict(receipt.get("verdict")), statement


def _formal_claim(project: Project, state: dict) -> Claim | None:
    solution = state["artifacts"].get("solution")
    if solution is None:
        return None
    unchecked = Claim(ClaimKind.FORMAL_PROOF, "Solution.lean", solution["actor"], Basis.UNCHECKED)
    found = [item for gate in ("replay", "compile") if (item := project.current(state, gate))]
    if not found:
        return unchecked
    review = found[0]
    verdict, statement = _evidence(project.content(review["evidence"]), "Review evidence")
    return Claim(
        ClaimKind.FORMAL_PROOF,
        statement or "Solution.lean",
        solution["actor"],
        _VERDICT_BASIS[verdict],
        review["actor"],
        review["evidence"],
    )


def _reviewed(
    project: Project, state: dict, kind: ClaimKind, gate: str, text: str, author: str
) -> Claim:
    review = project.current(state, gate)
    if review is None:
        return Claim(kind, text, author, Basis.UNCHECKED)
    basis = _READER_BASIS[review["verdict"]]
    return Claim(kind, text, author, basis, review["actor"], review["evidence"])


def project_claims(project: Project) -> tuple[Claim, ...]:
    """The claims of a private project at its current revision."""
    state = project.read()
    claims: list[Claim] = []
    if state["checkpoints"]:
        latest = state["checkpoints"][-1]
        text = f"{latest['verdict']}: {latest['note']}"
        claims.append(
            _reviewed(project, state, ClaimKind.ANSWER, "mathematical", text, latest["actor"])
        )
    if (formal := _formal_claim(project, state)) is not None:
        claims.append(formal)
    if (target := state["artifacts"].get("target")) is not None:
        text = "Challenge.lean states the question"
        claims.append(
            _reviewed(project, state, ClaimKind.CORRESPONDENCE, "statement", text, target["actor"])
        )
    return tuple(claims)


def package_claims(workspace: PinnedPublicWorkspace) -> tuple[Claim, ...]:
    """The claims of an opened package. A review inside it is its author's record."""
    package = workspace.package
    if not _ANSWER_FILES & package.artifacts.keys():
        return ()
    author = package.claimed_by()
    # A published title is often the question itself, which claims nothing.
    answer = f"An answer to: {package.title}"
    claims = [Claim(ClaimKind.ANSWER, answer, author, Basis.AUTHOR_RECORD)]
    sources = package.lean_sources()
    if sources is None:
        return tuple(claims)
    receipt = workspace.latest_judgement()
    if receipt is None:
        formal = Claim(ClaimKind.FORMAL_PROOF, sources.theorem, author, Basis.AUTHOR_RECORD)
    else:
        formal = Claim(
            ClaimKind.FORMAL_PROOF,
            receipt.statement or sources.theorem,
            author,
            _VERDICT_BASIS[receipt.verdict],
            receipt.verifier,
            receipt.sha256,
        )
    return (*claims, formal)


def as_text(claims: Sequence[Claim]) -> str:
    return "\n".join(
        f"{item.kind}: {' '.join(item.text.split())}\n"
        f"  by: {item.claimed_by}\n"
        f"  checked: {item.basis}" + (f", {item.checked_by}" if item.checked_by else "")
        for item in claims
    )
