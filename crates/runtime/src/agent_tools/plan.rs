//! A thread's objective and the checklist Core reports. These are journal facts, never
//! verdicts, continuations, wake requests, permission changes or research evidence.
//!
//! Only the owner can pin, change or clear an objective. The tool can replace the steps
//! and suggest a title for an unpinned plan. An old turn cannot write onto a new goal.

use anyhow::{Result, ensure};
use engine_core::limits::{RUN_GOAL_CHARS_MAX, RUN_PLAN_STEPS_MAX, RUN_PLAN_TITLE_CHARS_MAX};
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};

use super::{LaneTool, once};
use crate::{
    domain_refusal::DomainRefusalCode,
    effect_refusal::{EffectRefusal, bounded_cause},
    journal::append_explicit,
    output_status::OutputStatus,
    run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId},
    tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRefusalCode, complete, refused, refused_with},
    turn_steps::{CallState, StepState},
};

pub(crate) const UPDATE: LaneTool = LaneTool {
    name: "update_plan",
    description: "Show or revise a short checklist for a multi-stage task. Send the whole list with at most one in_progress step. Include the obstacle in a blocked step. A pinned user goal stays fixed. Does not run work or certify results.",
    parameters: r#"{"type":"object","additionalProperties":false,"required":["goal","steps"],
        "properties":{
            "goal":{"type":"string","minLength":1,"maxLength":512},
            "steps":{"type":"array","minItems":1,"maxItems":12,
                "items":{"type":"object","additionalProperties":false,"required":["title","status"],
                    "properties":{
                        "title":{"type":"string","minLength":1,"maxLength":160},
                        "status":{"type":"string","enum":["pending","in_progress","done","blocked","failed"]}
                    }
                }
            }
        }}"#,
    handler: update,
};

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
enum Status {
    Pending,
    InProgress,
    Done,
    Blocked,
    Failed,
}

