#if SYNTH_NOTEBOOK
import AppKit

extension NotebookCodingHost {
  func hidePooling() {
    let workspace = controller.workspace
    guard workspace.inspectorView === pooling else { return }
    pooling.reset(saved: nil, offline: true)
    workspace.setInspectorVisible(false)
    workspace.setInspector(controller.inspector.webView)
  }

  private var citationsOffline: Bool {
    desktop?.link != .live || desktop?.isUnconnected != false || CommandLine.arguments.contains("--offline")
      || ProcessInfo.processInfo.environment["SYNTH_CODE_OFFLINE"] == "1"
  }

  func presentModel(_ request: NotebookPoolingRequest, for thread: Destination, automatic: Bool) {
    guard let desktop, desktop.hasLocalModel(request, for: thread, latest: automatic) else { return }
    let workspace = controller.workspace
    if automatic && !localPreviews.offered(request, in: thread) { return }
    guard let grant = try? evidence.access.requireRead() else {
      if !automatic { desktop.say("View access restricted") }
      return
    }
    if automatic && (!grant.rules.autoOpen || workspace.inspectorVisible || workspace.mode != .agents) { return }
    let account = evidence.profile
    // A reply may land while the transcript or a different inspector is laying out.
    DispatchQueue.main.async { [weak self, weak desktop] in
      guard let self, let desktop, evidence.profile == account,
            desktop.hasLocalModel(request, for: thread, latest: automatic),
            desktop.window.attachedSheet == nil,
            (try? evidence.access.requireRead(matching: grant)) != nil else { return }
      if automatic && (workspace.inspectorVisible || workspace.mode != .agents) { return }
      showPooling(request)
    }
  }

  private func showPooling(_ model: NotebookPoolingRequest? = nil) {
    let workspace = controller.workspace
    if model == nil && workspace.inspectorView === pooling && workspace.inspectorVisible { hidePooling(); return }
    guard let key = codingRun, let thread = codingThreadRoutes[key], let desktop, desktop.shows(thread) else {
      desktop?.say("No active thread")
      return
    }
    guard evidence.flush() else { desktop.say("Draft not saved"); return }
    let account = evidence.profile
    let present: () -> Bool = { [weak self, weak desktop] in
      guard let self, let desktop, self.evidence.profile == account, desktop.shows(thread),
            self.controller.workspace.inspectorView === self.pooling, self.controller.workspace.inspectorVisible,
            self.pooling.source == model else { return false }
      guard let model else { return true }
      return self.evidence.access.current.readResults && desktop.hasLocalModel(model, for: thread, latest: false)
    }
    pooling.onClose = { [weak self] in self?.hidePooling() }
    pooling.onSave = { [weak self] trial in
      guard let self, present() else { throw EvidenceError.unavailable }
      try self.evidence.saveTrial(trial, for: thread)
    }
    pooling.onAttach = { [weak self, weak desktop] text in
      guard let self, present(), self.evidence.access.current.prepareReply else { return false }
      return desktop?.addToMessage(text, session: thread) == .placed
    }
    pooling.canRead = { [weak self] in
      guard let self else { return false }
      return present() && !self.citationsOffline && self.evidence.access.current.askForCitation
    }
    pooling.onCitation = { [weak self] reference in
      guard let self, present() else { throw EvidenceError.unavailable }
      try self.evidence.saveCitation(reference, for: thread, profile: account)
    }
    pooling.reset(saved: evidence.savedTrial, offline: citationsOffline, reference: evidence.savedCitation)
    if let model { pooling.present(model) }
    pooling.applyRules(evidence.access.current)
    workspace.setInspector(pooling)
    workspace.setInspectorVisible(true)
  }

