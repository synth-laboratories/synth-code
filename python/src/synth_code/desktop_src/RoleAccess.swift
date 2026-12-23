import AppKit

/// What one role may do with a plugin now, as the plugin service computed it.
struct RoleAccess: Equatable, Sendable {
  enum Standing: Equatable, Sendable {
    case allowed, none, removed, pluginOff, unapproved
    case refused(String)

    var word: String {
      switch self {
      case .allowed: "Can use"
      case .none: "No access"
      case .removed: PluginWords.removed
      case .pluginOff: "Plugin off"
      case .unapproved: PluginWords.unapproved
      case .refused(let reason): PluginWords.human(reason)
      }
    }
    var symbol: String {
      switch self {
      case .allowed: "checkmark"
      case .none, .unapproved: "circle"
      case .removed, .refused: "minus.circle"
      case .pluginOff: "circle.slash"
      }
    }
    var tone: StateTone { self == .allowed ? .accent : .muted }
  }

  let role: String
  let standing: Standing
  let grants: Int
  let permissions: [String]

  /// Everyone a plugin can serve, in the order of the agents. A role the service does not name has no access.
  static let roles = ["owner", "core", "manager", "advisor", "visualizer", "subagent"]
  /// What can be allowed, by the service's name for it.
  static let actions = ["invoke", "read", "write", "network", "subscribe"]

  static func name(_ role: String) -> String {
    switch role {
    case "owner": "You"
    case "subagent": "Subagents"
    default: PluginWords.human(role)
    }
  }

  static func decode(_ rows: [Object]) -> [RoleAccess] {
    let sent = Dictionary(rows.compactMap { row in (row["role"] as? String).map { ($0, RoleAccess($0, row)) } }) { first, _ in first }
    let others = rows.compactMap { $0["role"] as? String }.filter { !roles.contains($0) }.uniqued()
    return (roles + others).map { sent[$0] ?? RoleAccess(role: $0, standing: .none, grants: 0, permissions: []) }
  }

  private init(_ role: String, _ row: Object) {
    self.init(role: role, standing: Self.standing(row), grants: strs(row, "active_grant_ids").count,
              permissions: strs(row, "effective_permissions"))
  }
  private init(role: String, standing: Standing, grants: Int, permissions: [String]) {
    self.role = role; self.standing = standing; self.grants = grants; self.permissions = permissions
  }

  private static func standing(_ row: Object) -> Standing {
    if flag(row, "allowed") { return .allowed }
    switch row["refusal_reason"] as? String {
    case nil, "role_not_permitted": return .none
    case "denied_grant_revoked", "plugin_access_revoked": return .removed
    case "plugin_not_approved": return .unapproved
    case "plugin_disabled": return .pluginOff
    case let reason?: return .refused(reason)
    }
  }

  /// Every permission in words, none left out: a tool stands by its name behind the others.
  var words: [String] {
    let tools = permissions.filter { $0.hasPrefix("tool:") }.map { PluginWords.words(String($0.dropFirst("tool:".count))) }
    return permissions.filter { !$0.hasPrefix("tool:") }.map(PluginWords.capability)
      + (tools.isEmpty ? [] : ["Tools · " + tools.joined(separator: ", ")])
  }
}

/// One role: its name, what it may do, and its present state, which opens the ways to change it.
@MainActor
final class RoleAccessRow: NSStackView {
  static let stateWidth: CGFloat = 148
  let change = NSPopUpButton(frame: .zero, pullsDown: true)
  private let access: RoleAccess
  private let allow: (String) -> Void
  private let remove: () -> Void

  init(_ access: RoleAccess, plugin: String, allow: @escaping (String) -> Void, remove: @escaping () -> Void) {
    self.access = access
    self.allow = allow
    self.remove = remove
    super.init(frame: .zero)
    let facts = FactGrid.row(RoleAccess.name(access.role), access.words.joined(separator: "\n"))
    facts.setContentHuggingPriority(.init(1), for: .horizontal)
    buildMenu()
    change.isBordered = false
    change.font = .systemFont(ofSize: 12)
    change.contentTintColor = access.standing.tone.color
    change.imagePosition = .imageLeading
    change.setAccessibilityLabel("\(RoleAccess.name(access.role)) · \(access.standing.word) · \(plugin)")
    change.widthAnchor.constraint(equalToConstant: Self.stateWidth).isActive = true
    change.heightAnchor.constraint(equalToConstant: 24).isActive = true
    alignment = .top
    distribution = .fill
    spacing = 8
    setViews([facts, change], in: .leading)
    edgeInsets = NSEdgeInsets(top: 0, left: 0, bottom: 0, right: 0)
    facts.topAnchor.constraint(equalTo: topAnchor, constant: 4).isActive = true
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { nil }

  private func buildMenu() {
    let menu = NSMenu()
    menu.autoenablesItems = false
    let face = menu.addItem(withTitle: access.standing.word, action: nil, keyEquivalent: "")
    face.image = NSImage(systemSymbolName: access.standing.symbol, accessibilityDescription: nil)?
      .withSymbolConfiguration(.init(pointSize: 10, weight: .medium))
    menu.addItem(.sectionHeader(title: "Allow"))
    for action in RoleAccess.actions {
      let item = menu.addItem(withTitle: PluginWords.grant(action), action: #selector(chose(_:)), keyEquivalent: "")
      item.target = self
      item.representedObject = action
    }
    menu.addItem(.separator())
    let last = menu.addItem(withTitle: "Remove access", action: #selector(removed), keyEquivalent: "")
    last.target = self
    last.isEnabled = access.standing == .allowed || access.grants > 0
    change.menu = menu
  }

  @objc private func chose(_ item: NSMenuItem) {
    if let action = item.representedObject as? String { allow(action) }
  }
  @objc private func removed() { remove() }
}
