// SUB-1145. Non-blocking native popovers and sheets for notebook prompts.
import AppKit

/// The system draws its ring, its default button and its caret in its own blue; the notebook has one accent.
@MainActor
enum NotebookFocusRing {
  static func draw(in bounds: NSRect, radius: CGFloat = 5) {
    let ring = NSBezierPath(roundedRect: bounds.insetBy(dx: 1, dy: 1), xRadius: radius, yRadius: radius)
    ring.lineWidth = 2
    NotebookWorkspace.ink.setStroke()
    ring.stroke()
  }
}

/// A button without a ground. The keyboard's place has the notebook's accent.
@MainActor
class NotebookPlainButton: NSButton {
  override var focusRingType: NSFocusRingType { get { .none } set {} }

  override func becomeFirstResponder() -> Bool { needsDisplay = true; return super.becomeFirstResponder() }
  override func resignFirstResponder() -> Bool { needsDisplay = true; return super.resignFirstResponder() }

  override func draw(_ dirtyRect: NSRect) {
    super.draw(dirtyRect)
    if window?.firstResponder === self { NotebookFocusRing.draw(in: bounds) }
  }
}

/// A line of text in a prompt.
@MainActor
final class NotebookPromptField: NSTextField {
  private(set) var isEdited = false { didSet { needsDisplay = true } }

  override init(frame: NSRect) {
    super.init(frame: frame)
    focusRingType = .none
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { fatalError("Built in code") }

  override func becomeFirstResponder() -> Bool {
    guard super.becomeFirstResponder() else { return false }
    (currentEditor() as? NSTextView)?.insertionPointColor = NotebookWorkspace.ink
    isEdited = true
    return true
  }

  override func textDidEndEditing(_ notification: Notification) {
    super.textDidEndEditing(notification)
    isEdited = false
  }

  override func draw(_ dirtyRect: NSRect) {
    super.draw(dirtyRect)
    if isEdited { NotebookFocusRing.draw(in: bounds, radius: 3) }
  }
}

/// A button that stays pressed while its part is open. AppKit would fill it with the accent of the whole Mac.
@MainActor
final class NotebookToggleButton: NSButton {
  override var state: NSControl.StateValue {
    didSet {
      let isOn = state == .on
      bezelColor = isOn ? NotebookWorkspace.chosenGround : nil
      // AppKit writes white on a pressed button of this style, whatever its tint. Only a color in the title holds.
      let line = NSMutableAttributedString(attributedString: attributedTitle)
      let whole = NSRange(location: 0, length: line.length)
      if isOn {
        line.addAttribute(.foregroundColor, value: NotebookWorkspace.text, range: whole)
      } else {
        line.removeAttribute(.foregroundColor, range: whole)
      }
      attributedTitle = line
    }
  }
}

/// The one main action of a prompt.
@MainActor
final class NotebookMainButton: NSButton {
  override func draw(_ dirtyRect: NSRect) {
    let ground = NSBezierPath(roundedRect: bounds.insetBy(dx: 0, dy: 1), xRadius: 6, yRadius: 6)
    (isEnabled ? NotebookWorkspace.ink : NotebookWorkspace.quiet.withAlphaComponent(0.35)).setFill()
    ground.fill()
    if isHighlighted {
      NSColor.black.withAlphaComponent(0.12).setFill()
      ground.fill()
    }
    let words = NSAttributedString(string: title, attributes: [
      .font: NSFont.systemFont(ofSize: 13, weight: .medium), .foregroundColor: NotebookWorkspace.onInk,
    ])
    let size = words.size()
    words.draw(at: NSPoint(x: (bounds.width - size.width) / 2, y: (bounds.height - size.height) / 2))
  }
}

@MainActor
final class NotebookTextPromptController: NSViewController {
  private let headingText: String
  private let initialValue: String
  private let placeholderText: String
  private let fieldLabel: String
  private let confirmTitle: String
  private let fieldWidth: CGFloat
  private let onSubmit: (String) -> Void
  private let onCancel: () -> Void

  let field = NotebookPromptField(frame: .zero)
  let confirmButton = NotebookMainButton(title: "", target: nil, action: nil)
  let cancelButton = NSButton(title: "Cancel", target: nil, action: nil)

