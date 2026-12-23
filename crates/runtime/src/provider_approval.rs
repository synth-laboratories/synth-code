use anyhow::{Result, ensure};
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::value::RawValue;
use serde_json::{Number, json};
use std::collections::BTreeMap;

use crate::{
    domain_refusal::DomainRefusalCode,
    fault::{CheckValue, FaultIds, Refusal, RefusalCode, Stage},
    journal::append_explicit,
    run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId},
};

#[derive(Clone, Copy, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum ApprovalPhase {
    Pending,
    Decided,
    Claimed,
    Closed,
}

impl ApprovalPhase {
    pub(crate) const fn as_str(self) -> &'static str {
        match self {
            Self::Pending => "pending",
            Self::Decided => "decided",
            Self::Claimed => "claimed",
            Self::Closed => "closed",
        }
    }
}

pub const SCHEMA: &str = "CREATE TABLE IF NOT EXISTS provider_approvals(
    run TEXT NOT NULL, turn TEXT NOT NULL, request INTEGER NOT NULL, seq INTEGER NOT NULL,
    kind TEXT NOT NULL, decision TEXT, phase TEXT NOT NULL,
    PRIMARY KEY(run,turn,request));";

const MAX_REQUESTS: u64 = 8;
const MAX_REQUEST_BYTES: usize = 8192;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ServerRequest {
    request: u64,
    method: String,
    params: Box<RawValue>,
    params_bytes: usize,
    supported: bool,
}

#[derive(Clone, Copy, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "snake_case")]
enum Kind {
    UserInput,
    Elicitation,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Answers {
    answers: Vec<String>,
}

#[derive(Debug, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub enum ElicitationAction {
    Accept,
    Decline,
    Cancel,
}

/// Method-defined MCP form values, preserved through approval storage and delivery.
#[derive(Debug, Deserialize, Serialize)]
#[serde(untagged)]
pub enum FormValue {
    Null,
    Boolean(bool),
    Number(Number),
    Text(String),
    Items(Vec<FormValue>),
    Properties(BTreeMap<String, FormValue>),
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub enum Decision {
    UserInput {
        answers: BTreeMap<String, Answers>,
    },
    Elicitation {
        action: ElicitationAction,
        content: Option<BTreeMap<String, FormValue>>,
    },
}

#[derive(Deserialize, Serialize)]
#[serde(untagged, deny_unknown_fields)]
enum Reply {
    UserInput {
        answers: BTreeMap<String, Answers>,
    },
    Elicitation {
        action: ElicitationAction,
        content: Option<BTreeMap<String, FormValue>>,
    },
}

impl Decision {
    fn into_reply(self) -> (Kind, Reply) {
        match self {
            Self::UserInput { answers } => (Kind::UserInput, Reply::UserInput { answers }),
            Self::Elicitation { action, content } => {
                (Kind::Elicitation, Reply::Elicitation { action, content })
            }
        }
    }
}

fn metadata<'a>(actor: ActorRef<'a>, turn: &'a str, approval: &'a str) -> FactMetadata<'a> {
    FactMetadata {
        actor,
        cause: CauseRef::Turn(turn),
        subject: SubjectId::Approval(approval),
        turn: Some(turn),
        kind_version: 1,
    }
}

pub fn record(
    tx: &Transaction<'_>,
    run: &str,
    id: &str,
    provider: &str,
    cause: i64,
    request: ServerRequest,
) -> Result<()> {
    let approval = format!("{id}:{}", request.request);
    let count: u64 = tx.query_row(
        "SELECT count(*) FROM provider_approvals WHERE run=? AND turn=?",
        params![run, id],
        |row| row.get(0),
    )?;
    let bytes = request.params_bytes;
    let kind = match request.method.as_str() {
        "item/tool/requestUserInput" => Some(Kind::UserInput),
        "mcpServer/elicitation/request" => Some(Kind::Elicitation),
        _ => None,
    };
    let refusal = if kind.is_none() || !request.supported {
        Some(Refusal {
            code: RefusalCode::UnsupportedServerRequest,
            stage: Stage::Provider,
            retryable: false,
            retry_after_ms: None,
            failed_check: "supported_server_request",
            expected: CheckValue::Text(
                "turn-scoped non-secret user input or MCP form elicitation".into(),
            ),
            actual: CheckValue::Text(request.method.clone()),
            ids: FaultIds::turn(run, id),
        })
    } else if count >= MAX_REQUESTS {
        Some(Refusal::limit(
            RefusalCode::ProviderApprovalLimit,
            Stage::Provider,
            "approval_requests_lt",
            MAX_REQUESTS,
            count,
            FaultIds::turn(run, id),
        ))
    } else if bytes > MAX_REQUEST_BYTES {
        Some(Refusal::limit(
            RefusalCode::ProviderApprovalLimit,
            Stage::Provider,
            "approval_request_bytes_lte",
            MAX_REQUEST_BYTES as u64,
            bytes as u64,
            FaultIds::turn(run, id),
        ))
    } else {
        None
    };
    if let Some(refusal) = refusal {
        append_explicit(
            tx,
            run,
            "approval.refused",
            cause,
            json!({"id":id,"request":request.request,"refusal":refusal}),
            metadata(ActorRef::Engine, id, &approval),
        )?;
        // Supported methods await an operator response, so the bounded rejection
        // is delivered through the same committed control channel.
        if kind.is_some() && request.supported {
            tx.execute(
                "INSERT INTO provider_approvals VALUES(?,?,?,?,?,?, ?)",
                params![
                    run,
                    id,
                    request.request,
                    cause,
                    "null",
                    "null",
                    ApprovalPhase::Decided.as_str()
                ],
            )?;
        }
        return Ok(());
    }
    let seq = append_explicit(
        tx,
        run,
        "approval.requested",
        cause,
        json!({"id":id,"request":request.request,"method":request.method,"params":request.params}),
        metadata(ActorRef::Provider(provider), id, &approval),
    )?;
    tx.execute(
        "INSERT INTO provider_approvals VALUES(?,?,?,?,?,NULL,?)",
        params![
            run,
            id,
            request.request,
            seq,
            serde_json::to_string(&kind)?,
            ApprovalPhase::Pending.as_str()
        ],
    )?;
    Ok(())
}

