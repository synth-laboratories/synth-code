import AppKit
import PDFKit
import WebKit

@MainActor
final class NotebookPanel: NSObject, WKScriptMessageHandlerWithReply, WKNavigationDelegate {
  typealias Reply = (NotebookObject) -> Void
  let webView: WKWebView
  let position: String
  weak var controller: NotebookController?
  private(set) var ready = false
  private var pending: [NotebookObject] = []

  init(position: String, html: String) {
    self.position = position
    let configuration = WKWebViewConfiguration()
    configuration.websiteDataStore = .nonPersistent()
    configuration.preferences.javaScriptCanOpenWindowsAutomatically = false
    configuration.defaultWebpagePreferences.allowsContentJavaScript = true
    webView = WKWebView(frame: .zero, configuration: configuration)
    super.init()
    configuration.userContentController.addScriptMessageHandler(self, contentWorld: .page, name: "notebook")
    webView.navigationDelegate = self
    webView.setAccessibilityLabel(position == "agents" ? "Local conversations" : "Research inspector")
    webView.loadHTMLString(html, baseURL: nil)
  }

  func close() {
    webView.configuration.userContentController.removeScriptMessageHandler(forName: "notebook", contentWorld: .page)
    webView.navigationDelegate = nil
    pending.removeAll()
  }

  func webView(_ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction,
    decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
    // Only allow the original in-memory page. No project URL is ever visited.
    let url = navigationAction.request.url?.absoluteString
    let initial = !ready && (url == "about:blank" || url == nil)
    decisionHandler(initial && navigationAction.navigationType == .other ? .allow : .cancel)
  }

  func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
    ready = false
    pending.removeAll()
    controller?.restore(self)
  }

  func send(_ event: NotebookObject) {
    guard ready else {
      if event["type"] as? String == "init" || event["type"] as? String == "empty" { pending.removeAll() }
      if pending.count < 32 { pending.append(event) }
      return
    }
    webView.callAsyncJavaScript("return window.Studio.receive(event).then(() => true)",
      arguments: ["event":event], in: nil, in: .page) { [weak self] result in
        if case .failure = result { self?.controller?.workspace.showNotice("Panel update failed") }
      }
  }

  func userContentController(_ userContentController: WKUserContentController,
    didReceive message: WKScriptMessage, replyHandler: @escaping (Any?, String?) -> Void) {
    guard message.frameInfo.isMainFrame, message.webView === webView,
      let args = message.body as? NotebookObject, let type = args["type"] as? String else {
      replyHandler(nil, "Invalid local request")
      return
    }
    if type == "ready", !ready {
      ready = true
      replyHandler(["data":true],nil)
      let batch = pending
      pending.removeAll()
      batch.forEach(send)
      return
    }
    guard ready, let controller else { replyHandler(nil, "Panel unavailable"); return }
    controller.receive(self,type:type,message:args) { value in replyHandler(value,nil) }
  }
}

@MainActor
private final class NotebookPDFView: PDFView {
  /// Opens the source of a place: its page, and the point from the page's top left corner.
  var onSelect: ((Int,CGFloat,CGFloat) -> Void)?
  private var pointed: Place?

  private struct Place {
    let page: Int, x: CGFloat, y: CGFloat
  }

  override func perform(_ action: PDFAction) {
    // No document-provided actions. Navigation comes from the places of the approved build.
  }

  private func place(of event: NSEvent) -> Place? {
    let location = convert(event.locationInWindow,from:nil)
    guard let page = page(for:location,nearest:false), let document else { return nil }
    let point = convert(location,to:page), bounds = page.bounds(for:.mediaBox)
    return Place(page:document.index(for:page)+1,x:point.x-bounds.minX,y:bounds.maxY-point.y)
  }

