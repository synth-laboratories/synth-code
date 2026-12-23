import AppKit
import SwiftUI

/// Draws what an evidence panel holds. The words, numbers and states are the document's own.
struct EvidenceReport: SwiftUI.View {
  let content: EvidenceContent

  var body: some SwiftUI.View {
    Group {
      switch content {
      case .document(let found): MeasuredReport(found: found)
      case .refused(let refusal):
        Text(verbatim: refusal.cause)
          .foregroundStyle(.secondary)
          .help(refusal.code)
          .padding(16)
      }
    }
    .font(.system(size: 13))
    .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
    .background(Color(nsColor: .textBackgroundColor))
  }
}

@MainActor
final class EvidenceReportHost: NSHostingView<EvidenceReport> {
  init(_ content: EvidenceContent) {
    super.init(rootView: EvidenceReport(content: content))
    sizingOptions = []
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { nil }

  @available(*, unavailable)
  required init(rootView: EvidenceReport) { fatalError("init(_:) builds the report") }

  func show(_ next: EvidenceContent) {
    if next != rootView.content { rootView = EvidenceReport(content: next) }
  }
}

private struct MeasuredReport: SwiftUI.View {
  let found: EvidenceDocument

  var body: some SwiftUI.View {
    ScrollView {
      VStack(alignment: .leading, spacing: 12) {
        Text(verbatim: found.summary)
        if let failure = found.failure { note(failure, .err) }
        if let dropped = found.dropped { note("\(dropped.count) dropped: \(dropped.reason)", .warn) }
        if !found.rows.isEmpty {
          ViewThatFits(in: .horizontal) {
            EvidenceTable(found: found)
            ScrollView(.horizontal) { EvidenceTable(found: found) }
          }
        }
        note([found.origin, found.measuredAt.map(Moment.exact)].compactMap { $0 }.joined(separator: " · "), .muted)
      }
      .frame(maxWidth: .infinity, alignment: .leading)
      .padding(16)
    }
  }

  private func note(_ text: String, _ tone: StateTone) -> some SwiftUI.View {
    Text(verbatim: text).font(.system(size: 12)).foregroundStyle(Color(nsColor: tone.color)).textSelection(.enabled)
  }
}

private struct EvidenceTable: SwiftUI.View {
  let found: EvidenceDocument

  var body: some SwiftUI.View {
    Grid(horizontalSpacing: 0, verticalSpacing: 0) {
      GridRow {
        Text(verbatim: EvidenceDocument.rowHeading(view: found.view))
          .foregroundStyle(.secondary).fontWeight(.medium)
          .frame(maxWidth: .infinity, minHeight: 28, alignment: .leading)
        ForEach(found.columns, id: \.key) { column in
          cell("\(column.label) (\(column.unit))").foregroundStyle(.secondary).fontWeight(.medium)
        }
      }
      .accessibilityHidden(true)
      ForEach(found.rows) { row in
        Divider()
        GridRow {
          Text(verbatim: row.label)
            .lineLimit(1)
            .frame(maxWidth: .infinity, minHeight: 28, alignment: .leading)
            .background(ground(row))
            .help(row.label)
            .accessibilityLabel(row.spoken)
            .accessibilityAddTraits(row.id == found.selected ? .isSelected : [])
          ForEach(Array(zip(found.columns, row.readings)), id: \.0.key) { _, reading in
            cell(reading.text)
              .foregroundStyle(reading.isMissing ? AnyShapeStyle(.secondary) : AnyShapeStyle(.primary))
              .background(ground(row))
              .help(reading.spoken)
              .accessibilityHidden(true)
          }
        }
      }
    }
    .font(.system(size: 12).monospacedDigit())
  }

  private func cell(_ text: String) -> some SwiftUI.View {
    Text(verbatim: text)
      .lineLimit(1)
      .fixedSize()
      .padding(.leading, 20)
      .frame(maxWidth: .infinity, minHeight: 28, alignment: .trailing)
  }

  private func ground(_ row: EvidenceDocument.Row) -> Color {
    row.id == found.selected ? Color(nsColor: StateTone.accent.color).opacity(0.12) : .clear
  }
}

/// The newest run on one line of the pill. A click opens the view that the document names.
@MainActor
final class EvidenceLine: NSView {
  static let lineHeight: CGFloat = 20

  private let host = NSHostingView(rootView: PillEvidence(found: nil))
  private(set) var found: EvidenceDocument?
  var onOpen: (String) -> Void = { _ in }

  override var isFlipped: Bool { true }

  override init(frame: NSRect) {
    super.init(frame: frame)
    host.sizingOptions = []
    addSubview(host)
    setAccessibilityElement(true)
    setAccessibilityRole(.button)
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { nil }

  func show(_ next: EvidenceDocument?) {
    isHidden = next == nil
    guard next != found else { return }
    found = next
    host.rootView = PillEvidence(found: next)
    toolTip = next.map { "\($0.title) · \($0.pill.text)" }
  }

  override func layout() {
    super.layout()
    host.frame = bounds
  }

  override func accessibilityLabel() -> String? { found?.pillSpoken(now: .now) }
  override func hitTest(_ point: NSPoint) -> NSView? { super.hitTest(point) == nil ? nil : self }
  override func mouseDown(with event: NSEvent) { _ = open() }
  override func accessibilityPerformPress() -> Bool { open() }

  private func open() -> Bool {
    guard let found, !isHiddenOrHasHiddenAncestor else { return false }
    onOpen(found.pill.opens)
    return true
  }
}

struct PillEvidence: SwiftUI.View {
  let found: EvidenceDocument?

  var body: some SwiftUI.View {
    if let found {
      TimelineView(.periodic(from: .now, by: 30)) { context in
        let face = found.pillFace(now: context.date)
        HStack(spacing: 6) {
          Text(verbatim: face.text)
            .fontWeight(.medium)
            .foregroundStyle(Color(nsColor: face.tone.color))
          Text(verbatim: found.pill.text).truncationMode(.tail)
          Spacer(minLength: 0)
        }
        .lineLimit(1)
        .font(.system(size: 12))
      }
    }
  }
}
