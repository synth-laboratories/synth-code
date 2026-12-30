import AppKit

/// One configuration change queued for a future runtime boundary (compaction, next turn, or after turn).
struct QueuedChangeItem: Equatable {
  let id: String
  let kind: String
  let label: String
  let when: String
  let detail: String
  let icon: String
  let cancellable: Bool

  init?(_ row: Object) {
    guard let id = row["id"] as? String, !id.isEmpty,
          let label = row["label"] as? String, !label.isEmpty else { return nil }
    self.id = id; kind = row["kind"] as? String ?? id; self.label = label
    when = row["when"] as? String ?? "queued"; detail = row["detail"] as? String ?? ""
    icon = row["icon"] as? String ?? "clock.arrow.circlepath"; cancellable = row["cancellable"] as? Bool ?? false
  }

  init(id: String, kind: String, label: String, when: String, detail: String = "", icon: String = "clock.arrow.circlepath", cancellable: Bool = false) {
    self.id = id; self.kind = kind; self.label = label; self.when = when
    self.detail = detail; self.icon = icon; self.cancellable = cancellable
  }
}

/// One user message queued behind an active turn.
struct QueuedMessageItem: Equatable {
  let id: String
  let seq: Int
  let text: String

  init?(_ row: Object) {
    guard let id = row["id"] as? String, !id.isEmpty,
          let text = row["text"] as? String, !text.isEmpty else { return nil }
    self.id = id; seq = row["seq"] as? Int ?? 0; self.text = text
  }

  init(id: String, seq: Int, text: String) {
    self.id = id; self.seq = seq; self.text = text
  }
}

/// Left-aligned composer queue tray sitting directly above the composer.
/// Shows queued configuration change pills and a collapsible card of queued messages.
@MainActor
final class ChangeQueueBar: NSView {
  override var isFlipped: Bool { true }

  var onCancel: ((QueuedChangeItem) -> Void)?
  var onInspect: ((QueuedChangeItem, NSView) -> Void)?
  var onSteerMessage: ((QueuedMessageItem) -> Void)?
  var onWithdrawMessage: ((QueuedMessageItem) -> Void)?
  var onEditMessage: ((QueuedMessageItem) -> Void)?
  var onHeightChanged: (() -> Void)?

  private(set) var items = [QueuedChangeItem]()
  private(set) var queuedMessages = [QueuedMessageItem]()
  var isEmpty: Bool { items.isEmpty && queuedMessages.isEmpty }

  private var expanded = true
  private var builtWidth: CGFloat = 0
  private var listHeight: CGFloat = 0
  private var summaryOnly = false
  private var overflow: NSPopover?
  private weak var overflowTray: ChangeQueueBar?
  private weak var contextUsage: NSTextField?
  private weak var inspectContext: Button?
  private var usageLabel = ""
  private var context: ContextReading?
  private(set) var maxContentWidth: CGFloat = 0

  private enum Metrics {
    static let pillHeight: CGFloat = 26, pillGap: CGFloat = 5, sectionGap: CGFloat = 6
    static let maxCardWidth: CGFloat = 620, headerHeight: CGFloat = 26, messageRowHeight: CGFloat = 28
    /// With more messages than this, half a row more shows that the list goes on.
    static let cardBottomPadding: CGFloat = 4, maxVisibleMessages = 5
  }

