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

    #[test]
    fn a_short_child_audit_inherits_only_the_guide_of_its_launching_request() -> Result<()> {
        let mut journal = journal("research-child")?;
        let tx = journal.db.transaction()?;
        let mut cause = crate::journal::append_test_fact(&tx, RUN, "run.started", 0, json!({}))?;
        for (child, brief) in [
            ("audit", "Review the Craftax hypothesis. Private trial 318."),
            ("general", "Read the changelog."),
            ("unrelated", "Review a different experiment."),
        ] {
            let turn = format!("launch-{child}");
            cause = crate::journal::append_test_fact(&tx, RUN, "input.received", cause, json!({
                "from": "owner", "target": "core", "id": turn, "parts": [{"type":"text","text":brief}]
            }))?;
            tx.execute("INSERT INTO turns(run,id,role,cause) VALUES(?,?,'core',?)",
                rusqlite::params![RUN, turn, cause])?;
            cause = crate::journal::append_test_fact(&tx, RUN, "node.opened", cause, json!({
                "class":"subagent", "node":child, "parent":"core", "opened_by_turn":turn
            }))?;
            tx.execute("INSERT INTO nodes(run,id,parent,depth,opened,state) VALUES(?,?,'core',1,?,'open')",
                rusqlite::params![RUN, child, cause])?;
        }
        let mut audit = String::from("Review the counts.");
        super::super::research_context(&tx, RUN, "audit", false, "Read trace.jsonl.", &mut audit)?;
        assert!(audit.contains("name: research-subagent"));
        assert!(!audit.contains("Private trial"));
        assert!(!audit.contains("research-core"));
        let mut ordinary = String::new();
        super::super::research_context(&tx, RUN, "general", false, "Summarize.", &mut ordinary)?;
        assert!(ordinary.is_empty());
        assert!(!super::super::research_parent(&tx, "another-run", "audit")?);
        Ok(())
    }

    #[test]
    fn direct_digest_recall_is_local_bounded_and_excludes_cancelled_answers() -> Result<()> {
        use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
        let mut journal = journal("recall")?;
        let tx = journal.db.transaction()?;
        let catalog = ToolCatalog::new(crate::tool_registry::catalog_names());
        store::seed(&tx, RUN, &crate::profile_agents::defaults()?, &catalog, &store::ChangeActor::User)?;
        assert!(super::super::last_core_answer(&tx, RUN)?.is_none());
        let mut cause = crate::journal::append_test_fact(&tx, RUN, "run.started", 0, json!({}))?;
        let mut committed = 0;
        for (id, role, phase, status, text) in [
            ("decision", "core", "final", "complete", "✓".repeat(1025)),
            ("stopped", "core", "final", "cancelled", "obsolete".to_owned()),
            ("partial", "core", "commentary", "complete", "uncommitted".to_owned()),
            ("other", "advisor", "final", "complete", "unrelated".to_owned()),
        ] {
            tx.execute(
                "INSERT INTO jobs(run,id,seq,revision,provider,phase) VALUES(?,?,?,'test','test',?)",
                rusqlite::params![RUN, id, cause, status],
            )?;
            cause = crate::journal::append_explicit(
                &tx, RUN, "message.completed", cause, json!({ "message_id": id, "index": 0, "actor": role,
                    "stream_final": true, "text": text, "role": role, "phase": phase }),
                FactMetadata {
                    actor: ActorRef::Engine, cause: CauseRef::System("fixture"),
                    subject: SubjectId::Run(RUN), turn: Some(id), kind_version: 1,
                },
            )?;
            if id == "decision" {
                committed = cause;
            }
        }
        assert_eq!(super::super::last_core_answer(&tx, RUN)?,
            Some(json!({"seq": committed, "text": "✓".repeat(1024), "truncated": true})));
        assert!(super::super::last_core_answer(&tx, "other")?.is_none());
        for (role, direct, expected) in [("manager", true, true), ("manager", false, false), ("advisor", true, false)] {
            let mut context = String::new();
            super::super::research_context(&tx, RUN, role, direct, "research", &mut context)?;
            assert_eq!(context.contains("\"last_core_answer\":"), expected, "{role}, direct={direct}");
        }
        Ok(())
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


#[test]
fn twelve_public_seeds_fit_the_judge_budget_without_merging_different_identities() -> anyhow::Result<()> {
    use rusqlite::params;
    use serde_json::json;

    let mut db = rusqlite::Connection::open_in_memory()?;
    let tx = db.transaction()?;
    tx.execute_batch("CREATE TABLE native_domain_events(run TEXT, seq INTEGER, kind TEXT, payload TEXT, cause INTEGER)")?;
    let kind = "experiment.paired_grade.recorded";
    for seed in 7_000_000..7_000_012 {
        let fact = json!({
            "id":format!("pair-0123456789abcdef-{seed}"),"profile":"c".repeat(64),
            "pair":{"baseline":0.5045454545454545,"candidate":0.4136363636363637,
                "seed":seed,"split":"public","metric":"craftax_classic","disposition":"scored",
                "baseline_hash":"a".repeat(64),"candidate_hash":"b".repeat(64)}
        });
        tx.execute("INSERT INTO native_domain_events VALUES('run',?1,?2,?3,123)",
                   params![seed, kind, fact.to_string()])?;
    }
    let (rows, truncated) = super::evidence(&tx, "run")?;
    assert!(!truncated);
    assert_eq!(rows.len(), 12);
    assert!(serde_json::to_vec(&rows)?.len() <= super::EVIDENCE_BYTES);
    assert_eq!(rows[2].fact["pair"]["seed"], 7_000_002);
    assert_eq!(rows[2].fact["identity_seq"], rows[11].seq);
    assert_eq!(rows[11].fact["pair"]["candidate_hash"], "b".repeat(64));
    tx.execute("UPDATE native_domain_events SET cause=222 WHERE seq=7000010", [])?;
    let (other, _) = super::evidence(&tx, "run")?;
    assert!(other[other.len()-2].fact.get("identity_seq").is_none());
    tx.execute("UPDATE native_domain_events SET payload=json_set(payload,'$.pair.split','heldout')", [])?;
    let (heldout, partial) = super::evidence(&tx, "run")?;
    assert!(partial);
    assert!(heldout.iter().all(|row| row.fact.get("identity_seq").is_none()));
    Ok(())
}
