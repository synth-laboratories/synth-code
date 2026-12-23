import AppKit

/// What Advisor said about the turns of the Codex thread that is paired with this session, and whether those
/// turns are read now. The bridge says which turn each note is about and whether a newer one started since.
struct CodexTurns: Equatable {
  struct Note: Equatable {
    let text: String, turn: String, stale: Bool

    init?(_ row: Object) {
      guard let text = row["text"] as? String, let turn = row["turn"] as? String, let stale = row["stale"] as? Bool
      else { return nil }
      (self.text, self.turn, self.stale) = (text, turn, stale)
    }
  }

  /// `Codex turns · Waiting for Codex`
  let standing: String
  let turn: String?
  /// The oldest first, as in every conversation.
  let notes: [Note]

  init?(_ snapshot: Object) {
    guard let row = snapshot["codex_turns"] as? Object, let label = row["label"] as? String else { return nil }
    standing = "Codex turns · " + label
    turn = row["turn"] as? String
    notes = (row["notes"] as? [Object] ?? []).compactMap(Note.init).reversed()
  }

  /// Rows like every other alert of an agent, and last how the reading stands.
  var messages: [Desktop.Message] {
    var pairing = Desktop.Message(.notice, [standing, turn].compactMap { $0 }.joined(separator: "\n"), heading: standing)
    pairing.symbol = "link"
    return notes.map { note in
      var row = Desktop.Message(.notice, "Advisor · \(note.turn)\n\(note.text)", heading: "Advisor · \(note.turn)")
      row.stale = note.stale
      return row
    } + [pairing]
  }
}

extension Desktop.Message {
  private static let mark = " · Stale"

  /// The word that a newer turn started since, at the end of the heading.
  @MainActor func marked(_ text: NSAttributedString) -> NSAttributedString {
    guard stale, let heading else { return text }
    let marked = NSMutableAttributedString(attributedString: text)
    let end = (heading as NSString).length
    var look = marked.attributes(at: 0, effectiveRange: nil)
    look[.foregroundColor] = StateTone.warn.color
    marked.insert(NSAttributedString(string: Self.mark, attributes: look), at: end)
    return marked
  }
}
