import AppKit

/// Local shortcuts are available before attaching. Review edits keep the revision
/// and scope captured when the panel opened, including interaction-only drafts.
@MainActor
final class Settings: NSObject, NSWindowDelegate {
  enum AccountAction: Equatable {
    case signIn(AuthProviderKind)
    case signOut(AuthProviderKind)
    case recover(AuthProviderKind, String?)
    case connectKey(String), disconnectKey(String)
  }

  struct Change {
    var shortcut: Shortcut.Choice?
    var remember: Bool?
    var review: Object?
    var openPlugins: Bool = false
    var accountAction: AccountAction?
    var installCLI: Bool = false
    var openUpdateURL: String?
  }

  @MainActor
  private struct Field {
    let key: String
    let title: String
    let values: [String]
    let control: NSPopUpButton

    init(_ key: String, _ title: String, _ values: [String]) {
      self.key = key
      self.title = title
      self.values = values
      control = Setup.menu(title, values.map(Settings.readable))
    }
  }

  private let panel = NSPanel(
    contentRect: NSRect(x: 0, y: 0, width: 508, height: 648),
    styleMask: [.titled, .closable], backing: .buffered, defer: true)
  private let tabs = NSSegmentedControl(
    labels: ["General", "Review"], trackingMode: .selectOne, target: nil, action: nil)
  private let pages = NSView(frame: NSRect(x: 0, y: 0, width: 464, height: 520))
  private var general: NSView!
  private var review: NSView!
  private let source: Object
  private let authSnapshots: [AuthProviderKind: AuthProviderSnapshot]
  private let keyAccounts: [KeyAccount]
  private let cliState: CliInstallState
  private let updateState: AppUpdateState
  private let activeShortcut: Shortcut.Choice?
  private let shortcut = Setup.menu("Show Synth Code", Shortcut.Choice.allCases.map(\.rawValue))
  private let remember = AccentSwitch()
  enum Scope: Int, CaseIterable {
    case project, interaction, userDefault

    var title: String {
      switch self {
      case .project: return "This project"
      case .interaction: return "This interaction"
      case .userDefault: return "Default"
      }
    }

    var key: String {
      switch self {
      case .project: return "project"
      case .interaction: return "interaction"
      case .userDefault: return "user_default"
      }
    }

    var undoKey: String {
      switch self {
      case .project: return "can_undo"
      case .interaction: return "interaction_undo"
      case .userDefault: return "default_undo"
      }
    }
  }
  enum Operation { case apply, undo, reset }

  private let scope = Setup.menu("Scope", Scope.allCases.map(\.title))
  private var selectedScope: Scope { Scope(rawValue: scope.indexOfSelectedItem) ?? .project }
  private var edits: [String: String] = [:]
  private let fields = [
    Field("timing", "Interruptions", ["quiet", "batch", "ask_now"]),
    Field("length", "Detail", ["concise", "standard", "detailed"]),
    Field("ordering", "Order", ["summary_first", "comparison_first", "evidence_first"]),
    Field("density", "Density", ["compact", "comfortable"]),
    Field("placement", "Destination", ["floating", "rex", "tiled", "inline"]),
    Field("display_mode", "Format", ["text", "chart", "paired"]),
    Field("reporting_units", "Reporting units", ["original", "thousands", "millions"]),
  ]
  private var result: Change?
  private lazy var undo = Button("Undo") { [weak self] in self?.submit(.undo) }
  private lazy var reset = Button("Reset…") { [weak self] in self?.submit(.reset) }
  private lazy var apply = Button("Apply") { [weak self] in self?.submit(.apply) }
  private lazy var pluginsButton = Button("Manage…") { [weak self] in self?.openPlugins() }
  private let remembers = !UserDefaults.standard.bool(forKey: "noHistory")

  nonisolated private static func readable(_ value: String) -> String {
    switch value {
    case "tiled": return "Terminal"
    case "inline": return "Text"
    case "ask_now": return "Ask now"
    case "summary_first": return "Summary first"
    case "comparison_first": return "Regressions first"
    case "evidence_first": return "Evidence first"
    default: return value.capitalized
    }
  }

