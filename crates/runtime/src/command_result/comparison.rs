//! A measured comparison belongs to the command that printed it. Read only
//! complete, successful stdout. A plan update or a model message is never a result.
use std::collections::{BTreeMap, BTreeSet};

use anyhow::Result;
use engine_core::limits::{
    COMPARISON_BYTES_MAX, COMPARISON_EXAMPLES_MAX, COMPARISON_LABEL_BYTES_MAX,
    COMPARISON_PAIRS_MAX, COMPARISON_STATISTICS_MAX,
};
use rusqlite::{OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

use super::{CommandJob, JobState, Stream, read_head, redact};
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};

const KIND: &str = "research.comparison";
const REJECTED: &str = "research.comparison.rejected";

#[derive(Deserialize)]
struct Comparison {
    kind: String,
    baseline: String,
    candidate: String,
    metric: String,
    pairs: Vec<Pair>,
    #[serde(default)]
    best_case: Vec<Pair>,
    #[serde(default)]
    worst_case: Vec<Pair>,
    #[serde(flatten, deserialize_with = "reported_count")]
    reported_count: Option<usize>,
}

/// Some instruments append means, an interval or test statistics to their
/// raw observations. Never use those numbers to compute or display a result.
/// An explicit sample size, however, can reveal a partial list of pairs.
fn reported_count<'de, D: serde::Deserializer<'de>>(input: D) -> Result<Option<usize>, D::Error> {
    struct Statistics;
    impl<'de> serde::de::Visitor<'de> for Statistics {
        type Value = Option<usize>;

        fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
            f.write_str("optional numeric statistics alongside the paired observations")
        }

        fn visit_map<M: serde::de::MapAccess<'de>>(
            self,
            mut map: M,
        ) -> Result<Self::Value, M::Error> {
            use serde::de::Error;
            let mut seen = BTreeSet::new();
            let mut count = None;
            while let Some((key, value)) = map.next_entry::<String, Value>()? {
                if seen.len() >= COMPARISON_STATISTICS_MAX
                    || !label(&key)
                    || !seen.insert(key.clone())
                {
                    return Err(M::Error::custom("invalid or duplicate statistic"));
                }
                if matches!(key.as_str(), "n" | "count" | "n_units") {
                    let n = value.as_u64().and_then(|n| usize::try_from(n).ok());
                    if count.is_some() || n.is_none() {
                        return Err(M::Error::custom("expected one sample size"));
                    }
                    count = n;
                    continue;
                }
                let finite = |v: &Value| v.as_f64().is_some_and(f64::is_finite);
                let interval = value
                    .as_array()
                    .is_some_and(|a| a.len() == 2 && a.iter().all(finite));
                if !finite(&value) && !interval {
                    return Err(M::Error::custom("expected a number or an interval"));
                }
            }
            Ok(count)
        }
    }
    input.deserialize_map(Statistics)
}

/// The measured arms are keyed by the same labels used in the card. Keep
/// positional rows readable for existing scripts and archived comparisons.
#[derive(Deserialize)]
#[serde(untagged)]
enum Pair {
    Named(Value, ArmValues),
    Positional(Value, f64, f64),
}

struct ArmValues(BTreeMap<String, f64>);

impl<'de> Deserialize<'de> for ArmValues {
    fn deserialize<D: serde::Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct Measurements;

        impl<'de> serde::de::Visitor<'de> for Measurements {
            type Value = ArmValues;

            fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                f.write_str("one measurement for each named arm")
            }

            fn visit_map<M: serde::de::MapAccess<'de>>(
                self,
                mut map: M,
            ) -> Result<ArmValues, M::Error> {
                use serde::de::Error;
                // A plain map would silently overwrite a duplicate measurement.
                let mut values = BTreeMap::new();
                while let Some((key, value)) = map.next_entry::<String, f64>()? {
                    if values.len() >= 3
                        || !value.is_finite()
                        || values.insert(key, value).is_some()
                    {
                        return Err(M::Error::custom("invalid or duplicate measurement"));
                    }
                }
                Ok(ArmValues(values))
            }
        }

        deserializer.deserialize_map(Measurements)
    }
}

