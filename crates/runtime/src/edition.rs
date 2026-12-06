//! The compile-time edition: the full beta, or the single-agent public build.
//!
//! The `public-edition` Cargo feature selects [`Edition::Public`]. Each multi-agent,
//! research or owner-only entry point calls [`require`] with its [`EditionFeature`];
//! the public edition refuses with `edition_unavailable`, the beta always admits.

use crate::fault::{CheckValue, FaultIds, Refusal, RefusalCode, Stage};
use serde::Serialize;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Edition {
    #[cfg_attr(feature = "public-edition", allow(dead_code))]
    Beta,
    #[cfg_attr(not(feature = "public-edition"), allow(dead_code))]
    Public,
}

impl Default for Edition {
    /// A dispatch read back from storage carries the edition this daemon was compiled as.
    fn default() -> Self {
        EDITION
    }
}

impl Edition {
    pub(crate) const fn name(self) -> &'static str {
        match self {
            Self::Beta => "beta",
            Self::Public => "public",
        }
    }
}

#[cfg(not(feature = "public-edition"))]
pub(crate) const EDITION: Edition = Edition::Beta;
#[cfg(feature = "public-edition")]
pub(crate) const EDITION: Edition = Edition::Public;

/// Surfaces the single-agent public edition does not offer.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum EditionFeature {
    /// Opening delegated nodes (subagents, side agents, workers, swarms).
    Subagents,
    /// The advisor role and its wake queue.
    Advisor,
    /// Composition machines in a profile.
    Machines,
    /// Plugin packs other than `core`.
    Plugins,
    /// The `synth-swarms` dispatch provider and `swarm-dispatch` role.
    Swarms,
    Hillclimb,
    Research,
    Experiments,
    /// The owner build gateway's wake authority.
    BuildGateway,
}

impl EditionFeature {
    pub(crate) const fn name(self) -> &'static str {
        match self {
            Self::Subagents => "subagents",
            Self::Advisor => "advisor",
            Self::Machines => "machines",
            Self::Plugins => "plugins",
            Self::Swarms => "swarms",
            Self::Hillclimb => "hillclimb",
            Self::Research => "research",
            Self::Experiments => "experiments",
            Self::BuildGateway => "build_gateway",
        }
    }
}

/// The running edition does not offer `feature`.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) struct EditionUnavailable {
    pub(crate) feature: EditionFeature,
}

impl EditionUnavailable {
    pub(crate) fn refusal(self, run: Option<&str>) -> Refusal {
        Refusal {
            code: RefusalCode::EditionUnavailable,
            stage: Stage::Admission,
            retryable: false,
            retry_after_ms: None,
            failed_check: "edition_offers_feature",
            expected: CheckValue::Text(self.feature.name().to_owned()),
            actual: CheckValue::Text(EDITION.name().to_owned()),
            ids: FaultIds {
                run: run.map(str::to_owned),
                turn: None,
            },
        }
    }
}

/// Whether the compiled edition offers `feature`.
pub(crate) const fn offers(feature: EditionFeature) -> bool {
    let _ = feature;
    matches!(EDITION, Edition::Beta)
}

/// Bundled packs admitted by the public runtime. Keep this list in step with the
/// exported wheel's synth_code.bundled_packs entry points.
pub(crate) const PUBLIC_BUNDLED_PACKS: &[&str] = &["containers", "core", "glyph", "harbor", "hillclimb", "jobs"];

/// First-party integrations that ship in the public wheel and journal their own sources
/// without being plugin packs (the Rex listener's `rex-interactions` provenance).
pub(crate) const PUBLIC_FIRST_PARTY_SOURCES: &[&str] = &["rex"];

/// Admit a source registration owned by `plugin`: a shipped first-party integration or
/// a reviewed bundled pack; any other pack needs the `plugins` feature.
pub(crate) fn require_source_plugin(run: &str, plugin: &str) -> anyhow::Result<()> {
    if PUBLIC_FIRST_PARTY_SOURCES.contains(&plugin) {
        return Ok(());
    }
    require_bundled_pack(run, plugin)
}

pub(crate) fn require_bundled_pack(run: &str, pack: &str) -> anyhow::Result<()> {
    if PUBLIC_BUNDLED_PACKS.contains(&pack) {
        return Ok(());
    }
    require(Some(run), EditionFeature::Plugins)
}

/// Admit `feature` in the compiled edition, or refuse with `edition_unavailable`.
pub(crate) fn require(run: Option<&str>, feature: EditionFeature) -> anyhow::Result<()> {
    if offers(feature) {
        Ok(())
    } else {
        Err(EditionUnavailable { feature }.refusal(run).into())
    }
}

