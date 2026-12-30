#if SYNTH_NOTEBOOK
import AppKit
import UniformTypeIdentifiers

/// One attached project and one owner epoch. Opening this pane only reads local receipts.
@MainActor
final class NotebookComputeInspector: NSView {
  typealias Request = @MainActor (Object) async throws -> Object
  private final class Page: NSView { override var isFlipped: Bool { true } }
  override var isFlipped: Bool { true }
  private let project: URL
  private var context: NotebookRunContext?
  private weak var reference: NSTextField?
  private let request: Request
  private let header = NSTextField(labelWithString: "EXPERIMENT   /   COMPUTE")
  private let close = NSButton()
  private let scroll = NSScrollView()
  private let page = Page()
  private var rows = [(view: NSView, gap: CGFloat)]()
  private var actions = [(NotebookComputeInspector) -> Void]()
  private var revision = UUID()
  private var attached = true
  private var busy = false
  var onClose: (() -> Void)?
  var onLocal: (() -> Void)?
  var onReview: ((String, String) -> Bool)?
  var isCompact = false { didSet { if oldValue != isCompact { needsLayout = true } } }

  init(project: String, context: NotebookRunContext?, request: @escaping Request) {
    self.project = URL(fileURLWithPath: project, isDirectory: true).standardizedFileURL
    self.context = context
    self.request = request
    super.init(frame: .zero)
    setAccessibilityIdentifier("compute.inspector")
    header.font = .monospacedSystemFont(ofSize: 11, weight: .medium)
    header.textColor = NotebookWorkspace.quiet
    header.lineBreakMode = .byTruncatingTail
    close.isBordered = false
    close.image = NSImage(systemSymbolName: "xmark", accessibilityDescription: nil)
    close.imagePosition = .imageOnly
    close.target = self
    close.action = #selector(dismiss)
    scroll.drawsBackground = false
    scroll.hasVerticalScroller = true
    scroll.autohidesScrollers = true
    scroll.documentView = page
    scroll.setAccessibilityLabel("Compute and budget")
    for item in [header, close, scroll] as [NSView] { addSubview(item) }
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { nil }

  override func draw(_ dirtyRect: NSRect) {
    let dark = effectiveAppearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua
    studioPalette.rail(dark).setFill()
    dirtyRect.fill()
    NotebookChrome.rule(dark).setFill()
    NSRect(x: 0, y: 0, width: 1, height: bounds.height).fill()
  }

  override func viewDidChangeEffectiveAppearance() {
    super.viewDidChangeEffectiveAppearance()
    needsDisplay = true
  }

  override func layout() {
    super.layout()
    let inset = min(NotebookStudioScale.pageInset, max(16, (bounds.width - 420) / 2))
    let width = min(NotebookStudioScale.column, max(0, bounds.width - 2 * inset))
    let x = floor((bounds.width - width) / 2)
    let top: CGFloat = bounds.height < 730 ? 14 : 34
    header.frame = NSRect(x: x, y: top, width: max(0, width - 42), height: 21)
    close.frame = NSRect(x: x + width - 32, y: top - 6, width: 32, height: 30)
    let label = isCompact ? "Open transcript" : "Close inspector"
    if close.toolTip != label {
      close.toolTip = label
      close.setAccessibilityLabel(label)
      close.setAccessibilityIdentifier("compute.close")
    }
    let start = top + 28
    scroll.frame = NSRect(x: 1, y: start, width: max(0, bounds.width - 1), height: max(0, bounds.height - start))
    let available = scroll.contentSize.width
    let column = max(0, min(width, available - 24))
    var y: CGFloat = 0
    for (view, gap) in rows {
      y += gap
      let height: CGFloat
      if let field = view as? NSTextField {
        field.preferredMaxLayoutWidth = column
        let limit = NSRect(x: 0, y: 0, width: max(1, column), height: 100_000)
        height = ceil(field.cell?.cellSize(forBounds: limit).height ?? 24) + 3
      } else if view is NSProgressIndicator { height = 9 }
      else { height = 36 }
      view.frame = NSRect(x: floor((available - column) / 2), y: y, width: column, height: height)
      y += height
    }
    page.frame.size = NSSize(width: available, height: max(scroll.contentSize.height, y + 32))
  }

  override func viewDidMoveToSuperview() {
    super.viewDidMoveToSuperview()
    if superview == nil { invalidate() }
  }

  func invalidate() {
    attached = false
    revision = UUID()
    actions.removeAll()
  }

  @objc private func dismiss() {
    invalidate()
    onClose?()
  }

  override func cancelOperation(_ sender: Any?) { dismiss() }

  private func clear(advance: Bool = true) {
    if advance { revision = UUID() }
    rows.forEach { $0.view.removeFromSuperview() }
    rows.removeAll()
    actions.removeAll()
    scroll.contentView.scroll(to: .zero)
    needsLayout = true
  }

  private func append(_ view: NSView, gap: CGFloat) {
    page.addSubview(view)
    rows.append((view, gap))
    needsLayout = true
  }

  @discardableResult
  private func line(_ text: String, size: CGFloat = 14, gap: CGFloat = 8,
                    bold: Bool = false, quiet: Bool = false, mono: Bool = false) -> NSTextField {
    let field = NSTextField(wrappingLabelWithString: text)
    let weight: NSFont.Weight = bold ? .semibold : .regular
    field.font = mono ? .monospacedSystemFont(ofSize: size, weight: weight) : .systemFont(ofSize: size, weight: weight)
    field.textColor = quiet ? NotebookWorkspace.quiet : NotebookWorkspace.text
    field.lineBreakMode = .byCharWrapping
    field.isSelectable = true
    field.setAccessibilityLabel(text)
    append(field, gap: gap)
    return field
  }

  private func title(_ name: String) { line(name, size: 28, gap: 0, bold: true) }

  private func button(_ title: String, _ key: String, gap: CGFloat = 7,
                      _ route: @escaping (NotebookComputeInspector) -> Void) {
    let button = NSButton(title: title, target: self, action: #selector(activate(_:)))
    button.tag = actions.count
    button.bezelStyle = .rounded
    button.lineBreakMode = .byTruncatingMiddle
    button.setAccessibilityIdentifier("compute." + key)
    button.setAccessibilityLabel(title)
    button.toolTip = title
    actions.append(route)
    append(button, gap: gap)
  }

  @objc private func activate(_ sender: NSButton) {
    guard attached, !busy, sender.superview === page, actions.indices.contains(sender.tag) else { return }
    let action = actions[sender.tag]
    action(self)
  }

  private func back() { button("Compute and budget", "home", gap: 20) { $0.start() } }

  private func pin() {
    guard let context else { return }
    line("PINNED QUESTION", size: 11, gap: 24, quiet: true, mono: true)
    line(context.question, size: 17, bold: true)
    if let baseline = context.baseline {
      reference = line(baseline, quiet: true)
      reference?.setAccessibilityIdentifier("compute.reference")
    }
  }

  /// A permissions change must not cancel the job or lose its recovery actions.
  func removeBaseline() {
    context?.removeBaseline()
    guard let field = reference else { return }
    field.stringValue = ""
    field.setAccessibilityLabel("")
    rows.removeAll { $0.view === field }
    field.removeFromSuperview()
    reference = nil
    needsLayout = true
  }

  /// An uncertain action is resolved from the project book. Never replay it on timeout.
  private func fetch(_ operation: String, _ payload: Object = [:],
                     apply: @escaping (NotebookComputeInspector, Object) throws -> Void) {
    guard attached, !busy else { return }
    var args = payload
    args["operation"] = operation
    busy = true
    clear()
    let token = revision
    let heading = ["release": "Releasing unused worker…", "launch": "Submitting job…", "cancel": "Stopping worker…", "collect": "Collecting results…",
                   "propose": "Preparing review…", "progress": "Checking progress…", "refresh": "Checking worker…"]
    title(heading[operation] ?? "Reading compute records…")
    Task { [weak self, request] in
      do {
        guard self?.attached == true, self?.revision == token else { return }
        var response = try await request(args)
        if let ticket = ComputeSelection.hex(response["compute_wait"], length: 32) {
          // Receipt lookups never repeat the action or contact the machine.
          for _ in 0..<420 {
            guard self?.attached == true, self?.revision == token else { return }
            try await Task.sleep(for: .seconds(1))
            guard self?.attached == true, self?.revision == token else { return }
            response = try await request(["operation": "poll", "ticket": ticket])
            guard response["compute_wait"] != nil else { break }
            guard response["compute_wait"] as? String == ticket else { throw Refusal("job_changed") }
          }
        }
        guard response["compute_wait"] == nil else { throw Refusal("worker_confirmation_timeout") }
        guard let self, self.attached, self.revision == token else { return }
        self.busy = false
        self.clear(advance: false)
        try apply(self, response)
      } catch {
        guard let self, self.attached, self.revision == token else { return }
        self.busy = false
        self.clear()
        switch operation {
        case "launch": self.title("Launch unconfirmed")
        case "cancel": self.title("Stop unconfirmed")
        case "collect": self.title("Collection unconfirmed")
        case "release": self.title("Release unconfirmed")
        case "propose": self.title("Review unconfirmed")
        default: self.title("Compute unavailable")
        }
        if ["launch", "cancel", "collect", "release"].contains(operation) {
          self.line("The worker may still be active. Charges may continue.", bold: true)
        }
        self.line(error.localizedDescription, quiet: true)
        self.back()
      }
    }
  }

  func start(after: String = "") {
    fetch("list", ["after": after]) { pane, response in
      guard let jobs = response["jobs"] as? [Object], jobs.count <= 10 else { throw Refusal("invalid_job_list") }
      pane.title("Compute and budget")
      pane.line(pane.project.lastPathComponent, size: 16, quiet: true)
      pane.button("Local CPU · Notebook experiments", "local", gap: 20) { $0.onLocal?() }
      pane.button("Hosted job…", "project") { $0.selectPlan() }
      pane.button("Pending and approved jobs", "reviews") { $0.reviews() }
      pane.line("PROJECT JOBS   /   LAST RECORDED", size: 11, gap: 24, quiet: true, mono: true)
      for row in jobs {
        guard let selection = ComputeSelection(row), let name = row["name"] as? String,
              let status = row["status"] as? String else { pane.line("Job unavailable", quiet: true); continue }
        let label = name + " · " + humanLabel(status) + " · " + String(selection.job.prefix(8))
        pane.button(label, "job." + selection.job) { $0.read(selection) }
      }
      if jobs.isEmpty { pane.line("No recorded jobs", quiet: true) }
      if let next = ComputeSelection.hex(response["next"], length: 32) {
        pane.button("Next jobs", "next") { $0.start(after: next) }
      }
      if !after.isEmpty { pane.back() }
      pane.pin()
    }
  }

  private func selectPlan() {
    guard let window, window.attachedSheet == nil else { return }
    let token = revision
    let chooser = NSOpenPanel()
    chooser.allowsMultipleSelection = false
    chooser.canChooseDirectories = false
    chooser.resolvesAliases = false
    chooser.allowedContentTypes = [.json]
    chooser.directoryURL = project
    chooser.prompt = "Review"
    chooser.beginSheetModal(for: window) { [weak self] answer in
      guard answer == .OK, let self, self.attached, self.revision == token, let url = chooser.url else { return }
      let prefix = self.project.path + "/"
      let path = url.standardizedFileURL.path
      guard path.hasPrefix(prefix), url.isFileURL else {
        self.clear()
        self.title("Outside this project")
        self.back()
        return
      }
      self.preview(["kind": "project", "path": String(path.dropFirst(prefix.count))])
    }
  }

  private func preview(_ source: Object) {
    fetch("preview", ["source": source]) { pane, result in
      guard let offer = ComputeOffer(result, preview: true) else { throw Refusal("invalid_compute_quote") }
      pane.show(offer, source: source)
    }
  }

  private func reviews() {
    fetch("reviews") { pane, result in
      guard let rows = result["reviews"] as? [Object], rows.count <= 10 else { throw Refusal("invalid_compute_reviews") }
      pane.title("Pending and approved jobs")
      for row in rows {
        guard let offer = ComputeOffer(row) else { throw Refusal("invalid_compute_quote") }
        let status = offer.ready ? "Approved" : "Pending"
        let label = "\(offer.quote.name) · \(status) · \(offer.fingerprint.prefix(8))"
        pane.button(label, "review." + offer.fingerprint) { $0.clear(); $0.show(offer, source: nil) }
      }
      if rows.isEmpty { pane.line("No pending or approved jobs", quiet: true) }
      pane.back()
    }
  }

  private func show(_ offer: ComputeOffer, source: Object?) {
    title(offer.quote.name)
    line(offer.quote.host, size: 16)
    line(offer.quote.review, gap: 18, bold: true)
    line("Job · " + String(offer.fingerprint.prefix(8)), size: 12, quiet: true, mono: true)
    if let source {
      button("Review hosted run", "propose", gap: 20) { pane in
        pane.fetch("propose", ["source": source, "fingerprint": offer.fingerprint]) { view, result in
          guard let next = ComputeOffer(result), next.fingerprint == offer.fingerprint, next.quote == offer.quote
          else { throw Refusal("compute_request_changed") }
          view.show(next, source: nil)
        }
      }
    } else if let launch = offer.launch {
      line("Approved · Ready to launch", bold: true)
      button("Launch run…", "launch", gap: 20) { pane in
        pane.confirm("Launch this run?", offer.quote.name + "\n" + offer.quote.host + "\n" + offer.quote.review,
                     accept: "Launch run") { view in
          view.fetch("launch", launch) { target, result in
            guard let job = ComputeJob(result), job.fingerprint == offer.fingerprint, job.quote == offer.quote
            else { throw Refusal("compute_request_changed") }
            target.show(job)
          }
        }
      }
    } else if let effect = offer.effect, let digest = offer.digest {
      line("Awaiting approval", bold: true)
      button("Review request", "approval", gap: 20) { pane in
        if pane.onReview?(effect, digest) == true { pane.reviews() }
        else {
          pane.clear()
          pane.title("Request not in focus")
          pane.button("Refresh approval", "check") { $0.reviews() }
          pane.back()
        }
      }
      button("Refresh approval", "check") { $0.reviews() }
    }
    back()
    pin()
  }

  private func confirm(_ message: String, _ text: String, accept: String,
                       then run: @escaping (NotebookComputeInspector) -> Void) {
    guard let window, window.attachedSheet == nil else { return }
    let token = revision
    let alert = NSAlert()
    alert.messageText = message
    alert.informativeText = text
    alert.addButton(withTitle: "Back")
    alert.addButton(withTitle: accept)
    alert.beginSheetModal(for: window) { [weak self] result in
      guard let self, self.attached, self.window === window,
            self.revision == token, result == .alertSecondButtonReturn else { return }
      run(self)
    }
  }
}

extension NotebookComputeInspector {
  private func read(_ selection: ComputeSelection, operation: String = "details") {
    fetch(operation, ["selection": selection.wire]) { pane, response in
      guard let job = ComputeJob(response), job.selection.job == selection.job,
            !["details", "progress"].contains(operation) || job.selection == selection else {
        throw Refusal("job_changed")
      }
      pane.show(job)
    }
  }

  private func logs(_ job: ComputeJob, offset: Int) {
    fetch("logs", ["selection": job.selection.wire, "offset": offset]) { pane, reply in
      guard reply["job_id"] as? String == job.selection.job, strictInt(reply["offset"]) == offset,
            let next = strictInt(reply["next"]), (offset...(offset + 4096)).contains(next), next <= 8_388_608,
            let text = reply["text"] as? String, text.utf8.count <= 32_768 else { throw Refusal("invalid_logs") }
      pane.title("Worker logs")
      pane.line("\(job.quote.name) · Bytes \(offset.formatted())–\(next.formatted())", quiet: true)
      pane.button("Job details", "details") { $0.read(job.selection) }
      pane.line(text.isEmpty ? "No additional output" : text, size: 13, gap: 15, mono: true)
      if next < 8_388_608 && (next != offset || job.open) {
        pane.button(next == offset ? "Refresh logs" : "More logs", "more.logs") { $0.logs(job, offset: next) }
      }
      pane.back()
    }
  }

  /// The driver also uses this projection, without making a request.
  func show(_ job: ComputeJob) {
    title(job.title)
    line(job.quote.name + " · " + job.quote.host, size: 16, quiet: true)
    if job.status == "starting" { line("Queue position · Unreported", quiet: true) }
    if let checkpoint = job.checkpoint {
      line(checkpoint.title, size: 19, gap: 20, bold: true)
      let bar = NSProgressIndicator()
      bar.isIndeterminate = false
      bar.style = .bar
      bar.minValue = 0
      bar.maxValue = Double(checkpoint.maximum)
      bar.doubleValue = Double(checkpoint.completed)
      bar.setAccessibilityLabel("Completed evaluations against evaluation limit")
      append(bar, gap: 12)
      line("\(checkpoint.completed.formatted()) completed · \(checkpoint.started.formatted()) started", bold: true)
      let available = checkpoint.maximum - checkpoint.started
      line("Evaluation limit \(checkpoint.maximum.formatted()) · \(available.formatted()) remaining", quiet: true)
      if let seed = checkpoint.seed { line("Last completed seed · \(seed)") }
      line("\(checkpoint.identifier) · Revision \(checkpoint.generation) · \(checkpoint.digest.prefix(8))",
           size: 12, quiet: true, mono: true)
    } else if job.portable {
      line("Checkpoint unavailable", gap: 18, quiet: true)
    }
    if let seconds = job.elapsed { line("Elapsed · \(seconds.formatted()) s") }
    else if let started = job.started { line("Started · " + started.formatted(date: .abbreviated, time: .standard)) }
    if let exit = job.exitCode { line("Exit code · \(exit)") }
    if job.machine == .uncertain || (job.machine == .held && job.phase != .active) {
      line("Release unconfirmed · Charges may continue", bold: true)
    } else if job.machine == .released { line("Worker released", quiet: true) }
    line(job.quote.review, gap: 16)
    if job.quote.unit != .flat { line("Provider charge · Unreported", quiet: true) }

    if job.open {
      button(job.phase == .active ? "Refresh status" : "Reconcile worker", "refresh", gap: 16) {
        $0.read(job.selection, operation: "refresh")
      }
      if job.portable && job.phase == .active {
        button("Check worker progress", "progress") { $0.read(job.selection, operation: "progress") }
      }
      if job.phase == .active {
        button("Inspect logs", "logs") { $0.logs(job, offset: 0) }
      }
      button("Cancel run…", "cancel") { pane in
        let detail = "\(job.quote.name) · \(job.quote.host)\nJob \(job.selection.job.prefix(10)) · Keep returned outputs"
        pane.confirm("Stop this run?", detail, accept: "Cancel and collect") {
          $0.read(job.selection, operation: "cancel")
        }
      }
    }
    if job.unusedRental {
      button("Release unused worker", "release", gap: 16) { $0.read(job.selection, operation: "release") }
    }
    if job.needsCollection {
      button(job.collected ? "Retry worker release" : "Collect results", "collect", gap: 16) {
        $0.read(job.selection, operation: "collect")
      }
    }
    if job.checkpoint?.canContinue == true {
      button("Review remaining work", "continue", gap: 16) {
        $0.preview(["kind": "continue", "selection": job.selection.wire])
      }
    } else if job.reproducible {
      button("Review reproduction", "reproduce", gap: 16) {
        $0.preview(["kind": "reproduce", "selection": job.selection.wire])
      }
    }
    if job.collected {
      switch job.inventory {
      case .verified: line("Collected outputs · \(job.outputs.count) of \(job.quote.outputs)", gap: 20, bold: true)
      case .legacy: line("Collected outputs · No saved digest", gap: 20, bold: true)
      case .changed: line("Collected outputs changed", gap: 20, bold: true)
      case .pending: break
      }
      for item in job.outputs {
        line(item.name + " · \(item.bytes.formatted()) bytes", gap: 12)
        line("SHA-256 · " + String(item.digest.prefix(8)), size: 12, gap: 3, quiet: true, mono: true)
      }
    }
    button("Copy job receipt", "receipt", gap: 16) { pane in
      guard let text = job.receiptText else { return }
      let clipboard = NSPasteboard.general
      clipboard.clearContents()
      if clipboard.setString(text, forType: .string) {
        NSAccessibility.post(element: pane, notification: .announcementRequested, userInfo: [
          .announcement: "Receipt copied", .priority: NSAccessibilityPriorityLevel.medium.rawValue,
        ])
      }
    }
    back()
    pin()
    line("Job \(job.selection.job.prefix(8)) · Receipt \(job.selection.receipt.prefix(8))",
         size: 11, gap: 20, quiet: true, mono: true)
  }
}
#endif
