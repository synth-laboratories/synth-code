#if SYNTH_NOTEBOOK
import AppKit
import Darwin

/// Only the native, typed research views use these choices. No view can grant
/// itself access, choose a path, launch a run or acquire a standing network grant.
struct NotebookViewRules: Codable, Equatable {
  var readResults = true
  var rememberFilters = true
  var prepareReply = true
  var autoOpen = true
  var askForCitation = true

  var opensResults: Bool { readResults && autoOpen }
  var preparesComparison: Bool { readResults && prepareReply }

  @MainActor
  func applyToRun(_ pane: NSView?) {
    guard !readResults else { return }
    (pane as? NotebookRunInspector)?.removeBaseline()
    (pane as? NotebookComputeInspector)?.removeBaseline()
  }

  static let restricted = Self(readResults: false, rememberFilters: false, prepareReply: false,
                               autoOpen: false, askForCitation: false)
}

/// Local to this app profile. Presets and project exports never include this document.
struct NotebookViewAccess {
  struct Snapshot: Codable, Equatable {
    let revision: UUID?
    let rules: NotebookViewRules
  }

  static let previousChoiceKey = "synth.notebook.local-comparisons.v1"
  private static let bytes = 2048
  let url: URL
  private let initial: NotebookViewRules

  init(root: URL) {
    url = root.appendingPathComponent("research-view-access-v1.json")
    let local = NotebookLocalState(directory: root)
    var rules = NotebookViewRules()
    if let prior = local.data(forKey: Self.previousChoiceKey) {
      rules.autoOpen = prior == Data("open".utf8)
    } else if local.error != nil {
      rules = .restricted
    } else {
      #if !SYNTH_DEVELOPMENT_CONTROL
      rules.autoOpen = !UserDefaults.standard.bool(forKey: "studio.askBeforeLocalViews")
      #endif
    }
    initial = rules
  }

  var current: NotebookViewRules { (try? read().rules) ?? .restricted }

  func read() throws -> Snapshot {
    let fd = Darwin.open(url.path, O_RDONLY | O_CLOEXEC | O_NONBLOCK | O_NOFOLLOW)
    if fd < 0 {
      guard errno == ENOENT else { throw EvidenceError.damaged }
      return Snapshot(revision: nil, rules: initial)
    }
    let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
    defer { try? handle.close() }
    var info = Darwin.stat()
    guard Darwin.fstat(fd, &info) == 0, info.st_mode & S_IFMT == S_IFREG,
          info.st_uid == getuid(), info.st_size > 0, info.st_size <= Self.bytes,
          let bytes = try handle.read(upToCount: Self.bytes + 1), bytes.count == info.st_size,
          let saved = try? JSONDecoder().decode(Snapshot.self, from: bytes), saved.revision != nil
    else { throw EvidenceError.damaged }
    return saved
  }

  func save(_ rules: NotebookViewRules, replacing original: Snapshot) throws {
    let next = Snapshot(revision: UUID(), rules: rules)
    let bytes = try JSONEncoder().encode(next)
    guard bytes.count <= Self.bytes else { throw EvidenceError.capacity }
    var outcome: Result<Void, Error> = .failure(EvidenceError.conflict)
    var error: NSError?
    NSFileCoordinator().coordinate(writingItemAt: url, options: .forReplacing, error: &error) { target in
      outcome = Result {
        guard target == url, try read() == original else { throw EvidenceError.conflict }
        try bytes.write(to: target, options: .atomic)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: target.path)
        guard try read() == next else { throw EvidenceError.damaged }
      }
    }
    if let error { throw error }
    try outcome.get()
  }

  func requireRead(matching expected: Snapshot? = nil) throws -> Snapshot {
    let saved = try read()
    guard saved.rules.readResults, expected == nil || expected == saved else { throw EvidenceError.access }
    return saved
  }

  /// A second window can revoke access while Core is returning the measurements.
  @MainActor
  func checked(_ read: @escaping NotebookEvidenceInspector.Read) -> NotebookEvidenceInspector.Read {
    { thread, source in
      let start = try self.requireRead()
      let sample = try await read(thread, source)
      _ = try self.requireRead(matching: start)
      guard sample.source == source else { throw EvidenceError.changed }
      return sample
    }
  }
}

@MainActor
final class NotebookViewRulesPanel: NSScrollView {
  private final class Page: NSView { override var isFlipped: Bool { true } }
  private let page = Page()
  private let selected = NSSwitch()
  private let filters = NSSwitch()
  private let draft = NSSwitch()
  private let automatic = NSSwitch()
  private let citation = NSPopUpButton()

