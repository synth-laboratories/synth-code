// SUB-1144. What a person chose in the notebook, on its way to the message box of the open agent session.
import AppKit

/// Text of a page with the place that it has there.
struct NotebookQuote: Equatable {
  let pageID: String?
  let place: String
  let text: String
  /// The blocks that the text is from: the first of each branch.
  let blockIDs: [String]
}

@MainActor
extension NotebookWorkspace {
  static let addToChatTitle = "Add to chat"

  func nameAsk() {
    askButton.title = (host ?? self).onAddToChat == nil ? "Ask" : Self.addToChatTitle
    refreshControls()
  }

  /// The page has something for the open agent session.
  var offersChat: Bool {
    (host ?? self).onAddToChat != nil && titling == nil && matches == nil && response?.blocks.contains { !$0.text.isEmpty } == true
  }

  /// Chosen words, else the chosen lines with what is below them, else the open line, else the page.
  var quote: NotebookQuote? {
    guard let response, matches == nil, titling == nil else { return nil }
    if !isMultiSelect, let words = ownSelection?.selectedText, let id = state.blockID,
      !words.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    {
      return NotebookQuote(pageID: state.pageID, place: place(of: id) ?? "", text: words, blockIDs: [id])
    }
    let open = response.blocks.first { $0.id == state.blockID && !$0.text.isEmpty }
    let chosen = isMultiSelect ? topLevelSelectedBlocks().map(\.id) : open.map { [$0.id] } ?? []
    return quote(of: chosen.isEmpty ? response.blocks.filter { $0.parentID == nil }.map(\.id) : chosen)
  }

  func quote(of blockIDs: [String]) -> NotebookQuote? {
    let blocks = (response?.blocks ?? []).filter { blockIDs.contains($0.id) }
    guard let first = blocks.first else { return nil }
    // One line by itself needs no list mark.
    let text = blocks.count == 1 && !branchIDs.contains(first.id) ? first.text : markdown(of: Set(blockIDs))
    guard !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return nil }
    return NotebookQuote(pageID: state.pageID, place: place(of: blocks.map(\.id)), text: text, blockIDs: blocks.map(\.id))
  }

  private func place(of blockIDs: [String]) -> String {
    let page = response?.pageTitle.map { NotebookDay.shown($0, .long) } ?? ""
    var taken = Set(blockIDs)
    // A parent stands above its lines, so one pass finds all that is below the chosen ones.
    let lines = (response?.blocks ?? []).enumerated().compactMap { offset, block -> Int? in
      guard taken.contains(block.id) || block.parentID.map(taken.contains) == true else { return nil }
      taken.insert(block.id)
      return offset + 1
    }
    guard let first = lines.first, let last = lines.last else { return page }
    return page + (first == last ? ", line \(first)" : ", lines \(first)–\(last)")
  }

  /// Puts QUOTE, or what is chosen now, into the message box. The text is saved first, so that its block can be found.
  @objc func addToChat() {
    takeInHand()
    afterSave { [weak self] in self?.quote.map { self?.send($0) } }
  }

  /// A drop of blocks on the message box. True when one of the open pages has them.
  func dropOnChat(_ pasteboard: NSPasteboard) -> Bool {
    for page in family {
      let ids = page.draggedBlocks(pasteboard)
      guard let quote = page.quote(of: ids) else { continue }
      page.send(quote)
      return true
    }
    return false
  }

  private func send(_ quote: NotebookQuote) { (host ?? self).onAddToChat?(quote) }

  /// The menu of a line or of chosen words begins with the way into the chat.
  func chatMenu(over menu: NSMenu = NSMenu()) -> NSMenu {
    guard (host ?? self).onAddToChat != nil else { return menu }
    let item = NSMenuItem(title: Self.addToChatTitle, action: #selector(addToChat), keyEquivalent: "l")
    item.target = self
    if menu.numberOfItems > 0 { menu.insertItem(.separator(), at: 0) }
    menu.insertItem(item, at: 0)
    return menu
  }

  /// A right click on a line outside the choice chooses that line, as in the Finder.
  func lineMenu(row: Int) -> NSMenu? {
    guard matches == nil, !busy, visibleBlocks.indices.contains(row), (host ?? self).onAddToChat != nil else { return nil }
    let block = visibleBlocks[row]
    if !(isMultiSelect && selectedBlockIDs.contains(block.id)), state.blockID != block.id {
      switchToBlock(block, focus: true, caret: .start)
    }
    let menu = chatMenu()
    menu.addItem(.separator())
    add(moreEntries()[0], to: menu)
    return menu
  }
}
