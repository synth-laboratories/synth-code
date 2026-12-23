//! `compute_figures` and the figures of a review, over the owner's question of film r6149c11.

use super::*;

const FILM: &str = include_str!("r6149c11.json");

struct Review<'a> {
    tx: &'a Transaction<'a>,
    turn: String,
    question: i64,
    fact: i64,
    /// A producer fact whose `score` is null.
    unscored: i64,
    cause: i64,
}

impl<'a> Review<'a> {
    /// An Advisor review turn whose journal also holds the owner's `question`.
    fn open(tx: &'a Transaction<'a>, question: &Value) -> Result<Self> {
        let paired = setup_paired_turn(tx, &["collect_stone"], None)?;
        let question = crate::journal::append_test_fact(tx, "run", "input.received", paired.cause, question.clone())?;
        let unscored = crate::journal::append_test_fact(tx, "run", "source.fact", question,
            json!({"source": "partial", "kind": "state", "payload": {"score": null}}))?;
        let cause = crate::journal::append_test_fact(tx, "run", "step.answered", unscored, json!({}))?;
        Ok(Self { tx, turn: paired.turn, question, fact: paired.fact_seq, unscored, cause })
    }

    fn compute(&self, id: &str, figures: &Value) -> Result<ToolDispatch> {
        let step = StepContext {
            run: "run", turn: &self.turn, actor: "advisor", cause: self.cause, identity: "run/review", step: 1,
        };
        anyhow::ensure!(crate::agent_tools::check_grant(self.tx, &step, "compute_figures")?.is_none(), "not granted");
        let arguments = json!({ "figures": figures }).to_string();
        let call = ToolCall { call_id: id, name: "compute_figures", arguments: &arguments };
        crate::agent_tools::dispatch(self.tx, &step, &call).ok_or_else(|| anyhow::anyhow!("not registered"))?
    }

    fn finish(&self, figures: &Value) -> Result<ToolDispatch> {
        call_finish(self.tx, &self.turn, self.cause, &json!({
            "outcome": "recommend", "action": "Do not adopt the candidate.", "decision": "hold",
            "evidence": [{"source": "paired-priority", "seq": self.fact, "record": "world-22"}],
            "figures": figures,
        }))
    }

    fn cell(&self, row: &str, column: &str) -> Value {
        json!({"from": "owner_table", "seq": self.question, "row": row, "column": column})
    }

    fn rate(&self, figure: &str, row: &str) -> Value {
        json!({"figure": figure, "operation": "divide",
               "operands": [self.cell(row, "completed"), self.cell(row, "requests")]})
    }

    fn payloads(&self, kind: &str) -> Result<Vec<Value>> {
        let mut rows = self.tx.prepare("SELECT payload FROM events WHERE run='run' AND kind=?1 ORDER BY seq")?;
        let raw = rows.query_map([kind], |row| row.get::<_, String>(0))?.collect::<rusqlite::Result<Vec<_>>>()?;
        Ok(raw.iter().map(|payload| serde_json::from_str(payload)).collect::<serde_json::Result<_>>()?)
    }
}

fn earlier(figure: &str) -> Value {
    json!({"from": "figure", "figure": figure})
}

/// The rollout rule over the film's own extract: the mean of the two completion rates.
fn scores(review: &Review<'_>) -> Value {
    json!([
        review.rate("candidate_difficult", "candidate,difficult,140,200"),
        review.rate("candidate_ordinary", "candidate,ordinary,680,800"),
        review.rate("reference_difficult", "reference,difficult,300,500"),
        review.rate("reference_ordinary", "reference,ordinary,450,500"),
        {"figure": "candidate_score", "operation": "mean",
         "operands": [earlier("candidate_ordinary"), earlier("candidate_difficult")]},
        {"figure": "reference_score", "operation": "mean",
         "operands": [earlier("reference_ordinary"), earlier("reference_difficult")]},
        {"figure": "score_change", "operation": "subtract",
         "operands": [earlier("candidate_score"), earlier("reference_score")]},
    ])
}

