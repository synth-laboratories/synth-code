import AppKit

/// Normalized view model for inspecting a Temper or Jesterky swarm and its workers.
struct SwarmDetailModel: Equatable {
  struct Worker: Equatable {
    let id: String
    let name: String
    let status: String
    let strategy: String
    let stateName: String
    let elapsedMs: Int?
    let result: String
    let output: [String]
  }

  let swarmID: String
  let name: String
  let status: String
  let running: Bool
  let kind: String
  let harness: String
  let model: String
  let goal: String
  let statePath: [String]
  let currentState: String
  let nodesSummary: String
  let budgetSummary: String
  let etaSummary: String
  let winner: String
  let winningArtifact: String
  let combinedOutput: [String]
  let workers: [Worker]

  static func fromAgents(parent: Desktop.Agent, children: [Desktop.Agent]) -> SwarmDetailModel {
    let currentState = parent.settings["state"] ?? parent.progress["state"] ?? ""
    var path = [String]()
    if let rawHistory = parent.progress["state_path"], !rawHistory.isEmpty {
      path = rawHistory.components(separatedBy: "->").map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
    }
    for child in children {
      let st = (child.settings["state"] ?? child.progress["state"] ?? "").trimmingCharacters(in: .whitespaces)
      if !st.isEmpty, !path.contains(st) { path.append(st) }
    }
    if !currentState.isEmpty, path.last != currentState {
      if !path.contains(currentState) { path.append(currentState) }
    }
    if path.isEmpty && (parent.settings["kind"] == "temper" || parent.settings["kind"] == "custom_temper") {
      path = currentState.isEmpty ? [parent.status.lowercased()] : [currentState]
    }
    let workers = children.map { child in
      Worker(
        id: child.id,
        name: child.name,
        status: child.status,
        strategy: child.progress["strategy"] ?? child.activity,
        stateName: child.settings["state"] ?? child.progress["state"] ?? child.status,
        elapsedMs: child.elapsed,
        result: child.result,
        output: child.output
      )
    }
    let winner = parent.progress["winner"] ?? ""
    let winningArtifact = !parent.result.isEmpty
      ? parent.result
      : (workers.first(where: { $0.name == winner || $0.id.hasSuffix(":\(winner)") })?.result ?? "")
    return SwarmDetailModel(
      swarmID: parent.id,
      name: parent.name,
      status: parent.status,
      running: parent.running,
      kind: parent.settings["kind"] ?? "temper",
      harness: parent.settings["harness"] ?? "—",
      model: parent.settings["model"] ?? "—",
      goal: parent.goal,
      statePath: path,
      currentState: currentState.isEmpty ? parent.status : currentState,
      nodesSummary: parent.progress["nodes"] ?? "\(children.count) workers",
      budgetSummary: parent.progress["budget"] ?? "",
      etaSummary: parent.progress["eta"] ?? "",
      winner: winner,
      winningArtifact: winningArtifact,
      combinedOutput: parent.output,
      workers: workers
    )
  }

  /// Snapshot states are protocol values. Keep custom strategy names separate.
  static func statusLabel(_ state: String) -> String {
    switch state.lowercased() {
    case "pending": "Pending"
    case "running": "Running"
    case "dispatching": "Dispatching"
    case "starting": "Starting"
    case "waiting": "Waiting"
    case "held": "On hold"
    case "paused": "Paused"
    case "done", "completed", "succeeded": "Completed"
    case "partially_failed": "Partially failed"
    case "failed": "Failed"
    case "cancelled", "canceled": "Cancelled"
    case "timed_out": "Timed out"
    case "skipped": "Skipped"
    default: "Status unavailable"
    }
  }

