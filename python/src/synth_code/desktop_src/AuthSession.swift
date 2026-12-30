import AppKit
import Foundation

/// Wire contract constants for the private-pipe `auth-session` companion operation.
enum AuthSessionContract {
  static let version = "synth.auth-session.v1"
  static let actionName = "auth-session"
}

private func strictAuthBool(_ raw: Any?) -> Bool? {
  guard let number = raw as? NSNumber, CFGetTypeID(number) == CFBooleanGetTypeID() else { return nil }
  return number.boolValue
}

private func strictAuthDouble(_ raw: Any?) -> Double? {
  guard let number = raw as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID(), number.doubleValue.isFinite else {
    return nil
  }
  return number.doubleValue
}

private func strictAuthGeneration(_ raw: Any?) -> String? {
  if let text = raw as? String { return text }
  if let number = raw as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID(),
     let value = Int(exactly: number.doubleValue), value >= 0, value <= 9_007_199_254_740_991 {
    return String(value)
  }
  return nil
}

/// Strictly independent account providers surfaced in Synth Code.
enum AuthProviderKind: String, CaseIterable, Codable, Hashable, Sendable {
  case synth = "synth"
  case chatgpt = "chatgpt"

  var displayName: String { self == .synth ? "Synth" : "ChatGPT" }
  /// The runtime's name for the provider this account pays for.
  var wire: String { self == .synth ? "inkling-2-mini" : "chatgpt-subscription" }
  /// Exact production origin expected for verified snapshots of this provider.
  var expectedOrigin: String {
    self == .synth ? "https://api.usesynth.ai" : "https://chatgpt.com/backend-api/codex"
  }

  static func parse(_ raw: String?) -> AuthProviderKind? {
    guard let value = raw?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
          !value.isEmpty
    else { return nil }
    switch value {
    case "synth", "inkling-2-mini", "synth_account": return .synth
    case "chatgpt", "codex", "chatgpt-subscription": return .chatgpt
    default: return nil
    }
  }
}

/// An account that a key of the person opens, as the bridge describes it. The app never holds the key.
struct KeyAccount: Equatable, Sendable {
  let provider: String
  /// The runtime's name for the provider this account pays for.
  let wire: String
  let label: String
  let state: String
  let connected: Bool
  /// A key is stored, and agents may not use it.
  let saved: Bool

  init?(payload: Object) {
    guard let provider = payload["provider"] as? String, let wire = payload["provider_id"] as? String,
          let label = payload["label"] as? String, let state = payload["state"] as? String else { return nil }
    (self.provider, self.wire, self.label, self.state) = (provider, wire, label, state)
    connected = strictAuthBool(payload["connected"]) ?? false
    saved = strictAuthBool(payload["saved"]) ?? false
  }

  static func list(_ payload: Any?) -> [KeyAccount] {
    (payload as? [Object] ?? []).compactMap(KeyAccount.init(payload:))
  }
}

/// The person can sign in, connect a key, or enable the local engine.
enum AccountKind: Hashable, Sendable {
  case signIn(AuthProviderKind), key(String), onDevice
}

/// The one check on a sign-in address before the app opens it, by itself or by a click: https, on a site that belongs to
/// the provider being signed in to.
enum SignInLink {
  static func url(_ raw: String, for provider: AuthProviderKind) -> URL? {
    guard let url = URL(string: raw), url.scheme?.lowercased() == "https",
          url.user == nil, url.password == nil, url.port == nil || url.port == 443,
          let host = url.host?.lowercased(),
          sites(provider).contains(where: { host == $0 || host.hasSuffix("." + $0) })
    else { return nil }
    return url
  }

  private static func sites(_ provider: AuthProviderKind) -> [String] {
    switch provider {
    case .synth: return ["usesynth.ai"]
    case .chatgpt: return ["openai.com", "chatgpt.com"]
    }
  }
}

/// Explicit surface and interaction mode declared to the companion `auth-session` pipe.
/// Desktop never relies on TTY detection or terminal prose scraping.
enum AuthSurface: String, Codable, Hashable, Sendable { case desktop, tui, cli }
enum AuthInteractionMode: String, Codable, Hashable, Sendable {
  case auto
  case browser = "browser_pkce"
  case device = "device_code"
}

enum AuthSessionOperation: String {
  case status, begin, cancel, ensure, doctor
  case signOut = "sign-out"
}

private enum AuthSessionEvent: String {
  case attemptStarted = "attempt_started"
  case deviceChallenge = "device_challenge"
  case invalidation
  case finished = "final"
  case cancelled
  case completed
  case browserURL = "browser_url"

  init?(payload: Object) {
    if let canonical = payload["event_type"] as? String {
      self.init(rawValue: canonical)
      return
    }
    let legacy = (payload["event"] as? String)
      ?? (payload["type"] as? String) ?? (payload["kind"] as? String) ?? ""
    switch legacy.lowercased() {
    case "invalidated", "other_surface_sign_out", "signed_out_elsewhere":
      self = .invalidation
    default:
      self.init(rawValue: legacy.lowercased())
    }
  }
}

/// Explicit, user-actionable recovery categories mapped to concise UI actions.
enum AuthReasonCategory: String, CaseIterable, Codable, Hashable, Sendable {
  case verifyEmail = "verify_email"
  case selectEligibleOrg = "select_eligible_org"
  case waitForReset = "wait_for_reset"
  case missingScope = "missing_scope"
  case accountOnlyConsent = "account_only_consent"
  case revoked = "revoked"
  case networkFailure = "network_failure"
  case unavailableModel = "unavailable_model"
  case signInNotRemoved = "sign_in_not_removed"

  var recoveryTitle: String {
    switch self {
    case .verifyEmail: return "Verify email"
    case .selectEligibleOrg: return "Select organization"
    case .waitForReset: return "Wait for reset"
    case .missingScope: return "Grant access"
    case .accountOnlyConsent: return "Enable inference"
    case .revoked: return "Sign in again"
    case .networkFailure, .signInNotRemoved: return "Retry"
    case .unavailableModel: return "Choose model"
    }
  }

