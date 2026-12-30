import Foundation

/// The agents of one run as every list shows them. A side agent's descendants belong to its branch only.
/// Siblings stand by how much they want from the owner, and inside one group the newest fact comes first.
struct AgentRoster {
  private(set) var sides = [Desktop.Agent]()
  private(set) var tasks = [Desktop.Agent]()
  private(set) var taskNeedsApproval = false
  private(set) var children = [String: [Desktop.Agent]]()

  init(_ agents: [Desktop.Agent]) {
    let ids = Set(agents.map(\.id))
    var seen = Set<String>()
    for node in agents where seen.insert(node.id).inserted {
      if node.side { sides.append(node) }
      else if node.parent != node.id && ids.contains(node.parent) {
        children[node.parent, default: []].append(node)
      } else { tasks.append(node) }
    }
    let family = children
    func ordered(_ rows: [Desktop.Agent]) -> [Desktop.Agent] {
      rows.inOrder(of: { Self.waits($0, family) ? .owner : $0.state.urgency }, newest: \.since)
    }
    children = children.mapValues(ordered)
    tasks = ordered(tasks)
    taskNeedsApproval = tasks.contains { Self.waits($0, family) }
    sides = ordered(sides)
  }

  /// NODE or a member below it waits for the owner.
  static func waits(_ node: Desktop.Agent, _ family: [String: [Desktop.Agent]]) -> Bool {
    node.needsApproval || (family[node.id] ?? []).contains { waits($0, family) }
  }
}

extension Sequence {
  /// By urgency, then the newest first. Rows without a time follow the others of their group, as they were sent.
  func inOrder(of urgency: (Element) -> AgentState.Urgency, newest time: (Element) -> Date?) -> [Element] {
    enumerated()
      .map { (row: $0.element, place: $0.offset, urgency: urgency($0.element), time: time($0.element) ?? .distantPast) }
      .sorted { ($0.urgency.rawValue, $1.time, $0.place) < ($1.urgency.rawValue, $0.time, $1.place) }
      .map(\.row)
  }
}

extension Desktop.Agent {
  /// When the newest thing known of this agent happened: the start of a turn that runs, else its last fact.
  var since: Date? {
    if running { return started }
    let ended = started.flatMap { start in elapsed.map { start.addingTimeInterval(Double($0) / 1000) } }
    return (changes.map(\.time) + [lastInference, ended, started]).compactMap { $0 }.max()
  }
}

/// What the agent's panel says about its turns, its access to monitors and its room for more agents.
extension Desktop.Agent {
  /// How long a subagent's only turn took, or when it began.
  var clock: String? {
    side ? nil : progress["elapsed"] ?? started.map { "Started " + $0.formatted(date: .omitted, time: .standard) }
  }

  /// The latest turn's own check, what it read, its tokens, and how far its message to Core got; then all turns.
  var turnFacts: [String] { ["incident", "check", "reads", "usage", "delivery", "total"].compactMap { progress[$0] } }

  var delegationCapacityFull: Bool {
    guard let limit = delegationLimit, limit >= 0 else { return false }
    let open = max(0, delegationOpen ?? 0)
    return limit == 0 ? open > 0 : open >= limit
  }

  var delegationCapacityNearLimit: Bool {
    guard let limit = delegationLimit, limit > 0 else { return false }
    let open = max(0, delegationOpen ?? 0)
    return !delegationCapacityFull && (delegationWarning || (limit >= 2 && open >= limit - 1))
  }

  var delegationCapacityLabel: String? {
    guard let limit = delegationLimit, limit >= 0 else { return nil }
    let open = max(0, delegationOpen ?? 0)
    if limit == 0 {
      return open > 0 ? "Capacity full" : nil
    }
    if open >= limit {
      return "Capacity full (\(open)/\(limit))"
    }
    if delegationWarning || (limit >= 2 && open >= limit - 1) {
      return "Slots: \(open)/\(limit) · Near limit"
    }
    return "Slots: \(open)/\(limit)"
  }

  func provenanceLabels(now: Date = Date()) -> [String] {
    var tags = [String]()
    if !wakeReason.isEmpty {
      tags.append("Wake: " + wakeReason)
    }
    if !monitorScope.isEmpty {
      tags.append("Scope: " + monitorScope)
    }
    let nextValue: String
    if !nextScheduled.isEmpty {
      nextValue = nextScheduled
    } else if let due = deadline, due > now {
      nextValue = due.formatted(date: .omitted, time: .shortened)
    } else {
      nextValue = ""
    }
    if !nextValue.isEmpty {
      tags.append("Next: " + nextValue)
    }
    if let capacity = delegationCapacityLabel {
      tags.append(capacity)
    }
    return tags
  }

  static func normalizeScope(_ raw: String?) -> String {
    guard let raw else { return "" }
    let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    switch trimmed.lowercased() {
    case "own_only": return "Own monitors"
    case "cross_agent": return "All monitors"
    default: return trimmed
    }
  }

  static func scopeFromPolicy(_ policy: [String]) -> String {
    for item in policy {
      if item.hasPrefix("Monitor access · ") {
        return String(item.dropFirst("Monitor access · ".count))
      }
      if item.hasPrefix("Monitors · ") {
        return String(item.dropFirst("Monitors · ".count))
      }
    }
    return ""
  }
}
