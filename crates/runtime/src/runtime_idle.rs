//! A workspace runtime exits on its own once nothing needs it (SYN-6658).
//!
//! The client starts the runtime detached, so a turn, an effect or a launched script can finish
//! after the terminal closes. Before this module the runtime then served its workspace forever:
//! one process for every workspace ever opened. It now exits once no client has been connected for
//! [`RUNTIME_IDLE_EXIT_SECONDS`] and no work is in flight.
//!
//! In flight means a running or stopping job, an effect being applied, or a launched script whose
//! worker is still alive, or an automation the owner approved that has yet to act: it was
//! approved to run with every window closed, so it keeps the process it runs in. Standing side-agent wakes, monitors and pending approvals are journaled
//! and do not hold the process: the next client starts the runtime again and they resume. Finding
//! work in flight restarts the idle clock, so a wake that a finished script causes has a full
//! idle period to fire. A side agent's periodic (`cadence`) review is the exception: it holds the
//! process while it runs but does not restart the clock, so a side agent's own schedule cannot keep
//! a runtime with no client alive.

use std::{
    fs, io,
    path::{Path, PathBuf},
    sync::{
        OnceLock,
        atomic::{AtomicU64, AtomicUsize, Ordering},
    },
    time::{Duration, SystemTime, UNIX_EPOCH},
};

use anyhow::{Context, Result};
use engine_core::limits::{RUNTIME_IDLE_CHECK_SECONDS, RUNTIME_IDLE_EXIT_SECONDS};
use rusqlite::{Connection, OpenFlags};
use serde::Serialize;

use crate::turn_actor::JobPhase;

pub(crate) const CHECK_INTERVAL: Duration = Duration::from_secs(RUNTIME_IDLE_CHECK_SECONDS);
const IDLE_EXIT_MS: u64 = RUNTIME_IDLE_EXIT_SECONDS * 1_000;
const JOURNAL_READ_TIMEOUT: Duration = Duration::from_secs(1);
/// A launch writes `job.json` just before it starts its worker and records the worker's pid just
/// after. A root this young with no pid yet is a launch in progress.
const LAUNCH_PID_GRACE: Duration = Duration::from_secs(RUNTIME_IDLE_EXIT_SECONDS);
const SCRIPT_ROOTS: &str = "research-effects";

/// Work that keeps the runtime alive with no client connected.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Busy {
    TurnRunning,
    /// Only side-agent turns woken by their `cadence` wake are running.
    CadenceReview,
    EffectApplying,
    ScriptRunning,
    /// An outside agent works in its box, which ends with the runtime.
    OutsideAgentWorking,
    /// An active automation waits for its time or event.
    AutomationWaiting,
    /// The journal or a launch root could not be read; staying up is the safe answer.
    StateUnreadable,
}

impl Busy {
    /// Whether this work restarts the idle clock. A cadence review only holds the process.
    fn restarts_idle_clock(self) -> bool {
        !matches!(self, Self::CadenceReview)
    }
}

#[derive(Debug, Eq, PartialEq)]
pub(crate) enum Decision {
    Stay(Stay),
    Exit,
}

#[derive(Debug, Eq, PartialEq)]
pub(crate) enum Stay {
    ClientConnected,
    RecentlyActive,
    Busy,
}

/// Whether the runtime should exit now. `quiet_ms` is the time since a client last connected or
/// disconnected, or since work was last found in flight.
pub(crate) fn decide(clients: usize, quiet_ms: u64, busy: &[Busy]) -> Decision {
    if clients > 0 {
        Decision::Stay(Stay::ClientConnected)
    } else if !busy.is_empty() {
        Decision::Stay(Stay::Busy)
    } else if quiet_ms < IDLE_EXIT_MS {
        Decision::Stay(Stay::RecentlyActive)
    } else {
        Decision::Exit
    }
}

/// What a client sees in `describe`: enough to list the runtime and to decide whether stopping it
/// would interrupt work.
#[derive(Clone, Debug, Serialize)]
pub(crate) struct Lifecycle {
    pid: u32,
    started_ms: u64,
    clients: usize,
    idle_ms: u64,
    idle_exit_after_ms: u64,
    busy: Vec<Busy>,
}

