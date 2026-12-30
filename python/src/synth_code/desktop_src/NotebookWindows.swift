#if SYNTH_NOTEBOOK
import AppKit

/// App instances share one private profile. The system supplies the live process list,
/// the existing navigator supplies names, and only an explicit restore creates a window.
@MainActor
final class NotebookWindows {
  typealias Instance = NotebookWindowBook.Instance
  typealias Row = NotebookWindowBook.Row
  typealias Content = NotebookWindowBook.Content

  private let store: NotebookWindowBook
  private let instance = Instance(NSRunningApplication.current)
  private weak var host: NotebookCodingHost?
  private weak var drafts: DraftKeeper?
  var restoreRoute: ((Destination) -> Void)?
  private var previous: Content?
  private var pending: (token: UUID, row: Row)?
  private var choosing = false
  private var failureShown = false
  private var closed = false

  init(host: NotebookCodingHost, drafts: DraftKeeper) {
    self.host = host
    self.drafts = drafts
    store = NotebookWindowBook(root: host.controller.service.owner)
  }

  private var applications: [NSRunningApplication] {
    guard let id = Bundle.main.bundleIdentifier else { return [] }
    return NSRunningApplication.runningApplications(withBundleIdentifier: id)
      .filter { !$0.isTerminated }
      .sorted { ($0.launchDate ?? .distantPast) < ($1.launchDate ?? .distantPast) }
  }

  private var live: Set<Instance> { Set(applications.compactMap { Instance($0) }) }

  private func tell(_ message: String) { host?.desktop?.say(message) }

  private func reportFailure() {
    guard !failureShown else { return }
    failureShown = true
    tell("Window checkpoint unavailable")
  }

  func forget() {
    guard let drafts else { return }
    pending = nil
    previous = nil
    do { try store.forget(account: drafts.account) } catch { reportFailure() }
  }

  func close() {
    closed = true
    if let pending { try? store.release(pending.token, account: pending.row.content.account) }
    pending = nil
    if let instance, previous != nil {
      do { try store.closed(instance) }
      catch { NSLog("Synth Code could not mark the window closed") }
    }
  }

  private func project(for row: Row) -> NotebookRecentProject? {
    guard let place = row.content.project else { return nil }
    guard let controller = host?.controller,
          var project = controller.recentProjects.first(where: { PerSession<Void>.newThread(in: $0.path) == place })
    else { return nil }
    if project.workingDirectory == nil, controller.state.lastProject == project.path {
      project.workingDirectory = controller.state.lastFolder
    }
    return project
  }

  private func available(_ path: String) -> Bool {
    var directory = ObjCBool(false)
    return path.hasPrefix("/") && FileManager.default.fileExists(atPath: path, isDirectory: &directory) && directory.boolValue
  }

  /// A child receives a short-lived token. It cannot supply a path, executable, prompt,
  /// provider or permission. Offline launches never attach a stored runtime.
  func beginRestore(arguments: [String], offline: Bool) -> Bool {
    guard arguments.contains("--new-window"), let position = arguments.firstIndex(of: "--restore-window") else {
      return false
    }
    guard arguments.indices.contains(position + 1), let id = UUID(uuidString: arguments[position + 1]),
          let host, let drafts, DraftKeeper.isAllowed else {
      tell("Window restore unavailable")
      return true
    }
    do {
      guard let instance, let row = try store.accept(id, account: drafts.account, by: instance) else {
        tell("Window restore expired")
        return true
      }
      pending = (id, row)
      if offline && row.content.thread != nil {
        stopRestore("Thread offline")
        return true
      }
      if let project = project(for: row), available(project.path) {
        host.controller.open(project.path, action: "project/overview", initialMode: .agents, expectedID: project.id,
          refused: { [weak self] in self?.stopRestore("Saved project unavailable") })
      } else if row.content.thread == nil {
        stopRestore("Saved project unavailable")
        return true
      }
      DispatchQueue.main.asyncAfter(deadline: .now() + 45) { [weak self] in
        if self?.pending?.token == id { self?.stopRestore("Window restore unconfirmed") }
      }
      return true
    } catch {
      reportFailure()
      return true
    }
  }

