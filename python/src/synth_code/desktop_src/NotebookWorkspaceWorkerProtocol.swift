import Foundation

// What the notebook page may ask of an agent's tool. The page shows words that agents wrote, so the app reads
// every such request before the worker does. A page can run a tool, use it, stop it and go back to an earlier
// version. Writing or changing one is not here: that is the agent's proposal, which a person accepts elsewhere.
enum NotebookWidgetRequest: String, CaseIterable {
  case list, get, versions, refresh, restore, run, stop, call, press, send

  static let domain = "widgets/"
  private static let textBytesMax = 1_024

  private var fields: Set<String> {
    switch self {
    case .list: return []
    case .get, .versions, .stop: return ["widget_id"]
    case .refresh: return ["widget_id", "expected_revision"]
    case .restore: return ["widget_id", "restore_from", "project_revision"]
    case .run: return ["widget_id", "code_revision"]
    case .call: return ["widget_id", "panel", "call"]
    case .press: return ["widget_id", "keys"]
    case .send: return ["widget_id", "panel"]
    }
  }

  // What a person does to the rows of a panel. Drafting a message is the script's part.
  private static let callArguments: [String: Set<String>] = [
    "filter": ["label", "min", "max"], "sort": ["by", "descending"], "select": ["row"],
    "clear_filter": [], "clear_selection": [], "drop_draft": [],
  ]

  private static func isText(_ value: Any?) -> Bool {
    guard let text = value as? String else { return false }
    return !text.isEmpty && text.utf8.count <= textBytesMax && !text.contains("\0")
  }

  private static func isCall(_ value: Any?) -> Bool {
    guard let call = value as? [String: Any],
      Set(call.keys) == ["schema", "call_id", "data_revision", "method", "args"],
      isText(call["schema"]), isText(call["call_id"]), isText(call["data_revision"]),
      let method = call["method"] as? String, let names = callArguments[method],
      let arguments = call["args"] as? [String: Any], names.isSuperset(of: arguments.keys)
    else { return false }
    return arguments.values.allSatisfy { $0 is NSNumber || isText($0) }
  }

  /// False for a request about an agent's tool that the page has no use for, or whose fields are not these.
  static func admits(action: String, requestJSON: Data) -> Bool {
    guard action.hasPrefix(domain) else { return true }
    guard let method = Self(rawValue: String(action.dropFirst(domain.count))),
      let request = try? JSONSerialization.jsonObject(with: requestJSON) as? [String: Any],
      let params = request["params"] as? [String: Any], Set(params.keys) == method.fields
    else { return false }
    return params.allSatisfy { $0.key == "call" ? isCall($0.value) : isText($0.value) }
  }
}

/// Counts travel on the owner's private pipe. Directory names and paths stay in the terminal result.
struct NotebookInventoryProgress: Decodable, Equatable, Sendable {
  let visited: Int
  let files: Int

  static let actions: Set<String> = [
    "project/open", "project/overview", "project/create", "project/initialize", "project/example",
  ]

  var summary: String {
    let count = files == 1 ? "1 file" : "\(files) files"
    return "\(count) · \(visited) checked"
  }

  struct Stream {
    private(set) var last: NotebookInventoryProgress?
    private var frames = 0

    mutating func accept(_ next: NotebookInventoryProgress) -> Bool {
      // Mirrors the passive inventory limits. The header and terminal reply share one original deadline.
      let previous = last ?? NotebookInventoryProgress(visited: 0, files: 0)
      guard frames < 64, next.visited > previous.visited, next.visited <= 32_768,
            next.files >= previous.files, next.files <= 4_096,
            next.files - previous.files <= next.visited - previous.visited else { return false }
      frames += 1
      last = next
      return true
    }
  }
}
