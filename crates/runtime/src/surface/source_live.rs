//! Transient source state, bounded subscription custody and resync.

use crate::journal_reply::CommandReply;
use super::super::schema::PluginData;
use super::super::retained_measurement::now_ms;
use super::standing::{Record, Shown};
use super::{Code, Mode, Registration, check_dialect, get};
use crate::fault::{Refusal, RefusalCode};
use anyhow::{Result, anyhow, ensure};
use engine_core::view_state::SourceId;
use rusqlite::Connection;
use serde::{Deserialize, Serialize};

use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeMap, VecDeque},
    sync::{
        Arc, Mutex, Weak,
        atomic::{AtomicU64, Ordering},
    },
    time::{Duration, Instant},
};
use tokio::sync::broadcast::{self, Receiver, Sender, error::RecvError};

pub(super) const LIVE_SOURCES_MAX: usize = engine_core::limits::LIVE_SOURCES_MAX;
const NOTIFICATION_CAPACITY: usize = 128;
const INITIAL_GENERATION: u64 = 1;
const REPLAY_WINDOW_MAX: usize = 64;
static NEXT_ACTIVITY_SEQ: AtomicU64 = AtomicU64::new(1);

#[derive(Clone, Copy, Debug, Default, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(in crate::surface) enum Health {
    Connected,
    Stale,
    InDoubt,
    #[default]
    Unavailable,
    Error,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct FrameRequest {
    source: SourceId,
    dialect: String,
    dialect_version: u32,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    generation: Option<u64>,
    #[serde(skip)]
    pub(crate) connection_id: Option<u64>,
    stream: String,
    frame: Frame,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(tag = "mode", rename_all = "snake_case", deny_unknown_fields)]
