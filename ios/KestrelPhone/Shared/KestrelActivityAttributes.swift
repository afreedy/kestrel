#if os(iOS)
import ActivityKit
import AppIntents
import Foundation

public struct KestrelActivityAttributes: ActivityAttributes {
    public struct ContentState: Codable, Hashable {
        public var phase: String
        public var currentStep: String
        public var controlOwner: String
        public var macRequired: Bool
        public var listening: Bool
        public var modelSummary: String
        public var progress: Double
        public var countdownSeconds: Int?

        public init(
            phase: String,
            currentStep: String,
            controlOwner: String,
            macRequired: Bool,
            listening: Bool,
            modelSummary: String = "",
            progress: Double = 0.25,
            countdownSeconds: Int? = nil
        ) {
            self.phase = phase
            self.currentStep = currentStep
            self.controlOwner = controlOwner
            self.macRequired = macRequired
            self.listening = listening
            self.modelSummary = modelSummary
            self.progress = max(0.05, min(progress, 1.0))
            self.countdownSeconds = countdownSeconds
        }
    }

    public var taskTitle: String
    public init(taskTitle: String) { self.taskTitle = taskTitle }
}

public extension Notification.Name {
    static let kestrelPhoneStopRequested = Notification.Name("kestrel.phone.stopRequested")
}

/// Always-available Stop button inside Live Activity and Dynamic Island.
public struct StopKestrelLiveActivityIntent: LiveActivityIntent {
    public static let title: LocalizedStringResource = "Stop Kestrel"
    public static let isDiscoverable: Bool = false

    public init() {}

    public func perform() async throws -> some IntentResult {
        KestrelDarwinStop.post()
        NotificationCenter.default.post(name: .kestrelPhoneStopRequested, object: nil)
        let finalState = KestrelActivityAttributes.ContentState(
            phase: "PAUSED",
            currentStep: "Stopped by owner · Manual control active",
            controlOwner: "manual",
            macRequired: false,
            listening: false,
            modelSummary: "Manual control active",
            progress: 0.12
        )
        for activity in Activity<KestrelActivityAttributes>.activities {
            await activity.end(ActivityContent(state: finalState, staleDate: nil), dismissalPolicy: .immediate)
        }
        return .result()
    }
}
#endif
