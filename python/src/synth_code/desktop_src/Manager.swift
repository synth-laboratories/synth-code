import AppKit

/// The native Manager is pinned to one provider. Only the runtime can
/// attribute a reply. A model name inside the message is never a source.
enum ManagerModel: String {
  case inkling = "inkling-2-mini"

  var name: String { "Inkling 2 Mini" }
  var heading: String { "Manager · " + name }

  static func verified(_ item: Object) throws -> ManagerModel {
    guard item["role"] as? String == "manager", let id = item["model"] as? String,
      let model = Self(rawValue: id)
    else { throw Refusal("manager_model_unverified") }
    return model
  }
}

/// Resolved Manager target for a native `code-*` session.
/// Binds provider, model, effort, tier, availability, and target revision as one unit.
struct NativeManagerTarget: Equatable, Sendable {
  let provider: String?
  let model: String?
  let effort: String?
  let tier: String?
  let revision: String
  let available: Bool
  let reason: String?

  init(
    provider: String?, model: String?, effort: String?, tier: String?,
    revision: String, available: Bool, reason: String?
  ) {
    self.provider = provider
    self.model = model
    self.effort = effort
    self.tier = tier
    self.revision = revision
    self.available = available
    self.reason = reason
  }

  init?(_ raw: Object?) {
    guard let raw, let revision = raw["revision"] as? String, !revision.isEmpty else {
      return nil
    }
    self.revision = revision
    provider = raw["provider"] as? String
    model = raw["model"] as? String
    effort = raw["effort"] as? String
    tier = raw["tier"] as? String
    available = raw["available"] as? Bool == true
    reason = raw["reason"] as? String
  }

  var modelDisplayName: String? {
    guard let model, !model.isEmpty else { return nil }
    return WorkspaceType.modelName(model)
  }

  var menuHeading: String {
    guard let display = modelDisplayName else {
      return available ? "Manager" : "Manager · Unavailable"
    }
    return available ? "Manager · " + display : "Manager · " + display + " (Unavailable)"
  }

  var refusalMessage: String {
    switch reason {
    case "core_sign_in_required":
      return "Sign in required · Draft kept"
    case "chatgpt_sign_in_required":
      return "ChatGPT sign-in required · Draft kept"
    case "manager_provider_unavailable":
      return "Manager provider unavailable · Draft kept"
    case "manager_model_unverified":
      return "Manager model unverified · Draft kept"
    default:
      return "Manager unavailable · Draft kept"
    }
  }
}

/// Freeze the recipient and the cost decision when dictation begins. A
/// transcript can be sent only by the explicit arrow on this same route.
struct ManagerVoiceTarget: Equatable {
  let destination: Destination
  let epoch: String
  let spendingBoundary: Int?
  let teamRevision: String?
  let nativeTarget: NativeManagerTarget?

  init?(
    _ destination: Destination, epoch: String, binding: Object,
    nativeManager: NativeManagerTarget? = nil
  ) {
    guard ["active", "unbound"].contains(binding["status"] as? String ?? "") else { return nil }
    self.destination = destination
    self.epoch = epoch
    teamRevision = binding["team_revision"] as? String
    if binding["host"] as? String == "manager" {
      guard binding["status"] as? String == "active",
        binding["model"] as? String == ManagerModel.inkling.rawValue,
        binding["provider"] as? String == ManagerModel.inkling.rawValue,
        let budget = binding["budget"] as? Object,
        let cap = budget["cap_micros"] as? Int, cap >= 0,
        let left = budget["remaining_micros"] as? Int, left >= 0, left <= cap,
        let held = budget["held_micros"] as? Int, held >= 0, held <= cap - left,
        held == 0 || teamRevision != nil, cap == 0 || left > 0 || teamRevision != nil
      else { return nil }
      // Roster-only commands still work at the cap. An existing worker's
      // settlement cannot retarget an utterance. Admission checks current funds.
      spendingBoundary = teamRevision == nil ? left : cap
      nativeTarget = nil
    } else if destination.codingThread && binding["status"] as? String == "unbound" {
      guard let nativeManager, nativeManager.available else { return nil }
      spendingBoundary = nil
      nativeTarget = nativeManager
    } else {
      // Local controls cannot borrow an attached host's budget.
      spendingBoundary = nil
      nativeTarget = nil
    }
  }
}

