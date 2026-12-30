//! Deliver agent-authored messages under the operator's policy.
use crate::advice::facts::{EVENT_GATED_WAKE, WakeDisposition, wake_disposition};
use crate::domain_refusal::DomainRefusalCode;
use crate::fault::{EngineFault, FaultCode, FaultIds, Stage};
use crate::journal::{append_explicit, identifier};
use crate::node_actor::{MailboxMessage, NodeActor};
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use crate::topology::NodePhase;
use anyhow::{Context, Result, ensure};
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::de::{Deserializer, IgnoredAny};
use serde::{Deserialize, Serialize};
use serde_json::json;
use std::collections::BTreeMap;
use std::fmt;

/// Typed configuration failure for missing or malformed `[temper.permissions]` policy sections.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct PolicyConfigError {
    pub(crate) section: &'static str,
    pub(crate) detail: String,
}

impl fmt::Display for PolicyConfigError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "invalid_messaging_policy ({}): {}", self.section, self.detail)
    }
}

impl std::error::Error for PolicyConfigError {}

/// Classify a policy configuration error into a typed `EngineFault` instead of a generic adapter fault.
pub(crate) fn policy_config_fault(error: &anyhow::Error, ids: FaultIds) -> Option<EngineFault> {
    if let Some(policy) = error.chain().find_map(|cause| cause.downcast_ref::<PolicyConfigError>()) {
        return Some(EngineFault::new(
            "engine",
            Stage::Admission,
            FaultCode::PolicyConfigInvalid,
            policy.to_string(),
            ids,
        ));
    }
    if let Some(refusal) = error.chain().find_map(|cause| cause.downcast_ref::<crate::fault::Refusal>())
        && matches!(
            refusal.code,
            crate::fault::RefusalCode::Domain(
                DomainRefusalCode::TemperConfigInvalid | DomainRefusalCode::TemperConfigOutOfBounds
            )
        )
    {
        return Some(EngineFault::new(
            "engine",
            Stage::Admission,
            FaultCode::PolicyConfigInvalid,
            format!("{error:#}"),
            ids,
        ));
    }
    None
}

const SIDE_CLASS: &str = "sideagent";
const DEFAULT_POLICY: &str = include_str!("../synth-code.toml");

#[derive(Deserialize)]
struct Config {
    temper: Temper,
}
#[derive(Deserialize)]
struct Temper {
    permissions: BTreeMap<String, Grants>,
    #[serde(default)]
    tools: BTreeMap<String, ToolGrants>,
}
/// `[temper.tools.<class>]`: the agent tools a role class, or one side agent by name, may call.
#[derive(Deserialize, Default)]
#[serde(default, deny_unknown_fields)]
struct ToolGrants {
    allow: Vec<String>,
}

/// The agent tools `class` may call. The person's `synth-code.toml` in the state folder wins
/// when it names the class; otherwise the shipped grant applies; a class named nowhere may call
/// none. The `synth-code.toml` of the opened repository is another file and is not read here.
pub(crate) fn tool_grants(tx: &Transaction, class: &str) -> Result<Vec<String>> {
    tool_grants_while(tx, class, crate::swarms::offered())
}

fn tool_grants_while(tx: &Transaction, class: &str, swarms: bool) -> Result<Vec<String>> {
    if let Some(own) = crate::temper_config::own_policy_text(tx)?
        && let Some(grants) = parse_config(&own)?.temper.tools.remove(class)
    {
        return Ok(crate::swarms::grant(class, false, swarms, grants.allow));
    }
    let shipped: Config = toml::from_str(DEFAULT_POLICY).context("invalid_messaging_policy")?;
    let allow = shipped.temper.tools.into_iter().find(|(key, _)| key == class).map(|(_, g)| g.allow).unwrap_or_default();
    Ok(crate::swarms::grant(class, true, swarms, allow))
}

/// What `[temper.tools.<name>]` gives one side agent on top of its class. A person's file that names
/// the class replaces the shipped pool, so it has to name the agent too.
pub(crate) fn side_agent_grants(tx: &Transaction, name: &str) -> Result<Vec<String>> {
    const CLASSES: [&str; 3] = ["core", "subagent", SIDE_CLASS];
    if CLASSES.contains(&name) {
        return Ok(Vec::new());
    }
    let own = config(tx)?.temper.tools;
    if own.contains_key(SIDE_CLASS) && !own.contains_key(name) {
        return Ok(Vec::new());
    }
    tool_grants(tx, name)
}

