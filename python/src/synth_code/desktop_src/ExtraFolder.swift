import AppKit

/// The one folder outside the project that Core may write in (`python/synth_code/extra_folder.py`).
struct ExtraFolder: Equatable {
  let name: String, path: String
  /// Why it cannot be used now; empty while it can.
  let fault: String

  init?(_ value: Any?) {
    guard let row = value as? [String: Any], let name = row["name"] as? String, let path = row["path"] as? String else { return nil }
    (self.name, self.path, fault) = (name, path, row["fault"] as? String ?? "")
  }

  /// The person's own answer. A path that an agent named only fills in the words of this question.
  @MainActor static func ask(_ named: String?) -> String? {
    guard var path = named ?? choose("Add folder") else { return nil }
    while true {
      switch question(path).runModal() {
      case .alertSecondButtonReturn: return path
      case .alertThirdButtonReturn: path = choose("Add folder", from: path) ?? path
      default: return nil
      }
    }
  }

  @MainActor static func question(_ path: String) -> Dialog {
    let question = Dialog()
    question.messageText = "Let Core write in this folder?"
    question.informativeText = path
    question.addButton(withTitle: "Cancel")
    question.addButton(withTitle: "Add folder")
    question.addButton(withTitle: "Choose…")
    return question
  }

  @MainActor static func choose(_ title: String, from path: String? = nil) -> String? {
    let picker = NSOpenPanel()
    picker.title = title
    picker.prompt = "Choose"
    picker.canChooseDirectories = true
    picker.canChooseFiles = false
    picker.allowsMultipleSelection = false
    if let path { picker.directoryURL = URL(fileURLWithPath: path, isDirectory: true) }
    return picker.runModal() == .OK ? picker.url?.path : nil
  }
}

/// The closed box that a session works in (`python/synth_code/agent_box.py`).
struct AgentBox: Equatable {
  let words: String, path: String, fault: String
  /// Changed files that are not in the person's folder yet.
  let changes: Int
  let runs: Bool

  init?(_ value: Any?) {
    guard let row = value as? [String: Any], let words = row["words"] as? String, let path = row["path"] as? String else { return nil }
    (self.words, self.path, fault) = (words, path, row["fault"] as? String ?? "")
    changes = row["changes"] as? Int ?? 0
    runs = row["state"] as? String == "running"
  }

  /// In the place of the permissions, which decide nothing in a box.
  var detail: String {
    [words, "copy of " + path, fault, runs ? "Commands run there without asking · no network, no keys" : "",
     changes == 0 ? "" : "\(changes) changed · /box copy"].filter { !$0.isEmpty }.joined(separator: " · ")
  }
}

/// The folder's name in the composer, and the button that takes it back.
@MainActor
final class ExtraFolderChip: NSView {
  private let mark = NSImageView()
  private let label = NSTextField(labelWithString: "")
  private let close: NSButton
  private let remove: () -> Void
  override var isFlipped: Bool { true }

  var folder: ExtraFolder? {
    didSet {
      guard folder != oldValue, let folder else { return }
      let broken = !folder.fault.isEmpty
      label.stringValue = folder.name
      label.textColor = broken ? StateTone.warn.color : WorkspaceType.muted
      mark.contentTintColor = label.textColor
      toolTip = [folder.path, folder.fault].filter { !$0.isEmpty }.joined(separator: " · ")
      setAccessibilityLabel("Extra folder · " + (toolTip ?? ""))
    }
  }

  init(remove: @escaping () -> Void) {
    self.remove = remove
    close = NSButton(title: "", target: nil, action: nil)
    super.init(frame: .zero)
    isHidden = true
    mark.image = NSImage(systemSymbolName: "folder.badge.plus", accessibilityDescription: nil)
    label.font = WorkspaceType.reading(13)
    label.lineBreakMode = .byTruncatingMiddle
    close.isBordered = false
    close.image = NSImage(systemSymbolName: "xmark", accessibilityDescription: "Remove folder")
    close.symbolConfiguration = .init(pointSize: 9, weight: .medium)
    close.contentTintColor = WorkspaceType.muted
    close.toolTip = "Remove folder"
    close.target = self
    close.action = #selector(pressed)
    setAccessibilityElement(true)
    setAccessibilityRole(.group)
    for view in [mark, label, close] { addSubview(view) }
  }

  required init?(coder: NSCoder) { nil }

  /// The least it takes: the mark and the button.
  static let floor: CGFloat = 38

  /// Stands at X in ROOM, and answers how much of it is taken. Without a folder it takes nothing.
  func place(x: CGFloat, y: CGFloat, room: CGFloat, shown: Bool) -> CGFloat {
    isHidden = folder == nil || !shown
    guard !isHidden else { return 0 }
    let words = ceil(label.intrinsicContentSize.width) + 4
    let named = min(words, 120, room - Self.floor)
    label.isHidden = named < min(words, 56)
    let width = Self.floor + (label.isHidden ? 0 : named)
    frame = NSRect(x: x, y: y, width: width, height: 34)
    mark.frame = NSRect(x: 0, y: 9, width: 17, height: 16)
    label.frame = NSRect(x: 19, y: 9, width: max(0, named), height: 18)
    close.frame = NSRect(x: width - 19, y: 5, width: 19, height: 24)
    return width + 4
  }

  @objc private func pressed() { remove() }
}
