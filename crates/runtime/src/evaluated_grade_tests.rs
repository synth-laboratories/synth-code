//! Evaluator grades survive failed, killed and unread jobs exactly once, and a reference alone
//! never decides which job produced one.
use super::*;
use anyhow::{Context, ensure};
use engine_core::lifecycle::OperationId;
use rusqlite::Connection;
use serde_json::{Value, json};
use std::path::PathBuf;

use crate::command_custody::{COMMAND_LEASE, WORKER_LEASE};

const RUN: &str = "evaluated-grade";
/// Candidate, producing job, and the reason when there is none.
type Grade = (String, Option<String>, Option<String>);
const GLYPH_RUN: &str = "0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b";

/// A journal plus the private directories the launcher, supervisor and evaluator would write.
struct Host {
    dir: PathBuf,
    db: Connection,
}

impl Drop for Host {
    fn drop(&mut self) {
        drop(std::fs::remove_dir_all(&self.dir));
    }
}

#[derive(Clone, Copy)]
enum Ending {
    Exited(i32),
    Timeout,
    Cancelled,
}

impl Ending {
    fn record(self, ended_ms: i64) -> Value {
        let (ending, status, code) = match self {
            Self::Exited(status) => ("exited", status, Value::Null),
            Self::Timeout => ("timeout", -15, json!("command_timeout")),
            Self::Cancelled => ("cancelled", -15, json!("command_cancelled")),
        };
        json!({"ending":ending,"status":status,"code":code,"duration_ms":9,"ended_ms":ended_ms})
    }
}

impl Host {
    fn new(name: &str) -> Result<Self> {
        let nonce = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos();
        let dir = std::env::temp_dir().join(format!("sc-evaluated-{name}-{}-{nonce}", std::process::id()));
        std::fs::create_dir_all(dir.join(STORE))?;
        let mut db = crate::journal::open(&dir)?;
        let request = serde_json::from_value(json!({
            "version": crate::protocol::WIRE_VERSION, "run": RUN, "command": {"op": "start"}
        }))?;
        let tx = db.transaction()?;
        crate::journal::append_request(&tx, request)?;
        tx.commit()?;
        Ok(Self { dir, db })
    }

    fn reopen(&mut self) -> Result<()> {
        self.db = crate::journal::open(&self.dir)?;
        Ok(())
    }

    /// Launch job `n`, as the launcher records it.
    fn launch(&mut self, n: u8, writes: &[&str], started_ms: i64) -> Result<Launched> {
        let operation = OperationId(format!("{n:02x}").repeat(32));
        let glyph = crate::research_actions::mounted_glyph_path(&self.dir, &operation)?;
        std::fs::create_dir_all(glyph.join("producers"))?;
        let root = glyph.parent().context("job root")?.to_path_buf();
        std::fs::create_dir(root.join("tmp"))?;
        std::fs::write(root.join("job.json"), json!({
            "schema":"synth-code.command-job.v1","operation":operation.0,"writes":writes,"started_ms":started_ms,
        }).to_string())?;
        let tx = self.db.transaction()?;
        crate::glyph_bridge::register_op::follow_launched(
            &tx, RUN, &crate::command_run::stream_id(&operation), &glyph,
            engine_core::limits::SCRIPT_LAUNCH_WINDOW_MS,
        )?;
        tx.commit()?;
        Ok(Launched { operation: operation.0, root })
    }

    /// The evaluator commits a measurement to private state and returns its reference.
    fn evaluate(&self, candidate: &str, value: f64, captured_ms: i64) -> Result<String> {
        self.publish(&evaluation(RUN, candidate, value, captured_ms))
    }

    fn publish(&self, record: &Value) -> Result<String> {
        let bytes = serde_json::to_vec(record)?;
        let reference = format!("{:x}", Sha256::digest(&bytes));
        std::fs::write(self.dir.join(STORE).join(&reference), bytes)?;
        Ok(reference)
    }

    fn pass(&mut self, at_ms: i64) -> Result<()> {
        let tx = self.db.transaction()?;
        crate::glyph_bridge::pass(&tx, at_ms)?;
        tx.commit()?;
        Ok(())
    }

