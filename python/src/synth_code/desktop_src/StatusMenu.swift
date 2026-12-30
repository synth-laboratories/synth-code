import AppKit

/// What the menu bar menu offers for one state of the app. What waits for the owner stands first, the rest by what
/// it acts on, so the first level stays short however many sessions there are.
enum StatusMenu {
  enum Command: Equatable, Sendable {
    case decide, openApp, pill
    case session(Destination)
    case newSession, meteredSession, attachProject, sessionList, stopReview, detach
    case panels, hiddenPanels, reviewSelection
    case settings, plugins, usage, projectContext, update, commandLine, connections, notifications
    case quit
  }

  struct State {
    struct Session { let name: String, destination: Destination, current: Bool }
    struct Update { let version, address: String }
    struct CommandLineTool { let words: String, managed: Bool }

    var waiting = 0
    var pillShown = false
    var shortcut: String?
    var sessions = [Session]()
    var attached = false
    /// Whether the session list is open. None: this app has no agents to list.
    var sessionList: Bool?
    var panelsHidden = false
    var somePanelsClosed = false
    var update: Update?
    var commandLine = CommandLineTool(words: "", managed: true)
    /// Whether connections are remembered. None: a rule decides it, not the owner.
    var remembers: Bool?
    var projectContext = false
    var notifications = true
  }

  struct Entry: Equatable, Sendable {
    enum Kind: Equatable, Sendable { case command(Command), fact, group([Entry]), line }
    let title: String
    let kind: Kind
    var symbol: String?
    /// The key with Command, or the global shortcut's own words.
    var key = "", shortcut: String?
    var checked = false, enabled = true
    var help: String?

    static let line = Entry(title: "", kind: .line)
  }

  /// A menu grows to its longest entry. A longer name is cut here and stands whole in its tooltip.
  private static let nameLength = 44

  static func entries(_ state: State) -> [Entry] {
    let first: [Entry] = state.waiting == 0 ? [] : [
      Entry(title: "\(AgentState.needsYou.word) · \(state.waiting)", kind: .command(.decide), symbol: AgentState.needsYou.symbol),
      .line,
    ]
    return first + [
      Entry(title: "Open Synth Code", kind: .command(.openApp), key: "0"),
      Entry(title: state.pillShown ? "Hide pill" : "Show pill", kind: .command(.pill), shortcut: state.pillShown ? nil : state.shortcut),
      .line,
      Entry(title: "Sessions", kind: .group(sessions(state))),
      Entry(title: "Panels", kind: .group(panels(state))),
      Entry(title: ["Settings", state.update.map { "Update \($0.version)" }].compactMap { $0 }.joined(separator: " · "),
            kind: .group(settings(state))),
      .line,
      Entry(title: "Quit Synth Code", kind: .command(.quit), key: "q"),
    ]
  }

  private static func sessions(_ state: State) -> [Entry] {
    let open = state.sessions.map { session in
      let short = session.name.count > nameLength ? session.name.prefix(nameLength).trimmingCharacters(in: .whitespaces) + "…" : session.name
      return Entry(title: short, kind: .command(.session(session.destination)), checked: session.current,
                   help: short == session.name ? nil : session.name)
    }
    return open + (open.isEmpty ? [] : [.line]) + [
      Entry(title: "New local session", kind: .command(.newSession)),
      Entry(title: "New metered session…", kind: .command(.meteredSession)),
      Entry(title: "Attach project…", kind: .command(.attachProject)),
      .line,
    ] + (state.sessionList.map { [Entry(title: $0 ? "Hide sessions" : "Show sessions", kind: .command(.sessionList))] } ?? []) + [
      Entry(title: "Stop review…", kind: .command(.stopReview), enabled: state.attached),
      Entry(title: "Detach", kind: .command(.detach), enabled: state.attached),
    ]
  }

  private static func panels(_ state: State) -> [Entry] {
    [Entry(title: state.panelsHidden ? "Show panels" : "Hide panels", kind: .command(.panels))]
      + (!state.panelsHidden && state.somePanelsClosed ? [Entry(title: "Show hidden panels", kind: .command(.hiddenPanels))] : [])
      + [Entry(title: "Review selection", kind: .command(.reviewSelection))]
  }

  private static func settings(_ state: State) -> [Entry] {
    let tool = state.commandLine
    return (state.update.map {
      [Entry(title: "Update \($0.version)", kind: .command(.update), help: $0.address), .line]
    } ?? []) + [
      Entry(title: "All settings…", kind: .command(.settings), key: ","),
      Entry(title: "Plugins…", kind: .command(.plugins)),
      Entry(title: "Access and usage", kind: .command(.usage)),
    ] + (state.projectContext ? [Entry(title: "Project context…", kind: .command(.projectContext))] : []) + [
      .line,
      Entry(title: "Notifications", kind: .command(.notifications), checked: state.notifications),
      Entry(title: tool.words, kind: tool.managed ? .fact : .command(.commandLine)),
    ] + (state.remembers.map {
      [Entry(title: $0 ? "Forget saved connections" : "Remember connections", kind: .command(.connections))]
    } ?? [])
  }
}

/// The native menu of those entries, read again each time it opens.
@MainActor
final class StatusMenuPresenter: NSObject, NSMenuDelegate {
  private final class Item: NSMenuItem { var command: StatusMenu.Command? }
  let menu = NSMenu()
  private let state: () -> StatusMenu.State
  private let perform: (StatusMenu.Command) -> Void
  private var open = false

  init(state: @escaping () -> StatusMenu.State, perform: @escaping (StatusMenu.Command) -> Void) {
    self.state = state
    self.perform = perform
    super.init()
    menu.delegate = self
  }

  /// An open menu keeps its entries: none moves under the pointer.
  func refresh() {
    guard !open else { return }
    fill(menu, StatusMenu.entries(state()))
  }

  func menuNeedsUpdate(_ menu: NSMenu) { refresh() }
  func menuWillOpen(_ menu: NSMenu) { open = true }
  func menuDidClose(_ menu: NSMenu) { open = false }

  private func fill(_ menu: NSMenu, _ entries: [StatusMenu.Entry]) {
    menu.autoenablesItems = false
    menu.removeAllItems()
    for entry in entries {
      guard entry.kind != .line else { menu.addItem(.separator()); continue }
      let item = Item(title: entry.title, action: nil, keyEquivalent: entry.key)
      item.isEnabled = entry.enabled && entry.kind != .fact
      item.state = entry.checked ? .on : .off
      item.toolTip = entry.help
      item.badge = entry.shortcut.map(NSMenuItemBadge.init(string:))
      item.image = entry.symbol.flatMap { NSImage(systemSymbolName: $0, accessibilityDescription: nil) }
      switch entry.kind {
      case .command(let command):
        item.command = command
        item.target = self
        item.action = #selector(chosen(_:))
      case .group(let entries):
        let group = NSMenu(title: entry.title)
        fill(group, entries)
        item.submenu = group
      case .fact, .line: break
      }
      menu.addItem(item)
    }
  }

  @objc private func chosen(_ item: NSMenuItem) {
    if let command = (item as? Item)?.command { perform(command) }
  }
}
