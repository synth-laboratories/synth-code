//! Crash each durable prefix of the seeded turn/input/tool lifecycle.
//!
//! This is included as a runtime unit test to call production journal transitions
//! and startup recovery directly. A private sleeping process represents an
//! adapter holding real custody. No provider, gateway or network participates.

use super::{apply, open};
use crate::{
    input_queue, pidfile,
    protocol::{Command, Request, WIRE_VERSION},
    turn_actor::JobPhase,
    turn_settlement,
    worker::AdapterOutcome,
};
use anyhow::{Context, Result, ensure};
use engine_core::{
    input_queue::{Part, Submission},
    lifecycle::{EntityId, Input, UpstreamRefusal},
};
use rusqlite::{Connection, OptionalExtension};
use serde_json::json;
use std::{
    fs,
    path::{Path, PathBuf},
    process::{Child, Command as Process, Stdio},
    sync::mpsc,
    thread,
    time::{Duration, Instant},
};

const RUN: &str = "restart";
const PRIMARY: &str = "primary";
const STEER: &str = "steering";
const TEST: &str = "journal::restart_simulation::sigkill_restarts_each_reachable_durable_prefix";
const FIXTURE_MODE: &str = "SYNTH_CODE_RESTART_FIXTURE";
const WAIT: Duration = Duration::from_secs(5);

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
enum Cut {
    Configured,
    InputQueued,
    TurnReserved,
    AdapterSpawned,
    AdapterStarted,
    ToolOpened,
    SteerPending,
    SteerClaimed,
    SteerAcknowledged,
    CancelRequested,
    AdapterRetired,
    ToolFinished,
    Completed,
    Cancelled,
}

const CUTS: [Cut; 14] = [
    Cut::Configured,
    Cut::InputQueued,
    Cut::TurnReserved,
    Cut::AdapterSpawned,
    Cut::AdapterStarted,
    Cut::ToolOpened,
    Cut::SteerPending,
    Cut::SteerClaimed,
    Cut::SteerAcknowledged,
    Cut::CancelRequested,
    Cut::AdapterRetired,
    Cut::ToolFinished,
    Cut::Completed,
    Cut::Cancelled,
];

impl Cut {
    fn has_adapter(self) -> bool {
        !matches!(
            self,
            Self::Configured
                | Self::InputQueued
                | Self::TurnReserved
                | Self::AdapterRetired
                | Self::Cancelled
        )
    }

    fn phase(self) -> Option<JobPhase> {
        match self {
            Self::Configured | Self::InputQueued => None,
            Self::CancelRequested | Self::AdapterRetired => Some(JobPhase::Stopping),
            Self::Completed => Some(JobPhase::Complete),
            Self::Cancelled => Some(JobPhase::Cancelled),
            _ => Some(JobPhase::Running),
        }
    }

    /// Changed expectation (SYN-6436 follow-up): an Inkling turn reserved and claimed
    /// but killed before its first step was saved (no stepped start, no adapter group)
    /// used to be cancelled `daemon_restart`; its input still rebuilds, so restart now
    /// parks it for the node waker to resume. Every later cut keeps today's settlement.
    fn resumes(self) -> bool {
        matches!(self, Self::TurnReserved | Self::AdapterSpawned)
    }

    fn open_tool(self) -> bool {
        matches!(
            self,
            Self::ToolOpened
                | Self::SteerPending
                | Self::SteerClaimed
                | Self::SteerAcknowledged
                | Self::CancelRequested
                | Self::AdapterRetired
        )
    }

    fn committed_tool(self) -> bool {
        self.open_tool() || matches!(self, Self::ToolFinished | Self::Completed | Self::Cancelled)
    }
}

fn request(db: &mut Connection, command: Command) -> Result<()> {
    apply(
        db,
        Request {
            version: WIRE_VERSION,
            run: RUN.into(),
            viewer: None,
            command,
        },
    )?;
    Ok(())
}

