import Foundation

public enum PlannedPhoneAction: Sendable, Equatable {
    case launch(bundleId: String)
    case home
    case tapLabel(String)
    case tapPoint(x: Double, y: Double)
    case typeText(String, clear: Bool, submit: Bool)
    case swipe(direction: String)
    case inspect
    case stop
    case finish(summary: String)

    public var fingerprint: String {
        switch self {
        case .launch(let bundleId): return "launch:\(bundleId)"
        case .home: return "home"
        case .tapLabel(let label): return "tap:\(label.lowercased())"
        case .tapPoint(let x, let y): return "tap_xy:\(Int(x)),\(Int(y))"
        case .typeText(let text, let clear, let submit): return "type:\(text):\(clear):\(submit)"
        case .swipe(let direction): return "swipe:\(direction.lowercased())"
        case .inspect: return "inspect"
        case .stop: return "stop"
        case .finish(let summary): return "finish:\(summary)"
        }
    }

    public var summaryLabel: String {
        switch self {
        case .launch(let bundleId): return "Open \(bundleId)"
        case .home: return "Go Home"
        case .tapLabel(let label): return "Tap \(label)"
        case .tapPoint(let x, let y): return "Tap (\(Int(x)), \(Int(y)))"
        case .typeText(let text, _, let submit): return submit ? "Type & submit \"\(text)\"" : "Type \"\(text)\""
        case .swipe(let dir): return "Swipe \(dir)"
        case .inspect: return "Inspect screen"
        case .stop: return "Stop"
        case .finish(let summary): return summary
        }
    }
}

public struct PhonePlanStep: Sendable, Equatable {
    public let action: PlannedPhoneAction
    public let consequential: Bool
    public let recipient: String?
    public let content: String?
    public let rationale: String

    public init(
        action: PlannedPhoneAction,
        consequential: Bool = false,
        recipient: String? = nil,
        content: String? = nil,
        rationale: String = ""
    ) {
        self.action = action
        self.consequential = consequential
        self.recipient = recipient
        self.content = content
        self.rationale = rationale.isEmpty ? action.summaryLabel : rationale
    }
}

/// Zero-latency offline parser for common deterministic phone commands.
public enum LocalCommandPlanner {
    public static let knownApps: [String: String] = [
        "clock": "com.apple.mobiletimer",
        "timer": "com.apple.mobiletimer",
        "stopwatch": "com.apple.mobiletimer",
        "settings": "com.apple.Preferences",
        "calculator": "com.apple.calculator",
        "safari": "com.apple.mobilesafari",
        "messages": "com.apple.MobileSMS",
        "notes": "com.apple.mobilenotes",
        "calendar": "com.apple.mobilecal",
        "photos": "com.apple.mobileslideshow",
        "maps": "com.apple.Maps",
        "weather": "com.apple.weather",
        "camera": "com.apple.camera",
        "mail": "com.apple.mobilemail",
        "reminders": "com.apple.reminders",
        "contacts": "com.apple.MobileAddressBook",
        "files": "com.apple.DocumentsApp",
        "app store": "com.apple.AppStore",
        "shortcuts": "com.apple.shortcuts",
        "health": "com.apple.Health",
        "voice memos": "com.apple.VoiceMemos",
        "music": "com.apple.Music",
        "podcasts": "com.apple.podcasts",
        "phone": "com.apple.mobilephone",
        "facetime": "com.apple.facetime",
    ]

    private static let consequentialWords = [
        "send", "buy", "purchase", "pay", "delete", "remove", "transfer", "submit", "confirm order", "checkout", "post",
    ]

    public static func looksConsequential(_ text: String) -> Bool {
        let lower = text.lowercased()
        return consequentialWords.contains { word in
            lower == word || lower.contains(" \(word)") || lower.hasPrefix("\(word) ") || lower.contains(word)
        }
    }