  init(
    shortcut active: Shortcut.Choice?, availability: String, preferences: Object?, draft: String,
    authSnapshots: [AuthProviderKind: AuthProviderSnapshot] = [:], keyAccounts: [KeyAccount] = [],
    cliState: CliInstallState = CliBootstrap.status(),
    updateState: AppUpdateState = .disabled
  ) {
    source = preferences ?? [:]
    (self.authSnapshots, self.keyAccounts) = (authSnapshots, keyAccounts)
    self.cliState = cliState
    self.updateState = updateState
    activeShortcut = active
    super.init()
    panel.title = "Synth Code Settings"
    panel.isReleasedWhenClosed = false
    panel.hidesOnDeactivate = false
    panel.isFloatingPanel = false
    panel.autorecalculatesKeyViewLoop = true
    panel.level = .normal
    panel.delegate = self
    tabs.frame = NSRect(x: 0, y: 0, width: 224, height: 28)
    tabs.target = self
    tabs.action = #selector(update)
    tabs.setEnabled(preferences != nil, forSegment: 1)
    tabs.selectedSegment = 0
    tabs.segmentStyle = .rounded
    tabs.setAccessibilityLabel("Settings sections")
    tabs.setWidth(110, forSegment: 0)
    tabs.setWidth(110, forSegment: 1)
    shortcut.selectItem(at: active.flatMap { Shortcut.Choice.allCases.firstIndex(of: $0) } ?? -1)
    shortcut.target = self
    shortcut.action = #selector(update)
    remember.state = remembers ? .on : .off
    remember.setAccessibilityLabel("Remember connections")
    remember.isEnabled = Setup.historyEditable
    remember.target = self
    remember.action = #selector(update)
    scope.target = self
    scope.action = #selector(loadScope)
    scope.item(at: Scope.interaction.rawValue)?.isEnabled = source["epoch"] is String
    general = generalPage(availability)
    review = reviewPage()
    loadScope()
    let phrase = draft.lowercased().trimmingCharacters(in: .whitespacesAndNewlines)
      .trimmingCharacters(in: .punctuationCharacters)
    if source["epoch"] is String,
      let timing = ["quiet": "quiet", "batch": "batch", "ask now": "ask_now"][phrase]
    {
      scope.selectItem(at: Scope.interaction.rawValue)
      loadScope()
      if let field = fields.first {
        field.control.selectItem(withTitle: Self.readable(timing))
        edit(field.control)
      }
      tabs.selectedSegment = 1
    }
    for page in [general, review].compactMap({ $0 }) {
      page.translatesAutoresizingMaskIntoConstraints = false
      pages.addSubview(page)
      NSLayoutConstraint.activate([
        page.leadingAnchor.constraint(equalTo: pages.leadingAnchor),
        page.trailingAnchor.constraint(equalTo: pages.trailingAnchor),
        page.topAnchor.constraint(equalTo: pages.topAnchor),
        page.bottomAnchor.constraint(lessThanOrEqualTo: pages.bottomAnchor),
      ])
    }
    let cancel = Button("Cancel") { [weak self] in self?.cancel() }
    cancel.keyEquivalent = "\u{1b}"
    apply.keyEquivalent = "\r"
    let footer = stack([undo, reset, NSView(), cancel, apply], spacing: 8)
    footer.detachesHiddenViews = true
    let separator = NSView()
    separator.wantsLayer = true
    separator.layer?.backgroundColor = NSColor.separatorColor.cgColor
    separator.heightAnchor.constraint(equalToConstant: 1).isActive = true
    let content = stack([tabs, pages, separator, footer], vertical: true, spacing: 15)
    content.alignment = .centerX
    guard let parent = panel.contentView else { return }
    content.translatesAutoresizingMaskIntoConstraints = false
    parent.addSubview(content)
    NSLayoutConstraint.activate([
      content.leadingAnchor.constraint(equalTo: parent.leadingAnchor, constant: 22),
      content.trailingAnchor.constraint(equalTo: parent.trailingAnchor, constant: -22),
      content.topAnchor.constraint(equalTo: parent.topAnchor, constant: 18),
      content.bottomAnchor.constraint(equalTo: parent.bottomAnchor, constant: -16),
    ])
    for row in [pages, separator, footer] as [NSView] {
      row.widthAnchor.constraint(equalTo: content.widthAnchor).isActive = true
    }
    update()
    // The panel is as tall as its taller page, so no row ever meets the buttons.
    parent.layoutSubtreeIfNeeded()
    panel.setContentSize(NSSize(width: 508, height: ceil(content.fittingSize.height) + 34))
  }

