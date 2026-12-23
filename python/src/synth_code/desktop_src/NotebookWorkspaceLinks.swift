// Links between pages and blocks, as a block that is read shows them: the words in color, pressed where they stand.
import AppKit

enum NotebookLinkKind: String, Codable {
  case page, block, embed
}

enum NotebookLinkState: String, Codable {
  case resolved, missing, ambiguous
  case outsideProject = "outside_project"
  case revisionUnavailable = "revision_unavailable"
}

/// One link of a block. `start` and `end` count the block's own text as UTF-16.
struct NotebookLink: Codable, Equatable {
  /// What a press does.
  enum Lead: Equatable {
    case open(pageID: String, blockID: String?)
    case create
    /// More than one page has this name.
    case choose
    case nowhere
  }

  let start: Int
  let end: Int
  let kind: NotebookLinkKind
  let state: NotebookLinkState
  let label: String
  var pageID: String? = nil
  var blockID: String? = nil

  var lead: Lead {
    switch (kind, state) {
    case (_, .resolved): return pageID.map { .open(pageID: $0, blockID: blockID) } ?? .nowhere
    case (.page, .missing): return .create
    case (.page, .ambiguous): return .choose
    default: return .nowhere
    }
  }

  var action: String {
    switch lead {
    case .open: return (kind == .page ? "Open page " : "Open block ") + label
    case .create: return "New page " + label
    case .choose: return "Pages named " + label
    case .nowhere: return label
    }
  }

  /// The link as it was typed in TEXT, or nil when the text is another one.
  func token(in text: String) -> String? {
    let source = text as NSString
    guard 0 <= start, start < end, end <= source.length else { return nil }
    return source.substring(with: NSRange(location: start, length: end - start))
  }
}

extension NotebookBlock {
  /// The block in words, for a list, for VoiceOver and for the page beside.
  var reading: String {
    let whole = NSMutableString(string: text)
    var next = whole.length
    for link in (links ?? []).reversed() where link.start < link.end && link.start >= 0 && link.end <= next {
      whole.replaceCharacters(in: NSRange(location: link.start, length: link.end - link.start), with: link.label)
      next = link.start
    }
    return whole as String
  }
}

extension NSAttributedString.Key {
  /// The number of the link that these characters show, for a link that can be pressed.
  static let notebookLink = NSAttributedString.Key("NotebookLink")
}

/// Lies over the words of a link. The words are drawn by the row, and the click never reaches the row.
@MainActor
final class NotebookLinkButton: NSButton {
  convenience init(_ link: NotebookLink, number: Int, target: AnyObject, action: Selector) {
    self.init(title: "", target: target, action: action)
    isBordered = false
    isTransparent = true
    tag = number
    toolTip = link.lead == .create ? "New page" : nil
    setAccessibilityRole(.link)
    setAccessibilityLabel(link.action)
  }

  override func resetCursorRects() { addCursorRect(bounds, cursor: .pointingHand) }
}

/// The lines of a row's text, laid out as its label draws them.
struct NotebookRowLines {
  private static let padding: CGFloat = 2
  private let storage: NSTextStorage
  private let manager = NSLayoutManager()
  private let container: NSTextContainer

  init(_ text: NSAttributedString, width: CGFloat) {
    storage = NSTextStorage(attributedString: text)
    container = NSTextContainer(size: NSSize(width: max(1, width), height: .greatestFiniteMagnitude))
    container.lineFragmentPadding = Self.padding
    manager.addTextContainer(container)
    storage.addLayoutManager(manager)
    manager.ensureLayout(for: container)
  }

  /// How much a tall formula lowers the first line.
  var drop: CGFloat {
    guard storage.length > 0 else { return 0 }
    return max(0, manager.location(forGlyphAt: 0).y - manager.defaultBaselineOffset(for: .systemFont(ofSize: 14)))
  }

  /// The character that starts nearest to POINT.
  func index(at point: NSPoint) -> Int {
    guard storage.length > 0 else { return 0 }
    var part: CGFloat = 0
    let index = manager.characterIndex(for: point, in: container, fractionOfDistanceBetweenInsertionPoints: &part)
    return part > 0.5 ? index + 1 : index
  }

  /// Where the words of each link stand. A link over two lines has two places. A place reaches over the free edge of
  /// the text, so a link in the first or the last line is 24 high, and never over another line.
  var links: [(number: Int, place: NSRect)] {
    let text = manager.usedRect(for: container)
    var found: [(number: Int, place: NSRect)] = []
    storage.enumerateAttribute(.notebookLink, in: NSRange(location: 0, length: storage.length)) { value, range, _ in
      guard let number = value as? Int else { return }
      let glyphs = manager.glyphRange(forCharacterRange: range, actualCharacterRange: nil)
      manager.enumerateEnclosingRects(
        forGlyphRange: glyphs, withinSelectedGlyphRange: NSRange(location: NSNotFound, length: 0), in: container
      ) { place, _ in
        let short = max(0, 24 - place.height)
        let first = place.minY < text.minY + 1, last = place.maxY > text.maxY - 1
        let over = first ? last ? short / 2 : short : 0, under = last ? short - over : 0
        found.append((number, NSRect(
          x: place.minX, y: place.minY - over, width: place.width, height: place.height + over + under)))
      }
    }
    return found
  }
}

