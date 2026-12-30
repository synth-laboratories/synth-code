import AppKit
import Darwin
import UniformTypeIdentifiers

/// Local themes only supply opaque surfaces and a decorative accent. Status and permission
/// colors, fonts, file references and actions are outside the format.
struct NotebookPalette: Codable, Equatable, Sendable {
  struct Colors: Codable, Equatable, Sendable {
    let paper, rail, accent: UInt32

    init(_ paper: UInt32, _ rail: UInt32, _ accent: UInt32) {
      self.paper = paper
      self.rail = rail
      self.accent = accent
    }

    fileprivate init(_ fields: [String: String]?) throws {
      func value(_ key: String) throws -> UInt32 {
        guard let hex = fields?[key], hex.utf8.count == 7, hex.first == "#",
              hex.dropFirst().allSatisfy({ $0.isHexDigit }), let color = UInt32(hex.dropFirst(), radix: 16)
        else { throw Refusal.format }
        return color
      }
      guard fields?.count == 3 else { throw Refusal.format }
      try self.init(value("paper"), value("rail"), value("accent"))
    }

    private static func luminance(_ rgb: UInt32) -> Double {
      func channel(_ shift: Int) -> Double {
        let x = Double(rgb >> shift & 255) / 255
        return x <= 0.04045 ? x / 12.92 : pow((x + 0.055) / 1.055, 2.4)
      }
      return 0.2126 * channel(16) + 0.7152 * channel(8) + 0.0722 * channel(0)
    }

    func readable(dark: Bool) -> Bool {
      let body: UInt32 = dark ? 0xF1F4F6 : 0x202422
      let quiet: UInt32 = dark ? 0xB2BEC6 : 0x626C69
      guard max(paper, rail, accent) <= 0xFFFFFF else { return false }
      for ground in [paper, rail] {
        let a = Self.luminance(ground)
        guard dark ? a <= 0.05 : a >= 0.80 else { return false }
        for ink in [body, quiet, accent] {
          let b = Self.luminance(ink)
          guard (max(a, b) + 0.05) / (min(a, b) + 0.05) >= 4.5 else { return false }
        }
      }
      return true
    }
  }

  enum Refusal: String, Error {
    case format = "Unsupported theme"
    case file = "Local theme unavailable"
    case contrast = "Insufficient contrast"
  }

  let name: String
  let light, dark: Colors
  static let limit = 8192

  static let harbor = NotebookPalette(name: "Harbor", light: Colors(0xFFFEFC, 0xF7F7F5, 0x126452),
                                      dark: Colors(0x191C20, 0x20242A, 0x88D6BF))
  static let folio = NotebookPalette(name: "Folio", light: Colors(0xFFF9EC, 0xF6EADE, 0xA7472D),
                                     dark: Colors(0x231E1B, 0x302822, 0xFFB492))
  static let orbit = NotebookPalette(name: "Orbit", light: Colors(0xFDFDFF, 0xEFF0FC, 0x494F97),
                                     dark: Colors(0x171922, 0x292C38, 0xAFB6FF))
  static let builtins = [harbor, folio, orbit]

  static func validName(_ name: String) -> Bool {
    let alphabet = CharacterSet(charactersIn: "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789 -_")
    return (1...32).contains(name.utf8.count) && name.first?.isLetter == true && name.last != " "
      && name.unicodeScalars.allSatisfy(alphabet.contains)
  }

  func verified() throws -> Self {
    guard Self.validName(name), !Self.builtins.contains(where: {
      $0.name.caseInsensitiveCompare(name) == .orderedSame && $0 != self
    }) else { throw Refusal.format }
    guard light.readable(dark: false), dark.readable(dark: true) else { throw Refusal.contrast }
    return self
  }

  static func local(_ data: Data) throws -> Self {
    guard data.count <= limit,
          let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
          object.count == 4, object["format"] as? String == "synth-theme-v1",
          let name = object["name"] as? String, !builtins.contains(where: { $0.name == name })
    else { throw Refusal.format }
    return try NotebookPalette(name: name, light: Colors(object["light"] as? [String: String]),
                               dark: Colors(object["dark"] as? [String: String])).verified()
  }