    public static func resolveBundleId(_ nameOrBundle: String) -> String? {
        let trimmed = nameOrBundle.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return nil }
        if trimmed.contains(".") && !trimmed.contains(" ") {
            return trimmed
        }
        return knownApps[trimmed.lowercased()]
    }

    /// Parses simple direct commands offline; returns nil for open-ended goals that should go to a linked harness.
    public static func parse(_ raw: String) -> PhonePlanStep? {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return nil }
        let lower = trimmed.lowercased()

        if lower == "stop" || lower == "cancel" || lower == "halt" {
            return PhonePlanStep(action: .stop, consequential: false, rationale: "Immediate stop")
        }
        if lower == "home" || lower == "go home" || lower == "home screen" {
            return PhonePlanStep(action: .home, consequential: false, rationale: "Return to Home Screen")
        }
        if lower == "inspect" || lower == "what is on screen" || lower == "read screen" {
            return PhonePlanStep(action: .inspect, consequential: false, rationale: "Inspect active screen")
        }
        for prefix in ["open ", "launch "] {
            if lower.hasPrefix(prefix) {
                let target = String(trimmed.dropFirst(prefix.count)).trimmingCharacters(in: .whitespacesAndNewlines)
                if let bundle = resolveBundleId(target) {
                    return PhonePlanStep(action: .launch(bundleId: bundle), consequential: false, rationale: "Open \(target)")
                }
            }
        }
        for prefix in ["tap ", "click ", "press "] {
            if lower.hasPrefix(prefix) {
                let label = String(trimmed.dropFirst(prefix.count)).trimmingCharacters(in: .whitespacesAndNewlines)
                if !label.isEmpty {
                    let consequential = looksConsequential(label)
                    return PhonePlanStep(
                        action: .tapLabel(label),
                        consequential: consequential,
                        content: "Tap \(label)",
                        rationale: "Tap \(label)"
                    )
                }
            }
        }
        if lower.hasPrefix("type ") {
            let text = String(trimmed.dropFirst(5)).trimmingCharacters(in: .whitespacesAndNewlines)
            if !text.isEmpty {
                return PhonePlanStep(
                    action: .typeText(text, clear: false, submit: false),
                    consequential: false,
                    content: text,
                    rationale: "Type text"
                )
            }
        }
        for prefix in ["swipe ", "scroll "] {
            if lower.hasPrefix(prefix) {
                let dir = String(lower.dropFirst(prefix.count)).trimmingCharacters(in: .whitespacesAndNewlines)
                if ["up", "down", "left", "right"].contains(dir) {
                    return PhonePlanStep(action: .swipe(direction: dir), consequential: false, rationale: "Swipe \(dir)")
                }
            }
        }
        return nil
    }
}

public protocol PhoneRunnerExecuting: Sendable {
    func healthCheck() async -> Bool
    func observeScreen(maxDepth: Int, maxNodes: Int) async throws -> PhoneObservation
    func execute(action: PlannedPhoneAction) async throws
    func stopRunner() async
}

extension LoopbackRunnerClient: PhoneRunnerExecuting {
    public func execute(action: PlannedPhoneAction) async throws {
        switch action {
        case .launch(let bundleId):
            try await launch(bundleId: bundleId)
        case .home:
            try await home()
        case .tapLabel(let label):
            try await tap(label: label)
        case .tapPoint(let x, let y):
            try await tap(x: x, y: y)
        case .typeText(let text, let clear, let submit):
            try await typeText(text, clear: clear, submit: submit)
        case .swipe(let dir):
            switch dir.lowercased() {
            case "up": try await swipe(fromX: 200, fromY: 640, toX: 200, toY: 220)
            case "down": try await swipe(fromX: 200, fromY: 240, toX: 200, toY: 660)
            case "left": try await swipe(fromX: 340, fromY: 420, toX: 60, toY: 420)
            case "right": try await swipe(fromX: 60, fromY: 420, toX: 340, toY: 420)
            default: try await swipe(fromX: 200, fromY: 640, toX: 200, toY: 220)
            }
        case .inspect, .finish:
            break
        case .stop:
            try await stop()
        }
    }

    public func stopRunner() async {
        try? await stop()
    }
}

public struct OrchestratorApprovalRequest: Sendable, Equatable {
    public var binding: PhoneApprovalBinding
    public let step: PhonePlanStep
    public let goal: String

    public init(binding: PhoneApprovalBinding, step: PhonePlanStep, goal: String) {
        self.binding = binding
        self.step = step
        self.goal = goal
    }
}

public enum OrchestratorOutcome: Sendable, Equatable {
    case completed(summary: String, stepsCompleted: Int, independence: IndependentOperationStatus)
    case awaitingApproval(OrchestratorApprovalRequest)
    case stopped(reason: String)
    case needsHarness(String)
    case failed(String)
}