  init(
    title: String,
    initialValue: String,
    placeholder: String,
    accessibilityLabel: String,
    confirmTitle: String,
    width: CGFloat = 300,
    onSubmit: @escaping (String) -> Void,
    onCancel: @escaping () -> Void
  ) {
    self.headingText = title
    self.initialValue = initialValue
    self.placeholderText = placeholder
    self.fieldLabel = accessibilityLabel
    self.confirmTitle = confirmTitle
    self.fieldWidth = width
    self.onSubmit = onSubmit
    self.onCancel = onCancel
    super.init(nibName: nil, bundle: nil)
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { fatalError("Built in code") }

  override func loadView() {
    let totalWidth = fieldWidth + 28
    let container = NSView(frame: NSRect(x: 0, y: 0, width: totalWidth, height: 112))
    let heading = NSTextField(labelWithString: headingText)
    heading.font = .systemFont(ofSize: 13, weight: .semibold)
    heading.frame = NSRect(x: 14, y: 80, width: fieldWidth, height: 18)

    field.stringValue = initialValue
    field.placeholderString = placeholderText
    field.setAccessibilityLabel(fieldLabel)
    field.frame = NSRect(x: 14, y: 46, width: fieldWidth, height: 26)
    field.target = self
    field.action = #selector(submitAction)

    cancelButton.bezelStyle = .rounded
    cancelButton.target = self
    cancelButton.action = #selector(cancelAction)
    cancelButton.keyEquivalent = "\u{1b}"
    cancelButton.frame = NSRect(x: totalWidth - 178, y: 12, width: 76, height: 26)

    confirmButton.title = confirmTitle
    confirmButton.bezelStyle = .rounded
    confirmButton.target = self
    confirmButton.action = #selector(submitAction)
    confirmButton.keyEquivalent = "\r"
    confirmButton.frame = NSRect(x: totalWidth - 96, y: 12, width: 82, height: 26)

    for subview in [heading, field, cancelButton, confirmButton] as [NSView] {
      container.addSubview(subview)
    }
    view = container
  }

  override func viewDidAppear() {
    super.viewDidAppear()
    view.window?.makeFirstResponder(field)
  }

  @objc private func submitAction() { submit() }
  @objc private func cancelAction() { cancel() }

  func submit() {
    let value = field.stringValue
    guard !value.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return }
    onSubmit(value)
  }

  func cancel() {
    onCancel()
  }
}

@MainActor
final class NotebookConfirmPromptController: NSViewController {
  private let promptTitle: String
  private let confirmTitle: String
  private let onConfirm: () -> Void
  private let onCancel: () -> Void

  let confirmButton = NotebookMainButton(title: "", target: nil, action: nil)
  let cancelButton = NSButton(title: "Cancel", target: nil, action: nil)

  init(
    title: String,
    confirmTitle: String,
    onConfirm: @escaping () -> Void,
    onCancel: @escaping () -> Void
  ) {
    self.promptTitle = title
    self.confirmTitle = confirmTitle
    self.onConfirm = onConfirm
    self.onCancel = onCancel
    super.init(nibName: nil, bundle: nil)
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { fatalError("Built in code") }

  override func loadView() {
    let width: CGFloat = 292
    let container = NSView(frame: NSRect(x: 0, y: 0, width: width, height: 82))
    let heading = NSTextField(labelWithString: promptTitle)
    heading.font = .systemFont(ofSize: 13, weight: .semibold)
    heading.frame = NSRect(x: 14, y: 48, width: width - 28, height: 20)

    cancelButton.bezelStyle = .rounded
    cancelButton.target = self
    cancelButton.action = #selector(cancelAction)
    cancelButton.keyEquivalent = "\u{1b}"
    cancelButton.frame = NSRect(x: width - 172, y: 12, width: 74, height: 26)

    confirmButton.title = confirmTitle
    confirmButton.bezelStyle = .rounded
    confirmButton.target = self
    confirmButton.action = #selector(confirmAction)
    confirmButton.keyEquivalent = "\r"
    confirmButton.frame = NSRect(x: width - 92, y: 12, width: 78, height: 26)

    for subview in [heading, cancelButton, confirmButton] as [NSView] {
      container.addSubview(subview)
    }
    view = container
  }

  @objc private func confirmAction() { submit() }
  @objc private func cancelAction() { cancel() }

  func submit() { onConfirm() }
  func cancel() { onCancel() }
}

@MainActor
final class NotebookQuestionSheetController: NSViewController {
  private let headingText: String
  private let subtitleText: String?
  private let fields: [(String, String, [String])]
  private let onSave: ([String: [String]]) -> Void
  private let onCancel: () -> Void

