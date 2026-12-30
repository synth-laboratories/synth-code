// One window, two independently restorable local panels, one notebook editor.
import AppKit
import WebKit

@MainActor
final class NotebookController: NSObject {
  let workspace: NotebookWorkspace
  let service: NotebookService
  let state: NotebookLocalState
  let inspector: NotebookPanel
  let agents: NotebookPanel?
  private(set) var community: NotebookCommunity?
  private(set) var repository: NotebookRepositoryCoordinator?
  private let agentHome = NSView()
  private var agentDocked = false
  private var returnInspector = false
  private weak var returnFocus: NSResponder?
  let documentSplit = NSSplitView()
  let pdf = NotebookPDFPane()
  /// The app itself moves the divider: that is no choice of the person's. Used by `NotebookDocumentSplit.swift`.
  var documentSplitUpdating = false
  private let edits = DispatchQueue(label:"synth.notebook.edits",qos:.userInitiated)
  private let operations = OperationQueue()
  private let html: String
  let window: NSWindow
  private var overview: NotebookObject?
  private(set) var generation = UUID().uuidString
  private var opening = UUID()
  private var activityTimer: Timer?
  private var lastUpdate: [Date] = []
  private var pendingCheck = false
  var leanWatch: NotebookLeanWatch?
  private var lastNotice: String?
  private let chooser = NotebookFileChooser()
  /// What the panels show as chosen. Only this is matched or written to a file.
  private(set) var shownSelection: NotebookSelection?
  private(set) var notebookPendingCount = 0
  private(set) var externalPendingCount = 0
  var totalPendingCount: Int { max(0, notebookPendingCount) + max(0, externalPendingCount) }
  var activeWorkingDirectory: String? { overview?["working_directory"] as? String ?? workspace.project }
  var onProjectChanged: ((_ notebookPath: String, _ workingDirectory: String, _ projectID: String, _ title: String) -> Void)?
  var canBindWorkspace: ((_ workingDirectory: String) -> Bool)?
  var onProjectBound: (() -> Void)?, onSourcesChanged: (() -> Void)?
  var onNotebookPendingChanged: ((Int) -> Void)?
  /// The write-up page was given this draft. The last argument draws it again.
  var onWriteupDraft: ((_ root: String, _ question: String?, _ review: NotebookObject?, _ redraw: @escaping () -> Void) -> Void)?
  var onNotebookAskToAgent: ((_ context: NotebookObject, _ instruction: String?) -> Void)?
  var onCodingTreeCommand: ((_ action: String, _ id: String?) -> Bool)?
  var onOpenInboxRequested: (() -> Bool)?
  var onRun: ((_ params: NotebookObject, _ project: String, _ id: String, _ generation: String) -> NotebookRunPresentation?)?
  var currentID: String? { overview?["id"] as? String }
  var indexedFiles: [String] { overview?["files"] as? [String] ?? [] }

  /// Only the worker's terminal snapshot can say that an inventory is ready or partial.
  var inventorySummary: String {
    guard let files = overview?["files"] as? [String] else { return currentID == nil ? "No project" : "Unavailable" }
    let count = files.count == 1 ? "1 file" : "\(files.count) files"
    return overview?["inventory_limited"] as? Bool == true ? count + " · Partial" : count + " · Ready"
  }
  private var panels: [NotebookPanel] { [agents, inspector].compactMap { $0 } }