#[test]
fn the_films_wrong_score_is_flagged_with_the_computed_one() -> Result<()> {
    let film: Value = serde_json::from_str(FILM)?;
    let (_dir, mut db) = open_advisor_journal("figures-film")?;
    let tx = db.transaction()?;
    let review = Review::open(&tx, &film["owner_input"])?;

    let computed = review.compute("scores", &scores(&review))?;
    let Some(output) = computed.settled_output() else { anyhow::bail!("{computed:?}") };
    let output: Value = serde_json::from_str(&output)?;
    let shown = |index: usize| output["output"]["figures"][index]["percent"].clone();
    assert_eq!((shown(4), shown(5), shown(6)), (json!("77.5%"), json!("75%"), json!("2.5%")), "{output}");
    assert_eq!(output["output"]["figures"][2]["read"][0]["decimal"], json!("300"), "{output}");
    // A repeated call answers from its receipt.
    assert_eq!(review.compute("scores", &scores(&review))?, computed);
    assert_eq!(review.payloads("figures.computed")?.len(), 1);

    let finished = review.finish(&film["stated"])?;
    assert!(matches!(finished, ToolDispatch::Completed { .. }), "{finished:?}");
    assert_eq!(review.finish(&film["stated"])?, finished);
    let mut expected = film["checked"].clone();
    for figure in expected.as_array_mut().into_iter().flatten().filter(|figure| figure["computed_seq"].is_i64()) {
        figure["computed_seq"] = output["output"]["computed_seq"].clone();
    }
    assert_eq!(review.payloads(FINISHED)?[0]["figures"], expected);
    let told: String = tx.query_row("SELECT message FROM inbox WHERE run='run' AND recipient='core'", [], |row| row.get(0))?;
    assert!(told.contains("reference_score stated 78.0%, computed 75.0%"), "{told}");
    assert!(told.contains("score_change stated -0.5 pp, computed 2.5 pp"), "{told}");
    assert!(told.contains("candidate_all_traffic stated 82%, not computed"), "{told}");
    Ok(())
}

#[test]
fn each_cause_of_a_missing_figure_has_its_own_code_and_writes_nothing() -> Result<()> {
    let (_dir, mut db) = open_advisor_journal("figures-faults")?;
    let tx = db.transaction()?;
    let table = format!("Totals\nname,done,total\nempty,,4\nzero,3,0\nwide,{0},{0}", "9".repeat(38));
    let review = Review::open(&tx, &json!({"from": "owner", "id": "q", "target": "side",
        "expected_turn_id": null, "parts": [{"type": "text", "text": table}]}))?;
    let ask = |operation: &str, operands: Value| json!([
        {"figure": "first", "operation": "divide",
         "operands": [review.cell("zero,3,0", "done"), review.cell("empty,,4", "total")]},
        {"figure": "second", "operation": operation, "operands": operands},
    ]);
    let fact = |path: Value| json!({"from": "source_fact", "seq": review.fact, "path": path});
    let wide = || review.cell(&format!("wide,{0},{0}", "9".repeat(38)), "done");
    let after = crate::journal::append_test_fact(&tx, "run", "input.received", review.cause, json!({
        "from": "owner", "id": "later", "target": "side", "expected_turn_id": null,
        "parts": [{"type": "text", "text": "Now 12."}]}))?;
    let said = |seq: i64| json!([{"from": "owner_text", "seq": seq, "quote": "Now 12"}]);
    let unscored = json!([{"from": "source_fact", "seq": review.unscored, "path": ["score"]}]);
    for (id, figures, expected) in [
        ("missing", ask("add", json!([review.cell("empty,,4", "done"), review.cell("empty,,4", "total")])), "figure_value_missing"),
        ("zero", ask("divide", json!([review.cell("zero,3,0", "done"), review.cell("zero,3,0", "total")])), "figure_division_by_zero"),
        ("wide", ask("multiply", json!([wide(), wide()])), "figure_overflow"),
        ("unknown", ask("add", json!([earlier("third")])), "figure_unknown"),
        ("nothing", ask("mean", json!([])), "figure_operand_count"),
        ("three", ask("subtract", json!([earlier("first"), earlier("first"), earlier("first")])), "figure_operand_count"),
        ("later", ask("add", said(after)), "figure_evidence_missing"),
        ("kind", ask("add", said(review.fact)), "figure_evidence_missing"),
        ("null", ask("add", unscored), "figure_value_missing"),
        ("path", ask("add", json!([fact(json!(["hillclimb", "nowhere"]))])), "figure_path_missing"),
        ("words", ask("add", json!([fact(json!(["hillclimb", "paired_worlds", 0, "world"]))])), "figure_value_not_number"),
        ("again", json!([ask("add", json!([]))[0], ask("add", json!([]))[0]]), "figure_name_taken"),
        ("name", json!([{"figure": "Reference score", "operation": "add", "operands": [earlier("first")]}]), "figure_name_invalid"),
        ("none", json!([]), "figure_count_out_of_range"),
    ] {
        let result = review.compute(id, &figures)?;
        assert_eq!(refusal_code(&result), Some(expected), "{id}: {result:?}");
    }
    // The model cannot hand over a value, alone or beside its evidence.
    let mut supplied = review.cell("zero,3,0", "done");
    supplied["value"] = json!(3);
    for (id, operand) in [("bare", json!(3)), ("beside", supplied), ("typed", json!({"from": "value", "value": 3}))] {
        assert_eq!(review.compute(id, &ask("add", json!([operand])))?, refused(ToolRefusalCode::ToolArgumentsInvalid), "{id}");
    }
    assert!(review.payloads("figures.computed")?.is_empty());
    Ok(())
}

