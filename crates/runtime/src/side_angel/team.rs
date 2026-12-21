//! Owner-scoped assignments. Each worker has its own run, manual side role,
//! queue and history. Its authority and aggregate allowance come from one parent.
use super::*;

const OPEN_LIMIT: usize = 8;
const SESSION_LIMIT: usize = 64;
pub(super) const SLOTS: u64 = OPEN_LIMIT as u64 + 1;

#[derive(Debug, Clone, Copy, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Role {
    Advisor,
    Visualizer,
}

#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub(crate) struct Assignment {
    pub(super) parent: String,
    pub(super) generation: String,
    pub(super) availability: i64,
    pub(super) position: i64,
    pub(super) role: Role,
}

#[derive(Debug, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "snake_case")]
enum Command {
    Ready,
    Message,
    Pause,
    Resume,
    Stop,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Order {
    generation: String,
    availability: i64,
    position: i64,
    child: String,
    child_generation: String,
    child_availability: i64,
    child_position: i64,
    operation: String,
    command: Command,
    text: Option<String>,
}

pub(super) fn actor(b: &Binding) -> &'static str {
    match b.assignment.as_ref().map(|w| w.role) {
        None => "manager",
        Some(Role::Advisor) => "advisor",
        Some(Role::Visualizer) => "visualizer",
    }
}

pub(super) fn parent<'a>(run: &'a str, b: &'a Binding) -> &'a str {
    b.assignment.as_ref().map_or(run, |job| &job.parent)
}

fn root(db: &Connection, run: &str, generation: &str) -> Result<Authority> {
    let a = lookup(db, run)?.context("manager_session_inactive")?;
    ensure!(
        a.binding.host == "manager"
            && a.binding.assignment.is_none()
            && a.generation == generation
            && a.revoked.is_none()
            && !paused(db, run)?,
        manager::refusal(run, "manager_session_inactive")
    );
    manager::check(db, run, &a.binding)?;
    owner_lease(db, run, &a)?;
    Ok(a)
}

pub(super) fn check_parent(db: &Connection, b: &Binding) -> Result<()> {
    if let Some(link) = &b.assignment {
        let parent = root(db, &link.parent, &link.generation)?;
        ensure!(
            parent.binding.host_session == b.host_session
                && parent.binding.cap_micros == b.cap_micros,
            "manager_parent_changed"
        );
    }
    Ok(())
}