/// The role class ("core", "subagent" or "sideagent") of an open agent.
pub(crate) fn role_class(tx: &Transaction, run: &str, id: &str) -> Result<String> {
    Ok(role(tx, run, id)?.0)
}

/// Queue `text` to `to` from `from` under the `queue` grants; the agent-tool path of `queue_to`.
pub(crate) fn queue_to(
    tx: &Transaction,
    run: &str,
    from: &str,
    cause: i64,
    turn: &str,
    to: &str,
    text: &str,
) -> Result<MessageReceipt> {
    let message = Message { mode: Mode::Queue, to: to.to_owned(), text: text.to_owned(), on: None };
    deliver(tx, run, from, cause, Some(turn), &message, None)
}

enum Origin<'a> {
    Forward(Forward<'a>),
    Monitor(i64),
}

// The journal fact and mailbox delivery commit together. A wake may follow an
// earlier observation of the same fire, including after a process restart.
pub(crate) fn queue_monitor(
    tx: &Transaction,
    step: &crate::tool_registry::StepContext<'_>,
    to: &str,
    text: String,
    seq: i64,
) -> Result<Option<MessageReceipt>> {
    if seq < 1 {
        return Ok(None);
    }
    let valid: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM events WHERE run=? AND seq=? AND kind='monitor.fired'
         AND json_extract(payload,'$.owner')=?)",
        params![step.run, seq, step.actor],
        |row| row.get(0),
    )?;
    if !valid {
        return Ok(None);
    }
    let message = Message { mode: Mode::Queue, to: to.to_owned(), text, on: None };
    deliver(
        tx,
        step.run,
        step.actor,
        step.cause,
        Some(step.turn),
        &message,
        Some(Origin::Monitor(seq)),
    )
    .map(Some)
}

/// Forward the immutable source message with a separate optional instruction.
pub(crate) struct Forward<'a> {
    pub(crate) message_seq: i64,
    pub(crate) request: Option<&'a str>,
    pub(crate) review: Option<(i64, Vec<serde_json::Value>)>,
}

pub(crate) fn forward_to(
    tx: &Transaction, step: &crate::tool_registry::StepContext<'_>, to: &str, text: String,
    lineage: Forward<'_>,
) -> Result<MessageReceipt> {
    let message = Message { mode: Mode::Queue, to: to.to_owned(), text, on: None };
    deliver(
        tx,
        step.run,
        step.actor,
        step.cause,
        Some(step.turn),
        &message,
        Some(Origin::Forward(lineage)),
    )
}
#[derive(Deserialize, Default)]
#[serde(default, deny_unknown_fields)]
struct Grants {
    queue: Vec<String>,
    wake: Vec<String>,
    interrupt: Vec<String>,
}
#[derive(Debug, Clone, Copy, Deserialize, Serialize)]
#[serde(rename_all = "lowercase")]
pub(crate) enum Mode {
    Queue,
    Wake,
    Interrupt,
}
#[derive(Debug, Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Message {
    mode: Mode,
    to: String,
    text: String,
    on: Option<String>,
}

#[derive(Serialize)]
#[serde(untagged)]
pub(crate) enum MessageReceipt {
    Delivered {
        message: i64,
        to: String,
        mode: Mode,
    },
}

fn parse_config(text: &str) -> Result<Config> {
    let raw: toml::Value = toml::from_str(text).map_err(|err| {
        anyhow::Error::new(PolicyConfigError {
            section: "temper.permissions",
            detail: format!("failed to parse policy TOML: {err}"),
        })
    })?;
    let Some(temper) = raw.get("temper").and_then(toml::Value::as_table) else {
        return Err(anyhow::Error::new(PolicyConfigError {
            section: "temper.permissions",
            detail: "missing required [temper] and [temper.permissions] configuration sections in synth-code.toml".to_owned(),
        }));
    };
    match temper.get("permissions") {
        None => {
            return Err(anyhow::Error::new(PolicyConfigError {
                section: "temper.permissions",
                detail: "missing required [temper.permissions] configuration section in synth-code.toml".to_owned(),
            }));
        }
        Some(value) if !value.is_table() => {
            return Err(anyhow::Error::new(PolicyConfigError {
                section: "temper.permissions",
                detail: "expected [temper.permissions] configuration section to be a TOML table in synth-code.toml".to_owned(),
            }));
        }
        Some(_) => {}
    }
    toml::from_str(text).map_err(|err| {
        anyhow::Error::new(PolicyConfigError {
            section: "temper.permissions",
            detail: format!("invalid [temper.permissions] configuration in synth-code.toml: {err}"),
        })
    })
}

