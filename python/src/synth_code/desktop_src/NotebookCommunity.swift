import AppKit
import Foundation
import UniformTypeIdentifiers

// No connector is installed by a local-only or repository-only build. All
// interactive state belongs to a single project in the current owner profile.
@MainActor
final class NotebookCommunity {
  private typealias Wire = NotebookRepositoryWire
  private let service: NotebookService
  private let state: NotebookLocalState
  private let transport: NotebookRepositoryTransport
  private var generation = UUID()
  private var project = ""
  private var path = ""
  private var preferences: NotebookObject = [:]
  private var preview: NotebookObject = [:]
  private var displayed = [String:String]()
  private var expiry: Date?
  private var timer: Timer?
  private var busy = false
  private var interrupted = false
  private var checkingDay = ""
  private var attemptedDay = ""
  private var selection: (String,String)?
  private var runtime: NotebookCommunityRuntime?
  var changed: (() -> Void)?

  static func resolveSite(
    arguments: [String] = CommandLine.arguments,
    environment: [String: String] = ProcessInfo.processInfo.environment,
    infoDictionary: [String: Any]? = Bundle.main.infoDictionary
  ) -> NotebookRepositorySite? {
    guard !NotebookRepositorySite.isExplicitOffline(arguments: arguments, environment: environment) else {
      return nil
    }
    #if SYNTH_COMMUNITY_QUALIFICATION
    guard let site = NotebookRepositorySite.installed, site.api == "http://127.0.0.1:49272" else { return nil }
    return site
    #else
    return NotebookRepositorySite.resolve(
      infoKey: "SynthCommunitySite",
      arguments: arguments,
      environment: environment,
      infoDictionary: infoDictionary
    )
    #endif
  }

  static func installed(_ service: NotebookService, state: NotebookLocalState) -> NotebookCommunity? {
    guard let site = resolveSite() else { return nil }
    return NotebookCommunity(service, state, site)
  }

  private init(_ service: NotebookService, _ state: NotebookLocalState, _ site: NotebookRepositorySite) {
    self.service = service
    self.state = state
    transport = NotebookRepositoryTransport(site:site)
  }

  private var key: String { ["community.v1",path,project].joined(separator:"\0") }
  private var enabled: Bool { preferences["enabled"] as? Bool == true }
  private var scheduled: Bool { preferences["scheduled"] as? Bool == true }
  private var lens: NotebookObject { preferences["lens"] as? NotebookObject ?? [:] }
  private var dismissed: [String] { preferences["dismissed"] as? [String] ?? [] }
  private var cards: [NotebookObject] { preview["items"] as? [NotebookObject] ?? [] }

  func bind(project id: String, path: String) {
    close()
    self.project = id
    self.path = path
    if let bytes = state.data(forKey:key), let local = try? Wire.json(bytes) { preferences = local }
    watch()
  }

  func close() {
    invalidate()
    timer?.invalidate()
    timer = nil
    preferences = [:]
    project = ""
    path = ""
    attemptedDay = ""
  }

  private func invalidate() {
    generation = UUID()
    busy = false
    runtime?.forget()
    runtime = nil
    selection = nil
    clearCards()
    interrupted = false
  }

  private func clearCards() {
    expiry = nil
    checkingDay = ""
    preview = [:]
    displayed = [:]
  }

  private func change(_ edits: NotebookObject) throws {
    var next = preferences
    for (name,item) in edits {
      if item is NSNull { next.removeValue(forKey:name) }
      else { next[name] = item }
    }
    let content = try JSONSerialization.data(withJSONObject:next)
    state.set(content,forKey:key)
    if let error = state.error { throw error }
    preferences = next
    watch()
  }

  private func watch() {
    timer?.invalidate()
    timer = nil
    guard enabled, scheduled || expiry != nil else { return }
    timer = Timer.scheduledTimer(withTimeInterval:5,repeats:true) { [weak self] _ in
      Task { @MainActor in self?.tick(Date()) }
    }
  }

  static func stamp(_ date: Date) -> String {
    let calendar = Calendar(identifier:.gregorian)
    let d = calendar.dateComponents(in:.current,from:date)
    return String(format:"%04d-%02d-%02d",d.year ?? 0,d.month ?? 0,d.day ?? 0)
  }

