//! A binding reserves its remaining authorized amount before each metered step.
//! Ambiguous submissions keep the reservation. An idempotency key alone cannot
//! authorize replay under a renewed principal.
use super::*;
use crate::step_receipt::StepReceipt;
use crate::turn_steps::StepKey;

fn exposure(db: &Connection, run: &str) -> Result<(u64, u64, u32)> {
    Ok(db.query_row(
        "SELECT COALESCE(sum(charged),0),COALESCE(sum(CASE WHEN charged IS NULL THEN ceiling ELSE 0 END),0),
         count(*) FROM angel_steps WHERE run IN (SELECT ?1 UNION ALL SELECT run FROM angel_bindings WHERE json_extract(config,'$.assignment.parent')=?1)",[run],|r|Ok((r.get(0)?,r.get(1)?,r.get(2)?)))?)
}

/// A child reserves against the parent's remaining allowance. Closed workers'
/// receipts stay in the total. A sibling's in-flight step has a bounded hold,
/// while an unresolved receipt blocks the whole family pending reconciliation.
pub(super) fn blocked(db: &Connection, run: &str, b: &Binding) -> Result<bool> {
    Ok(db.query_row("SELECT EXISTS(SELECT 1 FROM angel_steps WHERE charged IS NULL
        AND run IN (SELECT ?1 UNION ALL SELECT run FROM angel_bindings WHERE json_extract(config,'$.assignment.parent')=?1)
        AND (run=?2 OR receipt IS NOT NULL))",
        params![team::parent(run,b),run],|r|r.get(0))?)
}

fn remaining(db: &Connection, run: &str, b: &Binding) -> Result<u64> {
    let (spent, held, _) = exposure(db, team::parent(run, b))?;
    b.cap_micros
        .checked_sub(spent)
        .and_then(|n| n.checked_sub(held))
        .context("advisor_exposure_invalid")
}

pub(super) fn available(db: &Connection, run: &str, b: &Binding) -> Result<bool> {
    Ok(remaining(db, run, b)? > 0)
}

pub(super) fn summary(db: &Connection, run: &str, b: &Binding) -> Result<Value> {
    let (spent, held, steps) = exposure(db, team::parent(run, b))?;
    let remaining = b
        .cap_micros
        .checked_sub(spent)
        .and_then(|n| n.checked_sub(held))
        .context("advisor_exposure_invalid")?;
    if b.subscription_steps != 0 {
        return Ok(
            json!({"basis":"subscription","price":"unpriced","steps":steps,
            "remaining_steps":b.subscription_steps.saturating_sub(steps)}),
        );
    }
    Ok(
        json!({"basis":"metered","cap_micros":b.cap_micros,"charged_micros":spent,
        "held_micros":held,"remaining_micros":remaining,"steps":steps}),
    )
}

pub(super) fn usage(tx: &Transaction<'_>, run: &str, after: u64) -> Result<Value> {
    let a = lookup(tx, run)?.context("advisor_unbound")?;
    let mut statement = tx.prepare(
        "SELECT rowid,turn,step,ceiling,receipt FROM angel_steps WHERE run IN (SELECT ?1 UNION ALL SELECT run FROM angel_bindings WHERE json_extract(config,'$.assignment.parent')=?1) AND rowid>?2 ORDER BY rowid LIMIT 8")?;
    let mut rows = statement.query(params![run, after])?;
    let mut records = Vec::new();
    while let Some(row) = rows.next()? {
        let raw: Option<String> = row.get(4)?;
        let receipt = raw
            .map(|text| serde_json::from_str::<Value>(&text))
            .transpose()?;
        records.push(
            json!({"cursor":row.get::<_,i64>(0)?,"turn":row.get::<_,String>(1)?,
            "step":row.get::<_,u32>(2)?,"ceiling_micros":row.get::<_,i64>(3)?,"receipt":receipt}),
        );
    }
    Ok(json!({"summary":summary(tx,run,&a.binding)?,"records":records}))
}

pub(crate) fn reserve(
    tx: &Transaction<'_>,
    key: &StepKey<'_>,
    actor: &str,
    model: &str,
    provider: &str,
) -> Result<Option<u64>> {
    if !matches!(actor, "advisor" | "manager" | "visualizer") {
        return Ok(None);
    }
    let Some(a) = lookup(tx, key.run)? else {
        return Ok(None);
    };
    let b = &a.binding;
    if b.host == "manager" {
        ensure!(
            actor == team::actor(b) && manager::owns_turn(tx, key.run, key.turn)?,
            "manager_message_required"
        );
    } else if actor != "advisor" {
        return Ok(None);
    }
    ensure!(a.revoked.is_none(), "advisor_revoked");
    ensure!(!paused(tx, key.run)?, "advisor_paused");
    check_profile(tx, key.run, b)?;
    ensure!(
        model == b.model && provider == b.provider,
        "advisor_model_changed"
    );
    ensure!(
        delivery::current(tx, key.run, key.turn, a.position)?,
        "advisor_stale_turn"
    );
    let _lease = owner_lease(tx, key.run, &a)?;
    let previously_requested: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM angel_steps WHERE run=? AND turn=? AND step=?)",
        params![key.run, key.turn, key.step],
        |r| r.get(0),
    )?;
    ensure!(!previously_requested, "advisor_pending_reconciliation");
    let (_, _, steps) = exposure(tx, key.run)?;
    ensure!(!blocked(tx, key.run, b)?, "advisor_pending_reconciliation");
    let ceiling = if b.subscription_steps != 0 {
        ensure!(steps < b.subscription_steps, "advisor_quota_exhausted");
        None
    } else {
        let left = remaining(tx, key.run, b)?;
        ensure!(left > 0, "advisor_cap_exhausted");
        let shared = b.assignment.is_some()
            || (b.host == "manager" && team::clocks(tx, key.run)?.0.is_some());
        // Keep a slot for Manager even with all eight workers active.
        Some(if shared {
            left.min(b.cap_micros.div_ceil(team::SLOTS))
        } else {
            left
        })
    };
    tx.execute(
        "INSERT INTO angel_steps(run,turn,step,ceiling) VALUES(?,?,?,?)",
        params![key.run, key.turn, key.step, ceiling.unwrap_or_default()],
    )?;
    fact(
        tx,
        key.run,
        if b.host == "manager" {
            "manager.reserved"
        } else {
            "advisor.reserved"
        },
        json!({"turn":key.turn,"step":key.step,
        "model":model,"ceiling_micros":ceiling,"generation":a.generation}),
    )?;
    Ok(ceiling)
}

