import AppKit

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

/// The limits of every connected account: what is left, when it resets and what a Core turn costs.
@MainActor
final class UsageCard: NSView {
  static let width: CGFloat = 372
  static let inset: CGFloat = 16
  private let stack = NSStackView()

  init() {
    super.init(frame: NSRect(x: 0, y: 0, width: Self.width, height: 84))
    stack.orientation = .vertical
    stack.alignment = .leading
    stack.spacing = 4
    stack.translatesAutoresizingMaskIntoConstraints = false
    addSubview(stack)
    NSLayoutConstraint.activate([
      stack.topAnchor.constraint(equalTo: topAnchor, constant: Self.inset),
      stack.leadingAnchor.constraint(equalTo: leadingAnchor, constant: Self.inset),
      stack.widthAnchor.constraint(equalToConstant: Self.width - 2 * Self.inset),
      stack.bottomAnchor.constraint(equalTo: bottomAnchor, constant: -Self.inset),
    ])
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { nil }

  /// IDENTITIES names the signed-in account of a provider, where the app knows it. STATUS says why
  /// there is nothing newer to show.
  func update(
    _ model: CoreUsageRingModel, identities: [AuthProviderKind: String] = [:], status: String?, now: Date = .now
  ) {
    stack.arrangedSubviews.forEach { $0.removeFromSuperview() }
    for account in model.connectedSubscriptions {
      add(account, core: model.isCore(account), identity: identity(account, identities), now: now)
    }
    for account in model.keyAccounts {
      row([field(account.label, size: 13, weight: .semibold, color: WorkspaceType.body)]
        + (account.provider == model.activeCoreProvider ? [field("Core", size: 11, weight: .medium, color: StateTone.accent.color)] : []),
        [field("Connected", size: 13, weight: .medium, color: WorkspaceType.body)])
      line(account.priceLabel, nil)
      space()
    }
    guard let read = model.observedAt else {
      line(status ?? "Usage not read", nil)
      return
    }
    let row = line([status, "Read " + Moment.ago(read, now: now)].compactMap { $0 }.joined(separator: " · "), nil)
    row.toolTip = Moment.exact(read)
  }

  private func identity(_ account: AccountRateLimitSnapshot, _ known: [AuthProviderKind: String]) -> String? {
    guard account.state != .signedOut else { return nil }
    return UsageProvider(account.provider).flatMap { known[$0.auth] } ?? account.organization
  }

  private func add(_ account: AccountRateLimitSnapshot, core: Bool, identity: String?, now: Date) {
    let title = field(account.title, size: 13, weight: .semibold, color: WorkspaceType.body)
    // An account that said nothing says why in its own line, and nothing about the rest.
    let silent = account.state == .unavailable && account.synthAllowance == nil && account.unavailableReason != nil
    let left = silent ? [] : [field(account.remainingLabel, size: 13, weight: .medium, color: WorkspaceType.body)]
    row([title] + (core ? [field("Core", size: 11, weight: .medium, color: StateTone.accent.color)] : []), left)
    if let identity { line(identity, nil) }
    if account.state == .signedOut { return space() }
    // The cause stands alone when there is no figure, and beside the figures there are.
    if let cause = account.unavailableReason { line("Limits", cause) }
    for window in account.windows {
      line(window.label, window.remainingFraction == nil && window.resetAt == nil ? window.remainingLabel
        : window.remainingLabel + " · " + Self.reset(window.resetAt, now: now))
    }
    if let allowance = account.synthAllowance {
      if let left = allowance.includedRemainingMicros {
        let amount = allowance.includedLimitMicros.map {
          "\(SynthAllowanceModel.dollars(left)) of \(SynthAllowanceModel.dollars($0)) left"
        } ?? "\(SynthAllowanceModel.dollars(left)) left"
        line("Allowance", amount + " · " + Self.reset(allowance.resetAt, now: now))
      }
      line("Credits", allowance.purchasedCreditsMicros.map(SynthAllowanceModel.dollars) ?? "Not reported")
    }
    if !silent, let price = account.priceLabel { line(price, nil) }
    space()
  }

  static func reset(_ date: Date?, now: Date) -> String {
    guard let date else { return "reset time not reported" }
    if date <= now { return "reset since this reading" }
    return "resets " + date.formatted(.dateTime.month(.abbreviated).day().hour().minute())
  }

  private func space() {
    if let last = stack.arrangedSubviews.last { stack.setCustomSpacing(12, after: last) }
  }

  @discardableResult
  private func line(_ name: String, _ value: String?) -> NSView {
    row([field(name, size: 12, weight: .regular, color: StateTone.muted.color)],
        value.map { [field($0, size: 12, weight: .regular, color: WorkspaceType.body)] } ?? [])
  }

  @discardableResult
  private func row(_ leading: [NSTextField], _ trailing: [NSTextField]) -> NSView {
    let row = NSStackView(views: leading)
    row.alignment = .firstBaseline
    row.setViews(trailing, in: .trailing)
    row.spacing = 8
    leading.first?.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
    stack.addArrangedSubview(row)
    row.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true
    return row
  }

  private func field(_ text: String, size: CGFloat, weight: NSFont.Weight, color: NSColor) -> NSTextField {
    let field = NSTextField(labelWithString: text)
    field.font = .monospacedDigitSystemFont(ofSize: size, weight: weight)
    field.textColor = color
    field.lineBreakMode = .byTruncatingTail
    field.toolTip = text
    return field
  }
}
