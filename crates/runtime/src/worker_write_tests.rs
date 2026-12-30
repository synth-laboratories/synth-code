//! The request that a Swarms turn writes to its adapter, when that process reads late or never.
use super::*;
use crate::{
    journal::append_explicit,
    journal_actor::CommitHints,
    provider_session::{Ahead, StepProcess},
    roles::DispatchProvider,
    run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId},
    step_loop::StepJournal,
    turn_live::LiveRetries,
};
use rusqlite::params;
use std::path::PathBuf;

const RUN: &str = "write-run";
const TURN: &str = "write-turn";
/// More bytes than a pipe holds (64 KiB on macOS and Linux), so the write waits for a reader.
const PAST_ONE_PIPE: usize = 160 * 1024;
/// What Swarms answers once it has the request.
const RECEIPT: &str = r#"{"version":2,"kind":"receipt","provider":"synth-swarms","organization":"org_a","request":"idem-a","remote_run":"run_a","state":"queued","ceiling":"5.00","charge":null}"#;

/// One running Swarms turn, and an adapter process that runs `body`.
struct Fixture {
    dir: PathBuf,
    journal: crate::Journal,
    live: LiveRetries,
}

impl Drop for Fixture {
    fn drop(&mut self) {
        drop(std::fs::remove_dir_all(&self.dir));
    }
}

impl Fixture {
    fn new(label: &str) -> Result<Self> {
        let nonce = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos();
        let dir = std::env::temp_dir().join(format!("worker-write-{label}-{}-{nonce}", std::process::id()));
        std::fs::create_dir_all(dir.join("pgids"))?;
        std::fs::create_dir_all(dir.join("adapters"))?;
        let mut db = crate::journal::open(&dir)?;
        db.execute("INSERT INTO runs VALUES(?)", [RUN])?;
        db.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
        let tx = db.transaction()?;
        let reserved = append_explicit(&tx, RUN, "turn.reserved", 0, json!({"id": TURN, "role": "swarm-dispatch"}), FactMetadata {
            actor: ActorRef::Engine, cause: CauseRef::Turn(TURN), subject: SubjectId::Turn(TURN), turn: Some(TURN), kind_version: 1,
        })?;
        tx.execute("INSERT INTO turns VALUES(?,?,'swarm-dispatch',?,NULL)", params![RUN, TURN, reserved])?;
        tx.execute(
            "INSERT INTO jobs VALUES(?,?,?,NULL,'synth-swarms',?)",
            params![RUN, TURN, reserved, JobPhase::Running.as_str()],
        )?;
        tx.commit()?;
        let (journal, _writer) = crate::Journal::start(db, &dir, CommitHints::default())?;
        Ok(Self { dir, journal, live: LiveRetries::default() })
    }

    fn turn(&self) -> Turn<'_> {
        Turn::for_test(&self.journal, &self.live, RUN, TURN, DispatchProvider::Swarms)
    }

    fn adapter(&self, body: &str) -> Result<ProviderSession> {
        use std::os::unix::fs::PermissionsExt;
        let script = self.dir.join("adapter.sh");
        std::fs::write(&script, format!("#!/bin/sh\n{body}\n"))?;
        std::fs::set_permissions(&script, std::fs::Permissions::from_mode(0o755))?;
        let custody = self.dir.join("pgids");
        let process = StepProcess::start(script.as_os_str(), &custody, Ahead::Modules)?;
        ProviderSession::of_step(process, &custody, "adapters/write.stderr".to_owned())
    }

    /// What the owner's Stop writes.
    async fn stop(&self) -> Result<()> {
        self.journal.transact(|db| crate::turn_settlement::cancel(db, RUN, TURN).map(|_| ())).await
    }
}

