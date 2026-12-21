import AppKit

@MainActor
final class UtilityWindow: NSPanel {
  var escape: () -> Void = {}
  var revealShortcut: Shortcut.Choice?
  var onRevealShortcut: (() -> Void)?
  var onKeyEquivalent: ((NSEvent) -> Bool)?
  /// A key event the window's owner takes before the field editor sees it (true = consumed).
  var onKeyDown: ((NSEvent) -> Bool)?

  override var canBecomeKey: Bool { true }
  override var canBecomeMain: Bool { false }
  override func cancelOperation(_ sender: Any?) { escape() }

  /// A live update may create a window, but cannot raise one over another app.
  func presentUpdate() {
    guard !isVisible, !isMiniaturized else { return }
    if NSApp.isActive {
      orderFront(nil)
    } else {
      orderBack(nil)
    }
  }

  override func performKeyEquivalent(with event: NSEvent) -> Bool {
    if onKeyEquivalent?(event) == true { return true }
    return super.performKeyEquivalent(with: event)
  }

  override func sendEvent(_ event: NSEvent) {
    // Repeating the reveal shortcut while editing must never modify a draft.
    if revealShortcut?.matches(event) == true {
      onRevealShortcut?()
      return
    }
    if event.type == .keyDown && onKeyDown?(event) == true { return }
    if event.type == .keyDown && event.keyCode == 53 {
      escape()
      return
    }
    super.sendEvent(event)
  }

  init(title: String, size: NSSize, interactive: Bool) {
    super.init(
      contentRect: NSRect(origin: .zero, size: size),
      styleMask: interactive
        ? [.borderless, .nonactivatingPanel]
        : [.titled, .fullSizeContentView, .nonactivatingPanel],
      backing: .buffered, defer: true)
    self.title = title
    accessibilityLabelIfAvailable(title)
    titleVisibility = .hidden
    titlebarAppearsTransparent = true
    isMovableByWindowBackground = true
    isReleasedWhenClosed = false
    isFloatingPanel = false
    level = .normal
    hidesOnDeactivate = false
    becomesKeyOnlyIfNeeded = !interactive
    collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .ignoresCycle]
    let backdrop = NSVisualEffectView(frame: NSRect(origin: .zero, size: size))
    if interactive {
      isOpaque = false
      backgroundColor = .clear
      hasShadow = true
      backdrop.wantsLayer = true
      backdrop.layer?.cornerRadius = 23
      backdrop.layer?.cornerCurve = .continuous
      backdrop.layer?.masksToBounds = true
    }
    backdrop.material = interactive ? .popover : .hudWindow
    backdrop.state = .active
    backdrop.blendingMode = .behindWindow
    contentView = backdrop
    center()
  }

  private func accessibilityLabelIfAvailable(_ title: String) {
    setAccessibilityTitle(title)
  }

  func mount(_ stack: NSStackView, inset: CGFloat = 20) {
    guard let parent = contentView else { return }
    stack.translatesAutoresizingMaskIntoConstraints = false
    parent.addSubview(stack)
    NSLayoutConstraint.activate([
      stack.leadingAnchor.constraint(equalTo: parent.leadingAnchor, constant: inset),
      stack.trailingAnchor.constraint(equalTo: parent.trailingAnchor, constant: -inset),
      stack.topAnchor.constraint(equalTo: parent.topAnchor, constant: inset),
      stack.bottomAnchor.constraint(lessThanOrEqualTo: parent.bottomAnchor, constant: -inset),
    ])
  }
}

@MainActor
func stack(_ items: [NSView], vertical: Bool = false, spacing: CGFloat = 10) -> NSStackView {
  let view = NSStackView(views: items)
  view.orientation = vertical ? .vertical : .horizontal
  view.alignment = vertical ? .leading : .centerY
  view.spacing = spacing
  return view
}

@MainActor
func label(_ text: String, secondary: Bool = false) -> NSTextField {
  let field = NSTextField(labelWithString: text)
  field.font = .systemFont(ofSize: secondary ? 12 : 14, weight: secondary ? .regular : .semibold)
  field.textColor = secondary ? .secondaryLabelColor : .labelColor
  field.lineBreakMode = .byTruncatingMiddle
  field.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
  return field
}

