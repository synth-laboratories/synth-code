#if SYNTH_NOTEBOOK
import AppKit

/// A local model is an annotation on one completed reply. Neither a suggested claim nor
/// a citation identifier authorizes a network read, a draft edit, a save or another turn.
struct NotebookPoolingRequest: Equatable {
  struct Values: Equatable {
    let trial: PoolingTrial
    let claim: PoolingTrial.Claim?
    let citation: String?

    init?(_ fields: Object) {
      func integer(_ key: String, within range: ClosedRange<Int>) -> Int? {
        guard let number = fields[key] as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID(),
              let value = number as? Int, range.contains(value) else { return nil }
        return value
      }
      guard Set(fields.keys).isSubset(of: ["correlation", "weight", "claim", "citation"]),
            let rho = integer("correlation", within: -100...100),
            let weight = integer("weight", within: 0...100) else { return nil }
      let claim = (fields["claim"] as? String).flatMap(PoolingTrial.Claim.init(rawValue:))
      guard fields["claim"] == nil || claim != nil else { return nil }
      let citation = fields["citation"] as? String
      if fields["citation"] != nil {
        guard claim != nil, let citation, EvidenceCitation.abstract(citation) != nil else { return nil }
      }
      self.trial = PoolingTrial(correlation: rho, weight: weight)
      self.claim = claim
      self.citation = citation
    }
  }

  let turn: String
  let sequence: Int
  let words: String
  let values: Values
  var title: String { values.claim == nil ? "Market simulator" : "Proof explorer" }

  init?(_ row: Object) {
    guard let fields = row["pooling_view"] as? Object,
          row["role"] as? String == "agent", row["recipient"] as? String == "core",
          row["streaming"] as? Bool != true, row["live"] as? Bool != true, row["reply_sha256"] == nil,
          let turn = row["turn"] as? String, (1...256).contains(turn.utf8.count),
          let number = row["seq"] as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID(),
          let sequence = number as? Int, sequence > 0,
          let text = row["text"] as? String, text.utf8.count <= 16_000,
          let values = Values(fields) else { return nil }
    let parts = text.components(separatedBy: "\n\n```synth-pooling\n")
    guard parts.count == 2, !parts[0].contains("```"),
          !parts[0].trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return nil }
    let tail = parts[1].trimmingCharacters(in: .whitespacesAndNewlines)
    guard tail.utf8.count <= 256, tail.hasSuffix("\n```"),
          let object = try? JSONSerialization.jsonObject(with: Data(tail.dropLast(4).utf8)) as? Object,
          Values(object) == values else { return nil }
    self.turn = turn
    self.sequence = sequence
    self.words = parts[0]
    self.values = values
  }
}

/// Only the newest completed answer may open automatically. A repeated frame,
/// returning to the thread and closing the panel never trigger another opening.
struct NotebookLocalPreviews {
  private var latest = PerSession<Int>()

  mutating func offered(_ request: NotebookPoolingRequest, in thread: Destination) -> Bool {
    guard request.sequence > (latest[thread] ?? 0) else { return false }
    latest[thread] = request.sequence
    return true
  }
}
#endif
