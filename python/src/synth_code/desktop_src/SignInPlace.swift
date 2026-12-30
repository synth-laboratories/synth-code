// Stands where the message box stands while no account can run an agent.
import AppKit

/// One account: its name, what it opens, and its sign-in. The model menu shows the same row.
@MainActor
final class AccountRow: NSStackView {
  let button: NSButton
  private let account: ModelSignIn
  private let detail: NSTextField
  private var available: CGFloat?
  private let signIn: (AccountKind) -> Void

  init(_ account: ModelSignIn, standalone: Bool = false, signIn: @escaping (AccountKind) -> Void) {
    (self.account, self.signIn, button) = (account, signIn, NSButton(title: account.verb, target: nil, action: nil))
    isWaiting = false
    detail = Self.line(account.missing ?? account.models.joined(separator: ", "),
                       size: standalone ? 12 : 11, color: WorkspaceType.muted)
    super.init(frame: .zero)
    let name = Self.line(account.label, size: 13, color: WorkspaceType.body)
    if standalone {
      name.font = .systemFont(ofSize: 13, weight: .medium)
      spacing = 12
      let mark = NSImageView()
      mark.image = NSImage(systemSymbolName: account.symbol, accessibilityDescription: nil)
      mark.symbolConfiguration = .init(pointSize: 15, weight: .regular)
      mark.contentTintColor = WorkspaceType.muted
      mark.setAccessibilityElement(false)
      mark.widthAnchor.constraint(equalToConstant: 21).isActive = true
      mark.setContentCompressionResistancePriority(.required, for: .horizontal)
      addArrangedSubview(mark)
    }
    detail.toolTip = account.models.joined(separator: "\n")
    detail.setAccessibilityLabel(account.missing ?? account.models.joined(separator: ", "))
    detail.setContentCompressionResistancePriority(.init(1), for: .horizontal)
    let words = NSStackView(views: [name, detail])
    (words.orientation, words.alignment, words.spacing) = (.vertical, .leading, standalone ? 3 : 1)
    words.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
    (button.target, button.action) = (self, #selector(press))
    showButton()
    button.setContentHuggingPriority(.required, for: .horizontal)
    (alignment, distribution) = (.centerY, .fill)
    addArrangedSubview(words)
    addArrangedSubview(button)
  }

  required init?(coder: NSCoder) { nil }

  /// Keep whole model names on the page. VoiceOver and the tooltip always have the complete list.
  func fitList(in row: CGFloat) {
    guard account.missing == nil, !account.models.isEmpty, let font = detail.font else { return }
    let width = floor(row - button.fittingSize.width - 21 - 2 * spacing - 8)
    guard width != available else { return }
    available = width
    let models = account.models
    var label = models.count == 1 ? models[0] : "\(models.count) models"
    for count in (1...min(3, models.count)).reversed() {
      let more = models.count - count
      let list = models.prefix(count).joined(separator: ", ") + (more == 0 ? "" : "  +\(more)")
      if ceil((list as NSString).size(withAttributes: [.font: font]).width) <= width {
        label = list
        break
      }
    }
    if label != detail.stringValue { detail.stringValue = label }
  }

  /// While this account's sign-in runs in the browser, the way out of it stands above the accounts.
  var isWaiting: Bool { didSet { if isWaiting != oldValue { showButton() } } }

  private func showButton() {
    button.title = isWaiting ? "Signing in…" : account.verb
    button.isEnabled = !isWaiting && account.missing == nil
    button.setAccessibilityLabel(isWaiting ? "Signing in with \(account.label)" : account.spoken)
  }

  func isOf(_ provider: AuthProviderKind?) -> Bool { provider.map { account.kind == .signIn($0) } ?? false }

  @objc private func press() { signIn(account.kind) }

  private static func line(_ text: String, size: CGFloat, color: NSColor) -> NSTextField {
    let field = NSTextField(labelWithString: text)
    (field.font, field.textColor, field.lineBreakMode) = (.systemFont(ofSize: size), color, .byTruncatingTail)
    return field
  }
}

/// The accounts in place of the message box, each with its sign-in and nothing else.
@MainActor
final class SignInPlace: NSView {
  var onSignIn: (AccountKind) -> Void = { _ in }
  var onLocal: (() -> Void)?
  private lazy var local = Button("Open local project…") { [weak self] in self?.onLocal?() }
  /// nil while the message box is open.
  private(set) var accounts: [ModelSignIn]?
  private(set) var rows: [AccountRow] = []
  /// The account whose sign-in runs.
  var waiting: AuthProviderKind? { didSet { showWaiting() } }
  private let stack = NSStackView()
  private static let inset: CGFloat = 16