// Exact decimal conversion, including sub-micro tariffs represented in scientific
// notation. Round the final fractional micro upwards, matching the authority.
fn micros(raw: &str) -> Option<u64> {
    if raw.len() > 64 || raw.is_empty() {
        return None;
    }
    let (amount, exponent) = match raw.split_once(['e', 'E']) {
        Some((base, power)) => (base, power.parse::<i32>().ok()?),
        None => (raw, 0),
    };
    if !(-36..=36).contains(&exponent) {
        return None;
    }
    let (whole, frac) = amount.split_once('.').unwrap_or((amount, ""));
    if whole.is_empty()
        || !whole
            .bytes()
            .chain(frac.bytes())
            .all(|c| c.is_ascii_digit())
    {
        return None;
    }
    let value = format!("{whole}{frac}").parse::<u128>().ok()?;
    let places = 6 + exponent - i32::try_from(frac.len()).ok()?;
    let scaled = if places < 0 {
        match 10u128.checked_pow(places.unsigned_abs()) {
            Some(unit) => value.div_ceil(unit),
            None => u128::from(value > 0),
        }
    } else {
        value.checked_mul(10u128.checked_pow(places.unsigned_abs())?)?
    };
    u64::try_from(scaled).ok()
}

pub(crate) fn settle(tx: &Transaction<'_>, key: &StepKey<'_>, receipt: &StepReceipt) -> Result<()> {
    let ceiling: Option<u64> = tx
        .query_row(
            "SELECT ceiling FROM angel_steps WHERE run=? AND turn=? AND step=? AND receipt IS NULL",
            params![key.run, key.turn, key.step],
            |r| r.get(0),
        )
        .optional()?;
    let Some(ceiling) = ceiling else {
        return Ok(());
    };
    let price = serde_json::to_value(&receipt.pricing)?;
    let charged = if ceiling == 0 {
        None
    } else if price["status"] == "final" && price["currency"] == "USD" {
        price["charge"]
            .as_str()
            .and_then(micros)
            .filter(|n| *n <= ceiling)
    } else {
        None
    };
    let basis = if ceiling == 0 {
        "unpriced"
    } else if charged.is_some() {
        "metered"
    } else {
        "unresolved"
    };
    let payload = json!({"turn":key.turn,"step":key.step,"model":receipt.model,"checkpoint":receipt.checkpoint,
        "response_id":receipt.turn,"receipt_id":receipt.shoal_receipt_id,"accounting":receipt.accounting,
        "organization":receipt.organization,"usage":receipt.usage,"basis":basis,"charge_micros":charged,
        "charge_usd":price["charge"],"request_key":receipt.request_idempotency_key});
    tx.execute(
        "UPDATE angel_steps SET charged=?,receipt=? WHERE run=? AND turn=? AND step=?",
        params![charged, payload.to_string(), key.run, key.turn, key.step],
    )?;
    let kind = if manager::owns_turn(tx, key.run, key.turn)? {
        "manager.usage"
    } else {
        "advisor.usage"
    };
    fact(tx, key.run, kind, &payload)?;
    Ok(())
}

