// SUB-867. What undo and redo take back: the changes of the page with the keyboard, the newest first.
import AppKit

/// One change that was written: the revisions before and after it, and the pages it was made on.
struct NotebookStep: Equatable {
  let before: String
  var after: String
  /// A day that has no page yet is "".
  var pages: Set<String>
}

/// The changes of one project. The main page and the pages beside have the same ones.
@MainActor
final class NotebookSteps {
  enum Way { case undo, redo }
  private static let kept = 50
  private var done: [NotebookStep] = []
  private var undone: [NotebookStep] = []

  func last(_ way: Way, on page: String?) -> NotebookStep? {
    (way == .undo ? done : undone).last { $0.pages.contains(page ?? "") }
  }

  /// A new change. With CONTINUES it is more of the last one, unless something else was written in between.
  func add(from before: String, to after: String, on pages: [String?], continues: Bool = false) {
    let pages = Set(pages.map { $0 ?? "" })
    undone.removeAll { !$0.pages.isDisjoint(with: pages) }
    if continues, let last = done.indices.last, done[last].after == before, !done[last].pages.isDisjoint(with: pages) {
      done[last].after = after
      return
    }
    done.append(NotebookStep(before: before, after: after, pages: pages))
    done = trimmed(done)
  }

  /// STEP was taken back, which is a change too. It goes to the other list.
  func turned(_ step: NotebookStep, _ way: Way, from before: String, to after: String, on pages: [String?]) {
    let turned = NotebookStep(before: before, after: after, pages: step.pages.union(pages.map { $0 ?? "" }))
    if way == .undo {
      done.removeAll { $0 == step }
      undone.append(turned)
    } else {
      undone.removeAll { $0 == step }
      done.append(turned)
    }
  }

  /// STEP cannot be taken back from PAGE. The one before it is next there.
  func leave(_ step: NotebookStep, on page: String?) {
    func without(_ steps: [NotebookStep]) -> [NotebookStep] {
      steps.compactMap {
        guard $0 == step else { return $0 }
        var rest = $0
        rest.pages.remove(page ?? "")
        return rest.pages.isEmpty ? nil : rest
      }
    }
    (done, undone) = (without(done), without(undone))
  }

  private func trimmed(_ steps: [NotebookStep]) -> [NotebookStep] {
    var counts: [String: Int] = [:]
    return steps.reversed().filter { step in
      step.pages.forEach { counts[$0, default: 0] += 1 }
      return step.pages.contains { counts[$0, default: 0] <= Self.kept }
    }.reversed()
  }
}

@MainActor
extension NotebookWorkspace {
  func restoreRevision(undo: Bool) {
    guard settled({ [weak self] in self?.restoreRevision(undo: undo) }), !state.dirty, !busy else { return }
    // A change that was not answered comes first: when it was made, it is the one to take back.
    let action = undo ? "undo" : "redo"
    if asksFirst(before: action, { [weak self] in self?.restoreRevision(undo: undo) }) { return }
    guard let step = steps.last(undo ? .undo : .redo, on: state.pageID) else { return }
    request(action, pageID: state.pageID, text: step.before, suffix: pageBefore)
  }

  /// AppKit takes the keyboard from a list that is turned off. It comes back with the list, when nothing else took it.
  func enableTable(_ on: Bool) {
    if !on, window?.firstResponder === table { powerState.tableHeld = true }
    table.isEnabled = on
    guard on, powerState.tableHeld else { return }
    powerState.tableHeld = false
    if window?.firstResponder === window { window?.makeFirstResponder(table) }
  }

  /// The revision a step of undo or redo made, so that only this step is taken back.
  func revisionMade(by action: String) -> String? {
    guard ["undo", "redo"].contains(action) else { return nil }
    return steps.last(action == "undo" ? .undo : .redo, on: state.pageID)?.after
  }

  /// Something else changed the same lines. They stay as they are, and the step before is next.
  func stepChanged(_ action: String, _ error: Error) {
    guard case NotebookBridge.Failure.refused("step_changed") = error,
      let step = steps.last(action == "undo" ? .undo : .redo, on: state.pageID) else { return }
    steps.leave(step, on: state.pageID)
    status.stringValue = action == "undo" ? "Not undone · Changed since" : "Not redone · Changed since"
  }

  /// The revision before a change is a step for undo. PAGE was open when it was made, NEXT is open after it.
  func recordStep(_ action: String, from before: String?, to revision: String, on page: String?, next: String?) {
    guard let before, before != revision else { return }
    if ["undo", "redo"].contains(action) {
      let way: NotebookSteps.Way = action == "undo" ? .undo : .redo
      if let step = steps.last(way, on: page) { steps.turned(step, way, from: before, to: revision, on: [page, next]) }
    } else {
      // The pauses in one stretch of writing and its end are one step.
      steps.add(from: before, to: revision, on: [page, next],
        continues: action == "edit" && saving.stretch != nil && saving.stretch == state.blockID)
    }
    saving.stretch = nil
  }
}
