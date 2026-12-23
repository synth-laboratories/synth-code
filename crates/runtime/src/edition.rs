//! The compile-time edition: the full beta, or the single-agent public build.
//!
//! The `public-edition` Cargo feature selects [`Edition::Public`]. Each multi-agent,
//! research or owner-only entry point calls [`require`] with its [`EditionFeature`];
//! the public edition refuses with `edition_unavailable`, the beta always admits.
//!
//! From v0.0.3 the public edition offers delegation and side agents to a run whose profile
//! turns the bundled `subagents` pack on (SYN-6299). Run-scoped entry points call
//! [`require_for_run`]: with the pack off they refuse `plugin_unavailable:subagents` naming the
//! profile switch. The pack's [`PUBLIC_BUNDLED_PACKS`] line is tagged `release:subagents`, so
//! a release scope that drops the feature restores the `edition_unavailable` refusal.

use crate::fault::{CheckValue, FaultIds, Refusal, RefusalCode, Stage};
use rusqlite::{Connection, OptionalExtension};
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
    /// Explicit preview and replay of one saved review action.
    ReviewWorkflow,
    /// Plugin packs other than `core`.
    Plugins,
    /// The `synth-swarms` dispatch provider and `swarm-dispatch` role.
    Swarms,
    Hillclimb,
    Research,
    Experiments,
    /// The owner build gateway's wake authority.
    BuildGateway,
    /// MCP servers through the host bridge (SYN-6466): public from v0.0.3.
    #[allow(dead_code)] // lane:mcpsurface — the mcpbridge lane's entry points call `require(.., Mcp)`
    Mcp, // lane:mcpsurface
}

impl EditionFeature {
    pub(crate) const fn name(self) -> &'static str {
        match self {
            Self::Subagents => "subagents",
            Self::Advisor => "advisor",
            Self::Machines => "machines",
            Self::ReviewWorkflow => "review_workflow",
            Self::Plugins => "plugins",
            Self::Swarms => "swarms",
            Self::Hillclimb => "hillclimb",
            Self::Research => "research",
            Self::Experiments => "experiments",
            Self::BuildGateway => "build_gateway",
            Self::Mcp => "mcp", // lane:mcpsurface
        }
    }

    /// The bundled pack whose profile switch offers this feature in the public edition.
    const fn pack(self) -> Option<&'static str> {
        match self {
            Self::Subagents | Self::Advisor => Some(SUBAGENTS_PACK),
            Self::Machines
            | Self::ReviewWorkflow
            | Self::Plugins
            | Self::Swarms
            | Self::Hillclimb
            | Self::Research
            | Self::Experiments
            | Self::BuildGateway
            | Self::Mcp => None, // lane:mcpsurface
        }
    }
}

/// The bundled pack a profile turns on with `"subagents": "on"` (SYN-6299).
pub(crate) const SUBAGENTS_PACK: &str = "subagents";

/// How the compiled edition offers a feature.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Offer {
    /// Every run (the beta).
    Always,
    /// Runs whose active profile turns this bundled pack on.
    WithPack(&'static str),
    /// No run: the edition, or this release's scope, leaves it out.
    Never,
}

/// How the compiled edition, and this release's bundled packs, offer `feature`.
pub(crate) fn offer(feature: EditionFeature) -> Offer {
    offer_in(feature, offers(feature), PUBLIC_BUNDLED_PACKS)
}