  init() {
    super.init(frame: .zero)
    wantsLayer = true
    layer?.cornerRadius = 16
    layer?.cornerCurve = .continuous
    layer?.borderWidth = 1
    isHidden = true
    (stack.orientation, stack.alignment, stack.spacing) = (.vertical, .leading, 10)
    stack.translatesAutoresizingMaskIntoConstraints = false
    addSubview(stack)
    NSLayoutConstraint.activate([
      stack.centerYAnchor.constraint(equalTo: centerYAnchor),
      stack.leadingAnchor.constraint(equalTo: leadingAnchor, constant: Self.inset),
      stack.trailingAnchor.constraint(equalTo: trailingAnchor, constant: -Self.inset),
    ])
    setAccessibilityElement(true)
    setAccessibilityRole(.group)
    setAccessibilityLabel("Accounts")
  }

  required init?(coder: NSCoder) { nil }

  /// True when this opens or closes the message box.
  func show(_ accounts: [ModelSignIn]?) -> Bool {
    guard accounts != self.accounts else { return false }
    let turns = (accounts == nil) != (self.accounts == nil)
    self.accounts = accounts
    stack.arrangedSubviews.forEach { $0.removeFromSuperview() }
    rows = (accounts ?? []).map { account in AccountRow(account, standalone: true) { [weak self] in self?.onSignIn($0) } }
    for (index, row) in rows.enumerated() {
      if index > 0 {
        let rule = NSBox()
        rule.boxType = .separator
        add(rule)
      }
      add(row)
    }
    if accounts != nil && onLocal != nil {
      local.setAccessibilityIdentifier("welcome.local")
      add(local)
    }
    showWaiting()
    return turns
  }

  private func showWaiting() { rows.forEach { $0.isWaiting = $0.isOf(waiting) } }

  var height: CGFloat { accounts == nil ? 0 : ceil(stack.fittingSize.height) + 2 * Self.inset }

  func place(_ frame: NSRect) {
    self.frame = frame
    for row in rows { row.fitList(in: frame.width - 2 * Self.inset) }
    effectiveAppearance.performAsCurrentDrawingAppearance {
      layer?.backgroundColor = NSColor.controlBackgroundColor.cgColor
      layer?.borderColor = WorkspaceType.edge.cgColor
    }
  }

  private func add(_ view: NSView) {
    stack.addArrangedSubview(view)
    view.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true
  }
}

private extension ModelSignIn {
  var symbol: String {
    switch kind {
    case .signIn(.synth): "cloud"
    case .signIn(.chatgpt): "bubble.left.and.bubble.right"
    case .key: "key"
    case .onDevice: "desktopcomputer"
    }
  }

  var verb: String {
    switch kind {
    case .key: "Connect"
    case .onDevice: "Turn on"
    case .signIn: "Sign in"
    }
  }
  var spoken: String {
    switch kind {
    case .key: "Connect \(label)"
    case .onDevice: "Turn on on-device models"
    case .signIn: "Sign in with \(label)"
    }
  }
}

/// The accounts that a key opens, in the account menu and beside the sign-ins.
extension Desktop {
  /// Opens the account of KIND, then CONNECTED.
  func open(_ kind: AccountKind, then connected: @escaping () -> Void = {}) {
    switch kind {
    case .signIn(let provider): beginAuth(provider, then: connected)
    case .key(let provider): connectKeyAccount(provider, then: connected)
    case .onDevice: changeDevice(true, then: connected)
    }
  }

