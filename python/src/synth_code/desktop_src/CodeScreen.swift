import Darwin
import Foundation

/// Bounded cell buffer for the installed Synth Code curses view. Nothing emitted by a
/// terminal can become a link, a clipboard operation, a command or a window title.
struct CodeScreen {
  struct Style: Equatable {
    var ink: Int?
    var paper: Int?
    var bold = false
    var dim = false
    var inverse = false
    var underline = false
  }

  struct Cell: Equatable {
    var text = " "
    var style = Style()
  }

  private enum State {
    case text, escape, charset, control, string, endString, overflow
  }

  private(set) var columns = 0
  private(set) var rows = 0
  private(set) var cells: [Cell] = []
  private(set) var x = 0
  private(set) var y = 0
  private(set) var cursor = true
  private(set) var applicationKeys = false
  private(set) var bracketedPaste = false
  private var state = State.text
  private var saved = (0, 0)
  private var top = 0
  private var bottom = 0
  private var pendingWrap = false
  private var style = Style()
  private var sequence: [UInt8] = []
  private var stringLength = 0
  private static let maxStringLength = 4096
  private var utf8: [UInt8] = []
  private var expected = 0
  private var last = " "

  init(columns: Int, rows: Int) {
    resize(columns: columns, rows: rows)
  }

  mutating func resize(columns: Int, rows: Int) {
    let w = min(360, max(2, columns)), h = min(160, max(2, rows))
    guard w != self.columns || h != self.rows else { return }
    var resized = Array(repeating: Cell(), count: w * h)
    let overlap = min(self.columns, w)
    for row in 0..<min(self.rows, h) {
      let from = row * self.columns, to = row * w
      resized.replaceSubrange(to..<(to + overlap), with: cells[from..<(from + overlap)])
    }
    self.columns = w
    self.rows = h
    cells = resized
    top = 0
    bottom = h - 1
    move(x, y)
  }

  private mutating func move(_ column: Int, _ row: Int) {
    x = min(columns - 1, max(0, column))
    y = min(rows - 1, max(0, row))
    pendingWrap = false
  }

  private var space: Cell { Cell(text: " ", style: style) }

  private mutating func clear(_ start: Int, _ end: Int) {
    guard start >= 0, end <= cells.count, start < end else { return }
    let blank = space
    for i in start..<end { cells[i] = blank }
  }

  private mutating func shift(_ start: Int, _ end: Int, by delta: Int) {
    guard start >= 0, end <= cells.count, start < end else { return }
    let distance = min(abs(delta), end - start)
    if delta > 0 {
      for i in (start..<(end - distance)).reversed() { cells[i + distance] = cells[i] }
      clear(start, start + distance)
    } else {
      for i in (start + distance)..<end { cells[i - distance] = cells[i] }
      clear(end - distance, end)
    }
  }

  private mutating func nextLine() {
    if y == bottom {
      shift(top * columns, (bottom + 1) * columns, by: -columns)
    } else {
      y = min(y + 1, rows - 1)
    }
    pendingWrap = false
  }

  private mutating func put(_ char: String) {
    guard let scalar = char.unicodeScalars.first else { return }
    let raw = wcwidth(wchar_t(scalar.value))
    let width = raw < 0 ? 1 : min(2, Int(raw))
    if width == 0 {
      var offset = y * columns + (pendingWrap ? x : x - 1)
      if offset >= y * columns && cells[offset].text.isEmpty { offset -= 1 }
      if offset >= y * columns && cells[offset].text.utf8.count < 32 { cells[offset].text += char }
      return
    }
    if pendingWrap || x + width > columns {
      x = 0
      nextLine()
    }
    let offset = y * columns + x
    if x > 0 && cells[offset].text.isEmpty { cells[offset - 1] = space }
    cells[offset] = Cell(text: char, style: style)
    if width == 2 { cells[offset + 1] = Cell(text: "", style: style) }
    last = char
    pendingWrap = x + width == columns
    x = min(columns - 1, x + width)
  }

