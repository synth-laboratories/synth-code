//! Short-lived negative observations from the daemon's native inference environment.

use std::{
    ffi::{OsStr, OsString},
    process::Stdio,
    sync::Mutex,
    time::{Duration, Instant},
};

use anyhow::{Context, Result, ensure};
use serde::{Deserialize, Serialize};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    process::Command,
    time,
};

use crate::{
    domain_refusal::DomainRefusalCode,
    edition::{EDITION, Edition},
    fault::Refusal,
    protocol,
    step_loop::StepJournal,
    step_receipt::STEP_MODEL,
};

const PROVIDER: &str = "inkling-2-mini";
const INTEREST_TTL: Duration = Duration::from_secs(45);
const DENIAL_TTL: Duration = Duration::from_secs(25);
const OBSERVE_BACKOFF: Duration = Duration::from_secs(15);
const UNKNOWN_BACKOFF: Duration = Duration::from_secs(45);
const POLL_INTERVAL: Duration = Duration::from_secs(3);
const SCOPE_TIMEOUT: Duration = Duration::from_millis(500);
const SCOPE_COALESCE_WINDOW: Duration = Duration::from_millis(150);
const OBSERVE_TIMEOUT: Duration = Duration::from_secs(5);
const OUTPUT_BYTES_MAX: usize = 2_048;
const REFUSED_CHECK: &str = "model_dispatch_authorized";

#[derive(Clone, Debug, Deserialize, Eq, PartialEq)]
#[serde(deny_unknown_fields)]
struct Scope {
    profile_name: String,
    account_generation: u64,
    source: Source,
    source_revision: String,
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq)]
#[serde(rename_all = "snake_case")]
enum Source {
    ShoalSavedLease,
    CoreFreeEligibility,
}

impl Scope {
    fn valid(&self) -> bool {
        self.profile_name == "production"
            && self.account_generation > 0
            && self.source_revision.len() == 64
            && self.source_revision.bytes().all(|byte| byte.is_ascii_hexdigit())
    }
}

#[derive(Clone, Copy, Deserialize, Eq, PartialEq)]
#[serde(rename_all = "snake_case")]
enum Decision {
    Unknown,
    Denied,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Reply {
    decision: Decision,
    scope: Option<Scope>,
    reason_category: Option<String>,
}

impl Reply {
    fn local_scope(self) -> Option<Scope> {
        if self.decision != Decision::Unknown || self.reason_category.is_some() {
            return None;
        }
        self.scope.filter(Scope::valid)
    }

    fn denies(&self, local: &Scope) -> bool {
        self.decision == Decision::Denied
            && self.scope.as_ref() == Some(local)
            && self.reason_category.as_ref().is_some_and(|reason| {
                !reason.is_empty() && reason.len() <= 96 && reason.bytes().all(|byte| {
                    byte.is_ascii_lowercase() || byte.is_ascii_digit() || byte == b'_'
                })
            })
    }
}

#[derive(Clone, Copy, Serialize)]
#[serde(rename_all = "snake_case")]
enum Operation {
    Scope,
    Observe,
}

#[derive(Serialize)]
struct Request {
    operation: Operation,
    provider: &'static str,
    model: &'static str,
}

#[derive(Clone, Debug, Eq, PartialEq)]
struct Denial {
    scope: Scope,
    expires: Instant,
}

pub(crate) struct CheckedDenial(Denial);

impl CheckedDenial {
    pub(crate) fn refusal(&self, run: &str, provider: &str, model: &str) -> Option<Refusal> {
        let now = Instant::now();
        if !applies(provider, model)
            || self.0.expires <= now
            || !STATE
                .lock()
                .ok()
                .and_then(|state| state.current(now).cloned())
                .is_some_and(|denial| denial.scope == self.0.scope)
        {
            return None;
        }
        Some(DomainRefusalCode::InvalidProviderModel.required(Some(run), REFUSED_CHECK))
    }
}

struct State {
    last_interest: Option<Instant>,
    denial: Option<Denial>,
}

impl State {
    fn current(&self, now: Instant) -> Option<&Denial> {
        self.denial.as_ref().filter(|denial| denial.expires > now)
    }

    fn interested(&self, now: Instant) -> bool {
        self.last_interest.is_some_and(|last| now.saturating_duration_since(last) < INTEREST_TTL)
    }

