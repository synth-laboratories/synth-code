import AppKit

@MainActor
final class Pill: NSObject, NSTextFieldDelegate {
  static let standby = "Microphone off · on-device speech"
  private static let size = NSSize(width: 388, height: 50)
  let window = UtilityWindow(title: "Synth Code", size: Pill.size, interactive: true)
  private let shell = PillSurface()
  private let meter = VoiceMeter()
  private let progress = NSProgressIndicator()
  private let status = label("")
  private let partial = label("")
  private let arrow = NSView()
  private let card = ConversationCard()
  private let proposal = SessionProposal()
  let panelMux = VisualPanelMux()
  /// The panels that the person let float over other apps as pills.
  private(set) lazy var pillWindows = PanelPillWindows(panelMux.pills, manager: window)
  var draftPanel = DraftPanel()
  let chipStrip = PanelChipStrip()
  let evidenceLine = EvidenceLine()
  let title = label("")
  private let managerOwner = label("")
  /// The panels that go along with the message.
  let panelNote = label("")
  /// The project that Manager reads and writes; empty while none is open or the session's own name says it.
  var managerProject = ""
  private var managerSessionLabel: String?
  let cost = label("")
  let recovery = label("")
  let draft = NSTextField(string: "")
  let turn = NSTextField(string: "")
  let attach: Button
  let send: Button
  let record: Button
  var onRoute: () -> Void = {}
  var onSessions: () -> Void = {}
  var onChooseSession: (NSView) -> Void = { _ in }
  var onNewSession: () -> Void = {}
  private(set) lazy var sessionChoices = SessionChoices(
    list: { [weak self] in self?.onChooseSession($0) }, new: { [weak self] in self?.onNewSession() })
  private(set) lazy var sessions = Button("Sessions") { [weak self] in self?.onSessions() }
  /// A decision is waiting. It takes the place of the agent count: what needs the person comes first.
  private(set) lazy var needs = Button(AgentState.needsYou.word) { [weak self] in self?.onOpen("Open decision") }
  private var waiting = 0
  private var agentCount = 0
  func setAgents(count: Int, running: Int) {
    let caption = count == 1 ? "1 agent" : "\(count) agents"
    let hint = "\(caption) · \(running) working"
    guard hint != sessions.toolTip else { return }
    agentCount = count
    sessions.title = caption
    sessions.toolTip = hint
    sessions.setAccessibilityLabel("Toggle sessions · " + hint)
    sessions.contentTintColor = running > 0 ? Ink.mint : Ink.muted
    layout()
  }
  var onWorkspace: () -> Void = {}
  var onManagerDraftChange: () -> Void = {}
  var onPanels: () -> Void = {}
  var onCardDismiss: () -> Void = {}
  /// No account can run an agent: the sign-in stands in place of the field, and the draft is kept.
  var needsAccount = false { didSet { if needsAccount != oldValue { updateSend() } } }
  private(set) lazy var signIn = Button("Sign in") { [weak self] in self?.onWorkspace() }
  private(set) lazy var workspace = Button("Open Synth Code") { [weak self] in self?.onWorkspace() }
  var onProposal: (String) -> Void = { _ in }
  var onOpen: (String) -> Void = { _ in }
  var metered = false
  var canSend = false { didSet { updateSend() } }
  var canSendVoice = false { didSet { updateSend() } }
  private var voiceSend: Bool {
    !busy && canSendVoice && voice == .recording && delivery == "manager"
      && draft.stringValue.isEmpty
  }
  var busy = false {
    didSet {
      guard busy != oldValue else { return }
      if busy && Ink.motion { progress.startAnimation(nil) } else { progress.stopAnimation(nil) }
      updateSend()
    }
  }
  private var voice: Dictation.Phase = .idle
  private(set) var delivery = "manager"
  private var choices = ["manager"]
  private var shortcuts: [NSView] = []

