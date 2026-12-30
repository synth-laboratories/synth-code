//! The readings that a metric's window keeps beside its summary, so that a short run shows its real shape.
//!
//! A window keeps its first and last reading, its lowest and its highest, and evenly spaced ones between them. How many
//! is what a view of the run could still draw if the run ended now: a later window keeps fewer, and from
//! `INLINE_POINTS_MAX / GLYPH_DETAIL_POINTS_MIN` windows on a window is its summary alone. So one metric keeps a
//! bounded number of readings however long it runs.
use anyhow::{Context, Result};
use engine_core::limits::{GLYPH_DETAIL_POINTS_MAX, GLYPH_DETAIL_POINTS_MIN, INLINE_POINTS_MAX};
use serde::{Deserialize, Serialize};

/// When the bridge read a value, and the value; `None` where the producer had none.
pub(crate) type Reading = (i64, Option<f64>);

#[derive(Clone, Copy, Debug, Deserialize, PartialEq, Serialize)]
struct Kept {
    index: u64,
    at_ms: i64,
    value: Option<f64>,
}

/// The open window of one metric. `most` is fixed when it opens.
#[derive(Debug, Deserialize, Serialize)]
pub(super) struct Detail {
    most: usize,
    seen: u64,
    /// Every how many readings one is kept.
    stride: u64,
    spaced: Vec<Kept>,
    low: Option<Kept>,
    high: Option<Kept>,
    last: Option<Kept>,
}

/// How many readings the window after `closed` windows keeps; `None` for a summary alone.
fn allowance(closed: usize) -> Option<usize> {
    let share = INLINE_POINTS_MAX / (closed + 1);
    (share >= GLYPH_DETAIL_POINTS_MIN).then(|| share.min(GLYPH_DETAIL_POINTS_MAX))
}

impl Detail {
    pub(super) fn open(closed: usize) -> Option<Self> {
        allowance(closed).map(|most| Self { most, seen: 0, stride: 1, spaced: Vec::new(), low: None, high: None, last: None })
    }

    pub(super) fn add(&mut self, at_ms: i64, value: Option<f64>) {
        let kept = Kept { index: self.seen, at_ms, value };
        self.seen += 1;
        self.last = Some(kept);
        if let Some(value) = value {
            let beats = |held: Option<Kept>, better: fn(f64, f64) -> bool| held.and_then(|held| held.value).is_none_or(|held| better(value, held));
            if beats(self.low, |new, held| new < held) { self.low = Some(kept); }
            if beats(self.high, |new, held| new > held) { self.high = Some(kept); }
        }
        if !kept.index.is_multiple_of(self.stride) {
            return;
        }
        self.spaced.push(kept);
        // The lowest, the highest and the last one have their own places.
        if self.spaced.len() > self.most.saturating_sub(3).max(1) {
            self.stride *= 2;
            self.spaced.retain(|kept| kept.index.is_multiple_of(self.stride));
        }
    }

    /// In the order the producer wrote them. One reading is its own summary.
    pub(super) fn readings(&self) -> Vec<Reading> {
        let mut kept: Vec<Kept> = self.spaced.iter().copied().chain([self.low, self.high, self.last].into_iter().flatten()).collect();
        kept.sort_by_key(|kept| kept.index);
        kept.dedup_by_key(|kept| kept.index);
        if kept.len() < 2 { Vec::new() } else { kept.into_iter().map(|kept| (kept.at_ms, kept.value)).collect() }
    }
}

/// The readings in the text of a window that the table holds.
pub(crate) fn kept(detail: Option<&str>) -> Result<Vec<Reading>> {
    let detail: Option<Detail> = detail.map(serde_json::from_str).transpose().context("glyph_window_detail_unreadable")?;
    Ok(detail.map(|detail| detail.readings()).unwrap_or_default())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_window_keeps_its_ends_its_extremes_and_evenly_spaced_readings() {
        let Some(mut detail) = Detail::open(0) else { panic!("the first window keeps readings") };
        for at in 0..10_000_i64 {
            detail.add(at, Some(match at { 4_321 => -9.0, 7_777 => 99.0, _ => 1.0 }));
        }
        let kept = detail.readings();
        assert!((GLYPH_DETAIL_POINTS_MAX / 2..=GLYPH_DETAIL_POINTS_MAX).contains(&kept.len()), "{}", kept.len());
        for reading in [(0, Some(1.0)), (4_321, Some(-9.0)), (7_777, Some(99.0)), (9_999, Some(1.0))] {
            assert!(kept.contains(&reading), "{reading:?}");
        }
        let spaced: Vec<i64> = detail.spaced.windows(2).map(|pair| pair[1].at_ms - pair[0].at_ms).collect();
        assert!(spaced.iter().all(|gap| *gap == spaced[0]), "{spaced:?}");
    }

    #[test]
    fn a_reading_without_a_value_stays_without_one() {
        let Some(mut detail) = Detail::open(0) else { panic!("the first window keeps readings") };
        [Some(2.0), None, Some(1.0)].into_iter().enumerate().for_each(|(at, value)| detail.add(at as i64, value));
        assert_eq!(detail.readings(), [(0, Some(2.0)), (1, None), (2, Some(1.0))]);
    }

    #[test]
    fn a_metric_keeps_a_bounded_number_of_readings_however_long_it_runs() {
        let total: usize = (0..100_000).filter_map(allowance).sum();
        assert!(total <= 450, "{total}");
        assert!(allowance(INLINE_POINTS_MAX).is_none());
    }
}