    fn invalidate(&mut self, observed: &Denial) {
        if self.denial.as_ref() == Some(observed) {
            self.denial = None;
        }
    }
}

static STATE: Mutex<State> = Mutex::new(State { last_interest: None, denial: None });
static SCOPE_PERMIT: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(1);
static LAST_SCOPE: Mutex<Option<(Instant, Option<Scope>)>> = Mutex::new(None);

pub(crate) fn applies_provider(provider: &str) -> bool {
    provider == PROVIDER
}

pub(crate) fn applies(provider: &str, model: &str) -> bool {
    applies_provider(provider) && model == STEP_MODEL
}

pub(crate) fn interested(provider: &str, model: &str) {
    if applies(provider, model) && let Ok(mut state) = STATE.lock() {
        state.last_interest = Some(Instant::now());
    }
}

pub(crate) fn projected_refusal(provider: &str, model: &str) -> Option<&'static str> {
    interested(provider, model);
    if !applies(provider, model) {
        return None;
    }
    STATE.lock().ok()?.current(Instant::now()).map(|_| REFUSED_CHECK)
}

pub(crate) fn has_denial() -> bool {
    STATE.lock().is_ok_and(|state| state.current(Instant::now()).is_some())
}

pub(crate) async fn recheck(provider: &str, model: &str) -> Option<CheckedDenial> {
    interested(provider, model);
    if !applies(provider, model) {
        return None;
    }
    let observed = STATE.lock().ok()?.current(Instant::now())?.clone();
    let program = native_program()?;
    if checked_scope(&program).await.as_ref() != Some(&observed.scope) {
        if let Ok(mut state) = STATE.lock() {
            state.invalidate(&observed);
        }
        return None;
    }
    Some(CheckedDenial(observed))
}

/// The current denial, rechecked, when `request` would send to the Core route it covers.
pub(crate) async fn checked_denial(journal: &crate::journal_actor::Journal, request: &protocol::Request) -> Result<Option<CheckedDenial>> {
    let protocol::Command::SubmitInput(protocol::OwnerInput { submission, .. }) = &request.command else {
        return Ok(None);
    };
    if submission.target.0 != "core" || !has_denial() {
        return Ok(None);
    }
    let run = request.run.clone();
    let route = journal.transact(move |db| {
        let profile_exists: bool = db.query_row(
            "SELECT EXISTS(SELECT 1 FROM profiles WHERE run=?1)",
            [&run],
            |row| row.get(0),
        )?;
        if !profile_exists {
            return Ok(None);
        }
        let (_, profile) = crate::profiles::load_active(db, &run)?;
        let (provider, _) = profile.assignment(db, &run, "core")?;
        let model = if applies_provider(provider) {
            crate::models::selected(db, &run, "core", provider)?
        } else {
            None
        };
        Ok(model.map(|model| (provider, model)))
    }).await?;
    let Some((provider, model)) = route else {
        return Ok(None);
    };
    Ok(recheck(provider, &model).await)
}

/// Owned by the daemon supervisor. There is one read in flight per supported route.
pub(crate) async fn watch() {
    let Some(program) = native_program() else {
        std::future::pending::<()>().await;
        return;
    };
    let mut interval = time::interval(POLL_INTERVAL);
    interval.set_missed_tick_behavior(time::MissedTickBehavior::Delay);
    let mut next_observe = Instant::now();
    loop {
        interval.tick().await;
        if is_offline() {
            continue;
        }
        let now = Instant::now();
        let (interest, prior) = match STATE.lock() {
            Ok(state) => (state.interested(now), state.current(now).cloned()),
            Err(_) => return,
        };
        if !interest || (prior.is_none() && now < next_observe) {
            continue;
        }
        let local = checked_scope(&program).await;
        if let Some(prior) = &prior
            && local.as_ref() != Some(&prior.scope)
            && let Ok(mut state) = STATE.lock()
        {
            state.invalidate(prior);
        }
        if now < next_observe {
            continue;
        }
        let observation = match local {
            Some(local) => observe(&program, local).await,
            None => None,
        };
        next_observe = Instant::now() + if observation.is_some() {
            OBSERVE_BACKOFF
        } else {
            UNKNOWN_BACKOFF
        };
        if let Ok(mut state) = STATE.lock() {
            state.denial = observation;
        }
    }
}

const BETA_ROUTES: [&str; 5] = [
    "SYNTH_CODE_INFERENCE_GRANT_FILE",
    "SYNTH_CODE_INFERENCE_SESSION",
    "SYNTH_CODE_SHOAL_ORIGIN",
    "SYNTH_CODE_CUSTOMER_KEY",
    "SYNTH_CODE_FIXTURE",
];

