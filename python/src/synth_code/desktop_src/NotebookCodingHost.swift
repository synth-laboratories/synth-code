// SUB-1143. Option A coordinator unifying Companion/Desktop and NotebookController in one window.
import AppKit

enum NotebookLaunchRoute: Equatable, Sendable {
  case cliSessionsPreview
  case cliTerminal([String])
  case cliRPC([String])
  case standaloneNotebook
  case unifiedWorkspace(offline: Bool, savedSession: Bool)

  static func resolve(arguments: [String]) -> NotebookLaunchRoute {
    let args = Array(arguments.dropFirst())
    switch args.first {
    case "--notebook-sessions":
      return .cliSessionsPreview
    case "--notebook":
      return .cliTerminal(Array(args.dropFirst()))
    case "--notebook-rpc":
      return .cliRPC(arguments)
    case "--standalone-notebook":
      return .standaloneNotebook
    #if SYNTH_REPOSITORY_QUALIFICATION
    case "--repository-inspector-qualification", "--repository-qualification":
      return .standaloneNotebook
    #endif
    default:
      return .unifiedWorkspace(
        offline: args.contains("--offline"),
        savedSession: args.contains("--saved-session")
      )
    }
  }
}

struct NotebookLaunchPolicy: Equatable, Sendable {
  let openUnifiedWindowOnLaunch: Bool
  let suppressFloatingPillOnLaunch: Bool
  let accountlessOrOffline: Bool
  let allowGlobalShortcutOnLaunch: Bool
  let allowUpdateCheckOnLaunch: Bool
  let allowBackgroundAccountRefresh: Bool
  let initialPreferredMode: NotebookMode?
  /// The start names no session, so it goes back to where the person was.
  let returnsToLastProject: Bool

  static func evaluate(
    arguments: [String],
    environment: [String: String],
    hasSavedCodingSessions: Bool,
    resumingSavedSession: Bool
  ) -> NotebookLaunchPolicy {
    let explicitOffline = arguments.contains("--offline") || environment["SYNTH_CODE_OFFLINE"] == "1"
    let explicitCoding = arguments.contains("--coding")
    let accountlessOrOffline = explicitOffline || resumingSavedSession || !hasSavedCodingSessions || arguments.contains("--new-window")
    let initialMode: NotebookMode? = (resumingSavedSession || explicitCoding) ? .agents : nil
    return NotebookLaunchPolicy(
      openUnifiedWindowOnLaunch: true,
      suppressFloatingPillOnLaunch: true,
      accountlessOrOffline: accountlessOrOffline,
      allowGlobalShortcutOnLaunch: !accountlessOrOffline,
      allowUpdateCheckOnLaunch: !accountlessOrOffline,
      allowBackgroundAccountRefresh: !accountlessOrOffline,
      initialPreferredMode: initialMode,
      returnsToLastProject: initialMode == nil && !arguments.contains("-connections")
    )
  }
}

extension NotebookLaunchPolicy {
  /// The saved session to connect. A message works in the folder of its session, so a start that goes back to the
  /// project of LAST connects the newest session of that folder, and none when it has none.
  func session(from saved: [Destination], last: String?) -> Destination? {
    guard returnsToLastProject, let last else { return saved.first }
    func folder(_ path: String) -> String { URL(fileURLWithPath: path).resolvingSymlinksInPath().path }
    return saved.first { folder($0.workspace) == folder(last) }
  }
}

struct UnifiedPendingDecisions: Equatable, Sendable {
  var codingApprovals: Int = 0
  var waitingQuestions: Int = 0
  var notebookPending: Int = 0

  var codingTotal: Int { max(0, codingApprovals) + max(0, waitingQuestions) }
  var total: Int { codingTotal + max(0, notebookPending) }
}

enum WorkspaceSyncDisposition: Equatable, Sendable {
  case alreadyAligned
  case openWorkspace(path: String, preserveMode: NotebookMode)
  case deferredDirtyDraft(targetPath: String)
  case refusedInvalidPath(reason: String)

