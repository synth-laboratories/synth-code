// What the coding view's own side bar offered for its threads, in the menu bar and on the rows of the one window.
import AppKit

enum NotebookThreadCommand: Equatable {
  case new, find, read, goal, rename, pin, attach, manager, portals
  /// The row with that place in the list, counted from 0.
  case go(Int)

  private static let named: [(code: String, command: Self)] = [
    ("thread/new", .new), ("thread/read", .read), ("thread/goal", .goal), ("thread/find", .find), ("thread/rename", .rename), ("thread/pin", .pin),
    ("thread/attach", .attach), ("thread/manager", .manager), ("thread/portals", .portals),
  ]
  private static let place = "thread/go/"

  init?(code: String) {
    if let known = Self.named.first(where: { $0.code == code }) { self = known.command; return }
    guard code.hasPrefix(Self.place), let index = Int(code.dropFirst(Self.place.count)), index >= 0 else { return nil }
    self = .go(index)
  }

  var code: String {
    if case .go(let index) = self { return Self.place + String(index) }
    return Self.named.first { $0.command == self }?.code ?? ""
  }

  @MainActor
  static func menu(target: AnyObject, action: Selector, panels: @escaping () -> NSMenu?) -> NSMenu {
    let menu = NSMenu(title: "Threads")
    func add(_ title: String, _ command: Self, _ key: String = "", _ modifiers: NSEvent.ModifierFlags = [.command]) {
      let item = menu.addItem(withTitle: title, action: action, keyEquivalent: NotebookApplication.menuKey(key, modifiers))
      item.target = target
      item.representedObject = command.code
      item.keyEquivalentModifierMask = modifiers
    }
    add("New thread", .new, "n")
    add("Search threads", .find, "f", [.command, .shift])
    add("Find in conversation…", .read, "f", [.option, .command])
    add("Goal and plan…", .goal, "g", [.option, .command])
    add("Attach session…", .attach)
    menu.addItem(.separator())
    add("Rename…", .rename)
    add("Toggle pin", .pin, "p", [.command, .shift])
    menu.addItem(.separator())
    add("Manager", .manager)
    add("Portals", .portals)
    menu.addItem(withTitle: "Panels", action: nil, keyEquivalent: "").submenu = PanelsMenu(panels)
    menu.addItem(.separator())
    for index in 0..<9 { add("Thread \(index + 1)", .go(index), String(index + 1)) }
    return menu
  }
}

extension Desktop {
  /// The same command where the coding view has its window to itself.
  func perform(_ command: NotebookThreadCommand) {
    switch command {
    case .new: onNewThread()
    case .find: findThread()
    case .read: findInConversation()
    case .goal: showGoalMenu()
    case .rename: renameCurrentThread()
    case .pin: toggleCurrentPin()
    case .attach: onAttach()
    case .manager: showChat(manager: true)
    case .portals: openPortals()
    case .go(let index): selectThread(at: index)
    }
  }
}

extension NotebookWorkspace {
  func findThread() {
    guard treeEnabled, !editor.hasMarkedText() else { return }
    if projectTree.isHidden { toggleTree() }
    layoutSubtreeIfNeeded()
    projectTree.find()
  }

  /// Gives the coding view WIDTH: all of the window, and a wider window when that is not enough.
  func makeRoomForAgents(_ width: CGFloat) {
    if mode != .agents { setMode(.agents) }
    guard let window, let content = window.contentView else { return }
    // A wider window can bring the side bar back, which takes some of the width again.
    for _ in 0..<2 {
      content.layoutSubtreeIfNeeded()
      let missing = width - agents.frame.width
      guard missing > 0 else { return }
      window.setContentSize(NSSize(width: content.bounds.width + missing, height: content.bounds.height))
    }
  }
}