fn config(tx: &Transaction) -> Result<Config> {
    // `[temper.limits]` and `[temper.roles]` are parsed by `temper_config`; this reads the rest.
    parse_config(&crate::temper_config::policy_text(tx)?)
}

fn role(tx: &Transaction, run: &str, id: &str) -> Result<(String, String)> {
    match id {
        "core" => Ok(("core".into(), String::new())),
        "side" => Ok(("sideagent".into(), "core".into())),
        // SYN-6425: an enabled agent of the applied agent set (profile data) is the
        // `sideagent` class under core, with no delegated node.
        _ if is_enabled_profile_agent(tx, run, id)? => {
            Ok(("sideagent".into(), "core".into()))
        }
        _ => {
            let parent = tx
                .query_row(
                    "SELECT parent FROM nodes WHERE run=? AND id=? AND state=?",
                    params![run, id, NodePhase::Open.as_str()],
                    |r| r.get::<_, String>(0),
                )
                .optional()?
                .ok_or_else(|| {
                    DomainRefusalCode::OpenAgentRequired.required(Some(run), "agent_open")
                })?;
            let (class, _) = crate::topology::assignment(tx, run, id, "subagent", "sideagent")?;
            Ok((class.into(), parent))
        }
    }
}

fn is_enabled_profile_agent(db: &Connection, run: &str, id: &str) -> Result<bool> {
    if matches!(id, "core" | "side") {
        return Ok(false);
    }
    Ok(crate::profile_agents::store::active(db, run)?
        .is_some_and(|set| set.agents.iter().any(|agent| agent.enabled && agent.name == id)))
}

/// Whether `id` names a side agent that has no node: `side`, `advisor`, or an enabled profile agent.
pub(crate) fn names_side_agent(db: &Connection, run: &str, id: &str) -> Result<bool> {
    Ok(matches!(id, "side" | "advisor") || is_enabled_profile_agent(db, run, id)?)
}

/// Whether a node of this stored kind is a side agent.
pub(crate) fn side_agent_kind(kind: Option<&str>) -> bool {
    matches!(kind, Some("side_agent" | "sideagent" | "side"))
}

/// Whether `id` is a side agent (`side`, `advisor`, an enabled profile agent, or a side-agent node).
pub(crate) fn is_side_agent(tx: &Transaction, run: &str, id: &str) -> Result<bool> {
    if names_side_agent(tx, run, id)? {
        return Ok(true);
    }
    let kind: Option<String> = tx
        .query_row(
            "SELECT json_extract(input,'$[1]') FROM nodes WHERE run=?1 AND id=?2",
            params![run, id],
            |row| row.get(0),
        )
        .optional()?;
    Ok(side_agent_kind(kind.as_deref()))
}

fn authorized(tx: &Transaction, run: &str, from: &str, m: &Message) -> Result<String> {
    DomainRefusalCode::InvalidMessageText.text(Some(run), "agent_message_bytes", &m.text, 2048)?;
    let (class, parent) = role(tx, run, from)?;
    let target = match m.to.as_str() {
        "advisor" if !is_enabled_profile_agent(tx, run, "advisor")? => "side",
        "self" => from,
        "parent" => &parent,
        id => id,
    };
    ensure!(
        identifier(target),
        DomainRefusalCode::InvalidMessageTarget
            .required(Some(run), "agent_message_target_identifier")
    );
    let (target_class, _) = role(tx, run, target)?;
    let cfg = config(tx)?;
    let grants = cfg.temper.permissions.get(&class).ok_or_else(|| {
        DomainRefusalCode::MessagePermissionDenied.required(Some(run), "agent_class_message_grant")
    })?;
    let allowed = match m.mode {
        Mode::Queue => &grants.queue,
        Mode::Wake => &grants.wake,
        Mode::Interrupt => &grants.interrupt,
    };
    ensure!(
        allowed.iter().any(|s| match s.as_str() {
            "self" => from == target,
            "parent" => parent == target,
            "core" => target_class == "core",
            "subagents" => target_class == "subagent",
            "sideagents" => target_class == "sideagent",
            _ => false,
        }),
        DomainRefusalCode::MessagePermissionDenied
            .required(Some(run), "agent_message_target_granted")
    );
    Ok(target.into())
}