  static func read(_ url: URL) throws -> Self {
    guard url.isFileURL, (url.host ?? "").isEmpty, url.pathExtension.lowercased() == "json",
          (try? url.resourceValues(forKeys: [.volumeIsLocalKey]).volumeIsLocal) == true
    else { throw Refusal.file }
    let descriptor = Darwin.open(url.path, O_RDONLY | O_NONBLOCK | O_NOFOLLOW | O_CLOEXEC)
    guard descriptor >= 0 else { throw Refusal.file }
    defer { Darwin.close(descriptor) }
    var info = stat()
    guard fstat(descriptor, &info) == 0, info.st_mode & S_IFMT == S_IFREG,
          (1...Int64(limit)).contains(info.st_size) else { throw Refusal.file }
    var data = Data(count: Int(info.st_size) + 1)
    let count = data.withUnsafeMutableBytes { (bytes: UnsafeMutableRawBufferPointer) in
      Darwin.read(descriptor, bytes.baseAddress, bytes.count)
    }
    guard count == info.st_size else { throw Refusal.file }
    data.count = count
    return try local(data)
  }

  static func color(_ rgb: UInt32) -> NSColor {
    NSColor(srgbRed: CGFloat(rgb >> 16) / 255, green: CGFloat(rgb >> 8 & 255) / 255,
            blue: CGFloat(rgb & 255) / 255, alpha: 1)
  }

  func paper(_ night: Bool) -> NSColor { Self.color(night ? dark.paper : light.paper) }
  func rail(_ night: Bool) -> NSColor { Self.color(night ? dark.rail : light.rail) }
  func accent(_ night: Bool) -> NSColor { Self.color(night ? dark.accent : light.accent) }
}

@MainActor
extension NSView {
  /// Sibling workspaces can belong to different private profiles in the same application.
  var studioPalette: NotebookPalette {
    var current: NSView? = self
    while let view = current {
      if let workspace = view as? NotebookWorkspace {
        return (workspace.host ?? workspace).chrome.palette
      }
      current = view.superview
    }
    return .harbor
  }
}

@MainActor
extension NotebookChrome {
  func importPalette() {
    guard let window, window.attachedSheet == nil else { return }
    let panel = NSOpenPanel()
    panel.title = "Import theme"
    panel.allowedContentTypes = [.json]
    panel.resolvesAliases = false
    panel.allowsMultipleSelection = false
    panel.canChooseDirectories = false
    panel.beginSheetModal(for: window) { [weak self] response in
      guard response == .OK, let self, let url = panel.url else { return }
      do {
        let local = try NotebookPalette.read(url)
        previewPalette(local)
      } catch {
        let alert = NSAlert()
        alert.messageText = (error as? NotebookPalette.Refusal)?.rawValue ?? "Local theme unavailable"
        alert.beginSheetModal(for: window)
      }
    }
  }

  func previewPalette(_ value: NotebookPalette) {
    guard let window, window.attachedSheet == nil else { return }
    let alert = NSAlert()
    alert.messageText = value.name
    alert.informativeText = "Preview only · Body and accent contrast passed"
    let preview = NSView(frame: NSRect(x: 0, y: 0, width: 346, height: 104))
    for (index, night) in [false, true].enumerated() {
      let column = NSView(frame: NSRect(x: CGFloat(index * 176), y: 0, width: 170, height: 104))
      column.wantsLayer = true
      column.layer?.cornerRadius = 8
      column.layer?.backgroundColor = value.paper(night).cgColor
      let rail = NSView(frame: NSRect(x: 0, y: 0, width: 30, height: 104))
      rail.wantsLayer = true
      rail.layer?.backgroundColor = value.rail(night).cgColor
      column.addSubview(rail)
      let text = NSTextField(labelWithString: night ? "Dark" : "Light")
      text.font = .systemFont(ofSize: 16, weight: .medium)
      text.textColor = NotebookPalette.color(night ? 0xF1F4F6 : 0x202422)
      text.frame = NSRect(x: 43, y: 56, width: 120, height: 24)
      let accent = NSTextField(labelWithString: "Research")
      accent.textColor = value.accent(night)
      accent.frame = NSRect(x: 43, y: 28, width: 120, height: 21)
      column.addSubview(text)
      column.addSubview(accent)
      preview.addSubview(column)
    }
    alert.accessoryView = preview
    alert.addButton(withTitle: "Apply theme")
    alert.addButton(withTitle: "Cancel")
    alert.beginSheetModal(for: window) { [weak self] response in
      self?.finishPalettePreview(value, response: response)
    }
  }

  func finishPalettePreview(_ value: NotebookPalette, response: NSApplication.ModalResponse) {
    if response == .alertFirstButtonReturn { selectPalette(value) }
  }
}
