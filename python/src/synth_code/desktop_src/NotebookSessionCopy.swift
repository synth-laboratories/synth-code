import AppKit

/// Persisted local session flags belong to the same journal as the sidebar row.
@MainActor
enum SessionThreadFlags {
  private static let unreadKey = "unreadThreads"
  private static let archivedKey = "archivedThreads"

  static func key(for destination: Destination) -> String {
    ThreadStates.key(destination)
  }

  static var unreadKeys: Set<String> {
    get {
      guard Setup.allowsPins else { return [] }
      return Set(UserDefaults.standard.stringArray(forKey: unreadKey) ?? [])
    }
    set {
      guard Setup.allowsPins else { return }
      if newValue.isEmpty {
        UserDefaults.standard.removeObject(forKey: unreadKey)
      } else {
        UserDefaults.standard.set(Array(newValue).sorted(), forKey: unreadKey)
      }
    }
  }

  static var archivedKeys: Set<String> {
    get {
      guard Setup.allowsPins else { return [] }
      return Set(UserDefaults.standard.stringArray(forKey: archivedKey) ?? [])
    }
    set {
      guard Setup.allowsPins else { return }
      if newValue.isEmpty {
        UserDefaults.standard.removeObject(forKey: archivedKey)
      } else {
        UserDefaults.standard.set(Array(newValue).sorted(), forKey: archivedKey)
      }
    }
  }

  static func isUnread(_ destination: Destination) -> Bool {
    unreadKeys.contains(key(for: destination))
  }

  static func setUnread(_ unread: Bool, for destination: Destination) {
    var keys = unreadKeys
    let k = key(for: destination)
    if unread { keys.insert(k) } else { keys.remove(k) }
    unreadKeys = keys
  }

  static func isArchived(_ destination: Destination) -> Bool {
    archivedKeys.contains(key(for: destination))
  }

  static func setArchived(_ archived: Bool, for destination: Destination) {
    var keys = archivedKeys
    let k = key(for: destination)
    if archived { keys.insert(k) } else { keys.remove(k) }
    archivedKeys = keys
  }

  static func remove(_ destination: Destination) {
    let k = key(for: destination)
    var u = unreadKeys
    if u.remove(k) != nil { unreadKeys = u }
    var a = archivedKeys
    if a.remove(k) != nil { archivedKeys = a }
  }
}

/// Codex-style session export, deeplink parsing, and clipboard helpers.
@MainActor
enum NotebookSessionCopy {
  enum Kind: String {
    case deeplink
    case markdown
    case workingDirectory
    case sessionId
  }

  struct ParsedDeeplink: Equatable, Sendable {
    let run: String
    let workspace: String?
  }

  static func deeplink(for destination: Destination, includeWorkspace: Bool = false) -> String {
    let base = "synth-code://session/\(destination.run)"
    guard includeWorkspace, !destination.workspace.isEmpty,
          var comps = URLComponents(string: base) else {
      return base
    }
    comps.queryItems = [URLQueryItem(name: "workspace", value: destination.workspace)]
    return comps.string ?? base
  }

  nonisolated static func parseDeeplink(_ url: URL) -> ParsedDeeplink? {
    guard url.scheme?.lowercased() == "synth-code" else { return nil }
    let host = url.host?.lowercased() ?? ""
    guard host == "session" else { return nil }
    let rawRun = url.pathComponents.first { $0 != "/" } ?? ""
    let run = rawRun.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !run.isEmpty, run.utf8.count <= 160,
          run.range(of: "^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$", options: .regularExpression) != nil else {
      return nil
    }
    let comps = URLComponents(url: url, resolvingAgainstBaseURL: false)
    let rawWorkspace = comps?.queryItems?.first(where: { $0.name == "workspace" })?.value?
      .trimmingCharacters(in: .whitespacesAndNewlines)
    let workspace: String?
    if let rawWorkspace, rawWorkspace.hasPrefix("/"),
       rawWorkspace.rangeOfCharacter(from: .controlCharacters) == nil {
      workspace = URL(fileURLWithPath: rawWorkspace).standardizedFileURL.path
    } else {
      workspace = nil
    }
    return ParsedDeeplink(run: run, workspace: workspace)
  }

  static func copyToPasteboard(_ text: String) {
    let pasteboard = NSPasteboard.general
    pasteboard.clearContents()
    pasteboard.setString(text, forType: .string)
  }