  init(window: NSWindow, service: NotebookService, coding: NSView? = nil) throws {
    self.window = window
    self.service = service
    state = NotebookLocalState(directory:service.owner)
    html = try String(contentsOf:service.resources.appendingPathComponent("studio.html"),encoding:.utf8)
    inspector = NotebookPanel(position:"inspector",html:html)
    agents = coding == nil ? NotebookPanel(position:"agents",html:html) : nil
    workspace = NotebookWorkspace(agents:coding ?? agentHome,defaults:state)
    super.init()
    if let agents {
      agentHome.addSubview(agents.webView)
      agents.webView.autoresizingMask = [.width,.height]
      agents.webView.frame = agentHome.bounds
    }
    operations.name = "synth.notebook.operations"
    operations.maxConcurrentOperationCount = 6
    operations.qualityOfService = .userInitiated
    documentSplit.isVertical = true
    documentSplit.dividerStyle = .thin
    documentSplit.delegate = self
    documentSplit.addArrangedSubview(workspace)
    documentSplit.addArrangedSubview(pdf)
    pdf.isHidden = true
    window.contentView = documentSplit
    workspace.setInspector(inspector.webView)
    for panel in panels { panel.controller = self }
    workspace.onRequest = { [weak self] request, completion in
      guard let self, request.project == self.workspace.project else {
        completion(.failure(NotebookBridge.Failure.refused("project_changed")))
        return
      }
      let bridge = NotebookBridge(python:service.python,project:request.project)
      self.edits.async {
        let result = Result { try bridge.run(request) }
        DispatchQueue.main.async { completion(result) }
      }
    }
    workspace.images.ask(for: workspace) { [weak self] in self?.submit($0, $1, completion: $2) }
    workspace.onModeChanged = { [weak self] mode in
      guard let self, mode != .notebook, self.agentDocked else { return }
      self.workspace.setInspectorVisible(false)
    }
    workspace.onInspectorHidden = { [weak self] in self?.undockConversation() }
    workspace.onOpenRecent = { [weak self] entry in
      self?.open(entry.path,action:"project/overview",expectedID:entry.id)
    }
    workspace.onTreeAction = { [weak self] action,id in self?.treeAction(action,id:id) }
    workspace.onOpenThread = { [weak self] id, turn in
      self?.research("ask",patch:["thread_id":id,"focusTurn":turn,"follow":false])
    }
    workspace.onInlineTaskAction = { [weak self] action, task in
      self?.handleInlineTaskAction(action, task: task)
    }
    workspace.onChooseProject = { [weak self] in self?.projectCommand("open") }
    workspace.onCreateProject = { [weak self] in self?.projectCommand("create") }
    workspace.onSelectionChanged = { [weak self] _ in self?.syncSelection() }
    workspace.onResearchAction = { [weak self] name, selected in
      if name == "analyst" || name == "reviewer" {
        self?.research("ask",selection:selected,patch:["thread_id":NSNull(),
          "analyst":name == "analyst" ? "Analyst":"Reviewer","pendingTurn":NSNull(),
          "includeHistory":false,"mode":"queue"])
      } else { self?.research(name, selection:selected) }
    }
    workspace.onProjectReady = { [weak self] _, _ in self?.checkActivity(force:true) }
    community = makeCommunityCoordinator()
    repository = makeRepositoryCoordinator()
    activityTimer = Timer.scheduledTimer(withTimeInterval:1.5,repeats:true) { [weak self] _ in
      Task { @MainActor in self?.checkActivity() }
    }
    #if SYNTH_DEVELOPMENT_CONTROL
    development.start()
    #endif
  }

  #if SYNTH_DEVELOPMENT_CONTROL
  private lazy var development = DevelopmentControl(
    folder: service.owner, window: { [weak self] in self?.window },
    current: { [weak self] in self.flatMap { DevelopmentView(rawValue: $0.workspace.mode.rawValue) } ?? .agents },
    show: { [weak self] view in
      guard let self else { return false }
      if let mode = NotebookMode(rawValue: view.rawValue) { workspace.setMode(mode) } else {
        guard currentID != nil else { return false }
        if workspace.mode == .agents { workspace.setMode(.notebook) }
        research(view.rawValue, patch: view == .inbox ? ["allProjects": false] : [:])
      }
      return true
    })
  #endif

  func start(defaultNewProjectMode: NotebookMode? = nil) {
    let args = CommandLine.arguments
    if let i = args.firstIndex(of:"--notebook-project"), args.indices.contains(i+1) { open(args[i+1], action:"project/open"); return }
    #if SYNTH_NOTEBOOK
    if openLast() { return }
    #endif
    let path = service.library.appendingPathComponent("Personal").path
    let exists = FileManager.default.fileExists(atPath: path)
    open(path, action: exists ? "project/overview" : "project/create", initialMode: exists ? nil : defaultNewProjectMode)
  }

  func setExternalPendingCount(_ count: Int) {
    let sanitized = max(0, count)
    guard sanitized != externalPendingCount else { return }
    externalPendingCount = sanitized
    workspace.setPendingCount(totalPendingCount)
  }

  func close() {
    community?.close()
    repository?.close()
    activityTimer?.invalidate()
    leanWatch = nil
    workspace.remember()
    panels.forEach { $0.close() }
    service.shutdown()
  }

  private func selectionData(_ chosen: NotebookSelection? = nil) -> Any {
    shownSelection = chosen ?? workspace.currentSelection
    guard let selected = shownSelection, selected.projectID == currentID else { return NSNull() }
    do { return try JSONSerialization.jsonObject(with:JSONEncoder().encode(selected)) }
    catch { workspace.showNotice("Selection unavailable"); return NSNull() }
  }

  private func syncSelection() {
    guard currentID != nil else { return }
    let data: NotebookObject = ["type":"selection","generation":generation,"selection":selectionData()]
    for panel in panels { panel.send(data) }
    if state.error != nil { workspace.showNotice("Local draft could not be saved") }
  }

