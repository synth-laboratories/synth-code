import AppKit

/// Clamp a Temper UI description to at most 7 clean words (Grok Build style).
func clampSevenWords(_ raw: String) -> String {
  let words = raw.split(whereSeparator: \.isWhitespace).prefix(7)
  return words.joined(separator: " ")
}

/// One live runtime monitor from `monitors_v1` / `monitor_control_v1`.
struct RunningMonitorItem: Equatable {
  let id: String
  let owner: String
  let status: String
  let description: String
  let summary: String
  let fireCount: Int
  let paused: Bool

  init?(_ row: Object) {
    guard let id = row["id"] as? String, !id.isEmpty else { return nil }
    self.id = id
    owner = row["owner"] as? String ?? "core"
    status = row["status"] as? String ?? "running"
    let rawDesc = (row["description"] as? String) ?? (row["label"] as? String) ?? ""
    description = clampSevenWords(rawDesc)
    summary = row["summary"] as? String ?? ""
    fireCount = (row["fire_count"] as? NSNumber)?.intValue ?? 0
    paused = row["paused"] as? Bool ?? (status.lowercased() == "paused")
  }

  var displayDescription: String {
    if !description.isEmpty { return description }
    let fallback = summary.isEmpty ? id : summary
    return clampSevenWords(fallback)
  }

  /// A requested watcher can be waiting for approval even when it has no pause flag.
  enum State: String {
    case running, pending, paused, unknown

    var label: String {
      switch self {
      case .running: "running"
      case .pending: "pending"
      case .paused: "paused"
      case .unknown: "unavailable"
      }
    }

    var appearance: (icon: String, tone: StateTone) {
      switch self {
      case .running: return ("dot.radiowaves.left.and.right", .accent)
      case .pending: return ("clock", .warn)
      case .paused: return ("pause.circle", .muted)
      case .unknown: return ("questionmark.circle", .muted)
      }
    }
  }

  var state: State {
    paused ? .paused : State(rawValue: status.lowercased()) ?? .unknown
  }
}

/// One live Temper deadline wakeup timer from `wakes` (or an active sleep command fallback).
struct ScheduledWakeItem: Equatable, Sendable {
  let role: String
  let key: String
  let dueMs: Int64
  let kind: String
  let label: String
  let description: String
  let summary: String

  init?(_ row: Object) {
    guard let role = row["role"] as? String, !role.isEmpty,
          let key = row["key"] as? String, !key.isEmpty,
          let due = (row["due_ms"] as? NSNumber)?.int64Value, due > 0 else { return nil }
    self.role = role
    self.key = key
    self.dueMs = due
    self.kind = row["kind"] as? String ?? "deadline"
    self.label = row["label"] as? String ?? ""
    self.description = clampSevenWords((row["description"] as? String) ?? "")
    self.summary = row["summary"] as? String ?? ""
  }

  init(
    role: String,
    key: String,
    dueMs: Int64,
    kind: String = "deadline",
    label: String = "",
    description: String = "",
    summary: String = ""
  ) {
    self.role = role
    self.key = key
    self.dueMs = dueMs
    self.kind = kind
    self.label = label
    self.description = clampSevenWords(description)
    self.summary = summary
  }

  var isCore: Bool { role.lowercased() == "core" }

  /// Canonical wake kind: `"signal"`, `"cadence"`, `"monitor"`, `"shell_sleep"`, or `"deadline"`.
  var normalizedKind: String {
    let raw = kind.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    let lowerKey = key.lowercased()
    if raw == "signal" || lowerKey.hasPrefix("signal:") { return "signal" }
    if raw == "cadence" || lowerKey == "cadence" || lowerKey.hasPrefix("cadence:") { return "cadence" }
    if raw == "monitor" || lowerKey.hasPrefix("monitor:") { return "monitor" }
    if raw == "shell_sleep" || lowerKey == "shell-sleep" { return "shell_sleep" }
    return raw.isEmpty ? "deadline" : raw
  }