  private func row(_ name: String, _ trailing: NSView, detail: String? = nil) -> NSView {
    let text = label(name)
    text.font = .systemFont(ofSize: 13)
    var labels = [text]
    if let detail { labels.append(label(detail, secondary: true)) }
    let line = stack([stack(labels, vertical: true, spacing: 1), NSView(), trailing], spacing: 8)
    line.heightAnchor.constraint(equalToConstant: detail == nil ? 34 : 46).isActive = true
    return line
  }

  /// Rows that belong together, on one ground, with a hairline between them as in System Settings.
  private func group(_ rows: [NSView]) -> NSView {
    let box = NSBox(frame: NSRect(x: 0, y: 0, width: 464, height: 48))
    box.boxType = .custom
    box.cornerRadius = 9
    box.borderWidth = 0
    box.fillColor = NSColor(name: nil) {
      $0.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua ? NSColor(white: 1, alpha: 0.055) : NSColor(white: 0, alpha: 0.035)
    }
    box.contentViewMargins = .zero
    let lines = rows.enumerated().flatMap { index, row -> [NSView] in
      guard index > 0 else { return [row] }
      let rule = NSBox()
      rule.boxType = .separator
      return [rule, row]
    }
    let list = stack(lines, vertical: true, spacing: 0)
    list.translatesAutoresizingMaskIntoConstraints = false
    guard let content = box.contentView else { return box }
    content.addSubview(list)
    for child in lines { child.widthAnchor.constraint(equalTo: list.widthAnchor).isActive = true }
    NSLayoutConstraint.activate([
      list.leadingAnchor.constraint(equalTo: content.leadingAnchor, constant: 12),
      list.trailingAnchor.constraint(equalTo: content.trailingAnchor, constant: -12),
      list.topAnchor.constraint(equalTo: content.topAnchor, constant: 1),
      list.bottomAnchor.constraint(equalTo: content.bottomAnchor, constant: -1),
    ])
    return box
  }

  private func page(_ items: [NSView]) -> NSView {
    let column = stack(items, vertical: true, spacing: 16)
    for item in items { item.widthAnchor.constraint(equalTo: column.widthAnchor).isActive = true }
    return column
  }

  private func keys(_ names: [String]) -> NSView {
    let caps = names.map { name -> NSView in
      let key = NSTextField(labelWithString: name)
      key.alignment = .center
      key.font = .systemFont(ofSize: 12, weight: .medium)
      let cap = NSBox(frame: NSRect(x: 0, y: 0, width: 24, height: 22))
      cap.boxType = .custom
      cap.cornerRadius = 5
      cap.fillColor = .windowBackgroundColor
      cap.borderColor = .separatorColor
      cap.borderWidth = 1
      cap.contentViewMargins = .zero
      key.translatesAutoresizingMaskIntoConstraints = false
      cap.contentView?.addSubview(key)
      NSLayoutConstraint.activate([
        cap.widthAnchor.constraint(
          equalToConstant: max(24, ceil(key.intrinsicContentSize.width) + 10)),
        cap.heightAnchor.constraint(equalToConstant: 22),
        key.centerXAnchor.constraint(equalTo: cap.centerXAnchor),
        key.centerYAnchor.constraint(equalTo: cap.centerYAnchor),
      ])
      return cap
    }
    return stack(caps, spacing: 4)
  }

