//! Byte-bounded, process-local turn output and offset-aware resynchronization.
use anyhow::{Context, Result, anyhow, ensure};
use serde_json::json;
use std::{
    collections::{BTreeMap, VecDeque},
    sync::{Arc, Mutex, MutexGuard, Weak},
    time::{Duration, Instant},
};
use tokio::sync::broadcast;

use crate::{
    adapter_frames::{RetryProgress, RetryState},
    budgets::LIMITS,
    fault::{FaultIds, Refusal, RefusalCode, Stage},
};

/// Latest observed retry or admission-backoff status for an active turn.
#[derive(Clone, Debug, serde::Serialize)]
pub(crate) struct LiveRetryStatus {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) state: Option<RetryState>,
    pub(crate) cause: String,
    pub(crate) code: crate::fault::FaultCode,
    pub(crate) stage: crate::fault::Stage,
    pub(crate) status: Option<u16>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) attempt: Option<u32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) limit: Option<u32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) retry_after_seconds: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) retry_at: Option<String>,
}

impl LiveRetryStatus {
    fn from_update(fault: &crate::fault::EngineFault, progress: &RetryProgress) -> Self {
        Self {
            state: progress.state,
            cause: fault.detail.cause.clone(),
            code: fault.detail.code,
            stage: fault.detail.stage,
            status: fault.detail.upstream_status,
            attempt: progress.attempt.map(std::num::NonZeroU32::get),
            limit: progress.limit.map(std::num::NonZeroU32::get),
            retry_after_seconds: progress.retry_after_seconds,
            retry_at: progress.retry_at.clone(),
        }
    }
}

/// Retained turn output plus one broadcast route per run, so a fast run can
/// only lag its own subscribers (SYN-6446).
#[derive(Clone, Default)]
pub struct LiveRetries {
    feed: Arc<Mutex<Feed>>,
}

/// A run's live route; the route exists while at least one receiver holds it.
pub struct LiveReceiver {
    _route: Arc<broadcast::Sender<LiveFrame>>,
    receiver: broadcast::Receiver<LiveFrame>,
}

impl LiveReceiver {
    pub async fn recv(&mut self) -> Result<LiveFrame, broadcast::error::RecvError> {
        self.receiver.recv().await
    }

    pub fn try_recv(&mut self) -> Result<LiveFrame, broadcast::error::TryRecvError> {
        self.receiver.try_recv()
    }
}

#[derive(Clone)]
pub struct LiveFrame {
    pub after: u64,
    pub sequence: u64,
    #[expect(
        clippy::disallowed_types,
        reason = "the gateway shares the already projected NDJSON body"
    )]
    pub body: Arc<serde_json::Value>,
    run: String,
    turn: String,
}

impl LiveFrame {
    pub(crate) fn run(&self) -> &str {
        &self.run
    }

    pub(crate) fn turn(&self) -> &str {
        &self.turn
    }
}

#[derive(Default)]
struct Feed {
    frames: VecDeque<(LiveFrame, usize)>,
    bytes: usize,
    head: u64,
    active: BTreeMap<(String, String), Active>,
    routes: BTreeMap<String, Weak<broadcast::Sender<LiveFrame>>>,
}

struct Active {
    after: u64,
    streams: BTreeMap<StreamKey, Prefix>,
    retrying: Option<LiveRetryStatus>,
    /// When the turn last produced output, or when it began.
    heard: Instant,
    output: bool,
}

/// How long an active turn has produced no output. A retry notice is not output.
pub(crate) struct Quiet {
    pub(crate) run: String,
    pub(crate) turn: String,
    pub(crate) silent: Duration,
    /// Whether it produced any output since it began.
    pub(crate) output: bool,
    /// The retry it reported after its last output.
    pub(crate) retry: Option<LiveRetryStatus>,
}

struct Prefix {
    first_sequence: u64,
    stream: Stream,
    text: String,
}

#[derive(Clone, Copy, Eq, Ord, PartialEq, PartialOrd)]
enum StreamKind {
    Message,
    Reasoning,
    Tool,
}

#[derive(Eq, Ord, PartialEq, PartialOrd)]
pub(crate) struct StreamKey {
    kind: StreamKind,
    id: String,
}

#[derive(Clone)]
pub(crate) enum Stream {
    Message {
        id: String,
        phase: crate::adapter_frames::MessagePhase,
    },
    Reasoning {
        id: String,
    },
    Tool {
        id: String,
    },
}

impl Stream {
    pub(crate) fn id(&self) -> &str {
        match self {
            Self::Message { id, .. } | Self::Reasoning { id } | Self::Tool { id } => id,
        }
    }

