import AppKit
import SwiftUI

// MARK: - Drawing

/// Hosts the report. A row click must make a non-activating panel key, or arrow keys never arrive.
@MainActor
final class PanelReportHost: NSHostingView<PanelReport> {
  let model: BlockPanelModel

  init(model: BlockPanelModel) {
    self.model = model
    super.init(rootView: PanelReport(model: model))
    sizingOptions = []
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { nil }

  @available(*, unavailable)
  required init(rootView: PanelReport) { fatalError("init(model:) builds the report") }

  override var needsPanelToBecomeKey: Bool { model.rows != nil }
  override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
}

private enum PanelInk {
  /// The resize grip covers the bottom right corner of a floating panel.
  static let gripWidth: CGFloat = 36
  @MainActor static var accent: Color { Color(nsColor: StateTone.accent.color) }

  /// The ground of the conversation and of evidence.
  static let paper = Color(nsColor: .textBackgroundColor)
  @MainActor static var bad: Color { Color(nsColor: StateTone.err.color) }

  static func track(_ scheme: ColorScheme) -> Color {
    Color(white: scheme == .dark ? 0.24 : 0.91)
  }

  static func trackBorder(_ scheme: ColorScheme) -> Color {
    Color(white: scheme == .dark ? 0.34 : 0.84)
  }

  static func cardSurface(_ scheme: ColorScheme) -> Color {
    Color(white: scheme == .dark ? 0.16 : 0.975)
  }

  static func cardBorder(_ scheme: ColorScheme) -> Color {
    Color(white: scheme == .dark ? 0.27 : 0.88)
  }
}

/// What a short panel gives up beside a draft so that three rows stay on screen, with a refusal or without.
/// A refusal decides nothing here: it comes and goes, and must not resize the rows.
private enum PanelFit {
  case full, foldedDraft, tight

  init(height: CGFloat, style: NativeDataPanel.Style, draft: DraftState) {
    guard draft != .none else {
      self = .full
      return
    }
    let threeRows: CGFloat = style == .table ? 144 : 186
    let besideFoldedDraft: CGFloat = 108
    let besideOpenDraft: CGFloat = 172
    if height < besideFoldedDraft + threeRows {
      self = .tight
    } else if height < besideOpenDraft + threeRows {
      self = .foldedDraft
    } else {
      self = .full
    }
  }

  var isTight: Bool { self == .tight }
}

struct PanelReport: SwiftUI.View {
  @ObservedObject var model: BlockPanelModel

  var body: some SwiftUI.View {
    Group {
      switch model.content {
      case .plain(let panel): PlainReport(panel: panel)
      case .block(let rows): BlockReport(model: model, rows: rows)
      case .refused(let refusal): RefusedReport(refusal: refusal)
      }
    }
    .font(.system(size: 14))
    .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
    .background(PanelInk.paper)
  }
}

private struct RefusedReport: SwiftUI.View {
  let refusal: BlockDecodeRefusal
  @Environment(\.colorScheme) private var scheme

  var body: some SwiftUI.View {
    HStack(alignment: .center, spacing: 8) {
      Image(systemName: "exclamationmark.triangle.fill")
        .font(.system(size: 12, weight: .semibold))
        .foregroundStyle(PanelInk.bad)
      Text(verbatim: refusal.label)
        .font(.system(size: 13.5, weight: .medium))
        .foregroundStyle(Color.primary)
    }
    .padding(.horizontal, 14)
    .padding(.vertical, 10)
    .background(
      RoundedRectangle(cornerRadius: 9, style: .continuous)
        .fill(PanelInk.cardSurface(scheme))
        .overlay(
          RoundedRectangle(cornerRadius: 9, style: .continuous)
            .strokeBorder(PanelInk.bad.opacity(0.35), lineWidth: 0.85)
        )
    )
    .padding(18)
    .help(refusal.details)
    .accessibilityElement(children: .combine)
  }
}

private struct PlainReport: SwiftUI.View {
  let panel: NativeDataPanel
  @Environment(\.colorScheme) private var scheme

