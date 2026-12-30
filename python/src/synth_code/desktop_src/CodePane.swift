import AppKit
import Darwin

extension Destination {
  /// The same checked executable, workspace, run and state as the owner pipe. No shell.
  func codingClient(create: Bool) throws -> Process {
    let process = try launch()
    guard let args = process.arguments, args.suffix(2) == ["side-angel", "app"] else {
      throw Refusal("invalid_client")
    }
    process.arguments = sessionArguments(args) + [create ? "open" : "attach", "--view", "desktop"]
    process.currentDirectoryURL = URL(fileURLWithPath: workspace, isDirectory: true)
    process.environment?["TERM"] = "xterm-256color"
    process.environment?["LANG"] = "en_US.UTF-8"
    process.environment?["LC_CTYPE"] = "en_US.UTF-8"
    process.environment?["PYTHONUTF8"] = "1"
    return process
  }

  /// The global arguments for a command that can start this session. `--offline` would start it without a network.
  /// The app's own `--offline` only skips its account and update checks, so the environment alone passes that on.
  func sessionArguments(
    _ launch: [String], environment: [String: String] = ProcessInfo.processInfo.environment
  ) -> [String] {
    let offline = environment["SYNTH_CODE_OFFLINE"] == "1"
    return launch.dropLast(2).map { $0 == "--offline" && !offline ? "--local-client" : $0 }
  }
}

@MainActor
final class CodePane: NSView {
  static let background = Ink.color(0x161819)
  private static let colors = [
    0x17191b, 0xf18179, 0x8bd3a7, 0xebc17a, 0x83bdf9, 0xcfa3f6, 0x8adace, 0xe3e7e5,
    0x89918e, 0xff9c90, 0xa0efb1, 0xffdc99, 0xa8ceff, 0xefbcff, 0xb4f5ee, 0xffffff,
  ]
  private let inset: CGFloat = 14
  private let regular = NSFont.monospacedSystemFont(ofSize: 13, weight: .regular)
  private let bold = NSFont.monospacedSystemFont(ofSize: 13, weight: .semibold)
  private let lineHeight: CGFloat = 19
  private var advance: CGFloat { regular.maximumAdvancement.width }
  private var child: Process?
  private var reader: DispatchSourceRead?
  private var fd: Int32 = -1
  private var pendingInput = Data()
  private var drain: DispatchWorkItem?
  private var generation: UInt64 = 0
  private(set) var target: Destination?
  private(set) var screen = CodeScreen(columns: 80, rows: 24)
  var ended: (Bool) -> Void = { _ in }
  var running: Bool { child?.isRunning == true }
  override var acceptsFirstResponder: Bool { running }
  override var isFlipped: Bool { true }
  override var isOpaque: Bool { true }

  override init(frame: NSRect) {
    super.init(frame: frame)
    clipsToBounds = true
    setAccessibilityElement(true)
    setAccessibilityRole(.textArea)
    setAccessibilityLabel("Coding session")
  }

  required init?(coder: NSCoder) { nil }

  override func accessibilityValue() -> Any? {
    (0..<screen.rows).map { screen.line($0) }.joined(separator: "\n")
  }

  private var dimensions: winsize {
    winsize(ws_row: UInt16(screen.rows), ws_col: UInt16(screen.columns), ws_xpixel: 0, ws_ypixel: 0)
  }

