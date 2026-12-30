//! The person's one more folder: who gives it, which folders are never given, and what stays shut.

use super::*;
use crate::protocol::{Command, Request};
use crate::tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRegistry, ToolSurface};
use serde_json::{Value, json};
use std::fs;
use std::os::unix::fs::symlink;
use std::sync::atomic::{AtomicUsize, Ordering};

/// A folder of this test alone. `/tmp` has no hidden part in its name, as a build's own may have.
struct Room(PathBuf);

impl Room {
    fn new() -> Result<Self> {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let name = format!(
            "extra-folder-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        );
        let path = Path::new("/tmp").canonicalize()?.join(name);
        fs::create_dir(&path)?;
        Ok(Self(path))
    }

    fn folder(&self, name: &str) -> Result<PathBuf> {
        let path = self.0.join(name);
        fs::create_dir_all(&path)?;
        Ok(path)
    }
}

impl Drop for Room {
    fn drop(&mut self) {
        drop(fs::remove_dir_all(&self.0));
    }
}

const fn on_disk(_: &File) -> std::io::Result<bool> {
    Ok(true)
}

fn around(home: &Path, closed: &[(FolderFault, PathBuf)]) -> Around {
    Around {
        home: Some(home.to_owned()),
        closed: closed.to_vec(),
        local: on_disk,
    }
}

fn verdict(path: &Path, around: &Around) -> Option<FolderFault> {
    place::resolved(&path.to_string_lossy(), around).err()
}

#[test]
fn a_folder_is_judged_by_what_it_is_in_and_what_it_holds() -> Result<()> {
    let room = Room::new()?;
    let home = room.folder("home")?;
    let closed = [
        (FolderFault::SynthCode, room.folder("home/state/own")?),
        (FolderFault::Credentials, room.folder("home/vault/keys")?),
        (FolderFault::Credentials, room.0.join("home/later/token")),
        (FolderFault::Project, room.folder("home/project")?),
    ];
    let around = around(&home, &closed);
    let refused =
        |name: &str| -> Result<Option<FolderFault>> { Ok(verdict(&room.folder(name)?, &around)) };

    assert_eq!(refused("home/data")?, None);
    assert_eq!(
        verdict(Path::new("/"), &around),
        Some(FolderFault::HoldsHome)
    );
    assert_eq!(verdict(&home, &around), Some(FolderFault::HoldsHome));
    assert_eq!(verdict(&room.0, &around), Some(FolderFault::HoldsHome));
    // Inside a closed place, the place itself, and a folder that holds one.
    assert_eq!(
        refused("home/state/own/deeper")?,
        Some(FolderFault::SynthCode)
    );
    assert_eq!(refused("home/state/own")?, Some(FolderFault::SynthCode));
    assert_eq!(refused("home/state")?, Some(FolderFault::SynthCode));
    assert_eq!(refused("home/vault")?, Some(FolderFault::Credentials));
    // A place that does not exist yet still counts for the folder it would be in.
    assert_eq!(refused("home/later")?, Some(FolderFault::Credentials));
    assert_eq!(refused("home/project/docs")?, Some(FolderFault::Project));
    // By name alone, wherever they are.
    assert_eq!(refused("home/copy/.aws")?, Some(FolderFault::Credentials));
    assert_eq!(refused("home/copy")?, Some(FolderFault::Credentials));
    assert_eq!(
        refused("home/old/.config/gh")?,
        Some(FolderFault::Credentials)
    );
    assert_eq!(refused("home/old/.config")?, Some(FolderFault::Credentials));
    assert_eq!(refused("home/.tools/data")?, Some(FolderFault::Hidden));
    Ok(())
}

#[test]
fn what_is_no_plain_folder_of_this_computer_is_refused() -> Result<()> {
    let room = Room::new()?;
    let mut around = around(&room.folder("home")?, &[]);
    let data = room.folder("data")?;
    fs::write(data.join("file"), "x")?;
    assert_eq!(
        verdict(Path::new("data"), &around),
        Some(FolderFault::NotAbsolute)
    );
    assert_eq!(
        verdict(&room.0.join("nothing"), &around),
        Some(FolderFault::Missing)
    );
    assert_eq!(
        verdict(&data.join("file"), &around),
        Some(FolderFault::NotAFolder)
    );
    assert_eq!(
        verdict(&room.folder("a\nb")?, &around),
        Some(FolderFault::Name)
    );
    around.local = |_| Ok(false);
    assert_eq!(verdict(&data, &around), Some(FolderFault::Network));
    // The real check, on a local disk.
    around.local = Around::here(None)?.local;
    assert_eq!(verdict(&data, &around), None);
    // SAFETY: the structure is plain numbers, for which zero is valid.
    let mut facts: libc::statfs = unsafe { std::mem::zeroed() };
    #[cfg(not(target_os = "macos"))]
    {
        assert!(place::on_this_computer(&facts));
        facts.f_type = 0x6969;
    }
    #[cfg(target_os = "macos")]
    {
        facts.f_flags = !libc::MNT_LOCAL.cast_unsigned();
    }
    assert!(!place::on_this_computer(&facts));
    Ok(())
}

#[test]
fn another_spelling_of_a_closed_place_is_that_place() -> Result<()> {
    let room = Room::new()?;
    let home = room.folder("home")?;
    let closed = room.folder("home/Caf\u{e9} Vault")?;
    let around = around(&home, &[(FolderFault::Credentials, closed.clone())]);
    symlink(&closed, home.join("innocent"))?;
    assert_eq!(
        verdict(&home.join("innocent"), &around),
        Some(FolderFault::Credentials)
    );
    // This disk may ignore letter case and unicode forms, as the usual Mac disk does.
    for other in ["home/caf\u{e9} vault", "home/Cafe\u{301} Vault"] {
        let other = room.0.join(other);
        if other.exists() {
            assert_eq!(
                verdict(&other, &around),
                Some(FolderFault::Credentials),
                "{other:?}"
            );
        }
    }
    Ok(())
}

const RUN: &str = "extra-folder-run";

struct Desk {
    room: Room,
    db: Connection,
}

impl Desk {
    fn new() -> Result<Self> {
        let room = Room::new()?;
        let mut db = crate::journal::open(&room.folder("state")?)?;
        crate::journal::apply(&mut db, request(RUN, Command::Start))?;
        Ok(Self { room, db })
    }

