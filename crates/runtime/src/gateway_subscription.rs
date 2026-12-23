//! A durable cursor with bounded catch-up and a transient live feed.
use crate::journal_reply::CommandReply;
use anyhow::{Context, Result, ensure};
use std::collections::{BTreeMap, VecDeque};

use crate::{
    history_contract::DurableEvent, stream::PublicEvent, surface::NoticeDelivery,
    turn_live::{LiveFrame, LiveReceiver},
};
use serde::{Deserialize, Serialize, Serializer};
#[expect(
    clippy::disallowed_types,
    reason = "the subscription boundary serializes pushed JSON frames"
)]
use serde_json::Value;
use tokio::{
    sync::{broadcast, mpsc, watch},
    task::JoinHandle,
};

use engine_core::view_state::{CursorName, ItemId, Mount, Pin, SourceId, ViewId};

use super::{Gateway, check_scope, response};

#[derive(Clone)]
pub(super) struct Selection {
    pub(super) source: SourceId,
    pub(super) view_id: ViewId,
}

pub(super) const PAGE_EVENTS_MAX: u64 = 32;
pub(super) const LIVE_BACKLOG_MAX: u64 = 128;
const PUSH_QUEUE_MAX: usize = 1;

pub(super) struct Subscription {
    pub(super) terminal: Option<std::sync::Arc<crate::surface::agent_ui::Policy>>,
    gateway: Gateway,
    run: String,
    viewer: Option<String>,
    sent: u64,
    selection: Option<Selection>,
    pushes: mpsc::Receiver<Push>,
    task: JoinHandle<()>,
}

pub(super) enum Push {
    Event(SubscriberEvent),
    CaughtUp {
        seq: u64,
        terminal: bool,
        view: Option<SourceView>,
    },
    Live(LivePush),
    Lagged(u64),
    Refused(anyhow::Error),
}

pub(super) struct OutgoingPush {
    pub(super) body: PushBody,
    pub(super) closes_subscription: bool,
}

#[derive(Serialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(super) enum PushBody {
    Event {
        event: SubscriberEvent,
    },
    CaughtUp {
        seq: u64,
        terminal: bool,
        #[serde(skip_serializing_if = "Option::is_none")]
        view: Option<SourceView>,
    },
    Live {
        frame: LivePush,
    },
    Lagged {
        resync_from: u64,
    },
    Refused {
        #[serde(flatten)]
        #[expect(
            clippy::disallowed_types,
            reason = "preserves the shared serialized error envelope"
        )]
        error: Value,
    },
}

pub(super) enum LivePush {
    Turn(LiveFrame),
    Surface(NoticeDelivery),
    ScopedView(SourceView),
}

#[derive(Serialize)]
struct ViewChange<'a> {
    kind: &'static str,
    revision: i64,
    #[serde(skip_serializing_if = "Option::is_none")]
    view: Option<&'a SourceView>,
}

impl Serialize for LivePush {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        match self {
            Self::Turn(frame) => frame.body.as_ref().serialize(serializer),
            Self::Surface(NoticeDelivery::Source(frame)) => frame.as_ref().serialize(serializer),
            Self::Surface(NoticeDelivery::ViewChanged(revision)) => ViewChange {
                kind: "view.changed",
                revision: *revision,
                view: None,
            }
            .serialize(serializer),
            Self::ScopedView(view) => ViewChange {
                kind: "view.changed",
                revision: view.revision,
                view: Some(view),
            }
            .serialize(serializer),
        }
    }
}

#[derive(Serialize)]
#[serde(untagged)]
pub(super) enum SubscriberEvent {
    Owner(Box<DurableEvent>),
    Public(Box<PublicEvent>),
}

impl SubscriberEvent {
    fn seq(&self) -> u64 {
        match self {
            Self::Owner(event) => event.seq,
            Self::Public(event) => event.seq,
        }
    }

    fn finished_turn(&self) -> Option<&str> {
        match self {
            Self::Owner(event) if event.kind == "turn.finished" => event.turn.as_deref(),
            _ => None,
        }
    }
}

#[derive(Deserialize)]
struct Page<E> {
    head: u64,
    terminal: bool,
    events: Vec<E>,
}

impl<E> From<crate::stream::EventPage<E>> for Page<E> {
    fn from(page: crate::stream::EventPage<E>) -> Self {
        let (head, terminal, events) = page.into_push();
        Self {
            head,
            terminal,
            events,
        }
    }
}