  func start(_ destination: Destination, create: Bool = false) throws {
    guard child == nil, fd == -1 else { throw Refusal("coding_view_busy") }
    let process = try destination.codingClient(create: create)
    updateGrid()
    var master: Int32 = -1
    var slave: Int32 = -1
    var size = dimensions
    guard openpty(&master, &slave, nil, nil, &size) == 0 else {
      throw Refusal("coding_terminal_unavailable")
    }
    let tty = FileHandle(fileDescriptor: slave, closeOnDealloc: true)
    defer { try? tty.close() }
    guard fcntl(master, F_SETFD, FD_CLOEXEC) != -1,
      fcntl(slave, F_SETFD, FD_CLOEXEC) != -1,
      fcntl(master, F_SETFL, O_NONBLOCK) != -1
    else {
      Darwin.close(master)
      throw Refusal("coding_terminal_unavailable")
    }
    process.standardInput = tty
    process.standardOutput = tty
    process.standardError = tty
    let watch = DispatchSource.makeReadSource(fileDescriptor: master, queue: .main)
    let owned = master
    watch.setCancelHandler { Darwin.close(owned) }
    watch.setEventHandler { [weak self] in
      guard let self, self.fd == owned else { return }
      self.readBytes()
    }
    process.terminationHandler = { [weak self] finished in
      DispatchQueue.main.async { [weak self] in
        guard let self, finished === self.child else { return }
        self.readBytes()
        self.releaseTerminal()
        self.ended(finished.terminationStatus == 0)
      }
    }
    do { try process.run() } catch {
      watch.cancel()
      watch.resume()
      throw Refusal("coding_client_unavailable")
    }
    screen = CodeScreen(columns: screen.columns, rows: screen.rows)
    child = process
    target = destination
    fd = master
    reader = watch
    watch.resume()
    needsDisplay = true
  }

  /// Detach only the desktop CLI. The run and model are owned by the runtime.
  func detach() {
    let process = child
    releaseTerminal()
    if let process, process.isRunning { process.terminate() }
    screen = CodeScreen(columns: screen.columns, rows: screen.rows)
    target = nil
    needsDisplay = true
  }

  private func releaseTerminal() {
    generation &+= 1
    drain?.cancel()
    drain = nil
    pendingInput.removeAll()
    reader?.cancel()
    reader = nil
    fd = -1
    child = nil
    needsDisplay = true
  }

  private func readBytes() {
    guard fd != -1 else { return }
    var data = Data(count: 32_768)
    let count = data.withUnsafeMutableBytes { Darwin.read(fd, $0.baseAddress, $0.count) }
    if count > 0 {
      data.count = count
      screen.consume(data)
      needsDisplay = true
    } else if count == 0 || (errno != EAGAIN && errno != EINTR) {
      reader?.cancel()
      reader = nil
      fd = -1
    }
  }

  private func writeBytes(_ value: String) {
    guard fd >= 0, running, !value.isEmpty, value.utf8.count + pendingInput.count <= 65_536 else {
      NSSound.beep()
      return
    }
    pendingInput.append(contentsOf: value.utf8)
    if drain == nil { flush() }
  }

  private func flush() {
    guard fd >= 0, !pendingInput.isEmpty else { return }
    let sent = pendingInput.withUnsafeBytes { Darwin.write(fd, $0.baseAddress, $0.count) }
    if sent > 0 {
      pendingInput.removeFirst(sent)
    } else if sent < 0 && errno != EAGAIN && errno != EINTR {
      pendingInput.removeAll()
      NSSound.beep()
      return
    }
    guard !pendingInput.isEmpty else { return }
    let epoch = generation
    let work = DispatchWorkItem { [weak self] in
      guard let self, self.generation == epoch else { return }
      self.drain = nil
      self.flush()
    }
    drain = work
    DispatchQueue.main.asyncAfter(deadline: .now() + .milliseconds(20), execute: work)
  }

  override func setFrameSize(_ newSize: NSSize) {
    super.setFrameSize(newSize)
    updateGrid()
  }

  private func updateGrid() {
    guard bounds.width > 50, bounds.height > 50 else { return }
    let w = min(360, max(2, Int((bounds.width - 2 * inset) / max(1, advance))))
    let h = min(160, max(2, Int((bounds.height - 2 * inset) / lineHeight)))
    guard screen.columns != w || screen.rows != h else { return }
    screen.resize(columns: w, rows: h)
    needsDisplay = true
    guard fd >= 0, let child, child.isRunning else { return }
    var size = dimensions
    if ioctl(fd, TIOCSWINSZ, &size) == 0 { kill(child.processIdentifier, SIGWINCH) }
  }

  override func mouseDown(with event: NSEvent) { window?.makeFirstResponder(self) }

  override func scrollWheel(with event: NSEvent) {
    if abs(event.scrollingDeltaY) > 0.5 { writeBytes(event.scrollingDeltaY > 0 ? "\u{1b}[5~" : "\u{1b}[6~") }
  }

