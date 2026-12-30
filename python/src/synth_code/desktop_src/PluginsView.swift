import AppKit

@MainActor private func pin(_ child: NSView, inside parent: NSView, h: CGFloat = 0, v: CGFloat = 0) {
  child.translatesAutoresizingMaskIntoConstraints = false; parent.addSubview(child)
  NSLayoutConstraint.activate([child.leadingAnchor.constraint(equalTo: parent.leadingAnchor, constant: h),
                               child.trailingAnchor.constraint(equalTo: parent.trailingAnchor, constant: -h),
                               child.topAnchor.constraint(equalTo: parent.topAnchor, constant: v),
                               child.bottomAnchor.constraint(equalTo: parent.bottomAnchor, constant: -v)])
}
// MARK: - Plugins View Controller

/// Native AppKit Plugins inspector, settings editor, grant selector, marketplace, and author preview.
@MainActor
final class PluginsViewController: NSViewController, NSTableViewDataSource, NSTableViewDelegate, NSSearchFieldDelegate {
  static let configLayers = ["project", "user", "session"]

  var onInspect: ((String) -> Void)?
  var onPreviewMutation: ((String, String, Object) -> Void)?
  var onRequestAccess: ((String) async throws -> Object)?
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
  private var allEntries: [PluginListEntry] = [], settingsInitialMap: [String: String] = [:], pendingMarketplaceVersion: String?, pendingUpdateTargetID: String?, askedAgainID: String?
  /// What a press on a web address does.
  var openAddress: (URL) -> Void = { NSWorkspace.shared.open($0) }

  private(set) var roleRows = [String: RoleAccessRow]()
  let settingsLayerPopup = NSPopUpButton(frame: .zero, pullsDown: false)
  let settingsEditorField = NSTextField(), authorPromptField = NSTextField(), authorPluginIDField = NSTextField()

  private let researchGroupStack = NSStackView()
  private let sourceTabs = NSSegmentedControl(labels: PluginSourceTab.allCases.map(\.title), trackingMode: .selectOne, target: nil, action: nil)
  private let searchField = NSSearchField(), countLabel = label("", secondary: true)
  private let listScroll = NSScrollView(), tableView = NSTableView(), emptyListLabel = label("No plugins", secondary: true)
  private let detailScroll = NSScrollView(), detailStack = NSStackView(), statusBanner = label("", secondary: true)