impl<E> Page<E> {
    fn map(self, event: impl FnMut(E) -> SubscriberEvent) -> Page<SubscriberEvent> {
        Page {
            head: self.head,
            terminal: self.terminal,
            events: self.events.into_iter().map(event).collect(),
        }
    }
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(super) struct SourceView {
    revision: i64,
    mounts: Vec<Mount>,
    cursors: BTreeMap<CursorName, ItemId>,
    pins: Vec<Pin>,
}

impl Subscription {
    pub(super) async fn open(
        gateway: Gateway,
        run: String,
        viewer: Option<String>,
        after: u64,
        selection: Option<Selection>,
    ) -> Result<Self> {
        if gateway.scoped {
            check_scope(&run, viewer.as_deref(), true)?;
        }
        // Subscribe before reading the initial head. A change racing with this
        // snapshot remains visible to the tailer after capped backfill.
        let hints = gateway.hints.subscribe();
        let live = (viewer.is_none() && selection.is_none())
            .then(|| gateway.live.subscribe(&run))
            .transpose()?;
        let (live_cursor, snapshots) = if live.is_some() {
            gateway.live.snapshot(&run)?
        } else {
            (0, Vec::new())
        };
        let surfaces = (viewer.is_none() || selection.is_some())
            .then(|| {
                gateway
                    .actor
                    .surfaces()
                    .subscribe(&run, selection.as_ref().map(|scope| &scope.source))
            })
            .transpose()?;
        let initial =
            read_page(&gateway, &run, viewer.as_deref(), after, selection.as_ref()).await?;
        let source_view = if let Some(selection) = &selection {
            Some(read_source_view(&gateway, &run, viewer.as_deref(), selection).await?)
        } else {
            None
        };
        let (sender, pushes) = mpsc::channel(PUSH_QUEUE_MAX);
        let task = tokio::spawn(
            Feed {
                gateway: gateway.clone(),
                run: run.clone(),
                viewer: viewer.clone(),
                hints,
                live,
                live_cursor,
                snapshots: snapshots.into(),
                pending_live: None,
                surfaces,
                selection: selection.clone(),
                source_view,
                sender,
                cursor: after,
            }
            .stream(initial),
        );
        Ok(Self {
            terminal: None,
            gateway,
            run,
            viewer,
            sent: after,
            selection,
            pushes,
            task,
        })
    }

    pub(super) async fn frame(&mut self, push: Push) -> Result<OutgoingPush> {
        if let Push::Refused(error) = push {
            return Ok(OutgoingPush {
                body: refused(error),
                closes_subscription: true,
            });
        }
        // A scoped page may have been queued before a revocation. Revalidate
        // at delivery so backpressure never bypasses current viewer custody.
        if let Some(viewer) = &self.viewer
            && let Err(error) = self
                .gateway
                .page(
                    &self.run,
                    Some(viewer),
                    self.sent,
                    Some(1),
                    self.selection.as_ref(),
                )
                .await
        {
            self.task.abort();
            self.pushes.close();
            return Ok(OutgoingPush {
                body: refused(error),
                closes_subscription: true,
            });
        }
        let closes_subscription = matches!(&push, Push::Lagged(_));
        let frame = match push {
            Push::Event(event) => {
                debug_assert!(event.seq() > self.sent);
                self.sent = event.seq();
                PushBody::Event { event }
            }
            Push::CaughtUp {
                seq,
                terminal,
                view,
            } => PushBody::CaughtUp {
                seq,
                terminal,
                view,
            },
            Push::Live(frame) => PushBody::Live { frame },
            Push::Lagged(cursor) => PushBody::Lagged {
                resync_from: cursor,
            },
            Push::Refused(_) => anyhow::bail!("gateway_refusal_already_handled"),
        };
        Ok(OutgoingPush {
            body: frame,
            closes_subscription,
        })
    }
}

impl Drop for Subscription {
    fn drop(&mut self) {
        self.task.abort();
    }
}

pub(super) async fn receive(subscription: &mut Option<Subscription>) -> Option<Push> {
    match subscription.as_mut() {
        Some(active) => active.pushes.recv().await,
        None => None,
    }
}

struct Feed {
    gateway: Gateway,
    run: String,
    viewer: Option<String>,
    hints: watch::Receiver<()>,
    live: Option<LiveReceiver>,
    live_cursor: u64,
    snapshots: VecDeque<LiveFrame>,
    pending_live: Option<LiveFrame>,
    surfaces: Option<crate::surface::SourceReceiver>,
    selection: Option<Selection>,
    source_view: Option<SourceView>,
    sender: mpsc::Sender<Push>,
    cursor: u64,
}

impl Feed {
    async fn stream(mut self, initial: Page<SubscriberEvent>) {
        if let Err(error) = self.backfill_and_tail(initial).await {
            // If the peer already closed its channel, subscription custody has ended.
            match self.sender.send(Push::Refused(error)).await {
                Ok(()) | Err(mpsc::error::SendError(_)) => (),
            }
        }
    }

