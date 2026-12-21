import AppKit

// MARK: - SUB-615: Unified Model, Effort, Persistent & Speed Picker Models

struct UnifiedPendingEffortBanner: Equatable, Sendable {
  let effectiveEffort: String
  let pendingEffort: String
  let displayState: String
  let canCancel: Bool
  let canRevise: Bool

  init(effectiveEffort: String, pendingEffort: String, displayState: String, canCancel: Bool = true, canRevise: Bool = true) {
    self.effectiveEffort = effectiveEffort
    self.pendingEffort = pendingEffort
    self.displayState = displayState
    self.canCancel = canCancel
    self.canRevise = canRevise
  }

  init?(payload: Object) {
    guard let effective = payload["effective_effort"] as? String,
          let pending = payload["pending_effort"] as? String,
          let display = payload["display_state"] as? String else { return nil }
    self.effectiveEffort = effective
    self.pendingEffort = pending
    self.displayState = display
    self.canCancel = payload["can_cancel"] as? Bool ?? true
    self.canRevise = payload["can_revise"] as? Bool ?? true
  }
}

struct UnifiedModelOption: Equatable, Sendable {
  let providerID: String
  let providerLabel: String
  let modelID: String
  let displayName: String
  let costBasis: String
  let capabilitiesSummary: [String]
  let supportedEfforts: [String]
  let defaultEffort: String?
  let persistentModeAvailable: Bool
  let persistentModeDisabledReason: String?
  let supportedTiers: [String]
  let defaultTier: String?
  let isDefault: Bool
  let isCurrent: Bool
  let selectable: Bool
  let disabledReason: String?

  var canonicalKey: String { "\(providerID)/\(modelID)" }

  init?(payload: Object) {
    guard let providerID = payload["provider_id"] as? String,
          let modelID = payload["model_id"] as? String,
          let displayName = payload["display_name"] as? String else { return nil }
    self.providerID = providerID
    self.providerLabel = payload["provider_label"] as? String ?? providerID
    self.modelID = modelID
    self.displayName = displayName
    self.costBasis = payload["cost_basis"] as? String ?? "Unknown"
    let caps = payload["capabilities"] as? Object
    self.capabilitiesSummary = caps?["summary"] as? [String] ?? []
    self.supportedEfforts = payload["supported_efforts"] as? [String] ?? []
    self.defaultEffort = payload["default_effort"] as? String
    self.persistentModeAvailable = payload["persistent_mode_available"] as? Bool ?? false
    self.persistentModeDisabledReason = payload["persistent_mode_disabled_reason"] as? String
    self.supportedTiers = payload["supported_tiers"] as? [String] ?? []
    self.defaultTier = payload["default_tier"] as? String
    self.isDefault = payload["is_default"] as? Bool ?? false
    self.isCurrent = payload["is_current"] as? Bool ?? false
    self.selectable = payload["selectable"] as? Bool ?? false
    self.disabledReason = payload["disabled_reason"] as? String
  }
}

struct UnifiedModelPickerSnapshot: Equatable, Sendable {
  let role: String
  let targetLabel: String
  let catalogRevision: String?
  let catalogOrigin: String?
  let options: [UnifiedModelOption]
  let currentProviderID: String?
  let currentModelID: String?
  let currentEffort: String?
  let currentEffortDisplay: String
  let pendingEffort: UnifiedPendingEffortBanner?
  let persistentMode: Bool
  let currentTier: String?
  let usageWindows: [UsageWindowModel]
  let plusRoleTarget: String
  let permissionMode: String
  let emptyStateReason: String?