  override init(frame: NSRect) {
    super.init(frame: frame)
    wantsLayer = true; isHidden = true
    setAccessibilityElement(true); setAccessibilityRole(.group)
    setAccessibilityIdentifier("change_queue.bar"); setAccessibilityLabel("Queued changes")
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { fatalError("Use init(frame:)") }

  @discardableResult
  func update(_ next: [QueuedChangeItem]) -> Bool { update(changes: next, messages: queuedMessages) }

  @discardableResult
  func update(changes: [QueuedChangeItem], messages: [QueuedMessageItem]) -> Bool {
    guard changes != items || messages != queuedMessages else { return false }
    overflow?.close()
    overflow = nil
    items = changes; queuedMessages = messages
    if messages.isEmpty { expanded = true }
    builtWidth = 0; isHidden = isEmpty
    switch (!items.isEmpty, !queuedMessages.isEmpty) {
    case (true, true): setAccessibilityLabel("Queued changes and messages")
    case (false, true): setAccessibilityLabel("Queued messages")
    default: setAccessibilityLabel("Queued changes")
    }
    if isEmpty { subviews.forEach { $0.removeFromSuperview() } }
    return true
  }

  func preferredHeight(maxWidth: CGFloat, maxHeight: CGFloat? = nil) -> CGFloat {
    guard !isEmpty, maxWidth > 40 else {
      maxContentWidth = 0
      return 0
    }
    maxContentWidth = min(maxWidth, Metrics.maxCardWidth)
    let cap = maxHeight ?? .greatestFiniteMagnitude
    var fixed = CGFloat(items.count) * Metrics.pillHeight + CGFloat(max(0, items.count - 1)) * Metrics.pillGap
    if !items.isEmpty && !queuedMessages.isEmpty { fixed += Metrics.sectionGap }
    if !queuedMessages.isEmpty { fixed += Metrics.headerHeight }
    var rows: CGFloat = 0
    if expanded && !queuedMessages.isEmpty {
      fixed += 1 + Metrics.cardBottomPadding
      let ideal = min(CGFloat(queuedMessages.count), CGFloat(Metrics.maxVisibleMessages) + 0.5)
      let room = floor(max(0, cap - fixed) / Metrics.messageRowHeight)
      rows = (cap - fixed >= ideal * Metrics.messageRowHeight ? ideal : room) * Metrics.messageRowHeight
    }
    let compact = fixed > cap || (expanded && !queuedMessages.isEmpty && rows == 0)
    if builtWidth != maxWidth || subviews.isEmpty || summaryOnly != compact || listHeight != rows {
      summaryOnly = compact
      listHeight = rows
      rebuild(maxWidth: maxWidth)
    }
    return compact ? Metrics.headerHeight : fixed + rows
  }

  override func viewDidChangeEffectiveAppearance() {
    super.viewDidChangeEffectiveAppearance()
    guard !isEmpty, builtWidth > 40 else { return }
    rebuild(maxWidth: builtWidth)
  }

  private func messagesCardHeight() -> CGFloat {
    guard !queuedMessages.isEmpty else { return 0 }
    guard expanded else { return Metrics.headerHeight }
    return Metrics.headerHeight + 1 + listHeight + Metrics.cardBottomPadding
  }

  /// A message action must remain reachable even when the approval needs most of the window.
  private func openQueue() {
    guard summaryOnly, window != nil else { return }
    if let overflow, overflow.isShown { return overflow.close() }
    let panel = NSPopover(), tray = ChangeQueueBar()
    let controller = NSViewController()
    controller.view = NSView()
    controller.view.addSubview(tray)
    tray.update(changes: items, messages: queuedMessages)
    tray.onCancel = onCancel
    tray.onInspect = onInspect
    tray.showContext(context)
    overflowTray = tray
    tray.onSteerMessage = onSteerMessage
    tray.onWithdrawMessage = onWithdrawMessage
    tray.onEditMessage = onEditMessage
    let width = min(460, max(280, builtWidth - 24))
    tray.onHeightChanged = { [weak tray, weak panel] in
      guard let tray, let panel else { return }
      let height = tray.preferredHeight(maxWidth: width)
      tray.frame = NSRect(x: 12, y: 10, width: width, height: height)
      panel.contentSize = NSSize(width: width + 24, height: height + 20)
    }
    panel.behavior = .transient
    panel.contentViewController = controller
    tray.onHeightChanged?()
    overflow = panel
    panel.show(relativeTo: bounds, of: self, preferredEdge: .maxY)
  }

  private func toggleExpanded() {
    expanded.toggle()
    builtWidth = 0
    onHeightChanged?()
  }

  private func rebuild(maxWidth: CGFloat) {
    builtWidth = maxWidth
    contextUsage = nil
    inspectContext = nil
    subviews.forEach { $0.removeFromSuperview() }
    if summaryOnly {
      let changes = items.count == 1 ? "1 change" : "\(items.count) changes"
      let messages = queuedMessages.count == 1 ? "1 message" : "\(queuedMessages.count) messages"
      let title = [items.isEmpty ? nil : changes, queuedMessages.isEmpty ? nil : messages]
        .compactMap { $0 }.joined(separator: " · ") + " queued"
      // The pending effort is also the way into context and compaction. Keep that
      // action on the surface when the messages themselves no longer fit.
      let effort = items.first { $0.kind == "effort" && $0.when == "next compaction" }
      let showEffort = effort != nil && onInspect != nil && maxWidth >= 308
      let caption = showEffort ? "\(items.count + queuedMessages.count) queued" : title
      let button = QueueActionButton(kind: .header(title: caption, expanded: false)) { [weak self] in self?.openQueue() }
      button.setAccessibilityIdentifier("queue.summary")
      button.setAccessibilityLabel(title)
      button.toolTip = title
      let width = min(maxWidth, button.preferredWidth + 12)
      var start: CGFloat = 0
      if showEffort, let effort {
        let pill = buildPill(effort, maxWidth: maxWidth - width - 6)
        addSubview(pill)
        start = pill.frame.maxX + 6
      }
      button.frame = NSRect(x: start, y: 0, width: width, height: Metrics.headerHeight)
      addSubview(button)
      return
    }
    overflow?.close()
    overflow = nil
    var y: CGFloat = 0
    for (index, item) in items.enumerated() {
      let pill = buildPill(item, maxWidth: maxWidth)
      pill.frame.origin = NSPoint(x: 0, y: y); addSubview(pill)
      y += Metrics.pillHeight + (index < items.count - 1 ? Metrics.pillGap : 0)
    }
    if !items.isEmpty && !queuedMessages.isEmpty { y += Metrics.sectionGap }
    if !queuedMessages.isEmpty {
      let card = buildMessagesCard(maxWidth: maxWidth)
      card.frame.origin = NSPoint(x: 0, y: y); addSubview(card)
    }
  }

  /// A new measurement changes neither the width of the pill nor the popover anchor.
  func showContext(_ reading: ContextReading?) {
    guard reading != context else { return }
    context = reading
    updateUsage()
    overflowTray?.showContext(reading)
  }

  private func updateUsage() {
    guard let inspectContext else { return }
    let meter = context?.fillLabel
    contextUsage?.stringValue = meter ?? "Context"
    contextUsage?.textColor = context?.atThreshold == true ? StateTone.warn.color : StateTone.accent.color
    let detail = [meter, context?.distance].compactMap { $0 }.joined(separator: " · ")
    let title = detail.isEmpty ? "Context and compaction" : "Context · " + detail
    inspectContext.toolTip = title
    inspectContext.setAccessibilityLabel(usageLabel + " · " + title)
  }

  private func buildPill(_ item: QueuedChangeItem, maxWidth: CGFloat) -> NSView {
    let pill = NSView()
    pill.wantsLayer = true; pill.layer?.cornerRadius = 9; pill.layer?.borderWidth = 1
    effectiveAppearance.performAsCurrentDrawingAppearance {
      pill.layer?.backgroundColor = StateTone.accent.color.withAlphaComponent(0.065).cgColor
      pill.layer?.borderColor = StateTone.accent.color.withAlphaComponent(0.28).cgColor
    }
    let a11yLabel = item.when.isEmpty ? item.label : "\(item.label) · \(item.when)"
    pill.setAccessibilityElement(true); pill.setAccessibilityRole(.group)
    pill.setAccessibilityIdentifier("change_queue.item." + item.id); pill.setAccessibilityLabel(a11yLabel)
    pill.addSubview(Self.symbolView(item.icon, size: 11, weight: .medium, tint: StateTone.accent.color,
                                    frame: NSRect(x: 9, y: floor((Metrics.pillHeight - 14) / 2), width: 14, height: 14)))

    let styled = NSMutableAttributedString(string: item.label, attributes: [
      .font: NSFont.systemFont(ofSize: 12, weight: .medium), .foregroundColor: WorkspaceType.body,
    ])
    if !item.when.isEmpty {
      styled.append(NSAttributedString(string: "  ·  " + item.when, attributes: [
        .font: NSFont.systemFont(ofSize: 11.5, weight: .regular), .foregroundColor: WorkspaceType.muted,
      ]))
    }
    let text = Self.singleLineLabel()
    text.attributedStringValue = styled
    let unbounded = NSRect(x: 0, y: 0, width: CGFloat.greatestFiniteMagnitude, height: CGFloat.greatestFiniteMagnitude)
    let cellW = ceil(text.cell?.cellSize(forBounds: unbounded).width ?? 0)
    let measuredW = max(ceil(styled.size().width), max(cellW, ceil(text.intrinsicContentSize.width))) + 6
    let cancelSpace: CGFloat = item.cancellable ? 29 : 12
    let canInspect = item.kind == "effort" && item.when == "next compaction" && onInspect != nil
    let disclosure: CGFloat = canInspect && maxWidth >= 116 ? 17 : 0
    let showUsage = canInspect && measuredW + 28 + cancelSpace + disclosure + 76 <= maxWidth
    let accessory = disclosure + (showUsage ? 76 : 0)
    let textW = min(measuredW, max(0, maxWidth - 28 - cancelSpace - accessory))
    text.frame = NSRect(x: 28, y: floor((Metrics.pillHeight - 17) / 2), width: textW, height: 17)
    text.isHidden = textW < 8; pill.addSubview(text)
    pill.toolTip = !item.detail.isEmpty ? item.detail : (measuredW > textW ? a11yLabel : nil)

    let pillW = min(maxWidth, 28 + textW + accessory + cancelSpace)
    if canInspect {
      if showUsage {
        let usage = Self.singleLineLabel()
        usage.font = .monospacedDigitSystemFont(ofSize: 11.5, weight: .medium)
        usage.alignment = .right
        usage.frame = NSRect(x: text.frame.maxX, y: text.frame.minY, width: 73, height: 17)
        usage.setAccessibilityIdentifier("change_queue.usage." + item.id)
        usage.setAccessibilityElement(false)
        pill.addSubview(usage)
        contextUsage = usage
      }
      if disclosure > 0 {
        let arrow = Self.symbolView("chevron.down", size: 9, weight: .semibold, tint: WorkspaceType.muted,
          frame: NSRect(x: pillW - cancelSpace - disclosure, y: 6, width: 14, height: 14))
        arrow.setAccessibilityElement(false)
        pill.addSubview(arrow)
      }
      let inspect = Button("") { [weak self, weak pill] in
        if let pill { self?.onInspect?(item, pill) }
      }
      inspect.isBordered = false
      inspect.title = ""
      inspect.setAccessibilityIdentifier("change_queue.inspect." + item.id)
      inspectContext = inspect
      usageLabel = a11yLabel
      updateUsage()
      inspect.frame = NSRect(x: 0, y: 0, width: max(0, pillW - (item.cancellable ? 26 : 0)), height: Metrics.pillHeight)
      pill.addSubview(inspect)
    }
    if item.cancellable {
      let cancel = Button("Cancel " + item.label) { [weak self] in self?.onCancel?(item) }
      cancel.symbol("xmark", help: "Cancel queued change", size: 9.5, tint: WorkspaceType.muted)
      cancel.setAccessibilityIdentifier("change_queue.cancel." + item.id); cancel.setAccessibilityLabel("Cancel " + item.label)
      cancel.frame = NSRect(x: pillW - 23, y: floor((Metrics.pillHeight - 18) / 2), width: 18, height: 18)
      pill.addSubview(cancel)
    }
    pill.frame = NSRect(x: 0, y: 0, width: pillW, height: Metrics.pillHeight)
    return pill
  }

  private func buildMessagesCard(maxWidth: CGFloat) -> NSView {
    let cardW = min(maxWidth, Metrics.maxCardWidth), count = queuedMessages.count
    let headerText = count == 1 ? "1 queued message" : "\(count) queued messages"
    let card = FlippedQueueBox(frame: NSRect(x: 0, y: 0, width: cardW, height: messagesCardHeight()))
    card.wantsLayer = true; card.layer?.cornerRadius = 11; card.layer?.borderWidth = 1; card.layer?.masksToBounds = true
    effectiveAppearance.performAsCurrentDrawingAppearance {
      card.layer?.backgroundColor = NSColor.labelColor.withAlphaComponent(0.03).cgColor
      card.layer?.borderColor = NSColor.labelColor.withAlphaComponent(0.12).cgColor
    }
    card.setAccessibilityElement(true); card.setAccessibilityRole(.group)
    card.setAccessibilityIdentifier("queue.messages.card"); card.setAccessibilityLabel(headerText)

    let header = QueueActionButton(kind: .header(title: headerText, expanded: expanded)) { [weak self] in self?.toggleExpanded() }
    header.frame = NSRect(x: 0, y: 0, width: cardW, height: Metrics.headerHeight); card.addSubview(header)
    guard expanded else { return card }

    card.addSubview(makeDivider(frame: NSRect(x: 0, y: Metrics.headerHeight, width: cardW, height: 1), alpha: 0.08))
    let list = NSScrollView(frame: NSRect(x: 0, y: Metrics.headerHeight + 1, width: cardW, height: listHeight))
    list.drawsBackground = false; list.hasVerticalScroller = CGFloat(count) * Metrics.messageRowHeight > listHeight
    list.scrollerStyle = .overlay; list.autohidesScrollers = true; list.verticalScrollElasticity = .none
    let rows = FlippedQueueBox(frame: NSRect(x: 0, y: 0, width: cardW, height: CGFloat(count) * Metrics.messageRowHeight))
    for (index, item) in queuedMessages.enumerated() {
      let row = buildMessageRow(item, width: cardW, showTopDivider: index > 0)
      row.frame.origin = NSPoint(x: 0, y: CGFloat(index) * Metrics.messageRowHeight); rows.addSubview(row)
    }
    list.documentView = rows; card.addSubview(list)
    return card
  }

  private func buildMessageRow(_ item: QueuedMessageItem, width: CGFloat, showTopDivider: Bool) -> NSView {
    let row = FlippedQueueBox(frame: NSRect(x: 0, y: 0, width: width, height: Metrics.messageRowHeight))
    row.setAccessibilityElement(true); row.setAccessibilityRole(.group)
    row.setAccessibilityIdentifier("queue.message." + item.id); row.setAccessibilityLabel(item.text)
    if showTopDivider { row.addSubview(makeDivider(frame: NSRect(x: 10, y: 0, width: max(0, width - 20), height: 1), alpha: 0.055)) }
    row.addSubview(Self.symbolView("arrow.turn.down.right", size: 11, weight: .regular, tint: WorkspaceType.muted,
                                   frame: NSRect(x: 11, y: floor((Metrics.messageRowHeight - 13) / 2), width: 13, height: 13)))

    let withdraw = Button("Remove queued message") { [weak self] in self?.onWithdrawMessage?(item) }
    withdraw.symbol("xmark", help: "Remove from queue", size: 10, tint: WorkspaceType.muted)
    withdraw.setAccessibilityIdentifier("queue.withdraw." + item.id); withdraw.setAccessibilityLabel("Remove queued message")
    withdraw.frame = NSRect(x: width - 27, y: floor((Metrics.messageRowHeight - 20) / 2), width: 20, height: 20)
    row.addSubview(withdraw)

    let steer = QueueActionButton(kind: .steer(preview: Self.previewText(item.text))) { [weak self] in self?.onSteerMessage?(item) }
    let steerW = steer.preferredWidth
    steer.setAccessibilityIdentifier("queue.steer." + item.id)
    steer.frame = NSRect(x: withdraw.frame.minX - 5 - steerW, y: floor((Metrics.messageRowHeight - 20) / 2), width: steerW, height: 20)
    row.addSubview(steer)

    let edit = Button("Edit queued message") { [weak self] in self?.onEditMessage?(item) }
    edit.symbol("pencil", help: "Move to draft…", size: 13, tint: WorkspaceType.muted)
    edit.setAccessibilityIdentifier("queue.edit." + item.id)
    edit.frame = NSRect(x: steer.frame.minX - 29, y: floor((Metrics.messageRowHeight - 24) / 2), width: 24, height: 24)
    row.addSubview(edit)
    let textMaxW = max(0, edit.frame.minX - 37)
    let text = Self.singleLineLabel(Self.singleLineText(item.text))
    text.font = .systemFont(ofSize: 12.5, weight: .regular); text.textColor = WorkspaceType.body; text.toolTip = item.text
    text.frame = NSRect(x: 29, y: floor((Metrics.messageRowHeight - 17) / 2), width: textMaxW, height: 17)
    text.isHidden = textMaxW < 8; row.addSubview(text)
    return row
  }

  private func makeDivider(frame: NSRect, alpha: CGFloat) -> NSView {
    let line = NSView(frame: frame); line.wantsLayer = true; line.setAccessibilityElement(false)
    effectiveAppearance.performAsCurrentDrawingAppearance { line.layer?.backgroundColor = NSColor.labelColor.withAlphaComponent(alpha).cgColor }
    return line
  }

  private static func symbolView(_ name: String, size: CGFloat, weight: NSFont.Weight, tint: NSColor, frame: NSRect) -> NSImageView {
    let view = NSImageView(frame: frame)
    view.image = NSImage(systemSymbolName: name, accessibilityDescription: nil)?.withSymbolConfiguration(.init(pointSize: size, weight: weight))
    view.contentTintColor = tint; view.setAccessibilityElement(false)
    return view
  }

  private static func singleLineLabel(_ value: String = "") -> NSTextField {
    let field = NSTextField(labelWithString: value)
    field.usesSingleLineMode = true; field.lineBreakMode = .byTruncatingTail
    field.cell?.truncatesLastVisibleLine = true; field.setAccessibilityElement(false)
    return field
  }

  private static func singleLineText(_ text: String) -> String {
    let collapsed = text.components(separatedBy: .whitespacesAndNewlines).filter { !$0.isEmpty }.joined(separator: " ")
    return collapsed.isEmpty ? text : collapsed
  }

  private static func previewText(_ text: String, limit: Int = 60) -> String {
    let line = singleLineText(text)
    return line.count > limit ? String(line.prefix(limit - 1)) + "…" : line
  }
}

@MainActor
private final class QueueActionButton: AccentButton {
  enum Kind { case header(title: String, expanded: Bool), steer(preview: String) }