  init(
    attach: @escaping () -> Void, send: @escaping () -> Void,
    record: @escaping () -> Void, hide: @escaping () -> Void
  ) {
    self.attach = Button("Sessions and settings", attach)
    self.send = Button("Send", send)
    self.record = Button("Dictate", record)
    super.init()
    window.contentView = shell
    // A key pressed before the last project switch belongs to the project it was pressed for.
    // Becoming key again (app activation, reveal) never leaves a restored draft selected.
    NotificationCenter.default.addObserver(
      forName: NSWindow.didBecomeKeyNotification, object: window, queue: .main
    ) { [weak self] _ in
      MainActor.assumeIsolated { self?.collapseDraftSelection() }
    }
    // Observe only: the draft log reports how long before an edit the last key arrived.
    window.onKeyDown = { [weak self] _ in
      self?.lastKeyDown = ProcessInfo.processInfo.systemUptime
      return false
    }
    window.appearance = NSAppearance(named: .darkAqua)
    window.onRevealShortcut = { [weak self] in self?.placeForReveal() }
    window.onKeyEquivalent = { [weak self] event in
      self?.chipStrip.performKeyEquivalent(with: event) ?? false
    }
    window.putAway = hide
    window.escape = { [weak self] in
      if self?.proposal.isHidden == false { self?.cancelProposal() } else { hide() }
    }
    self.attach.keyEquivalent = "o"
    self.attach.keyEquivalentModifierMask = [.command]
    self.attach.symbol("ellipsis", help: "Sessions and settings (⌘O)", size: 14, tint: Ink.muted)
    sessions.isBordered = false
    sessions.font = .systemFont(ofSize: 12, weight: .medium)
    sessions.wantsLayer = true
    sessions.layer?.cornerRadius = 11
    sessions.layer?.backgroundColor = Ink.color(0xffffff, 0.075).cgColor
    workspace.symbol("arrow.up.left.and.arrow.down.right", help: "Open Synth Code (⌘0)", size: 14, tint: Ink.paper)
    workspace.setAccessibilityLabel("Open Synth Code")
    workspace.keyEquivalent = "0"
    workspace.keyEquivalentModifierMask = [.command]
    self.send.keyEquivalent = "\r"
    self.send.keyEquivalentModifierMask = [.command]
    self.send.isEnabled = false
    self.record.keyEquivalent = "r"
    self.record.keyEquivalentModifierMask = [.command, .shift]
    self.send.symbol("arrow.up", help: "Send (⌘↩)", size: 15, tint: Ink.paper)
    self.record.symbol("mic", help: "Dictate (⇧⌘R)", size: 16, tint: Ink.paper)
    arrow.wantsLayer = true
    arrow.layer?.cornerRadius = 16
    meter.setAccessibilityElement(false)
    progress.style = .spinning
    progress.controlSize = .small
    progress.isIndeterminate = true
    progress.isDisplayedWhenStopped = true
    progress.setAccessibilityLabel("Manager is working")
    needs.isBordered = false
    needs.font = .systemFont(ofSize: 12, weight: .semibold)
    needs.contentTintColor = StateBadge.onFill
    needs.wantsLayer = true
    needs.layer?.cornerRadius = 6
    window.appearance?.performAsCurrentDrawingAppearance {
      needs.layer?.backgroundColor = AgentState.needsYou.tone.color.cgColor
    }
    title.font = .systemFont(ofSize: 11, weight: .medium)
    title.textColor = Ink.muted
    title.lineBreakMode = .byTruncatingTail
    title.setAccessibilityLabel("Current session")
    managerOwner.font = title.font
    managerOwner.textColor = Ink.muted
    managerOwner.lineBreakMode = .byTruncatingTail
    managerOwner.setAccessibilityLabel("Current session")
    managerOwner.isHidden = true
    stylePanelNote(font: title.font)
    cost.font = .monospacedDigitSystemFont(ofSize: 11, weight: .medium)
    cost.textColor = Ink.muted
    cost.alignment = .right
    cost.lineBreakMode = .byTruncatingTail
    for text in [status, recovery] {
      text.font = .systemFont(ofSize: 12)
      text.textColor = text === status ? Ink.muted : Ink.coral
      text.lineBreakMode = .byTruncatingTail
    }
    draft.font = .systemFont(ofSize: 14)
    draft.textColor = Ink.paper
    draft.delegate = self
    turn.delegate = self
    draft.focusRingType = .none
    draft.isBordered = false
    draft.drawsBackground = false
    draft.setAccessibilityLabel("Editable message")
    draft.cell?.usesSingleLineMode = true
    draft.cell?.isScrollable = true
    draft.isAutomaticTextCompletionEnabled = false
    partial.textColor = Ink.paper
    partial.font = .systemFont(ofSize: 14)
    partial.lineBreakMode = .byTruncatingHead
    partial.isHidden = true
    turn.placeholderString = "Expected active turn"
    turn.setAccessibilityLabel("Expected active turn")
    turn.bezelStyle = .roundedBezel
    card.isHidden = true
    card.dismiss = { [weak self] in
      self?.dismissCard()
      self?.onCardDismiss()
    }
    card.propose = { [weak self] goal in self?.onProposal(goal) }
    card.open = { [weak self] command in self?.onOpen(command) }
    chipStrip.isHidden = true
    chipStrip.onSelect = { [weak self] panelId in
      guard let self else { return }
      _ = self.panelMux.toggle(
        panelId, beside: self.window, orderWindow: self.window.isVisible)
    }
    evidenceLine.isHidden = true
    evidenceLine.onOpen = { [weak self] document in
      guard let self, let chip = self.chipStrip.items.first(where: { $0.document?.id == document }) else { return }
      _ = self.panelMux.show(chip.panelId, beside: self.window, orderWindow: self.window.isVisible)
    }
    pillWindows.open(in: panelMux, pill: window)
    panelMux.onChange = { [weak self] items in
      self?.syncVisualPanelChips(items)
    }
    panelMux.onShortcutRequested = { [weak self] index in
      self?.chipStrip.triggerShortcut(index: index) ?? false
    }
    for view: NSView in [
      meter, progress, title, managerOwner, panelNote, cost, status, recovery, arrow, draft, partial, turn,
      self.send, self.record, self.attach, workspace, signIn, sessions, needs, sessionChoices, chipStrip, evidenceLine, card, proposal,
    ] { shell.addSubview(view) }
    setDestination(false)
    showEditor(false, questions: 0, managerSession: nil)
    window.initialFirstResponder = draft
  }

