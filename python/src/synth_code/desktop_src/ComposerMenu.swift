// The message box of a conversation: what it offers after a slash and an at sign, and the earlier messages at Up.
import AppKit

/// What the app does for a command. The names, the words and the order of the commands come from the client
/// (`command_menu.IN_THE_APP`).
enum ComposerCommand: String {
  case new, sessions, manager, stop, rerun, usage, model, permissions, plugins, portals, subagents
  case sideAgents = "side_agents"
  case offLimits = "off_limits"
  case modelAccess = "model_access"
  case autoApprove = "auto_approve"
  case security, box, leak, sites
  case effort, folder, copy, inspector, compact, steer, manual, yolo, login, terminal, status, goal, plan
}

struct ComposerOffer: Equatable {
  enum Act: Equatable {
    case run(ComposerCommand)
    /// The text before the caret, with the choice in it.
    case write(String)
  }

  let name: String
  var help = ""
  var heading: String?
  let act: Act
}

/// The answer of `companion/composer_offers.py`.
struct ComposerOffers {
  static let action = "desktop-offers"
  /// `composer_offer_draft_chars` there.
  static let draftScalars = 4_096
  var offers = [ComposerOffer]()
  /// The words after an at sign, and the text before it.
  var mention: (query: String, head: String)?

  init(_ reply: Object) {
    offers = (reply["commands"] as? [Object] ?? []).compactMap { row in
      guard let name = row["name"] as? String, let help = row["help"] as? String,
        let command = (row["does"] as? String).flatMap(ComposerCommand.init) else { return nil }
      return ComposerOffer(name: name, help: help, heading: row["heading"] as? String, act: .run(command))
    }
    guard let mention = reply["mention"] as? Object, let query = mention["query"] as? String,
      let head = mention["head"] as? String else { return }
    self.mention = (query, head)
    offers = (mention["files"] as? [Object] ?? []).compactMap { row in
      guard let name = row["name"] as? String, let draft = row["draft"] as? String else { return nil }
      return ComposerOffer(name: name, act: .write(draft))
    }
    if !offers.isEmpty { offers[0].heading = "Files" }
  }

  /// PAGES of the notebook go after the files, as links.
  mutating func add(pages: [(title: String, link: String)]) {
    guard let mention else { return }
    offers += pages.enumerated().map { place, page in
      ComposerOffer(name: page.title, heading: place == 0 ? "Pages" : nil, act: .write(mention.head + page.link + " "))
    }
  }
}

/// The messages of one conversation that a person goes through with Up and Down.
struct ComposerHistory {
  private var messages = [String](), at = 0, conversation = ""

  /// The text that Up or Down puts in place of TEXT. Nil when TEXT is a draft, or there is nothing further: a text that
  /// was not sent is never replaced.
  mutating func step(_ back: Bool, from text: String, in place: String, sent: () -> [String]) -> String? {
    if place != conversation || !messages.indices.contains(at) || messages[at] != text {
      guard text.isEmpty, back else { return nil }
      messages = sent().reduce(into: []) { if $1 != $0.last, !$1.isEmpty { $0.append($1) } }
      (conversation, at) = (place, messages.count)
    }
    let next = at + (back ? -1 : 1)
    guard next >= 0 else { return nil }
    at = next
    return messages.indices.contains(next) ? messages[next] : ""
  }
}

/// The list over the message box. The box keeps the keyboard.
@MainActor
final class ComposerList: NSView {
  private static let row: CGFloat = 26, most: CGFloat = 260
  private final class Rows: NSView { override var isFlipped: Bool { true } }
  private let scroll = NSScrollView(), rows = Rows()
  private(set) var buttons = [NSButton]()
  private(set) var offers = [ComposerOffer]()
  private(set) var selected = 0
  var onChoose: (Int) -> Void = { _ in }

