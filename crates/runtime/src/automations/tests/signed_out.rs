//! An automation that is due while no account is signed in: it waits in words, and it runs after the sign-in.
use super::*;
use crate::accounts::{self, Accounts, SIGN_IN_REQUIRED, Standing};
use crate::advice::jobs::Claim;
use crate::journal_actor::CommitHints;
use crate::step_loop::StepJournal;
use crate::wakes::ticker;

pub(super) const SYNTH: &str = "inkling-2-mini";
const CHATGPT: &str = "chatgpt-subscription";
const MORPH: &str = "morph-subscription";

/// Claiming reserves a provider turn, which needs `SYNTH_CODE_PROVIDER_PYTHON`.
pub(super) fn in_child(name: &str) -> Result<bool> {
    if std::env::var_os("SYNTH_CODE_PROVIDER_PYTHON").is_some() {
        return Ok(false);
    }
    let test = format!("automations::tests::{name}");
    let output = std::process::Command::new(std::env::current_exe()?)
        .args(["--exact", &test])
        .env("SYNTH_CODE_PROVIDER_PYTHON", std::env::current_exe()?)
        // Other tests move this process into folders that they remove afterwards.
        .current_dir(std::env::temp_dir())
        .output()?;
    let stdout = String::from_utf8_lossy(&output.stdout);
    anyhow::ensure!(output.status.success() && stdout.contains("1 passed"), "{test}: {stdout}{}", String::from_utf8_lossy(&output.stderr));
    Ok(true)
}

pub(super) fn nobody() -> Standing {
    Standing::without(false, &[SYNTH, CHATGPT, MORPH])
}

/// The words of the run about its model service: `(kind, reason)`, oldest first.
async fn said(journal: &crate::Journal) -> Result<Vec<(String, String)>> {
    journal.transact(|db| {
        Ok(db.prepare("SELECT kind,json_extract(payload,'$.reason') FROM events WHERE run=? AND kind GLOB 'provider.*' ORDER BY seq")?
            .query_map([RUN], |row| Ok((row.get(0)?, row.get(1)?)))?.collect::<rusqlite::Result<_>>()?)
    }).await
}

async fn started(journal: &crate::Journal, at: i64, accounts: &impl Accounts) -> Result<Option<String>> {
    Ok(match ticker::pass_with(journal, at, accounts).await?.claim {
        Some(Claim::Dispatch { id, .. }) => Some(id),
        Some(_) => bail!("expected a dispatched claim or none"),
        None => None,
    })
}

