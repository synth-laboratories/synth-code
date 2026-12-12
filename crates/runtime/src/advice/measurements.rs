//! Reserve one Advisor wake for a baseline and two distinct measured candidates.
use anyhow::{Context, Result};
use rusqlite::{Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::json;

use crate::grade_record::Measurement;
use crate::run_facts::{ActorRef, CauseRef};
use crate::surface::native::MEASUREMENT_GRADE;

const BASELINE: &str = "baseline";

#[derive(Deserialize, Serialize)]
pub(super) struct Comparison {
    metric: String,
    higher_is_better: bool,
    seed_count: usize,
    observations: [Observation; 3],
}

#[derive(Deserialize, Serialize)]
struct Observation {
    seq: i64,
    candidate: String,
    value: f64,
    job: String,
}

pub(crate) fn schedule(
    tx: &Transaction<'_>,
    run: &str,
    grade: i64,
    measurement: &Measurement,
) -> Result<()> {
    let configured = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM profiles WHERE run=?1)",
        [run],
        |row| row.get::<_, bool>(0),
    )?;
    if !configured {
        return Ok(());
    }
    let (rev, profile) = crate::profiles::load_active(tx, run)?;
    if !profile.subagents_enabled() {
        return Ok(());
    }
    crate::wakes::policy::seed(tx, run)?;
    let role = super::delivery::turn_role(tx, run)?;
    if role == super::delivery::ADVICE_ROLE {
        return Ok(());
    }

    let seeds = serde_json::to_string(&measurement.seeds)?;
    let eligible = "run=?1 AND kind=?2 AND seq<=?3 AND json_extract(payload,'$.metric')=?4 \
         AND json_extract(payload,'$.higher_is_better')=?5 AND json_extract(payload,'$.seeds')=?6";
    let already_scheduled = tx.query_row(
        &format!("SELECT EXISTS(SELECT 1 FROM native_domain_events WHERE {eligible} \
            AND EXISTS(SELECT 1 FROM advice WHERE advice.run=?1 AND advice.grade=native_domain_events.seq AND revision=?7))"),
        params![run, MEASUREMENT_GRADE, grade, measurement.metric, measurement.higher_is_better, seeds, rev],
        |row| row.get::<_, bool>(0),
    )?;
    if already_scheduled {
        return Ok(());
    }
    let mut stmt = tx.prepare(&format!(
        "SELECT seq,payload FROM native_domain_events WHERE run=?1 AND seq IN (\
           SELECT max(seq) FROM native_domain_events WHERE {eligible} GROUP BY json_extract(payload,'$.candidate')\
         ) ORDER BY (json_extract(payload,'$.candidate')=?7) DESC, seq DESC LIMIT 3"
    ))?;
    let rows = stmt
        .query_map(
            params![
                run,
                MEASUREMENT_GRADE,
                grade,
                measurement.metric,
                measurement.higher_is_better,
                seeds,
                BASELINE
            ],
            |row| Ok((row.get::<_, i64>(0)?, row.get::<_, String>(1)?)),
        )?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let observations = rows
        .into_iter()
        .map(|(seq, payload)| {
            let fact: Measurement =
                serde_json::from_str(&payload).context("decode committed command measurement")?;
            Ok(Observation {
                seq,
                candidate: fact.candidate,
                value: fact.value,
                job: fact.job,
            })
        })
        .collect::<Result<Vec<_>>>()?;
    let Ok(observations): std::result::Result<[Observation; 3], _> = observations.try_into() else {
        return Ok(());
    };
    if observations[0].candidate != BASELINE {
        return Ok(());
    }
    let comparison = Comparison {
        metric: measurement.metric.clone(),
        higher_is_better: measurement.higher_is_better,
        seed_count: measurement.seeds.len(),
        observations,
    };
    let wake = super::facts::wake_schedule(
        tx,
        run,
        grade,
        &format!("wake-{grade}"),
        ActorRef::Engine,
        CauseRef::System("recorded_measurement"),
        json!({"origin":"advice", "role":role, "grade":grade, "profile":rev, "measurements":comparison}),
    )?;
    super::enqueue(tx, run, grade, wake, &rev)
}