  private func bind(_ panel: NotebookPanel) {
    if let overview {
      panel.send(["type":"init","generation":generation,"position":panel.position,
        "sharedConversation":agents != nil,
        "liveAgentBridge":onNotebookAskToAgent != nil,
        "community":community != nil && panel === inspector,
        "repository":repository != nil && panel === inspector,
        "project":overview,"selection":selectionData()])
    } else {
      panel.send(["type":"empty","message":lastNotice ?? "Local workspace"])
    }
  }

  func restore(_ panel: NotebookPanel) {
    panel.webView.loadHTMLString(html,baseURL:nil)
    bind(panel)
  }

  private func submit(_ project: String, _ request: NotebookObject,
    completion: @escaping (Result<NotebookObject,Error>) -> Void) {
    submit(project, request, inventoryProgress: nil, completion: completion)
  }

  private func submit(_ project: String, _ request: NotebookObject,
    inventoryProgress: ((NotebookInventoryProgress) -> Void)?,
    completion: @escaping (Result<NotebookObject,Error>) -> Void) {
    let runtime = service
    let bytes: Data
    do { bytes = try JSONSerialization.data(withJSONObject: request) }
    catch { completion(.failure(error)); return }
    let publish: @MainActor @Sendable (NotebookInventoryProgress) -> Void = { inventoryProgress?($0) }
    let finish: @MainActor @Sendable (Result<NotebookObject, Error>) -> Void = { completion($0) }
    let tracksProgress = inventoryProgress != nil
    operations.addOperation {
      let report: (NotebookInventoryProgress) -> Void = { progress in
        DispatchQueue.main.async { publish(progress) }
      }
      let result = Result {
        guard let local = try JSONSerialization.jsonObject(with: bytes) as? NotebookObject else {
          throw NotebookService.Refusal(code: "invalid_request")
        }
        return try runtime.run(project, request: local, inventoryProgress: tracksProgress ? report : nil)
      }
      Task { @MainActor in finish(result) }
    }
  }
  #if SYNTH_NOTEBOOK
  func inspectCell(_ project: String, id: String, action: String, digest: String, stop: Bool,
                   completion: @escaping (Result<NotebookObject, Error>) -> Void) {
    let operation = stop ? "experiment/cell_cancel" : "experiment/cell_progress"
    let scope = ["action_id": action, "approval_digest": digest]
    submit(project, ["action": operation, "project_id": id, "params": scope], completion: completion)
  }
  #endif

  func createWorkflow(projectID: String, template: String, title: String,
                      completion: @escaping (Result<String, Error>) -> Void) {
    guard currentID == projectID, let project = workspace.project else {
      completion(.failure(NotebookBridge.Failure.refused("project_changed")))
      return
    }
    let params = ["template": template, "title": title]
    submit(project, ["action": "workflow/create", "project_id": projectID, "params": params]) { result in
      completion(result.flatMap { response in
        guard let saved = response["workflow"] as? NotebookObject,
              saved["project_id"] as? String == projectID,
              saved["template"] as? String == template,
              let id = saved["workflow_id"] as? String, !id.isEmpty
        else { return .failure(NotebookBridge.Failure.unconfirmed) }
        return .success(id)
      })
    }
  }

  private func bindProject(_ project: NotebookRecentProject, pages: [NotebookObject]) {
    let recent = [project] + recentProjects.filter {
      $0.path != project.path && ($0.id != project.id || FileManager.default.fileExists(atPath: $0.path))
    }.prefix(15)
    if let data = try? JSONEncoder().encode(recent) {
      state.set(data,forKey:"notebook.recent-projects.v1")
    }
    workspace.bindTree(recent)
    let titles: [NotebookPage] = pages.compactMap { page in
      guard let id = page["id"] as? String, let title = page["title"] as? String else { return nil }
      return NotebookPage(id:id,title:title)
    }
    workspace.projectTree.showPages(titles,selected:workspace.state.pageID)
  }

  private func treeAction(_ action: String, id: String?) {
    if onCodingTreeCommand?(action, id) == true { return }
    switch action {
    case "open","create","example": projectCommand(action)
    case "page":
      if let id { workspace.navigate(pageID:id) }
    case "today": workspace.goToToday()
    case "new-page":
      if workspace.mode == .agents { workspace.setMode(.notebook) }
      workspace.createPageWhenReady()
    case "new-thread","thread":
      if workspace.mode == .notebook { workspace.setMode(.split) }
      research("ask",patch:["thread_id":id as Any? ?? NSNull(),"plan":NSNull(),"pendingTurn":NSNull()])
    case "source","palette","inbox","access","review","tools","evidence","experiment","theory","paper","plan","handoff","roam","graph":
      research(action,selection:workspace.currentSelection)
    default: break
    }
  }