  override var isFlipped: Bool { true }
  private let kind: Kind
  private let onPress: () -> Void
  private let iconView = NSImageView()
  private let titleLabel = NSTextField(labelWithString: "")
  private var tracking: NSTrackingArea?
  private var isHovered = false { didSet { updateColors() } }
  private var pressed = false

  var preferredWidth: CGFloat { max(64, ceil(titleLabel.intrinsicContentSize.width) + 32) }
  override var acceptsFirstResponder: Bool { window is WorkspaceKeyboardNavigation ? isEnabled && !isHiddenOrHasHiddenAncestor : super.acceptsFirstResponder }
  override var canBecomeKeyView: Bool { window is WorkspaceKeyboardNavigation ? acceptsFirstResponder && !visibleRect.isEmpty : super.canBecomeKeyView }

  init(kind: Kind, onPress: @escaping () -> Void) {
    self.kind = kind; self.onPress = onPress
    super.init(frame: .zero)
    wantsLayer = true; isBordered = false; title = ""; target = self; action = #selector(handlePress)
    iconView.setAccessibilityElement(false); titleLabel.lineBreakMode = .byTruncatingTail; titleLabel.setAccessibilityElement(false)
    switch kind {
    case let .header(headerTitle, expanded):
      toolTip = expanded ? "Collapse queued messages" : "Expand queued messages"
      setAccessibilityIdentifier("queue.messages.toggle"); setAccessibilityLabel(headerTitle)
      setAccessibilityValue(expanded ? "expanded" : "collapsed")
      iconView.image = NSImage(systemSymbolName: expanded ? "chevron.down" : "chevron.right", accessibilityDescription: nil)?
        .withSymbolConfiguration(.init(pointSize: 10, weight: .semibold))
      iconView.contentTintColor = WorkspaceType.muted
      titleLabel.stringValue = headerTitle; titleLabel.font = .systemFont(ofSize: 12, weight: .medium); titleLabel.textColor = WorkspaceType.sidebar
    case let .steer(preview):
      layer?.cornerRadius = 6; layer?.borderWidth = 1
      toolTip = "Force steer with this message now"; setAccessibilityLabel("Force steer: " + preview)
      iconView.image = NSImage(systemSymbolName: "bolt.fill", accessibilityDescription: nil)?
        .withSymbolConfiguration(.init(pointSize: 9.5, weight: .semibold))
      titleLabel.stringValue = "Steer"; titleLabel.font = .systemFont(ofSize: 11, weight: .medium)
    }
    addSubview(iconView); addSubview(titleLabel); updateColors()
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { fatalError("Use init(kind:onPress:)") }

  override func hitTest(_ point: NSPoint) -> NSView? {
    guard !isHidden, alphaValue > 0, isEnabled, bounds.contains(convert(point, from: superview)) else { return nil }
    return self
  }

  override func updateTrackingAreas() {
    super.updateTrackingAreas()
    guard case .steer = kind else { return }
    if let tracking { removeTrackingArea(tracking) }
    let area = NSTrackingArea(rect: bounds, options: [.mouseEnteredAndExited, .activeInKeyWindow], owner: self)
    addTrackingArea(area); tracking = area
  }

  override func mouseEntered(with event: NSEvent) { isHovered = true }
  override func mouseExited(with event: NSEvent) { isHovered = false }
  override func highlight(_ flag: Bool) { super.highlight(flag); pressed = flag; updateColors() }

  override func layout() {
    super.layout()
    switch kind {
    case .header:
      iconView.frame = NSRect(x: 11, y: floor((bounds.height - 12) / 2), width: 12, height: 12)
      titleLabel.frame = NSRect(x: 29, y: floor((bounds.height - 16) / 2), width: max(0, bounds.width - 40), height: 16)
    case .steer:
      iconView.frame = NSRect(x: 6, y: floor((bounds.height - 11) / 2), width: 11, height: 11)
      titleLabel.frame = NSRect(x: 19, y: floor((bounds.height - 15) / 2), width: max(36, bounds.width - 23), height: 15)
    }
  }

  override func drawFocusRingMask() {
    let isHeader = if case .header = kind { true } else { false }
    let rect = isHeader ? bounds.insetBy(dx: 2, dy: 2) : bounds
    NSBezierPath(roundedRect: rect, xRadius: isHeader ? 8 : 6, yRadius: isHeader ? 8 : 6).fill()
  }

  override func viewDidChangeEffectiveAppearance() { super.viewDidChangeEffectiveAppearance(); updateColors() }

  private func updateColors() {
    switch kind {
    case .header:
      effectiveAppearance.performAsCurrentDrawingAppearance {
        layer?.backgroundColor = (pressed ? NSColor.labelColor.withAlphaComponent(0.05) : NSColor.clear).cgColor
      }
    case .steer:
      let bgAlpha: CGFloat = pressed ? 0.22 : (isHovered ? 0.16 : 0.10)
      let borderAlpha: CGFloat = pressed ? 0.48 : (isHovered ? 0.42 : 0.30)
      effectiveAppearance.performAsCurrentDrawingAppearance {
        layer?.backgroundColor = StateTone.accent.color.withAlphaComponent(bgAlpha).cgColor
        layer?.borderColor = StateTone.accent.color.withAlphaComponent(borderAlpha).cgColor
      }
      iconView.contentTintColor = StateTone.accent.color; titleLabel.textColor = StateTone.accent.color
    }
  }

  @objc private func handlePress() { onPress() }
}

@MainActor
private final class FlippedQueueBox: NSView {
  override var isFlipped: Bool { true }
}

/// Equality includes the saved thread and revision even when the words shown in a review are identical.
struct ContextEvidence: Equatable {
  let file: URL?
  let revision: Int?
  let detail: String
  static let unavailable = Self(file: nil, revision: nil, detail: "Evidence · Save unconfirmed")
}

extension ContextReading {
  /// The projection describes the next input. It is not an estimate of a future summary.
  var compactReview: String {
    var lines = [model, "Window · \(window.formatted()) tokens"]
    if let fillLabel { lines.append("Before · " + fillLabel) }
    if let measured { lines.append("Last input · \(measured.formatted()) tokens") }
    if let projected { lines.append("Next input · ≈\(projected.formatted()) tokens") }
    if settled, let summaryLimit { lines.append("Summary limit · \(summaryLimit.formatted()) bytes") }
    lines.append("After summary · Unmeasured")
    if let priorSummary { lines.append(priorSummary.label) }
    if let checkpointThrough { lines.append("Last saved checkpoint · #\(checkpointThrough)") }
    if let pending { lines.append("Effort · \(current) → \(pending)") }
    if running { lines.append("Timing · Next safe step") }
    return lines.joined(separator: "\n")
  }
  var atThreshold: Bool { tokens.map { $0 >= threshold } ?? false }
  var fillPercent: String? {
    guard let tokens else { return nil }
    let percent = 100 * min(1, Double(tokens) / Double(window))
    let rounded = min(tokens < window ? 99 : 100, Int(percent.rounded()))
    let digits = percent > 0 && percent < 1 ? "<1" : String(rounded)
    return (projected != nil ? "≈" : "") + digits + "%"
  }
  var fillLabel: String? { fillPercent.map { $0 + " used" } }
  var detail: String {
    ["Context", fillLabel, distance].compactMap { $0 }.joined(separator: " · ")
  }

