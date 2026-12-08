//! `panel_update` on a real journal through `ToolRegistry::dispatch` and the production ticker
//! pass (`wakes::ticker::journal_pass`) at injected time. Each test names the guard it proves.
#![allow(clippy::unwrap_used, clippy::expect_used)]
use crate::tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRegistry, ToolSurface};
use anyhow::Result;
use rusqlite::{Connection, Transaction, params};
use serde::Serialize;
use serde_json::{Value, json};
use std::path::PathBuf;

const RUN: &str = "panel-tools-run";
const IDENTITY: &str = "panel-tools-run/turn-1";
const TURN: &str = "turn-1";
const ACTOR: &str = "side";
const SOURCE: &str = "jobs";
const STALE_MS: u64 = 5_000;

#[derive(Serialize)]
struct Empty {}

struct Journal {
    dir: PathBuf,
    db: Connection,
    cause: i64,
}

impl Drop for Journal {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

fn journal(label: &str) -> Result<Journal> {
    let dir = std::env::temp_dir().join(format!(
        "panel-tools-{label}-{}-{}",
        std::process::id(),
        std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
    ));
    std::fs::create_dir_all(&dir)?;
    std::fs::write(dir.join("synth-code.toml"), crate::agent_tools::policy_with_side_grant(r#""panel_update""#)?)?;
    let mut db = crate::journal::open(&dir)?;
    let tx = db.transaction()?;
    tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
    tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
    let cause = crate::journal::append_test_fact(&tx, RUN, "run.started", 0, Empty {})?;
    tx.execute("INSERT INTO turns VALUES(?,?,'side',?,NULL)", params![RUN, TURN, cause])?;
    tx.execute("INSERT INTO surface_sources VALUES(?,?,?,?)", params![RUN, SOURCE, r#"{"views":["timeline"]}"#, cause])?;
    tx.commit()?;
    Ok(Journal { dir, db, cause })
}

fn call(tx: &Transaction, cause: i64, call_id: &str, arguments: &Value) -> Result<Value> {
    let arguments = arguments.to_string();
    let dispatch = ToolRegistry::new(ToolSurface::WorkspaceAndAgent).dispatch(
        tx,
        &StepContext { run: RUN, identity: IDENTITY, step: 0, turn: TURN, actor: ACTOR, cause },
        &ToolCall { call_id, name: "panel_update", arguments: &arguments },
    )?;
    match dispatch {
        ToolDispatch::Completed { output_json } => {
            // `complete` wraps the tool's own output as `{status: complete, output}`.
            let mut wrapped: Value = serde_json::from_str(&output_json)?;
            Ok(wrapped["output"].take())
        }
        other => anyhow::bail!("panel_update did not complete: {other:?}"),
    }
}

fn mount(panel_id: &str, view: &str) -> Value {
    json!({"op":"mount","panel_id":panel_id,"source":SOURCE,"view_spec":{"view":view,"stale_after_ms":STALE_MS}})
}

fn monitor_ids(tx: &Transaction) -> Result<Vec<String>> {
    Ok(crate::monitors::store::list(tx, RUN)?.into_iter().map(|stored| stored.monitor.id).collect())
}

fn facts(tx: &Transaction, kind: &str) -> Result<Vec<Value>> {
    let mut statement = tx.prepare("SELECT payload FROM events WHERE run=? AND kind=? ORDER BY seq")?;
    let rows = statement.query_map([RUN, kind], |row| row.get::<_, String>(0))?.collect::<rusqlite::Result<Vec<_>>>()?;
    rows.iter().map(|row| Ok(serde_json::from_str(row)?)).collect()
}

fn pass(db: &mut Connection, observed_ms: i64) -> Result<()> {
    let tx = db.transaction()?;
    crate::wakes::ticker::journal_pass(&tx, observed_ms)?;
    tx.commit()?;
    Ok(())
}

#[test]
fn mount_creates_owned_monitors_and_stale_badges_until_fresh_data_then_retire_deletes_them() -> Result<()> {
    let mut journal = journal("lifecycle")?;
    let cause = journal.cause;
    let tx = journal.db.transaction()?;
    let mounted = call(&tx, cause, "c1", &mount("progress", "timeline"))?;
    assert_eq!(mounted["status"], "mounted", "{mounted}");
    assert_eq!(monitor_ids(&tx)?, ["panel.progress.shape", "panel.progress.stale"]);
    assert!(crate::monitors::store::list(&tx, RUN)?.iter().all(|stored| stored.monitor.owner_role == ACTOR));
    // Replay of the same call key appends nothing.
    assert_eq!(call(&tx, cause, "c1", &mount("progress", "timeline"))?, mounted);
    assert_eq!(facts(&tx, "panel.updated")?.len(), 1);
    tx.commit()?;

    pass(&mut journal.db, 1_000)?;
    let tx = journal.db.transaction()?;
    assert!(facts(&tx, "panel.stale")?.is_empty(), "a fresh source was badged");
    tx.commit()?;
    let stalled_at = 1_000 + i64::try_from(STALE_MS)?;
    pass(&mut journal.db, stalled_at)?;
    pass(&mut journal.db, stalled_at + 1)?;
    // Past the cooldown the monitor fires again; the panel is already badged.
    pass(&mut journal.db, stalled_at + 1 + i64::try_from(STALE_MS)?)?;
    let tx = journal.db.transaction()?;
    let badges = facts(&tx, "panel.stale")?;
    assert_eq!(badges.len(), 1, "badge is one fact per stall: {badges:?}");
    assert_eq!(badges[0]["badge"], "data_stalled");
    assert_eq!(badges[0]["panel_id"], "progress");
    assert!(facts(&tx, "panel.fresh")?.is_empty());
    // Fresh data: the source moves past the seq the badge recorded.
    let seq = crate::journal::append_test_fact(&tx, RUN, "test.data", cause, Empty {})?;
    tx.execute("UPDATE surface_sources SET seq=?1 WHERE run=?2 AND source=?3", params![seq, RUN, SOURCE])?;
    tx.commit()?;
    pass(&mut journal.db, stalled_at + 2)?;
    let tx = journal.db.transaction()?;
    assert_eq!(facts(&tx, "panel.fresh")?.len(), 1, "fresh data clears the badge");

    let retired = call(&tx, cause, "c2", &json!({"op":"retire","panel_id":"progress"}))?;
    assert_eq!(retired["status"], "retired", "{retired}");
    assert!(monitor_ids(&tx)?.is_empty(), "retire left monitors behind");
    Ok(())
}

#[test]
fn mounting_a_mounted_panel_revises_it_in_place() -> Result<()> {
    let mut journal = journal("remount")?;
    let cause = journal.cause;
    let tx = journal.db.transaction()?;
    tx.execute(
        "UPDATE surface_sources SET registration=?1 WHERE run=?2 AND source=?3",
        params![r#"{"views":["timeline","table"]}"#, RUN, SOURCE],
    )?;
    call(&tx, cause, "c1", &mount("progress", "timeline"))?;
    let again = call(&tx, cause, "c2", &mount("progress", "table"))?;
    assert_eq!(again["status"], "revised", "{again}");
    assert_eq!(monitor_ids(&tx)?.len(), 2, "a remount duplicated monitors");
    let revise_unknown = json!({"op":"revise","panel_id":"other","source":SOURCE,"view_spec":{"view":"table","stale_after_ms":STALE_MS}});
    assert_eq!(call(&tx, cause, "c3", &revise_unknown)?["refusal"]["code"], "panel_unknown");
    Ok(())
}

#[test]
fn retiring_an_unknown_panel_is_a_typed_refusal() -> Result<()> {
    let mut journal = journal("retire-unknown")?;
    let cause = journal.cause;
    let tx = journal.db.transaction()?;
    let output = call(&tx, cause, "c1", &json!({"op":"retire","panel_id":"nope"}))?;
    assert_eq!(output, json!({"status":"refused","refusal":{"code":"panel_unknown"}}));
    assert!(facts(&tx, "panel.updated")?.is_empty());
    Ok(())
}

#[test]
fn bad_view_specs_are_refused_and_write_nothing() -> Result<()> {
    let mut journal = journal("bad-spec")?;
    let cause = journal.cause;
    let tx = journal.db.transaction()?;
    let widget = json!({"op":"mount","panel_id":"p","source":SOURCE,
        "view_spec":{"view":"timeline","stale_after_ms":STALE_MS,"widget":"<script>draw()</script>"}});
    let unknown_view = mount("p", "sparkline");
    let unknown_source = json!({"op":"mount","panel_id":"p","source":"ghost","view_spec":{"view":"timeline","stale_after_ms":STALE_MS}});
    let zero = json!({"op":"mount","panel_id":"p","source":SOURCE,"view_spec":{"view":"timeline","stale_after_ms":0}});
    let missing = json!({"op":"mount","panel_id":"p"});
    let registry = ToolRegistry::new(ToolSurface::WorkspaceAndAgent);
    let widget_args = widget.to_string();
    let refused = registry.dispatch(
        &tx,
        &StepContext { run: RUN, identity: IDENTITY, step: 0, turn: TURN, actor: ACTOR, cause },
        &ToolCall { call_id: "w", name: "panel_update", arguments: &widget_args },
    )?;
    assert_eq!(refused, crate::tool_registry::refused(crate::tool_registry::ToolRefusalCode::ToolArgumentsInvalid));
    assert_eq!(call(&tx, cause, "v", &unknown_view)?["refusal"]["code"], "view_unknown");
    assert_eq!(call(&tx, cause, "s", &unknown_source)?["refusal"]["code"], "view_unknown");
    assert_eq!(call(&tx, cause, "z", &zero)?["refusal"]["code"], "stale_window_zero");
    assert_eq!(call(&tx, cause, "m", &missing)?["refusal"]["code"], "spec_missing");
    assert!(monitor_ids(&tx)?.is_empty());
    assert!(facts(&tx, "panel.updated")?.is_empty());
    Ok(())
}

#[test]
fn another_agents_panel_is_refused_without_manage_monitors() -> Result<()> {
    let mut journal = journal("not-owner")?;
    let cause = journal.cause;
    let tx = journal.db.transaction()?;
    call(&tx, cause, "c1", &mount("progress", "timeline"))?;
    tx.execute("UPDATE side_panels_v1 SET owner_role='visualizer' WHERE run=?", [RUN])?;
    let output = call(&tx, cause, "c2", &json!({"op":"retire","panel_id":"progress"}))?;
    assert_eq!(output["refusal"]["code"], "not_owner");
    assert_eq!(monitor_ids(&tx)?.len(), 2);
    Ok(())
}

fn wakes_for(tx: &Transaction, role: &str) -> Result<Vec<Value>> {
    Ok(facts(tx, "wake.fired")?.into_iter().filter(|wake| wake["role"] == role).collect())
}

fn ms(value: u64) -> Result<i64> {
    Ok(i64::try_from(value)?)
}

/// Guard: the ticker's `panel:<id>` observation carries the registration's schema shape
/// (`panel::read_source`); with an empty shape `shape_changed` never fires.
#[test]
fn a_source_shape_change_fires_shape_changed_once() -> Result<()> {
    let mut journal = journal("shape")?;
    let cause = journal.cause;
    let tx = journal.db.transaction()?;
    call(&tx, cause, "c1", &mount("progress", "timeline"))?;
    tx.commit()?;
    pass(&mut journal.db, 1_000)?;
    pass(&mut journal.db, 1_001)?;
    let tx = journal.db.transaction()?;
    tx.execute(
        "UPDATE surface_sources SET registration=?1 WHERE run=?2 AND source=?3",
        params![r#"{"views":["timeline"],"facts":{"score":{"type":"number"}}}"#, RUN, SOURCE],
    )?;
    tx.commit()?;
    for at in [1_002, 1_003, 1_004] {
        pass(&mut journal.db, at)?;
    }
    let tx = journal.db.transaction()?;
    let shape: Vec<_> = wakes_for(&tx, ACTOR)?.into_iter().filter(|wake| wake["key"] == "monitor:panel.progress.shape").collect();
    assert_eq!(shape.len(), 1, "one shape change, one fire: {shape:?}");
    Ok(())
}

/// Guard: freshness is data progress (`panel::read_source`: journaled data facts and Glyph
/// cursor bytes), not the registration seq; a live source whose registration never moves stays
/// fresh, and once its data stops it is badged.
#[test]
fn a_live_source_stays_fresh_without_registration_moves_and_a_quiet_one_is_badged() -> Result<()> {
    let mut journal = journal("live")?;
    let cause = journal.cause;
    let tx = journal.db.transaction()?;
    call(&tx, cause, "c1", &mount("progress", "timeline"))?;
    // A Glyph stream of the same id, already ended so the bridge does not read files.
    tx.execute(
        "INSERT INTO glyph_sources(run,stream,endpoint,window_ms,stall_ms,seq,state) VALUES(?1,?2,'/nonexistent',1,1,?3,'ended')",
        params![RUN, SOURCE, cause],
    )?;
    tx.commit()?;
    let step = STALE_MS / 2;
    let mut at = 1_000;
    pass(&mut journal.db, at)?;
    for round in 0..4_i64 {
        let tx = journal.db.transaction()?;
        if round % 2 == 0 {
            // A journaled data fact advances the source head; `surface_sources.seq` stays put.
            let seq = crate::journal::append_test_fact(&tx, RUN, "test.data", cause, Empty {})?;
            tx.execute(
                "INSERT INTO surface_fact_heads(run,source,kind,seq) VALUES(?1,?2,'score',?3)
                 ON CONFLICT(run,source,kind) DO UPDATE SET seq=excluded.seq",
                params![RUN, SOURCE, seq],
            )?;
        } else {
            // Glyph bytes followed (metric samples folding into an open window journal nothing).
            tx.execute(
                "INSERT INTO glyph_cursors(run,stream,file,offset) VALUES(?1,?2,'a.jsonl',?3)
                 ON CONFLICT(run,stream,file) DO UPDATE SET offset=excluded.offset",
                params![RUN, SOURCE, 100 * (round + 1)],
            )?;
        }
        tx.commit()?;
        at += ms(step)?;
        pass(&mut journal.db, at)?;
    }
    let tx = journal.db.transaction()?;
    assert!(facts(&tx, "panel.stale")?.is_empty(), "a live source was badged stalled");
    tx.commit()?;
    pass(&mut journal.db, at + ms(STALE_MS)?)?;
    let tx = journal.db.transaction()?;
    assert_eq!(facts(&tx, "panel.stale")?.len(), 1, "a quiet source was not badged");
    Ok(())
}

/// Guard: `live_panels >= SIDE_PANELS_LIVE_MAX` in `apply`'s mount arm.
#[test]
fn a_panel_past_the_cap_is_a_typed_refusal() -> Result<()> {
    use engine_core::limits::SIDE_PANELS_LIVE_MAX;
    let mut journal = journal("cap")?;
    let cause = journal.cause;
    let tx = journal.db.transaction()?;
    for index in 0..SIDE_PANELS_LIVE_MAX {
        let output = call(&tx, cause, &format!("m{index}"), &mount(&format!("p{index}"), "timeline"))?;
        assert_eq!(output["status"], "mounted", "{output}");
    }
    let over = call(&tx, cause, "over", &mount("extra", "timeline"))?;
    assert_eq!(over, json!({"status":"refused","refusal":{"code":"panel_limit","max":SIDE_PANELS_LIVE_MAX}}));
    assert_eq!(call(&tx, cause, "again", &mount("p0", "timeline"))?["status"], "revised", "a remount hit the cap");
    call(&tx, cause, "retire", &json!({"op":"retire","panel_id":"p0"}))?;
    assert_eq!(call(&tx, cause, "after", &mount("extra", "timeline"))?["status"], "mounted");
    Ok(())
}

fn stall_wakes(label: &str, owner_listens: bool) -> Result<(usize, usize)> {
    let mut journal = journal(label)?;
    let cause = journal.cause;
    let tx = journal.db.transaction()?;
    let signal = crate::wakes::Condition::Signal { source: crate::wakes::SignalSource::PanelStale };
    if owner_listens {
        crate::wakes::register(&tx, RUN, ACTOR, "panel-stale", &signal)?;
    }
    crate::wakes::register(&tx, RUN, "watcher", "panel-stale", &signal)?;
    call(&tx, cause, "c1", &mount("progress", "timeline"))?;
    tx.commit()?;
    pass(&mut journal.db, 1_000)?;
    let stalled_at = 1_000 + ms(STALE_MS)?;
    // Passes past the stall, and past one more cooldown window while still stalled.
    for at in [stalled_at, stalled_at + 1, stalled_at + 2, stalled_at + 2 + ms(STALE_MS)?, stalled_at + 3 + ms(STALE_MS)?] {
        pass(&mut journal.db, at)?;
    }
    let tx = journal.db.transaction()?;
    Ok((wakes_for(&tx, ACTOR)?.len(), wakes_for(&tx, "watcher")?.len()))
}

/// Guards: `consume_owner_signal` (the owner's `panel.stale` signal does not wake it again for
/// the badge its monitor already woke it for) and the already-badged skip in
/// `after_monitor_tick` (a re-fire past the cooldown wakes nobody). Another role listening for
/// `panel.stale` still wakes once.
#[test]
fn one_stall_wakes_the_owner_once_with_or_without_its_panel_stale_signal() -> Result<()> {
    assert_eq!(stall_wakes("dedupe-signal", true)?, (1, 1), "owner with panel.stale signal");
    assert_eq!(stall_wakes("dedupe-plain", false)?, (1, 1), "owner without panel.stale signal");
    Ok(())
}

#[test]
fn a_mounted_panel_keeps_the_idle_ticker_passing_until_it_is_retired() -> Result<()> {
    // lane:vis8 guard: with no wake due, the daemon passes again only at `next_due_ms`. A live
    // monitor must set it, or an idle run never evaluates the stale monitor and never badges.
    let mut journal = journal("idle-poll")?;
    let cause = journal.cause;
    let poll = i64::try_from(engine_core::limits::SIDE_LIVE_POLL_SECONDS * 1_000)?;
    let next_due = |db: &mut Connection, at: i64| -> Result<Option<i64>> {
        let tx = db.transaction()?;
        let due = crate::wakes::ticker::journal_pass(&tx, at)?.next_due_ms;
        tx.commit()?;
        Ok(due)
    };
    assert_eq!(next_due(&mut journal.db, 1_000)?, None, "nothing live: no poll");
    let tx = journal.db.transaction()?;
    call(&tx, cause, "c1", &mount("progress", "timeline"))?;
    tx.commit()?;
    assert_eq!(next_due(&mut journal.db, 2_000)?, Some(2_000 + poll));
    let tx = journal.db.transaction()?;
    call(&tx, cause, "c2", &json!({"op":"retire","panel_id":"progress"}))?;
    tx.commit()?;
    assert_eq!(next_due(&mut journal.db, 3_000)?, None, "retired: the poll stops");
    Ok(())
}

fn layout_mounts(tx: &Transaction) -> Result<Value> {
    Ok(serde_json::to_value(crate::surface::view::snapshot(tx, RUN)?)?["layout"]["mounts"].take())
}

#[test]
fn a_side_mount_is_projected_into_the_glyph_layout_and_retire_removes_it() -> Result<()> {
    let mut journal = journal("layout")?;
    let cause = journal.cause;
    let tx = journal.db.transaction()?;
    tx.execute(
        "UPDATE surface_sources SET registration=?1 WHERE run=?2 AND source=?3",
        params![r#"{"views":["timeline","table"]}"#, RUN, SOURCE],
    )?;
    call(&tx, cause, "c1", &mount("progress", "timeline"))?;
    let mounts = layout_mounts(&tx)?;
    assert_eq!(mounts.as_array().map(Vec::len), Some(1), "{mounts}");
    assert_eq!(mounts[0]["id"], "progress");
    assert_eq!(mounts[0]["source_id"], SOURCE);
    assert_eq!(mounts[0]["view_id"], "timeline");
    assert_eq!(mounts[0]["mounted_by"], ACTOR);
    // A revise replaces the one mount in place.
    call(&tx, cause, "c2", &mount("progress", "table"))?;
    let mounts = layout_mounts(&tx)?;
    assert_eq!(mounts.as_array().map(Vec::len), Some(1), "{mounts}");
    assert_eq!(mounts[0]["view_id"], "table");
    call(&tx, cause, "c3", &json!({"op":"retire","panel_id":"progress"}))?;
    assert_eq!(layout_mounts(&tx)?, json!([]));
    Ok(())
}

/// lane:roles (SYN-6428, V-S4). Guard: `arm_ended` at mount. When a mounted panel's Glyph
/// source ends, its owner wakes once on the end itself, keyed to the panel, without waiting a
/// stale window; retire clears the wake.
#[test]
fn a_mounted_panels_source_end_wakes_its_owner_to_retire_it() -> Result<()> {
    let mut journal = journal("ended")?;
    let cause = journal.cause;
    let tx = journal.db.transaction()?;
    assert_eq!(call(&tx, cause, "c1", &mount("progress", "timeline"))?["status"], "mounted");
    tx.commit()?;
    pass(&mut journal.db, 1_000)?;
    let tx = journal.db.transaction()?;
    crate::journal::append_test_fact(&tx, RUN, crate::glyph_bridge::EVENT_KIND, cause, json!({"source": SOURCE, "kind": "source.ended"}))?;
    tx.commit()?;
    pass(&mut journal.db, 1_001)?;
    let tx = journal.db.transaction()?;
    let woken = wakes_for(&tx, ACTOR)?;
    assert_eq!(woken.len(), 1, "the source end did not wake the panel's owner: {woken:?}");
    assert_eq!(woken[0]["key"], super::ended_wake_key("progress"));
    assert_eq!(call(&tx, cause, "c2", &json!({"op":"retire","panel_id":"progress"}))?["status"], "retired");
    let left: i64 = tx.query_row("SELECT count(*) FROM wakes WHERE run=?1 AND key=?2", params![RUN, super::ended_wake_key("progress")], |r| r.get(0))?;
    assert_eq!(left, 0, "retire left the ended wake behind");
    Ok(())
}

/// lane:roles. Guard: the `covered` check in `arm_ended`. An owner whose profile already
/// listens for this source's end (sa-vis-retire's `glyph:<source>/source.ended`) is woken once,
/// not twice.
#[test]
fn an_owner_already_listening_for_the_end_wakes_once() -> Result<()> {
    let mut journal = journal("ended-listening")?;
    let cause = journal.cause;
    let tx = journal.db.transaction()?;
    let condition = crate::wakes::Condition::Signal {
        source: crate::wakes::SignalSource::Glyph { stream: SOURCE.to_owned(), kind: Some(crate::glyph_bridge::Kind::SourceEnded) },
    };
    crate::wakes::register(&tx, RUN, ACTOR, "policy:glyph-end", &condition)?;
    assert_eq!(call(&tx, cause, "c1", &mount("progress", "timeline"))?["status"], "mounted");
    tx.commit()?;
    pass(&mut journal.db, 1_000)?;
    let tx = journal.db.transaction()?;
    crate::journal::append_test_fact(&tx, RUN, crate::glyph_bridge::EVENT_KIND, cause, json!({"source": SOURCE, "kind": "source.ended"}))?;
    tx.commit()?;
    pass(&mut journal.db, 1_001)?;
    let tx = journal.db.transaction()?;
    let woken = wakes_for(&tx, ACTOR)?;
    assert_eq!(woken.len(), 1, "one source end woke the owner more than once: {woken:?}");
    Ok(())
}

/// Guard (lane:hcread, gepa11 finding 3): a finished Hillclimb campaign's source stops changing
/// by design, so its stale monitor neither badges the panel nor wakes the owner.
#[test]
fn a_terminal_campaign_source_is_never_badged_stale() -> Result<()> {
    let mut journal = journal("terminal")?;
    let cause = journal.cause;
    let tx = journal.db.transaction()?;
    call(&tx, cause, "c1", &mount("progress", "timeline"))?;
    crate::journal::append_test_fact(&tx, RUN, "source.fact", cause, json!({
        "source": SOURCE, "plugin": "glyph", "id": "job-final", "kind": "state",
        "payload": {"run": "producer", "hillclimb": {"lifecycle": "completed"}}}))?;
    tx.commit()?;
    pass(&mut journal.db, 1_000)?;
    let stalled_at = 1_000 + i64::try_from(STALE_MS)?;
    pass(&mut journal.db, stalled_at)?;
    pass(&mut journal.db, stalled_at + 1)?;
    let tx = journal.db.transaction()?;
    assert!(facts(&tx, "panel.stale")?.is_empty(), "a terminal campaign source was badged stale");
    Ok(())
}
