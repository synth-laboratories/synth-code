import AppKit

struct NotebookReading: Codable, Equatable, Sendable {
  enum Density: String, CaseIterable, Codable, Sendable {
    case compact = "Compact", standard = "Standard", spacious = "Spacious"
    var reading: NotebookReading {
      switch self {
      case .compact: return NotebookReading(prose: 14, code: 12, leading: 140)
      case .standard: return NotebookReading()
      case .spacious: return NotebookReading(prose: 18, code: 15, leading: 170)
      }
    }
  }

  var prose = 16
  var code = 13
  var leading = 155
  var wideTables = false
  static let spacing = [140, 155, 170]

  var valid: Bool {
    (13...21).contains(prose) && (11...18).contains(code) && Self.spacing.contains(leading)
  }

  var density: Density? {
    Density.allCases.first {
      let value = $0.reading
      return value.prose == prose && value.code == code && value.leading == leading
    }
  }
}

/// Every field is presentation-only. A preset must never replay an access decision.
struct NotebookAppearance: Equatable, Codable, Sendable {
  enum Mode: String, CaseIterable, Codable, Sendable {
    case system = "System", light = "Light", dark = "Dark"
  }
  var mode = Mode.system
  var palette = NotebookPalette.harbor
  var reading = NotebookReading()
  var valid: Bool { reading.valid && (try? palette.verified()) != nil }

  struct Selection: Equatable, Codable {
    var active = NotebookAppearance()
    var imported: NotebookPalette?
    static let key = "synth.notebook.appearance.v1"

    var valid: Bool {
      guard active.valid else { return false }
      if let imported {
        guard (try? imported.verified()) != nil, !NotebookPalette.builtins.contains(imported) else { return false }
      }
      return true
    }

    mutating func select(_ palette: NotebookPalette) {
      active.palette = palette
      if !NotebookPalette.builtins.contains(palette) { imported = palette }
    }

    static func read(_ store: NotebookPreferences) -> Self? {
      guard let data = store.data(forKey: key) else { return Self() }
      guard data.count <= NotebookPalette.limit, let result = try? JSONDecoder().decode(Self.self, from: data),
            result.valid else { return nil }
      return result
    }

    func save(to store: NotebookPreferences) -> Bool {
      guard valid, let data = try? JSONEncoder().encode(self), data.count <= NotebookPalette.limit else { return false }
      store.set(data, forKey: Self.key)
      return store.data(forKey: Self.key) == data
    }
  }
}

@MainActor
final class NotebookReadingPanel: NSView {
  private let density = NSSegmentedControl(
    labels: NotebookReading.Density.allCases.map(\.rawValue), trackingMode: .selectOne, target: nil, action: nil)
  private let prose = NSPopUpButton()
  private let code = NSPopUpButton()
  private let spacing = NSPopUpButton()
  private let wide = NSButton(checkboxWithTitle: "Full-width tables", target: nil, action: nil)
  private let sample = NSTextField(wrappingLabelWithString: "Two schedules\nOne shared baseline")
  private let example = NSTextField(labelWithString: "seed    sparse    dense")
  private(set) var value: NotebookReading

  init(_ saved: NotebookReading) {
    value = saved
    super.init(frame: NSRect(x: 0, y: 0, width: 348, height: 285))
    density.frame = NSRect(x: 0, y: 254, width: 348, height: 27)
    density.target = self
    density.action = #selector(pickDensity)
    density.setAccessibilityLabel("Reading density")
    addSubview(density)
    prose.addItems(withTitles: (13...21).map { "\($0) px" })
    code.addItems(withTitles: (11...18).map { "\($0) px" })
    spacing.addItems(withTitles: NotebookReading.spacing.map { String(format: "%.2f", Double($0) / 100) })
    for (index, item) in [("Transcript", prose), ("Code and tables", code), ("Line spacing", spacing)].enumerated() {
      let y = CGFloat(216 - index * 34)
      let label = NSTextField(labelWithString: item.0)
      label.frame = NSRect(x: 1, y: y + 3, width: 220, height: 22)
      item.1.setAccessibilityLabel(item.0)
      item.1.frame = NSRect(x: 229, y: y, width: 119, height: 28)
      item.1.target = self
      item.1.action = #selector(change)
      addSubview(label)
      addSubview(item.1)
    }
    sample.frame = NSRect(x: 2, y: 61, width: 342, height: 77)
    example.frame = NSRect(x: 2, y: 31, width: 342, height: 27)
    wide.frame = NSRect(x: 0, y: 0, width: 348, height: 24)
    wide.target = self
    wide.action = #selector(change)
    for view in [wide, sample, example] as [NSView] { addSubview(view) }
    render()
  }
  required init?(coder: NSCoder) { nil }

  @objc private func pickDensity() {
    let choices = NotebookReading.Density.allCases
    guard choices.indices.contains(density.selectedSegment) else { return }
    value = choices[density.selectedSegment].reading
    value.wideTables = wide.state == .on
    render()
  }

  @objc private func change() {
    guard NotebookReading.spacing.indices.contains(spacing.indexOfSelectedItem) else { return }
    let next = NotebookReading(prose: 13 + prose.indexOfSelectedItem, code: 11 + code.indexOfSelectedItem,
                               leading: NotebookReading.spacing[spacing.indexOfSelectedItem], wideTables: wide.state == .on)
    guard next.valid else { return }
    value = next
    render()
  }

  private func render() {
    density.selectedSegment = NotebookReading.Density.allCases.firstIndex { $0 == value.density } ?? -1
    prose.selectItem(at: value.prose - 13)
    code.selectItem(at: value.code - 11)
    spacing.selectItem(at: NotebookReading.spacing.firstIndex(of: value.leading) ?? 1)
    wide.state = value.wideTables ? .on : .off
    let style = NSMutableParagraphStyle()
    style.lineSpacing = max(0, CGFloat(value.prose) * (CGFloat(value.leading) / 100 - 1.2))
    sample.attributedStringValue = NSAttributedString(string: sample.stringValue, attributes: [
      .paragraphStyle: style, .font: NSFont.systemFont(ofSize: CGFloat(value.prose)), .foregroundColor: NSColor.labelColor
    ])
    example.font = .monospacedSystemFont(ofSize: CGFloat(value.code), weight: .regular)
  }
}
