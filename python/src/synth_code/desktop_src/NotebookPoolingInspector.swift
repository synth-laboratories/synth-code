#if SYNTH_NOTEBOOK
import AppKit

/// A local calculation. The only external read is one explicitly approved public abstract.
@MainActor
final class NotebookPoolingInspector: NSView {
  var onAttach: ((String) -> Bool)?
  var onClose: (() -> Void)?
  var onSave: ((PoolingTrial) throws -> Void)?
  var onCitation: ((EvidenceCitation) throws -> Void)?
  var canRead: (() -> Bool)?
  private var trial = PoolingTrial()
  private var saved: PoolingTrial?
  private var reading: Task<Void, Never>?
  private var generation = UUID()
  private var offline = true
  private var requestsAllowed = true
  private(set) var source: NotebookPoolingRequest?
  private final class Page: NSView { override var isFlipped: Bool { true } }
  override var isFlipped: Bool { true }
  private let section = NSSegmentedControl(labels: ["Market simulator", "Proof explorer"],
                                            trackingMode: .selectOne, target: nil, action: nil)
  private let heading = NSTextField(wrappingLabelWithString: "")
  private let subtitle = NSTextField(labelWithString: "")
  private let labels = ["Correlation", "Pooled loss", "Benefit"].map { NSTextField(labelWithString: $0) }
  private let amounts = (0..<3).map { _ in NSTextField(labelWithString: "") }
  private let outcome = NSTextField(wrappingLabelWithString: "")
  private let formula = NSTextField(wrappingLabelWithString: "")
  private let derivation = NSTextField(wrappingLabelWithString: "")
  private let chart = NotebookPoolingChart(frame: .zero)
  private let proof = NotebookPoolingProof(frame: .zero)
  private let rho = NSSlider(value: 0, minValue: -100, maxValue: 100, target: nil, action: nil)
  private let weight = NSSlider(value: 50, minValue: 0, maxValue: 100, target: nil, action: nil)
  private let weightLabel = NSTextField(labelWithString: "")
  private let citation = NSTextField()
  private let notice = NSTextField(wrappingLabelWithString: "")
  private let scroll = NSScrollView()
  private let body = Page()
  private lazy var dismiss = Button("Close") { [weak self] in self?.onClose?() }
  private lazy var save: Button = Button("Save boundary") { [weak self] in self?.saveCase() }
  private lazy var restore: Button = Button("Open saved case") { [weak self] in
    guard let self, let saved else { return }
    self.set(saved)
    self.notice.stringValue = "Saved boundary · " + saved.summary
  }
  private lazy var attach = Button("Attach values") { [weak self] in self?.quote(false) }
  private lazy var quoteClaim = Button("Quote claim") { [weak self] in self?.quote(true) }
  private lazy var inspect: Button = Button("Inspect A1") { [weak self] in
    guard let self else { return }
    select(proof.selected == .errors ? .conclusion : .errors)
  }
  private lazy var lookup: Button = Button("Check citation") { [weak self] in self?.reviewCitation() }
  private lazy var localProof: Button = Button("Open local proof") { [weak self] in self?.showProof() }
  private var inProof: Bool { section.selectedSegment == 1 }

  override init(frame: NSRect) {
    super.init(frame: frame)
    section.selectedSegment = 0
    section.target = self
    section.action = #selector(changeSection)
    section.setAccessibilityIdentifier("pooling.section")
    section.setAccessibilityLabel("Local research view")
    heading.font = .systemFont(ofSize: 22, weight: .semibold)
    subtitle.font = .monospacedSystemFont(ofSize: 11, weight: .medium)
    outcome.font = .systemFont(ofSize: 16, weight: .medium)
    formula.font = .systemFont(ofSize: 14)
    derivation.font = .systemFont(ofSize: 15)
    derivation.isSelectable = true
    for text in labels + [subtitle, formula, weightLabel, notice] {
      text.textColor = NotebookWorkspace.quiet
    }
    for (slider, name) in [(rho, "Correlation"), (weight, "Weight of first customer")] {
      slider.setAccessibilityLabel(name)
      slider.isContinuous = true
      slider.target = self
      slider.action = #selector(changed)
    }
    rho.setAccessibilityIdentifier("pooling.correlation")
    weight.setAccessibilityIdentifier("pooling.weight")
    chart.onChange = { [weak self] value in
      guard let self else { return }
      set(.init(correlation: value, weight: trial.weight))
    }
    proof.onSelect = { [weak self] in self?.select($0) }
    citation.placeholderString = "arXiv ID"
    citation.setAccessibilityLabel("Public arXiv identifier")
    citation.setAccessibilityIdentifier("proof.citation")
    dismiss.symbol("xmark", help: "Close inspector", size: 14)
    save.isMain = true
    inspect.isMain = true
    for (control, id) in [(save, "pooling.save"), (restore, "pooling.restore"), (attach, "pooling.attach"),
                          (quoteClaim, "proof.quote"), (lookup, "proof.lookup"), (localProof, "proof.local")] {
      control.setAccessibilityIdentifier(id)
    }
    for view: NSView in [heading, subtitle, rho, weight, weightLabel, chart, outcome, formula, proof, inspect,
                         derivation, save, restore, attach, quoteClaim, citation, lookup, notice, localProof] { body.addSubview(view) }
    for view in labels + amounts { body.addSubview(view) }
    scroll.drawsBackground = false
    scroll.documentView = body
    scroll.hasVerticalScroller = true
    scroll.autohidesScrollers = true
    scroll.setAccessibilityLabel("Local calculation")
    addSubview(scroll)
    addSubview(section)
    addSubview(dismiss)
    reset(saved: nil, offline: true)
  }
  required init?(coder: NSCoder) { nil }