  init() {
    super.init(frame: .zero)
    wantsLayer = true
    layer?.cornerRadius = 12
    layer?.borderWidth = 1
    scroll.drawsBackground = false
    scroll.hasVerticalScroller = true
    scroll.documentView = rows
    addSubview(scroll)
    isHidden = true
    setAccessibilityElement(true)
    setAccessibilityRole(.list)
    setAccessibilityLabel("Suggestions")
  }

  required init?(coder: NSCoder) { nil }

  func show(_ offers: [ComposerOffer]) {
    self.offers = offers
    isHidden = offers.isEmpty
    rows.subviews.forEach { $0.removeFromSuperview() }
    var y: CGFloat = 0
    buttons = offers.enumerated().map { place, offer in
      if let heading = offer.heading {
        let title = NSTextField(labelWithString: heading)
        title.font = .systemFont(ofSize: 11, weight: .medium)
        title.textColor = WorkspaceType.muted
        title.frame = NSRect(x: 12, y: y + 5, width: 200, height: 16)
        rows.addSubview(title)
        y += Self.row
      }
      let button = NSButton(title: "", target: self, action: #selector(choose(_:)))
      button.tag = place
      button.isBordered = false
      button.alignment = .left
      button.refusesFirstResponder = true
      button.wantsLayer = true
      button.layer?.cornerRadius = 6
      button.lineBreakMode = .byTruncatingTail
      button.attributedTitle = Self.words(offer)
      button.setAccessibilityLabel([offer.name, offer.help].filter { !$0.isEmpty }.joined(separator: ", "))
      button.frame = NSRect(x: 6, y: y, width: 0, height: Self.row)
      rows.addSubview(button)
      y += Self.row
      return button
    }
    rows.frame.size.height = y
    select(0)
  }

  private static func words(_ offer: ComposerOffer) -> NSAttributedString {
    let line = NSMutableAttributedString(
      string: "  " + offer.name, attributes: [.font: WorkspaceType.reading(13), .foregroundColor: WorkspaceType.body])
    line.append(NSAttributedString(
      string: offer.help.isEmpty ? "" : "   " + offer.help,
      attributes: [.font: WorkspaceType.reading(12), .foregroundColor: WorkspaceType.muted]))
    return line
  }

  func select(_ place: Int) {
    guard buttons.indices.contains(place) else { return }
    selected = place
    effectiveAppearance.performAsCurrentDrawingAppearance {
      for (index, button) in buttons.enumerated() {
        button.layer?.backgroundColor = index == place ? NSColor.selectedContentBackgroundColor.withAlphaComponent(0.18).cgColor : nil
        button.setAccessibilityValue(index == place ? "Selected" : "")
      }
    }
    // The first row shows its heading too.
    rows.scrollToVisible(place == 0 ? NSRect(x: 0, y: 0, width: 1, height: Self.row * 2) : buttons[place].frame)
  }

  /// Stands on TOP, the upper edge of what is under it, in a view that counts down.
  func place(over top: CGFloat, x: CGFloat, width: CGFloat) {
    let height = min(rows.frame.height + 12, Self.most, max(0, top - 12))
    frame = NSRect(x: x, y: top - 6 - height, width: width, height: height)
    scroll.frame = bounds.insetBy(dx: 0, dy: 6)
    rows.frame.size.width = width
    for button in buttons { button.frame.size.width = max(0, width - 12) }
    effectiveAppearance.performAsCurrentDrawingAppearance {
      layer?.backgroundColor = NSColor.controlBackgroundColor.cgColor
      layer?.borderColor = WorkspaceType.edge.cgColor
    }
  }

  @objc private func choose(_ sender: NSButton) { onChoose(sender.tag) }
}

/// The keys and the list of one message box.
@MainActor
final class ComposerAssistant {
  let list = ComposerList()
  private unowned let field: ComposerField
  private var history = ComposerHistory()
  /// What the list stands for: the text before the caret when it was asked for.
  private var shownFor = ""
  private var asking: Task<Void, Never>?
  var isAsking: Bool { asking != nil }
  /// Return came before the answer, and is taken with it.
  private var returned = false
  private var recalling = false
  var ask: (String) async throws -> [ComposerOffer] = { _ in [] }
  var run: (ComposerCommand) -> Void = { _ in }
  var send: () -> Void = {}
  /// The messages of the open conversation, the oldest first, and the name of it.
  var messages: () -> [String] = { [] }
  var conversation: () -> String = { "" }
  var arrange: () -> Void = {}

