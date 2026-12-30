// What a command of the message box does with the words after it, and what is copied of a session.
import AppKit

extension ComposerCommand {
  /// The commands that take words. `/usr/bin` and a command that only the list runs are a message.
  static func typed(_ text: String) -> (command: ComposerCommand, words: String)? {
    guard text.hasPrefix("/"), !text.contains("\n") else { return nil }
    let parts = text.dropFirst().split(separator: " ", maxSplits: 1, omittingEmptySubsequences: false)
    guard let name = parts.first.map(String.init), let command = names[name] else { return nil }
    return (command, parts.count > 1 ? parts[1].trimmingCharacters(in: .whitespaces) : "")
  }

  private static let names: [String: ComposerCommand] = [
    "effort": .effort, "model": .model, "folder": .folder, "grant": .folder, "off-limits": .offLimits, "model-access": .modelAccess, "security": .security, "box": .box, "leak": .leak, "auto-approve": .autoApprove, "sites": .sites, "copy": .copy, "inspector": .inspector,
    "compact": .compact, "steer": .steer, "manual": .manual, "yolo": .yolo, "permissions": .permissions, "login": .login,
    "terminal": .terminal, "status": .status, "goal": .goal, "plan": .plan,
  ]
}

extension Desktop {
  /// Whether the box held a command. Its words are gone then, unless it could not be done.
  func takesCommand() -> Bool {
    guard !toManager, let typed = ComposerCommand.typed(input.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)) else {
      return false
    }
    if perform(typed.command, typed.words) { clearCommand() }
    return true
  }

  /// False when it could not be done; the line above the box says why.
  @discardableResult
  func perform(_ command: ComposerCommand, _ words: String) -> Bool {
    switch command {
    case .effort: words.isEmpty ? openSettings("model") : choose(["field": "effort", "value": words.lowercased(), "role": "core"])
    case .model where !words.isEmpty: return pick(model: words)
    case .folder: return folder(words)
    case .offLimits: return offLimits(words)
    case .modelAccess: onControl("desktop-model-access", [:])
    case .security: onControl("desktop-security", words.isEmpty ? [:] : ["words": words])
    case .box: onControl("desktop-box", ["words": words.isEmpty ? (agentBox == nil ? "start" : "") : words])
    case .leak: onControl("desktop-leak", words.isEmpty ? [:] : ["words": words])
    case .autoApprove: onControl("desktop-auto-approve", words.isEmpty ? [:] : ["words": words])
    case .sites: onControl("desktop-sites", words.isEmpty ? [:] : ["words": words])
    case .copy:
      guard let kind = SessionCopy.Kind(words: words) else { return refuse("Copy what? text, folder, id or link") }
      copySession(kind)
    case .plan:
      guard words.isEmpty else { return refuse("No such plan") }
      showRunPlan()
    case .goal:
      beginGoal(words)
      // Keep a typed goal until the new or existing thread acknowledges the pin.
      return false
    case .compact: onControl("desktop-compact", [:])
    case .steer:
      guard !words.isEmpty, steer(words: words) else { return refuse("Nothing to steer") }
    case .manual: askAgain()
    case .yolo: askForYolo()
    default: perform(command)
    }
    return true
  }

  func showGoalMenu() {
    guard !needsAccount, !toManager else { return say("Core unavailable") }
    if openThread == nil { beginGoal("") }
    else { showRunPlan(creating: true) }
  }

  func beginGoal(_ words: String) {
    guard !needsAccount, !toManager else { return say("Core unavailable") }
    if words == "status" { return showRunPlan() }
    if ["edit", "pause", "resume"].contains(words) { return say("Goal text required") }
    if openThread == nil {
      guard words != "clear" else { return say("No current goal") }
      onStartThread(.goal(words: words, draft: input.stringValue))
    } else {
      pinGoal(words, draft: input.stringValue)
    }
  }

  func pinGoal(_ words: String, draft: String) {
    guard let target = openThread, !toManager, let revision = planMenu.revision else {
      return say("Goal unavailable · draft kept")
    }
    if words.isEmpty {
      if draft == "/goal" || draft == "/goal " { clearCommand() }
      return showRunPlan(creating: true)
    }
    let value = words.hasPrefix("edit ") ? String(words.dropFirst("edit ".count)) : words
    let goal = words == "clear" ? "" : value.trimmingCharacters(in: .whitespacesAndNewlines)
    guard words == "clear" || !goal.isEmpty else { return say("Goal text required") }
    Task { [weak self] in
      guard let self, openThread == target, !toManager, input.stringValue == draft else { return }
      do {
        try await planMenu.change(goal, revision)
        guard openThread == target, !toManager, input.stringValue == draft else { return }
        clearCommand()
      } catch {
        if openThread == target { say(error.localizedDescription) }
      }
    }
  }

  private func refuse(_ words: String) -> Bool {
    say(words)
    return false
  }

  /// Another account asks for its sign-in in the menu, so only a model that can run now is taken by its name.
  private func pick(model named: String) -> Bool {
    guard let menu = modelPickerSnapshot else { return refuse("Loading options…") }
    let found = menu.options.filter { $0.modelID.lowercased().contains(named.lowercased()) }
    let exact = found.filter { $0.modelID.lowercased() == named.lowercased() }
    guard let option = exact.first ?? (found.count == 1 ? found.first : nil) else {
      presentModelPicker()
      return refuse(found.isEmpty ? "No such model" : "\(found.count) models fit")
    }
    guard option.selectable else {
      presentModelPicker()
      return refuse("Sign in required")
    }
    choose(["field": "model", "provider_id": option.providerID, "model_id": option.modelID, "value": option.modelID,
            "persistent_mode": false, "role": "core"])
    return true
  }

  private func folder(_ words: String) -> Bool {
    if ["remove", "off"].contains(words) {
      guard folderChip.folder != nil else { return refuse("No folder added") }
      onControl("desktop-folder", [:])
      return true
    }
    let path = words.hasPrefix("add ") ? String(words.dropFirst(4)) : words
    guard folderChip.folder == nil else { return refuse("This session has a folder already") }
    addFolder(path.isEmpty ? nil : (path as NSString).expandingTildeInPath)
    return true
  }

  /// The folders that no agent reads. A folder closes at once; the person confirms before one opens.
  private func offLimits(_ words: String) -> Bool {
    var words = words
    if words == "add" {
      guard let path = ExtraFolder.choose("Close to agents") else { return true }
      words = "add " + path
    } else if words.hasPrefix("remove "), !Self.confirmsOpening(String(words.dropFirst(7))) {
      return true
    }
    onControl("desktop-off-limits", ["words": words])
    return true
  }

  private static func confirmsOpening(_ path: String) -> Bool {
    let question = Dialog()
    question.messageText = "Let agents read this folder again?"
    question.informativeText = path
    question.addButton(withTitle: "Cancel")
    question.addButton(withTitle: "Open to agents")
    return question.runModal() == .alertSecondButtonReturn
  }

  func copySession(_ kind: SessionCopy.Kind) {
    guard let thread = openThread else { return say("No open thread") }
    copy(kind, of: thread)
  }

  private func copy(_ kind: SessionCopy.Kind, of thread: Destination) {
    switch kind {
    case .sessionId: SessionCopy.copyToPasteboard(thread.run)
    case .workingDirectory: SessionCopy.copyToPasteboard(thread.workspace)
    case .link: SessionCopy.copyToPasteboard(SessionCopy.link(to: thread))
    case .markdown:
      // The whole thread, also what the app does not hold.
      Task {
        do {
          SessionCopy.copyToPasteboard(try await onExport(thread, threadName))
          say("Copied " + kind.label.lowercased())
        } catch { say("Not copied · " + error.localizedDescription) }
      }
      return
    }
    say("Copied " + kind.label.lowercased())
  }

  /// The entries under the session's name and on the row of THREAD. Only the open one gives its text.
  func copyItems(of thread: Destination, in menu: NSMenu) {
    let copies = NSMenu()
    copies.autoenablesItems = false
    for kind in SessionCopy.Kind.allCases where kind != .markdown || thread == openThread {
      let item = copies.addItem(withTitle: kind.label, action: #selector(copyFromMenu(_:)), keyEquivalent: "")
      (item.target, item.representedObject, item.identifier) = (self, thread, .init(kind.rawValue))
    }
    let root = menu.addItem(withTitle: "Copy", action: nil, keyEquivalent: "")
    root.image = NSImage(systemSymbolName: "doc.on.doc", accessibilityDescription: nil)
    root.submenu = copies
  }

  @objc private func copyFromMenu(_ sender: NSMenuItem) {
    if let kind = (sender.identifier?.rawValue).flatMap(SessionCopy.Kind.init(rawValue:)), let thread = sender.representedObject as? Destination {
      copy(kind, of: thread)
    }
  }

  /// The question before anything runs without a card, wherever it is asked for.
  static func confirmsYolo() -> Bool {
    let alert = Dialog()
    alert.messageText = "Let agents act without asking?"
    alert.informativeText = "Core can change files, run commands, use the network, send to connected tools and spend. "
      + "It still asks before it reads credentials or an off-limits folder, or changes agents or extensions."
    alert.addButton(withTitle: "Cancel")
    alert.addButton(withTitle: "Enable YOLO")
    return alert.runModal() == .alertSecondButtonReturn
  }

  private func askForYolo() {
    let asked = openThread
    Task {
      do {
        guard let revision = try await onOptions("permissions")["revision"] as? String, openThread == asked, confirmYolo() else { return }
        onControl("desktop-setting", ["field": "permissions", "value": "yolo", "revision": revision])
      } catch { say(error.localizedDescription) }
    }
  }
}