  var body: some SwiftUI.View {
    ScrollView {
      VStack(alignment: .leading, spacing: 14) {
        PanelHeading(panel: panel)
        switch panel.style {
        case .metrics:
          LazyVGrid(columns: [GridItem(.adaptive(minimum: 132), spacing: 10)], spacing: 10) {
            ForEach(panel.rows.indices, id: \.self) { index in
              let row = panel.rows[index]
              VStack(alignment: .leading, spacing: 5) {
                MetricLabel(row: row)
                MetricValue(row: row)
              }
              .frame(maxWidth: .infinity, alignment: .leading)
              .padding(.horizontal, 12)
              .padding(.vertical, 10)
              .background(
                RoundedRectangle(cornerRadius: 10, style: .continuous)
                  .fill(PanelInk.cardSurface(scheme))
                  .overlay(
                    RoundedRectangle(cornerRadius: 10, style: .continuous)
                      .strokeBorder(
                        row.failed ? PanelInk.bad.opacity(0.45) : PanelInk.cardBorder(scheme),
                        lineWidth: 0.85)
                  )
              )
              .accessibilityElement(children: .ignore)
              .accessibilityLabel(row.label)
              .accessibilityValue(panel.spoken(row))
            }
          }
        case .bars, .table:
          ColumnHeadings(panel: panel)
          ForEach(panel.rows.indices, id: \.self) { index in
            VStack(spacing: 7) {
              RowText(row: panel.rows[index], columns: panel.columns)
              RowRule(panel: panel, row: panel.rows[index], last: index + 1 == panel.rows.count)
            }
            .accessibilityElement(children: .ignore)
            .accessibilityLabel(panel.rows[index].label)
            .accessibilityValue(panel.spoken(panel.rows[index]))
          }
        }
      }
      .frame(maxWidth: .infinity, alignment: .leading)
      .padding(18)
    }
  }
}

/// What the rows are, and over their values the one unit they share.
private struct PanelHeading: SwiftUI.View {
  let panel: NativeDataPanel
  /// Beside named columns the unit stands over the value.
  private var unit: String { panel.columns.isEmpty ? panel.unit : "" }
  var body: some SwiftUI.View {
    if !panel.subtitle.isEmpty || !unit.isEmpty {
      HStack(alignment: .firstTextBaseline, spacing: 12) {
        Text(verbatim: panel.subtitle)
        Spacer(minLength: 0)
        Text(verbatim: unit)
          .fontWeight(.medium)
          .monospacedDigit()
          .fixedSize()
          .accessibilityLabel("Unit")
          .accessibilityValue(unit)
      }
      .font(.system(size: 12.5))
      .foregroundStyle(.secondary)
    }
  }
}

private struct MetricLabel: SwiftUI.View {
  let row: NativeDataPanel.Row
  var body: some SwiftUI.View {
    HStack(spacing: 5) {
      if row.failed {
        Circle()
          .fill(PanelInk.bad)
          .frame(width: 5.5, height: 5.5)
      }
      Text(verbatim: row.label)
        .font(.system(size: 12, weight: .medium))
        .foregroundStyle(.secondary)
        .lineLimit(1)
        .truncationMode(.tail)
    }
  }
}

private struct MetricValue: SwiftUI.View {
  let row: NativeDataPanel.Row
  var size: CGFloat = 23
  var body: some SwiftUI.View {
    Text(verbatim: row.value)
      .font(.system(size: size, weight: .semibold))
      .monospacedDigit()
      .foregroundStyle(row.failed ? PanelInk.bad : Color.primary)
  }
}

/// The names over a table with named columns. A two-field table has none.
private struct ColumnHeadings: SwiftUI.View {
  let panel: NativeDataPanel
  private var columns: [BlockColumn] { panel.columns }
  var body: some SwiftUI.View {
    if !columns.isEmpty {
      VStack(spacing: 6) {
        HStack(alignment: .lastTextBaseline, spacing: 12) {
          Color.clear.frame(maxWidth: .infinity).frame(height: 1)
          Text(verbatim: panel.unit.isEmpty ? "Value" : "Value (\(panel.unit))")
            .frame(maxWidth: .infinity, alignment: .trailing)
          ForEach(columns, id: \.name) { column in
            Text(verbatim: column.heading).multilineTextAlignment(column.isNumber ? .trailing : .leading)
              .frame(maxWidth: .infinity, alignment: column.isNumber ? .trailing : .leading)
          }
        }
        .font(.system(size: 12, weight: .medium))
        .monospacedDigit()
        .foregroundStyle(.secondary)
        Divider().opacity(0.7)
      }
      // Each row is read with the names of its columns.
      .accessibilityHidden(true)
    }
  }
}

/// A row under `ColumnHeadings`: every column has one share of the width.
private struct ColumnRow: SwiftUI.View {
  let row: NativeDataPanel.Row
  let columns: [BlockColumn]
  var body: some SwiftUI.View {
    HStack(alignment: .firstTextBaseline, spacing: 12) {
      Text(verbatim: row.label).frame(maxWidth: .infinity, alignment: .leading)
      Text(verbatim: row.value).fontWeight(.semibold).multilineTextAlignment(.trailing)
        .foregroundStyle(row.failed ? PanelInk.bad : Color.primary)
        .frame(maxWidth: .infinity, alignment: .trailing)
      ForEach(columns.indices, id: \.self) { index in
        let cell = row.cells[index]
        Text(verbatim: cell.text)
          .foregroundStyle(cell.isMissing ? Color.secondary : Color.primary)
          .multilineTextAlignment(columns[index].isNumber ? .trailing : .leading)
          .frame(maxWidth: .infinity, alignment: columns[index].isNumber ? .trailing : .leading)
      }
    }
    .monospacedDigit()
    .lineLimit(2)
  }
}

private struct RowText: SwiftUI.View {
  let row: NativeDataPanel.Row
  var columns: [BlockColumn] = []
  var body: some SwiftUI.View {
    if columns.isEmpty { pair } else { ColumnRow(row: row, columns: columns) }
  }

