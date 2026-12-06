//! Open and initialize the native journal under the versioned storage contract.
use anyhow::Result;
use engine_core::lifecycle::Run as RunLifecycle;
use rusqlite::Connection;
use std::path::Path;

pub fn open(dir: &Path) -> Result<Connection> {
    let path = dir.join("journal.sqlite");
    crate::history_startup::open_existing(&path)?;
    initialize(Connection::open(path)?)
}

pub(super) fn initialize(mut db: Connection) -> Result<Connection> {
    use crate::history_startup::{APPLICATION_ID, JOURNAL_VERSION, check_version};
    let version = check_version(&db)?;
    db.execute_batch(
        "PRAGMA foreign_keys=ON; PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;
         PRAGMA temp_store=MEMORY;
         CREATE TEMP TABLE journal_cursors(run TEXT PRIMARY KEY, seq INTEGER NOT NULL);",
    )?;
    // Every open applies the whole idempotent schema: tables added to the v2 contract
    // after a journal was first written (e.g. `turn_step_calls`, absent from RC3
    // journals) must appear on reopen, not only on first creation. Every statement
    // below is `IF NOT EXISTS` or `INSERT OR IGNORE`; column changes to existing
    // tables need an explicit guarded migration, since `IF NOT EXISTS` never alters.
    let tx = db.transaction()?;
    tx.execute_batch(
        "
        CREATE TABLE IF NOT EXISTS document_ops(run TEXT REFERENCES runs,id TEXT,input TEXT,receipt TEXT,PRIMARY KEY(run,id));
        CREATE TABLE IF NOT EXISTS documents(scope TEXT,id TEXT,rev INTEGER,kind TEXT,body TEXT,run TEXT REFERENCES runs,seq INTEGER,PRIMARY KEY(scope,id,rev));
        CREATE TABLE IF NOT EXISTS steering(run TEXT,id TEXT,operation TEXT,message TEXT,seq INTEGER,phase TEXT,PRIMARY KEY(run,id,operation));
        CREATE TABLE IF NOT EXISTS edit_inputs(run TEXT REFERENCES runs,id TEXT,name TEXT,instruction TEXT,is_create INTEGER,original TEXT,digest TEXT,seq INTEGER,PRIMARY KEY(run,id));
        CREATE TABLE IF NOT EXISTS endings(run TEXT PRIMARY KEY REFERENCES runs,operation TEXT,phase TEXT,seq INTEGER);
        CREATE TABLE IF NOT EXISTS jobs(run TEXT,id TEXT,seq INTEGER,revision TEXT,provider TEXT,phase TEXT,PRIMARY KEY(run,id));
        CREATE TABLE IF NOT EXISTS provider_pauses(run TEXT,provider TEXT,seq INTEGER,PRIMARY KEY(run,provider));
        CREATE TABLE IF NOT EXISTS event_time(run TEXT,seq INTEGER,at TEXT,PRIMARY KEY(run,seq));
        CREATE TABLE IF NOT EXISTS assessments(run TEXT REFERENCES runs,id TEXT,input TEXT,result TEXT,PRIMARY KEY(run,id));
        CREATE TABLE IF NOT EXISTS nodes(run TEXT REFERENCES runs,id TEXT,parent TEXT,input TEXT,depth INTEGER,opened INTEGER,state TEXT,result TEXT,PRIMARY KEY(run,id));
        CREATE TABLE IF NOT EXISTS profiles(run TEXT REFERENCES runs,seq INTEGER,rev TEXT,config TEXT,PRIMARY KEY(run,seq));
        CREATE TABLE IF NOT EXISTS turns(run TEXT REFERENCES runs,id TEXT,role TEXT,cause INTEGER,result TEXT,PRIMARY KEY(run,id));
        CREATE TABLE IF NOT EXISTS binding(id INTEGER PRIMARY KEY,target TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS runs(run TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS run_state(run TEXT PRIMARY KEY REFERENCES runs,phase TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS events(run TEXT REFERENCES runs, seq INTEGER, kind TEXT,
            cause INTEGER, payload TEXT NOT NULL, PRIMARY KEY(run,seq));
        CREATE TABLE IF NOT EXISTS file_actions(run TEXT,id TEXT,action TEXT,before TEXT,output TEXT,PRIMARY KEY(run,id));
        CREATE TABLE IF NOT EXISTS effects(run TEXT REFERENCES runs,id TEXT,name TEXT,body TEXT,
            digest TEXT,phase TEXT,cursor INTEGER,PRIMARY KEY(run,id));
        CREATE TABLE IF NOT EXISTS facts(run TEXT REFERENCES runs,id TEXT,input TEXT,seq INTEGER,
            PRIMARY KEY(run,id));",
    )?;
    tx.execute(
        "INSERT OR IGNORE INTO run_state(run,phase)
         SELECT r.run,COALESCE(e.phase,?) FROM runs r LEFT JOIN endings e ON e.run=r.run",
        [RunLifecycle::Active.phase()],
    )?;
    tx.execute_batch(crate::blobs::SCHEMA)?;
    tx.execute_batch(crate::models::SCHEMA)?;
    tx.execute_batch(crate::advice::SCHEMA)?;
    tx.execute_batch(crate::topology::SCHEMA)?;
    tx.execute_batch(crate::agent_tools_legacy::SCHEMA)?;
    tx.execute_batch(crate::hillclimb::SCHEMA)?;
    tx.execute_batch(crate::composition::SCHEMA)?;
    tx.execute_batch(crate::stream::SCHEMA)?;
    tx.execute_batch(crate::compaction::SCHEMA)?;
    tx.execute_batch(crate::settings_boundary::SCHEMA)?;
    tx.execute_batch(crate::effect_delivery::SCHEMA)?;
    tx.execute_batch(crate::rex_custody::delivery::SCHEMA)?;
    tx.execute_batch(crate::run_facts::SCHEMA)?;
    tx.execute_batch(crate::provider_approval::SCHEMA)?;
    tx.execute_batch(crate::turn_settlement::ADAPTER_CUSTODY_SCHEMA)?;
    tx.execute_batch(crate::turn_steps::SCHEMA)?;
    crate::input_queue::initialize(&tx)?;
    crate::surface::initialize(&tx)?;
    tx.execute_batch(crate::history::SCHEMA)?;
    crate::history::install_job_notices(&tx)?;
    if version != JOURNAL_VERSION {
        tx.pragma_update(None, "application_id", APPLICATION_ID)?;
        tx.pragma_update(None, "user_version", JOURNAL_VERSION)?;
    }
    tx.commit()?;
    Ok(db)
}
