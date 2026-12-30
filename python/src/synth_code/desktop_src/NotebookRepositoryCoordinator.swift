import AppKit
import UniformTypeIdentifiers

// One foreground, owner-initiated transfer. No content is uploaded by an
// app launch, a project change, a share link, pairing or a status check.
@MainActor
final class NotebookRepositoryCoordinator {
  private let service: NotebookService
  private let state: NotebookLocalState
  private let site: NotebookRepositorySite
  private var session: NotebookRepositorySession?
  private var activeProject = ""
  private var activeExport = NotebookObject()
  private var pending = NotebookObject()
  private var consent = ""
  private var card = NotebookObject()
  private var transfer = NotebookObject()
  private var job: Task<Void,Never>?
  private var cycle = UUID()
  private var incoming: NotebookPublicRevision?
  var savingRelease = false
  var changed: ((String) -> Void)?

  init?(_ service: NotebookService, _ state: NotebookLocalState) {
    guard let site = NotebookRepositorySite.installed else { return nil }
    self.service = service
    self.site = site
    self.state = state
  }

  func close() {
    cycle = UUID()
    job?.cancel()
    job = nil
    session = nil
    incoming = nil
  }

  func queueIncoming(_ link: NotebookPublicRevision) {
    if incoming == nil { incoming = link }
  }

  func takeIncoming() -> NotebookPublicRevision? {
    defer { incoming = nil }
    return incoming
  }

  private func remember(_ name: String, _ project: String, _ value: NotebookObject) throws {
    let bytes = try JSONSerialization.data(withJSONObject:value)
    state.set(bytes,forKey:"repository.\(name).\(project)")
    if let error = state.error { throw error }
  }

  private func saved(_ name: String, _ project: String) -> NotebookObject? {
    guard let bytes = state.data(forKey:"repository.\(name).\(project)") else { return nil }
    return try? NotebookRepositoryWire.json(bytes)
  }

  func exported(_ value: NotebookObject, project: String) {
    guard let revision = value["revision"] as? String, let path = value["destination"] as? String,
      let sha = value["archive_sha256"] as? String,
      let attrs = try? FileManager.default.attributesOfItem(atPath:path),
      let size = attrs[.size] as? NSNumber else { return }
    try? remember("export",project,["path":path,"revision":revision,"archive_sha256":sha,"total":size])
  }

  private func summary(_ project: String) -> NotebookObject {
    var v = NotebookObject()
    if let entry = saved("export",project), let path = entry["path"] as? String {
      v["export"] = entry.filter { $0.key != "path" }.merging(["file":(path as NSString).lastPathComponent]) { old,_ in old }
    }
    if let receipt = saved("latest",project) {
      v["receipt"] = receipt
      v["url"] = publicURL(receipt)?.absoluteString
    }
    if let pin = saved("opened",project) { v["snapshot"] = pin }
    if !activeProject.isEmpty {
      if activeProject == project {
        v["transfer"] = transfer
        v["selected"] = activeExport
      } else { v["transfer"] = ["state":"another_project"] }
    }
    return v
  }

  private func publicURL(_ value: NotebookObject) -> URL? {
    guard let repo = try? NotebookRepositoryWire.id(value,"repository_id","repo"),
      let revision = try? NotebookRepositoryWire.id(value,"release_id","rev") else { return nil }
    return URL(string:site.web+"/repository/r/"+repo+"/v/"+revision)
  }

  #if SYNTH_REPOSITORY_QUALIFICATION
  var testBrowser: ((URL) -> Void)?
  #endif

  private func launch(_ url: URL?) throws {
    #if SYNTH_REPOSITORY_QUALIFICATION
    if let url, let testBrowser { testBrowser(url); return }
    #endif
    guard let url, NSWorkspace.shared.open(url) else { throw RepositoryRefusal(code:"browser_unavailable") }
  }

  private func stage(_ value: NotebookObject) {
    transfer = value
    changed?(activeProject)
  }

  private func finish() {
    let project = activeProject
    session = nil
    activeProject = ""
    activeExport = [:]
    pending = [:]
    consent = ""
    card = [:]
    transfer = [:]
    changed?(project)
  }

