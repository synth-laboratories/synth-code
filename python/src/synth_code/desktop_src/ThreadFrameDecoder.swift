import AppKit
import CryptoKit
import Foundation

/// Pre-decoded `desktop-thread` payload computed off the main thread on a serial background queue.
final class DecodedDesktopThreadFrame: @unchecked Sendable {
  let rawFrame: Object
  let cursor: Int?
  let liveStateDigest: String
  let unchanged: Bool
  let agentsReading: Bool
  let coreEntries: [Desktop.Message]
  let managerEntries: [Desktop.Message]
  let sideThreads: [String: [Desktop.Message]]
  let agents: [Desktop.Agent]
  let openingTitle: String?
  let nativeManagerTranscript: [(role: String, text: String)]
  let automationProjection: AutomationDrawerProjection?

  init(
    rawFrame: Object,
    cursor: Int?,
    liveStateDigest: String,
    unchanged: Bool,
    agentsReading: Bool,
    coreEntries: [Desktop.Message],
    managerEntries: [Desktop.Message],
    sideThreads: [String: [Desktop.Message]],
    agents: [Desktop.Agent],
    openingTitle: String?,
    nativeManagerTranscript: [(role: String, text: String)],
    automationProjection: AutomationDrawerProjection?
  ) {
    self.rawFrame = rawFrame
    self.cursor = cursor
    self.liveStateDigest = liveStateDigest
    self.unchanged = unchanged
    self.agentsReading = agentsReading
    self.coreEntries = coreEntries
    self.managerEntries = managerEntries
    self.sideThreads = sideThreads
    self.agents = agents
    self.openingTitle = openingTitle
    self.nativeManagerTranscript = nativeManagerTranscript
    self.automationProjection = automationProjection
  }
}

/// Off-main-thread serial decoder for `desktop-thread` frames with cursor + live-state change detection.
final class ThreadFrameDecoder: @unchecked Sendable {
  private let queue = DispatchQueue(label: "ai.usesynth.synth-code.desktop-thread-decode", qos: .userInitiated)
  private var lastCursor: Int?
  private var lastDigest: String?
  private var lastDestinationKey: String?

  func reset() {
    queue.async { [self] in
      self.lastCursor = nil
      self.lastDigest = nil
      self.lastDestinationKey = nil
    }
  }

