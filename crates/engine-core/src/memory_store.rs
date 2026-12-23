//! In-memory implementation of the shell store contract for deterministic tests.

use crate::decision::Fact;
use crate::lifecycle::EntityId;
use crate::ports::{AppendReceipt, Record, Seq, Store, StoreError, validate_append, validate_read};
use std::collections::BTreeMap;

#[derive(Debug, Default)]
pub struct MemoryStore {
    journals: BTreeMap<EntityId, Vec<Record>>,
}

impl Store for MemoryStore {
    fn append(
        &mut self,
        run: &EntityId,
        expected_head: Seq,
        facts: &[Fact],
    ) -> Result<AppendReceipt, StoreError> {
        let receipt = validate_append(expected_head, facts.len())?;
        let actual = self
            .journals
            .get(run)
            .map_or(0, |records| records.len() as Seq);
        if actual != expected_head {
            return Err(StoreError::Conflict {
                expected: expected_head,
                actual,
            });
        }
        let records = self.journals.entry(run.clone()).or_default();
        records.extend(
            (receipt.first..=receipt.last)
                .zip(facts)
                .map(|(seq, fact)| Record {
                    seq,
                    fact: fact.clone(),
                }),
        );
        Ok(receipt)
    }

    fn read_after(
        &self,
        run: &EntityId,
        after: Seq,
        limit: usize,
    ) -> Result<Vec<Record>, StoreError> {
        validate_read(after, limit)?;
        let Some(records) = self.journals.get(run) else {
            return Ok(Vec::new());
        };
        if after >= records.len() as Seq {
            return Ok(Vec::new());
        }
        Ok(records
            .iter()
            .skip(after as usize)
            .take(limit)
            .cloned()
            .collect())
    }
}