fn deliver(
    tx: &Transaction,
    run: &str,
    from: &str,
    cause: i64,
    turn: Option<&str>,
    m: &Message,
    lineage: Option<Origin<'_>>,
) -> Result<MessageReceipt> {
    let to = authorized(tx, run, from, m)?;
    let asked = match (&lineage, turn) {
        (Some(Origin::Forward(forward)), _) => crate::review_standing::author_turn(tx, run, forward.message_seq)?,
        (_, turn) => turn.map(str::to_owned),
    };
    let mut payload = match lineage {
        None => json!({"from":from,"to":to,"summary":m.text,"mode":m.mode}),
        Some(Origin::Monitor(seq)) => {
            let previous = tx
                .query_row(
                    "SELECT seq FROM events WHERE run=? AND seq>? AND kind='agent.message'
                     AND json_extract(payload,'$.from')=? AND json_extract(payload,'$.to')=?
                     AND json_extract(payload,'$.monitor_fact_seq')=? ORDER BY seq LIMIT 1",
                    params![run, seq, from, to, seq],
                    |row| row.get::<_, i64>(0),
                )
                .optional()?;
            if let Some(message) = previous {
                return Ok(MessageReceipt::Delivered { message, to, mode: Mode::Queue });
            }
            json!({"from":from,"to":to,"summary":m.text,"mode":m.mode,"monitor_fact_seq":seq})
        }
        Some(Origin::Forward(lineage)) => {
            let mut payload = json!({"from":from,"to":to,"summary":m.text,"mode":m.mode,
                "forward_message_seq":lineage.message_seq,"request":lineage.request});
            if let Some((review_seq, evidence)) = lineage.review {
                payload["review_seq"] = json!(review_seq);
                payload["evidence"] = json!(evidence);
            }
            payload
        }
    };
    if let Some(asked) = asked
        && let Some(newer) = crate::review_handoff::newer_result(tx, run, &asked)?
    {
        payload[crate::review_standing::NEWER_RESULT] = json!(newer);
    }
    let msg = append_explicit(
        tx,
        run,
        "agent.message",
        cause,
        payload,
        FactMetadata {
            actor: ActorRef::Agent(from),
            cause: turn.map_or(CauseRef::Node(from), CauseRef::Turn),
            subject: SubjectId::Node(&to),
            turn,
            kind_version: 1,
        },
    )?;
    let text = &m.text;
    let message = match m.mode {
        Mode::Queue => MailboxMessage::Queue { text },
        Mode::Wake => MailboxMessage::Wake { from, text },
        Mode::Interrupt => MailboxMessage::Interrupt,
    };
    NodeActor { run, id: &to }.deliver(tx, msg, message)?;
    if matches!(m.mode, Mode::Queue) && is_enabled_profile_agent(tx, run, &to)? {
        crate::wakes::fire_message(tx, run, &to, msg, 0)?;
    }
    // Only the Manager's request brings an idle Core back; other side agents' queued notes
    // wait for Core's next step or turn (`wakes::core_manager`).
    if matches!(m.mode, Mode::Queue)
        && from == crate::wakes::core_manager::MANAGER
        && to == "core"
        && is_enabled_profile_agent(tx, run, from)?
    {
        crate::wakes::core_manager::fire(tx, run, msg)?;
    }
    Ok(MessageReceipt::Delivered {
        message: msg,
        to,
        mode: m.mode,
    })
}

