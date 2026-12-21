import AVFoundation
import AppKit
import Carbon.HIToolbox

/// Carbon reserves a single shortcut and reports conflicts without monitoring keystrokes.
final class Shortcut {
  private var hotKey: EventHotKeyRef?
  private var handler: EventHandlerRef?
  private let callback: () -> Void

  enum Choice: String, CaseIterable {
    case space = "⌃⌥Space"
    case letter = "⌃⇧A"
    case alternate = "⌥⇧S"
    case manager = "⌃⇧M"
    case optionManager = "⌃⌥M"

    var key: (UInt32, UInt32) {
      switch self {
      case .space: return (UInt32(kVK_Space), UInt32(controlKey | optionKey))
      case .letter: return (UInt32(kVK_ANSI_A), UInt32(controlKey | shiftKey))
      case .manager: return (UInt32(kVK_ANSI_M), UInt32(controlKey | shiftKey))
      case .optionManager: return (UInt32(kVK_ANSI_M), UInt32(controlKey | optionKey))
      case .alternate: return (UInt32(kVK_ANSI_S), UInt32(optionKey | shiftKey))
      }
    }

    // A key event delivered directly to the panel can bypass Carbon registration.
    func matches(_ event: NSEvent) -> Bool {
      let flags = event.modifierFlags
      guard event.type == .keyDown, UInt32(event.keyCode) == key.0,
        !flags.contains(.command)
      else { return false }
      var modifiers: UInt32 = 0
      if flags.contains(.control) { modifiers |= UInt32(controlKey) }
      if flags.contains(.option) { modifiers |= UInt32(optionKey) }
      if flags.contains(.shift) { modifiers |= UInt32(shiftKey) }
      return modifiers == key.1
    }
  }

  init(callback: @escaping () -> Void) {
    self.callback = callback
  }

  func register(_ choice: Choice) throws {
    if handler == nil {
      var event = EventTypeSpec(
        eventClass: OSType(kEventClassKeyboard), eventKind: UInt32(kEventHotKeyPressed))
      let state = Unmanaged.passUnretained(self).toOpaque()
      let result = InstallEventHandler(
        GetApplicationEventTarget(),
        { _, event, state in
          guard let state, let event else { return OSStatus(eventNotHandledErr) }
          var id = EventHotKeyID()
          let status = GetEventParameter(
            event, EventParamName(kEventParamDirectObject),
            EventParamType(typeEventHotKeyID), nil,
            MemoryLayout<EventHotKeyID>.size, nil, &id)
          guard status == noErr, id.signature == 0x5341_474C else {
            return OSStatus(eventNotHandledErr)
          }
          Unmanaged<Shortcut>.fromOpaque(state).takeUnretainedValue().callback()
          return noErr
        }, 1, &event, state, &handler)
      guard result == noErr else { throw Refusal("shortcut_unavailable") }
    }
    var replacement: EventHotKeyRef?
    let (key, modifiers) = choice.key
    let slot = UInt32(Choice.allCases.firstIndex(of: choice) ?? 0) + 1
    let identifier = EventHotKeyID(signature: 0x5341_474C, id: slot)
    // Carbon accepts a shared registration even when an exclusive owner blocks delivery.
    // Acquire the new shortcut before releasing the last working one.
    let status = RegisterEventHotKey(
      key, modifiers, identifier, GetApplicationEventTarget(), OptionBits(kEventHotKeyExclusive),
      &replacement)
    guard status == noErr, let replacement else { throw Refusal("shortcut_in_use") }
    if let hotKey { UnregisterEventHotKey(hotKey) }
    hotKey = replacement
  }

  deinit {
    if let hotKey { UnregisterEventHotKey(hotKey) }
    if let handler { RemoveEventHandler(handler) }
  }
}

/// A single gesture owns one bounded block of audio. The tap never touches the
/// UI, disk, or model pipe. The lock separates its writer from transcript snapshots.
final class SpeechSamples: @unchecked Sendable {
  let rate: Int
  private let lock = NSLock()
  private var mono: [Float]
  private var count = 0

  init(rate: Int) throws {
    guard (8000...192000).contains(rate) else { throw Refusal("invalid_audio_rate") }
    self.rate = rate
    mono = Array(repeating: 0, count: rate * 55)
  }

  func append(_ buffer: AVAudioPCMBuffer) -> CGFloat {
    guard let samples = buffer.floatChannelData?[0], buffer.stride > 0 else { return 0 }
    lock.lock()
    defer { lock.unlock() }
    let frames = min(Int(buffer.frameLength), mono.count - count)
    guard frames > 0 else { return 0 }
    var peak: Float = 0
    for index in 0..<frames {
      let sample = samples[index * buffer.stride]
      mono[count + index] = sample
      peak = max(peak, abs(sample))
    }
    count += frames
    return CGFloat(min(1, peak * 4))
  }

