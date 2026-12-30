import CoreFoundation
import Foundation

/// Only an observed receipt identifies the job a button can affect.
struct ComputeSelection: Equatable {
  let job, receipt: String

  static func hex(_ value: Any?, length: Int = 64) -> String? {
    guard let text = value as? String, text.utf8.count == length,
          text.utf8.allSatisfy({ (48...57).contains($0) || (97...102).contains($0) }) else { return nil }
    return text
  }

  static func flag(_ value: Any?) -> Bool? {
    guard let n = value as? NSNumber, CFGetTypeID(n) == CFBooleanGetTypeID() else { return nil }
    return n.boolValue
  }

  init?(_ raw: Object) {
    guard let job = Self.hex(raw["job_id"], length: 32), let receipt = Self.hex(raw["receipt"]) else { return nil }
    self.job = job
    self.receipt = receipt
  }

  var wire: Object { ["job_id": job, "receipt": receipt] }
}

struct ComputeOffer {
  let quote: ComputeBudget
  let fingerprint: String
  let effect, digest: String?
  let ready: Bool

  init?(_ raw: Object, preview: Bool = false) {
    guard let quote = ComputeBudget(raw["quote"]), let fingerprint = ComputeSelection.hex(raw["fingerprint"]) else {
      return nil
    }
    self.quote = quote
    self.fingerprint = fingerprint
    if preview {
      guard raw["effect"] == nil && raw["state"] == nil && raw["digest"] == nil else { return nil }
      effect = nil
      digest = nil
      ready = false
    } else {
      guard let effect = raw["effect"] as? String, effect.hasPrefix("pack-call-"),
            ComputeSelection.hex(String(effect.dropFirst("pack-call-".count)), length: 32) != nil,
            let digest = ComputeSelection.hex(raw["digest"]),
            let state = raw["state"] as? String, ["approval_required", "ready"].contains(state) else { return nil }
      self.effect = effect
      self.digest = digest
      ready = state == "ready"
    }
  }

  var launch: Object? {
    guard ready, let effect, let digest else { return nil }
    return ["effect": effect, "digest": digest, "fingerprint": fingerprint]
  }
}

struct ComputeCheckpoint {
  enum Origin: String { case submitted, worker, collected }
  let origin: Origin
  let identifier, digest: String
  let generation, completed, started, maximum: Int
  let seed: Int?
  let canContinue: Bool

  init?(_ raw: Object) {
    guard let origin = Origin(rawValue: str(raw, "origin")), let digest = ComputeSelection.hex(raw["sha256"]),
          let identifier = raw["run_id"] as? String, !identifier.isEmpty, identifier.count <= 64,
          !identifier.contains(where: \.isNewline),
          let generation = strictInt(raw["generation"]), generation >= 0,
          let completed = strictInt(raw["completed"]), let started = strictInt(raw["started"]),
          let maximum = strictInt(raw["maximum"]), maximum > 0, completed >= 0, completed <= started, started <= maximum,
          let canContinue = ComputeSelection.flag(raw["can_continue"]),
          !canContinue || (origin == .collected && started < maximum) else { return nil }
    let seed = strictInt(raw["last_seed"])
    guard (completed == 0 && raw["last_seed"] is NSNull) || (completed > 0 && seed != nil) else { return nil }
    self.origin = origin
    self.identifier = identifier
    self.digest = digest
    self.generation = generation
    self.completed = completed
    self.started = started
    self.maximum = maximum
    self.seed = seed
    self.canContinue = canContinue
  }

  var title: String {
    switch origin {
    case .submitted: "Submitted checkpoint"
    case .worker: "Worker progress"
    case .collected: "Saved checkpoint"
    }
  }
}

struct ComputeJob {
  enum Phase: String { case sending, uncertain = "in_doubt", active, finished, absent = "not_started", lost }
  enum Machine: String { case owned = "not_rented", held, released, uncertain = "in_doubt" }
  enum Inventory: String { case pending, verified, legacy, changed }
  struct Output {
    let name, digest: String
    let bytes: Int
    init?(_ row: Object) {
      guard let name = row["name"] as? String, !name.isEmpty, name.count <= 512, !name.contains(where: \.isNewline),
            let digest = ComputeSelection.hex(row["sha256"]), let bytes = strictInt(row["bytes"]),
            (0...16_777_216).contains(bytes) else { return nil }
      self.name = name
      self.digest = digest
      self.bytes = bytes
    }
  }

  let selection: ComputeSelection
  let fingerprint, status: String
  let quote: ComputeBudget
  let phase: Phase
  let machine: Machine
  let inventory: Inventory
  let checkpoint: ComputeCheckpoint?
  let outputs: [Output]
  let portable, reproducible, collected: Bool
  let elapsed, exitCode: Int?
  let started: Date?