  var dictationGuard = DictationFocusGuard()
  var statusText: String { status.stringValue }

  func setStatus(_ text: String) {
    let idle = [Self.standby, "Microphone off", "Editable draft"].contains(text)
    status.stringValue = idle ? "" : text
    sessionChoices.isHidden = true
    status.toolTip = status.stringValue
    status.setAccessibilityLabel("Pill status")
    status.setAccessibilityValue(status.stringValue)
    layout()
  }

  func showManagerDraftRefusal(_ reason: String, expectedDraft: String) {
    guard delivery == "manager", !expectedDraft.isEmpty, draft.stringValue == expectedDraft else { return }
    dismissCard(reset: true)
    setStatus(reason)
    status.setAccessibilityLabel("Manager draft status")
  }

  /// A check of the input path needs neither a model nor a session.
  func acknowledgeCheckIn() -> Bool {
    guard delivery == "manager", send.isEnabled, proposal.isHidden,
      ManagerConversation.isCheckIn(draft.stringValue)
    else { return false }
    draft.stringValue = ""
    updateSend()
    setStatus(Self.standby)
    present(.init(heading: "On device", text: "Message received."))
    return true
  }

  func recording(_ phase: Dictation.Phase, label: String) {
    voice = phase
    let idle = phase == .idle
    let name = idle ? "Dictate" : phase == .recording ? "Finish" : "Cancel"
    let symbol = idle ? "mic" : phase == .recording ? "stop.fill" : "xmark.circle.fill"
    record.title = name
    record.setAccessibilityLabel(name)
    record.symbol(symbol, help: name + " (⇧⌘R)", size: 16, tint: idle ? Ink.paper : Ink.coral)
    draft.isHidden = !idle
    partial.isHidden = idle
    partial.stringValue = idle ? "" : phase == .recording ? "Listening · local Whisper…" : label
    meter.reset()
    let activeStatus = (!idle && dictationGuard.focusResignedMidCapture)
      ? DictationFocusGuard.lockedStatus
      : ""
    setStatus(idle ? label : activeStatus)
    updateSend()
  }

  func transcript(_ text: String) {
    guard voice == .recording, !text.isEmpty else { return }
    partial.stringValue = text
  }

  func sample(_ amplitude: CGFloat) { meter.sample(amplitude) }

