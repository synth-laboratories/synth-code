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

  func moved(by offset: Int) -> NotebookLink {
    NotebookLink(start: start + offset, end: end + offset, kind: kind, state: state, label: label, pageID: pageID, blockID: blockID)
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
  private var hovered = false

  convenience init(_ link: NotebookLink, number: Int, target: AnyObject, action: Selector) {
    self.init(title: "", target: target, action: action)
    isBordered = false
    isTransparent = true
    wantsLayer = true
    layer?.cornerRadius = 4
    tag = number
    toolTip = link.lead == .create ? "New page" : nil
    setAccessibilityRole(.link)
    setAccessibilityLabel(link.action)
  }

  override func updateTrackingAreas() {
    super.updateTrackingAreas()
    trackingAreas.forEach(removeTrackingArea)
    addTrackingArea(NSTrackingArea(
      rect: bounds, options: [.mouseEnteredAndExited, .activeInKeyWindow, .inVisibleRect],
      owner: self, userInfo: nil))
  }

  override func mouseEntered(with event: NSEvent) {
    hovered = true
    effectiveAppearance.performAsCurrentDrawingAppearance {
      layer?.backgroundColor = NotebookWorkspace.ink.withAlphaComponent(0.11).cgColor
    }
  }

  override func mouseExited(with event: NSEvent) {
    hovered = false
    layer?.backgroundColor = nil
  }

  override func viewDidChangeEffectiveAppearance() {
    super.viewDidChangeEffectiveAppearance()
    guard hovered else { return }
    effectiveAppearance.performAsCurrentDrawingAppearance {
      layer?.backgroundColor = NotebookWorkspace.ink.withAlphaComponent(0.11).cgColor
    }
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

  /// With the boxes around code and cells.
  @MainActor var height: CGFloat {
    var bottom = manager.usedRect(for: container).maxY
    storage.enumerateAttribute(.paragraphStyle, in: NSRange(location: 0, length: storage.length)) { value, range, _ in
      let glyphs = manager.glyphRange(forCharacterRange: range, actualCharacterRange: nil)
      for box in (value as? NSParagraphStyle)?.textBlocks ?? [] {
        bottom = max(bottom, manager.boundsRect(for: box, glyphRange: glyphs).maxY)
      }
    }
    return bottom
  }

  @MainActor func draw(in area: NSRect) {
    let glyphs = manager.glyphRange(forBoundingRect: area, in: container)
    manager.drawBackground(forGlyphRange: glyphs, at: .zero)
    manager.drawGlyphs(forGlyphRange: glyphs, at: .zero)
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

  /// Makes the page NAME and the link to it from the words typed after `[[`, as one change. The line is saved first as it
  /// was typed, so that undo goes back to it. The person stays in the line.
  func linkNewPage(_ name: String) {
    guard let trigger = powerState.autocompleteTrigger, !busy, draftConflict == nil else { return }
    dismissAutocomplete()
    let (project, page, typed) = (generation, state.pageID, editor.string)
    afterSave { [weak self] in
      guard let self, self.generation == project, page == nil || self.state.pageID == page, self.editor.string == typed,
        let block = self.state.blockID
      else { return }
      let place = NotebookInlineAutocomplete.replacementRange(in: typed, for: trigger)
      self.editor.insertText(trigger.openToken + name + trigger.closeToken, replacementRange: place)
      self.request("link-new-page", pageID: self.state.pageID, blockID: block, text: self.editor.string, suffix: name)
    }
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

/// Under the blocks of a page: the blocks elsewhere that link to it, grouped by source page.
@MainActor
final class NotebookReferencesRow: NSTableCellView {
  private struct PageGroup {
    let pageID: String
    let title: String
    let matchIndices: [Int]
  }

  static let headingHeight: CGFloat = 68
  static let rowHeight: CGFloat = 52
  private let toggleButton = NSButton()
  private let title = NSTextField(labelWithString: "Linked references")
  private let countBadge = NSTextField(labelWithString: "")
  private let countCapsule = NSView()
  private var groups: [PageGroup] = []
  private var groupButtons: [NSButton] = []
  private var collapsedGroups = Set<String>()
  private var sectionCollapsed = false
  private var matches: [NotebookMatch] = []
  private var results: [NotebookResultRow] = []
  private var openHandler: ((NotebookMatch, Bool) -> Void)?
  override var isFlipped: Bool { true }

  static func height(_ count: Int) -> CGFloat { headingHeight + CGFloat(count) * rowHeight + 12 }

  init(_ matches: [NotebookMatch], open: @escaping (NotebookMatch, Bool) -> Void) {
    self.matches = matches
    self.openHandler = open
    super.init(frame: .zero)

    toggleButton.isBordered = false
    toggleButton.target = self
    toggleButton.action = #selector(toggleSection)
    toggleButton.contentTintColor = NotebookWorkspace.quiet
    toggleButton.setAccessibilityLabel("Collapse linked references")
    addSubview(toggleButton)

    title.font = .systemFont(ofSize: 12, weight: .semibold)
    title.textColor = NotebookWorkspace.quiet
    addSubview(title)

    countCapsule.wantsLayer = true
    countCapsule.layer?.cornerRadius = 8
    countBadge.font = .monospacedDigitSystemFont(ofSize: 11, weight: .semibold)
    countBadge.textColor = NotebookWorkspace.ink
    countBadge.alignment = .center
    countBadge.stringValue = String(matches.count)
    countCapsule.addSubview(countBadge)
    addSubview(countCapsule)

    // Group matches by source page while preserving first-seen order.
    var order: [String] = []
    var byPage: [String: (title: String, indices: [Int])] = [:]
    for (idx, match) in matches.enumerated() {
      let key = match.pageID.isEmpty ? match.title : match.pageID
      if byPage[key] == nil {
        order.append(key)
        byPage[key] = (match.title, [idx])
      } else {
        byPage[key]?.indices.append(idx)
      }
    }
    groups = order.compactMap { key in
      byPage[key].map { PageGroup(pageID: key, title: $0.title, matchIndices: $0.indices) }
    }

    groupButtons = groups.enumerated().map { index, group in
      let btn = NSButton(title: "", target: self, action: #selector(toggleGroup(_:)))
      btn.isBordered = false
      btn.bezelStyle = .accessoryBarAction
      btn.wantsLayer = true
      btn.layer?.cornerRadius = 6
      btn.font = .monospacedDigitSystemFont(ofSize: 11, weight: .medium)
      btn.lineBreakMode = .byTruncatingTail
      btn.tag = index
      btn.toolTip = NotebookDay.shown(group.title, .long)
      addSubview(btn)
      return btn
    }

    results = matches.map { match in
      let row = NotebookResultRow(match: match)
      row.activate = { beside in open(match, beside) }
      addSubview(row)
      return row
    }
    refreshToggleVisuals()
  }

  required init?(coder: NSCoder) { fatalError("Reference rows are built in code") }

  private func refreshToggleVisuals() {
    toggleButton.image = NSImage(
      systemSymbolName: sectionCollapsed ? "chevron.right" : "chevron.down",
      accessibilityDescription: nil
    )?.withSymbolConfiguration(.init(pointSize: 9, weight: .semibold))
    toggleButton.setAccessibilityLabel(sectionCollapsed ? "Expand linked references" : "Collapse linked references")

    let dark = effectiveAppearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua
    effectiveAppearance.performAsCurrentDrawingAppearance {
      countCapsule.layer?.backgroundColor = NotebookWorkspace.chosenGround.cgColor
    }
    for (idx, group) in groups.enumerated() where groupButtons.indices.contains(idx) {
      let btn = groupButtons[idx]
      let collapsed = collapsedGroups.contains(group.pageID)
      let shown = NotebookDay.shown(group.title, .short)
      let label = shown.count > 24 ? String(shown.prefix(23)) + "…" : shown
      btn.title = " \(collapsed ? "▸" : "▾") \(label) · \(group.matchIndices.count) "
      btn.contentTintColor = collapsed ? NotebookWorkspace.quiet : NotebookWorkspace.ink
      btn.setAccessibilityLabel("\(collapsed ? "Expand" : "Collapse") \(shown), \(group.matchIndices.count)")
      effectiveAppearance.performAsCurrentDrawingAppearance {
        btn.layer?.backgroundColor = (collapsed
          ? NotebookWorkspace.softSurfaceColor(dark: dark)
          : NotebookWorkspace.chosenGround).cgColor
      }
      btn.isHidden = sectionCollapsed
    }
    for (idx, row) in results.enumerated() {
      let match = matches[idx]
      let key = match.pageID.isEmpty ? match.title : match.pageID
      row.isHidden = sectionCollapsed || collapsedGroups.contains(key)
    }
    needsLayout = true
    needsDisplay = true
  }

  @objc private func toggleSection() {
    sectionCollapsed.toggle()
    refreshToggleVisuals()
  }

  @objc private func toggleGroup(_ sender: NSButton) {
    guard groups.indices.contains(sender.tag) else { return }
    let group = groups[sender.tag]
    if NSApp.currentEvent?.modifierFlags.contains(.shift) == true,
      let firstIdx = group.matchIndices.first, matches.indices.contains(firstIdx)
    {
      openHandler?(matches[firstIdx], true)
      return
    }
    if !collapsedGroups.insert(group.pageID).inserted { collapsedGroups.remove(group.pageID) }
    refreshToggleVisuals()
  }

  override func viewDidChangeEffectiveAppearance() {
    super.viewDidChangeEffectiveAppearance()
    refreshToggleVisuals()
  }

  override func draw(_ dirtyRect: NSRect) {
    super.draw(dirtyRect)
    let dark = effectiveAppearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua
    NotebookWorkspace.hairlineColor(dark: dark).setFill()
    NSRect(x: 26, y: 10, width: max(0, bounds.width - 34), height: 1).fill()

    guard !sectionCollapsed else { return }
    // Subtle vertical Roam guide rails connecting visible reference rows per source page.
    let guideColor = NotebookWorkspace.ink.withAlphaComponent(dark ? 0.32 : 0.24)
    guideColor.setFill()
    for group in groups where !collapsedGroups.contains(group.pageID) {
      let frames = group.matchIndices.compactMap { idx -> NSRect? in
        guard results.indices.contains(idx), !results[idx].isHidden else { return nil }
        return results[idx].frame
      }
      guard let first = frames.first, let last = frames.last else { continue }
      NSRect(x: 27, y: first.minY + 6, width: 1.5, height: max(0, last.maxY - first.minY - 12)).fill()
    }
  }

  override func layout() {
    super.layout()
    toggleButton.frame = NSRect(x: 16, y: 18, width: 16, height: 18)
    title.sizeToFit()
    title.frame = NSRect(x: 33, y: 19, width: min(ceil(title.frame.width), max(0, bounds.width - 80)), height: 17)
    let badgeWidth = max(20, ceil(countBadge.fittingSize.width) + 10)
    countCapsule.frame = NSRect(x: title.frame.maxX + 8, y: 19, width: badgeWidth, height: 17)
    countBadge.frame = NSRect(x: 0, y: 1, width: badgeWidth, height: 15)

    var chipX: CGFloat = 33
    let maxChipX = max(33, bounds.width - 12)
    for btn in groupButtons {
      let width = min(ceil(btn.fittingSize.width) + 4, max(0, maxChipX - chipX))
      if width < 28 || sectionCollapsed {
        btn.isHidden = true
      } else {
        btn.isHidden = false
        btn.frame = NSRect(x: chipX, y: 41, width: width, height: 21)
        chipX += width + 6
      }
    }

    var rowY = Self.headingHeight
    for group in groups {
      for idx in group.matchIndices where results.indices.contains(idx) {
        let row = results[idx]
        guard !row.isHidden else { continue }
        row.frame = NSRect(x: 33, y: rowY, width: max(0, bounds.width - 41), height: Self.rowHeight)
        rowY += Self.rowHeight
      }
    }
  }
}