// The ordinal belongs to this parent for the lifetime of the journal. Revoking
// a worker never renumbers or retargets later commands.
fn children(db: &Connection, run: &str) -> Result<Vec<(String, Option<i64>)>> {
    let mut stmt = db.prepare(
        "SELECT w.child,b.revoked FROM angel_workers w JOIN angel_bindings b ON b.run=w.child
          WHERE w.parent=? ORDER BY w.number LIMIT ?",
    )?;
    let rows = stmt
        .query_map(params![run, SESSION_LIMIT + 1], |r| {
            Ok((r.get(0)?, r.get(1)?))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    ensure!(rows.len() <= SESSION_LIMIT, "manager_session_limit");
    Ok(rows)
}

pub(super) fn allow_open(tx: &Transaction<'_>, run: &str, b: &Binding) -> Result<()> {
    let Some(link) = &b.assignment else {
        ensure!(!run.starts_with("mgr-task-"), "manager_assignment_required");
        return Ok(());
    };
    let name = run
        .strip_prefix("mgr-task-")
        .context("manager_worker_required")?;
    let (principal, id) = name.split_once('-').context("invalid_worker_identity")?;
    ensure!(
        principal.len() == 32
            && id.len() == 24
            && principal
                .bytes()
                .chain(id.bytes())
                .all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase()),
        "invalid_worker_identity"
    );
    let parent = root(tx, &link.parent, &link.generation)?;
    ensure!(
        parent.binding.host_session == b.host_session
            && b.cap_micros > 0
            && b.cap_micros == parent.binding.cap_micros
            && parent.position == link.position
            && availability(tx, &link.parent)? == link.availability,
        manager::refusal(run, "manager_session_changed")
    );
    let workers = children(tx, &link.parent)?;
    ensure!(
        workers.len() < SESSION_LIMIT
            && workers
                .iter()
                .filter(|(_, closed)| closed.is_none())
                .count()
                < OPEN_LIMIT,
        manager::refusal(run, "manager_agent_limit")
    );
    ensure!(
        workers.iter().all(|(child, _)| child
            .strip_prefix("mgr-task-")
            .is_some_and(|s| s.starts_with(principal))),
        manager::refusal(run, "manager_account_changed")
    );
    ensure!(
        budget::available(tx, run, b)?,
        manager::refusal(run, "manager_cap_exhausted")
    );
    tx.execute(
        "INSERT INTO angel_workers(parent,child,number) VALUES(?,?,?)",
        params![link.parent, run, workers.len() + 1],
    )?;
    fact(
        tx,
        &link.parent,
        "manager.assigned",
        json!({"child":run,"agent":link.role,"number":workers.len()+1}),
    )?;
    Ok(())
}

pub(super) fn fence_children(
    tx: &Transaction<'_>,
    run: &str,
    b: &Binding,
    withdraw: bool,
) -> Result<()> {
    if b.host != "manager" || b.assignment.is_some() {
        return Ok(());
    }
    for (child, closed) in children(tx, run)? {
        if closed.is_some() {
            continue;
        }
        let a = lookup(tx, &child)?.context("manager_worker_missing")?;
        if withdraw {
            revoke(tx, &child, &a.generation)?;
        } else {
            pause(tx, &child, &a.generation, true)?;
        }
    }
    Ok(())
}

/// Fence queued deliveries and interrupt admitted work in the same commit.
/// An interrupted provider step retains its hold until accounting is known.
pub(super) fn cancel_active(
    tx: &Transaction<'_>,
    run: &str,
    request: &Request,
) -> Result<Vec<(String, String)>> {
    use crate::turn_actor::JobPhase;
    use engine_core::lifecycle::CancelReason;
    let target = match request {
        Request::ManagerOrder { order }
            if matches!(order.command, Command::Stop | Command::Pause) =>
        {
            order.child.as_str()
        }
        Request::Pause { paused: true, .. } | Request::Revoke { .. } => run,
        _ => return Ok(Vec::new()),
    };
    let mut stmt = tx.prepare(
        "SELECT j.run,j.id,j.seq FROM angel_bindings b
         JOIN angel_events e ON e.run=b.run AND e.position=b.position
         JOIN jobs j ON j.run=b.run AND j.id=e.turn
         LEFT JOIN angel_pauses p ON p.run=b.run
         WHERE (b.run=?1 OR json_extract(b.config,'$.assignment.parent')=?1)
           AND json_extract(b.config,'$.host')='manager'
           AND (b.revoked IS NOT NULL OR p.paused=1) AND j.phase=?2 LIMIT ?3",
    )?;
    let active = stmt
        .query_map(
            params![target, JobPhase::Running.as_str(), SESSION_LIMIT + 2],
            |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, i64>(2)?,
                ))
            },
        )?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    ensure!(active.len() <= SESSION_LIMIT + 1, "manager_session_limit");
    let mut stopped = Vec::new();
    for (worker, turn, seq) in active {
        crate::turn_lifecycle::stop(tx, &worker, &turn, seq, seq, CancelReason::User)?;
        stopped.push((worker, turn));
    }
    Ok(stopped)
}