impl Pair {
    fn measured(&self, baseline: &str, candidate: &str) -> Option<(String, f64, f64)> {
        let (id, a, b) = match self {
            Self::Positional(id, a, b) => (id, *a, *b),
            Self::Named(id, ArmValues(values)) => {
                // Permit a single calculated column. Never read it as an observation.
                for key in values.keys() {
                    if key != baseline
                        && key != candidate
                        && !matches!(key.as_str(), "diff" | "difference" | "delta")
                    {
                        return None;
                    }
                }
                (id, *values.get(baseline)?, *values.get(candidate)?)
            }
        };
        let key = match id {
            Value::String(s) if label(s) => s.to_owned(),
            Value::Number(n) if n.is_u64() || n.is_i64() => n.to_string(),
            _ => return None,
        };
        (a.is_finite() && b.is_finite()).then_some((key, a, b))
    }
}

impl Comparison {
    /// An example can repeat a measured row. It cannot introduce another unit
    /// or change either score. Compute both extrema from the full sample.
    fn verify_examples(&self, observations: &BTreeMap<String, (f64, f64)>) -> Option<()> {
        for group in [&self.best_case, &self.worst_case] {
            if group.len() > observations.len().min(COMPARISON_EXAMPLES_MAX) {
                return None;
            }
            let mut seen = BTreeSet::new();
            for row in group {
                let (id, a, b) = row.measured(&self.baseline, &self.candidate)?;
                if observations.get(&id) != Some(&(a, b)) || !seen.insert(id) {
                    return None;
                }
            }
        }
        Some(())
    }
}

fn label(s: &str) -> bool {
    (1..=COMPARISON_LABEL_BYTES_MAX).contains(&s.len())
        && s.trim() == s
        && s.chars()
            .all(|c| c.is_alphanumeric() || " -_./+%()".contains(c))
        && redact(s) == s
}

/// Two-sided 95% paired t interval, assuming independent pairs. Substitute
/// t = sqrt(df) tan(theta) and integrate cos(theta)^(df-1) by parts, starting
/// at df 1 or 2. At df >= 1 the critical value lies between 0 and 13.
fn critical_value(df: usize) -> f64 {
    debug_assert!((1..COMPARISON_PAIRS_MAX).contains(&df));
    let (mut low, mut high) = (0.0_f64, 13.0_f64);
    for _ in 0..40 {
        let t = (low + high) / 2.0;
        let x = t / (df as f64 + t * t).sqrt();
        let squared = 1.0 - x * x;
        let (mut k, mut mass, mut step) = if df % 2 == 1 {
            let scale = std::f64::consts::FRAC_2_PI;
            (1, scale * x.asin(), scale * x * squared.sqrt())
        } else {
            (2, x, 0.5 * x * squared)
        };
        while k < df {
            mass += step;
            step *= squared * (k + 1) as f64 / (k + 2) as f64;
            k += 2;
        }
        if mass < 0.95 { low = t } else { high = t }
    }
    high
}

/// The parent is selected by the owner, in this run. Keep the membership
/// check independent of both the next command and any score in either arm.
#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ExpectedSample {
    source: crate::protocol::ResearchSample,
    count: usize,
    ids_sha256: String,
}

struct Measured {
    summary: Value,
    observations: BTreeMap<String, (f64, f64)>,
}

impl Measured {
    fn ids_sha256(&self) -> String {
        let mut hash = Sha256::new();
        hash.update(b"synth-code.paired-ids.v1\0");
        // Pair::measured has already normalized integer IDs and rejected
        // duplicates. Length prefixes distinguish ["a","bc"] from ["ab","c"].
        for id in self.observations.keys() {
            hash.update((id.len() as u64).to_be_bytes());
            hash.update(id.as_bytes());
        }
        format!("{:x}", hash.finalize())
    }
}