fn input(id: &str, expected_turn_id: Option<EntityId>) -> Submission {
    Submission {
        id: EntityId(id.into()),
        target: EntityId("core".into()),
        parts: vec![Part::Text {
            text: "Exercise the restart fixture".into(),
        }],
        expected_turn_id,
        cause_seq: None,
    }
}

fn claim(db: &mut Connection, expected: &str) -> Result<()> {
    use crate::advice::jobs::Claim;
    let claim = input_queue::claim(db)?.context("durable input cannot be claimed")?;
    ensure!(
        matches!(claim, Claim::Dispatch { run, id, .. } if run == RUN && id == expected),
        "claim did not preserve FIFO identity for {expected}"
    );
    Ok(())
}

fn receipt() -> Result<AdapterOutcome> {
    Ok(AdapterOutcome::Complete(serde_json::from_value(json!({
        "provider":"codex","thread":"restart-fixture","turn":"fake-turn",
        "messages":[{"message_id":"final","index":0,"phase":"final","text":"done","stream_final":true}]
    }))?))
}

fn prepare(
    db: &mut Connection,
    state: &Path,
    stop_at: Cut,
    adapter: &mut Option<(tokio::process::Child, pidfile::Group, i32)>,
) -> Result<()> {
    request(db, Command::Start)?;
    request(
        db,
        serde_json::from_value(json!({
            "op":"configure",
            "profile":{"protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual","advisor":false,"plugins":[]}
        }))?,
    )?;
    if stop_at == Cut::Configured {
        return Ok(());
    }
    assert_eq!(
        input_queue::submit(db, RUN, input(PRIMARY, None))?.outcome,
        Input::Queued
    );
    if stop_at == Cut::InputQueued {
        return Ok(());
    }
    claim(db, PRIMARY)?;
    if stop_at == Cut::TurnReserved {
        return Ok(());
    }

    let custody = pidfile::recover(state)?;
    let mut fake = tokio::process::Command::new("/bin/sleep");
    fake.arg("30").process_group(0).stdin(Stdio::null());
    let group = pidfile::Group::spawn(&custody, &mut fake)?;
    let pgid = group.0.id().context("fake adapter identity")?;
    *adapter = Some(group);
    if stop_at == Cut::AdapterSpawned {
        return Ok(());
    }
    turn_settlement::adapter_started(db, RUN, PRIMARY, pgid)?;
    if stop_at == Cut::AdapterStarted {
        return Ok(());
    }

    let started = json!({
        "kind":"tool.started","tool_id":"tool","tool_kind":"command","target":"fixture tool","actions":[]
    });
    turn_settlement::update(db, RUN, PRIMARY, Some(crate::turn_facts::PulseUpdate::decode(&started)?))?;
    if stop_at == Cut::ToolOpened {
        return Ok(());
    }

    // Mark the synthetic restart-fixture turn steerable so the simulation exercises
    // persisted queue-steer recovery across SteerPending/SteerClaimed/SteerAcknowledged.
    db.execute(
        "UPDATE events SET payload = json_set(payload, '$.steerable', json('true'))
         WHERE run=? AND seq=(SELECT seq FROM jobs WHERE run=? AND id=?)",
        [RUN, RUN, PRIMARY],
    )?;
    let steer = input_queue::submit(db, RUN, input(STEER, Some(EntityId(PRIMARY.into()))))?;
    assert_eq!(steer.outcome, Input::Queued);
    if stop_at == Cut::SteerPending {
        return Ok(());
    }
    {
        let tx = db.transaction()?;
        let claim =
            input_queue::claim_steer(&tx, RUN, PRIMARY)?.context("missing steering claim")?;
        assert_eq!(claim.operation, "input:steering");
        tx.commit()?;
    }
    if stop_at == Cut::SteerClaimed {
        return Ok(());
    }
    {
        let tx = db.transaction()?;
        assert!(input_queue::acknowledge_steer(
            &tx,
            RUN,
            PRIMARY,
            "input:steering",
            true
        )?);
        tx.commit()?;
    }
    if stop_at == Cut::SteerAcknowledged {
        return Ok(());
    }

    if matches!(
        stop_at,
        Cut::CancelRequested | Cut::AdapterRetired | Cut::Cancelled
    ) {
        turn_settlement::cancel(db, RUN, PRIMARY)?;
        if stop_at == Cut::CancelRequested {
            return Ok(());
        }
        let (_, mut group, _) = adapter
            .take()
            .context("stop deadline lacks adapter custody")?;
        group.release()?;
        if stop_at == Cut::AdapterRetired {
            return Ok(());
        }
    } else {
        let mut finished = started;
        finished["kind"] = json!("tool.finished");
        finished["outcome"] = json!("completed");
        turn_settlement::update(db, RUN, PRIMARY, Some(crate::turn_facts::PulseUpdate::decode(&finished)?))?;
        if stop_at == Cut::ToolFinished {
            return Ok(());
        }
    }
    turn_settlement::finish(db, RUN, PRIMARY, receipt()?)?;
    Ok(())
}