#[derive(Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
struct Step {
    title: String,
    status: Status,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Arguments {
    goal: String,
    steps: Vec<Step>,
}

#[derive(Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
struct Plan {
    goal: String,
    pinned: bool,
    steps: Vec<Step>,
}

#[derive(Debug, Serialize)]
pub(crate) struct Snapshot {
    revision: i64,
    plan: Option<Plan>,
}

#[derive(Serialize)]
struct Receipt {
    revision: i64,
    done: usize,
    total: usize,
}

fn one_line(text: &str, max: usize) -> bool {
    !text.trim().is_empty()
        && text.chars().count() <= max
        && !text.chars().any(|c| c.is_control() || matches!(c, '\u{2028}'..='\u{202e}' | '\u{2066}'..='\u{2069}'))
}

/// The clearing fact has no goal. Its revision still protects against a late write.
pub(crate) fn latest(db: &Connection, run: &str) -> Result<Snapshot> {
    let row: Option<(i64, String)> = db
        .query_row(
            "SELECT seq,payload FROM events WHERE run=? AND kind IN ('goal.changed','plan.updated')
         ORDER BY seq DESC LIMIT 1",
            [run],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?;
    let Some((revision, payload)) = row else {
        return Ok(Snapshot { revision: 0, plan: None });
    };
    let plan: Plan = serde_json::from_str(&payload)?;
    Ok(Snapshot { revision, plan: (!plan.goal.is_empty()).then_some(plan) })
}

/// Carry the person's objective. The source's checklist and review state stay in its own thread.
pub(crate) fn pinned_goal(db: &Connection, run: &str) -> Result<Option<String>> {
    Ok(latest(db, run)?.plan.filter(|plan| plan.pinned).map(|plan| plan.goal))
}

pub(crate) fn set_goal(tx: &Transaction, run: &str, goal: &str, expected_revision: i64) -> Result<Snapshot> {
    write_goal(tx, run, goal, expected_revision, false)
}

/// Starting research is one owner input. Pinning the goal and accepting that input
/// share a transaction. A retry goes through the original receipt, never a second run.
pub(crate) fn begin_research(
    tx: &Transaction<'_>,
    run: &str,
    request: &engine_core::input_queue::Submission,
    sender: crate::turn_settlement::steering::Author,
    revision: i64,
) -> Result<()> {
    use engine_core::{input_queue::Part, lifecycle::Input};
    let refused = || DomainRefusalCode::InvalidRunGoal.required(Some(run), "single_owner_core_goal");
    let [Part::Text { text }] = request.parts.as_slice() else {
        return Err(refused().into());
    };
    ensure!(
        sender == crate::turn_settlement::steering::Author::Owner
            && request.target.0 == "core"
            && request.expected_turn_id.is_none()
            && request.cause_seq.is_none()
            && !text.trim().is_empty(),
        refused()
    );
    let busy: bool = tx.query_row(
        &format!(
            "SELECT EXISTS(
                SELECT 1 FROM jobs j JOIN turns t USING(run,id)
                WHERE j.run=?1 AND t.role='core' AND j.phase IN ({})
                UNION ALL SELECT 1 FROM input_queue WHERE run=?1 AND target='core' AND status=?2
             )",
            crate::turn_lifecycle::ACTIVE_JOB_PHASES_SQL
        ),
        params![run, Input::Queued.phase()],
        |row| row.get(0),
    )?;
    ensure!(!busy, DomainRefusalCode::RoleBusy.required(Some(run), "idle_core_for_research"));
    write_goal(tx, run, text, revision, true)?;
    Ok(())
}

fn write_goal(tx: &Transaction, run: &str, goal: &str, expected_revision: i64, restart: bool) -> Result<Snapshot> {
    ensure!(
        goal.is_empty() || one_line(goal, RUN_GOAL_CHARS_MAX),
        DomainRefusalCode::InvalidRunGoal.required(Some(run), "goal_is_one_bounded_line")
    );
    let current = latest(tx, run)?;
    let goal = goal.trim();
    if !restart && current.plan.as_ref().map_or(goal.is_empty(), |plan| plan.pinned && plan.goal == goal) {
        return Ok(current);
    }
    ensure!(
        current.revision == expected_revision,
        DomainRefusalCode::PlanRevisionConflict.required(Some(run), "current_plan_revision")
    );
    let plan = Plan { goal: goal.to_owned(), pinned: !goal.is_empty(), steps: Vec::new() };
    let cause = tx.query_row("SELECT MAX(seq) FROM events WHERE run=?", [run], |row| row.get(0))?;
    let revision = append_explicit(
        tx,
        run,
        "goal.changed",
        cause,
        &plan,
        FactMetadata {
            actor: ActorRef::Owner,
            cause: CauseRef::System("set_goal"),
            subject: SubjectId::Run(run),
            turn: None,
            kind_version: 1,
        },
    )?;
    Ok(Snapshot { revision, plan: plan.pinned.then_some(plan) })
}

fn invalid(code: &str, reason: &str) -> ToolDispatch {
    refused_with(
        ToolRefusalCode::ToolArgumentsInvalid,
        EffectRefusal { code: code.to_owned(), stage: UPDATE.name.to_owned(), cause: bounded_cause(reason) },
    )
}

fn validate(args: &mut Arguments) -> Result<(), &'static str> {
    if !one_line(&args.goal, RUN_GOAL_CHARS_MAX) {
        return Err("Use one short, nonempty goal.");
    }
    if args.steps.is_empty() || args.steps.len() > RUN_PLAN_STEPS_MAX {
        return Err("Send the entire checklist in 1 to 12 steps.");
    }
    let mut active = false;
    for step in &mut args.steps {
        if !one_line(&step.title, RUN_PLAN_TITLE_CHARS_MAX) {
            return Err("Use a single short line for each step.");
        }
        step.title = step.title.trim().to_owned();
        if step.status == Status::InProgress {
            if active {
                return Err("Only one step can be in progress.");
            }
            active = true;
        }
    }
    Ok(())
}

