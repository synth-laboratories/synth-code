import Foundation

/// One message to a working subagent and how far it got, as the runtime's journal says and the bridge words it.
struct AgentMessage: Equatable {
  enum Status: String {
    case pending, claimed, delivered, notDelivered = "not_delivered", withdrawn, unknown

    var tone: StateTone {
      switch self {
      case .pending, .claimed, .delivered: .muted
      case .notDelivered, .withdrawn, .unknown: .warn
      }
    }
  }

  let text: String
  let operation: String
  let status: Status
  let label: String

  /// A row of the thread, or the runtime's answer to TEXT, which does not repeat the words.
  init?(_ row: Object, text sent: String? = nil) {
    guard let text = sent ?? row["text"] as? String, let operation = row["operation"] as? String,
      let status = (row["status"] as? String).flatMap(Status.init), let label = row["label"] as? String
    else { return nil }
    (self.text, self.operation, self.status, self.label) = (text, operation, status, label)
  }
}

/// Why a message was not taken, by the runtime's code and in the terminal's words (`labels.REFUSAL_WORDS`).
enum AgentRefusal: String, CaseIterable {
  case finished = "subagent_finished"
  case notRunning = "subagent_input_unsupported"
  case noTurn = "active_provider_turn_required"
  case tooLong = "invalid_steer"
  case limit = "steering_budget_exhausted"

  var words: String {
    switch self {
    case .finished: "it had finished"
    case .notRunning, .noTurn: "it is not running"
    case .tooLong: "too long"
    case .limit: "no more messages in this turn"
    }
  }
}

/// Where the words in an agent's panel go.
enum AgentRoute: Equatable {
  /// They become the side agent's next turn.
  case nextTurn
  /// The subagent's running turn reads them at its next step.
  case running(turn: String)
  case closed(AgentRefusal)

  init?(side: Bool, row: Object) {
    if side { self = .nextTurn }
    else if let turn = row["message_turn"] as? String { self = .running(turn: turn) }
    else if let refusal = (row["message_refusal"] as? String).flatMap(AgentRefusal.init) { self = .closed(refusal) }
    else { return nil }  // a swarm holds agents and is none
  }

  var refusal: AgentRefusal? {
    if case .closed(let refusal) = self { return refusal }
    return nil
  }
}

/// What came of handing one message to the runtime.
enum SendOutcome: Equatable {
  case taken(AgentMessage?)
  /// Nothing was recorded. The reason in words.
  case refused(String)
  /// The connection ended first, so nobody knows. The same words keep their operation.
  case inDoubt

  init(_ error: Error) {
    guard let code = (error as? Refusal)?.code else { self = .inDoubt; return }
    if let known = AgentRefusal(rawValue: code) { self = .refused(known.words) }
    // The subagent's only turn ended, and another one works under its name.
    else if code == "desktop_turn_changed" { self = .refused(AgentRefusal.finished.words) }
    else if Self.lost.contains(code) { self = .inDoubt }
    else {
      let words = Refusal(code).localizedDescription
      self = .refused(words.prefix(1).lowercased() + words.dropFirst())
    }
  }

  /// What is said beside the field, where the words then still stand.
  var note: String? {
    switch self {
    case .taken: nil
    case .refused(let words): "Not sent · " + words
    case .inDoubt: "Delivery unknown"
    }
  }

  /// The pipe or the runtime's socket ended after the request may have left, or its answer could not be read.
  private static let lost: Set<String> = [
    "adapter_disconnected", "app_response_limit", "delivery_unconfirmed", "detached", "invalid_receipt", "invalid_response",
    "local_unavailable", "request_refused", "steering_refused",
  ]
}

/// One message on its way into a subagent's running turn.
struct SubagentMessage: Equatable {
  let thread: Destination
  let agent, turn, text, operation: String

  func arguments(epoch: String) -> Object {
    ["epoch": epoch, "role": agent, "turn": turn, "text": text, "operation": operation]
  }

  func outcome(_ reply: Object) -> SendOutcome {
    guard reply["turn"] as? String == turn, let taken = AgentMessage(reply, text: text), taken.operation == operation
    else { return .inDoubt }
    return .taken(taken)
  }
}

