// The words of an open line with their writers, while it changes. The store has the same rule for what it saves
// (python/synth_code/notebook_authorship_diff.py).
import Foundation

/// A text whose every stretch has its writer, and where it came from.
struct NotebookWords: Equatable {
  struct Piece: Equatable {
    var length: Int
    var by: NotebookWriter
    var reference: String?
    /// Nil for what a person typed.
    var from: NotebookOrigin?
    /// Where it stands in the saved line, whose writers the store knows. Nil for what was typed or copied since.
    var saved: Int?

    /// The store is told of it as typed, and not as copied.
    var isTyped: Bool { saved == nil && from == nil }

    func part(_ at: Int, _ units: Int) -> Piece {
      var part = self
      (part.length, part.from, part.saved) = (units, from?.part(at, units), saved.map { $0 + at })
      return part
    }

    /// This piece with NEXT, which stands after it, when both are of one stretch.
    func joined(with next: Piece) -> Piece? {
      guard by == next.by, reference == next.reference, saved.map({ $0 + length }) == next.saved else { return nil }
      var whole = self
      whole.length += next.length
      switch (from, next.from) {
      case (nil, nil): return whole
      case (let from?, let more?) where from.goesOn(with: more):
        whole.from?.length = from.length.map { $0 + next.length }
        return whole
      default: return nil
      }
    }
  }

  /// `notebook_authorship_max_copies` of limits.toml.
  static let maxCopies = 4096
  private(set) var text: String
  private(set) var pieces: [Piece] = []

  /// TEXT that a person typed.
  init(typed text: String) {
    self.text = text
    add(Piece(length: text.utf16.count, by: .human))
  }

  /// All of TEXT from one place.
  init(_ text: String, by: NotebookWriter, from: NotebookOrigin) {
    self.text = text
    add(Piece(length: text.utf16.count, by: by, from: from))
  }

  /// A line as the store has it. PLACE is the line in its revision.
  init(saved text: String, _ authors: NotebookAuthors, place: NotebookOrigin?) {
    self.text = text
    var at = 0
    for run in authors.runs {
      let from = place.map { $0.part(at, run.length) }
      add(Piece(length: run.length, by: run.by, reference: run.reference, from: from, saved: at))
      at += run.length
    }
  }

  private init(_ text: String, _ pieces: [Piece]) { (self.text, self.pieces) = (text, pieces) }

  private mutating func add(_ piece: Piece) { if piece.length > 0 { pieces.append(piece) } }

  var authors: NotebookAuthors {
    NotebookAuthors(pieces.map { NotebookAuthorRun(length: $0.length, by: $0.by, reference: $0.reference) })
  }

  /// Only a person's words, wherever they were before.
  var isPlain: Bool { pieces.allSatisfy { $0.by == .human } }

  /// A piece, and where it starts. Ranges that follow each other are read from where the last one ended.
  private struct Place { var piece = 0, start = 0 }

  func part(_ range: NSRange) -> NotebookWords {
    var place = Place()
    return part(range, of: text as NSString, from: &place)
  }

  private func part(_ range: NSRange, of source: NSString, from place: inout Place) -> NotebookWords {
    var found: [Piece] = []
    while place.piece < pieces.count, place.start < range.upperBound {
      let piece = pieces[place.piece]
      let common = NSIntersectionRange(NSRange(location: place.start, length: piece.length), range)
      if common.length > 0 { found.append(piece.part(common.location - place.start, common.length)) }
      guard place.start + piece.length <= range.upperBound else { break }
      place = Place(piece: place.piece + 1, start: place.start + piece.length)
    }
    return NotebookWords(source.substring(with: range), found)
  }

  mutating func append(_ words: NotebookWords) {
    text += words.text
    pieces += words.pieces
  }