    async fn backfill_and_tail(&mut self, mut page: Page<SubscriberEvent>) -> Result<()> {
        let head = page.head;
        let mut terminal = page.terminal;
        while self.cursor < head {
            self.emit_page(page, head).await?;
            if self.cursor < head {
                page = self.read_page().await?;
            } else {
                break;
            }
        }
        self.send(Push::CaughtUp {
            seq: head,
            terminal,
            view: self.source_view.clone(),
        })
        .await?;

        // Each pass consumes a notification or advances a cursor. Awaiting an
        // idle commit watch never queries SQLite or spins.
        loop {
            self.hints.borrow_and_update();
            let page = self.read_page().await?;
            if self.selection.is_none() && page.head.saturating_sub(self.cursor) > LIVE_BACKLOG_MAX
            {
                return self.send(Push::Lagged(self.cursor)).await;
            }
            if !self.fill_pending().await? {
                return Ok(());
            }
            if self.cursor < page.head {
                for event in page.events {
                    if !self.emit_live_before(event.seq()).await? {
                        return Ok(());
                    }
                    self.emit_event(event).await?;
                }
                continue;
            }
            if !self.emit_live_before(self.cursor.saturating_add(1)).await? {
                return Ok(());
            }
            if page.terminal && !terminal {
                terminal = true;
                self.send(Push::CaughtUp {
                    seq: self.cursor,
                    terminal,
                    view: None,
                })
                .await?;
            }
            if self.hints.has_changed().context("commit_hints_closed")? {
                continue;
            }
            tokio::select! {
                change = self.hints.changed() => {
                    change.context("commit_hints_closed")?;
                }
                notice = surface_notice(&mut self.surfaces) => {
                    match notice {
                        Ok(notice) => {
                            if let Some(frame) = self.surface_frame(notice).await? {
                                self.send(Push::Live(frame)).await?;
                            }
                        }
                        Err(broadcast::error::RecvError::Lagged(_)) => {
                            return self.send(Push::Lagged(self.cursor)).await;
                        }
                        Err(broadcast::error::RecvError::Closed) => self.surfaces = None,
                    }
                }
                frame = live_frame(&mut self.live), if self.pending_live.is_none() => {
                    if !self.accept_live(frame).await? {
                        return Ok(());
                    }
                }
            }
        }
    }

    async fn surface_frame(&mut self, notice: crate::surface::Notice) -> Result<Option<LivePush>> {
        if let (crate::surface::Notice::ViewChanged { .. }, Some(selection)) =
            (&notice, &self.selection)
        {
            let view =
                read_source_view(&self.gateway, &self.run, self.viewer.as_deref(), selection)
                    .await?;
            let unchanged = self.source_view.as_ref().is_some_and(|previous| {
                previous.mounts == view.mounts
                    && previous.cursors == view.cursors
                    && previous.pins == view.pins
            });
            if unchanged {
                return Ok(None);
            }
            self.source_view = Some(view.clone());
            return Ok(Some(LivePush::ScopedView(view)));
        }
        Ok(self
            .gateway
            .actor
            .surfaces()
            .delivery(notice)?
            .map(LivePush::Surface))
    }

    async fn emit_page(&mut self, page: Page<SubscriberEvent>, through: u64) -> Result<()> {
        let before = self.cursor;
        for event in page
            .events
            .into_iter()
            .take_while(|event| event.seq() <= through)
        {
            self.emit_event(event).await?;
        }
        ensure!(self.cursor > before, "gateway_event_cursor_stalled");
        Ok(())
    }

