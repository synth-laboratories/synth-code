//! Unit tests for `author_glyph_view` (SYN-6504) and `run_bounded_comparison` (SYN-6506).

use anyhow::{Result, bail};
use rusqlite::Connection;
use serde_json::json;
use sha2::{Digest, Sha256};

use crate::agent_tools::{author_view, bounded_comparison};
use crate::journal::{append_test_fact, open};
use crate::profile_agents::{ToolCatalog, defaults, store};
use crate::provider_receipt::canonical;
use crate::tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRefusalCode, ToolRegistry, ToolSurface, catalog_names};

const RUN: &str = "run-second-moment";
const SHA_A: &str = "1111111111111111111111111111111111111111111111111111111111111111";
const SHA_B: &str = "2222222222222222222222222222222222222222222222222222222222222222";
const SHA_C: &str = "3333333333333333333333333333333333333333333333333333333333333333";

#[expect(clippy::disallowed_types, reason = "tests build and inspect tool JSON envelopes")]
type WireJson = serde_json::Value;

struct TempDir(std::path::PathBuf);

impl TempDir {
    fn new(prefix: &str) -> Result<Self> {
        static SEQ: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
        let n = SEQ.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
        let nanos = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos();
        let path = std::env::temp_dir().join(format!("{prefix}-{}-{nanos}-{n}", std::process::id()));
        std::fs::create_dir_all(&path)?;
        Ok(Self(path))
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

fn setup() -> Result<(TempDir, Connection)> {
    let dir = TempDir::new("second-moment")?;
    let db = open(&dir.0)?;
    let tx = db.unchecked_transaction()?;
    tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
    tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
    let cause = append_test_fact(&tx, RUN, "run.started", 0, json!({}))?;
    tx.execute("INSERT INTO turns VALUES(?,?,'side',?,NULL)", rusqlite::params![RUN, "turn-1", cause])?;
    tx.execute(
        "INSERT INTO surface_sources(run,source,registration,seq) VALUES(?1,?2,?3,?4)",
        rusqlite::params![RUN, "craftax-live", r#"{"source":"craftax-live","plugin":"glyph"}"#, cause],
    )?;
    let catalog = ToolCatalog::new(catalog_names());
    store::seed(&tx, RUN, &defaults()?, &catalog, &store::ChangeActor::User)?;
    store::begin_turn(&tx, RUN, "turn-1")?;
    tx.commit()?;
    Ok((dir, db))
}

fn sha(val: &WireJson) -> Result<String> {
    let raw = canonical(val)?;
    let digest = Sha256::digest(raw.get().as_bytes());
    Ok(digest.iter().map(|b| format!("{b:02x}")).collect())
}

fn call_tool(db: &Connection, actor: &str, call_id: &str, name: &str, args: &WireJson) -> Result<ToolDispatch> {
    let tx = db.unchecked_transaction()?;
    let reg = ToolRegistry::new(ToolSurface::WorkspaceAndAgent);
    let step = StepContext {
        run: RUN,
        turn: "turn-1",
        actor,
        identity: "id-1",
        step: 1,
        cause: 1,
    };
    let encoded = serde_json::to_string(args)?;
    let out = reg.dispatch(&tx, &step, &ToolCall { call_id, name, arguments: &encoded })?;
    tx.commit()?;
    Ok(out)
}

#[test]
fn author_glyph_view_grants_verification_and_tamper_refusal() -> Result<()> {
    let (_dir, db) = setup()?;
    let recipe = json!({
        "schema": "synth.glyph-recipe.v1",
        "recipe_id": "iron-drop",
        "title": "Iron vs Reward",
        "source_path": ["rows"],
        "key_field": "world",
        "reference_field": "ref",
        "select": ["reward", "iron"],
        "presentation": "table"
    });
    let digest = sha(&recipe)?;
    let args = json!({
        "view_id": "iron-view-1",
        "question": "Why does mean reward rise while iron drops?",
        "source": "craftax-live",
        "evidence_mode": "deterministic_replay",
        "cursor": 10,
        "recipe": recipe,
        "recipe_digest": digest,
        "verification": {
            "passed": true,
            "report_sha256": SHA_A,
            "widths_checked": [48, 80, 96],
            "surfaces_checked": ["shell", "synth_code", "rex"]
        },
        "brief_ref": {
            "brief_id": "brief-iron-1",
            "proof_sha256": SHA_B,
            "blob_relative_path": format!("blobs/22/{SHA_B}.json")
        }
    });

    // Advisor is not granted author_glyph_view.
    let denied = call_tool(&db, "advisor", "c0", "author_glyph_view", &args)?;
    assert_eq!(denied, crate::tool_registry::refused(ToolRefusalCode::ToolNotGranted));

    // Unverified recipe fails closed.
    let mut unverified = args.clone();
    unverified["verification"]["passed"] = json!(false);
    assert_eq!(
        call_tool(&db, "visualizer", "c1", "author_glyph_view", &unverified)?,
        crate::tool_registry::refused(ToolRefusalCode::ToolArgumentsInvalid)
    );

    // Tampered digest fails closed.
    let mut tampered = args.clone();
    tampered["recipe_digest"] = json!(SHA_C);
    assert_eq!(
        call_tool(&db, "visualizer", "c2", "author_glyph_view", &tampered)?,
        crate::tool_registry::refused(ToolRefusalCode::ToolArgumentsInvalid)
    );

    // Valid call commits fact and projection for Visualizer.
    let ToolDispatch::Completed { output_json } = call_tool(&db, "visualizer", "c3", "author_glyph_view", &args)? else {
        bail!("expected author_glyph_view to complete");
    };
    let envelope: WireJson = serde_json::from_str(&output_json)?;
    assert_eq!(envelope["status"], "complete", "{envelope}");
    let parsed = &envelope["output"];
    assert_eq!(parsed["view_id"], "iron-view-1");
    assert_eq!(parsed["verification_passed"], true);
    assert_eq!(parsed["recipe_digest"], digest);
    let count: i64 = db.query_row(
        "SELECT COUNT(*) FROM events WHERE run=? AND kind=?",
        rusqlite::params![RUN, author_view::AUTHORED_KIND],
        |row| row.get(0),
    )?;
    assert_eq!(count, 1);
    Ok(())
}

#[test]
fn run_bounded_comparison_enforces_grants_bounds_restore_and_idempotency() -> Result<()> {
    let (_dir, db) = setup()?;
    let args = json!({
        "operation_id": "cmp-op-1",
        "selection_id": "sel-1",
        "trial_id": "trial-7",
        "selection_revision_sha256": SHA_A,
        "preview_digest_sha256": SHA_B,
        "metric": "reward",
        "confirmation_metric": "reward",
        "unit": "score",
        "execution_mode": "checkpoint_continuation",
        "restore_semantics": "exact_checkpoint",
        "expected_restore_semantics": "exact_checkpoint",
        "max_trials": 8,
        "trial_count": 4,
        "max_wall_seconds": 300,
        "estimated_wall_seconds": 60,
        "max_cost_usd_micros": 5_000_000,
        "estimated_cost_usd_micros": 1_000_000,
        "brief_ref": {
            "brief_id": "brief-cmp-1",
            "proof_sha256": SHA_C,
            "blob_relative_path": format!("blobs/33/{SHA_C}.json")
        }
    });

    assert_eq!(
        call_tool(&db, "visualizer", "v1", "run_bounded_comparison", &args)?,
        crate::tool_registry::refused(ToolRefusalCode::ToolNotGranted)
    );

    let mut over_trials = args.clone();
    over_trials["trial_count"] = json!(9);
    assert_eq!(
        call_tool(&db, "core", "k1", "run_bounded_comparison", &over_trials)?,
        crate::tool_registry::refused(ToolRefusalCode::ToolArgumentsInvalid)
    );

    let mut cross_metric = args.clone();
    cross_metric["confirmation_metric"] = json!("iron_rate");
    assert_eq!(
        call_tool(&db, "core", "k2", "run_bounded_comparison", &cross_metric)?,
        crate::tool_registry::refused(ToolRefusalCode::ToolArgumentsInvalid)
    );

    let mut bad_restore = args.clone();
    bad_restore["restore_semantics"] = json!("none");
    bad_restore["expected_restore_semantics"] = json!("none");
    assert_eq!(
        call_tool(&db, "core", "k3", "run_bounded_comparison", &bad_restore)?,
        crate::tool_registry::refused(ToolRefusalCode::ToolArgumentsInvalid)
    );

    let ToolDispatch::Completed { output_json } = call_tool(&db, "core", "k4", "run_bounded_comparison", &args)? else {
        bail!("expected run_bounded_comparison to complete");
    };
    let first_env: WireJson = serde_json::from_str(&output_json)?;
    assert_eq!(first_env["status"], "complete", "{first_env}");
    let first = &first_env["output"];
    assert_eq!(first["replayed"], false);

    let ToolDispatch::Completed { output_json: replay_json } =
        call_tool(&db, "core", "k5", "run_bounded_comparison", &args)?
    else {
        bail!("expected idempotent replay to complete");
    };
    let replay_env: WireJson = serde_json::from_str(&replay_json)?;
    let replay = &replay_env["output"];
    assert_eq!(replay["replayed"], true);
    assert_eq!(replay["seq"], first["seq"]);

    let mut conflict = args;
    conflict["trial_count"] = json!(5);
    assert_eq!(
        call_tool(&db, "core", "k6", "run_bounded_comparison", &conflict)?,
        crate::tool_registry::refused(ToolRefusalCode::ToolArgumentsInvalid)
    );

    let count: i64 = db.query_row(
        "SELECT COUNT(*) FROM events WHERE run=? AND kind=?",
        rusqlite::params![RUN, bounded_comparison::COMPARISON_RECORDED_KIND],
        |row| row.get(0),
    )?;
    assert_eq!(count, 1);
    Ok(())
}
