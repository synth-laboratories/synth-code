import AppKit
import WebKit

/// One typeset formula: a part of a PDF page, drawn in the colour of the text around it.
struct FormulaPicture {
  fileprivate let page: CGPDFPage
  /// In the page, from its top left corner.
  fileprivate let box: CGRect
  fileprivate let descent: CGFloat

  var size: CGSize { box.size }

  /// A fresh drawing for each appearance: INK follows light and dark.
  @MainActor
  func image(ink: NSColor, scale: CGFloat) -> NSImage {
    let size = CGSize(width: box.width * scale, height: box.height * scale)
    let image = NSImage(size: size, flipped: false) { [page, box] frame in
      guard let context = NSGraphicsContext.current?.cgContext else { return false }
      let height = page.getBoxRect(.mediaBox).height
      context.saveGState()
      context.clip(to: frame)
      context.beginTransparencyLayer(in: frame, auxiliaryInfo: nil)
      context.saveGState()
      context.translateBy(x: frame.minX, y: frame.minY)
      context.scaleBy(x: frame.width / box.width, y: frame.height / box.height)
      context.translateBy(x: -box.minX, y: box.maxY - height)
      context.drawPDFPage(page)
      context.restoreGState()
      context.setBlendMode(.sourceIn)
      context.setFillColor(ink.cgColor)
      context.fill(frame)
      context.endTransparencyLayer()
      context.restoreGState()
      return true
    }
    image.cacheMode = .never
    return image
  }
}

/// Typesets formulas as the notebook does, in one page for the whole app that is never on screen.
/// The page runs no script of its own, loads nothing, and holds only MathML that KaTeX wrote.
@MainActor
final class FormulaPictures: NSObject, WKNavigationDelegate {
  /// Which view waits. A second wait of the same view replaces the first.
  enum Waiter: Hashable { case conversation, side, manager, card, notebook }

  static let shared = FormulaPictures()

  /// The type size of the pictures; the notebook's factors (`studio.css`, `.math`) are in the style below.
  static let typeSize: CGFloat = 14
  private static let batch = 48
  private static let kept = 2048

  private let answerWait: TimeInterval

  init(answerWait: TimeInterval = 2) { self.answerWait = answerWait }

  private enum Drawing { case drawn(FormulaPicture), failed }
  private var drawings = [Formula: Drawing]()
  private var queue = [Formula]()
  private var drawingNow = [Formula]()
  private var waiters = [Waiter: (formulas: [Formula], act: @MainActor () -> Void)]()
  private var web: WKWebView?
  private var loaded = false
  private var deadline: DispatchWorkItem?

  private static let page = """
    <!doctype html><html><head><meta charset="utf-8">
    <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
    <style>
    html, body { margin:0; background:transparent; color:#000 }
    body { width:max-content; font:14px -apple-system; line-height:1.65 }
    div { width:max-content; padding:4px; white-space:nowrap }
    span { font-size:1.12em }
    math { font-family:"STIX Two Math","STIXGeneral",math; font-size:1.05em }
    i { display:inline-block; width:0; height:0 }
    </style></head><body></body></html>
    """

  /// Each formula's box and baseline. The marker's bottom edge stands on the baseline.
  private static let measure = """
    const lines = items.map(([mathml, display]) => {
      const line = document.createElement("div"), box = document.createElement("span");
      box.innerHTML = mathml;
      const math = box.querySelector("math");
      math.removeAttribute("display");
      if (display) math.setAttribute("displaystyle", "true");
      line.append(box, document.createElement("i"));
      return line;
    });
    document.body.replaceChildren(...lines);
    await document.fonts.ready;
    return lines.map(line => {
      const box = line.querySelector("math").getBoundingClientRect();
      return [box.left + scrollX, box.top + scrollY, box.width, box.height, line.lastChild.getBoundingClientRect().bottom + scrollY];
    });
    """

  func picture(_ formula: Formula) -> FormulaPicture? {
    guard case .drawn(let picture) = drawings[formula] else { return nil }
    return picture
  }

  /// True when every formula is typeset or cannot be. Otherwise the caller keeps what it shows,
  /// and THEN runs once, when the last one has arrived or its time is over.
  func ready(_ formulas: [Formula], for waiter: Waiter, then: @escaping @MainActor () -> Void) -> Bool {
    let missing = formulas.filter { $0.mathML != nil && drawings[$0] == nil }
    guard !missing.isEmpty else {
      waiters[waiter] = nil
      return true
    }
    waiters[waiter] = (missing, then)
    for formula in missing where !queue.contains(formula) && !drawingNow.contains(formula) { queue.append(formula) }
    drawNext()
    return false
  }

