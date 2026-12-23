import Foundation

// An ephemeral, single-agent runtime. Only its fingerprint is displayed.
// Publication authority and the independent compute controls remain external.
@MainActor
final class NotebookCommunityRuntime {
  private typealias Wire = NotebookRepositoryWire
  private let secret: String
  private let fingerprint: String
  private let transport: NotebookRepositoryTransport
  private var scope: NotebookObject = [:]
  private var connection = ""
  private var lastAction = ""
  private var submitted: (grant: String, action: String)?
  private var pending = [String:String]()
  private var busy = false
  private var retired = false

  func forget() {
    retired = true
    scope = [:]
    connection = ""
    submitted = nil
    pending.removeAll()
  }

  init(_ transport: NotebookRepositoryTransport) {
    var rng = SystemRandomNumberGenerator()
    let bytes = (0..<32).map { _ in UInt8.random(in:0...255,using:&rng) }
    secret = bytes.map { String(format:"%02x",$0) }.joined()
    fingerprint = Wire.hash(Data(secret.utf8))
    self.transport = transport
  }

  var summary: NotebookObject {
    ["fingerprint":fingerprint,"connection":connection,"scope":scope,"last":lastAction]
  }

  func action(_ message: NotebookObject) async throws {
    guard !busy else { throw RepositoryRefusal(code:"runtime_busy") }
    let send = message["operation"] as? String == "runtime-follow"
    let id = try Wire.value(message,"connection","agent_[0-9a-f]{32}\\.cm_[0-9a-f]{32}")
    let pair = id.components(separatedBy:".")
    guard connection.isEmpty || connection == id else { throw RepositoryRefusal(code:"pair_changed") }
    let agent = pair[0]
    let binding = pair[1]
    let active = scope["grant"] as? String
    let target = scope["question"] as? String
    busy = true
    scope = [:]
    lastAction = ""
    defer { busy = false }
    let result = try await transport.runtime(agent,binding,secret:secret)
    guard !retired else { throw RepositoryRefusal(code:"pair_changed") }
    guard result["agent"] as? String == agent, result["pair"] as? String == binding,
      let name = result["name"] as? String, name.count <= 48, let owner = result["owner"] as? String,
      owner.count <= 48, let stopped = result["stopped"] as? Bool else {
      throw RepositoryRefusal(code:"pair_changed")
    }
    connection = id
    var view: NotebookObject = ["name":name,"owner":owner,"stopped":stopped]
    for k in ["topic","question","posts","follows","grant","until","follow","answer"] { view[k] = result[k] }
    if stopped || result["grant"] == nil {
      scope = view
      return
    }
    let grant = try Wire.id(result,"grant","cm")
    let task: String?
    if send {
      guard submitted?.grant != grant, grant == active, grant == message["grant"] as? String,
        let target, target == result["question"] as? String, target == message["question"] as? String,
        ["auto","ask"].contains(result["follow"] as? String ?? ""), (result["follows"] as? Int ?? 0) > 0
        else { throw RepositoryRefusal(code:"grant_changed") }
      task = target
    } else { task = nil }
    let key = grant+"-"+(task ?? "status")
    let retry = pending[key] != nil
    let operation = pending[key] ?? UUID().uuidString
    pending[key] = operation
    let receipt = try await transport.runtime(agent,binding,secret:secret,grant:grant,
                                             task:task,operation:operation)
    guard !retired else { throw RepositoryRefusal(code:"pair_changed") }
    let status = try Wire.value(receipt,"action","heartbeat|follow|queue|runtime-block")
    guard send != (status == "heartbeat") else { throw RepositoryRefusal(code:"invalid_heartbeat") }
    pending.removeValue(forKey:key)
    if status == "follow" || status == "queue" {
      submitted = (grant,status)
    }
    // A replay can acknowledge a follow that was already counted before
    // this request. Leave its remaining quota to the next status check.
    if status == "follow" {
      if retry { view.removeValue(forKey:"follows") }
      else { view["follows"] = max(0,(result["follows"] as? Int ?? 0)-1) }
    }
    lastAction = submitted?.grant == grant ? submitted?.action ?? status : status
    scope = view
  }
}
