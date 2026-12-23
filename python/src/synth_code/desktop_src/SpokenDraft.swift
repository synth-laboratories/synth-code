import Foundation

/// The words of one recording. `capture` names the recording, so sending it twice adds the words once.
struct SpokenWords: Equatable, Sendable {
  let capture: String
  let text: String

  init(_ text: String) {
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
    case "desktop_session_changed": self = .sessionChanged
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
  private(set) var held: [Destination: SpokenHold] = [:]

  init(ask: @escaping Ask) { self.ask = ask }

  func words(for session: Destination) -> [SpokenWords] { waiting[session] ?? [] }

  /// `nil` when every word of the session is in its draft.
  @discardableResult
  func add(_ text: String, to session: Destination) async -> SpokenHold? {
    waiting[session, default: []].append(SpokenWords(text))
    return await deliver(to: session)
  }

  /// In the order they were spoken: a recording waits for the one before it.
  @discardableResult
  func deliver(to session: Destination) async -> SpokenHold? {
    guard delivering.insert(session).inserted else { return held[session] }
    defer { delivering.remove(session) }
    while let next = waiting[session]?.first {
      do {
        try await place(next, in: session)
      } catch {
        let hold = SpokenHold(error)
        held[session] = hold
        return hold
      }
      waiting[session]?.removeFirst()
    }
    waiting[session] = nil
    held[session] = nil
    return nil
  }

  /// Words a session refused outright are not in its draft, so the app may show them itself.
  func takeBack(from session: Destination) -> String? {
    guard case .refused = held[session] else { return nil }
    held[session] = nil
    return waiting.removeValue(forKey: session)?.map(\.text).joined(separator: " ")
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
    let shown = try await ask(session, "snapshot", [:])
    guard shown["run"] as? String == session.run, let epoch = shown["epoch"] as? String else {
      throw Refusal("desktop_session_changed")
    }
    let draft = try await ask(
      session, "desktop-draft", ["epoch": epoch, "capture": words.capture, "text": words.text])
    guard draft["run"] as? String == session.run, draft["text"] is String else {
      throw Refusal("invalid_response")
    }
  }
}