  private func accountRow(for provider: AuthProviderKind) -> NSView {
    let snap = authSnapshots[provider] ?? .signedOut(provider)
    var buttons = [NSView]()
    if snap.needsRecovery, let title = snap.effectiveRecoveryTitle {
      let btn = Button(title) { [weak self] in
        self?.triggerAccountAction(.recover(provider, snap.reasonCategory))
      }
      btn.setAccessibilityLabel("\(provider.displayName) · \(title)")
      buttons.append(btn)
    }
    if snap.authenticated {
      let btn = Button("Sign out") { [weak self] in
        self?.triggerAccountAction(.signOut(provider))
      }
      btn.setAccessibilityLabel("\(provider.displayName) · Sign out")
      buttons.append(btn)
    } else {
      let btn = Button("Sign in") { [weak self] in
        self?.triggerAccountAction(.signIn(provider))
      }
      btn.setAccessibilityLabel("\(provider.displayName) · Sign in")
      buttons.append(btn)
    }
    let controls = buttons.count == 1 ? buttons[0] : stack(buttons, spacing: 6)
    return row(provider.displayName, controls, detail: snap.conciseSummaryLine)
  }

  private func keyRow(_ account: KeyAccount) -> NSView {
    let title = account.connected ? "Disconnect" : "Connect"
    let button = Button(title) { [weak self] in
      self?.triggerAccountAction(account.connected ? .disconnectKey(account.provider) : .connectKey(account.provider))
    }
    button.setAccessibilityLabel("\(account.label) · \(title)")
    return row(account.label, button, detail: account.state)
  }

  private func cliRow() -> NSView {
    switch cliState {
    case .installed(let resolved) where resolved.source == .managed:
      return row("Command line", label(cliState.statusLabel, secondary: true))
    case .installed:
      let button = Button(cliState.actionLabel) { [weak self] in self?.triggerInstallCLI() }
      return row("Command line", button, detail: cliState.statusLabel)
    case .missing:
      return row("Command line", Button(cliState.actionLabel) { [weak self] in self?.triggerInstallCLI() })
    }
  }

  private func updateRow() -> NSView {
    switch updateState {
    case .updateAvailable(let latest, let url):
      let button = Button("Update \(latest)") { [weak self] in self?.triggerOpenUpdate(url) }
      button.toolTip = url
      return row("Updates", button)
    case .disabled, .checking, .upToDate, .unavailable:
      return row("Updates", label(updateState.statusLabel, secondary: true))
    }
  }

  private func generalPage(_ availability: String) -> NSView {
    let accounts = group([
      accountRow(for: .synth),
      accountRow(for: .chatgpt),
    ] + keyAccounts.map(keyRow))
    let shortcuts = group([
      row("Show pill", shortcut),
      row("Attach", keys(["⌘", "O"])),
      row("Dictate", keys(["⇧", "⌘", "R"])),
      row("Send", keys(["⌘", "↩"])),
      row("Hide", keys(["Esc"])),
      row("Settings", keys(["⌘", ","])),
    ])
    let privacy = group([
      row("Speech", label("Local only", secondary: true), detail: availability),
      row("Remember connections", remember),
      row("Plugins", pluginsButton),
      cliRow(),
      updateRow(),
    ])
    return page([accounts, shortcuts, privacy])
  }

  private func reviewPage() -> NSView {
    let effective = source["effective"] as? Object ?? [:]
    let origins = source["origin"] as? Object ?? [:]
    let rows = fields.map { field -> NSView in
      field.control.widthAnchor.constraint(equalToConstant: 168).isActive = true
      field.control.target = self
      field.control.action = #selector(edit(_:))
      let value = Self.readable(effective[field.key] as? String ?? "")
      let origin = origins[field.key] as? String ?? ""
      // The menu shows the value itself; what is worth a word is a value that some layer set.
      return row(field.title, field.control, detail: origin == "Default" || origin.isEmpty ? nil : value + " · " + origin)
    }
    return page([group([row("Apply to", scope)]), group(rows)])
  }

  private var stored: [String: String] {
    let layers = source["layers"] as? Object
    return layers?[selectedScope.key] as? [String: String] ?? [:]
  }