  override func viewDidMoveToWindow() {
    super.viewDidMoveToWindow()
    if window == nil { cancelReading() }
  }

  override func viewDidHide() {
    super.viewDidHide()
    if reading != nil { cancelReading() }
  }

  private func cancelReading() {
    if reading != nil { notice.stringValue = "Local proof · citation unchecked" }
    generation = UUID()
    reading?.cancel()
    reading = nil
    citation.isEditable = true
    lookup.isEnabled = requestsAllowed
  }

  func applyRules(_ rules: NotebookViewRules) {
    requestsAllowed = rules.askForCitation
    if !requestsAllowed { cancelReading() }
    lookup.isEnabled = requestsAllowed && reading == nil
    lookup.toolTip = requestsAllowed ? nil : "Network access off"
    attach.isEnabled = rules.prepareReply
    quoteClaim.isEnabled = rules.prepareReply
  }

  func connectionChanged(offline: Bool) {
    self.offline = offline
    if offline && reading != nil {
      cancelReading()
      record(.offline, id: citation.stringValue)
    }
  }

  func reset(saved: PoolingTrial?, offline: Bool, reference: EvidenceCitation? = nil) {
    cancelReading()
    self.saved = saved
    self.source = nil
    self.offline = offline
    citation.stringValue = reference?.identifier ?? ""
    notice.stringValue = reference?.label ?? (offline ? "Offline · local derivation" : "Local derivation")
    notice.toolTip = reference.map { $0.label + " · " + $0.time.formatted() }
    hasReference = reference != nil
    section.selectedSegment = 0
    proof.show(saved ?? PoolingTrial(), selected: .conclusion)
    set(saved ?? PoolingTrial())
    changeSection()
  }

  /// A proposed case never replaces a saved boundary until the owner saves it.
  func present(_ request: NotebookPoolingRequest) {
    cancelReading()
    source = request
    citation.stringValue = request.values.citation ?? ""
    notice.stringValue = request.values.citation == nil ? "Local calculation" : "Citation unchecked"
    notice.toolTip = nil
    hasReference = false
    section.selectedSegment = request.values.claim == nil ? 0 : 1
    proof.show(request.values.trial, selected: request.values.claim ?? .conclusion)
    set(request.values.trial)
    changeSection()
  }

  override func draw(_ dirtyRect: NSRect) {
    let dark = effectiveAppearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua
    studioPalette.rail(dark).setFill()
    dirtyRect.fill()
    NotebookChrome.rule(dark).setFill()
    NSRect(x: 0, y: 0, width: 1, height: bounds.height).fill()
  }

  override func viewDidChangeEffectiveAppearance() {
    super.viewDidChangeEffectiveAppearance()
    needsLayout = true
    chart.needsDisplay = true
    proof.needsDisplay = true
  }

