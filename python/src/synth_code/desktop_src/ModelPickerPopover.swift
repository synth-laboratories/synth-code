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
  let catalogSource: String?

  var canonicalKey: String { "\(providerID)/\(modelID)" }
  /// The runtime's own name, in the words the message box uses.
  var title: String { WorkspaceType.modelName(displayName == modelID ? modelID : displayName) }

  init?(payload: Object) {
    guard let providerID = payload["provider_id"] as? String,
          let modelID = payload["model_id"] as? String,
          let displayName = payload["display_name"] as? String else { return nil }
    self.providerID = providerID
    self.providerLabel = payload["provider_label"] as? String ?? providerID
    self.modelID = modelID
    self.displayName = displayName
    self.costBasis = payload["cost_basis"] as? String ?? ""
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
    self.catalogSource = payload["catalog_source"] as? String
  }
}

/// What the button of the message box stands for. The bridge decides it.
enum ModelButton: String, Sendable {
  case model, chooseModel = "choose_model", signIn = "sign_in"
  /// The model of a connected account, which Core moves to with the next message.
  case standIn = "stand_in"

  /// The words in place of a model's name.
  var words: String? {
    switch self {
    case .model, .standIn: nil
    case .chooseModel: "Choose model"
    case .signIn: "Sign in"
    }
  }
  var namesModel: Bool { words == nil }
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
  let signIn: [ModelSignIn]
  let keyAccounts: [KeyAccount]
  let onDevice: Bool?
  let button: ModelButton

  init?(payload: Object) {
    guard let role = payload["role"] as? String,
          let button = (payload["button"] as? String).map(ModelButton.init(rawValue:)) ?? .model else { return nil }
    (self.role, self.button) = (role, button)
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
    var accounts = (payload["sign_in"] as? [Object] ?? []).compactMap(ModelSignIn.init(payload:))
    let device = payload["on_device"] as? Object
    self.onDevice = device?["on"] as? Bool
    if onDevice == false, let models = device?["models"] as? [String], !models.isEmpty {
      accounts.append(ModelSignIn(localModels: models))
    }
    self.signIn = accounts
    self.keyAccounts = KeyAccount.list(payload["key_accounts"])
  }

  static func formatEffortLabel(_ effort: String) -> String {
    switch effort.lowercased() {
    case "xhigh": return "XHigh"
    default: return effort.capitalized
    }
  }
}

/// A setting that is chosen before the thread is there: it starts the thread, then opens or is sent.
enum ThreadSetting {
  case open(String), pick(Object)
  /// A pin starts a thread without sending a prompt. A different draft vetoes it.
  case goal(words: String, draft: String)
}

/// An account whose models Core can use after a sign-in.
struct ModelSignIn: Equatable, Sendable {
  let kind: AccountKind
  let label: String
  let models: [String]
  /// What this Mac lacks for the sign-in, such as "Codex not installed".
  let missing: String?

  init(localModels: [String]) {
    kind = .onDevice
    label = "On-device"
    models = localModels.map {
      $0.replacingOccurrences(of: "Inkling-2-Mini-", with: "Inkling 2 Mini · ")
    }
    missing = nil
  }

  init?(payload: Object) {
    guard let raw = payload["provider"] as? String, let label = payload["label"] as? String else { return nil }
    if payload["connection"] as? String == "api_key" {
      kind = .key(raw)
    } else {
      guard let provider = AuthProviderKind(rawValue: raw) else { return nil }
      kind = .signIn(provider)
    }
    (self.label, models) = (label, payload["models"] as? [String] ?? [])
    missing = payload["missing"] as? String
  }
}