  static func evaluateDesktopToNotebook(
    routeWorkspace: String,
    currentNotebookWorkingDirectory: String?,
    currentNotebookProjectPath: String?,
    currentMode: NotebookMode,
    notebookHasDirtyDraft: Bool
  ) -> WorkspaceSyncDisposition {
    guard routeWorkspace.hasPrefix("/") else {
      return .refusedInvalidPath(reason: "relative_workspace_path")
    }
    // Standardization can shorten /private/tmp to /tmp. Compare aliases here but pass the
    // original path to the notebook, which requires a resolved path and rejects symlinks.
    let target = URL(fileURLWithPath: routeWorkspace).standardizedFileURL.path
    if let working = currentNotebookWorkingDirectory,
       URL(fileURLWithPath: working).standardizedFileURL.path == target
    {
      return .alreadyAligned
    }
    if let project = currentNotebookProjectPath,
       URL(fileURLWithPath: project).standardizedFileURL.path == target
    {
      return .alreadyAligned
    }
    if notebookHasDirtyDraft {
      return .deferredDirtyDraft(targetPath: routeWorkspace)
    }
    return .openWorkspace(path: routeWorkspace, preserveMode: currentMode)
  }
}

extension NotebookConnectionChip: ComposerChip {}

#if SYNTH_NOTEBOOK
@MainActor
final class NotebookCodingHost {
  private static weak var activeHost: NotebookCodingHost?
  private static var pendingPublicRelease: NotebookPublicRevision?

  let controller: NotebookController
  let connection: NotebookConnectionChip
  private(set) weak var desktop: Desktop?
  private(set) var policy: NotebookLaunchPolicy
  private(set) var activeWorkingDirectory: String?
  private(set) var pendingDecisions = UnifiedPendingDecisions()
  private(set) var deferredDesktopSyncPath: String?
  lazy var evidence = NotebookEvidenceInspector(root: controller.service.owner)
  private(set) lazy var pooling: NotebookPoolingInspector = NotebookPoolingInspector(frame: .zero)
  var localPreviews = NotebookLocalPreviews()
  private(set) var codingThreadRoutes: [String: Destination] = [:]
  private var codingThreadOrder: [String] = []
  private(set) var triageThreads = [(String, Destination)]()
  let groupCache = NotebookGroupCache()
  private var foundRoutes: [String: Destination] = [:]
  private var olderThreads = OlderThreads.none
  private var showPins: (() -> Void)?

  var onWorkspaceSelectedFromNotebook: ((_ workingDirectory: String, _ notebookPath: String, _ title: String) -> Void)?
  var onSelectCodingRoute: ((Destination) -> Void)?
  /// The person looks for a thread with these words. The answer is `showFound`.
  var onFindThreads: ((String) -> Void)?
  var onOlderThreads: (() -> Void)?
  var onNewCodingThread: ((_ workingDirectory: String?) -> Void)?
  var onOpenManagerChat: (() -> Void)?
  var draftSnapshot: (() -> DraftBook?)?
  var onOpenWaitingQuestions: (() -> Void)?
  var onOpenSavedSessions: (() -> Void)?
  /// The attached run's companion. The app sets it; without one no run can be connected.
  var onRunRPC: (@MainActor (_ action: String, _ arguments: Object) async throws -> Object)? {
    didSet { ways.run = onRunRPC }
  }
  var computeRequest: ((Destination) -> NotebookComputeInspector.Request?)?
  private let ways: Ways
  private let writeupReview: NotebookWriteupReview
  private(set) var codingRun: String?
  private var codingBusy = false
  /// Callback hook for SUB-1144: routes Notebook selection/context + optional instruction to the coding agent.
  var onNotebookAskToAgent: ((_ context: NotebookObject, _ instruction: String?) -> Void)?

  @MainActor
  private final class Ways {
    var run: (@MainActor (String, Object) async throws -> Object)?

    func ask(_ action: String, _ arguments: Object) async throws -> Object {
      guard let run else { throw Refusal("notebook_run_unattached") }
      return try await run(action, arguments)
    }
  }

  private static func port(_ controller: NotebookController, _ ways: Ways) -> NotebookConnectionPort {
    let service = controller.service
    return NotebookConnectionPort(
      notebook: { [weak controller] in
        guard let controller, let id = controller.currentID, let root = controller.workspace.project else { return nil }
        return NotebookConnectionPort.Notebook(owner: service.owner.path, root: root, projectID: id,
          pageID: controller.workspace.state.pageID, blockID: controller.workspace.state.blockID)
      },
      run: { try await ways.ask($0, $1) },
      studio: { notebook, action, params in
        let request: NotebookObject = ["action": action, "params": params, "project_id": notebook.projectID]
        return try await NotebookService.background(request) { try service.run(notebook.root, request: $0) }
      })
  }