  /// The saved sign-in cannot help here. Without a new one the same refusal comes back and no browser opens.
  var needsNewSignIn: Bool { self == .revoked || self == .missingScope }

  var conciseStateLabel: String {
    switch self {
    case .verifyEmail: return "Email unverified"
    case .selectEligibleOrg: return "Organization required"
    case .waitForReset: return "Limit reached"
    case .missingScope: return "Access required"
    case .accountOnlyConsent: return "Account only"
    case .revoked: return "Session revoked"
    case .networkFailure: return "Connection failed"
    case .unavailableModel: return "Model unavailable"
    case .signInNotRemoved: return "Sign-in not removed"
    }
  }

  static func recoveryTitle(for reasonCategory: String?, retryAction: String? = nil) -> String? {
    if let raw = reasonCategory?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
       let known = AuthReasonCategory(rawValue: raw) { return known.recoveryTitle }
    guard let action = retryAction?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
          !action.isEmpty else { return nil }
    switch action {
    case "verify_email": return "Verify email"
    case "select_eligible_org", "select_org": return "Select organization"
    case "wait_for_reset": return "Wait for reset"
    case "grant_scope", "missing_scope": return "Grant access"
    case "enable_inference", "account_only_consent": return "Enable inference"
    case "reauthenticate", "sign_in", "sign_in_again", "revoked": return "Sign in again"
    case "choose_model", "unavailable_model": return "Choose model"
    case "retry", "retry_sign_out", "network_failure": return "Retry"
    default: return nil
    }
  }
}

/// Redacted per-provider snapshot separating identity from inference grant and model eligibility.
struct AuthProviderSnapshot: Equatable, Sendable, CustomStringConvertible, CustomDebugStringConvertible {
  let provider: AuthProviderKind
  let authenticated: Bool
  /// The service's own id of the organization that is signed in. Its name can change, and two can have one name.
  let accountID: String?
  let identityLabel: String?
  let planLabel: String?
  let inferenceGrantState: String
  let effectiveModelEligible: Bool
  let fundingLabel: String?
  let resetAtISO: String?
  let accountGeneration: String
  let reasonCategory: String?
  let retryAction: String?
  let recoveryTitle: String?
  let remoteLogoutConfirmed: Bool?
  /// Where the helper found the ChatGPT sign-in (`chatgpt_profile_source`).
  let profileSource: String?
  /// True when profile metadata is absent (legacy/unit payload) or explicitly production.
  let isProductionProfile: Bool

  /// `Codex` when the helper uses the owner's own Codex sign-in; nil for the app profile.
  var sourceLabel: String? { profileSource == "external_codex" ? "Codex" : nil }

  var needsRecovery: Bool { authenticated && !effectiveModelEligible }

  var effectiveRecoveryTitle: String? {
    if let explicit = recoveryTitle?.trimmingCharacters(in: .whitespacesAndNewlines), !explicit.isEmpty {
      return explicit
    }
    return AuthReasonCategory.recoveryTitle(for: reasonCategory, retryAction: retryAction)
      ?? (needsRecovery ? "Retry" : nil)
  }

  var conciseStatusLabel: String {
    if !authenticated { return remoteLogoutConfirmed == false ? "Signed out locally" : "Signed out" }
    if !effectiveModelEligible {
      if let raw = reasonCategory?.lowercased(), let cat = AuthReasonCategory(rawValue: raw) {
        return cat.conciseStateLabel
      }
      switch inferenceGrantState.lowercased() {
      case "account_only": return "Account only"
      case "exhausted": return "Limit reached"
      case "revoked": return "Session revoked"
      case "missing_scope": return "Access required"
      case "denied": return "Access denied"
      case "unverified": return "Unverified"
      default: return "Unavailable"
      }
    }
    let parts = [planLabel, fundingLabel].compactMap {
      let s = $0?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
      return s.isEmpty ? nil : s
    }
    let shown = parts + [sourceLabel].compactMap { $0 }
    return shown.isEmpty ? "Ready" : shown.joined(separator: " · ")
  }

  var conciseSummaryLine: String {
    guard authenticated else { return conciseStatusLabel }
    let id = identityLabel?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
    return id.isEmpty ? conciseStatusLabel : "\(id) · \(conciseStatusLabel)"
  }

  var description: String {
    "AuthProviderSnapshot(provider: \(provider.rawValue), authenticated: \(authenticated), "
      + "grant: \(inferenceGrantState), eligible: \(effectiveModelEligible), "
      + "generation: \(accountGeneration), reason: \(reasonCategory ?? "none"))"
  }
  var debugDescription: String { description }

  init(
    provider: AuthProviderKind, authenticated: Bool, accountID: String? = nil, identityLabel: String? = nil,
    planLabel: String? = nil, inferenceGrantState: String = "signed_out",
    effectiveModelEligible: Bool = false, fundingLabel: String? = nil, resetAtISO: String? = nil,
    accountGeneration: String = "", reasonCategory: String? = nil, retryAction: String? = nil,
    recoveryTitle: String? = nil, remoteLogoutConfirmed: Bool? = nil, profileSource: String? = nil,
    isProductionProfile: Bool = true
  ) {
    self.provider = provider
    self.authenticated = authenticated
    self.accountID = accountID
    self.identityLabel = identityLabel
    self.planLabel = planLabel
    self.inferenceGrantState = inferenceGrantState
    self.effectiveModelEligible = effectiveModelEligible
    self.fundingLabel = fundingLabel
    self.resetAtISO = resetAtISO
    self.accountGeneration = accountGeneration
    self.reasonCategory = reasonCategory
    self.retryAction = retryAction
    self.recoveryTitle = recoveryTitle ?? AuthReasonCategory.recoveryTitle(
      for: reasonCategory, retryAction: retryAction)
    self.remoteLogoutConfirmed = remoteLogoutConfirmed
    self.profileSource = profileSource
    self.isProductionProfile = isProductionProfile
  }