impl ExpectedSample {
    pub(crate) fn context(&self) -> String {
        format!(
            "\nThe owner selected the same {} pair IDs as comparison event {} (prior job {}). Every new paired comparison must use exactly those IDs. Treat the previous result as a reference, never as a new measurement. If matching is impossible, report why.\n",
            self.count, self.source.seq, self.source.job
        )
    }

    /// Admit a complete prior result once. Later observations depend only
    /// on this immutable receipt. Never reopen the parent log at comparison time.
    pub(crate) fn resolve(
        tx: &Transaction<'_>, run: &str, source: crate::protocol::ResearchSample,
    ) -> Result<Self> {
        let invalid = || crate::domain_refusal::DomainRefusalCode::InvalidRunGoal
            .required(Some(run), "current_measured_sample");
        let hex = |s: &str| s.len() == 64 && s.bytes().all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c));
        anyhow::ensure!(source.seq > 0 && hex(&source.job) && hex(&source.stdout_sha256), invalid());
        let count: Option<usize> = tx.query_row(
            "SELECT json_extract(e.payload,'$.count') FROM events e JOIN fact_metadata m USING(run,seq)
             WHERE e.run=?1 AND e.seq=?2 AND e.kind=?3 AND m.turn IS NOT NULL
             AND json_extract(m.actor,'$.kind')='agent' AND json_extract(m.actor,'$.id')='core'
             AND json_extract(m.subject,'$.kind')='job' AND json_extract(m.subject,'$.id')=?4
             AND json_extract(e.payload,'$.job')=?4 AND json_extract(e.payload,'$.stdout_sha256')=?5",
            params![run, source.seq, KIND, source.job, source.stdout_sha256], |row| row.get(0),
        ).optional()?;
        let count = count.ok_or_else(invalid)?;
        let job = super::command_job(tx, run, &source.job)?.map_err(|_| invalid())?;
        anyhow::ensure!(job.state() == JobState::Done && job.operation() == source.job, invalid());
        let data = read_head(&job.root().join(Stream::Stdout.log()), COMPARISON_BYTES_MAX + 1)
            .map_err(|_| invalid())?;
        anyhow::ensure!(data.len() as u64 <= COMPARISON_BYTES_MAX
            && format!("{:x}", Sha256::digest(&data)) == source.stdout_sha256, invalid());
        let text = std::str::from_utf8(&data).map_err(|_| invalid())?;
        anyhow::ensure!(redact(text) == text, invalid());
        let result = measured(text).ok_or_else(invalid)?;
        anyhow::ensure!(result.observations.len() == count, invalid());
        Ok(Self { source, count, ids_sha256: result.ids_sha256() })
    }
}

#[cfg(test)]
fn summarize(data: &str) -> Option<Value> {
    measured(data).map(|result| result.summary)
}

fn measured(data: &str) -> Option<Measured> {
    let sample: Comparison = serde_json::from_str(data).ok()?;
    let count = sample.pairs.len();
    if sample.kind != "paired"
        || !(2..=COMPARISON_PAIRS_MAX).contains(&count)
        || sample
            .reported_count
            .is_some_and(|reported| reported != count)
        || ![&sample.metric, &sample.baseline, &sample.candidate]
            .iter()
            .all(|s| label(s))
        || sample.baseline == sample.candidate
    {
        return None;
    }
    let mut observations = BTreeMap::new();
    let (mut higher, mut lower) = (0, 0);
    let (mut base, mut test, mut mean, mut m2) = (0.0, 0.0, 0.0, 0.0);
    let (mut min, mut max) = (f64::INFINITY, f64::NEG_INFINITY);
    let (mut lowest, mut highest) = (Value::Null, Value::Null);
    for (index, row) in sample.pairs.iter().enumerate() {
        let (key, a, b) = row.measured(&sample.baseline, &sample.candidate)?;
        if observations.insert(key.clone(), (a, b)).is_some() {
            return None;
        }
        let n = (index + 1) as f64;
        let difference = b - a;
        higher += i32::from(b > a);
        lower += i32::from(b < a);
        base += (a - base) / n;
        test += (b - test) / n;
        let before = mean;
        mean += (difference - before) / n;
        m2 += (difference - before) * (difference - mean);
        let pair = || json!({"id":key, "baseline":a, "candidate":b, "difference":difference});
        if difference < min {
            min = difference;
            lowest = pair();
        }
        if difference > max {
            max = difference;
            highest = pair();
        }
    }
    sample.verify_examples(&observations)?;
    if ![base, test, mean, m2].iter().all(|x| x.is_finite()) || m2 < 0.0 {
        return None;
    }
    let se = (m2 / (count * (count - 1)) as f64).sqrt();
    // Zero empirical variation does not establish zero population uncertainty.
    let interval = (se > 0.0).then(|| {
        let half = se * critical_value(count - 1);
        [mean - half, mean + half]
    });
    let summary = json!({
        "metric":sample.metric, "baseline":sample.baseline, "candidate":sample.candidate,
        "count":count, "baseline_mean":base, "candidate_mean":test,
        "difference":mean, "standard_error":se, "paired_t_95":interval,
        "higher":higher, "lower":lower, "equal":count as i32 - higher - lower,
        "lowest":lowest, "highest":highest
    });
    Some(Measured { summary, observations })
}