pub(crate) fn offline_value(value: Option<&OsStr>) -> bool {
    let Some(text) = value.and_then(OsStr::to_str) else {
        return false;
    };
    matches!(text.trim().to_ascii_lowercase().as_str(), "1" | "true" | "yes" | "on")
}

pub(crate) fn is_offline() -> bool {
    offline_value(std::env::var_os("SYNTH_CODE_OFFLINE").as_deref())
}

fn explicit_route(edition: Edition, read: impl Fn(&str) -> Option<OsString>) -> bool {
    // Python ignores a marker without an origin. Any supplied origin is either
    // a validated loopback route or a refusal, never a managed account route.
    if read("SYNTH_QUALIFY_SHOAL_ORIGIN").is_some() {
        return true;
    }
    let present = |name: &str| read(name).is_some_and(|value| !value.is_empty());
    present("SYNTH_API_KEY") || (edition == Edition::Beta && BETA_ROUTES.into_iter().any(present))
}

fn native_program_with(edition: Edition, read: impl Fn(&str) -> Option<OsString>) -> Option<OsString> {
    if offline_value(read("SYNTH_CODE_OFFLINE").as_deref()) {
        return None;
    }
    if explicit_route(edition, &read) {
        return None;
    }
    read("SYNTH_CODE_PROVIDER_PYTHON").filter(|program| !program.is_empty())
}

fn native_program() -> Option<OsString> {
    native_program_with(EDITION, |name| std::env::var_os(name))
}

async fn scope(program: &OsStr) -> Option<Scope> {
    query(program, Operation::Scope, SCOPE_TIMEOUT).await.ok()?.local_scope()
}

async fn checked_scope(program: &OsStr) -> Option<Scope> {
    let _permit = time::timeout(SCOPE_TIMEOUT, SCOPE_PERMIT.acquire()).await.ok()?.ok()?;
    if let Some((at, scope)) = LAST_SCOPE.lock().ok()?.as_ref()
        && at.elapsed() < SCOPE_COALESCE_WINDOW
    {
        return scope.clone();
    }
    let known_scope = scope(program).await;
    *LAST_SCOPE.lock().ok()? = Some((Instant::now(), known_scope.clone()));
    known_scope
}

async fn observe(program: &OsStr, local: Scope) -> Option<Denial> {
    let reply = query(program, Operation::Observe, OBSERVE_TIMEOUT).await.ok()?;
    if !reply.denies(&local) || scope(program).await.as_ref() != Some(&local) {
        return None;
    }
    Some(Denial { scope: local, expires: Instant::now() + DENIAL_TTL })
}

