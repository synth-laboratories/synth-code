// SUB-868. A page is deleted from More, and comes back from there: also after a restart, or when the answer was lost.
import AppKit

/// A page that was deleted here. The store finds what it held by the name of the change that did it.
struct NotebookDeletedPage: Codable, Equatable {
  let id: String
  let title: String
  let change: String
}

@MainActor
extension NotebookWorkspace {
  private static let deletedKept = 20

  func confirmDeletePage() {
    guard !busy, !state.dirty, let page = state.pageID else { return }
    let controller = NotebookConfirmPromptController(
      title: "Delete page?",
      confirmTitle: "Delete",
      onConfirm: { [weak self] in
        guard let self else { return }
        self.dismissPrompts()
        guard self.state.pageID == page else { return }
        self.request("page-delete", pageID: page, suffix: self.pageBefore)
      },
      onCancel: { [weak self] in self?.dismissPrompts() })
    presentPopoverPrompt(controller, anchor: moreButton)
  }

  /// Noted before CHANGE is sent, so that a lost answer loses no page. A page still in the notebook is not offered.
  func noteDeletion(of page: String?, change: String?) {
    guard let page, let change else { return }
    let main = host ?? self
    let title = response?.pages?.first { $0.id == page }?.title ?? response?.pageTitle ?? "Notebook"
    let others = (main.state.deletedPages ?? []).filter { $0.id != page }
    main.state.deletedPages = Array(([NotebookDeletedPage(id: page, title: title, change: change)] + others).prefix(Self.deletedKept))
    main.remember()
  }

  /// The newest first.
  var restorablePages: [NotebookDeletedPage] {
    guard host == nil, let pages = response?.pages else { return [] }
    let there = Set(pages.map(\.id))
    return (state.deletedPages ?? []).filter { !there.contains($0.id) }
  }

  func restorePage(_ id: String) {
    guard let page = restorablePages.first(where: { $0.id == id }) else { return }
    request("page-restore", pageID: page.id, text: page.change)
  }
}