pub(crate) struct Activity {
    directory: PathBuf,
    started_ms: u64,
    clients: AtomicUsize,
    last_ms: AtomicU64,
}

static ACTIVITY: OnceLock<Activity> = OnceLock::new();

/// Record the runtime's start. Called once, before the first client is served.
pub(crate) fn install(directory: &Path) -> Result<&'static Activity> {
    let now = now_ms();
    ACTIVITY
        .set(Activity {
            directory: directory.to_path_buf(),
            started_ms: now,
            clients: AtomicUsize::new(0),
            last_ms: AtomicU64::new(now),
        })
        .map_err(|_| anyhow::anyhow!("runtime_idle_installed_twice"))?;
    ACTIVITY.get().context("runtime_idle_not_installed")
}

impl Activity {
    /// The connection count changed to `count`. Only a real client leaving restarts the idle clock
    /// (`client`); a connection that only asked `describe` does not, or `synth-code runtimes` and
    /// every session start (which probes all runtimes for its notice) would keep idle runtimes
    /// alive. While any connection is open the runtime stays regardless.
    pub(crate) fn connections_changed(&self, count: usize, client: bool) {
        self.clients.store(count, Ordering::Relaxed);
        if client {
            self.touch();
        }
    }

    fn touch(&self) {
        self.last_ms.store(now_ms(), Ordering::Relaxed);
    }

    fn quiet_ms(&self) -> u64 {
        now_ms().saturating_sub(self.last_ms.load(Ordering::Relaxed))
    }

    /// Check once whether the runtime should exit. Work in flight is read on every check while no
    /// client is connected, so the idle period always starts after the last work seen.
    pub(crate) async fn exit_due(&self) -> bool {
        if self.clients.load(Ordering::Relaxed) > 0 {
            return false;
        }
        let busy = self.busy().await;
        self.observe(now_ms(), &busy) == Decision::Exit
    }

    /// Fold one check at `now_ms` into the idle clock: work in flight restarts it.
    fn observe(&self, now_ms: u64, busy: &[Busy]) -> Decision {
        if busy.iter().any(|work| work.restarts_idle_clock()) {
            self.last_ms.store(now_ms, Ordering::Relaxed);
        }
        let quiet = now_ms.saturating_sub(self.last_ms.load(Ordering::Relaxed));
        decide(self.clients.load(Ordering::Relaxed), quiet, busy)
    }

    async fn busy(&self) -> Vec<Busy> {
        let directory = self.directory.clone();
        match tokio::task::spawn_blocking(move || busy(&directory)).await {
            Ok(Ok(busy)) => busy,
            Ok(Err(error)) => {
                eprintln!("runtime_idle_state_unreadable: {error:#}");
                vec![Busy::StateUnreadable]
            }
            Err(error) => {
                eprintln!("runtime_idle_check_failed: {error}");
                vec![Busy::StateUnreadable]
            }
        }
    }

    async fn lifecycle(&self) -> Lifecycle {
        Lifecycle {
            pid: std::process::id(),
            started_ms: self.started_ms,
            // `describe` is asked over a connection of its own; report the others.
            clients: self.clients.load(Ordering::Relaxed).saturating_sub(1),
            idle_ms: self.quiet_ms(),
            idle_exit_after_ms: IDLE_EXIT_MS,
            busy: self.busy().await,
        }
    }
}

/// The lifecycle `describe` reports, or `None` before [`install`] (unit tests).
pub(crate) async fn lifecycle() -> Option<Lifecycle> {
    match ACTIVITY.get() {
        Some(activity) => Some(activity.lifecycle().await),
        None => None,
    }
}

