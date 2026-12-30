//! Owner pause, resume and removal through a real monitor journal.
use super::*;

#[test]
fn owner_pause_preserves_monitor_baseline_and_resume_waits_for_a_future_sample() -> Result<()> {
    use crate::monitors::model::{Condition, Monitor, Observation, ObservationRefused, Source, SourceStatus};
    use crate::monitors::tick::{self, Observe};

    struct Reads { count: usize, digest: &'static str }
    impl Observe for Reads {
        fn observe(&mut self, _: &Source) -> Result<Result<Observation, ObservationRefused>> {
            self.count += 1;
            Ok(Ok(Observation {
                digest: self.digest.into(), changed_at_ms: 0, fields: Default::default(),
                counts: Default::default(), shape: String::new(), status: SourceStatus::Running,
                producer_disposition: None, disposition_label: None, source_evidence: None,
                measurement_state: Default::default(), reason: None,
            }))
        }
    }
    let mut journal = journal("owner-pause-monitor")?;
    let mut monitor = Monitor {
        id: "paused-monitor".into(), owner_role: "manager".into(), spec: serde_json::from_str(JOB_SPEC)?,
    };
    monitor.spec.condition = Condition::Changed {};
    let mut reads = Reads { count: 0, digest: "baseline" };
    let expected = {
        let tx = journal.db.transaction()?;
        assert_eq!(store::create(&tx, RUN, &monitor)?, Ok(()));
        assert!(tick::tick(&tx, RUN, 10, &mut reads)?.fired.is_empty());
        reads.digest = "first-change";
        assert_eq!(tick::tick(&tx, RUN, 11, &mut reads)?.fired.len(), 1);
        let expected = store::control_identity(&tx, RUN, &monitor.id)?.context("linked monitor")?;
        let baseline = store::load(&tx, RUN, &monitor.id)?.context("baseline")?;
        assert_eq!(baseline.state.fire_count, 1);
        let pause = store::set_paused(&tx, RUN, &expected, true, 12)?.map_err(|refusal| anyhow::anyhow!("{refusal:?}"))?;
        assert!(pause.changed);
        assert_eq!(pause.phase, store::MonitorControlPhase::Paused);
        assert_eq!(pause.next_eligible_at_ms, None);
        assert_eq!(store::load(&tx, RUN, &monitor.id)?.context("paused")?, baseline);
        tx.commit()?;
        expected
    };
    journal.db = crate::journal::open(&journal.dir)?;
    let tx = journal.db.transaction()?;
    reads.digest = "next-change";
    assert!(tick::tick(&tx, RUN, 99, &mut reads)?.fired.is_empty());
    assert_eq!(reads.count, 2);
    let resume = store::set_paused(&tx, RUN, &expected, false, 100)?.map_err(|refusal| anyhow::anyhow!("{refusal:?}"))?;
    assert_eq!(resume.next_eligible_at_ms, Some(101));
    assert!(tick::tick(&tx, RUN, 100, &mut reads)?.fired.is_empty());
    assert_eq!(reads.count, 2);
    assert_eq!(tick::tick(&tx, RUN, 101, &mut reads)?.fired.len(), 1);
    assert_eq!(store::load(&tx, RUN, &monitor.id)?.context("resumed")?.state.fire_count, 2);
    assert_eq!(count(&tx, "monitor.paused")?, 1);
    assert_eq!(count(&tx, "monitor.resumed")?, 1);
    Ok(())
}

#[test]
fn owner_control_rejects_stale_spec_cross_run_and_same_id_recreation() -> Result<()> {
    use crate::monitors::model::Monitor;
    use crate::monitors::store::MonitorRefusal;

    let mut journal = journal("owner-monitor-identity")?;
    let tx = journal.db.transaction()?;
    let mut monitor = Monitor {
        id: "owned-monitor".into(), owner_role: "manager".into(), spec: serde_json::from_str(JOB_SPEC)?,
    };
    assert_eq!(store::create(&tx, RUN, &monitor)?, Ok(()));
    let old = store::control_identity(&tx, RUN, &monitor.id)?.context("original identity")?;
    let mut wrong_owner = old.clone();
    wrong_owner.owner_role = "advisor".into();
    assert_eq!(store::set_paused(&tx, RUN, &wrong_owner, true, 15)?, Err(MonitorRefusal::ControlIdentityChanged));
    assert_eq!(store::set_paused(&tx, "another-run", &old, true, 15)?, Err(MonitorRefusal::NotFound));
    tx.execute("INSERT INTO runs VALUES('another-run')", [])?;
    assert_eq!(store::create(&tx, "another-run", &monitor)?, Ok(()));
    assert_eq!(
        store::set_paused(&tx, "another-run", &old, true, 15)?,
        Err(MonitorRefusal::ControlIdentityChanged),
    );

    monitor.spec.cooldown_ms = 500;
    assert_eq!(store::update(&tx, RUN, "manager", false, &monitor.id, &monitor.spec)?, Ok(()));
    monitor.spec.cooldown_ms = 0;
    assert_eq!(store::update(&tx, RUN, "manager", false, &monitor.id, &monitor.spec)?, Ok(()));
    let current = store::control_identity(&tx, RUN, &monitor.id)?.context("edited identity")?;
    assert_eq!(old.spec_sha256, current.spec_sha256);
    assert!(current.spec_revision > old.spec_revision);
    assert_eq!(store::set_paused(&tx, RUN, &old, true, 15)?, Err(MonitorRefusal::ControlIdentityChanged));

    assert!(store::remove_controlled(&tx, RUN, &current, 15)?.map_err(|refusal| anyhow::anyhow!("{refusal:?}"))?.changed);
    assert_eq!(store::set_paused(&tx, RUN, &current, false, 20)?, Err(MonitorRefusal::NotFound));
    assert_eq!(store::create(&tx, RUN, &monitor)?, Ok(()));
    let recreated = store::control_identity(&tx, RUN, &monitor.id)?.context("recreated identity")?;
    assert!(recreated.spec_revision > current.spec_revision);
    assert_eq!(store::set_paused(&tx, RUN, &current, false, 20)?, Err(MonitorRefusal::ControlIdentityChanged));
    Ok(())
}

#[test]
fn owner_pause_cancels_only_queued_monitor_wakes_and_lets_admitted_work_finish() -> Result<()> {
    use crate::monitors::model::{Monitor, Observation, SourceStatus};
    use crate::monitors::store::MonitorRefusal;
    use crate::wakes::{MonitorPayload, fire_monitor_with_input};

    let mut journal = journal("owner-monitor-wake-fence")?;
    let tx = journal.db.transaction()?;
    let mut monitor = Monitor {
        id: "owned-monitor".into(), owner_role: "manager".into(), spec: serde_json::from_str(JOB_SPEC)?,
    };
    let snapshot = Observation {
        digest: "terminal".into(), changed_at_ms: 0, fields: Default::default(), counts: Default::default(),
        shape: String::new(), status: SourceStatus::Finished, producer_disposition: None,
        disposition_label: None, source_evidence: None, measurement_state: Default::default(), reason: None,
    };
    let queue = |monitor: &Monitor| -> Result<String> {
        let payload = MonitorPayload {
            monitor: monitor.clone(), snapshot: snapshot.clone(), observed_at: 20, occurrence_id: None,
            monitor_fact_seq: None, revision_fact_seq: None, evidence_revision: None,
            supersedes_wake_seq: None, evidence_ref: None, edit_cause_seq: None, disposition_resolved: None,
        };
        fire_monitor_with_input(&tx, RUN, &monitor.owner_role, &monitor.id, payload, 20)?
            .and_then(|(_, input_id)| input_id)
            .context("queued wake")
    };
    assert_eq!(store::create(&tx, RUN, &monitor)?, Ok(()));
    let expected = store::control_identity(&tx, RUN, &monitor.id)?.context("linked monitor")?;
    let pending = queue(&monitor)?;
    monitor.id = "sibling-monitor".into();
    assert_eq!(store::create(&tx, RUN, &monitor)?, Ok(()));
    let sibling = queue(&monitor)?;
    monitor.id.clone_from(&expected.monitor_id);

    let admitted = crate::journal::append_test_fact(&tx, RUN, "input.admitted", journal.cause, serde_json::json!({"id": pending}))?;
    tx.execute(
        "UPDATE input_queue SET status_seq=?3, entry=json_set(entry,'$.outcome',json_object('status','admitted','turn',?2))
         WHERE run=?1 AND id=?2",
        params![RUN, pending, admitted],
    )?;
    // 09B qsa39: a fired trigger's turn is running; Pause still takes effect and the
    // admitted turn is not withdrawn.
    let queued = queue(&monitor)?;
    assert!(store::set_paused(&tx, RUN, &expected, true, 21)?
        .map_err(|refusal| anyhow::anyhow!("{refusal:?}"))?.changed);
    assert!(!crate::input_queue::is_queued(&tx, RUN, &queued)?);
    assert!(crate::input_queue::is_queued(&tx, RUN, &sibling)?);
    let admitted_status: String = tx.query_row(
        "SELECT status FROM input_queue WHERE run=?1 AND id=?2", params![RUN, pending], |row| row.get(0))?;
    assert_eq!(admitted_status, "admitted");
    assert_eq!(count(&tx, "monitor.paused")?, 1);
    // Resume, then Remove at once while the same turn still runs: both take effect.
    assert!(store::set_paused(&tx, RUN, &expected, false, 22)?
        .map_err(|refusal| anyhow::anyhow!("{refusal:?}"))?.changed);
    assert!(store::remove_controlled(&tx, RUN, &expected, 22)?
        .map_err(|refusal| anyhow::anyhow!("{refusal:?}"))?.changed);
    assert_eq!(count(&tx, "monitor.removed")?, 1);
    assert!(store::load(&tx, RUN, &expected.monitor_id)?.is_none());
    // A retried Remove finds nothing to remove; it never writes a second removal.
    assert_eq!(store::remove_controlled(&tx, RUN, &expected, 23)?, Err(MonitorRefusal::NotFound));
    assert_eq!(count(&tx, "monitor.removed")?, 1);
    Ok(())
}

/// 09B qsa39: a Remove retried after a refusal takes effect once, with the fired trigger's queued
/// wake closed and a single owner `monitor.removed`.
#[test]
fn owner_remove_retried_after_a_refusal_takes_effect_once() -> Result<()> {
    use crate::monitors::model::Monitor;
    use crate::monitors::store::MonitorRefusal;

    let mut journal = journal("owner-remove-retry")?;
    let tx = journal.db.transaction()?;
    let monitor = Monitor { id: "summary".into(), owner_role: "manager".into(), spec: serde_json::from_str(JOB_SPEC)? };
    assert_eq!(store::create(&tx, RUN, &monitor)?, Ok(()));
    let current = store::control_identity(&tx, RUN, &monitor.id)?.context("identity")?;
    let stale = store::MonitorControlIdentity { spec_revision: current.spec_revision + 1, ..current.clone() };
    assert_eq!(store::remove_controlled(&tx, RUN, &stale, 10)?, Err(MonitorRefusal::ControlIdentityChanged));
    assert_eq!(count(&tx, "monitor.removed")?, 0);
    assert!(store::remove_controlled(&tx, RUN, &current, 11)?
        .map_err(|refusal| anyhow::anyhow!("{refusal:?}"))?.changed);
    assert_eq!(store::remove_controlled(&tx, RUN, &current, 12)?, Err(MonitorRefusal::NotFound));
    let removed: Vec<String> = tx.prepare("SELECT json_extract(payload,'$.actor') FROM events WHERE run=?1 AND kind='monitor.removed'")?
        .query_map([RUN], |row| row.get(0))?.collect::<rusqlite::Result<_>>()?;
    assert_eq!(removed, ["owner"]);
    Ok(())
}
