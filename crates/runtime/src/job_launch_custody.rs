//! Owner launcher custody for detached local jobs. Source data cannot settle this ledger.

use std::{fmt, path::Path};

use anyhow::{Result, ensure};
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Deserializer, Serialize};
use serde_json::json;
use sha2::{Digest, Sha256};

use crate::domain_refusal::DomainRefusalCode as Code;
use crate::fault::{CheckValue, FaultIds, Refusal, RefusalCode, Stage};
use crate::journal_reply::CommandReply;
use crate::protocol::Request;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};

pub(crate) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS launcher_job_custody_v1(
    run TEXT NOT NULL REFERENCES runs(run), job TEXT NOT NULL,
    workspace TEXT NOT NULL, operation TEXT NOT NULL,
    request_sha256 TEXT NOT NULL, custody_sha256 TEXT NOT NULL UNIQUE,
    bound_seq INTEGER NOT NULL, terminal TEXT, terminal_seq INTEGER, node TEXT, core_turn TEXT,
    PRIMARY KEY(run,job),
    CHECK((terminal IS NULL)=(terminal_seq IS NULL)));";

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Bind {
    workspace: String,
    operation: String,
    job: String,
    request_sha256: String,
    custody_sha256: String,
    /// The workflow node this job runs; absent for a plain job.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    node: Option<WorkflowNode>,
}

/// The DAG node and attempt a workflow job runs, so clients can name the job.
#[derive(Clone, Debug, Deserialize, PartialEq, Eq, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct WorkflowNode {
    node_id: String,
    attempt: u32,
}

impl WorkflowNode {
    fn valid(&self) -> bool {
        operation(&self.node_id) && (1..=1024).contains(&self.attempt)
    }
}

/// Additive and idempotent: an older journal gains each column once, with no node or
/// launching Core turn seen.
pub(crate) fn migrate_node(tx: &Transaction<'_>) -> Result<()> {
    for (column, alter) in [
        ("node", "ALTER TABLE launcher_job_custody_v1 ADD COLUMN node TEXT"),
        ("core_turn", "ALTER TABLE launcher_job_custody_v1 ADD COLUMN core_turn TEXT"),
    ] {
        let present: bool = tx.query_row(
            "SELECT EXISTS(SELECT 1 FROM pragma_table_info('launcher_job_custody_v1') WHERE name=?1)",
            [column], |row| row.get(0),
        )?;
        if !present {
            tx.execute_batch(alter)?;
        }
    }
    Ok(())
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Settle {
    job: String,
    request_sha256: String,
    #[serde(skip_serializing)]
    custody: Custody,
    terminal: Terminal,
}

impl Settle {
    pub(crate) fn is_failure(&self) -> bool {
        self.terminal.state == State::Failed
    }
}

struct Custody([u8; 32]);

impl fmt::Debug for Custody {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str("[redacted]")
    }
}

impl<'de> Deserialize<'de> for Custody {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> std::result::Result<Self, D::Error> {
        let value = String::deserialize(deserializer)?;
        let mut bytes = [0u8; 32];
        if !digest(&value) {
            return Err(serde::de::Error::custom("invalid job custody witness"));
        }
        for (chunk, output) in value.as_bytes().chunks_exact(2).zip(bytes.iter_mut()) {
            *output = (nibble(chunk[0]) << 4) | nibble(chunk[1]);
        }
        Ok(Self(bytes))
    }
}

fn nibble(value: u8) -> u8 {
    if value.is_ascii_digit() { value - b'0' } else { value - b'a' + 10 }
}

fn digest(value: &str) -> bool {
    value.len() == 64 && value.bytes().all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
}

#[derive(Clone, Copy, Debug, Deserialize, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum State {
    Bound,
    Succeeded,
    Failed,
    Stopped,
    TimedOut,
    LaunchFailed,
}

#[derive(Clone, Copy, Debug, Deserialize, PartialEq, Eq, Serialize)]
#[serde(deny_unknown_fields)]
struct Terminal {
    state: State,
    exit_code: Option<i32>,
    settled_at_ns: u64,
}

