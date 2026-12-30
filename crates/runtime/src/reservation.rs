//! Record the contract selected at admission, before starting a provider.
use anyhow::{Context, Result, ensure};
use rusqlite::Transaction;
use serde::{Deserialize, Serialize};

use crate::advice::facts::{WakeOrigin, wake_origin};
use crate::budgets::LIMITS;
use crate::domain_refusal::DomainRefusalCode;
use crate::journal::append_explicit;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};

#[derive(Clone, Copy, Serialize)]
#[serde(rename_all = "snake_case")]
enum Purpose {
    Reply,
    Edit,
    Advice,
    Wake,
    MonitorWake,
    Delegated,
}

#[derive(Serialize)]
#[serde(rename_all = "snake_case")]
enum OutputContract {
    Text,
    AdviceJson,
    FileJson,
}

#[derive(Deserialize)]
struct Trigger {
    id: Option<String>,
    input_id: Option<String>,
}

#[derive(Serialize)]
pub(crate) struct Details<'a> {
    pub(crate) workspace_write: bool,
    pub(crate) model: Option<&'a str>,
    #[serde(flatten)]
    pub(crate) effort: crate::effort_policy::ReservedEffort,
    pub(crate) service_tier: Option<&'a str>,
    pub(crate) profile: &'a str,
    pub(crate) context_ref: &'a crate::blobs::BlobRef,
    /// The byte of the context where what the turn must do begins; absent when the whole text is the request.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) ask_at: Option<usize>,
    pub(crate) cohort: Option<&'a crate::advice::Cohort>,
    pub(crate) documents: &'a [crate::documents::Document],
    pub(crate) thread: Option<&'a str>,
    pub(crate) provider_thread_binding: Option<&'a crate::models::ThreadBinding>,
    pub(crate) active_sources: &'a [crate::provider_session::SourceGrant],
    pub(crate) checkpoint: Option<crate::stream::CheckpointRef<'a>>,
    pub(crate) inbox: &'a [crate::node_actor::QueuedMessage],
}

#[derive(Serialize)]
struct TriggerContract<'a> {
    cause: &'a CauseRef<'a>,
    seq: i64,
}

#[derive(Serialize)]
struct Deadline {
    timeout_seconds: u64,
}

#[derive(Serialize)]
struct Budgets {
    text_bytes: usize,
    output_bytes: usize,
    activity_bytes: usize,
}

#[derive(Serialize)]
struct Capabilities {
    threaded: bool,
    steerable: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    owner_steering: Option<&'static str>,
    streams: bool,
}

#[derive(Serialize)]
struct Contract<'a> {
    id: &'a str,
    role: &'a str,
    provider: &'a str,
    purpose: Purpose,
    output_contract: OutputContract,
    node: &'a str,
    display_name: &'a str,
    trigger: TriggerContract<'a>,
    steerable: bool,
    deadline: Deadline,
    budgets: Budgets,
    capabilities: Capabilities,
    #[serde(flatten)]
    details: Details<'a>,
}

pub(crate) struct Reservation<'a> {
    pub run: &'a str,
    pub id: &'a str,
    pub node: &'a str,
    pub provider: &'a str,
    pub cause_seq: i64,
    pub cause_kind: &'a str,
    pub cause_payload: &'a str,
}

impl Reservation<'_> {
    pub(crate) fn append(self, tx: &Transaction<'_>, details: Details<'_>) -> Result<i64> {
        ensure!(
            self.provider != crate::models::Provider::Retired.id(),
            DomainRefusalCode::ProviderRetired.required(Some(self.run), "reservation_provider_dispatchable")
        );
        let origin = wake_origin(self.cause_kind, self.cause_payload)?;
        let edit = crate::file_edit_facts::request_effect(self.cause_kind, self.cause_payload)?;
        let purpose = match self.cause_kind {
            _ if edit.is_some() => Purpose::Edit,
            "wake.scheduled" if origin == Some(WakeOrigin::Monitor) => Purpose::MonitorWake,
            "wake.scheduled" if origin == Some(WakeOrigin::Advice) => Purpose::Advice,
            "wake.scheduled" if origin == Some(WakeOrigin::Delegated) => Purpose::Delegated,
            "wake.scheduled" => Purpose::Wake,
            _ if self.node != "core" && self.node != "side" => Purpose::Delegated,
            _ => Purpose::Reply,
        };
        let contract = match purpose {
            Purpose::Edit => OutputContract::FileJson,
            Purpose::Advice => OutputContract::AdviceJson,
            _ => OutputContract::Text,
        };
        let input = if matches!(self.cause_kind, "input.received" | "user.message") {
            let trigger: Trigger = serde_json::from_str(self.cause_payload)?;
            Some(
                trigger
                    .input_id
                    .or(trigger.id)
                    .context("input_trigger_identity")?,
            )
        } else {
            None
        };
        let cause = if let Some(effect) = edit.as_deref() {
            CauseRef::Effect(effect)
        } else if let Some(input) = input.as_deref() {
            CauseRef::Input(input)
        } else {
            match self.cause_kind {
                "core.node.opened" | "node.opened" => CauseRef::Node(self.node),
                "wake.scheduled" if origin == Some(WakeOrigin::Delegated) => {
                    CauseRef::Node(self.node)
                }
                _ => CauseRef::System(self.cause_kind),
            }
        };
        let reader = crate::step_steering::Reader::of(tx, self.run, self.node)?;
        // No dispatchable provider holds a steerable thread.
        let can_steer = false;
        let payload = serde_json::to_value(Contract {
            id: self.id,
            role: self.node,
            provider: self.provider,
            purpose,
            output_contract: contract,
            node: self.node,
            display_name: self.node,
            trigger: TriggerContract {
                cause: &cause,
                seq: self.cause_seq,
            },
            steerable: can_steer,
            deadline: Deadline {
                timeout_seconds: LIMITS.timeout_seconds(self.node, self.provider),
            },
            budgets: Budgets {
                text_bytes: LIMITS.text_bytes,
                output_bytes: LIMITS.output_bytes,
                activity_bytes: LIMITS.activity_bytes,
            },
            capabilities: Capabilities {
                threaded: can_steer,
                steerable: can_steer,
                owner_steering: crate::step_steering::supported(reader, self.provider)
                    .then_some(crate::step_steering::CAPABILITY),
                streams: self.provider != "synth-swarms",
            },
            details,
        })?;
        append_explicit(
            tx,
            self.run,
            "turn.reserved",
            self.cause_seq,
            payload,
            FactMetadata {
                actor: ActorRef::Engine,
                cause,
                subject: SubjectId::Turn(self.id),
                turn: Some(self.id),
                kind_version: 1,
            },
        )
    }
}