  init?(payload: Object) {
    guard let role = payload["role"] as? String else { return nil }
    self.role = role
    self.targetLabel = payload["target_label"] as? String ?? role.capitalized
    self.catalogRevision = (payload["catalog_revision"] as? String) ?? (payload["revision"] as? String)
    self.catalogOrigin = payload["catalog_origin"] as? String
    let rawOptions = payload["options"] as? [Object] ?? []
    self.options = rawOptions.compactMap(UnifiedModelOption.init(payload:))
    let current = (payload["current"] as? Object) ?? (payload["selected"] as? Object)
    self.currentProviderID = (current?["provider_id"] as? String) ?? (payload["selected_provider_id"] as? String)
    self.currentModelID = (current?["model_id"] as? String)
      ?? (payload["selected_model_id"] as? String)
      ?? (payload["current"] as? String)
    self.currentEffort = (current?["effort"] as? String) ?? (payload["selected_effort"] as? String)
    self.currentEffortDisplay = (current?["effort_display"] as? String)
      ?? (payload["effort_display"] as? String)
      ?? self.currentEffort.map(Self.formatEffortLabel)
      ?? "Standard"
    let pendingPayload = (current?["pending_effort"] as? Object) ?? (payload["pending_effort"] as? Object)
    self.pendingEffort = pendingPayload.flatMap(UnifiedPendingEffortBanner.init(payload:))
    self.persistentMode = (current?["persistent_mode"] as? Bool) ?? (payload["persistent_mode"] as? Bool) ?? false
    self.currentTier = (current?["service_tier"] as? String) ?? (payload["selected_service_tier"] as? String)
    let rawWindows = payload["usage_windows"] as? [Object] ?? []
    self.usageWindows = rawWindows.compactMap(UsageWindowModel.init(payload:))
    self.plusRoleTarget = payload["plus_role_target"] as? String ?? "core"
    self.permissionMode = payload["permission_mode"] as? String ?? "approval_required"
    self.emptyStateReason = payload["empty_state_reason"] as? String
  }

  static func formatEffortLabel(_ effort: String) -> String {
    switch effort.lowercased() {
    case "xhigh": return "XHigh"
    default: return effort.capitalized
    }
  }
}

// MARK: - SUB-616: Provider/Account-Scoped Usage, Reset Windows & Core Ring

struct UsageWindowModel: Equatable, Sendable {
  let windowID: String
  let label: String
  let durationSeconds: Int
  /// Measured remaining fraction in [0.0, 1.0]. `nil` means missing data, never `0.0`.
  let remainingFraction: Double?
  let resetAt: Date?
  let resetLabel: String

  var usedFraction: Double? {
    guard let remainingFraction else { return nil }
    return min(1.0, max(0.0, 1.0 - remainingFraction))
  }

  var isExhausted: Bool {
    guard let remainingFraction else { return false }
    return remainingFraction <= 0.0
  }

  var remainingLabel: String {
    Self.formatRemaining(remainingFraction)
  }

  /// "37% used"; "Unavailable" when the window has no measurement.
  var usedLabel: String {
    guard let usedFraction else { return "Unavailable" }
    let pct = usedFraction * 100.0
    if pct > 0.0 && pct < 1.0 { return "<1% used" }
    return "\(Int(pct.rounded()))% used"
  }

  static func formatRemaining(_ remaining: Double?) -> String {
    guard let remaining else { return "Unavailable" }
    let pct = remaining * 100.0
    if pct > 0.0 && pct < 1.0 { return "<1% left" }
    return "\(Int(pct.rounded()))% left"
  }

  static func formatReset(_ date: Date?) -> String {
    guard let date else { return "Reset time unavailable" }
    return "Resets " + DateFormatter.localizedString(from: date, dateStyle: .medium, timeStyle: .short)
  }

  init(windowID: String, label: String, durationSeconds: Int, remainingFraction: Double?, resetAt: Date?, resetLabel: String? = nil) {
    self.windowID = windowID
    self.label = label
    self.durationSeconds = durationSeconds
    self.remainingFraction = remainingFraction.map { min(1.0, max(0.0, $0)) }
    self.resetAt = resetAt
    self.resetLabel = resetLabel ?? Self.formatReset(resetAt)
  }

  init?(payload: Object) {
    guard let windowID = payload["window_id"] as? String,
          let label = payload["label"] as? String,
          let duration = payload["duration_seconds"] as? Int,
          duration > 0 else { return nil }
    let remaining: Double? = (payload["remaining_fraction"] as? NSNumber)
      .flatMap { payload["remaining_fraction"] is Bool ? nil : min(1.0, max(0.0, $0.doubleValue)) }
    let resetDate = (payload["reset_at"] as? String).flatMap(Self.parseISO8601)
    self.init(windowID: windowID, label: label, durationSeconds: duration, remainingFraction: remaining,
              resetAt: resetDate, resetLabel: payload["reset_label"] as? String)
  }

  static func parseISO8601(_ raw: String) -> Date? {
    let fmt = ISO8601DateFormatter()
    fmt.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
    if let parsed = fmt.date(from: raw) { return parsed }
    fmt.formatOptions = [.withInternetDateTime]
    return fmt.date(from: raw)
  }
}

struct SynthAllowanceModel: Equatable, Sendable {
  let plan: String?
  let includedLimitMicros: Int64?
  let includedUsedMicros: Int64?
  let includedRemainingMicros: Int64?
  let purchasedCreditsMicros: Int64?
  let autoReloadEnabled: Bool?
  let resetAt: Date?
  let priceUnitLabel: String?