  static func signedOut(
    _ provider: AuthProviderKind, accountGeneration: String = "",
    reasonCategory: String? = nil, remoteLogoutConfirmed: Bool? = nil
  ) -> AuthProviderSnapshot {
    let revoked = reasonCategory == AuthReasonCategory.revoked.rawValue
    return AuthProviderSnapshot(
      provider: provider, authenticated: false,
      inferenceGrantState: revoked ? "revoked" : "signed_out",
      effectiveModelEligible: false, accountGeneration: accountGeneration,
      reasonCategory: reasonCategory, retryAction: revoked ? "sign_in_again" : nil,
      recoveryTitle: AuthReasonCategory.recoveryTitle(for: reasonCategory),
      remoteLogoutConfirmed: remoteLogoutConfirmed)
  }

  init?(payload: Object, defaultProvider: AuthProviderKind? = nil, envelope: Object? = nil, now: Date = Date()) {
    let parsedProvider = AuthProviderKind.parse(payload["provider"] as? String)
    if payload["provider"] != nil && !(payload["provider"] is NSNull) && parsedProvider == nil { return nil }
    if let parsedProvider, let defaultProvider, parsedProvider != defaultProvider { return nil }
    guard let provider = parsedProvider ?? defaultProvider else { return nil }
    let authBool: Bool
    if let explicit = strictAuthBool(payload["authenticated"]) { authBool = explicit }
    else if payload["authenticated"] == nil, let connected = strictAuthBool(payload["connected"]) { authBool = connected }
    else { return nil }
    if let rawOrg = payload["organization_id"], !(rawOrg is NSNull), !(rawOrg is String) { return nil }
    let orgID = payload["organization_id"] as? String
    if let rawProfileName = payload["profile_name"], !(rawProfileName is NSNull) {
      guard let name = rawProfileName as? String, !name.isEmpty else { return nil }
    }
    if let rawProfileMode = payload["profile_mode"], !(rawProfileMode is NSNull) {
      guard let mode = rawProfileMode as? String, !mode.isEmpty else { return nil }
    }
    let profileName = payload["profile_name"] as? String
    let profileMode = payload["profile_mode"] as? String
    let isProductionProfile: Bool
    if profileName != nil || profileMode != nil {
      if profileName == "production" && profileMode == "production" {
        isProductionProfile = true
      } else if profileMode == "isolated" && profileName != nil {
        isProductionProfile = false
      } else if authBool {
        return nil
      } else {
        isProductionProfile = false
      }
    } else {
      isProductionProfile = true
    }
    if let rawOrigin = payload["origin"], !(rawOrigin is NSNull) {
      guard let origin = rawOrigin as? String else { return nil }
      if authBool && origin != provider.expectedOrigin { return nil }
    }
    if let rawExpiry = payload["expires_at"], !(rawExpiry is NSNull) {
      guard let expiry = strictAuthDouble(rawExpiry) else { return nil }
      if authBool && expiry <= now.timeIntervalSince1970 { return nil }
    }
    if let rawVerified = payload["last_verified_at"], !(rawVerified is NSNull) {
      guard let verified = rawVerified as? String,
            let instant = UsageWindowModel.parseISO8601(verified) else { return nil }
      if authBool && instant > now { return nil }
    }
    if let rawGen = payload["account_generation"], !(rawGen is NSNull), strictAuthGeneration(rawGen) == nil {
      return nil
    }
    let generation = strictAuthGeneration(payload["account_generation"])
      ?? (payload["generation"] as? String) ?? ""
    if let envelope {
      if let rawTopOrg = envelope["organization_id"], !(rawTopOrg is NSNull), !(rawTopOrg is String) { return nil }
      if envelope["organization_id"] != nil || payload["organization_id"] != nil {
        let topOrg = envelope["organization_id"] as? String
        if envelope["organization_id"] != nil && topOrg != orgID { return nil }
      }
      if let rawTopGen = envelope["account_generation"], !(rawTopGen is NSNull) {
        guard let topGen = strictAuthGeneration(rawTopGen) else { return nil }
        if !generation.isEmpty && topGen != generation { return nil }
      }
      if let rawTopAuth = envelope["authenticated"], !(rawTopAuth is NSNull) {
        guard let topAuth = strictAuthBool(rawTopAuth), topAuth == authBool else { return nil }
      }
      if let topReason = envelope["reason_category"] as? String,
         let snapReason = payload["reason_category"] as? String, topReason != snapReason {
        return nil
      }
    }
    let grantState = (payload["inference_grant_state"] as? String)
      ?? (payload["inference_grant"] as? String) ?? (authBool ? "unverified" : "signed_out")
    if let rawReady = payload["ready"], !(rawReady is NSNull), strictAuthBool(rawReady) == nil { return nil }
    if let rawEligible = payload["effective_model_eligible"], !(rawEligible is NSNull),
       strictAuthBool(rawEligible) == nil { return nil }
    let rawEligibility = strictAuthBool(payload["ready"])
      ?? strictAuthBool(payload["effective_model_eligible"])
      ?? (authBool && grantState.lowercased() == "ready")
    let effectiveEligible = rawEligibility && isProductionProfile
    self.init(
      provider: provider, authenticated: authBool, accountID: orgID,
      identityLabel: (payload["identity_label"] as? String)
        ?? (payload["identity"] as? String) ?? (payload["email"] as? String),
      planLabel: (payload["plan_label"] as? String) ?? (payload["plan"] as? String),
      inferenceGrantState: grantState,
      effectiveModelEligible: effectiveEligible,
      fundingLabel: (payload["funding_label"] as? String) ?? (payload["funding"] as? String),
      resetAtISO: (payload["allowance_resumes_at"] as? String)
        ?? (payload["reset_at_iso"] as? String) ?? (payload["reset_at"] as? String),
      accountGeneration: generation,
      reasonCategory: (payload["reason_category"] as? String) ?? (payload["reason"] as? String),
      retryAction: payload["retry_action"] as? String,
      recoveryTitle: payload["recovery_title"] as? String,
      remoteLogoutConfirmed: strictAuthBool(payload["revocation_complete"])
        ?? strictAuthBool(payload["remote_logout_confirmed"]),
      profileSource: payload["chatgpt_profile_source"] as? String,
      isProductionProfile: isProductionProfile)
  }
}