enum Frame {
    LatestValue { revision: u64, payload: PluginData },
    OffsetAppend { offset: u64, payload: String },
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct HealthRequest {
    source: SourceId,
    dialect: String,
    dialect_version: u32,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    generation: Option<u64>,
    #[serde(skip)]
    pub(crate) connection_id: Option<u64>,
    state: Health,
}

/// The publisher a health report says it is. The runtime's own reports name neither.
#[derive(Clone, Copy, Default)]
struct Caller {
    generation: Option<u64>,
    connection: Option<u64>,
}

fn check_publisher(
    run: &str,
    active: u64,
    owner_connection: Option<u64>,
    incoming: Option<u64>,
    incoming_connection: Option<u64>,
) -> Result<u64> {
    if let Some(requested) = incoming {
        ensure!(
            requested == active,
            Code::SourceRevisionStale.limit(Some(run), "source_generation_eq", active, requested)
        );
    } else if let (Some(owner), Some(caller)) = (owner_connection, incoming_connection) {
        ensure!(
            caller == owner,
            Code::SourceRevisionStale.limit(Some(run), "source_generation_eq", active, 0)
        );
    }
    Ok(active)
}

fn payload_digest(payload: &PluginData) -> Result<[u8; 32]> {
    Ok(Sha256::digest(serde_json::to_vec(payload)?).into())
}

fn push_bounded<T>(window: &mut VecDeque<T>, entry: T) {
    if window.len() >= REPLAY_WINDOW_MAX {
        window.pop_front();
    }
    window.push_back(entry);
}

pub(in crate::surface) fn frame(
    db: &Connection,
    run: &str,
    request: FrameRequest,
    feed: &Feed,
) -> Result<CommandReply> {
    ensure!(
        !request.source.as_str().starts_with("native-"),
        Code::InvalidSourcePayload.required(Some(run), "external_source_namespace")
    );
    let registration = get(db, run, &request.source)?;
    check_dialect(
        run,
        &registration,
        &request.dialect,
        request.dialect_version,
    )?;
    feed.recall(db, run, &request.source)?;
    let outcome = accept_frame(run, &registration, &request, feed);
    if let Err(error) = &outcome
        && let Some(refusal) = error.downcast_ref::<Refusal>()
    {
        let record = Record::read(db, run, &request.source)?;
        match (refusal.code, refusal.failed_check) {
            // Stale-generation frames, conflicting duplicate retries, and evicted replay
            // probes must never poison the healthy active publisher's shared health state.
            (
                _,
                "source_generation_eq"
                | "source_frame_digest_matches"
                | "source_replay_window_evicted",
            ) => {}
            // No live slot exists to record ERROR in; panels still hear why.
            (RefusalCode::Domain(Code::SourceLiveLimit), _) => {
                feed.announce_unstored(run, &registration, refusal, &record)?;
            }
            (RefusalCode::Domain(Code::SourceOffsetMismatch), _) => {
                feed.degrade(run, &registration, Health::Stale, refusal, record)?;
            }
            _ => feed.degrade(run, &registration, Health::Error, refusal, record)?,
        }
    }
    Ok(outcome?.into())
}

fn accept_frame(
    run: &str,
    registration: &Registration,
    request: &FrameRequest,
    feed: &Feed,
) -> Result<FrameReceipt> {
    let stream = registration
        .streams
        .get(&request.stream)
        .ok_or_else(|| Code::UnknownSourceStream.required(Some(run), "source_stream_registered"))?;
    let mut state = feed.lock()?;
    let source = source_state(&mut state, run, &registration.source)?;
    let generation = check_publisher(
        run,
        source.generation,
        source.owner_connection,
        request.generation,
        request.connection_id,
    )?;
    let previous = source.streams.get(&request.stream);
    let (next, latest_record, append_record) = match (&request.frame, stream.mode) {
        (Frame::LatestValue { revision, payload }, Mode::LatestValue) => {
            registration.payload(run, &stream.schema, payload)?;
            let digest = payload_digest(payload)?;
            if let Some(window) = source.latest_receipts.get(&request.stream) {
                if let Some(recorded) = window.iter().find(|entry| entry.revision == *revision) {
                    ensure!(
                        recorded.digest == digest,
                        Code::SourceIdentityConflict
                            .required(Some(run), "source_frame_digest_matches")
                    );
                    let receipt_state = recorded.state.clone();
                    source.record_heard(registration, Instant::now());
                    return Ok(FrameReceipt {
                        source: request.source.clone(),
                        generation,
                        stream: request.stream.clone(),
                        state: receipt_state,
                    });
                }
                if window.len() >= REPLAY_WINDOW_MAX
                    && let Some(oldest) = window.front()
                    && *revision < oldest.revision
                {
                    return Err(Code::SourceRevisionStale
                        .limit(
                            Some(run),
                            "source_replay_window_evicted",
                            oldest.revision,
                            *revision,
                        )
                        .into());
                }
            }
            if let Some(StreamState::LatestValue { revision: last, .. }) = previous {
                ensure!(
                    revision > last,
                    Code::SourceRevisionStale.limit(
                        Some(run),
                        "source_revision_gt",
                        *last,
                        *revision
                    )
                );
            }
            let next_state = StreamState::LatestValue {
                revision: *revision,
                payload: payload.clone(),
            };
            let record = LatestReceipt {
                revision: *revision,
                digest,
                state: next_state.clone(),
            };
            (next_state, Some(record), None)
        }
        (Frame::OffsetAppend { offset, payload }, Mode::OffsetAppend) => {
            registration.payload(run, &stream.schema, &PluginData::text(payload.clone()))?;
            ensure!(
                !payload.is_empty(),
                Code::InvalidSourcePayload.required(Some(run), "source_chunk_nonempty")
            );
            let bytes = payload.len() as u64;
            let digest: [u8; 32] = Sha256::digest(payload.as_bytes()).into();
            let (expected, tail) = match previous {
                Some(StreamState::OffsetAppend { next_offset, tail }) => {
                    (*next_offset, tail.as_str())
                }
                None => (0, ""),
                _ => anyhow::bail!("source_live_mode_conflict"),
            };
            if let Some(window) = source.append_receipts.get(&request.stream) {
                if let Some(recorded) = window.iter().find(|entry| entry.offset == *offset) {
                    ensure!(
                        recorded.bytes == bytes && recorded.digest == digest,
                        Code::SourceIdentityConflict
                            .required(Some(run), "source_frame_digest_matches")
                    );
                    let receipt_state = StreamState::OffsetAppend {
                        next_offset: recorded.next_offset,
                        tail: tail.to_owned(),
                    };
                    source.record_heard(registration, Instant::now());
                    return Ok(FrameReceipt {
                        source: request.source.clone(),
                        generation,
                        stream: request.stream.clone(),
                        state: receipt_state,
                    });
                }
                if window.len() >= REPLAY_WINDOW_MAX
                    && let Some(oldest) = window.front()
                    && *offset < oldest.offset
                {
                    return Err(Code::SourceOffsetMismatch
                        .limit(
                            Some(run),
                            "source_replay_window_evicted",
                            oldest.offset,
                            *offset,
                        )
                        .into());
                }
            }
            ensure!(
                *offset == expected,
                Code::SourceOffsetMismatch.limit(Some(run), "source_offset_eq", expected, *offset)
            );
            let next_offset = offset.checked_add(bytes).ok_or_else(|| {
                Code::SourceOffsetExhausted.limit(
                    Some(run),
                    "source_chunk_fits_offset",
                    u64::MAX - offset,
                    bytes,
                )
            })?;
            let mut retained = String::with_capacity(tail.len() + payload.len());
            retained.push_str(tail);
            retained.push_str(payload);
            let limit = registration
                .bounds
                .max_tail_bytes
                .ok_or_else(|| anyhow::anyhow!("missing_source_tail_bound"))?;
            let mut discard = retained.len().saturating_sub(limit as usize);
            while !retained.is_char_boundary(discard) {
                discard += 1;
            }
            retained.drain(..discard);
            let next_state = StreamState::OffsetAppend {
                next_offset,
                tail: retained,
            };
            let record = AppendReceipt {
                offset: *offset,
                bytes,
                digest,
                next_offset,
            };
            (next_state, None, Some(record))
        }
        _ => {
            return Err(Code::SourceModeMismatch
                .required(Some(run), "source_frame_mode_matches_stream")
                .into());
        }
    };
    let before = source.shown(now_ms()?);
    source.streams.insert(request.stream.clone(), next.clone());
    if let Some(record) = latest_record {
        push_bounded(
            source
                .latest_receipts
                .entry(request.stream.clone())
                .or_default(),
            record,
        );
    }
    if let Some(record) = append_record {
        push_bounded(
            source
                .append_receipts
                .entry(request.stream.clone())
                .or_default(),
            record,
        );
    }
    let restored = match source.heard(registration, Instant::now())? {
        None if source.shown(now_ms()?).changed_from(&before) => Some(source.next_health()?),
        restored => restored,
    };
    let notice = Arc::new(PublishedSource::new(
        run,
        registration,
        generation,
        PublishedKind::Frame {
            stream: request.stream.clone(),
            frame: request.frame.clone(),
        },
    ));
    let delivery = match &request.frame {
        Frame::LatestValue { revision, .. } => Notice::Latest {
            generation,
            revision: *revision,
            run: run.into(),
            source: request.source.clone(),
            stream: request.stream.clone(),
            frame: notice,
        },
        Frame::OffsetAppend { .. } => Notice::Source {
            run: run.into(),
            source: request.source.clone(),
            frame: notice,
        },
    };
    feed.send(delivery)?;
    if let Some(restored) = restored {
        feed.send(Notice::Source {
            run: run.into(),
            source: request.source.clone(),
            frame: Arc::new(PublishedSource::new(run, registration, generation, restored)),
        })?;
    }
    Ok(FrameReceipt {
        source: request.source.clone(),
        generation,
        stream: request.stream.clone(),
        state: next,
    })
}

pub(in crate::surface) fn health(
    db: &Connection,
    run: &str,
    request: HealthRequest,
    feed: &Feed,
) -> Result<CommandReply> {
    ensure!(
        !request.source.as_str().starts_with("native-"),
        Code::InvalidSourcePayload.required(Some(run), "external_source_namespace")
    );
    let registration = get(db, run, &request.source)?;
    check_dialect(
        run,
        &registration,
        &request.dialect,
        request.dialect_version,
    )?;
    CommandReply::encoded(
        feed.set_health(
            run,
            &registration,
            Caller { generation: request.generation, connection: request.connection_id },
            request.state,
            None,
            Record::read(db, run, &request.source)?,
        )?
            .as_ref(),
    )
}

type SourceStates = BTreeMap<(String, SourceId), LiveSource>;

type Scope = (String, Option<SourceId>);
type Notifications = BTreeMap<Scope, Weak<Sender<Notice>>>;

#[derive(Clone)]
pub(crate) struct Feed {
    pub(crate) terminals: crate::surface::agent_ui::Terminals,
    live: Arc<Mutex<SourceStates>>,
    notifications: Arc<Mutex<Notifications>>,
}

impl Default for Feed {
    fn default() -> Self {
        let live = Arc::new(Mutex::new(SourceStates::new()));
        let retained = Arc::downgrade(&live);
        let terminals = crate::surface::agent_ui::Terminals::with_source_connection(
            move |run, source| {
                let Some(live) = retained.upgrade() else { return Ok(false); };
                let states = live.lock().map_err(|_| anyhow!("surface_live_state_poisoned"))?;
                Ok(states.get(&(run.to_owned(), source.clone()))
                    .is_some_and(|state| state.health == Health::Connected))
            },
        );
        Self { terminals, live, notifications: Arc::new(Mutex::new(Notifications::new())) }
    }
}

pub(crate) struct SourceReceiver {
    // The route exists only while at least one connected reader retains it.
    _route: Arc<Sender<Notice>>,
    subscription: Receiver<Notice>,
}

impl SourceReceiver {
    pub(crate) async fn receive(&mut self) -> Result<Notice, RecvError> {
        self.subscription.recv().await
    }
}

#[derive(Clone)]
pub(crate) enum Notice {
    ViewChanged {
        run: String,
        revision: i64,
    },
    Latest {
        generation: u64,
        revision: u64,
        run: String,
        source: SourceId,
        stream: String,
        frame: Arc<PublishedSource>,
    },
    Source {
        run: String,
        source: SourceId,
        frame: Arc<PublishedSource>,
    },
}

pub(crate) enum NoticeDelivery {
    ViewChanged(i64),
    Source(Arc<PublishedSource>),
}

#[derive(Serialize)]
pub(crate) struct FrameReceipt {
    source: SourceId,
    generation: u64,
    stream: String,
    state: StreamState,
}

#[derive(Serialize)]
pub(crate) struct PublishedSource {
    run: String,
    source: SourceId,
    plugin: String,
    dialect: String,
    dialect_version: u32,
    generation: u64,
    #[serde(flatten)]
    data: PublishedKind,
}

impl PublishedSource {
    fn new(run: &str, registration: &Registration, generation: u64, data: PublishedKind) -> Self {
        Self {
            run: run.into(),
            source: registration.source.clone(),
            plugin: registration.plugin.clone(),
            dialect: registration.dialect.clone(),
            dialect_version: registration.dialect_version,
            generation,
            data,
        }
    }
}

#[derive(Serialize)]
#[serde(tag = "kind")]
enum PublishedKind {
    #[serde(rename = "source.frame")]
    Frame { stream: String, frame: Frame },
    #[serde(rename = "source.health")]
    Health {
        health_revision: u64,
        state: Health,
        refusal: Option<Refusal>,
        #[serde(flatten)]
        shown: Shown,
    },
}

#[derive(Clone)]
struct LatestReceipt {
    revision: u64,
    digest: [u8; 32],
    state: StreamState,
}

#[derive(Clone)]
struct AppendReceipt {
    offset: u64,
    bytes: u64,
    digest: [u8; 32],
    next_offset: u64,
}

#[derive(Clone, Serialize)]
pub(crate) struct LiveSource {
    generation: u64,
    health_revision: u64,
    health: Health,
    streams: BTreeMap<String, StreamState>,
    refusal: Option<Refusal>,
    /// lane:glyphhealth: when the producer was last heard; `None` until it sends anything.
    #[serde(skip)]
    producer: Option<Producer>,
    #[serde(skip)]
    owner_connection: Option<u64>,
    #[serde(skip)]
    latest_receipts: BTreeMap<String, VecDeque<LatestReceipt>>,
    #[serde(skip)]
    append_receipts: BTreeMap<String, VecDeque<AppendReceipt>>,
    /// The retained measurement's own `valid_until_ms` (09B): a quiet producer does not make
    /// it out of date before then; past it, the silence lapse applies as before.
    #[serde(skip)]
    valid_until_ms: Option<i64>,
    /// The journal's last value, read when this entry was made and at each new fact.
    #[serde(skip)]
    record: Record,
    /// Monotonic update instant and sequence used to evict the oldest inactive entry at capacity.
    #[serde(skip)]
    last_updated: Instant,
    #[serde(skip)]
    activity_seq: u64,
}

impl Default for LiveSource {
    fn default() -> Self {
        Self {
            generation: INITIAL_GENERATION,
            health_revision: 0,
            health: Health::Unavailable,
            streams: BTreeMap::new(),
            refusal: None,
            producer: None,
            owner_connection: None,
            latest_receipts: BTreeMap::new(),
            append_receipts: BTreeMap::new(),
            valid_until_ms: None,
            record: Record::Absent,
            last_updated: Instant::now(),
            activity_seq: NEXT_ACTIVITY_SEQ.fetch_add(1, Ordering::Relaxed),
        }
    }
}

/// The producer behind a live source: who it is (to publish its health without the
/// journal) and when a frame or health report last arrived from it.
#[derive(Clone)]
struct Producer {
    registration: Registration,
    heard: Instant,
    liveness: Liveness,
}

/// Why a source is STALE matters to what restores it: only a lapse the daemon declared
/// (the producer went silent) is undone by the producer's next frame. A producer's own
/// STALE report, or an offset refusal, stays until the producer says otherwise.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
enum Liveness {
    Heard,
    Lapsed,
}

impl LiveSource {
    fn touch(&mut self, now: Instant) {
        self.last_updated = now;
        self.activity_seq = NEXT_ACTIVITY_SEQ.fetch_add(1, Ordering::Relaxed);
    }