/// The adapter reads both authorities. The journal enforces immutable linkage to
/// its admitted response and never trusts an account-wide delta or a new key.
#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Proof {
    turn: String,
    step: u32,
    request_key: String,
    response_id: String,
    receipt_id: String,
    organization: String,
    record_id: String,
    revision: u32,
    charge_usd: String,
    record_micros: u64,
    included: bool,
}

pub(super) fn reconcile(tx: &Transaction<'_>, run: &str, proof: &Proof) -> Result<Value> {
    let (subject, ceiling, raw): (String,u64, String) = tx.query_row(
        "SELECT run,ceiling,receipt FROM angel_steps WHERE
         run IN (SELECT ?1 UNION ALL SELECT run FROM angel_bindings WHERE json_extract(config,'$.assignment.parent')=?1)
         AND turn=?2 AND step=?3 AND json_extract(receipt,'$.request_key')=?4",
        params![run, proof.turn, proof.step,proof.request_key], |row| Ok((row.get(0)?, row.get(1)?,row.get(2)?))
    ).optional()?.context("advisor_receipt_missing")?;
    let run = subject.as_str();
    let mut prior: Value = serde_json::from_str(&raw)?;
    let charged = micros(&proof.charge_usd).context("advisor_charge_invalid")?;
    ensure!(
        ceiling > 0
            && proof.revision == 1
            && charged == proof.record_micros
            && charged <= ceiling
            && (!proof.included || charged > 0)
            && field(&proof.record_id)
            && field(&proof.response_id)
            && field(&proof.organization)
            && field(&proof.receipt_id)
            && !proof.request_key.is_empty()
            && prior["request_key"] == proof.request_key
            && prior["organization"] == proof.organization
            && prior["response_id"] == proof.response_id
            && prior["receipt_id"] == proof.receipt_id
            && (prior["basis"] == "metered" || prior["basis"] == "unresolved")
            && prior["charge_micros"].as_u64().is_none_or(|n| n == charged)
            && prior["charge_usd"]
                .as_str()
                .is_none_or(|n| micros(n) == Some(charged))
            && prior["accounting"]["usage_record"]["value"]
                .as_str()
                .is_none_or(|n| n == proof.record_id)
            && prior["accounting"]["funding_source"]["value"]
                .as_str()
                .is_none_or(|n| (n == "included") == proof.included),
        "advisor_settlement_mismatch"
    );
    let stamp = digest(&serde_json::to_vec(proof)?);
    if let Some(seq) = prior["settlement_seq"].as_i64() {
        ensure!(
            prior["proof_digest"] == stamp,
            "advisor_settlement_conflict"
        );
        return Ok(json!({"seq":seq,"replayed":true}));
    }
    let duplicate: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM angel_steps WHERE receipt IS NOT NULL AND json_extract(receipt,'$.settled_record')=?)",
        [&proof.record_id],|row|row.get(0))?;
    ensure!(!duplicate, "advisor_duplicate_settlement");
    let seq = fact(
        tx,
        run,
        if manager::owns_turn(tx, run, &proof.turn)? {
            "manager.settled"
        } else {
            "advisor.settled"
        },
        json!({
            "turn":proof.turn,"step":proof.step,"charge_micros":charged,
            "record_id":proof.record_id,"response_id":proof.response_id,"proof_digest":stamp,
            "receipt_id":proof.receipt_id,"included":proof.included,"revision":proof.revision
        }),
    )?;
    prior["settlement_seq"] = json!(seq);
    prior["proof_digest"] = json!(stamp);
    prior["settled_record"] = json!(proof.record_id);
    prior["included"] = json!(proof.included);
    prior["charge_micros"] = json!(charged);
    prior["charge_usd"] = json!(proof.charge_usd);
    prior["basis"] = json!("metered");
    tx.execute(
        "UPDATE angel_steps SET charged=?,receipt=? WHERE run=? AND turn=? AND step=?",
        params![charged, prior.to_string(), run, proof.turn, proof.step],
    )?;
    Ok(json!({"seq":seq,"replayed":false}))
}