  override func keyDown(with event: NSEvent) {
    guard !event.modifierFlags.contains(.command) else { super.keyDown(with: event); return }
    let esc = "\u{1b}"
    let shift = event.modifierFlags.contains(.shift)
    let prefix = esc + (shift ? "[1;2" : screen.applicationKeys ? "O" : "[")
    switch event.keyCode {
    case 36, 76: writeBytes(shift ? "\n" : "\r")
    case 48: writeBytes(shift ? esc + "[Z" : "\t")
    case 51: writeBytes("\u{7f}")
    case 53: writeBytes(esc)
    case 115: writeBytes(prefix + "H")
    case 116: writeBytes(esc + "[5~")
    case 117: writeBytes(esc + "[3~")
    case 119: writeBytes(prefix + "F")
    case 121: writeBytes(esc + "[6~")
    case 123: writeBytes(prefix + "D")
    case 124: writeBytes(prefix + "C")
    case 125: writeBytes(prefix + "B")
    case 126: writeBytes(prefix + "A")
    case 120: writeBytes(esc + "OQ")
    case 99: writeBytes(esc + "OR")
    case 97: writeBytes(esc + "[17~")
    default:
      if let chars = event.characters, !chars.isEmpty { writeBytes(chars) }
    }
  }

  @objc func paste(_ sender: Any?) {
    guard let text = NSPasteboard.general.string(forType: .string), !text.isEmpty,
      text.utf8.count <= 32_768,
      !text.unicodeScalars.contains(where: {
        CharacterSet.controlCharacters.contains($0) && !(screen.bracketedPaste && ["\t", "\n"].contains($0))
      })
    else { NSSound.beep(); return }
    writeBytes(screen.bracketedPaste ? "\u{1b}[200~" + text + "\u{1b}[201~" : text)
  }

  private func color(_ value: Int?, fallback: NSColor) -> NSColor {
    guard let value else { return fallback }
    if value >= 0x1000000 { return Ink.color(value & 0xffffff) }
    if value < 16 { return Ink.color(Self.colors[value]) }
    if value >= 232 { return NSColor(white: CGFloat(8 + 10 * (value - 232)) / 255, alpha: 1) }
    let v = value - 16
    func component(_ k: Int) -> CGFloat { k == 0 ? 0 : CGFloat(55 + 40 * k) / 255 }
    return NSColor(srgbRed: component(v / 36), green: component(v / 6 % 6), blue: component(v % 6), alpha: 1)
  }

  override func draw(_ dirtyRect: NSRect) {
    Self.background.setFill()
    dirtyRect.intersection(bounds).fill()
    for row in 0..<screen.rows {
      let y = inset + CGFloat(row) * lineHeight
      if y + lineHeight < dirtyRect.minY || y > dirtyRect.maxY { continue }
      var col = 0
      while col < screen.columns {
        let start = col
        let first = row * screen.columns + col
        let style = screen.cells[first].style
        repeat { col += 1 } while col < screen.columns && screen.cells[row * screen.columns + col].style == style
        let x = inset + CGFloat(start) * advance
        var ink = color(style.ink, fallback: Ink.paper)
        var bg = color(style.paper, fallback: Self.background)
        if style.inverse { swap(&ink, &bg) }
        if style.paper != nil || style.inverse {
          bg.setFill()
          NSRect(x: x, y: y, width: CGFloat(col - start) * advance, height: lineHeight).fill()
        }
        let run = screen.cells[first..<(row * screen.columns + col)].map(\.text).joined()
        if run.allSatisfy(\.isWhitespace) { continue }
        var attributes: [NSAttributedString.Key: Any] = [
          .font: style.bold ? bold : regular, .foregroundColor: style.dim ? ink.withAlphaComponent(0.71) : ink,
          .ligature: 0,
        ]
        if style.underline { attributes[.underlineStyle] = NSUnderlineStyle.single.rawValue }
        (run as NSString).draw(at: NSPoint(x: x, y: y + 1), withAttributes: attributes)
      }
    }
    if screen.cursor, window?.firstResponder === self, running {
      Ink.mint.setFill()
      NSRect(x: inset + CGFloat(screen.x) * advance, y: inset + CGFloat(screen.y) * lineHeight,
             width: 2, height: lineHeight - 1).fill()
    }
  }
}
