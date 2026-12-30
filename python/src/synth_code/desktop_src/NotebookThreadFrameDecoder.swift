import AppKit

/// Computes non-overlapping geometry for the ChangeQueueBar + MonitorsBar stack above the composer.
@MainActor
enum ComposerTopBarLayout {
  struct Result: Equatable {
    let changeQueueFrame: NSRect
    let monitorsFrame: NSRect
    let changeQueueReserve: CGFloat
    let monitorsReserve: CGFloat
    let topBarReserve: CGFloat
    let stacked: Bool
  }

  /// Resolves vertical and horizontal placement so wakeup bar + change queue + queued messages
  /// never collide with each other, the transcript, the header bar, or the composer (including at 700 pt height).
  static func resolve(
    composerWidth: CGFloat,
    composerMinX: CGFloat,
    composerMinY: CGFloat,
    queueStripH: CGFloat,
    availableVerticalBudget: CGFloat,
    changeQueueBar: ChangeQueueBar,
    monitorsBar: MonitorsBar
  ) -> Result {
    let showQueue = !changeQueueBar.isHidden && !changeQueueBar.isEmpty
    let showMonitors = !monitorsBar.isHidden && !monitorsBar.isEmpty
    guard showQueue || showMonitors else {
      return Result(
        changeQueueFrame: .zero,
        monitorsFrame: .zero,
        changeQueueReserve: 0,
        monitorsReserve: 0,
        topBarReserve: 0,
        stacked: false
      )
    }

    let safeBudget = max(0, availableVerticalBudget)
    let gap: CGFloat = 8

    // First probe natural sizes without clamping to decide whether stacking is required.
    let rawQueueH: CGFloat = showQueue ? changeQueueBar.preferredHeight(maxWidth: composerWidth) : 0
    let rawQueueW: CGFloat = showQueue ? changeQueueBar.maxContentWidth : 0
    let rawMonitorsSize: NSSize = showMonitors ? monitorsBar.preferredSize(maxWidth: composerWidth) : .zero

    // Side-by-side is only safe when monitors is collapsed, no queued messages card is open,
    // and there is at least 12 pt of horizontal separation.
    let canSideBySide = showQueue && showMonitors
      && !monitorsBar.expanded
      && changeQueueBar.queuedMessages.isEmpty
      && (rawQueueW + rawMonitorsSize.width + 16 <= composerWidth)
    let stacked = showQueue && showMonitors && !canSideBySide

    var finalQueueH = rawQueueH
    var finalMonitorsSize = rawMonitorsSize

    if stacked {
      // Split the vertical budget between changeQueueBar and monitorsBar so both remain readable
      // and never push into the header or transcript at compact window heights (e.g. 700 pt).
      let reserveOverhead = queueStripH + gap * 2
      let contentBudget = max(52, safeBudget - reserveOverhead)
      if rawQueueH + rawMonitorsSize.height > contentBudget {
        let monitorsBudget = monitorsBar.expanded
          ? max(26, min(rawMonitorsSize.height, floor(contentBudget * 0.45)))
          : min(rawMonitorsSize.height, 26)
        let queueBudget = max(26, contentBudget - monitorsBudget)
        finalQueueH = changeQueueBar.preferredHeight(maxWidth: composerWidth, maxHeight: queueBudget)
        let remainingForMonitors = max(26, contentBudget - finalQueueH)
        finalMonitorsSize = monitorsBar.preferredSize(maxWidth: composerWidth, maxHeight: remainingForMonitors)
      }
    } else if showQueue {
      let maxQ = max(26, safeBudget - queueStripH - gap)
      if rawQueueH > maxQ {
        finalQueueH = changeQueueBar.preferredHeight(maxWidth: composerWidth, maxHeight: maxQ)
      }
    } else if showMonitors {
      let maxM = max(26, safeBudget - gap)
      if rawMonitorsSize.height > maxM {
        finalMonitorsSize = monitorsBar.preferredSize(maxWidth: composerWidth, maxHeight: maxM)
      }
    }

    let changeQueueReserve: CGFloat = showQueue && finalQueueH > 0 ? finalQueueH + queueStripH + gap : 0
    let monitorsReserve: CGFloat = showMonitors && finalMonitorsSize.height > 0 ? finalMonitorsSize.height + gap : 0
    let topBarReserve: CGFloat = stacked
      ? (changeQueueReserve + monitorsReserve)
      : max(changeQueueReserve, monitorsReserve)

    let changeQueueFrame: NSRect
    if showQueue && finalQueueH > 0 {
      let queueW: CGFloat = (!stacked && showMonitors && finalMonitorsSize.width > 0)
        ? max(0, min(rawQueueW > 0 ? rawQueueW : composerWidth, composerWidth - finalMonitorsSize.width - 12))
        : composerWidth
      changeQueueFrame = NSRect(
        x: composerMinX,
        y: composerMinY - queueStripH - 6 - finalQueueH,
        width: queueW,
        height: finalQueueH
      )
    } else {
      changeQueueFrame = .zero
    }

    let monitorsFrame: NSRect
    if showMonitors && finalMonitorsSize.height > 0 {
      let monY = stacked
        ? composerMinY - changeQueueReserve - 6 - finalMonitorsSize.height
        : composerMinY - 6 - finalMonitorsSize.height
      monitorsFrame = NSRect(
        x: composerMinX + composerWidth - finalMonitorsSize.width - 4,
        y: monY,
        width: finalMonitorsSize.width,
        height: finalMonitorsSize.height
      )
    } else {
      monitorsFrame = .zero
    }

    return Result(
      changeQueueFrame: changeQueueFrame,
      monitorsFrame: monitorsFrame,
      changeQueueReserve: changeQueueReserve,
      monitorsReserve: monitorsReserve,
      topBarReserve: topBarReserve,
      stacked: stacked
    )
  }
}