/// Never release exposure on transport ambiguity, a partial output, or a
/// malformed receipt. Only definite pre-dispatch refusals free the reservation.
pub(crate) fn failure(error: &anyhow::Error) -> (bool, Value) {
    use crate::step_transport::StepTransportError as E;
    let Some(fault) = error.downcast_ref::<E>() else {
        return (false, json!({"reason":"receipt_unconfirmed"}));
    };
    let mut payload = json!({"reason":fault.fault_code().name()});
    let refused = match fault {
        E::CredentialBusy(_) | E::Start { .. } | E::BudgetSettleRefused { .. } | E::StoppedBeforeSending => true,
        E::Fault {
            fault,
            partial,
            output_observed,
        } => {
            payload["stage"] = json!(fault.stage);
            payload["response_id"] = json!(fault.shoal_response_id);
            if let Some(partial) = partial {
                payload["response_id"] = json!(partial.turn);
                payload["usage"] = json!(partial.usage);
            }
            matches!(fault.stage, crate::fault::Stage::Admission)
                && partial.is_none()
                && !*output_observed
                && fault.shoal_response_id.is_none()
        }
        E::ShoalCancellationUnknown { response_id } => {
            payload["response_id"] = json!(response_id);
            false
        }
        _ => false,
    };
    (refused, payload)
}

pub(crate) fn failed(db: &mut Connection, key: &StepKey<'_>, outcome: (bool, Value)) -> Result<()> {
    let tx = db.transaction()?;
    let (refused, mut payload) = outcome;
    let request_key = crate::turn_steps::idempotency_key(&key.identity(&tx)?, key.step);
    payload["turn"] = json!(key.turn);
    payload["step"] = json!(key.step);
    payload["request_key"] = json!(request_key);
    payload["basis"] = json!(if refused {
        "not_dispatched"
    } else {
        "indeterminate"
    });
    let charged = refused.then_some(0_u64);
    let changed = tx.execute(
        "UPDATE angel_steps SET charged=?,receipt=? WHERE run=? AND turn=? AND step=? AND receipt IS NULL",
        params![charged,payload.to_string(),key.run,key.turn,key.step])?;
    if changed == 1 {
        let kind = if manager::owns_turn(&tx, key.run, key.turn)? {
            "manager.interrupted"
        } else {
            "advisor.interrupted"
        };
        fact(&tx, key.run, kind, payload)?;
    }
    tx.commit()?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::micros;
    #[test]
    fn exact_rounding() {
        for (value, expected) in [
            ("0", 0),
            ("0.000000001", 1),
            ("1.99E-6", 2),
            ("3.0000001", 3_000_001),
            ("0.002928", 2928),
        ] {
            assert_eq!(micros(value), Some(expected));
        }
        for raw in ["", "NaN", "-5", "5e99999", "1.2.4"] {
            assert_eq!(micros(raw), None);
        }
    }
}