#[derive(Serialize)]
pub(crate) struct ResolutionReceipt {
    request: u64,
    outcome: ApprovalPhase,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Approval {
    request: u64,
    result: Option<Reply>,
}

pub fn resolve(
    db: &mut Connection,
    run: &str,
    id: &str,
    request: u64,
    decision: Decision,
) -> Result<ResolutionReceipt> {
    let tx = db.transaction()?;
    let (seq, kind, old, phase): (i64, String, Option<String>, String) = tx.query_row(
        "SELECT seq,kind,decision,phase FROM provider_approvals WHERE run=? AND turn=? AND request=?",
        params![run, id, request], |row| Ok((row.get(0)?,row.get(1)?,row.get(2)?,row.get(3)?)),
    ).optional()?.ok_or_else(|| DomainRefusalCode::UnknownProviderApproval.required(Some(run), "provider_approval_exists").with_turn(id))?;
    let (expected_kind, result) = decision.into_reply();
    ensure!(
        serde_json::from_str::<Option<Kind>>(&kind)? == Some(expected_kind),
        DomainRefusalCode::ProviderApprovalKindMismatch
            .required(Some(run), "provider_approval_kind_matches")
            .with_turn(id)
    );
    let encoded = serde_json::to_string(&result)?;
    ensure!(
        encoded.len() <= MAX_REQUEST_BYTES,
        DomainRefusalCode::ProviderApprovalResponseLimit
            .limit(
                Some(run),
                "provider_approval_response_bytes_lte",
                MAX_REQUEST_BYTES as u64,
                encoded.len() as u64
            )
            .with_turn(id)
    );
    if let Some(old) = old {
        ensure!(
            old == encoded,
            DomainRefusalCode::ProviderApprovalDecisionConflict
                .required(Some(run), "provider_approval_decision_matches")
                .with_turn(id)
        );
        let outcome = match phase.as_str() {
            "pending" => ApprovalPhase::Pending,
            "decided" => ApprovalPhase::Decided,
            "claimed" => ApprovalPhase::Claimed,
            "closed" => ApprovalPhase::Closed,
            _ => anyhow::bail!("invalid_provider_approval_phase"),
        };
        return Ok(ResolutionReceipt { request, outcome });
    }
    ensure!(
        phase == ApprovalPhase::Pending.as_str(),
        DomainRefusalCode::ProviderApprovalClosed
            .required(Some(run), "provider_approval_pending")
            .with_turn(id)
    );
    append_explicit(
        &tx,
        run,
        "approval.resolved",
        seq,
        json!({"id":id,"request":request}),
        metadata(ActorRef::Owner, id, &format!("{id}:{request}")),
    )?;
    tx.execute("UPDATE provider_approvals SET decision=?1,phase=?5 WHERE run=?2 AND turn=?3 AND request=?4",
        params![encoded, run, id, request, ApprovalPhase::Decided.as_str()])?;
    tx.commit()?;
    Ok(ResolutionReceipt {
        request,
        outcome: ApprovalPhase::Decided,
    })
}

pub fn claim(tx: &Transaction<'_>, run: &str, id: &str) -> Result<Vec<Approval>> {
    let rows = tx.prepare("SELECT request,decision FROM provider_approvals WHERE run=? AND turn=? AND phase=? ORDER BY request")?
        .query_map(params![run, id, ApprovalPhase::Decided.as_str()], |row| Ok((row.get::<_, u64>(0)?, row.get::<_, String>(1)?)))?
        .collect::<Result<Vec<_>, _>>()?;
    let mut controls = Vec::with_capacity(rows.len());
    for (request, encoded) in rows {
        tx.execute(
            "UPDATE provider_approvals SET phase=?4 WHERE run=?1 AND turn=?2 AND request=?3",
            params![run, id, request, ApprovalPhase::Claimed.as_str()],
        )?;
        controls.push(Approval {
            request,
            result: serde_json::from_str(&encoded)?,
        });
    }
    Ok(controls)
}

pub fn close(tx: &Transaction<'_>, run: &str, id: &str) -> Result<()> {
    let outstanding = tx
        .prepare("SELECT request,seq FROM provider_approvals WHERE run=? AND turn=? AND phase=?")?
        .query_map(params![run, id, ApprovalPhase::Pending.as_str()], |row| {
            Ok((row.get::<_, u64>(0)?, row.get::<_, i64>(1)?))
        })?
        .collect::<Result<Vec<_>, _>>()?;
    for (request, seq) in outstanding {
        append_explicit(
            tx,
            run,
            "approval.closed",
            seq,
            json!({"id":id,"request":request}),
            metadata(ActorRef::Engine, id, &format!("{id}:{request}")),
        )?;
    }
    tx.execute(
        "UPDATE provider_approvals SET phase=?3 WHERE run=?1 AND turn=?2 AND phase=?4",
        params![
            run,
            id,
            ApprovalPhase::Closed.as_str(),
            ApprovalPhase::Pending.as_str()
        ],
    )?;
    Ok(())
}
