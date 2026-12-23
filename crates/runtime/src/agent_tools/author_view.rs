//! `author_glyph_view` (SYN-6504): Visualizer lane tool committing a verified
//! `synth.glyph-recipe.v1` view, its verification report digest, and its stored `InsightBrief`
//! reference to the durable journal (`glyph.view.authored`).
//!
//! Unverified views, tampered recipe digests, unknown fields, leaked viewer-local state keys,
//! unsafe control/ANSI characters, and unregistered sources are refused fail-closed before any
//! database row or journal event is written.

use std::collections::{BTreeMap, HashSet};

use anyhow::Result;
use rusqlite::{OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::value::RawValue;
use sha2::{Digest, Sha256};

use super::{LaneTool, once};
use crate::glyph_bridge::view_intent_op::{valid_panel_id, valid_sha256_hex, valid_slug};
use crate::journal::append_explicit;
use crate::provider_receipt::canonical;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use crate::tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRefusalCode, complete, refused};

/// Journal fact kind appended when Visualizer registers a verified authored view.
pub(crate) const AUTHORED_KIND: &str = "glyph.view.authored";
const RECIPE_SCHEMA: &str = "synth.glyph-recipe.v1";
const STUDIO_VIEW_SCHEMA: &str = "synth.glyph-studio-view.v1";
const QUESTION_BYTES_MAX: usize = 512;
const TITLE_BYTES_MAX: usize = 96;
const PATH_SEGMENTS_MAX: usize = 6;
const SELECT_FIELDS_MAX: usize = 32;
const WIDTH_MIN: u16 = 20;
const WIDTH_MAX: u16 = 512;
const MAX_ROWS_CAP: u16 = 4096;
const STUDIO_ITEMS_MAX: usize = 64;
const STUDIO_STEP_MAX: u32 = 100_000;
const STUDIO_WINDOW_MAX: u16 = 64;
const STUDIO_COLUMNS_MAX: u16 = 12;
const STUDIO_BEAT_HOLD_MS_MAX: u32 = 60_000;
const STUDIO_REF_BYTES_MAX: usize = 256;

