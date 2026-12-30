import AppKit
import Foundation

// Owner-only file + DistributedNotification bridge so local MCP/CLI tools can drive the live app.
private let desktopControlNotification = Notification.Name("ai.usesynth.code.desktopControl")
private let desktopControlFile = "desktop-control.json"
private let desktopControlAckFile = "desktop-control-ack.json"
private let desktopControlMaxBytes = 64 * 1024

@MainActor
private final class DesktopControlTokenBox {
  var lastCommandID: String = ""
  var observer: NSObjectProtocol?
  var authHandler: (@MainActor (_ action: String, _ params: NotebookObject) -> NotebookObject?)?
  let a11y = AppAccessibilitySession()
}

@MainActor private var desktopControlKey: UInt8 = 0

extension NotebookController {
  private var desktopControlBox: DesktopControlTokenBox {
    if let existing = objc_getAssociatedObject(self, &desktopControlKey) as? DesktopControlTokenBox {
      return existing
    }
    let box = DesktopControlTokenBox()
    objc_setAssociatedObject(self, &desktopControlKey, box, .OBJC_ASSOCIATION_RETAIN_NONATOMIC)
    return box
  }

  func setDesktopAuthControl(
    _ handler: (@MainActor (_ action: String, _ params: NotebookObject) -> NotebookObject?)?
  ) {
    desktopControlBox.authHandler = handler
  }

  func startDesktopControlObserver() {
    let box = desktopControlBox
    if box.observer != nil { return }
    box.observer = DistributedNotificationCenter.default().addObserver(
      forName: desktopControlNotification,
      object: nil,
      queue: .main
    ) { [weak self] _ in
      Task { @MainActor in self?.pollDesktopControl() }
    }
    pollDesktopControl()
  }

  @MainActor
  func pollDesktopControl() {
    let url = service.owner.appendingPathComponent(desktopControlFile)
    guard let data = readPrivateControlFile(url) else { return }
    guard let obj = try? JSONSerialization.jsonObject(with: data) as? NotebookObject,
          let cmdID = obj["id"] as? String, !cmdID.isEmpty,
          let action = obj["action"] as? String, !action.isEmpty else {
      return
    }
    let box = desktopControlBox
    if box.lastCommandID == cmdID { return }
    if let existingAck = readAckID(), existingAck == cmdID {
      box.lastCommandID = cmdID
      return
    }
    box.lastCommandID = cmdID
    let params = obj["params"] as? NotebookObject ?? [:]
    executeDesktopControl(id: cmdID, action: action, params: params)
  }