impl Terminal {
    fn valid(self) -> bool {
        if self.settled_at_ns == 0 || i64::try_from(self.settled_at_ns).is_err()
            || self.exit_code.is_some_and(|code| !(-255..=255).contains(&code))
        {
            return false;
        }
        match self.state {
            State::Bound => false,
            State::Failed => self.exit_code.is_some_and(|code| code != 0),
            State::Succeeded => self.exit_code == Some(0),
            State::LaunchFailed => self.exit_code.is_none(),
            State::Stopped | State::TimedOut => true,
        }
    }
}

impl State {
    /// A failed run, a launch that never started and a timeout each leave Core's task stalled,
    /// so they reach the Core that launched the job; success does not, and neither does a stop
    /// (someone's deliberate act).
    const fn wakes_core(self) -> bool {
        matches!(self, Self::Failed | Self::LaunchFailed | Self::TimedOut)
    }
}

/// One failed job Core is told about: identity, workflow node, terminal state and exit code,
/// and the seq of its `job.failed` / `job.launch.settled` fact (the failure record).
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub(crate) struct FailedJob {
    pub(crate) job: String,
    pub(crate) operation: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) node: Option<WorkflowNode>,
    pub(crate) state: State,
    pub(crate) exit_code: Option<i32>,
    pub(crate) seq: i64,
}

/// The Core turn open when a job is bound: the job was launched from that turn's work
/// (a DAG or research job Core wrote and the owner's launcher started). `None` means the
/// owner launched it while Core was idle, so its failure stays with the Manager review.
fn open_core_turn(tx: &Transaction, run: &str) -> Result<Option<String>> {
    Ok(tx.query_row(
        &format!(
            "SELECT j.id FROM jobs j JOIN turns t USING(run,id)
             WHERE j.run=?1 AND t.role='core' AND j.phase IN ({}) ORDER BY j.seq DESC LIMIT 1",
            crate::turn_lifecycle::ACTIVE_JOB_PHASES_SQL
        ),
        [run], |row| row.get(0),
    ).optional()?)
}

/// Core's turn that was open when the job was launched whose end is the fact at `settled`.
pub(crate) fn launched_by(db: &Connection, run: &str, settled: i64) -> Result<Option<String>> {
    Ok(db
        .query_row(
            "SELECT core_turn FROM launcher_job_custody_v1 WHERE run=?1 AND terminal_seq=?2",
            params![run, settled],
            |row| row.get(0),
        )
        .optional()?
        .flatten())
}

#[derive(Debug, Serialize)]
struct Receipt<'a> {
    job: &'a str,
    seq: i64,
    state: State,
    replayed: bool,
}

struct Bound {
    workspace: String,
    operation: String,
    request_sha256: String,
    custody_sha256: String,
    bound_seq: i64,
    terminal: Option<(Terminal, i64)>,
    node: Option<WorkflowNode>,
    core_turn: Option<String>,
}