@MainActor
extension NotebookWorkspace {
  /// Follows a link of a block. Opening writes nothing. A page that is not there yet is made first, and that is a
  /// change like any other: undo takes it back.
  func follow(_ number: Int, in blockID: String, of page: NotebookResponse?, beside: Bool) {
    guard !busy, draftConflict == nil, !editor.hasMarkedText(), let source = page?.pageID,
      let block = page?.blocks.first(where: { $0.id == blockID }), let links = block.links,
      links.indices.contains(number)
    else { return }
    let link = links[number]
    switch link.lead {
    case .open(let page, let target):
      if beside { openBeside(pageID: page, blockID: target) } else { navigate(pageID: page, blockID: target) }
    case .create:
      guard let token = link.token(in: block.text) else { return }
      createPage(from: token, in: blockID, on: source, beside: beside && source == state.pageID)
    case .choose:
      request("search", text: link.label)
    case .nowhere:
      return
    }
  }

  /// Makes the page that TOKEN names and opens it. A draft in another block is saved first.
  func createPage(from token: String, in blockID: String, on pageID: String, beside: Bool) {
    guard !busy, onRequest != nil else { return }
    if state.dirty {
      pendingLink = NotebookPendingLink(blockID: blockID, token: token, beside: beside, creates: true)
      sendDraft()
      return
    }
    if beside { pendingLink = NotebookPendingLink(blockID: blockID, token: token, beside: true, creates: false) }
    request("page-from-link", pageID: pageID, blockID: blockID, text: token, suffix: beside ? "beside" : nil)
  }

  /// Goes on with a link that had to wait for a saved draft or for its new page.
  func followPendingLink() -> Bool {
    guard let waiting = pendingLink else { return false }
    pendingLink = nil
    guard let block = response?.blocks.first(where: { $0.id == waiting.blockID }),
      let number = block.links?.firstIndex(where: { $0.token(in: block.text) == waiting.token }),
      waiting.creates || block.links?[number].lead != .create
    else { return false }
    follow(number, in: waiting.blockID, of: response, beside: waiting.beside)
    return true
  }

  /// The blocks that link to this page. A subtree shows only itself.
  var references: [NotebookMatch] { zoomID == nil ? response?.references ?? [] : [] }

  /// An undone page is not kept as a tab or as a place to go back to.
  func forget(page gone: String) {
    state.tabs?.removeAll { $0.pageID == gone }
    navigation.removeAll { $0.0 == gone }
    navigationPosition = navigation.count - 1
  }

  /// The page to show when an undo takes away the one that is open.
  var pageBefore: String? { navigation.prefix(max(0, navigationPosition)).last { $0.0 != state.pageID }?.0 }
}

struct NotebookPendingLink: Equatable {
  let blockID: String
  let token: String
  let beside: Bool
  /// A page may be made for it. False once that was done.
  let creates: Bool
}

/// Under the blocks of a page: the blocks elsewhere that link to it.
@MainActor
final class NotebookReferencesRow: NSTableCellView {
  static let headingHeight: CGFloat = 44
  static let rowHeight: CGFloat = 52
  private let title = NSTextField(labelWithString: "Linked references")
  private var results: [NotebookResultRow] = []
  override var isFlipped: Bool { true }

  static func height(_ count: Int) -> CGFloat { headingHeight + CGFloat(count) * rowHeight + 12 }

  init(_ matches: [NotebookMatch], open: @escaping (NotebookMatch, Bool) -> Void) {
    super.init(frame: .zero)
    title.font = .systemFont(ofSize: 12, weight: .semibold)
    title.textColor = NotebookWorkspace.quiet
    addSubview(title)
    results = matches.map { match in
      let row = NotebookResultRow(match: match)
      row.activate = { beside in open(match, beside) }
      addSubview(row)
      return row
    }
  }

  required init?(coder: NSCoder) { fatalError("Reference rows are built in code") }

  override func layout() {
    super.layout()
    title.frame = NSRect(x: 33, y: 20, width: max(0, bounds.width - 41), height: 17)
    for (index, row) in results.enumerated() {
      row.frame = NSRect(
        x: 26.5, y: Self.headingHeight + CGFloat(index) * Self.rowHeight, width: max(0, bounds.width - 33),
        height: Self.rowHeight)
    }
  }
}
