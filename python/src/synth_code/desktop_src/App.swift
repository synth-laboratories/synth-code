import AppKit
import Darwin

@main
@MainActor
struct Main {
  static func main() {
    signal(SIGPIPE, SIG_IGN)
    #if SYNTH_NOTEBOOK
      let route = NotebookLaunchRoute.resolve(arguments: CommandLine.arguments)
      switch route {
      case .cliSessionsPreview, .cliTerminal, .cliRPC:
        NotebookApplication.runCLI(route)
        return
      case .standaloneNotebook:
        NotebookApplication.launchStandalone()
        return
      case .unifiedWorkspace(_, let savedSession):
        if savedSession {
          do { try NotebookSavedSessions.prepareCompanion(CommandLine.arguments) }
          catch { exit(1) }
        }
      }
    #endif
    let application = NSApplication.shared
    let delegate = Companion()
    #if SYNTH_NOTEBOOK
      application.setActivationPolicy(.regular)
    #else
      let background = UserDefaults.standard.bool(forKey: "accessory")
      application.setActivationPolicy(background ? .accessory : .regular)
    #endif
    application.delegate = delegate
    withExtendedLifetime(delegate) { application.run() }
  }
}

@MainActor
final class Companion: NSObject, NSApplicationDelegate {
  private let mic = Dictation()
  private let managerConversation = ManagerConversation()
    private let observing = false
    private let contextOpen = false
  private lazy var shortcut = Shortcut { [weak self] in
    Task { @MainActor in self?.reveal() }
  }
  private lazy var pill = Pill(
    attach: { [weak self] in self?.showSessions() },
    send: { [weak self] in self?.send() }, record: { [weak self] in self?.toggleSpeech() },
    hide: { [weak self] in self?.hide() }
  )
  private var item: NSStatusItem!
  private var desktop: Desktop? { didSet { if let desktop { draftKeeper.attach(desktop) } } }
  private lazy var draftKeeper = DraftKeeper(pill: pill)
  private var desktopAudio = false
  private var desktopCursor: Int?
  private var desktopAttempt: DraftAttempt?
  private var runtime: Runtime?
  private var visualPanelBridge: VisualPanelBridge?
  private let pushCoordinator = BridgePushCoordinator()
  private var latestAutomationProjection: AutomationDrawerProjection?
  private var sessionStream: SessionStream?
  private var pendingPushRefresh = false
  private var forceDesktopThreadRefresh = false
  private var standalonePluginsSheet: PluginsSheet?
  private let standaloneAuth = AuthSessionCoordinator()
  private let signInHelper = SignInHelper()
  private lazy var standaloneDeviceSheet = DeviceCodeChallengeSheet()
  private var launchGrant = PanelLaunchGrant.receive()
  private var current: Object = [:]
  private var floating: [String: Floating] = [:]
  private var observations: [String: (String, Date)] = [:]
  private var poll: Task<Void, Never>?
  private var priorApplication: NSRunningApplication?
  /// The app that was in front before this one.
  private var lastApplication: NSRunningApplication?
  private var pending: String?
  private var voiceTarget: ManagerVoiceTarget?
  // Only the digest and identity live past an interrupted click. Retrying a
  // lost pipe response must return the same claim, even for the host inbox.
  private var attempt: DraftAttempt?
  private var managerAttempt: DraftAttempt?
  private var pendingReceipt: (destination: Destination, attempt: DraftAttempt, turn: String)?
  // Briefs stay in memory and never enter the saved connection list.
  private var sessionNames = [Destination: String]()
  private var visits = [Destination]()
  private var conversationRevision: String?
  private var managerOffer: ManagerOffer?
  private var lastManagerCard: String?
  private var nativeManagerTarget: NativeManagerTarget?
  private var nativeManagerActive = false
  /// Core waits for the owner's word on one action. Its card is in the workspace.
  private var coreApproval = false
  private var nativeManagerTranscript: [(role: String, text: String)] = []
  private let sessionCache = PillSessionCache()
  private let monitor = SessionMonitor()
  private var workers = [ManagerWorker]() {
    didSet {
      pill.setAgents(count: workers.count, running: workers.filter(\.running).count)
    }
  }
  private var workerRevision: String?
  private var recoveryDetail = ""
  private var draftDestination: Destination?
  private var confirmation: (Destination, Object)?
  private var changing = Set<String>()
  private var selectedShortcut: Shortcut.Choice?
  private var hidden = false
  private var hiddenPanels = Set<String>()
  private var refreshing = false
  private var cliState: CliInstallState = CliBootstrap.status()
  private var clientSetup: ClientSetup?
  /// The setup is still open: its window comes instead of one that would start the client.
  private var presentsSetup: Bool {
    guard let clientSetup, !clientSetup.isDone else { return false }
    clientSetup.present()
    return true
  }
  private var updateState: AppUpdateState = .disabled
  #if SYNTH_NOTEBOOK
    private var notebookHost: NotebookCodingHost?
    private var activeNotebookWorkspace: String?
    /// Read at the start for the last project, then used by the notebook.
    private var notebookService: NotebookService?
    private lazy var unifiedLaunchPolicy: NotebookLaunchPolicy = NotebookLaunchPolicy.evaluate(
      arguments: CommandLine.arguments,
      environment: ProcessInfo.processInfo.environment,
      hasSavedCodingSessions: !Setup.saved.isEmpty,
      resumingSavedSession: NotebookSavedSessions.resuming != nil
    )
  #endif

