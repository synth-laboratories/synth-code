//! What an automation is: when it acts, what it does, and the checks a definition passes before
//! it can reach an approval card. A definition this build cannot run is refused here, by name.
use std::collections::BTreeSet;

use engine_core::limits::{
    AUTOMATION_LABEL_CHARS_MAX, AUTOMATION_NOTE_CHARS_MAX, AUTOMATION_STATES_MAX, AUTOMATION_STEP_ATTEMPTS_MAX,
    AUTOMATION_STEPS_MAX, AUTOMATION_TRANSITION_LIMIT_MAX, AUTOMATION_TRANSITIONS_MAX, MONITOR_NAME_CHARS_MAX,
};
use serde::{Deserialize, Serialize};

use super::cron::Cron;
use super::zone::Zone;
use crate::command_run::Network;
use crate::monitors::model::{Badge, Condition, Every, Expires, MonitorSpec, OnFire, Retention, Source};

#[derive(Clone, Debug, PartialEq, Deserialize, Serialize)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum Definition {
    /// A live view in the owner's workspace, and the check bound to it. Only the owner links one.
    Panel { source: String, view: String, panel_id: String, check: Option<PanelCheck> },
    Check { source: Source, condition: Condition, every: Every, cooldown_ms: u64, then: Action },
    Schedule { cron: String, time_zone: String, missed: Missed, then: Action },
    Event { on: Event, then: Action },
    StateMachine { initial: String, states: Vec<State>, transitions: Vec<Transition>, limit: u32 },
    Dag { steps: Vec<Step>, then: Action },
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Kind {
    Panel,
    Check,
    Schedule,
    Event,
    StateMachine,
    Dag,
    /// Stored in a form this build cannot read.
    Unreadable,
}

#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct PanelCheck {
    pub(crate) monitor_id: String,
}

/// What a schedule does with due times that passed while nothing was running.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Missed {
    RunOnce,
    Skip,
}

#[derive(Clone, Debug, PartialEq, Deserialize, Serialize)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum Action {
    None {},
    Wake { role: String, note: String },
    RunCommand { job: Job },
}

/// A `command_run` call, word for word: the approval card shows it and the job runs it.
#[derive(Clone, Debug, PartialEq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Job {
    pub(crate) argv: Option<Vec<String>>,
    pub(crate) command: Option<String>,
    pub(crate) cwd: String,
    pub(crate) timeout_seconds: u64,
    pub(crate) writes: Vec<String>,
    pub(crate) network: Network,
}

#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum Event {
    JobSettled { outcome: JobFilter },
    TurnSettled { role: String },
    SourceFact { source: String, kind: String },
    MonitorFired { monitor_id: String },
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum JobFilter {
    Any,
    Completed,
    Failed,
    Cancelled,
}

#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct State {
    pub(crate) name: String,
    pub(crate) terminal: bool,
}

#[derive(Clone, Debug, PartialEq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Transition {
    pub(crate) from: String,
    pub(crate) on: Event,
    pub(crate) to: String,
    pub(crate) then: Action,
}

#[derive(Clone, Debug, PartialEq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Step {
    pub(crate) id: String,
    pub(crate) needs: Vec<String>,
    pub(crate) job: Job,
    pub(crate) attempts_max: u32,
}

/// Why a definition cannot be deployed. `cause` names the field or value.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub(crate) struct Invalid {
    pub(crate) code: InvalidCode,
    pub(crate) cause: String,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum InvalidCode {
    AutomationLabelInvalid,
    AutomationPanelOwnerOnly,
    AutomationCheckInvalid,
    AutomationCheckSourceUnsupported,
    AutomationScheduleInvalid,
    AutomationTimeZoneInvalid,
    AutomationEventInvalid,
    AutomationWouldRepeatItself,
    AutomationStatesInvalid,
    AutomationTransitionsInvalid,
    AutomationStepsInvalid,
    AutomationCommandInvalid,
    AutomationNoteInvalid,
    AutomationTargetUnknown,
}

impl InvalidCode {
    pub(crate) const fn as_str(self) -> &'static str {
        match self {
            Self::AutomationLabelInvalid => "automation_label_invalid",
            Self::AutomationPanelOwnerOnly => "automation_panel_owner_only",
            Self::AutomationCheckInvalid => "automation_check_invalid",
            Self::AutomationCheckSourceUnsupported => "automation_check_source_unsupported",
            Self::AutomationScheduleInvalid => "automation_schedule_invalid",
            Self::AutomationTimeZoneInvalid => "automation_time_zone_invalid",
            Self::AutomationEventInvalid => "automation_event_invalid",
            Self::AutomationWouldRepeatItself => "automation_would_repeat_itself",
            Self::AutomationStatesInvalid => "automation_states_invalid",
            Self::AutomationTransitionsInvalid => "automation_transitions_invalid",
            Self::AutomationStepsInvalid => "automation_steps_invalid",
            Self::AutomationCommandInvalid => "automation_command_invalid",
            Self::AutomationNoteInvalid => "automation_note_invalid",
            Self::AutomationTargetUnknown => "automation_target_unknown",
        }
    }
}

