mod identity_tests {
    use super::super::TurnIdentity;

    #[test]
    fn advice_identity_keeps_reserved_turn_id_and_advice_wake_cause() {
        assert_eq!(TurnIdentity::Woken.input(41), ("woken-41".to_owned(), 41));
        assert_eq!(
            TurnIdentity::Advice { grade: 7, wake: 9 }.input(41),
            ("wake-7".to_owned(), 9),
            "an advice-keyed wake must not take the wake.fired seq or a woken- id"
        );
    }
}

mod register_after_tests {
    use super::super::{Condition, SCHEMA, SignalSource, first_match, pending, register, register_after};
    use anyhow::{Result, ensure};
    use rusqlite::Connection;

    const GRADE: Condition = Condition::Signal {
        source: SignalSource::GradeRecorded,
    };

    /// A minimal journal: run start at seq 1, the triggering paired grade at seq 2.
    fn journal_with_grade() -> Result<(Connection, i64)> {
        let db = Connection::open_in_memory()?;
        db.execute_batch(
            "CREATE TABLE runs(id TEXT PRIMARY KEY);
             CREATE TABLE events(run TEXT,seq INTEGER,kind TEXT,payload TEXT);
             CREATE TABLE fact_metadata(run TEXT,seq INTEGER,turn TEXT);
             CREATE TABLE turns(run TEXT,id TEXT,role TEXT);
             INSERT INTO runs VALUES('r');
             INSERT INTO events VALUES('r',1,'run.started','{}'),
                                      ('r',2,'experiment.paired_grade.recorded','{}');",
        )?;
        db.execute_batch(SCHEMA)?;
        Ok((db, 2))
    }

    fn stored_match(db: &mut Connection) -> Result<Option<i64>> {
        Ok(stored_kind_match(db)?.map(|(seq, _)| seq))
    }

    fn stored_kind_match(db: &mut Connection) -> Result<Option<(i64, String)>> {
        let tx = db.transaction()?;
        let wakes = pending(&tx)?;
        let [wake] = wakes.as_slice() else {
            anyhow::bail!("expected one live grade wake");
        };
        first_match(&tx, wake, &SignalSource::GradeRecorded, 0)
    }

    /// Guard: `register_after(trigger - 1)` matches the already-committed trigger,
    /// while plain `register` (start = latest seq) does not.
    #[test]
    fn register_after_matches_the_committed_trigger() -> Result<()> {
        let (mut db, trigger) = journal_with_grade()?;
        {
            let tx = db.transaction()?;
            register_after(&tx, "r", "side", "k", &GRADE, trigger - 1)?;
            tx.commit()?;
        }
        ensure!(stored_match(&mut db)? == Some(trigger), "trigger grade must match");

        let (mut db, _) = journal_with_grade()?;
        {
            let tx = db.transaction()?;
            register(&tx, "r", "side", "k", &GRADE)?;
            tx.commit()?;
        }
        ensure!(stored_match(&mut db)?.is_none(), "plain register starts after latest seq");
        Ok(())
    }

    /// Guard (owner decision H): `grade.recorded` matches a hillclimb grade too, and
    /// the match names the kind that matched.
    #[test]
    fn grade_recorded_matches_a_hillclimb_grade() -> Result<()> {
        let (mut db, _) = journal_with_grade()?;
        db.execute("INSERT INTO events VALUES('r',3,'hillclimb.grade.recorded','{}')", [])?;
        {
            let tx = db.transaction()?;
            register_after(&tx, "r", "side", "k", &GRADE, 2)?;
            tx.commit()?;
        }
        ensure!(
            stored_kind_match(&mut db)? == Some((3, "hillclimb.grade.recorded".to_owned())),
            "a hillclimb grade must match grade.recorded"
        );
        db.execute("INSERT INTO events VALUES('r',4,'job.finished','{}')", [])?;
        {
            let tx = db.transaction()?;
            register_after(&tx, "r", "side", "k", &GRADE, 3)?;
            tx.commit()?;
        }
        ensure!(stored_match(&mut db)?.is_none(), "the kind set is closed");
        Ok(())
    }
}
