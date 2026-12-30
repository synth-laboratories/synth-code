import AppKit

/// Current subagents above the composer. The scrollable drawer keeps the complete roster.
@MainActor
final class SubagentsBar: NSView {
  override var isFlipped: Bool { true }

  var onHeightChanged: (() -> Void)?
  var onShowAll: (() -> Void)?
  var onSelectSubagent: ((Desktop.Agent) -> Void)?
  var onStopSubagent: ((Desktop.Agent) -> Void)?

  /// Eviction policy keeping the live bar focused on current subagents:
  /// - Running or approval-waiting subagents are never evicted.
  /// - Terminal subagents finished within `recentWindow` (10m) stay visible (capped at 4 when live
  ///   subagents exist, or 5 when idle).
  /// - When no subagents are live and all finished >10m ago, up to 3 stay visible for `idleGraceWindow` (30m),
  ///   then evict to archived history in the full drawer.
  /// - Subagents lacking any timestamp (e.g. unit-test fixtures) are treated as fresh.
  static let recentWindow: TimeInterval = 10 * 60
  static let idleGraceWindow: TimeInterval = 30 * 60
  static let maxRecentWithLive = 4
  static let maxRecentIdle = 5
  static let maxGraceIdle = 3

  static func lastActivityDate(for agent: Desktop.Agent) -> Date? {
    if let raw = agent.progress["last_at"]?.trimmingCharacters(in: .whitespacesAndNewlines),
       let secs = Double(raw), secs > 0 {
      return Date(timeIntervalSince1970: secs)
    }
    return agent.since
  }

  static func partitionCurrentAndArchived(
    _ subagents: [Desktop.Agent],
    now: Date = Date(),
    clearedBefore: Date? = nil
  ) -> (current: [Desktop.Agent], archived: [Desktop.Agent]) {
    let regular = subagents.filter { !$0.side && !$0.swarm && !$0.boxWorkflow }
    let live = regular.filter { !$0.settled }
      .inOrder(of: { $0.state.urgency }, newest: { lastActivityDate(for: $0) })
    let terminal = regular.filter(\.settled)
      .sorted { lhs, rhs in
        let lDate = lastActivityDate(for: lhs)
        let rDate = lastActivityDate(for: rhs)
        switch (lDate, rDate) {
        case let (l?, r?): return l > r
        case (_?, nil): return true
        case (nil, _?): return false
        case (nil, nil): return false
        }
      }

    var recent = [Desktop.Agent]()
    var grace = [Desktop.Agent]()
    var archived = [Desktop.Agent]()
    for agent in terminal {
      let ts = lastActivityDate(for: agent)
      if let clearedBefore, let ts, ts <= clearedBefore {
        archived.append(agent)
        continue
      }
      if clearedBefore != nil, ts == nil {
        archived.append(agent)
        continue
      }
      guard let ts else {
        recent.append(agent)
        continue
      }
      let age = max(0, now.timeIntervalSince(ts))
      if age <= recentWindow {
        recent.append(agent)
      } else if age <= idleGraceWindow {
        grace.append(agent)
      } else {
        archived.append(agent)
      }
    }

    var keptTerminal = [Desktop.Agent]()
    if !live.isEmpty {
      let cap = maxRecentWithLive
      keptTerminal = Array(recent.prefix(cap))
      archived.insert(contentsOf: recent.dropFirst(cap) + grace, at: 0)
    } else if !recent.isEmpty {
      let cap = maxRecentIdle
      keptTerminal = Array(recent.prefix(cap))
      archived.insert(contentsOf: recent.dropFirst(cap) + grace, at: 0)
    } else if !grace.isEmpty {
      let cap = maxGraceIdle
      keptTerminal = Array(grace.prefix(cap))
      archived.insert(contentsOf: grace.dropFirst(cap), at: 0)
    }
    return (live + keptTerminal, archived)
  }