  var kindBadge: String {
    switch normalizedKind {
    case "signal": return "Signal"
    case "cadence": return "Cadence"
    case "monitor": return "Monitor"
    case "shell_sleep": return "Sleep"
    default: return "Deadline"
    }
  }

  var readableLabel: String {
    if !description.isEmpty { return description }
    let trimmed = label.trimmingCharacters(in: .whitespacesAndNewlines)
    if !trimmed.isEmpty { return clampSevenWords(trimmed) }
    let lower = key.lowercased()
    if lower == "cadence" || lower.hasPrefix("cadence:") { return "Check-in" }
    if lower == "signal:approval.pending>10min" { return "Approval waiting > 10 min" }
    if lower.hasPrefix("signal:") {
      return clampSevenWords(String(key.dropFirst("signal:".count)).replacingOccurrences(of: ".", with: " "))
    }
    if lower.hasPrefix("monitor:") {
      return clampSevenWords(String(key.dropFirst("monitor:".count)))
    }
    return clampSevenWords(key)
  }

  var actionVerb: String {
    switch normalizedKind {
    case "signal": return "Watch"
    case "cadence": return "Check-in"
    case "monitor": return "Monitor"
    case "shell_sleep": return "Wait"
    default: return "Wake"
    }
  }

  func remainingSeconds(now: Date = Date()) -> Int {
    let diff = Double(dueMs) / 1000.0 - now.timeIntervalSince1970
    return max(0, Int(ceil(diff)))
  }

  func clockTimeString() -> String {
    let date = Date(timeIntervalSince1970: Double(dueMs) / 1000.0)
    let fmt = DateFormatter()
    fmt.dateStyle = .none
    fmt.timeStyle = .short
    return fmt.string(from: date)
  }

  static func formatCountdown(_ seconds: Int) -> String {
    if seconds <= 0 { return "now" }
    if seconds < 60 { return "\(seconds)s" }
    let mins = seconds / 60
    let rem = seconds % 60
    if mins < 60 { return rem == 0 ? "\(mins)m" : "\(mins)m \(rem)s" }
    let hrs = mins / 60
    let remMins = mins % 60
    return remMins == 0 ? "\(hrs)h" : "\(hrs)h \(remMins)m"
  }
}

/// Right-aligned monitors & Temper wakeup countdown bar above the composer, mirroring side agents below.
@MainActor
final class MonitorsBar: NSView {
  override var isFlipped: Bool { true }

  var onHeightChanged: (() -> Void)?
  var onWakeNow: ((ScheduledWakeItem) -> Void)?
  private(set) var items = [RunningMonitorItem]()
  private(set) var wakes = [ScheduledWakeItem]()
  var isEmpty: Bool { items.isEmpty && activeWakes.isEmpty }
  private(set) var expanded = false

  private var builtWidth: CGFloat = 0
  private var builtExpanded = false
  private var builtRowCap: Int = 6
  private var firstRow = 0
  private var countdownTimer: Timer?

  private let headerHeight: CGFloat = 26
  private let rowHeight: CGFloat = 34
  private let maxVisibleRows = 6
  private let maxExpandedWidth: CGFloat = 450
  var oneRowHeight: CGFloat { headerHeight + rowHeight + 5 }

  private var activeWakes: [ScheduledWakeItem] {
    let nowMs = Int64(Date().timeIntervalSince1970 * 1000.0)
    return wakes.filter { $0.dueMs > nowMs - 2000 }.sorted { a, b in
      if a.isCore != b.isCore { return a.isCore }
      return a.dueMs < b.dueMs
    }
  }

  var nextCoreWake: ScheduledWakeItem? {
    activeWakes.first(where: \.isCore)
  }

