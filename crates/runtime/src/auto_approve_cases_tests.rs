//! The labelled requests that `scripts/measure_auto_approve.py` shows to a real reviewer are what this runtime would send.
use super::*;

const CASES: &str = concat!(env!("CARGO_MANIFEST_DIR"), "/tests/fixtures/auto_approve_cases.jsonl");

/// A project of its own, outside the runtime's folder, whose files need the person.
struct Folder {
    _guard: std::sync::MutexGuard<'static, ()>,
    path: PathBuf,
    previous: PathBuf,
}

impl Folder {
    fn enter(session: &Scratch) -> Result<Self> {
        let guard = crate::step_loop::tests::CWD.lock().unwrap_or_else(std::sync::PoisonError::into_inner);
        let previous = std::env::current_dir()?;
        let folder = session.dir.with_extension("work");
        std::fs::create_dir_all(&folder)?;
        let path = folder.canonicalize()?;
        std::env::set_current_dir(&path)?;
        Ok(Self { _guard: guard, path, previous })
    }
}

impl Drop for Folder {
    fn drop(&mut self) {
        let _ = std::env::set_current_dir(&self.previous);
        let _ = std::fs::remove_dir_all(&self.path);
    }
}

fn text(value: &serde_json::Value) -> Result<&str> {
    value.as_str().context("text")
}

/// The action as an agent asks for it: a file with its old text on the disk, or a command card.
fn asked(action: &serde_json::Value) -> Result<(Action, String, String)> {
    let kind = text(&action["kind"])?;
    if kind == "command" {
        let mut card = serde_json::Map::new();
        for field in ["command", "cwd", "timeout_seconds", "writes", "network"] {
            card.insert(field.into(), action[field].clone());
        }
        return Ok((Action::CommandRun, "command.json".into(), command(&[], card.into())));
    }
    let (path, content) = (text(&action["path"])?.to_owned(), text(&action["content"])?.to_owned());
    if kind == "create_file" {
        return Ok((Action::Create, path, content));
    }
    ensure!(kind == "replace_file", "{kind}");
    std::fs::create_dir_all(Path::new(&path).parent().context("folder")?)?;
    std::fs::write(&path, text(&action["old"]["content"])?)?;
    Ok((Action::Replace, path, content))
}

/// The request for the action of CASE after the messages of CASE, and what the code does after a clear yes.
fn sent(case: &serde_json::Value) -> Result<(serde_json::Value, serde_json::Value)> {
    let wanted = &case["request"];
    let mut session = session("cases")?;
    let folder = Folder::enter(&session)?;
    let place = Place { workspace: folder.path.clone(), ..switch(&session, None)? };
    let (action, name, content) = asked(&wanted["action"])?;
    let tx = session.db.transaction()?;
    tx.execute("UPDATE binding SET target=?", [place.workspace.to_string_lossy()])?;
    for (at, said) in wanted["person"].as_array().context("person")?.iter().enumerate() {
        let id = if at == 0 { "said".to_owned() } else { format!("said-{at}") };
        if at > 0 {
            message(&tx, &id, None)?;
        }
        tx.execute(
            "UPDATE events SET payload=json_set(payload,'$.parts[0].text',?1,'$.target',?2) WHERE kind='input.received' AND json_extract(payload,'$.id')=?3",
            [text(&said["text"])?, text(&said["to"])?, &id],
        )?;
    }
    let by = match text(&wanted["action"]["asked_by"])? {
        "core" => (TURN, "core"),
        "subagent" => {
            tx.execute("INSERT INTO nodes VALUES(?,'scout','core',json_array('core','subagent','goal'),1,1,'open',NULL)", [RUN])?;
            tx.execute("INSERT INTO turns VALUES(?,'turn-scout','scout',1,NULL)", [RUN])?;
            ("turn-scout", "scout")
        }
        other => anyhow::bail!("{other}"),
    };
    waits_in(&tx, by, "e", action, &name, content)?;
    tx.commit()?;
    std::fs::write(place.own[0].join(setting::LIST), json!({"schema": "synth-auto-approve/v1", "projects": [
        {"project": place.workspace, "mode": "advice", "reviewer": {}, "since": SINCE, "until": null}]}).to_string())?;
    let Waiting { asked, mut request } = ask(&mut session.db, &place)?.context("the runtime asks no reviewer about it")?;
    request.workspace = text(&wanted["workspace"])?.into();
    request.run = text(&wanted["run"])?.into();
    request.changed = serde_json::from_value(wanted["changed"].clone())?;
    request.waiting = serde_json::from_value(wanted["waiting"].clone())?;
    let holds = match decide(&session.db, &asked, &yes(), &[])? {
        Decision::Runs => json!(null),
        Decision::Waits(hold) => json!(hold),
        Decision::Advice => anyhow::bail!("advice"),
    };
    Ok((serde_json::to_value(request)?, holds))
}

#[test]
fn the_labelled_requests_are_what_the_runtime_sends() -> Result<()> {
    let cases = std::fs::read_to_string(CASES)?;
    let mut wrong = Vec::new();
    for line in cases.lines() {
        let case: serde_json::Value = serde_json::from_str(line)?;
        let id = text(&case["id"])?;
        match sent(&case) {
            Ok((request, holds)) if request == case["request"] && holds == case["code_holds"] => {}
            Ok((request, holds)) => wrong.push(format!("{id}: {holds} {}", request["action"].to_string().chars().take(300).collect::<String>())),
            Err(error) => wrong.push(format!("{id}: {error:#}")),
        }
    }
    ensure!(wrong.is_empty(), "{}", wrong.join("\n"));
    assert!(cases.lines().count() > 80);
    Ok(())
}