    pub(crate) fn key(&self) -> StreamKey {
        let kind = match self {
            Self::Message { .. } => StreamKind::Message,
            Self::Reasoning { .. } => StreamKind::Reasoning,
            Self::Tool { .. } => StreamKind::Tool,
        };
        StreamKey {
            kind,
            id: self.id().to_owned(),
        }
    }
}

pub(crate) enum Update<'a> {
    Chunk {
        stream: &'a Stream,
        offset: usize,
        text: &'a str,
    },
    Progress {
        label: &'a str,
    },
    Retrying {
        fault: &'a crate::fault::EngineFault,
        progress: RetryProgress,
    },
}

impl Update<'_> {
    #[expect(
        clippy::disallowed_types,
        reason = "project typed transient turn updates into the existing NDJSON vocabulary"
    )]
    fn wire(&self) -> serde_json::Value {
        match self {
            Self::Chunk {
                stream,
                offset,
                text,
            } => match stream {
                Stream::Message { id, phase } => json!({"kind":"message.delta","message_id":id,
                    "phase":phase,"offset":offset,"text":text}),
                Stream::Reasoning { id } => json!({"kind":"reasoning.delta","item":id,
                    "offset":offset,"text":text}),
                Stream::Tool { id } => json!({"kind":"tool.output","tool_id":id,
                    "offset":offset,"chunk":text}),
            },
            Self::Progress { label } => json!({"kind":"turn.progress","label":label}),
            Self::Retrying { fault, progress } => {
                let mut body = json!({
                    "kind":"turn.retrying","fault":fault,
                    "attempt":progress.attempt,"limit":progress.limit
                });
                if let Some(state) = progress.state {
                    body["state"] = json!(state);
                }
                if let Some(retry_after_seconds) = progress.retry_after_seconds {
                    body["retry_after_seconds"] = json!(retry_after_seconds);
                }
                if let Some(retry_at) = &progress.retry_at {
                    body["retry_at"] = json!(retry_at);
                }
                body
            }
        }
    }
}