  @MainActor
  private func executeDesktopControl(id: String, action: String, params: NotebookObject) {
    switch action {
    case "state":
      writeControlAck(id: id, ok: true, error: nil)
    case "set_mode":
      guard let raw = params["mode"] as? String, let mode = parseControlMode(raw) else {
        writeControlAck(id: id, ok: false, error: "invalid_mode")
        return
      }
      workspace.setMode(mode)
      if params["activate"] as? Bool != false {
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
      }
      desktopControlBox.a11y.appendEvent(owner: service.owner, kind: "app.mode_changed", data: ["mode": raw])
      writeControlAck(id: id, ok: true, error: nil)
    case "show_panel":
      guard let panel = params["panel"] as? String, !panel.isEmpty else {
        writeControlAck(id: id, ok: false, error: "missing_panel")
        return
      }
      if let rawMode = params["mode"] as? String, let mode = parseControlMode(rawMode) {
        workspace.setMode(mode)
      } else if workspace.mode == .agents {
        workspace.setMode(.notebook)
      }
      let patch = params["patch"] as? NotebookObject ?? [:]
      research(panel, patch: patch)
      if params["activate"] as? Bool != false {
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
      }
      writeControlAck(id: id, ok: true, error: nil)
    case "open_notebook":
      guard let path = params["path"] as? String, path.hasPrefix("/") else {
        writeControlAck(id: id, ok: false, error: "invalid_path")
        return
      }
      let mode = (params["mode"] as? String).flatMap(parseControlMode) ?? .notebook
      let threadID = params["thread_id"] as? String
      let panel = params["panel"] as? String
      let patch = params["patch"] as? NotebookObject ?? [:]
      open(path, action: "project/overview", initialMode: mode, showThread: threadID)
      workspace.setMode(mode)
      if let panel, !panel.isEmpty, threadID == nil {
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.35) { [weak self] in
          self?.research(panel, patch: patch)
        }
      }
      if params["activate"] as? Bool != false {
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
      }
      writeControlAck(id: id, ok: true, error: nil)
    case "refresh":
      checkActivity(force: true)
      workspace.reloadIfClean()
      _ = desktopControlBox.authHandler?("refresh", params)
      writeControlAck(id: id, ok: true, error: nil)
    case "auth_status", "auth_sign_in", "auth_cancel", "auth_refresh":
      guard let handler = desktopControlBox.authHandler else {
        writeControlAck(id: id, ok: false, error: "auth_bridge_unavailable")
        return
      }
      let subAction = String(action.dropFirst("auth_".count))
      if subAction == "sign_in", params["activate"] as? Bool != false {
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
      }
      let extra = handler(subAction, params)
      if let err = extra?["error"] as? String, !err.isEmpty {
        writeControlAck(id: id, ok: false, error: err, extra: extra)
      } else {
        desktopControlBox.a11y.appendEvent(owner: service.owner, kind: "app.auth_control", data: ["sub_action": subAction])
        writeControlAck(id: id, ok: true, error: nil, extra: extra)
      }
    case "a11y_tree":
      let tree = desktopControlBox.a11y.snapshotTree(
        window: window,
        maxDepth: params["max_depth"] as? Int ?? 10,
        roleFilter: params["role"] as? String,
        query: params["query"] as? String,
        includeHidden: params["include_hidden"] as? Bool ?? false,
        maxNodes: min(500, max(10, params["max_nodes"] as? Int ?? 350))
      )
      writeControlAck(id: id, ok: true, error: nil, extra: tree)
    case "a11y_action":
      let res = desktopControlBox.a11y.performAction(window: window, params: params)
      let err = res["error"] as? String
      desktopControlBox.a11y.appendEvent(owner: service.owner, kind: "app.a11y_action", data: [
        "action": (params["action"] as? String) ?? "",
        "target": (params["target"] as? String) ?? (params["identifier"] as? String) ?? (params["label"] as? String) ?? "",
        "ok": err == nil,
      ])
      writeControlAck(id: id, ok: err == nil, error: err, extra: res)
    case "appshot":
      let res = desktopControlBox.a11y.captureAppshot(window: window, owner: service.owner, params: params)
      let err = res["error"] as? String
      desktopControlBox.a11y.appendEvent(owner: service.owner, kind: "app.appshot", data: [
        "target": (params["target"] as? String) ?? "window",
        "path": (res["path"] as? String) ?? "",
        "ok": err == nil,
      ])
      writeControlAck(id: id, ok: err == nil, error: err, extra: res)
    default:
      writeControlAck(id: id, ok: false, error: "unsupported_control_action")
    }
  }

  @MainActor
  private func currentControlState() -> NotebookObject {
    let modeName: String
    switch workspace.mode {
    case .agents: modeName = "agents"
    case .notebook: modeName = "notebook"
    case .split: modeName = "split"
    }
    var state: NotebookObject = [
      "project": workspace.project as Any? ?? NSNull(),
      "project_id": currentID as Any? ?? NSNull(),
      "window_title": window.title,
      "mode": modeName,
      "pending_count": totalPendingCount,
    ]
    if let authState = desktopControlBox.authHandler?("status", [:]) {
      state["auth"] = authState
    }
    return state
  }

  private func parseControlMode(_ raw: String) -> NotebookMode? {
    switch raw.lowercased() {
    case "agents": return .agents
    case "notebook": return .notebook
    case "split": return .split
    default: return nil
    }
  }

  private func readPrivateControlFile(_ url: URL) -> Data? {
    let fm = FileManager.default
    guard let attrs = try? fm.attributesOfItem(atPath: url.path),
          (attrs[.type] as? FileAttributeType) == .typeRegular,
          let uid = attrs[.ownerAccountID] as? NSNumber, uid.uint32Value == getuid(),
          let perm = attrs[.posixPermissions] as? NSNumber, (perm.intValue & 0o077) == 0,
          let size = attrs[.size] as? NSNumber, size.intValue <= desktopControlMaxBytes else {
      return nil
    }
    return try? Data(contentsOf: url)
  }

  private func readAckID() -> String? {
    let ackURL = service.owner.appendingPathComponent(desktopControlAckFile)
    guard let data = readPrivateControlFile(ackURL),
          let obj = try? JSONSerialization.jsonObject(with: data) as? NotebookObject else {
      return nil
    }
    return obj["id"] as? String
  }

  @MainActor
  private func writeControlAck(id: String, ok: Bool, error: String?, extra: NotebookObject? = nil) {
    var payload: NotebookObject = [
      "id": id,
      "ok": ok,
      "error": error as Any? ?? NSNull(),
      "state": currentControlState(),
      "recorded_at": ISO8601DateFormatter().string(from: Date()),
    ]
    if let extra { payload["result"] = extra }
    guard let bytes = try? JSONSerialization.data(withJSONObject: payload, options: [.sortedKeys]) else {
      return
    }
    let ackURL = service.owner.appendingPathComponent(desktopControlAckFile)
    let tmpURL = service.owner.appendingPathComponent(".\(desktopControlAckFile).tmp.\(UUID().uuidString)")
    do {
      try bytes.write(to: tmpURL, options: .atomic)
      try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: tmpURL.path)
      _ = try? FileManager.default.replaceItemAt(ackURL, withItemAt: tmpURL)
    } catch {
      try? FileManager.default.removeItem(at: tmpURL)
    }
  }
}
