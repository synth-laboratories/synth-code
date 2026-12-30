#if SYNTH_NOTEBOOK
import AppKit

/// Values read by panels. All writes and route checks stay with the owning inspector.
@MainActor
enum NotebookEvidenceDisplay {
  @MainActor
  struct Controls {
    let heading: NSTextField, activity: NSProgressIndicator, summary: NSTextField, message: NSTextField
    let picker: NSPopUpButton, pairs: NotebookEvidenceRows, question: NSTextField
    let close, exclude, compare, review, history, more, retry: Button

    func install(in inspector: NotebookEvidenceInspector, select: Selector) {
      heading.font = .systemFont(ofSize: 18, weight: .semibold)
      activity.style = .spinning
      activity.controlSize = .small
      activity.isIndeterminate = true
      activity.isDisplayedWhenStopped = false
      activity.setAccessibilityLabel("Building local comparison")
      inspector.addSubview(activity)
      summary.font = .monospacedDigitSystemFont(ofSize: 13, weight: .medium)
      message.font = .systemFont(ofSize: 12, weight: .medium)
      message.textColor = StateTone.warn.color
      for field in [summary, message] { field.lineBreakMode = .byTruncatingTail; field.maximumNumberOfLines = 3 }
      close.symbol("xmark", help: "Close evidence", size: 14)
      picker.target = inspector
      picker.action = select
      picker.setAccessibilityLabel("Evidence version")
      question.placeholderString = "Follow-up question"
      question.setAccessibilityLabel("Follow-up question")
      question.font = .systemFont(ofSize: 15)
      question.lineBreakMode = .byWordWrapping
      question.cell?.wraps = true
      question.cell?.isScrollable = false
      question.delegate = inspector
      review.isMain = true
      for view: NSView in [heading, summary, message, picker, pairs, question, close,
                           exclude, compare, review, history, more, retry] { inspector.addSubview(view) }
    }

    func draw(_ rect: NSRect, in inspector: NotebookEvidenceInspector) {
      let dark = inspector.effectiveAppearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua
      inspector.studioPalette.paper(dark).setFill()
      rect.fill()
      NotebookChrome.rule(dark).setFill()
      NSRect(x: 0, y: 0, width: 1, height: inspector.bounds.height).fill()
    }

    func place(in bounds: NSRect) {
      let w = max(0, bounds.width - 28), h = bounds.height
      func place(_ view: NSView, _ y: CGFloat, _ height: CGFloat, _ offset: CGFloat = 0, _ width: CGFloat? = nil) {
        view.frame = NSRect(x: 14 + offset, y: y, width: max(0, width ?? w), height: max(0, height))
      }
      let low = h < 440
      place(heading, 13, 26, 0, w - 147)
      place(activity, 16, 16, w - 143, 16)
      place(more, 9, 30, w - 123, 94)
      place(close, 8, 32, w - 29, 29)
      place(picker, 45, 27)
      place(summary, 77, low ? 37 : 56)
      let line: CGFloat = low ? 118 : 136
      place(message, line, 36, 0, compare.isHidden && retry.isHidden ? w : w - 90)
      place(compare, line, 30, w - 90, 90)
      place(retry, line, 30, w - 85, 85)
      let box = low ? h - 88 : h - 112
      place(pairs, line + 38, box - line - 46)
      place(question, box, h - 52 - box)
      let unit = floor(w / 3)
      place(exclude, h - 42, 32, 0, unit)
      place(history, h - 42, 32, unit, unit)
      place(review, h - 42, 32, unit * 2, w - unit * 2)
    }
  }

  static func context(_ store: EvidenceStore, _ book: EvidenceBook, _ draft: EvidenceDraft) -> ContextEvidence {
    let source = draft.source
    var rows = ["Saved in this thread · \(source.label)", "Job · \(source.job.prefix(12))"]
    if !draft.question.isEmpty { rows.append("Question · Saved") }
    if let selected = draft.selected { rows.append("Selected · " + selected) }
    rows.append("Excluded · \(draft.excluded.count)")
    let related = book.sources.filter { source.compatible(with: $0) }
    if related.count > 1 {
      let versions = related.suffix(4).map { "#\($0.sequence)" }.joined(separator: ", ")
      rows.append(related.count > 4 ? "Recent results · " + versions : "Results · " + versions)
    }
    return ContextEvidence(file: store.url, revision: book.revision, detail: rows.joined(separator: "\n"))
  }