  /// One row for each account: its name, its state and what the person can do with it.
  func addKeyAccounts(to menu: NSMenu) {
    for account in keyAccounts {
      menu.addItem(.separator())
      menu.addItem(.sectionHeader(title: account.label))
      menu.addItem(withTitle: account.state, action: nil, keyEquivalent: "").isEnabled = false
      let item = account.connected
        ? menu.addItem(withTitle: "Disconnect \(account.label)", action: #selector(disconnectKeyItem(_:)), keyEquivalent: "")
        : menu.addItem(withTitle: "Connect \(account.label)…", action: #selector(connectKeyItem(_:)), keyEquivalent: "")
      item.target = self
      item.representedObject = account.provider
    }
  }

  @objc private func connectKeyItem(_ sender: NSMenuItem) {
    if let provider = sender.representedObject as? String { connectKeyAccount(provider) }
  }

  @objc private func disconnectKeyItem(_ sender: NSMenuItem) {
    if let provider = sender.representedObject as? String { disconnectKeyAccount(provider) }
  }

  func connectKeyAccount(_ provider: String, then connected: @escaping () -> Void = {}) {
    guard let account = keyAccounts.first(where: { $0.provider == provider }) else { return }
    let (alert, field) = Self.keyDialog(account)
    guard alert.runModal() == .alertFirstButtonReturn else { return }
    let key = field.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
    field.stringValue = ""
    guard !key.isEmpty || account.saved else { return }
    var request: Object = ["provider": provider, "act": "connect"]
    if !key.isEmpty { request["key"] = key }
    send(request, for: account, then: connected)
  }

  func disconnectKeyAccount(_ provider: String) {
    guard let account = keyAccounts.first(where: { $0.provider == provider }) else { return }
    send(["provider": provider, "act": "disconnect"], for: account)
  }

  /// The field never shows the key. An empty one stands for the key that is stored.
  static func keyDialog(_ account: KeyAccount) -> (alert: Dialog, field: NSSecureTextField) {
    let alert = Dialog()
    alert.messageText = account.label
    alert.addButton(withTitle: "Connect")
    alert.addButton(withTitle: "Cancel")
    let field = NSSecureTextField(frame: NSRect(x: 0, y: 0, width: 260, height: 24))
    field.placeholderString = account.saved ? "Saved key" : "API key"
    field.setAccessibilityLabel("\(account.label) API key")
    alert.accessoryView = field
    alert.window.initialFirstResponder = field
    return (alert, field)
  }

  private func send(_ request: Object, for account: KeyAccount, then connected: @escaping () -> Void = {}) {
    Task { @MainActor [weak self] in
      guard let self else { return }
      do {
        let reply = try await self.onKeyAccount(request)
        self.setKeyAccounts(KeyAccount.list(reply["key_accounts"]))
        self.readModels()
        if let ended = reply["ended"] as? [String], !ended.isEmpty {
          self.authCoordinator.onStatusMessage?("\(account.label) off · \(ended.joined(separator: ", "))")
        }
        if self.keyAccounts.first(where: { $0.provider == account.provider })?.connected == true { connected() }
        self.refreshUsage(force: true)
      } catch {
        self.authCoordinator.onStatusMessage?("\(account.label) · \(Self.keyFault(error.localizedDescription))")
      }
    }
  }

  /// CODE may name the place of a key that is in the way.
  static func keyFault(_ text: String) -> String {
    let parts = text.components(separatedBy: " · ")
    return ([faultWords(parts[0])] + parts.dropFirst()).joined(separator: " · ")
  }

  private static func faultWords(_ code: String) -> String {
    switch code {
    case "invalid_secret": "Key not valid"
    case "agent_key_other_address": "Key for another address"
    case "agent_key_unknown_address": "Key for an unknown address"
    case "agent_key_unreadable": "Key unreadable"
    default: "Not changed"
    }
  }
}
