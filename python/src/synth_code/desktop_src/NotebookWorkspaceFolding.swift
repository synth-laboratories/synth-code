// Fold and Unfold hide and show what is in the open line. Zoom in shows the line alone, and Zoom out the page again.
import AppKit

/// The raw value is the code in the menu bar.
enum NotebookLineView: String, CaseIterable {
  case fold = "line/fold"
  case unfold = "line/unfold"
  case zoomIn = "line/zoom-in"
  case zoomOut = "line/zoom-out"

  var title: String {
    switch self {
    case .fold: "Fold"
    case .unfold: "Unfold"
    case .zoomIn: "Zoom in"
    case .zoomOut: "Zoom out"
    }
  }

  /// An arrow, with Command and Option.
  var key: String {
    let arrow = switch self {
    case .fold: NSUpArrowFunctionKey
    case .unfold: NSDownArrowFunctionKey
    case .zoomIn: NSRightArrowFunctionKey
    case .zoomOut: NSLeftArrowFunctionKey
    }
    return UnicodeScalar(arrow).map(String.init) ?? ""
  }

  /// The step of the editor, which waits for a save as Return and Tab do.
  var selector: Selector {
    switch self {
    case .fold: #selector(NotebookWorkspace.foldLine(_:))
    case .unfold: #selector(NotebookWorkspace.unfoldLine(_:))
    case .zoomIn: #selector(NotebookWorkspace.zoomIn(_:))
    case .zoomOut: #selector(NotebookWorkspace.zoomOut(_:))
    }
  }

  init?(_ selector: Selector) {
    guard let view = Self.allCases.first(where: { $0.selector == selector }) else { return nil }
    self = view
  }
}

@MainActor
extension NotebookWorkspace {
  @objc func foldLine(_ sender: Any?) { show(.fold) }
  @objc func unfoldLine(_ sender: Any?) { show(.unfold) }
  @objc func zoomIn(_ sender: Any?) { show(.zoomIn) }
  @objc func zoomOut(_ sender: Any?) { show(.zoomOut) }

  /// A choice in the menu bar, for the page that has the keyboard.
  func show(_ view: NotebookLineView) {
    let page = pageInHand
    guard mode != .agents, !page.hold(.step(view.selector)) else { return }
    _ = page.textView(page.editor, doCommandBy: view.selector)
  }

  func apply(_ view: NotebookLineView) {
    guard !isMultiSelect else { return }
    dismissAutocomplete()
    afterSave { [weak self] in
      guard let self else { return }
      switch view {
      case .fold, .unfold: self.fold(self.state.blockID, view == .fold)
      case .zoomIn: if let line = self.state.blockID { self.zoom(to: line) }
      case .zoomOut: self.zoom(to: nil)
      }
    }
  }

  /// Folding an ancestor of the caret moves the selection after saving the child's last edit.
  /// Otherwise restoring the caret would immediately reopen the line we just folded.
  func fold(_ line: String?, _ folded: Bool) {
    guard let block = response?.blocks.first(where: { $0.id == line }), branchIDs.contains(block.id),
      !state.dirty, !editor.hasMarkedText(), (foldBadgeText(for: block) != nil) != folded
    else { return }
    if folded {
      let holdsCaret = block.id != state.blockID && zoomTrail(for: state.blockID).contains { $0.id == block.id }
      if holdsCaret || isMultiSelect {
        select(block, focus: window?.firstResponder === editor)
        guard state.blockID == block.id, !state.dirty else { return }
      }
      if zoomID == block.id { zoomID = nil }
      revealed.remove(block.id)
      if block.collapsed == true {
        // A link or a zoom temporarily revealed an already folded parent.
        refreshOutline(focus: window?.firstResponder === editor)
        updateCaption()
        remember()
        return
      }
    }
    request(folded ? "collapse" : "expand", pageID: state.pageID, blockID: block.id)
  }

  /// The badge and the disclosure both describe what is visible on this page.
  func foldBadgeText(for block: NotebookBlock) -> String? {
    guard block.collapsed == true, !revealed.contains(block.id), zoomID != block.id,
      let count = descendantCounts[block.id], count > 0 else { return nil }
    return "+\(count)"
  }

  /// Ancestor chain from root to BLOCKID within the current page.
  func zoomTrail(for blockID: String?) -> [NotebookBlock] {
    guard let blockID, let blocks = response?.blocks else { return [] }
    let byID = Dictionary(uniqueKeysWithValues: blocks.map { ($0.id, $0) })
    var trail: [NotebookBlock] = []
    var seen = Set<String>()
    var cursor: String? = blockID
    while let id = cursor, seen.insert(id).inserted, let block = byID[id] {
      trail.append(block)
      cursor = block.parentID
    }
    return trail.reversed()
  }