fn phase(db: &Connection, job: &str) -> Result<Option<JobPhase>> {
    let raw: Option<String> = db
        .query_row(
            "SELECT phase FROM jobs WHERE run=? AND id=?",
            [RUN, job],
            |row| row.get(0),
        )
        .optional()?;
    raw.as_deref().map(JobPhase::from_storage).transpose()
}

fn head(db: &Connection) -> Result<u64> {
    Ok(
        db.query_row("SELECT max(seq) FROM events WHERE run=?", [RUN], |row| {
            row.get(0)
        })?,
    )
}

fn event_sequences(db: &Connection, kind: &str) -> Result<Vec<u64>> {
    Ok(db
        .prepare(
            "SELECT e.seq FROM events e JOIN fact_metadata f USING(run,seq)
             WHERE e.run=? AND f.turn=? AND e.kind=? ORDER BY e.seq",
        )?
        .query_map([RUN, PRIMARY, kind], |row| row.get(0))?
        .collect::<rusqlite::Result<_>>()?)
}

fn check_steer_recovery(db: &Connection, cut: Cut) -> Result<()> {
    let expected = match cut {
        Cut::SteerPending => Input::Queued,
        Cut::SteerClaimed => Input::Quarantined {
            fault: UpstreamRefusal::DeliveryUnknown,
        },
        Cut::SteerAcknowledged
        | Cut::CancelRequested
        | Cut::AdapterRetired
        | Cut::ToolFinished
        | Cut::Completed
        | Cut::Cancelled => Input::Steered {
            turn: EntityId(PRIMARY.into()),
        },
        _ => return Ok(()),
    };
    assert_eq!(
        input_queue::get(db, RUN, STEER)?.outcome,
        expected,
        "{cut:?}"
    );
    Ok(())
}