  /// Only known routes can be restored. A review never opens a project or resubmits a message.
  private func reviewRecovery() {
    guard let desktop, desktop.window.attachedSheet == nil else { return }
    guard let drafts = draftSnapshot?() else { desktop.say("Draft history unavailable"); return }
    evidence.flush()
    let candidates = triageThreads.compactMap { name, route -> (String, Destination)? in
      let key = route.place
      var states = [String]()
      if let label = drafts[.init(place: key, field: .core)]?.deliveryLabel { states.append(label) }
      else if drafts.hasDraft(at: key) { states.append("Draft") }
      if drafts[.init(place: key, field: .anchor)] != nil { states.append("Reading position") }
      guard !states.isEmpty else { return nil }
      return (([name] + states).joined(separator: " · "), route)
    }
    let alert = NSAlert()
    alert.messageText = "Workspace recovery"
    let list = NSPopUpButton(frame: NSRect(x: 0, y: 0, width: 350, height: 28))
    list.setAccessibilityLabel("Saved threads")
    for (index, entry) in candidates.enumerated() {
      list.addItem(withTitle: "\(index + 1). \(entry.0)")
    }
    if !candidates.isEmpty {
      alert.accessoryView = list
      alert.addButton(withTitle: "Restore thread")
      alert.addButton(withTitle: "Cancel")
    } else {
      alert.informativeText = "No drafts or reading positions in recent threads"
      alert.addButton(withTitle: "Done")
    }
    let account = evidence.profile
    alert.beginSheetModal(for: desktop.window) { [weak self] response in
      guard let self, response == .alertFirstButtonReturn, candidates.indices.contains(list.indexOfSelectedItem),
            self.evidence.profile == account, DraftKeeper.isAllowed else { return }
      let route = candidates[list.indexOfSelectedItem].1
      guard self.triageThreads.contains(where: { $0.1 == route }) else { return }
      self.onSelectCodingRoute?(route)
    }
  }

  func recordServices() {
    guard let desktop else { return }
    let chrome = controller.workspace.chrome
    if controller.workspace.inspectorView === pooling { pooling.connectionChanged(offline: citationsOffline) }
    let connected = desktop.isUnconnected ? "Disconnected" : (desktop.link == .live ? "Live" : desktop.link.word)
    chrome.history.observe("Runtime", connected)
    controller.workspace.needsLayout = true
    for provider in [AuthProviderKind.synth, .chatgpt] {
      let account = desktop.authCoordinator.snapshot(for: provider)
      let signingIn = desktop.authCoordinator.activeProvider == provider && desktop.authCoordinator.isSigningIn
      let signedIn = account.effectiveModelEligible ? "Ready" : "Connected"
      chrome.history.observe(provider.displayName, signingIn ? "Signing in" : account.authenticated ? signedIn : "Signed out")
    }
  }

  var computeRoute: Destination? {
    guard let desktop, desktop.computeAvailable, desktop.link == .live, !desktop.isUnconnected,
          !desktop.toManager, let route = desktop.openThread, !route.privateConversation,
          route.workspace.hasPrefix("/"), computeRequest != nil,
          !(controller.workspace.inspectorVisible && controller.workspace.inspectorView is NotebookRunInspector)
    else { return nil }
    return route
  }

  func closeCompute() {
    let workspace = controller.workspace
    guard let pane = workspace.inspectorView as? NotebookComputeInspector else { return }
    pane.invalidate()
    workspace.setInspectorVisible(false)
    workspace.setInspector(controller.inspector.webView)
  }

  private func openCompute() {
    guard let route = computeRoute, let desktop, let request = computeRequest?(route) else {
      desktop?.say("Compute unavailable")
      return
    }
    let workspace = controller.workspace
    let context = desktop.runContext(in: route.workspace, evidence: evidence)
    let pane = NotebookComputeInspector(project: route.workspace, context: context, request: request)
    let profile = evidence.profile
    pane.onClose = { [weak self, weak pane] in
      guard let self, self.controller.workspace.inspectorView === pane else { return }
      self.closeCompute()
    }
    pane.onReview = { [weak self, weak pane] effect, digest in
      guard let self, self.computeRoute == route, self.controller.workspace.inspectorView === pane,
            self.evidence.profile == profile else { return false }
      return self.desktop?.reviewCompute(effect, digest: digest) == true
    }
    pane.onLocal = { [weak self, weak pane] in
      guard let self, self.computeRoute == route, self.controller.workspace.inspectorView === pane,
            self.evidence.profile == profile else { return }
      self.closeCompute()
      guard let folder = self.controller.activeWorkingDirectory, self.controller.currentID != nil,
            URL(fileURLWithPath: folder).standardizedFileURL.path ==
              URL(fileURLWithPath: route.workspace).standardizedFileURL.path else {
        return self.chooseResearchProject()
      }
      self.performMenuCommand("experiment")
    }
    closeCompute()
    if evidence.opened { evidence.show(false) }
    showAgents()
    workspace.setInspector(pane)
    workspace.setInspectorVisible(true)
    pane.start()
  }

