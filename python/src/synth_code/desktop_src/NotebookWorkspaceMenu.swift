// SUB-868 / SUB-1145. More: the commands of a page, a block and its links. What the menu bar holds is not repeated here.
import AppKit

enum NotebookCommand: Equatable {
  case zoom, fold, indent, outdent, merge, moveBelow(blockID: String), copyMarkdown, delete
  case question, analyst, reviewer, authors, followLinks, backlinks, claims, complete, paste
  case rename, history, deletePage, restorePage(String), search, reload, recover(String), drop(String), undo, redo

  /// The command works on the project, so the open text is saved before it.
  var needsSavedText: Bool {
    switch self {
    case .zoom, .copyMarkdown, .question, .complete, .paste, .search, .drop: return false
    default: return true
    }
  }
}

struct NotebookMenuEntry {
  enum Action {
    case run(NotebookCommand)
    case choose([NotebookMenuEntry])
  }

  let title: String
  let action: Action
  var isEnabled = true
  var key = ""
  var modifiers: NSEvent.ModifierFlags = [.command]
}

extension NSMenu {
  /// Where the top left corner goes on a screen, for a menu of SIZE that belongs to ANCHOR: below it, above it when
  /// there is no room below, and as far down as it fits when there is room on neither side.
  static func corner(_ size: NSSize, at x: CGFloat, by anchor: NSRect, on screen: NSRect) -> NSPoint {
    let left = max(screen.minX, min(x, screen.maxX - size.width))
    if anchor.minY - size.height >= screen.minY { return NSPoint(x: left, y: anchor.minY) }
    let above = anchor.maxY + size.height
    return NSPoint(x: left, y: above <= screen.maxY ? above : min(screen.maxY, screen.minY + size.height))
  }
}

@MainActor
extension NotebookWorkspace {
  /// Opens MENU under ANCHOR, a part of VIEW, and on the screen as a whole.
  func open(_ menu: NSMenu, by anchor: NSRect, in view: NSView) {
    guard let window = view.window, let screen = window.screen ?? NSScreen.main else {
      return presentMenu(menu, NSPoint(x: anchor.minX, y: view.isFlipped ? anchor.maxY : anchor.minY), view)
    }
    let place = window.convertToScreen(view.convert(anchor, to: nil))
    let corner = NSMenu.corner(menu.size, at: place.minX, by: place, on: screen.visibleFrame)
    presentMenu(menu, view.convert(window.convertPoint(fromScreen: corner), from: nil), view)
  }

  /// Three groups: the block, what belongs to it, and the page.
  func moreEntries() -> [[NotebookMenuEntry]] {
    let settled = draftConflict == nil
    let block = response?.blocks.first { $0.id == state.blockID }
    let single = settled && block != nil && !isMultiSelect && matches == nil
    let siblings = (response?.blocks ?? []).filter { $0.parentID == block?.parentID }
    let place = siblings.firstIndex { $0.id == block?.id }
    let page = settled && state.pageID != nil && matches == nil

    let nested = isMultiSelect ? topLevelSelectedBlocks() : matches == nil ? [block].compactMap { $0 } : []
    func nestable(_ step: NotebookOutlineStep) -> Bool { settled && nested.contains { canNest($0, step) } }
    let indent = NotebookMenuEntry(
      title: "Indent", action: .run(.indent), isEnabled: nestable(.indent), key: "\t", modifiers: [])
    let outdent = NotebookMenuEntry(
      title: "Outdent", action: .run(.outdent), isEnabled: nestable(.outdent), key: "\t", modifiers: [.shift])
    let first: [NotebookMenuEntry]
    if isMultiSelect {
      first = [
        indent, outdent,
        .init(title: "Copy Markdown", action: .run(.copyMarkdown), key: "c"),
        .init(title: "Delete \(selectedBlockIDs.count) blocks", action: .run(.delete), isEnabled: settled),
      ]
    } else {
      let others = siblings.filter { $0.id != block?.id }.map {
        NotebookMenuEntry(title: String($0.text.prefix(72)), action: .run(.moveBelow(blockID: $0.id)))
      }
      first = [
        .init(title: zoomID != nil && zoomID == block?.id ? "Zoom out" : "Zoom in", action: .run(.zoom), isEnabled: single),
        .init(title: block.flatMap(foldBadgeText) != nil ? "Unfold" : "Fold", action: .run(.fold),
          isEnabled: single && block.map { branchIDs.contains($0.id) } == true),
        indent, outdent,
        .init(title: "Merge with next", action: .run(.merge), isEnabled: single && place.map { $0 + 1 < siblings.count } == true),
        .init(title: "Move below", action: .choose(others), isEnabled: single && !others.isEmpty),
        .init(title: "Authors", action: .run(.authors), isEnabled: single && block?.text.isEmpty == false),
        .init(title: "Delete block", action: .run(.delete), isEnabled: single),
      ]
    }
    var last: [NotebookMenuEntry] = [
      .init(title: "Rename page", action: .run(.rename), isEnabled: page),
      .init(title: "Version history", action: .run(.history), isEnabled: page),
      .init(title: "Delete page", action: .run(.deletePage), isEnabled: page),
      .init(title: "Search notes", action: .run(.search), key: "f"),
      .init(title: "Reload page", action: .run(.reload), isEnabled: settled),
      .init(title: "Undo edit", action: .run(.undo), isEnabled: settled && steps.last(.undo, on: state.pageID) != nil, key: "z"),
      .init(title: "Redo edit", action: .run(.redo), isEnabled: settled && steps.last(.redo, on: state.pageID) != nil, key: "z", modifiers: [.command, .shift]),
    ]
    let deleted = restorablePages.map {
      NotebookMenuEntry(title: NotebookDay.shown($0.title, .short), action: .run(.restorePage($0.id)), isEnabled: settled)
    }
    if !deleted.isEmpty { last.append(.init(title: "Restore page", action: .choose(deleted))) }
    let kept = state.putAside.map { text in
      NotebookMenuEntry(title: text.shown, action: .choose([
        .init(title: "Put back", action: .run(.recover(text.text)), isEnabled: settled, key: ""),
        .init(title: "Discard", action: .run(.drop(text.text)), key: ""),
      ]))
    }
    if !kept.isEmpty { last.append(.init(title: "Recovered drafts", action: .choose(kept))) }
    return [
      first,
      [
        .init(title: "Question details", action: .run(.question), isEnabled: single),
        .init(title: "Ask new analyst", action: .run(.analyst), isEnabled: single),
        .init(title: "Ask new reviewer", action: .run(.reviewer), isEnabled: single),
        .init(title: "Follow links", action: .run(.followLinks), isEnabled: single && block?.links?.isEmpty == false),
        .init(title: "Linked references", action: .run(.backlinks), isEnabled: settled && (block != nil || state.pageID != nil)),
        .init(title: "Open claims", action: .run(.claims), isEnabled: settled && response != nil),
        .init(title: "Complete reference", action: .run(.complete), isEnabled: editor.isEditable, key: " ", modifiers: [.control]),
        .init(title: "Paste outline", action: .run(.paste), isEnabled: matches == nil, key: "v", modifiers: [.command, .shift]),
      ],
      last,
    ]
  }

