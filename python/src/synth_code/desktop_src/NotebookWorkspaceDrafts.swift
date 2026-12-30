// The owning project keeps one editor. Inactive pages retain only position and unsaved text.
import AppKit

struct NotebookPageTab: Codable {
  let pageID: String?
  let title: String
  let blockID: String?
  let revision: String
  let draft: String?
  let original: String?
  let location: Int
  let length: Int
  let editorOffset: Double
  let outlineOffset: Double
  let zoomID: String?
  /// As in the state: a save of this page that has not answered, and the line it goes under.
  var saving: String?
  var savingUnder: String?
  /// What of the draft was copied, and from where.
  var copied: NotebookDraftWords?
  var sent: NotebookSentChange?

  var key: String { pageID.map { "page:" + $0 } ?? "day:" + title }
  var dirty: Bool { draft != nil }
}

@MainActor
extension NotebookWorkspace {
  var activeTab: NotebookPageTab? {
    guard let reply = response, let revision = state.revision, reply.pageID == state.pageID,
      state.projectID == reply.projectID else { return nil }
    return NotebookPageTab(pageID:state.pageID,title:reply.pageTitle ?? "Today",blockID:state.blockID,
      revision:revision,draft:state.dirty ? state.draft:nil,original:state.dirty ? state.original:nil,
      location:state.selectionLocation,length:state.selectionLength,editorOffset:state.editorOffset,
      outlineOffset:state.outlineOffset ?? 0,zoomID:zoomID,
      saving:state.saving,savingUnder:state.savingUnder,copied:state.dirty ? state.copied:nil,sent:state.sent)
  }

  func snapshotTab() {
    guard let tab = activeTab else { return }
    var tabs = state.tabs ?? []
    if let position = tabs.firstIndex(where:{ $0.key == tab.key }) {
      tabs[position] = tab
    } else {
      tabs.append(tab)
    }
    while tabs.count > 12, let index = tabs.firstIndex(where:{ !$0.dirty && $0.key != tab.key }) {
      tabs.remove(at:index)
    }
    state.tabs = tabs
    updateTabs()
  }

  // Called only for a successful navigation after the project fence has matched.
  func switchPage(_ value: NotebookResponse, action: String) {
    if state.pageID == nil, value.pageID != nil, ["append","capture","capture-at"].contains(action) {
      // After a start, or another folder, there is no page yet to take the name of the day from.
      let key = activeTab?.key ?? "day:" + (value.pageTitle ?? "Today")
      state.tabs?.removeAll(where:{ $0.key == key })
      return
    }
    let steps = ["undo","redo"].contains(action)
    guard steps || ["today","history","page","page-create","page-from-link","page-delete","page-restore"].contains(action) else { return }
    let deleted = action == "page-delete" || state.sent?.action == "page-delete"
    if closingTab == nil { snapshotTab() }
    if steps || deleted, let open = state.pageID, value.pages?.contains(where:{ $0.id == open }) == false { forget(page:open) }
    let key = value.pageID.map { "page:" + $0 } ?? "day:" + (value.pageTitle ?? "Today")
    // The day has its page now, and one tab.
    if value.pageID != nil {
      state.tabs?.removeAll(where:{ $0.pageID == nil && $0.title == value.pageTitle && !$0.dirty && $0.sent == nil })
    }
    if let active = activeTab {
      guard active.key != key else { return }
    } else if state.pageID == value.pageID {
      zoomID = state.tabs?.first(where:{ $0.key == key })?.zoomID
      return
    }
    let tab = state.tabs?.first(where:{ $0.key == key })
    (state.saving, state.savingUnder, state.sent) = (tab?.saving, tab?.savingUnder, tab?.sent)
    state.pageID = value.pageID
    state.blockID = tab?.blockID
    state.revision = tab?.revision ?? value.revision
    state.draft = tab?.draft ?? ""
    state.original = tab?.original ?? ""
    state.selectionLocation = tab?.location ?? 0
    state.selectionLength = tab?.length ?? 0
    state.editorOffset = tab?.editorOffset ?? 0
    state.outlineOffset = tab?.outlineOffset ?? 0
    zoomID = tab?.zoomID
    if zoomID != nil, !value.blocks.contains(where:{ $0.id == zoomID }) { zoomID = nil }
    state.copied = tab?.copied
    editor.string = state.draft
  }