  func open(_ path: String, action: String, initialMode: NotebookMode? = nil,
            expectedID: String? = nil, showThread: String? = nil, showInbox: Bool = false,
            notifyHost: Bool = true, relink: (former: String, selected: String)? = nil,
            refused: (() -> Void)? = nil) {
    guard path.hasPrefix("/") else { workspace.showNotice("Absolute project path required"); return }
    guard (action == "project/relink") == (relink != nil), relink == nil || expectedID != nil else {
      refused?()
      return
    }
    let token = UUID()
    opening = token
    workspace.chrome.inventoryProgress = nil
    workspace.chrome.preparingProject = URL(fileURLWithPath: path).lastPathComponent
    var request: NotebookObject = ["action":action]
    if let expectedID { request["project_id"] = expectedID }
    if let relink {
      request["params"] = ["former": relink.former, "selected": relink.selected]
    }
    let progress: (NotebookInventoryProgress) -> Void = { [weak self] count in
      guard let self, token == self.opening, self.workspace.chrome.preparingProject != nil else { return }
      self.workspace.chrome.inventoryProgress = count
    }
    submit(path, request, inventoryProgress: NotebookInventoryProgress.actions.contains(action) ? progress : nil) {
      [weak self] result in
      guard let self, token == self.opening else { return }
      defer { if token == self.opening { self.workspace.chrome.preparingProject = nil } }
      do {
        let overview = try result.get()
        guard let title = overview["title"] as? String, let projectID = overview["id"] as? String,
              expectedID == nil || projectID == expectedID else {
          throw NotebookService.Refusal(code:"invalid_project")
        }
        let resolved = overview["path"] as? String ?? path
        let workingDirectory = overview["working_directory"] as? String ?? resolved
        if notifyHost, self.canBindWorkspace?(workingDirectory) == false {
          self.workspace.chrome.history.observe("Project", "Unchanged")
          self.workspace.showNotice("Project unchanged · current thread still attached")
          return
        }
        guard token == self.opening else { return }
        self.pdf.dismiss()
        self.undockConversation()
        if self.workspace.inspectorView is NotebookRunPresentation {
          self.workspace.setInspector(self.inspector.webView)
        }
        (self.returnFocus, self.leanWatch, self.generation) = (nil, nil, UUID().uuidString)
        self.overview = overview
        self.workspace.chrome.history.observe("Project", self.inventorySummary)
        self.workspace.selectProject(resolved)
        self.state.rememberFolder(workingDirectory,of:resolved)
        self.community?.bind(project:projectID,path:resolved)
        self.bindProject(NotebookRecentProject(id:projectID,title:title,path:resolved,workingDirectory:workingDirectory),
          pages:overview["pages"] as? [NotebookObject] ?? [])
        self.onProjectBound?()
        self.window.title = title + "  ·  Synth Code"
        self.panels.forEach { self.bind($0) }
        if let initialMode { self.workspace.setMode(initialMode) }
        else if action=="project/example" || action=="project/initialize" {
          self.workspace.setMode(.notebook)
        }
        if let showThread { self.treeAction("thread",id:showThread) }
        if showInbox { self.research("inbox",patch:["allProjects":false]) }
        if notifyHost {
          self.onProjectChanged?(resolved, workingDirectory, projectID, title)
        }
        self.flushIncomingRelease()
        self.lastUpdate = []
        self.checkActivity(force:true)
      } catch {
        self.workspace.chrome.history.observe("Project", "Unavailable")
        if let refused { return refused() }
        self.lastNotice = error.localizedDescription
        self.workspace.showNotice(error.localizedDescription)
        if self.overview == nil {
          self.workspace.projectTree.showNotebookFailure(error.localizedDescription)
          self.panels.forEach { self.bind($0) }
        }
        else { self.panels.forEach { $0.send(["type":"notice","generation":self.generation,
          "message":error.localizedDescription]) } }
      }
    }
  }

  private func undockConversation() {
    guard agentDocked, let agents else { return }
    agentDocked = false
    workspace.setInspector(inspector.webView)
    agentHome.addSubview(agents.webView)
    agents.webView.frame = agentHome.bounds
  }

  private func dockConversation() {
    guard !agentDocked, let agents else { return }
    agents.webView.removeFromSuperview()
    workspace.setInspector(agents.webView)
    agentDocked = true
  }