  /// The page link and every ancestor above the current subtree.
  func zoomBreadcrumb() -> String? {
    let trail = zoomTrail(for: zoomID)
    guard !trail.isEmpty else { zoomPath.update([]); return nil }
    let pageName = response?.pageTitle.map { NotebookDay.shown($0, .short) } ?? "Page"
    let crumbs = trail.map { block -> String in
      let clean = block.reading.split(whereSeparator: \.isWhitespace).joined(separator: " ")
      if clean.isEmpty { return "Block" }
      return clean.count > 28 ? String(clean.prefix(27)) + "…" : clean
    }
    let titles = [pageName] + crumbs
    zoomPath.update(titles)
    let page = state.pageID, subtree = zoomID
    let ancestors = trail.map(\.id)
    zoomPath.open = { [weak self] index in
      guard let self, self.state.pageID == page, self.zoomID == subtree, self.matches == nil,
            !self.busy, !self.editor.hasMarkedText(), ancestors.indices.contains(index) else { return }
      self.dismissAutocomplete()
      self.afterSave { [weak self] in
        guard let self, self.state.pageID == page, self.zoomID == subtree,
              self.zoomTrail(for: subtree).map(\.id) == ancestors else { return }
        self.zoom(to: index == 0 ? nil : ancestors[index - 1])
      }
    }
    return titles.joined(separator: " › ")
  }

  func zoom(to line: String?) {
    guard zoomID != line else { return }
    zoomID = line
    refreshOutline(focus: window?.firstResponder === editor)
    updateCaption()
    remember()
  }
}

/// At any depth keep the page, immediate parent and current block in view. Earlier
/// ancestors remain available in a menu. The path contains no project URLs.
@MainActor
final class NotebookZoomPath: NSView {
  var open: ((Int) -> Void)?
  private var titles: [String] = []
  private var parts: [NSControl] = []
  private var separators: [NSTextField] = []
  var hasTrail: Bool { titles.count > 1 }

  func update(_ path: [String]) {
    guard titles != path else { return }
    titles = path
    subviews.forEach { $0.removeFromSuperview() }
    parts = []
    separators = []
    guard hasTrail else { open = nil; isHidden = true; return }
    let last = path.count - 1
    let indices = last > 3 ? [0, -1, last - 1, last] : Array(0...last)
    for index in indices {
      if !parts.isEmpty {
        let arrow = NSTextField(labelWithString: "›")
        arrow.font = .systemFont(ofSize: 13)
        arrow.textColor = NotebookWorkspace.quiet
        arrow.alignment = .center
        arrow.setAccessibilityElement(false)
        addSubview(arrow)
        separators.append(arrow)
      }
      let part: NSControl
      if index == last {
        let label = NSTextField(labelWithString: path[index])
        label.setAccessibilityLabel("Current block · " + path[index])
        part = label
      } else {
        let name = index < 0 ? "Earlier blocks" : (index == 0 ? "Whole page · " : "Zoom to · ") + path[index]
        let link = NSButton(title: index < 0 ? "…" : path[index], target: self, action: #selector(choose(_:)))
        link.isBordered = false
        link.contentTintColor = .linkColor
        link.alignment = .left
        link.tag = index
        link.setAccessibilityLabel(name)
        link.identifier = .init("notebook.zoom.\(index)")
        part = link
      }
      part.toolTip = index < 0 ? "Earlier blocks" : path[index]
      part.font = .systemFont(ofSize: 12, weight: index == last ? .regular : .medium)
      part.lineBreakMode = .byTruncatingTail
      parts.append(part)
      addSubview(part)
    }
    needsLayout = true
  }

  override func layout() {
    super.layout()
    guard !parts.isEmpty else { return }
    let gap = min(16, floor(bounds.width / CGFloat(3 * parts.count)))
    var room = max(0, bounds.width - gap * CGFloat(separators.count))
    var widths = [CGFloat](repeating: 0, count: parts.count)
    let sizes = parts.map { ceil($0.intrinsicContentSize.width) + 4 }
    // Give a short component its natural width before sharing space among longer ones.
    for (rank, i) in sizes.indices.sorted(by: { sizes[$0] < sizes[$1] }).enumerated() {
      widths[i] = min(sizes[i], floor(room / CGFloat(parts.count - rank)))
      room -= widths[i]
    }
    var x: CGFloat = 0
    for (i, item) in parts.enumerated() {
      if i > 0 {
        separators[i - 1].frame = NSRect(x: x, y: 1, width: gap, height: 17)
        x += gap
      }
      item.frame = NSRect(x: x, y: 0, width: widths[i], height: bounds.height)
      x += widths[i]
    }
  }

  @objc private func choose(_ sender: NSButton) {
    guard sender.tag == -1 else { open?(sender.tag); return }
    let menu = NSMenu()
    for i in 1..<(titles.count - 2) {
      let item = menu.addItem(withTitle: titles[i], action: #selector(pick(_:)), keyEquivalent: "")
      item.target = self
      item.tag = i
    }
    menu.popUp(positioning: nil, at: .zero, in: sender)
  }

  @objc private func pick(_ item: NSMenuItem) { open?(item.tag) }
}
