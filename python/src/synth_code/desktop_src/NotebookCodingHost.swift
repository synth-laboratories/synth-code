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
    let accountlessOrOffline = explicitOffline || resumingSavedSession || !hasSavedCodingSessions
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
      return .deferredDirtyDraft(targetPath: target)
    }
    return .openWorkspace(path: target, preserveMode: currentMode)
  }
}

extension NotebookConnectionChip: ComposerChip {}

@MainActor
final class NotebookCodingHost {
  private static weak var activeHost: NotebookCodingHost?
  private static var pendingPublicRelease: NotebookPublicRevision?

  let controller: NotebookController
  let connection: NotebookConnectionChip
  private weak var desktop: Desktop?
  private(set) var policy: NotebookLaunchPolicy
  private(set) var activeWorkingDirectory: String?
  private(set) var pendingDecisions = UnifiedPendingDecisions()
  private(set) var deferredDesktopSyncPath: String?
  private var codingThreadRoutes: [String: Destination] = [:]
  private var codingThreadOrder: [String] = []
  private var showPins: (() -> Void)?

  var onWorkspaceSelectedFromNotebook: ((_ workingDirectory: String, _ notebookPath: String, _ title: String) -> Void)?
  var onSelectCodingRoute: ((Destination) -> Void)?
  var onNewCodingThread: ((_ workingDirectory: String?) -> Void)?
  var onOpenManagerChat: (() -> Void)?
  var onOpenWaitingQuestions: (() -> Void)?
  var onOpenSavedSessions: (() -> Void)?
  /// The attached run's companion. The app sets it; without one no run can be connected.
  var onRunRPC: ((_ action: String, _ arguments: Object) async throws -> Object)? {
    didSet { ways.run = onRunRPC }
  }
  private let ways: Ways
  private let writeupReview: NotebookWriteupReview
  private var codingRun: String?
  private var codingBusy = false
  /// Callback hook for SUB-1144: routes Notebook selection/context + optional instruction to the coding agent.
  var onNotebookAskToAgent: ((_ context: NotebookObject, _ instruction: String?) -> Void)?

  @MainActor
  private final class Ways {
    var run: ((String, Object) async throws -> Object)?

    func ask(_ action: String, _ arguments: Object) async throws -> Object {
      guard let run else { throw Refusal("notebook_run_unattached") }
      return try await run(action, arguments)
    }
  }

