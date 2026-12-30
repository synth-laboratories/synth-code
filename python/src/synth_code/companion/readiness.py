"""Sanitized readiness by route, and optional owner-requested usage reconciliation."""
from __future__ import annotations

import os
import re
import time
from datetime import UTC, datetime
from decimal import ROUND_CEILING, Decimal

from .. import account, account_summary
from ..account_http import AdapterError
from ..edition import beta_env
from .storage import Local, key


def _units(amount) -> int | None:
    value = account_summary._usd(amount)
    if value is None or value < 0 or value > Decimal(9223372036854):
        return None
    return int((value * 1_000_000).to_integral_value(rounding=ROUND_CEILING))


def _age(value, now):
    if type(value) in (float, int):
        return "expired" if value <= now else "current"
    parsed = account_summary.parse_instant(value)
    if parsed is None:
        return "unknown"
    return "expired" if parsed.timestamp() <= now else "current"


_NEXT = {
    "unbound": "review_binding",
    "revoked": "new_authorized_run",
    "paused": "review_pause",
    "pending_settlement": "reconcile_receipts",
    "cap_exhausted": "inspect_usage",
    "subscription_unverified": "check_subscription",
    "expired": "check_account",
    "no_customer_inference_grant": "review_inference_access",
    "signed_out": "sign_in",
    "denied_scope": "inspect_scope",
    "rate_limited": "wait_for_reset",
    "partial": "refresh_usage",
    "unknown": "check_account",
    "included_allowance_exhausted": "inspect_reset",
    "served_model_unverified": "inspect_model_receipt",
}


def _host_status(bound):
    status = bound.get("status", "unbound")
    return status if status in ("unbound", "paused", "active", "revoked") else "unknown"


_SPEECH_MICROPHONE = frozenset({"authorized", "denied", "restricted", "not_determined", "unsupported"})
_SPEECH_ENGINE = frozenset({"ready", "unavailable", "model_missing", "error"})
_SHORTCUT_STATUS = frozenset({"registered", "conflict", "in_use", "unavailable"})


def _safe_shortcut_choice(value) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or len(cleaned.encode()) > 24 or any(ord(c) < 32 for c in cleaned):
        return None
    return cleaned


def diagnose_input(*, speech: dict | None = None, shortcut: dict | None = None) -> dict:
    """Project closed-vocabulary local speech and shortcut readiness diagnostics.

    Voice input is strictly on-device with zero cloud fallback and zero raw audio
    retention; keyboard text input always remains available as a fallback.
    """
    transcription = {
        "route": "on_device_only",
        "availability": "check_on_mac",
        "cloud_fallback": False,
        "model_submission": "separate",
        "next": "text_available",
    }
    if isinstance(speech, dict):
        mic = speech.get("microphone")
        engine = speech.get("transcription")
        if mic not in _SPEECH_MICROPHONE:
            mic = "unsupported" if mic is not None else None
        if engine not in _SPEECH_ENGINE:
            engine = "unavailable" if engine is not None else None
        if engine in {"unavailable", "model_missing", "error"}:
            availability, reason, next_action = (
                "transcription_unavailable",
                "local_transcription_unavailable",
                "text_available",
            )
            voice_ready = False
        elif mic in {"denied", "restricted"}:
            availability, reason, next_action = (
                "microphone_denied",
                "microphone_permission_denied",
                "grant_microphone_or_use_text",
            )
            voice_ready = False
        elif mic == "unsupported":
            availability, reason, next_action = (
                "keyboard_only",
                "microphone_unsupported",
                "text_available",
            )
            voice_ready = False
        elif mic == "not_determined":
            availability, reason, next_action = (
                "microphone_permission_pending",
                "microphone_permission_pending",
                "allow_microphone_or_use_text",
            )
            voice_ready = False
        elif mic == "authorized" and engine == "ready":
            availability, reason, next_action = (
                "ready",
                "local_whisper_ready",
                "editable_draft",
            )
            voice_ready = True
        else:
            availability, reason, next_action = (
                "keyboard_only",
                "voice_unverified",
                "text_available",
            )
            voice_ready = False
        transcription.update(
            availability=availability,
            reason=reason,
            next=next_action,
            voice_ready=voice_ready,
            keyboard_fallback=True,
            raw_audio_retained=False,
        )

    result = {"transcription": transcription}
    if isinstance(shortcut, dict):
        raw_status = shortcut.get("status")
        status = raw_status if raw_status in _SHORTCUT_STATUS else "unavailable"
        choice = _safe_shortcut_choice(shortcut.get("choice"))
        if status in {"conflict", "in_use"}:
            result["shortcut"] = {
                "status": "shortcut_in_use",
                "choice": choice,
                "available": False,
                "menu_bar_available": True,
                "keyboard_fallback": True,
                "next": "choose_alternate_shortcut",
            }
        elif status == "registered":
            result["shortcut"] = {
                "status": "registered",
                "choice": choice,
                "available": True,
                "menu_bar_available": True,
                "keyboard_fallback": True,
                "next": "ready",
            }
        else:
            result["shortcut"] = {
                "status": "shortcut_unavailable",
                "choice": choice,
                "available": False,
                "menu_bar_available": True,
                "keyboard_fallback": True,
                "next": "use_menu_bar_or_text",
            }
    return result


