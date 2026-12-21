import AppKit

// MARK: - Typed Wire Models

private func str(_ o: Object, _ k: String, _ d: String = "") -> String { o[k] as? String ?? d }
private func strs(_ o: Object, _ k: String) -> [String] { o[k] as? [String] ?? [] }
private func flag(_ o: Object, _ k: String, _ d: Bool = false) -> Bool { o[k] as? Bool ?? d }

@MainActor private func statusColor(_ status: String) -> NSColor {
  switch status {
  case "active", "ready", "approved": return Ink.mint
  case "error", "unavailable", "rejected", "withdrawn": return Ink.coral
  case "awaiting_approval", "awaiting_env", "degraded", "deprecated", "in_review": return Ink.lavender
  default: return Ink.muted
  }
}

/// One line per lifecycle change, named by the plugin: "Removed · acme-read".
enum PluginLifecycle {
  static let states = ["install": "Installed", "install_local": "Installed", "marketplace_install": "Installed",
                       "enable": "On", "disable": "Off", "remove": "Removed", "update": "Updated", "upgraded": "Updated"]
  static func line(action: String, plugin: String, version: String? = nil) -> String {
    let ver = version.flatMap { $0.isEmpty ? nil : "v\($0)" }
    return [states[action] ?? "Updated", plugin, ver].compactMap { $0 }.filter { !$0.isEmpty }.joined(separator: " · ")
  }
}

enum PluginSourceTab: String, CaseIterable, Sendable {
  case all, bundled, local, user, project, community, mcp
  var title: String { rawValue == "mcp" ? "MCP" : rawValue.capitalized }
}

struct PluginListEntry: Equatable, Sendable {
  let id, version, origin, packaging, scope, statusBadge, readiness, runtimeActivity: String
  let sourceBuckets, roles, toolNames: [String]
  let enabled, ready, canDisable, canRemove, experimental: Bool
  let errorCount: Int
  let refusalReason: String?

  init?(_ r: Object) {
    guard let id = r["id"] as? String, !id.isEmpty else { return nil }
    self.id = id; version = str(r, "version", "0.0.0"); origin = str(r, "origin", "local")
    sourceBuckets = r["source_buckets"] as? [String] ?? [origin]
    packaging = str(r, "packaging", "local_plugin"); scope = str(r, "effective_scope", "run")
    statusBadge = str(r, "status_badge", "disabled"); readiness = str(r, "readiness", "disabled")
    runtimeActivity = str(r, "runtime_activity", "inactive")
    enabled = flag(r, "enabled"); ready = flag(r, "ready"); canDisable = flag(r, "can_disable", true)
    canRemove = flag(r, "can_remove"); experimental = flag(r, "experimental")
    roles = strs(r, "roles"); toolNames = strs(r, "tool_names")
    errorCount = r["error_count"] as? Int ?? 0; refusalReason = r["refusal_reason"] as? String
  }

  var badgeText: String {
    statusBadge == "disabled" ? "Off"
      : statusBadge == "awaiting_approval" ? "Approval"
      : statusBadge == "awaiting_env" ? "Env"
      : statusBadge.replacingOccurrences(of: "_", with: " ").capitalized
  }
  @MainActor var badgeColor: NSColor { statusColor(statusBadge) }
}

struct MarketplaceListingModel: Equatable, Sendable {
  let packageID, version, displayName, sourceKind, status, publisher, digestShort: String
  let workspaceAccess, computeMode: String
  let capabilities, surfaces: [String]
  let compatible, network, publisherVerified: Bool

  init?(_ r: Object) {
    guard let id = r["package_id"] as? String, !id.isEmpty else { return nil }
    packageID = id; version = str(r, "version", "0.0.0"); displayName = str(r, "display_name", id)
    sourceKind = str(r, "source_kind", "community"); status = str(r, "status", "approved")
    let pub = r["publisher"] as? Object
    publisher = pub.flatMap { $0["display_name"] as? String ?? $0["publisher_id"] as? String }
      ?? r["publisher"] as? String ?? str(r, "publisher_id", "community")
    publisherVerified = pub.flatMap { $0["verified"] as? Bool } ?? flag(r, "publisher_verified")
    digestShort = r["content_digest_short"] as? String ?? String(str(r, "content_digest").prefix(12))
    let perms = r["requested_permissions"] as? Object ?? [:]
    workspaceAccess = r["workspace_access"] as? String ?? str(perms, "workspace_access", "read_only")
    network = r["network"] as? Bool ?? flag(perms, "network")
    computeMode = r["compute_mode"] as? String ?? str(perms, "compute_mode", "on_request")
    capabilities = r["capabilities"] as? [String] ?? strs(perms, "capabilities")
    surfaces = strs(r, "surfaces"); compatible = flag(r, "compatible", true)
  }

  var badgeText: String { status.replacingOccurrences(of: "_", with: " ").capitalized }
  @MainActor var badgeColor: NSColor { statusColor(status) }
}

struct AuthorPreviewModel: Equatable, Sendable {
  let proposalID, pluginID, version, status, revisionDigest, prompt, maxComputeExposure: String
  let stagedFiles, tools, triggers, intendedRecipients, requestedCapabilities, wideningReasons: [String]
  let executedPluginCode, paidWorkInitiated: Bool

  init?(_ r: Object) {
    let p = r["review_packet"] as? Object ?? r
    guard let proposalID = p["proposal_id"] as? String ?? r["proposal_id"] as? String,
          let pluginID = p["plugin_id"] as? String ?? r["plugin_id"] as? String else { return nil }
    self.proposalID = proposalID; self.pluginID = pluginID
    version = str(p, "version", "0.1.0"); status = str(r, "status", "preview")
    revisionDigest = p["revision_digest"] as? String ?? str(r, "revision_digest")
    prompt = str(p["brief"] as? Object ?? [:], "prompt")
    maxComputeExposure = str(p, "max_compute_exposure", "on_request")
    stagedFiles = strs(p, "staged_files"); tools = strs(p, "tools")
    triggers = strs(p, "triggers"); intendedRecipients = strs(p, "intended_recipients")
    let perms = p["requested_permissions"] as? Object ?? [:]
    requestedCapabilities = strs(perms, "requested_capabilities"); wideningReasons = strs(perms, "widening_reasons")
    executedPluginCode = flag(p, "executed_plugin_code"); paidWorkInitiated = flag(p, "paid_work_initiated")
  }
}

struct PluginDetailModel: Sendable {
  let entry: PluginListEntry
  let revision: String?
  let contributions: [String: [String]]
  let dependencies, dependents, roleAccess, declaredPermissions, effectivePermissions: [String]
  let configMap: [String: String]
  let configValues, configConflicts, recentAttempts, recoverableErrors, toolAvailability: [String]
  let activeJobsCount: Int

  var canUpdate: Bool { entry.canRemove || entry.origin != "bundled" }