  /// Requests full-history Markdown export from the companion (`desktop-export-markdown`),
  /// gracefully falling back to `fallback()` when offline or unavailable.
  static func copyMarkdown(
    destination: Destination,
    title: String,
    fallback: @escaping @MainActor () -> String,
    requestExport: ((_ action: String, _ args: Object) async throws -> Object)?,
    onDone: @escaping @MainActor (_ notice: String) -> Void
  ) {
    guard !destination.run.isEmpty, let requestExport else {
      copyToPasteboard(fallback())
      onDone("Copied session as Markdown")
      return
    }
    Task { @MainActor in
      var args: Object = [
        "run": destination.run,
        "title": title,
      ]
      if !destination.workspace.isEmpty {
        args["workspace"] = destination.workspace
      }
      if let reply = try? await requestExport("desktop-export-markdown", args),
         reply["ok"] as? Bool == true,
         let markdown = reply["markdown"] as? String,
         !markdown.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
        copyToPasteboard(markdown)
        onDone("Copied session as Markdown")
        return
      }
      copyToPasteboard(fallback())
      onDone("Copied session as Markdown")
    }
  }

  #if SYNTH_NOTEBOOK
  static func markdown(
    title: String,
    destination: Destination,
    model: String?,
    permission: String?,
    messages: [Desktop.Message],
    managerMessages: [Desktop.Message] = []
  ) -> String {
    renderMarkdown(
      title: title,
      run: destination.run,
      workspace: destination.workspace,
      model: model,
      permission: permission,
      messages: messages.map { $0.toSaved() },
      managerMessages: managerMessages.map { $0.toSaved() }
    )
  }

  #endif

  static func markdown(from snapshot: SavedSessionSnapshot) -> String {
    renderMarkdown(
      title: snapshot.title,
      run: snapshot.run,
      workspace: snapshot.workspace,
      model: snapshot.model,
      permission: snapshot.permission,
      messages: snapshot.coreMessages,
      managerMessages: snapshot.managerMessages
    )
  }

  private static func renderMarkdown(
    title: String,
    run: String,
    workspace: String,
    model: String?,
    permission: String?,
    messages: [SavedTranscriptMessage],
    managerMessages: [SavedTranscriptMessage] = []
  ) -> String {
    let cleanTitle = title.trimmingCharacters(in: .whitespacesAndNewlines)
    var sections = [String]()
    sections.append("# \(cleanTitle.isEmpty ? "Synth Code Session" : cleanTitle)")

    var meta = [String]()
    meta.append("- **Session:** `\(run)`")
    if !workspace.isEmpty {
      meta.append("- **Working directory:** `\(workspace)`")
    }
    if let model, !model.isEmpty {
      meta.append("- **Model:** `\(model)`")
    }
    if let permission, !permission.isEmpty {
      meta.append("- **Permissions:** \(permission)")
    }
    let stamp = ISO8601DateFormatter().string(from: Date())
    meta.append("- **Exported:** \(stamp)")
    sections.append(meta.joined(separator: "\n"))

    sections.append(contentsOf: renderMessages(messages))
    let managerRendered = renderMessages(managerMessages)
    if !managerRendered.isEmpty {
      sections.append("## Manager")
      sections.append(contentsOf: managerRendered)
    }

    return sections.joined(separator: "\n\n") + "\n"
  }

  private static func renderMessages(_ messages: [SavedTranscriptMessage]) -> [String] {
    var sections = [String]()
    var index = 0
    while index < messages.count {
      let msg = messages[index]
      let text = msg.text.trimmingCharacters(in: .whitespacesAndNewlines)

      if msg.role == "activity" {
        var group = [SavedTranscriptMessage]()
        while index < messages.count && messages[index].role == "activity" {
          let step = messages[index]
          let trimmed = step.text.trimmingCharacters(in: .whitespacesAndNewlines)
          if !trimmed.isEmpty && trimmed != "Working" && trimmed != "Sending…" {
            group.append(step)
          }
          index += 1
        }
        guard !group.isEmpty else { continue }
        let lastLabel = group.last?.text.replacingOccurrences(of: "\n", with: " ") ?? ""
        let summary = group.count == 1
          ? "1 step · \(lastLabel)"
          : "\(group.count) steps · \(lastLabel)"
        let bullets = group.map { step -> String in
          var line = "- \(step.text.replacingOccurrences(of: "\n", with: " "))"
          if let outcome = step.outcome, !outcome.isEmpty {
            line += " (\(outcome))"
          }
          if let ms = step.durationMs, ms >= 0 {
            line += " · \(formatDuration(ms))"
          }
          if let think = step.thinkingTokens, think > 0 {
            line += " · \(think) thinking tok"
          }
          return line
        }
        sections.append(
          "<details>\n<summary>\(summary)</summary>\n\n\(bullets.joined(separator: "\n"))\n\n</details>"
        )
        continue
      }

      index += 1
      guard !text.isEmpty else { continue }

      switch msg.role {
      case "user":
        sections.append("## User\n\n\(text)")
      case "agent":
        var heading = "## Assistant"
        var badges = [String]()
        if let m = msg.model, !m.isEmpty { badges.append(m) }
        if let tps = msg.tps, tps > 0 { badges.append(String(format: "%.0f tok/s", tps)) }
        if !badges.isEmpty { heading += " (`\(badges.joined(separator: " · "))`)" }
        sections.append("\(heading)\n\n\(text)")
      case "notice":
        var line = "> **Notice:** \(text)"
        if let detail = msg.detail?.trimmingCharacters(in: .whitespacesAndNewlines), !detail.isEmpty {
          let indented = detail.components(separatedBy: "\n").map { "> \($0)" }.joined(separator: "\n")
          line += "\n" + indented
        }
        sections.append(line)
      case "handoff":
        let prefix = msg.heading.map { "**\($0):** " } ?? ""
        sections.append("> \(prefix)\(text)")
      default:
        sections.append(text)
      }
    }
    return sections
  }

  private static func formatDuration(_ ms: Int) -> String {
    if ms < 1000 { return "\(ms)ms" }
    let secs = Double(ms) / 1000.0
    if secs < 60 { return String(format: "%.1fs", secs) }
    let mins = Int(secs) / 60
    let rem = Int(secs) % 60
    return "\(mins)m \(rem)s"
  }
}