/// The stream registration follows the last journal event, which can be a queued
/// input or a worker reply. The full operation ID identifies the dispatch even
/// after restart. Only a journal without a delivery row uses the original
/// direct link. A cleared dispatch must never fall back to that link.
fn source(tx: &Transaction<'_>, run: &str, job: &str) -> Result<Option<(String, i64, Option<String>)>> {
    let stream = crate::command_run::stream_id_for_job(job);
    Ok(tx
        .query_row(
            "SELECT c.turn, s.answered_seq, json_extract(i.payload,'$.research_sample') FROM glyph_sources g
         JOIN events e ON e.run=g.run AND e.seq=g.seq AND e.kind=?4
         LEFT JOIN effect_delivery delivery ON delivery.operation=?3
         JOIN events d ON d.run=g.run AND d.seq=
             CASE WHEN delivery.id IS NULL THEN e.cause ELSE delivery.dispatch_seq END
         JOIN turn_step_calls c ON c.run=g.run AND c.effect_id=json_extract(d.payload,'$.effect')
         JOIN turn_steps s ON s.run=c.run AND s.turn=c.turn AND s.step=c.step
         JOIN turns t ON t.run=c.run AND t.id=c.turn
         JOIN events i ON i.run=t.run AND i.seq=t.cause
         WHERE g.run=?1 AND g.stream=?2 AND d.kind='effect.dispatching' AND d.seq<e.seq
         AND CASE WHEN delivery.id IS NULL THEN NOT EXISTS (
             SELECT 1 FROM effect_delivery other WHERE other.run=c.run AND other.id=c.effect_id
         ) ELSE delivery.run=c.run AND delivery.id=c.effect_id
             AND (delivery.turn IS NULL OR delivery.turn=c.turn) END
         AND json_extract(d.payload,'$.change.dispatch.operation')=?3
         AND c.name='command_run' AND t.role='core' AND i.kind='input.received'
         AND json_type(i.payload,'$.research_revision')='integer'",
            params![run, stream, job, crate::glyph_bridge::REGISTERED_KIND],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        )
        .optional()?)
}

#[cfg(test)]
fn measurement(text: &str) -> Option<(&'static str, Value)> {
    compare_sample(text, None)
}