    fn is_evictable(&self, now: Instant, silent: Duration) -> bool {
        if matches!(self.health, Health::Stale | Health::Error | Health::InDoubt) {
            return true;
        }
        // An explicit producer report of `unavailable` (health_revision > 0) marks the source
        // inactive, whereas a fresh source that has sent frames before any health report still
        // has `health_revision == 0` and active producer liveness.
        if self.health == Health::Unavailable && self.health_revision > 0 {
            return true;
        }
        match &self.producer {
            None => true,
            Some(producer) => {
                producer.liveness == Liveness::Lapsed
                    || now.saturating_duration_since(producer.heard) >= silent
            }
        }
    }

    fn record_heard(&mut self, registration: &Registration, now: Instant) -> bool {
        let lapsed = self
            .producer
            .as_ref()
            .is_some_and(|producer| producer.liveness == Liveness::Lapsed);
        self.producer = Some(Producer {
            registration: registration.clone(),
            heard: now,
            liveness: Liveness::Heard,
        });
        self.touch(now);
        lapsed
    }

    /// Record producer activity. Returns the CONNECTED health notice to publish when this
    /// activity ends a daemon-declared lapse.
    fn heard(&mut self, registration: &Registration, now: Instant) -> Result<Option<PublishedKind>> {
        let lapsed = self.record_heard(registration, now);
        if !lapsed || self.health != Health::Stale {
            return Ok(None);
        }
        self.health = Health::Connected;
        self.refusal = None;
        self.next_health().map(Some)
    }