  override func layout() {
    super.layout()
    section.frame = NSRect(x: 14, y: 13, width: max(1, min(322, bounds.width - 68)), height: 30)
    dismiss.frame = NSRect(x: max(0, bounds.width - 44), y: 13, width: 30, height: 30)
    scroll.frame = NSRect(x: 0, y: 53, width: bounds.width, height: max(0, bounds.height - 53))
    let available = scroll.contentSize.width
    let inset: CGFloat = available >= 510 ? 28 : 16
    let width = min(540, max(1, available - inset * 2))
    let x = floor((available - width) / 2)
    let small = width < 340
    let height: CGFloat = inProof ? (small ? 706 : 650) : (small ? 708 : 670)
    body.frame = NSRect(x: 0, y: 0, width: available, height: max(height, scroll.contentSize.height))
    func put(_ view: NSView, _ y: CGFloat, _ h: CGFloat, _ dx: CGFloat = 0, _ w: CGFloat? = nil) {
      view.frame = NSRect(x: x + dx, y: y, width: max(0, w ?? width), height: h)
    }
    put(subtitle, 15, 18)
    put(heading, 43, small ? 56 : 32)
    let y: CGFloat = small ? 112 : 96
    let half = floor((width - 8) / 2)
    if inProof {
      put(proof, y, 260)
      put(derivation, y + 278, small ? 123 : 88)
      let buttons = y + (small ? 413 : 378)
      put(inspect, buttons, 32, 0, half)
      put(quoteClaim, buttons, 32, half + 8, half)
      put(citation, buttons + 48, 26, 0, width - 137)
      put(lookup, buttons + 45, 32, width - 132, 132)
      put(notice, buttons + 84, 51, 0, localProof.isHidden ? width : width - 138)
      put(localProof, buttons + 94, 32, width - 134, 134)
    } else {
      let column = floor(width / 3)
      let dark = effectiveAppearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua
      for i in labels.indices {
        let left = CGFloat(i) * column
        put(labels[i], y, 19, left, column)
        put(amounts[i], y + 22, 32, left, column)
        let font = NSFont.monospacedDigitSystemFont(ofSize: small ? 18 : 24, weight: .medium)
        if amounts[i].font != font { amounts[i].font = font }
      }
      let accent = studioPalette.accent(dark)
      if amounts[2].textColor != accent { amounts[2].textColor = accent }
      put(chart, y + 73, 204)
      put(rho, y + 284, 28, 35, width - 40)
      put(outcome, y + 330, small ? 54 : 40)
      let f = y + (small ? 390 : 374)
      put(formula, f, 43)
      put(weightLabel, f + 50, 22, 0, 146)
      put(weight, f + 47, 28, 150, width - 150)
      put(save, f + 91, 32, 0, half)
      put(attach, f + 91, 32, half + 8, half)
      put(notice, f + 131, 48, 0, restore.isHidden ? width : width - 150)
      put(restore, f + 135, 32, width - 148, 148)
    }
  }

  @objc private func changeSection() {
    if !inProof && reading != nil { cancelReading() }
    heading.stringValue = inProof ? "Cancellation lemma" : "When errors move together"
    let simulation: [NSView] = [chart, rho, weight, weightLabel, outcome, formula, save, restore, attach]
    for view in simulation { view.isHidden = inProof }
    for view in labels + amounts { view.isHidden = inProof }
    for view: NSView in [proof, derivation, inspect, quoteClaim, citation, lookup] { view.isHidden = !inProof }
    localProof.isHidden = !inProof || !hasReference
    set(trial)
    scroll.contentView.scroll(to: .zero)
    scroll.reflectScrolledClipView(scroll.contentView)
    needsLayout = true
  }

  private var hasReference = false
  private func set(_ next: PoolingTrial) {
    guard next.valid else { return }
    trial = next
    let origin = source.map { $0.values.trial == next ? "REPLY #\($0.sequence)" : "ADJUSTED" } ?? "LOCAL"
    subtitle.stringValue = origin + (inProof ? "    /    FOUR CLAIMS" : "    /    TWO CUSTOMERS")
    rho.integerValue = next.correlation
    weight.integerValue = next.weight
    chart.show(next)
    amounts[0].stringValue = String(format: "%.2f", Double(next.correlation) / 100)
    amounts[1].stringValue = String(format: "%.2f", next.loss)
    amounts[2].stringValue = String(format: "%.1f%%", next.benefit * 100)
    weightLabel.stringValue = "Weights  \(next.weight)% / \(100 - next.weight)%"
    rho.toolTip = "Correlation " + amounts[0].stringValue
    weight.toolTip = weightLabel.stringValue
    rho.setAccessibilityLabel("Correlation · " + amounts[0].stringValue)
    weight.setAccessibilityLabel("Weight of first customer · \(next.weight)%")
    outcome.stringValue = next.interpretation
    formula.stringValue = next.formula
    select(proof.selected)
    restore.isHidden = inProof || saved == nil || saved == next
    save.title = next == saved ? "Boundary saved" : "Save boundary"
    save.setAccessibilityLabel(save.title)
    save.isEnabled = next != saved
    needsLayout = true
  }

