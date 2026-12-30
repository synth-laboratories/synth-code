use anyhow::ensure;
use serde_json::json;

use super::*;
use crate::agent_box::{BoxPath, patch::{Change, PatchEntry}};

const RUN: &str = "outside";

struct Session {
    dir: PathBuf,
    db: Connection,
}

impl Drop for Session {
    fn drop(&mut self) {
        drop(fs::remove_dir_all(&self.dir));
    }
}

impl Session {
    fn new(label: &str) -> Result<Self> {
        let dir = std::env::temp_dir().join(format!("outside-agent-{label}-{}", std::process::id()));
        drop(fs::remove_dir_all(&dir));
        fs::create_dir_all(dir.join("package"))?;
        fs::write(dir.join("package/kept.txt"), "one\n")?;
        fs::write(dir.join("package/.env"), "KEY=planted-key")?;
        let dir = dir.canonicalize()?;
        let db = crate::journal::open(&dir)?;
        db.pragma_update(None, "foreign_keys", false)?;
        db.execute("INSERT INTO runs VALUES(?)", [RUN])?;
        db.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
        Ok(Self { dir, db })
    }

    fn package(&self) -> Result<Package, BoxRefusal> {
        Package::of(&self.dir.join("package"), None)
    }

    fn job(&self) -> Job {
        let text = |text: &str| text.to_owned();
        Job { agent: text("codex"), model: text("m"), task: text("the task"), plan: text("p"), image: text("sha256:0"), workspace: self.dir.join("package") }
    }
}

#[test]
fn a_step_reads_as_the_clients_send_it_and_an_unknown_one_is_refused() -> Result<()> {
    let start = json!({"op": "box_agent", "step": "start", "agent": "codex", "model": "m", "task": "t", "plan": "p", "contents": "c"});
    ensure!(matches!(serde_json::from_value::<Command>(start)?, Command::BoxAgent(AgentStep::Start { .. })));
    ensure!(matches!(serde_json::from_value::<Command>(json!({"op": "box_agent", "step": "state"}))?, Command::BoxAgent(AgentStep::State)));
    ensure!(serde_json::from_value::<Command>(json!({"op": "box_agent", "step": "run_on_the_mac"})).is_err());
    ensure!(serde_json::to_value(Reply::Done(Seen { agent: None }))? == json!({"result": "done", "agent": null}));
    Ok(())
}

/// A runtime that ended took the box with it, so nobody waits for an agent that is gone.
#[test]
fn an_agent_is_noted_from_its_start_to_its_end() -> Result<()> {
    let mut session = Session::new("noted")?;
    let job = session.job();
    ensure!(claim(&mut session.db, "no such session", &job)?.is_err());
    ensure!(claim(&mut session.db, RUN, &job)?.is_ok());
    let left = view(&session.db, RUN)?.context("a row")?;
    ensure!(left.state == State::Failed && left.fault.is_some_and(|fault| fault.contains("Synth Code ended")), "{:?}", left.state);

    let changes = Some(Summary { files: 2, bytes: 5, refused: 0 });
    settle(&mut session.db, RUN, "codex", &Outcome { answer: Answer { said: "done".to_owned(), fault: None }, changes: changes.clone() })?;
    let done = view(&session.db, RUN)?.context("a row")?;
    ensure!((done.state, done.said.as_str(), done.changes) == (State::Finished, "done", changes));
    let kinds: Vec<String> = session.db.prepare("SELECT kind FROM events WHERE run=? ORDER BY seq")?.query_map([RUN], |row| row.get(0))?.collect::<rusqlite::Result<_>>()?;
    ensure!(kinds == [STARTED, FINISHED], "{kinds:?}");
    Ok(())
}

/// A session that was made for one lab's model gives its project to no other company.
#[test]
fn a_session_for_one_model_starts_no_other_agent() -> Result<()> {
    let mut session = Session::new("one-model")?;
    session.db.execute("INSERT INTO boxed_sessions(run,package,image,state,approved) VALUES(?,'/p','sha256:0','failed','d')", [RUN])?;
    let job = session.job();
    ensure!(claim(&mut session.db, RUN, &job)?.is_err_and(|refusal| refusal.cause.contains("one model alone")));
    ensure!(view(&session.db, RUN)?.is_none());
    Ok(())
}

async fn step(journal: &Journal, step: serde_json::Value) -> Result<serde_json::Value> {
    let mut command = json!({"op": "box_agent"});
    command.as_object_mut().context("object")?.extend(step.as_object().context("step")?.clone());
    let reply = person(journal, RUN, &serde_json::from_value(command)?).await?.context("a reply")?;
    Ok(serde_json::to_value(reply)?)
}

