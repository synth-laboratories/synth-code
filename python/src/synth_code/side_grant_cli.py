"""`synth-code account --make-side-grant`, `--side-grants` and `--revoke-side-grant` (SUB-304)."""

from __future__ import annotations

import argparse
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from datetime import UTC, datetime, tzinfo
from decimal import Decimal
from pathlib import Path
from typing import Final

from .account import customer
from .account_http import AdapterError
from .account_summary import local_time_text, parse_instant
from .side_grant import SideGrant
from .side_grant_owner import GrantState, OwnerCode, SideGrantRow, Terms, listed, make, refusal
from .side_grant_retire import account_revoke

__all__ = ["add_arguments", "asked", "list_lines", "made_lines", "run", "terms_given"]

_AMOUNT: Final = re.compile(r"[0-9]{1,9}(?:\.[0-9]{1,6})?")
_LASTS: Final = re.compile(r"([1-9][0-9]{0,3})([hd])")
_UNIT_SECONDS: Final = {"h": 3_600, "d": 86_400}
_STATE_WORDS: Final = {
    GrantState.ACTIVE: "Active", GrantState.EXHAUSTED: "Used up",
    GrantState.EXPIRED: "Expired", GrantState.REVOKED: "Revoked",
}


def _limit(text: str) -> int:
    micros = int(Decimal(text).scaleb(6)) if _AMOUNT.fullmatch(text) else 0
    if micros < 1:
        raise argparse.ArgumentTypeError(f"expected US dollars such as 5.00, got {text!r}")
    return micros


def _lasts(text: str) -> int:
    match = _LASTS.fullmatch(text)
    if match is None:
        raise argparse.ArgumentTypeError(f"expected hours or days such as 12h or 30d, got {text!r}")
    return int(match.group(1)) * _UNIT_SECONDS[match.group(2)]


def add_arguments(account: argparse.ArgumentParser) -> None:
    verbs = account.add_mutually_exclusive_group()
    verbs.add_argument("--make-side-grant", type=Path, metavar="FILE", help="Make a side grant and save it in a new file")
    verbs.add_argument("--side-grants", action="store_true", help="List the side grants of your organization")
    verbs.add_argument("--revoke-side-grant", metavar="ID", help="Revoke one side grant of your organization")
    account.add_argument("--grant-limit", type=_limit, metavar="USD", help="Most the new side grant may spend")
    account.add_argument("--grant-lasts", type=_lasts, metavar="TIME", help="Life of the new side grant, such as 12h or 30d")


def asked(args: Mapping[str, object]) -> bool:
    return args["make_side_grant"] is not None or args["side_grants"] is True or args["revoke_side_grant"] is not None


def terms_given(args: Mapping[str, object]) -> bool:
    """Both terms with a grant to make, neither without one."""
    making = args["make_side_grant"] is not None
    return all((args[name] is not None) is making for name in ("grant_limit", "grant_lasts"))


def _usd(micros: int) -> str:
    """The exact amount: a price below one cent is never shown as $0.00."""
    whole, _, part = f"{Decimal(micros).scaleb(-6):,.6f}".partition(".")
    return f"${whole}.{part.rstrip('0').ljust(2, '0')}"


def _when(seconds: int, tz: tzinfo | None) -> str:
    return local_time_text(datetime.fromtimestamp(seconds, UTC), tz)


def _facts(facts: Sequence[tuple[str, str]]) -> list[str]:
    width = max(len(name) for name, _ in facts)
    return [f"      {name:<{width}}   {value}" for name, value in facts]


def made_lines(grant: SideGrant, file: Path, *, tz: tzinfo | None = None) -> list[str]:
    return [f"Side grant made · {grant.grant_id}", *_facts([
        ("File", str(file)), ("Limit", _usd(grant.spend_ceiling_micros)), ("Ends", _when(grant.expires_at, tz)),
        ("Model", grant.model), ("Service", grant.origin)])]


def list_lines(rows: Sequence[SideGrantRow], *, tz: tzinfo | None = None) -> list[str]:
    if not rows:
        return ["Side grants · none"]
    lines = [f"Side grants · {len(rows)}"]
    for row in rows:
        end = ("Ended" if row.state is GrantState.EXPIRED else "Ends", _when(row.expires_at, tz))
        if (revoked := parse_instant(row.revoked_at)) is not None:
            end = ("Revoked", local_time_text(revoked, tz))
        lines.append(f"  {row.grant_id} · {_STATE_WORDS[row.state]}")
        lines.extend(_facts([
            ("Limit", _usd(row.spend_ceiling_micros)), ("Used", _usd(row.settled_micros)),
            *([("Held", _usd(row.held_micros))] if row.held_micros else []),
            end, ("Model", row.model)]))
    return lines


def _public(grant: SideGrant, file: Path) -> dict[str, object]:
    """The grant without its token."""
    return {name: value for name, value in asdict(grant).items() if name != "token"} | {"file": str(file)}


def run(args: Mapping[str, object]) -> str:
    """The output of the one verb ARGS names. Refusals are `OwnerRefused`, or the sign-in's own."""
    as_json, target, grant_id = args["json"], args["make_side_grant"], args["revoke_side_grant"]
    if isinstance(grant_id, str):
        try:
            receipt = account_revoke(grant_id)
        except AdapterError as error:
            raise refusal(error, invalid=OwnerCode.ID_INVALID) or error from error
        return json.dumps(receipt) if as_json else f"Side grant revoked · {grant_id}"
    if isinstance(target, Path):
        limit, lasts = args["grant_limit"], args["grant_lasts"]
        assert type(limit) is int and type(lasts) is int
        file = target.absolute()
        grant = make(file, Terms(limit, lasts), *customer())
        return json.dumps(_public(grant, file)) if as_json else "\n".join(made_lines(grant, file))
    rows = listed(*customer())
    return json.dumps({"grants": [asdict(row) for row in rows]}) if as_json else "\n".join(list_lines(rows))