pub(crate) fn bind(db: &mut Connection, request: &Request, input: &Bind) -> Result<CommandReply> {
    let run = owner_run(request)?;
    let tx = db.transaction()?;
    require_workspace(&tx, run, &input.workspace)?;
    ensure!(
        operation(&input.operation) && digest(&input.job) && digest(&input.request_sha256)
            && digest(&input.custody_sha256)
            && job_identity(run, &input.workspace, &input.operation)? == input.job,
        Code::InvalidTarget.required(Some(run), "job_launch_identity_matches")
    );
    ensure!(
        input.node.as_ref().is_none_or(WorkflowNode::valid),
        Code::InvalidTarget.required(Some(run), "job_launch_workflow_node_valid")
    );
    if let Some(previous) = load(&tx, run, &input.job)? {
        ensure!(
            previous.workspace == input.workspace && previous.operation == input.operation
                && previous.request_sha256 == input.request_sha256
                && previous.custody_sha256 == input.custody_sha256
                && previous.node == input.node,
            Code::IdentityConflict.required(Some(run), "job_launch_binding_immutable")
        );
        return reply(&input.job, previous.bound_seq, State::Bound, true);
    }
    require_active(&tx, run)?;
    let reused: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM launcher_job_custody_v1 WHERE custody_sha256=?1)",
        [&input.custody_sha256], |row| row.get(0),
    )?;
    ensure!(!reused, Code::IdentityConflict.required(Some(run), "job_launch_binding_immutable"));
    let cause = tx.query_row(
        "SELECT coalesce(max(seq),0) FROM events WHERE run=?1", [run], |row| row.get(0),
    )?;
    let seq = crate::journal::append_explicit(
        &tx, run, "job.launch.bound", cause,
        lifecycle_payload(json!({"job": input.job, "operation": input.operation}), input.node.as_ref())?,
        FactMetadata {
            actor: ActorRef::Owner, cause: CauseRef::System("owner_job_launcher"),
            subject: SubjectId::Job(&input.job), turn: None, kind_version: 1,
        },
    )?;
    tx.execute(
        "INSERT INTO launcher_job_custody_v1
         (run,job,workspace,operation,request_sha256,custody_sha256,bound_seq,node,core_turn)
         VALUES(?1,?2,?3,?4,?5,?6,?7,?8,?9)",
        params![run, input.job, input.workspace, input.operation, input.request_sha256,
                input.custody_sha256, seq, input.node.as_ref().map(serde_json::to_string).transpose()?,
                open_core_turn(&tx, run)?],
    )?;
    tx.commit()?;
    reply(&input.job, seq, State::Bound, false)
}

pub(crate) fn settle(db: &mut Connection, request: &Request, input: &Settle) -> Result<CommandReply> {
    let run = owner_run(request)?;
    let tx = db.transaction()?;
    ensure!(digest(&input.job) && digest(&input.request_sha256),
        Code::InvalidTarget.required(Some(run), "job_launch_custody_matches"));
    let commitment = format!("{:x}", Sha256::digest(input.custody.0));
    let bound = load(&tx, run, &input.job)?.filter(|launch| {
        launch.request_sha256 == input.request_sha256 && launch.custody_sha256 == commitment
    }).ok_or_else(|| Code::InvalidTarget.required(Some(run), "job_launch_custody_matches"))?;
    require_workspace(&tx, run, &bound.workspace)?;
    ensure!(input.terminal.valid(), Code::InvalidTarget.required(Some(run), "job_launch_terminal_valid"));
    if let Some((terminal, seq)) = bound.terminal {
        ensure!(terminal == input.terminal, Code::IdentityConflict.required(Some(run), "job_launch_terminal_immutable"));
        return reply(&input.job, seq, terminal.state, true);
    }
    require_active(&tx, run)?;
    let kind = if input.is_failure() { "job.failed" } else { "job.launch.settled" };
    let seq = crate::journal::append_explicit(
        &tx, run, kind, bound.bound_seq,
        lifecycle_payload(json!({
            "job": input.job, "operation": bound.operation, "state": input.terminal.state,
            "exit_code": input.terminal.exit_code, "settled_at_ms": input.terminal.settled_at_ns / 1_000_000,
            "launch_seq": bound.bound_seq,
        }), bound.node.as_ref())?,
        FactMetadata {
            actor: ActorRef::Engine, cause: CauseRef::System("owner_job_launcher"),
            subject: SubjectId::Job(&input.job), turn: None, kind_version: 1,
        },
    )?;
    ensure!(tx.execute(
        "UPDATE launcher_job_custody_v1 SET terminal=?3,terminal_seq=?4
         WHERE run=?1 AND job=?2 AND terminal_seq IS NULL",
        params![run, input.job, serde_json::to_string(&input.terminal)?, seq],
    )? == 1, "job_launch_settlement_state_changed");
    if input.terminal.state.wakes_core() && bound.core_turn.is_some()
        && !crate::wakes::core_job_failure::manager_armed(&tx, run)?
    {
        // Same transaction as the settlement: the failure and Core's wake commit together.
        let failure = FailedJob {
            job: input.job.clone(), operation: bound.operation.clone(), node: bound.node.clone(),
            state: input.terminal.state, exit_code: input.terminal.exit_code, seq,
        };
        crate::wakes::core_job_failure::deliver(&tx, run, kind, &failure)?;
    }
    tx.commit()?;
    reply(&input.job, seq, input.terminal.state, false)
}

