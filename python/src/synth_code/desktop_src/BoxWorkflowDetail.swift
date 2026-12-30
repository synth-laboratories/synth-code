import AppKit

/// Everything one containerized proof workflow shows, as the bridge sends it
/// (`to_desktop_detail` in `box_workflow.py`).
struct BoxWorkflowDetail: Equatable {
  struct Stage: Equatable {
    let id: String
    let label: String
    let state: String

    init?(_ row: Object) {
      guard let id = row["id"] as? String, !id.isEmpty,
            let label = row["label"] as? String, !label.isEmpty,
            let state = row["state"] as? String, !state.isEmpty else { return nil }
      self.id = id
      self.label = label
      self.state = state
    }
  }

  struct ChangedFile: Equatable {
    let path: String
    let kind: String
    let bytes: Int?
    let executable: Bool
    let fit: String
    let why: String?

    init?(_ row: Object) {
      guard let path = row["path"] as? String, !path.isEmpty else { return nil }
      self.path = path
      kind = (row["kind"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? "changed"
      bytes = BoxWorkflowDetail.intValue(row["bytes"])
      executable = row["executable"] as? Bool ?? false
      fit = (row["fit"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? "ready"
      why = (row["why"] as? String).flatMap { $0.isEmpty ? nil : $0 }
    }

    var badge: String {
      switch kind {
      case "added": return "+"
      case "deleted": return "-"
      default: return "M"
      }
    }

    var summaryLine: String {
      var meta = [kind, fit]
      if let bytes { meta.append(BoxWorkflowDetail.formatBytes(bytes)) }
      if executable { meta.append("exec") }
      if let why, !why.isEmpty { meta.append(why) }
      return "[\(badge)] \(path)  (\(meta.joined(separator: " · ")))"
    }
  }

  let id: String
  let name: String
  let agent: String
  let model: String
  let state: String
  let status: String
  let running: Bool
  let image: String
  let imageShort: String
  let stagePath: [String]
  let stages: [Stage]
  let filesChanged: Int
  let elapsedSeconds: Double?
  let stagesDone: Int
  let stagesTotal: Int
  let security: [String: String]
  let changedPaths: [String]
  let fault: String?
  let files: [ChangedFile]
  let said: String
  let diff: String

  init?(_ row: Object) {
    guard let id = row["id"] as? String, !id.isEmpty,
          let name = row["name"] as? String,
          let status = row["status"] as? String else { return nil }
    self.id = id
    self.name = name
    self.status = status
    agent = row["agent"] as? String ?? ""
    model = row["model"] as? String ?? ""
    state = row["state"] as? String ?? ""
    running = (row["running"] as? Bool) ?? (state == "working")
    image = row["image"] as? String ?? ""
    imageShort = row["image_short"] as? String ?? ""
    stagePath = row["stage_path"] as? [String] ?? []
    stages = (row["stages"] as? [Object] ?? []).compactMap(Stage.init)
    let figures = row["figures"] as? Object ?? [:]
    filesChanged = Self.intValue(figures["files_changed"]) ?? Self.intValue(row["files_changed"]) ?? 0
    elapsedSeconds = Self.doubleValue(figures["elapsed_s"]) ?? Self.doubleValue(row["elapsed_s"])
    stagesDone = Self.intValue(figures["stages_done"]) ?? stages.filter { $0.state == "done" }.count
    stagesTotal = Self.intValue(figures["stages_total"]) ?? stages.count
    security = (row["security"] as? Object ?? [:]).compactMapValues { $0 as? String }
    changedPaths = row["changed_paths"] as? [String] ?? []
    fault = (row["fault"] as? String).flatMap { $0.isEmpty ? nil : $0 }
    files = (row["files"] as? [Object] ?? []).compactMap(ChangedFile.init)
    said = row["said"] as? String ?? ""
    diff = row["diff"] as? String ?? ""
  }

  var isolationLine: String {
    var parts = [String]()
    if let network = security["network"], !network.isEmpty {
      parts.append(network == "none" ? "No network" : "Network: \(network)")
    }
    if let rootfs = security["rootfs"], !rootfs.isEmpty {
      parts.append(rootfs == "read-only" ? "Read-only rootfs" : "Rootfs: \(rootfs)")
    }
    if let keyMode = security["key_mode"], !keyMode.isEmpty {
      parts.append(keyMode == "stand-in" ? "Stand-in key" : "Key: \(keyMode)")
    }
    if !imageShort.isEmpty {
      parts.append(imageShort)
    }
    if let elapsed = elapsedSeconds {
      parts.append(Self.formatElapsed(elapsed))
    }
    parts.append("\(filesChanged) " + (filesChanged == 1 ? "file" : "files"))
    return parts.joined(separator: " · ")
  }

  var changesSummaryText: String {
    if !files.isEmpty {
      return files.map(\.summaryLine).joined(separator: "\n")
    }
    if !changedPaths.isEmpty {
      return changedPaths.map { "[M] \($0)" }.joined(separator: "\n")
    }
    return "No changes"
  }

  func diffSection(for path: String) -> String? {
    guard !diff.isEmpty else { return nil }
    let targetOld = "--- workspace/\(path)"
    let targetNew = "+++ box/\(path)"
    let lines = diff.split(separator: "\n", omittingEmptySubsequences: false).map(String.init)
    var chunks = [[String]]()
    var current = [String]()
    for line in lines {
      if line.hasPrefix("--- "), !current.isEmpty {
        chunks.append(current)
        current = []
      }
      current.append(line)
    }
    if !current.isEmpty { chunks.append(current) }
    for chunk in chunks where chunk.contains(targetOld) || chunk.contains(targetNew) {
      let joined = chunk.joined(separator: "\n").trimmingCharacters(in: .whitespacesAndNewlines)
      if !joined.isEmpty { return joined }
    }
    return nil
  }

  private static func isBool(_ value: Any?) -> Bool {
    guard let number = value as? NSNumber else { return false }
    return CFGetTypeID(number) == CFBooleanGetTypeID()
  }

  private static func intValue(_ value: Any?) -> Int? {
    if isBool(value) { return nil }
    return (value as? NSNumber)?.intValue
  }

  private static func doubleValue(_ value: Any?) -> Double? {
    if isBool(value) { return nil }
    return (value as? NSNumber)?.doubleValue
  }

  static func formatElapsed(_ seconds: Double) -> String {
    let clamped = max(0, seconds)
    if clamped < 1 { return String(format: "%.1fs", clamped) }
    let whole = Int(clamped.rounded())
    if whole < 60 { return "\(whole)s" }
    if whole < 3600 { return "\(whole / 60)m \(whole % 60)s" }
    return "\(whole / 3600)h \(whole / 60 % 60)m"
  }

  static func formatBytes(_ bytes: Int) -> String {
    if bytes < 1024 { return "\(bytes) B" }
    if bytes < 1024 * 1024 { return String(format: "%.1f KB", Double(bytes) / 1024) }
    return String(format: "%.1f MB", Double(bytes) / (1024 * 1024))
  }
}

/// Visual stage pill strip: `✓ Planned → ✓ Boxed → ● Running → Changes → Copied`.
@MainActor
private final class BoxStagePipelineView: NSView {
  override var isFlipped: Bool { true }

  var stages = [BoxWorkflowDetail.Stage]() {
    didSet {
      guard stages != oldValue else { return }
      let summary = stages.map { "\($0.label) \($0.state)" }.joined(separator: ", ")
      setAccessibilityLabel(summary.isEmpty ? "Stages" : "Stages: " + summary)
      needsDisplay = true
    }
  }

  override init(frame: NSRect) {
    super.init(frame: frame)
    setAccessibilityElement(true)
    setAccessibilityRole(.group)
    setAccessibilityLabel("Stages")
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { fatalError("Built in code") }

  private static func style(for state: String) -> (prefix: String, ink: NSColor, fill: NSColor, border: NSColor, weight: NSFont.Weight) {
    switch state {
    case "done":
      let c = StateTone.ok.color
      return ("✓ ", c, c.withAlphaComponent(0.12), c.withAlphaComponent(0.35), .medium)
    case "active":
      let c = StateTone.accent.color
      return ("● ", c, c.withAlphaComponent(0.14), c.withAlphaComponent(0.50), .semibold)
    case "failed":
      let c = StateTone.err.color
      return ("✕ ", c, c.withAlphaComponent(0.14), c.withAlphaComponent(0.45), .semibold)
    case "stopped":
      let c = StateTone.warn.color
      return ("■ ", c, c.withAlphaComponent(0.14), c.withAlphaComponent(0.45), .medium)
    default:
      let c = WorkspaceType.muted
      return ("", c, WorkspaceType.edge.withAlphaComponent(0.08), WorkspaceType.edge.withAlphaComponent(0.28), .regular)
    }
  }

  override func draw(_ dirtyRect: NSRect) {
    guard !stages.isEmpty else { return }
    let pillHeight: CGFloat = 22
    let pillY = floor((bounds.height - pillHeight) / 2)
    let padX: CGFloat = 7
    let arrowAttrs: [NSAttributedString.Key: Any] = [
      .font: NSFont.systemFont(ofSize: 11, weight: .regular),
      .foregroundColor: WorkspaceType.muted,
    ]
    let arrow = NSAttributedString(string: "→", attributes: arrowAttrs)
    let arrowSize = arrow.size()
    var x: CGFloat = 0

    for (index, stage) in stages.enumerated() {
      if index > 0 {
        let arrowX = x + 4
        if arrowX + arrowSize.width <= bounds.width {
          arrow.draw(at: NSPoint(x: arrowX, y: pillY + floor((pillHeight - arrowSize.height) / 2)))
        }
        x += arrowSize.width + 8
      }
      let spec = Self.style(for: stage.state)
      let attrs: [NSAttributedString.Key: Any] = [
        .font: NSFont.systemFont(ofSize: 11, weight: spec.weight),
        .foregroundColor: spec.ink,
      ]
      let title = NSAttributedString(string: spec.prefix + stage.label, attributes: attrs)
      let size = title.size()
      let pillWidth = min(ceil(size.width) + padX * 2, max(0, bounds.width - x))
      guard pillWidth > 12 else { break }
      let rect = NSRect(x: x, y: pillY, width: pillWidth, height: pillHeight).insetBy(dx: 0.5, dy: 0.5)
      let path = NSBezierPath(roundedRect: rect, xRadius: 6, yRadius: 6)
      Ink.fill(path, spec.fill)
      Ink.line(path, spec.border, 1)
      let textRect = NSRect(
        x: x + padX,
        y: pillY + floor((pillHeight - size.height) / 2),
        width: max(0, pillWidth - padX * 2),
        height: ceil(size.height)
      )
      title.draw(in: textRect)
      x += pillWidth
    }
  }
}

/// One containerized proof workflow: stage pipeline, isolation facts, output, changed files, and unified diff.
@MainActor
final class BoxWorkflowDetailView: NSView {
  override var isFlipped: Bool { true }
  typealias Read = @MainActor () async throws -> BoxWorkflowDetail
  typealias ReadFile = @MainActor (_ path: String) async throws -> String

  private enum Selection: Equatable {
    case output
    case changes
    case diff
    case file(String)
  }

  private(set) var detail: BoxWorkflowDetail?
  private let read: Read
  private let stop: Read
  private let readFile: ReadFile?
  private var fileDiffCache = [String: String]()
  private var fileRequestID = 0
  private var selections = [Selection]()

  private let title = NSTextField(labelWithString: "Box Workflow")
  private let pipeline = BoxStagePipelineView()
  private let isolation = NSTextField(labelWithString: "")
  private let faultLabel = NSTextField(labelWithString: "")
  let note = NSTextField(labelWithString: "")
  private(set) lazy var refreshButton = Button("Refresh") { [weak self] in self?.refresh() }
  private(set) lazy var stopButton = Button("Stop") { [weak self] in self?.run("Stopping…", self?.stop) }
  let choice = NSPopUpButton(frame: .zero, pullsDown: false)
  private let scroll = NSScrollView()
  let text = NSTextView()

  init(read: @escaping Read, stop: @escaping Read, readFile: ReadFile? = nil) {
    (self.read, self.stop, self.readFile) = (read, stop, readFile)
    super.init(frame: NSRect(x: 0, y: 0, width: 580, height: 480))
    title.font = .systemFont(ofSize: 14, weight: .semibold)
    title.textColor = WorkspaceType.body
    for field in [title, isolation, faultLabel, note] {
      field.lineBreakMode = .byTruncatingTail
      if field !== title {
        field.font = .systemFont(ofSize: 12)
        field.textColor = WorkspaceType.muted
      }
      addSubview(field)
    }
    faultLabel.font = .systemFont(ofSize: 12, weight: .medium)
    faultLabel.isHidden = true
    note.alignment = .right

    stopButton.isHidden = true
    stopButton.identifier = .init("box_workflow.detail.stop")
    stopButton.setAccessibilityIdentifier("box_workflow.detail.stop")
    stopButton.setAccessibilityLabel("Stop workflow")
    refreshButton.setAccessibilityLabel("Refresh workflow")

    choice.setAccessibilityLabel("Workflow section")
    (choice.target, choice.action) = (self, #selector(choose))

    text.isEditable = false
    text.drawsBackground = false
    text.font = .monospacedSystemFont(ofSize: 11, weight: .regular)
    text.textColor = WorkspaceType.body
    text.textContainerInset = NSSize(width: 8, height: 8)
    text.autoresizingMask = .width
    text.setAccessibilityIdentifier("box_workflow.detail.text")
    scroll.hasVerticalScroller = true
    scroll.documentView = text

    for view in [pipeline, refreshButton, stopButton, choice, scroll] as [NSView] {
      addSubview(view)
    }
    setAccessibilityElement(true)
    setAccessibilityRole(.group)
    setAccessibilityIdentifier("box_workflow.detail")
    place()
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { fatalError("Built in code") }

  override func resizeSubviews(withOldSize oldSize: NSSize) {
    super.resizeSubviews(withOldSize: oldSize)
    place()
  }

  func refresh() { run("Reading…", read) }

  private func run(_ words: String, _ work: Read?) {
    guard let work else { return }
    note.stringValue = words
    refreshButton.isEnabled = false
    stopButton.isEnabled = false
    place()
    Task { [weak self] in
      do {
        let next = try await work()
        self?.fileDiffCache.removeAll()
        self?.show(next)
      } catch {
        self?.fail(error)
      }
    }
  }

  private func fail(_ error: Error) {
    note.stringValue = error.localizedDescription
    refreshButton.isEnabled = true
    stopButton.isEnabled = true
    place()
  }

  func show(_ detail: BoxWorkflowDetail) {
    let previousSelection: Selection? =
      choice.indexOfSelectedItem >= 0 && choice.indexOfSelectedItem < selections.count
      ? selections[choice.indexOfSelectedItem]
      : nil
    self.detail = detail
    title.stringValue = detail.name + " · " + detail.status
    title.toolTip = detail.image.isEmpty ? detail.name : detail.image
    pipeline.stages = detail.stages
    pipeline.isHidden = detail.stages.isEmpty
    isolation.stringValue = detail.isolationLine
    isolation.toolTip = detail.image.isEmpty ? detail.isolationLine : detail.image

    if let fault = detail.fault, !fault.isEmpty {
      faultLabel.stringValue = "Fault: " + fault
      faultLabel.textColor = detail.state == "stopped" ? StateTone.warn.color : StateTone.err.color
      faultLabel.toolTip = fault
      faultLabel.isHidden = false
    } else {
      faultLabel.stringValue = ""
      faultLabel.isHidden = true
    }

    note.stringValue = ""
    refreshButton.isEnabled = true
    stopButton.isHidden = !detail.running
    stopButton.isEnabled = true

    choice.removeAllItems()
    selections.removeAll()
    let items: [(String, Selection)] = [
      ("Output", .output),
      ("Changes (\(detail.filesChanged))", .changes),
      ("Diff", .diff),
    ] + detail.files.map { file in
      ("\(file.path) · \(file.kind) · \(file.fit)", .file(file.path))
    }
    for (label, sel) in items {
      choice.menu?.addItem(withTitle: label, action: nil, keyEquivalent: "")
      selections.append(sel)
    }
    if let previousSelection, let index = selections.firstIndex(of: previousSelection) {
      choice.selectItem(at: index)
    } else if !selections.isEmpty {
      choice.selectItem(at: 0)
    }
    choose()
    place()
  }

  @objc private func choose() {
    guard let detail, choice.indexOfSelectedItem >= 0, choice.indexOfSelectedItem < selections.count else {
      text.string = "No output"
      return
    }
    fileRequestID += 1
    let selection = selections[choice.indexOfSelectedItem]
    switch selection {
    case .output:
      text.string = detail.said.isEmpty ? "No output" : detail.said
    case .changes:
      text.string = detail.changesSummaryText
    case .diff:
      text.string = detail.diff.isEmpty ? "No diff" : detail.diff
    case .file(let path):
      let header = detail.files.first(where: { $0.path == path })?.summaryLine ?? path
      if let cached = fileDiffCache[path] {
        text.string = cached.isEmpty ? header + "\n\nNo diff" : header + "\n\n" + cached
        return
      }
      if let section = detail.diffSection(for: path) {
        fileDiffCache[path] = section
        text.string = header + "\n\n" + section
        return
      }
      guard let readFile else {
        text.string = header + "\n\nNo diff"
        return
      }
      text.string = header + "\n\nLoading…"
      let request = fileRequestID
      Task { [weak self] in
        do {
          let fetched = try await readFile(path)
          guard let self, self.fileRequestID == request else { return }
          self.fileDiffCache[path] = fetched
          self.text.string = fetched.isEmpty ? header + "\n\nNo diff" : header + "\n\n" + fetched
        } catch {
          guard let self, self.fileRequestID == request else { return }
          self.text.string = header + "\n\nNo diff"
        }
      }
    }
  }

  private func place() {
    let inset: CGFloat = 14
    let width = max(0, bounds.width - 2 * inset)
    var right = bounds.width - inset
    if !stopButton.isHidden {
      stopButton.frame = NSRect(x: right - 64, y: 10, width: 64, height: 24)
      right = stopButton.frame.minX - 8
    }
    refreshButton.frame = NSRect(x: right - 72, y: 10, width: 72, height: 24)
    right = refreshButton.frame.minX - 8
    if !note.stringValue.isEmpty {
      let noteWidth = min(130, max(60, ceil(note.intrinsicContentSize.width) + 4))
      note.frame = NSRect(x: right - noteWidth, y: 14, width: noteWidth, height: 17)
      right = note.frame.minX - 8
    } else {
      note.frame = .zero
    }
    title.frame = NSRect(x: inset, y: 12, width: max(0, right - inset), height: 19)

    var y: CGFloat = 40
    if !pipeline.isHidden {
      pipeline.frame = NSRect(x: inset, y: y, width: width, height: 24)
      y += 30
    }
    if !isolation.stringValue.isEmpty {
      isolation.frame = NSRect(x: inset, y: y, width: width, height: 17)
      y += 22
    } else {
      isolation.frame = .zero
    }
    if !faultLabel.isHidden {
      faultLabel.frame = NSRect(x: inset, y: y, width: width, height: 17)
      y += 22
    } else {
      faultLabel.frame = .zero
    }
    choice.frame = NSRect(x: inset, y: y + 2, width: width, height: 26)
    y += 36
    scroll.frame = NSRect(x: inset, y: y, width: width, height: max(60, bounds.height - y - inset))
  }
}