  private func watch(_ client: NotebookRepositorySession, initial: NotebookObject? = nil) async throws {
    var next = initial
    for _ in 0..<600 {
      try Task.checkCancellation()
      let response: NotebookObject
      if let next { response = next } else { response = try await client.check() }
      next = nil
      try Task.checkCancellation()
      guard client === session, let state = response["state"] as? String else { return }
      switch state {
      case "committed":
        guard let receipt = client.lastReceipt else { throw RepositoryRefusal(code:"receipt_missing") }
        try remember("latest",activeProject,receipt)
        finish()
        return
      case "uploading":
        pending = response
        consent = UUID().uuidString
        var ready = response
        ready["consent"] = consent
        ready["card"] = card
        stage(ready)
        return
      case "waiting","staged","reviewed":
        if transfer["state"] as? String != state { stage(response) }
      default: throw RepositoryRefusal(code:"unexpected_transfer_state")
      }
      try await Task.sleep(nanoseconds:3_000_000_000)
    }
    throw RepositoryRefusal(code:"pairing_expired")
  }

  private func run(_ operation: @escaping @MainActor () async throws -> Void) {
    let token = UUID()
    cycle = token
    job?.cancel()
    job = Task { [weak self] in
      guard let self else { return }
      defer { if self.cycle == token { self.job = nil } }
      do { try await operation() }
      catch {
        guard self.cycle == token else { return }
        let refusal = error as? RepositoryRefusal
        let reason = refusal?.detail ?? refusal?.code ?? "connection_interrupted"
        if self.session?.browser == nil {
          self.finish()
          return
        }
        self.stage(["state":"interrupted","reason":reason])
      }
    }
  }

  func action(_ project: String, folder: String, _ message: NotebookObject) async throws -> NotebookObject {
    let command = message["operation"] as? String
    switch command {
    case "info": break
    case "begin":
      guard activeProject.isEmpty, let export = saved("export",project),
        let path = export["path"] as? String, let sha = export["archive_sha256"] as? String,
        message["digest"] as? String == sha else { throw RepositoryRefusal(code:"export_changed") }
      let client = NotebookRepositorySession(service,site)
      activeProject = project
      activeExport = export.filter { $0.key != "path" }
      activeExport["file"] = (path as NSString).lastPathComponent
      session = client
      transfer = ["state":"pairing"]
      do {
        let checked = try await client.select(path,project:project,folder:folder,digest:sha)
        guard let shown = checked["card"] as? NotebookObject, shown["shown"] is String else {
          throw RepositoryRefusal(code:"share_card_missing")
        }
        card = shown
        guard client === session else { throw RepositoryRefusal(code:"cancelled") }
        let url = try await client.begin()
        guard client === session else { throw RepositoryRefusal(code:"cancelled") }
        do { try launch(url) } catch {
          stage(["state":"interrupted","reason":"browser_unavailable"])
          return summary(project)
        }
        stage(["state":"waiting"])
        run { try await self.watch(client) }
      } catch {
        if client === session { finish() }
        throw error
      }
    case "send":
      guard let client = session, activeProject == project, !consent.isEmpty,
        let agreed = card["shown"] as? String, message["agreed"] as? String == agreed,
        message["consent"] as? String == consent, transfer["state"] as? String == "uploading" else {
        throw RepositoryRefusal(code:"confirmation_changed")
      }
      let reviewed = pending
      consent = ""
      stage(["state":"sending"])
      run {
        let next = try await client.send(reviewed,agreed:agreed) { received,total in
          if client === self.session && !Task.isCancelled {
            self.stage(["state":"sending","received":received,"total":total])
          }
        }
        try await self.watch(client,initial:next)
      }
    case "retry":
      guard let client = session, activeProject == project else { throw RepositoryRefusal(code:"no_pair") }
      stage(["state":"checking"])
      run { try await self.watch(client) }
    case "cancel":
      guard let client = session, activeProject == project else { throw RepositoryRefusal(code:"no_pair") }
      stage(["state":"cancelling"])
      run {
        try await client.cancel()
        try Task.checkCancellation()
        self.finish()
      }
    case "dismiss":
      guard activeProject == project, transfer["state"] as? String == "interrupted" else {
        throw RepositoryRefusal(code:"transfer_still_active")
      }
      close()
      finish()
    case "browser":
      guard let client = session, activeProject == project else { throw RepositoryRefusal(code:"no_pair") }
      try launch(client.browser)
    case "published":
      try launch(publicURL(saved("latest",project) ?? [:]))
    case "snapshot","derive":
      guard let pin = saved("opened",project) else { throw RepositoryRefusal(code:"snapshot_unavailable") }
      var request: NotebookObject = ["action":"snapshot","pin":pin]
      if command == "derive" {
        guard let destination = message["destination"] as? String,
          let revision = pin["package_revision"] as? String, revision == message["revision"] as? String else {
          throw RepositoryRefusal(code:"snapshot_changed")
        }
        request["destination"] = destination
        request["title"] = message["title"]
      }
      return try await NotebookRepositorySession(service,site).offline(request)
    default: throw RepositoryRefusal(code:"invalid_repository_action")
    }
    return summary(project)
  }

