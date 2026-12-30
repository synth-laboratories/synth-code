import AppKit

/// Work a side agent could not do, as the runtime recorded it, and the one thing that puts it right.
struct AgentIncident: Equatable {
  enum Kind: String, CaseIterable {
    case unavailable, blocked, stalled, declined, late

    var word: String { rawValue.capitalized }
    /// The agent does nothing more until the owner acts.
    var needsOwner: Bool { self == .unavailable || self == .blocked || self == .stalled }
    var urgency: AgentState.Urgency {
      switch self {
      case .unavailable, .blocked: .stopped
      case .stalled: .stalled
      case .late: .late
      case .declined: .finished
      }
    }
    var symbol: String {
      switch self {
      case .unavailable, .blocked: "exclamationmark.triangle"
      case .stalled: "pause.circle"
      case .late: "clock"
      case .declined: "minus.circle"
      }
    }
    var tone: StateTone { needsOwner ? .warn : .muted }
  }

  /// The runtime resumes a paused provider and a blocked check with two different commands.
  enum Recovery: Equatable {
    case signIn(AuthProviderKind)
    /// The account that a key opens, by the runtime's name for its provider.
    case connect(String)
    case resumeProvider(String)
    case resumeWork
    case grantAccess
    case sendAgain(input: String)
    case stop

    var title: String {
      switch self {
      case .signIn: return "Sign in"
      case .connect: return "Connect"
      case .resumeProvider, .resumeWork: return "Resume"
      case .grantAccess: return "Plugins"
      case .sendAgain: return "Send again"
      case .stop: return "Stop"
      }
    }
  }

  let kind: Kind
  /// The words beside the state's own word: the cause, or what the runtime measured of a silent agent.
  let cause: String
  let recovery: Recovery?
  /// The owner can put it right here: sign in, resume, or give access. A silent agent goes on by itself.
  var needsYou: Bool { kind.needsOwner && recovery != nil && recovery != .stop }
  /// The words where a list is closed and has no room for a measurement.
  var short: String { kind == .stalled ? kind.word : cause }

  /// Reads the bridge's row. A kind this version does not know has no incident, and its cause stays in the facts.
  init?(progress: [String: String]) {
    guard let kind = progress["incident_kind"].flatMap(Kind.init), let cause = progress["incident"] else { return nil }
    self.kind = kind
    self.cause = cause
    let subject = progress["incident_subject"] ?? ""
    switch (progress["recovery"], kind) {
    case ("sign_in", _): recovery = UsageProvider(subject).map { .signIn($0.auth) }
    case ("connect", _): recovery = subject.isEmpty ? nil : .connect(subject)
    case ("resume", .unavailable): recovery = subject.isEmpty ? nil : .resumeProvider(subject)
    case ("resume", _): recovery = .resumeWork
    case ("grant_access", _): recovery = .grantAccess
    case ("stop", _): recovery = .stop
    case ("send_again", _): recovery = subject.isEmpty ? nil : .sendAgain(input: subject)
    default: recovery = nil
    }
  }
}

/// Why a session stands still, as the pill says it. The keys are the codes of `companion/state.py`.
enum SessionTrouble {
  private static let words = [
    "inference_paused": "Model paused", "signed_out": "Signed out", "not_connected": "Not connected",
    "provider_denied": "Provider refused", "inference_failed": "Model failed",
    "effect_unconfirmed": "Action not confirmed", "effect_declined": "Action declined", "effect_failed": "Action failed",
    "input_skipped": "Message not delivered", "wake_skipped": "Check skipped", "wake_superseded": "Check replaced",
    "wake_blocked": "Check not run", "child_blocked": "Subagent blocked", "delegation_limit_reached": "Subagent limit reached",
    "turn_failed": "Turn failed", "review_interrupted": "Review interrupted", "review_blocked": "Review blocked",
    "exhausted": "Budget used up", "message_limit": "Message limit reached", "pending_settlement": "Cost not settled",
    "owner_disconnected": "Session disconnected", "superseded_review": "Review replaced",
    "review_context_withheld": "Review without context", "review_not_queued": "Review not started",
    "awaiting_approval": "Needs you", "side_result_unavailable": "Result unavailable",
  ]
  /// A code from a newer runtime has no word here, and is never shown as it is.
  static func word(_ reason: String) -> String { words[reason] ?? "Session interrupted" }
}

/// The words of Access and usage. The keys are the codes of `companion/readiness.py`.
enum AccessWords {
  private static let words = [
    "signed_in": "Signed in", "signed_out": "Signed out", "expired": "Expired", "ok": "Current", "partial": "Partly reported",
    "denied_scope": "No permission to read it", "rate_limited": "Rate limited", "active": "Connected", "unbound": "Not connected",
    "paused": "Paused", "revoked": "Access removed", "pending_settlement": "Cost not settled", "cap_exhausted": "Budget used up",
    "subscription_unverified": "ChatGPT subscription", "no_customer_inference_grant": "No model access",
    "included_allowance_exhausted": "Included usage used up", "served_model_unverified": "Ready",
  ]
  static func word(_ code: Any?) -> String { (code as? String).flatMap { words[$0] } ?? "Not reported" }
}

/// The one operation of each lost message, so a second press after a lost reply cannot send it twice.
struct AgentResends {
  private var operations = [String: String]()

  mutating func operation(for input: String) -> String {
    if let held = operations[input] { return held }
    let made = UUID().uuidString.lowercased().replacingOccurrences(of: "-", with: "")
    operations[input] = made
    return made
  }
}
