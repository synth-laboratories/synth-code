// One user-selected export per transfer. The browser
// approves publication. A desktop transfer cannot call the publish endpoint.
import Foundation

@MainActor
final class NotebookRepositorySession {
  private typealias Wire = NotebookRepositoryWire
  private let service: NotebookService
  private let transport: NotebookRepositoryTransport
  private var pair = ""
  private var proof = ""
  private var binding = ""
  private var target = ""
  private var byline = ""
  private var release = ""
  private var approved = false
  private var selected: NotebookObject = [:]
  private var source = ""
  private var project = ""
  private var upstream = ""
  private(set) var lastReceipt: NotebookObject?
  private(set) var browser: URL?

  init(_ service: NotebookService, _ site: NotebookRepositorySite) {
    self.service = service
    transport = NotebookRepositoryTransport(site:site)
  }

  func offline(_ request: NotebookObject) async throws -> NotebookObject {
    let service = service
    return try await NotebookService.background(request) { try service.repository($0) }
  }

  private func same(_ response: NotebookObject) -> Bool {
    guard let count = selected["total"] as? Int, count == response["total"] as? Int else { return false }
    return ["manifest_sha256","archive_sha256","package_revision"].allSatisfy { key in
      guard let hash = selected[key] as? String else { return false }
      return hash == response[key] as? String
    }
  }

  private func resetTransfer() {
    pair = ""
    proof = ""
    binding = ""
    target = ""
    byline = ""
    release = ""
    approved = false
    selected = [:]
    source = ""
    project = ""
    upstream = ""
    browser = nil
    lastReceipt = nil
  }

  func select(_ path: String, project: String, folder: String, digest: String) async throws -> NotebookObject {
    guard pair.isEmpty else { throw RepositoryRefusal(code:"transfer_in_progress") }
    resetTransfer()
    let value = try await offline(["action":"selection","source":path,"project_id":project,"project":folder])
    guard let item = value["selection"] as? NotebookObject, let count = item["total"] as? Int,
      count > 0, count <= Wire.archiveLimit, digest == item["archive_sha256"] as? String,
      let parent = value["upstream"] as? String, parent.isEmpty || Wire.match(parent,"rev_[0-9a-f]{32}") else {
      throw RepositoryRefusal(code:"export_changed")
    }
    source = path
    self.project = folder
    upstream = parent
    selected = item
    return value
  }

  func begin() async throws -> URL {
    guard pair.isEmpty, !selected.isEmpty else { throw RepositoryRefusal(code:"export_required") }
    let created = try await transport.json("/pairs","POST",selected)
    let id = try Wire.id(created,"id","pair")
    let secret = try Wire.id(created,"verifier","handoff")
    let parent = upstream.isEmpty ? "" : "&fork=" + upstream
    guard let url = URL(string:transport.site.web+"/repository/publish?pair="+id+parent) else {
      throw RepositoryRefusal(code:"invalid_pair")
    }
    pair = id
    proof = secret
    browser = url
    return url
  }

  // Only public display fields and opaque IDs leave the native client.
  // The binding and verifier stay out of URLs, projects and local receipts.
  func check() async throws -> NotebookObject {
    guard !proof.isEmpty, !pair.isEmpty else { throw RepositoryRefusal(code:"pair_required") }
    let result = try await transport.json("/transfers/"+pair,proof:proof)
    guard same(result), result["id"] as? String == pair else {
      throw RepositoryRefusal(code:"selection_changed")
    }
    if result["status"] is NSNull, binding.isEmpty { return ["state":"waiting"] }
    guard let status = result["status"] as? NotebookObject,
      let upload = status["upload"] as? NotebookObject, same(upload), upload["request"] as? String == pair,
      let author = result["author"] as? NotebookObject, let destination = result["target"] as? NotebookObject,
      let name = author["name"] as? String, (1...80).contains(name.count),
      let total = selected["total"] as? Int, let bytes = upload["received"] as? Int,
      (0...total).contains(bytes), let state = upload["state"] as? String,
      ["uploading","staged","reviewed","committed"].contains(state) else {
      throw RepositoryRefusal(code:"transfer_unavailable")
    }
    let next = try Wire.digest(result,"binding")
    let repository = try Wire.id(destination,"id","repo")
    let publisher = try Wire.id(author,"id","pub")
    let candidate = try Wire.id(upload,"candidate","rev")
    let handle = try Wire.value(author,"handle","[a-z0-9-]{2,48}")
    let slug = try Wire.value(destination,"slug","[a-z0-9-]{2,48}")
    guard upload["byline"] as? String == publisher, upload["repository_id"] as? String == repository,
      binding.isEmpty || (binding == next && target == repository && byline == publisher && release == candidate)
    else { throw RepositoryRefusal(code:"account_or_target_changed") }
    if let receipt = status["receipt"] as? NotebookObject {
      guard approved, state == "committed", bytes == total, receipt["release_id"] as? String == release,
        receipt["publisher_id"] as? String == byline, receipt["repository_id"] as? String == target,
        receipt["approval"] as? String == upload["approval"] as? String,
        same(receipt.merging(["total":total]) { old,_ in old }) else {
        throw RepositoryRefusal(code:"receipt_changed")
      }
      let value = try await offline(["action":"record","receipt":receipt])
      lastReceipt = value["receipt"] as? NotebookObject
      guard let path = lastReceipt?["link"] as? String else { throw RepositoryRefusal(code:"receipt_missing") }
      browser = URL(string:transport.site.web+path)
      proof = ""
      pair = ""
      selected = [:]
      source = ""
      return ["state":"committed","receipt":receipt]
    }
    guard destination["owner_id"] as? String == publisher, let parent = destination["upstream"] as? String,
      upstream.isEmpty || parent == upstream,
      let version = destination["versions"] as? Int, let previous = destination["head"] as? String,
      previous == upload["expected_head"] as? String, state != "committed" else {
      throw RepositoryRefusal(code:"account_or_target_changed")
    }
    target = repository
    byline = publisher
    release = candidate
    binding = next
    return ["state":state,"name":name,"handle":handle,"slug":slug,"publisher":publisher,
      "repository":repository,"head":previous,"version":version+1,"parent":parent,
      "received":bytes,"total":total,"candidate":candidate]
  }

