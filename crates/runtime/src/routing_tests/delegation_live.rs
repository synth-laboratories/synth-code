//! SYN-6299: the live delegation condition the deterministic control never hit.
//!
//! In the scripted control, Core ends its turn right after `delegate_subagents`, and
//! the turn completion wakes the claim loop. A live Core keeps stepping (reading
//! files) while its children wait. Dec 7 QA journals: the children stayed
//! `pending_init` until an unrelated commit happened to wake the claim loop, or for
//! the rest of the session when none came; Core never received a result.
//!
//! Guard: the step that commits the delegation nudges the claim loop before the
//! parent's next step is sent, and the children claim, settle and deliver to Core
//! while Core's turn is still open. Removing `journal.calls_committed()` from
//! `step_loop::drive_cancellable` fails this test.
use super::{RUN, claim, completed, count, fixture, reran_with_provider};
use crate::step_loop::{StepJournal, StepLoopOutcome, StepRole, StepTransport, StepTurn, drive_cancellable};
use crate::tool_registry::{ToolRegistry, ToolSurface};
use anyhow::Result;
use rusqlite::Connection;
use serde_json::value::RawValue;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Mutex;

/// The test journal; counts the claim-loop nudges the step loop sends.
struct NudgedJournal {
    db: Mutex<Connection>,
    nudges: AtomicUsize,
}

impl StepJournal for NudgedJournal {
    async fn transact<R: Send + 'static>(
        &self,
        work: impl FnOnce(&mut Connection) -> Result<R> + Send + 'static,
    ) -> Result<R> {
        let mut db = self.db.lock().map_err(|_| anyhow::anyhow!("test_journal_poisoned"))?;
        work(&mut db)
    }

    fn calls_committed(&self) {
        self.nudges.fetch_add(1, Ordering::SeqCst);
    }
}

const DELEGATE: &str = r#"{"call_id":"d1","name":"delegate_subagents","arguments":"{\"assignments\":[{\"id\":\"scout\",\"goal\":\"Map\"},{\"id\":\"tester\",\"goal\":\"Test\"}]}"}"#;
const READ: &str = r#"{"call_id":"r1","name":"read_file","arguments":"{\"path\":\"policy.py\"}"}"#;

/// A live Core: step 0 delegates, step 1 keeps working (reads a file), step 2 answers.
/// At step 1 and step 2 it records what the claim loop could see while Core's turn is open.
struct LiveCore<'a> {
    journal: &'a NudgedJournal,
    sent: usize,
    /// (nudges seen, claimed turn) at each step after the delegation committed.
    observed: Vec<(usize, Option<String>)>,
}

impl StepTransport for LiveCore<'_> {
    async fn send(&mut self, _request: &RawValue, idempotency_key: &str) -> Result<crate::step_receipt::StepReceipt> {
        let step = self.sent;
        self.sent += 1;
        if step > 0 {
            // The claim loop runs only when nudged; claim exactly when production would.
            let nudges = self.journal.nudges.load(Ordering::SeqCst);
            let claimed = if nudges > 0 {
                let mut db = self.journal.db.lock().map_err(|_| anyhow::anyhow!("test_journal_poisoned"))?;
                let child = claim(&mut db)?;
                crate::turn_settlement::finish(&mut db, RUN, &child, completed(&format!("result of {child}"))?)?;
                Some(child)
            } else {
                None
            };
            self.observed.push((nudges, claimed));
        }
        let calls = match step {
            0 => DELEGATE,
            1 => READ,
            _ => "",
        };
        let wire = format!(
            r#"{{"provider":"inkling-2-mini","organization":null,"request_idempotency_key":"{idempotency_key}","shoal_receipt_id":"rcpt_{step}","accounting":{{"usage_record":{{"status":"unreported","reason":"not_reported_by_shoal"}},"funding_source":{{"status":"reported","value":"fs_1"}}}},"pricing":null,"model":"inkling-2-mini","checkpoint":null,"turn":"resp_{step}","step":{step},"messages":[{{"message_id":"m{step}","index":0,"phase":"final","text":"said {step}","stream_final":true}}],"usage":{{"input_tokens":20,"output_tokens":5,"total_tokens":25}},"fixture":false,"history_verified":false,"function_calls":[{calls}]}}"#
        );
        Ok(serde_json::from_str(&wire)?)
    }
}