  private var pair: some SwiftUI.View {
    HStack(alignment: .firstTextBaseline, spacing: 12) {
      Text(verbatim: row.label)
      Spacer(minLength: 0)
      Text(verbatim: row.value)
        .fontWeight(.semibold)
        .monospacedDigit()
        .multilineTextAlignment(.trailing)
        .foregroundStyle(row.failed ? PanelInk.bad : Color.primary)
    }
  }
}

/// The bar of a bar row, or the line between table rows.
private struct RowRule: SwiftUI.View {
  let panel: NativeDataPanel
  let row: NativeDataPanel.Row
  let last: Bool
  var barHeight: CGFloat = 7
  @Environment(\.colorScheme) private var scheme

  var body: some SwiftUI.View {
    switch panel.style {
    case .bars:
      if let value = row.number {
        let ratio = max(0, min(1, value / panel.scale))
        GeometryReader { area in
          let barWidth = ratio > 0 ? max(3, area.size.width * ratio) : 0
          Capsule()
            .fill(PanelInk.track(scheme))
            .overlay(Capsule().strokeBorder(PanelInk.trackBorder(scheme), lineWidth: 0.5))
            .overlay(alignment: .leading) {
              if barWidth > 0 {
                Capsule()
                  .fill(row.failed ? PanelInk.bad : PanelInk.accent)
                  .frame(width: min(area.size.width, barWidth))
              }
            }
        }.frame(height: barHeight)
      } else if row.failed {
        Capsule().fill(PanelInk.bad.opacity(0.24)).frame(height: 4)
      }
    case .table, .metrics:
      if !last { Divider().opacity(0.6) }
    }
  }
}

private struct BlockReport: SwiftUI.View {
  @ObservedObject var model: BlockPanelModel
  let rows: BlockRows
  @FocusState private var focus: Field?
  @Environment(\.colorScheme) private var scheme

  private enum Field: Hashable { case filter, rows }

  var body: some SwiftUI.View {
    GeometryReader { area in report(PanelFit(height: area.size.height, style: rows.panel.style, draft: model.draft)) }
  }

