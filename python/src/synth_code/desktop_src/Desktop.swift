import AppKit
import Darwin
import QuartzCore
import CryptoKit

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
  static let body = ink(0x202422, 0xF1F4F6)
  static let muted = ink(0x626C69, 0xB2BEC6)
  /// The edge of a field or a card that stands on the page: 3:1 on every ground of the workspace.
  static let edge = ink(0x8A8D90, 0x74777A)
  /// That edge while the cursor is in the field: a lighter accent, for the cursor is the first sign. Also 3:1.
  @MainActor static let focusEdge = StateTone.accent.color.withAlphaComponent(0.7)
  /// The ground of a list beside the page. The notebook's side list and `studio.css` hold the same.
  static let sideList = ink(0xF7F7F5, 0x20242A)
  static let surface = ink(0xFFFFFF, 0x22262B)
  static let questionBubble = ink(0xF1F3F1, 0x282D33)
  static let paper = NSColor(name: nil) { appearance in
    appearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua
      ? NSColor(srgbRed: 25/255, green: 28/255, blue: 32/255, alpha: 1)
      : NSColor(srgbRed: 1, green: 254/255, blue: 252/255, alpha: 1)
  }
  static let readingWeight = NSFont.Weight(rawValue: -0.055)
  static func reading(_ size: CGFloat) -> NSFont {
    .systemFont(ofSize: size, weight: readingWeight)
  }

  /// The names that the runtime gives the models of the open menu, by model id.
  @MainActor private static var givenNames = [String: String]()
  @MainActor static func learnNames(of options: [UnifiedModelOption]) {
    for option in options where option.displayName != option.modelID { givenNames[option.modelID] = option.displayName }
  }
  /// The runtime's name for the model ID, or ID in readable words.
  @MainActor static func knownName(_ id: String) -> String { modelName(givenNames[id] ?? id) }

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
      layer?.borderColor = (underDrag ? StateTone.accent.color : lit ? WorkspaceType.focusEdge : WorkspaceType.edge).cgColor
    }
    // The cursor already shows the focus. Only a drop, which has no cursor, gets a heavy edge.
    layer?.borderWidth = underDrag ? 2 : 1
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
  var ground = WorkspaceType.paper { didSet { needsDisplay = true } }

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
  private var variants: (full: NSAttributedString, compact: NSAttributedString)?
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

  func setAgentCaption(summary: String, available: CGFloat, secondary: Bool = true) {
    caption.font = WorkspaceType.reading(13)
    caption.attributedStringValue = spacedTitle(caption.stringValue)
    trailingInset = max(0, bounds.width - available)
    needsLayout = true
    let start = ceil(caption.intrinsicContentSize.width) + 18
    guard !summary.isEmpty, available - start > 62 else { return }
    let note = label(summary, secondary: secondary)
    note.identifier = Self.agentDecoration
    note.font = WorkspaceType.reading(13)
    if !secondary { note.textColor = WorkspaceType.sidebar }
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

  func rename(_ name: String, compact: String? = nil) {
    let full = spacedTitle(name)
    variants = compact.map { (full, spacedTitle($0)) }
    caption.attributedStringValue = full
    setAccessibilityLabel(name)
    toolTip = name
    needsLayout = true
  }

  override func layout() {
    super.layout()
    glyph.frame = NSRect(x: 10, y: floor((bounds.height - 17) / 2), width: 17, height: 17)
    let inset: CGFloat = glyph.image == nil ? 8 : 36
    let room = max(20, bounds.width - inset - 5 - trailingInset)
    if let variants {
      // NSTextField draws with horizontal cell insets. The bare string
      // width can fit while the final unit of a memory reading gets clipped.
      let choice = ceil(variants.full.size().width) + 8 > room ? variants.compact : variants.full
      if caption.stringValue != choice.string { caption.attributedStringValue = choice }
    }
    caption.stand(on: baseline, x: inset, width: room)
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
    /// The person put the thread away: only the search has it.
    var archived = false
    var lastEvent: Date? = nil

    /// Before the first message arrives, show the folder people can recognize.
    /// A private conversation has only an internal directory named after its run.
    var displayTitle: String {
      guard title == "New thread", destination.run.hasPrefix("code-") else { return title }
      let name = (destination.workspace as NSString).lastPathComponent
      guard !name.isEmpty, name != destination.run, name != "/",
            name.rangeOfCharacter(from: .controlCharacters) == nil else { return title }
      return name
    }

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
  var onServiceChange: (() -> Void)?
  /// Shows an account's message where the composer is out of sight. False leaves it to the composer.
  var onAccountMessage: (String) -> Bool = { _ in false }

  private var hadSynthIdentity = false

  private func wireAuthCoordinator() {
    authCoordinator.onSnapshotsChanged = { [weak self] _ in
      guard let self else { return }
      if self.authCoordinator.snapshots.values.contains(where: \.authenticated) { self.usageReader.accountless = false }
      self.syncAuthIndicators()
      self.renderUsage()
      let synth = self.authCoordinator.snapshot(for: .synth)
      let chatgpt = self.authCoordinator.snapshot(for: .chatgpt)
      if self.hadSynthIdentity && !synth.authenticated { self.expireFileReview() }
      self.hadSynthIdentity = synth.authenticated
      if synth.authenticated, synth.isProductionProfile,
         let id = synth.accountID ?? synth.identityLabel, !id.isEmpty {
        self.onIdentity(id, synth.identityLabel)
      } else if !synth.authenticated, chatgpt.authenticated, chatgpt.isProductionProfile,
                let id = chatgpt.accountID ?? chatgpt.identityLabel, !id.isEmpty {
        self.onIdentity("chatgpt:" + id, nil)
      } else if !synth.authenticated {
        self.onIdentity("", nil)
      }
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
      self.updateJump()
    }
    authCoordinator.onProviderInvalidated = { [weak self] provider, _ in
      guard let self else { return }
      // Invalidate only the affected provider's cached usage; preserve active run, recipient, and draft.
      self.usageReader.forget(provider)
      self.invalidateSettings()
      self.syncAuthIndicators()
      self.renderUsage()
    }
    deviceChallengeSheet.onExpired = { [weak self] challenge, choice in
      Task { @MainActor [weak self] in
        guard let self, self.authCoordinator.activeChallenge?.attemptId == challenge.attemptId else { return }
        await self.authCoordinator.cancel(attemptId: challenge.attemptId)
        self.syncAuthIndicators()
        guard !self.authCoordinator.isSigningIn else { return }
        switch choice {
        case .retry:
          if !self.authCoordinator.snapshot(for: challenge.provider).authenticated { self.beginAuth(challenge.provider) }
        case .local:
          if let choose = self.onLocalProject { choose() } else { self.onProject() }
        }
      }
    }
    deviceChallengeSheet.onCancel = { [weak self] attemptId in
      Task { @MainActor [weak self] in
        await self?.authCoordinator.cancel(attemptId: attemptId)
        self?.syncAuthIndicators()
      }
    }
  }

  /// What the bridge said last of the accounts that a key opens.
  private(set) var keyAccounts = [KeyAccount]()
  var onKeyAccount: @MainActor (Object) async throws -> Object = { _ in throw Refusal("app_unavailable") }

  func setKeyAccounts(_ accounts: [KeyAccount]) {
    guard accounts != keyAccounts else { return }
    keyAccounts = accounts
    syncAuthIndicators()
    renderUsage()
  }

  private func syncAuthIndicators() {
    onServiceChange?()
    let signedIn = Set(AuthProviderKind.allCases.filter { authCoordinator.snapshot(for: $0).authenticated })
    if signedIn != signedInAccounts {
      signedInAccounts = signedIn
      readModels()
    }
    placeComposerActions()
    signInPlace.waiting = authCoordinator.isSigningIn ? authCoordinator.activeProvider : nil
    let synth = authCoordinator.snapshot(for: .synth)
    let chatgpt = authCoordinator.snapshot(for: .chatgpt)
    let usingMorph = coreProvider == "morph-subscription"
    let usingReflection = coreProvider == "reflection-subscription"
    let usingOnDevice = coreProvider == "on-device"
    settingsRow.setIcon(usingOnDevice && localEngine.status != nil ? "memorychip" : "person.crop.circle")
    let usingHealthyChatGPT = coreProvider == "chatgpt-subscription" && chatgpt.effectiveModelEligible
    if authCoordinator.inFlightOperation == "begin" || authCoordinator.activeAttemptId != nil {
      settingsRow.rename("Signing in…")
    } else if authCoordinator.inFlightOperation == "sign-out" {
      settingsRow.rename("Signing out…")
    } else if usingMorph {
      settingsRow.rename("Morph")
    } else if usingReflection {
      settingsRow.rename("Reflection")
    } else if usingOnDevice {
      settingsRow.rename(localEngine.status?.caption ?? "On-device", compact: localEngine.status?.compactCaption)
      if let status = localEngine.status {
        settingsRow.toolTip = "Inkling 2 Mini · On this Mac\n" + status.detail
        settingsRow.setAccessibilityLabel(settingsRow.toolTip)
      }
    } else if usingHealthyChatGPT {
      settingsRow.rename(chatgpt.sourceLabel.map { "ChatGPT · " + $0 } ?? "ChatGPT")
    } else if let needs = Self.accountsNeedingSignIn(
      synth: synth, chatgpt: chatgpt, route: authCoordinator.activeCoreProvider) {
      // Name the account that needs it: a working ChatGPT sign-in must not read as a general sign-in.
      settingsRow.rename(Self.signInNeededLabel(synth: needs.synth, chatgpt: needs.chatgpt))
    } else {
      let names = (synth.authenticated ? ["Synth"] : [])
        + (chatgpt.authenticated ? [chatgpt.sourceLabel.map { "ChatGPT · " + $0 } ?? "ChatGPT"] : [])
        + keyAccounts.filter(\.connected).map(\.label)
        + (deviceEnabled == true ? ["On-device"] : [])
      settingsRow.rename(names.count > 1 ? "Accounts" : names.first ?? "Account")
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
    addKeyAccounts(to: menu)

    if let enabled = deviceEnabled {
      menu.addItem(.separator())
      menu.addItem(.sectionHeader(title: "On-device"))
      if enabled, let status = localEngine.status {
        for label in ("Inkling 2 Mini · " + status.detail).components(separatedBy: "\n") {
          let line = menu.addItem(withTitle: label, action: nil, keyEquivalent: "")
          line.isEnabled = false
        }
      }
      let item = menu.addItem(withTitle: enabled ? "Turn off" : "Turn on", action: #selector(turnOnDevice(_:)), keyEquivalent: "")
      item.target = self
      item.isEnabled = !switchingDevice
      item.representedObject = !enabled
    }

    menu.addItem(.separator())
    menu.addItem(withTitle: "Plugins…", action: #selector(accountPlugins), keyEquivalent: "").target = self
    menu.addItem(withTitle: "Settings…", action: #selector(accountSettings), keyEquivalent: "").target = self
    return menu
  }

  /// The runtime validates the private switch, including its owner, mode and address.
  private var deviceEnabled: Bool?
  private var switchingDevice = false
  private lazy var localEngine = LocalModelMonitor(
    visible: { [weak self] in
      self?.modelLabel.window?.isVisible == true || self?.settingsRow.window?.isVisible == true
    },
    changed: { [weak self] _, stateChanged in
      guard let self else { return }
      self.updateModelBar(self.toManager ? "Manager" : "Core")
      self.syncAuthIndicators()
      if stateChanged { self.redrawTurnSigns() }
    })

  @objc private func turnOnDevice(_ sender: NSMenuItem) {
    guard let enabled = sender.representedObject as? Bool else { return }
    changeDevice(enabled)
  }

  func changeDevice(_ enabled: Bool, then connected: @escaping () -> Void = {}) {
    guard !switchingDevice else { return }
    switchingDevice = true
    Task { @MainActor [weak self] in
      guard let self else { return }
      defer { self.switchingDevice = false }
      do {
        let response = try await self.onKeyAccount(["provider": "on-device", "act": enabled ? "connect" : "disconnect"])
        guard let state = response["on_device"] as? Object, let on = state["on"] as? Bool, on == enabled else {
          throw Refusal("on_device_not_written")
        }
        self.deviceEnabled = on
        self.updateModelBar(self.toManager ? "Manager" : "Core")
        self.syncAuthIndicators()
        self.onAuthStateChanged?()
        self.readModels()
        if on { connected() }
      } catch {
        self.authCoordinator.onStatusMessage?("On-device · Not changed")
      }
    }
  }

  private func showAccount() {
    let menu = accountMenu()
    menu.popUp(positioning: nil, at: Self.above(settingsRow, height: menu.size.height), in: settingsRow)
  }

  /// Where a menu of HEIGHT starts to end over ROW. The account row is the last in the window: below it a menu
  /// has no room on a full screen, and the system cuts it to a few lines that scroll.
  static func above(_ row: NSView, height: CGFloat) -> NSPoint {
    NSPoint(x: 0, y: row.isFlipped ? row.bounds.minY - height - 4 : row.bounds.maxY + height + 4)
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
    proseSize = hosted ? 16 : 14
    codeSize = 13
    readingLeading = hosted ? 155 : nil
    wideTables = false
    researchPanel.hostMode = researchHostMode
    if hosted {
      window.styleMask.insert(.fullSizeContentView)
      window.titleVisibility = .hidden
      window.titlebarAppearsTransparent = true
      window.titlebarSeparatorStyle = .none
      activeResearchSurface = nil
      if drawer == .experiments { drawer = nil }
    }
    buildMenu()
    arrange()
  }

  func setAccountlessOffline(_ offline: Bool) { usageReader.accountless = offline }

  private var initialPlace: String { PerSession<Void>.newThread(in: activeNotebookWorkspace) }
  private var draftPlace: String { current?.place ?? initialPlace }

  private func takeDraft(at place: String) -> (String, String)? {
    let value = drafts[place: place]
    drafts[place: place] = nil
    return value
  }

  func setActiveNotebookWorkspace(_ path: String?) {
    guard path != activeNotebookWorkspace else { return }
    let previous = initialPlace
    if current == nil {
      expireFileReview()
      saveDraft()
      input.abortEditing()
      if !managerDraft.isEmpty || !codingDraft.isEmpty || filesByThread[place: previous] != nil {
        drafts[place: previous] = (managerDraft, codingDraft)
      }
    }
    activeNotebookWorkspace = path
    // Old versions had a single draft called "new". Keep it on the first opening only.
    if previous == PerSession<Void>.unopened, previous != initialPlace, drafts[place: initialPlace] == nil,
       filesByThread[place: initialPlace] == nil {
      drafts[place: initialPlace] = takeDraft(at: previous)
      filesByThread[place: initialPlace] = filesByThread[place: previous]
      filesByThread[place: previous] = nil
    }
    if current == nil {
      (managerDraft, codingDraft) = takeDraft(at: initialPlace) ?? ("", "")
      input.stringValue = toManager ? managerDraft : codingDraft
      steeringDraftRevision &+= 1
      onDraftsChange()
      if chautauquaOpen { chautauqua.setWorkspace(path) }
      refresh()
    }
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

  /// The box this session works in; nil on the Mac.
  private(set) var agentBox: AgentBox?
  private(set) lazy var folderChip = ExtraFolderChip { [weak self] in self?.onControl("desktop-folder", [:]) }
  /// NAMED is only the path in the question that the person answers.
  func addFolder(_ named: String?) {
    guard coreThread, !offline, !sending, !recording, let path = ExtraFolder.ask(named) else { return }
    onControl("desktop-folder", ["path": path])
  }
  @objc private func chooseFolder() { addFolder(nil) }

  func openPendingApproval() {
    if approval != nil { reviewRequest() }
  }

  static func formatNotebookAskDraft(context: Object, instruction: String?) -> String {
    let excerpt = (context["excerpt"] as? String ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
    let target = (context["target_id"] as? String ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
    let kind = (context["kind"] as? String ?? "block").trimmingCharacters(in: .whitespacesAndNewlines)
    let note = (instruction ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
    var parts = [String]()
    if !note.isEmpty && !(kind == "trial" && excerpt == note) { parts.append(note) }
    if !excerpt.isEmpty {
      let place = (context["place"] as? String).map { " · " + $0 } ?? ""
      let ref = place + (target.isEmpty ? "" : " [\(kind):\(target)]")
      parts.append("Notebook\(ref):\n> " + excerpt.replacingOccurrences(of: "\n", with: "\n> "))
      if let check = (context["filters"] as? Object)?["check"] as? Object, let error = check["text"] as? String {
        parts.append("Lean:\n> " + error.replacingOccurrences(of: "\n", with: "\n> "))
      }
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
  var onResearchRPC: (@MainActor (String, Object) async throws -> Object)?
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
    (portalsOpen, chautauquaOpen) = (false, false)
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

  var onPortalRPC: (@MainActor (String, Object) async throws -> Object)?
  private var portalsOpen = false
  private let portalsPanel = PortalsView()
  private lazy var closePortals = Button("Close portals") { [weak self] in self?.closePortalsPanel() }
  var portalsPanelView: PortalsView { portalsPanel }
  var portalsPanelVisible: Bool { !portalsPanel.isHidden }

  func openPortals() {
    chautauquaOpen = false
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

  // MARK: - Workflow inspector

  let chautauqua = ChautauquaInspectorView()
  private(set) var chautauquaOpen = false
  private lazy var workflowShortcut = Button("Workflow") { [weak self] in self?.toggleChautauquaInspector() }

  func toggleChautauquaInspector(tab: Int? = nil) {
    if chautauquaOpen && tab == nil { return closeChautauqua() }
    openPortals()  // Leaves the side agent and what else has the rail.
    (portalsOpen, chautauquaOpen) = (false, true)
    agentTitle.stringValue = "Workflow"
    chautauqua.setWorkspace(current?.workspace ?? activeNotebookWorkspace)
    if let tab { chautauqua.selectTab(tab) }
    persistThreadUIState()
    buildMenu()
    arrange()
  }

  private func closeChautauqua() {
    chautauquaOpen = false
    persistThreadUIState()
    closePortalsPanel()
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

  var onPluginsRPC: @MainActor (String, Object) async throws -> Object = { _, _ in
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
  func signInForModels(_ kind: AccountKind) {
    let thread = current
    let wire = switch kind {
    case .signIn(let provider): provider.wire
    case .key(let provider): keyAccounts.first { $0.provider == provider }?.wire
    case .onDevice: "on-device"
    }
    open(kind) { [weak self] in
      guard let self, self.current == thread else { return }
      guard thread != nil, !self.toManager, self.coreProvider != wire else { return self.readModels() }
      self.openSettings("model")
    }
  }

  func beginAuth(_ provider: AuthProviderKind, mode: AuthInteractionMode = .auto, reasonCategory: String? = nil,
                 then connected: @escaping () -> Void = {}) {
    syncAuthIndicators()
    Task { @MainActor [weak self] in
      guard let self else { return }
      await self.authCoordinator.begin(provider: provider, mode: mode, reasonCategory: reasonCategory) { [weak self] in
        self?.syncAuthIndicators()
      }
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
    case .connectKey(let provider): connectKeyAccount(provider)
    case .disconnectKey(let provider): disconnectKeyAccount(provider)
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
    private(set) var delivery: ThreadLinksState.Incoming?
    /// The text for a place with one line: the bridge reads its formulas as the terminal does.
    let brief: String?
    /// Measured output throughput (tokens/sec) for this turn's model steps, if available.
    let tps: Double?
    /// Mean time to first token (ms) for this turn's model steps, if available.
    let ttftMs: Int?
    /// Prompt cache hit rate percentage (0...100) for this turn, if reported.
    let cacheHitPct: Double?
    /// Interleaved thinking/reasoning tokens spent on this step, if reported.
    let thinkingTokens: Int?
    /// Tool execution wall duration in milliseconds, if recorded.
    let durationMs: Int?
    /// Non-success tool outcome badge (e.g. "Failed", "Refused", "Timed out").
    let outcome: String?
    /// Model id reported on this turn's steps, for expanded turn telemetry.
    let turnModel: String?
    /// Typed turn-end classification from the bridge ("failed", "not_sent", "other").
    let turnEnd: String?
    /// Compact SynthStyle fault context line (provider · model · stage · HTTP · custody).
    let faultMeta: String?
    /// All of a message of the person, where `text` is the beginning of a long one.
    private(set) var whole: String?
    private(set) var reply: ReplyAddress?
    var earlierOmitted = false
    var earlierResult = false
    /// The tool call that this row shows.
    private(set) var call: ToolCall?
    /// The line this row has in the list of its group, and the group's own line on its first row.
    private(set) var plan: RunPlan?
    private(set) var comparison: ResearchComparison?
    private(set) var comparisonSequence: Int?
    /// The event remains stable when history is paged or a repeated card is relaid out.
    private(set) var journalSequence: Int?
    private(set) var comparisonTurn: String?
    private(set) var replyOperation: String?
    #if SYNTH_NOTEBOOK
    private(set) var localModel: NotebookPoolingRequest?
    #endif
    private(set) var planAnchor: Int?
    var earlierPlan = false
    var pinnedGoalRevision: Int?
    private(set) var checkpointThrough: Int?
    private(set) var step: TurnStep?
    private(set) var work: TurnWork?
    /// What the running turn does now. It is the last row of the thread.
    private(set) var live = false
    /// What the model thinks now, as its last words.
    private(set) var thought = ""
    /// The person is asked, so nothing works until the answer.
    private(set) var waiting = false
    /// The reply is still being written.
    private(set) var streaming = false
    /// How fast the models of the turn wrote, on the reply that ended it.
    private(set) var speed = [TurnWork.Speed]()
    /// The panel that this row opens.
    private(set) var panel: String?
    /// The automation whose card this row is.
    private(set) var box: AutomationPlace?
    /// The live views that stand under this row.
    private(set) var inline = [InlineSlot<InlineView>]()
    /// What connected tools answered in this row.
    private(set) var results = [ResultCard]()
    /// A newer turn started since the one this note is about.
    var stale = false
    /// Owner message is still queued waiting for the active turn to finish.
    var queued = false
    /// The mark beside a notice.
    var symbol = "bell"
    init(_ role: Role, _ text: String, detail: String? = nil, model: String? = nil, heading: String? = nil, brief: String? = nil, tps: Double? = nil, ttftMs: Int? = nil, cacheHitPct: Double? = nil, thinkingTokens: Int? = nil, durationMs: Int? = nil, outcome: String? = nil, turnModel: String? = nil, turnEnd: String? = nil, faultMeta: String? = nil, symbol: String? = nil, queued: Bool = false) {
      self.heading = heading
      self.brief = brief
      self.role = role
      self.text = text
      self.detail = detail
      self.model = model
      self.tps = tps
      self.ttftMs = ttftMs
      self.cacheHitPct = cacheHitPct
      self.thinkingTokens = thinkingTokens
      self.durationMs = durationMs
      self.outcome = outcome
      self.turnModel = turnModel
      self.turnEnd = turnEnd
      self.faultMeta = faultMeta
      self.queued = queued
      if let symbol, !symbol.isEmpty { self.symbol = symbol }
    }

    /// Whose macros this message defines and uses. An alert or a request belongs to the agent that its label names.
    var defining: FormulaDefinitions.Message {
      switch role {
      case .user: .init(speaker: .person, text: text)
      case .agent: .init(speaker: .agent(""), text: text)
      case .notice, .handoff: .init(speaker: .agent(heading ?? role.rawValue), text: text)
      case .activity: .init(speaker: .nobody, text: "")
      }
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
    /// `Failed · cargo test` is one call that failed, and the turn may go on.
    var end: End? {
      guard role == .activity && call == nil && step == nil && !live else { return nil }
      if let kind = turnEnd {
        switch kind {
        case "failed":
          let parts = text.components(separatedBy: " · ")
          let cause = parts.count > 1
            ? parts.dropFirst().joined(separator: " · ").trimmingCharacters(in: .whitespacesAndNewlines)
            : text.trimmingCharacters(in: .whitespacesAndNewlines)
          return .failed(cause: cause.isEmpty ? "Cause not reported" : cause)
        case "not_sent":
          return .notSent
        case "other":
          return .other
        default:
          break
        }
      }
      return End(text)
    }

    /// One row of the bridge's thread. A labelled row opens with its label: a side agent's request
    /// to Core ("Manager → Core") or its alert ("Manager · Warning").
    init?(_ row: Object) {
      guard let text = row["text"] as? String else { return nil }
      let customSymbol = row["symbol"] as? String
      let event = strictInt(row["seq"]).flatMap { $0 > 0 ? $0 : nil }
      if let heading = row["label"] as? String {
        self.init(row["role"] as? String == Role.notice.rawValue ? .notice : .handoff, heading + "\n" + text,
                  heading: heading, symbol: customSymbol)
        journalSequence = event
        return
      }
      guard let role = Role(rawValue: row["role"] as? String ?? "") else { return nil }
      let doubleVal: (String) -> Double? = { key in
        (row[key] as? NSNumber).flatMap { CFGetTypeID($0) != CFBooleanGetTypeID() ? $0.doubleValue : nil }
      }
      let intVal: (String) -> Int? = { key in
        (row[key] as? NSNumber).flatMap { CFGetTypeID($0) != CFBooleanGetTypeID() ? $0.intValue : nil }
      }
      let tpsValue = doubleVal("tps")
      let cacheValue = doubleVal("cache_hit_pct")
      self.init(role, text, detail: row["detail"] as? String, model: row["model"] as? String, brief: row["brief"] as? String,
                tps: (tpsValue ?? 0) > 0 ? tpsValue : nil,
                ttftMs: intVal("ttft_ms"),
                cacheHitPct: cacheValue,
                thinkingTokens: intVal("thinking_tokens"),
                durationMs: intVal("duration_ms"),
                outcome: row["outcome"] as? String,
                turnModel: row["turn_model"] as? String,
                turnEnd: row["turn_end"] as? String,
                faultMeta: row["fault_meta"] as? String,
                symbol: customSymbol,
                queued: row["queued"] as? Bool ?? false)
      // The sign-in sentinel is compared with the locally produced row.
      if role != .activity || text != Self.signInRequired { journalSequence = event }
      call = ToolCall(row)
      #if SYNTH_NOTEBOOK
      localModel = NotebookPoolingRequest(row)
      #endif
      delivery = ThreadLinksState.Incoming(row)
      plan = RunPlan(row["plan"])
      if role == .activity, let sample = ResearchComparison.read(row["comparison"]),
         sample.sampleSequence.map({ $0 < (intVal("seq") ?? 0) }) ?? true {
        comparison = sample
        comparisonSequence = intVal("seq")
        comparisonTurn = row["turn"] as? String
      }
      if row["recipient"] as? String == "core", let operation = row["reply_to_operation"] as? String,
         operation.utf8.count == 32, operation.utf8.allSatisfy({ "0123456789abcdef".utf8.contains($0) }) {
        replyOperation = operation
      }
      planAnchor = plan == nil ? nil : intVal("seq")
      if role == .activity, plan == nil, call == nil, let through = intVal("checkpoint_through"),
         through > 0, let seq = intVal("seq"), seq > through {
        checkpointThrough = through
      }
      step = TurnStep(row["step"])
      work = TurnWork(row["work"])
      live = row["live"] as? Bool == true
      thought = row["thought"] as? String ?? ""
      waiting = live && row["waiting"] as? Bool == true
      streaming = row["streaming"] as? Bool == true
      speed = TurnWork.Speed.list(row["speed"])
      whole = row["whole"] as? String
      reply = ReplyAddress(row)
      panel = row["panel"] as? String
      box = AutomationPlace(row)
      inline = InlineView.list(row["inline"])
      results = ResultCard.list(row["results"])
    }

    #if SYNTH_NOTEBOOK
    init?(saved: SavedTranscriptMessage) {
      guard let role = Role(rawValue: saved.role) else { return nil }
      self.init(role, saved.text, detail: saved.detail, model: saved.model, heading: saved.heading, brief: saved.brief,
                tps: saved.tps, ttftMs: saved.ttftMs, cacheHitPct: saved.cacheHitPct,
                thinkingTokens: saved.thinkingTokens, durationMs: saved.durationMs,
                outcome: saved.outcome, turnModel: saved.model, symbol: saved.symbol,
                queued: saved.queued ?? false)
      journalSequence = saved.journalSequence.flatMap { $0 > 0 ? $0 : nil }
    }

    func toSaved() -> SavedTranscriptMessage {
      SavedTranscriptMessage(
        role: role.rawValue, text: text, detail: detail, model: model ?? turnModel,
        heading: heading, brief: brief, symbol: symbol == "bell" ? nil : symbol,
        tps: tps, ttftMs: ttftMs, cacheHitPct: cacheHitPct,
        thinkingTokens: thinkingTokens, durationMs: durationMs,
        outcome: outcome, queued: queued ? true : nil, journalSequence: journalSequence
      )
    }
    #endif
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
    let boxWorkflow: Bool
    private let boxSummary: String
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
    var finished: Bool { ["completed", "succeeded", "closed", "done", "copied"].contains(status.lowercased()) }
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
    /// Concrete failure label/cause from runtime progress or result, never falling back to the agent's goal.
    var failureDetail: String? {
      guard failed || shownIncident != nil else { return nil }
      if let shownIncident { return shownIncident.cause }
      let label = progress["fault_label"] ?? progress["check"] ?? ""
      let meta = progress["fault_meta"] ?? ""
      let parts = [label.isEmpty ? result : label, meta].filter { !$0.isEmpty }
      return parts.isEmpty ? nil : parts.joined(separator: " · ")
    }
    var summary: String {
      if boxWorkflow { return boxSummary }
      if let shownIncident { return shownIncident.cause }
      // While it waits for the person, its activity is the call to answer.
      if running || needsApproval { return activity.isEmpty ? goal : activity }
      if failed, let detail = failureDetail { return detail }
      return [stoppedBy ?? "", result.isEmpty ? goal : brief ?? result].filter { !$0.isEmpty }.joined(separator: " · ")
    }

    init?(_ row: Object) {
      guard let id = row["id"] as? String, let name = row["name"] as? String,
        let group = row["group"] as? String, ["side", "subagents", "swarm", "box_workflow"].contains(group),
        let status = row["status"] as? String else { return nil }
      self.id = id
      #if SYNTH_NOTEBOOK
      let rawDesc = clampSevenWords((row["description"] as? String) ?? "")
      #else
      let rawDesc = ((row["description"] as? String) ?? "")
        .split(whereSeparator: \.isWhitespace)
        .prefix(7)
        .joined(separator: " ")
      #endif
      if group == "swarm", !rawDesc.isEmpty,
         (name == id || name.hasPrefix("Temper · ") || name.hasPrefix("Jesterky · ")) {
        self.name = rawDesc
      } else {
        self.name = name
      }
      self.status = status
      parent = row["parent"] as? String ?? "core"
      side = group == "side"
      swarm = group == "swarm"
      boxWorkflow = group == "box_workflow"
      if group == "box_workflow" {
        let stagePath = row["stage_path"] as? [String] ?? []
        let figures = row["figures"] as? Object ?? [:]
        let filesN = (figures["files_changed"] as? NSNumber)?.intValue
          ?? (row["files_changed"] as? NSNumber)?.intValue ?? 0
        let imageShort = row["image_short"] as? String ?? ""
        let fault = (row["fault"] as? String).flatMap { $0.isEmpty ? nil : $0 }
        var parts = [String]()
        if let fault { parts.append(fault) }
        if !stagePath.isEmpty { parts.append(stagePath.joined(separator: " → ")) }
        if filesN > 0 { parts.append("\(filesN) " + (filesN == 1 ? "file" : "files")) }
        if !imageShort.isEmpty { parts.append(imageShort) }
        boxSummary = parts.joined(separator: " · ")
      } else {
        boxSummary = ""
      }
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
      if let ms = row["elapsed_ms"] as? Int {
        elapsed = ms
      } else if let secs = row["elapsed_s"] as? Double {
        elapsed = Int((secs * 1000).rounded())
      } else if let secs = row["elapsed_s"] as? Int {
        elapsed = secs * 1000
      } else {
        elapsed = nil
      }
      started = Agent.date(row["started"]) ?? Agent.date(row["started_at"])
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
  /// The jobs, watchers and automations directly above the message box.
  private(set) lazy var standing = {
    let stack = StandingStackView()
    stack.onOpen = { [weak self] in self?.openAutomationDetail($0) }
    stack.onAll = { [weak self] in
      guard let self, openDrawer != .automations else { return }
      toggleDrawer(.automations, keyboard: true)
    }
    stack.onHeight = { [weak self] in self?.arrange() }
    stack.isPill = { [weak self] in self?.mux.pills.holds(PillThing(of: .automation, id: $0)) == true }
    stack.onStop = { [weak self] id in
      if id.hasPrefix("wake.") { self?.onControl("desktop-wake-now", ["key": String(id.dropFirst(5))]); return }
      guard let self, !offline, !sending, !recording, let job = localJobs.first(where: { $0.id == id }) else { return }
      onControl("desktop-job-stop", ["job": job.id, "operation": job.operation])
    }
    return stack
  }()
  private var standingReserve: CGFloat = 0
  /// The messages and choices that wait, directly above the message box.
  private(set) lazy var queueBar = {
    let bar = ChangeQueueBar()
    bar.onSteerMessage = { [weak self] in self?.onControl("desktop-queue-steer", ["id": $0.id, "text": $0.text]) }
    bar.onEditMessage = { [weak self] item in self?.editQueued(item) }
    bar.onWithdrawMessage = { [weak self] in self?.onControl("desktop-queue-withdraw", ["id": $0.id]) }
    bar.onCancel = { [weak self] _ in self?.choose(["field": "effort", "action": "cancel_pending", "role": "core"]) }
    bar.onInspect = { [weak self] item, anchor in self?.inspectContext(item, at: anchor) }
    bar.onHeightChanged = { [weak self] in self?.arrange() }
    return bar
  }()
  var onMoveToDraft: ((Destination, QueuedMessageItem) -> Void)?
  private func editQueued(_ item: QueuedMessageItem) {
    guard let current, !toManager, !sending, !recording, canWriteMessage, input.stringValue.isEmpty,
          queueBar.queuedMessages.contains(item), item.text.utf8.count <= ComposerField.maxDraftBytes
    else { say("Draft busy or full"); return }
    let dialog = NSAlert()
    dialog.messageText = "Move queued message to draft?"
    dialog.informativeText = String(item.text.prefix(400))
    dialog.addButton(withTitle: "Move to draft")
    dialog.addButton(withTitle: "Cancel")
    dialog.beginSheetModal(for: window) { [weak self] result in
      guard let self, result == .alertFirstButtonReturn, self.current == current, self.input.stringValue.isEmpty,
            !self.toManager, !self.sending, !self.recording, self.queueBar.queuedMessages.contains(item) else { return }
      self.onMoveToDraft?(current, item)
    }
  }

  func putBack(_ item: QueuedMessageItem, in target: Destination) {
    if current == target && !toManager && input.stringValue.isEmpty && input.replaceText(item.text) {
      onDraftsChange()
      window.makeFirstResponder(input)
      return
    }
    if current != target && (drafts[target]?.1 ?? "").isEmpty {
      drafts[target] = (drafts[target]?.0 ?? "", item.text)
      onDraftsChange()
      return
    }
    let alert = NSAlert()
    alert.messageText = "Withdrawn message · draft occupied"
    let pane = NSScrollView(frame: NSRect(x: 0, y: 0, width: 380, height: 200))
    pane.hasVerticalScroller = true
    let body = NSTextView(frame: pane.bounds)
    body.isEditable = false
    body.string = item.text
    pane.documentView = body
    alert.accessoryView = pane
    alert.addButton(withTitle: "Copy message")
    alert.addButton(withTitle: "Close")
    alert.beginSheetModal(for: window) { response in
      if response == .alertFirstButtonReturn {
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(item.text, forType: .string)
      }
    }
  }

  private lazy var contextButton: Button = {
    let button = Button("Context") { [weak self] in self?.openContext() }
    button.isBordered = false
    button.font = .monospacedDigitSystemFont(ofSize: 12, weight: .regular)
    button.imageHugsTitle = true
    button.imageScaling = .scaleNone
    button.setAccessibilityIdentifier("context.usage")
    button.isHidden = true
    return button
  }()
  private var contextReading: ContextReading? {
    didSet {
      guard oldValue != contextReading else { return }
      queueBar.showContext(contextReading)
      if (oldValue == nil) != (contextReading == nil) { root.needsLayout = true }
      guard let reading = contextReading else {
        contextButton.isHidden = true
        contextButton.toolTip = nil
        contextButton.image = nil
        return
      }
      contextButton.image = reading.ring()
      contextButton.contentTintColor = reading.atThreshold ? StateTone.warn.color : WorkspaceType.muted
      contextButton.toolTip = reading.detail
      updateContextTitle(space: contextButton.frame.width)
    }
  }

  private func updateContextTitle(space: CGFloat) {
    guard let reading = contextReading else { return }
    let percent = reading.fillPercent
    let title = space >= 116 ? ["Context", percent].compactMap { $0 }.joined(separator: " ") : percent ?? ""
    let position: NSControl.ImagePosition = space < 74 || title.isEmpty ? .imageOnly : .imageLeading
    if contextButton.title != title { contextButton.title = title }
    if contextButton.imagePosition != position { contextButton.imagePosition = position }
    if contextButton.accessibilityLabel() != reading.detail { contextButton.setAccessibilityLabel(reading.detail) }
  }

  private var inspector: NSPopover?
  private var canInspectContext: Bool {
    coreThread && !toManager && displayedWorker == nil && link == .live && !isUnconnected
  }
  @objc private func openContext() {
    guard contextReading != nil else { return }
    inspectContext(nil, at: contextButton.isHidden ? plus : contextButton)
  }

  var retainedEvidence: ((Destination) -> ContextEvidence?)?

  private func reviewCompaction(_ reading: ContextReading) {
    guard let route = current, window.attachedSheet == nil, canInspectContext, !sending, !recording,
          contextReading == reading else { return }
    let saved = retainedEvidence?(route)
    let alert = NSAlert()
    alert.messageText = "Summarize context?"
    alert.informativeText = [reading.compactReview, saved?.detail].compactMap { $0 }.joined(separator: "\n\n")
    alert.addButton(withTitle: "Keep original")
    let summarize = alert.addButton(withTitle: reading.running ? "Request summary" : "Summarize")
    summarize.isEnabled = saved != .unavailable
    alert.beginSheetModal(for: window) { [weak self] response in
      guard response == .alertSecondButtonReturn, let self else { return }
      guard self.current == route, self.canInspectContext, !self.sending, !self.recording,
            self.contextReading == reading, saved != .unavailable, self.retainedEvidence?(route) == saved else {
        self.say("Context changed · original kept")
        return
      }
      self.onControl("desktop-compact", reading.action)
    }
  }

  private func inspectContext(_ item: QueuedChangeItem?, at anchor: NSView) {
    guard canInspectContext, anchor.window != nil, !anchor.isHiddenOrHasHiddenAncestor else { return }
    if let item, !queueBar.items.contains(item) { return }
    if let inspector, inspector.isShown { return inspector.close() }
    let popover = NSPopover()
    let content = ContextInspector()
    content.show(contextReading, item: item)
    let target = fileTarget
    let choose: () -> Void = { [weak self, weak popover] in
      guard let self, let popover, inspector === popover, canInspectContext, fileTarget == target,
            !sending, !recording else { return }
      popover.close()
      openSettings("model")
    }
    let canChoose = !needsAccount && loadingOptions == nil && (modelPickerSnapshot != nil || !model.isEmpty)
    content.bindDraft(target.files.map { ($0.name, $0.block.utf8.count) }, choose: canChoose ? choose : nil) {
      [weak self, weak popover] index in
      guard let self, let popover, inspector === popover, canInspectContext, fileTarget == target,
            !sending, !recording else { return }
      popover.close()
      removeFile(at: index)
    }
    content.busy = sending || recording
    content.onCompact = { [weak self, weak popover] reading in
      guard let self, canInspectContext, !sending, !recording, contextReading == reading else { return }
      popover?.close()
      reviewCompaction(reading)
    }
    let controller = NSViewController()
    controller.view = content
    popover.contentViewController = controller
    popover.contentSize = content.bounds.size
    popover.behavior = .transient
    inspector = popover
    popover.show(relativeTo: anchor.bounds, of: anchor, preferredEdge: .maxY)
  }

  /// When Core wakes by itself.
  private var wakes = [(key: String, label: String, due: Date)]()
  private func takeWaiting(_ frame: Object) -> Bool {
    wakes = (frame["wakes"] as? [Object] ?? []).compactMap { row in
      guard row["role"] as? String == "core", let key = row["key"] as? String, let due = row["due_ms"] as? NSNumber else { return nil }
      return (key, row["label"] as? String ?? "", Date(timeIntervalSince1970: due.doubleValue / 1000))
    }
    let changes = (frame["queued_changes"] as? [Object] ?? []).compactMap(QueuedChangeItem.init)
    let reading = ContextReading(frame["compaction"])
    if inspector?.isShown == true {
      let item = changes.first { $0.kind == "effort" && $0.when == "next compaction" }
      if canInspectContext, let reading, reading.sameTarget(as: contextReading),
         reading.pending == nil || item != nil {
        if reading != contextReading {
          (inspector?.contentViewController?.view as? ContextInspector)?.show(reading, item: item)
        }
      } else {
        inspector?.close()
      }
    }
    if notice.stringValue == "Compaction requested · next step", reading?.requested != true {
      notice.stringValue = reading?.summarizing == true ? "Compacting context…" : restingNotice
    }
    if notice.stringValue == "Compacting context…", reading?.summarizing != true { notice.stringValue = restingNotice }
    contextReading = reading
    return queueBar.update(changes: changes, messages: (frame["queued_messages"] as? [Object] ?? []).compactMap(QueuedMessageItem.init))
  }
  private var standingSession: String { current.map(ThreadStates.key) ?? "" }
  var visibleLocalJobIDs: [String] { localJobs.map(\.id).filter(standing.shownIDs.contains) }
  var localJobsFrame: NSRect? { visibleLocalJobIDs.isEmpty ? nil : standing.frame }

  private func standJobs() {
    standing.take(jobs: localJobs.filter(\.running).map { job in
      let live = link == .live, word = live ? job.statusLabel : link.word
      return StandingItem(
        id: job.id, group: .jobs, state: live && !job.stopping ? .working(word) : .off(word), word: word, kind: "", tag: "",
        purpose: job.title, note: [word, job.detail].filter { !$0.isEmpty }.joined(separator: " · "), untilSeen: false,
        stop: job.canStop ? .init(label: "Stop " + job.title, identifier: "local.job.stop." + job.id,
                                  enabled: !sending && !recording && !offline) : nil)
    } + wakes.filter { $0.due > Date() }.map { wake in
      let time = DateFormatter.localizedString(from: wake.due, dateStyle: .none, timeStyle: .short)
      return StandingItem(
        id: "wake." + wake.key, group: .automations, state: .off("Wakes"), word: "Wakes", kind: "", tag: "", purpose: wake.label.isEmpty ? "Core" : "Core · " + wake.label,
        note: "Wakes " + time, untilSeen: false,
        stop: .init(label: "Wake Core now", identifier: "wake.now." + wake.key, enabled: !sending && !recording && !offline, title: "Wake now"),
        due: wake.due)
    })
  }

  func setLocalJobs(_ jobs: [LocalJob]) {
    guard jobs != localJobs else { return }
    localJobs = jobs
    standJobs()
    arrange()
  }

  private var nodes = [Agent]()
  private let tray = NSScrollView()
  private let tasks = AgentList()
  private enum Drawer: String { case tasks, sides, automations, experiments, closed }
  private var drawer: Drawer?
  private var delegationStatus: (label: String, recovery: String)?
  private let delegationNotice = label("", secondary: true)
  private var automationProjection: AutomationDrawerProjection?
  private(set) lazy var automationCards = {
    let cards = AutomationCardHost()
    cards.onOpen = { [weak self] in self?.openAutomationDetail($0) }
    cards.onKeepAsPill = { [weak self] in self?.keepAsPill($0, floating: $1) }
    return cards
  }()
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
    var wakeTitle: String? = nil, wakeEnabled: Bool = false, tip: String = "", captionErr: Bool = false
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
  var onResultAct: (_ card: String, _ act: String) async -> Bool = { _, _ in false }
  /// The sources whose text is open.
  private var openSources = Set<String>()
  var onInlineViews: @MainActor () async -> [InlineView] = { [] }
  private(set) lazy var inlineViews = {
    let views = InlineViewHost()
    views.onKeep = { [weak self] in self?.keepAsPill($0, floating: $1) }
    views.onRead = { [weak self] in await self?.onInlineViews() ?? [] }
    views.onShow = { [weak self] id, shown in self?.onControl("desktop-inline", ["view": id, "shown": shown]) }
    views.onQuote = { [weak self] text in
      guard let self, let current = self.current else { return }
      if case .refused = self.addToMessage(text, session: current) { NSSound.beep() }
    }
    return views
  }()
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
  private lazy var permissionButton = Button("Permissions") { [weak self] in
    self?.openSettings("permissions")
  }
  private let shield = NSImageView()
  private let access = label("", secondary: true)
  private lazy var jump = Button("Jump to latest") { [weak self] in self?.scrollToLatest(); self?.rememberScroll() }

  private var atLatest: Bool {
    transcript.frame.height - scroll.contentView.bounds.maxY <= 12
  }

  private var anchors = PerSession<DraftBook.Entry>()
  private var missingAnchor: DraftBook.Entry?
  private var restoringAnchor = false { didSet { missingAnchor = nil } }

  /// The old index is a lookup hint, never the identity of a journal event.
  enum TranscriptAnchor {
    static func key(_ message: Message) -> String {
      if let sequence = message.journalSequence {
        let role = message.role.rawValue
        return "event.\(role)/\(sequence)"
      }
      return "text." + digest(message, legacy: false)
    }

    private static func digest(_ message: Message, legacy: Bool) -> String {
      let words = legacy ? String(message.text.prefix(256)) : message.text
      return Data(SHA256.hash(data: Data((message.role.rawValue + "\0" + words).utf8))).base64EncodedString()
    }

    static func locate(_ entry: DraftBook.Entry, in messages: [Message]) -> Int? {
      guard let hint = entry.seq, hint >= 0, !messages.isEmpty else { return nil }
      let event = entry.text.hasPrefix("event.")
      let legacy = !event && !entry.text.hasPrefix("text.")
      func matches(_ row: Message) -> Bool {
        if event { return row.journalSequence != nil && key(row) == entry.text }
        if legacy { return digest(row, legacy: true) == entry.text }
        return "text." + digest(row, legacy: false) == entry.text
      }
      if messages.indices.contains(hint), matches(messages[hint]) { return hint }
      var found: Int?
      for index in messages.indices where matches(messages[index]) {
        guard found == nil else { return nil }
        found = index
      }
      return found
    }
  }

  /// An explicit scroll supersedes an older position whose page is still missing.
  @objc private func rememberScroll() {
    guard !toManager, displayedWorker == nil else { return }
    restoringAnchor = false
    keepAnchor()
  }

  private func keepAnchor() {
    guard !restoringAnchor, let current, !current.privateConversation, !toManager, displayedWorker == nil,
          !scroll.isHidden, DraftKeeper.isAllowed, let place = readingPlace, !rendered.isEmpty else { return }
    let entry: DraftBook.Entry?
    switch place {
    case .latest: entry = nil
    case let .message(index, offset, _):
      guard rendered.indices.contains(index), offset.isFinite else { return }
      entry = .init(text: TranscriptAnchor.key(rendered[index]), revision: String(Double(offset)), seq: index)
    }
    guard anchors[current] != entry else { return }
    anchors[current] = entry
    onDraftsChange()
  }

  private func restoreAnchor() {
    guard restoringAnchor, let current, !current.privateConversation, !toManager, displayedWorker == nil,
          DraftKeeper.isAllowed, let entry = anchors[current], let offset = Double(entry.revision ?? ""),
          offset.isFinite, offset >= 0, !checkpoints.isEmpty, entry != missingAnchor else { return }
    guard let match = TranscriptAnchor.locate(entry, in: rendered) else {
      missingAnchor = entry
      return
    }
    restoringAnchor = false
    restore(.message(index: match, offset: CGFloat(offset), width: -1), width: scroll.contentSize.width)
  }

  private enum ReadingPlace {
    case latest
    /// OFFSET points below the top of the message at INDEX, when the lines were WIDTH wide.
    case message(index: Int, offset: CGFloat, width: CGFloat)
  }

  /// None while messages wait for their layout, which has its own rule for a new turn.
  private var readingPlace: ReadingPlace? {
    guard displayedWidth > 0, displayedWidth == scroll.contentSize.width else { return nil }
    if atLatest { return .latest }
    let top = scroll.contentView.bounds.minY
    return checkpoints.last { $0.y <= top }.map { .message(index: $0.index, offset: top - $0.y, width: displayedWidth) }
  }

  private func restore(_ place: ReadingPlace?, width: CGFloat) {
    switch place {
    case .latest: scrollToLatest()
    case let .message(index, offset, before) where before != width:
      guard let start = checkpoints.last(where: { $0.index <= index }) else { return }
      let end = checkpoints.first { $0.index > index }?.y ?? transcript.frame.height
      let bottom = max(0, transcript.frame.height - scroll.contentSize.height)
      scroll.contentView.scroll(to: NSPoint(x: 0, y: min(bottom, start.y + min(offset, max(0, end - start.y)))))
      scroll.reflectScrolledClipView(scroll.contentView)
      updateJump()
    default: break
    }
  }

  private var cardTookCursor = false
  /// Where the conversation began in the window when it was arranged last.
  private var arrangedTop: CGFloat?

  private func scrollConversation(by distance: CGFloat) {
    let bottom = max(0, transcript.frame.height - scroll.contentSize.height)
    scroll.contentView.scroll(to: NSPoint(x: 0, y: min(bottom, max(0, scroll.contentView.bounds.minY + distance))))
    scroll.reflectScrolledClipView(scroll.contentView)
    updateJump()
  }

  private func scrollToLatest() {
    let bottom = max(0, transcript.frame.height - scroll.contentSize.height)
    scroll.contentView.scroll(to: NSPoint(x: 0, y: bottom))
    scroll.reflectScrolledClipView(scroll.contentView)
    updateJump()
  }

  @objc private func updateJump() {
    materializeVisibleGroups()
    // Beside a request that took the whole height there is no conversation to go down in.
    jump.isHidden = scroll.isHidden || scroll.frame.height < 24 || !notice.stringValue.isEmpty || atLatest
    conversationHead.isHidden = scroll.isHidden || scroll.contentView.bounds.minY <= 0
    conversationFoot.isHidden = scroll.isHidden || atLatest
  }

  private let scroll = NSScrollView()
  private let conversationHead = ConversationEdge(.head)
  private let conversationFoot = ConversationEdge(.foot)
  private let transcript = WorkspaceCanvas()
  private let notice = styled(NoticeLine(labelWithString: ""), secondary: true)
  private(set) var link = SessionLink.live
  private var offline: Bool { link == .offline }

  func setLink(_ value: SessionLink) {
    guard value != link else { return }
    link = value
    onServiceChange?()
    resetOpening()
    redrawTurnSigns()
    taskWidth = 0
    standJobs()
    notice.stringValue = restingNotice
    notice.toolTip = nil
    drawAutomations()
    buildMenu()
    updateComposer()
    arrange()
  }
  private let brand = label("Synth Code")
  private var entries = [Message]()
  private var managerEntries = [Message]()
  private var coreEntries = [Message]() {
    didSet {
      let measured = coreEntries.compactMap(\.comparison)
      let latest = measured.isEmpty ? nil : coreEntries.last(where: { $0.comparison != nil })
      if researchResults.update(measured, lastTurn: latest?.comparisonTurn) { root.needsLayout = true }
      if let result = measured.last, let seq = latest?.comparisonSequence, seq > 0 {
        planMenu.latestSample = ResearchSampleChoice(seq: seq, result: result)
      } else {
        planMenu.latestSample = nil
      }
      if !openComparisons.isEmpty { openComparisons.formIntersection(measured.map(\.job)) }
    }
  }
  private var codexTurns: CodexTurns?
  let planMenu = RunPlanMenu()
  private var planDisclosures = [Int: Bool]()
  private var openComparisons = Set<String>()
  var readComparisonPairs: (@MainActor (Int, ResearchComparison) async throws -> Object)?
  private lazy var researchResults: ResearchResults = {
    let index = ResearchResults()
    index.reveal = { [weak self] in self?.showResult($0) }
    return index
  }()

  private var canReviewResults: Bool {
    coreThread && !toManager && displayedWorker == nil && !needsAccount && !showCode &&
      link != .opening && !researchResults.isEmpty
  }

  /// A selected observation goes after the question, leaving the cursor with the question.
  func addPairQuote(_ text: String, result: ResearchComparison, seq: Int, session: Destination) -> MessagePlacement {
    guard current == session, canReviewResults, showsThread, canWriteMessage,
          entries.contains(where: { $0.comparisonSequence == seq && $0.comparison == result })
    else { return .refused(.unavailable) }
    let cursor = (input.stringValue as NSString).length
    if input.stringValue.hasSuffix("\n" + text) { return .placed }
    let placement = addToMessage("\n" + text, session: session)
    if placement == .placed, window.isVisible {
      window.makeFirstResponder(input)
      input.currentEditor()?.selectedRange = NSRange(location: cursor, length: 0)
    }
    return placement
  }

  private func showResult(_ result: ResearchComparison) {
    guard canReviewResults, !scroll.isHiddenOrHasHiddenAncestor,
          let start = entries.firstIndex(where: { $0.comparison == result }) else { return }
    root.layoutSubtreeIfNeeded()
    if openComparisons.insert(result.job).inserted { relayoutGroup(at: start) }
    // Arriving at an unmeasured page can change the heights before this row.
    for _ in 0..<2 {
      guard let place = checkpoints.first(where: { $0.index == start }) else { return }
      scrollConversation(by: place.y - 12 - scroll.contentView.bounds.minY)
    }
  }
  private var openQuotes = [Int: String]()

  func showRunPlan(creating: Bool = false) {
    guard creating || planMenu.plan != nil else { return say("No current plan") }
    guard current != nil, planMenu.revision != nil else { return say("No open thread") }
    planMenu.show(from: planMenu.button.isHidden ? sessionName : planMenu.button)
  }

  private var expandedGroups = Set<Int>()
  private var expandedFaults = Set<Int>()
  /// The calls whose output is open.
  var readCommand: (@MainActor (Int, String) async throws -> String)?
  private var openCalls = OpenCalls()
  /// The groups of steps that the person opened.
  private var openWork = Set<Int>()
  private var displayedWidth: CGFloat = 0
  private var displayedWorker: Int?
  private var model = ""
  private var permission = ""
  /// An approval that stands for later requests of one tool, from the agents and until the time in its line.
  struct StandingApproval: Equatable {
    /// The runtime's number for it. Two agents may each hold one for the same tool.
    let seq: Int
    let tool, line: String
    init?(_ row: Object) {
      guard let seq = row["seq"] as? Int, let tool = row["tool"] as? String, let line = row["line"] as? String else { return nil }
      (self.seq, self.tool, self.line) = (seq, tool, line)
    }
    /// `Auto for 2 tools`: a tool counts once, however many agents hold an approval for it.
    static func summary(_ held: [StandingApproval]) -> String {
      let tools = Set(held.map(\.tool)).count
      return tools == 1 ? "Auto for 1 tool" : "Auto for \(tools) tools"
    }
  }
  private(set) var standingApprovals: [StandingApproval] = [] {
    didSet { if oldValue != standingApprovals { refreshChat() } }
  }
  /// What approves without a person now, in the bridge's words, and the settings that asking again names.
  private var approvalsOff: (line: String, revision: String)?
  /// What the person just chose, until the runtime has answered.
  private var wantsOff: Bool?
  private var isOff: Bool { wantsOff ?? (approvalsOff != nil || permission == "yolo") }

  func askAgain() {
    guard let approvalsOff, !sending, !recording, !offline else { return }
    onControl("desktop-setting", ["field": "permissions", "value": "manual", "revision": approvalsOff.revision])
    // The app does not take it while it does something else.
    if sending { wantsOff = false; refreshChat() }
  }

  private var recording = false
  private(set) var toManager = false {
    didSet {
      if oldValue != toManager {
        expireFileReview()
        onManagerChanged?(toManager)
      }
    }
  }
  /// The chat went to Manager or back to a thread.
  var onManagerChanged: ((Bool) -> Void)?
  private var sending = false
  /// No client can start a thread for this chat.
  var isUnconnected = false {
    didSet {
      guard oldValue != isUnconnected else { return }
      onServiceChange?()
      notice.stringValue = restingNotice
      updateComposer()
      root.needsLayout = true
    }
  }
  var onReconnect: () -> Void = {}
  var onReadThread: (Destination) -> Void = { _ in }
  var deliveryAccount: (() -> String?)?
  var savedDelivery: ((Destination) -> DraftBook.Entry?)?
  var setDeliveryPaused: ((Destination, String, Bool) throws -> Void)?
  private var delivery: DraftBook.Entry? {
    guard !toManager, !sending, let current, current.codingThread,
          let saved = savedDelivery?(current), saved.pendingDelivery,
          saved.text.utf8.elementsEqual(input.stringValue.utf8), (saved.attachments ?? []) == outgoingFiles,
          saved.body.utf8.elementsEqual(outgoingDraft.utf8) else { return nil }
    return saved
  }

  private var readAgain: Bool {
    guard let current, current.codingThread, current.port == nil, !toManager else { return false }
    return link == .offline || link == .unavailable
  }

  private var showsOutbox: Bool {
    guard !sending, !recording, !needsAccount, !toManager, current?.codingThread == true,
          link == .live || readAgain, DraftKeeper.isAllowed, setDeliveryPaused != nil else { return false }
    #if SYNTH_NOTEBOOK
      if !textRegionStore.isEmpty { return false }
    #endif
    if delivery != nil { return true }
    guard readAgain, !input.stringValue.trimmingCharacters(in: .whitespacesAndNewlines).hasPrefix("/") else { return false }
    return Self.canSubmit(input.stringValue, limit: ComposerField.maxDraftBytes, attachment: !outgoingFiles.isEmpty)
  }

  /// Rechecking a connection never submits a message. Only an explicit Send reaches the normal composer path.
  private func showOutbox() {
    guard showsOutbox, let current, let account = deliveryAccount?(),
          let setDeliveryPaused, window.attachedSheet == nil else { return }
    let entry = delivery
    let intent = outgoingDraft
    let offlineReview = readAgain
    let held = entry?.heldAt != nil
    let uncertain = entry?.operation != nil
    let review = NSAlert()
    review.messageText = entry?.deliveryLabel ?? "Offline draft"
    var lines = [String(input.stringValue.prefix(240))]
    if !outgoingFiles.isEmpty { lines.append("Attached · " + outgoingFiles.map { String($0.name.prefix(48)) }.joined(separator: ", ")) }
    if let date = entry?.heldAt { lines.append("Paused · " + date.formatted()) }
    if let attempts = entry?.attempts { lines.append("Send attempts · \(attempts)") }
    else if !uncertain { lines.append("Send attempts · 0") }
    review.informativeText = lines.filter { !$0.isEmpty }.joined(separator: "\n")
    review.addButton(withTitle: offlineReview ? "Reconnect" : (uncertain ? "Retry send" : "Send"))
    if !uncertain { review.addButton(withTitle: held ? "Keep as draft" : "Hold message") }
    review.addButton(withTitle: "Cancel")
    review.beginSheetModal(for: window) { [weak self] answer in
      guard let self, self.current == current, self.deliveryAccount?() == account,
            self.showsOutbox, self.delivery == entry,
            self.outgoingDraft.utf8.elementsEqual(intent.utf8) else { return }
      if answer == .alertFirstButtonReturn {
        if offlineReview {
          if self.readAgain { self.onReadThread(current) }
        } else if self.link == .live {
          self.sendMessage()
        }
      } else if answer == .alertSecondButtonReturn && !uncertain {
        do {
          try setDeliveryPaused(current, intent, !held)
          self.notice.stringValue = self.restingNotice
          self.arrange()
        } catch { self.say("Message unchanged · local draft unavailable") }
      }
    }
  }
  private var openingProgress: ThreadOpening?
  private var openingClock: Task<Void, Never>?
  private var canRetryRead: Bool { link == .opening && openingProgress?.phase == .failed }
  private lazy var reconnect: Button = Button("Reconnect") { [weak self] in
    guard let self else { return }
    if showsOutbox { return showOutbox() }
    if readAgain, let current { return onReadThread(current) }
    if canRetryRead, let current {
      resetOpening()
      notice.stringValue = restingNotice
      notice.toolTip = nil
      arrange()
      onReadThread(current)
    } else if isUnconnected {
      onReconnect()
    }
  }

  private func resetOpening() {
    openingClock?.cancel()
    openingClock = nil
    openingProgress = nil
    guard link == .opening else { return }
    openingProgress = ThreadOpening(preview: !coreEntries.isEmpty || !managerEntries.isEmpty)
    openingClock = Task { @MainActor [weak self] in
      while !Task.isCancelled {
        do { try await Task.sleep(for: .seconds(1)) } catch { return }
        guard let self, let progress = openingProgress, progress.phase != .failed else { return }
        let label = progress.label()
        if !sending && !recording && notice.toolTip == nil && notice.stringValue != label &&
             notice.stringValue.hasPrefix(progress.label(at: progress.started)) {
          notice.stringValue = label
        }
      }
    }
  }

  func readingThread(_ destination: Destination) {
    guard current == destination, link == .opening else { return }
    let retry = canRetryRead
    if retry { resetOpening() }
    openingProgress?.phase = .reading
    notice.stringValue = restingNotice
    notice.toolTip = nil
    if retry { arrange() }
  }

  func failedToReadThread(_ destination: Destination, reason: String) {
    guard current == destination, link == .opening else { return }
    openingClock?.cancel()
    openingClock = nil
    openingProgress?.phase = .failed
    notice.stringValue = restingNotice
    notice.toolTip = reason
    arrange()
  }

  /// What the line above the field says when nothing happens.
  private var restingNotice: String {
    if let openingProgress { return openingProgress.label() }
    if let label = delivery?.deliveryLabel, readAgain || link == .live { return label }
    if link == .offline { return "Session offline" }
    if link != .live { return link.word }
    return isUnconnected ? "Not connected" : ""
  }
  private var managerDraft = ""
  private var sharedManagerDrafts = PerSession<(revision: String, text: String)>()
  var onDraftsChange: () -> Void = {}
  var onIdentity: (_ id: String, _ name: String?) -> Void = { _, _ in }
  private var codingDraft = ""
  private var coreThread: Bool { current?.codingThread == true }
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
  private(set) lazy var assistant = ComposerAssistant(input)
  /// Asks the client what to offer for the text before the caret, in the open thread or before there is one.
  var onOffers: (_ draft: String, _ working: Bool) async throws -> [ComposerOffer] = { _, _ in [] }
  private func setupAssistant() {
    assistant.ask = { [weak self] in try await self?.onOffers($0, self?.coreTurn != nil) ?? [] }
    assistant.run = { [weak self] in self?.perform($0) }
    assistant.send = { [weak self] in self?.sendMessage() }
    assistant.messages = { [weak self] in
      guard let self, self.displayedWorker == nil else { return [] }
      return self.entries.filter { $0.role == .user && $0.delivery == nil }.map { $0.whole ?? $0.text }
    }
    assistant.conversation = { [weak self] in PerSession<Void>.place(self?.current) + (self?.toManager == true ? " manager" : "") }
    assistant.arrange = { [weak self] in self?.placeAssistant() }
    root.addSubview(assistant.list)
  }
  private func placeAssistant() {
    assistant.list.place(over: composer.frame.minY, x: composer.frame.minX, width: composer.frame.width)
  }
  func perform(_ command: ComposerCommand) {
    switch command {
    case .new: onNewThread()
    case .sessions: onSessions()
    case .manager: showChat(manager: true)
    case .stop: if let coreTurn { onControl("desktop-cancel", ["turn": coreTurn]) } else { notice.stringValue = "Nothing running" }
    case .rerun: if lastRequest != nil { fillLastRequest() } else { notice.stringValue = "No earlier request" }
    case .usage: openAccountUsage()
    case .model: openSettings("model")
    case .permissions: openSettings("permissions")
    case .plugins: openPlugins()
    case .portals: openPortals()
    case .subagents: if trayToggle.isHidden { notice.stringValue = "No subagents" } else { toggleDrawer(.tasks) }
    case .sideAgents: if sideToggle.isHidden { notice.stringValue = "No side agents" } else { toggleDrawer(.sides) }
    case .inspector: toggleChautauquaInspector()
    case .login: accountMenu().popUp(positioning: nil, at: NSPoint(x: 0, y: modelLabel.bounds.maxY), in: modelLabel)
    case .terminal: if terminal.isHidden { notice.stringValue = "No open thread" } else { terminal.performClick(nil) }
    case .status: notice.stringValue = [toManager ? "Manager" : "Core", model, permission.capitalized].filter { !$0.isEmpty }.joined(separator: " · ")
    case .effort, .folder, .offLimits, .modelAccess, .security, .autoApprove, .box, .leak, .sites, .copy, .compact, .manual, .yolo: perform(command, "")
    case .goal:
      beginGoal("")
    case .plan: showRunPlan()
    case .steer: input.stringValue = "/steer "
    }
  }
  /// What the commands of `ComposerCommands.swift` need of this view.
  var openThread: Destination? { current }
  func say(_ words: String) { notice.stringValue = words }
  func clearCommand() {
    assistant.close()
    input.stringValue = ""
    updateComposer()
    arrange()
  }
  func steer(words: String) -> Bool {
    guard let turn = coreTurn, canSteerCurrentTurn else { return false }
    onControl("desktop-steer", ["turn": turn, "text": words])
    return true
  }
  var threadName: String { header.stringValue }
  var onThreadTitle: ((String) -> Void)?
  #if SYNTH_NOTEBOOK
  var evidenceUpdated: ((Destination?, [EvidenceSource], [String: EvidenceEstimate]) -> Void)?
  var onBuildExplorer: ((Destination, EvidenceSource) -> Void)?
  var onLocalModel: ((Destination, NotebookPoolingRequest, Bool) -> Void)?

  func hasLocalModel(_ request: NotebookPoolingRequest, for thread: Destination, latest: Bool) -> Bool {
    guard current == thread, coreThread, !toManager, displayedWorker == nil, !needsAccount, !showCode else { return false }
    if latest {
      return coreEntries.last(where: { $0.role == .user || $0.role == .agent })?.localModel == request
    }
    return coreEntries.contains { $0.localModel == request }
  }
  var onEvidenceStatus: (([String: String]) -> Void)?
  var projectModelLabel: String {
    guard let menu = newThreadMenu, menu.button.namesModel, let modelID = menu.currentModelID, !modelID.isEmpty else {
      return "Project default"
    }
    let name = WorkspaceType.knownName(modelID)
    let effort = menu.currentEffort ?? ""
    return effort.isEmpty || effort == "default" ? name : name + " " + effort.capitalized
  }
  var latestGroupProposal: String? {
    guard let last = coreEntries.last(where: { $0.role == .agent || $0.role == .user }),
          last.role == .agent, !last.streaming,
          last.text.utf8.count <= 160 else { return nil }
    return last.text
  }

  func publishEvidence() {
    var status = [String: String]()
    for row in coreEntries {
      guard let operation = row.replyOperation else { continue }
      if row.role == .agent && !row.streaming && !row.live { status[operation] = "Answered" }
      else if row.role == .activity && row.live && status[operation] == nil { status[operation] = "Working" }
    }
    var estimates = [String: EvidenceEstimate]()
    let sources = coreEntries.compactMap { row -> EvidenceSource? in
      guard let source = EvidenceSource(row), let report = row.comparison else { return nil }
      estimates[source.id] = EvidenceEstimate(baseline: report.baselineMean, candidate: report.candidateMean,
                                              delta: report.difference)
      return source
    }
    evidenceUpdated?(current, sources, estimates)
    onEvidenceStatus?(status)
    if let current, let request = coreEntries.last(where: { $0.role == .user || $0.role == .agent })?.localModel,
       hasLocalModel(request, for: current, latest: true) {
      onLocalModel?(current, request, true)
    }
  }

  func revealAnswer(_ operation: String, from evidence: NotebookEvidenceInspector?) {
    guard !sending, !recording, let evidence, evidence.opened, evidence.replyStatus[operation] == "Answered" else { return }
    if toManager { showChat(manager: false) }
    layNow()
    if scroll.isHiddenOrHasHiddenAncestor {
      evidence.show(false)
      layNow()
    }
    guard let index = rendered.lastIndex(where: {
      $0.role == .agent && !$0.streaming && !$0.live && $0.replyOperation == operation
    }) else {
      say("Answer outside loaded history")
      return
    }
    restore(.message(index: index, offset: 0, width: -1), width: scroll.contentSize.width)
    rememberScroll()
  }
  #endif

  func workspaceTools() -> NSMenu {
    let menu = NSMenu()
    menu.autoenablesItems = false
    func tool(_ title: String, _ button: NSButton) {
      let item = menu.addItem(withTitle: title, action: #selector(workspaceTool(_:)), keyEquivalent: "")
      item.target = self
      item.representedObject = button
      item.isEnabled = button.isEnabled
    }
    tool("Side agents", railToggle)
    tool("Workflow", workflowShortcut)
    if current != nil {
      tool("Thread links", threadLinksButton)
      tool(showCode ? "Conversation" : "Terminal", terminal)
    }
    if !chips.isEmpty || !panelOpeners.isEmpty {
      menu.addItem(withTitle: "Panels", action: nil, keyEquivalent: "").submenu = panelsMenu()
    }
    return menu
  }

  @objc private func workspaceTool(_ item: NSMenuItem) {
    guard let button = item.representedObject as? NSButton, button.isEnabled else { return }
    if let action = button.action { NSApp.sendAction(action, to: button.target, from: button) }
  }
  /// The whole open thread as Markdown, under the given name.
  var onExport: (Destination, String) async throws -> String = { _, _ in throw Refusal("Not_connected") }
  /// The question before Core runs without a card. A check answers it itself.
  var confirmYolo: @MainActor () -> Bool = Desktop.confirmsYolo

  private lazy var sessionName = {
    let button = SessionHeaderButton()
    button.onOpen = { [weak self, weak button] in
      guard let self, let button, let menu = sessionMenu() else { return }
      menu.popUp(positioning: nil, at: NSPoint(x: 0, y: button.bounds.height + 4), in: button)
    }
    return button
  }()
  var onReadReply: (Destination, ReplyAddress) async throws -> String = { _, _ in throw Refusal("Not_connected") }
  private var reader: ConversationReader?
  @objc func findInConversation() { openReader() }

  private func openReader(reply: ReplyAddress? = nil, author: ReplySource? = nil) {
    guard let thread = current, !root.isHiddenOrHasHiddenAncestor, (input.currentEditor() as? NSTextView)?.hasMarkedText() != true else { return }
    if let reader { reader.focus(); return }
    let title = threadName
    let opened = ConversationReader(source: author) { [weak self] in
      guard let self, self.current == thread else { throw Refusal("thread_changed") }
      if let reply { return try await self.onReadReply(thread, reply) }
      return try await self.onExport(thread, title)
    }
    reader = opened
    opened.onClose = { [weak self] in self?.closeReader(restoreFocus: true) }
    opened.frame = root.bounds
    root.addSubview(opened, positioned: .above, relativeTo: nil)
    opened.layoutSubtreeIfNeeded()
    opened.focus()
  }

  private func closeReader(restoreFocus: Bool = false) {
    guard let reader else { return }
    reader.stop()
    self.reader = nil
    if restoreFocus, !input.isHiddenOrHasHiddenAncestor { input.window?.makeFirstResponder(input) }
  }

  /// The commands for this thread are also available when the host owns the list.
  func sessionMenu() -> NSMenu? {
    guard let current else { return nil }
    let options: NSMenu
    if let menu = threadMenu(current) { options = menu }
    else { options = NSMenu(); copyItems(of: current, in: options) }
    let find = options.insertItem(withTitle: "Find in conversation…", action: #selector(findInConversation), keyEquivalent: "", at: 0)
    find.image = NSImage(systemSymbolName: "magnifyingglass", accessibilityDescription: nil)
    find.target = self
    return options
  }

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
    #if SYNTH_NOTEBOOK
    if !toManager, contextSource != nil {
      menu.addItem(.sectionHeader(title: "Project sources"))
      for (name, icon, source) in [("Project files", "folder", "source"), ("Run outputs", "chart.bar", "experiment"),
                                   ("Notebook", "book", "notebook")] {
        add(name, icon, #selector(openSource(_:))).representedObject = source
      }
      if let current, let file = comparisonAttachment?(current) {
        let attach = add("Attach " + file.name, "paperclip", #selector(attachComparison))
        attach.isEnabled = attach.isEnabled && canWriteMessage
      }
    }
    #endif
    if canInspectContext, let reading = contextReading {
      let context = add("Context…", "gauge.with.dots.needle.50percent", #selector(openContext))
      context.toolTip = reading.detail
      context.isEnabled = true
    }
    if canReviewResults {
      let item = menu.addItem(withTitle: "Results", action: nil, keyEquivalent: "")
      item.image = NSImage(systemSymbolName: "chart.bar.xaxis", accessibilityDescription: nil)
      item.submenu = researchResults.menu()
    }
    let rerun = add("Rerun", "arrow.clockwise", #selector(fillLastRequest))
    rerun.isEnabled = rerun.isEnabled && lastRequest != nil
    rerun.toolTip = lastRequest
    let attach = add("Attach text files…", "paperclip", #selector(attachFiles))
    attach.isEnabled = attach.isEnabled && !toManager && canWriteMessage
    if !outgoingFiles.isEmpty {
      let item = menu.addItem(withTitle: "Attachments · \(outgoingFiles.count)", action: nil, keyEquivalent: "")
      item.submenu = filesMenu()
    }
    if canUndoFileRemoval { _ = add("Undo removal", "arrow.uturn.backward", #selector(undoRemoval)) }
    _ = add("Open project…", "folder", #selector(addProject))
    let folder = add("Add folder…", "folder.badge.plus", #selector(chooseFolder))
    folder.isEnabled = folder.isEnabled && coreThread && folderChip.folder == nil
    #if SYNTH_NOTEBOOK
    if coreThread && !toManager && current != nil, let notebook = composerChip as? NotebookConnectionChip,
       notebook.isHidden {
      let access = add("Notebook sharing…", "book", #selector(showNotebookSharing))
      access.toolTip = notebook.toolTip
    }
    if coreThread && !toManager && workspaceAccessButton.isHidden && link != .opening {
      let access = add("Workspace access…", "folder.badge.gearshape", #selector(toggleWorkspaceAccessPopover))
      access.toolTip = workspaceAccessButton.toolTip
    }
    #endif
    return menu
  }

  #if SYNTH_NOTEBOOK
  var contextSource: ((String) -> Void)?
  var comparisonAttachment: ((Destination) -> DraftAttachment?)?

  @objc private func showNotebookSharing() {
    guard !toManager, current != nil, let notebook = composerChip as? NotebookConnectionChip else { return }
    notebook.showAccess(relativeTo: plus)
  }

  @objc private func openSource(_ item: NSMenuItem) {
    guard let source = item.representedObject as? String, !sending, !recording else { return }
    contextSource?(source)
  }

  @objc private func attachComparison() {
    guard let current, let file = comparisonAttachment?(current) else { return }
    reviewComparison(current, file: file)
  }

  func reviewComparison(_ owner: Destination, file: DraftAttachment) {
    guard !toManager, current == owner, canWriteMessage, !sending, !recording, window.attachedSheet == nil,
          comparisonAttachment?(owner) == file else { say("Attachment unavailable"); return }
    guard !outgoingFiles.contains(file) else { say("Already attached"); return }
    previewFiles([file], target: fileTarget) { [weak self] in
      self?.current == owner && self?.comparisonAttachment?(owner) == file
    }
  }
  #endif

  private struct FileTarget: Equatable {
    let generation: UUID
    let place: String
    let files: [DraftAttachment]
  }

  private var fileGeneration = UUID()
  private weak var fileSheet: NSWindow?
  private var fileTarget: FileTarget {
    FileTarget(generation: fileGeneration, place: draftPlace, files: outgoingFiles)
  }

  func expireFileReview() {
    inspector?.close()
    fileGeneration = UUID()
    guard let sheet = fileSheet else { return }
    fileSheet = nil
    if let panel = sheet as? NSOpenPanel { panel.cancel(nil) }
    else if sheet.sheetParent === window { window.endSheet(sheet, returnCode: .abort) }
  }

  private var filesByThread = PerSession<[DraftAttachment]>()
  private var removedFile: (place: String, index: Int, file: DraftAttachment)?
  var outgoingFiles: [DraftAttachment] { toManager ? [] : filesByThread[place: draftPlace] ?? [] }
  var outgoingDraft: String { input.stringValue + DraftAttachment.body(outgoingFiles) }
  private var canUndoFileRemoval: Bool { !toManager && removedFile?.place == draftPlace && !sending && !recording }
  private let attachmentStrip = NSView()
  private lazy var overflowFiles: Button = Button("Attachments") { [weak self] in self?.showFilesMenu() }

  private func showFilesMenu() {
    filesMenu().popUp(positioning: nil, at: NSPoint(x: 0, y: overflowFiles.bounds.maxY), in: overflowFiles)
  }
  private lazy var undoFile = Button("Undo removal") { [weak self] in self?.undoRemoval() }
  private var fileButtons = [NSButton]()
  private var visibleFiles = [String]()

  private func filesMenu() -> NSMenu {
    let menu = NSMenu()
    menu.autoenablesItems = false
    for (index, file) in outgoingFiles.enumerated() {
      let item = menu.addItem(withTitle: "Remove \(file.name)", action: #selector(removeFile(_:)), keyEquivalent: "")
      item.target = self
      item.tag = index
      item.isEnabled = !sending && !recording
      item.representedObject = fileTarget
    }
    return menu
  }

  private func placeFiles(width: CGFloat) -> CGFloat {
    let names = outgoingFiles.map(\.name)
    attachmentStrip.isHidden = needsAccount || sending || input.isHidden || (names.isEmpty && !canUndoFileRemoval)
    guard !attachmentStrip.isHidden else { return 0 }
    if visibleFiles != names {
      visibleFiles = names
      fileButtons.forEach { $0.removeFromSuperview() }
      fileButtons = names.enumerated().map { index, name in
        let button = NSButton(title: name + "  ×", target: self, action: #selector(removeFile(_:)))
        button.tag = index
        button.lineBreakMode = .byTruncatingMiddle
        button.toolTip = "Remove " + name
        button.setAccessibilityLabel("Remove " + name)
        button.setAccessibilityIdentifier("attachment.remove.\(index)")
        attachmentStrip.addSubview(button)
        return button
      }
    }
    var x: CGFloat = 0
    undoFile.isHidden = !canUndoFileRemoval
    if canUndoFileRemoval {
      undoFile.frame = NSRect(x: 0, y: 0, width: min(120, width), height: 26)
      x = undoFile.frame.maxX + 4
    }
    overflowFiles.isHidden = true
    for (index, button) in fileButtons.enumerated() {
      let size = min(174, button.intrinsicContentSize.width + 4)
      let reserved: CGFloat = index + 1 < names.count ? 78 : 0
      button.isHidden = !overflowFiles.isHidden || x + size + reserved > width
      button.isEnabled = !recording
      if button.isHidden, overflowFiles.isHidden {
        overflowFiles.isHidden = false
        overflowFiles.title = "+\(names.count - index)"
        overflowFiles.setAccessibilityLabel("All attachments")
        overflowFiles.frame = NSRect(x: x, y: 0, width: max(0, min(74, width - x)), height: 26)
      } else if !button.isHidden {
        button.frame = NSRect(x: x, y: 0, width: size, height: 26)
        x += size + 4
      }
    }
    return 30
  }

  @objc private func removeFile(_ sender: AnyObject) {
    guard !toManager, !sending, !recording else { return }
    let index: Int
    if let item = sender as? NSMenuItem, item.representedObject as? FileTarget == fileTarget { index = item.tag }
    else if let button = sender as? NSButton, fileButtons.contains(where: { $0 === button }) { index = button.tag }
    else { return }
    removeFile(at: index)
  }

  private func removeFile(at index: Int) {
    guard !toManager, !sending, !recording else { return }
    var files = outgoingFiles
    guard files.indices.contains(index) else { return }
    removedFile = (draftPlace, index, files.remove(at: index))
    filesByThread[place: draftPlace] = files.isEmpty ? nil : files
    updateComposer()
    arrange()
  }

  @objc private func undoRemoval() {
    guard canUndoFileRemoval, let removedFile else { return }
    var files = outgoingFiles
    files.insert(removedFile.file, at: min(files.count, removedFile.index))
    guard DraftAttachment.valid(files) else { say("Attachment limit reached"); return }
    filesByThread[place: draftPlace] = files
    self.removedFile = nil
    updateComposer()
    arrange()
  }

  @objc private func attachFiles() {
    guard !toManager, canWriteMessage, !sending, !recording, window.attachedSheet == nil else { return }
    let target = fileTarget
    let picker = NSOpenPanel()
    fileSheet = picker
    picker.allowsMultipleSelection = true
    picker.canChooseDirectories = false
    picker.resolvesAliases = false
    picker.prompt = "Preview"
    picker.title = "Attach text files"
    if let path = current?.workspace ?? activeNotebookWorkspace {
      picker.directoryURL = URL(fileURLWithPath: path)
    }
    picker.beginSheetModal(for: window) { [weak self] response in
      guard let self, self.fileSheet === picker else { return }
      self.fileSheet = nil
      guard response == .OK, self.fileTarget == target, self.canWriteMessage, !self.sending, !self.recording else { return }
      do {
        guard (1...8).contains(picker.urls.count) else { throw Refusal("attachment_count") }
        let files = try picker.urls.map {
          DraftAttachment(name: $0.lastPathComponent, block: try Self.attachmentText([$0]))
        }
        self.previewFiles(files, target: target)
      } catch { self.say("Unavailable attachment · up to 8 UTF-8 files, 192 KB total") }
    }
  }

  static func attachmentText(_ urls: [URL]) throws -> String {
    guard (1...8).contains(urls.count) else { throw Refusal("attachment_count") }
    var message = ""
    for var url in urls {
      // A panel can return the same URL again after a file has been edited or replaced.
      url.removeAllCachedResourceValues()
      let facts = try url.resourceValues(forKeys: [.isRegularFileKey, .isSymbolicLinkKey, .fileSizeKey])
      let name = url.lastPathComponent
      let room = DraftAttachment.byteLimit - message.utf8.count
      guard url.isFileURL, facts.isRegularFile == true, facts.isSymbolicLink == false,
            let size = facts.fileSize, size > 0, size <= room, !name.hasPrefix("."),
            name.rangeOfCharacter(from: .controlCharacters) == nil,
            !["pem", "p12", "key", "pfx"].contains(url.pathExtension.lowercased())
      else { throw Refusal("attachment_unavailable") }
      let descriptor = Darwin.open(url.path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC)
      guard descriptor >= 0 else { throw Refusal("attachment_unavailable") }
      let file = FileHandle(fileDescriptor: descriptor, closeOnDealloc: true)
      defer { try? file.close() }
      var metadata = stat()
      guard fstat(descriptor, &metadata) == 0, (metadata.st_mode & S_IFMT) == S_IFREG,
            metadata.st_size == Int64(size) else { throw Refusal("attachment_unavailable") }
      guard let data = try file.read(upToCount: room + 1), data.count == size, !data.contains(0),
            let text = String(data: data, encoding: .utf8) else { throw Refusal("attachment_text_required") }
      let rows = text.replacingOccurrences(of: "\r\n", with: "\n").components(separatedBy: .newlines)
      guard rows.allSatisfy({ $0.utf8.count <= 8190 }) else { throw Refusal("attachment_line_too_long") }
      let lines = rows.map { "> " + $0 }.joined(separator: "\n")
      message += "\n\nAttachment · \(name)\n\(lines)"
      guard message.utf8.count <= DraftAttachment.byteLimit else { throw Refusal("attachment_too_large") }
    }
    return message
  }

  /// Both previews use the same frozen outgoing text, even if the path has changed on disk.
  @MainActor
  final class AttachmentReview: NSObject, NSTableViewDataSource, NSTableViewDelegate {
    private let files: [DraftAttachment]
    private let tables: [AttachmentCSV?]
    private let accept: NSButton
    private let available: Int
    private let remaining: Int
    private let sizes = NSTextField(labelWithString: "")
    private let panel = NSScrollView()
    let text = NSTextView()
    let table = NSTableView()
    let stack = NSStackView()
    let format = NSPopUpButton(frame: .zero, pullsDown: false)
    private(set) var buttons = [NSButton]()
    private(set) var block = ""
    private(set) var preview: AttachmentCSV?
    var selected: [DraftAttachment] {
      files.indices.compactMap { buttons[$0].state == .on ? files[$0] : nil }
    }

    init(files: [DraftAttachment], accept: NSButton, available: Int, remaining: Int) {
      self.files = files
      self.tables = files.map { AttachmentCSV($0) }
      self.accept = accept
      self.available = available
      self.remaining = remaining
      super.init()
      stack.orientation = .vertical
      stack.alignment = .leading
      stack.spacing = 5
      for (index, file) in files.enumerated() {
        let label = "\(index + 1). \(file.name) · \(file.block.utf8.count) B"
        let check = NSButton(checkboxWithTitle: label, target: self, action: #selector(updateSelection))
        check.state = .on
        check.lineBreakMode = .byTruncatingMiddle
        check.toolTip = file.name
        check.setAccessibilityIdentifier("attachment.file.\(index)")
        check.widthAnchor.constraint(equalToConstant: 380).isActive = true
        stack.addArrangedSubview(check)
        buttons.append(check)
      }
      sizes.font = .monospacedDigitSystemFont(ofSize: 12, weight: .regular)
      sizes.lineBreakMode = .byTruncatingTail
      sizes.widthAnchor.constraint(equalToConstant: 380).isActive = true
      stack.addArrangedSubview(sizes)
      if tables.contains(where: { $0 != nil }) {
        format.target = self
        format.action = #selector(updatePreview)
        format.setAccessibilityLabel("Attachment preview")
        format.setAccessibilityIdentifier("attachment.preview")
        format.widthAnchor.constraint(equalToConstant: 380).isActive = true
        stack.addArrangedSubview(format)
      }
      panel.widthAnchor.constraint(equalToConstant: 380).isActive = true
      panel.heightAnchor.constraint(equalToConstant: files.count > 4 ? 112 : 170).isActive = true
      panel.hasVerticalScroller = true
      panel.autohidesScrollers = true
      text.frame = NSRect(x: 0, y: 0, width: 360, height: 100)
      text.isEditable = false
      text.isVerticallyResizable = true
      text.textContainer?.widthTracksTextView = true
      text.font = .monospacedSystemFont(ofSize: 12, weight: .regular)
      text.setAccessibilityLabel("Outgoing attachment text")
      table.usesAlternatingRowBackgroundColors = true
      table.dataSource = self
      table.delegate = self
      table.setAccessibilityIdentifier("attachment.csv")
      stack.addArrangedSubview(panel)
      updateSelection()
      stack.setFrameSize(stack.fittingSize)
    }

    @objc private func updateSelection() {
      let previous = format.selectedItem?.tag ?? -1
      format.removeAllItems()
      format.addItem(withTitle: "Outgoing text")
      format.lastItem?.tag = -1
      for index in tables.indices where buttons[index].state == .on && tables[index] != nil {
        format.addItem(withTitle: "Preview \(index + 1). \(files[index].name)")
        format.lastItem?.tag = index
      }
      if !format.selectItem(withTag: previous) { format.selectItem(at: 0) }
      format.isEnabled = format.numberOfItems > 1
      let chosen = selected
      block = DraftAttachment.body(chosen)
      text.string = block
      text.scrollToBeginningOfDocument(nil)
      accept.isEnabled = !chosen.isEmpty && chosen.count <= remaining && block.utf8.count <= available
      updatePreview()
    }

    @objc private func updatePreview() {
      let index = format.selectedItem?.tag ?? -1
      let size = "\(block.utf8.count) B"
      preview = tables.indices.contains(index) ? tables[index] : nil
      guard let preview else {
        sizes.stringValue = "\(selected.count) selected · limit \(remaining) · \(size) of \(available) B"
        panel.hasHorizontalScroller = false
        panel.documentView = text
        return
      }
      sizes.stringValue = "\(preview.summary) · \(size) total"
      table.setAccessibilityLabel("\(files[index].name) · \(preview.summary)")
      table.tableColumns.forEach { table.removeTableColumn($0) }
      for (offset, heading) in preview.headings.enumerated() {
        let column = NSTableColumn(identifier: NSUserInterfaceItemIdentifier(String(offset)))
        column.title = heading.isEmpty ? "Column \(offset + 1)" : heading
        column.width = preview.columns == 2 ? 175 : 116
        column.isEditable = false
        table.addTableColumn(column)
      }
      panel.hasHorizontalScroller = true
      panel.documentView = table
      table.reloadData()
      table.deselectAll(nil)
      table.scrollRowToVisible(0)
      table.scrollColumnToVisible(0)
    }

    func numberOfRows(in tableView: NSTableView) -> Int { preview?.sample.count ?? 0 }

    func tableView(_ tableView: NSTableView, viewFor tableColumn: NSTableColumn?, row: Int) -> NSView? {
      guard let sample = preview?.sample, sample.indices.contains(row),
            let id = tableColumn?.identifier, let column = Int(id.rawValue),
            sample[row].indices.contains(column) else { return nil }
      let value = sample[row][column]
      let label = NSTextField(labelWithString: value.replacingOccurrences(of: "\n", with: " ↵ "))
      label.font = .monospacedSystemFont(ofSize: 12, weight: .regular)
      label.lineBreakMode = .byTruncatingTail
      label.toolTip = value
      label.setAccessibilityValue(value)
      return label
    }
  }

  private func previewFiles(_ files: [DraftAttachment], target: FileTarget,
                            currentSelection: @escaping () -> Bool = { true }) {
    let alert = NSAlert()
    alert.messageText = "Text attachments"
    let review = AttachmentReview(
      files: files, accept: alert.addButton(withTitle: "Add to draft"),
      available: max(0, DraftAttachment.byteLimit - DraftAttachment.body(outgoingFiles).utf8.count),
      remaining: max(0, DraftAttachment.countLimit - outgoingFiles.count))
    alert.accessoryView = review.stack
    alert.addButton(withTitle: "Cancel")
    let sheet = alert.window
    fileSheet = sheet
    alert.beginSheetModal(for: window) { [weak self, weak sheet] response in
      guard let self, let sheet, self.fileSheet === sheet else { return }
      self.fileSheet = nil
      guard response == .alertFirstButtonReturn, self.fileTarget == target, !self.toManager,
            self.canWriteMessage, !self.sending, !self.recording, !review.block.isEmpty else { return }
      guard currentSelection() else { self.say("Attachment unavailable"); return }
      let files = self.outgoingFiles + review.selected
      guard DraftAttachment.valid(files) else { self.say("Attachment limit reached"); return }
      self.filesByThread[place: target.place] = files
      self.removedFile = nil
      self.updateComposer()
      self.arrange()
    }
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
  var onStartThread: (ThreadSetting) -> Void = { _ in }
  /// The menu of a thread that has not started: the bridge knows it without a runtime.
  var onNewThreadModel: () async throws -> Object = { throw Refusal("thread_unavailable") }
  private var settingsGeneration = 0
  /// The choices that a person waits for. Only this wait is named above the field.
  private var loadingOptions: Int? {
    didSet {
      if loadingOptions != nil { notice.stringValue = "Loading options…" }
      else if oldValue != nil, !sending, !recording { notice.stringValue = restingNotice }
    }
  }
  /// The read of the model menu that is under way. What the menu shows stays until its answer.
  private var modelRead: Int?
  /// The accounts may have changed since that read began.
  private var modelReadAgain = false
  /// The accounts at the last look. Another set of them has other models.
  private var signedInAccounts = Set<AuthProviderKind>()
  /// The last menu of a new thread. The next one shows it until it is read again.
  private var newThreadMenu: UnifiedModelPickerSnapshot?
  /// A thread that just started keeps the menu it was started with until its first frame.
  private var startedModel: (thread: Destination, menu: UnifiedModelPickerSnapshot)?

  private func invalidateSettings() {
    settingsGeneration &+= 1
    if loadingOptions != nil { loadingOptions = nil }
    modelRead = nil
    modelReadAgain = false
    modelPickerSnapshot = nil
    modelPickerWired = false
    dismissModelPicker()
    modelPickerController.reset()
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
            let revision = snapshot.catalogRevision, self.current == nil || !revision.isEmpty else { return }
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
      ]
      if let effort { args["effort"] = effort }
      if let serviceTier { args["service_tier"] = serviceTier }
      if revision.isEmpty {
        self.dismissModelPicker()
        let same = !switchingModel && effort == snapshot.currentEffort && serviceTier == snapshot.currentTier
        if !same { self.onStartThread(.pick(args)) }
        return
      }
      args["revision"] = revision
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
    modelPickerController.onSignIn = { [weak self] kind in
      self?.dismissModelPicker()
      self?.signInForModels(kind)
    }
    modelPickerController.onDismiss = { [weak self] in
      self?.dismissModelPicker()
    }
  }

  func applyModelPickerSnapshot(_ payload: Object) {
    guard let snapshot = UnifiedModelPickerSnapshot(payload: payload) else { return }
    wireModelPickerIfNeeded()
    modelPickerSnapshot = snapshot
    WorkspaceType.learnNames(of: snapshot.options)
    deviceEnabled = snapshot.onDevice
    setKeyAccounts(snapshot.keyAccounts)
    if current == nil { newThreadMenu = snapshot }
    modelPickerController.loadViewIfNeeded()
    modelPickerController.update(snapshot: snapshot)
    updateModelBar(toManager ? "Manager" : "Core")
    setAccounts(snapshot.button == .signIn ? snapshot.signIn : nil)
  }

  /// No account can run an agent, so the accounts stand in place of the message box.
  var needsAccount: Bool { accountsUnread || signInPlace.accounts != nil }
  var onAccounts: () -> Void = {}
  /// A new thread shows neither the box nor the accounts before the first answer.
  private var accountsAwaited = false
  private var accountsUnread: Bool { accountsAwaited && current == nil }
  func awaitAccounts() {
    accountsAwaited = true
    arrange()
  }
  private(set) lazy var signInPlace: SignInPlace = {
    let place = SignInPlace()
    place.onLocal = { [weak self] in
      guard let self else { return }
      if let onLocalProject { onLocalProject() } else { onProject() }
    }
    place.onSignIn = { [weak self] kind in self?.open(kind) { self?.readModels() } }
    root.addSubview(place)
    return place
  }()

  /// The draft stays in its field while the box is closed, and has the cursor again when it opens.
  private func setAccounts(_ accounts: [ModelSignIn]?) {
    let before = signInPlace.accounts, closed = needsAccount
    accountsAwaited = false
    _ = signInPlace.show(accounts)
    let turns = closed != needsAccount
    guard turns || before != accounts else { return }
    onAccounts()
    if turns, accounts != nil {
      drawer = nil
      dismissModelPicker()
      if let editor = input.currentEditor(), window.firstResponder === editor { window.makeFirstResponder(nil) }
    }
    refreshChat()
    arrange()
    if turns, accounts == nil, window.isVisible, !composer.isHidden, !showCode { window.makeFirstResponder(input) }
  }

  /// Opens from what is known and brings it up to date in place.
  private func openModelMenu() {
    guard link != .opening else { return }
    if modelPickerSnapshot == nil { loadingOptions = settingsGeneration } else { presentModelPicker() }
    readModels()
  }

  /// Asks for the menu again. After a fault what stands there stays.
  func readModels() {
    guard modelRead != settingsGeneration else { return modelReadAgain = true }
    guard current == nil || coreThread else { return }
    // A saved thread that no client runs has no menu, but its box follows the accounts too.
    let session = current, generation = settingsGeneration, asksThread = session != nil && !offline
    modelRead = generation
    Task {
      // A switch can leave the new-thread screen before this task gets its first turn.
      guard generation == settingsGeneration, current == session else { return }
      let answer: Result<Object, Error>
      do { answer = .success(asksThread ? try await onOptions("model") : try await onNewThreadModel()) }
      catch { answer = .failure(error) }
      guard generation == settingsGeneration, current == session else { return }
      modelRead = nil
      defer { if modelReadAgain { modelReadAgain = false; readModels() } }
      if session != nil, !asksThread {
        if case .success(let menu) = answer, let known = UnifiedModelPickerSnapshot(payload: menu) {
          setAccounts(known.button == .signIn ? known.signIn : nil)
        }
        return
      }
      let awaited = loadingOptions == generation
      if awaited { loadingOptions = nil }
      switch answer {
      case .success(let menu):
        applyModelPickerSnapshot(menu)
        if awaited, !toManager, !sending, !recording { presentModelPicker() }
      case .failure(let error):
        if accountsAwaited { setAccounts(nil) }
        if (awaited || modelPickerPopover.isShown), !sending { notice.stringValue = error.localizedDescription }
      }
    }
  }

  /// The menu of the new thread goes with it when it starts.
  func keepModel(for thread: Destination) {
    if current == nil, let menu = modelPickerSnapshot { startedModel = (thread, menu) }
  }

  /// Sends a choice that was made before the thread was there.
  func choose(_ setting: Object) {
    guard let revision = modelPickerSnapshot?.catalogRevision, !revision.isEmpty else {
      notice.stringValue = "Settings unavailable"
      return
    }
    onControl("desktop-setting", setting.merging(["revision": revision]) { $1 })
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
    if target.window != nil { onShowMenu(modelPickerPopover, target) }
  }
  var onShowMenu: (NSPopover, NSView) -> Void = { $0.show(relativeTo: $1.bounds, of: $1, preferredEdge: .maxY) }

  func dismissModelPicker() {
    modelPickerPopover.close()
  }

  @objc private func selectAgents() { openSettings("agents") }

  func openSettings(_ requested: String, forAgent agent: String? = nil) {
    let field = toManager && requested != "permissions" ? "agents" : requested
    guard !offline, loadingOptions == nil, !sending, !recording, !needsAccount else { return }
    if field == "model", agent == nil, current == nil || coreThread && (modelPickerSnapshot != nil || !model.isEmpty) {
      openModelMenu()
      return
    }
    if current == nil, !toManager, agent == nil { onStartThread(.open(field)); return }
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
    Task {
      defer { if loadingOptions == generation { loadingOptions = nil } }
      do {
        let options = try await onOptions(field)
        guard (field == "permissions" || generation == settingsGeneration), current == session,
          recipient == toManager, (field == "permissions" || selectedModel == model), !offline,
          !sending, !recording, window.isVisible, !startedKey || window.isKeyWindow else { return }
        guard agent == nil || sideID == agent && hasRail else { return }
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
          loadingOptions = nil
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
      let preferredOrder = ["manual", "yolo", "auto_allow"]
      let ordered = preferredOrder.filter { modes[$0] != nil }
        + modes.keys.filter { !preferredOrder.contains($0) }.sorted()
      for mode in ordered { choice(field, mode, modes[mode] ?? mode, selected) }
      let standing = (options["standing"] as? [Object] ?? []).compactMap(StandingApproval.init)
      if !standing.isEmpty { menu.addItem(.separator()) }
      for grant in standing {
        menu.addItem(withTitle: grant.line, action: nil, keyEquivalent: "").isEnabled = false
        choice("standing", String(grant.seq), "Stop", nil)
      }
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
    let accounts = options["core_providers"] as? [[String: String]] ?? []
    if let provider = options["provider"] as? String, accounts.count > 1 {
      menu.addItem(.sectionHeader(title: "Core provider"))
      for account in accounts {
        if let key = account["key"], let label = account["label"] { choice("provider", key, label, provider) }
      }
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
    guard item.state != .on, coreThread, !offline, !sending, !recording,
          let args = item.representedObject as? [String: String],
          !toManager || args["field"] == "agents" else { return }
    let isPerm = args["field"] == "permissions"
    guard isPerm || item.tag == settingsGeneration else { return }
    if isPerm && args["value"] == "yolo" { guard confirmYolo() else { return } }
    guard (isPerm || item.tag == settingsGeneration), !offline, !sending, !recording else { return }
    if isPerm, let nextPerm = args["value"] {
      permission = nextPerm
      wantsOff = nextPerm == "manual" ? false : nil
      refreshChat()
    }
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
  /// Keep the layout of a confirmed blank project too. No saved view authorizes a send.
  private struct SavedTranscript {
    let core, manager: [Message]
    let sides: [String: [Message]]
    let blank: Bool
  }
  private var savedTranscripts = [Destination: SavedTranscript]()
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
  let mux: VisualPanelMux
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
  var onRunThreadChange: (() -> Void)?
  private var current: Destination? {
    didSet {
      if current != oldValue {
        closeReader()
        #if SYNTH_NOTEBOOK
        runOpening = nil
        computeAvailable = false
        #endif
        onRunThreadChange?()
      }
      if current?.place != oldValue?.place {
        expireFileReview()
        leaveInlineViews()
      }
    }
  }
  func leaveInlineViews() {
    inlineViews.leave()
    openSources = []
  }
  func shows(_ thread: Destination) -> Bool { current == thread }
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

  func refreshUsage(force: Bool = false) {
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
    let provider = coreProvider.flatMap(accountLabel)
    usage.setAccessibilityLabel(["Usage", provider, provider == nil ? nil : value].compactMap { $0 }.joined(separator: " · "))
    usage.setAccessibilityValue(summary)
    usage.image = CoreUsageRingModel.ringImage(used: fraction)
  }

  /// The name of the account behind the runtime's provider name.
  private func accountLabel(_ wire: String) -> String? {
    UsageProvider(wire)?.auth.displayName ?? keyAccounts.first { $0.wire == wire }?.label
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
  var onLocalProject: (() -> Void)?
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

  /// The panels that stand in windows of their own, and the search result that has none yet.
  var panelOpeners: [PanelOpener] = [] {
    didSet {
      guard panelOpeners != oldValue else { return }
      buildMenu()
      arrange()
    }
  }
  var onPanelOpener: (String) -> Void = { _ in }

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
    for opener in panelOpeners {
      let item = menu.addItem(withTitle: opener.title, action: #selector(chooseOpener(_:)), keyEquivalent: "")
      item.target = self
      item.representedObject = opener.block
      item.state = opener.shown ? .on : .off
    }
    addNewPanel(to: menu)
    return menu
  }

  @objc private func chooseOpener(_ item: NSMenuItem) {
    if let block = item.representedObject as? String { onPanelOpener(block) }
  }

  /// From the row of the conversation that says the panel was made. A panel that is open stays.
  private func showPanel(_ id: String) {
    unseenPanelFailures.remove(id)
    _ = mux.show(id, beside: anchor.map(mux.home) ?? window)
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

  /// The session's pills, under the title and over the conversation. Without any it takes no room.
  private(set) lazy var pillRow = PanelPillRow(mux.pills)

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
    #if SYNTH_NOTEBOOK
    let bottom = [composer, queueBar, monitorsBar, subagentsBar, approvalCard].filter { !$0.isHidden && $0.frame.height > 0 }.map(\.frame.minY).min()
    #else
    let bottom = [composer, queueBar, approvalCard].filter { !$0.isHidden && $0.frame.height > 0 }.map(\.frame.minY).min()
    #endif
    let top = pillRow.isHidden ? bar.frame.maxY : pillRow.frame.maxY
    let room = NSRect(x: 0, y: top, width: root.bounds.width, height: (bottom ?? root.bounds.height) - top)
    return host.convertToScreen(root.convert(room, to: nil))
  }
  private var panelCovers: Bool { !needsAccount && root.bounds.width < 704 && railPreference == true && sideID != nil }
  private var railWidth: CGFloat { panelCovers ? root.bounds.width : 334 }
  private var hasRail: Bool {
    !needsAccount && railPreference == true && (root.bounds.width >= 704 || sideID != nil)
  }
  private var hasSidebar: Bool { !unifiedHosted && showSidebar && (!hasRail || root.bounds.width >= 1000) }
  var projectNavigationVisible: () -> Bool = { false }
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
    sidebar.drawsBackground = false
    sidebar.hasVerticalScroller = true
    sidebar.autohidesScrollers = true
    sidebar.documentView = menu
    root.wantsLayer = true
    for view in [scroll, agents, history, sideBox, agentTitle, sidebar, project] as [NSView] {
      view.wantsLayer = true
    }
    #if SYNTH_NOTEBOOK
    for pane in [root, bay, stage, menu, bar, splitLine, scroll, scroll.contentView, tray, tray.contentView, subagentsBar, monitorsBar, queueBar] as [NSView] { pane.clipsToBounds = true }
    #else
    for pane in [root, bay, stage, menu, bar, splitLine, scroll, scroll.contentView, tray, tray.contentView, queueBar] as [NSView] { pane.clipsToBounds = true }
    #endif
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
    automationDrawer.onFold = { [weak self] in self?.arrange() }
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
    NotificationCenter.default.addObserver(self, selector: #selector(rememberScroll),
      name: NSScrollView.didEndLiveScrollNotification, object: scroll)
    jump.symbol("arrow.down.circle.fill", help: "Jump to latest", size: 21, tint: .labelColor)
    jump.wantsLayer = true
    jump.layer?.cornerRadius = 14
    jump.isHidden = true
    brand.font = .systemFont(ofSize: 19, weight: .medium)
    brand.textColor = WorkspaceType.sidebar
    workflowShortcut.isBordered = false
    workflowShortcut.font = WorkspaceType.reading(13)
    workflowShortcut.contentTintColor = WorkspaceType.sidebar
    workflowShortcut.setAccessibilityIdentifier("header.workflow")
    workflowShortcut.setAccessibilityLabel("Workflow & Prism inspector")
    threadLinksButton.isBordered = false
    threadLinksButton.font = WorkspaceType.reading(12)
    threadLinksButton.contentTintColor = WorkspaceType.muted
    threadLinksButton.image = NSImage(systemSymbolName: "link", accessibilityDescription: "Thread links")?
      .withSymbolConfiguration(.init(pointSize: 11, weight: .medium))
    threadLinksButton.imagePosition = .imageLeading
    threadLinksButton.imageHugsTitle = true
    threadLinksButton.setAccessibilityIdentifier("header.thread_links")
    threadLinksButton.setAccessibilityLabel("Thread links")
    threadLinksButton.toolTip = "Thread links"
    chautauqua.isHidden = true
    chautauqua.onClose = { [weak self] in self?.closeChautauqua() }
    chautauqua.onSelectTab = { [weak self] _ in self?.persistThreadUIState() }
    managerShortcut.isBordered = false
    managerShortcut.font = WorkspaceType.reading(13)
    managerShortcut.contentTintColor = WorkspaceType.sidebar
    managerShortcut.toolTip = "Message Manager"
    managerShortcut.setAccessibilityLabel("Message Manager")
    reconnect.isHidden = true
    reconnect.isBordered = false
    reconnect.font = .systemFont(ofSize: 12, weight: .medium)
    reconnect.contentTintColor = StateTone.accent.color
    notice.font = .systemFont(ofSize: 12)
    notice.lineBreakMode = .byTruncatingTail
    notice.alignment = .center
    terminal.symbol("terminal", help: "Terminal", size: 14)
    plus.symbol("plus", help: "Add and select role", size: 16, tint: .labelColor)
    root.fill = WorkspaceType.paper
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
    bar.fill = WorkspaceType.paper
    splitLine.fill = NSColor.labelColor.withAlphaComponent(0.075)
    stage.fill = WorkspaceType.paper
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
    planMenu.start = { [weak self] in self?.beginGoal("") }
    planMenu.composerText = { [weak self] in
      guard let self, !self.toManager, self.displayedWorker == nil else { return "" }
      #if SYNTH_NOTEBOOK
      guard self.textRegionStore.isEmpty else { return "" }
      #endif
      guard (self.input.currentEditor() as? NSTextView)?.hasMarkedText() != true else { return "" }
      return self.input.stringValue
    }
    planMenu.acceptedDraft = { [weak self] draft in
      guard let self, !self.toManager, !self.recording, self.input.stringValue == draft else { return }
      self.input.replaceText("")
    }
    planMenu.reportError = { [weak self] error in self?.say(error) }
    // Start controls sit below the composer on a blank page, above the stage.
    for v: NSView in [brand, search, sidebar, splitLine, bar, header, sessionName, researchResults.button, contextButton, threadLinksButton, workflowShortcut, managerShortcut, toggle, layout, voice, panelsButton, hide, stop, stage, planMenu.button,
                      code, bay, divider, agents, automationDetail, closeAutomation, researchPanel, closeResearch, portalsPanel, closePortals, chautauqua, railLine, agentTitle, railToggle, terminal, standing, tray, automationDrawer, experimentsDrawer, trayToggle, sideToggle, automationToggle, experimentsToggle, delegationNotice, composer, notice, reconnect] { root.addSubview(v) }
    root.addSubview(pillRow)
    pillRow.onChange = { [weak self] in self?.arrange() }
    pillRow.onItems = { [weak self] in if self?.standing.redraw() == true { self?.arrange() } }
    standing.onLeft = { [weak self] in self.map { _ = $0.window.makeFirstResponder($0.input) } }
    pillRow.onEscape = { [weak self] in self.map { _ = $0.input.window?.makeFirstResponder($0.input) } }
    setupAssistant()
    standing.isHidden = true
    wireResearchPanels()
    wirePortalsPanel()
    for v: NSView in [scroll, conversationHead, conversationFoot, project, line, jump] { stage.addSubview(v) }
    #if SYNTH_NOTEBOOK
    let composerViews: [NSView] = [input, pendingHint, textRegionChipBar, plus, shield, access, permissionButton, workspaceAccessButton, folderChip, modelLabel, microphone, submit]
    #else
    let composerViews: [NSView] = [input, pendingHint, plus, shield, access, permissionButton, folderChip, modelLabel, microphone, submit]
    #endif
    for v: NSView in composerViews { composer.addSubview(v) }
    composer.addSubview(attachmentStrip)
    attachmentStrip.addSubview(overflowFiles)
    attachmentStrip.addSubview(undoFile)
    #if SYNTH_NOTEBOOK
    textRegionChipBar.onSelectRegion = { [weak self] region in self?.onSelectTextRegion?(region) }
    textRegionChipBar.onRemoveRegion = { [weak self] id in
      guard let self else { return }
      self.textRegionStore.remove(id: id)
      self.updateComposer()
      self.arrange()
    }
    textRegionChipBar.onResize = { [weak self] in self?.arrange() }
    workspaceAccessButton.isBordered = false
    workspaceAccessButton.font = .systemFont(ofSize: 12, weight: .medium)
    workspaceAccessButton.contentTintColor = WorkspaceType.muted
    workspaceAccessButton.image = NSImage(systemSymbolName: "folder.badge.gearshape", accessibilityDescription: "Workspace access")?
      .withSymbolConfiguration(.init(pointSize: 11, weight: .medium))
    workspaceAccessButton.imagePosition = .imageLeading
    workspaceAccessButton.cell?.lineBreakMode = .byTruncatingTail
    workspaceAccessButton.setAccessibilityIdentifier("composer.workspace_access")
    workspaceAccessPopover.onGrantFolder = { [weak self] path, writable in
      self?.onControl("desktop-grant-folder", ["path": path, "writable": writable])
    }
    workspaceAccessPopover.onToggleWritable = { [weak self] alias, writable in
      self?.onControl("desktop-grant-mode", ["alias": alias, "writable": writable])
    }
    workspaceAccessPopover.onRevokeGrant = { [weak self] alias in
      self?.onControl("desktop-grant-revoke", ["alias": alias])
    }
    #endif
    setupSide()
    access.font = WorkspaceType.reading(13)
    access.textColor = WorkspaceType.muted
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
    submit.symbol("arrow.up.circle.fill", help: "Send to Manager", size: 31, tint: StateTone.accent.color)
    railToggle.symbol("sidebar.right", help: "Show or hide side agents", size: 14)
    composer.wantsLayer = true
    composer.layer?.cornerRadius = 19
    composer.field = input
    composer.layer?.shadowOffset = CGSize(width: 0, height: -3)
    composer.layer?.shadowRadius = 10
    composer.layer?.shadowOpacity = 0.045
    composer.clipsToBounds = false
    updateComposer()
    toggle.symbol("sidebar.left", help: "Show or hide sidebar", size: 15)
    layout.symbol("rectangle.split.2x1", help: "Split view", size: 15)
    voice.symbol("waveform", help: "Show pill", size: 14)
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
    project.lineBreakMode = .byWordWrapping
    project.maximumNumberOfLines = 0
    line.alignment = .center
    line.font = .systemFont(ofSize: 13)
    line.lineBreakMode = .byTruncatingTail
    header.font = .systemFont(ofSize: 13, weight: .medium)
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
    current: Destination?, recent: [Item], workers: [ManagerWorker], panels: [PanelChipItem],
    opening: Bool = false
  ) {
    guard self.current != current || self.recent != recent || self.workers != workers
      || chips != panels || pins != Setup.pinned || allowsPins != Setup.allowsPins else { return }
    pins = Setup.pinned
    allowsPins = Setup.allowsPins
    if self.current != current {
      keepAnchor()
      restoringAnchor = anchors[current] != nil
      if usagePanel.isShown { dismissUsage() }
      memoryRows.clearNote()
      memoryRows = MemoryRows { [weak self] command in self?.runMemory(command) }
      playbookPanel.close()
      invalidateSettings()
      if let started = startedModel, started.thread == current { modelPickerSnapshot = started.menu }
      startedModel = nil
      if current == nil { modelPickerSnapshot = newThreadMenu }
      coreLastTurn = ""
      managerLastTurn = ""
      corePrice = nil
      managerPrice = nil
      // Do not flash Synth usage while a ChatGPT thread reconnects.
      let visible = Set(recent.map(\.destination)).union(pins)
      knownProviders = knownProviders.filter { visible.contains($0.key) || $0.key == current }
      if let previous = self.current {
        let blank = previous.codingThread && coreEntries.isEmpty && planMenu.revision == 0 &&
          !coreBusy && !sending && pendingBubble == nil && approval == nil && queueBar.isEmpty && failure == nil
        if blank || !coreEntries.isEmpty || !managerEntries.isEmpty || conversations.values.contains(where: { !$0.isEmpty }) {
          savedTranscripts[previous] = SavedTranscript(
            core: coreEntries, manager: managerEntries, sides: conversations, blank: blank)
        } else if planMenu.revision != nil {
          savedTranscripts.removeValue(forKey: previous)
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
      restoreRecipient = current?.codingThread == true
      if let previous = self.current, var attempt = steeringAttempt {
        if attempt.status == .requesting { attempt.status = .unknown }
        savedSteeringAttempts[previous] = attempt
      }
      savedSteeringAttempts = savedSteeringAttempts.filter {
        visible.contains($0.key) || $0.key == current || $0.key == self.current
      }
      steeringAttempt = nil
      steeringDraftRevision &+= 1
      optimisticUserMessages.removeAll()
      updateLive([:], threads: [:])
      steeringAttempt = current.flatMap { savedSteeringAttempts.removeValue(forKey: $0) }
      let steeringLabel = steeringAttempt?.status.label ?? ""
      steeringStatus.stringValue = steeringLabel
      steeringStatus.setAccessibilityLabel(steeringLabel)
      saveDraft()
      if !managerDraft.isEmpty || !codingDraft.isEmpty || filesByThread[place: draftPlace] != nil {
        drafts[place: draftPlace] = (managerDraft, codingDraft)
      }
      input.abortEditing()
      (managerDraft, codingDraft) = takeDraft(at: current?.place ?? initialPlace) ?? ("", "")
      toManager = current != nil && current?.codingThread != true
      input.stringValue = toManager ? managerDraft : codingDraft
      planMenu.reset()
      _ = researchResults.update([])
      planDisclosures.removeAll()
      openComparisons.removeAll()
      openQuotes.removeAll()
      expandedGroups.removeAll()
      expandedFaults.removeAll()
      openWork.removeAll()
      openCalls.removeAll()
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
      automationCards.clear()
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
      standing.forget()
      inspector?.close()
      contextReading = nil
      _ = queueBar.update(changes: [], messages: [])
      #if SYNTH_NOTEBOOK
      _ = monitorsBar.update([], wakes: [])
      #endif
      monitorsReserve = 0
      #if SYNTH_NOTEBOOK
      _ = subagentsBar.update([])
      #endif
      subagentsReserve = 0
      topBarReserve = 0
      #if SYNTH_NOTEBOOK
      workspaceAccessPopover.leaveThread()
      #endif
      threadLinksPanel.performClose(nil)
      threadLinksPopoverView = nil
      threadLinks = .empty
      updateThreadLinksButton()
      #if SYNTH_NOTEBOOK
      textRegionStore.clear()
      updateWorkspaceAccessSummary(workspacePath: current?.workspace ?? "")
      #endif
      #if SYNTH_NOTEBOOK
      if let next = current, SessionThreadFlags.isUnread(next) {
        SessionThreadFlags.setUnread(false, for: next)
        onPinsChanged?()
      }
      #endif
      tasks.subviews.forEach { $0.removeFromSuperview() }
      tray.contentView.scroll(to: .zero)
      managerAccess = .unreported
      taskWidth = 0
      model = ""
      permission = ""
      standingApprovals = []
      folderChip.folder = nil
      agentBox = nil
      (approvalsOff, wantsOff) = (nil, nil)
      displayedWorker = nil
      link = opening ? .opening : .live
      resetOpening()
      notice.stringValue = restingNotice
      notice.toolTip = nil
      sending = false
      pendingBubble = nil
      handedOver = false
      input.isHidden = false
      updateComposer()
      if code.target != nil && code.target != current { code.detach(); showCode = false }
      failure = nil
      portalsOpen = false
      portalsPanel.resetSession()
      syncResearchWorkspace(current?.workspace)
      #if SYNTH_NOTEBOOK
      if let next = current, let savedUI = SessionSaveStore.shared.loadUIState(for: next) {
        if let rawDrawer = savedUI.drawer, let restoredDrawer = Drawer(rawValue: rawDrawer) {
          drawer = restoredDrawer
        }
        if let tab = savedUI.inspectorTab {
          chautauqua.selectTab(tab, notify: false)
        }
        if savedUI.inspectorOpen == true {
          chautauquaOpen = true
          railPreference = true
          agentTitle.stringValue = "Chautauqua"
        } else if savedUI.inspectorOpen == false {
          chautauquaOpen = false
        }
      }
      #endif
      if chautauquaOpen { chautauqua.setWorkspace(current?.workspace ?? activeNotebookWorkspace) }
    }
    let leaves = self.current != nil && current == nil
    self.current = current
    if leaves { readModels() }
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
    let known = Set(chips.map(\.panelId))
    self.chips = panels
    if known != Set(panels.map(\.panelId)), coreEntries.contains(where: { $0.panel != nil }) {
      // The rows that open a panel can do it only while it is there.
      (checkpoints, displayedWidth) = ([], 0)
    }
    unseenPanelFailures.formUnion(panels.filter { $0.crashed || $0.stale }.map(\.panelId))
    unseenPanelFailures.formIntersection(panels.map(\.panelId))
    refresh()
  }

  private var place: WindowPlace?
  /// The next time the window comes on screen it stands where the last run left it.
  private var isPlaced = false

  func restorePlace(from defaults: UserDefaults) {
    standing.memory.load(from: defaults)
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
    threadLinksPanel.performClose(nil)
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
    guard coreThread, var initial = drafts[place: initialPlace], input.stringValue.isEmpty,
          toManager || filesByThread[place: draftPlace] == nil else { return }
    if !toManager {
      filesByThread[place: draftPlace] = filesByThread[place: initialPlace]
      filesByThread[place: initialPlace] = nil
    }
    self.toManager = toManager
    input.stringValue = toManager ? initial.0 : initial.1
    if toManager { initial.0 = "" } else { initial.1 = "" }
    drafts[place: initialPlace] = initial
    updateComposer()
  }

  func forgetHistory() {
    removedFile = nil
    filesByThread.removeAll()
    anchors.removeAll()
    restoringAnchor = false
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
               manager: ManagerAccess = .unreported, plan: RunPlan? = nil, planRevision: Int? = nil) {
    let previousOptimistic = optimisticUserMessages
    reconcileOptimisticUserMessages(against: messages)
    if managerAccess == manager && nodes == agents && coreEntries == messages && planMenu.plan == plan
      && planMenu.revision == (plan?.revision ?? planRevision)
      && self.model == model && self.permission == permission
      && optimisticUserMessages == previousOptimistic
    {
      // InlineSlot equality describes layout. A final sample can arrive at the same height.
      for index in messages.indices where !messages[index].inline.isEmpty {
        let prior = coreEntries[index].inline
        if prior.elementsEqual(messages[index].inline, by: { $0.content == $1.content }) { continue }
        coreEntries = messages
        if !toManager, displayedWorker == nil { inlineViews.take(messages) }
        break
      }
      return
    }
    let goalChanged = planMenu.plan?.goal != plan?.goal
    planMenu.update(plan, revision: planRevision)
    if goalChanged && chautauquaOpen { chautauqua.suggestGoal() }
    if !openQuotes.isEmpty {
      openQuotes = openQuotes.filter { messages.indices.contains($0.key) && messages[$0.key].text == $0.value }
    }
    if !planDisclosures.isEmpty {
      let anchors = Set(messages.compactMap { $0.planAnchor })
      planDisclosures = planDisclosures.filter { anchors.contains($0.key) }
    }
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
      #if SYNTH_NOTEBOOK
      if subagentsBar.update(agents) { arrange() }
      #endif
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
    if !standing.redraw(), drawer != .automations && selectedAutomationID == nil
      && Self.automationToggleState(projection) == toggleBefore { return }
    arrange()
  }

  @discardableResult
  private func drawAutomations() -> AutomationDrawerProjection? {
    let shown = link == .live ? automationProjection : automationProjection?.lastReported(link.word)
    automationDrawer.update(projection: shown)
    let word = link.word, live = link == .live
    standing.take((shown?.automations ?? []).compactMap { $0.standing(live ? nil : word) },
                  ended: { id in shown?.detail(for: id)?.row.shown }, session: standingSession)
    if let detail = selectedAutomationID.flatMap({ shown?.detail(for: $0) }) { automationDetail.display(detail) }
    if !automationCards.take(shown) { relayoutConversation() }
    return shown
  }

  /// A revised plan can have more rows of steps, so the rows below its card take their places again.
  private func relayoutConversation() {
    checkpoints = []
    displayedWidth = 0
    layoutMessages()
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
    (portalsOpen, chautauquaOpen) = (false, false)
    selectedAutomationID = id
    automationDrawer.selectedID = id
    standing.see(id)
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

  private struct OptimisticUserMessage: Equatable {
    let id: String
    let text: String
    let queued: Bool
    let baselineUserCount: Int
  }
  private var optimisticUserMessages = [OptimisticUserMessage]()

  private func reconcileOptimisticUserMessages(against serverMessages: [Message]) {
    guard !optimisticUserMessages.isEmpty else { return }
    let serverUsers = serverMessages.filter { $0.role == .user }
      .map { $0.text.trimmingCharacters(in: .whitespacesAndNewlines) }
    var remaining = [OptimisticUserMessage]()
    var matchedFrom = 0
    for opt in optimisticUserMessages {
      let needle = opt.text.trimmingCharacters(in: .whitespacesAndNewlines)
      let startIdx = max(matchedFrom, min(opt.baselineUserCount, serverUsers.count))
      if let found = serverUsers[startIdx...].firstIndex(of: needle) {
        matchedFrom = found + 1
        continue
      }
      remaining.append(opt)
    }
    optimisticUserMessages = remaining
  }

  /// The runtime has MESSAGE. STARTS says that a turn follows, which the next frame shows.
  func accepted(_ message: String, response: String?, starts: Bool = false) {
    if !toManager {
      let baseline = coreEntries.filter { $0.role == .user }.count
      optimisticUserMessages.append(
        OptimisticUserMessage(id: UUID().uuidString, text: message, queued: coreBusy, baselineUserCount: baseline)
      )
    }
    if toManager {
      managerEntries.append(Message(.user, message))
      if let response { managerEntries.append(Message(.agent, response)) }
    }
    if outgoingDraft.utf8.elementsEqual(message.utf8) {
      if !toManager {
        filesByThread[place: draftPlace] = nil
        removedFile = nil
      }
      if let editor = input.currentEditor() {
        editor.string = ""
        editor.selectedRange = NSRange(location: 0, length: 0)
      }
      input.stringValue = ""
    }
    setSending(false)
    handedOver = starts
    if window.isKeyWindow { window.makeFirstResponder(input) }
    refreshChat()
    scrollToLatest()
    rememberScroll()
  }
  /// Between the runtime's receipt for a message and the first frame that has it.
  private var handedOver = false

  // Keep the actual draft recoverable until the runtime confirms its operation.
  private var pendingBubble: Message?

  func presentSubmission(_ text: String) {
    input.abortEditing()
    input.isHidden = true
    pendingBubble = Message(.user, text)
    setSending(true)
    refreshChat()
    scrollToLatest()
    rememberScroll()
  }

  func setSending(_ value: Bool, error: String = "") {
    sending = value
    handedOver = handedOver && error.isEmpty
    let completed = !value && pendingBubble != nil
    if completed {
      pendingBubble = nil
      input.isHidden = false
    }
    notice.stringValue = value ? (pendingBubble == nil ? "Sending…" : "") : (error.isEmpty ? restingNotice : error)
    notice.toolTip = error.isEmpty ? nil : error
    if !value && !error.isEmpty {
      // The card says it beside its buttons.
      if approvalCard.refuse(error) { notice.stringValue = restingNotice }
      if wantsOff != nil { wantsOff = nil; refreshChat() }
    }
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
    let files = filesByThread[session] ?? []
    func matchesCore(_ question: String) -> Bool {
      if files.isEmpty { return SentWords.same(question, text) }
      return (question + DraftAttachment.body(files)).utf8.elementsEqual(text.utf8)
    }
    if let kept = drafts[session] {
      let sentCore = matchesCore(kept.1)
      if sentCore { filesByThread[session] = nil }
      let left = (SentWords.same(kept.0, text) ? "" : kept.0, sentCore ? "" : kept.1)
      drafts[session] = left.0.isEmpty && left.1.isEmpty ? nil : left
    }
    sideDrafts[session] = sideDrafts[session]?.filter { !SentWords.same($0.value, text) }
    guard current == session, !sending else { return }
    if SentWords.same(sideInput.stringValue, text) { sideInput.stringValue = "" }
    saveDraft()
    if SentWords.same(managerDraft, text) { managerDraft = "" }
    if matchesCore(codingDraft) {
      codingDraft = ""
      filesByThread[session] = nil
      if removedFile?.place == session.place { removedFile = nil }
    }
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
    let here = draftPlace
    var main = drafts.values, sides = sideDrafts.values
    main[here] = toManager ? (input.stringValue, codingDraft) : (managerDraft, input.stringValue)
    if let sideID { sides[here, default: [:]][sideID] = sideInput.stringValue }
    for (place, entry) in anchors.values { book[.init(place: place, field: .anchor)] = entry }
    for (place, texts) in main {
      add(texts.0, at: place, .manager)
      if !texts.1.isEmpty || filesByThread[place: place] != nil {
        book[.init(place: place, field: .core)] = .init(text: texts.1, attachments: filesByThread[place: place])
      }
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
      case .core:
        drafts[place: slot.place] = (drafts[place: slot.place]?.0 ?? "", entry.text)
        filesByThread[place: slot.place] = entry.attachments
      case .manager: drafts[place: slot.place] = (entry.text, drafts[place: slot.place]?.1 ?? "")
      case .agreed: sharedManagerDrafts[place: slot.place] = (entry.revision ?? "", entry.text)
      case .agent(let id): sideDrafts[place: slot.place] = (sideDrafts[place: slot.place] ?? [:]).merging([id: entry.text]) { $1 }
      case .unsettled(let id): outbox.resume(entry, in: .init(place: slot.place, agent: id))
      case .anchor: anchors[place: slot.place] = entry
      case .pill, .pillAgreed, .pillRoute, .seen: break
      }
    }
    restoringAnchor = anchors[current] != nil
    saveDraft()
    if managerDraft.isEmpty && codingDraft.isEmpty, let kept = takeDraft(at: draftPlace) {
      (managerDraft, codingDraft) = kept
      input.stringValue = toManager ? managerDraft : codingDraft
    }
    if let sideID, sideInput.stringValue.isEmpty { sideInput.stringValue = sideDrafts[current]?[sideID] ?? "" }
    updateComposer()
    arrange()
  }

  /// Another account is signed in.
  func dropDrafts() {
    removedFile = nil
    filesByThread.removeAll()
    anchors.removeAll()
    restoringAnchor = false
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

  func showChat(manager: Bool, worker: Int? = nil, takingKeys: Bool = true) {
    guard !recording && !sending else { return }
    if manager && sideID == "manager" { openSide(nil) }
    restorableEmbedded = nil
    embedded?.hideWarm()
    showCode = false
    saveDraft()
    let typing = input.currentEditor() != nil
    input.abortEditing()
    expandedGroups.removeAll()
    expandedFaults.removeAll()
    openWork.removeAll()
    openCalls.removeAll()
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
    if !takingKeys {
      if typing { window.makeFirstResponder(nil) }
    } else if window.isVisible {
      window.makeFirstResponder(input)
      input.currentEditor()?.selectedRange = NSRange(location: (input.stringValue as NSString).length, length: 0)
    }
  }

  /// Shows the thread that the person chose, also when it was open already and the Manager stood in its place.
  func showChosen(_ route: Destination) {
    layNow()
    if panelCovers { openSide(nil) }
    showChat(manager: !route.codingThread)
  }

  /// Another view of the window may just have given or taken room, and in a narrow pane a side agent covers the thread.
  private func layNow() { root.window?.contentView?.layoutSubtreeIfNeeded() }

  /// The conversation of the open thread is in view, and neither the Manager nor anything else stands in its place.
  var showsThread: Bool { !stage.isHidden && displayedWorker == nil && toManager == (current?.codingThread == false) }

  /// The person asks for the agents. A thread that is in view already stays as it is.
  func leaveForThread() {
    layNow()
    guard !showsThread else { return }
    if let current { showChosen(current) } else { showChat(manager: false) }
  }

  /// A message can be written: somebody is signed in, and nothing is being sent or recorded.
  var canWriteMessage: Bool { !needsAccount && input.isEditable && !input.isHidden }

  /// Brings the message box of the thread into view, not the Manager's. False when it cannot be written in.
  func openMessageBox() -> Bool {
    let manager = current != nil && !coreThread
    if composer.isHidden || toManager != manager { showChat(manager: manager) }
    layNow()
    return !composer.isHidden && canWriteMessage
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
    // Before the first frame the menu knows the model.
    let menu = toManager ? nil : modelPickerSnapshot, button = menu?.button ?? .model
    let known = button.namesModel ? menu : nil
    let name = toManager ? (managerOff ? "" : (settings?["model"] ?? (coreThread ? "" : "inkling-2-mini")))
      : !button.namesModel ? "" : model.isEmpty || button == .standIn ? known?.currentModelID ?? "" : model
    let localMini = name.lowercased() == "inkling-2-mini-ud-q4_k_m"
    let display = localMini ? "Inkling 2 Mini" : WorkspaceType.knownName(name)
    let details = settings?["model"] == name && button != .standIn ? settings : nil
    let speed = details?["speed"] ?? (name == "inkling-2-mini" ? "standard" : "default")
    // The runtime reports the effort it applies; "default" only when it reports none.
    let effort = details?["effective_effort"] ?? details?["effort"] ?? (model.isEmpty || button == .standIn ? known?.currentEffort : nil) ?? "default"
    // Until the runtime reports its mode the chip names none, so it never flips on attach.
    let rawPerm = permission.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    let isAutoAllow = !toManager && rawPerm == "auto_allow"
    let isOff = isOff && !toManager
    let asks = rawPerm == "yolo" ? "manual" : permission
    let policy: String
    if toManager {
      policy = "No tools"
    } else if isAutoAllow {
      policy = "Auto-allow"
    } else if isOff {
      policy = "YOLO"
    } else if !standingApprovals.isEmpty && asks.lowercased() == "manual" {
      policy = StandingApproval.summary(standingApprovals)
    } else {
      policy = asks.capitalized
    }
    let box = toManager ? nil : agentBox
    access.stringValue = box?.words ?? policy
    shield.toolTip = box?.detail ?? ([isOff ? "Approvals off" : "Permissions", policy, isOff ? approvalsOff?.line ?? "" : ""].filter { !$0.isEmpty }.joined(separator: " · ")
      + (toManager ? [] : standingApprovals).map { "\n" + $0.line }.joined())
    access.toolTip = shield.toolTip
    permissionButton.toolTip = shield.toolTip
    permissionButton.setAccessibilityLabel(shield.toolTip)
    let shieldSymbol = box != nil ? "shippingbox" : (isOff || isAutoAllow) ? "bolt.shield.fill" : "shield"
    shield.image = NSImage(systemSymbolName: shieldSymbol, accessibilityDescription: shield.toolTip)
    shield.contentTintColor = box != nil
      ? (box?.runs == true ? WorkspaceType.muted : StateTone.warn.color)
      : isAutoAllow ? StateTone.err.color
      : (isOff || policy.hasPrefix("Auto")) ? .systemOrange
      : WorkspaceType.muted
    plus.toolTip = "Role · " + role
    // Only a Manager that is off is Unavailable; a view whose model has not arrived yet
    // (attach, restore, a thread just opened) is still loading, not unavailable.
    let title: String
    if let words = button.words { title = words }
    else if !display.isEmpty { title = display }
    else if current == nil { title = "Default model" }
    else if managerOff { title = "Unavailable" }
    else { title = link == .opening ? "Model" : "Loading" }
    // An open turn keeps the model it began with; the chosen one answers the next.
    let answering = details?["answering"].map(WorkspaceType.modelName)
    let text = NSMutableAttributedString(string: " " + (answering.map { $0 + " · next " } ?? "") + title, attributes: [
      .font: WorkspaceType.reading(13), .foregroundColor: WorkspaceType.body])
    // An effort nobody reported is not worth a word next to the model.
    if !display.isEmpty && effort != "default" {
      text.append(NSAttributedString(string: " " + effort.capitalized, attributes: [
        .font: NSFont.systemFont(ofSize: 13), .foregroundColor: WorkspaceType.muted]))
    }
    // A subscription spends the person's own allowance, so its name stands beside the model.
    let provider = (model.isEmpty || button == .standIn ? known?.currentProviderID : nil) ?? coreProvider
    let onDevice = !toManager && (provider == "on-device" || (provider == nil && localMini))
    let watching = onDevice && localMini && deviceEnabled == true && button != .standIn
    let wasLocal = localEngine.status != nil
    let onThisTurn = details?["answering"].map { $0 == name } ?? true
    localEngine.watch(model: watching ? name : nil, turn: onThisTurn ? coreTurn : nil)
    if wasLocal != watching { syncAuthIndicators() }
    let engine = localEngine.status
    modelLabel.contentTintColor = engine?.state == .resident ? .systemTeal
      : engine?.state == .loading ? .systemOrange : WorkspaceType.sidebar
    let account = toManager ? nil : onDevice ? "On this Mac" : provider.flatMap(accountLabel)
    if !display.isEmpty, let account, !onDevice, provider != AuthProviderKind.synth.wire {
      text.append(NSAttributedString(string: " · " + account, attributes: [
        .font: NSFont.systemFont(ofSize: 13), .foregroundColor: WorkspaceType.muted]))
    }
    modelLabel.attributedTitle = text
    let fast = ["fast", "ultrafast"].contains(speed)
    let symbol = onDevice ? "desktopcomputer" : fast ? "bolt.fill" : "speedometer"
    modelLabel.image = !button.namesModel ? nil : NSImage(systemSymbolName: symbol,
                               accessibilityDescription: onDevice ? "On this Mac" : speed.capitalized)?
      .withSymbolConfiguration(.init(pointSize: 12, weight: .medium))
    let line = (answering.map { ["Now · " + $0, "Next · " + title] } ?? [title])
    let origin = (account.map { ["Account · " + $0] } ?? []) + (localMini ? [name] : [])
    let residency = engine.map { [$0.detail] } ?? []
    modelLabel.toolTip = (line + origin + residency
                          + (button.namesModel ? ["Speed · " + speed.capitalized, "Effort · " + effort.capitalized] : [])
                          + (policy.isEmpty ? [] : ["Permissions · " + policy])).joined(separator: "\n")
    modelLabel.setAccessibilityLabel(modelLabel.toolTip)
  }

  private func refreshChat() {
    var messages = toManager ? managerEntries : coreEntries
    header.stringValue = recent.first(where: { $0.destination == current })?.displayTitle ?? "New thread"
    if let id = displayedWorker, let worker = workers.first(where: { $0.number == id }) {
      messages = [Message(.user, worker.task), Message(.activity, worker.activity)]
      if let text = worker.answer ?? worker.preview { messages.append(Message(.agent, text)) }
      header.stringValue = worker.name
    } else if toManager && current != nil {
      header.stringValue = "Manager"
    }
    header.toolTip = header.stringValue
    onThreadTitle?(header.stringValue)
    #if SYNTH_NOTEBOOK
    publishEvidence()
    #endif
    if displayedWorker == nil, !(coreThread && toManager) { messages += codexTurns?.messages ?? [] }
    if displayedWorker == nil, !toManager, !optimisticUserMessages.isEmpty {
      let pendingTrimmed = pendingBubble?.text.trimmingCharacters(in: .whitespacesAndNewlines)
      for opt in optimisticUserMessages {
        if let pendingTrimmed, opt.text.trimmingCharacters(in: .whitespacesAndNewlines) == pendingTrimmed { continue }
        messages.append(Message(.user, opt.text, queued: opt.queued))
      }
    }
    messages = Self.withOneSign(messages, sent: pendingBubble, starts: handedOver, asked: approval != nil)
    let role = toManager ? "Manager" : "Core"
    updateModelBar(role)
    input.placeholderString = toManager ? "Message Manager" : (messages.isEmpty ? "Message Core" : "Follow-up")
    input.setAccessibilityLabel("Message " + role)
    if !recording {
      microphone.setAccessibilityLabel("Dictate to " + role)
      microphone.toolTip = "Dictate to " + role
    }
    submit.setAccessibilityLabel("Send to " + role)
    submit.toolTip = "Send to " + role
    line.stringValue = failure ?? (current == nil || toManager ? activeNotebookWorkspace.map { URL(fileURLWithPath: $0).lastPathComponent } ?? "" : "")
    // A lone first token would only flicker above the sign. A reply that is whole always shows.
    messages.removeAll { $0.streaming && $0.text.utf8.count < 5 }
    // Include the snapshot's age in row equality. Appending or clearing a plan can
    // also invalidate a mounted card far above the new messages.
    if let latest = planMenu.revision {
      for index in messages.indices {
        if let plan = messages[index].plan, plan.revision < latest { messages[index].earlierPlan = true }
      }
    }
    inlineViews.take(messages)
    let tailOnly = Self.extendsOnlyLastMessage(from: entries, to: messages)
    let chatUnchanged = entries == messages
    let refused = Message(.activity, Message.signInRequired)
    // The server refused the sign-in: the accounts are read again, and their place says it instead of a line.
    if messages.last == refused, entries.last != refused, !needsAccount { readModels() }
    if needsAccount, messages.last == refused { messages.removeLast() }
    if entries != messages {
      // A bounded transcript can prepend results or drop its oldest rows while a
      // reply is running. Preserve the event currently under the reader's eyes.
      if !tailOnly, !restoringAnchor, !toManager, displayedWorker == nil,
         !scroll.isHiddenOrHasHiddenAncestor, case .message(let index, _, _)? = readingPlace,
         rendered.indices.contains(index), !messages.indices.contains(index) || messages[index] != rendered[index] {
        keepAnchor()
        restoringAnchor = anchors[current] != nil
      }
      missingAnchor = nil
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
    var width: CGFloat, center: CGFloat, height: CGFloat, room: CGFloat, visible: Bool, used: CGFloat
  }
  private var arrangedTray: TrayLayout?

  /// Lays out the tray with the window's last measurements. Returns false when the tray's height changed,
  /// so the caller lays out the whole window.
  private func layoutTrayAlone() -> Bool {
    guard let last = arrangedTray else { return false }
    let used = layoutTasks(width: last.width, center: last.center, height: last.height, room: last.room, visible: last.visible)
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

  /// MESSAGES with one sign of the turn as the last row: what the agent does, that SENT is on its way, or that the
  /// turn STARTS. While the card ASKED the person something, the card is the sign.
  static func withOneSign(_ messages: [Message], sent: Message? = nil, starts: Bool = false, asked: Bool) -> [Message] {
    let live = messages.last(where: \.live)
    let rows = messages.filter { !$0.live } + [sent].compactMap { $0 }
    if let live { return live.waiting && asked ? rows : rows + [live] }
    if sent != nil { return rows + [Message(.activity, "Sending…")] }
    return starts ? rows + [Message(.activity, "Working")] : rows
  }

  static func extendsOnlyLastMessage(from old: [Message], to new: [Message]) -> Bool {
    // The sign of the turn stands below the reply that grows.
    if let sign = new.last, sign.live, old.last == sign {
      return extendsOnlyLastMessage(from: old.dropLast(), to: new.dropLast())
    }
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
      .font: NSFont.monospacedSystemFont(ofSize: compact ? 12 : codeSize, weight: .regular),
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
    guard text.count >= 3, text.hasPrefix("|"), text.hasSuffix("|") else { return nil }
    let inner = text.dropFirst().dropLast()
    var cells = [String]()
    var current = ""
    var inCode = false
    var escaped = false
    for ch in inner {
      if escaped {
        current.append(ch)
        escaped = false
      } else if ch == "\\" && !inCode {
        escaped = true
      } else if ch == "`" {
        inCode.toggle()
        current.append(ch)
      } else if ch == "|" && !inCode {
        cells.append(current.trimmingCharacters(in: .whitespaces))
        current = ""
      } else {
        current.append(ch)
      }
    }
    if escaped { current.append("\\") }
    cells.append(current.trimmingCharacters(in: .whitespaces))
    guard (2...8).contains(cells.count) else { return nil }
    return cells
  }

  private static func tableRule(_ rule: [String], columns: Int) -> Bool {
    rule.count == columns && rule.allSatisfy { cell in
      let dashes = cell.trimmingCharacters(in: CharacterSet(charactersIn: ":"))
      return dashes.count >= 2 && dashes.allSatisfy { $0 == "-" }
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
    let words = FormulaReader.shared.words(prose.joined(separator: "\n"), \.plain)
    let body = ConversationCard.replyText(words, compact: true).string
    return String(body.split(whereSeparator: { $0.isWhitespace }).joined(separator: " ").prefix(320))
  }

  private func layoutTable(_ rows: [[String]], formulas: FormulaText, in transcript: WorkspaceCanvas, x: CGFloat,
                           y: CGFloat, width: CGFloat) -> CGFloat {
    let compact = transcript === sideTranscript
    let fontSize: CGFloat = compact ? 12 : codeSize
    let figures = rows[0].indices.map { col in col > 0 && rows.dropFirst().allSatisfy { ConversationTable.isFigure($0[col]) } }
    let cells = rows.enumerated().map { index, row in
      row.enumerated().map { col, text in
        let isHeader = index == 0
        let inkColor = isHeader ? WorkspaceType.body : WorkspaceType.body
        let content = NSMutableAttributedString(attributedString: ConversationCard.replyText(
          text, compact: compact, workspace: current?.workspace ?? "", formulas: formulas,
          ink: inkColor, formulaSize: fontSize))
        let baseFont: NSFont = isHeader ? .systemFont(ofSize: fontSize, weight: .semibold)
          : .monospacedDigitSystemFont(ofSize: fontSize, weight: WorkspaceType.readingWeight)
        let style = NSMutableParagraphStyle()
        style.alignment = figures[col] ? .right : .left
        style.lineBreakMode = .byWordWrapping
        let fullRange = NSRange(location: 0, length: content.length)
        content.addAttributes([.foregroundColor: inkColor, .paragraphStyle: style], range: fullRange)
        // Adjust font size/header weight without wiping inline monospace/bold/italic traits.
        content.enumerateAttribute(.font, in: fullRange) { value, range, _ in
          guard let existing = value as? NSFont else {
            content.addAttribute(.font, value: baseFont, range: range)
            return
          }
          let traits = existing.fontDescriptor.symbolicTraits
          if traits.contains(.monoSpace) {
            content.addAttribute(.font, value: NSFont.monospacedSystemFont(ofSize: max(11, fontSize - 1), weight: isHeader ? .medium : .regular), range: range)
          } else if isHeader || traits.contains(.bold) {
            var f = NSFont.systemFont(ofSize: fontSize, weight: .semibold)
            if traits.contains(.italic) { f = NSFontManager.shared.convert(f, toHaveTrait: .italicFontMask) }
            content.addAttribute(.font, value: f, range: range)
          } else if traits.contains(.italic) {
            content.addAttribute(.font, value: NSFontManager.shared.convert(baseFont, toHaveTrait: .italicFontMask), range: range)
          } else {
            content.addAttribute(.font, value: baseFont, range: range)
          }
        }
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

  private var proseSize: CGFloat = 14
  private var codeSize: CGFloat = 13
  private var readingLeading: Int?
  private var wideTables = false

  #if SYNTH_NOTEBOOK
  func applyReadingStyle(_ value: NotebookAppearance) {
    guard unifiedHosted, value.valid else { return }
    let colors = value.palette
    let paper = NSColor(name: nil) { appearance in
      colors.paper(appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua)
    }
    let rail = NSColor(name: nil) { appearance in
      colors.rail(appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua)
    }
    for canvas in [root, bar, stage, menu, sidebarBack] {
      canvas.fill = canvas === menu || canvas === sidebarBack ? rail : paper
      canvas.needsDisplay = true
    }
    conversationHead.ground = paper
    conversationFoot.ground = paper
    let reading = value.reading
    guard proseSize != CGFloat(reading.prose) || codeSize != CGFloat(reading.code)
      || readingLeading != reading.leading || wideTables != reading.wideTables else { return }
    keepAnchor()
    restoringAnchor = anchors[current] != nil
    proseSize = CGFloat(reading.prose)
    codeSize = CGFloat(reading.code)
    readingLeading = reading.leading
    wideTables = reading.wideTables
    displayedWidth = 0
    checkpoints = []
    layNow()
  }
  #endif

  private func layoutReply(_ source: String, arriving: Bool, after earlier: [FormulaDefinition], in transcript: WorkspaceCanvas, x: CGFloat, y: CGFloat, width: CGFloat) -> CGFloat {
    let compact = transcript === sideTranscript
    let read = FormulaReader.shared.read(source, arriving: arriving, after: earlier)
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
          body, compact: compact, workspace: current?.workspace ?? "", formulas: read,
          formulaSize: compact ? 14 : proseSize, proseSize: compact ? 14 : proseSize, leading: readingLeading)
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
        let copy = Button.copying("Copy code", icon: true) { [weak labelView] in labelView?.copy(body) ?? false }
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
          let margin = !compact && wideTables ? min(x, 31) : x
          top = layoutTable(rows, formulas: read, in: transcript, x: margin, y: top, width: width + 2 * (x - margin))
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
    let macros = macros(side: side)
    macros.follow(entries.map(\.defining), .shared)
    let arriving = arrivingReply(entries, side: side)
    let kept = side || checkpointWidth != width ? 0 : zip(rendered, entries).prefix(while: { $0 == $1 }).count
    let formulas = entries.indices.dropFirst(max(0, kept - 1)).flatMap { index in
      [.agent, .notice, .handoff].contains(entries[index].role) ? FormulaReader.shared.read(entries[index].text, arriving: index == arriving, after: macros.before(index)).formulas : []
    }
    return FormulaPictures.shared.ready(formulas, for: side ? .side : .conversation) { [weak self] in
      guard let self else { return }
      if side { sideWidth = 0; renderSide() } else { displayedWidth = 0; layoutMessages(); updateJump() }
    }
  }

  private let conversationMacros = FormulaDefinitions()
  private let sideMacros = FormulaDefinitions()
  private func macros(side: Bool) -> FormulaDefinitions { side ? sideMacros : conversationMacros }

  /// Reads every formula again, after the macros of the project changed.
  func redrawFormulas() {
    displayedWidth = 0
    checkpoints = []
    layoutMessages()
    sideWidth = 0
    renderSide()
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
  /// Heights survive scrolling. Only the visible groups and a half-page on each side
  /// keep their AppKit views, plus a group with a focused field or selection.
  private struct Checkpoint {
    let index: Int
    let end: Int
    var y: CGFloat
    let height: CGFloat
    var canvas: WorkspaceCanvas?
    var bottom: CGFloat { y + height }
  }
  private var checkpoints = [Checkpoint]()
  private var checkpointWidth: CGFloat = 0
  private var placingGroups = false

  private func needsCanvas(_ group: Checkpoint, visible: NSRect) -> Bool {
    if rendered.count <= 32 || visible.height == 0 { return true }
    return group.bottom >= visible.minY - visible.height / 2 && group.y <= visible.maxY + visible.height / 2
  }

  /// Only the viewport and its two short margins need live AppKit views. Resolve
  /// estimates in batches, so a page of newly read text moves the reader only once.
  private func materializeVisibleGroups() {
    guard !placingGroups, !checkpoints.isEmpty, displayedWidth == checkpointWidth, !scroll.isHidden else { return }
    placingGroups = true
    defer { placingGroups = false }
    let focus = scroll.window?.firstResponder as? NSView
    let arriving = arrivingReply(rendered, side: false)
    // Each additional pass mounts at least one previously unmeasured group.
    // Wait until the page is complete before unmounting its neighbors.
    for _ in 0...checkpoints.count {
      let visible = scroll.contentView.bounds
      let prompt = corePrompt
      var changed = [Int: Checkpoint]()
      for slot in checkpoints.indices {
        let saved = checkpoints[slot]
        guard saved.canvas == nil, needsCanvas(saved, visible: visible) else { continue }
        let placed = measureGroup(at: saved.index, top: saved.y, previous: rendered, arriving: arriving)
        precondition(placed.end == saved.end)
        if placed.height == saved.height { checkpoints[slot] = placed }
        else { changed[slot] = placed }
      }
      corePrompt = prompt
      if changed.isEmpty { break }
      applyMeasurements(changed, followEnd: visible.minY > 0 && atLatest)
    }
    let visible = scroll.contentView.bounds
    var following: NSView?
    for slot in checkpoints.indices.reversed() {
      let saved = checkpoints[slot]
      guard let canvas = saved.canvas else { continue }
      if !needsCanvas(saved, visible: visible), focus?.isDescendant(of: canvas) != true {
        canvas.removeFromSuperview()
        checkpoints[slot].canvas = nil
      } else {
        if canvas.superview !== transcript {
          // A replacement at the end belongs after the retained prefix, including in reading order.
          if let following { transcript.addSubview(canvas, positioned: .below, relativeTo: following) }
          else { transcript.addSubview(canvas) }
        }
        following = canvas
      }
    }
    // A disclosure can add or remove a non-overlay scroller. Mount its replacement
    // before the next layout remeasures the transcript at the new width.
    if checkpointWidth != scroll.contentSize.width { root.needsLayout = true }
  }

  /// Deferring the ordinary prose in old turns also avoids allocating a temporary
  /// NSTextField for each paragraph on every resize. The newest prompt, active turn
  /// and cards are measured exactly to preserve the initial scroll destination.
  private func estimateProse(at index: Int, top: CGFloat, before: Int) -> Checkpoint? {
    guard rendered.count > 32, index < before else { return nil }
    let entry = rendered[index]
    guard entry.role == .user || entry.role == .agent,
          entry.plan == nil, entry.end == nil, entry.panel == nil, entry.box == nil, entry.work == nil,
          !entry.live, entry.results.isEmpty, entry.inline.isEmpty, !entry.text.isEmpty else { return nil }
    let mine = entry.role == .user
    let width = min(748, checkpointWidth - 62)
    let columns = max(1, Int((mine ? width * 0.82 - 30 : width) / 7.5))
    let lines = entry.text.utf8.split(separator: 10, omittingEmptySubsequences: false)
      .reduce(0) { $0 + max(1, ($1.count + columns - 1) / columns) }
    let textHeight = 21 + 21 * CGFloat(max(0, lines - 1))
    // Reserve the space below a reply for its copy button or full-reply action.
    // Repeatedly omitting it makes the scrollbar drift as older turns come into view.
    let footer: CGFloat = entry.streaming ? 25 : entry.reply == nil ? 39 : 45
    let extra: CGFloat = mine ? 44 : footer + (entry.model == nil ? 0 : 20)
    return Checkpoint(index: index, end: index + 1, y: top, height: textHeight + extra)
  }

  /// Adjust all later origins together. Anchor the first visible row, including a
  /// disclosure the reader just pressed. Let AppKit clamp a shorter last page.
  private func applyMeasurements(_ changed: [Int: Checkpoint], followEnd: Bool = false) {
    guard let first = changed.keys.min() else { return }
    let oldTop = scroll.contentView.bounds.minY
    var scrollShift: CGFloat = 0, promptShift: CGFloat = 0, shift: CGFloat = 0
    for slot in first..<checkpoints.count {
      let saved = checkpoints[slot]
      if let replacement = changed[slot] {
        saved.canvas?.removeFromSuperview()
        checkpoints[slot] = replacement
      }
      let delta = checkpoints[slot].height - saved.height
      checkpoints[slot].y = saved.y + shift
      checkpoints[slot].canvas?.setFrameOrigin(NSPoint(x: 0, y: saved.y + shift))
      if oldTop >= saved.bottom { scrollShift += delta }
      if corePrompt.minY >= saved.bottom { promptShift += delta }
      shift += delta
    }
    corePrompt.origin.y += promptShift
    guard shift != 0 || scrollShift != 0 else { return }
    transcript.frame.size.height = max(0, transcript.frame.height + shift)
    let bottom = max(0, transcript.frame.height - scroll.contentSize.height)
    let target = followEnd ? bottom : min(bottom, max(0, oldTop + scrollShift))
    scroll.contentView.scroll(to: NSPoint(x: 0, y: target))
    scroll.reflectScrolledClipView(scroll.contentView)
  }

  private func measureGroup(at index: Int, top: CGFloat, previous: [Message], arriving: Int?) -> Checkpoint {
    let canvas = WorkspaceCanvas()
    let pane = checkpointWidth
    let measure = min(748, pane - 62)
    var end = index
    var height: CGFloat = 0
    layoutGroup(in: canvas, side: false, entries: rendered, previous: previous, arriving: arriving,
                measure: measure, x: floor((pane - measure) / 2), top: top, index: &end, y: &height)
    precondition(end > index && end <= rendered.count && height.isFinite && height >= 0)
    canvas.frame = NSRect(x: 0, y: top, width: pane, height: height)
    // AppKit coalesces adjacent static text in the accessibility tree.
    // Keep the speaker boundary even for an unadorned answer and the next input.
    let role = rendered[index].role
    let prose = role == .user || role == .agent
    canvas.setAccessibilityElement(prose)
    if prose {
      canvas.setAccessibilityRole(.group)
      canvas.setAccessibilityLabel(rendered[index].delivery?.title ?? (role == .user ? "Prompt" : "Core reply"))
      canvas.setAccessibilityIdentifier("transcript." + role.rawValue + "." + String(index))
    }
    return Checkpoint(index: index, end: end, y: top, height: height, canvas: canvas)
  }

  /// A disclosure changes one height. Move the already measured suffix by the difference
  /// without making another view for any of its paragraphs. Keep the clicked line still.
  private func relayoutGroup(at start: Int) {
    guard !placingGroups, rendered == entries, displayedWidth == checkpointWidth,
          let slot = checkpoints.firstIndex(where: { $0.index == start }) else {
      checkpoints = []
      displayedWidth = 0
      layoutMessages()
      return
    }
    placingGroups = true
    let old = checkpoints[slot], prompt = corePrompt
    let placed = measureGroup(at: start, top: old.y, previous: rendered, arriving: arrivingReply(rendered, side: false))
    if start != rendered.lastIndex(where: { $0.role == .user }) { corePrompt = prompt }
    guard old.end == placed.end else {
      placingGroups = false
      checkpoints = []
      displayedWidth = 0
      layoutMessages()
      return
    }
    applyMeasurements([slot: placed])
    placingGroups = false
    updateJump()
  }

  private func resumePoint(width: CGFloat) -> (index: Int, y: CGFloat)? {
    guard checkpointWidth == width else { return nil }
    let changed = zip(rendered, entries).prefix(while: { $0 == $1 }).count
    // A comparison is a standalone group. Backing up into it on the next
    // command removes the View pairs anchor while someone is reading it.
    if changed > 0, rendered[changed - 1].comparison != nil,
       let card = checkpoints.last(where: { $0.index == changed - 1 }), card.end == changed {
      return (changed, card.bottom)
    }
    // An activity row can join the group before it, and that group may lose its last-row spinner.
    let standalone = changed < min(rendered.count, entries.count)
      && rendered[changed].role != .activity && entries[changed].role != .activity
    let from = standalone ? changed : changed - 1
    guard from >= 0, let item = checkpoints.last(where: { $0.index <= from }) else { return nil }
    return (item.index, item.y)
  }

  // Keep the start of a short prompt visible. Reserve half the viewport for the
  // reply when the prompt alone would otherwise push it out of view.
  static func turnAnchor(prompt: NSRect, viewport: CGFloat) -> CGFloat {
    max(0, prompt.minY - 16, prompt.maxY - viewport / 2)
  }

  /// Who wrote MESSAGE. An alert or a tool's output has words of the app, so no agent is named for it.
  private func source(of message: Message, side: Bool) -> ReplySource? {
    guard let current, message.role != .user else { return nil }
    let own = side ? openNode?.name : "Synth Code · " + WorkspaceType.knownName(message.model ?? model)
    return ReplySource(agent: message.role == .agent ? own : nil, conversation: current, message: message.text)
  }

  private static func name(_ source: ReplySource?, in views: some Sequence<NSView>) {
    for view in views {
      (view as? ReplyField)?.source = source
      name(source, in: view.subviews)
    }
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
    if side {
      transcript.subviews.forEach { $0.removeFromSuperview() }
      while index < entries.count {
        layoutGroup(in: transcript, side: true, entries: entries, previous: previous, arriving: arriving,
                    measure: measure, x: x, top: 0, index: &index, y: &y)
      }
    } else {
      placingGroups = true
      if let resume = resumePoint(width: width) {
        y = resume.y
        index = resume.index
        while let last = checkpoints.last, last.index >= resume.index {
          checkpoints.removeLast().canvas?.removeFromSuperview()
        }
      } else {
        transcript.subviews.forEach { $0.removeFromSuperview() }
        checkpoints = []
      }
      rendered = entries
      checkpointWidth = width
      let visible = scroll.contentView.bounds
      let before = min(entries.count - 12, entries.lastIndex(where: { $0.role == .user }) ?? entries.count)
      while index < entries.count {
        if let estimate = estimateProse(at: index, top: y, before: before) {
          checkpoints.append(estimate)
          index = estimate.end
          y = estimate.bottom
          continue
        }
        var group = autoreleasepool { measureGroup(at: index, top: y, previous: previous, arriving: arriving) }
        if !needsCanvas(group, visible: visible) { group.canvas = nil }
        checkpoints.append(group)
        index = group.end
        y = group.bottom
      }
    }
    // A completed reply ends with a control, followed by only 12 points of padding.
    if let last = entries.last, last.role == .agent {
      let inset: CGFloat = side || last.streaming || arriving != nil ? 22 : 8
      y = max(0, y - inset)
    }
    transcript.frame = NSRect(x: 0, y: 0, width: width, height: y)
    // Follow a new turn until its prompt reaches the top. Leave the answer readable.
    let bottom = max(0, y - scroll.contentSize.height)
    let turnStart = Self.turnAnchor(prompt: side ? sidePrompt : corePrompt, viewport: scroll.contentSize.height)
    let newPrompt = entries.count > previous.count && entries.dropFirst(previous.count).contains { $0.role == .user }
    if following || previous.isEmpty || (newPrompt && side) {
      let anchor = entries.contains { $0.role == .user } ? turnStart : bottom
      let target = bottom - anchor <= 12 ? bottom : anchor
      scroll.contentView.scroll(to: NSPoint(x: 0, y: min(bottom, target)))
    }
    scroll.reflectScrolledClipView(scroll.contentView)
    if !side {
      placingGroups = false
      materializeVisibleGroups()
    }
    if previous.isEmpty && !entries.isEmpty { appear(scroll) }
  }

  private func layoutGroup(in transcript: WorkspaceCanvas, side: Bool, entries: [Message], previous: [Message],
                           arriving: Int?, measure: CGFloat, x: CGFloat, top: CGFloat, index: inout Int, y: inout CGFloat) {
    let entry = entries[index]
    let start = index
    index += 1
    let end = entry.end
    if !side, entry.earlierOmitted {
      let earlier = WorkspaceRow("Find earlier messages", icon: "clock.arrow.circlepath", selected: false, detail: nil) { [weak self] in
        self?.findInConversation()
      }
      earlier.setAccessibilityIdentifier("thread.earlier")
      earlier.styleActivity()
      earlier.frame = NSRect(x: x - 7, y: y, width: min(measure, 220), height: 32)
      transcript.addSubview(earlier)
      y = earlier.frame.maxY + 12
    }
    if entry.checkpointThrough != nil {
      let marker = CheckpointLine(entry.text, width: measure)
      marker.setFrameOrigin(NSPoint(x: x, y: y))
      transcript.addSubview(marker)
      y = marker.frame.maxY + 14
      return
    }
    if !side, let result = entry.comparison {
      let expanded = openComparisons.contains(result.job)
      var inspect: ResearchPairList.Read?
      var addPair: ResearchPairList.Add?
      if let seq = entry.comparisonSequence, seq > 0, let read = readComparisonPairs, let owner = current {
        addPair = { [weak self] text in
          self?.addPairQuote(text, result: result, seq: seq, session: owner) ?? .refused(.unavailable)
        }
        inspect = { [weak self] in
          guard let self, self.current == owner, self.canReviewResults else { throw Refusal("thread_changed") }
          let response = try await read(seq, result)
          guard self.current == owner, self.canReviewResults else { throw Refusal("thread_changed") }
          return response
        }
      }
      var build: (() -> Void)?
      #if SYNTH_NOTEBOOK
        if let source = EvidenceSource(entry), source.valid, let owner = current, let onBuildExplorer,
           DraftKeeper.isAllowed {
          build = { [weak self] in
            guard let self, self.current == owner, self.canReviewResults,
                  self.coreEntries.contains(where: { EvidenceSource($0) == source }) else { return }
            onBuildExplorer(owner, source)
          }
        }
      #endif
      let card = ResearchComparisonCard(result, width: measure, expanded: expanded, earlier: entry.earlierResult,
                                        session: current, inspect: inspect, add: addPair, build: build) { [weak self] in
        guard let self else { return }
        if expanded { self.openComparisons.remove(result.job) } else { self.openComparisons.insert(result.job) }
        self.relayoutGroup(at: start)
      }
      card.setFrameOrigin(NSPoint(x: x, y: y))
      transcript.addSubview(card)
      y = card.frame.maxY + 16
      return
    }
    if !side, let plan = entry.plan {
      let anchor = entry.planAnchor ?? plan.revision
      let latest = planMenu.plan?.revision == plan.revision
      let expanded = planDisclosures[anchor] ?? (latest && !plan.settled && !plan.steps.isEmpty)
      let followsGoal = start > 0 && entries[start - 1].pinnedGoalRevision != nil &&
        plan.pinned && plan.goal == entries[start - 1].text
      let card = RunPlanCard(plan, width: measure, expanded: expanded, earlier: entry.earlierPlan,
                             followsGoal: followsGoal) { [weak self] in
        guard let self else { return }
        self.planDisclosures[anchor] = !expanded
        self.relayoutGroup(at: start)
      }
      card.setFrameOrigin(NSPoint(x: x, y: y))
      transcript.addSubview(card)
      y = card.frame.maxY + 16
      return
    }
    // The step of these views is older than the steps that the thread still holds.
    if entry.text.isEmpty && !(entry.inline.isEmpty && entry.results.isEmpty) {
      y = inlineViews(under: [entry], in: transcript, x: x, y: y, width: measure)
      return
    }
    // The end of a turn stands on its own row, so a group of steps never folds its cause away.
    if let panel = entry.panel {
      let row = WorkspaceRow(entry.text, icon: "macwindow", selected: false, detail: nil) { [weak self] in
        self?.showPanel(panel)
      }
      row.styleActivity()
      row.isEnabled = chips.contains { $0.panelId == panel }
      row.frame = NSRect(x: x - 7, y: y, width: measure, height: 27)
      transcript.addSubview(row)
      y += 31
      return
    }
    if let place = entry.box {
      let card = automationCards.card(place, name: entry.text, width: measure)
      card.setFrameOrigin(NSPoint(x: x, y: y))
      transcript.addSubview(card)
      y = card.frame.maxY + AutomationCardView.gap
      return
    }
    if entry.live || index == entries.count && entry.role == .activity && ["Sending…", "Working"].contains(entry.text) {
      let sign = turnSign(entry, in: entries, before: start, side: side, width: measure)
      sign.setFrameOrigin(NSPoint(x: x, y: y))
      transcript.addSubview(sign)
      if !entry.thought.isEmpty {
        let words = label(entry.thought, secondary: true)
        words.font = WorkspaceType.reading(12)
        words.lineBreakMode = .byTruncatingHead
        words.setAccessibilityLabel("Thinking")
        words.frame = NSRect(x: x + 24, y: y + TurnSign.height + 2, width: max(0, measure - 24), height: 17)
        transcript.addSubview(words)
        y += 19
      }
      y = inlineViews(under: [entry], in: transcript, x: x, y: y + TurnSign.height + 14, width: measure)
      return
    }
    if let work = entry.work, let group = entry.step?.group {
      while index < entries.count && entries[index].step?.group == group && entries[index].work == nil { index += 1 }
      let view = workGroup(work, entries[start..<index], group: group, width: measure, side: side)
      view.setFrameOrigin(NSPoint(x: x - WorkLine.overhang, y: y))
      transcript.addSubview(view)
      let runs = index < entries.count && entries[index].live
      y = inlineViews(under: entries[start..<index], in: transcript, x: x, y: view.frame.maxY + (runs ? 4 : 16), width: measure, folded: !openWork.contains(group))
      return
    }
    if entry.role == .activity && entry.plan == nil && entry.comparison == nil && end == nil && !entry.live {
      while index < entries.count && entries[index].role == .activity && entries[index].end == nil &&
               entries[index].plan == nil && entries[index].comparison == nil && entries[index].checkpointThrough == nil &&
               entries[index].panel == nil && entries[index].box == nil && !entries[index].live && entries[index].work == nil &&
               entries[index].inline.isEmpty && entries[index].results.isEmpty &&
        entries[index - 1].detail == nil && entries[index].detail == nil { index += 1 }
      if !side && index - start > 1 {
        let expanded = expandedGroups.contains(start)
        let title = "\(index - start) steps  ·  " + entries[index - 1].text
        let disclosure = WorkspaceRow(title, icon: expanded ? "chevron.down" : "chevron.right",
                                      selected: false, detail: nil) { [weak self] in
          guard let self else { return }
          if expanded { self.expandedGroups.remove(start) } else { self.expandedGroups.insert(start) }
          self.relayoutGroup(at: start)
        }
        disclosure.styleActivity()
        disclosure.setAccessibilityIdentifier("transcript.steps.\(start)")
        disclosure.setAccessibilityExpanded(expanded)
        disclosure.frame = NSRect(x: x - 7, y: y, width: measure, height: 33)
        transcript.addSubview(disclosure)
        y += 41
        if !expanded { return }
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
    let canFold = mine && !side && entry.sent == nil && !entry.queued && measure >= 244
    let peer = canFold ? entry.delivery : nil
    let quote = canFold && peer == nil ? NotebookExcerpt(textValue) : nil
    let showQuote = (quote != nil || peer != nil) && openQuotes[start] == entry.text
    if let peer, !showQuote { textValue = peer.body }
    if let quote, !showQuote { textValue = quote.prompt }
    let quiet = entry.role == .activity || entry.role == .handoff || entry.role == .notice
    if entry.role == .agent {
      let turnHasWorkSpeed = entries[..<start].reversed()
        .prefix(while: { $0.role != .user && $0.role != .agent })
        .contains { TurnWork.Speed.shared($0.work?.speed ?? []) != nil }
      let speed = turnHasWorkSpeed ? nil : TurnWork.Speed.shared(entry.speed)
      let modelName = entry.model.map(WorkspaceType.knownName).flatMap { $0.isEmpty ? nil : $0 }
      let about = modelName.map { [$0, speed?.rate].compactMap { $0 } } ?? []
      if !about.isEmpty {
        let tag = label(about.joined(separator: " · "), secondary: true)
        tag.toolTip = speed.flatMap { $0.note.isEmpty ? nil : $0.note }
        tag.font = .systemFont(ofSize: 11)
        tag.textColor = WorkspaceType.muted
        tag.frame = NSRect(x: x, y: y, width: measure, height: 16)
        transcript.addSubview(tag)
        y += 20
      }
      let views = transcript.subviews.count
      #if SYNTH_NOTEBOOK
      if !side, let request = entry.localModel, onLocalModel != nil { textValue = request.words }
      #endif
      y = layoutReply(textValue, arriving: start == arriving, after: macros(side: side).before(start), in: transcript, x: x, y: y, width: measure)
      let author = source(of: entry, side: side)
      Self.name(author, in: transcript.subviews[views...])
      if !side, !entry.streaming, start != arriving, !textValue.isEmpty, transcript.subviews.count > views {
        let bottom = transcript.subviews[views...].map { $0.frame.maxY }.max() ?? y
        let control: NSView
        if let address = entry.reply {
          let more = WorkspaceRow("Read full reply", icon: "text.alignleft", selected: false, detail: nil) { [weak self] in
            guard let author, self?.current == author.conversation else { return }
            self?.openReader(reply: address, author: author)
          }
          more.setAccessibilityIdentifier("reply.open")
          more.styleActivity()
          more.frame = NSRect(x: x - 7, y: bottom + 3, width: min(measure, 154), height: 30)
          control = more
        } else {
          let copy = Button.copying("Copy reply", icon: true) { [textValue] in
            ReplyField.copy(textValue, source: author)
          }
          copy.setAccessibilityIdentifier("reply.copy")
          copy.frame = NSRect(x: x - 5, y: bottom + 2, width: 28, height: 25)
          control = copy
        }
        transcript.addSubview(control)
        y = control.frame.maxY + 12
        #if SYNTH_NOTEBOOK
        if let request = entry.localModel, let thread = current, let onLocalModel {
          let row = WorkspaceRow(request.title, icon: "chart.xyaxis.line", selected: false, detail: "Local") {
            [weak self] in
            guard self?.hasLocalModel(request, for: thread, latest: false) == true else { return }
            onLocalModel(thread, request, false)
          }
          row.setAccessibilityIdentifier("research.local.view")
          row.setAccessibilityLabel(request.title + " · Local")
          row.frame = NSRect(x: x, y: y, width: min(measure, 340), height: 36)
          transcript.addSubview(row)
          y = row.frame.maxY + 12
        }
        #endif
      }
      return
    }
    let waiting = quiet && (textValue == "Sending…" || textValue == "Working")
    // An agent's alert or request may hold formulas. What the person wrote and what a tool did stay as they are.
    let read = entry.role == .notice || entry.role == .handoff ? FormulaReader.shared.read(textValue, after: macros(side: side).before(start)) : .plain(textValue)
    let text = ReplyField(wrappingLabelWithString: textValue == "Sending…" ? "Sending" : read.lines(standing: \.display).joined(separator: "\n"))
    text.source = source(of: entry, side: side)
    if let detail = entry.detail {
      text.toolTip = detail
      text.setAccessibilityHelp(detail)
    }
    let style = NSMutableParagraphStyle()
    if !quiet, !side, let readingLeading {
      style.lineSpacing = max(0, proseSize * (CGFloat(readingLeading) / 100 - 1.2))
    } else { style.lineSpacing = quiet ? 2 : 4 }
    text.attributedStringValue = NSAttributedString(string: text.stringValue, attributes: [
      .font: WorkspaceType.reading(quiet ? 13 : side ? 14 : proseSize), .kern: 0.1, .paragraphStyle: style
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
    let rowWidth = max(1, measure - (quiet ? 24 : 0))
    let below = offersEdit && rowWidth < editWidth + 12 + 160
    let limit = mine ? measure * (side ? 0.94 : 0.82) - 30 : rowWidth - (offersEdit && !below ? editWidth + 12 : 0)
    let size = text.cell!.cellSize(forBounds: NSRect(x: 0, y: 0, width: limit, height: 100000))
    let pinned = !side && mine && entry.pinnedGoalRevision != nil && quote == nil && peer == nil && limit >= 70
    let w = quote == nil && peer == nil ? min(limit, max(pinned ? 58 : 0, ceil(size.width) + 3)) : limit
    let h = textValue.isEmpty && quote != nil ? 0 : ceil(size.height) + 4
    if mine {
      let bubble = WorkspaceCanvas()
      bubble.wantsLayer = true
      bubble.layer?.cornerRadius = 20
      bubble.fill = peer == nil && !pinned ? WorkspaceType.questionBubble : StateTone.accent.color.withAlphaComponent(0.068)
      var extra: CGFloat = 0
      if pinned, let revision = entry.pinnedGoalRevision {
        let flag = NSImageView(frame: NSRect(x: 16, y: 11, width: 13, height: 14))
        flag.image = NSImage(systemSymbolName: "flag.fill", accessibilityDescription: nil)
        flag.contentTintColor = StateTone.accent.color
        flag.setAccessibilityElement(false)
        let heading = label("Goal")
        heading.setAccessibilityIdentifier("transcript.goal.\(revision)")
        heading.font = .systemFont(ofSize: 12, weight: .semibold)
        heading.textColor = StateTone.accent.color
        heading.frame = NSRect(x: 32, y: 10, width: w - 18, height: 17)
        bubble.addSubview(flag)
        bubble.addSubview(heading)
        extra = 20
      } else if quote != nil || peer != nil {
        let toggle: () -> Void = { [weak self] in
          guard let self, self.rendered.indices.contains(start), self.rendered[start] == entry else { return }
          self.openQuotes[start] = showQuote ? nil : entry.text
          self.relayoutGroup(at: start)
        }
        if let peer {
          let peers = knownThreadLinkPeers()
          let title = peers.first(where: { $0.run == peer.source })?.title
          let unique = title.flatMap { name in
            !name.isEmpty && peers.filter { $0.title == name }.count == 1 ? name : nil
          }
          let source = showQuote ? "Delivered · seq \(peer.sequence)" : unique ?? peer.source
          let bar = QuoteSourceBar(peer.title, source: source, detail: peer.receipt, id: "peer", tone: .accent,
                                   width: w, expanded: showQuote, toggle: toggle)
          bar.setFrameOrigin(NSPoint(x: 14, y: 7))
          bubble.addSubview(bar)
          extra = bar.bounds.height
        } else if let quote {
          let card = NotebookExcerptView(quote, width: w, expanded: showQuote, toggle: toggle)
          card.setFrameOrigin(NSPoint(x: 14, y: 9 + (showQuote || h == 0 ? 0 : h + 5)))
          bubble.addSubview(card)
          extra = card.bounds.height + (h == 0 ? 0 : 5)
        }
      }
      bubble.frame = NSRect(x: x + measure - w - 29, y: y, width: w + 29, height: h + extra + 18)
      text.frame = NSRect(x: 14, y: 11 + (pinned || showQuote || peer != nil ? extra : 0), width: w, height: h)
      if side { sidePrompt = bubble.frame } else { corePrompt = bubble.frame.offsetBy(dx: 0, dy: top) }
      if h > 0 { bubble.addSubview(text) }
      transcript.addSubview(bubble)
      if index > previous.count, !previous.isEmpty, previous == Array(entries.prefix(previous.count)) {
        appear(bubble)
      }
      y += h + extra + (side ? 40 : 44)
      if let sent = entry.sent {
        let word = label(sent.label, secondary: true)
        word.font = .systemFont(ofSize: 12)
        word.textColor = sent.status.tone.color
        word.alignment = .right
        word.frame = NSRect(x: x, y: bubble.frame.maxY + 4, width: measure - 4, height: 17)
        transcript.addSubview(word)
        y += 14
      } else if entry.queued {
        let word = label("Queued · after current turn", secondary: true)
        word.font = .systemFont(ofSize: 11.5)
        word.textColor = WorkspaceType.muted
        word.alignment = .right
        word.frame = NSRect(x: x, y: bubble.frame.maxY + 4, width: measure - 4, height: 16)
        transcript.addSubview(word)
        y += 14
      }
    } else {
      if quiet {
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
      if offersEdit {
        // Let the ending carry its action through scrolling, eviction and changes of height above it.
        restore.frame = NSRect(x: text.frame.minX + (below ? 0 : w + 12), y: below ? y + h + 2 : max(0, y - 3),
                               width: min(editWidth, rowWidth), height: 24)
        transcript.addSubview(restore)
        if below { y += 26 }
      }
      y += h + (quiet ? 14 : 26)
      if fault != nil {
        let indentX = x + (quiet ? 24 : 0)
        let detailLimit = max(120, measure - (quiet ? 24 : 0))
        if let meta = entry.faultMeta, !meta.isEmpty {
          let metaField = ReplyField(wrappingLabelWithString: meta)
          metaField.font = .monospacedDigitSystemFont(ofSize: 11.5, weight: .regular)
          metaField.textColor = WorkspaceType.muted
          metaField.isSelectable = true
          metaField.lineBreakMode = .byWordWrapping
          let metaSize = metaField.cell!.cellSize(forBounds: NSRect(x: 0, y: 0, width: detailLimit, height: 1000))
          let mh = ceil(metaSize.height) + 2
          metaField.frame = NSRect(x: indentX, y: y - 10, width: detailLimit, height: mh)
          transcript.addSubview(metaField)
          y += mh - 4
        }
        if let detailText = entry.detail, !detailText.isEmpty {
          let faultOpen = expandedFaults.contains(start)
          let toggle = WorkspaceRow("Details", icon: faultOpen ? "chevron.down" : "chevron.right",
                                    selected: false, detail: nil) { [weak self] in
            guard let self else { return }
            if faultOpen { self.expandedFaults.remove(start) } else { self.expandedFaults.insert(start) }
            if side { self.sideWidth = 0; self.renderSide() }
            else { self.relayoutGroup(at: start) }
          }
          toggle.styleActivity()
          toggle.setAccessibilityIdentifier("fault.details.\(start)")
          toggle.setAccessibilityExpanded(faultOpen)
          toggle.frame = NSRect(x: indentX - 7, y: y - 6, width: min(140, detailLimit), height: 26)
          transcript.addSubview(toggle)
          y += 24
          if faultOpen {
            let card = WorkspaceCanvas()
            card.wantsLayer = true
            card.layer?.cornerRadius = 8
            card.layer?.cornerCurve = .continuous
            card.layer?.borderWidth = 0.75
            card.layer?.borderColor = StateTone.err.color.withAlphaComponent(0.28).cgColor
            card.fill = NSColor.labelColor.withAlphaComponent(0.035)
            let padX: CGFloat = 10, padY: CGFloat = 8
            let innerWidth = max(100, detailLimit - padX * 2)
            let body = ReplyField(wrappingLabelWithString: detailText)
            body.font = .monospacedSystemFont(ofSize: 11.5, weight: .regular)
            body.textColor = WorkspaceType.body
            body.isSelectable = true
            body.lineBreakMode = .byWordWrapping
            body.setAccessibilityIdentifier("fault.details.body.\(start)")
            let bodySize = body.cell!.cellSize(forBounds: NSRect(x: 0, y: 0, width: innerWidth, height: 10000))
            let bh = ceil(bodySize.height) + 2
            body.frame = NSRect(x: padX, y: padY, width: innerWidth, height: bh)
            card.frame = NSRect(x: indentX, y: y, width: detailLimit, height: bh + padY * 2)
            card.addSubview(body)
            transcript.addSubview(card)
            y += card.frame.height + 12
          }
        }
      }
    }
  }


  /// The live views and the results of ROWS, one below the other from Y on. A folded group keeps the results that stand
  /// for themselves. Returns where the conversation goes on.
  private func inlineViews(under rows: some Sequence<Message>, in transcript: NSView, x: CGFloat, y: CGFloat, width: CGFloat, folded: Bool = false) -> CGFloat {
    let origin = inlineViews.generation
    let results = rows.flatMap(\.results).filter { $0.stands || !folded }.map { card in
      ResultCardView(card, width: width, open: openSources, actions: .init(
        act: { [weak self] card, action in
          guard let self, inlineViews.generation == origin else { return false }
          return await onResultAct(card, action)
        },
        turn: { [weak self] id in
          guard let self, inlineViews.generation == origin else { return }
          openSources.formSymmetricDifference([id])
          redrawConversation()
        }))
    }
    return (inlineViews.cards(rows, width: width) + results as [NSView]).reduce(y) { y, card in
      card.setFrameOrigin(NSPoint(x: x, y: y))
      transcript.addSubview(card)
      return card.frame.maxY + 16
    }
  }

  private func redrawConversation() {
    checkpoints = []
    displayedWidth = 0
    layoutMessages()
    guard sideID != nil else { return }
    sideWidth = 0
    renderSide()
  }

  /// Only an explicit disclosure reads a command. A stale reply must not re-open
  /// a closed step or place source in a new thread with a matching sequence.
  private func showCommand(_ call: ToolCall, opened: Bool) {
    let id = call.id
    guard let turn = call.commandTurn else { return }
    guard opened else {
      openCalls.commands[id] = nil
      openCalls.fullCommands.remove(id)
      return
    }
    guard let owner = current, coreThread, !toManager, displayedWorker == nil,
          let read = readCommand, !needsAccount, link != .opening else {
      openCalls.commands[id] = .unavailable
      return
    }
    let token = UUID()
    openCalls.commands[id] = .loading(token)
    Task { [weak self] in
      let source = try? await read(id, turn)
      guard let self, self.current == owner, self.openCalls.commands[id] == .loading(token) else { return }
      guard !self.toManager, self.displayedWorker == nil, !self.needsAccount,
            let row = self.entries.first(where: { $0.call?.id == id && $0.call?.commandTurn == turn }),
            let group = row.step?.group,
            let start = self.entries.firstIndex(where: { $0.step?.group == group }) else {
        self.openCalls.commands[id] = nil
        return
      }
      self.openCalls.commands[id] = source.map(OpenCalls.Command.ready) ?? .unavailable
      if self.openWork.contains(group) { self.relayoutGroup(at: start) }
    }
  }

  private func workGroup(_ work: TurnWork, _ rows: ArraySlice<Message>, group: Int, width: CGFloat, side: Bool) -> WorkGroupView {
    let start = rows.startIndex
    let redraw = { [weak self] in
      guard let self else { return }
      if side { self.sideWidth = 0; self.renderSide(); return }
      self.relayoutGroup(at: start)
    }
    let steps = rows.compactMap { row in row.step.map { (step: $0, call: row.call) } }
    let view = WorkGroupView(work, steps: steps, open: openWork.contains(group),
                         openCalls: openCalls, width: width, addFolder: side || folderChip.folder != nil ? nil : { [weak self] in self?.addFolder($0) }) { [weak self] in
      guard let self else { return }
      self.openWork.formSymmetricDifference([group])
      if !side, steps.count == 1, let call = steps[0].call {
        self.showCommand(call, opened: self.openWork.contains(group))
      }
      redraw()
    } toggleCall: { [weak self] id in
      guard let self else { return }
      self.openCalls.open.formSymmetricDifference([id])
      if !side, let call = steps.first(where: { $0.call?.id == id })?.call {
        self.showCommand(call, opened: self.openCalls.open.contains(id))
      }
      redraw()
    } toggleWhole: { [weak self] id in
      self?.openCalls.whole.formSymmetricDifference([id])
      redraw()
    }
    view.expandCommand = { [weak self] id in
      self?.openCalls.fullCommands.formSymmetricDifference([id])
      redraw()
    }
    // Printed text is copied as words from elsewhere.
    if let row = rows.first { Self.name(source(of: row, side: side), in: view.outputs) }
    return view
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
    /// The threads that are not open.
    var marks: [Destination: ThreadMark]
    var chips: [PanelChipItem], openers: [PanelOpener], unseenFailures: Set<String>, embedded: String?
  }
  private var builtMenu: MenuModel?
  var threadMarks = [Destination: ThreadMark]() { didSet { if threadMarks != oldValue { buildMenu() } } }
  /// Each built row restyles itself from a new model when only the selection or a thread's state changed.
  private var menuRowUpdates = [(MenuModel) -> Void]()

  /// The model with selection and the threads' states cleared. Equal keys mean the same rows in the same order.
  private func menuLayoutKey(_ model: MenuModel) -> MenuModel {
    var key = model
    key.toManager = false; key.portalsOpen = false; key.research = nil
    key.needsInput = false; key.busy = false; key.embedded = nil; key.marks = [:]
    // The current thread is listed only while it is current when it is blank and private, or archived.
    key.current = model.current.flatMap { current in
      model.recent.first { $0.destination == current }.map { isBlankPrivate($0) || $0.archived } == true ? current : nil
    }
    return key
  }

  private func isBlankPrivate(_ item: Item) -> Bool {
    item.title == "New thread" && item.destination.run.hasPrefix("code-")
      && URL(fileURLWithPath: item.destination.workspace).lastPathComponent == item.destination.run
  }

  private static let menuStatusID = NSUserInterfaceItemIdentifier("menu.thread.status")

  /// A thread's row shows what the thread is doing, or that it has an answer the person has not seen.
  private func decorateThread(_ view: WorkspaceRow, _ item: Item, model: MenuModel, width: CGFloat) {
    let mark: ThreadMark? = item.destination != model.current ? model.marks[item.destination]
      : model.needsInput ? .needsYou : model.busy ? .working : nil
    view.subviews.filter { $0.identifier == Self.menuStatusID }.forEach { $0.removeFromSuperview() }
    view.trailingInset = 4
    view.menu = threadMenu(item.destination)
    view.setAccessibilityLabel([item.displayTitle, mark?.word].compactMap { $0 }.joined(separator: " · "))
    switch mark {
    case .needsYou:
      let status = StateBadge(.needsYou)
      status.identifier = Self.menuStatusID
      status.frame = NSRect(x: width - 94, y: 0, width: 92, height: view.bounds.height)
      status.stand(on: view.baseline)
      view.trailingInset += 94
      view.addSubview(status)
    case .working:
      let busy = BusyMark()
      busy.setFrameOrigin(NSPoint(x: width - 22, y: 10))
      busy.identifier = Self.menuStatusID
      view.trailingInset += 23
      view.addSubview(busy)
    case .unread:
      let dot = UnreadDot()
      dot.setFrameOrigin(NSPoint(x: width - 19, y: (view.bounds.height - UnreadDot.side) / 2))
      dot.identifier = Self.menuStatusID
      view.trailingInset += 23
      view.addSubview(dot)
    case nil: break
    }
    view.needsLayout = true
  }

  private var menuModel: MenuModel {
    MenuModel(width: sidebarWidth, toManager: toManager, portalsOpen: portalsOpen, research: activeResearchSurface,
              researchEntries: researchState.visibleEntries(hostMode: researchHostMode), researchCollapsed: researchState.collapsed,
              current: current, recent: recent, creationTimes: creationTimes,
              needsInput: approval != nil, busy: hasBusyTurnOrWorker,
              allowsPins: allowsPins, pins: pins, query: search.stringValue, marks: threadMarks,
              chips: chips, openers: panelOpeners, unseenFailures: unseenPanelFailures, embedded: embedded?.panelId)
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
      let view = WorkspaceRow(item.displayTitle, icon: "", selected: destination == current,
                              detail: item.destination.run) { [weak self] in
        self?.onChoose(item.destination)
      }
      view.frame = NSRect(x: 9, y: y, width: width, height: 30)
      menu.addSubview(view)
      decorateThread(view, item, model: model, width: width)
      menuRowUpdates.append { [weak self, weak view] next in
        guard let self, let view else { return }
        view.setSelected(destination == next.current)
        self.decorateThread(view, item, model: next, width: width)
      }
      if let created = creationTimes[item.destination] {
        view.toolTip = item.displayTitle + "  ·  " + DateFormatter.localizedString(from: created, dateStyle: .medium, timeStyle: .short)
      }
      y += 31
    }
    let matches = recent.filter { $0.matches(search.stringValue) && (!$0.archived || $0.destination == current || !search.stringValue.isEmpty) }
    let pinned = ThreadStates.unique(pins).compactMap { destination in
      let key = ThreadStates.key(destination)
      return matches.first { ThreadStates.key($0.destination) == key }
    }
    if !pinned.isEmpty {
      heading("Pinned")
      for item in pinned { thread(item) }
    }
    let loose = matches.filter { item in
      guard !isPinned(item.destination) else { return false }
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
    if !chips.isEmpty || !panelOpeners.isEmpty {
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
      for opener in panelOpeners {
        row(opener.title, opener.shown ? "macwindow" : "rectangle.dashed") { [weak self] in
          self?.onPanelOpener(opener.block)
        }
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
    let pinned = isPinned(destination)
    for (title, action) in [("Rename…", #selector(renameThread(_:))), (pinned ? "Unpin" : "Pin", #selector(pinFromMenu(_:)))] {
      let item = options.addItem(withTitle: title, action: action, keyEquivalent: "")
      item.representedObject = destination
      item.target = self
    }
    options.items.last?.isEnabled = pinned || pins.count < 64
    // The open thread is read as it is shown.
    if destination != current {
      let unread = threadMarks[destination] == .unread
      let item = options.addItem(withTitle: unread ? "Mark as read" : "Mark as unread", action: #selector(markFromMenu(_:)), keyEquivalent: "u")
      item.keyEquivalentModifierMask = []
      (item.target, item.representedObject, item.tag) = (self, destination, unread ? 0 : 1)
    }
    let archived = recent.first { $0.destination == destination }?.archived == true
    let item = options.addItem(withTitle: archived ? "Unarchive" : "Archive", action: #selector(archiveFromMenu(_:)), keyEquivalent: "a")
    item.keyEquivalentModifierMask = []
    (item.target, item.representedObject, item.tag) = (self, destination, archived ? 0 : 1)
    let newWindow = options.addItem(withTitle: "Open in new window", action: #selector(openWindowFromMenu(_:)), keyEquivalent: "w")
    newWindow.keyEquivalentModifierMask = []
    newWindow.image = NSImage(systemSymbolName: "macwindow.badge.plus", accessibilityDescription: nil)
    (newWindow.target, newWindow.representedObject) = (self, destination)
    newWindow.isEnabled = onOpenInNewWindow != nil
    let fork = options.addItem(withTitle: "Fork", action: #selector(forkFromMenu(_:)), keyEquivalent: "")
    fork.image = NSImage(systemSymbolName: "arrow.branch", accessibilityDescription: nil)
    (fork.target, fork.representedObject) = (self, destination)
    fork.isEnabled = onFork != nil && destination == current && destination.reopens && !destination.privateConversation
    fork.toolTip = fork.isEnabled ? "Finished turns · Manual permissions" : "Open project thread required"
    let move = options.addItem(withTitle: "Move to project", action: nil, keyEquivalent: "")
    move.image = NSImage(systemSymbolName: "folder", accessibilityDescription: nil)
    if onMoveToProject != nil, destination == current, destination.reopens {
      let projects = NSMenu()
      projects.autoenablesItems = false
      var seen = Set<String>([destination.workspace])
      let candidates = recent.map(\.destination).filter {
        $0.reopens && !$0.privateConversation && seen.insert($0.workspace).inserted
      }
      let names = candidates.map { URL(fileURLWithPath: $0.workspace).lastPathComponent }
      for (entry, name) in zip(candidates, names) {
        let folder = entry.workspace
        let title = names.filter { $0 == name }.count > 1 ? (folder as NSString).abbreviatingWithTildeInPath : name
        let choice = projects.addItem(withTitle: title, action: #selector(moveProjectFromMenu(_:)), keyEquivalent: "")
        choice.target = self
        choice.representedObject = (destination, Optional(folder))
        choice.toolTip = folder
      }
      if !projects.items.isEmpty { projects.addItem(.separator()) }
      let choose = projects.addItem(withTitle: "Choose folder…", action: #selector(moveProjectFromMenu(_:)), keyEquivalent: "")
      choose.target = self
      choose.representedObject = (destination, nil as String?)
      move.submenu = projects
    } else {
      move.isEnabled = false
      move.toolTip = onMoveToProject == nil ? "Move unavailable" : "Open thread required"
    }
    copyItems(of: destination, in: options)
    options.addItem(.separator())
    let remove = options.addItem(withTitle: "Delete…", action: #selector(deleteFromMenu(_:)), keyEquivalent: "")
    remove.image = NSImage(systemSymbolName: "trash", accessibilityDescription: nil)
    (remove.target, remove.representedObject) = (self, destination)
    remove.isEnabled = onDelete != nil
    return options
  }

  /// Whether the thread's last answer counts as new. False: it has none.
  var onUnread: (Destination, Bool) -> Bool = { _, _ in false }
  var onArchive: (Destination, Bool) -> Void = { _, _ in }
  var onFork: ((Destination) -> Void)?
  var onDelete: ((Destination) -> Void)?
  var onMoveToProject: ((Destination, String) -> Void)?
  var onOpenInNewWindow: ((Destination) -> Void)?

  @objc private func markFromMenu(_ sender: NSMenuItem) {
    if let thread = sender.representedObject as? Destination, !onUnread(thread, sender.tag == 1) { say("No answer to mark in that thread") }
  }

  @objc private func archiveFromMenu(_ sender: NSMenuItem) {
    guard let thread = sender.representedObject as? Destination else { return }
    if sender.tag == 1, isPinned(thread) { togglePin(thread) }
    onArchive(thread, sender.tag == 1)
  }

  @objc private func openWindowFromMenu(_ sender: NSMenuItem) {
    guard let thread = sender.representedObject as? Destination else { return }
    onOpenInNewWindow?(thread)
  }

  @objc private func forkFromMenu(_ sender: NSMenuItem) {
    guard let thread = sender.representedObject as? Destination else { return }
    onFork?(thread)
  }

  @objc private func moveProjectFromMenu(_ sender: NSMenuItem) {
    guard let pair = sender.representedObject as? (Destination, String?) else { return }
    let folder = pair.1 ?? ExtraFolder.choose("Move to project")
    guard let folder, !folder.isEmpty else { return }
    onMoveToProject?(pair.0, folder)
  }

  @objc private func deleteFromMenu(_ sender: NSMenuItem) {
    guard let thread = sender.representedObject as? Destination, let onDelete else { return }
    let prompt = Dialog()
    prompt.messageText = "Delete thread?"
    prompt.informativeText = "Removed from list. Journal stays on disk."
    prompt.addButton(withTitle: "Cancel")
    let destructive = prompt.addButton(withTitle: "Delete")
    destructive.hasDestructiveAction = true
    if prompt.runModal() == .alertSecondButtonReturn {
      if isPinned(thread) { togglePin(thread) }
      onDelete(thread)
    }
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

  private func isPinned(_ destination: Destination) -> Bool {
    let key = ThreadStates.key(destination)
    return pins.contains { ThreadStates.key($0) == key }
  }

  func togglePin(_ destination: Destination) {
    guard Setup.allowsPins, recent.contains(where: { $0.destination == destination }) else { return }
    var list = ThreadStates.unique(Setup.pinned)
    let key = ThreadStates.key(destination)
    if list.contains(where: { ThreadStates.key($0) == key }) {
      list.removeAll { ThreadStates.key($0) == key }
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
    synth: AuthProviderSnapshot, chatgpt: AuthProviderSnapshot, route: AuthProviderKind?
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
  #if SYNTH_NOTEBOOK
  private let monitorsBar = MonitorsBar()
  #endif
  private var monitorsReserve: CGFloat = 0
  private var topBarReserve: CGFloat = 0
  #if SYNTH_NOTEBOOK
  private let subagentsBar = SubagentsBar()
  #endif
  private var subagentsReserve: CGFloat = 0
  #if SYNTH_NOTEBOOK
  private lazy var workspaceAccessButton = Button("Desk · RW") { [weak self] in
    self?.toggleWorkspaceAccessPopover()
  }
  private let workspaceAccessPopover = NotebookWorkspaceAccessPopover()
  private var workspaceCaption: WorkspaceAccessCaption?
  private var workspaceGrants = [WorkspaceGrantItem]()
  private var workspaceGrantRoot = ""
  private var workspaceGrantName = ""
  let textRegionStore = NotebookTextRegionDraftStore()
  let textRegionChipBar = NotebookTextRegionChipBar()
  var onSelectTextRegion: ((NotebookTextRegion) -> Void)?
  private lazy var composerFieldEditor: NotebookComposerFieldEditor = {
    let ed = NotebookComposerFieldEditor()
    ed.onPasteTextRegion = { [weak self] region in
      guard let self else { return false }
      _ = self.textRegionStore.add(region)
      self.updateComposer()
      self.arrange()
      return true
    }
    return ed
  }()
  #endif

  private func persistThreadUIState() {
    #if SYNTH_NOTEBOOK
    guard let current else { return }
    let ui = ThreadUIState(
      drawer: drawer?.rawValue,
      inspectorOpen: chautauquaOpen,
      inspectorTab: chautauqua.activeTabIndex
    )
    SessionSaveStore.shared.saveUIState(ui, for: current)
    #endif
  }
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
  private let swarmPanel = NSPopover()
  private let boxWorkflowPanel = NSPopover()
  private var threadLinks = ThreadLinksState.empty
  private let threadLinksPanel = NSPopover()
  private weak var threadLinksPopoverView: ThreadLinkPopoverView?
  /// One swarm whole, after it was stopped where STOP says so.
  var onSwarm: (_ id: String, _ stop: Bool) async throws -> Object = { _, _ in throw Refusal("Not_connected") }
  /// One containerized proof workflow detail, or stop when STOP is true.
  var onBoxWorkflow: (@MainActor (_ id: String, _ stop: Bool) async throws -> Object) = { _, _ in throw Refusal("Not_connected") }
  /// Read-only changes/diff for one containerized proof workflow.
  var onBoxWorkflowChanges: (@MainActor (_ id: String, _ path: String?) async throws -> Object) = { _, _ in throw Refusal("Not_connected") }
  /// Owner-only cross-thread links & peer inbox RPCs (`desktop-thread-*`).
  var onThreadLinksAction: (@MainActor (Destination, String, Object) async throws -> Object) = { _, _, _ in throw Refusal("Not_connected") }
  private lazy var threadLinksButton = Button("Links") { [weak self] in self?.toggleThreadLinksPopover() }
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
    guard let node = openNode, let recovery = node.shownIncident?.recovery else { return }
    recoverSideAgent(node, recovery: recovery)
  }

  private func recoverSideAgent(_ node: Agent, recovery: AgentIncident.Recovery) {
    guard !sending, !recording else { return }
    switch recovery {
    case .signIn(let provider): beginAuth(provider)
    case .connect(let wire): keyAccounts.first { $0.wire == wire }.map { connectKeyAccount($0.provider) }
    case .resumeProvider(let provider): onControl("desktop-provider-resume", ["provider": provider])
    case .resumeWork: onControl("desktop-work-resume", [:])
    case .grantAccess: openPlugins()
    case .stop: stopTurn(of: node)
    case .sendAgain(let input):
      onControl("desktop-agent-resend",
                ["role": node.id, "input": input, "operation": resends.operation(for: input)])
    }
  }

  private func wakeSideAgent(id: String) {
    guard !offline, !sending, !recording, let node = nodes.first(where: { $0.id == id }) else { return }
    if let recovery = node.shownIncident?.recovery, recovery != .stop {
      recoverSideAgent(node, recovery: recovery)
      return
    }
    onControl("desktop-wake-now", ["role": node.id])
  }

  /// The agents the panel can go on to: the side agents, or the subagents with their members.
  private var peers: [Agent] {
    openNode?.side == false ? rosterMembers(rosterTree.tasks).filter { (!$0.swarm && !$0.boxWorkflow) || $0.id == sideID } : rosterTree.sides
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
    let model = WorkspaceType.knownName(node.settings["model"] ?? "—")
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
  // The provider may have accepted a message that has no active turn yet. Rerun and the
  // inline editor must agree whether that message is still going to be delivered.
  private var coreQueued = false
  private var managerPending = false
  private var requestPending: Bool { toManager ? managerPending : activeCoreTurn || coreQueued }
  #if SYNTH_NOTEBOOK
  private var runOpening: String?
  private(set) var computeAvailable = false

  func reviewCompute(_ effect: String, digest: String) -> Bool {
    guard let approval, approval["effect"] as? String == effect, approval["digest"] as? String == digest,
          ApprovalRequest(approval)?.compute != nil, reviewingEffect == nil else { return false }
    reviewRequest()
    return true
  }

  var readThreadOpening: ((Destination) -> String?)?

  func runContext(in directory: String, evidence: NotebookEvidenceInspector) -> NotebookRunContext? {
    guard !toManager, let current, !current.privateConversation, directory.hasPrefix("/"),
          URL(fileURLWithPath: current.workspace).standardizedFileURL.path ==
            URL(fileURLWithPath: directory).standardizedFileURL.path else { return nil }
    let opening = runOpening ?? (DraftKeeper.isAllowed ? readThreadOpening?(current) : nil)
    let goal = planMenu.plan.flatMap { $0.pinned ? $0.goal : nil }
    let selected = evidence.activeSource(for: current)
    return NotebookRunContext(messages: coreEntries, opening: opening, goal: goal, selected: selected)
  }
  #endif

  /// The request of the last turn that ended, while the composer holds nothing it would replace.
  private var lastRequest: String? {
    guard input.stringValue.isEmpty, !requestPending, approval == nil, displayedWorker == nil else { return nil }
    return entries.last { $0.role == .user }.map { $0.whole ?? $0.text }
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
  /// What holds the messages of each thread: the account and its state, or the pause. By the agent.
  private var holds = [String: AgentIncident]()
  private var hold: AgentIncident? { holds[toManager ? "manager" : "core"] }
  /// The account whose sign-in lets this thread go on. A resume would do nothing there.
  private var missingAccount: AccountKind? {
    switch hold?.recovery {
    case .signIn(let provider)?: .signIn(provider)
    case .connect(let wire)?: keyAccounts.first { $0.wire == wire }.map { .key($0.provider) }
    default: nil
    }
  }
  private var queuedWords = ""
  private(set) lazy var resumeProvider = Button("Resume") { [weak self] in
    guard let self, !self.sending, !self.recording else { return }
    if let account = self.missingAccount { return self.open(account) }
    guard let provider = self.pausedProvider else { return }
    self.onControl("desktop-provider-resume", ["provider": provider])
  }
  /// The owner's question behind Core's failed turn, while the bridge says that it may be sent again.
  private var unanswered: String?
  private(set) lazy var sendAgain = Button("Send again") { [weak self] in
    guard let self, !self.sending, !self.recording, let question = self.unanswered else { return }
    self.onControl("desktop-ask-again", ["input": question])
  }
  private(set) lazy var signIn = Button("Cancel sign-in") { [weak self] in self?.cancelAccountAction() }
  private var coreTurn: String?
  private var streamActivity: ProviderActivity?
  private weak var receivingSign: TurnSign?

  func updateStream(_ raw: Any?) {
    streamActivity = ProviderActivity(raw, turn: coreTurn)
    receivingSign?.showActivity(streamActivity)
  }

  /// When each agent's running turn began, by the runtime's own record.
  private var turnStarts = [String: Date]()
  private weak var workingClock: ElapsedLabel?
  private weak var sideClock: ElapsedLabel?

  /// The label of a running tool call immediately before a generic "Working" row in the same turn.
  private static func runningToolLabel(for entry: Message, in entries: [Message], before index: Int) -> String? {
    guard !entry.waiting, entry.text == "Working" else { return nil }
    let limit = min(index, entries.count)
    for row in entries[..<limit].reversed() {
      if row.role == .user || row.role == .agent { break }
      if row.call?.state == .running {
        let name = (row.step?.words ?? row.text).trimmingCharacters(in: .whitespacesAndNewlines)
        if !name.isEmpty, name != "Working" { return name }
      }
    }
    return nil
  }

  /// The start of the turn behind "Working", or nil when it is not known.
  /// What the last row says of a turn that runs.
  private func turnSign(_ entry: Message, in entries: [Message], before index: Int, side: Bool, width: CGFloat) -> TurnSign {
    if link == .offline || link == .opening { return TurnSign(link.word, motion: .away, width: width) }
    let sending = entry.text == "Sending…"
    let tool = Self.runningToolLabel(for: entry, in: entries, before: index)
    var labelText = sending ? "Sending" : (tool ?? entry.text)
    if !side, !toManager, displayedWorker == nil, !entry.waiting, entry.text == "Working",
       entry.thought.isEmpty, tool == nil, localEngine.tracks(coreTurn), let engine = localEngine.status {
      let segment = entries[..<min(index, entries.count)].reversed().prefix { $0.role != .user || $0.queued }
      let output = segment.contains {
        $0.role == .agent || $0.call != nil || $0.streaming || !$0.thought.isEmpty || $0.plan?.steps.isEmpty == false
      }
      labelText = engine.activity(hasOutput: output, loadingObserved: localEngine.loadingObserved) ?? labelText
    }
    let sign = TurnSign(labelText, motion: entry.waiting ? .asking : .turning,
                        clock: sending || entry.waiting ? nil : turnClock(side: side), width: width)
    if !side, !toManager, displayedWorker == nil, !entry.waiting, entry.text == "Working", tool == nil {
      receivingSign = sign
      sign.showActivity(streamActivity)
    }
    return sign
  }

  /// The sign of the turn keeps its place when the runtime goes or is back.
  private func redrawTurnSigns() {
    for (page, rows, side) in [(transcript, entries, false), (sideTranscript, sideEntries, true)] {
      let parent = side ? page : checkpoints.last?.canvas
      guard let entry = rows.last, let parent, let old = parent.subviews.last(where: { $0 is TurnSign }) else { continue }
      let sign = turnSign(entry, in: rows, before: max(0, rows.count - 1), side: side, width: old.frame.width)
      sign.setFrameOrigin(old.frame.origin)
      parent.replaceSubview(old, with: sign)
    }
  }

  /// The seconds of the turn that runs. The start may come with a later frame.
  private func turnClock(side: Bool) -> ElapsedLabel {
    let clock = ElapsedLabel(since: workingStart(side: side))
    if side { sideClock = clock } else { workingClock = clock }
    return clock
  }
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
    activeCoreTurn || nodes.contains { !$0.side && !$0.swarm && !$0.boxWorkflow && $0.running }
  }
  var hasActiveTurns: Bool {
    activeConversation || nodes.contains { !$0.side && !$0.swarm && !$0.boxWorkflow && $0.running }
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
    let baseline = coreEntries.filter { $0.role == .user }.count
    optimisticUserMessages.append(
      OptimisticUserMessage(id: operation, text: text, queued: true, baselineUserCount: baseline)
    )
    if let editor = input.currentEditor() {
      editor.string = ""
      editor.selectedRange = NSRange(location: 0, length: 0)
    }
    input.stringValue = ""
    saveDraft()
    steeringAttempt = SteeringAttempt(operation: operation, turn: turn, draft: text,
                                      revision: steeringDraftRevision, status: .requesting)
    refreshChat()
    scrollToLatest()
    rememberScroll()
    refreshSteering()
    return true
  }

  func completeSteeringRequest(operation: String, acknowledged: Bool) {
    guard var attempt = steeringAttempt, attempt.operation == operation,
          attempt.status == .requesting else { return }
    attempt.status = acknowledged ? .pending : .unknown
    steeringAttempt = attempt
    if !acknowledged {
      optimisticUserMessages.removeAll { $0.id == operation }
      if input.stringValue.isEmpty {
        input.stringValue = attempt.draft
        saveDraft()
      }
      refreshChat()
    }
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
    if status == .notDelivered || status == .withdrawn {
      let hadOptimistic = optimisticUserMessages.contains { $0.id == attempt.operation }
      optimisticUserMessages.removeAll { $0.id == attempt.operation }
      if hadOptimistic { refreshChat() }
    }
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
  private func decisionButton(_ label: String, choice: String, batch: Bool = false) -> AnswerButton {
    AnswerButton(label, shown: { [weak self] in
      guard let self, let key = Self.approvalKey(approval) else { return nil }
      return batch ? key + approvalCard.batch.map { "\n" + $0.effect + "\n" + $0.digest }.joined() : key
    }) { [weak self] in
      if batch { self?.decideQuickAll(choice) } else { self?.decideQuick(choice) }
    }
  }
  private lazy var quickAllow = decisionButton("Allow", choice: "approve")
  private lazy var quickAllowAll = decisionButton("Allow all", choice: "approve", batch: true)
  private lazy var quickDeny = decisionButton("Deny", choice: "deny")
  private lazy var quickYolo = decisionButton("YOLO", choice: "grant_all")
  private(set) lazy var approvalCard = ApprovalCard(
    review: review, allow: quickAllow, allowAll: quickAllowAll, deny: quickDeny, yolo: quickYolo
  )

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
  /// Approval keys (`effect\ndigest`) optimistically dismissed on click so stale in-flight polls
  /// never flash a just-decided card back on screen.
  private var optimisticDismissedApprovals = [String: Date]()
  /// Saved approval payloads for instant rollback if the `desktop-decision` RPC fails or refuses.
  private var optimisticDismissedCards = [String: Object]()
  /// Only requests actually selected may disappear while an answer travels to Core.
  private var dismissedBatches = [String: [String]]()

  static func approvalKey(_ card: Object?) -> String? {
    guard let card, let effect = card["effect"] as? String, let digest = card["digest"] as? String else {
      return nil
    }
    return effect + "\n" + digest
  }

  private func configureApprovalCard(_ card: Object) -> Bool {
    let headline = Self.approvalHeadline(card)
    let rows = card["pending_queue"] as? [Object] ?? []
    let queueItems = rows.compactMap(QueuedApprovalSummary.init)
    let matches = queueItems.count == rows.count && Self.approvalKey(rows.first) == Self.approvalKey(card)
    let queueChanged = approvalCard.setQueue(matches ? queueItems : [])
    let budget = ComputeBudget(card["compute_quote"])
    let title = [headline.title, budget?.cap].compactMap { $0 }.joined(separator: " · ")
    let reworded = approvalCard.show(request: Self.requestText(title), access: headline.access)
    let allowed = card["allowed_choices"] as? [String] ?? []
    let hasFault = card["fault"] is String
    let isProposed = (card["phase"] as? String ?? "proposed") == "proposed"
    let diffPages = card["diff_pages"] as? [Object] ?? []
    let isTruncated = diffPages.contains { ($0["truncated"] as? Bool) == true }
    let totalPages = max(1, (card["total_pages"] as? Int) ?? diffPages.count)
    let canQuick = !ApprovalRequest.needsPaidReview(card) && card["compute_quote"] == nil && !hasFault && !isTruncated && isProposed &&
      totalPages == 1 && diffPages.count == 1
    let previous = [quickAllow, quickAllowAll, quickDeny, quickYolo].map(\.isHidden)
    approvalCard.setQuickActions(
      canAllow: canQuick && allowed.contains("approve"),
      canDeny: isProposed && allowed.contains("deny"),
      canYolo: canQuick && allowed.contains("grant_all")
    )
    return queueChanged || reworded || previous != [quickAllow, quickAllowAll, quickDeny, quickYolo].map(\.isHidden)
  }

  private func optimisticallyDismissApproval(card: Object, requests: [Object] = []) {
    let expiry = Date().addingTimeInterval(15)
    if let key = Self.approvalKey(card) {
      optimisticDismissedApprovals[key] = expiry
      optimisticDismissedCards[key] = card
    }
    if let key = Self.approvalKey(card), !requests.isEmpty {
      let keys = requests.compactMap { Self.approvalKey($0) }
      dismissedBatches[key] = keys
      for request in keys { optimisticDismissedApprovals[request] = expiry }
    }
    approval = nil
    approvalCard.isHidden = true
    arrange()
    buildMenu()
    onPendingStateChanged?()
  }

  /// Roll back an optimistic dismissal when the runtime rejects or fails a decision RPC.
  func revertOptimisticApprovalDismissal(effect: String? = nil, digest: String? = nil, all: Bool = false) {
    let key: String
    if let effect, let digest { key = effect + "\n" + digest }
    else if all, dismissedBatches.count == 1, let only = dismissedBatches.keys.first { key = only }
    else { return }
    if all, let batch = dismissedBatches.removeValue(forKey: key) {
      for request in batch { optimisticDismissedApprovals.removeValue(forKey: request) }
    }
    optimisticDismissedApprovals.removeValue(forKey: key)
    let restored = optimisticDismissedCards.removeValue(forKey: key)
    if approval == nil, let restored {
      approval = restored
      _ = configureApprovalCard(restored)
      arrange()
      buildMenu()
      onPendingStateChanged?()
    }
  }

  private var canAnswer: Bool {
    reviewingEffect == nil && !sending && !recording && link == .live && !isUnconnected
  }

  private func decideQuickAll(_ choice: String) {
    guard let card = approval, canAnswer, choice == "approve", !quickAllowAll.isHidden else { return }
    let requests: [Object] = approvalCard.batch.map { ["effect": $0.effect, "digest": $0.digest] }
    guard requests.count > 1, Self.approvalKey(requests.first) == Self.approvalKey(card) else { return }
    optimisticallyDismissApproval(card: card, requests: requests)
    onControl("desktop-decision-all", ["choice": choice, "requests": requests])
  }

  private func decideQuick(_ choice: String) {
    guard let card = approval, canAnswer, let effect = card["effect"] as? String, let digest = card["digest"] as? String,
          let allowed = card["allowed_choices"] as? [String], allowed.contains(choice) else { return }
    // A quick answer has only seen the first page. The review sheet owns the rest.
    guard choice == "deny" || (choice == "approve" && !quickAllow.isHidden) ||
      (choice == "grant_all" && !quickYolo.isHidden) else { return }
    if choice == "grant_all" {
      guard confirmYolo(), canAnswer, Self.approvalKey(approval) == Self.approvalKey(card), !quickYolo.isHidden else { return }
    }
    optimisticallyDismissApproval(card: card)
    onControl("desktop-decision", [
      "effect": effect,
      "digest": digest,
      "choice": choice,
      "reviewed_pages": [1],
    ])
    if choice == "grant_all" { wantsOff = true; refreshChat() }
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
    optimisticallyDismissApproval(card: card)
    var answer: Object = ["effect": effect, "digest": digest, "choice": choice.rawValue, "reviewed_pages": sheet.pagesRead]
    if choice == .approve, request.paid, let charge = request.spendCap { answer["reviewed_charge"] = charge }
    onControl("desktop-decision", answer)
  }

  /// Close the open review sheet when its request is no longer the focused one.
  private func closeSettledReview() {
    guard let open = reviewingEffect, Self.approvalKey(approval) != open else { return }
    reviewSettled = true
    NSApp.abortModal()
  }

  func updateLive(_ frame: Object, threads: [String: [Message]]) {
    #if SYNTH_NOTEBOOK
    if frame["cursor"] is Int {
      computeAvailable = ComputeSelection.flag(frame["compute_available"]) == true
    }
    if let first = frame["opening"] as? Object, first["recipient"] as? String == "core",
       let text = first["text"] as? String, !text.isEmpty {
      runOpening = String(text.prefix(512))
    }
    #endif
    if frame["cursor"] is Int {
      let off = frame["approvals_off"] as? Object, wasOff = isOff, wasLine = approvalsOff?.line
      approvalsOff = off.map { (str($0, "line"), str($0, "revision")) }
      if !sending { wantsOff = nil }
      if wasOff != isOff || wasLine != approvalsOff?.line { refreshChat() }
    }
    if frame["cursor"] is Int, case let folder = ExtraFolder(frame["extra_folder"]), folder != folderChip.folder {
      folderChip.folder = folder
      (checkpoints, displayedWidth) = ([], 0)
      refreshChat()
      root.needsLayout = true
    }
    if frame["cursor"] is Int, case let box = AgentBox(frame["agent_box"]), box != agentBox {
      agentBox = box
      refreshChat()
      root.needsLayout = true
    }
    if let rows = frame["standing_approvals"] as? [Object] { standingApprovals = rows.compactMap(StandingApproval.init) }
    if frame["cursor"] is Int {
      handedOver = false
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
      authCoordinator.setActiveCoreProvider(UsageProvider(provider)?.auth)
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
    let trayChanged = takeWaiting(frame)
    #if SYNTH_NOTEBOOK
    let rawMonitors = (frame["monitors"] as? [Object] ?? []).compactMap(RunningMonitorItem.init)
    let monitorsChanged = monitorsBar.update(rawMonitors, wakes: [])
    #else
    let monitorsChanged = false
    #endif
    #if SYNTH_NOTEBOOK
    if let grantPayload = frame["workspace_grants"] as? Object, let attached = current {
      let wsPath = (grantPayload["workspace"] as? String) ?? current?.workspace ?? ""
      let wsName = (grantPayload["workspace_name"] as? String) ?? ""
      let items = (grantPayload["grants"] as? [Object] ?? []).compactMap(WorkspaceGrantItem.init)
      if wsPath == attached.workspace || (wsPath.hasPrefix("/") &&
        ChautauquaLoader.canonical(wsPath) == ChautauquaLoader.canonical(attached.workspace)) {
        updateWorkspaceAccessSummary(workspaceName: wsName, workspacePath: wsPath, grants: items)
      }
    } else if workspaceGrantRoot.isEmpty, let ws = current?.workspace, !ws.isEmpty {
      updateWorkspaceAccessSummary(workspacePath: ws)
    }
    #endif
    if let rawLinks = frame["thread_links"] as? Object,
       let decodedLinks = ThreadLinksState(rawLinks),
       decodedLinks.currentRun == current?.run, decodedLinks != threadLinks
    {
      applyThreadLinks(decodedLinks)
    }
    queuedWords = count > queueBar.queuedMessages.count ? "\(count) queued" : ""
    if trayChanged || monitorsChanged { root.needsLayout = true }
    pausedProviders = frame["resume"] as? [String: String] ?? [:]
    holds = (frame["held"] as? [String: [String: String]] ?? [:]).compactMapValues { AgentIncident(progress: $0) }
    unanswered = frame["unanswered"] as? String
    let active = frame["active"] as? [String: String] ?? [:]
    let wasRunning = hasActiveTurns
    activeConversation = !active.isEmpty
    let waiting = frame["waiting"] as? [String: Int] ?? [:]
    coreQueued = count > 0 || (waiting["core"] ?? 0) > 0 || !queueBar.queuedMessages.isEmpty
    managerPending = active.values.contains("manager") || (waiting["manager"] ?? 0) > 0
    let oldTurn = coreTurn
    let coreTurns = active.filter { $0.value == "core" }
    coreTurn = coreTurns.count == 1 ? coreTurns.first?.key : nil
    researchResults.activeTurn = coreTurn
    activeCoreTurn = !coreTurns.isEmpty
    updateStream(frame["stream_activity"])
    planMenu.running = activeCoreTurn
    if coreTurn != oldTurn, localEngine.status != nil {
      updateModelBar(toManager ? "Manager" : "Core")
    }
    if wasRunning != hasActiveTurns { buildMenu() }
    let since = frame["active_since"] as? [String: String] ?? [:]
    // An agent with two open turns has no one start.
    turnStarts = Dictionary(grouping: active, by: \.value).compactMapValues { $0.count == 1 ? Agent.date(since[$0[0].key]) : nil }
    workingClock?.start = workingStart(side: false)
    sideClock?.start = workingStart(side: true)
    nextStepSteeringTurn = frame["owner_steering"] as? String == "next_provider_step"
      ? coreTurn : nil
    if coreTurn == nil, !sending, ["Stopping…", "Waking…"].contains(notice.stringValue) { notice.stringValue = restingNotice }
    releaseHeldEnds()
    let hadApproval = approval != nil
    let now = Date()
    optimisticDismissedApprovals = optimisticDismissedApprovals.filter { $0.value > now }
    optimisticDismissedCards = optimisticDismissedCards.filter { optimisticDismissedApprovals[$0.key] != nil }
    dismissedBatches = dismissedBatches.filter { optimisticDismissedApprovals[$0.key] != nil }
    let incoming = frame["approval"] as? Object
    if incoming == nil {
      optimisticDismissedApprovals.removeAll()
      optimisticDismissedCards.removeAll()
      dismissedBatches.removeAll()
    }
    if let key = Self.approvalKey(incoming), optimisticDismissedApprovals[key] != nil {
      approval = nil
    } else {
      approval = incoming
    }
    var cardChanged = hadApproval != (approval != nil)
    if let approval {
      if configureApprovalCard(approval) { cardChanged = true }
    } else {
      approvalCard.clear()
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
    if cardChanged {
      refreshChat()
      arrange()
    } else { placeComposerActions() }
  }

  private func setupSide() {
    #if SYNTH_NOTEBOOK
    for v in [history, sideRule, sideStatus, sideBox, back, approvalCard, queueBar, monitorsBar, subagentsBar, interrupt, steer, steeringStatus, queueStatus, resumeProvider, sendAgain, signIn] as [NSView] { root.addSubview(v) }
    subagentsBar.onHeightChanged = { [weak self] in
      self?.arrange()
    }
    subagentsBar.onShowAll = { [weak self] in
      guard let self, openDrawer != .tasks else { return }
      toggleDrawer(.tasks)
    }
    subagentsBar.onSelectSubagent = { [weak self] agent in
      self?.openSide(agent.id)
    }
    subagentsBar.onStopSubagent = { [weak self] agent in
      guard let self else { return }
      if let turn = agent.activeTurn, !turn.isEmpty {
        self.onControl("desktop-agent-stop", ["role": agent.id, "turn": turn])
        self.say("Stopping \(agent.name)…")
      }
    }
    monitorsBar.onHeightChanged = { [weak self] in
      self?.arrange()
    }
    monitorsBar.onWakeNow = { [weak self] wake in
      guard let self else { return }
      self.onControl("desktop-wake-now", ["role": wake.role, "key": wake.key])
    }
    #else
    for v in [history, sideRule, sideStatus, sideBox, back, approvalCard, queueBar, interrupt, steer, steeringStatus, queueStatus, resumeProvider, sendAgain, signIn] as [NSView] { root.addSubview(v) }
    #endif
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
    guard coreThread, let node = nodes.first(where: { $0.id == id }) else { return }
    if node.boxWorkflow { showBoxWorkflow(id); return }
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
    inlineViews.take(rows)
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
    guard let node = openNode, !node.side, let panel = sidePanel else {
      return Self.withOneSign(conversations[id] ?? [], asked: false)
    }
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
    // A field grows by up to 96 points above its initial 36. Beyond that its editor scrolls.
    min(132, ceil(field.cell?.cellSize(forBounds: NSRect(x: 0, y: 0, width: width, height: 400)).height ?? 20))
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

  #if SYNTH_NOTEBOOK
  func windowWillReturnFieldEditor(_ sender: NSWindow, to client: Any?) -> Any? {
    (client as? NSView) === input ? composerFieldEditor : nil
  }

  func attachTextRegion(_ region: NotebookTextRegion) {
    _ = textRegionStore.add(region)
    updateComposer()
    arrange()
  }

  var folderAccessDescription: String {
    guard let current, !workspaceGrantRoot.isEmpty, link == .live, !isUnconnected,
          ChautauquaLoader.canonical(workspaceGrantRoot) == ChautauquaLoader.canonical(current.workspace)
    else { return "Unavailable" }
    guard !workspaceGrants.isEmpty else { return "No extra folders" }
    let writable = workspaceGrants.filter(\.writable).count
    let readOnly = workspaceGrants.count - writable
    return ["\(readOnly) read-only", "\(writable) writable"].joined(separator: " · ")
  }

  private func updateWorkspaceAccessSummary(
    workspaceName: String? = nil,
    workspacePath: String,
    grants: [WorkspaceGrantItem] = []
  ) {
    // A route change can precede the first owner snapshot by seconds. Nothing
    // about the last project's grants or its display name applies in that gap.
    guard workspaceCaption == nil || workspaceGrantRoot != workspacePath ||
      workspaceGrantName != (workspaceName ?? "") || workspaceGrants != grants else { return }
    workspaceGrantRoot = workspacePath
    workspaceGrantName = workspaceName ?? ""
    workspaceGrants = grants
    let resolvedPath = workspacePath
    let resolvedName = workspaceGrantName.isEmpty ? nil : workspaceGrantName
    workspaceAccessPopover.update(workspaceName: resolvedName, workspacePath: resolvedPath, grants: workspaceGrants)
    let summary = workspaceAccessPopover.summary
    workspaceCaption = WorkspaceAccessCaption(summary, button: workspaceAccessButton)
    workspaceAccessButton.title = summary.pillLabel
    workspaceAccessButton.toolTip = summary.tooltip
    workspaceAccessButton.setAccessibilityLabel("Workspace access · " + summary.pillLabel)
    root.needsLayout = true
    let hasRW = workspaceGrants.contains(where: \.writable)
    workspaceAccessButton.contentTintColor = hasRW ? StateTone.accent.color : WorkspaceType.muted
  }

  @objc func toggleWorkspaceAccessPopover() {
    guard link != .opening else { return }
    let resolvedPath = workspaceGrantRoot.isEmpty ? (current?.workspace ?? "") : workspaceGrantRoot
    let resolvedName = workspaceGrantName.isEmpty ? nil : workspaceGrantName
    workspaceAccessPopover.update(workspaceName: resolvedName, workspacePath: resolvedPath, grants: workspaceGrants)
    if !workspaceAccessButton.isHidden {
      workspaceAccessPopover.toggle(relativeTo: workspaceAccessButton.bounds, of: workspaceAccessButton, preferredEdge: .minY)
    } else if !permissionButton.isHidden {
      workspaceAccessPopover.toggle(relativeTo: permissionButton.bounds, of: permissionButton, preferredEdge: .minY)
    } else {
      workspaceAccessPopover.toggle(relativeTo: composer.bounds, of: composer, preferredEdge: .minY)
    }
  }
  #endif

  /// A keystroke changes the draft and its actions. It need not rebuild jobs, find wake
  /// controls, or replace any of the microphone images while the owner is typing.
  private func updateMainDraft() {
    let text = input.stringValue
    planMenu.refreshStart()
    #if SYNTH_NOTEBOOK
    let hasRegions = !textRegionStore.isEmpty
    #else
    let hasRegions = false
    #endif
    let limit = toManager ? ComposerField.maxShortBytes : ComposerField.maxDraftBytes
    let ready = !recording && !sending && link == .live && !isUnconnected &&
      Self.canSubmit(text, limit: limit, attachment: hasRegions || !outgoingFiles.isEmpty)
    let unresolved = steeringAttempt?.status.waiting == true ||
      (steeringAttempt?.status == .unknown && steeringAttempt?.turn == coreTurn)
    let canSteer = ready && outgoingFiles.isEmpty && text.utf8.count <= ComposerField.maxShortBytes && canSteerCurrentTurn && !unresolved
    let canSend = ready && steeringAttempt?.status != .requesting
    if steer.isEnabled != canSteer { steer.isEnabled = canSteer }
    if submit.isEnabled != canSend { submit.isEnabled = canSend }
  }

  static func canSubmit(_ text: String, limit: Int, attachment: Bool = false) -> Bool {
    text.utf8.count <= limit && !text.utf8.contains(0) &&
      (attachment || text.unicodeScalars.contains { !CharacterSet.whitespacesAndNewlines.contains($0) })
  }

  private func updateSideDraft() {
    let canSend = sideInput.isEditable && !offline && openNode?.canMessage == true &&
      Self.canSubmit(sideInput.stringValue, limit: ComposerField.maxDraftBytes)
    if sideSend.isEnabled != canSend { sideSend.isEnabled = canSend }
  }

  private func updateComposer() {
    if inspector?.isShown == true {
      if !canInspectContext { inspector?.close() }
      else { (inspector?.contentViewController?.view as? ContextInspector)?.busy = sending || recording }
    }
    onDraftsChange()
    updateMainDraft()
    input.isEditable = !sending && !recording
    let connected = !offline && openNode?.canMessage == true
    switchAgent.isEnabled = !offline && !sending && !recording
    playbookButton.isEnabled = connected && !sending && !recording
    agentSettings.isEnabled = connected && !sending && !recording
    stopAgent.isEnabled = !offline && !sending && !recording
    recoverAgent.isEnabled = !sending && !recording
    for entry in trayRows.values {
      entry.view.subviews.compactMap { $0 as? NSButton }
        .first { $0.accessibilityIdentifier().hasPrefix("side.wake.") }?
        .isEnabled = !offline && !sending && !recording
    }
    for button in [resumeProvider, sendAgain] { button.isEnabled = !sending && !recording && !offline }
    sideInput.isEditable = input.isEditable
    updateSideDraft()
    sideMic.isEnabled = connected && !sending && (!recording || sideAudio)
    microphone.isEnabled = !sending && (!recording || !sideAudio)
    sideMic.symbol(recording && sideAudio ? "stop.circle" : "mic", help: "Dictate", size: 15)
    interrupt.isEnabled = !offline  // Whatever else waits for an answer, a person can stop Core.
    approvalCard.isHeld = sending || recording || link != .live || isUnconnected
    standJobs()
    standing.redraw()
  }

  @objc private func sendMessage() {
    guard link != .opening else { return }
    if outgoingFiles.isEmpty && (takesExtraSlashCommand() || takesCommand()) { return }
    updateComposer()
    guard submit.isEnabled, !needsAccount else { return }
    if displayedWorker != nil { showChat(manager: toManager); return }
    if !toManager, modelPickerSnapshot?.button.namesModel == false { return openSettings("model") }
    #if SYNTH_NOTEBOOK
    let outgoing = textRegionStore.composePrompt(userText: input.stringValue)
    if !textRegionStore.isEmpty {
      // Freeze the exact outgoing quote in the draft before clearing the region references.
      guard input.replaceText(outgoing) else { say("Draft full or busy"); return }
      textRegionStore.clear()
      arrange()
    }
    #else
    let outgoing = input.stringValue
    #endif
    onCompose(outgoing + DraftAttachment.body(outgoingFiles), toManager)
  }

  /// Handles slash commands beyond `ComposerCommands.swift` (`/auto-allow`, `/login local`,
  /// `/context`, `/skills`, `/mcp`, `/grants`, `/swarm`, `/approvals`, `/approve`, `/deny`, `/help`).
  private func takesExtraSlashCommand() -> Bool {
    guard !toManager else { return false }
    let trimmed = input.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
    guard trimmed.hasPrefix("/"), !trimmed.contains("\n") else { return false }
    let parts = trimmed.dropFirst().split(separator: " ", maxSplits: 1, omittingEmptySubsequences: false)
    guard let rawName = parts.first else { return false }
    let name = rawName.lowercased()
    let rest = parts.count > 1 ? parts[1].trimmingCharacters(in: .whitespaces) : ""

    switch name {
    case "auto-allow":
      clearCommand()
      onControl("desktop-slash", ["name": "auto_allow", "rest": ""])
      say("Permissions · Auto-allow")
      return true
    case "permissions":
      let rawMode = rest.lowercased().replacingOccurrences(of: "-", with: "_")
      let mode = rawMode == "autoallow" ? "auto_allow" : rawMode
      guard mode == "auto_allow" else { return false }
      clearCommand()
      onControl("desktop-slash", ["name": "auto_allow", "rest": ""])
      say("Permissions · Auto-allow")
      return true
    case "login":
      let target = rest.lowercased()
      if target == "local" || target == "local off" {
        clearCommand()
        onControl("desktop-slash", ["name": "login", "rest": target])
        return true
      }
      if target == "codex" || target == "chatgpt" || target == "synth" {
        clearCommand()
        beginAuth(target == "synth" ? .synth : .chatgpt)
        return true
      }
      return false
    case "context":
      clearCommand()
      onControl("desktop-slash", ["name": "context", "rest": rest])
      say("Reading context…")
      return true
    case "skills":
      clearCommand()
      onControl("desktop-slash", ["name": "skills", "rest": rest])
      say("Listing skills…")
      return true
    case "mcp":
      clearCommand()
      onControl("desktop-slash", ["name": "mcp", "rest": rest])
      say(rest.isEmpty ? "Checking MCP servers…" : "Running /mcp…")
      return true
    #if SYNTH_NOTEBOOK
    case "grants":
      clearCommand()
      toggleWorkspaceAccessPopover()
      return true
    case "grant" where rest.isEmpty:
      clearCommand()
      toggleWorkspaceAccessPopover()
      return true
    #endif
    case "subagent", "subagents":
      let subRest = rest.trimmingCharacters(in: .whitespacesAndNewlines)
      if subRest.isEmpty || subRest.lowercased() == "list" {
        #if SYNTH_NOTEBOOK
        guard !rosterTree.tasks.isEmpty else { return false }
        clearCommand()
        toggleDrawer(.tasks)
        return true
        #else
        return false
        #endif
      }
      clearCommand()
      onControl("desktop-slash", ["name": "subagent", "rest": subRest])
      say(subRest.lowercased().hasPrefix("stop") ? "Stopping subagent…" : "Delegating to subagent…")
      return true
    case "swarm":
      clearCommand()
      onControl("desktop-slash", ["name": "swarm", "rest": rest])
      let lower = rest.lowercased()
      if !lower.isEmpty && !lower.hasPrefix("status") && !lower.hasPrefix("list") && !lower.hasPrefix("harnesses") {
        drawer = .tasks
        arrange()
      }
      say(lower.isEmpty ? "Checking swarms & harnesses…" : "Running /swarm…")
      return true
    case "approvals":
      clearCommand()
      if approval != nil { reviewRequest() } else { say("No pending approvals") }
      return true
    case "approve":
      clearCommand()
      if approval != nil { decideQuick("approve") } else { say("No pending approvals") }
      return true
    case "deny":
      clearCommand()
      if approval != nil { decideQuick("deny") } else { say("No pending approvals") }
      return true
    case "help":
      clearCommand()
      say("/goal /plan /model /effort /security /off-limits /box /leak /auto-approve /auto-allow /yolo /manual /context /skills /mcp /copy /swarm /grant /grants /inspector /login local /compact")
      return true
    default:
      return false
    }
  }
  /// One list under the composer.
  private var rosterTree = AgentRoster([])
  private var openDrawer: Drawer {
    if let drawer { return drawer }
    #if SYNTH_NOTEBOOK
    // An explicit choice of drawer, including a closed one, always wins above.
    if rosterTree.taskNeedsApproval || delegationStatus != nil || rosterTree.tasks.contains(where: { $0.swarm || $0.boxWorkflow }) {
      return .tasks
    }
    #else
    if !rosterTree.tasks.isEmpty || delegationStatus != nil { return .tasks }
    #endif
    if rosterTree.sides.contains(where: { $0.running || $0.failed }) { return .sides }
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
    // The heading of the automations stands there only while their list is open.
    guard !button.isHidden || group == .automations, button.isEnabled else { return }
    drawer = openDrawer == group ? .closed : group
    if drawer == .experiments { researchPanel.loadRhodesList() }
    persistThreadUIState()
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
    if let reader, !reader.isHiddenOrHasHiddenAncestor { return reader.key(event) }
    if event.keyCode == 53, window.attachedSheet == nil, planMenu.dismiss() { return true }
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
      guard button.isEnabled, !button.isHidden || group == .automations else { return false }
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
      .foregroundColor: open ? WorkspaceType.body : WorkspaceType.muted])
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

  // The drawer keeps the full roster in priority order. Only the compact bar expires rows.
  private func configureToggle(_ button: Button, group: Drawer) {
    let sides = group == .sides
    let roots = sides ? rosterTree.sides : rosterTree.tasks
    let swarms = roots.filter(\.swarm).count
    let boxes = roots.filter(\.boxWorkflow).count
    let single = roots.count - swarms - boxes
    var parts = [String]()
    if single > 0 { parts.append(Self.count(single, sides ? "side agent" : "subagent")) }
    if swarms > 0 { parts.append(Self.count(swarms, "swarm")) }
    if boxes > 0 { parts.append(Self.count(boxes, "box workflow")) }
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

  /// Room for one row and a part of the next.
  private static let leastList: CGFloat = 48

  /// ROOM is the height that the headings and their open list may take. In a low window the list goes first.
  private func layoutTasks(width: CGFloat, center: CGFloat, height: CGFloat, room: CGFloat, visible: Bool) -> CGFloat {
    let hasAutomations = !(automationProjection?.rows.isEmpty ?? true)
    let hasExperiments = researchHostMode == .standaloneLite && researchState.isEnabled(.rhodes)
    let hasTasks = !rosterTree.tasks.isEmpty || delegationStatus != nil
    let hasAgents = hasTasks || !rosterTree.sides.isEmpty
    let without = !visible || !(hasAgents || hasAutomations || hasExperiments)
    sideToggle.isHidden = without || rosterTree.sides.isEmpty
    trayToggle.isHidden = without || !hasTasks
    automationToggle.isHidden = without || !hasAutomations || openDrawer != .automations
    experimentsToggle.isHidden = without || !hasExperiments
    if hasAgents, !without {
      configureToggle(trayToggle, group: .tasks)
      configureToggle(sideToggle, group: .sides)
    }
    if hasAutomations, !without { configureAutomationToggle() }
    if hasExperiments, !without {
      let trials = experimentsDrawer.trials.count
      face(experimentsToggle, .experiments, name: "Experiments", note: trials > 0 ? " · \(trials)" : "", tone: .muted, key: "")
    }
    let headings = [trayToggle, sideToggle, automationToggle, experimentsToggle].filter { !$0.isHidden }
    let left = center - width / 2
    let lines = flow(headings, left: left + 16, width: width - 32)
    let listRoom = room - 22 - lines * 28
    if listRoom < 0 { headings.forEach { $0.isHidden = true } }
    let hidden = without || listRoom < 0 || headings.isEmpty, hasListRoom = listRoom >= Self.leastList
    (headings + [automationToggle]).forEach { $0.isEnabled = hasListRoom }
    let active = hasListRoom ? openDrawer : .closed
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
    if showingAgentTray && (taskWidth != width || lastRailVisibility != hasRail) {
      reconcileRows(roots, width: width, right: right)
    }
    let maxListHeight = min(listRoom, height < 540 ? 84 : 194)
    let capacityHeight: CGFloat = showingCapacity ? 22 : 0
    let trayH: CGFloat = showingAgentTray ? min(tasks.frame.height, maxListHeight - capacityHeight) : 0
    let shownHeight: CGFloat
    if showingAutomations { shownHeight = automationDrawer.preferredHeight(maxHeight: maxListHeight) }
    else if showingExperiments { shownHeight = experimentsDrawer.preferredHeight(maxHeight: maxListHeight) }
    else { shownHeight = trayH + capacityHeight }
    let top = height - shownHeight - 14 - lines * 28
    flow(headings, left: left + 16, width: width - 32, top: top)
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
        if expanded, node.swarm, !children.isEmpty, node.settings["payer"] != nil {
          let top = y
          y += placeExtra("swarm." + node.id, spec: shape + [node.name], y: top) { addSwarmButton(node, y: top, depth: depth) }
        }
        if expanded, node.boxWorkflow {
          let summary = agentSummary(node)
          let top = y
          y += placeExtra("box_workflow." + node.id, spec: shape + [node.name, summary], y: top) {
            addBoxWorkflowButton(node, summary: summary, width: width, y: top, depth: depth)
          }
        }
        if expanded && children.isEmpty && !node.boxWorkflow {
          let open = besideCore(node)
          let summary = readoutSummary(node)
          let top = y
          y += placeExtra("readout." + node.id, spec: shape + ["\(open)", summary, node.name, "\(node.failed)"], y: top) {
            let h = addReadout(node, opens: !open, summary: summary, width: width, y: top, depth: depth)
            return open && summary.isEmpty ? 0 : max(44, h)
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

  private func addSwarmButton(_ node: Agent, y: CGFloat, depth: Int) -> CGFloat {
    let id = node.id
    let button = Button("Details") { [weak self] in self?.showSwarm(id) }
    button.setAccessibilityLabel("Details of " + node.name)
    button.identifier = .init("swarm.details." + id)
    button.frame = NSRect(x: 24 + CGFloat(min(depth, 4)) * 24, y: y + 2, width: 84, height: 24)
    tasks.addSubview(button)
    return 32
  }

  /// The page of one swarm, beside its button.
  private func showSwarm(_ id: String) {
    guard let button = tasks.subviews.first(where: { $0.identifier?.rawValue == "swarm.details." + id }) else { return }
    let page = swarmPage(id)
    let holder = NSViewController()
    holder.view = page
    swarmPanel.contentViewController = holder
    swarmPanel.contentSize = page.frame.size
    swarmPanel.behavior = .transient
    swarmPanel.show(relativeTo: button.bounds, of: button, preferredEdge: .maxY)
    page.refresh()
  }

  func swarmPage(_ id: String) -> SwarmDetailView {
    func ask(stop: Bool) -> SwarmDetailView.Read {
      { [weak self] in
        guard let self, let detail = SwarmDetail(try await onSwarm(id, stop)) else { throw Refusal("invalid_receipt") }
        return detail
      }
    }
    return SwarmDetailView(read: ask(stop: false), stop: ask(stop: true))
  }

  private func addBoxWorkflowButton(_ node: Agent, summary: String, width: CGFloat, y: CGFloat, depth: Int) -> CGFloat {
    let id = node.id
    let button = Button("Details…") { [weak self] in self?.showBoxWorkflow(id) }
    button.setAccessibilityLabel("Details of " + node.name)
    button.setAccessibilityIdentifier("box_workflow.details." + id)
    button.identifier = .init("box_workflow.details." + id)
    let x = 24 + CGFloat(min(depth, 4)) * 24
    button.frame = NSRect(x: x, y: y + 2, width: 88, height: 24)
    tasks.addSubview(button)
    let textX = button.frame.maxX + 10
    let textW = max(0, width - 8 - textX)
    if !summary.isEmpty, textW > 24 {
      let note = label(summary, secondary: true)
      note.lineBreakMode = .byTruncatingTail
      note.toolTip = summary
      note.frame = NSRect(x: textX, y: y + 6, width: textW, height: 17)
      tasks.addSubview(note)
    }
    return 32
  }

  /// The page of one containerized proof workflow, beside its button.
  private func showBoxWorkflow(_ id: String) {
    let target = "box_workflow.details." + id
    guard let button = tasks.subviews.first(where: {
      $0.identifier?.rawValue == target || $0.accessibilityIdentifier() == target
    }) else { return }
    let page = boxWorkflowPage(id)
    let holder = NSViewController()
    holder.view = page
    boxWorkflowPanel.contentViewController = holder
    boxWorkflowPanel.contentSize = page.frame.size
    boxWorkflowPanel.behavior = .transient
    boxWorkflowPanel.show(relativeTo: button.bounds, of: button, preferredEdge: .maxY)
    page.refresh()
  }

  func boxWorkflowPage(_ id: String) -> BoxWorkflowDetailView {
    func ask(stop: Bool) -> BoxWorkflowDetailView.Read {
      { [weak self] in
        guard let self, let detail = BoxWorkflowDetail(try await onBoxWorkflow(id, stop)) else {
          throw Refusal("invalid_receipt")
        }
        return detail
      }
    }
    let readFile: BoxWorkflowDetailView.ReadFile = { [weak self] path in
      guard let self else { throw Refusal("Not_connected") }
      let reply = try await onBoxWorkflowChanges(id, path)
      return reply["diff"] as? String ?? ""
    }
    return BoxWorkflowDetailView(read: ask(stop: false), stop: ask(stop: true), readFile: readFile)
  }

  private func applyThreadLinks(_ next: ThreadLinksState) {
    threadLinks = next
    updateThreadLinksButton()
    threadLinksPopoverView?.show(next, knownPeers: knownThreadLinkPeers())
    root.needsLayout = true
  }

  private func updateThreadLinksButton() {
    let label = threadLinks.badgeTitle
    threadLinksButton.title = label
    threadLinksButton.toolTip = threadLinks.headerTitle
    threadLinksButton.setAccessibilityLabel(label)
    let tone: NSColor = threadLinks.unreadCount > 0
      ? StateTone.accent.color
      : threadLinks.linkedCount > 0 ? WorkspaceType.sidebar : WorkspaceType.muted
    threadLinksButton.contentTintColor = tone
    threadLinksButton.font = threadLinks.unreadCount > 0
      ? .systemFont(ofSize: 12, weight: .semibold)
      : WorkspaceType.reading(12)
  }

  private func knownThreadLinkPeers() -> [(run: String, title: String)] {
    guard let active = current else { return [] }
    let activeWorkspace = URL(fileURLWithPath: active.workspace).standardizedFileURL.path
    var seen = Set<String>([active.run])
    var peers = [(run: String, title: String)]()
    for item in recent where !item.archived {
      let run = item.destination.run
      let ws = URL(fileURLWithPath: item.destination.workspace).standardizedFileURL.path
      guard ws == activeWorkspace, !run.isEmpty, seen.insert(run).inserted else { continue }
      peers.append((run: run, title: item.title))
    }
    return peers
  }

  private func runThreadLinksRPC(_ owner: Destination?, _ action: String, _ args: Object) async throws -> ThreadLinksState {
    guard let owner, current == owner else { throw Refusal("thread_unavailable") }
    let reply = try await onThreadLinksAction(owner, action, args)
    guard current == owner else { throw Refusal("thread_unavailable") }
    guard let next = ThreadLinksState.fromResponse(reply), next.currentRun == owner.run else { throw Refusal("invalid_receipt") }
    applyThreadLinks(next)
    return next
  }

  func threadLinksPage() -> ThreadLinkPopoverView {
    let owner = current
    return ThreadLinkPopoverView(
      initial: threadLinks,
      knownPeers: knownThreadLinkPeers(),
      onRefresh: { [weak self] in
        guard let self else { throw Refusal("Not_connected") }
        return try await self.runThreadLinksRPC(owner, "desktop-thread-links", [:])
      },
      onGrant: { [weak self] targetRun, scopes, bidirectional in
        guard let self else { throw Refusal("Not_connected") }
        return try await self.runThreadLinksRPC(
          owner, "desktop-thread-link-grant",
          ["target_run": targetRun, "scopes": scopes, "bidirectional": bidirectional]
        )
      },
      onRevoke: { [weak self] targetRun in
        guard let self else { throw Refusal("Not_connected") }
        return try await self.runThreadLinksRPC(
          owner, "desktop-thread-link-revoke",
          ["target_run": targetRun, "both_directions": true]
        )
      },
      onSend: { [weak self] targetRun, body, mode in
        guard let self else { throw Refusal("Not_connected") }
        return try await self.runThreadLinksRPC(
          owner, "desktop-thread-send",
          ["target_run": targetRun, "body": body, "steer": mode == .steer, "live_deliver": mode.live]
        )
      },
      onAcknowledge: { [weak self] messageIDs in
        guard let self else { throw Refusal("Not_connected") }
        return try await self.runThreadLinksRPC(
          owner, "desktop-thread-inbox",
          ["acknowledge": messageIDs]
        )
      }
    )
  }

  private func toggleThreadLinksPopover() {
    if threadLinksPanel.isShown {
      threadLinksPanel.performClose(nil)
      return
    }
    guard current != nil else { return }
    let anchor = threadLinksButton.isHidden ? plus : threadLinksButton
    let page = threadLinksPage()
    threadLinksPopoverView = page
    let holder = NSViewController()
    holder.view = page
    threadLinksPanel.contentViewController = holder
    threadLinksPanel.contentSize = page.frame.size
    threadLinksPanel.behavior = .transient
    threadLinksPanel.show(relativeTo: anchor.bounds, of: anchor, preferredEdge: .maxY)
    page.refresh()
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
    views.forEach { if $0.identifier == nil { $0.identifier = Self.trayExtra } }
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
    if node.boxWorkflow {
      let model = node.settings["model"] ?? "—"
      let shownModel = model.isEmpty || model == "—" ? "—" : WorkspaceType.knownName(model)
      return [
        ("Model", shownModel),
        ("Harness", node.settings["harness"] ?? "—"),
        ("Image", node.settings["image"] ?? "—"),
        ("State", (node.settings["state"] ?? node.status).capitalized),
      ]
    }
    let reservedModel = node.settings["model"]
    let model = reservedModel ?? sideModels[node.id] ?? "—"
    let hasReservedModel = reservedModel.map { !$0.isEmpty && $0 != "—" } ?? false
    let effort = node.settings["effort"] ?? (hasReservedModel ? "default" : "—")
    let fields = [
      ("Model", WorkspaceType.knownName(model)),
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
    let head = [provenanceText, baseSummary].filter { !$0.isEmpty }.joined(separator: " · ")
    guard node.side && node.failed, let faultDetail = node.progress["fault_detail"], !faultDetail.isEmpty else {
      return head
    }
    return [head, faultDetail].filter { !$0.isEmpty }.joined(separator: "\n")
  }

  private func addReadout(_ node: Agent, opens: Bool, summary: String, width: CGFloat, y: CGFloat, depth: Int) -> CGFloat {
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
    guard !summary.isEmpty else { return 0 }
    let detailWidth = max(0, end - start - (opens ? actionWidth + 8 : 0))
    let hasFaultDetail = node.side && node.failed && !(node.progress["fault_detail"] ?? "").isEmpty
    let detail = NSTextField(wrappingLabelWithString: summary)
    detail.maximumNumberOfLines = hasFaultDetail ? 6 : 2
    detail.font = hasFaultDetail ? .monospacedSystemFont(ofSize: 11, weight: .regular) : .systemFont(ofSize: 13)
    detail.textColor = WorkspaceType.sidebar
    detail.isSelectable = hasFaultDetail
    detail.lineBreakMode = .byWordWrapping
    detail.cell?.truncatesLastVisibleLine = true
    let measured = hasFaultDetail
      ? ceil(detail.cell?.cellSize(forBounds: NSRect(x: 0, y: 0, width: max(1, detailWidth), height: 200)).height ?? 36) + 4
      : 36
    let h = min(140, max(36, measured))
    detail.frame = NSRect(x: start, y: y + 3, width: detailWidth, height: h)
    detail.identifier = Self.trayExtra
    tasks.addSubview(detail)
    return h + 8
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
    let showsWake = link == .live && node.side && node.failed && node.shownIncident?.recovery != .stop
    let wakeTitle: String? = showsWake ? (node.shownIncident?.recovery?.title ?? "Retry") : nil
    let faultDetail = node.side && node.failed ? (node.progress["fault_detail"] ?? "") : ""
    let tip = [detail, faultDetail].filter { !$0.isEmpty }.joined(separator: "\n")
    return TrayRowSpec(name: name, state: state, detail: detail, caption: expanded && children == 0 ? "" : summary,
                       x: inset, span: span, elapsed: node.elapsed, started: node.started, showsClock: showsClock,
                       wakeTitle: wakeTitle, wakeEnabled: !offline && !sending && !recording, tip: tip,
                       captionErr: node.side && node.failed)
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
      entry.view.toolTip = spec.tip.isEmpty ? spec.detail : spec.tip
      let clock = decorateAgentRow(entry.view, id: node.id, spec: spec)
      trayRows[node.id] = (spec, entry.view, clock)
      return
    }
    let id = node.id
    let row = WorkspaceRow(spec.name, icon: "", selected: selected, detail: spec.detail) { [weak self] in
      self?.activateAgent(id)
    }
    row.frame = frame
    row.setAccessibilityLabel(spec.detail)
    row.toolTip = spec.tip.isEmpty ? spec.detail : spec.tip
    let clock = decorateAgentRow(row, id: id, spec: spec)
    tasks.addSubview(row)
    trayRows[id] = (spec, row, clock)
  }

  /// Adds the state mark, optional wake/retry action, clock and summary to an agent row; returns the clock when it ticks.
  private func decorateAgentRow(_ row: WorkspaceRow, id: String, spec: TrayRowSpec) -> NSTextField? {
    let state = StateBadge(spec.state)
    state.identifier = WorkspaceRow.agentDecoration
    let column = min(StateBadge.column, spec.span * 0.4)
    state.frame = NSRect(x: spec.span - column, y: 0, width: column, height: row.bounds.height)
    state.standAtEnd(on: row.baseline)
    row.addSubview(state)
    var end = state.frame.minX - 12
    if let wakeTitle = spec.wakeTitle, end > 120 {
      let wake = Button(wakeTitle) { [weak self] in self?.wakeSideAgent(id: id) }
      wake.identifier = WorkspaceRow.agentDecoration
      wake.controlSize = .small
      wake.font = .systemFont(ofSize: 11, weight: .medium)
      wake.isEnabled = spec.wakeEnabled
      let wakeLabel = "\(wakeTitle) · \(spec.name)"
      wake.setAccessibilityTitle(wakeTitle)
      wake.setAccessibilityLabel(wakeLabel)
      wake.setAccessibilityIdentifier("side.wake." + id)
      let wakeWidth = ceil(wake.intrinsicContentSize.width) + 8
      if end - wakeWidth > 90 {
        wake.frame = NSRect(x: end - wakeWidth, y: floor((row.bounds.height - 22) / 2), width: wakeWidth, height: 22)
        row.addSubview(wake)
        end = wake.frame.minX - 10
      }
    }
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
    row.setAgentCaption(summary: spec.caption, available: end, secondary: !spec.captionErr)
    return ticking
  }

  /// The room the approval card takes between the conversation and the composer.
  private var approvalReserve: CGFloat = 0

  /// Composer neighbours whose visibility follows the draft text or live turn state; frames hang off `composer`.
  private var placedEmpty: Bool?
  private func placeComposerActions() {
    placedEmpty = input.stringValue.isEmpty
    let composerHome = !stage.isHidden && !needsAccount
    restore.isHidden = !composerHome || !input.stringValue.isEmpty || approval != nil || requestPending
      || displayedWorker != nil || entries.last?.end == nil
    let actionBaseY = composer.frame.minY - topBarReserve - standingReserve
    queueStatus.stringValue = [toManager ? "" : queuedWords, hold?.cause ?? ""].filter { !$0.isEmpty }
      .joined(separator: " · ")
    queueStatus.isHidden = !composerHome || queueStatus.stringValue.isEmpty || approval != nil
    // A narrow window cuts the words, never the button after them.
    let queueWidth = min(max(96, ceil(queueStatus.intrinsicContentSize.width) + 4), max(96, composer.frame.width - 131))
    queueStatus.frame = NSRect(x: composer.frame.minX + 5, y: actionBaseY - 25, width: queueWidth, height: 20)
    interrupt.isHidden = !composerHome || toManager || coreTurn == nil
    steer.isHidden = interrupt.isHidden || !canSteerCurrentTurn || input.stringValue.isEmpty
    steeringStatus.isHidden = !composerHome || toManager || approval != nil || steeringStatus.stringValue.isEmpty
    resumeProvider.title = hold?.recovery?.title ?? "Resume"
    resumeProvider.isHidden = !composerHome || (pausedProvider == nil && missingAccount == nil) || approval != nil
      || displayedWorker != nil || !restore.isHidden
    sendAgain.isHidden = !composerHome || toManager || unanswered == nil || !input.stringValue.isEmpty || approval != nil
      || coreTurn != nil || displayedWorker != nil || !resumeProvider.isHidden
    let resumeX: CGFloat = queueStatus.isHidden ? 0 : queueWidth + 7
    // Only the way out of a sign-in that runs. What needs one says so in the box's place or in the model menu.
    signIn.isHidden = stage.isHidden || toManager && !needsAccount || approval != nil || coreTurn != nil || displayedWorker != nil
      || !resumeProvider.isHidden || !sendAgain.isHidden || !authCoordinator.isSigningIn
    let resumeRoom: CGFloat = !resumeProvider.isHidden ? 84 : !sendAgain.isHidden ? 104 : signIn.isHidden ? 0 : 124
    resumeProvider.frame = NSRect(x: composer.frame.minX + resumeX, y: actionBaseY - 28, width: 76, height: 24)
    sendAgain.frame = NSRect(origin: resumeProvider.frame.origin, size: NSSize(width: 96, height: 24))
    signIn.frame = NSRect(origin: resumeProvider.frame.origin, size: NSSize(width: 116, height: 24))
    if !offline && !isUnconnected && !canRetryRead && !readAgain && !showsOutbox {
      // The answer to a press stands in the middle of the same line.
      let side = resumeRoom == 0 ? 0 : resumeX + resumeRoom
      let middle = composer.frame.width - 2 * side
      notice.frame.origin.x = composer.frame.minX + side
      notice.frame.size.width = middle > notice.intrinsicContentSize.width ? middle : max(0, composer.frame.width - side)
    }
    let taken = max(103, resumeX) + resumeRoom
    jump.frame.origin.x = max(stage.bounds.midX - 12, stage.convert(NSPoint(x: composer.frame.minX, y: 0), from: queueStatus.superview).x
      + (queueStatus.isHidden && resumeRoom == 0 ? 0 : resumeX + resumeRoom))
    steeringStatus.frame = NSRect(x: composer.frame.minX + taken, y: actionBaseY - 25,
      width: max(0, composer.frame.width - (steer.isHidden ? 47 : 172) - taken), height: 20)
    let replacingSend = !interrupt.isHidden && input.stringValue.isEmpty
    submit.isHidden = replacingSend
    interrupt.frame = replacingSend ? submit.frame.offsetBy(dx: composer.frame.minX, dy: composer.frame.minY)
      : NSRect(x: composer.frame.maxX - 36, y: composer.frame.minY - topBarReserve - approvalReserve - standingReserve - 32, width: 32, height: 30)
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
    let singleHeader = unifiedHosted && !hasRail && !showCode && embedded == nil
    let top: CGFloat = singleHeader ? 0 : 45
    // In a low conversation a request that waits needs the room of the pills.
    pillRow.isHidden = pillRow.isEmpty || panelCovers || approval != nil && height < 300
    let y = top + (pillRow.isHidden ? 0 : PanelPillRow.height)
    pillRow.frame = NSRect(x: x, y: top, width: max(0, usableWidth), height: PanelPillRow.height)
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
    bar.frame = NSRect(x: x, y: 0, width: max(0, usableWidth), height: top)
    let covered = panelCovers
    // The name of an open thread has a menu; a place without one is a plain title.
    header.isHidden = covered || current != nil && !toManager
    sessionName.isHidden = covered || !header.isHidden
    for v in [bar, hide, railToggle, voice] as [NSView] { v.isHidden = covered }
    if needsAccount { railToggle.isHidden = true }
    toggle.isHidden = unifiedHosted || covered
    toggle.frame = NSRect(x: 88, y: 6, width: 32, height: 32)
    let start = hasSidebar ? x + 16 : (unifiedHosted ? 16 : 128)
    header.frame = NSRect(x: start, y: 14, width: max(0, width - start - 190), height: 18)
    panelsButton.isHidden = hasSidebar || covered || (chips.isEmpty && panelOpeners.isEmpty)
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
    let planAvailable = home && !needsAccount && !toManager && displayedWorker == nil &&
      (current == nil || planMenu.revision != nil)
    let planWidth: CGFloat = !planAvailable ? 0 : planMenu.plan == nil ? 64 :
      max(64, ceil(planMenu.button.intrinsicContentSize.width) + 12)
    sessionName.title = header.stringValue == "New thread" && current?.codingThread == true &&
      entries.isEmpty && planMenu.revision == 0 ? "Untitled" : header.stringValue
    let linksAvailable = !covered && !needsAccount && current != nil && !toManager && home && !hasPanel
    let showContext = home && !needsAccount && canInspectContext && contextReading != nil
    // Keep the thread recognizable before spelling out shortcuts. Reserve their icons
    // and the plan first. No title moves when the token count changes.
    let afterPlan = shortcutEnd - start - planWidth - (planAvailable ? 4 : 0)
    let icons: CGFloat = (linksAvailable ? 34 : 0) + (showContext ? 34 : 0)
    let nameRoom = max(80, min(afterPlan - icons, sessionName.preferredWidth(maxWidth: 154) - 6))
    let room = afterPlan - nameRoom
    let linksWidth = min(192, max(62, ceil(threadLinksButton.attributedTitle.size().width) + 36))
    let spare = room - icons
    let resultSpace: CGFloat = !linksAvailable || !canReviewResults || spare < 34 ? 0 : spare >= 104 ? 104 : 34
    let space = room - resultSpace - (linksAvailable ? 34 : 0)
    let contextSpace: CGFloat = !showContext || space < 34 ? 0 : space >= 160 ? 126 : space >= 84 ? 78 : 34
    contextButton.isHidden = contextSpace == 0
    let actionsRoom = room - contextSpace - resultSpace
    threadLinksButton.isHidden = !linksAvailable || actionsRoom < 34
    let compactLinks = actionsRoom < linksWidth + 2
    let linkSpace: CGFloat = threadLinksButton.isHidden ? 0 : (compactLinks ? 34 : linksWidth + 2)
    let presentation: NSControl.ImagePosition = compactLinks ? .imageOnly : .imageLeading
    if threadLinksButton.imagePosition != presentation { threadLinksButton.imagePosition = presentation }
    let allowActions = !needsAccount && !toManager && !hasRail && home && !hasPanel
    workflowShortcut.isHidden = !allowActions || actionsRoom - linkSpace < 82
    managerShortcut.isHidden = !allowActions || hasSidebar || projectNavigationVisible() || actionsRoom - linkSpace < 166
    managerShortcut.frame = NSRect(x: shortcutEnd - 82, y: 7, width: 79, height: 31)
    let workflowEnd = managerShortcut.isHidden ? shortcutEnd : managerShortcut.frame.minX - 2
    workflowShortcut.frame = NSRect(x: workflowEnd - 82, y: 7, width: 79, height: 31)
    let linksEnd = [workflowShortcut, managerShortcut, terminal].first { !$0.isHidden }?.frame.minX ?? shortcutEnd
    threadLinksButton.frame = NSRect(x: linksEnd - linkSpace, y: 7, width: max(0, linkSpace - 2), height: 31)
    let contextLeft = linksEnd - linkSpace - contextSpace
    researchResults.place(end: contextLeft, space: resultSpace)
    let controlsStart = contextLeft - resultSpace
    if !contextButton.isHidden {
      contextButton.frame = NSRect(x: contextLeft, y: 7, width: contextSpace - 2, height: 31)
      updateContextTitle(space: contextButton.frame.width)
    }
    planMenu.button.isHidden = !planAvailable || controlsStart - start - planWidth < 68
    let headerEnd = controlsStart - (planMenu.button.isHidden ? 0 : planWidth + 4)
    header.frame.size.width = max(0, headerEnd - start - 8)
    let pillX = max(start - 10, 6)
    sessionName.frame = NSRect(x: pillX, y: 9, width: sessionName.preferredWidth(maxWidth: max(48, headerEnd - pillX - 4)), height: 28)
    planMenu.button.frame = NSRect(x: sessionName.frame.maxX + 4, y: 7, width: planWidth, height: 31)
    if singleHeader {
      for control: NSView in [bar, header, sessionName, contextButton, threadLinksButton, workflowShortcut,
                             managerShortcut, terminal, panelsButton, voice, railToggle, hide, planMenu.button] {
        control.isHidden = true
      }
      researchResults.place(end: 0, space: 0)
    }
    let empty = entries.isEmpty
    // An unknown thread may have a history. Only restore a previously confirmed blank layout.
    let returning = planMenu.revision == nil && current.flatMap { savedTranscripts[$0]?.blank } == true
    let fresh = (returning || (planAvailable && planMenu.revision == 0)) && planMenu.plan == nil &&
      failure == nil && !coreBusy && !sending && pendingBubble == nil && queueBar.isEmpty && approval == nil
    let begins = current == nil || toManager || fresh || needsAccount
    if empty {
      if accountsUnread { project.stringValue = "Checking models…" }
      else if needsAccount { project.stringValue = current == nil ? "Welcome to Synth Code" : "Model access" }
      else { project.stringValue = begins ? "What are we testing?" : "" }
    }

    scroll.isHidden = empty
    let cw = max(0, min(768, stage.bounds.width - 36))
    arrangedDrafts.mainWidth = max(1, cw - 32)
    arrangedDrafts.main = Self.draftHeight(input, width: arrangedDrafts.mainWidth)
    let filesHeight = placeFiles(width: max(0, cw - 32))
    #if SYNTH_NOTEBOOK
    let regionH = textRegionChipBar.preferredHeight(width: max(0, cw - 32))
    let regionGap: CGFloat = regionH > 0 ? 6 : 0
    let regionExtra = regionH + regionGap + filesHeight
    #else
    let regionExtra = filesHeight
    #endif
    let extra: CGFloat = needsAccount ? max(0, signInPlace.height - 101)
      : input.isHidden ? 0 : min(max(0, arrangedDrafts.main - 36), max(0, min(96, height - 485)))
    #if SYNTH_NOTEBOOK
    monitorsBar.isHidden = !home || needsAccount || toManager || monitorsBar.isEmpty
    // The drawer already reports counts and decisions. Keep a second row only for live details.
    subagentsBar.isHidden = !home || needsAccount || toManager || openDrawer == .tasks || !subagentsBar.showsDetail
    let barBudget = max(48, floor(max(0, height - y - 220) * 0.35))
    let monitorsSize = monitorsBar.isHidden ? .zero : monitorsBar.preferredSize(
      maxWidth: cw, maxHeight: max(monitorsBar.oneRowHeight, barBudget))
    monitorsReserve = monitorsSize.height > 0 ? monitorsSize.height + 6 : 0
    let subagentsSize = subagentsBar.isHidden ? .zero : subagentsBar.preferredSize(maxWidth: cw, maxHeight: max(26, barBudget - monitorsReserve))
    subagentsReserve = subagentsSize.height > 0 ? subagentsSize.height + 6 : 0
    topBarReserve = monitorsReserve + subagentsReserve
    #else
    monitorsReserve = 0
    subagentsReserve = 0
    topBarReserve = 0
    #endif
    // A low window gives its height to the head and the message box, then to a request that waits, to the jobs, and to
    // the headings with their list. A request that still has no room stands in the place of the box until it is answered.
    if approval == nil, !approvalCard.isHidden, (window.firstResponder as? NSView)?.isDescendant(of: approvalCard) == true {
      window.makeFirstResponder(nil)
      cardTookCursor = true
    }
    approvalCard.isHidden = !home || approval == nil
    let leastCard = approvalCard.isHidden ? 0 : approvalCard.height(width: cw, room: 0) + 8
    // Preserve several lines of conversation above the decision. The queue can open in a
    // popover from one row, even when the editor or the monitors have grown.
    let available = height - y - 151 - extra - regionExtra - topBarReserve - leastCard - 8
    let clockRoom: CGFloat = standing.isEmpty ? 64 : 80
    let readingRoom = min(224, floor(height * 0.30)) + (standing.isEmpty ? 0 : 34)
    let queueRoom = min(available - clockRoom, max(26, available - readingRoom))
    let canQueue = home && !needsAccount && !toManager && !queueBar.isEmpty && queueRoom >= 26
    let waits = canQueue ? queueBar.preferredHeight(maxWidth: cw, maxHeight: queueRoom) + 8 : 0
    queueBar.isHidden = waits == 0
    let free = height - y - 151 - extra - regionExtra - topBarReserve - leastCard - waits
    let stands = standing.arrange(width: cw, free: home && !needsAccount ? free - 8 : 0, names: !approvalCard.isHidden)
    standingReserve = (stands > 0 ? stands + 8 : 0) + waits
    let center = x + stage.bounds.midX, trayRoom = free + waits - standingReserve
    let trayUsed = layoutTasks(width: cw, center: center, height: height, room: trayRoom, visible: home && !needsAccount)
    arrangedTray = TrayLayout(width: cw, center: center, height: height, room: trayRoom, visible: home && !needsAccount, used: trayUsed)
    let bottom = height - trayUsed
    let cardTakesBox = !approvalCard.isHidden && free < 0
    // The request takes what it needs while some of the conversation still shows, and scrolls after that.
    let boxHeight = cardTakesBox ? 0 : 101 + extra + regionExtra
    let approvalRoom = bottom - y - 50 - boxHeight - topBarReserve - standingReserve - 8 - 64
    approvalReserve = approvalCard.isHidden ? 0 : approvalCard.height(width: cw, room: approvalRoom, pane: bottom - y - 16) + 8
    let chatHeight = max(1, bottom - y - 50 - boxHeight - topBarReserve - standingReserve - approvalReserve)
    // Another height or width of the window, and groups that come and go, leave the reader where they were:
    // at the latest message, or at the one they read. Taken before the frame changes, which moves the end away.
    // A newly arriving turn is for layoutMessages.
    let place = readingPlace, wasRead = displayedWidth > 0 && displayedWidth == scroll.contentSize.width && !atLatest
    scroll.frame = NSRect(x: 0, y: 0, width: stage.bounds.width, height: chatHeight)
    conversationHead.frame = NSRect(x: 0, y: 0, width: stage.bounds.width, height: ConversationEdge.height)
    conversationFoot.frame = conversationHead.frame.offsetBy(dx: 0, dy: max(0, chatHeight - ConversationEdge.height))
    if home && !empty {
      layoutMessages()
      restore(place, width: scroll.contentSize.width)
      restoreAnchor()
      // The row of pills comes and goes above the conversation: what one reads keeps its place in the window.
      if wasRead, let before = arrangedTop, before != y { scrollConversation(by: y - before) }
    }
    arrangedTop = y
    jump.frame = NSRect(x: stage.bounds.midX - 12, y: scroll.frame.maxY + 2, width: 24, height: 24)
    jump.layer?.backgroundColor = NSColor.controlBackgroundColor.cgColor
    updateJump()
    let cx = stage.bounds.midX, cy = scroll.frame.midY + 38
    let greeting = NSRect(x: 12, y: 0, width: max(0, stage.bounds.width - 24), height: 400)
    let greetingHeight = max(36, ceil(project.cell?.cellSize(forBounds: greeting).height ?? 36))
    project.frame = NSRect(x: 12, y: cy - 25 - greetingHeight, width: greeting.width, height: greetingHeight)
    line.frame = NSRect(x: 14, y: cy - 23, width: max(0, stage.bounds.width - 28), height: 20)
    // A request that takes the place of the box, or had the keyboard itself, gives the cursor back.
    let typed = cardTakesBox && !composer.isHidden && input.currentEditor() != nil
    composer.isHidden = !home || needsAccount || cardTakesBox
    if typed {
      input.window?.makeFirstResponder(nil)
      cardTookCursor = true
    } else if !cardTakesBox, cardTookCursor {
      cardTookCursor = false
      if !composer.isHidden, let host = input.window, host.firstResponder === host { host.makeFirstResponder(input) }
    }
    signInPlace.isHidden = !home || signInPlace.accounts == nil
    notice.isHidden = !home
    let centered = floor(bottom * 0.46) - (extra + regionExtra) / 2
    let welcome = empty && begins && !sending && standingReserve == 0 && topBarReserve == 0 &&
      approvalCard.isHidden && bottom >= 525 && centered >= y + 47 + greetingHeight &&
      centered + boxHeight + 16 <= bottom
    let composerY = welcome ? centered : bottom - 117 - extra - regionExtra
    if welcome {
      // The notice has its own line between these two and the field.
      project.frame.origin.y = composerY - y - 47 - greetingHeight
      line.frame.origin.y = composerY - y - 44
    }
    project.isHidden = !empty || !welcome && chatHeight < 2 * (greetingHeight - 13)
    line.isHidden = project.isHidden
    let moved = landing != welcome
    landing = welcome
    composer.frame = NSRect(x: x + cx - cw/2, y: composerY, width: cw, height: 101 + extra + regionExtra)
    let offerGoal = welcome && planAvailable && !composer.isHidden && planMenu.plan == nil &&
      composer.frame.maxY + 45 <= bottom
    planMenu.placeStart(under: offerGoal ? composer.frame : nil)
    if !signInPlace.isHidden {
      let inset = welcome ? max(0, floor((cw - 560) / 2)) : 0
      signInPlace.place(composer.frame.insetBy(dx: inset, dy: 0))
    }
    placeAssistant()
    let barEdge = cardTakesBox ? composer.frame.maxY + 8 : composer.frame.minY
    #if SYNTH_NOTEBOOK
    if monitorsReserve > 0 {
      monitorsBar.frame = NSRect(x: composer.frame.minX, y: barEdge - monitorsSize.height - 6, width: monitorsSize.width, height: monitorsSize.height)
    } else {
      monitorsBar.frame = .zero
    }
    if subagentsReserve > 0 {
      subagentsBar.frame = NSRect(x: composer.frame.minX, y: barEdge - monitorsReserve - subagentsSize.height - 6, width: subagentsSize.width, height: subagentsSize.height)
    } else {
      subagentsBar.frame = .zero
    }
    #endif
    let above = barEdge - topBarReserve - approvalReserve
    approvalCard.frame = NSRect(x: composer.frame.minX, y: above, width: cw, height: max(0, approvalReserve - 8))
    if stands > 0 { standing.frame = NSRect(x: composer.frame.minX, y: above - 6 - stands, width: cw, height: stands).offsetBy(dx: 0, dy: -waits) }
    if waits > 0 { queueBar.frame = NSRect(x: composer.frame.minX, y: above - waits, width: cw, height: waits - 8) }
    if moved {
      appear(composer)
      if welcome { appear(project) }
    }
    let reviewing = showsOutbox
    let hasAction = reviewing || readAgain || (!offline && (canRetryRead || isUnconnected))
    reconnect.isHidden = !home || !hasAction || recording || sending
    let retryTitle = reviewing ? "Outbox" : (canRetryRead ? "Retry" : "Reconnect")
    if reconnect.title != retryTitle {
      reconnect.title = retryTitle
      reconnect.setAccessibilityLabel(canRetryRead ? "Retry opening this thread" : retryTitle)
    }
    reconnect.setAccessibilityIdentifier(reviewing ? "thread.outbox" : (canRetryRead ? "thread.open.retry" : "thread.reconnect"))
    let gap: CGFloat = hasAction ? 88 : 0
    notice.alignment = hasAction ? .right : .center
    let messageWidth = hasAction ? min(cw - gap, (cw + notice.intrinsicContentSize.width - gap) / 2) : cw
    notice.frame = NSRect(x: composer.frame.minX, y: above - standingReserve - 24, width: messageWidth, height: 20)
    reconnect.frame = NSRect(x: notice.frame.maxX + 6, y: notice.frame.minY - 4, width: 80, height: 24)
    composer.effectiveAppearance.performAsCurrentDrawingAppearance {
      composer.layer?.backgroundColor = WorkspaceType.surface.cgColor
    }
    composer.showEdge()
    attachmentStrip.frame = NSRect(x: 16, y: 10, width: max(0, cw - 32), height: filesHeight)
    #if SYNTH_NOTEBOOK
    textRegionChipBar.isHidden = regionH <= 0
    textRegionChipBar.frame = NSRect(x: 16, y: 10 + filesHeight, width: max(0, cw - 32), height: regionH)
    #endif
    input.frame = NSRect(x: 16, y: 17 + regionExtra, width: max(0, cw - 32), height: 37 + extra)
    pendingHint.isHidden = !input.isHidden
    pendingHint.stringValue = input.placeholderString ?? ""
    pendingHint.frame = input.frame
    let rowY = 55 + extra + regionExtra
    plus.frame = NSRect(x: 9, y: rowY, width: 31, height: 34)
    shield.frame = NSRect(x: 43, y: rowY + 9, width: 15, height: 16)
    let policyWidth = min(110, ceil(access.intrinsicContentSize.width) + 4)
    let modelWidth = ceil(modelLabel.intrinsicContentSize.width) + 6
    composerChip?.isHidden = current == nil || toManager
    #if SYNTH_NOTEBOOK
    if let notebook = composerChip as? NotebookConnectionChip, notebook.unshared { notebook.isHidden = true }
    #endif
    let folderFloor = folderChip.folder == nil || toManager ? 0 : ExtraFolderChip.floor
    // Beside a folder in the narrowest box the notebook's mark goes, so that the model keeps a name.
    if folderFloor > 0, cw - 92 - 66 - folderFloor - 32 < min(modelWidth, 60) { composerChip?.isHidden = true }
    let chipFloor: CGFloat = (composerChip?.isHidden == false ? 32 : 0) + folderFloor
    // The model keeps its name the longest: the words of the notebook go first, then those of the permissions.
    let isTight = cw < 170 + policyWidth + modelWidth + chipFloor
    // No permission label until the runtime reports the mode: the shield alone, never a blank label.
    access.isHidden = access.stringValue.isEmpty || isTight && !(isOff && !toManager)
    access.frame = NSRect(x: 62, y: rowY + 9, width: policyWidth, height: 18)
    permissionButton.frame = NSRect(x: 38, y: rowY, width: 25 + (access.isHidden ? 0 : policyWidth), height: 34)
    var left: CGFloat = access.isHidden ? 66 : 74 + policyWidth
    #if SYNTH_NOTEBOOK
    workspaceAccessButton.isEnabled = link != .opening
    if !toManager, !workspaceGrantRoot.isEmpty, !workspaceGrants.isEmpty, let workspaceCaption {
      // Keep the model and its provider readable. The plus menu retains access at the narrowest sizes.
      let room = cw - 92 - left - modelWidth - chipFloor - 4
      left += workspaceCaption.place(workspaceAccessButton, x: left, y: rowY, room: room)
    } else {
      workspaceAccessButton.isHidden = true
    }
    #endif
    let span = max(0, min(modelWidth, cw - 92 - left - chipFloor))
    modelLabel.frame = NSRect(x: cw - 92 - span, y: rowY, width: span, height: 34)
    left += folderChip.place(x: left, y: rowY, room: modelLabel.frame.minX - left - (chipFloor - folderFloor), shown: !toManager)
    if let chip = composerChip {
      let room = max(0, modelLabel.frame.minX - left - 8)
      chip.iconOnly = isTight || room < chip.wordsWidth + 40
      chip.frame = NSRect(x: left, y: rowY, width: min(room, chip.iconOnly ? 28 : chip.wordsWidth), height: 34)
    }
    microphone.frame = NSRect(x: cw - 86, y: rowY, width: 36, height: 34)
    submit.frame = NSRect(x: cw - 48, y: rowY - 3, width: 40, height: 40)
    agents.frame = NSRect(x: width, y: top, width: railWidth, height: height - top)
    let chatting = hasRail && sideID != nil
    let inspectingAutomation = hasRail && !chatting && selectedAutomationID != nil
    let inspectingResearch = hasRail && !chatting && !inspectingAutomation && activeResearchSurface != nil
    let inspectingPortals = hasRail && !chatting && !inspectingAutomation && !inspectingResearch && portalsOpen
    let inspectingWorkflow = hasRail && !chatting && !inspectingAutomation && !inspectingResearch && !inspectingPortals && chautauquaOpen
    agents.isHidden = !hasRail || chatting || inspectingAutomation || inspectingResearch || inspectingPortals || inspectingWorkflow
    chautauqua.isHidden = !inspectingWorkflow
    if inspectingWorkflow { chautauqua.frame = NSRect(x: width, y: y, width: railWidth, height: max(1, height - y)) }
    automationDetail.isHidden = !inspectingAutomation
    closeAutomation.isHidden = !inspectingAutomation
    researchPanel.isHidden = !inspectingResearch
    closeResearch.isHidden = !inspectingResearch
    portalsPanel.isHidden = !inspectingPortals
    closePortals.isHidden = !inspectingPortals
    if inspectingAutomation {
      closeAutomation.frame = NSRect(x: width + railWidth - 40, y: 9, width: 28, height: 28)
      agentTitle.frame = NSRect(x: width + 20, y: 15, width: railWidth - 68, height: 20)
      automationDetail.frame = NSRect(x: width, y: top, width: railWidth, height: max(1, height - top))
      automationDetail.layoutSubtreeIfNeeded()
    } else if inspectingResearch {
      closeResearch.frame = NSRect(x: width + railWidth - 40, y: 9, width: 28, height: 28)
      agentTitle.frame = NSRect(x: width + 20, y: 15, width: railWidth - 68, height: 20)
      researchPanel.frame = NSRect(x: width, y: top, width: railWidth, height: max(1, height - top))
      researchPanel.layoutSubtreeIfNeeded()
    } else if inspectingPortals {
      closePortals.frame = NSRect(x: width + railWidth - 40, y: 9, width: 28, height: 28)
      agentTitle.frame = NSRect(x: width + 20, y: 15, width: railWidth - 68, height: 20)
      portalsPanel.frame = NSRect(x: width, y: top, width: railWidth, height: max(1, height - top))
      portalsPanel.layoutSubtreeIfNeeded()
    }
    if !chatting && playbookPanel.isShown { playbookPanel.close() }
    for v in [history, sideRule, sideStatus, sideBox, back, stateScroll, stateToggle, stateReason, recoverAgent, switchAgent, playbookButton, stopAgent, agentSettings] as [NSView] {
      v.isHidden = !chatting
    }
    if chatting {
      back.frame = NSRect(x: width + railWidth - 40, y: 9, width: 28, height: 28)
      let historyY = arrangeAgentState(left: width, top: top, available: height - top)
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
    guard let field = notification.object as? NSTextField, field === input || field === sideInput else { return }
    onDraftsChange()
    if field === input {
      steeringDraftRevision &+= 1
      if toManager { onManagerDraftChange() }
      assistant.textChanged()
      updateMainDraft()
      if readAgain || reconnect.title == "Outbox" || showsOutbox {
        if notice.stringValue == "Delivery paused" || notice.stringValue == "Delivery unconfirmed" || delivery != nil {
          notice.stringValue = restingNotice
        }
        root.needsLayout = true
      }
    } else {
      updateSideDraft()
      sideWordsChanged()
    }
    if draftHeightChanged(field) { arrange() }
    else if field === input && placedEmpty != input.stringValue.isEmpty { placeComposerActions() }
  }

  /// Words that changed are not the ones that were refused.
  private func sideWordsChanged() {
    if let sidePanel { outbox.say(nil, in: sidePanel) }
    if sideNote.words != sideStatus.stringValue { arrange() }
  }

  /// The field of an agent that takes no more messages goes once it is empty and left.
  func controlTextDidEndEditing(_ notification: Notification) {
    if notification.object as? NSControl === input { assistant.close() }
    guard notification.object as? NSControl === sideInput, openNode?.route?.refusal != nil else { return }
    DispatchQueue.main.async { [weak self] in self?.arrange() }
  }

  func control(_ control: NSControl, textView: NSTextView, doCommandBy command: Selector) -> Bool {
    guard control === input || control === sideInput, !textView.hasMarkedText() else { return false }
    if command == #selector(NSResponder.cancelOperation(_:)), control === sideInput { leavePanel(); return true }
    if control === input, assistant.takes(command) { return true }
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