// MARK: - SUB-616: One usage window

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

  /// "37% used"; "Not reported" when the window has no measurement.
  var usedLabel: String {
    guard let usedFraction else { return "Not reported" }
    let pct = usedFraction * 100.0
    if pct > 0.0 && pct < 1.0 { return "<1% used" }
    return "\(Int(pct.rounded()))% used"
  }

  static func formatRemaining(_ remaining: Double?) -> String {
    guard let remaining else { return "Not reported" }
    let pct = remaining * 100.0
    if pct > 0.0 && pct < 1.0 { return "<1% left" }
    return "\(Int(pct.rounded()))% left"
  }

  static func formatReset(_ date: Date?) -> String {
    guard let date else { return "Reset time not reported" }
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

// MARK: - SUB-615: Native AppKit Model Picker Popover View Controller

@MainActor
final class ModelPickerPopoverViewController: NSViewController {
  var onSelectModel: ((String, String, String?, Bool, String?) -> Void)?
  var onSignIn: ((AccountKind) -> Void)?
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
  private(set) var signInButtons: [NSButton] = []
  private(set) var isRevisingPending: Bool = false
  private var userSelectedEffort: Bool = false

  private let stack = NSStackView()
  static let width: CGFloat = 340

  override func loadView() {
    let container = NSView(frame: NSRect(x: 0, y: 0, width: Self.width, height: 240))
    // Six effort levels need more room than three.
    container.widthAnchor.constraint(greaterThanOrEqualToConstant: Self.width).isActive = true
    stack.orientation = .vertical
    stack.alignment = .leading
    stack.spacing = 8
    stack.translatesAutoresizingMaskIntoConstraints = false
    container.addSubview(stack)
    NSLayoutConstraint.activate([
      stack.topAnchor.constraint(equalTo: container.topAnchor, constant: 16),
      stack.leadingAnchor.constraint(equalTo: container.leadingAnchor, constant: 16),
      stack.trailingAnchor.constraint(equalTo: container.trailingAnchor, constant: -16),
      stack.bottomAnchor.constraint(lessThanOrEqualTo: container.bottomAnchor, constant: -16),
    ])
    self.view = container
  }

  private var highlightedOption: UnifiedModelOption? {
    snapshot?.options.first(where: { $0.canonicalKey == highlightedCanonicalKey })
  }

  /// Drop the previous thread's pending edits along with its account and model identities.
  func reset() {
    snapshot = nil
    highlightedCanonicalKey = nil
    previewEffort = nil
    previewPersistent = false
    previewTier = nil
    userSelectedEffort = false
    isRevisingPending = false
    if isViewLoaded { fill() }
  }

  /// Live-refresh snapshot while preserving the currently highlighted model ID.
  func update(snapshot: UnifiedModelPickerSnapshot) {
    if let previous = self.snapshot {
      let previousModel = previous.options.first(where: { $0.isCurrent })?.canonicalKey
      let nextModel = snapshot.options.first(where: { $0.isCurrent })?.canonicalKey
      if previousModel != nextModel { highlightedCanonicalKey = nil }
      else if previous == snapshot && highlightedCanonicalKey == nextModel && !userSelectedEffort { return }
    }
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
    } else if let current = snapshot.options.first(where: { $0.isCurrent }) ?? (snapshot.button.namesModel ? snapshot.options.first : nil) {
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

  /// A long catalog scrolls independently. The active model's settings remain in reach.
  private func rebuildUI() {
    fill()
    view.layoutSubtreeIfNeeded()
    // The list alone: the view still has the height of the list before.
    preferredContentSize = NSSize(width: max(Self.width, view.fittingSize.width), height: ceil(stack.fittingSize.height) + 32)
    view.setFrameSize(preferredContentSize)
  }

  private func fill() {
    stack.arrangedSubviews.forEach { stack.removeArrangedSubview($0); $0.removeFromSuperview() }
    effortControl = nil; speedControl = nil; persistentCheckbox = nil
    pendingCancelButton = nil; pendingReviseButton = nil; reviseEffortButtons = []; signInButtons = []
    guard let snapshot else { return }

    let heading = makeLabel(snapshot.role == "core" ? "Model" : snapshot.targetLabel, size: 13, weight: .semibold, color: WorkspaceType.body)
    heading.toolTip = snapshot.catalogOrigin
    stack.addArrangedSubview(heading)
    if snapshot.options.isEmpty && snapshot.signIn.isEmpty {
      stack.addArrangedSubview(makeLabel(snapshot.emptyStateReason ?? "No models available", size: 12, weight: .regular, color: WorkspaceType.muted))
    }
    let providers = snapshot.options.map(\.providerLabel).reduce(into: [String]()) { if !$0.contains($1) { $0.append($1) } }
    let named = providers.count + snapshot.signIn.count > 1
    let longList = snapshot.options.count + snapshot.signIn.count > 6
    let choices = longList ? NSStackView() : stack
    if longList {
      choices.orientation = .vertical
      choices.alignment = .leading
      choices.spacing = stack.spacing
    }
    var current: NSButton?
    for provider in providers {
      let models = NSStackView()
      models.orientation = .vertical; models.alignment = .leading; models.spacing = 2
      let source = snapshot.options.first { $0.providerLabel == provider }?.catalogSource
      let stale = source?.contains(" · ") == true
      if named || stale {
        let title = makeLabel(provider, size: 11, weight: .medium, color: WorkspaceType.muted)
        title.toolTip = source
        models.addArrangedSubview(title)
        if stale, let source {
          let status = makeLabel(source, size: 11, weight: .regular, color: WorkspaceType.muted)
          status.lineBreakMode = .byTruncatingTail
          status.toolTip = source
          status.widthAnchor.constraint(lessThanOrEqualToConstant: Self.width - 46).isActive = true
          models.addArrangedSubview(status)
        }
      }
      for (idx, option) in snapshot.options.enumerated() where option.providerLabel == provider {
        let choice = ModelChoice(option, named: named, target: self, action: #selector(handleModelClicked(_:)))
        choice.tag = idx
        if option.isCurrent { current = choice }
        models.addArrangedSubview(choice)
        choice.widthAnchor.constraint(equalTo: models.widthAnchor).isActive = true
      }
      addFull(models, in: choices)
    }
    for account in snapshot.signIn {
      let row = AccountRow(account) { [weak self] in self?.onSignIn?($0) }
      signInButtons.append(row.button)
      let rule = NSBox()
      rule.boxType = .separator
      addFull(rule, in: choices)
      addFull(row, in: choices)
    }
    if longList {
      let scroller = NSScrollView()
      scroller.drawsBackground = false
      scroller.hasVerticalScroller = true
      scroller.autohidesScrollers = true
      scroller.setAccessibilityIdentifier("models.list")
      let height: CGFloat = 268
      scroller.frame.size = NSSize(width: Self.width - 32, height: height)
      scroller.heightAnchor.constraint(equalToConstant: height).isActive = true
      choices.autoresizingMask = [.width]
      choices.frame = NSRect(x: 0, y: 0, width: scroller.contentSize.width, height: ceil(choices.fittingSize.height))
      scroller.documentView = choices
      addFull(scroller)
      choices.layoutSubtreeIfNeeded()
      let top = choices.isFlipped ? 0 : max(0, choices.frame.height - height)
      scroller.contentView.scroll(to: NSPoint(x: 0, y: top))
      if let current { current.scrollToVisible(current.bounds.insetBy(dx: 0, dy: -16)) }
      scroller.reflectScrolledClipView(scroller.contentView)
    }
    if let activeOpt = highlightedOption { addControls(activeOpt, snapshot) }
    if !snapshot.usageWindows.isEmpty {
      addRule()
      for window in snapshot.usageWindows { addFull(FactGrid.row(window.label, window.remainingLabel)) }
    }
  }

  private func addFull(_ row: NSView, in parent: NSStackView? = nil) {
    let group = parent ?? stack
    group.addArrangedSubview(row)
    row.widthAnchor.constraint(equalTo: group.widthAnchor).isActive = true
  }

  private func addRule() {
    let rule = NSBox(); rule.boxType = .separator
    addFull(rule)
  }

  private func addControls(_ option: UnifiedModelOption, _ snapshot: UnifiedModelPickerSnapshot) {
    guard !option.supportedEfforts.isEmpty || !option.supportedTiers.isEmpty || option.persistentModeAvailable
            || snapshot.pendingEffort != nil else { return }
    addRule()
    if !option.supportedEfforts.isEmpty {
      let selected = previewPersistent ? nil : (previewEffort ?? option.defaultEffort).flatMap { option.supportedEfforts.firstIndex(of: $0) }
      effortControl = addSegments("Effort", labels: option.supportedEfforts.map(UnifiedModelPickerSnapshot.formatEffortLabel),
                                  selectedIndex: selected, isOpen: option.selectable, action: #selector(handleEffortChanged(_:)))
    }
    if let pending = snapshot.pendingEffort { addPending(pending, option) }
    if option.persistentModeAvailable {
      let toggle = AccentButton(checkboxWithTitle: "Persistent", target: self, action: #selector(handleTogglePersistent(_:)))
      toggle.state = previewPersistent ? .on : .off; toggle.setAccessibilityLabel("Persistent mode")
      persistentCheckbox = toggle
      addControl("", toggle)
    } else if option.modelID == "gpt-6.3-astra", let reason = option.persistentModeDisabledReason {
      addControl("Persistent", makeLabel(reason, size: 12, weight: .regular, color: WorkspaceType.muted))
    }
    if !option.supportedTiers.isEmpty {
      let selected = (previewTier ?? option.defaultTier).flatMap { option.supportedTiers.firstIndex(of: $0) }
      speedControl = addSegments("Speed", labels: option.supportedTiers.map { $0.capitalized },
                                 selectedIndex: selected, isOpen: option.selectable, action: #selector(handleSpeedChanged(_:)))
    }
  }

  /// The change that has not happened yet, under the control it belongs to.
  private func addPending(_ pending: UnifiedPendingEffortBanner, _ option: UnifiedModelOption) {
    addControl("", makeLabel(pending.displayState, size: 12, weight: .regular, color: StateTone.warn.color))
    var actions = [NSView]()
    if pending.canCancel {
      let button = NSButton(title: "Cancel", target: self, action: #selector(handleCancelPending))
      button.setAccessibilityLabel("Cancel pending effort"); pendingCancelButton = button; actions.append(button)
    }
    if pending.canRevise {
      let button = NSButton(title: "Revise", target: self, action: #selector(handleRevisePending))
      button.setAccessibilityLabel("Revise pending effort"); pendingReviseButton = button; actions.append(button)
    }
    if !actions.isEmpty { addControl("", NSStackView(views: actions)) }
    guard isRevisingPending, !option.supportedEfforts.isEmpty else { return }
    reviseEffortButtons = option.supportedEfforts.enumerated().map { idx, effort in
      let label = UnifiedModelPickerSnapshot.formatEffortLabel(effort)
      let chip = AccentButton(title: label, target: self, action: #selector(handleReviseTargetClicked(_:)))
      chip.tag = idx; chip.setButtonType(.pushOnPushOff); chip.setAccessibilityLabel("Revise effort · \(label)")
      chip.state = (effort == pending.pendingEffort) ? .on : .off
      return chip
    }
    let choices = NSStackView(views: reviseEffortButtons); choices.spacing = 4
    addControl("Change to", choices)
  }

  /// One column of names, one of controls, on one baseline.
  private func addControl(_ title: String, _ control: NSView) {
    let name = makeLabel(title, size: 13, weight: .regular, color: WorkspaceType.body)
    name.widthAnchor.constraint(equalToConstant: 68).isActive = true
    let row = NSStackView(views: [name, control]); row.alignment = .firstBaseline; row.spacing = 8
    stack.addArrangedSubview(row)
    row.widthAnchor.constraint(lessThanOrEqualTo: stack.widthAnchor).isActive = true
  }

  /// A choice. With nothing to choose its value stands in words: AppKit writes a closed choice in grey on grey.
  private func addSegments(_ title: String, labels: [String], selectedIndex: Int?, isOpen: Bool, action: Selector) -> NSSegmentedControl? {
    guard isOpen, labels.count > 1 else {
      let words = selectedIndex.map { labels[$0] } ?? labels.joined(separator: " · ")
      addControl(title, makeLabel(words, size: 13, weight: .regular, color: WorkspaceType.muted))
      return nil
    }
    let control = NSSegmentedControl(labels: labels, trackingMode: .selectOne, target: self, action: action)
    if labels.count > 5 { control.controlSize = .small }
    control.setAccessibilityLabel(title)
    if let selectedIndex { control.selectedSegment = selectedIndex }
    addControl(title, control)
    return control
  }

  @objc private func handleModelClicked(_ sender: NSButton) {
    guard let snapshot, sender.isDescendant(of: stack),
          sender.tag >= 0, sender.tag < snapshot.options.count else { return }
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
    previewEffort = chosen; userSelectedEffort = true
    if snapshot.pendingEffort != nil {
      if isRevisingPending {
        isRevisingPending = false; userSelectedEffort = false
        onRevisePendingEffort?(chosen)
      }
      return
    }
    // The client takes a fixed effort or Persistent, never both: choosing one ends the other.
    previewPersistent = false; persistentCheckbox?.state = .off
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
    if previewPersistent { previewEffort = nil; userSelectedEffort = false }
    guard let opt = highlightedOption else { return }
    let shown = previewPersistent ? nil : (previewEffort ?? opt.defaultEffort).flatMap { opt.supportedEfforts.firstIndex(of: $0) }
    effortControl?.selectedSegment = shown ?? -1
    guard opt.isCurrent && opt.selectable else { return }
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

/// One model: a check mark, its name, and what it costs. The whole row is the button.
@MainActor
private final class ModelChoice: NSButton {
  private let ground = NSColor.labelColor.withAlphaComponent(0.06)
  private var hovering = false { didSet { needsDisplay = true } }

  /// NAMED: the provider stands over the group, so the row need not repeat it.
  init(_ option: UnifiedModelOption, named: Bool, target: AnyObject, action: Selector) {
    super.init(frame: .zero)
    self.target = target; self.action = action
    title = option.title; isBordered = false; isEnabled = option.selectable
    setButtonType(.momentaryChange)
    attributedTitle = NSAttributedString(string: "")
    let payer = [option.providerLabel, option.costBasis].filter { !$0.isEmpty && !(named && $0 == option.providerLabel) }
    let price = payer.reduce(into: [String]()) { if !$0.contains($1) { $0.append($1) } }.joined(separator: " · ")
    let meta = option.selectable ? price : option.disabledReason ?? price
    setAccessibilityLabel(option.title + (option.isCurrent ? " · Active" : ""))
    setAccessibilityValue(option.isCurrent ? "Selected" : "")
    let facts = ([meta] + option.capabilitiesSummary + [option.catalogSource ?? ""]).filter { !$0.isEmpty }
    setAccessibilityHelp(facts.joined(separator: " · "))
    toolTip = ([option.title] + facts).joined(separator: "\n")
    let check = NSImageView()
    check.image = option.isCurrent ? NSImage(systemSymbolName: "checkmark", accessibilityDescription: nil)?
      .withSymbolConfiguration(.init(pointSize: 12, weight: .semibold)) : nil
    check.contentTintColor = StateTone.accent.color
    check.widthAnchor.constraint(equalToConstant: 16).isActive = true
    let name = NSTextField(labelWithString: option.title)
    name.font = .systemFont(ofSize: 13, weight: option.isCurrent ? .semibold : .regular)
    name.textColor = option.selectable ? WorkspaceType.body : WorkspaceType.muted
    let sub = NSTextField(labelWithString: meta)
    sub.font = .systemFont(ofSize: 11); sub.textColor = WorkspaceType.muted
    for field in [name, sub] {
      field.lineBreakMode = .byTruncatingTail
      field.setContentCompressionResistancePriority(.init(1), for: .horizontal)
    }
    sub.isHidden = meta.isEmpty
    let words = NSStackView(views: [name, sub]); words.orientation = .vertical; words.alignment = .leading; words.spacing = 1
    let row = NSStackView(views: [check, words]); row.spacing = 6; row.alignment = .centerY
    row.translatesAutoresizingMaskIntoConstraints = false
    addSubview(row)
    NSLayoutConstraint.activate([
      heightAnchor.constraint(equalToConstant: 40),
      row.leadingAnchor.constraint(equalTo: leadingAnchor, constant: 4),
      row.trailingAnchor.constraint(equalTo: trailingAnchor, constant: -4),
      row.centerYAnchor.constraint(equalTo: centerYAnchor),
    ])
    addTrackingArea(NSTrackingArea(rect: .zero, options: [.mouseEnteredAndExited, .activeInKeyWindow, .inVisibleRect], owner: self))
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { nil }

  override func mouseEntered(with event: NSEvent) { hovering = isEnabled }
  override func mouseExited(with event: NSEvent) { hovering = false }
  override func hitTest(_ point: NSPoint) -> NSView? { frame.contains(point) ? self : nil }
  override func draw(_ dirtyRect: NSRect) {
    guard hovering else { return }
    ground.setFill()
    NSBezierPath(roundedRect: bounds, xRadius: 6, yRadius: 6).fill()
  }
}
