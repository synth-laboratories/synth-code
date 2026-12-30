import AppKit

/// What `synth-code account --usage --json` printed: the limits of every connected account at one
/// moment, and which of them pays for Core. A figure nobody reported is absent, never zero.
struct UsageDocument: Equatable, Sendable {
  let coreProvider: String
  private(set) var accounts: [AccountRateLimitSnapshot]
  /// The connected accounts that report no limits.
  let keyAccounts: [KeyAccountPrice]
  let observedAt: Date?
  /// The epoch of the request this answers.
  let accountEpoch: UInt64?

  init?(payload: Object) {
    guard JSONSerialization.isValidJSONObject(payload),
      let data = try? JSONSerialization.data(withJSONObject: payload),
      let wire = try? JSONDecoder().decode(Wire.self, from: data) else { return nil }
    var accounts: [AccountRateLimitSnapshot] = []
    for row in wire.connected_subscriptions {
      guard let account = AccountRateLimitSnapshot(row) else { return nil }
      accounts.append(account)
    }
    coreProvider = wire.active_core_scope.provider
    self.accounts = accounts
    keyAccounts = wire.key_accounts ?? []
    observedAt = wire.observed_at.flatMap(UsageWindowModel.parseISO8601)
    accountEpoch = wire.account_epoch
  }

  func without(_ provider: AuthProviderKind) -> UsageDocument {
    var rest = self
    rest.accounts.removeAll { UsageProvider($0.provider)?.auth == provider }
    return rest
  }

  fileprivate struct Wire: Decodable {
    struct Scope: Decodable {
      let provider: String
      let account_id: String?
      let organization: String?
    }
    struct Window: Decodable {
      let window_id: String
      let label: String
      let duration_seconds: Int
      let remaining_fraction: Double?
      let reset_at: String?
    }
    struct Row: Decodable {
      let source: String
      let source_label: String
      let scope: Scope
      let state: String
      let remaining_fraction: Double?
      let reset_at: String?
      let windows: [Window]?
      let synth_allowance: SynthAllowanceModel?
      let unavailable_reason: String?
      let plan: String?
      let price_label: String?
    }
    let active_core_scope: Scope
    let connected_subscriptions: [Row]
    let key_accounts: [KeyAccountPrice]?
    let observed_at: String?
    let account_epoch: UInt64?
  }
}

/// An account that a key opens: who bills it, since the provider reports no limits here.
struct KeyAccountPrice: Equatable, Sendable, Decodable {
  let provider: String
  let label: String
  let priceLabel: String

  private enum CodingKeys: String, CodingKey {
    case provider, label
    case priceLabel = "price_label"
  }
}

enum AccountUsageState: String, Sendable {
  case connected, exhausted, unavailable, stale
  case signedOut = "signed_out"
}

/// The accounts whose limits the app can read, by the provider name each one goes under.
enum UsageProvider: Sendable {
  case synth, chatgpt

  init?(_ provider: String) {
    switch provider {
    case "inkling-2-mini", "synth": self = .synth
    case "chatgpt-subscription", "chatgpt": self = .chatgpt
    default: return nil
    }
  }

  var auth: AuthProviderKind { self == .synth ? .synth : .chatgpt }
}

struct SynthAllowanceModel: Equatable, Sendable, Decodable {
  let plan: String?
  let includedLimitMicros: Int64?
  let includedUsedMicros: Int64?
  let includedRemainingMicros: Int64?
  let purchasedCreditsMicros: Int64?
  let resetAt: Date?

  private enum CodingKeys: String, CodingKey {
    case plan
    case includedLimitMicros = "included_limit_micros"
    case includedUsedMicros = "included_used_micros"
    case includedRemainingMicros = "included_remaining_micros"
    case purchasedCreditsMicros = "purchased_credits_micros"
    case resetAt = "reset_at"
  }

  init(from decoder: Decoder) throws {
    let fields = try decoder.container(keyedBy: CodingKeys.self)
    plan = try fields.decodeIfPresent(String.self, forKey: .plan)
    includedLimitMicros = try fields.decodeIfPresent(Int64.self, forKey: .includedLimitMicros)
    includedUsedMicros = try fields.decodeIfPresent(Int64.self, forKey: .includedUsedMicros)
    includedRemainingMicros = try fields.decodeIfPresent(Int64.self, forKey: .includedRemainingMicros)
    purchasedCreditsMicros = try fields.decodeIfPresent(Int64.self, forKey: .purchasedCreditsMicros)
    resetAt = try fields.decodeIfPresent(String.self, forKey: .resetAt).flatMap(UsageWindowModel.parseISO8601)
  }

  init?(payload: Object) {
    guard let data = try? JSONSerialization.data(withJSONObject: payload),
      let model = try? JSONDecoder().decode(Self.self, from: data) else { return nil }
    self = model
  }

  var remainingFraction: Double? {
    guard let includedLimitMicros, includedLimitMicros > 0, let includedRemainingMicros else { return nil }
    return min(1, max(0, Double(includedRemainingMicros) / Double(includedLimitMicros)))
  }

  static func dollars(_ micros: Int64) -> String {
    (Decimal(micros) / 1_000_000).formatted(.currency(code: "USD").locale(Locale(identifier: "en_US")))
  }
}

