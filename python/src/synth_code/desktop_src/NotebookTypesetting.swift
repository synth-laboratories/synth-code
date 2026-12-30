#if SYNTH_NOTEBOOK
import AppKit

/// Formulas on the notebook's pages: found, drawn and read aloud as in the conversation beside them.
@MainActor
extension NotebookCodingHost {
  static func typesetFormulas(in workspace: NotebookWorkspace) {
    NotebookInlineFormatter.formulas = reading { [weak workspace] in workspace?.redrawRows() }
  }

  /// REDRAW runs once when the pictures that a page waits for are there.
  static func reading(redraw: @escaping @MainActor () -> Void) -> NotebookFormulaReading {
    let reader = FormulaReader.shared
    var coming = [Formula]()
    return NotebookFormulaReading(
      places: { text, macros in
        let read = reader.read(text, after: earlier(macros))
        let missing = read.formulas.filter { $0.mathML != nil && FormulaPictures.shared.picture($0) == nil }
        var isComing = false
        if !missing.isEmpty {
          coming += missing.filter { !coming.contains($0) }
          isComing = !FormulaPictures.shared.ready(coming, for: .notebook, then: { coming = []; redraw() })
          if !isComing { coming = [] }
        }
        return places(of: read, isComing: isComing)
      },
      spoken: { reader.words($0, \.spoken, after: earlier($1)) },
      plain: { reader.words($0, \.plain) },
      whole: { whole($0, reader) })
  }

  /// A page has one voice, so its lines may not change what the manuscript or LaTeX itself says.
  private static func earlier(_ macros: [String]) -> [FormulaDefinition] {
    macros.map { FormulaDefinition(owner: .agent, text: $0) }
  }

  /// Every formula of a text by where it stands in the text as it was written.
  private static func places(of read: FormulaText, isComing: Bool) -> [NotebookFormulaPlace] {
    var offset = 0
    return read.marked.unicodeScalars.compactMap { scalar in
      guard let formula = read.formula(scalar) else { offset += scalar.utf16.count; return nil }
      let start = offset
      offset += formula.tex.utf16.count
      return NotebookFormulaPlace(start: start, end: offset, shown: shown(formula, isComing: isComing))
    }
  }

  private static func shown(_ formula: Formula, isComing: Bool) -> NotebookFormula {
    if let picture = FormulaPictures.shared.picture(formula) {
      let ink = NotebookWorkspace.text
      let drawn = NSMutableAttributedString(attachment: FormulaAttachment(formula, picture: picture, ink: ink, scale: 1))
      drawn.addAttributes([.font: NotebookWorkspace.font(false), .foregroundColor: ink], range: NSRange(location: 0, length: drawn.length))
      return .drawn(drawn)
    }
    if formula.defines { return .definition }
    return isComing && formula.mathML != nil ? .coming : .source(reason: formula.refusal)
  }

  /// The notebook ends a cut text with this mark.
  private static let cut = "…"

  private static func whole(_ text: String, _ reader: FormulaReader) -> String {
    guard text.hasSuffix(cut) else { return text }
    let read = reader.read(String(text.dropLast(cut.count)), arriving: true)
    return read.holdsEnd ? read.written(read.marked) + cut : text
  }

  /// Formulas may use what the project's manuscript defines. A manuscript that cannot be read defines
  /// nothing, and its own page says why.
  func readMacros() {
    let service = controller.service
    guard let id = controller.currentID, let root = controller.workspace.project else { return }
    Task { [weak self] in
      let sources = await Task.detached { () -> [String] in
        let found = try? service.run(root, request: ["action": "paper/macros", "params": NotebookObject(), "project_id": id])
        return (found?["sources"] as? [NotebookObject] ?? []).compactMap { $0["text"] as? String }
      }.value
      guard let self, controller.currentID == id, FormulaReader.shared.define(sources) else { return }
      controller.workspace.redrawRows()
      desktop?.redrawFormulas()
    }
  }
}
#endif