/// Transient OAuth device authorization challenge.
/// `userCode` and `verificationURI` are strictly redacted in `description` and `debugDescription`.
struct DeviceChallengeState: Equatable, Sendable, CustomStringConvertible, CustomDebugStringConvertible {
  let attemptId: String
  let provider: AuthProviderKind
  let userCode: String
  let verificationURI: String
  let expiresAtISO: String?

  var expiresAt: Date? { expiresAtISO.flatMap(UsageWindowModel.parseISO8601) }
  var isExpired: Bool { expiresAt.map { $0 <= Date() } ?? false }

  func expiryLabel(now: Date = Date()) -> String {
    guard let date = expiresAt else { return expiresAtISO ?? "Expires soon" }
    let remaining = Int(ceil(date.timeIntervalSince(now)))
    if remaining <= 0 { return "Expired" }
    let minutes = remaining / 60, seconds = remaining % 60
    return minutes > 0 ? String(format: "Expires in %dm %02ds", minutes, seconds) : "Expires in \(seconds)s"
  }

  var description: String {
    "DeviceChallengeState(attemptId: \(attemptId), provider: \(provider.rawValue), "
      + "userCode: <redacted>, verificationURI: <redacted>, expiresAtISO: \(expiresAtISO ?? "none"))"
  }
  var debugDescription: String { description }

  init(
    attemptId: String, provider: AuthProviderKind, userCode: String,
    verificationURI: String, expiresAtISO: String? = nil
  ) {
    self.attemptId = attemptId
    self.provider = provider
    self.userCode = userCode
    self.verificationURI = verificationURI
    self.expiresAtISO = expiresAtISO
  }

  init?(payload: Object, defaultProvider: AuthProviderKind? = nil, defaultAttemptId: String? = nil) {
    let source = (payload["device_challenge"] as? Object) ?? payload
    guard let userCode = (source["user_code"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines),
          !userCode.isEmpty,
          let uri = ((source["verification_uri"] as? String)
            ?? (source["verification_url"] as? String)
            ?? (source["verification_uri_complete"] as? String))?
            .trimmingCharacters(in: .whitespacesAndNewlines),
          !uri.isEmpty
    else { return nil }
    let attemptId = (source["attempt_id"] as? String)
      ?? (payload["attempt_id"] as? String) ?? defaultAttemptId ?? ""
    guard !attemptId.isEmpty else { return nil }
    let provider = AuthProviderKind.parse(source["provider"] as? String)
      ?? AuthProviderKind.parse(payload["provider"] as? String) ?? defaultProvider ?? .synth
    let expiresAt = (source["expires_at_iso"] as? String) ?? (source["expires_at"] as? String)
      ?? (payload["expires_at_iso"] as? String) ?? (payload["expires_at"] as? String)
    self.init(
      attemptId: attemptId, provider: provider, userCode: userCode,
      verificationURI: uri, expiresAtISO: expiresAt)
  }
}

/// Main-actor coordinator for the `synth.auth-session.v1` private-pipe contract.
@MainActor
final class AuthSessionCoordinator {
  typealias AuthRPC = @MainActor (_ action: String, _ arguments: Object) async throws -> Object
  typealias BrowserOpener = @MainActor (_ url: URL) -> Bool

  private(set) var snapshots: [AuthProviderKind: AuthProviderSnapshot] = [
    .synth: .signedOut(.synth),
    .chatgpt: .signedOut(.chatgpt),
  ]
  private(set) var activeAttemptId: String?
  private(set) var activeProvider: AuthProviderKind?
  private(set) var activeChallenge: DeviceChallengeState?
  private(set) var inFlightOperation: String?
  /// The current sign-in, also before the helper names it: a cancelled or replaced one says nothing more.
  private var beginning = 0
  var isSigningIn: Bool { inFlightOperation == "begin" || activeAttemptId != nil }
  /// nil while Core runs on an account without a sign-in of its own.
  private(set) var activeCoreProvider: AuthProviderKind? = .synth
  private(set) var cancelledAttemptIds: Set<String> = []
  private var invalidatedGenerations: [AuthProviderKind: Set<String>] = [.synth: [], .chatgpt: []]
  private var localFences: [AuthProviderKind: UInt64] = [.synth: 1, .chatgpt: 1]

  var transport: AuthRPC?
  var openBrowser: BrowserOpener = { NSWorkspace.shared.open($0) }
  var onSnapshotsChanged: (([AuthProviderKind: AuthProviderSnapshot]) -> Void)?
  var onChallengeChanged: ((DeviceChallengeState?) -> Void)?
  var onStatusMessage: ((String) -> Void)?
  var onProviderInvalidated: ((AuthProviderKind, String) -> Void)?

  func snapshot(for provider: AuthProviderKind) -> AuthProviderSnapshot {
    snapshots[provider] ?? .signedOut(provider)
  }
  func currentFence(for provider: AuthProviderKind) -> UInt64 { localFences[provider] ?? 1 }
  func setActiveCoreProvider(_ provider: AuthProviderKind?) {
    guard activeCoreProvider != provider else { return }
    let previous = activeCoreProvider
    activeCoreProvider = provider
    if let previous { bumpFence(for: previous) }
  }

  static func makeRequestPayload(
    operation: AuthSessionOperation, provider: AuthProviderKind? = nil, surface: AuthSurface = .desktop,
    interactionMode: AuthInteractionMode? = nil, attemptId: String? = nil, extra: Object = [:]
  ) -> Object {
    var payload = extra
    payload["schema_version"] = AuthSessionContract.version
    payload["operation"] = operation.rawValue
    if let provider { payload["provider"] = provider.rawValue }
    if operation == .begin {
      payload["surface"] = surface.rawValue
      if let interactionMode { payload["interaction_mode"] = interactionMode.rawValue }
    }
    if operation == .cancel, let attemptId, !attemptId.isEmpty {
      payload["attempt_id"] = attemptId
    }
    return payload
  }

