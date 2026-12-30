"""The Synth account a turn began under.

Each step of a turn is a process of its own that reads the saved session anew. When another
person signs in meanwhile, the next step would go on, and be paid, under the new account. So
the first step, on whatever model, writes down which sign-in is there. The first call to Synth
says whose it is, and must come from that sign-in. Every later call must be the same person's.
An agent that the turn starts shares its account. A side agent's turn that a side grant pays
for stays with that grant: when the grant ends, no sign-in takes its place.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final

from .limits import LIMITS
from .provider_fault import ACCOUNT_CHANGED, ProviderFault

if TYPE_CHECKING:
    from .codex_sub import CodexAuth

__all__ = ["asked_now", "begin", "claim_codex", "keep", "keep_codex", "keep_grant", "lease_binding"]

DIRECTORY: Final = "synth-code-turns"
_ASKED: Final = "\x1fasked"
_BEGAN: Final = "\x1fbegan"
_GRANT: Final = "\x1fside_grant"


@dataclass(frozen=True, slots=True)
class _Beginning:
    """What was saved here when a turn began. ``marks`` is empty when nobody was signed in."""

    marks: tuple[str, ...] = ()
    lease: tuple[str, ...] = ()  # whose session lease was saved
    turn: str | None = None  # the turn that started this one, whose account it shares
    side_grant: str | None = None  # the side grant that was installed, for the turn of a side agent

    def allows(self, names: tuple[str, str], marks: frozenset[str]) -> bool:
        """Whether NAMES, who is signed in with MARKS now, may pay for the turn."""
        nobody = not self.marks and not self.lease and self.side_grant is None
        return nobody or not marks.isdisjoint(self.marks) or not set(names).isdisjoint(self.lease)


def lease_binding() -> Mapping[str, object] | None:
    """Whose session lease is saved, as Synth named them."""
    from . import enrollment

    record, consent = enrollment.own_record()
    return None if record is None else consent["binding"]


def begin(identity: str, started_by: str | None = None, *, side: bool = False) -> None:
    """Note the sign-in that the turn IDENTITY begins with, or the turn STARTED_BY of which it is a part.

    Reads only this Mac's own record. The first note stands, so any step of the turn may call this.
    """
    root = _root()
    if _beginning(root, identity) is not None:
        return
    if started_by is None:
        _write(root, _name(identity, _BEGAN), json.dumps(asdict(_now(side))))
        return
    begin(started_by)
    payer, _ = _payer(root, started_by)
    _write(root, _name(identity, _BEGAN), json.dumps(asdict(_Beginning(turn=payer))))


def keep(
    identity: str,
    binding: Mapping[str, object],
    marks: frozenset[str] | None = None,
    *,
    step: int = 0,
) -> None:
    """Refuse a call of the turn IDENTITY for another person than BINDING's, if the turn has one already.

    MARKS are those of the sign-in that BINDING was read with; without them, those of the saved one.
    """
    root = _root()
    payer, beginning = _payer(root, identity)
    names = _names(binding)
    noted = _read(root, _name(payer))
    if noted is None:
        # A continuation whose original payer aged out cannot establish a new one.
        if type(step) is not int or step != 0:
            raise ProviderFault(ACCOUNT_CHANGED)
        if beginning is not None and not beginning.allows(names, _marks() if marks is None else marks):
            raise ProviderFault(ACCOUNT_CHANGED)
        noted = _write(root, _name(payer), names[0])
    if noted not in names:
        raise ProviderFault(ACCOUNT_CHANGED)


def _keep_conversation(identity: str, auth: CodexAuth) -> None:
    """A new turn sends prior messages too, including when resuming a provider pause.

    StepKey::identity in src/turn_steps.rs supplies a random 16-byte journal
    namespace. Only that namespace makes a run unique across project histories.
    Legacy step identities can still be protected per turn.
    """
    from . import owner_file, plain_file
    from .codex_sub import account_fingerprint
    from .provider_fault import Code, Fault

    journal, _, rest = identity.partition("/")
    run, _, turn = rest.partition("/")
    if len(journal) != 32 or not run or not turn:
        return
    root = _root().with_name("synth-code-codex-sends")
    scope = _name(f"{journal}/{run}", "\x1fconversation")
    path = root / scope
    principal = account_fingerprint(scope, auth).encode()
    with owner_file.exclusive(root, "dispatch"):
        bound = plain_file.read(path)
        if bound is None:
            owner_file.replace(path, None, principal)
        elif bound != principal:
            raise ProviderFault(Fault(
                Code.ACCESS_DENIED,
                "This conversation belongs to another ChatGPT account. "
                "Return to that account or start a new conversation.",
                stage="admission",
            ))


def keep_codex(identity: str, auth: CodexAuth, *, step: int) -> None:
    """Keep the first subscription for this turn and its delegates separate from the Synth payer."""
    from .codex_sub import account_fingerprint

    root = _root()
    payer, _ = _payer(root, identity)
    name = _name(payer, "\x1fcodex")
    fingerprint = account_fingerprint(name, auth)
    noted = _read(root, name)
    if noted is None and step != 0:
        raise ProviderFault(ACCOUNT_CHANGED)
    if noted is not None and noted != fingerprint:
        raise ProviderFault(ACCOUNT_CHANGED)
    _keep_conversation(payer, auth)
    if noted is None:
        noted = _write(root, name, fingerprint)
    if noted != fingerprint:
        raise ProviderFault(ACCOUNT_CHANGED)


def claim_codex(identity: str, step: int) -> Callable[[], None]:
    """Reserve one runtime step before its POST. Return a release for a definite refusal.

    The subscription endpoint has no replay contract. Keep one high-water mark per turn
    across adapter deaths, outside the expiring sign-in notes. Neither a successful
    response nor an uncertain one authorizes sending this step again. The lock covers
    only the local update, never the HTTP request.
    """
    from . import owner_file, plain_file
    from .provider_fault import Code, Fault

    if type(step) is not int or step < 0:
        raise ValueError("invalid_subscription_step")
    root = _root().with_name("synth-code-codex-sends")
    path = root / _name(identity)
    sent = str(step).encode()
    with owner_file.exclusive(root, "dispatch"):
        previous = plain_file.read(path)
        if previous is not None and not previous.isdigit():
            raise ValueError("invalid_subscription_dispatch_record")
        if previous is not None and int(previous) >= step:
            raise ProviderFault(Fault(Code.ANSWER_LOST, "Subscription step may already have run. Its charge is unknown."))
        owner_file.replace(path, previous, sent)

    def release() -> None:
        with owner_file.exclusive(root, "dispatch"):
            if plain_file.read(path) == sent:
                owner_file.replace(path, sent, previous)

    return release


def keep_grant(identity: str, grant_id: str | None) -> None:
    """Refuse an inference call of a side agent's turn IDENTITY that another payer would take over.

    GRANT_ID is the side grant that pays for this call, None when an account does.
    """
    root = _root()
    noted = _read(root, _name(identity, _GRANT))
    if noted is None:
        beginning = _beginning(root, identity)
        if grant_id is None and beginning is not None and beginning.side_grant is not None:
            raise ProviderFault(ACCOUNT_CHANGED)
        noted = _write(root, _name(identity, _GRANT), grant_id or "")
    if noted != (grant_id or ""):
        raise ProviderFault(ACCOUNT_CHANGED)


def asked_now(identity: str) -> bool:
    """Whether a person has just asked for the turn IDENTITY. Its later calls go on by themselves."""
    root, name = _root(), _name(identity, _ASKED)
    if _read(root, name) is not None:
        return False
    _write(root, name, "")
    return True


def _names(binding: Mapping[str, object]) -> tuple[str, str]:
    """The names of BINDING's person: the present one, and the one that 0.0.7 made of one sign-in of theirs."""
    from .enrollment import person

    former = [binding.get(name) for name in ("origin", "org_id", "user_id", "credential_id")]
    return _digest(json.dumps(person(binding), sort_keys=True)), _digest(json.dumps(former))