  func snapshot() -> Data {
    lock.lock()
    defer { lock.unlock() }
    return mono.withUnsafeBytes { Data($0.prefix(count * MemoryLayout<Float>.size)) }
  }

  func clear() {
    lock.lock()
    defer { lock.unlock() }
    if count > 0 {
      mono.replaceSubrange(0..<count, with: repeatElement(0, count: count))
      count = 0
    }
  }
}

@MainActor
final class Dictation {
  enum Phase: Equatable { case idle, requesting, recording, transcribing }

  var update: (Phase, String) -> Void = { _, _ in }
  var complete: (String, Bool) -> Void = { _, _ in }
  var partial: (String) -> Void = { _ in }
  var amplitude: (CGFloat) -> Void = { _ in }
  private(set) var phase: Phase = .idle
  private let model = LocalModel(.speech)
  private var capture: AVAudioEngine?
  private var tapInstalled = false
  private var samples: SpeechSamples?
  private var generation = UUID()
  private var deadline: Task<Void, Never>?
  private var preview: Task<Void, Never>?
  private var previewInFlight = false
  private var language = ""

  private func show(_ stage: Phase, _ label: String) {
    phase = stage
    update(stage, label)
  }

  // Inspecting an installation never prompts for microphone access.
  var availability: String {
    guard model.installed else { return "Whisper unavailable · text available" }
    switch AVCaptureDevice.authorizationStatus(for: .audio) {
    case .denied, .restricted: return "Microphone denied · text available"
    case .notDetermined: return "Microphone permission pending · text available"
    case .authorized: return "Local Whisper · editable draft"
    @unknown default: return "Microphone unknown · text available"
    }
  }

  func start() {
    guard phase == .idle else { return }
    guard model.installed else {
      show(.idle, "Whisper unavailable · text available")
      return
    }
    let id = UUID()
    generation = id
    show(.requesting, "Microphone permission")
    Task { [weak self] in
      guard let self, id == self.generation else { return }
      let allowed = await AVCaptureDevice.requestAccess(for: .audio)
      guard id == self.generation else { return }
      guard allowed else {
        self.cancel("Microphone denied · text available")
        return
      }
      do { try self.listen(id) } catch { self.cancel("Audio unavailable · text available") }
    }
  }

  private func listen(_ id: UUID) throws {
    guard id == generation, AVCaptureDevice.authorizationStatus(for: .audio) == .authorized
    else { throw Refusal("microphone_unavailable") }
    let audio = AVAudioEngine()
    let node = audio.inputNode
    let format = node.outputFormat(forBus: 0)
    guard format.channelCount > 0, format.commonFormat == .pcmFormatFloat32,
      let rate = Int(exactly: format.sampleRate)
    else { throw Refusal("invalid_audio_format") }
    let samples = try SpeechSamples(rate: rate)
    self.samples = samples
    language = Locale.current.language.languageCode?.identifier ?? ""
    model.warm()
    node.installTap(onBus: 0, bufferSize: 1024, format: format) { [weak self] buffer, _ in
      let level = samples.append(buffer)
      Task { @MainActor in
        guard let self, self.generation == id, self.phase == .recording else { return }
        self.amplitude(level)
      }
    }
    tapInstalled = true
    capture = audio
    do {
      audio.prepare()
      try audio.start()
    } catch {
      endCapture()
      throw error
    }
    show(.recording, "Recording · local Whisper")
    deadline = Task { [weak self] in
      do { try await Task.sleep(nanoseconds: 55_000_000_000) } catch { return }
      if let self, id == self.generation { self.finish() }
    }
    preview = Task { [weak self] in
      while let self, id == self.generation && self.phase == .recording {
        do { try await Task.sleep(nanoseconds: 2_500_000_000) } catch { return }
        guard id == self.generation, self.phase == .recording else { return }
        self.previewInFlight = true
        defer {
          if id == self.generation { self.previewInFlight = false }
        }
        do {
          let text = try await self.model.transcribe(samples.snapshot(), rate: rate, language: self.language)
          guard id == self.generation, self.phase == .recording else { return }
          if !text.isEmpty { self.partial(text) }
        } catch { return }
      }
    }
  }

  private func endCapture() {
    deadline?.cancel()
    deadline = nil
    guard let engine = capture else {
      tapInstalled = false
      return
    }
    capture = nil
    if tapInstalled {
      tapInstalled = false
      engine.inputNode.removeTap(onBus: 0)
    }
    if engine.isRunning {
      engine.stop()
    }
    engine.reset()
  }