    /// `command_result` for one job, as Core would call it.
    fn read(&mut self, job: &Launched) -> Result<Value> {
        let tx = self.db.transaction()?;
        let cause = tx.query_row("SELECT max(seq) FROM events WHERE run=?", [RUN], |row| row.get(0))?;
        let arguments = json!({"job":job.operation,"offset":null,"stream":null}).to_string();
        let crate::tool_registry::ToolDispatch::Completed { output_json } =
            crate::command_result::read(&tx, RUN, cause, &arguments)? else { anyhow::bail!("result refused") };
        tx.commit()?;
        Ok(serde_json::from_str::<Value>(&output_json)?["output"].clone())
    }

    fn grades(&self) -> Result<Vec<Grade>> {
        let mut statement = self.db.prepare(
            "SELECT json_extract(payload,'$.candidate'),json_extract(payload,'$.job'),
                    json_extract(payload,'$.unattributed') FROM native_domain_events
             WHERE run=?1 AND kind=?2 ORDER BY seq",
        )?;
        let rows = statement.query_map(params![RUN, native::MEASUREMENT_GRADE], |row| {
            Ok((row.get(0)?, row.get(1)?, row.get(2)?))
        })?;
        Ok(rows.collect::<rusqlite::Result<_>>()?)
    }
}

fn evaluation(run: &str, candidate: &str, value: f64, captured_ms: i64) -> Value {
    json!({"run":run,"captured_ms":captured_ms,"measurement":{
        "metric":"score","value":value,"higher_is_better":true,"seeds":["1","2"],"candidate":candidate,"job":""
    }})
}

struct Launched {
    operation: String,
    root: PathBuf,
}

impl Launched {
    fn report(&self, references: &[&str]) -> Result<()> {
        use std::io::Write;
        let mut channel = std::fs::OpenOptions::new().create(true).append(true).open(self.root.join(CHANNEL))?;
        for reference in references {
            writeln!(channel, "{REFERENCE_PREFIX}{reference}")?;
        }
        Ok(())
    }

    /// Take a lease as the launcher or supervisor does; dropping it is that process dying.
    fn hold(&self, lease: &str) -> Result<std::fs::File> {
        let file = std::fs::OpenOptions::new().create(true).append(true).open(self.root.join(lease))?;
        file.lock()?;
        Ok(file)
    }

    /// The supervisor and its command are killed; neither records anything.
    fn abandon(&self) -> Result<()> {
        drop((self.hold(WORKER_LEASE)?, self.hold(COMMAND_LEASE)?));
        Ok(())
    }

    fn end(&self, ending: Ending, ended_ms: i64) -> Result<()> {
        Ok(std::fs::write(self.root.join("exit.json"), ending.record(ended_ms).to_string())?)
    }

    /// The supervisor's terminal row, written after the exit record.
    fn close(&self, status: i32) -> Result<()> {
        let lifecycle = if status == 0 { "completed" } else { "failed" };
        let row = json!({
            "schema":"synth.trace-stream-event.v2","run_id":GLYPH_RUN,"producer_id":"p","epoch":"e","seq":1,
            "kind":"command:progress","subject":GLYPH_RUN,
            "body":{"closed_by":"worker","exit_status":status,"duration_ms":9,"lifecycle":lifecycle}
        });
        Ok(std::fs::write(self.root.join("glyph/producers/p.ndjson"), format!("{row}\n"))?)
    }
}