  /// Same scale as the popover. The short stroke marks the automatic token threshold.
  @MainActor func ring() -> NSImage {
    let fraction = tokens.map { min(1, CGFloat($0) / CGFloat(window)) }
    let angle = 2 * CGFloat.pi * CGFloat(threshold) / CGFloat(window)
    let image = NSImage(size: NSSize(width: 18, height: 18), flipped: false) { box in
      let center = NSPoint(x: box.midX, y: box.midY)
      let track = NSBezierPath(ovalIn: box.insetBy(dx: 2, dy: 2))
      track.lineWidth = 2
      if fraction == nil { track.setLineDash([2.3, 1.7], count: 2, phase: 0) }
      NSColor.black.withAlphaComponent(fraction == nil ? 0.65 : 0.25).setStroke()
      track.stroke()
      NSColor.black.setStroke()
      if let fraction, fraction > 0 {
        let arc = NSBezierPath()
        arc.appendArc(withCenter: center, radius: 7, startAngle: 90, endAngle: 90 - 360 * fraction, clockwise: true)
        arc.lineWidth = 2
        arc.stroke()
      }
      let mark = NSBezierPath()
      mark.move(to: NSPoint(x: center.x + sin(angle) * 4, y: center.y + cos(angle) * 4))
      mark.line(to: NSPoint(x: center.x + sin(angle) * 9, y: center.y + cos(angle) * 9))
      mark.lineWidth = 1.5
      mark.stroke()
      return true
    }
    image.isTemplate = true
    return image
  }

