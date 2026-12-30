//! The signed-in account's own model list, read by the provider process (SUB-611, SUB-614).
//!
//! A refresh asks the installed adapter which models the account may use and records the answer
//! for the run (`model_lists`). Until one succeeds the built-in route list stands. A client can
//! ask for a refresh; it cannot name a model or grant one.
use std::{
    collections::BTreeMap,
    process::Stdio,
    sync::{Arc, Mutex, Weak},
    time::{Duration, Instant},
};

use anyhow::{Context, Result, ensure};
use engine_core::limits::{
    MODEL_DISCOVERY_MODELS_MAX, MODEL_DISCOVERY_OUTPUT_BYTES_MAX, MODEL_DISCOVERY_TIMEOUT_SECONDS,
};
use tokio::{io::{AsyncReadExt, AsyncWriteExt}, process::Command, time};

use crate::{
    domain_refusal::DomainRefusalCode,
    journal_actor::Journal,
    model_catalog::{ListFault, ModelListRequest},
    model_lists::{self, Answer},
    model_routes,
    step_loop::StepJournal,
};

const MODULE: &str = "synth_code.model_discovery";
const TIMEOUT: Duration = Duration::from_secs(MODEL_DISCOVERY_TIMEOUT_SECONDS);

/// One refresh at a time per `(run, provider)` key so an older reply never lands on a newer
/// one while unrelated runs or providers do not block each other across network I/O. Holds
/// weak references so completed keys are reclaimed automatically.
static REFRESH_LOCKS: Mutex<BTreeMap<(String, String), Weak<tokio::sync::Mutex<()>>>> =
    Mutex::new(BTreeMap::new());
static BEGAN: Mutex<BTreeMap<(String, String), Instant>> = Mutex::new(BTreeMap::new());

fn refresh_lock(key: &(String, String)) -> Result<Arc<tokio::sync::Mutex<()>>> {
    let mut locks = REFRESH_LOCKS
        .lock()
        .map_err(|_| anyhow::anyhow!("model_discovery_locks_poisoned"))?;
    if let Some(existing) = locks.get(key).and_then(Weak::upgrade) {
        return Ok(existing);
    }
    locks.retain(|_, weak| weak.strong_count() > 0);
    let lock = Arc::new(tokio::sync::Mutex::new(()));
    locks.insert(key.clone(), Arc::downgrade(&lock));
    Ok(lock)
}

/// Read the account's list when `request` asks for it. When the provider gives none, the reply
/// says why and the account's kept list or the built-in one stands.
pub(crate) async fn refresh(journal: &Journal, run: &str, request: &ModelListRequest) -> Result<()> {
    if !request.refresh {
        return Ok(());
    }
    let provider = request.scope.provider.clone().filter(|id| model_routes::provider(id).is_some()).ok_or_else(|| {
        DomainRefusalCode::UnsupportedModelProvider.required(Some(run), "model_list_provider_supported")
    })?;
    let key = (run.to_owned(), provider.clone());
    let asked = Instant::now();
    let lock = refresh_lock(&key)?;
    let _turn = lock.lock().await;
    if began(&key).is_some_and(|began| began > asked) {
        return Ok(()); // Another client's fetch, begun after this one was asked for, answers both.
    }
    let started = Instant::now();
    // Invalidate before adapter I/O. Errors and cancellation must leave the list unconfirmed.
    model_lists::confirm(run, &provider, false);
    let answer = match fetch(&provider).await? {
        Answer::Listed { account, models } if models.len() > MODEL_DISCOVERY_MODELS_MAX => {
            Answer::Refused { reason: ListFault::InvalidList, account: Some(account) }
        }
        answer => answer,
    };
    let live = matches!(answer, Answer::Listed { .. });
    let (scope, of) = (run.to_owned(), provider.clone());
    journal.transact(move |db| model_lists::settle(db, &scope, &of, answer)).await?;
    model_lists::confirm(run, &provider, live);
    // A failed fetch cannot satisfy a waiting client's refresh.
    if let Ok(mut fetches) = BEGAN.lock() {
        fetches.insert(key, started);
    }
    Ok(())
}