  func receive(_ link: NotebookPublicRevision, path: String, project: String) async throws -> NotebookObject {
    let result = try await NotebookRepositorySession(service,site).receive(link,destination:path)
    guard let pin = result["pin"] as? NotebookObject, let snapshot = result["snapshot"] as? NotebookObject,
      let title = snapshot["title"] as? String else { throw RepositoryRefusal(code:"invalid_snapshot") }
    try remember("opened",project,pin)
    return ["tab":"open","inspected":snapshot,"opened":true,"asset":NSNull(),"source":path,
      "derivative":NSNull(),"derivativeTitle":title,"publicPin":pin]
  }
}

extension NotebookController {
  func makeRepositoryCoordinator() -> NotebookRepositoryCoordinator? {
    guard let coordinator = NotebookRepositoryCoordinator(service, state) else { return nil }
    coordinator.changed = { [weak self] id in
      guard let self, self.currentID == id else { return }
      self.inspector.send(["type": "repository", "generation": self.generation])
    }
    return coordinator
  }

  func flushIncomingRelease() {
    if let link = repository?.takeIncoming() { openPublic(link) }
  }

  func openPublic(_ link: NotebookPublicRevision) {
    guard let repository, !repository.savingRelease else { return }
    guard let id = currentID else {
      repository.queueIncoming(link)
      return
    }
    let generation = generation
    let panel = NSSavePanel()
    panel.title = "Open published research"
    panel.message = "Read-only ZIP · \(link.revision.prefix(16)) · \(link.manifest.prefix(12))"
    panel.prompt = "Download and open"
    panel.allowedContentTypes = [.zip]
    panel.directoryURL = service.library
    panel.nameFieldStringValue = "research-\(link.manifest.prefix(12)).zip"
    repository.savingRelease = true
    window.makeKeyAndOrderFront(nil)
    panel.beginSheetModal(for: window) { [weak self] choice in
      guard let self else { return }
      guard choice == .OK, let url = panel.url, generation == self.generation else {
        repository.savingRelease = false
        return
      }
      self.workspace.showNotice("Verifying published revision…")
      Task { @MainActor in
        defer { repository.savingRelease = false }
        do {
          let patch = try await repository.receive(link, path: url.path, project: id)
          if self.generation == generation { self.research("handoff", patch: patch) }
        } catch {
          let refusal = (error as? RepositoryRefusal) ?? RepositoryRefusal(code: "release_unavailable")
          self.workspace.showNotice(refusal.localizedDescription)
        }
      }
    }
  }

  func handleRepositoryMessage(
    _ sender: NotebookPanel,
    id: String,
    folder: String,
    fence: String,
    message: NotebookObject,
    reply: @escaping NotebookPanel.Reply
  ) {
    guard sender === inspector, let repository else { reply(["error": "repository_disabled"]); return }
    Task { @MainActor in
      guard generation == fence else { reply(["error": "project_changed"]); return }
      do {
        let answer = try await repository.action(id, folder: folder, message)
        guard generation == fence else { reply(["error": "project_changed"]); return }
        reply(["data": answer])
      } catch {
        reply((error as? RepositoryRefusal)?.reply ?? ["error": "transfer_interrupted"])
      }
    }
  }
}
