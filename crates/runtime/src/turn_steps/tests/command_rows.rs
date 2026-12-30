//! A command call that ran is `completed` whatever the command did, so its row says how the
//! command ended: `exit 2` must not read like a success, also in stored history.

use super::*;

type Row = (String, String, Option<i64>, Option<i64>, String);

#[test]
fn a_command_row_carries_how_its_command_ended() -> Result<()> {
    let mut journal = journal("command-rows")?;
    let tx = journal.db.transaction()?;
    let output = |result: &str| format!(r#"{{"status":"complete","output":{{"status":"started","result":{result}}}}}"#);
    let ended = [
        ("ok", output(r#"{"state":"done","exit_status":0,"signal":null,"duration_ms":21,"ending":"completed"}"#)),
        ("bad", output(r#"{"state":"failed","exit_status":2,"signal":null,"duration_ms":40,"ending":"completed"}"#)),
        ("slow", output(r#"{"state":"timeout","exit_status":-15,"signal":15,"duration_ms":60000,"ending":"timeout"}"#)),
        ("open", output(r#"{"state":"running","exit_status":null,"signal":null,"duration_ms":null,"ending":null}"#)),
        ("bare", r#"{"status":"complete","output":{"status":"started"}}"#.to_owned()),
    ];
    let calls: Vec<StepCall> = ended.iter().map(|(id, _)| call(id, "command_run")).collect();
    answer(&tx, journal.cause, 0, &calls)?;
    record_workspace_tools_started(&tx, &key(0), "inkling-2-mini", "core", journal.cause, &calls)?;
    for (id, output) in &ended {
        record_call_settled(&tx, &key(0), id, output)?;
    }
    let rows: Vec<Row> = tx
        .prepare(
            "SELECT json_extract(payload,'$.tool_id'),json_extract(payload,'$.outcome'),
                    json_extract(payload,'$.exit_code'),json_extract(payload,'$.duration_ms'),
                    json_extract(payload,'$.preview[0]')
             FROM events WHERE run=? AND kind='tool.finished' ORDER BY seq",
        )?
        .query_map([RUN], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?, row.get(4)?)))?
        .collect::<rusqlite::Result<_>>()?;
    let row = |id: &str, outcome: &str, exit, took, preview: &str| -> Row {
        (id.to_owned(), outcome.to_owned(), exit, took, preview.to_owned())
    };
    assert_eq!(rows, vec![
        row("ok", "completed", Some(0), Some(21), "Workspace call completed"),
        row("bad", "completed", Some(2), Some(40), "Workspace call completed"),
        row("slow", "failed", Some(-15), Some(60000), "Command timed out"),
        row("open", "completed", None, None, "Workspace call completed"),
        row("bare", "completed", None, None, "Workspace call completed"),
    ]);
    Ok(())
}
