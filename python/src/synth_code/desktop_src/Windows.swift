import AppKit

extension NSEvent {
  /// The person acts on what the event reaches. A pointer that only passes over it does not.
  var isUse: Bool {
    switch type {
    case .leftMouseDown, .rightMouseDown, .otherMouseDown, .scrollWheel, .keyDown: true
    default: false
    }
  }
}

@MainActor
final class UtilityWindow: NSPanel {
  var escape: () -> Void = {}
  /// What Close does here. Without it, the same as Escape.
  var putAway: (() -> Void)?
  var revealShortcut: Shortcut.Choice?
  var onRevealShortcut: (() -> Void)?
  var onKeyEquivalent: ((NSEvent) -> Bool)?
  /// The person clicked, scrolled or typed in this window. A window that only became key was not used.
  var onUse: (() -> Void)?
  /// A key event the window's owner takes before the field editor sees it (true = consumed).
  var onKeyDown: ((NSEvent) -> Bool)?

  override var canBecomeKey: Bool { true }
  override var canBecomeMain: Bool { false }
  /// While an input method composes a word, Escape belongs to it.
  private var composing = false
  override func cancelOperation(_ sender: Any?) { if !composing { escape() } }

  /// These windows have no close button, so AppKit alone would refuse the Close of the menu.
  override func performClose(_ sender: Any?) { (putAway ?? escape)() }
  override func validateMenuItem(_ item: NSMenuItem) -> Bool {
    item.action == #selector(NSWindow.performClose(_:)) || super.validateMenuItem(item)
  }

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
    if event.isUse { onUse?() }
    // Repeating the reveal shortcut while editing must never modify a draft.
    if revealShortcut?.matches(event) == true {
      onRevealShortcut?()
      return
    }
    if event.type == .keyDown && onKeyDown?(event) == true { return }
    if event.type == .keyDown && event.keyCode == 53 {
      composing = (firstResponder as? NSTextView)?.hasMarkedText() == true
      defer { composing = false }
      if composing { super.sendEvent(event) } else { escape() }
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
    autorecalculatesKeyViewLoop = true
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
  styled(NSTextField(labelWithString: text), secondary: secondary)
}

/// A line of words that lies over other controls. While it says nothing, a click goes to what is under it.
final class NoticeLine: NSTextField {
  override func hitTest(_ point: NSPoint) -> NSView? { stringValue.isEmpty ? nil : super.hitTest(point) }
}

@MainActor
func styled<Field: NSTextField>(_ field: Field, secondary: Bool) -> Field {
  field.font = .systemFont(ofSize: secondary ? 12 : 14, weight: secondary ? .regular : .semibold)
  field.textColor = secondary ? WorkspaceType.muted : .labelColor
  field.lineBreakMode = .byTruncatingMiddle
  field.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
  return field
}

@MainActor
protocol WorkspaceKeyboardNavigation: AnyObject {}

/// Keeps the size and place of a window from one start to the next.
@MainActor
final class WindowPlace: NSObject {
  private weak var window: NSWindow?
  private let defaults: UserDefaults
  private let key: String

  /// Nil without a usable frame. SCREENS are the parts of the displays that a window can stand in, the main one first.
  static func fitted(_ frame: NSRect, minimum: NSSize, screens: [NSRect]) -> NSRect? {
    guard [frame.minX, frame.minY, frame.width, frame.height].allSatisfy(\.isFinite),
      frame.width >= minimum.width, frame.height >= minimum.height, let main = screens.first else { return nil }
    func shared(_ screen: NSRect) -> CGFloat { let part = screen.intersection(frame); return part.width * part.height }
    let best = screens.max { shared($0) < shared($1) } ?? main
    let screen = shared(best) > 0 ? best : main
    let size = NSSize(width: min(frame.width, screen.width), height: min(frame.height, screen.height))
    return NSRect(x: min(max(frame.minX, screen.minX), screen.maxX - size.width),
                  y: min(max(frame.minY, screen.minY), screen.maxY - size.height), width: size.width, height: size.height)
  }

