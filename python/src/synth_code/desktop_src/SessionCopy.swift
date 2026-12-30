import AppKit
import CryptoKit

/// What a session gives to the clipboard: its text, its folder, its name and its link.
@MainActor
enum SessionCopy {
  enum Kind: String, CaseIterable {
    case markdown, workingDirectory, sessionId, link

    var label: String {
      switch self {
      case .markdown: "Conversation as Markdown"
      case .workingDirectory: "Folder"
      case .sessionId: "Session ID"
      case .link: "Link to the session"
      }
    }

    init?(words: String) {
      switch words.lowercased() {
      case "", "text", "markdown", "md": self = .markdown
      case "folder", "dir", "cwd": self = .workingDirectory
      case "id", "session": self = .sessionId
      case "link", "deeplink", "url": self = .link
      default: return nil
      }
    }
  }

  static func copyToPasteboard(_ text: String) {
    let pasteboard = NSPasteboard.general
    pasteboard.clearContents()
    pasteboard.setString(text, forType: .string)
  }

  private static let scheme = "synth-code", place = "session"

  static func link(to thread: Destination) -> String { "\(scheme)://\(place)/\(thread.run)" }

  /// The session that URL names, and nothing else of it: a page of the web can open such an address too.
  static func run(in url: URL) -> String? {
    guard url.scheme?.lowercased() == scheme, url.host?.lowercased() == place, url.query == nil, url.pathComponents.count == 2,
          let run = url.pathComponents.last, run.range(of: "^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$", options: .regularExpression) != nil
    else { return nil }
    return run
  }
}

/// Only a completed Core reply can carry this reference. A clipped preview has no copy action of its own.
struct ReplyAddress: Equatable, Sendable {
  let seq: Int
  let digest: String

  init?(_ row: Object) {
    guard row["role"] as? String == "agent", row["recipient"] as? String == "core",
          row["streaming"] as? Bool != true,
          let digest = row["reply_sha256"] as? String, digest.utf8.count == 64,
          let seq = row["seq"] as? Int, seq > 0,
          digest.utf8.allSatisfy({ (48...57).contains($0) || (97...102).contains($0) }) else { return nil }
    self.seq = seq
    self.digest = digest
  }
}

/// A single snapshot even if new work arrives while the person is reading.
struct ConversationPages {
  private var through: Int?
  private var start = 0
  private var text = ""
  private let selection: ReplyAddress?
  private let title: String

  init(title: String, reply: ReplyAddress?) {
    self.title = title
    selection = reply
  }

  func request(epoch: String) -> Object {
    var args: Object = ["epoch": epoch, "from": start, "through": through.map { $0 as Any } ?? NSNull()]
    if let selection {
      args["reply_seq"] = selection.seq
      args["reply_sha256"] = selection.digest
    } else { args["title"] = title }
    return args
  }

  mutating func append(_ part: Object) throws -> String? {
    guard let words = part["markdown"] as? String, let at = part["through"] as? Int, at >= 0,
          through == nil || at == through, let next = part["next"] else { throw Refusal("invalid_receipt") }
    through = at
    text += words
    if next is NSNull {
      if let selection {
        let actual = SHA256.hash(data: Data(text.utf8)).map { String(format: "%02x", $0) }.joined()
        guard selection.seq <= at, actual == selection.digest else { throw Refusal("reply_unavailable") }
      }
      return text
    }
    // The bridge counts Unicode code points, not UTF-16 units or grapheme clusters.
    guard let end = next as? Int, end > start, end - start == words.unicodeScalars.count else {
      throw Refusal("invalid_receipt")
    }
    start = end
    return nil
  }
}

extension Runtime {
  func wholeThread(epoch: String, title: String, reply: ReplyAddress? = nil) async throws -> String {
    var pages = ConversationPages(title: title, reply: reply)
    while true {
      try Task.checkCancellation()
      let part = try await request("desktop-export-markdown", pages.request(epoch: epoch))
      if let text = try pages.append(part) { return text }
    }
  }
}

/// The session's name in the header. A press opens its menu.
@MainActor
final class SessionHeaderButton: NSView {
  var onOpen: (() -> Void)?

  private let titleField = NSTextField(labelWithString: "")
  private let chevronView = NSImageView()
  private var hovered = false
  private var trackingAreaRef: NSTrackingArea?

  var title: String {
    get { titleField.stringValue }
    set {
      guard titleField.stringValue != newValue else { return }
      titleField.stringValue = newValue
      toolTip = newValue.isEmpty ? "Session options" : newValue
      titleField.toolTip = toolTip
      setAccessibilityLabel(newValue.isEmpty ? "Session menu" : "\(newValue) · Session menu")
      needsLayout = true
    }
  }