  func research(_ name: String, selection: NotebookSelection? = nil, patch: NotebookObject = [:]) {
    if name == "inbox", patch.isEmpty, onOpenInboxRequested?() == true { return }
    guard currentID != nil else { return }
    if name == NotebookWorkspace.authorsCommand { workspace.toggleAuthors(); return }
    var args = patch
    if name == "ask", let selected = selection, let id = selected.blockID, !selected.text.isEmpty {
      var context: NotebookObject = ["kind":"block","target_id":id,"revision":selected.revision,
        "excerpt":selected.selectedText.isEmpty ? selected.text:selected.selectedText,
        "project_id":selected.projectID,"project":selected.project]
      if let pageID = selected.pageID { context["page_id"] = pageID }
      if !selected.selectedText.isEmpty, let start = selected.start { context["start"] = start }
      args["context"] = context
      args["plan"] = NSNull()
      args["intent"] = "answer"
    }
    if name == "ask", agents == nil, let handler = onNotebookAskToAgent,
       args["forceNotebookPanel"] as? Bool != true, args["analyst"] == nil,
       (args["thread_id"] == nil || args["thread_id"] is NSNull)
    {
      let instruction = args["instruction"] as? String
      if var context = args["context"] as? NotebookObject {
        if let id = selection?.blockID, id == context["target_id"] as? String {
          context["share"] = NotebookShare(kind:.block,ids:[id]).wire
        }
        handler(context, instruction)
        return
      } else if let instruction, !instruction.isEmpty {
        handler(["kind": "project", "project_id": currentID ?? ""], instruction)
        return
      }
    }
    if name == "palette" {
      returnFocus = window.firstResponder
      returnInspector = workspace.inspectorVisible && !agentDocked
    }
    if name == "ask", let agents {
      if workspace.mode == .notebook {
        dockConversation()
        workspace.setInspectorVisible(true)
      } else { workspace.setInspectorVisible(false) }
      agents.send(["type":"show","generation":generation,"name":"ask","patch":args,"selection":selectionData(selection)])
      return
    }
    undockConversation()
    if workspace.inspectorView !== inspector.webView { workspace.setInspector(inspector.webView) }
    workspace.setInspectorVisible(true)
    inspector.send(["type":"show","generation":generation,"name":name,"patch":args,"selection":selectionData(selection)])
    if name == "palette" { window.makeFirstResponder(inspector.webView) }
  }

  private func choose(_ kind: String, suggested: String, completion: @escaping (String?) -> Void) {
    chooser.choose(kind, suggested: suggested, library: service.library, window: window, completion: completion)
  }

  func projectCommand(_ command: String) {
    if command == "terminal" {
      guard let path = overview?["working_directory"] as? String ?? workspace.project else { return }
      // Open a terminal only for an explicit owner action. No project commands
      // or model text cross this boundary.
      NSWorkspace.shared.open([URL(fileURLWithPath:path,isDirectory:true)],
        withApplicationAt:URL(fileURLWithPath:"/System/Applications/Utilities/Terminal.app"),
        configuration:NSWorkspace.OpenConfiguration()) { [weak self] _, error in
          if error != nil { DispatchQueue.main.async { [weak self] in self?.workspace.showNotice("Terminal unavailable") } }
        }
      return
    }
    guard ["open","create","initialize","example"].contains(command) else { return }
    let kind = command == "open" || command == "initialize" ? "open-folder":"new-folder"
    let name = command == "example" ? "Research examples" : "My notebook"
    choose(kind,suggested:name) { [weak self] path in
      guard let self, let path else { return }
      self.open(path,action:"project/"+command)
    }
  }