  private func stopRestore(_ reason: String) {
    guard let pending else { return }
    self.pending = nil
    try? store.release(pending.token, account: pending.row.content.account)
    tell(reason)
  }

  /// A restored session is acknowledged only after its normal thread read succeeds.
  /// A user selecting a different route while the old one loads always wins.
  func update(session: Destination?, attached: Bool, known: @autoclosure () -> [Destination]) {
    guard !closed, let instance, let host, let desktop = host.desktop, let drafts, DraftKeeper.isAllowed else { return }
    let project = host.controller.workspace.project.map { PerSession<Void>.newThread(in: $0) }
    if let pending {
      let target = pending.row.content
      guard drafts.account == target.account, pending.row.claim?.valid(at: Date()) == true else {
        return stopRestore("Window restore expired")
      }
      if let thread = target.thread {
        if let session {
          guard session.place == thread else { return stopRestore("Window restore cancelled") }
          if !attached { return }
        } else {
          guard !choosing, host.controller.workspace.chrome.preparingProject == nil,
                let route = known().first(where: { $0.place == thread }) else { return }
          guard available(route.workspace) else { return stopRestore("Saved folder unavailable") }
          choosing = true
          DispatchQueue.main.async { [weak self] in
            guard let self, self.pending?.token == pending.token,
                  self.drafts?.account == target.account, DraftKeeper.isAllowed else { return }
            self.restoreRoute?(route)
          }
          return
        }
      } else {
        guard session == nil else { return stopRestore("Window restore cancelled") }
        guard project == target.project else { return }
      }
    }
    let thread = session?.place
    guard thread != nil || project != nil else { return }
    let place = thread ?? PerSession<Void>.newThread(in: host.controller.activeWorkingDirectory)
    let flags = drafts.savedStatus(at: place)
    let content = Content(account: drafts.account, thread: thread, project: project,
      draft: flags.draft, running: desktop.hasBusyTurnOrWorker, waiting: flags.waiting,
      draftPlace: thread == nil && place != PerSession<Void>.unopened ? place : nil)
    guard previous != content || pending != nil else { return }
    do {
      try store.checkpoint(instance, content: content, replacing: pending?.token)
      previous = content
      pending = nil
      failureShown = false
    } catch {
      reportFailure()
    }
  }

  private func label(_ row: Row, known: [String: (String, Destination)]) -> String {
    var words = [String]()
    if let thread = row.content.thread, let (title, route) = known[thread] {
      words.append(URL(fileURLWithPath: route.workspace).lastPathComponent)
      if words.last != title { words.append(title) }
    } else {
      words.append(project(for: row)?.title ?? "Project unavailable")
      if row.content.thread != nil { words.append("Thread unavailable") }
    }
    if !row.status.isEmpty { words.append(row.status) }
    return words.map { String($0.prefix(56)) }.joined(separator: " · ")
  }

  func choose(known: [String: (String, Destination)]) {
    guard let desktop = host?.desktop, desktop.window.attachedSheet == nil, let drafts else { return }
    let bundle = Bundle.main.bundleURL.resolvingSymlinksInPath()
    let apps = applications.filter { $0.bundleURL?.resolvingSymlinksInPath() == bundle }
    guard !apps.isEmpty else { return }
    let rows = DraftKeeper.isAllowed ? (try? store.rows(for: drafts.account)) ?? [] : []
    let popup = NSPopUpButton(frame: NSRect(x: 0, y: 0, width: 388, height: 28))
    popup.setAccessibilityLabel("Synth Code windows")
    var total = 0
    for (index, app) in apps.enumerated() {
      let here = app.processIdentifier == ProcessInfo.processInfo.processIdentifier
      let row = rows.first { $0.instance == Instance(app) }
      if row?.content.draft == true { total += 1 }
      let name = row.map { label($0, known: known) } ?? (app.launchDate?.formatted(date: .omitted, time: .standard) ?? "")
      popup.addItem(withTitle: "Window \(index + 1) · " + name + (here ? " · Current" : ""))
      if here { popup.selectItem(at: index) }
    }
    let alert = NSAlert()
    alert.messageText = "Switch window"
    alert.informativeText = "\(apps.count) " + (apps.count == 1 ? "window" : "windows") +
      " · \(total) " + (total == 1 ? "draft" : "drafts")
    alert.accessoryView = popup
    alert.addButton(withTitle: "Switch")
    alert.addButton(withTitle: "Cancel")
    let account = drafts.account
    alert.beginSheetModal(for: desktop.window) { [weak self] answer in
      guard let self, answer == .alertFirstButtonReturn, self.drafts?.account == account,
            apps.indices.contains(popup.indexOfSelectedItem) else { return }
      let target = apps[popup.indexOfSelectedItem]
      if target.isTerminated || !target.activate(options: [.activateAllWindows]) { self.tell("Window unavailable") }
    }
  }