  static func fromSnapshot(_ doc: Object, fallback: SwarmDetailModel) -> SwarmDetailModel {
    let sid = (doc["swarm_id"] as? String) ?? fallback.swarmID
    let name = (doc["name"] as? String) ?? fallback.name
    let rawState = doc["state"] as? String
    let status = rawState.map(statusLabel) ?? fallback.status
    let running = rawState.map {
      ["running", "pending", "dispatching", "starting"].contains($0.lowercased())
    } ?? fallback.running
    let cfg = doc["config"] as? Object ?? [:]
    let budget = doc["budget"] as? Object ?? [:]
    let currentState = (doc["current_state"] as? String) ?? (rawState == nil ? fallback.currentState : status)

    var path = [String]()
    if let history = doc["state_history"] as? [String] {
      for item in history where !item.isEmpty && path.last != item { path.append(item) }
    } else if let transitions = doc["transitions"] as? [Object] {
      for row in transitions {
        for key in ["from", "to", "state"] {
          if let s = row[key] as? String, !s.isEmpty, path.last != s { path.append(s) }
        }
      }
    }
    if !currentState.isEmpty && path.last != currentState { path.append(currentState) }
    if path.isEmpty { path = fallback.statePath }

    let nodesDict = doc["nodes"] as? [String: Any] ?? [:]
    var parsedWorkers = [Worker]()
    var combined = [String]()
    for (nid, rawNode) in nodesDict.sorted(by: { $0.key < $1.key }) {
      guard let node = rawNode as? Object else { continue }
      let key = (node["key"] as? String) ?? nid
      let workerStatus = statusLabel(node["status"] as? String ?? "pending")
      let lines = node["output"] as? [String] ?? []
      for line in lines.suffix(4) { combined.append("[\(key)] \(line)") }
      parsedWorkers.append(Worker(
        id: "\(sid):\(nid)",
        name: key,
        status: workerStatus,
        strategy: (node["strategy"] as? String) ?? (node["activity"] as? String) ?? "",
        stateName: (node["state_name"] as? String) ?? workerStatus,
        elapsedMs: (node["elapsed_ms"] as? NSNumber)?.intValue,
        result: (node["result"] as? String) ?? "",
        output: lines
      ))
    }
    if parsedWorkers.isEmpty { parsedWorkers = fallback.workers }
    if combined.isEmpty { combined = fallback.combinedOutput }

    let callsUsed = (budget["calls_used"] as? NSNumber)?.intValue
    let maxCalls = (budget["max_calls"] as? NSNumber)?.intValue
    let budgetSummary: String
    if let used = callsUsed, let cap = maxCalls {
      budgetSummary = "\(used)/\(cap) calls"
    } else {
      budgetSummary = fallback.budgetSummary
    }
    let etaSummary: String
    if let eta = (budget["eta_seconds"] as? NSNumber)?.intValue {
      etaSummary = eta < 60 ? "\(eta)s" : "\(eta / 60)m \(eta % 60)s"
    } else {
      etaSummary = fallback.etaSummary
    }
    let doneCount = parsedWorkers.filter {
      ["done", "completed", "succeeded", "failed", "cancelled", "timed out", "skipped"].contains($0.status.lowercased())
    }.count
    let nodesSummary = parsedWorkers.isEmpty ? fallback.nodesSummary : "\(doneCount)/\(parsedWorkers.count) workers"
    let winner = (doc["quorum_winner"] as? String) ?? fallback.winner
    let artifact = (doc["winning_artifact"] as? String)
      ?? (doc["artifact"] as? String)
      ?? (doc["result"] as? String)
      ?? fallback.winningArtifact

    return SwarmDetailModel(
      swarmID: sid,
      name: name,
      status: status,
      running: running,
      kind: (doc["kind"] as? String) ?? fallback.kind,
      harness: (cfg["harness"] as? String) ?? fallback.harness,
      model: (cfg["model"] as? String) ?? fallback.model,
      goal: (doc["goal"] as? String) ?? fallback.goal,
      statePath: path,
      currentState: currentState,
      nodesSummary: nodesSummary,
      budgetSummary: budgetSummary,
      etaSummary: etaSummary,
      winner: winner,
      winningArtifact: artifact,
      combinedOutput: combined,
      workers: parsedWorkers
    )
  }
}

/// Click-through popover inspecting a swarm's Temper state path, budget/ETA, winning artifact,
/// per-worker logs (newest last), and Cancel control.
@MainActor
final class NotebookSwarmDetailPopover: NSObject {
  private let popover = NSPopover()
  private var controller: NotebookSwarmDetailController?

  var isShown: Bool { popover.isShown }
  var swarmID: String? { controller?.model.swarmID }

