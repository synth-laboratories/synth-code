// Undo brings back who wrote the open line together with its text.
import AppKit

/// The undo of the open text. While the text takes no change there is none, also in the Edit menu, and no step is used up.
@MainActor
final class NotebookTyping: UndoManager {
  private weak var text: NSTextView?

  init(of text: NSTextView) {
    self.text = text
    super.init()
    runLoopModes.append(Self.eventEnd)
  }

  private var isOpen: Bool { text?.isEditable == true }
  /// There are steps, and they wait until the text takes changes again.
  var waits: Bool { !isOpen && (super.canUndo || super.canRedo) }

  override var canUndo: Bool { isOpen && super.canUndo }
  override var canRedo: Bool { isOpen && super.canRedo }
  override func undo() { if isOpen { super.undo() } }
  override func redo() { if isOpen { super.redo() } }

  /// AppKit puts what one event does into one step. Of the keys that waited, each is an event of its own.
  func endEvent() {
    guard groupingLevel > 0 else { return }
    // The step ends when the run loop does. Nothing else runs in this mode, and it needs a port to run at all.
    let loop = RunLoop.current, port = Port()
    loop.add(port, forMode: Self.eventEnd)
    loop.run(mode: Self.eventEnd, before: Date())
    loop.remove(port, forMode: Self.eventEnd)
  }
  private static let eventEnd = RunLoop.Mode("NotebookTyping.eventEnd")
}

/// Undo and Redo of the Edit menu. The window would ask its own list of steps, which has none of this text.
extension NotebookBlockTextView {
  @objc func undo(_ sender: Any?) { typing.undo() }
  @objc func redo(_ sender: Any?) { typing.redo() }

  override func validateUserInterfaceItem(_ item: any NSValidatedUserInterfaceItem) -> Bool {
    switch item.action {
    case #selector(undo(_:)): typing.canUndo
    case #selector(redo(_:)): typing.canRedo
    default: super.validateUserInterfaceItem(item)
    }
  }
}

/// The writers of the open line before one step of undo. It belongs to that step alone: another step may have the same text.
@MainActor
final class NotebookLineStep {
  private var words: NotebookWords?
  /// The state of the line in the store that the words are of.
  private let base: Int
  private let isTyped: Bool
  private let digest: Int

  init(_ words: NotebookWords, base: Int) {
    (self.words, self.base, isTyped, digest) = (words, base, words.isPlain, words.text.hashValue)
  }

  var units: Int { words?.text.utf16.count ?? 0 }

  /// Forgets the words. Those that were all a person's are still known.
  func shorten() { words = nil }

  func isOf(_ text: String) -> Bool { text.hashValue == digest && words.map { $0.text == text } ?? true }

  /// The writers of TEXT in a line whose saved words are of BASE. Nil when this is not the step of TEXT.
  func words(of text: String, base: Int) -> NotebookWords? {
    guard isOf(text) else { return nil }
    guard let words else { return isTyped ? NotebookWords(typed: text) : nil }
    return base == self.base ? words : words.taken()
  }
}

/// The steps that the undo of one text holds.
struct NotebookLineSteps {
  private var load = 0, kept: [NotebookLineStep] = [], units = 0
  private static let mostUnits = 1_000_000
  /// While undo or redo runs: the line before it, and what it brings back.
  var from: NotebookLineStep?
  var to: NotebookLineStep?

  @MainActor
  mutating func keep(_ step: NotebookLineStep, load: Int) {
    if self.load != load { (self.load, kept, units) = (load, [], 0) }
    guard step.units > 0 else { return }
    kept.append(step)
    units += step.units
    while units > Self.mostUnits, kept.count > 1 {
      let oldest = kept.removeFirst()
      units -= oldest.units
      oldest.shorten()
    }
  }
}

@MainActor
extension NotebookWorkspace {
  func followSteps() {
    for (name, call) in [
      (NSNotification.Name.NSUndoManagerDidOpenUndoGroup, #selector(stepOpened)),
      (.NSUndoManagerWillUndoChange, #selector(stepStarts)), (.NSUndoManagerWillRedoChange, #selector(stepStarts)),
      (.NSUndoManagerDidUndoChange, #selector(stepEnded)), (.NSUndoManagerDidRedoChange, #selector(stepEnded)),
    ] {
      NotificationCenter.default.addObserver(self, selector: call, name: name, object: editor.typing)
    }
  }

  /// AppKit begins a step of undo, and the text is still the one before it. The writers go into the step first: AppKit makes
  /// a step longer while a person types on, but only while its own part is the last one.
  @objc private func stepOpened() {
    let undo = editor.typing
    guard undo.groupingLevel == 1, !undo.isUndoing, !undo.isRedoing else { return }
    register(lineStep(of: editor.string))
  }

  private func register(_ step: NotebookLineStep) {
    writers.steps.keep(step, load: editor.load)
    editor.typing.registerUndo(withTarget: self) { owner in
      MainActor.assumeIsolated { owner.take(step) }
    }
  }

  @objc private func stepStarts() {
    (writers.steps.from, writers.steps.to) = (lineStep(of: editor.string), nil)
  }

  /// The part of an undo or a redo that is about the writers. The text changes before or after it.
  private func take(_ step: NotebookLineStep) {
    if let from = writers.steps.to ?? writers.steps.from { register(from) }
    writers.steps.to = step
  }

  @objc private func stepEnded() {
    let step = writers.steps.to
    (writers.steps.from, writers.steps.to) = (nil, nil)
    let changes = editor.takeChanges().made
    guard step != nil || !changes.isEmpty || writers.line.map({ $0.words.text != editor.string }) ?? false else { return }
    lineStepped(to: step)
    remember()
    tintEditor()
    fitRow()
    refreshControls()
    planSave()
  }
}