/// The shape of the archived run: a baseline measured before any job and 64 candidates over jobs
/// that succeed, fail, time out, are cancelled, lose their terminal row, or lose their worker.
#[test]
fn sixty_four_candidates_and_the_baseline_are_recorded_exactly_once() -> Result<()> {
    let mut host = Host::new("replay")?;
    let baseline = host.evaluate("baseline", 0.0, 5)?;
    let mut expected: Vec<Grade> = vec![("baseline".to_owned(), None, Some("no_writer_live".to_owned()))];
    let mut jobs = Vec::new();
    for n in 0..16_u8 {
        let started = i64::from(n) * 1_000 + 10;
        let job = host.launch(n, &["policy"], started)?;
        job.report(&[&baseline])?;
        for revision in 0..4_i64 {
            let candidate = format!("candidate-{n:02}-{revision}");
            let reference = host.evaluate(&candidate, f64::from(n) + revision as f64 / 10.0, started + 100 * (revision + 1))?;
            job.report(&[&reference])?;
            expected.push((candidate, Some(job.operation.clone()), None));
            if revision == 1 {
                host.pass(started + 250)?;
            }
        }
        let ended = started + 900;
        match n % 6 {
            // The last job's worker dies before it can record an exit.
            _ if n == 15 => job.abandon()?,
            0 => { job.end(Ending::Exited(0), ended)?; job.close(0)?; }
            1 => { job.end(Ending::Exited(1), ended)?; job.close(1)?; }
            2 => { job.end(Ending::Timeout, ended)?; job.close(-15)?; }
            3 => { job.end(Ending::Cancelled, ended)?; job.close(-15)?; }
            // The exit record stands but the terminal row was lost.
            4 => job.end(Ending::Exited(1), ended)?,
            _ => { job.end(Ending::Exited(0), ended)?; job.close(0)?; }
        }
        host.pass(ended + 50)?;
        jobs.push(job);
    }
    host.launch(16, &[], 15_500)?;
    ensure!(host.grades()? == expected, "{:?}", host.grades()?);
    for job in &jobs {
        host.read(job)?;
        host.read(job)?;
    }
    host.pass(20_000)?;
    host.reopen()?;
    host.pass(21_000)?;
    for job in &jobs {
        host.read(job)?;
    }
    ensure!(host.grades()? == expected, "a repeat read, pass or restart changed the grades");
    Ok(())
}

#[test]
fn a_failed_batch_reports_its_earlier_grades_and_stays_failed() -> Result<()> {
    let mut host = Host::new("failed-batch")?;
    let job = host.launch(1, &["policy"], 10)?;
    let (first, second) = (host.evaluate("a", 31.125, 20)?, host.evaluate("b", 31.625, 30)?);
    job.report(&[&first, &second, &first])?;
    std::fs::write(job.root.join("stdout.log"), format!("TOKEN=secret\n{REFERENCE_PREFIX}{first}\n"))?;
    job.end(Ending::Exited(1), 40)?;
    let result = host.read(&job)?;
    ensure!(result["state"] == "failed" && result["exit_status"] == 1, "{result}");
    ensure!(!result.to_string().contains("secret"));
    let grades = result["grades"].as_array().context("grades")?;
    ensure!(grades.len() == 2 && grades[1]["candidate"] == "b" && grades[1]["job"] == job.operation, "{result}");
    ensure!(result["experiment_progress"]["distinct_edits"] == 2);
    ensure!(host.read(&job)? == result, "a repeat read reports the same facts");
    // Core cannot turn the same failed job into a grade of its own.
    let tx = host.db.transaction()?;
    ensure!(crate::command_result::check_measurement_job(&tx, RUN, &job.operation)? == Err("job_did_not_succeed"));
    Ok(())
}

/// Stdout is the program's own text, so only a successful job's may name references.
#[test]
fn a_failed_jobs_stdout_names_nothing() -> Result<()> {
    let mut host = Host::new("stdout")?;
    let job = host.launch(1, &["policy"], 10)?;
    let reference = host.evaluate("a", 1.0, 20)?;
    std::fs::write(job.root.join("stdout.log"), format!("{REFERENCE_PREFIX}{reference}\n"))?;
    job.end(Ending::Exited(1), 40)?;
    ensure!(host.read(&job)?["grades"].is_null() && host.grades()?.is_empty());
    job.end(Ending::Exited(0), 40)?;
    ensure!(host.read(&job)?["grades"][0]["job"] == job.operation);
    Ok(())
}