    fn send(&mut self, command: Command) -> Result<Value> {
        crate::journal::apply(&mut self.db, request(RUN, command))
    }

    fn give(&mut self, name: &str) -> Result<PathBuf> {
        let folder = self.room.folder(name)?;
        self.send(Command::FolderAdd {
            path: folder.to_string_lossy().into_owned(),
        })?;
        Ok(folder)
    }

    /// One tool call of ACTOR; CALL keeps the effects apart.
    fn call(
        &mut self,
        call: &str,
        actor: &str,
        tool: &str,
        arguments: &Value,
    ) -> Result<ToolDispatch> {
        let arguments = arguments.to_string();
        let tx = self.db.transaction()?;
        let step = StepContext {
            run: RUN,
            identity: call,
            step: 0,
            turn: "turn-1",
            actor,
            cause: 1,
        };
        let call = ToolCall {
            call_id: "c1",
            name: tool,
            arguments: &arguments,
        };
        let dispatched = ToolRegistry::new(ToolSurface::Workspace).dispatch(&tx, &step, &call)?;
        tx.commit()?;
        Ok(dispatched)
    }

    fn create(&mut self, call: &str, path: &Path) -> Result<ToolDispatch> {
        self.call(
            call,
            "core",
            "create_file",
            &json!({"path": path, "content": "new\n"}),
        )
    }

    /// The person approves the card and it is delivered.
    fn deliver(&mut self, dispatched: &ToolDispatch) -> Result<Value> {
        let ToolDispatch::AwaitingApproval { effect_id, digest } = dispatched else {
            anyhow::bail!("no card: {dispatched:?}");
        };
        self.send(Command::Approve {
            effect: effect_id.clone(),
            digest: digest.clone(),
            scope: crate::approval_grants::ApprovalScope::Once,
        })?;
        self.send(Command::Execute {
            effect: effect_id.clone(),
        })
    }