  init(desktop: Desktop, service: NotebookService, policy: NotebookLaunchPolicy) throws {
    guard let codingView = desktop.window.contentView else {
      throw NotebookService.Refusal(code: "missing_coding_surface")
    }
    self.desktop = desktop
    self.policy = policy
    desktop.setUnifiedHost(hosted: true)
    desktop.setAccountlessOffline(policy.accountlessOrOffline)
    controller = try NotebookController(window: desktop.window, service: service, coding: codingView)
    Self.typesetFormulas(in: controller.workspace)
    let ways = Ways()
    self.ways = ways
    writeupReview = NotebookWriteupReview { try await ways.ask($0, $1) }
    connection = NotebookConnectionChip(port: Self.port(controller, ways))
    controller.workspace.projectTree.unifiedCodingMode = true
    let chrome = controller.workspace.chrome
    chrome.groupActions = { [weak self] in self?.groupActions() ?? [] }
    chrome.showsCompute = { [weak self] in self?.computeRoute != nil }
    chrome.onBecomeKey = { [weak self] in
      self?.refreshGroup(force: true)
      self?.applyViewRules()
    }
    evidence.onShow = { [weak self] show in
      guard let self else { return }
      let workspace = controller.workspace
      if show {
        workspace.setInspector(evidence)
        workspace.setInspectorVisible(true)
      } else if workspace.inspectorView === evidence {
        workspace.setInspectorVisible(false)
        workspace.setInspector(controller.inspector.webView)
      }
    }
    evidence.profileChanged = { [weak self] in
      self?.controller.workspace.projectTree.endFind()
      self?.foundRoutes.removeAll()
      self?.localPreviews = NotebookLocalPreviews()
      self?.closeCompute()
      self?.hidePooling()
      self?.refreshGroup(force: true)
    }
    evidence.onCount = { [weak chrome] in chrome?.unread = $0 }
    evidence.onChooseThread = { [weak self] in self?.onSelectCodingRoute?($0) }
    evidence.isKnownThread = { [weak self] thread in self?.triageThreads.contains { $0.1 == thread } == true }
    evidence.onReviewThread = { [weak self] in
      guard let self else { return }
      self.showAgents()
      if self.desktop?.pendingApprovalCount ?? 0 > 0 { self.desktop?.openPendingApproval() }
      else if self.pendingDecisions.waitingQuestions > 0 { self.onOpenWaitingQuestions?() }
    }
    evidence.onNotice = { [weak desktop] in desktop?.say($0) }
    desktop.onLocalModel = { [weak self] thread, request, automatic in
      self?.presentModel(request, for: thread, automatic: automatic)
    }
    desktop.onServiceChange = { [weak self] in self?.recordServices() }
    recordServices()
    chrome.thread = desktop.threadName
    controller.onRun = { [weak self, weak desktop] params, project, id, fence in
      guard let self else { return nil }
      let directory = controller.activeWorkingDirectory ?? project
      let context = desktop?.runContext(in: directory, evidence: self.evidence)
      return controller.showRun(params, project: project, id: id, fence: fence, context: context)
    }
    desktop.onRunThreadChange = { [weak self] in
      self?.closeCompute()
      if let run = self?.controller.workspace.inspectorView as? NotebookRunInspector { run.onClose?() }
    }
    desktop.onThreadTitle = { [weak chrome] in chrome?.thread = $0 }
    chrome.perform = { [weak self] in self?.performMenuCommand($0) }
    chrome.bindReading(to: desktop)
    chrome.currentStyles = { [weak self] in
      guard let self, let url = self.groupCache.url else { return nil }
      return NotebookSidebarStyles(scope: url.deletingPathExtension().lastPathComponent, groups: self.groupCache.file.groups)
    }
    chrome.onDeskChange = { [weak self] in self?.refreshGroup(force: true) }
    chrome.openSelection = { [weak self] requested in
      guard let self, let thread = self.desktop?.openThread, self.evidence.hasResults,
            self.evidence.activeSource(for: thread) != nil else { return }
      if requested && !self.controller.workspace.inspectorVisible { self.evidence.show(true) }
      else if !requested && self.evidence.opened { self.evidence.show(false) }
    }
    evidence.allowLocalPreview = { [weak self] in
      guard let self else { return false }
      let workspace = self.controller.workspace
      return !workspace.inspectorVisible || workspace.inspectorView === self.evidence
    }
    evidence.openOnSelection = { [weak chrome] in
      guard let chrome else { return false }
      return chrome.deskOptions.evidenceOnSelection || chrome.deskOptions.focus == .inspector
    }
    evidence.onThreadLayout = { [weak self] thread in
      self?.controller.workspace.followThreadLayout(DraftKeeper.isAllowed ? thread?.place ?? "default" : "default")
    }
    desktop.onLocalProject = { [weak self] in self?.controller.projectCommand("open") }
    chrome.tools = { [weak desktop] in desktop?.workspaceTools() }
    chrome.session = { [weak desktop] in desktop?.sessionMenu() }
    chrome.settings = { [weak desktop] in desktop?.accountMenu() }
    // Thread navigation belongs to the coding session, even before a notebook opens.
    controller.workspace.bindTree(controller.recentProjects, bound: false)
    controller.workspace.account.hold(desktop.accountControls, in: controller.workspace)
    desktop.roomWithoutConversation = { [weak controller] in controller?.workspace.roomBelowBar }
    connection.onResize = { [weak desktop] in desktop?.composerChipResized() }
    desktop.setComposerChip(connection)
    Self.activeHost = self
    wireCallbacks(desktop: desktop)
  }