/// The messages of the agents' panels that the thread does not show yet, and what is said beside the field.
/// The same words to the same turn keep one operation until the runtime took them, so a second press after a
/// lost reply cannot send them twice.
struct AgentOutbox {
  struct Panel: Hashable {
    let place, agent: String

    init(place: String, agent: String) { (self.place, self.agent) = (place, agent) }
    init(thread: Destination, agent: String) { self.init(place: thread.place, agent: agent) }
  }

  /// A message that the runtime may have or may not have.
  struct Unsettled { let turn, text, operation: String }

  private(set) var waiting = [Panel: [Unsettled]]()
  private var taken = [Panel: [(turn: String, message: AgentMessage)]]()
  private var notes = [Panel: String]()

  mutating func message(_ text: String, to agent: String, turn: String, in thread: Destination) -> SubagentMessage {
    let panel = Panel(thread: thread, agent: agent)
    let held = waiting[panel]?.first { $0.turn == turn && $0.text == text }
    let operation = held?.operation ?? UUID().uuidString.lowercased().replacingOccurrences(of: "-", with: "")
    if held == nil { waiting[panel, default: []].append(.init(turn: turn, text: text, operation: operation)) }
    return SubagentMessage(thread: thread, agent: agent, turn: turn, text: text, operation: operation)
  }

  /// A message that was on its way when the app ended keeps its operation.
  mutating func resume(_ entry: DraftBook.Entry, in panel: Panel) {
    guard let turn = entry.turn, let operation = entry.operation else { return }
    waiting[panel] = [.init(turn: turn, text: entry.text, operation: operation)]
  }

  func note(_ panel: Panel) -> String? { notes[panel] }

  mutating func say(_ words: String?, in panel: Panel) { notes[panel] = words }

  mutating func settle(_ sent: SubagentMessage, _ outcome: SendOutcome) {
    let panel = Panel(thread: sent.thread, agent: sent.agent)
    if case .taken(let message) = outcome {
      waiting[panel]?.removeAll { $0.operation == sent.operation }
      if let message { taken[panel, default: []].append((sent.turn, message)) }
    }
    notes[panel] = outcome.note
  }

  /// The thread shows ROWS of the agent, whose turn is TURN. Returns the words of messages that were in doubt
  /// and that the runtime did take.
  mutating func observe(_ rows: [AgentMessage], turn: String?, in panel: Panel) -> [String] {
    let shown = Set(rows.map(\.operation))
    // Another agent under the same name starts without the old messages.
    taken[panel]?.removeAll { shown.contains($0.message.operation) || turn != nil && $0.turn != turn }
    let found = (waiting[panel] ?? []).filter { shown.contains($0.operation) }
    guard !found.isEmpty else { return [] }
    waiting[panel]?.removeAll { shown.contains($0.operation) }
    notes[panel] = nil
    return found.map(\.text)
  }

  /// ROWS and after them what the runtime took and the thread does not show yet.
  func messages(_ rows: [AgentMessage], in panel: Panel) -> [AgentMessage] {
    let shown = Set(rows.map(\.operation))
    return rows + (taken[panel] ?? []).map(\.message).filter { !shown.contains($0.operation) }
  }
}

extension Desktop.Message {
  init(_ message: AgentMessage) {
    self.init(.user, message.text)
    sent = message
  }
}

extension Desktop.Agent {
  var canMessage: Bool { route != nil && route?.refusal == nil }

  /// A subagent's thread: its task and who gave it, its latest step, the person's messages, and its result.
  func thread(from parent: String, messages: [AgentMessage]) -> [Desktop.Message] {
    let heading = "\(parent) → \(name)"
    let step = ([progress["step"] ?? ""] + output).filter { !$0.isEmpty }.joined(separator: "\n")
    var rows = goal.isEmpty ? [] : [Desktop.Message(.handoff, heading + "\n" + goal, heading: heading)]
    if !step.isEmpty { rows.append(Desktop.Message(.activity, step)) }
    rows += messages.map(Desktop.Message.init)
    if !result.isEmpty { rows.append(Desktop.Message(.agent, result)) }
    return rows
  }
}
