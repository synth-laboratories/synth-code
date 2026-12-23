import Foundation

/// Why a panel cannot show its evidence.
enum EvidenceRefusal: Error, Equatable, Sendable {
  /// The runtime could not read the run. Its own code.
  case unread(String)
  case schemaUnknown
  case malformed(String)
  /// The document belongs to another session.
  case sessionChanged

  var code: String {
    switch self {
    case .unread(let code): return code
    case .schemaUnknown: return "evidence_schema_unknown"
    case .malformed: return "evidence_malformed"
    case .sessionChanged: return "evidence_session_changed"
    }
  }

  var cause: String {
    switch self {
    case .unread: return "The run could not be read"
    case .schemaUnknown: return "Written by another version"
    case .malformed(let field): return "Not valid: \(field)"
    case .sessionChanged: return "From another session"
    }
  }
}

enum EvidenceState: String, Sendable {
  case waiting, live, stalled, partial, final, failed

  var tone: StateTone {
    switch self {
    case .waiting, .final: return .muted
    case .live: return .accent
    case .stalled, .partial: return .warn
    case .failed: return .err
    }
  }
}

/// `synth.evidence-view.v1`, exactly. Every word and number to draw is in it; the app adds only layout and color.
struct EvidenceDocument: Equatable, Sendable, Decodable {
  static let schema = "synth.evidence-view.v1"
  static let columnLimit = 8
  static let rowLimit = 256

  struct Column: Equatable, Sendable, Decodable {
    let key, label, unit: String

    enum CodingKeys: String, CodingKey, CaseIterable { case key, label, unit }

    init(from decoder: Decoder) throws {
      try decoder.refuseUnknown(CodingKeys.self)
      let fields = try decoder.container(keyedBy: CodingKeys.self)
      key = try fields.decode(String.self, forKey: .key)
      label = try fields.decode(String.self, forKey: .label)
      unit = try fields.decode(String.self, forKey: .unit)
    }
  }

  struct Reading: Equatable, Sendable, Decodable {
    enum Result: Equatable, Sendable {
      case measured(Double)
      case missing(String)
    }

    let text, spoken: String
    let result: Result

    var isMissing: Bool {
      if case .missing = result { return true }
      return false
    }

    enum CodingKeys: String, CodingKey, CaseIterable { case text, spoken, value, missing }

    init(from decoder: Decoder) throws {
      try decoder.refuseUnknown(CodingKeys.self)
      let fields = try decoder.container(keyedBy: CodingKeys.self)
      text = try fields.decode(String.self, forKey: .text)
      spoken = try fields.decode(String.self, forKey: .spoken)
      switch (try fields.decode(Double?.self, forKey: .value), try fields.decode(String?.self, forKey: .missing)) {
      case (.some(let value), .none): result = .measured(value)
      case (.none, .some(let reason)): result = .missing(reason)
      case (.some, .some), (.none, .none): throw EvidenceRefusal.malformed("reading")
      }
    }
  }

  struct Row: Equatable, Sendable, Decodable, Identifiable {
    let id, label, spoken: String
    let readings: [Reading]

    enum CodingKeys: String, CodingKey, CaseIterable { case id, label, spoken, readings }

    init(from decoder: Decoder) throws {
      try decoder.refuseUnknown(CodingKeys.self)
      let fields = try decoder.container(keyedBy: CodingKeys.self)
      id = try fields.decode(String.self, forKey: .id)
      label = try fields.decode(String.self, forKey: .label)
      spoken = try fields.decode(String.self, forKey: .spoken)
      readings = try fields.decode([Reading].self, forKey: .readings)
    }
  }

  struct Binding: Equatable, Sendable, Decodable {
    let session, run, comparison, baseline, candidate, evaluator: String

    enum CodingKeys: String, CodingKey, CaseIterable { case session, run, comparison, baseline, candidate, evaluator }