  static func attachment(_ draft: EvidenceDraft, _ sample: EvidenceSample) -> DraftAttachment? {
    struct Snapshot: Encodable {
      let source: EvidenceSource
      let selected: String?
      let measurement: EvidenceSample.Row?
      let filter: String
      let excluded: [String]
      let totals: EvidenceTotals
    }
    guard let totals = try? sample.measure(draft) else { return nil }
    let record = Snapshot(source: draft.source, selected: draft.selected,
                          measurement: sample.rows.first { $0.id == draft.selected }, filter: draft.filter.rawValue,
                          excluded: draft.excluded.sorted(), totals: totals)
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
    guard let data = try? encoder.encode(record), let text = String(data: data, encoding: .utf8) else { return nil }
    let name = "comparison-\(draft.source.sequence).json"
    let body = text.replacingOccurrences(of: "\n", with: "\n> ")
    return DraftAttachment(name: name, block: "\n\nAttachment · \(name)\n> \(body)")
  }

  static func results(_ book: EvidenceBook, in more: NSView, target: AnyObject, recovery: Selector, select: Selector) {
    let menu = NSMenu()
    if let recovered = book.recovered, !recovered.isEmpty {
      menu.addItem(.sectionHeader(title: "Recovered drafts"))
      for (index, draft) in recovered.enumerated() {
        let action = menu.addItem(withTitle: "\(index + 1). \(draft.source.label)", action: recovery, keyEquivalent: "")
        action.target = target
        action.representedObject = draft
      }
      menu.addItem(.separator())
    }
    let grouped = Dictionary(grouping: book.sources.filter { book.unread.contains($0.id) }) {
      "\($0.metric) · \($0.baseline) / \($0.candidate)"
    }
    let ordered: [(String, [EvidenceSource])] = grouped.sorted { lhs, rhs in
      if lhs.value.count != rhs.value.count { return lhs.value.count > rhs.value.count }
      return lhs.key < rhs.key
    }.map { ($0.key, $0.value) }
    for (name, items) in ordered + [("Unread", book.sources.filter { book.unread.contains($0.id) }),
                          ("Drafts", book.sources.filter(book.hasUnsentDraft)),
                          ("All results", book.sources)] where !items.isEmpty {
      let section = NSMenu()
      for source in items.reversed() {
        let item = section.addItem(withTitle: source.label, action: select, keyEquivalent: "")
        item.target = target
        item.representedObject = source
      }
      menu.addItem(withTitle: "\(name) · \(items.count)", action: nil, keyEquivalent: "").submenu = section
    }
    menu.popUp(positioning: nil, at: .zero, in: more)
  }

  static func history(_ book: EvidenceBook, in history: NSView, target: AnyObject, select: Selector) {
    let menu = NSMenu()
    for receipt in book.receipts.reversed() {
      let item = menu.addItem(withTitle: "#\(receipt.sequence)  ·  \(receipt.request.draft.source.label)",
                              action: select, keyEquivalent: "")
      item.representedObject = receipt
      item.target = target
    }
    menu.popUp(positioning: nil, at: .zero, in: history)
  }

  static func detail(_ heading: String, _ text: String) -> NSAlert {
    let alert = NSAlert()
    alert.messageText = heading
    let scroll = NSScrollView(frame: NSRect(x: 0, y: 0, width: 400, height: 200))
    scroll.hasVerticalScroller = true
    let body = NSTextView(frame: scroll.bounds)
    body.font = .systemFont(ofSize: 14)
    body.isRichText = false
    body.string = text
    body.setAccessibilityLabel(heading)
    body.setAccessibilityIdentifier("comparison.text")
    body.isEditable = false
    body.isVerticallyResizable = true
    body.textContainer?.widthTracksTextView = true
    body.textContainerInset = NSSize(width: 8, height: 8)
    scroll.documentView = body
    alert.accessoryView = scroll
    return alert
  }

  /// Lead with the measured comparison. The scroll view retains the complete, unmodified message.
  static func summary(_ request: EvidenceRequest) -> String {
    let draft = request.draft
    let source = draft.source
    let ids = draft.excluded.sorted()
    let excluded = ids.prefix(3).joined(separator: ", ") + (ids.count > 3 ? " +\(ids.count - 3)" : "")
    let selection = draft.selected.map { "Selected \($0)" }
    let omitted = excluded.isEmpty ? nil : "Excluded " + excluded
    let details = [selection, omitted].compactMap { $0 }.joined(separator: " · ")
    let retained = "\(source.label) · \(request.totals.retained) of \(source.count) pairs"
    return [retained, details, request.totals.summary(source)].filter { !$0.isEmpty }.joined(separator: "\n")
  }