#[test]
fn a_review_states_each_figure_once_as_a_number_from_its_own_turn() -> Result<()> {
    let film: Value = serde_json::from_str(FILM)?;
    let (_dir, mut db) = open_advisor_journal("figures-stated")?;
    let tx = db.transaction()?;
    let review = Review::open(&tx, &film["owner_input"])?;
    // Producer facts are evidence too: world-22 lost two points.
    let world = |side: &str| json!({"from": "source_fact", "seq": review.fact, "path": ["hillclimb", "paired_worlds", 1, side]});
    let change = json!([{"figure": "world_22_change", "operation": "subtract", "operands": [world("champion"), world("seed")]}]);
    assert!(matches!(review.compute("change", &change)?, ToolDispatch::Completed { .. }));
    // Another turn's working is not this review's.
    tx.execute("INSERT INTO turns(run,id,role,cause,result) VALUES('run','another-turn','advisor',?1,NULL)", [review.question])?;
    let elsewhere = Review { turn: "another-turn".to_owned(), ..review };
    assert!(matches!(elsewhere.compute("scores", &scores(&elsewhere))?, ToolDispatch::Completed { .. }));

    let stated = |figure: &str, text: &str| json!({"figure": figure, "stated": text});
    for (figures, expected) in [
        (json!([stated("world_22_change", "-2"), stated("world_22_change", "2")]), "figure_stated_twice"),
        (json!([stated("world_22_change", "about two")]), "figure_stated_not_number"),
        (json!([stated("World 22", "2")]), "figure_name_invalid"),
    ] {
        assert_eq!(refusal_code(&review.finish(&figures)?), Some(expected));
    }
    assert!(review.payloads(FINISHED)?.is_empty());
    let finished = review.finish(&json!([stated("world_22_change", "-2"), stated("reference_score", "75%")]))?;
    assert!(matches!(finished, ToolDispatch::Completed { .. }), "{finished:?}");
    let recorded = review.payloads(FINISHED)?;
    let figures = &recorded[0]["figures"];
    assert_eq!((&figures[0]["status"], &figures[0]["computed"]), (&json!("matches"), &json!("-2")), "{figures}");
    assert_eq!(figures[1], json!({"status": "not_computed", "figure": "reference_score", "stated": "75%"}));
    Ok(())
}