  func tick(_ date: Date) {
    guard enabled, !busy else { return }
    if let expiry, expiry <= date {
      clearCards()
      watch()
      changed?()
    }
    let today = Self.stamp(date)
    guard scheduled, Calendar.current.component(.hour,from:date) >= 8,
      attemptedDay != today, preferences["last"] as? String != today else { return }
    attemptedDay = today
    let fence = generation
    Task { @MainActor in
      guard fence == generation, enabled, scheduled, !busy else { return }
      do { try await refresh() } catch {
        guard fence == generation else { return }
        interrupted = true
      }
      changed?()
    }
  }

  private func offline(_ request: NotebookObject) async throws -> NotebookObject {
    let service = service
    return try await Task.detached(priority:.userInitiated) {
      try service.community(request)
    }.value
  }

  private func current(_ fence: UUID) throws {
    guard generation == fence, enabled else { throw RepositoryRefusal(code:"connector_changed") }
  }

  private func snapshot(_ records: [NotebookObject]) throws -> [String:String] {
    var result: [String:String] = [:]
    for record in records {
      guard let id = record["revision"] as? String, Wire.match(id,"cm_[0-9a-f]{32}") else { continue }
      let bytes = try JSONSerialization.data(withJSONObject:record,options:.sortedKeys)
      let hash = Wire.hash(bytes)
      if let previous = result[id], previous != hash { throw RepositoryRefusal(code:"public_window_changed") }
      result[id] = hash
    }
    return result
  }

  private func refresh() async throws {
    guard !busy, enabled else { throw RepositoryRefusal(code:"brief_unavailable") }
    busy = true
    clearCards()
    interrupted = true
    let fence = generation
    defer { if fence == generation { busy = false } }
    let sample = try await transport.publicWindow()
    try current(fence)
    let brief = try await offline(["action":"brief","items":sample,"lens":lens,"dismissed":dismissed])
    try current(fence)
    let key = Self.stamp(Date())
    let hashes = try snapshot(sample)
    try change(["last":key])
    checkingDay = key
    displayed = hashes
    preview = brief
    expiry = Date().addingTimeInterval(60)
    interrupted = false
    watch()
  }

  // A visible card is never sufficient authority to copy or investigate.
  // Fetch the identical public window again, without sending the chosen ID.
  private func verify(_ id: String) async throws -> NotebookObject {
    let fence = generation
    guard !busy, let old = displayed[id], let card = cards.first(where:{$0["revision"] as? String == id}),
      let expiry, expiry > Date(), checkingDay == Self.stamp(Date()) else {
      throw RepositoryRefusal(code:"refresh_brief")
    }
    busy = true
    defer { if fence == generation { busy = false } }
    do {
      let window = try await transport.publicWindow()
      try current(fence)
      guard try snapshot(window)[id] == old, displayed[id] == old else {
        throw RepositoryRefusal(code:"revision_changed")
      }
      return card
    } catch {
      if fence == generation { clearCards(); interrupted = true; changed?() }
      throw error
    }
  }

  private func summary() -> NotebookObject {
    var value: NotebookObject = ["enabled":enabled,"scheduled":scheduled,"offline":interrupted,
      "selected":(lens["terms"] as? [String])?.count ?? 0,
      "cited":(lens["refs"] as? [String])?.count ?? 0,"dismissed":dismissed.count,
      "items":cards,"day":checkingDay,"sample":preview["sample"] ?? 0,"last":preferences["last"] ?? ""]
    if let runtime { value["runtime"] = runtime.summary }
    return value
  }

  func selectionData(_ consent: String, text: String) throws -> Data {
    defer { selection = nil }
    guard let value = selection, value.0 == consent, text == value.1, !text.isEmpty else {
      throw RepositoryRefusal(code:"selection_changed")
    }
    let data = try JSONSerialization.data(withJSONObject:[
      "format":"synth.community-selection.v1","text":text,
      "omissions":["Unselected blocks","Source files","Local paths","Agent conversations","Private attachments"]
    ],options:[.prettyPrinted,.sortedKeys])
    guard data.count<=32768 else { throw RepositoryRefusal(code:"selection_too_large") }
    return data
  }

