#if SYNTH_REPOSITORY_QUALIFICATION
import AppKit
import WebKit

// Qualification window stays offscreen and uses the installed panel, host
// messages, controller and signer-pinned HTML. Buttons are allowlisted by
// visible label. There is no user-supplied JavaScript or URL interpreter.
@MainActor
final class NotebookRepositoryInspectorCheck {
  let window: NSWindow
  let controller: NotebookController
  var link: URL?
  let service: NotebookService

  init(_ service: NotebookService) throws {
    self.service = service
    window = NSWindow(contentRect:NSRect(x:0,y:0,width:1390,height:950),
      styleMask:[.titled,.closable,.resizable],backing:.buffered,defer:false)
    window.isReleasedWhenClosed = false
    controller = try NotebookController(window:window,service:service)
    controller.repository?.testBrowser = { [weak self] url in self?.link = url }
  }

  static func run(_ service: NotebookService) throws {
    let application = NSApplication.shared
    application.setActivationPolicy(.prohibited)
    let check = try Self(service)
    Task { @MainActor in
      while let line = await Task.detached(operation:{ readLine() }).value {
        do {
          guard line.utf8.count < 8192 else { throw RepositoryRefusal(code:"request_too_large") }
          let request = try NotebookRepositoryWire.json(Data(line.utf8))
          let value = try await check.perform(request)
          check.emit(value)
        } catch {
          check.emit((error as? RepositoryRefusal)?.reply ?? ["error":"inspector_unavailable"])
        }
      }
      check.controller.close()
      exit(0)
    }
    application.run()
  }

  func emit(_ value: NotebookObject) {
    guard let bytes = try? JSONSerialization.data(withJSONObject:value) else { exit(1) }
    FileHandle.standardOutput.write(bytes)
    FileHandle.standardOutput.write(Data([10]))
  }

  private func invoke(_ script: String, _ arguments: NotebookObject) async -> Bool {
    await withCheckedContinuation { continuation in
      controller.inspector.webView.callAsyncJavaScript(script,arguments:arguments,in:nil,in:.page) { result in
        if case .success(let value) = result { continuation.resume(returning:value as? Bool == true) }
        else { continuation.resume(returning:false) }
      }
    }
  }

  private func perform(_ request: NotebookObject) async throws -> NotebookObject {
    let web = controller.inspector.webView
    switch request["command"] as? String {
    case "start":
      guard let path = request["path"] as? String, let project = request["project"] as? String,
        let repository = controller.repository else { throw RepositoryRefusal(code:"missing_fixture") }
      if let item = request["export"] as? NotebookObject { repository.exported(item,project:project) }
      controller.open(path,action:"project/overview",initialMode:.notebook,expectedID:project)
      for _ in 0..<100 {
        if controller.workspace.project == path { break }
        try await Task.sleep(nanoseconds:100_000_000)
      }
      guard controller.workspace.project == path else { throw RepositoryRefusal(code:"project_missing") }
      controller.research("handoff",patch:["tab":"share"])
      window.contentView?.layoutSubtreeIfNeeded()
      return ["ready":true]
    #if SYNTH_COMMUNITY_QUALIFICATION
    case "community":
      guard controller.community != nil else { throw RepositoryRefusal(code:"missing_community") }
      controller.research("community")
      window.contentView?.layoutSubtreeIfNeeded()
      return ["ready":true]
    case "select-text":
      let fragment = try NotebookRepositoryWire.value(request,"text","[a-zA-Z0-9 ,._-]{1,180}")
      let page = try NotebookRepositoryWire.value(request,"page","[0-9a-f-]{36}")
      let block = try NotebookRepositoryWire.value(request,"block","[0-9a-f-]{36}")
      if controller.workspace.currentSelection?.blockID != block {
        controller.workspace.navigate(pageID:page,blockID:block)
        return ["selected":false]
      }
      let editor = controller.workspace.editor
      let range = (editor.string as NSString).range(of:fragment)
      guard range.location != NSNotFound else { return ["selected":false] }
      editor.setSelectedRange(range)
      controller.research("community",patch:["tab":"selection"])
      return ["selected":controller.workspace.currentSelection?.selectedText == fragment]
    case "check-export":
      guard let reader = controller.community, let selection = controller.workspace.currentSelection else {
        throw RepositoryRefusal(code:"selection_empty")
      }
      let item = try await reader.action(["operation":"preview"],selection:selection)
      let consent = try NotebookRepositoryWire.value(item,"consent","[A-F0-9-]{36}")
      let text = selection.selectedText + ((request["different"] as? Bool == true) ? " changed":"")
      let data = try reader.selectionData(consent,text:text)
      guard (try? reader.selectionData(consent,text:text)) == nil else {
        throw RepositoryRefusal(code:"selection_replayed")
      }
      return try NotebookRepositoryWire.json(data)
    case "connection":
      let id = try NotebookRepositoryWire.value(request,"id","agent_[0-9a-f]{32}\\.cm_[0-9a-f]{32}")
      let script = """
        const input = document.querySelector('input[placeholder="Agent and pair ID"]');
        if (!input || input.readOnly) return false;
        input.value=id;
        input.dispatchEvent(new Event('input',{bubbles:true}));
        return true;
      """
      return ["set":await invoke(script,["id":id])]
    #endif
    case "click":
      let labels = ["Choose account in browser","Cancel transfer","Send privately","Check again",
        "Open retained revision","View public revision","Synth Cloud","Export revision",
        "Research brief","Enable reader","Brief","Selection","Settings","Runtime","Match selection",
        "Enable mornings","Pause mornings","Delete preferences","Confirm deletion","Disable reader",
        "Reset matches & dismissals","Delete local preferences","Preview export","Cancel",
        "Retry","Refresh","Check now","Dismiss","Investigate","Back","Save","Save to Today",
        "Create runtime","Forget locally","Connect","Check status","Follow scoped question","Request follow"]
      guard let label = request["label"] as? String, labels.contains(label) else {
        throw RepositoryRefusal(code:"invalid_operation")
      }
      let script = """
        const button = Array.from(document.querySelectorAll('button')).find(b=>b.innerText===label);
        if (!button || button.disabled || button.closest('[aria-busy="true"]')) return false;
        button.click();
        return true;
      """
      return ["clicked":await invoke(script,["label":label])]
    case "text":
      let content = try await web.evaluateJavaScript("document.body.innerText")
      guard let content = content as? String else { throw RepositoryRefusal(code:"missing_panel") }
      return ["text":String(content.prefix(5000)),"url":link?.absoluteString ?? ""]
    case "snapshot":
      let key = try NotebookRepositoryWire.value(request,"key","[a-z-]{1,36}")
      let image = try await web.takeSnapshot(configuration:nil)
      guard let tiff = image.tiffRepresentation, let pixels = NSBitmapImageRep(data:tiff),
        let data = pixels.representation(using:.png,properties:[:]) else {
        throw RepositoryRefusal(code:"snapshot_missing")
      }
      try data.write(to:service.owner.appendingPathComponent("check-\(key).png"),options:.withoutOverwriting)
      return ["width":Int(image.size.width),"height":Int(image.size.height)]
    default: throw RepositoryRefusal(code:"unsupported_inspector_check")
    }
  }
}
#endif