  init?(_ r: Object) {
    guard let itemObj = r["item"] as? Object, let entry = PluginListEntry(itemObj) else { return nil }
    self.entry = entry
    let pluginObj = r["plugin"] as? Object
    let rawRev = (pluginObj?["revision"] as? String)
      ?? ((pluginObj?["package"] as? Object)?["revision"] as? String)
      ?? (r["revision"] as? String)
    revision = rawRev.flatMap { $0.isEmpty ? nil : $0 }
    var contrib: [String: [String]] = [:]
    for (k, list) in r["contributions"] as? [String: [Object]] ?? [:] { contrib[k] = list.compactMap { $0["id"] as? String } }
    contributions = contrib
    dependencies = (r["dependencies"] as? [Object] ?? []).compactMap { d in
      guard let t = d["target"] as? String else { return nil }
      return "\(t)\(flag(d, "optional") ? " (opt)" : "") · \(flag(d, "satisfied", true) ? "ok" : "missing")"
    }
    dependents = strs(r, "dependents")
    roleAccess = (r["role_access"] as? [Object] ?? []).compactMap { role in
      guard let n = role["role"] as? String else { return nil }
      return "\(n) · \(flag(role, "allowed") ? "allow" : str(role, "refusal_reason", "deny")) (grants: \(strs(role, "active_grant_ids").count))"
    }
    let perms = r["permissions"] as? Object ?? [:]
    declaredPermissions = strs(perms, "declared_permissions"); effectivePermissions = strs(perms, "effective_permissions")
    let cfg = r["effective_config"] as? Object ?? [:]; let rawValues = cfg["values"] as? Object ?? [:]
    var map: [String: String] = [:]
    for k in rawValues.keys.sorted() { map[k] = Self.formatConfigValue(rawValues[k]) }
    configMap = map; configValues = map.keys.sorted().map { "\($0) = \(map[$0] ?? "")" }
    configConflicts = (cfg["conflicts"] as? [Object] ?? []).compactMap { c in
      guard let k = c["key"] as? String, let kind = c["kind"] as? String else { return nil }
      return "Conflict · \(k) (\(kind))"
    }
    recentAttempts = (r["recent_attempts"] as? [Object] ?? []).suffix(8).compactMap { a in
      guard let kind = a["kind"] as? String else { return nil }
      let base = "#\(a["seq"] as? Int ?? 0) \(kind)"
      return (a["refusal_code"] as? String).map { "\(base) · \($0)" } ?? base
    }
    recoverableErrors = (r["recoverable_errors"] as? [Object] ?? []).compactMap { e in
      guard let code = e["code"] as? String else { return nil }
      let act = (e["suggested_action"] as? String).map { " [\($0)]" } ?? ""
      return "\(code) (\(str(e, "stage", "runtime")))\(act) · \(str(e, "detail", code))"
    }
    toolAvailability = (r["tool_availability"] as? [Object] ?? []).compactMap { t in
      guard let tid = t["tool_id"] as? String else { return nil }
      return "\(tid) · \(flag(t, "available") ? "available" : str(t, "reason_code", "unavailable"))"
    }
    activeJobsCount = (r["active_jobs"] as? [Object] ?? []).count
  }

  static func formatConfigValue(_ value: Any?) -> String {
    guard let value else { return "" }
    if let n = value as? NSNumber, CFGetTypeID(n) == CFBooleanGetTypeID() { return n.boolValue ? "true" : "false" }
    if let list = value as? [Any] { return "[\(list.map { formatConfigValue($0) }.joined(separator: ", "))]" }
    return String(describing: value)
  }
}

struct BlastRadiusPreviewModel: Sendable {
  let previewID, confirmationDigest, action, pluginID: String
  let currentRevision, candidateRevision: String?
  let affectedRoles, dependentPlugins, activeJobs, permissionChanges, configChanges: [String]
  let blocked: Bool
  let blockerReason: String?

  var versionTransition: String? {
    guard let entry = configChanges.first(where: { $0.hasPrefix("version:") }) else { return nil }
    let raw = String(entry.dropFirst("version:".count))
    let parts = raw.components(separatedBy: "->")
    guard parts.count == 2, !parts[0].isEmpty, !parts[1].isEmpty else { return raw.isEmpty ? nil : raw }
    return "v\(parts[0]) → v\(parts[1])"
  }
  var isUpgrade: Bool { action == "install_local" && (currentRevision != nil || versionTransition != nil) }
  var widensPermissions: Bool { permissionChanges.contains("widening_review_required") }
  var headingTitle: String {
    if isUpgrade { return ["Update", pluginID, versionTransition].compactMap { $0 }.joined(separator: " · ") }
    return "\(action.replacingOccurrences(of: "_", with: " ").capitalized) · \(pluginID)"
  }

  init?(_ r: Object) {
    guard let previewID = r["preview_id"] as? String, let digest = r["confirmation_digest"] as? String,
          let action = r["action"] as? String, let pluginID = r["plugin_id"] as? String else { return nil }
    self.previewID = previewID; confirmationDigest = digest; self.action = action; self.pluginID = pluginID
    let cur = r["current_revision"] as? String
    let cand = r["candidate_revision"] as? String
    currentRevision = cur.flatMap { $0.isEmpty ? nil : $0 }
    candidateRevision = cand.flatMap { $0.isEmpty ? nil : $0 }
    affectedRoles = Self.pairs(r["affected_roles"], key: "role")
    dependentPlugins = Self.pairs(r["dependent_plugins"], key: "plugin_id")
    activeJobs = Self.pairs(r["active_jobs"], key: "job_id")
    permissionChanges = strs(r, "permission_changes"); configChanges = strs(r, "config_changes")
    blocked = flag(r, "blocked"); blockerReason = r["blocker_reason"] as? String
  }

  private static func pairs(_ value: Any?, key: String) -> [String] {
    (value as? [Object] ?? []).compactMap { row in
      guard let lhs = row[key] as? String, let impact = row["impact"] as? String else { return nil }
      return "\(lhs) · \(impact)"
    }
  }
}

@MainActor private func pin(_ child: NSView, inside parent: NSView, h: CGFloat = 0, v: CGFloat = 0) {
  child.translatesAutoresizingMaskIntoConstraints = false; parent.addSubview(child)
  NSLayoutConstraint.activate([child.leadingAnchor.constraint(equalTo: parent.leadingAnchor, constant: h),
                               child.trailingAnchor.constraint(equalTo: parent.trailingAnchor, constant: -h),
                               child.topAnchor.constraint(equalTo: parent.topAnchor, constant: v),
                               child.bottomAnchor.constraint(equalTo: parent.bottomAnchor, constant: -v)])
}
@MainActor private func styledBox(radius: CGFloat, fill: NSColor, border: NSColor) -> NSBox {
  let box = NSBox()
  box.boxType = .custom; box.cornerRadius = radius; box.fillColor = fill
  box.borderColor = border; box.borderWidth = 1; box.contentViewMargins = .zero; return box
}

// MARK: - Blast-Radius Confirmation Sheet

@MainActor final class BlastRadiusConfirmationSheet: NSObject {
  private let panel: NSPanel
  private var confirmed = false
  private let preview: BlastRadiusPreviewModel

  init(preview: BlastRadiusPreviewModel) {
    self.preview = preview
    panel = NSPanel(contentRect: NSRect(x: 0, y: 0, width: 480, height: 390),
                    styleMask: [.titled, .closable], backing: .buffered, defer: true)
    super.init()
    panel.title = preview.blocked ? "Blocked" : (preview.isUpgrade ? "Confirm Update" : "Confirm Change")
    panel.appearance = NSAppearance(named: .darkAqua)
    panel.backgroundColor = Ink.color(0x202024); panel.isReleasedWhenClosed = false
    buildLayout()
  }

