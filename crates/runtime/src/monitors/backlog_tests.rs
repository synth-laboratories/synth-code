//! Replay of the rows that one observation folds away.
use super::*;
use crate::monitors::tick::{Backlog, BacklogRow, BacklogTruncated};

/// A source whose observation folds rows: `pending` rows (values 1, 2, ...) arrive before
/// the current observation, which carries the next value. It honours `max` as the bridge does.
struct Folding {
    pending: usize,
    seq: u64,
}
impl Observe for Folding {
    fn observe(&mut self, _: &Source) -> anyhow::Result<Result<Observation, ObservationRefused>> {
        self.seq += 1 + self.pending as u64;
        Ok(Ok(obs(&self.seq.to_string(), self.seq as f64)))
    }
    fn backlog(&mut self, _: &Source, field: &str, after: &str, max: usize) -> anyhow::Result<Backlog> {
        assert_eq!(field, "score");
        let after: u64 = after.parse()?;
        let rows: Vec<_> = (after + 1..self.seq)
            .map(|seq| BacklogRow { digest: seq.to_string(), value: seq as f64 })
            .collect();
        let skipped = rows.len().saturating_sub(max) as u64;
        Ok(Backlog { rows: rows.into_iter().take(max).collect(), skipped })
    }
}

/// Guard: `rust_monitor_backlog_rows_max` in `tick::replayed`. A backlog of rising values
/// replays each row in order (one `new_best` fire per row, then the current observation);
/// past the bound the oldest rows replay and the rest are a typed truncation.
#[test]
fn a_backlog_replays_each_row_in_order_up_to_the_bound() {
    use engine_core::limits::MONITOR_BACKLOG_ROWS_MAX;
    let mut db = db();
    let tx = db.transaction().unwrap();
    let best = Monitor {
        id: "best".into(),
        owner_role: "advisor".into(),
        spec: spec(Source::Job { id: "j".into() }, Condition::NewBest { field: "score".into(), better: Better::Higher }),
    };
    store::create(&tx, "r", &best).unwrap().unwrap();
    let mut source = Folding { pending: 0, seq: 0 };
    assert!(tick(&tx, "r", 1, &mut source).unwrap().fired.is_empty(), "the baseline fired");
    // Two rows folded away: both replay, in order, then the current observation.
    source.pending = 2;
    let outcome = tick(&tx, "r", 2, &mut source).unwrap();
    let digests: Vec<&str> = outcome.fired.iter().map(|f| f.snapshot.digest.as_str()).collect();
    assert_eq!(digests, ["2", "3", "4"]);
    assert!(outcome.truncated.is_empty());
    // Past the bound: the oldest MAX rows replay, the rest are skipped with a typed fact.
    source.pending = MONITOR_BACKLOG_ROWS_MAX + 3;
    let outcome = tick(&tx, "r", 3, &mut source).unwrap();
    assert_eq!(outcome.fired.len(), MONITOR_BACKLOG_ROWS_MAX + 1, "replayed other than the bound");
    assert_eq!(
        outcome.truncated,
        [BacklogTruncated {
            monitor_id: "best".into(),
            field: "score".into(),
            replayed: MONITOR_BACKLOG_ROWS_MAX as u64,
            skipped: 3,
        }]
    );
}