/// Idempotent SQLite projection of verified authored views scoped per run.
pub(crate) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS authored_views_v1(
    run TEXT NOT NULL REFERENCES runs,
    view_id TEXT NOT NULL,
    owner_role TEXT NOT NULL,
    source TEXT NOT NULL,
    recipe_id TEXT NOT NULL,
    recipe_digest TEXT NOT NULL,
    report_sha256 TEXT NOT NULL,
    brief_id TEXT NOT NULL,
    brief_proof_sha256 TEXT NOT NULL,
    panel_spec TEXT NOT NULL,
    revision INTEGER NOT NULL,
    PRIMARY KEY(run, view_id)
);";

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum EvidenceMode {
    DeterministicReplay,
    LiveBeamQualification,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum Presentation {
    Table,
    Paired,
    Grouped,
    Summary,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct RecipeV1 {
    schema: String,
    recipe_id: String,
    #[serde(default = "default_version")]
    version: u32,
    title: String,
    source_path: Vec<String>,
    key_field: String,
    reference_field: String,
    select: Vec<String>,
    #[serde(default)]
    filters: Option<Box<RawValue>>,
    #[serde(default)]
    group_by: Option<Box<RawValue>>,
    #[serde(default)]
    order_by: Option<Box<RawValue>>,
    #[serde(default)]
    paired: Option<Box<RawValue>>,
    #[serde(default)]
    presentation: Option<Presentation>,
    #[serde(default)]
    mark_kind: Option<String>,
    #[serde(default)]
    max_rows: Option<u16>,
    #[serde(default)]
    description: Option<String>,
}

#[derive(Debug, Deserialize)]
struct SchemaTag {
    schema: String,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct StudioBeatV1 {
    #[serde(default)]
    step: Option<u32>,
    #[serde(default)]
    trial: Option<String>,
    #[serde(default)]
    milestone: Option<String>,
    #[serde(default)]
    ghost: Option<String>,
    #[serde(default, rename = "saliency")]
    _saliency: Option<bool>,
    #[serde(default)]
    viewport_mode: Option<String>,
    #[serde(default)]
    filter_expr: Option<String>,
    #[serde(default)]
    label: Option<String>,
    #[serde(default)]
    hold_ms: Option<u32>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct StudioParamsV1 {
    #[serde(default)]
    baseline_source: Option<String>,
    #[serde(default)]
    candidate_source: Option<String>,
    #[serde(default)]
    baseline_arm: Option<String>,
    #[serde(default)]
    candidate_arm: Option<String>,
    #[serde(default)]
    seed: Option<String>,
    #[serde(default)]
    seeds: Option<Vec<String>>,
    #[serde(default)]
    achievements: Option<Vec<String>>,
    #[serde(default)]
    rollout_refs: Option<BTreeMap<String, Vec<String>>>,
    #[serde(default)]
    step: Option<u32>,
    #[serde(default)]
    window: Option<u16>,
    #[serde(default)]
    columns: Option<u16>,
    #[serde(default)]
    filter_expr: Option<String>,
    #[serde(default)]
    link_group: Option<String>,
    #[serde(default)]
    mark_kind: Option<String>,
    #[serde(default)]
    storyboard_id: Option<String>,
    #[serde(default)]
    beats: Option<Vec<StudioBeatV1>>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct StudioViewV1 {
    schema: String,
    view_id: String,
    #[serde(default = "default_version")]
    version: u32,
    title: String,
    kind: String,
    params: StudioParamsV1,
    #[serde(default)]
    description: Option<String>,
}

struct ValidatedView {
    id: String,
    title: String,
    presentation: Presentation,
    source_fields: Vec<String>,
    digest: String,
}

const fn default_version() -> u32 {
    1
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct VerificationReceipt {
    passed: bool,
    report_sha256: String,
    widths_checked: Vec<u16>,
    surfaces_checked: Vec<String>,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct BriefRef {
    brief_id: String,
    proof_sha256: String,
    blob_relative_path: String,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct Args {
    view_id: String,
    question: String,
    source: String,
    evidence_mode: EvidenceMode,
    cursor: u64,
    recipe: Box<RawValue>,
    recipe_digest: String,
    verification: VerificationReceipt,
    brief_ref: BriefRef,
}

#[derive(Serialize)]
struct PanelSpec<'a> {
    view_id: &'a str,
    source: &'a str,
    recipe_id: &'a str,
    recipe_sha256: &'a str,
    title: &'a str,
    presentation: Presentation,
    source_fields: &'a [String],
    evidence_mode: EvidenceMode,
    cursor: u64,
    revision: i64,
}

#[derive(Serialize)]
struct AuthoredFact<'a> {
    owner_role: &'a str,
    view_id: &'a str,
    source: &'a str,
    question: &'a str,
    recipe_id: &'a str,
    recipe_digest: &'a str,
    verification_passed: bool,
    report_sha256: &'a str,
    brief_ref: &'a BriefRef,
    panel_spec: &'a PanelSpec<'a>,
    revision: i64,
}

#[derive(Serialize)]
struct AuthorReceipt<'a> {
    view_id: &'a str,
    recipe_id: &'a str,
    recipe_digest: &'a str,
    verification_passed: bool,
    brief_ref: &'a BriefRef,
    panel_spec: &'a PanelSpec<'a>,
    revision: i64,
    seq: i64,
}

fn clean_text(value: &str, max_bytes: usize, allow_empty: bool) -> bool {
    (allow_empty || !value.trim().is_empty())
        && value.len() <= max_bytes
        && !value.chars().any(|ch| {
            matches!(ch, '\x1b' | '\u{9b}' | '\u{9d}')
                || ((ch as u32) < 32 && ch != '\t')
                || (127..=159).contains(&(ch as u32))
        })
}

fn valid_ident(value: &str) -> bool {
    let mut chars = value.chars();
    chars
        .next()
        .is_some_and(|ch| ch.is_ascii_alphabetic() || ch == '_')
        && value.len() <= 64
        && chars.all(|ch| ch.is_ascii_alphanumeric() || ch == '_')
}

fn valid_relative_path(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 512
        && !value.starts_with(['/', '\\', '~'])
        && !value.contains('\\')
        && clean_text(value, 512, false)
        && value.split('/').all(|seg| !matches!(seg, "" | "." | ".."))
}

fn sha256_hex(bytes: &[u8]) -> String {
    let digest = Sha256::digest(bytes);
    let mut out = String::with_capacity(64);
    for byte in digest {
        use std::fmt::Write as _;
        let _ = write!(&mut out, "{byte:02x}");
    }
    out
}

fn valid_distinct_texts(values: &[String], max_bytes: usize) -> bool {
    if !(1..=STUDIO_ITEMS_MAX).contains(&values.len()) {
        return false;
    }
    let mut seen = HashSet::with_capacity(values.len());
    values
        .iter()
        .all(|item| clean_text(item, max_bytes, false) && seen.insert(item.as_str()))
}

fn valid_studio_mark_kind(mark: &str) -> bool {
    matches!(
        mark,
        "spark_line"
            | "thin_bar_list"
            | "upset_matrix"
            | "percentile"
            | "kde_curve"
            | "occluded_ridge"
            | "density_beeswarm"
            | "survival_km"
            | "radial_chord"
            | "alluvial_flow"
            | "quantile_whiskers"
            | "isolines"
            | "craftax.terrain_map"
            | "dspy.compile_span"
    )
}

fn valid_studio_beat(beat: &StudioBeatV1) -> bool {
    beat.step.is_none_or(|s| s <= STUDIO_STEP_MAX)
        && beat.trial.as_deref().is_none_or(|v| clean_text(v, 128, false))
        && beat.milestone.as_deref().is_none_or(|v| clean_text(v, 128, false))
        && beat.ghost.as_deref().is_none_or(|v| clean_text(v, 128, false))
        && beat.filter_expr.as_deref().is_none_or(|v| clean_text(v, 128, false))
        && beat
            .viewport_mode
            .as_deref()
            .is_none_or(|v| matches!(v, "tactical" | "minimap" | "raster" | "wall_5x2"))
        && beat.label.as_deref().is_none_or(|v| clean_text(v, 128, true))
        && beat.hold_ms.is_none_or(|ms| ms <= STUDIO_BEAT_HOLD_MS_MAX)
}

fn validate_recipe(raw: &RawValue, digest: String) -> Option<ValidatedView> {
    let recipe: RecipeV1 = serde_json::from_str(raw.get()).ok()?;
    if recipe.schema != RECIPE_SCHEMA
        || !valid_panel_id(&recipe.recipe_id)
        || recipe.version < 1
        || !clean_text(&recipe.title, TITLE_BYTES_MAX, false)
        || !(1..=PATH_SEGMENTS_MAX).contains(&recipe.source_path.len())
        || !recipe.source_path.iter().all(|seg| valid_ident(seg))
        || !valid_ident(&recipe.key_field)
        || !valid_ident(&recipe.reference_field)
        || recipe.key_field == recipe.reference_field
        || !(1..=SELECT_FIELDS_MAX).contains(&recipe.select.len())
        || !recipe.select.iter().all(|field| valid_ident(field))
        || recipe
            .select
            .iter()
            .any(|field| field == &recipe.key_field || field == &recipe.reference_field)
        || recipe
            .mark_kind
            .as_deref()
            .is_some_and(|mark| !clean_text(mark, 64, false))
        || recipe.max_rows.is_some_and(|rows| !(1..=MAX_ROWS_CAP).contains(&rows))
        || recipe
            .description
            .as_deref()
            .is_some_and(|desc| !clean_text(desc, QUESTION_BYTES_MAX, true))
    {
        return None;
    }
    let mut unique = HashSet::with_capacity(recipe.select.len());
    if !recipe.select.iter().all(|field| unique.insert(field.as_str())) {
        return None;
    }
    Some(ValidatedView {
        id: recipe.recipe_id,
        title: recipe.title,
        presentation: recipe.presentation.unwrap_or(Presentation::Table),
        source_fields: recipe.select,
        digest,
    })
}

fn validate_studio_view(raw: &RawValue, digest: String) -> Option<ValidatedView> {
    let view: StudioViewV1 = serde_json::from_str(raw.get()).ok()?;
    let params = &view.params;
    let valid_kind = matches!(
        view.kind.as_str(),
        "achievement_diff" | "aligned_rollouts" | "step_scrubber" | "filmstrip" | "heatmap" | "storyboard"
    );
    if view.schema != STUDIO_VIEW_SCHEMA
        || !valid_panel_id(&view.view_id)
        || !(1..=STUDIO_STEP_MAX).contains(&view.version)
        || !clean_text(&view.title, TITLE_BYTES_MAX, false)
        || !valid_kind
        || view
            .description
            .as_deref()
            .is_some_and(|desc| !clean_text(desc, QUESTION_BYTES_MAX, true))
        || params.baseline_source.as_deref().is_some_and(|v| !clean_text(v, 128, false))
        || params.candidate_source.as_deref().is_some_and(|v| !clean_text(v, 128, false))
        || params.baseline_arm.as_deref().is_some_and(|v| !clean_text(v, 80, false))
        || params.candidate_arm.as_deref().is_some_and(|v| !clean_text(v, 80, false))
        || params.seed.as_deref().is_some_and(|v| !clean_text(v, 95, false))
        || params.filter_expr.as_deref().is_some_and(|v| !clean_text(v, 128, false))
        || params.link_group.as_deref().is_some_and(|v| !clean_text(v, 64, false))
        || params.seeds.as_deref().is_some_and(|v| !valid_distinct_texts(v, 95))
        || params.achievements.as_deref().is_some_and(|v| !valid_distinct_texts(v, 64))
        || params.rollout_refs.as_ref().is_some_and(|refs| {
            refs.len() > STUDIO_ITEMS_MAX
                || refs.iter().any(|(seed, pair)| {
                    !clean_text(seed, 95, false)
                        || pair.len() != 2
                        || pair.iter().any(|entry| !clean_text(entry, STUDIO_REF_BYTES_MAX, false))
                })
        })
        || params.step.is_some_and(|v| v > STUDIO_STEP_MAX)
        || params.window.is_some_and(|v| !(1..=STUDIO_WINDOW_MAX).contains(&v))
        || params.columns.is_some_and(|v| !(1..=STUDIO_COLUMNS_MAX).contains(&v))
        || params.mark_kind.as_deref().is_some_and(|v| !valid_studio_mark_kind(v))
        || params.storyboard_id.as_deref().is_some_and(|v| !valid_panel_id(v))
        || params.beats.as_deref().is_some_and(|beats| {
            !(1..=STUDIO_ITEMS_MAX).contains(&beats.len()) || !beats.iter().all(valid_studio_beat)
        })
        || (matches!(view.kind.as_str(), "aligned_rollouts" | "step_scrubber") && params.seed.is_none())
        || (view.kind == "storyboard" && params.beats.is_none())
    {
        return None;
    }
    let presentation = if matches!(view.kind.as_str(), "achievement_diff" | "aligned_rollouts" | "step_scrubber") {
        Presentation::Paired
    } else {
        Presentation::Summary
    };
    Some(ValidatedView {
        id: view.view_id,
        title: view.title,
        presentation,
        source_fields: vec![view.kind],
        digest,
    })
}

fn validate_args(args: &Args) -> Option<ValidatedView> {
    if !valid_panel_id(&args.view_id)
        || !clean_text(&args.question, QUESTION_BYTES_MAX, false)
        || !valid_slug(&args.source)
        || !valid_sha256_hex(&args.recipe_digest)
        || !args.verification.passed
        || !valid_sha256_hex(&args.verification.report_sha256)
        || args.verification.widths_checked.is_empty()
        || args
            .verification
            .widths_checked
            .iter()
            .any(|w| !(WIDTH_MIN..=WIDTH_MAX).contains(w))
        || args.verification.surfaces_checked.is_empty()
        || args
            .verification
            .surfaces_checked
            .iter()
            .any(|s| !matches!(s.as_str(), "shell" | "synth_code" | "rex"))
        || !valid_slug(&args.brief_ref.brief_id)
        || !valid_sha256_hex(&args.brief_ref.proof_sha256)
        || !valid_relative_path(&args.brief_ref.blob_relative_path)
    {
        return None;
    }
    let canon = canonical(&args.recipe).ok()?;
    let digest = sha256_hex(canon.get().as_bytes());
    if digest != args.recipe_digest {
        return None;
    }
    let tag: SchemaTag = serde_json::from_str(args.recipe.get()).ok()?;
    match tag.schema.as_str() {
        RECIPE_SCHEMA => validate_recipe(&args.recipe, digest),
        STUDIO_VIEW_SCHEMA => validate_studio_view(&args.recipe, digest),
        _ => None,
    }
}

fn handler(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    let Ok(args) = serde_json::from_str::<Args>(call.arguments) else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    let Some(view) = validate_args(&args) else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    let registered: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM surface_sources WHERE run=?1 AND source=?2)",
        params![step.run, &args.source],
        |row| row.get(0),
    )?;
    if !registered {
        return Ok(refused(ToolRefusalCode::UiTargetUnknown));
    }
    once(tx, step, call, |_| {
        let prior_rev: Option<i64> = tx
            .query_row(
                "SELECT revision FROM authored_views_v1 WHERE run=?1 AND view_id=?2",
                params![step.run, &args.view_id],
                |row| row.get(0),
            )
            .optional()?;
        let revision = prior_rev.unwrap_or(0) + 1;
        let panel_spec = PanelSpec {
            view_id: &args.view_id,
            source: &args.source,
            recipe_id: &view.id,
            recipe_sha256: &view.digest,
            title: &view.title,
            presentation: view.presentation,
            source_fields: &view.source_fields,
            evidence_mode: args.evidence_mode,
            cursor: args.cursor,
            revision,
        };
        let panel_spec_json = canonical(&panel_spec)?;
        tx.execute(
            "INSERT INTO authored_views_v1(
                run, view_id, owner_role, source, recipe_id, recipe_digest,
                report_sha256, brief_id, brief_proof_sha256, panel_spec, revision
             ) VALUES(?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11)
             ON CONFLICT(run, view_id) DO UPDATE SET
                owner_role=excluded.owner_role,
                source=excluded.source,
                recipe_id=excluded.recipe_id,
                recipe_digest=excluded.recipe_digest,
                report_sha256=excluded.report_sha256,
                brief_id=excluded.brief_id,
                brief_proof_sha256=excluded.brief_proof_sha256,
                panel_spec=excluded.panel_spec,
                revision=excluded.revision",
            params![
                step.run,
                &args.view_id,
                step.actor,
                &args.source,
                &view.id,
                &view.digest,
                &args.verification.report_sha256,
                &args.brief_ref.brief_id,
                &args.brief_ref.proof_sha256,
                panel_spec_json.get(),
                revision,
            ],
        )?;
        let fact = AuthoredFact {
            owner_role: step.actor,
            view_id: &args.view_id,
            source: &args.source,
            question: &args.question,
            recipe_id: &view.id,
            recipe_digest: &view.digest,
            verification_passed: true,
            report_sha256: &args.verification.report_sha256,
            brief_ref: &args.brief_ref,
            panel_spec: &panel_spec,
            revision,
        };
        let seq = append_explicit(
            tx,
            step.run,
            AUTHORED_KIND,
            step.cause,
            &fact,
            FactMetadata {
                actor: ActorRef::Agent(step.actor),
                cause: CauseRef::Turn(step.turn),
                subject: SubjectId::Run(step.run),
                turn: Some(step.turn),
                kind_version: 1,
            },
        )?;
        complete(&AuthorReceipt {
            view_id: &args.view_id,
            recipe_id: &view.id,
            recipe_digest: &view.digest,
            verification_passed: true,
            brief_ref: &args.brief_ref,
            panel_spec: &panel_spec,
            revision,
            seq,
        })
    })
}

/// Visualizer lane tool registered in `agent_tools::LANE_TOOLS`.
pub(crate) const AUTHOR_GLYPH_VIEW: LaneTool = LaneTool {
    name: "author_glyph_view",
    description: "Register a verified synth.glyph-recipe.v1 or synth.glyph-studio-view.v1 research view for a registered source with its canonical SHA-256 digest, verification receipt, and stored InsightBrief reference. Fails closed on unverified, tampered, unsafe, or unregistered inputs.",
    parameters: SCHEMA_JSON,
    handler,
};

const SCHEMA_JSON: &str = r#"{"type":"object","additionalProperties":false,"required":["view_id","question","source","evidence_mode","cursor","recipe","recipe_digest","verification","brief_ref"],"properties":{"view_id":{"type":"string","minLength":1,"maxLength":64},"question":{"type":"string","minLength":1,"maxLength":512},"source":{"type":"string","minLength":1,"maxLength":128},"evidence_mode":{"type":"string","enum":["deterministic_replay","live_beam_qualification"]},"cursor":{"type":"integer","minimum":0},"recipe":{"type":"object","additionalProperties":false,"required":["schema","title"],"properties":{"schema":{"type":"string","enum":["synth.glyph-recipe.v1","synth.glyph-studio-view.v1"]},"recipe_id":{"type":"string","minLength":1,"maxLength":64},"view_id":{"type":"string","minLength":1,"maxLength":64},"version":{"type":"integer","minimum":1},"title":{"type":"string","minLength":1,"maxLength":96},"kind":{"type":"string","enum":["achievement_diff","aligned_rollouts","step_scrubber","filmstrip","heatmap","storyboard"]},"params":{"type":"object","additionalProperties":false,"properties":{"baseline_source":{"type":"string","minLength":1,"maxLength":128},"candidate_source":{"type":"string","minLength":1,"maxLength":128},"baseline_arm":{"type":"string","minLength":1,"maxLength":80},"candidate_arm":{"type":"string","minLength":1,"maxLength":80},"seed":{"type":"string","minLength":1,"maxLength":95},"seeds":{"type":"array","minItems":1,"maxItems":64,"items":{"type":"string","minLength":1,"maxLength":95}},"achievements":{"type":"array","minItems":1,"maxItems":64,"items":{"type":"string","minLength":1,"maxLength":64}},"rollout_refs":{"type":"object","maxProperties":64,"additionalProperties":{"type":"array","minItems":2,"maxItems":2,"items":{"type":"string","minLength":1,"maxLength":256}}},"step":{"type":"integer","minimum":0,"maximum":100000},"window":{"type":"integer","minimum":1,"maximum":64},"columns":{"type":"integer","minimum":1,"maximum":12},"filter_expr":{"type":"string","minLength":1,"maxLength":128},"link_group":{"type":"string","minLength":1,"maxLength":64},"mark_kind":{"type":["string","null"],"maxLength":64},"storyboard_id":{"type":"string","minLength":1,"maxLength":64},"beats":{"type":"array","minItems":1,"maxItems":64,"items":{"type":"object","additionalProperties":false,"properties":{"step":{"type":"integer","minimum":0,"maximum":100000},"trial":{"type":"string","minLength":1,"maxLength":128},"milestone":{"type":"string","minLength":1,"maxLength":128},"ghost":{"type":"string","minLength":1,"maxLength":128},"saliency":{"type":"boolean"},"viewport_mode":{"type":"string","enum":["tactical","minimap","raster","wall_5x2"]},"filter_expr":{"type":"string","minLength":1,"maxLength":128},"label":{"type":"string","maxLength":128},"hold_ms":{"type":"integer","minimum":0,"maximum":60000}}}}}},"source_path":{"type":"array","minItems":1,"maxItems":6,"items":{"type":"string","minLength":1,"maxLength":64}},"key_field":{"type":"string","minLength":1,"maxLength":64},"reference_field":{"type":"string","minLength":1,"maxLength":64},"select":{"type":"array","minItems":1,"maxItems":32,"items":{"type":"string","minLength":1,"maxLength":64}},"filters":{"type":"array","maxItems":16,"items":{"type":"object"}},"group_by":{"type":["object","null"]},"order_by":{"type":"array","maxItems":8,"items":{"type":"object"}},"paired":{"type":["object","null"]},"presentation":{"type":"string","enum":["table","paired","grouped","summary"]},"mark_kind":{"type":["string","null"],"maxLength":64},"max_rows":{"type":"integer","minimum":1,"maximum":4096},"description":{"type":"string","maxLength":512}}},"recipe_digest":{"type":"string","minLength":64,"maxLength":64},"verification":{"type":"object","additionalProperties":false,"required":["passed","report_sha256","widths_checked","surfaces_checked"],"properties":{"passed":{"type":"boolean"},"report_sha256":{"type":"string","minLength":64,"maxLength":64},"widths_checked":{"type":"array","minItems":1,"items":{"type":"integer","minimum":20,"maximum":512}},"surfaces_checked":{"type":"array","minItems":1,"items":{"type":"string","enum":["shell","synth_code","rex"]}}}},"brief_ref":{"type":"object","additionalProperties":false,"required":["brief_id","proof_sha256","blob_relative_path"],"properties":{"brief_id":{"type":"string","minLength":1,"maxLength":128},"proof_sha256":{"type":"string","minLength":64,"maxLength":64},"blob_relative_path":{"type":"string","minLength":1,"maxLength":512}}}}}"#;

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::{Value, json};

    const SHA_A: &str = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    const SHA_B: &str = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";

    fn wrap_args(view: &Value) -> Result<Args> {
        let raw = RawValue::from_string(serde_json::to_string(view)?)?;
        let digest = sha256_hex(canonical(&raw)?.get().as_bytes());
        let payload = json!({
            "view_id": "studio-diff-1",
            "question": "Which seeds lost collect_wood?",
            "source": "craftax-live",
            "evidence_mode": "deterministic_replay",
            "cursor": 5,
            "recipe": view,
            "recipe_digest": digest,
            "verification": {
                "passed": true,
                "report_sha256": SHA_A,
                "widths_checked": [48, 80, 96],
                "surfaces_checked": ["shell", "synth_code", "rex"]
            },
            "brief_ref": {
                "brief_id": "brief-studio-1",
                "proof_sha256": SHA_B,
                "blob_relative_path": format!("blobs/22/{SHA_B}.json")
            }
        });
        Ok(serde_json::from_value(payload)?)
    }

    fn assert_arrays_have_items(node: &Value) {
        match node {
            Value::Object(map) => {
                if map.get("type").and_then(Value::as_str) == Some("array") {
                    assert!(map.contains_key("items"), "array schema missing items: {node}");
                }
                for child in map.values() {
                    assert_arrays_have_items(child);
                }
            }
            Value::Array(items) => {
                for child in items {
                    assert_arrays_have_items(child);
                }
            }
            _ => {}
        }
    }

    #[test]
    fn studio_view_v1_validates_and_fails_closed() -> Result<()> {
        let schema: Value = serde_json::from_str(SCHEMA_JSON)?;
        assert_arrays_have_items(&schema);

        let valid = json!({
            "schema": STUDIO_VIEW_SCHEMA,
            "view_id": "wood-diff",
            "version": 1,
            "title": "Wood diff",
            "kind": "achievement_diff",
            "params": {
                "baseline_arm": "harvest",
                "candidate_arm": "idle",
                "rollout_refs": {"17": ["17/harvest.json", "17/idle.json"]}
            }
        });
        let parsed = validate_args(&wrap_args(&valid)?)
            .ok_or_else(|| anyhow::anyhow!("valid studio view was refused"))?;
        assert_eq!(parsed.id, "wood-diff");
        assert_eq!(parsed.presentation, Presentation::Paired);
        assert_eq!(parsed.source_fields, vec!["achievement_diff"]);

        for invalid in [
            json!({"schema": STUDIO_VIEW_SCHEMA, "view_id": "s1", "title": "No seed", "kind": "aligned_rollouts", "params": {}}),
            json!({"schema": STUDIO_VIEW_SCHEMA, "view_id": "s2", "title": "Bad kind", "kind": "invented", "params": {}}),
            json!({"schema": STUDIO_VIEW_SCHEMA, "view_id": "s3", "title": "Local key", "kind": "achievement_diff", "params": {"draft_text": "x"}}),
            json!({"schema": STUDIO_VIEW_SCHEMA, "view_id": "s4", "title": "Bad ref pair", "kind": "achievement_diff", "params": {"rollout_refs": {"17": ["only-one"]}}}),
            json!({"schema": "synth.glyph-unknown.v1", "view_id": "s5", "title": "Bad schema", "kind": "achievement_diff", "params": {}}),
        ] {
            assert!(
                validate_args(&wrap_args(&invalid)?).is_none(),
                "expected refusal for {invalid}"
            );
        }
        Ok(())
    }
}
