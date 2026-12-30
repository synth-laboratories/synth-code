use crate::journal::{self, Request};
use crate::journal_reply::CommandReply;
use anyhow::{Result, anyhow};
use rusqlite::{Connection, OpenFlags};
use std::{
    path::Path,
    sync::{Arc, Mutex},
    time::Duration,
};
use tokio::{sync::Semaphore, task};

const READER_CONNECTIONS: usize = 4;
const READER_PERMITS: u32 = {
    assert!(READER_CONNECTIONS <= u32::MAX as usize);
    READER_CONNECTIONS as u32
};
const BUSY_TIMEOUT: Duration = Duration::from_millis(engine_core::limits::JOURNAL_BUSY_TIMEOUT_MS);

struct PoolState {
    connections: Vec<Connection>,
    closed: bool,
}

#[derive(Clone)]
pub(crate) struct ReaderPool {
    state: Arc<Mutex<PoolState>>,
    available: Arc<Semaphore>,
}

impl ReaderPool {
    pub(crate) fn open(directory: &Path) -> Result<Self> {
        let database = directory.join("journal.sqlite");
        let mut connections = Vec::with_capacity(READER_CONNECTIONS);
        for _ in 0..READER_CONNECTIONS {
            let conn = Connection::open_with_flags(&database, OpenFlags::SQLITE_OPEN_READ_ONLY)?;
            conn.busy_timeout(BUSY_TIMEOUT)?;
            conn.execute_batch("PRAGMA query_only=ON;")?;
            connections.push(conn);
        }
        Ok(Self {
            state: Arc::new(Mutex::new(PoolState {
                connections,
                closed: false,
            })),
            available: Arc::new(Semaphore::new(READER_CONNECTIONS)),
        })
    }

    pub(crate) async fn read(&self, request: Request) -> Result<CommandReply> {
        let permit = self.available.clone().acquire_owned().await?;
        let pool = self.state.clone();
        task::spawn_blocking(move || {
            // Keep the permit in this task if a timed-out caller drops its future.
            let _permit = permit;
            let mut connection = {
                let mut guard = pool.lock().map_err(|_| anyhow!("reader_pool_poisoned"))?;
                if guard.closed {
                    return Err(anyhow!("reader_pool_closed"));
                }
                guard
                    .connections
                    .pop()
                    .ok_or_else(|| anyhow!("reader_pool_permit_without_connection"))?
            };
            let result = if matches!(request.command, journal::Command::Read { .. }) {
                // A workspace file read needs run authorization, but no WAL snapshot
                // must remain pinned while reading the file.
                journal::read(&connection, request)
            } else {
                read_snapshot(&mut connection, request)
            };
            return_connection(&pool, connection)?;
            result
        })
        .await?
    }

    /// Close the semaphore, mark the pool closed, and drop idle reader handles immediately.
    /// Any in-flight `read()` checks `closed` on completion and drops its handle instead of
    /// returning it to the pool.
    pub(crate) fn close_immediate(&self) {
        self.available.close();
        let drained = if let Ok(mut guard) = self.state.lock() {
            guard.closed = true;
            std::mem::take(&mut guard.connections)
        } else {
            Vec::new()
        };
        drop(drained);
    }

    /// Wait for active readers to return their handles, then close every connection
    /// so final `PRAGMA wal_checkpoint(TRUNCATE)` is unblocked.
    pub(crate) async fn close(&self) {
        let permits = self.available.acquire_many(READER_PERMITS).await.ok();
        self.close_immediate();
        drop(permits);
    }
}

fn return_connection(pool: &Mutex<PoolState>, connection: Connection) -> Result<()> {
    let mut guard = pool.lock().map_err(|_| anyhow!("reader_pool_poisoned"))?;
    if !guard.closed {
        guard.connections.push(connection);
    } else {
        drop(guard);
        drop(connection);
    }
    Ok(())
}

fn read_snapshot(connection: &mut Connection, request: Request) -> Result<CommandReply> {
    let snapshot = connection.transaction()?;
    let value = journal::read(&snapshot, request);
    snapshot.rollback()?;
    value
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn open_sets_busy_timeout_and_close_immediate_prevents_return_of_inflight_handle() -> Result<()> {
        let dir = std::env::temp_dir().join(format!("reader-pool-test-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir)?;
        let writer = crate::journal::open(&dir)?;
        drop(writer);

        let pool = ReaderPool::open(&dir)?;
        // Check busy_timeout on an idle connection and simulate an in-flight checkout.
        let inflight = {
            let mut guard = pool.state.lock().map_err(|_| anyhow!("poisoned"))?;
            let conn = guard.connections.pop().ok_or_else(|| anyhow!("expected connection"))?;
            let timeout_ms: i64 = conn.pragma_query_value(None, "busy_timeout", |row| row.get(0))?;
            assert_eq!(timeout_ms, 5_000);
            conn
        };

        pool.close_immediate();
        {
            let guard = pool.state.lock().map_err(|_| anyhow!("poisoned"))?;
            assert!(guard.closed);
            assert!(guard.connections.is_empty());
        }

        // Return the in-flight handle through the production helper after `close_immediate()`:
        // it must be dropped rather than re-inserted into `pool.state.connections`.
        return_connection(&pool.state, inflight)?;
        let guard = pool.state.lock().map_err(|_| anyhow!("poisoned"))?;
        assert!(guard.closed);
        assert!(guard.connections.is_empty());
        drop(guard);

        let _ = std::fs::remove_dir_all(&dir);
        Ok(())
    }

    #[tokio::test]
    async fn read_after_close_immediate_is_rejected_without_reinserting_connections() -> Result<()> {
        let nonce = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)?
            .as_nanos();
        let dir = std::env::temp_dir().join(format!("reader-pool-closed-{}-{nonce}", std::process::id()));
        std::fs::create_dir_all(&dir)?;
        let writer = crate::journal::open(&dir)?;
        drop(writer);

        let pool = ReaderPool::open(&dir)?;
        pool.close_immediate();
        let request = Request {
            version: crate::protocol::WIRE_VERSION,
            viewer: None,
            run: "r".to_owned(),
            command: journal::Command::Events { after: 0, limit: Some(1) },
        };
        let err = pool.read(request).await;
        assert!(err.is_err(), "read after close_immediate must be rejected");
        let guard = pool.state.lock().map_err(|_| anyhow!("poisoned"))?;
        assert!(guard.closed);
        assert!(guard.connections.is_empty());
        drop(guard);

        let _ = std::fs::remove_dir_all(&dir);
        Ok(())
    }
}
