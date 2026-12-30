// SUB-868 / SUB-1145. The name of a page is typed where it stands, without a dialog.
import AppKit

/// The page name being typed. The store takes no page without a name, so nothing is stored before there is one.
struct NotebookTitling {
  enum Target: Equatable {
    case newPage
    case rename(pageID: String)
  }

  let target: Target
  /// The block had the keyboard and gets it back.
  let fromEditor: Bool
  /// The name was finished while another request ran.
  var waits = false
}

@MainActor
extension NotebookWorkspace: NSTextFieldDelegate {
  var opensNewPage: Bool { titling?.target == .newPage }
  /// Results belong to no page, and a page without a name is not one of the list yet.
  var showsPage: Bool { !opensNewPage && matches == nil }

  func goToToday() {
    if mode == .agents { setMode(.notebook) }
    if !hold(.today) { today() }
  }

  func createPageWhenReady() {
    if !hold(.newPage) { newPage() }
  }

  func refreshHeading() {
    guard titling == nil else { return }
    if let matches { heading.stringValue = Self.found(matches.count, by: resultsTitle) }
    else { heading.stringValue = response?.pageTitle.map { NotebookDay.shown($0, .long) } ?? "Today" }
  }

  static func resultsTitle(_ action: String, query: String) -> String {
    switch action {
    case "links": return "Links"
    case "backlinks": return "Linked references"
    case "claims": return "Open claims"
    default: return query
    }
  }

  static func found(_ matches: Int, by title: String) -> String {
    let count = matches == 0 ? "No results" : "\(matches) " + (matches == 1 ? "result" : "results")
    return title.isEmpty ? count : title + " · " + count
  }

  func updateCaption() {
    refreshClaims()
    guard matches == nil, !opensNewPage else { contextLine.stringValue = ""; zoomPath.update([]); return }
    let count = response?.blocks.count ?? 0
    let questions = response?.blocks.filter(\.question).count ?? 0
    var labels = ["Local"]
    if count > 0 { labels.append("\(count) " + (count == 1 ? "block" : "blocks")) }
    if questions > 0 { labels.append("\(questions) " + (questions == 1 ? "question" : "questions")) }
    if response?.claimsUnreadable == true { labels.append("Claim records unreadable") }
    if isMultiSelect { labels.append("\(selectedBlockIDs.count) selected") }
    if let trail = zoomBreadcrumb() { labels[0] = trail }
    contextLine.stringValue = labels.joined(separator: "   ·   ")
  }

  func beginTitle(_ target: NotebookTitling.Target) {
    guard titling == nil else {
      if titling?.target == target { window?.makeFirstResponder(heading) }
      return
    }
    guard !busy, let response else { return }
    guard draftConflict == nil else { compareDraft(); return }
    if case .rename = target, state.dirty { return }
    if matches != nil { clearResults() }
    dismissPrompts()
    dismissAutocomplete()
    remember()
    titling = NotebookTitling(target: target, fromEditor: window?.firstResponder === editor)
    heading.stringValue = target == .newPage ? "" : response.pageTitle ?? ""
    heading.placeholderString = "Untitled"
    heading.isEditable = true
    heading.isSelectable = true
    heading.focusRingType = .none
    heading.delegate = self
    heading.setAccessibilityLabel(target == .newPage ? "New page title" : "Page title")
    showTitling()
    window?.makeFirstResponder(heading)
    (heading.currentEditor() as? NSTextView)?.insertionPointColor = Self.ink
  }

  func commitTitle() {
    guard let titling else { return }
    let title = heading.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !title.isEmpty else { return }
    guard !busy else { self.titling?.waits = true; return }
    if saving.token != nil, holdAsked(.title) { return }
    switch titling.target {
    case .newPage: request("page-create", text: title)
    case .rename(let pageID):
      if title == response?.pageTitle { cancelTitle() }
      else { request("page-rename", pageID: pageID, text: title) }
    }
  }

  /// True when another page can open now. An empty name is taken back. A written one is stored first, and the page opens then.
  func titleSettled(leavingFor page: String?, block: String?) -> Bool {
    guard titling != nil, page != state.pageID else { return true }
    if heading.stringValue.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty { cancelTitle(returnsKeyboard: false) }
    else { commitTitle() }
    guard titling != nil else { return true }
    if let page { pendingNavigation = (page, block) } else { pendingToday = true }
    return false
  }

  func cancelTitle(returnsKeyboard: Bool = true) {
    guard let titling else { return }
    endTitle()
    showTitling()
    guard returnsKeyboard else { return }
    if titling.fromEditor { write() } else { window?.makeFirstResponder(table) }
  }

  func endTitle() {
    guard titling != nil else { return }
    titling = nil
    heading.abortEditing()
    heading.delegate = nil
    heading.isEditable = false
    heading.isSelectable = false
    heading.setAccessibilityLabel(nil)
    // A block takes the keyboard only while it shows.
    tableScroll.isHidden = false
    refreshHeading()
  }

  private func showTitling() {
    refreshControls()
    updateCaption()
    markPlace()
    updateTabs()
    layoutNotebook()
  }

  /// The side bar marks the page that is shown.
  func markPlace() {
    guard treeEnabled, let response else { return }
    projectTree.showPages(
      response.pages ?? [], selected: showsPage ? response.pageID : nil, today: showsPage && response.today == true)
  }

  func control(_ control: NSControl, textView: NSTextView, doCommandBy selector: Selector) -> Bool {
    guard control === heading, titling != nil else { return false }
    switch selector {
    case #selector(NSResponder.insertNewline(_:)), #selector(NSResponder.insertTab(_:)): commitTitle()
    case #selector(NSResponder.cancelOperation(_:)): cancelTitle()
    default: return false
    }
    return true
  }

  func controlTextDidEndEditing(_ notification: Notification) {
    guard notification.object as? NSTextField === heading, titling != nil else { return }
    if heading.stringValue.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
      cancelTitle(returnsKeyboard: false)
    } else {
      commitTitle()
    }
  }
}