  func decode(
    frame: Object,
    destinationKey: String,
    force: Bool
  ) async -> DecodedDesktopThreadFrame {
    let box = UncheckedFrameBox(frame: frame)
    return await withCheckedContinuation { continuation in
      queue.async { [self] in
        let f = box.frame
        let cursor = f["cursor"] as? Int
        let digest = Self.computeDigest(f)
        let unchanged = !force
          && self.lastDestinationKey == destinationKey
          && self.lastCursor == cursor
          && self.lastDigest == digest
          && cursor != nil
        if unchanged {
          continuation.resume(returning: DecodedDesktopThreadFrame(
            rawFrame: f,
            cursor: cursor,
            liveStateDigest: digest,
            unchanged: true,
            agentsReading: f["agents_reading"] as? Bool == true,
            coreEntries: [],
            managerEntries: [],
            sideThreads: [:],
            agents: [],
            openingTitle: nil,
            nativeManagerTranscript: [],
            automationProjection: nil
          ))
          return
        }

        self.lastDestinationKey = destinationKey
        self.lastCursor = cursor
        self.lastDigest = digest

        let rawItems = f["items"] as? [Object] ?? []
        var coreEntries = [Desktop.Message]()
        var managerEntries = [Desktop.Message]()
        var byRecipient = [String: [Desktop.Message]]()
        var nativeManagerRows = [(role: String, text: String)]()
        coreEntries.reserveCapacity(rawItems.count)

        for row in rawItems {
          guard let recipient = row["recipient"] as? String else { continue }
          if recipient == "manager",
             let role = row["role"] as? String,
             let text = row["text"] as? String,
             ["user", "agent", "activity"].contains(role) {
            nativeManagerRows.append((role: role, text: text))
          }
          guard var msg = Desktop.Message(row) else { continue }
          if recipient == "core" {
            // A research submission records both the pin and the owner message.
            // Combine only the adjacent, identical pair. A stand-alone pin, a
            // follow-up and an earlier checklist keep their own history rows.
            if msg.role == .user, !msg.queued, msg.delivery == nil, msg.sent == nil, msg.whole == nil,
               let prior = coreEntries.last, prior.role == .activity, let pin = prior.plan,
               pin.pinned, !pin.legacy, pin.steps.isEmpty, pin.goal == msg.text,
               prior.inline.isEmpty, prior.results.isEmpty, prior.call == nil, prior.comparison == nil {
              coreEntries.removeLast()
              msg.pinnedGoalRevision = pin.revision
            }
            coreEntries.append(msg)
          } else if recipient == "manager" {
            managerEntries.append(msg)
            byRecipient["manager", default: []].append(msg)
          } else {
            byRecipient[recipient, default: []].append(msg)
          }
        }

        Self.includeEarlierResults(from: f, in: &coreEntries)
        let rawAgents = f["agents"] as? [Object] ?? []
        let agents = rawAgents.compactMap(Desktop.Agent.init)
        var sideIDs = Set<String>(["manager", "side", "visualizer"])
        for row in rawAgents where row["group"] as? String == "side" {
          if let id = row["id"] as? String { sideIDs.insert(id) }
        }
        var sideThreads = [String: [Desktop.Message]]()
        for id in sideIDs {
          sideThreads[id] = byRecipient[id] ?? []
        }

        let opening = f["opening"] as? Object
        let legacy = f["opening"] == nil ? rawItems.first { $0["role"] as? String == "user" } : nil
        let openingTitle = ((opening ?? legacy)?["text"] as? String).flatMap { $0.isEmpty ? nil : $0 }

        let projection: AutomationDrawerProjection?
        if let rawProjection = f["automations_projection"] as? Object,
           let jsonData = try? JSONSerialization.data(withJSONObject: rawProjection) {
          projection = try? AutomationDrawerProjection.decode(from: jsonData)
        } else {
          projection = nil
        }

        continuation.resume(returning: DecodedDesktopThreadFrame(
          rawFrame: f,
          cursor: cursor,
          liveStateDigest: digest,
          unchanged: false,
          agentsReading: f["agents_reading"] as? Bool == true,
          coreEntries: coreEntries,
          managerEntries: managerEntries,
          sideThreads: sideThreads,
          agents: agents,
          openingTitle: openingTitle,
          nativeManagerTranscript: nativeManagerRows,
          automationProjection: projection
        ))
      }
    }
  }

  /// Retain recent measurements above the break without replaying commands or an old turn.
  static func includeEarlierResults(from frame: Object, in entries: inout [Desktop.Message]) {
    guard frame["has_earlier"] as? Bool == true, !entries.isEmpty else { return }
    entries[0].earlierOmitted = true
    guard let cursor = frame["cursor"] as? Int, cursor > 0,
          let rows = frame["earlier_results"] as? [Object], (1...3).contains(rows.count) else { return }
    var jobs = Set(entries.compactMap { $0.comparison?.job })
    let first = entries.compactMap(\.comparisonSequence).min() ?? Int.max
    var prior = 0
    var earlier = [Desktop.Message]()
    for row in rows {
      guard row["recipient"] as? String == "core", row["role"] as? String == "activity",
            let seq = row["seq"] as? Int, seq > prior, seq <= cursor, seq < first,
            let card = row["comparison"] as? Object, let text = row["text"] as? String,
            var message = Desktop.Message(["role": "activity", "seq": seq, "text": text, "comparison": card]),
            let result = message.comparison, jobs.insert(result.job).inserted else { return }
      message.earlierResult = true
      earlier.append(message)
      prior = seq
    }
    entries.insert(contentsOf: earlier, at: 0)
  }

  private static func computeDigest(_ snapshot: Object) -> String {
    // Activity has its own lightweight update, even at the same journal cursor.
    var frame = snapshot
    frame.removeValue(forKey: "stream_activity")
    guard JSONSerialization.isValidJSONObject(frame),
          let data = try? JSONSerialization.data(withJSONObject: frame, options: [.sortedKeys]) else {
      return UUID().uuidString
    }
    return SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
  }
}