  /// The rows of WORKSPACE show formulas as the conversation beside them does.
  static func typesetFormulas(in workspace: NotebookWorkspace) {
    var coming = [Formula]()
    NotebookInlineFormatter.typeset = { [weak workspace] source in
      let text = FormulaReader.shared.read(source)
      guard text.formulas.count == 1 else { return .source }
      if FormulaPictures.shared.picture(text.formulas[0]) == nil {
        coming += text.formulas
        if !FormulaPictures.shared.ready(coming, for: .notebook, then: { coming = []; workspace?.redrawRows() }) { return .coming }
        coming = []
      }
      let row = NSMutableAttributedString(string: text.marked, attributes: [.font: NotebookWorkspace.font(false), .foregroundColor: NotebookWorkspace.text])
      text.drawn(row, size: 14, ink: NotebookWorkspace.text)
      guard row.containsAttachments else { return .source }
      row.removeAttribute(.paragraphStyle, range: NSRange(location: 0, length: row.length))
      return .drawn(row)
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
        try await Task.detached {
          try service.run(notebook.root, request: ["action": action, "params": params, "project_id": notebook.projectID])
        }.value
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
    controller.onProjectBound = { [weak self] in self?.followConnection() }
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
    desktop.acceptDrops(of: NotebookWorkspace.blockDragType) { [weak self] in
      self?.controller.workspace.dropOnChat($0) ?? false
    }
    controller.workspace.acceptAnswers(of: ReplyEditor.dragType)
    controller.onCodingTreeCommand = { [weak self] action, id in
      self?.handleCodingTreeCommand(action, id: id) ?? false
    }
    controller.onOpenInboxRequested = { [weak self] in
      self?.handleOpenInbox() ?? false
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
    controller.workspace.projectTree.codingThreadMenu = { [weak self] id in
      guard let self, let route = codingThreadRoutes[id] else { return nil }
      return self.desktop?.threadMenu(route)
    }
    controller.workspace.projectTree.codingThreadMatches = { [weak self] thread, query in
      guard let route = self?.codingThreadRoutes[thread.id] else { return false }
      return Desktop.Item(title: thread.title, destination: route).matches(query)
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
      let defaultNewMode: NotebookMode? = policy.initialPreferredMode ?? (policy.accountlessOrOffline ? .split : nil)
      controller.start(defaultNewProjectMode: defaultNewMode)
    }
    if let pending = Self.pendingPublicRelease {
      Self.pendingPublicRelease = nil
      controller.openPublic(pending)
    }
  }

  func close() {
    if Self.activeHost === self { Self.activeHost = nil }
    connection.close()
    writeupReview.stop()
    controller.close()
  }

  static func threadKey(for destination: Destination) -> String {
    destination.workspace + "\n" + destination.run
  }

  static func codingThreadLinks(
    current: Destination?,
    recent: [Desktop.Item],
    pins: [Destination],
    approvalPending: Bool,
    busy: Bool
  ) -> (links: [NotebookThreadLink], selectedID: String?, routeMap: [String: Destination]) {
    var ordered = [Desktop.Item]()
    var seen = Set<Destination>()
    for pinned in pins {
      if let item = recent.first(where: { $0.destination == pinned }), seen.insert(pinned).inserted {
        ordered.append(item)
      }
    }
    for item in recent where seen.insert(item.destination).inserted {
      ordered.append(item)
    }
    var map = [String: Destination]()
    let links: [NotebookThreadLink] = ordered.map { item in
      let key = threadKey(for: item.destination)
      map[key] = item.destination
      let isCurrent = item.destination == current
      let state: String
      if isCurrent && approvalPending {
        state = "Review"
      } else if isCurrent && busy {
        state = "Working"
      } else {
        state = ""
      }
      return NotebookThreadLink(id: key, parent: nil, title: item.title, state: state, pinned: pins.contains(item.destination))
    }
    let selectedID = current.flatMap { map[threadKey(for: $0)] != nil ? threadKey(for: $0) : nil }
    return (links, selectedID, map)
  }

  func desktopDidUpdateRoutes(
    current: Destination?,
    recent: [Desktop.Item],
    pins: [Destination],
    approvalPending: Bool,
    busy: Bool,
    waitingQuestions: Int
  ) {
    let built = Self.codingThreadLinks(
      current: current, recent: recent, pins: pins, approvalPending: approvalPending, busy: busy
    )
    codingThreadRoutes = built.routeMap
    codingThreadOrder = built.links.map(\.id)
    codingRun = current.map(Self.threadKey)
    codingBusy = busy
    followConnection()
    controller.workspace.projectTree.showCodingThreads(built.links, selected: built.selectedID)
    showPins = { [weak self] in
      guard let self else { return }
      let built = Self.codingThreadLinks(
        current: current, recent: recent, pins: Setup.pinned, approvalPending: approvalPending, busy: busy)
      codingThreadOrder = built.links.map(\.id)
      controller.workspace.projectTree.showCodingThreads(built.links, selected: built.selectedID)
    }
    pendingDecisions.codingApprovals = approvalPending ? 1 : 0
    pendingDecisions.waitingQuestions = max(0, waitingQuestions)
    pushPendingCount()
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
      guard let id, let route = codingThreadRoutes[id] else { return true }
      if controller.workspace.mode == .notebook {
        controller.workspace.setMode(.agents)
      }
      onSelectCodingRoute?(route)
      return true
    case "new-thread":
      if controller.workspace.mode == .notebook {
        controller.workspace.setMode(.split)
      }
      onNewCodingThread?(activeWorkingDirectory)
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
    case .portals:
      showAgents()
      desktop?.perform(command)
    case .rename, .pin: desktop?.perform(command)
    }
  }

  private func showAgents() {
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

  func performMenuCommand(_ code: String) {
    if let command = NotebookThreadCommand(code: code) {
      perform(command)
    } else if code == "sessions" {
      onOpenSavedSessions?()
    } else if code.hasPrefix("project/") {
      controller.projectCommand(String(code.dropFirst(8)))
    } else if code.hasPrefix("mode/") {
      controller.workspace.switchMode(String(code.dropFirst(5)))
    } else if code == "inspect" {
      controller.workspace.toggleInspector()
    } else if code == "sidebar" {
      controller.workspace.toggleTree()
    } else if code == "focus-sidebar" {
      controller.workspace.focusTree()
    } else if code == "capture" {
      controller.workspace.quickCapture()
    } else {
      controller.research(code, selection: controller.workspace.currentSelection)
    }
  }
}

extension NotebookController {
  /// Opens the project the person left. False when its folder is gone. REFUSED runs when the folder does not open.
  func openLast(refused: (() -> Void)? = nil) -> Bool {
    guard let path = workspace.lastProjectPath, FileManager.default.fileExists(atPath:path) else { return false }
    let expected = recentProjects.first(where:{ $0.path == path })?.id
    open(path,action:"project/overview",expectedID:expected,refused:refused)
    return true
  }
}