def project(
    auth: dict,
    bound: dict,
    *,
    parent: bool,
    now=None,
    speech: dict | None = None,
    shortcut: dict | None = None,
) -> dict:
    now = time.time() if now is None else now
    identity = auth.get("account") if isinstance(auth.get("account"), dict) else {}
    funding = account_summary._funding(auth)
    allowance = account_summary.FreeAllowance.from_funding(funding)
    usage = auth.get("usage_state", "unverified")
    if usage not in ("unverified", "ok", "unavailable", "signed_out", "denied_scope", "rate_limited", "partial"):
        usage = "unavailable"
    plan = account_summary._plan(auth, funding)
    if plan and not re.fullmatch(r"[A-Za-z ]{1,32}", plan):
        plan = None
    authenticated = auth.get("authenticated")
    signed_in = "signed_in" if authenticated is True else "signed_out" if authenticated is False else "unknown"
    source = auth.get("inference_authorization", "unknown")
    if _age(auth.get("inference_expires_at"), now) == "expired" or source == "managed_expired":
        source = "expired"
    if _age(auth.get("expires_at"), now) == "expired":
        signed_in = "expired"
    if source not in {"managed_unverified", "preissued", "no_customer_inference_grant", "expired"}:
        source = "unverified"
    provider = bound.get("provider")
    budget = bound.get("budget") or {}
    status = _host_status(bound)
    direct = bound.get("host") == "manager"
    host_status = "unbound" if direct else status
    if status != "active":
        reason = status
    elif budget.get("held_micros", 0) > 0:
        reason = "pending_settlement"
    elif budget.get("remaining_steps") == 0 or budget.get("remaining_micros") == 0:
        reason = "cap_exhausted"
    elif provider in {"chatgpt-subscription", "morph-subscription", "reflection-subscription", "on-device"}:
        reason = "subscription_unverified"
    elif usage in {"signed_out", "denied_scope", "rate_limited", "partial"}:
        reason = usage
    elif signed_in != "signed_in":
        reason = signed_in
    elif source in {"expired", "no_customer_inference_grant"}:
        reason = source
    elif allowance and allowance.remaining <= 0 and allowance.reset_at.timestamp() > now and usage == "ok":
        reason = "included_allowance_exhausted"
    else:
        reason = "served_model_unverified"
    input_diag = diagnose_input(speech=speech, shortcut=shortcut)
    projected = {
        "identity": signed_in, "usage": usage, "plan": plan,
        "organization": key(identity["org_id"])[:12] if identity.get("org_id") else None,
        "included": ({"used_usd": str(allowance.used), "remaining_usd": str(allowance.remaining),
                      "reset_at": allowance.reset_at.isoformat(),
                      "fresh": allowance.reset_at.timestamp() > now and usage == "ok"}
                     if allowance else None),
        ("manager" if direct else "advisor"): {"provider": provider, "selected": bound.get("model"), "access": reason, "next": _NEXT[reason],
                    "authorization": source if provider == "inkling-2-mini" else "separate",
                    "budget": budget},
        "codex": {"status": host_status, "cost": "separate",
                  "next": "inspect_session" if host_status == "active" else _NEXT[host_status]},
        "transcription": input_diag["transcription"],
        "hillclimb": {"parent": "present_unverified" if parent else "missing",
                       "grant": "separate_owner_approval", "route": "local_with_metered_proposer",
                       "next": "inspect_launch" if parent else "check_launch_authority"},
        "feedback": "no_automatic_reporting",
    }
    if "shortcut" in input_diag:
        projected["shortcut"] = input_diag["shortcut"]
    return projected