  override init(frame frameRect: NSRect) {
    super.init(frame: frameRect)
    wantsLayer = true
    layer?.cornerRadius = 7
    titleField.font = .systemFont(ofSize: 13, weight: .medium)
    titleField.textColor = WorkspaceType.body
    titleField.lineBreakMode = .byTruncatingTail
    titleField.maximumNumberOfLines = 1
    titleField.usesSingleLineMode = true
    chevronView.image = NSImage(systemSymbolName: "chevron.down", accessibilityDescription: nil)?
      .withSymbolConfiguration(.init(pointSize: 10, weight: .semibold))
    chevronView.contentTintColor = WorkspaceType.muted
    addSubview(titleField)
    addSubview(chevronView)
    setAccessibilityElement(true)
    setAccessibilityRole(.menuButton)
    setAccessibilityIdentifier("header.session.menu")
    setAccessibilityLabel("Session menu")
    toolTip = "Session options"
    titleField.toolTip = toolTip
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { fatalError("Use init(frame:)") }

  override var isFlipped: Bool { true }

  func preferredWidth(maxWidth: CGFloat) -> CGFloat {
    // The cell's own size: `intrinsicContentSize` leaves out the margin of the field, and the name would lose its end.
    min(max(64, floor(maxWidth)), max(64, ceil(titleField.cell?.cellSize.width ?? 0) + 38))
  }

  override func layout() {
    super.layout()
    let chevronW: CGFloat = 12
    let textW = max(20, bounds.width - 10 - 6 - chevronW - 8)
    titleField.frame = NSRect(x: 10, y: floor((bounds.height - 17) / 2), width: textW, height: 17)
    chevronView.frame = NSRect(
      x: min(bounds.width - chevronW - 8, titleField.frame.maxX + 6),
      y: floor((bounds.height - 12) / 2) + 1,
      width: chevronW,
      height: 12
    )
    applyBackground()
  }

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

  override func mouseEntered(with event: NSEvent) {
    hovered = true
    applyBackground()
  }

  override func mouseExited(with event: NSEvent) {
    hovered = false
    applyBackground()
  }

  override func mouseDown(with event: NSEvent) {
    onOpen?()
  }

  override func accessibilityPerformPress() -> Bool {
    onOpen?()
    return true
  }

  override func viewDidChangeEffectiveAppearance() {
    super.viewDidChangeEffectiveAppearance()
    applyBackground()
  }

  private func applyBackground() {
    effectiveAppearance.performAsCurrentDrawingAppearance {
      layer?.backgroundColor = hovered
        ? NSColor.labelColor.withAlphaComponent(0.065).cgColor
        : NSColor.clear.cgColor
    }
  }
}

/// A read-only layer in the same window. It leaves the live transcript, scroll anchor and composer mounted.
@MainActor
final class ConversationReader: NSView, NSSearchFieldDelegate {
  override var isFlipped: Bool { true }
  private let heading = NSTextField(labelWithString: "")
  private let field = NSSearchField()
  private let count = NSTextField(labelWithString: "")
  private let state = NSTextField(labelWithString: "")
  private let scroll = NSScrollView()
  private let body = NSTextView()
  private let source: ReplySource?
  private let fetch: @MainActor () async throws -> String
  private var loading: Task<Void, Never>?
  private var finding: Task<Void, Never>?
  private var scan: Task<[NSRange], Never>?
  private var matches: [NSRange] = []
  private var place = 0
  private var words = ""
  private lazy var retry = Button("Retry") { [weak self] in self?.read() }
  private lazy var previous = Button("Previous match") { [weak self] in self?.move(by: -1) }
  private lazy var next = Button("Next match") { [weak self] in self?.move(by: 1) }
  private lazy var close = Button("Close reader") { [weak self] in self?.onClose() }
  private lazy var copyButton = Button.copying(source == nil ? "Copy conversation" : "Copy reply", icon: true) { [weak self] in
    guard let self, !self.words.isEmpty else { return false }
    let mark = self.source.map { ReplySource(agent: $0.agent, conversation: $0.conversation, message: self.words) }
    return ReplyField.copy(self.words, source: mark)
  }
  var onClose: () -> Void = {}

