import AppKit

/// The dialogs of `/security`, `/sites`, `/box`, `/leak` and `/model-access`. Their words come from the runtime
/// (`security_command.py`, `box_command.py`, `leak_command.py`, `model_access.py`): the first line is the heading.
@MainActor
enum SecurityDialogs {
  /// A dialog with a list to choose from, or with a button for each step.
  @MainActor struct Choice {
    let dialog: Dialog
    let menu: NSPopUpButton?
    /// What each row of the menu, or each button after the first, stands for.
    let words: [String]
  }

  /// A question of the runtime: what happens after a yes, and `shown`, which names exactly this question.
  @MainActor struct Question {
    let dialog: Dialog, shown: String

    init?(_ asked: Object, yes: String) {
      guard let title = asked["title"] as? String, let text = asked["text"] as? String,
        let shown = asked["shown"] as? String else { return nil }
      self.shown = shown
      dialog = Dialog()
      dialog.messageText = title.hasSuffix("?") ? title : "\(title)?"
      dialog.shows(text, isPatch: asked["patch"] as? Bool == true)
      dialog.addButton(withTitle: "Cancel")
      dialog.addButton(withTitle: asked["yes"] as? String ?? yes)
    }

    func isAllowed() -> Bool { dialog.runModal() == .alertSecondButtonReturn }
  }

  /// What the runtime said, with one button that closes it.
  static func answer(_ reply: Object, closes: String = "OK", under menu: NSView? = nil) -> Dialog {
    let lines = (reply["text"] as? String ?? "").split(separator: "\n", maxSplits: 1).map(String.init)
    let dialog = Dialog()
    dialog.messageText = lines.first ?? ""
    dialog.shows(lines.count > 1 ? lines[1] : "", isPatch: reply["patch"] as? Bool == true, above: menu)
    dialog.addButton(withTitle: closes)
    return dialog
  }

  /// `/security` without words. CURRENT is nil while no preset is chosen, and then the first row is no choice.
  static func presets(_ presets: [Object], current: String?, text: String) -> Choice {
    let words = (current == nil ? [""] : []) + presets.compactMap { $0["word"] as? String }
    let titles = (current == nil ? ["No preset is chosen"] : []) + presets.compactMap { $0["title"] as? String }
    let menu = menu(titles, "Security of this project")
    if let current, let at = words.firstIndex(of: current) { menu.selectItem(at: at) }
    let dialog = Dialog()
    dialog.messageText = "Who may get this project's text?"
    dialog.shows(text, above: menu)
    dialog.addButton(withTitle: "Change")
    dialog.addButton(withTitle: "Cancel")
    return Choice(dialog: dialog, menu: menu, words: words)
  }

  /// One answer of `/leak`, with the companies to look at, or the next steps with one company.
  static func leak(_ reply: Object) -> Choice {
    if let companies = reply["companies"] as? [Object] {
      let menu = menu(companies.compactMap { $0["title"] as? String }, "Company")
      let dialog = answer(reply, closes: "Done", under: menu)
      dialog.addButton(withTitle: "Look closer")
      return Choice(dialog: dialog, menu: menu, words: companies.compactMap { $0["words"] as? String })
    }
    let dialog = answer(reply, closes: "Done")
    let steps = reply["steps"] as? [Object] ?? []
    for step in steps { dialog.addButton(withTitle: step["title"] as? String ?? "") }
    return Choice(dialog: dialog, menu: nil, words: steps.compactMap { $0["words"] as? String })
  }

  static let allow = "Allow…", takeBack = "Take back"

  static func modelAccess(_ reply: Object) -> Choice {
    let dialog = answer(reply, closes: "Done")
    let steps = ((reply["question"] as? Object)?["shown"] is String ? [allow] : []) + (reply["given"] as? Bool == true ? [takeBack] : [])
    for step in steps { dialog.addButton(withTitle: step) }
    return Choice(dialog: dialog, menu: nil, words: steps)
  }

  private static func menu(_ titles: [String], _ label: String) -> NSPopUpButton {
    let menu = NSPopUpButton(frame: NSRect(x: 0, y: 0, width: 230, height: 30), pullsDown: false)
    menu.addItems(withTitles: titles)
    menu.setAccessibilityLabel(label)
    return menu
  }
}

extension SecurityDialogs.Choice {
  /// Shows it, and returns what the person picked, or nil. PICKS is the button that takes the menu's row.
  func pick(_ picks: NSApplication.ModalResponse = .alertSecondButtonReturn) -> String? {
    let pressed = dialog.runModal()
    let at: Int
    if let menu {
      guard pressed == picks else { return nil }
      at = menu.indexOfSelectedItem
    } else { at = pressed.rawValue - picks.rawValue }
    // An empty word is no choice.
    return words.indices.contains(at) && !words[at].isEmpty ? words[at] : nil
  }
}

