//! 02B (qra7): every function call of a step gets exactly one `tool.started` and one
//! `tool.finished`, whatever the tool, so reopened history counts what the live client counted.

use super::*;

const SUMMARIZE_SOURCE: &str = r#"{"call_id":"call_a","name":"glyph_summarize","arguments":"{\"source\":\"job-5d4b\"}"}"#;
const READ_CONTRACT: &str = r#"{"call_id":"call_b","name":"read_file","arguments":"{\"json_index\":null,\"limit\":null,\"offset\":null,\"path\":\"contract.md\"}"}"#;
const READ_IMPORT: &str = r#"{"call_id":"call_c","name":"read_file","arguments":"{\"json_index\":null,\"limit\":null,\"offset\":null,\"path\":\"import.json\"}"}"#;
const PANEL: &str = r#"{"call_id":"call_d","name":"panel_update","arguments":"{\"op\":\"mount\",\"panel_id\":\"p\"}"}"#;
const SUMMARIZE_FACT: &str = r#"{"call_id":"call_e","name":"glyph_summarize","arguments":"{\"fact_seq\":30}"}"#;

#[tokio::test]
async fn every_call_in_a_turn_has_one_started_and_one_finished_row() -> Result<()> {
    let journal = journal("tool-rows")?;
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"hi"}"#.to_owned())?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let script = vec![SUMMARIZE_SOURCE, READ_CONTRACT, READ_IMPORT, PANEL, SUMMARIZE_FACT];
    let mut adapter = FakeAdapter { script, requests: Vec::new() };
    let outcome = drive(&journal.db, &registry, &turn(&journal, &user), &mut adapter).await?;
    assert!(matches!(outcome, StepLoopOutcome::Finished(_)));
    locked(&journal.db, |db| {
        let calls: i64 = db.query_row(
            "SELECT count(*) FROM events e JOIN fact_metadata m USING(run,seq), json_each(e.payload,'$.function_calls')
              WHERE e.run=?1 AND m.turn=?2 AND e.kind='step.answered'", [RUN, TURN], |row| row.get(0))?;
        let rows = |kind: &str| -> Result<Vec<(String, String, Option<String>)>> {
            Ok(db.prepare(
                "SELECT json_extract(e.payload,'$.tool_id'),json_extract(e.payload,'$.kind')||' '||json_extract(e.payload,'$.target'),
                        json_extract(e.payload,'$.outcome')
                   FROM events e JOIN fact_metadata m USING(run,seq) WHERE e.run=?1 AND m.turn=?2 AND e.kind=?3 ORDER BY e.seq")?
                .query_map(rusqlite::params![RUN, TURN, kind], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)))?
                .collect::<rusqlite::Result<_>>()?)
        };
        let started = rows("tool.started")?;
        let finished = rows("tool.finished")?;
        assert_eq!(calls, 5);
        assert_eq!(started.len() as i64, calls, "{started:?}");
        assert_eq!(finished.len() as i64, calls, "{finished:?}");
        let ids: Vec<&str> = started.iter().map(|(id, _, _)| id.as_str()).collect();
        assert_eq!(ids, ["call_a", "call_b", "call_c", "call_d", "call_e"]);
        let shown: Vec<&str> = started.iter().map(|(_, shown, _)| shown.as_str()).collect();
        assert_eq!(shown, [
            "read glyph_summarize job-5d4b", "read read_file", "read read_file",
            "agent panel_update", "read glyph_summarize fact 30",
        ]);
        assert!(finished.iter().all(|(_, _, outcome)| outcome.is_some()), "{finished:?}");
        Ok(())
    })
}