  var distance: String {
    if summarizing { return "Compacting context…" }
    if requested && running { return phase == "awaiting_approval" ? "Waiting for approval" : "Compaction queued · next step" }
    guard let tokens else { return "Input not measured yet" }
    let left = max(0, threshold - tokens)
    if left == 0 { return "Token threshold reached" }
    return "≈ \(left.formatted()) tokens to compaction"
  }

  var rule: String {
    let base = "\(threshold.formatted()) tokens · \(percent)%"
    if let bytesLimit { return base + " or " + bytesLimit.formatted() + " bytes" }
    guard running else { return base + " · \(minimum)+ steps per turn" }
    if remaining == 0 { return base + " · step minimum met" }
    return base + " · \(remaining) more step" + (remaining == 1 ? "" : "s")
  }
}

@MainActor
private final class ContextGauge: NSView {
  var reading: ContextReading? { didSet { needsDisplay = true } }

  override func draw(_ dirtyRect: NSRect) {
    guard let reading else { return }
    let bar = bounds.insetBy(dx: 0, dy: 3)
    let outline = NSBezierPath(roundedRect: bar, xRadius: 4, yRadius: 4)
    NSColor.labelColor.withAlphaComponent(0.09).setFill()
    outline.fill()
    if let used = reading.tokens {
      NSGraphicsContext.saveGraphicsState()
      outline.addClip()
      let ratio = min(1, CGFloat(used) / CGFloat(reading.window))
      (used >= reading.threshold ? StateTone.warn : .accent).color.setFill()
      NSRect(x: 0, y: bar.minY, width: ratio * bar.width, height: bar.height).fill()
      NSGraphicsContext.restoreGraphicsState()
    }
    let marker = bar.width * CGFloat(reading.threshold) / CGFloat(reading.window)
    WorkspaceType.body.setFill()
    NSBezierPath(roundedRect: NSRect(x: marker.rounded() - 1, y: 0, width: 2, height: bounds.height),
                 xRadius: 1, yRadius: 1).fill()
  }
}

/// Transient, owner-only context inspector. Its button stays put as the measured counts change.
@MainActor
final class ContextInspector: NSView {
  override var isFlipped: Bool { true }
  private let gauge = ContextGauge(frame: NSRect(x: 18, y: 66, width: 316, height: 14))
  private let route = NSTextField(labelWithString: "")
  private let capacity = NSTextField(labelWithString: "")
  private let distance = NSTextField(labelWithString: "")
  private let rule = NSTextField(labelWithString: "")
  private let sources = NSTextField(labelWithString: "")
  private let measured = NSTextField(labelWithString: "")
  private let change = NSTextField(labelWithString: "")
  private let saved = NSTextField(labelWithString: "")
  private(set) var reading: ContextReading?
  var onCompact: ((ContextReading) -> Void)?
  private(set) var draftControls = [Button]()
  private var canChooseModel = false
  var busy = false { didSet { if busy != oldValue { updateAvailability() } } }
  private func updateAvailability() {
    for (index, control) in draftControls.enumerated() {
      control.isEnabled = !busy && (index > 0 || canChooseModel)
    }
    guard let reading else { compact.isEnabled = false; return }
    compact.isEnabled = !busy && !reading.summarizing && (reading.settled || (reading.running && !reading.requested))
  }
  private(set) lazy var compact: Button = Button("Compact now") { [weak self] in
    guard let self, let reading, compact.isEnabled else { return }
    onCompact?(reading)
  }