fn dispatch() -> Result<ProviderDispatch> {
    Ok(serde_json::from_value(json!({
        "activity_updates": true, "active_nodes": {"nodes": [], "truncated": false}, "active_sources": [],
        "agent_tools": false, "workspace_write": false, "delegated_write": true, "provider": "synth-swarms",
        "role": "swarm-dispatch", "model": null, "effort": null, "service_tier": null, "thread": null,
        "provider_thread_binding": null, "context": "x".repeat(PAST_ONE_PIPE),
        "service": {"question": "Investigate", "ceiling": "1.20"},
        "identity": "run/swarm-dispatch/turn/1", "request_identity": "journal/run/swarm-dispatch/turn/1"
    }))?)
}

fn request(dispatch: &ProviderDispatch) -> AdapterRequest<'_> {
    AdapterRequest {
        dispatch, adapter_timeout_seconds: 60, budgets: &LIMITS, adapter_custody_fd: 4, adapter_session: None,
        this_mac_only: Vec::new(),
    }
}

/// A loaded Mac: the adapter's Python needs 5 s to start. The write once ended after 2 s and failed the turn.
#[tokio::test]
async fn an_adapter_that_reads_after_five_seconds_gets_the_whole_request() -> Result<()> {
    let fixture = Fixture::new("late")?;
    let mut session = fixture.adapter(&format!(
        "sleep 5\nread -r request\n[ \"${{#request}}\" -gt {PAST_ONE_PIPE} ] || exit 51\nprintf '%s\\n' '{RECEIPT}'"
    ))?;
    let (_mailbox, mut controls) = watch::channel(TurnMsg::ControlsCommitted);
    let dispatch = dispatch()?;
    let outcome = read_adapter(
        &fixture.turn(), &mut session, &request(&dispatch), Instant::now() + Duration::from_secs(60), &mut controls,
        &mut AdapterStream::default(), &mut SessionFraming::default(),
    )
    .await?;
    ensure!(matches!(outcome, AdapterOutcome::Complete(_)), "{outcome:?}");
    Ok(())
}

#[tokio::test]
async fn an_adapter_that_never_reads_fails_the_turn_with_what_happened() -> Result<()> {
    let fixture = Fixture::new("never")?;
    let mut session = fixture.adapter("sleep 30")?;
    let (_mailbox, mut controls) = watch::channel(TurnMsg::ControlsCommitted);
    let dispatch = dispatch()?;
    let begun = Instant::now();
    let error = write_request(
        &fixture.turn(), &mut session.input, &request(&dispatch), Duration::from_millis(300), &mut controls,
    )
    .await
    .err()
    .context("a request that nobody read was written")?;
    ensure!(begun.elapsed() < Duration::from_secs(10), "a stuck adapter was kept: {:?}", begun.elapsed());
    let fault = error.downcast_ref::<EngineFault>().context("untyped error")?;
    ensure!(fault.detail.code == FaultCode::AdapterTransport && fault.in_doubt, "{fault:?}");
    ensure!(fault.detail.cause.contains("did not read a frame of") && fault.detail.cause.contains("within 300ms"), "{fault:?}");
    Ok(())
}

/// The longer wait must not hold a Stop back.
#[tokio::test]
async fn stop_ends_a_request_that_the_adapter_has_not_read() -> Result<()> {
    let fixture = Fixture::new("stop")?;
    let mut session = fixture.adapter("sleep 30")?;
    let (mailbox, mut controls) = watch::channel(TurnMsg::ControlsCommitted);
    fixture.stop().await?;
    mailbox.send_replace(TurnMsg::ControlsCommitted);
    let dispatch = dispatch()?;
    let begun = Instant::now();
    let outcome = read_adapter(
        &fixture.turn(), &mut session, &request(&dispatch), Instant::now() + Duration::from_secs(60), &mut controls,
        &mut AdapterStream::default(), &mut SessionFraming::default(),
    )
    .await?;
    ensure!(begun.elapsed() < Duration::from_secs(10), "Stop waited for the adapter: {:?}", begun.elapsed());
    let AdapterOutcome::Failed { fault, .. } = outcome else { anyhow::bail!("a stopped turn completed") };
    ensure!(fault.detail.code == FaultCode::CancelRequested, "{fault:?}");
    Ok(())
}
