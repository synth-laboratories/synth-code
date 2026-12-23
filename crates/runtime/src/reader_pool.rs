use crate::journal::{self, Request};
use crate::journal_reply::CommandReply;
use anyhow::{Result, anyhow};
use rusqlite::{Connection, OpenFlags};
use std::{
    path::Path,
    sync::{Arc, Mutex},
};
use tokio::{sync::Semaphore, task};

const READER_CONNECTIONS: usize = 4;

#[derive(Clone)]
pub(crate) struct ReaderPool {
    connections: Arc<Mutex<Vec<Connection>>>,
    available: Arc<Semaphore>,
}

impl ReaderPool {
    pub(crate) fn open(directory: &Path) -> Result<Self> {
        let database = directory.join("journal.sqlite");
        let mut connections = Vec::with_capacity(READER_CONNECTIONS);
        for _ in 0..READER_CONNECTIONS {
            let conn = Connection::open_with_flags(&database, OpenFlags::SQLITE_OPEN_READ_ONLY)?;
            conn.execute_batch("PRAGMA query_only=ON;")?;
            connections.push(conn);
        }
        Ok(Self {
            connections: Arc::new(Mutex::new(connections)),
            available: Arc::new(Semaphore::new(READER_CONNECTIONS)),
        })
    }

    pub(crate) async fn read(&self, request: Request) -> Result<CommandReply> {
        let permit = self.available.clone().acquire_owned().await?;
        let pool = self.connections.clone();
        task::spawn_blocking(move || {
            // Keep the permit in this task if a timed-out caller drops its future.
            let _permit = permit;
            let mut connection = pool
                .lock()
                .map_err(|_| anyhow!("reader_pool_poisoned"))?
                .pop()
                .ok_or_else(|| anyhow!("reader_pool_permit_without_connection"))?;
            let result = if matches!(request.command, journal::Command::Read { .. }) {
                // A workspace file read needs run authorization, but no WAL snapshot
                // must remain pinned while reading the file.
                journal::read(&connection, request)
            } else {
                read_snapshot(&mut connection, request)
            };
            pool.lock()
                .map_err(|_| anyhow!("reader_pool_poisoned"))?
                .push(connection);
            result
        })
        .await?
    }
}

fn read_snapshot(connection: &mut Connection, request: Request) -> Result<CommandReply> {
    let snapshot = connection.transaction()?;
    let value = journal::read(&snapshot, request);
    snapshot.rollback()?;
    value
}