    fn shown(&self, now_ms: i64) -> Shown {
        self.record.shown(self.health, !self.streams.is_empty(), now_ms)
    }

    /// The next health notice: this source's health as it is now, and the state readers show.
    fn next_health(&mut self) -> Result<PublishedKind> {
        self.health_revision = self.health_revision.saturating_add(1);
        Ok(PublishedKind::Health {
            health_revision: self.health_revision,
            state: self.health,
            refusal: self.refusal.clone(),
            shown: self.shown(now_ms()?),
        })
    }
}

/// lane:glyphhealth (SYN-6431): mark silent producers stale, once per
/// `SOURCE_LIVENESS_SWEEP_SECONDS`, for as long as the daemon runs.
pub(crate) async fn watch_liveness(feed: Feed) {
    let silent = Duration::from_secs(engine_core::limits::SOURCE_SILENT_SECONDS);
    let mut sweep =
        tokio::time::interval(Duration::from_secs(engine_core::limits::SOURCE_LIVENESS_SWEEP_SECONDS));
    loop {
        sweep.tick().await;
        if let Err(error) = feed.lapse(Instant::now(), silent) {
            eprintln!("source_liveness_sweep_failed: {error:#}");
        }
    }
}

#[derive(Clone, Serialize)]
#[serde(tag = "mode", rename_all = "snake_case")]
enum StreamState {
    LatestValue { revision: u64, payload: PluginData },
    OffsetAppend { next_offset: u64, tail: String },
}

fn silent_window() -> Duration {
    Duration::from_secs(engine_core::limits::SOURCE_SILENT_SECONDS)
}

/// Evict the oldest inactive (stale, errored, in-doubt, explicitly unavailable, never-heard,
/// lapsed, or silent past `silent`) entry when the live table is at capacity so `Feed.live`
/// is never permanently bricked while active sources are preserved.
fn evict_one_inactive(states: &mut SourceStates, now: Instant, silent: Duration) -> bool {
    let victim = states
        .iter()
        .filter(|(_, live)| live.is_evictable(now, silent))
        .min_by_key(|(_, live)| (live.last_updated, live.activity_seq))
        .map(|(key, _)| key.clone());
    if let Some(key) = victim {
        states.remove(&key);
        true
    } else {
        false
    }
}

fn source_state<'a>(
    states: &'a mut SourceStates,
    run: &str,
    source: &SourceId,
) -> Result<&'a mut LiveSource> {
    source_state_at(states, run, source, Instant::now(), silent_window())
}

fn source_state_at<'a>(
    states: &'a mut SourceStates,
    run: &str,
    source: &SourceId,
    now: Instant,
    silent: Duration,
) -> Result<&'a mut LiveSource> {
    let key = (run.to_owned(), source.clone());
    if states.len() >= LIVE_SOURCES_MAX && !states.contains_key(&key) {
        evict_one_inactive(states, now, silent);
    }
    ensure!(
        states.len() < LIVE_SOURCES_MAX || states.contains_key(&key),
        Code::SourceLiveLimit.limit(
            Some(run),
            "source_live_count_lt",
            LIVE_SOURCES_MAX as u64,
            states.len() as u64
        )
    );
    Ok(states.entry(key).or_default())
}

