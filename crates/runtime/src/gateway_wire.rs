//! Bounded cancellation-safe framing for multiplexed Unix connections.
use anyhow::Result;
use serde::Deserialize;
#[expect(
    clippy::disallowed_types,
    reason = "the wire discriminator reads an untyped request before decoding its closed command"
)]
use serde_json::Value;
use tokio::{
    io::{AsyncBufReadExt, BufReader},
    net::unix::OwnedReadHalf,
    time::{Instant, timeout_at},
};

use super::{FRAME_TIMEOUT, invalid_request};
use crate::{
    fault::{EngineFault, FaultCode, FaultIds, Refusal, RefusalCode, Stage},
    protocol::{Command, GatewayCommand, Request, WireRequest},
};

pub(super) const FRAME_BYTES_MAX: usize = crate::protocol::MAX_FRAME_BYTES;

pub(super) struct Frame {
    pub version: u64,
    pub id: Option<u64>,
    pub request: Result<(Option<u64>, Incoming)>,
    pub fatal: bool,
}

pub(super) enum Incoming {
    Command(Request),
    Gateway {
        run: String,
        viewer: Option<String>,
        command: GatewayCommand,
    },
}

pub(super) struct Reader {
    reader: BufReader<OwnedReadHalf>,
    pending: Vec<u8>,
    deadline: Option<Instant>,
}

impl Reader {
    pub(super) fn new(reader: OwnedReadHalf) -> Self {
        Self {
            reader: BufReader::new(reader),
            pending: Vec::new(),
            deadline: Some(Instant::now() + FRAME_TIMEOUT),
        }
    }

    pub(super) async fn next(&mut self) -> Option<Frame> {
        // A partial frame keeps its original deadline across select cancellation.
        // A connection parked between complete frames can remain idle indefinitely.
        loop {
            let buffered = match self.deadline {
                Some(deadline) => match timeout_at(deadline, self.reader.fill_buf()).await {
                    Ok(result) => result,
                    Err(_) => return Some(fatal(frame_timeout(deadline).into())),
                },
                None => self.reader.fill_buf().await,
            };
            let bytes = match buffered {
                Ok(bytes) => bytes,
                Err(error) => {
                    return Some(fatal(
                        EngineFault::new(
                            "daemon",
                            Stage::Request,
                            FaultCode::RequestTransport,
                            error.to_string(),
                            FaultIds::default(),
                        )
                        .into(),
                    ));
                }
            };
            if bytes.is_empty() {
                if self.pending.is_empty() {
                    return None;
                }
                // EOF ended a partial line within the byte limit.
                let mut refusal = invalid_request("newline_delimited_request", FaultIds::default());
                refusal.code = RefusalCode::FrameLimit;
                return Some(fatal(refusal.into()));
            }
            let newline = bytes.iter().position(|byte| *byte == b'\n');
            let length = newline.map_or(bytes.len(), |position| position + 1);
            if self.pending.len() + length > FRAME_BYTES_MAX {
                return Some(fatal(frame_limit(self.pending.len() + length).into()));
            }
            self.pending.extend_from_slice(&bytes[..length]);
            self.reader.consume(length);
            if newline.is_some() {
                let frame = parse(&self.pending);
                self.pending.clear();
                self.deadline = None;
                return Some(frame);
            }
            self.deadline
                .get_or_insert_with(|| Instant::now() + FRAME_TIMEOUT);
        }
    }
}

/// Routing hints remain separate from the fully decoded command.
struct Header {
    version: Option<u64>,
    id: Option<u64>,
    gateway: Option<GatewayOperation>,
}

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
enum GatewayOperation {
    Initialize,
    MacPanelHost,
    Subscribe,
    #[serde(rename = "source.subscribe")]
    SourceSubscribe,
}

#[expect(
    clippy::disallowed_types,
    reason = "verifies JSON syntax and extracts routing hints before strict wire decoding"
)]
fn parse(line: &[u8]) -> Frame {
    let value = serde_json::from_slice::<Value>(line);
    // Preserve routing hints even when correlated requests fail full schema
    // decoding, including a valid ID beside an invalid command.
    let header = match &value {
        Ok(value) => Header {
            version: value["version"].as_u64(),
            id: value["id"].as_u64(),
            gateway: GatewayOperation::deserialize(&value["command"]["op"]).ok(),
        },
        Err(_) => Header {
            version: None,
            id: None,
            gateway: None,
        },
    };
    Frame {
        version: header.version.unwrap_or_default(),
        id: header.id,
        request: value
            .map_err(schema_error)
            .and_then(|_| decode(line, header)),
        fatal: false,
    }
}

fn decode(line: &[u8], header: Header) -> Result<(Option<u64>, Incoming)> {
    if let Some(version) = header.version
        && version != 1
        && version != 2
    {
        return Err(version_error(crate::protocol::WIRE_VERSION, version));
    }
    if header.version == Some(2) && header.gateway.is_some() {
        let parsed =
            serde_json::from_slice::<WireRequest<GatewayCommand>>(line).map_err(schema_error)?;
        validate_id(&parsed)?;
        return Ok((
            parsed.id,
            Incoming::Gateway {
                run: parsed.run,
                viewer: parsed.viewer,
                command: parsed.command,
            },
        ));
    }
    let parsed = serde_json::from_slice::<WireRequest<Command>>(line).map_err(schema_error)?;
    validate_id(&parsed)?;
    Ok((
        parsed.id,
        Incoming::Command(Request {
            version: parsed.version,
            viewer: parsed.viewer,
            run: parsed.run,
            command: parsed.command,
        }),
    ))
}

