import AppKit

/// Everything one swarm shows, as the bridge sends it (`swarm_detail` in `swarm_desktop.py`).
struct SwarmDetail: Equatable {
  struct Worker: Equatable {
    let name: String, status: String, strategy: String, log: String

    init?(_ row: Object) {
      guard let name = row["name"] as? String, let status = row["status"] as? String else { return nil }
      (self.name, self.status) = (name, status)
      strategy = (row["progress"] as? Object)?["strategy"] as? String ?? ""
      log = row["log"] as? String ?? ""
    }
  }
  struct Artifact: Equatable {
    let name: String, text: String
    /// Only Lean's own answer counts as a check. What a worker says of its result does not.
    let checked: Bool

    init?(_ row: Object) {
      guard let name = row["label"] as? String, let text = row["text"] as? String else { return nil }
      (self.name, self.text, checked) = (name, text, row["evidence"] as? String == "lean_accepted")
    }
  }

  let id: String, name: String, status: String, goal: String, payer: String
  let settings: [String], path: [String], figures: [String]
  let artifacts: [Artifact], workers: [Worker]

  init?(_ row: Object) {
    guard let id = row["id"] as? String, let name = row["name"] as? String, let status = row["status"] as? String,
          let payer = (row["payer"] as? Object)?["label"] as? String else { return nil }
    (self.id, self.name, self.status, self.payer) = (id, name, status, payer)
    goal = row["goal"] as? String ?? ""
    let set = row["settings"] as? Object ?? [:]
    settings = ["kind", "harness", "model", "effort"].compactMap { set[$0] as? String }.filter { !$0.isEmpty && $0 != "default" }
    path = (row["state_path"] as? [Object] ?? []).compactMap { $0["state"] as? String }
    let progress = row["progress"] as? Object ?? [:]
    figures = [("nodes", "%@ workers"), ("budget", "%@"), ("cost", "%@"), ("ends_within", "Ends within %@")].compactMap { key, words in
      (progress[key] as? String).map { String(format: words, $0) }
    }
    artifacts = (row["artifacts"] as? [Object] ?? []).compactMap(Artifact.init)
    workers = (row["workers"] as? [Object] ?? []).compactMap(Worker.init)
  }

  var running: Bool { ["Pending", "Running"].contains(status) }
}

/// One swarm: its way, its caps and who pays, its result, and the log of each worker with the newest line last.
@MainActor
final class SwarmDetailView: NSView {
  override var isFlipped: Bool { true }
  typealias Read = @MainActor () async throws -> SwarmDetail

  private(set) var detail: SwarmDetail?
  private let read: Read
  private let stop: Read
  private let title = NSTextField(labelWithString: "Swarm"), about = NSTextField(labelWithString: "")
  private let way = NSTextField(labelWithString: ""), figures = NSTextField(labelWithString: "")
  let note = NSTextField(labelWithString: "")
  private(set) lazy var cancel = Button("Cancel") { [weak self] in self?.run("Cancelling…", self?.stop) }
  let choice = NSPopUpButton(frame: .zero, pullsDown: false)
  private let scroll = NSScrollView()
  let text = NSTextView()

  init(read: @escaping Read, stop: @escaping Read) {
    (self.read, self.stop) = (read, stop)
    super.init(frame: NSRect(x: 0, y: 0, width: 540, height: 460))
    title.font = .systemFont(ofSize: 14, weight: .semibold)
    for field in [title, about, way, figures, note] {
      field.lineBreakMode = .byTruncatingTail
      if field !== title { field.font = .systemFont(ofSize: 12); field.textColor = WorkspaceType.muted }
      addSubview(field)
    }
    way.lineBreakMode = .byTruncatingHead  // The state it is in stands at the end.
    note.alignment = .right
    cancel.isHidden = true
    choice.setAccessibilityLabel("Result or worker")
    (choice.target, choice.action) = (self, #selector(choose))
    text.isEditable = false
    text.drawsBackground = false
    text.font = .monospacedSystemFont(ofSize: 11, weight: .regular)
    text.textColor = WorkspaceType.body
    text.textContainerInset = NSSize(width: 8, height: 8)
    text.autoresizingMask = .width
    text.setAccessibilityIdentifier("swarm.detail.text")
    scroll.hasVerticalScroller = true
    scroll.documentView = text
    for view in [cancel, choice, scroll] as [NSView] { addSubview(view) }
    setAccessibilityElement(true)
    setAccessibilityRole(.group)
    setAccessibilityIdentifier("swarm.detail")
    place()
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { fatalError("Built in code") }

  func refresh() { run("Reading…", read) }

  private func run(_ words: String, _ work: Read?) {
    guard let work else { return }
    note.stringValue = words
    cancel.isEnabled = false
    Task { [weak self] in
      do { let detail = try await work(); self?.show(detail) }
      catch { self?.fail(error) }
    }
  }

  private func fail(_ error: Error) {
    note.stringValue = error.localizedDescription
    cancel.isEnabled = true
  }

  func show(_ detail: SwarmDetail) {
    self.detail = detail
    title.stringValue = detail.name + " · " + detail.status
    title.toolTip = detail.goal
    about.stringValue = (detail.settings + ["Pays: " + detail.payer]).joined(separator: " · ")
    way.stringValue = detail.path.joined(separator: " → ")
    figures.stringValue = detail.figures.joined(separator: " · ")
    note.stringValue = ""
    cancel.isHidden = !detail.running
    cancel.isEnabled = true
    let before = choice.titleOfSelectedItem
    choice.removeAllItems()
    // Two workers can have one name, and a menu keeps only one of two equal titles.
    for words in detail.artifacts.map({ $0.name + " · " + ($0.checked ? "Lean accepted" : "Not checked") })
      + detail.workers.map({ $0.name + " · " + $0.status }) {
      choice.menu?.addItem(withTitle: words, action: nil, keyEquivalent: "")
    }
    if let before, let index = choice.itemTitles.firstIndex(of: before) { choice.selectItem(at: index) }
    choose()
    place()
  }

  @objc private func choose() {
    guard let detail, choice.indexOfSelectedItem >= 0 else { return text.string = "No output yet" }
    let index = choice.indexOfSelectedItem, workers = index - detail.artifacts.count
    let shown = workers < 0 ? detail.artifacts[index].text
      : [detail.workers[workers].strategy, detail.workers[workers].log].filter { !$0.isEmpty }.joined(separator: "\n\n")
    text.string = shown.isEmpty ? "No output yet" : shown
    if workers >= 0 { text.scrollToEndOfDocument(nil) }
  }

  private func place() {
    let inset: CGFloat = 14, width = bounds.width - 2 * inset
    cancel.frame = NSRect(x: bounds.width - inset - 76, y: 10, width: 76, height: 24)
    let end = cancel.isHidden ? bounds.width - inset : cancel.frame.minX - 8
    note.frame = NSRect(x: end - 170, y: 14, width: 170, height: 17)
    title.frame = NSRect(x: inset, y: 12, width: note.frame.minX - inset - 8, height: 19)
    var y: CGFloat = 38
    for field in [about, way, figures] where !field.stringValue.isEmpty {
      field.frame = NSRect(x: inset, y: y, width: width, height: 17)
      y += 21
    }
    choice.frame = NSRect(x: inset, y: y + 2, width: width, height: 26)
    y += 36
    scroll.frame = NSRect(x: inset, y: y, width: width, height: bounds.height - y - inset)
  }
}
