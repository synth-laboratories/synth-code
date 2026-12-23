//! SUB-684: an agent's own review limit holds its next wake, which fires once a review starts.

use super::manager::{RUN, block_on, configured_with, emit, in_child};
use crate::{
    profile_agents::{AgentEntry, AgentRefusal, defaults, validate_shape},
    review_limit::{self, LimitSource, ReviewLimit},
    step_loop::StepJournal,
    wakes::{self, policy, rearm::CADENCE_KEY},
};
use anyhow::{Context, Result};
use engine_core::limits::REVIEW_LIMIT_MAX;
use serde_json::{Value, json};

const MANAGER: &str = "manager";

/// The shipped agents, with the Manager's review limit set.
fn agents(limit: u64) -> Result<Value> {
    let mut agents = defaults().map_err(|refusal| anyhow::anyhow!("{refusal:?}"))?;
    agents.iter_mut().find(|entry| entry.name == MANAGER).context("manager")?.wake.review_limit = Some(limit);
    Ok(serde_json::to_value(agents)?)
}

/// One ticker transaction without the claim, so fired wakes stay waiting.
async fn tick(h: &super::manager::Harness, observed_ms: i64) -> Result<Vec<String>> {
    h.journal
        .transact(move |db| {
            let tx = db.transaction()?;
            let fired = wakes::tick(&tx, observed_ms)?.fired;
            tx.commit()?;
            Ok(fired.into_iter().filter(|wake| wake.role == MANAGER).map(|wake| wake.key).collect())
        })
        .await
}

#[test]
fn a_profile_limit_holds_the_next_review_and_loses_nothing() -> Result<()> {
    if in_child("journal::routing_tests::review_limit::a_profile_limit_holds_the_next_review_and_loses_nothing")? {
        return Ok(());
    }
    block_on(async {
        let h = configured_with("review-limit", Some(agents(1)?))?;
        // The first tick puts the configured agents in force.
        tick(&h, 1_000).await?;
        assert_eq!(
            review_limit::of(&h.reader, RUN, MANAGER)?,
            Some(ReviewLimit { value: 1, source: LimitSource::Profile })
        );
        assert_eq!(review_limit::of(&h.reader, RUN, "core")?, None);
        assert_eq!(tick(&h, 121_000).await?, [CADENCE_KEY]);
        assert_eq!(review_limit::waiting(&h.reader, RUN, MANAGER)?, 1);

        emit(&h.journal, "job.failed", json!({"id":"j1"})).await?;
        assert!(tick(&h, 122_000).await?.is_empty(), "a second review was queued over the limit");
        // The person's question is never held.
        emit(&h.journal, "input.received", json!({
            "id": "ask-1", "from": "owner", "target": MANAGER, "role": MANAGER,
            "parts": [{"type": "text", "text": "status?"}]
        }))
        .await?;
        assert_eq!(tick(&h, 123_000).await?, [policy::signal_key("user.asked:manager")]);

        // The waiting reviews leave the queue; the held signal fires for the job that failed before.
        h.journal
            .transact(|db| {
                let tx = db.transaction()?;
                for key in [CADENCE_KEY.to_owned(), policy::signal_key("user.asked:manager")] {
                    crate::input_queue::supersede_queued_wakes(&tx, RUN, MANAGER, &key)?;
                }
                Ok(tx.commit()?)
            })
            .await?;
        assert_eq!(tick(&h, 124_000).await?, [policy::signal_key("job.failed")]);
        Ok(())
    })
}

#[test]
fn a_limit_outside_the_runtime_bounds_is_refused() -> Result<()> {
    for limit in [0, REVIEW_LIMIT_MAX + 1] {
        let entries: Vec<AgentEntry> = serde_json::from_value(agents(limit)?)?;
        assert_eq!(
            validate_shape(&entries).err(),
            Some(AgentRefusal::ReviewLimitOutOfRange {
                agent: MANAGER.into(), review_limit: limit, min: 1, max: REVIEW_LIMIT_MAX,
            })
        );
    }
    let entries: Vec<AgentEntry> = serde_json::from_value(agents(REVIEW_LIMIT_MAX)?)?;
    validate_shape(&entries).map_err(|refusal| anyhow::anyhow!("{refusal:?}"))
}
