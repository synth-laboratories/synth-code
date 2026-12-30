import AppKit

/// A copied or quoted span of text inside a Notebook block, tracked across copy,
/// composer chips, and persistent editor highlighting.
struct NotebookTextRegion: Equatable, Codable, Sendable {
  static let maxTextCharacters = 8_192
  static let maxExcerptCharacters = 140

  let id: String
  let index: Int
  let pageID: String
  let pageTitle: String
  let blockID: String
  /// UTF-16 offset in the block's text.
  let location: Int
  /// UTF-16 length in the block's text.
  let length: Int
  let text: String

  var chipLabel: String { "[Text Region \(index)]" }

  var excerpt: String {
    let singleLine = text.split(whereSeparator: \.isWhitespace).joined(separator: " ")
    guard singleLine.count > Self.maxExcerptCharacters else { return singleLine }
    let clipped = singleLine.prefix(Self.maxExcerptCharacters - 1).trimmingCharacters(in: .whitespaces)
    return clipped + "…"
  }

  var tooltipText: String {
    let title = pageTitle.trimmingCharacters(in: .whitespacesAndNewlines)
    let preview = excerpt
    if title.isEmpty { return preview }
    if preview.isEmpty { return title }
    return "\(title)\n\(preview)"
  }

  init(
    id: String = UUID().uuidString,
    index: Int = 1,
    pageID: String,
    pageTitle: String,
    blockID: String,
    location: Int,
    length: Int,
    text: String
  ) {
    self.id = id
    self.index = max(1, index)
    self.pageID = pageID
    self.pageTitle = pageTitle
    self.blockID = blockID
    self.location = max(0, location)
    self.length = max(0, length)
    self.text = Self.boundText(text)
  }

  func matchesSpan(of other: NotebookTextRegion) -> Bool {
    pageID == other.pageID
      && blockID == other.blockID
      && location == other.location
      && length == other.length
  }

  func reindexed(_ newIndex: Int) -> NotebookTextRegion {
    NotebookTextRegion(
      id: id,
      index: max(1, newIndex),
      pageID: pageID,
      pageTitle: pageTitle,
      blockID: blockID,
      location: location,
      length: length,
      text: text
    )
  }

  private static func boundText(_ raw: String) -> String {
    guard raw.count > maxTextCharacters else { return raw }
    return String(raw.prefix(maxTextCharacters))
  }
}

/// Shared visual styling and safe range clamping for persistent text-region highlights.
enum NotebookTextRegionHighlight {
  static let backgroundAlpha: CGFloat = 0.18
  static let underlineAlpha: CGFloat = 0.45

  @MainActor
  static var backgroundColor: NSColor {
    NotebookWorkspace.ink.withAlphaComponent(backgroundAlpha)
  }

  @MainActor
  static var underlineColor: NSColor {
    NotebookWorkspace.ink.withAlphaComponent(underlineAlpha)
  }

  @MainActor
  static var attributes: [NSAttributedString.Key: Any] {
    [
      .backgroundColor: backgroundColor,
      .underlineStyle: NSUnderlineStyle.single.rawValue,
      .underlineColor: underlineColor,
    ]
  }

  static func clampedRange(location: Int, length: Int, totalLength: Int) -> NSRange? {
    guard totalLength > 0, length > 0 else { return nil }
    let start = min(max(0, location), totalLength)
    guard start < totalLength else { return nil }
    return NSRange(location: start, length: min(length, totalLength - start))
  }
}

/// Pasteboard codec writing both plain text (for external apps) and structured
/// NotebookTextRegion metadata (for inline chip pasting in the chat composer).
enum NotebookTextRegionPasteboard {
  static let pasteboardType = NSPasteboard.PasteboardType("ai.usesynth.synth-code.text-region")

  @discardableResult
  static func write(
    _ region: NotebookTextRegion,
    plainText: String? = nil,
    to pasteboard: NSPasteboard
  ) -> Bool {
    let stringValue = plainText ?? region.text
    guard !stringValue.isEmpty, let encoded = try? JSONEncoder().encode(region) else {
      return false
    }
    pasteboard.clearContents()
    let item = NSPasteboardItem()
    item.setString(stringValue, forType: .string)
    item.setData(encoded, forType: pasteboardType)
    return pasteboard.writeObjects([item])
  }

  static func read(from pasteboard: NSPasteboard) -> NotebookTextRegion? {
    guard let data = pasteboard.data(forType: pasteboardType),
          let plain = pasteboard.string(forType: .string) else { return nil }
    return decode(data, plain: plain)
  }

  /// Decoding skips the memberwise initializer. Recheck bounds before indexing an editor's UTF-16 text.
  static func decode(_ data: Data, plain: String) -> NotebookTextRegion? {
    guard let region = try? JSONDecoder().decode(NotebookTextRegion.self, from: data),
          !region.pageID.isEmpty, !region.blockID.isEmpty,
          region.location >= 0, region.length > 0, region.length <= Int.max - region.location,
          !region.text.isEmpty, region.text.count <= NotebookTextRegion.maxTextCharacters,
          !plain.isEmpty else { return nil }
    let matchesExact = plain == region.text
    let matchesBounded =
      region.text.count == NotebookTextRegion.maxTextCharacters && plain.hasPrefix(region.text)
    return (matchesExact || matchesBounded) ? region : nil
  }
}