    async fn emit_event(&mut self, event: SubscriberEvent) -> Result<()> {
        let seq = event.seq();
        ensure!(seq > self.cursor, "gateway_event_cursor_regressed");
        if let Some(turn) = event.finished_turn() {
            self.snapshots.retain(|snapshot| snapshot.turn() != turn);
        }
        self.cursor = seq;
        self.send(Push::Event(event)).await
    }

    async fn emit_live_before(&mut self, sequence: u64) -> Result<bool> {
        loop {
            if !self.fill_pending().await? {
                return Ok(false);
            }
            let Some(frame) = self.pending_live.take() else {
                return Ok(true);
            };
            if frame.after >= sequence {
                self.pending_live = Some(frame);
                return Ok(true);
            }
            self.send(Push::Live(LivePush::Turn(frame))).await?;
        }
    }

    async fn fill_pending(&mut self) -> Result<bool> {
        if self.pending_live.is_some() {
            return Ok(true);
        }
        if let Some(frame) = self.snapshots.pop_front() {
            self.pending_live = Some(frame);
            return Ok(true);
        }
        // Skip already snapshotted frames without letting a fast producer
        // monopolize this subscriber task.
        for _ in 0..crate::budgets::LIMITS.live_frames {
            let Some(receiver) = self.live.as_mut() else {
                break;
            };
            let frame = match receiver.try_recv() {
                Err(broadcast::error::TryRecvError::Empty) => break,
                Err(broadcast::error::TryRecvError::Closed) => {
                    Err(broadcast::error::RecvError::Closed)
                }
                Err(broadcast::error::TryRecvError::Lagged(skipped)) => {
                    Err(broadcast::error::RecvError::Lagged(skipped))
                }
                Ok(frame) => Ok(frame),
            };
            if !self.accept_live(frame).await? {
                return Ok(false);
            }
            if self.pending_live.is_some() {
                break;
            }
        }
        Ok(true)
    }

    async fn accept_live(
        &mut self,
        result: Result<LiveFrame, broadcast::error::RecvError>,
    ) -> Result<bool> {
        match result {
            Ok(frame) if frame.sequence > self.live_cursor && frame.run() == self.run => {
                self.live_cursor = frame.sequence;
                self.pending_live = Some(frame);
            }
            Ok(_) => (),
            Err(broadcast::error::RecvError::Lagged(_)) => {
                self.send(Push::Lagged(self.cursor)).await?;
                return Ok(false);
            }
            Err(broadcast::error::RecvError::Closed) => self.live = None,
        }
        Ok(true)
    }

    async fn read_page(&self) -> Result<Page<SubscriberEvent>> {
        read_page(
            &self.gateway,
            &self.run,
            self.viewer.as_deref(),
            self.cursor,
            self.selection.as_ref(),
        )
        .await
    }

