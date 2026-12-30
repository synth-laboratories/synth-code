import AppKit

/// Compact metadata for one queued approval item shown when multiple requests are pending.
struct QueuedApprovalSummary: Equatable, Sendable {
  let effect: String
  let digest: String
  let title: String
  let askedBy: String
  let canAllow: Bool

  init?(_ row: Object) {
    guard let effect = row["effect"] as? String, !effect.isEmpty else { return nil }
    self.effect = effect
    digest = row["digest"] as? String ?? ""
    let rawTitle = (row["title"] as? String)
      ?? (row["target_label"] as? String)
      ?? (row["action_label"] as? String)
      ?? effect
    title = ApprovalCard.normalizePreviewText(rawTitle)
      .replacingOccurrences(of: "\n", with: " ")
      .trimmingCharacters(in: .whitespacesAndNewlines)
    let rawBy = (row["asked_by"] as? String ?? "Core").trimmingCharacters(in: .whitespacesAndNewlines)
    askedBy = rawBy.isEmpty ? "Core" : rawBy
    canAllow = !digest.isEmpty && (row["can_allow"] as? Bool == true)
  }
}

/// A button that answers the request that was on the card when the mouse went down on it, and no other.
@MainActor
final class AnswerButton: AccentButton {
  private let shown: () -> String?
  private let answer: () -> Void
  private var aimed: String?

  init(_ name: String, shown: @escaping () -> String?, _ answer: @escaping () -> Void) {
    (self.shown, self.answer) = (shown, answer)
    super.init(frame: .zero)
    title = name
    setAccessibilityLabel(name)
    bezelStyle = .rounded
    target = self
    action = #selector(pressed)
  }

  required init?(coder: NSCoder) { nil }

  func aim() { aimed = shown() }

  override func mouseDown(with event: NSEvent) {
    aim()
    super.mouseDown(with: event)
    aimed = nil
  }

  @objc private func pressed() {
    defer { aimed = nil }
    guard !isHidden, isEnabled, let current = shown(), aimed == nil || aimed == current else { return }
    answer()
  }
}

/// Elevated approval card sitting above the composer: monospace code well, scope pills,
/// queued-approval list when multiple requests pile up, and single-click `Allow` / `Allow all`.
@MainActor
final class ApprovalCard: NSView {
  enum Choice: String {
    case deny, approve, everything = "grant_all"
    var done: String {
      switch self {
      case .deny: "Denied"
      case .approve: "Allowed"
      case .everything: "YOLO"
      }
    }
  }
  struct Answer { let choice: Choice, key: String, pages: [Int] }

  private static let inset: CGFloat = 14
  private static let codePadX: CGFloat = 10
  private static let codePadY: CGFloat = 8
  private static let minCodeH: CGFloat = 32
  private static let maxCodeH: CGFloat = 116
  private static let codeLineH: CGFloat = 16
  private static let buttonGap: CGFloat = 6
  private static let queueRowH: CGFloat = 22
  private static let maxQueueRows = 3

  private let badge = StateBadge(.needsYou)
  private let queueCountPill = NSTextField(labelWithString: "")
  private let codeWell = FlippedApprovalBox()
  private let viewport = NSScrollView()
  private let request = NSTextField(wrappingLabelWithString: "")
  private let more = NSTextField(labelWithString: "")
  private let chipsHost = FlippedApprovalBox()
  private let queueHost = FlippedApprovalBox()
  /// Why the last answer did not count, or why this request takes no approval.
  private let reason = NSTextField(wrappingLabelWithString: "")

  private let review: AccentButton
  private let allowButton: AccentButton?
  private let allowAllButton: AccentButton?
  private let denyButton: AccentButton?
  private let yoloButton: AccentButton?

  private var rawTitleText = ""
  private var rawAccessText = ""
  private var scopeChips = [String]()
  private var queuedItems = [QueuedApprovalSummary]()
  /// The first item and its visible neighbors, up to the first request that must stand alone.
  var batch: [QueuedApprovalSummary] {
    Array(queuedItems.prefix(1 + Self.maxQueueRows).prefix(while: \.canAllow))
  }
  private var room: CGFloat = .greatestFiniteMagnitude

  /// Nothing can be sent now.
  var isHeld = false { didSet { updateHeldState() } }

  override var isFlipped: Bool { true }