    fn payloads(&self, kind: &str) -> Result<Vec<Value>> {
        let mut rows = self
            .db
            .prepare("SELECT payload FROM events WHERE run=? AND kind=? ORDER BY seq")?;
        let rows = rows.query_map([RUN, kind], |row| row.get::<_, String>(0))?;
        rows.map(|row| Ok(serde_json::from_str(&row?)?)).collect()
    }
}

fn request(run: &str, command: Command) -> Request {
    Request {
        version: 1,
        viewer: None,
        run: run.to_owned(),
        command,
    }
}

fn refused(dispatched: &ToolDispatch) -> bool {
    matches!(
        dispatched,
        ToolDispatch::RefusedWith { .. } | ToolDispatch::Refused { .. }
    )
}

#[test]
fn core_writes_in_the_folder_only_while_the_person_gives_it() -> Result<()> {
    let mut desk = Desk::new()?;
    let folder = desk.room.folder("data")?;
    let file = folder.join("sub/one.txt");
    let before = desk.create("before", &file)?;
    let ToolDispatch::RefusedWith { refusal, .. } = &before else {
        anyhow::bail!("not refused: {before:?}")
    };
    assert!(
        refusal.cause.contains(&*file.to_string_lossy()),
        "{}",
        refusal.cause
    );

    desk.give("data")?;
    let card = desk.create("one", &file)?;
    desk.deliver(&card)?;
    assert_eq!(fs::read_to_string(&file)?, "new\n");
    let sha = crate::file_restore::sha256_hex("new\n");
    let replace = json!({"path": file, "content": "newer\n", "before": sha, "rewrite": null});
    let card = desk.call("two", "core", "replace_file", &replace)?;
    desk.deliver(&card)?;
    assert_eq!(fs::read_to_string(&file)?, "newer\n");

    // A card from before the removal does not write after it.
    let waiting = desk.create("three", &folder.join("three.txt"))?;
    desk.send(Command::FolderRemove)?;
    let late = desk.deliver(&waiting);
    assert!(!folder.join("three.txt").exists(), "{late:?}");
    assert!(refused(&desk.create("four", &folder.join("four.txt"))?));
    assert_eq!(desk.payloads(GRANTED)?, [json!({"path": folder})]);
    assert_eq!(desk.payloads(REMOVED)?[0]["reason"], "owner");
    Ok(())
}

#[test]
fn no_agent_but_core_has_the_folder_and_no_tool_gives_it() -> Result<()> {
    let mut desk = Desk::new()?;
    let folder = desk.give("data")?;
    let arguments = json!({"path": folder.join("a.txt"), "content": "x"});
    for actor in ["scout", "advisor"] {
        assert!(
            !matches!(
                desk.call(actor, actor, "create_file", &arguments),
                Ok(ToolDispatch::AwaitingApproval { .. })
            ),
            "{actor}"
        );
    }
    // The person's own edit, an automation and any other action name workspace files only.
    let edit = Command::Propose {
        cause: Some(1),
        action: files::Action::Create,
        before: None,
        effect: "owner-edit".into(),
        name: folder.join("b.txt").to_string_lossy().into_owned(),
        content: "x".into(),
    };
    assert!(desk.send(edit).is_err());
    let names = ToolRegistry::for_edition()
        .definitions()?
        .iter()
        .map(|tool| tool.name)
        .collect::<Vec<_>>();
    assert!(
        names.iter().all(|name| !name.contains("folder")),
        "{names:?}"
    );
    Ok(())
}

#[test]
fn one_folder_for_one_run_until_it_ends() -> Result<()> {
    let mut desk = Desk::new()?;
    let folder = desk.give("data")?;
    let other = desk.room.folder("other")?;
    assert!(
        desk.send(Command::FolderAdd {
            path: other.to_string_lossy().into_owned()
        })
        .is_err()
    );
    crate::journal::apply(&mut desk.db, request("another-run", Command::Start))?;
    assert!(current(&desk.db, "another-run")?.is_none());
    assert!(turn_line(&desk.db, RUN, 1)?.is_none());
    assert!(
        turn_line(&desk.db, RUN, 1000)?
            .context("line")?
            .contains(&*folder.to_string_lossy())
    );
    desk.send(serde_json::from_value(
        json!({"op": "end", "id": "end-1", "cancel": true}),
    )?)?;
    assert!(current(&desk.db, RUN)?.is_none());
    assert_eq!(desk.payloads(REMOVED)?[0]["reason"], "run_ended");
    Ok(())
}

#[test]
fn hidden_credential_and_climbing_names_stay_shut() -> Result<()> {
    let mut desk = Desk::new()?;
    let folder = desk.give("data")?;
    let outside = desk.room.folder("data-other")?;
    symlink(&outside, folder.join("way-out"))?;
    let names = [
        ".hidden",
        "sub/.git/config",
        ".env",
        "server.pem",
        "id_ed25519",
        "../data-other/x",
        "sub/../../x",
        "",
        "way-out/x",
    ];
    for (index, name) in names.iter().enumerate() {
        let card = desk.create(&format!("n{index}"), &folder.join(name))?;
        if !refused(&card) {
            // A link inside is found when the card is delivered, as in the project.
            assert_eq!(*name, "way-out/x");
            drop(desk.deliver(&card));
        }
    }
    assert!(refused(&desk.create("beside", &outside.join("x"))?));
    assert_eq!(fs::read_dir(&outside)?.count(), 0);
    Ok(())
}

#[test]
fn a_folder_exchanged_after_the_permission_is_not_the_folder() -> Result<()> {
    let mut desk = Desk::new()?;
    let folder = desk.give("data")?;
    let target = desk.room.folder("elsewhere")?;
    let moved = desk.room.0.join("moved");
    let fault = |desk: &Desk| -> Result<Option<&'static str>> {
        Ok(view(&desk.db, RUN)?.context("view")?.fault)
    };
    assert_eq!(fault(&desk)?, None);

