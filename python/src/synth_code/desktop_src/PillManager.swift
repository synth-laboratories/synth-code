import AppKit

/// Why Manager did not take a message. The reason's code decides, never a text.
enum ManagerAbsence: Equatable {
  /// No session is open; one can be chosen or started.
  case noSession
  /// The open session belongs to another host.
  case notConnected
  case limitReached
  case unreachable

  init(reason: String?, sessionOpen: Bool) {
    switch reason {
    case "not_connected": self = sessionOpen ? .notConnected : .noSession
    case "zero_cap": self = .limitReached
    default: self = .unreachable
    }
  }

  var words: String {
    switch self {
    case .noSession: "No session"
    case .notConnected: "Manager not connected"
    case .limitReached: "Session limit reached"
    case .unreachable: "Offline"
    }
  }

  /// Another session takes the message.
  var offersSessions: Bool {
    switch self {
    case .noSession, .notConnected: true
    case .limitReached, .unreachable: false
    }
  }
}

/// What this session may still spend on Manager. Without a reported amount there is no cost to say.
struct ManagerCost: Equatable {
  enum Standing { case left, held, spent }
  let text: String
  let standing: Standing

  init?(_ budget: Object?) {
    guard let budget, let cap = budget["cap_micros"] as? Int, cap > 0 else { return nil }
    let held = budget["held_micros"] as? Int ?? 0
    guard let amount = held > 0 ? held : budget["remaining_micros"] as? Int else { return nil }
    let price = "$" + NSDecimalNumber(decimal: Decimal(amount) / 1_000_000).stringValue
    text = ManagerModel.inkling.name + " · " + price + (held > 0 ? " held" : " left")
    standing = held > 0 ? .held : amount == 0 ? .spent : .left
  }

  @MainActor var tint: NSColor { standing == .left ? Ink.mint : Ink.coral }
}

/// The panels a message to Manager is written beside, and what is known of the person's attention.
enum PanelsInView: Equatable {
  struct Name: Equatable { let id, title: String }
  /// The one the person clicked, scrolled, typed in or opened last.
  case focused(Name)
  /// All that are open. Nothing says which one the person means.
  case visible([Name])

  var panels: [Name] {
    switch self {
    case .focused(let name): [name]
    case .visible(let names): names
    }
  }

  /// As `companion/screen_panel.py` reads it. The runtime looks each panel up again.
  var reference: Object {
    let attention = if case .focused = self { "focused" } else { "visible" }
    return ["attention": attention, "panel_ids": panels.map(\.id)]
  }
}

/// What the message being written goes with: the panels in view, or one that the session removed meanwhile.
struct DraftPanel {
  private var vanished: PanelsInView?

  /// The session took panels away. One that the person hid or closed is no longer in view by then.
  mutating func changed(from before: PanelsInView?, left exists: (String) -> Bool) {
    switch before {
    case .focused(let name) where !exists(name.id): vanished = before
    case .visible(let names):
      if case .focused = vanished { return }
      let gone = names.filter { !exists($0.id) }
      if !gone.isEmpty { vanished = .visible(gone) }
    default: break
    }
  }

  mutating func draftEmptied() { vanished = nil }

  /// The panel the person was reading stays the one they mean when it is gone, until they use another.
  func along(inView now: PanelsInView?) -> PanelsInView? {
    if case .focused = now { return now }
    if case .focused = vanished { return vanished }
    return now ?? vanished
  }
}

/// One message to a session's own Manager, as the runtime reads it.
struct NativeManagerMessage {
  let epoch: String
  let operation: String
  let text: String
  let target: String
  let panels: PanelsInView?

  var wire: Object {
    var wire: Object = ["epoch": epoch, "operation": operation, "text": text, "target_revision": target]
    if let panels { wire["panels"] = panels.reference }
    return wire
  }
}

/// Words that were sent are a draft no longer, in whichever field they still stand.
enum SentWords {
  /// The scalars of a message that `_desktop_message` of the companion passes on.
  private static let shownScalars = 8000

  static func same(_ draft: String, _ sent: String) -> Bool {
    let words = sent.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !words.isEmpty else { return false }
    let written = draft.trimmingCharacters(in: .whitespacesAndNewlines)
    if written == words { return true }
    // The bridge shows the first part of a long message, and marks the cut.
    let shown = words.unicodeScalars
    return shown.count == shownScalars + 1 && words.hasSuffix("…") && written.unicodeScalars.count > shownScalars
      && draft.unicodeScalars.prefix(shownScalars).elementsEqual(sent.unicodeScalars.prefix(shownScalars))
  }
}

/// The app that has the keyboard again when the pill goes away.
enum FocusReturn {
  /// `last` is the app that was in front before this one, for a pill called from the Dock with no window of its own open.
  static func target<App: Equatable>(front: App?, own: App, last: App?, windowOpen: Bool) -> App? {
    guard front == own else { return front }
    return windowOpen ? nil : last
  }
}