  func show(
    model: SwarmDetailModel,
    relativeTo rect: NSRect,
    of view: NSView,
    onFetchStatus: @escaping @MainActor (String) async throws -> Object,
    onCancelSwarm: @escaping @MainActor (String) async throws -> Object
  ) {
    let vc = NotebookSwarmDetailController(
      model: model,
      onFetchStatus: onFetchStatus,
      onCancelSwarm: onCancelSwarm
    )
    controller = vc
    popover.contentViewController = vc
    popover.behavior = .transient
    popover.animates = true
    popover.contentSize = NSSize(width: 540, height: 460)
    popover.show(relativeTo: rect, of: view, preferredEdge: .maxY)
  }

  func update(_ model: SwarmDetailModel) {
    guard popover.isShown, controller?.model.swarmID == model.swarmID else { return }
    controller?.apply(model)
  }

  func close() {
    if popover.isShown { popover.close() }
  }
}

@MainActor
private final class NotebookSwarmDetailController: NSViewController {
  private(set) var model: SwarmDetailModel
  private let onFetchStatus: @MainActor (String) async throws -> Object
  private let onCancelSwarm: @MainActor (String) async throws -> Object

  private let container = FlippedSwarmView()
  private let titleField = NSTextField(labelWithString: "")
  private let metaField = NSTextField(labelWithString: "")
  private let statePathField = NSTextField(labelWithString: "")
  private let budgetField = NSTextField(labelWithString: "")
  private let statusNote = NSTextField(labelWithString: "")
  private let cancelButton = NSButton(title: "Cancel", target: nil, action: nil)
  private let artifactBox = FlippedSwarmView()
  private let artifactTitle = NSTextField(labelWithString: "")
  private let artifactCopy = NSButton(title: "Copy", target: nil, action: nil)
  private let artifactText = NSTextField(wrappingLabelWithString: "")
  private let workerPicker = NSSegmentedControl()
  private let logScroll = NSScrollView()
  private let logView = NSTextView()

  private var selectedWorkerIndex = 0
  private var cancelling = false