def inspect(local: Local, *, refresh=False):
    try:
        auth = account.account_status() if refresh else account.local_status()
    except (AdapterError, OSError, ImportError, ValueError):
        auth = {"usage_state": "unavailable"}
    parent = bool(os.getenv("SYNTH_API_KEY") or beta_env("SYNTH_CODE_SHOAL_PARENT_KEY_FILE"))
    result = project(auth, local.client.companion("status"), parent=parent)
    from .catalog import project_pack
    activation = project_pack(local, "hillclimb")["status"]
    result["hillclimb"]["activation"] = activation
    if activation != "active":
        result["hillclimb"]["next"] = "inspect_plugin"
    return result


def steps(client):
    after = 0
    rows = []
    for _ in range(256):
        page = client.companion("usage", after=after)
        for row in page["records"]:
            if type(row["cursor"]) is not int or row["cursor"] <= after:
                raise ValueError("usage_cursor_invalid")
            rows.append(row)
            after = row["cursor"]
        if len(page["records"]) < 8:
            if len(rows) != page["summary"]["steps"]:
                raise ValueError("usage_snapshot_changed")
            return {"records": rows, "summary": page["summary"]}
    raise ValueError("usage_scan_incomplete")


def _reported(receipt, field):
    value = (receipt.get("accounting") or {}).get(field, {})
    if value.get("status") == "reported":
        return value.get("value")
    return None


def compare(usage: dict, org: str, records: list[dict]) -> dict:
    """A plan, account delta or Shoal receipt id is never a Core usage identity."""
    results = []
    owners = set()
    seen_responses = set()
    total = 0
    for step in usage["records"]:
        receipt = step.get("receipt") or {}
        response = receipt.get("response_id")
        record_id = receipt.get("settled_record") or _reported(receipt, "usage_record")
        result = {"turn": step["turn"], "step": step["step"], "state": "unresolved",
                  "served": receipt.get("model"), "checkpoint": receipt.get("checkpoint"),
                  "usage": receipt.get("usage"), "funding": "unreported"}
        results.append(result)
        if receipt.get("basis") == "not_dispatched":
            result.update(state="refused", charge_micros=0)
            continue
        if receipt.get("basis") == "unpriced" and usage["summary"]["basis"] == "subscription":
            result.update(state="unpriced", funding="subscription")
            continue
        if (not org or receipt.get("organization") != org or not response
                or receipt.get("basis") != "metered"):
            continue
        if response in seen_responses:
            raise ValueError("duplicate_served_response")
        seen_responses.add(response)
        matches = [r for r in records if r.get("response_id") == response
                   or (record_id and r.get("record_id") == record_id)]
        if not matches:
            continue
        if len(matches) != 1:
            raise ValueError("ambiguous_usage")
        row = matches[0]
        rid = row.get("record_id")
        charge = _units(row.get("charge"))
        if (not rid or rid in owners or (record_id and rid != record_id)
                or row.get("response_id") not in (None, response) or row.get("org_id", org) != org
                or charge is None or charge != receipt.get("charge_micros")
                or charge > step["ceiling_micros"]):
            raise ValueError("usage_conflict")
        total += charge
        owners.add(rid)
        funding = row.get("funding_source")
        if funding not in {"covered", "ordinary"}:
            funding = "unreported"
        proof = receipt.get("included") is True or _reported(receipt, "funding_source") == "included"
        if proof and (not charge or funding == "covered" or record_id != rid):
            raise ValueError("funding_proof_conflict")
        result.update(state="matched", charge_micros=charge, record_id=rid,
                      funding="included" if proof else funding)
    complete = bool(results) and all(r["state"] in ("matched", "refused") for r in results)
    if complete and total != usage["summary"].get("charged_micros"):
        raise ValueError("usage_total_conflict")
    included = complete and total > 0 and all(
        not r.get("charge_micros") or r["funding"] == "included" for r in results
    )
    return {"advisor": results, "matched_micros": total, "complete": complete,
            "unrelated_records": len(records) - len(owners),
            "budget": usage["summary"], "included_only": "verified" if included else "unverified",
            "foreground": "separate_host_receipt_required"}