  private func report(_ fit: PanelFit) -> some SwiftUI.View {
    VStack(spacing: 0) {
      toolbar(fit)
      Divider()
      ScrollViewReader { scroll in
        ScrollView { list(fit) }
          .focusable()
          .focused($focus, equals: .rows)
          .focusEffectDisabled()
          .onMoveCommand { direction in
            if direction == .up || direction == .left { model.move(.previous) }
            if direction == .down || direction == .right { model.move(.next) }
          }
          .overlay {
            if focus == .rows && rows.block.view.selected == nil {
              Rectangle().strokeBorder(PanelInk.accent, lineWidth: 1.5).allowsHitTesting(false)
            }
          }
          .onChange(of: rows.block.view.selected) { _, selected in
            guard let item = rows.drawn.first(where: { $0.id == selected }) else { return }
            scroll.scrollTo(item.id)
            AccessibilityNotification.Announcement("\(item.row.label), \(rows.panel.spoken(item.row)), selected").post()
          }
          .onChange(of: refusal) { _, refusal in
            if let refusal { AccessibilityNotification.Announcement(refusal.label).post() }
          }
      }
      DraftCard(model: model, folds: fit != .full)
      status(fit)
    }
  }

  private func toolbar(_ fit: PanelFit) -> some SwiftUI.View {
    HStack(spacing: 8) {
      TextField("Filter", text: Binding(get: { model.filterText }, set: { model.typeFilter($0) }))
        .textFieldStyle(.roundedBorder)
        .focused($focus, equals: .filter)
        .onSubmit { model.commitFilter() }
        .onChange(of: focus) { _, now in model.editFilter(now == .filter) }
        .accessibilityLabel("Filter rows")
      if let count = rows.hiddenCount {
        Text(verbatim: count).font(.system(size: 12)).monospacedDigit().foregroundStyle(.secondary).fixedSize()
      }
      sortMenu
      if !rows.block.view.isDefault {
        SwiftUI.Button("Reset") { model.reset() }.controlSize(.small).fixedSize()
          .accessibilityLabel("Reset view")
      }
    }
    .font(.system(size: 13))
    .padding(.horizontal, 20)
    .padding(.vertical, fit.isTight ? 5 : 10)
  }

  private var sortMenu: some SwiftUI.View {
    let sort = rows.block.view.sort
    let caption = sort == .given ? "Sort" : "\(sort.by.title(rows.panel.columns)) \(sort.direction.arrow)"
    return Menu {
      Picker("Order by", selection: Binding(
        get: { sort.by }, set: { model.order(BlockSort(by: $0, direction: sort.direction)) })
      ) {
        ForEach(BlockSortKey.common + rows.panel.columns.map { .column($0.name) }, id: \.self) {
          Text(verbatim: $0.title(rows.panel.columns)).tag($0)
        }
      }.pickerStyle(.inline)
      Picker("Direction", selection: Binding(
        get: { sort.direction }, set: { model.order(BlockSort(by: sort.by, direction: $0)) })
      ) {
        ForEach(BlockDirection.allCases, id: \.self) { Text($0.title).tag($0) }
      }.pickerStyle(.inline)
    } label: {
      // One text: a menu puts an image of its own before the words.
      Text("\(caption) \(Image(systemName: "chevron.down"))")
    }
    // The menu's own arrow is the system's blue.
    .menuStyle(.button)
    .menuIndicator(.hidden)
    .controlSize(.small)
    .fixedSize()
    .accessibilityLabel("Sort rows")
    .accessibilityValue("\(sort.by.title(rows.panel.columns)), \(sort.direction.title)")
  }