  var remainingFraction: Double? {
    guard let limit = includedLimitMicros, limit > 0,
          let remaining = includedRemainingMicros else { return nil }
    return min(1.0, max(0.0, Double(remaining) / Double(limit)))
  }

  static func formatMicrosUSD(_ micros: Int64?) -> String {
    guard let micros else { return "Unavailable" }
    let dollars = Double(micros) / 1_000_000.0
    return String(format: "$%.2f", dollars)
  }

  private static func strictInt64(_ raw: Any?) -> Int64? {
    guard let num = raw as? NSNumber, !(raw is Bool) else { return nil }
    return num.int64Value
  }

  init?(payload: Object) {
    self.plan = payload["plan"] as? String
    self.includedLimitMicros = Self.strictInt64(payload["included_limit_micros"])
    self.includedUsedMicros = Self.strictInt64(payload["included_used_micros"])
    self.includedRemainingMicros = Self.strictInt64(payload["included_remaining_micros"])
    self.purchasedCreditsMicros = Self.strictInt64(payload["purchased_credits_micros"])
    self.autoReloadEnabled = payload["auto_reload_enabled"] as? Bool
    self.resetAt = (payload["reset_at"] as? String).flatMap(UsageWindowModel.parseISO8601)
    if let pu = payload["price_units"] as? Object, let unit = pu["unit"] as? String {
      var parts = [String]()
      if let inM = Self.strictInt64(pu["input_micros_per_unit"]) {
        parts.append("in " + Self.formatMicrosUSD(inM))
      }
      if let outM = Self.strictInt64(pu["output_micros_per_unit"]) {
        parts.append("out " + Self.formatMicrosUSD(outM))
      }
      self.priceUnitLabel = parts.isEmpty ? nil : parts.joined(separator: " ") + " " + unit.replacingOccurrences(of: "per_", with: "/")
    } else {
      self.priceUnitLabel = nil
    }
  }
}

struct AccountRateLimitSnapshot: Equatable, Sendable {
  let source: String
  let sourceLabel: String
  let provider: String
  let accountID: String?
  let isActiveCore: Bool
  let state: String
  /// Measured remaining fraction in [0.0, 1.0]; `nil` distinguishes missing data from `0.0`.
  let remainingFraction: Double?
  let resetAt: Date?
  let resetLabel: String
  let windows: [UsageWindowModel]
  let synthAllowance: SynthAllowanceModel?
  let unavailableReason: String?
  let isPartial: Bool
  let reasonCode: String?

  var usedFraction: Double? {
    guard let remainingFraction else { return nil }
    return min(1.0, max(0.0, 1.0 - remainingFraction))
  }

  var remainingLabel: String {
    if state == "signed_out" { return "Signed out" }
    if state == "revoked" { return "Revoked" }
    if state == "unavailable" { return unavailableReason ?? "Usage unavailable" }
    return UsageWindowModel.formatRemaining(remainingFraction)
  }

  init?(payload: Object) {
    guard let source = payload["source"] as? String,
          let scope = payload["scope"] as? Object,
          let provider = scope["provider"] as? String else { return nil }
    self.source = source
    self.sourceLabel = payload["source_label"] as? String ?? source.capitalized
    self.provider = provider
    self.accountID = scope["account_id"] as? String
    self.isActiveCore = payload["is_active_core"] as? Bool ?? false
    self.state = payload["state"] as? String ?? "connected"
    let rawWindows = payload["windows"] as? [Object] ?? []
    let parsedWindows = rawWindows.compactMap(UsageWindowModel.init(payload:))
    self.windows = parsedWindows
    let measuredWindows = parsedWindows.filter { $0.remainingFraction != nil }
    let bindingWindow = measuredWindows.min {
      ($0.remainingFraction ?? 1.0) < ($1.remainingFraction ?? 1.0)
    }
    if let raw = payload["remaining_fraction"] as? NSNumber, !(payload["remaining_fraction"] is Bool) {
      self.remainingFraction = min(1.0, max(0.0, raw.doubleValue))
    } else {
      self.remainingFraction = bindingWindow?.remainingFraction
    }
    let parsedReset = (payload["reset_at"] as? String).flatMap(UsageWindowModel.parseISO8601)
      ?? bindingWindow?.resetAt
    self.resetAt = parsedReset
    self.resetLabel = payload["reset_label"] as? String
      ?? bindingWindow?.resetLabel
      ?? UsageWindowModel.formatReset(parsedReset)
    self.synthAllowance = (payload["synth_allowance"] as? Object).flatMap(SynthAllowanceModel.init(payload:))
    self.unavailableReason = payload["unavailable_reason"] as? String
    self.isPartial = payload["partial"] as? Bool ?? false
    self.reasonCode = payload["reason"] as? String
  }
}