  func recover(known: [String: (String, Destination)], offline: Bool) {
    guard let desktop = host?.desktop, desktop.window.attachedSheet == nil, let drafts else { return }
    guard DraftKeeper.isAllowed else { return tell("Window history unavailable") }
    let account = drafts.account
    let rows: [Row]
    do { rows = try store.interrupted(account: account, live: live) }
    catch { return reportFailure() }
    guard !rows.isEmpty else { return tell("No interrupted windows") }
    var seen = Set<String>()
    let items = rows.compactMap { row -> NotebookWindowRecovery.Item? in
      if let thread = row.content.thread, !seen.insert(thread).inserted { return nil }
      let project = project(for: row)
      let route = row.content.thread.flatMap { known[$0]?.1 }
      let folder = route?.workspace ?? project?.workingDirectory ?? project?.path
      let issue: String?
      if let folder, !available(folder) { issue = "Missing folder" }
      else if row.content.thread != nil && route == nil { issue = "Thread unavailable" }
      else if row.content.thread != nil && offline { issue = "Offline" }
      else if row.content.thread == nil && project.map({ available($0.path) }) != true { issue = "Missing project" }
      else { issue = nil }
      return .init(row: row, name: label(row, known: known), folder: folder, project: project, issue: issue)
    }
    let list = NotebookWindowRecovery(items)
    let alert = NSAlert()
    alert.messageText = "Restore windows?"
    if let saved = rows.first?.saved { alert.informativeText = "Last checkpoint · " + saved.formatted() }
    alert.accessoryView = list
    let restore = alert.addButton(withTitle: "Restore windows")
    alert.addButton(withTitle: "Cancel")
    list.onCount = { [weak restore] count in
      restore?.isEnabled = count > 0
      restore?.title = count == 0 ? "Restore windows" : "Restore windows (\(count))"
    }
    var review: NotebookWindowRecovery.Item?
    list.onReview = { [weak sheet = alert.window, weak desktop] item in
      guard let sheet, let desktop, desktop.window.attachedSheet === sheet else { return }
      review = item
      desktop.window.endSheet(sheet, returnCode: .alertThirdButtonReturn)
    }
    alert.beginSheetModal(for: desktop.window) { [weak self] answer in
      guard let self, self.drafts?.account == account, DraftKeeper.isAllowed else { return }
      if answer == .alertThirdButtonReturn, let review {
        self.review(review, account: account)
        return
      }
      let selected = list.selected
      guard answer == .alertFirstButtonReturn, !selected.isEmpty else { return }
      do {
        let tokens = try self.store.reserve(selected, account: account, live: self.live)
        for token in tokens { self.open(offline: offline, restore: token) }
      } catch { self.tell("Saved windows changed") }
    }
  }

  private func active(_ item: NotebookWindowRecovery.Item, account: String) -> Bool {
    guard drafts?.account == account, DraftKeeper.isAllowed, !closed,
          let rows = try? store.interrupted(account: account, live: live) else { return false }
    return rows.contains(item.row)
  }

  private func localDraft(_ item: NotebookWindowRecovery.Item, account: String) -> NotebookWindowDraft? {
    guard let host, let drafts, active(item, account: account) else { return nil }
    let content = item.row.content
    let inferred = item.folder.map { PerSession<Void>.newThread(in: $0) } ?? content.project
    guard let place = content.thread ?? content.draftPlace ?? inferred else { return nil }
    let saved = try? drafts.savedForRecovery(account: account)
    var evidence: EvidenceBook?
    if let thread = content.thread, let grant = try? host.evidence.access.requireRead() {
      let file = EvidenceStore(root: host.controller.service.owner, account: account, thread: thread)
      if let book = try? file.read(), (try? host.evidence.access.requireRead(matching: grant)) != nil {
        evidence = book
      }
    }
    return NotebookWindowDraft(place: place, drafts: saved ?? DraftBook(), evidence: evidence)
  }