  init(_ window: NSWindow, in defaults: UserDefaults, key: String) {
    (self.window, self.defaults, self.key) = (window, defaults, key)
    super.init()
    for name in [NSWindow.didMoveNotification, NSWindow.didResizeNotification] {
      NotificationCenter.default.addObserver(self, selector: #selector(remember), name: name, object: window)
    }
  }

  /// Whether the window stands where it was left.
  func restore(screens: [NSRect] = NSScreen.screens.map(\.visibleFrame)) -> Bool {
    guard let window, let saved = defaults.string(forKey: key),
      let frame = Self.fitted(NSRectFromString(saved), minimum: window.minSize, screens: screens) else { return false }
    window.setFrame(frame, display: false)
    return true
  }

  @objc private func remember() {
    guard let window, !window.styleMask.contains(.fullScreen) else { return }
    defaults.set(NSStringFromRect(window.frame), forKey: key)
  }
}

@MainActor
final class Button: AccentButton {
  override var acceptsFirstResponder: Bool {
    if window is WorkspaceKeyboardNavigation { return isEnabled && !isHiddenOrHasHiddenAncestor }
    return super.acceptsFirstResponder
  }

  override var canBecomeKeyView: Bool {
    if window is WorkspaceKeyboardNavigation { return acceptsFirstResponder && !visibleRect.isEmpty }
    return super.canBecomeKeyView
  }

  override func drawFocusRingMask() {
    if window is WorkspaceKeyboardNavigation { NSBezierPath(roundedRect: bounds, xRadius: 5, yRadius: 5).fill() }
    else { super.drawFocusRingMask() }
  }

  private var actionBlock: () -> Void
  private var copyRevision = 0

  /// Confirm the actual pasteboard write in the same footprint as the action.
  static func copying(_ label: String, icon: Bool = false, write: @escaping () -> Bool) -> Button {
    weak var target: Button?
    let button = Button(label) {
      guard let target else { return }
      let success = write()
      target.copyRevision += 1
      let revision = target.copyRevision
      let response = success ? "Copied" : "Copy failed"
      if icon {
        target.symbol(success ? "checkmark" : "exclamationmark.triangle", help: response, size: 13,
                      tint: success ? StateTone.accent.color : StateTone.err.color)
      } else { target.title = response }
      target.setAccessibilityLabel(response)
      DispatchQueue.main.asyncAfter(deadline: .now() + 1.6) { [weak target] in
        guard let target, revision == target.copyRevision else { return }
        if icon { target.symbol("doc.on.doc", help: label, size: 13) } else { target.title = label }
        target.setAccessibilityLabel(label)
      }
    }
    target = button
    if icon { button.symbol("doc.on.doc", help: label, size: 13) }
    return button
  }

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

  /// A new title makes AppKit draw the symbol over the title, also where the button shows its symbol alone.
  override var title: String {
    get { super.title }
    set {
      let place = imagePosition
      super.title = newValue
      if place == .imageOnly { imagePosition = place }
    }
  }