@MainActor
final class ConversationCard: NSView {
  // Format text spans only. Never load resources. A markdown link becomes a
  // link only for an http(s) URL or an existing file inside the thread's
  // workspace; every other target stays text. Without a workspace, collapse a
  // redundant file reference when the visible name matches the target.
  private static let fileReference = try? NSRegularExpression(
    pattern: #"\[([A-Za-z0-9_./-]{1,200})\]\(\1\)"#)
  private static let inlineLink = try? NSRegularExpression(
    pattern: #"^\[([^\]\n]{1,200})\]\(([^()\s]{1,1024})\)"#)

  static func linkTarget(_ raw: String, workspace: String?) -> URL? {
    guard !raw.isEmpty, raw.count <= 1024 else { return nil }
    var path = raw
    if let url = URL(string: raw), let scheme = url.scheme?.lowercased(), scheme.count > 1 {
      if scheme == "http" || scheme == "https" {
        return url.host?.isEmpty == false && url.user == nil && url.password == nil ? url : nil
      }
      guard scheme == "file" else { return nil }
      path = url.path
    }
    guard let workspace, !workspace.isEmpty else { return nil }
    if let anchor = path.firstIndex(of: "#") { path = String(path[..<anchor]) }
    path = path.removingPercentEncoding ?? path
    guard !path.isEmpty else { return nil }
    let root = URL(fileURLWithPath: workspace, isDirectory: true).standardizedFileURL.resolvingSymlinksInPath()
    let file = (path.hasPrefix("/") ? URL(fileURLWithPath: path) : root.appendingPathComponent(path))
      .standardizedFileURL.resolvingSymlinksInPath()
    let inside = root.path.hasSuffix("/") ? root.path : root.path + "/"
    guard file.path.hasPrefix(inside), FileManager.default.fileExists(atPath: file.path) else { return nil }
    return file
  }

  private static func displayLines(_ source: String, links: Bool) -> [String] {
    let lines = source.components(separatedBy: "\n")
    func cells(_ line: String) -> [String]? {
      let text = line.trimmingCharacters(in: .whitespaces)
      guard text.hasPrefix("|"), text.hasSuffix("|"), text.count > 2 else { return nil }
      let inner = text.dropFirst().dropLast()
      var values = [String]()
      var current = ""
      var inCode = false
      var escaped = false
      for ch in inner {
        if escaped {
          current.append(ch)
          escaped = false
        } else if ch == "\\" && !inCode {
          escaped = true
        } else if ch == "`" {
          inCode.toggle()
          current.append(ch)
        } else if ch == "|" && !inCode {
          values.append(current.trimmingCharacters(in: .whitespaces))
          current = ""
        } else {
          current.append(ch)
        }
      }
      if escaped { current.append("\\") }
      values.append(current.trimmingCharacters(in: .whitespaces))
      guard (2...8).contains(values.count) else { return nil }
      return values
    }
    var rows = [String]()
    var i = 0
    while i < lines.count {
      defer { i += 1 }
      let line = lines[i]
      if i + 2 < lines.count, let header = cells(line),
        let rule = cells(lines[i + 1]), rule.count == header.count,
        rule.allSatisfy({ $0.range(of: #"^:?-{3,}:?$"#, options: .regularExpression) != nil }),
        cells(lines[i + 2])?.count == header.count {
        rows.append(header.joined(separator: "   ·   "))
        i += 1
        while i + 1 < lines.count, let row = cells(lines[i + 1]), row.count == header.count {
          rows.append(row.joined(separator: "   ·   "))
          i += 1
        }
      } else if !links, !line.contains("`"), line.contains("]("), let regex = fileReference {
        rows.append(regex.stringByReplacingMatches(in: line, range: NSRange(line.startIndex..., in: line),
                                                   withTemplate: "$1"))
      } else {
        rows.append(line)
      }
    }
    return rows
  }

  private struct ReplyTextKey: Hashable {
    let source: String
    let compact: Bool
    let workspace: String
    let formulaSize: Int
    let proseSize: Int
    let leading: Int?
    let hasFormulas: Bool
    let dark: Bool
  }
  private static var replyTextCache = [ReplyTextKey: NSAttributedString]()
  private static var replyTextOrder = [ReplyTextKey]()

  /// Agent text with its Markdown and formulas drawn. `formulas` is set when SOURCE holds its marks.
  static func replyText(_ source: String, compact: Bool, workspace: String? = nil, formulas: FormulaText? = nil,
                        ink: NSColor = WorkspaceType.body, formulaSize: CGFloat = 14, proseSize: CGFloat = 14,
                        leading: Int? = nil) -> NSAttributedString {
    let read = formulas ?? FormulaReader.shared.read(source)
    let isDark = NSApp?.effectiveAppearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
    let cacheable = read.formulas.isEmpty && source.utf8.count <= 24_000
    let cacheKey = ReplyTextKey(
      source: source, compact: compact, workspace: workspace ?? "",
      formulaSize: Int(formulaSize.rounded()), proseSize: Int(proseSize.rounded()), leading: leading,
      hasFormulas: !read.formulas.isEmpty, dark: isDark
    )
    if cacheable, let cached = replyTextCache[cacheKey] {
      return cached
    }
    let marked = formulas == nil ? read.lines(standing: \.display).joined(separator: "\n") : source
    let result = NSMutableAttributedString()
    let size = proseSize
    let links = workspace != nil
    for line in displayLines(marked, links: links) {
      if result.length > 0 { result.append(NSAttributedString(string: "\n")) }
      let prefix = ["#### ", "### ", "## ", "# "].first { line.hasPrefix($0) }
      let heading = prefix != nil
      let bullet = line.hasPrefix("- ") || line.hasPrefix("* ")
      let style = NSMutableParagraphStyle()
      if let leading, !compact {
        style.lineSpacing = max(0, size * (CGFloat(leading) / 100 - 1.2))
      } else { style.lineSpacing = compact ? 4 : max(4, size - 9) }
      let digits = line.prefix { $0.isNumber }
      let numbered = (1...3).contains(digits.count) && line.dropFirst(digits.count).hasPrefix(". ")
      if bullet || numbered {
        style.tabStops = [NSTextTab(textAlignment: .left, location: numbered ? 26 : 21)]
        style.headIndent = numbered ? 26 : 21
        style.paragraphSpacing = 8
      }
      let body: String
      if numbered {
        body = String(digits) + ".\t" + String(line.dropFirst(digits.count + 2))
      } else if let prefix {
        body = String(line.dropFirst(prefix.count))
      } else if bullet {
        body = "•\t" + String(line.dropFirst(2))
      } else {
        body = line
      }
      let font = NSFont.systemFont(ofSize: heading ? size + 2 : size, weight: heading ? .medium : WorkspaceType.readingWeight)
      func place(_ value: String, mono: Bool, strong: Bool, slanted: Bool, link: URL? = nil) {
        guard !value.isEmpty else { return }
        let upright = mono ? ReplyLayout.codeFont : strong ? NSFont.systemFont(ofSize: size, weight: .semibold) : font
        let face = slanted && !mono ? NSFontManager.shared.convert(upright, toHaveTrait: .italicFontMask) : upright
        var attrs: [NSAttributedString.Key: Any] = [.font: face, .paragraphStyle: style]
        if !mono { attrs[.kern] = 0.1 }
        // Keep pill tint for short inline code only; long wrapping spans stay clean monospace.
        if mono && value.count <= 48 && !value.contains("\n") {
          attrs[.codeGround] = true
        }
        if let link {
          attrs[.link] = link
          attrs.merge(ReplyEditor.link) { $1 }
        }
        result.append(NSAttributedString(string: value, attributes: attrs))
      }
      // Parse links and code within emphasis. A span cannot start another one of its own kind.
      func inline(_ span: Substring, bold: Bool, slanted: Bool = false) {
        func append(_ value: String, mono: Bool, strong: Bool, link: URL? = nil) {
          place(value, mono: mono, strong: strong, slanted: slanted && !mono, link: link)
        }
        var rest = span
        while let start = rest.firstIndex(where: { $0 == "*" || $0 == "`" || (links && $0 == "[") }) {
          append(String(rest[..<start]), mono: false, strong: bold)
          let tail = rest[start...]
          if tail.first == "[" {
            let text = String(tail)
            let whole = NSRange(text.startIndex..., in: text)
            if let match = inlineLink?.firstMatch(in: text, range: whole),
               let name = Range(match.range(at: 1), in: text), let target = Range(match.range(at: 2), in: text),
               let end = Range(match.range, in: text) {
              append(String(text[name]), mono: false, strong: bold,
                     link: linkTarget(String(text[target]), workspace: workspace))
              rest = tail.dropFirst(text.distance(from: text.startIndex, to: end.upperBound))
            } else {
              append("[", mono: false, strong: bold)
              rest = tail.dropFirst()
            }
            continue
          }
          if !slanted, let end = Self.slantEnd(of: tail, in: body) {
            inline(tail[tail.index(after: start)..<end], bold: bold, slanted: true)
            rest = tail[tail.index(after: end)...]
            continue
          }
          let marker = tail.hasPrefix("**") && !bold ? "**" : "`"
          let after = tail.dropFirst(marker.count)
          guard tail.hasPrefix(marker), let end = after.range(of: marker) else {
            append(String(tail.prefix(1)), mono: false, strong: bold)
            rest = tail.dropFirst()
            continue
          }
          if marker == "**" {
            inline(after[..<end.lowerBound], bold: true, slanted: slanted)
          } else {
            append(String(after[..<end.lowerBound]), mono: true, strong: bold)
          }
          rest = after[end.upperBound...]
        }
        append(String(rest), mono: false, strong: bold)
      }
      inline(body[...], bold: false)
    }
    read.drawn(result, size: formulaSize, ink: ink)
    let finalText = result.length > 0 ? result : NSAttributedString(string: source)
    if cacheable {
      if replyTextOrder.count >= 256 {
        let evicted = replyTextOrder.removeFirst()
        replyTextCache.removeValue(forKey: evicted)
      }
      replyTextCache[cacheKey] = finalText
      replyTextOrder.append(cacheKey)
    }
    return finalText
  }

  /// Where the `*` stands that ends the emphasis TAIL starts with, or nil when its `*` is a plain one, as in
  /// `2 * 3`, `a*b*c`, `*.md` and `**bold**`. BODY is the line around it.
  private static func slantEnd(of tail: Substring, in body: String) -> Substring.Index? {
    func isWord(_ character: Character) -> Bool { character.isLetter || character.isNumber || character == "*" }
    guard tail.first == "*", let next = tail.dropFirst().first, isWord(next) && next != "*" || "`[(\"“'‘".contains(next),
          tail.startIndex == body.startIndex || !isWord(body[body.index(before: tail.startIndex)]) else { return nil }
    var at = tail.index(after: tail.startIndex), inCode = false
    while at < tail.endIndex {
      let after = tail.index(after: at)
      if tail[at] == "`" { inCode.toggle() }
      if tail[at] == "*", !inCode, !tail[tail.index(before: at)].isWhitespace, tail[tail.index(before: at)] != "*",
         after == tail.endIndex || !isWord(tail[after]) { return at }
      at = after
    }
    return nil
  }

  static func response(_ text: String) -> NSAttributedString {
    let body = NSMutableAttributedString(attributedString: replyText(text, compact: true, ink: Ink.paper))
    // The pill's text view has AppKit's own layout.
    body.enumerateAttribute(.codeGround, in: NSRange(location: 0, length: body.length)) { value, range, _ in
      if value != nil { body.addAttribute(.backgroundColor, value: NSColor.labelColor.withAlphaComponent(0.055), range: range) }
    }
    body.addAttribute(.foregroundColor, value: Ink.paper, range: NSRange(location: 0, length: body.length))
    return body
  }

  @MainActor struct Content {
    let heading: String
    let text: String
    var items: [String] = []
    var goal: String?
    var accent = Ink.lavender
    var previous: [(String, String)] = []
    var open: String?
    var managerModel: ManagerModel?
    var modelLabel: String?
    var modelID: String?
    var subject: String?
  }

  override var isFlipped: Bool { true }
  var dismiss: () -> Void = {}
  var propose: (String) -> Void = { _ in }
  var open: (String) -> Void = { _ in }
  private(set) var lastKey: String?
  private(set) var model: Content?
  private let title = label("")
  private let surface = NSScrollView()
  private let copy = NSTextView()
  private lazy var close = Button("Collapse", { [weak self] in self?.dismiss() })
  private lazy var start = Button("Start local session") { [weak self] in
    guard let self else { return }
    if let goal = model?.goal { propose(goal) } else if let command = model?.open { open(command) }
  }

  override init(frame: NSRect) {
    super.init(frame: frame)
    title.font = .systemFont(ofSize: 12, weight: .semibold)
    title.lineBreakMode = .byTruncatingTail
    close.symbol("chevron.up", help: "Collapse", size: 11, tint: Ink.muted)
    surface.drawsBackground = false
    surface.borderType = .noBorder
    surface.hasVerticalScroller = true
    surface.autohidesScrollers = true
    surface.scrollerStyle = .overlay
    copy.drawsBackground = false
    copy.isEditable = false
    copy.isSelectable = true
    copy.isVerticallyResizable = true
    copy.textContainer?.lineFragmentPadding = 0
    copy.textContainerInset = .zero
    copy.setAccessibilityLabel("Manager response")
    surface.documentView = copy
    for view in [title, surface, start, close] { addSubview(view) }
  }

  required init?(coder: NSCoder) { nil }

  override func draw(_ dirtyRect: NSRect) {
    let divider = NSBezierPath()
    divider.move(to: NSPoint(x: 6, y: 0.5))
    divider.line(to: NSPoint(x: bounds.width - 6, y: 0.5))
    Ink.line(divider, Ink.color(0xffffff, Ink.contrast ? 0.55 : 0.1))
  }

  func clear() {
    lastKey = nil
    model = nil
    title.stringValue = ""
    title.toolTip = nil
    copy.string = ""
  }

  func display(_ content: Content, key: String?) {
    model = content
    lastKey = key
    title.isHidden = false
    let header = NSMutableAttributedString(
      string: content.heading,
      attributes: [
        .font: NSFont.systemFont(ofSize: 12, weight: .semibold), .foregroundColor: content.accent,
      ])
    let displayModel = content.managerModel?.name ?? content.modelLabel
    let rawModel = content.managerModel?.rawValue ?? content.modelID
    if let engine = displayModel, !engine.isEmpty {
      header.append(
        NSAttributedString(
          string: " · " + engine,
          attributes: [
            .font: NSFont.systemFont(ofSize: 12, weight: .regular),
            .foregroundColor: Ink.contrast ? Ink.paper : Ink.muted,
          ]))
    }
    title.attributedStringValue = header
    title.toolTip = rawModel
    start.isHidden = content.goal == nil && content.open == nil
    start.title = content.open ?? "Start local session · $0"
    start.setAccessibilityLabel(start.title)
    start.isBordered = false
    start.wantsLayer = true
    start.layer?.cornerRadius = 13
    start.layer?.backgroundColor = Ink.color(0xffffff, 0.10).cgColor
    start.contentTintColor = Ink.paper
    start.font = .systemFont(ofSize: 12, weight: .semibold)
    let body = NSMutableAttributedString()
    func write(_ text: String, _ font: NSFont, _ ink: NSColor) {
      let style = NSMutableParagraphStyle()
      style.lineSpacing = 3.5
      body.append(
        NSAttributedString(
          string: text,
          attributes: [
            .font: font, .foregroundColor: ink, .paragraphStyle: style,
          ]))
    }
    let font = NSFont.systemFont(ofSize: 14)
    if (content.managerModel != nil || content.modelLabel != nil) && content.items.isEmpty {
      body.append(Self.response(content.text))
    } else {
      write(content.text, font, Ink.paper)
    }
    if let subject = content.subject, !subject.isEmpty {
      write("\n\n" + subject, .systemFont(ofSize: 12, weight: .semibold), content.accent)
    }
    for (i, line) in content.items.enumerated() {
      write(
        "\n" + String(i + 1) + ".  ",
        .monospacedDigitSystemFont(ofSize: 11, weight: .semibold), content.accent)
      write(line, font, Ink.paper)
    }
    if let proposal = content.goal, proposal != content.text {
      write("\n\n" + proposal, .systemFont(ofSize: 13, weight: .medium), content.accent)
    }
    for (name, line) in content.previous {
      write("\n\n\(name)\n", .systemFont(ofSize: 11, weight: .semibold), Ink.muted)
      write(line, .systemFont(ofSize: 13), Ink.paper)
    }
    copy.textStorage?.setAttributedString(body)
    copy.scrollToBeginningOfDocument(nil)
  }

  func size(width: CGFloat) -> CGFloat {
    title.frame = NSRect(x: 4, y: 11, width: width - 52, height: 17)
    close.frame = NSRect(x: width - 30, y: 7, width: 26, height: 26)
    let inner = width - (title.isHidden ? 44 : 18)
    let area = NSSize(width: inner, height: .greatestFiniteMagnitude)
    var height: CGFloat = 30
    var limit: CGFloat = 196
    if let layout = copy.layoutManager, let container = copy.textContainer {
      container.widthTracksTextView = false
      container.containerSize = area
      layout.ensureLayout(for: container)
      height = max(20, ceil(layout.usedRect(for: container).height) + 3)
      // At rest, end the preview on a complete line. Keep all text scrollable.
      if height > limit {
        let glyphs = layout.glyphRange(for: container)
        layout.enumerateLineFragments(forGlyphRange: glyphs) { line, _, _, _, stop in
          guard line.maxY > 196 else { return }
          limit = max(20, floor(line.minY))
          stop.pointee = true
        }
      }
    }
    let visible = min(height, limit)
    let top: CGFloat = title.isHidden ? 11 : 33
    surface.frame = NSRect(x: 6, y: top, width: inner, height: visible)
    copy.frame = NSRect(x: 0, y: 0, width: inner, height: height)
    start.frame = NSRect(
      x: 5, y: top + visible + 7, width: ceil(start.intrinsicContentSize.width) + 24, height: 27)
    return top + visible + (start.isHidden ? 3 : 38)
  }
}

/// Explicit opt-in only. This lives inside the pill so typing, dictation and
/// Return always mean the same thing. Only the labeled button grants a cap.
@MainActor
final class SessionProposal: NSView, NSTextFieldDelegate {
  struct Choice {
    let goal: String
    let micros: Int
  }

  override var isFlipped: Bool { true }
  private let name = label("")
  private let provider = label(ManagerModel.inkling.name)
  private let goal = NSTextField(string: "")
  private let budget = NSTextField(string: "")
  private let detail = label("Messages and recent replies only   ·   No file access")
  private let caption = label("Session limit   ·   USD")
  private lazy var cancel = Button("Cancel") { [weak self] in self?.finish(nil) }
  private lazy var accept = Button("Start & send") { [weak self] in self?.approve() }
  private var completion: ((Choice?) -> Void)?

  static func micros(_ text: String) -> Int? {
    guard text.range(of: #"^[0-9]{1,12}(\.[0-9]{1,6})?$"#, options: .regularExpression) != nil,
      let number = Decimal(string: text, locale: Locale(identifier: "en_US_POSIX")), number > 0
    else { return nil }
    return NSDecimalNumber(decimal: number * 1_000_000).intValue
  }

  override init(frame: NSRect) {
    super.init(frame: frame)
    name.frame = NSRect(x: 16, y: 13, width: 272, height: 17)
    provider.frame = NSRect(x: 286, y: 13, width: 130, height: 17)
    provider.alignment = .right
    for field in [name, provider] {
      field.font = .systemFont(ofSize: 12, weight: .semibold)
      field.textColor = Ink.lavender
    }
    detail.frame = NSRect(x: 16, y: 34, width: 400, height: 16)
    caption.frame = NSRect(x: 16, y: 98, width: 135, height: 16)
    for field in [detail, caption] {
      field.font = .systemFont(ofSize: 11, weight: .medium)
      field.textColor = Ink.muted
    }
    goal.frame = NSRect(x: 24, y: 65, width: 384, height: 18)
    goal.setAccessibilityLabel("Session brief")
    goal.placeholderString = "Session brief"
    budget.frame = NSRect(x: 24, y: 122, width: 120, height: 18)
    budget.placeholderString = "0.00"
    budget.setAccessibilityLabel("Session limit in USD")
    for field in [goal, budget] {
      field.delegate = self
      field.isBordered = false
      field.drawsBackground = false
      field.focusRingType = .none
      field.textColor = Ink.paper
      field.placeholderAttributedString = NSAttributedString(
        string: field.placeholderString ?? "", attributes: [.foregroundColor: Ink.muted])
      field.cell?.usesSingleLineMode = true
      field.cell?.isScrollable = true
      field.isAutomaticTextCompletionEnabled = false
      field.font = .systemFont(ofSize: 13)
    }
    cancel.frame = NSRect(x: 200, y: 116, width: 80, height: 29)
    accept.frame = NSRect(x: 286, y: 116, width: 130, height: 29)
    for control in [cancel, accept] {
      control.isBordered = false
      control.font = .systemFont(ofSize: 12, weight: .semibold)
      control.wantsLayer = true
      control.layer?.cornerRadius = 14
    }
    cancel.contentTintColor = Ink.muted
    for view: NSView in [name, provider, detail, goal, caption, budget, cancel, accept] {
      addSubview(view)
    }
    isHidden = true
  }

  required init?(coder: NSCoder) { nil }

  override func draw(_ dirtyRect: NSRect) {
    let shape = NSBezierPath(
      roundedRect: bounds.insetBy(dx: 0.5, dy: 0.5), xRadius: 16, yRadius: 16)
    Ink.fill(shape, Ink.color(0xffffff, 0.053))
    Ink.line(shape, Ink.color(0xf0ecff, Ink.contrast ? 0.52 : 0.08))
    for field in [goal, budget] {
      let well = NSBezierPath(
        roundedRect: field.frame.insetBy(dx: -8, dy: -5), xRadius: 8, yRadius: 8)
      Ink.fill(well, Ink.color(0x11111a, 0.62))
      let edge =
        field.currentEditor() == nil ? Ink.color(0xf0ecff, Ink.contrast ? 0.5 : 0.12) : Ink.lavender
      Ink.line(well, edge)
    }
  }

  func controlTextDidBeginEditing(_ notification: Notification) { needsDisplay = true }
  func controlTextDidEndEditing(_ notification: Notification) { needsDisplay = true }

  func begin(project: String, brief: String, complete: @escaping (Choice?) -> Void) {
    guard completion == nil else {
      complete(nil)
      return
    }
    name.stringValue = "Metered   /   " + project
    goal.stringValue = brief
    budget.stringValue = ""
    completion = complete
    isHidden = false
    update()
    window?.makeFirstResponder(brief.isEmpty ? goal : budget)
  }

  func cancelPending() { finish(nil) }

  private func finish(_ choice: Choice?) {
    guard let complete = completion else { return }
    completion = nil
    isHidden = true
    window?.makeFirstResponder(nil)
    goal.stringValue = ""
    budget.stringValue = ""
    name.stringValue = ""
    complete(choice)
  }

  private var choice: Choice? {
    let value = goal.stringValue
    guard let micros = Self.micros(budget.stringValue),
      !value.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
      !value.utf8.contains(0), value.utf8.count <= 4096
    else { return nil }
    return Choice(goal: value, micros: micros)
  }

  private func approve() {
    guard let choice else { return }
    finish(choice)
  }

  func controlTextDidChange(_ notification: Notification) { update() }

  private func update() {
    let valid = choice != nil
    accept.isEnabled = valid
    accept.contentTintColor = valid ? Ink.color(0x181925) : Ink.muted
    accept.layer?.backgroundColor = (valid ? Ink.lavender : Ink.color(0x393a47)).cgColor
  }
}


/// Stable parent-local session numbers survive restarts and are never reused.
/// Display text and model output never become executable commands.
@MainActor
struct ManagerWorker: Equatable {
  let number: Int
  let role: String
  let state: String
  let goal: String
  private(set) var task: String
  private(set) var preview: String?
  let answer: String?
  let lines: [String]

  init(_ row: Object) throws {
    guard let index = row["number"] as? Int, (1...64).contains(index),
      let name = row["role"] as? String, ["advisor", "visualizer"].contains(name),
      let phase = row["state"] as? String,
      ["ready", "queued", "working", "answered", "failed", "paused", "interrupted"].contains(phase)
    else { throw Refusal("manager_roster_invalid") }
    number = index
    role = name.capitalized
    state = phase
    goal = row["goal"] as? String ?? ""
    task = row["task"] as? String ?? goal
    preview = phase == "working" ? row["preview"] as? String : nil
    if state == "answered" {
      guard row["model"] as? String == ManagerModel.inkling.rawValue else {
        throw Refusal("manager_model_unverified")
      }
      answer = try string(row, "reply")
      lines = row["items"] as? [String] ?? []
      guard lines.count <= 6 else { throw Refusal("manager_roster_invalid") }
    } else {
      answer = nil
      lines = []
    }
  }

  mutating func forgetActivity() {
    task = goal
    preview = nil
  }

  var name: String { "\(role) \(number)" }

  var status: String {
    switch state {
    case "working", "queued": return "Working"
    case "answered": return "Done"
    case "failed": return "No answer"
    default: return humanLabel(state)
    }
  }

  var running: Bool { state == "working" || state == "queued" }
  var urgency: AgentState.Urgency {
    switch state {
    case "working", "queued": return .running
    case "failed", "interrupted": return .stopped
    case "answered": return .finished
    default: return .ready
    }
  }
  /// An answer, or the lack of one, stays true while the session is away.
  var settled: Bool { state == "answered" || state == "failed" }
  var activity: String { preview != nil ? "Writing" : state == "queued" ? "Queued" : status }
  var tint: NSColor {
    if running { return Ink.mint }
    if ["interrupted", "failed"].contains(state) { return Ink.coral }
    return Ink.muted
  }

  var subtitle: String {
    let source = preview ?? answer ?? (task.isEmpty ? "Waiting for a brief" : task)
    return source.split(whereSeparator: \.isWhitespace).joined(separator: " ")
  }

  var key: String { "worker-\(number)" }

  var card: ConversationCard.Content {
    if let answer {
      return .init(heading: name, text: answer, items: lines, managerModel: .inkling)
    }
    // The original brief is not the current assignment after a handoff.
    // Live task details belong to the explicitly opened session monitor.
    if running || state == "paused" {
      return .init(heading: name, text: activity + (running ? "…" : ""), accent: tint)
    }
    return .init(heading: name, text: state == "ready" ? "Waiting for a brief" : status, accent: tint)
  }

  var summary: String {
    let title = goal.split(whereSeparator: \.isWhitespace).joined(separator: " ")
    return name + " · " + status + (title.isEmpty ? "" : "   " + title.prefix(46))
  }
}


/// An opt-in window for this Manager's own sessions. Neither revealing nor
/// hiding this view dispatches work or changes the foreground destination.
@MainActor
private final class SessionRow: NSButton {
  override var isFlipped: Bool { true }
  private let name: String
  private let status: String
  private let subtitle: String
  private let tint: NSColor
  private let open: () -> Void
  private var hover = false
  private var tracking: NSTrackingArea?

  init(_ worker: ManagerWorker?, busy: Bool, open: @escaping () -> Void) {
    name = worker?.name ?? "Manager"
    status = worker?.activity ?? (busy ? "Working" : "Connected")
    subtitle = worker?.subtitle ?? ""
    tint = worker?.tint ?? Ink.mint
    self.open = open
    super.init(frame: .zero)
    isBordered = false
    title = ""
    target = self
    action = #selector(choose)
    setAccessibilityLabel(name + " · " + ManagerModel.inkling.name)
    setAccessibilityValue(status + (subtitle.isEmpty ? "" : " · " + subtitle))
    toolTip = worker == nil ? "Conversation" : "View " + name
  }

  required init?(coder: NSCoder) { nil }
  @objc private func choose() { open() }

  override func updateTrackingAreas() {
    super.updateTrackingAreas()
    if let tracking { removeTrackingArea(tracking) }
    let area = NSTrackingArea(
      rect: bounds, options: [.activeAlways, .mouseEnteredAndExited, .inVisibleRect],
      owner: self, userInfo: nil)
    addTrackingArea(area)
    tracking = area
  }

  override func mouseEntered(with event: NSEvent) { hover = true; needsDisplay = true }
  override func mouseExited(with event: NSEvent) { hover = false; needsDisplay = true }

  override func draw(_ dirtyRect: NSRect) {
    if hover || isHighlighted {
      Ink.fill(NSBezierPath(roundedRect: bounds, xRadius: 11, yRadius: 11), Ink.color(0xffffff, 0.06))
    }
    func line(_ text: String, _ font: NSFont, _ ink: NSColor) -> NSAttributedString {
      let style = NSMutableParagraphStyle()
      style.lineBreakMode = .byTruncatingTail
      return NSAttributedString(
        string: text, attributes: [.foregroundColor: ink, .font: font, .paragraphStyle: style])
    }
    let y: CGFloat = subtitle.isEmpty ? 10 : 7
    let caption = NSMutableAttributedString(
      attributedString: line(name, .systemFont(ofSize: 13, weight: .semibold), Ink.paper))
    caption.append(line("  ·  " + ManagerModel.inkling.name, .systemFont(ofSize: 11), Ink.muted))
    let state = line(status, .systemFont(ofSize: 11, weight: .medium), tint)
    let edge = bounds.width - ceil(state.size().width) - 12
    caption.draw(in: NSRect(x: 11, y: y, width: max(0, edge - 31), height: 17))
    Ink.fill(NSBezierPath(ovalIn: NSRect(x: edge - 10, y: y + 6, width: 5, height: 5)), tint)
    state.draw(at: NSPoint(x: edge, y: y + 1))
    if !subtitle.isEmpty {
      line(subtitle, .systemFont(ofSize: 12), Ink.lavender)
        .draw(in: NSRect(x: 11, y: 27, width: max(0, bounds.width - 23), height: 17))
    }
  }
}

@MainActor
final class SessionMonitor {
  private final class List: NSView { override var isFlipped: Bool { true } }
  let window = UtilityWindow(title: "Sessions", size: NSSize(width: 348, height: 148), interactive: true)
  private let surface = PillSurface()
  private let title = label("Sessions")
  private let divider = NSView()
  private let list = List()
  /// Session rows by worker number (-1 is the conversation row), kept while the worker they show is unchanged.
  private var sessionRows = [Int: (worker: ManagerWorker?, busy: Bool, view: SessionRow)]()
  private var emptyNote: NSTextField?
  private let scroll = NSScrollView()
  private let text = NSTextView()
  private lazy var hideButton = button("Hide") { [weak self] in self?.hide() }
  private lazy var back = button("Sessions") { [weak self] in self?.select(nil) }
  private lazy var message = button("Message") { [weak self] in self?.send("Message") }
  private lazy var pause: Button = button("Pause") { [weak self] in
    if let self { self.send(self.pause.title) }
  }
  private lazy var stop = button("Stop") { [weak self] in self?.send("Stop") }
  private weak var anchor: NSWindow?
  private var agents = [ManagerWorker]()
  private var busy = false
  private(set) var selection: Int?
  private(set) var shown = false
  var action: (Int, String) -> Void = { _, _ in }
  var onHide: () -> Void = {}

  init() {
    window.appearance = NSAppearance(named: .darkAqua)
    window.contentView = surface
    window.escape = { [weak self] in self?.hide() }
    window.becomesKeyOnlyIfNeeded = true
    title.textColor = Ink.paper
    title.font = .systemFont(ofSize: 14, weight: .semibold)
    divider.wantsLayer = true
    divider.layer?.backgroundColor = Ink.color(0xffffff, Ink.contrast ? 0.5 : 0.1).cgColor
    scroll.drawsBackground = false
    scroll.borderType = .noBorder
    scroll.hasVerticalScroller = true
    scroll.autohidesScrollers = true
    scroll.scrollerStyle = .overlay
    text.drawsBackground = false
    text.isEditable = false
    text.isSelectable = true
    text.isVerticallyResizable = true
    text.textContainer?.lineFragmentPadding = 0
    text.textContainerInset = .zero
    text.setAccessibilityLabel("Session activity")
    back.symbol("chevron.left", help: "All sessions", size: 12, tint: Ink.paper)
    stop.contentTintColor = Ink.coral
    for view in [title, divider, hideButton, back, scroll, message, pause, stop] {
      surface.addSubview(view)
    }
  }

  private func button(_ title: String, _ action: @escaping () -> Void) -> Button {
    let view = Button(title, action)
    view.isBordered = false
    view.font = .systemFont(ofSize: 12, weight: .medium)
    view.contentTintColor = Ink.lavender
    return view
  }

  private func send(_ verb: String) {
    guard let number = selection, agents.contains(where: { $0.number == number }) else { return }
    action(number, verb)
  }

  func show(beside parent: NSWindow, entries: [ManagerWorker], busy: Bool, focus: Int? = nil) {
    anchor = parent
    shown = true
    agents = entries
    self.busy = busy
    selection = focus
    drawContent(reset: true)
    if parent.isVisible {
      if parent.isKeyWindow || NSApp.isActive {
        window.orderFrontRegardless()
      } else {
        window.presentUpdate()
      }
    }
  }

  func hide() {
    guard shown else { return }
    shown = false
    window.orderOut(nil)
    selection = nil
    agents.removeAll()
    list.subviews.forEach { $0.removeFromSuperview() }
    sessionRows.removeAll()
    emptyNote = nil
    text.string = ""
    anchor = nil
    onHide()
  }

  func select(_ number: Int?) {
    guard shown else { return }
    selection = number
    drawContent(reset: true)
  }

  func update(_ entries: [ManagerWorker], busy: Bool) {
    guard shown, agents != entries || self.busy != busy else { return }
    let previous = agents.first { $0.number == selection }
    agents = entries
    self.busy = busy
    if selection != nil, previous == entries.first(where: { $0.number == selection }) { return }
    drawContent(reset: false)
  }

  // Prefer the open side. At a display edge, keep both surfaces on the
  // pointer's screen and keep the composer's input line reachable.
  static func position(beside pill: NSRect, size: NSSize, area: NSRect) -> NSRect {
    let inset: CGFloat = 10
    let right = pill.maxX + inset
    let left = pill.minX - inset - size.width
    var x = pill.midX - size.width / 2
    var y = pill.maxY - size.height
    if right + size.width <= area.maxX { x = right }
    else if left >= area.minX { x = left }
    else if pill.minY - size.height - inset >= area.minY { y = pill.minY - size.height - inset }
    else { y = pill.maxY + inset }
    return NSRect(
      x: round(max(area.minX, min(x, area.maxX - size.width))),
      y: round(max(area.minY, min(y, area.maxY - size.height))),
      width: size.width, height: size.height)
  }

  func place() {
    guard shown, let anchor, let area = (anchor.screen ?? NSScreen.main)?.visibleFrame else { return }
    let frame = Self.position(beside: anchor.frame, size: window.frame.size, area: area)
    if window.frame.origin != frame.origin { window.setFrameOrigin(frame.origin) }
  }

  private func drawContent(reset: Bool) {
    let width: CGFloat = 348
    let detail = agents.first { $0.number == selection }
    let answer = FormulaReader.shared.read(detail.flatMap { $0.answer ?? $0.preview } ?? "")
    guard FormulaPictures.shared.ready(answer.formulas, for: .manager, then: { [weak self] in self?.drawContent(reset: reset) })
    else { return }
    if detail == nil { selection = nil }
    let expanded = detail != nil
    back.isHidden = !expanded
    back.frame = NSRect(x: 10, y: 8, width: 23, height: 27)
    let x: CGFloat = expanded ? 37 : 19
    title.frame = NSRect(x: x, y: 13, width: width - x - 70, height: 18)
    title.stringValue = detail?.name ?? "Sessions"
    title.setAccessibilityLabel(title.stringValue)
    hideButton.frame = NSRect(x: width - 58, y: 8, width: 48, height: 28)
    divider.frame = NSRect(x: 17, y: 42, width: width - 34, height: 1)
    for button in [message, pause, stop] { button.isHidden = !expanded }
    let previous = reset ? 0 : scroll.contentView.bounds.minY
    var bottom: CGFloat
    if let worker = detail {
      let size = detailText(worker, width: width - 38)
      let visible = min(241, max(106, size.height))
      scroll.frame = NSRect(x: 19, y: 54, width: size.width, height: visible)
      if scroll.documentView !== text { scroll.documentView = text }
      text.frame = NSRect(x: 0, y: 0, width: size.width, height: max(visible, size.height))
      let y = scroll.frame.maxY + 9
      message.frame = NSRect(x: 10, y: y, width: 72, height: 26)
      message.isEnabled = worker.state != "paused" && !worker.running
      pause.title = worker.state == "paused" ? "Resume" : "Pause"
      pause.setAccessibilityLabel(pause.title)
      pause.frame = NSRect(x: 84, y: y, width: 64, height: 26)
      stop.frame = NSRect(x: width - 58, y: y, width: 48, height: 26)
      bottom = y + 35
    } else {
      let size = rows(width: width - 16)
      let visible = min(298, size.height)
      scroll.frame = NSRect(x: 8, y: 47, width: size.width, height: visible)
      if scroll.documentView !== list { scroll.documentView = list }
      list.frame = NSRect(origin: .zero, size: size)
      bottom = scroll.frame.maxY + 10
    }
    let maxY = max(0, (scroll.documentView?.bounds.height ?? 0) - scroll.bounds.height)
    scroll.contentView.scroll(to: NSPoint(x: 0, y: min(previous, maxY)))
    scroll.reflectScrolledClipView(scroll.contentView)
    let size = NSSize(width: width, height: bottom)
    if window.frame.size != size {
      window.setContentSize(size)
      window.invalidateShadow()
    }
    place()
  }

  /// Lays out session rows, reusing each row whose worker is unchanged and building only new or changed ones.
  private func rows(width: CGFloat) -> NSSize {
    var kept = Set<Int>()
    func place(_ key: Int, _ worker: ManagerWorker?, busy: Bool, frame: NSRect, make: () -> SessionRow) {
      kept.insert(key)
      if let cached = sessionRows[key], cached.worker == worker, cached.busy == busy {
        if cached.view.frame != frame { cached.view.frame = frame }
        return
      }
      sessionRows[key]?.view.removeFromSuperview()
      let row = make()
      row.frame = frame
      list.addSubview(row)
      sessionRows[key] = (worker, busy, row)
    }
    place(-1, nil, busy: busy, frame: NSRect(x: 0, y: 0, width: width, height: 37)) {
      SessionRow(nil, busy: busy) { [weak self] in self?.action(0, "Conversation") }
    }
    var y: CGFloat = 37
    for worker in agents {
      let number = worker.number
      place(number, worker, busy: false, frame: NSRect(x: 0, y: y, width: width, height: 51)) {
        SessionRow(worker, busy: false) { [weak self] in self?.select(number) }
      }
      y += 51
    }
    for key in sessionRows.keys where !kept.contains(key) {
      sessionRows.removeValue(forKey: key)?.view.removeFromSuperview()
    }
    if agents.isEmpty {
      let empty = emptyNote ?? label("No side sessions yet", secondary: true)
      empty.textColor = Ink.muted
      empty.frame = NSRect(x: 11, y: y + 3, width: width - 22, height: 18)
      if empty.superview == nil { list.addSubview(empty) }
      emptyNote = empty
      y += 27
    } else {
      emptyNote?.removeFromSuperview()
      emptyNote = nil
    }
    return NSSize(width: width, height: y)
  }

  private func detailText(_ worker: ManagerWorker, width: CGFloat) -> NSSize {
    let body = NSMutableAttributedString()
    func write(_ value: String, _ ink: NSColor, _ size: CGFloat, _ bold: Bool = false) {
      let paragraph = NSMutableParagraphStyle()
      paragraph.lineSpacing = 2.5
      let font = NSFont.systemFont(ofSize: size, weight: bold ? .medium : .regular)
      body.append(NSAttributedString(string: value, attributes: [
        .foregroundColor: ink, .font: font, .paragraphStyle: paragraph,
      ]))
    }
    write(ManagerModel.inkling.name + "   ·   ", Ink.muted, 12)
    write(worker.activity, worker.tint, 12, true)
    if !worker.task.isEmpty { write("\n\n" + worker.task, Ink.muted, 13) }
    if let answer = worker.answer ?? worker.preview {
      if worker.lines.isEmpty && worker.answer != nil {
        write("\n\n", Ink.paper, 14)
        body.append(ConversationCard.response(answer))
      } else {
        write("\n\n" + answer, Ink.paper, 14, !worker.lines.isEmpty)
      }
      for (i, line) in worker.lines.enumerated() {
        write("\n" + String(i + 1) + "   ", Ink.mint, 12, true)
        write(line, Ink.paper, 13)
      }
    }
    text.textStorage?.setAttributedString(body)
    guard let layout = text.layoutManager, let container = text.textContainer else {
      return NSSize(width: width, height: 106)
    }
    container.widthTracksTextView = false
    container.containerSize = NSSize(width: width - 5, height: .greatestFiniteMagnitude)
    layout.ensureLayout(for: container)
    return NSSize(width: width, height: ceil(layout.usedRect(for: container).height) + 6)
  }
}

struct ManagerOffer {
  let turn: String
  let epoch: String
  let revision: String
  let label: String
  let brief: String?
  var key: String { turn + "answered" }

  init?(_ proposal: Object, turn: String, epoch: String, revision: String) {
    self.turn = turn
    self.epoch = epoch
    self.revision = revision
    switch proposal["kind"] as? String {
    case "session":
      let role = proposal["role"] as? String ?? "advisor"
      guard ["advisor", "visualizer"].contains(role),
        let goal = proposal["goal"] as? String, !goal.isEmpty else { return nil }
      label = "Start " + role.capitalized + " · Free"
      brief = goal
    case "agent":
      guard let action = proposal["action"] as? String,
        ["message", "pause", "resume", "stop", "status", "result"].contains(action),
        let number = proposal["number"] as? Int, (1...64).contains(number)
      else { return nil }
      label = (["status", "result"].contains(action) ? "Show" : action.capitalized) + " agent \(number)"
      brief = proposal["text"] as? String
      guard (action == "message") == (brief?.isEmpty == false) else { return nil }
    default: return nil
    }
  }

  static func accepts(_ text: String) -> Bool {
    let command = text.lowercased().trimmingCharacters(
      in: CharacterSet.whitespacesAndNewlines.union(.punctuationCharacters))
    return ["go ahead", "yes", "do it", "go", "start it", "yes, go ahead", "yes please"].contains(command)
  }
}

/// Display history only. Connected replies are authored and receipted by Synth Code.
@MainActor
final class ManagerConversation {
  private(set) var history: [(String, String)] = []

  func clear() {
    history.removeAll()
  }

  func restore(_ entries: [(String, String)]) {
    history = Array(entries.prefix(8))
  }

  func remember(_ input: String, _ output: String) {
    history.insert(("You", input), at: 0)
    history.insert(("Session", output), at: 0)
    history = Array(history.prefix(8))
  }

  /// Acknowledge only a complete check-in. The editor can confirm text, never audio quality.
  static func isCheckIn(_ input: String) -> Bool {
    guard input.utf8.count <= 240 else { return false }
    let words = input.lowercased().replacingOccurrences(of: "’", with: "'")
      .split { $0.isWhitespace || ",.!?:;…—".contains($0) }.joined(separator: " ")
    let greeting =
      #"(?:(?:hello|hi|hey|yo)(?: manager)? |manager )?(?:(?:what's|whats|what is) up )?"#
    let receipt = #"(?:can|could|do) you hear (?:me|this)(?: now| okay| ok)?"#
    let presence = #"(?:did you get (?:that|this|my message)|are you there)"#
    let numbers = #"(?:1 2(?: 3)?|one two(?: three)?)"#
    let microphone = #"is (?:this|my) mic(?:rophone)? (?:on|working)"#
    let test = "mic(?:rophone)? check(?: " + numbers + ")?|testing " + numbers
    let checks = [receipt, presence, microphone, test].joined(separator: "|")
    let pattern = "^" + greeting + "(?:" + checks + ")$"
    return words.range(of: pattern, options: .regularExpression) != nil
  }

  static func unpaired(_ input: String) -> Object {
    let clean = input.trimmingCharacters(
      in: CharacterSet.whitespacesAndNewlines.union(.punctuationCharacters)
    )
    .lowercased().replacingOccurrences(of: "’", with: "'")
    .replacingOccurrences(
      of: #"^(?:hey\s+)?manager\b[,:\s]*"#, with: "", options: .regularExpression)
    if [
      "hi", "hey", "hello", "what's up", "whats up", "what is up", "what's new",
      "any updates", "how's it going", "what's running", "status", "show status",
      "what's going on", "catch me up", "how are things", "what's the status", "where are we",
    ].contains(clean) {
      return ["kind": "reply", "reply": "No active session"]
    }
    let pattern =
      #"^(?:(?:hey )?manager[, ]+)?(?:please )?(?:open|launch|begin|start|create|kick off|spin up) (?:(?:a|another|the) )?(?:new )?(?:manager )?session(?: (?:for|to|about|named|called|on) |[:,-] *|[.!?]?$)"#
    if let range = input.range(of: pattern, options: [.regularExpression, .caseInsensitive]) {
      return ["kind": "suggest", "goal": String(input[range.upperBound...])]
    }
    return [
      "kind": "unavailable", "reason": "not_connected", "model": ManagerModel.inkling.rawValue,
    ]
  }

  enum ReplyFailure: String, Error, CaseIterable {
    case unavailable = "Manager unavailable"
    case interrupted = "Manager interrupted"
    case failed = "No Manager reply"
  }
}

/// Bounded per-session reply card and transcript continuity across switches and reconnects.
@MainActor
final class PillSessionCache {
  struct Snapshot {
    var card: ConversationCard.Content?
    var cardKey: String?
    var cardVisible = false
    var lastReplyKey: String?
    var history: [(String, String)] = []
    var nativeTranscript: [(role: String, text: String)] = []
    var nativeModelLabel: String?
    var nativeModelID: String?
  }

  private var entries: [Destination?: Snapshot] = [:]
  private var order: [Destination?] = []
  private let limit = 60

  func snapshot(for session: Destination?) -> Snapshot? {
    entries[session]
  }

  func save(_ snapshot: Snapshot, for session: Destination?) {
    if snapshot.card == nil && snapshot.lastReplyKey == nil && snapshot.history.isEmpty
      && snapshot.nativeTranscript.isEmpty
    {
      remove(for: session)
      return
    }
    entries[session] = snapshot
    order.removeAll { $0 == session }
    order.insert(session, at: 0)
    if order.count > limit {
      let evicted = order.removeLast()
      entries.removeValue(forKey: evicted)
    }
  }

  func markCardHidden(for session: Destination?) {
    guard var existing = entries[session] else { return }
    existing.cardVisible = false
    entries[session] = existing
  }

  func remove(for session: Destination?) {
    entries.removeValue(forKey: session)
    order.removeAll { $0 == session }
  }

  func clear() {
    entries.removeAll()
    order.removeAll()
  }
}
