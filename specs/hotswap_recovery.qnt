// A viewer may restart after the engine captures its initial snapshot but
// before delivery. Journal, view state, and approvals can advance separately.
module hotswap_recovery {
  type Frame = {seq: int, view: int, running: bool, approval: bool}
  type Session = {
    engine: Frame, screen: Frame, snapshot: Frame, snapshotClient: int,
    client: int, screenClient: int, attached: bool, ready: bool, restarts: int,
    commitsWhileDetached: bool, ignoredOldSnapshot: bool
  }

  var session: Session

  pure val empty = {seq: 0, view: 0, running: false, approval: false}
  pure val initial = {seq: 1, view: 0, running: true, approval: false}

  action init = session' = {
    engine: initial, screen: initial, snapshot: empty, snapshotClient: 0,
    client: 1, screenClient: 1, attached: true, ready: true, restarts: 0,
    commitsWhileDetached: false, ignoredOldSnapshot: false
  }

  action requestApproval = all {
    session.engine.seq == 1,
    session' = {
      ...session, engine: { ...session.engine, seq: 2, approval: true },
      commitsWhileDetached: session.commitsWhileDetached or not(session.attached)
    }
  }

  action resolveApproval = all {
    session.engine.approval,
    session' = {
      ...session, engine: { ...session.engine, seq: 3, approval: false },
      commitsWhileDetached: session.commitsWhileDetached or not(session.attached)
    }
  }

  action finishTurn = all {
    session.engine.seq == 3,
    session' = {
      ...session, engine: { ...session.engine, seq: 4, running: false },
      commitsWhileDetached: session.commitsWhileDetached or not(session.attached)
    }
  }

  action editLayout = all {
    session.engine.view < 2,
    session' = {
      ...session, engine: { ...session.engine, view: session.engine.view + 1 },
      commitsWhileDetached: session.commitsWhileDetached or not(session.attached)
    }
  }

  action capture = all {
    session.attached and session.snapshotClient == 0,
    session' = { ...session, snapshot: session.engine, snapshotClient: session.client }
  }

  action restart = all {
    session.attached and session.restarts < 2,
    session' = {
      ...session, attached: false, ready: false, client: session.client + 1,
      restarts: session.restarts + 1, screen: empty
    }
  }

  action reattach = all {
    not(session.attached),
    session' = { ...session, attached: true }
  }

  action receiveSnapshot = all {
    session.attached and session.snapshotClient != 0,
    val current = session.snapshotClient == session.client
    val applies = current and not(session.ready)
    session' = {
      ...session,
      screen: if (applies) session.snapshot else session.screen,
      screenClient: if (applies) session.snapshotClient else session.screenClient,
      ready: session.ready or applies, snapshotClient: 0,
      ignoredOldSnapshot: session.ignoredOldSnapshot or not(current)
    }
  }

  action liveUpdate = all {
    session.ready,
    session' = { ...session, screen: session.engine }
  }

  action step = any {
    requestApproval, resolveApproval, finishTurn, editLayout, capture, restart, reattach,
    receiveSnapshot, liveUpdate, session' = session
  }

  val engineKeepsTurn = session.engine.running == (session.engine.seq < 4)
  val engineKeepsApproval = session.engine.approval == (session.engine.seq == 2)
  val attachMatchesFresh =
    (session.ready and session.screen.seq == session.engine.seq and
      session.screen.view == session.engine.view) implies session.screen == session.engine
  val noStaleInstall = session.ready implies (session.attached and session.screenClient == session.client)
  val recoversAfterDetachedCommit = session.restarts > 0 and session.commitsWhileDetached and
    session.ready and session.screen == session.engine and session.screen.running and
    session.screen.approval and session.screen.view > 0
  val oldSnapshotCrossesExec = session.ignoredOldSnapshot
}