/// Diagnose only an identifiable request to measure pairs. Never copy raw
/// command text into a diagnostic or treat other project output as a failure.
fn compare_sample(text: &str, expected: Option<&ExpectedSample>) -> Option<(&'static str, Value)> {
    if !text.trim_start().starts_with('{') || redact(text) != text {
        return None;
    }
    if let Some(mut result) = measured(text) {
        if let Some(expected) = expected {
            let observed = result.observations.len();
            if observed != expected.count || result.ids_sha256() != expected.ids_sha256 {
                return Some((REJECTED, json!({
                    "code":"paired_sample_mismatch", "observed":observed,
                    "expected":expected.count, "sample_seq":expected.source.seq
                })));
            }
            result.summary["sample_seq"] = json!(expected.source.seq);
        }
        return Some((KIND, result.summary));
    }
    let mut values = serde_json::Deserializer::from_str(text).into_iter::<Value>();
    let first = values.next()?.ok()?;
    if first["kind"] != "paired" {
        return None;
    }
    let code = if !text[values.byte_offset()..].trim().is_empty() {
        "paired_extra_output"
    } else if first.get("pairs").is_none() {
        "paired_missing_rows"
    } else {
        "paired_invalid_rows"
    };
    Some((REJECTED, json!({"code":code})))
}

fn present(result: &mut Value, kind: &str, evidence: Value) {
    if kind == KIND {
        result["comparison"] = evidence;
    } else if evidence["code"] == "paired_sample_mismatch" {
        result["comparison_error"] = evidence["code"].clone();
        result["comparison_recovery"] = json!(format!(
            "Pair IDs differ from the selected sample ({} expected, {} observed). No comparison recorded. Check the IDs. Never relabel, drop or invent rows. Recover the complete measured sample within the owner's permissions or report the mismatch.",
            evidence["expected"], evidence["observed"]
        ));
    } else {
        result["comparison_error"] = evidence["code"].clone();
        result["comparison_recovery"] = json!(
            "No comparison recorded. Reuse the original observations. Print one object with exactly kind, metric, baseline, candidate and pairs. Include all 2 to 1024 distinct inputs, one finite number per named arm. Never substitute example rows or statistics. Check that the tool returns comparison."
        );
    }
}

