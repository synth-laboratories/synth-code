//! A side grant is an account for the work of side agents, and for nothing else.
use super::signed_out::{SYNTH, due, in_child, journal, nobody, of, rows, start_all, turns};
use super::*;
use crate::accounts::{SIGN_IN_REQUIRED, Standing};

const CHATGPT: &str = "chatgpt-subscription";

fn ask(fixture: &mut Fixture, id: &str, target: &str) -> Result<()> {
    let command = json!({"op": "submit_input", "id": id, "target": target, "parts": [{"type": "text", "text": id}]});
    let request = serde_json::from_value(json!({"version": 2, "run": RUN, "viewer": null, "command": command}))?;
    crate::journal::apply(&mut fixture.db, request)?;
    Ok(())
}

/// `(kind, reason)` of each pause and resume; a pause that lets side work go on says so.
async fn said(journal: &crate::Journal) -> Result<Vec<(String, String)>> {
    rows(journal, "SELECT kind||iif(json_extract(payload,'$.side_grant_pays'),' but side work',''),json_extract(payload,'$.reason')
                   FROM events WHERE run=? AND kind GLOB 'provider.*' ORDER BY seq").await
}

fn row(kind: &str, reason: &str) -> (String, String) {
    (kind.to_owned(), reason.to_owned())
}

#[test]
fn only_a_side_agents_own_work_starts_on_a_grant() -> Result<()> {
    if in_child("side_grant::only_a_side_agents_own_work_starts_on_a_grant")? {
        return Ok(());
    }
    tokio::runtime::Builder::new_current_thread().enable_all().build()?.block_on(async {
        // An automation for Advisor, a message for Core and one for Manager wait. The later review does not.
        let mut fixture = due("grant-only", SYNTH, SYNTH, &[("morning", "advisor")])?;
        fixture.pass(NINE)?;
        for (id, target) in [("to-core", "core"), ("to-manager", "manager"), ("review", "advisor")] {
            ask(&mut fixture, id, target)?;
        }
        let journal = journal(&fixture)?;
        let granted = nobody().with_side_grant();
        for at in [NINE, NINE + 5_000, NINE + 10_000] {
            start_all(&journal, at, &granted).await?;
        }
        let started = turns(&journal).await?;
        assert_eq!(started, [("advisor".to_owned(), SYNTH.to_owned())]);
        let names = rows(&journal, "SELECT id,role FROM turns WHERE run=? AND id<>'turn-1' AND role<>'core'").await?;
        assert!(names.iter().any(|(id, _)| id == "review"), "{names:?}");
        assert_eq!(said(&journal).await?, [row("provider.paused but side work", SIGN_IN_REQUIRED)]);
        Ok(())
    })
}

#[test]
fn the_end_of_the_grant_holds_side_work_and_a_new_grant_frees_it() -> Result<()> {
    if in_child("side_grant::the_end_of_the_grant_holds_side_work_and_a_new_grant_frees_it")? {
        return Ok(());
    }
    tokio::runtime::Builder::new_current_thread().enable_all().build()?.block_on(async {
        let mut fixture = due("grant-end", SYNTH, SYNTH, &[])?;
        ask(&mut fixture, "review", "advisor")?;
        let ended = journal(&fixture)?;
        start_all(&ended, NINE, &nobody()).await?;
        // Somebody signs in to another service: the review does not move there.
        start_all(&ended, NINE + 5_000, &Standing::without(true, &[SYNTH])).await?;
        assert!(turns(&ended).await?.is_empty());
        assert_eq!(said(&ended).await?, [row("provider.paused", SIGN_IN_REQUIRED)]);
        start_all(&ended, NINE + 10_000, &nobody().with_side_grant()).await?;
        assert_eq!(turns(&ended).await?, [("advisor".to_owned(), SYNTH.to_owned())]);
        assert_eq!(said(&ended).await?[1..], [row("provider.resumed", "side_grant")]);
        Ok(())
    })
}

#[test]
fn a_pause_for_others_stops_to_let_side_work_go_on_when_the_grant_ends() -> Result<()> {
    if in_child("side_grant::a_pause_for_others_stops_to_let_side_work_go_on_when_the_grant_ends")? {
        return Ok(());
    }
    tokio::runtime::Builder::new_current_thread().enable_all().build()?.block_on(async {
        let mut fixture = due("grant-both", SYNTH, SYNTH, &[])?;
        ask(&mut fixture, "to-core", "core")?;
        crate::accounts::settle(&mut fixture.db, &nobody().with_side_grant())?;
        ask(&mut fixture, "review", "advisor")?;
        let journal = journal(&fixture)?;
        start_all(&journal, NINE, &nobody()).await?;
        assert!(turns(&journal).await?.is_empty(), "work started on a grant that ended");
        let paused = [row("provider.paused but side work", SIGN_IN_REQUIRED), row("provider.paused", SIGN_IN_REQUIRED)];
        assert_eq!(said(&journal).await?, paused);
        start_all(&journal, NINE + 5_000, &Standing::everywhere()).await?;
        assert_eq!(turns(&journal).await?.len(), 2);
        Ok(())
    })
}

#[test]
fn a_grant_pays_for_synths_models_alone() -> Result<()> {
    if in_child("side_grant::a_grant_pays_for_synths_models_alone")? {
        return Ok(());
    }
    tokio::runtime::Builder::new_current_thread().enable_all().build()?.block_on(async {
        let mut fixture = due("grant-other", SYNTH, CHATGPT, &[])?;
        ask(&mut fixture, "review", "advisor")?;
        let journal = journal(&fixture)?;
        start_all(&journal, NINE, &nobody().with_side_grant()).await?;
        assert_eq!(of(&turns(&journal).await?, "advisor"), Vec::<String>::new());
        assert_eq!(said(&journal).await?, [row("provider.paused", SIGN_IN_REQUIRED)]);
        Ok(())
    })
}

/// A client's own new turn is a person's: a grant is no account for it, whatever its role.
#[tokio::test]
async fn a_client_starts_no_turn_on_a_grant() -> Result<()> {
    let refused = crate::accounts::require(RUN, "turn-2", &nobody().with_side_grant()).await;
    assert!(refused.is_err_and(|error| error.to_string().contains(SIGN_IN_REQUIRED)));
    Ok(())
}