  init(
    model: SwarmDetailModel,
    onFetchStatus: @escaping @MainActor (String) async throws -> Object,
    onCancelSwarm: @escaping @MainActor (String) async throws -> Object
  ) {
    self.model = model
    self.onFetchStatus = onFetchStatus
    self.onCancelSwarm = onCancelSwarm
    super.init(nibName: nil, bundle: nil)
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { fatalError("Built in code") }

  override func loadView() {
    container.frame = NSRect(x: 0, y: 0, width: 540, height: 460)
    container.wantsLayer = true
    container.setAccessibilityElement(true)
    container.setAccessibilityRole(.group)
    container.setAccessibilityIdentifier("swarm.detail")

    titleField.font = .systemFont(ofSize: 14, weight: .semibold)
    titleField.textColor = WorkspaceType.body
    titleField.lineBreakMode = .byTruncatingTail

    metaField.font = .systemFont(ofSize: 11.5)
    metaField.textColor = WorkspaceType.muted
    metaField.lineBreakMode = .byTruncatingTail

    statePathField.font = .monospacedSystemFont(ofSize: 11.5, weight: .medium)
    statePathField.textColor = StateTone.accent.color
    statePathField.lineBreakMode = .byTruncatingMiddle
    statePathField.setAccessibilityIdentifier("swarm.detail.state_path")

    budgetField.font = .monospacedDigitSystemFont(ofSize: 11.5, weight: .regular)
    budgetField.textColor = WorkspaceType.muted
    budgetField.lineBreakMode = .byTruncatingTail
    budgetField.setAccessibilityIdentifier("swarm.detail.budget")

    statusNote.font = .systemFont(ofSize: 11.5, weight: .medium)
    statusNote.textColor = StateTone.warn.color
    statusNote.alignment = .right
    statusNote.lineBreakMode = .byTruncatingTail

    cancelButton.bezelStyle = .rounded
    cancelButton.controlSize = .small
    cancelButton.target = self
    cancelButton.action = #selector(cancelSwarm)
    cancelButton.setAccessibilityIdentifier("swarm.detail.cancel")

    artifactBox.wantsLayer = true
    artifactBox.layer?.cornerRadius = 8
    artifactBox.layer?.borderWidth = 1
    artifactTitle.font = .systemFont(ofSize: 11.5, weight: .semibold)
    artifactTitle.textColor = StateTone.ok.color
    artifactCopy.bezelStyle = .rounded
    artifactCopy.controlSize = .mini
    artifactCopy.target = self
    artifactCopy.action = #selector(copyArtifact)
    artifactText.font = .monospacedSystemFont(ofSize: 11, weight: .regular)
    artifactText.textColor = WorkspaceType.body
    artifactText.maximumNumberOfLines = 4
    artifactText.lineBreakMode = .byTruncatingTail
    artifactText.isSelectable = true
    artifactBox.addSubview(artifactTitle)
    artifactBox.addSubview(artifactCopy)
    artifactBox.addSubview(artifactText)

    workerPicker.segmentStyle = .rounded
    workerPicker.controlSize = .small
    workerPicker.target = self
    workerPicker.action = #selector(selectWorker)
    workerPicker.setAccessibilityIdentifier("swarm.detail.workers")

    logView.isEditable = false
    logView.isSelectable = true
    logView.drawsBackground = false
    logView.font = .monospacedSystemFont(ofSize: 11, weight: .regular)
    logView.textColor = WorkspaceType.body
    logView.textContainerInset = NSSize(width: 8, height: 8)
    logView.isVerticallyResizable = true
    logView.isHorizontallyResizable = false
    logView.autoresizingMask = [.width]
    logView.setAccessibilityIdentifier("swarm.detail.log")

    logScroll.borderType = .bezelBorder
    logScroll.hasVerticalScroller = true
    logScroll.autohidesScrollers = true
    logScroll.documentView = logView

    for sub: NSView in [titleField, metaField, cancelButton, statusNote, statePathField, budgetField, artifactBox, workerPicker, logScroll] {
      container.addSubview(sub)
    }
    view = container
    render()
    refreshLiveSnapshot()
  }

  func apply(_ next: SwarmDetailModel) {
    model = next
    render()
  }

  private func refreshLiveSnapshot() {
    let sid = model.swarmID
    Task { @MainActor [weak self] in
      guard let self else { return }
      if let doc = try? await self.onFetchStatus(sid) {
        self.model = SwarmDetailModel.fromSnapshot(doc, fallback: self.model)
        self.render()
      }
    }
  }

  @objc private func cancelSwarm() {
    guard model.running, !cancelling else { return }
    cancelling = true
    statusNote.stringValue = "Cancelling…"
    cancelButton.isEnabled = false
    let sid = model.swarmID
    Task { @MainActor [weak self] in
      guard let self else { return }
      do {
        let reply = try await self.onCancelSwarm(sid)
        self.cancelling = false
        self.model = SwarmDetailModel.fromSnapshot(reply, fallback: self.model)
        self.statusNote.stringValue = "Cancelled"
        self.render()
      } catch {
        self.cancelling = false
        self.statusNote.stringValue = error.localizedDescription
        self.render()
      }
    }
  }

  @objc private func copyArtifact() {
    guard !model.winningArtifact.isEmpty else { return }
    NotebookSessionCopy.copyToPasteboard(model.winningArtifact)
    statusNote.stringValue = "Copied artifact"
  }

  @objc private func selectWorker() {
    selectedWorkerIndex = max(0, workerPicker.selectedSegment)
    renderLog()
  }

  private func render() {
    let w = container.bounds.width
    let pad: CGFloat = 14
    let inner = w - pad * 2

    titleField.stringValue = "\(model.name) · \(model.status)"
    titleField.toolTip = model.goal.isEmpty ? model.name : model.goal
    let metaParts = [model.kind, model.harness, WorkspaceType.modelName(model.model)]
      .filter { !$0.isEmpty && $0 != "—" }
    metaField.stringValue = metaParts.joined(separator: " · ")

    cancelButton.isHidden = !model.running && !cancelling
    cancelButton.isEnabled = model.running && !cancelling
    let cancelW: CGFloat = 68
    cancelButton.frame = NSRect(x: w - pad - cancelW, y: 12, width: cancelW, height: 24)
    statusNote.frame = NSRect(x: w - pad - cancelW - 140, y: 16, width: 132, height: 16)
    let titleW = max(120, (cancelButton.isHidden ? w - pad : cancelButton.frame.minX - 8) - pad)
    titleField.frame = NSRect(x: pad, y: 12, width: titleW, height: 18)
    metaField.frame = NSRect(x: pad, y: 32, width: inner, height: 16)

    var y: CGFloat = 54
    if !model.statePath.isEmpty {
      statePathField.isHidden = false
      statePathField.stringValue = model.statePath.joined(separator: " → ")
      statePathField.frame = NSRect(x: pad, y: y, width: inner, height: 16)
      y += 20
    } else {
      statePathField.isHidden = true
    }

    let stats = [
      model.nodesSummary,
      model.budgetSummary,
      model.etaSummary.isEmpty ? "" : "ETA \(model.etaSummary)",
    ].filter { !$0.isEmpty }
    if !stats.isEmpty {
      budgetField.isHidden = false
      budgetField.stringValue = stats.joined(separator: " · ")
      budgetField.frame = NSRect(x: pad, y: y, width: inner, height: 16)
      y += 22
    } else {
      budgetField.isHidden = true
    }

    if !model.winningArtifact.isEmpty || !model.winner.isEmpty {
      artifactBox.isHidden = false
      container.effectiveAppearance.performAsCurrentDrawingAppearance {
        artifactBox.layer?.backgroundColor = StateTone.ok.color.withAlphaComponent(0.06).cgColor
        artifactBox.layer?.borderColor = StateTone.ok.color.withAlphaComponent(0.28).cgColor
      }
      artifactTitle.stringValue = model.winner.isEmpty ? "Result" : "Winner · \(model.winner)"
      artifactText.stringValue = model.winningArtifact
      let boxH: CGFloat = model.winningArtifact.isEmpty ? 30 : 88
      artifactBox.frame = NSRect(x: pad, y: y, width: inner, height: boxH)
      artifactTitle.frame = NSRect(x: 10, y: 6, width: inner - 74, height: 16)
      artifactCopy.isHidden = model.winningArtifact.isEmpty
      artifactCopy.frame = NSRect(x: inner - 56, y: 4, width: 48, height: 18)
      artifactText.frame = NSRect(x: 10, y: 26, width: inner - 20, height: max(0, boxH - 32))
      y += boxH + 10
    } else {
      artifactBox.isHidden = true
    }

    let segments = ["All"] + model.workers.prefix(5).map { "\($0.name) (\($0.status))" }
    workerPicker.segmentCount = segments.count
    for (idx, title) in segments.enumerated() {
      workerPicker.setLabel(title, forSegment: idx)
    }
    if selectedWorkerIndex >= segments.count { selectedWorkerIndex = 0 }
    workerPicker.selectedSegment = selectedWorkerIndex
    workerPicker.frame = NSRect(x: pad, y: y, width: inner, height: 22)
    y += 28

    logScroll.frame = NSRect(x: pad, y: y, width: inner, height: max(80, container.bounds.height - y - pad))
    renderLog()
  }

  private func renderLog() {
    // Strictly chronological order: newest lines last.
    let lines: [String]
    if selectedWorkerIndex == 0 || selectedWorkerIndex - 1 >= model.workers.count {
      if !model.combinedOutput.isEmpty {
        lines = model.combinedOutput
      } else {
        lines = model.workers.flatMap { worker in
          worker.output.map { "[\(worker.name)] \($0)" }
        }
      }
    } else {
      let worker = model.workers[selectedWorkerIndex - 1]
      var headerLines = [String]()
      if !worker.strategy.isEmpty { headerLines.append("Strategy: \(worker.strategy)") }
      if !worker.stateName.isEmpty { headerLines.append("State: \(worker.stateName)") }
      if !worker.output.isEmpty {
        lines = headerLines + worker.output
      } else if !worker.result.isEmpty {
        lines = headerLines + [worker.result]
      } else {
        lines = headerLines
      }
    }
    logView.string = lines.isEmpty ? "No output yet" : lines.joined(separator: "\n")
    logView.scrollToEndOfDocument(nil)
  }
}

@MainActor
private final class FlippedSwarmView: NSView {
  override var isFlipped: Bool { true }
}
