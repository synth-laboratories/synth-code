//! Transient source state, bounded subscription custody and resync.

use crate::journal_reply::CommandReply;
use super::super::schema::PluginData;
use super::{Code, Mode, Registration, check_dialect, get};
use crate::fault::{Refusal, RefusalCode};
use anyhow::{Result, anyhow, ensure};
use engine_core::view_state::SourceId;
use rusqlite::Connection;
use serde::{Deserialize, Serialize};

use std::{
    collections::BTreeMap,
    sync::{Arc, Mutex, Weak},
    time::{Duration, Instant},
};
use tokio::sync::broadcast::{self, Receiver, Sender, error::RecvError};

pub(super) const LIVE_SOURCES_MAX: usize = engine_core::limits::LIVE_SOURCES_MAX;
const NOTIFICATION_CAPACITY: usize = 128;

#[derive(Clone, Copy, Debug, Default, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum Health {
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
    state: Health,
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
    let outcome = accept_frame(run, &registration, &request, feed);
    if let Err(error) = &outcome
        && let Some(refusal) = error.downcast_ref::<Refusal>()
    {
        match refusal.code {
            // No live slot exists to record ERROR in; panels still hear why.
            RefusalCode::Domain(Code::SourceLiveLimit) => {
                feed.announce_unstored(run, &registration, refusal)?;
            }
            RefusalCode::Domain(Code::SourceOffsetMismatch) => {
                feed.degrade(run, &registration, Health::Stale, refusal)?;
            }
            _ => feed.degrade(run, &registration, Health::Error, refusal)?,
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
    let previous = source.streams.get(&request.stream);
    let next = match (&request.frame, stream.mode) {
        (Frame::LatestValue { revision, payload }, Mode::LatestValue) => {
            registration.payload(run, &stream.schema, payload)?;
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
            StreamState::LatestValue {
                revision: *revision,
                payload: payload.clone(),
            }
        }
        (Frame::OffsetAppend { offset, payload }, Mode::OffsetAppend) => {
            registration.payload(run, &stream.schema, &PluginData::text(payload.clone()))?;
            ensure!(
                !payload.is_empty(),
                Code::InvalidSourcePayload.required(Some(run), "source_chunk_nonempty")
            );
            let (expected, tail) = match previous {
                Some(StreamState::OffsetAppend { next_offset, tail }) => {
                    (*next_offset, tail.as_str())
                }
                None => (0, ""),
                _ => anyhow::bail!("source_live_mode_conflict"),
            };
            ensure!(
                *offset == expected,
                Code::SourceOffsetMismatch.limit(Some(run), "source_offset_eq", expected, *offset)
            );
            let bytes = payload.len() as u64;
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
            StreamState::OffsetAppend {
                next_offset,
                tail: retained,
            }
        }
        _ => {
            return Err(Code::SourceModeMismatch
                .required(Some(run), "source_frame_mode_matches_stream")
                .into());
        }
    };
    source.streams.insert(request.stream.clone(), next.clone());
    let restored = source.heard(registration, Instant::now());
    let notice = Arc::new(PublishedSource::new(
        run,
        registration,
        PublishedKind::Frame {
            stream: request.stream.clone(),
            frame: request.frame.clone(),
        },
    ));
    let delivery = match &request.frame {
        Frame::LatestValue { revision, .. } => Notice::Latest {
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
            frame: Arc::new(PublishedSource::new(run, registration, restored)),
        })?;
    }
    Ok(FrameReceipt {
        source: request.source.clone(),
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
        feed.set_health(run, &registration, request.state, None)?
            .as_ref(),
    )
}

type SourceStates = BTreeMap<(String, SourceId), LiveSource>;

type Scope = (String, Option<SourceId>);
type Notifications = BTreeMap<Scope, Weak<Sender<Notice>>>;

#[derive(Clone, Default)]
pub(crate) struct Feed {
    pub(crate) terminals: crate::surface::agent_ui::Terminals,
    live: Arc<Mutex<SourceStates>>,
    notifications: Arc<Mutex<Notifications>>,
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
    #[serde(flatten)]
    data: PublishedKind,
}

impl PublishedSource {
    fn new(run: &str, registration: &Registration, data: PublishedKind) -> Self {
        Self {
            run: run.into(),
            source: registration.source.clone(),
            plugin: registration.plugin.clone(),
            dialect: registration.dialect.clone(),
            dialect_version: registration.dialect_version,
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
        state: Health,
        refusal: Option<Refusal>,
    },
}

#[derive(Clone, Default, Serialize)]
pub(crate) struct LiveSource {
    health: Health,
    streams: BTreeMap<String, StreamState>,
    refusal: Option<Refusal>,
    /// lane:glyphhealth: when the producer was last heard; `None` until it sends anything.
    #[serde(skip)]
    producer: Option<Producer>,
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
    /// Record producer activity. Returns the CONNECTED health notice to publish when this
    /// activity ends a daemon-declared lapse.
    fn heard(&mut self, registration: &Registration, now: Instant) -> Option<PublishedKind> {
        let lapsed = self
            .producer
            .as_ref()
            .is_some_and(|producer| producer.liveness == Liveness::Lapsed);
        self.producer = Some(Producer {
            registration: registration.clone(),
            heard: now,
            liveness: Liveness::Heard,
        });
        (lapsed && self.health == Health::Stale).then(|| {
            self.health = Health::Connected;
            self.refusal = None;
            PublishedKind::Health {
                state: Health::Connected,
                refusal: None,
            }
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

fn source_state<'a>(
    states: &'a mut SourceStates,
    run: &str,
    source: &SourceId,
) -> Result<&'a mut LiveSource> {
    let key = (run.to_owned(), source.clone());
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

    pub(crate) fn snapshot(&self, run: &str, source: &SourceId) -> Result<LiveSource> {
        let state = self.lock()?;
        Ok(state
            .get(&(run.into(), source.clone()))
            .cloned()
            .unwrap_or_default())
    }

    pub(crate) fn delivery(&self, notice: Notice) -> Result<Option<NoticeDelivery>> {
        match notice {
            Notice::ViewChanged { revision, .. } => Ok(Some(NoticeDelivery::ViewChanged(revision))),
            Notice::Source { frame, .. } => Ok(Some(NoticeDelivery::Source(frame))),
            Notice::Latest {
                revision,
                run,
                source,
                stream,
                frame,
            } => {
                let state = self.lock()?;
                let current = state
                    .get(&(run, source))
                    .and_then(|live| live.streams.get(&stream));
                Ok(matches!(current, Some(StreamState::LatestValue { revision: actual, .. }) if revision == *actual)
                    .then_some(NoticeDelivery::Source(frame)))
            }
        }
    }

    /// Mark every CONNECTED source whose producer has been silent for at least `silent` as
    /// STALE, and tell its panels. ERROR, IN_DOUBT and a producer-reported STALE keep their
    /// own state and refusal. Returns how many sources lapsed.
    pub(crate) fn lapse(&self, now: Instant, silent: Duration) -> Result<usize> {
        let mut sources = self.lock()?;
        let mut lapsed = 0;
        for ((run, source), live) in sources.iter_mut() {
            let Some(producer) = live.producer.as_mut() else { continue };
            if live.health != Health::Connected || now.saturating_duration_since(producer.heard) < silent {
                continue;
            }
            producer.liveness = Liveness::Lapsed;
            live.health = Health::Stale;
            live.refusal = None;
            lapsed += 1;
            self.send(Notice::Source {
                run: run.clone(),
                source: source.clone(),
                frame: Arc::new(PublishedSource::new(
                    run,
                    &producer.registration,
                    PublishedKind::Health {
                        state: Health::Stale,
                        refusal: None,
                    },
                )),
            })?;
        }
        Ok(lapsed)
    }

    pub(super) fn degrade(
        &self,
        run: &str,
        registration: &Registration,
        state: Health,
        refusal: &Refusal,
    ) -> Result<()> {
        self.set_health(run, registration, state, Some(refusal.clone()))?;
        Ok(())
    }

    /// A (re)registration starts a new plugin incarnation: drop the previous
    /// incarnation's revisions, offsets and ERROR, and tell panels it is
    /// unavailable until the plugin reports again.
    pub(super) fn reset(&self, run: &str, registration: &Registration) -> Result<()> {
        let mut sources = self.lock()?;
        sources.remove(&(run.to_owned(), registration.source.clone()));
        self.send(Notice::Source {
            run: run.into(),
            source: registration.source.clone(),
            frame: Arc::new(PublishedSource::new(
                run,
                registration,
                PublishedKind::Health {
                    state: Health::Unavailable,
                    refusal: None,
                },
            )),
        })
    }

    /// Publish an ERROR health notice for a source that holds no live slot
    /// (the live table is full), without storing it.
    fn announce_unstored(
        &self,
        run: &str,
        registration: &Registration,
        refusal: &Refusal,
    ) -> Result<()> {
        self.send(Notice::Source {
            run: run.into(),
            source: registration.source.clone(),
            frame: Arc::new(PublishedSource::new(
                run,
                registration,
                PublishedKind::Health {
                    state: Health::Error,
                    refusal: Some(refusal.clone()),
                },
            )),
        })
    }

    fn set_health(
        &self,
        run: &str,
        registration: &Registration,
        state: Health,
        refusal: Option<Refusal>,
    ) -> Result<Arc<PublishedSource>> {
        let frame = Arc::new(PublishedSource::new(
            run,
            registration,
            PublishedKind::Health {
                state,
                refusal: refusal.clone(),
            },
        ));
        let mut sources = self.lock()?;
        let live = match source_state(&mut sources, run, &registration.source) {
            Ok(live) => live,
            Err(error) => {
                if let Some(refusal) = error.downcast_ref::<Refusal>() {
                    self.announce_unstored(run, registration, refusal)?;
                }
                return Err(error);
            }
        };
        // Any report from the producer is a heartbeat; its own state stands (lane:glyphhealth).
        live.heard(registration, Instant::now());
        live.health = state;
        live.refusal = refusal;
        self.send(Notice::Source {
            run: run.into(),
            source: registration.source.clone(),
            frame: Arc::clone(&frame),
        })?;
        Ok(frame)
    }
}
