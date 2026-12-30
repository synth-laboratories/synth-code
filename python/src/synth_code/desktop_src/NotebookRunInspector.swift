#if SYNTH_NOTEBOOK
import AppKit

/// Values on the foundation sheet. Larger gaps are kept distinct from control corners.
enum NotebookStudioScale {
  static let spacing: [CGFloat] = [4, 8, 12, 16, 24, 32, 48, 64]
  static let corners: [CGFloat] = [4, 8, 10, 12, 16, 20]
  static let border: CGFloat = 1
  static let pageInset = spacing[6]
  static let column: CGFloat = 570

  static func runWidth(_ width: CGFloat, rail: CGFloat) -> CGFloat {
    if width < 1100 { return width }
    let available = max(0, width - rail)
    return min(max(0, available - 386), (available * 0.577).rounded(.toNearestOrAwayFromZero))
  }
}

/// The inspector captures this value once, before any result or follow-up can replace its source.
struct NotebookRunContext: Equatable {
  let question: String
  private(set) var baseline: String?

  mutating func removeBaseline() { baseline = nil }

  init?(messages: [Desktop.Message], opening: String?, goal: String?, selected: EvidenceSource?) {
    let first = messages.first { $0.role == .user && $0.delivery == nil && !$0.queued }
    let truncated = messages.contains(where: \.earlierOmitted)
    let candidates = [goal, opening, truncated ? nil : (first?.whole ?? first?.text)]
    let words = candidates.compactMap { entry -> String? in
      guard let entry else { return nil }
      let question = entry.components(separatedBy: "\n\nAttachment · ").first ?? ""
      let text = question.trimmingCharacters(in: .whitespacesAndNewlines)
      return text.isEmpty ? nil : String(text.prefix(512))
    }
    guard let title = words.first else { return nil }
    question = title
    // Only the thread inspector can select a comparison. A newer visible
    // result must not replace a saved selection outside the transcript slice.
    guard let selected, selected.valid else { return }
    let reference = messages.last { EvidenceSource($0) == selected }
    let names = selected.baseline + " / " + selected.candidate
    let summary = reference?.comparison?.means ?? names
    baseline = "Baseline #\(selected.sequence) · \(summary) · \(selected.count) pairs"
  }
}

/// A readout for a single reviewed run. A heartbeat can describe local output without
/// claiming completed trials, an estimated charge or a successful result.
@MainActor
final class NotebookRunInspector: NSView, NotebookRunPresentation {
  override var isFlipped: Bool { true }
  let actionID: String
  let digest: String
  var onClose: (() -> Void)?
  var onResults: (() -> Void)?
  var onCancel: (() -> Void)?
  var onObserve: (() -> Void)?
  var isCompact = false { didSet { if oldValue != isCompact { needsLayout = true } } }
  private let heading = NSTextField(labelWithString: "")
  private let name = NSTextField(labelWithString: "")
  private let subtitle = NSTextField(labelWithString: "")
  private let progress = NSTextField(labelWithString: "")
  private let titles = ["Output", "Elapsed", "Provider charge"].map { NSTextField(labelWithString: $0) }
  private let values = (0..<3).map { _ in NSTextField(labelWithString: "—") }
  private let pinned = NSTextField(labelWithString: "PINNED QUESTION")
  private let question = NSTextField(wrappingLabelWithString: "")
  private let detail = NSTextField(labelWithString: "")
  private let project = NSTextField(labelWithString: "")
  private let scope = NSTextField(labelWithString: "")
  private let log = NSTextView()
  private let scroll = NSScrollView()
  private let inspect = NSButton()
  private let cancel = NSButton()
  private let close = NSButton()
  private var terminal = false
  private var cancelling = false
  private var showingLogs = false
  private var fraction: CGFloat?
  private var bar = NSRect.zero
  private var card = NSRect.zero
  private var footer = NSRect.zero
  private var rules = [NSRect]()
  private var seen: Double = 0
  nonisolated(unsafe) private var timer: Timer?
  private var observing = false
  private var misses = 0