impl Feed {
    fn lock(&self) -> Result<std::sync::MutexGuard<'_, SourceStates>> {
        self.live
            .lock()
            .map_err(|_| anyhow::anyhow!("source_live_state_poisoned"))
    }

    pub(crate) fn subscribe(&self, run: &str, source: Option<&SourceId>) -> Result<SourceReceiver> {
        let mut notifications = self.lock_notifications()?;
        notifications.retain(|_, channel| channel.strong_count() > 0);
        let key = (run.to_owned(), source.cloned());
        let route = notifications
            .get(&key)
            .and_then(Weak::upgrade)
            .unwrap_or_else(|| {
                let (sender, _) = broadcast::channel(NOTIFICATION_CAPACITY);
                let sender = Arc::new(sender);
                notifications.insert(key, Arc::downgrade(&sender));
                sender
            });
        let subscription = route.subscribe();
        Ok(SourceReceiver {
            _route: route,
            subscription,
        })
    }

    pub(crate) fn view_changed(&self, run: &str, revision: i64) -> Result<()> {
        self.send(Notice::ViewChanged {
            run: run.into(),
            revision,
        })
    }

    fn lock_notifications(&self) -> Result<std::sync::MutexGuard<'_, Notifications>> {
        self.notifications
            .lock()
            .map_err(|_| anyhow!("source_live_routes_poisoned"))
    }

    fn send(&self, notice: Notice) -> Result<()> {
        let notifications = self.lock_notifications()?;
        for ((run, selection), route) in notifications.iter() {
            let visible = match &notice {
                Notice::ViewChanged { run: owner, .. } => owner == run,
                Notice::Latest {
                    run: owner, source, ..
                }
                | Notice::Source {
                    run: owner, source, ..
                } => owner == run && selection.as_ref().is_none_or(|selected| selected == source),
            };
            if visible && let Some(route) = route.upgrade() {
                // A disconnect between notification selection and send is normal.
                drop(route.send(notice.clone()));
            }
        }
        Ok(())
    }

    #[cfg(test)]
    pub(crate) fn snapshot(&self, run: &str, source: &SourceId) -> Result<LiveSource> {
        let state = self.lock()?;
        Ok(state
            .get(&(run.into(), source.clone()))
            .cloned()
            .unwrap_or_default())
    }

    /// The live state, and the state readers show for it. `journaled` is the value of a source
    /// that has said nothing since this runtime started.
    pub(super) fn standing(
        &self, run: &str, source: &SourceId, journaled: &Record, now_ms: i64,
    ) -> Result<(LiveSource, Shown)> {
        let state = self.lock()?;
        let live = state.get(&(run.to_owned(), source.clone())).cloned().unwrap_or_else(|| {
            LiveSource { record: journaled.clone(), ..LiveSource::default() }
        });
        let shown = live.shown(now_ms);
        Ok((live, shown))
    }

    /// Read the journal's value for a source this runtime has not heard since it started.
    fn recall(&self, db: &Connection, run: &str, source: &SourceId) -> Result<()> {
        let key = (run.to_owned(), source.clone());
        let mut sources = self.lock()?;
        if !sources.contains_key(&key) {
            if sources.len() >= LIVE_SOURCES_MAX {
                evict_one_inactive(&mut sources, Instant::now(), silent_window());
            }
            if sources.len() < LIVE_SOURCES_MAX {
                let record = Record::read(db, run, source)?;
                sources.insert(key, LiveSource { record, ..LiveSource::default() });
            }
        }
        Ok(())
    }

    /// A new state fact is committed. Readers hear it when it changes what they show.
    pub(super) fn recorded(&self, run: &str, registration: &Registration, record: Record) -> Result<()> {
        let mut sources = self.lock()?;
        let key = (run.to_owned(), registration.source.clone());
        if !sources.contains_key(&key) && sources.len() >= LIVE_SOURCES_MAX {
            evict_one_inactive(&mut sources, Instant::now(), silent_window());
        }
        if sources.len() >= LIVE_SOURCES_MAX && !sources.contains_key(&key) {
            // The fact is committed. Without a live slot, the next snapshot shows it.
            return Ok(());
        }
        let live = sources.entry(key).or_default();
        live.touch(Instant::now());
        let before = live.shown(now_ms()?);
        live.record = record;
        if !live.shown(now_ms()?).changed_from(&before) {
            return Ok(());
        }
        let notice = live.next_health()?;
        self.send(Notice::Source {
            run: run.into(),
            source: registration.source.clone(),
            frame: Arc::new(PublishedSource::new(run, registration, live.generation, notice)),
        })
    }

    pub(crate) fn delivery(&self, notice: Notice) -> Result<Option<NoticeDelivery>> {
        match notice {
            Notice::ViewChanged { revision, .. } => Ok(Some(NoticeDelivery::ViewChanged(revision))),
            Notice::Source { frame, .. } => Ok(Some(NoticeDelivery::Source(frame))),
            Notice::Latest {
                generation,
                revision,
                run,
                source,
                stream,
                frame,
            } => {
                let state = self.lock()?;
                let current = state.get(&(run, source));
                Ok(matches!(
                    current,
                    Some(live)
                        if live.generation == generation
                            && matches!(
                                live.streams.get(&stream),
                                Some(StreamState::LatestValue { revision: actual, .. })
                                    if revision == *actual
                            )
                )
                .then_some(NoticeDelivery::Source(frame)))
            }
        }
    }

    /// Mark every CONNECTED source whose producer has been silent for at least `silent` as
    /// STALE, and tell its panels. ERROR, IN_DOUBT and a producer-reported STALE keep their
    /// own state and refusal. Returns how many sources lapsed.
    pub(crate) fn lapse(&self, now: Instant, silent: Duration) -> Result<usize> {
        let wall_ms = i64::try_from(
            std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_millis(),
        )?;
        let mut sources = self.lock()?;
        let mut lapsed = 0;
        for ((run, source), live) in sources.iter_mut() {
            let Some(producer) = live.producer.as_mut() else { continue };
            if live.health != Health::Connected || now.saturating_duration_since(producer.heard) < silent {
                continue;
            }
            // A measurement still inside its own validity is not out of date for silence alone.
            if live.valid_until_ms.is_some_and(|until| wall_ms < until) {
                continue;
            }
            producer.liveness = Liveness::Lapsed;
            let registration = producer.registration.clone();
            live.health = Health::Stale;
            live.refusal = None;
            let notice = live.next_health()?;
            lapsed += 1;
            self.send(Notice::Source {
                run: run.clone(),
                source: source.clone(),
                frame: Arc::new(PublishedSource::new(
                    run,
                    &registration,
                    live.generation,
                    notice,
                )),
            })?;
        }
        Ok(lapsed)
    }

    /// Record the validity of the measurement a push source just committed (09B).
    pub(super) fn note_valid_until(&self, run: &str, source: &SourceId, valid_until_ms: i64) -> Result<()> {
        if let Some(live) = self.lock()?.get_mut(&(run.to_owned(), source.clone())) {
            live.valid_until_ms = Some(valid_until_ms);
        }
        Ok(())
    }

    pub(super) fn degrade(
        &self,
        run: &str,
        registration: &Registration,
        state: Health,
        refusal: &Refusal,
        record: Record,
    ) -> Result<()> {
        self.set_health(run, registration, Caller::default(), state, Some(refusal.clone()), record)?;
        Ok(())
    }

    /// Preserve active live streams, tail, and health on an identical registration retry,
    /// initializing generation 1 when no entry exists yet (batch item 3.4 hook for `source.rs`).
    #[allow(dead_code)]
    pub(super) fn preserve_or_init(&self, run: &str, registration: &Registration) -> Result<u64> {
        let mut sources = self.lock()?;
        let live = source_state(&mut sources, run, &registration.source)?;
        Ok(live.generation)
    }

    /// Advance the fenced publisher generation, clear the prior epoch's streams and replay
    /// windows, and announce `unavailable` under the new generation.
    #[cfg_attr(not(test), allow(dead_code))]
    pub(super) fn claim_generation(&self, run: &str, registration: &Registration) -> Result<u64> {
        let mut sources = self.lock()?;
        let key = (run.to_owned(), registration.source.clone());
        let record = sources.get(&key).map(|live| live.record.clone()).unwrap_or_default();
        self.claim_generation_locked(&mut sources, run, registration, None, record)
    }

    fn claim_generation_locked(
        &self,
        sources: &mut SourceStates,
        run: &str,
        registration: &Registration,
        connection_id: Option<u64>,
        record: Record,
    ) -> Result<u64> {
        let key = (run.to_owned(), registration.source.clone());
        let generation = match sources.get(&key) {
            Some(existing) => existing.generation.checked_add(1).ok_or_else(|| {
                Code::SourceRevisionStale.limit(
                    Some(run),
                    "source_generation_lt_max",
                    u64::MAX,
                    existing.generation,
                )
            })?,
            None => {
                if sources.len() >= LIVE_SOURCES_MAX {
                    evict_one_inactive(sources, Instant::now(), silent_window());
                }
                ensure!(
                    sources.len() < LIVE_SOURCES_MAX,
                    Code::SourceLiveLimit.limit(
                        Some(run),
                        "source_live_count_lt",
                        LIVE_SOURCES_MAX as u64,
                        sources.len() as u64
                    )
                );
                INITIAL_GENERATION
            }
        };
        let live = sources.entry(key).or_default();
        *live = LiveSource { generation, owner_connection: connection_id, record, ..LiveSource::default() };
        let notice = live.next_health()?;
        self.send(Notice::Source {
            run: run.into(),
            source: registration.source.clone(),
            frame: Arc::new(PublishedSource::new(
                run,
                registration,
                generation,
                notice,
            )),
        })?;
        Ok(generation)
    }

    /// Delegate registration retries (`new_epoch = false`) to `preserve_or_init` and explicit
    /// replacement claims (`new_epoch = true`) to `claim_generation` (batch item 3.4).
    #[cfg_attr(not(test), allow(dead_code))]
    pub(super) fn sync_registration(
        &self,
        run: &str,
        registration: &Registration,
        new_epoch: bool,
    ) -> Result<u64> {
        if new_epoch {
            self.claim_generation(run, registration)
        } else {
            self.preserve_or_init(run, registration)
        }
    }

    /// Atomically preserve live state on an identical same-connection retry (item 3.4), or
    /// advance the fenced publisher generation on explicit `claim_epoch` or takeover by a
    /// distinct IPC connection (item 3.5).
    pub(super) fn sync_registration_for_connection(
        &self,
        run: &str,
        registration: &Registration,
        claim_epoch: bool,
        connection_id: Option<u64>,
        record: Record,
    ) -> Result<u64> {
        let mut sources = self.lock()?;
        let key = (run.to_owned(), registration.source.clone());
        let Some(existing) = sources.get_mut(&key) else {
            return self.claim_generation_locked(&mut sources, run, registration, connection_id, record);
        };
        let owner_changed = matches!(
            (existing.owner_connection, connection_id),
            (Some(owner), Some(caller)) if owner != caller
        );
        if claim_epoch || owner_changed {
            return self.claim_generation_locked(&mut sources, run, registration, connection_id, record);
        }
        if existing.owner_connection.is_none() && connection_id.is_some() {
            existing.owner_connection = connection_id;
        }
        Ok(existing.generation)
    }

    /// Publish an ERROR health notice for a source that holds no live slot
    /// (the live table is full), without storing it.
    fn announce_unstored(
        &self,
        run: &str,
        registration: &Registration,
        refusal: &Refusal,
        record: &Record,
    ) -> Result<()> {
        self.send(Notice::Source {
            run: run.into(),
            source: registration.source.clone(),
            frame: Arc::new(PublishedSource::new(
                run,
                registration,
                INITIAL_GENERATION,
                PublishedKind::Health {
                    health_revision: 0,
                    state: Health::Error,
                    refusal: Some(refusal.clone()),
                    shown: record.shown(Health::Error, false, now_ms()?),
                },
            )),
        })
    }

    fn set_health(
        &self,
        run: &str,
        registration: &Registration,
        caller: Caller,
        state: Health,
        refusal: Option<Refusal>,
        record: Record,
    ) -> Result<Arc<PublishedSource>> {
        let mut sources = self.lock()?;
        let live = match source_state(&mut sources, run, &registration.source) {
            Ok(live) => live,
            Err(error) => {
                if let Some(refusal) = error.downcast_ref::<Refusal>() {
                    self.announce_unstored(run, registration, refusal, &record)?;
                }
                return Err(error);
            }
        };
        let generation = check_publisher(
            run,
            live.generation,
            live.owner_connection,
            caller.generation,
            caller.connection,
        )?;
        // Any report from the active producer is a heartbeat; its own state stands (lane:glyphhealth).
        live.record_heard(registration, Instant::now());
        live.health = state;
        live.refusal = refusal;
        live.record = record;
        let notice = live.next_health()?;
        let frame = Arc::new(PublishedSource::new(
            run,
            registration,
            generation,
            notice,
        ));
        self.send(Notice::Source {
            run: run.into(),
            source: registration.source.clone(),
            frame: Arc::clone(&frame),
        })?;
        Ok(frame)
    }
}