  func receive(_ sender: NotebookPanel, type: String, message: NotebookObject,
    reply: @escaping NotebookPanel.Reply) {
    if type == "projectCommand", let name = message["command"] as? String {
      if currentID == nil || message["generation"] as? String == generation {
        projectCommand(name); reply(["data":true])
      } else { reply(["error":"project_changed"]) }
      return
    }
    guard let id = currentID, let path = workspace.project,
      message["projectID"] as? String == id, message["generation"] as? String == generation
    else { reply(["error":"project_changed"]); return }
    let fence = generation
    switch type {
    case "community":
      handleCommunityMessage(sender, fence: fence, message: message, reply: reply); return
    case "repository":
      handleRepositoryMessage(sender, id: id, folder: path, fence: fence, message: message, reply: reply); return
    case "request":
      guard let action = message["action"] as? String, let params = message["params"] as? NotebookObject,
        !["project/create","project/initialize","project/example","project/open","project/relink"].contains(action) else {
        reply(["error":"invalid_action"]); return
      }
      if workspace.waitsForText(action) { reply(["error":"unsaved_text"]); return }
      let run = action == "experiment/cell_run" && sender === inspector
        ? onRun?(params, path, id, fence) : nil
      submit(path,["action":action,"params":params,"project_id":id]) { [weak self, weak run] result in
        guard let self, self.generation == fence else { reply(["error":"project_changed"]); return }
        switch result {
        case .success(let data):
          if let run, self.workspace.inspectorView === run { run.observe(data) }
          if action == "project/overview" {
            self.overview = data
            if self.workspace.chrome.preparingProject == nil {
              self.workspace.chrome.history.observe("Project", self.inventorySummary)
            }
            self.moveLeanWatch()
          }
          if action == "handoff/export" { self.repository?.exported(data,project:id) }
          self.workspace.pageRestored(action, data)
          reply(["data":data])
          if let draft = NotebookShownDraft(action: action, params: params, data: data) {
            self.onWriteupDraft?(path, draft.question, draft.review) { [weak sender] in
              sender?.send(["type":"writeup","generation":fence])
            }
          }
          if ["agent/dispatch","agent/stop","threads/decide","review/accept","review/undo","review/propose","review/reject","review/recover",
              "theory/save_notes","roam/import","roam/undo","project/recover","experiment/plot_question",
              "access/review/decide","access/agent/complete","access/agent/scratch-complete",
              "theory/lock_statement","theory/unlock_statement","theory/record_adversarial"].contains(action) {
            self.checkActivity(force:true)
          } else if NotebookStanding.changedBy.contains(action) { self.workspace.reloadIfClean() }
        case .failure(let error):
          if let run, self.workspace.inspectorView === run { run.onResults?() }
          reply((error as? NotebookService.Refusal)?.reply ?? ["error":"local_action_unconfirmed"])
        }
      }
      return
    case "saveDraft","loadDraft":
      guard let key = message["key"] as? String, key.utf8.count <= 2048 else {
        reply(["error":"invalid_draft"]); return
      }
      let ownerKey = [path,id,sender.position,key].joined(separator:"\0")
      if type == "saveDraft", let value = message["value"] as? String {
        if value.isEmpty { state.removeObject(forKey:ownerKey) }
        else { state.set(value,forKey:ownerKey) }
        if state.error != nil { reply(["error":"draft_write_failed"]); return }
      }
      reply(["data":state.string(forKey:ownerKey) ?? ""])
      return
    case "changed":
      onSourcesChanged?(); checkActivity(force:true)
      for panel in panels where panel !== sender {
        panel.send(["type":"stale","generation":generation])
      }
    case "tree":
      guard sender === agents, let items = message["threads"] as? [NotebookObject],
        items.count <= 256 else { reply(["error":"invalid_tree"]); return }
      do {
        let rows = try JSONDecoder().decode([NotebookThreadLink].self,
          from:JSONSerialization.data(withJSONObject:items))
        workspace.projectTree.showThreads(rows,selected:message["active"] as? String)
      } catch { reply(["error":"invalid_tree"]); return }
    case "escapePalette":
      workspace.setInspectorVisible(returnInspector)
      if let focus = returnFocus { window.makeFirstResponder(focus) }
      returnFocus = nil
    case "close": workspace.setInspectorVisible(false)
    case "mode": if let mode = message["mode"] as? String { workspace.switchMode(mode) }
    case "copy": workspace.copyFromPanel(message, project: id)
    case "show":
      if let name = message["name"] as? String {
        research(name,patch:message["patch"] as? NotebookObject ?? [:])
      }
    case "lean-watch":
      do { try followLean(message["on"] as? Bool == true) }
      catch { reply(["error":"file_watch_unavailable"]); return }
    case "thread":
      if let thread = message["thread_id"] as? String { treeAction("thread",id:thread) }
    case "askToAgent":
      guard let context = message["context"] as? NotebookObject,
            let handler = onNotebookAskToAgent else {
        reply(["error":"coding_agent_unavailable"]); return
      }
      handler(context, message["instruction"] as? String)
    case "sendToCodingAgent":
      guard let handoff = message["handoff"] as? NotebookObject else {
        reply(["error":"invalid_handoff"]); return
      }
      guard let handler = onNotebookAskToAgent else {
        reply(["error":"coding_agent_unavailable"]); return
      }
      var context = (handoff["selection"] as? NotebookObject) ?? handoff
      if let locator = handoff["locator"] { context["locator"] = locator }
      if let digest = handoff["handoff_digest"] { context["handoff_digest"] = digest }
      if context["kind"] as? String == "trial", let quote = message["trialQuote"] as? String, !quote.isEmpty {
        context["excerpt"] = quote
      }
      if let share = handoff["share"] as? NotebookObject { context["share"] = share }
      if let excerpt = handoff["excerpt"], context["excerpt"] == nil { context["excerpt"] = excerpt }
      handler(context, handoff["instruction"] as? String)
    case "recentProjects":
      reply(["data":recentProjects.map { ["id":$0.id, "title":$0.title] }])
      return
    case "recentThread", "recentInbox":
      let showInbox = type == "recentInbox"
      let threadID = showInbox ? nil : message["thread"] as? String
      guard let projectID = message["target"] as? String,
        showInbox || threadID?.isEmpty == false else {
        reply(["error":"invalid_thread"]); return
      }
      // The destination comes only from the owner's history, never from project data.
      let matches = recentProjects.filter { $0.id == projectID }
      guard matches.count == 1, let previous = matches.first else {
        reply(["error":"project_unavailable"]); return
      }
      open(previous.path, action:"project/overview", expectedID:previous.id, showThread:threadID,
           showInbox:showInbox)
    case "project":
      guard let target = message["path"] as? String, target.hasPrefix("/"), !target.utf8.contains(0) else {
        reply(["data": false]); return
      }
      let resolved = URL(fileURLWithPath: target).standardizedFileURL.resolvingSymlinksInPath().path
      var isDirectory: ObjCBool = false
      guard FileManager.default.fileExists(atPath: resolved, isDirectory: &isDirectory), isDirectory.boolValue else {
        reply(["data": false]); return
      }
      let libraryRoot = service.library.standardizedFileURL.resolvingSymlinksInPath().path
      let inRecent = recentProjects.contains {
        URL(fileURLWithPath: $0.path).standardizedFileURL.resolvingSymlinksInPath().path == resolved
      }
      let inChosen = chooser.contains(resolved)
      let inLibrary = resolved == libraryRoot || resolved.hasPrefix(libraryRoot + "/")
      guard inRecent || inChosen || inLibrary else {
        reply(["data": false]); return
      }
      open(resolved, action: "project/overview")
    case "beside":
      if let page = message["pageID"] as? String {
        if workspace.mode == .agents { workspace.setMode(.notebook) }
        workspace.openBeside(pageID:page,blockID:message["blockID"] as? String)
        workspace.setInspectorVisible(false)
      }
    case "navigate":
      if let page = message["pageID"] as? String {
        workspace.navigate(pageID:page,blockID:message["blockID"] as? String)
        if workspace.bounds.width < 1000 { workspace.setInspectorVisible(false) }
      }
    case "questionFile": questionFile(sender, message, fence, reply); return
    case "choose":
      choose(message["kind"] as? String ?? "", suggested:message["suggestedName"] as? String ?? "") {
        [weak self] selected in
        guard self?.generation == fence else { reply(["error":"project_changed"]); return }
        reply(["data":selected as Any? ?? NSNull()])
      }
      return
    case "pdf":
      guard let encoded = message["base64"] as? String, encoded.count <= 44 * 1024 * 1024,
        let data = Data(base64Encoded:encoded), let token = message["id"] as? String,
        let page = message["page"] as? Int, page > 0 else {
        reply(["error":"invalid_pdf"]); return
      }
      do {
        pdf.dismiss()
        let select: (Int, CGFloat, CGFloat) -> Void = { [weak sender] page, x, y in
          sender?.send(["type":"pdf-selection","generation":fence,"id":token,"page":page,"x":x,"y":y])
        }
        // Points from the top left of the page.
        let point = (message["x"] as? Double).flatMap { x in (message["y"] as? Double).map { NSPoint(x: x, y: $0) } }
        try pdf.display(bytes:data,page:page,at:point,select:message["interactive"] as? Bool == true ? select:nil)
        pdf.onClose = { [weak self, weak sender] in
          self?.setPDFPaneVisible(false)
          sender?.send(["type":"pdf-closed","generation":fence,"id":token])
        }
        setPDFPaneVisible(true)
      } catch { reply(["error":"invalid_pdf"]); return }
    default: reply(["error":"unknown_panel_request"]); return
    }
    reply(["data":true])
  }