  func cancel(_ waiter: Waiter) { waiters[waiter] = nil }

  // MARK: The page

  private func open() -> WKWebView {
    if let web { return web }
    let configuration = WKWebViewConfiguration()
    configuration.websiteDataStore = .nonPersistent()
    configuration.defaultWebpagePreferences.allowsContentJavaScript = false
    let web = WKWebView(frame: NSRect(x: 0, y: 0, width: 1024, height: 1024), configuration: configuration)
    web.navigationDelegate = self
    web.loadHTMLString(Self.page, baseURL: nil)
    self.web = web
    return web
  }

  private func drawNext() {
    guard drawingNow.isEmpty, !queue.isEmpty else { return }
    let web = open()
    startDeadline()
    guard loaded else { return }
    drawingNow = Array(queue.prefix(Self.batch))
    queue.removeFirst(drawingNow.count)
    let batch = drawingNow
    let items = batch.map { [$0.mathML ?? "", $0.display] as [Any] }
    Task { [weak self] in
      let drawn = try? await Self.draw(items, in: web)
      guard let self, self.web === web, self.drawingNow == batch else { return }
      settle(batch, drawn)
    }
  }

  private static func draw(_ items: [[Any]], in web: WKWebView) async throws -> [FormulaPicture?] {
    let answer = try await web.callAsyncJavaScript(measure, arguments: ["items": items], in: nil, contentWorld: .defaultClient)
    guard let rows = answer as? [[Double]], rows.count == items.count, rows.allSatisfy({ $0.count == 5 }) else { return [] }
    let boxes = rows.map { CGRect(x: $0[0], y: $0[1], width: $0[2], height: $0[3]).insetBy(dx: -1, dy: -2) }
    let configuration = WKPDFConfiguration()
    configuration.rect = boxes.reduce(CGRect(x: 0, y: 0, width: 1, height: 1)) { $0.union($1) }
    configuration.allowTransparentBackground = true
    let data = try await web.pdf(configuration: configuration)
    guard let provider = CGDataProvider(data: data as CFData), let document = CGPDFDocument(provider),
          document.numberOfPages == 1, let page = document.page(at: 1) else { return [] }
    return zip(boxes, rows).map { box, row in
      box.width > 2 && box.height > 4 ? FormulaPicture(page: page, box: box, descent: box.maxY - row[4]) : nil
    }
  }

  private func settle(_ batch: [Formula], _ drawn: [FormulaPicture?]?) {
    if drawings.count + batch.count > Self.kept { drawings.removeAll(keepingCapacity: true) }
    for (index, formula) in batch.enumerated() {
      let picture = drawn.flatMap { index < $0.count ? $0[index] : nil }
      drawings[formula] = picture.map(Drawing.drawn) ?? .failed
    }
    drawingNow = []
    deadline?.cancel()
    deadline = nil
    drawNext()
    let done = waiters.filter { $0.value.formulas.allSatisfy { drawings[$0] != nil } }
    for waiter in done.keys { waiters[waiter] = nil }
    for entry in done.values { entry.act() }
  }

  /// A page that does not answer in time is replaced, and what it was given is shown as source.
  private func startDeadline() {
    guard deadline == nil else { return }
    let work = DispatchWorkItem { [weak self] in MainActor.assumeIsolated { self?.giveUp() } }
    deadline = work
    DispatchQueue.main.asyncAfter(deadline: .now() + answerWait, execute: work)
  }

  private func giveUp() {
    let lost = drawingNow + queue
    web?.navigationDelegate = nil
    web = nil
    loaded = false
    queue = []
    settle(lost, nil)
  }

  func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
    guard webView === web else { return }
    loaded = true
    deadline?.cancel()
    deadline = nil
    drawNext()
  }

  func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
    if webView === web { giveUp() }
  }

  func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
               decisionHandler: @escaping @MainActor (WKNavigationActionPolicy) -> Void) {
    decisionHandler(!loaded && action.request.url?.absoluteString == "about:blank" ? .allow : .cancel)
  }
}

/// A formula inside a text. It knows its source, and shrinks a little where the line is narrower.
final class FormulaAttachment: NSTextAttachment {
  static let smallest: CGFloat = 0.8
  let tex: String
  let spoken: String

  @MainActor
  init(_ formula: Formula, picture: FormulaPicture, ink: NSColor, scale: CGFloat) {
    tex = formula.tex
    spoken = formula.spoken
    super.init(data: nil, ofType: nil)
    image = picture.image(ink: ink, scale: scale)
    bounds = CGRect(x: 0, y: -picture.descent * scale, width: picture.size.width * scale, height: picture.size.height * scale)
  }