  func showEditor(_ connected: Bool, questions: Int, managerSession: String?) {
    // A change no Synth Code path made (no key, no restore, no dictation) shows up here.
    draftSource = "observed"
    logDraftChange(length: draft.stringValue.count)
    managerSessionLabel = managerSession
    waiting = connected ? questions : 0
    let count = questions == 1 ? "1 decision" : "\(questions) decisions"
    needs.toolTip = count
    needs.setAccessibilityLabel("\(AgentState.needsYou.word) · \(count)")
    let session = title.stringValue
    title.toolTip = session
    recovery.toolTip = recovery.stringValue
    let manager = delivery == "manager"
    let route = manager ? managerRouteHeading : routeName(delivery)
    let hint = [
      !manager ? session : managerSessionLabel == nil ? "" : managerOwnerText, route,
      cost.isHidden ? "" : cost.stringValue, waiting > 0 ? count : "",
    ]
    .filter { !$0.isEmpty }.joined(separator: " · ")
    attach.toolTip = "Sessions and settings (⌘O)"
    attach.setAccessibilityHelp(hint)
    draft.setAccessibilityHelp(hint)
    draft.toolTip = hint.isEmpty ? nil : hint
    window.setAccessibilityTitle(hint)
    layout()
  }

  /// The project, then the session in it.
  private var managerOwnerText: String {
    guard let session = managerSessionLabel else { return draft.stringValue.isEmpty ? "" : "Local draft" }
    return managerProject.isEmpty ? session : managerProject + " · " + session
  }

  private func routeName(_ route: String) -> String {
    switch route {
    case "inbox": return "Codex inbox"
    case "turn/start": return "Codex turn"
    case "turn/steer": return "Codex steer"
    default: return "Manager"
    }
  }

  var nativeManagerTarget: NativeManagerTarget? {
    didSet {
      if nativeManagerTarget != oldValue { updateTurn() }
    }
  }
  var nativeManager: String?
  var managerRouteHeading: String {
    if metered { return ManagerModel.inkling.heading }
    if let target = nativeManagerTarget { return target.menuHeading }
    return nativeManager ?? "Manager"
  }

