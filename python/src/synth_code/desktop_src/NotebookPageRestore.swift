// A page that comes back from the version history: the text of the open pages before it, undo after it.
import AppKit

@MainActor
extension NotebookWorkspace {
  private static let pageRestore = "roam/history_restore"

  /// The text that is open on any page is saved first, or stays in its tab. The project is another one then, so the
  /// restore is asked for again from a preview that knows it.
  func waitsForText(_ action: String) -> Bool {
    guard action == Self.pageRestore || action == "question/keep" else { return false }
    let open = family.filter { $0.state.dirty || $0.saving.token != nil || $0.editor.hasMarkedText() }
    open.forEach { $0.saveDraft() }
    return !open.isEmpty
  }

  /// A restore is a step like any other, so Undo takes it back on its page.
  func pageRestored(_ action: String, _ data: NotebookObject) {
    guard action == Self.pageRestore, let page = data["page_id"] as? String,
      let before = data["previous_revision"] as? String, let after = data["revision"] as? String else { return }
    recordStep(action, from: before, to: after, on: page, next: page)
  }
}