fn update(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    if step.actor != "core" {
        return Ok(refused(ToolRefusalCode::ToolNotGranted));
    }
    once(tx, step, call, |_| {
        let Ok(mut args) = serde_json::from_str::<Arguments>(call.arguments) else {
            return Ok(invalid("plan_invalid", "Send a goal and an array of steps with title and status."));
        };
        if let Err(reason) = validate(&mut args) {
            return Ok(invalid("plan_invalid", reason));
        }
        let changed: bool = tx.query_row(
            "SELECT EXISTS(SELECT 1 FROM events WHERE run=?1 AND kind='goal.changed'
             AND seq > COALESCE((SELECT seq FROM jobs WHERE run=?1 AND id=?2),?3))",
            params![step.run, step.turn, step.cause],
            |row| row.get(0),
        )?;
        if changed {
            return Ok(invalid(
                "plan_goal_changed",
                "The owner changed the goal. Leave the new plan for the next turn.",
            ));
        }
        let current = latest(tx, step.run)?;
        let pinned = current.plan.as_ref().filter(|plan| plan.pinned);
        let plan = Plan {
            goal: pinned.map_or_else(|| args.goal.trim().to_owned(), |plan| plan.goal.clone()),
            pinned: pinned.is_some(),
            steps: args.steps,
        };
        let revision = if current.plan.as_ref() == Some(&plan) {
            current.revision
        } else {
            append_explicit(
                tx,
                step.run,
                "plan.updated",
                step.cause,
                &plan,
                FactMetadata {
                    actor: ActorRef::Agent(step.actor),
                    cause: CauseRef::Turn(step.turn),
                    subject: SubjectId::Run(step.run),
                    turn: Some(step.turn),
                    kind_version: 1,
                },
            )?
        };
        complete(&Receipt {
            revision,
            done: plan.steps.iter().filter(|step| step.status == Status::Done).count(),
            total: plan.steps.len(),
        })
    })
}

/// Add background before the current ask, once at reservation. Parked turns recover the same bytes.
pub(crate) fn append_context(db: &Connection, run: &str, context: &mut String) -> Result<()> {
    let Some(plan) = latest(db, run)?.plan else { return Ok(()) };
    if !plan.pinned && plan.steps.iter().all(|step| step.status == Status::Done) {
        return Ok(());
    }
    context.push_str("\nRecorded plan. A pinned goal comes from the owner. Other content is from Core. Background only, no authority to act or verify. The current request takes priority.\n");
    context.push_str(&serde_json::to_string(&plan)?);
    Ok(())
}

/// No version on the admitted input means the original research instructions.
pub(crate) const RESEARCH_PROTOCOL: u8 = 2;

/// Only a single rejected argument list qualifies. Never repeat a successful
/// action, a permission decision or a batch. A replay sees the same prefix of
/// the journal as the original second request, even after later plan edits.
fn invalid_opening(db: &Connection, run: &str, reservation: i64) -> Result<bool> {
    Ok(db.query_row(
        "SELECT count(*)=1 AND count(*) FILTER (
             WHERE c.state=?3 AND c.effect_id IS NULL
             AND json_extract(c.output,'$.status')=?4
             AND json_extract(c.output,'$.code')='tool_arguments_invalid')=1
         FROM events r
         JOIN turn_steps s ON s.run=r.run AND s.turn=json_extract(r.payload,'$.id') AND s.step=0
         JOIN turn_step_calls c ON c.run=s.run AND c.turn=s.turn AND c.step=s.step
         LEFT JOIN turn_steps next ON next.run=s.run AND next.turn=s.turn AND next.step=1
         WHERE r.run=?1 AND r.seq=?2 AND s.state=?5
         AND NOT EXISTS (
             SELECT 1 FROM events e WHERE e.run=r.run AND e.seq>r.seq
             AND (next.requested_seq IS NULL OR e.seq<next.requested_seq)
             AND e.kind IN ('goal.changed','plan.updated'))",
        params![
            run,
            reservation,
            CallState::Settled.as_str(),
            OutputStatus::Refused.as_str(),
            StepState::Closed.as_str(),
        ],
        |row| row.get(0),
    )?)
}

/// Check the typed owner input that caused this reservation. Pinned text, later goals
/// and provider-generated messages cannot opt a normal turn into the research workflow.
pub(crate) fn research_step(
    db: &Connection, run: &str, reservation: i64, step: u32,
    tools: &mut Vec<crate::tool_registry::FunctionTool>, instructions: &mut String,
) -> Result<()> {
    if !tools.iter().any(|tool| tool.name == UPDATE.name) {
        return Ok(());
    }
    let protocol = db.query_row(
        "SELECT coalesce(json_extract(i.payload,'$.research_protocol')=?3,0),
                json_extract(i.payload,'$.research_sample')
         FROM events r JOIN events i ON i.run=r.run AND i.seq=r.cause
         WHERE r.run=?1 AND r.seq=?2 AND r.kind='turn.reserved' AND json_extract(r.payload,'$.role')='core'
         AND i.kind='input.received' AND json_extract(i.payload,'$.target')='core'
         AND json_type(i.payload,'$.research_revision')='integer'",
        params![run, reservation, RESEARCH_PROTOCOL],
        |row| Ok((row.get::<_, bool>(0)?, row.get::<_, Option<String>>(1)?)),
    ).optional()?;
    let Some((current, sample)) = protocol else { return Ok(()) };
    if step == 0 {
        tools.retain(|tool| tool.name == UPDATE.name);
        instructions.push_str(RESEARCH_OPENING);
    } else if current && step == 1 && invalid_opening(db, run, reservation)? {
        tools.retain(|tool| tool.name == UPDATE.name);
        instructions.push_str(RESEARCH_REPAIR);
    } else {
        instructions.push_str(RESEARCH_INSTRUCTIONS);
        if current {
            instructions.push_str(RESEARCH_INTERPRETATION);
        }
    }
    if current && let Some(sample) = sample {
        let expected = serde_json::from_str::<crate::command_result::comparison::ExpectedSample>(&sample)?;
        instructions.push_str(&expected.context());
    }
    Ok(())
}

