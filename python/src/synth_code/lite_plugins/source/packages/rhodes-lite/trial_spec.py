"""What a trial may be, checked before anything is stored or sent."""

from __future__ import annotations

from enum import StrEnum
import os

import controller
from core import check, digest, encode, identifier
import model_step

__all__ = ["Blocker", "Stop", "cohort", "over_limit", "preflight", "provider_name", "require_spec", "spec_digest"]

CASES_MAX = 100
CASE_TEXT_MAX = 4096
FIXTURE = "fixture"
STAND_IN = model_step.STAND_IN


class Blocker(StrEnum):
    """Why a valid trial would not start now."""

    CONFLICT = "trial_conflict"
    BUSY = "workspace_busy"
    NO_PROVIDER = "synth_code_unavailable"
    NO_STAND_IN = "stand_in_unavailable"
    NO_CONTROLLER = "orchestra_cli_unavailable"


class Stop(StrEnum):
    """Why a running trial starts no further case."""

    LIMIT_REACHED = "token_limit_reached"
    USAGE_MISSING = "token_usage_missing"


def over_limit(spec, usages):
    """Whether answers that reported USAGES leave room for another case."""
    if "token_limit" not in spec:
        return None
    totals = [usage and usage.get("total_tokens") for usage in usages]
    if None in totals:
        # An answer without a count would let the trial pass its limit unseen.
        return Stop.USAGE_MISSING
    return Stop.LIMIT_REACHED if sum(totals) >= spec["token_limit"] else None


def provider_name(spec):
    """Who answers the cases. A stand-in is never recorded under a real provider's name."""
    if spec["model"] == FIXTURE:
        return FIXTURE
    return STAND_IN if STAND_IN in spec else spec["provider"]


def require_spec(a):
    model, cases = a["model"], a["cases"]
    if model == FIXTURE:
        check(not {"provider", "effort", STAND_IN, "token_limit"} & set(a), "invalid_spec")
    else:
        identifier(model)
        check(
            a.get("provider") in model_step.PROVIDERS
            and a.get("effort", "low") in model_step.EFFORTS
            and "budget_usd" not in a
            and a.get("token_limit", 1) > 0,
            "invalid_spec",
        )
        # Only the Synth route can be pointed at a loopback server.
        check(STAND_IN not in a or a["provider"] == "synth", "invalid_spec")
    check(type(cases) is list and 0 < len(cases) <= CASES_MAX, "invalid_spec")
    check(
        a.get("orchestrator", "orchestra") == "orchestra"
        and a.get("budget_usd", 0) == 0
        and a.get("evaluator", "exact") == "exact"
        and a.get("seed", 0) == 0
        and a.get(STAND_IN, True) is True,
        "unsupported_spec",
    )
    fields = {"prompt", "expected"} | ({"prediction"} if model == FIXTURE else set())
    for case in cases:
        check(
            isinstance(case, dict)
            and set(case) == fields
            and all(isinstance(case[f], str) and len(case[f]) <= CASE_TEXT_MAX for f in fields),
            "invalid_case",
        )


def spec_digest(a):
    return digest(encode(a).encode())


def cohort(a):
    """Trials with one cohort answered the same questions. Stand-in answers are a cohort apart."""
    questions = [[case["prompt"], case["expected"]] for case in a["cases"]]
    return digest(encode([questions, STAND_IN] if STAND_IN in a else questions).encode())


def blocker(w, a):
    row = w.db.execute("SELECT hash FROM trials WHERE id=?", (a["id"],)).fetchone()
    if row:
        return None if row[0] == spec_digest(a) else Blocker.CONFLICT
    if w.db.execute("SELECT 1 FROM trials WHERE state='running'").fetchone():
        return Blocker.BUSY
    if a["model"] != FIXTURE and not model_step.provider_python().is_file():
        return Blocker.NO_PROVIDER
    if STAND_IN in a and not all(os.environ.get(name) for name in model_step.STAND_IN_SETTINGS):
        return Blocker.NO_STAND_IN
    if "orchestrator" in a:
        try:
            controller.executable()
        except ValueError:
            return Blocker.NO_CONTROLLER
    return None


def preflight(w, a):
    """Say what `submit` would do. Nothing is stored and no model is called."""
    require_spec(a)
    recorded = w.db.execute("SELECT 1 FROM trials WHERE id=?", (a["id"],)).fetchone() is not None
    refused = blocker(w, a)
    starts = refused is None and not recorded
    return {
        "id": a["id"],
        "hash": spec_digest(a),
        "cohort": cohort(a),
        "total": len(a["cases"]),
        "answers_from": provider_name(a),
        "recorded": recorded,
        "ready": refused is None,
        "blocker": refused,
        "model_calls": len(a["cases"]) if starts and a["model"] != FIXTURE else 0,
        "token_limit": a.get("token_limit"),
        # Only a paid call can prove the account, so preflight does not claim it.
        "account": "not_checked" if a["model"] != FIXTURE else "not_needed",
    }