  // Explicit approval applies only to the target shown to the owner. Retry
  // obtains the next authoritative offset before reading the selected file.
  func send(_ displayed: NotebookObject, agreed: String, progress: (Int,Int) -> Void) async throws -> NotebookObject {
    let current = try await check()
    for key in ["publisher","repository","head","slug","name","handle","parent","candidate"] {
      guard let confirmed = displayed[key] as? String, confirmed == current[key] as? String else {
        throw RepositoryRefusal(code:"confirmation_changed")
      }
    }
    guard current["state"] as? String == "uploading", !binding.isEmpty,
      let total = current["total"] as? Int, var offset = current["received"] as? Int else {
      throw RepositoryRefusal(code:"transfer_unavailable")
    }
    let local = try await offline(["action":"selection","source":source,"expected":selected,
      "project":project,"agreed":agreed])
    guard let base64 = local["bytes"] as? String, let bytes = Data(base64Encoded:base64),
      bytes.count == total, Wire.hash(bytes) == selected["archive_sha256"] as? String else {
      throw RepositoryRefusal(code:"export_changed")
    }
    try Task.checkCancellation()
    approved = true
    progress(offset,total)
    while offset < total {
      try Task.checkCancellation()
      let end = min(offset+Wire.partLimit,total)
      let part = bytes.subdata(in:offset..<end)
      let response = try await transport.part("/transfers/"+pair+"/parts/"+String(offset),
        bytes:part,proof:proof,binding:binding)
      guard same(response), response["request"] as? String == pair,
        response["byline"] as? String == byline, response["repository_id"] as? String == target,
        response["candidate"] as? String == release, response["received"] as? Int == end else {
        throw RepositoryRefusal(code:"upload_checkpoint_changed")
      }
      offset = end
      progress(offset,total)
    }
    return try await check()
  }

  func cancel() async throws {
    if !pair.isEmpty && !proof.isEmpty {
      _ = try await transport.json("/transfers/"+pair,"DELETE",proof:proof)
    }
    resetTransfer()
  }

  // A link never supplies a disk path. The destination is obtained from a
  // separate native selection before fetching even public data.
  func receive(_ link: NotebookPublicRevision, destination: String) async throws -> NotebookObject {
    guard !destination.isEmpty, destination.hasPrefix("/"), !FileManager.default.fileExists(atPath:destination)
    else { throw RepositoryRefusal(code:"new_destination_required") }
    let page = try await transport.json("/releases/"+link.revision)
    guard let result = page["result"] as? NotebookObject,
      result["id"] as? String == link.revision, result["repository_id"] as? String == link.repository,
      let report = result["report"] as? NotebookObject, report["manifest_sha256"] as? String == link.manifest,
      let rights = report["rights"] as? NotebookObject, rights["download"] as? Bool == true,
      rights["view"] as? Bool == true, let total = result["archive_size"] as? Int,
      (1...Wire.archiveLimit).contains(total) else { throw RepositoryRefusal(code:"release_unavailable_or_changed") }
    let pin: NotebookObject = ["repository_id":link.repository,"release_id":link.revision,
      "manifest_sha256":link.manifest,"package_revision":try Wire.digest(report,"package_revision"),
      "archive_sha256":try Wire.digest(report,"archive_sha256")]
    let data = try await transport.archive(link,pin,total:total)
    let decision = try await transport.json("/authority/"+link.revision)
    guard decision["available"] as? Bool == true, decision["manifest_sha256"] as? String == link.manifest,
      decision["repository_id"] as? String == link.repository, decision["release_id"] as? String == link.revision else {
      throw RepositoryRefusal(code:"revision_unavailable")
    }
    try Task.checkCancellation()
    let name = "repository-"+UUID().uuidString+".zip"
    let temporary = service.owner.appendingPathComponent(name)
    try data.write(to:temporary,options:.withoutOverwriting)
    defer { try? FileManager.default.removeItem(at:temporary) }
    return try await offline(["action":"receive","temporary":name,"pin":pin,"destination":destination])
  }
}
