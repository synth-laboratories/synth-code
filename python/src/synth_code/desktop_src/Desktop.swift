import AppKit
import QuartzCore

/// Opaque text keeps the same tone over the sidebar, bubbles and selection.
enum WorkspaceType {
  private static func ink(_ light: UInt32, _ dark: UInt32) -> NSColor {
    NSColor(name: nil) { appearance in
      let match = appearance.bestMatch(from: [
        .aqua, .darkAqua, .accessibilityHighContrastAqua, .accessibilityHighContrastDarkAqua
      ])
      if match == .accessibilityHighContrastAqua || match == .accessibilityHighContrastDarkAqua {
        return .labelColor
      }
      let value = match == .darkAqua ? dark : light
      return NSColor(srgbRed: CGFloat(value >> 16) / 255, green: CGFloat((value >> 8) & 255) / 255,
                     blue: CGFloat(value & 255) / 255, alpha: 1)
    }
  }

  static let sidebar = ink(0x484A4D, 0xC9CBCE)
  static let body = ink(0x292C30, 0xE3E4E6)
  static let muted = ink(0x5F6266, 0xA7A9AC)
  /// The edge of a field or a card that stands on the page: 3:1 on every ground of the workspace.
  static let edge = ink(0x8A8D90, 0x74777A)
  /// The ground of a list beside the page. The notebook's side list and `studio.css` hold the same.
  static let sideList = ink(0xFAFAFA, 0x242424)
  static let readingWeight = NSFont.Weight(rawValue: -0.055)
  static func reading(_ size: CGFloat) -> NSFont {
    .systemFont(ofSize: size, weight: readingWeight)
  }

  static func modelName(_ id: String) -> String {
    if id.lowercased().hasPrefix("inkling-2-mini") { return "Inkling 2 Mini" + id.dropFirst("inkling-2-mini".count) }
    let parts = id.split(separator: "-", omittingEmptySubsequences: false)
    guard parts.count >= 2, parts[0] == "gpt", parts[1].first?.isNumber == true,
          parts.dropFirst(2).allSatisfy({ !$0.isEmpty }) else { return id }
    return (["GPT-" + parts[1]] + parts.dropFirst(2).map { $0.capitalized }).joined(separator: " ")
  }
}

@MainActor
private final class WorkspaceCanvas: NSView {
  override var isFlipped: Bool { true }
  /// Takes lines of the notebook that are dropped here.
  var onDrop: ((NSPasteboard) -> Bool)?
  private var underDrag = false { didSet { showEdge() } }
  /// The message field in this box. The box shows its focus, so the field has no ring of its own.
  weak var field: ComposerField? {
    didSet {
      field?.focusRingType = .none
      field?.onFocus = { [weak self] in self?.showEdge() }
    }
  }
  /// The accent under a drop and while the cursor is in the field, the calm edge otherwise.
  func showEdge() {
    let lit = underDrag || field?.currentEditor() != nil
    effectiveAppearance.performAsCurrentDrawingAppearance {
      layer?.borderColor = (lit ? StateTone.accent.color : WorkspaceType.edge).cgColor
    }
    layer?.borderWidth = lit ? 2 : 1
  }
  override func draggingEntered(_ sender: NSDraggingInfo) -> NSDragOperation {
    guard onDrop != nil else { return [] }
    underDrag = true
    return .copy
  }
  override func draggingExited(_ sender: NSDraggingInfo?) { if underDrag { underDrag = false } }
  override func performDragOperation(_ sender: NSDraggingInfo) -> Bool { onDrop?(sender.draggingPasteboard) ?? false }
  override func concludeDragOperation(_ sender: NSDraggingInfo?) { if underDrag { underDrag = false } }
  var arrange: (() -> Void)?
  var onAppearance: (() -> Void)?
  var fill: NSColor?
  override func draw(_ rect: NSRect) {
    guard let fill else { return }
    fill.setFill()
    rect.intersection(bounds).fill()
  }

  override func layout() {
    super.layout()
    arrange?()
  }

  override func viewDidChangeEffectiveAppearance() {
    super.viewDidChangeEffectiveAppearance()
    onAppearance?()
    needsLayout = true
  }
}

@MainActor
private final class Divider: NSView {
  var move: (CGFloat) -> Void = { _ in }
  override func resetCursorRects() { addCursorRect(bounds, cursor: .resizeLeftRight) }
  override func mouseDragged(with event: NSEvent) { move(event.locationInWindow.x) }
  override func draw(_ rect: NSRect) {
    NSColor.separatorColor.setFill()
    NSRect(x: floor(bounds.midX), y: 0, width: 1, height: bounds.height).fill()
  }
}

/// What a host puts beside the model name. It gives up its words when the line under the message is short.
@MainActor
protocol ComposerChip: NSView {
  var iconOnly: Bool { get set }
  /// The width of the mark and its words, whichever of the two is shown.
  var wordsWidth: CGFloat { get }
}

/// Text that goes on over the head or the foot of a conversation fades out instead of being cut through a line.
@MainActor
private final class ConversationEdge: NSView {
  enum End: String { case head = "conversation.head", foot = "conversation.foot" }
  static let height: CGFloat = 20
  private let end: End

  init(_ end: End) {
    self.end = end
    super.init(frame: .zero)
    identifier = NSUserInterfaceItemIdentifier(end.rawValue)
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { fatalError("Use init(_:)") }

  override var isFlipped: Bool { true }
  override func hitTest(_ point: NSPoint) -> NSView? { nil }
  override func draw(_ rect: NSRect) {
    let ground = NSColor.controlBackgroundColor
    NSGradient(colors: [ground, ground.withAlphaComponent(0.85), ground.withAlphaComponent(0)], atLocations: [0, 0.35, 1],
      colorSpace: .sRGB)?.draw(in: bounds, angle: end == .head ? 90 : -90)
  }
}

/// Only the workspace intercepts function keys. Text editing and terminal input stay native.
@MainActor
final class WorkspaceWindow: NSWindow, WorkspaceKeyboardNavigation {
  var handleAgentKey: ((NSEvent) -> Bool)?
  var pointerMoved: ((NSPoint) -> Void)?
  var onUse: ((NSEvent) -> Void)?

  /// The Tab key reaches a view added after the window was made.
  override init(contentRect: NSRect, styleMask style: NSWindow.StyleMask, backing: NSWindow.BackingStoreType, defer flag: Bool) {
    super.init(contentRect: contentRect, styleMask: style, backing: backing, defer: flag)
    autorecalculatesKeyViewLoop = true
  }

  override func sendEvent(_ event: NSEvent) {
    if event.type == .mouseMoved || event.type == .leftMouseDragged || event.type == .scrollWheel {
      pointerMoved?(event.locationInWindow)
    }
    if event.isUse { onUse?(event) }
    if event.type == .keyDown, handleAgentKey?(event) == true { return }
    super.sendEvent(event)
  }
}

@MainActor
private final class AgentList: NSView {
  override var isFlipped: Bool { true }
  override var acceptsFirstResponder: Bool { true }
  var lostFocus: (() -> Void)?
  var branches = NSBezierPath()
  override func resignFirstResponder() -> Bool {
    lostFocus?()
    return true
  }
  override func draw(_ dirtyRect: NSRect) {
    NSColor.labelColor.withAlphaComponent(0.17).setStroke()
    branches.stroke()
  }

  func branch(x: CGFloat, top: CGFloat, last: CGFloat, rows: [CGFloat]) {
    branches.move(to: NSPoint(x: x, y: top))
    branches.line(to: NSPoint(x: x, y: last - 5))
    for y in rows {
      branches.move(to: NSPoint(x: x, y: y - 5))
      branches.curve(to: NSPoint(x: x + 5, y: y),
                     controlPoint1: NSPoint(x: x, y: y - 1),
                     controlPoint2: NSPoint(x: x + 1, y: y))
      branches.line(to: NSPoint(x: x + 14, y: y))
    }
  }
}

@MainActor
final class ComposerField: NSTextField {
  /// What one request to the client holds: `DESKTOP_MESSAGE_BYTES_MAX` there.
  static let maxDraftBytes = 40_960
  /// Manager, and a turn that goes on, take a short text.
  static let maxShortBytes = 2_048
  /// The cursor came into the field or left it.
  var onFocus: (() -> Void)?

  override func becomeFirstResponder() -> Bool {
    guard super.becomeFirstResponder() else { return false }
    (currentEditor() as? NSTextView)?.insertionPointColor = StateTone.accent.color
    onFocus?()
    return true
  }

  override func textDidEndEditing(_ notification: Notification) {
    super.textDidEndEditing(notification)
    onFocus?()
  }

  // AppKit's default accessibility setter can change the exposed value without
  // editing the draft. Notify the same observers as typing, without sending.
  override func setAccessibilityValue(_ value: Any?) {
    if let text = value as? String { replaceText(text) }
  }

  /// Edits the draft as typing does. Returns whether the field now holds `text`.
  @discardableResult
  func replaceText(_ text: String) -> Bool {
    guard text != stringValue else { return true }
    guard isEnabled, isEditable, !isHiddenOrHasHiddenAncestor,
          !text.utf8.contains(0), text.utf8.count <= ComposerField.maxDraftBytes else { return false }
    if let editor = currentEditor() as? NSTextView {
      guard !editor.hasMarkedText(), editor.isEditable else { return false }
      let range = NSRange(location: 0, length: (editor.string as NSString).length)
      guard editor.shouldChangeText(in: range, replacementString: text) else { return false }
      editor.replaceCharacters(in: range, with: text)
      editor.didChangeText()
    } else {
      stringValue = text
      NotificationCenter.default.post(name: NSControl.textDidChangeNotification, object: self)
    }
    return true
  }
}

@MainActor
final class WorkspaceRow: NSButton {
  private let run: () -> Void
  private let caption: NSTextField
  var trailingInset: CGFloat = 0
  private let glyph: NSImageView
  private(set) var selected: Bool
  private var inside = false
  private var tracking: NSTrackingArea?

  init(_ name: String, icon: String, selected: Bool, detail: String?, action: @escaping () -> Void) {
    run = action
    self.selected = selected
    caption = label(name)
    glyph = NSImageView()
    super.init(frame: .zero)
    title = ""
    isBordered = false
    setButtonType(.momentaryChange)
    target = self
    self.action = #selector(activated)
    setAccessibilityLabel(name)
    setAccessibilityValue(selected ? "Selected" : "")
    toolTip = detail ?? name
    caption.font = WorkspaceType.reading(13)
    caption.lineBreakMode = .byTruncatingTail
    caption.textColor = selected ? WorkspaceType.body : WorkspaceType.sidebar
    caption.attributedStringValue = spacedTitle(name)
    glyph.image = icon.isEmpty ? nil : NSImage(systemSymbolName: icon, accessibilityDescription: nil)?
      .withSymbolConfiguration(.init(pointSize: 13, weight: .regular))
    glyph.contentTintColor = selected ? .labelColor : WorkspaceType.muted
    addSubview(glyph)
    addSubview(caption)
  }

  required init?(coder: NSCoder) { nil }

  /// The line that every word in this row stands on, whatever its size.
  var baseline: CGFloat { ((bounds.height + WorkspaceType.reading(13).capHeight) / 2).rounded() }

  private func spacedTitle(_ title: String) -> NSAttributedString {
    let style = NSMutableParagraphStyle()
    style.lineBreakMode = .byTruncatingTail
    return NSAttributedString(string: title, attributes: [.kern: 0.13, .paragraphStyle: style,
                                                    .font: caption.font ?? WorkspaceType.reading(13),
                                                    .foregroundColor: caption.textColor ?? WorkspaceType.sidebar])
  }

  func styleActivity() {
    caption.font = WorkspaceType.reading(13)
    caption.textColor = WorkspaceType.muted
    caption.attributedStringValue = spacedTitle(caption.stringValue)
  }

  func setAgentCaption(summary: String, available: CGFloat) {
    caption.font = WorkspaceType.reading(13)
    caption.attributedStringValue = spacedTitle(caption.stringValue)
    trailingInset = max(0, bounds.width - available)
    needsLayout = true
    let start = ceil(caption.intrinsicContentSize.width) + 18
    guard !summary.isEmpty, available - start > 62 else { return }
    let note = label(summary, secondary: true)
    note.identifier = Self.agentDecoration
    note.font = WorkspaceType.reading(13)
    note.lineBreakMode = .byTruncatingTail
    note.stand(on: baseline, x: start, width: available - start)
    addSubview(note)
  }

  /// Selection changes restyle this row in place, so the row and its accessibility element survive a click.
  func setSelected(_ value: Bool) {
    guard value != selected else { return }
    selected = value
    setAccessibilityValue(value ? "Selected" : "")
    caption.textColor = value ? WorkspaceType.body : WorkspaceType.sidebar
    caption.attributedStringValue = spacedTitle(caption.stringValue)
    glyph.contentTintColor = value ? .labelColor : WorkspaceType.muted
    needsDisplay = true
  }

  func setIcon(_ icon: String) {
    glyph.image = icon.isEmpty ? nil : NSImage(systemSymbolName: icon, accessibilityDescription: nil)?
      .withSymbolConfiguration(.init(pointSize: 13, weight: .regular))
  }

  /// Marks the state, clock and summary views an agent row adds, so a state change replaces only those.
  static let agentDecoration = NSUserInterfaceItemIdentifier("tray.agent.decoration")

  /// Clears this agent row's state, clock and summary and sets its name and detail; the row itself stays.
  func resetAgent(name: String, detail: String) {
    subviews.filter { $0.identifier == Self.agentDecoration }.forEach { $0.removeFromSuperview() }
    caption.attributedStringValue = spacedTitle(name)
    setAccessibilityLabel(detail)
    toolTip = detail
  }

  func rename(_ name: String) {
    caption.attributedStringValue = spacedTitle(name)
    setAccessibilityLabel(name)
    toolTip = name
  }

  override func layout() {
    super.layout()
    glyph.frame = NSRect(x: 10, y: floor((bounds.height - 17) / 2), width: 17, height: 17)
    let inset: CGFloat = glyph.image == nil ? 8 : 36
    caption.stand(on: baseline, x: inset, width: max(20, bounds.width - inset - 5 - trailingInset))
    caption.isHidden = bounds.width < inset + 20
  }

  override func hitTest(_ point: NSPoint) -> NSView? {
    guard let hit = super.hitTest(point) else { return nil }
    if let button = hit as? NSButton, button !== self { return button }
    return self
  }

  override func updateTrackingAreas() {
    super.updateTrackingAreas()
    if let tracking { removeTrackingArea(tracking) }
    let area = NSTrackingArea(
      rect: .zero, options: [.activeInKeyWindow, .mouseEnteredAndExited, .inVisibleRect],
      owner: self, userInfo: nil)
    addTrackingArea(area)
    tracking = area
  }

  override func mouseEntered(with event: NSEvent) { inside = true; needsDisplay = true }
  override func mouseExited(with event: NSEvent) { inside = false; needsDisplay = true }
  override func draw(_ dirtyRect: NSRect) {
    guard selected || inside || isHighlighted else { return }
    NSColor.labelColor.withAlphaComponent(selected || isHighlighted ? 0.049 : 0.029).setFill()
    NSBezierPath(roundedRect: bounds, xRadius: 8, yRadius: 8).fill()
  }

  @objc private func activated() { run() }
}

/// This project's saved Units and Recall, from the same `/memory` code path the terminal uses.
/// A change updates the rows in place; a change the runtime did not journal says `Saved · not journaled`.
@MainActor
private final class MemoryRows: NSView {
  static let height: CGFloat = 112
  private let note = NSSecureTextField()
  private lazy var remember = Button("Remember") { [weak self] in
    guard let self, self.loaded, self.recallOn, !self.busy,
          !self.note.stringValue.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return }
    self.run("remember")
  }

  func takeNote() -> String {
    defer { clearNote() }
    return note.stringValue
  }

  func clearNote() {
    note.abortEditing()
    note.stringValue = ""
  }

  private let units = label("", secondary: true)
  private let recall = label("", secondary: true)
  private let result = label("", secondary: true)
  private let unitsMenu = NSPopUpButton(frame: .zero, pullsDown: true)
  private lazy var undo = Button("Undo") { [weak self] in self?.run("undo") }
  private lazy var recallToggle = Button("On") { [weak self] in
    guard let self else { return }
    self.run(self.recallOn ? "recall off" : "recall on")
  }
  private let run: (String) -> Void
  private var recallOn = false
  private var canUndo = false
  private(set) var loaded = false
  var busy = false { didSet { refreshEnabled() } }

  override var isFlipped: Bool { true }

  init(run: @escaping (String) -> Void) {
    self.run = run
    super.init(frame: .zero)
    for (view, id) in [(units, "memory.units"), (recall, "memory.recall"), (result, "memory.result")] as [(NSTextField, String)] {
      view.font = .systemFont(ofSize: 11)
      view.lineBreakMode = .byTruncatingTail
      view.identifier = NSUserInterfaceItemIdentifier(id)
      view.setAccessibilityIdentifier(id)
      addSubview(view)
    }
    unitsMenu.identifier = NSUserInterfaceItemIdentifier("memory.units.menu")
    unitsMenu.setAccessibilityIdentifier("memory.units.menu")
    unitsMenu.setAccessibilityTitle("Units")
    unitsMenu.setAccessibilityLabel("Units")
    unitsMenu.controlSize = .small
    unitsMenu.target = self
    unitsMenu.action = #selector(chooseUnits(_:))
    unitsMenu.addItem(withTitle: "Units")
    undo.identifier = NSUserInterfaceItemIdentifier("memory.units.undo")
    undo.setAccessibilityIdentifier("memory.units.undo")
    recallToggle.identifier = NSUserInterfaceItemIdentifier("memory.recall.toggle")
    recallToggle.setAccessibilityIdentifier("memory.recall.toggle")
    note.setAccessibilityLabel("Project memory")
    note.setAccessibilityIdentifier("memory.note")
    note.placeholderString = "Project memory"
    addSubview(note)
    remember.setAccessibilityLabel("Remember")
    remember.setAccessibilityIdentifier("memory.remember")
    for button in [undo, recallToggle, remember] {
      button.controlSize = .small
      button.font = .systemFont(ofSize: 11)
      addSubview(button)
    }
    addSubview(unitsMenu)
  }

  required init?(coder: NSCoder) { nil }

  /// Updates the rows from a `desktop-memory` answer; only text and states change, no view is rebuilt.
  func apply(_ state: Object) {
    loaded = true
    units.stringValue = state["units"] as? String ?? ""
    units.setAccessibilityLabel(units.stringValue)
    recall.stringValue = state["recall"] as? String ?? ""
    recall.setAccessibilityLabel(recall.stringValue)
    recallOn = state["recall_on"] as? Bool == true
    canUndo = state["can_undo"] as? Bool == true
    let toggleTitle = recallOn ? "Off" : "On"
    recallToggle.title = toggleTitle
    recallToggle.setAccessibilityLabel(toggleTitle)
    setChoices(state["units_choices"] as? [[String]] ?? [], current: state["units_value"] as? String)
    let rows = state["rows"] as? [String] ?? []
    showResult(state["journaled"] as? Bool == false ? rows.last ?? "" : rows.first ?? "")
    refreshEnabled()
  }

  func fail(_ message: String) {
    showResult(message)
  }

  private func showResult(_ text: String) {
    result.stringValue = text
    result.setAccessibilityLabel(text)
    result.isHidden = text.isEmpty
  }

  private func setChoices(_ choices: [[String]], current: String?) {
    let wanted = choices.compactMap { $0.count == 2 ? ($0[0], $0[1]) : nil }
    let shown = unitsMenu.itemArray.dropFirst().map { ($0.representedObject as? String ?? "", $0.title) }
    if !shown.elementsEqual(wanted, by: { $0.0 == $1.0 && $0.1 == $1.1 }) {
      while unitsMenu.numberOfItems > 1 { unitsMenu.removeItem(at: 1) }
      for (value, title) in wanted {
        unitsMenu.addItem(withTitle: title)
        unitsMenu.lastItem?.representedObject = value
      }
    }
    for item in unitsMenu.itemArray.dropFirst() {
      item.state = item.representedObject as? String == current ? .on : .off
    }
  }

  private func refreshEnabled() {
    unitsMenu.isEnabled = loaded && !busy
    undo.isHidden = !canUndo
    undo.isEnabled = !busy
    recallToggle.isEnabled = loaded && !busy
    note.isEnabled = loaded && recallOn && !busy
    remember.isEnabled = note.isEnabled
    if !recallOn { clearNote() }
  }

  @objc private func chooseUnits(_ sender: NSPopUpButton) {
    guard let value = sender.selectedItem?.representedObject as? String else { return }
    run("units " + value)
  }

  override func layout() {
    super.layout()
    let width = bounds.width
    units.frame = NSRect(x: 0, y: 4, width: max(0, width - 150), height: 16)
    unitsMenu.frame = NSRect(x: width - 146, y: 0, width: 84, height: 24)
    undo.frame = NSRect(x: width - 58, y: 0, width: 58, height: 24)
    recall.frame = NSRect(x: 0, y: 32, width: max(0, width - 70), height: 16)
    recallToggle.frame = NSRect(x: width - 58, y: 28, width: 58, height: 24)
    note.frame = NSRect(x: 0, y: 56, width: max(0, width - 96), height: 24)
    remember.frame = NSRect(x: width - 90, y: 56, width: 90, height: 24)
    result.frame = NSRect(x: 0, y: 88, width: width, height: 16)
  }
}

/// A second view into the active client. Opening a workspace never starts a job.
/// The split shares the retained native panel host, including the trust badge.
@MainActor
final class Desktop: NSObject, NSWindowDelegate, NSPopoverDelegate {
  struct Item: Equatable {
    let title: String
    let destination: Destination

    func matches(_ query: String) -> Bool {
      query.isEmpty || title.localizedCaseInsensitiveContains(query)
        || URL(fileURLWithPath: destination.workspace).lastPathComponent.localizedCaseInsensitiveContains(query)
    }
  }

  let window = WorkspaceWindow(
    contentRect: NSRect(x: 0, y: 0, width: 1310, height: 820),
    styleMask: [.titled, .closable, .miniaturizable, .resizable],
    backing: .buffered, defer: true)
  private let root = WorkspaceCanvas()
  private lazy var settingsRow = WorkspaceRow("Account", icon: "person.crop.circle", selected: false, detail: nil) {
    [weak self] in self?.showAccount()
  }
  let authCoordinator = AuthSessionCoordinator()
  let deviceChallengeSheet = DeviceCodeChallengeSheet()
  var onAuthRPC: AuthSessionCoordinator.AuthRPC? {
    get { authCoordinator.transport }
    set { authCoordinator.transport = newValue }
  }
  var onAuthStateChanged: (() -> Void)?
  /// Shows an account's message where the composer is out of sight. False leaves it to the composer.
  var onAccountMessage: (String) -> Bool = { _ in false }

  private func wireAuthCoordinator() {
    authCoordinator.onSnapshotsChanged = { [weak self] _ in
      guard let self else { return }
      if self.authCoordinator.snapshots.values.contains(where: \.authenticated) { self.usageReader.accountless = false }
      self.syncAuthIndicators()
      self.renderUsage()
      let synth = self.authCoordinator.snapshot(for: .synth)
      if synth.authenticated, let id = synth.accountID ?? synth.identityLabel, !id.isEmpty { self.onIdentity(id, synth.identityLabel) }
      self.onAuthStateChanged?()
    }
    authCoordinator.onChallengeChanged = { [weak self] challenge in
      guard let self else { return }
      if let challenge {
        self.deviceChallengeSheet.present(challenge, from: self.window.isVisible ? self.window : nil)
      } else {
        self.deviceChallengeSheet.dismiss()
      }
      self.syncAuthIndicators()
    }
    authCoordinator.onStatusMessage = { [weak self] message in
      guard let self, !self.onAccountMessage(message), !self.sending else { return }
      self.notice.stringValue = message
    }
    authCoordinator.onProviderInvalidated = { [weak self] provider, _ in
      guard let self else { return }
      // Invalidate only the affected provider's cached usage; preserve active run, recipient, and draft.
      self.usageReader.forget(provider)
      self.invalidateSettings()
      self.syncAuthIndicators()
      self.renderUsage()
    }
    deviceChallengeSheet.onCancel = { [weak self] attemptId in
      Task { @MainActor [weak self] in
        await self?.authCoordinator.cancel(attemptId: attemptId)
        self?.syncAuthIndicators()
      }
    }
  }

  private func syncAuthIndicators() {
    signIn.title = authCoordinator.isSigningIn ? "Cancel sign-in" : "Sign in"
    placeComposerActions()
    let synth = authCoordinator.snapshot(for: .synth)
    let chatgpt = authCoordinator.snapshot(for: .chatgpt)
    if authCoordinator.inFlightOperation == "begin" || authCoordinator.activeAttemptId != nil {
      settingsRow.rename("Signing in…")
    } else if authCoordinator.inFlightOperation == "sign-out" {
      settingsRow.rename("Signing out…")
    } else if let needs = Self.accountsNeedingSignIn(
      synth: synth, chatgpt: chatgpt, route: authCoordinator.activeCoreProvider) {
      // Name the account that needs it: a working ChatGPT sign-in must not read as a general sign-in.
      settingsRow.rename(Self.signInNeededLabel(synth: needs.synth, chatgpt: needs.chatgpt))
    } else if synth.authenticated && chatgpt.authenticated {
      settingsRow.rename("Accounts")
    } else if synth.authenticated {
      settingsRow.rename("Synth")
    } else if chatgpt.authenticated {
      settingsRow.rename(chatgpt.sourceLabel.map { "ChatGPT · " + $0 } ?? "ChatGPT")
    } else {
      settingsRow.rename("Account")
    }
  }

  func cancelAccountAction() {
    deviceChallengeSheet.dismiss()
    Task { @MainActor [weak self] in
      await self?.authCoordinator.cancel()
      self?.syncAuthIndicators()
    }
  }

