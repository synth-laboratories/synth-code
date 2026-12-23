//! Compare distinct measured candidates, then revisit spaced plateaus on matching inputs.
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
    #[serde(default)]
    pub(super) since_improvement: usize,
    #[serde(default)]
    pub(super) distinct_edits: usize,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    prior_reviews: Vec<serde_json::Value>,
}

#[derive(Clone, Deserialize, Serialize)]
struct Observation {
    seq: i64,
    candidate: String,
    value: f64,
    /// Null when no single job can be shown to have produced the measurement.
    job: Option<String>,
    /// The evaluator record; absent on a measurement Core reported itself.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    evaluation_receipt: Option<String>,
}

impl Observation {
    /// The identifier in the fact's payload that a review can cite.
    fn record(&self) -> Result<&str> {
        self.job.as_deref().or(self.evaluation_receipt.as_deref())
            .with_context(|| format!("measurement_record_missing: seq={}", self.seq))
    }
}

impl Comparison {
    /// Resolve the actual producer, including for a wake queued before this build.
    pub(super) fn citations(
        &self,
        tx: &Transaction<'_>,
        run: &str,
    ) -> Result<Vec<serde_json::Value>> {
        let mut producer = tx.prepare(
            "SELECT json_extract(payload,'$.source') FROM events
             WHERE run=? AND seq=? AND kind='source.fact' AND json_extract(payload,'$.kind')=?
               AND json_extract(payload,'$.payload.job') IS ?",
        )?;
        let mut citations = Vec::with_capacity(self.observations.len());
        for point in &self.observations {
            let source: String = producer.query_row(
                params![run, point.seq, MEASUREMENT_GRADE, point.job],
                |row| row.get(0),
            )?;
            citations.push(json!({"source":source,"seq":point.seq,"record":point.record()?}));
        }
        Ok(citations)
    }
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
    let seeds = serde_json::to_string(&measurement.seeds)?;
    let eligible = "n.run=?1 AND n.kind=?2 AND n.seq<=?3 AND json_extract(n.payload,'$.metric')=?4 \
         AND json_extract(n.payload,'$.higher_is_better')=?5 AND json_extract(n.payload,'$.seeds')=?6";
    // Use the last recorded value per candidate. Re-reading a job cannot buy another review.
    let query = format!(
        "SELECT seq,json_extract(payload,'$.candidate'),json_extract(payload,'$.value'),
                json_extract(payload,'$.job'),json_extract(payload,'$.evaluation_receipt')
         FROM native_domain_events WHERE run=?1 AND seq IN (
           SELECT max(seq) FROM native_domain_events n WHERE {eligible}
           GROUP BY json_extract(payload,'$.candidate'))
         ORDER BY seq"
    );
    let mut stmt = tx.prepare(&query)?;
    let mut rows = stmt.query(params![
        run,
        MEASUREMENT_GRADE,
        grade,
        measurement.metric,
        measurement.higher_is_better,
        seeds
    ])?;
    let mut baseline = None;
    let mut best = None::<Observation>;
    let mut latest = None;
    let mut previous = None;
    let mut distinct = 0;
    let mut since_improvement = 0;
    while let Some(row) = rows.next()? {
        let point = Observation {
            seq: row.get(0)?,
            candidate: row.get(1)?,
            value: row.get(2)?,
            job: row.get(3)?,
            evaluation_receipt: row.get(4)?,
        };
        if point.candidate == BASELINE {
            baseline = Some(point);
            continue;
        }
        distinct += 1;
        if best.as_ref().is_none_or(|old| {
            if measurement.higher_is_better {
                point.value > old.value
            } else {
                point.value < old.value
            }
        }) {
            best = Some(point.clone());
            since_improvement = 0;
        } else {
            since_improvement += 1;
        }
        previous = latest.replace(point);
    }
    drop(rows);
    let count = distinct + usize::from(baseline.is_some());
    let top = best
        .iter()
        .chain(baseline.iter())
        .map(|point| point.value)
        .reduce(if measurement.higher_is_better {
            f64::max
        } else {
            f64::min
        })
        .unwrap_or(measurement.value);
    crate::surface::native::research_score(tx, run, grade, measurement, count as i64, top)?;
    let (Some(base), Some(leader), Some(current), Some(prior)) = (baseline, best, latest, previous)
    else {
        return Ok(());
    };
    let role = super::delivery::turn_role(tx, run)?;
    if role == super::delivery::ADVICE_ROLE {
        return Ok(());
    }

    let history = format!(
        "SELECT count(*),coalesce(max(seq),0),coalesce(max(a.state IN (?8,?9)),0)
         FROM native_domain_events n JOIN advice a ON a.run=n.run AND a.grade=n.seq
         WHERE {} AND a.revision=?7",
        eligible
    );
    let (reviews, last, pending): (usize, i64, bool) = tx.query_row(
        &history,
        params![
            run,
            MEASUREMENT_GRADE,
            grade,
            measurement.metric,
            measurement.higher_is_better,
            seeds,
            rev,
            engine_core::lifecycle::Job::Ready.phase(),
            engine_core::lifecycle::Job::Running.phase()
        ],
        |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
    )?;
    if reviews > 0 {
        if pending || reviews >= 4 || since_improvement < 8 {
            return Ok(());
        }
        let fresh: usize = tx.query_row(
            &format!(
                "SELECT count(*) FROM (SELECT min(seq) AS first_seen FROM native_domain_events n
             WHERE {eligible} AND json_extract(payload,'$.candidate')!='baseline'
             GROUP BY json_extract(payload,'$.candidate') HAVING min(seq)>?7)"
            ),
            params![
                run,
                MEASUREMENT_GRADE,
                grade,
                measurement.metric,
                measurement.higher_is_better,
                seeds,
                last
            ],
            |row| row.get(0),
        )?;
        if fresh < 12 {
            return Ok(());
        }
    }
    let contrast = if current.seq == leader.seq {
        prior
    } else {
        leader
    };
    // Carry bounded history from this series and profile only. Keep the original verdict.
    let mut recent = tx.prepare(&format!(
        "SELECT substr(json_extract(r.payload,'$.action'),1,900),
                json_extract(h.payload,'$.disposition'),substr(json_extract(h.payload,'$.reason'),1,300)
         FROM native_domain_events n JOIN advice a ON a.run=n.run AND a.grade=n.seq
         JOIN events r ON r.run=a.run AND r.kind='advisor.review.finished'
           AND json_extract(r.payload,'$.review_id')=a.id
         LEFT JOIN events h ON h.run=r.run AND h.kind='advisor.handoff_resolved'
           AND json_extract(h.payload,'$.message_seq')=json_extract(r.payload,'$.message_seq')
         WHERE {} AND a.revision=?7 AND r.seq<?3 AND json_extract(r.payload,'$.action') IS NOT NULL
         ORDER BY r.seq DESC LIMIT 3", eligible
    ))?;
    let prior_reviews = recent.query_map(
        params![run, MEASUREMENT_GRADE, grade, measurement.metric, measurement.higher_is_better, seeds, rev],
        |row| Ok(json!({"action":row.get::<_,String>(0)?, "disposition":row.get::<_,Option<String>>(1)?,
            "reason":row.get::<_,Option<String>>(2)?})),
    )?.collect::<rusqlite::Result<Vec<_>>>()?;
    let comparison = Comparison {
        prior_reviews,
        metric: measurement.metric.clone(),
        higher_is_better: measurement.higher_is_better,
        seed_count: measurement.seeds.len(),
        observations: [base, current, contrast],
        distinct_edits: distinct,
        since_improvement,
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
