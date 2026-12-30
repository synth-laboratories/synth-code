#if SYNTH_REPOSITORY_QUALIFICATION
// Isolated loopback build only. Script the same transfer methods as the UI
// using explicit evidence files. Neither secret verifier nor staged bytes
// appear in a command argument, transcript or reply.
import Foundation
import Darwin

@MainActor
enum NotebookRepositoryQualification {
  static func run(_ service: NotebookService) -> Never {
    Task { @MainActor in
      guard let site = NotebookRepositorySite.installed else { exit(1) }
      var session = NotebookRepositorySession(service,site)
      var displayed = NotebookObject()
      while let line = readLine() {
        do {
          guard line.utf8.count <= 8192 else { throw RepositoryRefusal(code:"request_too_large") }
          let request = try NotebookRepositoryWire.json(Data(line.utf8))
          let reply: NotebookObject
          switch request["command"] as? String {
          case "prepare":
            guard let path = request["source"] as? String, let folder = request["folder"] as? String,
              let digest = request["archive_sha256"] as? String else {
              throw RepositoryRefusal(code:"missing_selection")
            }
            session = NotebookRepositorySession(service,site)
            displayed = [:]
            reply = try await session.select(path,project:request["project"] as? String ?? "",folder:folder,digest:digest)
          case "begin":
            reply = ["url":try await session.begin().absoluteString]
          case "status":
            displayed = try await session.check()
            reply = displayed
          case "send":
            guard let agreed = request["agreed"] as? String else { throw RepositoryRefusal(code:"confirmation_changed") }
            var checkpoints = [Int]()
            let result = try await session.send(displayed,agreed:agreed) { current,_ in checkpoints.append(current) }
            reply = ["result":result,"checkpoints":checkpoints]
          case "cancel":
            try await session.cancel()
            reply = ["cancelled":true]
          case "receive":
            guard let path = request["url"] as? String, let url = URL(string:path) else {
              throw RepositoryRefusal(code:"invalid_public_link")
            }
            let pin = try NotebookPublicRevision(url)
            if let destination = request["destination"] as? String {
              reply = try await session.receive(pin,destination:destination)
            } else { reply = ["cancelled":true] }
          case "snapshot","receipt":
            var params = request
            params["action"] = request["command"]
            reply = try await session.offline(params)
          default: throw RepositoryRefusal(code:"unsupported_operation")
          }
          write(reply)
        } catch {
          write((error as? RepositoryRefusal)?.reply ?? ["error":"transfer_interrupted"])
        }
      }
      exit(0)
    }
    dispatchMain()
  }

  private static func write(_ value: NotebookObject) {
    guard let bytes = try? JSONSerialization.data(withJSONObject:value,options:.sortedKeys),
      bytes.count <= 48*1024*1024 else { exit(1) }
    FileHandle.standardOutput.write(bytes)
    FileHandle.standardOutput.write(Data([10]))
  }
}
#endif
