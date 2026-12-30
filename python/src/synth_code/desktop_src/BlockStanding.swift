import Foundation

/// How current a panel's rows are. The runtime decides it; the app only draws it.
enum BlockStanding: String, CaseIterable, Sendable {
  case live, finished, stale, unavailable
}

/// `block_standing` beside `block`, exactly.
struct BlockState: Equatable, Sendable, Decodable {
  let standing: BlockStanding
  /// When the rows were written, or `nil` when the runtime recorded no time.
  let recordedAt: Date?

  /// The rows could not be read, so nothing can be said about how current they are.
  static let unread = BlockState(standing: .unavailable, recordedAt: nil)

  init(standing: BlockStanding, recordedAt: Date?) {
    self.standing = standing
    self.recordedAt = recordedAt
  }

  private enum CodingKeys: String, CodingKey, CaseIterable {
    case standing
    case recordedAt = "recorded_at"
  }

  init(from decoder: Decoder) throws {
    try decoder.refuseUnknown(CodingKeys.self)
    let fields = try decoder.container(keyedBy: CodingKeys.self)
    let word = try fields.decode(String.self, forKey: .standing)
    guard let standing = BlockStanding(rawValue: word) else { throw BlockDecodeRefusal.standingUnknown(word) }
    self.standing = standing
    // `null` is "no time recorded"; a missing key is a malformed state.
    guard fields.contains(.recordedAt) else {
      throw BlockDecodeRefusal.fieldMalformed("block_standing.recorded_at")
    }
    guard let text = try fields.decode(String?.self, forKey: .recordedAt) else {
      recordedAt = nil
      return
    }
    guard let date = Moment.utc(text) else {
      throw BlockDecodeRefusal.fieldMalformed("block_standing.recorded_at")
    }
    recordedAt = date
  }

  /// The state of a pill that nothing else was said about.
  var pill: PillState {
    switch standing {
    case .live: .running
    case .finished: .done
    case .stale, .unavailable: .stale
    }
  }

  /// What may still be said while the runtime that decides the standing is out of reach.
  var lastReported: BlockState { standing == .live ? BlockState(standing: .stale, recordedAt: recordedAt) : self }

  func face(now: Date) -> StateFace {
    let written = recordedAt.map { "Last result \(Moment.exact($0))" }
    switch standing {
    case .live: return StateFace(text: "Running", tone: .accent, detail: written)
    case .finished: return StateFace(text: "Finished", tone: .muted, detail: written)
    case .stale:
      let age = recordedAt.map { " · " + Moment.ago($0, now: now) } ?? ""
      return StateFace(text: "Stale" + age, tone: .warn, detail: written ?? "Time not recorded")
    case .unavailable: return StateFace(text: "Unavailable", tone: .muted, detail: written)
    }
  }
}