  private func handleInlineTaskAction(_ action: String, task: NotebookTask) {
    switch action {
    case "inspect_references":
      research("plan", patch: ["threadID": task.threadID])
    case "review_edit":
      research("review", patch: [
        "proposal_id": task.proposalID as Any? ?? NSNull(),
        "promotion": NSNull(),
      ])
    case "open_split":
      workspace.setMode(.split)
      research("ask", patch: [
        "thread_id": task.threadID,
        "focusTurn": task.turnID,
        "follow": false,
      ])
    case "fork":
      guard let project = workspace.project, let projectID = currentID else { return }
      guard let params = task.forkParameters(blocks: workspace.response?.blocks, revision: workspace.state.revision) else {
        workspace.showNotice("Select a saved block to fork")
        return
      }
      submit(project, ["action": "threads/fork", "project_id": projectID, "params": params]) {
        [weak self] result in
        guard let self else { return }
        switch result {
        case .failure(let error):
          self.workspace.showNotice(error.localizedDescription)
        case .success(let data):
          guard let thread = data["thread"] as? NotebookObject,
            let id = thread["id"] as? String
          else { return }
          self.lastUpdate = []
          self.checkActivity(force: true)
          self.research("ask", patch: ["thread_id": id, "plan": NSNull(), "pendingTurn": NSNull()])
        }
      }
    default: break
    }
  }