@MainActor
final class Button: NSButton {
  private var actionBlock: () -> Void

  init(_ name: String, _ action: @escaping () -> Void) {
    actionBlock = action
    super.init(frame: .zero)
    title = name
    setAccessibilityLabel(name)
    bezelStyle = .rounded
    target = self
    self.action = #selector(performClickAction)
  }

  required init?(coder: NSCoder) { nil }

  func symbol(_ name: String, help: String, size: CGFloat, tint: NSColor = .secondaryLabelColor) {
    guard let icon = NSImage(systemSymbolName: name, accessibilityDescription: title) else {
      return
    }
    image = icon.withSymbolConfiguration(.init(pointSize: size, weight: .medium))
    imagePosition = .imageOnly
    imageScaling = .scaleNone
    contentTintColor = tint
    isBordered = false
    toolTip = help
  }

  @objc private func performClickAction() { actionBlock() }
}

extension NSScreen {
  var stableName: String {
    (deviceDescription[NSDeviceDescriptionKey("NSScreenNumber")] as? NSNumber)?.stringValue
      ?? "main"
  }
}

@MainActor
final class Floating {
  let window: UtilityWindow
  let name: String
  private(set) var frame: String?
  private static let inset: CGFloat = 16
  private static let font = NSFont.monospacedSystemFont(ofSize: 12, weight: .regular)
  private let body = NSTextField(wrappingLabelWithString: "")
  private let viewport = NSScrollView()
  private let heading = label("")
  private lazy var pinButton = Button("Pin") { [weak self] in self?.pin() }
  private lazy var sourceButton = Button("Evidence") { [weak self] in
    self?.invoke("open_evidence", [:])
  }
  private(set) lazy var hideButton = Button("Hide") { [weak self] in self?.onHide() }
  var onHide: () -> Void = {}
  private let choices = NSStackView()
  private let error = label("", secondary: true)
  private var lastPosition: PanelLayout?
  private var lastReport: Object = [:]
  private var compact = false
  private var viewportHeight: NSLayoutConstraint!
  private var contentSize = NSSize.zero
  var invoke: (String, Object) -> Void = { _, _ in }

  init(_ name: String) {
    self.name = name
    window = UtilityWindow(title: name, size: NSSize(width: 560, height: 260), interactive: false)
    window.appearance = NSAppearance(named: .darkAqua)
    let surface = NSView()
    surface.wantsLayer = true
    surface.layer?.backgroundColor = Ink.color(0x232327).cgColor
    window.contentView = surface
    window.backgroundColor = Ink.color(0x232327)
    heading.font = .systemFont(ofSize: 13, weight: .semibold)
    heading.textColor = Ink.lavender
    heading.toolTip = name
    body.font = Self.font
    body.isSelectable = true
    body.lineBreakMode = .byClipping
    body.setAccessibilityLabel("Evidence and review")
    viewport.drawsBackground = false
    viewport.borderType = .noBorder
    viewport.hasVerticalScroller = true
    viewport.hasHorizontalScroller = true
    viewport.autohidesScrollers = true
    viewport.scrollerStyle = .overlay
    viewport.documentView = body
    viewportHeight = viewport.heightAnchor.constraint(equalToConstant: 100)
    viewportHeight.isActive = true
    let dismiss = Button("Dismiss") { [weak self] in self?.invoke("dismiss", [:]) }
    dismiss.symbol("xmark", help: "Dismiss", size: 11, tint: Ink.muted)
    dismiss.widthAnchor.constraint(equalToConstant: 24).isActive = true
    hideButton.toolTip = "Hide panel (Esc)"
    hideButton.setContentCompressionResistancePriority(.required, for: .horizontal)
    for control in [pinButton, sourceButton, hideButton] {
      control.controlSize = .small
      control.font = .systemFont(ofSize: 11.5, weight: .medium)
    }
    let controls = stack(
      [heading, NSView(), pinButton, sourceButton, hideButton, dismiss], spacing: 6)
    choices.orientation = .horizontal
    choices.spacing = 6
    error.textColor = .systemRed
    error.isHidden = true
    let column = stack([controls, viewport, choices, error], vertical: true, spacing: 9)
    column.detachesHiddenViews = true
    for row in [controls, viewport] as [NSView] {
      row.widthAnchor.constraint(equalTo: column.widthAnchor).isActive = true
    }
    choices.widthAnchor.constraint(lessThanOrEqualTo: column.widthAnchor).isActive = true
    error.widthAnchor.constraint(lessThanOrEqualTo: column.widthAnchor).isActive = true
    window.mount(column, inset: Self.inset)
    window.escape = { [weak self] in self?.onHide() }
  }