/// Keeps `/security` in one piece: AppKit breaks a line behind the slash, and what is left reads like another command.
private final class WholeCommands: NSObject, NSLayoutManagerDelegate {
  @MainActor static let shared = WholeCommands()

  func layoutManager(_ manager: NSLayoutManager, shouldBreakLineByWordBeforeCharacterAt index: Int) -> Bool {
    guard index > 0, let text = manager.textStorage?.string as NSString?, text.character(at: index - 1) == 0x2F else { return true }
    return index > 1 && text.character(at: index - 2) != 0x20
  }
}

extension Dialog {
  private static let width: CGFloat = 480, patchWidth: CGFloat = 600, tallest: CGFloat = 440

  /// TEXT under the heading, and CONTROL under it. AppKit wraps a longer text in a narrow column, drops the space
  /// before an indented line, and lets it push the buttons off the screen. So all but one or two short lines get a page.
  func shows(_ text: String, isPatch: Bool = false, above control: NSView? = nil) {
    let lines = text.split(separator: "\n", omittingEmptySubsequences: false).map(String.init)
    guard lines.count > 2 || isPatch || lines.contains(where: { $0.count > 60 }) else {
      informativeText = text
      accessoryView = control
      return
    }
    let page = Self.page(isPatch ? Self.patch(text) : Self.styled(lines), width: isPatch ? Self.patchWidth : Self.width)
    page.documentView?.setAccessibilityLabel(messageText)
    guard let control else { accessoryView = page; return }
    let gap: CGFloat = 12
    let both = NSView(frame: NSRect(x: 0, y: 0, width: page.frame.width, height: page.frame.height + gap + control.frame.height))
    page.setFrameOrigin(NSPoint(x: 0, y: control.frame.height + gap))
    both.addSubview(page)
    both.addSubview(control)
    accessoryView = both
  }

  /// One paragraph for each line, with its name before the first dot in bold, or all of a line that stands over a list.
  /// An indented line belongs to the one above it, can hold an agent's own words, and is never bold. Its end goes on
  /// further in than any line starts.
  private static func styled(_ lines: [String]) -> NSAttributedString {
    let indents = lines.map { $0.prefix { $0 == " " }.count }
    let outer = zip(lines, indents).filter { !$0.0.isEmpty }.map(\.1).min() ?? 0
    let text = NSMutableAttributedString()
    for (index, line) in lines.enumerated() {
      let isInner = indents[index] > outer, isBeforeInner = index + 1 < lines.count && indents[index + 1] > outer
      let words = line.drop { $0 == " " }
      let style = NSMutableParagraphStyle()
      style.firstLineHeadIndent = isInner ? 14 : 0
      style.headIndent = style.firstLineHeadIndent + 14
      style.paragraphSpacing = isBeforeInner ? 2 : 5
      text.append(NSAttributedString(string: words + (index == lines.count - 1 ? "" : "\n"), attributes: [
        .font: NSFont.systemFont(ofSize: 12), .foregroundColor: NSColor.labelColor, .paragraphStyle: style,
      ]))
      let dot = words.range(of: " · ")
      if !isInner, dot != nil || isBeforeInner {
        let name = NSRange(words.startIndex..<(dot?.lowerBound ?? words.endIndex), in: words)
        let start = text.length - (words as Substring).utf16.count - (index == lines.count - 1 ? 0 : 1)
        text.addAttribute(.font, value: NSFont.systemFont(ofSize: 12, weight: .semibold),
                          range: NSRange(location: start, length: name.length))
      }
    }
    return text
  }

  private static func patch(_ text: String) -> NSAttributedString {
    NSAttributedString(string: text, attributes: [
      .font: NSFont.monospacedSystemFont(ofSize: 11, weight: .regular), .foregroundColor: NSColor.labelColor,
    ])
  }

  /// As high as its text, and one that scrolls says so by its frame and a scroller that stays.
  private static func page(_ text: NSAttributedString, width: CGFloat) -> NSScrollView {
    let scroll = NSTextView.scrollableTextView(), page = scroll.documentView as! NSTextView
    page.isEditable = false
    page.drawsBackground = false
    scroll.drawsBackground = false
    page.textStorage?.setAttributedString(text)
    scroll.scrollerStyle = .legacy
    scroll.autohidesScrollers = false
    scroll.hasVerticalScroller = false
    scroll.frame = NSRect(x: 0, y: 0, width: width, height: tallest)
    scroll.tile()
    guard let manager = page.layoutManager, let container = page.textContainer else { return scroll }
    manager.delegate = WholeCommands.shared
    manager.ensureLayout(for: container)
    let high = ceil(manager.usedRect(for: container).height) + 2 * page.textContainerInset.height + 1
    if high <= tallest {
      scroll.frame.size.height = high
    } else {
      (scroll.borderType, scroll.hasVerticalScroller) = (.lineBorder, true)
    }
    scroll.tile()
    page.scroll(.zero)
    return scroll
  }
}