fn restart(state: &Path, cut: Cut) -> Result<()> {
    let mut db = open(state)?;
    ensure!(phase(&db, PRIMARY)? == cut.phase(), "{cut:?} old job phase");
    let before = crate::history::snapshot(&db, RUN, None, None)?;
    assert_eq!(
        before.open_tools.len(),
        usize::from(cut.open_tool()),
        "{cut:?}"
    );
    let custody = pidfile::recover(state)?;
    assert_eq!(fs::read_dir(custody)?.count(), 0, "{cut:?} adapter custody");
    turn_settlement::recover(&mut db)?;
    let after = crate::history::snapshot(&db, RUN, None, None)?;
    assert_eq!(
        after.active_turns.len(),
        usize::from(cut.resumes()),
        "{cut:?}: restart left a running turn, or settled one it must resume"
    );
    assert!(
        after.open_tools.is_empty(),
        "{cut:?}: restart left an open tool"
    );
    if cut.resumes() {
        ensure!(
            phase(&db, PRIMARY)? == Some(JobPhase::AwaitingApproval),
            "{cut:?} parked for resume"
        );
        assert!(event_sequences(&db, "turn.finished")?.is_empty(), "{cut:?} settled a resumable turn");
        assert_eq!(
            turn_settlement::sweep_settled_parked_turns(&db)?.len(),
            1,
            "{cut:?} the startup sweep wakes the parked turn"
        );
    } else if cut.phase().is_some() {
        let expected = if cut == Cut::Completed {
            JobPhase::Complete
        } else {
            JobPhase::Cancelled
        };
        ensure!(
            phase(&db, PRIMARY)? == Some(expected),
            "{cut:?} terminal job phase"
        );
        let terminal = event_sequences(&db, "turn.finished")?;
        assert_eq!(terminal.len(), 1, "{cut:?} terminal cardinality");
        assert_eq!(
            input_queue::get(&db, RUN, PRIMARY)?.outcome,
            Input::Admitted {
                turn: EntityId(PRIMARY.into())
            },
            "{cut:?} primary input identity"
        );
        if !matches!(cut, Cut::Completed | Cut::Cancelled) {
            let reason: String = db.query_row(
                "SELECT json_extract(payload,'$.outcome.reason') FROM events WHERE run=? AND seq=?",
                rusqlite::params![RUN, terminal[0]],
                |row| row.get(0),
            )?;
            assert_eq!(reason, "daemon_restart", "{cut:?}");
        }
        if cut.committed_tool() {
            let finish = event_sequences(&db, "tool.finished")?;
            assert_eq!(event_sequences(&db, "tool.started")?.len(), 1, "{cut:?}");
            assert_eq!(finish.len(), 1, "{cut:?}");
            assert!(
                finish[0] < terminal[0],
                "{cut:?}: tool closed after its turn"
            );
        }
    }
    check_steer_recovery(&db, cut)?;
    let recovered_head = head(&db)?;
    turn_settlement::recover(&mut db)?;
    assert_eq!(
        head(&db)?,
        recovered_head,
        "{cut:?}: duplicate recovery event"
    );
    // Pending input is durably runnable. Prove the next production claim can
    // consume it without sending ambiguous steering twice.
    if let Some(id) = match cut {
        Cut::InputQueued => Some(PRIMARY),
        Cut::SteerPending => Some(STEER),
        _ => None,
    } {
        claim(&mut db, id)?;
        turn_settlement::finish(&mut db, RUN, id, receipt()?)?;
        assert_eq!(
            input_queue::get(&db, RUN, id)?.outcome,
            Input::Admitted {
                turn: EntityId(id.into())
            },
            "{cut:?}: queued input was stranded"
        );
    }
    assert!(
        input_queue::claim(&mut db)?.is_none(),
        "{cut:?}: unexpected input replay"
    );
    let queued: usize = db.query_row(
        "SELECT count(*) FROM input_queue WHERE run=? AND status IN ('received','queued')",
        [RUN],
        |row| row.get(0),
    )?;
    assert_eq!(queued, 0, "{cut:?}: unresolved input");
    Ok(())
}

struct PrefixChild {
    child: Child,
    state: PathBuf,
}

impl Drop for PrefixChild {
    fn drop(&mut self) {
        if matches!(self.child.try_wait(), Ok(None)) {
            let _ = self.child.kill();
            let _ = self.child.wait();
        }
        let _ = pidfile::recover(&self.state);
    }
}

fn worker(mode: &str, state: &Path, index: usize) -> Result<Process> {
    let mut process = Process::new(std::env::current_exe()?);
    process
        .args(["--exact", TEST, "--nocapture"])
        .env_clear()
        .env(FIXTURE_MODE, mode)
        .env("SYNTH_CODE_RESTART_STATE", state)
        .env("SYNTH_CODE_RESTART_INDEX", index.to_string())
        .env("SYNTH_CODE_PROVIDER_PYTHON", "/bin/false");
    Ok(process)
}