  private func wireCallbacks(desktop: Desktop) {
    controller.onProjectChanged = { [weak self] notebookPath, workingDirectory, _, title in
      self?.handleNotebookProjectChanged(
        notebookPath: notebookPath, workingDirectory: workingDirectory, title: title
      )
    }
    let inspector = desktop.chautauqua
    inspector.notebookOwner = controller.service.owner
    inspector.boundProject = { [weak controller] path in
      guard let controller, let active = controller.activeWorkingDirectory,
            ChautauquaLoader.canonical(path) == ChautauquaLoader.canonical(active) else { return nil }
      return controller.currentID
    }
    inspector.proposedTitle = { [weak desktop] in desktop?.planMenu.plan?.goal }
    inspector.onCreate = { [weak controller] project, template, title, reply in
      guard let controller else { return reply(.failure(NotebookBridge.Failure.unavailable)) }
      controller.createWorkflow(projectID: project, template: template, title: title, completion: reply)
    }
    inspector.onReview = { [weak controller, weak inspector] project, id, stage in
      guard let controller, controller.currentID == project else { return }
      inspector?.onClose?()
      controller.research("plan", patch: ["workflowID": id, "wfSelectionFor": id,
                                           "wfSelectedStage": stage as Any? ?? NSNull(), "reveal": "workflow"])
    }
    controller.onProjectBound = { [weak self, weak desktop] in
      // A route-driven open suppresses the echo callback, but its next thread still
      // belongs to the folder the notebook actually opened.
      if let folder = self?.controller.activeWorkingDirectory {
        self?.activeWorkingDirectory = folder
        desktop?.setActiveNotebookWorkspace(folder)
      }
      self?.followConnection()
      self?.readMacros()
      if let desktop, desktop.chautauquaOpen { desktop.chautauqua.reload() }
    }
    controller.onSourcesChanged = { [weak self] in self?.readMacros() }
    controller.onNotebookPendingChanged = { [weak self] count in
      self?.updateNotebookPendingCount(count)
    }
    controller.onWriteupDraft = { [weak self] root, question, review, redraw in
      guard let self else { return }
      let draft = NotebookWriteupReview.Draft(owner: controller.service.owner.path, root: root, question: question)
      writeupReview.shown(draft, review: review, redraw: redraw)
    }
    controller.onNotebookAskToAgent = { [weak self] context, instruction in
      self?.routeNotebookAskToAgent(context: context, instruction: instruction)
    }
    controller.workspace.onAddToChat = { [weak self] in self?.addToChat($0) }
    #if SYNTH_NOTEBOOK
    desktop.textRegionStore.onChange = { [weak self, weak desktop] regions in
      desktop?.textRegionChipBar.update(regions: regions)
      self?.controller.workspace.setReferencedTextRegions(regions)
    }
    desktop.onSelectTextRegion = { [weak self] region in
      self?.controller.workspace.revealTextRegion(region)
    }
    controller.workspace.onQuoteTextRegion = { [weak desktop] region in
      desktop?.attachTextRegion(region)
    }
    #endif
    controller.setDesktopAuthControl { @MainActor [weak desktop] action, params in
      guard let desktop else { return ["error": "desktop_unavailable"] }
      @MainActor func authSummary() -> NotebookObject {
        var rows: NotebookObject = [:]
        for kind in AuthProviderKind.allCases {
          let snap = desktop.authCoordinator.snapshot(for: kind)
          rows[kind.rawValue] = [
            "authenticated": snap.authenticated,
            "ready": snap.effectiveModelEligible,
            "identity_label": snap.identityLabel as Any? ?? NSNull(),
            "plan_label": snap.planLabel as Any? ?? NSNull(),
            "status_label": snap.conciseStatusLabel,
            "reason_category": snap.reasonCategory as Any? ?? NSNull(),
            "retry_action": snap.retryAction as Any? ?? NSNull(),
            "profile_source": snap.profileSource as Any? ?? NSNull(),
          ] as NotebookObject
        }
        return [
          "is_signing_in": desktop.authCoordinator.isSigningIn,
          "active_core_provider": desktop.authCoordinator.activeCoreProvider?.rawValue as Any? ?? NSNull(),
          "active_attempt_id": desktop.authCoordinator.activeAttemptId as Any? ?? NSNull(),
          "providers": rows,
        ]
      }
      switch action {
      case "status":
        return authSummary()
      case "sign_in":
        guard let provider = AuthProviderKind.parse(params["provider"] as? String) else {
          return ["error": "invalid_provider"]
        }
        let mode = (params["mode"] as? String).flatMap(AuthInteractionMode.init(rawValue:)) ?? .auto
        let reason = params["reason_category"] as? String
        desktop.beginAuth(provider, mode: mode, reasonCategory: reason)
        return ["started": true, "provider": provider.rawValue, "mode": mode.rawValue, "auth": authSummary()]
      case "cancel":
        desktop.cancelAccountAction()
        return ["cancelled": true, "auth": authSummary()]
      case "refresh":
        Task { @MainActor in await desktop.authCoordinator.refreshStatus() }
        return ["refreshed": true, "auth": authSummary()]
      default:
        return ["error": "unsupported_auth_action"]
      }
    }
    desktop.acceptDrops(of: NotebookWorkspace.blockDragType) { [weak self] in
      self?.controller.workspace.dropOnChat($0) ?? false
    }
    controller.workspace.acceptAnswers(of: ReplyEditor.dragType)
    ReplyEditor.mark = (NotebookClipboard.type, { NotebookClipboard.keep(Self.words($0, of: $1)) })
    controller.onCodingTreeCommand = { [weak self] action, id in
      self?.handleCodingTreeCommand(action, id: id) ?? false
    }
    controller.onOpenInboxRequested = { [weak self] in
      self?.handleOpenInbox() ?? false
    }
    desktop.retainedEvidence = { [weak self] in self?.evidence.retainedForReview($0) }
    evidence.bindTranscript(to: desktop)
    desktop.contextSource = { [weak self] source in
      guard let self else { return }
      switch source {
      case "notebook": controller.workspace.setMode(.split)
      case "source", "experiment": performMenuCommand(source)
      default: break
      }
    }
    desktop.onDelegateResearchSurface = { [weak self] target in
      self?.delegateResearchSurface(target)
    }
    desktop.onAccountMessage = { [weak self] message in
      guard let workspace = self?.controller.workspace, workspace.mode == .notebook else { return false }
      workspace.showNotice(message)
      return true
    }
    desktop.onPendingStateChanged = { [weak self] in
      self?.syncDesktopPendingState()
    }
    desktop.onManagerChanged = { [weak self] in
      self?.controller.workspace.projectTree.managerIsOpen = $0
    }
    controller.workspace.projectTree.managerIsOpen = desktop.toManager
    desktop.projectNavigationVisible = { [weak self] in
      guard let tree = self?.controller.workspace.projectTree else { return false }
      return !tree.isHidden && !tree.isOverlay && tree.frame.width > 0
    }
    controller.workspace.onAgentsChosen = { [weak desktop] in desktop?.leaveForThread() }
    controller.workspace.projectTree.codingThreadMenu = { [weak self] id in
      guard let self, let route = codingThreadRoutes[id] ?? foundRoutes[id] else { return nil }
      return self.desktop?.threadMenu(route)
    }
    controller.workspace.projectTree.codingThreadMatches = { [weak self] thread, query in
      guard let route = self?.codingThreadRoutes[thread.id] else { return false }
      return Desktop.Item(title: thread.title, destination: route).matches(query)
    }
    controller.workspace.projectTree.localMatches = { [weak self] in self?.localMatches($0) ?? [] }
    controller.workspace.projectTree.onHistory = { [weak self] in self?.onOpenSavedSessions?() }
    controller.workspace.projectTree.onFind = { [weak self] words in
      guard let self else { return }
      if let onFindThreads { onFindThreads(words) }
      else { controller.workspace.projectTree.showFound([], note: nil, for: words) }
    }
    desktop.onPinsChanged = { [weak self] in self?.showPins?() }
    desktop.onNeedsWidth = { [weak self] in self?.controller.workspace.makeRoomForAgents($0) }
    desktop.onUnifiedToggleSidebar = { [weak self] in
      self?.controller.workspace.toggleTree()
    }
  }