  init(_ field: ComposerField) {
    self.field = field
    list.onChoose = { [weak self] in self?.accept($0) }
  }

  private var editor: NSTextView? { field.currentEditor() as? NSTextView }

  /// The text before the caret. Nil while text is chosen or composed.
  private var written: String? {
    guard let editor, !editor.hasMarkedText(), editor.selectedRange().length == 0 else { return nil }
    let text = editor.string, caret = editor.selectedRange().location
    if caret == text.utf16.count { return text }
    guard caret <= text.utf16.count else { return nil }
    return (text as NSString).substring(to: caret)
  }

  /// Whether the client may have an offer: it alone says what a command and a mention is.
  private func mayOffer(_ text: String) -> Bool {
    if text.hasPrefix("/") { return text == field.stringValue }
    // A mention depends only on the word before the caret. Avoid splitting a long pasted draft.
    guard let gap = text.lastIndex(where: \.isWhitespace) else { return text.hasPrefix("@") }
    return text[text.index(after: gap)...].hasPrefix("@")
  }

  func textChanged() {
    asking?.cancel()
    (asking, returned) = (nil, false)
    guard !recalling, let text = written, mayOffer(text) else { return close() }
    let end = String(String.UnicodeScalarView(text.unicodeScalars.suffix(ComposerOffers.draftScalars)))
    let start = String(text.dropLast(end.count))
    asking = Task { [weak self] in
      guard !Task.isCancelled else { return }
      let found = (try? await self?.ask(end)) ?? []
      guard !Task.isCancelled, let self else { return }
      self.asking = nil
      guard self.written == text else { return self.close() }
      self.shownFor = text
      self.list.show(found.map { offer in
        guard case .write(let words) = offer.act else { return offer }
        return ComposerOffer(name: offer.name, help: offer.help, heading: offer.heading, act: .write(start + words))
      })
      self.arrange()
      guard self.returned else { return }
      self.returned = false
      if found.isEmpty { self.send() } else { self.accept(self.list.selected) }
    }
  }

  func close() {
    asking?.cancel()
    (asking, returned) = (nil, false)
    if !list.isHidden { list.show([]) }
  }

  /// Whether COMMAND was a key of the list or of the earlier messages.
  func takes(_ command: Selector) -> Bool {
    switch command {
    case #selector(NSResponder.insertNewline(_:)), #selector(NSResponder.insertTab(_:)):
      if NSApp.currentEvent?.modifierFlags.contains(.shift) == true { return false }
      if asking != nil {
        returned = command == #selector(NSResponder.insertNewline(_:))
        return true
      }
      guard !list.isHidden else { return false }
      accept(list.selected)
    case #selector(NSResponder.moveUp(_:)), #selector(NSResponder.moveDown(_:)):
      let up = command == #selector(NSResponder.moveUp(_:))
      if list.isHidden { return recall(up) }
      list.select(list.selected + (up ? -1 : 1))
    case #selector(NSResponder.cancelOperation(_:)):
      guard !list.isHidden || asking != nil else { return false }
      close()
    default: return false
    }
    return true
  }

  private func accept(_ place: Int) {
    guard list.offers.indices.contains(place), let editor, written == shownFor else { return close() }
    let offer = list.offers[place]
    close()
    switch offer.act {
    case .run(let command):
      if field.replaceText("") { run(command) }
    case .write(let words):
      editor.insertText(words, replacementRange: NSRange(location: 0, length: shownFor.utf16.count))
    }
  }

  private func recall(_ back: Bool) -> Bool {
    guard field.isEditable, let text = history.step(back, from: field.stringValue, in: conversation(), sent: messages)
    else { return false }
    recalling = true
    defer { recalling = false }
    return field.replaceText(text)
  }
}
