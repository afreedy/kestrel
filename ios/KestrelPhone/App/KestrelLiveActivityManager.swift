#if os(iOS)
import ActivityKit
import Foundation

/// Non-MainActor ActivityKit bridge so Activity instances are never sent across actor boundaries in Swift 6.
private enum ActivityKitBridge {
    static func hasActive() -> Bool {
        Activity<KestrelActivityAttributes>.activities.contains(where: { $0.activityState == .active })
    }

    static func startOrUpdate(
        taskTitle: String,
        state: KestrelActivityAttributes.ContentState
    ) async throws {
        if let existing = Activity<KestrelActivityAttributes>.activities.first(where: { $0.activityState == .active }) {
            await existing.update(ActivityContent(state: state, staleDate: nil))
            return
        }

        for stale in Activity<KestrelActivityAttributes>.activities {
            await stale.end(nil, dismissalPolicy: .immediate)
        }

        _ = try Activity.request(
            attributes: KestrelActivityAttributes(taskTitle: taskTitle),
            content: ActivityContent(state: state, staleDate: nil),
            pushType: nil
        )
    }

    static func endAll(finalState: KestrelActivityAttributes.ContentState) async {
        for activity in Activity<KestrelActivityAttributes>.activities {
            await activity.end(ActivityContent(state: finalState, staleDate: nil), dismissalPolicy: .immediate)
        }
    }
}

@MainActor
final class KestrelLiveActivityManager: ObservableObject {
    @Published private(set) var isActive = false
    @Published private(set) var activitiesEnabled = ActivityAuthorizationInfo().areActivitiesEnabled
    @Published private(set) var lastError: String?

    init() {
        refreshAuthorization()
        isActive = ActivityKitBridge.hasActive()
    }

    func refreshAuthorization() {
        activitiesEnabled = ActivityAuthorizationInfo().areActivitiesEnabled
    }

    func startOrUpdate(
        taskTitle: String,
        phase: String,
        currentStep: String,
        controlOwner: String,
        macRequired: Bool,
        listening: Bool,
        modelSummary: String = "",
        progress: Double = 0.25
    ) async {
        refreshAuthorization()
        guard activitiesEnabled else {
            isActive = false
            lastError = "Live Activities are disabled. Turn them on in Settings > Kestrel."
            return
        }

        let state = KestrelActivityAttributes.ContentState(
            phase: phase,
            currentStep: currentStep,
            controlOwner: controlOwner,
            macRequired: macRequired,
            listening: listening,
            modelSummary: modelSummary,
            progress: progress
        )

        do {
            try await ActivityKitBridge.startOrUpdate(taskTitle: taskTitle, state: state)
            isActive = true
            lastError = nil
        } catch {
            isActive = false
            lastError = "Dynamic Island failed to start: \(error.localizedDescription)"
        }
    }

    func endAll(finalStep: String = "Stopped by owner") async {
        let finalState = KestrelActivityAttributes.ContentState(
            phase: "PAUSED",
            currentStep: finalStep,
            controlOwner: "manual",
            macRequired: false,
            listening: false,
            modelSummary: "Manual control active",
            progress: 0.12
        )
        await ActivityKitBridge.endAll(finalState: finalState)
        isActive = false
    }
}
#endif
