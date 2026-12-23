use anyhow::{Context, Result};
use rusqlite::{Connection, Transaction};
use serde::Serialize;
use serde_json::json;
use std::collections::BTreeMap;

use super::{append_explicit, append_test_fact, initialize};
use crate::history_contract::{Block, HistoryChange, TranscriptRow};
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};

const RUN: &str = "history-check";
const TURN: &str = "turn-check";

fn start(db: &mut Connection) -> Result<()> {
    let tx = db.transaction()?;
    tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
    tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
    append_test_fact(&tx, RUN, "run.started", 0, json!({}))?;
    tx.commit()?;
    Ok(())
}

fn fact(tx: &Transaction<'_>, kind: &str, payload: impl Serialize) -> Result<u64> {
    let seq = append_explicit(
        tx,
        RUN,
        kind,
        1,
        payload,
        FactMetadata {
            actor: ActorRef::Provider("inkling-2-mini"),
            subject: SubjectId::Turn(TURN),
            cause: CauseRef::Turn(TURN),
            turn: Some(TURN),
            kind_version: 1,
        },
    )?;
    Ok(u64::try_from(seq)?)
}

#[test]
fn history_snapshot_matches_change_sets_in_anchor_order() -> Result<()> {
    let mut db = initialize(Connection::open_in_memory()?)?;
    start(&mut db)?;
    let tx = db.transaction()?;
    let blob = crate::blobs::put(&tx, RUN, b"attached text")?;
    fact(
        &tx,
        "input.received",
        json!({
            "id":"input", "target":"core", "parts":[{"type":"text","text":"question"},
            {"type":"blob","sha256":blob.sha256,"bytes":blob.bytes}]
        }),
    )?;
    fact(&tx, "turn.reserved", json!({"role":"core"}))?;
    let tool = fact(
        &tx,
        "tool.started",
        json!({
            "tool_id":"tool", "kind":"command", "target":"ls", "actions":[]
        }),
    )?;
    let open = crate::history::snapshot(&tx, RUN, None, None)?;
    assert_eq!(open.active_turns.len(), 1);
    assert_eq!(open.open_tools.len(), 1);
    assert_eq!(open.open_tools[0].seq, tool);
    let message = fact(
        &tx,
        "message.completed",
        json!({
            "message_id":"msg", "index":0, "phase":"final", "role":"core",
            "text_ref":blob, "stream_final":true
        }),
    )?;
    fact(
        &tx,
        "tool.finished",
        json!({"tool_id":"tool", "outcome":"completed"}),
    )?;
    let finish = fact(
        &tx,
        "turn.finished",
        json!({"outcome":{"kind":"completed"}}),
    )?;
    tx.commit()?;

    let cold = crate::history::snapshot(&db, RUN, None, None)?;
    let warm_page = crate::stream::page(&db, RUN, open.cursor, 50)?.into_wire()?;
    let mut warm = open
        .transcript
        .into_iter()
        .map(|row| (row.seq, row))
        .collect::<BTreeMap<_, _>>();
    for event in warm_page["events"]
        .as_array()
        .context("history event array")?
    {
        let change: HistoryChange = serde_json::from_value(event["history_change"].clone())?;
        if let Some(row) = change.upsert {
            warm.insert(row.seq, row);
        }
    }
    assert_eq!(cold.cursor, finish);
    assert!(cold.active_turns.is_empty());
    assert!(cold.open_tools.is_empty());
    assert_eq!(
        cold.transcript,
        warm.into_values().collect::<Vec<TranscriptRow>>()
    );
    assert_eq!(cold.transcript[1].seq, tool);
    assert_eq!(cold.transcript[2].seq, message);
    assert!(matches!(
        &cold.transcript[2].block,
        Block::Message {
            text: None,
            text_ref: Some(_),
            ..
        }
    ));
    let archived = crate::history::snapshot(&db, RUN, Some(open.cursor), None)?;
    assert_eq!(archived.open_tools.len(), 1);
    assert!(matches!(
        &archived.open_tools[0].block,
        Block::Tool { finish: None, .. }
    ));
    assert!(crate::history::snapshot(&db, RUN, Some(finish + 1), None).is_err());
    Ok(())
}