#[test]
fn a_reference_does_not_prove_which_job_produced_it() -> Result<()> {
    let some = |job: &Launched| Some(job.operation.clone());
    let why = |reason: &str| Some(reason.to_owned());
    let mut host = Host::new("forged")?;
    let producer = host.launch(1, &["policy"], 10)?;
    let reader = host.launch(2, &[], 10)?;
    let earlier = host.evaluate("earlier", 1.0, 20)?;
    producer.report(&[&earlier])?;
    producer.end(Ending::Exited(1), 30)?;
    // A later job copies the digest and is read first.
    let forger = host.launch(3, &["policy"], 40)?;
    forger.report(&[&earlier])?;
    forger.end(Ending::Exited(0), 50)?;
    let result = host.read(&forger)?;
    ensure!(result["grades"][0]["job"] == producer.operation, "{result}");
    // A read-only job can name a digest but could not have changed what was measured.
    let unreported = host.evaluate("unreported", 2.0, 45)?;
    reader.report(&[&unreported])?;
    // Two writers overlap: neither can be shown to have produced it.
    let (left, right) = (host.launch(4, &["policy"], 60)?, host.launch(5, &["policy"], 60)?);
    let contested = host.evaluate("contested", 3.0, 70)?;
    left.report(&[&contested])?;
    host.pass(80)?;
    left.end(Ending::Exited(0), 90)?;
    right.end(Ending::Exited(0), 90)?;
    // Nobody was running.
    let idle = host.evaluate("idle", 4.0, 100)?;
    right.report(&[&idle])?;
    host.pass(110)?;
    let expected: Vec<Grade> = vec![
        ("earlier".into(), some(&producer), None),
        ("unreported".into(), None, why("writer_did_not_report")),
        ("contested".into(), None, why("several_writers_live")),
        ("idle".into(), None, why("no_writer_live")),
    ];
    ensure!(host.grades()? == expected, "{:?}", host.grades()?);
    // A writer with no recorded start could have been live at any time before its end.
    std::fs::write(left.root.join("job.json"), json!({
        "schema":"synth-code.command-job.v1","operation":left.operation,"writes":["policy"]
    }).to_string())?;
    let undated = host.evaluate("undated", 5.0, 75)?;
    right.report(&[&undated])?;
    host.pass(210)?;
    ensure!(host.grades()?.last() == Some(&("undated".into(), None, why("writer_window_unknown"))));
    let after = host.evaluate("after", 6.0, 200)?;
    right.report(&[&after])?;
    host.pass(220)?;
    ensure!(host.grades()?.last() == Some(&("after".into(), None, why("no_writer_live"))));
    Ok(())
}

#[test]
fn each_unusable_reference_names_its_cause_and_records_nothing() -> Result<()> {
    let mut host = Host::new("rejected")?;
    let job = host.launch(1, &["policy"], 10)?;
    let tampered = host.evaluate("a", 1.0, 20)?;
    std::fs::write(host.dir.join(STORE).join(&tampered), b"tampered")?;
    let other_run = host.publish(&evaluation("another", "a", 1.0, 20))?;
    let mut unknown_field = evaluation(RUN, "a", 1.0, 20);
    unknown_field["producer"] = json!(job.operation);
    let unknown_field = host.publish(&unknown_field)?;
    let mut named = evaluation(RUN, "a", 1.0, 20);
    named["measurement"]["job"] = json!(job.operation);
    let named = host.publish(&named)?;
    let missing = "f".repeat(64);
    job.report(&["../escape", &missing, &tampered, &other_run, &unknown_field, &named])?;
    job.end(Ending::Exited(1), 40)?;
    host.pass(50)?;
    let result = host.read(&job)?;
    let codes: Vec<_> = result["grades_rejected"].as_array().context("rejections")?
        .iter().filter_map(|row| row["code"].as_str()).collect();
    ensure!(codes == ["reference_malformed", "record_missing", "digest_mismatch", "other_run",
                      "record_invalid", "measurement_invalid"], "{result}");
    ensure!(!result.to_string().contains("../escape"), "a malformed reference is not echoed");
    ensure!(result["grades"].is_null() && host.grades()?.is_empty());
    Ok(())
}