def reconcile(local: Local, period="current", fetch=None, *, proof_reader=None):
    """Explicit read only. Fixed organization and UTC bounds across all pages."""
    if period not in ("current", "7d", "30d"):
        raise ValueError("unsupported_usage_window")
    usage = steps(local.client)
    if usage["summary"]["basis"] == "subscription":
        return compare(usage, "", [])
    fetch = fetch or account.account_status
    window = account.usage_window(period, now=datetime.now(UTC))
    bounds = (window["since"], window["until"])
    org = cursor = None
    seen = set()
    records = []
    for _ in range(32):
        reply = fetch(period=period, include_records=True, bounds=bounds, cursor=cursor)
        identity = (reply.get("account") or {}).get("org_id")
        if (reply.get("usage_state") != "ok" or not identity or org not in (None, identity)):
            raise ValueError("usage_scope_unverified")
        org = identity
        page = reply.get("usage_records") or {}
        if not isinstance(page.get("items"), list):
            raise ValueError("usage_records_missing")  # noqa: TRY004 - malformed service response
        records.extend(page["items"])
        cursor = page.get("next_cursor")
        if cursor is None:
            summary = compare(usage, org, records)
            # An injected account port never opens a second, live service connection.
            if proof_reader is not None or fetch is account.account_status:
                checked = settle(local, usage, org, records, reader=proof_reader)
                if checked:
                    usage = steps(local.client)
                    summary = compare(usage, org, records)
                summary["settlements"] = checked
            return summary | {"window": window}
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            raise ValueError("usage_cursor_invalid")
        seen.add(cursor)
    raise ValueError("usage_scan_incomplete")

def _read_existing(organization):
    from .. import enrollment, side_enrollment
    from ..account_http import api

    token, org = side_enrollment.existing_side_credential()
    if org != organization:
        raise ValueError("usage_scope_unverified")

    def by_id(receipt_id):
        return api(enrollment.SHOAL + "/v1/receipts/" + receipt_id, token, method="GET")[0]

    return by_id


def _proof(step, org, record, response):
    prior = step["receipt"]
    if (response.get("id") != prior["receipt_id"] or response.get("schema_version") != "1"
            or prior.get("organization") != org or record.get("org_id", org) != org):
        raise ValueError("settlement_identity_changed")
    if response.get("revision") != 1 or response.get("request_state") != "completed":
        return None
    price = response.get("pricing")
    if (not isinstance(price, dict) or price.get("status") != "final" or price.get("currency") != "USD"
            or price.get("charge_kind") != "final" or price.get("basis") != "metered_usage"
            or not isinstance(price.get("charge"), str)):
        return None
    usage_id = response.get("usage_record_id")
    source = response.get("funding_source")
    current_record = record.get("record_id")
    previous_record = _reported(prior, "usage_record")
    if (not current_record or usage_id not in (None, current_record)
            or previous_record not in (None, current_record)
            or record.get("response_id") != prior["response_id"]
            or source not in (None, "included") or bool(usage_id) != bool(source)):
        raise ValueError("usage_record_changed")
    charge = _units({"amount": price["charge"], "currency": "USD"})
    if (charge is None or charge != _units(record.get("charge")) or charge > step["ceiling_micros"]
            or prior.get("charge_micros") not in (None, charge)
            or source == "included" and (charge == 0 or record.get("platform_covered") is True)):
        raise ValueError("settlement_charge_changed")
    for name in ("input_tokens", "output_tokens"):
        original = (prior.get("usage") or {}).get(name)
        if original is not None and record.get(name) not in (None, original):
            raise ValueError("usage_tokens_changed")
    return {"turn": step["turn"], "step": step["step"], "request_key": prior["request_key"],
            "response_id": prior["response_id"], "receipt_id": prior["receipt_id"],
            "organization": org, "record_id": current_record, "revision": 1, "charge_usd": price["charge"],
            "record_micros": charge, "included": source == "included"}


def settle(local, usage, org, records, *, reader=None):
    """Recover a provisional charge without submitting another model request."""
    validated = []
    for step in usage["records"]:
        receipt = step.get("receipt") or {}
        if (receipt.get("basis") not in ("metered", "unresolved") or receipt.get("settlement_seq")
                or receipt.get("organization") != org or not receipt.get("response_id")
                or not re.fullmatch(r"[a-zA-Z0-9_-]{1,192}", receipt.get("receipt_id") or "")):
            continue
        if len(validated) >= 16:
            break
        matches = [r for r in records if r.get("response_id") == receipt["response_id"]]
        if len(matches) != 1:
            continue
        try:
            if reader is None:
                reader = _read_existing(org)
            remote = reader(receipt["receipt_id"])
        except (AdapterError, OSError, ImportError):
            break
        if not isinstance(remote, dict):
            continue
        proof = _proof(step, org, matches[0], remote)
        if proof:
            validated.append(proof)
    if len({p["record_id"] for p in validated}) != len(validated):
        raise ValueError("duplicate_settlement")
    return [local.client.companion("reconcile_proof", proof=p) for p in validated]