#[cfg(test)]
mod generation_tests {
    use super::*;
    use anyhow::Context;
    use serde_json::json;

    fn fixture_db() -> Result<(Connection, Registration)> {
        let db = Connection::open_in_memory()?;
        db.execute_batch(
            "CREATE TABLE runs(run TEXT PRIMARY KEY);
             CREATE TABLE events(run TEXT,seq INTEGER,kind TEXT,cause INTEGER,payload TEXT,PRIMARY KEY(run,seq));
             CREATE TABLE event_time(run TEXT,seq INTEGER,at TEXT,PRIMARY KEY(run,seq));
             INSERT INTO runs VALUES('run');
             INSERT INTO events VALUES('run',1,'source.registered',0,'{}');",
        )?;
        db.execute_batch(super::super::SCHEMA)?;
        let schema = json!({"type":"object","properties":{"count":{"type":"integer"}}});
        let body = json!({
            "source":"job","plugin":"fixture","dialect":"status","dialect_version":1,
            "schema_ref":"fixture-state","transport":"push",
            "bounds":{"max_payload_bytes":256,"max_tail_bytes":64},
            "facts":{"state":schema},
            "streams":{
                "status":{"mode":"latest_value","schema":schema},
                "logs":{"mode":"offset_append","schema":{"type":"string","maxLength":64}}
            }
        });
        db.execute(
            "INSERT INTO surface_sources VALUES('run','job',?1,1)",
            [body.to_string()],
        )?;
        Ok((db, serde_json::from_value(body)?))
    }