  private func pin() {
    invoke(lastReport["pinned"] as? Bool == true ? "follow" : "pin", [:])
  }

  func show(_ report: Object, ordinal: Int) -> Object? {
    guard let requested = report["requested"] as? Object,
      let lines = requested["labels"] as? [String], !lines.isEmpty,
      let hash = report["frame"] as? String,
      let fallback = NSScreen.main ?? NSScreen.screens.first
    else {
      hide()
      return nil
    }
    let position = report["position"] as? Object
    let id = position?["display"] as? String
    let target = NSScreen.screens.first(where: { $0.stableName == id }) ?? fallback
    let area = target.visibleFrame
    let narrow = area.width < 580
    let changed = frame != hash
    lastReport = report
    if changed || narrow != compact {
      compact = narrow
      frame = hash
      let decision = report["question"] is Object
      let title = decision ? "Decision" : "Comparison"
      heading.stringValue = title + (report["pinned"] as? Bool == true ? "   ·   Pinned" : "")
      heading.textColor = decision ? Ink.mint : Ink.lavender
      body.attributedStringValue = styledLines(lines)
      error.isHidden = true
      configureActions(report)
      let widest = lines.reduce(CGFloat.zero) { width, line in
        max(width, (line as NSString).size(withAttributes: [.font: Self.font]).width)
      }
      let width = ceil(widest) + 8
      let cell = body.cell?.cellSize(forBounds: NSRect(x: 0, y: 0, width: width, height: 4_096))
      contentSize = NSSize(width: width, height: ceil(cell?.height ?? 0) + 2)
      body.setFrameSize(contentSize)
    }
    let extra: CGFloat =
      2 * Self.inset + 36 + (choices.isHidden ? 0 : 36) + (error.isHidden ? 0 : 26)
    let controls = choices.isHidden ? 0 : choices.fittingSize.width
    let width = min(704, max(460, max(controls, contentSize.width) + 2 * Self.inset))
    let preferred = NSSize(width: width, height: min(500, contentSize.height + extra))
    guard
      let layout = PanelLayout(
        display: target.stableName, area: area, preferred: preferred,
        x: position?["x"] as? Double ?? 0.92,
        y: position?["y"] as? Double ?? (ordinal.isMultiple(of: 2) ? 0.06 : 0.94))
    else {
      hide()
      return nil
    }
    viewportHeight.constant = max(1, layout.frame.height - extra)
    if layout != lastPosition || !area.contains(window.frame) {
      window.setFrame(layout.frame, display: false)
      lastPosition = layout
    }
    window.presentUpdate()
    window.contentView?.layoutSubtreeIfNeeded()
    if changed {
      let clip = viewport.contentView
      let top = body.isFlipped ? 0 : max(0, body.bounds.height - clip.bounds.height)
      clip.scroll(to: NSPoint(x: 0, y: top))
      viewport.reflectScrolledClipView(clip)
    }
    window.displayIfNeeded()
    // A scrollable view still permits review. Only attest labels all visible at once.
    guard window.isVisible, window.occlusionState.contains(.visible),
      window.screen?.stableName == layout.display, contentSize.height > 2, lines.count <= 20,
      layout.canReport(
        window: window.frame, document: body.bounds, viewport: viewport.documentVisibleRect)
    else { return nil }
    return [
      "block": name, "target": "floating", "frame": hash, "width": requested["width"] ?? 80,
      "height": requested["height"] ?? 20, "display": layout.display,
    ]
  }