async fn query(program: &OsStr, operation: Operation, deadline: Duration) -> Result<Reply> {
    let mut request = serde_json::to_vec(&Request { operation, provider: PROVIDER, model: STEP_MODEL })?;
    request.push(b'\n');
    let mut child = Command::new(program)
        .args(["-I", "-m", "synth_code.core_eligibility_probe"])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .kill_on_drop(true)
        .spawn()
        .context("core_eligibility_probe_start")?;
    let exchange = async {
        let mut stdin = child.stdin.take().context("core_eligibility_probe_input")?;
        stdin.write_all(&request).await?;
        drop(stdin);
        let stdout = child.stdout.take().context("core_eligibility_probe_output")?;
        let mut output = Vec::new();
        stdout.take((OUTPUT_BYTES_MAX + 1) as u64).read_to_end(&mut output).await?;
        ensure!(output.len() <= OUTPUT_BYTES_MAX, "core_eligibility_probe_response_limit");
        ensure!(child.wait().await?.success(), "core_eligibility_probe_exit");
        serde_json::from_slice(&output).map_err(|_| anyhow::anyhow!("core_eligibility_probe_response"))
    };
    match time::timeout(deadline, exchange).await {
        Ok(Ok(reply)) => Ok(reply),
        Ok(Err(error)) => {
            child.kill().await.context("core_eligibility_probe_release")?;
            Err(error)
        }
        Err(_) => {
            child.kill().await.context("core_eligibility_probe_release")?;
            anyhow::bail!("core_eligibility_probe_timeout");
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn public_route_ignores_internal_overrides() {
        for key in BETA_ROUTES {
            let read = |name: &str| (name == key).then(|| OsString::from("value"));
            assert!(explicit_route(Edition::Beta, read));
            assert!(!explicit_route(Edition::Public, read));
        }
        for edition in [Edition::Beta, Edition::Public] {
            assert!(explicit_route(edition, |name| (name == "SYNTH_API_KEY").then(|| "key".into())));
            assert!(!explicit_route(edition, |_| None));
        }
    }

    #[test]
    fn qualification_marker_alone_does_not_suppress_account_observation() {
        for edition in [Edition::Beta, Edition::Public] {
            for marker in [None, Some(""), Some("wrong"), Some("loopback-shoal-v1")] {
                for origin in [None, Some(""), Some("invalid"), Some("http://127.0.0.1:8123")] {
                    let route = explicit_route(edition, |name| match name {
                        "SYNTH_QUALIFY_TWIN" => marker.map(OsString::from),
                        "SYNTH_QUALIFY_SHOAL_ORIGIN" => origin.map(OsString::from),
                        _ => None,
                    });
                    assert_eq!(route, origin.is_some());
                }
            }
        }
    }

    fn managed_scope() -> Scope {
        Scope {
            profile_name: "production".to_owned(),
            account_generation: 21,
            source: Source::ShoalSavedLease,
            source_revision: "a".repeat(64),
        }
    }

    #[test]
    fn native_core_denial_requires_exact_managed_route_and_observed_scope() {
        let scope = managed_scope();
        assert!(scope.valid());
        assert!(applies("inkling-2-mini", "inkling-2-mini"));
        assert!(!applies("inkling-2-mini", "ember-1.1"));
        assert!(!applies("chatgpt-subscription", "inkling-2-mini"));
        let reply = Reply {
            decision: Decision::Denied,
            scope: Some(scope.clone()),
            reason_category: Some("unavailable_model".to_owned()),
        };
        assert!(reply.denies(&scope));
        assert!(!reply.denies(&Scope { account_generation: 22, ..scope.clone() }));
        assert!(!reply.denies(&Scope { source_revision: "b".repeat(64), ..scope.clone() }));
        assert!(!reply.denies(&Scope { source: Source::CoreFreeEligibility, ..scope.clone() }));
        assert!(reply.local_scope().is_none());

        let unknown = Reply {
            decision: Decision::Unknown,
            scope: Some(scope.clone()),
            reason_category: None,
        };
        assert!(!unknown.denies(&scope));
        assert_eq!(unknown.local_scope(), Some(scope));
    }

    #[test]
    fn native_core_denial_expires_and_old_scope_cannot_clear_newer_observation() {
        let now = Instant::now();
        let earlier = Denial { scope: managed_scope(), expires: now };
        let latest = Denial {
            scope: Scope { account_generation: 22, ..managed_scope() },
            expires: now + DENIAL_TTL,
        };
        let mut state = State { last_interest: Some(now), denial: Some(earlier.clone()) };
        assert!(state.current(now).is_none());
        state.denial = Some(latest.clone());
        state.invalidate(&earlier);
        assert_eq!(state.current(now), Some(&latest));
        state.invalidate(&latest);
        assert!(state.current(now).is_none());
    }

    #[test]
    fn offline_mode_suppresses_native_program_and_poll_loop() {
        for truthy in ["1", "true", "TRUE", "yes", "on", " 1 "] {
            assert!(offline_value(Some(OsStr::new(truthy))), "{truthy}");
            for edition in [Edition::Beta, Edition::Public] {
                let program = native_program_with(edition, |name| match name {
                    "SYNTH_CODE_OFFLINE" => Some(OsString::from(truthy)),
                    "SYNTH_CODE_PROVIDER_PYTHON" => Some(OsString::from("/usr/bin/python3")),
                    _ => None,
                });
                assert_eq!(program, None, "offline={truthy} must disable core_eligibility::watch");
            }
        }
        for falsy in [None, Some(""), Some("0"), Some("false"), Some("no"), Some("off")] {
            assert!(!offline_value(falsy.map(OsStr::new)), "{falsy:?}");
            let program = native_program_with(Edition::Public, |name| match name {
                "SYNTH_CODE_OFFLINE" => falsy.map(OsString::from),
                "SYNTH_CODE_PROVIDER_PYTHON" => Some(OsString::from("/usr/bin/python3")),
                _ => None,
            });
            assert_eq!(program, Some(OsString::from("/usr/bin/python3")));
        }
    }
}