  init?(_ raw: Object) {
    guard let selection = ComputeSelection(raw), let fingerprint = ComputeSelection.hex(raw["fingerprint"]),
          let quote = ComputeBudget(raw["quote"]), str(raw, "host") == quote.host, str(raw, "name") == quote.name,
          let status = raw["status"] as? String,
          let phase = Phase(rawValue: str(raw, "phase")), let machine = Machine(rawValue: str(raw, "machine")),
          let inventory = Inventory(rawValue: str(raw, "inventory")),
          let portable = ComputeSelection.flag(raw["portable"]), let collected = ComputeSelection.flag(raw["collected"]),
          let reproducible = ComputeSelection.flag(raw["reproducible"]),
          let rows = raw["outputs"] as? [Object], rows.count <= quote.outputs,
          raw["charged"] is NSNull, raw["queue_position"] is NSNull else { return nil }
    let outputs = rows.compactMap(Output.init)
    let checkpoint = (raw["checkpoint"] as? Object).flatMap(ComputeCheckpoint.init)
    let settled = machine == .owned || machine == .released
    guard outputs.count == rows.count, Set(outputs.map(\.name)).count == outputs.count,
          outputs.reduce(0, { $0 + $1.bytes }) <= 16_777_216,
          collected == (inventory != .pending), !collected || phase == .finished,
          outputs.isEmpty || inventory == .verified || inventory == .legacy,
          raw["checkpoint"] is NSNull || (portable && checkpoint != nil),
          checkpoint?.origin != .worker || phase == .active,
          checkpoint?.origin != .collected || inventory == .verified,
          checkpoint?.canContinue != true || (settled && ["cancelled", "failed", "timed_out"].contains(status)),
          !reproducible || (!portable && inventory == .verified && status == "succeeded" && settled) else { return nil }
    switch phase {
    case .active: guard ["starting", "running"].contains(status) else { return nil }
    case .finished: guard ["succeeded", "cancelled", "timed_out", "failed"].contains(status) else { return nil }
    case .sending, .uncertain, .absent, .lost: break
    }
    let elapsed = strictInt(raw["elapsed_seconds"])
    let code = strictInt(raw["exit_code"])
    guard raw["elapsed_seconds"] is NSNull || (elapsed ?? -1) >= 0,
          raw["exit_code"] is NSNull || code != nil else { return nil }
    if raw["started_at"] is NSNull { started = nil }
    else {
      guard let time = raw["started_at"] as? NSNumber, CFGetTypeID(time) != CFBooleanGetTypeID(),
            time.doubleValue.isFinite, (0...253_402_300_799).contains(time.doubleValue) else { return nil }
      started = Date(timeIntervalSince1970: time.doubleValue)
    }
    self.selection = selection
    self.fingerprint = fingerprint
    self.quote = quote
    self.phase = phase
    self.machine = machine
    self.inventory = inventory
    self.status = status
    self.checkpoint = checkpoint
    self.outputs = outputs
    self.portable = portable
    self.reproducible = reproducible
    self.collected = collected
    self.elapsed = elapsed
    self.exitCode = code
  }

  var title: String {
    switch phase {
    case .sending: "Submitting job"
    case .uncertain: "Launch unconfirmed"
    case .lost: "Worker lost"
    case .absent: "Job did not start"
    case .active: status == "starting" ? "Waiting for worker" : "Experiment running"
    case .finished:
      switch status {
      case "succeeded": collected ? "Results collected" : "Results available"
      case "cancelled": "Run cancelled"
      case "timed_out": "Time limit reached"
      default: "Worker failed"
      }
    }
  }

  /// Full digests leave the pane only on explicit copy. No command, account or file content is included.
  var receiptText: String? {
    var record: Object = [
      "job_id": selection.job, "receipt_sha256": selection.receipt, "job_sha256": fingerprint,
      "name": quote.name, "phase": phase.rawValue, "status": status, "machine": machine.rawValue,
      "inventory": inventory.rawValue, "cost_unit": quote.unit.rawValue, "cost_charged": NSNull(),
      "outputs": outputs.map { ["name": $0.name, "bytes": $0.bytes, "sha256": $0.digest] as Object },
    ]
    record["cost_limit"] = quote.limit
    record["cost_at_most"] = quote.maximum
    if let checkpoint {
      record["checkpoint"] = [
        "origin": checkpoint.origin.rawValue, "journal_sha256": checkpoint.digest, "run_id": checkpoint.identifier,
        "completed": checkpoint.completed, "started": checkpoint.started, "maximum": checkpoint.maximum,
      ] as Object
    }
    guard let data = try? JSONSerialization.data(withJSONObject: record, options: [.prettyPrinted, .sortedKeys]) else {
      return nil
    }
    return String(data: data, encoding: .utf8)
  }

  var open: Bool { [.active, .uncertain, .sending].contains(phase) }
  var unusedRental: Bool { phase == .absent && (machine == .held || machine == .uncertain) }
  var needsCollection: Bool { phase == .finished && (!collected || machine == .held || machine == .uncertain) }
}