#[test]
fn history_snapshot_uses_a_bounded_display_window_and_preserves_old_open_tool() -> Result<()> {
    let mut db = initialize(Connection::open_in_memory()?)?;
    start(&mut db)?;
    let tx = db.transaction()?;
    let tool = fact(
        &tx,
        "tool.started",
        json!({
            "tool_id":"open", "kind":"command", "target":"test", "actions":[]
        }),
    )?;
    for index in 0..110 {
        fact(
            &tx,
            "input.received",
            json!({
                "id":format!("input-{index}"), "target":"core",
                "parts":[{"type":"text","text":"message"}]
            }),
        )?;
        append_test_fact(
            &tx,
            RUN,
            "research.observation",
            1,
            json!({"omitted":index}),
        )?;
    }
    tx.commit()?;
    let newest = crate::history::snapshot(&db, RUN, None, None)?;
    assert_eq!(newest.cursor, 222);
    assert_eq!(newest.rows.len(), 100);
    assert_eq!(newest.open_tools[0].seq, tool);
    assert!(newest.rows.iter().all(|row| row.kind == "input.received"));
    let older = crate::history::snapshot(&db, RUN, Some(newest.cursor), newest.before)?;
    assert_eq!(older.rows.len(), 12);
    assert_eq!(older.rows[0].seq, 1);
    assert!(older.before.is_none());
    assert!(older.rows[11].seq < newest.rows[0].seq);
    Ok(())
}

#[test]
fn conversation_seek_reaches_a_side_message_across_idle_wakes() -> Result<()> {
    let mut db = initialize(Connection::open_in_memory()?)?;
    start(&mut db)?;
    let tx = db.transaction()?;
    let payload = json!({"from":"Trial","to":"manager","mode":"queue","summary":"Hold."});
    let delivered = fact(&tx, "agent.message", &payload)?;
    for _ in 0..250 {
        fact(&tx, "wake.fired", json!({"role":"manager"}))?;
    }
    let newer = fact(&tx, "agent.message", &payload)?;
    tx.commit()?;
    let at = Some(newer - 1);
    let page = crate::history::reply(&db, RUN, at, None)?.into_wire()?;
    assert_eq!(page["previous_display_anchor"], delivered);
    let past = crate::history::reply(&db, RUN, at, Some(delivered + 1))?.into_wire()?;
    assert!(past["previous_display_anchor"].is_null());
    assert_eq!(past["history"]["transcript"], json!([]));
    Ok(())
}

#[test]
fn conversation_seek_preserves_event_pages_and_pinned_cursor() -> Result<()> {
    let mut db = initialize(Connection::open_in_memory()?)?;
    start(&mut db)?;
    let tx = db.transaction()?;
    let question = fact(
        &tx,
        "input.received",
        json!({"id":"first","target":"core","parts":[{"type":"text","text":"Why?"}]}),
    )?;
    for _ in 0..250 {
        fact(&tx, "wake.fired", json!({"role":"manager"}))?;
    }
    let latest = fact(
        &tx,
        "input.received",
        json!({"id":"next","target":"core","parts":[{"type":"text","text":"More?"}]}),
    )?;
    tx.commit()?;
    let at = Some(latest - 1);
    let page = crate::history::reply(&db, RUN, at, None)?.into_wire()?;
    assert_eq!(page["previous_display_anchor"], question);
    assert_eq!(page["history"]["transcript"], json!([]));
    assert_eq!(page["history"]["before"], latest - 100);
    let raw = crate::history::snapshot(&db, RUN, at, Some(latest - 100))?;
    assert_eq!(raw.rows.len(), 100);
    let earlier = crate::history::reply(&db, RUN, at, Some(question + 1))?.into_wire()?;
    assert!(earlier["previous_display_anchor"].is_null());
    assert_eq!(earlier["history"]["transcript"][0]["seq"], question);
    Ok(())
}