fn validate_id<C>(parsed: &WireRequest<C>) -> Result<()> {
    if parsed.version == 2 && !parsed.id.is_some_and(|id| id > 0) {
        return Err(invalid_request("positive_request_id", super::run_ids(&parsed.run)).into());
    }
    if parsed.version == 1 && parsed.id.is_some() {
        return Err(
            invalid_request("legacy_request_id_absent", super::run_ids(&parsed.run)).into(),
        );
    }
    Ok(())
}

fn fatal(error: anyhow::Error) -> Frame {
    Frame {
        version: 0,
        id: None,
        request: Err(error),
        fatal: true,
    }
}

pub(super) fn version_error(expected: u64, received: u64) -> anyhow::Error {
    Refusal::limit(
        RefusalCode::ProtocolVersion,
        Stage::Request,
        "protocol_version_eq",
        expected,
        received,
        FaultIds::default(),
    )
    .into()
}

fn frame_limit(actual: usize) -> Refusal {
    Refusal::limit(
        RefusalCode::FrameLimit,
        Stage::Request,
        "frame_bytes_lte",
        FRAME_BYTES_MAX as u64,
        actual as u64,
        FaultIds::default(),
    )
}

fn frame_timeout(deadline: Instant) -> Refusal {
    let milliseconds = FRAME_TIMEOUT.as_millis() as u64;
    Refusal::limit(
        RefusalCode::FrameTimeout,
        Stage::Request,
        "request_frame_arrival_ms_lt",
        milliseconds,
        milliseconds.saturating_add(deadline.elapsed().as_millis() as u64),
        FaultIds::default(),
    )
}

fn schema_error(error: serde_json::Error) -> anyhow::Error {
    let mut refusal = invalid_request("request_schema", FaultIds::default());
    refusal.expected = crate::fault::CheckValue::Text("versioned request object".into());
    refusal.actual = crate::fault::CheckValue::Text(format!(
        "{:?} at line {} column {}",
        error.classify(),
        error.line(),
        error.column()
    ));
    refusal.into()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn malformed_job_settlement_wire_refusal_omits_witness() -> Result<()> {
        let witness = "sensitive-noncanonical-witness";
        let raw = serde_json::to_vec(&serde_json::json!({
            "version": 2, "id": 3, "run": "code-launch",
            "command": {
                "op": "job.launch.settle", "job": "a".repeat(64),
                "request_sha256": "b".repeat(64), "custody": witness,
                "terminal": {"state": "failed", "exit_code": 7, "settled_at_ns": 42},
            },
        }))?;
        let frame = parse(&raw);
        assert_eq!(frame.id, Some(3));
        let error = frame.request.err().ok_or_else(|| anyhow::anyhow!("malformed witness accepted"))?;
        let refusal = error.downcast_ref::<Refusal>().ok_or_else(|| anyhow::anyhow!("schema refusal required"))?;
        assert_eq!(refusal.failed_check, "request_schema");
        assert!(!format!("{error:?}").contains(witness));
        assert!(!serde_json::to_string(refusal)?.contains(witness));
        Ok(())
    }

    #[test]
    fn full_and_scoped_subscriptions_require_v2_and_keep_request_ids() -> Result<()> {
        let full =
            parse(br#"{"version":2,"id":11,"run":"run","command":{"op":"subscribe","after":7}}"#);
        assert!(matches!(
            full.request?,
            (
                Some(11),
                Incoming::Gateway {
                    command: GatewayCommand::Subscribe { after: 7, agent_ui: None },
                    ..
                }
            )
        ));
        let scoped = parse(br#"{"version":2,"id":12,"run":"run","command":{"op":"source.subscribe","after":8,"source":"job","view_id":"view"}}"#);
        assert!(matches!(
            scoped.request?,
            (Some(12), Incoming::Gateway { command: GatewayCommand::SourceSubscribe {
                after: 8, source, view_id
            }, .. }) if source.as_str() == "job" && view_id.as_str() == "view"
        ));

        let legacy = parse(br#"{"version":1,"run":"run","command":{"op":"subscribe","after":0}}"#);
        assert!(legacy.request.is_err());
        let malformed = parse(br#"{"version":2,"id":13,"run":"run","command":{"op":"source.subscribe","after":0,"source":"job"}}"#);
        assert_eq!(malformed.id, Some(13));
        assert!(malformed.request.is_err());
        let malformed_op =
            parse(br#"{"version":2,"id":14,"run":"run","command":{"op":["subscribe"],"after":0}}"#);
        assert_eq!(malformed_op.id, Some(14));
        assert!(malformed_op.request.is_err());
        Ok(())
    }
}