  private func styledLines(_ lines: [String]) -> NSAttributedString {
    // Preserve the exact labels and monospace metrics used in the display receipt.
    let text = NSMutableAttributedString(string: "")
    let font = Self.font
    for (index, line) in lines.enumerated() {
      let color: NSColor
      if index == 0 || line.hasPrefix("›") {
        color = index == 0 ? Ink.lavender : Ink.mint
      } else if index == lines.count - 1 {
        color = Ink.muted
      } else {
        color = Ink.paper
      }
      let row = (index == 0 ? "" : "\n") + line
      text.append(
        NSAttributedString(string: row, attributes: [.foregroundColor: color, .font: font]))
    }
    return text
  }

  private func configureActions(_ report: Object) {
    for view in choices.arrangedSubviews {
      choices.removeArrangedSubview(view)
      view.removeFromSuperview()
    }
    let actions = report["actions"] as? [String] ?? []
    pinButton.title = report["pinned"] as? Bool == true ? "Follow" : "Pin"
    pinButton.setAccessibilityLabel(pinButton.title)
    pinButton.isEnabled = actions.contains("pin") || actions.contains("follow")
    sourceButton.isEnabled = actions.contains("open_evidence")
    sourceButton.isHidden = !sourceButton.isEnabled
    if actions.contains("answer"), let q = report["question"] as? Object,
      let options = q["choices"] as? [String]
    {
      let menu = NSPopUpButton()
      menu.addItems(withTitles: options)
      menu.setAccessibilityLabel("Human decision")
      menu.widthAnchor.constraint(lessThanOrEqualToConstant: compact ? 176 : 300).isActive = true
      choices.addArrangedSubview(menu)
      choices.addArrangedSubview(
        Button("Answer") { [weak self, weak menu] in
          guard let choice = menu?.titleOfSelectedItem else { return }
          self?.invoke("answer", ["choice": choice])
        })
      choices.addArrangedSubview(Button("Later") { [weak self] in self?.invoke("defer", [:]) })
    } else if actions.contains("select") {
      let cases = (report["requested"] as? Object)?["cases"] as? [String] ?? []
      let labels = report["case_labels"] as? [String: String] ?? [:]
      addCaseActions(cases, labels: labels, selected: report["case"] as? String)
      choices.addArrangedSubview(
        Button("Regressions first") { [weak self] in
          self?.invoke("reorder", ["order": "regressions_first"])
        })
    }
    choices.isHidden = choices.arrangedSubviews.isEmpty
  }

  private func addCaseActions(_ cases: [String], labels: [String: String], selected: String?) {
    guard !cases.isEmpty else { return }
    let titles = cases.map { labels[$0] ?? "Case \($0.prefix(10))" }
    if !compact && cases.count <= 4 && titles.allSatisfy({ $0.utf8.count <= 10 }) {
      for (id, title) in zip(cases, titles) {
        let select = Button(title) { [weak self] in self?.invoke("select", ["case": id]) }
        select.setAccessibilityLabel("Inspect \(title) · \(id.prefix(10))")
        if selected == id { select.bezelColor = .controlAccentColor }
        choices.addArrangedSubview(select)
      }
    } else {
      let menu = NSPopUpButton()
      menu.setAccessibilityLabel("Visible cases")
      for (id, title) in zip(cases, titles) {
        menu.addItem(withTitle: "\(title) · \(id.prefix(10))")
      }
      if let selected, let index = cases.firstIndex(of: selected) { menu.selectItem(at: index) }
      menu.widthAnchor.constraint(lessThanOrEqualToConstant: compact ? 122 : 266).isActive = true
      choices.addArrangedSubview(menu)
      choices.addArrangedSubview(
        Button("Inspect") { [weak self, weak menu] in
          guard let index = menu?.indexOfSelectedItem, cases.indices.contains(index) else { return }
          self?.invoke("select", ["case": cases[index]])
        })
    }
  }

  func notify(_ text: String) {
    error.stringValue = text
    error.toolTip = text
    error.isHidden = text.isEmpty
  }