#[test]
fn history_displays_queued_and_applied_settings() -> Result<()> {
    use crate::settings_boundary::{SETTINGS_APPLIED, SETTINGS_QUEUED};
    let mut db = initialize(Connection::open_in_memory()?)?;
    start(&mut db)?;
    let tx = db.transaction()?;
    // Legacy runs queued changes behind a provider-side thread; history still shows them.
    let (role, provider, model, effort) = ("core", "inkling-2-mini", Some("inkling-2-mini"), None::<&str>);
    let queued = fact(
        &tx,
        SETTINGS_QUEUED,
        json!({"role":role,"provider":provider,"model":model,"effort":effort,"boundary":"compaction"}),
    )?;
    let applied = fact(
        &tx,
        SETTINGS_APPLIED,
        json!({
            "role":role,"provider":provider,"model":model,"effort":effort,"boundary":"compaction",
            "queued_seq":i64::try_from(queued)?,"applied_at_seq":i64::try_from(queued)? + 1,
        }),
    )?;
    tx.commit()?;
    let snapshot = crate::history::snapshot(&db, RUN, None, None)?;
    for (seq, kind) in [(queued, SETTINGS_QUEUED), (applied, SETTINGS_APPLIED)] {
        let row = snapshot
            .rows
            .iter()
            .find(|row| row.seq == seq)
            .with_context(|| format!("{kind} is a display fact"))?;
        assert_eq!(row.kind, kind);
    }
    Ok(())
}

#[test]
fn history_displays_context_compaction() -> Result<()> {
    let mut db = initialize(Connection::open_in_memory()?)?;
    start(&mut db)?;
    let tx = db.transaction()?;
    let seq = fact(
        &tx,
        crate::compaction::CONTEXT_COMPACTED,
        json!({"role":"core", "estimated_tokens_before":900, "estimated_tokens_after":40}),
    )?;
    tx.commit()?;
    let snapshot = crate::history::snapshot(&db, RUN, None, None)?;
    let row = snapshot
        .rows
        .iter()
        .find(|row| row.seq == seq)
        .context("context.compacted is a display fact")?;
    assert_eq!(row.kind, crate::compaction::CONTEXT_COMPACTED);
    Ok(())
}

#[test]
fn history_invalid_fact_rolls_back_projection_and_journal_together() -> Result<()> {
    let mut db = initialize(Connection::open_in_memory()?)?;
    start(&mut db)?;
    {
        let tx = db.transaction()?;
        fact(
            &tx,
            "input.received",
            json!({"id":"i","target":"core","parts":[]}),
        )?;
        let unpaired = fact(
            &tx,
            "tool.finished",
            json!({"tool_id":"absent","outcome":"completed"}),
        );
        assert!(
            unpaired.is_err(),
            "An absent tool start must refuse settlement"
        );
    }
    let after = crate::history::snapshot(&db, RUN, None, None)?;
    assert_eq!(after.cursor, 1);
    assert!(after.transcript.is_empty());
    Ok(())
}

#[test]
fn history_schema_export_fixture() -> Result<()> {
    let schema = crate::history_contract::schema_json()?;
    println!("HISTORY_SCHEMA={}", serde_json::to_string(&schema)?);
    Ok(())
}