  /// The words are no longer where their line was saved, so the store has to be told.
  func taken() -> NotebookWords {
    NotebookWords(text, pieces.map { piece in
      var piece = piece
      if piece.by != .human, piece.from == nil { piece.from = .elsewhere }
      piece.saved = nil
      return piece
    })
  }

  /// What the store has to be told of the text. More than it takes at once is not recorded, and never a person's.
  var copies: [NotebookCopy] {
    var at = 0, found: [NotebookCopy] = []
    for piece in pieces {
      if let from = piece.from, piece.saved == nil {
        if let last = found.last, last.start + last.length == at, last.from.goesOn(with: from) {
          found[found.count - 1].length += piece.length
          found[found.count - 1].from.length = last.from.length.map { $0 + piece.length }
        } else { found.append(NotebookCopy(start: at, length: piece.length, from: from)) }
      }
      at += piece.length
    }
    guard found.count > Self.maxCopies else { return found }
    let rest = found[(Self.maxCopies - 1)...], start = rest.first!.start, last = rest.last!
    return found.prefix(Self.maxCopies - 1)
      + [NotebookCopy(start: start, length: last.start + last.length - start, from: .elsewhere)]
  }

  /// What is left of the saved line LINE stands in it in one way only: the first and the last place of each unit are the same.
  func isFound(in line: NotebookWords) -> Bool {
    var left: [UInt16] = [], at = 0
    let source = Array(text.utf16), was = Array(line.text.utf16)
    for piece in pieces {
      if piece.saved != nil { left += source[at..<(at + piece.length)] }
      at += piece.length
    }
    guard left.count < was.count else { return left == was }
    var first: [Int] = [], place = 0
    for unit in left {
      while place < was.count, was[place] != unit { place += 1 }
      guard place < was.count else { return false }
      first.append(place)
      place += 1
    }
    place = was.count - 1
    for index in left.indices.reversed() {
      while place >= 0, was[place] != left[index] { place -= 1 }
      guard place == first[index] else { return false }
      place -= 1
    }
    return true
  }

  /// What a person typed since the line was saved, each as its start and its length.
  var typed: [[Int]] {
    var at = 0, found: [[Int]] = []
    for piece in pieces {
      if piece.isTyped {
        if let last = found.last, last[0] + last[1] == at { found[found.count - 1][1] += piece.length } else {
          found.append([at, piece.length])
        }
      }
      at += piece.length
    }
    return found
  }

  /// The origins are not believed. The words stay, and are not recorded.
  mutating func disown() {
    pieces = pieces.map {
      $0.from == nil || $0.saved != nil ? $0 : Piece(length: $0.length, by: .notRecorded, from: .elsewhere)
    }
  }

  // MARK: Changes

  /// Puts WORDS where RANGE is, as a key and a paste do. Every other sign keeps the writer it had.
  mutating func replace(_ range: NSRange, with words: NotebookWords) {
    let source = text as NSString
    let after = NSRange(location: range.upperBound, length: source.length - range.upperBound)
    pieces = Self.joined(part(NSRange(location: 0, length: range.location)).pieces + words.pieces + part(after).pieces)
    text = source.replacingCharacters(in: range, with: words.text)
    let isTyped = !words.pieces.isEmpty && words.pieces.allSatisfy(\.isTyped)
    // The later seam first. A sign over both is one sign after the first of them.
    for seam in Set([range.location, range.location + words.text.utf16.count]).sorted(by: >) { close(at: seam, isTyped: isTyped) }
  }

  /// A sign that is made of parts, such as a letter and its accent, has one writer. AT is a place where two parts met.
  private mutating func close(at seam: Int, isTyped: Bool) {
    let source = text as NSString
    guard seam > 0, seam < source.length else { return }
    let sign = source.rangeOfComposedCharacterSequence(at: seam)
    guard sign.location < seam, let first = part(sign).pieces.first,
      !part(sign).pieces.allSatisfy({ $0.by == first.by && $0.reference == first.reference }) else { return }
    let whole = isTyped ? Piece(length: sign.length, by: .human) : Piece(length: sign.length, by: .notRecorded, from: .elsewhere)
    let after = NSRange(location: sign.upperBound, length: source.length - sign.upperBound)
    pieces = Self.joined(part(NSRange(location: 0, length: sign.location)).pieces + [whole] + part(after).pieces)
  }

