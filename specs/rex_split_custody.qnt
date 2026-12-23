// The effect owner and Rex can both move after dispatch. A timeout leaves the
// operation unresolved even when the pane is visible. Only a qualifying
// inspect result authorizes another send or a successful custody receipt.
module rex_split_custody {
  type Custody = {
    open: str, close: str, pendingOpen: bool, pendingClose: bool,
    panes: int, renamed: bool, sends: int, provenAbsent: int,
    closedRenamed: bool, timedOut: bool, inspected: bool,
    atomicCustody: bool
  }

  var custody: Custody

  action init = {
    nondet atomic = oneOf(Set(true, false))
    custody' = {
      open: "approved", close: "idle", pendingOpen: false, pendingClose: false,
      panes: 0, renamed: false, sends: 0, provenAbsent: 0,
      closedRenamed: false, timedOut: false, inspected: false,
      atomicCustody: atomic
    }
  }

  action dispatchOpen = all {
    custody.open == "approved",
    custody.sends < 2,
    custody' = { ...custody, open: "dispatching", pendingOpen: true, sends: custody.sends + 1 }
  }

  action rexCreates = all {
    custody.pendingOpen,
    custody' = { ...custody, pendingOpen: false, panes: custody.panes + 1 }
  }

  action rexDropsOpen = all {
    custody.pendingOpen,
    custody' = { ...custody, pendingOpen: false }
  }

  action timeoutOpen = all {
    custody.open == "dispatching",
    custody' = { ...custody, open: "in_doubt", timedOut: true }
  }

  action receiptOpen = all {
    custody.open == "dispatching",
    custody.panes > 0,
    custody' = { ...custody, open: "succeeded" }
  }

  action inspectOpen = all {
    custody.open == "in_doubt",
    not(custody.pendingOpen),
    val closedAbsent = custody.panes == 0 and custody.atomicCustody
    custody' = {
      ...custody,
      open: if (custody.panes > 0) "succeeded" else
        if (closedAbsent) "approved" else "in_doubt",
      provenAbsent: custody.provenAbsent + (if (closedAbsent) 1 else 0),
      inspected: true
    }
  }

  action dispatchClose = all {
    custody.atomicCustody,
    custody.open == "succeeded",
    custody.close == "idle",
    custody.panes > 0 and not(custody.renamed),
    custody' = { ...custody, close: "dispatching", pendingClose: true }
  }

  action refuseUnsupportedClose = all {
    not(custody.atomicCustody),
    custody.open == "succeeded",
    custody.close == "idle",
    custody.panes > 0,
    custody' = { ...custody, close: "unsupported" }
  }

  action rename = all {
    custody.panes > 0 and not(custody.renamed),
    custody' = { ...custody, renamed: true }
  }

  // This comparison happens at effect execution, after any intervening rename.
  action rexSettlesClose = all {
    custody.pendingClose,
    val removes = not(custody.renamed)
    custody' = {
      ...custody,
      panes: if (removes) custody.panes - 1 else custody.panes,
      closedRenamed: custody.closedRenamed or (removes and custody.renamed),
      pendingClose: false
    }
  }

  action timeoutClose = all {
    custody.close == "dispatching",
    custody' = { ...custody, close: "in_doubt", timedOut: true }
  }

  action inspectClose = all {
    custody.close == "in_doubt",
    not(custody.pendingClose),
    custody' = { ...custody, close: if (custody.panes > 0) "refused" else "succeeded", inspected: true }
  }

  action receiptClose = all {
    custody.close == "dispatching",
    not(custody.pendingClose),
    custody' = { ...custody, close: if (custody.panes > 0) "refused" else "succeeded" }
  }

  action step = any {
    dispatchOpen, rexCreates, rexDropsOpen, timeoutOpen, receiptOpen, inspectOpen,
    dispatchClose, refuseUnsupportedClose, rename,
    rexSettlesClose, timeoutClose, inspectClose, receiptClose,
    custody' = custody
  }

  val noBlindRetry = custody.sends <= custody.provenAbsent + 1
  val noDuplicatePane = custody.panes >= 0 and custody.panes <= 1
  val renamedPaneSurvives = not(custody.closedRenamed)
  val installedCapabilityFence = custody.atomicCustody or (
    not(custody.pendingClose) and custody.provenAbsent == 0
      and Set("idle", "unsupported").contains(custody.close)
  )
  val installedRefusesClose = not(custody.atomicCustody) and custody.close == "unsupported"
  val installedMissingStaysInDoubt = not(custody.atomicCustody) and custody.inspected
    and custody.panes == 0 and custody.open == "in_doubt"
  val timeoutThenLookup = custody.timedOut and custody.inspected and custody.open == "succeeded"
  val provenRetry = custody.timedOut and custody.provenAbsent == 1 and custody.sends == 2
  val renameRacesClose = custody.renamed and custody.close == "refused"
}