#[cfg(not(feature = "public-edition"))]
#[test]
fn history_build_authority_checks_run_revision_and_owner_monitor_custody() -> Result<()> {
    let mut db = initialize(Connection::open_in_memory()?)?;
    start(&mut db)?;
    let tx = db.transaction()?;
    let append_fact = |kind, cause, turn, payload| {
        append_explicit(
            &tx,
            RUN,
            kind,
            cause,
            payload,
            FactMetadata {
                actor: ActorRef::Engine,
                subject: SubjectId::Turn(turn),
                cause: CauseRef::Turn(turn),
                turn: Some(turn),
                kind_version: 1,
            },
        )
    };
    let origin = append_fact(
        "turn.reserved",
        1,
        "origin",
        json!({
            "role":"core","profile":"revision","workspace_write":true
        }),
    )?;
    let tool = append_fact(
        "tool.started",
        origin,
        "origin",
        json!({
            "tool_id":"monitor-tool","kind":"agent","target":"synth_agents/set_workflow_status","actions":[]
        }),
    )?;
    let panel = append_fact(
        "agent.panel_requested",
        tool,
        "origin",
        json!({
            "tool_id":"monitor-tool","panel":"monitor","status":{"wake_on_settled":true,"watch":["watched"]}
        }),
    )?;
    let closed = append_fact(
        "node.closed",
        origin,
        "origin",
        json!({
            "node":"watched","status":"completed"
        }),
    )?;
    let wake = append_fact(
        "wake.scheduled",
        closed,
        "origin",
        json!({"origin":"monitor","monitor_seq":panel,"wake_id":"node-monitor-test"}),
    )?;
    append_fact(
        "turn.reserved",
        wake,
        TURN,
        json!({"role":"core","profile":"revision"}),
    )?;
    tx.execute(
        "INSERT INTO jobs VALUES(?,?,1,'revision','inkling-2-mini','running')",
        [RUN, TURN],
    )?;

    let check = |run, revision| {
        crate::history_authority::build_wake(&tx, run, TURN, revision)?.into_wire()
    };
    assert_eq!(check(RUN, "revision")?["authorized"], true);
    assert_eq!(check(RUN, "different")?["authorized"], false);
    assert_eq!(check("another-run", "revision")?["authorized"], false);
    tx.execute(
        "UPDATE jobs SET phase='complete' WHERE run=? AND id=?",
        [RUN, TURN],
    )?;
    assert_eq!(check(RUN, "revision")?["authorized"], false);
    tx.execute(
        "UPDATE jobs SET phase='running' WHERE run=? AND id=?",
        [RUN, TURN],
    )?;
    tx.execute(
        "UPDATE events SET payload=json_set(payload,'$.workspace_write',0) WHERE run=? AND seq=?",
        rusqlite::params![RUN, origin],
    )?;
    assert_eq!(check(RUN, "revision")?["authorized"], false);
    Ok(())
}

#[test]
fn history_snapshot_bounds_cold_blob_hydration() -> Result<()> {
    let mut db = initialize(Connection::open_in_memory()?)?;
    start(&mut db)?;
    let tx = db.transaction()?;
    let body = vec![b'a'; 1_048_576];
    let reference = crate::blobs::put(&tx, RUN, &body)?;
    for index in 0..6 {
        fact(
            &tx,
            "message.completed",
            json!({
                "message_id":format!("message-{index}"), "index":index, "phase":"final",
                "role":"core", "text_ref":reference, "stream_final":true
            }),
        )?;
    }
    tx.commit()?;
    let first = crate::history::snapshot(&db, RUN, None, None)?;
    assert_eq!(first.transcript.len(), 4);
    assert_eq!(first.before, Some(4));
    let older = crate::history::snapshot(&db, RUN, Some(first.cursor), first.before)?;
    assert_eq!(older.transcript.len(), 2);
    assert!(older.before.is_none());
    Ok(())
}

#[test]
fn duplicate_provider_tool_finish_is_refused_by_the_pure_lifecycle() -> Result<()> {
    use engine_core::lifecycle::{EntityKind, LifecycleError};

    let mut db = initialize(Connection::open_in_memory()?)?;
    start(&mut db)?;
    let started = json!({
        "kind": "tool.started", "tool_id": "patch", "tool_kind": "patch",
        "target": "patch target", "actions": []
    });
    let mut finished = started.clone();
    finished["kind"] = json!("tool.finished");
    finished["outcome"] = json!("completed");
    fn fact(frame: &impl serde::Serialize) -> Result<crate::turn_facts::AdapterFact> {
        match crate::turn_facts::PulseUpdate::decode(frame) {
            Ok(crate::turn_facts::PulseUpdate::Fact(fact)) => Ok(fact),
            other => Err(anyhow::anyhow!("expected adapter fact, got {other:?}")),
        }
    }
    let (started, finished_again, finished) = (fact(&started)?, fact(&finished)?, fact(&finished)?);
    {
        let tx = db.transaction()?;
        let facts = crate::turn_facts::TurnFacts {
            tx: &tx,
            run: RUN,
            turn: TURN,
            reservation: 1,
            provider: "inkling-2-mini",
            role: "core",
        };
        facts.adapter_update(started)?;
        facts.adapter_update(finished_again)?;
        tx.commit()?;
    }
    {
        let tx = db.transaction()?;
        let facts = crate::turn_facts::TurnFacts {
            tx: &tx,
            run: RUN,
            turn: TURN,
            reservation: 1,
            provider: "inkling-2-mini",
            role: "core",
        };
        let result = facts.adapter_update(finished);
        assert!(matches!(
            result.err().and_then(|err| err.downcast::<LifecycleError>().ok()),
            Some(LifecycleError::Transition(error))
                if error.entity == EntityKind::Tool && error.from == "finished"
        ));
        tx.rollback()?;
    }
    let count: u64 = db.query_row(
        "SELECT count(*) FROM events WHERE run=? AND kind='tool.finished'",
        [RUN],
        |row| row.get(0),
    )?;
    assert_eq!(count, 1);
    Ok(())
}