  @objc private func loadScope() {
    let effective = source["effective"] as? [String: String] ?? [:]
    let layer = stored
    for field in fields {
      let value = layer[field.key] ?? effective[field.key]
      field.control.selectItem(at: value.flatMap { field.values.firstIndex(of: $0) } ?? -1)
    }
    edits.removeAll()
    update()
  }

  @objc private func edit(_ sender: NSPopUpButton) {
    guard let field = fields.first(where: { $0.control === sender }),
      field.values.indices.contains(sender.indexOfSelectedItem)
    else { return }
    let value = field.values[sender.indexOfSelectedItem]
    edits[field.key] = stored[field.key] == value ? nil : value
    update()
  }

  @objc private func update() {
    let local = tabs.selectedSegment == 0
    general.isHidden = !local
    review.isHidden = local
    undo.isHidden = local
    reset.isHidden = local
    let changed = localChanged || !edits.isEmpty
    // Switching scopes cannot silently move pending edits into a broader layer.
    scope.isEnabled = edits.isEmpty
    undo.isEnabled = source[selectedScope.undoKey] as? Bool == true && !changed
    reset.isEnabled = !changed
    apply.isEnabled = changed
  }

  private var localChanged: Bool {
    shortcut.titleOfSelectedItem != activeShortcut?.rawValue || (remember.state == .on) != remembers
  }

  private func submit(_ operation: Operation) {
    var change = Change()
    if operation == .apply {
      if let raw = shortcut.titleOfSelectedItem, raw != activeShortcut?.rawValue {
        change.shortcut = Shortcut.Choice(rawValue: raw)
      }
      if (remember.state == .on) != remembers { change.remember = remember.state == .on }
    }
    if operation != .apply || !edits.isEmpty {
      guard
        let request = Self.request(source, scope: selectedScope, operation: operation, edits: edits)
      else { return }
      if operation == .reset {
        let alert = Dialog()
        alert.messageText = "Reset review settings?"
        alert.informativeText =
          selectedScope == .project
          ? "This project" : selectedScope.title
        alert.addButton(withTitle: "Cancel")
        alert.addButton(withTitle: "Reset")
        guard alert.runModal() == .alertSecondButtonReturn else { return }
      }
      change.review = request
    }
    result = change
    NSApp.stopModal()
  }

  static func request(_ source: Object, scope: Scope, operation: Operation, edits: [String: String])
    -> Object?
  {
    let revision: String
    let action: String
    var args: Object = [:]
    switch scope {
    case .project:
      revision = "revision"
      action = operation == .apply ? "project" : operation == .undo ? "undo" : "reset"
    case .interaction:
      guard let epoch = source["epoch"] as? String, !epoch.isEmpty else { return nil }
      args["epoch"] = epoch
      revision = "interaction_revision"
      action =
        operation == .apply
        ? "interaction" : operation == .undo ? "undo_interaction" : "clear_interaction"
    case .userDefault:
      revision = "default_revision"
      action =
        operation == .apply ? "user_default" : operation == .undo ? "undo_default" : "clear_default"
    }
    guard let expected = source[revision] as? Int, expected >= 0 else { return nil }
    args["action"] = action
    args["expected"] = expected
    if operation == .apply {
      guard !edits.isEmpty else { return nil }
      args["settings"] = edits
    }
    return args
  }

  func run() -> Change? {
    panel.center()
    NSApp.activate(ignoringOtherApps: true)
    NSApp.runModal(for: panel)
    panel.orderOut(nil)
    return result
  }

  private func openPlugins() {
    result = Change(openPlugins: true)
    NSApp.stopModal()
  }

  private func triggerAccountAction(_ action: AccountAction) {
    result = Change(accountAction: action)
    NSApp.stopModal()
  }

  private func triggerInstallCLI() {
    result = Change(installCLI: true)
    NSApp.stopModal()
  }

  private func triggerOpenUpdate(_ url: String) {
    result = Change(openUpdateURL: url)
    NSApp.stopModal()
  }

  var settingsPanel: NSPanel { panel }

  private func cancel() { NSApp.abortModal() }

  func windowShouldClose(_ sender: NSWindow) -> Bool {
    cancel()
    return true
  }
}