  func applicationDidFinishLaunching(_ notification: Notification) {
    _ = draftKeeper
    installKeyboardCommands()
    item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
    item.button?.image = NSImage(
      systemSymbolName: "waveform", accessibilityDescription: "Synth Code")
    if item.button?.image == nil { item.button?.title = "Synth Code" }
    item.button?.toolTip = "Synth Code"
    monitor.action = { [weak self] in self?.watchAction($0, $1) }
    monitor.onHide = { [weak self] in
      guard let self else { return }
      self.workerRevision = nil
      for i in self.workers.indices { self.workers[i].forgetActivity() }
      self.rebuildMenu()
    }
    for event in [NSWindow.didMoveNotification, NSWindow.didResizeNotification] {
      NotificationCenter.default.addObserver(
        self, selector: #selector(followPill), name: event, object: pill.window)
    }
    pill.onRoute = { [weak self] in self?.updateControls() }
    pill.onSessions = { [weak self] in self?.toggleSessions() }
    pill.onChooseSession = { [weak self] button in
      self?.sessionsMenu().popUp(positioning: nil, at: NSPoint(x: 0, y: button.bounds.maxY), in: button)
    }
    pill.onNewSession = { [weak self] in
      guard let self else { return }
      self.offerSession(self.pill.draft.stringValue)
    }
    pill.onWorkspace = { [weak self] in self?.showWorkspace() }
    pill.onManagerDraftChange = { [weak self] in self?.refreshManagerDraft() }
    pill.onPanels = { [weak self] in self?.syncWorkspace() }
    pill.panelMux.messageBox = { [weak self] draft in
      self?.addPanelDraft(draft) ?? .refused(.unavailable)
    }
    pill.onCardDismiss = { [weak self] in
      self?.sessionCache.markCardHidden(for: self?.runtime?.destination)
    }
    pill.onProposal = { [weak self] goal in
      guard let self else { return }
      // The card may hold the draft itself.
      let draft = self.pill.draft.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
      guard draft.isEmpty || draft == goal else {
        self.pill.setStatus("Current draft still open")
        return
      }
      self.messageManager(proposal: goal)
    }
    pill.onOpen = { [weak self] command in
      guard let self, self.pending == nil, self.mic.phase == .idle else { return }
      if let offer = self.managerOffer, command == offer.label, self.pill.activeCardKey == offer.key {
        guard self.pill.draft.stringValue.isEmpty, self.pill.delivery == "manager" else {
          self.pill.setStatus("Draft still open")
          return
        }
        self.messageManager(approved: offer)
      } else if command == "Open decision", self.waitingCount == 0, self.coreApproval {
        self.showWorkspace()
      } else if command == "Open decision" {
        let active = (self.current["questions"] as? [Object] ?? []).filter {
          ["waiting", "deferred"].contains($0["status"] as? String ?? "")
        }
        if let client = self.runtime, active.count == 1,
          let question = active.first?["id"] as? String
        {
          Task {
            do { try await self.openPanel(client, question: question) } catch {
              self.pill.setStatus(error.localizedDescription)
            }
          }
        } else {
          self.chooseQuestion()
        }
      } else if command == "Show comparison" {
        self.review()
      }
    }
    mic.partial = { [weak self] text in
      if self?.desktopAudio == true { self?.desktop?.setVoice(.recording, label: text) }
      else { self?.pill.transcript(text) }
    }
    mic.amplitude = { [weak self] in self?.pill.sample($0) }
    mic.update = { [weak self] phase, text in
      guard let self else { return }
      if self.desktopAudio {
        self.desktop?.setVoice(phase, label: text)
      } else { self.pill.recording(phase, label: text) }
      if phase == .idle {
        // Dictation completes synchronously after the idle transition on success.
        Task { @MainActor [weak self] in
          guard let self, self.mic.phase == .idle else { return }
          self.desktopAudio = false
          self.voiceTarget = nil
          self.pill.dictationGuard.reset()
        }
      }
      self.updateControls()
    }
    mic.complete = { [weak self] text, sendToManager in
      guard let self else { return }
      let wasDesktop = self.desktopAudio
      self.desktopAudio = false
      let currentDest = self.runtime?.destination ?? self.pill.activeSession
      let currentSessionID = currentDest?.run ?? "local"
      let currentDelivery = wasDesktop ? "manager" : self.pill.delivery
      let currentRevision = self.nativeManagerTarget?.revision ?? (self.current["epoch"] as? String)
      let existing = self.pill.draft.stringValue
      let decision = self.pill.dictationGuard.finish(
        text: text,
        sendToManager: sendToManager,
        existingDraftEmpty: existing.isEmpty,
        currentSessionID: currentSessionID,
        currentDestination: currentDest,
        currentDelivery: currentDelivery,
        currentTargetRevision: currentRevision,
        currentVoiceTarget: self.managerVoiceTarget)
      defer { self.voiceTarget = nil }
      switch decision {
      case .dropEmpty:
        return
      case .applyToActiveDraft(let autoSend):
        if wasDesktop {
          self.desktop?.dictated(text)
          return
        }
        self.pill.draftSource = "dictation"
        self.pill.draft.stringValue = existing.isEmpty ? text : existing + " " + text
        self.pill.updateSend()
        if NSApp.isActive { self.pill.focusDraft() }
        if sendToManager {
          if autoSend, self.voiceTargetMatches, self.pill.send.isEnabled {
            self.send()
          } else {
            self.pill.setStatus(DictationFocusGuard.targetChangedStatus)
          }
        }
      case .parkForOriginalTarget(let destination, let delivery, let status):
        if !wasDesktop && destination == currentDest && delivery == self.pill.delivery {
          self.pill.draftSource = "dictation"
          self.pill.draft.stringValue = existing.isEmpty ? text : existing + " " + text
          self.pill.updateSend()
          if NSApp.isActive { self.pill.focusDraft() }
          self.pill.setStatus(status)
        } else if delivery == "manager", let destination, destination.run.hasPrefix("code-") {
          self.keepSpoken(text, for: destination)
        } else {
          self.pill.parkTranscript(text, for: destination, recipient: delivery)
          self.pill.setStatus(status)
        }
      }
    }
    cliState = CliBootstrap.status()
    #if SYNTH_NOTEBOOK
      let allowUpdates = unifiedLaunchPolicy.allowUpdateCheckOnLaunch && AppUpdateCheck.isEnabled()
    #else
      let allowUpdates = AppUpdateCheck.isEnabled()
    #endif
    if allowUpdates {
      updateState = .checking
      Task(priority: .utility) { [weak self] in
        let state = await AppUpdateCheck.check()
        guard let self else { return }
        self.updateState = state
        self.rebuildMenu()
      }
    } else {
      updateState = .disabled
    }
    rebuildMenu()
    let choice =
      Shortcut.Choice(rawValue: UserDefaults.standard.string(forKey: "shortcut") ?? "") ?? .space
    #if SYNTH_NOTEBOOK
      if unifiedLaunchPolicy.allowGlobalShortcutOnLaunch { installShortcut(choice, onLaunch: true) }
    #else
      installShortcut(choice, onLaunch: true)
    #endif
    let center = NSWorkspace.shared.notificationCenter
    for name in [
      NSWorkspace.sessionDidResignActiveNotification, NSWorkspace.willSleepNotification,
      NSWorkspace.screensDidSleepNotification,
    ] {
      center.addObserver(self, selector: #selector(suspendCapture(_:)), name: name, object: nil)
    }
    center.addObserver(
      self, selector: #selector(leftApplication(_:)),
      name: NSWorkspace.didDeactivateApplicationNotification, object: nil)
    DistributedNotificationCenter.default().addObserver(
      self, selector: #selector(suspendCapture(_:)),
      name: NSNotification.Name("com.apple.screenIsLocked"), object: nil)
    NotificationCenter.default.addObserver(
      self, selector: #selector(screensChanged),
      name: NSApplication.didChangeScreenParametersNotification, object: nil)
    for name in [
      NSApplication.didResignActiveNotification,
      NSWindow.didResignKeyNotification,
    ] {
      NotificationCenter.default.addObserver(
        self, selector: #selector(handleDictationFocusResign(_:)), name: name, object: nil)
    }
    #if SYNTH_NOTEBOOK
      let workspace = unifiedLaunchPolicy.openUnifiedWindowOnLaunch
    #else
      let workspace = UserDefaults.standard.bool(forKey: "workspaceOnLaunch")
    #endif
    let explicitOffline =
      CommandLine.arguments.contains("--offline")
      || ProcessInfo.processInfo.environment["SYNTH_CODE_OFFLINE"] == "1"
    let begin: () -> Void = { [weak self] in self?.begin(workspace: workspace, explicitOffline: explicitOffline) }
    guard !explicitOffline, let client = try? Setup.usageClient(),
      let setup = try? ClientSetup(client: client, begin: begin) else { return begin() }
    setup.onChange = { [weak self] in self?.syncWorkspace() }
    clientSetup = setup
    setup.start()
  }

  /// Everything that may start the client comes after its setup.
  private func begin(workspace: Bool, explicitOffline: Bool) {
    #if SYNTH_NOTEBOOK
      let allowAutoConnect = !explicitOffline || NotebookSavedSessions.resuming != nil
    #else
      let allowAutoConnect = !explicitOffline
    #endif
    if allowAutoConnect, let last = sessionToConnect() {
      #if SYNTH_NOTEBOOK
        let reopen = NotebookSavedSessions.resuming == last && last.privateConversation
        connect(last, restoring: true, inApp: true, reopenSavedThread: reopen)
      #else
        connect(last, restoring: true)
      #endif
    } else {
      updatingState("Synth Code")
      if !workspace { reveal() }
    }
    if workspace { showWorkspace() }
  }

  private func sessionToConnect() -> Destination? {
    let saved = Setup.saved
    #if SYNTH_NOTEBOOK
      guard unifiedLaunchPolicy.returnsToLastProject, !saved.isEmpty else { return saved.first }
      notebookService = try? NotebookService()
      let last = notebookService.flatMap { NotebookLocalState(directory: $0.owner).lastFolder }
      return unifiedLaunchPolicy.session(from: saved, last: last)
    #else
      return saved.first
    #endif
  }

  private func syncVisualPanelBridge(_ snapshot: Object, client: Runtime) {
    guard let directory = VisualPanelBridgePaths.attached(snapshot, to: client.destination) else {
      stopVisualPanelBridge()
      return
    }
    if visualPanelBridge?.paths == directory { return }
    stopVisualPanelBridge()
    if let grant = launchGrant, grant.directory == directory.stateDirectory.path,
      grant.run == client.destination.run
    {
      pill.panelMux.launchGrant = grant
      launchGrant = nil
      if let area = pill.window.screen?.visibleFrame {
        pill.window.setFrameTopLeftPoint(
          NSPoint(x: area.midX - pill.window.frame.width / 2, y: area.maxY - 5))
      }
    }
    let bridge = VisualPanelBridge(pill: pill, paths: directory, measurementRun: client.destination.run)
    bridge.onMeasurementExpired = { [weak self, weak client] in
      guard let self, let client, self.runtime === client,
        self.visualPanelBridge?.paths == directory
      else { return }
      self.schedulePushRefresh(for: client)
    }
    bridge.fetchBlockAnswers { [weak self, weak client] in
      guard let client, self?.runtime === client else { throw Refusal("detached") }
      try await client.savePanels(in: directory)
    }
    visualPanelBridge = bridge
    bridge.start()
  }

  /// The panels on screen always belong to the attached session, so its message box takes the draft.
  private func addPanelDraft(_ draft: String) -> MessagePlacement {
    guard let session = runtime?.destination else { return .refused(.unavailable) }
    showWorkspace()
    guard let desktop, desktop.visible else { return .refused(.unavailable) }
    return desktop.addToMessage(draft, session: session)
  }

  private func stopVisualPanelBridge() {
    guard let bridge = visualPanelBridge else { return }
    bridge.stop()
    pill.panelMux.launchGrant = nil
    visualPanelBridge = nil
    pill.setVisualPanels([])
  }

  func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool
  {
    #if SYNTH_NOTEBOOK
      if let desktop, desktop.visible { desktop.present() }
      else { showWorkspace() }
    #else
      if let desktop, desktop.visible { desktop.present() }
      else if UserDefaults.standard.bool(forKey: "workspaceOnLaunch") { showWorkspace() }
      else { reveal() }
    #endif
    return false
  }

  @objc private func suspendCapture(_ notification: Notification) {
    pill.cancelProposal()
    // Invalidate pending permissions and transcription callbacks as well as live capture.
    if mic.phase != .idle { mic.cancel("Microphone off · draft unchanged") }
    clearConversation()
    voiceTarget = nil
    pill.dictationGuard.reset()
    pill.dismissCard(reset: true)
  }

  /// A closed session is asked through a connection of its own, which ends with the request.
  private lazy var spoken = SpokenOutbox { [weak self] session, action, arguments in
    if let shown = self?.runtime, shown.destination == session {
      return try await shown.request(action, arguments)
    }
    let own = Runtime(session)
    defer { own.close() }
    return try await own.request(action, arguments)
  }

  private func keepSpoken(_ text: String, for session: Destination) {
    Task { @MainActor [weak self] in
      guard let self else { return }
      let hold = await self.spoken.add(text, to: session)
      self.showSpoken(hold, for: session)
    }
  }

  /// Words a session could not take are offered to it again each time it is read.
  private func offerSpoken(to session: Destination) {
    let before = spoken.held[session]
    guard before != nil, Date().timeIntervalSince(spokenOffered) > 5 else { return }
    spokenOffered = Date()
    Task { @MainActor [weak self] in
      guard let self else { return }
      let hold = await self.spoken.deliver(to: session)
      if self.spoken.held[session] != before { self.showSpoken(hold, for: session) }
    }
  }

  private var spokenOffered = Date.distantPast

  private func showSpoken(_ hold: SpokenHold?, for session: Destination) {
    if let words = spoken.takeBack(from: session) {
      pill.parkTranscript(words, for: session, recipient: "manager")
    }
    let shown = runtime?.destination == session
    let place = shown ? "Manager draft" : sessionLabel(session)
    pill.setStatus(hold?.label ?? "Dictation added · " + place)
    if shown, let hold { desktop?.managerDraftHeld(hold) }
  }

  private var dictationFocusResignPolicy: DictationFocusGuard.FocusResignPolicy {
    UserDefaults.standard.bool(forKey: "pauseDictationOnFocusLoss")
      ? .pauseCapture : .preserveTarget
  }

  private func captureDictationBinding(desktopSurface: Bool) -> DictationTargetBinding {
    let dest = runtime?.destination ?? pill.activeSession
    let target = desktopSurface ? nil : (pill.draft.stringValue.isEmpty ? managerVoiceTarget : nil)
    return DictationTargetBinding(
      sessionID: dest?.run ?? "local",
      destination: dest,
      delivery: desktopSurface ? "manager" : pill.delivery,
      targetRevision: nativeManagerTarget?.revision ?? (current["epoch"] as? String),
      voiceTarget: target,
      desktopSurface: desktopSurface)
  }

  @objc private func handleDictationFocusResign(_ notification: Notification) {
    guard mic.phase != .idle else { return }
    if notification.name == NSWindow.didResignKeyNotification {
      let activeWindow: NSWindow? = desktopAudio ? desktop?.window : pill.window
      guard let resigning = notification.object as? NSWindow, resigning === activeWindow else {
        return
      }
    }
    switch pill.dictationGuard.handleFocusResign(
      phase: mic.phase, policy: dictationFocusResignPolicy)
    {
    case .ignored:
      return
    case .preserved(let status):
      if desktopAudio { desktop?.setVoice(mic.phase, label: status) }
      else { pill.setStatus(status) }
    case .pauseCapture(let status):
      if desktopAudio { desktop?.setVoice(mic.phase, label: status) }
      else { pill.setStatus(status) }
      if mic.phase == .recording { mic.finish() }
    }
  }

  private func saveSessionSnapshot(for session: Destination?) {
    let existing = sessionCache.snapshot(for: session)
    let card = pill.currentCard ?? existing?.card
    let cardKey = pill.currentCard != nil ? pill.currentCardKey : existing?.cardKey
    let cardVisible = pill.currentCard != nil ? pill.isCardVisible : (existing?.cardVisible ?? false)
    let lastKey = lastManagerCard ?? existing?.lastReplyKey
    let history = managerConversation.history.isEmpty ? (existing?.history ?? []) : managerConversation.history
    let transcript = nativeManagerTranscript.isEmpty
      ? (existing?.nativeTranscript ?? []) : nativeManagerTranscript
    let modelLabel = nativeManagerTarget?.modelDisplayName ?? existing?.nativeModelLabel
    let modelID = nativeManagerTarget?.model ?? existing?.nativeModelID
    sessionCache.save(
      .init(
        card: card, cardKey: cardKey, cardVisible: cardVisible, lastReplyKey: lastKey,
        history: history, nativeTranscript: transcript, nativeModelLabel: modelLabel,
        nativeModelID: modelID),
      for: session)
  }

  private func restoreSessionSnapshot(for session: Destination?) {
    guard let saved = sessionCache.snapshot(for: session) else { return }
    managerConversation.restore(saved.history)
    lastManagerCard = saved.lastReplyKey
    nativeManagerTranscript = saved.nativeTranscript
    if saved.cardVisible, let card = saved.card {
      pill.present(card, key: saved.cardKey, update: true)
    }
  }

  private func clearConversation(keepAgents: Bool = false, keepCard: Bool = false) {
    if !keepCard {
      managerConversation.clear()
      lastManagerCard = nil
      nativeManagerTranscript = []
    }
    managerOffer = nil
    if keepAgents { return }
    monitor.hide()
    workers.removeAll()
    workerRevision = nil
  }

  func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
    guard !draftKeeper.save() else { return .terminateNow }
    let alert = Dialog()
    alert.messageText = "Unsent messages not saved"
    alert.informativeText = "Quitting now loses them."
    alert.addButton(withTitle: "Cancel")
    alert.addButton(withTitle: "Quit anyway")
    return alert.runModal() == .alertSecondButtonReturn ? .terminateNow : .terminateCancel
  }

  func applicationWillTerminate(_ notification: Notification) {
    draftKeeper.close()
    clientSetup?.stop()
    #if SYNTH_NOTEBOOK
      notebookHost?.close()
    #endif
    signInHelper.cancel()
    desktop?.cancelAccountAction()
    standaloneDeviceSheet.dismiss()
    Task { @MainActor [weak self] in await self?.standaloneAuth.cancel() }
    desktop?.reset()
    stopVisualPanelBridge()
    pill.cancelProposal()
    mic.cancel()
    clearConversation()
    poll?.cancel()
    runtime?.close()
  }

  // Scope shortcuts to this app's responder chain.
  private func installKeyboardCommands() {
    #if SYNTH_NOTEBOOK
      NSApp.mainMenu = NotebookApplication.buildMenu(
        notebookTarget: self,
        notebookAction: #selector(performNotebookMenu(_:)),
        populateAppMenu: { app in
          app.addItem(withTitle: "Show pill", action: #selector(Self.reveal), keyEquivalent: "j").target = self
          app.addItem(withTitle: "Usage", action: #selector(Self.showBalance), keyEquivalent: "").target = self
          app.addItem(withTitle: "Plugins…", action: #selector(Self.openPlugins), keyEquivalent: "").target = self
          app.addItem(withTitle: "Settings…", action: #selector(Self.preferences), keyEquivalent: ",").target = self
        },
        insertCompanionMenus: { main in
          let threads = NSMenuItem()
          threads.submenu = NotebookThreadCommand.menu(target: self, action: #selector(Self.performNotebookMenu(_:)))
          main.addItem(threads)
        }
      )
      return
    #else
      let main = NSMenu()
      let app = NSMenu(title: "Synth Code")
      let edit = NSMenu(title: "Edit")
      for submenu in [app, edit] {
        let entry = NSMenuItem()
        entry.submenu = submenu
        main.addItem(entry)
      }
      app.addItem(withTitle: "New thread", action: #selector(newWorkspaceThread), keyEquivalent: "n").target = self
      app.addItem(withTitle: "Search threads", action: #selector(searchWorkspace), keyEquivalent: "k").target = self
      app.addItem(withTitle: "Show pill", action: #selector(reveal), keyEquivalent: "j").target = self
      app.addItem(withTitle: "Open Synth Code", action: #selector(showWorkspace), keyEquivalent: "0").target = self
      app.addItem(withTitle: "Close Window", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
      app.addItem(.separator())
      app.addItem(withTitle: "Plugins…", action: #selector(openPlugins), keyEquivalent: "").target =
        self
      app.addItem(withTitle: "Settings…", action: #selector(preferences), keyEquivalent: ",").target =
        self
      app.addItem(.separator())
      app.addItem(withTitle: "Quit Synth Code", action: #selector(quit), keyEquivalent: "q")
        .target = self
      edit.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
      edit.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
      edit.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
      edit.addItem(
        withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
      let threads = NSMenu(title: "Threads")
      let threadItem = NSMenuItem()
      threadItem.submenu = threads
      main.addItem(threadItem)
      let pin = threads.addItem(withTitle: "Toggle pin", action: #selector(toggleWorkspacePin), keyEquivalent: "p")
      pin.keyEquivalentModifierMask = [.command, .shift]
      pin.target = self
      threads.addItem(.separator())
      for index in 1...9 {
        let item = threads.addItem(withTitle: "Thread \(index)", action: #selector(selectWorkspaceThread(_:)), keyEquivalent: String(index))
        item.tag = index - 1
        item.target = self
      }
      NSApp.mainMenu = main
    #endif
  }

  private lazy var statusMenu = StatusMenuPresenter(
    state: { [weak self] in self?.statusMenuState ?? .init() }, perform: { [weak self] in self?.perform($0) })

  private func rebuildMenu() {
    statusMenu.refresh()
    item?.menu = statusMenu.menu
  }

  private var statusMenuState: StatusMenu.State {
    var state = StatusMenu.State()
    state.waiting = runtime == nil ? 0 : decisionCount
    state.pillShown = pill.window.isVisible
    state.shortcut = selectedShortcut?.rawValue
    state.sessions = visibleRoutes.map {
      .init(name: sessionLabel($0), destination: $0, current: $0 == runtime?.destination)
    }
    state.attached = runtime != nil
    state.sessionList = managesAgents ? monitor.shown : nil
    state.panelsHidden = hidden
    state.somePanelsClosed = !hiddenPanels.isEmpty
    if case .updateAvailable(let latest, let address) = updateState { state.update = .init(version: latest, address: address) }
    state.commandLine = .init(words: cliState.isManaged ? cliState.statusLabel : cliState.actionLabel, managed: cliState.isManaged)
    state.remembers = Setup.historyEditable ? !UserDefaults.standard.bool(forKey: "noHistory") : nil
    return state
  }

  private func perform(_ command: StatusMenu.Command) {
    switch command {
    case .decide: if waitingCount == 0, coreApproval { showWorkspace() } else { chooseQuestion() }
    case .openApp: showWorkspace()
    case .pill: if pill.window.isVisible { hide() } else { reveal() }
    case .session(let destination): if routes.contains(destination) { connect(destination) }
    case .newSession: newSession()
    case .meteredSession: modelSession()
    case .attachProject: openProject()
    case .sessionList: toggleSessions()
    case .stopReview: stop()
    case .detach: detach()
    case .panels: togglePanels()
    case .hiddenPanels: restorePanels()
    case .reviewSelection: review()
    case .settings: preferences()
    case .plugins: openPlugins()
    case .usage: readiness()
    case .projectContext:
      break  // a build without the context window has no such entry in its menu
    case .update: openAppUpdate()
    case .commandLine: installCLI()
    case .connections: forgetConnections()
    case .quit: quit()
    }
  }

  private func installShortcut(_ choice: Shortcut.Choice, onLaunch: Bool = false) {
    guard selectedShortcut != choice else { return }
    do {
      try shortcut.register(choice)
      selectedShortcut = choice
      pill.window.revealShortcut = choice
      UserDefaults.standard.set(choice.rawValue, forKey: "shortcut")
      rebuildMenu()
    } catch {
      // A second copy can already own the global shortcut. Keep Dock reveal usable.
      if !onLaunch { Setup.warn("Shortcut unavailable", detail: choice.rawValue) }
    }
  }

  @objc private func chooseProject(_ sender: NSMenuItem) {
    guard let route = sender.representedObject as? Destination, routes.contains(route) else {
      return
    }
    connectWithDraft(route)
  }

  /// A draft written without a session belongs to none, so it goes to the one that the person opens for it.
  private func connectWithDraft(_ route: Destination) {
    let text = runtime == nil && draftDestination == nil && pill.delivery == "manager" ? pill.draft.stringValue : ""
    if !text.isEmpty { pill.draft.stringValue = "" }
    connect(route)
    if !text.isEmpty, pill.draft.stringValue.isEmpty { pill.draft.stringValue = text }
    updateControls()
  }

  private func offerSession(_ goal: String) {
    let title = goal.trimmingCharacters(in: .whitespacesAndNewlines)
    let brief = title.isEmpty ? "New session" : title
    pill.present(.init(heading: "Local session", text: brief, goal: brief))
  }

  @objc private func openProject() {
    chooseProjectDestination { connectWithDraft($0) }
  }

  private func chooseProjectDestination(_ chosen: (Destination) -> Void) {
    guard NSApp.modalWindow == nil, pending == nil, mic.phase == .idle else { return }
    do {
      if let destination = try Setup.choose() { chosen(destination) }
    } catch { Setup.warn("Attach unavailable", detail: error.localizedDescription) }
  }

  private func connect(_ destination: Destination, restoring: Bool = false, inApp: Bool = false,
                       reopenSavedThread: Bool = false) {
    if runtime?.destination == destination && !reopenSavedThread {
      if !inApp { reveal() }
      return
    }
    let owner = runtime?.destination ?? draftDestination
    guard pending == nil, mic.phase == .idle, !contextOpen else {
      if !inApp && runtime != nil { reveal() }
      return
    }
    guard desktop?.confirmSwitch(to: destination) != false else { return }
    saveSessionSnapshot(for: owner)
    pill.parkDraft(for: owner)
    releaseConnection()
    draftDestination = nil
    hidden = restoring && UserDefaults.standard.bool(forKey: "hideReviewPanels")
    let next = Runtime(destination, reopenSavedThread: reopenSavedThread)
    runtime = next
    pill.activeSession = destination
    visits = Array(([destination] + visits.filter { $0 != destination }).prefix(60))
    pill.setDestination(destination.port != nil)
    pill.restoreDraft(for: destination)
    restoreSessionSnapshot(for: destination)
    pill.title.stringValue = sessionLabel(destination) + " · attaching"
    pill.setStatus(Pill.standby)
    updateControls()
    #if SYNTH_NOTEBOOK
      if !restoring && !CommandLine.arguments.contains("--offline")
        && ProcessInfo.processInfo.environment["SYNTH_CODE_OFFLINE"] != "1"
      {
        desktop?.setAccountlessOffline(false)
      }
      if !restoring && !inApp { reveal() }
    #else
      if restoring && !UserDefaults.standard.bool(forKey: "workspaceOnLaunch") {
        // An automatic reconnect must not take keystrokes from the foreground app.
        pill.placeForReveal(asked: false)
        pill.window.presentUpdate()
      } else if !restoring && !inApp {
        reveal()
      }
    #endif
    pushCoordinator.reset(cursor: 0)
    pushCoordinator.markDisconnected()
    latestAutomationProjection = nil
    pendingPushRefresh = false
    forceDesktopThreadRefresh = false
    pushCoordinator.onRefreshNeeded = { [weak self] in
      self?.schedulePushRefresh(for: next, forceThread: true)
    }
    pushCoordinator.onResyncNeeded = { [weak self] _ in
      self?.schedulePushRefresh(for: next, forceThread: true)
    }
    pushCoordinator.onLiveChunk = { [weak self] _ in
      self?.schedulePushRefresh(for: next, forceThread: true)
    }
    pushCoordinator.onApprovalSettled = { [weak self] _ in
      self?.schedulePushRefresh(for: next, forceThread: true)
    }
    pushCoordinator.onPluginsChanged = { [weak self] payload in
      self?.handlePluginsChanged(payload)
    }
    pushCoordinator.onAutomationsChanged = { [weak self] projection in
      self?.latestAutomationProjection = projection
      self?.desktop?.setAutomations(projection)
    }
    pushCoordinator.onPortalChanged = { [weak self] payload in
      self?.desktop?.applyPortalChanged(payload)
    }
    let stream = SessionStream(
      client: next, coordinator: pushCoordinator,
      refresh: { [weak self] in
        guard let self else { return }
        self.forceDesktopThreadRefresh = true
        if self.refreshing { self.pendingPushRefresh = true } else { await self.refresh(next) }
      },
      lost: { [weak self] in self?.showLink(.reconnecting) })
    sessionStream = stream
    poll = Task { await stream.run() }
    rebuildMenu()
  }

  /// TEXT was sent in SESSION. No field of the app may offer the same words as a draft of that session.
  private func draftSent(_ text: String, in session: Destination) {
    pill.sent(text, in: session)
    desktop?.sent(text, in: session)
    draftKeeper.save()
  }

  /// Messages that other clients of the session sent since the last look.
  private func noteSent(_ rows: [Object], in session: Destination) {
    let sent = rows.compactMap { row -> (seq: Int, text: String)? in
      guard row["role"] as? String == "user", let seq = row["seq"] as? Int, let text = row["text"] as? String
      else { return nil }
      return (seq, text)
    }
    let last = draftKeeper.seen[session]
    if let seen = last {
      for message in sent where message.seq > seen { draftSent(message.text, in: session) }
    }
    draftKeeper.saw(max(last ?? 0, sent.map(\.seq).max() ?? 0), in: session)
  }

  private func refreshManagerDraft() {
    guard let client = runtime, client.destination.run.hasPrefix("code-") else { return }
    schedulePushRefresh(for: client)
  }

  private func schedulePushRefresh(for client: Runtime, forceThread: Bool = false) {
    guard runtime === client else { return }
    if forceThread { forceDesktopThreadRefresh = true }
    if refreshing {
      pendingPushRefresh = true
      return
    }
    Task { [weak self] in
      await self?.refresh(client)
    }
  }

  /// Every place that shows work as running follows the one state of the connection.
  private func showLink(_ link: SessionLink) {
    desktop?.setLink(link)
    pill.panelMux.confirmed = link == .live
    if link != .live { pill.busy = false }
  }

  private func handlePluginsChanged(_ payload: Object) {
    desktop?.applyPluginsChanged(payload)
    standalonePluginsSheet?.applyPluginsChanged(payload)
  }

  @objc private func detach() {
    guard pending == nil, desktop?.confirmSwitch(to: nil) != false else { return }
    let owner = runtime?.destination ?? draftDestination
    saveSessionSnapshot(for: owner)
    pill.parkDraft(for: owner)
    releaseConnection()
    pill.activeSession = nil
    pill.restoreDraft(for: nil)
    restoreSessionSnapshot(for: nil)
  }

  private func releaseConnection() {
    desktopCursor = nil
    desktopAttempt = nil
    latestAutomationProjection = nil
    desktop?.reset()
    if let attached = runtime?.destination {
      draftDestination = pill.draft.stringValue.isEmpty ? nil : attached
    }
    hide()
    poll?.cancel()
    poll = nil
    sessionStream?.stop()
    sessionStream = nil
    pushCoordinator.markDisconnected()
    pushCoordinator.reset(cursor: 0)
    pendingPushRefresh = false
    forceDesktopThreadRefresh = false
    stopVisualPanelBridge()
    retirePanels()
    hiddenPanels.removeAll()
    runtime?.close()
    runtime = nil
    current = [:]
    conversationRevision = nil
    nativeManagerTarget = nil
    nativeManagerActive = false
    coreApproval = false
    pill.nativeManagerTarget = nil
    pill.nativeManager = nil
    recoveryDetail = ""
    clearConversation()
    pill.dismissCard(reset: true)
    pill.busy = false
    pill.setDestination(false)
    pill.setStatus(Pill.standby)
    updatingState("Synth Code")
  }

  @objc private func quit() { NSApp.terminate(nil) }

  @objc private func reveal() {
    guard NSApp.modalWindow == nil, !presentsSetup else { return }
    if runtime == nil, let draftDestination {
      connect(draftDestination)
      return
    }
    if !pill.window.isVisible {
      priorApplication = FocusReturn.target(
        front: NSWorkspace.shared.frontmostApplication, own: .current, last: lastApplication,
        windowOpen: desktop?.visible == true)
    }
    pill.placeForReveal()
    // A Dock click or the reveal shortcut is an explicit request, even over another app.
    pill.window.orderFrontRegardless()
    pill.window.makeKey()
    pill.focusDraft(reveal: true)
    refreshManagerDraft()
  }

  @objc private func leftApplication(_ notification: Notification) {
    guard let left = notification.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication,
      left != .current else { return }
    lastApplication = left
  }

  /// Puts the pill away. Work that is under way in the session goes on.
  @objc private func hide() {
    monitor.hide()
    pill.cancelProposal()
    if mic.phase != .idle {
      mic.cancel("Capture cancelled · draft unchanged")
    }
    let wasKey = pill.window.isKeyWindow
    pill.window.orderOut(nil)
    if wasKey, let priorApplication, !priorApplication.isTerminated,
      NSWorkspace.shared.frontmostApplication?.processIdentifier
        == ProcessInfo.processInfo.processIdentifier
    {
      priorApplication.activate(options: [])
    }
    priorApplication = nil
  }

  private func toggleSpeech() {
    switch mic.phase {
    case .idle:
      let binding = captureDictationBinding(desktopSurface: false)
      voiceTarget = binding.voiceTarget
      pill.dictationGuard.begin(binding)
      mic.start()
    case .recording: mic.finish()
    case .requesting, .transcribing: mic.cancel()
    }
  }

  private var managerVoiceTarget: ManagerVoiceTarget? {
    guard let client = runtime, let epoch = current["epoch"] as? String, pill.delivery == "manager",
      pending == nil, !contextOpen
    else { return nil }
    return ManagerVoiceTarget(
      client.destination, epoch: epoch, binding: binding, nativeManager: nativeManagerTarget)
  }

  private var voiceTargetMatches: Bool {
    guard let target = voiceTarget else { return false }
    return target == managerVoiceTarget
  }

  private func updateControls() {
    let idle = mic.phase == .idle
    let ready = pending == nil && idle && !contextOpen
    pill.attach.isEnabled = pending == nil && idle && !contextOpen
    pill.record.isEnabled = pending == nil && !contextOpen
    pill.draft.isEditable = ready
    pill.turn.isEnabled = ready
    let outstanding = (current["submissions"] as? [Object] ?? []).contains {
      $0["status"] as? String == "in_doubt"
    }
    let active = binding["status"] as? String == "active"
    let local =
      runtime == nil
      || (current["epoch"] is String && (active || binding["status"] as? String == "unbound"))
    pill.canSend =
      ready && (pill.delivery == "manager" ? local : (active && !outstanding && !direct))
    balanceLabel()
    pill.canSendVoice = voiceTargetMatches
    let count = waitingCount
    #if SYNTH_NOTEBOOK
      notebookHost?.updateWaitingQuestionsCount(count)
    #endif
    pill.managerProject = pill.activeSession.map(managerProject) ?? ""
    pill.showEditor(runtime != nil, questions: decisionCount, managerSession: pill.activeSession.map(managerDraftOwnerLabel))
    MenuBarMark.show(waiting: runtime == nil ? 0 : decisionCount, on: item?.button)
    syncWorkspace()
  }

  /// The decisions that wait for the owner, by the bridge's count.
  private var waitingCount: Int { (current["waiting"] as? Int ?? 0) + (current["deferred"] as? Int ?? 0) }
  private var decisionCount: Int { waitingCount + (coreApproval ? 1 : 0) }
  private var binding: Object { current["binding"] as? Object ?? [:] }

  private func updatingState(_ label: String) {
    pill.title.stringValue = runtime == nil ? "No project" : label
    pill.cost.stringValue = ""
    pill.recovery.stringValue = ""
    updateControls()
  }

  private func refresh(_ client: Runtime) async {
    guard !refreshing, runtime === client else { return }
    refreshing = true
    defer {
      refreshing = false
      if pendingPushRefresh && runtime === client {
        pendingPushRefresh = false
        Task { [weak self] in await self?.refresh(client) }
      }
    }
    do {
      if let saved = confirmation, saved.0 == client.destination && pending == nil {
        if let result = try? await client.request("submitted", saved.1),
          result["status"] as? String == "accepted", runtime === client
        {
          confirmation = nil
          pill.setStatus("Sent to Codex")
          if attempt?.matches(pill.draft.stringValue) == true {
            pill.draft.stringValue = ""
            pill.turn.stringValue = ""
          }
          attempt = nil
        }
      }
      let result = try await client.request("snapshot", ["surface": "floating"])
      guard runtime === client else { return }
      if let authEvent = (result["auth_session"] as? Object) ?? (result["auth_invalidation"] as? Object) {
        desktop?.applyAuthEvent(authEvent)
        standaloneAuth.handlePipeEvent(authEvent)
      }
      showLink(client.isStreamOpen ? .live : .reconnecting)
      syncVisualPanelBridge(result, client: client)
      if let epoch = current["epoch"] as? String, epoch != result["epoch"] as? String {
        let next = result["binding"] as? Object
        let sameOwner = managesAgents && next?["status"] as? String == "active"
          && next?["generation"] as? String == binding["generation"] as? String
          && next?["availability"] as? Int == binding["availability"] as? Int
        saveSessionSnapshot(for: client.destination)
        clearConversation(keepAgents: sameOwner, keepCard: true)
        conversationRevision = nil
        desktopCursor = nil
        nativeManagerTarget = nil
        pill.nativeManagerTarget = nil
        voiceTarget = nil
      }
      let before = managesAgents
      current = result
      if before != managesAgents { rebuildMenu() }
      if !UserDefaults.standard.bool(forKey: "noHistory"),
        !isBlankPrivateThread(client.destination),
        Setup.saved.first != client.destination
      {
        Setup.saved = [client.destination] + Setup.saved.filter { $0 != client.destination }
        rebuildMenu()
      }
      let status = binding["status"] as? String ?? "unavailable"
      let active = status == "active"
      let attached = active && binding["thread"] is String && !direct
      pill.setDestination(client.destination.port != nil, codex: attached)
      if !direct || !active || conversationRevision == nil {
        let folder = URL(fileURLWithPath: client.destination.workspace).lastPathComponent
        pill.title.stringValue = direct ? folder : client.destination.run
      }
      let recovery = result["recovery"] as? Object ?? [:]
      let waiting = result["waiting"] as? Int ?? 0
      let reason = recovery["reason"] as? String ?? ""
      let issue = !["", "healthy", "unobserved"].contains(reason)
      recoveryDetail = issue ? SessionTrouble.word(reason) : ""
      let unresolved = (result["submissions"] as? [Object] ?? []).contains {
        $0["status"] as? String == "in_doubt"
      }
      if !active && status != "unbound" {
        clearConversation()
        pill.cancelProposal()
        if sessionNames.removeValue(forKey: client.destination) != nil { rebuildMenu() }
        pill.recovery.stringValue = "Session " + status
        pill.dismissCard(reset: true)
        conversationRevision = nil
        nativeManagerTarget = nil
        nativeManagerActive = false
        coreApproval = false
        pill.nativeManagerTarget = nil
        pill.nativeManager = nil
        pill.busy = false
      } else if unresolved {
        pill.recovery.stringValue = "Codex submission unconfirmed"
      } else if issue
        && !(pill.delivery == "manager"
          && ["pending_settlement", "exhausted"].contains(reason))
      {
        pill.recovery.stringValue = recoveryDetail
      } else {
        pill.recovery.stringValue = ""
      }
      let isNative = client.destination.run.hasPrefix("code-") && status == "unbound"
      if let snapshotCursor = result["cursor"] as? Int {
        pushCoordinator.syncSnapshotCursor(snapshotCursor)
        if pushCoordinator.pendingResyncAck && client.isPushStreamConnected {
          pushCoordinator.acknowledgeResyncCompleted(cursor: snapshotCursor)
          Task { _ = try? await client.acknowledgeResync(cursor: snapshotCursor) }
        }
      }
      if isNative { offerSpoken(to: client.destination) }
      if isNative, let epoch = result["epoch"] as? String {
        let route = client.destination
        let workspace = desktop?.managerDraftRequest(for: route, epoch: epoch)
        let compact = pill.managerDraftRequest(for: route, epoch: epoch)
        // Both surfaces can be visible. Never commit one field over another dirty editor.
        if let a = workspace?["text"] as? String, let b = compact?["text"] as? String, a != b {
          desktop?.managerDraftUnavailable()
          pill.setStatus("Manager drafts differ · local drafts kept")
        } else if let request = compact?["text"] != nil ? compact : (workspace ?? compact) {
          do {
            let draft = try await client.request("desktop-draft", request)
            guard runtime === client else { return }
            if let workspace { desktop?.receiveManagerDraft(draft, for: route, request: workspace) }
            if let compact { pill.receiveManagerDraft(draft, for: route, request: compact) }
          } catch {
            guard runtime === client else { return }
            if workspace?["text"] != nil { desktop?.managerDraftUnavailable() }
            if compact?["text"] != nil { pill.setStatus("Manager draft unavailable") }
          }
        }
      }
      let shouldRefreshThread = forceDesktopThreadRefresh
      if isNative, let epoch = result["epoch"] as? String,
        let cursor = result["cursor"] as? Int,
        cursor != desktopCursor || shouldRefreshThread || desktop?.hasActiveTurns == true
          || nativeManagerActive || nativeManagerTarget == nil
      {
        forceDesktopThreadRefresh = false
        do {
          let frame = try await client.request("desktop-thread", ["epoch": epoch])
          guard runtime === client else { return }
          // A long record is added up over several frames, also while nothing else happens.
          forceDesktopThreadRefresh = frame["agents_reading"] as? Bool == true
          if let frameCursor = frame["cursor"] as? Int {
            pushCoordinator.syncSnapshotCursor(frameCursor)
            if pushCoordinator.pendingResyncAck && client.isPushStreamConnected {
              pushCoordinator.acknowledgeResyncCompleted(cursor: frameCursor)
              Task { _ = try? await client.acknowledgeResync(cursor: frameCursor) }
            }
          }
          func messages(_ target: String) -> [Desktop.Message] {
            (frame["items"] as? [Object] ?? []).compactMap { row -> Desktop.Message? in
              row["recipient"] as? String == target ? Desktop.Message(row) : nil
            }
          }
          noteSent(frame["items"] as? [Object] ?? [], in: client.destination)
          let entries = messages("core")
          let managerMessages = messages("manager")
          if let desktop {
            let side = (frame["agents"] as? [Object] ?? []).filter { $0["group"] as? String == "side" }
              .compactMap { $0["id"] as? String }
            desktop.updateLive(frame, threads: Dictionary(
              uniqueKeysWithValues: Set(side + ["manager", "side", "visualizer"]).map { ($0, messages($0)) }))
            desktop.setManager(managerMessages)
            if desktopCursor == nil && pending == nil && !desktop.input.isHidden { desktop.setSending(false) }
          }
          desktopCursor = frame["cursor"] as? Int
          let opening = frame["opening"] as? Object
          let legacy = frame["opening"] == nil ? (frame["items"] as? [Object])?.first { $0["role"] as? String == "user" } : nil
          if let title = (opening ?? legacy)?["text"] as? String, !title.isEmpty {
            let name = threadTitle(title)
            if sessionNames[client.destination] != name {
              sessionNames[client.destination] = name
              if Setup.allowsPins {
                var titles = UserDefaults.standard.dictionary(forKey: "threadTitles") as? [String: String] ?? [:]
                let keys = Set(routes.map { $0.workspace + "\n" + $0.run })
                titles = titles.filter { keys.contains($0.key) }
                titles[client.destination.workspace + "\n" + client.destination.run] = name
                UserDefaults.standard.set(titles, forKey: "threadTitles")
              }
              if !UserDefaults.standard.bool(forKey: "noHistory"), Setup.saved.first != client.destination {
                Setup.saved = [client.destination] + Setup.saved.filter { $0 != client.destination }
                rebuildMenu()
              }
              syncWorkspace()
            }
          }
          let resolved = NativeManagerTarget(frame["manager_target"] as? Object)
          nativeManagerTarget = resolved
          pill.nativeManagerTarget = resolved
          if let resolved {
            pill.nativeManager = resolved.menuHeading
          } else {
            let manager = (frame["side_models"] as? [String: String])?["manager"]
            pill.nativeManager = manager.flatMap { $0.isEmpty ? nil : "Manager · " + WorkspaceType.modelName($0) }
          }
          coreApproval = frame["approval"] is Object
          let activeTurns = frame["active"] as? [String: String] ?? [:]
          nativeManagerActive = activeTurns.values.contains("manager")
          pill.managerWaits(nativeManagerActive ? 0 : (frame["waiting"] as? [String: Int])?["manager"] ?? 0)
          let managerRows = (frame["items"] as? [Object] ?? []).filter {
            $0["recipient"] as? String == "manager"
          }
          nativeManagerTranscript = managerRows.compactMap { row in
            guard let role = row["role"] as? String, let text = row["text"] as? String,
              ["user", "agent", "activity"].contains(role)
            else { return nil }
            return (role: role, text: text)
          }
          if let turn = activeTurns.first(where: { $0.value == "manager" })?.key {
            // A row without a place in the journal is still being written.
            let live = managerRows.last { $0["seq"] == nil && $0["role"] as? String == "agent" }
            if let text = live?["text"] as? String, !text.isEmpty {
              pill.show(partial: text, turn: turn, model: resolved)
            } else {
              pill.waitForManager()
            }
          } else {
            pill.busy = false
            if let lastAgent = managerRows.last(where: { $0["role"] as? String == "agent" }),
              let replyText = lastAgent["text"] as? String, !replyText.isEmpty
            {
              let seq = lastAgent["seq"] as? Int ?? 0
              let turn = lastAgent["turn"] as? String ?? ""
              let replyKey = "native-\(seq)-\(turn)-\(replyText.utf8.count)"
              if lastManagerCard != replyKey {
                lastManagerCard = replyKey
                pill.present(
                  .init(
                    heading: "Manager", text: replyText,
                    modelLabel: resolved?.modelDisplayName, modelID: resolved?.model),
                  key: replyKey)
              }
            }
          }
          saveSessionSnapshot(for: client.destination)
          desktop?.setCore(entries, model: frame["model"] as? String ?? "",
                           permission: frame["permissions"] as? String ?? "",
                           agents: (frame["agents"] as? [Object] ?? []).compactMap(Desktop.Agent.init),
                           manager: .init(reported: frame["manager_enabled"] as? Bool))
          if BridgePushCoordinator.hasAutomationPayload(frame),
            let projection = try? BridgePushCoordinator.decodeAutomationProjection(from: frame)
          {
            latestAutomationProjection = projection
            desktop?.setAutomations(projection)
          }
        } catch {
          guard runtime === client else { return }
          if pending == nil { desktop?.setSending(false, error: error.localizedDescription) }
        }
      } else if !active && status != "unbound" {
        desktop?.setManager([])
        desktop?.setCore([], model: "", permission: "")
        latestAutomationProjection = nil
        desktop?.setAutomations(nil)
        desktopCursor = nil
      }
      if isNative, pill.delivery == "manager", let target = nativeManagerTarget, !target.available,
        pill.recovery.stringValue.isEmpty
      {
        pill.recovery.stringValue = target.reason == "chatgpt_sign_in_required"
          ? "ChatGPT sign-in required" : "Manager provider unavailable"
      }
      if direct && active {
        try await conversation(client)
        guard runtime === client else { return }
        try await refreshWorkers(client)
        guard runtime === client else { return }
      }
      updateControls()
      desktop?.setCodexTurns(attached ? CodexTurns(result) : nil)
      if !hidden {
        guard runtime === client else { return }
        await mirror(result["views"] as? [Object] ?? [], client: client)
        if !hidden, waiting > 0, status == "active", runtime === client, mic.phase == .idle,
          pending == nil,
          !observing, !contextOpen, NSApp.modalWindow == nil,
          !pill.window.isKeyWindow, !floating.values.contains(where: { $0.window.isKeyWindow })
        {
          let schedule = try await client.request("manager", ["surface": "floating", "take": true])
          if let info = schedule["alert"] as? Object, let id = (info["ids"] as? [String])?.first,
            runtime === client
          {
            try await openPanel(client, question: id, automatic: true)
          }
        }
      }
    } catch {
      guard runtime === client else { return }
      // The stream ended under this request. `SessionStream` opens the next one and reads again.
      if (error as? Refusal)?.code == "detached" { return showLink(.reconnecting) }
      saveSessionSnapshot(for: client.destination)
      current = [:]
      desktopCursor = nil
      nativeManagerTarget = nil
      nativeManagerActive = false
      coreApproval = false
      pill.nativeManagerTarget = nil
      let destination = client.destination
      let offline = (error as? Refusal)?.code == "local_unavailable" && destination.port == nil
        && destination.run.hasPrefix("code-")
      if !offline && !destination.run.hasPrefix("code-") && !destination.run.hasPrefix("mgr-") {
        desktop?.setManager([])
        desktop?.setCore([], model: "", permission: "")
      }
      if pending == nil && !offline { desktop?.setSending(false, error: error.localizedDescription) }
      showLink(offline ? .offline : .unavailable)
      stopVisualPanelBridge()
      voiceTarget = nil
      clearConversation(keepCard: true)
      retirePanels()
      pill.busy = false
      conversationRevision = nil
      updatingState("Unavailable · " + error.localizedDescription)
    }
  }

  static func cost(_ data: Object?, manager: Bool = false) -> String {
    guard let data else { return "Voice on this Mac" }
    if data["basis"] as? String == "subscription" {
      return "Subscription · unpriced · \(data["remaining_steps"] as? Int ?? 0) steps left"
    }
    func usd(_ key: String) -> String {
      guard let value = data[key] as? Int else { return "Not reported" }
      return "$" + NSDecimalNumber(decimal: Decimal(value) / 1_000_000).stringValue
    }
    return
      "\(usd("charged_micros")) used · \(usd("held_micros")) held · \(usd("cap_micros")) cap"
      + (manager ? "" : " · Codex separate")
  }
}

extension Companion {
  private func send() {
    guard pill.send.isEnabled else { return }
    if mic.phase == .recording {
      guard voiceTargetMatches, pill.draft.stringValue.isEmpty else { return }
      mic.finish(sendToManager: true)
      return
    }
    if pill.delivery == "manager" {
      messageManager()
      return
    }
    guard let client = runtime, pending == nil, mic.phase == .idle,
      let thread = binding["thread"] as? String, let session = binding["host_session"] as? String,
      let epoch = current["epoch"] as? String
    else { return }
    let text = pill.draft.stringValue
    let route = pill.delivery
    let expected = route == "turn/steer" ? pill.turn.stringValue : nil
    guard !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty, !text.utf8.contains(0),
      text.utf8.count <= 4096, expected != ""
    else {
      pill.setStatus("Invalid message or active turn")
      return
    }
    let candidate = DraftAttempt(
      text: text, thread: thread, epoch: epoch, route: route, expected: expected)
    if attempt?.fingerprint != candidate.fingerprint { attempt = candidate }
    guard let operation = attempt?.operation else { return }
    pending = operation
    pill.setStatus("Pending · \(route)")
    updateControls()
    Task {
      defer {
        pending = nil
        updateControls()
      }
      let identity = ThreadIdentity(
        id: thread, session: session, workspace: client.destination.workspace)
      var codex: Codex?
      defer { codex?.close() }
      var claimed = false
      do {
        if route != "inbox" {
          guard let port = client.destination.port else { throw Refusal("host_not_configured") }
          let connection = try Codex(port: port)
          codex = connection
          try await connection.verify(identity, expectedTurn: expected)
        }
        guard runtime === client, current["epoch"] as? String == epoch else {
          throw Refusal("session_changed")
        }
        var args: Object = [
          "thread": thread, "epoch": epoch, "text": text,
          "operation": operation, "route": route,
        ]
        if let expected { args["expected_turn"] = expected }
        let receipt = try await client.request("submit", args)
        let id = try string(receipt, "id")
        if let codex {
          if receipt["dispatch"] as? Bool == true {
            claimed = true
            let turn = try await codex.submit(identity, text: text, expectedTurn: expected, id: id)
            let outcome: Object = ["id": id, "thread": thread, "turn": turn, "epoch": epoch]
            confirmation = (client.destination, outcome)
            let result = try await client.request("submitted", outcome)
            guard result["status"] as? String == "accepted" else {
              throw Refusal("turn_unconfirmed")
            }
            confirmation = nil
            pill.setStatus("Sent to Codex")
          } else if receipt["status"] as? String == "accepted" {
            pill.setStatus("Sent to Codex")
          } else {
            throw Refusal("submission_unconfirmed")
          }
        } else {
          switch receipt["status"] as? String {
          case "queued": pill.setStatus("Queued · next Codex inbox read")
          case "acknowledged": pill.setStatus("Received · Codex inbox")
          default: throw Refusal("not_queued")
          }
        }
        attempt = nil
        pill.draft.stringValue = ""
        pill.turn.stringValue = ""
        draftSent(text, in: client.destination)
        hide()
      } catch {
        pill.setStatus(claimed ? "Unconfirmed · no automatic retry" : error.localizedDescription)
      }
    }
  }

  @objc private func stop() {
    guard let client = runtime, let epoch = current["epoch"] as? String,
      let jobs = current["activity"] as? [Object],
      let job = jobs.first(where: {
        $0["role"] as? String == "advisor"
          && ["running", "awaiting_approval"].contains($0["phase"] as? String ?? "")
      }),
      let turn = job["turn"] as? String
    else {
      Setup.warn("No active review")
      return
    }
    guard Setup.confirmStop(turn) else { return }
    Task {
      do { _ = try await client.request("stop", ["turn": turn, "epoch": epoch]) } catch {
        Setup.warn("Stop unconfirmed", detail: error.localizedDescription)
      }
    }
  }

  @objc private func readiness() {
    guard let client = runtime else { return }
    let expectedEpoch = desktop?.usageAccountEpoch
    Task {
      do {
        let value = try await client.request("keys")
        guard runtime === client,
              expectedEpoch == nil || desktop?.usageAccountEpoch == expectedEpoch
        else { return }
        let route = value[direct ? "manager" : "advisor"] as? Object ?? [:]
        let role = direct ? "Manager" : "Advisor"
        let plugin = value["hillclimb"] as? Object ?? [:]
        let host = value["codex"] as? Object ?? [:]
        var details = [
          "Account · " + AccessWords.word(value["identity"]),
          "Usage · " + AccessWords.word(value["usage"]),
          "\(role) · " + AccessWords.word(route["access"]),
          Self.cost(route["budget"] as? Object, manager: direct),
          (["Codex · " + AccessWords.word(host["status"])] + [CodexTurns(current)?.standing].compactMap { $0 }).joined(separator: "\n"),
          "Hillclimb · " + (plugin["parent"] as? String == "missing" ? "Unavailable" : "Asks first"),
          self.mic.availability,
        ]
        if let allowance = value["included"] as? Object {
          details.append("Included · " + ((allowance["remaining_usd"] as? String).map { "$\($0) left" } ?? "Not reported"))
        }
        Setup.warn("Access and usage", detail: details.joined(separator: "\n"))
      } catch { Setup.warn("Unavailable", detail: error.localizedDescription) }
    }
  }

  @objc private func installCLI() {
    guard let source = CliBootstrap.installSource() else {
      cliState = CliBootstrap.status()
      rebuildMenu()
      Setup.warn("CLI missing")
      return
    }
    do {
      let outcome = try CliBootstrap.installCLI(sourcePath: source.path)
      cliState = CliBootstrap.status()
      rebuildMenu()
      Setup.warn("CLI installed", detail: outcome.destination)
    } catch {
      Setup.warn("CLI install failed", detail: error.localizedDescription)
    }
  }

  @objc private func openAppUpdate() {
    guard case .updateAvailable(_, let urlString) = updateState,
      let url = URL(string: urlString), url.scheme == "https"
    else { return }
    NSWorkspace.shared.open(url)
  }

  @objc private func preferences() {
    guard mic.phase == .idle, !contextOpen, pending == nil, NSApp.modalWindow == nil else { return }
    let client = runtime
    let snapshots = desktop?.authCoordinator.snapshots ?? standaloneAuth.snapshots
    cliState = CliBootstrap.status()
    let settings = Settings(
      shortcut: selectedShortcut, availability: mic.availability,
      preferences: current["preferences"] as? Object, draft: pill.draft.stringValue,
      authSnapshots: snapshots, cliState: cliState, updateState: updateState)
    guard let change = settings.run() else { return }
    if change.openPlugins {
      openPlugins()
      return
    }
    if change.installCLI {
      installCLI()
      return
    }
    if let updateURL = change.openUpdateURL, let url = URL(string: updateURL), url.scheme == "https" {
      NSWorkspace.shared.open(url)
      return
    }
    if let accountAction = change.accountAction {
      handleSettingsAccountAction(accountAction)
      return
    }
    if let shortcut = change.shortcut { installShortcut(shortcut) }
    if let remember = change.remember,
      remember == UserDefaults.standard.bool(forKey: "noHistory")
    {
      forgetConnections()
    }
    guard let args = change.review, let client, runtime === client else { return }
    Task {
      do {
        _ = try await client.request("preference", args)
        if runtime === client { await refresh(client) }
      } catch {
        Setup.warn("Review settings unchanged", detail: error.localizedDescription)
      }
    }
  }

  @objc private func review() {
    guard let client = runtime else { return }
    Task {
      do { try await openPanel(client, question: nil) } catch {
        Setup.warn("Comparison unavailable", detail: error.localizedDescription)
      }
    }
  }

  @objc private func chooseQuestion() {
    guard let client = runtime, let all = current["questions"] as? [Object] else { return }
    let rows = all.filter { ["waiting", "deferred"].contains($0["status"] as? String ?? "") }
    guard !rows.isEmpty else {
      Setup.warn("No pending decisions")
      return
    }
    let menu = NSPopUpButton(frame: NSRect(x: 0, y: 0, width: 360, height: 30), pullsDown: false)
    menu.addItems(
      withTitles: rows.enumerated().map {
        let state = $0.element["blocked"] as? Bool == true ? "Blocked" : "Can continue"
        let task = $0.element["task"] as? String ?? ""
        return "\($0.offset + 1) · \(state) · \(task) · \($0.element["prompt"] as? String ?? "")"
      })
    let dialog = Dialog()
    dialog.messageText = "Pending decisions"
    dialog.accessoryView = menu
    dialog.addButton(withTitle: "Open")
    dialog.addButton(withTitle: "Cancel")
    guard dialog.runModal() == .alertFirstButtonReturn,
      rows.indices.contains(menu.indexOfSelectedItem),
      let id = rows[menu.indexOfSelectedItem]["id"] as? String
    else { return }
    Task {
      do { try await openPanel(client, question: id) } catch {
        Setup.warn("Question unavailable", detail: error.localizedDescription)
      }
    }
  }

  private func openPanel(
    _ client: Runtime, question: String?, selection: String? = nil, automatic: Bool = false
  )
    async throws
  {
    guard runtime === client, let epoch = current["epoch"] as? String else {
      throw Refusal("detached")
    }
    let name =
      question.map { "ask-" + String($0.prefix(16)) } ?? ("compare-" + String(epoch.prefix(10)))
    if automatic && (hidden || hiddenPanels.contains(name)) { return }
    var args: Object = [
      "action": "open", "target": "floating", "block": name, "epoch": epoch,
      "panel": question == nil ? "comparison" : "question",
    ]
    if let question { args["question"] = question }
    if let selection { args["selection"] = selection }
    _ = try await client.request("panels", args)
    guard runtime === client, !automatic else { return }
    hiddenPanels.remove(name)
    hidden = false
    rebuildMenu()
  }
}

extension Companion {
  // Hiding is local and reversible, even if the owner is busy or a frame changed.
  // Withdraw the visibility receipt only. Never dismiss the underlying block.
  private func hidePanel(_ name: String, client: Runtime) {
    guard runtime === client, let panel = floating.removeValue(forKey: name) else { return }
    hiddenPanels.insert(name)
    let previous = observations.removeValue(forKey: name)?.0
    let displayed = panel.frame
    panel.hide()
    rebuildMenu()
    let frames = Set([previous, displayed].compactMap { $0 })
    Task {
      for frame in frames {
        _ = try? await client.request("detach", ["block": name, "frame": frame])
      }
    }
  }

  @objc private func restorePanels() {
    hiddenPanels.removeAll()
    hidden = false
    rebuildMenu()
    if let client = runtime { Task { await refresh(client) } }
  }

  private func retirePanels() {
    for panel in floating.values { panel.hide() }
    floating.removeAll()
    observations.removeAll()
  }

  @objc private func togglePanels() {
    if hidden {
      restorePanels()
      return
    }
    hidden = true
    if let client = runtime {
      for name in Array(floating.keys) { hidePanel(name, client: client) }
    }
    retirePanels()
    rebuildMenu()
  }

  @objc private func screensChanged() {
    if pill.window.isVisible { pill.fitToScreen() }
    _ = pill.dictationGuard.handleDisplayChange(phase: mic.phase)
    monitor.place()
    pill.panelMux.placeVisible(beside: pill.panelMux.home(pill: pill.window))
    // Keep the previous frame until we can re-attest it or explicitly detach it.
    observations = observations.mapValues { ($0.0, .distantPast) }
    if let client = runtime { Task { await refresh(client) } }
  }

  private func mirror(_ reports: [Object], client: Runtime) async {
    let names = Set(reports.compactMap { $0["block"] as? String })
    if !hiddenPanels.isSubset(of: names) {
      hiddenPanels.formIntersection(names)
      rebuildMenu()
    }
    for name in Set(floating.keys).subtracting(names) {
      floating.removeValue(forKey: name)?.hide()
      observations[name] = nil
    }
    for (index, report) in reports.enumerated() {
      guard runtime === client, !hidden else { return }
      guard let name = report["block"] as? String, let hash = report["frame"] as? String else {
        continue
      }
      guard !hiddenPanels.contains(name) else { continue }
      let window = floating[name] ?? Floating(name)
      floating[name] = window
      window.onHide = { [weak self, weak client] in
        guard let self, let client else { return }
        self.hidePanel(name, client: client)
      }
      window.invoke = { [weak self, weak client] action, fields in
        guard let self, let client, self.runtime === client else { return }
        self.act(client, report, action: action, fields: fields)
      }
      if let proof = window.show(report, ordinal: index) {
        let prior = observations[name]
        if prior?.0 == hash && Date().timeIntervalSince(prior?.1 ?? .distantPast) < 9 { continue }
        if (try? await client.request("present", proof)) != nil,
          runtime === client, floating[name] === window, !hidden, !hiddenPanels.contains(name)
        {
          observations[name] = (hash, Date())
        }
      } else if let prior = observations.removeValue(forKey: name) {
        _ = try? await client.request("detach", ["block": name, "frame": prior.0])
      }
    }
  }

  private func act(_ client: Runtime, _ report: Object, action: String, fields: Object) {
    guard let name = report["block"] as? String, let frame = report["frame"] as? String,
      let epoch = report["epoch"] as? String, floating[name]?.frame == frame
    else { return }
    let logical = report["logical"] as? String ?? name
    guard changing.insert(logical).inserted else { return }
    Task {
      defer { changing.remove(logical) }
      do {
        if action == "answer" || action == "defer" {
          guard let question = report["question"] as? Object, let id = question["id"] as? String
          else { throw Refusal("question_unavailable") }
          var args: Object = ["question": id, "epoch": epoch]
          if action == "answer" {
            args["operation"] = "panel-" + id
            args["choice"] = try string(fields, "choice")
          } else {
            let deadline = question["deadline"] as? Int ?? 0
            args["until"] = min(deadline - 1, Int(Date().timeIntervalSince1970) + 300)
          }
          _ = try await client.request(action, args)
        } else {
          var args: Object = ["action": action, "block": name, "frame": frame, "epoch": epoch]
          args.merge(fields) { original, _ in original }
          let value = try await client.request("panels", args)
          if action == "open_evidence", runtime === client, floating[name]?.frame == frame {
            showEvidence(value, report: report, client: client)
          } else if action == SearchResult.Act.openFile.rawValue, runtime === client {
            floating[name]?.open(value)
          } else if action == "retest" || action == SearchResult.Act.add.rawValue, runtime === client {
            // Fills the message box and sends nothing, like Enter on the card in the terminal.
            if case .refused(let refusal) = addPanelDraft(try string(value, "text")) {
              floating[name]?.notify(refusal.cause)
            }
          }
        }
        await refresh(client)
      } catch {
        floating[name]?.notify(error.localizedDescription)
      }
    }
  }

  private func showEvidence(_ value: Object, report: Object, client: Runtime) {
    guard let ref = value["ref"] as? Object else { return }
    let dialog = Dialog()
    dialog.messageText = "Evidence · \(ref["item"] as? String ?? "")"
    var rows = [ref["producer"] as? String ?? "", ref["revision"] as? String ?? ""]
    if let comparison = value["comparison"] as? Object {
      let cases = comparison["rows"] as? [Object] ?? []
      for item in cases
      where item["id"] as? String == report["case"] as? String
        || item["protected"] as? Bool == true
      {
        let seed = item["seed"] as? Int ?? 0
        let before = item["before"] as? NSNumber
        let after = item["after"] as? NSNumber
        rows.append("#\(seed) · \(before?.stringValue ?? "Not scored") → \(after?.stringValue ?? "Not scored")")
      }
      rows.append("Decision · \(humanLabel(comparison["decision"] as? String ?? "retest"))")
    } else {
      rows.append(ref["citation"] as? String ?? "")
    }
    dialog.informativeText = rows.prefix(14).joined(separator: "\n")
    dialog.addButton(withTitle: "Close")
    let options = (report["actions"] as? [String] ?? []).contains("decide")
    if !options {
      dialog.runModal()
      return
    }
    let reason = NSTextField(frame: NSRect(x: 0, y: 0, width: 340, height: 26))
    reason.placeholderString = "Decision reason"
    reason.setAccessibilityLabel("Decision reason")
    dialog.accessoryView = reason
    for text in ["Reject", "Retest", "Keep"] { dialog.addButton(withTitle: text) }
    let index =
      dialog.runModal().rawValue - NSApplication.ModalResponse.alertFirstButtonReturn.rawValue - 1
    guard (0..<3).contains(index) else { return }
    let choice = ["reject", "retest", "keep"][index]
    Task {
      do {
        _ = try await client.request(
          "decide", ["ref": ref, "action": choice, "reason": reason.stringValue])
      } catch { Setup.warn("Decision refused", detail: error.localizedDescription) }
    }
  }
}
extension Companion {
  @objc private func forgetConnections() {
    guard Setup.historyEditable else { return }
    let disabled = UserDefaults.standard.bool(forKey: "noHistory")
    if !disabled {
      Setup.pinned = []
      UserDefaults.standard.removeObject(forKey: "threadLabels")
      UserDefaults.standard.removeObject(forKey: "threadTitles")
      pill.forgetParkedDrafts()
      sessionCache.clear()
      desktop?.forgetHistory()
      UserDefaults.standard.removeObject(forKey: "connections")
      visits.removeAll()
      sessionNames.removeAll()
    }
    UserDefaults.standard.set(!disabled, forKey: "noHistory")
    draftKeeper.save()
    syncWorkspace()
    rebuildMenu()
  }


}

extension Companion {
  private var managesAgents: Bool {
    direct && binding["status"] as? String == "active"
      && binding["actor"] as? String == "manager"
      && ((binding["budget"] as? Object)?["cap_micros"] as? Int ?? 0) > 0
  }

  private var teamRevision: String { binding["team_revision"] as? String ?? "empty" }
  private var teamActivity: String { binding["team_activity"] as? String ?? "empty" }

  private func showWorker(_ worker: ManagerWorker) {
    pill.present(worker.card, key: worker.key, update: true)
  }

  private var watching: Bool { monitor.shown && workers.contains(where: \.running) }
  private var monitorTitle: String { monitor.shown ? "Hide sessions" : "Show sessions" }

  @objc private func toggleSessions() {
    if monitor.shown {
      monitor.hide()
    } else if managesAgents {
      if !pill.window.isVisible { reveal() }
      showRoster()
    }
  }

  @objc private func followPill() {
    monitor.place()
    pill.panelMux.placeVisible(beside: pill.panelMux.home(pill: pill.window))
  }

  private func showRoster(focus: Int? = nil) {
    guard managesAgents else { return }
    if pill.activeCardKey?.hasPrefix("worker-") == true { pill.dismissCard(reset: true) }
    monitor.show(beside: pill.window, entries: workers, busy: pill.busy, focus: focus)
    workerRevision = nil
    rebuildMenu()
    if let client = runtime, pending == nil {
      Task { [weak self] in await self?.refresh(client) }
    }
  }

  private func watchAction(_ number: Int, _ action: String) {
    guard managesAgents, pending == nil, mic.phase == .idle, !contextOpen else { return }
    if number == 0, action == "Conversation" { history(); return }
    guard let worker = workers.first(where: { $0.number == number }) else { return }
    if action == "Message" { reveal() }
    apply(action, to: worker)
  }

  /// A worker's completion updates only its visible card. It cannot reopen a
  /// collapsed card, take focus, replace a newer answer or select another run.
  private func refreshWorkers(_ client: Runtime) async throws {
    monitor.update(workers, busy: pill.busy)
    guard managesAgents, let epoch = current["epoch"] as? String,
      workerRevision != teamActivity || watching, mic.phase == .idle, pending == nil
    else { return }
    let version = teamActivity
    let visible = monitor.shown
    let response = try await client.request("manager-agents", ["epoch": epoch, "observing": visible])
    guard runtime === client, current["epoch"] as? String == epoch,
      response["activity"] as? String == version, pending == nil, mic.phase == .idle,
      visible == monitor.shown
    else { return }
    try updateWorkers(response)
    monitor.update(workers, busy: pill.busy)
    if let key = pill.activeCardKey, key.hasPrefix("worker-") {
      if let worker = workers.first(where: { $0.key == key }) {
        showWorker(worker)
      } else {
        pill.dismissCard(reset: true)
      }
    }
  }

  private func updateWorkers(_ response: Object) throws {
    guard let rows = response["workers"] as? [Object], rows.count <= 8 else {
      throw Refusal("manager_roster_invalid")
    }
    workers = try rows.map(ManagerWorker.init)
    workerRevision = try string(response, "activity")
    syncWorkspace()
  }

  private func showOrder(_ result: Object, kind: String) throws {
    if kind != "agents", kind != "hide_sessions" { managerOffer = nil }
    workerRevision = nil
    switch kind {
    case "agents":
      try updateWorkers(result)
      showRoster(focus: result["focus"] as? Int)
    case "hide_sessions":
      monitor.hide()
      if pill.activeCardKey?.hasPrefix("worker-") == true { pill.dismissCard(reset: true) }
    case "worker":
      guard let entry = result["worker"] as? Object else { throw Refusal("invalid_receipt") }
      let worker = try ManagerWorker(entry)
      workers.removeAll { $0.number == worker.number }
      workers.append(worker)
      workers.sort { $0.number < $1.number }
      if monitor.shown {
        monitor.update(workers, busy: false)
        if ["result", "status"].contains(result["action"] as? String ?? "") {
          monitor.select(worker.number)
        }
        pill.dismissCard()
      } else { showWorker(worker) }
    case "stopped":
      guard let number = result["number"] as? Int, let role = result["role"] as? String,
        ["advisor", "visualizer"].contains(role) else { throw Refusal("invalid_receipt") }
      workers.removeAll { $0.number == number }
      monitor.update(workers, busy: false)
      pill.present(.init(heading: "Manager", text: "\(role.capitalized) \(number) stopped."))
    default: throw Refusal("invalid_receipt")
    }
  }

  private func agentMenu(_ menu: NSMenu) {
    guard managesAgents else { return }
    let submenu = NSMenu(title: "Agents")
    submenu.addItem(withTitle: "All agents", action: #selector(agentAction), keyEquivalent: "")
      .target = self
    if workers.count < 8 {
      for role in ["Advisor", "Visualizer"] {
        let create = submenu.addItem(
          withTitle: "New " + role + "…", action: #selector(agentAction), keyEquivalent: "")
        create.target = self
        create.representedObject = role
      }
    }
    if !workers.isEmpty { submenu.addItem(.separator()) }
    for worker in workers {
      let actions = NSMenu(title: worker.name)
      var labels = ["Watch", "Show result", "Message", worker.state == "paused" ? "Resume" : "Pause", "Stop"]
      if ["paused", "working", "queued"].contains(worker.state) { labels.removeAll { $0 == "Message" } }
      for label in labels {
        let row = actions.addItem(withTitle: label, action: #selector(agentAction), keyEquivalent: "")
        row.target = self
        row.representedObject = worker.number
      }
      let entry = submenu.addItem(withTitle: worker.summary, action: nil, keyEquivalent: "")
      entry.submenu = actions
    }
    let item = menu.addItem(withTitle: "Agents", action: nil, keyEquivalent: "")
    item.submenu = submenu
  }

  private func beginAssignment(_ text: String) {
    guard pill.draft.stringValue.isEmpty else { pill.setStatus("Draft still open"); return }
    pill.selectDestination("manager")
    pill.draftSource = "assignment"
    pill.draft.stringValue = text
    pill.updateSend()
    pill.focusDraft()
  }

  @objc private func agentAction(_ sender: NSMenuItem) {
    guard managesAgents, pending == nil, mic.phase == .idle else { return }
    if let role = sender.representedObject as? String, ["Advisor", "Visualizer"].contains(role) {
      beginAssignment("Start " + (role == "Advisor" ? "an " : "a ") + role + " session to ")
      return
    }
    guard let number = sender.representedObject as? Int else { showRoster(); return }
    guard let worker = workers.first(where: { $0.number == number }) else { return }
    if sender.title == "Watch" { showRoster(focus: number); return }
    if sender.title == "Show result" { showWorker(worker); return }
    apply(sender.title, to: worker)
  }

  private func apply(_ action: String, to worker: ManagerWorker) {
    let number = worker.number
    guard pill.draft.stringValue.isEmpty else {
      pill.setStatus("Draft still open")
      return
    }
    switch action {
    case "Message":
      beginAssignment("Tell agent \(number) to ")
    case "Pause", "Resume", "Stop":
      pill.selectDestination("manager")
      pill.draft.stringValue = "\(action) agent \(number)"
      pill.updateSend()
      messageManager()
    default: break
    }
  }
}

extension Companion {
  private var direct: Bool { binding["host"] as? String == "manager" }
  private var nativeSession: Bool {
    runtime?.destination.run.hasPrefix("code-") == true && binding["status"] as? String == "unbound"
  }
  private var routes: [Destination] {
    var seen = [Destination]()
    for destination in [runtime?.destination].compactMap({ $0 }) + visits + Setup.saved {
      if !seen.contains(destination) { seen.append(destination) }
    }
    let recent = Array(seen.prefix(60))
    return recent + Setup.pinned.filter { !recent.contains($0) }
  }

  private func isBlankPrivateThread(_ route: Destination) -> Bool {
    if isDualLaunchRoute(route) { return false }
    guard route.run.hasPrefix("code-") else { return false }
    let folder = URL(fileURLWithPath: route.workspace).lastPathComponent
    guard folder == route.run else { return false }
    if sessionNames[route] != nil { return false }
    if Setup.allowsPins {
      let key = route.workspace + "\n" + route.run
      if UserDefaults.standard.dictionary(forKey: "threadLabels")?[key] as? String != nil { return false }
      if UserDefaults.standard.dictionary(forKey: "threadTitles")?[key] as? String != nil { return false }
    }
    return true
  }

  private var visibleRoutes: [Destination] {
    let pinned = Set(Setup.pinned)
    return routes.filter { route in
      !isBlankPrivateThread(route) || route == runtime?.destination || pinned.contains(route)
    }
  }

  private func threadTitle(_ text: String) -> String {
    let line = text.split(whereSeparator: \.isNewline).first.map(String.init) ?? text
    let first = line.range(of: #"[.?!](?:\s|$)"#, options: .regularExpression).map {
      String(line[...$0.lowerBound])
    } ?? line
    let title = first.count >= 12 ? first : line
    if title.count <= 58 { return title }
    let short = title.prefix(56)
    return String(short.lastIndex(of: " ").map { short[..<$0] } ?? short) + "…"
  }

  private func isDualLaunchRoute(_ route: Destination) -> Bool {
    guard !Setup.historyEditable else { return false }
    let attached = Setup.saved
    return attached.count == 2 && attached.contains(route)
  }

  private func sessionLabel(_ route: Destination) -> String {
    if isDualLaunchRoute(route) {
      let folder = URL(fileURLWithPath: route.workspace).lastPathComponent
      let duplicate = Setup.saved.contains {
        $0 != route && URL(fileURLWithPath: $0.workspace).lastPathComponent == folder
      }
      return duplicate ? folder + " · " + route.run : folder
    }
    if Setup.allowsPins, let label = UserDefaults.standard.dictionary(forKey: "threadLabels")?[route.workspace + "\n" + route.run] as? String {
      return label
    }
    let folder = URL(fileURLWithPath: route.workspace).lastPathComponent
    if route.run.hasPrefix("code-") {
      if let name = sessionNames[route] { return name }
      if Setup.allowsPins, let saved = UserDefaults.standard.dictionary(forKey: "threadTitles")?[route.workspace + "\n" + route.run] as? String {
        return saved
      }
      // A thread is named by its first message; until then it is a new thread.
      return "New thread"
    }
    guard route.run.hasPrefix("mgr-") else { return folder + "  ·  " + route.run }
    if route.run.hasPrefix("mgr-"), folder.hasPrefix("code-"), sessionNames[route] == nil {
      guard Setup.allowsPins else { return "Manager" }
      let parent = UserDefaults.standard.dictionary(forKey: "threadTitles")?[route.workspace + "\n" + folder] as? String
      return parent.map { "Manager · " + $0 } ?? "Manager"
    }
    let name = sessionNames[route] ?? "Manager"
    let duplicate = sessionNames.values.filter { $0 == name }.count > 1
    let suffix = duplicate || sessionNames[route] == nil ? "  " + route.run.suffix(5) : ""
    return String(name.prefix(42)) + suffix + "  ·  " + folder
  }

  /// The project of a thread. Other sessions have it in their name, and a private thread has none.
  private func managerProject(_ route: Destination) -> String {
    let folder = URL(fileURLWithPath: route.workspace).lastPathComponent
    return route.run.hasPrefix("code-") && folder != route.run && !isDualLaunchRoute(route) ? folder : ""
  }

  private func managerDraftOwnerLabel(_ route: Destination) -> String {
    let label = sessionLabel(route)
    let matching = routes.filter { $0 != route && sessionLabel($0) == label }
    if matching.isEmpty { return label }
    if !matching.contains(where: { $0.run == route.run }) { return label + " · " + route.run }
    return label + " · " + route.run + " · " + route.workspace
  }

  @objc private func hideAllPanels() {
    if !floating.isEmpty { togglePanels() }
    if !pill.panelMux.visiblePanelIds.isEmpty { pill.hideAllVisualPanels() }
  }

  private func showSessions() {
    guard pending == nil, mic.phase == .idle, !contextOpen, NSApp.modalWindow == nil else { return }
    let menu = NSMenu()
    menu.addItem(withTitle: "Open Synth Code", action: #selector(showWorkspace), keyEquivalent: "0")
      .target = self
    menu.addItem(.separator())
    menu.addItem(.sectionHeader(title: "Send to"))
    pill.addDestinations(to: menu)
    menu.addItem(.separator())
    let sessionName: String
    if let client = runtime {
      let name = sessionLabel(client.destination)
      sessionName = name.isEmpty ? pill.title.stringValue : name
    } else {
      sessionName = "None"
    }
    menu.addItem(.sectionHeader(title: "Session · " + sessionName))
    let count = (current["waiting"] as? Int ?? 0) + (current["deferred"] as? Int ?? 0)
    if count > 0 {
      let label = count == 1 ? "1 pending decision" : "\(count) pending decisions"
      menu.addItem(withTitle: label, action: #selector(chooseQuestion), keyEquivalent: "").target =
        self
    }
    if runtime != nil || !managerConversation.history.isEmpty {
      let historyTitle = (direct || nativeSession || runtime == nil) ? "Recent replies" : "Session status"
      menu.addItem(withTitle: historyTitle, action: #selector(history), keyEquivalent: "").target =
        self
    }
    if managesAgents {
      menu.addItem(withTitle: monitorTitle, action: #selector(toggleSessions), keyEquivalent: "")
        .target = self
    }
    agentMenu(menu)
    menu.addItem(withTitle: "Sessions", action: nil, keyEquivalent: "").submenu = sessionsMenu()
    menu.addItem(withTitle: "Usage", action: #selector(showBalance), keyEquivalent: "").target =
      self
    if hidden || !hiddenPanels.isEmpty {
      menu.addItem(
        withTitle: "Show hidden panels", action: #selector(restorePanels), keyEquivalent: ""
      )
      .target = self
    }
    if !floating.isEmpty {
      menu.addItem(
        withTitle: "Hide all panels", action: #selector(hideAllPanels), keyEquivalent: ""
      ).target = self
    } else {
      pill.addVisualPanelActions(to: menu)
    }
    menu.addItem(.separator())
    menu.addItem(withTitle: "Settings…", action: #selector(preferences), keyEquivalent: ",")
      .target = self
    menu.addItem(withTitle: "Hide Pill", action: #selector(hide), keyEquivalent: "").target = self
    menu.popUp(positioning: nil, at: NSPoint(x: 0, y: pill.attach.bounds.maxY), in: pill.attach)
  }

  @objc private func pauseManager() {
    changeAccess(binding["status"] as? String == "paused" ? "enable" : "disable")
  }

  @objc private func revokeManager() {
    let dialog = Dialog()
    dialog.messageText = "Disconnect Manager?"
    dialog.informativeText = "Session access ends permanently. Existing receipts stay on this Mac."
    dialog.addButton(withTitle: "Cancel")
    dialog.addButton(withTitle: "Disconnect")
    guard dialog.runModal() == .alertSecondButtonReturn else { return }
    changeAccess("disconnect")
  }

  private func changeAccess(_ action: String) {
    guard let client = runtime, direct, pending == nil, mic.phase == .idle,
      let generation = binding["generation"] as? String
    else { return }
    pending = UUID().uuidString
    updateControls()
    Task {
      defer {
        pending = nil
        updateControls()
      }
      do {
        let result = try await client.request(
          "manager-access", ["action": action, "generation": generation])
        guard runtime === client else { return }
        if action == "disconnect" {
          visits.removeAll { $0 == client.destination }
          sessionNames.removeValue(forKey: client.destination)
          sessionCache.remove(for: client.destination)
          pill.forgetParkedDraft(for: client.destination)
          if pendingReceipt?.destination == client.destination { pendingReceipt = nil }
          if Setup.historyEditable {
            Setup.pinned = Setup.pinned.filter { $0 != client.destination }
            Setup.saved = Setup.saved.filter { $0 != client.destination }
          }
          pending = nil
          // A late disconnect receipt cannot recall a hidden pill or take focus.
          let wasVisible = pill.window.isVisible
          releaseConnection()
          if wasVisible { pill.window.presentUpdate() }
          pill.setStatus(
            result["status"] as? String == "revoked"
              ? "Manager disconnected" : "Disconnected locally · revocation pending")
        } else {
          await refresh(client)
        }
      } catch { pill.setStatus(error.localizedDescription) }
    }
  }

  /// The sessions a person can open or start: a submenu of the pill's menu, and the offer beside a draft that has none.
  private func sessionsMenu() -> NSMenu {
    let sessions = NSMenu(title: "Sessions")
    sessions.addItem(
      withTitle: "New local session", action: #selector(newSession),
      keyEquivalent: ""
    ).target = self
    sessions.addItem(
      withTitle: "New metered session…", action: #selector(modelSession), keyEquivalent: ""
    ).target = self
    sessions.addItem(withTitle: "Attach project…", action: #selector(openProject), keyEquivalent: "")
      .target =
      self
    let shownRoutes = visibleRoutes
    if !shownRoutes.isEmpty { sessions.addItem(.separator()) }
    for destination in shownRoutes {
      let entry = sessions.addItem(
        withTitle: sessionLabel(destination),
        action: #selector(chooseProject(_:)), keyEquivalent: "")
      entry.target = self
      entry.state = destination == runtime?.destination ? .on : .off
      entry.representedObject = destination
      entry.toolTip = destination.run
    }
    if direct {
      sessions.addItem(.separator())
      let label = binding["status"] as? String == "paused" ? "Resume Manager" : "Pause Manager"
      sessions.addItem(withTitle: label, action: #selector(pauseManager), keyEquivalent: "")
        .target =
        self
      sessions.addItem(
        withTitle: "Disconnect Manager…", action: #selector(revokeManager),
        keyEquivalent: ""
      ).target = self
    }
    return sessions
  }

  @objc private func newSession() {
    reveal()
    guard pill.delivery == "manager" || pill.draft.stringValue.isEmpty else {
      pill.setStatus("Codex draft still open")
      return
    }
    let text = pill.draft.stringValue
    messageManager(proposal: text.isEmpty ? "New session" : text)
  }

  @objc private func modelSession() {
    reveal()
    guard pill.delivery == "manager" || pill.draft.stringValue.isEmpty else {
      pill.setStatus("Codex draft still open")
      return
    }
    messageManager(proposal: pill.draft.stringValue, metered: true)
  }

  private func messageManager(proposal: String? = nil, metered: Bool = false, approved: ManagerOffer? = nil) {
    guard pending == nil, mic.phase == .idle, !contextOpen, NSApp.modalWindow == nil else { return }
    if runtime == nil, proposal == nil, pill.acknowledgeCheckIn() {
      managerAttempt = nil
      return
    }
    let text = proposal ?? pill.draft.stringValue
    let client = runtime
    let epoch = current["epoch"] as? String
    let isNative = proposal == nil && nativeSession
    let resolvedNative = isNative ? nativeManagerTarget : nil
    if isNative {
      guard let target = resolvedNative else {
        pill.showManagerDraftRefusal("Manager connecting · Draft kept", expectedDraft: text)
        if let client { Task { await refresh(client) } }
        return
      }
      guard target.available else {
        pill.showManagerDraftRefusal(target.refusalMessage, expectedDraft: text)
        return
      }
    }
    let spoken = proposal == nil && ManagerOffer.accepts(text) && pill.activeCardKey == managerOffer?.key
    let confirmation = approved ?? (spoken ? managerOffer : nil)
    let submittedRevision = managesAgents ? teamRevision : nil
    let panelReference = pill.activeVisualPanelContext()?.reference
    let panelsAlong = isNative ? pill.panelsAlong : nil
    let mode = metered ? "metered" : proposal != nil ? "proposal" : (isNative ? "desktop-manager" : "manager")
    let attemptEpoch = isNative ? (epoch ?? "") : (binding["generation"] as? String ?? "")
    let candidate = DraftAttempt(
      text: text, thread: client?.destination.run ?? "manager-entry",
      epoch: attemptEpoch, route: mode, expected: resolvedNative?.revision)
    if managerAttempt?.fingerprint != candidate.fingerprint { managerAttempt = candidate }
    guard let operation = managerAttempt?.operation else { return }
    pending = operation
    pill.setStatus(Pill.standby)
    updateControls()
    Task {
      defer {
        pending = nil
        updateControls()
        if pill.window.isVisible, pill.window.isKeyWindow, mic.phase == .idle {
          pill.focusDraft()
        }
      }
      do {
        if isNative {
          guard let client, let epoch, let target = resolvedNative else {
            throw Refusal("manager_unavailable")
          }
          let nativeOp = operation.lowercased().replacingOccurrences(of: "-", with: "")
          let result: Object
          do {
            pill.busy = true
            defer { pill.busy = false }
            result = try await client.request("desktop-manager", NativeManagerMessage(
              epoch: epoch, operation: nativeOp, text: text, target: target.revision, panels: panelsAlong).wire)
          }
          guard runtime === client else { throw Refusal("session_changed") }
          guard result["seq"] is Int, result["operation"] as? String == nativeOp else {
            throw Refusal("delivery_unconfirmed")
          }
          if let returnedRevision = result["target_revision"] as? String,
            returnedRevision != target.revision
          {
            throw Refusal("manager_target_changed")
          }
          pill.draft.stringValue = ""
          draftSent(text, in: client.destination)
          managerAttempt = nil
          desktopCursor = nil
          nativeManagerActive = true
          pill.waitForManager()
          await refresh(client)
          return
        }
        let outcome: Object
        if proposal != nil {
          outcome = ["kind": "session", "goal": text]
        } else if client == nil {
          outcome = ManagerConversation.unpaired(text)
        } else {
          guard let client, let epoch else { throw Refusal("session_unavailable") }
          if confirmation == nil, direct, pill.metered, let attempt = managerAttempt,
            let generation = binding["generation"] as? String,
            let turn = attempt.managerTurn(generation: generation)
          {
            pendingReceipt = (client.destination, attempt, turn)
          }
          pill.busy = true
          defer { pill.busy = false }
          if let offer = confirmation {
            guard managesAgents, offer.epoch == epoch, offer.key == pill.activeCardKey else {
              throw Refusal("manager_proposal_changed")
            }
            outcome = try await client.request("manager-confirm", [
              "epoch": epoch, "turn": offer.turn, "team_revision": offer.revision,
            ])
          } else {
            var draft: Object = ["epoch": epoch, "operation": operation, "text": text]
            if let panelReference { draft["panel"] = panelReference }
            if let submittedRevision { draft["team_revision"] = submittedRevision }
            outcome = try await client.request("manager-send", draft)
          }
        }
        guard runtime === client else { throw Refusal("session_changed") }
        let kind = try string(outcome, "kind")
        if kind == "queued" {
          guard try ManagerModel.verified(outcome) == .inkling,
            try string(outcome, "turn") == pendingReceipt?.turn
          else {
            throw Refusal("invalid_receipt")
          }
        }
        if proposal == nil { pendingReceipt = nil }
        if kind == "session", proposal != nil {
          let goal = outcome["goal"] as? String ?? text
          guard
            let next = try await authorizeSession(
              parent: client, operation: operation, epoch: epoch, goal: goal,
              local: !metered)
          else { return }
          guard runtime === client else { throw Refusal("session_changed") }
          pill.draft.stringValue = ""
          managerAttempt = nil
          pending = nil
          connect(next)
          return
        }
        if kind == "unavailable" || kind == "on_device" {
          managerAttempt = nil
          pill.managerUnavailable(ManagerAbsence(reason: outcome["reason"] as? String, sessionOpen: client != nil))
          return
        } else if kind == "suggest" {
          offerSession(outcome["goal"] as? String ?? "")
        } else if kind == "reply" {
          let answer = try string(outcome, "reply")
          managerConversation.remember(text, answer)
          pill.present(.init(heading: "Session", text: answer))
        } else {
          guard let client else { throw Refusal("session_unavailable") }
          switch kind {
          case "worker", "agents", "stopped", "hide_sessions":
            guard managesAgents else { throw Refusal("manager_session_changed") }
            try showOrder(outcome, kind: kind)
          case "queued":
            managerOffer = nil
            pill.waitForManager()
          case "comparison", "question":
            guard let epoch, epoch == current["epoch"] as? String,
              outcome["epoch"] as? String == epoch
            else { throw Refusal("session_changed") }
            if kind == "question", let ids = outcome["questions"] as? [String] {
              if ids.count == 1 {
                try await openPanel(client, question: ids[0])
              } else {
                chooseQuestion()
              }
            } else if kind == "comparison" {
              try await openPanel(
                client, question: nil, selection: try string(outcome, "selection"))
            }
            pill.dismissCard()
          case "sessions":
            pending = nil
            pill.draft.stringValue = ""
            managerAttempt = nil
            showSessions()
            return
          case "budget": showBalance()
          case "summary": showSummary(outcome)
          default: throw Refusal("invalid_manager_reply")
          }
        }
        if proposal == nil {
          pill.draft.stringValue = ""
          if let client { draftSent(text, in: client.destination) }
        }
        managerAttempt = nil
        if let client { await refresh(client) }
      } catch {
        let code = (error as? Refusal)?.code
        if pendingReceipt != nil { conversationRevision = nil }
        let detail = [
          "manager_team_unavailable": "Agent controls unavailable",
          "manager_proposal_changed": "Proposal changed · Draft kept",
          "manager_worker_changed": "Agents changed · Draft kept",
          "manager_agent_missing": "No matching agent",
          "manager_agent_ambiguous": "Which agent?",
          "manager_same_agent": "Choose a different agent",
          "manager_result_missing": "No result yet · Draft kept",
          "manager_result_too_long": "Result too long · Draft kept",
          "manager_agent_busy": "Agent still working · Draft kept",
          "manager_agent_paused": "Agent paused · Draft kept",
          "manager_account_changed": "Account changed · Draft kept",
          "manager_free_required": "Free access required · Draft kept",
          "manager_agent_limit": "Agent limit reached",
          "manager_settlement_pending": "Waiting for Manager · Draft kept",
          "manager_unavailable": "Manager unavailable · Draft kept",
          "manager_provider_unavailable": "Manager provider unavailable · Draft kept",
          "manager_target_changed": "Manager target changed · Draft kept",
          "chatgpt_sign_in_required": "ChatGPT sign-in required · Draft kept",
          "delivery_unconfirmed": "Delivery unconfirmed · Draft kept",
          "manager_model_unverified": "Manager model unverified · Draft kept",
          "manager_panel_not_stored": "Panel not stored · Draft kept",
          "manager_cap_exhausted": "Session limit reached",
          "manager_reply_pending": "Manager is still working",
          "manager_session_changed": "Session changed · draft saved",
          "manager_position_changed": "Conversation updated · draft saved",
          "manager_session_inactive": "Session unavailable · draft saved",
          "manager_operation_conflict": "Message already received · checking history",
          "manager_profile_changed": "Manager profile changed",
          "incompatible_runtime": "Manager unavailable in this client",
          "adapter_disconnected": "Delivery unconfirmed · draft saved",
        ]
        let message = detail[code ?? ""] ?? error.localizedDescription
        if isNative, ["manager_unavailable", "manager_provider_unavailable",
                      "manager_model_unverified", "chatgpt_sign_in_required"].contains(code ?? "") {
          if runtime === client && current["epoch"] as? String == epoch {
            pill.showManagerDraftRefusal(message, expectedDraft: text)
          }
        } else {
          pill.setStatus(message)
        }
      }
    }
  }

  private func authorizeSession(
    parent: Runtime?, operation: String, epoch: String?, goal: String, local: Bool
  ) async throws -> Destination? {
    let client: Runtime
    if let parent {
      client = parent
    } else if let entry = try Setup.choose(manager: true) {
      client = Runtime(entry)
    } else {
      return nil
    }
    defer { if parent == nil { client.close() } }
    let source = client.destination
    let project = URL(fileURLWithPath: source.workspace).lastPathComponent
    let choice: SessionProposal.Choice
    if local {
      choice = .init(goal: goal, micros: 0)
    } else {
      guard let approval = await pill.meteredSession(project: project, brief: goal)
      else { return nil }
      choice = approval
    }
    var plan: Object = [
      "operation": operation, "goal": choice.goal,
      "cap_micros": choice.micros, "send": choice.micros > 0,
    ]
    if let epoch { plan["epoch"] = epoch }
    let preview = try await client.request("manager-preview", plan)
    let run = try string(preview, "run")
    guard preview["cap_micros"] as? Int == choice.micros, run.hasPrefix("mgr-"),
      preview["send"] as? Bool == (choice.micros > 0),
      choice.micros == 0 || preview["model"] as? String == ManagerModel.inkling.rawValue,
      runtime === parent, current["epoch"] as? String == epoch
    else {
      throw Refusal("manager_preview_changed")
    }
    let receipt = try await client.request(
      "manager-start",
      [
        "plan": plan, "confirmation": try string(preview, "confirmation"),
      ])
    guard receipt["run"] as? String == run, receipt["kind"] as? String == "started",
      receipt["delivery"] as? String == (choice.micros > 0 ? "queued" : "local")
    else { throw Refusal("manager_start_unconfirmed") }
    return Destination(
      workspace: source.workspace, state: source.state, run: run,
      executable: source.executable, digest: source.digest, port: nil)
  }

  @objc private func showBalance() {
    showWorkspace()
    desktop?.openAccountUsage()
  }

  private func showSummary(_ info: Object) {
    let running = info["running"] as? Int ?? 0
    let waiting = info["waiting"] as? Int ?? 0
    let deferred = info["deferred"] as? Int ?? 0
    let pending = waiting + deferred
    let selected = (current["selection"] as? Object)?["status"] as? String == "current"
    var lines = [String]()
    if pending > 0 {
      lines.append(
        pending == 1
          ? "One decision pending." : "\(pending) decisions pending.")
    }
    if running > 0 {
      lines.append(running == 1 ? "One agent is working." : "\(running) agents are working.")
    }
    if selected { lines.append("Comparison ready.") }
    if lines.isEmpty { lines.append("You’re all caught up.") }
    let action = pending > 0 ? "Open decision" : selected ? "Show comparison" : nil
    pill.present(
      .init(heading: "Session", text: lines.joined(separator: " "), accent: Ink.mint, open: action))
  }

  @objc private func history() {
    guard pending == nil, mic.phase == .idle else { return }
    if nativeSession {
      let cached = sessionCache.snapshot(for: runtime?.destination)
      let transcript = nativeManagerTranscript.isEmpty
        ? (cached?.nativeTranscript ?? []) : nativeManagerTranscript
      let modelLabel = nativeManagerTarget?.modelDisplayName ?? cached?.nativeModelLabel
      let modelID = nativeManagerTarget?.model ?? cached?.nativeModelID
      if let latestIndex = transcript.lastIndex(where: { $0.role == "agent" }) {
        let latest = transcript[latestIndex].text
        var previous: [(String, String)] = []
        for entry in transcript.prefix(latestIndex).reversed() where entry.role == "user" || entry.role == "agent" {
          let speaker = entry.role == "user" ? "You" : (modelLabel.map { "Manager · " + $0 } ?? "Manager")
          previous.append((speaker, entry.text))
          if previous.count >= 8 { break }
        }
        pill.present(
          .init(
            heading: "Manager", text: latest, previous: previous,
            modelLabel: modelLabel, modelID: modelID))
      } else {
        pill.present(
          .init(
            heading: "Manager", text: "No replies yet",
            modelLabel: modelLabel, modelID: modelID))
      }
      saveSessionSnapshot(for: runtime?.destination)
      return
    }
    if let last = managerConversation.history.first,
      !direct || (binding["budget"] as? Object)?["cap_micros"] as? Int == 0
    {
      pill.present(
        .init(
          heading: last.0, text: last.1, previous: Array(managerConversation.history.dropFirst())
        ))
      saveSessionSnapshot(for: runtime?.destination)
      return
    }
    guard let client = runtime else {
      pill.present(.init(heading: "Session", text: "No active session"))
      return
    }
    if !direct {
      var summary = current
      summary["running"] =
        (current["activity"] as? [Object] ?? []).filter {
          $0["phase"] as? String == "running"
        }.count
      showSummary(summary)
      return
    }
    Task {
      do { try await conversation(client, forced: true) } catch {
        pill.setStatus(error.localizedDescription)
      }
    }
  }

  private func conversation(_ client: Runtime, forced: Bool = false) async throws {
    guard direct, let epoch = current["epoch"] as? String,
      binding["status"] as? String == "active"
    else { return }
    let identity = epoch + "-" + String(current["cursor"] as? Int ?? -1)
    let recheck = pendingReceipt?.destination == client.destination && pending == nil
    if !forced && identity == conversationRevision && !recheck { return }
    let packet = try await client.request("manager-thread", ["epoch": epoch])
    guard runtime === client, current["epoch"] as? String == epoch,
      packet["epoch"] as? String == epoch, let rows = packet["items"] as? [Object]
    else { return }
    if let budget = packet["budget"] as? Object {
      var route = binding
      route["budget"] = budget
      current["binding"] = route
    }
    conversationRevision = identity
    if let receipt = pendingReceipt, receipt.destination == client.destination, pending == nil,
      rows.contains(where: { $0["turn"] as? String == receipt.turn })
    {
      if receipt.attempt.matches(pill.draft.stringValue), pill.delivery == "manager" {
        pill.draft.stringValue = ""
        pill.setStatus(Pill.standby)
      }
      if managerAttempt?.operation == receipt.attempt.operation { managerAttempt = nil }
      pendingReceipt = nil
    } else if recheck {
      // The request and the authoritative read are serialized on the adapter.
      // Keep the attempt ID for any explicit retry, even across an epoch change.
      pendingReceipt = nil
    }
    var transcript = [Desktop.Message]()
    for entry in rows.reversed() {
      if let prompt = entry["text"] as? String { transcript.append(.init(.user, prompt)) }
      if let response = entry["reply"] as? String {
        _ = try ManagerModel.verified(entry)
        transcript.append(.init(.agent, response))
      } else if let status = entry["status"] as? String {
        transcript.append(.init(.activity, humanLabel(status)))
      }
    }
    desktop?.setManager(transcript)
    let brief = try string(packet, "goal")
    if let line = brief.split(whereSeparator: \.isNewline).first {
      pill.title.stringValue = String(line.prefix(58))
      if sessionNames[client.destination] != pill.title.stringValue {
        sessionNames = sessionNames.filter { routes.contains($0.key) }
        sessionNames[client.destination] = pill.title.stringValue
        rebuildMenu()
      }
    }
    guard let row = rows.first else {
      pill.busy = false
      if !managerConversation.history.isEmpty { return }
      if !forced, ((packet["budget"] as? Object)?["cap_micros"] as? Int ?? 0) > 0 { return }
      pill.present(
        .init(heading: "Session", text: brief, accent: Ink.mint),
        key: forced ? nil : epoch)
      return
    }
    let status = try string(row, "status")
    let turn = try string(row, "turn")
    if ["working", "queued"].contains(status) {
      pill.waitForManager()
      return
    }
    pill.busy = false
    let key = forced ? nil : turn + status
    if let key, lastManagerCard == key { return }
    if !forced { lastManagerCard = key }
    managerOffer = nil
    guard status == "answered", let reply = row["reply"] as? String else {
      pill.present(
        .init(
          heading: "Manager", text: humanLabel(status) + " · No reply", accent: Ink.coral,
          managerModel: .inkling), key: key)
      return
    }
    let proposal = row["proposal"] as? Object
    let outline = proposal?["kind"] as? String == "outline"
    let session = proposal?["kind"] as? String == "session"
    let model = try ManagerModel.verified(row)
    var card = ConversationCard.Content(
      heading: "Manager", text: reply, managerModel: model,
      subject: outline ? (proposal?["title"] as? String ?? "Plan") : nil)
    if managesAgents, let proposal,
      let offer = ManagerOffer(proposal, turn: turn, epoch: epoch, revision: teamRevision) {
      if !forced {
        managerOffer = offer
        card.open = offer.label
      }
      card.subject = offer.brief
    } else if session { card.goal = proposal?["goal"] as? String }
    if outline { card.items = proposal?["items"] as? [String] ?? [] }
    if forced {
      for (i, entry) in rows.enumerated() {
        if i > 0, let response = entry["reply"] as? String {
          let prior = try ManagerModel.verified(entry)
          card.previous.append((prior.heading, response))
        }
        if let prompt = entry["text"] as? String { card.previous.append(("You", prompt)) }
      }
    }
    pill.present(card, key: key)
    saveSessionSnapshot(for: client.destination)
  }

  private func balanceLabel() {
    let data = binding["budget"] as? Object
    let manager = pill.delivery == "manager"
    pill.metered = direct && (data?["cap_micros"] as? Int ?? 0) > 0
    pill.cost.toolTip = Self.cost(data, manager: direct)
    if pill.metered || manager {
      let known = direct ? ManagerCost(data) : nil
      pill.cost.stringValue = known?.text ?? ""
      pill.cost.textColor = known?.tint ?? Ink.muted
    } else if mic.phase != .idle {
      pill.cost.stringValue = mic.phase == .recording ? "Listening · on device" : "On device"
      pill.cost.textColor = Ink.coral
    } else {
      switch pill.delivery {
      case "turn/start": pill.cost.stringValue = "Codex turn · live"
      case "turn/steer": pill.cost.stringValue = "Codex steer · live"
      default: pill.cost.stringValue = "Codex inbox · separate"
      }
      pill.cost.textColor = Ink.mint
    }
  }
}

// Keep the normal entry point a single voice/text pill. Workspace is opt-in.
extension Companion {
  private func syncWorkspace() {
    guard let desktop else { return }
    desktop.isUnconnected = runtime == nil && pending == nil && (!Setup.hasClient || clientSetup?.isRefused == true)
    desktop.setUsage(binding["budget"] as? Object)
    let items = visibleRoutes.map { Desktop.Item(title: sessionLabel($0), destination: $0) }
    desktop.update(
      current: runtime?.destination,
      recent: items,
      workers: managesAgents ? workers : [], panels: pill.panelMux.chipItems)
    #if SYNTH_NOTEBOOK
      let waitingCount = (current["waiting"] as? Int ?? 0) + (current["deferred"] as? Int ?? 0)
      notebookHost?.desktopDidUpdateRoutes(
        current: runtime?.destination,
        recent: items,
        pins: Setup.pinned,
        approvalPending: desktop.pendingApprovalCount > 0,
        busy: desktop.hasBusyTurnOrWorker,
        waitingQuestions: waitingCount
      )
    #endif
  }

  #if !SYNTH_NOTEBOOK
    @objc private func newWorkspaceThread() {
      if desktop?.window.isKeyWindow != true { showWorkspace() }
      if desktop?.window.isKeyWindow == true { desktop?.onNewThread() }
    }

    @objc private func selectWorkspaceThread(_ sender: NSMenuItem) {
      if desktop?.window.isKeyWindow == true { desktop?.selectThread(at: sender.tag) }
    }

    @objc private func toggleWorkspacePin() {
      if desktop?.window.isKeyWindow == true { desktop?.toggleCurrentPin() }
    }

    @objc private func searchWorkspace() {
      if desktop?.window.isKeyWindow != true { showWorkspace() }
      if desktop?.window.isKeyWindow == true { desktop?.findThread() }
    }
  #endif

  @objc private func showWorkspace() {
    guard !presentsSetup, pending == nil, mic.phase == .idle, !contextOpen, NSApp.modalWindow == nil else { return }
    if desktop == nil {
      let view = Desktop(mux: pill.panelMux, anchor: pill.window)
      view.onUsage = { [weak self] in self?.readiness() }
      view.onReturn = { [weak self] in self?.pill.presentPanelsBesideMainWindow() }
      view.onPill = { [weak self] in
        guard let self else { return }
        if self.pill.window.isVisible {
          self.priorApplication = nil
          self.hide()
          self.desktop?.window.makeKeyAndOrderFront(nil)
        } else {
          self.reveal()
        }
      }
      view.onResume = { [weak self] route in
        guard let self, let client = self.runtime, client.destination == route,
          self.pending == nil, self.mic.phase == .idle, !self.contextOpen, route.port == nil
        else { throw Refusal("session_changed") }
        _ = try await client.request("desktop-resume")
        guard self.runtime === client else { return }
        await self.refresh(client)
      }
      view.onChoose = { [weak self] route in
        guard let self else { return }
        let switching = self.runtime?.destination != route
        let reopen = route.privateConversation && (switching || self.desktopCursor == nil)
        if switching || reopen { self.connect(route, inApp: true, reopenSavedThread: reopen) }
        guard self.runtime?.destination == route, self.pending == nil,
          self.mic.phase == .idle else { return }
        self.syncWorkspace()
        self.pill.window.orderOut(nil)
        self.desktop?.showChat(manager: !route.run.hasPrefix("code-") || (!switching && self.desktop?.toManager == true))
        #if SYNTH_NOTEBOOK
          self.notebookHost?.desktopDidChooseRoute(route)
        #endif
      }
      view.onNewThread = { [weak self] in
        guard let self, self.pending == nil, self.mic.phase == .idle,
          !self.contextOpen else { return }
        if self.runtime != nil { self.detach() }
        guard self.runtime == nil else { return }
        self.syncWorkspace()
        self.desktop?.showChat(manager: false)
      }
      view.onProject = { [weak self] in self?.chooseCodingProject() }
      view.onAttach = { [weak self, weak view] in
        self?.chooseProjectDestination { view?.onChoose($0) }
      }
      view.onSettings = { [weak self] in self?.preferences() }
      view.onAuthRPC = { [weak self] action, args in
        guard let self else { throw Refusal("app_unavailable") }
        return try await self.runAuthSessionRPC(action, args) { [weak self] in self?.desktop?.applyAuthEvent($0) }
      }
      view.onAuthStateChanged = { [weak self] in
        guard let self, let client = self.runtime else { return }
        self.schedulePushRefresh(for: client, forceThread: true)
      }
      view.onPluginsRPC = { [weak self] action, args in
        guard let self, let client = self.runtime else { throw Refusal("thread_unavailable") }
        return try await client.request(action, args)
      }
      view.onResearchRPC = { [weak self] action, args in
        guard let self, let client = self.runtime else { throw Refusal("thread_unavailable") }
        return try await client.request(action, args)
      }
      view.onPortalRPC = { [weak self] action, args in
        guard let self, let client = self.runtime else { throw Refusal("thread_unavailable") }
        return try await client.request(action, args)
      }
      view.onSessions = { [weak self] in self?.showRoster() }
      view.onRename = { [weak self] target, title in
        guard let self, Setup.allowsPins, self.routes.contains(target) else { return }
        var names = UserDefaults.standard.dictionary(forKey: "threadLabels") as? [String: String] ?? [:]
        names = names.filter { pair in self.routes.contains { $0.workspace + "\n" + $0.run == pair.key } }
        names[target.workspace + "\n" + target.run] = title.isEmpty ? nil : title
        UserDefaults.standard.set(names, forKey: "threadLabels")
        self.syncWorkspace()
      }
      view.onSideSend = { [weak self] id, text in
        self?.sendDesktop(text, manager: false, side: id)
      }
      view.onSubagentSend = { [weak self] in self?.sendToSubagent($0) }
      view.onPlaybook = { [weak self] role, revision, compare in
        guard let self, let client = self.runtime, let epoch = self.current["epoch"] as? String,
              self.binding["status"] as? String == "unbound" else { throw Refusal("thread_unavailable") }
        let result = try await client.request("desktop-playbook", [
          "epoch": epoch, "role": role, "revision": revision, "compare": compare
        ])
        guard self.runtime === client, self.current["epoch"] as? String == epoch,
              self.binding["status"] as? String == "unbound" else { throw Refusal("thread_changed") }
        return result
      }
      view.onReconnect = { [weak self] in
        guard let self else { return }
        if let setup = self.clientSetup, setup.isRefused { setup.again() }
        self.syncWorkspace()
      }
      view.onStartThread = { [weak self] field in self?.startConversation(.choose(field), manager: false) }
      view.onOptions = { [weak self] field in
        guard let self, let client = self.runtime, let epoch = self.current["epoch"] as? String,
              self.binding["status"] as? String == "unbound", self.pending == nil
        else { throw Refusal("thread_unavailable") }
        let result = try await client.request("desktop-options", ["epoch": epoch, "field": field])
        guard self.runtime === client, self.current["epoch"] as? String == epoch,
              self.binding["status"] as? String == "unbound", self.pending == nil
        else { throw Refusal("thread_changed") }
        return result
      }
      view.onMemory = { [weak self] command, note in
        guard let self, let client = self.runtime, let epoch = self.current["epoch"] as? String,
              self.binding["status"] as? String == "unbound"
        else { throw Refusal("thread_unavailable") }
        let result: Object
        if let note {
          guard command == "remember" else { throw Refusal("invalid_memory_command") }
          result = try await client.request("desktop-memory", ["epoch": epoch, "command": command, "note": note])
        } else {
          result = try await client.request("desktop-memory", ["epoch": epoch, "command": command])
        }
        guard self.runtime === client, self.current["epoch"] as? String == epoch else { throw Refusal("thread_changed") }
        return result
      }
      view.onControl = { [weak self] action, args in self?.controlDesktop(action, args) }
      view.onAutomationControl = { [weak self] id, action in self?.controlAutomation(id: id, action: action) }
      view.onManagerDraftChange = { [weak self] in self?.refreshManagerDraft() }
      view.onCompose = { [weak self] text, manager in self?.sendDesktop(text, manager: manager) }
      view.onDictate = { [weak self] in
        guard let self, self.pending == nil, !self.contextOpen else { return }
        if self.mic.phase == .idle {
          self.desktopAudio = true
          self.voiceTarget = nil
          self.pill.dictationGuard.begin(self.captureDictationBinding(desktopSurface: true))
          self.mic.start()
        } else if self.desktopAudio { self.toggleSpeech() }
      }
      view.onCancelAudio = { [weak self] in
        guard let self, self.desktopAudio else { return }
        if self.mic.phase != .idle { self.mic.cancel() }
        self.desktopAudio = false
        self.pill.dictationGuard.reset()
      }
      self.conversationRevision = nil
      view.setAutomations(latestAutomationProjection)
      view.restorePlace(from: .standard)
      desktop = view
      #if SYNTH_NOTEBOOK
        view.setAccountlessOffline(unifiedLaunchPolicy.accountlessOrOffline)
        attachUnifiedNotebookHost(to: view)
      #else
        let explicitOffline =
          CommandLine.arguments.contains("--offline")
          || ProcessInfo.processInfo.environment["SYNTH_CODE_OFFLINE"] == "1"
        if explicitOffline {
          view.setAccountlessOffline(true)
        }
      #endif
    }
    syncWorkspace()
    pill.window.orderOut(nil)
    desktop?.present()
    pill.presentPanelsBesideMainWindow()
  }

  private func runAuthSessionRPC(
    _ action: String, _ args: Object, onEvent: @escaping @MainActor (Object) -> Void
  ) async throws -> Object {
    switch (args["operation"] as? String).flatMap(AuthSessionOperation.init(rawValue:)) {
    case .begin:
      guard let cli = try Setup.usageClient() else { throw Refusal("paired_client_unavailable") }
      return try await signInHelper.begin(cli: cli, arguments: args, onEvent: onEvent)
    case .cancel where signInHelper.isWaiting:
      signInHelper.cancel()
      return [:]
    default: break
    }
    if let client = runtime {
      return try await client.authSessionRequest(args)
    }
    guard let cli = try Setup.usageClient() else {
      throw Refusal("paired_client_unavailable")
    }
    return try await AuthSessionPipe.send(cli: cli, arguments: args)
  }

  private func handleSettingsAccountAction(_ action: Settings.AccountAction) {
    if let desktop {
      desktop.performAuthAction(action)
      return
    }
    standaloneAuth.transport = { [weak self] op, args in
      guard let self else { throw Refusal("app_unavailable") }
      return try await self.runAuthSessionRPC(op, args) { [weak self] in self?.standaloneAuth.handlePipeEvent($0) }
    }
    standaloneAuth.onChallengeChanged = { [weak self] challenge in
      guard let self else { return }
      if let challenge {
        self.standaloneDeviceSheet.present(challenge, from: nil)
      } else {
        self.standaloneDeviceSheet.dismiss()
      }
    }
    standaloneDeviceSheet.onCancel = { [weak self] attemptId in
      Task { @MainActor [weak self] in await self?.standaloneAuth.cancel(attemptId: attemptId) }
    }
    Task { @MainActor [weak self] in
      guard let self else { return }
      switch action {
      case .signIn(let provider):
        await self.standaloneAuth.begin(provider: provider, mode: .auto)
      case .signOut(let provider):
        let alert = Dialog()
        alert.messageText = provider == .synth ? "Sign out of Synth?" : "Sign out of ChatGPT?"
        alert.informativeText = provider == .synth
          ? "Shared Synth SDK logout · Local threads and ChatGPT stay intact."
          : "Local threads, Synth, and Codex app stay intact."
        alert.addButton(withTitle: "Cancel")
        alert.addButton(withTitle: "Sign out")
        guard alert.runModal() == .alertSecondButtonReturn else { return }
        await self.standaloneAuth.signOut(provider: provider)
      case .recover(let provider, let reason):
        await self.standaloneAuth.begin(provider: provider, mode: .auto, reasonCategory: reason)
      }
      if let client = self.runtime {
        self.schedulePushRefresh(for: client, forceThread: true)
      }
    }
  }

  private func controlAutomation(id: String, action: AutomationControlAction) {
    guard let client = runtime else { return }
    let epoch = current["epoch"] as? String
    Task { @MainActor [weak self] in
      guard let self, self.runtime === client else { return }
      do {
        let result = try await client.desktopAutomation(id: id, action: action.rawValue, epoch: epoch)
        guard self.runtime === client else { return }
        if let projection = try? BridgePushCoordinator.decodeAutomationProjection(from: result) {
          self.latestAutomationProjection = projection
          self.desktop?.setAutomations(projection)
        }
        if let text = (result["refusal"] as? Object)?["text"] as? String {
          self.desktop?.showAutomationRefusal(text)
        }
      } catch {
        guard self.runtime === client else { return }
        let label = self.latestAutomationProjection?.detail(for: id)?.control(for: action)?.label
        self.desktop?.showAutomationRefusal([label, "No reply"].compactMap { $0 }.joined(separator: " · "))
      }
    }
  }

  private func controlDesktop(_ action: String, _ values: Object) {
    guard let desktop, let client = runtime, let epoch = current["epoch"] as? String,
      binding["status"] as? String == "unbound" else { return }
    var args = values
    args["epoch"] = epoch
    let busy = pending != nil || mic.phase != .idle
    if busy && action == "desktop-cancel" {
      // A person can always stop Core. The request that runs keeps `pending` and its own notice.
      Task {
        do { _ = try await client.request(action, args) }
        catch { if runtime === client { pill.setStatus(error.localizedDescription) } }
        guard runtime === client else { return }
        desktopCursor = nil
        await refresh(client)
      }
      return
    }
    guard !busy else { return }
    let id = UUID().uuidString.lowercased().replacingOccurrences(of: "-", with: "")
    if action == "desktop-steer" {
      guard client.destination.run.hasPrefix("code-"),
            let turn = values["turn"] as? String, let text = values["text"] as? String,
            desktop.beginSteering(destination: client.destination, operation: id, turn: turn,
                                   text: text) else { return }
      args["operation"] = id
      pending = id
      Task {
        defer {
          if pending == id { pending = nil; updateControls() }
        }
        do {
          let receipt = try await client.request(action, args)
          guard runtime === client, current["epoch"] as? String == epoch else { return }
          let accepted = receipt["operation"] as? String == id
            && receipt["turn"] as? String == turn
            && ["queued", "pending", "claimed"].contains(receipt["status"] as? String ?? "")
          desktop.completeSteeringRequest(operation: id, acknowledged: accepted)
          desktopCursor = nil
          await refresh(client)
        } catch {
          guard runtime === client, current["epoch"] as? String == epoch else { return }
          desktop.completeSteeringRequest(operation: id, acknowledged: false)
          desktopCursor = nil
          await refresh(client)
        }
      }
      return
    }
    pending = id
    desktop.setSending(true)
    Task {
      defer { pending = nil; updateControls() }
      do {
        let receipt = try await client.request(action, args)
        guard runtime === client else { return }
        let status = receipt["status"] as? String ?? ""
        // Accepted decisions are already in the activity history. Keep delivery warnings visible.
        let recorded = action == "desktop-decision" && receipt["recorded"] as? Bool == true
        desktop.setSending(false, error: recorded ? "" : status)
        desktopCursor = nil
        await refresh(client)
      } catch {
        if runtime === client { desktop.setSending(false, error: error.localizedDescription) }
      }
    }
  }

  /// A message into a subagent's running turn. Its words stay in the field until the runtime has them.
  private func sendToSubagent(_ message: SubagentMessage) {
    guard let desktop, pending == nil, mic.phase == .idle, !contextOpen, let client = runtime,
      client.destination == message.thread, binding["status"] as? String == "unbound",
      let epoch = current["epoch"] as? String else { return }
    pending = message.operation
    desktop.sendingSide(message.agent)
    updateControls()
    Task {
      defer { pending = nil; updateControls() }
      let outcome: SendOutcome
      do { outcome = message.outcome(try await client.request("desktop-agent-send", message.arguments(epoch: epoch))) }
      catch { outcome = SendOutcome(error) }
      desktop.settle(message, outcome)
      if case .taken = outcome { draftSent(message.text, in: message.thread) }
      guard runtime === client else { return }
      desktopCursor = nil
      await refresh(client)
    }
  }

  private func sendDesktop(_ text: String, manager: Bool, side: String? = nil) {
    guard let desktop, pending == nil, mic.phase == .idle, !contextOpen else { return }
    if runtime == nil {
      guard side == nil else { return }
      startConversation(.send(text), manager: manager)
      return
    }
    guard let client = runtime, let epoch = current["epoch"] as? String else {
      desktop.setSending(false, error: "Connecting…")
      return
    }
    guard manager || (client.destination.run.hasPrefix("code-") && binding["status"] as? String == "unbound")
    else { desktop.setSending(false, error: "Coding thread unavailable"); return }
    let attempt = DraftAttempt(text: text, thread: client.destination.run, epoch: epoch,
                               route: side ?? (manager ? "manager" : "core"), expected: nil)
    if desktopAttempt?.fingerprint != attempt.fingerprint { desktopAttempt = attempt }
    guard let id = desktopAttempt?.operation else { return }
    var args: Object = ["epoch": epoch, "operation": id, "text": text]
    if manager && managesAgents { args["team_revision"] = teamRevision }
    let native = client.destination.run.hasPrefix("code-") && binding["status"] as? String == "unbound"
    if side != nil, !native { return }
    let action = side.map { $0 == "manager" ? "desktop-manager" : "desktop-agent-send" }
      ?? (native ? (manager ? "desktop-manager" : "desktop-send") : "manager-send")
    if action == "desktop-agent-send" { args["role"] = side }
    if native { args["operation"] = id.lowercased().replacingOccurrences(of: "-", with: "") }
    if action == "desktop-manager", let rev = nativeManagerTarget?.revision {
      args["target_revision"] = rev
    }
    pending = id
    if side == nil { desktop.presentSubmission(text) }
    else if let side { desktop.sendingSide(side) }
    updateControls()
    Task {
      defer {
        pending = nil
        updateControls()
      }
      do {
        let result = try await client.request(action, args)
        guard runtime === client else { return }
        var response: String?
        if !native {
          let kind = try string(result, "kind")
          switch kind {
          case "queued":
            _ = try ManagerModel.verified(result)
            conversationRevision = nil
          case "worker", "agents", "stopped", "hide_sessions":
            if kind == "agents" { try updateWorkers(result) }
            else { try showOrder(result, kind: kind) }
            response = (result["worker"] as? Object)?["role"].map { String(describing: $0).capitalized }
              .map { $0 + " · " + (result["action"] as? String ?? "Updated") } ?? "Sessions updated"
          case "reply": response = try string(result, "reply")
          case "summary": response = "Session · " + humanLabel(result["phase"] as? String ?? "active")
          case "budget": response = Self.cost(binding["budget"] as? Object, manager: direct)
          case "unavailable": throw Refusal(result["reason"] as? String ?? "manager_unavailable")
          default: throw Refusal("open_manager_pill_for_this_action")
          }
        } else {
          guard result["seq"] is Int, result["operation"] as? String == args["operation"] as? String
          else { throw Refusal("delivery_unconfirmed") }
          desktopCursor = nil
        }
        desktopAttempt = nil
        if let side { desktop.settleSide(side, text: text, .taken(nil)) }
        else { desktop.accepted(text, response: response) }
        draftSent(text, in: client.destination)
        if manager || side == "manager", let recipient = result["recipient"] as? String,
           ["side", "visualizer"].contains(recipient) {
          desktop.followAssignment(recipient)
        }
        await refresh(client)
      } catch {
        guard runtime === client else { return }
        if let side { desktop.settleSide(side, text: text, SendOutcome(error)) }
        else { desktop.setSending(false, error: error.localizedDescription) }
      }
    }
  }

  /// What a new thread is started for: its first message, or a setting chosen before that message.
  private enum ThreadStart {
    case send(String), choose(String)

    /// A message is sent only as it was submitted; a draft may be edited while a setting is chosen.
    func keeps(_ draft: String) -> Bool {
      if case .send(let message) = self { return message == draft }
      return true
    }

    var unfinished: String {
      if case .send = self { return "Message unsent · draft kept" }
      return "Settings unavailable · draft kept"
    }
  }

  private func startConversation(_ start: ThreadStart, manager: Bool) {
    guard let desktop, runtime == nil, pending == nil else { return }
    guard pill.draft.stringValue.isEmpty else {
      desktop.setSending(false, error: "Pill draft open · message kept")
      return
    }
    do {
      let project: Destination
      #if SYNTH_NOTEBOOK
        if let workspace = activeNotebookWorkspace {
          var isDir = ObjCBool(false)
          guard FileManager.default.fileExists(atPath: workspace, isDirectory: &isDir), isDir.boolValue else {
            throw Refusal("workspace_unavailable")
          }
          guard let client = try Setup.usageClient() else {
            throw Refusal("Not_connected")
          }
          project = Destination(
            workspace: URL(fileURLWithPath: workspace).resolvingSymlinksInPath().path,
            state: nil,
            run: "code-" + UUID().uuidString.lowercased(),
            executable: client.path,
            digest: try Destination.executableDigest(client.path),
            port: nil
          )
        } else {
          project = try Setup.conversation()
        }
      #else
        project = try Setup.conversation()
      #endif
      let startup = try project.launch()
      startup.arguments = Array((startup.arguments ?? []).dropLast(2)) + ["start"]
      startup.standardInput = FileHandle.nullDevice
      startup.standardOutput = FileHandle.nullDevice
      pending = project.run
      switch start {
      case .send(let message): desktop.presentSubmission(message)
      case .choose: desktop.setStarting()
      }
      startup.terminationHandler = { [weak self] process in
        Task { @MainActor in
          guard let self, self.pending == project.run, let view = self.desktop else { return }
          self.pending = nil
          view.setSending(false)
          guard process.terminationStatus == 0, self.runtime == nil,
            start.keeps(view.input.stringValue), view.toManager == manager else {
            view.setSending(false, error: "Could not start thread · draft kept")
            return
          }
          self.connect(project, inApp: true)
          guard let client = self.runtime, client.destination == project else { return }
          if case .send(let message) = start { self.sessionNames[project] = self.threadTitle(message) }
          self.syncWorkspace()
          view.moveInitialDraft(toManager: manager)
          if case .send(let message) = start { view.presentSubmission(message) }
          // Wait for the owner snapshot. Never replay into a changed thread or role.
          for _ in 0..<80 {
            guard self.runtime === client else { return }
            if self.desktopCursor != nil || !view.visible { break }
            try? await Task.sleep(nanoseconds: 100_000_000)
          }
          guard self.runtime === client else { return }
          guard self.desktopCursor != nil, view.visible, start.keeps(view.input.stringValue),
            view.toManager == manager, self.pending == nil, self.mic.phase == .idle,
            !self.contextOpen else {
            view.setSending(false, error: start.unfinished)
            return
          }
          switch start {
          case .send(let message): self.sendDesktop(message, manager: manager)
          case .choose(let field): view.openSettings(field)
          }
        }
      }
      try startup.run()
    } catch {
      pending = nil
      desktop.setSending(false, error: error.localizedDescription)
    }
  }

  @objc private func openPlugins() {
    guard mic.phase == .idle, !contextOpen, pending == nil, NSApp.modalWindow == nil else { return }
    if let desktop {
      desktop.openPlugins()
      return
    }
    let sheet = standalonePluginsSheet ?? PluginsSheet()
    standalonePluginsSheet = sheet
    sheet.controller.onFilterChanged = { [weak self] source, query in
      self?.loadStandalonePlugins(sheet, source: source, query: query)
    }
    sheet.controller.onInspect = { [weak self] pluginID in
      guard let self, let client = self.runtime else { return }
      Task {
        if let detail = try? await client.request("plugins-inspect", ["plugin_id": pluginID]) {
          sheet.applyDetail(detail)
        }
      }
    }
    sheet.controller.onRequestAccess = { [weak self] pluginID in
      guard let client = self?.runtime else { throw Refusal("thread_unavailable") }
      return try await client.request("plugins-request-access", ["plugin_id": pluginID])
    }
    sheet.controller.onPreviewMutation = { [weak self] action, pluginID, params in
      guard let self, let client = self.runtime else { return }
      Task {
        do {
          let preview = try await client.request("plugins-preview", [
            "action": action, "plugin_id": pluginID, "params": params,
          ])
          sheet.presentBlastRadiusPreview(preview)
        } catch {
          Setup.warn("Plugin action unavailable", detail: error.localizedDescription)
        }
      }
    }
    sheet.controller.onCommitMutation = { [weak self] preview in
      guard let self, let client = self.runtime else { return }
      Task {
        do {
          let result = try await client.request("plugins-commit", [
            "preview_id": preview.previewID,
            "confirmation_digest": preview.confirmationDigest,
            "confirm": true,
            "source_client": "desktop",
          ])
          sheet.controller.applyCommitResult(result)
          if let snap = result["snapshot"] as? Object {
            sheet.applySnapshot(snap)
          } else {
            self.loadStandalonePlugins(
              sheet, source: sheet.controller.activeSource, query: sheet.controller.searchQuery)
          }
        } catch {
          Setup.warn("Plugin update failed", detail: error.localizedDescription)
        }
      }
    }
    sheet.present(from: nil)
    loadStandalonePlugins(
      sheet, source: sheet.controller.activeSource, query: sheet.controller.searchQuery)
  }

  private func loadStandalonePlugins(_ sheet: PluginsSheet, source: PluginSourceTab, query: String) {
    guard let client = runtime else { return }
    Task {
      if let snap = try? await client.request("plugins-list", [
        "source": source.rawValue, "query": query, "access": true,
      ]) {
        sheet.applySnapshot(snap)
      }
    }
  }

  private func chooseCodingProject() {
    guard !presentsSetup, pending == nil, mic.phase == .idle, !contextOpen, NSApp.modalWindow == nil else { return }
    guard pill.draft.stringValue.isEmpty else { reveal(); return }
    do {
      guard let project = try Setup.codingProject() else { return }
      connect(project, inApp: true)
      guard runtime?.destination == project else { return }
      syncWorkspace()
      pill.window.orderOut(nil)
      desktop?.present()
      desktop?.showChat(manager: false)
      #if SYNTH_NOTEBOOK
        notebookHost?.desktopDidChooseRoute(project)
      #endif
      let startup = try project.launch()
      startup.arguments = Array((startup.arguments ?? []).dropLast(2)) + ["start"]
      startup.standardInput = FileHandle.nullDevice
      startup.standardOutput = FileHandle.nullDevice
      startup.terminationHandler = { [weak self] process in
        Task { @MainActor in
          guard let self, self.runtime?.destination == project else { return }
          if process.terminationStatus != 0 {
            self.desktop?.setSending(false, error: "Could not start coding session")
          } else if let client = self.runtime { await self.refresh(client) }
        }
      }
      try startup.run()
    } catch {
      Setup.warn("Project unavailable", detail: error.localizedDescription)
    }
  }

  #if SYNTH_NOTEBOOK
    private func attachUnifiedNotebookHost(to view: Desktop) {
      view.setAccountlessOffline(unifiedLaunchPolicy.accountlessOrOffline)
      guard notebookHost == nil else { return }
      NotebookUnavailableController.attempt(in: view.window) { [weak self] in
        guard let self else { return }
        let host = try NotebookCodingHost(
          desktop: view,
          service: notebookService ?? NotebookService(),
          policy: unifiedLaunchPolicy
        )
        host.onWorkspaceSelectedFromNotebook = { [weak self] workingDirectory, _, _ in
          guard let self else { return }
          self.activeNotebookWorkspace = workingDirectory
          self.desktop?.setActiveNotebookWorkspace(workingDirectory)
        }
        host.onSelectCodingRoute = { [weak self] route in
          self?.desktop?.onChoose(route)
        }
        host.onNewCodingThread = { [weak self] workingDirectory in
          guard let self else { return }
          if let workingDirectory {
            self.activeNotebookWorkspace = workingDirectory
            self.desktop?.setActiveNotebookWorkspace(workingDirectory)
          }
          self.desktop?.onNewThread()
        }
        host.onOpenManagerChat = { [weak self] in
          self?.desktop?.showChat(manager: true)
        }
        host.onOpenWaitingQuestions = { [weak self] in
          self?.chooseQuestion()
        }
        host.onOpenSavedSessions = { [weak host] in
          if let controller = host?.controller { NotebookSavedSessions.choose(controller: controller) }
        }
        host.onRunRPC = { [weak self] action, arguments in
          guard let self, let client = self.runtime else { throw Refusal("notebook_run_unattached") }
          let reply = try await client.request(action, arguments)
          guard self.runtime === client else { throw Refusal("thread_changed") }
          return reply
        }
        notebookHost = host
        host.start(initialRoute: runtime?.destination ?? Setup.saved.first, connected: runtime != nil)
      }
    }

    @objc private func performNotebookMenu(_ sender: NSMenuItem) {
      guard let code = sender.representedObject as? String else { return }
      if let command = NotebookThreadCommand(code: code) {
        if desktop?.window.isKeyWindow != true { showWorkspace() }
        guard let desktop, desktop.window.isKeyWindow else { return }
        if notebookHost == nil { desktop.perform(command) }
      } else if notebookHost == nil {
        showWorkspace()
      }
      notebookHost?.performMenuCommand(code)
    }

    func application(_ application: NSApplication, open urls: [URL]) {
      if let link = NotebookApplication.parsePublicRevision(urls) { NotebookCodingHost.openPublicRelease(link) }
    }
  #endif
}