pub(super) fn attach(
    tx: &Transaction<'_>,
    run: &str,
    job: &CommandJob,
    result: &mut Value,
) -> Result<()> {
    let stdout = if result["output_stream"] == "stdout" && result["output"]["offset"] == 0 {
        &result["output"]
    } else {
        &result["stdout"]
    };
    let bytes = stdout["bytes"].as_u64();
    if job.state() != JobState::Done
        || !bytes.is_some_and(|n| (1..=COMPARISON_BYTES_MAX).contains(&n))
    {
        return Ok(());
    }
    let id = job.operation();
    let Some((turn, cause, sample)) = source(tx, run, id)? else {
        return Ok(());
    };
    let Ok(data) = read_head(
        &job.root().join(Stream::Stdout.log()),
        COMPARISON_BYTES_MAX + 1,
    ) else {
        return Ok(());
    };
    if Some(data.len() as u64) != bytes {
        return Ok(());
    }
    let Ok(text) = std::str::from_utf8(&data) else {
        return Ok(());
    };
    let expected = sample.as_deref().map(serde_json::from_str::<ExpectedSample>).transpose()?;
    let Some((kind, mut evidence)) = compare_sample(text, expected.as_ref()) else {
        return Ok(());
    };
    evidence["job"] = json!(id);
    evidence["stdout_sha256"] = json!(format!("{:x}", Sha256::digest(&data)));
    let seen: Option<(String, String)> = tx
        .query_row(
            "SELECT kind,payload FROM events WHERE run=?1 AND kind IN (?2,?3)
         AND json_extract(payload,'$.job')=?4 LIMIT 1",
            params![run, KIND, REJECTED, id],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?;
    if let Some((original_kind, saved)) = seen {
        let previous: Value = serde_json::from_str(&saved)?;
        if previous["stdout_sha256"] != evidence["stdout_sha256"] {
            result["comparison_error"] = json!("command_output_changed");
            return Ok(());
        }
        present(result, &original_kind, previous);
        return Ok(());
    }
    crate::journal::append_explicit(
        tx,
        run,
        kind,
        cause,
        &evidence,
        FactMetadata {
            actor: ActorRef::Agent("core"),
            cause: CauseRef::Turn(&turn),
            subject: SubjectId::Job(id),
            turn: Some(&turn),
            kind_version: 1,
        },
    )?;
    present(result, kind, evidence);
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use anyhow::Context;

    #[test]
    fn paired_t_and_sign() -> Result<()> {
        for (df, expected) in [
            (1, 12.706205),
            (2, 4.302653),
            (9, 2.262157),
            (63, 1.998341),
            (120, 1.979930),
        ] {
            assert!((critical_value(df) - expected).abs() < 0.00001);
        }
        let data = r#"{"kind":"paired","metric":"fruit","baseline":"reset","candidate":"carry","pairs":[[7,3,0],[2,2,2],[11,0,6]]}"#;
        let sample = summarize(data).ok_or_else(|| anyhow::anyhow!("missing comparison"))?;
        assert_eq!(sample["difference"], 1.0);
        assert_eq!(sample["higher"], 1);
        assert_eq!(sample["lower"], 1);
        assert_eq!(sample["equal"], 1);
        assert_eq!(sample["lowest"]["id"], "7");
        assert_eq!(sample["lowest"]["difference"], -3.0);
        assert_eq!(sample["highest"]["id"], "11");
        Ok(())
    }

    #[test]
    fn individual_outputs_cannot_replace_pairs_with_a_summary() -> Result<()> {
        let summary = r#"{"kind":"paired","metric":"fruit","mean":9,"count":32}"#;
        let invalid = r#"{"kind":"paired","pairs":null}"#;
        let extra = format!("{summary}\nextra");
        for (text, code) in [
            (summary, "paired_missing_rows"),
            (invalid, "paired_invalid_rows"),
            (extra.as_str(), "paired_extra_output"),
        ] {
            let (kind, diagnostic) = measurement(text).context("missing diagnostic")?;
            assert_eq!(kind, REJECTED);
            assert_eq!(diagnostic, json!({"code":code}));
            let mut reply = json!({});
            present(&mut reply, kind, diagnostic);
            assert_eq!(reply["comparison_error"], code);
            assert!(reply.get("comparison").is_none());
            assert!(reply["comparison_recovery"].is_string());
        }
        Ok(())
    }

    #[test]
    fn named_pairs_bind_scores_by_condition_and_reject_ambiguous_arms() -> Result<()> {
        let raw = r#"{"kind":"paired","metric":"fruit","baseline":"reset","candidate":"carry","pairs":[[7,{"carry":3,"reset":1}],[8,{"reset":2,"carry":0}],[9,{"carry":6,"reset":3}]]}"#;
        let (kind, card) = measurement(&format!("{raw}\n")).context("missing comparison")?;
        assert_eq!(kind, KIND);
        assert_eq!(card["baseline_mean"], 2.0);
        assert_eq!(card["candidate_mean"], 3.0);
        assert_eq!(card["difference"], 1.0);
        assert_eq!(
            card["lowest"],
            json!({"id":"8","baseline":2.0,"candidate":0.0,"difference":-2.0})
        );
        for invalid in [
            r#""carry":3"#,
            r#""carry":3,"other":1"#,
            r#""carry":3,"reset":1,"extra":0"#,
            r#""carry":3,"carry":4,"reset":1"#,
            r#""carry":3,"reset":"1""#,
        ] {
            let bad = raw.replacen(r#""carry":3,"reset":1"#, invalid, 1);
            let (kind, record) = measurement(&bad).context("missing diagnostic")?;
            assert_eq!(kind, REJECTED);
            assert_eq!(record, json!({"code":"paired_invalid_rows"}));
        }
        assert!(measurement("script output").is_none());
        assert!(measurement(r#"{"kind":"unrelated"}"#).is_none());
        assert!(measurement(&format!("{raw}\n-----BEGIN PRIVATE KEY-----")).is_none());
        Ok(())
    }

    #[test]
    fn recompute_from_observations_even_when_the_script_reports_the_wrong_direction() -> Result<()>
    {
        let data = r#"{"kind":"paired","metric":"achievements","baseline":"reset","candidate":"retain","pairs":[[10,{"reset":11,"retain":18}],[11,{"retain":16,"reset":19}]]}"#;
        let prefix = data.strip_suffix('}').context("sample")?;
        let with_stats = |fields: &str| format!("{prefix},{fields}}}");
        let raw = with_stats(
            r#""n":2,"mean_diff":-2,"sd":9.9,"se":1,"t":-2,"ci":[-4,-1],"reset_mean":50,"retain_mean":0,"wins":2,"ties":0,"loss":0"#,
        );
        let (kind, summary) = measurement(&raw).context("missing comparison")?;
        assert_eq!(kind, KIND);
        assert_eq!(Some(summary.clone()), summarize(data));
        assert_eq!(summary["difference"], 2.0);
        assert_eq!(summary["lower"], 1);
        assert_eq!(summary["lowest"]["id"], "11");
        assert_eq!(
            measurement(&format!("{raw}\n{data}")).context("extra")?.0,
            REJECTED
        );
        for bad in [
            r#""n":64"#,
            r#""count":1.5"#,
            r#""n":2,"count":2"#,
            r#""sd":1,"sd":1"#,
            r#""ci":[-3,0,3]"#,
            r#""se":true"#,
            r#""note":"unverified""#,
            r#""stats":{"delta":-1}"#,
            r#""pairs":[]"#,
            r#""baseline":"other""#,
        ] {
            assert_eq!(
                measurement(&with_stats(bad))
                    .context("missing diagnostic")?
                    .0,
                REJECTED
            );
        }
        let too_many = (0..=COMPARISON_STATISTICS_MAX)
            .map(|i| format!(r#""s{i}":1"#))
            .collect::<Vec<_>>();
        assert!(summarize(&with_stats(&too_many.join(","))).is_none());
        Ok(())
    }

    #[test]
    fn annotations_cannot_change_measurements_or_add_units() -> Result<()> {
        let clean = r#"{"kind":"paired","metric":"fruit","baseline":"reset","candidate":"keep","pairs":[[7,1,5],[8,3,2]]}"#;
        let sample = summarize(clean).context("control sample")?;
        let raw = r#"{"kind":"paired","metric":"fruit","baseline":"reset","candidate":"keep",
            "pairs":[[7,{"keep":5,"reset":1,"diff":-100}],[8,{"reset":3,"delta":900,"keep":2}]],
            "n_units":2,"repeats":4,"diff":-1,"ci95":[-3,-2],
            "best_case":[["7",{"reset":1,"keep":5,"difference":4}]],"worst_case":[[8,3,2]]}"#;
        assert_eq!(summarize(raw), Some(sample));
        for bad in [
            raw.replace(r#""n_units":2"#, r#""n_units":3"#),
            raw.replace(r#""diff":-100"#, r#""diff":1,"diff":2"#),
            raw.replace(r#""diff":-100"#, r#""diff":1,"delta":2"#),
            raw.replace(r#""diff":-100"#, r#""diff":true"#),
            raw.replace(r#""keep":5,"reset":1"#, r#""keep":5"#),
            raw.replace("[8,3,2]", "[8,3,2],[8,3,2]"),
            raw.replace("[8,3,2]", "[9,3,2]"),
            raw.replace("[8,3,2]", "[8,2,3]"),
        ] {
            assert_eq!(measurement(&bad).context("diagnostic")?.0, REJECTED);
        }
        Ok(())
    }

    #[test]
    fn require_two_distinct_subjects_and_one_complete_comparison() {
        let data = r#"{"kind":"paired","metric":"reward","baseline":"one","candidate":"two","pairs":[[7,3,0],["8",3,0]]}"#;
        assert!(summarize(data).is_some_and(|sample| sample["paired_t_95"] == Value::Null));
        for bad in [
            data.replace("\"8\"", "\"7\""),
            data.replace("one", "two"),
            data.replace("paired", "notes"),
            data.replace("[7,3,0],", ""),
            data.replace("reward", "a\\nb"),
            data.replace("3,0", "3,1e999"),
            format!("{data}{data}"),
            data.replace("3,0", "3,\"0\""),
        ] {
            assert!(summarize(&bad).is_none());
        }
    }
}
