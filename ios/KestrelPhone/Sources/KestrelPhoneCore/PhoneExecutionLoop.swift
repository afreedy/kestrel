import Foundation

public enum ThermalLevel: String, Sendable {
    case nominal, fair, serious, critical
}

public enum LifecycleInterrupt: String, Sendable, Equatable {
    case appSwitched
    case audioInterrupted
    case screenLocked
    case phoneCallActive
    case thermalCritical
    case batteryCritical
}

/// Independent operation capability matrix distinguishing three orthogonal properties (Item 40).
public struct IndependentOperationStatus: Sendable, Equatable {
    public let macIndependent: Bool
    public let offlineInference: Bool
    public let survivesReboot: Bool
    public let restartRequiredAfterReboot: [String]

    public init(macIndependent: Bool, offlineInference: Bool) {
        self.macIndependent = macIndependent
        self.offlineInference = offlineInference
        self.survivesReboot = false
        self.restartRequiredAfterReboot = [
            "Unlock iPhone after reboot.",
            "Relaunch the optional signed Kestrel runner before disconnecting the Mac.",
            "Re-verify loopback health on 127.0.0.1:8200.",
        ]
    }
}

public struct PhoneTaskRecord: Sendable, Equatable {
    public let id: String
    public let goal: String
    public let stepsCompleted: Int
    public let macConnected: Bool
    public let outcome: String
}

/// Abstraction over the local on-phone runner (127.0.0.1:8200) for clean offline & live testing (Items 39-40).
public protocol LocalRunnerTransport: Sendable {
    func healthCheck() async -> Bool
    func observe(maxDepth: Int) async throws -> String
    func execute(op: String, target: String) async throws -> Bool
}

/// On-phone execution loop with bounded history, explicit mic release, and lifecycle guards (Items 39-40).
public actor PhoneExecutionLoop {
    public private(set) var isRunning = false
    public private(set) var isListening = false
    public private(set) var microphoneActive = false
    public private(set) var macConnected = false
    public private(set) var handoff = PhoneHandoffManager(initialOwner: .idle)
    public private(set) var history: [PhoneTaskRecord] = []
    public private(set) var lastInterrupt: LifecycleInterrupt?
    public private(set) var stopCount = 0

    private let maxHistory = 20
    private let runner: LocalRunnerTransport

    public init(runner: LocalRunnerTransport, macConnected: Bool = false) {
        self.runner = runner
        self.macConnected = macConnected
    }

    public func startListening() throws {
        if let interrupt = lastInterrupt, interrupt == .phoneCallActive || interrupt == .screenLocked {
            throw NSError(domain: "KestrelPhone", code: 1, userInfo: [NSLocalizedDescriptionKey: "Cannot listen during \(interrupt.rawValue)"])
        }
        isListening = true
        microphoneActive = true
    }

    public func releaseMicrophone() {
        isListening = false
        microphoneActive = false
    }

    public func stopImmediately(reason: String = "stop_button") {
        stopCount += 1
        isRunning = false
        releaseMicrophone()
        handoff.markManualTakeover()
    }

    public func handleLifecycleEvent(_ event: LifecycleInterrupt, thermal: ThermalLevel = .nominal, batteryPercent: Int = 100) {
        lastInterrupt = event
        switch event {
        case .audioInterrupted, .phoneCallActive, .screenLocked, .thermalCritical, .batteryCritical:
            isRunning = false
            releaseMicrophone()
        case .appSwitched:
            // App switches are normal during cross-app phone tasks; keep running if not locked/critical.
            if thermal == .critical || batteryPercent < 5 {
                isRunning = false
                releaseMicrophone()
            }
        }
    }

    /// Execute a reversible cross-app task using the local loopback runner (Item 39 & 40).
    public func runReversibleTask(
        goal: String,
        steps: [(op: String, target: String)],
        offlineInference: Bool = false
    ) async throws -> (record: PhoneTaskRecord, independence: IndependentOperationStatus) {
        guard await runner.healthCheck() else {
            releaseMicrophone()
            throw NSError(domain: "KestrelPhone", code: 2, userInfo: [NSLocalizedDescriptionKey: "Local runner unreachable on 127.0.0.1:8200"])
        }
        let obs1 = try await runner.observe(maxDepth: 24)
        try handoff.transfer(to: .phone, freshObservationId: obs1, inputReconciled: true, explicitHandback: true)
        isRunning = true
        defer {
            isRunning = false
            releaseMicrophone()
        }

        var completed = 0
        for step in steps {
            if !isRunning { break }
            try handoff.assertCanAct(as: .phone)
            let ok = try await runner.execute(op: step.op, target: step.target)
            if !ok { break }
            completed += 1
        }
        let rec = PhoneTaskRecord(
            id: UUID().uuidString,
            goal: String(goal.prefix(120)),
            stepsCompleted: completed,
            macConnected: macConnected,
            outcome: completed == steps.count ? "completed" : "stopped_early"
        )
        history.append(rec)
        if history.count > maxHistory {
            history.removeFirst(history.count - maxHistory)
        }
        let ind = IndependentOperationStatus(
            macIndependent: !macConnected && completed == steps.count,
            offlineInference: offlineInference
        )
        return (rec, ind)
    }
}