  func addDestinations(to menu: NSMenu) {
    for choice in choices {
      let entry = menu.addItem(
        withTitle: choice == "manager" ? managerRouteHeading : routeName(choice),
        action: #selector(selected(_:)), keyEquivalent: "")
      entry.target = self
      entry.state = choice == delivery ? .on : .off
      entry.representedObject = choice
    }
  }

  func setVisualPanels(_ descriptors: [VisualPanelDescriptor]) {
    panelMux.sync(descriptors)
  }

  func captureVisualPanelScreenshots(to directory: URL) throws -> [VisualPanelScreenshotReceipt] {
    try panelMux.captureAllStatusReceipts(directory: directory)
  }

  func activeVisualPanelContext() -> VisualPanelContext? {
    panelMux.activeContext()
  }

  func hideAllVisualPanels() {
    panelMux.hideAll()
  }

  func addVisualPanelActions(to menu: NSMenu) {
    guard !panelMux.visiblePanelIds.isEmpty else { return }
    let item = menu.addItem(
      withTitle: "Hide all panels", action: #selector(hideAllPanelsAction(_:)), keyEquivalent: "")
    item.target = self
    item.isEnabled = true
  }

  @objc func hideAllPanelsAction(_ sender: Any?) {
    hideAllVisualPanels()
  }

  private func syncVisualPanelChips(_ items: [PanelChipItem]) {
    chipStrip.update(items)
    evidenceLine.show(items.lazy.compactMap(\.document).first)
    layout()
    onPanels()
  }

  func meteredSession(project: String, brief: String) async -> SessionProposal.Choice? {
    guard window.isVisible, proposal.isHidden else { return nil }
    dismissCard()
    return await withCheckedContinuation { continuation in
      proposal.begin(project: project, brief: brief) { [weak self] choice in
        self?.layout()
        continuation.resume(returning: choice)
      }
      layout()
    }
  }

  func cancelProposal() { proposal.cancelPending() }

  var activeCardKey: String? { card.isHidden ? nil : card.lastKey }
  var currentCard: ConversationCard.Content? { card.model }
  var currentCardKey: String? { card.lastKey }
  var isCardVisible: Bool { !card.isHidden }

  func present(_ message: ConversationCard.Content, key: String? = nil, update: Bool = false) {
    guard proposal.isHidden else { return }
    guard update || key == nil || key != card.lastKey else { return }
    guard FormulaPictures.shared.ready(FormulaReader.shared.read(message.text).formulas, for: .card, then: { [weak self] in
      self?.present(message, key: key, update: update)
    }) else { return }
    let reveal = card.isHidden || card.lastKey != key
    card.display(message, key: key)
    if reveal && window.isVisible && !NSWorkspace.shared.accessibilityDisplayShouldReduceMotion {
      card.wantsLayer = true
      let fade = CABasicAnimation(keyPath: "opacity")
      fade.fromValue = 0.25
      fade.toValue = 1
      fade.duration = 0.14
      card.layer?.add(fade, forKey: "showResponse")
    }
    card.isHidden = false
    layout()
  }

  func dismissCard(reset: Bool = false) {
    FormulaPictures.shared.cancel(.card)
    card.isHidden = true
    if reset { card.clear() }
    layout()
  }

  func layout() {
      let width = proposal.isHidden ? Self.size.width : 456
    var height = Self.size.height
    let recording = voice != .idle
    let hasDraft = !needsAccount && ((!draft.stringValue.isEmpty && !recording && !busy) || voiceSend)
    let working = busy && !recording && !hasDraft
    let inset: CGFloat = 9
    let trailing = width - inset
    // The field stays under the pointer when its action changes.
    arrow.frame = NSRect(x: trailing - 32, y: 9, width: 32, height: 32)
    arrow.isHidden = !hasDraft
    send.frame = arrow.frame
    send.isHidden = !hasDraft
    record.frame = NSRect(x: trailing - (hasDraft ? 68 : 34), y: 8, width: 34, height: 34)
    attach.frame = NSRect(x: record.frame.minX - 30, y: 8, width: 30, height: 34)
    attach.isHidden = recording
    meter.frame = NSRect(x: record.frame.minX - 28, y: 14, width: 20, height: 22)
    meter.isHidden = voice != .recording
    progress.frame = NSRect(x: attach.frame.minX - 21, y: 17, width: 16, height: 16)
    progress.isHidden = !working
    // Keep the app shortcut stationary as Send replaces the session count.
    workspace.frame = NSRect(x: inset, y: 8, width: 34, height: 34)
    workspace.isHidden = recording
    workspace.isEnabled = attach.isEnabled
    sessions.frame = NSRect(x: attach.frame.minX - 68, y: 13, width: 64, height: 24)
    let crowded = recording || working || hasDraft || !proposal.isHidden
    needs.frame = NSRect(x: attach.frame.minX - 80, y: 13, width: 76, height: 24)
    // Unsent words may stay for hours, so they do not hide a waiting decision: the field gives it room.
    needs.isHidden = waiting == 0 || recording || working || !proposal.isHidden
    needs.isEnabled = attach.isEnabled
    sessions.isHidden = agentCount == 0 || crowded || !needs.isHidden || delivery != "manager"
    sessions.isEnabled = attach.isEnabled
    let controlEdge = [needs, sessions].first { !$0.isHidden }?.frame.minX ?? attach.frame.minX
    let edge = working ? progress.frame.minX : controlEdge
    let start = workspace.frame.maxX + 4
    draft.frame = NSRect(x: start, y: 15, width: edge - start - 5, height: 21)
    draft.isHidden = recording || needsAccount
    (signIn.frame, signIn.isHidden, record.isHidden) = (NSRect(x: start, y: 13, width: 64, height: 24), !needsAccount || recording, needsAccount)
    partial.frame = NSRect(x: 17, y: 15, width: meter.frame.minX - 24, height: 21)
    let external = delivery != "manager"
    title.isHidden = !external
    title.setAccessibilityElement(external)
    let owner = managerOwnerText
    managerOwner.isHidden = external || owner.isEmpty
    cost.isHidden = external ? false : managerOwner.isHidden || cost.stringValue.isEmpty
    managerOwner.setAccessibilityElement(!managerOwner.isHidden)
    showPanelNote(besideOwner: !managerOwner.isHidden)
    if !managerOwner.isHidden {
      managerOwner.stringValue = owner
      managerOwner.setAccessibilityValue(owner)
      managerOwner.toolTip = owner
      let price = cost.isHidden ? 0 : min(width - 130, ceil(cost.intrinsicContentSize.width) + 8)
      cost.frame = NSRect(x: width - 18 - price, y: height - 4, width: price, height: 16)
      let line = width - 32 - (price > 0 ? price + 8 : 0)
      // The panels are what the person checks before sending, so the session's name gives way first.
      let note = panelNote.isHidden ? 0 : min(line * 2 / 3, ceil(panelNote.intrinsicContentSize.width) + 4)
      managerOwner.frame = NSRect(x: 16, y: height - 4, width: line - (note > 0 ? note + 8 : 0), height: 16)
      panelNote.frame = NSRect(x: 16 + line - note, y: height - 4, width: note, height: 16)
      height += 22
    }
    if external {
      let right = min(width - 130, ceil(cost.intrinsicContentSize.width) + 8)
      cost.frame = NSRect(x: width - 18 - right, y: height - 4, width: right, height: 16)
      title.frame = NSRect(x: 16, y: height - 4, width: cost.frame.minX - 23, height: 16)
      height += 22
    }
    turn.isHidden = delivery != "turn/steer"
    if !turn.isHidden {
      turn.frame = NSRect(x: 16, y: height - 4, width: width - 32, height: 23)
      height += 32
    }
    status.isHidden = status.stringValue.isEmpty
    recovery.isHidden = recovery.stringValue.isEmpty || !status.isHidden || voice != .idle
    for row in [status, recovery] where !row.isHidden {
      row.frame = NSRect(x: 16, y: height - 4, width: width - 32, height: 17)
      height += 23
    }
    if !sessionChoices.isHidden {
      sessionChoices.frame = NSRect(x: 16, y: height - 6, width: width - 32, height: SessionChoices.height)
      height += SessionChoices.height
    }
    chipStrip.isHidden = chipStrip.items.isEmpty
    if !chipStrip.isHidden {
      let stripHeight = chipStrip.requiredHeight
      chipStrip.frame = NSRect(x: 12, y: height - 2, width: width - 24, height: stripHeight)
      height += stripHeight + 6
    }
    if !evidenceLine.isHidden {
      evidenceLine.frame = NSRect(x: 20, y: height - 4, width: width - 40, height: EvidenceLine.lineHeight)
      height += EvidenceLine.lineHeight + 4
    }
    if !proposal.isHidden {
      proposal.frame = NSRect(x: 12, y: height - 1, width: width - 24, height: 162)
      height += 173
    } else if !card.isHidden {
      let cardHeight = card.size(width: width - 24)
      card.frame = NSRect(x: 12, y: height - 1, width: width - 24, height: cardHeight)
      height += cardHeight + 11
    }
    let size = NSSize(width: width, height: height)
    guard window.frame.size != size else { return }
    let origin = window.frame.origin
    let top = window.frame.maxY
    window.setContentSize(size)
    if window.isVisible {
      window.setFrameOrigin(NSPoint(x: origin.x, y: top - window.frame.height))
      fitToScreen()
    }
    window.invalidateShadow()
  }

  // Resolve only on launch or recall. Pointer motion must never move a live editor.
  func placeForReveal(asked: Bool = true) {
    let screens = NSScreen.screens
    let pointer = NSEvent.mouseLocation
    let index = Self.displayIndex(at: pointer, frames: screens.map { $0.frame })
    guard let screen = index.map({ screens[$0] }) ?? NSScreen.main ?? screens.first else { return }
    placeForReveal(in: screen.visibleFrame, display: screen.stableName)
    panelMux.presentWaiting(beside: window, asked: asked)
  }

  func placeForReveal(in area: NSRect, display: String) {
    if window.isVisible, area.contains(window.frame) { return }
    guard
      let position = PanelLayout(
        display: display, area: area, preferred: window.frame.size, x: 0.5, y: 0.35)
    else { return }
    window.setFrameOrigin(position.frame.origin)
  }

  func fitToScreen() {
    fitToScreen(
      availableAreas: NSScreen.screens.map(\.visibleFrame),
      primaryArea: (window.screen ?? NSScreen.main ?? NSScreen.screens.first)?.visibleFrame)
  }

  func fitToScreen(availableAreas: [NSRect], primaryArea: NSRect? = nil) {
    let frame = window.frame
    guard let area = Self.fallbackDisplayArea(
      windowFrame: frame, availableAreas: availableAreas, primaryArea: primaryArea)
    else { return }
    if availableAreas.allSatisfy({ $0.intersection(frame).isNull }),
      let fallback = PanelLayout(display: "fallback", area: area, preferred: frame.size, x: 0.5, y: 0.35)
    {
      window.setFrameOrigin(fallback.frame.origin)
      return
    }
    window.setFrameOrigin(NSPoint(
      x: max(area.minX, min(frame.minX, area.maxX - frame.width)),
      y: min(area.maxY - frame.height, max(frame.minY, area.minY))))
  }

  // Drafts are strictly isolated by session + recipient target. `DraftKeeper` writes them down.
  struct DraftKey: Hashable, Sendable {
    let place, recipient: String

    init(place: String, recipient: String) { (self.place, self.recipient) = (place, recipient) }
    init(session: Destination?, recipient: String) {
      self.init(place: PerSession<Void>.place(session), recipient: recipient)
    }

    func belongs(to session: Destination?) -> Bool { place == PerSession<Void>.place(session) }
  }

  var onDraftsChange: () -> Void = {}

  var activeSession: Destination?
  var sharedManagerDrafts = PerSession<(revision: String, text: String)>()

  func canShareManagerDraft(for route: Destination) -> Bool {
    activeSession == route && delivery == "manager" && !metered && !busy && voice == .idle
  }

  var parked: [DraftKey: (text: String, turn: String)] = [:]
  var lastRoute = PerSession<String>()

  /// Which input last changed the draft: restore, park, dictation, assignment, edit, observed, other.
  var draftSource = "other"
  private var loggedLength = 0
  private var lastKeyDown: TimeInterval = 0

  /// One line per change to a draft's length, never its text, in `PillDraftLog.url`.
  private func logDraftChange(length: Int) {
    defer { draftSource = "other" }
    guard length != loggedLength else { return }
    var fields: [String: Any] = [
      "source": draftSource, "project": activeSession?.run ?? "", "route": delivery,
      "old": loggedLength, "new": length,
    ]
    if draftSource == "edit" {
      fields["key_age_ms"] = lastKeyDown > 0
        ? Int((ProcessInfo.processInfo.systemUptime - lastKeyDown) * 1000) : -1
    }
    loggedLength = length
    PillDraftLog.append(fields)
  }

  func parkDraft(for session: Destination?, recipient: String? = nil) {
    let route = recipient ?? delivery
    let key = DraftKey(session: session, recipient: route)
    if !draft.stringValue.isEmpty || !turn.stringValue.isEmpty {
      parked[key] = (draft.stringValue, turn.stringValue)
      lastRoute[session] = route
    } else {
      parked.removeValue(forKey: key)
      if !parked.keys.contains(where: { $0.belongs(to: session) }) {
        lastRoute.removeValue(forKey: session)
      }
    }
    draftSource = "park"
    draft.stringValue = ""
    turn.stringValue = ""
    delivery = "manager"
    updateTurn()
    updateSend()
  }

  func parkTranscript(_ text: String, for session: Destination?, recipient: String) {
    let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !trimmed.isEmpty else { return }
    let key = DraftKey(session: session, recipient: recipient)
    let prior = parked[key]
    PillDraftLog.append(["source": "dictation", "project": session?.run ?? "", "route": recipient,
                         "parked": true, "old": prior?.text.count ?? 0, "new": (prior?.text.count ?? 0) + trimmed.count])
    let combined = (prior?.text.isEmpty == false) ? prior!.text + " " + trimmed : trimmed
    parked[key] = (combined, prior?.turn ?? "")
    lastRoute[session] = recipient
    onDraftsChange()
  }

  func restoreDraft(for session: Destination?, recipient: String? = nil) {
    guard draft.stringValue.isEmpty else { return }
    let route = recipient ?? lastRoute[session] ?? delivery
    let key = DraftKey(session: session, recipient: route)
    guard let saved = parked.removeValue(forKey: key) else { return }
    draftSource = "restore"
    delivery = route
    turn.stringValue = saved.turn
    draft.stringValue = saved.text
    if !parked.keys.contains(where: { $0.belongs(to: session) }) {
      lastRoute.removeValue(forKey: session)
    }
    updateTurn()
    updateSend()
  }

  func setDestination(_ port: Bool, codex: Bool = false) {
    choices =
      ["manager"] + (codex ? (port ? ["inbox", "turn/start", "turn/steer"] : ["inbox"]) : [])
    // A missing binding cannot redirect an existing draft or an active recording.
    if !choices.contains(delivery) {
      if draft.stringValue.isEmpty && voice == .idle {
        delivery = "manager"
      } else {
        setStatus("Codex unavailable · draft saved")
      }
    } else if status.stringValue == "Codex unavailable · draft saved" {
      setStatus(Self.standby)
    }
    updateTurn()
  }

  func controlTextDidChange(_ notification: Notification) {
    // The field editor changed the text: typed, pasted, or inserted by the system (completion,
    // prediction, services). The key age tells which.
    draftSource = "edit"
    updateSend()
    if delivery == "manager", notification.object as? NSControl === draft { onManagerDraftChange() }
    if !status.stringValue.isEmpty { setStatus(Self.standby) }
  }

  func control(_ control: NSControl, textView: NSTextView, doCommandBy selector: Selector) -> Bool {
    if selector == #selector(NSResponder.insertNewline(_:)), !textView.hasMarkedText() {
      if send.isEnabled { send.performClick(nil) }
      return true
    }
    return false
  }

  func updateSend() {
    let text = draft.stringValue
    if text.isEmpty { draftPanel.draftEmptied() }
    logDraftChange(length: text.count)
    onDraftsChange()
    send.isEnabled =
      !busy && !needsAccount
      && (voiceSend
        || (canSend && choices.contains(delivery) && voice == .idle && text.utf8.count <= 4096
          && !text.utf8.contains(0)
          && !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
          && (delivery != "turn/steer" || !turn.stringValue.isEmpty)))
    arrow.layer?.backgroundColor = (send.isEnabled ? Ink.paper : Ink.color(0x393a47)).cgColor
    send.contentTintColor = send.isEnabled ? Ink.color(0x181925) : Ink.muted
    let recipient = delivery == "manager" ? "Send to Manager" : "Send to Codex"
    send.setAccessibilityLabel(voiceSend ? "Finish and send to Manager" : recipient)
    send.toolTip = voiceSend ? "Finish and send to Manager" : "Send (⌘↩)"
    layout()
  }

  @objc private func selected(_ sender: NSMenuItem) {
    guard let choice = sender.representedObject as? String else { return }
    selectDestination(choice)
  }

  func selectDestination(_ choice: String) {
    guard attach.isEnabled, voice == .idle, choices.contains(choice) else { return }
    if let session = activeSession, choice != delivery {
      let oldKey = DraftKey(session: session, recipient: delivery)
      if !draft.stringValue.isEmpty || !turn.stringValue.isEmpty {
        parked[oldKey] = (draft.stringValue, turn.stringValue)
      } else {
        parked.removeValue(forKey: oldKey)
      }
      delivery = choice
      let newKey = DraftKey(session: session, recipient: choice)
      draftSource = "restore"
      if let saved = parked.removeValue(forKey: newKey) {
        draft.stringValue = saved.text
        turn.stringValue = saved.turn
      } else {
        draft.stringValue = ""
        turn.stringValue = ""
      }
      lastRoute[session] = choice
    } else {
      delivery = choice
    }
    dismissCard()
    setStatus(Self.standby)
    updateTurn()
    onRoute()
    if choice == "manager" { onManagerDraftChange() }
    if window.isVisible { focusDraft() }
  }

  private func updateTurn() {
    if delivery != "turn/steer" { turn.stringValue = "" }
    let hint = delivery == "manager" ? "Message Manager…" : "Message " + routeName(delivery) + "…"
    if draft.placeholderAttributedString?.string != hint {
      draft.placeholderAttributedString = NSAttributedString(
        string: hint,
        attributes: [.foregroundColor: Ink.muted, .font: NSFont.systemFont(ofSize: 14)])
    }
    updateSend()
  }
}