  private func smallButton(_ title: String, _ action: @escaping () -> Void) -> Button { Button(title, action) }
  private lazy var toggleButton = smallButton("Enable") { [weak self] in self?.requestToggle() }
  private(set) lazy var tryAgainButton = smallButton("Try again") { [weak self] in self?.requestTryAgain() }
  private(set) lazy var requestAccessButton = smallButton("Request access") { [weak self] in self?.requestAccess() }
  private lazy var updateButton: Button = {
    let b = smallButton("Update") { [weak self] in self?.requestUpdate() }
    b.refusesFirstResponder = false; b.setAccessibilityIdentifier("plugin.action.update"); return b
  }()
  private lazy var removeButton = smallButton("Remove") { [weak self] in self?.requestRemove() }
  private(set) lazy var undoButton = smallButton("Undo update") { [weak self] in self?.requestUndo() }
  private lazy var installButton = smallButton("Install…") { [weak self] in self?.requestInstallLocal() }
  private lazy var createButton = smallButton("Create…") { [weak self] in self?.beginAuthoring() }
  private lazy var editSettingsButton = smallButton("Edit") { [weak self] in self?.beginSettingsEdit() }
  private lazy var saveSettingsButton = smallButton("Save") { [weak self] in self?.saveSettingsEdit() }
  private lazy var cancelSettingsButton = smallButton("Cancel") { [weak self] in self?.cancelSettingsEdit() }
  private lazy var marketplaceInstallButton = smallButton("Install") { [weak self] in self?.requestMarketplaceInstall() }
  private lazy var authorPreviewButton = smallButton("Preview") { [weak self] in self?.requestAuthorPreview() }
  private lazy var authorProposeButton = smallButton("Propose") { [weak self] in self?.requestAuthorPropose() }
  private lazy var authorCancelButton = smallButton("Cancel") { [weak self] in self?.cancelAuthoring() }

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
    view = NSView(frame: NSRect(x: 0, y: 0, width: 820, height: 540))
    configureControls(); layoutViews(); renderEmptyDetail()
  }

  private func configurePopup(_ p: NSPopUpButton, items: [String], accessibility: String) {
    p.removeAllItems(); p.addItems(withTitles: items); p.selectItem(at: 0)
    p.setAccessibilityLabel(accessibility)
  }
  private func configureInput(_ f: NSTextField, placeholder: String, accessibility: String, multiline: Bool = false) {
    f.placeholderString = placeholder; f.font = .monospacedSystemFont(ofSize: 11, weight: .regular)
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
    countLabel.font = .monospacedDigitSystemFont(ofSize: 12, weight: .regular)
    let col = NSTableColumn(identifier: NSUserInterfaceItemIdentifier("plugin"))
    col.resizingMask = .autoresizingMask; tableView.addTableColumn(col); tableView.headerView = nil
    tableView.backgroundColor = .clear; tableView.rowHeight = 44; tableView.style = .inset; tableView.selectionHighlightStyle = .regular
    tableView.dataSource = self; tableView.delegate = self; tableView.setAccessibilityLabel("Plugin list")
    configureScroll(listScroll, document: tableView); emptyListLabel.alignment = .center
    detailStack.orientation = .vertical; detailStack.alignment = .leading; detailStack.spacing = 6
    let detailDoc = FlippedContainerView(); detailDoc.translatesAutoresizingMaskIntoConstraints = false
    pin(detailStack, inside: detailDoc, h: 16, v: 4); configureScroll(detailScroll, document: detailDoc)
    detailDoc.widthAnchor.constraint(equalTo: detailScroll.contentView.widthAnchor).isActive = true
    configurePopup(settingsLayerPopup, items: Self.configLayers, accessibility: "Settings layer")
    configureInput(settingsEditorField, placeholder: "key = value", accessibility: "Plugin settings", multiline: true)
    configureInput(authorPromptField, placeholder: "Brief", accessibility: "Plugin brief", multiline: true)
    configureInput(authorPluginIDField, placeholder: "Plugin ID", accessibility: "Plugin ID")
    statusBanner.isSelectable = true
  }
  private func layoutViews() {
    let title = FactGrid.heading("Plugins"); title.font = .systemFont(ofSize: 14, weight: .semibold)
    let done = Button("Done") { [weak self] in self?.onDismiss?() }
    let topBar = stack([title, countLabel, NSView(), createButton, installButton, done], spacing: 8)
    let filterBar = stack([sourceTabs, NSView(), searchField], spacing: 12)
    searchField.widthAnchor.constraint(greaterThanOrEqualToConstant: 120).isActive = true
    searchField.widthAnchor.constraint(lessThanOrEqualToConstant: 210).isActive = true
    // A separator box insists on being one point high; this one stands upright.
    let rule = NSBox(); rule.boxType = .custom; rule.borderWidth = 0; rule.fillColor = .separatorColor
    let split = NSStackView(views: [listScroll, rule, detailScroll])
    split.distribution = .fill; split.alignment = .top; split.spacing = 8
    detailScroll.setContentHuggingPriority(.init(1), for: .horizontal)
    rule.widthAnchor.constraint(equalToConstant: 1).isActive = true
    // The list gives way in a narrow sheet; the detail takes everything else.
    let share = listScroll.widthAnchor.constraint(equalTo: split.widthAnchor, multiplier: 0.36)
    share.priority = .init(480); share.isActive = true
    listScroll.widthAnchor.constraint(greaterThanOrEqualToConstant: 224).isActive = true
    for part in [listScroll, rule, detailScroll] as [NSView] { part.heightAnchor.constraint(equalTo: split.heightAnchor).isActive = true }
    emptyListLabel.translatesAutoresizingMaskIntoConstraints = false; listScroll.addSubview(emptyListLabel)
    NSLayoutConstraint.activate([emptyListLabel.centerXAnchor.constraint(equalTo: listScroll.centerXAnchor),
                                 emptyListLabel.centerYAnchor.constraint(equalTo: listScroll.centerYAnchor)])
    researchGroupStack.orientation = .horizontal; researchGroupStack.alignment = .centerY
    researchGroupStack.spacing = 8; researchGroupStack.isHidden = true
    statusBanner.isHidden = true
    let rows: [NSView] = [topBar, researchGroupStack, filterBar, split, statusBanner]
    let rootStack = stack(rows, vertical: true, spacing: 12); rootStack.distribution = .fill
    split.setHuggingPriority(.init(1), for: .vertical)
    pin(rootStack, inside: view, h: 20, v: 16)
    rows.forEach { $0.widthAnchor.constraint(equalTo: rootStack.widthAnchor).isActive = true }
  }
  /// What just happened, under the list; no line while there is nothing to say.
  private func say(_ text: String) { statusBanner.stringValue = text; statusBanner.isHidden = text.isEmpty }

  // MARK: - Live Snapshot, Marketplace, Authoring & Cross-Client Sync

  /// One line under the lists: what the last request came to.
  func show(_ status: String) { say(status) }

  func applyResearchState(_ state: ResearchSidebarState) {
    researchState = state
    researchGroupStack.arrangedSubviews.forEach { researchGroupStack.removeArrangedSubview($0); $0.removeFromSuperview() }
    researchGroupStack.isHidden = false
    let heading = label("Research", secondary: true)
    researchGroupStack.addArrangedSubview(heading)
    for kind in ResearchEntryKind.litePlugins {
      let enabled = state.isEnabled(kind)
      let t = smallButton("\(kind.pickerTitle) · \(state.stateTitle(kind))") { [weak self] in self?.onResearchToggle?(kind, !enabled) }
      t.setAccessibilityLabel(kind.pickerTitle); researchGroupStack.addArrangedSubview(t)
      // Three plugins whose updates wait are wider than the sheet.
      t.setAccessibilityValue(state.stateTitle(kind)); t.toolTip = state.updates[kind].map { "\(kind.pickerTitle) · \($0)" }
      t.lineBreakMode = .byTruncatingTail; t.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
    }
    researchGroupStack.addArrangedSubview(NSView())
  }

  private func updateListChrome() {
    let total = entries.count + visibleMarketplaceListings.count
    countLabel.stringValue = total == 0 ? "" : "\(total)"; tableView.reloadData()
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
      if activeDetail == nil { tableView.scrollRowToVisible(idx) }
      // The state can change while the version and the switch stay.
      if activeDetail?.entry != entries[idx] { onInspect?(previous) }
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
    say(PluginLifecycle.line(changed: event, in: allEntries))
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
    if !marketplaceStatusLabel.isEmpty { say(marketplaceStatusLabel) }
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
    say("\(PluginWords.human(model.status)) · \(model.pluginID)"); renderAuthorView()
  }
  func applyCommitResult(_ result: Object) {
    let receipt = result["receipt"] as? Object
    let action = str(result, "status", str(result, "action"))
    let pid = str(result, "plugin_id", str(receipt ?? [:], "plugin_id"))
    let ver = receipt?["version"] as? String
    // What was installed is what the person goes on with, and where an update can be undone.
    if ["installed", "upgraded"].contains(action), !pid.isEmpty, pid != selectedPluginID {
      selectedPluginID = pid
      clearInstalledDetail()
    }
    if !action.isEmpty || !pid.isEmpty {
      say([PluginLifecycle.line(action: action, plugin: pid, version: ver), receipt?["waits_for"] as? String].compactMap { $0 }.joined(separator: " · "))
    }
  }
  func presentBlastRadiusPreview(_ payload: Object) {
    let expectedTarget = pendingUpdateTargetID; pendingUpdateTargetID = nil
    guard let model = BlastRadiusPreviewModel(payload) else { return }
    if let expectedTarget, model.action == "install_local", model.pluginID != expectedTarget {
      say("Package mismatch · \(model.pluginID)")
      onDeclineMutation?(model); return
    }
    let askedAgain = askedAgainID == model.pluginID && model.action == "enable"; askedAgainID = nil
    if askedAgain, model.blocked {
      say([model.pluginID, model.blockerReason].compactMap { $0 }.joined(separator: " · "))
      onDeclineMutation?(model); return
    }
    // The plugin is on. A preview that would allow anything new is still asked about below.
    if askedAgain, model.affectedRoles.isEmpty, model.permissionChanges.isEmpty, model.configChanges.isEmpty {
      onCommitMutation?(model); return
    }
    let confirmed = presentConfirmation?(model) ?? BlastRadiusConfirmationSheet(preview: model).runModal(attachedTo: view.window)
    guard confirmed else {
      say("Cancelled")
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
    let shown = items.filter { e in
      (activeSource == .all || e.sourceBuckets.contains(activeSource.rawValue))
        && (needle.isEmpty || ([e.id, e.origin, e.scope, e.statusBadge] + e.toolNames + e.roles).contains { $0.lowercased().contains(needle) })
    }
    // What waits for the owner comes first; the rest keeps the service's order.
    return shown.inOrder(of: \.urgency, newest: { _ in nil })
  }

  // MARK: - Detail, Settings Editor, Marketplace & Author Rendering

  private func clearDetail() { detailStack.arrangedSubviews.forEach { detailStack.removeArrangedSubview($0); $0.removeFromSuperview() } }
  private func renderEmptyDetail() { clearDetail() }

  private func add(_ row: NSView, after gap: CGFloat? = nil) {
    if let gap, let last = detailStack.arrangedSubviews.last { detailStack.setCustomSpacing(gap, after: last) }
    detailStack.addArrangedSubview(row)
    row.widthAnchor.constraint(equalTo: detailStack.widthAnchor).isActive = true
  }

  private func addHeader(_ text: String, badge: String, tone: StateTone, meta: String, actions: [NSView]) {
    let title = label(text); title.textColor = WorkspaceType.body
    title.isSelectable = true; title.toolTip = text
    title.lineBreakMode = .byTruncatingTail
    let state = stateView(badge, tone)
    add(stack([title, NSView(), state], spacing: 8))
    let sub = label(meta, secondary: true); sub.lineBreakMode = .byTruncatingTail; sub.toolTip = meta
    add(sub)
    if !actions.isEmpty { add(stack(actions + [NSView()], spacing: 8), after: 12) }
  }

  private func renderDetail(_ detail: PluginDetailModel) {
    clearDetail(); let e = detail.entry
    toggleButton.title = e.enabled ? "Turn off" : "Turn on"
    toggleButton.isEnabled = e.enabled ? e.canDisable : true; removeButton.isEnabled = e.canRemove
    updateButton.isEnabled = detail.canUpdate
    updateButton.setAccessibilityLabel("Update " + e.id)
    updateButton.setAccessibilityTitle("Update " + e.id)
    updateButton.toolTip = "Update " + e.id
    requestAccessButton.setAccessibilityLabel("Request access · " + e.id)
    if let version = detail.undoVersion {
      undoButton.toolTip = "Back to v" + version
      undoButton.setAccessibilityLabel("Undo update · \(e.id) · back to v\(version)")
    }
    let actions: [NSView] = [
      (requestAccessButton, e.canRequestAccess), (tryAgainButton, e.canTryAgain), (toggleButton, !e.locked || e.enabled),
      (updateButton, detail.canUpdate), (undoButton, detail.undoVersion != nil), (removeButton, e.canRemove),
    ].filter(\.1).map(\.0)
    let activity = ["", "inactive", "idle"].contains(e.runtimeActivity) ? nil : e.runtimeActivity
    addHeader("\(e.id)  v\(e.version)", badge: e.stateText, tone: e.tone,
              meta: ([e.channelText] + [e.origin, activity].map { $0.map(PluginWords.human) }).compactMap { $0 }.joined(separator: " · "),
              actions: actions)
    if let address = e.waitsAddress { addAddress("Install from", address) }
    if !detail.errorCauses.isEmpty { addSection("Errors", [("Cause", detail.errorCauses)], tone: .err) }
    addSection("Adds", detail.contributions.keys.sorted().map { key in
      (PluginWords.human(key), [(detail.contributions[key] ?? []).map(PluginWords.human).joined(separator: ", ")])
    } + [("Not working", detail.toolAvailability),
         ("Needs", detail.dependencies), ("Needed by", detail.dependents)])
    if let tests = detail.tests {
      addSection("Tests", [("Last result", [tests.label]), ("Failed", tests.failed.map(PluginWords.human))], tone: tests.tone)
    }
    let asked = detail.declaredPermissions + detail.effectivePermissions.filter { !detail.declaredPermissions.contains($0) }
    addSection("Access", [
      ("Approval", [detail.approvalNote].compactMap { $0 }),
      ("Allowed", asked.filter(detail.effectivePermissions.contains).map(PluginWords.capability)),
      ("Not allowed", asked.filter { !detail.effectivePermissions.contains($0) }.map(PluginWords.capability)),
    ])
    add(FactGrid.heading("Who can use it"), after: 16)
    roleRows = [:]
    for access in detail.roleAccess {
      let row = RoleAccessRow(access, plugin: e.id, allow: { [weak self] in self?.requestGrant(access.role, action: $0) },
                              remove: { [weak self] in self?.requestRevoke(access.role) })
      roleRows[access.role] = row
      add(row)
    }
    renderSettingsSection(detail)
    let raw = detail.contributions.keys.sorted().map { "\($0): \((detail.contributions[$0] ?? []).joined(separator: ", "))" }
    addDetails([detail.revision.map { "Digest \($0)" }, "Scope \(e.scope)", "Readiness \(e.readiness)"].compactMap { $0 }
               + raw + detail.errorCodes + detail.recentAttempts)
  }

  private func renderSettingsSection(_ detail: PluginDetailModel) {
    if !isEditingSettings && detail.configMap.isEmpty && detail.configConflicts.isEmpty { return }
    let bar = stack([FactGrid.heading("Settings"), NSView()]
                    + (isEditingSettings ? [settingsLayerPopup, cancelSettingsButton, saveSettingsButton] : [editSettingsButton]), spacing: 8)
    add(bar, after: 16)
    if isEditingSettings {
      add(settingsEditorField)
      settingsEditorField.heightAnchor.constraint(greaterThanOrEqualToConstant: 72).isActive = true
    } else {
      for key in detail.configMap.keys.sorted() { add(FactGrid.row(PluginWords.human(key), detail.configMap[key] ?? "", help: key)) }
    }
    if !detail.configConflicts.isEmpty { add(FactGrid.row("Conflicts", detail.configConflicts.joined(separator: "\n"), tone: .warn)) }
  }
  private func renderMarketplaceDetail(_ m: MarketplaceListingModel) {
    clearDetail()
    marketplaceInstallButton.isMain = true
    marketplaceInstallButton.isEnabled = m.status == "approved" || m.status == "deprecated"
    addHeader("\(m.displayName)  v\(m.version)", badge: m.badgeText, tone: m.tone,
              meta: [m.publisher, m.publisherVerified ? "Verified" : "Not verified", m.compatible ? nil : "Not compatible"]
                .compactMap { $0 }.joined(separator: " · "),
              actions: [marketplaceInstallButton])
    addSection("Access", [
      ("Workspace", [PluginWords.human(m.workspaceAccess)]), ("Network", [m.network ? "Yes" : "No"]),
      ("Compute", [PluginWords.human(m.computeMode)]), ("Can", m.capabilities.map(PluginWords.capability)),
      ("Shows in", m.surfaces.map(PluginWords.human)),
    ])
    addDetails(["Package \(m.packageID)", "Digest \(m.digestShort)", "Source \(m.sourceKind)"])
  }
  private func renderAuthorView() {
    clearDetail()
    if let p = activeAuthorPreview {
      authorProposeButton.isEnabled = p.status != "staged"; authorCancelButton.title = "Close"
      addHeader("\(p.pluginID)  v\(p.version)", badge: PluginWords.human(p.status), tone: statusTone(p.status),
                meta: "\(p.executedPluginCode ? "Code ran" : "Code not run") · \(p.paidWorkInitiated ? "Paid work started" : "No cost")",
                actions: [authorProposeButton, authorCancelButton])
      addSection("Adds", [("Files", p.stagedFiles), ("Tools", p.tools.map(PluginWords.human)),
                          ("Runs on", p.triggers.map(PluginWords.human)), ("Roles", p.intendedRecipients.map(PluginWords.human))])
      addSection("Access", [("Asks for", p.requestedCapabilities.map(PluginWords.capability)), ("More than", p.wideningReasons.map(PluginWords.human)),
                            ("Compute", [PluginWords.human(p.maxComputeExposure)])])
      addDetails(["Digest \(p.revisionDigest)"])
    } else {
      add(FactGrid.heading("New plugin")); add(authorPromptField); add(authorPluginIDField)
      authorPromptField.heightAnchor.constraint(greaterThanOrEqualToConstant: 64).isActive = true
      authorCancelButton.title = "Cancel"
      add(stack([authorPreviewButton, authorCancelButton, NSView()], spacing: 8), after: 12)
    }
  }

  /// A heading over its facts. A fact without a value has no row, and a section without a fact no heading.
  private func addSection(_ title: String, _ facts: [(String, [String])], tone: StateTone? = nil) {
    let shown = facts.filter { !$0.1.allSatisfy(\.isEmpty) }
    guard !shown.isEmpty else { return }
    add(FactGrid.heading(title), after: 16)
    for (name, lines) in shown { add(FactGrid.row(name, lines.joined(separator: "\n"), tone: tone)) }
  }
  /// An address that a press opens and that can be selected and copied.
  private func addAddress(_ name: String, _ address: URL) {
    let key = label(name, secondary: true); key.font = .systemFont(ofSize: 12)
    let link = ReplyField(wrappingLabelWithString: "")
    link.allowsEditingTextAttributes = true; link.isSelectable = true
    link.attributedStringValue = NSAttributedString(string: address.absoluteString, attributes: ReplyEditor.link.merging([
      .link: address, .font: NSFont.systemFont(ofSize: 12)]) { $1 })
    link.actions.ask = { _, _, open in open() }  // The address is ours and stands there in full.
    link.actions.open = { [weak self] in self?.openAddress($0) }
    link.setContentHuggingPriority(.init(1), for: .horizontal)
    let row = stack([key, link], spacing: 12); row.alignment = .firstBaseline
    key.widthAnchor.constraint(equalToConstant: FactGrid.names).isActive = true
    add(row, after: 12)
  }
  private func addDetails(_ lines: [String]) { add(DetailsDisclosure(lines), after: 16) }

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
    guard let parsed = Self.parseSettingsLines(settingsEditorField.stringValue) else { say("Invalid settings"); return }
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
  /// Open the already-read local results. This action never requests marketplace access.
  func reviewGitHubTools(_ snapshot: Object) {
    guard !isEditingSettings, !isAuthoring else { return }
    activeSource = .all
    if let index = PluginSourceTab.allCases.firstIndex(of: .all) { sourceTabs.selectedSegment = index }
    searchQuery = "github"
    searchField.stringValue = searchQuery
    selectedPluginID = nil
    selectedMarketplaceListing = nil
    clearInstalledDetail()
    applySnapshot(snapshot)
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
    guard !prompt.isEmpty else { say("Brief required"); return }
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
  /// The answer is a preview; nothing is allowed by it, so it is confirmed without a question.
  func requestTryAgain() { guard let d = activeDetail, d.entry.canTryAgain else { return }; askedAgainID = d.entry.id; onPreviewMutation?("enable", d.entry.id, [:]) }
  /// One press sends one request. The reply is the feature's own state, so the badge follows it.
  func requestAccess() {
    guard let d = activeDetail, d.entry.canRequestAccess, requestAccessButton.isEnabled, let send = onRequestAccess else { return }
    requestAccessButton.isEnabled = false
    Task { [weak self] in
      let answer: Result<Object, Error>
      do { answer = .success(try await send(d.entry.id)) } catch { answer = .failure(error) }
      guard let self else { return }
      requestAccessButton.isEnabled = true
      switch answer {
      case .success(let reply):
        applyDetail(reply); onFilterChanged?(activeSource, searchQuery)
        if let entry = PluginDetailModel(reply)?.entry { say("\(entry.id) · \(entry.accessLabel)") }
      case .failure(let error): say("\(d.entry.id) · \(error.localizedDescription)")
      }
    }
  }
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
  func requestGrant(_ role: String, action: String) {
    guard let d = activeDetail else { return }
    var params: Object = ["role": role, "action_name": action, "tools": d.entry.toolNames]
    if action == "network" { params["network_enabled"] = true }
    onPreviewMutation?("grant_permission", d.entry.id, params)
  }
  func requestRevoke(_ role: String) { guard let d = activeDetail else { return }; onPreviewMutation?("revoke_permission", d.entry.id, ["role": role]) }
  func requestRemove() { guard let d = activeDetail else { return }; onPreviewMutation?("remove", d.entry.id, ["preserve_user_data": true]) }
  func requestUndo() { guard let d = activeDetail, d.undoVersion != nil else { return }; onPreviewMutation?("undo", d.entry.id, [:]) }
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

  func tableView(_ tableView: NSTableView, rowViewForRow row: Int) -> NSTableRowView? { PluginRow() }
  func tableView(_ tableView: NSTableView, viewFor tableColumn: NSTableColumn?, row: Int) -> NSView? {
    let titleText, subText, badge: String; let tone: StateTone
    if entries.indices.contains(row) {
      let e = entries[row]; (titleText, subText, badge, tone) = (e.id, "\(e.waitsFor.map(PluginWords.human) ?? PluginWords.human(e.origin)) · v\(e.version)", e.badgeText, e.tone)
    } else {
      let catalog = visibleMarketplaceListings; let cIdx = row - entries.count
      guard catalog.indices.contains(cIdx) else { return nil }
      let m = catalog[cIdx]; (titleText, subText, badge, tone) = (m.displayName, "\(m.publisher) · v\(m.version)", m.badgeText, m.tone)
    }
    let cell = PluginCell(frame: NSRect(x: 0, y: 0, width: 250, height: 44))
    let name = label(titleText); name.font = .systemFont(ofSize: 13); name.lineBreakMode = .byTruncatingTail
    let sub = label(subText, secondary: true); sub.font = .systemFont(ofSize: 11); sub.lineBreakMode = .byTruncatingTail
    let state = stateView(badge, tone)
    cell.toolTip = "\(titleText) · \(subText) · \(badge)"
    cell.inks = [(name, WorkspaceType.body), (sub, WorkspaceType.muted), (state, tone.color)]
    let rowStack = stack([stack([name, sub], vertical: true, spacing: 1), NSView(), state], spacing: 6)
    rowStack.translatesAutoresizingMaskIntoConstraints = false; cell.addSubview(rowStack)
    NSLayoutConstraint.activate([rowStack.leadingAnchor.constraint(equalTo: cell.leadingAnchor, constant: 2),
                                 rowStack.trailingAnchor.constraint(equalTo: cell.trailingAnchor, constant: -2),
                                 rowStack.centerYAnchor.constraint(equalTo: cell.centerYAnchor)])
    return cell
  }
}

@MainActor private final class FlippedContainerView: NSView { override var isFlipped: Bool { true } }

/// The state in a word.
@MainActor private func stateView(_ badge: String, _ tone: StateTone) -> NSTextField {
  let word = label(badge, secondary: true); word.textColor = tone.color
  word.setContentCompressionResistancePriority(.required, for: .horizontal)
  return word
}

/// Its words turn with the selection: a selected row in a focused list has the accent as its ground.
@MainActor private final class PluginCell: NSTableCellView {
  var inks = [(NSTextField, NSColor)]() { didSet { paint() } }
  override var backgroundStyle: NSView.BackgroundStyle { didSet { paint() } }
  func paint() {
    let selected = (superview as? NSTableRowView)?.isSelected == true
    for (field, ink) in inks {
      field.textColor = backgroundStyle == .emphasized ? .alternateSelectedControlTextColor : selected ? WorkspaceType.body : ink
    }
  }
}

@MainActor private final class PluginRow: NSTableRowView {
  override var isSelected: Bool { didSet { subviews.compactMap { $0 as? PluginCell }.forEach { $0.paint() } } }
  override func didAddSubview(_ subview: NSView) { super.didAddSubview(subview); (subview as? PluginCell)?.paint() }
}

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
    panel.title = "Plugins"; panel.minSize = NSSize(width: 640, height: 420)
    panel.autorecalculatesKeyViewLoop = true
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