#[test]
fn history_snapshot_pages_64_large_anchored_tool_outcomes_with_approvals() -> Result<()> {
    const RESPONSE_BYTES: usize = 2_000_000;
    const TOOL_COUNT: usize = 64;
    let mut db = initialize(Connection::open_in_memory()?)?;
    start(&mut db)?;
    let tx = db.transaction()?;
    fact(&tx, "turn.reserved", json!({"role":"core"}))?;
    let actions = json!([{"adapter":{"format":["opaque",2]}}, null]);
    let mut expected = BTreeMap::new();
    for index in 0..TOOL_COUNT {
        let identity = format!("tool-{index}");
        let anchor = fact(
            &tx,
            "tool.started",
            json!({
                "tool_id":identity, "kind":"command", "target":"tool", "actions":actions
            }),
        )?;
        expected.insert(anchor, identity);
    }
    let path = "\"\\\u{0001}🧪".repeat(4096);
    for identity in expected.values() {
        fact(
            &tx,
            "tool.finished",
            json!({
                "tool_id":identity, "outcome":"completed", "touched":[{"path":path}]
            }),
        )?;
    }
    for request in 0..8 {
        fact(
            &tx,
            "approval.requested",
            json!({
                "id":TURN, "request":request, "method":"permissions/request",
                "params":{"context":"🧪".repeat(1024)}
            }),
        )?;
    }
    tx.commit()?;

    let mut at = None;
    let mut before = None;
    let mut observed = BTreeMap::new();
    let mut previous_row = u64::MAX;
    let mut complete = false;
    for _ in 0..=2 * TOOL_COUNT {
        let payload = crate::history::reply(&db, RUN, at, before)?.into_wire()?;
        let frame = json!({"ok":true,"result":payload,"type":"reply","id":u64::MAX});
        assert!(serde_json::to_vec(&frame)?.len() < RESPONSE_BYTES);
        let history = &frame["result"]["history"];
        assert_eq!(history["transcript"], frame["result"]["transcript"]);
        assert_eq!(
            history["approvals"].as_array().context("approvals")?.len(),
            8
        );
        assert_eq!(
            history["active_turns"]
                .as_array()
                .context("active turns")?
                .len(),
            1
        );
        let cursor = history["cursor"].as_u64().context("history cursor")?;
        assert_eq!(*at.get_or_insert(cursor), cursor);
        let rows = history["rows"].as_array().context("history rows")?;
        for row in rows.iter().rev() {
            let sequence = row["seq"].as_u64().context("history row sequence")?;
            assert!(sequence < previous_row);
            previous_row = sequence;
        }
        for block in history["transcript"].as_array().context("transcript")? {
            let anchor = block["seq"].as_u64().context("tool anchor")?;
            assert!(
                rows.iter()
                    .any(|row| row["seq"] == anchor && row["kind"] == "tool.started")
            );
            assert_eq!(block["actions"], actions);
            assert_eq!(block["finish"]["touched"][0]["path"], path);
            let identity = block["tool_id"].as_str().context("tool id")?;
            assert!(observed.insert(anchor, identity.to_owned()).is_none());
        }
        before = history["before"].as_u64();
        if let Some(before) = before {
            assert_eq!(before, previous_row);
        } else {
            complete = true;
            break;
        }
    }
    assert!(
        complete,
        "History pagination must reach the beginning within the fixture budget"
    );
    assert_eq!(observed, expected);
    Ok(())
}