/// Unified on-phone task orchestrator combining local fast-path, any linked harness/model,
/// handoff mutual exclusion, bound affirmative approval, and loop prevention.
public actor PhoneTaskOrchestrator {
    public private(set) var handoff = PhoneHandoffManager(initialOwner: .idle)
    public private(set) var history: [PhoneTaskRecord] = []
    public private(set) var isRunning = false
    public private(set) var lastObservation: PhoneObservation?
    public private(set) var lastInterrupt: LifecycleInterrupt?

    private let runner: PhoneRunnerExecuting
    private let harnessClient: HarnessClient
    private let maxStepsPerGoal: Int
    private let maxHistory = 20

    private var activeGoal: String?
    private var completedStepLabels: [String] = []
    private var pendingApproval: OrchestratorApprovalRequest?
    private var lastActionSignature: String?

    public init(
        runner: PhoneRunnerExecuting,
        harnessClient: HarnessClient = HarnessClient(),
        maxStepsPerGoal: Int = 8
    ) {
        self.runner = runner
        self.harnessClient = harnessClient
        self.maxStepsPerGoal = max(1, min(maxStepsPerGoal, 20))
    }

    public func handleLifecycleEvent(
        _ event: LifecycleInterrupt,
        thermal: ThermalLevel = .nominal,
        batteryPercent: Int = 100
    ) async {
        lastInterrupt = event
        switch event {
        case .audioInterrupted, .phoneCallActive, .screenLocked, .thermalCritical, .batteryCritical:
            await stopImmediately(reason: event.rawValue)
        case .appSwitched:
            if thermal == .critical || batteryPercent < 5 {
                await stopImmediately(reason: "critical_power_or_thermal")
            }
        }
    }

    public func stopImmediately(
        reason: String = "owner_stop",
        profile: HarnessProfile? = nil,
        token: String? = nil
    ) async {
        isRunning = false
        pendingApproval = nil
        activeGoal = nil
        lastActionSignature = nil
        handoff.markManualTakeover()
        await runner.stopRunner()
        if let profile {
            await harnessClient.notifyStop(profile: profile, token: token)
        }
    }

    public func startGoal(
        _ goal: String,
        profile: HarnessProfile?,
        token: String?,
        macConnected: Bool = false,
        onProgress: @Sendable (String) async -> Void = { _ in }
    ) async -> OrchestratorOutcome {
        let trimmed = goal.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return .failed("Empty command.") }

        // Local immediate Stop never needs a runner or harness.
        if let quick = LocalCommandPlanner.parse(trimmed), quick.action == .stop {
            await stopImmediately(reason: "voice_or_text_stop", profile: profile, token: token)
            return .stopped(reason: "Stopped immediately.")
        }

        activeGoal = trimmed
        completedStepLabels = []
        lastActionSignature = nil
        pendingApproval = nil

        return await runLoop(
            goal: trimmed,
            profile: profile,
            token: token,
            macConnected: macConnected,
            approvedStep: nil,
            onProgress: onProgress
        )
    }

    public func decideApproval(
        approvalId: String,
        approve: Bool,
        profile: HarnessProfile?,
        token: String?,
        macConnected: Bool = false,
        onProgress: @Sendable (String) async -> Void = { _ in }
    ) async -> OrchestratorOutcome {
        guard var req = pendingApproval, req.binding.approvalId == approvalId else {
            return .failed("No matching pending approval.")
        }
        pendingApproval = nil
        req.binding.decide(approve: approve)

        guard approve else {
            activeGoal = nil
            return .stopped(reason: "Action denied by owner.")
        }

        // Re-verify fresh screen identity matches the bound approval before executing.
        guard let currentObs = lastObservation else {
            return .failed("Missing screen observation for approval verification.")
        }
        do {
            try req.binding.verifyAndConsume(
                currentObservationId: currentObs.observationId,
                actionFingerprint: req.step.action.fingerprint,
                recipient: req.step.recipient,
                content: req.step.content
            )
        } catch {
            return .failed("Approval rejected: \(error)")
        }

        return await runLoop(
            goal: req.goal,
            profile: profile,
            token: token,
            macConnected: macConnected,
            approvedStep: req.step,
            onProgress: onProgress
        )
    }

    private func runLoop(
        goal: String,
        profile: HarnessProfile?,
        token: String?,
        macConnected: Bool,
        approvedStep: PhonePlanStep?,
        onProgress: @Sendable (String) async -> Void
    ) async -> OrchestratorOutcome {
        let localRunnerUp = await runner.healthCheck()
        if !localRunnerUp {
            if let profile, profile.kind == .kestrelBridge, !profile.baseURL.isEmpty {
                isRunning = true
                defer { isRunning = false }
                let effortSuffix = profile.selectedReasoningEffort.isEmpty ? "" : " · \(profile.selectedReasoningEffort)"
                await onProgress("Running via \(profile.name) (\(profile.selectedModel)\(effortSuffix))...")
                do {
                    let result = try await harnessClient.runRemoteGoal(
                        profile: profile,
                        token: token,
                        goal: goal,
                        onProgress: onProgress
                    )
                    completedStepLabels = result.stepsCompleted > 0 ? Array(repeating: "step", count: result.stepsCompleted) : []
                    if result.ok {
                        return recordCompletion(
                            goal: goal,
                            summary: result.summary,
                            macConnected: true,
                            offline: false
                        )
                    }
                    return .failed(result.summary)
                } catch {
                    return .failed(error.localizedDescription)
                }
            }
            return .failed("Local on-phone runner (127.0.0.1:8200) is offline. Link a Kestrel Harness Bridge or start the on-phone runner.")
        }

        isRunning = true
        defer { isRunning = false }

        var nextApproved = approvedStep
        var usedLocalOnly = (approvedStep == nil) && (LocalCommandPlanner.parse(goal) != nil)

        for stepIdx in 0..<maxStepsPerGoal {
            if !isRunning {
                return .stopped(reason: "Stopped during execution.")
            }

            let obs: PhoneObservation
            do {
                obs = try await runner.observeScreen(maxDepth: 24, maxNodes: 256)
            } catch {
                return .failed("Failed to observe screen: \(error.localizedDescription)")
            }
            lastObservation = obs

            do {
                if handoff.owner != .phone {
                    try handoff.transfer(
                        to: .phone,
                        freshObservationId: obs.observationId,
                        inputReconciled: true,
                        explicitHandback: true
                    )
                }
                try handoff.assertCanAct(as: .phone)
            } catch {
                return .failed("Control handoff blocked: \(error)")
            }

            let step: PhonePlanStep
            if let preApproved = nextApproved {
                step = preApproved
                nextApproved = nil
            } else if stepIdx == 0, let localStep = LocalCommandPlanner.parse(goal) {
                step = localStep
            } else if let profile, !profile.baseURL.isEmpty {
                usedLocalOnly = false
                await onProgress("Asking \(profile.name) (\(profile.selectedModel))...")
                do {
                    step = try await harnessClient.planNextStep(
                        profile: profile,
                        token: token,
                        goal: goal,
                        observation: obs,
                        completedSteps: completedStepLabels
                    )
                } catch {
                    return .failed(error.localizedDescription)
                }
            } else {
                return .needsHarness("Link a harness (or use direct commands like 'open Clock', 'go home', 'tap Stopwatch') to run open-ended tasks.")
            }

            if step.action == .stop {
                await stopImmediately(reason: step.rationale, profile: profile, token: token)
                return .stopped(reason: step.rationale)
            }
            if case .finish(let summary) = step.action {
                return recordCompletion(goal: goal, summary: summary, macConnected: macConnected, offline: usedLocalOnly)
            }
            if step.action == .inspect {
                let summary = "Observed \(obs.elements.count) controls on \(obs.activeBundleId ?? "screen")"
                return recordCompletion(goal: goal, summary: summary, macConnected: macConnected, offline: usedLocalOnly)
            }

            // Consequential action gate: pause and bind affirmative approval to this exact observation.
            if step.consequential && approvedStep == nil {
                let binding = PhoneApprovalBinding(
                    approvalId: "apr_\(UUID().uuidString.prefix(8))",
                    observationId: obs.observationId,
                    actionFingerprint: step.action.fingerprint,
                    recipient: step.recipient,
                    content: step.content
                )
                let request = OrchestratorApprovalRequest(binding: binding, step: step, goal: goal)
                pendingApproval = request
                return .awaitingApproval(request)
            }

            // Loop guard: refuse repeating the exact same action on an unchanged observation.
            let actionSig = "\(obs.observationId)|\(step.action.fingerprint)"
            if actionSig == lastActionSignature {
                return .stopped(reason: "Stopped to prevent repeating '\(step.action.summaryLabel)' on an unchanged screen.")
            }
            lastActionSignature = actionSig

            await onProgress(step.action.summaryLabel)
            do {
                try await runner.execute(action: step.action)
            } catch {
                handoff.markUncertainInput()
                return .failed("Execution error (not retried automatically): \(error.localizedDescription)")
            }
            completedStepLabels.append(step.action.summaryLabel)

            // Single-step offline command completes after one verified dispatch.
            if usedLocalOnly {
                return recordCompletion(
                    goal: goal,
                    summary: step.action.summaryLabel,
                    macConnected: macConnected,
                    offline: true
                )
            }
        }

        return recordCompletion(
            goal: goal,
            summary: "Reached step limit (\(maxStepsPerGoal)) after \(completedStepLabels.count) steps.",
            macConnected: macConnected,
            offline: usedLocalOnly
        )
    }

    private func recordCompletion(
        goal: String,
        summary: String,
        macConnected: Bool,
        offline: Bool
    ) -> OrchestratorOutcome {
        let rec = PhoneTaskRecord(
            id: UUID().uuidString,
            goal: String(goal.prefix(120)),
            stepsCompleted: completedStepLabels.count,
            macConnected: macConnected,
            outcome: summary
        )
        history.append(rec)
        if history.count > maxHistory {
            history.removeFirst(history.count - maxHistory)
        }
        activeGoal = nil
        let independence = IndependentOperationStatus(
            macIndependent: !macConnected,
            offlineInference: offline
        )
        return .completed(summary: summary, stepsCompleted: completedStepLabels.count, independence: independence)
    }
}
