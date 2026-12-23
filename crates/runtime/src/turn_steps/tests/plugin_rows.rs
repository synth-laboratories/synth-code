//! qfv43: plugin bridge calls get the same tool rows as every other tool.

use super::*;

#[test]
fn plugin_calls_record_tool_started_and_finished() -> Result<()> {
    let mut journal = journal("plugin-rows")?;
    let tx = journal.db.transaction()?;
    let calls = vec![
        StepCall {
            call_id: "c1".to_owned(),
            name: crate::core_plugin::DISCOVER.to_owned(),
            arguments: r#"{"query":"invoice duplicates"}"#.to_owned(),
        },
        StepCall { call_id: "c2".to_owned(), name: crate::core_plugin::READ.to_owned(), arguments: "{}".to_owned() },
    ];
    answer(&tx, journal.cause, 0, &calls)?;
    record_workspace_tools_started(&tx, &key(0), "inkling-2-mini", "core", journal.cause, &calls)?;
    record_call_settled(&tx, &key(0), "c1", r#"{"status":"complete","output":{"tools":[]}}"#)?;
    record_call_settled(&tx, &key(0), "c2", r#"{"status":"refused","code":"plugin_grant_revoked"}"#)?;
    let rows: Vec<(String, String, String, Option<String>)> = {
        let mut stmt = tx.prepare(
            "SELECT kind, json_extract(payload,'$.tool_id'), json_extract(payload,'$.target'),
                    json_extract(payload,'$.outcome')
             FROM events WHERE run=? AND kind IN ('tool.started','tool.finished') ORDER BY seq",
        )?;
        stmt.query_map([RUN], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?)))?
            .collect::<rusqlite::Result<Vec<_>>>()?
    };
    let started = |id: &str, target: &str| ("tool.started".to_owned(), id.to_owned(), target.to_owned(), None);
    let finished = |id: &str, target: &str, outcome: &str| {
        ("tool.finished".to_owned(), id.to_owned(), target.to_owned(), Some(outcome.to_owned()))
    };
    assert_eq!(rows, vec![
        started("c1", "discover invoice duplicates"),
        started("c2", "plugin_read"),
        finished("c1", "discover invoice duplicates", "completed"),
        finished("c2", "plugin_read", "failed"),
    ]);
    Ok(())
}