#[test]
fn typed_journal_payload_keeps_canonical_bytes_and_explicit_metadata() -> Result<()> {
    #[derive(serde::Serialize)]
    struct Payload<'a> {
        z: &'a str,
        detail: Nested<'a>,
        operation: &'a str,
    }

    #[derive(serde::Serialize)]
    struct Nested<'a> {
        z: &'a str,
        a: u64,
    }

    let mut db = initialize(Connection::open_in_memory()?)?;
    start(&mut db)?;
    let tx = db.transaction()?;
    let seq = append_explicit(
        &tx,
        RUN,
        "fixture.preserved",
        1,
        Payload {
            z: "last",
            detail: Nested { z: "nested", a: 1 },
            operation: "typed-operation",
        },
        FactMetadata {
            actor: ActorRef::Owner,
            cause: CauseRef::Input("typed-operation"),
            subject: SubjectId::Input("typed-operation"),
            turn: Some(TURN),
            kind_version: 1,
        },
    )?;
    let raw: String = tx.query_row(
        "SELECT payload FROM events WHERE run=? AND seq=?",
        rusqlite::params![RUN, seq],
        |row| row.get(0),
    )?;
    assert_eq!(
        raw,
        r#"{"detail":{"a":1,"z":"nested"},"operation":"typed-operation","z":"last"}"#
    );
    let page = crate::stream::page(&tx, RUN, 1, 20)?.into_wire()?;
    let event = &page["events"][0];
    assert_eq!(event["operation"], "typed-operation");
    assert_eq!(event["actor_ref"], json!({"kind":"owner"}));
    assert_eq!(
        event["cause_ref"],
        json!({"kind":"input","id":"typed-operation"})
    );
    assert_eq!(
        event["subject"],
        json!({"kind":"input","id":"typed-operation"})
    );
    assert_eq!(event["turn"], TURN);
    Ok(())
}

#[test]
fn pulse_updates_decode_into_the_closed_union_and_refuse_unknown_kinds() {
    use crate::turn_facts::{PulseRefusal, PulseUpdate};

    let steer = PulseUpdate::decode(&json!({"steer": "op-1", "accepted": true}));
    assert!(matches!(
        steer,
        Ok(PulseUpdate::Steering(ack)) if ack.operation == "op-1" && ack.accepted
    ));
    let approval = PulseUpdate::decode(&json!({"approval": {
        "request": 7, "method": "item/tool/requestUserInput", "params": {},
        "params_bytes": 2, "supported": true
    }}));
    assert!(matches!(approval, Ok(PulseUpdate::Approval(pulse)) if pulse.approval.request == 7));
    let summary = PulseUpdate::decode(&json!({
        "kind": "reasoning.summary", "item": "r1", "text": "why"
    }));
    assert!(matches!(summary, Ok(PulseUpdate::Fact(_))));
    for unknown in [
        json!({"kind": "tool.exploded", "tool_id": "t"}),
        json!({"steer": "op-1", "accepted": true, "extra": 1}),
        json!({"approval": {"request": 7}}),
    ] {
        assert!(
            matches!(PulseUpdate::decode(&unknown), Err(PulseRefusal::Unknown(_))),
            "{unknown}"
        );
    }
}