  init(_ rules: NotebookViewRules, height: CGFloat) {
    let width: CGFloat = 400
    super.init(frame: NSRect(x: 0, y: 0, width: width, height: min(357, max(148, height))))
    hasVerticalScroller = true
    autohidesScrollers = true
    drawsBackground = false
    page.frame = NSRect(x: 0, y: 0, width: width - 18, height: 357)
    documentView = page
    selected.state = rules.readResults ? .on : .off
    filters.state = rules.rememberFilters ? .on : .off
    draft.state = rules.prepareReply ? .on : .off
    automatic.state = rules.autoOpen ? .on : .off
    selected.target = self
    selected.action = #selector(update)
    citation.addItems(withTitles: ["Ask every time", "Off"])
    citation.selectItem(at: rules.askForCitation ? 0 : 1)
    row(0, "Read attached data", "Selected comparison · Read only", selected)
    row(1, "Open automatically", "Approved local results", automatic)
    row(2, "Remember filters", "Stored locally with the thread", filters)
    row(3, "Prepare a reply", "Review required before sending", draft)
    row(4, "Network access", "Citation metadata · arxiv.org", citation)
    row(5, "Edit project files", "No write access", nil)
    row(6, "Start experiments", "Separate run approval", nil)
    update()
  }
  required init?(coder: NSCoder) { nil }

  private func row(_ index: Int, _ title: String, _ detail: String, _ control: NSControl?) {
    let y = CGFloat(index) * 51
    let label = NSTextField(labelWithString: title)
    label.font = .systemFont(ofSize: 13, weight: .medium)
    let note = NSTextField(labelWithString: detail)
    note.font = .systemFont(ofSize: 12)
    note.textColor = .secondaryLabelColor
    let side = page.bounds.width
    let w: CGFloat = control === citation ? 143 : 42
    label.frame = NSRect(x: 0, y: y + 5, width: side - w - 6, height: 19)
    note.frame = NSRect(x: 0, y: y + 24, width: side - w - 6, height: 19)
    page.addSubview(label)
    page.addSubview(note)
    if let control {
      control.frame = NSRect(x: side - w, y: y + 11, width: w, height: 28)
      control.setAccessibilityLabel(title)
      control.setAccessibilityHelp(detail)
      page.addSubview(control)
    } else if let image = NSImage(systemSymbolName: "lock", accessibilityDescription: nil) {
      let icon = NSImageView(image: image)
      icon.frame = NSRect(x: side - 31, y: y + 16, width: 18, height: 18)
      icon.contentTintColor = .secondaryLabelColor
      icon.setAccessibilityElement(false)
      page.addSubview(icon)
    }
    if index != 0 {
      let line = NSBox(frame: NSRect(x: 0, y: y, width: side, height: 1))
      line.boxType = .separator
      page.addSubview(line)
    }
  }

  @objc private func update() { automatic.isEnabled = selected.state == .on }

  var rules: NotebookViewRules {
    NotebookViewRules(readResults: selected.state == .on, rememberFilters: filters.state == .on,
                      prepareReply: draft.state == .on, autoOpen: automatic.state == .on,
                      askForCitation: citation.indexOfSelectedItem == 0)
  }
}

extension NotebookCodingHost {
  func applyViewRules() {
    evidence.applyRules()
    let rules = evidence.access.current
    let pane = controller.workspace.inspectorView
    rules.applyToRun(pane)
    if let view = pane as? NotebookPoolingInspector {
      view.applyRules(rules)
      if !rules.readResults && view.source != nil { hidePooling() }
    }
  }

  func reviewViewRules() {
    guard let desktop, desktop.window.attachedSheet == nil else { return }
    let access = evidence.access
    guard let original = try? access.read() else { desktop.say("View permissions unavailable"); return }
    let editor = NotebookViewRulesPanel(original.rules, height: desktop.window.contentLayoutRect.height - 220)
    let alert = NSAlert()
    alert.messageText = "Access for generated views"
    alert.informativeText = "Comparison and proof explorers · This Mac"
    alert.accessoryView = editor
    alert.addButton(withTitle: "Cancel")
    alert.addButton(withTitle: "Save rules")
    alert.beginSheetModal(for: desktop.window) { [weak self, weak desktop] answer in
      guard answer == .alertSecondButtonReturn, let self else { return }
      defer { self.applyViewRules() }
      do { try access.save(editor.rules, replacing: original) }
      catch EvidenceError.conflict { desktop?.say("View permissions changed in another window") }
      catch { desktop?.say("View permissions unsaved") }
    }
  }
}
#endif