type Checked = Result<(), Invalid>;

fn invalid(code: InvalidCode, cause: impl Into<String>) -> Invalid {
    Invalid { code, cause: cause.into() }
}

fn require(holds: bool, code: InvalidCode, cause: &str) -> Checked {
    if holds { Ok(()) } else { Err(invalid(code, cause)) }
}

fn name(value: &str) -> bool {
    !value.trim().is_empty() && value.chars().count() <= MONITOR_NAME_CHARS_MAX && !value.chars().any(char::is_control)
}

impl Definition {
    pub(crate) fn kind(&self) -> Kind {
        match self {
            Self::Panel { .. } => Kind::Panel,
            Self::Check { .. } => Kind::Check,
            Self::Schedule { .. } => Kind::Schedule,
            Self::Event { .. } => Kind::Event,
            Self::StateMachine { .. } => Kind::StateMachine,
            Self::Dag { .. } => Kind::Dag,
        }
    }

    /// The monitor a check watches with; it wakes no one itself, the automation acts on its fire.
    pub(crate) fn monitor(&self) -> Option<MonitorSpec> {
        let Self::Check { source, condition, every, cooldown_ms, .. } = self else { return None };
        Some(MonitorSpec {
            source: source.clone(),
            condition: condition.clone(),
            every: *every,
            debounce_ms: 0,
            cooldown_ms: *cooldown_ms,
            on_fire: OnFire { badge: Badge::None },
            expires: Expires::RunEnd,
            retention: Retention::RunScoped,
        })
    }

    /// Every action this definition can take.
    pub(crate) fn actions(&self) -> Vec<&Action> {
        match self {
            Self::Panel { .. } => Vec::new(),
            Self::Check { then, .. } | Self::Schedule { then, .. } | Self::Event { then, .. } | Self::Dag { then, .. } => vec![then],
            Self::StateMachine { transitions, .. } => transitions.iter().map(|transition| &transition.then).collect(),
        }
    }

    /// Every command this definition can run.
    pub(crate) fn commands(&self) -> Vec<&Job> {
        let steps: &[Step] = match self {
            Self::Dag { steps, .. } => steps,
            Self::Panel { .. } | Self::Check { .. } | Self::Schedule { .. } | Self::Event { .. } | Self::StateMachine { .. } => &[],
        };
        let actions = self.actions().into_iter().filter_map(|action| match action {
            Action::RunCommand { job } => Some(job),
            Action::None {} | Action::Wake { .. } => None,
        });
        steps.iter().map(|step| &step.job).chain(actions).collect()
    }

    pub(crate) fn validate(&self, label: &str) -> Checked {
        require(
            !label.trim().is_empty() && label.chars().count() <= AUTOMATION_LABEL_CHARS_MAX && !label.chars().any(char::is_control),
            InvalidCode::AutomationLabelInvalid,
            "label",
        )?;
        for action in self.actions() {
            action.validate()?;
        }
        match self {
            Self::Panel { .. } => Err(invalid(InvalidCode::AutomationPanelOwnerOnly, "type")),
            Self::Check { source, .. } => {
                // A probe needs its own pinned script approval; `monitor_create` holds that path.
                require(!source.needs_approval(), InvalidCode::AutomationCheckSourceUnsupported, "source: probe needs its own approval; use monitor_create")?;
                match self.monitor().map(|spec| spec.validate()) {
                    Some(Err(refusal)) => Err(invalid(InvalidCode::AutomationCheckInvalid, format!("{refusal:?}"))),
                    Some(Ok(())) | None => Ok(()),
                }
            }
            Self::Schedule { cron, time_zone, .. } => {
                Cron::parse(cron).map_err(|refusal| invalid(InvalidCode::AutomationScheduleInvalid, format!("{}: {cron}", refusal.cause())))?;
                Zone::load(time_zone).map_err(|refusal| {
                    invalid(InvalidCode::AutomationTimeZoneInvalid, format!("{}: {time_zone}", refusal.cause()))
                })?;
                Ok(())
            }
            Self::Event { on, then } => {
                on.validate()?;
                match (on, then) {
                    (Event::TurnSettled { role }, Action::Wake { role: woken, .. }) if role == woken => {
                        Err(invalid(InvalidCode::AutomationWouldRepeatItself, format!("wakes {role} after every {role} turn")))
                    }
                    _ => Ok(()),
                }
            }
            Self::StateMachine { initial, states, transitions, limit } => machine(initial, states, transitions, *limit),
            Self::Dag { steps, .. } => dag(steps),
        }
    }
}