  init(source: ReplySource?, load: @escaping @MainActor () async throws -> String) {
    self.source = source
    fetch = load
    super.init(frame: .zero)
    autoresizingMask = [.width, .height]
    setAccessibilityIdentifier("thread.reader")
    let reply = source != nil
    heading.stringValue = reply ? "Full reply" : "Conversation"
    heading.font = .systemFont(ofSize: 13, weight: .semibold)
    field.placeholderString = reply ? "Find in reply" : "Find in conversation"
    field.setAccessibilityLabel(field.placeholderString)
    field.delegate = self
    count.font = .monospacedDigitSystemFont(ofSize: 12, weight: .regular)
    count.textColor = .secondaryLabelColor
    count.alignment = .center
    state.alignment = .center
    state.textColor = .secondaryLabelColor
    previous.symbol("chevron.up", help: "Previous match", size: 13)
    next.symbol("chevron.down", help: "Next match", size: 13)
    close.symbol("xmark", help: "Close reader", size: 13)
    close.toolTip = "Close (Esc)"
    scroll.drawsBackground = false
    scroll.hasVerticalScroller = true
    scroll.autohidesScrollers = true
    body.isEditable = false
    body.isRichText = false
    body.isSelectable = true
    body.isVerticallyResizable = true
    body.isHorizontallyResizable = false
    body.autoresizingMask = [.width]
    body.maxSize = NSSize(width: CGFloat.greatestFiniteMagnitude, height: CGFloat.greatestFiniteMagnitude)
    body.textContainer?.widthTracksTextView = true
    body.textContainerInset = NSSize(width: 12, height: 14)
    body.layoutManager?.allowsNonContiguousLayout = true
    body.drawsBackground = false
    body.setAccessibilityLabel(heading.stringValue)
    scroll.documentView = body
    for view in [heading, field, count, previous, next, copyButton, close, scroll, state, retry] as [NSView] {
      addSubview(view)
    }
    previous.isEnabled = false
    next.isEnabled = false
    read()
  }

  required init?(coder: NSCoder) { nil }

  private func read() {
    loading?.cancel()
    retry.isHidden = true
    scroll.isHidden = true
    copyButton.isEnabled = false
    state.isHidden = false
    state.stringValue = source == nil ? "Opening conversation…" : "Opening reply…"
    loading = Task { [weak self, fetch] in
      do {
        let value = try await fetch()
        guard !Task.isCancelled, let self else { return }
        self.words = value
        let style = NSMutableParagraphStyle()
        style.lineSpacing = 4
        self.body.textStorage?.setAttributedString(NSAttributedString(string: value, attributes: [
          .font: WorkspaceType.reading(14), .foregroundColor: NSColor.labelColor, .paragraphStyle: style
        ]))
        self.body.setSelectedRange(NSRange(location: 0, length: 0))
        self.scroll.isHidden = false
        self.state.isHidden = true
        self.copyButton.isEnabled = !value.isEmpty
        self.find()
      } catch {
        guard !Task.isCancelled, let self else { return }
        self.state.stringValue = self.source == nil ? "Conversation unavailable" : "Reply unavailable"
        self.retry.isHidden = false
      }
    }
  }

  func focus() {
    window?.makeFirstResponder(field)
    field.selectText(nil)
  }

  func stop() {
    loading?.cancel()
    finding?.cancel()
    scan?.cancel()
    removeFromSuperview()
  }

  override func draw(_ dirtyRect: NSRect) {
    NSColor.textBackgroundColor.setFill()
    dirtyRect.fill()
    NSColor.separatorColor.setFill()
    NSRect(x: 0, y: 49, width: bounds.width, height: 0.5).fill()
  }

  override func layout() {
    super.layout()
    let w = bounds.width, h = bounds.height
    let right = min(w - 8, floor((w + 800) / 2))
    let left = max(8, w - right)
    heading.isHidden = w < 560
    heading.frame = NSRect(x: left + 9, y: 16, width: 112, height: 20)
    close.frame = NSRect(x: right - 30, y: 10, width: 30, height: 30)
    copyButton.frame = close.frame.offsetBy(dx: -34, dy: 0)
    next.frame = copyButton.frame.offsetBy(dx: -34, dy: 0)
    previous.frame = next.frame.offsetBy(dx: -29, dy: 0)
    count.isHidden = w < 395
    count.frame = NSRect(x: previous.frame.minX - 86, y: 17, width: 86, height: 18)
    let end = (count.isHidden ? previous.frame.minX : count.frame.minX) - 4
    let start = max(left + (heading.isHidden ? 0 : 122), end - 298)
    field.frame = NSRect(x: start, y: 12, width: max(48, end - start), height: 26)
    scroll.frame = NSRect(x: left, y: 50, width: max(1, right - left), height: max(1, h - 50))
    body.minSize = NSSize(width: 0, height: scroll.contentSize.height)
    body.setFrameSize(NSSize(width: scroll.contentSize.width, height: max(scroll.contentSize.height, body.frame.height)))
    state.frame = NSRect(x: 5, y: h / 2 - 6, width: w - 10, height: 23)
    retry.frame = NSRect(x: (w - 96) / 2, y: h / 2 + 24, width: 96, height: 28)
  }