struct CoreUsageRingModel: Equatable, Sendable {
  let activeCoreProvider: String
  let activeCoreAccountID: String?
  let ringState: String
  /// Used fraction strictly from the active Core subscription; `nil` when missing or signed out.
  let usedFraction: Double?
  let remainingFraction: Double?
  let resetLabel: String
  let connectedSubscriptions: [AccountRateLimitSnapshot]

  /// Strictly isolates the Core sidebar ring to the active Core subscription only.
  init(
    activeCoreProvider: String,
    activeCoreAccountID: String?,
    connectedSubscriptions: [AccountRateLimitSnapshot]
  ) {
    self.activeCoreProvider = activeCoreProvider
    self.activeCoreAccountID = activeCoreAccountID
    self.connectedSubscriptions = connectedSubscriptions
    // Prefer the exact account; a snapshot without an account id still names the Core provider.
    let active = connectedSubscriptions.filter(\.isActiveCore)
    let core = active.first { $0.provider == activeCoreProvider && $0.accountID == activeCoreAccountID }
      ?? active.first { $0.provider == activeCoreProvider && ($0.accountID == nil || activeCoreAccountID == nil) }
      ?? (active.count == 1 ? active.first : nil)
    if let core {
      self.remainingFraction = core.state == "signed_out" || core.state == "unavailable"
        ? nil
        : core.remainingFraction
      self.usedFraction = self.remainingFraction.map { min(1.0, max(0.0, 1.0 - $0)) }
      if core.state == "signed_out" {
        self.ringState = "signed_out"
      } else if let rem = self.remainingFraction {
        self.ringState = rem <= 0.0 ? "exhausted" : "measured"
      } else {
        self.ringState = "unavailable"
      }
      self.resetLabel = core.resetLabel
    } else {
      self.remainingFraction = nil
      self.usedFraction = nil
      self.ringState = "unavailable"
      self.resetLabel = "Reset time unavailable"
    }
  }

  init?(desktopPayload: Object) {
    guard let scope = desktopPayload["active_core_scope"] as? Object,
          let provider = scope["provider"] as? String else { return nil }
    let accountID = scope["account_id"] as? String
    let rawSubs = desktopPayload["connected_subscriptions"] as? [Object] ?? []
    let subs = rawSubs.compactMap(AccountRateLimitSnapshot.init(payload:))
    self.init(
      activeCoreProvider: provider,
      activeCoreAccountID: accountID,
      connectedSubscriptions: subs
    )
  }