/// [`offer`] for an edition that does (`always`) or does not offer `feature` outright and
/// bundles `bundled`: a scope that drops the pack's line leaves `Never`.
const fn offer_in(feature: EditionFeature, always: bool, bundled: &[&'static str]) -> Offer {
    if always {
        return Offer::Always;
    }
    let Some(pack) = feature.pack() else {
        return Offer::Never;
    };
    let mut index = 0;
    while index < bundled.len() {
        if const_str_eq(bundled[index], pack) {
            return Offer::WithPack(pack);
        }
        index += 1;
    }
    Offer::Never
}

const fn const_str_eq(left: &str, right: &str) -> bool {
    let (left, right) = (left.as_bytes(), right.as_bytes());
    if left.len() != right.len() {
        return false;
    }
    let mut index = 0;
    while index < left.len() {
        if left[index] != right[index] {
            return false;
        }
        index += 1;
    }
    true
}

/// Whether any run of this build can use `feature` (its tools are registered at all).
pub(crate) fn offered_to_some_run(feature: EditionFeature) -> bool {
    offer(feature) != Offer::Never
}

/// Admit `feature` for a profile whose `subagents` switch is `pack_on`.
pub(crate) fn require_with_pack(run: &str, feature: EditionFeature, pack_on: bool) -> anyhow::Result<()> {
    match offer(feature) {
        Offer::Always => Ok(()),
        Offer::WithPack(_) if pack_on => Ok(()),
        Offer::WithPack(_) => Err(pack_off(run).into()),
        Offer::Never => Err(EditionUnavailable { feature }.refusal(Some(run)).into()),
    }
}

/// Admit `feature` for `run` from its active profile; a run with no profile has the pack off.
pub(crate) fn require_for_run(db: &Connection, run: &str, feature: EditionFeature) -> anyhow::Result<()> {
    if offer(feature) == Offer::Always {
        return Ok(());
    }
    require_with_pack(run, feature, subagents_on(db, run)?)
}

/// Whether `run` may use `feature`: the gate of [`require_for_run`] as a decision, for
/// surfaces that leave a tool out rather than refuse it.
pub(crate) fn run_offers(db: &Connection, run: &str, feature: EditionFeature) -> anyhow::Result<bool> {
    Ok(match offer(feature) {
        Offer::Always => true,
        Offer::WithPack(_) => subagents_on(db, run)?,
        Offer::Never => false,
    })
}

/// Whether `run`'s active profile turns the `subagents` pack on; no profile means off.
pub(crate) fn subagents_on(db: &Connection, run: &str) -> anyhow::Result<bool> {
    let raw: Option<String> = db
        .query_row(
            "SELECT config FROM profiles WHERE run=? ORDER BY seq DESC LIMIT 1",
            [run],
            |row| row.get(0),
        )
        .optional()?;
    let Some(raw) = raw else { return Ok(false) };
    let profile = crate::role_migration::profile(&raw)?;
    Ok(profile.subagents_enabled())
}

/// Test fixture: record an active profile with the `subagents` pack on for `run`, for raw
/// fixture journals that exercise side-agent mechanics in the public edition.
#[cfg(all(test, feature = "public-edition"))]
pub(crate) fn test_pack_on(db: &Connection, run: &str) -> anyhow::Result<()> {
    let config = r#"{"protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual","subagents":"on"}"#;
    db.execute("INSERT INTO profiles(run,seq,rev,config) VALUES(?1,1,'pack-on',?2)", rusqlite::params![run, config])?;
    Ok(())
}

/// The pack is bundled but this run's profile leaves it off: the refusal names the switch.
fn pack_off(run: &str) -> Refusal {
    crate::domain_refusal::DomainRefusalCode::PluginSubagentsUnavailable.check(
        Some(run),
        "profile_subagents_on",
        CheckValue::Text(r#""subagents": "on""#.to_owned()),
        CheckValue::Text("off".to_owned()),
    )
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
    matches!(EDITION, Edition::Beta) || public_offers(feature, PUBLIC_FEATURES)
}

/// Features the public edition offers every run outright. Lines tagged `release:<feature>`
/// are removed by the public export when the release scope drops that feature, which leaves
/// the feature refused `edition_unavailable` (lane:mcpsurface).
#[rustfmt::skip]
pub(crate) const PUBLIC_FEATURES: &[EditionFeature] = &[
    EditionFeature::Mcp, // release:mcp
    EditionFeature::ReviewWorkflow, // release:review_workflow
];

/// Whether `listed` names `feature` (const: `offers` is evaluated at compile time).
const fn public_offers(feature: EditionFeature, listed: &[EditionFeature]) -> bool {
    let mut index = 0;
    while index < listed.len() {
        if const_str_eq(listed[index].name(), feature.name()) {
            return true;
        }
        index += 1;
    }
    false
}

/// Bundled packs admitted by the public runtime. Keep this list in step with the
/// exported wheel's synth_code.bundled_packs entry points. Lines tagged `release:<feature>`
/// are removed by the public export when the release scope drops that feature
/// (beta `release/v<version>.toml`). A bundled pack is still off until a profile enables it.
#[rustfmt::skip]
pub(crate) const PUBLIC_BUNDLED_PACKS: &[&str] = &[
    "containers", "core", "dspy", "econ", "gepa-ai", "glyph", "harbor", "hillclimb", "jobs", "tracepress",
    "pressure", "tanha", // release:memory
    "subagents", // release:subagents
];

/// Reviewed first-party sources outside the bundled pack catalog. Paired review's
/// downloadable package is data-only and its registration uses the owner wire.
pub(crate) const PUBLIC_FIRST_PARTY_SOURCES: &[&str] = &["rex", "paired-review"];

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

/// A run with the `subagents` pack off is refused by the gate this build applies: the
/// pack-off refusal where the release ships the pack, `edition_unavailable` otherwise.
#[cfg(all(test, feature = "public-edition"))]
pub(crate) fn assert_refused(error: &anyhow::Error, feature: EditionFeature) {
    let refusal = error
        .downcast_ref::<Refusal>()
        .unwrap_or_else(|| panic!("expected edition refusal, got {error:#}"));
    if matches!(offer(feature), Offer::WithPack(_)) {
        assert_pack_off(refusal);
        return;
    }
    assert_eq!(refusal.code, RefusalCode::EditionUnavailable);
    assert_eq!(refusal.failed_check, "edition_offers_feature");
    assert!(matches!(refusal.stage, Stage::Admission));
    assert!(matches!(&refusal.expected, CheckValue::Text(name) if name == feature.name()));
    assert!(matches!(&refusal.actual, CheckValue::Text(name) if name == "public"));
}

#[cfg(all(test, feature = "public-edition"))]
pub(crate) fn assert_pack_off(refusal: &Refusal) {
    use crate::domain_refusal::DomainRefusalCode;
    assert_eq!(refusal.code, RefusalCode::Domain(DomainRefusalCode::PluginSubagentsUnavailable));
    assert_eq!(refusal.failed_check, "profile_subagents_on");
    assert!(matches!(refusal.stage, Stage::Admission));
    assert!(matches!(&refusal.expected, CheckValue::Text(hint) if hint.contains(r#""subagents": "on""#)));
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

    /// SYN-6466: MCP ships in the beta and, from v0.0.3, in the public edition through its
    /// PUBLIC_FEATURES line; a release scope that drops that line refuses it (lane:mcpsurface).
    #[test]
    fn mcp_is_offered_by_both_editions_and_dropped_with_its_release_line() {
        let listed = PUBLIC_FEATURES.contains(&EditionFeature::Mcp);
        let expected = EDITION == Edition::Beta || listed;
        assert_eq!(offers(EditionFeature::Mcp), expected);
        assert_eq!(offer(EditionFeature::Mcp), if expected { Offer::Always } else { Offer::Never });
        assert_eq!(require(Some("run-a"), EditionFeature::Mcp).is_ok(), expected);
        assert!(public_offers(EditionFeature::Mcp, &[EditionFeature::Mcp]));
        assert!(!public_offers(EditionFeature::Mcp, &[]));
        assert!(!public_offers(EditionFeature::Swarms, &[EditionFeature::Mcp]));
        assert_eq!(EditionFeature::Mcp.name(), "mcp");
    }

    /// SYN-6299: the public edition offers delegation and the Advisor only through the bundled
    /// `subagents` pack; a release scope that drops the pack's line offers neither.
    #[test]
    fn pack_features_follow_the_bundled_subagents_line() {
        let shipped: &[&str] = &["core", "harbor", SUBAGENTS_PACK];
        let dropped: &[&str] = &["core", "harbor"];
        for feature in [EditionFeature::Subagents, EditionFeature::Advisor] {
            assert_eq!(offer_in(feature, true, dropped), Offer::Always);
            assert_eq!(offer_in(feature, false, shipped), Offer::WithPack(SUBAGENTS_PACK));
            assert_eq!(offer_in(feature, false, dropped), Offer::Never);
        }
        for feature in [EditionFeature::Swarms, EditionFeature::Plugins, EditionFeature::Research] {
            assert_eq!(offer_in(feature, false, shipped), Offer::Never, "{}", feature.name());
        }
        let bundled = PUBLIC_BUNDLED_PACKS.contains(&SUBAGENTS_PACK);
        let expected = match EDITION {
            Edition::Beta => Offer::Always,
            Edition::Public if bundled => Offer::WithPack(SUBAGENTS_PACK),
            Edition::Public => Offer::Never,
        };
        assert_eq!(offer(EditionFeature::Subagents), expected);
        assert_eq!(offered_to_some_run(EditionFeature::Swarms), EDITION == Edition::Beta);
    }

    /// The three gate outcomes as refusals: pack off names the switch; a dropped scope is
    /// `edition_unavailable`.
    #[test]
    fn pack_gate_refusals_are_typed() -> anyhow::Result<()> {
        let wire = serde_json::to_string(&pack_off("run-a"))?;
        assert!(wire.contains(r#""code":"plugin_unavailable""#), "{wire}");
        assert!(wire.contains(r#""failed_check":"profile_subagents_on""#), "{wire}");
        assert!(wire.contains(r#"\"subagents\": \"on\""#), "{wire}");
        match offer(EditionFeature::Subagents) {
            Offer::Always => {
                require_with_pack("run-a", EditionFeature::Subagents, false)?;
                require_with_pack("run-a", EditionFeature::Advisor, false)?;
            }
            Offer::WithPack(_) => {
                require_with_pack("run-a", EditionFeature::Subagents, true)?;
                require_with_pack("run-a", EditionFeature::Advisor, true)?;
                assert!(require_with_pack("run-a", EditionFeature::Advisor, false).is_err());
            }
            Offer::Never => {
                assert!(require_with_pack("run-a", EditionFeature::Subagents, true).is_err());
            }
        }
        Ok(())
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
        let db = Connection::open_in_memory()?;
        db.execute_batch("CREATE TABLE profiles(run TEXT,seq INTEGER,rev TEXT,config TEXT,PRIMARY KEY(run,seq));")?;
        Ok(db)
    }

    fn with_profile(extra: &str) -> Result<Connection> {
        let db = db()?;
        let config = serde_json::to_string(&profile(extra)?)?;
        db.execute("INSERT INTO profiles VALUES(?1,1,'rev-1',?2)", rusqlite::params![RUN, config])?;
        Ok(db)
    }

    /// SYN-6299: with the bundled pack on, a run may delegate and wake the Advisor; with it
    /// off (or no profile) both refuse with the switch named; other features stay refused.
    #[test]
    fn subagents_pack_switch_gates_delegation_and_advisor() -> Result<()> {
        use super::{Offer, offer, require_for_run, assert_pack_off};
        let on = with_profile(r#","subagents":"on""#)?;
        let off = with_profile("")?;
        for feature in [EditionFeature::Subagents, EditionFeature::Advisor] {
            match offer(feature) {
                Offer::WithPack(_) => {
                    require_for_run(&on, RUN, feature)?;
                    for db in [&off, &db()?] {
                        let Err(error) = require_for_run(db, RUN, feature) else {
                            anyhow::bail!("pack off admitted");
                        };
                        let Some(refusal) = error.downcast_ref() else {
                            anyhow::bail!("expected refusal: {error:#}");
                        };
                        assert_pack_off(refusal);
                    }
                }
                Offer::Never => refused(require_for_run(&on, RUN, feature), feature),
                Offer::Always => panic!("public edition offers {} outright", feature.name()),
            }
        }
        refused(super::require(Some(RUN), EditionFeature::Swarms), EditionFeature::Swarms);
        Ok(())
    }

    /// With the pack on, a profile may turn the Advisor on; with it off it is refused.
    #[test]
    fn profile_advisor_with_pack_on_is_admitted_where_shipped() -> Result<()> {
        let mut db = db()?;
        let result = crate::profiles::configure(&mut db, RUN, profile(r#","advisor":true,"subagents":"on""#)?, None);
        if super::offered_to_some_run(EditionFeature::Advisor) {
            // Admission passed; anything later is storage on this bare database, never an edition gate.
            if let Err(error) = result {
                let refusal = error.downcast_ref::<crate::fault::Refusal>();
                assert!(refusal.is_none_or(|r| r.failed_check != "edition_offers_feature" && r.failed_check != "profile_subagents_on"), "{error:#}");
            }
        } else {
            refused(result, EditionFeature::Advisor);
        }
        Ok(())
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
        let admitted = super::PUBLIC_BUNDLED_PACKS.iter().filter(|pack| **pack != "core");
        for pack in admitted {
            super::require_bundled_pack(RUN, pack)?;
            let enabled = profile(&format!(r#","plugins":["{pack}"]"#))?;
            assert!(enabled.plugin_enabled(pack));
            assert!(!profile("")?.plugin_enabled(pack));
        }
        // Release-scoped packs the export dropped are refused like any unreviewed pack.
        let scoped = ["pressure", "subagents", "tanha"];
        let dropped = scoped.into_iter().filter(|pack| !super::PUBLIC_BUNDLED_PACKS.contains(pack));
        for pack in ["docker", "memory", "external"].into_iter().chain(dropped) {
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

    /// SYN-6247: the release `memory` feature is core `synth_code.memory` plus the bundled
    /// `pressure` and `tanha` packs, so a profile enabling either passes the edition gate. The
    /// legacy built-in `memory` plugin (research document revisions) is not in the release scope
    /// and stays refused; `profile_plugin_packs_are_refused` pins that.
    #[test]
    fn release_memory_packs_pass_the_edition_gate() -> Result<()> {
        const MEMORY_PACKS: [&str; 2] = ["pressure", "tanha"];
        let shipped = MEMORY_PACKS.into_iter().filter(|pack| super::PUBLIC_BUNDLED_PACKS.contains(pack));
        for pack in shipped {
            let mut db = db()?;
            let enabled = profile(&format!(r#","plugins":["{pack}"]"#))?;
            assert!(enabled.plugin_enabled(pack), "{pack}");
            // Admission passed; anything later is storage on this bare database, never an edition gate.
            if let Err(error) = crate::profiles::configure(&mut db, RUN, enabled, None) {
                let refusal = error.downcast_ref::<crate::fault::Refusal>();
                assert!(refusal.is_none_or(|r| r.failed_check != "edition_offers_feature"), "{pack}: {error:#}");
            }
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

    /// SYN-6502, SYN-6503 (I2) and H1/H6: local resource review (saved review workflow plus
    /// local Hillclimb/Glyph operator source registration) and the newly exported `dspy`,
    /// `gepa-ai`, and `tracepress` packs are admitted in `public-edition`, while hosted
    /// swarms and research journal controls stay beta-only.
    #[test]
    fn local_resource_review_is_admitted_while_hosted_controls_stay_refused() -> Result<()> {
        if super::PUBLIC_FEATURES.contains(&EditionFeature::ReviewWorkflow) {
            super::require(Some(RUN), EditionFeature::ReviewWorkflow)?;
        }
        super::require_source_plugin(RUN, "hillclimb")?;
        super::require_source_plugin(RUN, "glyph")?;
        for pack in ["dspy", "gepa-ai", "tracepress"] {
            super::require_bundled_pack(RUN, pack)?;
        }
        refused(super::require(Some(RUN), EditionFeature::Swarms), EditionFeature::Swarms);
        refused(super::require(Some(RUN), EditionFeature::Research), EditionFeature::Research);
        Ok(())
    }
}