  init?(params: NotebookObject, project: String, context: NotebookRunContext?) {
    guard let id = params["action_id"] as? String, !id.isEmpty,
          let digest = params["approval_digest"] as? String, digest.utf8.count == 64,
          digest.utf8.allSatisfy({ "0123456789abcdef".utf8.contains($0) }),
          let code = params["code_path"] as? String, !code.isEmpty else { return nil }
    let title = URL(fileURLWithPath: code).lastPathComponent
    actionID = id
    self.digest = digest
    super.init(frame: .zero)
    setAccessibilityIdentifier("experiment.inspector")
    let labels = [heading, name, subtitle, progress, pinned, self.question, detail, self.project, scope] + titles + values
    for label in labels {
      label.lineBreakMode = .byTruncatingTail
      label.font = .systemFont(ofSize: 14, weight: .medium)
      label.textColor = NotebookWorkspace.quiet
      addSubview(label)
    }
    for label in [heading, pinned] { label.font = .monospacedSystemFont(ofSize: 11, weight: .medium) }
    for label in [name, progress, self.question] + titles { label.textColor = NotebookWorkspace.text }
    for label in titles { label.font = .systemFont(ofSize: 15, weight: .medium) }
    for label in values { label.alignment = .right }
    name.font = .systemFont(ofSize: 30, weight: .semibold)
    subtitle.font = .systemFont(ofSize: 16)
    progress.font = .systemFont(ofSize: 19, weight: .semibold)
    self.question.font = .systemFont(ofSize: 18, weight: .semibold)
    self.question.maximumNumberOfLines = 2
    scope.alignment = .right
    heading.stringValue = "EXPERIMENT   /   " + id
    heading.toolTip = digest
    name.stringValue = title
    name.toolTip = title
    subtitle.stringValue = "Waiting for local worker"
    progress.stringValue = "Awaiting confirmation"
    pinned.stringValue = context == nil ? "REVIEWED INPUT" : "PINNED QUESTION"
    question.stringValue = context?.question ?? title
    question.toolTip = question.stringValue
    detail.setAccessibilityIdentifier("experiment.reference")
    setReference(context?.baseline)
    self.project.stringValue = URL(fileURLWithPath: project).lastPathComponent
    scope.stringValue = "Local CPU"
    values[2].stringValue = "None"
    for (button, text, selector) in [(inspect, "Inspect logs", #selector(toggleLogs)),
                                     (cancel, "Cancel run", #selector(stopRun)),
                                     (close, "Open transcript", #selector(closePanel))] {
      button.title = text
      button.font = .systemFont(ofSize: 14, weight: .semibold)
      button.isBordered = false
      button.target = self
      button.action = selector
      button.setAccessibilityIdentifier("experiment." + text.lowercased().replacingOccurrences(of: " ", with: "."))
      addSubview(button)
    }
    log.isEditable = false
    log.isSelectable = true
    log.isVerticallyResizable = true
    log.textContainer?.widthTracksTextView = true
    log.font = .monospacedSystemFont(ofSize: 13, weight: .regular)
    log.setAccessibilityLabel("Recent output")
    scroll.hasVerticalScroller = true
    scroll.documentView = log
    scroll.isHidden = true
    addSubview(scroll)
    restyle()
  }

  private func setReference(_ baseline: String?) {
    detail.stringValue = baseline ?? ("Reviewed inputs · " + String(digest.prefix(12)))
    detail.toolTip = detail.stringValue
    detail.setAccessibilityLabel(detail.stringValue)
  }

  func removeBaseline() { setReference(nil) }

  deinit { timer?.invalidate() }

  @available(*, unavailable)
  required init?(coder: NSCoder) { nil }

  private func restyle() {
    inspect.contentTintColor = NotebookWorkspace.onInk
    cancel.contentTintColor = NotebookWorkspace.text
    close.contentTintColor = NotebookWorkspace.ink
    values[0].textColor = NotebookWorkspace.ink
    needsDisplay = true
  }

  override func viewDidChangeEffectiveAppearance() {
    super.viewDidChangeEffectiveAppearance()
    restyle()
  }

  override func viewDidMoveToWindow() {
    super.viewDidMoveToWindow()
    stopObserving()
    guard window != nil, onObserve != nil, !terminal else { return }
    let tick = Timer(timeInterval: 2.2, repeats: true) { [weak self] _ in
      MainActor.assumeIsolated { self?.observe() }
    }
    timer = tick
    RunLoop.main.add(tick, forMode: .common)
  }

  private func observe() {
    guard !terminal, window != nil, !isHiddenOrHasHiddenAncestor, !observing, let onObserve else { return }
    observing = true
    onObserve()
  }

  func stopObserving() {
    timer?.invalidate()
    timer = nil
    observing = false
  }

  func unavailable() {
    observing = false
    guard !terminal else { return }
    misses += 1
    if misses >= 3 {
      subtitle.stringValue = "Worker unconfirmed"
      progress.stringValue = "Status unavailable"
      fraction = nil
      needsDisplay = true
    }
  }

  static func terminalTitle(for status: String) -> String? {
    switch status {
    case "succeeded": "Succeeded"
    case "failed": "Failed"
    case "cancelled": "Cancelled"
    case "timed_out": "Timed out"
    case "output_limit": "Output limit reached"
    case "output_files_limit": "File limit reached"
    case "output_files_failed": "Output files unavailable"
    case "environment_changed": "Environment changed"
    case "refused": "Run refused"
    default: nil
    }
  }

  func observe(_ receipt: NotebookObject) {
    observing = false
    guard receipt["action_id"] as? String == actionID, receipt["reviewed_digest"] as? String == digest,
          let status = receipt["status"] as? String else { return unavailable() }
    // The observation may reach the UI just before the complete dispatch receipt.
    if terminal && (status == "in_doubt" || receipt["stdout"] == nil) { return }
    let completion = Self.terminalTitle(for: status)
    guard status == "in_doubt" || completion != nil else { return unavailable() }
    let stamp = (receipt["observed"] as? NSNumber)?.doubleValue ?? 0
    if status == "in_doubt", (stamp < seen || receipt["recent"] as? Bool != true) { return unavailable() }
    misses = 0
    seen = stamp
    let elapsed = (receipt["elapsed_seconds"] as? NSNumber)?.doubleValue
    if let elapsed, elapsed.isFinite, (0...86_400_000).contains(elapsed) {
      let seconds = Int(elapsed)
      values[1].stringValue = "\(seconds / 60)m \(seconds % 60)s"
    }
    let output = receipt[status == "in_doubt" ? "tail" : "stdout"] as? String
    if let output {
      let follow = log.bounds.height <= scroll.documentVisibleRect.maxY + 6
      let text = String(output.suffix(8192))
      if log.string != text {
        log.string = text
        if follow { log.scrollToEndOfDocument(nil) }
      }
      let bytes = receipt["bytes_seen"] as? Int ?? output.utf8.count
      values[0].stringValue = ByteCountFormatter.string(fromByteCount: Int64(max(0, bytes)), countStyle: .file)
    }
    if let done = receipt["completed"] as? Int, let total = receipt["total"] as? Int, total > 0,
       (0...total).contains(done) {
      titles[0].stringValue = "Completed"
      values[0].stringValue = "\(done) / \(total)"
      fraction = CGFloat(done) / CGFloat(total)
    }
    if status == "in_doubt" {
      subtitle.stringValue = "Local worker · " + actionID
      progress.stringValue = fraction.map { String(format: "%.1f%% complete", Double($0) * 100) } ?? "Running"
      if receipt["cancel_requested"] as? Bool == true {
        cancelling = true
        cancel.isEnabled = false
        cancel.title = "Stopping…"
      }
    } else if let completion {
      terminal = true
      stopObserving()
      subtitle.stringValue = "Run · " + actionID
      progress.stringValue = completion
      if status == "succeeded" { fraction = 1 }
      cancel.title = "View results"
      cancel.isEnabled = true
      cancel.setAccessibilityIdentifier("experiment.results")
    }
    needsDisplay = true
  }

  func cancelFailed() {
    guard !terminal else { return }
    cancelling = false
    cancel.isEnabled = true
    cancel.title = "Cancel run"
    subtitle.stringValue = "Cancellation unconfirmed"
  }

  @objc private func toggleLogs() {
    showingLogs.toggle()
    inspect.title = showingLogs ? "Overview" : "Inspect logs"
    needsLayout = true
  }

  @objc private func stopRun() {
    if terminal { onResults?(); return }
    guard !cancelling, let window else { return }
    let alert = NSAlert()
    alert.messageText = "Stop this run?"
    alert.informativeText = name.stringValue + " · " + actionID
    alert.addButton(withTitle: "Keep running")
    alert.addButton(withTitle: "Cancel run")
    alert.beginSheetModal(for: window) { [weak self] answer in
      guard answer == .alertSecondButtonReturn, let self, self.window === window,
            !self.terminal, !self.cancelling, let onCancel = self.onCancel else { return }
      self.cancelling = true
      self.cancel.isEnabled = false
      self.cancel.title = "Stopping…"
      onCancel()
    }
  }

  @objc private func closePanel() { onClose?() }

  override func layout() {
    super.layout()
    let h = bounds.height
    let inset = min(NotebookStudioScale.pageInset, max(16, (bounds.width - 420) / 2))
    let w = min(NotebookStudioScale.column, max(0, bounds.width - 2 * inset))
    let x = floor((bounds.width - w) / 2)
    let short = h < 730
    let header: CGFloat = short ? 16 : 44
    let scale: CGFloat = short ? min(1, max(0.62, (h - 160) / 445)) : 1
    let row = floor(NotebookStudioScale.pageInset * scale)
    func place(_ view: NSView, _ y: CGFloat, _ height: CGFloat) {
      view.frame = NSRect(x: x, y: y, width: w, height: height)
    }
    place(heading, header, 18)
    if !isCompact { heading.frame.size.width = max(0, w - 40) }
    place(name, header + (short ? 24 : 32), 40)
    place(subtitle, header + (short ? 68 : 82), 24)
    let start = header + (short ? 100 : 136)
    place(progress, start, 28)
    bar = NSRect(x: x, y: start + (short ? 34 : 45), width: w, height: 7)
    let y = bar.maxY + (short ? 8 : 28)
    rules = []
    for index in titles.indices {
      let at = y + CGFloat(index) * row
      let half = floor(w / 2) - 10
      titles[index].frame = NSRect(x: x + 8, y: at + floor((row - 22) / 2), width: max(0, half), height: 22)
      values[index].frame = NSRect(x: x + w / 2, y: at + floor((row - 22) / 2), width: max(0, half), height: 22)
      titles[index].isHidden = showingLogs
      values[index].isHidden = showingLogs
      if index < 2 { rules.append(NSRect(x: x + 8, y: at + row - 1, width: max(0, w - 16), height: 1)) }
    }
    scroll.isHidden = !showingLogs
    place(scroll, y, 3 * row)
    log.setFrameSize(NSSize(width: scroll.contentSize.width, height: max(scroll.contentSize.height, log.frame.height)))
    let actions = y + 3 * row + (short ? 10 : 25)
    inspect.frame = NSRect(x: x, y: actions, width: 124, height: 38)
    cancel.frame = NSRect(x: x + 135, y: actions, width: 113, height: 38)
    let available = h - actions - 56
    let pinnedHeight = min(162, max(0, available - (short ? 10 : 86)))
    card = NSRect(x: x, y: actions + 53, width: w, height: pinnedHeight)
    let showPin = isCompact && pinnedHeight >= 88
    pinned.isHidden = !showPin
    question.isHidden = !showPin
    detail.isHidden = !showPin || pinnedHeight < 144
    if showPin {
      pinned.frame = NSRect(x: x + 20, y: card.minY + 16, width: max(0, w - 40), height: 18)
      question.frame = NSRect(x: x + 20, y: card.minY + 45, width: max(0, w - 40), height: 45)
      detail.frame = NSRect(x: x + 20, y: card.minY + 93, width: max(0, w - 40), height: 20)
    }
    let transcriptLink = showPin && pinnedHeight >= 120
    let closeLabel = isCompact ? "Open transcript" : "Close inspector"
    if close.title != closeLabel || close.toolTip == nil {
      close.title = closeLabel
      close.setAccessibilityLabel(closeLabel)
      close.setAccessibilityIdentifier(isCompact ? "experiment.open.transcript" : "experiment.close")
      close.toolTip = closeLabel
    }
    if transcriptLink {
      close.imagePosition = .noImage
      close.frame = NSRect(x: x + 14, y: card.maxY - 39, width: 138, height: 30)
    } else {
      if close.image == nil { close.image = NSImage(systemSymbolName: "xmark", accessibilityDescription: nil) }
      close.imagePosition = .imageOnly
      close.frame = NSRect(x: x + w - 32, y: header - 6, width: 32, height: 30)
      heading.frame.size.width = max(0, w - 40)
    }
    footer = NSRect(x: x, y: h - 80, width: w, height: 1)
    let showFooter = h > 715 && (!showPin || card.maxY + 12 < footer.minY)
    project.isHidden = !showFooter
    scope.isHidden = !showFooter
    project.frame = NSRect(x: x, y: h - 62, width: max(0, w / 2), height: 22)
    scope.frame = NSRect(x: x + w / 2, y: h - 62, width: max(0, w / 2), height: 22)
    needsDisplay = true
  }

  override func draw(_ rect: NSRect) {
    let dark = effectiveAppearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
    (isCompact ? studioPalette.paper(dark) : studioPalette.rail(dark)).setFill()
    bounds.fill()
    NotebookChrome.rule(dark).setFill()
    if !isCompact { NSRect(x: 0, y: 0, width: NotebookStudioScale.border, height: bounds.height).fill() }
    if !showingLogs { for line in rules { line.fill() } }
    if !project.isHidden { footer.fill() }
    NSBezierPath(roundedRect: bar, xRadius: 4, yRadius: 4).fill()
    if let fraction {
      NotebookWorkspace.ink.setFill()
      var shown = bar
      shown.size.width *= fraction
      NSBezierPath(roundedRect: shown, xRadius: 4, yRadius: 4).fill()
    }
    NotebookWorkspace.ink.setFill()
    NSBezierPath(roundedRect: inspect.frame, xRadius: 10, yRadius: 10).fill()
    let secondary = NSBezierPath(roundedRect: cancel.frame.insetBy(dx: 0.5, dy: 0.5), xRadius: 10, yRadius: 10)
    WorkspaceType.surface.setFill()
    secondary.fill()
    NotebookChrome.rule(dark).setStroke()
    secondary.stroke()
    if !pinned.isHidden {
      studioPalette.rail(dark).setFill()
      NSBezierPath(roundedRect: card, xRadius: 14, yRadius: 14).fill()
    }
  }
}

extension NotebookWorkspace {
  func dismissRun(_ run: NotebookRunInspector, restoring prior: NSView) {
    guard inspectorView === run else { return }
    setInspector(prior)
    setInspectorVisible(false)
  }
}

extension NotebookController {
  /// The only dispatch is the inspector's existing, digest-approved cell request.
  /// Reopening the panel, changing focus and reading progress cannot submit another job.
  func showRun(_ params: NotebookObject, project: String, id: String, fence: String,
               context: NotebookRunContext?) -> NotebookRunInspector? {
    guard workspace.projectTree.unifiedCodingMode, workspace.inspectorView === inspector.webView,
          workspace.inspectorVisible else { return nil }
    let directory = activeWorkingDirectory ?? project
    guard let run = NotebookRunInspector(params: params, project: directory, context: context) else { return nil }
    let action = run.actionID
    let digest = run.digest
    run.onClose = { [weak self, weak run] in
      guard let self, let run, self.generation == fence else { return }
      self.workspace.dismissRun(run, restoring: self.inspector.webView)
    }
    run.onResults = { [weak self, weak run] in
      guard let self, let run, self.generation == fence, self.workspace.inspectorView === run else { return }
      self.workspace.setInspector(self.inspector.webView)
      self.workspace.setInspectorVisible(true)
    }
    let query: (Bool) -> Void = { [weak self, weak run] stop in
      guard let self, let run, self.generation == fence, self.workspace.inspectorView === run,
            self.currentID == id, self.workspace.inspectorVisible else { return }
      self.inspectCell(project, id: id, action: action, digest: digest, stop: stop) { [weak self, weak run] result in
        guard let self, let run, self.generation == fence, self.workspace.inspectorView === run else { return }
        switch result {
        case .success(let data):
          if stop, data["status"] as? String == "in_doubt" {
            if data["cancel_requested"] as? Bool != true { run.cancelFailed() }
          } else { run.observe(data) }
        case .failure:
          if stop { run.cancelFailed() } else { run.unavailable() }
        }
      }
    }
    run.onCancel = { query(true) }
    run.onObserve = { query(false) }
    workspace.setInspector(run)
    return run
  }
}
#endif
