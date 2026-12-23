import Foundation

/// Why the answer to a written call could not be fetched. The call may still have been applied.
enum BlockFetchFailure: BlockRefusal {
  /// The runtime, or the pipe to it, refused the request under this code.
  case refused(code: String)
  case broken(cause: String)

  init(_ error: Error) {
    if let refusal = error as? Refusal {
      self = .refused(code: refusal.code)
    } else {
      self = .broken(cause: String(describing: error))
    }
  }

  var code: String {
    switch self {
    case .refused(let code): return code
    case .broken: return "snapshot_request_broken"
    }
  }

  var label: String { "Not confirmed" }

  var cause: String {
    switch self {
    case .refused(let code): return "Not refreshed · " + humanLabel(code)
    case .broken: return "Not refreshed · no usable answer"
    }
  }
}

/// Fetches the answers to written calls. No event announces them, so each call has to ask.
/// Many quick calls share one request in flight and one more after it.
@MainActor
final class BlockAnswerFetch {
  typealias Request = @MainActor () async throws -> Void

  private enum State: Equatable {
    case idle
    case asking(Int)
    /// A call was written after this request began, so its reply may not cover that call.
    case askingThenAgain(Int)
    case stopped
  }

  private let request: Request
  private let arrived: () -> Void
  private let failed: (BlockFetchFailure) -> Void
  private var state = State.idle
  private var started = 0
  private var deadline: DispatchWorkItem?

  init(
    request: @escaping Request, arrived: @escaping () -> Void, failed: @escaping (BlockFetchFailure) -> Void
  ) {
    self.request = request
    self.arrived = arrived
    self.failed = failed
  }

  func ask() {
    switch state {
    case .idle: start()
    case .asking(let number): state = .askingThenAgain(number)
    case .askingThenAgain, .stopped: break
    }
  }

  func stop() {
    deadline?.cancel()
    state = .stopped
  }

  private func start() {
    started += 1
    let number = started
    state = .asking(number)
    Task { [weak self, request] in
      do {
        try await request()
        self?.finish(number, nil)
      } catch {
        self?.finish(number, BlockFetchFailure(error))
      }
    }
    // The push pipe never gives up on a lost reply, and later calls must not wait behind one.
    // The panel says "Not confirmed" by itself at the same moment.
    let item = DispatchWorkItem { [weak self] in MainActor.assumeIsolated { self?.close(number) } }
    deadline?.cancel()
    deadline = item
    DispatchQueue.main.asyncAfter(deadline: .now() + BlockPanelModel.replyWait, execute: item)
  }

  private func finish(_ number: Int, _ failure: BlockFetchFailure?) {
    guard state != .stopped else { return }
    if let failure {
      // The next request covers the same calls, so only the last one reports.
      if state == .asking(number) { failed(failure) }
    } else {
      arrived()
    }
    close(number)
  }

  /// Does nothing for a request that was already given up.
  private func close(_ number: Int) {
    switch state {
    case .asking(number):
      deadline?.cancel()
      state = .idle
    case .askingThenAgain(number): start()
    case .idle, .asking, .askingThenAgain, .stopped: break
    }
  }
}

extension Runtime {
  /// The runtime applies the written calls and saves the panels in `paths` before it replies.
  func savePanels(in paths: VisualPanelBridgePaths) async throws {
    let reply = try await request("snapshot", ["surface": "floating"])
    guard VisualPanelBridgePaths.attached(reply, to: destination) == paths else {
      throw Refusal("panels_unavailable")
    }
  }
}
