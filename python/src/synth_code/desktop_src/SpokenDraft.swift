import Foundation

/// The words of one recording. `capture` names the recording, so sending it twice adds the words once.
struct SpokenWords: Equatable, Sendable {
  let capture: String
  let text: String
  let revision: String?

  init(_ text: String, revision: String?) {
    self.revision = revision
    capture = UUID().uuidString.replacingOccurrences(of: "-", with: "").lowercased()
    self.text = text
  }
}

/// Why words are still in the app and not in the draft of the session they were spoken for.
enum SpokenHold: Equatable, Sendable {
  case sending
  case draftFull
  case sessionChanged
  /// No answer, so the words may already be in the draft. Only the same capture may be sent again.
  case unconfirmed
  case refused(String)

  var label: String {
    switch self {
    case .sending: return "Dictation kept · Send in progress"
    case .draftFull: return "Dictation kept · Manager draft full"
    case .sessionChanged: return "Dictation kept · Session changed"
    case .unconfirmed: return "Dictation kept · No answer"
    case .refused: return "Dictation kept · Refused"
    }
  }

  init(_ error: Error) {
    guard let refusal = error as? Refusal else {
      self = .unconfirmed
      return
    }
    switch refusal.code {
    case "manager_delivery_unsettled": self = .sending
    case "manager_draft_full": self = .draftFull
    case "desktop_session_changed", "manager_target_changed": self = .sessionChanged
    case "adapter_disconnected", "invalid_receipt", "invalid_response", "detached": self = .unconfirmed
    default: self = .refused(refusal.code)
    }
  }
}

/// Words that arrive after another session is shown go to the Manager draft of the session they were
/// recorded in. Nothing is sent to an agent, and words that session cannot take now stay here.
@MainActor
final class SpokenOutbox {
  typealias Ask = @MainActor (Destination, _ action: String, _ arguments: Object) async throws -> Object

  private let ask: Ask
  private var waiting: [Destination: [SpokenWords]] = [:]
  private var delivering: Set<Destination> = []
  private var refusedCaptures: [Destination: Set<String>] = [:]
  private(set) var held: [Destination: SpokenHold] = [:]

  init(ask: @escaping Ask) { self.ask = ask }

  func words(for session: Destination) -> [SpokenWords] { waiting[session] ?? [] }

  /// `nil` when every word of the session is in its draft.
  @discardableResult
  func add(_ text: String, to session: Destination, revision: String?) async -> SpokenHold? {
    let entry = SpokenWords(text, revision: revision)
    waiting[session, default: []].append(entry)
    let hold = await deliver(to: session)
    // If an older stale-revision or quarantined entry remains held, do not report
    // failure when the newly spoken entry itself was delivered to the active target.
    if hold != nil, !(waiting[session]?.contains(where: { $0.capture == entry.capture }) ?? false) {
      return nil
    }
    return hold
  }

  /// In the order they were spoken: a recording waits for the one before it within its target revision.
  /// Stale-revision and permanently refused entries are isolated so newer valid dictations flush.
  @discardableResult
  func deliver(to session: Destination) async -> SpokenHold? {
    guard delivering.insert(session).inserted else { return held[session] }
    defer { delivering.remove(session) }
    var visitedCaptures: Set<String> = []
    var skippedRevisions: Set<String> = []
    var sessionChanged = false
    var firstRefusedHold: SpokenHold?
    while let list = waiting[session],
          let next = list.first(where: { !visitedCaptures.contains($0.capture) }) {
      visitedCaptures.insert(next.capture)
      if refusedCaptures[session]?.contains(next.capture) == true {
        if firstRefusedHold == nil {
          if case .refused = held[session] {
            firstRefusedHold = held[session]
          } else {
            firstRefusedHold = .refused("refused")
          }
        }
        continue
      }
      if let revision = next.revision, !revision.isEmpty, skippedRevisions.contains(revision) {
        sessionChanged = true
        continue
      }
      do {
        try await place(next, in: session)
      } catch let refusal as Refusal where refusal.code == "manager_target_changed" {
        if let revision = next.revision, !revision.isEmpty {
          skippedRevisions.insert(revision)
        }
        sessionChanged = true
        continue
      } catch {
        let hold = SpokenHold(error)
        if case .refused = hold {
          refusedCaptures[session, default: []].insert(next.capture)
          if firstRefusedHold == nil { firstRefusedHold = hold }
          continue
        }
        held[session] = hold
        return hold
      }
      if let removeIndex = waiting[session]?.firstIndex(where: { $0.capture == next.capture }) {
        waiting[session]?.remove(at: removeIndex)
      }
    }
    if waiting[session]?.isEmpty ?? true {
      waiting[session] = nil
      refusedCaptures[session] = nil
      held[session] = nil
      return nil
    }
    if let firstRefusedHold {
      held[session] = firstRefusedHold
      return firstRefusedHold
    }
    if sessionChanged {
      held[session] = .sessionChanged
      return .sessionChanged
    }
    held[session] = nil
    return nil
  }

  /// Words a session refused outright are not in its draft, so the app may show them itself.
  func takeBack(from session: Destination) -> String? {
    let hasRefusedCaptures = !(refusedCaptures[session]?.isEmpty ?? true)
    let isRefusedHold: Bool
    if case .refused = held[session] {
      isRefusedHold = true
    } else {
      isRefusedHold = false
    }
    guard isRefusedHold || hasRefusedCaptures else { return nil }
    let captures = refusedCaptures.removeValue(forKey: session) ?? []
    guard var list = waiting[session], !list.isEmpty else {
      waiting[session] = nil
      held[session] = nil
      return nil
    }
    let taken: [SpokenWords]
    if captures.isEmpty {
      taken = list
      list.removeAll()
    } else {
      taken = list.filter { captures.contains($0.capture) }
      list.removeAll { captures.contains($0.capture) }
    }
    if list.isEmpty {
      waiting[session] = nil
      held[session] = nil
    } else {
      waiting[session] = list
      held[session] = .sessionChanged
    }
    guard !taken.isEmpty else { return nil }
    return taken.map(\.text).joined(separator: " ")
  }

  private func place(_ words: SpokenWords, in session: Destination) async throws {
    do {
      try await send(words, to: session)
    } catch let refusal as Refusal where refusal.code == "desktop_session_changed" {
      // The epoch moved between the two requests. The capture makes the second try safe.
      try await send(words, to: session)
    }
  }

  private func send(_ words: SpokenWords, to session: Destination) async throws {
    guard let revision = words.revision, !revision.isEmpty else {
      throw Refusal("manager_target_missing")
    }
    let shown = try await ask(session, "snapshot", [:])
    guard shown["run"] as? String == session.run, let epoch = shown["epoch"] as? String else {
      throw Refusal("desktop_session_changed")
    }
    guard (shown["manager_target"] as? Object)?["revision"] as? String == revision
    else { throw Refusal("manager_target_changed") }
    let draft = try await ask(
      session, "desktop-draft",
      ["epoch": epoch, "capture": words.capture, "text": words.text, "target_revision": revision])
    guard draft["run"] as? String == session.run, draft["text"] is String else {
      throw Refusal("invalid_response")
    }
  }
}