  static func openPublicRelease(_ link: NotebookPublicRevision) {
    if let host = activeHost { host.controller.openPublic(link) }
    else if pendingPublicRelease == nil { pendingPublicRelease = link }
  }

  /// INITIALROUTE names the project to open if the last one is gone. Without a connected session the app hears of it.
  func start(initialRoute: Destination?, connected: Bool = true) {
    if let resuming = NotebookSavedSessions.resuming {
      controller.open(resuming.workspace, action: "project/open", initialMode: .agents, notifyHost: false)
    } else if let route = initialRoute {
      let openRoute = { [controller, policy] in
        controller.open(
          route.workspace,
          action: "project/open",
          initialMode: policy.initialPreferredMode,
          notifyHost: !connected
        )
      }
      if !policy.returnsToLastProject || !controller.openLast(refused: openRoute) { openRoute() }
    } else {
      let defaultNewMode: NotebookMode? = policy.initialPreferredMode ?? .agents
      controller.start(defaultNewProjectMode: defaultNewMode)
    }
    if let pending = Self.pendingPublicRelease {
      Self.pendingPublicRelease = nil
      controller.openPublic(pending)
    }
  }

  func close() {
    if Self.activeHost === self { Self.activeHost = nil }
    evidence.flush()
    connection.close()
    writeupReview.stop()
    controller.close()
  }