  private func monoLine(_ text: String, color: NSColor) -> NSTextField {
    let f = NSTextField(wrappingLabelWithString: text)
    f.font = .monospacedSystemFont(ofSize: 11, weight: .regular)
    f.textColor = color; f.isSelectable = true; return f
  }

  private func buildLayout() {
    guard let content = panel.contentView else { return }
    let heading = label(preview.headingTitle)
    heading.textColor = preview.blocked ? Ink.coral : Ink.paper; heading.isSelectable = true
    var sections: [NSView] = [heading]
    if preview.isUpgrade {
      let compat = label(preview.widensPermissions ? "Permission widening" : "Compatible", secondary: true)
      compat.textColor = preview.widensPermissions ? Ink.coral : Ink.mint
      sections.append(compat)
    }
    sections.append(monoLine("Digest \(preview.confirmationDigest)", color: Ink.muted))
    if let candidate = preview.candidateRevision {
      let pkgLine = preview.currentRevision.flatMap { $0 != candidate ? "Package \(candidate) (from \($0.prefix(12)))" : nil }
        ?? "Package \(candidate)"
      sections.append(monoLine(pkgLine, color: Ink.muted))
    }
    if let reason = preview.blockerReason, preview.blocked {
      let blocker = label("Blocked · \(reason)"); blocker.textColor = Ink.coral; sections.append(blocker)
    }
    sections += [impactBox("Roles", preview.affectedRoles), impactBox("Dependents", preview.dependentPlugins), impactBox("Active jobs", preview.activeJobs)]
    if !preview.permissionChanges.isEmpty { sections.append(impactBox("Permissions", preview.permissionChanges)) }
    if !preview.configChanges.isEmpty { sections.append(impactBox("Settings", preview.configChanges)) }
    let cancel = Button("Cancel") { [weak self] in self?.finish(confirmed: false) }; cancel.keyEquivalent = "\u{1b}"
    let confirmTitle = preview.isUpgrade ? "Confirm Update" : "Confirm"
    let confirm = Button(confirmTitle) { [weak self] in self?.finish(confirmed: true) }
    confirm.keyEquivalent = "\r"; confirm.isEnabled = !preview.blocked
    sections.append(stack([NSView(), cancel, confirm], spacing: 8))
    let column = stack(sections, vertical: true, spacing: 8); pin(column, inside: content, h: 18, v: 14)
    sections.forEach { $0.widthAnchor.constraint(equalTo: column.widthAnchor).isActive = true }
  }

  private func impactBox(_ title: String, _ items: [String]) -> NSView {
    let box = styledBox(radius: 8, fill: Ink.color(0x28282d), border: Ink.color(0xffffff, 0.1))
    let header = label("\(title) (\(items.count))", secondary: true); header.textColor = Ink.lavender
    let body = NSTextField(wrappingLabelWithString: items.isEmpty ? "None" : items.prefix(4).joined(separator: "\n"))
    body.font = .monospacedSystemFont(ofSize: 11.5, weight: .regular); body.textColor = items.isEmpty ? Ink.muted : Ink.paper
    if let c = box.contentView { pin(stack([header, body], vertical: true, spacing: 3), inside: c, h: 10, v: 6) }
    return box
  }

  private func finish(confirmed: Bool) {
    self.confirmed = confirmed
    let code: NSApplication.ModalResponse = confirmed ? .OK : .cancel
    NSApp.stopModal(withCode: code)
  }

  func runModal(attachedTo window: NSWindow? = nil) -> Bool {
    confirmed = false
    if let window { window.beginSheet(panel) } else { panel.center() }
    let response = NSApp.runModal(for: panel)
    window?.endSheet(panel, returnCode: response)
    panel.orderOut(nil)
    return response == .OK && confirmed
  }
}

// MARK: - Plugins View Controller

/// Native AppKit Plugins inspector, settings editor, grant selector, marketplace, and author preview.
@MainActor
final class PluginsViewController: NSViewController, NSTableViewDataSource, NSTableViewDelegate, NSSearchFieldDelegate {
  static let grantRoles = ["owner", "core", "manager", "advisor", "visualizer", "subagent"]
  static let grantActions = ["invoke", "read", "write", "network", "subscribe"]
  static let configLayers = ["project", "user", "session"]

  var onInspect: ((String) -> Void)?
  var onPreviewMutation: ((String, String, Object) -> Void)?
  var onCommitMutation: ((BlastRadiusPreviewModel) -> Void)?
  var onDeclineMutation: ((BlastRadiusPreviewModel) -> Void)?
  var onFilterChanged: ((PluginSourceTab, String) -> Void)?
  var onDismiss: (() -> Void)?
  var onResearchToggle: ((ResearchEntryKind, Bool) -> Void)?
  var onMarketplaceRequest: ((String, Object) -> Void)?
  var onAuthorRequest: ((String, Object) -> Void)?
  var selectUpdateSource: ((PluginDetailModel) -> String?)?
  var presentConfirmation: ((BlastRadiusPreviewModel) -> Bool)?

  private(set) var researchState = ResearchSidebarState()
  private(set) var revision = 0
  private(set) var activeSource: PluginSourceTab = .all
  private(set) var searchQuery = ""
  private(set) var entries: [PluginListEntry] = []
  private(set) var selectedPluginID: String?
  private(set) var activeDetail: PluginDetailModel?
  private(set) var isEditingSettings = false
  private(set) var marketplaceState = "", marketplaceStatusLabel = ""
  private(set) var marketplaceListings: [MarketplaceListingModel] = []
  private(set) var selectedMarketplaceListing: MarketplaceListingModel?
  private(set) var isAuthoring = false
  private(set) var activeAuthorPreview: AuthorPreviewModel?
  private var allEntries: [PluginListEntry] = [], settingsInitialMap: [String: String] = [:], pendingMarketplaceVersion: String?, pendingUpdateTargetID: String?

  let grantRolePopup = NSPopUpButton(frame: .zero, pullsDown: false), grantActionPopup = NSPopUpButton(frame: .zero, pullsDown: false)
  let settingsLayerPopup = NSPopUpButton(frame: .zero, pullsDown: false)
  let settingsEditorField = NSTextField(), authorPromptField = NSTextField(), authorPluginIDField = NSTextField()

  private let researchGroupStack = NSStackView()
  private let sourceTabs = NSSegmentedControl(labels: PluginSourceTab.allCases.map(\.title), trackingMode: .selectOne, target: nil, action: nil)
  private let searchField = NSSearchField(), revisionBadge = label("r0", secondary: true)
  private let listScroll = NSScrollView(), tableView = NSTableView(), emptyListLabel = label("No plugins", secondary: true)
  private let detailScroll = NSScrollView(), detailStack = NSStackView(), statusBanner = label("", secondary: true)

