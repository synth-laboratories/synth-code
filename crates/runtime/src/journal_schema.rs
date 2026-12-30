//! Open and initialize the native journal under the versioned storage contract.
use anyhow::Result;
use engine_core::lifecycle::Run as RunLifecycle;
use rusqlite::Connection;
use std::path::Path;
use std::time::Duration;

const BUSY_TIMEOUT: Duration = Duration::from_millis(engine_core::limits::JOURNAL_BUSY_TIMEOUT_MS);

pub fn open(dir: &Path) -> Result<Connection> {
    let path = dir.join("journal.sqlite");
    crate::history_startup::open_existing(&path)?;
    let db = Connection::open(path)?;
    db.busy_timeout(BUSY_TIMEOUT)?;
    initialize(db)
}

pub(super) fn initialize(mut db: Connection) -> Result<Connection> {
    use crate::history_startup::{APPLICATION_ID, JOURNAL_VERSION, check_version};
    db.busy_timeout(BUSY_TIMEOUT)?;
    let version = check_version(&db)?;
    db.execute_batch(
        "PRAGMA foreign_keys=ON; PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;
         PRAGMA journal_size_limit=67108864;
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
        CREATE TABLE IF NOT EXISTS revoked_plugin_reads(
            run TEXT NOT NULL REFERENCES runs, package TEXT NOT NULL, path TEXT NOT NULL,
            PRIMARY KEY(run,package,path));
        CREATE TABLE IF NOT EXISTS file_actions(run TEXT,id TEXT,action TEXT,before TEXT,output TEXT,PRIMARY KEY(run,id));
        CREATE TABLE IF NOT EXISTS effects(run TEXT REFERENCES runs,id TEXT,name TEXT,body TEXT,
            digest TEXT,phase TEXT,cursor INTEGER,PRIMARY KEY(run,id));
        CREATE TABLE IF NOT EXISTS facts(run TEXT REFERENCES runs,id TEXT,input TEXT,seq INTEGER,
            PRIMARY KEY(run,id));
        CREATE INDEX IF NOT EXISTS events_run_kind_seq ON events(run,kind,seq);
        CREATE INDEX IF NOT EXISTS effects_phase_run ON effects(phase,run);
        CREATE INDEX IF NOT EXISTS jobs_phase_run ON jobs(phase,run);
        CREATE INDEX IF NOT EXISTS turns_run_role ON turns(run,role);",
    )?;
    tx.execute(
        "INSERT OR IGNORE INTO run_state(run,phase)
         SELECT r.run,COALESCE(e.phase,?) FROM runs r LEFT JOIN endings e ON e.run=r.run",
        [RunLifecycle::Active.phase()],
    )?;
    crate::monitor_control::initialize(&tx)?;
    tx.execute_batch(crate::job_launch_custody::SCHEMA)?;
    crate::job_launch_custody::migrate_node(&tx)?;
    tx.execute_batch(crate::blobs::SCHEMA)?;
    tx.execute_batch(crate::models::SCHEMA)?;
    tx.execute_batch(crate::side_angel::SCHEMA)?;
    tx.execute_batch(crate::advice::SCHEMA)?;
    tx.execute_batch(crate::state_view::ADVISOR_HISTORY_INDEX)?;
    tx.execute_batch(crate::topology::SCHEMA)?;
    tx.execute_batch(crate::agent_tools_legacy::SCHEMA)?;
    tx.execute_batch(crate::hillclimb::SCHEMA)?;
    tx.execute_batch(crate::agent_tools::evidence::SCHEMA)?;
    tx.execute_batch(crate::composition::SCHEMA)?;
    tx.execute_batch(crate::stream::SCHEMA)?;
    tx.execute_batch(crate::compaction::SCHEMA)?;
    tx.execute_batch(crate::settings_boundary::SCHEMA)?;
    tx.execute_batch(crate::effect_delivery::SCHEMA)?;
    crate::effect_delivery::supersede::migrate_phase(&tx)?;
    tx.execute_batch(crate::rex_custody::delivery::SCHEMA)?;
    tx.execute_batch(crate::run_facts::SCHEMA)?;
    tx.execute_batch(crate::provider_approval::SCHEMA)?;
    tx.execute_batch(crate::turn_settlement::ADAPTER_CUSTODY_SCHEMA)?;
    crate::turn_steps::initialize(&tx)?;
    tx.execute_batch(crate::step_sends::SCHEMA)?;
    crate::input_queue::initialize(&tx)?;
    crate::surface::initialize(&tx)?;
    tx.execute_batch(crate::history::SCHEMA)?;
    tx.execute_batch(crate::read_projects::INDEX)?;
    tx.execute_batch(crate::auto_approve::INDEX)?;
    tx.execute_batch(crate::turn_marks::INDEX)?;
    crate::history::install_job_notices(&tx)?;
    // Migration step profile_v1 (lane:profile): versioned agent definitions.
    tx.execute_batch(crate::profile_agents::store::SCHEMA)?;
    // Migration step `wakes_v1` (SYN-6423): the general wake journal.
    tx.execute_batch(crate::wakes::SCHEMA)?;
    tx.execute_batch(crate::wakes::DESCRIPTION_SCHEMA)?;
    // lane:monitors migration step `monitors_v1` (SYN-6424).
    tx.execute_batch(crate::monitors::SCHEMA)?;
    // Migration step `rows_set_aside_v1`: rows a shared pass could not process.
    tx.execute_batch(crate::set_aside::SCHEMA)?;
    // Migration step `automations_v1` (SUB-634..640): automations, their history, commands and controls.
    tx.execute_batch(crate::automations::SCHEMA)?;
    // lane:context migration step `context_v1` (SYN-6435): the docs each stepped turn used.
    tx.execute_batch(crate::turn_context::docs::SCHEMA)?;
    // Migration step `playbooks_v1` (lane:playbook, SYN-6432).
    tx.execute_batch(crate::playbooks::SCHEMA)?;
    // lane:traces migration step `model_io_v1` (SYN-6433): eval-mode model I/O capture.
    crate::model_io::initialize(&tx)?;
    // lane:glyph migration step `glyph_v1` (SYN-6431): Glyph bridge sources, cursors, windows.
    tx.execute_batch(crate::glyph_bridge::SCHEMA)?;
    // lane:visualizer migration step `visualizer_v1` (SYN-6428): live side-agent panels.
    tx.execute_batch(crate::agent_tools::panel::SCHEMA)?;
    // Migration step `playbook2_v1` (lane:playbook2, SYN-6432): the playbook revision a turn used.
    tx.execute_batch(crate::turn_context::docs::PLAYBOOK_SCHEMA)?;
    // Migration step `profile_turn_limit_retired` (SYN-6436).
    tx.execute_batch(crate::profiles::RETIRE_TURN_LIMIT)?;
    // Migration step `glyph_lifecycle_v1` (lane:advfail, SYN-6427): a source's last run lifecycle.
    crate::glyph_bridge::migrate_lifecycle(&tx)?;
    crate::glyph_bridge::migrate_units(&tx)?;
    crate::glyph_bridge::migrate_detail(&tx)?;
    // Migration step `mcp_bridge_v1` (lane:mcpbridge, SYN-6466): MCP host requests and catalog pins.
    tx.execute_batch(crate::mcp_bridge::SCHEMA)?;
    // Migration step `mcp_run_v1` (lane:mcprun, SYN-6466): `mcp_host_calls.op` admits `run`.
    crate::mcp_bridge::migrate_run_op(&tx)?;
    // Migration step `mcp_events_v1`: per-run deduplication index for `mcp.event` facts.
    tx.execute_batch(crate::mcp_bridge::events::SCHEMA)?;
    // Migration step `mcp_integ_v1` (lane:mcpinteg, SYN-6466): the turn's journaled MCP server line.
    tx.execute_batch(crate::mcp_bridge::servers_line::SCHEMA)?;
    // Migration step `step_inbox_v1` (lane:steerstep, SYN-6469): step-boundary inbox deliveries.
    tx.execute_batch(crate::step_inbox::SCHEMA)?;
    crate::step_steering::initialize(&tx)?;
    // Migration step `step_context_v1` (owner, 2026-12-11): each step's context plan.
    tx.execute_batch(crate::step_context::SCHEMA)?;
    tx.execute_batch(crate::extra_folder::SCHEMA)?;
    tx.execute_batch(crate::security_change::SCHEMA)?;
    tx.execute_batch(crate::package_install::SCHEMA)?;
    tx.execute_batch(crate::turn_context::security_md::SCHEMA)?;
    tx.execute_batch(crate::outside_write::SCHEMA)?;
    tx.execute_batch(crate::agent_box::session::SCHEMA)?;
    crate::agent_box::session::migrate(&tx)?;
    tx.execute_batch(crate::agent_box::agent_run::SCHEMA)?;
    tx.execute_batch(crate::campaign_read::TERMINAL_SCHEMA)?; // lane:hcread migration step `campaign_terminal_v1` (SYN-6431)
    tx.execute_batch(crate::swarms::SCHEMA)?; // lane:swarms migration step `swarm_launches_v1`
    crate::swarms::migrate_ends(&tx)?;
    tx.execute_batch(crate::capacity::SCHEMA)?; // subagent capacity expansion overrides
    tx.execute_batch(crate::glyph_bridge::view_intent_op::SCHEMA)?; // SYN-6551
    tx.execute_batch(crate::agent_tools::author_view::SCHEMA)?; // SYN-6504
    tx.execute_batch(crate::agent_tools::bounded_comparison::SCHEMA)?; // SYN-6506
    if version != JOURNAL_VERSION {
        tx.pragma_update(None, "application_id", APPLICATION_ID)?;
        tx.pragma_update(None, "user_version", JOURNAL_VERSION)?;
    }
    tx.commit()?;
    Ok(db)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn open_sets_busy_timeout_and_creates_hot_indexes() -> Result<()> {
        let dir = std::env::temp_dir().join(format!("journal-schema-test-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir)?;

        let db = open(&dir)?;
        let timeout_ms: i64 = db.pragma_query_value(None, "busy_timeout", |row| row.get(0))?;
        assert_eq!(timeout_ms, 5_000);
        for index in [
            "events_run_kind_seq",
            "effects_phase_run",
            "jobs_phase_run",
            "turns_run_role",
            "turn_context_docs_kind_role_path",
            "turn_step_calls_open",
        ] {
            let exists: bool = db.query_row(
                "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='index' AND name=?1)",
                [index],
                |row| row.get(0),
            )?;
            assert!(exists, "missing index {index}");
        }
        drop(db);
        // Reopening exercises `history_startup::open_existing` and idempotent index creation.
        let reopened = open(&dir)?;
        let timeout_ms: i64 = reopened.pragma_query_value(None, "busy_timeout", |row| row.get(0))?;
        assert_eq!(timeout_ms, 5_000);
        drop(reopened);

        let _ = std::fs::remove_dir_all(&dir);
        Ok(())
    }
}