  private func review(_ item: NotebookWindowRecovery.Item, account: String) {
    guard let window = host?.desktop?.window, active(item, account: account) else {
      return tell("Saved windows changed")
    }
    let local = localDraft(item, account: account)
    let missing = item.folder.map { !available($0) } ?? false
    let alert = NotebookWindowRecovery.detail(item, hasDraft: local != nil, missing: missing)
    alert.beginSheetModal(for: window) { [weak self, weak window] answer in
      guard let self, let window, self.active(item, account: account) else { return }
      if answer == .alertFirstButtonReturn, let local {
        guard let current = self.localDraft(item, account: account),
              local.body.utf8.elementsEqual(current.body.utf8) else { return self.tell("Saved draft changed") }
        current.sheet().beginSheetModal(for: window, completionHandler: nil)
      } else if answer == .alertSecondButtonReturn, missing {
        self.selectFolder(item, account: account)
      }
    }
  }

  private func selectFolder(_ item: NotebookWindowRecovery.Item, account: String) {
    guard let host, item.canRelink, let previous = item.folder, let project = item.project,
          !available(previous) else { return }
    let picker = NSOpenPanel()
    picker.title = "Relink folder"
    picker.prompt = "Relink"
    picker.canChooseFiles = false
    picker.canChooseDirectories = true
    picker.resolvesAliases = false
    picker.allowsMultipleSelection = false
    picker.beginSheetModal(for: host.controller.window) { [weak self] answer in
      guard let self, answer == .OK, self.active(item, account: account), !self.available(previous),
            let url = picker.url, url.isFileURL, self.project(for: item.row) == project else { return }
      let folder = url.standardizedFileURL.path
      self.relink(item, account: account, previous: previous, folder: folder)
    }
  }

  private func relink(_ item: NotebookWindowRecovery.Item, account: String, previous: String, folder: String) {
    guard let host, let project = item.project, active(item, account: account), !available(previous),
          available(folder), drafts?.save() == true, host.evidence.flush() else { return }
    let controller = host.controller
    guard controller.workspace.settled({ [weak self] in
      self?.relink(item, account: account, previous: previous, folder: folder)
    }) else { return }
    guard !controller.workspace.state.dirty, !controller.workspace.busy else { return tell("Project busy") }
    let failed: () -> Void = { [weak self] in self?.tell("Folder identity unavailable") }
    if project.path == previous {
      controller.open(folder, action: "project/overview", initialMode: .agents, expectedID: project.id, refused: failed)
    } else {
      controller.open(project.path, action: "project/relink", initialMode: .agents, expectedID: project.id,
                      relink: (previous, folder), refused: failed)
    }
  }

  func open(_ thread: Destination, offline: Bool) {
    guard !offline else { return tell("Thread offline") }
    guard let instance, let drafts, DraftKeeper.isAllowed, !thread.privateConversation else {
      return tell("Window handoff unavailable")
    }
    do {
      let token = try store.invite(instance, account: drafts.account, thread: thread.place)
      open(offline: false, restore: token)
    } catch { tell("Window handoff unavailable") }
  }

  func open(offline: Bool, restore: UUID? = nil) {
    let config = NSWorkspace.OpenConfiguration()
    config.createsNewApplicationInstance = true
    var arguments = ["--coding", "--new-window"]
    if offline { arguments.append("--offline") }
    if let restore { arguments += ["--restore-window", restore.uuidString] }
    config.arguments = arguments
    let account = drafts?.account
    NSWorkspace.shared.openApplication(at: Bundle.main.bundleURL, configuration: config) { [weak self] _, error in
      guard error != nil else { return }
      Task { @MainActor in
        guard let self else { return }
        if let restore, let account { try? self.store.release(restore, account: account) }
        self.tell("Could not open window")
      }
    }
  }
}
#endif