  private func smallButton(_ title: String, _ action: @escaping () -> Void) -> Button { let b = Button(title, action); b.controlSize = .small; return b }
  private lazy var toggleButton = smallButton("Enable") { [weak self] in self?.requestToggle() }
  private lazy var updateButton: Button = {
    let b = smallButton("Update") { [weak self] in self?.requestUpdate() }
    b.refusesFirstResponder = false; b.setAccessibilityIdentifier("plugin.action.update"); return b
  }()
  private lazy var grantButton = smallButton("Grant") { [weak self] in self?.requestGrant() }
  private lazy var revokeButton = smallButton("Revoke") { [weak self] in self?.requestRevoke() }
  private lazy var removeButton = smallButton("Remove") { [weak self] in self?.requestRemove() }
  private lazy var installButton = smallButton("Install…") { [weak self] in self?.requestInstallLocal() }
  private lazy var createButton = smallButton("Create…") { [weak self] in self?.beginAuthoring() }
  private lazy var editSettingsButton = smallButton("Edit") { [weak self] in self?.beginSettingsEdit() }
  private lazy var saveSettingsButton = smallButton("Save") { [weak self] in self?.saveSettingsEdit() }
  private lazy var cancelSettingsButton = smallButton("Cancel") { [weak self] in self?.cancelSettingsEdit() }
  private lazy var marketplaceInstallButton = smallButton("Install") { [weak self] in self?.requestMarketplaceInstall() }
  private lazy var authorPreviewButton = smallButton("Preview") { [weak self] in self?.requestAuthorPreview() }
  private lazy var authorProposeButton = smallButton("Propose") { [weak self] in self?.requestAuthorPropose() }
  private lazy var authorCancelButton = smallButton("Cancel") { [weak self] in self?.cancelAuthoring() }

  var selectedGrantRole: String { grantRolePopup.titleOfSelectedItem ?? "owner" }
  var selectedGrantAction: String { grantActionPopup.titleOfSelectedItem ?? "invoke" }
  var selectedSettingsLayer: String { settingsLayerPopup.titleOfSelectedItem ?? "project" }

  var visibleMarketplaceListings: [MarketplaceListingModel] {
    guard activeSource == .community else { return [] }
    let installedIDs = Set(entries.map(\.id))
    let needle = searchQuery.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    return marketplaceListings.filter { item in
      guard !installedIDs.contains(item.packageID) else { return false }
      return needle.isEmpty || ([item.packageID, item.displayName, item.publisher, item.status] + item.capabilities)
        .contains { $0.lowercased().contains(needle) }
    }
  }

  override func loadView() {
    let root = NSView(frame: NSRect(x: 0, y: 0, width: 820, height: 540))
    root.wantsLayer = true; root.layer?.backgroundColor = Ink.color(0x1d1d21).cgColor; view = root
    configureControls(); layoutViews(); renderEmptyDetail()
  }

  private func configurePopup(_ p: NSPopUpButton, items: [String], accessibility: String) {
    p.removeAllItems(); p.addItems(withTitles: items); p.selectItem(at: 0)
    p.controlSize = .small; p.font = .systemFont(ofSize: 11); p.setAccessibilityLabel(accessibility)
  }
  private func configureInput(_ f: NSTextField, placeholder: String, accessibility: String, multiline: Bool = false) {
    f.placeholderString = placeholder; f.font = .monospacedSystemFont(ofSize: 11.5, weight: .regular)
    f.textColor = Ink.paper; f.backgroundColor = Ink.color(0x28282d); f.drawsBackground = true
    f.isBezeled = true; f.isEditable = true; f.isSelectable = true
    f.usesSingleLineMode = !multiline; f.lineBreakMode = multiline ? .byWordWrapping : .byTruncatingTail
    f.setAccessibilityLabel(accessibility)
  }
  private func configureScroll(_ s: NSScrollView, document: NSView) {
    s.documentView = document; s.drawsBackground = false; s.hasVerticalScroller = true
    s.autohidesScrollers = true; s.borderType = .noBorder
  }
  private func configureControls() {
    sourceTabs.selectedSegment = 0; sourceTabs.segmentStyle = .rounded; sourceTabs.target = self
    sourceTabs.action = #selector(sourceTabSelected); sourceTabs.setAccessibilityLabel("Plugin sources")
    searchField.placeholderString = "Search"; searchField.delegate = self
    searchField.sendsSearchStringImmediately = true; searchField.setAccessibilityLabel("Search plugins")
    revisionBadge.textColor = Ink.muted; revisionBadge.font = .monospacedSystemFont(ofSize: 11, weight: .medium)
    let col = NSTableColumn(identifier: NSUserInterfaceItemIdentifier("plugin"))
    col.resizingMask = .autoresizingMask; tableView.addTableColumn(col); tableView.headerView = nil
    tableView.backgroundColor = .clear; tableView.rowHeight = 42; tableView.selectionHighlightStyle = .regular
    tableView.dataSource = self; tableView.delegate = self; tableView.setAccessibilityLabel("Plugin list")
    configureScroll(listScroll, document: tableView); emptyListLabel.textColor = Ink.muted; emptyListLabel.alignment = .center
    detailStack.orientation = .vertical; detailStack.alignment = .leading; detailStack.spacing = 10
    let detailDoc = FlippedContainerView(); detailDoc.translatesAutoresizingMaskIntoConstraints = false
    pin(detailStack, inside: detailDoc, h: 14, v: 12); configureScroll(detailScroll, document: detailDoc)
    detailDoc.widthAnchor.constraint(equalTo: detailScroll.contentView.widthAnchor).isActive = true
    configurePopup(grantRolePopup, items: Self.grantRoles, accessibility: "Grant role")
    configurePopup(grantActionPopup, items: Self.grantActions, accessibility: "Grant action")
    configurePopup(settingsLayerPopup, items: Self.configLayers, accessibility: "Settings layer")
    configureInput(settingsEditorField, placeholder: "key = value", accessibility: "Plugin settings", multiline: true)
    configureInput(authorPromptField, placeholder: "Brief", accessibility: "Plugin brief", multiline: true)
    configureInput(authorPluginIDField, placeholder: "Plugin ID", accessibility: "Plugin ID")
    statusBanner.textColor = Ink.lavender
    statusBanner.isSelectable = true
  }
  private func layoutViews() {
    let title = label("Plugins"); title.font = WorkspaceType.reading(15); title.textColor = Ink.paper
    let done = smallButton("Done") { [weak self] in self?.onDismiss?() }
    let topBar = stack([title, revisionBadge, NSView(), createButton, installButton, done], spacing: 8)
    let filterBar = stack([sourceTabs, searchField], spacing: 10); searchField.widthAnchor.constraint(equalToConstant: 210).isActive = true
    let listBox = makeCard(containing: listScroll); emptyListLabel.translatesAutoresizingMaskIntoConstraints = false
    if let c = listBox.contentView {
      c.addSubview(emptyListLabel)
      NSLayoutConstraint.activate([emptyListLabel.centerXAnchor.constraint(equalTo: c.centerXAnchor),
                                   emptyListLabel.centerYAnchor.constraint(equalTo: c.centerYAnchor)])
    }
    listBox.widthAnchor.constraint(equalToConstant: 270).isActive = true
    let detailBox = makeCard(containing: detailScroll), split = stack([listBox, detailBox], spacing: 12)
    split.alignment = .top
    listBox.heightAnchor.constraint(equalTo: split.heightAnchor).isActive = true
    detailBox.heightAnchor.constraint(equalTo: split.heightAnchor).isActive = true
    researchGroupStack.orientation = .horizontal; researchGroupStack.alignment = .centerY
    researchGroupStack.spacing = 8; researchGroupStack.isHidden = true
    let rows: [NSView] = [topBar, researchGroupStack, filterBar, split, stack([statusBanner, NSView()], spacing: 8)]
    let rootStack = stack(rows, vertical: true, spacing: 12); pin(rootStack, inside: view, h: 16, v: 13)
    rows.forEach { $0.widthAnchor.constraint(equalTo: rootStack.widthAnchor).isActive = true }
  }
  private func makeCard(containing child: NSView) -> NSBox {
    let box = styledBox(radius: 10, fill: Ink.color(0x232328), border: Ink.color(0xffffff, 0.09))
    if let c = box.contentView { pin(child, inside: c) }; return box
  }

