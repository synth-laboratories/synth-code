//! 06B D2: a panel's stale check over a launched job's stream must not outlive the job. Once
//! the job settles, passing the stale threshold writes no `monitor.fired` and no `panel.stale`;
//! a panel over a job still running goes stale as before.
use super::{initialize, request};
use crate::journal::append_explicit;
use crate::monitors::model::{Badge, Condition, Every, Expires, Monitor, MonitorSpec, OnFire, Retention, Source};
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use crate::wakes::{self, Pass};
use anyhow::Result;
use rusqlite::{Connection, params};
use serde_json::json;

const RUN: &str = "routing";
const OWNER: &str = "side";
const SETTLED_JOB: &str = "e89f6e56969dfefb6b421cc4417b4203556c80393724db1478e2785fe92ba465";
const RUNNING_JOB: &str = "9b15211bcffcbd30d3fd9650ef7e6de8c5e46ff5130ad20dbe76f8ba9cf6d34f";

fn stream(job: &str) -> String {
    format!("job-{}", &job[..32])
}

fn pass(db: &mut Connection, observed_ms: i64) -> Result<Pass> {
    let tx = db.transaction()?;
    let pass = wakes::ticker::journal_pass(&tx, observed_ms)?;
    tx.commit()?;
    Ok(pass)
}

fn count(db: &Connection, kind: &str, monitor: &str) -> Result<i64> {
    Ok(db.query_row(
        "SELECT count(*) FROM events WHERE run=?1 AND kind=?2
           AND (json_extract(payload,'$.monitor_id')=?3 OR json_extract(payload,'$.monitor')=?3)",
        params![RUN, kind, monitor],
        |row| row.get(0),
    )?)
}

#[test]
fn a_settled_jobs_panel_never_goes_stale() -> Result<()> {
    let mut db = initialize(Connection::open_in_memory()?)?;
    request(&mut db, json!({"op":"start"}))?;
    request(&mut db, json!({"op":"configure","profile":{
        "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual","advisor":false
    }}))?;
    let tx = db.transaction()?;
    let seq: i64 = tx.query_row("SELECT max(seq) FROM events WHERE run=?", [RUN], |row| row.get(0))?;
    for job in [SETTLED_JOB, RUNNING_JOB] {
        let source = stream(job);
        tx.execute(
            "INSERT INTO surface_sources(run,source,registration,seq) VALUES(?1,?2,?3,?4)",
            params![RUN, source, json!({"source": source, "views": ["jobs-status"]}).to_string(), seq],
        )?;
        let monitor = Monitor {
            id: format!("panel.{source}.stale"),
            owner_role: OWNER.into(),
            spec: MonitorSpec {
                source: Source::Panel { id: source.clone() },
                condition: Condition::Stale { after_ms: 30_000 },
                every: Every::OnCommit,
                debounce_ms: 0,
                cooldown_ms: 30_000,
                on_fire: OnFire { badge: Badge::None },
                expires: Expires::RunEnd,
                retention: Retention::RunScoped,
            },
        };
        crate::monitors::store::create(&tx, RUN, &monitor)?.map_err(|refusal| anyhow::anyhow!("{refusal:?}"))?;
    }
    tx.commit()?;
    assert!(pass(&mut db, 0)?.fired.is_empty());

    let tx = db.transaction()?;
    append_explicit(
        &tx, RUN, "job.launch.settled", seq,
        json!({"job": SETTLED_JOB, "operation": "merchant-transactions-export-2ab4305a", "state": "succeeded",
               "exit_code": 0, "settled_at_ms": 1_000, "launch_seq": seq}),
        FactMetadata {
            actor: ActorRef::Engine, cause: CauseRef::System("owner_job_launcher"),
            subject: SubjectId::Job(SETTLED_JOB), turn: None, kind_version: 1,
        },
    )?;
    tx.commit()?;

    let keys: Vec<String> = pass(&mut db, 31_000)?.fired.into_iter().map(|fired| fired.key).collect();
    let settled = format!("panel.{}.stale", stream(SETTLED_JOB));
    let running = format!("panel.{}.stale", stream(RUNNING_JOB));
    assert_eq!(keys, [format!("monitor:{running}")], "only the running job's panel may go stale");
    assert!(pass(&mut db, 62_000)?.fired.iter().all(|fired| fired.key != format!("monitor:{settled}")));
    assert_eq!(count(&db, "monitor.fired", &settled)?, 0, "a finished job's panel fired stale");
    assert_eq!(count(&db, "panel.stale", &settled)?, 0, "a finished job's panel was badged stalled");
    Ok(())
}