  func controlTextDidChange(_ obj: Notification) { find() }
  func control(_ control: NSControl, textView: NSTextView, doCommandBy command: Selector) -> Bool {
    guard !textView.hasMarkedText() else { return false }
    if command == #selector(NSResponder.cancelOperation(_:)) { onClose(); return true }
    if command == #selector(NSResponder.insertNewline(_:)) {
      move(by: NSApp.currentEvent?.modifierFlags.contains(.shift) == true ? -1 : 1)
      return true
    }
    return false
  }

  func key(_ event: NSEvent) -> Bool {
    guard let focus = window?.firstResponder as? NSView, window?.attachedSheet == nil, !isHiddenOrHasHiddenAncestor,
          focus.isDescendant(of: self) || field.currentEditor() === focus,
          (focus as? NSTextView)?.hasMarkedText() != true else { return false }
    let flags = event.modifierFlags.intersection([.command, .option, .control, .shift])
    if event.keyCode == 53, flags.isEmpty { onClose(); return true }
    if flags == [.command], event.charactersIgnoringModifiers == "f" { self.focus(); return true }
    if flags.subtracting(.shift) == [.command], event.charactersIgnoringModifiers?.lowercased() == "g" {
      move(by: flags.contains(.shift) ? -1 : 1)
      return true
    }
    return false
  }

  private func find() {
    finding?.cancel()
    scan?.cancel()
    matches.removeAll()
    previous.isEnabled = false
    next.isEnabled = false
    body.setSelectedRange(NSRange(location: 0, length: 0))
    let query = field.stringValue
    count.stringValue = ""
    guard !query.isEmpty, !words.isEmpty else { return }
    count.stringValue = "…"
    let work = Task.detached(priority: .userInitiated) { [words] in Self.ranges(in: words, query: query) }
    scan = work
    finding = Task { [weak self] in
      let ranges = await work.value
      guard !Task.isCancelled, let self else { return }
      self.matches = ranges
      self.place = 0
      self.previous.isEnabled = ranges.count > 1
      self.next.isEnabled = ranges.count > 1
      self.move(by: 0)
    }
  }

  /// The field editor and the text view both address UTF-16 ranges.
  nonisolated static func ranges(in words: String, query: String) -> [NSRange] {
    guard !query.isEmpty else { return [] }
    let input = words as NSString
    // Phrases a person just read, such as "seed 42", can cross inline code or bold
    // in the saved Markdown. A query that contains the markers still searches literally.
    let plain = query.utf8.count <= 512 && query.contains(" ") && !query.contains("`") &&
      !query.contains("*") && (words.contains("`") || words.contains("**"))
    let parts = plain ? query.components(separatedBy: " ") : [query]
    let terms = parts.contains("") ? [query] : parts
    let options: NSString.CompareOptions = [.caseInsensitive, .diacriticInsensitive]
    func remaining(_ start: Int) -> NSRange { NSRange(location: start, length: input.length - start) }
    let tick: UInt16 = 0x60, star: UInt16 = 0x2A, space: UInt16 = 0x20
    func marker(_ start: Int) -> Int {
      guard start < input.length else { return 0 }
      if input.character(at: start) == tick { return 1 }
      if input.character(at: start) == star, start + 1 < input.length, input.character(at: start + 1) == star { return 2 }
      return 0
    }
    var at = 0, found = [NSRange]()
    scan: while at < input.length, !Task.isCancelled {
      let first = input.range(of: terms[0], options: options, range: remaining(at))
      if first.location == NSNotFound || first.length == 0 { break }
      var end = NSMaxRange(first)
      // A partial match may overlap the beginning of the real phrase.
      if terms.count > 1 { at = first.location + 1 }
      for term in terms.dropFirst() {
        end += marker(end)
        guard end < input.length, input.character(at: end) == space else { continue scan }
        end += 1
        let opening = marker(end)
        end += opening
        let part = input.range(of: term, options: options.union(.anchored), range: remaining(end))
        guard part.location != NSNotFound, part.length > 0 else { continue scan }
        end = NSMaxRange(part)
        if opening > 0, marker(end) == opening { end += opening }
      }
      found.append(NSRange(location: first.location, length: end - first.location))
      at = end
    }
    return found
  }

  private func move(by offset: Int) {
    guard !matches.isEmpty else {
      if !field.stringValue.isEmpty { count.stringValue = "No matches" }
      return
    }
    place = (place + offset + matches.count) % matches.count
    let match = matches[place]
    count.stringValue = "\(place + 1) / \(matches.count)"
    body.setSelectedRange(match)
    body.scrollRangeToVisible(match)
  }
}