pub(crate) fn checked(
    tx: &Transaction,
    run: &str,
    from: &str,
    cause: i64,
    f: impl FnOnce() -> Result<()>,
) -> Result<()> {
    tx.execute("SAVEPOINT agent_delivery", [])?;
    match f() {
        Ok(()) => {
            tx.execute("RELEASE agent_delivery", [])?;
        }
        Err(e) => {
            tx.execute("ROLLBACK TO agent_delivery", [])?;
            tx.execute("RELEASE agent_delivery", [])?;
            if e.downcast_ref::<rusqlite::Error>().is_some()
                && !matches!(
                    e.downcast_ref::<rusqlite::Error>(),
                    Some(rusqlite::Error::QueryReturnedNoRows)
                )
            {
                return Err(e);
            }
            let payload = if let Some(refusal) = e.downcast_ref::<crate::fault::Refusal>() {
                json!({"from":from,"reason":refusal.to_string(),"refusal":refusal})
            } else {
                let fault = EngineFault::new(
                    "daemon",
                    Stage::Journal,
                    FaultCode::CommandFailed,
                    "Agent message processing failed",
                    FaultIds {
                        run: Some(run.into()),
                        turn: None,
                    },
                );
                // Keep the underlying cause: a generic code alone hides real engine faults.
                json!({"from":from,"reason":fault.detail.code,"fault":fault,"cause":format!("{e:#}")})
            };
            append_explicit(
                tx,
                run,
                "agent.message_refused",
                cause,
                payload,
                FactMetadata {
                    actor: ActorRef::Engine,
                    cause: CauseRef::Node(from),
                    subject: SubjectId::Node(from),
                    turn: None,
                    kind_version: 1,
                },
            )?;
        }
    }
    Ok(())
}

pub fn reject_reply<'de, D>(
    tx: &Transaction,
    run: &str,
    from: &str,
    turn: &str,
    seq: i64,
    result: D,
) -> Result<()>
where
    D: Deserializer<'de>,
    D::Error: std::error::Error + Send + Sync + 'static,
{
    #[derive(Deserialize)]
    struct Reply<'a> {
        #[serde(borrow)]
        messages: Option<Vec<ReplyMessage<'a>>>,
    }
    #[derive(Deserialize)]
    struct ReplyMessage<'a> {
        #[serde(borrow)]
        text: Option<std::borrow::Cow<'a, str>>,
    }
    #[derive(Deserialize, Eq, Ord, PartialEq, PartialOrd)]
    #[serde(rename_all = "snake_case")]
    enum AgentEnvelopeKey {
        AgentMessage,
        WorkflowStatus,
        AgentDelegate,
        AgentTopic,
        #[serde(other)]
        Other,
    }
    let reply =
        Reply::deserialize(result).context("read provider reply for agent envelope check")?;
    for (index, message) in reply.messages.into_iter().flatten().enumerate() {
        let Some(text) = message.text else {
            continue;
        };
        let Ok(envelope) = serde_json::from_str::<BTreeMap<AgentEnvelopeKey, IgnoredAny>>(&text)
        else {
            continue;
        };
        if envelope.keys().any(|key| *key != AgentEnvelopeKey::Other) {
            let refusal = DomainRefusalCode::LegacyAgentEnvelope
                .required(Some(run), "provider_tool_call_required")
                .with_turn(turn);
            crate::journal::append_explicit(
                tx,
                run,
                "agent.message_refused",
                seq,
                json!({"from":from,"message_index":index,"refusal":refusal}),
                crate::run_facts::FactMetadata {
                    actor: crate::run_facts::ActorRef::Agent(from),
                    cause: crate::run_facts::CauseRef::Turn(turn),
                    subject: crate::run_facts::SubjectId::Turn(turn),
                    turn: Some(turn),
                    kind_version: 1,
                },
            )?;
        }
    }
    Ok(())
}