  /// Words of a conversation as a page takes them. The path of its folder is not in them.
  static func words(_ text: String, of source: ReplySource) -> NotebookWords {
    guard let agent = source.agent else { return NotebookWords(text, by: .notRecorded, from: .elsewhere) }
    return NotebookWords(text, by: .agent, from: NotebookOrigin(
      kind: .conversation, conversation: NotebookOrigin.name(threadKey(for: source.conversation)),
      message: NotebookOrigin.name(source.message), agent: NotebookOrigin.cut(agent)))
  }

  static func threadKey(for destination: Destination) -> String {
    ThreadStates.key(destination)
  }

  static func codingThreadLinks(
    current: Destination?,
    recent: [Desktop.Item],
    pins: [Destination],
    marks: [Destination: ThreadMark] = [:],
    approvalPending: Bool,
    busy: Bool
  ) -> (links: [NotebookThreadLink], selectedID: String?, routeMap: [String: Destination]) {
    let latest = Dictionary(recent.map { (threadKey(for: $0.destination), $0) },
                            uniquingKeysWith: { first, next in next.destination == current ? next : first })
    let pinned = Set(pins.map(ThreadStates.key))
    var seen = Set<String>()
    let keys = pins.map(ThreadStates.key) + recent.map { threadKey(for: $0.destination) }
    let ordered = keys.compactMap { seen.insert($0).inserted ? latest[$0] : nil }
    var map = [String: Destination]()
    let links: [NotebookThreadLink] = ordered.map { item in
      let key = threadKey(for: item.destination)
      map[key] = item.destination
      let mark: ThreadMark? = item.destination != current ? marks[item.destination]
        : approvalPending ? .needsYou : busy ? .working : nil
      let state = switch mark {
      case .needsYou: "Review"  // The tree's word, as for a notebook thread that waits.
      case .working, .unread: mark?.word ?? ""
      case nil: ""
      }
      return NotebookThreadLink(id: key, parent: nil, title: item.displayTitle, state: state, pinned: pinned.contains(key),
                                archived: item.archived ? true : nil,
                                projectless: item.destination.privateConversation, lastEvent: item.lastEvent)
    }
    let selectedID = current.flatMap { map[threadKey(for: $0)] != nil ? threadKey(for: $0) : nil }
    return (links, selectedID, map)
  }

