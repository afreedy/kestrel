#if os(iOS)
import AppIntents
import Foundation

public extension Notification.Name {
    static let kestrelStartVoiceShortcut = Notification.Name("kestrel.phone.startVoiceShortcut")
}

/// Lets the user bind iPhone Action Button, Lock Screen, or Siri Shortcuts directly to Kestrel voice transcription.
public struct StartKestrelVoiceIntent: AppIntent {
    public static let title: LocalizedStringResource = "Talk to Kestrel"
    public static let description = IntentDescription("Opens Kestrel and immediately starts voice transcription for your next phone task.")
    public static let openAppWhenRun: Bool = true

    public init() {}

    public func perform() async throws -> some IntentResult {
        await MainActor.run {
            NotificationCenter.default.post(name: .kestrelStartVoiceShortcut, object: nil)
        }
        return .result()
    }
}

public struct KestrelAppShortcuts: AppShortcutsProvider {
    public static var appShortcuts: [AppShortcut] {
        AppShortcut(
            intent: StartKestrelVoiceIntent(),
            phrases: [
                "Talk to \(.applicationName)",
                "Start \(.applicationName) voice",
                "Run a task with \(.applicationName)",
            ],
            shortTitle: "Talk to Kestrel",
            systemImageName: "mic.fill"
        )
    }
}
#endif