  // MARK: - Live Snapshot, Marketplace, Authoring & Cross-Client Sync

  func applyResearchState(_ state: ResearchSidebarState) {
    researchState = state
    researchGroupStack.arrangedSubviews.forEach { researchGroupStack.removeArrangedSubview($0); $0.removeFromSuperview() }
    let items = state.installedLiteEntries; researchGroupStack.isHidden = items.isEmpty
    guard !items.isEmpty else { return }
    let heading = label("Research", secondary: true); heading.textColor = Ink.lavender
    researchGroupStack.addArrangedSubview(heading)
    for kind in items {
      let enabled = state.isEnabled(kind)
      let t = smallButton("\(kind.pickerTitle) · \(enabled ? "Enabled" : "Disabled")") { [weak self] in self?.onResearchToggle?(kind, !enabled) }
      t.setAccessibilityLabel(kind.pickerTitle); researchGroupStack.addArrangedSubview(t)
    }
    researchGroupStack.addArrangedSubview(NSView())
  }

  private func updateListChrome() {
    let total = entries.count + visibleMarketplaceListings.count
    revisionBadge.stringValue = "r\(revision) · \(total)"; tableView.reloadData()
    emptyListLabel.isHidden = total > 0; emptyListLabel.stringValue = searchQuery.isEmpty ? "No plugins" : "No matches"
  }

  private func matchesSelection(_ entry: PluginListEntry) -> Bool {
    guard entry.id == selectedPluginID, let selected = entries.first(where: { $0.id == entry.id })
    else { return false }
    return selected.version == entry.version && selected.enabled == entry.enabled
  }

  private func clearInstalledDetail() {
    activeDetail = nil
    isEditingSettings = false
    if !isAuthoring { renderEmptyDetail() }
  }

  func applySnapshot(_ payload: Object) {
    if let rev = payload["revision"] as? Int { revision = rev }
    let previous = selectedPluginID
    allEntries = (payload["items"] as? [Object] ?? []).compactMap(PluginListEntry.init)
    entries = filterLocally(allEntries)
    // An upgrade can retain the ID while invalidating every displayed action.
    if let detail = activeDetail, !matchesSelection(detail.entry) { clearInstalledDetail() }
    updateListChrome()
    if let previous, let idx = entries.firstIndex(where: { $0.id == previous }) {
      selectedPluginID = previous; selectedMarketplaceListing = nil
      tableView.selectRowIndexes(IndexSet(integer: idx), byExtendingSelection: false)
      if activeDetail == nil { onInspect?(previous) }
    } else if let first = entries.first {
      selectedPluginID = first.id; selectedMarketplaceListing = nil
      tableView.selectRowIndexes(IndexSet(integer: 0), byExtendingSelection: false); onInspect?(first.id)
    } else if let firstCatalog = visibleMarketplaceListings.first {
      selectedPluginID = nil; activeDetail = nil; selectedMarketplaceListing = firstCatalog
      tableView.selectRowIndexes(IndexSet(integer: 0), byExtendingSelection: false)
      if !isAuthoring { renderMarketplaceDetail(firstCatalog) }
    } else {
      selectedPluginID = nil; activeDetail = nil; selectedMarketplaceListing = nil
      if !isAuthoring { renderEmptyDetail() }
    }
  }

  func applyPluginsChanged(_ event: Object) {
    if let snap = event["snapshot"] as? Object { applySnapshot(snap) }
    if let rev = event["revision"] as? Int { revision = rev }
    statusBanner.stringValue = PluginLifecycle.line(action: str(event, "action"), plugin: str(event, "plugin_id"))
    if let focused = selectedPluginID { onInspect?(focused) }
  }
  func applyDetail(_ payload: Object) {
    // An inspection can finish after selection, removal or an in-place upgrade.
    guard let model = PluginDetailModel(payload), matchesSelection(model.entry) else { return }
    if activeDetail?.entry.id != model.entry.id { isEditingSettings = false }
    activeDetail = model; selectedMarketplaceListing = nil; isAuthoring = false; renderDetail(model)
  }
  func applyMarketplaceCatalog(_ payload: Object) {
    marketplaceState = str(payload, "state"); marketplaceStatusLabel = str(payload, "status_label")
    marketplaceListings = (payload["listings"] as? [Object] ?? []).compactMap(MarketplaceListingModel.init)
    if !marketplaceStatusLabel.isEmpty { statusBanner.stringValue = marketplaceStatusLabel }
    updateListChrome()
    let hasValidInstalled = selectedPluginID.map { id in entries.contains { $0.id == id } } ?? false
    if activeSource == .community, !hasValidInstalled, let first = visibleMarketplaceListings.first {
      selectedPluginID = nil; activeDetail = nil; selectedMarketplaceListing = first
      tableView.selectRowIndexes(IndexSet(integer: entries.count), byExtendingSelection: false)
      if !isAuthoring { renderMarketplaceDetail(first) }
    }
  }
  func applyMarketplaceDetail(_ payload: Object) {
    guard let model = MarketplaceListingModel(payload["card"] as? Object ?? payload["listing"] as? Object ?? payload) else { return }
    selectedMarketplaceListing = model; isAuthoring = false; renderMarketplaceDetail(model)
  }
  func applyAuthorPreview(_ payload: Object) {
    guard let model = AuthorPreviewModel(payload) else { return }
    activeAuthorPreview = model; isAuthoring = true
    statusBanner.stringValue = "\(model.status.capitalized) · \(model.pluginID)"; renderAuthorView()
  }
  func applyCommitResult(_ result: Object) {
    let receipt = result["receipt"] as? Object
    let action = str(result, "status", str(result, "action"))
    let pid = str(result, "plugin_id", str(receipt ?? [:], "plugin_id"))
    let ver = receipt?["version"] as? String
    if !action.isEmpty || !pid.isEmpty {
      statusBanner.stringValue = PluginLifecycle.line(action: action, plugin: pid, version: ver)
    }
  }
  func presentBlastRadiusPreview(_ payload: Object) {
    let expectedTarget = pendingUpdateTargetID; pendingUpdateTargetID = nil
    guard let model = BlastRadiusPreviewModel(payload) else { return }
    if let expectedTarget, model.action == "install_local", model.pluginID != expectedTarget {
      statusBanner.stringValue = "Package mismatch · \(model.pluginID)"
      onDeclineMutation?(model); return
    }
    let confirmed = presentConfirmation?(model) ?? BlastRadiusConfirmationSheet(preview: model).runModal(attachedTo: view.window)
    guard confirmed else {
      statusBanner.stringValue = "Cancelled"
      if model.action != "marketplace_install" { onDeclineMutation?(model) }
      return
    }
    if model.action == "marketplace_install" {
      onMarketplaceRequest?("install", [
        "operation": "install", "package_id": model.pluginID,
        "version": payload["version"] as? String ?? pendingMarketplaceVersion ?? "",
        "confirm": true, "expected_digest": model.confirmationDigest,
      ])
    } else { onCommitMutation?(model) }
  }
  private func filterLocally(_ items: [PluginListEntry]) -> [PluginListEntry] {
    let needle = searchQuery.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    return items.filter { e in
      (activeSource == .all || e.sourceBuckets.contains(activeSource.rawValue))
        && (needle.isEmpty || ([e.id, e.origin, e.scope, e.statusBadge] + e.toolNames + e.roles).contains { $0.lowercased().contains(needle) })
    }
  }