  private func list(_ fit: PanelFit) -> some SwiftUI.View {
    VStack(alignment: .leading, spacing: 0) {
      if !fit.isTight { subtitle.padding(.bottom, 8) }
      if rows.drawn.isEmpty {
        Text("No matching rows").foregroundStyle(.secondary).padding(10)
      }
      switch rows.panel.style {
      case .metrics where !fit.isTight:
        LazyVGrid(columns: [GridItem(.adaptive(minimum: 132), spacing: 8, alignment: .top)], spacing: 8) {
          ForEach(rows.drawn) { item in
            let highlighted = model.highlight(item.id) != .none
            selectable(item, padding: 10) {
              VStack(alignment: .leading, spacing: 5) {
                MetricLabel(row: item.row)
                // A long word gets smaller type before it breaks.
                ViewThatFits(in: .horizontal) {
                  MetricValue(row: item.row)
                  MetricValue(row: item.row, size: 18)
                }
              }
              .frame(maxWidth: .infinity, alignment: .leading)
            }
            .background(
              RoundedRectangle(cornerRadius: 10, style: .continuous)
                .fill(highlighted ? Color.clear : PanelInk.cardSurface(scheme))
                .overlay(
                  RoundedRectangle(cornerRadius: 10, style: .continuous)
                    .strokeBorder(
                      highlighted
                        ? Color.clear
                        : item.row.failed ? PanelInk.bad.opacity(0.45) : PanelInk.cardBorder(scheme),
                      lineWidth: 0.85)
                )
            )
          }
        }
      case .bars, .table, .metrics:
        if !rows.drawn.isEmpty { ColumnHeadings(panel: rows.panel).padding(.horizontal, 10) }
        ForEach(rows.drawn) { item in
          selectable(item, padding: fit.isTight ? (rows.panel.style == .bars ? 3 : 5) : 9) {
            VStack(spacing: fit.isTight ? 2 : 7) {
              RowText(row: item.row, columns: rows.panel.columns)
              RowRule(panel: rows.panel, row: item.row, last: true, barHeight: fit.isTight ? 4 : 7)
            }
          }
          if rows.panel.style != .bars && item.id != rows.drawn.last?.id {
            Divider().padding(.horizontal, 10).opacity(touchesHighlight(item.id) ? 0 : 0.6)
          }
        }
      }
      if fit.isTight { subtitle.padding(.vertical, 6) }
    }
    .frame(maxWidth: .infinity, alignment: .leading)
    .padding(.horizontal, 10)
    .padding(.vertical, fit.isTight ? 3 : 12)
  }

  @ViewBuilder private var subtitle: some SwiftUI.View {
    PanelHeading(panel: rows.panel).padding(.horizontal, 10)
  }

  private func touchesHighlight(_ row: RowID) -> Bool {
    let below = rows.drawn.drop { $0.id != row }.dropFirst().first
    return model.highlight(row) != .none || below.map { model.highlight($0.id) != .none } == true
  }

  private func selectable<Content: SwiftUI.View>(
    _ item: BlockRows.Item, padding: CGFloat, @ViewBuilder _ content: () -> Content
  ) -> some SwiftUI.View {
    let highlight = model.highlight(item.id)
    let choose = {
      focus = .rows
      if highlight == .saved && NSEvent.modifierFlags.contains(.command) {
        model.clearSelection()
      } else {
        model.select(item.id)
      }
    }
    return content()
      .padding(.horizontal, 10)
      .padding(.vertical, padding)
      .background(HighlightShape(highlight: highlight))
      .contentShape(Rectangle())
      .onTapGesture(perform: choose)
      .accessibilityElement(children: .ignore)
      .accessibilityLabel(item.row.label)
      .accessibilityValue(rows.panel.spoken(item.row))
      .accessibilityAddTraits(highlight == .saved ? [.isButton, .isSelected] : .isButton)
      .accessibilityAction(.default, choose)
      .accessibilityActions {
        if highlight == .saved { SwiftUI.Button("Clear selection") { model.clearSelection() } }
      }
      .id(item.id)
  }

  @ViewBuilder private func status(_ fit: PanelFit) -> some SwiftUI.View {
    let range = rows.block.view.filter?.range(rows.panel.columns)
    let lost = rows.block.view.lost
    if range != nil || lost != nil || refusal != nil {
      Divider()
      HStack(spacing: 12) {
        if let range { Text(verbatim: range).foregroundStyle(.secondary) }
        if let lost { Text(verbatim: lost.label).foregroundStyle(.secondary) }
        if let refusal { RefusalText(refusal: refusal) }
        Spacer(minLength: PanelInk.gripWidth)
      }
      .font(.system(size: 12))
      .lineLimit(1)
      .padding(.leading, 20)
      .padding(.vertical, fit.isTight ? 4 : 7)
    }
  }

  private var refusal: BlockCallRefusal? { model.refused?.reason }
}

/// A saved row is filled. A row still waiting for the app is only outlined.
private struct HighlightShape: SwiftUI.View {
  let highlight: RowHighlight

  var body: some SwiftUI.View {
    let shape = RoundedRectangle(cornerRadius: 10, style: .continuous)
    switch highlight {
    case .none: Color.clear
    case .saved:
      shape
        .fill(PanelInk.accent.opacity(0.15))
        .strokeBorder(PanelInk.accent.opacity(0.58), lineWidth: 1)
    case .waiting:
      shape.strokeBorder(PanelInk.accent.opacity(0.58), lineWidth: 1)
    case .refused:
      shape
        .fill(PanelInk.bad.opacity(0.08))
        .strokeBorder(PanelInk.bad.opacity(0.62), lineWidth: 1)
    }
  }
}

private struct RefusalText<Refusal: BlockRefusal>: SwiftUI.View {
  let refusal: Refusal