  init(
    review: AccentButton,
    allow: AccentButton? = nil,
    allowAll: AccentButton? = nil,
    deny: AccentButton? = nil,
    yolo: AccentButton? = nil
  ) {
    self.review = review
    self.allowButton = allow
    self.allowAllButton = allowAll
    self.denyButton = deny
    self.yoloButton = yolo
    super.init(frame: .zero)
    wantsLayer = true
    layer?.cornerRadius = 13
    layer?.masksToBounds = false

    queueCountPill.font = .monospacedDigitSystemFont(ofSize: 11, weight: .semibold)
    queueCountPill.alignment = .center
    queueCountPill.wantsLayer = true
    queueCountPill.layer?.cornerRadius = 6
    queueCountPill.isHidden = true

    codeWell.wantsLayer = true
    codeWell.layer?.cornerRadius = 8
    codeWell.layer?.borderWidth = 1
    codeWell.layer?.masksToBounds = true

    request.font = .monospacedSystemFont(ofSize: 11.5, weight: .regular)
    request.textColor = WorkspaceType.body
    request.isSelectable = true
    request.lineBreakMode = .byWordWrapping

    viewport.drawsBackground = false
    viewport.hasVerticalScroller = true
    viewport.scrollerStyle = .overlay
    viewport.autohidesScrollers = true
    viewport.verticalScroller?.controlSize = .small
    viewport.documentView = request
    viewport.contentView.postsBoundsChangedNotifications = true
    NotificationCenter.default.addObserver(
      self, selector: #selector(count), name: NSView.boundsDidChangeNotification, object: viewport.contentView)
    codeWell.addSubview(viewport)

    more.font = .monospacedDigitSystemFont(ofSize: 11, weight: .medium)
    more.textColor = WorkspaceType.muted

    reason.font = .systemFont(ofSize: 12)
    reason.textColor = StateTone.err.color
    reason.isSelectable = true
    reason.isHidden = true

    if let allow {
      allow.isMain = true
      review.isMain = false
    } else {
      review.isMain = true
    }
    allowAll?.isHidden = true

    var views: [NSView] = [badge, queueCountPill, codeWell, more, chipsHost, queueHost, reason, review]
    for extra in [deny, yolo, allow, allowAll].compactMap({ $0 }) { views.append(extra) }
    for view in views { addSubview(view) }

    setAccessibilityElement(true)
    setAccessibilityRole(.group)
    setAccessibilityIdentifier("approval.card")
    review.setAccessibilityIdentifier("approval.review")
    allowButton?.setAccessibilityIdentifier("approval.allow")
    allowAllButton?.setAccessibilityIdentifier("approval.allow_all")
    yoloButton?.setAccessibilityIdentifier("approval.yolo")
    denyButton?.setAccessibilityIdentifier("approval.deny")
  }

  required init?(coder: NSCoder) { nil }

  /// Replace visible LF glyphs (`␊`), CRLF, and noisy shell quote artifacts for clean display.
  nonisolated static func normalizePreviewText(_ raw: String) -> String {
    var text = raw
      .replacingOccurrences(of: "\u{240A}", with: "\n")
      .replacingOccurrences(of: "\r\n", with: "\n")
      .replacingOccurrences(of: "\r", with: "\n")
      .trimmingCharacters(in: .whitespacesAndNewlines)
    if text.hasPrefix("Run $ ") {
      text = String(text.dropFirst(6))
    } else if text.hasPrefix("Run ") && text.count > 8 {
      text = String(text.dropFirst(4))
    }
    return text
  }

  /// Parse access summary into clean micro-chips, omitting generic `"Run"` noise.
  private static func parseScopeChips(_ access: String) -> [String] {
    let parts = access
      .components(separatedBy: " · ")
      .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
      .filter { item in
        let low = item.lowercased()
        return !item.isEmpty && low != "run" && low != "command"
      }
    var seen = Set<String>()
    return parts.filter { seen.insert($0.lowercased()).inserted }
  }

  private func updateHeldState() {
    let enabled = !isHeld
    review.isEnabled = enabled
    allowButton?.isEnabled = enabled
    allowAllButton?.isEnabled = enabled
    denyButton?.isEnabled = enabled
    yoloButton?.isEnabled = enabled
  }

  func setQuickActions(canAllow: Bool, canDeny: Bool, canYolo: Bool) {
    allowButton?.isHidden = !canAllow
    denyButton?.isHidden = !canDeny
    yoloButton?.isHidden = !canYolo
    let count = batch.count
    let showAll = canAllow && count > 1
    allowAllButton?.isHidden = !showAll
    if showAll {
      let title = count == queuedItems.count ? "Allow all (\(count))" : "Allow first \(count)"
      allowAllButton?.title = title
      allowAllButton?.setAccessibilityLabel(title)
      allowAllButton?.toolTip = batch.map(\.title).joined(separator: "\n")
      allowAllButton?.isMain = true
      allowButton?.isMain = false
      review.isMain = false
    } else if let allowButton {
      allowAllButton?.isMain = false
      allowButton.isMain = canAllow
      review.isMain = !canAllow
    }
    updateHeldState()
    needsLayout = true
  }

  /// The runtime did not take the answer: show why on the card when visible.
  func refuse(_ why: String) -> Bool {
    guard !isHidden, !rawTitleText.isEmpty, !why.isEmpty else { return false }
    reason.stringValue = why
    reason.textColor = StateTone.err.color
    reason.isHidden = false
    needsLayout = true
    superview?.needsLayout = true
    return true
  }

  /// No request waits.
  func clear() {
    guard !rawTitleText.isEmpty || !rawAccessText.isEmpty || !queuedItems.isEmpty || !reason.stringValue.isEmpty else {
      return
    }
    rawTitleText = ""
    rawAccessText = ""
    scopeChips = []
    queuedItems = []
    request.stringValue = ""
    reason.stringValue = ""
    reason.isHidden = true
    queueCountPill.stringValue = ""
    queueCountPill.isHidden = true
    chipsHost.subviews.forEach { $0.removeFromSuperview() }
    queueHost.subviews.forEach { $0.removeFromSuperview() }
    queueHost.isHidden = true
    needsLayout = true
  }

  /// Compatibility hook for callers/tests that explicitly open quick actions.
  func open() {
    updateHeldState()
  }

  @discardableResult
  func setQueue(_ items: [QueuedApprovalSummary]) -> Bool {
    guard items != queuedItems else { return false }
    queuedItems = items
    if items.count > 1 {
      queueCountPill.stringValue = "1 of \(items.count)"
      queueCountPill.isHidden = false
    } else {
      queueCountPill.stringValue = ""
      queueCountPill.isHidden = true
    }
    rebuildQueueRows()
    needsLayout = true
    return true
  }

  /// Returns whether the words changed, and with them the height.
  func show(request title: NSAttributedString, access reach: String) -> Bool {
    let normalized = Self.normalizePreviewText(title.string)
    guard normalized != rawTitleText || reach != rawAccessText else { return false }
    rawTitleText = normalized
    rawAccessText = reach
    scopeChips = Self.parseScopeChips(reach)
    if !reason.stringValue.isEmpty {
      reason.stringValue = ""
      reason.isHidden = true
    }

    let paragraph = NSMutableParagraphStyle()
    paragraph.lineSpacing = 2.5
    paragraph.lineBreakMode = .byCharWrapping
    let styled = NSAttributedString(string: normalized, attributes: [
      .font: NSFont.monospacedSystemFont(ofSize: 11.5, weight: .regular),
      .foregroundColor: WorkspaceType.body,
      .paragraphStyle: paragraph,
    ])
    request.attributedStringValue = styled
    rebuildScopeChips()
    setAccessibilityLabel([AgentState.needsYou.word, normalized, reach].filter { !$0.isEmpty }.joined(separator: " · "))
    viewport.contentView.scroll(to: .zero)
    needsLayout = true
    return true
  }

  private var visibleActions: [AccentButton] {
    [review, denyButton, yoloButton, allowButton, allowAllButton].compactMap { $0 }.filter { !$0.isHidden }
  }

  private func rebuildScopeChips() {
    chipsHost.subviews.forEach { $0.removeFromSuperview() }
    for chipText in scopeChips {
      let pill = NSTextField(labelWithString: chipText)
      let isNetworkOn = chipText.lowercased().contains("network on")
      pill.font = .systemFont(ofSize: 10.5, weight: isNetworkOn ? .semibold : .medium)
      pill.textColor = isNetworkOn ? StateTone.warn.color : WorkspaceType.muted
      pill.alignment = .center
      pill.wantsLayer = true
      pill.layer?.cornerRadius = 5
      pill.toolTip = chipText
      chipsHost.addSubview(pill)
    }
  }

  private func rebuildQueueRows() {
    queueHost.subviews.forEach { $0.removeFromSuperview() }
    let extras = Array(queuedItems.dropFirst())
    guard !extras.isEmpty else {
      queueHost.isHidden = true
      return
    }
    queueHost.isHidden = false
    for (idx, item) in extras.prefix(Self.maxQueueRows).enumerated() {
      let row = FlippedApprovalBox()
      let num = NSTextField(labelWithString: "\(idx + 2).")
      num.font = .monospacedDigitSystemFont(ofSize: 11, weight: .semibold)
      num.textColor = WorkspaceType.muted
      let text = NSTextField(labelWithString: item.title)
      text.font = .monospacedSystemFont(ofSize: 11, weight: .regular)
      text.textColor = WorkspaceType.body
      text.lineBreakMode = .byTruncatingTail
      text.toolTip = item.title
      let who = NSTextField(labelWithString: item.askedBy)
      who.font = .systemFont(ofSize: 10.5, weight: .medium)
      who.textColor = WorkspaceType.muted
      who.alignment = .right
      row.addSubview(num)
      row.addSubview(text)
      row.addSubview(who)
      queueHost.addSubview(row)
    }
    if extras.count > Self.maxQueueRows {
      let extraMore = NSTextField(labelWithString: "+\(extras.count - Self.maxQueueRows) more queued")
      extraMore.font = .systemFont(ofSize: 10.5, weight: .medium)
      extraMore.textColor = WorkspaceType.muted
      queueHost.addSubview(extraMore)
    }
  }

  private struct Plan {
    let height: CGFloat
    let headerH: CGFloat
    let codeWellRect: NSRect
    let textSize: NSSize
    let moreRect: NSRect
    let chipsRect: NSRect
    let queueRect: NSRect
    let reasonRect: NSRect
    let actions: [(AccentButton, NSRect)]
  }

  private static func tall(_ field: NSTextField, _ width: CGFloat) -> CGFloat {
    field.stringValue.isEmpty ? 0
      : ceil(field.cell!.cellSize(forBounds: NSRect(x: 0, y: 0, width: max(40, width), height: 100_000)).height)
  }

  private func layoutChipsHeight(width: CGFloat) -> CGFloat {
    guard !scopeChips.isEmpty, width > 40 else { return 0 }
    var x: CGFloat = 0
    var y: CGFloat = 0
    for view in chipsHost.subviews {
      guard let pill = view as? NSTextField else { continue }
      let w = min(width, ceil(pill.intrinsicContentSize.width) + 12)
      if x > 0 && x + w > width {
        x = 0
        y += 22
      }
      x += w + 6
    }
    return y + 18
  }

  private func queueHeight() -> CGFloat {
    let extras = max(0, queuedItems.count - 1)
    guard extras > 0 else { return 0 }
    let shown = min(Self.maxQueueRows, extras)
    let overflow: CGFloat = extras > Self.maxQueueRows ? 18 : 0
    return 8 + CGFloat(shown) * Self.queueRowH + overflow
  }

  private func plan(width: CGFloat) -> Plan {
    let innerW = max(80, width - Self.inset * 2)
    let buttons = visibleActions
    // Pack from the primary action backwards. When a single row is too tight, keep
    // Review beside the badge and wrap the remaining actions without overlapping.
    let badgeRoom: CGFloat = queueCountPill.isHidden ? 112 : 178
    let bare = buttons.map { min(innerW, ceil($0.intrinsicContentSize.width)) }
    let natural = bare.reduce(0, +) + CGFloat(max(0, buttons.count - 1)) * Self.buttonGap
    let padding = min(14, max(0, floor((innerW - natural) / CGFloat(max(1, buttons.count)))))
    let widths = bare.map { $0 + padding }
    var headerCount = buttons.count
    var tailWidth: CGFloat = 0
    var tailRows = [Int](repeating: 0, count: buttons.count)
    var rowCount = 0
    while headerCount > 0 {
      let headerNeed = badgeRoom + widths.prefix(headerCount).reduce(0, +) + CGFloat(headerCount - 1) * Self.buttonGap
      if headerNeed <= innerW && (rowCount == 0 || natural > innerW) { break }
      headerCount -= 1
      let buttonWidth = widths[headerCount]
      if rowCount == 0 || tailWidth + buttonWidth > innerW {
        rowCount += 1
        tailWidth = 0
      }
      tailRows[headerCount] = rowCount
      tailWidth += buttonWidth + Self.buttonGap
    }
    let headerH: CGFloat = headerCount == 0 ? 34 : 38
    let footerH: CGFloat = CGFloat(rowCount) * 34
    let chipsH = layoutChipsHeight(width: innerW)
    let chipsReserve: CGFloat = chipsH > 0 ? chipsH + 8 : 0
    let qH = queueHeight()
    let qReserve: CGFloat = qH > 0 ? qH + 6 : 0
    let reasonH = reason.stringValue.isEmpty ? 0 : Self.tall(reason, innerW)
    let reasonReserve: CGFloat = reasonH > 0 ? reasonH + 6 : 0

    let codeInnerW = max(60, innerW - Self.codePadX * 2)
    let wholeTextH = max(Self.codeLineH, Self.tall(request, codeInnerW))
    let maxAllowedCodeH = max(
      Self.minCodeH,
      min(Self.maxCodeH, room - headerH - chipsReserve - qReserve - reasonReserve - footerH - 36)
    )
    let isLong = wholeTextH > maxAllowedCodeH
    let moreH: CGFloat = isLong ? 16 : 0
    let visibleLines = max(2, Int(floor((maxAllowedCodeH - moreH) / Self.codeLineH)))
    let shownTextH = isLong ? CGFloat(visibleLines) * Self.codeLineH : wholeTextH
    let scrollContentW = isLong ? max(40, codeInnerW - 10) : codeInnerW
    let scrollContentH = isLong ? Self.tall(request, scrollContentW) : wholeTextH
    let wellH = shownTextH + Self.codePadY * 2

    var y = headerH + 6
    let codeWellRect = NSRect(x: Self.inset, y: y, width: innerW, height: wellH)
    y += wellH
    let moreRect = isLong ? NSRect(x: Self.inset + 2, y: y + 3, width: innerW - 4, height: moreH) : .zero
    if isLong { y += moreH + 3 }
    let chipsRect = chipsH > 0 ? NSRect(x: Self.inset, y: y + 8, width: innerW, height: chipsH) : .zero
    if chipsH > 0 { y += chipsH + 8 }
    let queueRect = qH > 0 ? NSRect(x: Self.inset, y: y + 6, width: innerW, height: qH) : .zero
    if qH > 0 { y += qH + 6 }
    let reasonRect = reasonH > 0 ? NSRect(x: Self.inset, y: y + 6, width: innerW, height: reasonH) : .zero
    if reasonH > 0 { y += reasonH + 6 }

    var right = width - Self.inset
    var placed = [(AccentButton, NSRect)]()
    var lastRow = -1
    for index in buttons.indices.reversed() {
      let row = tailRows[index]
      if lastRow != row { right = width - Self.inset }
      let top = row == 0 ? 10 : y + 8 + CGFloat(rowCount - row) * 34
      let frame = NSRect(x: right - widths[index], y: top, width: widths[index], height: 26)
      placed.append((buttons[index], frame))
      right = frame.minX - Self.buttonGap
      lastRow = row
    }
    let totalH = max(y + footerH + 10, 66)
    return Plan(
      height: totalH,
      headerH: headerH,
      codeWellRect: codeWellRect,
      textSize: NSSize(width: scrollContentW, height: scrollContentH),
      moreRect: moreRect,
      chipsRect: chipsRect,
      queueRect: queueRect,
      reasonRect: reasonRect,
      actions: placed.reversed()
    )
  }

  func height(width: CGFloat, room: CGFloat, pane: CGFloat = .greatestFiniteMagnitude) -> CGFloat {
    self.room = min(room, pane)
    return plan(width: width).height
  }

  override func layout() {
    super.layout()
    let p = plan(width: bounds.width)
    badge.frame = NSRect(x: Self.inset, y: 0, width: 102, height: p.headerH + 8)
    badge.stand(on: 24)

    if !queueCountPill.isHidden {
      let pw = max(44, ceil(queueCountPill.intrinsicContentSize.width) + 12)
      let badgeRight = Self.inset + max(100, ceil(badge.intrinsicContentSize.width) + 6)
      queueCountPill.frame = NSRect(x: badgeRight, y: 14, width: pw, height: 18)
    }

    codeWell.frame = p.codeWellRect
    viewport.frame = NSRect(
      x: Self.codePadX,
      y: Self.codePadY,
      width: max(40, p.codeWellRect.width - Self.codePadX * 2),
      height: max(16, p.codeWellRect.height - Self.codePadY * 2)
    )
    request.frame = NSRect(origin: .zero, size: p.textSize)

    more.frame = p.moreRect
    more.isHidden = p.moreRect.height == 0
    count()

    chipsHost.frame = p.chipsRect
    chipsHost.isHidden = p.chipsRect.height == 0
    if !chipsHost.isHidden {
      var x: CGFloat = 0
      var y: CGFloat = 0
      for view in chipsHost.subviews {
        guard let pill = view as? NSTextField else { continue }
        let w = min(p.chipsRect.width, ceil(pill.intrinsicContentSize.width) + 12)
        if x > 0 && x + w > p.chipsRect.width {
          x = 0
          y += 22
        }
        pill.frame = NSRect(x: x, y: y, width: w, height: 18)
        x += w + 6
      }
    }

    queueHost.frame = p.queueRect
    queueHost.isHidden = p.queueRect.height == 0
    if !queueHost.isHidden {
      var qy: CGFloat = 6
      for sub in queueHost.subviews {
        if let row = sub as? FlippedApprovalBox, row.subviews.count == 3 {
          row.frame = NSRect(x: 0, y: qy, width: p.queueRect.width, height: Self.queueRowH)
          let num = row.subviews[0]
          let txt = row.subviews[1]
          let who = row.subviews[2]
          let whoW: CGFloat = 62
          num.frame = NSRect(x: 2, y: 3, width: 20, height: 16)
          who.frame = NSRect(x: max(24, p.queueRect.width - whoW - 2), y: 4, width: whoW, height: 14)
          txt.frame = NSRect(x: 22, y: 3, width: max(40, p.queueRect.width - whoW - 28), height: 16)
          qy += Self.queueRowH
        } else {
          sub.frame = NSRect(x: 2, y: qy + 2, width: p.queueRect.width - 4, height: 15)
          qy += 18
        }
      }
    }

    reason.frame = p.reasonRect
    reason.isHidden = p.reasonRect.height == 0

    for (btn, frame) in p.actions { btn.frame = frame }
    applyColors()
  }

  override func viewDidChangeEffectiveAppearance() {
    super.viewDidChangeEffectiveAppearance()
    applyColors()
  }

  private func applyColors() {
    effectiveAppearance.performAsCurrentDrawingAppearance {
      codeWell.layer?.backgroundColor = NSColor.labelColor.withAlphaComponent(0.04).cgColor
      codeWell.layer?.borderColor = NSColor.labelColor.withAlphaComponent(0.08).cgColor
      queueCountPill.textColor = StateTone.accent.color
      queueCountPill.layer?.backgroundColor = StateTone.accent.color.withAlphaComponent(0.12).cgColor
      for view in chipsHost.subviews {
        guard let pill = view as? NSTextField else { continue }
        let isWarn = pill.stringValue.lowercased().contains("network on")
        pill.layer?.backgroundColor = (isWarn ? StateTone.warn.color : NSColor.labelColor)
          .withAlphaComponent(isWarn ? 0.14 : 0.06).cgColor
      }
    }
  }

  @objc private func count() {
    let left = request.frame.height - viewport.contentView.bounds.maxY
    let lines = left > 3 ? Int((left / Self.codeLineH).rounded(.up)) : 0
    more.stringValue = lines == 0 ? "" : lines == 1 ? "+1 more line" : "+\(lines) more lines"
  }

  override func draw(_ dirtyRect: NSRect) {
    let shape = NSBezierPath(roundedRect: bounds.insetBy(dx: 0.5, dy: 0.5), xRadius: 13, yRadius: 13)
    NSColor.controlBackgroundColor.setFill()
    shape.fill()
    WorkspaceType.edge.setStroke()
    shape.lineWidth = 1
    shape.stroke()
    if !queueHost.isHidden && queueHost.frame.height > 0 {
      let sepY = queueHost.frame.minY + 1
      let line = NSBezierPath()
      line.move(to: NSPoint(x: Self.inset, y: sepY))
      line.line(to: NSPoint(x: bounds.width - Self.inset, y: sepY))
      NSColor.labelColor.withAlphaComponent(0.08).setStroke()
      line.lineWidth = 1
      line.stroke()
    }
  }
}

@MainActor
private final class FlippedApprovalBox: NSView {
  override var isFlipped: Bool { true }
}