/// The person's steps, as the clients send them: nothing before an agent left changes, then only what was shown.
#[tokio::test]
async fn the_person_copies_what_an_agent_left_and_nothing_else() -> Result<()> {
    let mut session = Session::new("copied")?;
    let (job, package) = (session.job(), session.dir.join("package"));
    session.db.execute("INSERT OR REPLACE INTO binding VALUES(1,?)", [package.to_str().context("utf8")?])?;
    let made = PatchEntry { path: BoxPath::parse("made.txt")?, change: Change::Added { bytes: b"made in the box".to_vec(), executable: false } };
    let kept = Saved { changes: vec![made], refused: Vec::new() }.keep(&session.dir, &key(RUN))?;
    let (journal, _writer) = Journal::start(crate::journal::open(&session.dir)?, &session.dir, crate::journal_actor::CommitHints::default())?;
    // The kept file of an earlier agent is there, and the one that worked last left nothing.
    ensure!(claim(&mut session.db, RUN, &job)?.is_ok());
    for asked in [json!({"step": "changes"}), json!({"step": "change", "path": "made.txt"}), json!({"step": "copy_back", "shown": ""})] {
        ensure!(step(&journal, asked.clone()).await?["result"] == "refused", "{asked}");
    }
    settle(&mut session.db, RUN, "codex", &Outcome { answer: Answer::default(), changes: Some(kept) })?;
    let seen = step(&journal, json!({"step": "changes"})).await?;
    ensure!(seen["changes"][0]["path"] == "made.txt", "{seen}");
    ensure!(step(&journal, json!({"step": "copy_back", "shown": "another"})).await?["result"] == "refused");
    ensure!(!package.join("made.txt").exists());
    let done = step(&journal, json!({"step": "copy_back", "shown": seen["shown"]})).await?;
    ensure!(done["paths"] == json!(["made.txt"]), "{done}");
    ensure!(fs::read_to_string(package.join("made.txt"))? == "made in the box");
    ensure!(view(&session.db, RUN)?.and_then(|seen| seen.changes).is_some_and(|left| left.files == 0));
    Ok(())
}

/// The yes is for the files on the card: one that came, was written or went away since is asked again.
#[test]
fn another_file_than_those_on_the_card_starts_nothing() -> Result<()> {
    let session = Session::new("as-seen")?;
    let folder = session.dir.join("package");
    let seen = session.package()?.digest();
    ensure!(as_seen(&folder, &seen).is_ok(), "the same files are the same");
    let differs = |what: &str| -> Result<()> {
        let refusal = as_seen(&folder, &seen).err().with_context(|| format!("{what} went along unseen"))?;
        ensure!(refusal.fault == BoxFault::ChangesDiffer, "{refusal}");
        Ok(())
    };
    fs::write(folder.join("later.txt"), "x")?;
    differs("a new file")?;
    fs::remove_file(folder.join("later.txt"))?;
    ensure!(as_seen(&folder, &seen).is_ok());
    fs::write(folder.join("id_rsa"), "x")?;
    differs("a file that stays out")?;
    fs::remove_file(folder.join("id_rsa"))?;
    std::thread::sleep(Duration::from_millis(20)); // a disk's clock has steps
    fs::write(folder.join("kept.txt"), "two\n")?;
    differs("other text of the same length")
}

/// Without the box there is no agent: its helper, which has the key, is not even started.
#[test]
fn no_box_means_no_agent() -> Result<()> {
    let session = Session::new("no-box")?;
    let image = BoxImage::parse(&format!("sha256:{}", "0".repeat(64)))?;
    let refusal = perform(&session.dir, RUN, image, (&session.job(), session.package()?), &Stop::default(), |_| Err(started("STARTED WITHOUT A BOX"))).err().context("a refusal")?;
    ensure!(!refusal.cause.contains("STARTED WITHOUT A BOX"), "{refusal}");
    ensure!(!session.dir.join(FOLDER).exists());
    Ok(())
}

/// In place of [`HOST`]: it sends ACT in place of `box_way.py`, and gives back what that says.
fn stand_in(act: &str) -> String {
    format!(
        r#"import json, sys
act = {}.encode()
sys.stdout.buffer.write(b"%d\n%b" % (len(act), act))
sys.stdout.buffer.flush()
said = sys.stdin.buffer.readline().decode()
json.dump({{"said": said, "fault": None}}, open(sys.argv[1] + "/result.json", "w"))
"#,
        json!(act)
    )
}