impl LiveRetries {
    fn lock(&self) -> Result<MutexGuard<'_, Feed>> {
        self.feed.lock().map_err(|_| anyhow!("live_feed_poisoned"))
    }

    /// Subscribe to one run's frames. Call before `snapshot`: both take the
    /// feed lock, so no frame falls between the snapshot and the route.
    pub fn subscribe(&self, run: &str) -> Result<LiveReceiver> {
        let mut feed = self.lock()?;
        feed.routes.retain(|_, route| route.strong_count() > 0);
        let route = match feed.routes.get(run).and_then(Weak::upgrade) {
            Some(route) => route,
            None => {
                let (sender, _) = broadcast::channel(LIMITS.live_frames);
                let route = Arc::new(sender);
                feed.routes.insert(run.to_owned(), Arc::downgrade(&route));
                route
            }
        };
        let receiver = route.subscribe();
        Ok(LiveReceiver {
            _route: route,
            receiver,
        })
    }

    pub fn begin(&self, run: &str, turn: &str, after: u64) -> Result<()> {
        let mut feed = self.lock()?;
        let key = (run.to_owned(), turn.to_owned());
        ensure!(
            !feed.active.contains_key(&key),
            "duplicate_active_live_turn"
        );
        feed.active.insert(
            key,
            Active {
                after,
                streams: BTreeMap::new(),
                retrying: None,
                heard: Instant::now(),
                output: false,
            },
        );
        Ok(())
    }

    pub fn end(&self, run: &str, turn: &str) -> Result<()> {
        self.lock()?
            .active
            .remove(&(run.to_owned(), turn.to_owned()));
        Ok(())
    }

    pub(crate) fn quiet(&self) -> Result<Vec<Quiet>> {
        let now = Instant::now();
        Ok(self
            .lock()?
            .active
            .iter()
            .map(|((run, turn), active)| Quiet {
                run: run.clone(),
                turn: turn.clone(),
                silent: now.saturating_duration_since(active.heard),
                output: active.output,
                retry: active.retrying.clone(),
            })
            .collect())
    }

    pub(crate) fn retry_status(&self, run: &str, turn: &str) -> Result<Option<LiveRetryStatus>> {
        let feed = self.lock()?;
        Ok(feed
            .active
            .get(&(run.to_owned(), turn.to_owned()))
            .and_then(|active| active.retrying.clone()))
    }

    pub(crate) fn publish(
        &self,
        run: &str,
        turn: &str,
        after: u64,
        update: Update<'_>,
    ) -> Result<()> {
        let mut feed = self.lock()?;
        let sequence = feed
            .head
            .checked_add(1)
            .context("live_sequence_exhausted")?;
        let active = feed
            .active
            .get_mut(&(run.to_owned(), turn.to_owned()))
            .context("missing_active_live_turn")?;
        active.after = active.after.max(after);
        if !matches!(update, Update::Retrying { .. }) {
            (active.heard, active.output) = (Instant::now(), true);
        }
        active.retain_prefix(sequence, &update)?;
        feed.head = sequence;
        let mut body = update.wire();
        body["run"] = json!(run);
        body["turn"] = json!(turn);
        body["sequence"] = json!(sequence);
        let bytes = serde_json::to_vec(&body)?.len();
        ensure!(bytes <= LIMITS.live_retained_bytes, "oversized_live_frame");
        while feed.frames.len() >= LIMITS.live_frames
            || feed.bytes + bytes > LIMITS.live_retained_bytes
        {
            let (_, evicted) = feed
                .frames
                .pop_front()
                .context("live_retention_inconsistent")?;
            feed.bytes -= evicted;
        }
        let frame = LiveFrame {
            after,
            sequence,
            body: Arc::new(body),
            run: run.to_owned(),
            turn: turn.to_owned(),
        };
        feed.frames.push_back((frame.clone(), bytes));
        feed.bytes += bytes;
        // The retained window remains readable with zero subscribers.
        if let Some(route) = feed.routes.get(run).and_then(Weak::upgrade) {
            drop(route.send(frame));
        }
        Ok(())
    }

    pub fn snapshot(&self, run: &str) -> Result<(u64, Vec<LiveFrame>)> {
        let feed = self.lock()?;
        let mut frames = Vec::new();
        for ((active_run, turn), active) in &feed.active {
            if active_run != run {
                continue;
            }
            frames.extend(active.snapshot(run, turn, feed.head)?);
        }
        Ok((feed.head, frames))
    }

    #[expect(
        clippy::disallowed_types,
        reason = "emit the retained live cursor page in its NDJSON response shape"
    )]
    pub fn page(&self, run: &str, turn: &str, after: u64) -> Result<serde_json::Value> {
        let feed = self.lock()?;
        if after > feed.head {
            return Err(Refusal::limit(
                RefusalCode::InvalidRequest,
                Stage::Request,
                "live_cursor_lte",
                feed.head,
                after,
                FaultIds::turn(run, turn),
            )
            .into());
        }
        let oldest = feed
            .frames
            .front()
            .map_or(feed.head, |(frame, _)| frame.sequence);
        let lagged = after.saturating_add(1) < oldest;
        let active = feed.active.get(&(run.to_owned(), turn.to_owned()));
        let snapshot = if lagged || after == 0 {
            active
                .map(|active| active.snapshot(run, turn, feed.head))
                .transpose()?
        } else {
            None
        };
        let mut frames = Vec::new();
        let mut cursor = feed.head;
        let mut bytes = 0;
        if !lagged {
            for (frame, size) in &feed.frames {
                if frame.sequence <= after || frame.run != run || frame.turn != turn {
                    continue;
                }
                if bytes + size > LIMITS.live_retained_bytes / 2 && !frames.is_empty() {
                    cursor = frame.sequence - 1;
                    break;
                }
                bytes += size;
                frames.push(frame.body.as_ref());
            }
        }
        Ok(json!({
            "cursor": cursor,
            "lagged": lagged,
            "terminal": active.is_none(),
            "snapshot": snapshot.as_ref().and_then(|parts| parts.first()).map(|frame| frame.body.as_ref()),
            "resubscribe": snapshot.as_ref().is_some_and(|parts| parts.len() > 1),
            "frames": frames,
        }))
    }
}

impl Active {
    fn retain_prefix(&mut self, sequence: u64, update: &Update<'_>) -> Result<()> {
        let Update::Chunk {
            stream,
            offset,
            text,
        } = update
        else {
            self.retrying = match update {
                Update::Retrying { fault, progress } => {
                    Some(LiveRetryStatus::from_update(fault, progress))
                }
                Update::Progress { .. } | Update::Chunk { .. } => None,
            };
            return Ok(());
        };
        self.retrying = None;
        let prefix = self.streams.entry(stream.key()).or_insert_with(|| Prefix {
            first_sequence: sequence,
            stream: (*stream).clone(),
            text: String::new(),
        });
        ensure!(*offset == prefix.text.len(), "live_snapshot_offset");
        prefix.text.push_str(text);
        Ok(())
    }

