import AppKit

/// Codes from the plugin service as words for people: the same words as the terminal's
/// `plugins_ui/plain_words.py`, which `tests/test_mac_design_swift.py` compares. A code this list does not
/// know shows as its own name, so nothing a person agrees to is left out.
enum PluginWords {
  private static let capabilities = [
    "workspace_read": "Read · workspace files", "workspace_write": "Write · workspace files",
    "network": "Network", "compute": "Compute", "harness_service": "Agent · prompt, tools, loop or model",
  ]
  private static let impacts = [
    "revoke_permission": "loses access", "revoke_access": "loses access", "lose_access": "loses access",
    "gain_access": "gains access", "grant_permission": "gains access", "install": "installs",
    "config_updated": "settings change",
  ]
  /// What the person is asked to decide. It happens to no role, so none is named.
  private static let reviews = [
    "grant_review": "access needs your approval", "widening_review": "wider access needs your approval",
    "upgrade_review": "the update needs your approval",
  ]
  static func review(_ impact: String) -> String? { reviews[impact] }
  /// The plugin gains or loses these, not the role it serves.
  private static let accessImpacts: Set = ["revoke_permission", "revoke_access", "lose_access", "gain_access", "grant_permission"]
  /// What a role may be allowed, and what a removed permission allowed.
  private static let grants = [
    "invoke": "Tools", "read": "Read files", "write": "Write files", "network": "Network", "subscribe": "Updates",
  ]
  static func grant(_ action: String) -> String {
    action.hasPrefix("tool:") ? "Tool · " + words(String(action.dropFirst("tool:".count))) : grants[action] ?? capability(action)
  }
  static let unapproved = "Needs approval"
  static let removed = "Access removed"
  /// Why a tool cannot be used.
  static func reason(_ code: String) -> String { code == "denied_grant_revoked" ? removed.lowercased() : words(code) }
  private static let workspaceAccess = ["none": "none", "read_only": "read only", "read_write": "read and write"]
  private static let changeLabels = ["+capability": "Adds", "-capability": "Removes", "activate": "Turns on", "suspend": "Pauses"]
  private static let settings = [
    "allowed_roots": "Folders", "auto_start": "Starts with session", "enabled": "Enabled", "endpoint": "Endpoint",
    "user_data": "Your data", "version": "Version",
  ]
  private static let settingValues = ["preserve": "kept", "delete": "deleted"]

  static func words(_ code: String) -> String {
    code.replacingOccurrences(of: "_", with: " ").replacingOccurrences(of: ":", with: " ").trimmingCharacters(in: .whitespaces)
  }
  static func human(_ code: String) -> String {
    let plain = words(code)
    return plain.prefix(1).uppercased() + plain.dropFirst()
  }
  static func capability(_ name: String) -> String { capabilities[name] ?? capitalized(name) }
  private static func capitalized(_ code: String) -> String {
    let plain = words(code)
    return plain.prefix(1).uppercased() + plain.dropFirst().lowercased()
  }

  static func role(_ role: String, _ impact: String, plugin: String) -> String {
    review(impact) ?? "\(accessImpacts.contains(impact) ? plugin : role) \(impacts[impact] ?? words(impact))"
  }

  /// What a plugin needs. Another plugin keeps the name that the list gives it.
  static func need(_ target: String, _ kind: String?) -> String {
    kind == nil || kind == "package" ? target
      : capitalized(target.replacingOccurrences(of: "-", with: " ").replacingOccurrences(of: ".", with: " "))
  }