  func desktopDidUpdateRoutes(
    current: Destination?,
    recent: [Desktop.Item],
    pins: [Destination],
    marks: [Destination: ThreadMark] = [:],
    approvalPending: Bool,
    busy: Bool,
    waitingQuestions: Int,
    older: OlderThreads = .none
  ) {
    let built = Self.codingThreadLinks(
      current: current, recent: recent, pins: pins, marks: marks, approvalPending: approvalPending, busy: busy
    )
    codingThreadRoutes = built.routeMap
    triageThreads = built.links.filter { $0.archived != true }.compactMap { link in
      built.routeMap[link.id].map { (link.title, $0) }
    }
    codingThreadOrder = built.links.filter { $0.archived != true || $0.id == built.selectedID }.map(\.id)
    if codingRun != current.map(Self.threadKey) { hidePooling() }
    codingRun = current.map(Self.threadKey)
    refreshGroup()
    controller.workspace.followThreadLayout(DraftKeeper.isAllowed ? current?.place ?? "default" : "default")
    codingBusy = busy
    followConnection()
    olderThreads = older
    controller.workspace.projectTree.showCodingThreads(built.links, selected: built.selectedID, older: older.word)
    showPins = { [weak self] in
      guard let self else { return }
      let built = Self.codingThreadLinks(
        current: current, recent: recent, pins: Setup.pinned, marks: marks, approvalPending: approvalPending, busy: busy)
      codingThreadOrder = built.links.filter { $0.archived != true || $0.id == built.selectedID }.map(\.id)
      controller.workspace.projectTree.showCodingThreads(built.links, selected: built.selectedID, older: older.word)
    }
    pendingDecisions.codingApprovals = approvalPending ? 1 : 0
    pendingDecisions.waitingQuestions = max(0, waitingQuestions)
    pushPendingCount()
  }

  /// Threads that the list does not have, for the search with WORDS.
  func showFound(_ threads: [Desktop.Item], rest: ThreadRest, for words: String) {
    guard !words.isEmpty, controller.workspace.projectTree.query == words else { return }
    let built = Self.codingThreadLinks(current: nil, recent: threads, pins: [], approvalPending: false, busy: false)
    foundRoutes = built.routeMap
    controller.workspace.projectTree.showFound(built.links, note: rest.word, for: words)
  }

  private func followConnection() {
    let key = codingRun.flatMap { run in controller.workspace.project.map { run + "\n" + $0 } }
    connection.follow(key, busy: codingBusy)
  }

  func updateWaitingQuestionsCount(_ count: Int) {
    let sanitized = max(0, count)
    guard pendingDecisions.waitingQuestions != sanitized else { return }
    pendingDecisions.waitingQuestions = sanitized
    pushPendingCount()
  }

  func syncDesktopPendingState() {
    let approvals = desktop?.pendingApprovalCount ?? 0
    guard pendingDecisions.codingApprovals != approvals else { return }
    pendingDecisions.codingApprovals = approvals
    pushPendingCount()
  }

  private func updateNotebookPendingCount(_ count: Int) {
    pendingDecisions.notebookPending = max(0, count)
    pushPendingCount()
  }

  private func pushPendingCount() {
    controller.setExternalPendingCount(pendingDecisions.codingTotal)
  }

  @discardableResult
  func desktopDidChooseRoute(_ route: Destination) -> WorkspaceSyncDisposition {
    let disposition = WorkspaceSyncDisposition.evaluateDesktopToNotebook(
      routeWorkspace: route.workspace,
      currentNotebookWorkingDirectory: controller.activeWorkingDirectory,
      currentNotebookProjectPath: controller.workspace.project,
      currentMode: controller.workspace.mode,
      notebookHasDirtyDraft: controller.workspace.state.dirty
    )
    switch disposition {
    case .alreadyAligned:
      deferredDesktopSyncPath = nil
    case .deferredDirtyDraft(let targetPath):
      deferredDesktopSyncPath = targetPath
      controller.workspace.showNotice("Unsaved notebook draft · project sync deferred")
    case .refusedInvalidPath:
      controller.workspace.showNotice("Absolute project path required")
    case .openWorkspace(let path, let preserveMode):
      var isDir = ObjCBool(false)
      guard FileManager.default.fileExists(atPath: path, isDirectory: &isDir), isDir.boolValue else {
        controller.workspace.showNotice("Project folder unavailable")
        return .refusedInvalidPath(reason: "missing_workspace_directory")
      }
      deferredDesktopSyncPath = nil
      activeWorkingDirectory = path
      controller.open(path, action: "project/open", initialMode: preserveMode, notifyHost: false)
    }
    return disposition
  }