  private func projectConnections() {
    guard let desktop, desktop.window.attachedSheet == nil else { return }
    let route = desktop.openThread
    let profile = evidence.profile
    let project = controller.currentID
    let canRead = route != nil && desktop.link == .live && !desktop.isUnconnected
    let alert = NSAlert()
    alert.messageText = "Project connections"
    let status = NSTextField(labelWithString: canRead ? "Checking…" : "Unavailable")
    status.setAccessibilityLabel("GitHub tools")
    let folders = NSTextField(labelWithString: desktop.folderAccessDescription)
    let notebook = NotebookConnectionChip.title(connection.model.phase, now: Date(), in: .panel)
    let sharing = NSTextField(labelWithString: notebook)
    let grid = NSGridView(views: [
      [NSTextField(labelWithString: "GitHub tools"), status],
      [NSTextField(labelWithString: "Local files"), folders],
      [NSTextField(labelWithString: "Sharing"), sharing],
    ])
    grid.columnSpacing = 20
    grid.rowSpacing = 12
    grid.frame.size = NSSize(width: max(322, grid.fittingSize.width), height: grid.fittingSize.height)
    alert.accessoryView = grid
    alert.addButton(withTitle: "Done")
    let review = alert.addButton(withTitle: "Review GitHub")
    review.isEnabled = false
    alert.addButton(withTitle: "Workspace access…")
    alert.addButton(withTitle: "Provider settings…")
    alert.beginSheetModal(for: desktop.window) { [weak self, weak desktop] result in
      guard let self, let desktop, desktop.openThread == route, self.controller.currentID == project,
            self.evidence.profile == profile else { return }
      if result == .alertSecondButtonReturn, let snapshot = review.cell?.representedObject as? Object,
         desktop.link == .live, !desktop.isUnconnected {
        desktop.wirePluginsSheetIfNeeded()
        let plugins = desktop.pluginsSheet
        plugins.controller.loadViewIfNeeded()
        plugins.controller.reviewGitHubTools(snapshot)
        plugins.present(from: desktop.window)
      } else if result == .alertThirdButtonReturn {
        self.performMenuCommand("studio-access")
      } else if result.rawValue == NSApplication.ModalResponse.alertFirstButtonReturn.rawValue + 3 {
        desktop.onSettings()
      }
    }
    guard canRead else { return }
    Task { [weak self, weak desktop, weak alert] in
      guard let desktop, desktop.openThread == route else { return }
      let snapshot = try? await desktop.onPluginsRPC("plugins-list", [
        "source": "all", "query": "github", "access": false,
      ])
      guard let self, let alert, desktop.window.attachedSheet === alert.window else { return }
      guard let snapshot, desktop.openThread == route, self.controller.currentID == project,
            self.evidence.profile == profile, desktop.link == .live, !desktop.isUnconnected else {
        status.stringValue = "Unavailable"
        return
      }
      let state = GitHubToolStatus.read(snapshot)
      status.stringValue = state.rawValue
      if state != .unavailable && !desktop.pluginsSheet.controller.isEditingSettings &&
         !desktop.pluginsSheet.controller.isAuthoring {
        review.cell?.representedObject = snapshot
        review.isEnabled = true
      }
    }
  }

  private func connectionStatus() {
    guard let desktop, desktop.window.attachedSheet == nil else { return }
    let alert = NSAlert()
    alert.messageText = "Connection status"
    recordServices()
    let services = controller.workspace.chrome.history
    let sharing = NotebookConnectionChip.title(connection.model.phase, now: Date())
    let project = controller.workspace.chrome.preparingProject == nil ? controller.inventorySummary
      : (controller.workspace.chrome.inventoryProgress?.summary ?? "Preparing")
    let summary = ["Runtime", AuthProviderKind.synth.displayName, AuthProviderKind.chatgpt.displayName].map {
      $0 + " · " + (services.current[$0] ?? "Not checked")
    }
    alert.informativeText = (summary + [sharing, "Project · " + project,
      "Evidence · " + evidence.deliveryStatus]).joined(separator: "\n")
    let panel = NSScrollView(frame: NSRect(x: 0, y: 0, width: 355, height: 128))
    panel.hasVerticalScroller = true
    let events = NSTextView(frame: panel.bounds)
    events.isEditable = false
    events.isVerticallyResizable = true
    events.textContainer?.widthTracksTextView = true
    events.font = .monospacedDigitSystemFont(ofSize: 12, weight: .regular)
    events.setAccessibilityLabel("Recent service changes")
    events.string = services.changes.reversed().joined(separator: "\n")
    panel.documentView = events
    alert.accessoryView = panel
    alert.addButton(withTitle: "Done")
    if desktop.isUnconnected { alert.addButton(withTitle: "Reconnect") }
    alert.beginSheetModal(for: desktop.window) { [weak desktop] response in
      if response == .alertSecondButtonReturn, desktop?.isUnconnected == true { desktop?.onReconnect() }
    }
  }

