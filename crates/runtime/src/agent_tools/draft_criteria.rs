//! Evaluate caller-supplied literal criteria independently of the Advisor's notice.

use std::collections::BTreeSet;

use serde::Deserialize;

use super::DraftVerifyEvidence;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Criterion {
    id: String,
    when_draft_contains: Option<String>,
    support: Support,
}

#[derive(Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
enum Support {
    Attachment {
        source_id: String,
        source_revision: String,
        supporting_quote: String,
        contradicting_quote: Option<String>,
    },
    DraftWitness {
        byte_start: usize,
        quote: String,
        disposition: Disposition,
    },
}

#[derive(Clone, Copy, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum Disposition {
    Pass,
    Fail,
    Unknown,
}

pub(super) fn verdict(
    criteria: &[Criterion],
    draft: &str,
    evidence: &[DraftVerifyEvidence],
) -> Result<&'static str, &'static str> {
    if criteria.is_empty() || criteria.len() > 8 {
        return Err("expected one to eight typed criteria");
    }
    let mut ids = BTreeSet::new();
    let mut failed = false;
    let mut unknown = false;
    for criterion in criteria {
        if criterion.id.is_empty() || !ids.insert(&criterion.id) {
            return Err("typed criterion IDs must be nonempty and unique");
        }
        let status = criterion.support.status(draft, evidence)?;
        if let Some(trigger) = &criterion.when_draft_contains {
            if trigger.is_empty() {
                return Err("typed criterion trigger must be nonempty");
            }
            if !draft.contains(trigger.as_str()) {
                continue;
            }
        }
        failed |= status == Disposition::Fail;
        unknown |= status == Disposition::Unknown;
    }
    Ok(if failed {
        "revise"
    } else if unknown {
        "insufficient_evidence"
    } else {
        "ready"
    })
}

impl Support {
    fn status(&self, draft: &str, evidence: &[DraftVerifyEvidence]) -> Result<Disposition, &'static str> {
        match self {
            Self::DraftWitness { byte_start, quote, disposition } => {
                if quote.is_empty() || *disposition == Disposition::Unknown
                    || !draft.as_bytes().get(*byte_start..).is_some_and(|tail| tail.starts_with(quote.as_bytes()))
                {
                    return Err("typed draft witness does not match the draft");
                }
                Ok(*disposition)
            }
            Self::Attachment { source_id, source_revision, supporting_quote, contradicting_quote } => {
                if supporting_quote.is_empty() || contradicting_quote.as_ref().is_some_and(String::is_empty) {
                    return Err("typed attachment quotes must be nonempty");
                }
                let text = evidence.iter().find(|item| {
                    item.id == *source_id && item.revision == *source_revision
                }).map(|item| item.text.as_str());
                let Some(text) = text else { return Ok(Disposition::Unknown) };
                let supporting = text.contains(supporting_quote.as_str());
                let contradicting = contradicting_quote.as_ref().is_some_and(|quote| text.contains(quote.as_str()));
                Ok(match (supporting, contradicting) {
                    (true, false) => Disposition::Pass,
                    (false, true) => Disposition::Fail,
                    _ => Disposition::Unknown,
                })
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn typed_criteria_distinguish_absence_contradiction_and_inapplicability() -> anyhow::Result<()> {
        let criteria = serde_json::from_str::<Vec<Criterion>>(r#"[{
            "id":"delivery", "when_draft_contains":"Friday", "support":{
                "kind":"attachment", "source_id":"schedule", "source_revision":"r4",
                "supporting_quote":"Collection: Friday", "contradicting_quote":"Collection: Monday"
            }
        }]"#)?;
        assert_eq!(verdict(&criteria, "Friday", &[]), Ok("insufficient_evidence"));
        let evidence = [DraftVerifyEvidence {
            id: "schedule".into(), revision: "r4".into(), text: "Collection: Monday".into(),
        }];
        assert_eq!(verdict(&criteria, "Friday", &evidence), Ok("revise"));
        assert_eq!(verdict(&criteria, "No update", &evidence), Ok("ready"));
        let criteria = serde_json::from_str::<Vec<Criterion>>(r#"[{
            "id":"wrong-day", "support":{
                "kind":"draft_witness", "byte_start":2, "quote":"Monday", "disposition":"fail"
            }
        }]"#)?;
        assert_eq!(verdict(&criteria, "éMonday", &[]), Ok("revise"));
        assert!(verdict(&criteria, "eMonday", &[]).is_err());
        Ok(())
    }
}