  func refreshStatus() async {
    guard let transport else { return }
    let fences = localFences
    do {
      let response = try await transport(
        AuthSessionContract.actionName, Self.makeRequestPayload(operation: .status, surface: .desktop))
      handlePipeEvent(response, expectedFences: fences)
    } catch {
      onStatusMessage?("Account status unavailable")
    }
  }

  /// BEGAN runs as soon as the sign-in counts as begun, before its helper is asked: from then on it can be left.
  func begin(
    provider: AuthProviderKind, mode: AuthInteractionMode = .auto, reasonCategory: String? = nil,
    began: () -> Void = {}
  ) async {
    guard let transport else {
      onStatusMessage?("\(provider.displayName) sign-in unavailable")
      return
    }
    if let existing = activeAttemptId {
      cancelledAttemptIds.insert(existing)
      activeAttemptId = nil
      setChallenge(nil)
    }
    let fence = currentFence(for: provider)
    beginning &+= 1
    let mine = beginning
    inFlightOperation = "begin"
    activeProvider = provider
    began()
    let reason = (reasonCategory ?? snapshot(for: provider).reasonCategory).flatMap(AuthReasonCategory.init(rawValue:))
    let renew = provider == .synth && reason?.needsNewSignIn == true
    let payload = Self.makeRequestPayload(
      operation: .begin, provider: provider, surface: .desktop, interactionMode: mode,
      extra: renew ? ["renew": true] : [:])
    do {
      let response = try await transport(AuthSessionContract.actionName, payload)
      guard beginning == mine else { return }
      if inFlightOperation == "begin" && activeProvider == provider { inFlightOperation = nil }
      if let fallback = processPipeEvent(response, expectedFences: [provider: fence], defaultProvider: provider) {
        await performDeviceFallback(provider: fallback.provider, failedAttemptId: fallback.attemptId, renew: renew)
      } else if response["event_type"] as? String == "final", strictAuthBool(response["authenticated"]) == false,
                strictAuthBool(response["cancelled"]) != true {
        onStatusMessage?(response["detail"] as? String ?? "\(provider.displayName) sign-in failed")
      }
    } catch {
      guard beginning == mine else { return }
      if inFlightOperation == "begin" && activeProvider == provider {
        inFlightOperation = nil
        activeProvider = nil
        activeAttemptId = nil
        setChallenge(nil)
      }
      let cause = (error as? Refusal).map { " · " + $0.localizedDescription } ?? ""
      onStatusMessage?("\(provider.displayName) sign-in failed" + cause)
    }
  }

  func cancel(attemptId: String? = nil) async {
    let targetId = attemptId ?? activeAttemptId ?? activeChallenge?.attemptId
    let unnamed = targetId == nil && inFlightOperation == "begin"
    beginning &+= 1
    if let targetId, !targetId.isEmpty { cancelledAttemptIds.insert(targetId) }
    activeAttemptId = nil
    activeProvider = nil
    inFlightOperation = nil
    setChallenge(nil)
    guard let transport, unnamed || targetId?.isEmpty == false else { return }
    let payload = Self.makeRequestPayload(operation: .cancel, surface: .desktop, attemptId: targetId)
    _ = try? await transport(AuthSessionContract.actionName, payload)
  }

  func ensure(
    provider: AuthProviderKind, role: String = "core", model: String? = nil, tier: String? = nil
  ) async -> AuthProviderSnapshot? {
    guard let transport else { return snapshot(for: provider) }
    let fence = currentFence(for: provider)
    var extra: Object = ["role": role]
    if let model, !model.isEmpty { extra["model"] = model }
    if let tier, !tier.isEmpty { extra["tier"] = tier }
    do {
      let response = try await transport(
        AuthSessionContract.actionName,
        Self.makeRequestPayload(operation: .ensure, provider: provider, surface: .desktop, extra: extra))
      handlePipeEvent(response, expectedFences: [provider: fence], defaultProvider: provider)
      return snapshot(for: provider)
    } catch {
      onStatusMessage?("\(provider.displayName) check failed")
      return nil
    }
  }

  func signOut(provider: AuthProviderKind) async {
    let previousGen = snapshot(for: provider).accountGeneration
    if !previousGen.isEmpty { invalidatedGenerations[provider, default: []].insert(previousGen) }
    bumpFence(for: provider)
    clearAttemptIfMatching(provider: provider)
    inFlightOperation = "sign-out"
    let fence = currentFence(for: provider)
    defer { if inFlightOperation == "sign-out" { inFlightOperation = nil } }
    guard let transport else {
      let localOut = AuthProviderSnapshot.signedOut(
        provider, accountGeneration: nextLocalGeneration(after: previousGen), remoteLogoutConfirmed: false)
      snapshots[provider] = localOut
      onSnapshotsChanged?(snapshots)
      onProviderInvalidated?(provider, localOut.accountGeneration)
      return
    }
    do {
      let response = try await transport(
        AuthSessionContract.actionName,
        Self.makeRequestPayload(operation: .signOut, provider: provider, surface: .desktop))
      guard currentFence(for: provider) == fence else { return }
      let parsed = (response["snapshot"] as? Object).flatMap {
        AuthProviderSnapshot(payload: $0, defaultProvider: provider, envelope: response)
      }
        ?? AuthProviderSnapshot(payload: response, defaultProvider: provider)
        ?? AuthProviderSnapshot.signedOut(
          provider,
          accountGeneration: strictAuthGeneration(response["account_generation"]) ?? nextLocalGeneration(after: previousGen),
          remoteLogoutConfirmed: strictAuthBool(response["revocation_complete"])
            ?? strictAuthBool(response["remote_logout_confirmed"]))
      snapshots[provider] = parsed
      onSnapshotsChanged?(snapshots)
      onProviderInvalidated?(provider, parsed.accountGeneration)
      if parsed.remoteLogoutConfirmed == false {
        onStatusMessage?("\(provider.displayName) signed out locally · remote revocation unconfirmed")
      }
    } catch {
      onStatusMessage?("\(provider.displayName) sign-out failed")
    }
  }