  func action(_ message: NotebookObject, selection selected: NotebookSelection?) async throws -> NotebookObject {
    let action = try Wire.value(message,"operation","[a-z-]{1,32}")
    let fence = generation
    switch action {
    case "info": break
    case "enable": try change(["enabled":true])
    case "disable":
      invalidate()
      try change(["enabled":false,"scheduled":false])
    case "delete":
      invalidate()
      state.removeObject(forKey:key)
      if let error = state.error { throw error }
      preferences = [:]
      attemptedDay = ""
      watch()
    case "preview":
      guard let selected, selected.projectID == project, !selected.selectedText.isEmpty,
        selected.selectedText.utf8.count <= 32000, selected.selectedText.unicodeScalars.count <= 12000 else {
        throw RepositoryRefusal(code:"select_note_text")
      }
      let consent = UUID().uuidString
      selection = (consent, selected.selectedText)
      return ["consent":consent,"text":selected.selectedText]
    default:
      try current(fence)
      if busy && action != "pause" { throw RepositoryRefusal(code:"brief_busy") }
      switch action {
      case "match":
        guard let selected, selected.projectID == project else { throw RepositoryRefusal(code:"select_note_text") }
        let result = try await offline(["action":"lens","selected":selected.selectedText])
        try current(fence)
        try change(["lens":result])
        clearCards()
      case "reset":
        try change(["lens":NSNull(),"dismissed":NSNull()])
        clearCards()
      case "schedule": try change(["scheduled":true])
      case "pause":
        generation = UUID()
        busy = false
        clearCards()
        try change(["scheduled":false])
      case "refresh":
        do { try await refresh() } catch {
          try current(fence)
          interrupted = true
          clearCards()
        }
      case "dismiss":
        let id = try Wire.id(message,"revision","cm")
        guard cards.contains(where:{$0["revision"] as? String == id}) else {
          throw RepositoryRefusal(code:"refresh_brief")
        }
        try change(["dismissed":Array(([id]+dismissed).prefix(256))])
        preview["items"] = cards.filter { $0["revision"] as? String != id }
      case "investigate","open","save":
        let id = try Wire.id(message,"revision","cm")
        let card = try await verify(id)
        try current(fence)
        if action == "investigate" { return ["review":card] }
        if action == "open" {
          guard let url = URL(string:transport.site.web+"/community/thread/"+id),
            NSWorkspace.shared.open(url) else { throw RepositoryRefusal(code:"browser_unavailable") }
        } else {
          guard let selected, selected.projectID == project else { throw RepositoryRefusal(code:"project_changed") }
          return try await offline(["action":"save","project":path,"project_id":project,
            "base":selected.revision,"day":checkingDay,"revision":id,"title":card["title"] ?? ""])
        }
      case "runtime-new":
        guard runtime == nil else { throw RepositoryRefusal(code:"already_paired") }
        runtime = NotebookCommunityRuntime(transport)
      case "runtime-forget":
        runtime?.forget()
        runtime = nil
      case "runtime-check","runtime-follow":
        guard let runtime else { throw RepositoryRefusal(code:"pairing_required") }
        try await runtime.action(message)
        try current(fence)
        guard self.runtime === runtime else { throw RepositoryRefusal(code:"pair_changed") }
      default: throw RepositoryRefusal(code:"unknown_brief_action")
      }
    }
    return summary()
  }
}

extension NotebookController {
  func makeCommunityCoordinator() -> NotebookCommunity? {
    guard let coordinator = NotebookCommunity.installed(service, state: state) else { return nil }
    coordinator.changed = { [weak self] in
      guard let self else { return }
      self.inspector.send(["type": "community", "generation": self.generation])
    }
    return coordinator
  }

  func handleCommunityMessage(
    _ sender: NotebookPanel,
    fence: String,
    message: NotebookObject,
    reply: @escaping NotebookPanel.Reply
  ) {
    guard sender === inspector, let community else { reply(["error": "community_disabled"]); return }
    Task { @MainActor in
      guard generation == fence else { reply(["error": "project_changed"]); return }
      do {
        if message["operation"] as? String == "export" {
          let consent = try NotebookRepositoryWire.value(message, "consent", "[A-F0-9-]{36}")
          let panel = NSSavePanel()
          panel.allowedContentTypes = [.json]
          panel.nameFieldStringValue = "research-selection.json"
          guard await panel.beginSheetModal(for: window) == .OK, let url = panel.url else {
            reply(["data": ["cancelled": true]])
            return
          }
          guard generation == fence, let text = shownSelection?.selectedText else {
            throw RepositoryRefusal(code: "selection_changed")
          }
          let data = try community.selectionData(consent, text: text)
          try data.write(to: url, options: .withoutOverwriting)
          reply(["data": ["saved": true]])
          return
        }
        let answer = try await community.action(message, selection: shownSelection)
        guard generation == fence else { reply(["error": "project_changed"]); return }
        if message["operation"] as? String == "save" {
          workspace.reloadIfClean()
          checkActivity(force: true)
        }
        reply(["data": answer])
      } catch {
        reply((error as? RepositoryRefusal)?.reply ?? ["error": "community_interrupted"])
      }
    }
  }
}