  private static func joined(_ pieces: [Piece]) -> [Piece] {
    pieces.reduce(into: []) { found, piece in
      if let whole = found.last?.joined(with: piece) { found[found.count - 1] = whole } else { found.append(piece) }
    }
  }

  /// Who the new words of a change are of.
  enum Change {
    /// A command of the app that the person gave, or a correction by the system.
    case command
    /// Nobody saw how the text changed.
    case unseen

    var writer: NotebookWriter { self == .command ? .human : .notRecorded }
  }

  /// RANGE has WORDS now, which can hold what was there before: a sign at both ends and a word between them keep their writer.
  mutating func rewrite(_ words: String, in range: NSRange, by change: Change) {
    let old = part(range), (before, after) = (old.text as NSString, words as NSString)
    let (was, now) = (Array(old.text.utf16), Array(words.utf16))
    var (head, tail) = (0, 0)
    // A sign that stays says little of a change that nobody saw. There the words are compared, and nothing smaller.
    let most = change == .unseen ? 0 : min(was.count, now.count)
    while head < most, was[head] == now[head] { head += 1 }
    while !Self.isEnd(head, of: before) || !Self.isEnd(head, of: after) { head -= 1 }
    while tail < most - head, was[was.count - 1 - tail] == now[now.count - 1 - tail] { tail += 1 }
    while !Self.isEnd(was.count - tail, of: before) || !Self.isEnd(now.count - tail, of: after) { tail -= 1 }

    var whole = old.part(NSRange(location: 0, length: head)), at = head
    let end = now.count - tail
    func add(to stop: Int, by writer: NotebookWriter) {
      guard stop > at else { return }
      let text = after.substring(with: NSRange(location: at, length: stop - at))
      whole.append(writer == .human ? NotebookWords(typed: text) : NotebookWords(text, by: writer, from: .elsewhere))
    }
    let left = NotebookWordToken.read(before.substring(with: NSRange(location: head, length: was.count - tail - head)))
    let made = NotebookWordToken.read(after.substring(with: NSRange(location: head, length: end - head)))
    if let kept = NotebookWordToken.kept(left, made) {
      for (old, new) in kept {
        add(to: head + new.start, by: change.writer)
        whole.append(self.part(NSRange(location: range.location + head + old.start, length: old.end - old.start)))
        at = head + new.end
      }
      add(to: end, by: change.writer)
    } else {
      add(to: end, by: .notRecorded)
    }
    whole.append(old.part(NSRange(location: was.count - tail, length: tail)))
    replace(range, with: whole)
  }

  /// No sign of TEXT goes on over AT.
  private static func isEnd(_ at: Int, of text: NSString) -> Bool {
    at == 0 || at == text.length || text.rangeOfComposedCharacterSequence(at: at).location == at
  }

  /// The text is NEW now, and nobody saw how it came.
  mutating func change(to new: String) {
    if text != new { rewrite(new, in: NSRange(location: 0, length: text.utf16.count), by: .unseen) }
  }