/// Work in flight for the runtime whose private state is `directory`.
pub(crate) fn busy(directory: &Path) -> Result<Vec<Busy>> {
    let journal = Connection::open_with_flags(
        directory.join("journal.sqlite"),
        OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )
    .context("runtime_idle_journal_open")?;
    journal.busy_timeout(JOURNAL_READ_TIMEOUT)?;
    let mut busy = Vec::new();
    if any_phase(&journal, "jobs", &["running", "stopping"])? {
        busy.push(if only_cadence_reviews_running(&journal)? { Busy::CadenceReview } else { Busy::TurnRunning });
    }
    if any_phase(&journal, "effects", &["claimed", "dispatching"])? {
        busy.push(Busy::EffectApplying);
    }
    if script_running(&directory.join(SCRIPT_ROOTS), SystemTime::now())? {
        busy.push(Busy::ScriptRunning);
    }
    if crate::agent_box::agent_run::working() {
        busy.push(Busy::OutsideAgentWorking);
    }
    if automation_waiting(&journal)? {
        busy.push(Busy::AutomationWaiting);
    }
    Ok(busy)
}

/// A live view (`panel`) is only for a client that shows it, so it holds nothing.
fn automation_waiting(journal: &Connection) -> Result<bool> {
    use crate::automations::store;
    let tables: i64 = journal.query_row(
        "SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN ('automations_v1','run_state')",
        [],
        |row| row.get(0),
    )?;
    if tables < 2 {
        return Ok(false);
    }
    for key in store::active(journal)? {
        // One that cannot be read can never act, so it holds nothing either.
        if let Some(Ok(item)) = store::read(journal, &key)?
            && item.definition.kind() != crate::automations::model::Kind::Panel
        {
            return Ok(true);
        }
    }
    Ok(false)
}

/// Whether every running or stopping job is a side agent's turn woken by its `cadence` wake.
/// A journal without the turn and wake tables counts as ordinary work.
fn only_cadence_reviews_running(journal: &Connection) -> Result<bool> {
    let tables: i64 = journal.query_row(
        "SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN ('turns','input_queue','events')",
        [],
        |row| row.get(0),
    )?;
    if tables < 3 {
        return Ok(false);
    }
    Ok(journal.query_row(
        "SELECT NOT EXISTS(SELECT 1 FROM jobs j LEFT JOIN turns t ON t.run=j.run AND t.id=j.id
           WHERE j.phase IN (?3,?4)
             AND NOT (coalesce(t.role, 'core') != 'core' AND EXISTS(
               SELECT 1 FROM input_queue q JOIN events e ON e.run=q.run AND e.seq=q.message_seq
               WHERE q.run=j.run AND q.id=j.id AND e.kind=?1 AND json_extract(e.payload,'$.key')=?2)))",
        rusqlite::params![
            crate::wakes::WAKE_FIRED,
            crate::wakes::rearm::CADENCE_KEY,
            JobPhase::Running.as_str(),
            JobPhase::Stopping.as_str()
        ],
        |row| row.get(0),
    )?)
}

fn any_phase(journal: &Connection, table: &'static str, phases: &[&str]) -> Result<bool> {
    let exists: bool = journal.query_row(
        "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name=?1)",
        [table],
        |row| row.get(0),
    )?;
    if !exists {
        return Ok(false);
    }
    let placeholders = vec!["?"; phases.len()].join(",");
    // `table` comes from the fixed names above; only phase values are parameters.
    let sql = format!("SELECT EXISTS(SELECT 1 FROM {table} WHERE phase IN ({placeholders}))");
    Ok(journal.query_row(&sql, rusqlite::params_from_iter(phases), |row| row.get(0))?)
}

/// Whether any launched script under `roots` is still running: its root has `job.json` and no
/// `exit.json`, and its worker is alive (or the launch is too young to have recorded the worker).
fn script_running(roots: &Path, now: SystemTime) -> Result<bool> {
    let entries = match fs::read_dir(roots) {
        Ok(entries) => entries,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(false),
        Err(error) => return Err(error).context("runtime_idle_script_roots"),
    };
    for entry in entries {
        let root = entry?.path();
        let job = root.join("job.json");
        if !job.is_file() || root.join("exit.json").exists() {
            continue;
        }
        let running = match fs::read_to_string(root.join("worker.pid")) {
            Ok(text) => text.trim().parse::<i32>().map_or(true, pid_alive),
            Err(error) if error.kind() == io::ErrorKind::NotFound => {
                let launched = fs::metadata(&job)?.modified()?;
                now.duration_since(launched).map_or(true, |age| age < LAUNCH_PID_GRACE)
            }
            Err(error) => return Err(error).context("runtime_idle_worker_pid"),
        };
        if running {
            return Ok(true);
        }
    }
    Ok(false)
}