  static func receipt(_ receipt: EvidenceReceipt, answered: Bool) -> NSAlert {
    let alert = Self.detail("Sent · #\(receipt.sequence)",
      receipt.request.body + "\n\n\(receipt.received.formatted()) · \(receipt.request.operation)")
    alert.informativeText = summary(receipt.request)
    alert.addButton(withTitle: "Replay")
    alert.addButton(withTitle: "Close")
    alert.addButton(withTitle: "Export JSON…")
    if answered { alert.addButton(withTitle: "Show answer") }
    return alert
  }

  static func changes(_ comparison: EvidenceVersionReview) -> NSAlert {
    let text = comparison.original.details + "\n\n" + comparison.alternative.details
    let alert = Self.detail("What changed?", text)
    alert.informativeText = comparison.summary
    alert.addButton(withTitle: "Keep " + comparison.original.label)
    alert.addButton(withTitle: comparison.savedCopy == nil ? "Update a copy" : "Open copy")
    alert.addButton(withTitle: "Cancel")
    return alert
  }

  static func review(_ request: EvidenceRequest, retry: Bool) -> NSAlert {
    let alert = Self.detail("Review follow-up · #\(request.draft.source.sequence)", request.body)
    let status = !retry ? "Draft · No raw file or other threads" : "Delivery unconfirmed · Original request ID"
    alert.informativeText = summary(request) + "\n" + status
    alert.addButton(withTitle: !retry ? "Edit draft" : "Cancel")
    alert.addButton(withTitle: !retry ? "Send with #\(request.draft.source.sequence)" : "Retry same send")
    return alert
  }

  static func reproduction(_ receipt: EvidenceReceipt, on sample: EvidenceSample) throws -> NSAlert {
    let request = receipt.request
    let totals = try request.replay(on: sample)
    let heading = "Reproduced · \(totals.retained) retained"
    let alert = Self.detail(heading, request.body)
    alert.informativeText = summary(request) + "\nMatched the saved comparison · Message #\(receipt.sequence)"
    alert.addButton(withTitle: "Done")
    alert.addButton(withTitle: "Open source")
    alert.addButton(withTitle: "Export JSON…")
    return alert
  }

  static func writeReceipt(_ receipt: EvidenceReceipt, to url: URL) throws {
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
    try VisualPanelFileIO.writeAtomically(try encoder.encode(receipt), to: url)
  }

  private static func export(_ receipt: EvidenceReceipt, window: NSWindow, active: @escaping () -> Bool,
                             failed: @escaping (Error) -> Void) {
    guard active(), window.attachedSheet == nil else { return }
    let panel = NSSavePanel()
    panel.nameFieldStringValue = "comparison-\(receipt.sequence).json"
    panel.beginSheetModal(for: window) { response in
      guard response == .OK, let url = panel.url, active() else { return }
      do { try writeReceipt(receipt, to: url) } catch { failed(error) }
    }
  }

  /// Replay is a checked local read. The receipt presenter has no reference to a send callback.
  static func present(_ receipt: EvidenceReceipt, answered: Bool, owner: Destination, window: NSWindow,
                      read: @escaping NotebookEvidenceInspector.Read, active: @escaping () -> Bool,
                      answer: @escaping () -> Void, open: @escaping () -> Void,
                      failed: @escaping (Error) -> Void) {
    let alert = Self.receipt(receipt, answered: answered)
    alert.beginSheetModal(for: window) { result in
      guard active() else { return }
      if answered && result.rawValue == NSApplication.ModalResponse.alertFirstButtonReturn.rawValue + 3 {
        answer()
      } else if result == .alertThirdButtonReturn {
        Self.export(receipt, window: window, active: active, failed: failed)
      } else if result == .alertFirstButtonReturn {
        Task {
          do {
            let sample = try await read(owner, receipt.request.draft.source)
            guard active(), window.attachedSheet == nil else { return }
            let replay = try Self.reproduction(receipt, on: sample)
            replay.beginSheetModal(for: window) { response in
              guard active() else { return }
              if response == .alertSecondButtonReturn { open() }
              if response == .alertThirdButtonReturn {
                Self.export(receipt, window: window, active: active, failed: failed)
              }
            }
          } catch { if active() { failed(error) } }
        }
      }
    }
  }
}

extension NotebookEvidenceInspector {
  func bindTranscript(to desktop: Desktop) {
    onAnswer = { [weak self, weak desktop] operation in desktop?.revealAnswer(operation, from: self) }
    desktop.comparisonAttachment = { [weak self] in self?.comparisonFile(for: $0) }
    attachSelection = { [weak desktop] route, file in desktop?.reviewComparison(route, file: file) }
  }
}
#endif