  required init?(coder: NSCoder) { nil }

  override func attachmentBounds(for textContainer: NSTextContainer?, proposedLineFragment line: CGRect,
                                 glyphPosition position: CGPoint, characterIndex: Int) -> CGRect {
    let room = line.width - 2 * (textContainer?.lineFragmentPadding ?? 0)
    guard room > 0, bounds.width > room else { return bounds }
    let fit = room / bounds.width
    return CGRect(x: 0, y: bounds.minY * fit, width: room, height: bounds.height * fit)
  }
}

extension FormulaText {
  /// STYLED with a picture for each mark, as large as the text it stands in when that is a heading. A
  /// formula without one is shown as its source, and says why on hover.
  @MainActor
  func drawn(_ styled: NSMutableAttributedString, size: CGFloat, ink: NSColor) {
    guard !formulas.isEmpty else { return }
    let source = styled.string
    var marks = [(NSRange, Formula)]()
    for index in source.unicodeScalars.indices {
      guard let formula = formula(source.unicodeScalars[index]) else { continue }
      marks.append((NSRange(index..<source.unicodeScalars.index(after: index), in: source), formula))
    }
    for (range, formula) in marks.reversed() {
      var attributes = styled.attributes(at: range.location, effectiveRange: nil)
      let own = (attributes[.font] as? NSFont)?.pointSize ?? size
      let size = own > FormulaPictures.typeSize ? own : size
      guard let picture = FormulaPictures.shared.picture(formula) else {
        attributes[.toolTip] = formula.refusal
        if formula.defines {
          attributes[.font] = NSFont.monospacedSystemFont(ofSize: 11, weight: .regular)
          attributes[.foregroundColor] = WorkspaceType.muted
        }
        styled.replaceCharacters(in: range, with: NSAttributedString(string: formula.tex, attributes: attributes))
        continue
      }
      let attachment = FormulaAttachment(formula, picture: picture, ink: ink, scale: size / FormulaPictures.typeSize)
      let text = NSMutableAttributedString(attachment: attachment)
      text.addAttributes(attributes, range: NSRange(location: 0, length: text.length))
      styled.replaceCharacters(in: range, with: text)
      let line = (styled.string as NSString).paragraphRange(for: NSRange(location: range.location, length: 1))
      let alone = (styled.string as NSString).substring(with: line).trimmingCharacters(in: .whitespacesAndNewlines).count == 1
      if formula.display && alone { Self.center(line, of: styled) }
      // The ground of `code` is as tall as its line: beside a fraction it would be a block.
      if attachment.bounds.height > 1.6 * size { styled.removeAttribute(.backgroundColor, range: line) }
    }
  }

  /// A formula on its own line stands in the middle. An empty line beside it is a small gap, and
  /// stays in the text for copying.
  private static func center(_ line: NSRange, of styled: NSMutableAttributedString) {
    let text = styled.string as NSString
    let style = NSMutableParagraphStyle()
    style.alignment = .center
    style.paragraphSpacingBefore = line.location == 0 ? 0 : 4
    style.paragraphSpacing = 4
    styled.addAttribute(.paragraphStyle, value: style, range: line)
    for beside in [line.location - 1, NSMaxRange(line)] where beside >= 0 && beside < text.length {
      let gap = text.paragraphRange(for: NSRange(location: beside, length: 0))
      guard text.substring(with: gap) == "\n" else { continue }
      let small = NSMutableParagraphStyle()
      small.maximumLineHeight = 6
      styled.addAttribute(.paragraphStyle, value: small, range: gap)
    }
  }

  /// STYLED as text with each formula in its source, or in the words that WORDS names.
  static func source(of styled: NSAttributedString, _ words: KeyPath<FormulaAttachment, String> = \.tex) -> String {
    var text = ""
    styled.enumerateAttribute(.attachment, in: NSRange(location: 0, length: styled.length)) { value, range, _ in
      text += (value as? FormulaAttachment)?[keyPath: words] ?? (styled.string as NSString).substring(with: range)
    }
    return text
  }
}

extension NSAttributedString {
  /// Why the formulas that are shown as source here have no picture. A label shows no tooltip of a part of it.
  var refusals: String? {
    var found = [String]()
    enumerateAttribute(.toolTip, in: NSRange(location: 0, length: length)) { value, _, _ in
      if let reason = value as? String, !found.contains(reason) { found.append(reason) }
    }
    return found.isEmpty ? nil : found.joined(separator: "\n")
  }
}