  /// The label and the text of one access change.
  static func access(_ change: String) -> (label: String, text: String) {
    if change == BlastRadiusPreviewModel.widening { return ("Review", reviews["widening_review"] ?? words(change)) }
    if change == "local_plugin:project_scope" { return ("Scope", "this project") }
    let (kind, rest) = cut(change, ":")
    let (before, after) = cut(rest ?? "", "->")
    func move(_ word: (String) -> String) -> String { after.map { "\(word(before)) → \(word($0))" } ?? word(before) }
    switch kind {
    case "workspace": return ("Workspace", move { workspaceAccess[$0] ?? words($0) })
    case "reads": return ("Reads", "\(rest ?? "") only")
    case "network": return ("Network", rest == "enabled" ? "on" : words(rest ?? ""))
    case "compute": return ("Compute", move(words))
    case "-grant":
      let granted = cut(rest ?? "", ":").1 ?? ""
      return ("Removes", granted.isEmpty ? "Access" : grant(granted))
    case "grant": return ("Allows", grant(rest ?? ""))
    default: return changeLabels[kind].map { ($0, capability(rest ?? "")) } ?? ("Changes", words(change))
    }
  }

  /// `user_data:preserve` as `Your data: kept`.
  static func setting(_ change: String) -> String {
    let (key, rest) = cut(change, ":")
    let name = settings[key] ?? capitalized(key)
    guard let rest else { return name }
    let (before, after) = cut(rest, "->")
    func trimmed(_ text: String) -> String { text.trimmingCharacters(in: .whitespaces) }
    if let after { return "\(name): \(trimmed(before)) → \(trimmed(after))" }
    return "\(name): \(settingValues[trimmed(rest)] ?? trimmed(rest))"
  }

  /// TEXT before and after the first MARK; nothing after it when the mark is absent.
  private static func cut(_ text: String, _ mark: String) -> (String, String?) {
    guard let at = text.range(of: mark) else { return (text, nil) }
    return (String(text[..<at.lowerBound]), String(text[at.upperBound...]))
  }

  static func verb(_ action: String) -> String {
    switch action {
    case "install_local", "marketplace_install", "install": return "Install"
    case "enable": return "Turn on"
    case "disable": return "Turn off"
    case "remove": return "Remove"
    case "undo": return "Undo update"
    case "configure": return "Change"
    case "grant_permission": return "Allow"
    case "revoke_permission": return "Remove access"
    default: return human(action)
    }
  }
}

struct BlastRadiusPreviewModel: Sendable {
  static let widening = "widening_review_required"
  let previewID, confirmationDigest, action, pluginID: String
  let currentRevision, candidateRevision: String?
  struct RoleImpact: Equatable, Sendable { let role, impact: String }
  let affectedRoles: [RoleImpact]
  let dependentPlugins, activeJobs, permissionChanges, configChanges: [String]
  let blocked: Bool
  let blockerReason: String?
  /// The plugin's files, or their changed lines, as the owner's review lists them.
  let files: [String]

  var versionTransition: String? {
    guard let entry = configChanges.first(where: { $0.hasPrefix("version:") }) else { return nil }
    let raw = String(entry.dropFirst("version:".count))
    let parts = raw.components(separatedBy: "->")
    guard parts.count == 2, !parts[0].isEmpty, !parts[1].isEmpty else { return raw.isEmpty ? nil : raw }
    return "v\(parts[0]) → v\(parts[1])"
  }
  var isUpgrade: Bool { action == "install_local" && (currentRevision != nil || versionTransition != nil) }
  private var isUndo: Bool { action == "undo" }
  /// The version changes, so the sheet says from which to which.
  var movesVersion: Bool { isUpgrade || isUndo }
  var widensPermissions: Bool { permissionChanges.contains(Self.widening) }
  var verb: String { isUpgrade ? "Update" : PluginWords.verb(action) }
  /// The roles that the question does not name already.
  var otherRoles: [RoleImpact] {
    let asked = action == "grant_permission" || action == "revoke_permission"
    return affectedRoles.filter { !asked || $0.impact != action }
  }
  /// What the button below it does, to what, and for whom.
  var question: String {
    let whom = affectedRoles.map(\.role).uniqued().map(RoleAccess.name).joined(separator: ", ")
    switch action {
    case "grant_permission" where !whom.isEmpty: return "Allow \(pluginID) for \(whom)"
    case "revoke_permission" where !whom.isEmpty: return "Remove access to \(pluginID) for \(whom)"
    case "undo": return "Undo update of \(pluginID)"
    default: return "\(verb) \(pluginID)"
    }
  }
  var headingTitle: String { [verb, pluginID, movesVersion ? versionTransition : nil].compactMap { $0 }.joined(separator: " · ") }