/// The ways on when no session takes the draft: one of the open sessions, or a new one.
@MainActor
final class SessionChoices: NSStackView {
  static let height: CGFloat = 24
  private(set) var list: Button!
  private(set) var new: Button!

  init(list choose: @escaping (NSView) -> Void, new start: @escaping () -> Void) {
    super.init(frame: .zero)
    list = Button("Choose session…") { [weak self] in
      if let self { choose(self.list) }
    }
    new = Button("New session", start)
    for button in [list, new] as [Button] {
      button.isBordered = false
      button.font = .systemFont(ofSize: 12, weight: .medium)
      button.contentTintColor = Ink.mint
      button.heightAnchor.constraint(equalToConstant: Self.height).isActive = true
    }
    orientation = .horizontal
    spacing = 16
    setViews([list, new], in: .leading)
    isHidden = true
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { nil }
}

extension Pill {
  func keepDraft(_ failure: ManagerConversation.ReplyFailure) {
    // An old session action must not appear to apply to the failed message.
    dismissCard(reset: true)
    setStatus(failure.rawValue + " · Draft kept")
  }

  func managerUnavailable(_ cause: ManagerAbsence) {
    dismissCard(reset: true)
    setStatus(cause.words + " · Draft kept")
    sessionChoices.isHidden = !cause.offersSessions
    layout()
  }

  func waitForManager() {
    busy = true
    dismissCard()
  }

  /// COUNT messages to Manager wait for the end of a pause. Another status is newer and stays.
  func managerWaits(_ count: Int) {
    let words = count > 0 ? "\(count) queued" : ""
    guard statusText != words, statusText.isEmpty || statusText.hasSuffix(" queued") else { return }
    setStatus(words)
  }

  /// The answer as far as it is written. One the person closed stays closed until it is complete.
  func show(partial text: String, turn: String, model: NativeManagerTarget?) {
    busy = true
    let key = "live-" + turn
    guard currentCardKey != key || isCardVisible else { return }
    present(.init(heading: "Manager", text: text, modelLabel: model?.modelDisplayName, modelID: model?.model),
            key: key, update: true)
  }

  /// TEXT was sent in SESSION, from here or elsewhere. Every draft of the session with these words goes; others stay.
  func sent(_ text: String, in session: Destination) {
    for (key, saved) in parked where key.belongs(to: session) && SentWords.same(saved.text, text) {
      parked.removeValue(forKey: key)
    }
    if !parked.keys.contains(where: { $0.belongs(to: session) }) { lastRoute.removeValue(forKey: session) }
    onDraftsChange()
    guard activeSession == session, SentWords.same(draft.stringValue, text),
      (draft.currentEditor() as? NSTextView)?.hasMarkedText() != true else { return }
    draftSource = "sent"
    draft.stringValue = ""
    draft.currentEditor()?.string = ""
    turn.stringValue = ""
    updateSend()
  }

  @discardableResult
  func applyVisualPanelSnapshot(_ data: Data, session: String? = nil) throws -> VisualPanelSyncSummary {
    let seen = panelMux.inView, home = panelMux.home(pill: window)
    let summary = try panelMux.applySurfaceGraphSnapshot(
      data: data, session: session, beside: home, orderWindow: home.isVisible)
    if !draft.stringValue.isEmpty {
      draftPanel.changed(from: seen) { panelMux.panel(id: $0) != nil }
      layout()
    }
    return summary
  }

  /// The main window came on screen while the pill is away.
  func presentPanelsBesideMainWindow() {
    let home = panelMux.home(pill: window)
    if home !== window { panelMux.presentWaiting(beside: home, asked: false) }
  }

  /// The panels that go along with a message sent now. A paired Manager takes one panel or none.
  var panelsAlong: PanelsInView? {
    guard delivery == "manager" else { return nil }
    if nativeManagerTarget != nil { return draftPanel.along(inView: panelMux.inView) }
    return panelMux.activeContext().map { .focused(.init(id: $0.panelId, title: $0.title)) }
  }

  /// The same for the person, by title.
  var panelsAlongText: String {
    guard let along = panelsAlong else { return "" }
    let names = along.panels.map { panelMux.panel(id: $0.id) == nil ? $0.title + " (gone)" : $0.title }
    return "With " + names.joined(separator: ", ")
  }

  func stylePanelNote(font: NSFont?) {
    panelNote.font = font
    panelNote.textColor = Ink.lavender
    panelNote.alignment = .right
    panelNote.lineBreakMode = .byTruncatingTail
  }

  /// The note shares the line of the session's name, so it shows only while that name does.
  func showPanelNote(besideOwner: Bool) {
    panelNote.stringValue = besideOwner ? panelsAlongText : ""
    panelNote.isHidden = panelNote.stringValue.isEmpty
    panelNote.toolTip = panelNote.stringValue
  }
}