  @objc func more() {
    let menu = NSMenu()
    for (index, group) in moreEntries().enumerated() {
      if index > 0 { menu.addItem(.separator()) }
      add(group, to: menu)
    }
    open(menu, by: moreButton.bounds, in: moreButton)
  }

  func add(_ entries: [NotebookMenuEntry], to menu: NSMenu) {
    menu.autoenablesItems = false
    for entry in entries {
      let item = NSMenuItem(title: entry.title, action: nil, keyEquivalent: entry.key)
      item.keyEquivalentModifierMask = entry.modifiers
      item.isEnabled = entry.isEnabled
      switch entry.action {
      case .run(let command):
        item.action = #selector(menuAction(_:))
        item.target = self
        item.representedObject = command
      case .choose(let choices):
        let choicesMenu = NSMenu()
        add(choices, to: choicesMenu)
        item.submenu = choicesMenu
      }
      menu.addItem(item)
    }
  }

  @objc func menuAction(_ sender: NSMenuItem) {
    guard let command = sender.representedObject as? NotebookCommand else { return }
    run(command)
  }

  func run(_ command: NotebookCommand) {
    if state.dirty, command.needsSavedText {
      afterSave { [weak self] in self?.run(command) }
      return
    }
    let block = response?.blocks.first { $0.id == state.blockID }
    switch command {
    case .zoom: openBlock()
    case .fold:
      guard let block else { return }
      fold(block.id, foldBadgeText(for: block) == nil)
    case .merge:
      guard let block else { return }
      request("merge", pageID: state.pageID, blockID: block.id)
    case .moveBelow(let target):
      guard let block else { return }
      request("move", pageID: state.pageID, blockID: block.id, suffix: target)
    case .indent, .outdent:
      if isMultiSelect { command == .indent ? bulkIndent() : bulkOutdent(); return }
      if block != nil { nest(command == .indent ? .indent : .outdent) }
    case .copyMarkdown: copySelectedBlocksAsMarkdown()
    case .delete:
      if isMultiSelect { bulkDelete(confirmed: false); return }
      guard let block else { return }
      confirmDeleteBlocks([block.id])
    case .question: startQuestion()
    case .analyst: askNew("analyst")
    case .reviewer: askNew("reviewer")
    case .authors:
      if let block { showAuthors(of: block.id) }
    case .followLinks: showLinks("links")
    case .backlinks: showLinks("backlinks")
    case .claims: showClaims()
    case .complete: completeReference()
    case .paste: _ = pasteOutlineFromPasteboard(NSPasteboard.general, forceOutline: true)
    case .rename: renamePage()
    case .history:
      takeInHand()
      onResearchAction?("history", ownSelection)
    case .deletePage: confirmDeletePage()
    case .restorePage(let page): restorePage(page)
    case .search: promptSearch()
    case .reload: reloadIfClean()
    case .recover(let text): recoverDraft(text)
    case .drop(let text): dropDraft(text)
    case .undo: restoreRevision(undo: true)
    case .redo: restoreRevision(undo: false)
    }
  }

  private func askNew(_ role: String) {
    guard !state.dirty, ownSelection?.blockID != nil else {
      status.stringValue = "Saved block required"
      return
    }
    takeInHand()
    onResearchAction?(role, ownSelection)
  }

  private func showLinks(_ kind: String) {
    guard !state.dirty else { return }
    request(kind, pageID: state.pageID, blockID: state.blockID)
  }
}