  private func chooseResearchProject() {
    guard let window = desktop?.window, window.attachedSheet == nil else { return }
    let alert = NSAlert()
    alert.messageText = "Research project"
    alert.addButton(withTitle: "Open project…")
    alert.addButton(withTitle: "New notebook…")
    alert.addButton(withTitle: "Cancel")
    alert.beginSheetModal(for: window) { [weak self] result in
      if result == .alertFirstButtonReturn { self?.controller.projectCommand("open") }
      if result == .alertSecondButtonReturn { self?.controller.projectCommand("create") }
    }
  }

  func performMenuCommand(_ code: String) {
    if code == "studio-plugins" { desktop?.openPlugins() }
    else if code == "studio-providers" { desktop?.onSettings() }
    else if code == "studio-access" {
      if codingRun == nil { chooseResearchProject() }
      else { desktop?.toggleWorkspaceAccessPopover() }
    }
    else if code == "studio-group" || code.hasPrefix("studio-group/") { groupCommand(code) }
    else if code == "studio-view-rules" { reviewViewRules() }
    else if code == "studio-recovery" { reviewRecovery() }
    else if code == "studio-status" { connectionStatus() }
    else if code == "studio-integrations" { projectConnections() }
    else if code == "studio-compute" { openCompute() }
    else if code == "studio-unread" {
      evidence.showInbox(in: controller.workspace.chrome) { [weak self] in
        guard let self else { return nil }
        return EvidenceInbox.Listing(triageThreads) { [weak self] route in
          self?.controller.workspace.projectTree.link(Self.threadKey(for: route))?.state
        }
      }
    }
    else if code == "pooling" { showPooling() }
    else if code == "studio-search" {
      controller.workspace.findThread()
    } else if code == "studio-evidence" {
      if evidence.hasResults { evidence.show(!evidence.opened) }
      else if controller.workspace.inspectorVisible { controller.workspace.setInspectorVisible(false) }
      else if controller.currentID == nil { chooseResearchProject() }
      else { controller.research("evidence") }
    } else if let command = NotebookThreadCommand(code: code) {
      perform(command)
    } else if code == "sessions" {
      onOpenSavedSessions?()
    } else if code.hasPrefix("project/") {
      controller.projectCommand(String(code.dropFirst(8)))
    } else if code.hasPrefix("mode/") {
      controller.workspace.switchMode(String(code.dropFirst(5)))
    } else if let line = NotebookLineView(rawValue: code) {
      controller.workspace.show(line)
    } else if code == "today" {
      controller.workspace.goToToday()
    } else if code == "inspect" {
      controller.workspace.toggleInspector()
    } else if code == "sidebar" {
      controller.workspace.toggleTree()
    } else if code == "focus-sidebar" {
      controller.workspace.focusTree()
    } else if code == "capture" {
      controller.workspace.quickCapture()
    } else if controller.currentID == nil && code != "inbox" {
      chooseResearchProject()
    } else {
      controller.research(code, selection: controller.workspace.currentSelection)
    }
  }
}

extension NotebookController {
  /// The pages that the notebook offers for QUERY after `[[`, and the link to each. A name that two pages have needs
  /// the identity of its page. None when no notebook is open, or it does not answer.
  func pages(matching query: String) async -> [(title: String, link: String)] {
    guard let project = workspace.project, let ask = workspace.onRequest else { return [] }
    let request = NotebookRequest(
      action: "complete", project: project, projectID: workspace.state.projectID, revision: nil, pageID: nil,
      blockID: nil, text: query, suffix: "page")
    let reply = await withCheckedContinuation { done in ask(request) { done.resume(returning: try? $0.get()) } }
    let pages = (reply?.matches ?? []).map { (title: $0.title, id: $0.pageID) }
    let shared = Dictionary(grouping: pages) { $0.title.lowercased() }.filter { $0.value.count > 1 }
    return pages.map { ($0.title, NotebookReferenceTokens.link($0.title, $0.id, shared: shared[$0.title.lowercased()] != nil)) }
  }

  /// Opens the project the person left. False when its folder is gone. REFUSED runs when the folder does not open.
  func openLast(refused: (() -> Void)? = nil) -> Bool {
    guard let path = workspace.lastProjectPath, FileManager.default.fileExists(atPath:path) else { return false }
    let expected = recentProjects.first(where:{ $0.path == path })?.id
    open(path,action:"project/overview",expectedID:expected,refused:refused)
    return true
  }
}
#endif