private struct UncheckedFrameBox: @unchecked Sendable {
  let frame: Object
}

struct ContextSummaryUsage: Equatable {
  let written, applied, measured, before, after: Int

  init?(_ raw: Any?) {
    guard let value = raw as? Object, let written = strictInt(value["written"]), written > 0,
          let applied = strictInt(value["applied"]), applied > written,
          let measured = strictInt(value["measured"]), measured > applied,
          let before = strictInt(value["estimated_before"]), before > 0,
          let after = strictInt(value["measured_after"]), after > 0 else { return nil }
    self.written = written
    self.applied = applied
    self.measured = measured
    self.before = before
    self.after = after
  }

  var label: String { "Last summary · ≈\(before.formatted()) → \(after.formatted()) tokens" }
}

/// The selected route and Core's per-request counts. A missing measurement is not zero.
struct ContextReading: Equatable {
  let turn: String
  let revision: Int
  let model: String
  let phase: String
  let current: String
  let pending: String?
  let measured: Int?
  let projected: Int?
  let window: Int
  let listed: Int?
  let threshold: Int
  let bytesLimit: Int?
  let percent: Int
  let minimum: Int
  let remaining: Int
  let documents: Int
  let reserved: Int?
  let hidden: Int
  let requested: Bool
  let summarizing: Bool
  let priorSummary: ContextSummaryUsage?
  let summaryLimit: Int?
  let checkpointThrough: Int?

  init?(_ raw: Any?) {
    guard let row = raw as? Object, let turn = row["turn"] as? String, !turn.isEmpty,
          let model = row["model"] as? String, !model.isEmpty, let phase = row["phase"] as? String,
          let current = row["in_use"] as? String,
          let window = strictInt(row["window_tokens"]), window > 0,
          let threshold = strictInt(row["checkpoint_at_tokens"]), (1...window).contains(threshold),
          let percent = strictInt(row["checkpoint_percent"]), (1...100).contains(percent),
          let minimum = strictInt(row["minimum_steps"]), minimum >= 0,
          let remaining = strictInt(row["steps_remaining"]), remaining >= 0 else { return nil }
    // A queued effort and a plain checkpoint have distinct journal guards.
    let pending = row["pending"] as? String
    if let pending {
      guard !pending.isEmpty, row["context_seq"] == nil else { return nil }
    } else {
      guard row["queued_seq"] == nil, row["pending"] == nil || row["pending"] is NSNull else { return nil }
    }
    guard let revision = strictInt(row[pending == nil ? "context_seq" : "queued_seq"]), revision > 0 else { return nil }
    self.turn = turn
    self.revision = revision
    self.model = model
    self.phase = phase
    self.current = current
    self.pending = pending
    self.window = window
    self.threshold = threshold
    self.percent = percent
    self.minimum = minimum
    self.remaining = remaining
    func count(_ key: String) -> Int? {
      guard let n = strictInt(row[key]), n >= 0 else { return nil }
      return n
    }
    measured = count("last_input_tokens")
    projected = count("projected_input_tokens")
    reserved = count("reserved_bytes")
    listed = count("listed_tokens")
    bytesLimit = count("checkpoint_at_bytes")
    documents = count("documents") ?? 0
    hidden = count("hidden_steps") ?? 0
    requested = row["checkpoint_pending"] as? Bool == true
    summarizing = row["summarizing"] as? Bool == true
    priorSummary = ContextSummaryUsage(row["last_summary_usage"])
    summaryLimit = count("summary_bytes_max").flatMap { $0 > 0 ? $0 : nil }
    checkpointThrough = count("checkpoint_through").flatMap { $0 > 0 ? $0 : nil }
  }

  var running: Bool { phase == "running" || phase == "awaiting_approval" }
  var settled: Bool { ["complete", "refused", "cancelled"].contains(phase) }
  var action: Object { ["turn": turn, (pending == nil ? "context_seq" : "queued_seq"): revision] }
  func sameTarget(as other: ContextReading?) -> Bool {
    turn == other?.turn && revision == other?.revision && pending == other?.pending && model == other?.model
  }
  var tokens: Int? { projected ?? measured }
}