  var body: some SwiftUI.View {
    Text(verbatim: refusal.label)
      .foregroundStyle(PanelInk.bad)
      .help(refusal.details)
  }
}

/// Beside the draft's buttons a narrow panel has room for the label only.
private struct ShortRefusal: SwiftUI.View {
  let refusal: MessageRefusal

  var body: some SwiftUI.View {
    RefusalText(refusal: refusal)
  }
}

private struct DraftCard: SwiftUI.View {
  @ObservedObject var model: BlockPanelModel
  let folds: Bool
  @State private var unfolded: String?
  @Environment(\.colorScheme) private var scheme

  var body: some SwiftUI.View {
    switch model.draft {
    case .none: EmptyView()
    case .offered(let text): card(text, added: false, refusal: nil)
    case .added(let text): card(text, added: true, refusal: nil)
    case .refused(let text, let refusal): card(text, added: false, refusal: refusal)
    }
  }

  @ViewBuilder
  private func card(_ text: String, added: Bool, refusal: MessageRefusal?) -> some SwiftUI.View {
    if folds && unfolded != text {
      strip(text, added: added, refusal: refusal)
    } else {
      open(text, added: added, refusal: refusal)
    }
  }

  /// One line. The draft opens on a click.
  private func strip(_ text: String, added: Bool, refusal: MessageRefusal?) -> some SwiftUI.View {
    VStack(spacing: 0) {
      Divider()
      HStack(spacing: 8) {
        SwiftUI.Button { unfolded = text } label: {
          HStack(spacing: 5) {
            Image(systemName: "chevron.right").font(.system(size: 9, weight: .semibold)).foregroundStyle(.secondary)
            if let refusal {
              ShortRefusal(refusal: refusal)
            } else {
              Text(verbatim: text).truncationMode(.tail)
            }
            Spacer(minLength: 0)
          }.contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel(refusal.map { "\($0.label), \(text)" } ?? text)
        buttons(added: added, caption: added ? "Added" : "Add")
      }
      .lineLimit(1)
      .controlSize(.small)
      .padding(.leading, 20)
      .padding(.trailing, PanelInk.gripWidth)
      .padding(.vertical, 4)
    }
    .background(PanelInk.cardSurface(scheme))
    .font(.system(size: 13))
    .accessibilityElement(children: .contain)
    .accessibilityLabel("Proposed message")
  }

  @ViewBuilder private func buttons(added: Bool, caption: String) -> some SwiftUI.View {
    if model.messageBox != nil {
      SwiftUI.Button(caption) { model.addDraft() }.disabled(added).fixedSize()
        .accessibilityLabel(added ? "Added" : "Add to message")
    }
    SwiftUI.Button("Dismiss") { model.dismissDraft() }.fixedSize()
  }

  private func open(_ text: String, added: Bool, refusal: MessageRefusal?) -> some SwiftUI.View {
    VStack(alignment: .leading, spacing: 8) {
      Divider()
      // At most three lines tall; a longer draft scrolls.
      draftText(text).lineLimit(3).hidden().accessibilityHidden(true)
        .overlay(alignment: .topLeading) { ScrollView { draftText(text).textSelection(.enabled) } }
        .fixedSize(horizontal: false, vertical: true)
        .padding(.horizontal, 20)
      HStack(spacing: 8) {
        buttons(added: added, caption: added ? "Added" : "Add to message")
        if let refusal { ShortRefusal(refusal: refusal) }
        Spacer(minLength: PanelInk.gripWidth)
      }
      .lineLimit(1)
      .controlSize(.small)
      .padding(.leading, 20)
      .padding(.bottom, 10)
    }
    .background(PanelInk.cardSurface(scheme))
    .font(.system(size: 13))
    .accessibilityElement(children: .contain)
    .accessibilityLabel("Proposed message")
  }

  private func draftText(_ text: String) -> some SwiftUI.View {
    Text(verbatim: text).frame(maxWidth: .infinity, alignment: .leading)
  }
}