  /// The words of this text in RAW, whose lines may have lost their indent, or have the signs of a list before them.
  func found(in raw: String) -> NotebookWords {
    var whole = NotebookWords(typed: ""), at = 0, place = Place()
    let source = text as NSString
    for (number, line) in raw.components(separatedBy: "\n").enumerated() {
      let bare = line.drop { $0 == "\t" || $0 == " " }
      let spaces = String(line.prefix(line.count - bare.count))
      let signs = bare.hasPrefix("- ") ? "- " : ""
      let rest = NSRange(location: at, length: source.length - at)
      let starts = [spaces, spaces + signs].reduce(into: [String]()) { if !$0.contains($1) { $0.append($1) } }
      let found = starts.lazy.map { start -> (start: String, words: String, place: NSRange) in
        let words = String(line.dropFirst(start.count))
        return (start, words, words.isEmpty ? NSRange(location: at, length: 0) : Self.next(words, in: source, rest))
      }.first { $0.place.location != NSNotFound }
      whole.append(NotebookWords(typed: (number > 0 ? "\n" : "") + (found?.start ?? spaces)))
      if let found {
        whole.append(part(found.place, of: source, from: &place))
        at = found.place.upperBound
      } else {
        whole.append(NotebookWords(String(bare), by: .notRecorded, from: .elsewhere))
      }
    }
    return whole
  }

  private static func next(_ words: String, in source: NSString, _ rest: NSRange) -> NSRange {
    source.range(of: words, options: .literal, range: rest)
  }
}

extension NotebookWords {
  /// Counts as standing in the store, though not where.
  func saved() -> NotebookWords {
    var at = 0
    return NotebookWords(text, pieces.map { piece in
      var piece = piece
      (piece.saved, piece.from) = (at, nil)
      at += piece.length
      return piece
    })
  }
}

/// The open line as a draft keeps it. The saved line under a draft can change, so each part has its writer and its origin.
struct NotebookDraftWords: Codable, Equatable {
  struct Part: Codable, Equatable {
    var length: Int
    var saved: Int?
    var by: NotebookWriter
    var reference: String?
    var from: NotebookOrigin?
  }
  /// Names the text it is about, which stands beside it in the draft.
  let digest: String
  let parts: [Part]
}

extension NotebookWords {
  var draft: NotebookDraftWords {
    NotebookDraftWords(digest: NotebookOrigin.name(text), parts: pieces.map {
      .init(length: $0.length, saved: $0.saved, by: $0.by, reference: $0.reference, from: $0.from)
    })
  }

  /// The writers of TEXT by DRAFT, over the saved line LINE. Nil when DRAFT is not about them.
  init?(_ text: String, _ draft: NotebookDraftWords, over line: NotebookWords) {
    let source = text as NSString
    guard draft.digest == NotebookOrigin.name(text), draft.parts.allSatisfy({ $0.length > 0 && $0.length <= source.length }),
      draft.parts.reduce(0, { $0 + $1.length }) == source.length else { return nil }
    var found = NotebookWords(typed: "")
    for part in draft.parts {
      guard part.saved != nil || part.by == .human || part.from != nil else { return nil }
      let words = source.substring(with: NSRange(location: found.text.utf16.count, length: part.length))
      let one = NotebookWords(words, [
        Piece(length: part.length, by: part.by, reference: part.reference, from: part.from, saved: part.saved)
      ])
      // It counts as saved only while the saved line has it there, of the same writer.
      if let saved = part.saved, saved >= 0, part.length <= line.text.utf16.count - saved {
        let there = line.part(NSRange(location: saved, length: part.length))
        if there.text == words, there.authors == one.authors { found.append(there); continue }
      }
      found.append(one.taken())
    }
    self = found
  }
}

/// A word or a sign of a text, in UTF-16 units. Marks and joiners belong to the sign before them.
struct NotebookWordToken {
  let start: Int
  private(set) var end: Int
  private var units: [UInt16]
  /// Spaces and punctuation go with the words beside them.
  let isWord: Bool

  /// Steps that a comparison may take. A text that needs more is not recorded.
  private static let maxWork = 1_000_000

  /// Scripts without spaces count by sign.
  private static func isSign(_ first: Unicode.Scalar) -> Bool {
    switch first.value {
    case 0x0E00...0x0E7F, 0x3040...0x30FF, 0x3400...0x9FFF, 0xF900...0xFAFF, 0x20000...0x3FFFF: true
    default: false
    }
  }