fn helper(text: String) -> impl FnOnce(&Path) -> Result<Process, BoxRefusal> {
    move |root| {
        let mut host = Process::new("python3");
        host.args(["-I", "-c", &text]).arg(root);
        Ok(host)
    }
}

const REACH: &str = r#"
import json, os, socket
reached = []
for place in (("1.1.1.1", 443), ("host.docker." + "internal", 80), ("172.17.0.1", 80)):
    try: socket.create_connection(place, 2); reached.append(place[0])
    except OSError: pass
open("made.txt", "w").write("made in the box")
os.remove("kept.txt")
mounts = [line.split()[1] for line in open("/proc/mounts") if line.split()[2] not in
          ("overlay", "proc", "tmpfs", "devpts", "sysfs", "cgroup2", "mqueue", "cgroup")]
print(json.dumps({"user": os.getuid(), "files": sorted(os.listdir(".")), "reached": reached, "mounts": mounts,
                  "names": sorted(os.environ)}), flush=True)
"#;

#[test]
#[ignore = "needs Docker and the box image"]
fn an_agent_works_in_a_box_and_only_its_changes_are_kept() -> Result<()> {
    let session = Session::new("works")?;
    let image = BoxImage::own(default_image()?)?;
    let done = perform(&session.dir, RUN, image, (&session.job(), session.package()?), &Stop::default(), helper(stand_in(REACH)))?;
    ensure!(done.answer.fault.is_none(), "{:?}", done.answer);
    let said: serde_json::Value = serde_json::from_str(&done.answer.said)?;
    ensure!(said["user"] == 65534 && said["files"] == json!(["made.txt"]) && said["reached"] == json!([]), "{said}");
    // Docker's own three files, and no folder of this computer.
    ensure!(said["mounts"] == json!(["/etc/hostname", "/etc/hosts", "/etc/resolv.conf"]), "{said}");
    ensure!(!said["names"].to_string().contains("KEY"), "{said}");
    ensure!(done.changes.is_some_and(|changes| changes.files == 2));

    // The folder is as it was until the person copies.
    let package = session.dir.join("package");
    ensure!(package.join("kept.txt").exists() && !package.join("made.txt").exists());
    ensure!(session.dir.join(FOLDER).read_dir()?.all(|root| root.is_ok_and(|root| !root.path().join(JOB).exists())));
    Ok(())
}

#[test]
#[ignore = "needs Docker and the box image"]
fn a_stop_ends_the_agent_and_its_box_and_keeps_what_it_changed() -> Result<()> {
    let session = Session::new("stop")?;
    let (image, stop) = (BoxImage::own(default_image()?)?, Stop::default());
    let from = Instant::now();
    let asked = stop.clone();
    let stopper = std::thread::spawn(move || {
        std::thread::sleep(Duration::from_secs(5));
        asked.stop();
    });
    let act = "import time\nopen('made.txt', 'w').write('x')\ntime.sleep(600)";
    let done = perform(&session.dir, RUN, image, (&session.job(), session.package()?), &stop, helper(stand_in(act)))?;
    ensure!(stopper.join().is_ok() && from.elapsed() < Duration::from_secs(60));
    ensure!(done.answer.fault.as_deref() == Some("stopped") && done.changes.is_some_and(|changes| changes.files == 1), "{:?}", done.answer);
    let boxes = DockerBoxes::find(&session.dir)?;
    ensure!(boxes.remove_leftovers()?.is_empty());
    Ok(())
}