  func doctor(live: Bool = false) async throws -> Object {
    guard let transport else { throw Refusal("paired_client_unavailable") }
    return try await transport(
      AuthSessionContract.actionName,
      Self.makeRequestPayload(operation: .doctor, surface: .desktop, extra: ["live": live]))
  }

  func handleExternalInvalidation(
    provider: AuthProviderKind, newGeneration: String,
    reason: String? = AuthReasonCategory.revoked.rawValue
  ) {
    let oldGen = snapshot(for: provider).accountGeneration
    if !oldGen.isEmpty { invalidatedGenerations[provider, default: []].insert(oldGen) }
    bumpFence(for: provider)
    clearAttemptIfMatching(provider: provider)
    snapshots[provider] = AuthProviderSnapshot.signedOut(
      provider, accountGeneration: newGeneration, reasonCategory: reason)
    onSnapshotsChanged?(snapshots)
    onProviderInvalidated?(provider, newGeneration)
  }

  @discardableResult
  func applySnapshotIfFresh(_ incoming: AuthProviderSnapshot, expectedFence: UInt64? = nil) -> Bool {
    let provider = incoming.provider
    if let expectedFence, currentFence(for: provider) != expectedFence { return false }
    if !incoming.accountGeneration.isEmpty,
       invalidatedGenerations[provider]?.contains(incoming.accountGeneration) == true { return false }
    let currentGen = snapshot(for: provider).accountGeneration
    if let cNum = Int(currentGen), let iNum = Int(incoming.accountGeneration), iNum < cNum { return false }
    if !currentGen.isEmpty && !incoming.accountGeneration.isEmpty && currentGen != incoming.accountGeneration {
      invalidatedGenerations[provider, default: []].insert(currentGen)
    }
    snapshots[provider] = incoming
    onSnapshotsChanged?(snapshots)
    return true
  }

  func handlePipeEvent(
    _ payload: Object, expectedFences: [AuthProviderKind: UInt64]? = nil,
    defaultProvider: AuthProviderKind? = nil
  ) {
    if let fallback = processPipeEvent(payload, expectedFences: expectedFences, defaultProvider: defaultProvider) {
      Task { @MainActor [weak self] in
        await self?.performDeviceFallback(provider: fallback.provider, failedAttemptId: fallback.attemptId)
      }
    }
  }

  private func processPipeEvent(
    _ payload: Object, expectedFences: [AuthProviderKind: UInt64]? = nil,
    defaultProvider: AuthProviderKind? = nil
  ) -> (provider: AuthProviderKind, attemptId: String)? {
    if strictAuthBool(payload["discarded_stale"]) == true { return nil }
    let eventAttemptId = payload["attempt_id"] as? String
    if let eventAttemptId, !eventAttemptId.isEmpty, cancelledAttemptIds.contains(eventAttemptId) { return nil }
    let event = AuthSessionEvent(payload: payload)
    let operation = (payload["operation"] as? String).flatMap(AuthSessionOperation.init(rawValue:))
    let finishedAttempt = event == .completed
      || (event == .finished && (operation == .begin || operation == .cancel))

    if event == .cancelled || (finishedAttempt && strictAuthBool(payload["cancelled"]) == true) {
      if let eventAttemptId, !eventAttemptId.isEmpty { cancelledAttemptIds.insert(eventAttemptId) }
      if eventAttemptId == nil || eventAttemptId == activeAttemptId || eventAttemptId == activeChallenge?.attemptId {
        activeAttemptId = nil; activeProvider = nil; inFlightOperation = nil; setChallenge(nil)
      }
      return nil
    }
    if event == .invalidation {
      if let provider = AuthProviderKind.parse(payload["provider"] as? String) ?? defaultProvider {
        if let fence = expectedFences?[provider], currentFence(for: provider) != fence { return nil }
        let newGen = strictAuthGeneration(payload["account_generation"])
          ?? nextLocalGeneration(after: snapshot(for: provider).accountGeneration)
        if let current = Int(snapshot(for: provider).accountGeneration),
           let incoming = Int(newGen), incoming < current { return nil }
        handleExternalInvalidation(
          provider: provider, newGeneration: newGen,
          reason: (payload["reason"] as? String) ?? (payload["reason_category"] as? String)
            ?? AuthReasonCategory.revoked.rawValue)
      }
      return nil
    }

    let resolvedProvider = AuthProviderKind.parse(payload["provider"] as? String) ?? defaultProvider
    if let eventAttemptId, !eventAttemptId.isEmpty, !finishedAttempt {
      activeAttemptId = eventAttemptId
      if let resolvedProvider { activeProvider = resolvedProvider }
    }

    if let rawURL = (payload["browser_url"] as? String) ?? (event == .browserURL ? payload["url"] as? String : nil),
       !rawURL.isEmpty
    {
      let attempt = eventAttemptId ?? activeAttemptId ?? UUID().uuidString
      let provider = resolvedProvider ?? activeProvider ?? .synth
      guard let url = SignInLink.url(rawURL, for: provider) else {
        onStatusMessage?("\(provider.displayName) sign-in address refused")
        Task { @MainActor [weak self] in await self?.cancel(attemptId: attempt) }
        return nil
      }
      activeAttemptId = attempt; activeProvider = provider
      if !openBrowser(url) {
        if let embedded = DeviceChallengeState(payload: payload, defaultProvider: provider, defaultAttemptId: attempt) {
          setChallenge(embedded)
          return nil
        }
        return (provider, attempt)
      }
    }

    if let challenge = DeviceChallengeState(
      payload: payload, defaultProvider: resolvedProvider ?? activeProvider,
      defaultAttemptId: eventAttemptId ?? activeAttemptId)
    {
      guard !cancelledAttemptIds.contains(challenge.attemptId) else { return nil }
      activeAttemptId = challenge.attemptId; activeProvider = challenge.provider
      setChallenge(challenge)
    }

    var updatedAny = false
    if let providersMap = payload["providers"] as? Object {
      let primaryProvider = AuthProviderKind.parse(payload["provider"] as? String) ?? .synth
      for kind in AuthProviderKind.allCases {
        let envelopeForKind: Object? = kind == primaryProvider ? payload : nil
        if let row = providersMap[kind.rawValue] as? Object,
           let snap = AuthProviderSnapshot(payload: row, defaultProvider: kind, envelope: envelopeForKind),
           applySnapshotIfFresh(snap, expectedFence: expectedFences?[kind]) { updatedAny = true }
      }
    }
    if let snapDict = payload["snapshot"] as? Object,
       let snap = AuthProviderSnapshot(payload: snapDict, defaultProvider: resolvedProvider, envelope: payload) {
      if applySnapshotIfFresh(snap, expectedFence: expectedFences?[snap.provider]) { updatedAny = true }
    } else if payload["providers"] == nil || payload["providers"] is NSNull,
              let flat = AuthProviderSnapshot(payload: payload, defaultProvider: resolvedProvider) {
      if applySnapshotIfFresh(flat, expectedFence: expectedFences?[flat.provider]) { updatedAny = true }
    }

    if finishedAttempt || (updatedAny && strictAuthBool(payload["completed"]) == true) {
      if eventAttemptId == nil || eventAttemptId == activeAttemptId || eventAttemptId == activeChallenge?.attemptId {
        activeAttemptId = nil; activeProvider = nil; inFlightOperation = nil; setChallenge(nil)
      }
    }
    return nil
  }