fn kill_at(root: &Path, index: usize, cut: Cut) -> Result<()> {
    let state = root.join(format!("{index:02}-{cut:?}"));
    fs::create_dir(&state)?;
    let mut old = PrefixChild {
        child: worker("prefix", &state, index)?
            .stdout(Stdio::piped())
            .spawn()?,
        state: state.clone(),
    };
    let mut stdout = old.child.stdout.take().context("fixture stdout custody")?;
    let (closed, eof) = mpsc::channel();
    let reader = thread::spawn(move || {
        let _ = closed.send(std::io::copy(&mut stdout, &mut std::io::sink()));
    });
    let deadline = Instant::now() + WAIT;
    while !state.join("cut-ready").exists() {
        ensure!(
            old.child.try_wait()?.is_none(),
            "{cut:?}: prefix worker failed"
        );
        ensure!(Instant::now() < deadline, "{cut:?}: prefix worker timeout");
        thread::sleep(Duration::from_millis(5));
    }
    old.child.kill()?;
    let killed = old.child.wait()?;
    use std::os::unix::process::ExitStatusExt;
    assert_eq!(killed.signal(), Some(libc::SIGKILL), "{cut:?}");
    if cut.has_adapter() {
        // The known fixture child inherits this pipe. EOF before recovery
        // would make the adapter custody assertion vacuous.
        assert!(
            matches!(
                eof.recv_timeout(Duration::from_millis(20)),
                Err(mpsc::RecvTimeoutError::Timeout)
            ),
            "{cut:?}: fake adapter did not survive the crash"
        );
    }
    let mut fresh = PrefixChild {
        child: worker("restart", &state, index)?.spawn()?,
        state: state.clone(),
    };
    let deadline = Instant::now() + WAIT;
    loop {
        if let Some(status) = fresh.child.try_wait()? {
            ensure!(status.success(), "{cut:?}: restart worker failed");
            break;
        }
        ensure!(Instant::now() < deadline, "{cut:?}: restart worker timeout");
        thread::sleep(Duration::from_millis(5));
    }
    ensure!(
        state.join("recovery-verified").is_file(),
        "{cut:?}: restart did not run"
    );
    eof.recv_timeout(WAIT)
        .context("restart left the fake adapter alive")??;
    reader
        .join()
        .map_err(|_| anyhow::anyhow!("{cut:?}: fixture pipe reader failed"))?;
    println!("P9 cutpoint {cut:?}: settled");
    Ok(())
}

#[tokio::test]
async fn sigkill_restarts_each_reachable_durable_prefix() -> Result<()> {
    if let Ok(mode) = std::env::var(FIXTURE_MODE) {
        let state =
            PathBuf::from(std::env::var_os("SYNTH_CODE_RESTART_STATE").context("fixture state")?);
        let index: usize = std::env::var("SYNTH_CODE_RESTART_INDEX")?.parse()?;
        let cut = *CUTS.get(index).context("fixture cutpoint index")?;
        if mode == "restart" {
            restart(&state, cut)?;
            fs::File::create(state.join("recovery-verified"))?;
            return Ok(());
        }
        ensure!(mode == "prefix", "unexpected fixture mode");
        let mut db = open(&state)?;
        let mut adapter = None;
        prepare(&mut db, &state, cut, &mut adapter)?;
        ensure!(
            phase(&db, PRIMARY)? == cut.phase(),
            "{cut:?} prefix job phase"
        );
        assert_eq!(adapter.is_some(), cut.has_adapter(), "{cut:?}");
        fs::File::create(state.join("cut-ready"))?;
        // Keep the connection and adapter custody guard alive until SIGKILL.
        thread::park();
        anyhow::bail!("prefix worker resumed without SIGKILL");
    }
    let nonce = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos();
    let root = std::env::temp_dir().join(format!("restart-prefixes-{}-{nonce}", std::process::id()));
    fs::create_dir(&root)?;
    let result = (|| {
        let mut verified = 0;
        for (index, cut) in CUTS.into_iter().enumerate() {
            kill_at(&root, index, cut)?;
            verified += 1;
        }
        assert_eq!(verified, 14, "distinct restart prefixes");
        println!("P9 restart matrix: {verified} durable prefixes");
        Ok::<_, anyhow::Error>(())
    })();
    let cleanup = fs::remove_dir_all(&root);
    result?;
    cleanup?;
    Ok(())
}