  func accountMenu() -> NSMenu {
    let menu = NSMenu()
    menu.autoenablesItems = false
    if authCoordinator.activeAttemptId != nil || authCoordinator.inFlightOperation != nil {
      let labelTitle = authCoordinator.inFlightOperation == "sign-out" ? "Signing out…" : "Signing in…"
      menu.addItem(withTitle: labelTitle, action: nil, keyEquivalent: "").isEnabled = false
      if authCoordinator.activeChallenge != nil {
        menu.addItem(withTitle: "Show device code…", action: #selector(reopenDeviceChallenge), keyEquivalent: "").target = self
      }
      menu.addItem(withTitle: "Cancel sign-in", action: #selector(cancelLogin), keyEquivalent: "").target = self
      menu.addItem(.separator())
    }

    let synth = authCoordinator.snapshot(for: .synth)
    menu.addItem(.sectionHeader(title: "Synth"))
    menu.addItem(withTitle: synth.conciseSummaryLine, action: nil, keyEquivalent: "").isEnabled = false
    if synth.needsRecovery, let recoveryTitle = synth.effectiveRecoveryTitle {
      let item = menu.addItem(withTitle: recoveryTitle, action: #selector(recoverAccount(_:)), keyEquivalent: "")
      item.target = self
      item.representedObject = [
        "provider": AuthProviderKind.synth.rawValue,
        "reason_category": synth.reasonCategory ?? "",
      ]
    }
    if synth.authenticated {
      menu.addItem(withTitle: "Sign out of Synth…", action: #selector(signOutSynth), keyEquivalent: "").target = self
    } else {
      menu.addItem(withTitle: "Sign in with Synth", action: #selector(signInSynth), keyEquivalent: "").target = self
    }

    menu.addItem(.separator())
    let chatgpt = authCoordinator.snapshot(for: .chatgpt)
    menu.addItem(.sectionHeader(title: "ChatGPT"))
    menu.addItem(withTitle: chatgpt.conciseSummaryLine, action: nil, keyEquivalent: "").isEnabled = false
    if chatgpt.needsRecovery, let recoveryTitle = chatgpt.effectiveRecoveryTitle {
      let item = menu.addItem(withTitle: recoveryTitle, action: #selector(recoverAccount(_:)), keyEquivalent: "")
      item.target = self
      item.representedObject = [
        "provider": AuthProviderKind.chatgpt.rawValue,
        "reason_category": chatgpt.reasonCategory ?? "",
      ]
    }
    if chatgpt.authenticated {
      menu.addItem(withTitle: "Sign out of ChatGPT…", action: #selector(signOutChatGPT), keyEquivalent: "").target = self
    } else {
      menu.addItem(withTitle: "Sign in with ChatGPT", action: #selector(signInChatGPT), keyEquivalent: "").target = self
    }

    menu.addItem(.separator())
    menu.addItem(withTitle: "Plugins…", action: #selector(accountPlugins), keyEquivalent: "").target = self
    menu.addItem(withTitle: "Settings…", action: #selector(accountSettings), keyEquivalent: "").target = self
    return menu
  }

  private func showAccount() {
    accountMenu().popUp(positioning: nil, at: NSPoint(x: 0, y: settingsRow.bounds.maxY), in: settingsRow)
  }

  @objc private func accountPlugins() { openPlugins() }
  @objc private func accountSettings() { onSettings() }

  // MARK: - SUB-1143: Unified Option A Host Hooks
  private var unifiedHosted = false
  private var activeNotebookWorkspace: String?
  var isUnifiedHosted: Bool { unifiedHosted }
  var isAccountlessOffline: Bool { usageReader.accountless }
  var onDelegateResearchSurface: ((String) -> Void)?
  var onPendingStateChanged: (() -> Void)?
  var onUnifiedToggleSidebar: (() -> Void)?
  var pendingApprovalCount: Int { approval != nil ? 1 : 0 }
  var hasBusyTurnOrWorker: Bool { link == .live && (coreBusy || workers.contains(where: \.running)) }
  private var researchHostMode: ResearchHostMode {
    #if SYNTH_NOTEBOOK
      return unifiedHosted ? .unifiedNotebook : .standaloneLite
    #else
      return .standaloneLite
    #endif
  }

  /// For the shell of the one window, which shows them in all its modes.
  var accountControls: (account: NSView, usage: NSView) { (settingsRow, usage) }

  func setUnifiedHost(hosted: Bool) {
    guard unifiedHosted != hosted else { return }
    unifiedHosted = hosted
    researchPanel.hostMode = researchHostMode
    if hosted {
      window.styleMask.remove(.fullSizeContentView)
      window.titleVisibility = .visible
      window.titlebarAppearsTransparent = false
      window.titlebarSeparatorStyle = .automatic
      activeResearchSurface = nil
      if drawer == .experiments { drawer = nil }
    } else {
      window.styleMask.insert(.fullSizeContentView)
      window.titleVisibility = .hidden
      window.titlebarAppearsTransparent = true
      window.titlebarSeparatorStyle = .none
    }
    buildMenu()
    arrange()
  }

  func setAccountlessOffline(_ offline: Bool) { usageReader.accountless = offline }

  func setActiveNotebookWorkspace(_ path: String?) {
    activeNotebookWorkspace = path
    if current == nil { refresh() }
  }

  /// A control its host keeps beside the model name.
  private var composerChip: (any ComposerChip)?

  func setComposerChip(_ chip: any ComposerChip) {
    composerChip?.removeFromSuperview()
    composerChip = chip
    composer.addSubview(chip)
    composerChipResized()
  }

  func composerChipResized() { root.needsLayout = true }

  func openPendingApproval() {
    if approval != nil { reviewRequest() }
  }

  static func formatNotebookAskDraft(context: Object, instruction: String?) -> String {
    let excerpt = (context["excerpt"] as? String ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
    let target = (context["target_id"] as? String ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
    let kind = (context["kind"] as? String ?? "block").trimmingCharacters(in: .whitespacesAndNewlines)
    let note = (instruction ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
    var parts = [String]()
    if !note.isEmpty { parts.append(note) }
    if !excerpt.isEmpty {
      let place = (context["place"] as? String).map { " · " + $0 } ?? ""
      let ref = place + (target.isEmpty ? "" : " [\(kind):\(target)]")
      parts.append("Notebook\(ref):\n> " + excerpt.replacingOccurrences(of: "\n", with: "\n> "))
    } else if !target.isEmpty {
      parts.append("Notebook [\(kind):\(target)]")
    }
    return parts.joined(separator: "\n\n")
  }

  /// Lines of the notebook were dropped on the message box.
  func acceptDrops(of type: NSPasteboard.PasteboardType, _ drop: @escaping (NSPasteboard) -> Bool) {
    composer.onDrop = drop
    composer.registerForDraggedTypes([type])
  }

  func acceptNotebookAsk(context: Object, instruction: String? = nil) {
    let addition = Self.formatNotebookAskDraft(context: context, instruction: instruction)
    guard !addition.isEmpty else { return }
    if showCode { showCode = false }
    steeringDraftRevision &+= 1
    let existing = input.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
    input.stringValue = existing.isEmpty ? addition : input.stringValue + "\n\n" + addition
    saveDraft()
    notice.stringValue = restingNotice
    updateComposer()
    arrange()
    if window.isVisible && !root.isHiddenOrHasHiddenAncestor {
      window.makeFirstResponder(input)
      input.currentEditor()?.selectedRange = NSRange(location: (input.stringValue as NSString).length, length: 0)
    }
  }

  // MARK: - SUB-651..654: Lite Research Integration
  var onResearchRPC: ((String, Object) async throws -> Object)?
  private(set) var researchState = ResearchSidebarState()
  private var activeResearchSurface: ResearchSurfaceKind?
  private var researchEpoch: UInt64 = 0
  private let researchPanel = ResearchLitePanelView()
  private lazy var closeResearch = Button("Close research panel") { [weak self] in self?.closeResearchPanel() }
  private let experimentsDrawer = ExperimentsDrawerView()
  private(set) lazy var experimentsToggle = Button("Experiments") { [weak self] in self?.toggleDrawer(.experiments) }
  var researchPanelView: ResearchLitePanelView { researchPanel }
  var experimentsDrawerView: ExperimentsDrawerView { experimentsDrawer }

  func openResearchSurface(_ surface: ResearchSurfaceKind) {
    if researchHostMode == .unifiedNotebook, let target = surface.unifiedNotebookTarget {
      activeResearchSurface = nil
      onDelegateResearchSurface?(target)
      buildMenu()
      arrange()
      return
    }
    if let oldSide = sideID, let route = current {
      sideDrafts[route, default: [:]][oldSide] = sideInput.stringValue
    }
    sideInput.abortEditing()
    if playbookPanel.isShown { playbookPanel.close() }
    sideID = nil
    stateExpanded = false
    selectedAutomationID = nil
    automationDrawer.selectedID = nil
    automationDetail.display(nil)
    portalsOpen = false
    activeResearchSurface = surface
    railPreference = true
    makeRailRoom()
    agentTitle.stringValue = surface.headerTitle
    researchPanel.show(surface: surface)
    if surface == .plugins { refreshResearch() }
    buildMenu()
    arrange()
  }

  func closeResearchPanel() {
    activeResearchSurface = nil
    railPreference = false
    agentTitle.stringValue = "Side agents"
    buildMenu()
    arrange()
  }

  func refreshResearch() {
    guard let workspace = current?.workspace, !workspace.isEmpty else { return }
    fetchResearchStatus(workspace: workspace)
  }

  private func syncResearchWorkspace(_ workspace: String?) {
    researchEpoch &+= 1
    activeResearchSurface = nil
    experimentsDrawer.update(trials: [])
    let collapsed = researchState.collapsed
    let baseline = ResearchSidebarState(collapsed: collapsed)
    researchState = baseline
    guard let workspace, !workspace.isEmpty else {
      researchPanel.resetWorkspace("", state: baseline)
      pluginsSheet.controller.applyResearchState(baseline)
      return
    }
    let runner = ResearchLiteRunner()
    researchPanel.resetWorkspace(workspace, state: baseline, runner: runner)
    pluginsSheet.controller.applyResearchState(baseline)
    fetchResearchStatus(workspace: workspace, runner: runner)
  }

  private func fetchResearchStatus(workspace: String, runner: ResearchLiteRunner = ResearchLiteRunner()) {
    guard researchHostMode == .standaloneLite else { return }
    researchEpoch &+= 1
    let epoch = researchEpoch
    Task { @MainActor [weak self] in
      guard let self else { return }
      var fetched: ResearchSidebarState?
      if let rpc = self.onResearchRPC {
        do {
          let dict = try await rpc("research-status", ["workspace": workspace])
          fetched = ResearchSidebarState.fromRPC(dict, collapsed: self.researchState.collapsed)
        } catch let refusal as Refusal where refusal.code == "thread_unavailable" || refusal.code == "detached" {
          fetched = await runner.fetchStatus(workspace: workspace)
        } catch {
          return
        }
      } else {
        fetched = await runner.fetchStatus(workspace: workspace)
      }
      guard self.researchEpoch == epoch, var next = fetched else { return }
      next.collapsed = self.researchState.collapsed
      self.researchState = next
      self.researchPanel.updateSidebarState(next)
      self.pluginsSheet.controller.applyResearchState(next)
      if next.isEnabled(.rhodes) { self.researchPanel.loadRhodesList() }
      self.buildMenu()
      self.arrange()
    }
  }

  private func toggleResearchPlugin(_ kind: ResearchEntryKind, enable: Bool) {
    guard kind.isLite else { return }
    guard let workspace = current?.workspace else {
      return pluginsSheet.controller.show(kind.pickerTitle + " · No project open")
    }
    let runner = ResearchLiteRunner()
    let epoch = researchEpoch
    Task { @MainActor [weak self] in
      guard let self else { return }
      func local() async throws -> ResearchSidebarState {
        try await runner.toggle(workspace: workspace, plugin: kind, enable: enable)
      }
      var next: ResearchSidebarState
      do {
        if let rpc = self.onResearchRPC {
          do {
            let dict = try await rpc("research-toggle", [
              "workspace": workspace,
              "plugin": kind.rawValue,
              "enabled": enable,
            ])
            next = ResearchSidebarState.fromRPC(dict, collapsed: self.researchState.collapsed)
          } catch let refusal as Refusal where refusal.code == "thread_unavailable" || refusal.code == "detached" {
            next = try await local()
          }
        } else {
          next = try await local()
        }
      } catch {
        guard self.researchEpoch == epoch else { return }
        return self.pluginsSheet.controller.show(kind.pickerTitle + " · " + error.localizedDescription)
      }
      guard self.researchEpoch == epoch else { return }
      next.collapsed = self.researchState.collapsed
      self.researchState = next
      self.researchPanel.updateSidebarState(next)
      self.pluginsSheet.controller.applyResearchState(next)
      if kind == .rhodes && !enable && self.openDrawer == .experiments { self.drawer = .closed }
      if next.isEnabled(.rhodes) { self.researchPanel.loadRhodesList() }
      self.buildMenu()
      self.arrange()
    }
  }

  private func wireResearchPanels() {
    closeResearch.symbol("xmark", help: "Close research panel", size: 12)
    researchPanel.hostMode = researchHostMode
    researchPanel.onDelegateToNotebook = { [weak self] target in
      self?.onDelegateResearchSurface?(target)
    }
    researchPanel.onRPC = { [weak self] action, args in
      guard let self, let rpc = self.onResearchRPC else { throw Refusal("thread_unavailable") }
      return try await rpc(action, args)
    }
    researchPanel.onTogglePlugin = { [weak self] kind, enable in self?.toggleResearchPlugin(kind, enable: enable) }
    researchPanel.onOpenAllPlugins = { [weak self] in self?.openPlugins() }
    researchPanel.onTrialsUpdated = { [weak self] trials in
      guard let self else { return }
      self.experimentsDrawer.update(trials: trials)
      self.arrange()
    }
    experimentsDrawer.onSelectTrial = { [weak self] trialID in
      guard let self else { return }
      if self.researchHostMode == .unifiedNotebook {
        self.onDelegateResearchSurface?("experiment")
        return
      }
      self.openResearchSurface(.rhodes)
      self.researchPanel.openRhodesTrial(trialID)
    }
    pluginsSheet.controller.onResearchToggle = { [weak self] kind, enable in
      self?.toggleResearchPlugin(kind, enable: enable)
    }
  }

  // MARK: - Portals Inspector Surface

  var onPortalRPC: ((String, Object) async throws -> Object)?
  private var portalsOpen = false
  private let portalsPanel = PortalsView()
  private lazy var closePortals = Button("Close portals") { [weak self] in self?.closePortalsPanel() }
  var portalsPanelView: PortalsView { portalsPanel }
  var portalsPanelVisible: Bool { !portalsPanel.isHidden }

  func openPortals() {
    if let oldSide = sideID, let route = current {
      sideDrafts[route, default: [:]][oldSide] = sideInput.stringValue
    }
    sideInput.abortEditing()
    if playbookPanel.isShown { playbookPanel.close() }
    sideID = nil
    stateExpanded = false
    selectedAutomationID = nil
    automationDrawer.selectedID = nil
    automationDetail.display(nil)
    activeResearchSurface = nil
    portalsOpen = true
    railPreference = true
    makeRailRoom()
    agentTitle.stringValue = "Portals"
    portalsPanel.refreshList()
    buildMenu()
    arrange()
  }

  func closePortalsPanel() {
    portalsOpen = false
    railPreference = false
    agentTitle.stringValue = "Side agents"
    buildMenu()
    arrange()
  }

  func applyPortalChanged(_ payload: Object) {
    portalsPanel.applyPortalChanged(payload)
  }

  private func wirePortalsPanel() {
    closePortals.symbol("xmark", help: "Close portals", size: 12)
    portalsPanel.onPortalRPC = { [weak self] action, args in
      guard let self, let rpc = self.onPortalRPC else { throw Refusal("thread_unavailable") }
      return try await rpc(action, args)
    }
  }

  // MARK: - SUB-595: Plugins Sheet Integration

  var onPluginsRPC: (String, Object) async throws -> Object = { _, _ in
    throw Refusal("thread_unavailable")
  }
  private(set) lazy var pluginsSheet = PluginsSheet()
  private var pluginsWired = false

  func wirePluginsSheetIfNeeded() {
    guard !pluginsWired else { return }
    pluginsWired = true
    pluginsSheet.controller.onFilterChanged = { [weak self] source, query in
      self?.loadPluginsSnapshot(source: source, query: query)
    }
    pluginsSheet.controller.onInspect = { [weak self] pluginID in
      self?.inspectPlugin(pluginID)
    }
    pluginsSheet.controller.onRequestAccess = { [weak self] pluginID in
      guard let self else { throw Refusal("app_unavailable") }
      return try await self.onPluginsRPC("plugins-request-access", ["plugin_id": pluginID])
    }
    pluginsSheet.controller.onPreviewMutation = { [weak self] action, pluginID, params in
      self?.previewPluginMutation(action: action, pluginID: pluginID, params: params)
    }
    pluginsSheet.controller.onCommitMutation = { [weak self] preview in
      self?.commitPluginMutation(preview)
    }
    pluginsSheet.controller.onDeclineMutation = { [weak self] preview in
      self?.declinePluginMutation(preview)
    }
  }

  func openPlugins() {
    wirePluginsSheetIfNeeded()
    pluginsSheet.controller.loadViewIfNeeded()
    pluginsSheet.present(from: window.isVisible ? window : nil)
    loadPluginsSnapshot(
      source: pluginsSheet.controller.activeSource,
      query: pluginsSheet.controller.searchQuery)
  }

  func applyPluginsChanged(_ event: Object) {
    wirePluginsSheetIfNeeded()
    pluginsSheet.applyPluginsChanged(event)
  }

  private func loadPluginsSnapshot(source: PluginSourceTab, query: String) {
    Task { [weak self] in
      guard let self else { return }
      do {
        let snap = try await self.onPluginsRPC("plugins-list", [
          "source": source.rawValue,
          "query": query,
          "access": true,
        ])
        self.pluginsSheet.applySnapshot(snap)
      } catch {
        self.notice.stringValue = error.localizedDescription
      }
    }
  }

  private func inspectPlugin(_ pluginID: String) {
    Task { [weak self] in
      guard let self else { return }
      if let detail = try? await self.onPluginsRPC("plugins-inspect", ["plugin_id": pluginID]) {
        self.pluginsSheet.applyDetail(detail)
      }
    }
  }

  private func previewPluginMutation(action: String, pluginID: String, params: Object) {
    Task { [weak self] in
      guard let self else { return }
      do {
        let preview = try await self.onPluginsRPC("plugins-preview", [
          "action": action,
          "plugin_id": pluginID,
          "params": params,
        ])
        self.pluginsSheet.presentBlastRadiusPreview(preview)
      } catch {
        self.notice.stringValue = error.localizedDescription
      }
    }
  }

  private func commitPluginMutation(_ preview: BlastRadiusPreviewModel) {
    Task { [weak self] in
      guard let self else { return }
      do {
        let result = try await self.onPluginsRPC("plugins-commit", [
          "preview_id": preview.previewID,
          "confirmation_digest": preview.confirmationDigest,
          "confirm": true,
          "source_client": "desktop",
        ])
        self.pluginsSheet.controller.applyCommitResult(result)
        if let snap = result["snapshot"] as? Object {
          self.pluginsSheet.applySnapshot(snap)
        } else {
          self.loadPluginsSnapshot(
            source: self.pluginsSheet.controller.activeSource,
            query: self.pluginsSheet.controller.searchQuery)
        }
      } catch {
        self.notice.stringValue = error.localizedDescription
      }
    }
  }

  private func declinePluginMutation(_ preview: BlastRadiusPreviewModel) {
    Task { [weak self] in
      guard let self else { return }
      _ = try? await self.onPluginsRPC("plugins-commit", [
        "preview_id": preview.previewID,
        "confirm": false,
        "decline": true,
        "source_client": "desktop",
      ])
    }
  }
  @objc private func reopenDeviceChallenge() {
    if let challenge = authCoordinator.activeChallenge {
      deviceChallengeSheet.present(challenge, from: window.isVisible ? window : nil)
    }
  }

  @objc private func cancelLogin() {
    cancelAccountAction()
  }

  @objc private func signInSynth() {
    beginAuth(.synth)
  }

  @objc private func signInChatGPT() {
    beginAuth(.chatgpt)
  }

  @objc private func signOutSynth() {
    guard confirmSynthSignOutAlert().runModal() == .alertSecondButtonReturn else { return }
    Task { @MainActor [weak self] in
      await self?.authCoordinator.signOut(provider: .synth)
      self?.syncAuthIndicators()
    }
  }

  @objc private func signOutChatGPT() {
    guard confirmChatGPTSignOutAlert().runModal() == .alertSecondButtonReturn else { return }
    Task { @MainActor [weak self] in
      await self?.authCoordinator.signOut(provider: .chatgpt)
      self?.syncAuthIndicators()
    }
  }

  @objc private func recoverAccount(_ sender: NSMenuItem) {
    let meta = sender.representedObject as? [String: String]
    let provider = AuthProviderKind.parse(meta?["provider"]) ?? .synth
    let reason = meta?["reason_category"]
    recoverProvider(provider, reasonCategory: reason?.isEmpty == true ? nil : reason)
  }

  func confirmSynthSignOutAlert() -> NSAlert {
    let alert = Dialog()
    alert.messageText = "Sign out of Synth?"
    alert.informativeText = "Shared Synth SDK logout · Local threads and ChatGPT stay intact."
    alert.addButton(withTitle: "Cancel")
    alert.addButton(withTitle: "Sign out")
    return alert
  }

  func confirmChatGPTSignOutAlert() -> NSAlert {
    let alert = Dialog()
    alert.messageText = "Sign out of ChatGPT?"
    alert.informativeText = "Local threads, Synth, and Codex app stay intact."
    alert.addButton(withTitle: "Cancel")
    alert.addButton(withTitle: "Sign out")
    return alert
  }

  /// The models of the new account are the reason for the sign-in, so they are shown when it succeeds.
  func signInForModels(_ provider: AuthProviderKind) {
    let thread = current
    beginAuth(provider) { [weak self] in
      guard let self, self.current == thread, !self.toManager, self.coreProvider != provider.wire else { return }
      self.openSettings("model")
    }
  }

  /// Core's last message ended without a sign-in. With no account at all, either one will do.
  private func signInForCore() {
    if authCoordinator.isSigningIn { return cancelAccountAction() }
    let route = authCoordinator.activeCoreProvider
    let none = AuthProviderKind.allCases.allSatisfy { !authCoordinator.snapshot(for: $0).authenticated }
    guard none, route == .synth else { return signInForModels(route) }
    let menu = NSMenu()
    for provider in AuthProviderKind.allCases {
      let item = menu.addItem(withTitle: provider.displayName, action: #selector(chooseAccount(_:)), keyEquivalent: "")
      item.target = self
      item.representedObject = provider.rawValue
    }
    onAccountChoice(menu, signIn)
  }
  var onAccountChoice: (NSMenu, NSView) -> Void = { $0.popUp(positioning: nil, at: .zero, in: $1) }

  @objc private func chooseAccount(_ item: NSMenuItem) {
    if let provider = AuthProviderKind.parse(item.representedObject as? String) { signInForModels(provider) }
  }

  func beginAuth(_ provider: AuthProviderKind, mode: AuthInteractionMode = .auto, reasonCategory: String? = nil,
                 then connected: @escaping () -> Void = {}) {
    syncAuthIndicators()
    Task { @MainActor [weak self] in
      guard let self else { return }
      async let end: Void = self.authCoordinator.begin(provider: provider, mode: mode, reasonCategory: reasonCategory)
      await Task.yield()
      self.syncAuthIndicators()
      await end
      if self.authCoordinator.snapshot(for: provider).authenticated { connected() }
      self.usageReader.forget(provider)
      self.syncAuthIndicators()
      self.refreshUsage(force: true)
    }
  }

  func recoverProvider(_ provider: AuthProviderKind, reasonCategory: String?) {
    if reasonCategory == AuthReasonCategory.unavailableModel.rawValue {
      openSettings("model")
      return
    }
    if reasonCategory == AuthReasonCategory.waitForReset.rawValue {
      refreshUsage(force: true)
      showUsage()
      return
    }
    beginAuth(provider, mode: .auto, reasonCategory: reasonCategory)
  }

  func performAuthAction(_ action: Settings.AccountAction) {
    switch action {
    case .signIn(let provider):
      beginAuth(provider)
    case .signOut(let provider):
      if provider == .synth { signOutSynth() } else { signOutChatGPT() }
    case .recover(let provider, let reason):
      recoverProvider(provider, reasonCategory: reason)
    }
  }

  func applyAuthEvent(_ payload: Object) {
    authCoordinator.handlePipeEvent(payload)
  }

  func switchCoreProvider(_ provider: AuthProviderKind) {
    let wireProvider = provider.wire
    let changed = coreProvider != wireProvider
    coreProvider = wireProvider
    if changed {
      advanceUsageAccountEpoch(clearingStaleData: false)
    }
    if let current { knownProviders[current] = wireProvider }
    authCoordinator.setActiveCoreProvider(provider)
    syncAuthIndicators()
    renderUsage()
  }

  private var searching = false
  private lazy var findButton = Button("Search threads") { [weak self] in
    guard let self else { return }
    if !self.searching { self.findThread(); return }
    self.search.stringValue = ""
    self.searching = false
    self.refresh()
    self.window.makeFirstResponder(self.input)
  }
  private lazy var managerShortcut = Button("Manager") { [weak self] in
    guard let self, !self.sending, !self.recording else { return }
    if self.coreThread && !self.toManager && self.root.bounds.width >= 704 {
      self.railPreference = true
      self.openSide("manager")
    } else { self.showChat(manager: true) }
  }
  private var creationTimes = [Destination: Date]()
  private var firstMatch: Destination?

  func findThread() {
    if !hasSidebar { toggleSidebar() }
    searching = true
    arrange()
    window.makeFirstResponder(search)
    search.selectText(nil)
  }

  @objc private func openMatch() {
    guard !search.stringValue.isEmpty, let match = firstMatch else { return }
    search.stringValue = ""
    searching = false
    arrange()
    buildMenu()
    onChoose(match)
  }

  private let sidebarBack = WorkspaceCanvas()
  private let search = NSSearchField()
  private let sidebar = NSScrollView()
  private let menu = WorkspaceCanvas()
  private let divider = Divider()
  private let bay = WorkspaceCanvas()
  private let stage = WorkspaceCanvas()
  struct Message: Equatable {
    /// `notice` is an agent's own alert to the owner; the bridge labels it with the agent's name.
    enum Role: String { case user, agent, activity, handoff, notice }
    let role: Role
    let text: String
    let detail: String?
    /// The reply's model, sent only when it differs from the thread's current model.
    let model: String?
    /// The label that is the first line of `text`.
    let heading: String?
    /// The message to a subagent that `text` is, with how far it got.
    var sent: AgentMessage?
    /// The text for a place with one line: the bridge reads its formulas as the terminal does.
    let brief: String?
    /// A newer turn started since the one this note is about.
    var stale = false
    /// The mark beside a notice.
    var symbol = "bell"
    init(_ role: Role, _ text: String, detail: String? = nil, model: String? = nil, heading: String? = nil, brief: String? = nil) {
      self.heading = heading
      self.brief = brief
      self.role = role
      self.text = text
      self.detail = detail
      self.model = model
    }

    /// How a turn ended without an answer. The bridge puts the state word first and the cause after it.
    enum End: Equatable {
      /// `notSent`: nothing ran, so it is a warning and not a failure.
      case failed(cause: String), notSent, other

      init?(_ text: String) {
        let parts = text.components(separatedBy: " · ")
        switch parts[0] {
        case "Failed":
          let cause = parts.dropFirst().joined(separator: " · ").trimmingCharacters(in: .whitespacesAndNewlines)
          self = .failed(cause: cause.isEmpty ? "Cause not reported" : cause)
        case "Cancelled", "Canceled", "Usage limit reached", Message.signInRequired: self = .other
        case "Message not delivered": self = .notSent
        // A refusal by the workspace's own policy: the terminal's sentence, and not "Failed".
        case let word where word.hasPrefix("Policy configuration error: "): self = .notSent
        default: return nil
        }
      }
    }
    static let signInRequired = "Sign in required"
    var end: End? { role == .activity ? End(text) : nil }

    /// One row of the bridge's thread. A labelled row opens with its label: a side agent's request
    /// to Core ("Manager → Core") or its alert ("Manager · Warning").
    init?(_ row: Object) {
      guard let text = row["text"] as? String else { return nil }
      if let heading = row["label"] as? String {
        self.init(row["role"] as? String == Role.notice.rawValue ? .notice : .handoff, heading + "\n" + text,
                  heading: heading)
        return
      }
      guard let role = Role(rawValue: row["role"] as? String ?? "") else { return nil }
      self.init(role, text, detail: row["detail"] as? String, model: row["model"] as? String, brief: row["brief"] as? String)
    }
  }

  struct Agent: Equatable {
    struct Change: Equatable {
      let title: String
      let time: Date?
      let edges: [String]

      init?(_ row: Object) {
        guard let title = row["label"] as? String else { return nil }
        self.title = title
        time = Agent.date(row["at"])
        edges = row["edges"] as? [String] ?? []
      }
    }

    static func date(_ value: Any?) -> Date? {
      (value as? String).flatMap(Moment.recorded)
    }

    let changes: [Change]
    let machines: [Change]
    let wakes: [String]
    let policy: [String]
    let deadline: Date?
    let partial: Bool
    let lastInference: Date?
    let activeTurn: String?
    let wakeReason: String
    let monitorScope: String
    let nextScheduled: String
    let delegationOpen: Int?
    let delegationLimit: Int?
    let delegationWarning: Bool
    var latest: String {
      if running || needsApproval, !activity.isEmpty { return activity }
      let recent = changes.prefix(2)
      return recent.first(where: { $0.title != "Completed" && $0.title != "Started" })?.title
        ?? recent.first?.title ?? ""
    }

    let id: String
    let parent: String
    let name: String
    let side: Bool
    let swarm: Bool
    let status: String
    let goal: String
    let result: String
    /// RESULT for a place with one line, when it has formulas.
    let brief: String?
    let activity: String
    let started: Date?
    let elapsed: Int?
    let settings: [String: String]
    /// Labels of the latest step and turn, worded by the bridge as in F2 and F3.
    let progress: [String: String]
    let output: [String]
    /// Where the words in the agent's panel go. A swarm has none.
    let route: AgentRoute?
    /// What the person sent to this subagent, in the order the runtime took it.
    let messages: [AgentMessage]
    var running: Bool { ["running", "dispatching", "stopping"].contains(status.lowercased()) }
    var finished: Bool { ["completed", "succeeded", "closed", "done"].contains(status.lowercased()) }
    var refused: Bool { status == "Refused" }
    private var failedWord: Bool {
      refused || ["blocked", "failed", "timed out", "budget exceeded", "errored", "status unavailable"].contains(status.lowercased())
    }
    var failed: Bool { failedWord || shownIncident?.kind.needsOwner == true }
    /// The work ended with this word, so no later report changes it. A blocked or unknown one can still go on.
    var settled: Bool {
      finished || failedWord && !["blocked", "status unavailable"].contains(status.lowercased())
        || ["stopped", "denied", "superseded", "restarted", "run closed"].contains(status.lowercased())
    }
    /// Who or what stopped it, in the terminal's words.
    var stoppedBy: String? { status == "Stopped" ? progress["stopped_by"] : nil }
    /// The bridge's word for a member that stopped on a request only the owner can answer.
    static let approvalNeeded = "Approval needed"
    var needsApproval: Bool { status == Self.approvalNeeded }
    let incident: AgentIncident?
    /// A turn that runs now is newer than what stopped the last one.
    var shownIncident: AgentIncident? { running ? nil : incident }
    var state: AgentState {
      if needsApproval { return .needsYou }
      if running { return .working(status) }
      if let shownIncident { return .stopped(shownIncident.kind) }
      if failed { return .failed(status) }
      return finished ? .done(status) : AgentState(resting: status)
    }
    var stateLabel: String { state.word }

    func activityDetail(now: Date) -> String {
      if let shownIncident { return shownIncident.cause }
      if let stoppedBy { return stoppedBy }
      guard !failed, !running, activeTurn == nil else { return latest }
      if let machine = machines.first { return machine.title }
      guard let due = deadline, due > now else { return latest }
      switch latest {
      case "No changes", "Completed", "No chat reply", "Stayed quiet", "Scheduled check", "":
        return "Next check " + due.formatted(date: .omitted, time: .shortened)
      default:
        return latest
      }
    }
    var summary: String {
      if let shownIncident { return shownIncident.cause }
      // While it waits for the person, its activity is the call to answer.
      if running || needsApproval { return activity.isEmpty ? goal : activity }
      return [stoppedBy ?? "", result.isEmpty ? goal : brief ?? result].filter { !$0.isEmpty }.joined(separator: " · ")
    }

    init?(_ row: Object) {
      guard let id = row["id"] as? String, let name = row["name"] as? String,
        let group = row["group"] as? String, ["side", "subagents", "swarm"].contains(group),
        let status = row["status"] as? String else { return nil }
      self.id = id
      self.name = name
      self.status = status
      parent = row["parent"] as? String ?? "core"
      side = group == "side"
      swarm = group == "swarm"
      goal = row["goal"] as? String ?? ""
      result = row["result"] as? String ?? ""
      brief = row["brief"] as? String
      activity = row["activity"] as? String ?? ""
      settings = stringFields(row["settings"])
      let shown = row["progress"] as? Object ?? [:]
      progress = shown.compactMapValues { $0 as? String }
      output = shown["output"] as? [String] ?? []
      route = AgentRoute(side: side, row: row)
      messages = (row["messages"] as? [Object] ?? []).compactMap { AgentMessage($0) }
      incident = AgentIncident(progress: progress)
      elapsed = row["elapsed_ms"] as? Int
      started = Agent.date(row["started"])
      let facts = row["lifecycle"] as? Object ?? [:]
      lastInference = Agent.date(facts["inference_at"])
      activeTurn = facts["turn"] as? String
      changes = (facts["history"] as? [Object] ?? []).compactMap(Change.init)
      machines = (facts["machines"] as? [Object] ?? []).compactMap(Change.init)
      wakes = facts["signals"] as? [String] ?? []
      policy = facts["policy"] as? [String] ?? []
      deadline = (facts["due_ms"] as? NSNumber).map { Date(timeIntervalSince1970: $0.doubleValue / 1000) }
      partial = facts["partial"] as? Bool ?? false
      let rawWake =
        (row["wake_reason"] as? String)
        ?? (facts["wake_reason"] as? String)
        ?? ((facts["wake_reason"] as? Object)?["reason"] as? String)
        ?? ""
      wakeReason = rawWake.trimmingCharacters(in: .whitespacesAndNewlines)
      let explicitScope = Agent.normalizeScope(
        (row["monitor_scope"] as? String) ?? (facts["monitor_scope"] as? String))
      monitorScope = explicitScope.isEmpty ? Agent.scopeFromPolicy(policy) : explicitScope
      let rawNext = (row["next_scheduled"] as? String) ?? (facts["next_scheduled"] as? String) ?? ""
      nextScheduled = rawNext.trimmingCharacters(in: .whitespacesAndNewlines)
      let cap = (row["delegation_capacity"] as? Object) ?? (facts["delegation_capacity"] as? Object) ?? [:]
      delegationOpen = (
        (row["delegation_open"] as? NSNumber)
        ?? (facts["delegation_open"] as? NSNumber)
        ?? (cap["delegation_open"] as? NSNumber)
        ?? (cap["open"] as? NSNumber)
      )?.intValue
      delegationLimit = (
        (row["delegation_limit"] as? NSNumber)
        ?? (facts["delegation_limit"] as? NSNumber)
        ?? (row["agent_assignment_limit"] as? NSNumber)
        ?? (facts["agent_assignment_limit"] as? NSNumber)
        ?? (cap["delegation_limit"] as? NSNumber)
        ?? (cap["agent_assignment_limit"] as? NSNumber)
        ?? (cap["limit"] as? NSNumber)
      )?.intValue
      delegationWarning =
        (row["delegation_warning"] as? Bool)
        ?? (facts["delegation_warning"] as? Bool)
        ?? (cap["warning"] as? Bool)
        ?? false
    }
  }

  /// Active owned local background job surfaced in the workspace with a direct Stop control (06A).
  private var localJobs = [LocalJob]()
  private let localJobsBar = WorkspaceCanvas()
  private var localJobStopButtons = [String: Button]()
  private var localJobsWidth: CGFloat = 0
  private var activeLocalJobs: [LocalJob] { localJobs.filter(\.running) }
  var visibleLocalJobIDs: [String] { localJobsBar.isHidden ? [] : activeLocalJobs.prefix(3).map(\.id) }
  var localJobsFrame: NSRect? { localJobsBar.isHidden ? nil : localJobsBar.frame }

  func setLocalJobs(_ jobs: [LocalJob]) {
    guard jobs != localJobs else { return }
    localJobs = jobs
    localJobsWidth = 0
    arrange()
  }

  private var nodes = [Agent]()
  private let tray = NSScrollView()
  private let tasks = AgentList()
  private enum Drawer { case tasks, sides, automations, experiments, closed }
  private var drawer: Drawer?
  private var delegationStatus: (label: String, recovery: String)?
  private let delegationNotice = label("", secondary: true)
  private var automationProjection: AutomationDrawerProjection?
  private let automationDrawer = AutomationDrawerView()
  private let automationDetail = AutomationDetailView()
  private(set) var selectedAutomationID: String?
  private var selectedPath = [String]()
  private var rowBounds = [NSRect]()
  private var highlighted: String?
  private var rowOrder = [String]()
  private var clockLabels = [(NSTextField, Date)]()
  /// What one tray row shows, apart from selection. An equal spec keeps the row's views as they are.
  private struct TrayRowSpec: Equatable {
    var name: String, state: AgentState, detail: String, caption: String
    var x: CGFloat, span: CGFloat, elapsed: Int?, started: Date?, showsClock: Bool
  }
  /// Tray rows keyed by agent id. A roster update restyles, moves, inserts or removes only rows that changed.
  private var trayRows = [String: (spec: TrayRowSpec, view: WorkspaceRow, clock: NSTextField?)]()
  private static let trayExtra = NSUserInterfaceItemIdentifier("tray.row.extra")
  /// The expanded row's settings line and session readout, kept while what they show is unchanged.
  private var trayExtras = [String: (spec: [String], views: [NSView], y: CGFloat, height: CGFloat)]()
  private var placedExtras = Set<String>()
  private var taskWidth: CGFloat = 0
  private(set) lazy var trayToggle = Button("Subagents") { [weak self] in self?.toggleDrawer(.tasks) }
  private(set) lazy var sideToggle = Button("Side agents") { [weak self] in self?.toggleDrawer(.sides) }
  private(set) lazy var automationToggle = Button("Automations") { [weak self] in self?.toggleDrawer(.automations) }
  private lazy var closeAutomation = Button("Close automation detail") { [weak self] in self?.closeAutomationDetail() }
  var onAutomationControl: (String, AutomationControlAction) -> Void = { _, _ in }
  var visibleAgentIDs: [String] { tray.isHidden ? [] : rowOrder }
  func shownAgentState(_ id: String) -> AgentState? { trayRows[id]?.spec.state }
  var visibleAutomationIDs: [String] { automationDrawer.isHidden ? [] : automationDrawer.rowOrder }
  var automationDrawerFrame: NSRect? { automationDrawer.isHidden ? nil : automationDrawer.frame }
  var automationDetailVisible: Bool { !automationDetail.isHidden }
  var automationDetailView: AutomationDetailView { automationDetail }
  var activeDrawerGroup: String {
    switch openDrawer {
    case .tasks: return "subagents"
    case .sides: return "side_agents"
    case .automations: return "automations"
    case .experiments: return "experiments"
    case .closed: return "closed"
    }
  }
  /// What the open thread's runtime has said about its Manager. Until it says anything the view
  /// is loading; only a Manager reported off is unavailable (qzf3 01B: a healthy one read so).
  enum ManagerAccess: Equatable {
    case unreported, enabled, disabled

    init(reported: Bool?) {
      switch reported {
      case nil: self = .unreported
      case true?: self = .enabled
      case false?: self = .disabled
      }
    }
  }
  private var managerAccess = ManagerAccess.unreported
  var taskFrame: NSRect? { tray.isHidden ? nil : tray.frame }
  var composerFrame: NSRect { composer.frame }
  private var modelSettings = [String: [String: String]]()
  private(set) lazy var modelLabel = Button("Model settings") { [weak self] in self?.openSettings("model") }
  private lazy var permissionButton = Button("Permissions") { [weak self] in self?.openSettings("permissions") }
  private let shield = NSImageView()
  private let access = label("", secondary: true)
  private lazy var jump = Button("Jump to latest") { [weak self] in self?.scrollToLatest() }

  private var atLatest: Bool {
    transcript.frame.height - scroll.contentView.bounds.maxY <= 12
  }

  private func scrollToLatest() {
    let bottom = max(0, transcript.frame.height - scroll.contentSize.height)
    scroll.contentView.scroll(to: NSPoint(x: 0, y: bottom))
    scroll.reflectScrolledClipView(scroll.contentView)
    updateJump()
  }

  @objc private func updateJump() {
    jump.isHidden = scroll.isHidden || !notice.stringValue.isEmpty || atLatest
    conversationHead.isHidden = scroll.isHidden || scroll.contentView.bounds.minY <= 0
    conversationFoot.isHidden = scroll.isHidden || atLatest
  }

  private let scroll = NSScrollView()
  private let conversationHead = ConversationEdge(.head)
  private let conversationFoot = ConversationEdge(.foot)
  private let transcript = WorkspaceCanvas()
  private let notice = label("", secondary: true)
  private(set) var link = SessionLink.live
  private var offline: Bool { link == .offline }
  private var resuming = false
  var onResume: (Destination) async throws -> Void = { _ in throw Refusal("local_unavailable") }
  private lazy var resumeSession: Button = Button("Resume session") { [weak self] in
    guard let self, let route = self.current, self.offline, !self.resuming else { return }
    self.resuming = true
    self.resumeSession.isEnabled = false
    self.notice.stringValue = "Reconnecting…"
    Task {
      defer {
        if self.current == route {
          self.resuming = false
          self.resumeSession.isEnabled = true
        }
      }
      do {
        try await self.onResume(route)
      } catch {
        guard self.current == route, self.offline else { return }
        switch (error as? Refusal)?.code {
        case "invalid_saved_thread": self.notice.stringValue = "Session unavailable for this project"
        case "saved_thread_unavailable": self.notice.stringValue = "Session busy or unavailable"
        default: self.notice.stringValue = "Couldn’t resume session"
        }
      }
    }
  }

  func setLink(_ value: SessionLink) {
    guard value != link else { return }
    link = value
    (taskWidth, localJobsWidth) = (0, 0)
    notice.stringValue = value == .offline ? "Session offline" : value == .live ? restingNotice : value.word
    notice.toolTip = nil
    drawAutomations()
    buildMenu()
    updateComposer()
    arrange()
  }
  private let brand = label("Synth Code")
  private var entries = [Message]()
  private var managerEntries = [Message]()
  private var coreEntries = [Message]()
  private var codexTurns: CodexTurns?
  private var expandedGroups = Set<Int>()
  private var displayedWidth: CGFloat = 0
  private var displayedWorker: Int?
  private var model = ""
  private var permission = ""
  private var recording = false
  private(set) var toManager = false {
    didSet { if oldValue != toManager { onManagerChanged?(toManager) } }
  }
  /// The chat went to Manager or back to a thread.
  var onManagerChanged: ((Bool) -> Void)?
  private var sending = false
  /// No client can start a thread for this chat.
  var isUnconnected = false {
    didSet {
      guard oldValue != isUnconnected else { return }
      notice.stringValue = restingNotice
      updateComposer()
      root.needsLayout = true
    }
  }
  var onReconnect: () -> Void = {}
  private lazy var reconnect: Button = Button("Reconnect") { [weak self] in self?.onReconnect() }
  /// What the line above the field says when nothing happens.
  private var restingNotice: String { isUnconnected && !offline ? "Not connected" : "" }
  private var managerDraft = ""
  private var sharedManagerDrafts = PerSession<(revision: String, text: String)>()
  var onDraftsChange: () -> Void = {}
  var onIdentity: (_ id: String, _ name: String?) -> Void = { _, _ in }
  private var codingDraft = ""
  private var coreThread: Bool { current?.run.hasPrefix("code-") == true }
  private lazy var plus = Button("Add and select role") { [weak self] in self?.openAddMenu() }
  private lazy var terminal = Button("Terminal") { [weak self] in
    guard let self else { return }
    if self.showCode || self.embedded != nil { self.showChat(manager: self.toManager) }
    else { self.openCodingView() }
  }
  private let agents = NSScrollView()
  private let roster = WorkspaceCanvas()
  private let railLine = WorkspaceCanvas()
  private let composer = WorkspaceCanvas()
  private let pendingHint = label("", secondary: true)
  let input = ComposerField()
  private let agentTitle = label("Side agents")
  func addMenu() -> NSMenu {
    let menu = NSMenu()
    menu.autoenablesItems = false
    menu.addItem(.sectionHeader(title: "Role"))
    func add(_ title: String, _ icon: String, _ action: Selector) -> NSMenuItem {
      let item = menu.addItem(withTitle: title, action: action, keyEquivalent: "")
      item.target = self
      item.image = NSImage(systemSymbolName: icon, accessibilityDescription: nil)
      item.isEnabled = !sending && !recording
      return item
    }
    if current == nil || coreThread {
      add("Core", "terminal", #selector(selectCore)).state = toManager ? .off : .on
    }
    add("Manager", "waveform", #selector(selectManager)).state = toManager ? .on : .off
    for node in nodes where node.side && ["side", "visualizer"].contains(node.id) {
      let item = add(node.name, node.id == "side" ? "lightbulb" : "chart.bar", #selector(selectSide(_:)))
      item.representedObject = node.id
    }
    menu.addItem(.separator())
    let rerun = add("Rerun", "arrow.clockwise", #selector(fillLastRequest))
    rerun.isEnabled = rerun.isEnabled && lastRequest != nil
    rerun.toolTip = lastRequest
    _ = add("Open project…", "folder", #selector(addProject))
    return menu
  }

  private func openAddMenu() {
    addMenu().popUp(positioning: nil, at: NSPoint(x: 0, y: plus.bounds.maxY), in: plus)
  }

  @objc private func selectCore() { showChat(manager: false) }
  @objc private func selectManager() { showChat(manager: true) }
  @objc private func addProject() { onProject() }
  @objc private func selectSide(_ sender: NSMenuItem) {
    if let id = sender.representedObject as? String { followAssignment(id) }
  }

  var onOptions: (String) async throws -> Object = { _ in throw Refusal("thread_unavailable") }
  /// A new thread has no runtime yet, and only a runtime knows its models: it starts, then opens the setting.
  var onStartThread: (String) -> Void = { _ in }
  private var settingsGeneration = 0
  private var loadingOptions: Int?

  private func invalidateSettings() {
    settingsGeneration &+= 1
    loadingOptions = nil
    if notice.stringValue == "Loading options…" { notice.stringValue = restingNotice }
    modelPickerSnapshot = nil
    modelPickerWired = false
    dismissModelPicker()
  }

  // MARK: - SUB-615: Unified Model Picker Popover Integration

  let modelPickerController = ModelPickerPopoverViewController()
  private let modelPickerPopover = NSPopover()
  private(set) var modelPickerSnapshot: UnifiedModelPickerSnapshot?
  private var modelPickerWired = false

  private func wireModelPickerIfNeeded() {
    guard !modelPickerWired else { return }
    modelPickerWired = true
    let generation = settingsGeneration
    modelPickerController.onSelectModel = { [weak self] providerID, modelID, effort, persistent, serviceTier in
      guard let self, self.settingsGeneration == generation, let snapshot = self.modelPickerSnapshot,
            let revision = snapshot.catalogRevision, !revision.isEmpty else { return }
      let switchingModel = (
        providerID != snapshot.currentProviderID
        || modelID != snapshot.currentModelID
      )
      var args: Object = [
        "field": "model",
        "provider_id": providerID,
        "model_id": modelID,
        "value": modelID,
        "persistent_mode": persistent,
        "role": snapshot.role,
        "revision": revision,
      ]
      if let effort { args["effort"] = effort }
      if let serviceTier { args["service_tier"] = serviceTier }
      self.onControl("desktop-setting", args)
      if switchingModel {
        self.dismissModelPicker()
      }
    }
    modelPickerController.onCancelPendingEffort = { [weak self] in
      guard let self, self.settingsGeneration == generation, let snapshot = self.modelPickerSnapshot,
            let revision = snapshot.catalogRevision, !revision.isEmpty else { return }
      self.onControl("desktop-setting", [
        "field": "effort",
        "action": "cancel_pending",
        "role": snapshot.role,
        "revision": revision,
      ])
    }
    modelPickerController.onRevisePendingEffort = { [weak self] effort in
      guard let self, self.settingsGeneration == generation, let snapshot = self.modelPickerSnapshot,
            let revision = snapshot.catalogRevision, !revision.isEmpty else { return }
      self.onControl("desktop-setting", [
        "field": "effort",
        "action": "revise_pending",
        "value": effort,
        "role": snapshot.role,
        "revision": revision,
      ])
    }
    modelPickerController.onSignIn = { [weak self] provider in
      self?.dismissModelPicker()
      self?.signInForModels(provider)
    }
    modelPickerController.onDismiss = { [weak self] in
      self?.dismissModelPicker()
    }
  }

  func applyModelPickerSnapshot(_ payload: Object) {
    guard let snapshot = UnifiedModelPickerSnapshot(payload: payload) else { return }
    wireModelPickerIfNeeded()
    modelPickerSnapshot = snapshot
    modelPickerController.loadViewIfNeeded()
    modelPickerController.update(snapshot: snapshot)
  }

  func presentModelPicker(relativeTo anchor: NSView? = nil) {
    wireModelPickerIfNeeded()
    modelPickerController.loadViewIfNeeded()
    if let snapshot = modelPickerSnapshot {
      modelPickerController.update(snapshot: snapshot)
    }
    modelPickerPopover.delegate = self
    modelPickerPopover.behavior = .transient
    modelPickerPopover.animates = false
    modelPickerPopover.contentViewController = modelPickerController
    let target = anchor ?? modelLabel
    if target.window != nil {
      modelPickerPopover.show(relativeTo: target.bounds, of: target, preferredEdge: .maxY)
    }
  }

  func dismissModelPicker() {
    modelPickerPopover.close()
  }

  @objc private func selectAgents() { openSettings("agents") }

  func openSettings(_ requested: String, forAgent agent: String? = nil) {
    let field = toManager && requested != "permissions" ? "agents" : requested
    guard !offline, loadingOptions == nil, !sending, !recording else { return }
    if current == nil, !toManager, agent == nil { onStartThread(field); return }
    let anchor = agent != nil ? agentSettings : (field == "permissions" ? permissionButton : modelLabel)
    if !coreThread || (toManager && field != "agents") || model.isEmpty {
      let menu = NSMenu()
      let reason = toManager ? "Manager · No tools" : coreThread ? "Loading" : "Available in a connected Core thread"
      menu.addItem(withTitle: reason, action: nil, keyEquivalent: "")
      menu.popUp(positioning: nil, at: .zero, in: anchor)
      return
    }
    let session = current
    let generation = settingsGeneration
    let recipient = toManager
    let selectedModel = model
    let startedKey = window.isKeyWindow
    loadingOptions = generation
    notice.stringValue = "Loading options…"
    Task {
      defer {
        if loadingOptions == generation {
          loadingOptions = nil
          if notice.stringValue == "Loading options…" { notice.stringValue = restingNotice }
        }
      }
      do {
        let options = try await onOptions(field)
        guard generation == settingsGeneration, current == session, recipient == toManager,
          selectedModel == model, !offline, !sending, !recording, window.isVisible,
          !startedKey || window.isKeyWindow else { return }
        guard agent == nil || sideID == agent && hasRail else { return }
        if field == "model", agent == nil, options["options"] is [Object],
           UnifiedModelPickerSnapshot(payload: options) != nil {
          applyModelPickerSnapshot(options)
          presentModelPicker(relativeTo: anchor)
          return
        }
        let menu = settingsMenu(field, options)
        if let agent {
          let title = agent == "side" ? "Advisor" : agent.capitalized
          if let submenu = menu.item(withTitle: title)?.submenu {
            submenu.popUp(positioning: nil, at: NSPoint(x: 0, y: anchor.bounds.maxY), in: anchor)
            return
          }
        }
        menu.popUp(positioning: nil, at: NSPoint(x: 0, y: anchor.bounds.maxY), in: anchor)
      } catch {
        if generation == settingsGeneration, current == session, recipient == toManager,
           selectedModel == model, !sending {
          notice.stringValue = error.localizedDescription
        }
      }
    }
  }

  func settingsMenu(_ field: String, _ options: Object) -> NSMenu {
    let menu = NSMenu()
    menu.autoenablesItems = false
    let selected = options["current"] as? String
    func choice(_ key: String, _ value: String, _ title: String, _ current: String?) {
      let item = menu.addItem(withTitle: title, action: #selector(changeSetting(_:)), keyEquivalent: "")
      item.target = self
      item.state = value == current ? .on : .off
      item.tag = settingsGeneration
      item.representedObject = ["field": key, "value": value, "revision": options["revision"] as? String ?? ""]
    }
    if field == "permissions" {
      menu.addItem(.sectionHeader(title: "Permissions"))
      let modes = options["permissions"] as? [String: String] ?? [:]
      for mode in modes.keys.sorted() { choice(field, mode, modes[mode] ?? mode, selected) }
      return menu
    }
    if field == "agents" {
      let rows = options["agents"] as? [Object] ?? []
      let grouped = Dictionary(grouping: rows) { $0["role"] as? String ?? "" }
      let labels = ["@children": "Subagent default", "side": "Side agent default"]
      let roles = options["roles"] as? [String] ?? Array(grouped.keys)
      let reasons = options["unavailable"] as? [String] ?? []
      func addOption(_ entry: Object, to parent: NSMenu, title: String) {
        guard let value = entry["value"] as? String, let revision = options["revision"] as? String else { return }
        let item = parent.addItem(withTitle: title, action: #selector(changeSetting(_:)), keyEquivalent: "")
        item.target = self
        item.state = entry["active"] as? Bool == true ? .on : .off
        item.tag = settingsGeneration
        item.representedObject = ["field": field, "value": value, "revision": revision]
      }
      for role in roles.sorted() {
        let group = NSMenu()
        let name = labels[role] ?? role.prefix(1).uppercased() + role.dropFirst()
        menu.addItem(withTitle: name, action: nil, keyEquivalent: "").submenu = group
        let providers = (options["providers"] as? [Object] ?? []).filter { $0["role"] as? String == role }
        if !providers.isEmpty {
          group.addItem(.sectionHeader(title: "Provider"))
          for entry in providers { addOption(entry, to: group, title: entry["title"] as? String ?? "—") }
          group.addItem(.separator())
        }
        let catalogs = Dictionary(grouping: grouped[role] ?? []) { $0["provider"] as? String ?? "" }
        for provider in catalogs.keys.sorted() {
          if !provider.isEmpty { group.addItem(.sectionHeader(title: provider)) }
          let models = Dictionary(grouping: catalogs[provider] ?? []) { $0["model"] as? String ?? "" }
          for model in models.keys.sorted() {
            let entries = models[model] ?? []
            let title = WorkspaceType.modelName(model)
            if entries.count == 1, let only = entries.first, only["effort"] as? String == "Standard" {
              addOption(only, to: group, title: title)
              continue
            }
            let levels = NSMenu()
            let row = group.addItem(withTitle: title, action: nil, keyEquivalent: "")
            row.submenu = levels
            for entry in entries {
              guard let effort = entry["effort"] as? String else { continue }
              addOption(entry, to: levels, title: effort)
              if entry["active"] as? Bool == true { row.state = .on }
            }
          }
        }
        let tiers = (options["tiers"] as? [Object] ?? []).filter { $0["role"] as? String == role }
        if !tiers.isEmpty {
          group.addItem(.separator())
          group.addItem(.sectionHeader(title: "Service tier"))
          for entry in tiers { addOption(entry, to: group, title: entry["title"] as? String ?? "—") }
        }
        if !reasons.isEmpty && group.items.count > 0 { group.addItem(.separator()) }
        for reason in reasons {
          group.addItem(withTitle: reason, action: nil, keyEquivalent: "").isEnabled = false
        }
      }
      if roles.isEmpty {
        menu.addItem(withTitle: reasons.first ?? "No active agents", action: nil, keyEquivalent: "").isEnabled = false
      }
      return menu
    }
    menu.addItem(withTitle: "Agent models…", action: #selector(selectAgents), keyEquivalent: "").target = self
    menu.addItem(.separator())
    if let provider = options["provider"] as? String, options["chatgpt"] as? Bool == true || provider == "codex" {
      menu.addItem(.sectionHeader(title: "Core provider"))
      choice("provider", "synth", "Synth", provider)
      choice("provider", "codex", "ChatGPT", provider)
      menu.addItem(.separator())
    }
    menu.addItem(.sectionHeader(title: "Model"))
    let labels = options["labels"] as? [String: String] ?? [:]
    for id in options["choices"] as? [String] ?? [] {
      choice("model", id, WorkspaceType.modelName(labels[id] ?? id), selected)
    }
    for (key, list) in [("speed", "speeds"), ("effort", "efforts")] {
      menu.addItem(.separator())
      menu.addItem(.sectionHeader(title: key.capitalized))
      let choices = options[list] as? [String] ?? []
      let value = options[key] as? String ?? "default"
      if choices.isEmpty {
        let fixed = menu.addItem(withTitle: value.capitalized, action: nil, keyEquivalent: "")
        fixed.state = .on
        fixed.isEnabled = false
      }
      for option in choices { choice(key, option, option.capitalized, value) }
    }
    return menu
  }

  @objc private func changeSetting(_ item: NSMenuItem) {
    guard item.tag == settingsGeneration, item.state != .on, coreThread, !offline, !sending, !recording,
          let args = item.representedObject as? [String: String],
          !toManager || args["field"] == "agents" else { return }
    if args["field"] == "permissions" && args["value"] == "yolo" {
      let alert = Dialog()
      alert.messageText = "Allow automatic workspace actions?"
      alert.informativeText = "Core can write files and run commands without asking for approval."
      alert.addButton(withTitle: "Cancel")
      alert.addButton(withTitle: "Enable YOLO")
      guard alert.runModal() == .alertSecondButtonReturn else { return }
    }
    guard item.tag == settingsGeneration, !offline, !sending, !recording else { return }
    onControl("desktop-setting", args)
  }

  private(set) lazy var microphone = Button("Dictate to Manager") { [weak self] in
    self?.sideAudio = false
    self?.onDictate()
  }
  private(set) lazy var submit = Button("Send to Manager") { [weak self] in
    self?.sendMessage()
  }
  private lazy var railToggle = Button("Side agents") { [weak self] in
    guard let self else { return }
    guard !self.recording else { return }
    let closing = self.hasRail
    if closing && self.sideID != nil { self.openSide(nil) }
    if closing && self.selectedAutomationID != nil { self.closeAutomationDetail() }
    self.railPreference = !closing
    if !closing { self.makeRailRoom() }
    self.arrange()
  }
  private var railPreference: Bool?
  /// The one window makes the room that this view's own window would.
  var onNeedsWidth: ((CGFloat) -> Void)?

  private func makeRailRoom() {
    guard root.bounds.width < 704 else { return }
    if unifiedHosted { onNeedsWidth?(704) }
    else { window.setContentSize(NSSize(width: 770, height: root.bounds.height)) }
  }
  private var drafts = PerSession<(String, String)>()
  private var savedTranscripts = [Destination: (core: [Message], manager: [Message], sides: [String: [Message]])]()
  private var pins = Setup.pinned
  private var allowsPins = Setup.allowsPins
  var onManagerDraftChange: () -> Void = {}
  var onCompose: (String, Bool) -> Void = { _, _ in }
  var onDictate: () -> Void = {}
  var onCancelAudio: () -> Void = {}
  private let project = label("Synth Code")
  private let line = label("", secondary: true)
  private let header = label("")
  private let bar = WorkspaceCanvas()
  private let splitLine = WorkspaceCanvas()
  private let mux: VisualPanelMux
  private weak var anchor: NSWindow?
  private weak var embedded: VisualPanelWindow?
  private weak var restorableEmbedded: VisualPanelWindow?
  private var concealing = false
  var restorablePanelId: String? { restorableEmbedded?.panelId }
  private var recent: [Item] = []
  private var workers: [ManagerWorker] = []
  private var chips: [PanelChipItem] = []
  /// Panels that raised a failure; the sidebar keeps the warning until the user opens the panel
  /// or the panel leaves the list (superseded or retired).
  private var unseenPanelFailures = Set<String>()
  private var current: Destination?
  private var split: CGFloat = 0.50
  private var sidebarWidth: CGFloat {
    min(320, max(248, floor(root.bounds.width * 0.23)))
  }
  private var orderedThreads = [Destination]()
  private var lastRailVisibility = false
  private var landing = false

  func selectThread(at index: Int) {
    guard orderedThreads.indices.contains(index), !sending, !recording else { return }
    onChoose(orderedThreads[index])
  }

  func toggleCurrentPin() {
    if allowsPins, let current { togglePin(current) }
  }

  // Present committed layout immediately to accessibility and respect Reduce Motion.
  private func appear(_ view: NSView, fromRight: Bool = false) {
    guard window.isVisible, !view.isHidden, !NSWorkspace.shared.accessibilityDisplayShouldReduceMotion,
          let layer = view.layer else { return }
    let fade = CABasicAnimation(keyPath: "opacity")
    fade.fromValue = 0.25
    fade.toValue = 1
    fade.duration = 0.14
    layer.add(fade, forKey: "reveal")
    let move = CABasicAnimation(keyPath: fromRight ? "transform.translation.x" : "transform.translation.y")
    move.fromValue = fromRight ? 14 : 6
    move.toValue = 0
    move.duration = 0.17
    move.timingFunction = CAMediaTimingFunction(name: .easeOut)
    layer.add(move, forKey: "enter")
  }
  private var showSidebar = true
  private var showCode = false
  private var showBoth = true
  private var failure: String?

  let code = CodePane(frame: .zero)
  var onPill: () -> Void = {}
  var onUsage: () -> Void = {}
  private(set) lazy var usage = Button("Usage") { [weak self] in self?.showUsage() }
  private var usageSummary = ""

  let usageReader = UsageReader()
  private var sessionSummary = ""
  private var coreLastTurn = ""
  private var managerLastTurn = ""
  private var corePrice: String?
  private var managerPrice: String?
  /// Tokens and price of the last finished turn. A price nobody reported says so in words.
  private var lastTurn: String {
    let (tokens, price) = toManager ? (managerLastTurn, managerPrice) : (coreLastTurn, corePrice)
    return [tokens, price ?? ""].filter { !$0.isEmpty }.joined(separator: " · ")
  }
  private let usagePanel = NSPopover()
  private lazy var memoryRows = MemoryRows { [weak self] command in self?.runMemory(command) }
  var onMemory: (String, String?) async throws -> Object = { _, _ in throw Refusal("thread_unavailable") }
  let usageController = UsagePopoverController()
  private let usageCard = UsageCard()
  private(set) var coreUsageRing: CoreUsageRingModel?
  var usageAccountEpoch: UInt64 { usageReader.epoch }

  private func wireUsage() {
    usageReader.onChange = { [weak self] in
      self?.askAuthAboutUsage()
      self?.renderUsage()
    }
  }

  @discardableResult
  func advanceUsageAccountEpoch(clearingStaleData: Bool = true) -> UInt64 {
    invalidateSettings()
    let epoch = usageReader.advance(clearing: clearingStaleData)
    if clearingStaleData { renderUsage() }
    return epoch
  }

  private func refreshUsage(force: Bool = false) {
    guard !usageReader.blocked, authCoordinator.activeAttemptId == nil else { return }
    if force, authCoordinator.transport != nil {
      Task { @MainActor [weak self] in await self?.authCoordinator.refreshStatus() }
    }
    usageReader.refresh(core: coreProvider, force: force, client: Setup.usageClient)
  }

  /// A reading that contradicts the known sign-in proves neither: the auth service decides. An
  /// attached Codex CLI may use another account, so it says nothing about this app's own.
  private func askAuthAboutUsage() {
    let attached = UsageReader.attachedHome(usageReader.environment) != nil
    let differs = (usageReader.document?.accounts ?? []).contains { account in
      guard let provider = UsageProvider(account.provider)?.auth, !(attached && provider == .chatgpt) else {
        return false
      }
      let signedIn = authCoordinator.snapshot(for: provider).authenticated
      switch account.state {
      case .signedOut: return signedIn
      case .connected, .exhausted: return !signedIn
      case .unavailable, .stale: return false
      }
    }
    guard differs, authCoordinator.transport != nil else { return }
    Task { @MainActor [weak self] in await self?.authCoordinator.refreshStatus() }
  }

  private var coreProvider: String? = "inkling-2-mini"
  private var knownProviders: [Destination: String] = [:]

  @discardableResult
  func applyRateLimitSnapshot(_ payload: Object) -> Bool {
    let applied = usageReader.apply(payload, core: coreProvider)
    if applied { askAuthAboutUsage() }
    renderUsage()
    return applied
  }

  func currentUsageRingModel() -> CoreUsageRingModel { usageReader.accounts(core: coreProvider) }

  /// Used part of Core's own limit, or of the session's spending cap while no limit is known.
  var ringFraction: Double? {
    guard let coreProvider else { return nil }
    if let used = currentUsageRingModel().usedFraction { return used }
    return UsageProvider(coreProvider) == .synth ? sessionFraction : nil
  }

  func setUsage(_ budget: Object?) {
    let fraction: Double?
    let summary: String
    if budget?["basis"] as? String == "subscription", let left = budget?["remaining_steps"] as? Int {
      fraction = nil
      summary = "Subscription · \(left) steps left"
    } else if let cap = budget?["cap_micros"] as? Int, cap > 0,
              let used = budget?["charged_micros"] as? Int {
      fraction = min(1, max(0, Double(used) / Double(cap)))
      let held = budget?["held_micros"] as? Int ?? 0
      func amount(_ n: Int) -> String { NSDecimalNumber(decimal: Decimal(n) / 1_000_000).stringValue }
      summary = "Session · $\(amount(used)) of $\(amount(cap)) used"
        + (held > 0 ? " · $\(amount(held)) held" : "")
    } else {
      fraction = nil
      summary = ""
    }
    sessionSummary = summary
    sessionFraction = fraction
    renderUsage()
  }

  private var sessionFraction: Double?
  private func renderUsage() {
    let model = currentUsageRingModel()
    coreUsageRing = model
    usageController.refreshIfOpen(model: model)
    let fraction = ringFraction
    var lines = model.connectedSubscriptions.sorted { model.isCore($0) && !model.isCore($1) }.flatMap { account in
      let windows = account.windows.map { "\($0.label) · \($0.remainingLabel) · \($0.resetLabel)" }
      return ["\(account.title) · \(account.remainingLabel)", account.unavailableReason].compactMap { $0 } + windows
    }
    if lines.isEmpty { lines.append(usageReader.status) }
    if !sessionSummary.isEmpty { lines.append(sessionSummary) }
    if !lastTurn.isEmpty { lines.append("Last turn · " + lastTurn) }
    let summary = lines.joined(separator: "\n")
    if usagePanel.isShown { populateUsage() }
    let identity = (coreProvider ?? "") + summary + String(describing: fraction)
    guard usageSummary != identity else { return }
    usageSummary = identity
    usage.setAccessibilityHelp(summary)
    let value = fraction.map { "\(Int(($0 * 100).rounded()))% used" } ?? "Not reported"
    let provider = coreProvider.flatMap(UsageProvider.init).map { $0 == .chatgpt ? "ChatGPT" : "Synth" }
    usage.setAccessibilityLabel(["Usage", provider, provider == nil ? nil : value].compactMap { $0 }.joined(separator: " · "))
    usage.setAccessibilityValue(summary)
    usage.image = CoreUsageRingModel.ringImage(used: fraction)
  }

  private var usageDismissal: DispatchWorkItem?
  nonisolated(unsafe) private var usageMonitor: Any?
  private var overUsageRing = false
  private var overUsagePopover = false
  private(set) var usageHoverSuppressedUntilExit = false
  var usageHoverDismissDelay: TimeInterval = 0.22
  var isUsagePopoverShown: Bool { usagePanel.isShown }

  func hoverUsageRing(_ inside: Bool) {
    trackUsageRing(inside)
  }

  func clickUsageRing() {
    showUsage()
  }

  private func pointerIsInsideUsageRing() -> Bool {
    guard window.isVisible, !usage.isHidden else { return false }
    let windowPoint = window.convertPoint(fromScreen: NSEvent.mouseLocation)
    return usage.bounds.contains(usage.convert(windowPoint, from: nil))
  }

  private func trackUsageRing(_ inside: Bool) {
    if inside {
      usageDismissal?.cancel()
      let wasInside = overUsageRing
      overUsageRing = true
      guard !usageHoverSuppressedUntilExit else { return }
      if !wasInside || !usageController.isOpen {
        usageController.onHoverEnter(model: currentUsageRingModel())
        if usageController.isOpen && !usagePanel.isShown { presentUsage() }
      }
    } else {
      let wasInside = overUsageRing
      overUsageRing = false
      usageHoverSuppressedUntilExit = false
      if wasInside || usageController.state == .hoverPreview {
        scheduleUsageDismissal()
      }
    }
  }

  @objc(mouseEntered:)
  func mouseEntered(with event: NSEvent) {
    usageDismissal?.cancel()
    if event.trackingArea?.userInfo?["ring"] != nil {
      trackUsageRing(true)
    } else if event.trackingArea?.userInfo?["popover"] != nil {
      overUsagePopover = true
    }
  }

  @objc(mouseExited:)
  func mouseExited(with event: NSEvent) {
    if event.trackingArea?.userInfo?["ring"] != nil {
      trackUsageRing(false)
    } else if event.trackingArea?.userInfo?["popover"] != nil {
      overUsagePopover = false
      if !overUsageRing { scheduleUsageDismissal() }
    } else if !overUsageRing && !overUsagePopover {
      scheduleUsageDismissal()
    }
  }

  private func scheduleUsageDismissal() {
    guard usageController.state == .hoverPreview else { return }
    usageDismissal?.cancel()
    let finish: () -> Void = { [weak self] in
      guard let self, self.usageController.state == .hoverPreview,
            !self.overUsageRing, !self.overUsagePopover else { return }
      self.usageController.onHoverExit()
      self.closeUsagePopover()
    }
    if usageHoverDismissDelay <= 0 {
      finish()
      return
    }
    // Allow the pointer to cross the gap between the ring and the card.
    let dismiss = DispatchWorkItem(block: finish)
    usageDismissal = dismiss
    DispatchQueue.main.asyncAfter(deadline: .now() + usageHoverDismissDelay, execute: dismiss)
  }

  private func removeUsageEventMonitors() {
    if let usageMonitor { NSEvent.removeMonitor(usageMonitor) }
    usageMonitor = nil
    NotificationCenter.default.removeObserver(self, name: NSApplication.didResignActiveNotification, object: nil)
  }

  private func closeUsagePopover() {
    usageDismissal?.cancel()
    overUsagePopover = false
    removeUsageEventMonitors()
    if usagePanel.isShown { usagePanel.close() }
  }

  /// The figures of `/usage`, also while the notebook covers the ring.
  func openAccountUsage() {
    guard window.isVisible else { return }
    refreshUsage(force: true)
    if !usageController.isPinned { showUsage() }
    else if !usagePanel.isShown { presentUsage() }
  }

  /// Where the figures open: at the ring, or low in the window while the ring is not on screen.
  func usageAnchor() -> (view: NSView, rect: NSRect)? {
    if usage.window != nil, !usage.isHiddenOrHasHiddenAncestor { return (usage, usage.bounds) }
    return window.contentView.map { content in
      (content, NSRect(x: content.bounds.midX, y: content.isFlipped ? content.bounds.maxY - 42 : 42, width: 1, height: 1))
    }
  }

  private func showUsage() {
    usageDismissal?.cancel()
    let wasPinned = usageController.isPinned
    usageController.onClick(model: currentUsageRingModel())
    if wasPinned || !usageController.isOpen {
      let pointerOverRing = overUsageRing || pointerIsInsideUsageRing()
      overUsageRing = pointerOverRing
      usageHoverSuppressedUntilExit = pointerOverRing
      closeUsagePopover()
      return
    }
    usageHoverSuppressedUntilExit = false
    if usageReader.document == nil, !usageReader.reading { refreshUsage(force: true) }
    if !usagePanel.isShown { presentUsage() } else { populateUsage() }
  }

  @objc private func dismissUsage() {
    usageController.onAppResign()
    overUsageRing = false
    usageHoverSuppressedUntilExit = false
    closeUsagePopover()
  }

  func popoverDidClose(_ notification: Notification) {
    guard notification.object as? NSPopover === usagePanel else { return }
    memoryRows.clearNote()
    usageDismissal?.cancel()
    overUsagePopover = false
    if usageController.isOpen { usageController.onClickOutside() }
    removeUsageEventMonitors()
  }

  private func presentUsage() {
    refreshUsage()
    removeUsageEventMonitors()
    usagePanel.delegate = self
    // A transient popover can dismiss on mouse-down before the ring's action fires.
    usagePanel.behavior = .applicationDefined
    usagePanel.animates = false
    if usagePanel.contentViewController == nil {
      usagePanel.contentViewController = NSViewController()
    }
    populateUsage()
    if let anchor = usageAnchor() {
      usagePanel.show(relativeTo: anchor.rect, of: anchor.view, preferredEdge: .maxY)
    }
    runMemory("")
    guard usagePanel.isShown else { return }
    NotificationCenter.default.addObserver(self, selector: #selector(dismissUsage),
      name: NSApplication.didResignActiveNotification, object: nil)
    usageMonitor = NSEvent.addLocalMonitorForEvents(matching: [.leftMouseDown, .rightMouseDown, .keyDown]) {
      [weak self] event in
      guard let self else { return event }
      if event.type == .keyDown {
        if event.keyCode == 53 {
          self.usageController.onEscape()
          self.usageHoverSuppressedUntilExit = false
          self.closeUsagePopover()
          return nil
        }
        return event
      }
      if event.window === self.usagePanel.contentViewController?.view.window { return event }
      if event.window === self.window,
         self.usage.bounds.contains(self.usage.convert(event.locationInWindow, from: nil)) { return event }
      self.usageController.onClickOutside()
      self.usageHoverSuppressedUntilExit = false
      self.closeUsagePopover()
      return event
    }
  }

  func buildUsagePopoverContent() -> NSView {
    let model = currentUsageRingModel()
    let attached = UsageReader.attachedHome(usageReader.environment) != nil
    var identities = Dictionary(uniqueKeysWithValues: AuthProviderKind.allCases.compactMap { provider in
      authCoordinator.snapshot(for: provider).identityLabel.map { (provider, $0) }
    })
    if attached { identities[.chatgpt] = "Codex CLI account" }
    let summaryView = usageCard
    summaryView.update(
      model, identities: identities, status: usageReader.reading || usageReader.fault != nil ? usageReader.status : nil)
    summaryView.layoutSubtreeIfNeeded()
    let width = UsageCard.width
    let summaryHeight = max(44, summaryView.fittingSize.height)
    let inset = UsageCard.inset
    let view = WorkspaceCanvas()
    view.fill = .controlBackgroundColor
    summaryView.removeFromSuperview()
    summaryView.frame = NSRect(x: 0, y: 0, width: width, height: summaryHeight)
    view.addSubview(summaryView)

    var y = summaryHeight
    // Never hide provider recovery behind a usage string: render identity + recovery button
    // whenever a signed-in provider lacks effective model eligibility, even if usage is nil.
    let recoveryProviders = AuthProviderKind.allCases
      .map { authCoordinator.snapshot(for: $0) }
      .filter(\.needsRecovery)
    // The summary row already names a signed-out, revoked or unavailable provider's state; never repeat it below.
    let statedProviders = Set(model.connectedSubscriptions.filter { [.signedOut, .unavailable].contains($0.state) }
      .compactMap { UsageProvider($0.provider)?.auth })
    let shownLines = Set(model.connectedSubscriptions.map { $0.sourceLabel + " · " + $0.remainingLabel })
    if !recoveryProviders.isEmpty {
      let rule = WorkspaceCanvas(frame: NSRect(x: inset, y: y, width: width - 2 * inset, height: 1))
      rule.fill = NSColor.labelColor.withAlphaComponent(0.085)
      view.addSubview(rule)
      y += 8
      for snap in recoveryProviders {
        let identityText = "\(snap.provider.displayName) · \(snap.conciseSummaryLine)"
        let repeated = statedProviders.contains(snap.provider) || shownLines.contains {
          $0.hasPrefix(snap.provider.displayName) && $0.hasSuffix(" · " + snap.conciseSummaryLine)
        }
        if !repeated {
          let field = label(identityText, secondary: true)
          field.font = .systemFont(ofSize: 11)
          field.frame = NSRect(x: inset, y: y, width: width - 2 * inset, height: 16)
          view.addSubview(field)
          y += 18
        }
        if let actionTitle = snap.effectiveRecoveryTitle {
          let recoverBtn = Button(actionTitle) { [weak self] in
            self?.usageController.onClickOutside()
            self?.usageHoverSuppressedUntilExit = false
            self?.closeUsagePopover()
            self?.recoverProvider(snap.provider, reasonCategory: snap.reasonCategory)
          }
          recoverBtn.controlSize = .regular
          recoverBtn.bezelColor = StateTone.accent.color
          recoverBtn.contentTintColor = .textBackgroundColor
          recoverBtn.frame = NSRect(x: inset, y: y, width: min(190, width - 2 * inset), height: 28)
          view.addSubview(recoverBtn)
          y += 34
        }
      }
    }

    if !sessionSummary.isEmpty || !lastTurn.isEmpty {
      let rule = WorkspaceCanvas(frame: NSRect(x: inset, y: y, width: width - 2 * inset, height: 1))
      rule.fill = NSColor.labelColor.withAlphaComponent(0.085)
      view.addSubview(rule)
      y += 8
      for line in [sessionSummary, lastTurn.isEmpty ? "" : "Last turn · " + lastTurn] where !line.isEmpty {
        let field = label(line, secondary: true)
        field.font = .systemFont(ofSize: 11)
        field.toolTip = line
        field.frame = NSRect(x: inset, y: y, width: width - 2 * inset, height: 16)
        view.addSubview(field)
        y += 18
      }
    }

    if current != nil && memoryRows.loaded {
      let rule = WorkspaceCanvas(frame: NSRect(x: inset, y: y, width: width - 2 * inset, height: 1))
      rule.fill = NSColor.labelColor.withAlphaComponent(0.085)
      view.addSubview(rule)
      y += 8
      memoryRows.removeFromSuperview()
      memoryRows.frame = NSRect(x: inset, y: y, width: width - 2 * inset, height: MemoryRows.height)
      view.addSubview(memoryRows)
      y += MemoryRows.height
    }

    let footerRule = WorkspaceCanvas(frame: NSRect(x: inset, y: y + 4, width: width - 2 * inset, height: 1))
    footerRule.fill = NSColor.labelColor.withAlphaComponent(0.085)
    view.addSubview(footerRule)
    let footerY = y + 10
    let refresh = Button("Refresh usage") { [weak self] in self?.refreshUsage(force: true) }
    refresh.symbol("arrow.clockwise", help: "Refresh usage", size: 13)
    refresh.isEnabled = !usageReader.reading
    refresh.frame = NSRect(x: width - inset - 26, y: footerY, width: 30, height: 26)
    view.addSubview(refresh)
    if current != nil {
      let access = Button("Manage usage") { [weak self] in
        self?.usageController.onClickOutside()
        self?.usageHoverSuppressedUntilExit = false
        self?.closeUsagePopover()
        self?.onUsage()
      }
      access.font = .systemFont(ofSize: 13)
      access.contentTintColor = .labelColor
      access.isBordered = false
      access.alignment = .left
      access.frame = NSRect(x: inset - 2, y: footerY, width: 172, height: 26)
      view.addSubview(access)
    }
    view.frame = NSRect(x: 0, y: 0, width: width, height: footerY + 34)
    view.addTrackingArea(NSTrackingArea(rect: .zero, options: [.mouseEnteredAndExited, .inVisibleRect, .activeAlways, .enabledDuringMouseDrag],
                                        owner: self, userInfo: ["popover": true]))
    return view
  }

  /// Sends one `/memory` command through the helper process and updates the memory rows in place.
  private func runMemory(_ command: String) {
    guard current != nil, !memoryRows.busy else { return }
    let rows = memoryRows
    let note = command == "remember" ? rows.takeNote() : nil
    rows.busy = true
    let wasLoaded = rows.loaded
    Task { [weak self] in
      guard let self, self.memoryRows === rows else { return }
      defer { rows.busy = false }
      do {
        let state = try await self.onMemory(command, note)
        guard self.memoryRows === rows else { return }
        self.memoryRows.apply(state)
        // The first answer adds the rows; later answers change them in place.
        if !wasLoaded && self.usagePanel.isShown { self.populateUsage() }
      } catch {
        guard self.memoryRows === rows, wasLoaded else { return }
        if note == nil { self.memoryRows.fail(error.localizedDescription) }
        else { rows.fail("Memory unavailable") }
      }
    }
  }

  private func populateUsage() {
    guard let controller = usagePanel.contentViewController else { return }
    let view = buildUsagePopoverContent()
    controller.view = view
    usagePanel.contentSize = view.frame.size
  }


  var onChoose: (Destination) -> Void = { _ in }
  var onNewThread: () -> Void = {}
  var onProject: () -> Void = {}
  var onAttach: () -> Void = {}
  var onSettings: () -> Void = {}
  var onSessions: () -> Void = {}
  private(set) lazy var toggle = Button("Sidebar") { [weak self] in self?.toggleSidebar() }
  private(set) lazy var layout = Button("Split view") { [weak self] in self?.toggleSplit() }
  private(set) lazy var voice = Button("Show pill") { [weak self] in
    self?.onPill()
    self?.syncPillButton()
  }

  /// The session's panels, where no side bar lists them.
  private(set) lazy var panelsButton = Button("Panels") { [weak self] in self?.openPanelsMenu() }
  /// The main window came back from the Dock.
  var onReturn: () -> Void = {}

  private func openPanelsMenu() {
    panelsMenu().popUp(positioning: nil, at: NSPoint(x: 0, y: panelsButton.bounds.maxY), in: panelsButton)
  }

  func panelsMenu() -> NSMenu {
    let menu = NSMenu()
    for chip in chips {
      let item = menu.addItem(withTitle: chip.title, action: #selector(choosePanel(_:)), keyEquivalent: "")
      item.target = self
      item.representedObject = chip.panelId
      item.state = chip.visible ? .on : .off
      if chip.crashed || chip.stale || unseenPanelFailures.contains(chip.panelId) {
        item.image = NSImage(systemSymbolName: "exclamationmark.triangle", accessibilityDescription: "Needs attention")
      }
    }
    return menu
  }

  @objc private func choosePanel(_ item: NSMenuItem) {
    guard let id = item.representedObject as? String else { return }
    unseenPanelFailures.remove(id)
    _ = mux.toggle(id, beside: anchor.map(mux.home) ?? window)
  }

  @objc private func cameBack() { onReturn() }

  @objc private func syncPillButton() {
    let showing = anchor?.isVisible == true
    let action = showing ? "Hide pill" : "Show pill"
    voice.setAccessibilityLabel(action)
    voice.toolTip = action
    voice.contentTintColor = showing ? StateTone.accent.color : WorkspaceType.muted
  }

  private(set) lazy var hide = Button("Hide Window") { [weak self] in self?.conceal() }
  private lazy var stop = Button("Detach coding view") { [weak self] in self?.detachCode() }
  var visible: Bool { window.isVisible }
  var activePanel: String? { embedded?.panelId }
  /// A pane without room for two has the open agent's panel in the place of the conversation.
  /// The room for panels while the shell of the one window shows no conversation.
  var roomWithoutConversation: () -> NSRect? = { nil }
  /// Below the bar and above the message box or its approval card, on the screen.
  var panelRoom: NSRect? {
    guard let host = root.window, !root.isHiddenOrHasHiddenAncestor else { return roomWithoutConversation() }
    host.contentView?.layoutSubtreeIfNeeded()
    let bottom = [composer, approvalCard].filter { !$0.isHidden && $0.frame.height > 0 }.map(\.frame.minY).min()
    let room = NSRect(x: 0, y: bar.frame.maxY, width: root.bounds.width, height: (bottom ?? root.bounds.height) - bar.frame.maxY)
    return host.convertToScreen(root.convert(room, to: nil))
  }
  private var panelCovers: Bool { root.bounds.width < 704 && railPreference == true && sideID != nil }
  private var railWidth: CGFloat { panelCovers ? root.bounds.width : 334 }
  private var hasRail: Bool {
    railPreference == true && (root.bounds.width >= 704 || sideID != nil)
  }
  private var hasSidebar: Bool { !unifiedHosted && showSidebar && (!hasRail || root.bounds.width >= 1000) }
  private var usableWidth: CGFloat {
    root.bounds.width - (hasSidebar ? sidebarWidth : 0) - (hasRail ? railWidth : 0)
  }
  private var canSplit: Bool { usableWidth >= 746 }

  init(mux: VisualPanelMux, anchor: NSWindow) {
    self.mux = mux
    self.anchor = anchor
    super.init()
    window.title = "Synth Code"
    window.setAccessibilityTitle("Synth Code")
    window.isReleasedWhenClosed = false
    window.isRestorable = false
    window.minSize = NSSize(width: 660, height: 435)
    window.titlebarSeparatorStyle = .none
    window.titleVisibility = .hidden
    window.titlebarAppearsTransparent = true
    window.styleMask.insert(.fullSizeContentView)
    window.contentView = root
    window.delegate = self
    root.arrange = { [weak self] in self?.arrange() }
    // Job rows are kept between passes, with the colors they were built with.
    root.onAppearance = { [weak self] in self?.localJobsWidth = 0 }
    sidebar.drawsBackground = false
    sidebar.hasVerticalScroller = true
    sidebar.autohidesScrollers = true
    sidebar.documentView = menu
    root.wantsLayer = true
    for view in [scroll, agents, history, sideBox, agentTitle, sidebar, project] as [NSView] {
      view.wantsLayer = true
    }
    for pane in [root, bay, stage, menu, bar, splitLine] { pane.clipsToBounds = true }
    tray.drawsBackground = false
    tray.hasVerticalScroller = true
    tray.autohidesScrollers = true
    tray.automaticallyAdjustsContentInsets = false
    tray.documentView = tasks
    tray.setAccessibilityLabel("Subagents and swarms")
    delegationNotice.font = .systemFont(ofSize: 12, weight: .medium)
    delegationNotice.lineBreakMode = .byTruncatingTail
    delegationNotice.isHidden = true
    window.handleAgentKey = { [weak self] in self?.handleAgentKey($0) ?? false }
    tasks.lostFocus = { [weak self] in
      guard let self, self.highlighted != nil else { return }
      self.highlighted = nil
      self.restyleTraySelection()
    }
    trayToggle.isBordered = false
    sideToggle.isBordered = false
    automationToggle.isBordered = false
    experimentsToggle.isBordered = false
    automationDrawer.onSelect = { [weak self] id in self?.openAutomationDetail(id) }
    automationDetail.onControl = { [weak self] id, action in self?.onAutomationControl(id, action) }
    closeAutomation.symbol("xmark", help: "Close automation detail", size: 12)
    closeAutomation.setAccessibilityLabel("Close automation detail")
    scroll.drawsBackground = false
    scroll.hasVerticalScroller = true
    scroll.autohidesScrollers = true
    scroll.documentView = transcript
    scroll.setAccessibilityLabel("Conversation history")
    scroll.contentView.postsBoundsChangedNotifications = true
    NotificationCenter.default.addObserver(self, selector: #selector(updateJump),
      name: NSView.boundsDidChangeNotification, object: scroll.contentView)
    jump.symbol("arrow.down.circle.fill", help: "Jump to latest", size: 21, tint: .labelColor)
    jump.wantsLayer = true
    jump.layer?.cornerRadius = 14
    jump.isHidden = true
    brand.font = .systemFont(ofSize: 19, weight: .medium)
    brand.textColor = WorkspaceType.sidebar
    managerShortcut.isBordered = false
    managerShortcut.font = .systemFont(ofSize: 13, weight: .medium)
    managerShortcut.toolTip = "Message Manager"
    managerShortcut.setAccessibilityLabel("Message Manager")
    resumeSession.isHidden = true
    resumeSession.isBordered = false
    resumeSession.font = .systemFont(ofSize: 12, weight: .medium)
    resumeSession.contentTintColor = .labelColor
    reconnect.isHidden = true
    reconnect.isBordered = false
    reconnect.font = .systemFont(ofSize: 12, weight: .medium)
    reconnect.contentTintColor = StateTone.accent.color
    notice.font = .systemFont(ofSize: 12)
    notice.lineBreakMode = .byTruncatingTail
    notice.alignment = .center
    terminal.symbol("terminal", help: "Terminal", size: 14)
    plus.symbol("plus", help: "Add and select role", size: 16, tint: .labelColor)
    root.fill = .controlBackgroundColor
    menu.fill = WorkspaceType.sideList
    sidebar.automaticallyAdjustsContentInsets = false
    agents.automaticallyAdjustsContentInsets = false
    scroll.automaticallyAdjustsContentInsets = false
    railLine.fill = NSColor.labelColor.withAlphaComponent(0.085)
    agents.drawsBackground = false
    agents.hasVerticalScroller = true
    agents.autohidesScrollers = true
    agents.documentView = roster
    agentTitle.font = .systemFont(ofSize: 13, weight: .medium)
    agentTitle.textColor = WorkspaceType.sidebar
    bar.fill = .controlBackgroundColor
    splitLine.fill = NSColor.labelColor.withAlphaComponent(0.075)
    stage.fill = .controlBackgroundColor
    sidebarBack.fill = menu.fill
    root.addSubview(sidebarBack)
    root.addSubview(settingsRow)
    wireAuthCoordinator()
    wireUsage()
    root.addSubview(usage)
    // A trackpad gesture can cross the ring without an AppKit enter event.
    window.acceptsMouseMovedEvents = true
    window.onUse = { [weak self] event in
      guard let self, let shown = self.embedded else { return }
      let reached = event.type == .keyDown ? self.window.firstResponder as? NSView
        : self.window.contentView?.hitTest(event.locationInWindow)
      if reached?.isDescendant(of: self.bay) == true { self.mux.attend(shown.panelId) }
    }
    window.pointerMoved = { [weak self] point in
      guard let self else { return }
      self.trackUsageRing(!self.usage.isHidden && self.usage.bounds.contains(self.usage.convert(point, from: nil)))
    }
    usage.addTrackingArea(NSTrackingArea(rect: .zero, options: [.mouseEnteredAndExited, .inVisibleRect, .activeAlways, .enabledDuringMouseDrag],
                                        owner: self, userInfo: ["ring": true]))
    usage.isBordered = false
    usage.imagePosition = .imageOnly
    usage.contentTintColor = WorkspaceType.muted
    setUsage(nil)
    root.addSubview(findButton)
    search.target = self
    search.action = #selector(openMatch)
    search.sendsWholeSearchString = true
    search.placeholderString = "Search threads"
    search.setAccessibilityLabel("Search threads")
    search.focusRingType = .exterior
    search.delegate = self
    for v: NSView in [brand, search, sidebar, splitLine, bar, header, managerShortcut, toggle, layout, voice, panelsButton, hide, stop, stage,
                      code, bay, divider, agents, automationDetail, closeAutomation, researchPanel, closeResearch, portalsPanel, closePortals, railLine, agentTitle, railToggle, terminal, localJobsBar, composer, notice, resumeSession, reconnect, tray, automationDrawer, experimentsDrawer, trayToggle, sideToggle, automationToggle, experimentsToggle, delegationNotice] { root.addSubview(v) }
    localJobsBar.isHidden = true
    localJobsBar.setAccessibilityLabel("Active local jobs")
    wireResearchPanels()
    wirePortalsPanel()
    for v: NSView in [scroll, conversationHead, conversationFoot, project, line, jump] { stage.addSubview(v) }
    for v: NSView in [input, pendingHint, plus, shield, access, permissionButton, modelLabel, microphone, submit] { composer.addSubview(v) }
    setupSide()
    access.font = .systemFont(ofSize: 13)
    access.lineBreakMode = .byTruncatingTail
    shield.image = NSImage(systemSymbolName: "shield", accessibilityDescription: "Permissions")
    shield.contentTintColor = WorkspaceType.muted
    permissionButton.title = ""
    permissionButton.isBordered = false
    modelLabel.isBordered = false
    modelLabel.imagePosition = .imageLeading
    modelLabel.contentTintColor = WorkspaceType.sidebar
    modelLabel.cell?.lineBreakMode = .byTruncatingTail
    pendingHint.font = WorkspaceType.reading(14)
    pendingHint.textColor = .placeholderTextColor
    pendingHint.isHidden = true
    input.placeholderString = "Message Manager…"
    input.setAccessibilityLabel("Message Manager")
    input.isBordered = false
    input.drawsBackground = false
    input.font = WorkspaceType.reading(14)
    input.textColor = WorkspaceType.body
    input.usesSingleLineMode = false
    input.cell?.wraps = true
    input.cell?.isScrollable = false
    input.lineBreakMode = .byWordWrapping
    input.cell?.sendsActionOnEndEditing = false
    input.target = self
    input.action = #selector(sendMessage)
    input.delegate = self
    microphone.symbol("mic", help: "Dictate to Manager", size: 16, tint: .labelColor)
    submit.symbol("arrow.up.circle.fill", help: "Send to Manager", size: 27, tint: .labelColor)
    railToggle.symbol("sidebar.right", help: "Show or hide side agents", size: 15)
    composer.wantsLayer = true
    composer.layer?.cornerRadius = 22
    composer.field = input
    composer.layer?.shadowOffset = CGSize(width: 0, height: -3)
    composer.layer?.shadowRadius = 10
    composer.layer?.shadowOpacity = 0.045
    composer.clipsToBounds = false
    updateComposer()
    toggle.symbol("sidebar.left", help: "Show or hide sidebar", size: 15)
    layout.symbol("rectangle.split.2x1", help: "Split view", size: 15)
    voice.symbol("waveform", help: "Show pill", size: 16)
    NotificationCenter.default.addObserver(self, selector: #selector(syncPillButton),
      name: NSWindow.didChangeOcclusionStateNotification, object: anchor)
    NotificationCenter.default.addObserver(self, selector: #selector(cameBack),
      name: NSWindow.didDeminiaturizeNotification, object: window)
    panelsButton.symbol("macwindow.on.rectangle", help: "Panels", size: 14)
    mux.mainWindow = window
    mux.mainRoom = { [weak self] in self?.panelRoom }
    hide.symbol("chevron.down", help: "Hide Window", size: 14)
    stop.symbol("rectangle.portrait.and.arrow.right", help: "Detach coding view", size: 14)
    project.alignment = .center
    project.font = .systemFont(ofSize: 27, weight: .medium)
    project.lineBreakMode = .byTruncatingMiddle
    line.alignment = .center
    line.font = .systemFont(ofSize: 13)
    line.lineBreakMode = .byTruncatingTail
    header.font = .systemFont(ofSize: 13, weight: .regular)
    header.textColor = WorkspaceType.body
    header.lineBreakMode = .byTruncatingTail
    divider.move = { [weak self] x in
      guard let self, self.canSplit else { return }
      let area = self.usableWidth
      self.split = max(360, min(area - 340, x - (self.hasSidebar ? self.sidebarWidth : 0))) / area
      self.arrange()
    }
    code.ended = { [weak self] clean in
      guard let self else { return }
      self.failure = clean ? nil : "Coding view disconnected"
      self.showCode = false
      self.refresh()
    }
    refresh()
  }

  func update(
    current: Destination?, recent: [Item], workers: [ManagerWorker], panels: [PanelChipItem]
  ) {
    guard self.current != current || self.recent != recent || self.workers != workers
      || chips != panels || pins != Setup.pinned || allowsPins != Setup.allowsPins else { return }
    pins = Setup.pinned
    allowsPins = Setup.allowsPins
    if self.current != current {
      if usagePanel.isShown { dismissUsage() }
      memoryRows.clearNote()
      memoryRows = MemoryRows { [weak self] command in self?.runMemory(command) }
      playbookPanel.close()
      invalidateSettings()
      coreLastTurn = ""
      managerLastTurn = ""
      corePrice = nil
      managerPrice = nil
      // Do not flash Synth usage while a ChatGPT thread reconnects.
      let visible = Set(recent.map(\.destination)).union(pins)
      knownProviders = knownProviders.filter { visible.contains($0.key) || $0.key == current }
      if let previous = self.current {
        if !coreEntries.isEmpty || !managerEntries.isEmpty || conversations.values.contains(where: { !$0.isEmpty }) {
          savedTranscripts[previous] = (coreEntries, managerEntries, conversations)
        }
      }
      if !visible.isEmpty {
        savedTranscripts = savedTranscripts.filter { visible.contains($0.key) || $0.key == current || $0.key == self.current }
      }
      coreProvider = current == nil ? "inkling-2-mini" : current.flatMap { knownProviders[$0] }
      renderUsage()
      onCancelAudio()
      if let id = sideID, let route = self.current {
        sideDrafts[route, default: [:]][id] = sideInput.stringValue
      }
      sideInput.abortEditing()
      sideInput.stringValue = ""
      sideID = nil
      stateExpanded = false
      displayedAgent = nil
      railPreference = nil
      sideWidth = 0
      sideRendered = []
      rendered = []
      displayedWidth = 0
      checkpoints = []
      for canvas in [sideTranscript, transcript] {
        canvas.subviews.forEach { $0.removeFromSuperview() }
        canvas.frame = .zero
      }
      agentTitle.stringValue = "Side agents"
      restoreRecipient = current?.run.hasPrefix("code-") == true
      if let previous = self.current, var attempt = steeringAttempt {
        if attempt.status == .requesting { attempt.status = .unknown }
        savedSteeringAttempts[previous] = attempt
      }
      savedSteeringAttempts = savedSteeringAttempts.filter {
        visible.contains($0.key) || $0.key == current || $0.key == self.current
      }
      steeringAttempt = nil
      steeringDraftRevision &+= 1
      updateLive([:], threads: [:])
      steeringAttempt = current.flatMap { savedSteeringAttempts.removeValue(forKey: $0) }
      let steeringLabel = steeringAttempt?.status.label ?? ""
      steeringStatus.stringValue = steeringLabel
      steeringStatus.setAccessibilityLabel(steeringLabel)
      saveDraft()
      if !managerDraft.isEmpty || !codingDraft.isEmpty {
        drafts[self.current] = (managerDraft, codingDraft)
      }
      input.abortEditing()
      (managerDraft, codingDraft) = drafts.removeValue(forKey: current) ?? ("", "")
      toManager = current != nil && current?.run.hasPrefix("code-") != true
      input.stringValue = toManager ? managerDraft : codingDraft
      expandedGroups.removeAll()
      if let next = current, let cached = savedTranscripts[next] {
        coreEntries = cached.core
        managerEntries = cached.manager
        conversations = cached.sides
      } else {
        managerEntries = []
        coreEntries = []
        conversations = [:]
      }
      codexTurns = nil
      seenFindings = conversations.mapValues { $0.filter { $0.role == .agent }.count }
      nodes = []
      rosterTree = AgentRoster([])
      delegationStatus = nil
      drawer = nil
      automationProjection = nil
      selectedAutomationID = nil
      automationDrawer.selectedID = nil
      automationDrawer.highlightedID = nil
      automationDrawer.update(projection: nil)
      automationDetail.display(nil)
      highlighted = nil
      selectedPath.removeAll()
      clockLabels.removeAll()
      rowOrder.removeAll()
      trayRows.removeAll()
      trayExtras.removeAll()
      localJobs = []
      localJobsWidth = 0
      localJobStopButtons.removeAll()
      localJobsBar.subviews.forEach { $0.removeFromSuperview() }
      localJobsBar.isHidden = true
      tasks.subviews.forEach { $0.removeFromSuperview() }
      tray.contentView.scroll(to: .zero)
      managerAccess = .unreported
      taskWidth = 0
      model = ""
      permission = ""
      displayedWorker = nil
      link = .live
      resuming = false
      resumeSession.isEnabled = true
      notice.stringValue = restingNotice
      sending = false
      pendingBubble = nil
      input.isHidden = false
      updateComposer()
      if code.target != nil && code.target != current { code.detach(); showCode = false }
      failure = nil
      portalsOpen = false
      portalsPanel.resetSession()
      syncResearchWorkspace(current?.workspace)
    }
    self.current = current
    self.recent = recent
    let destinations = Set(recent.map(\.destination))
    creationTimes = creationTimes.filter { destinations.contains($0.key) }
    for route in destinations where creationTimes[route] == nil && route.run.hasPrefix("code-") {
      let url = URL(fileURLWithPath: route.workspace)
      if url.lastPathComponent == route.run {
        creationTimes[route] = try? url.resourceValues(forKeys: [.creationDateKey]).creationDate
      }
    }
    self.workers = workers
    self.chips = panels
    unseenPanelFailures.formUnion(panels.filter { $0.crashed || $0.stale }.map(\.panelId))
    unseenPanelFailures.formIntersection(panels.map(\.panelId))
    refresh()
  }

  private var place: WindowPlace?
  /// The next time the window comes on screen it stands where the last run left it.
  private var isPlaced = false

  func restorePlace(from defaults: UserDefaults) {
    let place = WindowPlace(window, in: defaults, key: "workspaceFrame")
    isPlaced = place.restore()
    self.place = place
  }

  func present() {
    defer { isPlaced = false }
    if !usageReader.blocked, !usageReader.accountless {
      refreshUsage()
      if authCoordinator.transport != nil {
        Task { @MainActor [weak self] in await self?.authCoordinator.refreshStatus() }
      }
    }
    syncPillButton()
    if !window.isVisible, !isPlaced {
      let screens = NSScreen.screens
      let index = Pill.displayIndex(at: NSEvent.mouseLocation, frames: screens.map(\.frame))
      if let area = (index.map { screens[$0] } ?? NSScreen.main)?.visibleFrame {
        let w = min(area.width, window.frame.width), h = min(area.height, window.frame.height)
        let frame = NSRect(x: area.midX - w/2, y: area.midY - h/2, width: w, height: h)
        window.setFrame(frame, display: true)
      }
    }
    if let pending = restorableEmbedded {
      restorableEmbedded = nil
      if !pending.isRetired, !pending.isVisible,
        mux.panel(id: pending.panelId) === pending
      {
        openPanel(pending.panelId)
      }
    }
    refresh()
    NSApp.activate()
    window.makeKeyAndOrderFront(nil)
    if !root.isHiddenOrHasHiddenAncestor {
      if showCode && !code.isHidden { window.makeFirstResponder(code) }
      else if !composer.isHidden { window.makeFirstResponder(input) }
    }
  }

  func windowShouldClose(_ sender: NSWindow) -> Bool { conceal(); return false }

  deinit {
    NotificationCenter.default.removeObserver(self)
    if let usageMonitor { NSEvent.removeMonitor(usageMonitor) }
  }

  func conceal() {
    dismissUsage()
    modelPickerPopover.close()
    onCancelAudio()
    window.orderOut(nil)
    if let active = embedded, !active.isRetired {
      restorableEmbedded = active
    }
    concealing = true
    defer { concealing = false }
    embedded?.hideWarm()
  }

  func reset() {
    advanceUsageAccountEpoch(clearingStaleData: true)
    restorableEmbedded = nil
    embedded?.hideWarm()
    code.detach()
    showCode = false
    update(current: nil, recent: [], workers: [], panels: [])
    refresh()
  }

  func confirmSwitch(to destination: Destination?) -> Bool {
    guard code.running, code.target != destination else { return true }
    let alert = Dialog()
    alert.messageText = "Detach coding view?"
    alert.informativeText = "The run continues. Unsent terminal input may be lost."
    alert.addButton(withTitle: "Keep open")
    alert.addButton(withTitle: "Detach")
    return alert.runModal() == .alertSecondButtonReturn
  }

  private func detachCode() {
    guard confirmSwitch(to: nil) else { return }
    code.detach()
    showCode = false
    refresh()
  }

  private func toggleSidebar() {
    if unifiedHosted {
      onUnifiedToggleSidebar?()
      return
    }
    if hasRail && root.bounds.width < 1000 {
      railPreference = false
      showSidebar = true
    } else {
      showSidebar.toggle()
    }
    arrange()
  }

  private func toggleSplit() {
    if canSplit {
      showBoth.toggle()
      showCode = code.running && showBoth
    } else {
      restorableEmbedded = nil
      embedded?.hideWarm()
      showCode = code.running
    }
    refresh()
    if showCode { window.makeFirstResponder(code) }
  }

  func openCodingView(create: Bool = false) {
    guard let target = current else { onProject(); return }
    guard !recording && !sending else { return }
    if !code.running {
      do {
        code.detach()
        let width = embedded == nil || !canSplit ? usableWidth : usableWidth * split
        code.frame = NSRect(x: 0, y: 0, width: width, height: root.bounds.height - 45)
        try code.start(target, create: create)
        failure = nil
      } catch {
        failure = error.localizedDescription
        refresh()
        return
      }
    }
    showCode = true
    if canSplit && embedded != nil { showBoth = true }
    if !canSplit {
      restorableEmbedded = nil
      embedded?.hideWarm()
    }
    refresh()
    window.makeFirstResponder(code)
  }

  func openPanel(_ id: String) {
    guard !recording && !sending else { return }
    guard let next = mux.panel(id: id), !next.isRetired else { return }
    unseenPanelFailures.remove(id)
    restorableEmbedded = nil
    if next !== embedded {
      embedded?.hideWarm()
      guard mux.show(id, beside: anchor, orderWindow: false), next.embed(in: bay) else { return }
      embedded = next
      next.onLeaveWorkspace = { [weak self, weak next] in
        guard let self, next === self.embedded else { return }
        self.embedded = nil
        if !self.concealing {
          self.restorableEmbedded = nil
        }
        self.showCode = self.code.running
        self.refresh()
      }
    }
    showCode = code.running && canSplit && showBoth
    refresh()
  }

  // Carry only the submitted recipient’s draft into the new conversation.
  func moveInitialDraft(toManager: Bool) {
    guard coreThread, var initial = drafts[nil], input.stringValue.isEmpty else { return }
    self.toManager = toManager
    input.stringValue = toManager ? initial.0 : initial.1
    if toManager { initial.0 = "" } else { initial.1 = "" }
    drafts[nil] = initial
    updateComposer()
  }

  func forgetHistory() {
    drafts.removeAll()
    sharedManagerDrafts.removeAll()
    sideDrafts.removeAll()
    outbox = AgentOutbox()
    onDraftsChange()
    savedTranscripts.removeAll()
    pins = []
    refresh()
  }

  func setCore(_ messages: [Message], model: String, permission: String, agents: [Agent] = [],
               manager: ManagerAccess = .unreported) {
    managerAccess = manager
    if nodes != agents {
      nodes = agents
      rosterTree = AgentRoster(agents)
      let ids = Set(agents.map(\.id))
      selectedPath = Array(selectedPath.prefix(while: ids.contains))
      if let highlighted, !ids.contains(highlighted) { self.highlighted = nil }
      if drawer == .sides && rosterTree.sides.isEmpty
        || drawer == .tasks && rosterTree.tasks.isEmpty && delegationStatus == nil
      {
        drawer = nil
      }
      taskWidth = 0
      rosterRevision &+= 1
      settleMessages()
      buildMenu()
      buildRoster()
    }
    coreEntries = messages
    self.model = model
    self.permission = permission
    refreshChat()
  }

  /// Nil: no Codex thread is paired with the session on screen.
  func setCodexTurns(_ turns: CodexTurns?) {
    guard turns != codexTurns else { return }
    codexTurns = turns
    refreshChat()
  }

  func setAutomations(_ projection: AutomationDrawerProjection?) {
    // Unchanged automations change nothing visible, whenever they were read: no drawer update, no window layout.
    guard projection?.automations != automationProjection?.automations else { return }
    let toggleBefore = Self.automationToggleState(automationProjection)
    automationProjection = projection
    let shown = drawAutomations()
    let hasRows = !(projection?.rows.isEmpty ?? true)
    if drawer == .automations && !hasRows { drawer = nil }
    if let id = selectedAutomationID {
      if let updated = shown?.detail(for: id) {
        agentTitle.stringValue = updated.row.label
        automationDetail.display(updated)
      } else {
        selectedAutomationID = nil
        automationDrawer.selectedID = nil
        automationDetail.display(nil)
        agentTitle.stringValue = "Side agents"
      }
    }
    // A closed drawer shows only its toggle: lay out the window only when the toggle's count or alerts change.
    if drawer != .automations && selectedAutomationID == nil
      && Self.automationToggleState(projection) == toggleBefore { return }
    arrange()
  }

  @discardableResult
  private func drawAutomations() -> AutomationDrawerProjection? {
    let shown = link == .live ? automationProjection : automationProjection?.lastReported(link.word)
    automationDrawer.update(projection: shown)
    if let detail = selectedAutomationID.flatMap({ shown?.detail(for: $0) }) { automationDetail.display(detail) }
    return shown
  }

  private static func automationToggleState(_ projection: AutomationDrawerProjection?) -> [Int] {
    let rows = projection?.rows ?? []
    return [rows.count, rows.filter(\.alert).count]
  }

  func setAutomations(jsonData: Data) throws {
    let parsed = try AutomationDrawerProjection.decode(from: jsonData)
    setAutomations(parsed)
  }

  @discardableResult
  func applyAutomationPayload(_ payload: Object) throws -> Bool {
    guard BridgePushCoordinator.hasAutomationPayload(payload) else { return false }
    let parsed = try BridgePushCoordinator.decodeAutomationProjection(from: payload)
    setAutomations(parsed)
    return true
  }

  func showAutomationRefusal(_ message: String) {
    automationDetail.showRefusal(message)
  }

  func openAutomationDetail(_ id: String) {
    guard let detail = automationProjection?.detail(for: id) else { return }
    if let oldSide = sideID, let route = current {
      sideDrafts[route, default: [:]][oldSide] = sideInput.stringValue
    }
    sideInput.abortEditing()
    if playbookPanel.isShown { playbookPanel.close() }
    sideID = nil
    stateExpanded = false
    portalsOpen = false
    selectedAutomationID = id
    automationDrawer.selectedID = id
    railPreference = true
    makeRailRoom()
    agentTitle.stringValue = detail.row.label
    automationDetail.display(detail)
    arrange()
  }

  func closeAutomationDetail() {
    selectedAutomationID = nil
    automationDrawer.selectedID = nil
    automationDetail.display(nil)
    railPreference = false
    agentTitle.stringValue = "Side agents"
    arrange()
  }

  func setManager(_ messages: [Message]) {
    managerEntries = messages
    refreshChat()
  }

  func accepted(_ message: String, response: String?) {
    if !toManager { coreEntries.append(Message(.user, message)) }
    if toManager {
      managerEntries.append(Message(.user, message))
      if let response { managerEntries.append(Message(.agent, response)) }
    }
    if input.stringValue == message { input.stringValue = "" }
    setSending(false)
    if window.isKeyWindow { window.makeFirstResponder(input) }
    refreshChat()
  }

  // Keep the actual draft recoverable until the runtime confirms its operation.
  private var pendingBubble: Message?

  func presentSubmission(_ text: String) {
    input.abortEditing()
    input.isHidden = true
    pendingBubble = Message(.user, text)
    setSending(true)
    refreshChat()
  }

  func setSending(_ value: Bool, error: String = "") {
    sending = value
    let completed = !value && pendingBubble != nil
    if completed {
      pendingBubble = nil
      input.isHidden = false
    }
    notice.stringValue = value ? (pendingBubble == nil ? "Sending…" : "") : (error.isEmpty ? restingNotice : error)
    notice.toolTip = error.isEmpty ? nil : error
    updateComposer()
    if completed {
      refreshChat()
      if !error.isEmpty && window.isKeyWindow {
        window.makeFirstResponder(input)
        input.currentEditor()?.selectedRange = NSRange(location: (input.stringValue as NSString).length, length: 0)
      }
    }
  }

  func setStarting() {
    setSending(true)
    notice.stringValue = "Starting…"
  }

  func setVoice(_ phase: Dictation.Phase, label: String) {
    recording = phase != .idle
    notice.stringValue = label.isEmpty ? restingNotice : label
    microphone.setAccessibilityLabel(recording ? "Finish dictation" : "Dictate")
    microphone.symbol(phase == .recording ? "stop.circle.fill" : "mic",
                      help: recording ? "Finish dictation" : "Dictate", size: 16,
                      tint: recording ? .systemRed : .labelColor)
    updateComposer()
  }

  func dictated(_ text: String) {
    if sideAudio && sideID != nil {
      sideInput.stringValue += (sideInput.stringValue.isEmpty ? "" : " ") + text
      updateComposer()
      if window.isKeyWindow && hasRail { window.makeFirstResponder(sideInput) }
      return
    }
    steeringDraftRevision &+= 1
    input.stringValue += (input.stringValue.isEmpty ? "" : " ") + text
    notice.stringValue = restingNotice
    updateComposer()
    if window.isKeyWindow { window.makeFirstResponder(input) }
  }

  // Only the Manager text crosses clients. Keep recipient, cursor and send attempts local.
  func managerDraftUnavailable() { notice.stringValue = "Manager draft unavailable" }
  func managerDraftHeld(_ hold: SpokenHold) { notice.stringValue = hold.label }

  func managerDraftRequest(for route: Destination, epoch: String) -> Object? {
    guard current == route, !recording, !sending,
      !toManager || (input.currentEditor() as? NSTextView)?.hasMarkedText() != true else { return nil }
    let text = toManager ? input.stringValue : managerDraft
    let shared = sharedManagerDrafts[route]
    if text == (shared?.text ?? "") { return ["epoch": epoch] }
    return ["epoch": epoch, "revision": shared?.revision ?? "", "text": text]
  }

  func receiveManagerDraft(_ reply: Object, for route: Destination, request: Object) {
    guard current == route, reply["run"] as? String == route.run,
      let text = reply["text"] as? String, let revision = reply["revision"] as? String,
      let conflict = reply["conflict"] as? Bool else { return }
    if conflict {
      if toManager { notice.stringValue = "Manager draft changed elsewhere · local draft kept" }
      return
    }
    let previous = sharedManagerDrafts[route]?.text ?? ""
    let expected = request["text"] as? String ?? previous
    let local = toManager ? input.stringValue : managerDraft
    // The runtime never had a draft, so nobody emptied this one. It is offered again.
    if revision.isEmpty, request["text"] == nil, !local.isEmpty { sharedManagerDrafts[route] = nil; return }
    guard local == expected || request["text"] != nil else { return }
    sharedManagerDrafts[route] = (revision, text)
    guard local == expected, !recording, !sending,
      !toManager || (input.currentEditor() as? NSTextView)?.hasMarkedText() != true else { return }
    managerDraft = text
    guard toManager, input.stringValue != text else { return }
    input.stringValue = text
    if let editor = input.currentEditor() {
      editor.string = text
      editor.selectedRange = NSRange(location: (text as NSString).length, length: 0)
    }
    updateComposer()
    arrange()
  }

  /// TEXT was sent in SESSION, from here or elsewhere. Every draft of the session with these words goes; others stay.
  func sent(_ text: String, in session: Destination) {
    if let kept = drafts[session] {
      let left = (SentWords.same(kept.0, text) ? "" : kept.0, SentWords.same(kept.1, text) ? "" : kept.1)
      drafts[session] = left.0.isEmpty && left.1.isEmpty ? nil : left
    }
    sideDrafts[session] = sideDrafts[session]?.filter { !SentWords.same($0.value, text) }
    guard current == session, !sending else { return }
    if SentWords.same(sideInput.stringValue, text) { sideInput.stringValue = "" }
    saveDraft()
    if SentWords.same(managerDraft, text) { managerDraft = "" }
    if SentWords.same(codingDraft, text) { codingDraft = "" }
    let shown = toManager ? managerDraft : codingDraft
    if input.stringValue != shown {
      input.stringValue = shown
      input.currentEditor()?.string = shown
    }
    updateComposer()
    arrange()
  }

  func addDrafts(to book: inout DraftBook) {
    func add(_ text: String, at place: String, _ field: DraftBook.Field) {
      if !text.isEmpty { book[.init(place: place, field: field)] = .init(text: text) }
    }
    let here = PerSession<Void>.place(current)
    var main = drafts.values, sides = sideDrafts.values
    main[here] = toManager ? (input.stringValue, codingDraft) : (managerDraft, input.stringValue)
    if let sideID { sides[here, default: [:]][sideID] = sideInput.stringValue }
    for (place, texts) in main {
      add(texts.0, at: place, .manager)
      add(texts.1, at: place, .core)
    }
    for (place, agents) in sides { for (id, text) in agents { add(text, at: place, .agent(id)) } }
    for (place, shared) in sharedManagerDrafts.values {
      book[.init(place: place, field: .agreed)] = .init(text: shared.text, revision: shared.revision)
    }
    for (panel, messages) in outbox.waiting {
      guard let last = messages.last else { continue }
      book[.init(place: panel.place, field: .unsettled(panel.agent))] =
        .init(text: last.text, turn: last.turn, operation: last.operation)
    }
  }

  /// The drafts of BOOK, behind whatever is already written here.
  func takeDrafts(_ book: DraftBook) {
    for slot in book.slots {
      guard let entry = book[slot] else { continue }
      switch slot.field {
      case .core: drafts[place: slot.place] = (drafts[place: slot.place]?.0 ?? "", entry.text)
      case .manager: drafts[place: slot.place] = (entry.text, drafts[place: slot.place]?.1 ?? "")
      case .agreed: sharedManagerDrafts[place: slot.place] = (entry.revision ?? "", entry.text)
      case .agent(let id): sideDrafts[place: slot.place] = (sideDrafts[place: slot.place] ?? [:]).merging([id: entry.text]) { $1 }
      case .unsettled(let id): outbox.resume(entry, in: .init(place: slot.place, agent: id))
      case .pill, .pillAgreed, .pillRoute, .seen: break
      }
    }
    saveDraft()
    if managerDraft.isEmpty && codingDraft.isEmpty, let kept = drafts.removeValue(forKey: current) {
      (managerDraft, codingDraft) = kept
      input.stringValue = toManager ? managerDraft : codingDraft
    }
    if let sideID, sideInput.stringValue.isEmpty { sideInput.stringValue = sideDrafts[current]?[sideID] ?? "" }
    updateComposer()
    arrange()
  }

  /// Another account is signed in.
  func dropDrafts() {
    input.abortEditing()
    sideInput.abortEditing()
    (managerDraft, codingDraft, input.stringValue, sideInput.stringValue) = ("", "", "", "")
    drafts.removeAll()
    sharedManagerDrafts.removeAll()
    sideDrafts.removeAll()
    outbox = AgentOutbox()
  }

  private func saveDraft() {
    if toManager { managerDraft = input.stringValue } else { codingDraft = input.stringValue }
  }

  func showChat(manager: Bool, worker: Int? = nil) {
    guard !recording && !sending else { return }
    if manager && sideID == "manager" { openSide(nil) }
    restorableEmbedded = nil
    embedded?.hideWarm()
    showCode = false
    saveDraft()
    input.abortEditing()
    expandedGroups.removeAll()
    checkpoints = []
    if toManager != manager {
      steeringDraftRevision &+= 1
      invalidateSettings()
    }
    toManager = manager
    renderUsage()
    taskWidth = 0
    displayedWorker = worker
    input.stringValue = manager ? managerDraft : codingDraft
    if manager { onManagerDraftChange() }
    notice.stringValue = restingNotice
    refresh()
    if window.isVisible {
      window.makeFirstResponder(input)
      input.currentEditor()?.selectedRange = NSRange(location: (input.stringValue as NSString).length, length: 0)
    }
  }

  /// Adds a panel's draft after the typed text of its session. Nothing is sent.
  func addToMessage(_ draft: String, session: Destination) -> MessagePlacement {
    guard current == session else { return .refused(.unavailable) }
    let manager = !coreThread
    let typed = toManager == manager ? input.stringValue : manager ? managerDraft : codingDraft
    guard let message = MessageDraft.adding(draft, to: typed, limit: ComposerField.maxDraftBytes)
    else { return .refused(.full) }
    // The chat hides a panel that covers it, so a draft that does not fit must refuse first.
    if composer.isHidden || toManager != manager { showChat(manager: manager) }
    return input.replaceText(message) ? .placed : .refused(.busy)
  }

  private func updateModelBar(_ role: String) {
    let settings = modelSettings[role.lowercased()]
    let managerOff = toManager && coreThread && managerAccess == .disabled
    let name = toManager ? (managerOff ? "" : (settings?["model"] ?? (coreThread ? "" : "inkling-2-mini"))) : model
    let display = WorkspaceType.modelName(name)
    let details = settings?["model"] == name ? settings : nil
    let speed = details?["speed"] ?? (name == "inkling-2-mini" ? "standard" : "default")
    // The runtime reports the effort it applies; "default" only when it reports none.
    let effort = details?["effective_effort"] ?? details?["effort"] ?? "default"
    // Until the runtime reports its mode the chip names none, so it never flips on attach.
    let policy = toManager ? "No tools" : permission.capitalized
    access.stringValue = policy
    shield.toolTip = policy.isEmpty ? "Permissions" : "Permissions · " + policy
    access.toolTip = shield.toolTip
    permissionButton.toolTip = shield.toolTip
    permissionButton.setAccessibilityLabel(shield.toolTip)
    shield.contentTintColor = policy.lowercased() == "yolo" ? .systemOrange : WorkspaceType.muted
    plus.toolTip = "Role · " + role
    // Only a Manager that is off is Unavailable; a view whose model has not arrived yet
    // (attach, restore, a thread just opened) is still loading, not unavailable.
    let title = display.isEmpty
      ? (current == nil ? "Default model" : (managerOff ? "Unavailable" : "Loading"))
      : display
    let text = NSMutableAttributedString(string: " " + title, attributes: [
      .font: WorkspaceType.reading(13), .foregroundColor: WorkspaceType.body])
    // An effort nobody reported is not worth a word next to the model.
    if !display.isEmpty && effort != "default" {
      text.append(NSAttributedString(string: " " + effort.capitalized, attributes: [
        .font: NSFont.systemFont(ofSize: 13), .foregroundColor: WorkspaceType.muted]))
    }
    // A subscription spends the person's own allowance, so its name stands beside the model.
    let account = toManager ? nil : coreProvider.flatMap(UsageProvider.init)?.auth
    if !display.isEmpty, account == .chatgpt {
      text.append(NSAttributedString(string: " · " + AuthProviderKind.chatgpt.displayName, attributes: [
        .font: NSFont.systemFont(ofSize: 13), .foregroundColor: WorkspaceType.muted]))
    }
    modelLabel.attributedTitle = text
    let fast = ["fast", "ultrafast"].contains(speed)
    modelLabel.image = NSImage(systemSymbolName: fast ? "bolt.fill" : "speedometer",
                               accessibilityDescription: speed.capitalized)?
      .withSymbolConfiguration(.init(pointSize: 12, weight: .medium))
    modelLabel.toolTip = ([title] + (account.map { ["Account · " + $0.displayName] } ?? [])
                          + ["Speed · " + speed.capitalized, "Effort · " + effort.capitalized]
                          + (policy.isEmpty ? [] : ["Permissions · " + policy])).joined(separator: "\n")
    modelLabel.setAccessibilityLabel(modelLabel.toolTip)
  }

  private func refreshChat() {
    var messages = toManager ? managerEntries : coreEntries
    header.stringValue = recent.first(where: { $0.destination == current })?.title ?? "New thread"
    if let id = displayedWorker, let worker = workers.first(where: { $0.number == id }) {
      messages = [Message(.user, worker.task), Message(.activity, worker.activity)]
      if let text = worker.answer ?? worker.preview { messages.append(Message(.agent, text)) }
      header.stringValue = worker.name
    } else if toManager && current != nil {
      header.stringValue = "Manager"
    }
    if displayedWorker == nil, !(coreThread && toManager) { messages += codexTurns?.messages ?? [] }
    if let pendingBubble {
      messages.append(pendingBubble)
      messages.append(Message(.activity, "Sending…"))
    }
    let role = toManager ? "Manager" : "Core"
    updateModelBar(role)
    input.placeholderString = toManager ? "Message Manager…" : (messages.isEmpty ? "Message Core…" : "Ask a follow-up…")
    input.setAccessibilityLabel("Message " + role)
    if !recording {
      microphone.setAccessibilityLabel("Dictate to " + role)
      microphone.toolTip = "Dictate to " + role
    }
    submit.setAccessibilityLabel("Send to " + role)
    submit.toolTip = "Send to " + role
    line.stringValue = failure ?? (current == nil ? activeNotebookWorkspace.map { URL(fileURLWithPath: $0).lastPathComponent } ?? "" : "")
    if coreTurn != nil, !toManager, displayedWorker == nil,
       let last = messages.last, last.role == .agent, last.text.utf8.count < 5,
       entries.last == Message(.activity, "Working") {
      // Avoid replacing progress with a lone initial token. Final frames always win.
      messages[messages.count - 1] = Message(.activity, "Working")
    }
    let tailOnly = Self.extendsOnlyLastMessage(from: entries, to: messages)
    let chatUnchanged = entries == messages
    if entries != messages {
      entries = messages
      displayedWidth = 0
    }
    updateComposer()
    // A streamed chunk re-measures only the last reply; layoutMessages resumes from its group.
    let key = chatArrangeKey
    if tailOnly && key == arrangedChat && !scroll.isHidden && !stage.isHidden {
      layoutMessages()
      updateJump()
      return
    }
    // A subagent change that keeps the tray's height lays out the tray alone, not the window.
    // An open rail shows the side agent's state, which only arrange() refreshes.
    if (tailOnly || chatUnchanged) && Self.differsOnlyInRoster(arrangedChat, key) && !hasRail
        && !scroll.isHidden && !stage.isHidden && layoutTrayAlone() {
      arrangedChat = key
      if tailOnly { layoutMessages() }
      updateJump()
      return
    }
    arrange()
  }

  private static func differsOnlyInRoster(_ arranged: ChatArrangeKey?, _ key: ChatArrangeKey) -> Bool {
    guard var before = arranged, before.roster != key.roster else { return false }
    before.roster = key.roster
    return before == key
  }

  /// The inputs and result of the tray's last layout inside arrange().
  private struct TrayLayout: Equatable {
    var width: CGFloat, center: CGFloat, height: CGFloat, visible: Bool, used: CGFloat
  }
  private var arrangedTray: TrayLayout?

  /// Lays out the tray with the window's last measurements. Returns false when the tray's height changed,
  /// so the caller lays out the whole window.
  private func layoutTrayAlone() -> Bool {
    guard let last = arrangedTray else { return false }
    let used = layoutTasks(width: last.width, center: last.center, height: last.height, visible: last.visible)
    return used == last.used
  }

  /// What the window layout reads from a chat refresh. A chunk that leaves it unchanged skips arrange().
  private struct ChatArrangeKey: Equatable {
    var size: CGSize, model: CGFloat, access: CGFloat, placeholder: String?, inputHidden: Bool
    var link: SessionLink, sending: Bool, notice: String, draft: CGFloat, roster: Int
  }
  private var arrangedChat: ChatArrangeKey?
  /// Counts roster changes, so a streamed chunk that arrives with a subagent change still lays out the tray.
  private var rosterRevision = 0

  private var chatArrangeKey: ChatArrangeKey {
    ChatArrangeKey(size: root.bounds.size, model: modelLabel.intrinsicContentSize.width, access: access.intrinsicContentSize.width,
                   placeholder: input.placeholderString, inputHidden: input.isHidden, link: link,
                   sending: sending, notice: notice.stringValue, draft: arrangedDrafts.main,
                   roster: rosterRevision)
  }

  static func extendsOnlyLastMessage(from old: [Message], to new: [Message]) -> Bool {
    guard let before = old.last, let after = new.last, old.count == new.count,
          before.role == after.role, before != after else { return false }
    return old.dropLast() == new.dropLast()
  }

  // Color only bounded, inert source text. Preserve the exact string for copying.
  private static let tokens = try? NSRegularExpression(
    pattern: #""(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|(?:#|//)[^\n]*|\b(?:func|let|var|return|if|else|for|in|while|def|import|from|class|const|function|async|await|try|catch|raise|print|true|false|True|False|None|null)\b|\b\d+(?:\.\d+)?\b"#)

  private func codeText(_ body: String, language: String, compact: Bool,
                        style: NSParagraphStyle) -> NSAttributedString {
    let result = NSMutableAttributedString(string: body, attributes: [
      .font: NSFont.monospacedSystemFont(ofSize: compact ? 12 : 13, weight: .regular),
      .foregroundColor: NSColor.labelColor, .paragraphStyle: style])
    guard result.length <= 24000,
          ["python", "py", "js", "javascript", "ts", "typescript", "swift", "json"].contains(language.lowercased())
    else { return result }
    let dark = window.effectiveAppearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
    let range = NSRange(location: 0, length: result.length)
    for match in Self.tokens?.matches(in: body, range: range) ?? [] {
      let first = (body as NSString).character(at: match.range.location)
      let color: NSColor
      switch first {
      case 35, 47: color = WorkspaceType.muted
      case 34, 39: color = dark ? .systemMint : NSColor(srgbRed: 0.04, green: 0.41, blue: 0.33, alpha: 1)
      case 48...57: color = dark ? .systemOrange : NSColor(srgbRed: 0.62, green: 0.28, blue: 0.06, alpha: 1)
      default: color = dark ? .systemPurple : NSColor(srgbRed: 0.42, green: 0.22, blue: 0.67, alpha: 1)
      }
      result.addAttribute(.foregroundColor, value: color, range: match.range)
    }
    return result
  }

  // An incomplete table stays selectable source. Code fences never enter
  // the parser. Limit the number of live views in a streaming reply.
  private static func tableCells(_ line: String) -> [String]? {
    let text = line.trimmingCharacters(in: .whitespaces)
    guard text.count >= 3, text.hasPrefix("|"), text.hasSuffix("|"),
          !text.contains("\\|") else { return nil }
    let cells = text.dropFirst().dropLast().split(separator: "|", omittingEmptySubsequences: false)
    guard (2...8).contains(cells.count) else { return nil }
    return cells.map { $0.trimmingCharacters(in: .whitespaces) }
  }

  private static func tableRule(_ rule: [String], columns: Int) -> Bool {
    rule.count == columns && rule.allSatisfy { cell in
      let dashes = cell.trimmingCharacters(in: CharacterSet(charactersIn: ":"))
      return dashes.count >= 3 && dashes.allSatisfy { $0 == "-" }
    }
  }

  // Use the lead sentence or a single row. Never flatten a table into a run of delimiters.
  static func agentPreview(_ source: String) -> String {
    let lines = String(source.prefix(640)).components(separatedBy: "\n")
    var prose = [String]()
    for (index, line) in lines.enumerated() {
      if line.hasPrefix("```") || line.hasPrefix("~~~") {
        if prose.isEmpty && index + 1 < lines.count { return lines[index + 1] }
        break
      }
      if let header = tableCells(line), index + 1 < lines.count,
         let rule = tableCells(lines[index + 1]), tableRule(rule, columns: header.count) {
        if prose.isEmpty {
          let first = index + 2 < lines.count ? tableCells(lines[index + 2]) : nil
          let cells = first?.count == header.count ? first ?? header : header
          prose.append(cells.joined(separator: " · "))
        }
        break
      }
      if !line.trimmingCharacters(in: .whitespaces).isEmpty { prose.append(line) }
    }
    let body = FormulaText.source(of: ConversationCard.replyText(prose.joined(separator: "\n"), compact: true))
    return String(body.split(whereSeparator: { $0.isWhitespace }).joined(separator: " ").prefix(320))
  }

  private func layoutTable(_ rows: [[String]], formulas: FormulaText, in transcript: WorkspaceCanvas, x: CGFloat,
                           y: CGFloat, width: CGFloat) -> CGFloat {
    let compact = transcript === sideTranscript
    let fontSize: CGFloat = compact ? 12 : 13
    let figures = rows[0].indices.map { col in col > 0 && rows.dropFirst().allSatisfy { ConversationTable.isFigure($0[col]) } }
    let cells = rows.enumerated().map { index, row in
      row.enumerated().map { col, text in
        let content = NSMutableAttributedString(attributedString: ConversationCard.replyText(
          text, compact: compact, workspace: current?.workspace ?? "", formulas: formulas,
          ink: index == 0 ? WorkspaceType.muted : WorkspaceType.body, formulaSize: fontSize))
        let font: NSFont = index == 0 ? .systemFont(ofSize: fontSize, weight: .medium)
          : .monospacedDigitSystemFont(ofSize: fontSize, weight: WorkspaceType.readingWeight)
        let style = NSMutableParagraphStyle()
        style.alignment = figures[col] ? .right : .left
        style.lineBreakMode = .byWordWrapping
        content.addAttributes([
          .font: font, .foregroundColor: index == 0 ? WorkspaceType.muted : WorkspaceType.body,
          .paragraphStyle: style,
        ], range: NSRange(location: 0, length: content.length))
        return content as NSAttributedString
      }
    }
    let table = ConversationTable(cells, padding: compact ? 4 : 8, width: width)
    table.setFrameOrigin(NSPoint(x: x, y: y))
    transcript.addSubview(table)
    return table.frame.maxY + 17
  }

  /// A formula much wider than the text scrolls in its own box, as a wide table does.
  private func layoutWide(_ picture: FormulaPicture, _ formula: Formula, in transcript: WorkspaceCanvas, x: CGFloat,
                          y: CGFloat, width: CGFloat) -> CGFloat {
    let field = ReplyField(labelWithString: "")
    field.isSelectable = true
    field.allowsEditingTextAttributes = true
    field.attributedStringValue = NSAttributedString(attachment: FormulaAttachment(formula, picture: picture, ink: WorkspaceType.body, scale: 1))
    field.setFrameSize(field.fittingSize)
    let scroller = NSScrollView(frame: NSRect(x: x, y: y, width: width, height: field.frame.height + 15))
    scroller.drawsBackground = false
    scroller.hasHorizontalScroller = true
    scroller.autohidesScrollers = true
    scroller.documentView = field
    transcript.addSubview(scroller)
    return scroller.frame.maxY + 8
  }

  private func layoutReply(_ source: String, arriving: Bool, in transcript: WorkspaceCanvas, x: CGFloat, y: CGFloat, width: CGFloat) -> CGFloat {
    let compact = transcript === sideTranscript
    let read = FormulaReader.shared.read(source, arriving: arriving)
    if read.holdsEnd { heldEnds.insert(compact ? .side : .conversation) }
    func wide(_ formula: Formula) -> FormulaPicture? {
      FormulaPictures.shared.picture(formula).flatMap { $0.size.width * FormulaAttachment.smallest > width ? $0 : nil }
    }
    var top = y
    var language: String?
    var lines = [String]()
    func flush() {
      let joined = lines.joined(separator: "\n").trimmingCharacters(in: .newlines)
      lines.removeAll(keepingCapacity: true)
      guard !joined.isEmpty else { return }
      let body = language == nil ? joined : read.written(joined)
      let labelView = ReplyField(wrappingLabelWithString: "")
      labelView.isSelectable = true
      let inset: CGFloat = language == nil ? 0 : 15
      let measure = width - inset * 2
      labelView.textColor = WorkspaceType.body
      if let language {
        let style = NSMutableParagraphStyle()
        style.lineSpacing = 4
        style.lineBreakMode = .byCharWrapping
        labelView.attributedStringValue = codeText(body, language: language, compact: compact, style: style)
      } else {
        labelView.allowsEditingTextAttributes = true
        labelView.attributedStringValue = ConversationCard.replyText(
          body, compact: compact, workspace: current?.workspace ?? "", formulas: read)
      }
      let size = labelView.cell!.cellSize(forBounds: NSRect(x: 0, y: 0, width: measure, height: 100000))
      let h = ceil(size.height) + 4
      if let language {
        let block = WorkspaceCanvas()
        block.wantsLayer = true
        block.layer?.cornerRadius = 14
        block.fill = NSColor.labelColor.withAlphaComponent(0.04)
        block.frame = NSRect(x: x, y: top, width: width, height: h + 54)
        let title = ["python": "Python", "js": "JavaScript", "javascript": "JavaScript",
                     "typescript": "TypeScript", "json": "JSON", "swift": "Swift"][language.lowercased()]
        let name = label(language.isEmpty ? "Code" : title ?? String(language.prefix(24)), secondary: true)
        name.font = .systemFont(ofSize: 12, weight: .medium)
        name.frame = NSRect(x: inset, y: 11, width: measure - 36, height: 18)
        let copy = Button("Copy code") {
          NSPasteboard.general.clearContents()
          NSPasteboard.general.setString(body, forType: .string)
        }
        copy.symbol("doc.on.doc", help: "Copy code", size: 13)
        copy.frame = NSRect(x: width - 41, y: 4, width: 32, height: 30)
        labelView.frame = NSRect(x: inset, y: 39, width: measure, height: h)
        for view in [name, copy, labelView] as [NSView] { block.addSubview(view) }
        transcript.addSubview(block)
        top += block.frame.height + 18
      } else {
        labelView.frame = NSRect(x: x, y: top, width: width, height: h)
        transcript.addSubview(labelView)
        top += h + 16
      }
    }
    var fences = 0
    let parts = read.lines { $0.display || wide($0) != nil }
    var next = 0
    var remainingCells = 160
    while next < parts.count {
      let line = parts[next]
      next += 1
      if language == nil, fences < 32, next < parts.count, remainingCells > 0,
         let header = Self.tableCells(line), let rule = Self.tableCells(parts[next]),
         Self.tableRule(rule, columns: header.count) {
        var rows = [header]
        var end = next + 1
        while end < parts.count, rows.count * header.count <= remainingCells,
              let cells = Self.tableCells(parts[end]), cells.count == header.count {
          rows.append(cells)
          end += 1
        }
        if rows.count > 1 && rows.count * header.count <= remainingCells {
          remainingCells -= rows.count * header.count
          flush()
          top = layoutTable(rows, formulas: read, in: transcript, x: x, y: top, width: width)
          next = end
          continue
        }
      }
      if language == nil, let formula = read.only(in: line), let picture = wide(formula) {
        flush()
        top = layoutWide(picture, formula, in: transcript, x: x, y: top, width: width)
      } else if line.hasPrefix("```") && fences < 32 {
        flush()
        language = language == nil ? String(line.dropFirst(3)) : nil
        fences += 1
      } else { lines.append(line) }
    }
    flush()
    return top + 9
  }

  // Retain selectable history while the last response grows.
  private var rendered = [Message]()
  /// The transcripts whose last reply ends before a formula that has not closed yet.
  private var heldEnds = Set<FormulaPictures.Waiter>()

  /// The reply that is still arriving, if the running turn has begun one.
  private func arrivingReply(_ entries: [Message], side: Bool) -> Int? {
    let running: Bool
    if side { running = nodes.first { $0.id == sideID }?.running == true }
    else { running = toManager || displayedWorker != nil ? activeConversation : coreTurn != nil }
    guard running, let last = entries.lastIndex(where: { $0.role == .agent || $0.role == .user }) else { return nil }
    return entries[last].role == .agent ? last : nil
  }

  /// False while a formula in ENTRIES is being typeset. What is on screen stays until then, so a
  /// formula never shows as source first and the text below it never moves.
  private func formulasReady(_ entries: [Message], side: Bool, width: CGFloat) -> Bool {
    let arriving = arrivingReply(entries, side: side)
    let kept = side || checkpointWidth != width ? 0 : zip(rendered, entries).prefix(while: { $0 == $1 }).count
    let formulas = entries.indices.dropFirst(max(0, kept - 1)).flatMap { index in
      [.agent, .notice, .handoff].contains(entries[index].role) ? FormulaReader.shared.read(entries[index].text, arriving: index == arriving).formulas : []
    }
    return FormulaPictures.shared.ready(formulas, for: side ? .side : .conversation) { [weak self] in
      guard let self else { return }
      if side { sideWidth = 0; renderSide() } else { displayedWidth = 0; layoutMessages(); updateJump() }
    }
  }

  /// Shows the end that was held back once the turn that wrote it is over.
  private func releaseHeldEnds() {
    if heldEnds.contains(.conversation), arrivingReply(entries, side: false) == nil {
      displayedWidth = 0
      checkpoints = []
      layoutMessages()
    }
    if heldEnds.contains(.side), arrivingReply(sideRendered, side: true) == nil {
      sideWidth = 0
      renderSide()
    }
  }
  /// Where each transcript group started at `checkpointWidth`: entry index, y and subview count.
  /// A frame that changes only later entries resumes from the group before the first change.
  private struct Checkpoint { var index: Int, y: CGFloat, views: Int }
  private var checkpoints = [Checkpoint]()
  private var checkpointWidth: CGFloat = 0

  private func resumePoint(width: CGFloat) -> Checkpoint? {
    guard checkpointWidth == width else { return nil }
    let changed = zip(rendered, entries).prefix(while: { $0 == $1 }).count
    // An activity row can join the group before it, and that group may lose its last-row spinner.
    let standalone = changed < min(rendered.count, entries.count)
      && rendered[changed].role != .activity && entries[changed].role != .activity
    let from = standalone ? changed : changed - 1
    guard from >= 0 else { return nil }
    return checkpoints.last { $0.index <= from }
  }

  // Keep the start of a short prompt visible. Reserve half the viewport for the
  // reply when the prompt alone would otherwise push it out of view.
  static func turnAnchor(prompt: NSRect, viewport: CGFloat) -> CGFloat {
    max(0, prompt.minY - 16, prompt.maxY - viewport / 2)
  }

  private func layoutMessages(side: Bool = false) {
    let scroll = side ? history : self.scroll
    let transcript = side ? sideTranscript : self.transcript
    let entries = side ? sideEntries : self.entries
    let previous = side ? sideRendered : rendered
    let width = scroll.contentSize.width
    guard width > 100, !side && displayedWidth == width || formulasReady(entries, side: side, width: width) else { return }
    let arriving = arrivingReply(entries, side: side)
    let following = transcript.frame.height - scroll.contentView.bounds.maxY < (side ? 12 : 40)
    if side {
      sideWidth = width
      sideRendered = entries
    } else {
      if displayedWidth == width { return }
      displayedWidth = width
    }
    heldEnds.remove(side ? .side : .conversation)
    let measure = side ? width - 20 : min(748, width - 62)
    let x = floor((width - measure) / 2)
    var y: CGFloat = 20
    var index = 0
    if !side, let resume = resumePoint(width: width) {
      transcript.subviews.dropFirst(resume.views).forEach { $0.removeFromSuperview() }
      y = resume.y
      index = resume.index
      checkpoints.removeAll { $0.index >= resume.index }
    } else {
      transcript.subviews.forEach { $0.removeFromSuperview() }
      if !side { checkpoints = [] }
    }
    if !side {
      rendered = entries
      checkpointWidth = width
    }
    while index < entries.count {
      if !side { checkpoints.append(Checkpoint(index: index, y: y, views: transcript.subviews.count)) }
      let entry = entries[index]
      let start = index
      index += 1
      let end = entry.end
      // The end of a turn stands on its own row, so a group of steps never folds its cause away.
      if entry.role == .activity && end == nil {
        while index < entries.count && entries[index].role == .activity && entries[index].end == nil &&
          entries[index - 1].detail == nil && entries[index].detail == nil { index += 1 }
        if !side && index - start > 1 {
          let expanded = expandedGroups.contains(start)
          let title = "\(index - start) steps  ·  " + entries[index - 1].text
          let disclosure = WorkspaceRow(title, icon: expanded ? "chevron.down" : "chevron.right",
                                        selected: false, detail: nil) { [weak self] in
            guard let self else { return }
            if expanded { self.expandedGroups.remove(start) } else { self.expandedGroups.insert(start) }
            self.checkpoints = []
            self.displayedWidth = 0
            self.layoutMessages()
          }
          disclosure.styleActivity()
          disclosure.frame = NSRect(x: x - 7, y: y, width: measure, height: 33)
          transcript.addSubview(disclosure)
          y += 41
          if !expanded { continue }
        }
      }
      var textValue = entries[start..<index].map(\.text).joined(separator: "\n")
      // The mark of a turn that ended badly, its color, and the words that take the color.
      var fault: (symbol: String, tone: StateTone, words: String)?
      if case .failed(let cause) = end {
        textValue = "Failed · " + cause
        fault = (AgentState.failed("").symbol, .err, "Failed")
      } else if end == .notSent {
        fault = (AgentIncident.Kind.blocked.symbol, .warn, textValue.components(separatedBy: ": ")[0])
      }
      let mine = entry.role == .user
      let quiet = entry.role == .activity || entry.role == .handoff || entry.role == .notice
      if entry.role == .agent {
        if let model = entry.model {
          let tag = label(WorkspaceType.modelName(model), secondary: true)
          tag.font = .systemFont(ofSize: 11)
          tag.textColor = WorkspaceType.muted
          tag.frame = NSRect(x: x, y: y, width: measure, height: 16)
          transcript.addSubview(tag)
          y += 20
        }
        y = layoutReply(textValue, arriving: start == arriving, in: transcript, x: x, y: y, width: measure)
        continue
      }
      let waiting = quiet && (textValue == "Sending…" || textValue == "Working")
      // An agent's alert or request may hold formulas. What the person wrote and what a tool did stay as they are.
      let read = entry.role == .notice || entry.role == .handoff ? FormulaReader.shared.read(textValue) : .plain(textValue)
      let text = ReplyField(wrappingLabelWithString: textValue == "Sending…" ? "Sending" : read.lines(standing: \.display).joined(separator: "\n"))
      if let detail = entry.detail {
        text.toolTip = detail
        text.setAccessibilityHelp(detail)
      }
      let style = NSMutableParagraphStyle()
      style.lineSpacing = quiet ? 2 : 4
      text.attributedStringValue = NSAttributedString(string: text.stringValue, attributes: [
        .font: WorkspaceType.reading(quiet ? 13 : 14), .kern: 0.1, .paragraphStyle: style
      ])
      text.textColor = quiet ? WorkspaceType.muted : WorkspaceType.body
      if quiet {
        // `code` reads as code, as in the terminal and in replies; the marks never show.
        text.attributedStringValue = Self.inlineCode(text.attributedStringValue, size: 12)
      }
      if let label = entry.heading {
        let styled = NSMutableAttributedString(attributedString: text.attributedStringValue)
        styled.addAttribute(.foregroundColor, value: WorkspaceType.muted, range: NSRange(location: 0, length: styled.length))
        styled.addAttribute(.font, value: NSFont.systemFont(ofSize: 12, weight: .medium),
                            range: NSRange(location: 0, length: (label as NSString).length))
        text.attributedStringValue = entry.marked(styled)
      }
      if !read.formulas.isEmpty {
        let styled = NSMutableAttributedString(attributedString: text.attributedStringValue)
        read.drawn(styled, size: 13, ink: WorkspaceType.muted)
        text.allowsEditingTextAttributes = true
        text.attributedStringValue = styled
      }
      if let fault {
        let styled = NSMutableAttributedString(attributedString: text.attributedStringValue)
        styled.addAttribute(.foregroundColor, value: WorkspaceType.body, range: NSRange(location: 0, length: styled.length))
        styled.addAttributes([.foregroundColor: fault.tone.color, .font: NSFont.systemFont(ofSize: 13, weight: .medium)],
                             range: NSRange(location: 0, length: (fault.words as NSString).length))
        text.attributedStringValue = styled
      }
      text.isSelectable = true
      text.lineBreakMode = .byWordWrapping
      let offersEdit = !side && end != nil && index == entries.count
      let editWidth = offersEdit ? ceil(restore.intrinsicContentSize.width) : 0
      let limit = mine ? measure * (side ? 0.94 : 0.82) - 30 : measure - (quiet ? 24 : 0) - (offersEdit ? editWidth + 12 : 0)
      let size = text.cell!.cellSize(forBounds: NSRect(x: 0, y: 0, width: limit, height: 100000))
      let w = min(limit, ceil(size.width) + 3), h = ceil(size.height) + 4
      if mine {
        let bubble = WorkspaceCanvas()
        bubble.wantsLayer = true
        bubble.layer?.cornerRadius = 20
        bubble.fill = NSColor.labelColor.withAlphaComponent(0.046)
        bubble.frame = NSRect(x: x + measure - w - 29, y: y, width: w + 29, height: h + 18)
        text.frame = NSRect(x: 14, y: 11, width: w, height: h)
        if side { sidePrompt = bubble.frame } else { corePrompt = bubble.frame }
        bubble.addSubview(text)
        transcript.addSubview(bubble)
        if index > previous.count, !previous.isEmpty, previous == Array(entries.prefix(previous.count)) {
          appear(bubble)
        }
        y += h + (side ? 40 : 53)
        if let sent = entry.sent {
          let word = label(sent.label, secondary: true)
          word.font = .systemFont(ofSize: 12)
          word.textColor = sent.status.tone.color
          word.alignment = .right
          word.frame = NSRect(x: x, y: bubble.frame.maxY + 4, width: measure - 4, height: 17)
          transcript.addSubview(word)
          y += 14
        }
      } else {
        if waiting && index == entries.count {
          let progress = BusyMark()
          progress.setFrameOrigin(NSPoint(x: x + 1, y: y + 2))
          transcript.addSubview(progress)
        } else if quiet {
          let icon = NSImageView()
          let symbol = entry.role == .notice ? entry.symbol : entry.role == .handoff ? "bubble.left.and.bubble.right" :
            fault?.symbol ?? (textValue == "No reply" ? "bubble.left" : (waiting ? "ellipsis" : "terminal"))
          icon.image = NSImage(systemSymbolName: symbol, accessibilityDescription: nil)
          icon.contentTintColor = fault?.tone.color ?? WorkspaceType.muted
          icon.frame = NSRect(x: x, y: y + 1, width: 16, height: 16)
          transcript.addSubview(icon)
        }
        text.frame = NSRect(x: x + (quiet ? 24 : 0), y: y, width: limit, height: h)
        transcript.addSubview(text)
        if textValue == "Working", index == entries.count {
          let clock = ElapsedLabel(since: workingStart(side: side))
          clock.stand(on: y + text.firstBaselineOffsetFromTop, x: text.frame.minX + w - 4, width: 120)
          transcript.addSubview(clock)
          if side { sideClock = clock } else { workingClock = clock }
        }
        if offersEdit { restore.frame = NSRect(x: text.frame.minX + w + 12, y: y - 3, width: editWidth, height: 24) }
        y += h + (quiet ? 14 : 26)
      }
    }
    // Last, so that the counts of the checkpoints hold. `placeComposerActions` says when it shows.
    if !side { transcript.addSubview(restore) }
    // The composer already reserves a gap after the last paragraph.
    if entries.last?.role == .agent { y = max(0, y - 22) }
    transcript.frame = NSRect(x: 0, y: 0, width: width, height: y)
    // Follow a new turn until its prompt reaches the top. Leave the answer readable.
    let bottom = max(0, y - scroll.contentSize.height)
    let turnStart = Self.turnAnchor(prompt: side ? sidePrompt : corePrompt, viewport: scroll.contentSize.height)
    let newPrompt = entries.count > previous.count && entries.dropFirst(previous.count).contains { $0.role == .user }
    if following || newPrompt || previous.isEmpty {
      let anchor = entries.contains { $0.role == .user } ? turnStart : bottom
      let target = bottom - anchor <= 12 ? bottom : anchor
      scroll.contentView.scroll(to: NSPoint(x: 0, y: min(bottom, target)))
    }
    scroll.reflectScrolledClipView(scroll.contentView)
    if previous.isEmpty && !entries.isEmpty { appear(scroll) }
  }

  private func refresh() {
    project.stringValue = ""
    line.stringValue = failure ?? (current == nil ? activeNotebookWorkspace.map { URL(fileURLWithPath: $0).lastPathComponent } ?? "" : "")
    buildMenu()
    buildRoster()
    refreshChat()
  }

  /// Everything the sidebar rows show. An update frame that leaves it unchanged keeps the existing rows,
  /// so a clicked row survives and accessibility clients can confirm the click.
  private struct MenuModel: Equatable {
    var width: CGFloat, toManager: Bool, portalsOpen: Bool, research: ResearchSurfaceKind?
    var researchEntries: [ResearchEntryKind], researchCollapsed: Bool
    var current: Destination?, recent: [Item], creationTimes: [Destination: Date]
    var needsInput: Bool, busy: Bool, allowsPins: Bool, pins: [Destination], query: String
    var chips: [PanelChipItem], unseenFailures: Set<String>, embedded: String?
  }
  private var builtMenu: MenuModel?
  /// Each built row restyles itself from a new model when only the selection or the active row's state changed.
  private var menuRowUpdates = [(MenuModel) -> Void]()

  /// The model with selection and the active row's state cleared. Equal keys mean the same rows in the same order.
  private func menuLayoutKey(_ model: MenuModel) -> MenuModel {
    var key = model
    key.toManager = false; key.portalsOpen = false; key.research = nil
    key.needsInput = false; key.busy = false; key.embedded = nil
    // The current blank private thread is listed only while it is current.
    key.current = model.current.flatMap { current in
      model.recent.first { $0.destination == current }.map(isBlankPrivate) == true ? current : nil
    }
    return key
  }

  private func isBlankPrivate(_ item: Item) -> Bool {
    item.title == "New thread" && item.destination.run.hasPrefix("code-")
      && URL(fileURLWithPath: item.destination.workspace).lastPathComponent == item.destination.run
  }

  private static let menuStatusID = NSUserInterfaceItemIdentifier("menu.thread.status")

  /// The active thread row shows "Needs input" or a spinner; other rows show nothing.
  private func decorateThread(_ view: WorkspaceRow, active: Bool, model: MenuModel, width: CGFloat) {
    view.subviews.filter { $0.identifier == Self.menuStatusID }.forEach { $0.removeFromSuperview() }
    view.trailingInset = 4
    if active && model.needsInput {
      let status = StateBadge(.needsYou)
      status.identifier = Self.menuStatusID
      status.frame = NSRect(x: width - 94, y: 0, width: 92, height: view.bounds.height)
      status.stand(on: view.baseline)
      view.trailingInset += 94
      view.addSubview(status)
    } else if active && model.busy {
      let busy = BusyMark()
      busy.setFrameOrigin(NSPoint(x: width - 22, y: 10))
      busy.identifier = Self.menuStatusID
      view.trailingInset += 23
      view.addSubview(busy)
    }
    view.needsLayout = true
  }

  private var menuModel: MenuModel {
    MenuModel(width: sidebarWidth, toManager: toManager, portalsOpen: portalsOpen, research: activeResearchSurface,
              researchEntries: researchState.visibleEntries(hostMode: researchHostMode), researchCollapsed: researchState.collapsed,
              current: current, recent: recent, creationTimes: creationTimes,
              needsInput: approval != nil, busy: hasBusyTurnOrWorker,
              allowsPins: allowsPins, pins: pins, query: search.stringValue,
              chips: chips, unseenFailures: unseenPanelFailures, embedded: embedded?.panelId)
  }

  private func buildMenu() {
    let model = menuModel
    guard model != builtMenu else { return }
    if let built = builtMenu, menuLayoutKey(built) == menuLayoutKey(model) {
      builtMenu = model
      menuRowUpdates.forEach { $0(model) }
      return
    }
    builtMenu = model
    menuRowUpdates.removeAll(keepingCapacity: true)
    let old = sidebar.contentView.bounds.origin
    menu.subviews.forEach { $0.removeFromSuperview() }
    brand.frame = NSRect(x: 16, y: 57, width: 194, height: 26)
    var y: CGFloat = 8
    orderedThreads.removeAll(keepingCapacity: true)
    let width = sidebarWidth - 18
    func heading(_ text: String) {
      y += 16
      let field = label(text, secondary: true)
      field.font = .systemFont(ofSize: 13)
      field.textColor = WorkspaceType.muted
      field.frame = NSRect(x: 16, y: y, width: width - 12, height: 17)
      menu.addSubview(field)
      y += 25
    }
    @discardableResult
    func row(_ title: String, _ symbol: String, selectedWhen: @escaping (MenuModel) -> Bool = { _ in false },
             detail: String? = nil, action: @escaping () -> Void) -> WorkspaceRow {
      let item = WorkspaceRow(title, icon: symbol, selected: selectedWhen(model), detail: detail, action: action)
      item.frame = NSRect(x: 10, y: y, width: width, height: 33)
      menu.addSubview(item)
      menuRowUpdates.append { [weak item] next in item?.setSelected(selectedWhen(next)) }
      y += 35
      return item
    }
    row("New thread", "square.and.pencil") { [weak self] in self?.onNewThread() }
    row("Attach session", "link") { [weak self] in self?.onAttach() }
    row("Manager", "waveform", selectedWhen: { $0.toManager && $0.research == nil && !$0.portalsOpen }) { [weak self] in
      self?.showChat(manager: true)
    }
    row("Portals", "square.grid.2x2", selectedWhen: { $0.portalsOpen }) { [weak self] in
      self?.openPortals()
    }
    let researchEntries = researchState.visibleEntries(hostMode: researchHostMode)
    if !researchEntries.isEmpty {
      let chevron = researchState.collapsed ? "chevron.right" : "chevron.down"
      row("Research", chevron) { [weak self] in
        guard let self else { return }
        self.researchState.collapsed.toggle()
        self.buildMenu()
      }
      if !researchState.collapsed {
        for entry in researchEntries {
          let surface: ResearchSurfaceKind?
          switch entry {
          case .forge: surface = .forge
          case .rhodes: surface = .rhodes
          case .index: surface = .index
          case .hillclimb: surface = nil
          }
          row(entry.sidebarTitle, entry.symbolName, selectedWhen: { surface != nil && $0.research == surface }) { [weak self] in
            switch entry {
            case .forge: self?.openResearchSurface(.forge)
            case .rhodes: self?.openResearchSurface(.rhodes)
            case .index: self?.openResearchSurface(.index)
            case .hillclimb: self?.openPlugins()
            }
          }
        }
      }
    }
    row("Plugins", "puzzlepiece.extension", selectedWhen: { $0.research == .plugins }) { [weak self] in
      self?.openResearchSurface(.plugins)
    }

    func thread(_ item: Item) {
      orderedThreads.append(item.destination)
      let destination = item.destination
      let view = WorkspaceRow(item.title, icon: "", selected: destination == current,
                              detail: item.destination.run) { [weak self] in
        self?.onChoose(item.destination)
      }
      view.frame = NSRect(x: 9, y: y, width: width, height: 30)
      menu.addSubview(view)
      decorateThread(view, active: destination == current, model: model, width: width)
      menuRowUpdates.append { [weak self, weak view] next in
        guard let self, let view else { return }
        view.setSelected(destination == next.current)
        self.decorateThread(view, active: destination == next.current, model: next, width: width)
      }
      if let created = creationTimes[item.destination] {
        view.toolTip = item.title + "  ·  " + DateFormatter.localizedString(from: created, dateStyle: .medium, timeStyle: .short)
      }
      view.menu = threadMenu(item.destination)
      y += 31
    }
    let matches = recent.filter { $0.matches(search.stringValue) }
    let pinned = pins.compactMap { destination in matches.first { $0.destination == destination } }
    if !pinned.isEmpty {
      heading("Pinned")
      for item in pinned { thread(item) }
    }
    let loose = matches.filter { item in
      guard !pins.contains(item.destination) else { return false }
      return !isBlankPrivate(item) || item.destination == current
    }
    if !loose.isEmpty {
      heading("Recent")
      for item in loose { thread(item) }
    }
    firstMatch = orderedThreads.first
    if matches.isEmpty && !search.stringValue.isEmpty {
      let empty = label("No matching threads", secondary: true)
      empty.frame = NSRect(x: 20, y: y + 5, width: width, height: 20)
      menu.addSubview(empty)
      y += 35
    }
    if !chips.isEmpty {
      heading("Panels")
      for chip in chips {
        let id = chip.panelId
        func symbol(_ next: MenuModel) -> String {
          chip.crashed || chip.stale || next.unseenFailures.contains(id) ? "exclamationmark.triangle"
            : chip.visible || next.embedded == id ? "macwindow" : "rectangle.dashed"
        }
        let item = row(chip.title, symbol(model), selectedWhen: { $0.embedded == id }) { [weak self] in self?.openPanel(id) }
        menuRowUpdates.append { [weak item] next in item?.setIcon(symbol(next)) }
      }
    }
    y += 18

    menu.frame = NSRect(x: 0, y: 0, width: sidebarWidth, height: y + 12)
    sidebar.contentView.scroll(to: NSPoint(x: 0, y: min(old.y, max(0, y + 12 - sidebar.bounds.height))))
    sidebar.reflectScrolledClipView(sidebar.contentView)
  }

  var onRename: (Destination, String) -> Void = { _, _ in }

  /// What a thread's row offers. None: this app keeps no list of its own.
  func threadMenu(_ destination: Destination) -> NSMenu? {
    guard allowsPins else { return nil }
    let options = NSMenu()
    options.autoenablesItems = false
    let pinned = pins.contains(destination)
    for (title, action) in [("Rename…", #selector(renameThread(_:))), (pinned ? "Unpin" : "Pin", #selector(pinFromMenu(_:)))] {
      let item = options.addItem(withTitle: title, action: action, keyEquivalent: "")
      item.representedObject = destination
      item.target = self
    }
    options.items.last?.isEnabled = pinned || pins.count < 64
    return options
  }

  func renameCurrentThread() {
    if let current { rename(current) }
  }

  @objc private func pinFromMenu(_ sender: NSMenuItem) {
    if let route = sender.representedObject as? Destination { togglePin(route) }
  }

  @objc private func renameThread(_ sender: NSMenuItem) {
    if let target = sender.representedObject as? Destination { rename(target) }
  }

  private func rename(_ target: Destination) {
    guard allowsPins, let item = recent.first(where: { $0.destination == target }) else { return }
    let prompt = Dialog()
    prompt.messageText = "Rename thread"
    let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 320, height: 24))
    field.stringValue = item.title
    prompt.accessoryView = field
    prompt.addButton(withTitle: "Save")
    prompt.addButton(withTitle: "Cancel")
    prompt.window.initialFirstResponder = field
    if prompt.runModal() == .alertFirstButtonReturn {
      onRename(target, String(field.stringValue.trimmingCharacters(in: .whitespacesAndNewlines).prefix(80)))
    }
  }

  var onPinsChanged: (() -> Void)?

  func togglePin(_ destination: Destination) {
    guard Setup.allowsPins, recent.contains(where: { $0.destination == destination }) else { return }
    var list = Setup.pinned
    if list.contains(destination) {
      list.removeAll { $0 == destination }
    } else {
      guard list.count < 64 else { return }
      list.insert(destination, at: 0)
    }
    Setup.pinned = list
    pins = Setup.pinned
    buildMenu()
    onPinsChanged?()
  }

  private var restoreRecipient = false
  private var sideModels = [String: String]()
  /// The agent whose panel is open: a side agent or a subagent.
  private var sideID: String?
  private var openNode: Agent? { nodes.first { $0.id == sideID } }
  private var sideDrafts = PerSession<[String: String]>()
  private var conversations = [String: [Message]]()
  /// Side-agent replies the user has seen, per agent; a larger count in `conversations` is a new finding.
  private var seenFindings = [String: Int]()
  static let newFindingLabel = "New finding"
  static let signInNeededLabel = "Sign-in needed"
  /// An account raises a needs-sign-in state only when the current route uses it or its session lapsed
  /// (revoked); an account the owner is not using never does.
  static func accountsNeedingSignIn(
    synth: AuthProviderSnapshot, chatgpt: AuthProviderSnapshot, route: AuthProviderKind
  ) -> (synth: Bool, chatgpt: Bool)? {
    func needs(_ snap: AuthProviderSnapshot) -> Bool {
      snap.needsRecovery
        && (snap.provider == route || snap.reasonCategory == AuthReasonCategory.revoked.rawValue)
    }
    let result = (synth: needs(synth), chatgpt: needs(chatgpt))
    return result.synth || result.chatgpt ? result : nil
  }

  /// `Synth · Sign-in needed`, `ChatGPT · Sign-in needed`, or `Sign-in needed` for both.
  static func signInNeededLabel(synth: Bool, chatgpt: Bool) -> String {
    if synth && !chatgpt { return "Synth · " + signInNeededLabel }
    if chatgpt && !synth { return "ChatGPT · " + signInNeededLabel }
    return signInNeededLabel
  }
  static let voiceLabel = "Voice"
  private let sideBox = WorkspaceCanvas()
  private let sideInput = ComposerField()
  private let history = NSScrollView()
  private let sideTranscript = WorkspaceCanvas()
  private let sideRule = WorkspaceCanvas()
  private let stateScroll = NSScrollView()
  private let stateRows = WorkspaceCanvas()
  private var stateExpanded = false
  private var displayedAgent: Agent?
  private var displayedLink = SessionLink.live
  private lazy var stateToggle = Button("Agent activity") { [weak self] in
    guard let self else { return }
    self.stateExpanded.toggle()
    self.arrange()
  }
  private lazy var switchAgent = Button("Switch side agent") { [weak self] in self?.chooseSideAgent() }
  var onPlaybook: (String, Int, Int) async throws -> Object = { _, _, _ in throw Refusal("thread_unavailable") }
  private let playbookPanel = NSPopover()
  private lazy var playbookButton = Button("Open playbook") { [weak self] in self?.showPlaybook() }

  private func showPlaybook() {
    if playbookPanel.isShown { playbookPanel.performClose(nil); return }
    guard let id = sideID, let node = nodes.first(where: { $0.id == id && $0.side }),
          hasRail, current != nil else { return }
    let reader = AgentPlaybook(id, name: node.name, load: onPlaybook) { [weak self] in
      self?.playbookPanel.performClose(nil)
    }
    playbookPanel.behavior = .transient
    playbookPanel.contentViewController = reader
    playbookPanel.show(relativeTo: playbookButton.bounds, of: playbookButton, preferredEdge: .minY)
  }

  private lazy var agentSettings = Button("Agent model, effort and service tier") { [weak self] in
    guard let self, let id = self.sideID else { return }
    self.openSettings("agents", forAgent: id)
  }
  private lazy var stopAgent = Button("Stop agent") { [weak self] in
    guard let self, let node = self.openNode else { return }
    self.stopTurn(of: node)
  }
  private func stopTurn(of node: Agent) {
    guard !sending, !recording, let turn = node.activeTurn else { return }
    onControl("desktop-agent-stop", ["role": node.id, "turn": turn])
  }

  private var resends = AgentResends()
  private let stateReason = NSTextField(wrappingLabelWithString: "")
  private(set) lazy var recoverAgent = Button("Recover") { [weak self] in self?.recoverSideAgent() }

  private func recoverSideAgent() {
    guard !sending, !recording, let node = openNode,
      let recovery = node.shownIncident?.recovery else { return }
    switch recovery {
    case .signIn(let provider): beginAuth(provider)
    case .resumeProvider(let provider): onControl("desktop-provider-resume", ["provider": provider])
    case .resumeWork: onControl("desktop-work-resume", [:])
    case .grantAccess: openPlugins()
    case .stop: stopTurn(of: node)
    case .sendAgain(let input):
      onControl("desktop-agent-resend",
                ["role": node.id, "input": input, "operation": resends.operation(for: input)])
    }
  }

  /// The agents the panel can go on to: the side agents, or the subagents with their members.
  private var peers: [Agent] {
    openNode?.side == false ? rosterMembers(rosterTree.tasks).filter { !$0.swarm || $0.id == sideID } : rosterTree.sides
  }

  private func chooseSideAgent() {
    let menu = NSMenu()
    for node in peers {
      let item = menu.addItem(withTitle: node.name, action: #selector(selectSideAgent(_:)), keyEquivalent: "")
      item.target = self
      item.representedObject = node.id
      item.state = node.id == sideID ? .on : .off
    }
    menu.popUp(positioning: nil, at: NSPoint(x: 0, y: switchAgent.bounds.maxY), in: switchAgent)
  }

  @objc private func selectSideAgent(_ item: NSMenuItem) {
    guard let id = item.representedObject as? String, id != sideID,
          nodes.contains(where: { $0.id == id }) else { return }
    openSide(id)
  }

  /// What one line of the side agent's state shows. An equal key keeps the line's views and measured height.
  private struct StateLineKey: Equatable {
    var text: String, trailing: String, secondary: Bool, wrap: Bool, width: CGFloat
    var tint: StateLineTint
  }
  private enum StateLineTint: Equatable { case none, full, nearLimit }
  /// State lines by position. An update moves unchanged lines and rebuilds and re-measures only changed ones.
  private var stateLines = [(key: StateLineKey, views: [NSTextField], height: CGFloat)]()

  private func updateStateRows(_ node: Agent) -> Bool {
    let switching = displayedAgent?.id != node.id
    guard displayedAgent != node || displayedLink != link || stateRows.frame.width != railWidth - 38 else { return false }
    (displayedAgent, displayedLink) = (node, link)
    var y: CGFloat = 3
    var index = 0
    let width = railWidth - 48
    func line(_ text: String, trailing: String = "", secondary: Bool = false, wrap: Bool = false,
              tint: StateLineTint = .none) {
      let key = StateLineKey(text: text, trailing: trailing, secondary: secondary, wrap: wrap, width: width, tint: tint)
      defer { index += 1 }
      if stateLines.indices.contains(index) {
        let cached = stateLines[index]
        if cached.key == key {
          for view in cached.views where view.frame.origin.y != y { view.frame.origin.y = y }
          y += cached.height + 5
          return
        }
        cached.views.forEach { $0.removeFromSuperview() }
      }
      let built = buildStateLine(key, y: y)
      if stateLines.indices.contains(index) { stateLines[index] = (built.key, built.views, built.height) }
      else { stateLines.append((built.key, built.views, built.height)) }
      y += built.height + 5
    }
    func change(_ entry: Agent.Change) {
      let time = entry.time?.formatted(date: .omitted, time: .standard) ?? ""
      line(entry.title, trailing: time, wrap: true)
      for edge in entry.edges { line(edge, secondary: true, wrap: true) }
    }
    let model = WorkspaceType.modelName(node.settings["model"] ?? "—")
    let effort = node.settings["effort"]?.capitalized ?? (node.settings["model"] == nil ? "" : "Default")
    let tier = node.settings["service_tier"]?.capitalized ?? ""
    line([model, effort, tier].filter { !$0.isEmpty }.joined(separator: " · "), wrap: true)
    let harness = node.settings["harness"] ?? ""
    let previous = node.changes.first {
      ["Replied", "No chat reply", "Stayed quiet", "Abstained", "Recommendation queued"].contains($0.title)
    }
    let last = (node.lastInference ?? previous?.time)?.formatted(date: .abbreviated, time: .shortened)
    let ran = [harness, node.clock ?? last.map { "Last inference " + $0 } ?? ""].filter { !$0.isEmpty }
    if !ran.isEmpty { line(ran.joined(separator: " · "), secondary: true, wrap: true) }
    // Why it woke and what it may watch stand below, under their own headings.
    let provenance = node.provenanceLabels().filter { !$0.hasPrefix("Wake: ") && !$0.hasPrefix("Scope: ") }
    if !provenance.isEmpty {
      y += 5
      for tag in provenance {
        let isCapacity = tag == node.delegationCapacityLabel
        let tint: StateLineTint = !isCapacity ? .none : node.delegationCapacityFull ? .full
          : node.delegationCapacityNearLimit ? .nearLimit : .none
        line(tag, secondary: !isCapacity, wrap: true, tint: tint)
      }
    }
    // The live state above these lines says what stopped it.
    let said = link == .live ? node.shownIncident?.cause : nil
    node.turnFacts.filter { $0 != said }.forEach { line($0, wrap: true) }
    if !node.machines.isEmpty {
      y += 5
      line("Rules", secondary: true)
      node.machines.forEach(change)
    }
    if !node.wakes.isEmpty || node.partial {
      y += 5
      let due = node.deadline.map { "Due " + $0.formatted(date: .omitted, time: .shortened) }
      line(node.partial ? "Wake triggers · Partial" : "Wake triggers", trailing: due ?? "", secondary: true)
      line(node.wakes.joined(separator: " · "), wrap: true)
    }
    if !node.changes.isEmpty {
      y += 5
      line("Recent activity", secondary: true)
      node.changes.prefix(4).forEach(change)
    }
    if let first = node.policy.first {
      y += 5
      line(first, secondary: true)
      node.policy.dropFirst().forEach { line($0, wrap: true) }
    }
    if node.changes.count > 4 {
      y += 5
      line("Earlier activity", secondary: true)
      node.changes.dropFirst(4).forEach(change)
    }
    for stale in stateLines.dropFirst(index) { stale.views.forEach { $0.removeFromSuperview() } }
    if index < stateLines.count { stateLines.removeSubrange(index...) }
    stateRows.frame = NSRect(x: 0, y: 0, width: railWidth - 38, height: y + 12)
    return switching
  }

  /// Creates and measures one state line at `y`.
  private func buildStateLine(_ key: StateLineKey, y: CGFloat) -> (key: StateLineKey, views: [NSTextField], height: CGFloat) {
    let text = key.text, trailing = key.trailing, wrap = key.wrap, width = key.width
    var views = [NSTextField]()
    let view: NSTextField
    if wrap {
      view = NSTextField(wrappingLabelWithString: text)
      view.usesSingleLineMode = false
      view.cell?.wraps = true
      view.cell?.isScrollable = false
      view.maximumNumberOfLines = 0
      view.lineBreakMode = .byWordWrapping
    } else {
      view = label(text, secondary: true)
      view.lineBreakMode = .byTruncatingTail
    }
    view.font = WorkspaceType.reading(12)
    switch key.tint {
    case .full: view.textColor = StateTone.err.color
    case .nearLimit: view.textColor = StateTone.warn.color
    case .none: view.textColor = key.secondary ? WorkspaceType.muted : WorkspaceType.sidebar
    }
    view.toolTip = text
    let available = width - (trailing.isEmpty ? 0 : 85)
    var height: CGFloat = 17
    if wrap {
      let bounds = NSRect(x: 0, y: 0, width: available, height: 1000)
      height = max(height, ceil(view.cell?.cellSize(forBounds: bounds).height ?? height) + 3)
    }
    view.frame = NSRect(x: 0, y: y, width: available, height: height)
    stateRows.addSubview(view)
    views.append(view)
    if !trailing.isEmpty {
      let value = label(trailing, secondary: true)
      value.font = .monospacedDigitSystemFont(ofSize: 11, weight: .regular)
      value.alignment = .right
      value.textColor = WorkspaceType.muted
      value.frame = NSRect(x: width - 82, y: y, width: 82, height: 17)
      stateRows.addSubview(value)
      views.append(value)
    }
    return (key, views, height)
  }

  private func arrangeAgentState(left: CGFloat, top: CGFloat, available: CGFloat) -> CGFloat {
    let node = openNode
    let subagent = node?.side == false
    let recovery = link == .live ? node?.shownIncident?.recovery : nil
    // A silent agent has its Stop in words, beside the reason.
    let active = link == .live && node?.activeTurn != nil && recovery != .stop
    switchAgent.isHidden = peers.count < 2
    switchAgent.symbol("chevron.down", help: subagent ? "Switch subagent" : "Switch side agent", size: 10)
    switchAgent.setAccessibilityLabel(switchAgent.toolTip)
    // A subagent has no playbook, and its model was chosen when it began.
    playbookButton.isHidden = subagent
    agentSettings.isHidden = subagent
    let tools: CGFloat = subagent ? 64 : 0
    let heading = agentTitle.stringValue as NSString
    let measured = heading.size(withAttributes: [.font: agentTitle.font ?? WorkspaceType.reading(14)])
    let titleWidth = min(railWidth - (active ? 188 : 158) + tools, ceil(measured.width) + 10)
    agentTitle.frame.size.width = titleWidth
    switchAgent.frame = NSRect(x: left + 20 + titleWidth, y: 11, width: 24, height: 24)
    agentSettings.frame = NSRect(x: left + railWidth - 73, y: 9, width: 28, height: 28)
    stopAgent.isHidden = !active
    playbookButton.frame = NSRect(x: left + railWidth - 105, y: 9, width: 28, height: 28)
    stopAgent.frame = NSRect(x: left + railWidth - 137 + tools, y: 9, width: 28, height: 28)
    stopAgent.setAccessibilityLabel("Stop " + (node?.name ?? "agent"))
    stateScroll.isHidden = !stateExpanded || node == nil
    stateToggle.isEnabled = node != nil
    recoverAgent.isHidden = recovery == nil
    recoverAgent.title = recovery?.title ?? ""
    recoverAgent.setAccessibilityLabel([recovery?.title ?? "", node?.name ?? ""].joined(separator: " · "))
    let recoverWidth = recovery == nil ? 0 : ceil(recoverAgent.intrinsicContentSize.width)
    recoverAgent.frame = NSRect(x: left + railWidth - 17 - recoverWidth, y: top - 6, width: recoverWidth, height: 26)
    stateToggle.frame = NSRect(x: left + 19, y: top - 6, width: railWidth - 39 - recoverWidth, height: 26)
    let shown = node.map(shownState)
    let name = shown?.word ?? (link == .live ? "Unavailable" : link.word)
    let detail = link == .live || node?.settled == true ? node?.activityDetail(now: Date()) ?? "" : "Last reported"
    let tone = active ? .accent : shown?.tone ?? .muted
    let title = NSMutableAttributedString(string: " " + name, attributes: [
      .font: NSFont.systemFont(ofSize: 12, weight: .medium), .foregroundColor: tone.color
    ])
    let word = NSAttributedString(attributedString: title)
    if !detail.isEmpty && detail != name {
      title.append(NSAttributedString(string: "  ·  " + detail, attributes: [
        .font: WorkspaceType.reading(12), .foregroundColor: WorkspaceType.muted
      ]))
    }
    // What stopped an agent is never cut: a long reason has its own lines below the word.
    let long = node?.shownIncident != nil && title.size().width > stateToggle.frame.width - 24
    stateReason.isHidden = !long
    stateReason.stringValue = long ? detail : ""
    stateToggle.attributedTitle = long ? word : title
    stateToggle.image = NSImage(systemSymbolName: stateExpanded ? "chevron.down" : "chevron.right",
                                accessibilityDescription: nil)?.withSymbolConfiguration(.init(pointSize: 10, weight: .medium))
    let action = stateExpanded ? "Hide" : "Show"
    stateToggle.setAccessibilityLabel("\(action) agent activity · \(title.string)")
    stateToggle.setAccessibilityExpanded(stateExpanded)
    var bottom = top + 26
    if long {
      let room = railWidth - 58
      let height = ceil(stateReason.cell?.cellSize(forBounds: NSRect(x: 0, y: 0, width: room, height: 400)).height ?? 0)
      stateReason.frame = NSRect(x: left + 39, y: top + 21, width: room, height: height)
      bottom += height + 1
    }
    if let node, stateExpanded {
      let offset = stateScroll.contentView.bounds.minY
      let switching = updateStateRows(node)
      let height = min(stateRows.frame.height, min(320, max(96, available - 260)))
      stateScroll.frame = NSRect(x: left + 21, y: bottom, width: railWidth - 38, height: height)
      let maxScroll = max(0, stateRows.frame.height - stateScroll.contentSize.height)
      let position = switching ? 0 : min(offset, maxScroll)
      stateScroll.contentView.scroll(to: NSPoint(x: 0, y: position))
      stateScroll.reflectScrolledClipView(stateScroll.contentView)
      bottom += height + 7
    }
    return bottom
  }

  private var sideRendered = [Message]()
  private var sideWidth: CGFloat = 0
  private var sidePrompt = NSRect.zero
  private var corePrompt = NSRect.zero
  private var sideAudio = false
  private lazy var back = Button("All side agents") { [weak self] in self?.openSide(nil) }
  private lazy var sideMic = Button("Dictate") { [weak self] in
    self?.sideAudio = true
    self?.onDictate()
  }
  private lazy var sideSend = Button("Send") { [weak self] in self?.sendSide() }
  var onSideSend: (String, String) -> Void = { _, _ in }
  var onSubagentSend: (SubagentMessage) -> Void = { _ in }
  private var outbox = AgentOutbox()
  private var sendingPanel: AgentOutbox.Panel?
  private let sideStatus = label("", secondary: true)
  var onControl: (String, Object) -> Void = { _, _ in }
  private lazy var restore = Button("Edit last message") { [weak self] in self?.fillLastRequest() }
  /// The request of the last turn that ended, while the composer holds nothing it would replace.
  private var lastRequest: String? {
    guard input.stringValue.isEmpty, coreTurn == nil else { return nil }
    return entries.last { $0.role == .user }?.text
  }

  /// Puts that request in the composer, as the terminal's /rerun does. Nothing is sent.
  @objc private func fillLastRequest() {
    guard let request = lastRequest else { return }
    input.stringValue = request
    updateComposer()
    arrange()
    window.makeFirstResponder(input)
  }
  private let queueStatus = label("", secondary: true)
  /// The paused provider that holds the messages of each thread, by the agent. Only a press resumes it.
  private var pausedProviders = [String: String]()
  private var pausedProvider: String? { pausedProviders[toManager ? "manager" : "core"] }
  private(set) lazy var resumeProvider = Button("Resume") { [weak self] in
    guard let self, !self.sending, !self.recording, let provider = self.pausedProvider else { return }
    self.onControl("desktop-provider-resume", ["provider": provider])
  }
  /// The owner's question behind Core's failed turn, while the bridge says that it may be sent again.
  private var unanswered: String?
  private(set) lazy var sendAgain = Button("Send again") { [weak self] in
    guard let self, !self.sending, !self.recording, let question = self.unanswered else { return }
    self.onControl("desktop-ask-again", ["input": question])
  }
  private(set) lazy var signIn = Button("Sign in") { [weak self] in self?.signInForCore() }
  private var coreTurn: String?
  /// When each agent's running turn began, by the runtime's own record.
  private var turnStarts = [String: Date]()
  private weak var workingClock: ElapsedLabel?
  private weak var sideClock: ElapsedLabel?

  /// The start of the turn behind "Working", or nil when it is not known.
  private func workingStart(side: Bool) -> Date? {
    if side { return sideID.flatMap { turnStarts[$0] } }
    return displayedWorker == nil ? turnStarts[toManager ? "manager" : "core"] : nil
  }
  private var nextStepSteeringTurn: String?
  private let steeringStatus = label("", secondary: true)
  private var steeringDraftRevision: UInt64 = 0

  private enum SteeringStatus: String {
    case requesting, pending, claimed, delivered, notDelivered = "not_delivered", withdrawn, unknown

    var label: String {
      switch self {
      case .requesting: return "Requesting steering…"
      case .pending: return "Steering pending"
      case .claimed: return "Steering awaiting acknowledgement"
      case .delivered: return "Steering delivered"
      case .notDelivered: return "Steering not delivered"
      case .withdrawn: return "Steering withdrawn"
      case .unknown: return "Steering delivery unconfirmed"
      }
    }

    var waiting: Bool { self == .requesting || self == .pending || self == .claimed }
  }

  private struct SteeringAttempt {
    let operation: String
    let turn: String
    let draft: String
    let revision: UInt64
    var status: SteeringStatus
  }

  private var steeringAttempt: SteeringAttempt?
  private var savedSteeringAttempts = [Destination: SteeringAttempt]()

  private var canSteerCurrentTurn: Bool {
    coreThread && !toManager && !offline && approval == nil
      && displayedWorker == nil && coreTurn != nil && coreTurn == nextStepSteeringTurn
  }
  private var approval: Object?
  private var activeConversation = false
  /// A Core (non-side) turn is live; side-agent turns show on their own rows, not the thread spinner.
  private var activeCoreTurn = false
  private var coreBusy: Bool {
    activeCoreTurn || nodes.contains { !$0.side && !$0.swarm && $0.running }
  }
  var hasActiveTurns: Bool {
    activeConversation || nodes.contains { !$0.side && !$0.swarm && $0.running }
  }
  private(set) lazy var interrupt = Button("Stop Core") { [weak self] in
    guard let self, !self.toManager, let turn = self.coreTurn else { return }
    self.onControl("desktop-cancel", ["turn": turn])
  }
  private lazy var steer = Button("Steer next step") { [weak self] in self?.submitSteering() }
  private func submitSteering() {
    guard let turn = coreTurn, canSteerCurrentTurn, steer.isEnabled else { return }
    onControl("desktop-steer", ["turn": turn, "text": input.stringValue])
  }
  func beginSteering(destination: Destination, operation: String, turn: String, text: String) -> Bool {
    guard current == destination, canSteerCurrentTurn, coreTurn == turn, steer.isEnabled,
          input.stringValue == text else {
      return false
    }
    steeringAttempt = SteeringAttempt(operation: operation, turn: turn, draft: text,
                                      revision: steeringDraftRevision, status: .requesting)
    refreshSteering()
    return true
  }

  func completeSteeringRequest(operation: String, acknowledged: Bool) {
    guard var attempt = steeringAttempt, attempt.operation == operation,
          attempt.status == .requesting else { return }
    attempt.status = acknowledged ? .pending : .unknown
    steeringAttempt = attempt
    refreshSteering()
  }

  private func applySteering(_ rows: [Object]) {
    guard var attempt = steeringAttempt else { return }
    let matches = rows.filter {
      $0["operation"] as? String == attempt.operation && $0["turn"] as? String == attempt.turn
    }
    if matches.isEmpty && coreTurn != attempt.turn
      && (attempt.status == .pending || attempt.status == .claimed) {
      attempt.status = .unknown
      steeringAttempt = attempt
      refreshSteering()
      return
    }
    guard matches.count == 1, let raw = matches.first?["status"] as? String,
          let status = SteeringStatus(rawValue: raw), status != .requesting,
          attempt.status != status else { return }
    // Terminal observations win over a delayed RPC or older projection.
    guard attempt.status.waiting || attempt.status == .unknown else { return }
    if attempt.status == .claimed && status == .pending { return }
    attempt.status = status
    steeringAttempt = attempt
    if status == .delivered && !toManager && !recording && !sending
      && attempt.revision == steeringDraftRevision && input.stringValue == attempt.draft {
      if let editor = input.currentEditor() {
        editor.string = ""
        editor.selectedRange = NSRange(location: 0, length: 0)
      }
      input.stringValue = ""
      saveDraft()
    }
    refreshSteering()
  }

  private func refreshSteering() {
    let text = steeringAttempt?.status.label ?? ""
    steeringStatus.stringValue = text
    steeringStatus.setAccessibilityLabel(text)
    updateComposer()
    arrange()
  }

  private lazy var review = Button("Review…") { [weak self] in self?.reviewRequest() }
  private lazy var approvalCard = ApprovalCard(review: review)

  /// TEXT with each `code` span set in a monospaced face of SIZE and its backticks removed.
  /// An unpaired backtick stays as written.
  static func inlineCode(_ text: NSAttributedString, size: CGFloat) -> NSAttributedString {
    let source = text.string
    guard source.contains("`") else { return text }
    let result = NSMutableAttributedString(attributedString: text)
    let mono = NSFont.monospacedSystemFont(ofSize: size, weight: .regular)
    var spans: [NSRange] = []
    var open: Int?
    for (offset, unit) in source.utf16.enumerated() where unit == 0x60 {
      if let start = open { spans.append(NSRange(location: start, length: offset - start + 1)); open = nil }
      else { open = offset }
    }
    for span in spans.reversed() where span.length > 2 {
      let inner = NSRange(location: span.location + 1, length: span.length - 2)
      result.addAttribute(.font, value: mono, range: inner)
      result.deleteCharacters(in: NSRange(location: span.location + span.length - 1, length: 1))
      result.deleteCharacters(in: NSRange(location: span.location, length: 1))
    }
    return result
  }

  // Action, human target and access for a pending effect; never the effect id.
  static func approvalHeadline(_ card: Object) -> (title: String, access: String) {
    func text(_ key: String) -> String {
      (card[key] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
    }
    let action = text("action_label")
    let target = text("target_label").isEmpty ? text("target_path") : text("target_label")
    let title = [action, target].filter { !$0.isEmpty }.joined(separator: " ")
    return (title.isEmpty ? text("action_summary") : title, text("access_label"))
  }

  private static func requestText(_ title: String) -> NSAttributedString {
    inlineCode(NSAttributedString(string: title.isEmpty ? "Request" : title,
                                  attributes: [.font: NSFont.systemFont(ofSize: 13, weight: .medium)]), size: 12)
  }

  /// The request the open review sheet shows; a control there applies to it alone.
  private var reviewingEffect: String?
  /// The runtime settled the request under the open sheet (replaced, revoked): reopen on the next one.
  private var reviewSettled = false

  static func approvalKey(_ card: Object?) -> String? {
    guard let card, let effect = card["effect"] as? String, let digest = card["digest"] as? String else {
      return nil
    }
    return effect + "\n" + digest
  }

  private func reviewRequest() {
    guard let card = approval, reviewingEffect == nil, let request = ApprovalRequest(card),
          let effect = card["effect"], let digest = card["digest"] else { return }
    let sheet = ApprovalReviewSheet(request)
    let key = Self.approvalKey(card)
    reviewingEffect = key
    reviewSettled = false
    let choice = sheet.run()
    reviewingEffect = nil
    if reviewSettled {
      // The runtime replaced or revoked this request while it was on screen; the next one opens now.
      reviewSettled = false
      // Not from the main queue: it would stand still, and with it the app, while the next review is open.
      if approval != nil {
        RunLoop.main.perform(inModes: [.default]) { [weak self] in MainActor.assumeIsolated { self?.reviewRequest() } }
      }
      return
    }
    guard Self.approvalKey(approval) == key, let choice else { return }
    onControl("desktop-decision", ["effect": effect, "digest": digest, "choice": choice.rawValue,
                                  "reviewed_pages": sheet.pagesRead])
  }

  /// Close the open review sheet when its request is no longer the focused one.
  private func closeSettledReview() {
    guard let open = reviewingEffect, Self.approvalKey(approval) != open else { return }
    reviewSettled = true
    NSApp.abortModal()
  }

  func updateLive(_ frame: Object, threads: [String: [Message]]) {
    if frame["cursor"] is Int {
      let status = frame["delegation_status"] as? Object
      if let label = status?["label"] as? String, !label.isEmpty,
         let recovery = status?["recovery"] as? String
      {
        delegationStatus = (label, recovery)
      } else {
        delegationStatus = nil
      }
    }
    if let authEvent = (frame["auth_session"] as? Object) ?? (frame["auth_invalidation"] as? Object) {
      authCoordinator.handlePipeEvent(authEvent)
    }
    let formerProvider = coreProvider
    if let provider = frame["core_provider"] as? String, coreProvider != provider {
      coreProvider = provider
      advanceUsageAccountEpoch(clearingStaleData: false)
      if let current { knownProviders[current] = provider }
      authCoordinator.setActiveCoreProvider(provider == "chatgpt-subscription" ? .chatgpt : .synth)
      syncAuthIndicators()
      renderUsage()
      if window.isVisible { refreshUsage() }
    }
    if let rateLimits = frame["rate_limits"] as? Object {
      applyRateLimitSnapshot(rateLimits)
    }
    if let picker = frame["model_picker"] as? Object {
      applyModelPickerSnapshot(picker)
    }
    if frame["last_usage"] != nil || frame["manager_last_usage"] != nil {
      func usageDetail(_ key: String) -> String {
        guard let report = frame[key] as? Object,
          let input = report["input_tokens"] as? Int, let output = report["output_tokens"] as? Int
        else { return "" }
        return "\(input.formatted()) in · \(output.formatted()) out"
      }
      let previous = lastTurn
      coreLastTurn = usageDetail("last_usage")
      managerLastTurn = usageDetail("manager_last_usage")
      corePrice = frame["last_price"] as? String
      managerPrice = frame["manager_last_price"] as? String
      if previous != lastTurn { renderUsage() }
    }
    if restoreRecipient, frame["cursor"] != nil {
      restoreRecipient = false
      let rows = frame["items"] as? [Object] ?? []
      let first = frame["opening"] as? Object ?? rows.first { $0["role"] as? String == "user" }
      if first?["recipient"] as? String == "manager", !toManager, !sending, !recording,
         input.stringValue.isEmpty, !rows.contains(where: { $0["recipient"] as? String == "core" && $0["role"] as? String == "user" }) {
        showChat(manager: true)
      }
    }
    modelSettings = (frame["model_settings"] as? Object)?.mapValues { stringFields($0) } ?? [:]
    if coreProvider != formerProvider { updateModelBar(toManager ? "Manager" : "Core") }
    let previousModels = sideModels
    sideModels = frame["side_models"] as? [String: String] ?? [:]
    let count = frame["queued"] as? Int ?? 0
    queueStatus.stringValue = count > 0 ? "\(count) queued" : ""
    pausedProviders = frame["resume"] as? [String: String] ?? [:]
    unanswered = frame["unanswered"] as? String
    let active = frame["active"] as? [String: String] ?? [:]
    let wasRunning = hasActiveTurns
    activeConversation = !active.isEmpty
    activeCoreTurn = active.values.contains("core")
    if wasRunning != hasActiveTurns { buildMenu() }
    let coreTurns = active.filter { $0.value == "core" }
    coreTurn = coreTurns.count == 1 ? coreTurns.first?.key : nil
    let since = frame["active_since"] as? [String: String] ?? [:]
    // An agent with two open turns has no one start.
    turnStarts = Dictionary(grouping: active, by: \.value).compactMapValues { $0.count == 1 ? Agent.date(since[$0[0].key]) : nil }
    workingClock?.start = workingStart(side: false)
    sideClock?.start = workingStart(side: true)
    nextStepSteeringTurn = frame["owner_steering"] as? String == "next_provider_step"
      ? coreTurn : nil
    if coreTurn == nil && notice.stringValue == "Stopping…" { notice.stringValue = restingNotice }
    releaseHeldEnds()
    let hadApproval = approval != nil
    approval = frame["approval"] as? Object
    var cardChanged = hadApproval != (approval != nil)
    if let approval {
      let headline = Self.approvalHeadline(approval)
      let reworded = approvalCard.show(request: Self.requestText(headline.title), access: headline.access)
      cardChanged = cardChanged || reworded
    }
    closeSettledReview()
    applySteering(frame["steering"] as? [Object] ?? [])
    if let rawJobs = (frame["local_jobs"] as? [Object]) ?? (frame["jobs"] as? [Object]) {
      setLocalJobs(rawJobs.compactMap(LocalJob.init))
    } else if frame["cursor"] is Int {
      setLocalJobs([])
    }
    if previousModels != sideModels { taskWidth = 0 }
    if previousModels != sideModels || hadApproval != (approval != nil) { buildRoster() }
    if hadApproval != (approval != nil) {
      buildMenu()
      onPendingStateChanged?()
    }
    let changed = sideID.map { conversations[$0] != threads[$0] } ?? false
    let unreadBefore = unreadFindings
    conversations = threads
    for id in threads.keys where seenFindings[id] == nil { seenFindings[id] = findingCount(id) }
    markFindingsSeen()
    if unreadBefore != unreadFindings {
      taskWidth = 0
      buildRoster()
      arrange()
    }
    if changed { renderSide() }
    updateComposer()
    // The card takes room above the composer, and how much depends on the request.
    if cardChanged { arrange() } else { placeComposerActions() }
  }

  private func setupSide() {
    for v in [history, sideRule, sideStatus, sideBox, back, approvalCard, interrupt, steer, steeringStatus, queueStatus, resumeProvider, sendAgain, signIn, restore] as [NSView] { root.addSubview(v) }
    for v in [stateToggle, stateReason, recoverAgent, stateScroll, switchAgent, playbookButton, stopAgent, agentSettings] as [NSView] {
      root.addSubview(v)
    }
    sideStatus.font = .systemFont(ofSize: 12)
    sideStatus.lineBreakMode = .byTruncatingTail
    stateReason.font = WorkspaceType.reading(12)
    stateReason.textColor = WorkspaceType.muted
    recoverAgent.controlSize = .small
    for button in [resumeProvider, sendAgain, signIn] {
      button.controlSize = .small
      button.font = .systemFont(ofSize: 12, weight: .medium)
    }
    recoverAgent.font = .systemFont(ofSize: 12, weight: .medium)
    stateToggle.isBordered = false
    stateToggle.imagePosition = .imageLeading
    stateToggle.alignment = .left
    stateToggle.contentTintColor = WorkspaceType.muted
    stateToggle.cell?.lineBreakMode = .byTruncatingTail
    stateScroll.drawsBackground = false
    stateScroll.borderType = .noBorder
    stateScroll.hasVerticalScroller = true
    stateScroll.autohidesScrollers = true
    stateScroll.scrollerStyle = .overlay
    stateScroll.automaticallyAdjustsContentInsets = false
    stateScroll.documentView = stateRows
    switchAgent.symbol("chevron.down", help: "Switch side agent", size: 10)
    playbookButton.symbol("book", help: "Open playbook", size: 14)
    agentSettings.symbol("slider.horizontal.3", help: "Model, effort and service tier", size: 13)
    stopAgent.symbol("stop.circle", help: "Stop this turn", size: 16)
    for v in [sideInput, sideSend, sideMic] as [NSView] { sideBox.addSubview(v) }
    sideBox.wantsLayer = true
    sideBox.layer?.cornerRadius = 20
    sideBox.field = sideInput
    sideInput.isBordered = false
    sideInput.drawsBackground = false
    sideInput.font = WorkspaceType.reading(14)
    sideInput.textColor = WorkspaceType.body
    sideInput.cell?.wraps = true
    sideInput.cell?.isScrollable = false
    sideInput.cell?.sendsActionOnEndEditing = false
    sideInput.delegate = self
    sideInput.target = self
    sideInput.action = #selector(sendSide)
    history.automaticallyAdjustsContentInsets = false
    history.drawsBackground = false
    history.hasVerticalScroller = true
    history.autohidesScrollers = true
    history.documentView = sideTranscript
    sideRule.fill = .separatorColor
    sideSend.symbol("arrow.up.circle.fill", help: "Send", size: 28, tint: .labelColor)
    back.symbol("xmark", help: "Close side conversation", size: 12)
    back.setAccessibilityLabel("Close side conversation")
    interrupt.symbol("stop.circle.fill", help: "Stop Core", size: 21, tint: .labelColor)
    steer.isBordered = false
  }

  func followAssignment(_ id: String) {
    guard coreThread, nodes.contains(where: { $0.id == id }) else { return }
    if toManager { showChat(manager: false) }
    railPreference = true
    if !unifiedHosted, root.bounds.width < 704 { window.setContentSize(NSSize(width: 770, height: root.bounds.height)) }
    openSide(id)
  }

  private func openSide(_ id: String?) {
    guard !sending && !recording else { return }
    guard coreThread, let current else { showChat(manager: true); return }
    if id == "manager" && toManager && !showCode && embedded == nil {
      window.makeFirstResponder(input)
      return
    }
    if let old = sideID { sideDrafts[current, default: [:]][old] = sideInput.stringValue }
    sideInput.abortEditing()
    if id != sideID { playbookPanel.close() }
    if id != nil {
      selectedAutomationID = nil
      automationDrawer.selectedID = nil
      automationDetail.display(nil)
    }
    if id == nil || sideID == nil { stateExpanded = false }
    sideID = id
    if id == nil { railPreference = false }
    markFindingsSeen()
    if let id, drawer == .sides {
      selectedPath = [id]
      highlighted = nil
    }
    taskWidth = 0
    sideWidth = 0
    sideRendered = []
    sideInput.stringValue = id.flatMap { sideDrafts[current]?[$0] } ?? ""
    let name = nodes.first(where: { $0.id == id })?.name ?? "Manager"
    agentTitle.stringValue = id == nil ? "Side agents" : name
    sideInput.placeholderString = "Message " + name + "…"
    sideInput.setAccessibilityLabel("Message " + name)
    sideSend.setAccessibilityLabel("Send to " + name)
    buildRoster()
    updateComposer()
    arrange()
    renderSide()
    if window.isVisible {
      // An agent that takes no message has no field, so the panel's first control has the focus.
      guard id == nil || !sideBox.isHidden else { window.makeFirstResponder(stateToggle); return }
      let field = id == nil ? input : sideInput
      window.makeFirstResponder(field)
      field.currentEditor()?.selectedRange = NSRange(location: (field.stringValue as NSString).length, length: 0)
    }
  }

  private func findingCount(_ id: String) -> Int {
    conversations[id]?.filter { $0.role == .agent }.count ?? 0
  }

  /// True when the side agent posted a reply the user has not opened yet.
  private func hasNewFinding(_ id: String) -> Bool {
    findingCount(id) > (seenFindings[id] ?? 0)
  }

  private var unreadFindings: Set<String> {
    Set(conversations.keys.filter(hasNewFinding))
  }

  private func markFindingsSeen() {
    guard window.isVisible else { return }
    for id in conversations.keys where (sideID == id && hasRail) || (id == "manager" && toManager) {
      seenFindings[id] = findingCount(id)
    }
  }

  private func renderSide() {
    markFindingsSeen()
    guard sideID != nil, !history.isHidden else { return }
    let rows = sideEntries
    guard rows != sideRendered || sideWidth != history.contentSize.width else { return }
    layoutMessages(side: true)
  }

  @objc private func sendSide() {
    updateComposer()
    guard let id = sideID, let current, sideSend.isEnabled else { return }
    let text = sideInput.stringValue
    if case .running(let turn) = openNode?.route {
      onSubagentSend(outbox.message(text, to: id, turn: turn, in: current))
    } else { onSideSend(id, text) }
  }

  /// The words are on their way. They stay in the field until the runtime has them.
  func sendingSide(_ id: String) {
    sendingPanel = current.map { .init(thread: $0, agent: id) }
    setSending(true)
    notice.stringValue = ""
    arrange()
  }

  func settleSide(_ id: String, text: String, _ outcome: SendOutcome) {
    guard let current else { return }
    outbox.say(outcome.note, in: .init(thread: current, agent: id))
    if case .taken = outcome { taken(text, in: .init(thread: current, agent: id)) }
    sideSettled()
  }

  /// The answer can come after another agent or thread was opened: the message knows where it belongs.
  func settle(_ message: SubagentMessage, _ outcome: SendOutcome) {
    outbox.settle(message, outcome)
    if case .taken = outcome { taken(message.text, in: .init(thread: message.thread, agent: message.agent)) }
    guard message.thread == current else { return }
    sideSettled()
  }

  private func sideSettled() {
    setSending(false)
    arrange()
    if window.isKeyWindow && hasRail && hasSideField { window.makeFirstResponder(sideInput) }
  }

  /// The runtime has TEXT. It leaves the field unless the person went on writing.
  private func taken(_ text: String, in panel: AgentOutbox.Panel) {
    if panel == sidePanel, sideInput.stringValue == text { sideInput.stringValue = "" }
    if sideDrafts[place: panel.place]?[panel.agent] == text { sideDrafts[place: panel.place]?[panel.agent] = nil }
  }

  /// A new report shows what the runtime took, also of a message whose answer was lost.
  private func settleMessages() {
    guard let current else { return }
    for node in nodes where !node.side {
      let panel = AgentOutbox.Panel(thread: current, agent: node.id)
      for text in outbox.observe(node.messages, turn: node.activeTurn, in: panel) { taken(text, in: panel) }
    }
  }

  private var panelButtons: [Button] {
    [stateToggle, recoverAgent, switchAgent, playbookButton, stopAgent, agentSettings, back, sideMic, sideSend]
  }

  /// Back to the conversation. The panel stays open beside it, and closes where it covers it.
  private func leavePanel() {
    if panelCovers { openSide(nil) } else { window.makeFirstResponder(input) }
  }

  /// The open agent's thread: a side agent's own conversation, or a subagent's task, messages and result.
  private var sideEntries: [Message] {
    guard let id = sideID else { return [] }
    guard let node = openNode, !node.side, let panel = sidePanel else { return conversations[id] ?? [] }
    let parent = nodes.first { $0.id == node.parent }?.name ?? node.parent.capitalized
    return node.thread(from: parent, messages: outbox.messages(node.messages, in: panel))
  }

  /// Everything the side-agent rail rows show; unchanged frames keep the existing rows.
  private struct RosterModel: Equatable {
    var width: CGFloat, selected: String?, models: [String: String], needsInput: Bool, link: SessionLink
    var rows: [RosterRowKey], workers: [ManagerWorker], unread: Set<String>
  }
  /// The fields of a side agent the rail shows. Subagent progress leaves them unchanged and skips the rebuild.
  private struct RosterRowKey: Equatable { var id: String, name: String, status: String, state: AgentState }
  private var builtRoster: RosterModel?

  private func buildRoster() {
    let model = RosterModel(width: railWidth, selected: sideID, models: sideModels, needsInput: approval != nil, link: link,
                            rows: nodes.filter { $0.side || $0.id == "manager" }
                              .map { RosterRowKey(id: $0.id, name: $0.name, status: $0.status, state: $0.state) },
                            workers: workers, unread: unreadFindings)
    guard model != builtRoster else { return }
    builtRoster = model
    let offset = agents.contentView.bounds.origin
    roster.subviews.forEach { $0.removeFromSuperview() }
    var y: CGFloat = 4
    func row(_ title: String, _ icon: String, _ detail: String?, id: String? = nil, action: @escaping () -> Void) {
      let selected = id != nil && id == sideID
      let view = WorkspaceRow(title, icon: icon, selected: selected, detail: detail, action: action)
      view.frame = NSRect(x: 10, y: y, width: railWidth - 20, height: 33)
      roster.addSubview(view)
      let model = id.flatMap { sideModels[$0] }
      let modelName = model.map(WorkspaceType.modelName)
      let status = selected && detail == "Ready" ? modelName : detail
      let shown: AgentState? = detail == Self.newFindingLabel ? .finding : nodes.first { $0.id == id }.map(shownState)
      if let shown, shown.urgency.asks || shown == .finding {
        let badge = StateBadge(shown)
        view.trailingInset = 108
        badge.frame = NSRect(x: view.bounds.width - 108, y: 0, width: 104, height: view.bounds.height)
        badge.stand(on: 21)
        view.addSubview(badge)
      } else if let detail = status, detail != "Ready", detail != "Waiting for a decision" || approval != nil {
        let state = label(detail == "Waiting for a decision" ? "Decision" : detail, secondary: true)
        state.font = .systemFont(ofSize: 11)
        state.alignment = .right
        state.lineBreakMode = .byTruncatingTail
        view.trailingInset = 102
        state.frame = NSRect(x: view.bounds.width - 104, y: 8, width: 94, height: 17)
        view.addSubview(state)
      }
      y += 37
    }
    let known = rosterTree.sides
    if !known.contains(where: { $0.id == "manager" }) {
      row("Manager", "waveform", hasNewFinding("manager") ? Self.newFindingLabel : nil, id: "manager") { [weak self] in
        self?.openSide("manager")
      }
    }
    for agent in known {
      let icon = ["manager": "waveform", "side": "lightbulb"][agent.id] ?? "chart.xyaxis.line"
      let status = link == .live || agent.status == "Ready" ? agent.status : shownState(agent).word
      row(agent.name, icon, hasNewFinding(agent.id) ? Self.newFindingLabel : status, id: agent.id) { [weak self] in
        self?.openSide(agent.id)
      }
    }
    for worker in workers.inOrder(of: \.urgency, newest: { _ in nil }) {
      let number = worker.number
      row(worker.name, worker.running && link == .live ? "circle.dotted" : "circle", link == .live || worker.settled ? worker.activity : link.word) {
        [weak self] in self?.showChat(manager: true, worker: number)
      }
    }
    if !workers.isEmpty {
      y += 12
      row("All sessions", "rectangle.stack", nil) { [weak self] in self?.onSessions() }
    }
    roster.frame = NSRect(x: 0, y: 0, width: railWidth, height: y)
    agents.contentView.scroll(to: NSPoint(x: 0, y: min(offset.y, max(0, y - agents.bounds.height))))
    agents.reflectScrolledClipView(agents.contentView)
  }

  /// Natural draft heights at the widths the last `arrange()` measured them.
  private struct DraftHeights {
    var main: CGFloat = -1, mainWidth: CGFloat = 1
    var side: CGFloat = -1, sideWidth: CGFloat = 1
  }
  private var arrangedDrafts = DraftHeights()

  private static func draftHeight(_ field: NSTextField, width: CGFloat) -> CGFloat {
    ceil(field.cell?.cellSize(forBounds: NSRect(x: 0, y: 0, width: width, height: 400)).height ?? 20)
  }

  private func draftHeightChanged(_ field: NSTextField?) -> Bool {
    if field === input { return Self.draftHeight(input, width: arrangedDrafts.mainWidth) != arrangedDrafts.main }
    if field === sideInput { return Self.draftHeight(sideInput, width: arrangedDrafts.sideWidth) != arrangedDrafts.side }
    return true
  }

  /// The panel of the open agent. The words of a thread stay with that thread.
  private var sidePanel: AgentOutbox.Panel? {
    guard let current, let sideID else { return nil }
    return AgentOutbox.Panel(thread: current, agent: sideID)
  }

  /// The field is there while the agent takes a message, and as long as it holds the person's words or caret.
  private var hasSideField: Bool {
    openNode?.canMessage != false || !sideInput.stringValue.isEmpty || sideInput.currentEditor() != nil
  }

  /// What stands beside the field: how the last message went, else why none can be sent.
  private var sideNote: (words: String, tone: StateTone) {
    guard let panel = sidePanel else { return ("", .muted) }
    if sending && panel == sendingPanel { return ("Sending…", .muted) }
    if let note = outbox.note(panel) { return (note, .warn) }
    guard let refusal = openNode?.route?.refusal else { return ("", .muted) }
    // The runtime takes no message for a turn that is still open: that agent has not ended.
    let words = refusal == .notRunning && openNode?.activeTurn != nil ? "not during this turn" : refusal.words
    return sideInput.stringValue.isEmpty ? ("Messages unavailable · " + words, .muted) : ("Not sent · " + words, .warn)
  }

  private func updateComposer() {
    onDraftsChange()
    let text = input.stringValue
    submit.isEnabled = !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
      && text.utf8.count <= (toManager ? ComposerField.maxShortBytes : ComposerField.maxDraftBytes) && !text.utf8.contains(0)
    submit.isEnabled = submit.isEnabled && !recording && !sending && !offline && !isUnconnected
    microphone.isEnabled = !sending
    input.isEditable = !sending && !recording
    let connected = !offline && openNode?.canMessage == true
    switchAgent.isEnabled = !offline && !sending && !recording
    playbookButton.isEnabled = connected && !sending && !recording
    agentSettings.isEnabled = connected && !sending && !recording
    stopAgent.isEnabled = !offline && !sending && !recording
    recoverAgent.isEnabled = !sending && !recording
    for button in [resumeProvider, sendAgain] { button.isEnabled = !sending && !recording && !offline }
    sideInput.isEditable = input.isEditable
    sideSend.isEnabled = sideInput.isEditable && connected && !sideInput.stringValue.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
      && sideInput.stringValue.utf8.count <= ComposerField.maxDraftBytes && !sideInput.stringValue.utf8.contains(0)
    sideMic.isEnabled = connected && !sending && (!recording || sideAudio)
    microphone.isEnabled = !sending && (!recording || !sideAudio)
    sideMic.symbol(recording && sideAudio ? "stop.circle" : "mic", help: "Dictate", size: 15)
    let steeringUnresolved = steeringAttempt?.status.waiting == true
      || (steeringAttempt?.status == .unknown && steeringAttempt?.turn == coreTurn)
    steer.isEnabled = submit.isEnabled && text.utf8.count <= ComposerField.maxShortBytes && canSteerCurrentTurn && !steeringUnresolved
    submit.isEnabled = submit.isEnabled && steeringAttempt?.status != .requesting
    interrupt.isEnabled = !offline  // Whatever else waits for an answer, a person can stop Core.
    review.isEnabled = !sending && !offline
    let jobStopEnabled = !sending && !recording && !offline
    for button in localJobStopButtons.values { button.isEnabled = jobStopEnabled }
  }

  @objc private func sendMessage() {
    updateComposer()
    guard submit.isEnabled else { return }
    if displayedWorker != nil { showChat(manager: toManager); return }
    onCompose(input.stringValue, toManager)
  }

  /// One list under the composer.
  private var rosterTree = AgentRoster([])
  private var openDrawer: Drawer {
    if let drawer { return drawer }
    if !rosterTree.tasks.isEmpty || delegationStatus != nil { return .tasks }
    if rosterTree.sides.contains(where: { $0.running || $0.failed }) { return .sides }
    if automationProjection?.rows.contains(where: \.alert) == true { return .automations }
    return .closed
  }

  private func toggleDrawer(_ group: Drawer, keyboard: Bool = false) {
    let button: Button
    switch group {
    case .sides: button = sideToggle
    case .tasks: button = trayToggle
    case .automations: button = automationToggle
    case .experiments: button = experimentsToggle
    case .closed: return
    }
    guard !button.isHidden, button.isEnabled else { return }
    drawer = openDrawer == group ? .closed : group
    if drawer == .experiments { researchPanel.loadRhodesList() }
    selectedPath.removeAll()
    highlighted = nil
    automationDrawer.highlightedID = nil
    taskWidth = 0
    rowOrder.removeAll()
    tray.contentView.scroll(to: .zero)
    arrange()
    if keyboard && group == .automations && !automationDrawer.isHidden {
      window.makeFirstResponder(automationDrawer.focusTarget)
      automationDrawer.highlightedID = selectedAutomationID ?? automationDrawer.rowOrder.first
    } else if keyboard && !tray.isHidden {
      window.makeFirstResponder(tasks)
      let visible = rowBounds.indices.filter { tray.contentView.bounds.contains(rowBounds[$0]) }
      let running = Set(nodes.filter(\.running).map(\.id))
      highlightRow(visible.first(where: { running.contains(rowOrder[$0]) }) ?? visible.first ?? 0)
    } else if window.isKeyWindow && !sending && !recording {
      window.makeFirstResponder(input)
    }
  }

  private func highlightRow(_ index: Int) {
    guard rowOrder.indices.contains(index) else { return }
    highlighted = rowOrder[index]
    // A keyboard highlight only restyles rows: no row rebuild and no window layout.
    restyleTraySelection()
    if rowBounds.indices.contains(index) { tasks.scrollToVisible(rowBounds[index]) }
  }

  private func handleAgentKey(_ event: NSEvent) -> Bool {
    // The panel may cover the conversation, so this does not ask whether that is shown.
    if event.keyCode == 53, window.attachedSheet == nil, panelButtons.contains(where: { $0 === window.firstResponder }) {
      leavePanel()
      return true
    }
    guard window.isKeyWindow, !stage.isHidden, window.attachedSheet == nil,
          event.modifierFlags.intersection([.command, .option, .control, .shift]).isEmpty else { return false }
    if event.keyCode == 120 || event.keyCode == 99 || event.keyCode == 118 {
      let group: Drawer = event.keyCode == 120 ? .sides : event.keyCode == 99 ? .tasks : .automations
      let button = group == .sides ? sideToggle : group == .tasks ? trayToggle : automationToggle
      guard button.isEnabled, !button.isHidden else { return false }
      if !event.isARepeat { toggleDrawer(group, keyboard: true) }
      return true
    }
    if window.firstResponder === automationDrawer.focusTarget, !automationDrawer.isHidden {
      let ids = automationDrawer.rowOrder
      guard !ids.isEmpty else { return false }
      let index = automationDrawer.highlightedID.flatMap { ids.firstIndex(of: $0) } ?? 0
      switch event.keyCode {
      case 125:
        let next = ids[min(ids.count - 1, index + 1)]
        automationDrawer.highlightedID = next
        automationDrawer.scrollToRow(id: next)
      case 126:
        let prev = ids[max(0, index - 1)]
        automationDrawer.highlightedID = prev
        automationDrawer.scrollToRow(id: prev)
      case 36, 76:
        if !event.isARepeat { openAutomationDetail(ids[index]) }
      case 53:
        if selectedAutomationID != nil { closeAutomationDetail() }
        else { toggleDrawer(.automations) }
      default: return false
      }
      return true
    }
    guard window.firstResponder === tasks, !tray.isHidden else { return false }
    let index = highlighted.flatMap { rowOrder.firstIndex(of: $0) } ?? 0
    switch event.keyCode {
    case 125: highlightRow(min(rowOrder.count - 1, index + 1))
    case 126: highlightRow(max(0, index - 1))
    case 36, 76:
      if !event.isARepeat, rowOrder.indices.contains(index) { activateAgent(rowOrder[index]) }
    case 53:
      if let id = selectedPath.last { activateAgent(id) }
      else { toggleDrawer(openDrawer) }
    default: return false
    }
    return true
  }

  private func activateAgent(_ id: String) {
    guard rowOrder.contains(id) else { return }
    // Retain a single path. Opening a sibling replaces the previous branch.
    if let level = selectedPath.firstIndex(of: id) {
      selectedPath.removeSubrange(level...)
    } else {
      var path = [id]
      var seen: Set<String> = [id]
      while let node = nodes.first(where: { $0.id == path.last }), !node.side,
            rowOrder.contains(node.parent), seen.insert(node.parent).inserted {
        path.append(node.parent)
      }
      selectedPath = path.reversed()
    }
    highlighted = id
    taskWidth = 0
    arrange()
    if window.isKeyWindow { window.makeFirstResponder(tasks) }
    if let next = rowOrder.firstIndex(of: id), rowBounds.indices.contains(next) {
      tasks.scrollToVisible(rowBounds[next])
    }
  }

  /// ROOTS and every member below them.
  private func rosterMembers(_ roots: [Agent]) -> [Agent] {
    roots.flatMap { [$0] + rosterMembers(rosterTree.children[$0.id] ?? []) }
  }

  /// A drawer's heading: its name, and the one thing about its rows that matters most.
  private func face(_ button: Button, _ group: Drawer, name: String, note: String, tone: StateTone, key: String) {
    let open = openDrawer == group
    let title = NSMutableAttributedString(string: " " + name, attributes: [
      .font: NSFont.systemFont(ofSize: 13, weight: open ? .medium : .regular),
      .foregroundColor: open ? WorkspaceType.body : WorkspaceType.sidebar])
    title.append(NSAttributedString(string: note, attributes: [
      .font: NSFont.systemFont(ofSize: 13), .foregroundColor: tone == .muted ? WorkspaceType.muted : tone.color]))
    button.attributedTitle = title
    button.image = NSImage(systemSymbolName: open ? "chevron.down" : "chevron.right", accessibilityDescription: nil)?
      .withSymbolConfiguration(.init(pointSize: 10, weight: .medium))
    button.imagePosition = .imageLeading
    button.imageHugsTitle = true
    button.alignment = .left
    button.contentTintColor = WorkspaceType.muted
    button.setAccessibilityLabel((open ? "Hide " : "Show ") + name + note)
    button.setAccessibilityValue(open ? "Expanded" : "Collapsed")
    button.toolTip = name + note + key
  }

  private static func count(_ number: Int, _ name: String) -> String {
    "\(number) \(name)" + (number == 1 ? "" : "s")
  }

  private func configureToggle(_ button: Button, group: Drawer) {
    let sides = group == .sides
    let roots = sides ? rosterTree.sides : rosterTree.tasks
    let swarms = roots.filter(\.swarm).count
    let single = roots.count - swarms
    var parts = [String]()
    if single > 0 { parts.append(Self.count(single, sides ? "side agent" : "subagent")) }
    if swarms > 0 { parts.append(Self.count(swarms, "swarm")) }
    let running = link == .live ? roots.filter(\.running).count : 0
    let troubles = link == .live ? roots.compactMap(\.shownIncident).filter(\.kind.needsOwner) : []
    let waiting = (link == .live ? rosterMembers(roots).filter(\.needsApproval).count : 0) + troubles.filter(\.needsYou).count
    let refused = roots.filter(\.refused).count
    let stopped = troubles.filter { !$0.needsYou }
    let failed = roots.filter { $0.failed && !$0.refused && $0.shownIncident?.kind.needsOwner != true }.count
    let findings = sides ? roots.filter { hasNewFinding($0.id) }.count : 0
    let capacity = group == .tasks ? delegationStatus?.label : nil
    var (note, tone) = ("", StateTone.muted)
    if waiting > 0 {
      (note, tone) = (" · \(waiting) need" + (waiting == 1 ? "s" : "") + " you", .accent)
    } else if stopped.count + failed + refused > 0 {
      let causes = Set(stopped.map(\.short))
      note = (causes.count > 1 ? " · \(stopped.count) stopped" : causes.map { " · " + $0 }.joined())
        + (failed > 0 ? " · \(failed) failed" : "") + (refused > 0 ? " · \(refused) refused" : "")
      tone = failed + refused > 0 ? .err : .warn
    } else if findings > 0 {
      (note, tone) = (" · " + Self.newFindingLabel.lowercased(), .accent)
    } else if running > 0 {
      note = " · \(running) running"
    }
    if openDrawer != group, let capacity { note += " · " + capacity }
    // Without any there can still be a reason why none can start.
    face(button, group, name: parts.isEmpty ? "Subagents" : parts.joined(separator: " · "), note: note, tone: tone, key: sides ? " (F2)" : " (F3)")
    button.isEnabled = !roots.isEmpty || capacity != nil
  }

  private func configureAutomationToggle() {
    let rows = automationProjection?.rows ?? []
    let failed = rows.filter { $0.state == .failed }.count
    let stale = rows.filter { $0.state == .stale }.count
    face(automationToggle, .automations, name: Self.count(rows.count, "automation"),
         note: (failed > 0 ? " · \(failed) failed" : "") + (stale > 0 ? " · \(stale) stale" : ""),
         tone: failed > 0 ? .err : stale > 0 ? .warn : .muted, key: " (F4)")
    automationToggle.isEnabled = !rows.isEmpty
  }

  /// Stands the headings side by side and starts another line when the window is too narrow for all of them.
  /// Returns the lines used; `top` places them, and without it they are only counted.
  @discardableResult
  private func flow(_ headings: [Button], left: CGFloat, width: CGFloat, top: CGFloat? = nil) -> CGFloat {
    var (x, line) = (CGFloat(0), CGFloat(0))
    for button in headings {
      let span = min(width, ceil(button.attributedTitle.size().width) + 20)
      if x > 0, x + span > width { (x, line) = (0, line + 1) }
      if let top { button.frame = NSRect(x: left + x, y: top + line * 28, width: span, height: 28) }
      x += span + 12
    }
    return headings.isEmpty ? 0 : line + 1
  }

  private func layoutTasks(width: CGFloat, center: CGFloat, height: CGFloat, visible: Bool) -> CGFloat {
    let hasAutomations = !(automationProjection?.rows.isEmpty ?? true)
    let hasExperiments = researchHostMode == .standaloneLite && researchState.isEnabled(.rhodes)
    let hasTasks = !rosterTree.tasks.isEmpty || delegationStatus != nil
    let hasAgents = hasTasks || !rosterTree.sides.isEmpty
    let hidden = !visible || !(hasAgents || hasAutomations || hasExperiments)
    sideToggle.isHidden = hidden || rosterTree.sides.isEmpty
    trayToggle.isHidden = hidden || !hasTasks
    automationToggle.isHidden = hidden || !hasAutomations
    experimentsToggle.isHidden = hidden || !hasExperiments
    let active = openDrawer
    let right = active == .sides
    let roots = right ? rosterTree.sides : rosterTree.tasks
    let showingCapacity = !hidden && active == .tasks && delegationStatus != nil
    let showingAgentTray = !hidden && (active == .tasks || active == .sides) && (!roots.isEmpty || showingCapacity)
    delegationNotice.isHidden = !showingCapacity
    if showingCapacity, let status = delegationStatus {
      let title = [status.label, status.recovery].filter { !$0.isEmpty }.joined(separator: " · ")
      delegationNotice.stringValue = title
      delegationNotice.setAccessibilityLabel(title)
      delegationNotice.toolTip = title
    }
    let showingAutomations = !hidden && active == .automations && hasAutomations
    let showingExperiments = !hidden && active == .experiments && hasExperiments
    tray.isHidden = !showingAgentTray
    automationDrawer.isHidden = !showingAutomations
    experimentsDrawer.isHidden = !showingExperiments
    guard !hidden else { return 0 }
    let left = center - width / 2
    if hasAgents {
      configureToggle(trayToggle, group: .tasks)
      configureToggle(sideToggle, group: .sides)
    }
    if hasAutomations { configureAutomationToggle() }
    if hasExperiments {
      let trials = experimentsDrawer.trials.count
      face(experimentsToggle, .experiments, name: "Experiments", note: trials > 0 ? " · \(trials)" : "", tone: .muted, key: "")
    }
    if showingAgentTray && (taskWidth != width || lastRailVisibility != hasRail) {
      reconcileRows(roots, width: width, right: right)
    }
    let maxListHeight: CGFloat = height < 540 ? 84 : 194
    let capacityHeight: CGFloat = showingCapacity ? 22 : 0
    let trayH: CGFloat = showingAgentTray ? min(tasks.frame.height, maxListHeight - capacityHeight) : 0
    let shownHeight: CGFloat
    if showingAutomations { shownHeight = automationDrawer.preferredHeight(maxHeight: maxListHeight) }
    else if showingExperiments { shownHeight = experimentsDrawer.preferredHeight(maxHeight: maxListHeight) }
    else { shownHeight = trayH + capacityHeight }
    let headings = [trayToggle, sideToggle, automationToggle, experimentsToggle].filter { !$0.isHidden }
    let lines = flow(headings, left: left + 8, width: width - 16)
    let top = height - shownHeight - 14 - lines * 28
    flow(headings, left: left + 8, width: width - 16, top: top)
    let content = NSRect(x: left, y: height - 12 - shownHeight, width: width, height: shownHeight)
    if showingAutomations {
      automationDrawer.frame = content
      automationDrawer.layoutSubtreeIfNeeded()
    } else if showingExperiments {
      experimentsDrawer.frame = content
      experimentsDrawer.layoutSubtreeIfNeeded()
    } else {
      if showingCapacity {
        delegationNotice.frame = NSRect(x: left + 12, y: content.minY, width: max(0, width - 24), height: capacityHeight)
      }
      tray.frame = NSRect(x: left, y: content.maxY - trayH, width: width, height: trayH)
      let now = Date()
      for (clock, start) in clockLabels { clock.stringValue = Self.duration(max(0, Int(now.timeIntervalSince(start)))) }
    }
    return height - top - 8
  }

  private static func duration(_ seconds: Int) -> String {
    if seconds < 60 { return "\(seconds)s" }
    return seconds < 3600 ? "\(seconds / 60)m \(seconds % 60)s" : "\(seconds / 3600)h \(seconds / 60 % 60)m"
  }

  /// Lays out tray rows by agent id: unchanged rows only move, changed rows restyle in place,
  /// and only rows that appeared or disappeared are added or removed.
  private func reconcileRows(_ roots: [Agent], width: CGFloat, right: Bool) {
    taskWidth = width
    let offset = tray.contentView.bounds.origin.y
    tray.setAccessibilityLabel(right ? "Side agent activity" : "Subagents and swarms")
    placedExtras.removeAll()
    tasks.branches = NSBezierPath()
    rowOrder.removeAll()
    clockLabels.removeAll()
    rowBounds.removeAll()
    var y: CGFloat = 0
    var placed = Set<String>()
    func add(_ siblings: [Agent], depth: Int) {
      var centers = [CGFloat]()
      for node in siblings where placed.insert(node.id).inserted {
        let start = y
        centers.append(y + 16)
        rowOrder.append(node.id)
        let children = rosterTree.children[node.id] ?? []
        placeAgentRow(node, children: children.count, width: width, y: y, depth: depth)
        y += 32
        let expanded = selectedPath.contains(node.id)
        let shape = ["\(width)", "\(depth)"]
        if selectedPath.last == node.id && !node.swarm {
          let fields = settingsFields(node)
          let top = y
          y += placeExtra("settings." + node.id, spec: shape + fields.flatMap { [$0.0, $0.1] }, y: top) {
            addAgentSettings(fields, width: width, y: top, depth: depth)
          }
        }
        if expanded && children.isEmpty {
          let open = besideCore(node)
          let summary = readoutSummary(node)
          let top = y
          y += placeExtra("readout." + node.id, spec: shape + ["\(open)", summary, node.name], y: top) {
            addReadout(node, opens: !open, summary: summary, width: width, y: top, depth: depth)
            return open && summary.isEmpty ? 0 : 44
          }
        }
        rowBounds.append(NSRect(x: 0, y: start, width: 1, height: y - start))
        if expanded && !children.isEmpty { add(children, depth: depth + 1) }
      }
      if depth > 0, let top = centers.first, let last = centers.last {
        tasks.branch(x: 15 + CGFloat(min(depth, 4) - 1) * 24, top: top - 16, last: last, rows: centers)
      }
    }
    add(roots, depth: 0)
    for id in trayRows.keys where !placed.contains(id) {
      trayRows.removeValue(forKey: id)?.view.removeFromSuperview()
    }
    for key in trayExtras.keys where !placedExtras.contains(key) {
      trayExtras.removeValue(forKey: key)?.views.forEach { $0.removeFromSuperview() }
    }
    let h = y
    if tasks.frame.size != NSSize(width: width, height: h) {
      tasks.frame = NSRect(x: 0, y: 0, width: width, height: h)
    }
    tasks.needsDisplay = true
    let target = min(offset, max(0, h - tray.contentSize.height))
    if target != offset {
      tray.contentView.scroll(to: NSPoint(x: 0, y: target))
      tray.reflectScrolledClipView(tray.contentView)
    }
  }

  /// Keeps an expanded row's extra views when their spec is unchanged, moving them to `y`; otherwise rebuilds them.
  private func placeExtra(_ key: String, spec: [String], y: CGFloat, build: () -> CGFloat) -> CGFloat {
    placedExtras.insert(key)
    if let cached = trayExtras[key], cached.spec == spec {
      let dy = y - cached.y
      if dy != 0 { cached.views.forEach { $0.frame.origin.y += dy } }
      trayExtras[key] = (spec, cached.views, y, cached.height)
      return cached.height
    }
    trayExtras.removeValue(forKey: key)?.views.forEach { $0.removeFromSuperview() }
    let before = tasks.subviews.count
    let height = build()
    let views = Array(tasks.subviews.dropFirst(before))
    views.forEach { $0.identifier = Self.trayExtra }
    trayExtras[key] = (spec, views, y, height)
    return height
  }

  /// Whether a tray row is drawn as selected: highlighted by keyboard, inspected, expanded or open beside Core.
  private func traySelected(_ id: String) -> Bool {
    highlighted == id || selectedPath.contains(id) || sideID == id
  }

  /// Restyles tray rows for a new keyboard highlight without rebuilding rows or laying out the window.
  private func restyleTraySelection() {
    for (id, entry) in trayRows { entry.view.setSelected(traySelected(id)) }
  }

  private func agentSummary(_ node: Agent) -> String {
    Self.agentPreview(rawAgentSummary(node))
  }

  private func rawAgentSummary(_ node: Agent) -> String {
    guard node.side else { return node.summary }
    if hasNewFinding(node.id), let finding = conversations[node.id]?.last(where: { $0.role == .agent }) {
      return finding.brief ?? finding.text
    }
    let summary = node.summary
    if node.running && !summary.isEmpty { return summary }
    // A background check can update the TUI's inference summary without posting a reply.
    if node.running || (node.status == "Ready" && (summary.isEmpty || summary == "quiet check")) {
      let role: Message.Role = node.running ? .user : .agent
      if let entry = conversations[node.id]?.last(where: { $0.role == role }) {
        return entry.brief ?? entry.text
      }
    }
    return summary == "quiet check" ? "" : summary
  }

  private func settingsFields(_ node: Agent) -> [(String, String)] {
    let reservedModel = node.settings["model"]
    let model = reservedModel ?? sideModels[node.id] ?? "—"
    let hasReservedModel = reservedModel.map { !$0.isEmpty && $0 != "—" } ?? false
    let effort = node.settings["effort"] ?? (hasReservedModel ? "default" : "—")
    let fields = [
      ("Model", WorkspaceType.modelName(model)),
      ("Effort", effort.capitalized),
      ("Service tier", (node.settings["service_tier"] ?? "—").capitalized),
      ("Harness", node.settings["harness"] ?? "—"),
    ]
    return fields
  }

  /// Where the words of an agent row start, and where its columns end.
  private static func rowEdges(depth: Int, width: CGFloat) -> (start: CGFloat, end: CGFloat) {
    (8 + CGFloat(min(depth, 4)) * 24, width - 8)
  }

  private func addAgentSettings(_ fields: [(String, String)], width: CGFloat, y: CGFloat, depth: Int) -> CGFloat {
    let (start, end) = Self.rowEdges(depth: depth, width: width)
    var x = start
    var top = y + 4
    for (name, value) in fields {
      let field = label("")
      let text = NSMutableAttributedString(string: name + "  ", attributes: [
        .font: NSFont.systemFont(ofSize: 12), .foregroundColor: WorkspaceType.muted,
      ])
      text.append(NSAttributedString(string: value, attributes: [
        .font: NSFont.systemFont(ofSize: 12, weight: .regular), .foregroundColor: WorkspaceType.sidebar,
      ]))
      field.attributedStringValue = text
      field.lineBreakMode = .byTruncatingTail
      field.toolTip = name + " · " + value
      field.setAccessibilityLabel(name)
      let span = min(ceil(field.intrinsicContentSize.width) + 4, max(1, end - start))
      if x > start && x + span > end {
        x = start
        top += 20
      }
      field.frame = NSRect(x: x, y: top, width: span, height: 17)
      field.identifier = Self.trayExtra
      tasks.addSubview(field)
      x += span + 16
    }
    return top + 20 - y
  }

  /// The session of this agent is open beside the conversation. It closes there, at its own head.
  private func besideCore(_ node: Agent) -> Bool { sideID == node.id && hasRail }

  private func readoutSummary(_ node: Agent) -> String {
    let baseSummary = agentSummary(node)
    let provenanceText = node.side ? node.provenanceLabels().joined(separator: " · ") : ""
    return [provenanceText, baseSummary].filter { !$0.isEmpty }.joined(separator: " · ")
  }

  private func addReadout(_ node: Agent, opens: Bool, summary: String, width: CGFloat, y: CGFloat, depth: Int) {
    let (start, end) = Self.rowEdges(depth: depth, width: width)
    let title = "Open session"
    let action = Button(title) { [weak self] in self?.followAssignment(node.id) }
    action.controlSize = .small
    action.font = .systemFont(ofSize: 11, weight: .medium)
    let actionName = title + " · " + node.name
    action.setAccessibilityTitle(actionName)
    action.setAccessibilityLabel(actionName)
    action.setAccessibilityIdentifier("agent.readout." + node.id)
    let actionWidth = ceil(action.intrinsicContentSize.width) + 8
    action.frame = NSRect(x: end - actionWidth, y: y + 4, width: actionWidth, height: 24)
    action.identifier = Self.trayExtra
    if opens { tasks.addSubview(action) }
    guard !summary.isEmpty else { return }
    let detail = NSTextField(wrappingLabelWithString: summary)
    detail.maximumNumberOfLines = 2
    detail.font = .systemFont(ofSize: 13)
    detail.textColor = WorkspaceType.sidebar
    detail.lineBreakMode = .byWordWrapping
    detail.cell?.truncatesLastVisibleLine = true
    detail.frame = NSRect(x: start, y: y + 3, width: max(0, end - start - (opens ? actionWidth + 8 : 0)), height: 36)
    detail.identifier = Self.trayExtra
    tasks.addSubview(detail)
  }

  /// What the app may say about NODE now: while the session is away, a state that can still change is only the last report.
  private func shownState(_ node: Agent) -> AgentState {
    link == .live || node.settled ? node.state : .off(link.word)
  }

  private func agentRowSpec(_ node: Agent, children: Int, width: CGFloat, depth: Int) -> TrayRowSpec {
    let expanded = selectedPath.contains(node.id)
    let suffix = children == 0 ? "" : " (+\(children)) " + (expanded ? "⌄" : "›")
    let name = node.name + suffix
    let newFinding = link == .live && node.side && hasNewFinding(node.id)
    // A closed swarm speaks for its members, so a member that waits is never out of sight.
    let waits = !expanded && AgentRoster.waits(node, rosterTree.children)
    let state = link != .live ? shownState(node) : waits ? .needsYou : newFinding ? .finding : node.state
    let summary = agentSummary(node)
    let detail = [name, state.word, summary].filter { !$0.isEmpty }.joined(separator: " · ")
    let inset = CGFloat(min(depth, 4)) * 24
    let span = width - inset
    let showsClock = (link == .live || node.settled) && span > 285 && (node.elapsed != nil || (node.running && node.started != nil))
    return TrayRowSpec(name: name, state: state, detail: detail, caption: expanded && children == 0 ? "" : summary,
                       x: inset, span: span, elapsed: node.elapsed, started: node.started, showsClock: showsClock)
  }

  /// Places one tray row. An existing row for the agent is moved and restyled in place; a new row is created once.
  private func placeAgentRow(_ node: Agent, children: Int, width: CGFloat, y: CGFloat, depth: Int) {
    let spec = agentRowSpec(node, children: children, width: width, depth: depth)
    let frame = NSRect(x: spec.x, y: y, width: spec.span, height: 32)
    let selected = traySelected(node.id)
    if let entry = trayRows[node.id] {
      if entry.view.frame != frame { entry.view.frame = frame }
      entry.view.setSelected(selected)
      if entry.spec == spec {
        if let clock = entry.clock, spec.elapsed == nil, let start = spec.started { clockLabels.append((clock, start)) }
        return
      }
      entry.view.resetAgent(name: spec.name, detail: spec.detail)
      let clock = decorateAgentRow(entry.view, spec: spec)
      trayRows[node.id] = (spec, entry.view, clock)
      return
    }
    let id = node.id
    let row = WorkspaceRow(spec.name, icon: "", selected: selected, detail: spec.detail) { [weak self] in
      self?.activateAgent(id)
    }
    row.frame = frame
    row.setAccessibilityLabel(spec.detail)
    let clock = decorateAgentRow(row, spec: spec)
    tasks.addSubview(row)
    trayRows[id] = (spec, row, clock)
  }

  /// Adds the state mark, the clock and the summary to an agent row; returns the clock when it ticks.
  private func decorateAgentRow(_ row: WorkspaceRow, spec: TrayRowSpec) -> NSTextField? {
    let state = StateBadge(spec.state)
    state.identifier = WorkspaceRow.agentDecoration
    let column = min(StateBadge.column, spec.span * 0.4)
    state.frame = NSRect(x: spec.span - column, y: 0, width: column, height: row.bounds.height)
    state.standAtEnd(on: row.baseline)
    row.addSubview(state)
    var end = state.frame.minX - 12
    var ticking: NSTextField?
    if spec.showsClock {
      let clock = label("", secondary: true)
      clock.identifier = WorkspaceRow.agentDecoration
      clock.font = .monospacedDigitSystemFont(ofSize: 12, weight: .regular)
      clock.alignment = .right
      clock.stringValue = "0"
      clock.stand(on: row.baseline, x: end - 60, width: 60)
      if let ms = spec.elapsed { clock.stringValue = Self.duration(ms / 1000) }
      else if let start = spec.started {
        clockLabels.append((clock, start))
        ticking = clock
      }
      row.addSubview(clock)
      end = clock.frame.minX - 12
    }
    row.setAgentCaption(summary: spec.caption, available: end)
    return ticking
  }

  private func layoutLocalJobs(width: CGFloat, visible: Bool) -> CGFloat {
    let active = activeLocalJobs
    guard visible, !active.isEmpty, width > 0 else {
      localJobsBar.isHidden = true
      if !localJobStopButtons.isEmpty {
        localJobStopButtons.removeAll()
        localJobsBar.subviews.forEach { $0.removeFromSuperview() }
      }
      return 0
    }
    localJobsBar.isHidden = false
    let shown = Array(active.prefix(3))
    let overflow = active.count - shown.count
    let rowHeight: CGFloat = 32
    let gap: CGFloat = 4
    let totalHeight = CGFloat(shown.count) * rowHeight + CGFloat(max(0, shown.count - 1)) * gap
      + (overflow > 0 ? 18 : 0)
    if localJobsWidth != width || localJobsBar.subviews.isEmpty {
      localJobsWidth = width
      localJobStopButtons.removeAll()
      localJobsBar.subviews.forEach { $0.removeFromSuperview() }
      var rowY: CGFloat = 0
      let stopEnabled = !sending && !recording && !offline
      for job in shown {
        let card = WorkspaceCanvas(frame: NSRect(x: 0, y: rowY, width: width, height: rowHeight))
        card.wantsLayer = true
        card.layer?.cornerRadius = 8
        card.layer?.borderWidth = 1
        card.layer?.backgroundColor = NSColor.controlBackgroundColor.cgColor
        card.layer?.borderColor = NSColor.labelColor.withAlphaComponent(0.12).cgColor
        let mark = link != .live ? "◇" : job.stopping ? "⏸" : "◆"
        let parts = [job.title, link == .live ? job.statusLabel : link.word, job.detail].filter { !$0.isEmpty }
        let line = label(mark + "  " + parts.joined(separator: " · "))
        line.font = .systemFont(ofSize: 12, weight: .medium)
        line.textColor = job.stopping || link != .live ? WorkspaceType.muted : WorkspaceType.sidebar
        line.lineBreakMode = .byTruncatingTail
        line.setAccessibilityLabel(parts.joined(separator: " · "))
        let stopReserved: CGFloat = job.canStop ? 72 : 12
        line.frame = NSRect(x: 10, y: 7, width: max(0, width - stopReserved - 10), height: 18)
        card.addSubview(line)
        if job.canStop {
          let stopBtn = Button("Stop") { [weak self] in
            guard let self, !self.offline, !self.sending, !self.recording else { return }
            self.onControl("desktop-job-stop", ["job": job.id, "operation": job.operation])
          }
          stopBtn.controlSize = .small
          stopBtn.refusesFirstResponder = false
          let stopLabel = "Stop " + job.title
          stopBtn.setAccessibilityLabel(stopLabel)
          stopBtn.setAccessibilityTitle(stopLabel)
          stopBtn.setAccessibilityIdentifier("local.job.stop." + job.id)
          stopBtn.toolTip = stopLabel
          stopBtn.isEnabled = stopEnabled
          stopBtn.frame = NSRect(x: width - 64, y: 5, width: 56, height: 22)
          card.addSubview(stopBtn)
          localJobStopButtons[job.id] = stopBtn
        }
        localJobsBar.addSubview(card)
        rowY += rowHeight + gap
      }
      if overflow > 0 {
        let more = label("+\(overflow) more", secondary: true)
        more.font = .systemFont(ofSize: 11)
        more.frame = NSRect(x: 10, y: rowY, width: max(0, width - 20), height: 16)
        localJobsBar.addSubview(more)
      }
    }
    return totalHeight
  }

  /// The room the approval card takes between the conversation and the composer.
  private var approvalReserve: CGFloat = 0

  /// Composer neighbours whose visibility follows the draft text or live turn state; frames hang off `composer`.
  private func placeComposerActions() {
    let composerHome = !stage.isHidden
    restore.isHidden = !composerHome || !input.stringValue.isEmpty || approval != nil || coreTurn != nil
      || displayedWorker != nil || entries.last?.end == nil
    queueStatus.isHidden = !composerHome || toManager || queueStatus.stringValue.isEmpty || approval != nil
    queueStatus.frame = NSRect(x: composer.frame.minX + 5, y: composer.frame.minY - 25, width: 96, height: 20)
    interrupt.isHidden = !composerHome || toManager || coreTurn == nil
    steer.isHidden = interrupt.isHidden || !canSteerCurrentTurn || input.stringValue.isEmpty
    steeringStatus.isHidden = !composerHome || toManager || approval != nil || steeringStatus.stringValue.isEmpty
    resumeProvider.isHidden = !composerHome || pausedProvider == nil || approval != nil || displayedWorker != nil
      || !restore.isHidden
    sendAgain.isHidden = !composerHome || toManager || unanswered == nil || !input.stringValue.isEmpty || approval != nil
      || coreTurn != nil || displayedWorker != nil || !resumeProvider.isHidden
    let resumeX: CGFloat = queueStatus.isHidden ? 0 : 103
    signIn.isHidden = !composerHome || toManager || approval != nil || coreTurn != nil || displayedWorker != nil
      || !resumeProvider.isHidden || !sendAgain.isHidden
      || !(authCoordinator.isSigningIn || entries.last?.text == Message.signInRequired && entries.last?.role == .activity)
    let resumeRoom: CGFloat = !resumeProvider.isHidden ? 84 : !sendAgain.isHidden ? 104 : signIn.isHidden ? 0 : 124
    resumeProvider.frame = NSRect(x: composer.frame.minX + resumeX, y: composer.frame.minY - 28, width: 76, height: 24)
    sendAgain.frame = NSRect(origin: resumeProvider.frame.origin, size: NSSize(width: 96, height: 24))
    signIn.frame = NSRect(origin: resumeProvider.frame.origin, size: NSSize(width: 116, height: 24))
    if !offline && !isUnconnected {
      // The answer to a press stands in the middle of the same line.
      let side = resumeRoom == 0 ? 0 : resumeX + resumeRoom
      notice.frame.origin.x = composer.frame.minX + side
      notice.frame.size.width = max(0, composer.frame.width - 2 * side)
    }
    steeringStatus.frame = NSRect(x: composer.frame.minX + 103 + resumeRoom, y: composer.frame.minY - 25,
      width: max(0, composer.frame.width - (steer.isHidden ? 150 : 275) - resumeRoom), height: 20)
    let replacingSend = !interrupt.isHidden && input.stringValue.isEmpty
    submit.isHidden = replacingSend
    interrupt.frame = replacingSend ? submit.frame.offsetBy(dx: composer.frame.minX, dy: composer.frame.minY)
      : NSRect(x: composer.frame.maxX - 36, y: composer.frame.minY - approvalReserve - 32, width: 32, height: 30)
    steer.frame = interrupt.frame.offsetBy(dx: -116, dy: 0)
    steer.frame.size.width = 116
  }

  /// A layer keeps the color it was given, so colors are read under the window's own appearance: an
  /// update from the runtime arrives outside any AppKit pass.
  private func arrange() {
    window.effectiveAppearance.performAsCurrentDrawingAppearance { arrangeViews() }
  }

  /// The account and the usage ring at the foot of this view's own sidebar. In the one window its shell places them.
  private func placeAccount(height: CGFloat) {
    guard usage.superview === root else { return }
    for view in [settingsRow, usage] { view.isHidden = !hasSidebar }
    settingsRow.frame = NSRect(x: 10, y: height - 48, width: sidebarWidth - 135, height: 33)
    usage.frame = NSRect(x: sidebarWidth - 119, y: height - 48, width: 34, height: 33)
  }

  private func arrangeViews() {
    guard root.bounds.width > 0, root.bounds.height > 0 else { return }
    defer { arrangedChat = chatArrangeKey }
    if menu.frame.width != sidebarWidth { buildMenu() }
    let width = root.bounds.width - (hasRail ? railWidth : 0)
    let x = hasSidebar ? sidebarWidth : 0
    let height = root.bounds.height
    let y: CGFloat = 45
    sidebar.isHidden = !hasSidebar

    for view in [agents, railLine, agentTitle] { view.isHidden = !hasRail }
    railLine.frame = NSRect(x: width, y: 0, width: 1, height: height)
    agentTitle.frame = NSRect(x: width + 20, y: 15, width: 170, height: 20)
    for v in [sidebarBack, brand, findButton] { v.isHidden = !hasSidebar }
    placeAccount(height: height)
    let findLabel = searching ? "Close search" : "Search threads"
    findButton.symbol(searching ? "xmark" : "magnifyingglass", help: findLabel, size: 14)
    findButton.setAccessibilityLabel(findLabel)
    findButton.frame = NSRect(x: sidebarWidth - 47, y: 52, width: 34, height: 34)
    search.isHidden = !hasSidebar || !searching
    sidebarBack.frame = NSRect(x: 0, y: 0, width: sidebarWidth, height: height)
    search.frame = NSRect(x: 16, y: 94, width: sidebarWidth - 32, height: 26)
    let menuTop: CGFloat = searching ? 128 : 90
    sidebar.frame = NSRect(x: 0, y: menuTop, width: sidebarWidth, height: max(0, height - menuTop - 56))
    splitLine.isHidden = !hasSidebar
    splitLine.frame = NSRect(x: x - 1, y: 0, width: 1, height: height)
    bar.frame = NSRect(x: x, y: 0, width: max(0, usableWidth), height: y)
    let covered = panelCovers
    for v in [bar, header, hide, railToggle, voice] as [NSView] { v.isHidden = covered }
    toggle.isHidden = unifiedHosted || covered
    toggle.frame = NSRect(x: 88, y: 6, width: 32, height: 32)
    let start = hasSidebar ? x + 16 : (unifiedHosted ? 16 : 128)
    header.frame = NSRect(x: start, y: 14, width: max(0, width - start - 190), height: 18)
    panelsButton.isHidden = hasSidebar || covered || chips.isEmpty
    let panelsRoom: CGFloat = panelsButton.isHidden ? 0 : 35
    let tools = (hasSidebar ? [hide, railToggle] : [hide, railToggle, voice])
      + (panelsButton.isHidden ? [] : [panelsButton]) + [layout, stop]
    for (i, button) in tools.enumerated() {
      button.frame = NSRect(x: width - 44 - CGFloat(i) * 35, y: 6, width: 32, height: 32)
    }
    voice.title = hasSidebar ? Self.voiceLabel : ""
    voice.imagePosition = hasSidebar ? .imageLeading : .imageOnly
    if hasSidebar {
      voice.frame = NSRect(x: sidebarWidth - 82, y: height - 49, width: 72, height: 33)
    }
    let hasCode = !covered && code.running && showCode && (embedded == nil || (canSplit && showBoth))
    let hasPanel = !covered && embedded != nil
    let paired = hasPanel && canSplit && showBoth && (current != nil || hasCode)
    let border = x + min(max(360, floor(usableWidth * split)), usableWidth - 340)
    layout.isHidden = !hasPanel || !canSplit || (current == nil && !code.running)
    layout.toolTip = canSplit ? (paired ? "Focus panel" : "Split view") : (hasCode ? "Show panel" : "Show coding")
    layout.setAccessibilityLabel(layout.toolTip)
    stop.isHidden = !hasCode
    if layout.isHidden { stop.frame = layout.frame }
    stage.isHidden = covered || hasCode || (hasPanel && !paired)
    stage.frame = NSRect(x: x, y: y, width: max(0, paired ? border - x : usableWidth), height: max(0, height - y))
    let home = !stage.isHidden
    terminal.isHidden = current == nil || covered
    terminal.frame = NSRect(x: width - 148, y: 6, width: 32, height: 32)
    let terminalMode = home && !hasPanel
    terminal.symbol(terminalMode ? "terminal" : "bubble.left", help: terminalMode ? "Terminal" : "Conversation", size: 14)
    if !home || hasPanel { terminal.frame.origin.x = width - (layout.isHidden ? 183 : 218) }
    terminal.setAccessibilityLabel(terminalMode ? "Terminal" : "Conversation")
    terminal.frame.origin.x += (hasSidebar ? 35 : 0) - panelsRoom
    let shortcutEnd = terminal.isHidden ? width - (hasSidebar ? 79 : 114) - panelsRoom : terminal.frame.minX
    managerShortcut.isHidden = toManager || hasRail || !home || hasPanel || shortcutEnd - start < 195
    managerShortcut.frame = NSRect(x: shortcutEnd - 82, y: 7, width: 79, height: 31)
    header.frame.size.width = max(0, (managerShortcut.isHidden ? terminal.frame.minX : managerShortcut.frame.minX) - start - 8)
    let empty = entries.isEmpty
    if empty {
      project.stringValue = current == nil ? "What are we working on?" : ""
    }

    project.isHidden = !empty
    line.isHidden = !empty
    scroll.isHidden = empty
    let cw = max(0, min(768, stage.bounds.width - 36))
    arrangedDrafts.mainWidth = max(1, cw - 32)
    arrangedDrafts.main = Self.draftHeight(input, width: arrangedDrafts.mainWidth)
    let extra: CGFloat = input.isHidden ? 0 : min(max(0, arrangedDrafts.main - 36), max(0, min(96, height - 485)))
    let trayUsed = layoutTasks(width: cw, center: x + stage.bounds.midX, height: height, visible: home)
    arrangedTray = TrayLayout(width: cw, center: x + stage.bounds.midX, height: height, visible: home, used: trayUsed)
    let localJobsH = layoutLocalJobs(width: cw, visible: home)
    let localJobsReserve: CGFloat = localJobsH > 0 ? localJobsH + 8 : 0
    let bottom = height - trayUsed
    approvalCard.isHidden = !home || approval == nil
    // The request takes what it needs while some of the conversation still shows, and scrolls after that.
    let approvalRoom = bottom - y - 151 - extra - localJobsReserve - 8 - 64
    approvalReserve = approvalCard.isHidden ? 0 : approvalCard.height(width: cw, room: approvalRoom) + 8
    let chatHeight = max(1, bottom - y - 151 - extra - localJobsReserve - approvalReserve)
    // A list changing height should not pull the latest reply below the fold.
    // Leave an older reading position or a newly arriving turn to layoutMessages.
    let anchorLatest = scroll.frame.height != chatHeight && scroll.frame.width == stage.bounds.width
      && displayedWidth == scroll.contentSize.width && atLatest
    scroll.frame = NSRect(x: 0, y: 0, width: stage.bounds.width, height: chatHeight)
    conversationHead.frame = NSRect(x: 0, y: 0, width: stage.bounds.width, height: ConversationEdge.height)
    conversationFoot.frame = conversationHead.frame.offsetBy(dx: 0, dy: max(0, chatHeight - ConversationEdge.height))
    if home && !empty {
      layoutMessages()
      if anchorLatest { scrollToLatest() }
    }
    jump.frame = NSRect(x: stage.bounds.midX - 12, y: scroll.frame.maxY + 2, width: 24, height: 24)
    jump.layer?.backgroundColor = NSColor.controlBackgroundColor.cgColor
    updateJump()
    let cx = stage.bounds.midX, cy = scroll.frame.midY + 38
    project.frame = NSRect(x: 12, y: cy - 61, width: max(0, stage.bounds.width - 24), height: 36)
    line.frame = NSRect(x: 14, y: cy - 23, width: max(0, stage.bounds.width - 28), height: 20)
    composer.isHidden = !home
    notice.isHidden = !home
    let welcome = empty && current == nil && !sending && localJobsH == 0 && height >= 525
    let composerY = welcome ? floor(height * 0.46) - extra / 2 : bottom - 117 - extra
    if welcome {
      // The notice has its own line between these two and the field.
      project.frame.origin.y = composerY - y - 83
      line.frame.origin.y = composerY - y - 44
    }
    let moved = landing != welcome
    landing = welcome
    composer.frame = NSRect(x: x + cx - cw/2, y: composerY, width: cw, height: 101 + extra)
    let above = composer.frame.minY - approvalReserve
    approvalCard.frame = NSRect(x: composer.frame.minX, y: above, width: cw, height: max(0, approvalReserve - 8))
    if localJobsH > 0 {
      localJobsBar.frame = NSRect(x: composer.frame.minX, y: above - 36 - localJobsH,
                                  width: cw, height: localJobsH)
    }
    if moved {
      appear(composer)
      if welcome { appear(project) }
    }
    resumeSession.isHidden = !home || !offline
    reconnect.isHidden = !home || offline || !isUnconnected
    let hasAction = offline || isUnconnected
    let gap: CGFloat = hasAction ? 108 : 0
    notice.alignment = hasAction ? .right : .center
    let messageWidth = hasAction ? min(cw - gap, (cw + notice.intrinsicContentSize.width - gap) / 2) : cw
    notice.frame = NSRect(x: composer.frame.minX, y: above - 24, width: messageWidth, height: 20)
    resumeSession.frame = NSRect(x: notice.frame.maxX + 6, y: notice.frame.minY - 4, width: 100, height: 24)
    reconnect.frame = NSRect(x: notice.frame.maxX + 6, y: notice.frame.minY - 4, width: 80, height: 24)
    composer.layer?.backgroundColor = NSColor.controlBackgroundColor.cgColor
    composer.showEdge()
    input.frame = NSRect(x: 16, y: 17, width: max(0, cw - 32), height: 37 + extra)
    pendingHint.isHidden = !input.isHidden
    pendingHint.stringValue = input.placeholderString ?? ""
    pendingHint.frame = input.frame
    plus.frame = NSRect(x: 9, y: 55 + extra, width: 31, height: 34)
    shield.frame = NSRect(x: 43, y: 64 + extra, width: 15, height: 16)
    let policyWidth = min(110, ceil(access.intrinsicContentSize.width) + 4)
    let modelWidth = ceil(modelLabel.intrinsicContentSize.width) + 6
    // No permission label until the runtime reports the mode: the shield alone, never a blank label.
    access.isHidden = access.stringValue.isEmpty || cw < 170 + policyWidth + modelWidth
    access.frame = NSRect(x: 62, y: 64 + extra, width: policyWidth, height: 18)
    permissionButton.frame = NSRect(x: 38, y: 55 + extra, width: 25 + (access.isHidden ? 0 : policyWidth), height: 34)
    let left: CGFloat = access.isHidden ? 66 : 74 + policyWidth
    composerChip?.isHidden = current == nil || toManager
    let chipFloor: CGFloat = composerChip?.isHidden == false ? 32 : 0
    let span = max(0, min(modelWidth, cw - 92 - left - chipFloor))
    modelLabel.frame = NSRect(x: cw - 92 - span, y: 55 + extra, width: span, height: 34)
    if let chip = composerChip {
      let room = max(0, modelLabel.frame.minX - left - 8)
      chip.iconOnly = room < chip.wordsWidth + 40
      chip.frame = NSRect(x: left, y: 55 + extra, width: min(room, chip.iconOnly ? 28 : chip.wordsWidth), height: 34)
    }
    microphone.frame = NSRect(x: cw - 86, y: 55 + extra, width: 36, height: 34)
    submit.frame = NSRect(x: cw - 48, y: 52 + extra, width: 40, height: 40)
    agents.frame = NSRect(x: width, y: y, width: railWidth, height: height - y)
    let chatting = hasRail && sideID != nil
    let inspectingAutomation = hasRail && !chatting && selectedAutomationID != nil
    let inspectingResearch = hasRail && !chatting && !inspectingAutomation && activeResearchSurface != nil
    let inspectingPortals = hasRail && !chatting && !inspectingAutomation && !inspectingResearch && portalsOpen
    agents.isHidden = !hasRail || chatting || inspectingAutomation || inspectingResearch || inspectingPortals
    automationDetail.isHidden = !inspectingAutomation
    closeAutomation.isHidden = !inspectingAutomation
    researchPanel.isHidden = !inspectingResearch
    closeResearch.isHidden = !inspectingResearch
    portalsPanel.isHidden = !inspectingPortals
    closePortals.isHidden = !inspectingPortals
    if inspectingAutomation {
      closeAutomation.frame = NSRect(x: width + railWidth - 40, y: 9, width: 28, height: 28)
      agentTitle.frame = NSRect(x: width + 20, y: 15, width: railWidth - 68, height: 20)
      automationDetail.frame = NSRect(x: width, y: y, width: railWidth, height: max(1, height - y))
      automationDetail.layoutSubtreeIfNeeded()
    } else if inspectingResearch {
      closeResearch.frame = NSRect(x: width + railWidth - 40, y: 9, width: 28, height: 28)
      agentTitle.frame = NSRect(x: width + 20, y: 15, width: railWidth - 68, height: 20)
      researchPanel.frame = NSRect(x: width, y: y, width: railWidth, height: max(1, height - y))
      researchPanel.layoutSubtreeIfNeeded()
    } else if inspectingPortals {
      closePortals.frame = NSRect(x: width + railWidth - 40, y: 9, width: 28, height: 28)
      agentTitle.frame = NSRect(x: width + 20, y: 15, width: railWidth - 68, height: 20)
      portalsPanel.frame = NSRect(x: width, y: y, width: railWidth, height: max(1, height - y))
      portalsPanel.layoutSubtreeIfNeeded()
    }
    if !chatting && playbookPanel.isShown { playbookPanel.close() }
    for v in [history, sideRule, sideStatus, sideBox, back, stateScroll, stateToggle, stateReason, recoverAgent, switchAgent, playbookButton, stopAgent, agentSettings] as [NSView] {
      v.isHidden = !chatting
    }
    if chatting {
      back.frame = NSRect(x: width + railWidth - 40, y: 9, width: 28, height: 28)
      let historyY = arrangeAgentState(left: width, top: y, available: height - y)
      let following = sideTranscript.frame.height - history.contentView.bounds.maxY < 24
      let oldHeight = history.frame.height
      sideRule.frame = NSRect(x: width + 16, y: historyY - 1, width: railWidth - 32, height: 1)
      let draftWidth = railWidth - 52
      arrangedDrafts.sideWidth = draftWidth
      arrangedDrafts.side = Self.draftHeight(sideInput, width: draftWidth)
      let growth = min(96, max(0, arrangedDrafts.side - 36), max(0, height - historyY - 240))
      sideBox.isHidden = !hasSideField
      let note = sideNote
      sideStatus.isHidden = note.words.isEmpty
      sideStatus.stringValue = note.words
      sideStatus.textColor = note.tone.color
      sideStatus.toolTip = note.words
      let floor = sideBox.isHidden ? height - 16 : height - 123 - growth
      sideStatus.frame = NSRect(x: width + 20, y: floor - 22, width: railWidth - 40, height: 17)
      history.frame = NSRect(x: width + 13, y: historyY, width: railWidth - 26,
                             height: max(1, floor - (note.words.isEmpty ? 12 : 34) - historyY))
      sideBox.frame = NSRect(x: width + 14, y: height - 123 - growth, width: railWidth - 28, height: 101 + growth)
      sideBox.showEdge()
      sideInput.frame = NSRect(x: 12, y: 17, width: draftWidth, height: 37 + growth)
      sideSend.frame = NSRect(x: sideBox.bounds.width - 39, y: 56 + growth, width: 32, height: 32)
      sideMic.frame = NSRect(x: sideBox.bounds.width - 73, y: 56 + growth, width: 32, height: 32)
      if following && oldHeight != history.frame.height && sideID != nil && !sideRendered.isEmpty {
        sideTranscript.scroll(NSPoint(x: 0, y: max(0, sideTranscript.frame.height - history.contentSize.height)))
      }
      renderSide()
    }
    if hasRail != lastRailVisibility {
      lastRailVisibility = hasRail
      if hasRail {
        for view in [agentTitle, agents, history, sideBox] as [NSView] { appear(view, fromRight: true) }
      }
    }
    placeComposerActions()
    code.isHidden = !hasCode
    bay.isHidden = !hasPanel
    divider.isHidden = !paired
    if hasCode {
      code.frame = NSRect(x: x, y: y, width: paired ? border - x : usableWidth, height: height - y)
    }
    if !hasCode && window.firstResponder === code { window.makeFirstResponder(nil) }
    if hasPanel {
      let left = paired ? border + 1 : x
      bay.frame = NSRect(x: left, y: y, width: width - left, height: height - y)
      embedded?.layoutViews()
    }
    divider.frame = NSRect(x: border - 4, y: y, width: 9, height: height - y)
  }
}


extension Desktop: NSSearchFieldDelegate {
  func controlTextDidChange(_ notification: Notification) {
    if notification.object as? NSSearchField === search { buildMenu(); return }
    if notification.object as? NSControl === input {
      steeringDraftRevision &+= 1
      if toManager { onManagerDraftChange() }
    }
    updateComposer()
    if notification.object as? NSControl === sideInput { sideWordsChanged() }
    // A keystroke lays out the window only when a composer gains or loses a line.
    if draftHeightChanged(notification.object as? NSTextField) { arrange() } else { placeComposerActions() }
  }

  /// Words that changed are not the ones that were refused.
  private func sideWordsChanged() {
    if let sidePanel { outbox.say(nil, in: sidePanel) }
    if sideNote.words != sideStatus.stringValue { arrange() }
  }

  /// The field of an agent that takes no more messages goes once it is empty and left.
  func controlTextDidEndEditing(_ notification: Notification) {
    guard notification.object as? NSControl === sideInput, openNode?.route?.refusal != nil else { return }
    DispatchQueue.main.async { [weak self] in self?.arrange() }
  }

  func control(_ control: NSControl, textView: NSTextView, doCommandBy command: Selector) -> Bool {
    guard control === input || control === sideInput, !textView.hasMarkedText() else { return false }
    if command == #selector(NSResponder.cancelOperation(_:)), control === sideInput { leavePanel(); return true }
    guard command == #selector(NSResponder.insertNewline(_:)) ||
      command == #selector(NSResponder.insertLineBreak(_:)) else { return false }
    if NSApp.currentEvent?.modifierFlags.contains(.shift) == true {
      textView.insertNewlineIgnoringFieldEditor(nil)
    } else if control === sideInput { sendSide() } else { sendMessage() }
    return true
  }
}

/// Read-only view of the selected role's committed journal revisions.
@MainActor
private final class AgentPlaybook: NSViewController {
  private let role: String
  private let load: (String, Int, Int) async throws -> Object
  private let heading = NSTextField(labelWithString: "")
  private let byline = NSTextField(labelWithString: "")
  private let selected = NSPopUpButton()
  private let compare = NSPopUpButton()
  private let scroll = NSScrollView()
  private let text = NSTextView()
  private var request: Task<Void, Never>?
  private let closeAction: () -> Void

  init(_ role: String, name: String, load: @escaping (String, Int, Int) async throws -> Object,
       close: @escaping () -> Void) {
    self.role = role
    self.load = load
    closeAction = close
    super.init(nibName: nil, bundle: nil)
    heading.stringValue = name + " playbook"
  }

  required init?(coder: NSCoder) { nil }

  override func loadView() {
    let canvas = WorkspaceCanvas(frame: NSRect(x: 0, y: 0, width: 412, height: 402))
    canvas.fill = .textBackgroundColor
    let close = Button("Close playbook", closeAction)
    close.symbol("xmark", help: "Close playbook", size: 11)
    close.frame = NSRect(x: 370, y: 9, width: 28, height: 28)
    heading.frame = NSRect(x: 17, y: 14, width: 210, height: 20)
    heading.font = .systemFont(ofSize: 14, weight: .medium)
    heading.textColor = WorkspaceType.body
    byline.frame = NSRect(x: 230, y: 15, width: 136, height: 18)
    byline.textColor = WorkspaceType.muted
    byline.font = WorkspaceType.reading(12)
    byline.alignment = .right
    byline.lineBreakMode = .byTruncatingTail
    selected.setAccessibilityLabel("Playbook revision")
    compare.setAccessibilityLabel("Compare with revision")
    selected.frame = NSRect(x: 14, y: 43, width: 168, height: 27)
    compare.frame = NSRect(x: 184, y: 43, width: 213, height: 27)
    for picker in [selected, compare] {
      picker.target = self
      picker.action = #selector(selectRevision)
      picker.isHidden = true
      picker.font = WorkspaceType.reading(12)
    }
    scroll.frame = NSRect(x: 14, y: 80, width: 390, height: 307)
    scroll.hasVerticalScroller = true
    scroll.autohidesScrollers = true
    scroll.drawsBackground = false
    text.frame = NSRect(origin: .zero, size: scroll.contentSize)
    text.isEditable = false
    text.drawsBackground = false
    text.isVerticallyResizable = true
    text.autoresizingMask = .width
    text.textContainer?.widthTracksTextView = true
    text.setAccessibilityLabel("Playbook text")
    scroll.documentView = text
    for item: NSView in [heading, byline, close, selected, compare, scroll] { canvas.addSubview(item) }
    view = canvas
  }

  override func viewWillAppear() {
    super.viewWillAppear()
    read(revision: 0, older: 0)
  }

  override func viewWillDisappear() {
    request?.cancel()
    super.viewWillDisappear()
  }

  @objc private func selectRevision() {
    let revision = selected.selectedTag()
    let previous = compare.selectedTag()
    read(revision: revision, older: previous < revision ? previous : 0)
  }

  private func read(revision: Int, older: Int) {
    request?.cancel()
    byline.stringValue = "Loading…"
    text.string = ""
    request = Task { [weak self] in
      guard let self else { return }
      do {
        let reply = try await load(role, revision, older)
        guard !Task.isCancelled else { return }
        guard reply["role"] as? String == role, let numbers = reply["revisions"] as? [Int],
              let active = reply["revision"] as? Int, let content = reply["body"] as? String,
              revision == 0 || active == revision, reply["compare"] as? Int == older
        else { throw Refusal("playbook_changed") }
        let author = (reply["author"] as? String)?.capitalized ?? ""
        byline.stringValue = numbers.count == 1 ? "\(author) · v\(active)" : author
        byline.toolTip = byline.stringValue
        selected.removeAllItems()
        compare.removeAllItems()
        compare.addItem(withTitle: "Full text")
        compare.lastItem?.tag = 0
        for number in numbers.reversed() {
          selected.addItem(withTitle: "Revision \(number)")
          selected.lastItem?.tag = number
          if number < active {
            compare.addItem(withTitle: "Compare to revision \(number)")
            compare.lastItem?.tag = number
          }
        }
        selected.selectItem(withTag: active)
        compare.selectItem(withTag: older)
        selected.isHidden = numbers.count < 2
        compare.isHidden = compare.numberOfItems < 2
        let empty = older == 0 ? "No playbook recorded" : "No changes"
        render(content.isEmpty ? empty : content, diff: older != 0)
      } catch {
        guard !Task.isCancelled else { return }
        byline.stringValue = ""
        render("Playbook unavailable", diff: false)
      }
    }
  }

  private func render(_ body: String, diff: Bool) {
    let top: CGFloat = selected.isHidden ? 49 : 80
    scroll.frame = NSRect(x: 14, y: top, width: 390, height: 387 - top)
    if !diff {
      var content = body.trimmingCharacters(in: .whitespacesAndNewlines)
      let title = "# " + heading.stringValue
      if content.hasPrefix(title + "\n") {
        content = content.dropFirst(title.count).trimmingCharacters(in: .whitespacesAndNewlines)
      }
      // Playbook references are local documentation. Never activate a URL in agent text.
      content = content.replacingOccurrences(of: "[README](README.md)", with: "\u{0060}README.md\u{0060}")
      let plain = ConversationCard.replyText(content, compact: true)
      let rich = NSMutableAttributedString(attributedString: plain)
      rich.addAttribute(.foregroundColor, value: WorkspaceType.body, range: NSRange(location: 0, length: rich.length))
      text.textStorage?.setAttributedString(rich)
      text.scrollRangeToVisible(NSRange(location: 0, length: 0))
      return
    }
    let paragraph = NSMutableParagraphStyle()
    paragraph.lineSpacing = 3
    let result = NSMutableAttributedString()
    for line in body.split(separator: "\n", omittingEmptySubsequences: false) {
      let color: NSColor
      if line.hasPrefix("+") { color = .systemGreen }
      else if line.hasPrefix("-") { color = .systemRed }
      else { color = WorkspaceType.body }
      result.append(NSAttributedString(string: String(line) + "\n", attributes: [
        .font: NSFont.monospacedSystemFont(ofSize: 12, weight: .regular),
        .foregroundColor: color, .paragraphStyle: paragraph
      ]))
    }
    text.textStorage?.setAttributedString(result)
    text.scrollRangeToVisible(NSRange(location: 0, length: 0))
  }
}