  init?(_ r: Object) {
    guard let previewID = r["preview_id"] as? String, let digest = r["confirmation_digest"] as? String,
          let action = r["action"] as? String, let pluginID = r["plugin_id"] as? String else { return nil }
    func words(_ key: String) -> [String] { r[key] as? [String] ?? [] }
    func named(_ key: String) -> String? { (r[key] as? String).flatMap { $0.isEmpty ? nil : $0 } }
    self.previewID = previewID; confirmationDigest = digest; self.action = action; self.pluginID = pluginID
    currentRevision = named("current_revision")
    candidateRevision = named("candidate_revision")
    affectedRoles = (r["affected_roles"] as? [Object] ?? []).compactMap { row in
      guard let role = row["role"] as? String, let impact = row["impact"] as? String else { return nil }
      return RoleImpact(role: role, impact: impact)
    }
    dependentPlugins = Self.pairs(r["dependent_plugins"], key: "plugin_id")
    activeJobs = Self.pairs(r["active_jobs"], key: "job_id")
    permissionChanges = words("permission_changes"); configChanges = words("config_changes")
    blocked = r["blocked"] as? Bool ?? false; blockerReason = named("blocker_reason")
    files = (r["review"] as? Object).map { strs($0, "rows") } ?? []
  }

  private static func pairs(_ value: Any?, key: String) -> [String] {
    (value as? [Object] ?? []).compactMap { row in
      guard let lhs = row[key] as? String, let impact = row["impact"] as? String else { return nil }
      return "\(lhs) · \(impact)"
    }
  }
}

extension Array where Element: Hashable {
  /// Each element once, in the order it first came.
  func uniqued() -> [Element] {
    var seen = Set<Element>()
    return filter { seen.insert($0).inserted }
  }
}

/// Facts in two columns: what it is, then what it says. A value that is long wraps and is never cut.
@MainActor
enum FactGrid {
  static let names: CGFloat = 96

  static func row(_ name: String, _ value: String, tone: StateTone? = nil, help: String? = nil) -> NSView {
    let key = NSTextField(labelWithString: name)
    key.font = .systemFont(ofSize: 12)
    key.textColor = WorkspaceType.muted
    key.lineBreakMode = .byTruncatingTail
    key.toolTip = name
    let text = NSTextField(wrappingLabelWithString: value)
    text.font = .systemFont(ofSize: 12)
    text.textColor = tone?.color ?? WorkspaceType.body
    text.isSelectable = true
    text.toolTip = help
    text.setContentHuggingPriority(.init(1), for: .horizontal)
    let line = NSStackView(views: [key, text])
    line.alignment = .firstBaseline
    line.distribution = .fill
    line.spacing = 12
    key.widthAnchor.constraint(equalToConstant: names).isActive = true
    return line
  }

  static func heading(_ title: String) -> NSTextField {
    let field = NSTextField(labelWithString: title)
    field.font = .systemFont(ofSize: 13, weight: .semibold)
    field.textColor = WorkspaceType.body
    return field
  }
}

/// Digests, codes, logs and what few people type, out of sight until they are asked for.
@MainActor
final class DetailsDisclosure: NSStackView {
  private let held: NSView
  private var changed: () -> Void = {}
  private lazy var toggle = Button("Details") { [weak self] in
    guard let self else { return }
    self.held.isHidden.toggle()
    self.face()
    self.changed()
  }

  convenience init(_ lines: [String], changed: @escaping () -> Void = {}) {
    let text = NSTextField(wrappingLabelWithString: lines.joined(separator: "\n"))
    text.font = .monospacedSystemFont(ofSize: 11, weight: .regular)
    text.textColor = WorkspaceType.muted
    text.lineBreakMode = .byCharWrapping
    text.isSelectable = true
    self.init(holding: text, changed: changed)
  }