  func checkActivity(force: Bool = false) {
    guard !pendingCheck, let project = workspace.project, let id = currentID else { return }
    let paths = [
      service.owner.appendingPathComponent("notebook-threads.sqlite3"),
      service.owner.appendingPathComponent("notebook-access.sqlite"),
      service.owner.appendingPathComponent("notebook-review.lock"),
      service.owner.appendingPathComponent("notebook-navigation.sqlite"),
      URL(fileURLWithPath:project).appendingPathComponent(".synth-notebook/project.json"),
    ]
    let updates = paths.map { url -> Date in
      do { return try url.resourceValues(forKeys:[.contentModificationDateKey]).contentModificationDate ?? .distantPast }
      catch { return .distantPast }
    }
    guard force || updates != lastUpdate else { return }
    pendingCheck = true
    let fence = generation
    submit(project,["action":"project/activity","project_id":id,
                    "params":["all_projects":true]]) { [weak self] result in
      guard let self else { return }
      self.pendingCheck = false
      guard self.generation == fence else { return }
      switch result {
      case .failure: self.workspace.showNotice("Activity unavailable")
      case .success(let data):
        self.lastUpdate = updates
        self.notebookPendingCount = max(0, data["pending_count"] as? Int ?? 0)
        self.workspace.setPendingCount(self.totalPendingCount)
        self.onNotebookPendingChanged?(self.notebookPendingCount)
        if let tasks = data["tasks"] as? [NotebookObject] {
          do {
            let list = try JSONDecoder().decode([NotebookTask].self,
              from:JSONSerialization.data(withJSONObject:tasks))
            self.workspace.updateTasks(list)
          } catch { self.workspace.showNotice("Task links unavailable") }
        }
        if let revision = data["revision"] as? String, self.workspace.state.revision != revision,
          self.workspace.response != nil, !self.workspace.state.dirty {
          self.workspace.reloadIfClean()
        }
        if let nav = data["navigation"] as? NotebookObject { self.consume(nav, project:project,id:id) }
      }
    }
  }

  private func consume(_ navigation: NotebookObject, project: String, id: String) {
    let request = navigation["pending"] as? NotebookObject
    guard let requestID = (request ?? navigation)["request_id"] as? String else { return }
    guard !workspace.busy, !workspace.state.dirty else { lastUpdate = []; return }
    if let request, let anchor = request["anchor"] as? NotebookObject,
      let page = anchor["page_id"] as? String {
      let block = anchor["block_id"] as? String
      if let revision = anchor["revision"] as? String {
        undockConversation()
        workspace.setInspectorVisible(true)
        inspector.send(["type":"anchor","generation":generation,"revision":revision,
          "pageID":page,"blockID":block as Any? ?? NSNull()])
      } else if request["beside"] as? Bool == true && workspace.mode != .agents {
        workspace.openBeside(pageID:page,blockID:block)
      } else { workspace.navigate(pageID:page,blockID:block) }
    } else { workspace.showNotice("Requested reference unavailable") }
    submit(project,["action":"navigation/ack_open","project_id":id,
      "params":["request_id":requestID]]) { [weak self] response in
      if case .failure = response { self?.lastUpdate = [] }
    }
  }
}

/// The standalone editor receives the worker's reply even without an experiment pane.
@MainActor
protocol NotebookRunPresentation: AnyObject {
  var onResults: (() -> Void)? { get }
  func observe(_ receipt: NotebookObject)
}

extension NotebookController {
  var recentProjects: [NotebookRecentProject] {
    guard let bytes = state.data(forKey:"notebook.recent-projects.v1"),
      let items = try? JSONDecoder().decode([NotebookRecentProject].self,from:bytes)
    else { return [] }
    return items
  }
}