/// A killed supervisor's command may still write, so its job ends only when both are gone. From
/// then on the job is in doubt and no longer stands in the way of another writer's grades.
#[test]
fn a_lost_worker_ends_its_job_and_stops_blocking_later_grades() -> Result<()> {
    let mut host = Host::new("lost")?;
    let lost = host.launch(1, &["policy"], 10)?;
    let (worker, command) = (lost.hold(WORKER_LEASE)?, lost.hold(COMMAND_LEASE)?);
    lost.report(&[&host.evaluate("own", 1.0, 20)?])?;
    host.pass(30)?;
    ensure!(host.read(&lost)?["state"] == "running");
    drop(worker);
    host.pass(40)?;
    ensure!(host.read(&lost)?["state"] == "running", "the orphaned command can still write");
    lost.report(&[&host.evaluate("last", 2.0, 45)?])?;
    drop(command);
    host.pass(50)?;
    let ended = host.read(&lost)?;
    ensure!(ended["state"] == "in_doubt" && ended["ending"] == "command_worker_lost", "{ended}");
    ensure!(ended["exit_status"].is_null() && ended["duration_ms"].is_null(), "nothing measured these: {ended}");
    ensure!(ended["files"]["reason"] == "command_worker_lost" && ended["recovery_hint"]["code"] == "command_worker_lost");

    let next = host.launch(2, &["policy"], 60)?;
    let _alive = next.hold(WORKER_LEASE)?;
    // Taken before the bridge saw the worker gone, so the lost job could still have acted.
    let unseen = host.evaluate("unseen", 3.0, 48)?;
    next.report(&[&host.evaluate("later", 4.0, 70)?, &unseen])?;
    host.pass(80)?;
    let expected: Vec<Grade> = vec![
        ("own".into(), Some(lost.operation.clone()), None),
        ("last".into(), Some(lost.operation.clone()), None),
        ("later".into(), Some(next.operation.clone()), None),
        ("unseen".into(), None, Some("writer_did_not_report".into())),
    ];
    ensure!(host.grades()? == expected, "{:?}", host.grades()?);

    host.reopen()?;
    host.pass(90)?;
    ensure!(host.read(&lost)? == ended, "a restart changed the ending");
    let reasons: Vec<Option<String>> = host.db
        .prepare("SELECT json_extract(payload,'$.values.reason') FROM events
                   WHERE run=? AND kind=? AND json_extract(payload,'$.kind')=?")?
        .query_map(params![RUN, crate::glyph_bridge::EVENT_KIND, crate::glyph_bridge::Kind::SourceEnded.as_str()],
                   |row| row.get(0))?
        .collect::<rusqlite::Result<_>>()?;
    ensure!(reasons == [Some("command_worker_lost".to_owned())], "{reasons:?}");
    let tx = host.db.transaction()?;
    ensure!(crate::command_result::check_measurement_job(&tx, RUN, &lost.operation)? == Err("job_ended_in_doubt"));
    Ok(())
}

/// Only a worker known to be gone, with no exit record that can be read, leaves its job in doubt.
#[test]
fn a_job_is_lost_only_on_evidence() -> Result<()> {
    let mut host = Host::new("evidence")?;
    let never_leased = host.launch(1, &["policy"], 10)?;
    let live = host.launch(2, &["policy"], 10)?;
    let _alive = live.hold(WORKER_LEASE)?;
    let never_started = host.launch(3, &["policy"], 10)?;
    drop(never_started.hold(WORKER_LEASE)?);
    let finished = host.launch(4, &["policy"], 10)?;
    finished.end(Ending::Exited(0), 20)?;
    finished.abandon()?;
    // The supervisor did record an exit; that it cannot be read is a different fault with its own code.
    let unreadable = host.launch(5, &["policy"], 10)?;
    unreadable.abandon()?;
    std::fs::write(unreadable.root.join("exit.json"), "{")?;
    host.pass(30)?;
    for (job, state) in [(&never_leased, "running"), (&live, "running"), (&never_started, "in_doubt"),
                         (&finished, "done"), (&unreadable, "in_doubt")] {
        let result = host.read(job)?;
        ensure!(result["state"] == state, "expected {state}: {result}");
    }
    for (job, code) in [(&never_started, "command_worker_lost"), (&unreadable, "command_exit_unreadable")] {
        let result = host.read(job)?;
        ensure!(result["ending"] == code && result["files"]["reason"] == code && result["recovery_hint"]["code"] == code,
            "{result}");
    }
    Ok(())
}

/// A 0.0.6 run: no capture time on its evaluator records, no start, end or lease on its jobs.
#[test]
fn a_run_from_an_earlier_version_opens_and_names_what_it_did_not_record() -> Result<()> {
    let mut host = Host::new("earlier")?;
    let old = host.launch(1, &["policy"], 10)?;
    std::fs::write(old.root.join("job.json"), json!({
        "schema":"synth-code.command-job.v1","operation":old.operation,"writes":["policy"]
    }).to_string())?;
    std::fs::write(old.root.join("exit.json"), r#"{"ending":"exited","status":1,"code":null,"duration_ms":9}"#)?;
    old.close(1)?;
    let earlier_record = |candidate: &str| {
        let mut record = evaluation(RUN, candidate, 1.0, 0);
        record.as_object_mut().context("record")?.remove("captured_ms");
        host.publish(&record)
    };
    let (known, missed) = (earlier_record("known")?, earlier_record("missed")?);
    old.report(&[&known, &missed])?;
    // The fact 0.0.6 journaled for the first record.
    let tx = host.db.transaction()?;
    native::append(&tx, RUN, native::MEASUREMENT_GRADE, 1, json!({
        "metric":"score","value":1.0,"higher_is_better":true,"seeds":["1","2"],"candidate":"known","job":old.operation
    }), ActorRef::Engine, None)?;
    tx.commit()?;
    host.reopen()?;
    host.pass(50)?;
    ensure!(host.read(&old)?["grades"].as_array().context("grades")?.len() == 2);
    // The bridge saw the old job end, so it does not stand in the way of a new one.
    let new = host.launch(2, &["policy"], 60)?;
    new.report(&[&host.evaluate("new", 2.0, 70)?])?;
    host.pass(80)?;
    let expected: Vec<Grade> = vec![
        ("known".into(), Some(old.operation.clone()), None),
        ("missed".into(), None, Some("capture_time_not_recorded".into())),
        ("new".into(), Some(new.operation.clone()), None),
    ];
    ensure!(host.grades()? == expected, "{:?}", host.grades()?);
    Ok(())
}

/// The job owns its channel's path; a pipe there would otherwise block the journal's writer.
#[test]
fn a_channel_that_is_not_a_file_is_reported_and_never_blocks() -> Result<()> {
    let mut host = Host::new("channel")?;
    let job = host.launch(1, &["policy"], 10)?;
    let reference = host.evaluate("a", 1.0, 20)?;
    let elsewhere = host.dir.join("elsewhere");
    std::fs::write(&elsewhere, format!("{REFERENCE_PREFIX}{reference}\n"))?;
    std::os::unix::fs::symlink(&elsewhere, job.root.join(CHANNEL))?;
    job.end(Ending::Exited(0), 40)?;
    host.pass(50)?;
    ensure!(host.read(&job)?["grade_channel"] == "unreadable" && host.grades()?.is_empty());
    std::fs::remove_file(job.root.join(CHANNEL))?;
    ensure!(std::process::Command::new("mkfifo").arg(job.root.join(CHANNEL)).status()?.success());
    host.pass(60)?;
    ensure!(host.read(&job)?["grade_channel"] == "unreadable" && host.grades()?.is_empty());
    Ok(())
}

#[test]
fn a_long_batch_records_every_candidate_and_counts_what_it_does_not_list() -> Result<()> {
    let mut host = Host::new("long")?;
    let baseline = host.evaluate("baseline", 0.0, 5)?;
    let job = host.launch(1, &["policy"], 10)?;
    job.report(&[&baseline])?;
    for n in 0..20 {
        job.report(&[&host.evaluate(&format!("c{n}"), f64::from(n), 20 + i64::from(n))?])?;
    }
    job.end(Ending::Exited(1), 90)?;
    let result = host.read(&job)?;
    ensure!(result["grades"].as_array().context("grades")?.len() == GRADE_LISTED_CANDIDATES_MAX + 1);
    ensure!(result["grades_omitted"] == 4 && host.grades()?.len() == 21, "{result}");
    Ok(())
}

/// The channel is read from where the last pass stopped, and again if the job rewrote it.
#[test]
fn a_torn_or_rewritten_channel_loses_nothing() -> Result<()> {
    let mut host = Host::new("torn")?;
    let job = host.launch(1, &["policy"], 10)?;
    let (first, second) = (host.evaluate("a", 1.0, 20)?, host.evaluate("b", 2.0, 30)?);
    let path = job.root.join(CHANNEL);
    let line = format!("{REFERENCE_PREFIX}{first}\n");
    std::fs::write(&path, format!("{line}{line}{REFERENCE_PREFIX}{}", &second[..20]))?;
    host.pass(40)?;
    ensure!(host.grades()?.len() == 1, "a torn line waits");
    std::fs::write(&path, format!("{REFERENCE_PREFIX}{second}\n"))?;
    host.pass(50)?;
    ensure!(host.grades()?.len() == 2, "a shorter channel is read again");
    Ok(())
}