  init(holding held: NSView, changed: @escaping () -> Void = {}) {
    self.held = held
    super.init(frame: .zero)
    self.changed = changed
    orientation = .vertical
    alignment = .leading
    spacing = 4
    held.isHidden = true
    toggle.isBordered = false
    toggle.font = .systemFont(ofSize: 12)
    toggle.contentTintColor = WorkspaceType.muted
    toggle.imagePosition = .imageLeading
    toggle.imageHugsTitle = true
    toggle.heightAnchor.constraint(equalToConstant: 24).isActive = true
    addArrangedSubview(toggle)
    addArrangedSubview(held)
    held.widthAnchor.constraint(equalTo: widthAnchor).isActive = true
    face()
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { nil }

  private func face() {
    toggle.image = NSImage(systemSymbolName: held.isHidden ? "chevron.right" : "chevron.down", accessibilityDescription: nil)?
      .withSymbolConfiguration(.init(pointSize: 10, weight: .medium))
    toggle.setAccessibilityExpanded(!held.isHidden)
  }
}

// MARK: - Blast-Radius Confirmation Sheet

@MainActor final class BlastRadiusConfirmationSheet: NSObject, NSWindowDelegate {
  static let width: CGFloat = 440
  let panel: NSPanel
  private var confirmed = false
  private var modalActive = false
  private let preview: BlastRadiusPreviewModel
  private let column = NSStackView()

  init(preview: BlastRadiusPreviewModel) {
    self.preview = preview
    panel = NSPanel(contentRect: NSRect(x: 0, y: 0, width: Self.width, height: 240),
                    styleMask: [.titled, .closable], backing: .buffered, defer: true)
    super.init()
    panel.title = preview.blocked ? "Blocked" : preview.verb
    panel.isReleasedWhenClosed = false
    panel.autorecalculatesKeyViewLoop = true
    panel.delegate = self
    buildLayout()
  }

  /// Every line of the files that would run, none cut: the text wraps and scrolls.
  private func filesView() -> NSView {
    let scroll = NSTextView.scrollableTextView()
    guard let text = scroll.documentView as? NSTextView else { preconditionFailure("AppKit made a text view of another kind") }
    text.string = preview.files.joined(separator: "\n")
    text.isEditable = false
    text.font = .monospacedSystemFont(ofSize: 11, weight: .regular)
    text.textColor = WorkspaceType.body
    text.textContainerInset = NSSize(width: 6, height: 8)
    text.setAccessibilityLabel("Files")
    scroll.borderType = .lineBorder
    scroll.heightAnchor.constraint(equalToConstant: 220).isActive = true
    return scroll
  }