    init(from decoder: Decoder) throws {
      try decoder.refuseUnknown(CodingKeys.self)
      let fields = try decoder.container(keyedBy: CodingKeys.self)
      session = try fields.decode(String.self, forKey: .session)
      run = try fields.decode(String.self, forKey: .run)
      comparison = try fields.decode(String.self, forKey: .comparison)
      baseline = try fields.decode(String.self, forKey: .baseline)
      candidate = try fields.decode(String.self, forKey: .candidate)
      evaluator = try fields.decode(String.self, forKey: .evaluator)
    }
  }

  struct Dropped: Equatable, Sendable, Decodable {
    let count: Int
    let reason: String

    enum CodingKeys: String, CodingKey, CaseIterable { case count, reason }

    init(from decoder: Decoder) throws {
      try decoder.refuseUnknown(CodingKeys.self)
      let fields = try decoder.container(keyedBy: CodingKeys.self)
      count = try fields.decode(Int.self, forKey: .count)
      reason = try fields.decode(String.self, forKey: .reason)
    }
  }

  struct Pill: Equatable, Sendable, Decodable {
    let label, text, spoken, opens: String

    enum CodingKeys: String, CodingKey, CaseIterable { case label, text, spoken, opens }

    init(from decoder: Decoder) throws {
      try decoder.refuseUnknown(CodingKeys.self)
      let fields = try decoder.container(keyedBy: CodingKeys.self)
      label = try fields.decode(String.self, forKey: .label)
      text = try fields.decode(String.self, forKey: .text)
      spoken = try fields.decode(String.self, forKey: .spoken)
      opens = try fields.decode(String.self, forKey: .opens)
    }
  }

  let id, view, title: String
  let binding: Binding
  let state: EvidenceState
  let stateLabel, staleLabel: String
  let cursor: Int
  let measuredAt, currentUntil: Date?
  let origin: String
  let columns: [Column]
  let rows: [Row]
  let summary, spoken: String
  let selected: String?
  let dropped: Dropped?
  let failure: String?
  let pill: Pill

  private enum CodingKeys: String, CodingKey, CaseIterable {
    case schema, id, view, title, binding, state, current, cursor, origin, columns, rows, summary, spoken, selected
    case dropped, failure, pill
    case stateLabel = "state_label"
    case staleLabel = "stale_label"
    case measuredAt = "measured_at"
    case currentUntil = "current_until"
  }

  init(from decoder: Decoder) throws {
    let fields = try decoder.container(keyedBy: CodingKeys.self)
    guard try fields.decode(String.self, forKey: .schema) == Self.schema else { throw EvidenceRefusal.schemaUnknown }
    try decoder.refuseUnknown(CodingKeys.self)
    func moment(_ key: CodingKeys) throws -> Date? {
      guard let text = try fields.decode(String?.self, forKey: key) else { return nil }
      guard let date = Moment.utc(text) else { throw EvidenceRefusal.malformed(key.rawValue) }
      return date
    }
    id = try fields.decode(String.self, forKey: .id)
    view = try fields.decode(String.self, forKey: .view)
    title = try fields.decode(String.self, forKey: .title)
    binding = try fields.decode(Binding.self, forKey: .binding)
    guard let state = EvidenceState(rawValue: try fields.decode(String.self, forKey: .state)) else {
      throw EvidenceRefusal.malformed("state")
    }
    self.state = state
    stateLabel = try fields.decode(String.self, forKey: .stateLabel)
    staleLabel = try fields.decode(String.self, forKey: .staleLabel)
    cursor = try fields.decode(Int.self, forKey: .cursor)
    measuredAt = try moment(.measuredAt)
    currentUntil = try moment(.currentUntil)
    origin = try fields.decode(String.self, forKey: .origin)
    columns = try fields.decode([Column].self, forKey: .columns)
    rows = try fields.decode([Row].self, forKey: .rows)
    summary = try fields.decode(String.self, forKey: .summary)
    spoken = try fields.decode(String.self, forKey: .spoken)
    selected = try fields.decode(String?.self, forKey: .selected)
    dropped = try fields.decode(Dropped?.self, forKey: .dropped)
    failure = try fields.decode(String?.self, forKey: .failure)
    pill = try fields.decode(Pill.self, forKey: .pill)
    let current = try fields.decode(Bool.self, forKey: .current)
    if let field = contradiction(current: current) { throw EvidenceRefusal.malformed(field) }
  }

