//! A blocked review can ask once about a file the reviewer actually read.
//! The answer is owner input, never an inference or plugin authorization.
use super::*;
use crate::tool_registry::{
    FunctionTool, StepContext, ToolDispatch, ToolRefusalCode, complete, refused,
};

pub(crate) const NAME: &str = "advisor_ask_owner";
const SCHEMA: &str = r#"{"type":"object","properties":{"read_seq":{"type":"integer","minimum":1},"prompt":{"type":"string","maxLength":192},"consequence":{"type":"string","maxLength":192},"choices":{"type":"array","items":{"type":"string","maxLength":96},"minItems":2,"maxItems":6}},"required":["read_seq","prompt","consequence","choices"],"additionalProperties":false}"#;

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Ask {
    read_seq: i64,
    prompt: String,
    consequence: String,
    choices: Vec<String>,
}

pub(super) fn definition() -> Result<FunctionTool> {
    Ok(FunctionTool {
        kind: "function",
        name: NAME,
        description: "Ask one blocking decision about the selected comparison. Cite its advisor_read reference seq. Give concise choices. End the review after asking. A human answer grants no permission.",
        parameters: serde_json::from_str(SCHEMA)?,
        strict: true,
    })
}

fn valid(request: &Ask) -> bool {
    field(&request.prompt)
        && field(&request.consequence)
        && request.read_seq > 0
        && request.prompt.trim() == request.prompt
        && request.consequence.trim() == request.consequence
        && (2..=6).contains(&request.choices.len())
        && request.choices.iter().enumerate().all(|(i, c)| {
            field(c)
                && c.trim() == c.as_str()
                && c.len() <= 96
                && !request.choices[..i]
                    .iter()
                    .any(|other| other.to_lowercase() == c.to_lowercase())
        })
}

pub(super) fn dispatch(
    tx: &Transaction<'_>,
    step: &StepContext<'_>,
    a: &Authority,
    args: &str,
) -> Result<ToolDispatch> {
    if !a.binding.questions || a.binding.roots.is_empty() {
        return Ok(refused(ToolRefusalCode::ToolNotGranted));
    }
    let Ok(request) = serde_json::from_str::<Ask>(args) else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    if !valid(&request) || args.len() > a.binding.max_message_bytes as usize {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    }
    let citation: Option<String> = tx
        .query_row(
            "SELECT json_extract(evidence,'$.sha256') FROM angel_reads
        WHERE run=? AND turn=? AND seq=? AND json_extract(evidence,'$.tool')='advisor_read'
        AND json_extract(evidence,'$.kind')='file'",
            params![step.run, step.turn, request.read_seq],
            |r| r.get(0),
        )
        .optional()?;
    let Some(sha256) = citation else {
        return Ok(refused(ToolRefusalCode::EvidenceRefInvalid));
    };
    let uid = digest(&serde_json::to_vec(&(&a.generation, step.turn, &request))?);
    let previous: Option<(String, i64)> = tx
        .query_row(
            "SELECT id,seq FROM angel_questions WHERE run=? AND turn=?",
            params![step.run, step.turn],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .optional()?;
    if let Some((prior, seq)) = previous {
        if prior == uid {
            return complete(&json!({"question":uid,"seq":seq,"status":"recorded"}));
        }
        return complete(&json!({"status":"refused","reason":"question_already_recorded"}));
    }
    let selected: Option<String> = tx
        .query_row(
            "SELECT state FROM angel_views WHERE run=?",
            [step.run],
            |r| r.get(0),
        )
        .optional()?;
    let Some(selected) = selected else {
        return complete(&json!({"status":"refused","reason":"current_selection_required"}));
    };
    let state: Value = serde_json::from_str(&selected)?;
    let epoch = digest(&serde_json::to_vec(&json!([
        state["scope"],
        a.position,
        availability(tx, step.run)?
    ]))?);
    let reference = &state["selected"]["ref"];
    if state["selected"]["epoch"] != epoch
        || reference["authority"] != "comparison"
        || reference["sha256"] != sha256
        || serde_json::to_vec(reference)?.len() > 2048
    {
        return complete(&json!({"status":"refused","reason":"current_selection_required"}));
    }
    if delivery::count(tx, step.run)? >= a.binding.max_messages {
        return complete(&json!({"status":"refused","reason":"message_limit"}));
    }
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)?
        .as_secs();
    let seq = fact(
        tx,
        step.run,
        "advisor.question",
        json!({
            "question":uid,"turn":step.turn,"generation":a.generation,"position":a.position,
            "read_seq":request.read_seq,"sha256":sha256
        }),
    )?;
    let proposal = json!({"id":uid,"turn":step.turn,"task":a.binding.caller_run,
        "position":a.position,"generation":a.generation,"epoch":epoch,"ref":reference,"read_seq":request.read_seq,
        "sha256":sha256,"prompt":request.prompt,"consequence":request.consequence,
        "choices":request.choices,"created":now,"deadline":now+86400});
    tx.execute(
        "INSERT INTO angel_questions(run,turn,id,seq,proposal) VALUES(?,?,?,?,?)",
        params![step.run, step.turn, uid, seq, proposal.to_string()],
    )?;
    complete(&json!({"question":uid,"seq":seq,"status":"recorded"}))
}

pub(super) fn pending(db: &Connection, run: &str) -> Result<Option<Value>> {
    let proposal: Option<(String, String)> = db
        .query_row(
            "SELECT q.turn,q.proposal FROM angel_questions q JOIN angel_events e USING(run,turn)
        JOIN angel_bindings b USING(run) WHERE q.run=? AND e.position=b.position
        AND e.outcome='queued' AND b.revoked IS NULL",
            [run],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .optional()?;
    if let Some((turn, text)) = proposal
        && guidance::current(db, run, &turn)?
    {
        return Ok(Some(serde_json::from_str(&text)?));
    }
    Ok(None)
}

pub(super) fn clock(db: &Connection, run: &str) -> Result<i64> {
    Ok(db.query_row(
        "SELECT COALESCE(MAX(seq),0) FROM angel_questions WHERE run=?",
        [run],
        |r| r.get(0),
    )?)
}