  private(set) var items = [Desktop.Agent]()
  private(set) var archivedItems = [Desktop.Agent]()
  private var allSubagents = [Desktop.Agent]()
  private var clearedBefore: Date?
  var isEmpty: Bool { items.isEmpty }
  var showsDetail: Bool {
    guard !isEmpty else { return false }
    if expanded { return true }
    return !items.contains(where: \.needsApproval) && items.contains(where: \.running)
  }
  private(set) var expanded = false

  private var builtWidth: CGFloat = 0
  private var builtExpanded = false
  private var builtRowCap = 6
  private var elapsedTimer: Timer?
  private weak var headerButton: Button?
  private var elapsedLabels = [String: NSTextField]()

  private let headerHeight: CGFloat = 26
  private let telemetryHeight: CGFloat = 24
  private let rowHeight: CGFloat = 40
  private let maxVisibleRows = 6
  private let maxExpandedWidth: CGFloat = 520

  override init(frame: NSRect) {
    super.init(frame: frame)
    wantsLayer = true
    isHidden = true
    setAccessibilityElement(true)
    setAccessibilityRole(.group)
    setAccessibilityIdentifier("subagents.bar")
    setAccessibilityLabel("Subagents")
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { fatalError("Use init(frame:)") }

  isolated deinit {
    elapsedTimer?.invalidate()
  }

  @discardableResult
  func update(_ subagents: [Desktop.Agent]) -> Bool {
    let regular = subagents.filter { !$0.side && !$0.swarm && !$0.boxWorkflow }
    let partitioned = Self.partitionCurrentAndArchived(regular, clearedBefore: clearedBefore)
    let changed = partitioned.current != items || partitioned.archived != archivedItems || regular != allSubagents
    guard changed else { return false }
    allSubagents = regular
    items = partitioned.current
    archivedItems = partitioned.archived
    syncElapsedTimer()
    if isEmpty { expanded = false }
    builtWidth = 0
    if isEmpty || superview == nil { isHidden = isEmpty }
    if isEmpty {
      headerButton = nil
      elapsedLabels.removeAll()
      subviews.forEach { $0.removeFromSuperview() }
    }
    return true
  }

  private func clearFinished() {
    clearedBefore = Date()
    let partitioned = Self.partitionCurrentAndArchived(allSubagents, clearedBefore: clearedBefore)
    items = partitioned.current
    archivedItems = partitioned.archived
    if isEmpty {
      expanded = false
      isHidden = true
      headerButton = nil
      elapsedLabels.removeAll()
      subviews.forEach { $0.removeFromSuperview() }
    }
    builtWidth = 0
    onHeightChanged?()
  }

  func setExpanded(_ value: Bool) {
    guard expanded != value else { return }
    expanded = value
    builtWidth = 0
    onHeightChanged?()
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

  override func viewDidChangeEffectiveAppearance() {
    super.viewDidChangeEffectiveAppearance()
    if !isEmpty && builtWidth > 40 {
      let (w, cap, card) = (builtWidth, builtRowCap, builtExpanded)
      builtWidth = 0
      rebuild(width: w, rowCap: cap, showCard: card)
    }
  }

  override func viewDidMoveToWindow() {
    super.viewDidMoveToWindow()
    syncElapsedTimer()
  }

  override func viewDidHide() {
    super.viewDidHide()
    syncElapsedTimer()
  }

  override func viewDidUnhide() {
    super.viewDidUnhide()
    syncElapsedTimer()
    tickElapsed()
  }

  private func syncElapsedTimer() {
    let hasRunning = window != nil && !isHiddenOrHasHiddenAncestor && items.contains(where: \.running)
    if hasRunning && elapsedTimer == nil {
      elapsedTimer = Timer.scheduledTimer(withTimeInterval: 1.0, repeats: true) { [weak self] _ in
        Task { @MainActor [weak self] in self?.tickElapsed() }
      }
    } else if !hasRunning, let timer = elapsedTimer {
      timer.invalidate()
      elapsedTimer = nil
    }
  }

  private func tickElapsed() {
    guard !isEmpty else {
      syncElapsedTimer()
      return
    }
    guard !isHiddenOrHasHiddenAncestor else { return }
    let now = Date()
    if let btn = headerButton {
      let parts = headingParts(now: now)
      btn.attributedTitle = headingAttributedString(now: now)
      btn.setAccessibilityLabel((expanded ? "Hide " : "Show ") + parts.name + parts.note)
      btn.toolTip = parts.name + parts.note
    }
    for agent in items where agent.running {
      elapsedLabels[agent.id]?.stringValue = Self.elapsedText(for: agent, now: now) ?? ""
    }
  }

  private func hasFooterBar(limit: Int) -> Bool {
    items.count > limit || !archivedItems.isEmpty || items.contains(where: \.settled)
  }

  private func effectiveRowCap(maxHeight: CGFloat?) -> Int {
    let total = items.count
    guard total > 0 else { return 0 }
    guard let maxHeight else { return min(maxVisibleRows, total) }
    let summaryH = aggregateTelemetrySummary() == nil ? 0 : telemetryHeight + 1
    guard maxHeight >= headerHeight + 1 + summaryH + rowHeight + 4 else { return 0 }
    let footerReserve: CGFloat = hasFooterBar(limit: min(maxVisibleRows, total)) ? 22 : 0
    let room = maxHeight - headerHeight - summaryH - 5
    if total <= maxVisibleRows, room >= CGFloat(total) * rowHeight + footerReserve { return total }
    return max(0, min(maxVisibleRows, Int(floor((room - 22) / rowHeight))))
  }

  private func preferredHeightOnly(rowCap: Int = 6) -> CGFloat {
    let total = items.count
    let limit = max(1, min(maxVisibleRows, rowCap))
    let shown = min(total, limit)
    let summaryH: CGFloat = aggregateTelemetrySummary() == nil ? 0 : telemetryHeight + 1
    let footerH: CGFloat = hasFooterBar(limit: limit) ? 22 : 0
    return headerHeight + 1 + summaryH + CGFloat(shown) * rowHeight + footerH + 4
  }

  private func toggleExpanded() {
    guard builtRowCap > 0 else { onShowAll?(); return }
    expanded.toggle()
    builtWidth = 0
    onHeightChanged?()
  }

  private func headingParts(now: Date = Date()) -> (name: String, note: String, tone: StateTone) {
    let waitingCount = items.filter(\.needsApproval).count
    if waitingCount > 0 {
      let waiting = waitingCount == 1 ? "1 needs you" : "\(waitingCount) need you"
      return ("Subagents \(items.count)", " · " + waiting, .warn)
    }
    let runningItems = items.filter(\.running)
    // Live TPM only aggregates actively running subagents, never historical completed ones.
    let liveTpm = runningItems.reduce(0) { $0 + (Self.intMetric($1, key: "tpm") ?? 0) }
    if let lead = runningItems.first {
      let desc = Self.displayDescription(for: lead)
      var noteParts = [String]()
      if let elapsed = Self.elapsedText(for: lead, now: now), !elapsed.isEmpty { noteParts.append(elapsed) }
      if runningItems.count > 1 { noteParts.append("+\(runningItems.count - 1) running") }
      if liveTpm > 0 { noteParts.append("\(Self.formatCompact(liveTpm)) TPM" + (runningItems.count > 1 ? " total" : "")) }
      let note = noteParts.isEmpty ? "" : " · " + noteParts.joined(separator: " · ")
      return ("Running · \(desc)", note, .accent)
    }
    let failedCount = items.filter(\.failed).count
    if failedCount > 0 { return ("Subagents \(items.count)", " · \(failedCount) failed", .err) }
    if let active = items.first(where: { !$0.settled }) {
      return ("Subagents \(items.count)", " · " + active.status, .muted)
    }
    return ("Subagents \(items.count)", " · finished", .muted)
  }

  private func headingAttributedString(now: Date = Date()) -> NSAttributedString {
    let parts = headingParts(now: now)
    let title = NSMutableAttributedString(string: " " + parts.name, attributes: [
      .font: NSFont.monospacedDigitSystemFont(ofSize: 13, weight: expanded ? .medium : .regular),
      .foregroundColor: expanded ? WorkspaceType.body : WorkspaceType.sidebar,
    ])
    title.append(NSAttributedString(string: parts.note, attributes: [
      .font: NSFont.monospacedDigitSystemFont(ofSize: 13, weight: .regular),
      .foregroundColor: parts.tone == .muted ? WorkspaceType.muted : parts.tone.color,
    ]))
    return title
  }

  private func collapsedWidth() -> CGFloat {
    ceil(headingAttributedString().size().width) + 32
  }

  private func rebuild(width: CGFloat, rowCap: Int = 6, showCard: Bool? = nil) {
    let limit = max(0, min(maxVisibleRows, rowCap))
    let renderCard = showCard ?? (expanded && limit > 0)
    builtWidth = width
    builtExpanded = renderCard
    builtRowCap = limit
    headerButton = nil
    elapsedLabels.removeAll()
    subviews.forEach { $0.removeFromSuperview() }
    guard !isEmpty else { return }

    let now = Date()
    if !renderCard {
      let btn = makeHeaderButton(width: width, now: now)
      headerButton = btn
      addSubview(btn)
      return
    }

    let card = FlippedSubagentBox(frame: NSRect(x: 0, y: 0, width: width, height: preferredHeightOnly(rowCap: limit)))
    card.wantsLayer = true
    card.layer?.cornerRadius = 11
    card.layer?.borderWidth = 1
    card.layer?.masksToBounds = true
    effectiveAppearance.performAsCurrentDrawingAppearance {
      card.layer?.backgroundColor = NSColor.controlBackgroundColor.cgColor
      card.layer?.borderColor = NSColor.labelColor.withAlphaComponent(0.12).cgColor
    }

    let btn = makeHeaderButton(width: width - 16, now: now)
    btn.frame.origin.x = 8
    headerButton = btn
    card.addSubview(btn)

    let rule = NSView(frame: NSRect(x: 0, y: headerHeight, width: width, height: 1))
    rule.wantsLayer = true
    effectiveAppearance.performAsCurrentDrawingAppearance {
      rule.layer?.backgroundColor = NSColor.labelColor.withAlphaComponent(0.08).cgColor
    }
    card.addSubview(rule)

    var y = headerHeight + 1
    if let summary = aggregateTelemetrySummary() {
      let strip = NSView(frame: NSRect(x: 0, y: y, width: width, height: telemetryHeight))
      strip.wantsLayer = true
      strip.setAccessibilityIdentifier("subagents.telemetry")
      effectiveAppearance.performAsCurrentDrawingAppearance {
        strip.layer?.backgroundColor = NSColor.labelColor.withAlphaComponent(0.035).cgColor
      }
      let lbl = label(summary.line, secondary: true)
      lbl.font = .monospacedDigitSystemFont(ofSize: 11, weight: .medium)
      lbl.textColor = WorkspaceType.muted
      lbl.lineBreakMode = .byTruncatingTail
      lbl.toolTip = summary.tooltip
      lbl.frame = NSRect(x: 12, y: (telemetryHeight - 14) / 2, width: max(40, width - 24), height: 14)
      strip.addSubview(lbl)
      card.addSubview(strip)
      y += telemetryHeight

      let subRule = NSView(frame: NSRect(x: 0, y: y, width: width, height: 1))
      subRule.wantsLayer = true
      effectiveAppearance.performAsCurrentDrawingAppearance {
        subRule.layer?.backgroundColor = NSColor.labelColor.withAlphaComponent(0.06).cgColor
      }
      card.addSubview(subRule)
      y += 1
    } else {
      y += 1
    }

    for (index, agent) in items.prefix(limit).enumerated() {
      let row = buildRow(agent, width: width, showDivider: index > 0, now: now)
      row.frame.origin = NSPoint(x: 0, y: y)
      card.addSubview(row)
      y += rowHeight
    }

    if hasFooterBar(limit: limit) {
      var reserved: CGFloat = 12
      if items.count > limit || !archivedItems.isEmpty {
        let all = Button("View all · \(allSubagents.count)") { [weak self] in self?.onShowAll?() }
        all.setAccessibilityIdentifier("subagents.all")
        all.isBordered = false
        all.font = .systemFont(ofSize: 11, weight: .medium)
        all.contentTintColor = Ink.mint
        let bw = ceil(all.fittingSize.width) + 6
        all.frame = NSRect(x: 12, y: y + 2, width: bw, height: 18)
        card.addSubview(all)
        reserved = all.frame.maxX + 8
      }
      if items.contains(where: \.settled) {
        let clearBtn = Button("Clear finished") { [weak self] in self?.clearFinished() }
        clearBtn.isBordered = false
        clearBtn.font = .systemFont(ofSize: 11, weight: .medium)
        clearBtn.contentTintColor = WorkspaceType.muted
        let cw = ceil(clearBtn.fittingSize.width) + 6
        clearBtn.frame = NSRect(x: width - 10 - cw, y: y + 2, width: cw, height: 18)
        if clearBtn.frame.minX >= reserved { card.addSubview(clearBtn) }
      }
    }
    addSubview(card)
  }

  private func makeHeaderButton(width: CGFloat, now: Date) -> Button {
    let parts = headingParts(now: now)
    let btn = Button(parts.name + parts.note) { [weak self] in self?.toggleExpanded() }
    btn.isBordered = false
    btn.attributedTitle = headingAttributedString(now: now)
    btn.image = NSImage(systemSymbolName: expanded ? "chevron.down" : "chevron.right", accessibilityDescription: nil)?
      .withSymbolConfiguration(.init(pointSize: 10, weight: .medium))
    btn.imagePosition = .imageLeading
    btn.imageHugsTitle = true
    btn.alignment = .left
    btn.contentTintColor = WorkspaceType.muted
    btn.setAccessibilityIdentifier("subagents.toggle")
    btn.setAccessibilityLabel((expanded ? "Hide " : "Show ") + parts.name + parts.note)
    btn.setAccessibilityValue(expanded ? "Expanded" : "Collapsed")
    btn.toolTip = parts.name + parts.note
    btn.frame = NSRect(x: 0, y: 0, width: width, height: headerHeight)
    return btn
  }

  private func buildRow(_ agent: Desktop.Agent, width: CGFloat, showDivider: Bool, now: Date) -> NSView {
    let desc = Self.displayDescription(for: agent)
    let (verb, tone) = Self.verbAndTone(for: agent)
    let elapsed = Self.elapsedText(for: agent, now: now) ?? ""

    let row = ClickableSubagentRow(frame: NSRect(x: 0, y: 0, width: width, height: rowHeight))
    row.onClick = { [weak self] in self?.onSelectSubagent?(agent) }
    row.setAccessibilityElement(true)
    row.setAccessibilityRole(.group)
    row.setAccessibilityIdentifier("subagents.row.\(agent.id)")
    row.setAccessibilityLabel(elapsed.isEmpty ? "\(verb) \(desc)" : "\(verb) \(desc) · \(elapsed)")

    if showDivider {
      let div = NSView(frame: NSRect(x: 10, y: 0, width: max(0, width - 20), height: 1))
      div.wantsLayer = true
      effectiveAppearance.performAsCurrentDrawingAppearance {
        div.layer?.backgroundColor = NSColor.labelColor.withAlphaComponent(0.06).cgColor
      }
      row.addSubview(div)
    }

    if agent.running {
      let spinner = NSProgressIndicator(frame: NSRect(x: 10, y: (rowHeight - 12) / 2, width: 12, height: 12))
      spinner.style = .spinning
      spinner.controlSize = .mini
      spinner.isIndeterminate = true
      spinner.startAnimation(nil)
      row.addSubview(spinner)
    } else {
      let dot = NSView(frame: NSRect(x: 12.5, y: (rowHeight - 7) / 2, width: 7, height: 7))
      dot.wantsLayer = true
      dot.layer?.cornerRadius = 3.5
      effectiveAppearance.performAsCurrentDrawingAppearance {
        dot.layer?.backgroundColor = tone.color.cgColor
      }
      row.addSubview(dot)
    }

    var rightEdge = width - 10
    if Self.canStop(agent), let onStopSubagent {
      let stopBtn = Button("Stop") { onStopSubagent(agent) }
      stopBtn.isBordered = false
      stopBtn.font = .systemFont(ofSize: 11, weight: .medium)
      stopBtn.contentTintColor = StateTone.err.color
      stopBtn.wantsLayer = true
      stopBtn.layer?.cornerRadius = 5
      effectiveAppearance.performAsCurrentDrawingAppearance {
        stopBtn.layer?.backgroundColor = StateTone.err.color.withAlphaComponent(0.12).cgColor
      }
      let bw: CGFloat = 44
      stopBtn.frame = NSRect(x: rightEdge - bw, y: (rowHeight - 20) / 2, width: bw, height: 20)
      stopBtn.setAccessibilityIdentifier("subagents.stop.\(agent.id)")
      stopBtn.setAccessibilityLabel("Stop \(desc)")
      row.addSubview(stopBtn)
      rightEdge -= (bw + 6)
    }

    if !elapsed.isEmpty || agent.running {
      let timeLbl = label(elapsed, secondary: true)
      timeLbl.font = .monospacedDigitSystemFont(ofSize: 11, weight: .regular)
      timeLbl.textColor = WorkspaceType.muted
      timeLbl.alignment = .right
      let timeW: CGFloat = 64
      timeLbl.frame = NSRect(x: rightEdge - timeW, y: (rowHeight - 15) / 2, width: timeW, height: 15)
      row.addSubview(timeLbl)
      elapsedLabels[agent.id] = timeLbl
      rightEdge -= (timeW + 6)
    }

    let titleAttr = NSMutableAttributedString(string: verb + " ", attributes: [
      .font: NSFont.systemFont(ofSize: 12, weight: .semibold),
      .foregroundColor: tone.color,
    ])
    titleAttr.append(NSAttributedString(string: desc, attributes: [
      .font: NSFont.systemFont(ofSize: 12, weight: .regular),
      .foregroundColor: WorkspaceType.body,
    ]))
    let titleLbl = label("")
    titleLbl.attributedStringValue = titleAttr
    titleLbl.lineBreakMode = .byTruncatingTail
    let meta = Self.rowMetaLine(for: agent)
    let tooltipParts = [agent.goal.isEmpty ? "\(agent.id) — \(desc)" : "\(agent.id) — \(agent.goal)", meta]
      .filter { !$0.isEmpty }
    titleLbl.toolTip = tooltipParts.joined(separator: "\n")
    if meta.isEmpty {
      titleLbl.frame = NSRect(x: 28, y: (rowHeight - 16) / 2, width: max(40, rightEdge - 28), height: 16)
    } else {
      titleLbl.frame = NSRect(x: 28, y: 5, width: max(40, rightEdge - 28), height: 15)
      let metaLbl = label(meta, secondary: true)
      metaLbl.font = .monospacedDigitSystemFont(ofSize: 10.5, weight: .regular)
      metaLbl.textColor = WorkspaceType.muted
      metaLbl.lineBreakMode = .byTruncatingTail
      metaLbl.frame = NSRect(x: 28, y: 21, width: max(40, rightEdge - 28), height: 14)
      row.addSubview(metaLbl)
    }
    row.addSubview(titleLbl)
    return row
  }

  private func aggregateTelemetrySummary() -> (line: String, tooltip: String)? {
    let scope = items
    var modelCounts = [String: Int]()
    var modelOrder = [String]()
    var liveTPM = 0
    var liveTPS = 0.0
    var totalTokens = 0
    var totalInput = 0
    var totalOutput = 0
    var totalSteps = 0

    for agent in scope {
      if let m = Self.modelDisplay(for: agent), !m.isEmpty {
        if modelCounts[m] == nil { modelOrder.append(m) }
        modelCounts[m, default: 0] += 1
      }
      if agent.running {
        liveTPM += Self.intMetric(agent, key: "tpm") ?? 0
        liveTPS += Self.doubleMetric(agent, key: "tps") ?? 0.0
      }
      totalTokens += Self.intMetric(agent, key: "total_tokens") ?? 0
      totalInput += Self.intMetric(agent, key: "input_tokens") ?? 0
      totalOutput += Self.intMetric(agent, key: "output_tokens") ?? 0
      totalSteps += Self.intMetric(agent, key: "steps") ?? 0
    }

    var parts = [String]()
    if !modelOrder.isEmpty {
      let modelsText = modelOrder.map { name -> String in
        let n = modelCounts[name] ?? 1
        return n > 1 ? "\(name) ×\(n)" : name
      }.joined(separator: ", ")
      parts.append(modelsText)
    }
    if liveTPM > 0 { parts.append("\(Self.formatCompact(liveTPM)) TPM") }
    if liveTPS >= 0.5 { parts.append("\(Self.formatTPS(liveTPS)) tok/s") }
    if totalTokens > 0 { parts.append("\(Self.formatCompact(totalTokens)) tok") }
    guard !parts.isEmpty else { return nil }

    var tipParts = parts
    if totalInput > 0 || totalOutput > 0 {
      tipParts.append("In \(Self.formatCompact(totalInput)) / Out \(Self.formatCompact(totalOutput))")
    }
    if totalSteps > 0 {
      tipParts.append("\(totalSteps) steps")
    }
    return (parts.joined(separator: " · "), tipParts.joined(separator: " · "))
  }

  static func modelDisplay(for agent: Desktop.Agent) -> String? {
    let raw = (agent.progress["model"] ?? agent.settings["model"] ?? "")
      .trimmingCharacters(in: .whitespacesAndNewlines)
    guard !raw.isEmpty, raw != "—" else { return nil }
    return WorkspaceType.modelName(raw)
  }

  static func intMetric(_ agent: Desktop.Agent, key: String) -> Int? {
    guard let raw = agent.progress[key]?.trimmingCharacters(in: .whitespacesAndNewlines),
          let val = Int(raw), val > 0 else { return nil }
    return val
  }

  static func doubleMetric(_ agent: Desktop.Agent, key: String) -> Double? {
    guard let raw = agent.progress[key]?.trimmingCharacters(in: .whitespacesAndNewlines),
          let val = Double(raw), val > 0 else { return nil }
    return val
  }

  static func formatCompact(_ value: Int) -> String {
    if value >= 1_000_000 { return String(format: "%.1fM", Double(value) / 1_000_000.0) }
    if value >= 10_000 { return String(format: "%.0fk", Double(value) / 1_000.0) }
    if value >= 1_000 { return String(format: "%.1fk", Double(value) / 1_000.0) }
    return "\(value)"
  }

  static func formatTPS(_ value: Double) -> String {
    value >= 10 ? "\(Int(value.rounded()))" : String(format: "%.1f", value)
  }

  static func rowMetaLine(for agent: Desktop.Agent) -> String {
    var parts = [String]()
    if let model = modelDisplay(for: agent) { parts.append(model) }
    if let tpm = intMetric(agent, key: "tpm") { parts.append("\(formatCompact(tpm)) TPM") }
    if let tps = doubleMetric(agent, key: "tps") { parts.append("\(formatTPS(tps)) tok/s") }
    if let total = intMetric(agent, key: "total_tokens") { parts.append("\(formatCompact(total)) tok") }
    return parts.joined(separator: " · ")
  }

  static func displayDescription(for agent: Desktop.Agent) -> String {
    if let saved = agent.progress["description"]?.trimmingCharacters(in: .whitespacesAndNewlines), !saved.isEmpty {
      return clampSevenWords(saved)
    }
    let name = agent.name.trimmingCharacters(in: .whitespacesAndNewlines)
    let goal = agent.goal.trimmingCharacters(in: .whitespacesAndNewlines)
    if !name.isEmpty && (name.lowercased() != agent.id.lowercased() || goal.isEmpty) { return clampSevenWords(name) }
    if !goal.isEmpty { return clampSevenWords(goal) }
    return clampSevenWords(agent.id)
  }

  static func verbAndTone(for agent: Desktop.Agent) -> (verb: String, tone: StateTone) {
    if agent.needsApproval { return ("Needs you", .warn) }
    if agent.running { return ("Running", .accent) }
    let lower = agent.status.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    if ["stopped", "cancelled", "canceled", "denied", "superseded", "restarted", "run closed"].contains(lower) {
      return ("Stopped", .muted)
    }
    if agent.failed { return ("Failed", .err) }
    if agent.finished { return ("Done", .ok) }
    return (agent.state.word, agent.state.tone)
  }

  static func canStop(_ agent: Desktop.Agent) -> Bool {
    agent.running || agent.needsApproval
  }

  static func elapsedText(for agent: Desktop.Agent, now: Date = Date()) -> String? {
    if agent.running, let started = agent.started {
      return formatElapsed(max(0, Int(now.timeIntervalSince(started))))
    }
    if let ms = agent.elapsed, ms >= 0 { return formatElapsed(ms / 1000) }
    if let fallback = agent.progress["elapsed"]?.trimmingCharacters(in: .whitespacesAndNewlines), !fallback.isEmpty {
      return fallback
    }
    return nil
  }

  static func formatElapsed(_ seconds: Int) -> String {
    let clamped = max(0, seconds)
    if clamped < 60 { return "\(clamped)s" }
    let mins = clamped / 60
    let rem = clamped % 60
    if mins < 60 { return rem == 0 ? "\(mins)m" : "\(mins)m \(rem)s" }
    let hrs = mins / 60
    let remMins = mins % 60
    return remMins == 0 ? "\(hrs)h" : "\(hrs)h \(remMins)m"
  }
}

@MainActor
private final class FlippedSubagentBox: NSView {
  override var isFlipped: Bool { true }
}

@MainActor
private final class ClickableSubagentRow: NSView {
  override var isFlipped: Bool { true }
  var onClick: (() -> Void)?
  private var hovered = false { didSet { updateHighlight() } }
  private var trackingAreaRef: NSTrackingArea?

  override init(frame: NSRect) {
    super.init(frame: frame)
    wantsLayer = true
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { fatalError("Use init(frame:)") }

  override func updateTrackingAreas() {
    super.updateTrackingAreas()
    if let existing = trackingAreaRef { removeTrackingArea(existing) }
    let area = NSTrackingArea(
      rect: bounds,
      options: [.mouseEnteredAndExited, .activeInKeyWindow, .inVisibleRect],
      owner: self,
      userInfo: nil
    )
    addTrackingArea(area)
    trackingAreaRef = area
  }

  override func mouseEntered(with event: NSEvent) { hovered = true }
  override func mouseExited(with event: NSEvent) { hovered = false }

  override func mouseUp(with event: NSEvent) {
    let pt = convert(event.locationInWindow, from: nil)
    guard bounds.contains(pt) else { return }
    if let hit = hitTest(pt), hit is NSButton { return }
    onClick?()
  }

  override func viewDidChangeEffectiveAppearance() {
    super.viewDidChangeEffectiveAppearance()
    updateHighlight()
  }

  private func updateHighlight() {
    effectiveAppearance.performAsCurrentDrawingAppearance {
      layer?.backgroundColor = hovered ? NSColor.labelColor.withAlphaComponent(0.05).cgColor : NSColor.clear.cgColor
    }
  }
}
