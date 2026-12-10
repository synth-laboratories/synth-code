//! Template validation and the unchanged wake for roles without judge items.
use crate::profile_agents::{AgentRefusal, parse, validate_shape};

const FIXTURE: &str = include_str!("routing_tests/advisor_profile.json");

#[test]
fn the_fixture_templates_validate_and_a_malformed_template_is_refused() -> anyhow::Result<()> {
    let entries = parse(FIXTURE)?;
    validate_shape(&entries)?;
    let broken = FIXTURE.replacen(r#""type": "new_best""#, r#""type": "new_bset""#, 1);
    let Err(refusal) = validate_shape(&parse(&broken)?) else {
        anyhow::bail!("a malformed template validated");
    };
    assert!(
        matches!(&refusal, AgentRefusal::InvalidMonitorTemplate { agent, id, .. } if agent == "advisor" && id == "{target}-new-best"),
        "{refusal:?}"
    );
    Ok(())
}

#[test]
fn a_template_fills_every_target_placeholder() -> anyhow::Result<()> {
    let entries = parse(FIXTURE)?;
    let template = &entries[0].monitor_templates[0];
    let (id, spec) = template.instantiate("hc-9");
    assert_eq!(id, "hc-9-new-best");
    assert_eq!(spec["source"]["run"], serde_json::json!("hc-9"));
    assert!(!spec.to_string().contains(crate::profile_agents::TEMPLATE_TARGET));
    Ok(())
}

mod gating {
    use super::super::{JudgeContext, judge_context, woken_text};
    use crate::profile_agents::{AgentEntry, ToolCatalog, parse, store};
    use anyhow::Result;
    use serde_json::{Value, json};

    const RUN: &str = "side-judge-gating";

    struct Journal {
        dir: std::path::PathBuf,
        db: rusqlite::Connection,
    }

    impl Drop for Journal {
        fn drop(&mut self) {
            drop(std::fs::remove_dir_all(&self.dir));
        }
    }

    fn journal(label: &str) -> Result<Journal> {
        let dir = std::env::temp_dir().join(format!(
            "side-judge-{label}-{}-{}",
            std::process::id(),
            std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
        ));
        std::fs::create_dir_all(&dir)?;
        std::fs::write(dir.join("synth-code.toml"), crate::agent_tools::policy_with_side_grant("")?)?;
        let db = crate::journal::open(&dir)?;
        db.execute("INSERT INTO runs VALUES(?)", [RUN])?;
        Ok(Journal { dir, db })
    }

    fn advisor(items: &[&str]) -> Result<AgentEntry> {
        let text = json!([{"name":"advisor","role":"side","enabled":true,"prompt":{"inline":{"text":"judge"}},
            "tools":[],"wake":{"cadence":"none","signals":[]},"context":{"items":items},
            "grants":{"queue_to":[],"revise_others":false,"workspace_write":false}}]);
        Ok(parse(&text.to_string())?.remove(0))
    }

    /// Which judge items a context carries, in declaration order.
    fn carried(context: &JudgeContext) -> [bool; 3] {
        [context.evidence.is_some(), context.hypothesis.is_some(), context.prior_recommendations.is_some()]
    }

    #[test]
    fn each_judge_item_is_read_only_when_context_items_names_it() -> Result<()> {
        // Guard: `wants` in `judge_context`; reading every item regardless fails each single-item case.
        let mut journal = journal("items")?;
        let tx = journal.db.transaction()?;
        let cases = [
            (vec!["evidence_cohort"], [true, false, false]),
            (vec!["hypothesis"], [false, true, false]),
            (vec!["prior_recommendations"], [false, false, true]),
            (vec!["panel_digest"], [false, false, false]),
        ];
        for (items, expected) in cases {
            assert_eq!(carried(&judge_context(&tx, RUN, &advisor(&items)?)?), expected, "{items:?}");
        }
        Ok(())
    }

    #[test]
    fn an_entry_naming_no_judge_item_gets_the_wake_unchanged() -> Result<()> {
        // Guard: the `judge.is_empty()` early return in `woken_text`, fed by the same gating.
        let mut journal = journal("unchanged")?;
        let tx = journal.db.transaction()?;
        let catalog = ToolCatalog::new(crate::tool_registry::catalog_names());
        store::seed(&tx, RUN, &[advisor(&[])?], &catalog, &store::ChangeActor::User)?;
        let woken = json!({"trigger": {"kind": "cadence"}});
        let text: Value = serde_json::from_str(&woken_text(&tx, RUN, "advisor", woken.clone())?)?;
        assert_eq!(text, json!({ "wake": woken }));
        Ok(())
    }

    #[test]
    fn glyph_hillclimb_source_instantiates_advisors_five_templates_while_plain_glyph_does_not() -> Result<()> {
        let mut journal = journal("glyph-hillclimb")?;
        let tx = journal.db.transaction()?;
        let catalog = ToolCatalog::new(crate::tool_registry::catalog_names());
        store::seed(&tx, RUN, &crate::profile_agents::defaults()?, &catalog, &store::ChangeActor::User)?;

        let mut cause = crate::journal::append_test_fact(&tx, RUN, "run.started", 0, json!({}))?;
        for target in ["craftax-abc123", "hillclimb-run1"] {
            let seq = crate::journal::append_test_fact(
                &tx,
                RUN,
                "source.registered",
                cause,
                json!({"source": target, "plugin": "glyph", "dialect": "glyph-state"}),
            )?;
            cause = seq;
            let woken = json!({"trigger": {"signal": {"kind": "source.registered", "seq": seq}}});
            let text: Value = serde_json::from_str(&woken_text(&tx, RUN, "advisor", woken)?)?;
            assert_eq!(text.pointer("/setup/launch/kind"), Some(&json!("hillclimb")), "{target}: {text}");
            assert_eq!(text.pointer("/setup/launch/target"), Some(&json!(target)), "{target}: {text}");
            let ids: Vec<&str> = text
                .pointer("/setup/monitor_create")
                .and_then(Value::as_array)
                .map(|arr| arr.iter().filter_map(|m| m["id"].as_str()).collect())
                .unwrap_or_default();
            assert_eq!(
                ids,
                [
                    format!("{target}-new-best"),
                    format!("{target}-heldout-regressed"),
                    format!("{target}-finished"),
                    format!("{target}-failed"),
                    format!("{target}-heldout-floor"),
                ],
                "{target}"
            );
        }

        // Plain non-Hillclimb Glyph source classifies as LaunchKind::Job and does NOT instantiate Hillclimb templates.
        let plain_seq = crate::journal::append_test_fact(
            &tx,
            RUN,
            "source.registered",
            cause,
            json!({"source": "job-1", "plugin": "glyph", "dialect": "glyph-state"}),
        )?;
        let plain_wake = json!({"trigger": {"signal": {"kind": "source.registered", "seq": plain_seq}}});
        let plain: Value = serde_json::from_str(&woken_text(&tx, RUN, "advisor", plain_wake)?)?;
        assert_eq!(plain.pointer("/setup/monitor_create"), Some(&json!([])));
        assert_eq!(plain.pointer("/setup/launch/target"), Some(&json!("job-1")));
        assert!(plain.get("judge").is_none());
        Ok(())
    }

    #[test]
    fn ordinary_owner_questions_never_synthesize_watch_monitors() -> Result<()> {
        let mut journal = journal("watch-intent")?;
        let tx = journal.db.transaction()?;
        let catalog = ToolCatalog::new(crate::tool_registry::catalog_names());
        store::seed(&tx, RUN, &crate::profile_agents::defaults()?, &catalog, &store::ChangeActor::User)?;
        let mut cause = crate::journal::append_test_fact(&tx, RUN, "run.started", 0, json!({}))?;
        for prompt in [
            "Why did world-22 lose collect_iron?",
            "Summarize the latest paired results.",
            "Should we monitor job-3?",
            "Watch job-3?",
            "watching job-3 progress",
            "watch out for regressions",
            "please watch out for regressions",
            "watch closely for collect_iron drops",
            "watch closely",
            "watch whether held-out regresses",
            "watch if job-3 stalls",
            "monitor whether craftax-run-7 improves",
            "monitor if eval-12 regresses",
            "watch regressions",
            "watch: out for regressions",
            "watch: regressions",
            "watch policy score drop across held-out worlds",
            "Job-3 / ../{target}",
            "   ",
        ] {
            let seq = crate::journal::append_test_fact(
                &tx,
                RUN,
                "input.received",
                cause,
                json!({"id": format!("q-{cause}"), "target": "advisor", "parts": [{"type": "text", "text": prompt}]}),
            )?;
            cause = seq;
            let woken = json!({"trigger": {"signal": {"kind": "input.received", "seq": seq}}});
            let text: Value = serde_json::from_str(&woken_text(&tx, RUN, "advisor", woken)?)?;
            assert!(text.get("setup").is_none(), "unexpected watch setup for {prompt:?}: {text}");
        }
        for (prompt, expected_target) in [
            ("watch job-3", "job-3"),
            ("Watch Job-3 / ../{target}", "job-3-target"),
            ("monitor craftax-run-7", "craftax-run-7"),
            ("please watch: eval-12", "eval-12"),
            ("monitor: training", "training"),
        ] {
            let seq = crate::journal::append_test_fact(
                &tx,
                RUN,
                "input.received",
                cause,
                json!({"id": format!("w-{cause}"), "target": "advisor", "parts": [{"type": "text", "text": prompt}]}),
            )?;
            cause = seq;
            let woken = json!({"trigger": {"signal": {"kind": "input.received", "seq": seq}}});
            let text: Value = serde_json::from_str(&woken_text(&tx, RUN, "advisor", woken)?)?;
            assert_eq!(text.pointer("/setup/launch"), Some(&json!({"kind": "watch", "target": expected_target})), "{prompt:?}");
            assert_eq!(text.pointer("/setup/monitor_create/0/id"), Some(&json!(format!("watch-{expected_target}"))), "{prompt:?}");
        }
        Ok(())
    }
}