impl Action {
    fn validate(&self) -> Checked {
        match self {
            Self::None {} => Ok(()),
            Self::Wake { role, note } => {
                require(name(role), InvalidCode::AutomationTargetUnknown, "role")?;
                require(
                    !note.trim().is_empty() && note.chars().count() <= AUTOMATION_NOTE_CHARS_MAX,
                    InvalidCode::AutomationNoteInvalid,
                    "note",
                )
            }
            Self::RunCommand { job } => job.card().map(|_| ()),
        }
    }
}

impl Job {
    /// The `command_run` card this job is, under that tool's own checks.
    pub(crate) fn card(&self) -> Result<crate::command_run::CommandCard, Invalid> {
        let raw = serde_json::to_string(self)
            .map_err(|error| invalid(InvalidCode::AutomationCommandInvalid, error.to_string()))?;
        crate::command_run::validated(&raw, None)
            .map_err(|refusal| invalid(InvalidCode::AutomationCommandInvalid, refusal.cause))
    }

    /// The command as one line, for lists.
    pub(crate) fn line(&self) -> String {
        match (&self.argv, &self.command) {
            (Some(argv), _) => argv.join(" "),
            (None, Some(command)) => command.clone(),
            (None, None) => String::new(),
        }
    }
}

impl Event {
    fn validate(&self) -> Checked {
        let named = match self {
            Self::JobSettled { .. } => true,
            Self::TurnSettled { role } => name(role),
            Self::SourceFact { source, kind } => name(source) && name(kind),
            Self::MonitorFired { monitor_id } => name(monitor_id),
        };
        require(named, InvalidCode::AutomationEventInvalid, "on")
    }
}

fn machine(initial: &str, states: &[State], transitions: &[Transition], limit: u32) -> Checked {
    use InvalidCode::{AutomationStatesInvalid as States, AutomationTransitionsInvalid as Transitions};
    require((1..=AUTOMATION_STATES_MAX).contains(&states.len()), States, "states")?;
    require((1..=AUTOMATION_TRANSITIONS_MAX).contains(&transitions.len()), Transitions, "transitions")?;
    require((1..=AUTOMATION_TRANSITION_LIMIT_MAX).contains(&limit), Transitions, "limit")?;
    let names: BTreeSet<&str> = states.iter().map(|state| state.name.as_str()).collect();
    require(names.len() == states.len() && names.iter().all(|value| name(value)), States, "state names")?;
    let terminal = |value: &str| states.iter().any(|state| state.name == value && state.terminal);
    require(names.contains(initial) && !terminal(initial), States, "initial")?;
    for (index, transition) in transitions.iter().enumerate() {
        transition.on.validate()?;
        require(
            names.contains(transition.from.as_str()) && names.contains(transition.to.as_str()) && !terminal(&transition.from),
            Transitions,
            &format!("{} -> {}", transition.from, transition.to),
        )?;
        let repeated = transitions[..index].iter().any(|prior| prior.from == transition.from && prior.on == transition.on);
        require(!repeated, Transitions, &format!("two transitions leave {} on one event", transition.from))?;
    }
    let mut reached = BTreeSet::from([initial]);
    while transitions.iter().any(|item| reached.contains(item.from.as_str()) && reached.insert(item.to.as_str())) {}
    match states.iter().find(|state| !reached.contains(state.name.as_str())) {
        Some(state) => Err(invalid(States, format!("unreachable: {}", state.name))),
        None => Ok(()),
    }
}

fn dag(steps: &[Step]) -> Checked {
    use InvalidCode::AutomationStepsInvalid as Steps;
    require((1..=AUTOMATION_STEPS_MAX).contains(&steps.len()), Steps, "steps")?;
    let ids: BTreeSet<&str> = steps.iter().map(|step| step.id.as_str()).collect();
    require(ids.len() == steps.len() && ids.iter().all(|id| name(id)), Steps, "step ids")?;
    for step in steps {
        step.job.card()?;
        require((1..=AUTOMATION_STEP_ATTEMPTS_MAX).contains(&step.attempts_max), Steps, "attempts_max")?;
        if let Some(missing) = step.needs.iter().find(|need| !ids.contains(need.as_str())) {
            return Err(invalid(Steps, format!("{} needs {missing}, which is no step", step.id)));
        }
    }
    let mut ready: BTreeSet<&str> = BTreeSet::new();
    while steps.iter().any(|step| step.needs.iter().all(|need| ready.contains(need.as_str())) && ready.insert(&step.id)) {}
    match steps.iter().find(|step| !ready.contains(step.id.as_str())) {
        Some(step) => Err(invalid(Steps, format!("{} waits on itself", step.id))),
        None => Ok(()),
    }
}