/// Workflow jobs carry their node on every lifecycle fact; plain jobs carry no `node` key.
fn lifecycle_payload(mut payload: serde_json::Value, node: Option<&WorkflowNode>) -> Result<serde_json::Value> {
    if let Some(node) = node {
        payload["node"] = serde_json::to_value(node)?;
    }
    Ok(payload)
}

fn owner_run(request: &Request) -> Result<&str> {
    ensure!(request.version == 2 && request.viewer.is_none(),
        Refusal {
            code: RefusalCode::ViewerAccessDenied, stage: Stage::Request,
            retryable: false, retry_after_ms: None, failed_check: "job_launch_owner_v2",
            expected: CheckValue::Flag(true), actual: CheckValue::Flag(false),
            ids: FaultIds::default(),
        }
    );
    Ok(&request.run)
}

fn require_workspace(tx: &Transaction, run: &str, workspace: &str) -> Result<()> {
    let bound: Option<String> = tx.query_row("SELECT target FROM binding WHERE id=1", [], |row| row.get(0)).optional()?;
    ensure!(
        Path::new(workspace).is_absolute() && bound.as_deref() == Some(workspace),
        Code::InvalidTarget.required(Some(run), "job_launch_workspace_matches")
    );
    Ok(())
}

fn require_active(tx: &Transaction, run: &str) -> Result<()> {
    let active: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM run_state WHERE run=?1 AND phase=?2)
             AND NOT EXISTS(SELECT 1 FROM endings WHERE run=?1)",
        params![run, engine_core::lifecycle::Run::Active.phase()], |row| row.get(0),
    )?;
    ensure!(active, Code::RunEnded.required(Some(run), "job_launch_run_active"));
    Ok(())
}

fn operation(value: &str) -> bool {
    value.len() <= 64 && value.as_bytes().first().is_some_and(u8::is_ascii_alphanumeric)
        && value.bytes().all(|byte| byte.is_ascii_alphanumeric() || b"._-".contains(&byte))
}

pub(crate) fn job_identity(run: &str, workspace: &str, operation: &str) -> Result<String> {
    use fmt::Write;
    let json = serde_json::to_string(&(run, workspace, operation))?;
    let mut ascii = String::with_capacity(json.len());
    for unit in json.encode_utf16() {
        if unit < 0x7f {
            ascii.push(char::from(unit as u8));
        } else {
            write!(&mut ascii, "\\u{unit:04x}")?;
        }
    }
    Ok(format!("{:x}", Sha256::digest(ascii)))
}

fn load(tx: &Transaction, run: &str, job: &str) -> Result<Option<Bound>> {
    let row = tx.query_row(
        "SELECT workspace,operation,request_sha256,custody_sha256,bound_seq,terminal,terminal_seq,node,core_turn
         FROM launcher_job_custody_v1 WHERE run=?1 AND job=?2",
        params![run, job], |row| Ok((
            row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?, row.get(4)?,
            row.get::<_, Option<String>>(5)?, row.get::<_, Option<i64>>(6)?,
            row.get::<_, Option<String>>(7)?, row.get::<_, Option<String>>(8)?,
        )),
    ).optional()?;
    let Some((workspace, operation, request_sha256, custody_sha256, bound_seq, terminal, seq, node, core_turn)) = row else {
        return Ok(None);
    };
    let terminal = match (terminal, seq) {
        (Some(raw), Some(seq)) => Some((serde_json::from_str(&raw)?, seq)),
        (None, None) => None,
        _ => anyhow::bail!("job_launch_terminal_state_invalid"),
    };
    let node = node.map(|raw| serde_json::from_str(&raw)).transpose()?;
    Ok(Some(Bound { workspace, operation, request_sha256, custody_sha256, bound_seq, terminal, node, core_turn }))
}

