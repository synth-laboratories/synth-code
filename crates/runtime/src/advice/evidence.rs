//! The measured pair and provider evidence used by the advice scheduler.
use serde::{Deserialize, Serialize};

#[derive(Deserialize)]
pub(super) struct Wake {
    pub(super) grade: i64,
    pub(super) intent: Option<i64>,
    pub(super) constraint: Option<i64>,
    pub(super) pair: Option<PairIdentity>,
    pub(super) measurements: Option<super::measurements::Comparison>,
}

#[derive(Deserialize)]
pub(super) struct PairIdentity {
    pub(super) baseline_hash: String,
    pub(super) candidate_hash: String,
    pub(super) metric: String,
    pub(super) split: String,
}

#[derive(Deserialize)]
pub(super) struct GradeEvidence {
    pub(super) seed: u64,
    pub(super) candidate_hash: String,
    pub(super) baseline: Option<f64>,
    pub(super) candidate: Option<f64>,
    pub(super) disposition: GradeDisposition,
}

#[derive(Clone, Copy, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum GradeDisposition {
    Scored,
    NotScored,
    CompileFailed,
    Refused,
}

#[derive(Serialize)]
pub(crate) struct Cohort {
    total_grades: usize,
    scored_grades: usize,
    scored_seeds: Vec<u64>,
    unscored_seeds: Vec<u64>,
    grades: Vec<CohortGrade>,
}

#[derive(Serialize)]
struct CohortGrade {
    grade: i64,
    seed: u64,
    baseline: Option<f64>,
    candidate: Option<f64>,
    disposition: GradeDisposition,
}

impl Cohort {
    pub(super) fn measured(rows: impl IntoIterator<Item = (i64, GradeEvidence)>) -> Self {
        let mut scored_seeds = Vec::new();
        let mut unscored_seeds = Vec::new();
        let mut grades = Vec::new();
        for (grade, pair) in rows {
            let bucket = if pair.disposition == GradeDisposition::Scored {
                &mut scored_seeds
            } else {
                &mut unscored_seeds
            };
            bucket.push(pair.seed);
            grades.push(CohortGrade {
                grade,
                seed: pair.seed,
                baseline: pair.baseline,
                candidate: pair.candidate,
                disposition: pair.disposition,
            });
        }
        Self {
            total_grades: grades.len(),
            scored_grades: scored_seeds.len(),
            scored_seeds,
            unscored_seeds,
            grades,
        }
    }
}

#[derive(Deserialize)]
pub(super) struct ProviderReply<'a> {
    #[serde(borrow)]
    pub(super) provider: Option<&'a str>,
    #[serde(borrow)]
    pub(super) turn: Option<&'a str>,
    #[serde(borrow)]
    pub(super) reason: Option<&'a str>,
    #[serde(borrow)]
    messages: Option<Vec<Message<'a>>>,
}

#[derive(Deserialize)]
struct Message<'a> {
    #[serde(borrow)]
    text: Option<std::borrow::Cow<'a, str>>,
}

impl ProviderReply<'_> {
    pub(super) fn last_message(&self) -> Option<&str> {
        self.messages.as_ref()?.last()?.text.as_deref()
    }
}