  static func read(_ text: String) -> [NotebookWordToken] {
    var found: [NotebookWordToken] = [], at = 0, joins = false
    for sign in text {
      let units = Array(sign.utf16), first = sign.unicodeScalars.first!
      let isLetter = first == "_" || CharacterSet.alphanumerics.contains(first)
      if isLetter, joins, !isSign(first) {
        found[found.count - 1].end += units.count
        found[found.count - 1].units += units
      } else {
        let kind = first.properties.generalCategory
        let isFiller = switch kind {
        case .connectorPunctuation, .dashPunctuation, .openPunctuation, .closePunctuation, .initialPunctuation,
          .finalPunctuation, .otherPunctuation, .spaceSeparator, .lineSeparator, .paragraphSeparator, .control, .format:
          true
        default: false
        }
        found.append(
          NotebookWordToken(start: at, end: at + units.count, units: units, isWord: isLetter || !isFiller))
      }
      joins = isLetter && !isSign(first)
      at += units.count
    }
    return found
  }

  private func isSame(_ other: NotebookWordToken) -> Bool { units == other.units }

  /// The tokens of OLD that NEW still has, in order. Spaces and punctuation between two changed words are not among
  /// them. Nil when it costs too much to tell.
  static func kept(_ old: [NotebookWordToken], _ new: [NotebookWordToken]) -> [(NotebookWordToken, NotebookWordToken)]? {
    let was = old.indices.filter { old[$0].isWord }, now = new.indices.filter { new[$0].isWord }
    var head = 0, tail = 0
    let most = min(was.count, now.count)
    while head < most, old[was[head]].isSame(new[now[head]]) { head += 1 }
    while tail < most - head, old[was[was.count - 1 - tail]].isSame(new[now[now.count - 1 - tail]]) { tail += 1 }
    var pairs = (0..<head).map { (was[$0], now[$0]) }
    let a = was[head..<(was.count - tail)], b = now[head..<(now.count - tail)]
    if !a.isEmpty, !b.isEmpty {
      guard a.count * b.count <= maxWork else { return nil }
      // The longest row of equal words.
      let (rows, columns) = (Array(a), Array(b))
      var best = [[Int32]](repeating: [Int32](repeating: 0, count: columns.count + 1), count: rows.count + 1)
      for i in rows.indices.reversed() {
        for j in columns.indices.reversed() {
          best[i][j] = old[rows[i]].isSame(new[columns[j]]) ? best[i + 1][j + 1] + 1 : max(best[i + 1][j], best[i][j + 1])
        }
      }
      var i = 0, j = 0
      while i < rows.count, j < columns.count {
        if old[rows[i]].isSame(new[columns[j]]) {
          pairs.append((rows[i], columns[j]))
          (i, j) = (i + 1, j + 1)
        } else if best[i + 1][j] >= best[i][j + 1] { i += 1 } else { j += 1 }
      }
    }
    pairs += (0..<tail).reversed().map { (was[was.count - 1 - $0], now[now.count - 1 - $0]) }

    var found: [(Int, Int)] = [], at = -1, to = -1
    for (x, y) in pairs + [(old.count, new.count)] {
      let room = min(x - at, y - to) - 1
      var before = 0, after = 0
      while before < room, old[at + 1 + before].isFiller(new[to + 1 + before]) {
        found.append((at + 1 + before, to + 1 + before))
        before += 1
      }
      while after < room - before, old[x - 1 - after].isFiller(new[y - 1 - after]) { after += 1 }
      found += (0..<after).reversed().map { (x - 1 - $0, y - 1 - $0) }
      if x < old.count { found.append((x, y)) }
      (at, to) = (x, y)
    }
    return found.map { (old[$0], new[$1]) }
  }

  private func isFiller(_ other: NotebookWordToken) -> Bool { !isWord && !other.isWord && isSame(other) }
}
