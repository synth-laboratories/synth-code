//! Verifies grouping selectors against native evidence from the selected Core turn.

use crate::domain_refusal::DomainRefusalCode as Code;
use anyhow::{Result, ensure};
use engine_core::view_state::{ActivityGroup, Layout, ToolId};
use rusqlite::{Connection, OptionalExtension, params};

pub(super) const SCHEMA: &str = "
CREATE INDEX IF NOT EXISTS surface_fact_turn_seq ON fact_metadata(run,turn,seq);";

// Source facts provide identity, lifecycle and file-change authority. Tool
// target, pathname and rendered transcript text do not participate in eligibility.
const ELIGIBLE: &str = "
SELECT json_extract(finished.payload,'$.tool_id')
FROM fact_metadata ff
JOIN events finished ON finished.run=ff.run AND finished.seq=ff.seq
JOIN turns t ON t.run=ff.run AND t.id=ff.turn AND t.role='core'
WHERE ff.run=?1 AND ff.turn=?2 AND finished.kind='tool.finished'
AND json_extract(ff.actor,'$.kind')='provider'
AND (?3 IS NULL OR json_extract(finished.payload,'$.tool_id')=?3)
AND json_extract(finished.payload,'$.kind') IN ('command','read','search','list')
AND json_extract(finished.payload,'$.outcome')='completed'
AND json_extract(finished.payload,'$.inferred') IS 0
AND (json_extract(finished.payload,'$.exit_code') IS 0
    OR (json_extract(finished.payload,'$.kind')!='command' AND json_type(finished.payload,'$.exit_code') IS NULL))
AND json_type(finished.payload,'$.touched')='array'
AND json_array_length(finished.payload,'$.touched')=0
AND json_extract(finished.payload,'$.pin') IS NULL
AND json_extract(finished.payload,'$.receipt.pin') IS NULL
AND json_extract(finished.payload,'$.receipt.result.pin') IS NULL
AND EXISTS (
    SELECT 1 FROM fact_metadata sf
    JOIN events started ON started.run=sf.run AND started.seq=sf.seq
    WHERE sf.run=ff.run AND sf.turn=ff.turn AND sf.seq<ff.seq
    AND started.kind='tool.started' AND json_extract(sf.actor,'$.kind')='provider'
    AND json_extract(started.payload,'$.tool_id')=json_extract(finished.payload,'$.tool_id')
    AND json_extract(started.payload,'$.kind')=json_extract(finished.payload,'$.kind')
    AND json_extract(started.payload,'$.inferred') IS 0
    AND json_type(started.payload,'$.touched')='array'
    AND json_array_length(started.payload,'$.touched')=0
    AND json_extract(started.payload,'$.pin') IS NULL
    AND json_extract(started.payload,'$.receipt.pin') IS NULL
    AND json_extract(started.payload,'$.receipt.result.pin') IS NULL
)
AND NOT EXISTS (
    SELECT 1 FROM fact_metadata cf
    JOIN events changed ON changed.run=cf.run AND changed.seq=cf.seq
    WHERE cf.run=ff.run AND cf.turn=ff.turn AND changed.kind='file.changed'
    AND (json_extract(changed.payload,'$.tool_id') IS NULL
        OR json_extract(changed.payload,'$.tool_id')=json_extract(finished.payload,'$.tool_id'))
)
ORDER BY ff.seq DESC LIMIT ?4";

fn is_pinned(layout: &Layout, run: &str, turn: &str, tool: &ToolId) -> bool {
    layout
        .pins
        .iter()
        .any(|pin| pin.run.as_str() == run && pin.turn.as_str() == turn && &pin.tool_id == tool)
}

