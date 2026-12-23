//! The signed-in account's own model list, read by the provider process (SUB-611, SUB-614).
//!
//! A refresh asks the installed adapter which models the account may use and records the answer
//! for the run (`model_lists`). Until one succeeds the built-in route list stands. A client can
//! ask for a refresh; it cannot name a model or grant one.
use std::{
    collections::BTreeMap,
    process::Stdio,
    sync::Mutex,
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

/// One refresh at a time, so an older reply never lands on a newer one. Holds when the last
/// fetch for each run and provider began.
static REFRESH: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());
static BEGAN: Mutex<BTreeMap<(String, String), Instant>> = Mutex::new(BTreeMap::new());

/// Read the account's list when `request` asks for it. When the provider gives none, the reply
/// says why and the account's kept list or the built-in one stands.
pub(crate) async fn refresh(journal: &Journal, run: &str, request: &ModelListRequest) -> Result<()> {
    if !request.refresh {
        return Ok(());
    }
    let provider = request.scope.provider.clone().filter(|id| model_routes::provider(id).is_some()).ok_or_else(|| {
        DomainRefusalCode::UnsupportedModelProvider.required(Some(run), "model_list_provider_supported")
    })?;
    let asked = Instant::now();
    let _turn = REFRESH.lock().await;
    let key = (run.to_owned(), provider.clone());
    if began(&key).is_some_and(|began| began > asked) {
        return Ok(()); // Another client's fetch, begun after this one was asked for, answers both.
    }
    if let Ok(mut fetches) = BEGAN.lock() {
        fetches.insert(key, Instant::now());
    }
    let answer = match fetch(&provider).await? {
        Answer::Listed { account, models } if models.len() > MODEL_DISCOVERY_MODELS_MAX => {
            Answer::Refused { reason: ListFault::InvalidList, account: Some(account) }
        }
        answer => answer,
    };
    let live = matches!(answer, Answer::Listed { .. });
    model_lists::confirm(run, &provider, false);
    let (scope, of) = (run.to_owned(), provider.clone());
    journal.transact(move |db| model_lists::settle(db, &scope, &of, answer)).await?;
    model_lists::confirm(run, &provider, live);
    Ok(())
}

fn began(key: &(String, String)) -> Option<Instant> {
    BEGAN.lock().ok().and_then(|fetches| fetches.get(key).copied())
}

async fn fetch(provider: &str) -> Result<Answer> {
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