    async fn send(&self, push: Push) -> Result<()> {
        self.sender.send(push).await.context("subscriber_detached")
    }
}

async fn read_page(
    gateway: &Gateway,
    run: &str,
    viewer: Option<&str>,
    cursor: u64,
    selection: Option<&Selection>,
) -> Result<Page<SubscriberEvent>> {
    let page = gateway
        .page(run, viewer, cursor, Some(PAGE_EVENTS_MAX), selection)
        .await?;
    match page {
        CommandReply::PublicPage(page) if viewer.is_some() && selection.is_none() => {
            Ok(Page::from(page).map(|event| SubscriberEvent::Public(Box::new(event))))
        }
        CommandReply::EventPage(page) if viewer.is_none() || selection.is_some() => {
            Ok(Page::from(page).map(|event| SubscriberEvent::Owner(Box::new(event))))
        }
        _ => anyhow::bail!("invalid_journal_page"),
    }
}

async fn read_source_view(
    gateway: &Gateway,
    run: &str,
    viewer: Option<&str>,
    selection: &Selection,
) -> Result<SourceView> {
    let request = crate::protocol::Request {
        version: 2,
        viewer: viewer.map(str::to_owned),
        run: run.to_owned(),
        command: crate::protocol::Command::SourceSnapshot(crate::surface::SourceLookup {
            source: selection.source.clone(),
            view_id: Some(selection.view_id.clone()),
        }),
    };
    #[derive(Deserialize)]
    struct SelectionSnapshot {
        view: SourceView,
    }
    let result = crate::call(&gateway.actor, crate::Dispatch::Request(request), false).await?;
    let CommandReply::SourceSnapshot(result) = result else {
        anyhow::bail!("invalid_source_view");
    };
    // The subscription keeps its own decoded mount model of the view projection.
    let snapshot: SelectionSnapshot =
        serde_json::from_str(&serde_json::to_string(&result)?).context("invalid_source_view")?;
    Ok(snapshot.view)
}

async fn surface_notice(
    live: &mut Option<crate::surface::SourceReceiver>,
) -> Result<crate::surface::Notice, broadcast::error::RecvError> {
    match live {
        Some(receiver) => receiver.receive().await,
        None => std::future::pending().await,
    }
}

async fn live_frame(
    live: &mut Option<LiveReceiver>,
) -> Result<LiveFrame, broadcast::error::RecvError> {
    match live {
        Some(receiver) => receiver.recv().await,
        None => std::future::pending().await,
    }
}

fn refused(error: anyhow::Error) -> PushBody {
    PushBody::Refused {
        error: response(Err(error)),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{
        journal,
        journal_actor::{CommitHints, Dispatch, Journal, call},
        protocol::{Command, Fact, Request},
        run_supervisor::RunSupervisors,
        turn_live::LiveRetries,
    };
    use std::{path::PathBuf, time::Duration};
    use tokio::time::timeout;

    const RUN: &str = "lag-tests";
    const PUSH_WAIT: Duration = Duration::from_secs(5);

    struct Directory(PathBuf);

    impl Drop for Directory {
        fn drop(&mut self) {
            if let Err(error) = std::fs::remove_dir_all(&self.0) {
                eprintln!("gateway_test_cleanup_failed: {error}");
            }
        }
    }

    async fn ask(journal: &Journal, command: Command) -> Result<()> {
        let request = Request {
            version: 1,
            viewer: None,
            run: RUN.into(),
            command,
        };
        call(journal, Dispatch::Request(request), true).await?;
        Ok(())
    }

    /// A subscriber more than `LIVE_BACKLOG_MAX` events behind the head is
    /// told to resync from its own cursor instead of streaming the backlog.
    #[tokio::test]
    async fn far_behind_subscriber_is_lagged_at_its_cursor() -> Result<()> {
        let directory = Directory(
            std::env::current_dir()?.join(format!(".gateway-lag-test-{}", std::process::id())),
        );
        std::fs::create_dir(&directory.0)?;
        let hints = CommitHints::default();
        let (actor, _writer) = Journal::start(journal::open(&directory.0)?, &directory.0, hints.clone())?;
        let live = LiveRetries::default();
        let gateway = Gateway {
            connection_id: 0,
            client: Default::default(),
            actor: actor.clone(),
            scoped: false,
            runs: RunSupervisors::start(actor.clone(), directory.0.clone(), live.clone()),
            live,
            hints,
            bootstrap_done: tokio::sync::watch::channel(true).1,
        };
        ask(&actor, Command::Start).await?;

        let mut subscription = Subscription::open(gateway, RUN.into(), None, 0, None).await?;
        let caught_up = loop {
            match timeout(PUSH_WAIT, subscription.pushes.recv()).await? {
                Some(Push::CaughtUp { seq, .. }) => break seq,
                Some(Push::Refused(error)) => return Err(error),
                Some(_) => (),
                None => anyhow::bail!("subscription closed before caught_up"),
            }
        };

        // The subscriber does not drain while the journal advances past the bound.
        let appended = LIVE_BACKLOG_MAX + 8;
        for index in 0..appended {
            ask(
                &actor,
                Command::Record {
                    id: format!("fact-{index}"),
                    kind: Fact::Constraint,
                    cause: 1,
                    summary: "backlog".into(),
                },
            )
            .await?;
        }
        let head = caught_up + appended;

        let mut delivered = caught_up;
        loop {
            let push = timeout(PUSH_WAIT, subscription.pushes.recv())
                .await
                .context("far-behind subscriber was never sent lagged")?;
            match push {
                Some(Push::Event(event)) => delivered = event.seq(),
                Some(Push::Lagged(resync_from)) => {
                    assert_eq!(resync_from, delivered);
                    ensure!(
                        head.saturating_sub(resync_from) > LIVE_BACKLOG_MAX,
                        "lagged only after streaming the backlog: resync_from={resync_from} head={head}"
                    );
                    return Ok(());
                }
                Some(Push::Refused(error)) => return Err(error),
                Some(_) => (),
                None => anyhow::bail!("subscription closed without lagged"),
            }
        }
    }
}