pub(super) fn check_new_groups(
    db: &Connection,
    request_run: &str,
    before: &Layout,
    after: &Layout,
) -> Result<()> {
    for group in &after.activity_groups {
        if before
            .activity_groups
            .iter()
            .any(|prior| prior.same_anchor(group))
        {
            continue;
        }
        let run = group.run().as_str();
        let turn = group.turn().as_str();
        match group {
            ActivityGroup::Delegated { tool_id, .. } => {
                let has_target = db.query_row(
                    "SELECT EXISTS(
                        SELECT 1 FROM nodes n
                        JOIN events e ON e.run=n.run AND e.seq=n.opened
                        JOIN fact_metadata f ON f.run=e.run AND f.seq=e.seq
                        JOIN turns t ON t.run=e.run AND t.id=f.turn AND t.role='core'
                        WHERE n.run=?1 AND e.kind='node.opened'
                        AND f.turn=?2 AND json_extract(e.payload,'$.opened_by_turn')=?2
                        AND json_extract(e.payload,'$.tool_id')=?3
                    )",
                    params![run, turn, tool_id.as_str()],
                    |row| row.get::<_, bool>(0),
                )?;
                ensure!(
                    has_target,
                    Code::ActivityGroupAnchorRequired
                        .required(Some(request_run), "delegated_tool_opened_nodes")
                );
            }
            ActivityGroup::Routine { tool_ids, .. } => {
                let mut query = db.prepare_cached(ELIGIBLE)?;
                for tool in tool_ids {
                    let eligible = !is_pinned(after, run, turn, tool)
                        && query
                            .query_row(params![run, turn, tool.as_str(), 1], |row| {
                                row.get::<_, String>(0)
                            })
                            .optional()?
                            .is_some();
                    ensure!(
                        eligible,
                        Code::ActivityGroupRoutineToolRequired.check(
                            Some(request_run),
                            "tool_is_completed_ungrouped_core_routine",
                            crate::fault::CheckValue::Flag(true),
                            crate::fault::CheckValue::Text(tool.as_str().to_owned()),
                        )
                    );
                }
            }
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::super::view;
    use super::*;
    use crate::adapter_frames::ToolOutcome;
    use serde::Serialize;
    use serde_json::json;

    #[derive(Serialize)]
    struct ToolFixture {
        tool_id: &'static str,
        kind: &'static str,
        touched: &'static [&'static str],
        inferred: bool,
        #[serde(skip_serializing_if = "Option::is_none")]
        outcome: Option<ToolOutcome>,
        #[serde(skip_serializing_if = "Option::is_none")]
        exit_code: Option<i32>,
        #[serde(skip_serializing_if = "Option::is_none")]
        pin: Option<PinFixture>,
    }

    impl ToolFixture {
        fn started(tool_id: &'static str, kind: &'static str) -> Self {
            Self {
                tool_id,
                kind,
                touched: &[],
                inferred: false,
                outcome: None,
                exit_code: None,
                pin: None,
            }
        }
    }

    #[derive(Serialize)]
    struct PinFixture {
        source_id: &'static str,
        view_id: &'static str,
    }

    #[derive(Serialize)]
    struct ChangeFixture {
        tool_id: &'static str,
        path: &'static str,
    }

    fn append(
        db: &Connection,
        seq: i64,
        kind: &str,
        turn: &str,
        payload: &impl Serialize,
    ) -> Result<()> {
        db.execute(
            "INSERT INTO events VALUES('run',?,?,?)",
            params![seq, kind, serde_json::to_string(payload)?],
        )?;
        db.execute(
            "INSERT INTO fact_metadata VALUES('run',?,?,?)",
            params![seq, turn, r#"{"kind":"provider","id":"inkling-2-mini"}"#],
        )?;
        Ok(())
    }

    #[test]
    fn routine_grouping_only_compacts_unpinned_untouched_completed_core_tools() -> Result<()> {
        let mut db = Connection::open_in_memory()?;
        db.execute_batch(
            "CREATE TABLE turns(run TEXT,id TEXT,role TEXT);
             CREATE TABLE events(run TEXT,seq INTEGER,kind TEXT,payload TEXT);
             CREATE TABLE fact_metadata(run TEXT,seq INTEGER,turn TEXT,actor TEXT);
             CREATE TABLE provider_approvals(run TEXT,phase TEXT);
             CREATE TABLE effects(run TEXT,phase TEXT);
             INSERT INTO turns VALUES('run','core-turn','core'),('run','side-turn','side');",
        )?;
        db.execute_batch(view::SCHEMA)?;
        db.execute_batch(SCHEMA)?;
        let completed = Some(ToolOutcome::Completed);
        let cases = [
            (
                "core-turn",
                ToolFixture {
                    outcome: completed,
                    exit_code: Some(0),
                    ..ToolFixture::started("normal-command", "command")
                },
            ),
            (
                "core-turn",
                ToolFixture {
                    outcome: completed,
                    ..ToolFixture::started("normal-read", "read")
                },
            ),
            (
                "core-turn",
                ToolFixture {
                    outcome: completed,
                    touched: &["note.md"],
                    ..ToolFixture::started("touched-list", "list")
                },
            ),
            (
                "core-turn",
                ToolFixture {
                    outcome: Some(ToolOutcome::Failed),
                    exit_code: Some(1),
                    ..ToolFixture::started("failure", "search")
                },
            ),
            (
                "core-turn",
                ToolFixture {
                    outcome: completed,
                    exit_code: Some(0),
                    inferred: true,
                    ..ToolFixture::started("inferred", "command")
                },
            ),
            (
                "core-turn",
                ToolFixture {
                    outcome: completed,
                    pin: Some(PinFixture {
                        source_id: "one",
                        view_id: "pill",
                    }),
                    ..ToolFixture::started("pinned", "list")
                },
            ),
            (
                "side-turn",
                ToolFixture {
                    outcome: completed,
                    ..ToolFixture::started("foreign", "read")
                },
            ),
            (
                "core-turn",
                ToolFixture {
                    outcome: completed,
                    exit_code: Some(0),
                    ..ToolFixture::started("patch", "patch")
                },
            ),
            (
                "core-turn",
                ToolFixture {
                    outcome: completed,
                    exit_code: Some(0),
                    ..ToolFixture::started("changed", "command")
                },
            ),
        ];
        for (index, (turn, finish)) in cases.into_iter().enumerate() {
            let seq = 2 * index as i64 + 1;
            let start = ToolFixture::started(finish.tool_id, finish.kind);
            append(&db, seq, "tool.started", turn, &start)?;
            append(&db, seq + 1, "tool.finished", turn, &finish)?;
        }
        append(
            &db,
            19,
            "file.changed",
            "core-turn",
            &ChangeFixture {
                tool_id: "changed",
                path: "main.rs",
            },
        )?;
        append(
            &db,
            20,
            "tool.started",
            "core-turn",
            &ToolFixture::started("open", "command"),
        )?;

        let operation = |tools| {
            serde_json::from_value::<engine_core::view_state::Manage>(
                json!({"action":"apply","args":{"expected_revision":0,"changes":[{
                    "change":"group_tools","group_id":"routine","turn":"core-turn","tool_ids":tools
                }]}}),
            )
        };
        let tx = db.transaction()?;
        for id in [
            "touched-list",
            "failure",
            "inferred",
            "pinned",
            "foreign",
            "patch",
            "changed",
            "open",
        ] {
            let refused = view::ui_manage_in_tx(
                &tx,
                "run",
                &operation(["normal-command", id])?,
            )
            .err()
            .ok_or_else(|| anyhow::anyhow!("protected tool {id} was grouped"))?;
            assert_eq!(refused.to_string(), "activity_group_routine_tool_required");
            assert_eq!(view::committed_revision(&tx, "run")?, None);
        }
        let change = |tools| {
            serde_json::from_value::<engine_core::view_state::Change>(
                json!({"change":"group_tools","group_id":"agent-routine","turn":"core-turn","tool_ids":tools}),
            )
        };
        let mut agent_groups = Vec::new();
        assert_eq!(
            super::super::agent_ui::add_group(&tx, "run", &mut agent_groups, change(["normal-command", "failure"])?)?,
            Some(crate::tool_registry::ToolRefusalCode::UiGroupInvalid),
        );
        assert!(agent_groups.is_empty());
        assert_eq!(
            super::super::agent_ui::add_group(&tx, "run", &mut agent_groups, change(["normal-command", "normal-read"])?)?,
            None,
        );
        assert_eq!(agent_groups.len(), 1);
        assert_eq!(view::committed_revision(&tx, "run")?, None);
        let grouped = view::ui_manage_in_tx(
            &tx,
            "run",
            &operation(["normal-command", "normal-read"])?,
        )?;
        assert_eq!(
            serde_json::to_value(grouped)?["layout"]["activity_groups"],
            json!([{
                "group_id":"routine","run":"run","turn":"core-turn","tool_ids":["normal-command","normal-read"],
                "expanded":false,
            }])
        );
        tx.rollback()?;
        assert_eq!(view::committed_revision(&db, "run")?, None);
        Ok(())
    }
}