fn began(key: &(String, String)) -> Option<Instant> {
    BEGAN.lock().ok().and_then(|fetches| fetches.get(key).copied())
}

async fn fetch(provider: &str) -> Result<Answer> {
    fetch_with_offline(provider, crate::core_eligibility::is_offline()).await
}

async fn fetch_with_offline(provider: &str, offline: bool) -> Result<Answer> {
    if offline {
        return Ok(Answer::Refused { reason: ListFault::Unreachable, account: None });
    }
    let program = std::env::var_os("SYNTH_CODE_PROVIDER_PYTHON")
        .filter(|program| !program.is_empty())
        .context("model_discovery_adapter: SYNTH_CODE_PROVIDER_PYTHON is not set")?;
    let request = serde_json::to_vec(&serde_json::json!({ "provider": provider }))?;
    let mut child = Command::new(program)
        .args(["-I", "-m", MODULE])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .kill_on_drop(true)
        .spawn()
        .context("model_discovery_start")?;
    let exchange = async {
        let mut stdin = child.stdin.take().context("model_discovery_input")?;
        stdin.write_all(&request).await.context("model_discovery_input")?;
        drop(stdin);
        let stdout = child.stdout.take().context("model_discovery_output")?;
        let mut output = Vec::new();
        stdout.take((MODEL_DISCOVERY_OUTPUT_BYTES_MAX + 1) as u64).read_to_end(&mut output).await.context("model_discovery_output")?;
        ensure!(output.len() <= MODEL_DISCOVERY_OUTPUT_BYTES_MAX, "model_discovery_response_limit");
        let status = child.wait().await.context("model_discovery_exit")?;
        ensure!(status.success(), "model_discovery_exit: {status}");
        serde_json::from_slice(&output).context("model_discovery_response")
    };
    match time::timeout(TIMEOUT, exchange).await {
        Ok(answer) => answer,
        // Which account this was about is not known, so no kept list may stand in.
        Err(_) => Ok(Answer::Refused { reason: ListFault::Unreachable, account: None }),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn offline_mode_refuses_discovery_without_spawning_adapter() {
        let answer = fetch_with_offline("inkling-2-mini", true)
            .await
            .unwrap_or_else(|error| panic!("{error}"));
        assert!(
            matches!(answer, Answer::Refused { reason: ListFault::Unreachable, account: None }),
            "{answer:?}"
        );
    }

    #[tokio::test]
    async fn distinct_provider_keys_obtain_independent_refresh_locks() -> Result<()> {
        let key_a = ("run-r25-a".to_owned(), "inkling-2-mini".to_owned());
        let key_b = ("run-r25-a".to_owned(), "openai".to_owned());
        let key_c = ("run-r25-b".to_owned(), "inkling-2-mini".to_owned());

        let lock_a = refresh_lock(&key_a)?;
        let lock_a_same = refresh_lock(&key_a)?;
        let lock_b = refresh_lock(&key_b)?;
        let lock_c = refresh_lock(&key_c)?;

        assert!(Arc::ptr_eq(&lock_a, &lock_a_same), "same (run, provider) key must serialize");
        assert!(!Arc::ptr_eq(&lock_a, &lock_b), "distinct providers must not share a lock");
        assert!(!Arc::ptr_eq(&lock_a, &lock_c), "distinct runs must not share a lock");

        let _guard_a = lock_a.lock().await;
        assert!(lock_a_same.try_lock().is_err(), "same key must contend while held");
        let _guard_b = lock_b
            .try_lock()
            .map_err(|_| anyhow::anyhow!("distinct provider must not block"))?;
        let _guard_c = lock_c
            .try_lock()
            .map_err(|_| anyhow::anyhow!("distinct run must not block"))?;
        Ok(())
    }
}