  // MARK: - Detail, Settings Editor, Marketplace & Author Rendering

  private func clearDetail() { detailStack.arrangedSubviews.forEach { detailStack.removeArrangedSubview($0); $0.removeFromSuperview() } }
  private func renderEmptyDetail() {
    clearDetail(); let empty = label("No selection", secondary: true); empty.textColor = Ink.muted; detailStack.addArrangedSubview(empty)
  }

  private func addHeader(_ text: String, badge: String, color: NSColor, meta: String) {
    let title = label(text); title.font = WorkspaceType.reading(15); title.textColor = Ink.paper
    title.isSelectable = true
    let header = stack([title, NSView(), badgePill(badge, color: color)], spacing: 8)
    detailStack.addArrangedSubview(header); header.widthAnchor.constraint(equalTo: detailStack.widthAnchor).isActive = true
    let sub = label(meta, secondary: true); sub.textColor = Ink.muted; detailStack.addArrangedSubview(sub)
  }

  private func renderDetail(_ detail: PluginDetailModel) {
    clearDetail(); let e = detail.entry
    let metaParts = [e.origin, e.scope, e.readiness, e.runtimeActivity, detail.revision.map { String($0.prefix(12)) }]
      .compactMap { $0 }.filter { !$0.isEmpty }
    addHeader("\(e.id)  v\(e.version)", badge: e.badgeText, color: e.badgeColor, meta: metaParts.joined(separator: " · "))
    if let rev = detail.revision {
      let digestLine = label("Digest \(rev)", secondary: true)
      digestLine.font = .monospacedSystemFont(ofSize: 11, weight: .regular)
      digestLine.textColor = Ink.muted; digestLine.isSelectable = true
      detailStack.addArrangedSubview(digestLine)
    }
    toggleButton.title = e.enabled ? "Disable" : "Enable"
    toggleButton.isEnabled = e.enabled ? e.canDisable : true; removeButton.isEnabled = e.canRemove
    updateButton.isEnabled = detail.canUpdate
    updateButton.setAccessibilityLabel("Update " + e.id)
    updateButton.setAccessibilityTitle("Update " + e.id)
    updateButton.toolTip = "Update " + e.id
    detailStack.addArrangedSubview(stack([toggleButton, updateButton, removeButton], spacing: 6))
    detailStack.addArrangedSubview(stack([grantRolePopup, grantActionPopup, grantButton, revokeButton], spacing: 6))

    addSection("Contributions", lines: detail.contributions.keys.sorted().map { "\($0): \((detail.contributions[$0] ?? []).joined(separator: ", "))" } + detail.toolAvailability)
    addSection("Dependencies", lines: detail.dependencies + (detail.dependents.isEmpty ? [] : ["Dependents: \(detail.dependents.joined(separator: ", "))"]))
    addSection("Role Access & Permissions", lines: [
      "Declared: \(detail.declaredPermissions.isEmpty ? "none" : detail.declaredPermissions.joined(separator: ", "))",
      "Effective: \(detail.effectivePermissions.isEmpty ? "none" : detail.effectivePermissions.joined(separator: ", "))",
    ] + detail.roleAccess)
    renderSettingsSection(detail)
    addSection("Activity", lines: detail.recentAttempts.isEmpty ? ["No activity"] : detail.recentAttempts)
    if !detail.recoverableErrors.isEmpty { addSection("Errors", lines: detail.recoverableErrors, accent: Ink.coral) }
  }

  private func renderSettingsSection(_ detail: PluginDetailModel) {
    let heading = label("Settings", secondary: true); heading.textColor = Ink.lavender
    let bar = stack(isEditingSettings ? [heading, NSView(), settingsLayerPopup, cancelSettingsButton, saveSettingsButton]
                    : [heading, NSView(), editSettingsButton], spacing: 6)
    detailStack.addArrangedSubview(bar); bar.widthAnchor.constraint(equalTo: detailStack.widthAnchor).isActive = true
    if isEditingSettings {
      detailStack.addArrangedSubview(settingsEditorField)
      settingsEditorField.widthAnchor.constraint(equalTo: detailStack.widthAnchor).isActive = true
      settingsEditorField.heightAnchor.constraint(greaterThanOrEqualToConstant: 72).isActive = true
      if !detail.configConflicts.isEmpty { addBodyLines(detail.configConflicts) }
    } else { addBodyLines(detail.configValues + detail.configConflicts) }
  }
  private func renderMarketplaceDetail(_ m: MarketplaceListingModel) {
    clearDetail()
    let meta = "\(m.publisher) (\(m.publisherVerified ? "verified" : "unverified")) · \(m.sourceKind) · \(m.compatible ? "compatible" : "incompatible") · \(m.digestShort)"
    addHeader("\(m.displayName)  v\(m.version)", badge: m.badgeText, color: m.badgeColor, meta: meta)
    marketplaceInstallButton.isEnabled = m.status == "approved" || m.status == "deprecated"
    detailStack.addArrangedSubview(stack([marketplaceInstallButton], spacing: 6))
    addSection("Marketplace", lines: [
      "Capabilities: \(m.capabilities.isEmpty ? "none" : m.capabilities.joined(separator: ", "))",
      "Workspace: \(m.workspaceAccess) · Network: \(m.network ? "enabled" : "disabled") · Compute: \(m.computeMode)",
      "Surfaces: \(m.surfaces.isEmpty ? "none" : m.surfaces.joined(separator: ", "))",
    ])
  }
  private func renderAuthorView() {
    clearDetail()
    if let p = activeAuthorPreview {
      let meta = "\(p.revisionDigest.prefix(12)) · \(p.executedPluginCode ? "Executed" : "Zero exec") · \(p.paidWorkInitiated ? "Paid" : "Zero spend") · \(p.maxComputeExposure)"
      addHeader("\(p.pluginID)  v\(p.version)", badge: p.status.capitalized, color: p.status == "staged" ? Ink.mint : Ink.lavender, meta: meta)
      authorProposeButton.isEnabled = p.status != "staged"; authorCancelButton.title = "Close"
      detailStack.addArrangedSubview(stack([authorProposeButton, authorCancelButton], spacing: 6))
      addSection("Files", lines: p.stagedFiles)
      addSection("Permissions", lines: p.requestedCapabilities + p.wideningReasons)
      let hooks = (p.tools.isEmpty ? [] : ["Tools: \(p.tools.joined(separator: ", "))"])
        + (p.triggers.isEmpty ? [] : ["Triggers: \(p.triggers.joined(separator: ", "))"])
        + (p.intendedRecipients.isEmpty ? [] : ["Roles: \(p.intendedRecipients.joined(separator: ", "))"])
      addSection("Tools & Triggers", lines: hooks)
    } else {
      let title = label("New Plugin"); title.font = WorkspaceType.reading(15); title.textColor = Ink.paper
      detailStack.addArrangedSubview(title); detailStack.addArrangedSubview(authorPromptField)
      authorPromptField.widthAnchor.constraint(equalTo: detailStack.widthAnchor).isActive = true
      authorPromptField.heightAnchor.constraint(greaterThanOrEqualToConstant: 64).isActive = true
      detailStack.addArrangedSubview(authorPluginIDField)
      authorPluginIDField.widthAnchor.constraint(equalTo: detailStack.widthAnchor).isActive = true
      authorCancelButton.title = "Cancel"
      detailStack.addArrangedSubview(stack([authorPreviewButton, authorCancelButton], spacing: 6))
    }
  }

