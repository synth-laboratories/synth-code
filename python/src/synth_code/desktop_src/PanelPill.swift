import Foundation

/// The closed list of what a pill can say about its panel (`PillState` in panel_pill.py).
enum PillState: String, CaseIterable, Sendable {
  case running, waiting
  case needsYou = "needs_you"
  case done, failed, stale

  var word: String {
    switch self {
    case .running: return "Running"
    case .waiting: return "Waiting"
    case .needsYou: return "Needs you"
    case .done: return "Done"
    case .failed: return "Failed"
    case .stale: return "Stale"
    }
  }

  var tone: StateTone {
    switch self {
    case .running: return .accent
    case .waiting, .done: return .muted
    case .needsYou, .stale: return .warn
    case .failed: return .err
    }
  }

  /// The same state once nothing arrives any more. What ended or failed stays so.
  var withoutData: PillState { self == .done || self == .failed ? self : .stale }
}

/// One number with its unit, or a time. Never both.
enum PillAmount: Equatable, Sendable {
  case number(Double, unit: String)
  case since(Date)

  func text(now: Date) -> String {
    switch self {
    case .number(let value, let unit):
      let shown = value.formatted(.number.precision(.significantDigits(1...6)))
      return unit.isEmpty ? shown : "\(shown) \(unit)"
    case .since(let date):
      let minutes = max(0, Int(now.timeIntervalSince(date)) / 60)
      if minutes < 60 { return "\(minutes) min" }
      return minutes < 1440 ? "\(minutes / 60) h" : "\(minutes / 1440) d"
    }
  }
}

/// What a pill shows: data, never a drawing.
struct PillFace: Equatable, Sendable, Decodable {
  let name: String
  var state: PillState
  let amount: PillAmount?

  init(name: String, state: PillState, amount: PillAmount? = nil) {
    (self.name, self.state, self.amount) = (name, state, amount)
  }

  private enum CodingKeys: String, CodingKey { case name, state, value, unit, since }

  init(from decoder: Decoder) throws {
    let fields = try decoder.container(keyedBy: CodingKeys.self)
    func bad(_ key: CodingKeys) -> DecodingError {
      .dataCorruptedError(forKey: key, in: fields, debugDescription: "pill.\(key.rawValue) is not one this app reads")
    }
    name = try fields.decode(String.self, forKey: .name)
    guard let state = PillState(rawValue: try fields.decode(String.self, forKey: .state)) else { throw bad(.state) }
    self.state = state
    let value = try fields.decodeIfPresent(Double.self, forKey: .value)
    let since = try fields.decodeIfPresent(String.self, forKey: .since)
    switch (value, since) {
    case (let value?, nil): amount = .number(value, unit: try fields.decodeIfPresent(String.self, forKey: .unit) ?? "")
    case (nil, let since?):
      guard let date = Moment.utc(since) else { throw bad(.since) }
      amount = .since(date)
    case (nil, nil): amount = nil
    case (.some, .some): throw bad(.since)
    }
  }

  /// `Proof 3, Running, 12 min`, for VoiceOver.
  func spoken(now: Date) -> String {
    [name, state.word, amount?.text(now: now)].compactMap { $0 }.joined(separator: ", ")
  }
}

/// Where a pill floats over other apps, as a share of the room on its display.
struct PillPlace: Equatable, Sendable, Codable {
  let display: String
  let x: Double
  let y: Double
}

/// What a kept pill stands for when that is no drawn panel (`PillOf` in panel_pill.py).
enum PillOf: String, CaseIterable, Sendable, Decodable {
  case view, automation
  /// A comparison, question, search result or script panel.
  case panel
}

/// Such a thing, by the id it has where it lives.
struct PillThing: Equatable, Sendable {
  let of: PillOf
  let id: String
  /// The pill's id in the published document.
  var key: String { of.rawValue + ":" + id }
}

/// One entry of `pills` in the published document (`PillItem` in panel_pill.py): an agent's line of text, or something that
/// the person keeps as a pill, which also has a face.
struct PillItem: Equatable, Sendable, Decodable, Identifiable {
  let id: String
  let text: String
  var face: PillFace?
  var panel: String?
  var place: PillPlace?
  var of: PillOf?

  /// What a click opens, when that is no drawn panel.
  var thing: PillThing? {
    guard let of, let panel, panel.hasPrefix(of.rawValue + ":") else { return nil }
    return PillThing(of: of, id: String(panel.dropFirst(of.rawValue.count + 1)))
  }

  /// The entry while the session's stream is down.
  var withoutData: PillItem {
    var old = self
    old.face?.state = face?.state.withoutData ?? .stale
    return old
  }

  func spoken(now: Date) -> String { face?.spoken(now: now) ?? text }
}
