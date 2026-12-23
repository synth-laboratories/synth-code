// One window, two independently restorable local panels, one notebook editor.
import AppKit
import WebKit

@MainActor
final class NotebookController: NSObject, NSSplitViewDelegate {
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
  private var documentSplitUpdating = false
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
  /// What the panels show as chosen. Only this is matched or written to a file.
  private(set) var shownSelection: NotebookSelection?
  private(set) var notebookPendingCount = 0
  private(set) var externalPendingCount = 0
  var totalPendingCount: Int { max(0, notebookPendingCount) + max(0, externalPendingCount) }
  var activeWorkingDirectory: String? { overview?["working_directory"] as? String ?? workspace.project }
  var onProjectChanged: ((_ notebookPath: String, _ workingDirectory: String, _ projectID: String, _ title: String) -> Void)?
  var onProjectBound: (() -> Void)?
  var onNotebookPendingChanged: ((Int) -> Void)?
  /// The write-up page was given this draft. The last argument draws it again.
  var onWriteupDraft: ((_ root: String, _ question: String?, _ review: NotebookObject?, _ redraw: @escaping () -> Void) -> Void)?
  var onNotebookAskToAgent: ((_ context: NotebookObject, _ instruction: String?) -> Void)?
  var onCodingTreeCommand: ((_ action: String, _ id: String?) -> Bool)?
  var onOpenInboxRequested: (() -> Bool)?
  var currentID: String? { overview?["id"] as? String }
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
  }

  func start(defaultNewProjectMode: NotebookMode? = nil) {
    let args = CommandLine.arguments
    if let index = args.firstIndex(of:"--notebook-project"), args.indices.contains(index+1) {
      open(args[index+1],action:"project/open")
    } else if !openLast() {
      let path = service.library.appendingPathComponent("Personal").path
      let exists = FileManager.default.fileExists(atPath:path)
      open(path,action: exists ? "project/overview":"project/create",
           initialMode: exists ? nil : defaultNewProjectMode)
    }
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
    let runtime = service
    operations.addOperation {
      let result = Result { try runtime.run(project,request:request) }
      DispatchQueue.main.async { completion(result) }
    }
  }

  var recentProjects: [NotebookRecentProject] {
    guard let bytes = state.data(forKey:"notebook.recent-projects.v1"),
      let items = try? JSONDecoder().decode([NotebookRecentProject].self,from:bytes)
    else { return [] }
    return items
  }

  private func bindProject(_ project: NotebookRecentProject, pages: [NotebookObject]) {
    let recent = [project] + recentProjects.filter { $0.path != project.path }.prefix(15)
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
    case "today":
      if workspace.mode == .agents { workspace.setMode(.notebook) }
      workspace.goToToday()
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
            notifyHost: Bool = true, refused: (() -> Void)? = nil) {
    guard path.hasPrefix("/") else { workspace.showNotice("Absolute project path required"); return }
    let token = UUID()
    opening = token
    var request: NotebookObject = ["action":action]
    if let expectedID { request["project_id"] = expectedID }
    submit(path,request) { [weak self] result in
      guard let self, token == self.opening else { return }
      do {
        let overview = try result.get()
        guard let title = overview["title"] as? String, let projectID = overview["id"] as? String else {
          throw NotebookService.Refusal(code:"invalid_project")
        }
        self.pdf.dismiss()
        self.undockConversation()
        (self.returnFocus, self.leanWatch, self.generation) = (nil, nil, UUID().uuidString)
        self.overview = overview
        let resolved = overview["path"] as? String ?? path
        let workingDirectory = overview["working_directory"] as? String ?? resolved
        self.workspace.selectProject(resolved)
        self.state.rememberFolder(workingDirectory,of:resolved)
        self.community?.bind(project:projectID,path:resolved)
        self.bindProject(NotebookRecentProject(id:projectID,title:title,path:resolved),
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
        if let refused { return refused() }
        self.lastNotice = error.localizedDescription
        self.workspace.showNotice(error.localizedDescription)
        if self.overview == nil { self.panels.forEach { self.bind($0) } }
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
    workspace.setInspectorVisible(true)
    inspector.send(["type":"show","generation":generation,"name":name,"patch":args,"selection":selectionData(selection)])
    if name == "palette" { window.makeFirstResponder(inspector.webView) }
  }

  private func choose(_ kind: String, suggested: String, completion: @escaping (String?) -> Void) {
    let panel: NSSavePanel
    switch kind {
    case "open-file", "open-folder":
      let openPanel = NSOpenPanel()
      openPanel.canChooseFiles = kind == "open-file"
      openPanel.canChooseDirectories = kind == "open-folder"
      openPanel.allowsMultipleSelection = false
      openPanel.resolvesAliases = false
      panel = openPanel
    case "save-file", "new-folder":
      panel = NSSavePanel()
      panel.nameFieldStringValue = (suggested as NSString).lastPathComponent
      panel.canCreateDirectories = true
      if kind == "new-folder" { panel.prompt = "Create" }
    default: completion(nil); return
    }
    panel.directoryURL = service.library
    panel.beginSheetModal(for:window) { response in
      completion(response == .OK ? panel.url?.standardizedFileURL.path:nil)
    }
  }

  func projectCommand(_ command: String) {
    if command == "terminal" {
      guard let path = overview?["working_directory"] as? String ?? workspace.project else { return }
      // Open a terminal only for an explicit owner action. No project commands
      // or model text cross this boundary.
      NSWorkspace.shared.open([URL(fileURLWithPath:path,isDirectory:true)],
        withApplicationAt:URL(fileURLWithPath:"/System/Applications/Utilities/Terminal.app"),
        configuration:NSWorkspace.OpenConfiguration()) { [weak self] _, error in
          if error != nil { DispatchQueue.main.async { self?.workspace.showNotice("Terminal unavailable") } }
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
      handleRepositoryMessage(sender, id: id, fence: fence, message: message, reply: reply); return
    case "request":
      guard let action = message["action"] as? String, let params = message["params"] as? NotebookObject,
        !["project/create","project/initialize","project/example","project/open"].contains(action) else {
        reply(["error":"invalid_action"]); return
      }
      submit(path,["action":action,"params":params,"project_id":id]) { [weak self] result in
        guard let self, self.generation == fence else { reply(["error":"project_changed"]); return }
        switch result {
        case .success(let data):
          if action == "project/overview" { self.overview = data; self.moveLeanWatch() }
          if action == "handoff/export" { self.repository?.exported(data,project:id) }
          reply(["data":data])
          if let draft = NotebookShownDraft(action: action, params: params, data: data) {
            self.onWriteupDraft?(path, draft.question, draft.review) { [weak sender] in
              sender?.send(["type":"writeup","generation":fence])
            }
          }
          if ["agent/dispatch","agent/stop","threads/decide","review/accept","review/undo",
              "review/propose","review/reject","review/recover",
              "roam/import","roam/undo","project/recover","experiment/plot_question",
              "access/review/decide","access/agent/complete","access/agent/scratch-complete",
              "theory/save_notes"].contains(action) {
            self.checkActivity(force:true)
          }
        case .failure(let error):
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
      checkActivity(force:true)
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
    case "mode":
      if let mode = message["mode"] as? String { workspace.switchMode(mode) }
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
      if let target = message["path"] as? String { open(target,action:"project/overview") }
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
      var params: NotebookObject = [
        "thread_id": task.threadID,
        "title": String(("Branch · " + task.title).prefix(220)),
        "analyst": task.analyst,
      ]
      if !task.turnID.isEmpty && task.answer != nil {
        params["turn_id"] = task.turnID
      } else if let block = workspace.response?.blocks.first(where: { $0.id == task.blockID }),
        let revision = workspace.state.revision
      {
        params["selection"] = [
          "kind": "block",
          "target_id": block.id,
          "revision": revision,
          "excerpt": block.text,
        ]
      } else {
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

  func setPDFPaneVisible(_ visible: Bool) {
    let wasUpdating = documentSplitUpdating
    documentSplitUpdating = true
    pdf.isHidden = !visible
    if !visible { workspace.frame = documentSplit.bounds }
    documentSplit.adjustSubviews()
    // The divider is a layer of its own, and AppKit moves it only in a layout pass.
    documentSplit.needsLayout = true
    documentSplitUpdating = wasUpdating
    if visible {
      applyDocumentSplitRatio()
    }
  }

  func applyDocumentSplitRatio() {
    guard !pdf.isHidden else { return }
    let width = documentSplit.bounds.width
    let height = documentSplit.bounds.height
    guard width > 0, height > 0 else { return }
    let divider = documentSplit.dividerThickness
    guard let lead = NotebookSplitGeometry.leadLength(
      extent: width,
      divider: divider,
      ratio: workspace.effectiveDocumentSplitFraction,
      fallback: NotebookSplitGeometry.defaultDocumentRatio,
      minLeading: 260,
      minTrailing: 240)
    else { return }
    let wasUpdating = documentSplitUpdating
    documentSplitUpdating = true
    workspace.frame = NSRect(x: 0, y: 0, width: lead, height: height)
    pdf.frame = NSRect(
      x: lead + divider, y: 0, width: max(0, width - lead - divider), height: height)
    documentSplit.setPosition(lead, ofDividerAt: 0)
    documentSplitUpdating = wasUpdating
  }

  func splitView(_ splitView: NSSplitView, canCollapseSubview subview: NSView) -> Bool {
    false
  }

  func splitView(_ splitView: NSSplitView, shouldHideDividerAt dividerIndex: Int) -> Bool {
    splitView === documentSplit && pdf.isHidden
  }

  func splitView(
    _ splitView: NSSplitView,
    constrainMinCoordinate proposedMinimumPosition: CGFloat,
    ofSubviewAt dividerIndex: Int
  ) -> CGFloat {
    guard splitView === documentSplit,
      let bounds = NotebookSplitGeometry.coordinateBounds(
        extent: splitView.bounds.width,
        divider: splitView.dividerThickness,
        minLeading: 260,
        minTrailing: 240)
    else { return proposedMinimumPosition }
    return max(proposedMinimumPosition, bounds.min)
  }

  func splitView(
    _ splitView: NSSplitView,
    constrainMaxCoordinate proposedMaximumPosition: CGFloat,
    ofSubviewAt dividerIndex: Int
  ) -> CGFloat {
    guard splitView === documentSplit,
      let bounds = NotebookSplitGeometry.coordinateBounds(
        extent: splitView.bounds.width,
        divider: splitView.dividerThickness,
        minLeading: 260,
        minTrailing: 240)
    else { return proposedMaximumPosition }
    return min(proposedMaximumPosition, bounds.max)
  }

  func splitView(_ splitView: NSSplitView, resizeSubviewsWithOldSize oldSize: NSSize) {
    guard splitView === documentSplit else {
      splitView.adjustSubviews()
      return
    }
    let width = splitView.bounds.width
    let height = splitView.bounds.height
    guard width > 0, height > 0 else { return }
    let wasUpdating = documentSplitUpdating
    documentSplitUpdating = true
    defer { documentSplitUpdating = wasUpdating }
    if pdf.isHidden {
      workspace.frame = splitView.bounds
      return
    }
    let divider = splitView.dividerThickness
    guard let lead = NotebookSplitGeometry.leadLength(
      extent: width,
      divider: divider,
      ratio: workspace.effectiveDocumentSplitFraction,
      fallback: NotebookSplitGeometry.defaultDocumentRatio,
      minLeading: 260,
      minTrailing: 240)
    else { return }
    workspace.frame = NSRect(x: 0, y: 0, width: lead, height: height)
    pdf.frame = NSRect(
      x: lead + divider, y: 0, width: max(0, width - lead - divider), height: height)
  }

  func splitViewDidResizeSubviews(_ notification: Notification) {
    guard let splitView = notification.object as? NSSplitView,
      splitView === documentSplit,
      !documentSplitUpdating,
      !pdf.isHidden
    else { return }
    let width = splitView.bounds.width
    let usable = width - splitView.dividerThickness
    guard width > 0, usable > 0 else { return }
    let ratio = NotebookSplitGeometry.clampRatio(
      Double(workspace.frame.width / usable),
      fallback: NotebookSplitGeometry.defaultDocumentRatio)
    workspace.setDocumentSplitFraction(ratio)
  }
}