  /// A plain click selects text, as in every PDF on this Mac. Command and a click open the source.
  override func mouseDown(with event: NSEvent) {
    guard event.modifierFlags.contains(.command), let onSelect, let place = place(of:event) else {
      super.mouseDown(with:event)
      return
    }
    onSelect(place.page,place.x,place.y)
  }

  override func menu(for event: NSEvent) -> NSMenu? {
    let menu = super.menu(for:event) ?? NSMenu()
    pointed = onSelect == nil ? nil : place(of:event)
    guard pointed != nil else { return menu }
    let item = NSMenuItem(title:"Show in source",action:#selector(showInSource),keyEquivalent:"")
    item.target = self
    if menu.numberOfItems > 0 { menu.insertItem(.separator(),at:0) }
    menu.insertItem(item,at:0)
    return menu
  }

  @objc private func showInSource() {
    guard let pointed else { return }
    onSelect?(pointed.page,pointed.x,pointed.y)
  }
}

@MainActor
final class NotebookPDFPane: NSView {
  private let viewer = NotebookPDFView()
  private let label = NSTextField(labelWithString:"")
  private lazy var closeButton = NSButton(title:"Close PDF",target:self,action:#selector(dismiss))
  private var callback: ((Int, CGFloat, CGFloat) -> Void)?
  var onClose: (() -> Void)?

  override init(frame: NSRect) {
    super.init(frame:frame)
    addSubview(viewer)
    addSubview(label)
    addSubview(closeButton)
    label.font = .systemFont(ofSize:12,weight:.medium)
    label.textColor = NotebookWorkspace.quiet
    viewer.displayMode = .singlePageContinuous
    viewer.displayBox = .mediaBox
    viewer.autoScales = true
    viewer.setAccessibilityLabel("Manuscript PDF")
    viewer.delegate = self
  }

  required init?(coder: NSCoder) { fatalError("NotebookPDFPane is constructed by its host") }

  override func layout() {
    super.layout()
    let h = max(0,bounds.height-38)
    label.frame = NSRect(x:12,y:h+9,width:max(0,bounds.width-122),height:19)
    closeButton.frame = NSRect(x:bounds.width-102,y:h+5,width:96,height:27)
    viewer.frame = NSRect(x:0,y:0,width:bounds.width,height:h)
  }

  func display(bytes: Data, page: Int, at point: NSPoint? = nil, select: ((Int,CGFloat,CGFloat) -> Void)?) throws {
    guard let document = PDFDocument(data:bytes), !document.isLocked, document.pageCount > 0,
      document.pageCount <= 2000, let chosen = document.page(at:page-1) else {
      throw NotebookService.Refusal(code:"invalid_pdf")
    }
    viewer.document = document
    viewer.onSelect = select
    label.stringValue = String(document.pageCount) + (document.pageCount == 1 ? " page" : " pages")
      + (select != nil ? "   ·   Linked to source" : "")
    // A scale set after the move would move the page again.
    viewer.autoScales = true
    viewer.highlightedSelections = nil
    guard let point else {
      viewer.go(to:chosen)
      return
    }
    let box = chosen.bounds(for:.mediaBox)
    let spot = NSPoint(x:box.minX + point.x,y:box.maxY - point.y)
    viewer.go(to:PDFDestination(page:chosen,at:NSPoint(x:box.minX,y:min(box.maxY,spot.y + 96))))
    if let line = chosen.selectionForLine(at:spot) {
      line.color = .findHighlightColor
      viewer.highlightedSelections = [line]
    }
  }

  /// The words the last jump marked.
  var marked: String? { viewer.highlightedSelections?.compactMap(\.string).joined(separator:"\n") }

  @objc func dismiss() {
    viewer.document = nil
    viewer.onSelect = nil
    onClose?()
    onClose = nil
  }
}

extension NotebookPDFPane: PDFViewDelegate {
  /// A web link inside a project's PDF stays closed: without this PDFKit opens the browser.
  nonisolated func pdfViewWillClick(onLink sender: PDFView, with url: URL) {}
}