fn reply(job: &str, seq: i64, state: State, replayed: bool) -> Result<CommandReply> {
    CommandReply::encoded(&Receipt { job, seq, state, replayed })
}


#[cfg(test)]
mod tests {
    use super::*;
    use anyhow::Context;
    use serde_json::Value;
    use std::path::PathBuf;

    const RUN: &str = "code-launch-owner";
    const OTHER_RUN: &str = "code-other-owner";
    const WORKSPACE: &str = "/owner/workspace";
    const OP: &str = "export";
    const WITNESS_BYTE: u8 = 0x7a;
    const SETTLED_NS: u64 = 1_700_000_000_000_000_001;

    struct Fixture {
        directory: PathBuf,
        db: Connection,
    }

    impl Fixture {
        fn new() -> Result<Self> {
            let directory = std::env::temp_dir().join(format!(
                "native-job-custody-{}-{}", std::process::id(),
                std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos(),
            ));
            std::fs::create_dir_all(&directory)?;
            let mut db = crate::journal::open(&directory)?;
            let tx = db.transaction()?;
            for run in [RUN, OTHER_RUN] {
                tx.execute("INSERT INTO runs VALUES(?1)", [run])?;
                tx.execute("INSERT INTO run_state VALUES(?1,'active')", [run])?;
                crate::journal::append_test_fact(&tx, run, "run.started", 0, json!({}))?;
            }
            tx.execute("INSERT OR REPLACE INTO binding(id,target) VALUES(1,?1)", [WORKSPACE])?;
            tx.commit()?;
            Ok(Self { directory, db })
        }

        fn apply(&mut self, run: &str, viewer: Option<&str>, command: Value) -> Result<Value> {
            let request: Request = serde_json::from_value(json!({
                "version":2, "run":run, "viewer":viewer, "command":command,
            }))?;
            crate::journal::apply_writer(&mut self.db, request, &crate::surface::Feed::default())?.into_wire()
        }

        fn count(&self, kind: &str) -> Result<i64> {
            Ok(self.db.query_row("SELECT count(*) FROM events WHERE kind=?1", [kind], |row| row.get(0))?)
        }
    }