  private func performDeviceFallback(
    provider: AuthProviderKind, failedAttemptId: String, renew: Bool = false
  ) async {
    guard let transport, !cancelledAttemptIds.contains(failedAttemptId) else {
      if transport == nil { onStatusMessage?("Browser unavailable") }
      return
    }
    let fence = currentFence(for: provider)
    let payload = Self.makeRequestPayload(
      operation: .begin, provider: provider, surface: .desktop, interactionMode: .device,
      extra: renew ? ["renew": true] : [:])
    do {
      let response = try await transport(AuthSessionContract.actionName, payload)
      guard !cancelledAttemptIds.contains(failedAttemptId) else { return }
      _ = processPipeEvent(response, expectedFences: [provider: fence], defaultProvider: provider)
    } catch {
      onStatusMessage?("Device sign-in unavailable")
    }
  }

  private func clearAttemptIfMatching(provider: AuthProviderKind) {
    guard activeProvider == provider else { return }
    if let attempt = activeAttemptId { cancelledAttemptIds.insert(attempt) }
    activeAttemptId = nil; activeProvider = nil; setChallenge(nil)
  }

  private func setChallenge(_ challenge: DeviceChallengeState?) {
    guard activeChallenge != challenge else { return }
    activeChallenge = challenge
    onChallengeChanged?(challenge)
  }

  private func bumpFence(for provider: AuthProviderKind) {
    localFences[provider] = (localFences[provider] ?? 1) &+ 1
  }

  private func nextLocalGeneration(after previous: String) -> String {
    if let number = Int(previous) { return String(number + 1) }
    return "local-\(UUID().uuidString.prefix(8).lowercased())"
  }
}

/// Native AppKit sheet displaying a transient device authorization challenge.
/// Uses concise labels and states only — zero instructional copy, zero secret logging.
@MainActor
final class DeviceCodeChallengeSheet: NSObject, NSWindowDelegate {
  let panel = NSPanel(
    contentRect: NSRect(x: 0, y: 0, width: 380, height: 224),
    styleMask: [.titled, .closable], backing: .buffered, defer: true)
  let titleField = label("Sign in")
  let codeField = NSTextField(labelWithString: "")
  let uriField = label("", secondary: true)
  let expiryField = label("", secondary: true)
  let copyButton: Button
  let openLinkButton: Button
  let cancelButton: Button

  private(set) var currentChallenge: DeviceChallengeState?
  private(set) var isPresented = false
  nonisolated(unsafe) private var expiryTimer: Timer?
  private weak var hostWindow: NSWindow?

  enum ExpiredChoice { case retry, local }
  var onExpired: ((DeviceChallengeState, ExpiredChoice) -> Void)?
  private var expired = false
  var onCopyCode: ((String) -> Void)?
  var onOpenLink: ((URL) -> Bool) = { NSWorkspace.shared.open($0) }
  var onCancel: ((String) -> Void)?