struct AccountRateLimitSnapshot: Equatable, Sendable {
  let source: String
  let sourceLabel: String
  let provider: String
  let accountID: String?
  let organization: String?
  let state: AccountUsageState
  let plan: String?
  let priceLabel: String?
  /// The tightest measured window or allowance. `nil` when nothing was measured.
  let remainingFraction: Double?
  let resetAt: Date?
  let windows: [UsageWindowModel]
  let synthAllowance: SynthAllowanceModel?
  let unavailableReason: String?

  fileprivate init?(_ row: UsageDocument.Wire.Row) {
    guard let state = AccountUsageState(rawValue: row.state) else { return nil }
    source = row.source
    sourceLabel = row.source_label
    provider = row.scope.provider
    accountID = row.scope.account_id
    organization = row.scope.organization
    self.state = state
    plan = row.plan
    priceLabel = row.price_label
    windows = (row.windows ?? []).map {
      UsageWindowModel(
        windowID: $0.window_id, label: $0.label, durationSeconds: $0.duration_seconds,
        remainingFraction: $0.remaining_fraction, resetAt: $0.reset_at.flatMap(UsageWindowModel.parseISO8601))
    }
    synthAllowance = row.synth_allowance
    unavailableReason = row.unavailable_reason
    let tightest = windows.filter { $0.remainingFraction != nil }
      .min { $0.remainingFraction! < $1.remainingFraction! }
    let measured = row.remaining_fraction ?? tightest?.remainingFraction ?? synthAllowance?.remainingFraction
    remainingFraction = measured.map { min(1, max(0, $0)) }
    resetAt = row.reset_at.flatMap(UsageWindowModel.parseISO8601) ?? tightest?.resetAt ?? synthAllowance?.resetAt
  }

  /// "ChatGPT · Plus"
  var title: String { [sourceLabel, plan].compactMap { $0 }.joined(separator: " · ") }

  var remainingLabel: String {
    switch state {
    case .signedOut: return "Signed out"
    case .unavailable: return "Not reported"
    case .connected, .exhausted, .stale: return UsageWindowModel.formatRemaining(remainingFraction)
    }
  }
}

/// The accounts seen from the provider Core runs on. Another provider never fills the ring.
struct CoreUsageRingModel: Equatable, Sendable {
  enum Ring: Equatable, Sendable { case measured, exhausted, signedOut, unavailable }

  let activeCoreProvider: String
  let connectedSubscriptions: [AccountRateLimitSnapshot]
  let keyAccounts: [KeyAccountPrice]
  let observedAt: Date?

  init(core: String, accounts: [AccountRateLimitSnapshot], keyAccounts: [KeyAccountPrice] = [], observedAt: Date? = nil) {
    activeCoreProvider = core
    connectedSubscriptions = accounts
    self.keyAccounts = keyAccounts
    self.observedAt = observedAt
  }

  init?(desktopPayload: Object) {
    guard let document = UsageDocument(payload: desktopPayload) else { return nil }
    self.init(core: document.coreProvider, accounts: document.accounts, keyAccounts: document.keyAccounts, observedAt: document.observedAt)
  }

  var core: AccountRateLimitSnapshot? {
    guard let wanted = UsageProvider(activeCoreProvider) else { return nil }
    return connectedSubscriptions.first { UsageProvider($0.provider) == wanted }
  }

  var ringState: Ring {
    guard let core else { return .unavailable }
    if core.state == .signedOut { return .signedOut }
    guard let left = remainingFraction else { return .unavailable }
    return left <= 0 ? .exhausted : .measured
  }

  var remainingFraction: Double? {
    guard let core, core.state != .signedOut, core.state != .unavailable else { return nil }
    return core.remainingFraction
  }

  var usedFraction: Double? { remainingFraction.map { 1 - $0 } }

  func isCore(_ account: AccountRateLimitSnapshot) -> Bool { core == account }

  /// USED fills the ring. Without a measurement the mark in the middle is hollow.
  @MainActor
  static func ringImage(used fraction: Double?) -> NSImage {
    let image = NSImage(size: NSSize(width: 24, height: 24), flipped: false) { _ in
      let track = NSBezierPath(ovalIn: NSRect(x: 2, y: 2, width: 20, height: 20))
      track.lineWidth = 2
      NSColor.black.withAlphaComponent(0.23).setStroke()
      track.stroke()
      NSColor.black.setStroke()
      if let fraction, fraction > 0 {
        let arc = NSBezierPath()
        arc.appendArc(
          withCenter: NSPoint(x: 12, y: 12), radius: 10, startAngle: 90, endAngle: 90 - 360 * fraction,
          clockwise: true)
        arc.lineWidth = 2
        arc.lineCapStyle = .round
        arc.stroke()
      }
      let dot = NSBezierPath(roundedRect: NSRect(x: 8.5, y: 8.5, width: 7, height: 7), xRadius: 1.5, yRadius: 1.5)
      var rotation = AffineTransform.identity
      rotation.translate(x: 12, y: 12)
      rotation.rotate(byDegrees: 45)
      rotation.translate(x: -12, y: -12)
      dot.transform(using: rotation)
      if fraction == nil {
        dot.stroke()
      } else {
        NSColor.black.setFill()
        dot.fill()
      }
      return true
    }
    image.isTemplate = true
    return image
  }
}