  private func handleNotebookProjectChanged(notebookPath: String, workingDirectory: String, title: String) {
    deferredDesktopSyncPath = nil
    activeWorkingDirectory = workingDirectory
    onWorkspaceSelectedFromNotebook?(workingDirectory, notebookPath, title)
  }

  /// Only the chosen text goes into the message. The access picker names its lines; the person still confirms there.
  func addToChat(_ quote: NotebookQuote) {
    var context: NotebookObject = ["kind": "block", "excerpt": quote.text, "place": quote.place,
                                   "share": NotebookShare(kind: .block, ids: quote.blockIDs).wire]
    if quote.blockIDs.count == 1 { context["target_id"] = quote.blockIDs[0] }
    routeNotebookAskToAgent(context: context, instruction: nil)
  }

  func routeNotebookAskToAgent(context: NotebookObject, instruction: String?) {
    if let custom = onNotebookAskToAgent {
      custom(context, instruction)
      return
    }
    if controller.workspace.mode == .notebook {
      controller.workspace.setMode(.split)
    }
    if let offered = context["share"] {
      do { connection.model.pick(try NotebookShare(wire: offered)) }
      catch { controller.workspace.showNotice(error.localizedDescription) }
    }
    var named = context
    if context["place"] == nil, let line = context["target_id"] as? String { named["place"] = controller.workspace.place(of: line) }
    desktop?.acceptNotebookAsk(context: named, instruction: instruction)
  }

  func delegateResearchSurface(_ target: String) {
    controller.research(target, selection: controller.workspace.currentSelection)
  }

  private func handleCodingTreeCommand(_ action: String, id: String?) -> Bool {
    switch action {
    case "coding-thread":
      guard let id, let route = codingThreadRoutes[id] ?? foundRoutes[id] else { return true }
      if controller.workspace.mode == .notebook {
        controller.workspace.setMode(.agents)
      }
      onSelectCodingRoute?(route)
      return true
    case "studio-group":
      if let id { groupCommand("studio-group/edit/" + id) }
      return true
    case "experiment":
      performMenuCommand(action)
      return true
    case "older-threads":
      if olderThreads != .loading { onOlderThreads?() }
      return true
    case "new-thread":
      if controller.workspace.mode == .notebook {
        controller.workspace.setMode(.split)
      }
      let route = codingRun.flatMap { codingThreadRoutes[$0] }
      let folder = route?.privateConversation == false ? route?.workspace : nil
      onNewCodingThread?(activeWorkingDirectory ?? folder)
      return true
    case "manager":
      if controller.workspace.mode == .notebook {
        controller.workspace.setMode(.agents)
      }
      onOpenManagerChat?()
      return true
    default:
      guard let command = NotebookThreadCommand(code: action) else { return false }
      perform(command)
      return true
    }
  }

  func perform(_ command: NotebookThreadCommand) {
    switch command {
    case .new: _ = handleCodingTreeCommand("new-thread", id: nil)
    case .manager: _ = handleCodingTreeCommand("manager", id: nil)
    case .find: controller.workspace.findThread()
    case .go(let index):
      if codingThreadOrder.indices.contains(index) { _ = handleCodingTreeCommand("coding-thread", id: codingThreadOrder[index]) }
    case .attach:
      let before = codingRun
      desktop?.perform(command)
      if codingRun != before { showAgents() }
    case .portals, .goal, .read:
      showAgents()
      desktop?.perform(command)
    case .rename, .pin: desktop?.perform(command)
    }
  }

  func showAgents() {
    if controller.workspace.mode == .notebook { controller.workspace.setMode(.agents) }
  }

  private func handleOpenInbox() -> Bool {
    if pendingDecisions.notebookPending == 0 && pendingDecisions.codingApprovals > 0 {
      if controller.workspace.mode == .notebook {
        controller.workspace.setMode(.agents)
      }
      desktop?.openPendingApproval()
      return true
    }
    if pendingDecisions.notebookPending == 0 && pendingDecisions.waitingQuestions > 0 {
      onOpenWaitingQuestions?()
      return true
    }
    return false
  }
}
#endif