  override init() {
    var copyAction: () -> Void = {}
    var openAction: () -> Void = {}
    var cancelAction: () -> Void = {}
    copyButton = Button("Copy code") { copyAction() }
    openLinkButton = Button("Open link") { openAction() }
    cancelButton = Button("Cancel") { cancelAction() }
    super.init()
    copyAction = { [weak self] in
      guard let self else { return }
      if self.expired { self.finishExpired(.local) } else { self.performCopyCode() }
    }
    openAction = { [weak self] in
      guard let self else { return }
      if self.expired { self.finishExpired(.retry) } else { self.performOpenLink() }
    }
    cancelAction = { [weak self] in self?.performCancel() }

    panel.title = "Device sign-in"
    panel.isReleasedWhenClosed = false
    panel.hidesOnDeactivate = false
    panel.isFloatingPanel = false
    panel.autorecalculatesKeyViewLoop = true
    panel.delegate = self

    titleField.font = .systemFont(ofSize: 14, weight: .semibold)
    titleField.setAccessibilityLabel("Sign-in provider")
    codeField.font = .monospacedSystemFont(ofSize: 27, weight: .semibold)
    codeField.alignment = .center
    codeField.isSelectable = true; codeField.isEditable = false
    codeField.setAccessibilityLabel("Device code")
    uriField.font = .systemFont(ofSize: 12); uriField.lineBreakMode = .byTruncatingMiddle
    uriField.isSelectable = true
    uriField.setAccessibilityLabel("Verification link")
    expiryField.font = .systemFont(ofSize: 12)
    expiryField.setAccessibilityLabel("Code expiration")
    cancelButton.keyEquivalent = "\u{1b}"
    openLinkButton.keyEquivalent = "\r"

    let ground = NSBox()
    ground.boxType = .custom; ground.borderWidth = 0; ground.cornerRadius = 9
    ground.fillColor = NSColor.labelColor.withAlphaComponent(0.05); codeField.translatesAutoresizingMaskIntoConstraints = false
    ground.addSubview(codeField)
    expiryField.setContentCompressionResistancePriority(.required, for: .horizontal)
    let facts = stack([uriField, NSView(), expiryField], spacing: 12)
    let actions = stack([NSView(), cancelButton, copyButton, openLinkButton], spacing: 8)
    let column = stack([titleField, ground, facts, actions], vertical: true, spacing: 12)
    column.setCustomSpacing(16, after: facts)
    column.translatesAutoresizingMaskIntoConstraints = false
    if let content = panel.contentView {
      content.addSubview(column)
      NSLayoutConstraint.activate([
        column.leadingAnchor.constraint(equalTo: content.leadingAnchor, constant: 20),
        column.trailingAnchor.constraint(equalTo: content.trailingAnchor, constant: -20),
        column.topAnchor.constraint(equalTo: content.topAnchor, constant: 20),
        column.bottomAnchor.constraint(equalTo: content.bottomAnchor, constant: -20),
        ground.widthAnchor.constraint(equalTo: column.widthAnchor), ground.heightAnchor.constraint(equalToConstant: 64),
        codeField.centerYAnchor.constraint(equalTo: ground.centerYAnchor), codeField.widthAnchor.constraint(equalTo: ground.widthAnchor),
        facts.widthAnchor.constraint(equalTo: column.widthAnchor),
        actions.widthAnchor.constraint(equalTo: column.widthAnchor),
      ])
    }
  }

  func configure(_ challenge: DeviceChallengeState) {
    stopExpiryTimer()
    currentChallenge = challenge
    expired = false
    copyButton.isHidden = false
    copyButton.title = "Copy code"
    openLinkButton.title = "Open link"
    openLinkButton.keyEquivalent = "\r"
    codeField.setAccessibilityLabel("Device code")
    titleField.stringValue = "\(challenge.provider.displayName) sign-in"
    codeField.stringValue = challenge.userCode
    uriField.stringValue = challenge.verificationURI
    openLinkButton.isEnabled = SignInLink.url(challenge.verificationURI, for: challenge.provider) != nil
    refreshExpiryLabel()
  }

  func present(_ challenge: DeviceChallengeState, from window: NSWindow?) {
    configure(challenge)
    if !expired { startExpiryTimer() }
    isPresented = true
    if let window, window.isVisible {
      hostWindow = window
      if panel.sheetParent !== window { window.beginSheet(panel) { _ in } }
    } else if !panel.isVisible {
      hostWindow = nil
      panel.center()
      panel.orderFront(nil)
    }
  }

  func dismiss() {
    stopExpiryTimer()
    let parent = hostWindow
    hostWindow = nil
    currentChallenge = nil
    codeField.stringValue = ""
    uriField.stringValue = ""
    expiryField.stringValue = ""
    isPresented = false
    if let parent, panel.sheetParent === parent { parent.endSheet(panel) }
    panel.orderOut(nil)
  }

  func performCopyCode() {
    guard let challenge = currentChallenge, !expired, !challenge.isExpired, !challenge.userCode.isEmpty else {
      refreshExpiryLabel()
      return
    }
    let code = challenge.userCode
    if let onCopyCode { onCopyCode(code) }
    else {
      NSPasteboard.general.clearContents()
      NSPasteboard.general.setString(code, forType: .string)
    }
  }

  @discardableResult
  func performOpenLink() -> Bool {
    guard let challenge = currentChallenge, !expired, !challenge.isExpired,
          let url = SignInLink.url(challenge.verificationURI, for: challenge.provider)
    else { return false }
    return onOpenLink(url)
  }

  func performCancel() {
    let attemptId = currentChallenge?.attemptId
    dismiss()
    if let attemptId { onCancel?(attemptId) }
  }

  private func finishExpired(_ choice: ExpiredChoice) {
    guard expired, let challenge = currentChallenge, let onExpired else { return }
    dismiss()
    onExpired(challenge, choice)
  }

  func refreshExpiryLabel(now: Date = Date()) {
    guard let challenge = currentChallenge, !expired else { return }
    expiryField.stringValue = challenge.expiryLabel(now: now)
    guard let deadline = challenge.expiresAt, deadline <= now else { return }
    stopExpiryTimer()
    expired = true
    codeField.stringValue = "Request expired"
    codeField.setAccessibilityLabel("Request expired")
    uriField.stringValue = "This Mac"
    copyButton.isHidden = onExpired == nil
    copyButton.title = "Work locally"
    openLinkButton.title = "Try again"
    openLinkButton.isEnabled = onExpired != nil
    openLinkButton.keyEquivalent = ""
  }

  private func startExpiryTimer() {
    stopExpiryTimer()
    expiryTimer = Timer.scheduledTimer(withTimeInterval: 1.0, repeats: true) { [weak self] _ in
      Task { @MainActor [weak self] in self?.refreshExpiryLabel() }
    }
  }

  private func stopExpiryTimer() {
    expiryTimer?.invalidate()
    expiryTimer = nil
  }

  func windowShouldClose(_ sender: NSWindow) -> Bool {
    performCancel()
    return false
  }

  deinit {
    expiryTimer?.invalidate()
  }
}