/// SYN-6706: a side agent's bare `ok` settles as a quiet `side.outcome`, never a chat message.
#[test]
fn side_turn_quiet_ok_records_quiet_outcome_and_no_message() -> Result<()> {
    use crate::adapter_frames::{Message, MessagePhase};
    let mut db = initialize(Connection::open_in_memory()?)?;
    start(&mut db)?;
    let tx = db.transaction()?;
    let reply = |id: &str, text: &str| Message {
        message_id: id.into(),
        index: 0,
        phase: MessagePhase::Final,
        text: text.into(),
        stream_final: true,
    };
    let facts = |role| crate::turn_facts::TurnFacts {
        tx: &tx,
        run: RUN,
        turn: TURN,
        reservation: 1,
        provider: "inkling-2-mini",
        role,
    };
    let manager = facts("manager");
    for (id, text) in [("quiet", "ok"), ("quiet-dot", " ok.\n"), ("quiet-upper", "OK")] {
        manager.message(&reply(id, text))?;
        manager.message(&reply(id, text))?;
    }
    manager.message(&reply("loud", "ok, I steered the core toward the failing test"))?;
    facts("core").message(&reply("core-ok", "ok"))?;
    let kinds = |kind: &str| -> Result<Vec<String>> {
        let mut statement = tx.prepare(
            "SELECT json_extract(payload,'$.message_id') FROM events WHERE run=? AND kind=? ORDER BY seq",
        )?;
        let ids = statement
            .query_map([RUN, kind], |row| row.get::<_, String>(0))?
            .collect::<Result<Vec<_>, _>>()?;
        Ok(ids)
    };
    assert_eq!(kinds("side.outcome")?, ["quiet", "quiet-dot", "quiet-upper"]);
    assert_eq!(kinds("message.completed")?, ["loud", "core-ok"]);
    let outcome: (String, String, String) = tx.query_row(
        "SELECT json_extract(payload,'$.outcome'),json_extract(payload,'$.role'),
                json_extract(payload,'$.turn')
         FROM events WHERE run=? AND kind='side.outcome' ORDER BY seq LIMIT 1",
        [RUN],
        |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
    )?;
    assert_eq!(outcome, ("quiet".into(), "manager".into(), TURN.into()));
    let snapshot = crate::history::snapshot(&tx, RUN, None, None)?;
    let rendered = serde_json::to_string(&snapshot)?;
    assert!(!rendered.contains("\"quiet\""), "quiet outcome leaked into history: {rendered}");
    Ok(())
}

/// SYN-6706: a side reply after the turn's own steer is an `acted` recap, not chat; a side
/// reply in a turn without a steer stays a chat message.
#[test]
fn side_turn_recap_after_steer_records_acted_outcome_and_no_message() -> Result<()> {
    use crate::adapter_frames::{Message, MessagePhase};
    use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
    let mut db = initialize(Connection::open_in_memory()?)?;
    start(&mut db)?;
    let tx = db.transaction()?;
    let reply = |id: &str, text: &str| Message {
        message_id: id.into(),
        index: 0,
        phase: MessagePhase::Final,
        text: text.into(),
        stream_final: true,
    };
    let facts = |turn| crate::turn_facts::TurnFacts {
        tx: &tx,
        run: RUN,
        turn,
        reservation: 1,
        provider: "inkling-2-mini",
        role: "manager",
    };
    let recap = "Steered Core to check the baseline runner (seq 46, 59, 70).";
    let content = "Core's eval is stale; rerun it before the next edit.";
    facts("unsteered").message(&reply("content", content))?;
    facts(TURN).message(&reply("before-steer", content))?;
    crate::journal::append_explicit(
        &tx,
        RUN,
        "agent.message",
        1,
        json!({"from": "manager", "to": "core", "mode": "queue", "summary": "check the runner"}),
        FactMetadata {
            actor: ActorRef::Agent("manager"),
            cause: CauseRef::Turn(TURN),
            subject: SubjectId::Node("core"),
            turn: Some(TURN),
            kind_version: 1,
        },
    )?;
    facts(TURN).message(&reply("recap", recap))?;
    facts(TURN).message(&reply("recap", recap))?;
    facts(TURN).message(&reply("before-steer", content))?;
    let ids = |kind: &str| -> Result<Vec<String>> {
        let mut statement = tx.prepare(
            "SELECT json_extract(payload,'$.message_id') FROM events WHERE run=? AND kind=? ORDER BY seq",
        )?;
        let ids = statement
            .query_map([RUN, kind], |row| row.get::<_, String>(0))?
            .collect::<Result<Vec<_>, _>>()?;
        Ok(ids)
    };
    assert_eq!(ids("side.outcome")?, ["recap"]);
    assert_eq!(ids("message.completed")?, ["content", "before-steer"], "a replay stays chat");
    let outcome: (String, String) = tx.query_row(
        "SELECT json_extract(payload,'$.outcome'),json_extract(payload,'$.recap.text')
         FROM events WHERE run=? AND kind='side.outcome'",
        [RUN],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    assert_eq!(outcome, ("acted".into(), recap.into()));
    let rendered = serde_json::to_string(&crate::history::snapshot(&tx, RUN, None, None)?)?;
    assert!(!rendered.contains("Steered Core"), "acted recap leaked into history: {rendered}");
    Ok(())
}