#[test]
fn a_due_automation_waits_for_the_sign_in_and_then_runs_once() -> Result<()> {
    if in_child("signed_out::a_due_automation_waits_for_the_sign_in_and_then_runs_once")? {
        return Ok(());
    }
    tokio::runtime::Builder::new_current_thread().enable_all().build()?.block_on(async {
        let mut fixture = fixture("signed-out")?;
        let mut definition = nine("run_once");
        definition["then"] = wake("core");
        fixture.deploy("morning", &definition, BEFORE_NINE)?;
        let journal = || -> Result<_> {
            Ok(crate::Journal::start(crate::journal::open(&fixture.dir)?, &fixture.dir, CommitHints::default())?.0)
        };
        let waiting = journal()?;
        // Due, and a day later due again: one wake waits, nothing was tried, and the person reads why once.
        for at in [NINE, NINE + 5_000, NINE + DAY, NINE + DAY + 5_000] {
            let pass = ticker::pass_with(&waiting, at, &nobody()).await?;
            assert!(pass.claim.is_none(), "a turn started without an account");
            assert!(pass.wakes.next_due_ms.is_some_and(|due| due <= at + 5_000), "nobody looks for the sign-in");
        }
        let held = [("provider.paused".to_owned(), SIGN_IN_REQUIRED.to_owned())];
        assert_eq!(said(&waiting).await?, held);
        let queued: Vec<String> = waiting.transact(|db| {
            Ok(db.prepare("SELECT e.kind||' '||coalesce(json_extract(e.payload,'$.key'),'')||' '||q.target||' '||q.status FROM input_queue q
                           JOIN events e ON e.run=q.run AND e.seq=q.message_seq WHERE q.run=? ORDER BY q.rowid")?
                .query_map([RUN], |row| row.get(0))?.collect::<rusqlite::Result<_>>()?)
        }).await?;
        let own: Vec<&String> = queued.iter().filter(|row| row.contains("automation:") && row.ends_with("queued")).collect();
        assert_eq!(own.len(), 1, "{queued:?}");
        drop(waiting);

        // The wait outlives the runtime. An account of another service does not run a turn of this one.
        let journal = journal()?;
        assert_eq!(started(&journal, NINE + DAY + 10_000, &nobody()).await?, None);
        assert_eq!(started(&journal, NINE + DAY + 15_000, &Standing::without(true, &[SYNTH])).await?, None);
        assert_eq!(said(&journal).await?, held);

        let turn = started(&journal, NINE + DAY + 20_000, &Standing::everywhere()).await?;
        assert!(turn.is_some(), "the automation was lost");
        assert_eq!(said(&journal).await?.last(), Some(&("provider.resumed".to_owned(), "signed_in".to_owned())));
        // The side agents' own wakes go too. Core gets one turn for the two days.
        while started(&journal, NINE + DAY + 25_000, &Standing::everywhere()).await?.is_some() {}
        let core: Vec<String> = journal.transact(|db| {
            Ok(db.prepare("SELECT q.status FROM input_queue q JOIN events e ON e.run=q.run AND e.seq=q.message_seq
                           WHERE q.run=? AND q.target='core' AND json_extract(e.payload,'$.key') GLOB 'automation:*' ORDER BY q.rowid")?
                .query_map([RUN], |row| row.get(0))?.collect::<rusqlite::Result<_>>()?)
        }).await?;
        assert_eq!(core, ["not_delivered", "admitted"]);
        Ok(())
    })
}

/// Every start of the runtime's own: a side agent's wake, a machine's step and a message that waited over a restart.
#[test]
fn nothing_else_starts_without_an_account() -> Result<()> {
    if in_child("signed_out::nothing_else_starts_without_an_account")? {
        return Ok(());
    }
    let mut fixture = fixture("signed-out-others")?;
    let mut side = nine("run_once");
    side["then"] = wake("manager");
    fixture.deploy("review", &side, BEFORE_NINE)?;
    fixture.pass(NINE)?;
    assert_eq!(fixture.wakes("manager")?, 1);
    fixture.restart()?;
    assert_eq!(accounts::settle(&mut fixture.db, &nobody())?, accounts::Gate::Held { claim: false });
    assert_eq!(accounts::settle(&mut fixture.db, &Standing::without(true, &[SYNTH]))?, accounts::Gate::Held { claim: true });
    assert_eq!(accounts::settle(&mut fixture.db, &Standing::everywhere())?, accounts::Gate::Open);

    // A used allowance is the owner's to end: a sign-in does not resume it.
    fixture.db.execute("INSERT INTO provider_pauses VALUES(?1,?2,1)", params![RUN, SYNTH])?;
    assert_eq!(accounts::settle(&mut fixture.db, &nobody())?, accounts::Gate::Held { claim: false });
    assert_eq!(accounts::settle(&mut fixture.db, &Standing::everywhere())?, accounts::Gate::Open);
    let paused: i64 = fixture.db.query_row("SELECT count(*) FROM provider_pauses WHERE run=?", [RUN], |row| row.get(0))?;
    assert_eq!(paused, 1);
    Ok(())
}

/// A run whose Core runs on `core` and whose side agents run on `side`, with a due wake for each `(id, role)`.
pub(super) fn due(label: &str, core: &str, side: &str, wakes: &[(&str, &str)]) -> Result<Fixture> {
    let mut fixture = fixture(label)?;
    let profile = json!({"protocol": 1, "core": core, "side": side, "wake": "manual", "subagents": "on"}).to_string();
    fixture.db.execute("UPDATE profiles SET config=? WHERE run=?", params![profile, RUN])?;
    for (id, role) in wakes {
        let mut definition = nine("run_once");
        definition["then"] = wake(role);
        fixture.deploy(id, &definition, BEFORE_NINE)?;
    }
    Ok(fixture)
}

pub(super) fn journal(fixture: &Fixture) -> Result<crate::Journal> {
    Ok(crate::Journal::start(crate::journal::open(&fixture.dir)?, &fixture.dir, CommitHints::default())?.0)
}

/// Start everything that may start. A wake that is blocked instead fails the test.
pub(super) async fn start_all(journal: &crate::Journal, at: i64, accounts: &impl Accounts) -> Result<()> {
    while started(journal, at, accounts).await?.is_some() {}
    Ok(())
}

/// `(role, provider)` of each turn that started, oldest first.
pub(super) async fn turns(journal: &crate::Journal) -> Result<Vec<(String, String)>> {
    rows(journal, "SELECT json_extract(payload,'$.role'),json_extract(payload,'$.provider') FROM events
                   WHERE run=? AND kind='turn.reserved' ORDER BY seq").await
}

/// `(kind, provider)` of each pause and resume, oldest first.
async fn pauses(journal: &crate::Journal) -> Result<Vec<(String, String)>> {
    rows(journal, "SELECT kind,json_extract(payload,'$.provider') FROM events
                   WHERE run=? AND kind GLOB 'provider.*' ORDER BY seq").await
}

pub(super) async fn rows(journal: &crate::Journal, sql: &'static str) -> Result<Vec<(String, String)>> {
    journal.transact(move |db| {
        Ok(db.prepare(sql)?.query_map([RUN], |row| Ok((row.get(0)?, row.get(1)?)))?.collect::<rusqlite::Result<_>>()?)
    }).await
}

pub(super) fn of(turns: &[(String, String)], role: &str) -> Vec<String> {
    turns.iter().filter(|(known, _)| known == role).map(|(_, provider)| provider.clone()).collect()
}

#[test]
fn a_turn_waits_for_its_own_account_while_the_others_go_on() -> Result<()> {
    if in_child("signed_out::a_turn_waits_for_its_own_account_while_the_others_go_on")? {
        return Ok(());
    }
    tokio::runtime::Builder::new_current_thread().enable_all().build()?.block_on(async {
        for (own, other) in [(SYNTH, CHATGPT), (CHATGPT, MORPH), (MORPH, SYNTH)] {
            let fixture = due(&format!("own-{own}"), own, other, &[("morning", "core"), ("review", "manager")])?;
            let waiting = journal(&fixture)?;
            let out = Standing::without(true, &[own]);
            for at in [NINE, NINE + 5_000, NINE + 10_000] {
                start_all(&waiting, at, &out).await?;
            }
            let before = turns(&waiting).await?;
            assert_eq!(of(&before, "core"), Vec::<String>::new(), "{own}: a turn started without its account");
            assert_eq!(of(&before, "manager"), [other], "{own}: the other account did not go on");
            assert_eq!(pauses(&waiting).await?, [("provider.paused".to_owned(), own.to_owned())]);
            assert_eq!(said(&waiting).await?, [("provider.paused".to_owned(), SIGN_IN_REQUIRED.to_owned())]);
            drop(waiting);

            // The wait outlives the runtime, and the sign-in starts the turn on the account that it waited for.
            let journal = journal(&fixture)?;
            start_all(&journal, NINE + 15_000, &out).await?;
            assert_eq!(turns(&journal).await?, before, "{own}: a restart started it");
            for at in [NINE + 20_000, NINE + 25_000] {
                start_all(&journal, at, &Standing::everywhere()).await?;
            }
            let after = turns(&journal).await?;
            assert_eq!(of(&after, "core"), [own], "{own}: not once, or on another account");
            assert_eq!(of(&after, "manager"), [other]);
            let named = ["provider.paused", "provider.resumed"].map(|kind| (kind.to_owned(), own.to_owned()));
            assert_eq!(pauses(&journal).await?, named);
        }
        Ok(())
    })
}

#[test]
fn two_waiting_turns_make_one_pause_and_each_starts_once() -> Result<()> {
    if in_child("signed_out::two_waiting_turns_make_one_pause_and_each_starts_once")? {
        return Ok(());
    }
    tokio::runtime::Builder::new_current_thread().enable_all().build()?.block_on(async {
        let fixture = due("own-two", MORPH, MORPH, &[("morning", "core"), ("review", "manager")])?;
        let waiting = journal(&fixture)?;
        let out = Standing::without(true, &[MORPH]);
        start_all(&waiting, NINE, &out).await?;
        start_all(&waiting, NINE + 5_000, &out).await?;
        assert!(turns(&waiting).await?.is_empty(), "a turn started without its account");
        assert_eq!(pauses(&waiting).await?, [("provider.paused".to_owned(), MORPH.to_owned())]);
        start_all(&waiting, NINE + 10_000, &Standing::everywhere()).await?;
        drop(waiting);

        let journal = journal(&fixture)?;
        start_all(&journal, NINE + 15_000, &Standing::everywhere()).await?;
        let after = turns(&journal).await?;
        assert_eq!((of(&after, "core"), of(&after, "manager")), (vec![MORPH.to_owned()], vec![MORPH.to_owned()]));
        assert_eq!(pauses(&journal).await?.len(), 2, "one pause and one resume");
        Ok(())
    })
}

/// A used allowance is the owner's to end. A sign-out neither renames that pause, nor does the sign-in end it.
#[test]
fn a_turn_paused_for_another_reason_keeps_that_reason() -> Result<()> {
    let mut fixture = due("own-reason", CHATGPT, SYNTH, &[("morning", "core")])?;
    fixture.pass(NINE)?;
    let cause = fixture.cause;
    let tx = fixture.db.transaction()?;
    let paused = json!({"provider": CHATGPT, "reason": "usage_limit_exceeded"});
    let seq = crate::journal::append_test_fact(&tx, RUN, "provider.paused", cause, paused)?;
    tx.execute("INSERT INTO provider_pauses VALUES(?,?,?)", params![RUN, CHATGPT, seq])?;
    tx.commit()?;
    for standing in [Standing::without(true, &[CHATGPT]), Standing::everywhere()] {
        accounts::settle(&mut fixture.db, &standing)?;
        let kept: i64 = fixture.db.query_row(
            "SELECT seq FROM provider_pauses WHERE run=? AND provider=?", params![RUN, CHATGPT], |row| row.get(0),
        )?;
        assert_eq!(kept, seq);
        let facts: i64 = fixture.db.query_row(
            "SELECT count(*) FROM events WHERE run=? AND kind GLOB 'provider.*'", [RUN], |row| row.get(0),
        )?;
        assert_eq!(facts, 1, "{standing:?}");
    }
    Ok(())
}

/// A machine's step is not blocked: a blocked one would wait for the owner after the sign-in.
#[test]
fn a_machines_step_keeps_its_place_until_the_sign_in() -> Result<()> {
    let mut fixture = due("own-step", MORPH, SYNTH, &[])?;
    fixture.db.execute(
        "INSERT INTO module_jobs VALUES(?,'machine-step','core',?,'p1','ready')", params![RUN, fixture.cause],
    )?;
    let standing = Standing::without(true, &[MORPH]);
    assert_eq!(accounts::settle(&mut fixture.db, &standing)?, accounts::Gate::Held { claim: true });
    assert!(crate::composition::claim(&mut fixture.db)?.is_none(), "the step was tried");
    let state: String = fixture.db.query_row("SELECT state FROM module_jobs WHERE run=?", [RUN], |row| row.get(0))?;
    assert_eq!(state, "ready");
    assert_eq!(accounts::settle(&mut fixture.db, &Standing::everywhere())?, accounts::Gate::Open);
    Ok(())
}

/// The adapter that dies before it answers.
struct NoAnswer;

impl Accounts for NoAnswer {
    async fn standing(&self) -> Result<Option<Standing>> {
        bail!("adapter_ended")
    }
}

#[test]
fn a_missing_answer_keeps_the_wait_and_asks_again() -> Result<()> {
    if in_child("signed_out::a_missing_answer_keeps_the_wait_and_asks_again")? {
        return Ok(());
    }
    tokio::runtime::Builder::new_current_thread().enable_all().build()?.block_on(async {
        let fixture = due("own-no-answer", CHATGPT, SYNTH, &[("morning", "core")])?;
        let journal = journal(&fixture)?;
        start_all(&journal, NINE, &Standing::without(true, &[CHATGPT])).await?;
        let at = NINE + 5_000;
        let pass = ticker::pass_with(&journal, at, &NoAnswer).await?;
        assert!(pass.claim.is_none());
        assert!(pass.wakes.next_due_ms.is_some_and(|due| due <= at + 5_000), "nobody asks again");
        start_all(&journal, NINE + 10_000, &Standing::everywhere()).await?;
        assert_eq!(of(&turns(&journal).await?, "core"), [CHATGPT]);
        Ok(())
    })
}

/// The thread moves to another account while its message waits, and later the first account comes back.
#[test]
fn a_wait_ends_when_nothing_waits_for_its_account() -> Result<()> {
    if in_child("signed_out::a_wait_ends_when_nothing_waits_for_its_account")? {
        return Ok(());
    }
    tokio::runtime::Builder::new_current_thread().enable_all().build()?.block_on(async {
        let fixture = due("own-moved", CHATGPT, SYNTH, &[("morning", "core")])?;
        let journal = journal(&fixture)?;
        let out = Standing::without(true, &[CHATGPT]);
        start_all(&journal, NINE, &out).await?;
        assert_eq!(pauses(&journal).await?.len(), 1);
        journal.transact(|db| {
            let profile = json!({"protocol": 1, "core": SYNTH, "side": SYNTH, "wake": "manual"}).to_string();
            Ok(db.execute("UPDATE profiles SET config=? WHERE run=?", params![profile, RUN])?)
        }).await?;
        start_all(&journal, NINE + 5_000, &out).await?;
        assert_eq!(of(&turns(&journal).await?, "core"), [SYNTH]);
        assert_eq!(said(&journal).await?.last(), Some(&("provider.resumed".to_owned(), "nothing_waits".to_owned())));
        // Another kind of pause has nothing to do with what waits.
        let kept = journal.transact(|db| {
            db.execute("INSERT INTO provider_pauses VALUES(?1,?2,1)", params![RUN, CHATGPT])?;
            accounts::settle(db, &Standing::everywhere())?;
            Ok(db.query_row("SELECT count(*) FROM provider_pauses WHERE run=?", [RUN], |row| row.get::<_, i64>(0))?)
        }).await?;
        assert_eq!(kept, 1);
        Ok(())
    })
}

/// A used allowance can take the place of a sign-in pause. The owner's resume ends it, and the wait for the account
/// that is still signed out is named again.
#[test]
fn a_limit_that_replaced_the_wait_gives_way_to_it_again() -> Result<()> {
    let mut fixture = due("own-limit", CHATGPT, SYNTH, &[("morning", "core")])?;
    fixture.pass(NINE)?;
    let out = Standing::without(true, &[CHATGPT]);
    accounts::settle(&mut fixture.db, &out)?;
    let limit = fixture.fact("provider.paused", json!({"provider": CHATGPT, "reason": "usage_limit_exceeded"}))?;
    fixture.db.execute("INSERT OR REPLACE INTO provider_pauses VALUES(?,?,?)", params![RUN, CHATGPT, limit])?;
    accounts::settle(&mut fixture.db, &out)?;
    crate::turn_settlement::resume_provider(&mut fixture.db, RUN, CHATGPT)?;
    assert_eq!(accounts::settle(&mut fixture.db, &out)?, accounts::Gate::Held { claim: true });
    let reason: String = fixture.db.query_row(
        "SELECT json_extract(e.payload,'$.reason') FROM provider_pauses p JOIN events e ON e.run=p.run AND e.seq=p.seq
         WHERE p.run=?", [RUN], |row| row.get(0),
    )?;
    assert_eq!(reason, SIGN_IN_REQUIRED);
    assert_eq!(accounts::settle(&mut fixture.db, &Standing::everywhere())?, accounts::Gate::Open);
    Ok(())
}