  private func buildLayout() {
    guard let content = panel.contentView else { return }
    let heading = NSTextField(wrappingLabelWithString: preview.question + (preview.blocked ? "" : "?"))
    heading.font = .systemFont(ofSize: 14, weight: .semibold); heading.textColor = WorkspaceType.body
    heading.isSelectable = true
    var rows: [NSView] = [heading]
    func fact(_ name: String, _ lines: [String], tone: StateTone? = nil) {
      if !lines.isEmpty { rows.append(FactGrid.row(name, lines.joined(separator: "\n"), tone: tone)) }
    }
    if preview.blocked { fact("Blocked", [preview.blockerReason.map(PluginWords.human) ?? "No reason given"], tone: .err) }
    if preview.movesVersion { fact("Version", [preview.versionTransition ?? "Not reported"]) }
    // A new permission is what the owner agrees to here, so these lists are never cut.
    let reviews = preview.otherRoles.compactMap { PluginWords.review($0.impact) }.map { (label: "Review", text: $0) }
    let access = reviews + preview.permissionChanges.map(PluginWords.access).filter { change in !reviews.contains { $0 == change } }
    for name in access.map(\.label).uniqued() {
      fact(name, access.filter { $0.label == name }.map(\.text).uniqued(), tone: name == "Review" ? .warn : nil)
    }
    fact("Roles", Self.short(preview.otherRoles.filter { PluginWords.review($0.impact) == nil }.map { PluginWords.role($0.role, $0.impact, plugin: preview.pluginID) }.uniqued()))
    fact("Plugins", Self.short(preview.dependentPlugins.map(PluginWords.words)))
    fact("Jobs", Self.short(preview.activeJobs.map(PluginWords.words)))
    let settings = preview.configChanges.filter { !preview.movesVersion || !$0.hasPrefix("version:") }.map(PluginWords.setting)
    fact("Settings", Self.short(settings))
    if !preview.files.isEmpty { rows.append(filesView()) }
    let revisions = [preview.currentRevision.map { "From " + $0 }, preview.candidateRevision.map { "To " + $0 }].compactMap { $0 }
    rows.append(DetailsDisclosure(["Confirms " + preview.confirmationDigest] + revisions + preview.permissionChanges + preview.configChanges) { [weak self] in self?.fit() })
    let cancel = Button("Cancel") { [weak self] in self?.finish(confirmed: false) }; cancel.keyEquivalent = "\u{1b}"
    let confirm = Button(preview.verb) { [weak self] in self?.finish(confirmed: true) }
    // The sheet opens when its answer arrives, so a Return meant for the list can land here. It may only make a plugin do less:
    // whatever can give access, as an install, Turn on, Undo or a setting, needs a press on the button itself.
    if ["disable", "revoke_permission"].contains(preview.action) { confirm.keyEquivalent = "\r" }
    confirm.isMain = true; confirm.isEnabled = !preview.blocked
    confirm.hasDestructiveAction = preview.action == "remove"
    let actions = NSStackView()
    actions.setViews([cancel, confirm], in: .trailing)
    rows.append(actions)
    column.orientation = .vertical; column.alignment = .leading; column.spacing = 8
    column.translatesAutoresizingMaskIntoConstraints = false
    rows.forEach(column.addArrangedSubview)
    column.setCustomSpacing(12, after: heading); column.setCustomSpacing(16, after: rows[rows.count - 2])
    content.addSubview(column)
    rows.forEach { $0.widthAnchor.constraint(equalTo: column.widthAnchor).isActive = true }
    NSLayoutConstraint.activate([
      column.leadingAnchor.constraint(equalTo: content.leadingAnchor, constant: 20),
      column.widthAnchor.constraint(equalToConstant: Self.width - 40),
      column.topAnchor.constraint(equalTo: content.topAnchor, constant: 20),
    ])
    fit()
  }

  /// The first few of a list and how many it leaves out; Details has them all.
  private static func short(_ lines: [String]) -> [String] {
    lines.count > 5 ? Array(lines.prefix(4)) + ["+\(lines.count - 4) more"] : lines
  }

  /// The sheet is as tall as what it has to say.
  private func fit() {
    column.layoutSubtreeIfNeeded()
    panel.setContentSize(NSSize(width: Self.width, height: ceil(column.fittingSize.height) + 40))
  }

  private func finish(confirmed: Bool) {
    self.confirmed = confirmed
    let code: NSApplication.ModalResponse = confirmed ? .OK : .cancel
    if modalActive || NSApp.modalWindow === panel {
      modalActive = false
      NSApp.stopModal(withCode: code)
    }
  }

  func windowShouldClose(_ sender: NSWindow) -> Bool {
    finish(confirmed: false)
    return false
  }

  func windowWillClose(_ notification: Notification) {
    finish(confirmed: false)
  }

  func runModal(attachedTo window: NSWindow? = nil) -> Bool {
    confirmed = false
    modalActive = true
    let hostWindow = (window?.attachedSheet == nil) ? window : nil
    if let hostWindow { hostWindow.beginSheet(panel) } else { panel.center() }
    let response = NSApp.runModal(for: panel)
    modalActive = false
    hostWindow?.endSheet(panel, returnCode: response)
    panel.orderOut(nil)
    return response == .OK && confirmed
  }
}
