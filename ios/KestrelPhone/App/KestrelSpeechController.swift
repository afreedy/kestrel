#if os(iOS)
@preconcurrency import AVFoundation
import Foundation
@preconcurrency import Speech

/// Non-MainActor audio tap bridge so CoreAudio realtime callbacks never trigger Swift 6 MainActor assertions.
private enum AudioTapBridge {
    static func install(
        on inputNode: AVAudioInputNode,
        format: AVAudioFormat,
        request: SFSpeechAudioBufferRecognitionRequest,
        onLevel: @escaping @Sendable (Float) -> Void
    ) {
        inputNode.removeTap(onBus: 0)
        inputNode.installTap(onBus: 0, bufferSize: 1024, format: format) { buffer, _ in
            request.append(buffer)
            guard let channelData = buffer.floatChannelData?[0] else { return }
            let frameLength = Int(buffer.frameLength)
            guard frameLength > 0 else { return }
            var sum: Float = 0
            for i in 0..<frameLength {
                let sample = channelData[i]
                sum += sample * sample
            }
            let rms = sqrt(sum / Float(frameLength))
            let db = 20 * log10(max(rms, 0.0001))
            let normalized = max(0, min(1, (db + 52) / 42))
            onLevel(normalized)
        }
    }
}

private func requestSpeechPermissionAsync() async -> SFSpeechRecognizerAuthorizationStatus {
    await withCheckedContinuation { continuation in
        SFSpeechRecognizer.requestAuthorization { status in
            continuation.resume(returning: status)
        }
    }
}

@MainActor
final class KestrelSpeechController: ObservableObject {
    @Published private(set) var isListening = false
    @Published private(set) var transcript = ""
    @Published private(set) var audioLevel: CGFloat = 0
    @Published private(set) var errorMessage: String?

    private var audioEngine: AVAudioEngine?
    private var recognitionRequest: SFSpeechAudioBufferRecognitionRequest?
    private var recognitionTask: SFSpeechRecognitionTask?
    private var interruptionObserver: NSObjectProtocol?

    init() {
        interruptionObserver = NotificationCenter.default.addObserver(
            forName: AVAudioSession.interruptionNotification,
            object: nil,
            queue: .main
        ) { [weak self] _ in
            Task { @MainActor [weak self] in
                self?.stopListening()
            }
        }
    }

    deinit {
        if let observer = interruptionObserver {
            NotificationCenter.default.removeObserver(observer)
        }
    }

    func startListening(onTranscript: @escaping @MainActor (String) -> Void) async -> Bool {
        errorMessage = nil

        let micGranted = await AVAudioApplication.requestRecordPermission()
        guard micGranted else {
            errorMessage = "Microphone permission denied. Allow Microphone in Settings > Kestrel."
            return false
        }

        let speechStatus = await requestSpeechPermissionAsync()
        guard speechStatus == .authorized else {
            errorMessage = "Speech recognition permission denied. Allow Speech Recognition in Settings > Kestrel."
            return false
        }

        guard let recognizer = SFSpeechRecognizer(locale: Locale.current) ?? SFSpeechRecognizer(locale: Locale(identifier: "en-US")),
              recognizer.isAvailable
        else {
            errorMessage = "Speech recognizer is currently unavailable on this iPhone."
            return false
        }

        stopListening()

        do {
            let audioSession = AVAudioSession.sharedInstance()
            try audioSession.setCategory(.record, mode: .measurement, options: [.duckOthers])
            try audioSession.setActive(true, options: .notifyOthersOnDeactivation)

            let engine = AVAudioEngine()
            let request = SFSpeechAudioBufferRecognitionRequest()
            request.shouldReportPartialResults = true
            request.addsPunctuation = true

            let inputNode = engine.inputNode
            let format = inputNode.outputFormat(forBus: 0)
            guard format.channelCount > 0, format.sampleRate > 0 else {
                errorMessage = "Microphone input format unavailable."
                try? audioSession.setActive(false, options: .notifyOthersOnDeactivation)
                return false
            }

            AudioTapBridge.install(on: inputNode, format: format, request: request) { [weak self] level in
                Task { @MainActor [weak self] in
                    guard let self, self.isListening else { return }
                    self.audioLevel = CGFloat(level)
                }
            }

            engine.prepare()
            try engine.start()

            self.audioEngine = engine
            self.recognitionRequest = request
            self.transcript = ""
            self.isListening = true

            self.recognitionTask = recognizer.recognitionTask(with: request) { [weak self] result, error in
                let text = result?.bestTranscription.formattedString
                let isFinal = result?.isFinal ?? false
                let errText = error?.localizedDescription
                Task { @MainActor [weak self] in
                    guard let self else { return }
                    if let text, !text.isEmpty {
                        self.transcript = text
                        onTranscript(text)
                    }
                    if isFinal {
                        self.stopListening()
                    } else if let errText, self.isListening {
                        // Ignore expected cancellation errors when stopping manually.
                        let lower = errText.lowercased()
                        if !lower.contains("cancel") && !lower.contains("no speech detected") {
                            self.errorMessage = errText
                        }
                    }
                }
            }
            return true
        } catch {
            errorMessage = "Could not start microphone: \(error.localizedDescription)"
            stopListening()
            return false
        }
    }

    func stopListening() {
        if let engine = audioEngine {
            engine.stop()
            engine.inputNode.removeTap(onBus: 0)
        }
        audioEngine = nil

        recognitionRequest?.endAudio()
        recognitionRequest = nil

        recognitionTask?.cancel()
        recognitionTask = nil

        isListening = false
        audioLevel = 0

        try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
    }
}
#endif