  func updateTabs() {
    let tabs = state.tabs ?? []
    let current = showsPage ? activeTab?.key : nil
    // The page being written is saved by itself, so it is marked only when that failed.
    func unsaved(_ tab: NotebookPageTab) -> Bool {
      tab.dirty && (tab.key != activeTab?.key || saving.failure != nil || draftConflict != nil)
    }
    let shape = tabs.map { [$0.key,$0.title,unsaved($0) ? "draft":"", $0.key == current ? "open":""] }
    guard shape != renderedTabs else { return }
    renderedTabs = shape
    tabRow.subviews.forEach { $0.removeFromSuperview() }
    var x: CGFloat = 0
    for (index,tab) in tabs.enumerated() {
      let active = tab.key == current
      let title = (unsaved(tab) ? "•  ":"") + NotebookDay.shown(tab.title,.short)
      let button = NotebookPlainButton(title:title,target:self,action:#selector(activateTab(_:)))
      button.isBordered = false
      button.contentTintColor = active ? Self.ink : NotebookWorkspace.quiet
      button.font = .systemFont(ofSize:12,weight:active ? .semibold:.regular)
      button.lineBreakMode = .byTruncatingTail
      button.setAccessibilityLabel("Page tab " + title + (active ? ", selected":""))
      button.toolTip = title
      button.tag = index
      let width = max(60,min(168,ceil(button.intrinsicContentSize.width)+12))
      button.frame = NSRect(x:x,y:2,width:width,height:25)
      tabRow.addSubview(button)
      var end = x + width
      if !unsaved(tab), tabs.count > 1 {
        let close = NotebookPlainButton(image:NSImage(systemSymbolName:"xmark",accessibilityDescription:nil)
          ?? NSImage(),target:self,action:#selector(closeTab(_:)))
        close.setAccessibilityLabel("Close tab " + title)
        close.isBordered = false
        close.contentTintColor = .tertiaryLabelColor
        close.image = close.image?.withSymbolConfiguration(.init(pointSize:9,weight:.medium))
        close.tag = index
        close.frame = NSRect(x:end,y:4,width:16,height:21)
        tabRow.addSubview(close)
        end += 16
      }
      if active {
        let mark = NSView(frame:NSRect(x:x+4,y:0,width:max(0,end-x-8),height:2))
        mark.wantsLayer = true
        mark.layer?.backgroundColor = Self.ink.cgColor
        tabRow.addSubview(mark)
        selectedTabBounds = NSRect(x:x,y:0,width:end-x,height:28)
      }
      x = end + 9
    }
    tabRow.frame = NSRect(x:0,y:0,width:x,height:28)
    needsLayout = true
  }

  @objc func activateTab(_ sender: NSButton) { openTab(sender.tag) }

  func openTab(_ index: Int) {
    guard let tabs = state.tabs, tabs.indices.contains(index), !busy else { return }
    let tab = tabs[index]
    if let pageID = tab.pageID { navigate(pageID:pageID) }
    else { today() }
  }

  @objc func closeTab(_ sender: NSButton) {
    guard !busy, settled({ [weak self] in self?.closeTab(sender) }), var tabs = state.tabs, tabs.count > 1,
      tabs.indices.contains(sender.tag), !tabs[sender.tag].dirty else { return }
    let tab = tabs.remove(at:sender.tag)
    state.tabs = tabs
    if activeTab?.key == tab.key {
      closingTab = tab.key
      openTab(min(sender.tag,tabs.count-1))
    } else { remember() }
  }

  func advanceTab(_ delta: Int) {
    guard let tabs = state.tabs, tabs.count > 1,
      let index = tabs.firstIndex(where:{ $0.key == activeTab?.key }) else { return }
    openTab((index+delta+tabs.count)%tabs.count)
  }

  func restoreOutlineOffset() {
    guard let offset = state.outlineOffset, offset.isFinite else { return }
    let y = min(max(0,offset),max(0,Double(table.bounds.height-tableScroll.contentSize.height)))
    tableScroll.contentView.scroll(to:NSPoint(x:0,y:y))
    tableScroll.reflectScrolledClipView(tableScroll.contentView)
  }

  enum DraftDecision { case current, edit, copy }

  func compareDraft() {
    guard let conflict = draftConflict else { return }
    let latest = conflict.blocks.first(where: { $0.id == state.blockID })
    let body = [
      "On disk", latest?.text ?? "Unavailable", "", "Your draft", state.draft,
      "", "Original", state.original,
    ].joined(separator: "\n")
    let controller = NotebookCompareDraftController(
      title: latest == nil ? "Block no longer on this page" : "Block changed on disk",
      body: body,
      allowEditAgainstCurrent: latest != nil,
      onDecision: { [weak self] decision in
        guard let self else { return }
        self.dismissPrompts()
        if let decision { self.resolveDraft(decision) }
      })
    presentSheetPrompt(controller)
  }

  // No resolution writes to the project. A subsequent Save compares against the reviewed revision.
  func resolveDraft(_ decision: DraftDecision) {
    guard let conflict = draftConflict, conflict.projectID == state.projectID,
      conflict.pageID == state.pageID else { return }
    settleStray()
    let current = conflict.blocks.first(where:{ $0.id == state.blockID })
    guard decision != .edit || current != nil else { return }
    let kept = state.dirty
    if kept { putAside(state.draft) }
    state.revision = conflict.revision
    if decision == .copy || current == nil { state.blockID = nil }
    state.original = decision == .copy ? "" : current?.text ?? ""
    if decision == .current { editor.string = state.original }
    state.draft = editor.string
    if decision != .current { lineMoved() }
    draftConflict = nil
    refreshOutline(focus:true)
    remember()
    refreshControls()
    status.stringValue = state.dirty ? "" : kept ? "On disk · Draft retained" : "On disk"
    planSave()
  }
}