pub fn fire(tx: &Transaction, run: &str, on: &str, event: i64) -> Result<()> {
    let mut q = tx.prepare(
        "SELECT b.id,b.owner,b.definition,
            CASE e.kind WHEN 'core.box.armed' THEN 'legacy-agent-box-' || b.id
                ELSE json_extract(e.payload,'$.wake_id') END,b.event
         FROM agent_boxes b JOIN events e ON e.run=b.run AND e.seq=b.id
         WHERE b.run=? ORDER BY b.id",
    )?;
    let rows = q
        .query_map([run], |r| {
            Ok((
                r.get::<_, i64>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, String>(2)?,
                r.get::<_, String>(3)?,
                r.get::<_, String>(4)?,
            ))
        })?
        .collect::<Result<Vec<_>, _>>()?;
    for (id, owner, raw, wake_id, registered_trigger) in rows {
        if crate::composition::source_kind(&registered_trigger) != on {
            continue;
        }
        let message: Message = serde_json::from_str(&raw)?;
        if message.on.as_deref() == Some("core.node.complete") && on == "node.closed" {
            let complete: bool = tx.query_row(
                "SELECT coalesce(json_extract(payload,'$.status')=?3,kind='core.node.complete')
                 FROM events WHERE run=?1 AND seq=?2",
                params![
                    run,
                    event,
                    engine_core::lifecycle::AgentStatus::Completed.as_str()
                ],
                |row| row.get(0),
            )?;
            if !complete {
                continue;
            }
        }
        tx.execute(
            "DELETE FROM agent_boxes WHERE run=? AND id=?",
            params![run, id],
        )?;
        let seq = wake_disposition(
            tx,
            run,
            event,
            &wake_id,
            EVENT_GATED_WAKE,
            WakeDisposition::Fire,
            json!({"box":id,"owner":owner,"source":event}),
        )?;
        checked(tx, run, &owner, seq, || {
            deliver(tx, run, &owner, seq, None, &message, None)?;
            Ok(())
        })?;
    }
    Ok(())
}

pub fn check_wake(tx: &Transaction, run: &str, role: &str, payload: &str) -> Result<()> {
    #[derive(Deserialize)]
    struct MessageWake {
        from: String,
        goal: String,
    }
    let event: MessageWake = serde_json::from_str(payload).context("read directed wake")?;
    authorized(
        tx,
        run,
        &event.from,
        &Message {
            mode: Mode::Wake,
            to: role.into(),
            text: event.goal,
            on: None,
        },
    )?;
    Ok(())
}

pub fn advice(tx: &Transaction, run: &str, seq: i64, text: &str) -> Result<()> {
    let m = Message {
        mode: Mode::Queue,
        to: "core".into(),
        text: text.into(),
        on: None,
    };
    checked(tx, run, "side", seq, || {
        deliver(tx, run, "side", seq, None, &m, None)?;
        Ok(())
    })
}

#[cfg(test)]
#[path = "messaging_grants_tests.rs"]
mod grants_tests;

#[cfg(test)]
mod policy_tests {
    use super::*;

    #[test]
    fn missing_permissions_section_emits_typed_policy_config_fault() -> Result<()> {
        let incomplete = "[temper.roles.core]\nmax_concurrent_subagents = 2\n";
        let err = parse_config(incomplete)
            .err()
            .ok_or_else(|| anyhow::anyhow!("missing permissions must fail closed"))?;
        let fault = policy_config_fault(&err, FaultIds::turn("run-1", "turn-1"))
            .ok_or_else(|| anyhow::anyhow!("missing permissions must map to PolicyConfigInvalid fault"))?;
        assert_eq!(fault.detail.code, FaultCode::PolicyConfigInvalid);
        assert_eq!(fault.detail.code.name(), "policy_config_invalid");
        assert!(!fault.in_doubt);
        assert!(fault.detail.cause.contains("[temper.permissions]"));
        assert!(fault.label.contains("[temper.permissions]"));
        Ok(())
    }

    #[test]
    fn non_table_permissions_section_fails_closed_as_policy_config_fault() -> Result<()> {
        let bad = "[temper]\npermissions = \"all\"\n";
        let err = parse_config(bad)
            .err()
            .ok_or_else(|| anyhow::anyhow!("non-table permissions must fail closed"))?;
        let fault = policy_config_fault(&err, FaultIds::turn("run-1", "turn-2"))
            .ok_or_else(|| anyhow::anyhow!("invalid permissions must map to PolicyConfigInvalid fault"))?;
        assert_eq!(fault.detail.code, FaultCode::PolicyConfigInvalid);
        assert!(fault.detail.cause.contains("[temper.permissions]"));
        Ok(())
    }

    #[test]
    fn valid_policy_with_permissions_parses() -> Result<()> {
        let valid = "[temper.roles.core]\nmax_concurrent_subagents = 2\n\n[temper.permissions.core]\nqueue = [\"subagent\"]\n";
        let cfg = parse_config(valid)?;
        assert_eq!(cfg.temper.permissions["core"].queue, vec!["subagent"]);
        Ok(())
    }
}