fn pid_alive(pid: i32) -> bool {
    if pid <= 1 {
        return false;
    }
    // SAFETY: signal 0 delivers nothing; it only checks that `pid` exists and may be signalled.
    let sent = unsafe { libc::kill(pid, 0) };
    sent == 0 || io::Error::last_os_error().raw_os_error() == Some(libc::EPERM)
}

/// Unlink both runtime sockets so arriving clients start a fresh runtime instead of reaching
/// one that is shutting down.
pub(crate) fn unlink_sockets(directory: &Path) {
    for socket in ["agent.sock", "view.sock"] {
        if let Err(error) = fs::remove_file(directory.join(socket))
            && error.kind() != io::ErrorKind::NotFound
        {
            eprintln!("runtime_idle_socket_unlink_failed {socket}: {error}");
        }
    }
}

/// Record that the runtime is exiting because the idle timeout elapsed with no work in flight.
pub(crate) fn log_idle_exit() {
    eprintln!("runtime_idle_exit after {RUNTIME_IDLE_EXIT_SECONDS}s with no client and no work in flight");
}

fn now_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0, |elapsed| u64::try_from(elapsed.as_millis()).unwrap_or(u64::MAX))
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A per-test directory under the system temp dir, removed on drop.
    struct Scratch(PathBuf);

    impl Scratch {
        fn new(name: &str) -> Result<Self> {
            let path = std::env::temp_dir().join(format!("sc-runtime-idle-{name}-{}", std::process::id()));
            if path.exists() {
                fs::remove_dir_all(&path)?;
            }
            fs::create_dir_all(&path)?;
            Ok(Self(path))
        }

        fn path(&self) -> &Path {
            &self.0
        }
    }

    impl Drop for Scratch {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    #[test]
    fn a_connected_client_always_keeps_the_runtime() {
        assert_eq!(decide(1, u64::MAX, &[]), Decision::Stay(Stay::ClientConnected));
    }

    #[test]
    fn the_runtime_waits_a_full_idle_period_before_exiting() {
        assert_eq!(decide(0, IDLE_EXIT_MS - 1, &[]), Decision::Stay(Stay::RecentlyActive));
        assert_eq!(decide(0, IDLE_EXIT_MS, &[]), Decision::Exit);
    }

    fn activity_at(started_ms: u64) -> Activity {
        Activity {
            directory: PathBuf::new(),
            started_ms,
            clients: AtomicUsize::new(0),
            last_ms: AtomicU64::new(started_ms),
        }
    }

    #[test]
    fn the_idle_period_starts_after_the_last_work_seen() {
        let check = RUNTIME_IDLE_CHECK_SECONDS * 1_000;
        let activity = activity_at(0);
        // A script runs past the first idle period, then finishes between two checks.
        let mut now = 0;
        while now < IDLE_EXIT_MS + 5 * check {
            assert_eq!(activity.observe(now, &[Busy::ScriptRunning]), Decision::Stay(Stay::Busy));
            now += check;
        }
        let last_busy = now - check;
        while now < last_busy + IDLE_EXIT_MS {
            assert_eq!(activity.observe(now, &[]), Decision::Stay(Stay::RecentlyActive), "at {now}");
            now += check;
        }
        assert_eq!(activity.observe(now, &[]), Decision::Exit);
    }

    #[test]
    fn a_describe_probe_does_not_restart_the_idle_clock() {
        // A real client left at 0. Probes (the `runtimes` listing, another session's start notice)
        // connect and leave throughout the idle period; the runtime still exits on time.
        let activity = activity_at(0);
        let check = RUNTIME_IDLE_CHECK_SECONDS * 1_000;
        let mut now = check;
        while now < IDLE_EXIT_MS {
            activity.connections_changed(1, false);
            activity.connections_changed(0, false);
            assert_eq!(activity.observe(now, &[]), Decision::Stay(Stay::RecentlyActive), "at {now}");
            now += check;
        }
        assert_eq!(activity.last_ms.load(Ordering::Relaxed), 0, "a probe restarted the idle clock");
        assert_eq!(activity.observe(IDLE_EXIT_MS, &[]), Decision::Exit);
        // A real client leaving does restart it (the clock moves to wall-clock now).
        activity.connections_changed(0, true);
        assert!(activity.last_ms.load(Ordering::Relaxed) > IDLE_EXIT_MS, "a client leaving did not restart the clock");
    }

    #[test]
    fn work_in_flight_keeps_an_idle_runtime() {
        for busy in [Busy::TurnRunning, Busy::CadenceReview, Busy::EffectApplying, Busy::ScriptRunning, Busy::AutomationWaiting, Busy::StateUnreadable] {
            assert_eq!(decide(0, u64::MAX, &[busy]), Decision::Stay(Stay::Busy));
        }
    }

    fn journal_with(directory: &Path, job_phase: &str, effect_phase: &str) -> Result<()> {
        let journal = Connection::open(directory.join("journal.sqlite"))?;
        journal.execute_batch("CREATE TABLE jobs(phase TEXT); CREATE TABLE effects(phase TEXT);")?;
        journal.execute("INSERT INTO jobs VALUES(?1)", [job_phase])?;
        journal.execute("INSERT INTO effects VALUES(?1)", [effect_phase])?;
        Ok(())
    }

    #[test]
    fn an_approved_automation_holds_the_runtime_until_it_is_paused_or_its_session_closes() -> Result<()> {
        let directory = Scratch::new("automation")?;
        let journal = crate::journal::open(directory.path())?;
        assert_eq!(busy(directory.path())?, Vec::<Busy>::new());
        journal.execute_batch(
            r#"INSERT INTO runs VALUES('r'); INSERT INTO run_state VALUES('r','active');
               INSERT INTO automations_v1 VALUES('r','a',1,'A','core',
                 '{"type":"event","on":{"type":"job_settled","outcome":"any"},"then":{"type":"wake","role":"manager","note":"n"}}',
                 'active',NULL,'{"type":"none"}',0,NULL,NULL);"#,
        )?;
        assert_eq!(busy(directory.path())?, vec![Busy::AutomationWaiting]);
        journal.execute("UPDATE automations_v1 SET phase='paused'", [])?;
        assert_eq!(busy(directory.path())?, Vec::<Busy>::new());
        // One nobody can read can never act. It holds nothing and hides nothing.
        journal.execute_batch(
            r#"INSERT INTO automations_v1 SELECT run,'0-bad',revision,label,owner_role,'{"type":"teleport"}',
                 'active',NULL,'{"type":"none"}',0,NULL,NULL FROM automations_v1;"#,
        )?;
        assert_eq!(busy(directory.path())?, Vec::<Busy>::new());
        journal.execute("UPDATE automations_v1 SET phase='active'", [])?;
        assert_eq!(busy(directory.path())?, vec![Busy::AutomationWaiting]);
        journal.execute("UPDATE run_state SET phase='closed'", [])?;
        assert_eq!(busy(directory.path())?, Vec::<Busy>::new());
        Ok(())
    }

    #[test]
    fn a_cadence_review_holds_the_runtime_without_restarting_the_idle_clock() {
        let activity = activity_at(0);
        assert_eq!(activity.observe(IDLE_EXIT_MS - 1, &[Busy::CadenceReview]), Decision::Stay(Stay::Busy));
        assert_eq!(activity.observe(IDLE_EXIT_MS, &[]), Decision::Exit);
        // Any other work in flight restarts it.
        let activity = activity_at(0);
        assert_eq!(activity.observe(IDLE_EXIT_MS - 1, &[Busy::TurnRunning]), Decision::Stay(Stay::Busy));
        assert_eq!(activity.observe(IDLE_EXIT_MS, &[]), Decision::Stay(Stay::RecentlyActive));
    }

    /// A running turn woken by `wake_key`, written into the real journal schema so a renamed
    /// table or column fails this test instead of the query silently matching nothing.
    fn journal_with_turn(directory: &Path, role: &str, wake_key: &str) -> Result<()> {
        let journal = crate::journal::open(directory)?;
        journal.execute("INSERT INTO runs(run) VALUES('r')", [])?;
        journal.execute(
            "INSERT INTO events(run, seq, kind, payload) VALUES('r', 7, ?1, json_object('key', ?2, 'role', ?3))",
            rusqlite::params![crate::wakes::WAKE_FIRED, wake_key, role],
        )?;
        journal.execute_batch(
            "INSERT INTO input_queue(run, id, message_seq, status_seq, entry) VALUES('r', 'woken-7', 7, 7, '{}');
             INSERT INTO jobs(run, id, seq, revision, provider, phase) VALUES('r', 'woken-7', 7, 'r1', 'p', 'running');",
        )?;
        journal.execute("INSERT INTO turns(run, id, role, cause) VALUES('r', 'woken-7', ?1, 7)", [role])?;
        Ok(())
    }

    #[test]
    fn only_a_side_agent_cadence_turn_is_a_cadence_review() -> Result<()> {
        for (role, key, expected) in [
            ("manager", "cadence", Busy::CadenceReview),
            ("manager", "monitor:compile-finished", Busy::TurnRunning),
            ("core", "cadence", Busy::TurnRunning),
        ] {
            let directory = Scratch::new(&format!("cadence-{role}-{}", key.replace(':', "-")))?;
            journal_with_turn(directory.path(), role, key)?;
            assert_eq!(busy(directory.path())?, vec![expected], "{role} {key}");
        }
        Ok(())
    }

    #[test]
    fn standing_and_parked_work_does_not_hold_the_runtime() -> Result<()> {
        let directory = Scratch::new("parked")?;
        // A turn parked on an approval and a proposed effect resume after a restart.
        journal_with(directory.path(), "awaiting_approval", "proposed")?;
        assert_eq!(busy(directory.path())?, Vec::<Busy>::new());
        Ok(())
    }

    #[test]
    fn a_running_turn_and_an_applying_effect_hold_the_runtime() -> Result<()> {
        let directory = Scratch::new("running")?;
        journal_with(directory.path(), "running", "dispatching")?;
        assert_eq!(busy(directory.path())?, vec![Busy::TurnRunning, Busy::EffectApplying]);
        Ok(())
    }

    fn launch(roots: &Path, name: &str, pid: Option<&str>, exited: bool) -> Result<()> {
        let root = roots.join(name);
        fs::create_dir_all(&root)?;
        fs::write(root.join("job.json"), "{}")?;
        if let Some(pid) = pid {
            fs::write(root.join("worker.pid"), pid)?;
        }
        if exited {
            fs::write(root.join("exit.json"), "{}")?;
        }
        Ok(())
    }

    #[test]
    fn a_launched_script_holds_the_runtime_while_its_worker_lives() -> Result<()> {
        let roots = Scratch::new("script")?;
        let now = SystemTime::now();
        // A real child stands in for the worker; the test process itself may run as pid 1.
        let mut worker = std::process::Command::new("/bin/sleep").arg("30").spawn()?;
        let pid = worker.id().to_string();
        let checked = (|| -> Result<()> {
            assert!(!script_running(&roots.path().join("missing"), now)?);
            launch(roots.path(), "finished", Some(&pid), true)?;
            assert!(!script_running(roots.path(), now)?);
            launch(roots.path(), "worker-gone", Some("0"), false)?;
            assert!(!script_running(roots.path(), now)?);
            launch(roots.path(), "live", Some(&pid), false)?;
            assert!(script_running(roots.path(), now)?);
            Ok(())
        })();
        worker.kill()?;
        worker.wait()?;
        checked?;
        assert!(!script_running(roots.path(), now)?, "a reaped worker no longer holds the runtime");
        Ok(())
    }

    #[test]
    fn a_launch_without_a_worker_pid_holds_the_runtime_only_while_young() -> Result<()> {
        let roots = Scratch::new("young")?;
        launch(roots.path(), "starting", None, false)?;
        let now = SystemTime::now();
        assert!(script_running(roots.path(), now)?);
        assert!(!script_running(roots.path(), now + LAUNCH_PID_GRACE + Duration::from_secs(1))?);
        Ok(())
    }
}