#[tokio::test]
async fn children_claim_and_deliver_while_core_keeps_stepping() -> Result<()> {
    if reran_with_provider("live::children_claim_and_deliver_while_core_keeps_stepping")? {
        return Ok(());
    }
    let db = fixture()?;
    let cause: i64 = db.query_row("SELECT seq FROM jobs WHERE run=? AND id='core-turn'", [RUN], |row| row.get(0))?;
    let journal = NudgedJournal { db: Mutex::new(db), nudges: AtomicUsize::new(0) };
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"delegate"}"#.to_owned())?;
    let turn = StepTurn {
        run: RUN,
        turn: "core-turn",
        actor: "core",
        role: StepRole::Core,
        provider: crate::roles::DispatchProvider::Inkling,
        model: crate::step_receipt::STEP_MODEL,
        effort: None,
        instructions: "be brief",
        user_input: &user,
        cause,
        byte_limit: 64 * 1024,
    };
    let registry = ToolRegistry::new(ToolSurface::WorkspaceAndAgent);
    let mut core = LiveCore { journal: &journal, sent: 0, observed: Vec::new() };
    let outcome = drive_cancellable(&journal, &registry, &turn, &mut core, &|| false).await?;
    assert!(matches!(outcome, StepLoopOutcome::Finished(_)), "Core's turn did not finish");
    // Before Core's step 1 was sent, the delegation's commit had already nudged the claim loop.
    let (nudges_at_step_1, first) = core.observed.first().cloned().unwrap_or_default();
    assert!(nudges_at_step_1 >= 1, "delegation committed without nudging the claim loop: {:?}", core.observed);
    let claimed: Vec<String> = core.observed.iter().filter_map(|(_, child)| child.clone()).collect();
    assert_eq!(claimed.len(), 2, "both children claim while Core steps: {:?}", core.observed);
    assert!(first.is_some_and(|child| child.starts_with("node-")), "{:?}", core.observed);
    let mut db = journal.db.lock().map_err(|_| anyhow::anyhow!("test_journal_poisoned"))?;
    // Both results reached Core's inbox, and Core owes exactly one engine wake.
    assert_eq!(count(&db, "SELECT count(*) FROM inbox WHERE run=? AND recipient='core'")?, 2);
    assert_eq!(count(&db, "SELECT count(*) FROM nodes WHERE run=? AND state='open'")?, 0);
    assert_eq!(
        count(&db, "SELECT count(*) FROM module_jobs WHERE run=? AND role='core' AND id LIKE 'delegation-%'")?,
        1
    );
    // Core's turn settles; the owed wake then runs as Core's next turn and consumes both results.
    crate::turn_settlement::finish(&mut db, RUN, "core-turn", completed("Delegated; reading meanwhile.")?)?;
    let woken = claim(&mut db)?;
    assert!(woken.starts_with("delegation-"), "{woken}");
    let role: String = db.query_row("SELECT role FROM turns WHERE run=? AND id=?", [RUN, woken.as_str()], |r| r.get(0))?;
    assert_eq!(role, "core");
    assert_eq!(count(&db, "SELECT count(*) FROM inbox WHERE run=? AND recipient='core' AND consumed IS NULL")?, 0);
    Ok(())
}

/// A delegate whose step never got a credential permit (`CredentialBusy`, the shared
/// Inkling lane in the Dec 7 runs) settles its node as errored with the typed code, and
/// Core receives that result and its wake: an undeliverable result is never silence.
#[test]
fn a_child_that_never_got_a_credential_reports_the_typed_fault_to_core() -> Result<()> {
    if reran_with_provider("live::a_child_that_never_got_a_credential_reports_the_typed_fault_to_core")? {
        return Ok(());
    }
    let mut db = fixture()?;
    super::delegate(&mut db, "call-1", serde_json::json!([{"id":"scout","goal":"Map"}]))?;
    let child = claim(&mut db)?;
    let busy = crate::step_transport::StepTransportError::CredentialBusy(crate::credential_gate::CredentialWaitExpired {
        waited: std::time::Duration::from_secs(engine_core::limits::PROVIDER_CREDENTIAL_WAIT_SECONDS),
        attempts: engine_core::limits::PROVIDER_CREDENTIAL_FOREGROUND_ATTEMPTS,
    });
    let fault = crate::fault::EngineFault::new(
        "inkling-2-mini",
        crate::fault::Stage::Provider,
        busy.fault_code(),
        "Provider rate limit reached",
        crate::fault::FaultIds::turn(RUN, &child),
    );
    crate::turn_settlement::finish(&mut db, RUN, &child, crate::worker::AdapterOutcome::failure(fault))?;
    let inbox: Vec<String> = db
        .prepare("SELECT message FROM inbox WHERE run=? AND recipient='core' ORDER BY seq")?
        .query_map([RUN], |row| row.get(0))?
        .collect::<rusqlite::Result<_>>()?;
    assert_eq!(inbox, ["Subagent scout did not finish: it failed (Provider rate limit reached)."]);
    let state: String = db.query_row("SELECT state FROM nodes WHERE run=? AND id='scout'", [RUN], |row| row.get(0))?;
    assert_eq!(state, "failed");
    assert_eq!(count(&db, "SELECT count(*) FROM module_jobs WHERE run=? AND role='core'")?, 1);
    // `rate_limit_exceeded` does not pause the provider. The wake waits only for Core's open
    // turn: nothing is claimable while it runs, and the wake runs once it settles.
    assert_eq!(count(&db, "SELECT count(*) FROM provider_pauses WHERE run=?")?, 0);
    assert!(crate::composition::claim(&mut db)?.is_none(), "a second Core turn claimed while one is open");
    crate::turn_settlement::finish(&mut db, RUN, "core-turn", completed("Delegated.")?)?;
    let woken = claim(&mut db)?;
    assert!(woken.starts_with("delegation-"), "{woken}");
    Ok(())
}