/// SUB-1537: Codex, Mirror, and Grok Build each carry a closed proxy allowlist, stand-in key
/// environment variables (never argv), a binary under the verified box program root, and
/// refused vendor-side search.
#[test]
fn codex_mirror_and_grok_build_entries_enforce_box_security_invariants() -> Result<()> {
    let expected = [
        ("codex", "Codex", "openai", "OPENAI_BASE_URL", "OPENAI_API_KEY", "/v1/responses"),
        ("mirror", "Mirror", "reflection", "REFLECTION_BASE_URL", "REFLECTION_API_KEY", "/openai/v1/chat/completions"),
        ("grok-build", "Grok Build", "xai", "XAI_BASE_URL", "XAI_API_KEY", "/v1/responses"),
    ];
    ensure!(BoxedAgent::ALL.len() == expected.len());

    for (id, display, service, base_url_env, key_env, primary_path) in expected {
        let agent = BoxedAgent::parse(id)?;
        let program = agent.program();
        ensure!(program.id == id, "id mismatch: {}", program.id);
        ensure!(program.display_name == display, "display mismatch: {}", program.display_name);
        ensure!(program.service_id == service, "service mismatch: {}", program.service_id);
        ensure!(program.base_url_env == base_url_env, "base_url_env: {}", program.base_url_env);
        ensure!(program.stand_in_key_env == key_env, "stand_in_key_env: {}", program.stand_in_key_env);
        ensure!(program.refuses_vendor_search(), "{id} must refuse vendor-side search");
        ensure!(
            program.command.first().is_some_and(|bin| bin.starts_with(BOX_PROGRAM_ROOT) || bin.starts_with(IMAGE_PROGRAM_ROOT)),
            "{id} command must launch from {BOX_PROGRAM_ROOT} or {IMAGE_PROGRAM_ROOT}: {:?}",
            program.command
        );
        ensure!(
            program.command.iter().all(|arg| !arg.contains("API_KEY") && !arg.contains("sk-")),
            "{id} command must never carry keys in argv: {:?}",
            program.command
        );
        ensure!(program.allows_proxy_request("POST", primary_path), "{id} must allow POST {primary_path}");
        for forbidden in [
            ("GET", "/v1/files"),
            ("POST", "/v1/files"),
            ("POST", "/v1/search"),
            ("POST", "/v1/web_search"),
            ("DELETE", primary_path),
            ("GET", "/"),
        ] {
            ensure!(
                !program.allows_proxy_request(forbidden.0, forbidden.1),
                "{id} must refuse {} {}",
                forbidden.0,
                forbidden.1
            );
        }
    }

    // Grok Build also permits OpenAI-compatible chat completions through the broker.
    ensure!(BoxedAgent::GrokBuild.program().allows_proxy_request("POST", "/v1/chat/completions"));
    // Mirror and Codex stay narrowed to their single inference endpoint.
    ensure!(!BoxedAgent::Mirror.program().allows_proxy_request("POST", "/v1/responses"));
    ensure!(!BoxedAgent::Codex.program().allows_proxy_request("POST", "/v1/chat/completions"));

    // Mirror and Grok Build claim and settle cleanly through the journal lifecycle.
    let mut session = Session::new("mirror-grok")?;
    for (agent, model) in [("mirror", "Beam-501B-A23B"), ("grok-build", "grok-4")] {
        let mut job = session.job();
        job.agent = agent.to_owned();
        job.model = model.to_owned();
        ensure!(claim(&mut session.db, RUN, &job)?.is_ok(), "{agent} claim failed");
        settle(
            &mut session.db,
            RUN,
            agent,
            &Outcome { answer: Answer { said: format!("{agent} done"), fault: None }, changes: None },
        )?;
        let seen = view(&session.db, RUN)?.context("outside_agents row")?;
        ensure!(
            (seen.agent.as_str(), seen.model.as_str(), seen.state) == (agent, model, State::Finished),
            "{seen:?}"
        );
    }
    Ok(())
}

/// Unknown outside agents fail closed before claiming a row or touching Docker.
#[tokio::test]
async fn an_unknown_outside_agent_is_refused_before_any_box_or_claim() -> Result<()> {
    let mut session = Session::new("unknown-agent")?;
    let package = session.dir.join("package");
    session.db.execute("INSERT OR REPLACE INTO binding VALUES(1,?)", [package.to_str().context("utf8")?])?;
    let (journal, _writer) = Journal::start(
        crate::journal::open(&session.dir)?,
        &session.dir,
        crate::journal_actor::CommitHints::default(),
    )?;
    for bogus in ["", "grok", "claude", "codex-evil", "../codex"] {
        let refusal = BoxedAgent::parse(bogus).err().with_context(|| format!("expected refusal for {bogus:?}"))?;
        ensure!(refusal.fault == BoxFault::SessionRefused, "{refusal}");

        let mut job = session.job();
        job.agent = bogus.to_owned();
        ensure!(claim(&mut session.db, RUN, &job)?.is_err(), "claim accepted {bogus:?}");

        let reply = step(
            &journal,
            json!({"step": "start", "agent": bogus, "model": "m", "task": "t", "plan": "p", "contents": "c"}),
        )
        .await?;
        ensure!(reply["result"] == "refused", "{bogus:?}: {reply}");
    }
    ensure!(view(&session.db, RUN)?.is_none(), "no row may be written for unknown agents");
    ensure!(!session.dir.join(FOLDER).exists(), "no agent folder may be created for unknown agents");
    Ok(())
}