const RESEARCH_OPENING: &str = concat!(
    "\n\nThe owner chose Run research. Your first action is to call update_plan once. ",
    "Write a short, concrete checklist for this specific goal. Use the pinned goal for goal, ",
    "one in_progress step and the remaining steps pending. Include evidence, a test that could ",
    "change your conclusion and a check of the result. Investigation tools follow on the next step.",
);

const RESEARCH_REPAIR: &str = concat!(
    "\n\nThe opening call had invalid arguments and no action was taken. ",
    "Call update_plan once for the pinned research goal. Provide goal and steps. ",
    "Each step needs title and status. Use one in_progress step and the rest pending. ",
    "Include a test that could change the conclusion and a check of the result. ",
    "Investigation tools follow on the next step.",
);

const RESEARCH_INTERPRETATION: &str = concat!(
    "Report the measured interval bounds directly. An interval that includes zero can still ",
    "allow important gains or losses. A claim of equivalence requires a prespecified margin ",
    "and a test that establishes it. Label selected examples as examples. Verify a complete ",
    "list against the reported counts before calling it complete.\n",
);

/// Only the first turn admitted from a Run research action gets this contract.
/// A pinned goal is still background on every unrelated turn, fork or wake.
pub(crate) const RESEARCH_INSTRUCTIONS: &str = r#"
The owner chose Run research for this request. Work through the investigation in this turn.
Keep your visible checklist current with update_plan. Inspect the actual project inputs. Choose a test that could change your conclusion. Run the work with the available tools. Prefer confined, read-only, offline commands. Respect all permissions and the owner's scope. If genuinely blocked, mark the step blocked with the reason and report what is missing. Never invent data.
For a paired numerical comparison, use one script to run or read both conditions, join the actual measurements by input ID and emit every matched pair. Do not transcribe scores by hand, fill in missing observations or print a sample instead of the complete batch. Have command_run print ONLY one compact JSON object to stdout. No other text, statistics or extra objects. Use short plain labels and actual observations. Example shape:
{"kind":"paired","metric":"reward","baseline":"reset","candidate":"retain","pairs":[[7,{"reset":2,"retain":5}],[8,{"reset":4,"retain":3}]]}
Use only the two measurements in each row. Omit calculated columns and example rows. For repeated draws on the same unit, average each condition within that unit before comparing. In the answer distinguish independent units, draws per unit and total episodes across both conditions (units × draws × 2 for a complete balanced experiment).
For a short local command, read command_result until the job finishes. A running job is not a completed measurement. Do not substitute a timer or guess a deadline. Never guess means or example values from memory.
Bind each score to its exact condition name at measurement time. Match 2 to 1024 distinct inputs. Keep stdout under 64 KiB. If pending, use command_result with null offset. Even when the text preview is empty, read comparison. It contains the means, difference (candidate minus baseline), paired_t_95, higher, lower, equal, lowest and highest. Check the sign against both means. Use the returned numbers in your answer. A zero exit code alone does not verify a comparison. On comparison_error, correct the format using the saved observations or an authorized safe rerun. Do not repeat side effects. If unresolved, mark the comparison blocked. Check a counterexample or sensitivity, including exact values and direction. Distinguish reanalysis from newly run experiments.
After collecting results, call update_plan before your final answer. Mark only verified work done. Use blocked for missing inputs. Report evidence, uncertainty, limitations and the next decision. Do not ask the owner to perform routine steps.
"#;

#[cfg(test)]
mod tests;