    fn latest_req(generation: Option<u64>, revision: u64, count: i64) -> Result<FrameRequest> {
        let mut req = json!({
            "source":"job","dialect":"status","dialect_version":1,"stream":"status",
            "frame":{"mode":"latest_value","revision":revision,"payload":{"count":count}}
        });
        if let Some(gen_id) = generation {
            req["generation"] = json!(gen_id);
        }
        Ok(serde_json::from_value(req)?)
    }

    fn append_req(generation: Option<u64>, offset: u64, text: &str) -> Result<FrameRequest> {
        let mut req = json!({
            "source":"job","dialect":"status","dialect_version":1,"stream":"logs",
            "frame":{"mode":"offset_append","offset":offset,"payload":text}
        });
        if let Some(gen_id) = generation {
            req["generation"] = json!(gen_id);
        }
        Ok(serde_json::from_value(req)?)
    }

    fn health_req(generation: Option<u64>, state: &str) -> Result<HealthRequest> {
        let mut req = json!({
            "source":"job","dialect":"status","dialect_version":1,"state":state
        });
        if let Some(gen_id) = generation {
            req["generation"] = json!(gen_id);
        }
        Ok(serde_json::from_value(req)?)
    }

    #[test]
    fn preserve_or_init_keeps_live_state_while_claim_generation_advances_epoch() -> Result<()> {
        let (db, reg) = fixture_db()?;
        let feed = Feed::default();
        assert_eq!(feed.sync_registration("run", &reg, false)?, 1);
        frame(&db, "run", latest_req(Some(1), 8, 8)?, &feed)?;
        frame(&db, "run", append_req(Some(1), 0, "rows\n")?, &feed)?;
        health(&db, "run", health_req(Some(1), "connected")?, &feed)?;

        // Identical retry preserves live streams, log tail, generation, and connected health.
        assert_eq!(feed.sync_registration("run", &reg, false)?, 1);
        let preserved = serde_json::to_value(feed.snapshot("run", &reg.source)?)?;
        assert_eq!(preserved["generation"], json!(1));
        assert_eq!(preserved["health_revision"], json!(1));
        assert_eq!(preserved["health"], json!("connected"));
        assert_eq!(preserved["streams"]["status"]["revision"], json!(8));
        assert_eq!(preserved["streams"]["logs"]["tail"], json!("rows\n"));

        // Explicit new publisher claim bumps generation and clears transient epoch state.
        assert_eq!(feed.sync_registration("run", &reg, true)?, 2);
        let claimed = serde_json::to_value(feed.snapshot("run", &reg.source)?)?;
        assert_eq!(claimed["generation"], json!(2));
        assert_eq!(claimed["health_revision"], json!(1));
        assert_eq!(claimed["health"], json!("unavailable"));
        assert_eq!(claimed["streams"], json!({}));
        Ok(())
    }

    #[test]
    fn stale_generation_frames_and_health_are_refused_without_mutating_active_state() -> Result<()> {
        let (db, reg) = fixture_db()?;
        let feed = Feed::default();
        assert_eq!(feed.claim_generation("run", &reg)?, 1);
        frame(&db, "run", latest_req(Some(1), 7, 7)?, &feed)?;
        assert_eq!(feed.claim_generation("run", &reg)?, 2);
        frame(&db, "run", latest_req(Some(2), 1, 8)?, &feed)?;
        frame(&db, "run", append_req(Some(2), 0, "new\n")?, &feed)?;
        health(&db, "run", health_req(Some(2), "connected")?, &feed)?;

        let late_frame = frame(&db, "run", latest_req(Some(1), 8, 7)?, &feed)
            .err()
            .context("stale frame must be refused")?;
        assert_eq!(
            late_frame.downcast_ref::<Refusal>().map(|r| r.failed_check),
            Some("source_generation_eq")
        );
        let late_health = health(&db, "run", health_req(Some(1), "error")?, &feed)
            .err()
            .context("stale health must be refused")?;
        assert_eq!(
            late_health.downcast_ref::<Refusal>().map(|r| r.failed_check),
            Some("source_generation_eq")
        );
        let snap = serde_json::to_value(feed.snapshot("run", &reg.source)?)?;
        assert_eq!(snap["generation"], json!(2));
        assert_eq!(snap["health"], json!("connected"));
        assert_eq!(snap["streams"]["status"]["revision"], json!(1));
        assert_eq!(snap["streams"]["status"]["payload"]["count"], json!(8));
        assert_eq!(snap["streams"]["logs"]["tail"], json!("new\n"));

        frame(&db, "run", latest_req(Some(2), 2, 9)?, &feed)?;
        let after = serde_json::to_value(feed.snapshot("run", &reg.source)?)?;
        assert_eq!(after["streams"]["status"]["revision"], json!(2));
        assert_eq!(after["streams"]["status"]["payload"]["count"], json!(9));
        Ok(())
    }