    let card = desk.create("one", &folder.join("one.txt"))?;
    fs::rename(&folder, &moved)?;
    assert_eq!(fault(&desk)?, Some("folder_exists"));
    symlink(&target, &folder)?;
    assert_eq!(fault(&desk)?, Some("folder_unchanged"));
    drop(desk.deliver(&card));
    // A link to the same folder at its new place is a change too: the new place was not judged.
    fs::remove_file(&folder)?;
    symlink(&moved, &folder)?;
    assert_eq!(fault(&desk)?, Some("folder_unchanged"));
    let card = desk.create("two", &folder.join("two.txt"))?;
    drop(desk.deliver(&card));
    // Another folder with the same name.
    fs::remove_file(&folder)?;
    fs::create_dir(&folder)?;
    assert_eq!(fault(&desk)?, Some("folder_unchanged"));
    let card = desk.create("three", &folder.join("three.txt"))?;
    drop(desk.deliver(&card));
    for place in [&target, &moved, &folder] {
        assert_eq!(fs::read_dir(place)?.count(), 0, "{place:?}");
    }
    // The first folder, back at its place, is the folder.
    fs::remove_dir(&folder)?;
    fs::rename(&moved, &folder)?;
    assert_eq!(fault(&desk)?, None);
    // A credential folder that comes to lie in it closes it.
    fs::create_dir(folder.join(".aws"))?;
    assert_eq!(fault(&desk)?, Some("folder_without_credentials"));
    Ok(())
}

#[test]
fn another_spelling_names_the_real_file() -> Result<()> {
    let mut desk = Desk::new()?;
    let folder = desk.give("Caf\u{e9} Data")?;
    let real = view(&desk.db, RUN)?.context("view")?.folder.path;
    symlink(&folder, desk.room.0.join("short"))?;
    let owned = current(&desk.db, RUN)?.context("folder")?;
    let expected = real.join("a.txt").to_string_lossy().into_owned();
    let named = |other: &str| owned.named(&desk.room.0.join(other).join("a.txt").to_string_lossy());
    assert_eq!(named("short"), Ok(expected.clone()));
    for other in ["caf\u{e9} data", "Cafe\u{301} Data"] {
        if desk.room.0.join(other).exists() {
            assert_eq!(named(other), Ok(expected.clone()), "{other}");
        }
    }
    Ok(())
}