#[cfg(all(test, feature = "public-edition"))]
pub(crate) fn assert_refused(error: &anyhow::Error, feature: EditionFeature) {
    let refusal = error
        .downcast_ref::<Refusal>()
        .unwrap_or_else(|| panic!("expected edition refusal, got {error:#}"));
    assert_eq!(refusal.code, RefusalCode::EditionUnavailable);
    assert_eq!(refusal.failed_check, "edition_offers_feature");
    assert!(matches!(refusal.stage, Stage::Admission));
    assert!(matches!(&refusal.expected, CheckValue::Text(name) if name == feature.name()));
    assert!(matches!(&refusal.actual, CheckValue::Text(name) if name == "public"));
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn edition_matches_the_compiled_feature() {
        let expected = if cfg!(feature = "public-edition") {
            Edition::Public
        } else {
            Edition::Beta
        };
        assert_eq!(EDITION, expected);
        assert_eq!(offers(EditionFeature::Subagents), expected == Edition::Beta);
    }

    #[test]
    fn refusal_carries_code_stage_and_check() -> anyhow::Result<()> {
        let refusal = EditionUnavailable {
            feature: EditionFeature::Swarms,
        }
        .refusal(Some("run-a"));
        let wire = serde_json::to_string(&refusal)?;
        assert!(wire.contains(r#""code":"edition_unavailable""#), "{wire}");
        assert!(wire.contains(r#""stage":"admission""#), "{wire}");
        assert!(
            wire.contains(r#""failed_check":"edition_offers_feature""#),
            "{wire}"
        );
        assert!(wire.contains(r#""expected":"swarms""#), "{wire}");
        Ok(())
    }
}

/// One refusal test per gated entry point. Each gate runs before any storage access,
/// so an empty in-memory database reaches it.
#[cfg(all(test, feature = "public-edition"))]
mod gate_tests {
    use super::{EditionFeature, assert_refused};
    use anyhow::Result;
    use rusqlite::Connection;

    const RUN: &str = "run-public";

    fn db() -> Result<Connection> {
        Ok(Connection::open_in_memory()?)
    }

    fn refused<T>(result: Result<T>, feature: EditionFeature) {
        match result {
            Ok(_) => panic!("public edition admitted {}", feature.name()),
            Err(error) => assert_refused(&error, feature),
        }
    }

    #[test]
    fn topology_spawn_is_refused() -> Result<()> {
        let mut db = db()?;
        let kind = serde_json::from_str("\"subagent\"")?;
        refused(
            crate::topology::spawn(&mut db, RUN, "node-a", "core", kind, "goal"),
            EditionFeature::Subagents,
        );
        Ok(())
    }

    /// The shipped Rex listener journals `rex-interactions` under plugin `rex`; the
    /// public daemon must admit it while still refusing unreviewed packs.
    #[test]
    fn first_party_rex_source_is_admitted() -> Result<()> {
        super::require_source_plugin(RUN, "rex")?;
        super::require_source_plugin(RUN, "harbor")?;
        refused(
            super::require_source_plugin(RUN, "external"),
            EditionFeature::Plugins,
        );
        Ok(())
    }

    #[test]
    fn advisor_wake_is_refused() -> Result<()> {
        let mut db = db()?;
        let tx = db.transaction()?;
        refused(
            crate::advice::enqueue(&tx, RUN, 1, 2, "rev"),
            EditionFeature::Advisor,
        );
        Ok(())
    }

    fn profile(extra: &str) -> Result<crate::profiles::Profile> {
        Ok(serde_json::from_str(&format!(
            r#"{{"protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual"{extra}}}"#
        ))?)
    }

    #[test]
    fn profile_advisor_is_refused() -> Result<()> {
        let mut db = db()?;
        refused(
            crate::profiles::configure(&mut db, RUN, profile(r#","advisor":true"#)?, None),
            EditionFeature::Advisor,
        );
        Ok(())
    }

    #[test]
    fn profile_plugin_packs_are_refused() -> Result<()> {
        let mut db = db()?;
        refused(
            crate::profiles::configure(&mut db, RUN, profile(r#","plugins":["memory"]"#)?, None),
            EditionFeature::Plugins,
        );
        assert!(!profile("")?.plugin_enabled("memory"));
        assert!(!profile("")?.plugin_enabled("research"));
        Ok(())
    }

    #[test]
    fn public_bundle_admits_only_reviewed_packs() -> Result<()> {
        let mut db = db()?;
        for pack in ["containers", "glyph", "harbor", "hillclimb", "jobs"] {
            super::require_bundled_pack(RUN, pack)?;
            let enabled = profile(&format!(r#","plugins":["{pack}"]"#))?;
            assert!(enabled.plugin_enabled(pack));
            assert!(!profile("")?.plugin_enabled(pack));
        }
        for pack in ["docker", "subagents", "memory", "external"] {
            refused(
                super::require_bundled_pack(RUN, pack),
                EditionFeature::Plugins,
            );
            refused(
                crate::profiles::configure(
                    &mut db,
                    RUN,
                    profile(&format!(r#","plugins":["{pack}"]"#))?,
                    None,
                ),
                EditionFeature::Plugins,
            );
        }
        Ok(())
    }

    #[test]
    fn profile_hillclimb_wake_is_refused() -> Result<()> {
        let mut db = db()?;
        refused(
            crate::profiles::configure(&mut db, RUN, profile(r#","hillclimb_wake":true"#)?, None),
            EditionFeature::Hillclimb,
        );
        Ok(())
    }

    #[test]
    fn hillclimb_apply_is_refused() -> Result<()> {
        let mut db = db()?;
        refused(
            crate::hillclimb::apply(&mut db, RUN, "op-1", &crate::protocol::Command::Describe),
            EditionFeature::Hillclimb,
        );
        Ok(())
    }

    #[test]
    fn research_assess_is_refused() -> Result<()> {
        let mut db = db()?;
        let pair = serde_json::from_str(
            r#"{"seed":1,"baseline_hash":"a","candidate_hash":"b","metric":"m",
                "baseline":null,"candidate":null,"split":"s","disposition":"d"}"#,
        )?;
        refused(
            crate::research::assess(&mut db, RUN, "assess-1", 1, pair),
            EditionFeature::Research,
        );
        Ok(())
    }

    #[test]
    fn experiment_validation_is_refused() -> Result<()> {
        refused(
            crate::experiments::validate(&db()?, RUN, "{}"),
            EditionFeature::Experiments,
        );
        Ok(())
    }

    #[test]
    fn build_wake_authority_is_refused() -> Result<()> {
        refused(
            crate::history_authority::build_wake(&db()?, RUN, "turn-1", "rev-1"),
            EditionFeature::BuildGateway,
        );
        Ok(())
    }
}