  func symbol(_ name: String, help: String, size: CGFloat, tint: NSColor = WorkspaceType.muted) {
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

/// Whose words a conversation shows. Without an agent it is not known who wrote them.
struct ReplySource: Equatable {
  let agent: String?
  let conversation: Destination
  /// All of the message, so that its name is made only when a part of it is copied.
  let message: String
}

/// Agent text that can be selected and may hold links. The agent chooses the words of a link, so a
/// web address opens only after its full text was on screen. A workspace file is shown in Finder:
/// opening it could run it.
@MainActor
final class ReplyField: NSTextField {
  struct Actions {
    var ask: @MainActor (_ address: URL, _ window: NSWindow?, _ open: @escaping @MainActor () -> Void) -> Void
    var open: @MainActor (URL) -> Void
    var reveal: @MainActor (URL) -> Void

    @MainActor static let system = Actions(
      ask: { address, window, open in
        let alert = Dialog()
        alert.messageText = "Open \(address.host ?? "link")?"
        alert.informativeText = address.absoluteString
        alert.addButton(withTitle: "Cancel")
        alert.addButton(withTitle: "Open")
        guard let window else {
          if alert.runModal() == .alertSecondButtonReturn { open() }
          return
        }
        alert.beginSheetModal(for: window) { if $0 == .alertSecondButtonReturn { open() } }
      },
      open: { NSWorkspace.shared.open($0) },
      reveal: { NSWorkspace.shared.activateFileViewerSelecting([$0]) })
  }

  var actions = Actions.system
  /// Nil for what the person wrote.
  var source: ReplySource?

  @discardableResult
  func copy(_ text: String, to pasteboard: NSPasteboard = .general) -> Bool {
    Self.copy(text, source: source, to: pasteboard)
  }

  static func copy(_ text: String, source: ReplySource?, to pasteboard: NSPasteboard = .general) -> Bool {
    pasteboard.clearContents()
    guard pasteboard.setString(text, forType: .string) else { return false }
    if let source, let mark = ReplyEditor.mark { pasteboard.setString(mark.name(text, source), forType: mark.type) }
    return true
  }

  override init(frame: NSRect) {
    super.init(frame: frame)
    wantsLayer = true
    layerContentsRedrawPolicy = .onSetNeedsDisplay
  }

  required init?(coder: NSCoder) {
    super.init(coder: coder)
    wantsLayer = true
    layerContentsRedrawPolicy = .onSetNeedsDisplay
  }

  override class var cellClass: AnyClass? {
    get { ReplyCell.self }
    set { super.cellClass = newValue }
  }

  /// Read with each formula in words. It is copied in its source.
  override func accessibilityValue() -> String? { FormulaText.source(of: attributedStringValue, \.spoken) }

  override var attributedStringValue: NSAttributedString {
    get { super.attributedStringValue }
    set {
      super.attributedStringValue = newValue
      if let refusals = newValue.refusals { toolTip = refusals }
    }
  }

  /// The field editor asks its field first. Returning true keeps AppKit from opening the link itself.
  @objc(textView:clickedOnLink:atIndex:)
  func textView(_ textView: NSTextView, clickedOnLink link: Any, at charIndex: Int) -> Bool {
    guard let url = link as? URL else { return true }
    if url.isFileURL {
      actions.reveal(url)
    } else if ["http", "https"].contains(url.scheme?.lowercased()) {
      let actions = actions
      actions.ask(url, window) { actions.open(url) }
    }
    return true
  }
}

/// Gives agent text an editor of its own, whose copy holds formulas as they were written.
/// Caches shaped glyph runs in an NSLayoutManager so scrolling never re-runs CoreText shaping.
extension NSAttributedString.Key {
  /// The ground behind `code` in a reply. `ReplyLayout` draws it.
  static let codeGround = NSAttributedString.Key("ai.usesynth.code.code-ground")
}

/// Draws the ground of `code` as tall as its letters on every line. AppKit's own background is as tall as the
/// line with its spacing, so one word stands in a tall box and a wrapped command in an uneven block.
final class ReplyLayout: NSLayoutManager {
  static var codeFont: NSFont { NSFont.monospacedSystemFont(ofSize: 12, weight: .regular) }
  private static let margin = NSSize(width: 2, height: 1.5)

  /// One box for each line that `code` in GLYPHS stands on, in the container's own places.
  func codeGrounds(in glyphs: NSRange) -> [NSRect] {
    guard let text = textStorage, glyphs.length > 0 else { return [] }
    var boxes = [NSRect]()
    let shown = characterRange(forGlyphRange: glyphs, actualGlyphRange: nil)
    text.enumerateAttribute(.codeGround, in: shown) { value, characters, _ in
      guard value != nil else { return }
      let code = glyphRange(forCharacterRange: characters, actualCharacterRange: nil)
      enumerateLineFragments(forGlyphRange: code) { line, _, container, lineGlyphs, _ in
        var part = NSIntersectionRange(code, lineGlyphs)
        // A line that ends in a space does not show it.
        while part.length > 0, self.isBlank(self.characterIndexForGlyph(at: NSMaxRange(part) - 1), in: text) { part.length -= 1 }
        guard part.length > 0 else { return }
        let across = self.boundingRect(forGlyphRange: part, in: container)
        let baseline = line.minY + self.location(forGlyphAt: part.location).y
        let font = Self.codeFont
        boxes.append(NSRect(x: across.minX, y: baseline - font.ascender, width: across.width, height: font.ascender - font.descender)
          .insetBy(dx: -Self.margin.width, dy: -Self.margin.height))
      }
    }
    return boxes
  }

  private func isBlank(_ index: Int, in text: NSTextStorage) -> Bool {
    let unit = (text.string as NSString).character(at: index)
    return unit == 0x20 || unit == 0x0A
  }

  override func drawBackground(forGlyphRange glyphs: NSRange, at origin: NSPoint) {
    NSColor.labelColor.withAlphaComponent(0.06).setFill()
    for box in codeGrounds(in: glyphs) {
      NSBezierPath(roundedRect: box.offsetBy(dx: origin.x, dy: origin.y), xRadius: 3, yRadius: 3).fill()
    }
    super.drawBackground(forGlyphRange: glyphs, at: origin)
  }
}

final class ReplyCell: NSTextFieldCell {
  /// The editor's text. A text view with a layout of its own does not keep it.
  private let edited = NSTextStorage()

  private lazy var editor: ReplyEditor = {
    let layout = ReplyLayout(), container = NSTextContainer()
    edited.addLayoutManager(layout)
    layout.addTextContainer(container)
    let editor = ReplyEditor(frame: .zero, textContainer: container)
    editor.isFieldEditor = true
    editor.linkTextAttributes = ReplyEditor.link.merging([.cursor: NSCursor.pointingHand]) { $1 }
    return editor
  }()

  private struct LayoutCache {
    let storage: NSTextStorage
    let layout: NSLayoutManager
    let container: NSTextContainer
    let glyphRange: NSRange
    let usedSize: NSSize
    let width: CGFloat
    let maxLines: Int
    let lineBreakMode: NSLineBreakMode
    let appearance: NSAppearance.Name?
  }

  private var layoutCache: LayoutCache?

  override var attributedStringValue: NSAttributedString {
    didSet { layoutCache = nil }
  }

  override var stringValue: String {
    didSet { layoutCache = nil }
  }

  override var font: NSFont? {
    didSet { layoutCache = nil }
  }

  override var textColor: NSColor? {
    didSet { layoutCache = nil }
  }

  override var lineBreakMode: NSLineBreakMode {
    didSet { layoutCache = nil }
  }

  override func copy(with zone: NSZone? = nil) -> Any {
    let copied = super.copy(with: zone)
    if let cell = copied as? ReplyCell { cell.layoutCache = nil }
    return copied
  }

  override func fieldEditor(for controlView: NSView) -> NSTextView? { editor }

  private func cachedLayout(width: CGFloat, maxLines: Int, appearance: NSAppearance.Name?) -> LayoutCache {
    let clampedWidth = max(1, width)
    if let existing = layoutCache,
       abs(existing.width - clampedWidth) <= 0.5,
       existing.maxLines == maxLines,
       existing.lineBreakMode == lineBreakMode,
       existing.appearance == appearance {
      return existing
    }
    let source = attributedStringValue
    let mutable = NSMutableAttributedString(attributedString: source)
    let whole = NSRange(location: 0, length: mutable.length)
    if whole.length > 0 {
      // AppKit draws a link in the system's blue whatever color it was given; strip .link for resting draw.
      if source.containsLink { mutable.removeAttribute(.link, range: whole) }
      let fallbackFont = font ?? NSFont.systemFont(ofSize: NSFont.systemFontSize)
      let fallbackColor = textColor ?? .labelColor
      mutable.enumerateAttributes(in: whole, options: []) { attrs, range, _ in
        if attrs[.font] == nil {
          mutable.addAttribute(.font, value: fallbackFont, range: range)
        }
        if attrs[.foregroundColor] == nil {
          mutable.addAttribute(.foregroundColor, value: fallbackColor, range: range)
        }
      }
    }
    let storage = NSTextStorage(attributedString: mutable)
    let layout = ReplyLayout()
    layout.allowsNonContiguousLayout = false
    let container = NSTextContainer(size: NSSize(width: clampedWidth, height: .greatestFiniteMagnitude))
    container.lineFragmentPadding = 2
    container.lineBreakMode = lineBreakMode
    container.maximumNumberOfLines = maxLines
    layout.addTextContainer(container)
    storage.addLayoutManager(layout)
    layout.ensureLayout(for: container)
    let glyphRange = layout.glyphRange(for: container)
    let used = layout.usedRect(for: container).size
    let built = LayoutCache(
      storage: storage,
      layout: layout,
      container: container,
      glyphRange: glyphRange,
      usedSize: NSSize(width: ceil(used.width), height: ceil(used.height)),
      width: clampedWidth,
      maxLines: maxLines,
      lineBreakMode: lineBreakMode,
      appearance: appearance
    )
    layoutCache = built
    return built
  }

  override func cellSize(forBounds rect: NSRect) -> NSSize {
    guard wraps && !usesSingleLineMode && rect.width > 8 && rect.width < 50_000 else {
      return super.cellSize(forBounds: rect)
    }
    let maxLines = (controlView as? NSTextField)?.maximumNumberOfLines ?? 0
    let appearance = controlView?.effectiveAppearance.name ?? NSApp?.effectiveAppearance.name
    let cache = cachedLayout(width: rect.width, maxLines: maxLines, appearance: appearance)
    return NSSize(width: min(rect.width, cache.usedSize.width), height: min(rect.height, cache.usedSize.height))
  }

  override func drawInterior(withFrame cellFrame: NSRect, in controlView: NSView) {
    guard (controlView as? NSControl)?.currentEditor() == nil else {
      return super.drawInterior(withFrame: cellFrame, in: controlView)
    }
    let rect = titleRect(forBounds: cellFrame)
    guard rect.width > 1 && rect.height > 1 else { return }
    let maxLines = (controlView as? NSTextField)?.maximumNumberOfLines ?? 0
    let cache = cachedLayout(width: rect.width, maxLines: maxLines, appearance: controlView.effectiveAppearance.name)
    guard cache.glyphRange.length > 0 else { return }
    let origin = rect.origin
    cache.layout.drawBackground(forGlyphRange: cache.glyphRange, at: origin)
    cache.layout.drawGlyphs(forGlyphRange: cache.glyphRange, at: origin)
  }
}

private extension NSAttributedString {
  var containsLink: Bool {
    var found = false
    enumerateAttribute(.link, in: NSRange(location: 0, length: length)) { value, _, stop in
      if value != nil { (found, stop.pointee) = (true, true) }
    }
    return found
  }
}

final class ReplyEditor: NSTextView {
  /// How a link looks, at rest and while the text around it is selected.
  static var link: [NSAttributedString.Key: Any] {
    [.foregroundColor: StateTone.accent.color, .underlineStyle: NSUnderlineStyle.single.rawValue]
  }

  private var selected: NSAttributedString? {
    guard let text = textStorage, selectedRange().length > 0 else { return nil }
    return text.attributedSubstring(from: selectedRange())
  }

  /// A picture means nothing in another app: a selection with a formula is copied as text only.
  override var writablePasteboardTypes: [NSPasteboard.PasteboardType] {
    let types = selected?.containsAttachments == true ? [.string] : super.writablePasteboardTypes
    return selected == nil ? types : types + [Self.dragType] + (source == nil ? [] : [Self.mark?.type].compactMap { $0 })
  }

  /// The type and the name that let the notebook know copied words again. Another app learns nothing from them.
  static var mark: (type: NSPasteboard.PasteboardType, name: (_ words: String, _ source: ReplySource) -> String)?

  private var source: ReplySource? { ((delegate as AnyObject?) as? ReplyField)?.source }

  /// Marks words of the conversation, for a page of the notebook that they are dragged to.
  static let dragType = NSPasteboard.PasteboardType("ai.usesynth.code.conversation-text")

  override func writeSelection(to pasteboard: NSPasteboard, type: NSPasteboard.PasteboardType) -> Bool {
    if let mark = Self.mark, type == mark.type {
      guard let selected, let source else { return false }
      return pasteboard.setString(mark.name(FormulaText.source(of: selected), source), forType: type)
    }
    guard let selected, type == Self.dragType || type == .string && selected.containsAttachments else {
      return super.writeSelection(to: pasteboard, type: type)
    }
    return pasteboard.setString(FormulaText.source(of: selected), forType: type)
  }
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
  nonisolated static let widest: CGFloat = 704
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
  private(set) lazy var pillButton: Button = Button("Keep as pill") { [weak self] in
    guard let self else { return }
    self.pillMenu().popUp(positioning: nil, at: NSPoint(x: 0, y: self.pillButton.bounds.maxY + 2), in: self.pillButton)
  }
  var onKeepAsPill: (_ face: PillFace, _ floating: Bool) -> Void = { _, _ in }
  let choices = NSStackView()
  private let error = label("", secondary: true)
  private var lastPosition: PanelLayout?
  private var lastReport: Object = [:]
  private var compact = false
  private var room = Floating.widest
  private var file: ResultFile?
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
    pillButton.symbol("capsule", help: "Keep as pill", size: 11, tint: Ink.muted)
    pillButton.widthAnchor.constraint(equalToConstant: 24).isActive = true
    for control in [pinButton, sourceButton, pillButton, hideButton, dismiss] { control.heightAnchor.constraint(equalToConstant: 24).isActive = true }
    hideButton.toolTip = "Hide panel (Esc)"
    hideButton.setContentCompressionResistancePriority(.required, for: .horizontal)
    for control in [pinButton, sourceButton, hideButton] {
      control.controlSize = .small
      control.font = .systemFont(ofSize: 11, weight: .medium)
    }
    let controls = stack(
      [heading, NSView(), pinButton, sourceButton, pillButton, hideButton, dismiss], spacing: 6)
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

  func pillMenu() -> NSMenu {
    let menu = NSMenu()
    PillMenu.addKeep(to: menu) { [weak self] floating in
      guard let self, let kind = PanelKind(rawValue: self.lastReport["panel"] as? String ?? "") else { return }
      self.onKeepAsPill(kind.pillFace(self.lastReport), floating)
    }
    return menu
  }

  private func pin() {
    invoke(lastReport["pinned"] as? Bool == true ? "follow" : "pin", [:])
  }

  /// Puts REPORT into the panel; `show` places the panel on a screen.
  func fill(_ report: Object, lines: [String], narrow: Bool, within: CGFloat = widest) {
    let hash = report["frame"] as? String
    lastReport = report
    if frame != hash || narrow != compact || within != room {
      compact = narrow
      room = within
      frame = hash
      let kind = PanelKind(rawValue: report["panel"] as? String ?? "") ?? .comparison
      let decision = kind == .question
      let title = kind.heading
      let result = SearchResult(report)
      heading.stringValue = title + (report["pinned"] as? Bool == true ? "   ·   Pinned" : "")
      heading.textColor = decision ? Ink.mint : Ink.lavender
      body.lineBreakMode = result?.wraps == true ? .byWordWrapping : .byClipping
      body.attributedStringValue = result?.text(Self.font) ?? styledLines(lines)
      error.isHidden = true
      configureActions(report, result: result)
      let widest = lines.reduce(CGFloat.zero) { width, line in
        max(width, (line as NSString).size(withAttributes: [.font: Self.font]).width)
      }
      let all = ceil(widest) + 8
      let width = result?.wraps == true ? min(all, min(within, Self.widest) - 2 * Self.inset) : all
      let cell = body.cell?.cellSize(forBounds: NSRect(x: 0, y: 0, width: width, height: 4_096))
      contentSize = NSSize(width: width, height: ceil(cell?.height ?? 0) + 2)
      body.setFrameSize(contentSize)
    }
  }

  /// The rows above and below the text.
  private var extra: CGFloat { 2 * Self.inset + 36 + (choices.isHidden ? 0 : 36) + (error.isHidden ? 0 : 26) }

  /// The size that shows all of the text, within the limits of a panel.
  var preferredSize: NSSize {
    let controls = choices.isHidden ? 0 : choices.fittingSize.width
    let width = min(Self.widest, max(460, max(controls, contentSize.width) + 2 * Self.inset))
    return NSSize(width: width, height: min(500, contentSize.height + extra))
  }

  /// Leaves the text what a panel of HEIGHT has for it.
  func fit(_ height: CGFloat) { viewportHeight.constant = max(1, height - extra) }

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
    fill(report, lines: lines, narrow: narrow, within: area.width)
    guard
      let layout = PanelLayout(
        display: target.stableName, area: area, preferred: preferredSize,
        x: position?["x"] as? Double ?? 0.92,
        y: position?["y"] as? Double ?? (ordinal.isMultiple(of: 2) ? 0.06 : 0.94))
    else {
      hide()
      return nil
    }
    fit(layout.frame.height)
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

  /// The person asked for the file of this result; VALUE is the part of it that the bridge read.
  func open(_ value: Object) {
    guard let opened = ResultFile(value) else { return notify("File unavailable") }
    file?.panel.orderOut(nil)
    file = opened
    opened.show()
  }

  func configureActions(_ report: Object, result: SearchResult? = nil) {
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
    for offer in result?.offers ?? [] {
      choices.addArrangedSubview(Button(offer.title) { [weak self] in self?.invoke(offer.act.rawValue, [:]) })
    }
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
    if actions.contains("retest"), let title = report["retest"] as? String {
      choices.addArrangedSubview(Button(title) { [weak self] in self?.invoke("retest", [:]) })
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
        if selected == id { select.bezelColor = StateTone.accent.color }
        choices.addArrangedSubview(select)
      }
    } else {
      let menu = NSPopUpButton()
      menu.setAccessibilityLabel("Visible cases")
      for (id, title) in zip(cases, titles) {
        // The button's own `addItem` drops an earlier case with the same name.
        let item = NSMenuItem(title: title, action: nil, keyEquivalent: "")
        item.toolTip = String(id.prefix(10))
        menu.menu?.addItem(item)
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
    if revision.isEmpty, request["text"] == nil, !draft.stringValue.isEmpty { sharedManagerDrafts[route] = nil; return }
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