  /// The field that disagrees with the rest of the document.
  private func contradiction(current: Bool) -> String? {
    if id != "\(binding.session)/\(binding.run)/\(view)" { return "id" }
    if pill.opens != id { return "pill.opens" }
    if !(1...Self.columnLimit).contains(columns.count) { return "columns" }
    if rows.count > Self.rowLimit || Set(rows.map(\.id)).count != rows.count { return "rows" }
    if rows.contains(where: { $0.readings.count != columns.count }) { return "readings" }
    if let selected, !rows.contains(where: { $0.id == selected }) { return "selected" }
    if (failure != nil) != (state == .failed) { return "failure" }
    if current != (state == .live) { return "current" }
    if (currentUntil != nil) != current { return "current_until" }
    if measuredAt == nil, state != .waiting, state != .failed { return "measured_at" }
    if dropped != nil, state == .final { return "dropped" }
    return nil
  }

  /// A running view says until when it is current. After that it is stale, also with no new document.
  private func quiet(at now: Date) -> Bool { currentUntil.map { now >= $0 } ?? false }

  /// The state in the document's own words.
  func face(now: Date) -> StateFace { face(stateLabel, now) }
  /// What the rows are, over their names: the terminal's words.
  static func rowHeading(view: String) -> String { view == "steps" ? "Step" : "Seed" }

  func pillFace(now: Date) -> StateFace { face(pill.label, now) }

  private func face(_ label: String, _ now: Date) -> StateFace {
    let old = quiet(at: now)
    return StateFace(
      text: old ? staleLabel : label, tone: old ? EvidenceState.stalled.tone : state.tone,
      detail: measuredAt.map { "Measured \(Moment.exact($0))" })
  }

  func pillSpoken(now: Date) -> String {
    quiet(at: now) ? "\(title), \(staleLabel.lowercased()): \(pill.text)" : pill.spoken
  }
}

/// What an evidence panel holds: the document, or why there is none.
enum EvidenceContent: Equatable, Sendable {
  case document(EvidenceDocument)
  case refused(EvidenceRefusal)

  func face(now: Date) -> StateFace {
    switch self {
    case .document(let found): return found.face(now: now)
    case .refused(let refusal): return StateFace(text: "Unavailable", tone: .muted, detail: refusal.cause)
    }
  }

  /// Every word the face can show before the next document arrives.
  var labels: [String] {
    switch self {
    case .document(let found): return [found.stateLabel, found.staleLabel]
    case .refused: return [face(now: .now).text]
    }
  }

  /// A document is shown only in the session it names.
  func shown(in session: String?) -> EvidenceContent {
    guard case .document(let found) = self, found.binding.session != session else { return self }
    return .refused(.sessionChanged)
  }
}

extension KeyedDecodingContainer {
  /// The evidence of one chip, or `nil` for a chip of another kind. A bad document concerns its own panel only.
  func evidence(document: Key, refused: Key) throws -> EvidenceContent? {
    if let code = try decodeIfPresent(String.self, forKey: refused) { return .refused(.unread(code)) }
    guard contains(document) else { return nil }
    do {
      return .document(try decode(EvidenceDocument.self, forKey: document))
    } catch let refusal as EvidenceRefusal {
      return .refused(refusal)
    } catch let refusal as BlockDecodeRefusal {
      return .refused(.malformed(refusal.cause))
    } catch let error as DecodingError {
      return .refused(.malformed(error.field))
    }
  }
}

extension DecodingError {
  /// The name of the field that stopped the decoder.
  fileprivate var field: String {
    switch self {
    case .keyNotFound(let key, _): return key.stringValue
    case .typeMismatch(_, let context), .valueNotFound(_, let context), .dataCorrupted(let context):
      return context.codingPath.last { $0.intValue == nil }?.stringValue ?? "document"
    @unknown default: return "document"
    }
  }
}