// Pin voice commands to the recipient and turn, not to transient streaming
// progress. A second digest refreshes the card when the same turn finishes.
pub(super) fn clocks(db: &Connection, run: &str) -> Result<(Option<String>, Option<String>)> {
    let mut stmt=db.prepare("SELECT b.run,b.position,p.seq, e.outcome,q.status,t.result IS NOT NULL
        FROM angel_bindings b LEFT JOIN angel_pauses p USING(run)
        LEFT JOIN angel_events e ON e.run=b.run AND e.position=b.position
        LEFT JOIN input_queue q ON q.run=b.run AND q.id=e.turn
        LEFT JOIN turns t ON t.run=b.run AND t.id=e.turn
        WHERE json_extract(b.config,'$.assignment.parent')=? AND b.revoked IS NULL ORDER BY b.run LIMIT ?")?;
    let mut rows = stmt.query(params![run, OPEN_LIMIT + 1])?;
    let mut state = Vec::new();
    let mut activity = Vec::new();
    while let Some(r) = rows.next()? {
        state.push((
            r.get::<_, String>(0)?,
            r.get::<_, i64>(1)?,
            r.get::<_, Option<i64>>(2)?,
        ));
        activity.push((
            r.get::<_, Option<String>>(3)?,
            r.get::<_, Option<String>>(4)?,
            r.get::<_, bool>(5)?,
        ));
    }
    ensure!(state.len() <= OPEN_LIMIT, "manager_agent_limit");
    if state.is_empty() {
        Ok((None, None))
    } else {
        Ok((
            Some(digest(&serde_json::to_vec(&state)?)),
            Some(digest(&serde_json::to_vec(&(state, activity))?)),
        ))
    }
}

pub(super) fn roster(tx: &Transaction<'_>, run: &str, generation: &str) -> Result<Value> {
    let p = root(tx, run, generation)?;
    let mut result = Vec::new();
    for (index, (child, closed)) in children(tx, run)?.into_iter().enumerate() {
        if closed.is_some() {
            continue;
        }
        let a = lookup(tx, &child)?.context("manager_worker_missing")?;
        let link = a
            .binding
            .assignment
            .as_ref()
            .context("manager_worker_missing")?;
        ensure!(
            link.generation == p.generation && link.parent == run,
            "manager_parent_changed"
        );
        // A crash before the local receipt is saved leaves an unclaimed,
        // unspendable run. A retry of the exact start finishes the binding.
        if owner_lease(tx, &child, &a).is_err() {
            if a.position < 0 {
                continue;
            }
            anyhow::bail!("manager_worker_disconnected");
        }
        manager::check(tx, &child, &a.binding)?;
        let history = manager::history(tx, &child)?;
        let last = history.first();
        let goal: Option<String> = tx
            .query_row(
                "SELECT json_extract(input,'$.text') FROM angel_events
            WHERE run=? AND position=0",
                [&child],
                |r| r.get(0),
            )
            .optional()?;
        let state = if paused(tx, &child)? {
            "paused"
        } else {
            last.and_then(|item| item["status"].as_str())
                .unwrap_or("ready")
        };
        result.push(json!({"number":index+1, "run":child, "role":link.role, "generation":a.generation,
            "availability":availability(tx,&child)?, "position":a.position,"state":state,"goal":goal,"latest":last}));
    }
    let (revision, activity) = clocks(tx, run)?;
    Ok(
        json!({"workers":result,"revision":revision,"activity":activity,"generation":generation,
        "availability":availability(tx,run)?,"position":p.position}),
    )
}

/// Supply only routing metadata. Worker output and the brief never become
/// instructions to the Manager, even when a worker proposes a follow-up.
pub(super) fn context(tx: &Transaction<'_>, run: &str, generation: &str) -> Result<Option<Value>> {
    if clocks(tx, run)?.0.is_none() {
        return Ok(None);
    }
    let current = roster(tx, run, generation)?;
    let entries = current["workers"]
        .as_array()
        .context("manager_roster_invalid")?;
    Ok(Some(Value::Array(
        entries
            .iter()
            .map(|worker| {
                json!({
                    "number":worker["number"],"role":worker["role"],"state":worker["state"]
                })
            })
            .collect(),
    )))
}

pub(super) fn order(tx: &Transaction<'_>, run: &str, o: &Order) -> Result<Value> {
    let p = root(tx, run, &o.generation)?;
    ensure!(
        hex_digest(&o.operation)
            && p.position == o.position
            && availability(tx, run)? == o.availability,
        manager::refusal(run, "manager_session_changed")
    );
    let signature = digest(&serde_json::to_vec(o)?);
    if let Some((prior, reply)) = tx
        .query_row(
            "SELECT signature,receipt FROM angel_orders WHERE run=? AND operation=?",
            params![run, o.operation],
            |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)),
        )
        .optional()?
    {
        ensure!(
            signature == prior,
            manager::refusal(run, "manager_operation_conflict")
        );
        let mut receipt: Value = serde_json::from_str(&reply)?;
        receipt["replayed"] = json!(true);
        return Ok(receipt);
    }
    let a = lookup(tx, &o.child)?.context("manager_worker_missing")?;
    ensure!(
        a.binding
            .assignment
            .as_ref()
            .is_some_and(|link| link.parent == run && link.generation == p.generation)
            && a.generation == o.child_generation
            && a.revoked.is_none()
            && a.position == o.child_position
            && availability(tx, &o.child)? == o.child_availability,
        manager::refusal(run, "manager_worker_changed")
    );
    ensure!(
        o.text.is_some() == (o.command == Command::Message),
        "invalid_manager_order"
    );
    let receipt = match o.command {
        Command::Ready => {
            ensure!(
                a.position == -1 && !paused(tx, &o.child)?,
                manager::refusal(run, "manager_worker_changed")
            );
            owner_lease(tx, &o.child, &a)?;
            json!({"status":"ready"})
        }
        Command::Message => manager::dispatch(
            tx,
            &o.child,
            &manager::Message {
                generation: a.generation,
                availability: o.child_availability,
                position: o.child_position,
                operation: digest(format!("{}\0{}", o.operation, o.child).as_bytes()),
                text: o.text.clone().context("missing_manager_message")?,
            },
            true,
        )?,
        Command::Pause => pause(tx, &o.child, &a.generation, true)?,
        Command::Resume => pause(tx, &o.child, &a.generation, false)?,
        Command::Stop => revoke(tx, &o.child, &a.generation)?,
    };
    let seq = fact(
        tx,
        run,
        "manager.order",
        json!({"child":o.child,"command":o.command,"operation":o.operation}),
    )?;
    let response = json!({"child":o.child,"agent":actor(&a.binding),"command":o.command,"seq":seq,
        "receipt":receipt,"replayed":false});
    tx.execute(
        "INSERT INTO angel_orders VALUES(?,?,?,?)",
        params![
            run,
            o.operation,
            signature,
            serde_json::to_string(&response)?
        ],
    )?;
    Ok(response)
}