  func hide() {
    window.orderOut(nil)
    body.stringValue = ""
    for item in choices.arrangedSubviews {
      choices.removeArrangedSubview(item)
      item.removeFromSuperview()
    }
    lastReport = [:]
    lastPosition = nil
    frame = nil
  }
}

/// Pill draft focus: a restored draft comes back with the caret at the end.
extension Pill {
  func managerDraftRequest(for route: Destination, epoch: String) -> Object? {
    guard canShareManagerDraft(for: route),
      (draft.currentEditor() as? NSTextView)?.hasMarkedText() != true else { return nil }
    let shared = sharedManagerDrafts[route]
    let text = draft.stringValue
    if text == (shared?.text ?? "") { return ["epoch": epoch] }
    return ["epoch": epoch, "revision": shared?.revision ?? "", "text": text]
  }

  func receiveManagerDraft(_ reply: Object, for route: Destination, request: Object) {
    guard canShareManagerDraft(for: route),
      reply["run"] as? String == route.run, let revision = reply["revision"] as? String,
      let text = reply["text"] as? String, let conflict = reply["conflict"] as? Bool else { return }
    if conflict {
      if request["text"] != nil { setStatus("Manager draft changed elsewhere · local draft kept") }
      return
    }
    let prior = sharedManagerDrafts[route]?.text ?? ""
    let expected = request["text"] as? String ?? prior
    // A write may have landed while the owner typed more characters. Advance only its base.
    if request["text"] != nil { sharedManagerDrafts[route] = (revision, text) }
    guard draft.stringValue == expected, (draft.currentEditor() as? NSTextView)?.hasMarkedText() != true else { return }
    sharedManagerDrafts[route] = (revision, text)
    guard draft.stringValue != text else { return }
    draftSource = "shared"
    draft.stringValue = text
    if let editor = draft.currentEditor() {
      editor.string = text
      editor.selectedRange = NSRange(location: (text as NSString).length, length: 0)
    }
    updateSend()
  }

  /// Focus the draft with the caret at the end and nothing selected: an NSTextField selects all
  /// of its text when it becomes first responder, so the first key would replace a restored draft.
  func focusDraft(reveal: Bool = false) {
    window.makeFirstResponder(draft)
    collapseDraftSelection()
    if reveal {
      let selected = draft.currentEditor()?.selectedRange.length ?? 0
      PillDraftLog.append(["source": "reveal", "project": activeSession?.run ?? "", "route": delivery,
                           "old": draft.stringValue.count, "new": draft.stringValue.count,
                           "selected": selected])
    }
  }

  /// A whole-draft selection (the field's own select-all) becomes a caret at the end.
  func collapseDraftSelection() {
    guard let editor = draft.currentEditor() else { return }
    let length = (editor.string as NSString).length
    let range = editor.selectedRange
    guard length > 0, range.length > 0, range.location == 0, range.length == length else { return }
    editor.selectedRange = NSRange(location: length, length: 0)
  }
}

/// Pill draft diagnostics: one JSON line per change, lengths only, in
/// `~/Library/Logs/Synth Code/pill-drafts.jsonl` (rotated past 1 MB).
enum PillDraftLog {
  static let url: URL? = FileManager.default.urls(for: .libraryDirectory, in: .userDomainMask).first?
    .appendingPathComponent("Logs/Synth Code/pill-drafts.jsonl")

  static func append(_ fields: [String: Any]) {
    guard let url else { return }
    var line = fields
    line["at"] = ISO8601DateFormatter().string(from: Date())
    line["uptime"] = ProcessInfo.processInfo.systemUptime
    guard var data = try? JSONSerialization.data(withJSONObject: line, options: [.sortedKeys]) else { return }
    data.append(10)
    let manager = FileManager.default
    try? manager.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
    if let size = (try? manager.attributesOfItem(atPath: url.path))?[.size] as? Int, size > 1_048_576 {
      try? manager.removeItem(at: url)
    }
    if let handle = try? FileHandle(forWritingTo: url) {
      defer { try? handle.close() }
      _ = try? handle.seekToEnd()
      try? handle.write(contentsOf: data)
    } else {
      try? data.write(to: url)
    }
  }
}