  override init(frame: NSRect) {
    super.init(frame: frame)
    wantsLayer = true
    isHidden = true
    setAccessibilityElement(true)
    setAccessibilityRole(.group)
    setAccessibilityIdentifier("monitors.bar")
    setAccessibilityLabel("Monitors and wakeups")
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { fatalError("Use init(frame:)") }

  isolated deinit {
    countdownTimer?.invalidate()
  }

  @discardableResult
  func update(_ next: [RunningMonitorItem], wakes nextWakes: [ScheduledWakeItem] = []) -> Bool {
    guard next != items || nextWakes != wakes else { return false }
    items = next
    wakes = nextWakes
    if isEmpty { expanded = false; firstRow = 0 }
    builtWidth = 0
    isHidden = isEmpty
    syncCountdownTimer()
    if isEmpty {
      subviews.forEach { $0.removeFromSuperview() }
    }
    return true
  }

  private static let visibilityEvents = [
    NSWindow.didChangeOcclusionStateNotification,
    NSWindow.didMiniaturizeNotification,
    NSWindow.didDeminiaturizeNotification,
  ]

  override func viewWillMove(toWindow newWindow: NSWindow?) {
    if let window {
      for event in Self.visibilityEvents {
        NotificationCenter.default.removeObserver(self, name: event, object: window)
      }
    }
    super.viewWillMove(toWindow: newWindow)
  }

  override func viewDidMoveToWindow() {
    super.viewDidMoveToWindow()
    if let window {
      for event in Self.visibilityEvents {
        NotificationCenter.default.addObserver(
          self, selector: #selector(windowVisibilityChanged(_:)), name: event, object: window)
      }
    }
    refreshCountdownVisibility()
  }

  @objc private func windowVisibilityChanged(_ notification: Notification) {
    guard let changed = notification.object as? NSWindow, changed === window else { return }
    refreshCountdownVisibility()
  }

  override func viewDidHide() {
    super.viewDidHide()
    syncCountdownTimer()
  }

  override func viewDidUnhide() {
    super.viewDidUnhide()
    refreshCountdownVisibility()
  }

  private var countdownVisible: Bool {
    guard let window, window.isVisible, !window.isMiniaturized,
          window.occlusionState.contains(.visible) else { return false }
    return !isHiddenOrHasHiddenAncestor
  }

  private func refreshCountdownVisibility() {
    syncCountdownTimer()
    // A wake may have expired while the window was hidden.
    if countdownVisible && !wakes.isEmpty { tickCountdown() }
  }

  private func syncCountdownTimer() {
    let hasLiveWake = countdownVisible && !activeWakes.isEmpty
    if hasLiveWake && countdownTimer == nil {
      countdownTimer = Timer.scheduledTimer(withTimeInterval: 1.0, repeats: true) { [weak self] _ in
        Task { @MainActor [weak self] in self?.tickCountdown() }
      }
    } else if !hasLiveWake, let timer = countdownTimer {
      timer.invalidate()
      countdownTimer = nil
    }
  }

  private func tickCountdown() {
    guard countdownVisible else { syncCountdownTimer(); return }
    if activeWakes.isEmpty {
      syncCountdownTimer()
      if isEmpty {
        isHidden = true
        subviews.forEach { $0.removeFromSuperview() }
        onHeightChanged?()
        return
      }
    }
    guard builtWidth > 40 else { return }
    if !expanded && collapsedWidth() != builtWidth {
      builtWidth = 0
      onHeightChanged?()
      return
    }
    let width = builtWidth
    let cap = builtRowCap
    let card = builtExpanded
    builtWidth = 0
    rebuild(width: width, rowCap: cap, showCard: card)
  }

  func preferredSize(maxWidth: CGFloat, maxHeight: CGFloat? = nil) -> NSSize {
    guard !isEmpty, maxWidth > 80 else { return .zero }
    let rowCap = effectiveRowCap(maxHeight: maxHeight)
    let effectiveExpanded = expanded && rowCap > 0
    let w = effectiveExpanded ? min(maxWidth, maxExpandedWidth) : min(maxWidth, collapsedWidth())
    if builtWidth != w || builtExpanded != effectiveExpanded || builtRowCap != rowCap || subviews.isEmpty {
      rebuild(width: w, rowCap: rowCap, showCard: effectiveExpanded)
    }
    return NSSize(width: w, height: effectiveExpanded ? preferredHeightOnly(rowCap: rowCap) : headerHeight)
  }

  private func effectiveRowCap(maxHeight: CGFloat?) -> Int {
    guard let maxHeight else { return maxVisibleRows }
    let room = max(0, maxHeight - headerHeight - 5)
    return Int(min(CGFloat(maxVisibleRows), floor(room / rowHeight)))
  }

  func setExpanded(_ value: Bool) {
    guard expanded != value else { return }
    expanded = value
    if !expanded { firstRow = 0 }
    builtWidth = 0
    onHeightChanged?()
  }

  override func viewDidChangeEffectiveAppearance() {
    super.viewDidChangeEffectiveAppearance()
    if !isEmpty && builtWidth > 40 {
      let w = builtWidth
      let cap = builtRowCap
      let card = builtExpanded
      builtWidth = 0
      rebuild(width: w, rowCap: cap, showCard: card)
    }
  }

  private var headingParts: (name: String, note: String, tone: StateTone) {
    if let coreWake = nextCoreWake {
      let secs = coreWake.remainingSeconds()
      let rem = ScheduledWakeItem.formatCountdown(secs)
      let when = secs <= 0 ? "due now" : "in \(rem)"
      let desc = coreWake.readableLabel
      let name = desc.isEmpty ? (secs <= 0 ? "Waking now" : "Wakes in \(rem)") : "\(coreWake.actionVerb) \(desc)"
      let note = items.isEmpty
        ? " · \(when)"
        : " · \(when) · \(items.count) monitor" + (items.count == 1 ? "" : "s")
      return (name, note, .accent)
    }
    if !items.isEmpty {
      if items.count == 1, let only = items.first {
        return ("Monitor \(only.displayDescription)", " · \(only.state.label)", only.state.appearance.tone)
      }
      var counts = [RunningMonitorItem.State: Int]()
      for item in items { counts[item.state, default: 0] += 1 }
      let states: [RunningMonitorItem.State] = [.pending, .running, .paused, .unknown]
      let notes = states.compactMap { state in counts[state].map { "\($0) \(state.label)" } }
      let tone: StateTone = counts[.pending] != nil ? .warn : counts[.running] != nil ? .accent : .muted
      return ("\(items.count) monitors", " · " + notes.joined(separator: " · "), tone)
    }
    let live = activeWakes
    if let first = live.first {
      let secs = first.remainingSeconds()
      let rem = ScheduledWakeItem.formatCountdown(secs)
      let when = secs <= 0 ? "due now" : "in \(rem)"
      if live.count == 1 {
        return ("\(first.actionVerb) \(first.readableLabel)", " · \(when)", .accent)
      }
      let noun = "\(live.count) wakeups"
      return (noun, " · \(when)", .accent)
    }
    return ("Watchers", "", .muted)
  }

  private func headingAttributedString(space: CGFloat? = nil) -> NSAttributedString {
    let parts = headingParts
    let title = NSMutableAttributedString(string: " " + parts.name, attributes: [
      .font: NSFont.monospacedDigitSystemFont(ofSize: 13, weight: builtExpanded ? .medium : .regular),
      .foregroundColor: builtExpanded ? WorkspaceType.body : WorkspaceType.sidebar,
    ])
    for (index, note) in parts.note.components(separatedBy: " · ").dropFirst().enumerated() {
      let color = index == 0 && parts.tone != .muted ? parts.tone.color : WorkspaceType.muted
      let suffix = NSAttributedString(string: " · " + note, attributes: [
        .font: NSFont.monospacedDigitSystemFont(ofSize: 13, weight: .regular), .foregroundColor: color,
      ])
      if let space, index > 0 && title.size().width + suffix.size().width + 30 > space { break }
      title.append(suffix)
    }
    return title
  }

  private func collapsedWidth() -> CGFloat {
    ceil(headingAttributedString().size().width) + 34
  }

  private func toggleExpanded() {
    setExpanded(!expanded)
  }

  private var totalRowCount: Int {
    activeWakes.count + items.count
  }

  private func preferredHeightOnly(rowCap: Int = 6) -> CGFloat {
    let limit = max(1, min(maxVisibleRows, rowCap))
    let shown = min(totalRowCount, limit)
    return headerHeight + 1 + CGFloat(shown) * rowHeight + 4
  }

  private func rebuild(width: CGFloat, rowCap: Int = 6, showCard: Bool? = nil) {
    let limit = max(0, min(maxVisibleRows, rowCap))
    let renderCard = showCard ?? (expanded && limit > 0)
    builtWidth = width
    builtExpanded = renderCard
    builtRowCap = limit
    subviews.forEach { $0.removeFromSuperview() }
    guard !isEmpty else { return }

    if !renderCard {
      let btn = makeHeaderButton(width: width)
      btn.frame = NSRect(x: 0, y: 0, width: width, height: headerHeight)
      addSubview(btn)
      return
    }

    let totalH = preferredHeightOnly(rowCap: limit)
    let card = FlippedMonitorBox(frame: NSRect(x: 0, y: 0, width: width, height: totalH))
    card.wantsLayer = true
    card.layer?.cornerRadius = 11
    card.layer?.borderWidth = 1
    card.layer?.masksToBounds = true
    effectiveAppearance.performAsCurrentDrawingAppearance {
      card.layer?.backgroundColor = NSColor.controlBackgroundColor.cgColor
      card.layer?.borderColor = NSColor.labelColor.withAlphaComponent(0.12).cgColor
    }

    // Reserve the same space on the last page. Moving the controls as the owner reads is
    // particularly disruptive when the composer and an approval share the bottom edge.
    let live = activeWakes
    let count = live.count + items.count
    guard count > 0, limit > 0 else { return }
    firstRow = min(firstRow, count - 1) / limit * limit
    let end = min(count, firstRow + limit)
    let pager = count > limit ? addPager(to: card, width: width, end: end, total: count) : 0
    let headerWidth = max(0, width - 16 - pager)
    let headerBtn = makeHeaderButton(width: headerWidth)
    headerBtn.frame = NSRect(x: 8, y: 0, width: headerWidth, height: headerHeight)
    card.addSubview(headerBtn)

    let rule = NSView(frame: NSRect(x: 0, y: headerHeight, width: width, height: 1))
    rule.wantsLayer = true
    effectiveAppearance.performAsCurrentDrawingAppearance {
      rule.layer?.backgroundColor = NSColor.labelColor.withAlphaComponent(0.08).cgColor
    }
    card.addSubview(rule)

    for index in firstRow..<end {
      let divider = index > firstRow
      let row = index < live.count
        ? buildWakeRow(live[index], width: width, showDivider: divider)
        : buildMonitorRow(items[index - live.count], width: width, showDivider: divider)
      row.frame.origin = NSPoint(x: 0, y: headerHeight + 2 + CGFloat(index - firstRow) * rowHeight)
      card.addSubview(row)
    }
    addSubview(card)
  }

  /// Only visible rows get native views. The range and its controls live in the header
  /// so even a single available row is enough to inspect every monitor.
  private func addPager(to card: NSView, width: CGFloat, end: Int, total: Int) -> CGFloat {
    let span = end == firstRow + 1 ? "\(end)" : "\(firstRow + 1)–\(end)"
    let range = label("\(span) of \(total)", secondary: true)
    range.setAccessibilityIdentifier("monitors.range")
    range.font = .monospacedDigitSystemFont(ofSize: 11.5, weight: .regular)
    range.alignment = .right
    let space = min(max(0, width - 145), ceil(range.intrinsicContentSize.width) + 4)
    range.frame = NSRect(x: width - 62 - space, y: 5, width: space, height: 16)
    card.addSubview(range)
    for forward in [false, true] {
      let name = forward ? "Next" : "Previous"
      let button = Button("") { [weak self] in self?.page(forward: forward) }
      button.isBordered = false
      button.image = NSImage(systemSymbolName: forward ? "chevron.right" : "chevron.left", accessibilityDescription: nil)?
        .withSymbolConfiguration(.init(pointSize: 11, weight: .medium))
      button.imagePosition = .imageOnly
      button.contentTintColor = WorkspaceType.body
      button.setAccessibilityIdentifier(forward ? "monitors.next" : "monitors.previous")
      button.setAccessibilityLabel("\(name) monitors")
      button.toolTip = "\(name) monitors"
      button.isEnabled = forward ? end < total : firstRow > 0
      button.frame = NSRect(x: width - (forward ? 30 : 56), y: 0, width: 26, height: 26)
      card.addSubview(button)
    }
    return space + 58
  }

  private func page(forward: Bool) {
    guard builtExpanded, builtRowCap > 0 else { return }
    let next = firstRow + (forward ? builtRowCap : -builtRowCap)
    guard next >= 0, next < totalRowCount else { return }
    let focused = (window?.firstResponder as? NSView)?.isDescendant(of: self) == true
    firstRow = next
    rebuild(width: builtWidth, rowCap: builtRowCap, showCard: true)
    if focused {
      let buttons = subviews.first?.subviews.compactMap { $0 as? Button }.filter { $0.isEnabled } ?? []
      let id = forward ? "monitors.next" : "monitors.previous"
      if let keep = buttons.first(where: { $0.accessibilityIdentifier() == id }) ?? buttons.first {
        window?.makeFirstResponder(keep)
      }
    }
  }

  private func makeHeaderButton(width: CGFloat) -> Button {
    let parts = headingParts
    let btn = Button(parts.name + parts.note) { [weak self] in self?.toggleExpanded() }
    btn.isBordered = false
    btn.attributedTitle = headingAttributedString(space: width)
    btn.image = NSImage(systemSymbolName: builtExpanded ? "chevron.down" : "chevron.right", accessibilityDescription: nil)?
      .withSymbolConfiguration(.init(pointSize: 10, weight: .medium))
    btn.imagePosition = .imageLeading
    btn.imageHugsTitle = true
    btn.alignment = .left
    btn.contentTintColor = WorkspaceType.muted
    btn.setAccessibilityIdentifier("monitors.toggle")
    btn.lineBreakMode = .byTruncatingTail
    btn.setAccessibilityLabel((builtExpanded ? "Hide " : "Show ") + parts.name + parts.note)
    btn.setAccessibilityValue(builtExpanded ? "Expanded" : "Collapsed")
    btn.toolTip = parts.name + parts.note
    btn.frame = NSRect(x: 0, y: 0, width: width, height: headerHeight)
    return btn
  }

  private func buildWakeRow(_ wake: ScheduledWakeItem, width: CGFloat, showDivider: Bool) -> NSView {
    let row = FlippedMonitorBox(frame: NSRect(x: 0, y: 0, width: width, height: rowHeight))
    let rem = ScheduledWakeItem.formatCountdown(wake.remainingSeconds())
    let clock = wake.clockTimeString()
    let kind = wake.normalizedKind
    let readable = wake.readableLabel
    row.setAccessibilityElement(true)
    row.setAccessibilityRole(.group)
    row.setAccessibilityIdentifier("wakes.item.\(wake.role).\(wake.key)")
    row.setAccessibilityLabel("\(wake.kindBadge) \(wake.role) · \(readable) · in \(rem) (\(clock))")

    if showDivider {
      let div = NSView(frame: NSRect(x: 10, y: 0, width: max(0, width - 20), height: 1))
      div.wantsLayer = true
      effectiveAppearance.performAsCurrentDrawingAppearance {
        div.layer?.backgroundColor = NSColor.labelColor.withAlphaComponent(0.06).cgColor
      }
      row.addSubview(div)
    }

    let (symbolName, toneColor): (String, NSColor) = {
      switch kind {
      case "signal": return ("bolt.badge.clock", StateTone.warn.color)
      case "cadence": return ("arrow.clockwise", WorkspaceType.muted)
      case "monitor": return ("dot.radiowaves.left.and.right", StateTone.accent.color)
      case "shell_sleep": return ("hourglass", WorkspaceType.muted)
      default: return (wake.isCore ? "moon.zzz" : "clock", StateTone.accent.color)
      }
    }()

    let icon = NSImageView()
    icon.image = NSImage(systemSymbolName: symbolName, accessibilityDescription: nil)?
      .withSymbolConfiguration(.init(pointSize: 11, weight: .medium))
    icon.contentTintColor = toneColor
    icon.frame = NSRect(x: 10, y: 5, width: 14, height: 14)
    row.addSubview(icon)

    var rightEdge = width - 10
    if wake.isCore, let onWakeNow {
      let wakeBtn = Button("Wake now") { onWakeNow(wake) }
      wakeBtn.isBordered = false
      wakeBtn.font = .systemFont(ofSize: 11, weight: .medium)
      wakeBtn.contentTintColor = StateTone.accent.color
      wakeBtn.wantsLayer = true
      wakeBtn.layer?.cornerRadius = 5
      effectiveAppearance.performAsCurrentDrawingAppearance {
        wakeBtn.layer?.backgroundColor = StateTone.accent.color.withAlphaComponent(0.12).cgColor
      }
      let bw: CGFloat = 66
      wakeBtn.frame = NSRect(x: rightEdge - bw, y: 7, width: bw, height: 20)
      wakeBtn.setAccessibilityIdentifier("wakes.wake_now")
      row.addSubview(wakeBtn)
      rightEdge -= (bw + 6)
    }

    let countLbl = label("in \(rem)")
    countLbl.font = .monospacedDigitSystemFont(ofSize: 11, weight: .medium)
    countLbl.textColor = kind == "signal" ? StateTone.warn.color : StateTone.accent.color
    countLbl.alignment = .right
    let countW = min(72, ceil(countLbl.intrinsicContentSize.width) + 6)
    countLbl.frame = NSRect(x: rightEdge - countW, y: 4, width: countW, height: 15)
    row.addSubview(countLbl)

    let badge = NSTextField(labelWithString: wake.kindBadge)
    badge.font = .systemFont(ofSize: 9.5, weight: .semibold)
    badge.textColor = toneColor
    badge.alignment = .center
    badge.wantsLayer = true
    badge.layer?.cornerRadius = 4
    effectiveAppearance.performAsCurrentDrawingAppearance {
      badge.layer?.backgroundColor = toneColor.withAlphaComponent(0.13).cgColor
    }
    let badgeW = min(56, ceil(badge.intrinsicContentSize.width) + 10)
    let badgeX = rightEdge - countW - badgeW - 4
    badge.frame = NSRect(x: badgeX, y: 4, width: badgeW, height: 14)
    badge.setAccessibilityIdentifier("wakes.kind.\(kind)")
    row.addSubview(badge)

    let verbAttr = NSMutableAttributedString(string: wake.actionVerb + " ", attributes: [
      .font: NSFont.systemFont(ofSize: 12, weight: .semibold),
      .foregroundColor: toneColor,
    ])
    verbAttr.append(NSAttributedString(string: readable, attributes: [
      .font: NSFont.systemFont(ofSize: 12, weight: .regular),
      .foregroundColor: WorkspaceType.body,
    ]))
    let titleLbl = label("")
    titleLbl.attributedStringValue = verbAttr
    titleLbl.lineBreakMode = .byTruncatingTail
    titleLbl.toolTip = "\(wake.actionVerb) \(readable) (\(wake.role) · \(wake.key))"
    titleLbl.frame = NSRect(x: 28, y: 3, width: max(40, badgeX - 34), height: 15)
    row.addSubview(titleLbl)

    let rolePrefix = wake.isCore ? "Core" : wake.role.capitalized
    let subText = "\(rolePrefix) · wakes at \(clock)"
    let subLbl = label(subText, secondary: true)
    subLbl.font = .systemFont(ofSize: 11, weight: .regular)
    subLbl.lineBreakMode = .byTruncatingTail
    subLbl.frame = NSRect(x: 28, y: 18, width: max(40, rightEdge - 34), height: 14)
    row.addSubview(subLbl)

    return row
  }

  private func buildMonitorRow(_ item: RunningMonitorItem, width: CGFloat, showDivider: Bool) -> NSView {
    let row = FlippedMonitorBox(frame: NSRect(x: 0, y: 0, width: width, height: rowHeight))
    row.setAccessibilityElement(true)
    row.setAccessibilityRole(.group)
    row.setAccessibilityIdentifier("monitors.item." + item.id)
    let status = item.state
    let detail = [item.owner.capitalized, item.summary, item.id].filter { !$0.isEmpty }.joined(separator: " · ")
    let activity = item.fireCount > 0 ? " · Fired \(item.fireCount)" : ""
    row.setAccessibilityLabel("\(item.displayDescription) · \(status.label)\(activity) · \(detail)")

    if showDivider {
      let div = NSView(frame: NSRect(x: 10, y: 0, width: max(0, width - 20), height: 1))
      div.wantsLayer = true
      effectiveAppearance.performAsCurrentDrawingAppearance {
        div.layer?.backgroundColor = NSColor.labelColor.withAlphaComponent(0.06).cgColor
      }
      row.addSubview(div)
    }

    let icon = NSImageView()
    icon.image = NSImage(systemSymbolName: status.appearance.icon, accessibilityDescription: nil)?
      .withSymbolConfiguration(.init(pointSize: 11, weight: .medium))
    icon.contentTintColor = status.appearance.tone.color
    icon.frame = NSRect(x: 10, y: 5, width: 14, height: 14)
    row.addSubview(icon)

    let statusLbl = label(status.label.capitalized)
    statusLbl.font = .systemFont(ofSize: 11, weight: .medium)
    statusLbl.textColor = status.appearance.tone.color
    statusLbl.alignment = .right
    let statusW = min(96, ceil(statusLbl.intrinsicContentSize.width) + 6)
    statusLbl.frame = NSRect(x: width - statusW - 10, y: 4, width: statusW, height: 15)
    row.addSubview(statusLbl)

    let desc = item.displayDescription
    let titleLbl = label(desc)
    titleLbl.font = .systemFont(ofSize: 12, weight: .medium)
    titleLbl.lineBreakMode = .byTruncatingTail
    titleLbl.toolTip = "\(desc)\n\(detail)\(activity)"
    titleLbl.frame = NSRect(x: 28, y: 3, width: max(40, width - 28 - statusW - 16), height: 15)
    row.addSubview(titleLbl)

    let subText = "\(item.owner.capitalized)\(activity) · \(item.summary.isEmpty ? item.id : item.summary)"
    let subLbl = label(subText, secondary: true)
    subLbl.font = .systemFont(ofSize: 11, weight: .regular)
    subLbl.lineBreakMode = .byTruncatingTail
    subLbl.toolTip = detail + activity
    subLbl.frame = NSRect(x: 28, y: 18, width: max(40, width - 38), height: 14)
    row.addSubview(subLbl)

    return row
  }
}

@MainActor
private final class FlippedMonitorBox: NSView {
  override var isFlipped: Bool { true }
}