    fn snapshot(&self, run: &str, turn: &str, sequence: u64) -> Result<Vec<LiveFrame>> {
        let mut groups = vec![Vec::new()];
        let mut bytes = 0;
        let mut ordered: Vec<_> = self.streams.values().collect();
        ordered.sort_unstable_by_key(|stream| stream.first_sequence);
        for stream in ordered {
            let mut offset = 0;
            while offset < stream.text.len() {
                let mut end = (offset + LIMITS.live_delta_bytes).min(stream.text.len());
                while !stream.text.is_char_boundary(end) {
                    end -= 1;
                }
                let chunk = Update::Chunk {
                    stream: &stream.stream,
                    offset,
                    text: &stream.text[offset..end],
                }
                .wire();
                let size = serde_json::to_vec(&chunk)?.len() + 1;
                if bytes > 0 && bytes + size > LIMITS.inline_text_bytes {
                    groups.push(Vec::new());
                    bytes = 0;
                }
                groups
                    .last_mut()
                    .context("live_snapshot_group")?
                    .push(chunk);
                bytes += size;
                offset = end;
            }
        }
        let count = groups.len();
        Ok(groups
            .into_iter()
            .enumerate()
            .map(|(part, streams)| {
                let mut body = json!({
                    "kind": "turn.live_snapshot", "run": run, "turn": turn,
                    "sequence": sequence, "terminal": false,
                    "part": part, "final": part + 1 == count, "streams": streams,
                });
                if part == 0
                    && let Some(retrying) = &self.retrying
                {
                    body["retrying"] = json!(retrying);
                }
                LiveFrame {
                    after: self.after,
                    sequence,
                    body: Arc::new(body),
                    run: run.to_owned(),
                    turn: turn.to_owned(),
                }
            })
            .collect())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn live_retry_exposes_known_counters_and_keeps_missing_counters_unknown() -> Result<()> {
        use crate::{adapter_frames::AdapterFrame, fault::EngineFault};

        let live = LiveRetries::default();
        let mut receiver = live.subscribe("run")?;
        live.begin("run", "turn", 0)?;
        for (fields, attempt, limit) in [("", None, None), (",\"attempt\":2,\"limit\":4", Some(2), Some(4))] {
            let wire = format!(
                r#"{{"version":2,"kind":"retrying","fault":{{"code":"provider_disconnected","stage":"provider","retryable":true,"upstream_status":null,"cause":"stream interrupted"}}{fields}}}"#
            );
            let AdapterFrame::Retrying { fault, progress } = AdapterFrame::decode(wire.as_bytes())? else {
                anyhow::bail!("expected retry frame");
            };
            progress.validate()?;
            let fault = EngineFault::from_provider("fixture", fault, FaultIds::turn("run", "turn"));
            live.publish("run", "turn", 0, Update::Retrying { fault: &fault, progress })?;
            let frame = receiver.try_recv()?;
            assert_eq!(frame.body["attempt"].as_u64(), attempt);
            assert_eq!(frame.body["limit"].as_u64(), limit);
        }
        let invalid = RetryProgress {
            attempt: std::num::NonZeroU32::new(4),
            limit: std::num::NonZeroU32::new(2),
            ..Default::default()
        };
        assert!(invalid.validate().is_err());
        Ok(())
    }

    #[test]
    fn admission_backoff_projects_to_live_frame_snapshot_and_retry_status() -> Result<()> {
        use crate::{adapter_frames::AdapterFrame, fault::EngineFault};

        let live = LiveRetries::default();
        let mut receiver = live.subscribe("run")?;
        live.begin("run", "turn", 0)?;
        let wire = r#"{"version":2,"kind":"retrying","attempt":2,"state":"admission_backoff","retry_after_seconds":24.0,"retry_at":"2026-12-09T21:56:15.000Z","fault":{"code":"rate_limit_exceeded","stage":"admission","retryable":true,"upstream_status":429,"cause":"account_rate_limited"}}"#;
        let AdapterFrame::Retrying { fault, progress } = AdapterFrame::decode(wire.as_bytes())? else {
            anyhow::bail!("expected retry frame");
        };
        progress.validate()?;
        let fault = EngineFault::from_provider("inkling-2-mini", fault, FaultIds::turn("run", "turn"));
        live.publish("run", "turn", 0, Update::Retrying { fault: &fault, progress })?;

        let frame = receiver.try_recv()?;
        assert_eq!(frame.body["state"].as_str(), Some("admission_backoff"));
        assert_eq!(frame.body["retry_after_seconds"].as_f64(), Some(24.0));
        assert_eq!(frame.body["retry_at"].as_str(), Some("2026-12-09T21:56:15.000Z"));
        assert_eq!(frame.body["fault"]["cause"].as_str(), Some("account_rate_limited"));
        assert_eq!(frame.body["fault"]["upstream_status"].as_u64(), Some(429));

        let status = live.retry_status("run", "turn")?.context("missing retry status")?;
        assert_eq!(status.state, Some(RetryState::AdmissionBackoff));
        assert_eq!(status.cause, "account_rate_limited");
        assert_eq!(status.status, Some(429));
        assert_eq!(status.attempt, Some(2));
        assert_eq!(status.retry_after_seconds, Some(24.0));
        assert_eq!(status.retry_at.as_deref(), Some("2026-12-09T21:56:15.000Z"));

        let (_, snapshot) = live.snapshot("run")?;
        assert_eq!(snapshot[0].body["retrying"]["state"].as_str(), Some("admission_backoff"));
        assert_eq!(snapshot[0].body["retrying"]["cause"].as_str(), Some("account_rate_limited"));
        assert_eq!(
            snapshot[0].body["retrying"]["retry_at"].as_str(),
            Some("2026-12-09T21:56:15.000Z")
        );

        let stream = Stream::Message {
            id: "m1".to_owned(),
            phase: crate::adapter_frames::MessagePhase::Final,
        };
        live.publish("run", "turn", 0, Update::Chunk { stream: &stream, offset: 0, text: "hi" })?;
        assert!(live.retry_status("run", "turn")?.is_none());
        let (_, cleared) = live.snapshot("run")?;
        assert!(cleared[0].body.get("retrying").is_none());
        Ok(())
    }

    /// A run that floods past the channel capacity lags only its own
    /// subscribers; a subscriber on another run still receives its frame.
    #[test]
    fn fast_run_does_not_lag_another_runs_subscriber() -> Result<()> {
        let live = LiveRetries::default();
        let mut slow = live.subscribe("slow")?;
        let mut fast = live.subscribe("fast")?;
        live.begin("fast", "turn", 0)?;
        live.begin("slow", "turn", 0)?;
        // tokio rounds capacity up to a power of two; overflow it twice.
        for _ in 0..=2 * LIMITS.live_frames {
            live.publish("fast", "turn", 0, Update::Progress { label: "flood" })?;
        }
        live.publish("slow", "turn", 0, Update::Progress { label: "mine" })?;
        assert!(matches!(
            fast.try_recv(),
            Err(broadcast::error::TryRecvError::Lagged(_))
        ));
        let frame = slow
            .try_recv()
            .map_err(|error| anyhow!("slow run subscriber: {error}"))?;
        assert_eq!(frame.run(), "slow");
        assert_eq!(frame.body["label"], "mine");
        Ok(())
    }

    #[test]
    fn live_snapshot_reassembles_utf8_after_retention_eviction() -> Result<()> {
        let live = LiveRetries::default();
        live.begin("run", "turn", 1)?;
        let chunk = "café🧪".repeat(750);
        let count = LIMITS.live_retained_bytes / chunk.len() + 10;
        let stream = Stream::Message {
            id: "message".into(),
            phase: crate::adapter_frames::MessagePhase::Final,
        };
        for index in 0..count {
            live.publish(
                "run",
                "turn",
                5,
                Update::Chunk {
                    stream: &stream,
                    offset: index * chunk.len(),
                    text: &chunk,
                },
            )?;
        }
        assert_eq!(live.page("run", "turn", 0)?["lagged"], true);
        let (sequence, frames) = live.snapshot("run")?;
        assert_eq!(sequence as usize, count);
        assert!(frames.len() > 1);
        let mut content = String::new();
        for (part, frame) in frames.iter().enumerate() {
            assert_eq!(frame.after, 5);
            assert_eq!(frame.sequence, sequence);
            assert_eq!(frame.body["part"], part);
            assert_eq!(frame.body["final"], part + 1 == frames.len());
            assert!(
                serde_json::to_vec(frame.body.as_ref())?.len() <= LIMITS.inline_text_bytes + 256
            );
            for stream in frame.body["streams"].as_array().context("streams")? {
                assert_eq!(stream["offset"], content.len());
                content.push_str(stream["text"].as_str().context("text")?);
            }
        }
        assert_eq!(content, chunk.repeat(count));
        live.end("run", "turn")?;
        assert!(live.snapshot("run")?.1.is_empty());
        Ok(())
    }
}