  private func addSection(_ title: String, lines: [String], accent: NSColor? = nil) {
    let heading = label(title, secondary: true); heading.textColor = accent ?? Ink.lavender
    detailStack.addArrangedSubview(heading); addBodyLines(lines)
  }
  private func addBodyLines(_ lines: [String]) {
    let body = NSTextField(wrappingLabelWithString: lines.isEmpty ? "None" : lines.joined(separator: "\n"))
    body.font = .monospacedSystemFont(ofSize: 11.5, weight: .regular); body.textColor = lines.isEmpty ? Ink.muted : Ink.paper
    detailStack.addArrangedSubview(body); body.widthAnchor.constraint(equalTo: detailStack.widthAnchor).isActive = true
  }
  private func badgePill(_ text: String, color: NSColor) -> NSView {
    let pill = styledBox(radius: 6, fill: color.withAlphaComponent(0.16), border: color.withAlphaComponent(0.45))
    let lbl = NSTextField(labelWithString: text); lbl.font = .systemFont(ofSize: 10.5, weight: .semibold); lbl.textColor = color
    if let c = pill.contentView { pin(lbl, inside: c, h: 6, v: 2) }; return pill
  }

  // MARK: - Settings Parsing & Actions

  static func parseSettingsLines(_ text: String) -> Object? {
    var result: Object = [:]
    for rawLine in text.split(whereSeparator: \.isNewline) {
      let line = rawLine.trimmingCharacters(in: .whitespacesAndNewlines)
      if line.isEmpty || line.hasPrefix("#") { continue }
      guard let eq = line.firstIndex(of: "=") else { return nil }
      let key = line[..<eq].trimmingCharacters(in: .whitespacesAndNewlines)
      guard !key.isEmpty else { return nil }
      result[key] = parseConfigScalar(line[line.index(after: eq)...].trimmingCharacters(in: .whitespacesAndNewlines))
    }
    return result.isEmpty ? nil : result
  }

  private static func parseConfigScalar(_ raw: String) -> Any {
    let lower = raw.lowercased()
    if lower == "true" { return true }; if lower == "false" { return false }
    if let i = Int(raw) { return i }; if raw.contains("."), let d = Double(raw) { return d }
    if raw.hasPrefix("["), raw.hasSuffix("]") {
      let inner = raw.dropFirst().dropLast().trimmingCharacters(in: .whitespacesAndNewlines)
      return inner.isEmpty ? [String]() : inner.split(separator: ",").map {
        $0.trimmingCharacters(in: .whitespacesAndNewlines).trimmingCharacters(in: CharacterSet(charactersIn: "\"'"))
      }
    }
    if (raw.hasPrefix("\"") && raw.hasSuffix("\"")) || (raw.hasPrefix("'") && raw.hasSuffix("'")), raw.count >= 2 {
      return String(raw.dropFirst().dropLast())
    }
    return raw
  }

  func beginSettingsEdit() {
    guard let detail = activeDetail else { return }
    isEditingSettings = true; settingsInitialMap = detail.configMap
    settingsEditorField.stringValue = detail.configValues.joined(separator: "\n"); renderDetail(detail)
  }
  func cancelSettingsEdit() { isEditingSettings = false; if let d = activeDetail { renderDetail(d) } }
  func saveSettingsEdit() {
    guard let detail = activeDetail else { return }
    guard let parsed = Self.parseSettingsLines(settingsEditorField.stringValue) else { statusBanner.stringValue = "Invalid settings"; return }
    var changed: Object = [:]
    for (k, v) in parsed where settingsInitialMap[k] != PluginDetailModel.formatConfigValue(v) { changed[k] = v }
    isEditingSettings = false
    onPreviewMutation?("configure", detail.entry.id, ["layer": selectedSettingsLayer, "settings": changed.isEmpty ? parsed : changed])
  }

  private func refreshFilter() {
    entries = filterLocally(allEntries)
    if let sel = selectedPluginID, !entries.contains(where: { $0.id == sel }) {
      selectedPluginID = nil
      clearInstalledDetail()
    }
    onFilterChanged?(activeSource, searchQuery); updateListChrome()
    if activeSource == .community { requestMarketplaceBrowse() }
  }
  func selectSource(_ tab: PluginSourceTab) {
    if let idx = PluginSourceTab.allCases.firstIndex(of: tab) { sourceTabs.selectedSegment = idx }
    activeSource = tab; refreshFilter()
  }
  func setSearchQuery(_ query: String) { searchField.stringValue = query; searchQuery = query; refreshFilter() }
  @objc private func sourceTabSelected() {
    if PluginSourceTab.allCases.indices.contains(sourceTabs.selectedSegment) { selectSource(PluginSourceTab.allCases[sourceTabs.selectedSegment]) }
  }
  func controlTextDidChange(_ obj: Notification) {
    guard (obj.object as? NSSearchField) === searchField else { return }
    searchQuery = searchField.stringValue; refreshFilter()
  }

  func requestMarketplaceBrowse() {
    let q = searchQuery.trimmingCharacters(in: .whitespacesAndNewlines)
    if q.isEmpty { onMarketplaceRequest?("browse", ["operation": "browse", "source_kind": "community"]) }
    else { onMarketplaceRequest?("search", ["operation": "search", "query": q, "source_kind": "community"]) }
  }
  func requestMarketplaceInstall() {
    guard let m = selectedMarketplaceListing else { return }
    pendingMarketplaceVersion = m.version
    onMarketplaceRequest?("install", ["operation": "install", "package_id": m.packageID, "version": m.version, "confirm": false])
  }
  func beginAuthoring() { isAuthoring = true; activeAuthorPreview = nil; renderAuthorView() }
  func cancelAuthoring() {
    isAuthoring = false; activeAuthorPreview = nil
    if let d = activeDetail { renderDetail(d) } else if let m = selectedMarketplaceListing { renderMarketplaceDetail(m) } else { renderEmptyDetail() }
  }
  func requestAuthorPreview() {
    let prompt = authorPromptField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !prompt.isEmpty else { statusBanner.stringValue = "Prompt required"; return }
    var params: Object = ["operation": "preview", "prompt": prompt]
    let pid = authorPluginIDField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
    if !pid.isEmpty { params["plugin_id"] = pid }
    onAuthorRequest?("preview", params)
  }
  func requestAuthorPropose() {
    guard let p = activeAuthorPreview else { return }
    onAuthorRequest?("propose", ["operation": "propose", "prompt": p.prompt, "plugin_id": p.pluginID, "client": "desktop"])
  }