  @MainActor
  func renderRingImage() -> NSImage {
    let fraction = usedFraction
    let image = NSImage(size: NSSize(width: 24, height: 24), flipped: false) { _ in
      let track = NSBezierPath(ovalIn: NSRect(x: 2, y: 2, width: 20, height: 20))
      track.lineWidth = 2
      NSColor.black.withAlphaComponent(0.23).setStroke()
      track.stroke()
      NSColor.black.setStroke()
      if let fraction, fraction > 0 {
        let arc = NSBezierPath()
        arc.appendArc(
          withCenter: NSPoint(x: 12, y: 12),
          radius: 10,
          startAngle: 90,
          endAngle: 90 - 360 * fraction,
          clockwise: true
        )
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

// MARK: - SUB-616: Hover-Preview / Click-Pin / Click-Dismiss Popover State Machine

enum UsagePopoverState: String, Equatable, Sendable {
  case closed
  case hoverPreview
  case pinned
}

@MainActor
final class UsagePopoverController {
  private(set) var state: UsagePopoverState = .closed
  private(set) var instanceID: Int = 0
  private(set) var model: CoreUsageRingModel?

  var isOpen: Bool { state != .closed }
  var isPinned: Bool { state == .pinned }

  func onHoverEnter(model: CoreUsageRingModel) {
    self.model = model
    if state == .closed {
      instanceID += 1
      state = .hoverPreview
    }
  }

  func onHoverExit() {
    if state == .hoverPreview {
      state = .closed
    }
  }

  func onClick(model: CoreUsageRingModel) {
    if state == .pinned {
      state = .closed
      return
    }
    self.model = model
    if state == .closed {
      instanceID += 1
    }
    // Transitioning hoverPreview -> pinned retains the exact same instanceID.
    state = .pinned
  }

  func onEscape() { state = .closed }
  func onClickOutside() { state = .closed }
  func onAppResign() { state = .closed }

  func refreshIfOpen(model: CoreUsageRingModel) {
    guard isOpen else { return }
    self.model = model
  }
}

// MARK: - SUB-615: Native AppKit Model Picker Popover View Controller

@MainActor
final class ModelPickerPopoverViewController: NSViewController {
  var onSelectModel: ((String, String, String?, Bool, String?) -> Void)?
  var onCancelPendingEffort: (() -> Void)?
  var onRevisePendingEffort: ((String) -> Void)?
  var onDismiss: (() -> Void)?

  private(set) var snapshot: UnifiedModelPickerSnapshot?
  private(set) var highlightedCanonicalKey: String?
  private(set) var previewEffort: String?
  private(set) var previewPersistent: Bool = false
  private(set) var previewTier: String?
  private(set) var effortControl: NSSegmentedControl?
  private(set) var speedControl: NSSegmentedControl?
  private(set) var persistentCheckbox: NSButton?
  private(set) var pendingCancelButton: NSButton?
  private(set) var pendingReviseButton: NSButton?
  private(set) var reviseEffortButtons: [NSButton] = []
  private(set) var isRevisingPending: Bool = false
  private var userSelectedEffort: Bool = false

  private let stack = NSStackView()

  override func loadView() {
    let container = NSView(frame: NSRect(x: 0, y: 0, width: 320, height: 240))
    stack.orientation = .vertical
    stack.alignment = .leading
    stack.spacing = 6
    stack.translatesAutoresizingMaskIntoConstraints = false
    container.addSubview(stack)
    NSLayoutConstraint.activate([
      stack.topAnchor.constraint(equalTo: container.topAnchor, constant: 12),
      stack.leadingAnchor.constraint(equalTo: container.leadingAnchor, constant: 12),
      stack.trailingAnchor.constraint(equalTo: container.trailingAnchor, constant: -12),
      stack.bottomAnchor.constraint(equalTo: container.bottomAnchor, constant: -12),
    ])
    self.view = container
  }

  private var highlightedOption: UnifiedModelOption? {
    snapshot?.options.first(where: { $0.canonicalKey == highlightedCanonicalKey })
  }

  /// Live-refresh snapshot while preserving the currently highlighted model ID.
  func update(snapshot: UnifiedModelPickerSnapshot) {
    let previousPending = self.snapshot?.pendingEffort
    self.snapshot = snapshot
    if let existingKey = highlightedCanonicalKey,
       let existing = snapshot.options.first(where: { $0.canonicalKey == existingKey }) {
      if existing.isCurrent {
        previewPersistent = snapshot.persistentMode
        if !userSelectedEffort || previousPending != snapshot.pendingEffort {
          previewEffort = snapshot.persistentMode ? nil : (snapshot.currentEffort ?? existing.defaultEffort)
          userSelectedEffort = false
        }
        previewTier = snapshot.currentTier ?? existing.defaultTier
      }
    } else if let current = snapshot.options.first(where: { $0.isCurrent }) ?? snapshot.options.first {
      highlightedCanonicalKey = current.canonicalKey
      previewPersistent = current.isCurrent ? snapshot.persistentMode : false
      previewEffort = previewPersistent ? nil : ((current.isCurrent ? snapshot.currentEffort : nil) ?? current.defaultEffort)
      previewTier = (current.isCurrent ? snapshot.currentTier : nil) ?? current.defaultTier
      userSelectedEffort = false
      isRevisingPending = false
    } else {
      highlightedCanonicalKey = nil; previewPersistent = false; previewEffort = nil; previewTier = nil
      userSelectedEffort = false; isRevisingPending = false
    }
    if snapshot.pendingEffort == nil { isRevisingPending = false }
    rebuildUI()
  }

  private func rebuildUI() {
    stack.arrangedSubviews.forEach { stack.removeArrangedSubview($0); $0.removeFromSuperview() }
    effortControl = nil; speedControl = nil; persistentCheckbox = nil
    pendingCancelButton = nil; pendingReviseButton = nil; reviseEffortButtons = []
    guard let snapshot else { return }

    let headerText = snapshot.catalogOrigin.map { "\(snapshot.targetLabel) · \($0)" } ?? snapshot.targetLabel
    stack.addArrangedSubview(makeLabel(headerText, size: 12, weight: .semibold, color: WorkspaceType.body))

    let activeOpt = highlightedOption
    if let pending = snapshot.pendingEffort {
      let row = NSStackView(); row.orientation = .horizontal; row.spacing = 6
      row.addArrangedSubview(makeLabel(pending.displayState, size: 11, weight: .medium, color: WorkspaceType.body))
      if pending.canCancel {
        let btn = NSButton(title: "Cancel", target: self, action: #selector(handleCancelPending))
        btn.bezelStyle = .inline; btn.setAccessibilityLabel("Cancel pending effort"); pendingCancelButton = btn; row.addArrangedSubview(btn)
      }
      if pending.canRevise {
        let btn = NSButton(title: "Revise", target: self, action: #selector(handleRevisePending))
        btn.bezelStyle = .inline; btn.setAccessibilityLabel("Revise pending effort"); pendingReviseButton = btn; row.addArrangedSubview(btn)
      }
      stack.addArrangedSubview(row)
      if isRevisingPending, let activeOpt, !activeOpt.supportedEfforts.isEmpty {
        let targetRow = NSStackView(); targetRow.orientation = .horizontal; targetRow.spacing = 4
        targetRow.addArrangedSubview(makeLabel("Target", size: 10, weight: .medium, color: WorkspaceType.muted))
        for (idx, effort) in activeOpt.supportedEfforts.enumerated() {
          let label = UnifiedModelPickerSnapshot.formatEffortLabel(effort)
          let chip = NSButton(title: label, target: self, action: #selector(handleReviseTargetClicked(_:)))
          chip.tag = idx; chip.bezelStyle = .inline; chip.setAccessibilityLabel("Revise effort · \(label)")
          chip.state = (effort == pending.pendingEffort) ? .on : .off
          reviseEffortButtons.append(chip); targetRow.addArrangedSubview(chip)
        }
        stack.addArrangedSubview(targetRow)
      }
    }

    if snapshot.options.isEmpty {
      stack.addArrangedSubview(makeLabel(snapshot.emptyStateReason ?? "No models available", size: 11, weight: .regular, color: WorkspaceType.muted))
      return
    }

    for (idx, option) in snapshot.options.enumerated() {
      let title = option.displayName + (option.isCurrent ? " · Active" : "")
      let button = NSButton(title: title, target: self, action: #selector(handleModelClicked(_:)))
      button.tag = idx; button.bezelStyle = .recessed; button.isEnabled = option.selectable
      button.setAccessibilityLabel(title); button.setAccessibilityValue(option.isCurrent ? "Selected" : "")
      stack.addArrangedSubview(button)
      var meta = [option.providerLabel, option.costBasis]
      if !option.capabilitiesSummary.isEmpty { meta.append(option.capabilitiesSummary.joined(separator: " · ")) }
      if !option.selectable, let reason = option.disabledReason { meta.append(reason) }
      stack.addArrangedSubview(makeLabel(meta.joined(separator: " · "), size: 10, weight: .regular, color: WorkspaceType.muted))
    }

    if let activeOpt {
      if !activeOpt.supportedEfforts.isEmpty {
        let selectedIdx = previewPersistent ? nil : (previewEffort ?? activeOpt.defaultEffort).flatMap { activeOpt.supportedEfforts.firstIndex(of: $0) }
        let (row, ctrl) = makeSegmentedRow(
          "Effort", labels: activeOpt.supportedEfforts.map(UnifiedModelPickerSnapshot.formatEffortLabel),
          selectedIndex: selectedIdx, enabled: activeOpt.selectable && !previewPersistent, action: #selector(handleEffortChanged(_:))
        )
        effortControl = ctrl; stack.addArrangedSubview(row)
      }
      if activeOpt.persistentModeAvailable {
        let toggle = NSButton(checkboxWithTitle: "Persistent", target: self, action: #selector(handleTogglePersistent(_:)))
        toggle.state = previewPersistent ? .on : .off; toggle.setAccessibilityLabel("Persistent mode")
        persistentCheckbox = toggle; stack.addArrangedSubview(toggle)
      } else if activeOpt.modelID == "gpt-6.3-astra", let reason = activeOpt.persistentModeDisabledReason {
        stack.addArrangedSubview(makeLabel("Persistent · \(reason)", size: 10, weight: .regular, color: WorkspaceType.muted))
      }
      if !activeOpt.supportedTiers.isEmpty {
        let selectedIdx = (previewTier ?? activeOpt.defaultTier).flatMap { activeOpt.supportedTiers.firstIndex(of: $0) }
        let (row, ctrl) = makeSegmentedRow(
          "Speed", labels: activeOpt.supportedTiers.map { $0.capitalized },
          selectedIndex: selectedIdx, enabled: activeOpt.selectable, action: #selector(handleSpeedChanged(_:))
        )
        speedControl = ctrl; stack.addArrangedSubview(row)
      }
    }

    for window in snapshot.usageWindows {
      stack.addArrangedSubview(makeLabel("\(window.label) · \(window.remainingLabel)", size: 10, weight: .regular, color: WorkspaceType.muted))
    }
  }

  private func makeSegmentedRow(_ title: String, labels: [String], selectedIndex: Int?, enabled: Bool, action: Selector) -> (NSStackView, NSSegmentedControl) {
    let row = NSStackView(); row.orientation = .horizontal; row.spacing = 6
    row.addArrangedSubview(makeLabel(title, size: 11, weight: .medium, color: WorkspaceType.body))
    let ctrl = NSSegmentedControl(labels: labels, trackingMode: .selectOne, target: self, action: action)
    ctrl.controlSize = .small; ctrl.isEnabled = enabled; ctrl.setAccessibilityLabel(title)
    if let selectedIndex { ctrl.selectedSegment = selectedIndex }
    row.addArrangedSubview(ctrl)
    return (row, ctrl)
  }

  @objc private func handleModelClicked(_ sender: NSButton) {
    guard let snapshot, sender.tag >= 0, sender.tag < snapshot.options.count else { return }
    let opt = snapshot.options[sender.tag]
    guard opt.selectable else { return }
    highlightedCanonicalKey = opt.canonicalKey
    let persistent = opt.persistentModeAvailable ? previewPersistent : false
    let eff: String? = persistent ? nil : (previewEffort.flatMap { opt.supportedEfforts.contains($0) ? $0 : nil } ?? opt.defaultEffort)
    let tier = (previewTier.flatMap { opt.supportedTiers.contains($0) ? $0 : nil }) ?? opt.defaultTier
    previewPersistent = persistent; previewEffort = eff; previewTier = tier
    userSelectedEffort = false; isRevisingPending = false
    onSelectModel?(opt.providerID, opt.modelID, eff, persistent, tier)
  }

  @objc private func handleEffortChanged(_ sender: NSSegmentedControl) {
    guard let snapshot, let opt = highlightedOption,
          sender.selectedSegment >= 0, sender.selectedSegment < opt.supportedEfforts.count else { return }
    let chosen = opt.supportedEfforts[sender.selectedSegment]
    previewPersistent = false; previewEffort = chosen; userSelectedEffort = true
    if snapshot.pendingEffort != nil {
      if isRevisingPending {
        isRevisingPending = false; userSelectedEffort = false
        onRevisePendingEffort?(chosen)
      }
      return
    }
    if opt.isCurrent && opt.selectable {
      userSelectedEffort = false
      onSelectModel?(opt.providerID, opt.modelID, chosen, false, previewTier ?? opt.defaultTier)
    }
  }

  @objc private func handleSpeedChanged(_ sender: NSSegmentedControl) {
    guard let opt = highlightedOption, sender.selectedSegment >= 0, sender.selectedSegment < opt.supportedTiers.count else { return }
    let chosen = opt.supportedTiers[sender.selectedSegment]
    previewTier = chosen
    if opt.isCurrent && opt.selectable {
      onSelectModel?(opt.providerID, opt.modelID, previewPersistent ? nil : (previewEffort ?? opt.defaultEffort), previewPersistent, chosen)
    }
  }

  @objc private func handleTogglePersistent(_ sender: NSButton) {
    previewPersistent = (sender.state == .on)
    if previewPersistent { previewEffort = nil; userSelectedEffort = false; effortControl?.selectedSegment = -1 }
    effortControl?.isEnabled = !previewPersistent
    guard let opt = highlightedOption, opt.isCurrent && opt.selectable else { return }
    onSelectModel?(opt.providerID, opt.modelID, previewPersistent ? nil : (previewEffort ?? opt.defaultEffort), previewPersistent, previewTier ?? opt.defaultTier)
  }

  @objc private func handleCancelPending() {
    isRevisingPending = false; userSelectedEffort = false
    onCancelPendingEffort?()
  }

  @objc private func handleRevisePending() {
    guard snapshot?.pendingEffort != nil, let opt = highlightedOption, !opt.supportedEfforts.isEmpty else { return }
    if userSelectedEffort, let chosen = previewEffort, opt.supportedEfforts.contains(chosen) {
      userSelectedEffort = false; isRevisingPending = false
      onRevisePendingEffort?(chosen)
      return
    }
    isRevisingPending.toggle()
    rebuildUI()
  }

  @objc private func handleReviseTargetClicked(_ sender: NSButton) {
    guard let opt = highlightedOption, sender.tag >= 0, sender.tag < opt.supportedEfforts.count else { return }
    let chosen = opt.supportedEfforts[sender.tag]
    previewEffort = chosen; userSelectedEffort = false; isRevisingPending = false
    onRevisePendingEffort?(chosen)
  }

  override func cancelOperation(_ sender: Any?) {
    onDismiss?()
  }

  private func makeLabel(_ text: String, size: CGFloat, weight: NSFont.Weight, color: NSColor) -> NSTextField {
    let field = NSTextField(labelWithString: text)
    field.font = .systemFont(ofSize: size, weight: weight)
    field.textColor = color
    field.lineBreakMode = .byTruncatingTail
    return field
  }
}

// MARK: - SUB-616: Native AppKit Usage Summary Popover View Controller

@MainActor
final class UsageSummaryPopoverViewController: NSViewController {
  private let stack = NSStackView()

  override func loadView() {
    let container = NSView(frame: NSRect(x: 0, y: 0, width: 280, height: 140))
    stack.orientation = .vertical
    stack.alignment = .leading
    stack.spacing = 6
    stack.translatesAutoresizingMaskIntoConstraints = false
    container.addSubview(stack)
    NSLayoutConstraint.activate([
      stack.topAnchor.constraint(equalTo: container.topAnchor, constant: 12),
      stack.leadingAnchor.constraint(equalTo: container.leadingAnchor, constant: 12),
      stack.trailingAnchor.constraint(equalTo: container.trailingAnchor, constant: -12),
      stack.bottomAnchor.constraint(equalTo: container.bottomAnchor, constant: -12),
    ])
    self.view = container
  }

  func update(model: CoreUsageRingModel) {
    stack.arrangedSubviews.forEach {
      stack.removeArrangedSubview($0)
      $0.removeFromSuperview()
    }
    if model.connectedSubscriptions.isEmpty {
      stack.addArrangedSubview(makeLabel("Usage unavailable", size: 11, weight: .regular, color: WorkspaceType.muted))
      return
    }
    for sub in model.connectedSubscriptions {
      let badge = sub.isActiveCore ? " · Core" : ""
      let heading = "\(sub.sourceLabel)\(badge) · \(sub.remainingLabel)"
      stack.addArrangedSubview(makeLabel(heading, size: 12, weight: sub.isActiveCore ? .semibold : .medium, color: WorkspaceType.body))
      if sub.state == "connected" || sub.state == "exhausted" {
        let measuredWindows = sub.windows.filter { $0.remainingFraction != nil }
        for window in measuredWindows {
          let line = "\(window.label) · \(window.usedLabel) · \(window.resetLabel)"
          stack.addArrangedSubview(makeLabel(line, size: 11, weight: .regular, color: WorkspaceType.muted))
        }
        if let synth = sub.synthAllowance {
          var parts = [String]()
          if let plan = synth.plan { parts.append(plan) }
          if let rem = synth.includedRemainingMicros, let limit = synth.includedLimitMicros {
            parts.append("\(SynthAllowanceModel.formatMicrosUSD(rem)) / \(SynthAllowanceModel.formatMicrosUSD(limit))")
          }
          if let price = synth.priceUnitLabel { parts.append(price) }
          if !parts.isEmpty {
            stack.addArrangedSubview(makeLabel(parts.joined(separator: " · "), size: 11, weight: .regular, color: WorkspaceType.muted))
          }
        }
        if sub.windows.isEmpty && sub.resetAt != nil {
          stack.addArrangedSubview(makeLabel(sub.resetLabel, size: 10, weight: .regular, color: WorkspaceType.muted))
        }
      }
    }
  }

  private func makeLabel(_ text: String, size: CGFloat, weight: NSFont.Weight, color: NSColor) -> NSTextField {
    let field = NSTextField(labelWithString: text)
    field.font = .systemFont(ofSize: size, weight: weight)
    field.textColor = color
    field.lineBreakMode = .byTruncatingTail
    return field
  }
}