    #[test]
    fn identical_retries_are_idempotent_and_conflicting_duplicates_keep_health_intact() -> Result<()> {
        let (db, reg) = fixture_db()?;
        let feed = Feed::default();
        health(&db, "run", health_req(Some(1), "connected")?, &feed)?;
        let first = frame(&db, "run", latest_req(Some(1), 4, 4)?, &feed)?.into_wire()?;
        let retry = frame(&db, "run", latest_req(Some(1), 4, 4)?, &feed)?.into_wire()?;
        assert_eq!(first, retry);

        let conflict = frame(&db, "run", latest_req(Some(1), 4, 99)?, &feed)
            .err()
            .context("conflicting duplicate latest_value must be refused")?;
        let refusal = conflict.downcast_ref::<Refusal>().context("typed refusal")?;
        assert_eq!(refusal.code, RefusalCode::Domain(Code::SourceIdentityConflict));
        assert_eq!(refusal.failed_check, "source_frame_digest_matches");
        assert_eq!(
            serde_json::to_value(feed.snapshot("run", &reg.source)?)?["health"],
            json!("connected")
        );

        let append_first = frame(&db, "run", append_req(Some(1), 0, "abc")?, &feed)?.into_wire()?;
        let append_retry = frame(&db, "run", append_req(Some(1), 0, "abc")?, &feed)?.into_wire()?;
        assert_eq!(append_first, append_retry);

        let append_conflict = frame(&db, "run", append_req(Some(1), 0, "xyz")?, &feed)
            .err()
            .context("conflicting duplicate offset_append must be refused")?;
        assert_eq!(
            append_conflict.downcast_ref::<Refusal>().map(|r| r.failed_check),
            Some("source_frame_digest_matches")
        );
        let snap = serde_json::to_value(feed.snapshot("run", &reg.source)?)?;
        assert_eq!(snap["health"], json!("connected"));
        assert_eq!(snap["streams"]["logs"]["tail"], json!("abc"));
        assert_eq!(snap["streams"]["logs"]["next_offset"], json!(3));

        // Evicted latest_value retry reports replay window eviction without degrading health.
        for rev in 5..=(5 + REPLAY_WINDOW_MAX as u64) {
            frame(&db, "run", latest_req(Some(1), rev, rev as i64)?, &feed)?;
        }
        let evicted = frame(&db, "run", latest_req(Some(1), 4, 4)?, &feed)
            .err()
            .context("evicted revision must request resync")?;
        assert_eq!(
            evicted.downcast_ref::<Refusal>().map(|r| r.failed_check),
            Some("source_replay_window_evicted")
        );
        assert_eq!(
            serde_json::to_value(feed.snapshot("run", &reg.source)?)?["health"],
            json!("connected")
        );
        Ok(())
    }

    #[test]
    fn full_live_table_evicts_oldest_inactive_entry_and_preserves_active_sources() -> Result<()> {
        let (db, reg) = fixture_db()?;
        let mut states = SourceStates::new();
        let base = Instant::now();
        let silent = Duration::from_secs(200);

        for i in 0..LIVE_SOURCES_MAX {
            let sid = SourceId::try_from(format!("s{i}"))
                .map_err(|_| anyhow!("valid source id"))?;
            let mut live = LiveSource::default();
            live.record_heard(&reg, base + Duration::from_secs(i as u64));
            live.health = Health::Connected;
            live.health_revision = 1;
            states.insert(("run".to_owned(), sid), live);
        }

        // All 128 are active (age <= 130s < 200s) -> new source is refused.
        let overflow = SourceId::try_from("s_new".to_owned())
            .map_err(|_| anyhow!("valid source id"))?;
        assert!(source_state_at(&mut states, "run", &overflow, base + Duration::from_secs(130), silent).is_err());

        // Mark s5 and s2 stale; s2 has an older `last_updated`, so s2 must be evicted first.
        let s2 = SourceId::try_from("s2".to_owned()).map_err(|_| anyhow!("sid"))?;
        let s5 = SourceId::try_from("s5".to_owned()).map_err(|_| anyhow!("sid"))?;
        states.get_mut(&("run".to_owned(), s2.clone())).context("s2")?.health = Health::Stale;
        states.get_mut(&("run".to_owned(), s5.clone())).context("s5")?.health = Health::Stale;

        let admitted = source_state_at(&mut states, "run", &overflow, base + Duration::from_secs(130), silent)?;
        assert_eq!(admitted.generation, INITIAL_GENERATION);
        assert_eq!(states.len(), LIVE_SOURCES_MAX);
        assert!(!states.contains_key(&("run".to_owned(), s2)));
        assert!(states.contains_key(&("run".to_owned(), s5)));
        assert!(states.contains_key(&("run".to_owned(), overflow)));

        // Advance time past `silent` (t=205s >= 200s for s0..s5); oldest silent entry (s0) is evicted next.
        let overflow2 = SourceId::try_from("s_new2".to_owned())
            .map_err(|_| anyhow!("valid source id"))?;
        let s0 = SourceId::try_from("s0".to_owned()).map_err(|_| anyhow!("sid"))?;
        // Make `s_new` active so it isn't picked as never-heard before `s0`.
        states
            .get_mut(&("run".to_owned(), SourceId::try_from("s_new".to_owned()).map_err(|_| anyhow!("sid"))?))
            .context("s_new")?
            .record_heard(&reg, base + Duration::from_secs(130));
        // Also restore s5 to connected at t=130 so s0 is the oldest silent entry.
        {
            let entry = states
                .get_mut(&("run".to_owned(), SourceId::try_from("s5".to_owned()).map_err(|_| anyhow!("sid"))?))
                .context("s5")?;
            entry.health = Health::Connected;
            entry.record_heard(&reg, base + Duration::from_secs(130));
        }
        source_state_at(&mut states, "run", &overflow2, base + Duration::from_secs(205), silent)?;
        assert!(!states.contains_key(&("run".to_owned(), s0)));
        assert!(states.contains_key(&("run".to_owned(), overflow2)));
        assert_eq!(states.len(), LIVE_SOURCES_MAX);
        drop(db);
        Ok(())
    }
}
