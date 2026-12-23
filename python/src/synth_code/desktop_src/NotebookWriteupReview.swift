import Foundation

/// Asks the attached run's Advisor to read a write-up draft, and has the draft drawn again when the answer changes.
///
/// What the page says about the review is the draft's own word. Nothing here words, keeps or judges a result.
@MainActor
final class NotebookWriteupReview {
  struct Draft: Hashable {
    let owner: String
    let root: String
    let question: String?

    fileprivate var arguments: Object {
      ["owner": owner, "notes_root": root, "question_id": question.map { $0 as Any } ?? NSNull()]
    }
  }

  /// The waits between the questions, 45 seconds in all.
  nonisolated static let pauses: [Duration] = [.seconds(1), .seconds(2), .seconds(4), .seconds(8), .seconds(15), .seconds(15)]

  private let run: (_ action: String, _ arguments: Object) async throws -> Object
  private let pauses: [Duration]
  private var asking = [Draft: Task<Void, Never>]()
  /// The answer a draft was drawn again for. That drawing asks nobody.
  private var answered = [Draft: NSDictionary]()

  init(pauses: [Duration] = pauses, run: @escaping (_ action: String, _ arguments: Object) async throws -> Object) {
    self.pauses = pauses
    self.run = run
  }

  /// The page shows DRAFT with REVIEW, as the notebook delivered it.
  func shown(_ draft: Draft, review: Object?, redraw: @escaping () -> Void) {
    guard let review, review["state"] as? String == "not_reviewed" else { return }
    if let answer = answered.removeValue(forKey: draft), answer.isEqual(to: review) { return }
    guard asking[draft] == nil else { return }
    asking[draft] = Task { [weak self] in
      await self?.ask(draft, shown: review as NSDictionary, redraw: redraw)
      self?.asking[draft] = nil
    }
  }

  func stop() {
    asking.values.forEach { $0.cancel() }
    asking.removeAll()
    answered.removeAll()
  }

  /// A run that is not attached, or works in another folder, refuses. The draft then keeps saying that nobody was asked.
  private func ask(_ draft: Draft, shown: NSDictionary, redraw: () -> Void) async {
    var shown = shown
    for pause in [Duration.zero] + pauses {
      try? await Task.sleep(for: pause)
      guard !Task.isCancelled, let reply = try? await run("notebook-writeup-review", draft.arguments),
        !Task.isCancelled, let state = reply["state"] as? String else { return }
      if !shown.isEqual(to: reply) {
        shown = reply as NSDictionary
        answered[draft] = shown
        redraw()
      }
      guard state == "not_reviewed", reply["reason"] as? String == "advisor_late" else { return }
    }
  }
}
