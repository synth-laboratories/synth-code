//! A call 0.0.6 opened and left waiting on the owner, ended by this build after the update.

use super::*;
use crate::adapter_frames::{Tool, ToolOutcome};
use crate::turn_facts::{AdapterFact, TurnFacts};
use anyhow::Context as _;

/// 0.0.6 named Inkling on every stepped call, whatever ran the turn (q6149c19 04B, seq 82).
const OPENER: &str = "inkling-2-mini";
/// The provider that really runs the turn, which the job row names.
const TURN_PROVIDER: &str = "chatgpt-subscription";
/// The `tool.started` payload 0.0.6 wrote for [`CREATE`], byte for byte.
const STARTED: &str = r#"{"actions":[],"inferred":false,"kind":"patch","omitted_lines":0,"preview":[],"role":"core","target":"create_file","tool_id":"c1","touched":[]}"#;

#[derive(Clone, Copy, Debug)]
enum Ending {
    Approved,
    Denied,
    Cancelled,
    Inferred,
}

impl Ending {
    const fn outcome(self) -> &'static str {
        match self {
            Self::Approved => "completed",
            Self::Denied | Self::Cancelled => "declined",
            Self::Inferred => "incomplete",
        }
    }
}

/// Rewrite the parked call's start as 0.0.6 left it, then reopen the journal as an update does.
fn reopen_as_updated(journal: &Journal) -> Result<()> {
    locked(&journal.db, |db| {
        db.execute("UPDATE events SET payload=?2 WHERE run=?1 AND kind='tool.started'", [RUN, STARTED])?;
        db.execute(
            "UPDATE fact_metadata SET actor=json_object('kind','provider','id',?2)
             WHERE run=?1 AND seq=(SELECT seq FROM events WHERE run=?1 AND kind='tool.started')",
            [RUN, OPENER],
        )?;
        db.execute(
            "INSERT INTO jobs(run,id,seq,revision,provider,phase) VALUES(?1,?2,?3,'r',?4,?5)",
            rusqlite::params![
                RUN, TURN, journal.cause, TURN_PROVIDER, crate::turn_actor::JobPhase::AwaitingApproval.as_str(),
            ],
        )?;
        *db = crate::journal::open(&journal.dir)?;
        Ok(())
    })
}

/// Every `tool.finished` as `(provider, outcome)`.
fn finishes(journal: &Journal) -> Result<Vec<(String, String)>> {
    locked(&journal.db, |db| {
        Ok(db
            .prepare(
                "SELECT json_extract(f.actor,'$.id'),json_extract(e.payload,'$.outcome')
                 FROM events e JOIN fact_metadata f USING(run,seq)
                 WHERE e.run=? AND e.kind='tool.finished' ORDER BY e.seq",
            )?
            .query_map([RUN], |row| Ok((row.get(0)?, row.get(1)?)))?
            .collect::<rusqlite::Result<_>>()?)
    })
}

fn turn_facts<'a>(tx: &'a rusqlite::Transaction<'a>, journal: &Journal, provider: &'a str) -> TurnFacts<'a> {
    TurnFacts { tx, run: RUN, turn: TURN, reservation: journal.cause, provider, role: "core" }
}

#[tokio::test]
async fn a_call_opened_by_006_ends_under_the_identity_it_was_opened_with() -> Result<()> {
    for ending in [Ending::Approved, Ending::Denied, Ending::Cancelled, Ending::Inferred] {
        let journal = journal(&format!("upgrade-{ending:?}"))?;
        let _workspace = bind_workspace(&journal)?;
        let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"hi"}"#.to_owned())?;
        let registry = ToolRegistry::new(ToolSurface::Workspace);
        let mut adapter = FakeAdapter { script: vec![CREATE], requests: Vec::new() };
        let spec = turn(&journal, &user);
        let effect = parked(drive(&journal.db, &registry, &spec, &mut adapter).await?)?.remove(0);
        let digest = effect_digest(&journal, &effect)?;
        reopen_as_updated(&journal)?;
        match ending {
            Ending::Approved => {
                approve(&journal, &effect, &digest)?;
                execute(&journal, &effect)?;
            }
            Ending::Denied => locked(&journal.db, |db| {
                let tx = db.transaction()?;
                crate::effect_delivery::deny(&tx, RUN, &effect, &digest)?;
                Ok(tx.commit()?)
            })?,
            Ending::Cancelled => {
                let outcome = drive_cancellable(&journal.db, &registry, &spec, &mut adapter, &|| true).await?;
                assert!(matches!(outcome, StepLoopOutcome::Cancelled { .. }), "{ending:?}");
            }
            Ending::Inferred => locked(&journal.db, |db| {
                let tx = db.transaction()?;
                turn_facts(&tx, &journal, TURN_PROVIDER).close_open_tools(false)?;
                Ok(tx.commit()?)
            })?,
        }
        assert_eq!(finishes(&journal)?, [(OPENER.to_owned(), ending.outcome().to_owned())], "{ending:?}");
        if matches!(ending, Ending::Approved | Ending::Denied) {
            // The turn is not stuck: it takes its next step and ends.
            let outcome = drive(&journal.db, &registry, &spec, &mut adapter).await?;
            assert!(matches!(outcome, StepLoopOutcome::Finished(_)), "{ending:?}");
        }
    }
    Ok(())
}

#[tokio::test]
async fn a_finish_from_another_provider_or_for_another_call_is_refused() -> Result<()> {
    let journal = journal("upgrade-foreign")?;
    let _workspace = bind_workspace(&journal)?;
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"hi"}"#.to_owned())?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut adapter = FakeAdapter { script: vec![CREATE], requests: Vec::new() };
    parked(drive(&journal.db, &registry, &turn(&journal, &user), &mut adapter).await?)?;
    reopen_as_updated(&journal)?;
    for (provider, target) in [(TURN_PROVIDER, "create_file"), (OPENER, "replace_file")] {
        let mut finish: Tool = serde_json::from_str(
            r#"{"tool_id":"c1","tool_kind":"patch","target":"","actions":[],"preview":[]}"#,
        )?;
        target.clone_into(&mut finish.target);
        finish.outcome = Some(ToolOutcome::Completed);
        let refused = locked(&journal.db, |db| {
            let tx = db.transaction()?;
            turn_facts(&tx, &journal, provider).adapter_update(AdapterFact::ToolFinished(finish))
        });
        let refusal = refused.err().context("a foreign finish was accepted")?.to_string();
        assert_eq!(refusal, "tool_finish_scope_conflict", "{provider} {target}");
    }
    assert!(finishes(&journal)?.is_empty());
    Ok(())
}
