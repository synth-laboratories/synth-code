//! The shared vectors (`src/agent_tools/fixtures/evidence_ref_vectors.json`, also run by the Python
//! mirror), the render round trip, and prefix versus whole-document revision checks.
use super::*;
use serde_json::{Value, json};

const VECTORS: &str = include_str!("fixtures/evidence_ref_vectors.json");

#[test]
fn shared_vectors_parse_to_the_same_refs_and_codes() -> anyhow::Result<()> {
    let vectors: Value = serde_json::from_str(VECTORS)?;
    for case in vectors["valid"].as_array().into_iter().flatten() {
        let text = case["text"].as_str().unwrap_or_default();
        let refs = refs_in(text).map_err(|code| anyhow::anyhow!("{text}: {code:?}"))?;
        assert_eq!(serde_json::to_value(&refs)?, case["refs"], "{text}");
        for reference in &refs {
            assert_eq!(EvidenceRef::parse(&reference.render()).as_ref(), Ok(reference), "round trip");
        }
    }
    for case in vectors["invalid"].as_array().into_iter().flatten() {
        let text = case["text"].as_str().unwrap_or_default();
        let code = refs_in(text).err().map(|code| serde_json::to_value(code)).transpose()?;
        assert_eq!(code, Some(case["code"].clone()), "{text}");
    }
    Ok(())
}

fn cite(source: EvidenceSource, cited: &[u8]) -> EvidenceRef {
    EvidenceRef { run: "r".into(), source, locator: Locator::Seq(1), revision: Revision::of(cited) }
}

#[test]
fn append_only_sources_check_the_prefix_and_documents_the_whole() {
    let read = b"{\"seq\":1}\n";
    let glyph = cite(EvidenceSource::Glyph, read);
    // Guard: an append keeps an append-only citation current.
    assert_eq!(check(&glyph, Some(b"{\"seq\":1}\n{\"seq\":2}\n")), EvidenceState::Current);
    // Guard: a flipped byte inside the cited prefix is a change, not current.
    let flipped = b"{\"seq\":7}\n{\"seq\":2}\n";
    assert_eq!(check(&glyph, Some(flipped)), EvidenceState::Changed { observed: Revision::of(&flipped[..read.len()]) });
    assert_eq!(check(&glyph, Some(b"{}")), EvidenceState::Unavailable { code: UnavailableCode::SourceTruncated });
    assert_eq!(check(&glyph, None), EvidenceState::Unavailable { code: UnavailableCode::RunEvidenceUnavailable });
    // Guard: a whole document (receipts.json) changes on any append.
    let receipts = cite(EvidenceSource::Receipts, read);
    assert_eq!(check(&receipts, Some(read)), EvidenceState::Current);
    let grown = b"{\"seq\":1}\n ";
    assert_eq!(check(&receipts, Some(grown)), EvidenceState::Changed { observed: Revision::of(grown) });
    assert_eq!(serde_json::to_value(EvidenceState::Current).ok(), Some(json!({"state":"current"})));
}