  private(set) var editors: [String: NSTextView] = [:]
  private var firstEditor: NSTextView?

  init(
    title: String,
    subtitle: String?,
    fields: [(String, String, [String])],
    onSave: @escaping ([String: [String]]) -> Void,
    onCancel: @escaping () -> Void
  ) {
    self.headingText = title
    self.subtitleText = subtitle
    self.fields = fields
    self.onSave = onSave
    self.onCancel = onCancel
    super.init(nibName: nil, bundle: nil)
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { fatalError("Built in code") }

  override func loadView() {
    let width: CGFloat = 468
    let rowHeight: CGFloat = 62
    let headerHeight: CGFloat = subtitleText == nil ? 38 : 54
    let footerHeight: CGFloat = 48
    let totalHeight = headerHeight + rowHeight * CGFloat(fields.count) + footerHeight
    let container = NSView(frame: NSRect(x: 0, y: 0, width: width, height: totalHeight))

    let heading = NSTextField(labelWithString: headingText)
    heading.font = .systemFont(ofSize: 14, weight: .semibold)
    heading.frame = NSRect(x: 18, y: totalHeight - 30, width: width - 36, height: 20)
    container.addSubview(heading)

    if let subtitleText, !subtitleText.isEmpty {
      let subtitle = NSTextField(labelWithString: subtitleText)
      subtitle.font = .systemFont(ofSize: 12)
      subtitle.textColor = NotebookWorkspace.quiet
      subtitle.frame = NSRect(x: 18, y: totalHeight - 48, width: width - 36, height: 16)
      container.addSubview(subtitle)
    }

    for (index, field) in fields.enumerated() {
      let bottom = footerHeight + CGFloat(fields.count - index - 1) * rowHeight
      let label = NSTextField(labelWithString: field.1)
      label.font = .systemFont(ofSize: 12, weight: .medium)
      label.frame = NSRect(x: 18, y: bottom + 40, width: width - 36, height: 16)
      let scroll = NSScrollView(frame: NSRect(x: 18, y: bottom + 4, width: width - 36, height: 34))
      scroll.borderType = .bezelBorder
      scroll.hasVerticalScroller = true
      let text = NSTextView(frame: scroll.bounds)
      text.isRichText = false
      text.font = .systemFont(ofSize: 13)
      text.insertionPointColor = NotebookWorkspace.ink
      text.string = field.2.joined(separator: "\n")
      text.isVerticallyResizable = true
      text.autoresizingMask = [.width]
      text.textContainer?.widthTracksTextView = true
      text.setAccessibilityLabel(field.1)
      scroll.documentView = text
      container.addSubview(label)
      container.addSubview(scroll)
      editors[field.0] = text
      if firstEditor == nil { firstEditor = text }
    }

    let cancelButton = NSButton(title: "Cancel", target: self, action: #selector(cancelAction))
    cancelButton.bezelStyle = .rounded
    cancelButton.keyEquivalent = "\u{1b}"
    cancelButton.frame = NSRect(x: width - 210, y: 12, width: 78, height: 26)

    let saveButton = NotebookMainButton(title: "Save question", target: self, action: #selector(saveAction))
    saveButton.bezelStyle = .rounded
    saveButton.keyEquivalent = "\r"
    saveButton.frame = NSRect(x: width - 126, y: 12, width: 108, height: 26)

    container.addSubview(cancelButton)
    container.addSubview(saveButton)
    view = container
  }

  override func viewDidAppear() {
    super.viewDidAppear()
    if let firstEditor { view.window?.makeFirstResponder(firstEditor) }
  }

  @objc private func saveAction() { submit() }
  @objc private func cancelAction() { cancel() }

  func submit() {
    var payload: [String: [String]] = [:]
    for (key, _, _) in fields {
      let raw = editors[key]?.string ?? ""
      payload[key] = raw.split(separator: "\n")
        .map { $0.trimmingCharacters(in: .whitespaces) }
        .filter { !$0.isEmpty }
    }
    onSave(payload)
  }

  func cancel() { onCancel() }
}

@MainActor
final class NotebookCompareDraftController: NSViewController {
  private let headingText: String
  private let diffBody: String
  private let allowEditAgainstCurrent: Bool
  private let onDecision: (NotebookWorkspace.DraftDecision?) -> Void

  init(
    title: String,
    body: String,
    allowEditAgainstCurrent: Bool,
    onDecision: @escaping (NotebookWorkspace.DraftDecision?) -> Void
  ) {
    self.headingText = title
    self.diffBody = body
    self.allowEditAgainstCurrent = allowEditAgainstCurrent
    self.onDecision = onDecision
    super.init(nibName: nil, bundle: nil)
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { fatalError("Built in code") }

  override func loadView() {
    let width: CGFloat = 520
    let height: CGFloat = 368
    let container = NSView(frame: NSRect(x: 0, y: 0, width: width, height: height))

    let heading = NSTextField(labelWithString: headingText)
    heading.font = .systemFont(ofSize: 14, weight: .semibold)
    heading.frame = NSRect(x: 18, y: height - 32, width: width - 36, height: 20)
    container.addSubview(heading)

    let scroll = NSScrollView(frame: NSRect(x: 18, y: 52, width: width - 36, height: height - 92))
    scroll.borderType = .bezelBorder
    scroll.hasVerticalScroller = true
    let text = NSTextView(frame: scroll.contentView.bounds)
    text.isEditable = false
    text.isRichText = false
    text.font = .systemFont(ofSize: 13)
    text.textContainerInset = NSSize(width: 10, height: 10)
    text.string = diffBody
    text.textContainer?.widthTracksTextView = true
    text.isVerticallyResizable = true
    text.autoresizingMask = [.width]
    scroll.documentView = text
    container.addSubview(scroll)

    var x: CGFloat = width - 18
    func addButton(_ title: String, selector: Selector, width buttonWidth: CGFloat, key: String = "") {
      x -= buttonWidth
      let button = NSButton(title: title, target: self, action: selector)
      button.bezelStyle = .rounded
      button.keyEquivalent = key
      button.frame = NSRect(x: x, y: 14, width: buttonWidth, height: 26)
      container.addSubview(button)
      x -= 8
    }

    if allowEditAgainstCurrent {
      addButton("Edit draft", selector: #selector(editCurrent), width: 92)
    }
    addButton("Use disk", selector: #selector(useDisk), width: 88)
    addButton("Keep as new", selector: #selector(keepCopy), width: 106)
    addButton("Cancel", selector: #selector(cancelAction), width: 76, key: "\u{1b}")

    view = container
  }

  @objc private func editCurrent() { choose(.edit) }
  @objc private func useDisk() { choose(.current) }
  @objc private func keepCopy() { choose(.copy) }
  @objc private func cancelAction() { choose(nil) }

  func choose(_ decision: NotebookWorkspace.DraftDecision?) {
    onDecision(decision)
  }
}

@MainActor
extension NotebookWorkspace {
  func dismissPrompts() {
    if let popover = activePopover {
      activePopover = nil
      popover.performClose(nil)
    }
    if let sheet = activeSheet {
      activeSheet = nil
      if let host = window, host.sheets.contains(sheet) {
        host.endSheet(sheet)
      } else {
        sheet.orderOut(nil)
      }
    }
    activePromptController = nil
  }

  func presentPopoverPrompt(_ controller: NSViewController, anchor: NSView) {
    dismissPrompts()
    _ = controller.view
    activePromptController = controller
    guard let hostWindow = window, hostWindow.isVisible, anchor.window === hostWindow else {
      return
    }
    let popover = NSPopover()
    popover.behavior = .transient
    popover.contentViewController = controller
    popover.contentSize = controller.view.frame.size
    activePopover = popover
    let targetView = anchor.isHidden ? self : anchor
    popover.show(relativeTo: targetView.bounds, of: targetView, preferredEdge: .maxY)
  }

  func presentSheetPrompt(_ controller: NSViewController) {
    dismissPrompts()
    let contentView = controller.view
    activePromptController = controller
    guard let hostWindow = window, hostWindow.isVisible else {
      return
    }
    let sheet = NSWindow(
      contentRect: contentView.frame,
      styleMask: [.titled],
      backing: .buffered,
      defer: false)
    sheet.isReleasedWhenClosed = false
    sheet.autorecalculatesKeyViewLoop = true
    sheet.contentViewController = controller
    activeSheet = sheet
    hostWindow.beginSheet(sheet) { [weak self] _ in
      guard let self else { return }
      if self.activeSheet === sheet { self.activeSheet = nil }
      if self.activePromptController === controller { self.activePromptController = nil }
    }
  }
}