def _marks() -> frozenset[str]:
    from .account import authority
    from .sign_in_token import known_marks

    store = authority()
    record = store.read_tokens().get(store.api_base)
    return frozenset() if record is None else known_marks(record)


def _now(side: bool) -> _Beginning:
    from .side_grant import installed_id

    binding = lease_binding()
    return _Beginning(marks=tuple(sorted(_marks())), lease=() if binding is None else _names(binding),
                      side_grant=installed_id() if side else None)


def _payer(root: Path, identity: str) -> tuple[str, _Beginning | None]:
    """The turn whose account IDENTITY uses, itself or the one that started it, and how that one began."""
    beginning = _beginning(root, identity)
    if beginning is None or beginning.turn is None:
        return identity, beginning
    return beginning.turn, _beginning(root, beginning.turn)


def _beginning(root: Path, identity: str) -> _Beginning | None:
    noted = _read(root, _name(identity, _BEGAN))
    return None if noted is None else _Beginning(**json.loads(noted))


def _root() -> Path:
    from .account import authority

    return authority().token_path().parent / DIRECTORY


def _name(identity: str, of: str = "") -> str:
    return _digest(identity + of)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _periods(root: Path) -> list[Path]:
    return [root / period for period in os.listdir(root)] if root.is_dir() else []


def _read(root: Path, name: str) -> str | None:
    for folder in _periods(root):
        try:
            return (folder / name).read_text()
        except (FileNotFoundError, NotADirectoryError):
            continue
    return None


def _write(root: Path, name: str, account: str) -> str:
    """Write down ACCOUNT, complete or not at all, and give what stands there."""
    period = int(time.time() // LIMITS.turn_account_seconds)
    for folder in _periods(root):
        if folder.name.isdecimal() and int(folder.name) < period - 1:
            shutil.rmtree(folder, ignore_errors=True)
    folder = root / str(period)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, draft = tempfile.mkstemp(dir=folder)
    try:
        with os.fdopen(descriptor, "w") as stream:
            stream.write(account)
        try:
            os.link(draft, folder / name)
        except FileExistsError:
            return (folder / name).read_text()
    finally:
        os.unlink(draft)
    return account