  private func select(_ claim: PoolingTrial.Claim) {
    proof.show(trial, selected: claim)
    derivation.stringValue = claim.rawValue + "   ·   " + trial.title(claim) + "\n" + trial.detail(claim)
    inspect.title = claim == .errors ? "Conclusion" : "Inspect A1"
    inspect.setAccessibilityLabel(inspect.title)
  }

  @objc private func changed() { set(.init(correlation: rho.integerValue, weight: weight.integerValue)) }

  private func saveCase() {
    guard let onSave else { return }
    do { try onSave(trial); saved = trial; set(trial); notice.stringValue = "Saved in this thread" }
    catch { notice.stringValue = "Case unsaved" }
  }

  private func quote(_ claim: Bool) {
    let text = claim ? derivation.stringValue + "\n" + trial.summary : trial.report
    notice.stringValue = onAttach?("\n\n" + text) == true ? "Added to draft" : "Draft unavailable"
  }

  private func showProof() {
    section.selectedSegment = 1
    select(.conclusion)
    changeSection()
    derivation.scrollToVisible(derivation.bounds)
    window?.makeFirstResponder(derivation)
  }

  private func record(_ outcome: EvidenceCitation.Outcome, id: String, title: String? = nil) {
    let reference = EvidenceCitation(identifier: id, outcome: outcome, time: Date(), title: title)
    guard reference.valid else { return }
    notice.stringValue = reference.label
    notice.toolTip = reference.label + " · " + reference.time.formatted()
    hasReference = true
    localProof.isHidden = !inProof
    needsLayout = true
    do {
      guard let onCitation else { throw EvidenceError.unavailable }
      try onCitation(reference)
    } catch { notice.stringValue = "Unsaved · " + reference.label }
  }

  static func citationAlert(_ url: URL) -> NSAlert {
    let alert = NSAlert()
    alert.messageText = "Check this citation on arxiv.org?"
    alert.informativeText = url.absoluteString + "\nOne public lookup · no project files"
    alert.addButton(withTitle: "Stay offline")
    alert.addButton(withTitle: "Allow once")
    return alert
  }

  private func reviewCitation() {
    guard requestsAllowed else { return }
    guard reading == nil, let window, window.attachedSheet == nil else { return }
    let id = citation.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
    guard let url = EvidenceCitation.abstract(id) else {
      notice.stringValue = "Invalid arXiv identifier"
      return
    }
    citation.stringValue = id
    guard !offline, canRead?() == true else { return record(.offline, id: id) }
    let alert = Self.citationAlert(url)
    let token = generation
    alert.beginSheetModal(for: window) { [weak self] answer in
      guard let self, self.generation == token, self.window === window, !self.isHiddenOrHasHiddenAncestor,
            self.citation.stringValue == id else { return }
      guard answer == .alertSecondButtonReturn else { return self.record(.declined, id: id) }
      guard !self.offline, self.canRead?() == true else { return self.record(.offline, id: id) }
      self.notice.stringValue = "Checking " + id
      self.citation.isEditable = false
      self.lookup.isEnabled = false
      self.reading = Task { [weak self] in
        guard !Task.isCancelled, self?.generation == token else { return }
        guard self?.canRead?() == true else { self?.cancelReading(); return }
        let title = try? await Self.fetchTitle(url)
        guard let self, !Task.isCancelled, self.generation == token else { return }
        self.cancelReading()
        guard self.window != nil, self.citation.stringValue == id else { return }
        guard self.canRead?() == true else { return self.record(.offline, id: id) }
        self.record(title == nil ? .unavailable : .found, id: id, title: title)
      }
    }
  }

  private nonisolated static func fetchTitle(_ url: URL) async throws -> String? {
    let config = URLSessionConfiguration.ephemeral
    config.httpShouldSetCookies = false
    config.httpCookieStorage = nil
    config.urlCredentialStorage = nil
    config.urlCache = nil
    config.timeoutIntervalForResource = 10
    let session = URLSession(configuration: config, delegate: SingleLookup(), delegateQueue: nil)
    defer { session.invalidateAndCancel() }
    let (bytes, response) = try await session.bytes(from: url)
    guard let http = response as? HTTPURLResponse, http.statusCode == 200, http.url == url,
          http.mimeType == "text/html" else { return nil }
    var head = Data()
    let end = Data("</head>".utf8)
    for try await byte in bytes {
      guard !Task.isCancelled, head.count < 65_536 else { return nil }
      head.append(byte)
      if byte == 62, head.suffix(end.count).elementsEqual(end) { break }
    }
    return EvidenceCitation.publicTitle(in: String(decoding: head, as: UTF8.self))
  }
}

private final class SingleLookup: NSObject, URLSessionTaskDelegate {
  func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                  newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
    completionHandler(nil)
  }
}
#endif