  mutating func consume(_ data: Data) {
    // A GUI process can start in the C locale even when its child uses UTF-8.
    let locale = newlocale(LC_CTYPE_MASK, "en_US.UTF-8", nil)
    let prior = uselocale(locale)
    defer {
      uselocale(prior)
      if let locale { freelocale(locale) }
    }
    for byte in data {
      switch state {
      case .text:
        if expected != 0 {
          if byte & 0xc0 == 0x80 {
            utf8.append(byte)
            if utf8.count == expected {
              put(String(decoding: utf8, as: UTF8.self))
              utf8.removeAll(keepingCapacity: true)
              expected = 0
            }
            continue
          }
          expected = 0
          utf8.removeAll(keepingCapacity: true)
          put("�")
        }
        switch byte {
        case 8: move(x - 1, y)
        case 9: move((x / 8 + 1) * 8, y)
        case 10...12: nextLine()
        case 13: move(0, y)
        case 27: state = .escape
        case 32...126: put(String(Unicode.Scalar(byte)))
        case 194...244:
          expected = byte < 224 ? 2 : byte < 240 ? 3 : 4
          utf8.append(byte)
        default: break
        }
      case .escape:
        state = .text
        switch byte {
        case 91: sequence.removeAll(keepingCapacity: true); state = .control
        case 80, 88, 93...95: stringLength = 0; state = .string
        case 35, 37, 40...47: state = .charset
        case 55: saved = (x, y)
        case 56: move(saved.0, saved.1)
        case 68: nextLine()
        case 69: move(0, y); nextLine()
        case 77:
          if y == top { shift(top * columns, (bottom + 1) * columns, by: columns) }
          else { move(x, y - 1) }
        case 99: self = CodeScreen(columns: columns, rows: rows)
        default: break
        }
      case .control:
        if (64...126).contains(byte) {
          state = .text
          control(byte)
        } else if sequence.count < 96 {
          sequence.append(byte)
        } else { state = .overflow }
      case .overflow: if (64...126).contains(byte) { state = .text }
      case .charset: state = .text
      case .string:
        if byte == 7 || byte == 24 || byte == 26 {
          state = .text
          stringLength = 0
        } else if byte == 27 {
          state = .endString
        } else {
          stringLength += 1
          if stringLength >= Self.maxStringLength {
            state = .text
            stringLength = 0
          }
        }
      case .endString:
        if byte == 92 {
          state = .text
          stringLength = 0
        } else if byte == 27 {
          stringLength += 1
          if stringLength >= Self.maxStringLength {
            state = .text
            stringLength = 0
          }
        } else if byte == 7 || byte == 24 || byte == 26 {
          state = .text
          stringLength = 0
        } else {
          stringLength += 2
          if stringLength >= Self.maxStringLength {
            state = .text
            stringLength = 0
          } else {
            state = .string
          }
        }
      }
    }
  }

  private mutating func control(_ final: UInt8) {
    let privateMode = sequence.first == 63
    let fields = sequence.dropFirst(privateMode ? 1 : 0).split(separator: 59, omittingEmptySubsequences: false)
    let args = fields.map { min(32_767, max(0, Int(String(decoding: $0, as: UTF8.self)) ?? 0)) }
    let n = args.first ?? 0
    let count = max(1, n)
    let column = args.count > 1 ? args[1] : 0
    let rowStart = y * columns
    let i = rowStart + x
    let end = rowStart + columns
    if privateMode {
      guard final == 104 || final == 108 else { return }
      let enabled = final == 104
      for arg in args {
        switch arg {
        case 1: applicationKeys = enabled
        case 25: cursor = enabled
        case 2004: bracketedPaste = enabled
        case 1049: if enabled { clear(0, cells.count); move(0, 0) }
        default: break
        }
      }
      return
    }
    switch final {
    case 64: shift(i, end, by: count)
    case 65: move(x, y - count)
    case 66, 101: move(x, y + count)
    case 67, 97: move(x + count, y)
    case 68: move(x - count, y)
    case 69: move(0, y + count)
    case 70: move(0, y - count)
    case 71, 96: move(count - 1, y)
    case 72, 102: move(column - 1, count - 1)
    case 74:
      if n == 0 { clear(i, cells.count) }
      if n == 1 { clear(0, i + 1) }
      if n == 2 { clear(0, cells.count) }
    case 75:
      if n == 0 { clear(i, end) }
      if n == 1 { clear(rowStart, i + 1) }
      if n == 2 { clear(rowStart, end) }
    case 76, 77:
      if (top...bottom).contains(y) {
        shift(rowStart, (bottom + 1) * columns, by: (final == 76 ? count : -count) * columns)
      }
    case 80: shift(i, end, by: -count)
    case 83, 84:
      shift(top * columns, (bottom + 1) * columns, by: (final == 84 ? count : -count) * columns)
    case 88: clear(i, min(end, i + count))
    case 98: for _ in 0..<min(columns, count) { put(last) }
    case 100: move(x, count - 1)
    case 109: applyStyle(args.isEmpty ? [0] : args)
    case 114:
      let lo = count - 1, hi = column == 0 ? rows - 1 : column - 1
      if lo < hi && hi < rows { top = lo; bottom = hi; move(0, 0) }
    case 115: saved = (x, y)
    case 117: move(saved.0, saved.1)
    default: break
    }
  }

  private mutating func applyStyle(_ args: [Int]) {
    var i = 0
    while i < args.count {
      let code = args[i]
      switch code {
      case 0: style = Style()
      case 1: style.bold = true
      case 2: style.dim = true
      case 4: style.underline = true
      case 7: style.inverse = true
      case 22: style.bold = false; style.dim = false
      case 24: style.underline = false
      case 27: style.inverse = false
      case 30...37: style.ink = code - 30
      case 39: style.ink = nil
      case 40...47: style.paper = code - 40
      case 49: style.paper = nil
      case 90...97: style.ink = code - 82
      case 100...107: style.paper = code - 92
      case 38, 48:
        if i + 2 < args.count && args[i + 1] == 5 {
          let index = min(args[i + 2], 255)
          if code == 38 { style.ink = index } else { style.paper = index }
          i += 2
        } else if i + 4 < args.count && args[i + 1] == 2 {
          let rgb = args[(i + 2)...(i + 4)].reduce(1) { $0 * 256 + min($1, 255) }
          if code == 38 { style.ink = rgb } else { style.paper = rgb }
          i += 4
        }
      default: break
      }
      i += 1
    }
  }

  func line(_ row: Int) -> String {
    let offset = row * columns
    return cells[offset..<(offset + columns)].map(\.text).joined()
  }
}