  func finish(sendToManager: Bool = false) {
    guard phase == .recording, let samples else { return }
    endCapture()
    self.samples = nil
    let id = generation
    let prior = preview
    if !previewInFlight { prior?.cancel() }
    preview = nil
    show(.transcribing, "Transcribing · microphone off")
    Task { [weak self] in
      // A preview cannot advance the draft. Let an in-flight frame finish first.
      await prior?.value
      guard let self, id == self.generation, self.phase == .transcribing else { return }
      do {
        let audio = samples.snapshot()
        samples.clear()
        let text = try await self.model.transcribe(audio, rate: samples.rate, language: self.language)
        guard id == self.generation, self.phase == .transcribing else { return }
        guard !text.isEmpty else {
          self.show(.idle, "No speech detected · draft unchanged")
          return
        }
        self.show(.idle, "Editable draft")
        self.complete(text, sendToManager)
      } catch {
        samples.clear()
        if id == self.generation { self.cancel("Whisper unavailable · draft unchanged") }
      }
    }
  }

  func cancel(_ label: String = "Microphone off") {
    guard phase != .idle || capture != nil || tapInstalled || samples != nil || preview != nil
      || deadline != nil
    else { return }
    generation = UUID()
    endCapture()
    preview?.cancel()
    preview = nil
    previewInFlight = false
    samples?.clear()
    samples = nil
    model.stop()
    show(.idle, label)
  }
}

/// Immutable target identity captured when dictation starts so focus switches
/// or display moves cannot silently retarget or drop an in-flight transcript.
struct DictationTargetBinding: Equatable {
  let sessionID: String
  let destination: Destination?
  let delivery: String
  let targetRevision: String?
  let voiceTarget: ManagerVoiceTarget?
  let desktopSurface: Bool

  func matches(
    sessionID: String, destination: Destination?, delivery: String,
    targetRevision: String?, voiceTarget: ManagerVoiceTarget?
  ) -> Bool {
    guard self.sessionID == sessionID, self.destination == destination,
      self.delivery == delivery, self.targetRevision == targetRevision
    else { return false }
    return self.voiceTarget.map { $0 == voiceTarget } ?? true
  }
}

/// Coordinates mid-dictation focus resign, display move, and completion routing.
struct DictationFocusGuard: Equatable {
  static let lockedStatus = "Focus switched · target locked"
  static let pausedStatus = "Focus switched · capture paused"
  static let targetChangedStatus = "Target changed · Draft kept"

  enum FocusResignPolicy: Equatable { case preserveTarget, pauseCapture }
  enum FocusResignOutcome: Equatable {
    case ignored, preserved(status: String), pauseCapture(status: String)
  }
  enum DeliveryDecision: Equatable {
    case applyToActiveDraft(autoSend: Bool)
    case parkForOriginalTarget(destination: Destination?, delivery: String, status: String)
    case dropEmpty
  }

  private(set) var binding: DictationTargetBinding?
  private(set) var focusResignedMidCapture = false
  private(set) var displayMovedMidCapture = false

  mutating func begin(_ binding: DictationTargetBinding) {
    self.binding = binding; focusResignedMidCapture = false; displayMovedMidCapture = false
  }

  mutating func handleFocusResign(
    phase: Dictation.Phase, policy: FocusResignPolicy
  ) -> FocusResignOutcome {
    guard phase != .idle, binding != nil else { return .ignored }
    focusResignedMidCapture = true
    return (policy == .pauseCapture && phase == .recording)
      ? .pauseCapture(status: Self.pausedStatus) : .preserved(status: Self.lockedStatus)
  }

  mutating func handleDisplayChange(phase: Dictation.Phase) -> Bool {
    guard phase != .idle, binding != nil else { return false }
    displayMovedMidCapture = true
    return true
  }

  mutating func finish(
    text: String, sendToManager: Bool, existingDraftEmpty: Bool,
    currentSessionID: String, currentDestination: Destination?, currentDelivery: String,
    currentTargetRevision: String?, currentVoiceTarget: ManagerVoiceTarget?
  ) -> DeliveryDecision {
    defer { reset() }
    guard !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return .dropEmpty }
    guard let locked = binding else { return .applyToActiveDraft(autoSend: false) }
    if locked.matches(
      sessionID: currentSessionID, destination: currentDestination, delivery: currentDelivery,
      targetRevision: currentTargetRevision, voiceTarget: currentVoiceTarget)
    {
      return .applyToActiveDraft(
        autoSend: sendToManager && existingDraftEmpty && locked.voiceTarget != nil)
    }
    return .parkForOriginalTarget(
      destination: locked.destination, delivery: locked.delivery, status: Self.targetChangedStatus)
  }

  mutating func reset() {
    binding = nil; focusResignedMidCapture = false; displayMovedMidCapture = false
  }
}