  func requestToggle() { guard let d = activeDetail else { return }; onPreviewMutation?(d.entry.enabled ? "disable" : "enable", d.entry.id, [:]) }
  func requestUpdate(source: String? = nil) {
    guard let d = activeDetail, d.canUpdate else { return }
    let chosen: String?
    if let source { chosen = source }
    else if let picker = selectUpdateSource { chosen = picker(d) }
    else {
      let p = NSOpenPanel(); p.canChooseFiles = true; p.canChooseDirectories = true
      p.allowsMultipleSelection = false; p.prompt = "Update"
      chosen = p.runModal() == .OK ? p.url?.path : nil
    }
    guard let raw = chosen?.trimmingCharacters(in: .whitespacesAndNewlines), !raw.isEmpty else { return }
    pendingUpdateTargetID = d.entry.id
    onPreviewMutation?("install_local", d.entry.id, ["source": raw])
  }
  func requestGrant() {
    guard let d = activeDetail else { return }
    var params: Object = ["role": selectedGrantRole, "action_name": selectedGrantAction, "tools": d.entry.toolNames]
    if selectedGrantAction == "network" { params["network_enabled"] = true }
    onPreviewMutation?("grant_permission", d.entry.id, params)
  }
  func requestRevoke() { guard let d = activeDetail else { return }; onPreviewMutation?("revoke_permission", d.entry.id, ["role": selectedGrantRole]) }
  func requestRemove() { guard let d = activeDetail else { return }; onPreviewMutation?("remove", d.entry.id, ["preserve_user_data": true]) }
  private func requestInstallLocal() {
    let d = NSOpenPanel(); d.canChooseFiles = true; d.canChooseDirectories = true; d.allowsMultipleSelection = false; d.prompt = "Install"
    guard d.runModal() == .OK, let url = d.url else { return }
    onPreviewMutation?("install_local", url.lastPathComponent, ["source": url.path])
  }

  func handleKeyDown(_ event: NSEvent) -> Bool {
    switch event.keyCode {
    case 126: moveSelection(delta: -1); return true
    case 125: moveSelection(delta: 1); return true
    case 36: if let id = selectedPluginID { onInspect?(id) }; return true
    case 53: onDismiss?(); return true
    default: return false
    }
  }
  private func selectRowAt(_ row: Int) {
    let catalog = visibleMarketplaceListings
    if entries.indices.contains(row) {
      if selectedPluginID != entries[row].id { clearInstalledDetail() }
      selectedPluginID = entries[row].id; selectedMarketplaceListing = nil; onInspect?(entries[row].id)
    } else {
      let cIdx = row - entries.count
      guard catalog.indices.contains(cIdx) else { return }
      selectedPluginID = nil; activeDetail = nil; selectedMarketplaceListing = catalog[cIdx]
      renderMarketplaceDetail(catalog[cIdx])
      onMarketplaceRequest?("inspect", ["operation": "inspect", "package_id": catalog[cIdx].packageID, "version": catalog[cIdx].version])
    }
  }
  private func moveSelection(delta: Int) {
    let total = entries.count + visibleMarketplaceListings.count
    guard total > 0 else { return }
    let next = max(0, min(total - 1, (tableView.selectedRow >= 0 ? tableView.selectedRow : 0) + delta))
    tableView.selectRowIndexes(IndexSet(integer: next), byExtendingSelection: false)
    tableView.scrollRowToVisible(next); selectRowAt(next)
  }

  func numberOfRows(in tableView: NSTableView) -> Int { entries.count + visibleMarketplaceListings.count }
  func tableViewSelectionDidChange(_ notification: Notification) { selectRowAt(tableView.selectedRow) }

  func tableView(_ tableView: NSTableView, viewFor tableColumn: NSTableColumn?, row: Int) -> NSView? {
    let titleText, subText, badge: String; let color: NSColor
    if entries.indices.contains(row) {
      let e = entries[row]; (titleText, subText, badge, color) = (e.id, "\(e.origin) · v\(e.version)", e.badgeText, e.badgeColor)
    } else {
      let catalog = visibleMarketplaceListings; let cIdx = row - entries.count
      guard catalog.indices.contains(cIdx) else { return nil }
      let m = catalog[cIdx]; (titleText, subText, badge, color) = (m.displayName, "\(m.publisher) · v\(m.version)", m.badgeText, m.badgeColor)
    }
    let cell = NSView(frame: NSRect(x: 0, y: 0, width: 250, height: 40))
    let name = label(titleText); name.font = WorkspaceType.reading(13); name.textColor = Ink.paper
    let sub = label(subText, secondary: true); sub.font = .systemFont(ofSize: 11); sub.textColor = Ink.muted
    let rowStack = stack([stack([name, sub], vertical: true, spacing: 1), NSView(), badgePill(badge, color: color)], spacing: 6)
    rowStack.translatesAutoresizingMaskIntoConstraints = false; cell.addSubview(rowStack)
    NSLayoutConstraint.activate([rowStack.leadingAnchor.constraint(equalTo: cell.leadingAnchor, constant: 8),
                                 rowStack.trailingAnchor.constraint(equalTo: cell.trailingAnchor, constant: -8),
                                 rowStack.centerYAnchor.constraint(equalTo: cell.centerYAnchor)])
    return cell
  }
}

@MainActor private final class FlippedContainerView: NSView { override var isFlipped: Bool { true } }

// MARK: - Plugins Sheet Host (5-line Desktop Integration Entry Point)

@MainActor private final class PluginsSheetPanel: NSPanel {
  var onKeyDownEvent: ((NSEvent) -> Bool)?
  override func sendEvent(_ event: NSEvent) {
    if event.type == .keyDown, onKeyDownEvent?(event) == true { return }
    super.sendEvent(event)
  }
}

@MainActor final class PluginsSheet: NSObject, NSWindowDelegate {
  let controller = PluginsViewController()
  private let panel: PluginsSheetPanel

  override init() {
    panel = PluginsSheetPanel(contentRect: NSRect(x: 0, y: 0, width: 840, height: 560),
                              styleMask: [.titled, .closable, .resizable], backing: .buffered, defer: true)
    super.init()
    panel.title = "Plugins"; panel.appearance = NSAppearance(named: .darkAqua)
    panel.backgroundColor = Ink.color(0x1d1d21); panel.minSize = NSSize(width: 640, height: 420)
    panel.isReleasedWhenClosed = false; panel.delegate = self; panel.contentViewController = controller
    panel.onKeyDownEvent = { [weak self] event in self?.controller.handleKeyDown(event) ?? false }
    controller.onDismiss = { [weak self] in self?.dismiss() }
  }

  func present(from parent: NSWindow? = nil) {
    if let parent { parent.beginSheet(panel) { _ in } } else { panel.center(); panel.makeKeyAndOrderFront(nil) }
  }
  func dismiss() { if let p = panel.sheetParent { p.endSheet(panel) }; panel.orderOut(nil) }
  func applySnapshot(_ payload: Object) { controller.loadViewIfNeeded(); controller.applySnapshot(payload) }
  func applyDetail(_ payload: Object) { controller.loadViewIfNeeded(); controller.applyDetail(payload) }
  func applyPluginsChanged(_ event: Object) { controller.loadViewIfNeeded(); controller.applyPluginsChanged(event) }
  func applyMarketplaceCatalog(_ payload: Object) { controller.loadViewIfNeeded(); controller.applyMarketplaceCatalog(payload) }
  func applyMarketplaceDetail(_ payload: Object) { controller.loadViewIfNeeded(); controller.applyMarketplaceDetail(payload) }
  func applyAuthorPreview(_ payload: Object) { controller.loadViewIfNeeded(); controller.applyAuthorPreview(payload) }
  func presentBlastRadiusPreview(_ payload: Object) { controller.loadViewIfNeeded(); controller.presentBlastRadiusPreview(payload) }
}
