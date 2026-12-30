//! An automation's wake of Core that met a provider pause: it waits, and it goes with its automation.
use super::*;
use crate::fault::{EngineFault, FaultCode, FaultIds, Stage};

const PROVIDER: &str = "inkling-2-mini";

/// Claiming reserves a provider turn, which needs `SYNTH_CODE_PROVIDER_PYTHON`.
fn in_child(name: &str) -> Result<bool> {
    if std::env::var_os("SYNTH_CODE_PROVIDER_PYTHON").is_some() {
        return Ok(false);
    }
    let test = format!("automations::tests::provider_pause::{name}");
    let output = std::process::Command::new(std::env::current_exe()?)
        .args(["--exact", &test])
        .env("SYNTH_CODE_PROVIDER_PYTHON", std::env::current_exe()?)
        // Other tests move this process into folders that they remove afterwards.
        .current_dir(std::env::temp_dir())
        .output()?;
    let stdout = String::from_utf8_lossy(&output.stdout);
    anyhow::ensure!(output.status.success() && stdout.contains("1 passed"), "{test}: {stdout}");
    Ok(true)
}

fn claim(journal: &mut Fixture) -> Result<Option<String>> {
    Ok(match crate::input_queue::claim(&mut journal.db)? {
        Some(crate::advice::jobs::Claim::Dispatch { id, .. }) => Some(id),
        Some(_) => bail!("expected a dispatched claim or none"),
        None => None,
    })
}

/// Core's turn for the automation "morning" met a pause. `meanwhile` happens while the turn runs.
fn paused(label: &str, meanwhile: impl FnOnce(&mut Fixture) -> Result<()>) -> Result<Fixture> {
    let mut journal = fixture(label)?;
    let mut definition = nine("run_once");
    definition["then"] = wake("core");
    journal.deploy("morning", &definition, BEFORE_NINE)?;
    journal.pass(NINE)?;
    let turn = claim(&mut journal)?.context("the automation wakes Core")?;
    meanwhile(&mut journal)?;
    let fault = EngineFault::new(PROVIDER, Stage::Provider, FaultCode::Quota, "scripted", FaultIds::turn(RUN, &turn));
    crate::turn_settlement::finish(&mut journal.db, RUN, &turn, crate::worker::AdapterOutcome::failure(fault))?;
    assert_eq!(journal.wakes("core")?, 1, "the wake waits");
    Ok(journal)
}

#[test]
fn a_wake_that_met_a_pause_runs_after_the_resume() -> Result<()> {
    if in_child("a_wake_that_met_a_pause_runs_after_the_resume")? {
        return Ok(());
    }
    let mut journal = paused("pause-kept", |_| Ok(()))?;
    assert_eq!(claim(&mut journal)?, None, "nothing goes to a provider that is paused");
    crate::turn_settlement::resume_provider(&mut journal.db, RUN, PROVIDER)?;
    let turn = claim(&mut journal)?.context("the wake was lost")?;
    assert!(turn.starts_with(crate::input_queue::pause::AGAIN_PREFIX), "{turn}");
    Ok(())
}

#[test]
fn a_wake_of_an_automation_that_the_owner_ended_meanwhile_is_dropped() -> Result<()> {
    if in_child("a_wake_of_an_automation_that_the_owner_ended_meanwhile_is_dropped")? {
        return Ok(());
    }
    for action in ["pause", "remove"] {
        for while_it_ran in [true, false] {
            let end = |journal: &mut Fixture| journal.control("morning", 1, action, "end", NINE + 1).map(drop);
            let mut journal = paused(&format!("pause-{action}-{while_it_ran}"), |journal| {
                if while_it_ran { end(journal) } else { Ok(()) }
            })?;
            if !while_it_ran {
                end(&mut journal)?;
            }
            crate::turn_settlement::resume_provider(&mut journal.db, RUN, PROVIDER)?;
            assert_eq!(claim(&mut journal)?, None, "{action} {while_it_ran}: the wake ran");
            let reasons: Vec<String> = journal.db
                .prepare("SELECT json_extract(payload,'$.reason') FROM events WHERE run=? AND kind='input.not_delivered'")?
                .query_map([RUN], |row| row.get(0))?.collect::<rusqlite::Result<_>>()?;
            assert_eq!(reasons, ["superseded"], "{action} {while_it_ran}");
        }
    }
    Ok(())
}
