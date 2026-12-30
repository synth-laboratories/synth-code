import AppKit
import Darwin
import PDFKit
import UniformTypeIdentifiers
import WebKit

/// Keep folder grants local to the notebook controller that opened the sheet.
@MainActor
final class NotebookFileChooser {
  private var chosenFolders: Set<String> = []

  func contains(_ resolved: String) -> Bool {
    chosenFolders.contains { resolved == $0 || resolved.hasPrefix($0 + "/") }
  }

  func choose(_ kind: String, suggested: String, library: URL, window: NSWindow,
              completion: @escaping (String?) -> Void) {
    let panel: NSSavePanel
    switch kind {
    case "open-file", "open-folder":
      let openPanel = NSOpenPanel()
      openPanel.canChooseFiles = kind == "open-file"
      openPanel.canChooseDirectories = kind == "open-folder"
      openPanel.allowsMultipleSelection = false
      openPanel.resolvesAliases = false
      panel = openPanel
    case "save-file", "new-folder":
      panel = NSSavePanel()
      panel.nameFieldStringValue = (suggested as NSString).lastPathComponent
      panel.canCreateDirectories = true
      if kind == "new-folder" { panel.prompt = "Create" }
    default: completion(nil); return
    }
    panel.directoryURL = library
    panel.beginSheetModal(for: window) { [weak self] response in
      let selected = response == .OK ? panel.url?.standardizedFileURL.path : nil
      if let selected, kind == "open-folder" || kind == "new-folder" {
        let canonical = URL(fileURLWithPath: selected).standardizedFileURL.resolvingSymlinksInPath().path
        self?.chosenFolders.insert(canonical)
      }
      completion(selected)
    }
  }
}

private final class WeakNotebookMessageHandler: NSObject, WKScriptMessageHandlerWithReply {
  private weak var target: NotebookPanel?

  init(_ target: NotebookPanel) {
    self.target = target
  }

  func userContentController(_ userContentController: WKUserContentController,
    didReceive message: WKScriptMessage, replyHandler: @escaping @MainActor @Sendable (Any?, String?) -> Void) {
    guard let target else {
      replyHandler(nil, "Panel unavailable")
      return
    }
    target.userContentController(userContentController, didReceive: message, replyHandler: replyHandler)
  }
}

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
    configuration.userContentController.addScriptMessageHandler(
      WeakNotebookMessageHandler(self), contentWorld: .page, name: "notebook")
    webView.navigationDelegate = self
    webView.setAccessibilityLabel(position == "agents" ? "Local conversations" : "Research inspector")
    webView.loadHTMLString(html, baseURL: nil)
  }

  deinit {
    let view = webView
    if Thread.isMainThread {
      MainActor.assumeIsolated {
        view.configuration.userContentController.removeScriptMessageHandler(forName: "notebook", contentWorld: .page)
      }
    }
  }

  func close() {
    webView.configuration.userContentController.removeScriptMessageHandler(forName: "notebook", contentWorld: .page)
    webView.navigationDelegate = nil
    pending.removeAll()
  }

  func webView(_ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction,
    decisionHandler: @escaping @MainActor @Sendable (WKNavigationActionPolicy) -> Void) {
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
    didReceive message: WKScriptMessage, replyHandler: @escaping @MainActor @Sendable (Any?, String?) -> Void) {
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

// The page never supplies a path or file contents to save. Recheck the reviewed
// citation after the save sheet closes, including edits while it was open.
@MainActor
extension NotebookController {
  func questionFile(_ sender: NotebookPanel, _ message: NotebookObject, _ fence: String,
    _ reply: @escaping NotebookPanel.Reply) {
    guard sender === inspector, let params = message["params"] as? NotebookObject else {
      reply(["error":"invalid_question_file"]); return
    }
    let limit = 65_536
    if params.isEmpty {
      let panel = NSOpenPanel()
      panel.allowedContentTypes = [.json]
      panel.resolvesAliases = false
      panel.beginSheetModal(for:window) { [weak self] response in
        guard self?.generation == fence else { reply(["error":"project_changed"]); return }
        guard response == .OK, let url = panel.url else { reply(["data":NSNull()]); return }
        do {
          let descriptor = Darwin.open(url.path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC)
          guard descriptor >= 0 else { reply(["error":"question_file_unreadable"]); return }
          let file = FileHandle(fileDescriptor:descriptor, closeOnDealloc:true)
          var info = stat()
          guard fstat(descriptor, &info) == 0, info.st_mode & S_IFMT == S_IFREG,
            info.st_size > 0, info.st_size <= limit else {
            try file.close()
            reply(["error":"invalid_question_file"]); return
          }
          let bytes = try file.read(upToCount:limit + 1)
          try file.close()
          guard let bytes, bytes.count == info.st_size, let text = String(data:bytes, encoding:.utf8) else {
            reply(["error":"invalid_question_file"]); return
          }
          reply(["data":text])
        } catch { reply(["error":"question_file_unreadable"]) }
      }
      return
    }
    guard params["allow_copy"] as? Bool == true, params["approval_digest"] is String,
      params["citation_id"] is String else { reply(["error":"invalid_question_file"]); return }
    let panel = NSSavePanel()
    panel.allowedContentTypes = [.json]
    panel.nameFieldStringValue = "result.json"
    panel.beginSheetModal(for:window) { [weak self] response in
      guard let self, self.generation == fence else { reply(["error":"project_changed"]); return }
      guard response == .OK, let url = panel.url else { reply(["data":false]); return }
      var request = message
      request["action"] = "question/export"
      self.receive(sender, type:"request", message:request) { result in
        guard let data = result["data"] as? NotebookObject, let text = data["text"] as? String,
          text.utf8.count <= limit else {
          reply(["error":result["error"] as? String ?? "invalid_question_file"]); return
        }
        do {
          try Data(text.utf8).write(to:url, options:.withoutOverwriting)
          reply(["data":true])
        } catch { reply(["error":"question_file_not_saved"]) }
      }
    }
  }
}