#[test]
fn a_command_names_the_folder_in_its_card() -> Result<()> {
    let mut desk = Desk::new()?;
    let folder = desk.give("data")?;
    let owned = current(&desk.db, RUN)?;
    let card = |writes: Value, cwd: &Path, folder: Option<&ExtraFolder>| {
        let raw = json!({"argv": ["ls"], "command": null, "cwd": cwd, "timeout_seconds": 5, "writes": writes, "network": "off"});
        crate::command_run::validated(&raw.to_string(), folder)
    };
    let dot = Path::new(".");
    let made = card(
        json!([folder.join("out"), "build"]),
        &folder,
        owned.as_ref(),
    )
    .map_err(|r| anyhow::anyhow!(r.cause))?;
    assert_eq!(
        made.writes,
        [
            folder.join("out").to_string_lossy().into_owned(),
            "build".to_owned()
        ]
    );
    assert_eq!(made.cwd, folder.to_string_lossy());
    for writes in [
        json!([folder]),
        json!([folder.join(".git")]),
        json!([folder.join(".env")]),
        json!([desk.room.0.join("x")]),
        json!([folder.join("../x")]),
    ] {
        assert!(
            card(writes.clone(), dot, owned.as_ref()).is_err(),
            "{writes}"
        );
    }
    assert!(card(json!([]), &desk.room.0, owned.as_ref()).is_err());
    // An automation has no folder.
    assert!(card(json!([folder.join("out")]), dot, None).is_err());
    assert!(card(json!([]), &folder, None).is_err());
    Ok(())
}

#[test]
fn a_refused_call_shows_the_folder_it_named_and_no_other_words() {
    let shown = |arguments: Value| needed(&arguments.to_string());
    assert_eq!(
        shown(json!({"path": "/data/set/a.txt", "content": "/other/x"})).as_deref(),
        Some("/data/set")
    );
    assert_eq!(
        shown(json!({"cwd": ".", "writes": ["out", "/data/run/one"]})).as_deref(),
        Some("/data/run")
    );
    assert_eq!(
        shown(json!({"cwd": "/data/run", "writes": []})).as_deref(),
        Some("/data/run")
    );
    let _cwd = crate::step_loop::tests::CWD.lock().unwrap_or_else(std::sync::PoisonError::into_inner);
    let inside = std::env::current_dir()
        .map(|here| here.join("src/a.txt"))
        .ok();
    for arguments in [
        json!({"path": "../a.txt"}),
        json!({"path": "/data/\u{202e}txt/a"}),
        json!({"path": "/data/../etc/a"}),
        json!({"path": inside}),
        json!({"cwd": "."}),
    ] {
        assert_eq!(shown(arguments.clone()), None, "{arguments}");
    }
}

#[test]
fn absolute_workspace_writes_use_the_relative_landing() -> Result<()> {
    let db = Connection::open_in_memory()?;
    let _cwd = crate::step_loop::tests::CWD.lock().unwrap_or_else(std::sync::PoisonError::into_inner);
    let root = std::env::current_dir()?;
    let path = |name: &str| root.join(name).to_string_lossy().into_owned();
    for actor in ["core", "side"] {
        for name in ["calculator.py", "new folder/new.py"] {
            assert_eq!(target(&db, "run", actor, &path(name))?.ok().as_deref(), Some(name));
            assert_eq!(target(&db, "run", actor, name)?.ok().as_deref(), Some(name));
        }
        for name in ["", "../outside", "nested/../../escape", "folder/"] {
            assert!(target(&db, "run", actor, &path(name))?.is_err());
        }
    }
    let sibling = format!("{}-other/calculator.py", root.display());
    assert!(target(&db, "run", "side", &sibling)?.is_err());
    let hidden = target(&db, "run", "core", &path(".git/config"))?.ok().context("relative target")?;
    assert!(Landing::new(&hidden, None).open(false).is_err());
    Ok(())
}
