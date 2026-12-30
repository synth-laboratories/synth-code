//! A lost answer is asked for again by itself: within the bound, and never once something was shown.
use super::*;
use std::sync::{Arc, Mutex};

/// An adapter that keeps each request, and answers `fault` for its first `faults` runs.
fn recording(fault: &str, faults: u32) -> String {
    format!("printf '%s\\n' \"$request\" >> \"$(dirname \"$0\")/requests\"\n{}", faulting(fault, faults))
}

/// No wait of these tests is without an end. An adapter can take long to start on a busy computer.
const WAIT: Duration = Duration::from_secs(90);

fn fault(code: &str) -> String {
    ANSWER_LOST.replace(r#""code":"answer_lost""#, &format!(r#""code":"{code}""#))
}

fn requests(fixture: &Fixture) -> Result<Vec<String>> {
    Ok(std::fs::read_to_string(fixture.state.join("requests"))?.lines().map(str::to_owned).collect())
}

async fn send(fixture: &Fixture, role: StepRole) -> Result<StepReceipt> {
    let mut transport = fixture.transport(|_: StepEvent| Ok(())).with_admission_backoff(Duration::from_millis(10));
    transport.set_role(role);
    transport.send(&request()?, KEY).await
}

/// A cut connection keeps the step's key, so the service can give the answer it already has. An
/// answer that the service itself lost needs a new key.
#[tokio::test]
async fn a_lost_answer_is_asked_for_again() -> Result<()> {
    for (code, fresh) in [
        ("provider_disconnected", false),
        ("response_stream_disconnected", false),
        ("http_connection_failed", false),
        ("answer_lost", true),
    ] {
        for role in [StepRole::Core, StepRole::Delegate] {
            let fixture = Fixture::new(&format!("lost-once-{code}-{role:?}"), &recording(&fault(code), 1))?;
            let receipt = send(&fixture, role).await?;
            anyhow::ensure!(receipt.request_idempotency_key == KEY, "{code}");
            let sent = requests(&fixture)?;
            anyhow::ensure!(sent.len() == 2 && !sent[0].contains("budget_resend"), "{code}: {sent:?}");
            anyhow::ensure!(sent[1].contains(r#""budget_resend":1"#) == fresh, "{code}: {sent:?}");
        }
    }
    Ok(())
}

#[tokio::test]
async fn repeats_end_at_the_bound_and_the_turn_says_that_the_answer_was_lost() -> Result<()> {
    let limit = usize::from(engine_core::limits::PROVIDER_GATEWAY_ADMISSION_ATTEMPTS);
    // A side step's budget is reserved for one call.
    for (role, sends) in [(StepRole::Core, limit), (StepRole::Side, 1)] {
        let fixture = Fixture::new(&format!("lost-always-{role:?}"), &recording(ANSWER_LOST, u32::MAX))?;
        let error = send(&fixture, role).await.err().context("a lost answer was accepted")?;
        let fault = typed(&error).context("untyped")?.engine_fault("inkling", crate::fault::Stage::Adapter, Default::default());
        anyhow::ensure!(fault.label == "Answer lost", "{fault:?}");
        anyhow::ensure!(!fault.detail.retryable && attempts(&fixture)? == sends, "{role:?}: {}", attempts(&fixture)?);
    }
    Ok(())
}

/// Text on the screen is an answer that began: a second one would contradict it.
#[tokio::test]
async fn nothing_is_repeated_after_output() -> Result<()> {
    for code in ["answer_lost", "response_stream_disconnected"] {
        let body = format!("echo x >> \"$(dirname \"$0\")/attempts\"\n{}\n{}", echo(&delta(0, "It is")), echo(&fault(code)));
        let fixture = Fixture::new(&format!("lost-after-output-{code}"), &body)?;
        let error = send(&fixture, StepRole::Core).await.err().context("a cut answer was accepted")?;
        anyhow::ensure!(matches!(typed(&error), Some(StepTransportError::Fault { output_observed: true, .. })), "{error:#}");
        anyhow::ensure!(attempts(&fixture)? == 1, "{code}");
    }
    Ok(())
}

/// Faults that lost nothing, or that say nothing about the call, stay with the owner.
#[tokio::test]
async fn other_faults_are_not_taken_for_a_lost_answer() -> Result<()> {
    for code in ["quota", "deadline", "provider_protocol", "provider_error", "interrupted", "output_limit_reached"] {
        let fixture = Fixture::new(&format!("not-lost-{code}"), &recording(&fault(code), u32::MAX))?;
        anyhow::ensure!(send(&fixture, StepRole::Core).await.is_err());
        anyhow::ensure!(attempts(&fixture)? == 1, "{code}");
    }
    Ok(())
}

#[tokio::test]
async fn a_stop_during_the_pause_sends_nothing_more() -> Result<()> {
    let fixture = Fixture::new("lost-then-stopped", &recording(ANSWER_LOST, u32::MAX))?;
    let (paused, pause) = tokio::sync::oneshot::channel();
    let mut paused = Some(paused);
    let mut transport = fixture
        .transport(move |event: StepEvent| {
            if matches!(&event, StepEvent::Progress { label } if label.starts_with("Answer lost"))
                && let Some(paused) = paused.take()
            {
                let _ = paused.send(());
            }
            Ok(())
        })
        .with_admission_backoff(Duration::from_secs(30));
    transport.set_role(StepRole::Core);
    let cancel = transport.cancel_handle();
    let stop = tokio::spawn(async move {
        if pause.await.is_ok() {
            cancel.cancel();
        }
    });
    let sent = time::timeout(WAIT, transport.send(&request()?, KEY)).await.context("the stop did not end the pause")?;
    let error = sent.err().context("a stopped step answered")?;
    // Without a pause to report, the stopper ends with the transport.
    drop(transport);
    time::timeout(WAIT, stop).await.context("the stopper waits for a pause that never came")??;
    anyhow::ensure!(matches!(typed(&error), Some(StepTransportError::Cancelled { partial: None })), "{error:#}");
    anyhow::ensure!(attempts(&fixture)? == 1);
    Ok(())
}

const RUN: &str = "loop-run";

/// A runtime of one journal: a new one is what a restart leaves.
struct Runtime {
    journal: Journal,
    writer: tokio::task::JoinHandle<()>,
}

impl Runtime {
    fn start(fixture: &Fixture) -> Result<Self> {
        let db = crate::journal::open(&fixture.state)?;
        db.execute("INSERT OR IGNORE INTO runs VALUES(?1)", [RUN])?;
        let (journal, writer) = Journal::start(db, &fixture.state, crate::journal_actor::CommitHints::default())?;
        Ok(Self { journal, writer })
    }

    /// Send the step, and hear what the person is told.
    async fn send(&self, fixture: &Fixture) -> Result<(Result<StepReceipt>, Vec<String>)> {
        let told = Arc::new(Mutex::new(Vec::new()));
        let heard = Arc::clone(&told);
        let mut transport = fixture
            .transport(move |event: StepEvent| {
                if let StepEvent::Progress { label } = event {
                    heard.lock().map_err(|_| anyhow::anyhow!("progress_lock_poisoned"))?.push(label);
                }
                Ok(())
            })
            .with_admission_backoff(Duration::from_millis(10))
            .with_dispatch_journal(self.journal.clone(), RUN.to_owned());
        transport.set_role(StepRole::Core);
        let ended = time::timeout(WAIT, transport.send(&request()?, KEY)).await.context("the step did not end")?;
        drop(transport);
        let told = told.lock().map_err(|_| anyhow::anyhow!("progress_lock_poisoned"))?.clone();
        Ok((ended, told))
    }

    async fn stop(self) -> Result<()> {
        drop(self.journal);
        time::timeout(WAIT, self.writer).await.context("the journal did not close")??;
        Ok(())
    }
}

fn lost(ended: Result<StepReceipt>) -> Result<()> {
    let error = ended.err().context("a lost step has an answer")?;
    let ended = typed(&error).context("untyped")?;
    anyhow::ensure!(ended.fault_code() == FaultCode::AnswerLost && !ended.retryable(), "{error:#}");
    Ok(())
}

/// A send that the runtime did not live to see the end of is a send.
async fn killed_while_asking(fixture: &Fixture, runtime: &Runtime) -> Result<()> {
    let before = requests(fixture).map_or(0, |sent| sent.len());
    let asked = async {
        while requests(fixture).map_or(0, |sent| sent.len()) == before {
            time::sleep(Duration::from_millis(10)).await;
        }
    };
    tokio::select! {
        ended = runtime.send(fixture) => anyhow::bail!("the service answered: {:?}", ended?.0.err()),
        ended = time::timeout(WAIT, asked) => ended.context("the step was never sent")?,
    }
    Ok(())
}

#[tokio::test]
async fn restarts_do_not_renew_the_bound() -> Result<()> {
    // The service hangs, so each runtime dies while it asks.
    let fixture = Fixture::new("lost-restarts", "printf '%s\\n' \"$request\" >> \"$(dirname \"$0\")/requests\"\nexec sleep 120")?;
    let limit = usize::from(engine_core::limits::PROVIDER_GATEWAY_ADMISSION_ATTEMPTS);
    for _ in 0..limit {
        let runtime = Runtime::start(&fixture)?;
        killed_while_asking(&fixture, &runtime).await?;
        runtime.stop().await?;
    }
    for _ in 0..2 {
        let runtime = Runtime::start(&fixture)?;
        lost(runtime.send(&fixture).await?.0)?;
        runtime.stop().await?;
    }
    anyhow::ensure!(requests(&fixture)?.len() == limit, "{:?}", requests(&fixture)?);
    Ok(())
}

/// One send before the restart leaves two after it, and the last one says one thing for each way to lose an answer.
#[tokio::test]
async fn sends_before_and_after_a_restart_share_the_bound() -> Result<()> {
    for code in ["answer_lost", "response_stream_disconnected"] {
        let fixture = Fixture::new(&format!("lost-mixed-{code}"), &recording(&fault(code), u32::MAX))?;
        let before = Runtime::start(&fixture)?;
        before
            .journal
            .transact(|db| Ok(db.execute("INSERT INTO step_sends VALUES(?1,?2,1,1)", [RUN, KEY]).map(drop)?))
            .await?;
        before.stop().await?;
        let after = Runtime::start(&fixture)?;
        let (ended, told) = after.send(&fixture).await?;
        lost(ended)?;
        after.stop().await?;
        anyhow::ensure!(told == ["Asked 2 times", "Answer lost · asking again", "Asked 3 times"], "{told:?}");
        let sent = requests(&fixture)?;
        anyhow::ensure!(sent.len() == 2 && sent[0].contains(r#""budget_resend":1"#), "a used key is not asked again: {sent:?}");
    }
    Ok(())
}

/// A refusal reached no model: however often it comes, the answer can still be asked for.
#[tokio::test]
async fn refusals_do_not_use_up_the_sends() -> Result<()> {
    let refused = fault("quota").replace(r#","shoal_response_id":"resp_1""#, "");
    let fixture = Fixture::new("refused-often", &recording(&refused, 4))?;
    let runtime = Runtime::start(&fixture)?;
    for _ in 0..4 {
        anyhow::ensure!(runtime.send(&fixture).await?.0.is_err());
    }
    let (answered, told) = runtime.send(&fixture).await?;
    answered?;
    anyhow::ensure!(told.is_empty(), "{told:?}");
    runtime.stop().await
}

#[tokio::test]
async fn a_subscription_is_not_asked_twice_for_one_step() -> Result<()> {
    use crate::roles::DispatchProvider::{ChatGptSubscription, MorphSubscription, ReflectionSubscription};
    for provider in [ChatGptSubscription, MorphSubscription, ReflectionSubscription] {
        for code in ["answer_lost", "http_connection_failed", "response_stream_disconnected"] {
            let lost = fault(code).replace("\"resp_1\"", "null");
            let fixture = Fixture::new(&format!("unkeyed-{provider:?}-{code}"), &recording(&lost, u32::MAX))?;
            let mut transport = fixture.transport(|_: StepEvent| Ok(()))
                .with_provider(provider)
                .with_admission_backoff(Duration::from_millis(10));
            transport.set_role(StepRole::Core);
            let error = transport.send(&request()?, KEY).await.err().context("accepted loss")?;
            assert_eq!(requests(&fixture)?.len(), 1, "{provider:?} {code}");
            let ended = typed(&error).context("untyped")?;
            assert_eq!(ended.fault_code(), FaultCode::AnswerLost);
            assert!(!ended.retryable());
        }
    }
    Ok(())
}
