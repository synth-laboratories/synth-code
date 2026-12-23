import Foundation

extension Desktop {
  /// A script that a turn started and that runs on its own.
  struct LocalJob: Equatable {
    let id: String
    let operation: String
    let title: String
    let state: String
    let canStop: Bool
    let detail: String
    let elapsed: Int?
    let started: Date?

    private static let terminalStates: Set<String> = [
      "succeeded", "failed", "stopped", "timed_out", "launch_failed", "in_doubt", "idle",
    ]

    var running: Bool { !Self.terminalStates.contains(state.lowercased()) }
    var stopping: Bool { state.lowercased() == "stop_requested" }
    var statusLabel: String {
      switch state.lowercased() {
      case "running": return "Running"
      case "stop_requested": return "Stopping"
      case "dispatch_pending": return "Starting"
      case "in_doubt": return "Not confirmed"
      default: return humanLabel(state.lowercased())
      }
    }

    init?(_ row: Object) {
      guard let id = (row["id"] as? String) ?? (row["job"] as? String) ?? (row["job_id"] as? String),
            !id.isEmpty,
            let state = (row["state"] as? String) ?? (row["status"] as? String),
            !state.isEmpty else { return nil }
      let op = (row["operation"] as? String) ?? (row["title"] as? String) ?? id
      let name = (row["title"] as? String) ?? op
      self.id = id
      operation = op
      title = name.isEmpty ? id : name
      self.state = state
      detail = (row["detail"] as? String) ?? (row["progress"] as? String) ?? ""
      elapsed = row["elapsed_ms"] as? Int
      started = (row["started"] as? String).flatMap(Moment.recorded)
      let active = !Self.terminalStates.contains(state.lowercased())
      canStop = (row["can_stop"] as? Bool) ?? active
    }
  }
}