  init() {
    super.init(frame: NSRect(x: 0, y: 0, width: 352, height: 282))
    let title = NSTextField(labelWithString: "Context")
    func line(_ label: NSTextField, _ y: CGFloat, _ size: CGFloat = 12, bold: Bool = false,
              x: CGFloat = 18, width: CGFloat = 316) {
      label.frame = NSRect(x: x, y: y, width: width, height: 20)
      label.lineBreakMode = .byTruncatingTail
      label.font = .monospacedDigitSystemFont(ofSize: size, weight: bold ? .semibold : .regular)
      label.textColor = bold ? WorkspaceType.body : WorkspaceType.muted
      addSubview(label)
    }
    line(title, 14, 15, bold: true, width: 90)
    line(capacity, 15, 12, x: 105, width: 229)
    capacity.alignment = .right
    line(route, 38)
    addSubview(gauge)
    gauge.setAccessibilityElement(false)
    line(distance, 90, 14, bold: true)
    line(rule, 113)
    line(measured, 142)
    line(sources, 164)
    line(saved, 186)
    let divider = NSBox(frame: NSRect(x: 18, y: 214, width: 316, height: 1))
    divider.boxType = .separator
    addSubview(divider)
    line(change, 239, 13, bold: true, width: 178)
    compact.isMain = true
    compact.frame = NSRect(x: 198, y: 229, width: 140, height: 36)
    compact.setAccessibilityIdentifier("context.compact")
    addSubview(compact)
    setAccessibilityIdentifier("context.inspector")
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { nil }

  /// Core owns token counts. The files below are unsent and measured only in outgoing bytes.
  func bindDraft(_ files: [(name: String, bytes: Int)], choose: (() -> Void)?, remove: @escaping (Int) -> Void) {
    precondition(draftControls.isEmpty)
    let count = files.count == 1 ? "1 file" : "\(files.count) files"
    let label = NSTextField(labelWithString: files.isEmpty ? "Draft · No files" : "Draft · \(count)")
    label.font = .systemFont(ofSize: 13, weight: .semibold)
    label.textColor = WorkspaceType.body
    label.frame = NSRect(x: 18, y: 282, width: 170, height: 20)
    addSubview(label)
    canChooseModel = choose != nil
    let model = Button("Choose model") { choose?() }
    model.frame = NSRect(x: 198, y: 273, width: 140, height: 36)
    model.setAccessibilityIdentifier("context.model")
    addSubview(model)
    draftControls.append(model)
    let height = CGFloat(min(files.count, 3)) * 34
    setFrameSize(NSSize(width: 352, height: 324 + height))
    if !files.isEmpty {
      let scroll = NSScrollView(frame: NSRect(x: 18, y: 316, width: 320, height: height))
      scroll.hasVerticalScroller = files.count > 3
      scroll.autohidesScrollers = true
      scroll.drawsBackground = false
      let rows = FlippedQueueBox(frame: NSRect(x: 0, y: 0, width: 300, height: 34 * CGFloat(files.count)))
      for (index, file) in files.enumerated() {
        let y = CGFloat(index) * 34
        let detail = NSTextField(labelWithString: "\(file.name) · \(file.bytes) B")
        detail.frame = NSRect(x: 0, y: y + 8, width: 205, height: 20)
        detail.lineBreakMode = .byTruncatingMiddle
        detail.font = .monospacedDigitSystemFont(ofSize: 12, weight: .regular)
        detail.textColor = WorkspaceType.body
        detail.toolTip = detail.stringValue
        rows.addSubview(detail)
        let button = Button("Remove") { remove(index) }
        button.setAccessibilityLabel("Remove \(file.name)")
        button.setAccessibilityIdentifier("context.remove.\(index)")
        button.frame = NSRect(x: 212, y: y + 2, width: 88, height: 30)
        rows.addSubview(button)
        draftControls.append(button)
      }
      scroll.documentView = rows
      addSubview(scroll)
    }
    updateAvailability()
  }

  func show(_ value: ContextReading?, item: QueuedChangeItem?) {
    reading = value
    gauge.reading = value
    saved.stringValue = ""
    saved.toolTip = nil
    guard let value else {
      route.stringValue = item?.detail ?? ""
      capacity.stringValue = "Usage unavailable"
      distance.stringValue = item?.label ?? ""
      rule.stringValue = item?.when.capitalized ?? ""
      sources.stringValue = ""
      measured.stringValue = ""
      change.stringValue = ""
      compact.isEnabled = false
      return
    }
    route.stringValue = value.model
    if let listed = value.listed, listed != value.window {
      route.stringValue += " · \(listed.formatted()) listed"
    }
    capacity.stringValue = (value.tokens?.formatted() ?? "—") + " / \(value.window.formatted()) tokens"
    capacity.toolTip = value.projected == nil ? "Last measured input · planning window" : "Estimated input · planning window"
    distance.stringValue = value.distance
    rule.stringValue = "Auto · " + value.rule
    measured.stringValue = "Last input · " + (value.measured.map { $0.formatted() + " tokens" } ?? "unreported")
    if let projected = value.projected { measured.stringValue += "   Estimated · " + projected.formatted() }
    var details = [value.documents == 1 ? "1 context document" : "\(value.documents) context documents"]
    if let bytes = value.reserved { details.append(ByteCountFormatter.string(fromByteCount: Int64(bytes), countStyle: .file) + " at turn start") }
    if value.hidden > 0 { details.append("\(value.hidden) earlier steps shortened") }
    sources.stringValue = details.joined(separator: " · ")
    saved.stringValue = value.priorSummary?.label
      ?? value.checkpointThrough.map { "Last saved checkpoint · #\($0)" }
      ?? "After summary · Unmeasured"
    saved.toolTip = saved.stringValue
    let effort = value.current.isEmpty ? "Core" : "Effort · \(value.current)"
    change.stringValue = effort + (value.pending.map { " → " + $0 } ?? "")
    updateAvailability()
    compact.title = value.summarizing ? "Compacting…" : (value.running && value.requested ? "Requested" : "Compact now")
    compact.setAccessibilityLabel(compact.title)
    compact.toolTip = value.running ? "Next safe model step" :
      (value.pending == nil ? "Save a context recap" : "Save recap and apply queued effort")
    for label in [route, distance, rule, measured, sources, change] { label.toolTip = label.stringValue }
  }
}
