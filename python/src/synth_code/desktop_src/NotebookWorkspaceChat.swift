// SUB-1144. What a person chose in the notebook, on its way to the message box of the open agent session.
import AppKit

/// Text of a page with the place that it has there.
struct NotebookQuote: Equatable {
  let pageID: String?
  let place: String
  let text: String
  /// The blocks that the text is from: in page order.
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

  /// A selection never implies permission to include an unselected child or the rest of the page.
  func quote(of blockIDs: [String]) -> NotebookQuote? {
    let requested = Set(blockIDs)
    guard !requested.isEmpty, let response else { return nil }
    let rows = response.blocks.enumerated().filter { requested.contains($0.element.id) }
    guard rows.count == requested.count, let first = rows.first else { return nil }
    let blocks = rows.map(\.element)
    let text = blocks.count == 1 ? first.element.text : markdownList(blocks).text
    guard blocks.contains(where: { !$0.text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }) else { return nil }
    let page = response.pageTitle.map { NotebookDay.shown($0, .long) } ?? ""
    let numbers = IndexSet(rows.map { $0.offset + 1 })
    let ranges = numbers.rangeView.map { range in
      range.count == 1 ? String(range.lowerBound) : "\(range.lowerBound)–\(range.upperBound - 1)"
    }
    let place = page + (blocks.count == 1 ? ", line " : ", lines ") + ranges.joined(separator: ", ")
    return NotebookQuote(pageID: state.pageID, place: place, text: text, blockIDs: blocks.map(\.id))
  }

  @objc func addToChat() {
    guard response != nil, matches == nil, titling == nil else { return }
    takeInHand()
    // Saving can reset the editor selection. Keep the chosen words across that round trip.
    let chosen = isMultiSelect ? Array(selectedBlockIDs) : []
    let words = chosen.isEmpty ? ownSelection?.selectedText : nil
    let page = state.pageID
    let block = state.blockID
    afterSave { [weak self] in
      guard let self, self.state.pageID == page, block == nil || self.state.blockID == block else { return }
      if let words, !words.isEmpty, let id = self.state.blockID {
        guard !words.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return }
        self.send(NotebookQuote(pageID: page, place: self.place(of: id) ?? "", text: words, blockIDs: [id]))
      } else if let quote = self.quote(of: chosen.isEmpty ? [self.state.blockID].compactMap { $0 } : chosen) {
        self.send(quote)
      } else {
        self.showNotice("No text selected")
      }
    }
  }

  /// A drop of blocks on the message box. True when one of the open pages has them.
  func dropOnChat(_ pasteboard: NSPasteboard) -> Bool {
    guard let id = pasteboard.string(forType: Self.blockDragType) else { return false }
    for page in family where page.visibleBlocks.contains(where: { $0.id == id }) {
      let ids = page.isMultiSelect && page.selectedBlockIDs.contains(id) ? Array(page.selectedBlockIDs) : [id]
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
    guard matches == nil, !busy, visibleBlocks.indices.contains(row) else { return nil }
    let block = visibleBlocks[row]
    if !(isMultiSelect && selectedBlockIDs.contains(block.id)), state.blockID != block.id {
      switchToBlock(block, focus: true, caret: .start)
    }
    let menu = chatMenu()
    if menu.numberOfItems > 0 { menu.addItem(.separator()) }
    add(moreEntries()[0], to: menu)
    return menu
  }
}