    impl Drop for Fixture {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.directory);
        }
    }

    fn bind_message(job: &str, operation: &str, witness_byte: u8) -> Value {
        json!({
            "op":"job.launch.bind", "job":job, "operation":operation, "workspace":WORKSPACE,
            "request_sha256":"b".repeat(64),
            "custody_sha256":format!("{:x}", Sha256::digest([witness_byte; 32])),
        })
    }

    fn settle_message(job: &str, state: &str, exit_code: Option<i32>) -> Value {
        json!({
            "op":"job.launch.settle", "job":job, "request_sha256":"b".repeat(64),
            "custody":"7a".repeat(32),
            "terminal":{"state":state, "exit_code":exit_code, "settled_at_ns":SETTLED_NS},
        })
    }

    #[test]
    fn job_launch_custody_refuses_unbound_viewer_cross_run_job_and_bad_witness() -> Result<()> {
        let mut fixture = Fixture::new()?;
        let job = job_identity(RUN, WORKSPACE, OP)?;
        let launch = bind_message(&job, OP, WITNESS_BYTE);
        let terminal = settle_message(&job, "failed", Some(7));
        assert!(fixture.apply(RUN, Some("viewer"), launch.clone()).is_err());
        assert!(fixture.apply(OTHER_RUN, None, launch.clone()).is_err());
        assert!(fixture.apply(RUN, None, terminal.clone()).is_err());
        let mut wrong_workspace = launch.clone();
        wrong_workspace["workspace"] = json!("/other/workspace");
        assert!(fixture.apply(RUN, None, wrong_workspace).is_err());
        fixture.apply(RUN, None, launch)?;
        assert!(fixture.apply(RUN, Some("viewer"), terminal.clone()).is_err());
        assert!(fixture.apply(OTHER_RUN, None, terminal.clone()).is_err());
        let other = job_identity(RUN, WORKSPACE, "other")?;
        let wrong_job = settle_message(&other, "failed", Some(7));
        assert!(fixture.apply(RUN, None, wrong_job).is_err());
        let mut wrong_witness = terminal.clone();
        wrong_witness["custody"] = json!("6b".repeat(32));
        let error = fixture.apply(RUN, None, wrong_witness).err().context("wrong witness must refuse")?;
        assert!(!format!("{error:?}").contains(&"6b".repeat(32)));
        let mut wrong_request = terminal.clone();
        wrong_request["request_sha256"] = json!("e".repeat(64));
        assert!(fixture.apply(RUN, None, wrong_request).is_err());
        let invalid = settle_message(&job, "failed", Some(0));
        assert!(fixture.apply(RUN, None, invalid).is_err());
        let mut invalid_time = terminal;
        invalid_time["terminal"]["settled_at_ns"] = json!(u64::MAX);
        assert!(fixture.apply(RUN, None, invalid_time).is_err());
        assert_eq!(fixture.count("job.failed")?, 0);
        Ok(())
    }

    #[test]
    fn job_launch_custody_witness_is_omitted_and_failure_wakes_manager_once() -> Result<()> {
        let mut fixture = Fixture::new()?;
        let job = job_identity(RUN, WORKSPACE, OP)?;
        let launch = bind_message(&job, OP, WITNESS_BYTE);
        let terminal = settle_message(&job, "failed", Some(7));
        let parsed: Request = serde_json::from_value(json!({
            "version":2, "run":RUN, "command":terminal,
        }))?;
        assert!(matches!(
            crate::run_supervisor::CommitWake::for_request(&parsed),
            Some(crate::run_supervisor::CommitWake::Admission),
        ));
        let witness = "7a".repeat(32);
        assert!(!format!("{parsed:?}").contains(&witness));
        assert!(serde_json::to_value(parsed)?["command"].get("custody").is_none());
        let tx = fixture.db.transaction()?;
        let condition = crate::wakes::Condition::Signal { source: crate::wakes::SignalSource::JobFailed };
        crate::wakes::register(&tx, RUN, "manager", "signal:job.failed", &condition)?;
        tx.commit()?;

        let bound = fixture.apply(RUN, None, launch.clone())?;
        let bound_again = fixture.apply(RUN, None, launch)?;
        assert_eq!(bound["state"], "bound");
        assert_eq!(bound["seq"], bound_again["seq"]);
        assert_eq!(bound_again["replayed"], true);
        let result = fixture.apply(RUN, None, terminal.clone())?;
        assert_eq!(result["state"], "failed");
        assert_eq!(result["replayed"], false);
        fixture.db = crate::journal::open(&fixture.directory)?;
        let tx = fixture.db.transaction()?;
        let pass = crate::wakes::tick(&tx, 100)?;
        assert_eq!(pass.fired.len(), 1);
        assert_eq!(pass.fired[0].role, "manager");
        tx.commit()?;

        fixture.db.execute("UPDATE run_state SET phase='ended' WHERE run=?1", [RUN])?;
        let replay = fixture.apply(RUN, None, terminal)?;
        assert_eq!(replay["seq"], result["seq"]);
        assert_eq!(replay["replayed"], true);
        assert!(fixture.apply(RUN, None, settle_message(&job, "failed", Some(9))).is_err());
        let seq = result["seq"].as_i64().context("durable failure sequence")?;
        let row: (i64, String) = fixture.db.query_row(
            "SELECT cause,payload FROM events WHERE run=?1 AND seq=?2 AND kind='job.failed'",
            params![RUN, seq], |row| Ok((row.get(0)?, row.get(1)?)),
        )?;
        assert_eq!(Some(row.0), bound["seq"].as_i64());
        assert!(!row.1.contains(&witness));
        let payload: Value = serde_json::from_str(&row.1)?;
        assert_eq!(payload["settled_at_ms"], SETTLED_NS / 1_000_000);
        assert_eq!(fixture.count("job.failed")?, 1);
        assert_eq!(fixture.count("wake.fired")?, 1);
        Ok(())
    }

    fn payloads(fixture: &Fixture, kind: &str) -> Result<Vec<Value>> {
        let mut statement = fixture.db.prepare("SELECT payload FROM events WHERE kind=?1 ORDER BY seq")?;
        let rows = statement.query_map([kind], |row| row.get::<_, String>(0))?;
        rows.map(|raw| Ok(serde_json::from_str(&raw?)?)).collect()
    }

    #[test]
    fn job_launch_custody_workflow_node_rides_record_and_events_plain_job_has_none() -> Result<()> {
        let mut fixture = Fixture::new()?;
        let node_op = "temper-dag-node";
        let node_job = job_identity(RUN, WORKSPACE, node_op)?;
        let mut launch = bind_message(&node_job, node_op, WITNESS_BYTE);
        launch["node"] = json!({"node_id": "load_rows", "attempt": 2});
        let mut bad = launch.clone();
        bad["node"]["attempt"] = json!(0);
        assert!(fixture.apply(RUN, None, bad).is_err());
        fixture.apply(RUN, None, launch.clone())?;
        let mut changed = launch.clone();
        changed["node"]["attempt"] = json!(3);
        assert!(fixture.apply(RUN, None, changed).is_err());
        assert_eq!(fixture.apply(RUN, None, launch)?["replayed"], true);
        fixture.apply(RUN, None, settle_message(&node_job, "failed", Some(3)))?;
        let plain = job_identity(RUN, WORKSPACE, OP)?;
        fixture.apply(RUN, None, bind_message(&plain, OP, 0x6b))?;
        let mut terminal = settle_message(&plain, "succeeded", Some(0));
        terminal["custody"] = json!("6b".repeat(32));
        fixture.apply(RUN, None, terminal)?;

        let tx = fixture.db.transaction()?;
        let record = load(&tx, RUN, &node_job)?.context("workflow job record")?;
        let expected = WorkflowNode { node_id: "load_rows".into(), attempt: 2 };
        assert_eq!(record.node.as_ref(), Some(&expected));
        assert!(load(&tx, RUN, &plain)?.context("plain job record")?.node.is_none());
        drop(tx);
        let node = json!({"node_id": "load_rows", "attempt": 2});
        let bound = payloads(&fixture, "job.launch.bound")?;
        assert_eq!(bound[0]["node"], node);
        assert!(bound[1].get("node").is_none());
        assert_eq!(payloads(&fixture, "job.failed")?[0]["node"], node);
        let settled = payloads(&fixture, "job.launch.settled")?;
        assert_eq!(settled.len(), 1);
        assert!(settled[0].get("node").is_none());
        Ok(())
    }

    #[test]
    fn job_launch_custody_success_and_stop_close_without_a_signal() -> Result<()> {
        let mut fixture = Fixture::new()?;
        let completed = job_identity(RUN, WORKSPACE, OP)?;
        fixture.apply(RUN, None, bind_message(&completed, OP, WITNESS_BYTE))?;
        assert_eq!(fixture.apply(RUN, None, settle_message(&completed, "succeeded", Some(0)))?["state"], "succeeded");
        assert!(fixture.apply(RUN, None, settle_message(&completed, "failed", Some(1))).is_err());
        let stopped = job_identity(RUN, WORKSPACE, "stop")?;
        fixture.apply(RUN, None, bind_message(&stopped, "stop", 0x6b))?;
        let mut terminal = settle_message(&stopped, "stopped", None);
        terminal["custody"] = json!("6b".repeat(32));
        assert_eq!(fixture.apply(RUN, None, terminal)?["state"], "stopped");
        assert_eq!(fixture.count("job.launch.settled")?, 2);
        assert_eq!(fixture.count("job.failed")?, 0);
        Ok(())
    }
}
